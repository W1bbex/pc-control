from __future__ import annotations

import ctypes
import subprocess
import threading
import time
from ctypes import wintypes
from dataclasses import dataclass, field
from typing import Any

import psutil

from system.constants import LOG


def _configure_kernel32() -> Any:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.ReleaseMutex.argtypes = [wintypes.HANDLE]
    kernel32.ReleaseMutex.restype = wintypes.BOOL
    return kernel32


def acquire_single_instance() -> Any:
    kernel32 = _configure_kernel32()

    mutex = kernel32.CreateMutexW(
        None,
        True,
        "Global\\W1bbexPCControlSystemAgent",
    )
    err = ctypes.get_last_error()
    if err == 183:
        if mutex:
            kernel32.CloseHandle(mutex)
        raise SystemExit("PC Control System Agent is already running")
    if not mutex and err == 5:
        mutex = kernel32.CreateMutexW(
            None,
            True,
            "Local\\W1bbexPCControlSystemAgent",
        )
        if ctypes.get_last_error() == 183:
            if mutex:
                kernel32.CloseHandle(mutex)
            raise SystemExit("PC Control System Agent is already running")
    return mutex


def release_single_instance(mutex: Any) -> None:
    if not mutex:
        return
    try:
        kernel32 = _configure_kernel32()
        try:
            kernel32.ReleaseMutex(mutex)
        except OSError as exc:
            LOG.debug("ReleaseMutex failed: %s", exc)
        try:
            kernel32.CloseHandle(mutex)
        except OSError as exc:
            LOG.debug("CloseHandle failed for mutex: %s", exc)
    except OSError as exc:
        LOG.debug("Single-instance mutex cleanup failed: %s", exc)


@dataclass(slots=True)
class _ConsoleSessionCache:
    payload: dict[str, Any] | None = None
    updated_at: float = 0.0
    lock: threading.Lock = field(default_factory=threading.Lock)


@dataclass(slots=True)
class _BootInfoCache:
    info: dict[str, Any] | None = None
    updated_at: float = 0.0
    refresh_in_flight: bool = False
    lock: threading.Lock = field(default_factory=threading.Lock)


_CONSOLE_CACHE = _ConsoleSessionCache()
_BOOT_CACHE = _BootInfoCache()


def _query_fast_startup_enabled() -> bool | None:
    try:
        import winreg
        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"SYSTEM\CurrentControlSet\Control\Session Manager\Power"
        ) as key:
            return bool(winreg.QueryValueEx(key, "HiberbootEnabled")[0])
    except (ImportError, OSError):
        return None


def _refresh_boot_info_bg() -> None:
    try:
        get_boot_info(allow_subprocess=True)
    finally:
        with _BOOT_CACHE.lock:
            _BOOT_CACHE.refresh_in_flight = False


def _parse_boot_event_xml(xml_text: str) -> tuple[str, int | None, str]:
    import xml.etree.ElementTree as ET

    root = ET.fromstring(xml_text)
    data = {
        el.attrib["Name"]: el.text
        for el in root.iter("{http://schemas.microsoft.com/win/2004/08/events/event}Data")
        if el.attrib.get("Name")
    }
    raw_boot = data.get("BootType")
    if not raw_boot:
        return "unknown", None, "Неизвестный тип запуска"
    try:
        boot_code = int(str(raw_boot).strip(), 0)
    except (ValueError, TypeError):
        return "unknown", None, "Неизвестный тип запуска"
    mapping = {
        0: ("cold_boot", "Холодный запуск"),
        1: ("hybrid_boot", "Windows восстановлена через быстрый запуск"),
        2: ("resume", "Выход из гибернации"),
    }
    boot_type, boot_label = mapping.get(boot_code, ("unknown", "Неизвестный тип запуска"))
    return boot_type, boot_code, boot_label


