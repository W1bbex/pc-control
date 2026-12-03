import json
import os
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

import agent
import boot_agent
from core.stealth_guard import StealthOverlay
from desktop.action_dispatcher import ActionDispatcherMixin
from desktop.launcher import LauncherMixin
from desktop.telemetry import TelemetryMixin
from desktop.vpn_manager import VpnManagerMixin
from system.action_dispatcher import ActionDispatcherMixin as SystemDispatcher
from system.command_history import resolve_command_history_path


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
    process = MagicMock()
    process.poll.return_value = None
    with patch("desktop.launcher.subprocess.Popen", return_value=process) as popen, patch("desktop.launcher.time.sleep"):
        result = launcher.launch_app("setup", vpn="happ")
    assert result["success"] is True
    assert popen.call_args.args[0][0] == str(executable)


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


def test_session0_lock_uses_fallback_when_psexec_fails(tmp_path):
    executable = tmp_path / "PsExec64.exe"
    executable.write_bytes(b"")
    dispatcher = SystemDispatcher()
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
    with patch("agent.resolve_hwnd_app_info", return_value=("editor.exe", "editor.exe", "Editor")), \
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
    with patch("agent.resolve_hwnd_app_info", return_value=("telegram.exe", "telegram.exe", "PC Control")), \
         patch("agent.get_window_title", return_value=""), \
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
