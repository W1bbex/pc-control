"""Tests for telemetry collection, GPU queries, process sampling, activity tracking/DB, icon extraction, and emoji caching."""

import json
import sqlite3
import subprocess
import threading
import time
from collections import namedtuple
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import psutil

import boot_agent
from core.activity_db import ActivityDB, get_activity_db
from core.activity_logger import ActivityTracker
from core.hardware_utils import query_nvidia_gpu
from core.process_utils import get_top_processes
from desktop.sensors import SensorHelper
from desktop.telemetry import TelemetryMixin
from desktop.telemetry import TelemetryMixin as DesktopTelemetry
from system.hardware_monitor import HardwareMonitorMixin as SystemHardwareMonitor

ROOT_DIR = Path(__file__).resolve().parent.parent


def test_desktop_agent_initializes_state_lock():
    from agent import PCControlAgent

    dummy_config = {
        "mqtt": {"host": "127.0.0.1", "port": 1883, "username": "test_user", "password": "test_password"},
        "activity_logging": {"enabled": False},
    }

    with patch("agent.load_agent_config", return_value=dummy_config), \
         patch.object(PCControlAgent, "setup_mqtt_client", return_value=None), \
         patch.object(PCControlAgent, "connect_with_retry", return_value=True), \
         patch.object(PCControlAgent, "load_state", return_value=None):
        agent = PCControlAgent()
        assert hasattr(agent, "state_lock")
        assert isinstance(agent.state_lock, type(threading.Lock()))


def test_desktop_agent_foreground_callback_deduplicates_when_watcher_alive():
    from agent import PCControlAgent

    agent = PCControlAgent.__new__(PCControlAgent)
    agent._handle_active_app_change = MagicMock()

    mock_thread = MagicMock()
    mock_thread.is_alive.return_value = True
    agent.fast_watcher_thread = mock_thread

    agent._on_foreground_change("C:\\app.exe", "app.exe", "Title")
    agent._handle_active_app_change.assert_not_called()

    mock_thread.is_alive.return_value = False
    agent._on_foreground_change("C:\\app.exe", "app.exe", "Title")
    agent._handle_active_app_change.assert_called_once_with("C:\\app.exe", "app.exe", "Title")


def test_desktop_agent_acknowledge_publishes_without_blocking():
    import agent

    app = agent.PCControlAgent.__new__(agent.PCControlAgent)
    app.mqtt = MagicMock()
    mock_publish_info = MagicMock()
    app.mqtt.publish.return_value = mock_publish_info

    app.acknowledge("test-cmd", "executed", {"data": 123})
    assert app.mqtt.publish.called
    assert not mock_publish_info.wait_for_publish.called


def test_desktop_agent_network_rates_returns_zero_when_counters_none():
    import agent

    mock_agent = MagicMock()
    mock_agent.previous_net = MagicMock(bytes_recv=1000, bytes_sent=1000)
    mock_agent.previous_net_time = 100.0

    with patch("psutil.net_io_counters", return_value=None):
        rates = agent.PCControlAgent.network_rates(mock_agent)
        assert isinstance(rates, dict)
        assert rates["download_mbps"] == 0.0
        assert rates["upload_mbps"] == 0.0


def test_boot_agent_network_rates_returns_zero_when_counters_none():
    agent = boot_agent.SystemAgent.__new__(boot_agent.SystemAgent)
    agent.previous_net = None
    agent.previous_net_time = 0.0

    with patch("boot_agent.psutil.net_io_counters", return_value=None):
        rates = agent.network_rates()
        assert rates["download_mbps"] == 0.0
        assert rates["upload_mbps"] == 0.0


