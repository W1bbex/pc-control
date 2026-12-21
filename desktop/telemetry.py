"""Telemetry collection and system metrics mixin for desktop agent."""

from __future__ import annotations

import ctypes
import json
import logging
import math
import os
import platform
import socket
import threading
import time
from ctypes import wintypes
from typing import Any

import psutil

from core.hardware_utils import (
    compute_network_rates,
    memory_telemetry,
    query_nvidia_gpu,
)
from core.hardware_utils import (
    get_cpu_name as read_cpu_name,
)
from core.hardware_utils import (
    get_local_ip as resolve_local_ip,
)
from core.process_utils import get_top_processes
from core.runtime_config import activity_privacy_flags
from desktop.audio_control import get_system_volume, set_system_volume
from desktop.constants import (
    AGENT_BOOT_ID,
    AGENT_START_TIME,
    ICONS,
    TOPIC_TELEMETRY,
    get_cached_boot_time,
)
from desktop.os_events import is_telegram_control_chat

LOG = logging.getLogger("pc-control-agent")
_STATE_LOCK_INIT_GUARD = threading.Lock()


class TelemetryMixin:
    """Provides system hardware metrics, network rates, audio control, and telemetry publishing."""

    sensor_helper: Any
    stealth_mgr: Any
    emoji_manager: Any
    mqtt: Any
    state_lock: Any
    last_telemetry: dict[str, Any]
    in_pc_control_chat: bool
    current_session_app: str | None
    current_session_title: str | None
    current_session_exe: str | None
    current_session_start: float | None
    current_session_emoji_id: str | None

    def _get_state_lock(self) -> Any:
        lock = getattr(self, "state_lock", None)
        if lock is not None:
            return lock
        with _STATE_LOCK_INIT_GUARD:
            lock = getattr(self, "state_lock", None)
            if lock is None:
                lock = threading.Lock()
                self.state_lock = lock
            return lock

    @staticmethod
    def get_cpu_name() -> str:
        return read_cpu_name()

    @staticmethod
    def get_local_ip() -> str:
        return resolve_local_ip()

    @staticmethod
    def get_session_seconds() -> int:
        try:
            for p in psutil.process_iter(["name", "create_time"]):
                if p.info["name"] and p.info["name"].lower() == "explorer.exe":
                    ct = p.info.get("create_time")
                    if ct:
                        return max(0, int(time.time() - ct))
        except (psutil.Error, OSError) as exc:
            LOG.debug("Explorer uptime probe failed: %s", exc)
        return max(0, int(time.time() - AGENT_START_TIME))

    @staticmethod
    def get_idle_seconds() -> int | None:
        class LastInputInfo(ctypes.Structure):
            _fields_ = [
                ("cbSize", ctypes.c_uint),
                ("dwTime", ctypes.c_uint),
            ]

        info = LastInputInfo()
        info.cbSize = ctypes.sizeof(info)
        get_last_input = ctypes.windll.user32.GetLastInputInfo
        try:
            get_last_input.argtypes = [ctypes.POINTER(LastInputInfo)]
            get_last_input.restype = wintypes.BOOL
        except (AttributeError, TypeError):
            pass
        if not get_last_input(ctypes.byref(info)):
            return None
        kernel32 = ctypes.windll.kernel32
        if hasattr(kernel32, "GetTickCount64"):
            kernel32.GetTickCount64.restype = ctypes.c_uint64
            kernel32.GetTickCount64.argtypes = []
            now_ms = kernel32.GetTickCount64()
        else:
            kernel32.GetTickCount.restype = wintypes.DWORD
            kernel32.GetTickCount.argtypes = []
            now_ms = kernel32.GetTickCount()
        elapsed_ms = (now_ms - info.dwTime) & 0xFFFFFFFF
        return max(0, int(elapsed_ms / 1000))

    @staticmethod
    def get_foreground_window_safe() -> Any:
        try:
            user32 = ctypes.windll.user32
            user32.GetForegroundWindow.restype = wintypes.HWND
            user32.GetForegroundWindow.argtypes = []
            return user32.GetForegroundWindow() or None
        except (AttributeError, OSError, ctypes.ArgumentError):
            return None

    def get_active_application_info(self) -> tuple[str, Any, str | None]:
        desktop_emoji = ICONS.get("screen") or ICONS.get("apps", "5330015235644368681")
        try:
            user32 = ctypes.windll.user32
            kernel32 = ctypes.windll.kernel32
            user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
            user32.GetWindowThreadProcessId.restype = wintypes.DWORD
            user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
            user32.GetWindowTextLengthW.restype = ctypes.c_int
            user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
            user32.GetWindowTextW.restype = ctypes.c_int
            user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
            user32.GetClassNameW.restype = ctypes.c_int
            kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.QueryFullProcessImageNameW.argtypes = [
                wintypes.HANDLE,
                wintypes.DWORD,
                wintypes.LPWSTR,
                ctypes.POINTER(wintypes.DWORD),
            ]
            kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle.restype = wintypes.BOOL

            hwnd = self.get_foreground_window_safe()
            if not hwnd:
                return "Рабочий стол", desktop_emoji, None
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if not pid.value:
                return "Рабочий стол", desktop_emoji, None
            hproc = kernel32.OpenProcess(0x1000, False, pid.value)
            name = None
            if hproc:
                try:
                    buf = ctypes.create_unicode_buffer(1024)
                    size = wintypes.DWORD(1024)
                    if kernel32.QueryFullProcessImageNameW(hproc, 0, buf, ctypes.byref(size)):
                        name = os.path.basename(buf.value)
                finally:
                    kernel32.CloseHandle(hproc)

            title = None
            tlen = user32.GetWindowTextLengthW(hwnd)
            if tlen:
                tbuf = ctypes.create_unicode_buffer(tlen + 1)
                user32.GetWindowTextW(hwnd, tbuf, tlen + 1)
                title = tbuf.value or None

            if not name or name.lower() == "explorer.exe":
                cls_buf = ctypes.create_unicode_buffer(256)
                user32.GetClassNameW(hwnd, cls_buf, 256)
                cls_name = cls_buf.value
                if cls_name in ("Progman", "WorkerW", "Shell_TrayWnd") or not name:
                    return "Рабочий стол", desktop_emoji, title

            from core.app_emoji_manager import read_cached_emoji_id

            emoji_id = read_cached_emoji_id(getattr(self, "emoji_manager", None), name)
            final_app = name or "Рабочий стол"
            final_emoji = emoji_id or (desktop_emoji if not name or name.lower() == "explorer.exe" else None)
            return final_app, final_emoji, title
        except Exception:
            return "Рабочий стол", desktop_emoji, None

    @staticmethod
    def query_gpu() -> Any:
        return query_nvidia_gpu(logger=LOG, warn_on_error=True)

    @staticmethod
    def get_volume() -> Any:
        return get_system_volume()

    def set_volume(self, percent: Any = None, mute: Any = None, toggle: bool = False) -> Any:
        return set_system_volume(percent=percent, mute=mute, toggle=toggle)

    def network_rates(self) -> dict[str, Any]:
        return compute_network_rates(self, self._get_state_lock())

    @staticmethod
    def _safe_sensor_val(sensor: dict[str, Any]) -> float | None:
        val = sensor.get("value")
        if val is None or isinstance(val, bool):
            return None
        try:
            parsed = float(val)
            return parsed if math.isfinite(parsed) else None
        except (ValueError, TypeError):
            return None

    @staticmethod
    def _collect_fixed_disks() -> list[dict[str, Any]]:
        disks: list[dict[str, Any]] = []
        seen_devices: set[str] = set()
        get_drive_type = ctypes.windll.kernel32.GetDriveTypeW
        try:
            get_drive_type.argtypes = [wintypes.LPCWSTR]
            get_drive_type.restype = wintypes.UINT
        except (AttributeError, TypeError):
            pass
        for partition in psutil.disk_partitions(all=False):
            if partition.device in seen_devices or get_drive_type(partition.mountpoint) != 3:
                continue
            seen_devices.add(partition.device)
            try:
                usage = psutil.disk_usage(partition.mountpoint)
                disks.append({
                    "drive": partition.device.rstrip("\\"),
                    "total_gb": round(usage.total / 1_000_000_000, 1),
                    "free_gb": round(usage.free / 1_000_000_000, 1),
                    "used_percent": round(usage.percent, 1),
                })
            except OSError:
                continue
        return disks

    def _collect_sensor_snapshot(self) -> tuple[list[dict[str, Any]], float | None]:
        temperatures = []
        for sensor in self.sensor_helper.snapshot():
            stype = sensor.get("type")
            if stype not in ("Temperature", "Fan", "Power"):
                continue
            parsed_val = self._safe_sensor_val(sensor)
            if parsed_val is None or (stype != "Fan" and parsed_val == 0):
                continue
            temperatures.append(sensor)
            if len(temperatures) >= 60:
                break
        cpu_temp = next(
            (p for s in temperatures if s.get("hardware_type") == "Cpu" and s.get("type") == "Temperature"
             for p in (self._safe_sensor_val(s),) if p is not None and p > 5),
            None,
        )
        return temperatures, cpu_temp

    def collect_telemetry(self) -> dict[str, Any]:
        now = time.time()
        with self._get_state_lock():
            app_seq_before = getattr(self, "_active_app_seq", 0)
        memory, frequency = psutil.virtual_memory(), psutil.cpu_freq()
        disks = self._collect_fixed_disks()
        temperatures, cpu_temperature = self._collect_sensor_snapshot()
        idle_seconds = self.get_idle_seconds()
        active_app, active_emoji, active_title = self.get_active_application_info()
        is_pc_control = is_telegram_control_chat(active_app, active_title)
        act_enabled, include_titles, _ = activity_privacy_flags(getattr(self, "config", None))
        telemetry = {
            "timestamp": int(now), "ts": now, "agent_mode": "desktop", "host": socket.gethostname(),
            "os": platform.system().lower(), "windows": platform.platform(), "local_ip": self.get_local_ip(),
            "uptime_seconds": max(0, int(time.time() - get_cached_boot_time())),
            "boot_id": getattr(self, "boot_id", AGENT_BOOT_ID),
            "cpu": {
                "name": self.get_cpu_name(), "load_percent": round(psutil.cpu_percent(interval=None), 1),
                "temp_c": cpu_temperature, "logical_cores": psutil.cpu_count(),
                "frequency_mhz": round(frequency.current) if frequency and frequency.current else None,
            },
            "memory": memory_telemetry(memory), "gpu": self.query_gpu(), "disks": disks,
            "network": self.network_rates(), "volume": self.get_volume(),
            "idle_seconds": idle_seconds, "session_seconds": self.get_session_seconds(),
            "active_application": active_app if act_enabled else None,
            "active_application_emoji_id": active_emoji if act_enabled else None,
            "active_window_title": active_title if include_titles else None,
            "in_pc_control_chat": is_pc_control,
            "user_active": idle_seconds is not None and idle_seconds < 300,
            "sensors": temperatures, "stealth_mode": self.stealth_mgr.is_active(),
        }
        with self._get_state_lock():
            if getattr(self, "_active_app_seq", 0) != app_seq_before and isinstance(getattr(self, "last_telemetry", None), dict):
                prev_tel = self.last_telemetry
                for key in ("active_application", "active_application_emoji_id", "active_window_title", "in_pc_control_chat"):
                    if key in prev_tel:
                        telemetry[key] = prev_tel[key]
                is_pc_control = bool(telemetry.get("in_pc_control_chat"))
            self.in_pc_control_chat = is_pc_control
            self.last_telemetry = telemetry
            return dict(telemetry)

    @staticmethod
    def top_processes() -> list[dict[str, Any]]:
        return get_top_processes()

    def publish_telemetry(self) -> None:
        telemetry = self.collect_telemetry()
        with self._get_state_lock():
            self.last_telemetry = telemetry
            payload = json.dumps(telemetry, ensure_ascii=False)
        self.mqtt.publish(
            TOPIC_TELEMETRY,
            payload=payload,
            qos=0,
            retain=False,
        )

    def publish_active_app_update(self, proc_name: str, emoji_id: Any, title: str | None = None, *, is_pc_control: bool | None = None) -> None:
        if not getattr(self, "mqtt_online", False):
            return
        try:
            act_enabled, include_titles, _ = activity_privacy_flags(getattr(self, "config", None))
            if is_pc_control is None:
                is_pc_control = is_telegram_control_chat(proc_name, title)
            if not act_enabled:
                with self._get_state_lock():
                    self.in_pc_control_chat = is_pc_control
                return
            pub_title = title if include_titles else None

            lock = self._get_state_lock()
            with lock:
                need_collect = not bool(getattr(self, "last_telemetry", None))
            collected = self.collect_telemetry() if need_collect else None

            with lock:
                if not getattr(self, "last_telemetry", None):
                    self.last_telemetry = collected if collected is not None else {}
                self._active_app_seq = getattr(self, "_active_app_seq", 0) + 1
                self.last_telemetry["active_application"] = proc_name
                self.last_telemetry["active_application_emoji_id"] = emoji_id
                self.last_telemetry["active_window_title"] = pub_title

                self.last_telemetry["in_pc_control_chat"] = is_pc_control
                self.in_pc_control_chat = is_pc_control

                now = time.time()
                self.last_telemetry["timestamp"] = int(now)
                self.last_telemetry["ts"] = now
                payload = json.dumps(self.last_telemetry, ensure_ascii=False)

            self.mqtt.publish(TOPIC_TELEMETRY, payload=payload, qos=0, retain=False)
            LOG.info("Instant active app telemetry published: %s (title: %r, emoji: %s)", proc_name, pub_title, emoji_id)
        except Exception:
            LOG.exception("Failed to publish instant active app telemetry")

    def snapshot_active_session(self, now: float | None = None) -> dict[str, Any] | None:
        now_ts = time.time() if now is None else float(now)
        if not math.isfinite(now_ts):
            return None
        with self._get_state_lock():
            app_name = getattr(self, "current_session_app", None)
            started_at = getattr(self, "current_session_start", None)
            if not app_name or started_at is None:
                return None
            try:
                started_val = float(started_at)
            except (TypeError, ValueError):
                return None
            if not math.isfinite(started_val) or now_ts <= started_val:
                return None
            return {
                "app_name": app_name,
                "window_title": getattr(self, "current_session_title", None) or "",
                "exe_path": getattr(self, "current_session_exe", None) or "",
                "started_at": started_val,
                "ended_at": now_ts,
                "emoji_id": getattr(self, "current_session_emoji_id", None) or "",
            }

    def _close_active_session(self) -> None:
        from core.activity_db import get_activity_db

        act_enabled, include_titles, include_paths = activity_privacy_flags(getattr(self, "config", None))
        with self._get_state_lock():
            if not self.current_session_app or not self.current_session_start:
                return
            session: dict[str, Any] = {
                "app_name": self.current_session_app,
                "window_title": self.current_session_title if include_titles else "",
                "exe_path": self.current_session_exe if include_paths else None,
                "started_at": self.current_session_start,
                "ended_at": time.time(),
                "emoji_id": self.current_session_emoji_id,
            }
            self.current_session_app = None
            self.current_session_title = None
            self.current_session_exe = None
            self.current_session_start = None
            self.current_session_emoji_id = None
        if not act_enabled:
            return
        try:
            get_activity_db().record_session(**session)
        except Exception:
            LOG.exception("Failed to record session to SQLite")

    def _notify_app_emoji_async(self, state_lock: Any, exe_path: str, exe_name: str, title: str | None, prev_emoji_id: Any) -> None:
        def _bg_notify() -> None:
            try:
                new_emoji_id = self.emoji_manager.notify_app_opened(exe_path, exe_name, title)
                if not new_emoji_id:
                    return
                should_publish, current_title = False, title
                with state_lock:
                    if self.current_session_app == exe_name:
                        self.current_session_emoji_id = new_emoji_id
                        should_publish = new_emoji_id != prev_emoji_id
                        current_title = self.current_session_title or title
                if should_publish:
                    self.publish_active_app_update(exe_name, new_emoji_id, current_title)
            except Exception:
                LOG.exception("Error in _bg_notify")

        threading.Thread(target=_bg_notify, name="emoji-notify-fast", daemon=True).start()

    def _handle_active_app_change(self, exe_path: str | None, exe_name: str, title: str | None) -> None:
        from core.activity_db import get_activity_db
        from core.app_emoji_manager import IGNORED_PROCESSES, read_cached_emoji_id

        key = exe_name.lower()
        act_enabled, include_titles, include_paths = activity_privacy_flags(getattr(self, "config", None))
        if key in IGNORED_PROCESSES or not act_enabled:
            self._close_active_session()
            return
        stored_title = title if include_titles else ""
        stored_exe = exe_path if include_paths else None
        state_lock = self._get_state_lock()
        emoji_id = read_cached_emoji_id(self.emoji_manager, key)
        session_to_record: dict[str, Any] | None = None
        with state_lock:
            if self.current_session_app and key == self.current_session_app.lower():
                self.current_session_title = stored_title
                return
            now = time.time()
            if self.current_session_app and self.current_session_start:
                session_to_record = {
                    "app_name": self.current_session_app,
                    "window_title": self.current_session_title if include_titles else "",
                    "exe_path": self.current_session_exe if include_paths else None,
                    "started_at": self.current_session_start, "ended_at": now, "emoji_id": self.current_session_emoji_id,
                }
            self.current_session_app, self.current_session_title = exe_name, stored_title
            self.current_session_exe, self.current_session_start = stored_exe, now
            self.current_session_emoji_id = emoji_id
        if session_to_record is not None:
            try:
                get_activity_db().record_session(**session_to_record)
            except Exception:
                LOG.exception("Failed to record session to SQLite")
        is_pc_control = is_telegram_control_chat(exe_name, title)
        with state_lock:
            self.in_pc_control_chat = is_pc_control
        self.publish_active_app_update(exe_name, emoji_id, title if include_titles else None, is_pc_control=is_pc_control)
        if not emoji_id and exe_path:
            self._notify_app_emoji_async(state_lock, exe_path, exe_name, title, emoji_id)
