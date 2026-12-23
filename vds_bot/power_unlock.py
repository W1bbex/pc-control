#!/usr/bin/env python3
"""Unlock attempt, decision, ACK, timeout, and completion handlers for PowerFlowManager."""

from __future__ import annotations

import logging
import uuid
from typing import Any

from .power_state import FLOW_TTL_SECONDS, OperationToken, PowerFlowStage
from .power_transitions import (
    LOGIN_READY_SESSIONS,
    MAX_UNLOCK_ATTEMPTS,
    UNLOCK_ACK_TIMEOUT_SECONDS,
    checked_stage,
    decide_unlock_attempt,
    is_valid_stage_transition,
)
from .power_ui import (
    get_unlock_failed_markup,
    get_unlock_skipped_card,
    get_unlock_success_markup,
)
from .telegram_delivery import get_delivery

LOG = logging.getLogger("pc-control-bot.power_unlock")


def invoke_unlock_launch_cb(
    flow: Any,
    mode: str,
    chat_id: int,
    card_id: int | None,
    ws_id: str,
    game_key: str | None,
    vpn_key: str,
) -> None:
    if mode == "game":
        cb = flow.on_game_start_cb
        if not cb:
            return
        try:
            cb(chat_id, card_message_id=card_id, game=game_key, vpn=vpn_key, workspace_id=ws_id)
        except Exception:
            LOG.exception("Failed to invoke on_game_start_cb")
        return
    cb = flow.on_workspace_start_cb
    if not cb:
        return
    try:
        cb(chat_id, card_message_id=card_id, workspace_id=ws_id, vpn=vpn_key)
    except Exception:
        LOG.exception("Failed to invoke on_workspace_start_cb")


def claim_unlock_attempt(flow: Any, now: float) -> tuple[bool, str | None]:
    res = flow.claim_unlock_attempt_state(now)
    return bool(res[0]), (str(res[1]) if res[1] is not None else None)


def dispatch_unlock(flow: Any, now: float) -> None:
    try:
        flow.save_state()
        flow.update_launch_card(force=True)
        cmd_id = f"sys-{uuid.uuid4().hex}"
        if not flow.begin_unlock_command(cmd_id, now):
            return
        sent_id = flow.mqtt.publish_system_action(
            "unlock",
            timeout=int(UNLOCK_ACK_TIMEOUT_SECONDS),
            command_id=cmd_id,
        )
        if not sent_id:
            LOG.warning("Failed to publish unlock action (MQTT offline or publish error)")
            flow.rollback_unlock_command(cmd_id)
            return
        LOG.info("Sent unlock action to boot_agent.py (cmd_id=%s)", cmd_id)
    finally:
        flow.finish_unlock_dispatch()


def check_and_trigger_unlock(flow: Any, chat_id: int, now: float) -> None:
    session = flow.mqtt.system_session
    system_online = flow.mqtt.system_status == "online"
    stage, pending_cmd, attempts = flow.get_unlock_check_snapshot()

    LOG.info(
        "check_and_trigger_unlock: system_online=%s, session=%s, pending_cmd=%s, attempts=%d",
        system_online,
        session,
        pending_cmd,
        attempts,
    )

    if stage != PowerFlowStage.UNLOCKING:
        return

    if system_online and session == "unlocked":
        flow.on_unlock_success(chat_id)
        return

    if not (system_online and session in LOGIN_READY_SESSIONS):
        return

    dispatch, fail_reason = claim_unlock_attempt(flow, now)
    if fail_reason:
        flow.on_unlock_failed(chat_id, fail_reason)
    elif dispatch:
        dispatch_unlock(flow, now)


def handle_unlock_timeout(flow: Any, cmd_id: str, fallback_chat_id: int = 0) -> None:
    system_online = getattr(flow.mqtt, "system_status", None) == "online"
    session_ready = getattr(flow.mqtt, "system_session", None) in LOGIN_READY_SESSIONS
    cid, should_retry, attempts = flow.clear_timed_out_unlock(
        cmd_id,
        fallback_chat_id,
        system_online=system_online,
        session_ready=session_ready,
    )
    if cid is None:
        return
    if should_retry:
        LOG.warning(
            "Unlock command %s timed out before max attempts; retrying (%d/%d)",
            cmd_id,
            attempts,
            MAX_UNLOCK_ATTEMPTS,
        )
        flow.check_and_trigger_unlock(cid)
    else:
        flow.on_unlock_failed(cid, "Таймаут ожидания ответа от агента при разблокировке.")


