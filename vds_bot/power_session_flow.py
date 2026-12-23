#!/usr/bin/env python3
"""Session, ACK, graceful shutdown, and timeout coordinators for PowerFlowManager."""

from __future__ import annotations

import logging
import time
from typing import Any

from . import power_effects, power_unlock
from .power_state import PowerFlowStage
from .power_transitions import (
    checked_stage,
    decide_graceful_shutdown,
    decide_powering_on_session,
    decide_reboot_ack,
    decide_reboot_session,
    decide_unlocking_session,
    get_current_system_boot_id,
    is_flow_expired,
    is_mqtt_online_for_reboot,
    parse_graceful_shutdown_ts,
)
from .power_ui import (
    get_reboot_done_card,
    get_reboot_failed_card,
    get_reboot_unlock_waiting_text,
    get_unlocking_markup,
)

LOG = logging.getLogger("pc-control-bot.power_session_flow")


def _handle_ack_locked(flow: Any, cmd_id: Any, result: Any, data: dict[str, Any]) -> tuple[bool, str | None, int, int, int | None]:
    if flow.stage == PowerFlowStage.REBOOTING and cmd_id and cmd_id == flow.reboot_cmd_id:
        decision, reason = decide_reboot_ack(result, data)
        if decision == "clear_cmd":
            flow.reboot_cmd_id = None
            return False, None, 0, 0, None
        if decision == "fail":
            return False, reason, 0, flow.chat_id or 0, flow.message_id
        return False, None, 0, 0, None

    if flow.stage == PowerFlowStage.UNLOCKING and cmd_id and cmd_id == flow.pending_unlock_command_id:
        flow.pending_unlock_command_id = None
        if result == "busy" and flow.unlock_attempts > 0:
            flow.unlock_attempts -= 1
        return True, None, flow.unlock_attempts, flow.chat_id or 0, flow.message_id

    return False, None, 0, 0, None


def handle_ack(flow: Any, ack_data: Any) -> None:
    """Process reboot or unlock ACK messages with generation/token ownership guards."""
    if not isinstance(ack_data, dict):
        return
    cmd_id = ack_data.get("id")
    result = ack_data.get("result")
    raw_data = ack_data.get("data")
    data = raw_data if isinstance(raw_data, dict) else {}
    if result == "duplicate_ignored":
        LOG.debug("Ignoring duplicate_ignored unlock ACK (cmd_id=%s)", cmd_id)
        return

    with flow._lock:
        ack_token = flow._current_token_locked()
        matched, reboot_failed_reason, attempts, cid, mid = _handle_ack_locked(flow, cmd_id, result, data)

    if reboot_failed_reason is not None:
        LOG.warning("Reboot command %s rejected: %s", cmd_id, reboot_failed_reason)
        if ack_token is None or not flow.reset_flow(expected_token=ack_token, expected_stage=PowerFlowStage.REBOOTING):
            return
        if cid:
            text, markup = get_reboot_failed_card(reboot_failed_reason, flow.ui.templates.back_button)
            flow.ui.send_message(
                cid, text, reply_markup=markup, message_id=mid, guard=lambda: flow.owns_reset_card(ack_token),
            )
        return

    if matched and ack_token is not None and flow.owns_operation(ack_token, PowerFlowStage.UNLOCKING):
        power_unlock.handle_unlock_ack_result(flow, result, data, attempts, cid, mid)


def on_graceful_shutdown(flow: Any, event_ts: Any = None, is_retained: bool = False) -> bool:
    """Handle Windows graceful_shutdown without discarding active reboot or newer flows."""
    if is_retained:
        LOG.debug("Ignoring retained graceful_shutdown event in PowerFlowManager")
        return False

    parsed_ts = parse_graceful_shutdown_ts(event_ts)
    with flow._lock:
        shutdown_stage = flow.stage
        shutdown_token = flow._current_token_locked()
        decision = decide_graceful_shutdown(flow.stage, flow.created_at, flow.reboot_started_at, parsed_ts)
        if decision == "mark_reboot_offline" and not flow.reboot_offline_detected:
            flow.reboot_offline_detected = True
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
            flow.save_state()
        return True

    return bool(flow.reset_flow(expected_token=shutdown_token, expected_stage=shutdown_stage))


def _record_boot_milestones_locked(flow: Any, sys_status: str, session: str, now: float) -> None:
    if sys_status == "online" and not flow.win_online_at:
        flow.win_online_at = now
    if session in {"login_screen", "locked", "unlocked"} and not flow.logon_ready_at:
        flow.logon_ready_at = now
    if session == "unlocked" and not flow.unlocked_at:
        flow.unlocked_at = now


def _step_reboot_session_locked(
    flow: Any, sys_status: str, session: str, now: float
) -> tuple[str, int | None, bool]:
    cur_boot_id = get_current_system_boot_id(flow.mqtt)
    boot_id_changed = bool(cur_boot_id and flow.reboot_initial_boot_id and cur_boot_id != flow.reboot_initial_boot_id)
    same_boot_id = bool(cur_boot_id and flow.reboot_initial_boot_id and cur_boot_id == flow.reboot_initial_boot_id)
    decision, mark_offline = decide_reboot_session(
        sys_status,
        session,
        mqtt_online=is_mqtt_online_for_reboot(flow.mqtt),
        was_offline=flow.reboot_offline_detected,
        elapsed=now - flow.reboot_started_at,
        boot_id_changed=boot_id_changed,
        same_boot_id=same_boot_id,
        reboot_with_unlock=flow.reboot_with_unlock,
    )
    save_needed = False
    if mark_offline:
        flow.reboot_offline_detected = True
        LOG.info("Reboot flow: offline state confirmed.")
        save_needed = True
    if decision == "wait":
        return "return", None, save_needed

    LOG.info("PC returned online after reboot (session=%s, unlock=%s)", session, flow.reboot_with_unlock)
    mid = flow.message_id
    if decision in ("unlock_success", "reboot_unlock_wait"):
        flow.stage = checked_stage(flow.stage, PowerFlowStage.UNLOCKING)
        flow.unlock_attempts = 0
        flow.pending_unlock_command_id = None
        return decision, mid, True
    flow.stage = checked_stage(flow.stage, PowerFlowStage.IDLE)
    return "reboot_done", mid, save_needed


