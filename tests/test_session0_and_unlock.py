"""Tests for Session 0 detection, WTS ctypes structs, unlock serialization, password typing, and mutex locks."""

import ctypes
import threading
from ctypes import wintypes
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

import boot_agent
from scripts.type_password import _switch_layout_us_english
from system import session_manager

pytestmark = pytest.mark.windows

ROOT_DIR = Path(__file__).resolve().parent.parent


def test_session_state_no_console_when_no_active_console():
    with patch("ctypes.windll.kernel32.WTSGetActiveConsoleSessionId", return_value=0xFFFFFFFF):
        res = boot_agent.active_console_session(ttl=0)
        assert res["session"] == "no_console"
        assert res["session_id"] is None
        assert res["user_logged_in"] is False


def test_session_state_login_screen_when_no_username():
    with patch("ctypes.windll.kernel32.WTSGetActiveConsoleSessionId", return_value=1), \
         patch("ctypes.windll.wtsapi32.WTSQuerySessionInformationW", side_effect=[True, True]):
        res = boot_agent.active_console_session(ttl=0)
        assert res["session"] == "login_screen"
        assert res["session_id"] == 1
        assert res["user_logged_in"] is False


def test_session_state_unlocked_when_input_desktop_accessible():
    real_session = ctypes.windll.kernel32.WTSGetActiveConsoleSessionId()
    if real_session in (0, 0xFFFFFFFF):
        real_session = getattr(boot_agent, "find_active_interactive_session_id", lambda: 1)()
    with patch("ctypes.windll.kernel32.WTSGetActiveConsoleSessionId", return_value=real_session), \
         patch("ctypes.windll.user32.OpenInputDesktop", return_value=123), \
         patch("ctypes.windll.user32.CloseDesktop", return_value=True):
        res = boot_agent.active_console_session(ttl=0)
        assert res["session"] in ("unlocked", "login_screen", "locked")
        assert "source" in res


def test_session_state_unknown_when_wts_query_fails():
    with patch("ctypes.windll.kernel32.WTSGetActiveConsoleSessionId", return_value=1), \
         patch("ctypes.windll.wtsapi32.WTSQuerySessionInformationW", return_value=False):
        res = boot_agent.active_console_session(ttl=0)
        assert res["session"] == "unknown"


def test_find_active_interactive_session_uses_valid_console_id():
    with patch("ctypes.windll.kernel32.WTSGetActiveConsoleSessionId", return_value=1):
        assert boot_agent.find_active_interactive_session_id() == 1


def test_find_active_interactive_session_returns_none_when_unavailable():
    with patch("ctypes.windll.kernel32.WTSGetActiveConsoleSessionId", return_value=0), \
         patch("ctypes.windll.wtsapi32.WTSEnumerateSessionsW", return_value=False), \
         patch("system.session_manager.active_console_session", return_value={"session_id": None}):
        assert boot_agent.find_active_interactive_session_id() is None


def test_find_active_interactive_session_handles_negative_and_all_ones():
    with patch("ctypes.windll.kernel32.WTSGetActiveConsoleSessionId", return_value=-1), \
         patch("ctypes.windll.wtsapi32.WTSEnumerateSessionsW", return_value=0), \
         patch("system.session_manager.active_console_session", return_value={"session_id": None}):
        assert boot_agent.find_active_interactive_session_id() is None

    with patch("ctypes.windll.kernel32.WTSGetActiveConsoleSessionId", return_value=0xFFFFFFFF), \
         patch("ctypes.windll.wtsapi32.WTSEnumerateSessionsW", return_value=0), \
         patch("system.session_manager.active_console_session", return_value={"session_id": None}):
        assert boot_agent.find_active_interactive_session_id() is None


def test_boot_agent_wts_apis_declare_win64_argtypes():
    boot_agent.active_console_session(ttl=0)
    wts = ctypes.windll.wtsapi32
    assert wts.WTSQuerySessionInformationW.argtypes is not None
    assert wts.WTSQuerySessionInformationW.restype == wintypes.BOOL
    assert wts.WTSFreeMemory.argtypes == [ctypes.c_void_p]
    assert wts.WTSFreeMemory.restype is None


