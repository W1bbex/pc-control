"""Tests for desktop application launcher, UAC elevation, workspace config steps, VPN rotation, and Antigravity integration."""

import ctypes
import importlib
import json
import os
import threading
import time
from ctypes import wintypes
from pathlib import Path
from unittest.mock import MagicMock, patch

from core.antigravity_crypto import ProtobufHelper
from core.antigravity_switcher import AntigravityAccountManager
from desktop.action_dispatcher import ActionDispatcherMixin as DesktopActionDispatcher
from desktop.launcher import LauncherMixin
from desktop.vpn_manager import VpnManagerMixin
from vds_bot.bot import WORKSPACE_STEPS, PcControlBotApp
from vds_bot.power_flow import PowerFlowManager
from vds_bot.routers.antigravity_router import (
    route_antigravity_callback,
    route_antigravity_command,
)
from vds_bot.telegram_ui import TelegramBotApi

ROOT_DIR = Path(__file__).resolve().parent.parent


def test_kill_ide_waits_for_terminated_and_killed_processes():
    mock_proc1 = MagicMock()
    mock_proc1.info = {"name": "antigravity.exe"}
    mock_proc2 = MagicMock()
    mock_proc2.info = {"name": "antigravity.exe"}

    with patch("core.antigravity_process.psutil.process_iter", return_value=[mock_proc1, mock_proc2]), \
         patch("core.antigravity_process.psutil.wait_procs", side_effect=[
             ([mock_proc1], [mock_proc2]),
             ([mock_proc2], []),
         ]) as mock_wait:
        AntigravityAccountManager.kill_ide()
        assert mock_proc2.kill.called
        assert mock_wait.call_count == 2


def test_antigravity_client_secret_reads_env_override():
    import core.antigravity_switcher as switcher_mod

    had_prev = "ANTIGRAVITY_CLIENT_SECRET" in os.environ
    prev_val = os.environ.get("ANTIGRAVITY_CLIENT_SECRET")
    os.environ["ANTIGRAVITY_CLIENT_SECRET"] = "custom-secret-123"
    try:
        importlib.reload(switcher_mod)
        assert switcher_mod.DEFAULT_CLIENT_SECRET == "custom-secret-123"
    finally:
        if had_prev:
            os.environ["ANTIGRAVITY_CLIENT_SECRET"] = prev_val
        else:
            os.environ.pop("ANTIGRAVITY_CLIENT_SECRET", None)
        importlib.reload(switcher_mod)


def test_launcher_winerror_740_retries_with_runas_uac():
    class TestApp(LauncherMixin):
        def __init__(self):
            self.config = {"apps": {"DummyApp": r"C:\Tools\tool.exe"}}

    app = TestApp()
    err_740 = OSError()
    err_740.winerror = 740

    mock_running_proc = MagicMock()
    mock_running_proc.info = {"name": "tool.exe"}

    with patch("desktop.launcher.shutil.which", return_value=r"C:\Tools\tool.exe"), \
         patch("desktop.launcher.Path.exists", return_value=True), \
         patch("subprocess.Popen", side_effect=err_740), \
         patch("desktop.launcher.psutil.process_iter", side_effect=[[], [mock_running_proc]]), \
         patch("ctypes.windll.shell32.ShellExecuteW", return_value=42) as mock_shell:
        res = app.launch_app("DummyApp", r"C:\Tools\tool.exe")
        assert res.get("success") is True
        mock_shell.assert_called_once()
        assert mock_shell.call_args[0][1] == "runas"


def test_run_shell_command_preserves_cmd_quotes_and_hides_window():
    import io
    import subprocess

    from core.process_utils import run_shell_command

    fake_proc = MagicMock()
    fake_proc.stdout = io.BytesIO(b"ok")
    fake_proc.stderr = io.BytesIO(b"")
    fake_proc.wait.return_value = 0
    fake_proc.returncode = 0
    with patch("core.process_utils.subprocess.Popen", return_value=fake_proc) as mock_popen:
        code, stdout, stderr = run_shell_command('dir "C:\\Program Files"', use_ps=False, timeout_s=15)

    assert code == 0
    assert stdout == "ok"
    assert stderr == ""
    cmd_arg = mock_popen.call_args[0][0]
    assert isinstance(cmd_arg, str)
    assert 'cmd.exe /s /c "chcp 65001 >nul & dir "C:\\Program Files""' == cmd_arg
    expected_flag = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    assert mock_popen.call_args.kwargs.get("creationflags") == expected_flag


