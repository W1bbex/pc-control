#!/usr/bin/env python3

"""Telemetry formatting, history and threshold alerts for the Telegram UI."""

import html
import logging
import math
import os
import queue
import threading
import time
from pathlib import Path

from .history import TelemetryHistory

HISTORY_DB_PATH = Path(os.environ.get("TELEMETRY_HISTORY_DB_PATH", "/var/lib/pc-control-bot/telemetry_history.db"))

LOG = logging.getLogger("pc-control-bot.monitoring")

def _load_icons():
    import json
    for p in [
        Path(__file__).resolve().parent / "resources" / "icons.json",
        Path(__file__).resolve().parent.parent / "resources" / "icons.json",
    ]:
        if p.exists():
            try:
                with open(p, "r", encoding="utf-8") as f:
                    return json.load(f)
            except (OSError, json.JSONDecodeError, ValueError) as exc:
                LOG.debug("Could not load emoji icons from %s: %s", p, exc)
    return {}

ICONS = _load_icons()

EMOJI_HEADER_PC = ICONS.get("pc", "5330499003580721030")        # 💻 PC Control
EMOJI_OS_WINDOWS = ICONS.get("windows", "5332280534540264957")    # 🪟 Windows OS
EMOJI_OS_LINUX = ICONS.get("linux", "5332695978136874502")        # 🐧 Linux OS
EMOJI_SECTION_SESSION = ICONS.get("user", "5330478284658488376")  # 👤 Сессия
EMOJI_STATUS_ACTIVE = ICONS.get("status_active", "5345809221961167372")    # 🟢 Зеленый пульсирующий круг
EMOJI_STATUS_INACTIVE = ICONS.get("status_inactive", "5345825096160291312")  # 🔴 Красный пульсирующий круг
EMOJI_STATUS_WARNING = ICONS.get("status_warning") or ICONS.get("pulse_yellow", "5359432244043754958")  # 🟡 Желтый пульсирующий круг
EMOJI_DEFAULT_APP = ICONS.get("apps", "5346196795514989290")      # 🪟 Windows Explorer / Window icon
EMOJI_PLAYER_PLAY = ICONS.get("play", "5330015871299527534")      # ▶️ Minimalist play
EMOJI_PLAYER_PAUSE = ICONS.get("pause", "5330570905628222348")     # ⏸️ Minimalist pause
EMOJI_PLAYER_HEART = ICONS.get("tag_heart_liked", ICONS.get("heart", "5346267379007530615"))     # ❤️ Heart liked
EMOJI_SECTION_HARDWARE = ICONS.get("hardware") or ICONS.get("cpu", "5348117861372044294") # 💻 Железо
EMOJI_SECTION_DISKS = ICONS.get("folder", "5330394360997517972")    # 📁 Накопители


def format_duration(seconds):
    if seconds is None or isinstance(seconds, bool):
        return "н/д"
    try:
        num = float(seconds)
        if not math.isfinite(num):
            return "н/д"
        seconds = max(0, int(num))
    except (TypeError, ValueError, OverflowError):
        return "н/д"
    days, seconds = divmod(seconds, 86400)
    hours, seconds = divmod(seconds, 3600)
    minutes, seconds = divmod(seconds, 60)
    parts = []
    if days:
        parts.append(f"{days} дн")
    if hours:
        parts.append(f"{hours} ч")
    if minutes:
        parts.append(f"{minutes} мин")
    if seconds or not parts:
        parts.append(f"{seconds} сек")
    return " ".join(parts)


def format_number(value, suffix="", digits=0):
    if value is None or isinstance(value, bool):
        return "н/д"
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return "н/д"
    if not math.isfinite(number):
        return "н/д"
    return f"{number:.{digits}f}{suffix}" if digits else f"{round(number)}{suffix}"


def _format_memory_gib(memory, field):
    size_bytes = memory.get(f"{field}_bytes")
    try:
        if size_bytes is None:
            raw_gb = memory.get(f"{field}_gb")
            if raw_gb is None or isinstance(raw_gb, bool):
                return "н/д"
            size_bytes = float(raw_gb) * 1_000_000_000
        elif isinstance(size_bytes, bool):
            return "н/д"
        return format_number(float(size_bytes) / 2**30, " ГиБ", 1)
    except (TypeError, ValueError, OverflowError):
        return "н/д"


_HISTORY_STOP = object()
_HISTORY_FLUSH = "__flush__"


