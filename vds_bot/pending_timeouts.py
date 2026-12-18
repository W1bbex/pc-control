#!/usr/bin/env python3
"""Pending Command Timeout Eviction & User Notification Helpers."""

from __future__ import annotations

import logging
from typing import Any, List, Tuple

from .bot_state import (
    CardLease,
    expire_pending_activity_with_leases,
    get_app_state_lock,
    is_card_owner,
    pop_card_lease,
    send_card_guarded,
)
from .power_ui import (
    get_activity_timeout_card,
    get_ag_timeout_card,
    get_console_timeout_text,
)

LOG = logging.getLogger("pc-control-bot.pending_timeouts")

SCREENSHOT_TIMEOUT_SECONDS = 35


def _pop_expired_screenshots_locked(app: Any, now: float) -> List[Any]:
    pending_map = getattr(app, "pending_screenshots", {})
    timed_out: List[Any] = []
    for cmd_id, pending in list(pending_map.items()):
        if now - pending.get("requested_at", 0) >= SCREENSHOT_TIMEOUT_SECONDS:
            pending_map.pop(cmd_id, None)
            timed_out.append(pending)
    return timed_out


def _pop_expired_console_locked(app: Any, now: float) -> List[Any]:
    pending_map = getattr(app, "pending_console_cmds", {})
    timed_out: List[Any] = []
    for cmd_id, pending in list(pending_map.items()):
        started_at = pending.get("started_at", now) if isinstance(pending, dict) else now
        if now - started_at >= 60.0:
            pending_map.pop(cmd_id, None)
            timed_out.append(pending)
    return timed_out


def _pop_expired_ag_deadlines_locked(app: Any, now: float) -> List[Any]:
    pending_telem = getattr(app, "pending_telemetry_cmd_ids", {})
    pending_ag = getattr(app, "pending_antigravity_cmd_ids", {})
    cmd_timestamps = getattr(app, "pending_cmd_timestamps", {})
    cmd_deadlines = getattr(app, "pending_cmd_deadlines", {})
    pending_views = getattr(app, "pending_telemetry_views", {})
    pending_telem.pop(None, None)
    pending_ag.pop(None, None)

    timed_out_ag: List[Any] = []
    for cmd_id, ts in list(cmd_timestamps.items()):
        custom_deadline = cmd_deadlines.get(cmd_id)
        is_expired = now >= float(custom_deadline) if custom_deadline is not None else (now - float(ts) >= 60.0)
        if not is_expired:
            continue
        cmd_timestamps.pop(cmd_id, None)
        cmd_deadlines.pop(cmd_id, None)
        pending_telem.pop(cmd_id, None)
        pending_views.pop(cmd_id, None)
        lease = pop_card_lease(app, cmd_id)
        ag_pending = pending_ag.pop(cmd_id, None)
        if ag_pending and (lease is None or is_card_owner(app, lease)):
            if isinstance(ag_pending, tuple) and len(ag_pending) == 3:
                timed_out_ag.append((*ag_pending, lease))
            else:
                timed_out_ag.append(ag_pending)
    return timed_out_ag


def collect_expired_pending_locked(app: Any, now: float) -> Tuple[List[Any], List[Any], List[Any], List[Any]]:
    """Collect and evict expired pending commands while holding app state lock."""
    return (
        _pop_expired_screenshots_locked(app, now),
        _pop_expired_console_locked(app, now),
        _pop_expired_ag_deadlines_locked(app, now),
        expire_pending_activity_with_leases(app, now, ttl=15.0),
    )


def _notify_screenshot_timeouts(app: Any, timed_out_screenshots: List[Any]) -> None:
    for pending in timed_out_screenshots:
        chat_id = pending.get("chat_id") if isinstance(pending, dict) else None
        if not chat_id:
            continue
        try:
            app.ui.send_message(chat_id, "❌ Скриншот не получен за 35 секунд. Попробуй ещё раз.")
        except Exception as exc:
            LOG.debug("Screenshot timeout notify failed: %s", exc)


def _notify_console_timeouts(app: Any, timed_out_console: List[Any]) -> None:
    for pending in timed_out_console:
        if not (isinstance(pending, dict) and pending.get("chat_id")):
            continue
        fail_text = get_console_timeout_text(pending.get("command", ""))
        try:
            app.ui.send_message(pending["chat_id"], fail_text, message_id=pending.get("message_id"))
        except Exception as exc:
            LOG.debug("Console timeout notify failed: %s", exc)


def _notify_ag_timeouts(app: Any, timed_out_ag: List[Any], app_lock) -> None:
    for ag_item in timed_out_ag:
        if not (isinstance(ag_item, tuple) and len(ag_item) >= 3):
            continue
        c_id, m_id, act = ag_item[:3]
        ag_lease = ag_item[3] if len(ag_item) >= 4 and isinstance(ag_item[3], CardLease) else None
        try:
            text, markup = get_ag_timeout_card(act, bool(m_id), app.ui.back_button)
            send_card_guarded(
                app,
                c_id,
                text,
                lease=ag_lease,
                lock=app_lock,
                reply_markup=markup,
                message_id=m_id,
            )
        except Exception as exc:
            LOG.debug("Antigravity timeout notify failed: %s", exc)


def _notify_activity_timeouts(app: Any, timed_out_activity: List[Any], app_lock) -> None:
    for act_item in timed_out_activity or []:
        act_chat, act_msg = act_item[0], act_item[1]
        act_lease = act_item[2] if isinstance(act_item, tuple) and len(act_item) >= 3 else None
        try:
            text, markup = get_activity_timeout_card(app.ui.back_button)
            send_card_guarded(
                app,
                act_chat,
                text,
                lease=act_lease,
                lock=app_lock,
                reply_markup=markup,
                message_id=act_msg,
            )
        except Exception:
            LOG.exception("Failed to send activity timeout notification")


def notify_timed_out_items(
    app: Any,
    timed_out_screenshots: List[Any],
    timed_out_console: List[Any],
    timed_out_ag: List[Any],
    timed_out_activity: List[Any],
) -> None:
    """Send Telegram timeout notifications for expired requests outside state locks."""
    app_lock = get_app_state_lock(app)
    _notify_screenshot_timeouts(app, timed_out_screenshots)
    _notify_console_timeouts(app, timed_out_console)
    _notify_ag_timeouts(app, timed_out_ag, app_lock)
    _notify_activity_timeouts(app, timed_out_activity, app_lock)
