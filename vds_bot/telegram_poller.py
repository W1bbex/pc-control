#!/usr/bin/env python3
"""Telegram getUpdates HTTP polling helper with rate-limit and conflict backoff."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

LOG = logging.getLogger("pc-control-bot.poller")

ALLOWED_UPDATES = [
    "message",
    "callback_query",
    "business_connection",
    "business_message",
    "edited_business_message",
]

BOT_COMMANDS_SPEC = [
    {"command": "menu", "description": "🖥 Главное меню"},
    {"command": "player", "description": "🎵 Музыкальный плеер"},
    {"command": "fix_ag", "description": "🌐 Сменить VPN и перезапустить Antigravity"},
    {"command": "stealth", "description": "🕶️ Режим скрытности (Blackout)"},
    {"command": "activity", "description": "📊 Активность за день"},
    {"command": "antigravity", "description": "🔮 Профили Antigravity"},
    {"command": "esc", "description": "⚡ Нажатие Escape (1..20x)"},
    {"command": "console", "description": "💻 Консоль Windows"},
    {"command": "cmd", "description": "💻 Командная строка CMD"},
    {"command": "ps", "description": "⚡ Скрипт PowerShell"},
    {"command": "shutdown", "description": "🛑 Выключение ПК"},
    {"command": "start", "description": "🔄 Запуск и меню бота"},
]


def _extract_retry_after(payload: Any, default: float = 5.0, headers: Any = None) -> float:
    try:
        retry_val = (payload.get("parameters") or {}).get("retry_after") if isinstance(payload, dict) else None
        if retry_val is None and headers is not None and hasattr(headers, "get"):
            retry_val = headers.get("Retry-After")
        if retry_val is not None:
            return max(float(retry_val), 1.0)
    except (AttributeError, TypeError, ValueError):
        pass
    return default


def _sleep_interruptible(
    seconds: float,
    sleep_fn: Callable[[float], None],
    is_running: Callable[[], bool],
    *,
    slice_seconds: float = 1.0,
) -> None:
    remaining = max(0.0, float(seconds))
    if remaining <= 10.0:
        if remaining > 0.0 and is_running():
            sleep_fn(seconds)
        return
    while remaining > 0.0 and is_running():
        chunk = min(slice_seconds, remaining)
        sleep_fn(chunk)
        remaining -= chunk


def poll_telegram_updates(
    polling_session: Any,
    token: str,
    offset: int,
    *,
    is_running: Callable[[], bool],
    on_update: Callable[[dict[str, Any]], None],
    on_offset: Callable[[int], None],
    sleep_fn: Callable[[float], None],
    sanitize_error: Callable[[Exception], str],
) -> None:
    url = f"https://api.telegram.org/bot{token}/getUpdates"
    payload = {
        "offset": offset,
        "timeout": 20,
        "allowed_updates": ALLOWED_UPDATES,
    }
    try:
        res = polling_session.post(url, json=payload, timeout=25)
        if res.status_code == 429:
            try:
                body = res.json()
            except ValueError:
                body = {}
            retry_after = _extract_retry_after(body, headers=getattr(res, "headers", None))
            LOG.warning("Telegram getUpdates rate-limited (429); sleeping %.1fs", retry_after)
            _sleep_interruptible(retry_after, sleep_fn, is_running)
            return
        if res.status_code == 409:
            LOG.error("Telegram getUpdates 409 Conflict (another poller active); backing off 5s")
            _sleep_interruptible(5.0, sleep_fn, is_running)
            return
        if res.status_code != 200:
            _sleep_interruptible(2.0, sleep_fn, is_running)
            return

        data = res.json()
        if not data.get("ok"):
            if data.get("error_code") == 429:
                retry_after = _extract_retry_after(data, headers=getattr(res, "headers", None))
                LOG.warning("Telegram API 429; sleeping %.1fs", retry_after)
                _sleep_interruptible(retry_after, sleep_fn, is_running)
            else:
                _sleep_interruptible(2.0, sleep_fn, is_running)
            return

        for update in data.get("result", []):
            if not is_running():
                break
            next_offset = int(update["update_id"]) + 1
            on_update(update)
            on_offset(next_offset)
    except Exception as err:
        LOG.error("Telegram polling error: %s", sanitize_error(err))
        sleep_fn(3)