def _step_system_session_locked(
    flow: Any, sys_status: str, session: str, now: float
) -> tuple[str | None, int | None, bool, bool]:
    _record_boot_milestones_locked(flow, sys_status, session, now)

    if flow.stage == PowerFlowStage.POWERING_ON:
        action, update_power_card = decide_powering_on_session(
            session,
            auto_launch_workspace=bool(flow.auto_launch_workspace),
            auto_launch_game=bool(flow.auto_launch_game),
            selecting_mode=bool(flow.selecting_mode),
        )
        return action, None, False, update_power_card

    if flow.stage == PowerFlowStage.REBOOTING:
        action, mid, save_needed = _step_reboot_session_locked(flow, sys_status, session, now)
        return action, mid, save_needed, False

    if flow.stage == PowerFlowStage.UNLOCKING:
        action, waiting_boot = decide_unlocking_session(
            session,
            pending_unlock_command_id=flow.pending_unlock_command_id,
            unlock_attempts=flow.unlock_attempts,
        )
        if waiting_boot:
            LOG.info("PC boot session '%s' reported, waiting for login_screen/locked...", session)
        return action, None, False, False

    if flow.stage == PowerFlowStage.UNLOCK_FAILED and session == "unlocked":
        LOG.info("Session became unlocked manually after unlock failure, auto-recovering power flow")
        return "unlock_success_manual", None, False, False

    return None, None, False, False


def _dispatch_session_action(
    flow: Any, action: str, chat_id: int, mid: int | None, session: str, *, expected_token: Any = None,
) -> None:
    if action == "unlock_success":
        flow.on_unlock_success(chat_id)
        return
    if action == "unlock_success_manual":
        flow.on_unlock_success(chat_id, manual=True)
        return
    if action == "unlock_fail":
        flow.on_unlock_failed(chat_id, "Не удалось разблокировать Windows за 2 попытки.")
        return
    if action == "check_unlock":
        flow.check_and_trigger_unlock(chat_id)
        return
    if action == "reboot_unlock_wait":
        markup = get_unlocking_markup(auto_game=flow.auto_launch_game, auto_workspace=flow.auto_launch_workspace)
        flow.ui.send_message(chat_id, get_reboot_unlock_waiting_text(), reply_markup=markup, message_id=mid)
        flow.check_and_trigger_unlock(chat_id)
        return
    if action == "reboot_done":
        text, markup = get_reboot_done_card(session, flow.ui.templates.back_button)
        flow.ui.send_message(chat_id, text, reply_markup=markup, message_id=mid)
        if expected_token is not None:
            flow.reset_flow(expected_token=expected_token)
        else:
            flow.reset_flow()


def on_system_session_update(flow: Any, session: str, chat_id: int) -> None:
    """Advance power flow strictly on system_session updates from boot_agent."""
    now = time.time()
    sys_status = getattr(flow.mqtt, "system_status", "unknown")
    if session == "unlocked" and sys_status != "online":
        return

    with flow._lock:
        LOG.info(
            "on_system_session_update: session=%s, stage=%s, pending_cmd=%s, attempts=%d",
            session,
            flow.stage,
            flow.pending_unlock_command_id,
            flow.unlock_attempts,
        )
        session_token = flow._current_token_locked()
        action, mid, save_needed, update_power_card = _step_system_session_locked(flow, sys_status, session, now)

    if update_power_card:
        flow.update_launch_card(force=True)
    if save_needed:
        flow.save_state()
    if action and action != "return":
        _dispatch_session_action(flow, action, chat_id, mid, session, expected_token=session_token)


def check_timeout(flow: Any, now: float | None = None) -> bool:
    """Expire an active power/unlock flow that exceeded FLOW_TTL_SECONDS."""
    now = time.time() if now is None else float(now)
    with flow._lock:
        if not is_flow_expired(flow.stage, flow.expires_at, now):
            return False

        flow_id = flow.flow_id
        stage_at_timeout = flow.stage
        created_at = flow.created_at
        expires_at = flow.expires_at
        chat_id = flow.chat_id
        msg_id = flow.message_id
        ws_id = flow.active_workspace_id
        timeout_token = flow._current_token_locked()
        if stage_at_timeout == PowerFlowStage.WORKSPACE_RUNNING:
            flow.workspace_cancelled = True

    LOG.warning(
        "PowerFlowManager: flow %s expired at stage %s (created_at=%.1f, expires_at=%.1f, now=%.1f)",
        flow_id,
        stage_at_timeout,
        created_at,
        expires_at,
        now,
    )
    power_effects.execute_timeout_side_effects(
        flow,
        flow_id=flow_id,
        stage_at_timeout=stage_at_timeout,
        chat_id=chat_id,
        msg_id=msg_id,
        ws_id=ws_id,
        timeout_token=timeout_token,
    )
    return True