def test_boot_agent_collect_telemetry_ignores_null_sensor_values(monkeypatch):
    memory = MagicMock(total=16 * 2**30, used=8 * 2**30, percent=50)
    monkeypatch.setattr(psutil, "virtual_memory", lambda: memory)
    agent = boot_agent.SystemAgent.__new__(boot_agent.SystemAgent)
    agent.read_sensors = MagicMock(return_value=[
        {"name": "Fan 1", "type": "Fan", "value": None, "hardware_type": "Motherboard"},
        {"name": "CPU Package", "type": "Temperature", "value": None, "hardware_type": "Cpu"},
        {"name": "CPU Core #1", "type": "Temperature", "value": "45.5", "hardware_type": "Cpu"},
    ])
    agent.get_local_ip = MagicMock(return_value="127.0.0.1")
    agent.get_cpu_name = MagicMock(return_value="Intel CPU")
    agent.get_volume = MagicMock(return_value=50)
    agent.network_rates = MagicMock(return_value={"rx": 0, "tx": 0})
    agent.query_gpu = MagicMock(return_value={})

    data = agent.collect_telemetry()
    assert isinstance(data, dict)
    assert data.get("cpu", {}).get("temp_c") == 45.5
    assert data["memory"] == {
        "used_bytes": 8 * 2**30, "total_bytes": 16 * 2**30,
        "used_gb": 8.6, "total_gb": 17.2, "used_percent": 50.0,
    }


def test_desktop_telemetry_collect_ignores_null_sensor_values(monkeypatch):
    memory = MagicMock(total=16 * 2**30, used=8 * 2**30, percent=50)
    monkeypatch.setattr(psutil, "virtual_memory", lambda: memory)
    mixin = DesktopTelemetry()
    mixin.sensor_helper = MagicMock()
    mixin.sensor_helper.snapshot.return_value = [
        {"name": "Fan 1", "type": "Fan", "value": None, "hardware_type": "Motherboard"},
        {"name": "CPU Package", "type": "Temperature", "value": None, "hardware_type": "Cpu"},
        {"name": "GPU Hotspot", "type": "Temperature", "value": "52.0", "hardware_type": "Gpu"},
    ]
    mixin.get_idle_seconds = MagicMock(return_value=10)
    mixin.get_active_application_info = MagicMock(return_value=("Code.exe", None, "test.py"))
    mixin.antigravity_manager = MagicMock()
    mixin.antigravity_manager.get_active_account.return_value = None
    mixin.previous_net = psutil.net_io_counters()
    mixin.previous_net_time = time.time()
    mixin.stealth_mgr = MagicMock()
    mixin.stealth_mgr.is_active.return_value = False
    mixin.get_local_ip = MagicMock(return_value="127.0.0.1")
    mixin.get_cpu_name = MagicMock(return_value="Intel CPU")
    mixin.get_volume = MagicMock(return_value=50)
    mixin.get_session_seconds = MagicMock(return_value=100)
    mixin.query_gpu = MagicMock(return_value={})
    mixin.network_rates = MagicMock(return_value={"rx": 0, "tx": 0})

    data = mixin.collect_telemetry()
    assert isinstance(data, dict)
    assert data.get("cpu", {}).get("temp_c") is None
    assert len(data.get("sensors", [])) == 1
    assert data["memory"]["used_bytes"] == 8 * 2**30
    assert data["memory"]["total_bytes"] == 16 * 2**30


def test_hardware_monitor_and_telemetry_query_gpu_handle_empty_stdout():
    mock_res = subprocess.CompletedProcess(args=["nvidia-smi"], returncode=0, stdout="\n  \n", stderr="")
    with patch("subprocess.run", return_value=mock_res):
        assert SystemHardwareMonitor.query_gpu() is None
        assert DesktopTelemetry.query_gpu() is None


def test_desktop_telemetry_query_gpu_handles_missing_nvidia_smi():
    with patch("subprocess.run", side_effect=FileNotFoundError("nvidia-smi not found")):
        assert DesktopTelemetry.query_gpu() is None


def test_sensor_helper_omits_obsolete_admin_snapshot(tmp_path):
    helper = SensorHelper(tmp_path / "dummy.exe")
    assert not hasattr(helper, "admin_snapshot")


def test_top_processes_dispatched_through_desktop_dispatcher():
    from desktop.action_dispatcher import ActionDispatcherMixin

    dispatcher = ActionDispatcherMixin()
    dispatcher.acknowledge = MagicMock()
    dispatcher.top_processes = MagicMock(return_value=[{"pid": 1, "name": "app.exe"}])
    dispatcher.execute_action("cmd-top-1", "top_processes", {})
    dispatcher.top_processes.assert_called_once_with()
    dispatcher.acknowledge.assert_called_once_with(
        "cmd-top-1",
        "executed",
        {"processes": [{"pid": 1, "name": "app.exe"}]},
    )


