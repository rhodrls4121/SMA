import unittest
from datetime import date, datetime, time, timedelta
from unittest.mock import MagicMock, patch

from requests import Timeout

from sma.agent import TOOL_NAME, create_workflow
from sma.config import Settings
from sma.domain import KST, Draft, Route, UserError, make_plan
from sma.providers import GoogleCalendar, calendar_event, lookup_route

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


def tool_reply(fields):
    return response({"message": {"tool_calls": [
        {"function": {"name": TOOL_NAME, "arguments": fields}}
    ]}})


class ScheduleTests(unittest.TestCase):
    def test_clarify_then_confirm_from_real_api_contracts(self):
        config = Settings(maps_key="unit-test-key", calendar_id="test-calendar")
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
            tool_reply(initial), tool_reply({"origin": "오산역", "destination": "수원역"}), route
        ]) as http_post, patch.object(GoogleCalendar, "session", return_value=fake_session):
            state = app.invoke({"action": "message", "text": "내일 14:00~15:00 팀 발표, 대중교통으로 가"})
            self.assertIn("출발", state["reply"])
            self.assertIsNone(state["plan"])
            self.assertEqual(http_post.call_count, 1)
            self.assertIn(TOOL_NAME, http_post.call_args.kwargs["json"]["tools"][0]["function"]["name"])

            state = app.invoke({**state, "action": "message", "text": "오산역에서 수원역"})
            self.assertEqual(len(state["plan"].entries), 4)
            travel = state["plan"].entries[2]
            self.assertEqual(travel.start.strftime("%H:%M"), "13:11")
            self.assertEqual(travel.notify_at.strftime("%H:%M"), "13:01")
            self.assertEqual(http_post.call_args.kwargs["json"]["arrivalTime"], "2026-12-04T04:50:00Z")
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

    def test_ollama_timeout_does_not_offer_save(self):
        app = create_workflow(Settings(), clock=lambda: NOW)
        with patch("requests.post", side_effect=Timeout()):
            state = app.invoke({"action": "message", "text": "일정"})
        self.assertIn("응답 시간이", state["reply"])
        self.assertIsNone(state["plan"])

    def test_friday_trip_keeps_partial_draft_and_accepts_spoken_correction(self):
        app = create_workflow(Settings(), clock=lambda: NOW)
        with patch("requests.post", side_effect=[
            tool_reply({"title": "본가 이동", "date": "2026-11-27", "start": "06:00", "basis": "event"}),
            response({"message": {"content": "언제 출발하나요?"}}),
        ]) as call:
            state = app.invoke({"action": "message", "text": "나 금요일에 본가내려가"})
            self.assertEqual(state["draft"].date, date(2026, 12, 4))
            self.assertEqual(state["draft"].basis, "departure")
            self.assertIsNone(state["draft"].start)
            self.assertIn("출발할", state["reply"])
            self.assertTrue(state["draft"].tasks)

            corrected = app.invoke({**state, "text": "내일이 금요일인데, 본가 내려갈 거야"})
            self.assertEqual(corrected["draft"].date, date(2026, 12, 4))
            self.assertIn("출발할", corrected["reply"])
            messages = call.call_args.kwargs["json"]["messages"]
            self.assertEqual(messages[-2]["role"], "tool")
            self.assertIn("추가 정보 필요", messages[-2]["content"])

            later = app.invoke({**corrected, "text": "12월 4일 저녁 6시야"})
            self.assertEqual(later["draft"].start, time(18))
            self.assertIsNone(later["draft"].end)
            self.assertIn("교통수단", later["reply"])
            self.assertEqual(call.call_count, 2)

    def test_task_proposal_and_edit_before_dates_or_lookup(self):
        app = create_workflow(Settings(), clock=lambda: NOW)
        with patch("requests.post", side_effect=[
            tool_reply({"title": "팀플 준비", "tasks": [{"title": "자료 조사", "minutes": 30},
                                                      {"title": "슬라이드", "minutes": 30}]}),
            tool_reply({"tasks": [{"title": "자료 조사", "minutes": 45}]}),
        ]), patch.object(GoogleCalendar, "busy") as busy, patch.object(GoogleCalendar, "save") as save:
            state = app.invoke({"action": "message", "text": "팀플 준비해야 해"})
            self.assertEqual(len(state["draft"].tasks), 2)
            self.assertIn("언제", state["reply"])
            edited = app.invoke({**state, "text": "슬라이드 준비 빼고 자료 조사를 45분으로 바꿔줘"})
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
        app = create_workflow(Settings(), clock=lambda: NOW)
        with patch("requests.post", return_value=tool_reply({**DRAFT, "manual_minutes": 45})) as call:
            state = app.invoke({"action": "message", "text": "내일 14:00~15:00 팀 발표, 대중교통으로 가"})
        self.assertEqual(call.call_count, 1)
        self.assertIsNone(state["draft"].origin)
        self.assertIsNone(state["draft"].destination)
        self.assertIsNone(state["draft"].manual_minutes)

    def test_calendar_read_failure_allows_preview_but_blocks_registration(self):
        fields = {**DRAFT, "travel": "NONE", "tasks": []}
        app = create_workflow(Settings(), clock=lambda: NOW)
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
        app = create_workflow(Settings(), clock=lambda: NOW)
        with patch("requests.post", side_effect=[
            response({"message": {"content": "안녕하세요!"}}),
            response({"message": {"content": '<tool_call>{"name":"update_schedule_draft","arguments":{"title":"팀 발표"}}</tool_call>'}}),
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
        app = create_workflow(Settings(), clock=lambda: now)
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


if __name__ == "__main__":
    unittest.main()
