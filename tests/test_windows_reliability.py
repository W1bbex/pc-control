import itertools
import json
import os
import sqlite3
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

import agent
import boot_agent
from core.process_utils import shell_execute_runas
from core.stealth_guard import StealthOverlay
from desktop.action_dispatcher import ActionDispatcherMixin
from desktop.launcher import LauncherMixin
from desktop.telemetry import TelemetryMixin
from desktop.vpn_manager import VpnManagerMixin
from system.command_history import resolve_command_history_path

pytestmark = pytest.mark.windows


def test_esc_failure_ack_reflects_result():
    dispatcher = ActionDispatcherMixin()
    dispatcher.acknowledge = MagicMock()
    dispatcher.send_key_esc = MagicMock(return_value={"success": False, "sent": 0})
    dispatcher.execute_action("id", "press_esc", {})
    dispatcher.acknowledge.assert_called_once_with("id", "failed", {"success": False, "sent": 0})


def test_incy_env_path_expands_and_launcher_does_not_spawn_twice(tmp_path, monkeypatch):
    executable = tmp_path / "incy.exe"
    executable.write_bytes(b"")
    monkeypatch.setenv("TEST_PC_CONTROL_VPN_DIR", str(tmp_path))
    launcher = LauncherMixin()
    launcher.config = {
        "apps": {"INCY": "%TEST_PC_CONTROL_VPN_DIR%\\incy.exe", "setup": {"steps": [{"id": "vpn", "command": ["unused"], "verification": {"type": "vpn"}}]}},
        "default_vpn": "incy",
    }
    launcher.check_incy_vpn_active = MagicMock(return_value=False)
    launcher.connect_incy_vpn = MagicMock(return_value={"verified": True})
    with patch("desktop.launcher.subprocess.Popen") as popen:
        result = launcher.launch_app("setup", vpn="incy")
    assert result["success"] is True
    launcher.connect_incy_vpn.assert_called_once()
    popen.assert_not_called()


def test_happ_env_path_is_used_for_validation_and_launch(tmp_path, monkeypatch):
    executable = tmp_path / "happ.exe"
    executable.write_bytes(b"")
    monkeypatch.setenv("TEST_PC_CONTROL_VPN_DIR", str(tmp_path))
    launcher = LauncherMixin()
    launcher.config = {
        "apps": {"Happ": "%TEST_PC_CONTROL_VPN_DIR%\\happ.exe", "setup": {"steps": [{"id": "vpn", "command": ["unused"], "verification": {"type": "vpn"}}]}},
        "default_vpn": "happ",
    }
    launcher.check_happ_vpn_active = MagicMock(return_value=False)
    launcher.connect_happ_vpn = MagicMock(return_value={"verified": True})
    with patch("desktop.launcher.subprocess.Popen") as popen:
        result = launcher.launch_app("setup", vpn="happ")
    assert result["success"] is True
    launcher.connect_happ_vpn.assert_called_once()
    popen.assert_not_called()


def test_minimize_failure_does_not_erase_successful_launch():
    launcher = LauncherMixin()
    launcher.config = {"apps": {"setup": {"steps": [], "minimize_after": True}}}
    launcher.minimize_all_windows = MagicMock(side_effect=RuntimeError("COM failure"))
    result = launcher.launch_app("setup")
    assert result["success"] is True
    assert result["desktop_minimized"] is False


def test_missing_incy_returns_without_polling_or_stopping_process(tmp_path):
    vpn = VpnManagerMixin()
    vpn.config = {"apps": {"INCY": str(tmp_path / "missing.exe")}}
    vpn.check_incy_vpn_active = MagicMock(return_value=False)
    vpn._stop_incy_processes = MagicMock()
    result = vpn.connect_incy_vpn()
    assert result == {"verified": False, "reason": "executable_not_found"}
    vpn.check_incy_vpn_active.assert_called_once()
    vpn._stop_incy_processes.assert_not_called()


