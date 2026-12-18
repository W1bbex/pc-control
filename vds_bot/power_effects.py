#!/usr/bin/env python3
"""External I/O Side-Effect Coordinator for PowerFlowManager."""

from __future__ import annotations

import logging
import threading
from typing import Any, Optional

from .power_state import OperationToken, PowerFlowStage
from .power_ui import (
    get_already_on_text,
    get_esp_offline_text,
    get_esp_send_failed_text,
    get_flow_timeout_card,
    get_setup_cancelled_card,
    render_launch_card,
)
from .telegram_delivery import send_message_with_callback

LOG = logging.getLogger("pc-control-bot.power_effects")


def request_power_on_esp(flow: Any, chat_id: int, mid: Optional[int]) -> bool:
    """Validate PC/ESP readiness and publish PRESS pulse to start the machine."""
    pc_state = flow.mqtt.health.evaluate_pc_state()
    state_str = getattr(getattr(pc_state, "state", None), "value", str(getattr(pc_state, "state", "")))
    markup = flow.ui.power_menu_markup(
        pc_state=pc_state,
        session=flow.mqtt.system_session,
        system_status=flow.mqtt.system_status,
    )
    if state_str in ("READY", "DEGRADED", "LOCKED", "BOOTING") or flow.mqtt.system_status == "online" or flow.mqtt.desktop_status == "online":
        LOG.warning("start_power_on ignored: PC is already running (state=%s, system=%s)", state_str, flow.mqtt.system_status)
        flow.ui.send_message(chat_id, get_already_on_text(pc_state.label), reply_markup=markup)
        return False

    esp_status = getattr(flow.mqtt, "esp_status", None)
    if esp_status != "online":
        LOG.warning("start_power_on rejected: ESP8266 is not online (status=%s)", esp_status)
        flow.ui.send_message(chat_id, get_esp_offline_text(esp_status or "offline"), reply_markup=markup, message_id=mid)
        return False

    if not flow.mqtt.publish_esp_action("PRESS"):
        LOG.error("Failed to publish PRESS command to ESP")
        flow.ui.send_message(chat_id, get_esp_send_failed_text(), reply_markup=markup, message_id=mid)
        return False
    return True


def apply_optional_power_on_led(flow: Any) -> None:
    try:
        led_state, user_color = flow.get_user_led_prefs() if callable(flow.get_user_led_prefs) else ("on", None)
        if led_state != "off":
            if user_color:
                flow.mqtt.publish_esp_action("LED_COLOR", value=user_color)
            else:
                flow.mqtt.publish_esp_action("LED_ON")
    except Exception:
        LOG.exception("Failed sending optional LED action on power on")


def send_flow_card(flow: Any, flow_id: Optional[str], chat_id: Optional[int], text: str, markup: dict) -> None:
    def remember_card(res):
        if res and res.get("message_id"):
            with flow._lock:
                if flow.flow_id != flow_id:
                    return
                flow.message_id = res["message_id"]
            flow.save_state()

    with flow._lock:
        mid = flow.message_id
    send_message_with_callback(flow.ui, chat_id, text, remember_card, reply_markup=markup, message_id=mid)


def _snapshot_launch_card_locked(flow: Any, now: float, *, force: bool, is_initial: bool, chat_id: Any):
    if flow.stage not in (PowerFlowStage.POWERING_ON, PowerFlowStage.UNLOCKING) or flow.selecting_mode:
        return None
    cid = chat_id or flow.chat_id
    if not cid:
        return None
    flow.chat_id = cid
    if not force and not is_initial and (now - flow.last_card_update_at < 2.5):
        return None

    created = flow.created_at or now
    elapsed = max(0, int(now - created))
    target_mode, target_detail, target_label = flow._get_target_mode_info()
    flow.last_card_update_at = now
    return {
        "cid": cid,
        "mid": flow.message_id,
        "flow_id": flow.flow_id,
        "stage": flow.stage,
        "elapsed": elapsed,
        "target_mode": target_mode,
        "target_detail": target_detail,
        "target_label": target_label,
        "win_elapsed": int(flow.win_online_at - created) if flow.win_online_at else None,
        "logon_elapsed": int(flow.logon_ready_at - created) if flow.logon_ready_at else None,
        "unlocked_elapsed": int(flow.unlocked_at - created) if flow.unlocked_at else None,
        "unlock_attempts": flow.unlock_attempts,
        "auto_game": flow.auto_launch_game,
        "auto_workspace": flow.auto_launch_workspace,
    }