def handle_unlock_ack_result(
    flow: Any,
    result: Any,
    data: dict[str, Any],
    attempts: int,
    cid: int,
    mid: int | None,
) -> None:
    sess = data.get("session") or flow.mqtt.system_session
    if result == "executed":
        if sess == "unlocked" and flow.mqtt.system_session == "unlocked" and flow.mqtt.system_status == "online":
            flow.on_unlock_success(cid)
        else:
            LOG.info(
                "Unlock attempt %d keystrokes injected successfully. Awaiting session update (current session=%s)...",
                attempts,
                sess,
            )
        return

    if result == "busy":
        LOG.info("System agent reported unlock busy (already running)")
        return

    LOG.warning("Unlock attempt %d ACK failed: result=%s session=%s", attempts, result, sess)
    if attempts < 2:
        text = (
            "<b>⚠️ Первая попытка ввода пароля не подтверждена.</b>\n\n"
            "Ожидаю стабилизации экрана входа перед второй попыткой..."
        )
        flow.ui.send_message(cid, text, reply_markup=None, message_id=mid)
    else:
        flow.on_unlock_failed(cid, f"Разблокировка не подтверждена ({result}).")


def handle_unlock_decision(flow: Any, choice: str, chat_id: int, now: float, message_id: int | None = None) -> None:
    if choice == "flow_unlock_no":
        with flow._lock:
            op_token = flow._current_token_locked()
            mid = flow.message_id or message_id
            stage = flow.stage
        text, markup = get_unlock_skipped_card(stage == PowerFlowStage.POWERING_ON, flow.ui.templates.back_button)
        flow.ui.send_message(chat_id, text, reply_markup=markup, message_id=mid)
        if op_token is not None:
            flow.reset_flow(expected_token=op_token)
        else:
            flow.reset_flow()
        return

    if choice not in {"flow_unlock_yes", "flow_unlock_and_workspace", "flow_unlock_and_game", "flow_unlock_retry"}:
        return

    already_unlocking = flow.apply_unlock_decision_state(choice, chat_id, now)
    if already_unlocking is None:
        return
    flow.save_state()
    flow.update_launch_card(force=True, chat_id=chat_id)
    if not already_unlocking:
        flow.check_and_trigger_unlock(chat_id)


def on_unlock_success(flow: Any, chat_id: int, now: float, *, manual: bool = False) -> None:
    prepared = flow.prepare_unlock_success_state(now)
    if prepared is None:
        return
    (mode, flow_id, mid, ws_id, game_key, vpn_key), op_token = prepared
    flow.save_state()

    delivery = get_delivery(flow.ui)
    if mode in ("game", "workspace") and not mid and delivery is not None and delivery.in_event_context():
        assert ws_id is not None and vpn_key is not None

        def start_after_card() -> None:
            still_active, card_id = flow.get_active_workspace_card_id(flow_id, ws_id, op_token)
            if not still_active:
                return
            invoke_unlock_launch_cb(flow, mode, chat_id, card_id, ws_id, game_key, vpn_key)

        pending = delivery.submit(chat_id, start_after_card)
        if not pending.done() or pending.exception() is None:
            return
        LOG.error("Could not queue workspace start after Telegram card; starting without waiting")

    if mode in ("game", "workspace"):
        assert ws_id is not None and vpn_key is not None
        invoke_unlock_launch_cb(flow, mode, chat_id, mid, ws_id, game_key, vpn_key)
        return

    text, markup = get_unlock_success_markup(manual=manual)
    target_message = flow.resolve_target_message(mid, flow_id)
    flow.ui.send_message(chat_id, text, reply_markup=markup, message_id=target_message)


