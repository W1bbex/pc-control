import ctypes
import subprocess
import sys
import threading
import time
from ctypes import wintypes

import psutil

from system.constants import LOG


def _configure_kernel32():
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.ReleaseMutex.argtypes = [wintypes.HANDLE]
    kernel32.ReleaseMutex.restype = wintypes.BOOL
    return kernel32


def acquire_single_instance():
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


def release_single_instance(mutex):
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


_console_session_cache = None
_console_session_cache_time = 0.0
_console_session_cache_lock = threading.Lock()

_cached_boot_info = None
_cached_boot_info_time = 0.0
_boot_info_lock = threading.Lock()
_boot_info_refresh_in_flight = False


def _query_fast_startup_enabled():
    try:
        import winreg
        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"SYSTEM\CurrentControlSet\Control\Session Manager\Power"
        ) as key:
            return bool(winreg.QueryValueEx(key, "HiberbootEnabled")[0])
    except Exception:
        return None


def _refresh_boot_info_bg():
    global _boot_info_refresh_in_flight
    try:
        get_boot_info(allow_subprocess=True)
    finally:
        with _boot_info_lock:
            _boot_info_refresh_in_flight = False


def get_boot_info(allow_subprocess: bool = True):
    """Detect boot type (cold_boot, hybrid_boot, resume) from Windows Event Log and registry (cached)."""
    global _cached_boot_info, _cached_boot_info_time, _boot_info_refresh_in_flight
    with _boot_info_lock:
        if _cached_boot_info is not None:
            if _cached_boot_info.get("boot_type") != "unknown":
                return dict(_cached_boot_info)
            if (time.monotonic() - _cached_boot_info_time) < 60.0:
                return dict(_cached_boot_info)
        if not allow_subprocess:
            if not _boot_info_refresh_in_flight:
                _boot_info_refresh_in_flight = True
                threading.Thread(target=_refresh_boot_info_bg, name="boot-info-refresh", daemon=True).start()
            return {
                "boot_type": "unknown",
                "boot_code": None,
                "boot_label": "Неизвестный тип запуска",
                "fast_startup_enabled": _query_fast_startup_enabled(),
            }

    boot_type = "unknown"
    boot_code = None
    boot_label = "Неизвестный тип запуска"
    fast_startup_enabled = _query_fast_startup_enabled()

    try:
        out = subprocess.run(
            [
                "wevtutil", "qe", "System",
                "/q:*[System[Provider[@Name='Microsoft-Windows-Kernel-Boot'] and (EventID=27 or EventID=20)]]",
                "/rd:true", "/c:1", "/f:RenderedXml"
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=3,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if out.returncode == 0 and out.stdout.strip():
            import xml.etree.ElementTree as ET
            root = ET.fromstring(out.stdout)
            data = {}
            for el in root.iter("{http://schemas.microsoft.com/win/2004/08/events/event}Data"):
                name = el.attrib.get("Name")
                if name:
                    data[name] = el.text

            raw_boot = data.get("BootType")
            if raw_boot:
                try:
                    boot_code = int(str(raw_boot).strip(), 0)
                except (ValueError, TypeError):
                    boot_code = None
                if boot_code == 0:
                    boot_type = "cold_boot"
                    boot_label = "Холодный запуск"
                elif boot_code == 1:
                    boot_type = "hybrid_boot"
                    boot_label = "Windows восстановлена через быстрый запуск"
                elif boot_code == 2:
                    boot_type = "resume"
                    boot_label = "Выход из гибернации"
    except Exception as e:
        LOG.warning("Could not read boot type from event log: %s", e)

    with _boot_info_lock:
        _cached_boot_info_time = time.monotonic()
        _cached_boot_info = {
            "boot_type": boot_type,
            "boot_code": boot_code,
            "boot_label": boot_label,
            "fast_startup_enabled": fast_startup_enabled,
        }
        return dict(_cached_boot_info)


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


def _configure_session_ctypes(kernel32, wtsapi32, user32):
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


def _query_wts_username(wtsapi32, session_id):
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


def _query_wts_connect_state(wtsapi32, session_id):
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


def _query_wts_session_flags(wtsapi32, session_id):
    buf = ctypes.c_void_p()
    returned = wintypes.DWORD()
    ok = bool(wtsapi32.WTSQuerySessionInformationW(None, session_id, 25, ctypes.byref(buf), ctypes.byref(returned)))
    if not (ok and buf.value):
        return None
    try:
        if returned.value >= ctypes.sizeof(WTSINFOEXW):
            info = ctypes.cast(buf, ctypes.POINTER(WTSINFOEXW)).contents
            if info.Level == 1:
                return info.Data.SessionFlags
    finally:
        wtsapi32.WTSFreeMemory(buf)
    return None


def _find_logonui_in_session(kernel32, session_id):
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
    except Exception:
        return None
    return None if saw_uncertain_logonui else False


def _classify_console_session(kernel32, session_id, connect_state, session_flags, input_desktop_accessible, err_desk):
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


def active_console_session(ttl=0.5):
    """
    Query real state of active console session using Windows API (WTS + LogonUI + Input Desktop).
    Returns honest states: no_console, login_screen, locked, unlocked, unknown.
    Compatible with Session 0 service isolation.
    """
    global _console_session_cache, _console_session_cache_time
    now = time.monotonic()
    with _console_session_cache_lock:
        if _console_session_cache is not None and (now - _console_session_cache_time) < ttl:
            return dict(_console_session_cache)

    def _cache_and_return(payload):
        global _console_session_cache, _console_session_cache_time
        with _console_session_cache_lock:
            _console_session_cache = dict(payload)
            _console_session_cache_time = time.monotonic()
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


def find_active_interactive_session_id():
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

    # 3. Tertiary: query cached active_console_session (check if patched in boot_agent or local)
    try:
        boot_mod = sys.modules.get("boot_agent")
        acs = getattr(boot_mod, "active_console_session", active_console_session) if boot_mod else active_console_session
        info = acs(ttl=0)
        sid = info.get("session_id")
        if sid and sid not in (0xFFFFFFFF, 0, -1):
            return int(sid)
    except Exception as exc:
        LOG.debug("Fallback active_console_session lookup failed: %s", exc)

    if fallback_sid is not None:
        return fallback_sid

    return None if (sess_id in (0xFFFFFFFF, 0, -1)) else sess_id