def test_shared_get_top_processes_sorts_and_limits_processes():
    proc_idle = MagicMock()
    proc_idle.pid = 0
    proc_idle.info = {"pid": 0, "name": "System Idle Process"}

    proc_low = MagicMock()
    proc_low.pid = 101
    proc_low.info = {"pid": 101, "name": "low.exe"}
    proc_low.memory_info.return_value = MagicMock(rss=50_000_000)
    proc_low.cpu_percent.side_effect = [0.0, 4.0]

    proc_high = MagicMock()
    proc_high.pid = 202
    proc_high.info = {"pid": 202, "name": "high.exe"}
    proc_high.memory_info.return_value = MagicMock(rss=200_000_000)
    proc_high.cpu_percent.side_effect = [0.0, 40.0]

    with patch("core.process_utils.psutil.process_iter", return_value=[proc_idle, proc_low, proc_high]), \
         patch("core.process_utils.psutil.cpu_count", return_value=4), \
         patch("core.process_utils.time.sleep"):
        top = get_top_processes(limit=2, sample_delay=0.0)

    assert [p["name"] for p in top] == ["high.exe", "low.exe"]
    assert top[0]["cpu_percent"] == 10.0
    assert top[0]["memory_mb"] == 200.0


def test_activity_logger_skips_interfaces_with_none_address():
    class MockAddr:
        family = __import__("socket").AF_INET
        address = None

    class MockStat:
        isup = True

    with patch("core.activity_logger.psutil.net_if_stats", return_value={"eth0": MockStat()}), \
         patch("core.activity_logger.psutil.net_if_addrs", return_value={"eth0": [MockAddr()]}):
        tracker = ActivityTracker.__new__(ActivityTracker)
        assert tracker._network_state() == []


def test_activity_logger_ignores_out_of_range_create_time():
    tracker = ActivityTracker(config={}, log_dir=MagicMock(), stop_event=threading.Event())
    ProcMock = namedtuple("ProcMock", ["pid", "ppid", "name", "exe", "create_time"])

    p_neg = ProcMock(pid=100, ppid=1, name="test.exe", exe="C:\\test.exe", create_time=-9999999999)
    fields = tracker._process_fields(p_neg)
    assert "process_started" not in fields
    assert fields["pid"] == 100

    p_overflow = ProcMock(pid=101, ppid=1, name="test2.exe", exe="C:\\test2.exe", create_time=1e15)
    fields2 = tracker._process_fields(p_overflow)
    assert "process_started" not in fields2
    assert fields2["pid"] == 101


def test_activity_logger_foreground_sets_user32_argtypes():
    from core import activity_logger

    assert activity_logger._USER32.GetWindowThreadProcessId.argtypes is not None
    assert activity_logger._USER32.GetWindowTextLengthW.argtypes is not None
    assert activity_logger._USER32.GetWindowTextW.argtypes is not None

    tracker = ActivityTracker(config={}, log_dir=MagicMock(), stop_event=threading.Event())
    fake_user32 = MagicMock()
    fake_user32.GetForegroundWindow.return_value = 0
    with patch.object(activity_logger, "_USER32", fake_user32):
        tracker._foreground({})
        fake_user32.GetForegroundWindow.assert_called_once()


