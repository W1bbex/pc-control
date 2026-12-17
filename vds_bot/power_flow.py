#!/usr/bin/env python3

import logging
import threading
import time
import uuid
from typing import Any, Optional

from . import power_unlock
from .power_state import (
    FLOW_STATE_FIELD_NAMES,
    FLOW_STATE_PATH,
    FLOW_TTL_SECONDS,
    OperationToken,
    PowerFlowStage,
    PowerFlowState,
    build_flow_snapshot,
    clear_persisted_flow_state,
    load_persisted_flow_state_result,
    save_persisted_flow_state,
)
from .power_transitions import (
    can_confirm_reboot,
    decide_powering_on_session,
    decide_unlocking_session,
    has_reboot_offline_signal,
    is_stale_graceful_shutdown,
    parse_graceful_shutdown_ts,
)
from .power_ui import (
    get_already_on_text,
    get_esp_offline_text,
    get_esp_send_failed_text,
    get_flow_timeout_card,
    get_reboot_done_card,
    get_reboot_failed_card,
    get_rebooting_card,
    get_setup_cancelled_card,
    get_unlock_cancelled_card,
    get_unlocking_markup,
    get_workspace_skipped_card,
    render_launch_card,
    resolve_target_mode_info,
)
from .telegram_delivery import get_delivery, send_message_with_callback

LOG = logging.getLogger("pc-control-bot.power_flow")


def _get_current_system_boot_id(mqtt: Any) -> Optional[str]:
    health = getattr(mqtt, "health", None)
    components = getattr(health, "components", None)
    if not isinstance(components, dict):
        return None
    comp = components.get("windows_system")
    boot_id = getattr(comp, "boot_id", None)
    return boot_id if isinstance(boot_id, str) and boot_id else None


