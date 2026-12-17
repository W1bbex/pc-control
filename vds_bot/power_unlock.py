#!/usr/bin/env python3
"""Unlock attempt, decision, ACK, timeout, and completion handlers for PowerFlowManager."""

from __future__ import annotations

import inspect
import logging
import uuid
from typing import Any, Optional, Tuple

from .power_state import FLOW_TTL_SECONDS, PowerFlowStage
from .power_transitions import (
    LOGIN_READY_SESSIONS,
    MAX_UNLOCK_ATTEMPTS,
    UNLOCK_ACK_TIMEOUT_SECONDS,
    unlock_ack_expired,
)
from .power_ui import (
    get_unlock_failed_markup,
    get_unlock_skipped_card,
    get_unlock_success_markup,
)
from .telegram_delivery import get_delivery

LOG = logging.getLogger("pc-control-bot.power_unlock")


def configure_unlocking_flow_locked(
    flow: Any,
    now: float,
    *,
    chat_id: Optional[int] = None,
    message_id: Optional[int] = None,
) -> bool:
    flow.flow_id = flow.flow_id or str(uuid.uuid4())
    if not flow.created_at:
        flow.created_at = now
    flow.expires_at = now + FLOW_TTL_SECONDS
    already_unlocking = flow.stage == PowerFlowStage.UNLOCKING
    if not already_unlocking:
        flow.unlock_attempts = 0
        flow.pending_unlock_command_id = None
    flow.stage = PowerFlowStage.UNLOCKING
    if chat_id:
        flow.chat_id = chat_id
    if message_id is not None:
        flow.message_id = message_id
    return already_unlocking


def invoke_cb_filtered(
    cb: Any,
    cb_name: str,
    chat_id: int,
    card_message_id: Optional[int],
    optional_kwargs: dict[str, Any],
    **fixed_kwargs: Any,
) -> None:
    if not cb:
        return
    try:
        sig = inspect.signature(cb)
        accepts_var_kw = any(p.kind == p.VAR_KEYWORD for p in sig.parameters.values())
        kwargs = dict(fixed_kwargs)
        for k, v in optional_kwargs.items():
            if accepts_var_kw or k in sig.parameters:
                kwargs[k] = v
        cb(chat_id, card_message_id=card_id_or_none(card_message_id), **kwargs)
    except Exception:
        LOG.exception("Failed to invoke %s", cb_name)


def card_id_or_none(card_message_id: Optional[int]) -> Optional[int]:
    return card_message_id


def invoke_unlock_launch_cb(
    flow: Any,
    mode: str,
    chat_id: int,
    card_id: Optional[int],
    ws_id: str,
    game_key: Optional[str],
    vpn_key: str,
) -> None:
    if mode == "game":
        invoke_cb_filtered(
            flow.on_game_start_cb,
            "on_game_start_cb",
            chat_id,
            card_id,
            {"workspace_id": ws_id},
            game=game_key,
            vpn=vpn_key,
        )
        return
    invoke_cb_filtered(
        flow.on_workspace_start_cb,
        "on_workspace_start_cb",
        chat_id,
        card_id,
        {"vpn": vpn_key},
        workspace_id=ws_id,
    )


def claim_unlock_attempt(flow: Any, now: float) -> Tuple[bool, Optional[str]]:
    action = None
    fail_reason = None
    with flow._lock:
        if flow.stage != PowerFlowStage.UNLOCKING:
            return False, None
        if flow.pending_unlock_command_id:
            sent_at = float(flow.pending_unlock_sent_at or 0.0)
            if unlock_ack_expired(sent_at, now):
                LOG.warning("Unlock command %s timed out waiting for ACK after 45s", flow.pending_unlock_command_id)
                flow.pending_unlock_command_id = None
                if flow.unlock_attempts >= 2:
                    action = "fail"
                    fail_reason = "Таймаут ответа от агента при разблокировке."
            else:
                LOG.info("Already waiting for an in-flight unlock command ACK (%s)", flow.pending_unlock_command_id)
                return False, None

        if action is None:
            if flow._unlock_dispatch_in_flight:
                LOG.info("Unlock dispatch already in progress; skipping duplicate trigger")
                return False, None
            if flow.unlock_attempts >= 2:
                action = "fail"
                fail_reason = "Не удалось разблокировать Windows за 2 попытки."
            else:
                flow.unlock_attempts += 1
                flow._unlock_dispatch_in_flight = True
                action = "dispatch"

    return action == "dispatch", fail_reason


