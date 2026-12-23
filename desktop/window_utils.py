"""Win32 window lookup and workspace minimization helpers for desktop.launcher."""

from __future__ import annotations

import ctypes
import logging
import threading
import time
from collections.abc import Callable
from ctypes import wintypes
from typing import Any

LOG = logging.getLogger("pc-control-agent")


def simulate_key_esc(user32: Any, count: int = 1, delay: float = 0.3) -> dict[str, Any]:
    """Simulate pressing Escape via hardware scan code, falling back to pyautogui."""
    user32.keybd_event.argtypes = [ctypes.c_ubyte, ctypes.c_ubyte, wintypes.DWORD, ctypes.c_size_t]
    user32.keybd_event.restype = None

    vk_escape = 0x1B
    scan_escape = 0x01
    keyeventf_keyup = 0x0002

    success_count = 0
    for i in range(count):
        sent = False
        try:
            user32.keybd_event(vk_escape, scan_escape, 0, 0)
            time.sleep(0.05)
            user32.keybd_event(vk_escape, scan_escape, keyeventf_keyup, 0)
            sent = True
        except Exception as e:
            LOG.warning("keybd_event failed: %s, falling back to pyautogui", e)
            try:
                import pyautogui

                pyautogui.press("esc")
                sent = True
            except Exception as pe:
                LOG.error("pyautogui fallback failed: %s", pe)
        if sent:
            success_count += 1
        if i < count - 1:
            time.sleep(delay)

    overall_success = success_count == count
    LOG.info("Simulated ESC key press (success=%s, count=%d/%d)", overall_success, success_count, count)
    return {"action": "press_esc", "count": count, "success": overall_success, "sent": success_count}


def _configure_window_user32(user32: Any) -> Any:
    windll = getattr(ctypes, "windll", None)
    kernel32 = getattr(windll, "kernel32", None) if windll is not None else None
    if kernel32 and hasattr(kernel32, "GetCurrentThreadId"):
        kernel32.GetCurrentThreadId.argtypes = []
        kernel32.GetCurrentThreadId.restype = wintypes.DWORD
    user32.GetThreadDesktop.argtypes = [wintypes.DWORD]
    user32.GetThreadDesktop.restype = wintypes.HANDLE
    user32.OpenDesktopW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    user32.OpenDesktopW.restype = wintypes.HANDLE
    user32.SetThreadDesktop.argtypes = [wintypes.HANDLE]
    user32.SetThreadDesktop.restype = wintypes.BOOL
    user32.CloseDesktop.argtypes = [wintypes.HANDLE]
    user32.CloseDesktop.restype = wintypes.BOOL
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.IsIconic.restype = wintypes.BOOL
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    return kernel32


def _matching_process_pids(psutil_mod: Any, target_names: list[str]) -> set[Any]:
    target_set = {t.lower() for t in target_names}
    return {
        p.info["pid"]
        for p in psutil_mod.process_iter(["pid", "name"])
        if (p.info["name"] or "").lower() in target_set
    }


def _restore_thread_desktop(user32: Any, orig_desk: Any, hdesk: Any) -> None:
    if not (hdesk and user32):
        return
    try:
        if orig_desk:
            user32.SetThreadDesktop(orig_desk)
    except Exception as exc:
        LOG.debug("SetThreadDesktop restore failed: %s", exc)
    try:
        user32.CloseDesktop(hdesk)
    except Exception as exc:
        LOG.debug("CloseDesktop failed: %s", exc)


_ENUM_LOCK = threading.Lock()
_ENUM_WINFUNC_CACHE: list[Any] = []


def _get_enum_winfunc_type() -> Any:
    if not _ENUM_WINFUNC_CACHE:
        winfunc_type = getattr(ctypes, "WINFUNCTYPE", None)
        if winfunc_type is None:
            return None
        _ENUM_WINFUNC_CACHE.append(winfunc_type(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM))
    return _ENUM_WINFUNC_CACHE[0]


def _enumerate_matching_window(
    user32: Any,
    matching_pids: set[Any],
    *,
    exclude_minimized: bool,
) -> Any:
    window = None

    def enum_cb(hwnd: int, _lparam: int) -> bool:
        nonlocal window
        if not user32.IsWindowVisible(hwnd):
            return True
        if exclude_minimized and user32.IsIconic(hwnd):
            return True
        if user32.GetWindowTextLengthW(hwnd) <= 0:
            return True
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value in matching_pids:
            window = hwnd
            return False
        return True

    enum_proc = _get_enum_winfunc_type()
    if enum_proc is None:
        return None
    cb_instance = enum_proc(enum_cb)
    with _ENUM_LOCK:
        user32.EnumWindows.argtypes = [enum_proc, wintypes.LPARAM]
        user32.EnumWindows.restype = wintypes.BOOL
        user32.EnumWindows(cb_instance, 0)
    return window


def find_visible_window(
    user32: Any,
    psutil_mod: Any,
    target_names: list[str],
    *,
    exclude_minimized: bool = False,
) -> Any:
    """Return a visible top-level HWND owned by one of the target processes."""
    hdesk = None
    orig_desk = None
    try:
        kernel32 = _configure_window_user32(user32)
        if kernel32 and hasattr(user32, "GetThreadDesktop"):
            try:
                orig_desk = user32.GetThreadDesktop(kernel32.GetCurrentThreadId())
            except Exception:
                orig_desk = None
        hdesk = user32.OpenDesktopW("Default", 0, False, 0x0141)
        if hdesk:
            user32.SetThreadDesktop(hdesk)

        matching_pids = _matching_process_pids(psutil_mod, target_names)
        if not matching_pids:
            return None
        return _enumerate_matching_window(user32, matching_pids, exclude_minimized=exclude_minimized)
    except Exception as err:
        if exclude_minimized:
            raise
        LOG.warning("Failed checking visible window: %s", err)
        return None
    finally:
        _restore_thread_desktop(user32, orig_desk, hdesk)


def minimize_workspace_windows_impl(
    user32: Any,
    minimize_all_fn: Callable[[], Any],
    find_window_fn: Callable[..., Any],
    cancel_event: Any,
) -> bool:
    """Minimize workspace and ensure Codex windows do not stay visible."""
    if cancel_event.wait(2.0):
        return False
    minimize_all_fn()
    if cancel_event.wait(2.0):
        return False

    user32.ShowWindowAsync.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindowAsync.restype = wintypes.BOOL

    for _ in range(4):
        hwnd = find_window_fn(["chatgpt.exe"], exclude_minimized=True)
        if not hwnd:
            return True
        user32.ShowWindowAsync(hwnd, 6)
        if cancel_event.wait(0.5):
            return False

    minimized = not find_window_fn(["chatgpt.exe"], exclude_minimized=True)
    if not minimized:
        LOG.warning("A Codex window remained open after workspace minimization")
    return minimized