class MonitoringManager:
    def __init__(self, telegram_ui, mqtt_gateway, history_db_path=None):
        del telegram_ui
        self.mqtt = mqtt_gateway
        db_path = history_db_path or HISTORY_DB_PATH
        self.history = TelemetryHistory(db_path)
        self.latest_telemetry = None
        self.latest_received_at = 0.0
        self.latest_desktop_at = 0.0
        self.alerts = {}
        self._history_queue = queue.Queue(maxsize=256)
        self._history_stop_event = threading.Event()
        self._history_thread_lock = threading.Lock()
        self._history_thread = None

    def _ensure_history_worker(self):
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

    def _history_worker_loop(self):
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

    def _enqueue_history_insert(self, telemetry_snapshot):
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

    def flush_history(self, timeout=2.0):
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

    def stop(self, timeout=2.0):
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

    def process_telemetry(self, telemetry_data):
        if not isinstance(telemetry_data, dict):
            return []

        now = time.time()
        if telemetry_data.get("_retained"):
            telemetry_data = {k: v for k, v in telemetry_data.items() if k != "_retained"}
            raw_ts = telemetry_data.get("ts", telemetry_data.get("timestamp"))
            if raw_ts is None or isinstance(raw_ts, bool):
                return []
            try:
                parsed_ts = float(raw_ts)
            except (TypeError, ValueError):
                return []
            if not math.isfinite(parsed_ts) or parsed_ts <= 0 or (now - parsed_ts) > 45.0 or (now - parsed_ts) < -600.0:
                return []
            received_at = min(now, parsed_ts)
        else:
            received_at = now

        mode = telemetry_data.get("agent_mode", "desktop")
        self.latest_received_at = received_at

        if mode == "desktop":
            self.latest_desktop_at = received_at
            self.latest_telemetry = telemetry_data
        elif mode == "system":
            # If desktop agent has sent rich telemetry recently (<20s), preserve desktop session and GUI fields
            if self.latest_telemetry and (received_at - getattr(self, "latest_desktop_at", 0.0)) < 20.0:
                merged = dict(self.latest_telemetry)
                for key in ("cpu", "gpu", "memory", "disks", "sensors", "network"):
                    if telemetry_data.get(key):
                        merged[key] = telemetry_data[key]
                if telemetry_data.get("uptime_seconds") is not None:
                    merged["uptime_seconds"] = telemetry_data["uptime_seconds"]
                merged["ts"] = telemetry_data.get("ts") or int(received_at)
                self.latest_telemetry = merged
            else:
                if (
                    isinstance(self.latest_telemetry, dict)
                    and "stealth_mode" in self.latest_telemetry
                    and "stealth_mode" not in telemetry_data
                ):
                    telemetry_data = {**telemetry_data, "stealth_mode": self.latest_telemetry["stealth_mode"]}
                self.latest_telemetry = telemetry_data
        else:
            self.latest_telemetry = telemetry_data

        self._enqueue_history_insert(dict(self.latest_telemetry) if isinstance(self.latest_telemetry, dict) else self.latest_telemetry)
        return self.check_alerts(self.latest_telemetry)

    def check_alerts(self, telemetry):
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

    def telemetry_age(self):
        if not self.latest_received_at:
            return None
        return max(0.0, time.time() - self.latest_received_at)

    def _session_lines(self, telemetry):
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

    def get_os_type(self, telemetry=None) -> str:
        """Detect operating system ('windows', 'linux', or 'unknown') from telemetry or environment."""
        telem = telemetry if telemetry is not None else (self.latest_telemetry or {})

        # 1. Explicit os / os_type / platform_system field
        explicit_os = telem.get("os") or telem.get("os_type") or telem.get("platform_system")
        if explicit_os:
            val = str(explicit_os).lower()
            if "win" in val:
                return "windows"
            if "linux" in val:
                return "linux"

        # 2. Check "windows" field in telemetry (agent.py and boot_agent.py emit "windows": platform.platform())
        win_field = telem.get("windows")
        if win_field:
            if isinstance(win_field, str) and ("win" in win_field.lower() or "10" in win_field or "11" in win_field):
                return "windows"
            elif bool(win_field):
                return "windows"

        # 3. Check "platform" field
        plat = telem.get("platform")
        if plat:
            val = str(plat).lower()
            if "win" in val:
                return "windows"
            if "linux" in val:
                return "linux"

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

    def header_os_tag(self, telemetry=None) -> str:
        """Return adaptive custom emoji tag for OS in the header."""
        os_type = self.get_os_type(telemetry)
        if os_type == "windows":
            eid = ICONS.get("windows") or EMOJI_OS_WINDOWS
            return f'<tg-emoji emoji-id="{eid}">🪟</tg-emoji>'
        elif os_type == "linux":
            eid = ICONS.get("linux") or EMOJI_OS_LINUX
            return f'<tg-emoji emoji-id="{eid}">🐧</tg-emoji>'
        else:
            eid = ICONS.get("pc") or EMOJI_HEADER_PC
            return f'<tg-emoji emoji-id="{eid}">💻</tg-emoji>'

    def _format_offline_dashboard(self, pc_state) -> str:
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

    @staticmethod
    def _format_active_app_label(telemetry) -> tuple[str, bool]:
        active_app_raw = telemetry.get("active_application")
        active_title = telemetry.get("active_window_title")
        telegram_clients = ("telegram", "ayugram", "kotatogram", "64gram", "unigram")
        is_telegram_app = any(client in str(active_app_raw).lower() for client in telegram_clients)
        if not active_app_raw:
            return "Рабочий стол", is_telegram_app
        if is_telegram_app and active_title:
            import re

            clean = active_title.strip()
            if "@" in clean or re.match(r"^\(\d+\)", clean):
                clean = re.sub(r"^\(\d+\)\s*", "", clean)
                clean = re.sub(r"\s+@\s+[^!]+!\s*\(\d+\)$", "", clean)
                clean = re.sub(r"\s+@\s+[^!]+!$", "", clean)
                raw_app_label = f"Telegram — {clean}" if clean else str(active_app_raw)
            elif clean.lower() in ("telegram", "ayugram"):
                raw_app_label = "Telegram"
            else:
                raw_app_label = str(active_app_raw)
        else:
            raw_app_label = str(active_app_raw)
        if len(raw_app_label) > 80:
            raw_app_label = raw_app_label[:77] + "..."
        return html.escape(raw_app_label), is_telegram_app

    @staticmethod
    def _format_disk_lines(disks) -> list[str]:
        disk_lines = []
        for disk in disks[:12]:
            if not isinstance(disk, dict):
                continue
            raw_drive = str(disk.get("drive") or "Диск")
            if len(raw_drive) > 24:
                raw_drive = raw_drive[:21] + "..."
            disk_lines.append(
                f" ├ [{html.escape(raw_drive)}] {format_number(disk.get('used_percent'), '%', 1)}"
                f" · свободно {format_number(disk.get('free_gb'), ' ГБ', 1)}"
            )
        if disk_lines:
            disk_lines[-1] = disk_lines[-1].replace(" ├", " └", 1)
            return disk_lines
        return [" └ Нет свежих данных"]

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

    @staticmethod
    def _format_media_line(media_state) -> str:
        if not (media_state and media_state.get("active") and media_state.get("title")):
            return ""
        raw_title = str(media_state.get("title") or "").strip()
        raw_artist = str(media_state.get("artist") or "").strip()
        raw_track = f"{raw_title} — {raw_artist}" if raw_artist else raw_title
        if len(raw_track) > 65:
            raw_track = raw_track[:62] + "..."

        icons = media_state.get("ui_icons") or {}
        play_eid = icons.get("tag_status_play") or EMOJI_PLAYER_PLAY
        pause_eid = icons.get("tag_status_pause") or EMOJI_PLAYER_PAUSE
        heart_eid = icons.get("tag_heart_liked") or EMOJI_PLAYER_HEART
        if heart_eid == "5330276670303674347":
            heart_eid = "5346267379007530615"
        unliked_eid = icons.get("tag_heart_unliked") or ICONS.get("heart_unliked", "5346165399304055198")
        if unliked_eid in ("5330276670303674347", "5346066056710498954", "5346025172916807121", "5348530607729190493"):
            unliked_eid = "5346165399304055198"

        status_symbol = (
            f'<tg-emoji emoji-id="{html.escape(str(play_eid), quote=True)}">▶️</tg-emoji>'
            if media_state.get("is_playing", False)
            else f'<tg-emoji emoji-id="{html.escape(str(pause_eid), quote=True)}">⏸️</tg-emoji>'
        )
        liked_icon = (
            f' <tg-emoji emoji-id="{html.escape(str(heart_eid), quote=True)}">❤️</tg-emoji>'
            if media_state.get("is_liked", False)
            else f' <tg-emoji emoji-id="{html.escape(str(unliked_eid), quote=True)}">💔</tg-emoji>'
        )
        return f" └ Музыка: {status_symbol} {html.escape(raw_track)}{liked_icon}\n"

    def dashboard_text(self, media_state=None):
        """Build the full dashboard from the nested schema emitted by agent.py."""
        pc_state = self.mqtt.health.evaluate_pc_state(telemetry_age=self.telemetry_age())
        if pc_state.state in ("UNREACHABLE", "SHUTDOWN_OBSERVED"):
            return self._format_offline_dashboard(pc_state)

        telemetry = self.latest_telemetry or {}
        cpu = telemetry.get("cpu") if isinstance(telemetry.get("cpu"), dict) else {}
        gpu = telemetry.get("gpu") if isinstance(telemetry.get("gpu"), dict) else {}
        memory = telemetry.get("memory") if isinstance(telemetry.get("memory"), dict) else {}
        disks = telemetry.get("disks") if isinstance(telemetry.get("disks"), list) else []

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
            f"{_format_memory_gib(memory, 'used')} / {_format_memory_gib(memory, 'total')}"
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
