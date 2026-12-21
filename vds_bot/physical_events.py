"""ESP8266 physical button MQTT event handlers."""

from __future__ import annotations

import logging
import time
from typing import Any

from .physical_morse import (
    PHYSICAL_RECORD_TIMEOUT_SECONDS,
    PHYSICAL_TEST_TIMEOUT_SECONDS,
)
from .physical_ui import render_recorded_confirmation

LOG = logging.getLogger("pc-control-bot.physical_button")


def handle_unlock_gesture_triggered(mgr: Any, chat_id: int) -> None:
    with mgr._lock:
        eligible, reason = mgr.is_morse_unlock_eligible()
        if eligible:
            mgr.physical_morse_unlock_eligible = False
            mgr._gesture_tracker.last_unlock_gesture_at = time.time()

    if not eligible:
        LOG.info("Unlock gesture rejected: %s", reason)
        mgr.ui.send_message(chat_id, f"⚠️ <b>Морзе-разблокировка отклонена</b>\n\n{reason}")
        return

    if mgr.on_state_change_cb:
        mgr.on_state_change_cb()
    LOG.info("Unlock gesture validated! Triggering unlock flow.")
    if mgr.on_trigger_unlock_cb:
        mgr.on_trigger_unlock_cb(chat_id)
    else:
        mgr.ui.send_message(chat_id, "🔓 <b>Жест разблокировки принят!</b>")


def handle_unlock_and_workspace_gesture_triggered(mgr: Any, chat_id: int) -> None:
    with mgr._lock:
        recent_unlock = (time.time() - mgr._gesture_tracker.last_unlock_gesture_at <= 6.0)
        eligible, reason = mgr.is_morse_unlock_eligible()
        allowed = eligible or recent_unlock
        if allowed:
            mgr.physical_morse_unlock_eligible = False
            mgr._gesture_tracker.last_unlock_gesture_at = time.time()

    if not allowed:
        LOG.info("Unlock+Workspace gesture rejected: %s", reason)
        mgr.ui.send_message(chat_id, f"⚠️ <b>Морзе-разблокировка отклонена</b>\n\n{reason}")
        return

    if mgr.on_state_change_cb:
        mgr.on_state_change_cb()
    LOG.info("Unlock+Workspace gesture validated! Triggering combo flow.")
    if mgr.on_trigger_unlock_and_workspace_cb:
        mgr.on_trigger_unlock_and_workspace_cb(chat_id)
    else:
        mgr.ui.send_message(chat_id, "🚀 <b>Жест разблокировки + рабочий сетап принят!</b>")


def _update_interactive_mode(mgr: Any, cur_mode: str, symbol: str, kind: str, duration: int, chat_id: int) -> bool:
    if cur_mode == "test":
        with mgr._lock:
            mgr.input_entries.append(f"{kind.title()} {duration} ms")
            mgr.input_entries = mgr.input_entries[-12:]
            entries_snapshot = list(mgr.input_entries)
            target_msg_id = mgr.input_message_id or mgr.active_message_id
        if target_msg_id:
            text = "<b>🕹 Физическая кнопка — диагностика</b>\n\n" + "\n".join(entries_snapshot)
            markup = {"inline_keyboard": [mgr.ui.templates.back_button("physical_button")]}
            mgr._send_mode_card(chat_id, text, markup, target_msg_id, "test", update_input_id=True)
        return True

    if cur_mode == "record_password":
        with mgr._lock:
            if not mgr.active_message_id:
                return False
            if len(mgr.password_draft) < 12:
                mgr.password_draft.append(symbol)
            text = mgr.password_record_text()
            markup = mgr.password_record_markup()
            msg_id = mgr.active_message_id
        mgr._send_mode_card(chat_id, text, markup, msg_id, "record_password")
        return True

    if cur_mode == "record_unlock_pattern":
        with mgr._lock:
            if not mgr.active_message_id:
                return False
            if len(mgr.unlock_draft) < 8:
                mgr.unlock_draft.append(symbol)
            text = mgr.unlock_builder_text()
            markup = mgr.unlock_builder_markup()
            msg_id = mgr.active_message_id
        mgr._send_mode_card(chat_id, text, markup, msg_id, "record_unlock_pattern")
        return True

    return False


