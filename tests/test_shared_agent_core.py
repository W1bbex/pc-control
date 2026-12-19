"""Tests for shared runtime config, hardware telemetry, and process helpers in core."""

import os
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

import agent
import boot_agent
from core.hardware_utils import compute_network_rates, query_nvidia_gpu
from core.process_utils import (
    kill_process_by_name,
    kill_process_by_pid,
    restart_windows_service,
)
from core.runtime_config import PROTECTED_PROCESSES, load_env_file, resolve_state_path
from desktop.constants import PROTECTED_PROCESSES as DESKTOP_PROTECTED
from desktop.telemetry import TelemetryMixin as DesktopTelemetry
from system.constants import PROTECTED_PROCESSES as SYSTEM_PROTECTED
from system.hardware_monitor import HardwareMonitorMixin as SystemHardwareMonitor


def test_shared_protected_processes_and_load_env_file(tmp_path, monkeypatch):
    assert DESKTOP_PROTECTED is PROTECTED_PROCESSES
    assert SYSTEM_PROTECTED is PROTECTED_PROCESSES

    env_file = tmp_path / ".env"
    env_file.write_text('TEST_SHARED_NEW="abc"\nTEST_SHARED_KEEP=override\n', encoding="utf-8")
    monkeypatch.setenv("TEST_SHARED_KEEP", "existing")
    monkeypatch.delenv("TEST_SHARED_NEW", raising=False)

    load_env_file(env_file)
    assert os.environ["TEST_SHARED_NEW"] == "abc"
    assert os.environ["TEST_SHARED_KEEP"] == "existing"