def test_session0_lock_uses_fallback_when_psexec_fails(tmp_path, make_system_dispatcher):
    executable = tmp_path / "PsExec64.exe"
    executable.write_bytes(b"")
    dispatcher = make_system_dispatcher()
    dispatcher.config = {"unlock": {"psexec_path": str(executable)}}
    dispatcher.acknowledge = MagicMock()
    failed = MagicMock()
    failed.wait.return_value = 1
    succeeded = MagicMock()
    succeeded.wait.return_value = 0
    with patch("system.action_dispatcher.find_active_interactive_session_id", return_value=2), \
         patch("system.action_dispatcher.shutil.which", return_value="tsdiscon.exe"), \
         patch("system.action_dispatcher.subprocess.Popen", side_effect=[failed, succeeded]):
        dispatcher.execute_action("id", "lock", {})
    dispatcher.acknowledge.assert_called_once_with("id", "executed", {"method": "tsdiscon", "session_id": 2})


@pytest.mark.parametrize("module,agent_type", [(agent, agent.PCControlAgent), (boot_agent, boot_agent.SystemAgent)])
def test_state_replace_failure_is_not_marked_as_processed(tmp_path, monkeypatch, module, agent_type):
    instance = agent_type.__new__(agent_type)
    instance.state_lock = threading.Lock()
    instance.processed_ids = ["previous"]
    monkeypatch.setattr(module, "STATE_PATH", tmp_path / "state.json")
    with patch.object(module.os, "replace", side_effect=OSError("disk error")):
        with pytest.raises(OSError):
            instance.remember_command("new")
    assert instance.processed_ids == ["previous"]
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("agent_type", [agent.PCControlAgent, boot_agent.SystemAgent])
def test_failed_state_save_rejects_action_before_execution(agent_type):
    instance = agent_type.__new__(agent_type)
    instance.remember_command = MagicMock(side_effect=OSError("disk error"))
    instance.acknowledge = MagicMock()
    instance._get_action_executor = MagicMock()
    instance.process_command({"id": "id", "action": "lock", "args": {}, "expires": int(time.time()) + 30})
    instance.acknowledge.assert_called_once_with("id", "failed", {"error": "state_persistence_failed"})
    instance._get_action_executor.assert_not_called()


@pytest.mark.parametrize("damage", ["{", '{"processed_ids": "previous"}', None])
def test_system_agent_deduplicates_after_primary_history_is_damaged(tmp_path, monkeypatch, damage):
    state_path = tmp_path / "boot-state.json"
    monkeypatch.setattr(boot_agent, "STATE_PATH", state_path)
    original = boot_agent.SystemAgent.__new__(boot_agent.SystemAgent)
    original.processed_ids = []
    original.state_lock = threading.Lock()
    assert original.remember_command("already-executed")

    if damage is None:
        state_path.unlink()
    else:
        state_path.write_text(damage, encoding="utf-8")

    restarted = boot_agent.SystemAgent.__new__(boot_agent.SystemAgent)
    restarted.processed_ids = []
    restarted.state_lock = threading.Lock()
    restarted.acknowledge = MagicMock()
    restarted._get_action_executor = MagicMock()
    restarted.load_state()

    restarted.process_command({
        "id": "already-executed", "action": "telemetry", "args": {}, "expires": int(time.time()) + 30,
    })
    restarted.acknowledge.assert_called_once_with("already-executed", "duplicate_ignored")
    restarted._get_action_executor.assert_not_called()


def test_system_agent_preserves_corrupted_history_without_a_valid_backup(tmp_path, monkeypatch):
    state_path = tmp_path / "boot-state.json"
    backup_path = state_path.with_name("boot-state.json.bak")
    state_path.write_text("{", encoding="utf-8")
    backup_path.write_text('{"processed_ids": null}', encoding="utf-8")
    monkeypatch.setattr(boot_agent, "STATE_PATH", state_path)
    restarted = boot_agent.SystemAgent.__new__(boot_agent.SystemAgent)
    restarted.processed_ids = []

    with pytest.raises(ValueError, match="valid backup"):
        restarted.load_state()

    assert state_path.read_text(encoding="utf-8") == "{"
    assert backup_path.read_text(encoding="utf-8") == '{"processed_ids": null}'


