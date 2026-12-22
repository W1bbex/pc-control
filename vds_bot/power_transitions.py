"""Timing, transition tables, and pure FSM decision rules for power/reboot/unlock flows."""

from __future__ import annotations

import math
from typing import Any, Literal

from .power_state import PowerFlowStage, parse_flow_stage

UNLOCK_ACK_TIMEOUT_SECONDS = 45.0
MAX_UNLOCK_ATTEMPTS = 2
GRACEFUL_SHUTDOWN_CLOCK_SKEW_SECONDS = 5.0
LOGIN_READY_SESSIONS = {"login_screen", "locked"}

ACTIVE_POWER_ON_BLOCKING_STAGES = frozenset(
    {
        PowerFlowStage.POWERING_ON,
        PowerFlowStage.REBOOTING,
        PowerFlowStage.UNLOCKING,
        PowerFlowStage.WORKSPACE_RUNNING,
        PowerFlowStage.WAITING_WORKSPACE_DECISION,
    }
)

ALLOWED_STAGE_TRANSITIONS: dict[PowerFlowStage, frozenset[PowerFlowStage]] = {
    PowerFlowStage.IDLE: frozenset(
        {
            PowerFlowStage.IDLE,
            PowerFlowStage.POWERING_ON,
            PowerFlowStage.REBOOTING,
            PowerFlowStage.UNLOCKING,
            PowerFlowStage.WORKSPACE_RUNNING,
        }
    ),
    PowerFlowStage.POWERING_ON: frozenset(
        {
            PowerFlowStage.POWERING_ON,
            PowerFlowStage.UNLOCK_FAILED,
            PowerFlowStage.UNLOCKING,
            PowerFlowStage.WAITING_WORKSPACE_DECISION,
            PowerFlowStage.WORKSPACE_RUNNING,
            PowerFlowStage.IDLE,
        }
    ),
    PowerFlowStage.REBOOTING: frozenset(
        {
            PowerFlowStage.REBOOTING,
            PowerFlowStage.UNLOCK_FAILED,
            PowerFlowStage.UNLOCKING,
            PowerFlowStage.IDLE,
        }
    ),
    PowerFlowStage.UNLOCKING: frozenset(
        {
            PowerFlowStage.UNLOCKING,
            PowerFlowStage.UNLOCK_FAILED,
            PowerFlowStage.WAITING_WORKSPACE_DECISION,
            PowerFlowStage.WORKSPACE_RUNNING,
            PowerFlowStage.IDLE,
        }
    ),
    PowerFlowStage.UNLOCK_FAILED: frozenset(
        {
            PowerFlowStage.UNLOCK_FAILED,
            PowerFlowStage.UNLOCKING,
            PowerFlowStage.WAITING_WORKSPACE_DECISION,
            PowerFlowStage.WORKSPACE_RUNNING,
            PowerFlowStage.IDLE,
        }
    ),
    PowerFlowStage.WAITING_WORKSPACE_DECISION: frozenset(
        {
            PowerFlowStage.WAITING_WORKSPACE_DECISION,
            PowerFlowStage.WORKSPACE_RUNNING,
            PowerFlowStage.POWERING_ON,
            PowerFlowStage.UNLOCKING,
            PowerFlowStage.REBOOTING,
            PowerFlowStage.IDLE,
        }
    ),
    PowerFlowStage.WORKSPACE_RUNNING: frozenset(
        {
            PowerFlowStage.WORKSPACE_RUNNING,
            PowerFlowStage.IDLE,
        }
    ),
}


def is_valid_stage_transition(from_stage: str, to_stage: str) -> bool:
    """Return True when transitioning from from_stage to to_stage is permitted by the FSM."""
    try:
        src = parse_flow_stage(from_stage)
        dst = parse_flow_stage(to_stage)
    except ValueError:
        return False
    return dst in ALLOWED_STAGE_TRANSITIONS.get(src, frozenset())