def test_run_shell_command_caps_output_during_streaming():
    import sys

    from core.process_utils import run_shell_command

    code, stdout, stderr = run_shell_command(
        f'"{sys.executable}" -c "print(\'X\' * 50000)"',
        use_ps=False,
        timeout_s=15,
        max_capture_bytes=2048,
    )

    assert code == 0
    assert stderr == ""
    assert "[обрезано" in stdout
    assert len(stdout) <= 2150


def test_run_shell_command_kills_process_on_timeout():
    import io
    import subprocess

    from core.process_utils import run_shell_command

    fake_proc = MagicMock()
    fake_proc.stdout = io.BytesIO(b"")
    fake_proc.stderr = io.BytesIO(b"")
    fake_proc.wait.side_effect = [subprocess.TimeoutExpired(cmd="x", timeout=1), 0]
    with patch("core.process_utils.subprocess.Popen", return_value=fake_proc):
        code, stdout, stderr = run_shell_command("ping -n 10 127.0.0.1", use_ps=False, timeout_s=1)

    assert code == 124
    assert stdout == ""
    assert stderr == "Command timed out after 1s"
    fake_proc.kill.assert_called_once()


def test_desktop_antigravity_restart_acknowledges_failed_on_launch_error():
    class DummyDispatcher(DesktopActionDispatcher):
        def __init__(self):
            self.antigravity_manager = MagicMock()
            self.antigravity_manager.is_ide_running.return_value = True
            self.antigravity_manager.launch_ide.side_effect = RuntimeError("missing executable")
            self.acknowledge = MagicMock()

    disp = DummyDispatcher()
    disp.execute_action("cmd-restart-1", "antigravity_restart", {})
    disp.antigravity_manager.kill_ide.assert_called_once()
    disp.acknowledge.assert_called_once()
    call_args = disp.acknowledge.call_args[0]
    assert call_args[0] == "cmd-restart-1"
    assert call_args[1] == "failed"
    assert call_args[2]["restarted"] is False
    assert "missing executable" in call_args[2]["error"]


def test_launcher_cancelled_workspace_returns_success_false():
    mixin = LauncherMixin()
    cancel_event = threading.Event()
    cancel_event.set()

    mixin.config = {
        "apps": {},
        "scenarios": {
            "work": {
                "steps": [{"id": "s1", "executable": "cmd.exe"}],
            }
        },
    }
    mixin.workspace_lock = threading.Lock()
    mixin.workspace_cancellations = {}

    with patch("threading.Event", return_value=cancel_event):
        res = mixin.launch_app("work", workspace_id="ws1")

    assert res.get("cancelled") is True
    assert res.get("success") is False


def test_action_dispatcher_acknowledges_cancelled_workspace():
    dispatcher = DesktopActionDispatcher()
    dispatcher.acknowledge = MagicMock()
    dispatcher.launch_app = MagicMock(return_value={
        "app": "telegram",
        "cancelled": True,
        "success": False,
    })

    dispatcher.execute_action("cmd-123", "launch_app", {"app": "telegram"})
    dispatcher.acknowledge.assert_called_once_with(
        "cmd-123",
        "cancelled",
        {"app": "telegram", "cancelled": True, "success": False},
    )


def test_antigravity_switcher_declares_64bit_dpapi_signatures():
    import core.antigravity_crypto  # noqa: F401

    assert hasattr(ctypes.windll.crypt32.CryptUnprotectData, "argtypes")
    assert ctypes.windll.crypt32.CryptUnprotectData.restype == wintypes.BOOL
    assert hasattr(ctypes.windll.kernel32.LocalFree, "argtypes")
    assert ctypes.windll.kernel32.LocalFree.restype == ctypes.c_void_p


def test_system_action_dispatcher_clamps_negative_timeout(make_system_dispatcher):
    import io

    agent_sys = make_system_dispatcher()
    agent_sys.acknowledge = MagicMock()

    with patch("core.process_utils.subprocess.Popen") as mock_popen:
        mock_proc = MagicMock()
        mock_proc.stdout = io.BytesIO(b"ok")
        mock_proc.stderr = io.BytesIO(b"")
        mock_proc.wait.return_value = 0
        mock_proc.returncode = 0
        mock_popen.return_value = mock_proc

        agent_sys.execute_action("cmd-1", "cmd", {"command": "echo test", "timeout": -10})
        assert mock_proc.wait.call_args.kwargs["timeout"] >= 1


