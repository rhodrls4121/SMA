import asyncio
import json
import unittest
from datetime import date, datetime, time, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch

from requests import Timeout

from sma.agent import TOOL_NAME, create_workflow
from sma.config import Settings
from sma.domain import KST, Draft, Route, UserError, make_plan
from sma.draft_store import DraftStore
from sma.providers import ROUTES_API, GoogleCalendar, calendar_event, lookup_route

NOW = datetime(2026, 12, 3, 10, tzinfo=KST)
DRAFT = {
    "title": "팀 발표", "date": "2026-12-04", "start": "14:00", "end": "15:00",
    "travel": "TRANSIT", "origin": "오산역", "destination": "수원역",
    "tasks": [{"title": "PPT 점검", "minutes": 25}, {"title": "리허설", "minutes": 20}],
}


def response(body, status=200):
    reply = MagicMock()
    reply.status_code = status
    reply.json.return_value = body
    return reply


def groq_reply(message):
    return response({"choices": [{"message": message}]})


def tool_reply(fields):
    return groq_reply({"tool_calls": [
        {"function": {"name": TOOL_NAME, "arguments": json.dumps(fields)}}
    ]})


class ScheduleTests(unittest.TestCase):
    def test_clarify_then_confirm_from_real_api_contracts(self):
        config = Settings(maps_key="unit-test-key", calendar_id="test-calendar", groq_api_key="test-model-key")
        app = create_workflow(config, clock=lambda: NOW)
        initial = {key: value for key, value in DRAFT.items() if key not in ("origin", "destination")}
        route = response({"routes": [{"duration": "2100s", "legs": [{"steps": [
            {"staticDuration": "300s"},
            {"transitDetails": {"stopDetails": {"departureTime": "2026-12-04T04:16:00Z"}}},
        ]}]}]})
        fake_session = MagicMock()
        fake_session.__enter__.return_value = fake_session
        fake_session.get.return_value = response({"items": []})
        fake_session.post.return_value = response({"htmlLink": "https://www.google.com/calendar/event"})
        with patch("requests.post", side_effect=[
            tool_reply(initial), tool_reply({"intent": "answer", "basis": "arrival"}),
            tool_reply({"origin": "오산역", "destination": "수원역"}), route, tool_reply({"intent": "answer"}),
        ]) as http_post, patch.object(GoogleCalendar, "session", return_value=fake_session):
            state = app.invoke({"action": "message", "text": "내일 14:00~15:00 팀 발표, 대중교통으로 가. 준비도 필요해"})
            self.assertIn("출발", state["reply"])
            self.assertIsNone(state["plan"])
            self.assertEqual(http_post.call_count, 1)
            self.assertIn(TOOL_NAME, http_post.call_args.kwargs["json"]["tools"][0]["function"]["name"])

            state = app.invoke({**state, "text": "오후 1시 50분까지 도착"})
            state = app.invoke({**state, "action": "message", "text": "오산역에서 수원역"})
            self.assertEqual(state["pending"], "meal")
            state = app.invoke({**state, "text": "생략"})
            self.assertEqual(len(state["plan"].entries), 4)
            travel = state["plan"].entries[2]
            self.assertEqual(travel.start.strftime("%H:%M"), "13:11")
            self.assertEqual(travel.notify_at.strftime("%H:%M"), "13:01")
            self.assertEqual(http_post.call_args_list[-2].kwargs["json"]["arrivalTime"], "2026-12-04T04:50:00Z")
            self.assertEqual(fake_session.post.call_count, 0)

            saved = app.invoke({**state, "action": "confirm"})
            self.assertTrue(saved["saved"])
            self.assertEqual(fake_session.post.call_count, 4)
            self.assertEqual(fake_session.post.call_args.kwargs["json"]["reminders"]["overrides"],
                             [{"method": "popup", "minutes": 10}])

    def test_route_failure_then_manual_duration(self):
        with patch("requests.post", return_value=response({"routes": []})):
            with self.assertRaisesRegex(UserError, "경로를 확인할 수 없어요"):
                lookup_route(Draft(**DRAFT), Settings(maps_key="unit-test-key"))
        manual = lookup_route(Draft(**DRAFT, manual_minutes=42), Settings())
        self.assertEqual((manual.minutes, manual.source), (42, "사용자 입력"))

    def test_partial_place_match_requires_clarification(self):
        mapped = response({"routes": [{"duration": "2100s"}],
                           "geocodingResults": {"destination": {"partialMatch": True}}})
        with patch("requests.post", return_value=mapped) as request:
            with self.assertRaisesRegex(UserError, "목적지 이름이 일부만 일치"):
                lookup_route(Draft(**DRAFT), Settings(maps_key="unit-test-key"))
        self.assertIn("geocodingResults.destination.partialMatch",
                      request.call_args.kwargs["headers"]["X-Goog-FieldMask"])

    def test_preparation_avoids_busy_blocks_and_late_start(self):
        draft = Draft(**DRAFT)
        depart = datetime(2026, 12, 4, 13, 15, tzinfo=KST)
        busy = [(depart - timedelta(minutes=35), depart - timedelta(minutes=10))]
        plan = make_plan(draft, Route(35, "test"), busy, NOW)
        preparation = [entry for entry in plan.entries if entry.kind == "준비"]
        self.assertEqual([e.title for e in preparation], ["PPT 점검", "리허설"])
        self.assertTrue(all(entry.end <= busy[0][0] for entry in preparation))
        self.assertTrue(all(entry.end <= depart for entry in preparation))
        later = make_plan(draft, Route(35, "test"), [], depart - timedelta(minutes=12))
        self.assertEqual(len(later.entries), 2)
        self.assertEqual(len([line for line in later.notices if "빈 시간" in line]), 2)

    def test_online_schedule_skips_map(self):
        with patch("requests.post") as request:
            self.assertIsNone(lookup_route(Draft(**{**DRAFT, "travel": "NONE"}), Settings()))
            request.assert_not_called()

    def test_partial_calendar_registration_retries_same_ids(self):
        plan = make_plan(Draft(**DRAFT), Route(35, "test"), [], NOW)
        provider = GoogleCalendar(Settings(calendar_id="test-calendar"))
        session = MagicMock()
        session.__enter__.return_value = session
        session.post.side_effect = [
            response({}), Timeout(), response({}, 409), response({}), response({}), response({})
        ]
        session.get.return_value = response({
            "extendedProperties": {"private": {"smaPlanId": plan.id}}
        })
        with patch.object(provider, "session", return_value=session):
            with self.assertRaisesRegex(UserError, "2번째"):
                provider.save(plan)
            provider.save(plan)
        event = calendar_event(plan, 0)
        self.assertEqual(session.post.call_args_list[0].kwargs["json"]["id"], event["id"])
        self.assertEqual(session.post.call_args_list[2].kwargs["json"]["id"], event["id"])
        self.assertTrue(session.get.call_args.args[0].endswith(event["id"]))

    def test_groq_timeout_does_not_offer_save(self):
        app = create_workflow(Settings(groq_api_key="test-model-key"), clock=lambda: NOW)
        with patch("requests.post", side_effect=Timeout()):
            state = app.invoke({"action": "message", "text": "일정"})
        self.assertIn("응답 시간이", state["reply"])
        self.assertIsNone(state.get("plan"))

    def test_groq_timeout_still_keeps_a_clear_appointment_answer(self):
        app = create_workflow(Settings(groq_api_key="test-model-key"), clock=lambda: NOW)
        trip = Draft(title="서울행", basis="travel", destination="서울", movement_only=True)
        with patch("requests.post", side_effect=Timeout()) as post:
            state = app.invoke({"action": "message", "text": "도착으로 1시까지", "draft": trip, "pending": "basis"})
        self.assertEqual(post.call_count, 1)
        self.assertEqual(state["draft"].title, "서울행")
        self.assertEqual(state["draft"].ambiguous_arrival, time(1))
        self.assertIsNone(state["draft"].arrival_target)
        self.assertEqual(state["pending"], "arrival_period")

    def test_friday_trip_keeps_partial_draft_and_accepts_spoken_correction(self):
        app = create_workflow(Settings(groq_api_key="test-model-key"), clock=lambda: NOW)
        with patch("requests.post", side_effect=[
            tool_reply({"title": "본가 이동", "date": "2026-11-27", "start": "06:00", "basis": "event"}),
            groq_reply({"content": "언제 출발하나요?"}),
            tool_reply({"intent": "answer", "basis": "departure", "start": "18:00"}),
        ]) as call:
            state = app.invoke({"action": "message", "text": "나 금요일에 본가내려가"})
            self.assertEqual(state["draft"].date, date(2026, 12, 4))
            self.assertEqual(state["draft"].basis, "travel")
            self.assertIsNone(state["draft"].start)
            self.assertIn("도착 시각", state["reply"])
            self.assertFalse(state["draft"].tasks)

            corrected = app.invoke({**state, "text": "내일이 금요일인데, 본가 내려갈 거야"})
            self.assertEqual(corrected["draft"].date, date(2026, 12, 4))
            self.assertIn("도착 시각", corrected["reply"])
            messages = call.call_args.kwargs["json"]["messages"]
            self.assertIn("직전 확인 항목", messages[0]["content"])

            later = app.invoke({**corrected, "text": "12월 4일 저녁 6시에 출발"})
            self.assertEqual(later["draft"].start, time(18))
            self.assertIsNone(later["draft"].end)
            self.assertIn("교통수단", later["reply"])
            self.assertEqual(call.call_count, 3)

    def test_task_proposal_and_edit_before_dates_or_lookup(self):
        app = create_workflow(Settings(groq_api_key="test-model-key"), clock=lambda: NOW)
        with patch("requests.post", side_effect=[
            tool_reply({"title": "팀플 준비", "tasks": [{"title": "자료 조사", "minutes": 30},
                                                      {"title": "슬라이드", "minutes": 30}]}),
            tool_reply({"tasks": [{"title": "자료 조사", "minutes": 45}]}),
        ]), patch.object(GoogleCalendar, "busy") as busy, patch.object(GoogleCalendar, "save") as save:
            state = app.invoke({"action": "message", "text": "팀플 준비해야 해"})
            self.assertEqual(len(state["draft"].tasks), 2)
            self.assertIn("언제", state["reply"])
            edited = app.invoke({**state, "text": "슬라이드 준비 빼고 자료 조사를 45분으로 바꿔줘"})
            self.assertEqual(edited["draft"], state["draft"])
            edited = app.invoke({**edited, "text": "네"})
            self.assertEqual([(t.title, t.minutes) for t in edited["draft"].tasks], [("자료 조사", 45)])
            app.invoke({**edited, "action": "confirm"})
        busy.assert_not_called()
        save.assert_not_called()

    def test_departure_plan_uses_departure_time_and_no_duplicate_event(self):
        payload = {**DRAFT, "basis": "departure", "end": None, "tasks": []}
        draft = Draft(**payload)
        with patch("requests.post", return_value=response({"routes": [{"duration": "1800s"}]})) as call:
            route = lookup_route(draft, Settings(maps_key="unit-test-key"))
        self.assertEqual(call.call_args.kwargs["json"]["departureTime"], "2026-12-04T05:00:00Z")
        self.assertNotIn("arrivalTime", call.call_args.kwargs["json"])
        plan = make_plan(draft, route, [], NOW)
        self.assertEqual(len(plan.entries), 1)
        self.assertEqual(plan.entries[0].start.time(), time(14))
        self.assertEqual(plan.entries[0].end.time(), time(14, 30))

    def test_hallucinated_places_and_manual_duration_never_reach_provider(self):
        app = create_workflow(Settings(groq_api_key="test-model-key"), clock=lambda: NOW)
        with patch("requests.post", return_value=tool_reply({**DRAFT, "manual_minutes": 45})) as call:
            state = app.invoke({"action": "message", "text": "내일 14:00~15:00 팀 발표, 대중교통으로 가"})
        self.assertEqual(call.call_count, 1)
        self.assertIsNone(state["draft"].origin)
        self.assertIsNone(state["draft"].destination)
        self.assertIsNone(state["draft"].manual_minutes)

    def test_calendar_read_failure_allows_preview_but_blocks_registration(self):
        fields = {**DRAFT, "travel": "NONE", "tasks": []}
        app = create_workflow(Settings(groq_api_key="test-model-key"), clock=lambda: NOW)
        with patch("requests.post", return_value=tool_reply(fields)), patch.object(
            GoogleCalendar, "busy", side_effect=UserError("테스트 캘린더 인증 필요")
        ), patch.object(GoogleCalendar, "save") as save:
            state = app.invoke({"action": "message", "text": "내일 14:00~15:00 팀 발표, 온라인으로 해"})
            self.assertIsNotNone(state["plan"])
            self.assertFalse(state["calendar_checked"])
            self.assertIn("인증 필요", state["reply"])
            result = app.invoke({**state, "action": "confirm"})
            self.assertIn("조회", result["reply"])
        save.assert_not_called()

    def test_tool_free_conversation_and_text_tool_recovery(self):
        app = create_workflow(Settings(groq_api_key="test-model-key"), clock=lambda: NOW)
        with patch("requests.post", side_effect=[
            groq_reply({"content": "안녕하세요!"}),
            groq_reply({"content": '<tool_call>{"name":"update_schedule_draft","arguments":{"title":"팀 발표"}}</tool_call>'}),
        ]):
            state = app.invoke({"action": "message", "text": "안녕"})
            self.assertEqual(state["reply"], "안녕하세요!")
            partial = app.invoke({**state, "text": "팀 발표가 있어"})
            self.assertEqual(partial["draft"].title, "팀 발표")
            self.assertTrue(any("텍스트 호출 복구" in trace for trace in partial["trace"]))

    def test_expired_reminder_refreshes_preview_and_requires_confirmation(self):
        draft = Draft(**{**DRAFT, "travel": "NONE", "tasks": []})
        previous = make_plan(draft, None, [], NOW)
        now = draft.times()[0] - timedelta(minutes=5)
        app = create_workflow(Settings(groq_api_key="test-model-key"), clock=lambda: now)
        with patch.object(GoogleCalendar, "busy", return_value=[]), patch.object(
            GoogleCalendar, "save", return_value=[]
        ) as save:
            update = app.invoke({"action": "confirm", "plan": previous, "draft": draft, "calendar_checked": True})
            self.assertIn("다시 확정", update["reply"])
            self.assertNotEqual(update["plan"].id, previous.id)
            self.assertEqual(update["plan"].entries[0].reminder, 0)
            save.assert_not_called()

            stored = app.invoke({**update, "action": "confirm"})
            self.assertTrue(stored["saved"])
            save.assert_called_once_with(update["plan"])


