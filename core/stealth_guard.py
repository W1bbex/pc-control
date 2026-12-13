#!/usr/bin/env python3
"""Stealth and Blackout Guard for PCControlAgent.
Provides a fullscreen black TopMost overlay that absorbs 100% of mouse and keyboard inputs,
keeping games in background without crash, blanking displays, and providing emergency local unlock
via secret hotkey (or remote unlock via Telegram bot).
"""

from __future__ import annotations

import argparse
import ctypes
import json
import logging
import signal
import socket
import subprocess
import sys
import threading
import time
from ctypes import wintypes
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Optional, Set

from core.atomic_files import write_json_atomic
from core.stealth_hotkeys import (
    MODIFIER_VK_MAP,
    MODIFIER_VKS,
    RUSSIAN_KEY_MAP,
    VK_MAP,
    check_modifiers_matching,
    is_chord_matched,
    normalize_vk,
    parse_hotkey,
    parse_hotkey_sequence,
    vk_matches,
)
from core.stealth_win32 import (
    KBDLLHOOKSTRUCT,
    SM_CXVIRTUALSCREEN,
    SM_CYVIRTUALSCREEN,
    SM_XVIRTUALSCREEN,
    SM_YVIRTUALSCREEN,
    WH_KEYBOARD_LL,
    WH_MOUSE_LL,
    WM_KEYDOWN,
    WM_KEYUP,
    WM_SYSKEYDOWN,
    WM_SYSKEYUP,
    configure_user32_argtypes,
    lock_cursor_and_topmost,
    restore_desktop_input_state,
)

LOG = logging.getLogger("stealth_guard")

user32: Any = None
if sys.platform == "win32" and hasattr(ctypes, "windll"):
    user32 = ctypes.windll.user32

HOOKPROC: Any = None
if sys.platform == "win32":
    winfunc_type = ctypes.WINFUNCTYPE
    HOOKPROC = winfunc_type(ctypes.c_ssize_t, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)

if sys.platform == "win32" and user32 is not None:
    configure_user32_argtypes(user32, HOOKPROC)

BASE_DIR = Path(__file__).resolve().parent.parent
EXIT_REASON_FILE = BASE_DIR / "data" / "stealth_exit_reason.json"
LOG_DIR = BASE_DIR / "logs"

__all__ = [
    "EXIT_REASON_FILE",
    "HOOKPROC",
    "KBDLLHOOKSTRUCT",
    "LOG_DIR",
    "MODIFIER_VKS",
    "MODIFIER_VK_MAP",
    "RUSSIAN_KEY_MAP",
    "VK_MAP",
    "WM_KEYDOWN",
    "WM_KEYUP",
    "WM_SYSKEYDOWN",
    "WM_SYSKEYUP",
    "StealthManager",
    "StealthOverlay",
    "check_network_connectivity",
    "main",
    "normalize_vk",
    "parse_hotkey",
    "parse_hotkey_sequence",
    "vk_matches",
]


def check_network_connectivity(timeout: float = 2.0) -> bool:
    """Check whether network is reachable via socket probe."""
    probes = (("1.1.1.1", 443), ("8.8.8.8", 443), ("77.88.8.8", 443))
    for host, port in probes:
        sock = None
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(timeout)
            sock.connect((host, port))
            return True
        except OSError:
            continue
        finally:
            if sock is not None:
                try:
                    sock.close()
                except OSError as exc:
                    LOG.debug("Socket close failed: %s", exc)
    return False