def on_unlock_failed(flow: Any, chat_id: int, reason: str) -> None:
    failed = flow.mark_unlock_failed_state()
    if failed is None:
        return
    mid, flow_id = failed
    flow.save_state()

    text, markup = get_unlock_failed_markup(reason)
    target_message = flow.resolve_target_message(mid, flow_id)
    flow.ui.send_message(chat_id, text, reply_markup=markup, message_id=target_message)


def configure_unlocking_flow_locked(
    flow: Any, now: float, *, chat_id: int | None = None, message_id: int | None = None
) -> bool:
    """Initialize or refresh UNLOCKING stage metadata while holding flow._lock."""
    flow.flow_id = flow.flow_id or str(uuid.uuid4())
    if not flow.created_at:
        flow.created_at = now
    flow.expires_at = now + FLOW_TTL_SECONDS
    already_unlocking = flow.stage == PowerFlowStage.UNLOCKING
    if not already_unlocking:
        flow.unlock_attempts = 0
        flow.pending_unlock_command_id = None
    flow.stage = checked_stage(flow.stage, PowerFlowStage.UNLOCKING)
    if chat_id:
        flow.chat_id = chat_id
    if message_id is not None:
        flow.message_id = message_id
    return bool(already_unlocking)


def claim_unlock_attempt_state(flow: Any, now: float) -> tuple[bool, str | None]:
    with flow._lock:
        action, clear_pending, fail_reason = decide_unlock_attempt(
            flow.stage,
            flow.pending_unlock_command_id,
            float(flow.pending_unlock_sent_at or 0.0),
            flow.unlock_attempts,
            flow._unlock_dispatch_in_flight,
            now,
        )
        if clear_pending:
            LOG.warning("Unlock command %s timed out waiting for ACK after 45s", flow.pending_unlock_command_id)
            flow.pending_unlock_command_id = None
        if action == "dispatch":
            flow.unlock_attempts += 1
            flow._unlock_dispatch_in_flight = True
            return True, None
        if action == "skip":
            if flow.pending_unlock_command_id:
                LOG.info("Already waiting for an in-flight unlock command ACK (%s)", flow.pending_unlock_command_id)
            elif flow._unlock_dispatch_in_flight:
                LOG.info("Unlock dispatch already in progress; skipping duplicate trigger")
        return False, fail_reason


def begin_unlock_command(flow: Any, cmd_id: str, now: float) -> bool:
    with flow._lock:
        if flow.stage != PowerFlowStage.UNLOCKING:
            return False
        flow.pending_unlock_command_id = cmd_id
        flow.pending_unlock_sent_at = now
        return True


def rollback_unlock_command(flow: Any, cmd_id: str) -> None:
    with flow._lock:
        if flow.pending_unlock_command_id == cmd_id:
            flow.pending_unlock_command_id = None
            flow.pending_unlock_sent_at = 0.0
            flow.unlock_attempts = max(0, flow.unlock_attempts - 1)


def clear_timed_out_unlock(
    flow: Any,
    cmd_id: str,
    fallback_chat_id: int,
    *,
    system_online: bool,
    session_ready: bool,
) -> tuple[int | None, bool, int]:
    with flow._lock:
        if not (cmd_id and flow.pending_unlock_command_id and cmd_id == flow.pending_unlock_command_id):
            return None, False, flow.unlock_attempts
        flow.pending_unlock_command_id = None
        flow.pending_unlock_sent_at = 0.0
        cid = flow.chat_id or fallback_chat_id
        should_retry = (
            flow.stage == PowerFlowStage.UNLOCKING
            and flow.unlock_attempts < MAX_UNLOCK_ATTEMPTS
            and system_online
            and session_ready
        )
        return cid, should_retry, flow.unlock_attempts


