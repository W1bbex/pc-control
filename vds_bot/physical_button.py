#!/usr/bin/env python3

import logging
import secrets
import threading
import time
import uuid

from .physical_ui import (
    MORSE_UNLOCK_WINDOW_SECONDS,
    format_password_display,
    render_password_record_markup,
    render_password_record_text,
    render_physical_control_markup,
    render_physical_control_text,
    render_recorded_confirmation,
    render_unlock_builder_markup,
    render_unlock_builder_text,
)
from .telegram_delivery import send_message_with_callback

LOG = logging.getLogger("pc-control-bot.physical_button")

PHYSICAL_TEST_TIMEOUT_SECONDS = 120.0  # Matches PHYSICAL_TEST_TIMEOUT_MS on ESP8266
PHYSICAL_RECORD_TIMEOUT_SECONDS = 90.0  # Matches 60s ESP RECORDING_TIMEOUT_MS + grace


class MorseGestureTracker:
    """Tracks 6-second button press sequences to detect Morse unlock and workspace combos."""

    def __init__(self) -> None:
        self.gesture_buffer: list[tuple[str, float]] = []
        self.last_unlock_triggered_at: float = 0.0
        self.last_unlock_gesture_at: float = 0.0
        self.last_unlock_consumed_count: int = 0

    def reset(self) -> None:
        self.gesture_buffer.clear()
        self.last_unlock_consumed_count = 0

    def is_within_combo_window(self, now: float) -> bool:
        return (now - self.last_unlock_gesture_at <= 6.0) and len(self.gesture_buffer) > 0

    def process_press(self, symbol: str, now: float, unlock_pattern: str) -> str | None:
        old_len = len(self.gesture_buffer)
        self.gesture_buffer = [(s, t) for (s, t) in self.gesture_buffer if now - t <= 6.0]
        if len(self.gesture_buffer) < old_len or (now - self.last_unlock_triggered_at > 6.0):
            self.last_unlock_consumed_count = 0
        self.gesture_buffer.append((symbol, now))

        ws_pattern = unlock_pattern + "HH"
        ws_len = len(ws_pattern)
        if len(self.gesture_buffer) >= ws_len:
            recent_ws = "".join(s for (s, _) in self.gesture_buffer[-ws_len:])
            if recent_ws == ws_pattern:
                self.reset()
                return "unlock_and_workspace"

        pattern_len = len(unlock_pattern)
        if len(self.gesture_buffer) >= pattern_len:
            recent = "".join(s for (s, _) in self.gesture_buffer[-pattern_len:])
            if recent == unlock_pattern:
                new_presses = len(self.gesture_buffer) - min(self.last_unlock_consumed_count, len(self.gesture_buffer))
                if (now - self.last_unlock_triggered_at > 3.0) and new_presses >= pattern_len:
                    self.last_unlock_triggered_at = now
                    self.last_unlock_consumed_count = len(self.gesture_buffer)
                    return "unlock"

        return None