def test_system_agent_does_not_replace_history_on_transient_read_failure(tmp_path, monkeypatch):
    state_path = tmp_path / "boot-state.json"
    monkeypatch.setattr(boot_agent, "STATE_PATH", state_path)
    instance = boot_agent.SystemAgent.__new__(boot_agent.SystemAgent)
    instance.processed_ids = ["previous"]
    instance.save_state()

    with patch.object(type(state_path), "read_text", side_effect=PermissionError("file is locked")):
        with pytest.raises(PermissionError, match="file is locked"):
            instance.load_state()

    assert instance.processed_ids == ["previous"]
    assert "previous" in state_path.read_text(encoding="utf-8")


@pytest.mark.parametrize("backup_damage", [None, "{"])
def test_system_agent_creates_backup_from_valid_legacy_history(tmp_path, monkeypatch, backup_damage):
    state_path = tmp_path / "boot-state.json"
    backup_path = state_path.with_name("boot-state.json.bak")
    state_path.write_text('{"processed_ids": ["legacy"]}', encoding="utf-8")
    if backup_damage is not None:
        backup_path.write_text(backup_damage, encoding="utf-8")
    monkeypatch.setattr(boot_agent, "STATE_PATH", state_path)
    instance = boot_agent.SystemAgent.__new__(boot_agent.SystemAgent)

    instance.load_state()

    assert instance.processed_ids == ["legacy"]
    assert json.loads(backup_path.read_text(encoding="utf-8")) == {"processed_ids": ["legacy"]}


@pytest.mark.parametrize("data_dir_exists", [False, True])
def test_system_agent_recovers_legacy_backup_after_primary_disappears(tmp_path, monkeypatch, data_dir_exists):
    data_dir = tmp_path / "data"
    if data_dir_exists:
        data_dir.mkdir()
    backup_path = tmp_path / "boot-state.json.bak"
    backup_path.write_text('{"processed_ids": ["legacy"]}', encoding="utf-8")
    state_path = resolve_command_history_path(tmp_path, data_dir)
    monkeypatch.setattr(boot_agent, "STATE_PATH", state_path)
    instance = boot_agent.SystemAgent.__new__(boot_agent.SystemAgent)

    instance.load_state()

    assert instance.processed_ids == ["legacy"]
    assert not (data_dir / "boot-state.json.bak").exists()


def test_system_agent_restart_discards_history_update_when_backup_write_failed(tmp_path, monkeypatch):
    state_path = tmp_path / "boot-state.json"
    backup_path = state_path.with_name("boot-state.json.bak")
    monkeypatch.setattr(boot_agent, "STATE_PATH", state_path)
    instance = boot_agent.SystemAgent.__new__(boot_agent.SystemAgent)
    instance.state_lock = threading.Lock()
    instance.load_state()
    assert instance.remember_command("previous")
    replace = os.replace

    def fail_backup_replace(source, destination):
        if Path(destination) == backup_path:
            raise OSError("backup replace failed")
        replace(source, destination)

    with patch.object(os, "replace", side_effect=fail_backup_replace):
        with pytest.raises(OSError, match="backup replace failed"):
            instance.remember_command("rejected")

    assert instance.processed_ids == ["previous"]
    assert set(tmp_path.iterdir()) == {state_path, backup_path}
    restarted = boot_agent.SystemAgent.__new__(boot_agent.SystemAgent)
    restarted.state_lock = threading.Lock()
    restarted.load_state()
    assert restarted.processed_ids == ["previous"]
    assert restarted.remember_command("rejected")


def test_system_agent_rejects_empty_non_object_args():
    instance = boot_agent.SystemAgent.__new__(boot_agent.SystemAgent)
    instance.acknowledge = MagicMock()
    instance.process_command({"id": "id", "action": "lock", "args": [], "expires": 0})
    instance.acknowledge.assert_called_once_with("id", "invalid_command")


