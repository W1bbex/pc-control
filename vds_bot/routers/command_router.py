#!/usr/bin/env python3
"""Command Router: parses and executes slash-commands and text messages."""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from vds_bot.action_helpers import (
    apply_led_power,
    apply_led_preset,
    apply_stealth_state,
)
from vds_bot.bot_state import get_app_state_lock
from vds_bot.card_ownership import navigate_card
from vds_bot.pending_activity import (
    cancel_pending_activity,
    register_pending_activity,
)
from vds_bot.tz import MOSCOW

LOG = logging.getLogger("pc-control-bot.routers.command")


def _handle_player_command(app: Any, chat_id: int, incoming_msg_id: Any = None) -> None:
    if incoming_msg_id:
        try:
            app.ui.delete_message(chat_id, incoming_msg_id)
        except Exception as exc:
            LOG.debug("Failed to delete incoming player command message %s: %s", incoming_msg_id, exc)
    media_state = app.player_state.latest_media or getattr(app.mqtt, "last_media_state", {})
    app.player.send_player_card(chat_id, media_state, business_connection_id=None)
    app.mqtt.send_media_command("refresh")


def _get_allowed_user_id(app: Any) -> int:
    val = getattr(app, "allowed_user_id", None)
    if val is not None:
        return int(val)
    return 0


def _matches_cmd(cmd_head: str, aliases: tuple[str, ...], slash_name: str) -> bool:
    return cmd_head in aliases or cmd_head.startswith(f"/{slash_name}@")


def _handle_group_message(app: Any, chat_id: int, from_id: Any, text: str, message_id: Any) -> None:
    allowed_id = _get_allowed_user_id(app)
    if from_id != allowed_id:
        return
    cmd_token = text.lower().split(None, 1)[0] if text else ""
    if _matches_cmd(cmd_token, ("/player", "плеер"), "player"):
        _handle_player_command(app, chat_id, message_id)


def _handle_main_menu(app: Any, chat_id: int) -> None:
    with get_app_state_lock(app):
        app.shutdown.awaiting_time_chat_id = None
        app.console_state.active_chat_id = None
    res = app.ui.send_message(
        chat_id,
        app.monitoring.dashboard_text(app.player_state.latest_media or getattr(app.mqtt, "last_media_state", {})),
        reply_markup=app._main_menu_markup(),
    )
    if res and isinstance(res, dict) and "message_id" in res:
        with get_app_state_lock(app):
            navigate_card(app, "main", chat_id=chat_id, message_id=res["message_id"], set_main_menu_id=True)
        app.save_state()


def _handle_console_open(app: Any, chat_id: int) -> None:
    with get_app_state_lock(app):
        app.shutdown.awaiting_time_chat_id = None
        app.console_state.active_chat_id = chat_id
        navigate_card(app, "console", chat_id=chat_id)
    text_card = app.ui.templates.console_card_text(target=app.console_state.target, shell=app.console_state.shell)
    markup = app.ui.templates.console_menu_markup(target=app.console_state.target, shell=app.console_state.shell)
    app.ui.send_message(chat_id, text_card, reply_markup=markup)


def _handle_console_exit(app: Any, chat_id: int) -> bool:
    with get_app_state_lock(app):
        is_console_chat = app.console_state.active_chat_id == chat_id
        if is_console_chat:
            app.console_state.active_chat_id = None
            navigate_card(app, "main", chat_id=chat_id)
    if not is_console_chat:
        return False
    res = app.ui.send_message(chat_id, "🚪 <b>Консоль закрыта.</b>", reply_markup=app._main_menu_markup())
    if res and isinstance(res, dict) and "message_id" in res:
        with get_app_state_lock(app):
            navigate_card(app, "main", chat_id=chat_id, message_id=res["message_id"], set_main_menu_id=True)
    app.save_state()
    return True


def _handle_shell_command(app: Any, chat_id: int, text: str, shell: str, usage_hint: str) -> None:
    app.shutdown.awaiting_time_chat_id = None
    parts = text.split(None, 1)
    if len(parts) > 1 and parts[1].strip():
        app.console.execute_console_command(chat_id, parts[1].strip(), target=app.console_state.target, shell=shell)
    else:
        app.ui.send_message(chat_id, usage_hint)


def _handle_esc_command(app: Any, chat_id: int, cmd_parts: list[str]) -> None:
    app.shutdown.awaiting_time_chat_id = None
    count = 1
    if len(cmd_parts) > 1:
        raw_count = cmd_parts[1]
        if not (raw_count.isascii() and raw_count.isdigit()):
            app.ui.send_message(chat_id, "Укажите целое число от 1 до 20, например: <code>/esc 3</code>")
            return
        count = max(1, min(int(raw_count), 20))
    if getattr(app.mqtt, "desktop_status", None) != "online":
        app.ui.send_message(chat_id, "Desktop-агент не в сети. Невозможно отправить нажатие <b>ESC</b>.")
        return
    cmd_id = app.mqtt.publish_desktop_action("press_esc", {"count": count})
    if not cmd_id:
        app.ui.send_message(chat_id, "Не удалось отправить нажатие <b>ESC</b>: MQTT недоступен.")
        return
    app.ui.send_message(chat_id, f"Отправлено нажатие <b>ESC</b> ({count}x) на ПК.")


