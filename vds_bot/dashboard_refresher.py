#!/usr/bin/env python3
"""Main Dashboard Auto-Refresh Service under CardOwnership Leases."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from typing import Any

from .bot_state import get_app_state_lock
from .card_ownership import (
    capture_card_lease,
    is_card_owner,
    replace_card_message_id,
    send_card_guarded,
)
from .config import get_env

LOG = logging.getLogger("pc-control-bot.dashboard_refresher")

_TELEGRAM_CLIENTS = ("telegram", "ayugram", "kotatogram", "64gram", "unigram")


def is_user_in_telegram_on_pc(app: Any) -> bool:
    """Return True when the active PC user appears to have Telegram open and non-idle."""
    session = getattr(app.mqtt, "system_session", "")
    if session in ("locked", "login_screen"):
        return False
    desk_status = getattr(app.mqtt, "desktop_status", None)
    if session != "unlocked" and desk_status != "online":
        return False
    age = app.monitoring.telemetry_age()
    if age is None or age > 30.0:
        return False
    telemetry = app.monitoring.latest_telemetry or {}
    active_app = (telemetry.get("active_application") or "").lower()
    if not any(client in active_app for client in _TELEGRAM_CLIENTS):
        return False
    idle = telemetry.get("idle_seconds")
    return not (idle is not None and idle > 300)


def _compute_dashboard_refresh_interval(telemetry: Any) -> float:
    if not isinstance(telemetry, dict):
        telemetry = {}
    in_pc_control = telemetry.get("in_pc_control_chat") is True
    if not in_pc_control:
        active_title = str(telemetry.get("active_window_title") or "").lower()
        bot_username = get_env("TELEGRAM_BOT_USERNAME", "").strip().lstrip("@").lower()
        in_pc_control = "pc control" in active_title or (bool(bot_username) and bot_username in active_title)
    return 5.0 if in_pc_control else 10.0


def _execute_dashboard_refresh(app: Any, app_lock: threading.RLock, allowed_user_id: int) -> None:
    try:
        with app_lock:
            lease = capture_card_lease(app, view="main")
            expected_mid = lease.message_id
            if not expected_mid or not is_card_owner(app, lease):
                return

        target_user = getattr(app, "allowed_user_id", allowed_user_id)
        media_state = app.player_state.latest_media or getattr(app.mqtt, "last_media_state", {})
        text = app.monitoring.dashboard_text(media_state)
        markup = app._main_menu_markup()
        res = send_card_guarded(
            app,
            target_user,
            text,
            lease=lease,
            lock=app_lock,
            reply_markup=markup,
            message_id=expected_mid,
        )
        if isinstance(res, dict) and res.get("message_id") and not res.get("not_modified"):
            new_mid = res["message_id"]
            if new_mid != expected_mid:
                with app_lock:
                    updated = replace_card_message_id(app, lease, new_mid)
                if updated:
                    app.save_state()
        elif not res:
            LOG.debug("Auto-refresh of main menu message %s returned None", expected_mid)
    except Exception:
        LOG.exception("Failed to auto-refresh main menu")
    finally:
        with app_lock:
            app._dashboard_refresh_in_flight = False


def check_dashboard_auto_refresh(
    app: Any,
    now: float,
    *,
    allowed_user_id: int = 0,
    is_in_telegram_fn: Callable[[], bool] | None = None,
) -> None:
    """Refresh main dashboard card periodically while user views Telegram on PC."""
    app_lock = get_app_state_lock(app)
    with app_lock:
        initial_lease = capture_card_lease(app, view="main")
        if not initial_lease.message_id or not is_card_owner(app, initial_lease):
            return

    active_in_tg = is_in_telegram_fn() if is_in_telegram_fn is not None else is_user_in_telegram_on_pc(app)
    if not active_in_tg:
        return

    refresh_interval = _compute_dashboard_refresh_interval(app.monitoring.latest_telemetry)
    with app_lock:
        if now - getattr(app, "last_dashboard_auto_refresh", 0.0) < refresh_interval:
            return
        if getattr(app, "_dashboard_refresh_in_flight", False):
            return
        app.last_dashboard_auto_refresh = now
        app._dashboard_refresh_in_flight = True

    executor = getattr(app, "_executor", None)
    if executor is not None and getattr(app, "async_dispatch", False):
        try:
            executor.submit(_execute_dashboard_refresh, app, app_lock, allowed_user_id)
        except Exception:
            with app_lock:
                app._dashboard_refresh_in_flight = False
    else:
        _execute_dashboard_refresh(app, app_lock, allowed_user_id)