def handle_press_event(mgr: Any, event_data: dict[str, Any], chat_id: int, now: float) -> None:
    kind = "CLICK" if event_data.get("kind") == "click" else "HOLD"
    duration = event_data.get("duration_ms", 0)
    symbol = "C" if kind == "CLICK" else "H"
    mode_timeouts = {
        "test": PHYSICAL_TEST_TIMEOUT_SECONDS,
        "record_password": PHYSICAL_RECORD_TIMEOUT_SECONDS,
        "record_unlock_pattern": PHYSICAL_TEST_TIMEOUT_SECONDS,
    }
    with mgr._lock:
        mgr.last_press_info = f"{kind.title()} ({duration} ms)"
        cur_mode = mgr.mode
        active_interactive = (
            cur_mode in mode_timeouts
            and mgr._is_timed_mode_active_locked(cur_mode, mode_timeouts[cur_mode], now=now)
            and not (cur_mode == "record_password" and getattr(mgr, "password_draft_edited_in_bot", False))
        )

    if active_interactive and cur_mode is not None:
        if _update_interactive_mode(mgr, cur_mode, symbol, kind, duration, chat_id):
            return

    trigger_action = None
    state_changed = False
    with mgr._lock:
        within_combo = mgr._gesture_tracker.is_within_combo_window(now)
        if not mgr.physical_morse_unlock_eligible and not within_combo:
            return
        if mgr.physical_morse_unlock_eligible:
            eligible, _ = mgr.is_morse_unlock_eligible(now=now)
            if not eligible:
                mgr.physical_morse_unlock_eligible = False
                state_changed = True
                trigger_action = "ineligible"
        if trigger_action != "ineligible":
            unlock_pattern = mgr.saved_unlock_pattern or "CC"
            trigger_action = mgr._gesture_tracker.process_press(symbol, now, unlock_pattern)

    if state_changed and mgr.on_state_change_cb:
        mgr.on_state_change_cb()
    if trigger_action == "unlock_and_workspace":
        handle_unlock_and_workspace_gesture_triggered(mgr, chat_id)
    elif trigger_action == "unlock":
        handle_unlock_gesture_triggered(mgr, chat_id)


def handle_success_event(mgr: Any, chat_id: int, now: float) -> None:
    with mgr._lock:
        mgr.esp_locked = False
        mgr.last_physical_morse_success_at = now
        mgr.physical_morse_unlock_eligible = True
    if mgr.on_state_change_cb:
        mgr.on_state_change_cb()
    msg = (
        "✅ <b>Физический пароль принят — отправляю нажатие POWER.</b>\n\n"
        "<i>🔓 Морзе-разблокировка активна в течение 5 минут. Нажми жест на кнопке для разблокировки Windows.</i>"
    )
    mgr.ui.send_message(chat_id, msg, reply_markup=mgr.physical_control_markup())


def handle_timeout_event(mgr: Any, event_type: str, chat_id: int) -> None:
    if event_type == "test_timeout":
        with mgr._lock:
            if mgr.mode != "test":
                return
            target_msg_id = mgr.input_message_id or mgr.active_message_id
            mgr.mode = None
            mgr.mode_started_at = 0.0
            mgr.input_message_id = None
            mgr.active_message_id = None
            mgr.input_entries = []
            markup = mgr.physical_control_markup()
        text = "⌛ Диагностика физической кнопки завершена по таймауту (120 сек)."
    else:
        with mgr._lock:
            if mgr.mode != "record_unlock_pattern":
                return
            target_msg_id = mgr.active_message_id
            mgr.mode = None
            mgr.mode_started_at = 0.0
            mgr.active_message_id = None
            markup = mgr.physical_control_markup()
        text = "⌛ Сессия записи жеста разблокировки на ESP завершена по таймауту (120 сек)."
    mgr.ui.send_message(chat_id, text, reply_markup=markup, message_id=target_msg_id)


