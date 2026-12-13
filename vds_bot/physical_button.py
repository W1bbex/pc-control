#!/usr/bin/env python3

import logging
import secrets
import threading
import time
import uuid

LOG = logging.getLogger("pc-control-bot.physical_button")

from .telegram_delivery import send_message_with_callback
from .telegram_ui import ICONS

MORSE_UNLOCK_WINDOW_SECONDS = 300.0  # 5 minutes
PHYSICAL_TEST_TIMEOUT_SECONDS = 120.0  # Matches PHYSICAL_TEST_TIMEOUT_MS on ESP8266
PHYSICAL_RECORD_TIMEOUT_SECONDS = 90.0  # Matches 60s ESP RECORDING_TIMEOUT_MS + grace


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

        # Security constraints:
        # Only active if unlocked/powered on via physical Morse password within 5 minutes.
        self.last_physical_morse_success_at = None
        self.physical_morse_unlock_eligible = False

        self.gesture_buffer = []  # list of (symbol, timestamp)
        self.on_trigger_unlock_cb = None
        self.on_trigger_unlock_and_workspace_cb = None
        self.on_state_change_cb = None
        self.last_unlock_triggered_at = 0.0
        self.last_unlock_gesture_at = 0.0
        self._lock = threading.RLock()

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
            self.gesture_buffer.clear()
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
        if not password_str:
            return "<i>Не задан</i>"
        return " · ".join("CLICK" if c == "C" else "HOLD" for c in password_str)

    def physical_control_text(self):
        with self._lock:
            saved_password = self.saved_password
            saved_unlock_pattern = self.saved_unlock_pattern
            unlock_eligible = self.physical_morse_unlock_eligible
            last_morse_success_at = self.last_physical_morse_success_at

        game_id = ICONS.get("game")
        game_tag = f'<tg-emoji emoji-id="{game_id}">🎮</tg-emoji> ' if game_id else ""
        pwd_display = self.format_password_display(saved_password)
        count_str = f" ({len(saved_password)} шагов)" if saved_password else ""
        unlock_display = self.format_password_display(saved_unlock_pattern or "CC")
        unlock_count = f" ({len(saved_unlock_pattern)} шага)" if saved_unlock_pattern else " (по умолчанию)"
        ws_pattern = (saved_unlock_pattern or "CC") + "HH"
        ws_display = self.format_password_display(ws_pattern)

        pulse_green = ICONS.get("status_active") or "5345809221961167372"
        pulse_red = ICONS.get("status_inactive") or "5345825096160291312"

        if unlock_eligible:
            elapsed = int(time.time() - (last_morse_success_at or 0))
            remaining = max(0, int(MORSE_UNLOCK_WINDOW_SECONDS - elapsed))
            if remaining > 0:
                icon_tag = f'<tg-emoji emoji-id="{pulse_green}">🟢</tg-emoji> '
                status_line = f"{icon_tag}Активна ({remaining} сек)"
            else:
                icon_tag = f'<tg-emoji emoji-id="{pulse_red}">🔴</tg-emoji> '
                status_line = f"{icon_tag}Истекла"
        else:
            icon_tag = f'<tg-emoji emoji-id="{pulse_red}">🔴</tg-emoji> '
            status_line = f"{icon_tag}Неактивна"

        lock_id = ICONS.get("lock")
        lock_tag = f'<tg-emoji emoji-id="{lock_id}">🔒</tg-emoji> ' if lock_id else ""

        return (
            f"{game_tag}<b>Физическая кнопка</b>\n\n"
            f"{lock_tag}<b>Морзе-управление (ESP8266)</b>\n"
            f" ├ Пароль включения: {pwd_display}{count_str}\n"
            f" ├ Жест разблокировки: {unlock_display}{unlock_count}\n"
            f" ├ Жест сетапа: {ws_display}\n"
            f" └ Окно разблокировки: {status_line}"
        )

    def physical_control_markup(self):
        with self._lock:
            has_password = bool(self.saved_password)
            esp_locked = bool(getattr(self, "esp_locked", False))
        keyboard = []
        pwd_btn_text = "Изменить пароль включения" if has_password else "Задать пароль включения"
        pwd_btn = {"text": pwd_btn_text, "style": "primary", "callback_data": "physical_record_begin"}
        if ICONS.get("pencil"):
            pwd_btn["icon_custom_emoji_id"] = ICONS.get("pencil")
        keyboard.append([pwd_btn])

        unlock_btn = {"text": "Жест разблокировки", "style": "primary", "callback_data": "physical_unlock_pattern_begin"}
        if ICONS.get("lock"):
            unlock_btn["icon_custom_emoji_id"] = ICONS.get("lock")

        test_btn = {"text": "Тест нажатий", "style": "primary", "callback_data": "physical_test"}
        if ICONS.get("game"):
            test_btn["icon_custom_emoji_id"] = ICONS.get("game")

        keyboard.append([unlock_btn, test_btn])

        if has_password:
            del_btn = {"text": "Удалить пароль включения", "style": "danger", "callback_data": "physical_password_delete"}
            if ICONS.get("trash"):
                del_btn["icon_custom_emoji_id"] = ICONS.get("trash")
            keyboard.append([del_btn])

        if esp_locked:
            unl_btn = {"text": "Кнопка заблокирована — Разблокировать", "style": "success", "callback_data": "physical_unlock"}
            if ICONS.get("check"):
                unl_btn["icon_custom_emoji_id"] = ICONS.get("check")
            keyboard.append([unl_btn])

        keyboard.append(self.ui.back_button("settings_menu"))
        return {"inline_keyboard": keyboard}

    def password_record_text(self):
        with self._lock:
            draft = list(self.password_draft)
            last_press_info = self.last_press_info
        if draft:
            seq_display = self.format_password_display("".join(draft))
        else:
            seq_display = "<i>Нажимай физическую кнопку на корпусе ПК...</i>"

        count = len(draft)
        status_steps = f"{count} / 12 шагов"
        check_id = ICONS.get("check")
        if count < 4:
            status_steps += " (минимум 4)"
        else:
            status_steps += f' <tg-emoji emoji-id="{check_id}">✅</tg-emoji>' if check_id else " (готово)"

        last_press = f"\nПоследнее нажатие: <code>{last_press_info}</code>" if last_press_info else ""
        pencil_id = ICONS.get("pencil")
        pencil_tag = f'<tg-emoji emoji-id="{pencil_id}">✏️</tg-emoji> ' if pencil_id else ""

        return (
            f"{pencil_tag}<b>Запись пароля включения ПК</b>\n\n"
            "Нажимай кнопку на корпусе ПК или используй кнопки ниже:\n"
            "• <b>CLICK</b> — короче 500 мс\n"
            "• <b>HOLD</b> — от 500 мс\n\n"
            f"Текущая комбинация:\n<blockquote><b>{seq_display}</b></blockquote>\n"
            f"Шагов: <b>{status_steps}</b>{last_press}\n\n"
            "<i>Пауза 3 сек сохранит комбинацию, либо нажми кнопку ниже.</i>"
        )

    def password_record_markup(self):
        with self._lock:
            draft = list(self.password_draft)
        keyboard = [
            [
                {"text": "+ CLICK", "style": "primary", "callback_data": "physical_add:C"},
                {"text": "+ HOLD", "style": "primary", "callback_data": "physical_add:H"},
            ]
        ]
        edit_row = []
        if draft:
            back_btn = {"text": "Стереть шаг", "style": "primary", "callback_data": "physical_back"}
            if ICONS.get("back"):
                back_btn["icon_custom_emoji_id"] = ICONS.get("back")
            edit_row.append(back_btn)

            clear_btn = {"text": "Очистить", "style": "primary", "callback_data": "physical_clear"}
            if ICONS.get("trash") or ICONS.get("refresh"):
                clear_btn["icon_custom_emoji_id"] = ICONS.get("trash") or ICONS.get("refresh")
            edit_row.append(clear_btn)
        if edit_row:
            keyboard.append(edit_row)

        action_row = []
        if len(draft) >= 4:
            save_btn = {"text": "Сохранить", "style": "success", "callback_data": "physical_save"}
            if ICONS.get("check"):
                save_btn["icon_custom_emoji_id"] = ICONS.get("check")
            action_row.append(save_btn)
        cancel_btn = {"text": "Отмена", "style": "danger", "callback_data": "physical_cancel_record"}
        if ICONS.get("cross"):
            cancel_btn["icon_custom_emoji_id"] = ICONS.get("cross")
        action_row.append(cancel_btn)
        keyboard.append(action_row)
        return {"inline_keyboard": keyboard}

    def unlock_builder_text(self):
        with self._lock:
            saved_pattern = self.saved_unlock_pattern or "CC"
            draft = list(self.unlock_draft)
            last_press_info = self.last_press_info
        cur = self.format_password_display(saved_pattern)
        draft_display = self.format_password_display("".join(draft))
        last_press = f"\n⚡️ Последнее нажатие: <code>{last_press_info}</code>" if last_press_info else ""
        return (
            "<b>🔓 Настройка жеста разблокировки Windows</b>\n\n"
            f"Текущий жест:\n<blockquote><b>{cur}</b></blockquote>\n\n"
            f"Новый жест:\n<blockquote><b>{draft_display if draft else 'Нажимай кнопку на корпусе или кнопки ниже'}</b></blockquote>\n"
            f"Шагов: {len(draft)} / 8 (минимум 2, по умолчанию 2 клика){last_press}\n\n"
            "<i>Этот жест вводится на кнопке для разблокировки Windows в течение 5 минут после морзе-включения.</i>"
        )

    def unlock_builder_markup(self):
        with self._lock:
            draft_len = len(self.unlock_draft)
        keyboard = [
            [
                {"text": "➕ CLICK (короткое)", "callback_data": "unlock_pat_add:C"},
                {"text": "➕ HOLD (длинное)", "callback_data": "unlock_pat_add:H"},
            ],
            [
                {"text": "↩ Убрать", "callback_data": "unlock_pat_back"},
                {"text": "🔄 Сброс (2 клика)", "callback_data": "unlock_pat_reset"},
            ],
        ]
        if draft_len >= 2:
            keyboard.append([{"text": "✅ Сохранить жест", "callback_data": "unlock_pat_save"}])
        keyboard.append([{"text": "✖ Отмена", "callback_data": "physical_button"}])
        return {"inline_keyboard": keyboard}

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
            self.ui.send_message(chat_id, "Не удалось отправить команду в ESP. MQTT недоступен.", reply_markup=self.physical_control_markup(), message_id=message_id)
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

    def handle_ack(self, ack_data, chat_id, on_state_change_cb=None):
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
            if result == "executed":
                if action_kind == "save":
                    self.saved_password = pending_val
                    self.mode = None
                    self.mode_started_at = 0.0
                    self.active_message_id = None
                    self.password_draft = []
                elif action_kind == "delete":
                    self.saved_password = None
                    self.mode = None
                    self.mode_started_at = 0.0
                    self.active_message_id = None
                    self.password_draft = []
                elif action_kind == "unlock_input":
                    self.esp_locked = False
                elif action_kind == "start_unlock_record":
                    self.mode = "record_unlock_pattern"
                    self.mode_started_at = time.time()
                    self.unlock_draft = list(self.saved_unlock_pattern or "CC")
                    self.last_press_info = None
                    text = self.unlock_builder_text()
                    markup = self.unlock_builder_markup()

        if action_kind == "start_unlock_record":
            if result == "executed":
                def remember_unlock_card(res):
                    if not res or not res.get("message_id"):
                        return
                    with self._lock:
                        if self.mode == "record_unlock_pattern":
                            self.active_message_id = res["message_id"]
                send_message_with_callback(
                    self.ui,
                    chat_id,
                    text,
                    remember_unlock_card,
                    reply_markup=markup,
                    message_id=pending_msg_id,
                )
            else:
                self.ui.send_message(
                    chat_id,
                    f"❌ ESP не включила режим записи жеста: {result}",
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
            if not eligible:
                pass
            else:
                self.physical_morse_unlock_eligible = False
                self.last_unlock_gesture_at = time.time()

        if not eligible:
            LOG.info("Unlock gesture rejected: %s", reason)
            self.ui.send_message(
                chat_id,
                f"⚠️ <b>Морзе-разблокировка отклонена</b>\n\n{reason}",
            )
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
                self.last_unlock_gesture_at = time.time()

        if not allowed:
            LOG.info("Unlock+Workspace gesture rejected: %s", reason)
            self.ui.send_message(
                chat_id,
                f"⚠️ <b>Морзе-разблокировка отклонена</b>\n\n{reason}",
            )
            return

        if self.on_state_change_cb:
            self.on_state_change_cb()
        LOG.info("Unlock+Workspace gesture validated! Triggering combo flow.")

        if self.on_trigger_unlock_and_workspace_cb:
            self.on_trigger_unlock_and_workspace_cb(chat_id)
        else:
            self.ui.send_message(chat_id, "🚀 <b>Жест разблокировки + рабочий сетап принят!</b>")

    def handle_event(self, event_data, chat_id):
        if not isinstance(event_data, dict):
            return
        event_type = event_data.get("event")
        now = time.time()

        if event_type == "press":
            kind = "CLICK" if event_data.get("kind") == "click" else "HOLD"
            duration = event_data.get("duration_ms", 0)
            symbol = "C" if kind == "CLICK" else "H"
            with self._lock:
                self.last_press_info = f"{kind.title()} ({duration} ms)"
                cur_mode = self.mode
                active_msg_id = self.active_message_id

            # 1. Diagnostics mode
            if cur_mode == "test":
                with self._lock:
                    self.input_entries.append(f"{kind.title()} {duration} ms")
                    self.input_entries = self.input_entries[-12:]
                    entries_snapshot = list(self.input_entries)
                    target_msg_id = self.input_message_id or self.active_message_id
                if target_msg_id:
                    text = "<b>🕹 Физическая кнопка — диагностика</b>\n\n" + "\n".join(entries_snapshot)
                    def remember_test_card(res):
                        if not res or not res.get("message_id"):
                            return
                        with self._lock:
                            if self.mode == "test" and (self.input_message_id or self.active_message_id) == target_msg_id:
                                self.input_message_id = res["message_id"]
                                self.active_message_id = res["message_id"]
                    send_message_with_callback(self.ui, chat_id, text, remember_test_card, reply_markup={"inline_keyboard": [self.ui.back_button("physical_button")]}, message_id=target_msg_id)
                return

            # 2. Live password recording mode via physical button
            if cur_mode == "record_password" and active_msg_id:
                with self._lock:
                    if len(self.password_draft) < 12:
                        self.password_draft.append(symbol)
                    text = self.password_record_text()
                    markup = self.password_record_markup()
                    msg_id = self.active_message_id
                def remember_password_card(res):
                    if not res or not res.get("message_id"):
                        return
                    with self._lock:
                        if self.mode == "record_password" and self.active_message_id == msg_id:
                            self.active_message_id = res["message_id"]
                send_message_with_callback(self.ui, chat_id, text, remember_password_card, reply_markup=markup, message_id=msg_id)
                return

            # 3. Live unlock pattern recording mode via physical button
            if cur_mode == "record_unlock_pattern" and active_msg_id:
                with self._lock:
                    if len(self.unlock_draft) < 8:
                        self.unlock_draft.append(symbol)
                    text = self.unlock_builder_text()
                    markup = self.unlock_builder_markup()
                    msg_id = self.active_message_id
                def remember_unlock_card(res):
                    if not res or not res.get("message_id"):
                        return
                    with self._lock:
                        if self.mode == "record_unlock_pattern" and self.active_message_id == msg_id:
                            self.active_message_id = res["message_id"]
                send_message_with_callback(self.ui, chat_id, text, remember_unlock_card, reply_markup=markup, message_id=msg_id)
                return

            # 4. Normal gesture recognition (only when not in configuration modes)
            trigger_action = None
            state_changed = False
            with self._lock:
                within_combo_window = (now - getattr(self, "last_unlock_gesture_at", 0.0) <= 6.0 and len(self.gesture_buffer) > 0)
                if not self.physical_morse_unlock_eligible and not within_combo_window:
                    return

                if self.physical_morse_unlock_eligible:
                    eligible, _ = self.is_morse_unlock_eligible(now=now)
                    if not eligible:
                        self.physical_morse_unlock_eligible = False
                        state_changed = True
                        trigger_action = "ineligible"

                if trigger_action != "ineligible":
                    # Track gesture buffer (keep only presses from last 6.0 seconds to allow 2 clicks + 2 holds)
                    old_buffer_len = len(self.gesture_buffer)
                    self.gesture_buffer = [(s, t) for (s, t) in self.gesture_buffer if now - t <= 6.0]
                    if len(self.gesture_buffer) < old_buffer_len or (now - getattr(self, "last_unlock_triggered_at", 0.0) > 6.0):
                        self.last_unlock_consumed_count = 0
                    self.gesture_buffer.append((symbol, now))

                    unlock_pattern = self.saved_unlock_pattern or "CC"
                    ws_pattern = unlock_pattern + "HH"

                    # 1. Check workspace combo pattern first (e.g. CCHH)
                    ws_len = len(ws_pattern)
                    if len(self.gesture_buffer) >= ws_len:
                        recent_ws = "".join(s for (s, t) in self.gesture_buffer[-ws_len:])
                        if recent_ws == ws_pattern:
                            self.gesture_buffer.clear()
                            self.last_unlock_consumed_count = 0
                            trigger_action = "unlock_and_workspace"

                    # 2. Check unlock pattern (e.g. CC)
                    if trigger_action is None:
                        pattern_len = len(unlock_pattern)
                        if len(self.gesture_buffer) >= pattern_len:
                            recent = "".join(s for (s, t) in self.gesture_buffer[-pattern_len:])
                            if recent == unlock_pattern:
                                consumed = getattr(self, "last_unlock_consumed_count", 0)
                                new_presses = len(self.gesture_buffer) - min(consumed, len(self.gesture_buffer))
                                if (now - getattr(self, "last_unlock_triggered_at", 0.0) > 3.0) and new_presses >= pattern_len:
                                    self.last_unlock_triggered_at = now
                                    self.last_unlock_consumed_count = len(self.gesture_buffer)
                                    trigger_action = "unlock"

            if state_changed and self.on_state_change_cb:
                self.on_state_change_cb()
            if trigger_action == "ineligible":
                return
            elif trigger_action == "unlock_and_workspace":
                self._handle_unlock_and_workspace_gesture_triggered(chat_id)
                return
            elif trigger_action == "unlock":
                self._handle_unlock_gesture_triggered(chat_id)

        elif event_type == "success":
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

        elif event_type == "one_click":
            LOG.info("Physical button 1-click relay triggered")
            return

        elif event_type == "test_timeout":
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
            self.ui.send_message(
                chat_id,
                "⌛ Диагностика физической кнопки завершена по таймауту (120 сек).",
                reply_markup=markup,
                message_id=target_msg_id,
            )

        elif event_type == "unlock_record_timeout":
            with self._lock:
                if self.mode != "record_unlock_pattern":
                    return
                target_msg_id = self.active_message_id
                self.mode = None
                self.mode_started_at = 0.0
                self.active_message_id = None
                markup = self.physical_control_markup()
            self.ui.send_message(
                chat_id,
                "⌛ Сессия записи жеста разблокировки на ESP завершена по таймауту (120 сек).",
                reply_markup=markup,
                message_id=target_msg_id,
            )

        elif event_type == "recorded":
            raw_seq = event_data.get("sequence")
            seq = raw_seq if isinstance(raw_seq, str) else ""
            with self._lock:
                if self.mode != "record_password" and self.active_message_id is None:
                    LOG.info("Ignoring late physical 'recorded' event after recording session closed")
                    return
                if seq:
                    self.password_draft = list(seq)
                target_seq = "".join(self.password_draft) or seq
                labels = self.format_password_display(target_seq)
                self.mode = None
                self.mode_started_at = 0.0
                self.last_press_info = None
                msg_id = self.active_message_id or None
                self.active_message_id = None
            draft_token = self.store_recorded_draft(target_seq)
            text = (
                f"<b>🎙 Пароль на кнопке зафиксирован ({len(target_seq)} шагов):</b>\n\n"
                f"<blockquote><b>{labels}</b></blockquote>\n\n"
                "Сохранить эту комбинацию в память ESP?"
            )
            markup = {
                "inline_keyboard": [
                    [{"text": "💾 Сохранить в ESP", "callback_data": f"physical_record_save:{draft_token}"}],
                    [{"text": "🔁 Натикать заново", "callback_data": "physical_record_begin"}],
                    self.ui.back_button("physical_button"),
                ]
            }
            self.ui.send_message(chat_id, text, reply_markup=markup, message_id=msg_id)

        elif event_type == "failed":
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

        elif event_type in {"locked", "record_too_short", "record_timeout"}:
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
            elif event_type in ("record_too_short", "record_timeout"):
                with self._lock:
                    if self.mode != "record_password" and self.active_message_id is None:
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
            markup = self.physical_control_markup()
            if event_type == "locked":
                markup = {"inline_keyboard": [[{"text": "✅ Это я — разблокировать", "callback_data": "physical_unlock"}], self.ui.back_button("physical_button")]}
            self.ui.send_message(chat_id, messages.get(event_type, event_type), reply_markup=markup)
