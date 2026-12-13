#!/usr/bin/env python3
"""Win32 ctypes definitions, hook constants, and cursor/window cleanup for StealthOverlay."""

from __future__ import annotations

import ctypes
import logging
from ctypes import wintypes
from typing import Any, Optional

LOG = logging.getLogger("stealth_guard.win32")

WH_KEYBOARD_LL = 13
WH_MOUSE_LL = 14

SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79

WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_SYSKEYDOWN = 0x0104
WM_SYSKEYUP = 0x0105


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("vkCode", wintypes.DWORD),
        ("scanCode", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_void_p),
    ]


def configure_user32_argtypes(user32_api: Any, hookproc: Any) -> None:
    if user32_api is None:
        return
    try:
        user32_api.SetWindowsHookExW.argtypes = [ctypes.c_int, hookproc, wintypes.HINSTANCE, wintypes.DWORD]
        user32_api.SetWindowsHookExW.restype = wintypes.HHOOK
        user32_api.UnhookWindowsHookEx.argtypes = [wintypes.HHOOK]
        user32_api.UnhookWindowsHookEx.restype = wintypes.BOOL
        user32_api.CallNextHookEx.argtypes = [wintypes.HHOOK, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
        user32_api.CallNextHookEx.restype = ctypes.c_ssize_t
        user32_api.GetAsyncKeyState.argtypes = [ctypes.c_int]
        user32_api.GetAsyncKeyState.restype = ctypes.c_short
        user32_api.GetSystemMetrics.argtypes = [ctypes.c_int]
        user32_api.GetSystemMetrics.restype = ctypes.c_int
        user32_api.mouse_event.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, ctypes.c_size_t]
        user32_api.mouse_event.restype = None
        user32_api.GetForegroundWindow.argtypes = []
        user32_api.GetForegroundWindow.restype = wintypes.HWND
        user32_api.IsWindow.argtypes = [wintypes.HWND]
        user32_api.IsWindow.restype = wintypes.BOOL
        user32_api.SetForegroundWindow.argtypes = [wintypes.HWND]
        user32_api.SetForegroundWindow.restype = wintypes.BOOL
        user32_api.GetShellWindow.argtypes = []
        user32_api.GetShellWindow.restype = wintypes.HWND
        user32_api.LoadCursorW.argtypes = [wintypes.HINSTANCE, ctypes.c_void_p]
        user32_api.LoadCursorW.restype = wintypes.HANDLE
        user32_api.SetCursor.argtypes = [wintypes.HANDLE]
        user32_api.SetCursor.restype = wintypes.HANDLE
        user32_api.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
        user32_api.SetCursorPos.restype = wintypes.BOOL
        user32_api.ShowCursor.argtypes = [wintypes.BOOL]
        user32_api.ShowCursor.restype = ctypes.c_int
        user32_api.ClipCursor.argtypes = [ctypes.POINTER(wintypes.RECT)]
        user32_api.ClipCursor.restype = wintypes.BOOL
        user32_api.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT]
        user32_api.SetWindowPos.restype = wintypes.BOOL
        user32_api.SendMessageTimeoutW.argtypes = [
            wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM,
            wintypes.UINT, wintypes.UINT, ctypes.c_void_p,
        ]
        user32_api.SendMessageTimeoutW.restype = wintypes.LPARAM
    except Exception as exc:
        LOG.debug("Skipping user32 argtypes setup: %s", exc)


def lock_cursor_and_topmost(user32_api: Any, root_window: Any, *, set_pos: bool = False) -> None:
    """Confine cursor to 1x1 pixel at (0, 0) and enforce TopMost z-order."""
    try:
        rect = wintypes.RECT(0, 0, 1, 1)
        user32_api.ClipCursor(ctypes.byref(rect))
        if set_pos:
            user32_api.SetCursorPos(0, 0)
    except Exception as err:
        LOG.debug("ClipCursor error: %s", err)

    if root_window:
        try:
            hwnd = root_window.winfo_id()
            if hwnd:
                user32_api.SetWindowPos(wintypes.HWND(hwnd), wintypes.HWND(-1), 0, 0, 0, 0, 0x0002 | 0x0001 | 0x0010)
        except Exception as err:
            LOG.debug("SetWindowPos error: %s", err)


def restore_desktop_input_state(user32_api: Any, prev_hwnd: Optional[Any]) -> None:
    """Release cursor clip, reactivate previous window, center cursor, and show cursor."""
    try:
        if not user32_api.ClipCursor(None):
            win_err_fn = getattr(ctypes, "WinError", OSError)
            raise win_err_fn()
    except Exception:
        LOG.exception("Failed to release cursor clipping")

    try:
        if prev_hwnd and user32_api.IsWindow(prev_hwnd):
            user32_api.SetForegroundWindow(prev_hwnd)
        else:
            shell_hwnd = user32_api.GetShellWindow()
            if shell_hwnd and user32_api.IsWindow(shell_hwnd):
                user32_api.SetForegroundWindow(shell_hwnd)
    except Exception as err:
        LOG.debug("Failed restoring foreground window: %s", err)

    try:
        sw = user32_api.GetSystemMetrics(0)
        sh = user32_api.GetSystemMetrics(1)
        cx = sw // 2 if sw > 0 else 500
        cy = sh // 2 if sh > 0 else 500
        user32_api.SetCursorPos(cx, cy)
        user32_api.mouse_event(0x0001, 1, 1, 0, 0)
        user32_api.mouse_event(0x0001, -1, -1, 0, 0)
    except Exception as err:
        LOG.debug("Failed centering/nudging cursor: %s", err)

    try:
        arrow = user32_api.LoadCursorW(None, 32512)
        if arrow:
            user32_api.SetCursor(arrow)
        user32_api.ShowCursor(True)
    except Exception:
        LOG.exception("Failed to restore cursor visibility")
