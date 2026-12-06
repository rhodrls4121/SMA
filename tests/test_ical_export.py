import re
import unittest
from datetime import datetime, timedelta, timezone

from sma.domain import Entry, KST, Plan
from sma.ical_export import calendar_text


class ExportCalendarTests(unittest.TestCase):
    def sample(self, reminder=15, title="박물관, 준비; 가방\\확인\r\n다음 줄"):
        start = datetime(2027, 1, 2, 9, 30, tzinfo=KST)
        entry = Entry("일정", title, start, start + timedelta(minutes=45), reminder, "오산역")
        return Plan("test-plan", (entry,), (), None)

    def test_utc_alarm_escape_and_crlf(self):
        text = calendar_text(self.sample(), now=datetime(2027, 1, 1, tzinfo=timezone.utc))
        self.assertIn("DTSTART:20270102T003000Z\r\nDTEND:20270102T011500Z", text)
        self.assertIn("TRIGGER:-PT15M", text)
        self.assertIn(r"SUMMARY:박물관\, 준비\; 가방\\확인\n다음 줄", text)
        self.assertIn("LOCATION:오산역", text)
        self.assertNotIn("\n", text.replace("\r\n", ""))
        self.assertEqual(text.count("BEGIN:VEVENT"), 1)

    def test_multibyte_folding_preserves_text_and_stable_uid(self):
        plan = self.sample(reminder=None, title="국립중앙박물관" * 12)
        text = calendar_text(plan)
        self.assertTrue(all(len(line.encode("utf-8")) <= 75 for line in text.split("\r\n")))
        self.assertIn("SUMMARY:" + "국립중앙박물관" * 12, text.replace("\r\n ", ""))
        self.assertEqual(re.search(r"^UID:.+$", text, re.M).group(),
                         re.search(r"^UID:.+$", calendar_text(plan), re.M).group())
        self.assertNotIn("VALARM", text)

    def test_start_reminder_is_zero_offset_and_empty_plan_rejected(self):
        self.assertIn("TRIGGER:PT0M", calendar_text(self.sample(reminder=0)))
        with self.assertRaises(ValueError):
            calendar_text(Plan("no-events", (), (), None))


if __name__ == "__main__":
    unittest.main()