def _handle_stealth_command(app: Any, chat_id: int, cmd_parts: list[str]) -> None:
    app.shutdown.awaiting_time_chat_id = None
    subcmd = cmd_parts[1] if len(cmd_parts) > 1 else ""
    if subcmd in ("on", "1", "вкл", "включить"):
        apply_stealth_state(app, chat_id, "on", is_command=True)
    elif subcmd in ("off", "0", "выкл", "отключить"):
        apply_stealth_state(app, chat_id, "off", is_command=True)
    else:
        apply_stealth_state(app, chat_id, "status", is_command=True)


def _parse_schedule_time(time_text: str) -> datetime | None:
    try:
        hour_text, minute_text = time_text.split(":", 1)
        hour, minute = int(hour_text), int(minute_text)
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            return None
    except (ValueError, TypeError):
        return None
    now = datetime.now(MOSCOW)
    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    return target + timedelta(days=1) if target <= now else target


def _handle_shutdown_commands(app: Any, chat_id: int, text: str, lower_text: str) -> bool:
    time_text = text.strip()
    if app.shutdown.awaiting_time_chat_id == chat_id:
        lower_txt = time_text.lower()
        if lower_txt in ("/cancel", "отмена", "назад", "cancel"):
            app.shutdown.awaiting_time_chat_id = None
            app.ui.send_message(chat_id, "Ввод времени отменён.", reply_markup=app._main_menu_markup())
            return True
        if lower_txt.startswith("/") and not lower_txt.startswith("/shutdown"):
            app.shutdown.awaiting_time_chat_id = None

    if lower_text == "/shutdown":
        app.shutdown.awaiting_time_chat_id = None
        app.ui.send_message(
            chat_id,
            "<b>Выключение ПК</b>\n\nВыключить сейчас или запланировать по московскому времени?",
            reply_markup=app.ui.templates.shutdown_menu_markup(app.shutdown.scheduled_ts),
        )
        return True

    has_shutdown_arg = text.lower().startswith("/shutdown ")
    if has_shutdown_arg:
        time_text = text.split(None, 1)[1].strip()

    if app.shutdown.awaiting_time_chat_id != chat_id and not has_shutdown_arg:
        return False

    target = _parse_schedule_time(time_text)
    if target is None:
        app.ui.send_message(chat_id, "❌ Введи время как <code>HH:MM</code>, например <code>23:45</code> (или напиши «отмена»).")
        return True
    with get_app_state_lock(app):
        app.shutdown.awaiting_time_chat_id = None
        app.console_state.active_chat_id = None
    app.scheduler.show_shutdown_schedule_confirmation(chat_id, target)
    return True


def _handle_activity_command(app: Any, chat_id: int) -> None:
    app.shutdown.awaiting_time_chat_id = None
    if getattr(app.mqtt, "desktop_status", None) != "online":
        app.ui.send_message(
            chat_id,
            "⚠️ <b>Desktop-агент не в сети</b>\nСтатистика активности недоступна при выключенном ПК.",
        )
        return
    moscow_now = datetime.now(MOSCOW)
    day_start = moscow_now.replace(hour=0, minute=0, second=0, microsecond=0)
    day_end = day_start + timedelta(days=1)
    today_str = day_start.strftime("%Y-%m-%d")
    req_id = f"act-{uuid.uuid4().hex[:12]}"
    res = app.ui.send_message(chat_id, f"📊 Запрашиваю статистику за {today_str}...")
    msg_id = res["message_id"] if res and isinstance(res, dict) and "message_id" in res else None
    app_lock = get_app_state_lock(app)
    with app_lock:
        register_pending_activity(app, req_id, chat_id, msg_id, time.time())
    sent = app.mqtt.query_activity(
        "summary",
        today_str,
        request_id=req_id,
        day_start_ts=day_start.timestamp(),
        day_end_ts=day_end.timestamp(),
    )
    if not sent:
        with app_lock:
            cancel_pending_activity(app, req_id)
        app.ui.send_message(
            chat_id,
            "❌ <b>Не удалось запросить активность:</b> MQTT недоступен.",
            message_id=msg_id,
        )


def _handle_led_preset_command(app: Any, chat_id: int, lower_text: str) -> None:
    app.shutdown.awaiting_time_chat_id = None
    if getattr(app.mqtt, "esp_status", None) != "online":
        app.ui.send_message(chat_id, "❌ Модуль управления кулером (ESP8266) не в сети!")
        return
    parts = lower_text.split(None, 1)
    arg = parts[1].strip() if len(parts) > 1 else ""
    applied = apply_led_preset(app, arg)
    if applied:
        rgb, name, _ = applied
        app.ui.send_message(chat_id, f"💡 Выбран оттенок #{arg}: {name} (<code>{rgb}</code>)")
    else:
        app.ui.send_message(chat_id, "Не удалось применить оттенок подсветки. Проверь название или соединение MQTT.")


