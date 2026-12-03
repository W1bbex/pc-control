"""Timing and readiness rules for reboot and unlock transitions."""

REBOOT_GRACE_SECONDS = 25.0
UNLOCK_ACK_TIMEOUT_SECONDS = 45.0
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
