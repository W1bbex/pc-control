"""Domain tests for StealthOverlay keyboard/mouse hooks, Win32 ctypes signatures, and recovery."""

import ctypes
import json
import os
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from core.stealth_guard import StealthManager, StealthOverlay, parse_hotkey
from desktop.stealth import StealthMixin

pytestmark = pytest.mark.windows

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))


def test_vk_normalization_and_russian():
    from core.stealth_guard import normalize_vk, vk_matches

    assert normalize_vk(0x61) == 0x31  # Numpad 1 -> '1'
    assert normalize_vk(0x60) == 0x30  # Numpad 0 -> '0'
    assert normalize_vk(0x69) == 0x39  # Numpad 9 -> '9'
    assert vk_matches(0x61, 0x31) is True
    assert vk_matches(ord("W"), ord("W")) is True

    # Russian layout parsing
    mods, vks = parse_hotkey("Win+Ц+1")
    assert mods == {"win"}
    assert vks == {ord("W"), ord("1")}

    # Numpad alias parsing
    mods, vks = parse_hotkey("Win+W+numpad1")
    assert mods == {"win"}
    assert vks == {ord("W"), ord("1")}


def _send_mock_key(overlay, vk, is_up=False):
    import ctypes

    from core.stealth_guard import KBDLLHOOKSTRUCT, WM_KEYDOWN, WM_KEYUP

    flags = 0x80 if is_up else 0
    wparam = WM_KEYUP if is_up else WM_KEYDOWN
    kb = KBDLLHOOKSTRUCT(vkCode=vk, scanCode=0, flags=flags, time=0, dwExtraInfo=None)
    lparam = ctypes.addressof(kb)
    return overlay._keyboard_callback(0, wparam, lparam)


def test_stealth_overlay_simultaneous_hotkey():
    overlay = StealthOverlay("Win+W+1")
    overlay.stop = MagicMock()

    # Simulate Win key held down via GetAsyncKeyState
    def mock_async_keystate(vk):
        if vk in (0x5B, 0x5C):
            return 0x8000
        return 0

    with patch("ctypes.windll.user32.GetAsyncKeyState", side_effect=mock_async_keystate):
        _send_mock_key(overlay, ord("W"), is_up=False)
        assert not overlay.stop.called

        _send_mock_key(overlay, ord("1"), is_up=False)
        assert overlay.stop.called


def test_stealth_overlay_sequential_rolling_hotkey():
    overlay = StealthOverlay("Win+W+1")
    overlay.stop = MagicMock()

    def mock_async_keystate(vk):
        if vk in (0x5B, 0x5C):
            return 0x8000
        return 0

    with patch("ctypes.windll.user32.GetAsyncKeyState", side_effect=mock_async_keystate):
        # Press W, then release W
        _send_mock_key(overlay, ord("W"), is_up=False)
        _send_mock_key(overlay, ord("W"), is_up=True)
        assert not overlay.stop.called

        # Now press 1 while Win is still held
        _send_mock_key(overlay, ord("1"), is_up=False)
        assert overlay.stop.called


def test_stealth_overlay_numpad_hotkey():
    overlay = StealthOverlay("Win+W+1")
    overlay.stop = MagicMock()

    def mock_async_keystate(vk):
        if vk in (0x5B, 0x5C):
            return 0x8000
        return 0

    with patch("ctypes.windll.user32.GetAsyncKeyState", side_effect=mock_async_keystate):
        _send_mock_key(overlay, ord("W"), is_up=False)
        _send_mock_key(overlay, 0x61, is_up=False)  # Numpad 1
        assert overlay.stop.called


def test_stealth_overlay_5x_escape_emergency_exit():
    overlay = StealthOverlay("Win+W+1")
    overlay.stop = MagicMock()

    with patch("ctypes.windll.user32.GetAsyncKeyState", return_value=0):
        for _ in range(4):
            _send_mock_key(overlay, 0x1B, is_up=False)
            assert not overlay.stop.called

        _send_mock_key(overlay, 0x1B, is_up=False)
        assert overlay.stop.called