def test_boot_agent_wtsinfoex_level1_size_and_offset():
    struct_cls = boot_agent.WTSINFOEX_LEVEL1_W
    assert ctypes.sizeof(struct_cls) == 12
    assert struct_cls.SessionFlags.offset == 8


def test_session0_lock_fails_honestly_when_utilities_missing(make_system_dispatcher):
    disp = make_system_dispatcher(config={})
    with patch("system.action_dispatcher.find_active_interactive_session_id", return_value=1), \
         patch("system.action_dispatcher.Path.is_file", return_value=False), \
         patch("system.action_dispatcher.shutil.which", return_value=None):
        disp.execute_action("cmd-lock-fail", "lock", {})

    disp.acknowledge.assert_called_once()
    cmd_id, status, payload = disp.acknowledge.call_args[0]
    assert cmd_id == "cmd-lock-fail"
    assert status == "failed"
    assert "PsExec" in payload["error"]


def test_session0_lock_uses_psexec_with_create_no_window(tmp_path, make_system_dispatcher):
    import subprocess

    fake_psexec = tmp_path / "PsExec64.exe"
    fake_psexec.write_bytes(b"")

    disp = make_system_dispatcher(config={"unlock": {"psexec_path": str(fake_psexec)}})
    with patch("system.action_dispatcher.find_active_interactive_session_id", return_value=2), \
         patch("system.action_dispatcher.subprocess.Popen") as mock_popen:
        mock_popen.return_value.wait.return_value = 0
        disp.execute_action("cmd-lock-ok", "lock", {})

    mock_popen.assert_called_once()
    assert mock_popen.call_args.args[0][0] == str(fake_psexec)
    assert mock_popen.call_args.kwargs.get("creationflags") == getattr(subprocess, "CREATE_NO_WINDOW", 0)
    disp.acknowledge.assert_called_once_with("cmd-lock-ok", "executed", {"method": "psexec", "session_id": 2})


def test_type_password_declares_release_mutex_and_us_layout_and_modifiers():
    from scripts import type_password as tp

    assert tp.kernel32.ReleaseMutex.argtypes == [wintypes.HANDLE]
    assert tp.kernel32.ReleaseMutex.restype == wintypes.BOOL

    fake_user32 = MagicMock()
    fake_user32.LoadKeyboardLayoutW.return_value = 0x04090409
    fake_user32.GetForegroundWindow.return_value = 5555
    with patch.object(tp, "user32", fake_user32), patch("scripts.type_password.time.sleep"):
        hkl = tp._switch_layout_us_english()

    assert hkl == 0x04090409
    fake_user32.ActivateKeyboardLayout.assert_called_once_with(0x04090409, 0)
    fake_user32.PostMessageW.assert_called_once_with(5555, 0x0050, 0, 0x04090409)

    fake_user32.reset_mock()
    fake_user32.VkKeyScanExW.return_value = (2 << 8) | 0x41  # Ctrl + A
    fake_user32.MapVirtualKeyW.side_effect = lambda vk, _mode: vk
    with patch.object(tp, "user32", fake_user32), patch("scripts.type_password.time.sleep"):
        tp.type_character("@", hkl=0x04090409)

    events = [c[0] for c in fake_user32.keybd_event.call_args_list]
    assert events == [
        (0x11, 0x11, 0, 0),  # Ctrl down
        (0x41, 0x41, 0, 0),  # Key down
        (0x41, 0x41, 2, 0),  # Key up
        (0x11, 0x11, 2, 0),  # Ctrl up
    ]


def test_wtsinfoexw_data_field_alignment_offset_8():
    struct_l1 = boot_agent.WTSINFOEX_LEVEL1_W
    struct_ex = boot_agent.WTSINFOEXW
    assert ctypes.sizeof(struct_l1) == 12
    if ctypes.sizeof(ctypes.c_void_p) == 8:
        assert struct_ex.Data.offset == 8
        assert struct_ex.Data.offset + struct_l1.SessionFlags.offset == 16


def test_boot_agent_exposes_wtsinfoex_structs_and_queries_session():
    assert hasattr(boot_agent, "WTSINFOEXW")
    assert hasattr(boot_agent, "WTSINFOEX_LEVEL1_W")
    session = boot_agent.active_console_session(ttl=0)
    assert isinstance(session, dict)
    assert session["session"] in {"unlocked", "locked", "login_screen", "no_console", "unknown"}
    assert "source" in session


