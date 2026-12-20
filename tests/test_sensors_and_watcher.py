"""Tests for sensor streams/cache expiry, idle detection, foreground watcher, privacy flags, and shutdown watcher."""

import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from core.hardware_utils import query_nvidia_gpu
from desktop.sensors import SensorHelper
from desktop.telemetry import TelemetryMixin

pytestmark = pytest.mark.windows

ROOT_DIR = Path(__file__).resolve().parent.parent




def test_gpu_unavailable_sensor_keeps_other_metrics():
    output = "GPU, 50, 40, 100, 200, [Not Supported], 65, 900, 800\n"
    with patch("core.hardware_utils.subprocess.run", return_value=SimpleNamespace(stdout=output)):
        result = query_nvidia_gpu()
    assert result["temp_c"] == 50
    assert result["fan_percent"] is None
    assert result["power_w"] == 65


def test_telemetry_get_idle_seconds_tick_count_handling(monkeypatch):
    """Verify get_idle_seconds uses unsigned 64-bit ticks without integer overflow."""
    mixin = TelemetryMixin()
    mock_user32 = MagicMock()
    # Simulate GetLastInputInfo returning dwTime = 10000
    def fake_get_last_input(info_ptr):
        info_ptr._obj.dwTime = 10000
        return 1

    mock_user32.GetLastInputInfo = fake_get_last_input
    mock_kernel32 = MagicMock()
    # 25 days uptime in ms: ~2,160,000,000 ms (> 2^31 - 1)
    mock_kernel32.GetTickCount64.return_value = 2160000000
    mock_kernel32.GetTickCount.return_value = -2134967296  # overflowed signed 32-bit

    monkeypatch.setattr("ctypes.windll.user32", mock_user32)
    monkeypatch.setattr("ctypes.windll.kernel32", mock_kernel32)

    idle = mixin.get_idle_seconds()
    assert idle is not None
    assert idle > 0


def test_telemetry_bg_notify_uses_current_session_title():
    """Verify telemetry background notification publishes fresh current_session_title under state_lock."""
    from desktop.telemetry import TelemetryMixin

    telem = TelemetryMixin()
    telem.current_session_app = "old_app.exe"
    telem.current_session_title = "Old Title"
    telem.current_session_exe = r"C:\test.exe"
    telem.current_session_emoji_id = None
    telem.current_session_start = time.time()
    telem.emoji_manager = MagicMock()
    telem.emoji_manager.notify_app_opened.return_value = "emoji-123"
    telem.publish_active_app_update = MagicMock()

    def _fake_notify(exe_path, exe_name, title):
        telem.current_session_title = "Updated Window Title"
        return "emoji-123"

    telem.emoji_manager.notify_app_opened.side_effect = _fake_notify

    with patch("threading.Thread") as mock_thread:
        def fake_start():
            worker_fn = mock_thread.call_args[1]["target"]
            worker_fn()
        mock_thread_inst = MagicMock()
        mock_thread_inst.start = fake_start
        mock_thread.return_value = mock_thread_inst

        telem._handle_active_app_change(r"C:\test.exe", "test.exe", "Initial Title")

    telem.publish_active_app_update.assert_called_with("test.exe", "emoji-123", "Updated Window Title")


def test_sensors_read_streams_survives_closure():
    """Verify _read_stdout and _read_stderr handle stream ValueError/OSError without throwing exceptions."""

    sh = SensorHelper.__new__(SensorHelper)
    sh.lock = threading.Lock()
    sh.latest = []
    sh.process = MagicMock()

    class FailingStream:
        def __iter__(self):
            return self
        def __next__(self):
            raise ValueError("I/O operation on closed file")

    sh.process.stdout = FailingStream()
    sh.process.stderr = FailingStream()

    sh._read_stdout()
    sh._read_stderr()
    assert sh.latest == []