def test_protobuf_replace_topic_skips_all_wire_types_intact():
    def make_varint(v):
        res = bytearray()
        while v > 0x7F:
            res.append((v & 0x7F) | 0x80)
            v >>= 7
        res.append(v & 0x7F)
        return bytes(res)

    def make_tag(field_num, wire_type):
        return make_varint((field_num << 3) | wire_type)

    buf = bytearray()
    s_val = b"hello world"
    buf.extend(make_tag(1, 2))
    buf.extend(make_varint(len(s_val)))
    buf.extend(s_val)

    buf.extend(make_tag(2, 0))
    buf.extend(make_varint(1337))

    buf.extend(make_tag(3, 1))
    buf.extend(b"\x01\x02\x03\x04\x05\x06\x07\x08")

    buf.extend(make_tag(4, 5))
    buf.extend(b"\x0a\x0b\x0c\x0d")

    buf.extend(make_tag(5, 0))
    buf.extend(make_varint(999))

    raw_data = bytes(buf)
    new_data = ProtobufHelper.replace_unified_topic_entry(raw_data, "test-topic-id", b"payload-bytes-123")
    assert len(new_data) > len(raw_data)
    assert b"hello world" in new_data
    assert b"\x01\x02\x03\x04\x05\x06\x07\x08" in new_data
    assert b"\x0a\x0b\x0c\x0d" in new_data
    assert b"test-topic-id" in new_data


def test_antigravity_find_best_account_rejects_zero_quota():
    mgr = AntigravityAccountManager()
    candidates = [
        {"id": "acc1", "email": "active_zero@test.com", "is_active": True, "min_quota": 0, "status": "active", "has_valid_token": True},
        {"id": "acc2", "email": "inactive_zero@test.com", "is_active": False, "min_quota": 0, "status": "active", "has_valid_token": True},
    ]

    with patch.object(mgr, "list_accounts", return_value=candidates):
        assert mgr.find_best_account() is None

        candidates.append({"id": "acc3", "email": "has_quota@test.com", "is_active": False, "min_quota": 85, "status": "active", "has_valid_token": True})
        best = mgr.find_best_account()
        assert best is not None
        assert best["id"] == "acc3"


def test_antigravity_switch_account_skips_ide_launch_when_not_running(tmp_path):
    import sqlite3

    vscdb = tmp_path / "state.vscdb"
    with sqlite3.connect(vscdb) as conn:
        conn.execute("CREATE TABLE ItemTable (key TEXT PRIMARY KEY, value TEXT)")
        conn.commit()
    cloud_db = tmp_path / "accounts.db"
    with sqlite3.connect(cloud_db) as conn:
        conn.execute("CREATE TABLE accounts (id TEXT PRIMARY KEY, email TEXT, name TEXT, token_json TEXT, device_profile_json TEXT, is_active INTEGER, last_used INTEGER)")
        conn.execute("CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT)")
        conn.execute("INSERT INTO accounts VALUES ('acc1', 'test@test.com', 'test', '{}', NULL, 0, 0)")
        conn.commit()

    mgr = AntigravityAccountManager()
    mgr.is_ide_running = MagicMock(return_value=False)
    mgr.launch_ide = MagicMock(return_value=True)
    mgr.refresh_token_if_needed = MagicMock(return_value={"access_token": "tok"})
    mgr.get_ide_state_paths = MagicMock(return_value=(vscdb, tmp_path / "storage.json"))
    mgr.get_cloud_db_path = MagicMock(return_value=cloud_db)

    res = mgr.switch_account("acc1", restart_ide=True)

    assert not mgr.launch_ide.called
    assert res["restarted_ide"] is False