def dispatch_unlock(flow: Any, now: float) -> None:
    try:
        flow.save_state()
        flow._update_launch_card(force=True)
        with flow._lock:
            if flow.stage != PowerFlowStage.UNLOCKING:
                return
            cmd_id = f"sys-{uuid.uuid4().hex}"
            flow.pending_unlock_command_id = cmd_id
            flow.pending_unlock_sent_at = now
        sent_id = flow.mqtt.publish_system_action(
            "unlock",
            timeout=int(UNLOCK_ACK_TIMEOUT_SECONDS),
            command_id=cmd_id,
        )
        if not sent_id:
            LOG.warning("Failed to publish unlock action (MQTT offline or publish error)")
            with flow._lock:
                if flow.pending_unlock_command_id == cmd_id:
                    flow.pending_unlock_command_id = None
                    flow.pending_unlock_sent_at = 0.0
                    flow.unlock_attempts = max(0, flow.unlock_attempts - 1)
            return
        LOG.info("Sent unlock action to boot_agent.py (cmd_id=%s)", cmd_id)
    finally:
        with flow._lock:
            flow._unlock_dispatch_in_flight = False


def check_and_trigger_unlock(flow: Any, chat_id: int, now: float) -> None:
    session = flow.mqtt.system_session
    system_online = flow.mqtt.system_status == "online"

    with flow._lock:
        stage = flow.stage
        pending_cmd = flow.pending_unlock_command_id
        attempts = flow.unlock_attempts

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
    cid = None
    should_retry = False
    with flow._lock:
        if cmd_id and flow.pending_unlock_command_id and cmd_id == flow.pending_unlock_command_id:
            flow.pending_unlock_command_id = None
            flow.pending_unlock_sent_at = 0.0
            cid = flow.chat_id or fallback_chat_id
            should_retry = (
                flow.stage == PowerFlowStage.UNLOCKING
                and flow.unlock_attempts < MAX_UNLOCK_ATTEMPTS
                and getattr(flow.mqtt, "system_status", None) == "online"
                and getattr(flow.mqtt, "system_session", None) in LOGIN_READY_SESSIONS
            )
    if cid is None:
        return
    if should_retry:
        LOG.warning(
            "Unlock command %s timed out before max attempts; retrying (%d/%d)",
            cmd_id,
            flow.unlock_attempts,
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
    mid: Optional[int],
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


def handle_unlock_decision(flow: Any, choice: str, chat_id: int, now: float, message_id: Optional[int] = None) -> None:
    if choice == "flow_unlock_no":
        with flow._lock:
            mid = flow.message_id or message_id
            stage = flow.stage
        text, markup = get_unlock_skipped_card(stage == PowerFlowStage.POWERING_ON, flow.ui.back_button)
        flow.ui.send_message(chat_id, text, reply_markup=markup, message_id=mid)
        flow.reset_flow()
        return

    if choice not in {"flow_unlock_yes", "flow_unlock_and_workspace", "flow_unlock_and_game", "flow_unlock_retry"}:
        return

    already_unlocking = False
    with flow._lock:
        if choice == "flow_unlock_retry" and flow.stage != PowerFlowStage.UNLOCK_FAILED:
            return
        if flow.stage in (PowerFlowStage.WORKSPACE_RUNNING, PowerFlowStage.REBOOTING):
            LOG.info("Ignoring %s while stage=%s", choice, flow.stage)
            return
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
    flow.save_state()
    flow._update_launch_card(force=True, chat_id=chat_id)
    if not already_unlocking:
        flow.check_and_trigger_unlock(chat_id)


def prepare_unlock_success_locked(flow: Any, now: float) -> Optional[Tuple[str, Optional[str], Optional[int], Optional[str], Optional[str], Optional[str]]]:
    if flow.stage not in (
        PowerFlowStage.UNLOCKING,
        PowerFlowStage.POWERING_ON,
        PowerFlowStage.UNLOCK_FAILED,
    ):
        return None
    flow.pending_unlock_command_id = None
    mid = flow.message_id
    flow_id = flow.flow_id

    if flow.auto_launch_game and flow.target_game:
        game_key = flow.target_game
        vpn_key = flow.target_game_vpn or "incy"
        flow.auto_launch_game = False
        flow.stage = PowerFlowStage.WORKSPACE_RUNNING
        flow.expires_at = now + FLOW_TTL_SECONDS
        ws_id = f"game-{int(now)}"
        issue_token = getattr(flow, "_issue_operation_token_locked", None)
        if callable(issue_token):
            issue_token(workspace_id=ws_id)
        else:
            flow.workspace_cancelled = False
            flow.active_workspace_id = ws_id
        return "game", flow_id, mid, ws_id, game_key, vpn_key

    if flow.auto_launch_workspace:
        vpn_key = flow.target_workspace_vpn or "incy"
        flow.auto_launch_workspace = False
        flow.stage = PowerFlowStage.WORKSPACE_RUNNING
        flow.expires_at = now + FLOW_TTL_SECONDS
        ws_id = f"ws-{int(now)}"
        issue_token = getattr(flow, "_issue_operation_token_locked", None)
        if callable(issue_token):
            issue_token(workspace_id=ws_id)
        else:
            flow.workspace_cancelled = False
            flow.active_workspace_id = ws_id
        return "workspace", flow_id, mid, ws_id, None, vpn_key

    flow.stage = PowerFlowStage.WAITING_WORKSPACE_DECISION
    flow.expires_at = now + FLOW_TTL_SECONDS
    flow.auto_launch_workspace = False
    return "decision", flow_id, mid, None, None, None


def on_unlock_success(flow: Any, chat_id: int, now: float, *, manual: bool = False) -> None:
    with flow._lock:
        prep = prepare_unlock_success_locked(flow, now)
        if prep is None:
            LOG.info("Ignoring stale on_unlock_success while stage=%s", flow.stage)
            return
        cur_getter = getattr(flow, "_current_token_locked", None)
        op_token = cur_getter() if callable(cur_getter) else None
    mode, flow_id, mid, ws_id, game_key, vpn_key = prep
    flow.save_state()

    delivery = get_delivery(flow.ui)
    if mode in ("game", "workspace") and not mid and delivery is not None and delivery.in_event_context():
        assert ws_id is not None and vpn_key is not None

        def start_after_card() -> None:
            is_cur = getattr(flow, "is_current", None)
            if op_token is not None and callable(is_cur):
                if not is_cur(op_token):
                    return
                with flow._lock:
                    card_id = flow.message_id
            else:
                with flow._lock:
                    if flow.flow_id != flow_id or flow.active_workspace_id != ws_id or flow.stage != PowerFlowStage.WORKSPACE_RUNNING:
                        return
                    card_id = flow.message_id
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
    target_message = flow._resolve_target_message(mid, flow_id)
    flow.ui.send_message(chat_id, text, reply_markup=markup, message_id=target_message)


def on_unlock_failed(flow: Any, chat_id: int, reason: str) -> None:
    with flow._lock:
        if flow.stage not in (
            PowerFlowStage.UNLOCKING,
            PowerFlowStage.POWERING_ON,
            PowerFlowStage.REBOOTING,
            PowerFlowStage.UNLOCK_FAILED,
        ):
            LOG.info("Ignoring stale on_unlock_failed while stage=%s", flow.stage)
            return
        flow.stage = PowerFlowStage.UNLOCK_FAILED
        mid = flow.message_id
        flow_id = flow.flow_id
    flow.save_state()

    text, markup = get_unlock_failed_markup(reason)
    target_message = flow._resolve_target_message(mid, flow_id)
    flow.ui.send_message(chat_id, text, reply_markup=markup, message_id=target_message)