class PowerFlowManager:
    flow_id: Optional[str]
    chat_id: Optional[int]
    stage: str
    message_id: Optional[int]
    created_at: float
    expires_at: float
    unlock_attempts: int
    pending_unlock_command_id: Optional[str]
    pending_unlock_sent_at: float
    active_workspace_id: Optional[str]
    workspace_card_msg_id: Optional[int]
    workspace_cancelled: bool
    auto_launch_workspace: bool
    auto_launch_game: bool
    target_game: Optional[str]
    target_game_vpn: Optional[str]
    target_workspace_vpn: Optional[str]
    reboot_with_unlock: bool
    reboot_started_at: float
    reboot_offline_detected: bool
    reboot_cmd_id: Optional[str]
    reboot_initial_boot_id: Optional[str]
    last_card_update_at: float
    win_online_at: Optional[float]
    logon_ready_at: Optional[float]
    unlocked_at: Optional[float]
    selecting_mode: bool

    def __init__(self, telegram_ui, mqtt_gateway, get_user_led_prefs=None):
        self.ui = telegram_ui
        self.mqtt = mqtt_gateway
        self.get_user_led_prefs = get_user_led_prefs
        self.on_workspace_start_cb = None
        self.on_game_start_cb = None
        self.on_workspace_timeout_cb = None
        self._starting_power_on = False
        self._unlock_dispatch_in_flight = False
        self._lock = threading.Lock()
        self._save_lock = threading.Lock()
        self._workspace_dispatch_lock = threading.Lock()
        self._operation_generation: int = 0
        self._active_token: Optional[OperationToken] = None
        self._reset_fields_locked()
        self.load_state()

    def _bump_generation_locked(self) -> int:
        self._operation_generation = getattr(self, "_operation_generation", 0) + 1
        return self._operation_generation

    def _issue_operation_token_locked(self, *, workspace_id: Optional[str] = None) -> OperationToken:
        gen = self._bump_generation_locked()
        if workspace_id is not None:
            self.active_workspace_id = workspace_id
        self.workspace_cancelled = False
        token = OperationToken(flow_id=self.flow_id, generation=gen, workspace_id=workspace_id)
        self._active_token = token
        return token

    def _current_token_locked(self) -> Optional[OperationToken]:
        active = getattr(self, "_active_token", None)
        if self.stage == PowerFlowStage.IDLE and self.flow_id is None and self.active_workspace_id is None:
            self._active_token = None
            return None
        if (
            isinstance(active, OperationToken)
            and active.flow_id == self.flow_id
            and active.workspace_id == self.active_workspace_id
        ):
            return active
        gen = self._bump_generation_locked()
        token = OperationToken(
            flow_id=self.flow_id,
            generation=gen,
            workspace_id=self.active_workspace_id,
        )
        self._active_token = token
        return token

    def current_operation_token(self) -> Optional[OperationToken]:
        """Return the immutable OperationToken for the active operation, or None when idle."""
        with self._lock:
            return self._current_token_locked()

    def is_current(self, token: Optional[OperationToken]) -> bool:
        """Return True when token still matches the active non-cancelled operation."""
        if token is None:
            return False
        with self._lock:
            cur = self._current_token_locked()
            if cur != token:
                return False
            if token.workspace_id is not None and (
                self.workspace_cancelled or self.stage != PowerFlowStage.WORKSPACE_RUNNING
            ):
                return False
            return True

    def cancel(self, token: Optional[OperationToken] = None) -> bool:
        """Mark the active workspace operation cancelled if token matches (or unconditionally when None)."""
        with self._lock:
            if token is not None and self._current_token_locked() != token:
                return False
            self.workspace_cancelled = True
            return True

    def _apply_state_locked(self, state: PowerFlowState, *, preserve_message_id: bool = False) -> None:
        current_mid = getattr(self, "message_id", None)
        for field_name in FLOW_STATE_FIELD_NAMES:
            if field_name == "message_id" and preserve_message_id and not state.message_id:
                setattr(self, field_name, current_mid)
            else:
                setattr(self, field_name, getattr(state, field_name))

    def _reset_fields_locked(
        self,
        *,
        stage: str = PowerFlowStage.IDLE,
        flow_id: Optional[str] = None,
        chat_id: Optional[int] = None,
        message_id: Optional[int] = None,
        preserve_message_id: bool = False,
    ) -> None:
        self._apply_state_locked(
            PowerFlowState(stage=stage, flow_id=flow_id, chat_id=chat_id, message_id=message_id),
            preserve_message_id=preserve_message_id,
        )
        gen = self._bump_generation_locked()
        self._active_token = (
            None
            if stage == PowerFlowStage.IDLE
            else OperationToken(flow_id=self.flow_id, generation=gen, workspace_id=self.active_workspace_id)
        )

    def load_state(self) -> None:
        try:
            result = load_persisted_flow_state_result(FLOW_STATE_PATH)
            if result.status == "missing":
                return
            if result.status == "read_error":
                LOG.warning("Skipping flow_state recovery due to read error: %s", result.error)
                return
            if result.status == "corrupt" or result.data is None:
                LOG.warning("Persisted flow_state is corrupt (%s). Resetting to IDLE.", result.error)
                self.reset_flow()
                return
            state = PowerFlowState.from_dict(result.data)
            if time.time() > state.expires_at:
                LOG.info("Persisted flow_state expired. Resetting to IDLE.")
                self.reset_flow()
                return

            with self._lock:
                self._apply_state_locked(state)
                self._current_token_locked()

            if self.stage == PowerFlowStage.UNLOCKING:
                LOG.info("Bot restarted during UNLOCKING. Pausing auto-retry, requiring user interaction.")
                self.stage = PowerFlowStage.UNLOCK_FAILED
                self.pending_unlock_command_id = None
                self.pending_unlock_sent_at = 0.0
                if self.chat_id and self.message_id:
                    try:
                        self.on_unlock_failed(self.chat_id, "Разблокировка была прервана перезапуском бота.")
                    except Exception as exc:
                        LOG.warning("Could not send unlock failed notification during startup: %s", exc)
                else:
                    self.save_state()
            elif self.stage == PowerFlowStage.WORKSPACE_RUNNING:
                LOG.warning("Bot restarted during WORKSPACE_RUNNING. Background thread was lost; resetting flow to IDLE.")
                self.reset_flow()

            LOG.info("Loaded active flow_state: stage=%s, message_id=%s", self.stage, self.message_id)
        except Exception:
            LOG.exception("Could not load flow_state.json")
            self.reset_flow()

    def _ensure_save_lock(self):
        if self._save_lock is None:
            self._save_lock = threading.Lock()
        return self._save_lock

    def save_state(self):
        with self._ensure_save_lock():
            with self._lock:
                data = build_flow_snapshot(self)
            return save_persisted_flow_state(data, FLOW_STATE_PATH)

    def reset_flow(
        self,
        *,
        expected_stage: Optional[str] = None,
        expected_flow_id: Optional[str] = None,
        expected_workspace_id: Optional[str] = None,
        expected_token: Optional[OperationToken] = None,
    ) -> bool:
        with self._ensure_save_lock():
            with self._lock:
                if expected_token is not None and self._current_token_locked() != expected_token:
                    return False
                if expected_stage is not None and self.stage != expected_stage:
                    return False
                if expected_flow_id is not None and self.flow_id != expected_flow_id:
                    return False
                if expected_workspace_id is not None and self.active_workspace_id != expected_workspace_id:
                    return False
                self._reset_fields_locked()
            clear_persisted_flow_state(FLOW_STATE_PATH)
            return True

    def _resolve_target_message(self, mid, flow_id):
        if mid or get_delivery(self.ui) is None:
            return mid
        return lambda: self.message_id if self.flow_id == flow_id else None

    def _configure_unlocking_flow_locked(self, now, *, chat_id=None, message_id=None):
        return power_unlock.configure_unlocking_flow_locked(self, now, chat_id=chat_id, message_id=message_id)

    def start_power_on(self, chat_id, message_id=None, *, vpn=None, game=None):
        now = time.time()
        with self._lock:
            waiting_expired = (
                self.stage == PowerFlowStage.WAITING_WORKSPACE_DECISION
                and self.expires_at > 0
                and now > self.expires_at
            )
            if waiting_expired:
                LOG.info("Expired WAITING_WORKSPACE_DECISION flow; allowing new start_power_on")
                self._reset_fields_locked()
            if (
                self.stage in (
                    PowerFlowStage.POWERING_ON,
                    PowerFlowStage.REBOOTING,
                    PowerFlowStage.UNLOCKING,
                    PowerFlowStage.WORKSPACE_RUNNING,
                    PowerFlowStage.WAITING_WORKSPACE_DECISION,
                )
                or self._starting_power_on
            ):
                LOG.warning("start_power_on ignored: a power or unlock flow is active (stage=%s)", self.stage)
                return
            self._starting_power_on = True
            mid = message_id or self.message_id

        try:
            if not self._request_power_on(chat_id, mid):
                return

            with self._lock:
                self._reset_fields_locked(
                    stage=PowerFlowStage.UNLOCKING if vpn else PowerFlowStage.POWERING_ON,
                    flow_id=str(uuid.uuid4()),
                    chat_id=chat_id,
                    message_id=message_id,
                    preserve_message_id=True,
                )
                self.auto_launch_workspace = bool(vpn and not game)
                self.auto_launch_game = bool(vpn and game)
                self.target_workspace_vpn = vpn if self.auto_launch_workspace else None
                self.target_game, self.target_game_vpn = (game, vpn) if self.auto_launch_game else (None, None)
                self.created_at = time.time()
                self.expires_at = self.created_at + FLOW_TTL_SECONDS
                self.last_card_update_at = self.created_at

            self.save_state()
            self._apply_optional_power_on_led()
        finally:
            with self._lock:
                self._starting_power_on = False

        self._update_launch_card(force=True, is_initial=True)

    def _apply_optional_power_on_led(self) -> None:
        try:
            led_state, user_color = self.get_user_led_prefs() if callable(self.get_user_led_prefs) else ("on", None)
            if led_state != "off":
                if user_color:
                    self.mqtt.publish_esp_action("LED_COLOR", value=user_color)
                else:
                    self.mqtt.publish_esp_action("LED_ON")
        except Exception:
            LOG.exception("Failed sending optional LED action on power on")

    def _request_power_on(self, chat_id, mid):
        pc_state = self.mqtt.health.evaluate_pc_state()
        state_str = getattr(getattr(pc_state, "state", None), "value", str(getattr(pc_state, "state", "")))
        markup = self.ui.power_menu_markup(
            pc_state=pc_state,
            session=self.mqtt.system_session,
            system_status=self.mqtt.system_status,
        )
        if state_str in ("READY", "DEGRADED", "LOCKED", "BOOTING") or self.mqtt.system_status == "online" or self.mqtt.desktop_status == "online":
            LOG.warning("start_power_on ignored: PC is already running (state=%s, system=%s)", state_str, self.mqtt.system_status)
            self.ui.send_message(chat_id, get_already_on_text(pc_state.label), reply_markup=markup)
            return False

        esp_status = getattr(self.mqtt, "esp_status", None)
        if esp_status != "online":
            LOG.warning("start_power_on rejected: ESP8266 is not online (status=%s)", esp_status)
            self.ui.send_message(chat_id, get_esp_offline_text(esp_status or "offline"), reply_markup=markup, message_id=mid)
            return False

        if not self.mqtt.publish_esp_action("PRESS"):
            LOG.error("Failed to publish PRESS command to ESP")
            self.ui.send_message(chat_id, get_esp_send_failed_text(), reply_markup=markup, message_id=mid)
            return False
        return True

    def _get_target_mode_info(self):
        return resolve_target_mode_info(
            auto_launch_workspace=self.auto_launch_workspace,
            auto_launch_game=self.auto_launch_game,
            target_workspace_vpn=self.target_workspace_vpn,
            target_game=self.target_game,
            target_game_vpn=self.target_game_vpn,
            stage=self.stage,
        )

    def _update_launch_card(self, force=False, is_initial=False, chat_id=None):
        now = time.time()
        with self._lock:
            if self.stage not in (PowerFlowStage.POWERING_ON, PowerFlowStage.UNLOCKING) or self.selecting_mode:
                return
            cid = chat_id or self.chat_id
            if not cid:
                return
            self.chat_id = cid
            mid = self.message_id
            flow_id = self.flow_id
            if not force and not is_initial and (now - self.last_card_update_at < 2.5):
                return

            created = self.created_at or now
            elapsed = max(0, int(now - created))
            target_mode, target_detail, target_label = self._get_target_mode_info()
            stage = self.stage
            win_elapsed = int(self.win_online_at - created) if self.win_online_at else None
            logon_elapsed = int(self.logon_ready_at - created) if self.logon_ready_at else None
            unlocked_elapsed = int(self.unlocked_at - created) if self.unlocked_at else None
            unlock_attempts = self.unlock_attempts
            auto_game = self.auto_launch_game
            auto_workspace = self.auto_launch_workspace
            self.last_card_update_at = now

        text, markup = render_launch_card(
            self.ui,
            stage=stage,
            elapsed=elapsed,
            session_status=getattr(self.mqtt, "system_session", "unknown"),
            system_status=getattr(self.mqtt, "system_status", "offline"),
            target_mode=target_mode,
            target_detail=target_detail,
            target_label=target_label,
            unlock_attempts=unlock_attempts,
            win_elapsed=win_elapsed,
            logon_elapsed=logon_elapsed,
            unlocked_elapsed=unlocked_elapsed,
            is_delayed=(elapsed >= 60),
            auto_game=auto_game,
            auto_workspace=auto_workspace,
        )

        def remember_card(res):
            if not res or not res.get("message_id") or mid:
                return
            updated_msg_id = False
            with self._lock:
                if self.flow_id == flow_id and self.stage != PowerFlowStage.IDLE and not self.message_id:
                    self.message_id = res["message_id"]
                    updated_msg_id = True
            if updated_msg_id:
                self.save_state()

        target_message = self._resolve_target_message(mid, flow_id)
        send_message_with_callback(self.ui, cid, text, remember_card, reply_markup=markup, message_id=target_message)

    def tick(self, now=None):
        now = time.time() if now is None else float(now)
        if self.check_timeout(now):
            return True
        with self._lock:
            stage = self.stage
        if stage in (PowerFlowStage.POWERING_ON, PowerFlowStage.UNLOCKING):
            self._update_launch_card(force=False)
        return False

    def _get_unlocking_markup(self):
        return get_unlocking_markup(auto_game=self.auto_launch_game, auto_workspace=self.auto_launch_workspace)

    def _configure_auto_launch(self, *, enable: bool, game: Optional[str], vpn: str, chat_id, message_id) -> None:
        now = time.time()
        with self._lock:
            if self.stage in (PowerFlowStage.WORKSPACE_RUNNING, PowerFlowStage.REBOOTING):
                LOG.info("Ignoring auto-launch update while stage=%s", self.stage)
                return
            if not enable:
                self.auto_launch_workspace = False
                cid = None
                already_unlocking = False
            else:
                already_unlocking = self._configure_unlocking_flow_locked(now, chat_id=chat_id, message_id=message_id)
                self.workspace_cancelled = False
                self.auto_launch_game = bool(game)
                self.auto_launch_workspace = not bool(game)
                if game:
                    self.target_game = str(game)
                    self.target_game_vpn = str(vpn)
                else:
                    self.target_workspace_vpn = str(vpn)
                cid = chat_id or self.chat_id
        self.save_state()
        if cid:
            self._update_launch_card(force=True, chat_id=cid)
            if not already_unlocking:
                self.check_and_trigger_unlock(cid)

    def set_auto_launch_workspace(self, enable=True, vpn="incy", chat_id=None, message_id=None):
        self._configure_auto_launch(enable=bool(enable), game=None, vpn=vpn, chat_id=chat_id, message_id=message_id)

    def set_auto_launch_game(self, game="gta5", vpn="incy", chat_id=None, message_id=None):
        self._configure_auto_launch(enable=True, game=game, vpn=vpn, chat_id=chat_id, message_id=message_id)

    def prepare_unlock_waiting(self, chat_id, auto_launch_workspace=False):
        now = time.time()
        with self._lock:
            self.flow_id = self.flow_id or str(uuid.uuid4())
            self.created_at = self.created_at or now
            self.expires_at = now + FLOW_TTL_SECONDS
            self.stage = PowerFlowStage.UNLOCKING
            self.unlock_attempts = 0
            self.pending_unlock_command_id = None
            self.workspace_cancelled = False
            if auto_launch_workspace:
                self.auto_launch_workspace = True
            self.chat_id = chat_id
        self.save_state()

    def start_direct_setup(self, chat_id, message_id=None, prefix="ws", reject_if_running=False):
        now = time.time()
        ws_id = f"{prefix}-{int(now)}"
        with self._lock:
            if reject_if_running and self.stage == PowerFlowStage.WORKSPACE_RUNNING:
                return None
            self.flow_id = self.flow_id or str(uuid.uuid4())
            self.created_at = self.created_at or now
            self.expires_at = now + FLOW_TTL_SECONDS
            self.chat_id = chat_id
            if message_id is not None:
                self.message_id = message_id
            self.stage = PowerFlowStage.WORKSPACE_RUNNING
            self._issue_operation_token_locked(workspace_id=ws_id)
        self.save_state()
        return ws_id

    def start_reboot_flow(
        self,
        chat_id,
        message_id=None,
        unlock=True,
        *,
        workspace_vpn=None,
        reboot_cmd_id=None,
        send_card=True,
    ):
        now = time.time()
        initial_boot_id = _get_current_system_boot_id(self.mqtt)
        with self._lock:
            self._reset_fields_locked(
                stage=PowerFlowStage.REBOOTING,
                flow_id=str(uuid.uuid4()),
                chat_id=chat_id,
                message_id=message_id,
            )
            self.reboot_with_unlock = bool(unlock)
            self.reboot_started_at = now
            self.reboot_cmd_id = reboot_cmd_id
            self.reboot_initial_boot_id = initial_boot_id
            self.created_at = now
            self.expires_at = now + FLOW_TTL_SECONDS
            self.target_workspace_vpn = workspace_vpn if unlock else None
            self.auto_launch_workspace = bool(self.target_workspace_vpn)
            _, workspace_vpn_label, _ = self._get_target_mode_info()
            flow_id = self.flow_id

        self.save_state()
        if send_card:
            text, markup = get_rebooting_card(unlock, workspace_vpn_label)
            self._send_flow_card(flow_id, chat_id, text, markup)
        return flow_id

    def send_rebooting_card(self, flow_id=None):
        with self._lock:
            if self.stage != PowerFlowStage.REBOOTING or (flow_id is not None and self.flow_id != flow_id):
                return False
            active_flow_id = self.flow_id
            chat_id = self.chat_id
            unlock = self.reboot_with_unlock
            _, workspace_vpn_label, _ = self._get_target_mode_info()

        text, markup = get_rebooting_card(unlock, workspace_vpn_label)
        self._send_flow_card(active_flow_id, chat_id, text, markup)
        return True

    def _send_flow_card(self, flow_id, chat_id, text, markup):
        def remember_card(res):
            if res and res.get("message_id"):
                with self._lock:
                    if self.flow_id != flow_id:
                        return
                    self.message_id = res["message_id"]
                self.save_state()

        with self._lock:
            mid = self.message_id
        send_message_with_callback(self.ui, chat_id, text, remember_card, reply_markup=markup, message_id=mid)

    def start_manual_unlock(self, chat_id, message_id=None, auto_launch_workspace=False, *, workspace_vpn=None):
        already_in_flight = False
        with self._lock:
            if self.stage == PowerFlowStage.UNLOCKING and self.pending_unlock_command_id:
                already_in_flight = True
                if auto_launch_workspace:
                    self.auto_launch_workspace = True
                    self.auto_launch_game = False
                    self.target_workspace_vpn = workspace_vpn or self.target_workspace_vpn
            else:
                self._reset_fields_locked(
                    stage=PowerFlowStage.UNLOCKING,
                    flow_id=str(uuid.uuid4()),
                    chat_id=chat_id,
                    message_id=message_id,
                )
                self.created_at = time.time()
                self.expires_at = self.created_at + FLOW_TTL_SECONDS
                self.auto_launch_workspace = bool(auto_launch_workspace)
                self.target_workspace_vpn = workspace_vpn if auto_launch_workspace else None
            flow_id = self.flow_id
            existing_mid = self.message_id

        if already_in_flight:
            LOG.info("Manual unlock requested while an unlock command is already in-flight. Ignoring duplicate trigger.")
            if auto_launch_workspace:
                self.save_state()
            self.ui.send_message(
                chat_id,
                "<b>🔐 Разблокировка уже выполняется...</b>\n\nОжидаю подтверждения от Windows.",
                reply_markup=None,
                message_id=message_id or existing_mid,
            )
            return

        self.save_state()
        text = (
            "<b>🔐 Ожидаю экран входа Windows...</b>\n\n"
            "Как только система сообщит о готовности к вводу, будет передан пароль."
        )
        self._send_flow_card(flow_id, chat_id, text, self._get_unlocking_markup())
        self.check_and_trigger_unlock(chat_id)

    def check_and_trigger_unlock(self, chat_id):
        power_unlock.check_and_trigger_unlock(self, chat_id, time.time())

    def _claim_unlock_attempt(self, now):
        return power_unlock.claim_unlock_attempt(self, now)

    def _dispatch_unlock(self, now):
        power_unlock.dispatch_unlock(self, now)

    def handle_unlock_timeout(self, cmd_id, fallback_chat_id=0):
        power_unlock.handle_unlock_timeout(self, cmd_id, fallback_chat_id=fallback_chat_id)

    def handle_unlock_decision(self, choice, chat_id, message_id=None):
        power_unlock.handle_unlock_decision(self, choice, chat_id, time.time(), message_id=message_id)

    def on_unlock_success(self, chat_id, manual=False):
        power_unlock.on_unlock_success(self, chat_id, time.time(), manual=manual)

    def on_unlock_failed(self, chat_id, reason):
        power_unlock.on_unlock_failed(self, chat_id, reason)

    def handle_ack(self, ack_data):
        if not isinstance(ack_data, dict):
            return
        cmd_id = ack_data.get("id")
        result = ack_data.get("result")
        raw_data = ack_data.get("data")
        data = raw_data if isinstance(raw_data, dict) else {}
        if result == "duplicate_ignored":
            LOG.debug("Ignoring duplicate_ignored unlock ACK (cmd_id=%s)", cmd_id)
            return

        matched = False
        reboot_failed_reason = None
        attempts = 0
        cid = 0
        mid = None
        with self._lock:
            if self.stage == PowerFlowStage.REBOOTING and cmd_id and cmd_id == self.reboot_cmd_id:
                if result == "executed":
                    self.reboot_cmd_id = None
                elif result not in ("progress", "duplicate_ignored"):
                    cid = self.chat_id or 0
                    mid = self.message_id
                    err = data.get("error")
                    reboot_failed_reason = str(err) if err else f"Ответ агента: {result}"
            elif self.stage == PowerFlowStage.UNLOCKING and cmd_id and cmd_id == self.pending_unlock_command_id:
                self.pending_unlock_command_id = None
                matched = True
                if result == "busy" and self.unlock_attempts > 0:
                    self.unlock_attempts -= 1
                attempts = self.unlock_attempts
                cid = self.chat_id or 0
                mid = self.message_id

        if reboot_failed_reason is not None:
            LOG.warning("Reboot command %s rejected: %s", cmd_id, reboot_failed_reason)
            self.reset_flow()
            if cid:
                text, markup = get_reboot_failed_card(reboot_failed_reason, self.ui.back_button)
                self.ui.send_message(cid, text, reply_markup=markup, message_id=mid)
            return

        if matched:
            power_unlock.handle_unlock_ack_result(self, result, data, attempts, cid, mid)

    def on_graceful_shutdown(self, event_ts=None, is_retained=False):
        """Handle Windows graceful_shutdown without discarding active reboot or newer flows."""
        if is_retained:
            LOG.debug("Ignoring retained graceful_shutdown event in PowerFlowManager")
            return False

        parsed_ts = parse_graceful_shutdown_ts(event_ts)
        save_needed = False
        should_reset = False
        with self._lock:
            if self.stage == PowerFlowStage.IDLE:
                return True
            flow_started_at = max(float(self.created_at or 0.0), float(self.reboot_started_at or 0.0))
            if is_stale_graceful_shutdown(parsed_ts, flow_started_at):
                LOG.info(
                    "Ignoring stale graceful_shutdown event (event_ts=%.2f < flow_started_at=%.2f)",
                    parsed_ts,
                    flow_started_at,
                )
                return False
            if self.stage == PowerFlowStage.REBOOTING:
                if not self.reboot_offline_detected:
                    self.reboot_offline_detected = True
                    save_needed = True
                LOG.info("Graceful shutdown received during REBOOTING; preserving reboot flow and awaiting new boot.")
            else:
                should_reset = True

        if save_needed:
            self.save_state()
        elif should_reset:
            self.reset_flow()
        return True

    def _record_boot_milestones_locked(self, sys_status, session, now):
        if sys_status == "online" and not self.win_online_at:
            self.win_online_at = now
        if session in {"login_screen", "locked", "unlocked"} and not self.logon_ready_at:
            self.logon_ready_at = now
        if session == "unlocked" and not self.unlocked_at:
            self.unlocked_at = now

    def _step_reboot_session_locked(self, sys_status, session, now):
        save_needed = False
        raw_mqtt_online = getattr(self.mqtt, "mqtt_online", True)
        mqtt_online = False if raw_mqtt_online is False else True
        health = getattr(self.mqtt, "health", None)
        if mqtt_online and hasattr(health, "get_status"):
            broker_status = health.get_status("mqtt_broker")
            if isinstance(broker_status, str) and broker_status != "online":
                mqtt_online = False

        if has_reboot_offline_signal(sys_status, session, mqtt_online=mqtt_online):
            if not self.reboot_offline_detected:
                self.reboot_offline_detected = True
                LOG.info("Reboot flow: offline state confirmed.")
                save_needed = True
            if sys_status == "offline":
                return "return", None, save_needed

        cur_boot_id = _get_current_system_boot_id(self.mqtt)
        boot_id_changed = bool(cur_boot_id and self.reboot_initial_boot_id and cur_boot_id != self.reboot_initial_boot_id)
        same_boot_id = bool(cur_boot_id and self.reboot_initial_boot_id and cur_boot_id == self.reboot_initial_boot_id)
        if not can_confirm_reboot(
            sys_status,
            session,
            self.reboot_offline_detected,
            now - self.reboot_started_at,
            boot_id_changed=boot_id_changed,
            same_boot_id=same_boot_id,
        ):
            return "return", None, save_needed

        LOG.info("PC returned online after reboot (session=%s, unlock=%s)", session, self.reboot_with_unlock)
        mid = self.message_id
        if self.reboot_with_unlock:
            self.stage = PowerFlowStage.UNLOCKING
            self.unlock_attempts = 0
            self.pending_unlock_command_id = None
            return ("unlock_success" if session == "unlocked" else "reboot_unlock_wait"), mid, True
        self.stage = PowerFlowStage.IDLE
        return "reboot_done", mid, save_needed

    def _step_system_session_locked(self, sys_status, session, now):
        self._record_boot_milestones_locked(sys_status, session, now)

        if self.stage == PowerFlowStage.POWERING_ON:
            action, update_power_card = decide_powering_on_session(
                session,
                auto_launch_workspace=bool(self.auto_launch_workspace),
                auto_launch_game=bool(self.auto_launch_game),
                selecting_mode=bool(self.selecting_mode),
            )
            return action, None, False, update_power_card

        if self.stage == PowerFlowStage.REBOOTING:
            action, mid, save_needed = self._step_reboot_session_locked(sys_status, session, now)
            return action, mid, save_needed, False

        if self.stage == PowerFlowStage.UNLOCKING:
            action, waiting_boot = decide_unlocking_session(
                session,
                pending_unlock_command_id=self.pending_unlock_command_id,
                unlock_attempts=self.unlock_attempts,
            )
            if waiting_boot:
                LOG.info("PC boot session '%s' reported, waiting for login_screen/locked...", session)
            return action, None, False, False

        if self.stage == PowerFlowStage.UNLOCK_FAILED and session == "unlocked":
            LOG.info("Session became unlocked manually after unlock failure, auto-recovering power flow")
            return "unlock_success_manual", None, False, False

        return None, None, False, False

    def _dispatch_session_action(self, action, chat_id, mid, session):
        if action == "unlock_success":
            self.on_unlock_success(chat_id)
        elif action == "unlock_success_manual":
            self.on_unlock_success(chat_id, manual=True)
        elif action == "unlock_fail":
            self.on_unlock_failed(chat_id, "Не удалось разблокировать Windows за 2 попытки.")
        elif action == "check_unlock":
            self.check_and_trigger_unlock(chat_id)
        elif action == "reboot_unlock_wait":
            text = (
                "<b>ПК перезагрузился!</b>\n\n"
                "Ожидаю готовность экрана входа Windows для ввода пароля..."
            )
            self.ui.send_message(chat_id, text, reply_markup=self._get_unlocking_markup(), message_id=mid)
            self.check_and_trigger_unlock(chat_id)
        elif action == "reboot_done":
            text, markup = get_reboot_done_card(session, self.ui.back_button)
            self.ui.send_message(chat_id, text, reply_markup=markup, message_id=mid)
            self.reset_flow()

    def on_system_session_update(self, session, chat_id):
        """
        CRITICAL: Sole proof of unlocked session is system_session == 'unlocked'.
        desktop-agent online status is NEVER used as proof of session unlock.
        """
        now = time.time()
        sys_status = getattr(self.mqtt, "system_status", "unknown")
        if session == "unlocked" and sys_status != "online":
            return

        with self._lock:
            LOG.info(
                "on_system_session_update: session=%s, stage=%s, pending_cmd=%s, attempts=%d",
                session,
                self.stage,
                self.pending_unlock_command_id,
                self.unlock_attempts,
            )
            action, mid, save_needed, update_power_card = self._step_system_session_locked(sys_status, session, now)

        if update_power_card:
            self._update_launch_card(force=True)
        if save_needed:
            self.save_state()
        if action and action != "return":
            self._dispatch_session_action(action, chat_id, mid, session)

    def handle_unlock_retry(self, chat_id):
        self.handle_unlock_decision("flow_unlock_retry", chat_id)

    def handle_unlock_cancel(self, chat_id):
        with self._lock:
            mid = self.message_id
        text, markup = get_unlock_cancelled_card(self.ui.back_button)
        self.ui.send_message(chat_id, text, reply_markup=markup, message_id=mid)
        self.reset_flow()

    def handle_workspace_decision(self, choice, chat_id, runner_func, message_id=None):
        if choice == "flow_workspace_no":
            with self._lock:
                mid = self.message_id or message_id
            text, markup = get_workspace_skipped_card(self.ui.back_button)
            self.ui.send_message(chat_id, text, reply_markup=markup, message_id=mid)
            self.reset_flow()
            return

        if choice == "flow_workspace_yes":
            with self._lock:
                self.stage = PowerFlowStage.WORKSPACE_RUNNING
                ws_id = f"ws-{int(time.time())}"
                self._issue_operation_token_locked(workspace_id=ws_id)
                mid = self.message_id
            self.save_state()
            runner_func(chat_id, card_message_id=mid, workspace_id=ws_id)

    def cancel_workspace(self, chat_id, *, expected_token: Optional[OperationToken] = None):
        dispatch_lock = getattr(self, "_workspace_dispatch_lock", None)
        if dispatch_lock is None:
            dispatch_lock = threading.Lock()
            self._workspace_dispatch_lock = dispatch_lock
        with dispatch_lock:
            with self._lock:
                if expected_token is not None and self._current_token_locked() != expected_token:
                    return False
                self.workspace_cancelled = True
                ws_id = self.active_workspace_id
                mid = self.message_id or self.workspace_card_msg_id
            if ws_id:
                sent_id = self.mqtt.publish_desktop_action("cancel_workspace", {"workspace_id": ws_id})
                delivered = bool(sent_id)
                if not delivered:
                    LOG.warning("Failed to publish cancel_workspace for %s (MQTT offline or publish error)", ws_id)
            else:
                delivered = False
                LOG.warning("Cannot deliver cancel_workspace: active_workspace_id is missing (flow reset or incomplete restore)")

        text, markup = get_setup_cancelled_card(
            bool(ws_id and str(ws_id).startswith("game")),
            self.ui.back_button,
            delivered=delivered,
        )
        self.ui.send_message(chat_id, text, reply_markup=markup, message_id=mid)

    def check_timeout(self, now=None):
        """
        Runtime watchdog called periodically (e.g. from scheduler_tick).
        If an active power/unlock flow has exceeded FLOW_TTL_SECONDS,
        it is cleanly expired, resetting to IDLE and notifying the user.
        """
        now = time.time() if now is None else float(now)
        with self._lock:
            if self.stage == PowerFlowStage.IDLE:
                return False
            if not (self.expires_at > 0 and now > self.expires_at):
                return False

            flow_id = self.flow_id
            stage_at_timeout = self.stage
            created_at = self.created_at
            expires_at = self.expires_at
            chat_id = self.chat_id
            msg_id = self.message_id
            ws_id = self.active_workspace_id
            timeout_token = self._current_token_locked()
            if stage_at_timeout == PowerFlowStage.WORKSPACE_RUNNING:
                self.workspace_cancelled = True

        LOG.warning(
            "PowerFlowManager: flow %s expired at stage %s (created_at=%.1f, expires_at=%.1f, now=%.1f)",
            flow_id,
            stage_at_timeout,
            created_at,
            expires_at,
            now,
        )
        if stage_at_timeout == PowerFlowStage.WORKSPACE_RUNNING:
            if callable(self.on_workspace_timeout_cb):
                try:
                    self.on_workspace_timeout_cb()
                except Exception:
                    LOG.exception("Failed invoking on_workspace_timeout_cb")
            if ws_id:
                try:
                    self.mqtt.publish_desktop_action("cancel_workspace", {"workspace_id": ws_id})
                except Exception:
                    LOG.exception("Failed publishing cancel_workspace on flow timeout")
        if timeout_token is not None:
            self.reset_flow(expected_token=timeout_token)
        else:
            self.reset_flow(expected_flow_id=flow_id, expected_stage=stage_at_timeout)

        if chat_id:
            try:
                text, markup = get_flow_timeout_card(stage_at_timeout == PowerFlowStage.REBOOTING, self.ui.back_button)
                self.ui.send_message(chat_id, text, reply_markup=markup, message_id=msg_id)
            except Exception:
                LOG.exception("Failed to send flow timeout notification to chat %s", chat_id)
        return True