def checked_stage(current: str, target: PowerFlowStage) -> PowerFlowStage:
    """Reject invalid edges within an operation. New operations start from IDLE."""
    if not is_valid_stage_transition(current, target):
        raise ValueError(f"Invalid power transition: {current} -> {target}")
    return target


def can_start_power_on(
    stage: str,
    expires_at: float,
    now: float,
    *,
    starting_power_on: bool,
) -> tuple[bool, bool]:
    """Return (allowed, expired_waiting_reset) for starting a power-on flow."""
    expired_waiting_reset = (
        stage == PowerFlowStage.WAITING_WORKSPACE_DECISION
        and expires_at > 0
        and now > expires_at
    )
    effective_stage = PowerFlowStage.IDLE if expired_waiting_reset else stage
    if starting_power_on or effective_stage in ACTIVE_POWER_ON_BLOCKING_STAGES:
        return False, expired_waiting_reset
    return True, expired_waiting_reset


def decide_reboot_ack(result: Any, data: dict[str, Any]) -> tuple[Literal["clear_cmd", "ignore", "fail"], str | None]:
    """Classify reboot ACK result into a pure FSM decision and optional failure reason."""
    if result == "executed":
        return "clear_cmd", None
    if result in ("progress", "duplicate_ignored"):
        return "ignore", None
    err = data.get("error")
    return "fail", str(err) if err else f"Ответ агента: {result}"


def decide_graceful_shutdown(
    stage: str,
    created_at: float,
    reboot_started_at: float,
    parsed_ts: float | None,
) -> Literal["noop", "ignore_stale", "mark_reboot_offline", "reset_flow"]:
    """Decide how a live graceful_shutdown signal affects the current flow stage."""
    if stage == PowerFlowStage.IDLE:
        return "noop"
    flow_started_at = max(float(created_at or 0.0), float(reboot_started_at or 0.0))
    if is_stale_graceful_shutdown(parsed_ts, flow_started_at):
        return "ignore_stale"
    if stage == PowerFlowStage.REBOOTING:
        return "mark_reboot_offline"
    return "reset_flow"


def is_flow_expired(stage: str, expires_at: float, now: float) -> bool:
    """Return True when an active (non-IDLE) flow has exceeded its expiration timestamp."""
    return stage != PowerFlowStage.IDLE and expires_at > 0 and now > expires_at


def has_reboot_offline_signal(system_status: Any, session: Any, *, mqtt_online: bool = True) -> bool:
    if not mqtt_online:
        return False
    return system_status == "offline" or (
        system_status != "online" and session in {"unknown", "no_console"}
    )


def can_confirm_reboot(
    system_status: Any,
    session: Any,
    was_offline: bool,
    _elapsed: float = 0.0,
    *,
    boot_id_changed: bool = False,
    same_boot_id: bool = False,
) -> bool:
    if system_status != "online":
        return False
    if same_boot_id and not boot_id_changed:
        return False
    if was_offline or boot_id_changed:
        return session in LOGIN_READY_SESSIONS or session == "unlocked"
    return False


def decide_reboot_session(
    sys_status: str,
    session: str,
    *,
    mqtt_online: bool,
    was_offline: bool,
    elapsed: float,
    boot_id_changed: bool,
    same_boot_id: bool,
    reboot_with_unlock: bool,
) -> tuple[str, bool]:
    """Return (decision, mark_offline) for session update while REBOOTING."""
    offline_signal = has_reboot_offline_signal(sys_status, session, mqtt_online=mqtt_online)
    effective_offline = was_offline or offline_signal
    mark_offline = bool(offline_signal and not was_offline)
    if offline_signal and sys_status == "offline":
        return "wait", mark_offline
    if not can_confirm_reboot(
        sys_status,
        session,
        effective_offline,
        elapsed,
        boot_id_changed=boot_id_changed,
        same_boot_id=same_boot_id,
    ):
        return "wait", mark_offline
    if reboot_with_unlock:
        return ("unlock_success" if session == "unlocked" else "reboot_unlock_wait"), mark_offline
    return "reboot_done", mark_offline


