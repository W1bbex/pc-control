"""Behavioral tests for system.action_dispatcher and system.session_manager helpers."""

from __future__ import annotations

import subprocess
import threading
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from system.action_dispatcher import ActionDispatcher

pytestmark = pytest.mark.windows


def _make_dispatcher(config: dict | None = None) -> tuple[ActionDispatcher, MagicMock]:
    ack = MagicMock()
    disp = ActionDispatcher(
        config or {},
        threading.Lock(),
        acknowledge=ack,
        collect_telemetry=lambda: {"cpu": 10},
        publish_status=MagicMock(),
        top_processes=lambda: [{"pid": 1}],
        turn_off_led=MagicMock(),
        kill_process=MagicMock(return_value={"name": "x"}),
        kill_process_by_pid=MagicMock(return_value={"pid": 1}),
        restart_service=MagicMock(return_value={"service": "s"}),
        restart_desktop_agent=MagicMock(return_value={"restarted": True}),
    )
    return disp, ack


def test_dispatcher_basic_actions_and_errors() -> None:
    disp, ack = _make_dispatcher()
    disp.execute_action("c1", "telemetry", {})
    ack.assert_called_with("c1", "executed", {"cpu": 10})
    disp.execute_action("c2", "top_processes", {})
    ack.assert_called_with("c2", "executed", {"processes": [{"pid": 1}]})
    disp.execute_action("c3", "restart_desktop_agent", {})
    ack.assert_called_with("c3", "executed", {"restarted": True})

    with patch.object(disp, "_execute_common_action", return_value=False):
        disp.execute_action("c4", "unknown_op", {})
    ack.assert_called_with("c4", "unsupported_before_login")

    with patch.object(disp, "_execute_common_action", side_effect=PermissionError("denied")):
        disp.execute_action("c5", "kill", {})
    ack.assert_called_with("c5", "permission_denied", {"error": "denied"})

    with patch.object(disp, "_execute_common_action", side_effect=RuntimeError("boom")):
        disp.execute_action("c6", "kill", {})
    ack.assert_called_with("c6", "failed", {"error": "boom"})


def test_dispatcher_lock_psexec_tsdiscon_and_failure() -> None:
    disp, ack = _make_dispatcher()
    with patch("system.action_dispatcher.find_active_interactive_session_id", return_value=0):
        disp.execute_action("l0", "lock", {})
    assert ack.call_args.args[1] == "failed"

    ok_proc = MagicMock()
    ok_proc.wait.return_value = 0
    with (
        patch("system.action_dispatcher.find_active_interactive_session_id", return_value=2),
        patch.object(disp, "_find_psexec", return_value=("C:\\PsExec64.exe", [])),
        patch("system.action_dispatcher.subprocess.Popen", return_value=ok_proc),
    ):
        disp.execute_action("l1", "lock", {})
    ack.assert_called_with("l1", "executed", {"method": "psexec", "session_id": 2})

    timeout_proc = MagicMock()
    timeout_proc.wait.side_effect = subprocess.TimeoutExpired("psexec", 5)
    with (
        patch("system.action_dispatcher.find_active_interactive_session_id", return_value=2),
        patch.object(disp, "_find_psexec", return_value=("C:\\PsExec64.exe", [])),
        patch("system.action_dispatcher.shutil.which", return_value="C:\\tsdiscon.exe"),
        patch("system.action_dispatcher.subprocess.Popen", side_effect=[timeout_proc, ok_proc]),
    ):
        disp.execute_action("l2", "lock", {})
    timeout_proc.kill.assert_called_once()
    ack.assert_called_with("l2", "executed", {"method": "tsdiscon", "session_id": 2})

    bad_proc = MagicMock()
    bad_proc.wait.return_value = 1
    with (
        patch("system.action_dispatcher.find_active_interactive_session_id", return_value=2),
        patch.object(disp, "_find_psexec", return_value=(None, [])),
        patch("system.action_dispatcher.shutil.which", return_value=None),
    ):
        disp.execute_action("l3", "lock", {})
    assert ack.call_args.args[1] == "failed"
    assert "Neither PsExec nor tsdiscon" in ack.call_args.args[2]["error"]

    with patch("system.action_dispatcher.subprocess.Popen", side_effect=OSError("no exec")):
        ok, err = disp._run_lock_tool(["x"], "tool", 0)
    assert ok is False and "no exec" in (err or "")
    with patch("system.action_dispatcher.subprocess.Popen", return_value=bad_proc):
        ok, err = disp._run_lock_tool(["x"], "tool", 0)
    assert ok is False and "code 1" in (err or "")