def test_action_dispatcher_executes_heal_antigravity():
    class DummyDispatcher(DesktopActionDispatcher, VpnManagerMixin):
        def __init__(self):
            self.acks = []
            self.config = {}

        def acknowledge(self, command_id, status, data=None):
            self.acks.append((command_id, status, data))

    dispatcher = DummyDispatcher()
    with patch.object(dispatcher, "heal_vpn_and_antigravity", return_value={"success": True, "server": "Finland"}) as mock_heal:
        dispatcher.execute_action("cmd_123", "heal_antigravity", {"attempts": 2})
        assert mock_heal.called
        assert len(dispatcher.acks) == 1
        assert dispatcher.acks[0][0] == "cmd_123"
        assert dispatcher.acks[0][1] == "executed"
        assert dispatcher.acks[0][2]["server"] == "Finland"


def test_antigravity_router_dispatches_fix_ag_command_and_callback():
    app = MagicMock()
    app.mqtt.desktop_status = "online"
    app.mqtt.publish_desktop_action.return_value = "cmd_heal_999"

    assert route_antigravity_command(app, 12345, "/fix_ag") is True
    assert app.mqtt.publish_desktop_action.called
    assert app.mqtt.publish_desktop_action.call_args[0][0] == "heal_antigravity"

    app.reset_mock()
    assert route_antigravity_callback(app, "ag_heal", 12345, 999, "cb_1") is True
    assert app.ui.answer_callback.called
    assert app.mqtt.publish_desktop_action.called


def test_codex_removed_from_apps_config_and_workspace_steps():
    config_path = ROOT_DIR / "config.example.json"
    cfg = json.loads(config_path.read_text(encoding="utf-8"))
    apps = cfg.get("apps", {})
    assert "Codex" not in apps

    workspace = apps.get("Рабочий сетап", {})
    steps = workspace.get("steps", [])
    step_ids = [s.get("id") if isinstance(s, dict) else s for s in steps]
    assert "codex" not in step_ids

    for step in steps:
        assert isinstance(step, dict)
        assert "id" in step and "label" in step and "command" in step and "verification" in step


def test_codex_absent_from_workspace_steps_but_available_in_apps_menu():
    step_ids = [s["id"] for s in WORKSPACE_STEPS]
    assert "codex" not in step_ids

    ui = TelegramBotApi("mock_token")
    menu = ui.apps_menu_markup()
    buttons = [btn["text"] for row in menu["inline_keyboard"] for btn in row]
    assert "Codex" in buttons


def test_workspace_runner_reports_partial_warning_when_step_unverified():
    ui = MagicMock()
    mqtt = MagicMock(system_status="online", system_session="unlocked")
    mqtt.publish_desktop_action.return_value = "cmd-ws-test"
    app = PcControlBotApp.create_for_tests(
        ui=ui,
        mqtt=mqtt,
        power_flow=PowerFlowManager(ui, mqtt),
        physical_btn=MagicMock(),
        monitoring=MagicMock(),
        workspace_card_msg_id=100,
    )
    app.mqtt.desktop_status = "online"
    app.mqtt.health.get_status.return_value = "online"
    app.save_state = MagicMock()

    t = threading.Thread(target=app.workspace.run_workspace_setup_steps, args=(12345, 100, "ws-test"), daemon=True)
    t.start()
    time.sleep(0.1)

    cmd_id = app.active_workspace_cmd_id
    for step_id in ["telegram", "yandex_music", "happ_vpn", "antigravity", "chatgpt"]:
        app.mqtt_dispatcher.on_mqtt_event("ack", {"id": cmd_id, "result": "progress", "data": {"step_id": step_id, "state": "verified"}})

    app.mqtt_dispatcher.on_mqtt_event("ack", {"id": cmd_id, "result": "executed", "data": {}})
    t.join(timeout=2.0)

    all_sent_texts = [call[0][1] for call in ui.send_message.call_args_list]
    assert not any("Рабочий сетап успешно запущен" in t for t in all_sent_texts)
    assert any("неполным подтверждением" in t for t in all_sent_texts)


def test_launcher_recognizes_running_chrome_list_command():
    launcher = LauncherMixin()
    launcher.config = {
        "apps": {
            "Chrome": [
                r"C:\Program Files\Google\Chrome\Application\chrome.exe",
                "--profile-directory=Default",
            ]
        }
    }
    mock_proc = MagicMock()
    mock_proc.info = {"name": "chrome.exe", "pid": 1234}
    with patch("psutil.process_iter", return_value=[mock_proc]), \
         patch.object(LauncherMixin, "_has_visible_window", return_value=True):
        res = launcher.launch_app("Chrome")
        assert res.get("app") == "Chrome"
        assert any("already running verified" in item for item in res.get("launched", []))