def handle_recorded_event(mgr: Any, event_data: dict[str, Any], chat_id: int) -> None:
    raw_seq = event_data.get("sequence")
    seq = raw_seq if isinstance(raw_seq, str) else ""
    with mgr._lock:
        if (
            getattr(mgr, "password_draft_edited_in_bot", False)
            or not mgr._is_timed_mode_active_locked("record_password", PHYSICAL_RECORD_TIMEOUT_SECONDS)
            or mgr.active_message_id is None
        ):
            LOG.info("Ignoring late physical 'recorded' event after recording session closed")
            return
        if seq:
            mgr.password_draft = list(seq)
        target_seq = "".join(mgr.password_draft) or seq
        mgr.mode = None
        mgr.mode_started_at = 0.0
        mgr.last_press_info = None
        msg_id = mgr.active_message_id or None
        mgr.active_message_id = None
    draft_token = mgr.store_recorded_draft(target_seq)
    text, markup = render_recorded_confirmation(mgr.ui, target_seq, draft_token)
    mgr.ui.send_message(chat_id, text, reply_markup=markup, message_id=msg_id)


def handle_failed_event(mgr: Any, event_data: dict[str, Any], chat_id: int, now: float) -> None:
    with mgr._lock:
        suppress = mgr._is_error_suppression_active_locked(now=now)
    if suppress:
        LOG.info("Suppressing ESP failed event caused by active diagnostic/record mode or recent unlock gesture, resetting ESP lock")
        mgr.mqtt.publish_esp_action("UNLOCK_PHYSICAL_INPUT")
        return

    raw_attempts = event_data.get("failed_attempts", 1)
    try:
        attempts = 1 if raw_attempts is None else int(raw_attempts)
    except (TypeError, ValueError):
        attempts = 1
    save_needed = False
    with mgr._lock:
        if attempts >= 3 or event_data.get("locked"):
            mgr.esp_locked = True
            save_needed = True
        locked_snapshot = mgr.esp_locked
    if save_needed and mgr.on_state_change_cb:
        mgr.on_state_change_cb()
    LOG.warning("Physical button wrong password attempt: %s/3 (locked=%s)", attempts, locked_snapshot)
    msg = f"❌ <b>Неверный пароль на физической кнопке</b> (попытка {attempts} из 3)."
    mgr.ui.send_message(chat_id, msg, reply_markup=mgr.physical_control_markup())


def handle_locked_or_record_error_event(mgr: Any, event_type: str, chat_id: int, now: float) -> None:
    if event_type == "locked":
        with mgr._lock:
            suppress = mgr._is_error_suppression_active_locked(now=now)
        if suppress:
            LOG.info("Suppressing ESP locked event caused by active diagnostic/record mode, resetting lock")
            mgr.mqtt.publish_esp_action("UNLOCK_PHYSICAL_INPUT")
            return
        with mgr._lock:
            mgr.esp_locked = True
        if mgr.on_state_change_cb:
            mgr.on_state_change_cb()
    else:
        with mgr._lock:
            if (
                getattr(mgr, "password_draft_edited_in_bot", False)
                or not mgr._is_timed_mode_active_locked("record_password", PHYSICAL_RECORD_TIMEOUT_SECONDS)
                or mgr.active_message_id is None
            ):
                LOG.info("Ignoring late physical %s event after recording session closed", event_type)
                return
            mgr.mode = None
            mgr.mode_started_at = 0.0
            mgr.active_message_id = None

    messages = {
        "locked": "🔒 <b>Физическая кнопка заблокирована</b> после 3 ошибок.",
        "record_too_short": "❌ Слишком короткая запись: нужно минимум 4 нажатия.",
        "record_timeout": "⌛ Запись пароля отменена: 60 секунд без завершения.",
    }
    markup = (
        {"inline_keyboard": [[{"text": "✅ Это я — разблокировать", "callback_data": "physical_unlock"}], mgr.ui.templates.back_button("physical_button")]}
        if event_type == "locked"
        else mgr.physical_control_markup()
    )
    mgr.ui.send_message(chat_id, messages.get(event_type, event_type), reply_markup=markup)
