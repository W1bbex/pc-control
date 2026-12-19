#!/usr/bin/env python3
"""Unlock attempt, decision, ACK, timeout, and completion handlers for PowerFlowManager."""

from __future__ import annotations

import logging
import uuid
from typing import Any, Optional

from .power_state import PowerFlowStage
from .power_transitions import (
    LOGIN_READY_SESSIONS,
    MAX_UNLOCK_ATTEMPTS,
    UNLOCK_ACK_TIMEOUT_SECONDS,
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
    card_id: Optional[int],
    ws_id: str,
    game_key: Optional[str],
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


def claim_unlock_attempt(flow: Any, now: float) -> tuple[bool, Optional[str]]:
    return flow.claim_unlock_attempt_state(now)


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
        mid, stage = flow.snapshot_skip_unlock(message_id)
        text, markup = get_unlock_skipped_card(stage == PowerFlowStage.POWERING_ON, flow.ui.templates.back_button)
        flow.ui.send_message(chat_id, text, reply_markup=markup, message_id=mid)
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