def unlock_ack_expired(sent_at: float, now: float) -> bool:
    return sent_at > 0.0 and now - sent_at > UNLOCK_ACK_TIMEOUT_SECONDS


def parse_graceful_shutdown_ts(event_ts: Any) -> float | None:
    """Parse finite event timestamp from graceful_shutdown payload."""
    if event_ts is None or isinstance(event_ts, bool):
        return None
    try:
        val = float(event_ts)
    except (ValueError, TypeError):
        return None
    return val if math.isfinite(val) else None


def is_stale_graceful_shutdown(parsed_ts: float | None, flow_started_at: float) -> bool:
    """Return True when graceful_shutdown predates the current flow start window."""
    return bool(
        parsed_ts is not None
        and parsed_ts > 0.0
        and flow_started_at > 0.0
        and (parsed_ts + GRACEFUL_SHUTDOWN_CLOCK_SKEW_SECONDS) < flow_started_at
    )


def decide_powering_on_session(
    session: str,
    *,
    auto_launch_workspace: bool,
    auto_launch_game: bool,
    selecting_mode: bool,
) -> tuple[str | None, bool]:
    """Return (action, update_power_card) for session update in POWERING_ON."""
    if session != "unlocked":
        return None, True
    if auto_launch_workspace or auto_launch_game:
        return "unlock_success", False
    if not selecting_mode:
        return "unlock_success_manual", False
    return None, True


def decide_unlocking_session(
    session: str,
    *,
    pending_unlock_command_id: str | None,
    unlock_attempts: int,
) -> tuple[str | None, bool]:
    """Return (action, waiting_for_login) for session update in UNLOCKING."""
    if session == "unlocked":
        return "unlock_success", False
    if session in LOGIN_READY_SESSIONS:
        if pending_unlock_command_id:
            return None, False
        if unlock_attempts < MAX_UNLOCK_ATTEMPTS:
            return "check_unlock", False
        return "unlock_fail", False
    if session in {"no_console", "unknown"}:
        return None, True
    return None, False


def get_current_system_boot_id(mqtt: Any) -> str | None:
    """Return active windows_system boot_id string from MQTT health state, if present."""
    health = getattr(mqtt, "health", None)
    components = getattr(health, "components", None)
    if not isinstance(components, dict):
        return None
    comp = components.get("windows_system")
    boot_id = getattr(comp, "boot_id", None)
    return boot_id if isinstance(boot_id, str) and boot_id else None


def is_mqtt_online_for_reboot(mqtt: Any) -> bool:
    """Return False when mqtt_online is False or broker health explicitly reports non-online."""
    if getattr(mqtt, "mqtt_online", True) is False:
        return False
    health = getattr(mqtt, "health", None)
    if health is not None and hasattr(health, "get_status"):
        broker_status = health.get_status("mqtt_broker")
        if isinstance(broker_status, str) and broker_status != "online":
            return False
    return True


def decide_unlock_attempt(
    stage: str,
    pending_unlock_command_id: str | None,
    pending_unlock_sent_at: float,
    unlock_attempts: int,
    dispatch_in_flight: bool,
    now: float,
) -> tuple[Literal["skip", "fail", "dispatch"], bool, str | None]:
    """Return (action, clear_pending_cmd, fail_reason) for claiming an unlock attempt."""
    if stage != PowerFlowStage.UNLOCKING:
        return "skip", False, None
    clear_pending = False
    if pending_unlock_command_id:
        if unlock_ack_expired(pending_unlock_sent_at, now):
            clear_pending = True
            if unlock_attempts >= MAX_UNLOCK_ATTEMPTS:
                return "fail", True, "Таймаут ответа от агента при разблокировке."
        else:
            return "skip", False, None
    if dispatch_in_flight:
        return "skip", clear_pending, None
    if unlock_attempts >= MAX_UNLOCK_ATTEMPTS:
        return "fail", clear_pending, "Не удалось разблокировать Windows за 2 попытки."
    return "dispatch", clear_pending, None
