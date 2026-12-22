#!/usr/bin/env python3
"""External I/O Side-Effect Coordinator for PowerFlowManager."""

from __future__ import annotations

import logging
import time
import uuid
from typing import Any

from .power_state import FLOW_TTL_SECONDS, OperationToken, PowerFlowStage
from .power_transitions import (
    can_start_power_on,
    checked_stage,
    get_current_system_boot_id,
    is_valid_stage_transition,
)
from .power_ui import (
    get_already_on_text,
    get_esp_offline_text,
    get_esp_send_failed_text,
    get_flow_timeout_card,
    get_manual_unlock_in_flight_text,
    get_manual_unlock_waiting_text,
    get_rebooting_card,
    get_setup_cancelled_card,
    get_unlocking_markup,
    render_launch_card,
    resolve_target_mode_info,
)
from .telegram_delivery import send_message_with_callback

LOG = logging.getLogger("pc-control-bot.power_effects")


def request_power_on_esp(flow: Any, chat_id: int, mid: int | None) -> bool:
    """Validate PC/ESP readiness and publish PRESS pulse to start the machine."""
    pc_state = flow.mqtt.health.evaluate_pc_state()
    state_str = getattr(getattr(pc_state, "state", None), "value", str(getattr(pc_state, "state", "")))
    markup = flow.ui.templates.power_menu_markup(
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


def send_flow_card(flow: Any, flow_id: str | None, chat_id: int | None, text: str, markup: dict[str, Any]) -> None:
    def remember_card(res: Any) -> None:
        if res and res.get("message_id"):
            if flow.record_flow_card_message_id(flow_id, res["message_id"]):
                flow.save_state()

    mid = flow.get_message_id()
    send_message_with_callback(flow.ui, chat_id, text, remember_card, reply_markup=markup, message_id=mid)


def update_launch_card(flow: Any, now: float, *, force: bool = False, is_initial: bool = False, chat_id: Any = None) -> None:
    snap = flow.snapshot_launch_card(now, force=force, is_initial=is_initial, chat_id=chat_id)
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

    def remember_card(res: Any) -> None:
        if not res or not res.get("message_id") or mid:
            return
        if flow.record_flow_card_message_id(flow_id, res["message_id"], only_when_empty=True):
            flow.save_state()

    target_message = flow.resolve_target_message(mid, flow_id)
    send_message_with_callback(flow.ui, snap["cid"], text, remember_card, reply_markup=markup, message_id=target_message)


def dispatch_workspace_cancel(flow: Any, chat_id: int, *, expected_token: OperationToken | None = None) -> bool | None:
    with flow.workspace_dispatch_lock:
        allowed, ws_id, mid = flow.cancel_active_workspace(expected_token=expected_token)
        if not allowed:
            return False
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
        flow.ui.templates.back_button,
        delivered=delivered,
    )
    flow.ui.send_message(chat_id, text, reply_markup=markup, message_id=mid)
    return None


def execute_timeout_side_effects(
    flow: Any,
    *,
    flow_id: str | None,
    stage_at_timeout: str,
    chat_id: int | None,
    msg_id: int | None,
    ws_id: str | None,
    timeout_token: OperationToken | None,
) -> None:
    if timeout_token is None or not flow.owns_operation(timeout_token, stage_at_timeout):
        return
    if stage_at_timeout == PowerFlowStage.WORKSPACE_RUNNING:
        if callable(flow.on_workspace_timeout_cb):
            try:
                flow.on_workspace_timeout_cb()
            except Exception:
                LOG.exception("Failed invoking on_workspace_timeout_cb")
        if ws_id and flow.owns_operation(timeout_token, stage_at_timeout):
            try:
                flow.mqtt.publish_desktop_action("cancel_workspace", {"workspace_id": ws_id})
            except Exception:
                LOG.exception("Failed publishing cancel_workspace on flow timeout")

    if not flow.reset_flow(expected_token=timeout_token, expected_stage=stage_at_timeout, expected_flow_id=flow_id):
        return

    if chat_id:
        try:
            text, markup = get_flow_timeout_card(stage_at_timeout == PowerFlowStage.REBOOTING, flow.ui.templates.back_button)
            flow.ui.send_message(
                chat_id, text, reply_markup=markup, message_id=msg_id,
                guard=lambda: flow.owns_reset_card(timeout_token),
            )
        except Exception:
            LOG.exception("Failed to send flow timeout notification to chat %s", chat_id)