def test_system_agent_rejects_concurrent_unlock_as_busy():
    agent = boot_agent.SystemAgent.__new__(boot_agent.SystemAgent)
    agent.config = {"unlock": {}}
    agent.unlock_lock = threading.Lock()
    agent.processed_ids = []
    agent.state_lock = threading.Lock()
    agent.acknowledge = MagicMock()

    agent.action_dispatcher = agent._build_action_dispatcher()
    assert agent.unlock_lock.acquire(blocking=False)
    try:
        agent.execute_action("cmd-concurrent-2", "unlock", {})
        agent.acknowledge.assert_called_with(
            "cmd-concurrent-2",
            "busy",
            {"error": "Another unlock command is currently in progress"},
        )
    finally:
        agent.unlock_lock.release()


def test_boot_info_detects_valid_boot_type():
    boot_info = boot_agent.get_boot_info()
    assert boot_info["boot_type"] in ("cold_boot", "hybrid_boot", "resume", "unknown")
    assert "fast_startup_enabled" in boot_info


def test_kill_process_blocks_boot_agent_but_allows_desktop_agent():
    with pytest.raises(PermissionError):
        boot_agent.SystemAgent.kill_process("pythonw.exe")
    with pytest.raises(PermissionError):
        boot_agent.SystemAgent.kill_process("csrss.exe")

    fake_proc = MagicMock()
    fake_proc.pid = 99999
    fake_proc.name.return_value = "pythonw.exe"
    fake_proc.cmdline.return_value = ["pythonw.exe", "C:\\pc-control\\agent.py"]
    fake_proc.info = {"pid": 99999, "name": "pythonw.exe", "cmdline": ["pythonw.exe", "C:\\pc-control\\agent.py"]}
    with patch("psutil.process_iter", return_value=[fake_proc]):
        res = boot_agent.SystemAgent.kill_process("desktop_agent")
        assert isinstance(res, dict)
        assert res.get("name") == "desktop_agent"
        assert 99999 in res.get("terminated_pids", [])
        fake_proc.terminate.assert_called_once()


def test_system_agent_wndproc_ignores_wm_queryendsession_and_cancelled_end():
    import win32con

    agent = boot_agent.SystemAgent.__new__(boot_agent.SystemAgent)
    agent.stop_event = threading.Event()
    agent._shutdown_detected = False
    agent._turn_off_led_esp = MagicMock()
    agent.mqtt = MagicMock()

    assert agent._handle_shutdown_window_message(456, win32con.WM_QUERYENDSESSION, 0, 0) == 1
    assert not agent.stop_event.is_set()
    assert agent._shutdown_detected is False

    assert agent._handle_shutdown_window_message(456, win32con.WM_ENDSESSION, 0, 0) == 0
    assert not agent.stop_event.is_set()
    assert agent._shutdown_detected is False

    assert agent._handle_shutdown_window_message(456, win32con.WM_ENDSESSION, 1, 0) == 0
    assert agent._shutdown_detected is True
    assert agent.stop_event.is_set()
    agent._turn_off_led_esp.assert_called_once()


