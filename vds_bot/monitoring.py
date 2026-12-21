#!/usr/bin/env python3

"""Telemetry formatting, history and threshold alerts for the Telegram UI."""

from __future__ import annotations

import html
import logging
import math
import queue
import threading
import time
from typing import Any

from .config import get_history_db_path
from .history import TelemetryHistory
from .monitoring_format import (
    EMOJI_DEFAULT_APP,
    EMOJI_OS_LINUX,
    EMOJI_OS_WINDOWS,
    EMOJI_SECTION_DISKS,
    EMOJI_SECTION_HARDWARE,
    EMOJI_SECTION_SESSION,
    EMOJI_STATUS_ACTIVE,
    EMOJI_STATUS_INACTIVE,
    EMOJI_STATUS_WARNING,
    ICONS,
    format_active_app_label,
    format_disk_lines,
    format_duration,
    format_media_line,
    format_memory_gib,
    format_number,
)


def __getattr__(name: str) -> Any:
    if name == "HISTORY_DB_PATH":
        return get_history_db_path()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

LOG = logging.getLogger("pc-control-bot.monitoring")


_HISTORY_STOP = object()
_HISTORY_FLUSH = "__flush__"


class MonitoringManager:
    def __init__(self, telegram_ui: Any, mqtt_gateway: Any, history_db_path: Any = None) -> None:
        del telegram_ui
        self.mqtt = mqtt_gateway
        db_path = history_db_path or globals().get("HISTORY_DB_PATH") or get_history_db_path()
        self.history = TelemetryHistory(db_path)
        self.latest_telemetry: dict[str, Any] | None = None
        self.latest_received_at = 0.0
        self.latest_desktop_at = 0.0
        self.alerts: dict[str, float] = {}
        self._history_queue: queue.Queue[Any] = queue.Queue(maxsize=256)
        self._history_stop_event = threading.Event()
        self._history_thread_lock = threading.Lock()
        self._history_thread: threading.Thread | None = None

    def _ensure_history_worker(self) -> bool:
        with self._history_thread_lock:
            if self._history_stop_event.is_set():
                return False
            if self._history_thread is None or not self._history_thread.is_alive():
                self._history_thread = threading.Thread(
                    target=self._history_worker_loop,
                    name="monitoring-history-writer",
                    daemon=True,
                )
                self._history_thread.start()
            return True

    def _history_worker_loop(self) -> None:
        q = self._history_queue
        while True:
            item = q.get()
            try:
                if item is _HISTORY_STOP:
                    return
                if isinstance(item, tuple) and len(item) == 2 and item[0] == _HISTORY_FLUSH:
                    item[1].set()
                    continue
                try:
                    self.history.insert(item)
                except Exception:
                    LOG.exception("Failed writing telemetry sample to history SQLite")
            finally:
                q.task_done()

    def _enqueue_history_insert(self, telemetry_snapshot: Any) -> None:
        q = getattr(self, "_history_queue", None)
        if q is None:
            # Compatibility path for tests instantiating MonitoringManager via __new__ with FakeHistory.
            self.history.insert(telemetry_snapshot)
            return
        if not self._ensure_history_worker():
            return
        while True:
            try:
                q.put_nowait(telemetry_snapshot)
                return
            except queue.Full:
                try:
                    dropped = q.get_nowait()
                except queue.Empty:
                    continue
                try:
                    if dropped is _HISTORY_STOP:
                        return
                    if isinstance(dropped, tuple) and len(dropped) == 2 and dropped[0] == _HISTORY_FLUSH:
                        dropped[1].set()
                    else:
                        LOG.warning("Telemetry history writer queue full; dropping oldest sample")
                finally:
                    q.task_done()

    def flush_history(self, timeout: float = 2.0) -> bool:
        """Wait up to ``timeout`` seconds for queued telemetry history writes to complete."""
        q = getattr(self, "_history_queue", None)
        thread = getattr(self, "_history_thread", None)
        if q is None or thread is None or not thread.is_alive():
            return True
        done = threading.Event()
        try:
            q.put((_HISTORY_FLUSH, done), timeout=timeout)
        except queue.Full:
            return False
        return done.wait(timeout=timeout)

    def stop(self, timeout: float = 2.0) -> None:
        """Stop the background telemetry history writer cleanly without blocking indefinitely."""
        stop_event = getattr(self, "_history_stop_event", None)
        if stop_event is not None:
            stop_event.set()
        q = getattr(self, "_history_queue", None)
        thread_lock = getattr(self, "_history_thread_lock", None)
        thread = None
        if thread_lock is not None:
            with thread_lock:
                thread = getattr(self, "_history_thread", None)
        else:
            thread = getattr(self, "_history_thread", None)
        if q is not None and thread is not None and thread.is_alive():
            while True:
                try:
                    q.put_nowait(_HISTORY_STOP)
                    break
                except queue.Full:
                    try:
                        dropped = q.get_nowait()
                        if isinstance(dropped, tuple) and len(dropped) == 2 and dropped[0] == _HISTORY_FLUSH:
                            dropped[1].set()
                        q.task_done()
                    except queue.Empty:
                        break
            if thread is not threading.current_thread():
                thread.join(timeout=timeout)

    @staticmethod
    def _parse_retained_telemetry(telemetry_data: dict[str, Any], now: float) -> tuple[dict[str, Any] | None, float | None]:
        cleaned = {k: v for k, v in telemetry_data.items() if k != "_retained"}
        raw_ts = cleaned.get("ts", cleaned.get("timestamp"))
        if raw_ts is None or isinstance(raw_ts, bool):
            return None, None
        try:
            parsed_ts = float(raw_ts)
        except (TypeError, ValueError):
            return None, None
        if not math.isfinite(parsed_ts) or parsed_ts <= 0 or (now - parsed_ts) > 45.0 or (now - parsed_ts) < -600.0:
            return None, None
        return cleaned, min(now, parsed_ts)

    def _merge_system_telemetry(self, telemetry_data: dict[str, Any], received_at: float) -> dict[str, Any]:
        if self.latest_telemetry and (received_at - getattr(self, "latest_desktop_at", 0.0)) < 20.0:
            merged = dict(self.latest_telemetry)
            for key in ("cpu", "gpu", "memory", "disks", "sensors", "network"):
                if telemetry_data.get(key):
                    merged[key] = telemetry_data[key]
            if telemetry_data.get("uptime_seconds") is not None:
                merged["uptime_seconds"] = telemetry_data["uptime_seconds"]
            merged["ts"] = telemetry_data.get("ts") or int(received_at)
            return merged
        if (
            isinstance(self.latest_telemetry, dict)
            and "stealth_mode" in self.latest_telemetry
            and "stealth_mode" not in telemetry_data
        ):
            return {**telemetry_data, "stealth_mode": self.latest_telemetry["stealth_mode"]}
        return telemetry_data

    def process_telemetry(self, telemetry_data: Any) -> list[str]:
        if not isinstance(telemetry_data, dict):
            return []
        now = time.time()
        if telemetry_data.get("_retained"):
            parsed_data, parsed_ts = self._parse_retained_telemetry(telemetry_data, now)
            if parsed_data is None or parsed_ts is None:
                return []
            telemetry_data, received_at = parsed_data, parsed_ts
        else:
            received_at = now

        mode = telemetry_data.get("agent_mode", "desktop")
        self.latest_received_at = received_at
        if mode == "desktop":
            self.latest_desktop_at = received_at
            self.latest_telemetry = telemetry_data
        elif mode == "system":
            self.latest_telemetry = self._merge_system_telemetry(telemetry_data, received_at)
        else:
            self.latest_telemetry = telemetry_data

        snapshot = dict(self.latest_telemetry) if isinstance(self.latest_telemetry, dict) else self.latest_telemetry
        self._enqueue_history_insert(snapshot)
        return self.check_alerts(self.latest_telemetry)

    def check_alerts(self, telemetry: Any) -> list[str]:
        cpu_obj = telemetry.get("cpu") if isinstance(telemetry, dict) else {}
        gpu_obj = telemetry.get("gpu") if isinstance(telemetry, dict) else {}
        cpu_temp = cpu_obj.get("temp_c") if isinstance(cpu_obj, dict) else None
        gpu_temp = gpu_obj.get("temp_c") if isinstance(gpu_obj, dict) else None
        alerts_to_send = []
        now = time.time()
        for name, label, temp in (("cpu_temp", "ЦП", cpu_temp), ("gpu_temp", "GPU", gpu_temp)):
            if temp is None or isinstance(temp, bool):
                too_hot = False
                temp_val = 0.0
            else:
                try:
                    temp_val = float(temp)
                    too_hot = math.isfinite(temp_val) and temp_val > 85
                except (TypeError, ValueError, OverflowError):
                    too_hot = False
                    temp_val = 0.0
            if too_hot and now - self.alerts.get(name, 0) > 600:
                alerts_to_send.append(f"⚠️ <b>Внимание:</b> высокая температура {label} ({temp_val:.0f}°C)!")
                self.alerts[name] = now
        return alerts_to_send

    def telemetry_age(self) -> float | None:
        if not self.latest_received_at:
            return None
        return max(0.0, time.time() - self.latest_received_at)

    def _session_lines(self, telemetry: dict[str, Any] | None) -> tuple[str, str]:
        is_shutting_down = getattr(self, "is_shutting_down", None)
        if is_shutting_down and is_shutting_down():
            return "⏳ Выключение...", "н/д"

        session = self.mqtt.system_session
        if session in {"locked", "login_screen"}:
            return f'<tg-emoji emoji-id="{EMOJI_STATUS_INACTIVE}">🔴</tg-emoji> Заблокирован', "н/д"

        desk_status = getattr(self.mqtt, "desktop_status", None)
        esp_status = getattr(self.mqtt, "esp_status", None)
        if esp_status is None and hasattr(self.mqtt, "health"):
            esp_status = self.mqtt.health.get_status("esp")

        age = self.telemetry_age()
        is_desk_fresh = (age is not None and age <= 90.0)
        has_desk_activity = bool(telemetry and (telemetry.get("session_seconds") is not None or telemetry.get("active_application")))

        is_unlocked = (session == "unlocked") or (
            session in ("unknown", None, "") and (desk_status == "online" or (is_desk_fresh and has_desk_activity))
        )

        is_esp_unavailable = (esp_status in ("offline", "stale"))

        if is_unlocked:
            dur = telemetry.get("session_seconds") if telemetry else None
            if is_esp_unavailable:
                if telemetry and telemetry.get("user_active", False):
                    status_icon = f'<tg-emoji emoji-id="{EMOJI_STATUS_WARNING}">🟡</tg-emoji> В сети (ESP недоступна)'
                else:
                    status_icon = f'<tg-emoji emoji-id="{EMOJI_STATUS_WARNING}">🟡</tg-emoji> В сети (AFK · ESP недоступна)'
                return status_icon, format_duration(dur)

            if telemetry and telemetry.get("user_active", False):
                status_icon = f'<tg-emoji emoji-id="{EMOJI_STATUS_ACTIVE}">🟢</tg-emoji> В сети'
            else:
                clock_eid = ICONS.get("clock", "5330473500064912704")
                status_icon = f'<tg-emoji emoji-id="{clock_eid}">🟡</tg-emoji> В сети (AFK)'
            return status_icon, format_duration(dur)

        return f'<tg-emoji emoji-id="{EMOJI_STATUS_INACTIVE}">🔴</tg-emoji> Офлайн', "н/д"

    @staticmethod
    def _match_os_label(value: Any) -> str | None:
        if not value:
            return None
        val = str(value).lower()
        if "win" in val:
            return "windows"
        if "linux" in val:
            return "linux"
        return None

    def get_os_type(self, telemetry: dict[str, Any] | None = None) -> str:
        """Detect operating system ('windows' or 'linux') from telemetry or default host."""
        telem = telemetry if telemetry is not None else (self.latest_telemetry or {})

        # 1. Explicit os / os_type / platform_system field
        explicit = self._match_os_label(telem.get("os") or telem.get("os_type") or telem.get("platform_system"))
        if explicit:
            return explicit

        # 2. "windows" field emitted by agent.py / boot_agent.py
        if telem.get("windows"):
            return "windows"

        # 3. "platform" field
        plat = self._match_os_label(telem.get("platform"))
        if plat:
            return plat

        # 4. Check disk mountpoints or devices
        disks = telem.get("disks") or []
        if isinstance(disks, list):
            for d in disks:
                if not isinstance(d, dict):
                    continue
                dev = str(d.get("drive", "") or d.get("device", "") or d.get("mountpoint", "")).lower()
                if dev.startswith(("/", "/dev/")):
                    return "linux"
                if len(dev) >= 2 and dev[1] == ":" and dev[0].isalpha():
                    return "windows"

        # 5. Default fallback for PC Control host
        return "windows"

    def header_os_tag(self, telemetry: dict[str, Any] | None = None) -> str:
        """Return adaptive custom emoji tag for OS in the header."""
        if self.get_os_type(telemetry) == "linux":
            eid = ICONS.get("linux") or EMOJI_OS_LINUX
            return f'<tg-emoji emoji-id="{eid}">🐧</tg-emoji>'
        eid = ICONS.get("windows") or EMOJI_OS_WINDOWS
        return f'<tg-emoji emoji-id="{eid}">🪟</tg-emoji>'

    def _format_offline_dashboard(self, pc_state: Any) -> str:
        header = "⚪" if pc_state.state == "UNREACHABLE" else f'<tg-emoji emoji-id="{EMOJI_STATUS_INACTIVE}">🔴</tg-emoji>'
        last_telem_info = ""
        if self.latest_telemetry:
            ts = self.latest_telemetry.get("ts") or self.latest_telemetry.get("timestamp")
            if ts is not None and not isinstance(ts, bool):
                try:
                    ts_val = float(ts)
                    if math.isfinite(ts_val) and 0 <= ts_val <= 4_102_444_800:
                        diff = max(0, int(time.time() - ts_val))
                        last_telem_info = f"\n\n<i>Последняя телеметрия получена {format_duration(diff)} назад.</i>"
                except (TypeError, ValueError, OverflowError):
                    pass

        os_tag = self.header_os_tag()
        os_type = self.get_os_type()
        os_label = "Windows" if os_type == "windows" else ("Linux" if os_type == "linux" else "Система")
        return (
            f'{os_tag} <b>PC Control</b> — {header}\n'
            f"{os_label}: {html.escape(str(pc_state.label or ''))}\n\n"
            f"<i>{html.escape(str(pc_state.reason or ''))}</i>{last_telem_info}\n\n"
            f"<i>Агенты: System {html.escape(str(pc_state.system_status))} | "
            f"Desktop {html.escape(str(pc_state.desktop_status))} | "
            f"ESP {html.escape(str(pc_state.esp_status))}</i>"
        )

    _format_active_app_label = staticmethod(format_active_app_label)
    _format_disk_lines = staticmethod(format_disk_lines)

    def _build_telemetry_notes(self) -> str:
        telemetry_note = ""
        is_shutting_down = getattr(self, "is_shutting_down", None)
        shutting_down = is_shutting_down() if is_shutting_down else False
        age = self.telemetry_age()

        if shutting_down and (age is None or age > 10):
            telemetry_note = "\n\n<i>⏳ Выполняется выключение ПК...</i>"
        elif age is None:
            telemetry_note = "\n\n<i>⏳ Ожидаю получение первой телеметрии...</i>"
        elif age > 90:
            telemetry_note = f'\n\n<i><tg-emoji emoji-id="{EMOJI_STATUS_INACTIVE}">❌</tg-emoji> Телеметрия устарела ({format_duration(age)} назад).</i>'
        elif age > 30:
            telemetry_note = f"\n\n<i>⚠️ Данные задерживаются ({format_duration(age)} назад).</i>"

        esp_status = getattr(self.mqtt, "esp_status", None)
        if esp_status is None and hasattr(self.mqtt, "health"):
            esp_status = self.mqtt.health.get_status("esp")
        if esp_status in ("offline", "stale"):
            telemetry_note += (
                f'\n\n<i><tg-emoji emoji-id="{EMOJI_STATUS_WARNING}">🟡</tg-emoji> '
                f'<b>Модуль ESP8266 недоступен</b> — физическое управление питанием отключено.</i>'
            )
        return telemetry_note

    _format_media_line = staticmethod(format_media_line)

    def dashboard_text(self, media_state: Any = None) -> str:
        """Build the full dashboard from the nested schema emitted by agent.py."""
        pc_state = self.mqtt.health.evaluate_pc_state(telemetry_age=self.telemetry_age())
        if pc_state.state in ("UNREACHABLE", "SHUTDOWN_OBSERVED"):
            return self._format_offline_dashboard(pc_state)

        telemetry = self.latest_telemetry or {}
        raw_cpu, raw_gpu = telemetry.get("cpu"), telemetry.get("gpu")
        raw_mem, raw_disks = telemetry.get("memory"), telemetry.get("disks")
        cpu: dict[str, Any] = raw_cpu if isinstance(raw_cpu, dict) else {}
        gpu: dict[str, Any] = raw_gpu if isinstance(raw_gpu, dict) else {}
        memory: dict[str, Any] = raw_mem if isinstance(raw_mem, dict) else {}
        disks: list[Any] = raw_disks if isinstance(raw_disks, list) else []

        status_icon, session_duration = self._session_lines(telemetry)
        active_application, is_telegram_app = self._format_active_app_label(telemetry)

        active_emoji_id = telemetry.get("active_application_emoji_id")
        if not active_emoji_id and is_telegram_app:
            active_emoji_id = ICONS.get("app_telegram") or ICONS.get("telegram")
        app_emoji = f'<tg-emoji emoji-id="{html.escape(str(active_emoji_id or EMOJI_DEFAULT_APP), quote=True)}">🪟</tg-emoji>'

        resolved_media = getattr(self.mqtt, "last_media_state", None) or {} if media_state is None else media_state
        media_line = self._format_media_line(resolved_media)
        app_line = (
            f" ├ Открыт: {app_emoji} {active_application}\n{media_line}"
            if media_line
            else f" └ Открыт: {app_emoji} {active_application}\n"
        )

        cpu_text = f"{format_number(cpu.get('load_percent'), '%')} · {format_number(cpu.get('temp_c'), '°C')}"
        gpu_parts = [format_number(gpu.get("load_percent"), "%"), format_number(gpu.get("temp_c"), "°C")]
        if gpu.get("power_w") is not None:
            gpu_parts.append(format_number(gpu.get("power_w"), " Вт", 1))
        ram_text = (
            f"{format_number(memory.get('used_percent'), '%', 1)} · "
            f"{format_memory_gib(memory, 'used')} / {format_memory_gib(memory, 'total')}"
        )

        dur_str = f"  ({session_duration})" if session_duration and session_duration != "н/д" else ""
        return (
            f'{self.header_os_tag(telemetry)} <b>PC Control</b>\n\n'
            f'<b><tg-emoji emoji-id="{EMOJI_SECTION_SESSION}">👤</tg-emoji> Сессия</b>\n'
            f' ├ Статус: {status_icon}{dur_str}\n'
            f'{app_line}\n'
            f'<b><tg-emoji emoji-id="{EMOJI_SECTION_HARDWARE}">💻</tg-emoji> Железо</b>\n'
            f' ├ CPU: {cpu_text}\n'
            f' ├ GPU: {" · ".join(gpu_parts)}\n'
            f' └ RAM: {ram_text}\n\n'
            f'<b><tg-emoji emoji-id="{EMOJI_SECTION_DISKS}">📁</tg-emoji> Накопители</b>\n'
            + "\n".join(self._format_disk_lines(disks))
            + self._build_telemetry_notes()
        )