def test_handle_active_app_change_writes_sqlite_outside_state_lock():
    from agent import PCControlAgent

    with patch.object(PCControlAgent, "__init__", lambda self: None):
        agent = PCControlAgent()
        agent.state_lock = threading.Lock()
        agent.emoji_manager = MagicMock()
        agent.emoji_manager.upload_lock = threading.Lock()
        agent.emoji_manager.get_cached_emoji_id.return_value = "999"
        agent.current_session_app = "old.exe"
        agent.current_session_title = "Old"
        agent.current_session_exe = r"C:\old.exe"
        agent.current_session_start = 100.0
        agent.current_session_emoji_id = "111"
        agent.publish_active_app_update = MagicMock()

        lock_was_free = []
        fake_db = MagicMock()

        def _check_lock_free(**kwargs):
            acquired = agent.state_lock.acquire(blocking=False)
            lock_was_free.append(acquired)
            if acquired:
                agent.state_lock.release()

        fake_db.record_session.side_effect = _check_lock_free
        with patch("core.activity_db.get_activity_db", return_value=fake_db):
            agent._handle_active_app_change(r"C:\new.exe", "new.exe", "New Window")

        assert lock_was_free == [True]
        fake_db.record_session.assert_called_once()
        assert agent.current_session_app == "new.exe"


def test_fast_foreground_watcher_does_not_label_inaccessible_window_as_explorer():
    import psutil

    from agent import PCControlAgent

    with patch.object(PCControlAgent, "__init__", lambda self: None):
        agent = PCControlAgent()
        agent.stop_event = threading.Event()
        agent.state_lock = threading.Lock()
        agent.mqtt_online = False
        agent.in_pc_control_chat = False
        agent.emoji_manager = MagicMock()
        agent.get_foreground_window_safe = MagicMock(return_value=9876)
        agent._handle_active_app_change = MagicMock()
        agent.publish_active_app_update = MagicMock()

        orig_wait = agent.stop_event.wait

        def _stop_after_one(timeout=0.0):
            agent.stop_event.set()
            return orig_wait(0)

        agent.stop_event.wait = _stop_after_one

        fake_user32 = MagicMock()

        def _set_pid(_hwnd, pid_ref):
            if hasattr(pid_ref, "_obj"):
                pid_ref._obj.value = 4321
            return 1

        def _set_cls(_hwnd, cls_buf, _size):
            cls_buf.value = "ConsoleWindowClass"
            return len("ConsoleWindowClass")

        fake_user32.GetWindowThreadProcessId.side_effect = _set_pid
        fake_user32.GetClassNameW.side_effect = _set_cls

        fake_kernel32 = MagicMock()
        fake_kernel32.OpenProcess.return_value = 0

        with patch("desktop.os_events._WIN32_SIGS_INITIALIZED", False), \
             patch("agent.ctypes.windll") as mock_windll, \
             patch("agent.psutil.Process", side_effect=psutil.AccessDenied(4321)):
            mock_windll.user32 = fake_user32
            mock_windll.kernel32 = fake_kernel32
            agent._fast_foreground_watcher_loop()

        agent._handle_active_app_change.assert_not_called()


def test_activity_tracker_stop_unblocks_wait_loop_promptly(tmp_path):
    stop_ev = threading.Event()
    tracker = ActivityTracker(
        config={"poll_seconds": 5.0, "record_existing_processes": False},
        log_dir=tmp_path,
        stop_event=stop_ev,
    )
    assert not tracker.stop_event.is_set()

    with patch.object(tracker, "_processes", return_value={}), \
         patch.object(tracker, "_foreground", return_value={}):
        tracker.start()
        assert tracker.thread is not None
        time.sleep(0.05)

        t0 = time.monotonic()
        tracker.stop()
        elapsed = time.monotonic() - t0

        assert tracker.stop_event.is_set()
        assert not tracker.thread.is_alive()
        assert elapsed < 0.5


def test_activity_db_migrates_legacy_schema_adding_emoji_id(tmp_path):
    test_db = tmp_path / "legacy_activity.db"
    conn = sqlite3.connect(str(test_db))
    conn.execute(
        """
        CREATE TABLE app_sessions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            app_name TEXT NOT NULL,
            window_title TEXT,
            exe_path TEXT,
            started_at REAL NOT NULL,
            ended_at REAL NOT NULL,
            duration_sec REAL NOT NULL,
            started_iso TEXT NOT NULL,
            ended_iso TEXT NOT NULL,
            date_str TEXT NOT NULL,
            time_str TEXT NOT NULL
        );
        """
    )
    conn.commit()
    conn.close()

    now = time.time()
    db = ActivityDB(test_db)
    rec_id = db.record_session(
        app_name="Code.exe",
        window_title="test",
        exe_path="C:/Code.exe",
        started_at=now - 10.0,
        ended_at=now,
        emoji_id="12345",
    )
    assert rec_id is not None
    db.close()


