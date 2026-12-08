
import json
import unittest
from datetime import date, datetime, time
from unittest.mock import patch

from sma.agent import SAMPLE_REQUEST, create_workflow, manual_duration, ollama_request
from sma.config import Settings
from sma.domain import KST, Route, UserError
from sma.local_setup import normalize_places

NOW = datetime(2026, 12, 3, 10, tzinfo=KST)


class ConversationRegressionTests(unittest.TestCase):
    def setUp(self):
        self.workflow = create_workflow(Settings(), clock=lambda: NOW)
        self.state = {}
        model = patch("sma.agent.read_ollama")
        self.model = model.start()
        self.model.return_value = (None, "", [], [])
        self.addCleanup(model.stop)
        calendar = patch("sma.agent.GoogleCalendar.busy", side_effect=UserError("캘린더 연결 필요"))
        self.calendar = calendar.start()
        self.addCleanup(calendar.stop)
        write = patch("sma.agent.GoogleCalendar.save")
        self.write = write.start()
        self.addCleanup(write.stop)
        self.addCleanup(self.write.assert_not_called)

    def say(self, text):
        self.state = self.workflow.invoke({**self.state, "action": "message", "text": normalize_places(text)})
        return self.state["draft"]

    def museum(self):
        self.say("내일 국중박 가려고")
        self.say("오후 1시까지")
        self.say("오산")
        return self.say("대중교통")

    def test_direct_trip_reaches_manual_duration_and_preserves_grounded_fields(self):
        self.model.return_value = (None, "", ["Ollama 응답"], [])
        trip = self.say("내일 국중박 가려고")
        self.assertEqual((trip.date, trip.basis, trip.destination), (date(2026, 12, 4), "travel", "국립중앙박물관"))
        self.assertEqual(self.state["pending"], "basis")
        self.assertEqual(self.state["trace"][:2], ["Ollama 응답", "규칙으로 입력 보완"])
        trip = self.say("한 시까지")
        self.assertIsNone(trip.arrival_target)
        self.assertEqual(self.state["pending"], "arrival_period")
        self.say("오후야")
        self.say("오산")
        self.say("대중교통")
        self.assertEqual(self.state["pending"], "manual_minutes")
        trip = self.say("한 2시간 걸려")
        self.assertEqual((trip.origin, trip.manual_minutes, trip.arrival_target), ("오산", 120, time(13)))
        self.assertEqual(self.state["travel_preview"].route.source, "사용자 입력")
        self.assertEqual(self.model.call_count, 6)

    def test_arrival_basis_and_ambiguous_time_answer_keep_the_active_trip(self):
        self.model.return_value = ({"intent": "new", "kind": "movement", "title": "서울행", "destination": "", "travel": ""}, "", [], [])
        trip = self.say("야 나 서울갈려고")
        self.assertEqual(self.state["pending"], "basis")
        request = ollama_request({**self.state, "text": "도착으로 1시까지"}, trip, NOW, Settings())
        context = json.loads(request["messages"][0]["content"].splitlines()[-1])
        self.assertEqual(context["현재 대화 주제"], "서울행")
        self.assertEqual(context["시각 힌트"], {"확정 표기": [], "오전·오후 확인 필요": "1시"})
        for text in ("도착으로 1시까지", "도착 기준으로 한 시까지"):
            with self.subTest(text=text):
                draft = self.say(text)
                self.assertEqual((draft.title, draft.destination, draft.basis), ("서울행", "서울", "arrival"))
                self.assertEqual(draft.ambiguous_arrival, time(1))
                self.assertIsNone(draft.arrival_target)
                self.assertEqual(self.state["pending"], "arrival_period")
                self.assertFalse(self.state.get("paused_drafts"))
        self.assertEqual(self.say("오후").arrival_target, time(13))
        self.assertEqual(self.state["pending"], "date")
        self.assertEqual(self.model.call_count, 4)
        self.assertEqual(self.model.call_args_list[1].args[0]["pending"], "basis")

    def test_arrive_by_trip_uses_calculated_departure_as_the_alarm(self):
        self.say("내일 알람 맞춰줘")
        trip = self.say("내일 2시까지 오산에서 서울가야하는데 출발시간에 알람맞춰줘")
        self.assertEqual((trip.origin, trip.destination, trip.basis, trip.route_alarm), ("오산", "서울", "arrival", "departure"))
        self.assertEqual(trip.ambiguous_arrival, time(2))
        self.assertFalse(trip.alarm_only)
        self.assertEqual(self.state["pending"], "arrival_period")
        self.assertTrue(self.state["paused_drafts"][0]["draft"].alarm_only)
        self.assertEqual(self.say("오후").arrival_target, time(14))
        self.assertEqual(self.state["pending"], "travel")
        self.calendar.return_value = []
        self.calendar.side_effect = None
        with patch("sma.agent.lookup_route", return_value=Route(60, "Google Maps Routes API")):
            trip = self.say("대중교통")
            self.assertEqual(self.state["pending"], "meal")
            self.say("식사 생략")
        entries = self.state["plan"].entries
        self.assertEqual(len(entries), 1)
        self.assertEqual((entries[0].start.time(), entries[0].end.time(), entries[0].notify_at.time()),
                         (time(13), time(14), time(13)))

    def test_timed_presentation_survives_a_movement_only_tool_call(self):
        self.model.return_value = ({
            "kind": "movement",
            "origin": "서울역", "destination": "서울대학교", "tasks": [{"title": "발표 준비", "minutes": 30}],
        }, "", [], [])
        draft = self.say(SAMPLE_REQUEST)
        self.assertEqual((draft.title, draft.start, draft.end), ("팀 발표", time(14), time(15)))
        self.assertEqual(draft.travel, "TRANSIT")
        self.assertTrue(draft.activity_at_destination)
        self.assertIsNone(draft.origin)
        self.assertIsNone(draft.destination)
        self.assertEqual(self.state["pending"], "basis")
        self.say("오산역에서 수원역까지 갈 거야")
        draft = self.say("오후 1시 45분까지 도착")
        self.assertEqual((draft.origin, draft.destination, draft.arrival_target), ("오산역", "수원역", time(13, 45)))
        self.assertEqual((draft.start, draft.end), (time(14), time(15)))

    def test_trip_arrival_alarm_preserves_the_unassigned_time_and_uses_the_eta(self):
        trip = self.say("내일 11시에 오산에서 서울가는데 도착시간에 알람 맞춰줘")
        self.assertEqual((trip.basis, trip.ambiguous_unassigned, trip.route_alarm), ("travel", time(11), "arrival"))
        self.assertEqual(self.state["pending"], "basis")
        self.assertEqual(self.say("오산에서 서울가는데 얼마 걸려"), trip)
        self.assertIn("교통수단", self.state["reply"])
        self.say("출발 기준")
        self.assertEqual(self.state["pending"], "start_period")
        self.assertEqual(self.say("오전").start, time(11))
        self.calendar.side_effect = None
        self.calendar.return_value = []
        with patch("sma.agent.lookup_route", return_value=Route(45, "Google Maps Routes API")):
            self.say("대중교통")
        journey, arrival_alarm = self.state["plan"].entries
        self.assertIsNone(journey.notify_at)
        self.assertEqual(arrival_alarm.notify_at, journey.end)
        self.assertEqual(arrival_alarm.start.time(), time(11, 45))

    def test_model_cannot_switch_topics_from_a_followup_without_grounded_evidence(self):
        trip = self.say("내일 국중박 가려고")
        self.model.return_value = ({"intent": "new", "kind": "movement", "title": "저녁", "topic_evidence": "저녁 약속"}, "", [], [])
        self.assertEqual(self.say("저녁쯤"), trip)
        self.assertFalse(self.state.get("paused_drafts"))
        self.assertIn("별도 일정", self.state["reply"])

    def test_model_opens_a_new_topic_from_an_explicit_activity(self):
        trip = self.say("야 나 서울갈려고")
        self.model.reset_mock()
        self.model.return_value = ({"intent": "new", "kind": "activity", "title": "기타 레슨",
                                    "topic_evidence": "기타 레슨을 받을래"}, "", [], [])

        lesson = self.say("금요일에 기타 레슨을 받을래")

        self.assertEqual((lesson.title, lesson.date, lesson.travel), ("기타 레슨", date(2026, 12, 4), "NONE"))
        self.assertEqual(self.state["paused_drafts"][0]["draft"], trip)
        self.assertEqual(self.model.call_count, 2)
        self.assertEqual(self.model.call_args_list[0].args[1], trip)
        self.assertIsNone(self.model.call_args.args[1].title)
        self.assertEqual(self.model.call_args.args[0], {"text": "금요일에 기타 레슨을 받을래"})

    def test_correction_does_not_mutate_destination_or_keep_stale_route_duration(self):
        self.museum()
        self.say("한 2시간 걸려")
        proposed = self.say("아니, 평택에서 갈 거야")
        self.assertEqual(proposed.origin, "오산")
        corrected = self.say("네")
        self.assertEqual((corrected.origin, corrected.destination, corrected.arrival_target),
                         ("평택", "국립중앙박물관", time(13)))
        self.assertIsNone(corrected.manual_minutes)
        self.assertEqual(self.state["pending"], "manual_minutes")
        self.assertEqual(self.say("평택 말고 수원으로 바꿔줘").origin, "평택")
        corrected = self.say("네")
        self.assertEqual((corrected.origin, corrected.destination), ("수원", "국립중앙박물관"))
        self.assertIsNone(self.state["plan"])
        self.assertEqual(self.model.call_args.args[0]["text"], "평택 말고 수원으로 바꿔줘")

    def test_three_drafts_survive_and_model_does_not_receive_old_context_on_switch(self):
        self.museum()
        self.say("한 2시간 걸려")
        museum = self.state["draft"]
        self.say("나 내일까지 등록금 내야 돼")
        tuition = self.say("오후 4시까지")
        task = self.say("목요일에 팀플 준비해야 해")
        self.assertEqual(task.title, "팀플 준비")
        self.assertEqual([slot["draft"] for slot in self.state["paused_drafts"]], [tuition, museum])
        sent_state, sent_draft = self.model.call_args.args[:2]
        self.assertEqual(set(sent_state), {"text"})
        self.assertIsNone(sent_draft.title)
        self.assertEqual(self.say("보류 2번 이어서"), task)
        resumed = self.say("네")
        self.assertEqual(resumed, museum)
        self.assertEqual([slot["draft"] for slot in self.state["paused_drafts"]], [task, tuition])
        self.say("보류 2번 이어서")
        self.assertEqual(self.say("네"), tuition)
        self.say("이전 일정 이어서")
        self.assertEqual(self.say("네"), museum)
        self.assertEqual(len(self.state["paused_drafts"]), 2)

    def test_tuition_deadline_does_not_fill_event_slot_and_validates_late_start(self):
        draft = self.say("나 내일까지 등록금 내야 돼")
        self.assertEqual(draft.due_date, date(2026, 12, 4))
        self.assertIsNone(draft.date)
        self.assertIsNone(draft.start)
        self.assertIn("몇 시까지", self.state["reply"])
        draft = self.say("오후 4시까지")
        self.assertEqual(draft.due_time, time(16))
        self.assertIsNone(draft.start)
        self.assertEqual(self.state["pending"], "date")
        self.say("내일")
        self.say("오후 5시")
        self.assertIn("마감 뒤", self.state["reply"])
        self.calendar.assert_not_called()

    def test_real_assignment_transcript_keeps_deadline_start_and_alarm_separate(self):
        trip = self.museum()
        draft = self.say("아 그리고 나 내일까지 과제해야해")
        self.assertEqual((draft.title, draft.due_date, draft.travel), ("과제", date(2026, 12, 4), "NONE"))
        self.assertIsNone(draft.date)
        self.assertIn("마감", self.state["reply"])
        for text in ("시작은 모르고 내일 자정까지야", "내일자정까지"):
            draft = self.say(text)
            self.assertTrue(draft.start_unknown)
            self.assertTrue(draft.due_midnight_ambiguous)
            self.assertEqual(self.state["pending"], "deadline_midnight")
            self.assertIsNone(draft.due_time)
        for text in ("내일 00시까지", "아니 그떄까지 해야한다고", "아니 시작은 모른다고"):
            draft = self.say(text)
            self.assertEqual((draft.due_date, draft.due_time), (date(2026, 12, 4), time(0)))
            self.assertIsNone(draft.start)
            self.assertIsNone(draft.end)
            self.assertNotIn("몇 시에 시작", self.state["reply"])
        draft = self.say("하 내일 오전1시에 과제 시작알람 맞춰줘")
        self.assertEqual((draft.task_reminder_date, draft.task_reminder_time), (date(2026, 12, 4), time(1)))
        self.assertIsNone(draft.start)
        self.assertIsNone(self.state["plan"])
        self.assertIn("잡지 않았어요", self.state["reply"])
        for text in ("과젠데 이동이 어딨어", "없다고", "없어", "없다", "온라인"):
            draft = self.say(text)
            self.assertEqual(draft.travel, "NONE")
            self.assertNotIn("이동 수단", self.state["reply"])
            self.assertIsNone(self.state["plan"])
        self.assertEqual(self.state["paused_drafts"][0]["draft"], trip)
        self.calendar.assert_not_called()

    def test_valid_alarm_only_has_no_fabricated_work_period_or_early_notification(self):
        self.say("나 내일까지 과제해야 해")
        self.say("내일 00시까지")
        self.calendar.side_effect = None
        self.calendar.return_value = []
        draft = self.say("오늘 오후 9시에 과제 시작알람 맞춰줘")
        self.assertTrue(self.state["calendar_checked"])
        self.assertIsNone(draft.start)
        self.assertIsNone(draft.end)
        plan = self.state["plan"]
        self.assertEqual(len(plan.entries), 1)
        self.assertEqual(plan.entries[0].kind, "알림")
        self.assertEqual(plan.entries[0].notify_at.time(), time(21))
        self.assertEqual(plan.table()[0][2:], ["12-03 21:00", "—", "12-03 21:00"])
        self.write.assert_not_called()

    def test_assignment_midnight_submission_and_start_advance_without_repeating_questions(self):
        self.say("나 금요일까지 과제해야해")
        self.say("날바뀔때")
        self.assertEqual(self.state["pending"], "deadline_midnight")
        self.assertIn("그날 끝", self.state["reply"])
        draft = self.say("24시")
        self.assertEqual((draft.due_date, draft.due_time), (date(2026, 12, 5), time(0)))
        self.assertEqual(self.state["pending"], "task_schedule")
        previous = self.state["reply"]
        self.assertEqual(self.say("00시'"), draft)
        self.assertNotEqual(self.state["reply"], previous)
        self.assertEqual(self.say("00시"), draft)
        self.assertIn("보류", self.state["reply"])

        draft = self.say("2시간전에는 올려야지")
        self.assertEqual(draft.submission_at(), datetime(2026, 12, 4, 22, tzinfo=KST))
        self.assertIsNone(draft.origin)
        self.assertIsNone(draft.start)
        self.assertIsNone(draft.task_reminder_time)
        self.assertIn("제출 목표", self.state["reply"])
        self.assertEqual(self.say("납부가 뭐야"), draft)
        self.assertIn("과제를 제출", self.state["reply"])

        draft = self.say("하루전에는 시작해야할거같아")
        self.assertEqual(draft.date, date(2026, 12, 4))
        self.assertIsNone(draft.start)
        self.assertEqual(self.state["pending"], "start")
        previous = self.state["reply"]
        self.assertEqual(self.say("하루전"), draft)
        self.assertNotEqual(self.state["reply"], previous)
        self.assertIn("오후 2시", self.state["reply"])
        self.assertEqual(self.say("하루전"), draft)
        self.assertIn("보류", self.state["reply"])

        self.calendar.side_effect = None
        self.calendar.return_value = []
        self.say("오후 4시")
        self.say("두 시간")
        self.assertEqual([entry.kind for entry in self.state["plan"].entries][-2:], ["일정", "제출"])
        self.assertEqual(self.state["plan"].entries[-1].start, draft.submission_at())

    def test_asking_for_midnight_period_does_not_apply_bare_zero_to_either_date(self):
        self.say("금요일까지 보고서 작성해야 해")
        self.say("자정")
        draft = self.say("00시")
        self.assertIsNone(draft.due_time)
        self.assertEqual(self.state["pending"], "deadline_midnight")
        draft = self.say("그날 시작")
        self.assertEqual((draft.due_date, draft.due_time), (date(2026, 12, 4), time(0)))
        draft = self.say("마감 하루 전")
        self.assertEqual(draft.date, date(2026, 12, 3))
        self.assertEqual(self.state["pending"], "start")

    def test_alarm_without_subtasks_pauses_and_deletes_only_after_approval(self):
        self.calendar.side_effect = None
        self.calendar.return_value = []
        draft = self.say("내일 오전 7시에 일어날 거니까 알람 맞춰줘")
        self.assertTrue(draft.alarm_only)
        self.assertEqual(draft.tasks, [])
        self.assertEqual([e.kind for e in self.state["plan"].entries], ["알림"])
        self.say("이 일정 보류해줘")
        self.assertEqual(self.state["paused_drafts"][0]["draft"], draft)
        self.say("보류 1번 삭제해줘")
        self.say("아니요")
        self.assertEqual(len(self.state["paused_drafts"]), 1)
        self.say("보류 1번 삭제해줘")
        self.say("네")
        self.assertFalse(self.state["paused_drafts"])

    def test_non_meal_travel_and_two_sequential_followups(self):
        self.calendar.side_effect = None
        self.calendar.return_value = []
        self.say("내일 부산으로 여행 갈 거야")
        self.say("오전 10시에 출발")
        self.say("대중교통")
        self.say("오산역")
        self.say("30분 걸려")
        self.assertEqual(self.state["pending"], "followup")
        self.say("다음 날 돌아올 거야")
        self.say("오후 3시에 출발")
        self.say("대중교통")
        self.say("부산역")
        self.say("오산역")
        self.say("40분 걸려")
        self.say("그다음 은행에 갈 거야")
        self.say("모레 오후 4시에 출발")
        self.say("도보")
        self.say("오산역")
        draft = self.say("10분 걸려")
        self.assertEqual(len(draft.followups), 2)
        self.assertEqual(self.state["plan"].entries[-1].start.time(), time(16))
        self.assertTrue(all(e.kind != "식사" for e in self.state["plan"].entries))

    def test_place_activity_asks_basis_and_group_confirmation(self):
        self.model.return_value = ({"intent": "new", "kind": "destination_activity", "title": "친구와 점심",
                                    "destination": "강남역", "group": True}, "", [], [])
        draft = self.say("내일 강남역에서 친구랑 점심 먹을 거야")
        self.assertEqual((draft.basis, draft.destination, draft.origin), ("travel", "강남역", None))
        self.assertEqual(self.state["pending"], "basis")
        self.say("오후 1시까지 도착")
        self.say("오산역")
        self.say("대중교통")
        self.assertEqual(self.state["pending"], "visit_minutes")
        self.say("45분")
        self.assertEqual(self.state["pending"], "group_status")
        self.assertIn("전날", self.state["reply"])
        self.say("아직 안 잡았어")
        self.say("30분 걸려")
        self.assertEqual(self.state["pending"], "meal")

    def test_overnight_appointment_keeps_its_start_and_links_the_return_trip(self):
        self.model.return_value = ({"intent": "new", "kind": "activity", "title": "술약속", "group": True}, "", [], [])
        self.say("나 토요일에 애들이랑 술약속")
        self.assertEqual(self.state["pending"], "start")
        draft = self.say("7시")
        self.assertIsNone(draft.start)
        self.assertEqual(self.state["pending"], "start_period")
        self.assertIn("오전인가요, 오후인가요", self.state["reply"])
        self.say("7시")
        self.say("오후 7시")
        draft = self.say("다음날 새벽4시")
        self.assertEqual((draft.date, draft.start, draft.end_date, draft.end), (date(2026, 12, 5), time(19), date(2026, 12, 6), time(4)))
        self.assertFalse(self.state.get("approval"))
        self.say("본가로 내려가야해")
        self.assertIn("뒤에 본가로 이동", self.state["reply"])
        draft = self.say("기존일정")
        self.assertEqual((draft.followups[0].destination, draft.followups[0].date), ("본가", date(2026, 12, 6)))
        self.say("본가로 가야한다니까?")
        self.assertIn("약속 뒤에 이어지는", self.state["reply"])
        draft = self.say("출발지는 오산")
        self.assertIsNone(draft.origin)
        self.assertEqual(draft.followups[0].origin, "오산")
        self.assertIn("출발지 오산", self.state["reply"])
        self.say("이동시간은/")
        self.assertIn("본가 이동", self.state["reply"])
        self.assertIn("가까운 역", self.state["reply"])
        self.assertNotIn("끝나나요", self.state["reply"])
        self.say("교통수단은")
        self.assertEqual(self.state["pending"], "travel")
        self.say("대중교통")
        self.say("출발 기준")
        self.say("새벽 5시")
        self.say("수원역")
        self.assertEqual(self.state["pending"], "group_status")
        self.say("아직 안 잡았어")
        self.assertEqual(self.state["pending"], "manual_minutes")
        self.calendar.side_effect = None
        self.calendar.return_value = []
        self.say("45분 걸려")
        appointment, movement = self.state["plan"].entries
        self.assertEqual((appointment.start.day, appointment.end.day, movement.start.day), (5, 6, 6))
        self.assertEqual((appointment.end.time(), movement.start.time(), movement.end.time()), (time(4), time(5), time(5, 45)))
        self.say("이동시간은?")
        self.assertIn("45분", self.state["reply"])

    def test_unknown_end_can_be_deferred_and_early_same_day_end_does_not_overwrite_draft(self):
        self.model.return_value = ({"intent": "new", "kind": "activity", "title": "술약속", "group": True}, "", [], [])
        self.say("토요일에 술약속")
        self.say("오후 7시")
        self.assertIsNone(self.say("오후 4시").end)
        self.assertIn("다음 날", self.state["reply"])
        self.assertTrue(self.say("끝나는 시간 미정").end_unknown)
        self.say("아직 안 잡았어")
        self.assertEqual(self.state["pending"], "end_optional")
        draft = self.say("끝나고 본가로 갈 거야")
        self.assertEqual(draft.followups[0].destination, "본가")
        self.assertEqual(self.state["step"], 1)
        self.assertEqual(self.say("다음날 오전 4시"), draft)
        self.assertIn("약속 종료인지", self.state["reply"])
        draft = self.say("약속 종료 다음날 오전 4시")
        self.assertEqual((draft.end, draft.end_date, draft.end_unknown), (time(4), date(2026, 12, 6), False))

    def test_duration_parser_rejects_ambiguous_and_unrelated_number(self):
        self.assertEqual(manual_duration("한 두 시간 걸려", "manual_minutes"), None)
        self.assertEqual(manual_duration("해 뜨기 2시간", "manual_minutes"), None)
        self.assertEqual(manual_duration("2시간 전에 알려줘", "manual_minutes"), None)
        self.assertEqual(manual_duration("지도에서 보니 한 2시간 정도 걸려요.", "manual_minutes"), 120)
        self.assertEqual(manual_duration("1시간 10분 걸려", "manual_minutes"), 70)


if __name__ == "__main__":
    unittest.main()
