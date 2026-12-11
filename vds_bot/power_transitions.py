"""Timing and readiness rules for reboot and unlock transitions."""

import math
from typing import Any, Optional, Tuple

REBOOT_GRACE_SECONDS = 25.0
UNLOCK_ACK_TIMEOUT_SECONDS = 45.0
MAX_UNLOCK_ATTEMPTS = 2
GRACEFUL_SHUTDOWN_CLOCK_SKEW_SECONDS = 5.0
LOGIN_READY_SESSIONS = {"login_screen", "locked"}


def has_reboot_offline_signal(system_status, session):
    return system_status == "offline" or (
        system_status != "online" and session in {"unknown", "no_console"}
    )


def can_confirm_reboot(system_status, session, was_offline, elapsed):
    if system_status != "online":
        return False
    if was_offline:
        return session in LOGIN_READY_SESSIONS or session == "unlocked"
    return elapsed >= REBOOT_GRACE_SECONDS and session in LOGIN_READY_SESSIONS


def unlock_ack_expired(sent_at, now):
    return sent_at > 0.0 and now - sent_at > UNLOCK_ACK_TIMEOUT_SECONDS


def parse_graceful_shutdown_ts(event_ts: Any) -> Optional[float]:
    """Parse finite event timestamp from graceful_shutdown payload."""
    if event_ts is None or isinstance(event_ts, bool):
        return None
    try:
        val = float(event_ts)
    except (ValueError, TypeError):
        return None
    return val if math.isfinite(val) else None


def is_stale_graceful_shutdown(parsed_ts: Optional[float], flow_started_at: float) -> bool:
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
) -> Tuple[Optional[str], bool]:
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
    pending_unlock_command_id: Optional[str],
    unlock_attempts: int,
) -> Tuple[Optional[str], bool]:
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
