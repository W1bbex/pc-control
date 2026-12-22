#!/usr/bin/env python3
"""Shutdown scheduling and emergency ESP FORCE_OFF callback handlers."""

from __future__ import annotations

import logging
import math
import time
import uuid
from datetime import datetime, timedelta
from typing import Any

from vds_bot.bot_state import get_app_state_lock
from vds_bot.card_ownership import navigate_card
from vds_bot.power_ui import emergency_power_off_confirm_markup
from vds_bot.tz import MOSCOW

LOG = logging.getLogger("pc-control-bot.routers.power")


def send_confirm_card(app: Any, chat_id: int, message_id: int, text: str, confirm_btn: dict[str, Any], cancel_target: str) -> None:
    markup = {
        "inline_keyboard": [
            [
                confirm_btn,
                {"text": "Отмена", "callback_data": cancel_target},
            ]
        ]
    }
    app.ui.send_message(chat_id, text, reply_markup=markup, message_id=message_id)


def next_command_id(mqtt: Any, prefix: str) -> str:
    gen = getattr(mqtt, "generate_command_id", None)
    if callable(gen):
        cand = gen(prefix)
        if isinstance(cand, str) and cand:
            return cand
    return f"{prefix}-{uuid.uuid4().hex}"


def set_power_flow_selecting_mode(app: Any, value: bool, *, require_msg_id: int | None = None) -> None:
    pf = getattr(app, "power_flow", None)
    if pf is None:
        return
    setter = getattr(pf, "set_selecting_mode", None)
    if callable(setter):
        setter(value, require_msg_id=require_msg_id)
    elif require_msg_id is None or (require_msg_id and getattr(pf, "message_id", None) == require_msg_id):
        pf.selecting_mode = value


def handle_shutdown_pc(app: Any, data: str, chat_id: int, message_id: int, callback_id: str) -> bool:
    with get_app_state_lock(app):
        navigate_card(app, "shutdown_menu", chat_id=chat_id, message_id=message_id)
        app.shutdown.awaiting_time_chat_id = None
    app.ui.answer_callback(callback_id)
    app.ui.send_message(
        chat_id,
        "<b>Выключение ПК</b>\n\nВыключить сейчас или запланировать по московскому времени?",
        reply_markup=app.ui.templates.shutdown_menu_markup(app.shutdown.scheduled_ts),
        message_id=message_id,
    )
    return True


def handle_shutdown_now(app: Any, data: str, chat_id: int, message_id: int, callback_id: str) -> bool:
    app.ui.answer_callback(callback_id)
    send_confirm_card(
        app,
        chat_id,
        message_id,
        "<b>🛑 Выключение ПК</b>\n\nВы уверены, что хотите выключить компьютер прямо сейчас?",
        confirm_btn={"text": "Да, выключить", "style": "danger", "callback_data": "shutdown_now_confirm"},
        cancel_target="shutdown_pc",
    )
    return True


def handle_shutdown_now_confirm(app: Any, data: str, chat_id: int, message_id: int, callback_id: str) -> bool:
    app.ui.answer_callback(callback_id)
    app.scheduler.request_shutdown(chat_id, source="manual", message_id=message_id)
    return True


def handle_shutdown_at_time(app: Any, data: str, chat_id: int, message_id: int, callback_id: str) -> bool:
    app.ui.answer_callback(callback_id)
    with get_app_state_lock(app):
        app.shutdown.awaiting_time_chat_id = chat_id
        app.console_state.active_chat_id = None
    app.ui.send_message(
        chat_id,
        "<b>Выключение по времени</b>\n\nОтправь время в формате <code>HH:MM</code>. Часовой пояс — Москва.\nНапример: <code>23:45</code>",
        reply_markup={"inline_keyboard": [app.ui.templates.back_button("shutdown_pc")]},
        message_id=message_id,
    )
    return True


def handle_shutdown_after(app: Any, data: str, chat_id: int, message_id: int, callback_id: str) -> bool:
    try:
        minutes = int(data.split(":", 1)[1])
    except ValueError:
        app.ui.answer_callback(callback_id, "Некорректный таймер", alert=True)
        return True
    if not (1 <= minutes <= 43200):
        app.ui.answer_callback(callback_id, "Некорректный таймер", alert=True)
        return True
    app.ui.answer_callback(callback_id)
    target = datetime.now(MOSCOW) + timedelta(minutes=minutes)
    app.scheduler.show_shutdown_schedule_confirmation(chat_id, target, message_id)
    return True