def test_collect_telemetry_returns_copy_and_filters_non_finite_sensors():
    from desktop.telemetry import TelemetryMixin

    class DummyTelem(TelemetryMixin):
        def __init__(self):
            self.config = {}
            self.state_lock = threading.Lock()
            self.last_telemetry = {}
            self.sensor_helper = MagicMock()
            self.sensor_helper.snapshot.return_value = [
                {"hardware_type": "Cpu", "type": "Temperature", "value": float("nan")},
                {"hardware_type": "Cpu", "type": "Temperature", "value": float("inf")},
                {"hardware_type": "Cpu", "type": "Temperature", "value": 52.0},
                {"hardware_type": "Fan", "type": "Fan", "value": 0},
            ]
            self.stealth_mgr = MagicMock(is_active=MagicMock(return_value=False))
            self.mqtt = MagicMock()
            self.mqtt_online = True

        def get_local_ip(self):
            return "127.0.0.1"

        def get_cpu_name(self):
            return "CPU"

        def query_gpu(self):
            return None

        def network_rates(self):
            return {}

        def get_volume(self):
            return {"percent": 50, "muted": False}

        def get_idle_seconds(self):
            return 1.0

        def get_session_seconds(self):
            return 10.0

        def get_active_application_info(self):
            return "code.exe", None, "Editor"

    telem = DummyTelem()
    snap = telem.collect_telemetry()
    assert snap["cpu"]["temp_c"] == 52.0
    assert any(s.get("type") == "Fan" and s.get("value") == 0 for s in snap["sensors"])
    assert len(snap["sensors"]) == 2
    telem.publish_active_app_update("notepad.exe", None, "Notes")
    assert snap["active_application"] == "code.exe"


def test_sensor_helper_expires_stale_cache_after_exit(monkeypatch):

    sh = SensorHelper.__new__(SensorHelper)
    sh.executable = MagicMock()
    sh.lock = threading.Lock()
    sh.latest = [{"type": "Temperature", "value": 45}]
    sh.latest_updated_at = 100.0
    sh._exit_logged = False
    sh.process = MagicMock()
    sh.process.poll.return_value = 1

    monkeypatch.setattr(sh, "_find_admin_snapshot", lambda: Path("nonexistent-snapshot.json"))
    with patch("desktop.sensors.time.monotonic", return_value=200.0):
        assert sh.snapshot() == []
    assert sh._exit_logged is True


def test_fast_foreground_watcher_skips_ignored_process_on_title_change():
    import agent

    agent_inst = agent.PCControlAgent.__new__(agent.PCControlAgent)
    agent_inst.stop_event = threading.Event()
    agent_inst.state_lock = threading.Lock()
    agent_inst.mqtt_online = True
    agent_inst.in_pc_control_chat = False
    agent_inst.current_session_app = None
    agent_inst.current_session_title = None
    agent_inst.emoji_manager = None
    agent_inst._handle_active_app_change = MagicMock()
    agent_inst._close_active_session = MagicMock()
    agent_inst.publish_active_app_update = MagicMock()
    agent_inst.get_foreground_window_safe = MagicMock(return_value=101)

    ticks = {"count": 0}

    def _stop_after_two(_timeout=None):
        ticks["count"] += 1
        if ticks["count"] >= 2:
            agent_inst.stop_event.set()
        return False

    agent_inst.stop_event.wait = _stop_after_two

    with patch("desktop.foreground_watcher.resolve_hwnd_app_info", return_value=("C:\\Windows\\System32\\cmd.exe", "cmd.exe", "Title 1")), \
         patch("desktop.foreground_watcher.get_window_title", return_value="Title 2"), \
         patch("desktop.foreground_watcher.is_telegram_control_chat", return_value=False):
        agent_inst._fast_foreground_watcher_loop()

    assert ticks["count"] == 2
    assert agent_inst.current_session_title == "Title 2"
    agent_inst.publish_active_app_update.assert_not_called()


def test_sensor_helper_expires_stale_cache_even_while_process_alive(monkeypatch):

    sh = SensorHelper.__new__(SensorHelper)
    sh.executable = MagicMock()
    sh.lock = threading.Lock()
    sh.latest = [{"type": "Temperature", "value": 71}]
    sh.latest_updated_at = 100.0
    sh._exit_logged = False
    sh.process = MagicMock()
    sh.process.poll.return_value = None  # Hung live process

    monkeypatch.setattr(sh, "_find_admin_snapshot", lambda: Path("nonexistent-snapshot.json"))
    with patch("desktop.sensors.time.monotonic", return_value=200.0):
        assert sh.snapshot() == []


def test_desktop_agent_run_cleans_up_services_on_pre_connect_exception():
    import agent

    inst = agent.PCControlAgent.__new__(agent.PCControlAgent)
    inst.config = {"telemetry_interval_seconds": 10}
    inst.stop_event = threading.Event()
    inst.sensor_helper = MagicMock()
    inst.media_manager = MagicMock()
    inst.activity_tracker = MagicMock()
    inst.emoji_manager = MagicMock()
    inst.fast_watcher_thread = None
    inst._start_shutdown_watcher = MagicMock()
    inst._prune_activity_db_if_due = MagicMock()
    inst._shutdown_action_executor = MagicMock()
    inst._shutdown_aux_executor = MagicMock()
    inst.mqtt = MagicMock()
    inst.connect_with_retry = MagicMock(side_effect=RuntimeError("mqtt init boom"))

    try:
        inst.run()
    except RuntimeError:
        pass

    inst.sensor_helper.stop.assert_called_once()
    inst.media_manager.stop.assert_called_once()
    inst.activity_tracker.stop.assert_called_once()