class StealthOverlay:
    """Fullscreen TopMost overlay window that absorbs mouse and keyboard events."""

    def __init__(
        self,
        hotkey: str = "Win+W+1",
        timeout_seconds: float = 14400.0,
        offline_timeout_seconds: float = 600.0,
    ):
        self.hotkey_str = hotkey
        self.timeout_seconds = max(1.0, float(timeout_seconds))
        self.offline_timeout_seconds = max(0.0, float(offline_timeout_seconds))
        self.required_mods, self.required_vks = parse_hotkey(hotkey)
        self.required_seq = parse_hotkey_sequence(hotkey)

        self._mouse_hook = None
        self._keyboard_hook = None
        self._mouse_proc = None
        self._keyboard_proc = None
        self._root: Any = None
        self._stopped = threading.Event()
        self.exit_reason = "unknown"

        self._down_keys: Set[int] = set()
        self._seq_idx: int = 0
        self._last_seq_time: float = 0.0
        self._recent_escapes: list[float] = []

        self._offline_start_time: Optional[float] = None
        self._network_thread: Optional[threading.Thread] = None
        self._prev_foreground_hwnd = None
        self._in_keyboard_hook = False
        self._exit_reason_thread: Optional[threading.Thread] = None

    def _mouse_callback(self, nCode: int, wParam: int, lParam: int) -> int:
        if nCode >= 0:
            return 1
        return user32.CallNextHookEx(None, nCode, wParam, lParam)

    def _are_modifiers_matching(self) -> bool:
        get_key = getattr(user32, "GetAsyncKeyState", None) if user32 else None
        return check_modifiers_matching(self.required_mods, self._down_keys, get_key)

    def _trigger_exit_from_hook(self, reason: str) -> None:
        self._in_keyboard_hook = True
        try:
            self.stop(reason=reason)
        finally:
            self._in_keyboard_hook = False

    def _advance_sequence_hotkey(self, norm_vk: int, now: float) -> bool:
        if norm_vk in MODIFIER_VKS:
            return False
        expected_vk = self.required_seq[self._seq_idx]
        if norm_vk != expected_vk:
            self._seq_idx = 0
            return False
        if self._seq_idx == 0:
            self._seq_idx = 1
        elif now - self._last_seq_time <= 1.5:
            self._seq_idx += 1
        else:
            self._seq_idx = 1 if norm_vk == self.required_seq[0] else 0
        self._last_seq_time = now
        return self._seq_idx >= len(self.required_seq)

    def _keyboard_callback(self, nCode: int, wParam: int, lParam: int) -> int:
        if nCode < 0:
            return user32.CallNextHookEx(None, nCode, wParam, lParam)

        kb = ctypes.cast(lParam, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
        vk = kb.vkCode
        is_key_up = bool(kb.flags & 0x80) or (wParam in (WM_KEYUP, WM_SYSKEYUP))
        if is_key_up:
            self._down_keys.discard(vk)
            return 1

        self._down_keys.add(vk)
        now = time.time()
        norm_vk = normalize_vk(vk)

        if norm_vk == 0x1B:
            self._recent_escapes = [t for t in self._recent_escapes if now - t <= 2.0]
            self._recent_escapes.append(now)
            if len(self._recent_escapes) >= 5:
                LOG.info("Emergency unlock triggered (5x Escape pressed). Exiting stealth mode...")
                self._trigger_exit_from_hook("emergency_escape")
                return 1

        mods_ok = self._are_modifiers_matching()
        get_key = getattr(user32, "GetAsyncKeyState", None) if user32 else None
        if mods_ok and is_chord_matched(norm_vk, self.required_vks, self._down_keys, get_key):
            LOG.info("Secret unlock hotkey chord pressed (%s). Exiting stealth mode...", self.hotkey_str)
            self._trigger_exit_from_hook("local_hotkey")
            return 1

        if mods_ok and self.required_seq:
            if self._advance_sequence_hotkey(norm_vk, now):
                LOG.info("Secret unlock hotkey sequence completed (%s). Exiting stealth mode...", self.hotkey_str)
                self._trigger_exit_from_hook("local_hotkey")
        else:
            self._seq_idx = 0
        return 1

    def _lock_cursor_and_topmost(self, set_pos: bool = False) -> None:
        lock_cursor_and_topmost(user32, self._root, set_pos=set_pos)

    def _periodic_guard(self) -> None:
        if self._stopped.is_set():
            if self._root:
                try:
                    self._root.quit()
                except Exception as exc:
                    LOG.debug("Tk quit during periodic guard failed: %s", exc)
            return
        self._lock_cursor_and_topmost(set_pos=False)
        if self._root and not self._stopped.is_set():
            self._root.after(200, self._periodic_guard)

    def _listen_stdin(self) -> None:
        """Listen on stdin for 'stop' command from parent process."""
        try:
            while True:
                line = sys.stdin.readline()
                if not line:
                    LOG.info("Stdin EOF reached. Exiting stealth mode...")
                    self.stop(reason="stdin_eof")
                    break
                if line.strip().lower() in ("stop", "exit", "quit"):
                    LOG.info("Received stop command from stdin. Exiting stealth mode...")
                    self.stop(reason="remote_command")
                    break
        except Exception as exc:
            LOG.debug("Stdin listener stopped: %s", exc)

    def _network_probe_loop(self) -> None:
        """Background probe loop to detect prolonged offline status."""
        while not self._stopped.is_set():
            if self.offline_timeout_seconds > 0:
                online = check_network_connectivity(timeout=2.0)
                now = time.time()
                if not online:
                    if self._offline_start_time is None:
                        self._offline_start_time = now
                        LOG.warning(
                            "StealthOverlay: Network offline detected. Emergency watchdog started (%ds timeout)",
                            int(self.offline_timeout_seconds),
                        )
                    elif now - self._offline_start_time >= self.offline_timeout_seconds:
                        elapsed = now - self._offline_start_time
                        LOG.warning(
                            "StealthOverlay: Network offline for %.1f minutes. Emergency watchdog triggered: blanking display and exiting.",
                            elapsed / 60.0,
                        )
                        try:
                            user32.SendMessageTimeoutW(0xFFFF, 0x0112, 0xF170, 2, 0x0002, 1000, None)
                        except Exception as exc:
                            LOG.debug("DPMS blank retry skipped: %s", exc)
                        self.stop(reason="network_offline")
                        break
                elif self._offline_start_time is not None:
                    LOG.info("StealthOverlay: Network connection restored. Resetting watchdog.")
                    self._offline_start_time = None
            self._stopped.wait(10.0)

    def run(self) -> None:
        """Initialize hooks, create Tkinter overlay and enter main event loop."""
        try:
            self._run_overlay()
        finally:
            self._cleanup()

    def _run_overlay(self) -> None:
        import tkinter as tk

        if HOOKPROC is None:
            raise RuntimeError("Windows low-level hook factory unavailable")
        self._mouse_proc = HOOKPROC(self._mouse_callback)
        self._keyboard_proc = HOOKPROC(self._keyboard_callback)
        self._mouse_hook = user32.SetWindowsHookExW(WH_MOUSE_LL, self._mouse_proc, None, 0)
        self._keyboard_hook = user32.SetWindowsHookExW(WH_KEYBOARD_LL, self._keyboard_proc, None, 0)

        if not self._mouse_hook or not self._keyboard_hook:
            LOG.error("Failed to install Windows low-level input hooks!")
            raise RuntimeError("Failed to install low-level input hooks")

        self._root = tk.Tk()
        self._root.title("BlackoutStealthOverlay")
        self._root.configure(background="black")
        self._root.overrideredirect(True)
        self._root.attributes("-topmost", True)
        self._root.config(cursor="none")

        x = user32.GetSystemMetrics(SM_XVIRTUALSCREEN)
        y = user32.GetSystemMetrics(SM_YVIRTUALSCREEN)
        w = user32.GetSystemMetrics(SM_CXVIRTUALSCREEN)
        h = user32.GetSystemMetrics(SM_CYVIRTUALSCREEN)
        self._root.geometry(f"{w}x{h}+{x}+{y}")

        threading.Thread(target=self._listen_stdin, daemon=True).start()
        if self.offline_timeout_seconds > 0:
            self._network_thread = threading.Thread(
                target=self._network_probe_loop, name="stealth-network-probe", daemon=True,
            )
            self._network_thread.start()

        self._lock_cursor_and_topmost(set_pos=True)
        self._root.after(200, self._periodic_guard)
        self._root.after(int(self.timeout_seconds * 1000), self._on_watchdog_timeout)

        try:
            self._prev_foreground_hwnd = user32.GetForegroundWindow()
            self._root.focus_force()
            hwnd = self._root.winfo_id()
            if hwnd:
                user32.SetForegroundWindow(hwnd)
        except Exception as err:
            LOG.debug("Focus force exception: %s", err)

        LOG.info(
            "Stealth blackout overlay started. Virtual screen: %dx%d at (%d,%d). Hotkey: %s. Watchdog: %ds. Offline watchdog: %ds",
            w, h, x, y, self.hotkey_str, int(self.timeout_seconds), int(self.offline_timeout_seconds),
        )
        self._root.mainloop()

    def _on_watchdog_timeout(self) -> None:
        LOG.warning("Watchdog timer expired (%ds). Auto-deactivating stealth mode.", int(self.timeout_seconds))
        self.stop(reason="watchdog_timeout")

    def _persist_exit_reason(self, reason: str, target_path: Optional[Path] = None) -> None:
        path = EXIT_REASON_FILE if target_path is None else target_path
        try:
            write_json_atomic(path, {"reason": reason, "timestamp": time.time(), "hotkey": self.hotkey_str})
        except OSError:
            LOG.warning("Failed saving stealth exit reason", exc_info=True)

    def stop(self, reason: str = "remote_command") -> None:
        """Signal overlay to close cleanly and persist exit reason."""
        if self._stopped.is_set():
            return
        self.exit_reason = reason
        self._stopped.set()

        if getattr(self, "_in_keyboard_hook", False):
            target_path = EXIT_REASON_FILE
            t = threading.Thread(
                target=self._persist_exit_reason,
                args=(reason, target_path),
                name="stealth-exit-persist",
                daemon=True,
            )
            self._exit_reason_thread = t
            t.start()
        else:
            self._persist_exit_reason(reason)

        if self._root and threading.current_thread() is threading.main_thread():
            try:
                self._root.quit()
            except Exception as exc:
                LOG.debug("Tk quit on stop failed: %s", exc)

    def _cleanup(self) -> None:
        """Unhook low-level hooks, destroy window, restore foreground window and unfreeze cursor."""
        persist_thread = getattr(self, "_exit_reason_thread", None)
        if persist_thread is not None and persist_thread.is_alive():
            persist_thread.join(timeout=2.0)

        for device, hook in (("mouse", self._mouse_hook), ("keyboard", self._keyboard_hook)):
            if not hook:
                continue
            try:
                if not user32.UnhookWindowsHookEx(hook):
                    raise ctypes.WinError()
            except Exception:
                LOG.exception("Failed to remove %s hook", device)
        self._mouse_hook = None
        self._keyboard_hook = None

        if self._root:
            try:
                self._root.destroy()
            except Exception:
                LOG.exception("Failed to destroy overlay window")
            self._root = None

        restore_desktop_input_state(user32, self._prev_foreground_hwnd)
        LOG.info("Stealth blackout overlay cleanup finished.")


class StealthManager:
    """Manages the background stealth overlay process and lifecycle."""

    def __init__(self, config: Optional[dict] = None):
        self.config = config if isinstance(config, dict) else {}
        stealth_cfg = self.config.get("stealth_mode")
        if not isinstance(stealth_cfg, dict):
            stealth_cfg = {}
        self.default_hotkey = stealth_cfg.get("secret_hotkey", "Win+W+1")
        self.default_timeout_minutes = stealth_cfg.get("watchdog_timeout_minutes", 240)
        self.default_offline_timeout_minutes = stealth_cfg.get("offline_timeout_minutes", 10)
        self.mute_audio = stealth_cfg.get("mute_audio", True)
        self.turn_off_displays = stealth_cfg.get("turn_off_displays", True)

        self._process: Optional[subprocess.Popen] = None
        self._lock = threading.RLock()

    def is_active(self) -> bool:
        """Check if stealth overlay process is currently alive."""
        with self._lock:
            if self._process is None:
                return False
            if self._process.poll() is not None:
                self._process = None
                return False
            return True

    def activate(
        self,
        hotkey: Optional[str] = None,
        timeout_minutes: Optional[int] = None,
        offline_timeout_minutes: Optional[int] = None,
    ) -> bool:
        """Spawn the background stealth overlay process."""
        with self._lock:
            if self.is_active() and self._process is not None:
                LOG.info("Stealth mode already active (PID %s)", self._process.pid)
                return True

            hk = hotkey or self.default_hotkey
            tm = int(self.default_timeout_minutes if timeout_minutes is None else timeout_minutes)
            otm = int(self.default_offline_timeout_minutes if offline_timeout_minutes is None else offline_timeout_minutes)

            cmd = [
                sys.executable, "-u", "-m", "core.stealth_guard",
                "--hotkey", hk,
                "--timeout", str(tm * 60),
                "--offline-timeout", str(otm * 60),
            ]
            try:
                self._process = subprocess.Popen(
                    cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, cwd=str(BASE_DIR),
                )
                LOG.info("Stealth mode process launched (PID %s, hotkey: %s, offline_timeout: %dm)", self._process.pid, hk, otm)
                return True
            except Exception as err:
                LOG.exception("Failed to launch stealth guard process: %s", err)
                self._process = None
                return False

    def deactivate(self) -> bool:
        """Gracefully stop the background stealth overlay process."""
        with self._lock:
            proc = self._process
            self._process = None

        if proc is not None and proc.poll() is None:
            try:
                if proc.stdin:
                    try:
                        proc.stdin.write(b"stop\n")
                        proc.stdin.flush()
                    except OSError as exc:
                        LOG.debug("Stealth stdin stop write skipped: %s", exc)
                    try:
                        proc.stdin.close()
                    except OSError as exc:
                        LOG.debug("Stealth stdin close skipped: %s", exc)
                proc.wait(timeout=2.0)
            except Exception:
                try:
                    proc.terminate()
                    proc.wait(timeout=1.0)
                except Exception:
                    try:
                        proc.kill()
                        proc.wait(timeout=1.0)
                    except Exception as exc:
                        LOG.debug("Stealth process force kill failed: %s", exc)

        if sys.platform == "win32":
            try:
                user32.ClipCursor(None)
                while user32.ShowCursor(True) < 0:
                    pass
            except Exception as exc:
                LOG.debug("Win32 cursor reset on deactivate skipped: %s", exc)

        LOG.info("Stealth mode process stopped.")
        return True

    def toggle(
        self,
        hotkey: Optional[str] = None,
        timeout_minutes: Optional[int] = None,
        offline_timeout_minutes: Optional[int] = None,
    ) -> bool:
        if self.is_active():
            return not self.deactivate()
        return self.activate(
            hotkey=hotkey,
            timeout_minutes=timeout_minutes,
            offline_timeout_minutes=offline_timeout_minutes,
        )

    def get_status(self) -> dict:
        with self._lock:
            active = self.is_active()
            pid = self._process.pid if active and self._process else None
        return {
            "active": active,
            "pid": pid,
            "hotkey": self.default_hotkey,
            "timeout_minutes": self.default_timeout_minutes,
            "offline_timeout_minutes": self.default_offline_timeout_minutes,
        }

    def get_last_exit_reason(self) -> str:
        """Read persistent exit reason recorded by stealth overlay process."""
        try:
            if EXIT_REASON_FILE.exists():
                data = json.loads(EXIT_REASON_FILE.read_text(encoding="utf-8"))
                ts = float(data.get("timestamp", 0))
                if time.time() - ts < 60.0:
                    return data.get("reason", "local_hotkey")
        except Exception as err:
            LOG.debug("Error reading stealth exit reason: %s", err)
        return "local_hotkey"


def main() -> None:
    parser = argparse.ArgumentParser(description="Stealth Blackout Guard")
    parser.add_argument("--hotkey", default="Ctrl+Alt+Shift+Escape", help="Secret exit hotkey")
    parser.add_argument("--timeout", type=float, default=14400.0, help="Watchdog timeout in seconds")
    parser.add_argument("--offline-timeout", type=float, default=600.0, help="Offline network emergency timeout in seconds")
    args = parser.parse_args()

    log_format = "%(asctime)s [%(levelname)s] %(message)s"
    logging.basicConfig(level=logging.INFO, format=log_format)
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(
            LOG_DIR / "stealth-guard.log", maxBytes=10 * 1024 * 1024, backupCount=5, encoding="utf-8"
        )
    except OSError:
        LOG.exception("Failed to open stealth guard log file")
    else:
        file_handler.setFormatter(logging.Formatter(log_format))
        LOG.addHandler(file_handler)

    overlay = StealthOverlay(
        hotkey=args.hotkey,
        timeout_seconds=args.timeout,
        offline_timeout_seconds=args.offline_timeout,
    )

    def sig_handler(signum, frame):
        overlay.stop(reason="signal")

    signal.signal(signal.SIGINT, sig_handler)
    signal.signal(signal.SIGTERM, sig_handler)
    overlay.run()


if __name__ == "__main__":
    main()
