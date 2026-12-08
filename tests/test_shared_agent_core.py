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
        assert hasattr(core_mod, "AntigravityCrypto")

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
        return MagicMock()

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


def test_desktop_agent_media_command_dedup_and_ttl():
    """Verify TOPIC_MEDIA_COMMAND skips duplicate command IDs and expired commands while forwarding args cleanly."""
    import json

    import agent as desktop_agent_mod

    d = desktop_agent_mod.PCControlAgent.__new__(desktop_agent_mod.PCControlAgent)
    seen: set[str] = set()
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