def test_dispatcher_unlock_busy_already_unlocked_not_ready_and_success(tmp_path: Path) -> None:
    psexec = tmp_path / "PsExec64.exe"
    pythonw = tmp_path / "pythonw.exe"
    script = tmp_path / "type_password.py"
    for f in (psexec, pythonw, script):
        f.write_bytes(b"")
    cfg = {"unlock": {"psexec_path": str(psexec), "pythonw_path": str(pythonw), "script_path": str(script)}}
    disp, ack = _make_dispatcher(cfg)

    # Busy lock rejects concurrent unlock
    disp.unlock_lock.acquire()
    try:
        disp.execute_action("u-busy", "unlock", {})
        assert ack.call_args.args[1] == "busy"
    finally:
        disp.unlock_lock.release()

    # Already unlocked
    with patch("system.action_dispatcher.active_console_session", return_value={"session": "unlocked"}):
        disp.execute_action("u-open", "unlock", {})
    ack.assert_called_with("u-open", "executed", {"session": "unlocked", "already_unlocked": True})

    # Not ready
    with patch("system.action_dispatcher.active_console_session", return_value={"session": "unknown"}):
        disp.execute_action("u-nr", "unlock", {})
    ack.assert_called_with("u-nr", "not_ready", {"session": "unknown"})

    # Subprocess non-zero exit fails honestly
    fail_cp = subprocess.CompletedProcess([], 2, stdout="", stderr="bad pwd")
    with (
        patch("system.action_dispatcher.active_console_session", return_value={"session": "locked"}),
        patch("system.action_dispatcher.find_active_interactive_session_id", return_value=1),
        patch("system.action_dispatcher.subprocess.run", return_value=fail_cp),
    ):
        disp.execute_action("u-fail", "unlock", {})
    assert ack.call_args.args[1] == "failed"
    assert "bad pwd" in ack.call_args.args[2]["error"]

    # Subprocess ok -> wait confirms unlock
    ok_cp = subprocess.CompletedProcess([], 0, stdout="", stderr="")
    with (
        patch("system.action_dispatcher.active_console_session", side_effect=[{"session": "locked"}, {"session": "unlocked"}]),
        patch("system.action_dispatcher.find_active_interactive_session_id", return_value=1),
        patch("system.action_dispatcher.subprocess.run", return_value=ok_cp),
    ):
        disp.execute_action("u-ok", "unlock", {})
    ack.assert_called_with("u-ok", "executed", {"session": "unlocked"})


def test_dispatcher_resolve_unlock_tools_missing_files(tmp_path: Path) -> None:
    disp, _ = _make_dispatcher({"unlock": {"psexec_path": str(tmp_path / "missing.exe")}})
    with patch.object(disp, "_find_psexec", return_value=(None, [])):
        with pytest.raises(FileNotFoundError, match="PsExec64"):
            disp._resolve_unlock_tools()


def test_session_manager_single_instance_and_boot_info(monkeypatch: pytest.MonkeyPatch) -> None:
    from system import session_manager

    fake_k32 = MagicMock()
    fake_k32.CreateMutexW.return_value = 42
    monkeypatch.setattr(session_manager, "_configure_kernel32", lambda: fake_k32)

    with patch("system.session_manager.ctypes.get_last_error", return_value=0):
        assert session_manager.acquire_single_instance() == 42
    session_manager.release_single_instance(42)
    fake_k32.ReleaseMutex.assert_called_once_with(42)
    fake_k32.CloseHandle.assert_called_once_with(42)
    session_manager.release_single_instance(None)

    with (
        patch("system.session_manager.ctypes.get_last_error", return_value=183),
        pytest.raises(SystemExit, match="already running"),
    ):
        session_manager.acquire_single_instance()

    # Boot info cache hit & fast startup fallback
    monkeypatch.setattr(
        session_manager,
        "_cached_boot_info",
        {"boot_type": "cold_boot", "boot_code": 0, "boot_label": "Cold", "fast_startup_enabled": False},
    )
    info = session_manager.get_boot_info(allow_subprocess=False)
    assert info["boot_type"] == "cold_boot"