def test_ignored_window_closes_existing_activity_session():
    telemetry = TelemetryMixin()
    telemetry.state_lock = threading.Lock()
    telemetry.current_session_app = "editor.exe"
    telemetry.current_session_title = "Editor"
    telemetry.current_session_exe = "editor.exe"
    telemetry.current_session_start = 1.0
    telemetry.current_session_emoji_id = None
    database = MagicMock()
    with patch("core.activity_db.get_activity_db", return_value=database):
        telemetry._handle_active_app_change("", "LockApp.exe", "")
    database.record_session.assert_called_once()
    assert telemetry.current_session_app is None


def test_same_app_creates_new_session_after_no_foreground():
    instance = agent.PCControlAgent.__new__(agent.PCControlAgent)
    instance.stop_event = MagicMock()
    instance.stop_event.is_set.side_effect = [False, False, False, True]
    instance.get_foreground_window_safe = MagicMock(side_effect=[1, None, 1])
    instance.state_lock = threading.Lock()
    instance.current_session_app = None
    instance.current_session_start = None
    instance.current_session_title = None
    instance.current_session_exe = None
    instance.current_session_emoji_id = None
    instance.emoji_manager = MagicMock()
    instance.emoji_manager.get_cached_emoji_id.return_value = "emoji"
    instance.publish_active_app_update = MagicMock()
    database = MagicMock()
    with patch("desktop.foreground_watcher.resolve_hwnd_app_info", return_value=("editor.exe", "editor.exe", "Editor")), \
         patch("core.app_emoji_manager.read_cached_emoji_id", return_value="emoji"), \
         patch("core.activity_db.get_activity_db", return_value=database):
        instance._fast_foreground_watcher_loop()
    database.record_session.assert_called_once()
    assert instance.current_session_app == "editor.exe"
    assert instance.publish_active_app_update.call_count == 2


def test_empty_title_clears_control_chat_flag():
    instance = agent.PCControlAgent.__new__(agent.PCControlAgent)
    instance.stop_event = MagicMock()
    instance.stop_event.is_set.side_effect = [False, False, True]
    instance.get_foreground_window_safe = MagicMock(return_value=1)
    instance.state_lock = threading.Lock()
    instance.current_session_app = None
    instance.current_session_start = None
    instance.current_session_title = None
    instance.current_session_exe = None
    instance.current_session_emoji_id = None
    instance.emoji_manager = MagicMock()
    instance.publish_active_app_update = MagicMock()
    instance.mqtt_online = True
    with patch("desktop.foreground_watcher.resolve_hwnd_app_info", return_value=("telegram.exe", "telegram.exe", "PC Control")), \
         patch("desktop.foreground_watcher.get_window_title", return_value=""), \
         patch("core.app_emoji_manager.read_cached_emoji_id", return_value="emoji"):
        instance._fast_foreground_watcher_loop()
    assert instance.in_pc_control_chat is False
    assert instance.current_session_title == ""


def test_overlay_cleans_up_if_tk_creation_fails():
    overlay = StealthOverlay(hotkey="Win+W+1")
    overlay._cleanup = MagicMock()
    with patch("core.stealth_guard.user32.SetWindowsHookExW", return_value=1), \
         patch("tkinter.Tk", side_effect=RuntimeError("window error")):
        with pytest.raises(RuntimeError, match="window error"):
            overlay.run()
    overlay._cleanup.assert_called_once()


def test_shell_execute_runas_success_and_failure(monkeypatch):
    """Verify shell_execute_runas handles 64-bit HINSTANCE returns correctly."""
    mock_shell32 = MagicMock()
    # Success handle with high bit set in 32-bit (e.g. 0x80000040)
    mock_shell32.ShellExecuteW.return_value = 0x80000040
    monkeypatch.setattr("ctypes.windll.shell32", mock_shell32)

    ret = shell_execute_runas("test.exe")
    assert ret > 32

    # Error code (e.g. 5 = Access Denied)
    mock_shell32.ShellExecuteW.return_value = 5
    ret_err = shell_execute_runas("test.exe")
    assert ret_err <= 32

