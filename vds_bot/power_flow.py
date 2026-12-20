#!/usr/bin/env python3
"""Power Flow Orchestrator & OperationToken Coordinator."""

from __future__ import annotations

import logging
import threading
import time
import uuid
from typing import Any

from . import power_effects, power_unlock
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
    plan_startup_recovery,
    save_persisted_flow_state,
)
from .power_transitions import (
    MAX_UNLOCK_ATTEMPTS,
    can_start_power_on,
    checked_stage,
    decide_graceful_shutdown,
    decide_powering_on_session,
    decide_reboot_ack,
    decide_reboot_session,
    decide_unlock_attempt,
    decide_unlocking_session,
    get_current_system_boot_id,
    is_flow_expired,
    is_mqtt_online_for_reboot,
    is_valid_stage_transition,
    parse_graceful_shutdown_ts,
)
from .power_ui import (
    get_manual_unlock_in_flight_text,
    get_manual_unlock_waiting_text,
    get_reboot_done_card,
    get_reboot_failed_card,
    get_reboot_unlock_waiting_text,
    get_rebooting_card,
    get_unlock_cancelled_card,
    get_unlocking_markup,
    get_workspace_skipped_card,
    resolve_target_mode_info,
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

    def __init__(self, telegram_ui, mqtt_gateway, get_user_led_prefs=None) -> None:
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

    def save_state(self):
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

    def resolve_target_message(self, mid: int | None, flow_id: str | None):
        if mid or get_delivery(self.ui) is None:
            return mid
        return lambda: self.message_id if self.flow_id == flow_id else None

    def snapshot_launch_card(
        self,
        now: float,
        *,
        force: bool = False,
        is_initial: bool = False,
        chat_id: Any = None,
    ) -> dict[str, Any] | None:
        with self._lock:
            if self.stage not in (PowerFlowStage.POWERING_ON, PowerFlowStage.UNLOCKING) or self.selecting_mode:
                return None
            cid = chat_id or self.chat_id
            if not cid:
                return None
            self.chat_id = cid
            if not force and not is_initial and (now - self.last_card_update_at < 2.5):
                return None

            created = self.created_at or now
            elapsed = max(0, int(now - created))
            target_mode, target_detail, target_label = resolve_target_mode_info(
                auto_launch_workspace=self.auto_launch_workspace,
                auto_launch_game=self.auto_launch_game,
                target_workspace_vpn=self.target_workspace_vpn,
                target_game=self.target_game,
                target_game_vpn=self.target_game_vpn,
                stage=self.stage,
            )
            self.last_card_update_at = now
            return {
                "cid": cid,
                "mid": self.message_id,
                "flow_id": self.flow_id,
                "stage": self.stage,
                "elapsed": elapsed,
                "target_mode": target_mode,
                "target_detail": target_detail,
                "target_label": target_label,
                "win_elapsed": int(self.win_online_at - created) if self.win_online_at else None,
                "logon_elapsed": int(self.logon_ready_at - created) if self.logon_ready_at else None,
                "unlocked_elapsed": int(self.unlocked_at - created) if self.unlocked_at else None,
                "unlock_attempts": self.unlock_attempts,
                "auto_game": self.auto_launch_game,
                "auto_workspace": self.auto_launch_workspace,
            }

    def cancel_active_workspace(
        self, *, expected_token: OperationToken | None = None
    ) -> tuple[bool, str | None, int | None]:
        with self._lock:
            if expected_token is not None and self._current_token_locked() != expected_token:
                return False, None, None
            self.workspace_cancelled = True
            return True, self.active_workspace_id, self.message_id or self.workspace_card_msg_id

    def _configure_unlocking_flow_locked(self, now: float, *, chat_id: int | None = None, message_id: int | None = None) -> bool:
        self.flow_id = self.flow_id or str(uuid.uuid4())
        if not self.created_at:
            self.created_at = now
        self.expires_at = now + FLOW_TTL_SECONDS
        already_unlocking = self.stage == PowerFlowStage.UNLOCKING
        if not already_unlocking:
            self.unlock_attempts = 0
            self.pending_unlock_command_id = None
        self.stage = checked_stage(self.stage, PowerFlowStage.UNLOCKING)
        if chat_id:
            self.chat_id = chat_id
        if message_id is not None:
            self.message_id = message_id
        return already_unlocking

    def get_unlock_check_snapshot(self) -> tuple[str, str | None, int]:
        with self._lock:
            return self.stage, self.pending_unlock_command_id, self.unlock_attempts

    def claim_unlock_attempt_state(self, now: float) -> tuple[bool, str | None]:
        with self._lock:
            action, clear_pending, fail_reason = decide_unlock_attempt(
                self.stage,
                self.pending_unlock_command_id,
                float(self.pending_unlock_sent_at or 0.0),
                self.unlock_attempts,
                self._unlock_dispatch_in_flight,
                now,
            )
            if clear_pending:
                LOG.warning("Unlock command %s timed out waiting for ACK after 45s", self.pending_unlock_command_id)
                self.pending_unlock_command_id = None
            if action == "dispatch":
                self.unlock_attempts += 1
                self._unlock_dispatch_in_flight = True
                return True, None
            if action == "skip":
                if self.pending_unlock_command_id:
                    LOG.info("Already waiting for an in-flight unlock command ACK (%s)", self.pending_unlock_command_id)
                elif self._unlock_dispatch_in_flight:
                    LOG.info("Unlock dispatch already in progress; skipping duplicate trigger")
            return False, fail_reason

    def begin_unlock_command(self, cmd_id: str, now: float) -> bool:
        with self._lock:
            if self.stage != PowerFlowStage.UNLOCKING:
                return False
            self.pending_unlock_command_id = cmd_id
            self.pending_unlock_sent_at = now
            return True

    def rollback_unlock_command(self, cmd_id: str) -> None:
        with self._lock:
            if self.pending_unlock_command_id == cmd_id:
                self.pending_unlock_command_id = None
                self.pending_unlock_sent_at = 0.0
                self.unlock_attempts = max(0, self.unlock_attempts - 1)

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
        with self._lock:
            if not (cmd_id and self.pending_unlock_command_id and cmd_id == self.pending_unlock_command_id):
                return None, False, self.unlock_attempts
            self.pending_unlock_command_id = None
            self.pending_unlock_sent_at = 0.0
            cid = self.chat_id or fallback_chat_id
            should_retry = (
                self.stage == PowerFlowStage.UNLOCKING
                and self.unlock_attempts < MAX_UNLOCK_ATTEMPTS
                and system_online
                and session_ready
            )
            return cid, should_retry, self.unlock_attempts

    def snapshot_skip_unlock(self, message_id: int | None) -> tuple[int | None, str]:
        with self._lock:
            return self.message_id or message_id, self.stage

    def apply_unlock_decision_state(self, choice: str, chat_id: int, now: float) -> bool | None:
        with self._lock:
            if choice == "flow_unlock_retry" and self.stage != PowerFlowStage.UNLOCK_FAILED:
                return None
            if self.stage in (PowerFlowStage.WORKSPACE_RUNNING, PowerFlowStage.REBOOTING):
                LOG.info("Ignoring %s while stage=%s", choice, self.stage)
                return None
            already_unlocking = self._configure_unlocking_flow_locked(now, chat_id=chat_id)
            if choice == "flow_unlock_and_workspace":
                self.auto_launch_workspace = True
                self.auto_launch_game = False
                if not self.target_workspace_vpn:
                    self.target_workspace_vpn = "incy"
            elif choice == "flow_unlock_and_game":
                self.auto_launch_game = True
                self.auto_launch_workspace = False
            elif choice == "flow_unlock_yes":
                self.auto_launch_workspace = False
                self.auto_launch_game = False
            return already_unlocking

    def prepare_unlock_success_state(
        self, now: float
    ) -> tuple[tuple[str, str | None, int | None, str | None, str | None, str | None], OperationToken | None] | None:
        with self._lock:
            if self.stage not in (
                PowerFlowStage.UNLOCKING,
                PowerFlowStage.POWERING_ON,
                PowerFlowStage.UNLOCK_FAILED,
            ):
                LOG.info("Ignoring stale on_unlock_success while stage=%s", self.stage)
                return None
            self.pending_unlock_command_id = None
            mid = self.message_id
            flow_id = self.flow_id

            if self.auto_launch_game and self.target_game:
                game_key = self.target_game
                vpn_key = self.target_game_vpn or "incy"
                self.auto_launch_game = False
                self.stage = checked_stage(self.stage, PowerFlowStage.WORKSPACE_RUNNING)
                self.expires_at = now + FLOW_TTL_SECONDS
                ws_id = f"game-{int(now)}"
                token = self._issue_operation_token_locked(workspace_id=ws_id)
                return ("game", flow_id, mid, ws_id, game_key, vpn_key), token

            if self.auto_launch_workspace:
                vpn_key = self.target_workspace_vpn or "incy"
                self.auto_launch_workspace = False
                self.stage = checked_stage(self.stage, PowerFlowStage.WORKSPACE_RUNNING)
                self.expires_at = now + FLOW_TTL_SECONDS
                ws_id = f"ws-{int(now)}"
                token = self._issue_operation_token_locked(workspace_id=ws_id)
                return ("workspace", flow_id, mid, ws_id, None, vpn_key), token

            self.stage = checked_stage(self.stage, PowerFlowStage.WAITING_WORKSPACE_DECISION)
            self.expires_at = now + FLOW_TTL_SECONDS
            self.auto_launch_workspace = False
            return ("decision", flow_id, mid, None, None, None), self._current_token_locked()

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
        with self._lock:
            if self.stage not in (
                PowerFlowStage.UNLOCKING,
                PowerFlowStage.POWERING_ON,
                PowerFlowStage.REBOOTING,
                PowerFlowStage.UNLOCK_FAILED,
            ):
                LOG.info("Ignoring stale on_unlock_failed while stage=%s", self.stage)
                return None
            self.stage = checked_stage(self.stage, PowerFlowStage.UNLOCK_FAILED)
            return self.message_id, self.flow_id

    def start_power_on(self, chat_id, message_id=None, *, vpn=None, game=None):
        now = time.time()
        with self._lock:
            allowed, expired_waiting = can_start_power_on(
                self.stage,
                self.expires_at,
                now,
                starting_power_on=self._starting_power_on,
            )
            if expired_waiting:
                LOG.info("Expired WAITING_WORKSPACE_DECISION flow; allowing new start_power_on")
                self._reset_fields_locked()
            if not allowed:
                LOG.warning("start_power_on ignored: a power or unlock flow is active (stage=%s)", self.stage)
                return
            self._starting_power_on = True
            mid = message_id or self.message_id

        try:
            if not power_effects.request_power_on_esp(self, chat_id, mid):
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
            power_effects.apply_optional_power_on_led(self)
        finally:
            with self._lock:
                self._starting_power_on = False

        self.update_launch_card(force=True, is_initial=True)

    def update_launch_card(self, force=False, is_initial=False, chat_id=None):
        power_effects.update_launch_card(self, time.time(), force=force, is_initial=is_initial, chat_id=chat_id)

    def tick(self, now=None):
        now = time.time() if now is None else float(now)
        if self.check_timeout(now):
            return True
        with self._lock:
            stage = self.stage
        if stage in (PowerFlowStage.POWERING_ON, PowerFlowStage.UNLOCKING):
            self.update_launch_card(force=False)
        return False

    def _configure_auto_launch(self, *, enable: bool, game: str | None, vpn: str, chat_id, message_id) -> None:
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
            self.update_launch_card(force=True, chat_id=cid)
            if not already_unlocking:
                self.check_and_trigger_unlock(cid)

    def set_auto_launch_workspace(self, enable=True, vpn="incy", chat_id=None, message_id=None):
        self._configure_auto_launch(enable=bool(enable), game=None, vpn=vpn, chat_id=chat_id, message_id=message_id)

    def set_auto_launch_game(self, game="gta5", vpn="incy", chat_id=None, message_id=None):
        self._configure_auto_launch(enable=True, game=game, vpn=vpn, chat_id=chat_id, message_id=message_id)

    def prepare_unlock_waiting(self, chat_id, auto_launch_workspace=False):
        now = time.time()
        with self._lock:
            if not is_valid_stage_transition(self.stage, PowerFlowStage.UNLOCKING):
                return
            self.flow_id = self.flow_id or str(uuid.uuid4())
            self.created_at = self.created_at or now
            self.expires_at = now + FLOW_TTL_SECONDS
            self.stage = checked_stage(self.stage, PowerFlowStage.UNLOCKING)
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
            if not is_valid_stage_transition(self.stage, PowerFlowStage.WORKSPACE_RUNNING):
                return None
            if reject_if_running and self.stage == PowerFlowStage.WORKSPACE_RUNNING:
                return None
            self.flow_id = self.flow_id or str(uuid.uuid4())
            self.created_at = self.created_at or now
            self.expires_at = now + FLOW_TTL_SECONDS
            self.chat_id = chat_id
            if message_id is not None:
                self.message_id = message_id
            self.stage = checked_stage(self.stage, PowerFlowStage.WORKSPACE_RUNNING)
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
        initial_boot_id = get_current_system_boot_id(self.mqtt)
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
            _, workspace_vpn_label, _ = resolve_target_mode_info(
                auto_launch_workspace=self.auto_launch_workspace,
                auto_launch_game=self.auto_launch_game,
                target_workspace_vpn=self.target_workspace_vpn,
                target_game=self.target_game,
                target_game_vpn=self.target_game_vpn,
                stage=self.stage,
            )
            flow_id = self.flow_id

        self.save_state()
        if send_card:
            text, markup = get_rebooting_card(unlock, workspace_vpn_label)
            power_effects.send_flow_card(self, flow_id, chat_id, text, markup)
        return flow_id

    def send_rebooting_card(self, flow_id=None):
        with self._lock:
            if self.stage != PowerFlowStage.REBOOTING or (flow_id is not None and self.flow_id != flow_id):
                return False
            active_flow_id = self.flow_id
            chat_id = self.chat_id
            unlock = self.reboot_with_unlock
            _, workspace_vpn_label, _ = resolve_target_mode_info(
                auto_launch_workspace=self.auto_launch_workspace,
                auto_launch_game=self.auto_launch_game,
                target_workspace_vpn=self.target_workspace_vpn,
                target_game=self.target_game,
                target_game_vpn=self.target_game_vpn,
                stage=self.stage,
            )

        text, markup = get_rebooting_card(unlock, workspace_vpn_label)
        power_effects.send_flow_card(self, active_flow_id, chat_id, text, markup)
        return True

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
                get_manual_unlock_in_flight_text(),
                reply_markup=None,
                message_id=message_id or existing_mid,
            )
            return

        self.save_state()
        markup = get_unlocking_markup(auto_game=self.auto_launch_game, auto_workspace=self.auto_launch_workspace)
        power_effects.send_flow_card(self, flow_id, chat_id, get_manual_unlock_waiting_text(), markup)
        self.check_and_trigger_unlock(chat_id)

    def check_and_trigger_unlock(self, chat_id):
        power_unlock.check_and_trigger_unlock(self, chat_id, time.time())

    def handle_unlock_timeout(self, cmd_id, fallback_chat_id=0):
        power_unlock.handle_unlock_timeout(self, cmd_id, fallback_chat_id=fallback_chat_id)

    def handle_unlock_decision(self, choice, chat_id, message_id=None):
        power_unlock.handle_unlock_decision(self, choice, chat_id, time.time(), message_id=message_id)

    def on_unlock_success(self, chat_id, manual=False):
        power_unlock.on_unlock_success(self, chat_id, time.time(), manual=manual)

    def on_unlock_failed(self, chat_id, reason):
        power_unlock.on_unlock_failed(self, chat_id, reason)

    def _handle_ack_locked(self, cmd_id, result, data):
        if self.stage == PowerFlowStage.REBOOTING and cmd_id and cmd_id == self.reboot_cmd_id:
            decision, reason = decide_reboot_ack(result, data)
            if decision == "clear_cmd":
                self.reboot_cmd_id = None
                return False, None, 0, 0, None
            if decision == "fail":
                return False, reason, 0, self.chat_id or 0, self.message_id
            return False, None, 0, 0, None

        if self.stage == PowerFlowStage.UNLOCKING and cmd_id and cmd_id == self.pending_unlock_command_id:
            self.pending_unlock_command_id = None
            if result == "busy" and self.unlock_attempts > 0:
                self.unlock_attempts -= 1
            return True, None, self.unlock_attempts, self.chat_id or 0, self.message_id

        return False, None, 0, 0, None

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

        with self._lock:
            ack_token = self._current_token_locked()
            matched, reboot_failed_reason, attempts, cid, mid = self._handle_ack_locked(cmd_id, result, data)

        if reboot_failed_reason is not None:
            LOG.warning("Reboot command %s rejected: %s", cmd_id, reboot_failed_reason)
            if ack_token is None or not self.reset_flow(expected_token=ack_token, expected_stage=PowerFlowStage.REBOOTING):
                return
            if cid:
                text, markup = get_reboot_failed_card(reboot_failed_reason, self.ui.templates.back_button)
                self.ui.send_message(
                    cid, text, reply_markup=markup, message_id=mid, guard=lambda: self.owns_reset_card(ack_token),
                )
            return

        if matched and ack_token is not None and self.owns_operation(ack_token, PowerFlowStage.UNLOCKING):
            power_unlock.handle_unlock_ack_result(self, result, data, attempts, cid, mid)

    def on_graceful_shutdown(self, event_ts=None, is_retained=False):
        """Handle Windows graceful_shutdown without discarding active reboot or newer flows."""
        if is_retained:
            LOG.debug("Ignoring retained graceful_shutdown event in PowerFlowManager")
            return False

        parsed_ts = parse_graceful_shutdown_ts(event_ts)
        with self._lock:
            shutdown_stage = self.stage
            shutdown_token = self._current_token_locked()
            decision = decide_graceful_shutdown(self.stage, self.created_at, self.reboot_started_at, parsed_ts)
            if decision == "mark_reboot_offline" and not self.reboot_offline_detected:
                self.reboot_offline_detected = True
                save_needed = True
            else:
                save_needed = False

        if decision == "noop":
            return True
        if decision == "ignore_stale":
            LOG.info("Ignoring stale graceful_shutdown event (event_ts=%.2f)", parsed_ts or 0.0)
            return False
        if decision == "mark_reboot_offline":
            LOG.info("Graceful shutdown received during REBOOTING; preserving reboot flow and awaiting new boot.")
            if save_needed:
                self.save_state()
            return True

        return self.reset_flow(expected_token=shutdown_token, expected_stage=shutdown_stage)

    def _record_boot_milestones_locked(self, sys_status, session, now):
        if sys_status == "online" and not self.win_online_at:
            self.win_online_at = now
        if session in {"login_screen", "locked", "unlocked"} and not self.logon_ready_at:
            self.logon_ready_at = now
        if session == "unlocked" and not self.unlocked_at:
            self.unlocked_at = now

    def _step_reboot_session_locked(self, sys_status, session, now):
        cur_boot_id = get_current_system_boot_id(self.mqtt)
        boot_id_changed = bool(cur_boot_id and self.reboot_initial_boot_id and cur_boot_id != self.reboot_initial_boot_id)
        same_boot_id = bool(cur_boot_id and self.reboot_initial_boot_id and cur_boot_id == self.reboot_initial_boot_id)
        decision, mark_offline = decide_reboot_session(
            sys_status,
            session,
            mqtt_online=is_mqtt_online_for_reboot(self.mqtt),
            was_offline=self.reboot_offline_detected,
            elapsed=now - self.reboot_started_at,
            boot_id_changed=boot_id_changed,
            same_boot_id=same_boot_id,
            reboot_with_unlock=self.reboot_with_unlock,
        )
        save_needed = False
        if mark_offline:
            self.reboot_offline_detected = True
            LOG.info("Reboot flow: offline state confirmed.")
            save_needed = True
        if decision == "wait":
            return "return", None, save_needed

        LOG.info("PC returned online after reboot (session=%s, unlock=%s)", session, self.reboot_with_unlock)
        mid = self.message_id
        if decision in ("unlock_success", "reboot_unlock_wait"):
            self.stage = checked_stage(self.stage, PowerFlowStage.UNLOCKING)
            self.unlock_attempts = 0
            self.pending_unlock_command_id = None
            return decision, mid, True
        self.stage = checked_stage(self.stage, PowerFlowStage.IDLE)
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
            return
        if action == "unlock_success_manual":
            self.on_unlock_success(chat_id, manual=True)
            return
        if action == "unlock_fail":
            self.on_unlock_failed(chat_id, "Не удалось разблокировать Windows за 2 попытки.")
            return
        if action == "check_unlock":
            self.check_and_trigger_unlock(chat_id)
            return
        if action == "reboot_unlock_wait":
            markup = get_unlocking_markup(auto_game=self.auto_launch_game, auto_workspace=self.auto_launch_workspace)
            self.ui.send_message(chat_id, get_reboot_unlock_waiting_text(), reply_markup=markup, message_id=mid)
            self.check_and_trigger_unlock(chat_id)
            return
        if action == "reboot_done":
            text, markup = get_reboot_done_card(session, self.ui.templates.back_button)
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
            self.update_launch_card(force=True)
        if save_needed:
            self.save_state()
        if action and action != "return":
            self._dispatch_session_action(action, chat_id, mid, session)

    def handle_unlock_retry(self, chat_id):
        self.handle_unlock_decision("flow_unlock_retry", chat_id)

    def handle_unlock_cancel(self, chat_id):
        with self._lock:
            mid = self.message_id
        text, markup = get_unlock_cancelled_card(self.ui.templates.back_button)
        self.ui.send_message(chat_id, text, reply_markup=markup, message_id=mid)
        self.reset_flow()

    def handle_workspace_decision(self, choice, chat_id, runner_func, message_id=None):
        if choice == "flow_workspace_no":
            with self._lock:
                mid = self.message_id or message_id
            text, markup = get_workspace_skipped_card(self.ui.templates.back_button)
            self.ui.send_message(chat_id, text, reply_markup=markup, message_id=mid)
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

    def cancel_workspace(self, chat_id, *, expected_token: OperationToken | None = None):
        return power_effects.dispatch_workspace_cancel(self, chat_id, expected_token=expected_token)

    def check_timeout(self, now=None):
        """
        Runtime watchdog called periodically (e.g. from scheduler_tick).
        If an active power/unlock flow has exceeded FLOW_TTL_SECONDS,
        it is cleanly expired, resetting to IDLE and notifying the user.
        """
        now = time.time() if now is None else float(now)
        with self._lock:
            if not is_flow_expired(self.stage, self.expires_at, now):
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
        power_effects.execute_timeout_side_effects(
            self,
            flow_id=flow_id,
            stage_at_timeout=stage_at_timeout,
            chat_id=chat_id,
            msg_id=msg_id,
            ws_id=ws_id,
            timeout_token=timeout_token,
        )
        return True
