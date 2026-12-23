#!/usr/bin/env python3
"""Power Flow Orchestrator & OperationToken Coordinator."""

from __future__ import annotations

import logging
import threading
import time
from typing import Any

from . import power_effects, power_session_flow, power_unlock
from .power_state import (
    FLOW_STATE_FIELD_NAMES,
    FLOW_STATE_PATH,
    OperationToken,
    PowerFlowState,
    build_flow_snapshot,
    clear_persisted_flow_state,
    load_persisted_flow_state_result,
    plan_startup_recovery,
    save_persisted_flow_state,
)
from .power_state import (
    PowerFlowStage as PowerFlowStage,
)
from .power_transitions import checked_stage
from .power_ui import (
    get_unlock_cancelled_card,
    get_workspace_skipped_card,
)
from .telegram_delivery import get_delivery

LOG = logging.getLogger("pc-control-bot.power_flow")


class PowerFlowManager:
    flow_id: str | None
    chat_id: int | None
    stage: str
    message_id: int | None
    created_at: float
    expires_at: float
    unlock_attempts: int
    pending_unlock_command_id: str | None
    pending_unlock_sent_at: float
    active_workspace_id: str | None
    workspace_card_msg_id: int | None
    workspace_cancelled: bool
    auto_launch_workspace: bool
    auto_launch_game: bool
    target_game: str | None
    target_game_vpn: str | None
    target_workspace_vpn: str | None
    reboot_with_unlock: bool
    reboot_started_at: float
    reboot_offline_detected: bool
    reboot_cmd_id: str | None
    reboot_initial_boot_id: str | None
    last_card_update_at: float
    win_online_at: float | None
    logon_ready_at: float | None
    unlocked_at: float | None
    selecting_mode: bool

    def __init__(self, telegram_ui: Any, mqtt_gateway: Any, get_user_led_prefs: Any = None) -> None:
        self.ui = telegram_ui
        self.mqtt = mqtt_gateway
        self.get_user_led_prefs = get_user_led_prefs
        self.on_workspace_start_cb: Any = None
        self.on_game_start_cb: Any = None
        self.on_workspace_timeout_cb: Any = None
        self._starting_power_on = False
        self._unlock_dispatch_in_flight = False
        self._lock = threading.Lock()
        self._save_lock = threading.Lock()
        self._workspace_dispatch_lock = threading.Lock()
        self._operation_generation: int = 0
        self._active_token: OperationToken | None = None
        self._reset_fields_locked()
        self.load_state()

    def _bump_generation_locked(self) -> int:
        self._operation_generation = getattr(self, "_operation_generation", 0) + 1
        return self._operation_generation

    def _issue_operation_token_locked(self, *, workspace_id: str | None = None) -> OperationToken:
        gen = self._bump_generation_locked()
        if workspace_id is not None:
            self.active_workspace_id = workspace_id
        self.workspace_cancelled = False
        token = OperationToken(flow_id=self.flow_id, generation=gen, workspace_id=workspace_id)
        self._active_token = token
        return token

    def _current_token_locked(self) -> OperationToken | None:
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

    def current_operation_token(self) -> OperationToken | None:
        """Return the immutable OperationToken for the active operation, or None when idle."""
        with self._lock:
            return self._current_token_locked()

    def owns_operation(self, token: OperationToken, stage: str) -> bool:
        """Check ownership even when cancellation is in progress."""
        with self._lock:
            return self.stage == stage and self._current_token_locked() == token

    def owns_reset_card(self, token: OperationToken) -> bool:
        """A terminal card belongs only to the reset immediately following this operation."""
        with self._lock:
            return self.stage == PowerFlowStage.IDLE and self._operation_generation == token.generation + 1

    def is_current(self, token: OperationToken | None) -> bool:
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

    def cancel(self, token: OperationToken | None = None) -> bool:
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
        flow_id: str | None = None,
        chat_id: int | None = None,
        message_id: int | None = None,
        preserve_message_id: bool = False,
    ) -> None:
        initial = checked_stage(PowerFlowStage.IDLE, PowerFlowStage(stage))
        self._apply_state_locked(
            PowerFlowState(stage=initial, flow_id=flow_id, chat_id=chat_id, message_id=message_id),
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
            plan = plan_startup_recovery(state, time.time())
            if plan.action == "reset_expired":
                LOG.info("Persisted flow_state expired. Resetting to IDLE.")
                self.reset_flow()
                return

            with self._lock:
                self._apply_state_locked(state)
                self._current_token_locked()

            if plan.action == "pause_unlock_failed":
                LOG.info("Bot restarted during UNLOCKING. Pausing auto-retry, requiring user interaction.")
                self.stage = checked_stage(self.stage, PowerFlowStage.UNLOCK_FAILED)
                self.pending_unlock_command_id = None
                self.pending_unlock_sent_at = 0.0
                if plan.notify_unlock_interrupted:
                    try:
                        self.on_unlock_failed(self.chat_id, "Разблокировка была прервана перезапуском бота.")
                    except Exception as exc:
                        LOG.warning("Could not send unlock failed notification during startup: %s", exc)
                else:
                    self.save_state()
            elif plan.action == "reset_workspace_lost":
                LOG.warning("Bot restarted during WORKSPACE_RUNNING. Background thread was lost; resetting flow to IDLE.")
                self.reset_flow()

            LOG.info("Loaded active flow_state: stage=%s, message_id=%s", self.stage, self.message_id)
        except Exception:
            LOG.exception("Could not load flow_state.json")
            self.reset_flow()

    def save_state(self) -> Any:
        with self._save_lock:
            with self._lock:
                data = build_flow_snapshot(self)
            return save_persisted_flow_state(data, FLOW_STATE_PATH)

    def reset_flow(
        self,
        *,
        expected_stage: str | None = None,
        expected_flow_id: str | None = None,
        expected_workspace_id: str | None = None,
        expected_token: OperationToken | None = None,
    ) -> bool:
        with self._save_lock:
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

    @property
    def workspace_dispatch_lock(self) -> threading.Lock:
        return self._workspace_dispatch_lock

    def set_selecting_mode(self, value: bool, *, require_msg_id: int | None = None) -> None:
        with self._lock:
            if require_msg_id is not None and (not require_msg_id or self.message_id != require_msg_id):
                return
            self.selecting_mode = value

    def set_workspace_card_message_id(self, msg_id: int | None) -> None:
        with self._lock:
            if not self.message_id:
                self.message_id = msg_id
            self.workspace_card_msg_id = msg_id

    def get_message_id(self) -> int | None:
        with self._lock:
            return self.message_id

    def record_flow_card_message_id(
        self,
        flow_id: str | None,
        message_id: int,
        *,
        only_when_empty: bool = False,
    ) -> bool:
        with self._lock:
            if self.flow_id != flow_id:
                return False
            if only_when_empty and (self.stage == PowerFlowStage.IDLE or self.message_id):
                return False
            self.message_id = message_id
            return True

    def resolve_target_message(self, mid: int | None, flow_id: str | None) -> Any:
        if mid or get_delivery(self.ui) is None:
            return mid
        return lambda: self.message_id if self.flow_id == flow_id else None

    def snapshot_launch_card(
        self, now: float, *, force: bool = False, is_initial: bool = False, chat_id: Any = None,
    ) -> dict[str, Any] | None:
        return power_effects.snapshot_launch_card(
            self, now, force=force, is_initial=is_initial, chat_id=chat_id,
        )

    def cancel_active_workspace(
        self, *, expected_token: OperationToken | None = None
    ) -> tuple[bool, str | None, int | None]:
        with self._lock:
            if expected_token is not None and self._current_token_locked() != expected_token:
                return False, None, None
            self.workspace_cancelled = True
            return True, self.active_workspace_id, self.message_id or self.workspace_card_msg_id

    def get_unlock_check_snapshot(self) -> tuple[str, str | None, int]:
        with self._lock:
            return self.stage, self.pending_unlock_command_id, self.unlock_attempts

    def claim_unlock_attempt_state(self, now: float) -> tuple[bool, str | None]:
        return power_unlock.claim_unlock_attempt_state(self, now)

    def begin_unlock_command(self, cmd_id: str, now: float) -> bool:
        return power_unlock.begin_unlock_command(self, cmd_id, now)

    def rollback_unlock_command(self, cmd_id: str) -> None:
        power_unlock.rollback_unlock_command(self, cmd_id)

    def finish_unlock_dispatch(self) -> None:
        with self._lock:
            self._unlock_dispatch_in_flight = False

    def clear_timed_out_unlock(
        self,
        cmd_id: str,
        fallback_chat_id: int,
        *,
        system_online: bool,
        session_ready: bool,
    ) -> tuple[int | None, bool, int]:
        return power_unlock.clear_timed_out_unlock(
            self, cmd_id, fallback_chat_id, system_online=system_online, session_ready=session_ready,
        )

    def snapshot_skip_unlock(self, message_id: int | None) -> tuple[int | None, str]:
        with self._lock:
            return self.message_id or message_id, self.stage

    def apply_unlock_decision_state(self, choice: str, chat_id: int, now: float) -> bool | None:
        return power_unlock.apply_unlock_decision_state(self, choice, chat_id, now)

    def prepare_unlock_success_state(
        self, now: float
    ) -> tuple[tuple[str, str | None, int | None, str | None, str | None, str | None], OperationToken | None] | None:
        return power_unlock.prepare_unlock_success_state(self, now)

    def get_active_workspace_card_id(
        self,
        flow_id: str | None,
        ws_id: str,
        op_token: OperationToken | None,
    ) -> tuple[bool, int | None]:
        with self._lock:
            if op_token is not None:
                if self._current_token_locked() != op_token or self.workspace_cancelled:
                    return False, None
            elif self.flow_id != flow_id or self.active_workspace_id != ws_id or self.stage != PowerFlowStage.WORKSPACE_RUNNING:
                return False, None
            return True, self.message_id

    def mark_unlock_failed_state(self) -> tuple[int | None, str | None] | None:
        return power_unlock.mark_unlock_failed_state(self)

    def start_power_on(self, chat_id: int, message_id: int | None = None, *, vpn: str | None = None, game: str | None = None) -> None:
        power_effects.start_power_on(self, chat_id, message_id=message_id, vpn=vpn, game=game)

    def update_launch_card(self, force: bool = False, is_initial: bool = False, chat_id: int | None = None) -> None:
        power_effects.update_launch_card(self, time.time(), force=force, is_initial=is_initial, chat_id=chat_id)

    def tick(self, now: float | None = None) -> bool:
        now = time.time() if now is None else float(now)
        if self.check_timeout(now):
            return True
        with self._lock:
            stage = self.stage
        if stage in (PowerFlowStage.POWERING_ON, PowerFlowStage.UNLOCKING):
            self.update_launch_card(force=False)
        return False

    def _configure_auto_launch(self, *, enable: bool, game: str | None, vpn: str, chat_id: int | None, message_id: int | None) -> None:
        power_effects.configure_auto_launch(
            self, enable=enable, game=game, vpn=vpn, chat_id=chat_id, message_id=message_id,
        )

    def set_auto_launch_workspace(self, enable: bool = True, vpn: str = "incy", chat_id: int | None = None, message_id: int | None = None) -> None:
        self._configure_auto_launch(enable=bool(enable), game=None, vpn=vpn, chat_id=chat_id, message_id=message_id)

    def set_auto_launch_game(self, game: str = "gta5", vpn: str = "incy", chat_id: int | None = None, message_id: int | None = None) -> None:
        self._configure_auto_launch(enable=True, game=game, vpn=vpn, chat_id=chat_id, message_id=message_id)

    def prepare_unlock_waiting(self, chat_id: int, auto_launch_workspace: bool = False) -> None:
        power_unlock.prepare_unlock_waiting(self, chat_id, auto_launch_workspace=auto_launch_workspace)

    def start_direct_setup(self, chat_id: int, message_id: int | None = None, prefix: str = "ws", reject_if_running: bool = False) -> str | None:
        return power_effects.start_direct_setup(
            self, chat_id, message_id=message_id, prefix=prefix, reject_if_running=reject_if_running,
        )

    def start_reboot_flow(
        self, chat_id: int, message_id: int | None = None, unlock: bool = True, *, workspace_vpn: str | None = None, reboot_cmd_id: str | None = None, send_card: bool = True,
    ) -> str | None:
        return power_effects.start_reboot_flow(
            self, chat_id, message_id=message_id, unlock=unlock,
            workspace_vpn=workspace_vpn, reboot_cmd_id=reboot_cmd_id, send_card=send_card,
        )

    def send_rebooting_card(self, flow_id: str | None = None) -> bool:
        return power_effects.send_rebooting_card(self, flow_id=flow_id)

    def start_manual_unlock(self, chat_id: int, message_id: int | None = None, auto_launch_workspace: bool = False, *, workspace_vpn: str | None = None) -> None:
        power_effects.start_manual_unlock(
            self, chat_id, message_id=message_id,
            auto_launch_workspace=auto_launch_workspace, workspace_vpn=workspace_vpn,
        )

    def check_and_trigger_unlock(self, chat_id: int) -> None:
        power_unlock.check_and_trigger_unlock(self, chat_id, time.time())

    def handle_unlock_timeout(self, cmd_id: str, fallback_chat_id: int = 0) -> None:
        power_unlock.handle_unlock_timeout(self, cmd_id, fallback_chat_id=fallback_chat_id)

    def handle_unlock_decision(self, choice: str, chat_id: int, message_id: int | None = None) -> None:
        power_unlock.handle_unlock_decision(self, choice, chat_id, time.time(), message_id=message_id)

    def on_unlock_success(self, chat_id: int, manual: bool = False) -> None:
        power_unlock.on_unlock_success(self, chat_id, time.time(), manual=manual)

    def on_unlock_failed(self, chat_id: Any, reason: str) -> None:
        power_unlock.on_unlock_failed(self, chat_id, reason)

    def handle_ack(self, ack_data: Any) -> None:
        power_session_flow.handle_ack(self, ack_data)

    def on_graceful_shutdown(self, event_ts: Any = None, is_retained: bool = False) -> bool:
        """Handle Windows graceful_shutdown without discarding active reboot or newer flows."""
        return power_session_flow.on_graceful_shutdown(self, event_ts=event_ts, is_retained=is_retained)

    def on_system_session_update(self, session: Any, chat_id: int) -> None:
        """
        CRITICAL: Sole proof of unlocked session is system_session == 'unlocked'.
        desktop-agent online status is NEVER used as proof of session unlock.
        """
        power_session_flow.on_system_session_update(self, session, chat_id)

    def handle_unlock_retry(self, chat_id: int) -> None:
        self.handle_unlock_decision("flow_unlock_retry", chat_id)

    def handle_unlock_cancel(self, chat_id: int) -> None:
        with self._lock:
            op_token = self._current_token_locked()
            mid = self.message_id
        text, markup = get_unlock_cancelled_card(self.ui.templates.back_button)
        self.ui.send_message(chat_id, text, reply_markup=markup, message_id=mid)
        if op_token is not None:
            self.reset_flow(expected_token=op_token)
        else:
            self.reset_flow()

    def handle_workspace_decision(self, choice: str, chat_id: int, runner_func: Any, message_id: int | None = None) -> None:
        if choice == "flow_workspace_no":
            with self._lock:
                op_token = self._current_token_locked()
                mid = self.message_id or message_id
            text, markup = get_workspace_skipped_card(self.ui.templates.back_button)
            self.ui.send_message(chat_id, text, reply_markup=markup, message_id=mid)
            if op_token is not None:
                self.reset_flow(expected_token=op_token)
            else:
                self.reset_flow()
            return

        if choice == "flow_workspace_yes":
            with self._lock:
                if self.stage != PowerFlowStage.WAITING_WORKSPACE_DECISION:
                    return
                self.stage = checked_stage(self.stage, PowerFlowStage.WORKSPACE_RUNNING)
                ws_id = f"ws-{int(time.time())}"
                self._issue_operation_token_locked(workspace_id=ws_id)
                mid = self.message_id
            self.save_state()
            runner_func(chat_id, card_message_id=mid, workspace_id=ws_id)

    def cancel_workspace(self, chat_id: int, *, expected_token: OperationToken | None = None) -> bool | None:
        return power_effects.dispatch_workspace_cancel(self, chat_id, expected_token=expected_token)

    def check_timeout(self, now: float | None = None) -> bool:
        """Expire an active power/unlock flow exceeding FLOW_TTL_SECONDS."""
        return power_session_flow.check_timeout(self, now=now)