def test_launcher_relaunches_chrome_when_no_visible_window():
    launcher = LauncherMixin()
    launcher.config = {
        "apps": {
            "Chrome": [
                r"C:\Program Files\Google\Chrome\Application\chrome.exe",
                "--profile-directory=Default",
            ]
        }
    }
    mock_proc = MagicMock()
    mock_proc.info = {"name": "chrome.exe", "pid": 1234}

    with patch("psutil.process_iter", return_value=[mock_proc]), \
         patch.object(LauncherMixin, "_has_visible_window", return_value=False), \
         patch("subprocess.Popen") as mock_popen, \
         patch("shutil.which", return_value=r"C:\Program Files\Google\Chrome\Application\chrome.exe"), \
         patch("pathlib.Path.exists", return_value=True):
        mock_popen.return_value.poll.return_value = None
        launcher.launch_app("Chrome")
        assert mock_popen.called
        cmd_launched = mock_popen.call_args[0][0]
        assert "--profile-directory=Default" in cmd_launched


def test_chatgpt_configured_in_apps_and_workspace_steps():
    cfg = json.loads((ROOT_DIR / "config.example.json").read_text(encoding="utf-8"))
    assert "ChatGPT" in cfg.get("apps", {})
    assert "%LOCALAPPDATA%" in cfg["apps"]["ChatGPT"] or "chatgpt" in cfg["apps"]["ChatGPT"].lower()

    workspace_steps = cfg.get("apps", {}).get("Рабочий сетап", {}).get("steps", [])
    chatgpt_step = next((s for s in workspace_steps if s.get("id") == "chatgpt"), None)
    assert chatgpt_step is not None
    assert "ChatGPT" in chatgpt_step.get("label", "")
    assert "chatgpt.exe" in [t.lower() for t in chatgpt_step.get("verification", {}).get("targets", [])]


def test_launcher_verifies_configured_targets():
    """Verify launcher verifies that configured target process names are present."""
    class DummyLauncher(LauncherMixin):
        def __init__(self):
            self.config = {
                "scenarios": {
                    "test_scen": {
                        "steps": [{
                            "id": "test_app",
                            "label": "Test App",
                            "command": ["launch.exe"],
                            "verification": {"type": "process_name", "targets": ["target_app.exe"], "timeout": 0.1},
                        }]
                    }
                }
            }

    dl = DummyLauncher()
    fake_proc = MagicMock()
    fake_proc.poll.return_value = None  # Wrapper process is still alive

    # But psutil process_iter does NOT have target app
    with patch("psutil.process_iter", return_value=[]), patch("time.sleep"), patch(
        "subprocess.Popen", return_value=fake_proc
    ), patch("shutil.which", return_value="C:\\launch.exe"):
        res = dl.launch_app("test_scen")
        # Since target_app.exe is not in psutil, it must fail verification
        assert res["success"] is False
        assert "test_app" not in res.get("verified_steps", [])
        assert res.get("failed_step") == "test_app"


def test_launcher_registers_cancel_event_for_single_app():
    """Verify launcher registers cancel_event in workspace_cancellations for single app launch."""
    class DummyLauncher(LauncherMixin):
        def __init__(self):
            self.config = {"apps": {"TestApp": "C:\\test.exe"}}
            self.workspace_lock = threading.Lock()
            self.workspace_cancellations = {}

    dl = DummyLauncher()
    registered = []

    with patch("shutil.which", return_value="C:\\test.exe"), patch("pathlib.Path.exists", return_value=True), patch(
        "subprocess.Popen"
    ) as mock_popen, patch("psutil.process_iter", return_value=[]):
        def check_cancellation(*args, **kwargs):
            registered.append(list(dl.workspace_cancellations.keys()))
            m = MagicMock()
            m.poll.return_value = 0
            return m

        mock_popen.side_effect = check_cancellation
        dl.launch_app("TestApp", workspace_id="ws_single_99")

    assert "ws_single_99" in registered[0]
    # In finally block, it cleans up
    assert "ws_single_99" not in dl.workspace_cancellations


