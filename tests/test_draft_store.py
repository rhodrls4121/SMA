from datetime import date, datetime, time
from unittest import TestCase
from unittest.mock import patch

from sma.agent import create_workflow, pause_active
from sma.config import Settings
from sma.domain import Draft, KST


class DraftRestoreTests(TestCase):
    def test_restore_does_not_call_model_or_external_apis(self):
        now = datetime(2026, 12, 6, 10, tzinfo=KST)
        draft = Draft(title="회귀 테스트 회의", date=date(2026, 12, 8),
                      start=time(13), end=time(14), travel="NONE")
        engine = create_workflow(Settings(), clock=lambda: now)
        with patch("sma.agent.read_ollama") as llm, patch("sma.agent.lookup_route") as route, \
                patch("sma.agent.GoogleCalendar.busy") as busy, patch("sma.agent.GoogleCalendar.save") as save:
            result = engine.invoke({"action": "restore", "now": now, "draft": draft})
            self.assertEqual(result["draft"], draft)
            self.assertTrue(result["ready"])
            self.assertFalse(result.get("plan"))
            for mock in (llm, route, busy, save):
                mock.assert_not_called()

    def test_restore_recovers_pending_deadline(self):
        now = datetime(2026, 12, 6, 10, tzinfo=KST)
        draft = Draft(title="회귀 테스트 과제", due_date=date(2026, 12, 8))
        engine = create_workflow(Settings(), clock=lambda: now)
        result = engine.invoke({"action": "restore", "now": now, "draft": draft})
        self.assertEqual(result["pending"], "deadline_time")

    def test_pausing_retains_saved_identity(self):
        state = {"draft": Draft(title="기존 일정"), "archive_ref": ("id", 3)}
        self.assertEqual(pause_active(state)[0]["archive_ref"], ("id", 3))
