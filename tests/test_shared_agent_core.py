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
from core.agent_common import _decode_process_output, execute_common_agent_action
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

pytestmark = pytest.mark.windows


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


def test_decode_process_output_encodings() -> None:
    assert _decode_process_output(None) == ""
    assert _decode_process_output("  ok \n") == "ok"
    assert _decode_process_output(12345) == ""
    assert _decode_process_output("привет\r\n".encode()) == "привет"
    assert _decode_process_output("ошибка".encode("cp866")) == "ошибка"
    # Invalid byte in both UTF-8 and replacement path still returns text without raising
    assert "\ufffd" in _decode_process_output(b"\xff\xfe\x80") or _decode_process_output(b"\xff\xfe\x80") != ""


def test_execute_common_agent_action_power_and_dispatch() -> None:
    events: list[tuple] = []
    acks: list[tuple] = []

    def _ack(cmd_id, status, payload=None):
        events.append(("ack", cmd_id, status, payload))
        acks.append((cmd_id, status, payload))

    def _pre(kind):
        events.append(("pre", kind))

    def _sleep(sec):
        events.append(("sleep", sec))

    def _suspend_false():
        events.append(("suspend",))
        return False

    common_kwargs = {
        "acknowledge": _ack,
        "pre_suspend_cb": _pre,
        "kill_process_fn": lambda name: {"killed": name},
        "kill_pid_fn": lambda pid: {"pid": pid},
        "restart_service_fn": lambda svc: {"service": svc},
        "default_cwd": "C:\\temp",
    }

    # sleep must ACK before calling sleep_fn / suspend_fn, and tolerate False return
    assert execute_common_agent_action(
        "c-sleep", "sleep", {}, sleep_fn=_sleep, suspend_fn=_suspend_false, **common_kwargs
    ) is True
    assert events == [
        ("pre", "sleep"),
        ("ack", "c-sleep", "executed", None),
        ("sleep", 1),
        ("suspend",),
    ]

    # hibernate must ACK before sleep_fn / popen_fn(["shutdown.exe", "/h"])
    events.clear()
    popen_calls: list[list[str]] = []
    assert execute_common_agent_action(
        "c-hib",
        "hibernate",
        {},
        sleep_fn=_sleep,
        popen_fn=lambda cmd: popen_calls.append(cmd),
        **common_kwargs,
    ) is True
    assert events == [("pre", "hibernate"), ("ack", "c-hib", "executed", None), ("sleep", 1)]
    assert popen_calls == [["shutdown.exe", "/h"]]

    # kill_process, kill_pid, restart_service forward arguments and ACK result
    acks.clear()
    assert execute_common_agent_action("c-kp", "kill_process", {"name": "calc.exe"}, **common_kwargs) is True
    assert execute_common_agent_action("c-kpid", "kill_pid", {"pid": 42}, **common_kwargs) is True
    assert execute_common_agent_action("c-svc", "restart_service", {"service": "spooler"}, **common_kwargs) is True
    assert acks == [
        ("c-kp", "executed", {"killed": "calc.exe"}),
        ("c-kpid", "executed", {"pid": 42}),
        ("c-svc", "executed", {"service": "spooler"}),
    ]

    # cmd / powershell route through run_shell_command and clamp timeout
    acks.clear()
    with patch("core.agent_common.run_shell_command", return_value=(0, "ok", "")) as mock_shell:
        assert execute_common_agent_action(
            "c-cmd", "cmd", {"command": "echo hi", "timeout": True}, **common_kwargs
        ) is True
        mock_shell.assert_called_once_with("echo hi", use_ps=False, timeout_s=60, cwd="C:\\temp")
    with patch("core.agent_common.run_shell_command", return_value=(2, "", "boom")) as mock_shell:
        assert execute_common_agent_action(
            "c-ps", "powershell", {"cmd": "Write-Error x", "timeout": "999", "cwd": "D:\\work"}, **common_kwargs
        ) is True
        mock_shell.assert_called_once_with("Write-Error x", use_ps=True, timeout_s=300, cwd="D:\\work")
    assert acks[0][1] == "executed"
    assert acks[1][1] == "failed"
    assert acks[1][2]["shell"] == "powershell"

    assert execute_common_agent_action("c-unk", "unknown_op", {}, **common_kwargs) is False


