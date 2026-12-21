#!/usr/bin/env python3
"""Pure HTML and metric formatting helpers for MonitoringManager dashboards."""

from __future__ import annotations

import html
import json
import logging
import math
import re
from pathlib import Path
from typing import Any

LOG = logging.getLogger("pc-control-bot.monitoring_format")


def _load_icons() -> dict[str, Any]:
    for p in (
        Path(__file__).resolve().parent / "resources" / "icons.json",
        Path(__file__).resolve().parent.parent / "resources" / "icons.json",
    ):
        if p.exists():
            try:
                with open(p, encoding="utf-8") as f:
                    data = json.load(f)
                    return data if isinstance(data, dict) else {}
            except (OSError, json.JSONDecodeError, ValueError) as exc:
                LOG.debug("Could not load emoji icons from %s: %s", p, exc)
    return {}


ICONS: dict[str, Any] = _load_icons()

EMOJI_HEADER_PC = ICONS.get("pc", "5330499003580721030")
EMOJI_OS_WINDOWS = ICONS.get("windows", "5332280534540264957")
EMOJI_OS_LINUX = ICONS.get("linux", "5332695978136874502")
EMOJI_SECTION_SESSION = ICONS.get("user", "5330478284658488376")
EMOJI_STATUS_ACTIVE = ICONS.get("status_active", "5345809221961167372")
EMOJI_STATUS_INACTIVE = ICONS.get("status_inactive", "5345825096160291312")
EMOJI_STATUS_WARNING = ICONS.get("status_warning") or ICONS.get("pulse_yellow", "5359432244043754958")
EMOJI_DEFAULT_APP = ICONS.get("apps", "5346196795514989290")
EMOJI_PLAYER_PLAY = ICONS.get("play", "5330015871299527534")
EMOJI_PLAYER_PAUSE = ICONS.get("pause", "5330570905628222348")
EMOJI_PLAYER_HEART = ICONS.get("tag_heart_liked", ICONS.get("heart", "5346267379007530615"))
EMOJI_SECTION_HARDWARE = ICONS.get("hardware") or ICONS.get("cpu", "5348117861372044294")
EMOJI_SECTION_DISKS = ICONS.get("folder", "5330394360997517972")


def format_duration(seconds: Any) -> str:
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


def format_number(value: Any, suffix: str = "", digits: int = 0) -> str:
    if value is None or isinstance(value, bool):
        return "н/д"
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return "н/д"
    if not math.isfinite(number):
        return "н/д"
    return f"{number:.{digits}f}{suffix}" if digits else f"{round(number)}{suffix}"


def format_memory_gib(memory: dict[str, Any], field: str) -> str:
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


def format_active_app_label(telemetry: dict[str, Any]) -> tuple[str, bool]:
    active_app_raw = telemetry.get("active_application")
    active_title = telemetry.get("active_window_title")
    telegram_clients = ("telegram", "ayugram", "kotatogram", "64gram", "unigram")
    is_telegram_app = any(client in str(active_app_raw).lower() for client in telegram_clients)
    if not active_app_raw:
        return "Рабочий стол", is_telegram_app
    if is_telegram_app and active_title:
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


def format_disk_lines(disks: list[Any]) -> list[str]:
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


def format_media_line(media_state: Any) -> str:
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