def get_boot_info(allow_subprocess: bool = True) -> dict[str, Any]:
    """Detect boot type (cold_boot, hybrid_boot, resume) from Windows Event Log and registry (cached)."""
    with _BOOT_CACHE.lock:
        if _BOOT_CACHE.info is not None and (
            _BOOT_CACHE.info.get("boot_type") != "unknown" or (time.monotonic() - _BOOT_CACHE.updated_at) < 60.0
        ):
            return dict(_BOOT_CACHE.info)
        if not allow_subprocess:
            if not _BOOT_CACHE.refresh_in_flight:
                _BOOT_CACHE.refresh_in_flight = True
                threading.Thread(target=_refresh_boot_info_bg, name="boot-info-refresh", daemon=True).start()
            return {
                "boot_type": "unknown",
                "boot_code": None,
                "boot_label": "Неизвестный тип запуска",
                "fast_startup_enabled": _query_fast_startup_enabled(),
            }

    boot_type, boot_code, boot_label = "unknown", None, "Неизвестный тип запуска"
    fast_startup_enabled = _query_fast_startup_enabled()
    try:
        out = subprocess.run(
            [
                "wevtutil", "qe", "System",
                "/q:*[System[Provider[@Name='Microsoft-Windows-Kernel-Boot'] and (EventID=27 or EventID=20)]]",
                "/rd:true", "/c:1", "/f:RenderedXml",
            ],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=3,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if out.returncode == 0 and out.stdout.strip():
            boot_type, boot_code, boot_label = _parse_boot_event_xml(out.stdout)
    except Exception as e:
        LOG.warning("Could not read boot type from event log: %s", e)

    with _BOOT_CACHE.lock:
        _BOOT_CACHE.updated_at = time.monotonic()
        _BOOT_CACHE.info = {
            "boot_type": boot_type,
            "boot_code": boot_code,
            "boot_label": boot_label,
            "fast_startup_enabled": fast_startup_enabled,
        }
        return dict(_BOOT_CACHE.info)


class WTSINFOEX_LEVEL1_W(ctypes.Structure):
    _fields_ = [
        ("SessionId", wintypes.ULONG),
        ("SessionState", wintypes.ULONG),
        ("SessionFlags", wintypes.LONG),
    ]


class WTSINFOEXW(ctypes.Structure):
    _fields_ = [
        ("Level", wintypes.DWORD),
    ] + ([("_pad", wintypes.DWORD)] if ctypes.sizeof(ctypes.c_void_p) == 8 else []) + [
        ("Data", WTSINFOEX_LEVEL1_W),
    ]


def _configure_session_ctypes(kernel32: Any, wtsapi32: Any, user32: Any) -> None:
    wtsapi32.WTSQuerySessionInformationW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wintypes.DWORD),
    ]
    wtsapi32.WTSQuerySessionInformationW.restype = wintypes.BOOL
    wtsapi32.WTSFreeMemory.argtypes = [ctypes.c_void_p]
    wtsapi32.WTSFreeMemory.restype = None

    kernel32.WTSGetActiveConsoleSessionId.restype = wintypes.DWORD
    kernel32.WTSGetActiveConsoleSessionId.argtypes = []
    kernel32.ProcessIdToSessionId.argtypes = [wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    kernel32.ProcessIdToSessionId.restype = wintypes.BOOL

    user32.OpenInputDesktop.restype = wintypes.HANDLE
    user32.OpenInputDesktop.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    user32.CloseDesktop.argtypes = [wintypes.HANDLE]
    user32.CloseDesktop.restype = wintypes.BOOL
    user32.GetUserObjectInformationW.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    user32.GetUserObjectInformationW.restype = wintypes.BOOL


def _query_wts_username(wtsapi32: Any, session_id: int) -> tuple[bool, str]:
    buf = ctypes.c_void_p()
    returned = wintypes.DWORD()
    ok = bool(wtsapi32.WTSQuerySessionInformationW(None, session_id, 5, ctypes.byref(buf), ctypes.byref(returned)))
    username = ""
    if ok and buf.value:
        try:
            username = ctypes.wstring_at(buf.value) or ""
        finally:
            wtsapi32.WTSFreeMemory(buf)
    return ok, username


def _query_wts_connect_state(wtsapi32: Any, session_id: int) -> int | None:
    buf = ctypes.c_void_p()
    returned = wintypes.DWORD()
    connect_state = None
    ok = bool(wtsapi32.WTSQuerySessionInformationW(None, session_id, 8, ctypes.byref(buf), ctypes.byref(returned)))
    if ok and buf.value:
        try:
            connect_state = ctypes.cast(buf, ctypes.POINTER(ctypes.c_int)).contents.value
        finally:
            wtsapi32.WTSFreeMemory(buf)
    return connect_state


def _query_wts_session_flags(wtsapi32: Any, session_id: int) -> int | None:
    buf = ctypes.c_void_p()
    returned = wintypes.DWORD()
    ok = bool(wtsapi32.WTSQuerySessionInformationW(None, session_id, 25, ctypes.byref(buf), ctypes.byref(returned)))
    if not (ok and buf.value):
        return None
    try:
        if returned.value >= ctypes.sizeof(WTSINFOEXW):
            info = ctypes.cast(buf, ctypes.POINTER(WTSINFOEXW)).contents
            if info.Level == 1:
                return int(info.Data.SessionFlags)
    finally:
        wtsapi32.WTSFreeMemory(buf)
    return None


def _find_logonui_in_session(kernel32: Any, session_id: int) -> bool | None:
    saw_uncertain_logonui = False
    try:
        for p in psutil.process_iter(["name", "pid"]):
            try:
                if (p.info.get("name") or "").lower() != "logonui.exe":
                    continue
                psess = ctypes.c_uint32()
                if kernel32.ProcessIdToSessionId(p.info["pid"], ctypes.byref(psess)):
                    if psess.value == session_id:
                        return True
                else:
                    saw_uncertain_logonui = True
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                saw_uncertain_logonui = True
                continue
    except (OSError, AttributeError, RuntimeError, ctypes.ArgumentError, psutil.Error):
        return None
    return None if saw_uncertain_logonui else False


def _classify_console_session(kernel32: Any, session_id: int, connect_state: int | None, session_flags: int | None, input_desktop_accessible: bool, err_desk: int) -> tuple[str, str]:
    if connect_state is not None and connect_state != 0:
        return "locked", f"wts_disconnected(connect_state={connect_state})"
    if session_flags == 1:
        return "unlocked", "wts_session_flags_unlocked"
    if session_flags == 0:
        return "locked", "wts_session_flags_locked"
    if input_desktop_accessible:
        return "unlocked", "input_desktop_accessible"
    logonui_state = _find_logonui_in_session(kernel32, session_id)
    if logonui_state is False:
        return "unlocked", "logonui_not_running"
    if logonui_state is None:
        return "unknown", f"logonui_check_failed(err={err_desk})"
    return "locked", f"input_desktop_denied(err={err_desk})"


def active_console_session(ttl: float = 0.5) -> dict[str, Any]:
    """
    Query real state of active console session using Windows API (WTS + LogonUI + Input Desktop).
    Returns honest states: no_console, login_screen, locked, unlocked, unknown.
    Compatible with Session 0 service isolation.
    """
    now = time.monotonic()
    with _CONSOLE_CACHE.lock:
        if _CONSOLE_CACHE.payload is not None and (now - _CONSOLE_CACHE.updated_at) < ttl:
            return dict(_CONSOLE_CACHE.payload)

    def _cache_and_return(payload: dict[str, Any]) -> dict[str, Any]:
        with _CONSOLE_CACHE.lock:
            _CONSOLE_CACHE.payload = dict(payload)
            _CONSOLE_CACHE.updated_at = time.monotonic()
        return dict(payload)

    kernel32 = ctypes.windll.kernel32
    wtsapi32 = ctypes.windll.wtsapi32
    user32 = ctypes.windll.user32
    _configure_session_ctypes(kernel32, wtsapi32, user32)

    session_id = int(kernel32.WTSGetActiveConsoleSessionId())
    if session_id in (0xFFFFFFFF, -1):
        return _cache_and_return({
            "session": "no_console",
            "session_id": None,
            "user_logged_in": False,
            "source": "WTSGetActiveConsoleSessionId=0xFFFFFFFF",
        })

    user_query_ok, username = _query_wts_username(wtsapi32, session_id)
    connect_state = _query_wts_connect_state(wtsapi32, session_id)

    hdesk = user32.OpenInputDesktop(0, False, 0x0100)
    err_desk = kernel32.GetLastError() if hasattr(kernel32, "GetLastError") else 0
    input_desktop_accessible = bool(hdesk)
    if hdesk:
        user32.CloseDesktop(hdesk)

    if not user_query_ok:
        return _cache_and_return({
            "session": "unknown",
            "session_id": session_id,
            "user_logged_in": False,
            "source": "WTSQuerySessionInformation_failed",
        })

    if not username:
        return _cache_and_return({
            "session": "login_screen",
            "session_id": session_id,
            "user_logged_in": False,
            "source": f"no_user(connect_state={connect_state})",
        })

    session_flags = _query_wts_session_flags(wtsapi32, session_id)
    state, source = _classify_console_session(
        kernel32, session_id, connect_state, session_flags, input_desktop_accessible, err_desk,
    )
    return _cache_and_return({
        "session": state,
        "session_id": session_id,
        "user_logged_in": bool(username),
        "source": source,
    })


def find_active_interactive_session_id() -> int | None:
    kernel32 = ctypes.windll.kernel32
    wtsapi32 = ctypes.windll.wtsapi32
    kernel32.WTSGetActiveConsoleSessionId.restype = wintypes.DWORD
    kernel32.WTSGetActiveConsoleSessionId.argtypes = []

    # 1. Primary: WTSGetActiveConsoleSessionId
    sess_id = int(kernel32.WTSGetActiveConsoleSessionId())
    if sess_id not in (0xFFFFFFFF, 0, -1):
        return sess_id

    # 2. Secondary: enumerate sessions for state 0 (WTSActive) or any non-zero user session
    class _WTS_SESSION_INFOW(ctypes.Structure):
        _fields_ = [
            ("SessionId", wintypes.DWORD),
            ("pWinStationName", wintypes.LPWSTR),
            ("State", ctypes.c_int),
        ]

    p_info = ctypes.POINTER(_WTS_SESSION_INFOW)()
    count = wintypes.DWORD()
    wtsapi32.WTSEnumerateSessionsW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.POINTER(_WTS_SESSION_INFOW)),
        ctypes.POINTER(wintypes.DWORD),
    ]
    wtsapi32.WTSEnumerateSessionsW.restype = wintypes.BOOL
    wtsapi32.WTSFreeMemory.argtypes = [ctypes.c_void_p]
    wtsapi32.WTSFreeMemory.restype = None
    fallback_sid = None
    if wtsapi32.WTSEnumerateSessionsW(None, 0, 1, ctypes.byref(p_info), ctypes.byref(count)):
        try:
            for i in range(count.value):
                entry = p_info[i]
                sid_val = int(entry.SessionId)
                if sid_val != 0:
                    if entry.State == 0:  # 0 = WTSActive
                        return sid_val
                    if fallback_sid is None:
                        fallback_sid = sid_val
        finally:
            wtsapi32.WTSFreeMemory(p_info)

    # 3. Tertiary: query cached active_console_session
    try:
        info = active_console_session(ttl=0)
        sid = info.get("session_id")
        if sid and sid not in (0xFFFFFFFF, 0, -1):
            return int(sid)
    except Exception as exc:
        LOG.debug("Fallback active_console_session lookup failed: %s", exc)

    if fallback_sid is not None:
        return fallback_sid

    return None if (sess_id in (0xFFFFFFFF, 0, -1)) else sess_id