def test_foreground_watcher_retries_after_transient_resolve_failure():
    import agent

    agent_inst = agent.PCControlAgent.__new__(agent.PCControlAgent)
    agent_inst.stop_event = threading.Event()
    agent_inst.state_lock = threading.Lock()
    agent_inst.config = {}
    agent_inst.mqtt_online = True
    agent_inst.in_pc_control_chat = False
    agent_inst.current_session_app = None
    agent_inst.current_session_title = None
    agent_inst.emoji_manager = None
    agent_inst._handle_active_app_change = MagicMock()
    agent_inst._close_active_session = MagicMock()
    agent_inst.publish_active_app_update = MagicMock()
    agent_inst.get_foreground_window_safe = MagicMock(return_value=777)

    ticks = {"count": 0}

    def _stop_after_three(_timeout=None):
        ticks["count"] += 1
        if ticks["count"] >= 3:
            agent_inst.stop_event.set()
        return False

    agent_inst.stop_event.wait = _stop_after_three
    with patch(
        "desktop.foreground_watcher.resolve_hwnd_app_info",
        side_effect=[("", "", ""), ("C:\\code.exe", "code.exe", "Repo")],
    ), patch("desktop.foreground_watcher.get_window_title", return_value="Repo"), patch(
        "desktop.foreground_watcher.is_telegram_control_chat", return_value=False
    ):
        agent_inst._fast_foreground_watcher_loop()

    agent_inst._handle_active_app_change.assert_called_once_with("C:\\code.exe", "code.exe", "Repo")


def test_activity_privacy_flags_suppress_sqlite_and_titles(monkeypatch):
    import agent

    telem = agent.PCControlAgent.__new__(agent.PCControlAgent)
    telem.config = {
        "activity_logging": {
            "enabled": True,
            "include_window_titles": False,
            "include_process_paths": False,
        }
    }
    telem.state_lock = threading.Lock()
    telem.mqtt = MagicMock()
    telem.mqtt_online = True
    telem.emoji_manager = None
    telem.current_session_app = None
    telem.current_session_title = None
    telem.current_session_exe = None
    telem.current_session_start = None
    telem.current_session_emoji_id = None
    telem._active_app_seq = 0
    telem.last_telemetry = {"cpu": {}}
    telem.in_pc_control_chat = False

    fake_db = MagicMock()
    with patch("core.activity_db.get_activity_db", return_value=fake_db), patch(
        "core.app_emoji_manager.read_cached_emoji_id", return_value="em-1"
    ), patch.object(telem, "get_active_application_info", return_value=("telegram.exe", "em-1", "PC Control @ Test")):
        telem._handle_active_app_change("C:\\Secret\\telegram.exe", "telegram.exe", "PC Control @ Test")
        telem._close_active_session()

    fake_db.record_session.assert_called_once()
    rec_kw = fake_db.record_session.call_args.kwargs
    assert rec_kw["window_title"] == ""
    assert rec_kw["exe_path"] is None
    pub_payload = json.loads(telem.mqtt.publish.call_args.kwargs["payload"])
    assert pub_payload["active_window_title"] is None
    assert pub_payload["in_pc_control_chat"] is True


def test_shutdown_watcher_distinguishes_logoff_from_shutdown():
    import win32con

    import agent
    from desktop import os_events

    inst = agent.PCControlAgent.__new__(agent.PCControlAgent)
    inst.config = {}
    inst.mqtt = MagicMock()
    inst.stop_event = threading.Event()
    inst._shutdown_detected = False

    captured_cb = {}

    def fake_start_watcher(cb):
        captured_cb["fn"] = cb

    with patch("agent.start_shutdown_watcher", side_effect=fake_start_watcher):
        inst._start_shutdown_watcher()

    captured_cb["fn"](is_logoff=True)
    assert inst._shutdown_detected is False
    offline_payload = json.loads(inst.mqtt.publish.call_args_list[-1].args[1])
    assert offline_payload["state"] == "offline"
    assert "event" not in offline_payload

    # Reset and confirm WM_ENDSESSION constant logic in os_events signature compatibility
    assert hasattr(win32con, "WM_ENDSESSION")
    assert callable(os_events.start_shutdown_watcher)