def test_windows_helpers_newest_snapshot_codex_v3_boot_retry_and_activity_db(tmp_path, make_system_dispatcher):
    from core.activity_db import ActivityDB
    from desktop import codex_launch
    from desktop.sensors import SensorHelper
    from system import session_manager

    # Newest admin-sensors.json wins by st_mtime
    helper = SensorHelper(tmp_path / "bin" / "AdminSensorCollector.exe")
    data_snap = tmp_path / "data" / "admin-sensors.json"
    hw_snap = tmp_path / "bin" / "admin-sensors.json"
    data_snap.parent.mkdir(parents=True)
    hw_snap.parent.mkdir(parents=True)
    data_snap.write_text('[{"name": "old"}]', encoding="utf-8")
    hw_snap.write_text('[{"name": "fresh"}]', encoding="utf-8")
    os.utime(data_snap, (1000, 1000))
    os.utime(hw_snap, (time.time(), time.time()))
    with patch("desktop.sensors.BASE_DIR", tmp_path):
        assert helper._find_admin_snapshot() == hw_snap
        assert helper.snapshot() == [{"name": "fresh"}]

    # Codex variant 3 launches without local alias file
    with patch.object(codex_launch, "_codex_processes", side_effect=itertools.chain([[]], itertools.repeat([555]))), \
         patch.object(codex_launch.subprocess, "Popen", return_value=MagicMock()) as popen_mock, \
         patch.object(codex_launch.time, "sleep"):
        res = codex_launch.diagnose_codex_launch("3", "%LOCALAPPDATA%\\Missing\\Alias.exe", lambda _: True, timeout=3.0)
    assert res["state"] == "window_visible"
    assert popen_mock.called

    # get_boot_info does not permanently latch unknown across retries
    orig_info = session_manager._cached_boot_info
    orig_time = session_manager._cached_boot_info_time
    try:
        session_manager._cached_boot_info = None
        session_manager._cached_boot_info_time = 0.0
        with patch.object(session_manager.subprocess, "run", side_effect=[
            OSError("timeout"),
            MagicMock(
                returncode=0,
                stdout='<Event xmlns="http://schemas.microsoft.com/win/2004/08/events/event"><EventData><Data Name="BootType">0</Data></EventData></Event>',
            ),
        ]):
            info1 = session_manager.get_boot_info()
            assert info1["boot_type"] == "unknown"
            session_manager._cached_boot_info_time -= 65.0
            info2 = session_manager.get_boot_info()
            assert info2["boot_type"] == "cold_boot"
    finally:
        session_manager._cached_boot_info = orig_info
        session_manager._cached_boot_info_time = orig_time

    # System action dispatcher raises explicitly when no interactive session exists
    disp = make_system_dispatcher()
    disp.acknowledge = MagicMock()
    disp.config = {}
    with patch("system.action_dispatcher.find_active_interactive_session_id", return_value=None):
        disp.execute_action("cmd-lock-fail", "lock", {})
    assert disp.acknowledge.call_args[0][1] == "failed"

    # ActivityDB propagates SQLite failure instead of returning None silently
    db = ActivityDB(tmp_path / "act.db")
    with patch.object(db, "_get_connection") as get_conn_mock:
        mock_conn = MagicMock()
        mock_conn.__enter__.return_value = mock_conn
        mock_conn.execute.side_effect = sqlite3.OperationalError("readonly")
        get_conn_mock.return_value = mock_conn
        with pytest.raises(sqlite3.OperationalError):
            db.record_session("app.exe", "title", "C:\\app.exe", 1_700_000_000.0, 1_700_000_100.0)
    db.close()

def test_extracted_desktop_os_events_helpers():
    from desktop.os_events import is_telegram_control_chat
    assert is_telegram_control_chat("telegram.exe", "pc control bot") is True
    assert is_telegram_control_chat("Telegram.exe", "pc control bot") is True
    assert is_telegram_control_chat(r"C:\Program Files\Telegram Desktop\Telegram.exe", "pc control") is True
    assert is_telegram_control_chat("telegram.exe", "Family Chat") is False
    assert is_telegram_control_chat("notepad.exe", "pc control") is False
    assert is_telegram_control_chat(None, "pc control") is False
    assert is_telegram_control_chat("telegram.exe", None) is False