def test_execute_windows_shutdown_command_paths() -> None:
    acks: list[tuple] = []
    pre_calls: list[str] = []

    class _FakePopen(subprocess.Popen):
        next_mode = "ok"

        def __init__(self, cmd, **kwargs):
            self.cmd = cmd
            self.kwargs = kwargs
            self.killed = False
            self.reaped = False
            self.returncode = 0

        def communicate(self, timeout=None):
            if self.next_mode == "ok":
                self.returncode = 0
                return b"", b""
            if self.next_mode == "fail":
                self.returncode = 5
                return b"", "отказано".encode("cp866")
            if self.next_mode == "timeout" and not self.killed:
                raise subprocess.TimeoutExpired(self.cmd, timeout)
            self.reaped = True
            return b"", b""

        def kill(self):
            self.killed = True

    kwargs = {
        "acknowledge": lambda cid, status, payload=None: acks.append((cid, status, payload)),
        "pre_suspend_cb": pre_calls.append,
        "kill_process_fn": lambda _n: {},
        "kill_pid_fn": lambda _p: {},
        "restart_service_fn": lambda _s: {},
        "default_cwd": "C:\\",
        "popen_fn": _FakePopen,
    }

    _FakePopen.next_mode = "ok"
    assert execute_common_agent_action("s-ok", "shutdown", {}, **kwargs) is True
    assert pre_calls == ["shutdown"]
    assert acks[-1] == ("s-ok", "executed", None)

    _FakePopen.next_mode = "fail"
    assert execute_common_agent_action("r-fail", "restart", {}, **kwargs) is True
    assert acks[-1] == ("r-fail", "failed", {"exit_code": 5, "error": "отказано"})

    _FakePopen.next_mode = "timeout"
    assert execute_common_agent_action("s-to", "shutdown", {}, **kwargs) is True
    assert acks[-1][0:2] == ("s-to", "failed")
    assert acks[-1][2]["exit_code"] is None
    assert "timed out" in acks[-1][2]["error"]


def test_runtime_config_env_fallback_json_and_sanitize(tmp_path, monkeypatch) -> None:
    import builtins

    from core import runtime_config

    # Missing .env file is a no-op
    runtime_config.load_env_file(tmp_path / "missing.env")

    # Fallback parser when python-dotenv is unavailable
    env_file = tmp_path / "fallback.env"
    env_file.write_text(
        "\n".join([
            "# comment line",
            "MALFORMED_LINE",
            "export TEST_FB_SINGLE='single_val'",
            'TEST_FB_DOUBLE="double_val"',
            "TEST_FB_KEEP=should_not_override",
        ]),
        encoding="utf-8",
    )
    monkeypatch.setenv("TEST_FB_KEEP", "original")
    monkeypatch.delenv("TEST_FB_SINGLE", raising=False)
    monkeypatch.delenv("TEST_FB_DOUBLE", raising=False)

    real_import = builtins.__import__

    def _no_dotenv(name, *args, **kwargs):
        if name == "dotenv":
            raise ImportError("dotenv blocked for test")
        return real_import(name, *args, **kwargs)

    with patch.object(builtins, "__import__", side_effect=_no_dotenv):
        runtime_config.load_env_file(env_file)

    assert os.environ["TEST_FB_SINGLE"] == "single_val"
    assert os.environ["TEST_FB_DOUBLE"] == "double_val"
    assert os.environ["TEST_FB_KEEP"] == "original"

    # ensure_env_loaded with explicit path vs once-only default load
    monkeypatch.setattr(runtime_config._ENV_STATE, "loaded", False)
    monkeypatch.setattr(runtime_config, "BASE_DIR", tmp_path)
    assert runtime_config.ensure_env_loaded(env_file) is True
    assert runtime_config.ensure_env_loaded() is True
    assert runtime_config.ensure_env_loaded() is False

    # load_json_config_file handles UTF-8 BOM, non-dict JSON, invalid JSON, missing file
    bom_json = tmp_path / "cfg_bom.json"
    bom_json.write_bytes(b"\xef\xbb\xbf" + b'{"ok": true}')
    assert runtime_config.load_json_config_file(bom_json) == {"ok": True}

    arr_json = tmp_path / "cfg_arr.json"
    arr_json.write_text("[1, 2, 3]", encoding="utf-8")
    assert runtime_config.load_json_config_file(arr_json) == {}

    bad_json = tmp_path / "cfg_bad.json"
    bad_json.write_text("{oops", encoding="utf-8")
    with pytest.raises(ValueError, match="Invalid JSON"):
        runtime_config.load_json_config_file(bad_json)
    with pytest.raises(ValueError, match="Failed reading configuration file"):
        runtime_config.load_json_config_file(tmp_path / "absent.json")

    # sanitized_child_env strips known secrets and suffix-matched keys
    cleaned = runtime_config.sanitized_child_env({
        "PATH": "C:\\Windows",
        "MQTT_PASSWORD": "pw",
        "CUSTOM_API_TOKEN": "tok",
        "SERVICE_SECRET": "sec",
        "APP_HMAC_KEY": "hm",
        "NORMAL_VAR": "keep",
    })
    assert cleaned == {"PATH": "C:\\Windows", "NORMAL_VAR": "keep"}
