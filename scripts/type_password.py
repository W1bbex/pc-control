import ctypes
import json
import os
import sys
import time
from ctypes import wintypes
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
BASE_DIR = SCRIPT_DIR.parent if SCRIPT_DIR.name == "scripts" else SCRIPT_DIR
LOG_DIR = BASE_DIR / "logs"
LOG_PATH = LOG_DIR / "type_password.log"
CONFIG_PATH = BASE_DIR / "config.json"
ENV_PATH = BASE_DIR / ".env"

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
user32 = ctypes.windll.user32

user32.GetThreadDesktop.argtypes = [wintypes.DWORD]
user32.GetThreadDesktop.restype = wintypes.HANDLE

user32.OpenInputDesktop.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
user32.OpenInputDesktop.restype = wintypes.HANDLE

user32.SetThreadDesktop.argtypes = [wintypes.HANDLE]
user32.SetThreadDesktop.restype = wintypes.BOOL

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

user32.GetKeyState.argtypes = [ctypes.c_int]
user32.GetKeyState.restype = ctypes.c_short

kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
kernel32.CreateMutexW.restype = wintypes.HANDLE

kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.CloseHandle.restype = wintypes.BOOL

user32.LoadKeyboardLayoutW.argtypes = [wintypes.LPCWSTR, wintypes.UINT]
user32.LoadKeyboardLayoutW.restype = wintypes.HKL

user32.ActivateKeyboardLayout.argtypes = [wintypes.HKL, wintypes.UINT]
user32.ActivateKeyboardLayout.restype = wintypes.HKL

user32.GetForegroundWindow.argtypes = []
user32.GetForegroundWindow.restype = wintypes.HWND

user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.GetWindowThreadProcessId.restype = wintypes.DWORD

user32.GetKeyboardLayout.argtypes = [wintypes.DWORD]
user32.GetKeyboardLayout.restype = wintypes.HKL

user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.PostMessageW.restype = wintypes.BOOL

user32.VkKeyScanExW.argtypes = [wintypes.WCHAR, wintypes.HKL]
user32.VkKeyScanExW.restype = ctypes.c_short

user32.VkKeyScanW.argtypes = [wintypes.WCHAR]
user32.VkKeyScanW.restype = ctypes.c_short

user32.MapVirtualKeyW.argtypes = [wintypes.UINT, wintypes.UINT]
user32.MapVirtualKeyW.restype = wintypes.UINT

user32.keybd_event.argtypes = [ctypes.c_ubyte, ctypes.c_ubyte, wintypes.DWORD, ctypes.c_void_p]
user32.keybd_event.restype = None

user32.mouse_event.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, ctypes.c_size_t]
user32.mouse_event.restype = None

kernel32.GetLastError.argtypes = []
kernel32.GetLastError.restype = wintypes.DWORD

kernel32.GetCurrentProcessId.argtypes = []
kernel32.GetCurrentProcessId.restype = wintypes.DWORD

kernel32.GetCurrentThreadId.argtypes = []
kernel32.GetCurrentThreadId.restype = wintypes.DWORD