def test_stealth_overlay_cleanup_restores_window_and_cursor():
    overlay = StealthOverlay("Win+W+1")
    overlay._mouse_hook = 101
    overlay._keyboard_hook = 102
    overlay._root = MagicMock()
    overlay._prev_foreground_hwnd = 54321

    with patch("ctypes.windll.user32.UnhookWindowsHookEx") as mock_unhook, \
         patch("ctypes.windll.user32.ClipCursor") as mock_clip, \
         patch("ctypes.windll.user32.IsWindow", return_value=True), \
         patch("ctypes.windll.user32.SetForegroundWindow") as mock_set_fg, \
         patch("ctypes.windll.user32.GetSystemMetrics", return_value=1920), \
         patch("ctypes.windll.user32.SetCursorPos") as mock_setpos, \
         patch("ctypes.windll.user32.mouse_event") as mock_mouse_event, \
         patch("ctypes.windll.user32.LoadCursorW"), \
         patch("ctypes.windll.user32.SetCursor"), \
         patch("ctypes.windll.user32.ShowCursor") as mock_show_cursor:

        overlay._cleanup()

        assert mock_unhook.call_count == 2
        mock_clip.assert_called_with(None)
        mock_set_fg.assert_called_with(54321)
        mock_setpos.assert_called_with(960, 960)
        assert mock_mouse_event.call_count == 2
        mock_show_cursor.assert_called_with(True)


def test_stealth_overlay_cleanup_logs_failures_and_continues(caplog):
    overlay = StealthOverlay("Win+W+1")
    overlay._mouse_hook = 101
    overlay._keyboard_hook = 102
    window = overlay._root = MagicMock()
    api = MagicMock()
    api.UnhookWindowsHookEx.side_effect = [False, OSError("keyboard hook unavailable")]
    api.ClipCursor.return_value = False

    with patch("core.stealth_guard.user32", api):
        overlay._cleanup()

    assert "Failed to remove mouse hook" in caplog.text
    assert "Failed to remove keyboard hook" in caplog.text
    assert "keyboard hook unavailable" in caplog.text
    assert "Failed to release cursor clipping" in caplog.text
    window.destroy.assert_called_once_with()
    api.ClipCursor.assert_called_once_with(None)
    api.ShowCursor.assert_called_once_with(True)