def start_power_on(flow: Any, chat_id: int, message_id: int | None = None, *, vpn: str | None = None, game: str | None = None) -> None:
    now = time.time()
    with flow._lock:
        allowed, expired_waiting = can_start_power_on(
            flow.stage, flow.expires_at, now, starting_power_on=flow._starting_power_on,
        )
        if expired_waiting:
            LOG.info("Expired WAITING_WORKSPACE_DECISION flow; allowing new start_power_on")
            flow._reset_fields_locked()
        if not allowed:
            LOG.warning("start_power_on ignored: a power or unlock flow is active (stage=%s)", flow.stage)
            return
        flow._starting_power_on = True
        mid = message_id or flow.message_id

    try:
        if not request_power_on_esp(flow, chat_id, mid):
            return
        with flow._lock:
            flow._reset_fields_locked(
                stage=PowerFlowStage.UNLOCKING if vpn else PowerFlowStage.POWERING_ON,
                flow_id=str(uuid.uuid4()),
                chat_id=chat_id,
                message_id=message_id,
                preserve_message_id=True,
            )
            flow.auto_launch_workspace = bool(vpn and not game)
            flow.auto_launch_game = bool(vpn and game)
            flow.target_workspace_vpn = vpn if flow.auto_launch_workspace else None
            flow.target_game, flow.target_game_vpn = (game, vpn) if flow.auto_launch_game else (None, None)
            flow.created_at = time.time()
            flow.expires_at = flow.created_at + FLOW_TTL_SECONDS
            flow.last_card_update_at = flow.created_at
        flow.save_state()
        apply_optional_power_on_led(flow)
    finally:
        with flow._lock:
            flow._starting_power_on = False

    flow.update_launch_card(force=True, is_initial=True)


def start_reboot_flow(
    flow: Any,
    chat_id: int,
    message_id: int | None = None,
    unlock: bool = True,
    *,
    workspace_vpn: str | None = None,
    reboot_cmd_id: str | None = None,
    send_card: bool = True,
) -> str | None:
    now = time.time()
    initial_boot_id = get_current_system_boot_id(flow.mqtt)
    with flow._lock:
        flow._reset_fields_locked(
            stage=PowerFlowStage.REBOOTING,
            flow_id=str(uuid.uuid4()),
            chat_id=chat_id,
            message_id=message_id,
        )
        flow.reboot_with_unlock = bool(unlock)
        flow.reboot_started_at = now
        flow.reboot_cmd_id = reboot_cmd_id
        flow.reboot_initial_boot_id = initial_boot_id
        flow.created_at = now
        flow.expires_at = now + FLOW_TTL_SECONDS
        flow.target_workspace_vpn = workspace_vpn if unlock else None
        flow.auto_launch_workspace = bool(flow.target_workspace_vpn)
        _, workspace_vpn_label, _ = resolve_target_mode_info(
            auto_launch_workspace=flow.auto_launch_workspace,
            auto_launch_game=flow.auto_launch_game,
            target_workspace_vpn=flow.target_workspace_vpn,
            target_game=flow.target_game,
            target_game_vpn=flow.target_game_vpn,
            stage=flow.stage,
        )
        flow_id = flow.flow_id

    flow.save_state()
    if send_card:
        text, markup = get_rebooting_card(unlock, workspace_vpn_label)
        send_flow_card(flow, flow_id, chat_id, text, markup)
    return flow_id if isinstance(flow_id, str) else None


def send_rebooting_card(flow: Any, flow_id: str | None = None) -> bool:
    with flow._lock:
        if flow.stage != PowerFlowStage.REBOOTING or (flow_id is not None and flow.flow_id != flow_id):
            return False
        active_flow_id = flow.flow_id
        chat_id = flow.chat_id
        unlock = flow.reboot_with_unlock
        _, workspace_vpn_label, _ = resolve_target_mode_info(
            auto_launch_workspace=flow.auto_launch_workspace,
            auto_launch_game=flow.auto_launch_game,
            target_workspace_vpn=flow.target_workspace_vpn,
            target_game=flow.target_game,
            target_game_vpn=flow.target_game_vpn,
            stage=flow.stage,
        )
    text, markup = get_rebooting_card(unlock, workspace_vpn_label)
    send_flow_card(flow, active_flow_id, chat_id, text, markup)
    return True


