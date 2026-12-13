#!/usr/bin/env python3
"""Telegram getUpdates HTTP polling helper with rate-limit and conflict backoff."""

from __future__ import annotations

import logging
from typing import Any, Callable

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


def _extract_retry_after(payload: Any, default: float = 5.0) -> float:
    try:
        retry_val = (payload.get("parameters") or {}).get("retry_after")
        if retry_val is not None:
            return min(max(float(retry_val), 1.0), 60.0)
    except (AttributeError, TypeError, ValueError):
        pass
    return default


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
            retry_after = _extract_retry_after(body)
            LOG.warning("Telegram getUpdates rate-limited (429); sleeping %.1fs", retry_after)
            sleep_fn(retry_after)
            return
        if res.status_code == 409:
            LOG.error("Telegram getUpdates 409 Conflict (another poller active); backing off 5s")
            sleep_fn(5)
            return
        if res.status_code != 200:
            sleep_fn(2)
            return

        data = res.json()
        if not data.get("ok"):
            if data.get("error_code") == 429:
                retry_after = _extract_retry_after(data)
                LOG.warning("Telegram API 429; sleeping %.1fs", retry_after)
                sleep_fn(retry_after)
            else:
                sleep_fn(2)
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