def update_launch_card(flow: Any, now: float, *, force: bool = False, is_initial: bool = False, chat_id: Any = None) -> None:
    with flow._lock:
        snap = _snapshot_launch_card_locked(flow, now, force=force, is_initial=is_initial, chat_id=chat_id)
    if snap is None:
        return

    text, markup = render_launch_card(
        flow.ui,
        stage=snap["stage"],
        elapsed=snap["elapsed"],
        session_status=getattr(flow.mqtt, "system_session", "unknown"),
        system_status=getattr(flow.mqtt, "system_status", "offline"),
        target_mode=snap["target_mode"],
        target_detail=snap["target_detail"],
        target_label=snap["target_label"],
        unlock_attempts=snap["unlock_attempts"],
        win_elapsed=snap["win_elapsed"],
        logon_elapsed=snap["logon_elapsed"],
        unlocked_elapsed=snap["unlocked_elapsed"],
        is_delayed=(snap["elapsed"] >= 60),
        auto_game=snap["auto_game"],
        auto_workspace=snap["auto_workspace"],
    )

    mid = snap["mid"]
    flow_id = snap["flow_id"]

    def remember_card(res):
        if not res or not res.get("message_id") or mid:
            return
        updated_msg_id = False
        with flow._lock:
            if flow.flow_id == flow_id and flow.stage != PowerFlowStage.IDLE and not flow.message_id:
                flow.message_id = res["message_id"]
                updated_msg_id = True
        if updated_msg_id:
            flow.save_state()

    target_message = flow._resolve_target_message(mid, flow_id)
    send_message_with_callback(flow.ui, snap["cid"], text, remember_card, reply_markup=markup, message_id=target_message)


def dispatch_workspace_cancel(flow: Any, chat_id: int, *, expected_token: Optional[OperationToken] = None):
    dispatch_lock = getattr(flow, "_workspace_dispatch_lock", None)
    if dispatch_lock is None:
        dispatch_lock = threading.Lock()
        flow._workspace_dispatch_lock = dispatch_lock
    with dispatch_lock:
        with flow._lock:
            if expected_token is not None and flow._current_token_locked() != expected_token:
                return False
            flow.workspace_cancelled = True
            ws_id = flow.active_workspace_id
            mid = flow.message_id or flow.workspace_card_msg_id
        if ws_id:
            sent_id = flow.mqtt.publish_desktop_action("cancel_workspace", {"workspace_id": ws_id})
            delivered = bool(sent_id)
            if not delivered:
                LOG.warning("Failed to publish cancel_workspace for %s (MQTT offline or publish error)", ws_id)
        else:
            delivered = False
            LOG.warning("Cannot deliver cancel_workspace: active_workspace_id is missing (flow reset or incomplete restore)")

    text, markup = get_setup_cancelled_card(
        bool(ws_id and str(ws_id).startswith("game")),
        flow.ui.back_button,
        delivered=delivered,
    )
    flow.ui.send_message(chat_id, text, reply_markup=markup, message_id=mid)
    return None


def execute_timeout_side_effects(
    flow: Any,
    *,
    flow_id: Optional[str],
    stage_at_timeout: str,
    chat_id: Optional[int],
    msg_id: Optional[int],
    ws_id: Optional[str],
    timeout_token: Optional[OperationToken],
) -> None:
    if stage_at_timeout == PowerFlowStage.WORKSPACE_RUNNING:
        if callable(flow.on_workspace_timeout_cb):
            try:
                flow.on_workspace_timeout_cb()
            except Exception:
                LOG.exception("Failed invoking on_workspace_timeout_cb")
        if ws_id:
            try:
                flow.mqtt.publish_desktop_action("cancel_workspace", {"workspace_id": ws_id})
            except Exception:
                LOG.exception("Failed publishing cancel_workspace on flow timeout")

    if timeout_token is not None:
        flow.reset_flow(expected_token=timeout_token)
    else:
        flow.reset_flow(expected_flow_id=flow_id, expected_stage=stage_at_timeout)

    if chat_id:
        try:
            text, markup = get_flow_timeout_card(stage_at_timeout == PowerFlowStage.REBOOTING, flow.ui.back_button)
            flow.ui.send_message(chat_id, text, reply_markup=markup, message_id=msg_id)
        except Exception:
            LOG.exception("Failed to send flow timeout notification to chat %s", chat_id)