def test_desktop_launcher_cancel_event_returns_cancelled_reason():
    """Verify launch_app returns reason='cancelled' when cancel_event is triggered during step verification."""
    from desktop.launcher import LauncherMixin

    class DummyLauncher(LauncherMixin):
        def __init__(self):
            self.config = {
                "apps": {
                    "TestApp": [r"C:\Windows\notepad.exe"]
                }
            }
            self.workspace_cancellations = {}
            self.workspace_lock = threading.Lock()

    launcher = DummyLauncher()
    ws_id = "ws-cancel-1"

    with patch("subprocess.Popen") as mock_popen, \
         patch("pathlib.Path.exists", return_value=True), \
         patch("psutil.process_iter") as mock_iter:
        mock_proc = MagicMock()
        mock_proc.poll.return_value = None
        mock_popen.return_value = mock_proc

        def _fake_process_iter(*args, **kwargs):
            launcher.workspace_cancellations[ws_id].set()
            return []

        mock_iter.side_effect = _fake_process_iter

        res = launcher.launch_app("TestApp", workspace_id=ws_id)
        assert res.get("success") is False
        assert res.get("cancelled") is True
        assert res.get("reason") == "cancelled"


def test_desktop_action_dispatcher_handles_null_ids_and_numeric_args():
    from desktop.action_dispatcher import ActionDispatcherMixin

    class DummyDispatcher(ActionDispatcherMixin):
        def __init__(self):
            self.acked = []
            self.executed = []
            self.processed_ids = []

        def remember_command(self, cid):
            if cid in self.processed_ids:
                return False
            self.processed_ids.append(cid)
            return True

        def acknowledge(self, command_id, result, data=None):
            self.acked.append((command_id, result, data))

        def send_key_esc(self, count=1, delay=0.3):
            self.executed.append(("esc", count, delay))
            return {"success": True}

    disp = DummyDispatcher()
    disp.process_command({"id": None, "action": "press_esc", "expires": int(time.time()) + 60})
    assert disp.processed_ids == []

    disp.execute_action("cmd-1", "press_esc", {"count": None, "delay": None})
    disp.execute_action("cmd-2", "press_esc", {"count": 1, "delay": float("inf")})
    assert disp.acked[0][1] == "executed"
    assert disp.acked[1][1] == "executed"


def test_launcher_skips_missing_optional_app_and_strips_child_secrets(monkeypatch):
    from desktop.launcher import LauncherMixin

    monkeypatch.setenv("MQTT_PASSWORD", "super-secret-mqtt")
    monkeypatch.setenv("WINDOWS_PASSWORD", "super-secret-win")
    monkeypatch.setenv("CUSTOM_PUBLIC_FLAG", "visible-value")

    class DummyLauncher(LauncherMixin):
        def __init__(self):
            self.config = {
                "apps": {
                    "combo": {
                        "steps": [
                            {
                                "id": "opt_music",
                                "label": "Optional Music",
                                "command": [r"C:\NonExistent\YandexMusic.exe"],
                                "required": False,
                            },
                            {
                                "id": "notepad",
                                "label": "Notepad",
                                "command": [r"C:\Windows\notepad.exe"],
                                "required": True,
                            },
                        ]
                    }
                }
            }
            self.workspace_cancellations = {}
            self.workspace_lock = threading.Lock()

    launcher = DummyLauncher()
    with patch("pathlib.Path.exists", side_effect=lambda *a, **kw: False):
        pass

    orig_exists = Path.exists

    def fake_exists(path_obj):
        if str(path_obj).endswith("notepad.exe"):
            return True
        if "YandexMusic" in str(path_obj):
            return False
        return orig_exists(path_obj)

    progress = []
    with patch.object(Path, "exists", fake_exists), patch("subprocess.Popen") as mock_popen, patch(
        "psutil.process_iter", return_value=[]
    ):
        mock_proc = MagicMock()
        mock_proc.poll.return_value = None
        mock_popen.return_value = mock_proc
        res = launcher.launch_app("combo", progress_callback=progress.append)

    assert res["success"] is True
    assert "notepad" in res["verified_steps"]
    assert res.get("warnings")
    assert any(p.get("state") == "skipped_optional" for p in progress)
    child_env = mock_popen.call_args.kwargs["env"]
    assert "MQTT_PASSWORD" not in child_env
    assert "WINDOWS_PASSWORD" not in child_env
    assert child_env.get("CUSTOM_PUBLIC_FLAG") == "visible-value"
