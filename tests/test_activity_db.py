import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from core.activity_db import ActivityDB


class TestActivityDB(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "test_activity.db"
        self.db = ActivityDB(self.db_path)

    def tearDown(self):
        self.db.close()
        self.temp_dir.cleanup()

    def test_record_and_query_session(self):
        t0 = 1788590000.0
        t1 = 1788590300.0  # 300 seconds (5 min)

        row_id = self.db.record_session(
            app_name="Telegram.exe",
            window_title="Saved Messages",
            exe_path="C:\\Users\\Telegram\\Telegram.exe",
            started_at=t0,
            ended_at=t1,
            emoji_id="5551234"
        )
        self.assertIsNotNone(row_id)

        # Query exact point in time (t0 + 100)
        item = self.db.get_activity_at(t0 + 100)
        self.assertIsNotNone(item)
        self.assertEqual(item["app_name"], "Telegram.exe")
        self.assertEqual(item["window_title"], "Saved Messages")
        self.assertEqual(item["duration_sec"], 300.0)
        self.assertEqual(item["emoji_id"], "5551234")

        # Query time outside interval should return None
        outside = self.db.get_activity_at(t0 - 10)
        self.assertIsNone(outside)

    def test_day_summary_and_timeline(self):
        t0 = 1788590000.0
        # Session 1: Telegram 200s
        self.db.record_session("Telegram.exe", "Chat 1", "path", t0, t0 + 200, "eid1")
        # Session 2: Code 500s
        self.db.record_session("Code.exe", "agent.py", "path", t0 + 200, t0 + 700, "eid2")
        # Session 3: Telegram 100s
        self.db.record_session("Telegram.exe", "Chat 2", "path", t0 + 700, t0 + 800, "eid1")

        # Date string from timestamp
        from datetime import datetime
        date_str = datetime.fromtimestamp(t0).astimezone().strftime("%Y-%m-%d")

        summary = self.db.get_day_summary(date_str)
        self.assertEqual(len(summary), 2)
        # Top app should be Code.exe (500s)
        self.assertEqual(summary[0]["app_name"], "Code.exe")
        self.assertEqual(summary[0]["total_duration"], 500.0)
        # Second app should be Telegram.exe (200 + 100 = 300s, 2 sessions)
        self.assertEqual(summary[1]["app_name"], "Telegram.exe")
        self.assertEqual(summary[1]["total_duration"], 300.0)
        self.assertEqual(summary[1]["sessions_count"], 2)

        # Timeline
        timeline = self.db.get_day_timeline(date_str)
        self.assertEqual(len(timeline), 3)

    def test_midnight_crossing_session_splits_across_days(self):
        from datetime import datetime

        day1 = datetime(2026, 11, 15, 23, 30, 0).astimezone()
        day2_end = datetime(2026, 11, 16, 0, 30, 0).astimezone()
        span_start = datetime(2026, 11, 18, 23, 0, 0).astimezone()
        span_end = datetime(2026, 11, 20, 1, 0, 0).astimezone()

        # Single midnight crossing: 23:30 -> 00:30 (1800s + 1800s)
        self.db.record_session(
            "Code.exe", "Late Work", "C:\\Code.exe", day1.timestamp(), day2_end.timestamp()
        )
        # Multi-day crossing: 23:00 Nov 18 -> 01:00 Nov 20 (3600s, 86400s, 3600s)
        self.db.record_session(
            "Browser.exe", "Docs", "C:\\Browser.exe", span_start.timestamp(), span_end.timestamp()
        )

        sum1 = {r["app_name"]: r for r in self.db.get_day_summary("2026-11-15")}
        sum2 = {r["app_name"]: r for r in self.db.get_day_summary("2026-11-16")}
        sum_m1 = {r["app_name"]: r for r in self.db.get_day_summary("2026-11-18")}
        sum_m2 = {r["app_name"]: r for r in self.db.get_day_summary("2026-11-19")}
        sum_m3 = {r["app_name"]: r for r in self.db.get_day_summary("2026-11-20")}

        self.assertEqual(sum1["Code.exe"]["total_duration"], 1800.0)
        self.assertEqual(sum2["Code.exe"]["total_duration"], 1800.0)
        self.assertEqual(sum_m1["Browser.exe"]["total_duration"], 3600.0)
        self.assertEqual(sum_m2["Browser.exe"]["total_duration"], 86400.0)
        self.assertEqual(sum_m3["Browser.exe"]["total_duration"], 3600.0)

        tl2 = self.db.get_day_timeline("2026-11-16")
        by_app = {r["app_name"]: r for r in tl2}
        self.assertEqual(by_app["Code.exe"]["duration_sec"], 1800.0)
        self.assertEqual(by_app["Code.exe"]["time_str"], "00:00:00")

if __name__ == "__main__":
    unittest.main()


def test_activity_tracker_detects_same_name_pid_reuse(tmp_path):
    from core.activity_logger import ActivityTracker, ProcessInfo

    tracker = ActivityTracker(config={}, log_dir=tmp_path, stop_event=threading.Event())
    previous = {
        777: ProcessInfo(pid=777, ppid=10, name="chrome.exe", exe=None, create_time=1000.0),
    }

    fake_proc = MagicMock()
    fake_proc.info = {"pid": 777, "name": "chrome.exe", "create_time": 2000.0}
    fake_proc.as_dict.return_value = {"ppid": 20, "exe": None, "create_time": 2000.0}

    with patch("core.activity_logger.psutil.process_iter", return_value=[fake_proc]):
        current = tracker._processes(previous)

    assert current[777].create_time == 2000.0
    assert current[777].ppid == 20

def test_activity_db_inserts_unknown_fallback_when_app_name_empty(tmp_path):
    """Verify ActivityDB uses 'unknown' fallback to avoid NOT NULL constraint violations."""
    from datetime import datetime
    db_path = tmp_path / "test_activity.db"
    db = ActivityDB(db_path=db_path)
    now = 1700000000.0
    db.record_session("", window_title="Some Window", exe_path="", started_at=now, ended_at=now + 10.0)

    date_str = datetime.fromtimestamp(now).strftime("%Y-%m-%d")
    summary = db.get_day_summary(date_str)
    assert any(s["app_name"] == "unknown" for s in summary)


def test_explicit_utc_day_bounds_override_local_timezone(tmp_path):
    from datetime import datetime, timedelta, timezone

    moscow = timezone(timedelta(hours=3))
    day_start = datetime(2026, 12, 7, 0, 0, 0, tzinfo=moscow)
    day_end = day_start + timedelta(days=1)

    db = ActivityDB(db_path=tmp_path / "tz_bounds.db")
    try:
        # Session before Moscow midnight (2026-12-06 23:55 MSK -> 20:55 UTC)
        db.record_session("Old.exe", "Prev", "", day_start.timestamp() - 300.0, day_start.timestamp() - 10.0)
        # Session crossing Moscow midnight (2026-12-06 23:59 MSK -> 2026-12-07 00:02 MSK)
        db.record_session("Cross.exe", "Midnight", "", day_start.timestamp() - 60.0, day_start.timestamp() + 120.0, "e1")

        summary = db.get_day_summary(
            "invalid-ignored",
            day_start_ts=day_start.timestamp(),
            day_end_ts=day_end.timestamp(),
        )
        assert [r["app_name"] for r in summary] == ["Cross.exe"]
        assert summary[0]["total_duration"] == 120.0

        timeline = db.get_day_timeline(
            "invalid-ignored",
            day_start_ts=day_start.timestamp(),
            day_end_ts=day_end.timestamp(),
        )
        assert len(timeline) == 1
        assert timeline[0]["app_name"] == "Cross.exe"
        assert timeline[0]["duration_sec"] == 120.0
    finally:
        db.close()


def test_merge_live_session_into_summary_and_timeline():
    from core.activity_db import (
        merge_live_session_into_summary,
        merge_live_session_into_timeline,
    )

    day_start = 1_796_601_000.0
    day_end = 1_796_605_000.0
    base_summary = [{"app_name": "Code.exe", "total_duration": 120.0, "sessions_count": 1, "emoji_id": ""}]
    snapshot = [dict(r) for r in base_summary]
    live = {
        "app_name": "Code.exe",
        "window_title": "main.py",
        "exe_path": "C:\\Code.exe",
        "started_at": day_start - 200.0,
        "ended_at": day_start + 300.0,  # clips to [day_start, day_start + 300] => 300.0s
        "emoji_id": "999",
    }
    merged_summary = merge_live_session_into_summary(base_summary, live, day_start, day_end)
    assert base_summary == snapshot
    assert merged_summary == [
        {"app_name": "Code.exe", "total_duration": 420.0, "sessions_count": 2, "emoji_id": "999"}
    ]

    merged_tl = merge_live_session_into_timeline([], live, day_start, day_end)
    assert len(merged_tl) == 1
    assert merged_tl[0]["active"] is True
    assert merged_tl[0]["duration_sec"] == 300.0

    # Short <0.2s live fragment is ignored
    too_short = merge_live_session_into_summary(
        base_summary,
        {"app_name": "Notepad.exe", "started_at": day_start, "ended_at": day_start + 0.1},
        day_start,
        day_end,
    )
    assert too_short == snapshot


def test_prune_old_sessions_deletes_only_expired_rows(tmp_path):
    now = 1_800_000_000.0
    db = ActivityDB(db_path=tmp_path / "prune.db")
    try:
        db.record_session("Old.exe", "Old", "", now - (35 * 86400.0), now - (31 * 86400.0))
        db.record_session("Fresh.exe", "Fresh", "", now - 3600.0, now - 100.0)

        assert db.prune_old_sessions(0, now=now) == 0
        assert db.prune_old_sessions(True, now=now) == 0  # type: ignore[arg-type]

        deleted = db.prune_old_sessions(30, now=now)
        assert deleted == 1

        remaining = db.get_day_summary(
            "fresh",
            day_start_ts=now - (40 * 86400.0),
            day_end_ts=now + 60.0,
        )
        assert [r["app_name"] for r in remaining] == ["Fresh.exe"]
    finally:
        db.close()


def test_agent_handle_activity_query_includes_live_session_and_explicit_bounds(tmp_path):
    import json

    from agent import PCControlAgent

    db = ActivityDB(db_path=tmp_path / "agent_act.db")
    try:
        day_start = 1_796_600_000.0
        day_end = day_start + 86400.0
        db.record_session("Chrome.exe", "Tab", "", day_start + 100.0, day_start + 200.0, "e_chrome")

        agent = PCControlAgent.__new__(PCControlAgent)
        agent.state_lock = threading.Lock()
        agent.mqtt = MagicMock()
        agent.current_session_app = "Code.exe"
        agent.current_session_title = "agent.py"
        agent.current_session_exe = "C:\\Code.exe"
        agent.current_session_start = day_start + 500.0
        agent.current_session_emoji_id = "e_code"

        req_payload = json.dumps({
            "id": "act-test-1",
            "type": "summary",
            "val": "2026-12-07",
            "day_start_ts": day_start,
            "day_end_ts": day_end,
        })
        with patch("core.activity_db.get_activity_db", return_value=db), \
             patch("desktop.telemetry.time.time", return_value=day_start + 620.0):
            agent._handle_activity_query(req_payload)

        agent.mqtt.publish.assert_called_once()
        published_payload = json.loads(agent.mqtt.publish.call_args.kwargs["payload"])
        assert published_payload["req"]["id"] == "act-test-1"
        by_app = {r["app_name"]: r for r in published_payload["result"]}
        assert by_app["Chrome.exe"]["total_duration"] == 100.0
        assert by_app["Code.exe"]["total_duration"] == 120.0
        # Live session must NOT have been flushed into SQLite
        db_only = {r["app_name"]: r for r in db.get_day_summary("2026-12-07", day_start_ts=day_start, day_end_ts=day_end)}
        assert "Code.exe" not in db_only
    finally:
        db.close()


def test_handle_activity_query_does_not_double_count_flushed_live_session(tmp_path):
    import json

    from core.activity_db import ActivityDB
    from desktop.mqtt_runtime import handle_activity_query

    db_path = tmp_path / "race.db"
    db = ActivityDB(db_path)
    day_start = 1_765_065_600.0
    day_end = day_start + 86400.0
    sess_start = day_start + 300.0
    sess_end = sess_start + 11.0
    live_snap = {
        "app_name": "Code.exe",
        "window_title": "main.py",
        "exe_path": "C:\\Code.exe",
        "started_at": sess_start,
        "ended_at": sess_end,
        "emoji_id": "",
    }

    try:
        class _RaceAgent:
            def __init__(self):
                self.mqtt = MagicMock()

            def snapshot_active_session(self):
                # Session gets flushed into SQLite right after snapshot, before DB summary query finishes
                db.record_session("Code.exe", "main.py", "C:\\Code.exe", sess_start, sess_end, "")
                return dict(live_snap)

        agent = _RaceAgent()
        req = json.dumps({
            "id": "race-1",
            "type": "summary",
            "val": "2026-12-07",
            "day_start_ts": day_start,
            "day_end_ts": day_end,
        })
        with patch("core.activity_db.get_activity_db", return_value=db):
            handle_activity_query(agent, req)

        payload = json.loads(agent.mqtt.publish.call_args.kwargs["payload"])
        assert payload["result"][0]["app_name"] == "Code.exe"
        assert payload["result"][0]["total_duration"] == 11.0
    finally:
        db.close()