class PhysicalButtonManager:
    def __init__(self, telegram_ui, mqtt_gateway):
        self.ui = telegram_ui
        self.mqtt = mqtt_gateway
        self.saved_password = None
        self.saved_unlock_pattern = "CC"  # Default: 2 clicks ('C', 'C')
        self.password_draft = []
        self.unlock_draft = []
        self.input_entries = []
        self.input_message_id = None
        self.pending_command_id = None
        self.pending_password_value = None
        self.pending_action_kind = "save"
        self.pending_action_message_id = None

        # Interactive live modes
        self.mode = None  # None, "record_password", "record_unlock_pattern", "test"
        self.mode_started_at = 0.0
        self.active_message_id = None
        self.last_press_info = None
        self.esp_locked = False
        self.pending_recorded_drafts = {}
        self.password_draft_edited_in_bot = False

        # Security constraints:
        # Only active if unlocked/powered on via physical Morse password within 5 minutes.
        self.last_physical_morse_success_at = None
        self.physical_morse_unlock_eligible = False

        self._gesture_tracker = MorseGestureTracker()
        self.on_trigger_unlock_cb = None
        self.on_trigger_unlock_and_workspace_cb = None
        self.on_state_change_cb = None
        self._lock = threading.RLock()

    @property
    def gesture_buffer(self):
        return self._gesture_tracker.gesture_buffer

    @gesture_buffer.setter
    def gesture_buffer(self, value):
        self._gesture_tracker.gesture_buffer = value

    @property
    def last_unlock_triggered_at(self):
        return self._gesture_tracker.last_unlock_triggered_at

    @last_unlock_triggered_at.setter
    def last_unlock_triggered_at(self, value):
        self._gesture_tracker.last_unlock_triggered_at = value

    @property
    def last_unlock_gesture_at(self):
        return self._gesture_tracker.last_unlock_gesture_at

    @last_unlock_gesture_at.setter
    def last_unlock_gesture_at(self, value):
        self._gesture_tracker.last_unlock_gesture_at = value

    @property
    def last_unlock_consumed_count(self):
        return self._gesture_tracker.last_unlock_consumed_count

    @last_unlock_consumed_count.setter
    def last_unlock_consumed_count(self, value):
        self._gesture_tracker.last_unlock_consumed_count = value

    def store_recorded_draft(self, seq: str) -> str:
        """Store a recorded password sequence behind an opaque callback token."""
        token = secrets.token_hex(6)
        with self._lock:
            drafts = getattr(self, "pending_recorded_drafts", None)
            if not isinstance(drafts, dict):
                drafts = {}
                self.pending_recorded_drafts = drafts
            drafts[token] = seq
            while len(drafts) > 10:
                drafts.pop(next(iter(drafts)), None)
        return token

    def resolve_recorded_draft(self, token: str):
        """Return stored sequence for a callback token without exposing raw symbols in callback_data."""
        with self._lock:
            drafts = getattr(self, "pending_recorded_drafts", None)
            if not isinstance(drafts, dict):
                return None
            return drafts.get(token)

    def _is_timed_mode_active_locked(self, target_mode: str, timeout_seconds: float, now=None) -> bool:
        if self.mode != target_mode:
            return False
        ts = time.time() if now is None else float(now)
        started_at = getattr(self, "mode_started_at", 0.0) or 0.0
        if started_at > 0.0 and (ts - started_at) >= timeout_seconds:
            LOG.info("Local physical button mode=%s expired after %.1fs; clearing stale mode", target_mode, ts - started_at)
            self.mode = None
            if target_mode == "test":
                self.input_message_id = None
            else:
                self.active_message_id = None
            self.mode_started_at = 0.0
            return False
        return True

    def _is_test_mode_active_locked(self, now=None) -> bool:
        return self._is_timed_mode_active_locked("test", PHYSICAL_TEST_TIMEOUT_SECONDS, now=now)

    def _is_error_suppression_active_locked(self, now=None) -> bool:
        ts = time.time() if now is None else float(now)
        test_active = self._is_test_mode_active_locked(now=ts)
        record_active = self._is_timed_mode_active_locked("record_password", PHYSICAL_RECORD_TIMEOUT_SECONDS, now=ts)
        unlock_rec_active = self._is_timed_mode_active_locked(
            "record_unlock_pattern", PHYSICAL_TEST_TIMEOUT_SECONDS, now=ts
        )
        return (
            test_active
            or record_active
            or unlock_rec_active
            or (ts - getattr(self, "last_unlock_gesture_at", 0.0) <= 10.0)
        )

    def set_saved_password(self, password):
        with self._lock:
            self.saved_password = password

    def revoke_morse_eligibility(self):
        with self._lock:
            self.physical_morse_unlock_eligible = False
            self._gesture_tracker.gesture_buffer.clear()
        if self.on_state_change_cb:
            self.on_state_change_cb()

    def is_morse_unlock_eligible(self, now=None):
        with self._lock:
            if not self.physical_morse_unlock_eligible:
                return False, "Пароль включения на кнопке не вводился (или уже использован)."
            ts = time.time() if now is None else float(now)
            if self.last_physical_morse_success_at is None:
                return False, "Пароль включения на кнопке не зафиксирован."
            elapsed = ts - self.last_physical_morse_success_at
            if elapsed > MORSE_UNLOCK_WINDOW_SECONDS:
                return False, "Прошло более 5 минут с момента включения ПК кнопкой."
            return True, ""

    def format_password_display(self, password_str):
        return format_password_display(password_str)

    def physical_control_text(self):
        with self._lock:
            saved_password = self.saved_password
            saved_unlock_pattern = self.saved_unlock_pattern
            unlock_eligible = self.physical_morse_unlock_eligible
            last_morse_success_at = self.last_physical_morse_success_at
        return render_physical_control_text(
            saved_password,
            saved_unlock_pattern,
            unlock_eligible,
            last_morse_success_at,
        )

    def physical_control_markup(self):
        with self._lock:
            has_password = bool(self.saved_password)
            esp_locked = bool(getattr(self, "esp_locked", False))
        return render_physical_control_markup(self.ui, has_password, esp_locked)

    def password_record_text(self):
        with self._lock:
            draft = list(self.password_draft)
            last_press_info = self.last_press_info
        return render_password_record_text(draft, last_press_info)

    def password_record_markup(self):
        with self._lock:
            draft = list(self.password_draft)
        return render_password_record_markup(draft)

    def unlock_builder_text(self):
        with self._lock:
            saved_pattern = self.saved_unlock_pattern or "CC"
            draft = list(self.unlock_draft)
            last_press_info = self.last_press_info
        return render_unlock_builder_text(saved_pattern, draft, last_press_info)

    def unlock_builder_markup(self):
        with self._lock:
            draft_len = len(self.unlock_draft)
        return render_unlock_builder_markup(draft_len)

    def start_save_password(self, seq, chat_id, message_id=None):
        return self._start_password_action("SET_PHYSICAL_PASSWORD", seq, "save", chat_id, message_id, "Сохраняю пароль в ESP...")

    def start_delete_password(self, chat_id, message_id=None):
        return self._start_password_action("DELETE_PHYSICAL_PASSWORD", None, "delete", chat_id, message_id, "Удаляю пароль из ESP...")

    def start_unlock_input(self, chat_id, message_id=None):
        return self._start_password_action("UNLOCK_PHYSICAL_INPUT", None, "unlock_input", chat_id, message_id, "Снимаю блокировку физической кнопки...")

    def start_unlock_pattern_session(self, chat_id, message_id=None):
        return self._start_password_action(
            "START_PHYSICAL_UNLOCK_RECORDING",
            None,
            "start_unlock_record",
            chat_id,
            message_id,
            "⏳ Включаю защищённый режим записи жеста на ESP...",
        )

    def start_test_session(self, chat_id, message_id=None):
        return self._start_password_action(
            "START_PHYSICAL_TEST",
            None,
            "start_test",
            chat_id,
            message_id,
            "⏳ Включаю диагностику физической кнопки на ESP...",
        )

    def start_password_record_session(self, chat_id, message_id=None):
        return self._start_password_action(
            "START_PHYSICAL_RECORDING",
            None,
            "start_record_password",
            chat_id,
            message_id,
            "⏳ Включаю режим записи пароля на ESP...",
        )

    def _start_password_action(self, action, value, kind, chat_id, message_id, status):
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

    def handle_command_timeout(self, cmd_id, chat_id):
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
        self,
        chat_id,
        text,
        markup,
        target_msg_id,
        expected_mode: str,
        *,
        update_input_id: bool = False,
        match_active_id: bool = True,
    ) -> None:
        def remember_card(res):
            if not res or not res.get("message_id"):
                return
            with self._lock:
                if self.mode != expected_mode:
                    return
                if update_input_id:
                    if (self.input_message_id or self.active_message_id) == target_msg_id:
                        self.input_message_id = res["message_id"]
                        self.active_message_id = res["message_id"]
                elif not match_active_id or self.active_message_id == target_msg_id:
                    self.active_message_id = res["message_id"]

        send_message_with_callback(
            self.ui,
            chat_id,
            text,
            remember_card,
            reply_markup=markup,
            message_id=target_msg_id,
        )

    def handle_ack(self, ack_data, chat_id, on_state_change_cb=None):
        if not isinstance(ack_data, dict):
            return
        cmd_id = ack_data.get("id")
        result = ack_data.get("result")
        if result == "duplicate_ignored":
            LOG.debug("Ignoring duplicate_ignored ESP ACK for cmd_id=%s", cmd_id)
            return

        text = ""
        markup = None
        with self._lock:
            if not (self.pending_command_id and cmd_id == self.pending_command_id):
                return
            action_kind = getattr(self, "pending_action_kind", "save")
            pending_val = self.pending_password_value
            pending_msg_id = getattr(self, "pending_action_message_id", None)
            self.pending_command_id = None
            self.pending_action_message_id = None
            if result == "executed":
                if action_kind in ("save", "delete"):
                    self.saved_password = pending_val if action_kind == "save" else None
                    self.mode = None
                    self.mode_started_at = 0.0
                    self.active_message_id = None
                    self.password_draft = []
                    self.password_draft_edited_in_bot = False
                elif action_kind == "unlock_input":
                    self.esp_locked = False
                elif action_kind == "start_unlock_record":
                    self.mode = "record_unlock_pattern"
                    self.mode_started_at = time.time()
                    self.unlock_draft = list(self.saved_unlock_pattern or "CC")
                    self.last_press_info = None
                    text = self.unlock_builder_text()
                    markup = self.unlock_builder_markup()
                elif action_kind == "start_test":
                    self.mode = "test"
                    self.mode_started_at = time.time()
                    self.input_entries = ["Ожидаю нажатия на кнопку..."]
                    self.last_press_info = None
                    text = "<b>🕹 Физическая кнопка — диагностика</b>\n\nОжидаю нажатия..."
                    markup = {"inline_keyboard": [self.ui.back_button("physical_button")]}
                elif action_kind == "start_record_password":
                    self.mode = "record_password"
                    self.mode_started_at = time.time()
                    self.password_draft = []
                    self.password_draft_edited_in_bot = False
                    self.last_press_info = None
                    text = self.password_record_text()
                    markup = self.password_record_markup()

        if action_kind in ("start_unlock_record", "start_test", "start_record_password"):
            mode_by_kind = {
                "start_unlock_record": ("record_unlock_pattern", False, "режим записи жеста"),
                "start_test": ("test", True, "диагностику кнопки"),
                "start_record_password": ("record_password", False, "режим записи пароля"),
            }
            target_mode, upd_input, label = mode_by_kind[action_kind]
            if result == "executed":
                self._send_mode_card(
                    chat_id,
                    text,
                    markup,
                    pending_msg_id,
                    target_mode,
                    update_input_id=upd_input,
                    match_active_id=False,
                )
            else:
                self.ui.send_message(
                    chat_id,
                    f"❌ ESP не включила {label}: {result}",
                    reply_markup=self.physical_control_markup(),
                    message_id=pending_msg_id,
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

    def _handle_unlock_gesture_triggered(self, chat_id):
        with self._lock:
            eligible, reason = self.is_morse_unlock_eligible()
            if eligible:
                self.physical_morse_unlock_eligible = False
                self._gesture_tracker.last_unlock_gesture_at = time.time()

        if not eligible:
            LOG.info("Unlock gesture rejected: %s", reason)
            self.ui.send_message(chat_id, f"⚠️ <b>Морзе-разблокировка отклонена</b>\n\n{reason}")
            return

        if self.on_state_change_cb:
            self.on_state_change_cb()
        LOG.info("Unlock gesture validated! Triggering unlock flow.")

        if self.on_trigger_unlock_cb:
            self.on_trigger_unlock_cb(chat_id)
        else:
            self.ui.send_message(chat_id, "🔓 <b>Жест разблокировки принят!</b>")

    def _handle_unlock_and_workspace_gesture_triggered(self, chat_id):
        with self._lock:
            recent_unlock = (time.time() - getattr(self, "last_unlock_gesture_at", 0.0) <= 6.0)
            eligible, reason = self.is_morse_unlock_eligible()
            allowed = eligible or recent_unlock
            if allowed:
                self.physical_morse_unlock_eligible = False
                self._gesture_tracker.last_unlock_gesture_at = time.time()

        if not allowed:
            LOG.info("Unlock+Workspace gesture rejected: %s", reason)
            self.ui.send_message(chat_id, f"⚠️ <b>Морзе-разблокировка отклонена</b>\n\n{reason}")
            return

        if self.on_state_change_cb:
            self.on_state_change_cb()
        LOG.info("Unlock+Workspace gesture validated! Triggering combo flow.")

        if self.on_trigger_unlock_and_workspace_cb:
            self.on_trigger_unlock_and_workspace_cb(chat_id)
        else:
            self.ui.send_message(chat_id, "🚀 <b>Жест разблокировки + рабочий сетап принят!</b>")

    def _on_press_mode_update(self, cur_mode: str, symbol: str, kind: str, duration: int, chat_id: int) -> bool:
        if cur_mode == "test":
            with self._lock:
                self.input_entries.append(f"{kind.title()} {duration} ms")
                self.input_entries = self.input_entries[-12:]
                entries_snapshot = list(self.input_entries)
                target_msg_id = self.input_message_id or self.active_message_id
            if target_msg_id:
                text = "<b>🕹 Физическая кнопка — диагностика</b>\n\n" + "\n".join(entries_snapshot)
                markup = {"inline_keyboard": [self.ui.back_button("physical_button")]}
                self._send_mode_card(chat_id, text, markup, target_msg_id, "test", update_input_id=True)
            return True

        if cur_mode == "record_password":
            with self._lock:
                if not self.active_message_id:
                    return False
                if len(self.password_draft) < 12:
                    self.password_draft.append(symbol)
                text = self.password_record_text()
                markup = self.password_record_markup()
                msg_id = self.active_message_id
            self._send_mode_card(chat_id, text, markup, msg_id, "record_password")
            return True

        if cur_mode == "record_unlock_pattern":
            with self._lock:
                if not self.active_message_id:
                    return False
                if len(self.unlock_draft) < 8:
                    self.unlock_draft.append(symbol)
                text = self.unlock_builder_text()
                markup = self.unlock_builder_markup()
                msg_id = self.active_message_id
            self._send_mode_card(chat_id, text, markup, msg_id, "record_unlock_pattern")
            return True

        return False

    def _on_press_event(self, event_data: dict, chat_id: int, now: float) -> None:
        kind = "CLICK" if event_data.get("kind") == "click" else "HOLD"
        duration = event_data.get("duration_ms", 0)
        symbol = "C" if kind == "CLICK" else "H"
        with self._lock:
            self.last_press_info = f"{kind.title()} ({duration} ms)"
            cur_mode = self.mode
            mode_timeouts = {
                "test": PHYSICAL_TEST_TIMEOUT_SECONDS,
                "record_password": PHYSICAL_RECORD_TIMEOUT_SECONDS,
                "record_unlock_pattern": PHYSICAL_TEST_TIMEOUT_SECONDS,
            }
            active_interactive = (
                cur_mode in mode_timeouts
                and self._is_timed_mode_active_locked(cur_mode, mode_timeouts[cur_mode], now=now)
                and not (cur_mode == "record_password" and getattr(self, "password_draft_edited_in_bot", False))
            )

        if active_interactive and cur_mode is not None:
            if self._on_press_mode_update(cur_mode, symbol, kind, duration, chat_id):
                return

        trigger_action = None
        state_changed = False
        with self._lock:
            within_combo = self._gesture_tracker.is_within_combo_window(now)
            if not self.physical_morse_unlock_eligible and not within_combo:
                return
            if self.physical_morse_unlock_eligible:
                eligible, _ = self.is_morse_unlock_eligible(now=now)
                if not eligible:
                    self.physical_morse_unlock_eligible = False
                    state_changed = True
                    trigger_action = "ineligible"
            if trigger_action != "ineligible":
                unlock_pattern = self.saved_unlock_pattern or "CC"
                trigger_action = self._gesture_tracker.process_press(symbol, now, unlock_pattern)

        if state_changed and self.on_state_change_cb:
            self.on_state_change_cb()
        if trigger_action == "unlock_and_workspace":
            self._handle_unlock_and_workspace_gesture_triggered(chat_id)
        elif trigger_action == "unlock":
            self._handle_unlock_gesture_triggered(chat_id)

    def _on_success_event(self, chat_id: int, now: float) -> None:
        with self._lock:
            self.esp_locked = False
            self.last_physical_morse_success_at = now
            self.physical_morse_unlock_eligible = True
        if self.on_state_change_cb:
            self.on_state_change_cb()
        msg = (
            "✅ <b>Физический пароль принят — отправляю нажатие POWER.</b>\n\n"
            "<i>🔓 Морзе-разблокировка активна в течение 5 минут. Нажми жест на кнопке для разблокировки Windows.</i>"
        )
        self.ui.send_message(chat_id, msg, reply_markup=self.physical_control_markup())

    def _on_timeout_event(self, event_type: str, chat_id: int) -> None:
        if event_type == "test_timeout":
            with self._lock:
                if self.mode != "test":
                    return
                target_msg_id = self.input_message_id or self.active_message_id
                self.mode = None
                self.mode_started_at = 0.0
                self.input_message_id = None
                self.active_message_id = None
                self.input_entries = []
                markup = self.physical_control_markup()
            text = "⌛ Диагностика физической кнопки завершена по таймауту (120 сек)."
        else:
            with self._lock:
                if self.mode != "record_unlock_pattern":
                    return
                target_msg_id = self.active_message_id
                self.mode = None
                self.mode_started_at = 0.0
                self.active_message_id = None
                markup = self.physical_control_markup()
            text = "⌛ Сессия записи жеста разблокировки на ESP завершена по таймауту (120 сек)."
        self.ui.send_message(chat_id, text, reply_markup=markup, message_id=target_msg_id)

    def _on_recorded_event(self, event_data: dict, chat_id: int) -> None:
        raw_seq = event_data.get("sequence")
        seq = raw_seq if isinstance(raw_seq, str) else ""
        with self._lock:
            if (
                getattr(self, "password_draft_edited_in_bot", False)
                or not self._is_timed_mode_active_locked("record_password", PHYSICAL_RECORD_TIMEOUT_SECONDS)
                or self.active_message_id is None
            ):
                LOG.info("Ignoring late physical 'recorded' event after recording session closed")
                return
            if seq:
                self.password_draft = list(seq)
            target_seq = "".join(self.password_draft) or seq
            self.mode = None
            self.mode_started_at = 0.0
            self.last_press_info = None
            msg_id = self.active_message_id or None
            self.active_message_id = None
        draft_token = self.store_recorded_draft(target_seq)
        text, markup = render_recorded_confirmation(self.ui, target_seq, draft_token)
        self.ui.send_message(chat_id, text, reply_markup=markup, message_id=msg_id)

    def _on_failed_event(self, event_data: dict, chat_id: int, now: float) -> None:
        with self._lock:
            suppress = self._is_error_suppression_active_locked(now=now)
        if suppress:
            LOG.info("Suppressing ESP failed event caused by active diagnostic/record mode or recent unlock gesture, resetting ESP lock")
            self.mqtt.publish_esp_action("UNLOCK_PHYSICAL_INPUT")
            return

        raw_attempts = event_data.get("failed_attempts", 1)
        try:
            attempts = 1 if raw_attempts is None else int(raw_attempts)
        except (TypeError, ValueError):
            attempts = 1
        save_needed = False
        with self._lock:
            if attempts >= 3 or event_data.get("locked"):
                self.esp_locked = True
                save_needed = True
            locked_snapshot = self.esp_locked
        if save_needed and self.on_state_change_cb:
            self.on_state_change_cb()
        LOG.warning("Physical button wrong password attempt: %s/3 (locked=%s)", attempts, locked_snapshot)
        msg = f"❌ <b>Неверный пароль на физической кнопке</b> (попытка {attempts} из 3)."
        self.ui.send_message(chat_id, msg, reply_markup=self.physical_control_markup())

    def _on_locked_or_record_error_event(self, event_type: str, chat_id: int, now: float) -> None:
        if event_type == "locked":
            with self._lock:
                suppress = self._is_error_suppression_active_locked(now=now)
            if suppress:
                LOG.info("Suppressing ESP locked event caused by active diagnostic/record mode, resetting lock")
                self.mqtt.publish_esp_action("UNLOCK_PHYSICAL_INPUT")
                return
            with self._lock:
                self.esp_locked = True
            if self.on_state_change_cb:
                self.on_state_change_cb()
        else:
            with self._lock:
                if (
                    getattr(self, "password_draft_edited_in_bot", False)
                    or not self._is_timed_mode_active_locked("record_password", PHYSICAL_RECORD_TIMEOUT_SECONDS)
                    or self.active_message_id is None
                ):
                    LOG.info("Ignoring late physical %s event after recording session closed", event_type)
                    return
                self.mode = None
                self.mode_started_at = 0.0
                self.active_message_id = None

        messages = {
            "locked": "🔒 <b>Физическая кнопка заблокирована</b> после 3 ошибок.",
            "record_too_short": "❌ Слишком короткая запись: нужно минимум 4 нажатия.",
            "record_timeout": "⌛ Запись пароля отменена: 60 секунд без завершения.",
        }
        markup = (
            {"inline_keyboard": [[{"text": "✅ Это я — разблокировать", "callback_data": "physical_unlock"}], self.ui.back_button("physical_button")]}
            if event_type == "locked"
            else self.physical_control_markup()
        )
        self.ui.send_message(chat_id, messages.get(event_type, event_type), reply_markup=markup)

    def handle_event(self, event_data, chat_id):
        if not isinstance(event_data, dict):
            return
        event_type = event_data.get("event")
        now = time.time()

        handlers = {
            "press": lambda: self._on_press_event(event_data, chat_id, now),
            "success": lambda: self._on_success_event(chat_id, now),
            "one_click": lambda: LOG.info("Physical button 1-click relay triggered"),
            "test_timeout": lambda: self._on_timeout_event(event_type, chat_id),
            "unlock_record_timeout": lambda: self._on_timeout_event(event_type, chat_id),
            "recorded": lambda: self._on_recorded_event(event_data, chat_id),
            "failed": lambda: self._on_failed_event(event_data, chat_id, now),
            "locked": lambda: self._on_locked_or_record_error_event(event_type, chat_id, now),
            "record_too_short": lambda: self._on_locked_or_record_error_event(event_type, chat_id, now),
            "record_timeout": lambda: self._on_locked_or_record_error_event(event_type, chat_id, now),
        }
        handler = handlers.get(event_type)
        if handler is not None:
            handler()