def test_resolve_state_path_behavior(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    monkeypatch.setattr("core.runtime_config.BASE_DIR", tmp_path)
    monkeypatch.setattr("core.runtime_config.DATA_DIR", data_dir)

    root_legacy = tmp_path / "state.json"
    root_legacy.write_text("{}", encoding="utf-8")
    assert resolve_state_path("state.json", require_data_dir=False) == root_legacy
    assert resolve_state_path("state.json", require_data_dir=True) == root_legacy

    data_dir.mkdir()
    assert resolve_state_path("state.json", require_data_dir=True) == data_dir / "state.json"
    assert resolve_state_path("state.json", require_data_dir=False) == root_legacy

    (data_dir / "state.json").write_text("{}", encoding="utf-8")
    assert resolve_state_path("state.json", require_data_dir=False) == data_dir / "state.json"


def test_query_gpu_handles_malformed_csv_and_valid_values():
    bad_csv = subprocess.CompletedProcess(args=["nvidia-smi"], returncode=0, stdout="RTX 4070, 50\n", stderr="")
    with patch("subprocess.run", return_value=bad_csv):
        assert query_nvidia_gpu() is None
        assert DesktopTelemetry.query_gpu() is None
        assert SystemHardwareMonitor.query_gpu() is None

    good_csv = subprocess.CompletedProcess(
        args=["nvidia-smi"],
        returncode=0,
        stdout="RTX 4070, 52, 34, 2048, 12288, N/A, 115.5, 2100, 7000\n",
        stderr="",
    )
    with patch("subprocess.run", return_value=good_csv):
        gpu = DesktopTelemetry.query_gpu()
        assert gpu is not None
        assert gpu["name"] == "RTX 4070"
        assert gpu["temp_c"] == 52.0
        assert gpu["fan_percent"] is None
        assert gpu["power_w"] == 115.5


def test_compute_network_rates_calculates_delta():
    holder = SimpleNamespace(
        previous_net=SimpleNamespace(bytes_recv=1_000_000, bytes_sent=500_000),
        previous_net_time=100.0,
    )
    lock = threading.Lock()
    current = SimpleNamespace(bytes_recv=2_250_000, bytes_sent=750_000)

    with patch("psutil.net_io_counters", return_value=current), patch("time.time", return_value=101.0):
        rates = compute_network_rates(holder, lock)

    assert rates["download_mbps"] == 10.0
    assert rates["upload_mbps"] == 2.0
    assert rates["received_gb"] == 0.0
    assert rates["sent_gb"] == 0.0


def test_process_utils_guards_and_service_restart():
    with pytest.raises(ValueError):
        kill_process_by_name("", PROTECTED_PROCESSES)

    with pytest.raises(PermissionError):
        kill_process_by_name("lsass.exe", PROTECTED_PROCESSES)

    self_proc = MagicMock()
    self_proc.pid = os.getpid()
    self_proc.name.return_value = "custom.exe"
    with patch("psutil.Process", return_value=self_proc), pytest.raises(PermissionError):
        kill_process_by_pid(os.getpid(), PROTECTED_PROCESSES)

    with pytest.raises(ValueError):
        restart_windows_service("unknown", {"other": "Svc"})


def test_runtime_config_import_has_no_env_or_boot_time_side_effects(tmp_path):
    script = (
        "import json, sys, types\n"
        "calls = []\n"
        "fake_win32evtlog = types.ModuleType('win32evtlog')\n"
        "fake_win32evtlog.EvtQuery = lambda *a, **kw: calls.append('EvtQuery')\n"
        "sys.modules['win32evtlog'] = fake_win32evtlog\n"
        "import psutil\n"
        "orig_boot_time = psutil.boot_time\n"
        "psutil.boot_time = lambda: (calls.append('psutil.boot_time') or 1234.0)\n"
        "import core.runtime_config as rc\n"
        "rc.BASE_DIR = __import__('pathlib').Path(sys.argv[1])\n"
        "after_import = list(calls)\n"
        "has_env_before = 'LAZY_TEST_ENV' in __import__('os').environ\n"
        "boot = rc.get_cached_boot_time()\n"
        "rc.ensure_env_loaded()\n"
        "has_env_after = __import__('os').environ.get('LAZY_TEST_ENV')\n"
        "print(json.dumps({'after_import': after_import, 'before': has_env_before, 'after_calls': calls, 'boot': boot, 'env': has_env_after}))\n"
    )
    (tmp_path / ".env").write_text("LAZY_TEST_ENV=loaded_on_demand\n", encoding="utf-8")
    env = os.environ.copy()
    env.pop("LAZY_TEST_ENV", None)
    result = subprocess.run(
        [sys.executable, "-u", "-c", script, str(tmp_path)],
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    import json

    payload = json.loads(result.stdout.strip())
    assert payload["after_import"] == []
    assert payload["before"] is False
    assert payload["env"] == "loaded_on_demand"
    assert len(payload["after_calls"]) >= 1


def test_boot_agent_mqtt_auth_optional():
    """Verify boot_agent initializes MQTT client safely when username/password are omitted."""
    fake_config = {
        "mqtt": {"host": "localhost", "port": 8883},
    }
    sys_agent = boot_agent.SystemAgent.__new__(boot_agent.SystemAgent)
    sys_agent.config = fake_config
    with patch("paho.mqtt.client.Client.tls_set"):
        sys_agent.setup_mqtt_client()
        assert sys_agent.mqtt is not None

def test_agent_fail_fast_on_missing_mqtt():
    """Verify agent fails fast with sys.exit(1) on invalid or missing mqtt configuration."""
    with patch("agent.load_agent_config", return_value={"mqtt": {}}), pytest.raises(SystemExit):
        agent.PCControlAgent()

def test_process_manager_rejects_invalid_hosts_ip(tmp_path, monkeypatch):
    from system.process_manager import ProcessManagerMixin

    hosts_dir = tmp_path / "System32" / "drivers" / "etc"
    hosts_dir.mkdir(parents=True)
    hosts_file = hosts_dir / "hosts"
    hosts_file.write_text("127.0.0.1 localhost\n", encoding="utf-8")

    monkeypatch.setenv("SystemRoot", str(tmp_path))
    monkeypatch.setenv("API_HOSTS_IP", "127.0.0.1\nevil.com")
    monkeypatch.setenv("API_HOSTS_DOMAIN", "mqtt.myhost.test")

    pm = ProcessManagerMixin()
    pm.config = {}
    pm._ensure_hosts_mapping()
    assert hosts_file.read_text(encoding="utf-8") == "127.0.0.1 localhost\n"

def test_boot_agent_acknowledge_catches_publish_error():
    """Verify boot_agent.acknowledge safely catches MQTT publish errors without raising."""
    agent = boot_agent.SystemAgent.__new__(boot_agent.SystemAgent)
    agent.mqtt = MagicMock()
    agent.mqtt.publish.side_effect = RuntimeError("Broker disconnected")

    # Must not raise
    agent.acknowledge("cmd-99", "failed", {"error": "test"})
    agent.mqtt.publish.assert_called_once()

def test_action_dispatcher_rejects_empty_or_oversized_command_id():
    """Verify action dispatcher drops commands with empty or oversized id."""
    from desktop.action_dispatcher import ActionDispatcherMixin

    class DummyDispatcher(ActionDispatcherMixin):
        def __init__(self):
            self.processed_ids = []
            self.acknowledge = MagicMock()

    dispatcher = DummyDispatcher()
    # Empty ID
    dispatcher.process_command({"id": "", "action": "test", "expires": int(time.time()) + 10})
    assert "" not in dispatcher.processed_ids
    dispatcher.acknowledge.assert_not_called()

    # Oversized ID (> 80 chars)
    huge_id = "x" * 100
    dispatcher.process_command({"id": huge_id, "action": "test", "expires": int(time.time()) + 10})
    assert huge_id not in dispatcher.processed_ids
    dispatcher.acknowledge.assert_not_called()

def test_core_module_import_resilience_without_native_windows_binaries():
    """Verify core package can be imported safely even if platform icon extractor / media modules fail."""
    import importlib
    import sys

    with patch.dict(sys.modules, {"core.icon_extractor": None, "core.media_manager": None}):
        core_mod = importlib.import_module("core")
        assert hasattr(core_mod, "ActivityTracker")
        assert hasattr(core_mod, "AntigravityService")

def test_system_process_manager_restart_desktop_agent_stderr_priority():
    """Verify restart_desktop_agent surfaces stderr text when schtasks execution fails."""
    from system.process_manager import ProcessManagerMixin

    with patch("subprocess.run") as mock_run:
        mock_run.return_value = SimpleNamespace(returncode=1, stdout="   \n", stderr="Access is denied.\r\n")
        with pytest.raises(RuntimeError) as exc_info:
            ProcessManagerMixin.restart_desktop_agent()
        assert "Access is denied." in str(exc_info.value)

def test_desktop_and_system_power_ack_only_after_launch_succeeds(make_system_dispatcher):
    """Verify shutdown, restart, and lock acknowledge failed rather than executed when launch fails."""
    from desktop.action_dispatcher import ActionDispatcherMixin as DesktopDispatcher


    d = DesktopDispatcher()
    d.mqtt = MagicMock()
    d.acknowledge = MagicMock()

    with patch("desktop.action_dispatcher.subprocess.Popen", side_effect=OSError("missing shutdown.exe")):
        d.execute_action("cmd-shut", "shutdown", {})
    assert d.acknowledge.call_args[0][1] == "failed"

    d.acknowledge.reset_mock()
    with patch("desktop.action_dispatcher.ctypes.windll.user32.LockWorkStation", return_value=0):
        d.execute_action("cmd-lock", "lock", {})
    assert d.acknowledge.call_args[0][1] == "failed"

    d.acknowledge.reset_mock()
    call_order = []

    def fake_popen(*args, **kwargs):
        call_order.append("popen")
        proc = MagicMock()
        proc.wait.return_value = 0
        proc.returncode = 0
        return proc

    def fake_ack(*args, **kwargs):
        call_order.append(("ack", args[1]))

    d.acknowledge = fake_ack
    with patch("desktop.action_dispatcher.subprocess.Popen", side_effect=fake_popen):
        d.execute_action("cmd-rst-ok", "restart", {})
    assert call_order == ["popen", ("ack", "executed")]

    s = make_system_dispatcher()
    s.config = {}
    s.acknowledge = MagicMock()
    s._turn_off_led_esp = MagicMock()
    with patch("system.action_dispatcher.subprocess.Popen", side_effect=OSError("spawn failed")):
        s.execute_action("sys-shut", "shutdown", {})
    assert s.acknowledge.call_args[0][1] == "failed"
    s._turn_off_led_esp.assert_not_called()


def test_shutdown_and_restart_acknowledge_failed_on_nonzero_exit_or_timeout(make_system_dispatcher):
    """Verify spawned shutdown.exe with non-zero exit code or timeout acknowledges failed without side effects."""
    from desktop.action_dispatcher import ActionDispatcherMixin as DesktopDispatcher
    from vds_bot.bot import PcControlBotApp
    from vds_bot.mqtt_dispatcher import MqttDispatcher

    d = DesktopDispatcher()
    d.mqtt = MagicMock()
    d.acknowledge = MagicMock()
    denied_proc = MagicMock(returncode=5)
    denied_proc.wait.return_value = 5

    with patch("desktop.action_dispatcher.subprocess.Popen", return_value=denied_proc):
        d.execute_action("cmd-shut-denied", "shutdown", {})

    d.acknowledge.assert_called_once()
    assert d.acknowledge.call_args[0][:2] == ("cmd-shut-denied", "failed")
    assert d.acknowledge.call_args[0][2]["exit_code"] == 5
    d.mqtt.publish.assert_not_called()

    # Bot side must keep pending offline tracking clear when shutdown fails
    from vds_bot.bot_state import ShutdownState

    app = PcControlBotApp.create_for_tests(
        ui=MagicMock(),
        mqtt=MagicMock(),
        power_flow=MagicMock(),
        physical_btn=MagicMock(),
        monitoring=MagicMock(),
        shutdown=ShutdownState(
            pending_cmd_id="cmd-shut-denied",
            pending_started_at=time.time(),
            acknowledged=False,
        ),
    )
    app.scheduler.clear_pending_shutdown = MagicMock()
    dispatcher = MqttDispatcher(app)
    dispatcher.on_mqtt_event(
        "ack",
        {"id": "cmd-shut-denied", "result": "failed", "data": {"exit_code": 5, "error": "Access is denied"}},
    )
    assert app.shutdown.acknowledged is False
    app.scheduler.clear_pending_shutdown.assert_called_once()
    sent_text = app.ui.send_message.call_args[0][1]
    assert "Выключение отклонено" in sent_text
    assert "Access is denied" in sent_text

    # System dispatcher timeout on restart kills/reaps process and reports failed
    s = make_system_dispatcher()
    s.config = {}
    s.acknowledge = MagicMock()
    s._turn_off_led_esp = MagicMock()
    hung_proc = MagicMock()
    hung_proc.wait.side_effect = [subprocess.TimeoutExpired(cmd="shutdown.exe", timeout=5), None]

    with patch("system.action_dispatcher.subprocess.Popen", return_value=hung_proc):
        s.execute_action("sys-rst-timeout", "restart", {})

    hung_proc.kill.assert_called_once()
    s._turn_off_led_esp.assert_not_called()
    assert s.acknowledge.call_args[0][:2] == ("sys-rst-timeout", "failed")

def test_agent_command_dispatch_uses_bounded_executors_and_queues():
    """Verify desktop and system agents use bounded ThreadPoolExecutors and handle full queues."""
    import concurrent.futures
    import queue as py_queue

    import agent as desktop_agent_mod
    import boot_agent

    d = desktop_agent_mod.PCControlAgent.__new__(desktop_agent_mod.PCControlAgent)
    d.command_queue = py_queue.Queue(maxsize=1)
    d.remember_command = MagicMock(return_value=True)
    d.acknowledge = MagicMock()
    d.execute_action = MagicMock()
    d.media_manager = MagicMock()
    d.mqtt = MagicMock()

    fut_expire = int(time.time()) + 60
    d.process_command({"id": "c1", "action": "telemetry", "expires": fut_expire, "args": {}})
    d.process_command({"id": "c2", "action": "telemetry", "expires": fut_expire, "args": {}})
    exec_desktop = d._get_action_executor()
    assert isinstance(exec_desktop, concurrent.futures.ThreadPoolExecutor)
    d._shutdown_action_executor()
    assert d._action_executor is None

    msg_cmd_1 = MagicMock(topic=desktop_agent_mod.TOPIC_COMMAND, payload=b'{"id":"q1"}')
    msg_cmd_2 = MagicMock(topic=desktop_agent_mod.TOPIC_COMMAND, payload=b'{"id":"q2"}')
    d.on_message(None, None, msg_cmd_1)
    d.on_message(None, None, msg_cmd_2)
    assert d.command_queue.qsize() == 1

    msg_media = MagicMock(topic=desktop_agent_mod.TOPIC_MEDIA_COMMAND, payload=b'{"action":"play_pause"}')
    d.on_message(None, None, msg_media)
    assert isinstance(d._get_aux_executor(), concurrent.futures.ThreadPoolExecutor)
    d._shutdown_aux_executor()

    sa = boot_agent.SystemAgent.__new__(boot_agent.SystemAgent)
    sa.command_queue = py_queue.Queue(maxsize=1)
    sa.remember_command = MagicMock(return_value=True)
    sa.acknowledge = MagicMock()
    sa.execute_action = MagicMock()
    sa.process_command({"id": "s1", "action": "telemetry", "expires": fut_expire, "args": {}})
    assert isinstance(sa._get_action_executor(), concurrent.futures.ThreadPoolExecutor)
    sa._shutdown_action_executor()

    sa.on_message(None, None, MagicMock(payload=b'{"id":"sq1"}'))
    sa.on_message(None, None, MagicMock(payload=b'{"id":"sq2"}'))
    assert sa.command_queue.qsize() == 1


def test_agent_command_drops_expired_while_queued_and_rejects_full_pending_queue():
    """Verify queued commands recheck expiry before execute_action and reject when pending queue is full."""
    import concurrent.futures
    import threading as py_threading

    import agent as desktop_agent_mod
    import boot_agent

    # 1. Command expires while waiting in bounded SystemAgent pool
    sa = boot_agent.SystemAgent.__new__(boot_agent.SystemAgent)
    sa.remember_command = MagicMock(return_value=True)
    sa.acknowledge = MagicMock()
    sa._action_executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    sa._action_pending_sem = py_threading.BoundedSemaphore(2)

    blocker_started = py_threading.Event()
    release_blocker = py_threading.Event()
    executed_ids = []

    def fake_sys_exec(cmd_id, action, args):
        executed_ids.append(cmd_id)
        if cmd_id == "s-block":
            blocker_started.set()
            assert release_blocker.wait(timeout=3.0)

    sa.execute_action = fake_sys_exec

    now = int(time.time())
    sa.process_command({"id": "s-block", "action": "telemetry", "expires": now + 60, "args": {}})
    assert blocker_started.wait(timeout=2.0)

    sa.process_command({"id": "s-queued-expired", "action": "unlock", "expires": now + 1, "args": {}})
    # Hold both permits (s-block + s-queued-expired); a third command must immediately receive busy
    sa.process_command({"id": "s-busy", "action": "lock", "expires": now + 60, "args": {}})
    sa.acknowledge.assert_any_call("s-busy", "busy", {"error": "action_queue_full"})

    # Advance past s-queued-expired deadline while pool is blocked, then release blocker
    with patch("core.agent_common.time.time", return_value=float(now + 10)):
        release_blocker.set()
        sa._action_executor.shutdown(wait=True)

    assert executed_ids == ["s-block"]
    sa.acknowledge.assert_any_call("s-queued-expired", "expired")

    # 2. Desktop agent also checks deadline before execute_action and handles busy limit
    d = desktop_agent_mod.PCControlAgent.__new__(desktop_agent_mod.PCControlAgent)
    d.remember_command = MagicMock(return_value=True)
    d.acknowledge = MagicMock()
    d._action_executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    d._action_pending_sem = py_threading.BoundedSemaphore(1)

    d_blocker_started = py_threading.Event()
    d_release = py_threading.Event()
    d_executed = []

    def fake_desk_exec(cmd_id, action, args):
        d_executed.append(cmd_id)
        if cmd_id == "d-block":
            d_blocker_started.set()
            assert d_release.wait(timeout=3.0)

    d.execute_action = fake_desk_exec
    d.process_command({"id": "d-block", "action": "telemetry", "expires": now + 60, "args": {}})
    assert d_blocker_started.wait(timeout=2.0)

    d.process_command({"id": "d-busy", "action": "telemetry", "expires": now + 60, "args": {}})
    d.acknowledge.assert_called_with("d-busy", "busy", {"error": "action_queue_full"})

    d_release.set()
    d._action_executor.shutdown(wait=True)
    assert d_executed == ["d-block"]


def test_desktop_agent_media_command_dedup_and_ttl():
    """Verify TOPIC_MEDIA_COMMAND skips duplicate command IDs and expired commands while forwarding args cleanly."""
    import json

    import agent as desktop_agent_mod

    d = desktop_agent_mod.PCControlAgent.__new__(desktop_agent_mod.PCControlAgent)
    seen: set[str] = set()
    d.is_command_processed = MagicMock(side_effect=lambda cid: cid in seen)
    d.remember_command = MagicMock(side_effect=lambda cid: (cid not in seen) and (seen.add(cid) or True))
    d.media_manager = MagicMock()

    fut_expire = int(time.time()) + 60
    payload = json.dumps({"id": "media-1", "action": "seek", "expires": fut_expire, "position_sec": 42}).encode("utf-8")
    msg_first = MagicMock(topic=desktop_agent_mod.TOPIC_MEDIA_COMMAND, payload=payload)
    msg_dup = MagicMock(topic=desktop_agent_mod.TOPIC_MEDIA_COMMAND, payload=payload)
    msg_expired = MagicMock(
        topic=desktop_agent_mod.TOPIC_MEDIA_COMMAND,
        payload=json.dumps({"id": "media-old", "action": "next", "expires": int(time.time()) - 10}).encode("utf-8"),
    )

    try:
        d.on_message(None, None, msg_first)
        d.on_message(None, None, msg_dup)
        d.on_message(None, None, msg_expired)
        d._get_aux_executor().shutdown(wait=True)
    finally:
        d._shutdown_aux_executor()

    d.media_manager.execute_command.assert_called_once_with("seek", position_sec=42)


def test_media_command_allows_retry_after_failure_or_false_result():
    import json

    import agent as desktop_agent_mod
    from desktop.mqtt_runtime import handle_media_command_payload

    d = desktop_agent_mod.PCControlAgent.__new__(desktop_agent_mod.PCControlAgent)
    d.state_lock = threading.Lock()
    d.processed_ids = []
    d.save_state = MagicMock()
    d.media_manager = MagicMock()
    fut_expire = int(time.time()) + 60

    # 1. Exception during execute_command leaves ID unrecorded so retry executes and then deduplicates
    d.media_manager.execute_command.side_effect = [RuntimeError("boom"), True]
    payload_exc = json.dumps({"id": "media-retry-1", "action": "next", "expires": fut_expire})
    handle_media_command_payload(d, payload_exc)
    assert "media-retry-1" not in d.processed_ids

    handle_media_command_payload(d, payload_exc)
    assert "media-retry-1" in d.processed_ids
    handle_media_command_payload(d, payload_exc)
    assert d.media_manager.execute_command.call_count == 2

    # 2. execute_command returning False leaves ID unrecorded so retry executes and then deduplicates
    d.media_manager.execute_command.reset_mock()
    d.media_manager.execute_command.side_effect = [False, True]
    payload_false = json.dumps({"id": "media-retry-2", "action": "prev", "expires": fut_expire})
    handle_media_command_payload(d, payload_false)
    assert "media-retry-2" not in d.processed_ids

    handle_media_command_payload(d, payload_false)
    assert "media-retry-2" in d.processed_ids
    handle_media_command_payload(d, payload_false)
    assert d.media_manager.execute_command.call_count == 2


def test_close_activity_db_resets_singleton_and_write_json_atomic_formats(tmp_path):
    from core import activity_db
    from core.atomic_files import write_json_atomic

    closed = []
    fake_db = MagicMock()
    fake_db.close.side_effect = lambda: closed.append(True)
    with patch.object(activity_db, "_GLOBAL_DB", fake_db):
        activity_db.close_activity_db()
        assert closed == [True]
        assert activity_db._GLOBAL_DB is None

    target = tmp_path / "nested" / "prefs.json"
    write_json_atomic(target, {"a": 1}, indent=2)
    assert '  "a": 1' in target.read_text(encoding="utf-8")


def test_agent_run_finally_clears_session_and_stops_mqtt_before_aux_and_db_close():
    import agent as desktop_agent_mod
    from core import activity_db

    a = desktop_agent_mod.PCControlAgent.__new__(desktop_agent_mod.PCControlAgent)
    a.config = {}
    a.state_lock = threading.RLock()
    a.stop_event = threading.Event()
    a.stop_event.set()
    a.current_session_app = "code.exe"
    a.current_session_start = time.time() - 10.0
    a.current_session_title = "Editor"
    a.current_session_exe = r"C:\code.exe"
    a.current_session_emoji_id = "123"
    a.mqtt = MagicMock()
    a.media_manager = MagicMock()
    a.sensor_helper = MagicMock()
    a.activity_tracker = MagicMock()
    a.fast_watcher_thread = MagicMock()
    a.fast_watcher_thread.is_alive.return_value = True
    a.publish_status = MagicMock()
    a.publish_telemetry = MagicMock()
    a._prune_activity_db_if_due = MagicMock()
    a.connect_with_retry = MagicMock(return_value=True)
    a._start_shutdown_watcher = MagicMock()

    order = []
    a.mqtt.loop_stop.side_effect = lambda: order.append("loop_stop")
    a.activity_tracker.stop.side_effect = lambda: order.append("activity_stop")
    a.fast_watcher_thread.join.side_effect = lambda timeout=None: order.append("fast_watcher_join")
    a._shutdown_aux_executor = lambda wait=False: order.append(("aux_shutdown", wait))

    fake_db = MagicMock()
    with patch.object(activity_db, "get_activity_db", return_value=fake_db), \
         patch.object(activity_db, "close_activity_db", side_effect=lambda: order.append("close_activity_db")):
        a.run()

    fake_db.record_session.assert_called_once()
    assert a.current_session_app is None
    assert a.current_session_start is None
    assert a.current_session_title == ""
    assert order == [
        "loop_stop",
        "activity_stop",
        "fast_watcher_join",
        ("aux_shutdown", True),
        "close_activity_db",
    ]


def test_agent_common_infinity_and_hosts_in_place_and_sensor_stop(tmp_path, monkeypatch):
    from core.agent_common import execute_shell_action, parse_and_validate_command
    from core.atomic_files import write_json_atomic
    from desktop.sensors import SensorHelper
    from system.process_manager import ProcessManagerMixin

    acked = []
    assert parse_and_validate_command(
        {"id": "cmd-inf", "action": "ping", "expires": float("inf")},
        topic="test/commands",
        acknowledge=lambda cid, res, data=None: acked.append((cid, res)),
        remember_command=lambda _cid: True,
    ) is None
    assert acked == [("cmd-inf", "invalid_command")]

    with patch("core.agent_common.run_shell_command", return_value=(0, "ok", "")) as mock_run:
        status, _ = execute_shell_action("cmd", {"command": "echo 1", "timeout": float("inf")}, str(tmp_path))
    assert status == "executed"
    assert mock_run.call_args.kwargs["timeout_s"] == 60

    with pytest.raises(ValueError, match="Out of range float"):
        write_json_atomic(str(tmp_path / "nan.json"), {"x": float("nan")})

    hosts_dir = tmp_path / "System32" / "drivers" / "etc"
    hosts_dir.mkdir(parents=True)
    hosts_file = hosts_dir / "hosts"
    hosts_file.write_text("127.0.0.1 localhost\n", encoding="utf-8")
    monkeypatch.setenv("SystemRoot", str(tmp_path))
    monkeypatch.setenv("API_HOSTS_IP", "1.2.3.4")
    monkeypatch.setenv("API_HOSTS_DOMAIN", "mqtt.example.test")
    pm = ProcessManagerMixin()
    pm.config = {}
    pm._ensure_hosts_mapping()
    assert "1.2.3.4 mqtt.example.test" in hosts_file.read_text(encoding="utf-8")
    assert not (hosts_dir / ".hosts.tmp").exists()

    sh = SensorHelper.__new__(SensorHelper)
    sh.lock = threading.Lock()
    fake_proc = MagicMock()
    fake_proc.poll.return_value = None
    sh.process = fake_proc
    sh.stop()
    assert sh.process is None
    fake_proc.terminate.assert_called_once()


def test_agent_null_config_and_telemetry_active_app_seq(tmp_path, monkeypatch):
    import agent as desktop_agent_mod
    from desktop.telemetry import TelemetryMixin

    cfg = tmp_path / "config.json"
    cfg.write_text('{"mqtt": null, "unlock": null}', encoding="utf-8")
    monkeypatch.setenv("MQTT_HOST", "broker.test")
    monkeypatch.setenv("WINDOWS_PASSWORD", "secret")
    loaded = desktop_agent_mod.load_agent_config(cfg)
    assert loaded["mqtt"]["host"] == "broker.test"
    assert loaded["unlock"]["password"] == "secret"

    class DummyTelemetry(TelemetryMixin):
        def __init__(self):
            self._state_lock = threading.RLock()
            self.last_telemetry = None
            self.mqtt_online = True
            self.mqtt = MagicMock()
            self.sensor_helper = MagicMock(snapshot=lambda: [])
            self.stealth_mgr = MagicMock(is_active=lambda: False)
            self.in_pc_control_chat = False

        def get_idle_seconds(self):
            return 1

        def get_active_application_info(self):
            return "OldApp.exe", None, "Old"

        def get_local_ip(self):
            return "127.0.0.1"

        def get_cpu_name(self):
            return "CPU"

        def query_gpu(self):
            # Simulate foreground watcher updating active app during slow GPU query
            self.publish_active_app_update("NewApp.exe", "999", "New")
            return {}

        def get_volume(self):
            return {}

        def get_session_seconds(self):
            return 5

    t = DummyTelemetry()
    with patch("desktop.telemetry.ctypes.windll.kernel32.GetDriveTypeW", return_value=3), \
         patch("desktop.telemetry.psutil.disk_partitions", return_value=[]):
        res = t.collect_telemetry()
    assert res["active_application"] == "NewApp.exe"
    assert t.last_telemetry["active_application"] == "NewApp.exe"


def test_system_and_desktop_agents_enforce_hmac_when_configured(monkeypatch):
    """Verify boot_agent and agent reject unsigned/forged MQTT commands before replay cache or execution."""
    import json

    import agent as desktop_agent_mod
    import boot_agent
    from core.command_auth import sign_command_payload

    monkeypatch.setenv("MQTT_HMAC_SECRET", "agent-shared-secret")

    # 1. SystemAgent rejects unsigned / forged command before remember_command
    sa = boot_agent.SystemAgent.__new__(boot_agent.SystemAgent)
    sa.remember_command = MagicMock(return_value=True)
    sa.acknowledge = MagicMock()
    sa.execute_action = MagicMock()
    sa._action_executor = MagicMock()

    now = int(time.time())
    forged = {"id": "sys-forged-1", "action": "unlock", "expires": now + 30, "args": {}}
    sa.process_command(forged)
    sa.acknowledge.assert_called_once_with("sys-forged-1", "invalid_signature", {"error": "missing_signature"})
    sa.remember_command.assert_not_called()
    sa._action_executor.submit.assert_not_called()

    # Validly signed command with same id is accepted (replay cache wasn't poisoned!)
    signed = sign_command_payload(forged, topic=boot_agent.TOPIC_COMMAND)
    sa.acknowledge.reset_mock()
    sa.process_command(signed)
    sa.remember_command.assert_called_once_with("sys-forged-1")
    sa._action_executor.submit.assert_called_once()

    # 2. Desktop agent rejects unsigned media & activity queries, accepts signed media without leaking 'sig'
    d = desktop_agent_mod.PCControlAgent.__new__(desktop_agent_mod.PCControlAgent)
    d.remember_command = MagicMock(return_value=True)
    d.media_manager = MagicMock()
    d.mqtt = MagicMock()

    d.on_message(None, None, MagicMock(topic=desktop_agent_mod.TOPIC_MEDIA_COMMAND, payload=b'{"id":"m1","action":"play_pause"}'))
    d._get_aux_executor().shutdown(wait=True)
    d._aux_executor = None
    d.media_manager.execute_command.assert_not_called()

    signed_media = sign_command_payload(
        {"id": "m2", "action": "seek", "position": 12, "expires": now + 30},
        topic=desktop_agent_mod.TOPIC_MEDIA_COMMAND,
    )
    d.on_message(
        None,
        None,
        MagicMock(topic=desktop_agent_mod.TOPIC_MEDIA_COMMAND, payload=json.dumps(signed_media).encode("utf-8")),
    )
    d._get_aux_executor().shutdown(wait=True)
    d._aux_executor = None
    d.media_manager.execute_command.assert_called_once_with("seek", position=12)

    d.on_message(None, None, MagicMock(topic=desktop_agent_mod.TOPIC_ACTIVITY_QUERY, payload=b'{"id":"aq1","type":"summary","val":"2026-12-09"}'))
    d._get_aux_executor().shutdown(wait=True)
    d._aux_executor = None
    err_payload = json.loads(d.mqtt.publish.call_args.kwargs["payload"])
    assert err_payload["error"] == "missing_signature"


def test_windows_agents_read_mqtt_port_from_env_and_reject_invalid(tmp_path, monkeypatch):
    import json

    import agent as desktop_agent_mod

    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(json.dumps({"mqtt": {"host": "broker.test", "port": 8883}}), encoding="utf-8")

    monkeypatch.setattr(desktop_agent_mod, "ensure_env_loaded", lambda: None)
    monkeypatch.setenv("MQTT_PORT", "18883")
    desktop_cfg = desktop_agent_mod.load_agent_config(cfg_path)
    assert desktop_cfg["mqtt"]["port"] == 18883

    monkeypatch.setattr(boot_agent, "ensure_env_loaded", lambda: None)
    monkeypatch.setattr(boot_agent, "validate_hmac_configuration", lambda: None)
    monkeypatch.setattr(boot_agent, "CONFIG_PATH", cfg_path)
    sa = boot_agent.SystemAgent()
    assert sa.config["mqtt"]["port"] == 18883

    monkeypatch.setenv("MQTT_PORT", "not-a-port")
    with pytest.raises(SystemExit):
        boot_agent.SystemAgent()


def test_hosts_update_preserves_sibling_hostnames_and_comments(tmp_path, monkeypatch):
    from system.process_manager import ProcessManagerMixin

    hosts_dir = tmp_path / "System32" / "drivers" / "etc"
    hosts_dir.mkdir(parents=True)
    hosts_file = hosts_dir / "hosts"
    hosts_file.write_text("10.0.0.1 sibling.local mqtt.example.test # keep comment\n", encoding="utf-8")

    monkeypatch.setenv("SystemRoot", str(tmp_path))
    monkeypatch.setenv("API_HOSTS_IP", "203.0.113.10")
    monkeypatch.setenv("API_HOSTS_DOMAIN", "mqtt.example.test")

    pm = ProcessManagerMixin()
    pm.config = {}
    pm._ensure_hosts_mapping()

    lines = hosts_file.read_text(encoding="utf-8").splitlines()
    assert lines[0] == "10.0.0.1 sibling.local # keep comment"
    assert lines[1] == "203.0.113.10 mqtt.example.test # pc-control direct"


def test_load_agent_config_and_boot_agent_accept_utf8_bom(tmp_path, monkeypatch):
    import agent as desktop_agent_mod
    import boot_agent

    bom_cfg = tmp_path / "bom_config.json"
    bom_cfg.write_bytes(b'\xef\xbb\xbf{"mqtt": {"host": "bom.broker.local", "port": 1883}}')

    monkeypatch.setattr(desktop_agent_mod, "ensure_env_loaded", lambda: None)
    assert desktop_agent_mod.load_agent_config(bom_cfg)["mqtt"]["host"] == "bom.broker.local"

    monkeypatch.setattr(boot_agent, "ensure_env_loaded", lambda: None)
    monkeypatch.setattr(boot_agent, "validate_hmac_configuration", lambda: None)
    monkeypatch.setattr(boot_agent, "CONFIG_PATH", bom_cfg)
    sa = boot_agent.SystemAgent()
    assert sa.config["mqtt"]["host"] == "bom.broker.local"


def test_hosts_update_preserves_non_utf8_bytes_in_unrelated_lines(tmp_path, monkeypatch):
    from system.process_manager import ProcessManagerMixin

    hosts_dir = tmp_path / "System32" / "drivers" / "etc"
    hosts_dir.mkdir(parents=True)
    hosts_file = hosts_dir / "hosts"
    cp1251_line = "# Комментарий в cp1251\r\n".encode("cp1251")
    hosts_file.write_bytes(cp1251_line + b"127.0.0.1 localhost\r\n")

    monkeypatch.setenv("SystemRoot", str(tmp_path))
    monkeypatch.setenv("API_HOSTS_IP", "203.0.113.20")
    monkeypatch.setenv("API_HOSTS_DOMAIN", "mqtt.example.test")

    pm = ProcessManagerMixin()
    pm.config = {}
    pm._ensure_hosts_mapping()

    updated = hosts_file.read_bytes()
    assert cp1251_line in updated
    assert b"\xef\xbf\xbd" not in updated
    assert b"203.0.113.20 mqtt.example.test # pc-control direct" in updated