def handle_shutdown_schedule_confirm(app: Any, data: str, chat_id: int, message_id: int, callback_id: str) -> bool:
    try:
        target_ts = float(data.rsplit(":", 1)[1])
    except ValueError:
        app.ui.answer_callback(callback_id, "Некорректное время", alert=True)
        return True
    if not math.isfinite(target_ts):
        app.ui.answer_callback(callback_id, "Некорректное время", alert=True)
        return True
    saved = app.scheduler.set_shutdown_schedule(chat_id, target_ts, message_id)
    app.ui.answer_callback(
        callback_id,
        "Не удалось установить таймер" if saved is False else "Таймер установлен",
        alert=(saved is False),
    )
    return True


def handle_shutdown_schedule_cancel(app: Any, data: str, chat_id: int, message_id: int, callback_id: str) -> bool:
    with get_app_state_lock(app):
        had_schedule = app.shutdown.scheduled_ts is not None or app.shutdown.candidate_ts is not None
        already_dispatched = bool(not had_schedule and app.shutdown.pending_cmd_id)
        app.shutdown.scheduled_ts = None
        app.shutdown.candidate_ts = None
        app.shutdown.seq += 1
    if already_dispatched:
        app.ui.answer_callback(callback_id, "Таймер уже сработал, команда выключения отправлена", alert=True)
        app.ui.send_message(
            chat_id,
            "<b>⏳ Таймер уже сработал, команда выключения отправлена.</b>\n\nОтменить его через таймер больше нельзя.",
            reply_markup=app.ui.templates.shutdown_menu_markup(),
            message_id=message_id,
        )
        return True
    saved = app.save_state()
    if saved is False:
        app.ui.answer_callback(callback_id, "Таймер отменён, но state.json не сохранился", alert=True)
        app.ui.send_message(
            chat_id,
            "<b>⚠️ Таймер отменён в памяти, но не удалось сохранить state.json.</b>\n\n"
            "Пока бот работает, ПК не выключится, но после перезапуска бота старый таймер может восстановиться.",
            reply_markup=app.ui.templates.shutdown_menu_markup(),
            message_id=message_id,
        )
        return True
    app.ui.answer_callback(callback_id, "Таймер отменён")
    app.ui.send_message(
        chat_id,
        "<b>Таймер выключения отменён.</b>",
        reply_markup=app.ui.templates.shutdown_menu_markup(),
        message_id=message_id,
    )
    return True


def handle_emergency_power_off(app: Any, data: str, chat_id: int, message_id: int, callback_id: str) -> bool:
    if getattr(app.mqtt, "esp_status", None) != "online":
        app.ui.answer_callback(callback_id, "❌ Модуль питания (ESP8266) не в сети!", alert=True)
        return True

    set_power_flow_selecting_mode(app, True, require_msg_id=message_id)
    app.ui.answer_callback(callback_id)
    text = app.ui.templates.emergency_power_off_confirm_text()
    markup = emergency_power_off_confirm_markup()
    app.ui.send_message(chat_id, text, reply_markup=markup, message_id=message_id)
    return True


def handle_emergency_power_off_confirm(app: Any, data: str, chat_id: int, message_id: int, callback_id: str) -> bool:
    if getattr(app.mqtt, "esp_status", None) != "online":
        app.ui.answer_callback(callback_id, "❌ Модуль питания (ESP8266) не в сети!", alert=True)
        return True

    LOG.warning("Emergency power off triggered by chat_id=%s via ESP8266 FORCE_OFF", chat_id)

    cmd_id = next_command_id(app.mqtt, "esp")
    app_lock = get_app_state_lock(app)
    with app_lock:
        app.pending.force_off[cmd_id] = {
            "chat_id": chat_id,
            "message_id": message_id,
            "ts": time.time(),
        }

    sent_id = app.mqtt.publish_esp_action("FORCE_OFF", command_id=cmd_id)
    if not sent_id:
        with app_lock:
            app.pending.force_off.pop(cmd_id, None)
        app.ui.answer_callback(callback_id, "❌ Сбой отправки команды на ESP8266: MQTT недоступен", alert=True)
        return True

    app.ui.answer_callback(callback_id, "Отправляю аварийное выключение на ESP8266...")

    with app_lock:
        still_pending = cmd_id in app.pending.force_off

    if still_pending:
        text = (
            "<b>⏳ Аварийное выключение отправлено</b>\n\n"
            "Команда удержания кнопки питания (5 секунд) отправлена на ESP8266.\n"
            "Ожидаю подтверждения от контроллера..."
        )
        back_markup = {"inline_keyboard": [app.ui.templates.back_button("power_menu")]}
        app.ui.send_message(chat_id, text, reply_markup=back_markup, message_id=message_id)
    return True