def start_manual_unlock(
    flow: Any,
    chat_id: int,
    message_id: int | None = None,
    auto_launch_workspace: bool = False,
    *,
    workspace_vpn: str | None = None,
) -> None:
    already_in_flight = False
    with flow._lock:
        if flow.stage == PowerFlowStage.UNLOCKING and flow.pending_unlock_command_id:
            already_in_flight = True
            if auto_launch_workspace:
                flow.auto_launch_workspace = True
                flow.auto_launch_game = False
                flow.target_workspace_vpn = workspace_vpn or flow.target_workspace_vpn
        else:
            flow._reset_fields_locked(
                stage=PowerFlowStage.UNLOCKING,
                flow_id=str(uuid.uuid4()),
                chat_id=chat_id,
                message_id=message_id,
            )
            flow.created_at = time.time()
            flow.expires_at = flow.created_at + FLOW_TTL_SECONDS
            flow.auto_launch_workspace = bool(auto_launch_workspace)
            flow.target_workspace_vpn = workspace_vpn if auto_launch_workspace else None
        flow_id = flow.flow_id
        existing_mid = flow.message_id

    if already_in_flight:
        LOG.info("Manual unlock requested while an unlock command is already in-flight. Ignoring duplicate trigger.")
        if auto_launch_workspace:
            flow.save_state()
        flow.ui.send_message(
            chat_id,
            get_manual_unlock_in_flight_text(),
            reply_markup=None,
            message_id=message_id or existing_mid,
        )
        return

    flow.save_state()
    markup = get_unlocking_markup(auto_game=flow.auto_launch_game, auto_workspace=flow.auto_launch_workspace)
    send_flow_card(flow, flow_id, chat_id, get_manual_unlock_waiting_text(), markup)
    flow.check_and_trigger_unlock(chat_id)


def snapshot_launch_card(
    flow: Any,
    now: float,
    *,
    force: bool = False,
    is_initial: bool = False,
    chat_id: Any = None,
) -> dict[str, Any] | None:
    with flow._lock:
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
        target_mode, target_detail, target_label = resolve_target_mode_info(
            auto_launch_workspace=flow.auto_launch_workspace,
            auto_launch_game=flow.auto_launch_game,
            target_workspace_vpn=flow.target_workspace_vpn,
            target_game=flow.target_game,
            target_game_vpn=flow.target_game_vpn,
            stage=flow.stage,
        )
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


def configure_auto_launch(
    flow: Any,
    *,
    enable: bool,
    game: str | None,
    vpn: str,
    chat_id: int | None,
    message_id: int | None,
) -> None:
    from . import power_unlock

    now = time.time()
    with flow._lock:
        if flow.stage in (PowerFlowStage.WORKSPACE_RUNNING, PowerFlowStage.REBOOTING):
            LOG.info("Ignoring auto-launch update while stage=%s", flow.stage)
            return
        if not enable:
            flow.auto_launch_workspace = False
            cid = None
            already_unlocking = False
        else:
            already_unlocking = power_unlock.configure_unlocking_flow_locked(
                flow, now, chat_id=chat_id, message_id=message_id,
            )
            flow.workspace_cancelled = False
            flow.auto_launch_game = bool(game)
            flow.auto_launch_workspace = not bool(game)
            if game:
                flow.target_game = str(game)
                flow.target_game_vpn = str(vpn)
            else:
                flow.target_workspace_vpn = str(vpn)
            cid = chat_id or flow.chat_id
    flow.save_state()
    if cid:
        flow.update_launch_card(force=True, chat_id=cid)
        if not already_unlocking:
            flow.check_and_trigger_unlock(cid)


def start_direct_setup(
    flow: Any,
    chat_id: int,
    message_id: int | None = None,
    prefix: str = "ws",
    reject_if_running: bool = False,
) -> str | None:
    now = time.time()
    ws_id = f"{prefix}-{int(now)}"
    with flow._lock:
        if not is_valid_stage_transition(flow.stage, PowerFlowStage.WORKSPACE_RUNNING):
            return None
        if reject_if_running and flow.stage == PowerFlowStage.WORKSPACE_RUNNING:
            return None
        flow.flow_id = flow.flow_id or str(uuid.uuid4())
        flow.created_at = flow.created_at or now
        flow.expires_at = now + FLOW_TTL_SECONDS
        flow.chat_id = chat_id
        if message_id is not None:
            flow.message_id = message_id
        flow.stage = checked_stage(flow.stage, PowerFlowStage.WORKSPACE_RUNNING)
        flow._issue_operation_token_locked(workspace_id=ws_id)
    flow.save_state()
    return ws_id