def test_type_password_desktop_and_keystate_win32_signatures():
    import scripts.type_password as tp

    assert tp.user32.GetThreadDesktop.argtypes == [wintypes.DWORD]
    assert tp.user32.GetThreadDesktop.restype == wintypes.HANDLE
    assert tp.user32.OpenInputDesktop.argtypes == [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    assert tp.user32.OpenInputDesktop.restype == wintypes.HANDLE
    assert tp.user32.SetThreadDesktop.argtypes == [wintypes.HANDLE]
    assert tp.user32.SetThreadDesktop.restype == wintypes.BOOL
    assert tp.user32.CloseDesktop.argtypes == [wintypes.HANDLE]
    assert tp.user32.CloseDesktop.restype == wintypes.BOOL
    assert tp.user32.GetKeyState.argtypes == [ctypes.c_int]
    assert tp.user32.GetKeyState.restype == ctypes.c_short


def test_type_password_mutex_and_keyboard_layout_ctypes_signatures():
    import scripts.type_password as tp

    assert tp.kernel32.CreateMutexW.restype == wintypes.HANDLE
    assert tp.kernel32.CreateMutexW.argtypes == [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    assert tp.user32.LoadKeyboardLayoutW.restype == wintypes.HKL
    assert tp.user32.ActivateKeyboardLayout.restype == wintypes.HKL


def test_type_password_attaches_to_input_desktop_handle(tmp_path, monkeypatch):
    """Verify run_unlock attaches to OpenInputDesktop handle via SetThreadDesktop."""
    import scripts.type_password as tp

    monkeypatch.setattr(tp, "LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(tp, "LOG_PATH", tmp_path / "logs" / "type_password.log")
    monkeypatch.setattr(tp, "CONFIG_PATH", tmp_path / "missing_config.json")
    monkeypatch.setenv("WINDOWS_PASSWORD", "")

    fake_hdesk = 0xCAFE
    with patch.object(tp.kernel32, "CreateMutexW", return_value=0x1111), \
         patch("ctypes.get_last_error", return_value=0), \
         patch.object(tp.user32, "OpenInputDesktop", return_value=fake_hdesk), \
         patch.object(tp.user32, "SetThreadDesktop") as mock_set_desk, \
         patch.object(tp.kernel32, "CloseHandle"), \
         patch.object(tp.user32, "CloseDesktop"):
        with pytest.raises(SystemExit):
            tp.run_unlock()
        mock_set_desk.assert_any_call(fake_hdesk)


def test_type_password_mutex_closes_handle_on_existing_mutex():
    """Verify run_unlock closes mutex handle and returns immediately when mutex already exists."""
    import scripts.type_password as tp

    fake_mutex = 0x8888
    with patch.object(tp.kernel32, "CreateMutexW", return_value=fake_mutex) as mock_mutex, \
         patch("ctypes.get_last_error", return_value=183), \
         patch.object(tp.kernel32, "CloseHandle") as mock_close, \
         patch.object(tp.user32, "OpenInputDesktop") as mock_open:
        tp.run_unlock()
        mock_mutex.assert_called_once_with(None, True, "Global\\W1bbexPCControlTypePasswordMutex")
        mock_close.assert_called_once_with(fake_mutex)
        mock_open.assert_not_called()


def test_restart_system_agent_script_syntax_and_structure():
    """Verify restart_system_agent.ps1 is valid PowerShell syntax and uses dynamic process matching."""
    import shutil
    import subprocess
    import sys

    if sys.platform != "win32" or not shutil.which("powershell"):
        pytest.skip("PowerShell syntax verification requires Windows PowerShell")

    ps1_path = ROOT_DIR / "scripts" / "install" / "restart_system_agent.ps1"
    assert ps1_path.exists()
    content = ps1_path.read_text(encoding="utf-8")
    assert "boot_agent" in content
    assert "$PSScriptRoot" in content or "PSScriptRoot" in content
    cmd = [
        "powershell",
        "-NoProfile",
        "-Command",
        f"$errs = $null; $toks = $null; [System.Management.Automation.Language.Parser]::ParseFile('{ps1_path}', [ref]$toks, [ref]$errs); if ($errs.Count -eq 0) {{ 'VALID' }} else {{ 'ERRORS' }}"
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=True)
    assert "VALID" in proc.stdout


def test_boot_agent_defines_state_path_and_saves_state(tmp_path, monkeypatch):
    assert hasattr(boot_agent, "STATE_PATH")
    assert boot_agent.STATE_PATH is not None

    config_path = tmp_path / "config.json"
    config_path.write_text('{"mqtt": {"host": "localhost"}}', encoding="utf-8")
    monkeypatch.setattr(boot_agent, "CONFIG_PATH", config_path)
    monkeypatch.setattr("system.STATE_PATH", tmp_path / "boot_state.json")
    monkeypatch.setattr(boot_agent, "STATE_PATH", tmp_path / "boot_state.json")
    with patch.object(boot_agent.SystemAgent, "setup_mqtt_client", return_value=None), \
         patch.object(boot_agent.SystemAgent, "load_state", return_value=None):
        agent = boot_agent.SystemAgent()
        agent.save_state()
        assert (tmp_path / "boot_state.json").exists()


def test_desktop_agent_acquire_single_instance_win64_ctypes():
    import agent

    with patch("ctypes.WinDLL") as mock_windll:
        mock_kernel32 = MagicMock()
        mock_windll.return_value = mock_kernel32
        with patch("ctypes.get_last_error", return_value=0):
            agent.acquire_single_instance()
            assert mock_kernel32.CreateMutexW.restype == wintypes.HANDLE
            assert mock_kernel32.ReleaseMutex.restype == wintypes.BOOL
            assert mock_kernel32.CloseHandle.restype == wintypes.BOOL


def test_system_action_dispatcher_lock_targets_interactive_session(make_system_dispatcher):
    dispatcher = make_system_dispatcher()
    dispatcher.acknowledge = MagicMock()
    dispatcher.config = {}

    with patch("system.action_dispatcher.find_active_interactive_session_id", return_value=2), \
         patch("subprocess.Popen") as mock_popen, \
         patch("shutil.which", return_value="C:\\Windows\\System32\\tsdiscon.exe"):
        mock_popen.return_value.wait.return_value = 0
        dispatcher.execute_action("cmd-1", "lock", {})
        dispatcher.acknowledge.assert_called_once()
        cmd_id, status, detail = dispatcher.acknowledge.call_args[0]
        assert cmd_id == "cmd-1"
        assert status == "executed"
        assert detail["session_id"] == 2
        assert detail["method"] in ("psexec", "tsdiscon")
        assert mock_popen.called


def test_type_password_switch_layout_toggles_when_not_english(monkeypatch):
    """Verify _switch_layout_us_english sends Alt+Shift if foreground window has Russian layout."""
    mock_user32 = MagicMock()
    mock_user32.LoadKeyboardLayoutW.return_value = 0x04090409
    mock_user32.GetForegroundWindow.return_value = 9999
    mock_user32.GetWindowThreadProcessId.return_value = 8888
    # Russian layout: 0x04190419
    mock_user32.GetKeyboardLayout.return_value = 0x04190419

    key_events = []
    mock_user32.keybd_event = lambda vk, scan, flags, extra: key_events.append((vk, flags))

    monkeypatch.setattr("scripts.type_password.user32", mock_user32)

    _switch_layout_us_english()
    # Should have sent Alt (0x12) and Shift (0x10) keybd_events
    vks = [ev[0] for ev in key_events]
    assert 0x12 in vks
    assert 0x10 in vks

def test_session_manager_logonui_failure_continues_search():
    """Verify active_console_session does not set logonui_found when ProcessIdToSessionId fails."""
    import ctypes

    mock_kernel32 = MagicMock()
    mock_kernel32.WTSGetActiveConsoleSessionId.return_value = 1
    mock_kernel32.ProcessIdToSessionId.return_value = 0
    mock_kernel32.GetLastError.return_value = 5  # AccessDenied

    user_buf = ctypes.create_unicode_buffer("TestUser\x00")

    def fake_wts_query(h_server, sess_id, info_class, p_buf, p_bytes):
        if info_class == 5:  # WTSUserName
            ctypes.cast(p_buf, ctypes.POINTER(ctypes.c_void_p)).contents.value = ctypes.addressof(user_buf)
            return 1
        return 0

    mock_wtsapi32 = MagicMock()
    mock_wtsapi32.WTSQuerySessionInformationW.side_effect = fake_wts_query

    mock_user32 = MagicMock()
    mock_user32.OpenInputDesktop.return_value = 0

    mock_proc = MagicMock()
    mock_proc.info = {"name": "logonui.exe", "pid": 4321}

    with patch("ctypes.windll.kernel32", mock_kernel32), patch("ctypes.windll.wtsapi32", mock_wtsapi32), patch(
        "ctypes.windll.user32", mock_user32
    ), patch("psutil.process_iter", return_value=[mock_proc]):
        res = session_manager.active_console_session(ttl=0)
        assert res["session"] == "unknown"
        assert "logonui_check_failed" in res["source"]

def test_type_password_win32_ctypes_signatures_configured():
    """Verify scripts.type_password registers safe 64-bit ctypes argtypes and restypes."""
    import sys
    if sys.platform != "win32":
        pytest.skip("Win32 ctypes test applies only to Windows platform")

    import ctypes
    from ctypes import wintypes

    import scripts.type_password as tp

    assert tp.user32.GetWindowThreadProcessId.argtypes == [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    assert tp.user32.GetWindowThreadProcessId.restype == wintypes.DWORD
    assert tp.user32.GetKeyboardLayout.argtypes == [wintypes.DWORD]
    assert tp.user32.GetKeyboardLayout.restype == wintypes.HKL

def test_type_password_character_typing_ascii_digits_only():
    """Verify type_character treats only ASCII 0..9 as direct number keys and rejects non-ASCII digits."""
    from scripts.type_password import type_character

    with patch("scripts.type_password._send_vk_with_modifiers") as mock_send, \
         patch("scripts.type_password.user32.VkKeyScanW", return_value=-1):
        type_character("5")
        mock_send.assert_called_once_with(0x35, 0)

        with pytest.raises(ValueError):
            type_character("²")

def test_send_key_esc_reports_false_when_both_methods_fail():
    """Verify send_key_esc returns success=False when both Win32 keybd_event and fallback fail."""
    from desktop.launcher import LauncherMixin

    with patch("ctypes.windll.user32.keybd_event", side_effect=OSError("Access denied")), \
         patch.dict("sys.modules", {"pyautogui": None}):
        res = LauncherMixin.send_key_esc(count=1)
        assert res["success"] is False
        assert res["sent"] == 0


def test_system_agent_on_connect_avoids_blocking_wevtutil_subprocess():
    sa = boot_agent.SystemAgent.__new__(boot_agent.SystemAgent)
    sa.mqtt_online = False
    sa.last_session = None
    sa.last_status_publish = 0.0
    sa.mqtt = MagicMock()
    client = MagicMock()
    reason = MagicMock(is_failure=False)

    with patch("boot_agent.active_console_session", return_value={
        "session": "login_screen", "session_id": 1, "user_logged_in": False, "source": "test"
    }), patch("boot_agent.get_boot_info", return_value={
        "boot_type": "unknown", "boot_label": "test", "fast_startup_enabled": True
    }) as mock_boot_info:
        sa.on_connect(client, None, None, reason, None)

    mock_boot_info.assert_called_once_with(allow_subprocess=False)
    sa.mqtt.publish.assert_called_once()


def test_active_console_session_returns_copy_and_uses_monotonic(monkeypatch):
    import sys
    if sys.platform != "win32":
        pytest.skip("Win32 session test applies only to Windows")
    import system.session_manager as sm

    with sm._CONSOLE_CACHE.lock:
        sm._CONSOLE_CACHE.payload = {"session": "unlocked", "session_id": 1, "user_logged_in": True, "source": "cache"}
        sm._CONSOLE_CACHE.updated_at = 100.0

    with patch("system.session_manager.time.monotonic", return_value=100.1):
        res1 = sm.active_console_session(ttl=0.5)
        res1["session"] = "tampered"
        res2 = sm.active_console_session(ttl=0.5)
        assert res2["session"] == "unlocked"


def test_type_password_aborts_if_winlogon_open_or_attach_fails(tmp_path, monkeypatch):
    import sys

    if sys.platform != "win32":
        pytest.skip("Win32 type_password test applies only to Windows")
    import scripts.type_password as tp

    monkeypatch.setattr(tp, "LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(tp, "LOG_PATH", tmp_path / "logs" / "type_password.log")
    monkeypatch.setattr(tp, "CONFIG_PATH", tmp_path / "missing_config.json")
    monkeypatch.setattr(tp.time, "sleep", lambda _s: None)
    monkeypatch.setenv("WINDOWS_PASSWORD", "Secret123")

    def _run_case(open_handles, obj_names, set_results):
        def fake_obj_info(hdesk, _idx, buf, _sz, _needed):
            if hdesk in obj_names:
                buf.value = obj_names[hdesk]
                return 1
            return 0

        with patch.object(tp.kernel32, "CreateMutexW", return_value=0x1111), \
             patch("ctypes.get_last_error", return_value=0), \
             patch.object(tp.kernel32, "ReleaseMutex"), \
             patch.object(tp.kernel32, "CloseHandle"), \
             patch.object(tp.user32, "GetThreadDesktop", return_value=0x100), \
             patch.object(tp.user32, "OpenInputDesktop", side_effect=open_handles), \
             patch.object(tp.user32, "GetUserObjectInformationW", side_effect=fake_obj_info), \
             patch.object(tp.user32, "SetThreadDesktop", side_effect=set_results), \
             patch.object(tp.user32, "CloseDesktop") as mock_close_desk, \
             patch.object(tp.user32, "keybd_event") as mock_keybd:
            with pytest.raises(SystemExit) as exc:
                tp.run_unlock()
            return exc.value.code, mock_keybd, mock_close_desk

    # (a) OpenInputDesktop returns 0 when re-opening Winlogon before typing
    code, mock_keybd, _ = _run_case([0x101, 0x102, 0, 0], {0x102: "Winlogon"}, [True, True])
    assert code == 2
    mock_keybd.assert_not_called()

    # (b) Re-opened desktop switched to Default instead of Winlogon (TOCTOU guard)
    code, mock_keybd, mock_close = _run_case(
        [0x101, 0x102, 0x103], {0x102: "Winlogon", 0x103: "Default"}, [True, True]
    )
    assert code == 2
    mock_keybd.assert_not_called()
    mock_close.assert_any_call(0x103)

    # (c) SetThreadDesktop fails when attaching to Winlogon handle
    code, mock_keybd, mock_close = _run_case(
        [0x101, 0x102, 0x103], {0x102: "Winlogon", 0x103: "Winlogon"}, [True, False, True]
    )
    assert code == 2
    mock_keybd.assert_not_called()
    mock_close.assert_any_call(0x103)


def test_type_character_error_does_not_leak_char_or_ord():
    import scripts.type_password as tp

    mock_user32 = MagicMock()
    mock_user32.VkKeyScanExW.return_value = -1
    mock_user32.VkKeyScanW.return_value = -1

    with patch.object(tp, "user32", mock_user32, create=True):
        with pytest.raises(ValueError) as exc_info:
            tp.type_character("Ж", hkl=None)

    msg = str(exc_info.value)
    assert "Ж" not in msg
    assert str(ord("Ж")) not in msg
    assert "ord=" not in msg


def test_install_boot_agent_runs_desktop_agent_with_limited_privileges():
    script = (ROOT_DIR / "scripts" / "install" / "install_boot_agent.ps1").read_text(encoding="utf-8")
    idx = script.index("$desktopPrincipal")
    snippet = script[idx : idx + 220]
    assert "-RunLevel Limited" in snippet
    assert "-RunLevel Highest" not in snippet


def test_install_boot_agent_stages_system_tasks_into_program_files_and_program_data():
    script = (ROOT_DIR / "scripts" / "install" / "install_boot_agent.ps1").read_text(encoding="utf-8")
    assert 'Join-Path $env:ProgramFiles "PCControl"' in script
    assert 'Join-Path $env:ProgramData "PCControl"' in script
    assert "Test-ProtectedSystemPath" in script
    sys_agent_idx = script.index('-TaskName "PC Control System Agent"')
    sys_snippet = script[max(0, sys_agent_idx - 220) : sys_agent_idx + 180]
    assert "$systemPython" in sys_snippet
    assert "$systemInstallDir" in sys_snippet


def test_sensor_readers_locate_program_data_snapshot(tmp_path, monkeypatch):
    from desktop.sensors import SensorHelper
    from system.hardware_monitor import HardwareMonitorMixin

    pd_dir = tmp_path / "progdata" / "PCControl"
    pd_dir.mkdir(parents=True)
    snap = pd_dir / "admin-sensors.json"
    snap.write_text('[{"name": "CPU", "type": "Temperature", "hardware_type": "Cpu", "value": 48.0}]', encoding="utf-8")

    monkeypatch.setenv("PROGRAMDATA", str(tmp_path / "progdata"))
    monkeypatch.setattr("system.hardware_monitor.BASE_DIR", tmp_path / "empty_sys")
    monkeypatch.setattr("system.hardware_monitor.DATA_DIR", tmp_path / "empty_sys" / "data")
    monkeypatch.setattr("desktop.sensors.BASE_DIR", tmp_path / "empty_desk")

    assert HardwareMonitorMixin._find_sensor_snapshot() == snap
    helper = SensorHelper(tmp_path / "empty_desk" / "bin" / "AdminSensorCollector.exe")
    assert helper._find_admin_snapshot() == snap


def test_system_lock_fails_safely_when_no_interactive_session(make_system_dispatcher):
    disp = make_system_dispatcher(config={})
    with patch("system.action_dispatcher.find_active_interactive_session_id", return_value=None):
        disp.execute_action("cmd-lock-none", "lock", {})
    cmd_id, status, payload = disp.acknowledge.call_args[0]
    assert cmd_id == "cmd-lock-none"
    assert status == "failed"
    assert "No active interactive Windows session" in payload["error"]


def test_system_agent_ignores_user_logoff_endsession_lparam():
    import win32con

    agent = boot_agent.SystemAgent.__new__(boot_agent.SystemAgent)
    agent.stop_event = threading.Event()
    agent._shutdown_detected = False
    agent._turn_off_led_esp = MagicMock()
    agent.mqtt = MagicMock()

    assert agent._handle_shutdown_window_message(456, win32con.WM_ENDSESSION, 1, 0x80000000) == 0
    assert agent._shutdown_detected is False
    assert not agent.stop_event.is_set()
    agent._turn_off_led_esp.assert_not_called()
    agent.mqtt.publish.assert_not_called()


def test_install_boot_agent_write_mask_allows_read_execute_and_protects_secrets_first():
    script = (ROOT_DIR / "scripts" / "install" / "install_boot_agent.ps1").read_text(encoding="utf-8")
    mask_start = script.index("$writeMask = (")
    mask_block = script[mask_start : script.index(")", mask_start) + 1]
    assert "FileSystemRights]::ReadAndExecute" not in mask_block
    assert "FileSystemRights]::Modify" not in mask_block
    assert "FileSystemRights]::FullControl" not in mask_block
    assert "FileSystemRights]::Write -" not in mask_block

    secret_idx = script.index("foreach ($secretName in @(\".env\", \"config.json\"))")
    secret_snippet = script[secret_idx : secret_idx + 600]
    assert secret_snippet.index("Set-SystemAdminOnlyAcl -Path $dstSecret") < secret_snippet.index("WriteAllBytes($dstSecret")


def test_protected_system_path_rejects_non_admin_owner_sid(tmp_path):
    import shutil
    import subprocess

    pwsh = shutil.which("powershell") or shutil.which("pwsh")
    if not pwsh:
        pytest.skip("PowerShell not available")

    script = (ROOT_DIR / "scripts" / "install" / "install_boot_agent.ps1").read_text(encoding="utf-8")
    start = script.index("function Test-ProtectedSystemPath {")
    end = script.index("\nfunction Sync-SystemSubtree {")
    func_def = script[start:end]

    harness = tmp_path / "test_acl_owner.ps1"
    harness.write_text(
        func_def
        + """
function Get-Acl {
    param([string]$LiteralPath)
    $sid = New-Object System.Security.Principal.SecurityIdentifier($env:TEST_OWNER_SID)
    $obj = [PSCustomObject]@{ Owner = $env:TEST_OWNER_SID; Access = @() }
    $obj | Add-Member -MemberType ScriptMethod -Name GetOwner -Value { param($t) return $sid }.GetNewClosure()
    return $obj
}
if ($env:TEST_WARN_ONLY -eq '1') {
    $res = Test-ProtectedSystemPath -Path 'C:\\fake' -WarnOnly
    Write-Output "WARN_RESULT=$res"
} else {
    $res = Test-ProtectedSystemPath -Path 'C:\\fake'
    Write-Output "OK_RESULT=$res"
}
""",
        encoding="utf-8",
    )

    def _run(owner_sid: str, warn_only: bool = False) -> subprocess.CompletedProcess:
        import os

        env = os.environ.copy()
        env["TEST_OWNER_SID"] = owner_sid
        env["TEST_WARN_ONLY"] = "1" if warn_only else "0"
        return subprocess.run(
            [pwsh, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(harness)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            timeout=20,
        )

    bad = _run("S-1-5-32-545")
    assert bad.returncode != 0
    assert "non-admin principal" in (bad.stderr + bad.stdout)

    warn = _run("S-1-5-32-545", warn_only=True)
    assert warn.returncode == 0
    assert "WARN_RESULT=False" in warn.stdout

    ok = _run("S-1-5-18")
    assert ok.returncode == 0, ok.stderr + ok.stdout
    assert "OK_RESULT=True" in ok.stdout
