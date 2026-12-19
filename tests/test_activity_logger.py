import json
import threading
from datetime import datetime, timedelta
from unittest.mock import MagicMock

from core.activity_db import ActivityDB
from core.activity_logger import ActivityRecorder, ActivityTracker, ProcessInfo


def test_recorder_writes_structured_json_line(tmp_path):
    path = tmp_path / "activity.jsonl"
    recorder = ActivityRecorder(path, retention_days=2)
    recorder.emit("foreground", process="example.exe", title="Example")
    recorder.close()

    event = json.loads(path.read_text(encoding="utf-8"))
    assert event["event"] == "foreground"
    assert event["process"] == "example.exe"
    assert event["title"] == "Example"
    assert "ts" in event
    assert "epoch" in event


def test_report_filters_interval(tmp_path):
    db = ActivityDB(tmp_path / "activity.db")
    try:
        now = datetime.now().astimezone().replace(hour=12, minute=0, second=0, microsecond=0)
        yesterday = now - timedelta(days=1)
        tomorrow = now + timedelta(days=1)
        for name, moment in (("old", yesterday), ("wanted", now), ("new", tomorrow)):
            db.record_session(name, name, None, moment.timestamp(), moment.timestamp() + 60)
        events = db.get_day_timeline(now.strftime("%Y-%m-%d"))
        assert [event["app_name"] for event in events] == ["wanted"]
    finally:
        db.close()


def test_day_bounds_follow_local_calendar():
    start, end = ActivityDB._day_bounds_ts("2026-08-14")
    assert datetime.fromtimestamp(start).astimezone().date().isoformat() == "2026-08-14"
    assert datetime.fromtimestamp(end).astimezone().date().isoformat() == "2026-08-15"


def test_activity_tracker_poll_process_changes(tmp_path, monkeypatch):
    monitor = ActivityTracker({}, tmp_path, threading.Event())
    events = []
    monkeypatch.setattr(monitor.recorder, "emit", lambda kind, **fields: events.append((kind, fields)))
    try:
        old_proc = ProcessInfo(pid=10, ppid=1, name="old.exe", exe="C:\\old.exe", create_time=100.0)
        reused_old = ProcessInfo(pid=20, ppid=1, name="reuse1.exe", exe=None, create_time=200.0)
        reused_new = ProcessInfo(pid=20, ppid=1, name="reuse2.exe", exe="C:\\reuse2.exe", create_time=300.0)
        added_proc = ProcessInfo(pid=30, ppid=1, name="new.exe", exe=None, create_time=400.0)

        known = {10: old_proc, 20: reused_old}
        monkeypatch.setattr(monitor, "_processes", lambda _prev: {20: reused_new, 30: added_proc})

        updated = monitor._poll_process_changes(known)
        assert updated == {20: reused_new, 30: added_proc}

        starts = {fields["pid"]: fields for kind, fields in events if kind == "process_start"}
        exits = {fields["pid"]: fields for kind, fields in events if kind == "process_exit"}
        assert set(starts) == {20, 30}
        assert starts[20]["process"] == "reuse2.exe"
        assert starts[20]["exe"] == "C:\\reuse2.exe"
        assert set(exits) == {10, 20}
        assert exits[10]["lifetime_seconds"] >= 0
        assert exits[20]["process"] == "reuse1.exe"
    finally:
        monitor.recorder.close()


def test_activity_tracker_poll_foreground_and_callback_error(tmp_path, monkeypatch):
    callback_calls = []

    def _boom(exe, proc, title):
        callback_calls.append((exe, proc, title))
        raise RuntimeError("callback boom")

    monitor = ActivityTracker({}, tmp_path, threading.Event(), on_foreground_change=_boom)
    events = []
    monkeypatch.setattr(monitor.recorder, "emit", lambda kind, **fields: events.append((kind, fields)))
    try:
        fg = {"hwnd": 101, "pid": 55, "process": "app.exe", "exe": "C:\\app.exe", "title": "Doc"}
        monkeypatch.setattr(monitor, "_foreground", lambda _known: fg)

        # First poll emits foreground and handles callback exception via LOG.debug without AttributeError
        sig, last_fg, last_hb = monitor._poll_foreground({}, None, None, 0.0)
        assert sig == (101, 55, "Doc")
        assert last_fg == fg
        assert last_hb > 0.0
        assert callback_calls == [("C:\\app.exe", "app.exe", "Doc")]
        assert len(events) == 1 and events[0][0] == "foreground"

        # Unchanged signature is ignored
        sig2, last_fg2, last_hb2 = monitor._poll_foreground({}, sig, last_fg, last_hb)
        assert (sig2, last_fg2, last_hb2) == (sig, last_fg, last_hb)
        assert len(events) == 1
        assert len(callback_calls) == 1
    finally:
        monitor.recorder.close()


def test_activity_tracker_poll_network_state(tmp_path, monkeypatch):
    monitor = ActivityTracker({}, tmp_path, threading.Event())
    events = []
    monkeypatch.setattr(monitor.recorder, "emit", lambda kind, **fields: events.append((kind, fields)))
    try:
        snap1 = [{"interface": "eth0", "addresses": ["192.168.1.10"]}]
        snap2 = [{"interface": "eth0", "addresses": ["192.168.1.20"]}]
        mock_state = MagicMock(side_effect=[snap1, snap1, snap2])
        monkeypatch.setattr(monitor, "_network_state", mock_state)

        st = monitor._poll_network_state(None)
        assert st == snap1
        assert events == [("network_snapshot", {"interfaces": snap1})]

        st = monitor._poll_network_state(st)
        assert len(events) == 1

        st = monitor._poll_network_state(st)
        assert st == snap2
        assert events[-1] == ("network_change", {"before": snap1, "after": snap2})
    finally:
        monitor.recorder.close()