kernel32.ProcessIdToSessionId.argtypes = [wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
kernel32.ProcessIdToSessionId.restype = wintypes.BOOL

kernel32.ReleaseMutex.argtypes = [wintypes.HANDLE]
kernel32.ReleaseMutex.restype = wintypes.BOOL


def _switch_layout_us_english():
    """Load English (US) layout and request the foreground window (e.g. LogonUI) to adopt it."""
    hkl = user32.LoadKeyboardLayoutW("00000409", 1)
    if hkl:
        user32.ActivateKeyboardLayout(hkl, 0)
        fg_hwnd = user32.GetForegroundWindow()
        if fg_hwnd:
            user32.PostMessageW(fg_hwnd, 0x0050, 0, hkl)  # WM_INPUTLANGCHANGEREQUEST
            time.sleep(0.05)
            try:
                thread_id = user32.GetWindowThreadProcessId(fg_hwnd, None)
                if thread_id:
                    curr_hkl = user32.GetKeyboardLayout(thread_id)
                    hkl_val = 0
                    if curr_hkl:
                        if isinstance(curr_hkl, int):
                            hkl_val = curr_hkl
                        elif hasattr(curr_hkl, "value"):
                            hkl_val = int(curr_hkl.value or 0)
                        else:
                            try:
                                hkl_val = int(ctypes.cast(curr_hkl, ctypes.c_void_p).value or 0)
                            except Exception:
                                hkl_val = 0
                    if (hkl_val & 0xFFFF) != 0x0409:
                        VK_MENU = 0x12
                        VK_SHIFT = 0x10
                        user32.keybd_event(VK_MENU, user32.MapVirtualKeyW(VK_MENU, 0), 0, None)
                        user32.keybd_event(VK_SHIFT, user32.MapVirtualKeyW(VK_SHIFT, 0), 0, None)
                        time.sleep(0.03)
                        user32.keybd_event(VK_SHIFT, user32.MapVirtualKeyW(VK_SHIFT, 0), 2, None)
                        user32.keybd_event(VK_MENU, user32.MapVirtualKeyW(VK_MENU, 0), 2, None)
                        time.sleep(0.05)
            except Exception as e:
                log(f"Failed querying/switching keyboard layout: {e}")
    return hkl


def _send_vk_with_modifiers(vk: int, mod_mask: int, hold_delay: float = 0.06):
    """Send a virtual key wrapped with Shift (1), Ctrl (2), and/or Alt (4) modifiers."""
    active_mods = []
    for bit, mod_vk in ((1, 0x10), (2, 0x11), (4, 0x12)):
        if mod_mask & bit:
            mod_scan = user32.MapVirtualKeyW(mod_vk, 0)
            active_mods.append((mod_vk, mod_scan))
            user32.keybd_event(mod_vk, mod_scan, 0, 0)
            time.sleep(0.02)

    vk_scan = user32.MapVirtualKeyW(vk, 0)
    user32.keybd_event(vk, vk_scan, 0, 0)
    time.sleep(hold_delay)
    user32.keybd_event(vk, vk_scan, 2, 0)
    time.sleep(hold_delay)

    for mod_vk, mod_scan in reversed(active_mods):
        user32.keybd_event(mod_vk, mod_scan, 2, 0)
        time.sleep(0.02)


def type_character(ch: str, hkl=None):
    """Map and type a single password character using the target keyboard layout."""
    if '0' <= ch <= '9':
        _send_vk_with_modifiers(0x30 + int(ch), 0)
        return

    scan = user32.VkKeyScanExW(ch, hkl) if hkl else user32.VkKeyScanW(ch)
    if scan == -1 or (scan & 0xFFFF) == 0xFFFF:
        raise ValueError("Unsupported character in password for active Winlogon keyboard layout")

    vk = scan & 0xFF
    mod_mask = (scan >> 8) & 0xFF
    _send_vk_with_modifiers(vk, mod_mask)

# Kept self-contained instead of importing core.runtime_config so Secure Desktop
# execution via PsExec64 does not depend on repository package imports/sys.path.
def _load_env_file(path: Path):
    if not path.exists():
        return
    try:
        from dotenv import load_dotenv
        load_dotenv(path, interpolate=False)
    except (ImportError, OSError):
        # python-dotenv may be absent in minimal Secure Desktop Python; fallback parser follows.
        pass
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
                v = v[1:-1]
            if k and k not in os.environ:
                os.environ[k] = v
    except OSError:
        # Non-fatal when .env is unreadable; caller validates required env vars explicitly.
        pass

_load_env_file(ENV_PATH)

def log(msg):
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(f"{time.ctime()} - {msg}\n")
    except OSError:
        # Logging must never abort Winlogon password typing.
        pass

def _send_vk(vk, delay=0.08):
    scan = user32.MapVirtualKeyW(vk, 0)
    user32.keybd_event(vk, scan, 0, 0)
    time.sleep(delay)
    user32.keybd_event(vk, scan, 2, 0)
    time.sleep(delay)


def _get_desktop_name(hdesk):
    if not hdesk:
        return "unknown"
    name_buf = ctypes.create_unicode_buffer(256)
    needed = wintypes.DWORD()
    if user32.GetUserObjectInformationW(hdesk, 2, name_buf, ctypes.sizeof(name_buf), ctypes.byref(needed)):
        return name_buf.value
    return "unknown"


def _open_input_desktop():
    return user32.OpenInputDesktop(0, False, 0x01FF) or user32.OpenInputDesktop(0, False, 0x0100)


def _get_input_desktop_name():
    hdesk = user32.OpenInputDesktop(0, False, 0x0100) or user32.OpenInputDesktop(0, False, 0x01FF)
    if not hdesk:
        return "unknown"
    try:
        return _get_desktop_name(hdesk)
    finally:
        user32.CloseDesktop(hdesk)


def _wake_display_and_dismiss_curtain():
    user32.mouse_event(0x0001, 2, 2, 0, 0)
    time.sleep(0.03)
    user32.mouse_event(0x0001, -2, -2, 0, 0)
    time.sleep(0.05)
    _send_vk(0x20, 0.08)
    time.sleep(0.05)
    user32.mouse_event(0x0002, 0, 0, 0, 0)
    time.sleep(0.03)
    user32.mouse_event(0x0004, 0, 0, 0, 0)


def _wait_for_winlogon_desktop(initial_name: str) -> str:
    if initial_name == "Winlogon":
        log("Winlogon credential window is already active. Skipping wake-up key.")
        time.sleep(0.2)
        return "Winlogon"

    log("Waking screen and dismissing lock curtain via mouse move + click + SPACE...")
    _wake_display_and_dismiss_curtain()
    deadline = time.time() + 5.0
    last_wake = time.time()
    new_desk = initial_name
    while time.time() < deadline:
        time.sleep(0.15)
        if _get_input_desktop_name() == "Winlogon":
            new_desk = "Winlogon"
            break
        if time.time() - last_wake >= 1.0:
            last_wake = time.time()
            _wake_display_and_dismiss_curtain()
    log(f"Desktop after wait: {new_desk}")
    return new_desk


def _switch_to_winlogon_handle(prev_hdesk):
    hdesk_win = _open_input_desktop()
    if not hdesk_win:
        log("Failed to open Winlogon input desktop before typing password. Aborting!")
        sys.exit(2)
    win_desk_name = _get_desktop_name(hdesk_win)
    if win_desk_name != "Winlogon":
        log(f"Re-opened input desktop is {win_desk_name} (not Winlogon). Aborting!")
        user32.CloseDesktop(hdesk_win)
        sys.exit(2)
    attached_win = bool(user32.SetThreadDesktop(hdesk_win))
    log(f"Attached to Winlogon desktop: {attached_win}")
    if not attached_win:
        log("SetThreadDesktop(Winlogon) failed before typing password. Aborting!")
        user32.CloseDesktop(hdesk_win)
        sys.exit(2)
    if prev_hdesk and prev_hdesk != hdesk_win:
        try:
            user32.CloseDesktop(prev_hdesk)
        except Exception as exc:
            log(f"Closing previous desktop skipped: {exc}")
    return hdesk_win


def _read_unlock_password() -> str:
    password = os.getenv("WINDOWS_PASSWORD")
    if not password and CONFIG_PATH.exists():
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                password = json.load(f).get("unlock", {}).get("password")
        except Exception as e:
            log(f"Failed to read config.json: {e}")
    if not password:
        raise RuntimeError("Unlock password is not configured")
    return str(password)


def _clear_and_type_password(password: str) -> None:
    log("Clearing input field via Ctrl+A and Backspace...")
    ctrl_scan = user32.MapVirtualKeyW(0x11, 0)
    user32.keybd_event(0x11, ctrl_scan, 0, 0)
    time.sleep(0.02)
    _send_vk(0x41, 0.04)
    user32.keybd_event(0x11, ctrl_scan, 2, 0)
    time.sleep(0.04)
    for _ in range(15):
        _send_vk(0x08, 0.02)

    hkl = None
    try:
        hkl = _switch_layout_us_english()
    except Exception as exc:
        log(f"Layout switch skipped: {exc}")

    if user32.GetKeyState(0x14) & 1:
        log("CapsLock is active! Disabling CapsLock to prevent password case inversion...")
        _send_vk(0x14, 0.04)
        time.sleep(0.05)

    time.sleep(0.1)
    log("Typing password...")
    for ch in password:
        try:
            type_character(ch, hkl=hkl)
        except ValueError as err:
            log(f"{err}. Aborting typing to prevent lockout!")
            sys.exit(1)

    time.sleep(0.2)
    log("Pressing ENTER")
    _send_vk(0x0D, 0.06)
    log("Finished typing successfully")


def run_unlock():
    hdesk_in = None
    hdesk_orig = None
    mutex = None
    try:
        try:
            hdesk_orig = user32.GetThreadDesktop(kernel32.GetCurrentThreadId())
        except Exception:
            hdesk_orig = None

        pid = kernel32.GetCurrentProcessId()
        session_id = ctypes.c_uint32()
        kernel32.ProcessIdToSessionId(pid, ctypes.byref(session_id))

        mutex = kernel32.CreateMutexW(None, True, "Global\\W1bbexPCControlTypePasswordMutex")
        mutex_err = ctypes.get_last_error()
        if not mutex or mutex_err == 183:
            log(f"Mutex unavailable or another type_password process is active (handle={bool(mutex)}, err={mutex_err}). PID {pid} exiting.")
            if mutex:
                kernel32.CloseHandle(mutex)
                mutex = None
            return

        hdesk_in = _open_input_desktop()
        attached = bool(user32.SetThreadDesktop(hdesk_in)) if hdesk_in else False
        desk_name = _get_input_desktop_name()
        log(f"Started typing password. PID: {pid}, Session ID: {session_id.value}, Input Desktop: {desk_name}, Attached: {attached}")

        password = _read_unlock_password()
        if _wait_for_winlogon_desktop(desk_name) != "Winlogon":
            log("Active desktop is not Winlogon. Failed to reach LogonUI window. Aborting to prevent typing into active user window!")
            sys.exit(2)

        hdesk_in = _switch_to_winlogon_handle(hdesk_in)
        _clear_and_type_password(password)
    except SystemExit:
        raise
    except Exception as e:
        log(f"Error in type_password: {e}")
        sys.exit(1)
    finally:
        try:
            if hdesk_orig:
                user32.SetThreadDesktop(hdesk_orig)
            if hdesk_in:
                user32.CloseDesktop(hdesk_in)
        except Exception as e:
            log(f"Error closing desktop handle: {e}")
        try:
            if mutex:
                kernel32.ReleaseMutex(mutex)
                kernel32.CloseHandle(mutex)
        except Exception as e:
            log(f"Error releasing mutex: {e}")

if __name__ == "__main__":
    run_unlock()
