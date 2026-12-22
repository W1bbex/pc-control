"""Stealth mode, window minimize and display power control mixin."""

from __future__ import annotations

import ctypes
import json
import logging
import sys
import threading
import time
from ctypes import wintypes
from typing import TYPE_CHECKING, Any

from desktop.constants import TOPIC_STATUS

LOG = logging.getLogger("pc-control-agent")
_STEALTH_LOCK_INIT_GUARD = threading.Lock()


class StealthMixin:
    """Provides blackout/stealth mode, display sleep/wake, and window minimization."""

    config: dict[str, Any]
    mqtt: Any
    stealth_mgr: Any
    last_telemetry: Any
    _stealth_offline_since: float | None

    if TYPE_CHECKING:
        _stealth_lock: threading.RLock
        _stealth_op_lock: threading.RLock
        _stealth_activating: bool
        _stealth_is_active: bool
        _prev_mute_state: bool | None
        boot_id: Any
        mqtt_online: bool
        def get_volume(self) -> dict[str, Any]: ...
        def set_volume(self, *, mute: bool) -> Any: ...
        def get_session_seconds(self) -> int: ...
        def publish_telemetry(self) -> None: ...
        def _get_state_lock(self) -> Any: ...

    def _get_stealth_lock(self) -> threading.RLock:
        lock = getattr(self, "_stealth_lock", None)
        if isinstance(lock, type(threading.RLock())):
            return lock
        with _STEALTH_LOCK_INIT_GUARD:
            lock = getattr(self, "_stealth_lock", None)
            if not isinstance(lock, type(threading.RLock())):
                lock = threading.RLock()
                self._stealth_lock = lock
            return lock

    @staticmethod
    def minimize_all_windows() -> None:
        """Minimize every open app window in a single pass."""
        com_initialized = False
        try:
            import pythoncom
            import win32com.client

            pythoncom.CoInitialize()
            com_initialized = True
            shell = win32com.client.Dispatch("Shell.Application")

            LOG.info("Minimizing all windows...")
            shell.MinimizeAll()
        except Exception as error:
            LOG.warning("Shell minimize failed, using Win+M fallback: %s", error)
            import pyautogui

            prev_failsafe = getattr(pyautogui, "FAILSAFE", True)
            try:
                pyautogui.FAILSAFE = False
                LOG.info("Minimizing windows via Win+M fallback...")
                pyautogui.hotkey("win", "m")
            finally:
                pyautogui.FAILSAFE = prev_failsafe
        finally:
            shell = None
            if com_initialized:
                pythoncom.CoUninitialize()
        LOG.info("Minimized all windows after workspace launch")

    @staticmethod
    def _send_monitor_command(lparam_val: int, timeout_ms: int = 2000) -> bool:
        if sys.platform != "win32":
            return False
        hwnd_broadcast = 0xFFFF
        wm_syscommand = 0x0112
        sc_monitorpower = 0xF170
        user32 = ctypes.windll.user32
        user32.SendMessageTimeoutW.argtypes = [
            wintypes.HWND,
            wintypes.UINT,
            wintypes.WPARAM,
            wintypes.LPARAM,
            wintypes.UINT,
            wintypes.UINT,
            ctypes.c_void_p,
        ]
        user32.SendMessageTimeoutW.restype = wintypes.LPARAM
        ret = user32.SendMessageTimeoutW(
            hwnd_broadcast,
            wm_syscommand,
            sc_monitorpower,
            wintypes.LPARAM(lparam_val),
            0x0002,  # SMTO_ABORTIFHUNG
            timeout_ms,
            None,
        )
        return bool(ret)

    @staticmethod
    def turn_off_displays() -> dict[str, str]:
        """Request that Windows powers down every attached display only."""
        result = StealthMixin._send_monitor_command(2, 2000)
        if not result:
            raise RuntimeError("Windows did not accept the display power command")
        LOG.info("Requested display power-off")
        return {"displays": "off"}

    @staticmethod
    def wake_displays() -> dict[str, str]:
        """Request that Windows powers up displays and wake up GPU swapchain."""
        win32_ok = False
        mouse_ok = False
        try:
            win32_ok = StealthMixin._send_monitor_command(-1, 1000)
            if not win32_ok:
                LOG.warning("SendMessageTimeoutW display wake-up returned 0")
        except Exception as err:
            LOG.warning("SendMessageTimeoutW display wake-up failed: %s", err)
        try:
            import pyautogui

            pyautogui.moveRel(1, 0, duration=0)
            pyautogui.moveRel(-1, 0, duration=0)
            mouse_ok = True
        except Exception as err:
            LOG.warning("Mouse jitter display wake-up failed: %s", err)
        if win32_ok or mouse_ok:
            LOG.info("Requested display wake-up")
            return {"displays": "on"}
        LOG.warning("Both display wake-up methods failed")
        return {"displays": "unknown", "error": "wake_failed"}

    def _get_stealth_op_lock(self) -> threading.RLock:
        lock = getattr(self, "_stealth_op_lock", None)
        if lock is None:
            lock = threading.RLock()
            self._stealth_op_lock = lock
        return lock

    def handle_stealth_action(self, state: str = "toggle", hotkey: Any = None, timeout: Any = None) -> dict[str, Any]:
        """Handle stealth / blackout mode activation or deactivation."""
        with self._get_stealth_op_lock():
            return self._handle_stealth_action_serialized(state=state, hotkey=hotkey, timeout=timeout)

    def _set_telemetry_stealth_flag(self, active: bool) -> None:
        if hasattr(self, "_get_state_lock") and isinstance(getattr(self, "last_telemetry", None), dict):
            with self._get_state_lock():
                self.last_telemetry["stealth_mode"] = bool(active)

    def _activate_stealth(self, stealth_lock: threading.RLock, prev_mute_snapshot: bool | None, hotkey: Any, timeout: Any) -> dict[str, Any]:
        muted_here = False
        prev_mute = prev_mute_snapshot
        activated = False
        try:
            if self.stealth_mgr.mute_audio:
                prev_mute, muted_here = self._mute_for_stealth(prev_mute)
            activated = bool(self.stealth_mgr.activate(hotkey=hotkey, timeout_minutes=timeout))
        except Exception as err:
            LOG.warning("Stealth manager activation raised an error: %s", err)
        finally:
            if not activated and muted_here and prev_mute is not None:
                self._restore_mute_safe(prev_mute, "Failed to restore audio after failed stealth activation")
            with stealth_lock:
                self._stealth_activating = False
                self._stealth_is_active = activated
                self._prev_mute_state = prev_mute if activated else None
                if activated:
                    self._stealth_offline_since = None

        self._set_telemetry_stealth_flag(activated)
        if not activated:
            return {"stealth": "failed", "active": False, "error": "Failed to activate stealth mode"}

        time.sleep(0.3)
        if self.stealth_mgr.turn_off_displays:
            try:
                self.turn_off_displays()
            except Exception as err:
                LOG.warning("Failed to power off displays for stealth mode: %s", err)
        return {"stealth": "active", "active": True}

    def _mute_for_stealth(self, prev_mute: bool | None) -> tuple[bool | None, bool]:
        try:
            if prev_mute is None:
                vol = self.get_volume()
                prev_mute = vol.get("muted") if isinstance(vol, dict) else False
            self.set_volume(mute=True)
            return prev_mute, True
        except Exception as err:
            LOG.warning("Failed to mute audio for stealth mode: %s", err)
            return prev_mute, False

    def _restore_mute_safe(self, prev_mute: bool, msg: str) -> None:
        try:
            self.set_volume(mute=prev_mute)
        except Exception as err:
            LOG.warning("%s: %s", msg, err)

    def _deactivate_stealth(self, prev_mute_snapshot: bool | None) -> dict[str, Any]:
        self.stealth_mgr.deactivate()
        self._set_telemetry_stealth_flag(False)
        if self.stealth_mgr.mute_audio and prev_mute_snapshot is not None:
            self._restore_mute_safe(prev_mute_snapshot, "Failed to restore audio mute state")
        self.wake_displays()
        return {"stealth": "inactive", "active": False}

    def _handle_stealth_action_serialized(self, state: str = "toggle", hotkey: Any = None, timeout: Any = None) -> dict[str, Any]:
        stealth_lock = self._get_stealth_lock()
        with stealth_lock:
            target = ("off" if self.stealth_mgr.is_active() else "on") if state == "toggle" else str(state).lower()
            activating = target in ("on", "activate", "true", "1")
            prev_mute_snapshot = getattr(self, "_prev_mute_state", None)
            self._stealth_activating = activating
            if not activating:
                self._stealth_is_active = False
                self._stealth_offline_since = None
                self._prev_mute_state = None

        if activating:
            return self._activate_stealth(stealth_lock, prev_mute_snapshot, hotkey, timeout)
        return self._deactivate_stealth(prev_mute_snapshot)

    def check_stealth_process_exit(self) -> None:
        """
        Detects if stealth overlay exited locally (via secret hotkey Win+W+1 or 5x Escape).
        Automatically restores audio mute state, wakes displays, and publishes stealth_exit event to MQTT.
        """
        stealth_lock = self._get_stealth_lock()
        with stealth_lock:
            if getattr(self, "_stealth_activating", False):
                return
            prev_mute = getattr(self, "_prev_mute_state", None)
            was_active = getattr(self, "_stealth_is_active", False) or (prev_mute is not None)
            if not was_active or self.stealth_mgr.is_active():
                return
            self._stealth_is_active = False
            self._prev_mute_state = None
            self._stealth_offline_since = None

        LOG.info("Stealth process exited locally (via hotkey/watchdog). Restoring audio, display, and notifying Telegram...")
        if self.stealth_mgr.mute_audio and prev_mute is not None:
            try:
                self.set_volume(mute=prev_mute)
            except Exception as err:
                LOG.warning("Failed to restore audio mute state: %s", err)

        reason = "local_hotkey"
        if hasattr(self.stealth_mgr, "get_last_exit_reason"):
            try:
                r = self.stealth_mgr.get_last_exit_reason()
                if isinstance(r, str) and r:
                    reason = r
            except Exception as err:
                LOG.debug("Failed to read stealth exit reason: %s", err)

        if reason != "network_offline":
            self.wake_displays()

        try:
            now = time.time()

            payload = {
                "state": "online",
                "event": "stealth_exit",
                "reason": reason,
                "stealth_mode": False,
                "ts": now,
                "session": self.get_session_seconds(),
                "boot_id": getattr(self, "boot_id", None),
            }
            self.mqtt.publish(TOPIC_STATUS, json.dumps(payload), qos=1)
            self.publish_telemetry()
            LOG.info("Published stealth_exit event (reason: %s) and updated telemetry to MQTT.", reason)
        except Exception as err:
            LOG.warning("Failed to publish stealth_exit event: %s", err)

    def _check_offline_watchdog_locked(self) -> tuple[bool, bool | None]:
        if getattr(self, "_stealth_activating", False) or not self.stealth_mgr.is_active():
            self._stealth_offline_since = None
            return False, None
        if getattr(self, "mqtt_online", False):
            if getattr(self, "_stealth_offline_since", None) is not None:
                LOG.info("Stealth mode: network/MQTT connection restored. Resetting emergency watchdog.")
                self._stealth_offline_since = None
            return False, None
        stealth_cfg = self.config.get("stealth_mode")
        raw_min = stealth_cfg.get("offline_timeout_minutes") if isinstance(stealth_cfg, dict) else None
        offline_timeout_min = int(raw_min if raw_min is not None else 10)
        if offline_timeout_min <= 0:
            self._stealth_offline_since = None
            return False, None
        now = time.time()
        offline_since = getattr(self, "_stealth_offline_since", None)
        if offline_since is None:
            self._stealth_offline_since = now
            LOG.warning("Stealth mode: network/MQTT offline detected. Starting emergency offline watchdog.")
            return False, None
        elapsed = now - offline_since
        if elapsed < max(60, offline_timeout_min * 60):
            return False, None
        LOG.warning(
            "Stealth mode offline watchdog triggered (%.1f minutes continuously offline). "
            "Emergency exit: dismissing overlay, unblocking input, keeping displays dark.",
            elapsed / 60.0,
        )
        self._stealth_is_active = False
        prev_mute = getattr(self, "_prev_mute_state", None)
        self._prev_mute_state = None
        self._stealth_offline_since = None
        return True, prev_mute

    def check_stealth_offline_watchdog(self) -> None:
        """Emergency-exit stealth overlay after prolonged MQTT/network loss, keeping displays dark."""
        with self._get_stealth_lock():
            triggered, prev_mute = self._check_offline_watchdog_locked()
        if not triggered:
            return
        self.stealth_mgr.deactivate()
        if self.stealth_mgr.mute_audio and prev_mute is not None:
            self._restore_mute_safe(prev_mute, "Failed to restore audio mute state")
        if self.stealth_mgr.turn_off_displays:
            try:
                self.turn_off_displays()
            except Exception as err:
                LOG.warning("Failed to power off displays on emergency stealth exit: %s", err)