def _handle_led_power_command(app: Any, chat_id: int, enabled: bool) -> None:
    app.shutdown.awaiting_time_chat_id = None
    if getattr(app.mqtt, "esp_status", None) != "online":
        app.ui.send_message(chat_id, "❌ Модуль управления кулером (ESP8266) не в сети!")
        return
    if apply_led_power(app, enabled):
        msg = "💡 Подсветка кулера включена" if enabled else "🌑 Подсветка кулера выключена"
    else:
        msg = "❌ Не удалось отправить команду: MQTT недоступен."
    app.ui.send_message(chat_id, msg)


_EXACT_COMMANDS: dict[str, Callable[[Any, int], None]] = {
    "/start": _handle_main_menu,
    "/menu": _handle_main_menu,
    "меню": _handle_main_menu,
    "меню пк": _handle_main_menu,
    "/console": _handle_console_open,
    "консоль": _handle_console_open,
    "/led_on": lambda app, cid: _handle_led_power_command(app, cid, True),
    "включить подсветку": lambda app, cid: _handle_led_power_command(app, cid, True),
    "/led_off": lambda app, cid: _handle_led_power_command(app, cid, False),
    "выключить подсветку": lambda app, cid: _handle_led_power_command(app, cid, False),
}


def _dispatch_head_commands(app: Any, chat_id: int, text: str, cmd_head: str, cmd_parts: list[str], message_id: Any) -> bool:
    if _matches_cmd(cmd_head, ("/cmd",), "cmd"):
        _handle_shell_command(app, chat_id, text, "cmd", "ℹ️ Использование: <code>/cmd &lt;команда&gt;</code>\nНапример: <code>/cmd dir C:\\</code>")
        return True
    if _matches_cmd(cmd_head, ("/ps",), "ps"):
        _handle_shell_command(app, chat_id, text, "powershell", "ℹ️ Использование: <code>/ps &lt;команда&gt;</code>\nНапример: <code>/ps Get-Process</code>")
        return True
    if _matches_cmd(cmd_head, ("/esc", "esc"), "esc"):
        _handle_esc_command(app, chat_id, cmd_parts)
        return True
    if _matches_cmd(cmd_head, ("/stealth", "скрытность"), "stealth"):
        _handle_stealth_command(app, chat_id, cmd_parts)
        return True
    return False


def _dispatch_secondary_commands(app: Any, chat_id: int, lower_text: str, cmd_head: str, message_id: Any) -> bool:
    if _matches_cmd(cmd_head, ("/player", "плеер"), "player"):
        app.shutdown.awaiting_time_chat_id = None
        _handle_player_command(app, chat_id, message_id)
        return True
    if _matches_cmd(cmd_head, ("/activity", "активность"), "activity"):
        _handle_activity_command(app, chat_id)
        return True
    if lower_text.startswith(("/led ", "подсветка ")):
        _handle_led_preset_command(app, chat_id, lower_text)
        return True
    return False


def _route_private_message(app: Any, chat_id: int, text: str, message_id: Any) -> None:
    from .antigravity_router import route_antigravity_command

    if route_antigravity_command(app, chat_id, text):
        app.shutdown.awaiting_time_chat_id = None
        return

    lower_text = text.lower().strip()
    exact_handler = _EXACT_COMMANDS.get(lower_text)
    if exact_handler is not None:
        exact_handler(app, chat_id)
        return

    if lower_text in {"/exit", "выход"} and _handle_console_exit(app, chat_id):
        return

    cmd_parts = lower_text.split()
    cmd_head = cmd_parts[0] if cmd_parts else ""
    if _dispatch_head_commands(app, chat_id, text, cmd_head, cmd_parts, message_id):
        return
    if _handle_shutdown_commands(app, chat_id, text, lower_text):
        return
    if _dispatch_secondary_commands(app, chat_id, lower_text, cmd_head, message_id):
        return

    if app.console_state.active_chat_id == chat_id and not text.startswith("/"):
        app.console.execute_console_command(chat_id, text, target=app.console_state.target, shell=app.console_state.shell)


def route_message(app: Any, message: dict[str, Any]) -> None:
    """Handle incoming Telegram text message or slash command."""
    chat = message.get("chat")
    if not isinstance(chat, dict):
        return
    chat_id = chat.get("id")
    allowed_id = _get_allowed_user_id(app)
    if not chat_id or not allowed_id:
        return

    text = (message.get("text") or "").strip()
    if chat.get("type", "private") != "private":
        from_id = message.get("from", {}).get("id") if isinstance(message.get("from"), dict) else None
        _handle_group_message(app, chat_id, from_id, text, message.get("message_id"))
        return

    if chat_id != allowed_id:
        app.ui.send_message(chat_id, "Доступ запрещён.")
        return

    _route_private_message(app, chat_id, text, message.get("message_id"))