def test_get_activity_db_returns_thread_safe_singleton(tmp_path):
    import core.activity_db as adb

    orig_path = adb.DB_PATH
    orig_global = adb._GLOBAL_DB
    adb.DB_PATH = tmp_path / "singleton_activity.db"
    adb._GLOBAL_DB = None
    instances = []
    try:
        def _worker():
            instances.append(get_activity_db())

        threads = [threading.Thread(target=_worker) for _ in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert len(instances) == 10
        assert all(inst is instances[0] for inst in instances)
    finally:
        if adb._GLOBAL_DB is not None:
            adb._GLOBAL_DB.close()
        adb._GLOBAL_DB = orig_global
        adb.DB_PATH = orig_path


def test_telemetry_concurrent_publish_and_active_app_update_without_deadlock():
    from agent import PCControlAgent

    ag = PCControlAgent.__new__(PCControlAgent)
    ag.state_lock = threading.Lock()
    ag.mqtt_online = True
    ag.mqtt = MagicMock()
    ag.last_telemetry = {}
    ag.in_pc_control_chat = False
    ag.previous_net = psutil.net_io_counters()
    ag.previous_net_time = time.time() - 1.0
    ag.sensor_helper = MagicMock()
    ag.sensor_helper.snapshot.return_value = []
    ag.stealth_mgr = MagicMock()
    ag.stealth_mgr.is_active.return_value = False
    ag.get_idle_seconds = MagicMock(return_value=5)
    ag.get_active_application_info = MagicMock(return_value=("Code.exe", "123", "main.py"))
    ag.get_local_ip = MagicMock(return_value="127.0.0.1")
    ag.get_cpu_name = MagicMock(return_value="Intel CPU")
    ag.get_volume = MagicMock(return_value={"percent": 50, "muted": False})
    ag.get_session_seconds = MagicMock(return_value=120)
    ag.query_gpu = MagicMock(return_value=None)

    barrier = threading.Barrier(4)
    errors = []

    def _run_publish():
        try:
            barrier.wait(timeout=2.0)
            ag.publish_telemetry()
        except Exception as exc:
            errors.append(exc)

    def _run_active_app():
        try:
            barrier.wait(timeout=2.0)
            ag.publish_active_app_update("Telegram.exe", "999", "PC Control")
        except Exception as exc:
            errors.append(exc)

    threads = [
        threading.Thread(target=_run_publish),
        threading.Thread(target=_run_active_app),
        threading.Thread(target=_run_publish),
        threading.Thread(target=_run_active_app),
    ]
    for th in threads:
        th.start()
    for th in threads:
        th.join(timeout=3.0)
        assert not th.is_alive()

    assert not errors
    assert ag.mqtt.publish.call_count == 4
    for call in ag.mqtt.publish.call_args_list:
        assert call.kwargs["retain"] is False
        payload = json.loads(call.kwargs["payload"])
        assert "timestamp" in payload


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
    from desktop.sensors import SensorHelper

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
    from desktop.sensors import SensorHelper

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

    with patch.object(agent, "resolve_hwnd_app_info", return_value=("C:\\Windows\\System32\\cmd.exe", "cmd.exe", "Title 1")), \
         patch.object(agent, "get_window_title", return_value="Title 2"), \
         patch.object(agent, "is_telegram_control_chat", return_value=False):
        agent_inst._fast_foreground_watcher_loop()

    assert ticks["count"] == 2
    assert agent_inst.current_session_title == "Title 2"
    agent_inst.publish_active_app_update.assert_not_called()


def test_sensor_helper_expires_stale_cache_even_while_process_alive(monkeypatch):
    from desktop.sensors import SensorHelper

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
    with patch.object(
        agent,
        "resolve_hwnd_app_info",
        side_effect=[("", "", ""), ("C:\\code.exe", "code.exe", "Repo")],
    ), patch.object(agent, "get_window_title", return_value="Repo"), patch.object(
        agent, "is_telegram_control_chat", return_value=False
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
