import json
import tempfile
import threading
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from core.activity_logger import ActivityRecorder
from core.activity_db import ActivityDB


class TestActivityLogging(unittest.TestCase):
    def test_recorder_writes_structured_json_line(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "activity.jsonl"
            recorder = ActivityRecorder(path, retention_days=2)
            recorder.emit("foreground", process="example.exe", title="Example")
            recorder.close()

            event = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(event["event"], "foreground")
            self.assertEqual(event["process"], "example.exe")
            self.assertEqual(event["title"], "Example")
            self.assertIn("ts", event)
            self.assertIn("epoch", event)

    def test_report_filters_interval(self):
        with tempfile.TemporaryDirectory() as directory:
            db = ActivityDB(Path(directory) / "activity.db")
            try:
                now = datetime.now().astimezone().replace(hour=12, minute=0, second=0, microsecond=0)
                yesterday = now - timedelta(days=1)
                tomorrow = now + timedelta(days=1)
                for name, moment in (("old", yesterday), ("wanted", now), ("new", tomorrow)):
                    db.record_session(name, name, None, moment.timestamp(), moment.timestamp() + 60)
                events = db.get_day_timeline(now.strftime("%Y-%m-%d"))
                self.assertEqual([event["app_name"] for event in events], ["wanted"])
            finally:
                db.close()

    def test_day_bounds_follow_local_calendar(self):
        start, end = ActivityDB._day_bounds_ts("2026-08-14")
        self.assertEqual(datetime.fromtimestamp(start).astimezone().date().isoformat(), "2026-08-14")
        self.assertEqual(datetime.fromtimestamp(end).astimezone().date().isoformat(), "2026-08-15")


if __name__ == "__main__":
    unittest.main()