def apply_unlock_decision_state(flow: Any, choice: str, chat_id: int, now: float) -> bool | None:
    with flow._lock:
        if choice == "flow_unlock_retry" and flow.stage != PowerFlowStage.UNLOCK_FAILED:
            return None
        if flow.stage in (PowerFlowStage.WORKSPACE_RUNNING, PowerFlowStage.REBOOTING):
            LOG.info("Ignoring %s while stage=%s", choice, flow.stage)
            return None
        already_unlocking = configure_unlocking_flow_locked(flow, now, chat_id=chat_id)
        if choice == "flow_unlock_and_workspace":
            flow.auto_launch_workspace = True
            flow.auto_launch_game = False
            if not flow.target_workspace_vpn:
                flow.target_workspace_vpn = "incy"
        elif choice == "flow_unlock_and_game":
            flow.auto_launch_game = True
            flow.auto_launch_workspace = False
        elif choice == "flow_unlock_yes":
            flow.auto_launch_workspace = False
            flow.auto_launch_game = False
        return bool(already_unlocking)


def prepare_unlock_success_state(
    flow: Any, now: float
) -> tuple[tuple[str, str | None, int | None, str | None, str | None, str | None], OperationToken | None] | None:
    with flow._lock:
        if flow.stage not in (
            PowerFlowStage.UNLOCKING,
            PowerFlowStage.POWERING_ON,
            PowerFlowStage.UNLOCK_FAILED,
        ):
            LOG.info("Ignoring stale on_unlock_success while stage=%s", flow.stage)
            return None
        flow.pending_unlock_command_id = None
        mid = flow.message_id
        flow_id = flow.flow_id

        if flow.auto_launch_game and flow.target_game:
            game_key = flow.target_game
            vpn_key = flow.target_game_vpn or "incy"
            flow.auto_launch_game = False
            flow.stage = checked_stage(flow.stage, PowerFlowStage.WORKSPACE_RUNNING)
            flow.expires_at = now + FLOW_TTL_SECONDS
            ws_id = f"game-{int(now)}"
            token = flow._issue_operation_token_locked(workspace_id=ws_id)
            return ("game", flow_id, mid, ws_id, game_key, vpn_key), token

        if flow.auto_launch_workspace:
            vpn_key = flow.target_workspace_vpn or "incy"
            flow.auto_launch_workspace = False
            flow.stage = checked_stage(flow.stage, PowerFlowStage.WORKSPACE_RUNNING)
            flow.expires_at = now + FLOW_TTL_SECONDS
            ws_id = f"ws-{int(now)}"
            token = flow._issue_operation_token_locked(workspace_id=ws_id)
            return ("workspace", flow_id, mid, ws_id, None, vpn_key), token

        flow.stage = checked_stage(flow.stage, PowerFlowStage.WAITING_WORKSPACE_DECISION)
        flow.expires_at = now + FLOW_TTL_SECONDS
        flow.auto_launch_workspace = False
        return ("decision", flow_id, mid, None, None, None), flow._current_token_locked()


def mark_unlock_failed_state(flow: Any) -> tuple[int | None, str | None] | None:
    with flow._lock:
        if flow.stage not in (
            PowerFlowStage.UNLOCKING,
            PowerFlowStage.POWERING_ON,
            PowerFlowStage.REBOOTING,
            PowerFlowStage.UNLOCK_FAILED,
        ):
            LOG.info("Ignoring stale on_unlock_failed while stage=%s", flow.stage)
            return None
        flow.stage = checked_stage(flow.stage, PowerFlowStage.UNLOCK_FAILED)
        return flow.message_id, flow.flow_id


def prepare_unlock_waiting(flow: Any, chat_id: int, auto_launch_workspace: bool = False) -> None:
    import time

    now = time.time()
    with flow._lock:
        if not is_valid_stage_transition(flow.stage, PowerFlowStage.UNLOCKING):
            return
        flow.flow_id = flow.flow_id or str(uuid.uuid4())
        flow.created_at = flow.created_at or now
        flow.expires_at = now + FLOW_TTL_SECONDS
        flow.stage = checked_stage(flow.stage, PowerFlowStage.UNLOCKING)
        flow.unlock_attempts = 0
        flow.pending_unlock_command_id = None
        flow.workspace_cancelled = False
        if auto_launch_workspace:
            flow.auto_launch_workspace = True
        flow.chat_id = chat_id
    flow.save_state()