class MuseumTripTests(unittest.TestCase):
    def setUp(self):
        settings = Settings(maps_key="test-maps-key", calendar_id="test-calendar", groq_api_key="test-model-key")
        workflow = create_workflow(settings, clock=lambda: NOW)

        async def build_demo():
            from app import build_app

            with patch("app.create_workflow", return_value=workflow):
                return build_app(settings)

        demo = asyncio.run(build_demo())
        callbacks = {fn.api_name: fn.fn for fn in demo.fns.values()}
        self.message = callbacks["message"]
        self.confirm = callbacks["confirm"]
        self.history, self.state = [], {}
        self.calendar = MagicMock()
        self.calendar.__enter__.return_value = self.calendar
        self.calendar.get.return_value = response({"items": []})
        self.calendar.post.return_value = response({"htmlLink": "https://www.google.com/calendar/event"})
        calendar = patch.object(GoogleCalendar, "session", return_value=self.calendar)
        calendar.start()
        self.addCleanup(calendar.stop)

    def say(self, text):
        _, self.history, self.state, rows, details, _, button = self.message(text, self.history, self.state)
        return rows, details, button["interactive"]

    def museum_arrival(self):
        self.say("나 국립중앙박물관 가려고")
        self.say("내일 갈 거야. 한 시까지 도착해야 해.")
        self.say("오후야")

    def test_museum_turns_update_gradio_preview_and_text_confirmation_is_idempotent(self):
        route = response({"routes": [{"duration": "3600s"}]})
        groq = MagicMock(return_value=groq_reply({"content": "어떤 일정이나 할 일을 계획할까요?"}))
        maps = MagicMock(return_value=route)
        with patch("requests.post", side_effect=lambda url, **params: (maps if url == ROUTES_API else groq)(**params)):
            _, details, enabled = self.say("나 국립중앙박물관 가려고")
            self.assertIn("**국립중앙박물관 방문**", details)
            self.assertEqual(self.state["draft"].destination, "국립중앙박물관")
            self.assertEqual(self.state["pending"], "basis")
            self.assertFalse(enabled)

            rows, details, enabled = self.say("내일 갈 거야. 한 시까지 도착해야 해.")
            self.assertEqual(rows, [])
            self.assertIn("12월 04일", details)
            self.assertIn("1:00 · 오전/오후 확인 전", details)
            self.assertEqual(self.state["pending"], "arrival_period")
            self.assertIsNone(self.state["draft"].start)
            self.assertNotIn("어디에서", self.state["reply"])
            self.assertFalse(enabled)

            _, details, enabled = self.say("오후야")
            self.assertIn("**도착 목표** 13:00", details)
            self.assertIn("어디에서 출발하나요?", self.state["reply"])
            self.assertNotIn("어떤 교통수단", self.state["reply"])
            self.assertFalse(enabled)

            self.say("지금까지 무슨 계획이야?")
            messages = groq.call_args.kwargs["json"]["messages"]
            context = json.loads(messages[0]["content"].splitlines()[-1])
            self.assertEqual(context["초안"]["destination"], "국립중앙박물관")
            self.assertEqual(context["초안"]["arrival_target"], "13:00:00")
            self.assertIn("오후야", context["최근 사용자 발화"])
            self.assertEqual(context["직전 확인 항목"], "origin")
            self.assertIn("어디에서 출발하나요?", self.state["reply"])

            rows, details, enabled = self.say("오산에서 대중교통으로 갈 거야")
            route_request = maps.call_args.kwargs["json"]
            self.assertEqual(route_request["arrivalTime"], "2026-12-04T04:00:00Z")
            self.assertEqual(route_request["origin"]["address"], "오산")
            self.assertEqual(route_request["destination"]["address"], "국립중앙박물관")
            self.assertEqual(route_request["travelMode"], "TRANSIT")
            self.assertIn("오산 → 국립중앙박물관", details)
            self.assertIn("**교통수단** 대중교통", details)
            self.assertIn("이동이 식사 시간과 겹쳐요", self.state["reply"])
            self.assertEqual([row[0] for row in rows], ["이동"])
            self.assertEqual(rows[0][2:], ["12-04 12:00", "12-04 13:00", "12-04 11:50"])
            self.assertFalse(enabled)
            self.say("이대로 등록해줘")
            self.calendar.post.assert_not_called()

            rows, _, enabled = self.say("도착 후에 먹을래")
            self.assertTrue(enabled)
            self.assertEqual([row[0] for row in rows], ["이동", "식사", "일정"])
            self.assertEqual(rows[1][2:], ["12-04 13:00", "12-04 13:30", "12-04 12:50"])
            self.assertEqual(rows[2][2:4], ["12-04 13:30", "12-04 15:00"])
            draft = self.state["draft"]

            _, _, enabled = self.say("방문 60분으로 바꿔줘")
            self.assertFalse(enabled)
            edited, _, enabled = self.say("네")
            self.assertEqual(edited[:2], rows[:2])
            self.assertEqual(edited[2][3], "12-04 14:30")
            self.assertEqual(self.state["draft"].model_dump(exclude={"visit_minutes"}),
                             draft.model_dump(exclude={"visit_minutes"}))
            self.assertEqual(maps.call_count, 1)
            self.assertTrue(enabled)
            self.say("이동 알림만 20분 전으로 바꿔줘")
            updated, _, enabled = self.say("네")
            self.assertEqual(updated[0][:-1], edited[0][:-1])
            self.assertEqual(updated[0][-1], "12-04 11:40")
            self.assertEqual(updated[1:], edited[1:])
            self.assertTrue(enabled)
            self.calendar.post.assert_not_called()

            _, _, enabled = self.say("이대로 등록해줘")
            self.assertTrue(self.state["saved"])
            self.assertFalse(enabled)
            self.assertEqual(self.calendar.post.call_count, 3)
            self.say("이대로 등록해줘")
            self.assertIn("이미", self.state["reply"])
            self.confirm(self.history, self.state)
            self.assertEqual(self.calendar.post.call_count, 3)

    def test_failed_route_keeps_draft_and_waits_for_manual_duration_and_button(self):
        with patch("sma.agent.read_groq", return_value=(None, "", [], [])), \
                patch("requests.post", return_value=response({"routes": []})) as post:
            self.museum_arrival()
            rows, details, enabled = self.say("오산에서 대중교통으로 갈 거야")
            self.assertFalse(enabled)
            self.assertEqual(rows, [])
            self.assertIn("Google 지도에서 경로 확인", details)
            self.assertIn("경로를 확인할 수 없어요", self.state["reply"])
            self.assertIsNone(self.state["draft"].manual_minutes)
            self.assertIsNone(self.state["plan"])
            self.say("이대로 등록해줘")
            self.confirm(self.history, self.state)
            self.calendar.get.assert_not_called()
            self.calendar.post.assert_not_called()

            rows, details, enabled = self.say("1시간 10분 걸려")
            self.assertIn("70분 · 사용자 입력", details)
            self.assertEqual(rows[0][2:], ["12-04 11:50", "12-04 13:00", "12-04 11:40"])
            self.assertFalse(enabled)
            rows, _, enabled = self.say("출발 전에 밥 먹을래")
            self.assertTrue(enabled)
            self.assertEqual([row[0] for row in rows], ["식사", "이동", "일정"])
            self.assertEqual(rows[0][2:4], ["12-04 11:20", "12-04 11:50"])
            self.assertEqual(rows[2][2], "12-04 13:00")
            self.assertEqual(post.call_count, 1)
            self.calendar.post.assert_not_called()

            _, self.history, self.state, _, _, _, _ = self.confirm(self.history, self.state)
            self.assertTrue(self.state["saved"])
            self.assertEqual(self.calendar.post.call_count, 3)

    @patch("sma.agent.read_groq", return_value=(None, "", [], []))
    def test_departure_time_does_not_answer_arrival_period_and_mode_does_not_fill_origin(self, _groq):
        self.say("나 국립중앙박물관 가려고")
        self.say("오전 9시에 출발할 수 있어. 내일 한 시까지 도착해야 해.")
        self.assertEqual(self.state["pending"], "arrival_period")
        self.assertIsNone(self.state["draft"].start)
        self.assertIsNone(self.state["draft"].arrival_target)
        self.say("대중교통으로 갈 거야")
        self.assertEqual(self.state["pending"], "arrival_period")
        self.say("오후야")
        self.say("대중교통으로 갈 거야")
        self.assertEqual(self.state["draft"].travel, "TRANSIT")
        self.assertIsNone(self.state["draft"].origin)
        self.assertEqual(self.state["pending"], "origin")

    def test_chat_archive_operations_wait_for_approval(self):
        from app import build_app

        settings = Settings()
        workflow = create_workflow(settings, clock=lambda: NOW)

        async def build_demo():
            return build_app(settings)

        with TemporaryDirectory() as directory:
            store = DraftStore(Path(directory) / "test.sqlite3", protect=lambda payload, encrypt: payload)
            with patch("app.create_workflow", return_value=workflow), patch("app.DraftStore", return_value=store), \
                    patch("app.LocalSetup") as setup, patch("app.allowed_request", return_value=True):
                setup.return_value.enabled = True
                setup.return_value.revision = 0
                setup.return_value.current.return_value = settings
                setup.return_value.status.return_value = ""
                demo = asyncio.run(build_demo())
                self.message = next(fn.fn for fn in demo.fns.values() if fn.api_name == "message")
                self.say("내일 오전 7시에 일어날 거니까 알람 맞춰줘")
                self.say("초안 저장해줘")
                self.assertFalse(store.list())
                self.say("네")
                self.assertEqual(len(store.list()), 1)
                self.say("보류해줘")
                self.say("저장한 기상 알림 불러와줘")
                self.assertIsNone(self.state["draft"].title)
                self.say("아니요")
                self.assertIsNone(self.state["draft"].title)
                self.say("저장한 기상 알림 불러와줘")
                self.say("네")
                self.assertEqual(self.state["draft"].title, "기상 알림")
                self.say("저장한 기상 알림 삭제해줘")
                self.assertEqual(len(store.list()), 1)
                self.say("네")
                self.assertFalse(store.list())


if __name__ == "__main__":
    unittest.main()
