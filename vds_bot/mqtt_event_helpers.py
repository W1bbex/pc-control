#!/usr/bin/env python3
"""Pure payload helpers and standalone event handlers for MqttDispatcher."""

from __future__ import annotations

import json
import logging
import time
from datetime import datetime
from typing import Any

from .bot_state import get_app_state_lock
from .card_ownership import is_card_owner, pop_card_lease, send_card_guarded
from .mqtt_notifications import format_activity_error_card, format_stealth_exit_messages
from .pending_activity import consume_pending_activity
from .tz import MOSCOW

LOG = logging.getLogger("pc-control-bot.mqtt_event_helpers")


def unpack_screenshot_payload(payload: Any) -> tuple[dict[str, Any], bytes]:
    """Unpack binary screenshot payload: [4B BE header len][JSON header][JPEG bytes]."""
    if not isinstance(payload, bytes) or len(payload) < 4:
        raise ValueError("Payload too short for screenshot header length")
    header_len = int.from_bytes(payload[:4], "big")
    if len(payload) < 4 + header_len:
        raise ValueError("Payload truncated inside screenshot JSON header")
    header_json = payload[4 : 4 + header_len].decode("utf-8", errors="replace")
    header_data = json.loads(header_json)
    if not isinstance(header_data, dict):
        raise ValueError("Screenshot header must be a JSON object")
    return header_data, payload[4 + header_len :]


_STEP_KEYWORDS = (
    (("telegram", "ayugram"), "telegram"),
    (("music", "музыка"), "yandex_music"),
    (("dolphin",), "dolphin"),
    (("chrome",), "chrome"),
    (("happ",), "happ_vpn"),
    (("incy",), "incy_vpn"),
    (("antigravity",), "antigravity"),
    (("chatgpt", "gpt"), "chatgpt"),
    (("gta5", "gta 5"), "game_gta5"),
    (("roblox",), "game_roblox"),
    (("gtasa", "gta sa", "san andreas"), "game_gtasa"),
    (("minecraft", "tlauncher", "майн"), "game_minecraft"),
    (("warcraft", "war3", "frozen throne"), "game_warcraft3"),
)

WORKSPACE_PROGRESS_LABELS: dict[str, str] = {
    "verified": "✅",
    "already_running_verified": "✅",
    "ready": "✅",
    "vpn_connected": "✅",
    "connecting": "⏳ Подключение VPN...",
    "starting": "⏳ Запуск...",
    "skipped_optional": "⚠️ Пропущено",
    "failed": "❌",
}


def resolve_workspace_step_id(step_id: Any, app_name: Any) -> Any:
    """Resolve workspace step identifier from explicit step_id or human-readable label."""
    if step_id or not app_name:
        return step_id
    normalized = str(app_name).lower()
    for keywords, mapped_id in _STEP_KEYWORDS:
        if any(keyword in normalized for keyword in keywords):
            return mapped_id
    return step_id


def is_legacy_telemetry_screen_active(app: Any, target: Any, view_info: Any) -> bool:
    current_view = getattr(app, "current_menu_view", None)
    current_nav_gen = getattr(app, "_menu_nav_gen", 0)
    active_menu_mid = getattr(app, "active_main_menu_message_id", None)
    _req_chat_id_tmp, req_msg_id_tmp = target if isinstance(target, tuple) else (target, None)
    if isinstance(view_info, tuple):
        expected_nav_gen, expected_view = view_info
    else:
        expected_nav_gen, expected_view = view_info, None
    return (
        (expected_view is None or current_view == expected_view)
        and (expected_nav_gen is None or current_nav_gen == expected_nav_gen)
        and (active_menu_mid is None or req_msg_id_tmp is None or active_menu_mid == req_msg_id_tmp)
    )


def handle_stealth_exit_event(app: Any, data: Any = None) -> None:
    """Update cached stealth flag, active stealth card, and notify owner on exit."""
    LOG.info("Handling stealth_exit event: %s", data)
    app.last_stealth_exit_ts = time.time()
    if app.monitoring.latest_telemetry:
        app.monitoring.latest_telemetry["stealth_mode"] = False

    card = getattr(app, "active_stealth_card", None)
    app.active_stealth_card = None
    reason = (data or {}).get("reason", "local_hotkey")
    alert_header, active_card_text, standalone_text = format_stealth_exit_messages(reason)

    if card and isinstance(card, (tuple, list)) and len(card) == 2:
        chat_id, msg_id = card
        try:
            app.ui.send_message(
                chat_id,
                active_card_text,
                reply_markup=app.ui.templates.stealth_menu_markup(active=False),
                message_id=msg_id,
            )
        except Exception as err:
            LOG.warning("Failed editing active stealth card %s: %s", msg_id, err)
        try:
            app.ui.send_message(app.allowed_user_id, alert_header)
        except Exception as err:
            LOG.warning("Failed sending stealth exit alert: %s", err)
        return

    try:
        app.ui.send_message(
            app.allowed_user_id,
            standalone_text,
            reply_markup=app.ui.templates.stealth_menu_markup(active=False),
        )
    except Exception as err:
        LOG.warning("Failed sending stealth exit notification: %s", err)


def handle_activity_response_event(app: Any, data: Any) -> None:
    """Consume pending activity request lease and render activity card or error."""
    if not isinstance(data, dict):
        return
    req = data.get("req")
    if not isinstance(req, dict):
        req = {}
    raw_req_id = req.get("id")
    resp_req_id = str(raw_req_id).strip() if raw_req_id is not None else ""

    with get_app_state_lock(app):
        entry = consume_pending_activity(app, resp_req_id)
        lease = pop_card_lease(app, entry.req_id) if (entry is not None and entry.req_id) else None
        if entry is None or (lease is not None and not is_card_owner(app, lease)):
            return

    date_str = str(req.get("val") or datetime.now(MOSCOW).strftime("%Y-%m-%d"))
    app_lock = get_app_state_lock(app)
    error = data.get("error")
    if error:
        text, markup = format_activity_error_card(date_str, error, app.ui.templates.back_button)
    else:
        text = app.ui.templates.activity_card_text(data.get("result", []), date_str)
        markup = {"inline_keyboard": [app.ui.templates.back_button("menu")]}
    send_card_guarded(
        app,
        entry.chat_id,
        text,
        lease=lease,
        lock=app_lock,
        reply_markup=markup,
        message_id=entry.msg_id,
    )
