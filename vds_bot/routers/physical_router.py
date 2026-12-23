#!/usr/bin/env python3
"""Physical Router: handles callbacks for hardware button password management and Morse unlock patterns."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from vds_bot.physical_button import PHYSICAL_TEST_TIMEOUT_SECONDS
from vds_bot.physical_ui import format_password_display

LOG = logging.getLogger("pc-control-bot.routers.physical")


def _require_esp_online(app: Any, callback_id: str) -> bool:
    if getattr(app.mqtt, "esp_status", None) == "online":
        return True
    app.ui.answer_callback(callback_id, "❌ Контроллер ESP8266 не в сети!", alert=True)
    return False


def _send_and_track_message(app: Any, pbtn: Any, chat_id: int, message_id: int, text: str, markup: Any) -> None:
    res = app.ui.send_message(chat_id, text, reply_markup=markup, message_id=message_id)
    if res and res.get("message_id"):
        with pbtn._lock:
            pbtn.active_message_id = res["message_id"]


def _edit_password_draft(
    app: Any,
    chat_id: int,
    message_id: int,
    callback_id: str,
    mutate_fn: Callable[[Any], None],
    *,
    answer_text: str | None = None,
) -> bool:
    pbtn = app.physical_btn
    if answer_text is None:
        app.ui.answer_callback(callback_id)
    else:
        app.ui.answer_callback(callback_id, answer_text)

    with pbtn._lock:
        cancel_esp_record = not getattr(pbtn, "password_draft_edited_in_bot", False)
        pbtn.password_draft_edited_in_bot = True
        mutate_fn(pbtn)
        text = pbtn.password_record_text()
        markup = pbtn.password_record_markup()

    if cancel_esp_record and getattr(app.mqtt, "esp_status", None) == "online":
        app.mqtt.publish_esp_action("CANCEL_PHYSICAL_RECORDING")
    _send_and_track_message(app, pbtn, chat_id, message_id, text, markup)
    return True


def _edit_unlock_draft(
    app: Any,
    chat_id: int,
    message_id: int,
    callback_id: str,
    mutate_fn: Callable[[Any], None],
) -> bool:
    pbtn = app.physical_btn
    with pbtn._lock:
        if not pbtn._is_timed_mode_active_locked("record_unlock_pattern", PHYSICAL_TEST_TIMEOUT_SECONDS):
            app.ui.answer_callback(callback_id, "⚠️ Сессия записи жеста истекла. Открой настройку заново.", alert=True)
            return True
        mutate_fn(pbtn)
        text = pbtn.unlock_builder_text()
        markup = pbtn.unlock_builder_markup()
    app.ui.answer_callback(callback_id)
    _send_and_track_message(app, pbtn, chat_id, message_id, text, markup)
    return True


def _handle_physical_menu(app: Any, chat_id: int, message_id: int, callback_id: str) -> bool:
    pbtn = app.physical_btn
    app.ui.answer_callback(callback_id)
    with pbtn._lock:
        cur_mode = getattr(pbtn, "mode", None)
        pbtn.mode = None
        pbtn.mode_started_at = 0.0
        pbtn.active_message_id = None
        pbtn.input_message_id = None
        if cur_mode == "record_password":
            pbtn.password_draft = []
            pbtn.password_draft_edited_in_bot = False
            pbtn.last_press_info = None
        text = pbtn.physical_control_text()
        markup = pbtn.physical_control_markup()
    stop_actions = {
        "test": "STOP_PHYSICAL_TEST",
        "record_password": "CANCEL_PHYSICAL_RECORDING",
        "record_unlock_pattern": "STOP_PHYSICAL_UNLOCK_RECORDING",
    }
    stop_action = stop_actions.get(cur_mode) if isinstance(cur_mode, str) else None
    if stop_action:
        app.mqtt.publish_esp_action(stop_action)
    app.ui.send_message(chat_id, text, reply_markup=markup, message_id=message_id)
    return True


def _handle_physical_test(app: Any, chat_id: int, message_id: int, callback_id: str) -> bool:
    if not _require_esp_online(app, callback_id):
        return True
    if not app.physical_btn.start_test_session(chat_id, message_id=message_id):
        app.ui.answer_callback(callback_id, "Не удалось запустить диагностику. MQTT недоступен.", alert=True)
        return True
    app.ui.answer_callback(callback_id, "Включаю диагностику...")
    return True


def _handle_record_begin(app: Any, chat_id: int, message_id: int, callback_id: str) -> bool:
    if not _require_esp_online(app, callback_id):
        return True
    if not app.physical_btn.start_password_record_session(chat_id, message_id=message_id):
        app.ui.answer_callback(callback_id, "❌ Не удалось отправить команду в ESP: MQTT недоступен.", alert=True)
        return True
    app.ui.answer_callback(callback_id, "Включаю запись...")
    return True


def _handle_record_save(app: Any, data: str, chat_id: int, message_id: int, callback_id: str) -> bool:
    token = data.split(":", 1)[1]
    if not _require_esp_online(app, callback_id):
        return True
    pbtn = app.physical_btn
    seq = pbtn.resolve_recorded_draft(token)
    if not isinstance(seq, str) or not (4 <= len(seq) <= 12 and all(ch in {"C", "H"} for ch in seq)):
        app.ui.answer_callback(callback_id, "⚠️ Черновик пароля устарел или некорректен.", alert=True)
        return True
    app.ui.answer_callback(callback_id, "Сохраняю...")
    with pbtn._lock:
        pbtn.mode = None
        pbtn.mode_started_at = 0.0
        pbtn.active_message_id = None
    pbtn.start_save_password(seq, chat_id, message_id=message_id)
    return True


def _handle_physical_save(app: Any, chat_id: int, message_id: int, callback_id: str) -> bool:
    if not _require_esp_online(app, callback_id):
        return True
    pbtn = app.physical_btn
    with pbtn._lock:
        seq = "".join(pbtn.password_draft)
        if len(seq) < 4:
            app.ui.answer_callback(callback_id, "⚠️ Минимум 4 нажатия для физического пароля.", alert=True)
            return True
        pbtn.mode = None
        pbtn.mode_started_at = 0.0
        pbtn.active_message_id = None
        pbtn.password_draft_edited_in_bot = False
    app.ui.answer_callback(callback_id, "Сохраняю...")
    pbtn.start_save_password(seq, chat_id, message_id=message_id)
    return True


def _handle_cancel_record(app: Any, chat_id: int, message_id: int, callback_id: str) -> bool:
    pbtn = app.physical_btn
    app.ui.answer_callback(callback_id, "Отменено")
    if getattr(app.mqtt, "esp_status", None) == "online":
        app.mqtt.publish_esp_action("CANCEL_PHYSICAL_RECORDING")
    with pbtn._lock:
        pbtn.mode = None
        pbtn.mode_started_at = 0.0
        pbtn.active_message_id = None
        pbtn.password_draft = []
        pbtn.password_draft_edited_in_bot = False
        pbtn.last_press_info = None
        text = pbtn.physical_control_text()
        markup = pbtn.physical_control_markup()
    app.ui.send_message(chat_id, text, reply_markup=markup, message_id=message_id)
    return True


def _handle_password_delete(app: Any, chat_id: int, message_id: int, callback_id: str) -> bool:
    if not _require_esp_online(app, callback_id):
        return True
    app.ui.answer_callback(callback_id)
    markup = {
        "inline_keyboard": [
            [{"text": "🗑 Да, удалить пароль", "style": "danger", "callback_data": "physical_password_delete_confirm"}],
            app.ui.templates.back_button("physical_button"),
        ]
    }
    app.ui.send_message(
        chat_id,
        "<b>⚠️ Удалить физический пароль из памяти ESP?</b>\n\nКнопка начнёт включать ПК одним нажатием без ввода пароля.",
        reply_markup=markup,
        message_id=message_id,
    )
    return True


def _handle_password_delete_confirm(app: Any, chat_id: int, message_id: int, callback_id: str) -> bool:
    if not _require_esp_online(app, callback_id):
        return True
    app.ui.answer_callback(callback_id, "Удаляю...")
    app.physical_btn.start_delete_password(chat_id, message_id=message_id)
    return True


def _handle_physical_unlock(app: Any, chat_id: int, message_id: int, callback_id: str) -> bool:
    if not _require_esp_online(app, callback_id):
        return True
    app.ui.answer_callback(callback_id, "Разблокирую...")
    app.physical_btn.start_unlock_input(chat_id, message_id=message_id)
    return True


def _handle_unlock_pattern_begin(app: Any, chat_id: int, message_id: int, callback_id: str) -> bool:
    if not _require_esp_online(app, callback_id):
        return True
    app.ui.answer_callback(callback_id, "Включаю режим записи...")
    app.physical_btn.start_unlock_pattern_session(chat_id, message_id=message_id)
    return True


def _handle_unlock_pat_save(app: Any, chat_id: int, message_id: int, callback_id: str) -> bool:
    pbtn = app.physical_btn
    with pbtn._lock:
        seq = "".join(pbtn.unlock_draft)
        if len(seq) < 2:
            app.ui.answer_callback(callback_id, "⚠️ Минимум 2 нажатия для жеста разблокировки.", alert=True)
            return True
        was_unlock_record = getattr(pbtn, "mode", None) == "record_unlock_pattern"
        pbtn.mode = None
        pbtn.mode_started_at = 0.0
        pbtn.active_message_id = None
        pbtn.saved_unlock_pattern = seq
        markup = pbtn.physical_control_markup()
        pat_disp = format_password_display(seq)
    app.ui.answer_callback(callback_id, "Сохраняю...")
    if was_unlock_record and getattr(app.mqtt, "esp_status", None) == "online":
        app.mqtt.publish_esp_action("STOP_PHYSICAL_UNLOCK_RECORDING")
    app.save_state()
    text = (
        f"<b>✅ Жест разблокировки сохранён!</b>\n\n<blockquote><b>{pat_disp}</b></blockquote>\n"
        "Теперь при вводе этой комбинации на кнопке (в течение 5 минут после морзе-включения) Windows автоматически разблокируется."
    )
    app.ui.send_message(chat_id, text, reply_markup=markup, message_id=message_id)
    return True


def _mutate_add_password_symbol(symbol: str) -> Callable[[Any], None]:
    def _mutate(pbtn: Any) -> None:
        if len(pbtn.password_draft) < 12:
            pbtn.password_draft.append(symbol)
            pbtn.last_press_info = "Введено в боте"

    return _mutate


def _mutate_pop_password_symbol(pbtn: Any) -> None:
    if pbtn.password_draft:
        pbtn.password_draft.pop()


def _mutate_clear_password(pbtn: Any) -> None:
    pbtn.password_draft = []
    pbtn.last_press_info = None


def _mutate_add_unlock_symbol(symbol: str) -> Callable[[Any], None]:
    def _mutate(pbtn: Any) -> None:
        if len(pbtn.unlock_draft) < 8:
            pbtn.unlock_draft.append(symbol)
            pbtn.last_press_info = "Введено в боте"

    return _mutate


def _mutate_pop_unlock_symbol(pbtn: Any) -> None:
    if pbtn.unlock_draft:
        pbtn.unlock_draft.pop()


def _mutate_reset_unlock_draft(pbtn: Any) -> None:
    pbtn.unlock_draft = ["C", "C"]
    pbtn.last_press_info = "Сброс"


_EXACT_HANDLERS: dict[str, Callable[[Any, int, int, str], bool]] = {
    "physical_button": _handle_physical_menu,
    "physical_test": _handle_physical_test,
    "physical_record_begin": _handle_record_begin,
    "physical_back": lambda app, cid, mid, cbid: _edit_password_draft(app, cid, mid, cbid, _mutate_pop_password_symbol),
    "physical_clear": lambda app, cid, mid, cbid: _edit_password_draft(app, cid, mid, cbid, _mutate_clear_password, answer_text="Очищено"),
    "physical_save": _handle_physical_save,
    "physical_cancel_record": _handle_cancel_record,
    "physical_password_delete": _handle_password_delete,
    "physical_password_delete_confirm": _handle_password_delete_confirm,
    "physical_unlock": _handle_physical_unlock,
    "physical_unlock_pattern_begin": _handle_unlock_pattern_begin,
    "unlock_pat_back": lambda app, cid, mid, cbid: _edit_unlock_draft(app, cid, mid, cbid, _mutate_pop_unlock_symbol),
    "unlock_pat_reset": lambda app, cid, mid, cbid: _edit_unlock_draft(app, cid, mid, cbid, _mutate_reset_unlock_draft),
    "unlock_pat_save": _handle_unlock_pat_save,
}


def route_physical_callback(app: Any, data: str, chat_id: int, message_id: int, callback_id: str) -> bool:
    """Handle physical button and Morse code pattern callback queries. Returns True if handled, False otherwise."""
    handler = _EXACT_HANDLERS.get(data)
    if handler is not None:
        return handler(app, chat_id, message_id, callback_id)

    if data.startswith("physical_record_save:"):
        return _handle_record_save(app, data, chat_id, message_id, callback_id)
    if data.startswith("physical_add:"):
        symbol = data.split(":", 1)[1]
        if symbol not in {"C", "H"}:
            app.ui.answer_callback(callback_id, "Некорректный символ", alert=True)
            return True
        return _edit_password_draft(app, chat_id, message_id, callback_id, _mutate_add_password_symbol(symbol))
    if data.startswith("unlock_pat_add:"):
        symbol = data.split(":", 1)[1]
        if symbol not in {"C", "H"}:
            app.ui.answer_callback(callback_id, "Некорректный символ", alert=True)
            return True
        return _edit_unlock_draft(app, chat_id, message_id, callback_id, _mutate_add_unlock_symbol(symbol))
    return False
