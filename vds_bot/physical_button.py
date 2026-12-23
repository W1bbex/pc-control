#!/usr/bin/env python3

from __future__ import annotations

import logging
import threading
import time
import uuid
from typing import Any

from .physical_events import (
    handle_failed_event,
    handle_locked_or_record_error_event,
    handle_press_event,
    handle_recorded_event,
    handle_success_event,
    handle_timeout_event,
)
from .physical_morse import (
    PHYSICAL_RECORD_TIMEOUT_SECONDS,
    MorseGestureTracker,
    evaluate_morse_unlock_eligibility,
    is_timed_mode_expired,
    store_recorded_draft_token,
)
from .physical_morse import (
    PHYSICAL_TEST_TIMEOUT_SECONDS as PHYSICAL_TEST_TIMEOUT_SECONDS,
)
from .physical_ui import (
    render_password_record_markup,
    render_password_record_text,
    render_physical_control_markup,
    render_physical_control_text,
    render_unlock_builder_markup,
    render_unlock_builder_text,
)
from .telegram_delivery import send_message_with_callback

LOG = logging.getLogger("pc-control-bot.physical_button")


class PhysicalButtonManager:
    def __init__(self, telegram_ui: Any, mqtt_gateway: Any) -> None:
        self.ui = telegram_ui
        self.mqtt = mqtt_gateway
        self.saved_password: str | None = None
        self.saved_unlock_pattern = "CC"  # Default: 2 clicks ('C', 'C')
        self.password_draft: list[str] = []
        self.unlock_draft: list[str] = []
        self.input_entries: list[str] = []
        self.input_message_id: int | None = None
        self.pending_command_id: str | None = None
        self.pending_password_value: Any = None
        self.pending_action_kind = "save"
        self.pending_action_message_id: int | None = None

        self.mode: str | None = None  # None, "record_password", "record_unlock_pattern", "test"
        self.mode_started_at = 0.0
        self.active_message_id: int | None = None
        self.last_press_info: Any = None
        self.esp_locked = False
        self.pending_recorded_drafts: dict[str, str] = {}
        self.password_draft_edited_in_bot = False

        # Only active if unlocked/powered on via physical Morse password within 5 minutes.
        self.last_physical_morse_success_at: float | None = None
        self.physical_morse_unlock_eligible = False

        self._gesture_tracker = MorseGestureTracker()
        self.on_trigger_unlock_cb: Any = None
        self.on_trigger_unlock_and_workspace_cb: Any = None
        self.on_state_change_cb: Any = None
        self._lock = threading.RLock()

    def store_recorded_draft(self, seq: str) -> str:
        """Store a recorded password sequence behind an opaque callback token."""
        with self._lock:
            drafts = getattr(self, "pending_recorded_drafts", None)
            if not isinstance(drafts, dict):
                drafts = {}
                self.pending_recorded_drafts = drafts
            return store_recorded_draft_token(drafts, seq)

    def resolve_recorded_draft(self, token: str) -> str | None:
        """Return stored sequence for a callback token without exposing raw symbols in callback_data."""
        with self._lock:
            drafts = getattr(self, "pending_recorded_drafts", None)
            return drafts.get(token) if isinstance(drafts, dict) else None

    def _is_timed_mode_active_locked(self, target_mode: str, timeout_seconds: float, now: float | None = None) -> bool:
        if self.mode != target_mode:
            return False
        ts = time.time() if now is None else float(now)
        started_at = getattr(self, "mode_started_at", 0.0) or 0.0
        if is_timed_mode_expired(started_at, timeout_seconds, ts):
            LOG.info("Local physical button mode=%s expired after %.1fs; clearing stale mode", target_mode, ts - started_at)
            self.mode = None
            if target_mode == "test":
                self.input_message_id = None
            else:
                self.active_message_id = None
            self.mode_started_at = 0.0
            return False
        return True

    def _is_test_mode_active_locked(self, now: float | None = None) -> bool:
        return self._is_timed_mode_active_locked("test", PHYSICAL_TEST_TIMEOUT_SECONDS, now=now)

    def _is_error_suppression_active_locked(self, now: float | None = None) -> bool:
        ts = time.time() if now is None else float(now)
        return (
            self._is_test_mode_active_locked(now=ts)
            or self._is_timed_mode_active_locked("record_password", PHYSICAL_RECORD_TIMEOUT_SECONDS, now=ts)
            or self._is_timed_mode_active_locked("record_unlock_pattern", PHYSICAL_TEST_TIMEOUT_SECONDS, now=ts)
            or (ts - self._gesture_tracker.last_unlock_gesture_at <= 10.0)
        )

    def set_saved_password(self, password: str | None) -> None:
        with self._lock:
            self.saved_password = password

    def revoke_morse_eligibility(self) -> None:
        with self._lock:
            self.physical_morse_unlock_eligible = False
            self._gesture_tracker.gesture_buffer.clear()
        if self.on_state_change_cb:
            self.on_state_change_cb()

    def is_morse_unlock_eligible(self, now: float | None = None) -> tuple[bool, str]:
        with self._lock:
            return evaluate_morse_unlock_eligibility(
                self.physical_morse_unlock_eligible,
                self.last_physical_morse_success_at,
                now=now,
            )

    def physical_control_text(self) -> str:
        with self._lock:
            return render_physical_control_text(
                self.saved_password,
                self.saved_unlock_pattern,
                self.physical_morse_unlock_eligible,
                self.last_physical_morse_success_at,
            )

    def physical_control_markup(self) -> dict[str, Any]:
        with self._lock:
            return render_physical_control_markup(self.ui, bool(self.saved_password), bool(getattr(self, "esp_locked", False)))

    def password_record_text(self) -> str:
        with self._lock:
            return render_password_record_text(list(self.password_draft), self.last_press_info)

    def password_record_markup(self) -> dict[str, Any]:
        with self._lock:
            return render_password_record_markup(list(self.password_draft))

    def unlock_builder_text(self) -> str:
        with self._lock:
            return render_unlock_builder_text(
                self.saved_unlock_pattern or "CC",
                list(self.unlock_draft),
                self.last_press_info,
            )

    def unlock_builder_markup(self) -> dict[str, Any]:
        with self._lock:
            return render_unlock_builder_markup(len(self.unlock_draft))

    def start_save_password(self, seq: str, chat_id: int, message_id: int | None = None) -> str | None:
        return self._start_password_action("SET_PHYSICAL_PASSWORD", seq, "save", chat_id, message_id, "Сохраняю пароль в ESP...")

    def start_delete_password(self, chat_id: int, message_id: int | None = None) -> str | None:
        return self._start_password_action("DELETE_PHYSICAL_PASSWORD", None, "delete", chat_id, message_id, "Удаляю пароль из ESP...")

    def start_unlock_input(self, chat_id: int, message_id: int | None = None) -> str | None:
        return self._start_password_action("UNLOCK_PHYSICAL_INPUT", None, "unlock_input", chat_id, message_id, "Снимаю блокировку физической кнопки...")

    def start_unlock_pattern_session(self, chat_id: int, message_id: int | None = None) -> str | None:
        return self._start_password_action(
            "START_PHYSICAL_UNLOCK_RECORDING", None, "start_unlock_record", chat_id, message_id,
            "⏳ Включаю защищённый режим записи жеста на ESP...",
        )

    def start_test_session(self, chat_id: int, message_id: int | None = None) -> str | None:
        return self._start_password_action(
            "START_PHYSICAL_TEST", None, "start_test", chat_id, message_id,
            "⏳ Включаю диагностику физической кнопки на ESP...",
        )

    def start_password_record_session(self, chat_id: int, message_id: int | None = None) -> str | None:
        return self._start_password_action(
            "START_PHYSICAL_RECORDING", None, "start_record_password", chat_id, message_id,
            "⏳ Включаю режим записи пароля на ESP...",
        )

    def _start_password_action(self, action: str, value: Any, kind: str, chat_id: int, message_id: int | None, status: str) -> str | None:
        cmd_id = f"esp-{uuid.uuid4().hex}"
        with self._lock:
            self.pending_command_id = cmd_id
            self.pending_password_value = value
            self.pending_action_kind = kind
            self.pending_action_message_id = message_id
        self.ui.send_message(chat_id, status, message_id=message_id)
        sent_id = self.mqtt.publish_esp_action(action, value=value, command_id=cmd_id)
        if not sent_id:
            with self._lock:
                if self.pending_command_id == cmd_id:
                    self.pending_command_id = None
                    self.pending_password_value = None
                    self.pending_action_message_id = None
            self.ui.send_message(
                chat_id,
                "Не удалось отправить команду в ESP. MQTT недоступен.",
                reply_markup=self.physical_control_markup(),
                message_id=message_id,
            )
            return None
        return cmd_id

    def handle_command_timeout(self, cmd_id: str | None, chat_id: int) -> None:
        """Clear pending ESP command ID under lock before notifying chat."""
        matched = False
        pending_msg_id = None
        with self._lock:
            if cmd_id and self.pending_command_id and cmd_id == self.pending_command_id:
                self.pending_command_id = None
                pending_msg_id = getattr(self, "pending_action_message_id", None)
                self.pending_action_message_id = None
                matched = True
        if matched:
            self.ui.send_message(
                chat_id,
                "❌ Таймаут ожидания ответа от ESP.",
                reply_markup=self.physical_control_markup(),
                message_id=pending_msg_id,
            )

    def _send_mode_card(
        self, chat_id: int, text: str, markup: Any, target_msg_id: int | None, expected_mode: str, *,
        update_input_id: bool = False, match_active_id: bool = True,
    ) -> None:
        def remember_card(res: Any) -> None:
            if not res or not res.get("message_id"):
                return
            with self._lock:
                if self.mode != expected_mode:
                    return
                if update_input_id:
                    if not match_active_id or (self.input_message_id or self.active_message_id) == target_msg_id:
                        self.input_message_id = res["message_id"]
                        self.active_message_id = res["message_id"]
                elif not match_active_id or self.active_message_id == target_msg_id:
                    self.active_message_id = res["message_id"]

        send_message_with_callback(self.ui, chat_id, text, remember_card, reply_markup=markup, message_id=target_msg_id)

    def _apply_executed_ack_locked(self, action_kind: str, pending_val: Any) -> tuple[str, Any]:
        if action_kind in ("save", "delete"):
            self.saved_password = pending_val if action_kind == "save" else None
            self.mode = None
            self.mode_started_at = 0.0
            self.active_message_id = None
            self.password_draft = []
            self.password_draft_edited_in_bot = False
            return "", None
        if action_kind == "unlock_input":
            self.esp_locked = False
            return "", None
        if action_kind == "start_unlock_record":
            self.mode = "record_unlock_pattern"
            self.mode_started_at = time.time()
            self.unlock_draft = list(self.saved_unlock_pattern or "CC")
            self.last_press_info = None
            return self.unlock_builder_text(), self.unlock_builder_markup()
        if action_kind == "start_test":
            self.mode = "test"
            self.mode_started_at = time.time()
            self.input_entries = ["Ожидаю нажатия на кнопку..."]
            self.last_press_info = None
            return (
                "<b>🕹 Физическая кнопка — диагностика</b>\n\nОжидаю нажатия...",
                {"inline_keyboard": [self.ui.templates.back_button("physical_button")]},
            )
        if action_kind == "start_record_password":
            self.mode = "record_password"
            self.mode_started_at = time.time()
            self.password_draft = []
            self.password_draft_edited_in_bot = False
            self.last_press_info = None
            return self.password_record_text(), self.password_record_markup()
        return "", None

    def handle_ack(self, ack_data: Any, chat_id: int, on_state_change_cb: Any = None) -> None:
        if not isinstance(ack_data, dict):
            return
        cmd_id = ack_data.get("id")
        result = ack_data.get("result")
        if result == "duplicate_ignored":
            LOG.debug("Ignoring duplicate_ignored ESP ACK for cmd_id=%s", cmd_id)
            return

        with self._lock:
            if not (self.pending_command_id and cmd_id == self.pending_command_id):
                return
            action_kind = getattr(self, "pending_action_kind", "save")
            pending_val = self.pending_password_value
            pending_msg_id = getattr(self, "pending_action_message_id", None)
            self.pending_command_id = None
            self.pending_action_message_id = None
            text, markup = self._apply_executed_ack_locked(action_kind, pending_val) if result == "executed" else ("", None)

        mode_by_kind = {
            "start_unlock_record": ("record_unlock_pattern", False, "режим записи жеста"),
            "start_test": ("test", True, "диагностику кнопки"),
            "start_record_password": ("record_password", False, "режим записи пароля"),
        }
        if action_kind in mode_by_kind:
            target_mode, upd_input, label = mode_by_kind[action_kind]
            if result == "executed":
                self._send_mode_card(
                    chat_id, text, markup, pending_msg_id, target_mode,
                    update_input_id=upd_input, match_active_id=False,
                )
            else:
                self.ui.send_message(
                    chat_id, f"❌ ESP не включила {label}: {result}",
                    reply_markup=self.physical_control_markup(), message_id=pending_msg_id,
                )
            return

        if result == "executed":
            if on_state_change_cb:
                on_state_change_cb()
            msgs = {
                "save": "✅ Пароль физической кнопки сохранён в ESP.",
                "delete": "✅ Пароль физической кнопки удалён.",
                "unlock_input": "✅ Физическая кнопка разблокирована.",
            }
            self.ui.send_message(chat_id, msgs.get(action_kind, "✅ Готово."), reply_markup=self.physical_control_markup())
        else:
            self.ui.send_message(chat_id, f"❌ ESP не выполнила действие: {result}", reply_markup=self.physical_control_markup())

    def handle_event(self, event_data: Any, chat_id: int) -> None:
        if not isinstance(event_data, dict):
            return
        event_type = event_data.get("event")
        if not isinstance(event_type, str):
            return
        now = time.time()
        handlers = {
            "press": lambda: handle_press_event(self, event_data, chat_id, now),
            "success": lambda: handle_success_event(self, chat_id, now),
            "one_click": lambda: LOG.info("Physical button 1-click relay triggered"),
            "test_timeout": lambda: handle_timeout_event(self, event_type, chat_id),
            "unlock_record_timeout": lambda: handle_timeout_event(self, event_type, chat_id),
            "recorded": lambda: handle_recorded_event(self, event_data, chat_id),
            "failed": lambda: handle_failed_event(self, event_data, chat_id, now),
            "locked": lambda: handle_locked_or_record_error_event(self, event_type, chat_id, now),
            "record_too_short": lambda: handle_locked_or_record_error_event(self, event_type, chat_id, now),
            "record_timeout": lambda: handle_locked_or_record_error_event(self, event_type, chat_id, now),
        }
        handler = handlers.get(event_type)
        if handler is not None:
            handler()