def test_stealth_guard_main_writes_log_when_detached(tmp_path):
    script = """
import sys
from pathlib import Path
from unittest.mock import patch
from core import stealth_guard

log_dir = Path(sys.argv.pop())
with (
    patch.object(stealth_guard, 'LOG_DIR', log_dir),
    patch.object(stealth_guard, 'StealthOverlay') as overlay,
):
    overlay.return_value.run.side_effect = lambda: stealth_guard.LOG.error('detached cleanup error')
    stealth_guard.main()
"""
    subprocess.run(
        [sys.executable, "-c", script, str(tmp_path)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=True,
        timeout=10,
    )

    assert "detached cleanup error" in (tmp_path / "stealth-guard.log").read_text(encoding="utf-8")


def test_stealth_guard_hookproc_returns_pointer_sized_lresult():
    from core import stealth_guard

    assert stealth_guard.HOOKPROC._restype_ == ctypes.c_ssize_t


def test_stealth_guard_modifier_vk_codes_for_shift_and_ctrl():
    from core.stealth_guard import MODIFIER_VK_MAP

    assert MODIFIER_VK_MAP[0xA0] == "shift"
    assert MODIFIER_VK_MAP[0xA1] == "shift"
    assert MODIFIER_VK_MAP[0xA2] == "ctrl"
    assert MODIFIER_VK_MAP[0xA3] == "ctrl"


def test_parse_hotkey_sequence_extracts_ordered_non_modifier_keys():
    from core.stealth_guard import parse_hotkey_sequence

    assert parse_hotkey_sequence("Win+W+1") == [0x57, 0x31]
    assert parse_hotkey_sequence("Ctrl+Alt+Shift+Escape") == [0x1B]
    assert parse_hotkey_sequence("Win+A+B+C") == [0x41, 0x42, 0x43]


def test_stealth_overlay_extraneous_key_resets_hotkey_sequence():
    overlay = StealthOverlay(hotkey="Win+W+1")
    overlay.stop = MagicMock()

    with patch.object(overlay, "_are_modifiers_matching", return_value=True), \
         patch("core.stealth_guard.user32.GetAsyncKeyState", return_value=0):
        _send_mock_key(overlay, 0x57, is_up=False)
        _send_mock_key(overlay, 0x57, is_up=True)
        assert overlay._seq_idx == 1
        assert not overlay.stop.called

        _send_mock_key(overlay, 0x45, is_up=False)
        _send_mock_key(overlay, 0x45, is_up=True)
        assert overlay._seq_idx == 0
        assert not overlay.stop.called

        _send_mock_key(overlay, 0x31, is_up=False)
        assert not overlay.stop.called


def test_stealth_overlay_sequential_hotkey_triggers_local_exit():
    overlay = StealthOverlay(hotkey="Win+W+1")
    overlay.stop = MagicMock()

    with patch.object(overlay, "_are_modifiers_matching", return_value=True):
        _send_mock_key(overlay, 0x57, is_up=False)
        assert overlay._seq_idx == 1
        _send_mock_key(overlay, 0x31, is_up=False)
        overlay.stop.assert_called_once_with(reason="local_hotkey")


def test_stealth_overlay_five_escapes_trigger_emergency_exit_reason():
    overlay = StealthOverlay(hotkey="Win+W+1")
    overlay.stop = MagicMock()

    for _ in range(5):
        _send_mock_key(overlay, 0x1B, is_up=False)

    overlay.stop.assert_called_once_with(reason="emergency_escape")


def test_stealth_overlay_persists_exit_reason_to_file(tmp_path):
    test_reason_file = tmp_path / "stealth_exit_reason.json"
    with patch("core.stealth_guard.EXIT_REASON_FILE", test_reason_file):
        overlay = StealthOverlay(hotkey="Win+W+1")
        overlay.stop(reason="network_offline")
        assert overlay.exit_reason == "network_offline"
        assert StealthManager().get_last_exit_reason() == "network_offline"


def test_parallel_stealth_exit_writers_use_independent_temporary_files(tmp_path, monkeypatch):
    reason_path = tmp_path / "stealth_exit_reason.json"
    monkeypatch.setattr("core.stealth_guard.EXIT_REASON_FILE", reason_path)
    both_written = threading.Barrier(2)
    replace_lock = threading.Lock()
    replace = os.replace
    written = []

    def replace_after_both_writes(source, destination):
        assert Path(destination) == reason_path
        both_written.wait(timeout=5)
        with replace_lock:
            replace(source, destination)
            written.append((Path(source), json.loads(reason_path.read_text(encoding="utf-8"))["reason"]))

    monkeypatch.setattr(os, "replace", replace_after_both_writes)
    reasons = ["network_offline", "emergency_escape"]
    overlays = [StealthOverlay(hotkey="Win+W+1") for _ in reasons]
    with ThreadPoolExecutor(max_workers=2) as pool:
        tasks = [pool.submit(overlay.stop, reason) for overlay, reason in zip(overlays, reasons, strict=True)]
        for task in tasks:
            task.result(timeout=10)

    assert len({path for path, _ in written}) == 2
    assert {reason for _, reason in written} == set(reasons)
    assert list(tmp_path.iterdir()) == [reason_path]


def test_stealth_overlay_only_repositions_cursor_on_startup():
    overlay = StealthOverlay(hotkey="Win+W+1")
    with patch("core.stealth_guard.user32.SetCursorPos") as mock_set_cursor, \
         patch("core.stealth_guard.user32.ClipCursor"):
        overlay._lock_cursor_and_topmost(set_pos=False)
        assert not mock_set_cursor.called

        overlay._lock_cursor_and_topmost(set_pos=True)
        mock_set_cursor.assert_called_once_with(0, 0)


def test_minimize_all_windows_initializes_and_uninitializes_com():
    from desktop.stealth import StealthMixin

    with patch("pythoncom.CoInitialize") as mock_init, \
         patch("pythoncom.CoUninitialize") as mock_uninit, \
         patch("win32com.client.Dispatch") as mock_dispatch, \
         patch("time.sleep") as mock_sleep:
        mock_shell = MagicMock()
        mock_dispatch.return_value = mock_shell

        StealthMixin.minimize_all_windows()
        assert mock_init.called
        assert mock_uninit.called
        assert mock_shell.MinimizeAll.call_count == 1
        mock_sleep.assert_not_called()


def test_minimize_all_windows_win_m_fallback_runs_once():
    from desktop.stealth import StealthMixin

    mock_pag = MagicMock()
    with patch("pythoncom.CoInitialize", side_effect=RuntimeError("COM unavailable")), \
         patch.dict(sys.modules, {"pyautogui": mock_pag}), \
         patch("time.sleep") as mock_sleep:
        StealthMixin.minimize_all_windows()

    mock_pag.hotkey.assert_called_once_with("win", "m")
    mock_sleep.assert_not_called()


def test_wake_displays_reports_unknown_and_logs_warnings_when_both_methods_fail(caplog):
    import logging

    from desktop.stealth import StealthMixin

    mock_pag = MagicMock()
    mock_pag.moveRel.side_effect = RuntimeError("No GUI input")

    with caplog.at_level(logging.WARNING, logger="pc-control-agent"), \
         patch("ctypes.windll.user32.SendMessageTimeoutW", return_value=0), \
         patch.dict(sys.modules, {"pyautogui": mock_pag}):
        res = StealthMixin.wake_displays()

    assert res == {"displays": "unknown", "error": "wake_failed"}
    msgs = [rec.getMessage() for rec in caplog.records]
    assert any("SendMessageTimeoutW" in m for m in msgs)
    assert any("Mouse jitter" in m for m in msgs)
    assert any("Both display wake-up methods failed" in m for m in msgs)


def test_wake_displays_succeeds_via_mouse_fallback_when_win32_fails(caplog):
    import logging

    from desktop.stealth import StealthMixin

    mock_pag = MagicMock()

    with caplog.at_level(logging.WARNING, logger="pc-control-agent"), \
         patch("ctypes.windll.user32.SendMessageTimeoutW", side_effect=OSError("Win32 unavailable")), \
         patch.dict(sys.modules, {"pyautogui": mock_pag}):
        res = StealthMixin.wake_displays()

    assert res == {"displays": "on"}
    assert mock_pag.moveRel.call_count == 2
    assert any("Win32 unavailable" in rec.getMessage() for rec in caplog.records)


def test_stealth_overlay_worker_thread_stop_does_not_call_tk_from_background(tmp_path):
    import threading

    overlay = StealthOverlay(hotkey="Win+W+1")
    overlay._root = MagicMock()
    overlay._lock_cursor_and_topmost = MagicMock()

    done = threading.Event()

    def _worker_stop():
        overlay.stop(reason="remote_command")
        done.set()

    with patch("core.stealth_guard.EXIT_REASON_FILE", tmp_path / "exit_reason.json"):
        th = threading.Thread(target=_worker_stop)
        th.start()
        th.join(timeout=2.0)

    assert done.is_set()
    overlay._root.after.assert_not_called()
    overlay._root.quit.assert_not_called()

    overlay._periodic_guard()
    overlay._root.quit.assert_called_once()


def test_stealth_guard_declares_setwindowpos_and_clipcursor_signatures():
    import ctypes
    from ctypes import wintypes

    import core.stealth_guard  # noqa: F401

    user32 = ctypes.windll.user32
    assert hasattr(user32.SetWindowPos, "argtypes")
    assert user32.SetWindowPos.argtypes == [
        wintypes.HWND,
        wintypes.HWND,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.UINT,
    ]
    assert user32.SetWindowPos.restype == wintypes.BOOL
    assert hasattr(user32.ClipCursor, "argtypes")
    assert user32.ClipCursor.restype == wintypes.BOOL


def test_stealth_overlay_raises_if_hooks_fail():
    """Verify StealthOverlay aborts and raises RuntimeError when low-level hooks fail."""
    overlay = StealthOverlay.__new__(StealthOverlay)
    overlay._mouse_hook = None
    overlay._keyboard_hook = None
    overlay._cleanup = MagicMock()

    with patch("ctypes.windll.user32.SetWindowsHookExW", return_value=None):
        with pytest.raises(RuntimeError, match="Failed to install low-level"):
            overlay.run()
        overlay._cleanup.assert_called_once()


def test_stealth_send_monitor_command_uses_lparam():
    """Verify StealthMixin._send_monitor_command sends LPARAM correctly typed."""
    with patch("ctypes.windll.user32.SendMessageTimeoutW", return_value=1) as mock_send:
        res = StealthMixin._send_monitor_command(-1, 1000)
        assert res is True
        mock_send.assert_called_once()
        # Verify lparam argument value
        args = mock_send.call_args[0]
        assert args[3].value == -1


def test_stealth_guard_win32_ctypes_signatures_configured():
    """Verify core.stealth_guard declares 64-bit safe ctypes signatures for foreground and cursor APIs."""
    import sys
    if sys.platform != "win32":
        pytest.skip("Win32 ctypes test applies only to Windows platform")

    from ctypes import wintypes

    import core.stealth_guard as sg

    assert sg.user32.GetForegroundWindow.restype == wintypes.HWND
    assert sg.user32.IsWindow.argtypes == [wintypes.HWND]
    assert sg.user32.SetForegroundWindow.restype == wintypes.BOOL
    assert sg.user32.SetCursor.restype == wintypes.HANDLE


def test_stealth_guard_loadcursorw_accepts_idc_arrow_and_restores_cursor():
    import sys
    if sys.platform != "win32":
        pytest.skip("Win32 LoadCursorW test applies only to Windows")

    from core.stealth_guard import StealthOverlay, user32

    overlay = StealthOverlay("Win+W+1")
    overlay._root = None
    with patch.object(user32, "ClipCursor", return_value=1), \
         patch.object(user32, "IsWindow", return_value=0), \
         patch.object(user32, "GetShellWindow", return_value=0), \
         patch.object(user32, "SetCursorPos", return_value=1), \
         patch.object(user32, "mouse_event"), \
         patch.object(user32, "SetCursor") as mock_set_cursor, \
         patch.object(user32, "ShowCursor", return_value=0) as mock_show_cursor:
        overlay._cleanup()

    mock_set_cursor.assert_called_once()
    mock_show_cursor.assert_called_once_with(True)


def test_stealth_guard_kbd_struct_and_send_message_timeout_ctypes():
    import sys
    if sys.platform != "win32":
        pytest.skip("Win32 ctypes signatures test applies only to Windows")
    from ctypes import wintypes

    from core.stealth_guard import KBDLLHOOKSTRUCT, user32

    extra_field = dict(KBDLLHOOKSTRUCT._fields_)["dwExtraInfo"]
    assert extra_field is ctypes.c_void_p
    assert ctypes.sizeof(extra_field) == ctypes.sizeof(ctypes.c_void_p)
    assert user32.SendMessageTimeoutW.argtypes == [
        wintypes.HWND,
        wintypes.UINT,
        wintypes.WPARAM,
        wintypes.LPARAM,
        wintypes.UINT,
        wintypes.UINT,
        ctypes.c_void_p,
    ]
    assert user32.SendMessageTimeoutW.restype == wintypes.LPARAM
    assert user32.GetAsyncKeyState.argtypes == [ctypes.c_int]
    assert user32.GetAsyncKeyState.restype == ctypes.c_short
    assert user32.GetSystemMetrics.argtypes == [ctypes.c_int]
    assert user32.GetSystemMetrics.restype == ctypes.c_int
    assert user32.mouse_event.argtypes == [wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, ctypes.c_size_t]
    assert user32.mouse_event.restype is None


def test_stealth_overlay_keyboard_hook_defers_exit_reason_write_off_hook_thread(tmp_path):
    from core.stealth_guard import StealthOverlay

    reason_file = tmp_path / "exit_reason.json"
    overlay = StealthOverlay(hotkey="Win+W+1")
    overlay._root = MagicMock()
    writer_tids = []

    def fake_write(path, payload):
        writer_tids.append(threading.get_ident())
        path.write_text(json.dumps(payload), encoding="utf-8")

    hook_tid = threading.get_ident()
    with patch("core.stealth_guard.EXIT_REASON_FILE", reason_file), \
         patch("core.stealth_guard.write_json_atomic", side_effect=fake_write), \
         patch("core.stealth_guard.user32") as mock_u32:
        mock_u32.GetAsyncKeyState.return_value = 0
        for _ in range(5):
            _send_mock_key(overlay, 0x1B, is_up=False)
        assert overlay._stopped.is_set()
        overlay._cleanup()

    assert len(writer_tids) == 1
    assert writer_tids[0] != hook_tid
    assert json.loads(reason_file.read_text(encoding="utf-8"))["reason"] == "emergency_escape"