def test_os_events_win32_ctypes_signatures_configured():
    """Verify desktop.os_events initializes 64-bit safe ctypes signatures for Win32 API calls."""
    import sys
    if sys.platform != "win32":
        pytest.skip("Win32 ctypes test applies only to Windows platform")

    import ctypes
    from ctypes import wintypes

    from desktop.os_events import _ensure_win32_signatures
    _ensure_win32_signatures()

    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32

    assert user32.GetForegroundWindow.restype == wintypes.HWND
    assert user32.GetWindowThreadProcessId.argtypes == [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    assert user32.GetWindowThreadProcessId.restype == wintypes.DWORD
    assert kernel32.OpenProcess.restype == wintypes.HANDLE
    assert kernel32.CloseHandle.argtypes == [wintypes.HANDLE]


def test_config_example_contains_required_vpn_and_yandex_music_steps():
    cfg_path = Path(__file__).resolve().parent.parent / "config.example.json"
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    steps = cfg["apps"]["Рабочий сетап"]["steps"]
    ids = [s.get("id") for s in steps]
    assert "yandex_music" in ids
    assert "vpn" in ids
    assert ids.index("vpn") < ids.index("chrome")
    assert ids.index("vpn") < ids.index("antigravity")


def test_launcher_injects_vpn_step_before_dependent_apps_and_honors_cancel(tmp_path):
    tg = tmp_path / "Telegram.exe"
    chrome = tmp_path / "chrome.exe"
    ag = tmp_path / "Antigravity.exe"
    happ = tmp_path / "Happ.exe"
    for f in (tg, chrome, ag, happ):
        f.write_bytes(b"")

    launcher = LauncherMixin()
    launcher.config = {
        "apps": {
            "Happ": str(happ),
            "Рабочий сетап": {
                "steps": [
                    {"id": "telegram", "label": "Telegram", "command": [str(tg)], "required": True, "verification": {"type": "process_name", "targets": ["telegram.exe"]}},
                    {"id": "chrome", "label": "Chrome", "command": [str(chrome)], "required": True, "verification": {"type": "process_name", "targets": ["chrome.exe"]}},
                ]
            },
        }
    }
    launcher.check_happ_vpn_active = MagicMock(return_value=False)
    launcher.connect_happ_vpn = MagicMock(return_value={"verified": False, "reason": "vpn_verification_timeout"})
    spawned = []
    mock_proc = MagicMock()
    mock_proc.poll.return_value = None

    def fake_popen(cmd, **_kw):
        spawned.append(Path(cmd[0]).name.lower())
        return mock_proc

    with patch("desktop.launcher.subprocess.Popen", side_effect=fake_popen), \
         patch("desktop.launcher.time.sleep"), \
         patch.object(launcher, "_is_step_already_running", side_effect=lambda s: False):
        res = launcher.launch_app("Рабочий сетап", vpn="happ")

    assert res["success"] is False
    assert res["failed_step"] == "happ_vpn"
    assert "chrome.exe" not in spawned

    # Cancel triggered during probe_google_https() must prevent launching Antigravity
    cancel_ev = threading.Event()
    launcher.config["apps"]["setup_ag"] = {
        "steps": [{"id": "antigravity", "label": "Antigravity", "command": [str(ag)], "required": True, "verification": {"type": "process_name", "targets": ["antigravity.exe"]}}]
    }

    def probe_and_cancel(timeout=2.5):
        cancel_ev.set()
        return True

    launcher.probe_google_https = probe_and_cancel
    healed_or_handled, early = launcher._maybe_heal_antigravity(
        launcher._resolve_launch_step(launcher.config["apps"]["setup_ag"]["steps"][0], 0, "setup_ag", "incy", True),
        "setup_ag",
        "incy",
        [],
        [],
        cancel_ev,
        None,
    )
    assert healed_or_handled is True
    assert early is not None
    assert early["cancelled"] is True
