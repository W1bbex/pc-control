#!/usr/bin/env python3
"""Telegram getUpdates HTTP polling helper with rate-limit and conflict backoff."""

from __future__ import annotations

import logging
import math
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
        params = payload.get("parameters") if isinstance(payload, dict) else None
        retry_val = params.get("retry_after") if isinstance(params, dict) else None
        if retry_val is None and headers is not None and hasattr(headers, "get"):
            retry_val = headers.get("Retry-After")
        if retry_val is not None and not isinstance(retry_val, bool):
            parsed = float(retry_val)
            if math.isfinite(parsed):
                return min(max(parsed, 1.0), 300.0)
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
    raw = float(seconds)
    remaining = min(max(0.0, raw), 300.0) if math.isfinite(raw) else 5.0
    if remaining <= 10.0:
        if remaining > 0.0 and is_running():
            sleep_fn(remaining)
        return
    while remaining > 0.0 and is_running():
        chunk = min(slice_seconds, remaining)
        sleep_fn(chunk)
        remaining -= chunk


def _dispatch_updates_batch(
    raw_updates: Any,
    *,
    is_running: Callable[[], bool],
    on_update: Callable[[dict[str, Any]], None],
    on_offset: Callable[[int], None],
) -> None:
    if not isinstance(raw_updates, list):
        LOG.warning("Telegram getUpdates returned non-list result: %s", type(raw_updates).__name__)
        return
    for update in raw_updates:
        if not is_running():
            break
        if not isinstance(update, dict):
            LOG.warning("Skipping non-dict Telegram update: %s", type(update).__name__)
            continue
        raw_id = update.get("update_id")
        if type(raw_id) is not int:
            LOG.warning("Skipping Telegram update with invalid update_id: %r", raw_id)
            continue
        on_update(update)
        on_offset(raw_id + 1)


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
        if not isinstance(data, dict):
            LOG.warning("Telegram getUpdates returned non-dict JSON: %s", type(data).__name__)
            _sleep_interruptible(2.0, sleep_fn, is_running)
            return
        if not data.get("ok"):
            if data.get("error_code") == 429:
                retry_after = _extract_retry_after(data, headers=getattr(res, "headers", None))
                LOG.warning("Telegram API 429; sleeping %.1fs", retry_after)
                _sleep_interruptible(retry_after, sleep_fn, is_running)
            else:
                _sleep_interruptible(2.0, sleep_fn, is_running)
            return

        _dispatch_updates_batch(
            data.get("result"),
            is_running=is_running,
            on_update=on_update,
            on_offset=on_offset,
        )
    except Exception as err:
        LOG.error("Telegram polling error: %s", sanitize_error(err))
        sleep_fn(3)
