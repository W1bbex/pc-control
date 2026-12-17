#!/usr/bin/env python3
"""Player Router: handles callbacks for media player controls, tracks, and sound/volume."""

import logging
import math
import time
from contextlib import nullcontext
from typing import Any

LOG = logging.getLogger("pc-control-bot.routers.player")

_ALLOWED_PLAYER_ACTIONS = {
    "toggle_play",
    "seek_fwd_10",
    "seek_back_10",
    "next",
    "prev",
    "wave",
    "toggle_like",
}


def _safe_float(val, default=0.0):
    if val is None or isinstance(val, bool):
        return default
    try:
        parsed = float(val)
    except (TypeError, ValueError):
        return default
    return parsed if math.isfinite(parsed) else default


def _optional_lock(app):
    return getattr(app, "player_edit_lock", None) or nullcontext()


def _snapshot_media_state(app) -> dict[str, Any]:
    return dict(getattr(app, "latest_media_state", None) or getattr(app.mqtt, "last_media_state", {}) or {})


def _claim_active_player_card(
    app,
    chat_id: int,
    message_id: int,
    business_connection_id: str | None,
) -> dict[str, Any]:
    with _optional_lock(app):
        prev_msg_id = getattr(app, "active_player_message_id", None)
        if message_id and prev_msg_id and message_id != prev_msg_id:
            app.active_player_is_photo = False
            app.active_player_cover_url = None
        app.active_player_message_id = message_id
        app.active_player_chat_id = chat_id
        app.active_player_business_connection_id = None if chat_id == app.allowed_user_id else business_connection_id
        return _snapshot_media_state(app)


def _dispatch_player_command(app, action: str, media_state: dict[str, Any], is_active: bool) -> tuple[bool, dict[str, Any]]:
    optimistic_patch: dict[str, Any] = {}
    if action == "toggle_play":
        sent_ok = bool(app.mqtt.send_media_command("toggle_play"))
        if sent_ok and is_active:
            optimistic_patch["is_playing"] = not media_state.get("is_playing", False)
        return sent_ok, optimistic_patch

    if action in ("seek_fwd_10", "seek_back_10"):
        delta = 10 if action == "seek_fwd_10" else -10
        sent_ok = bool(app.mqtt.send_media_command("seek", delta=delta))
        if sent_ok and is_active:
            cur_pos = _safe_float(media_state.get("position"), 0.0)
            if delta > 0:
                dur = _safe_float(media_state.get("duration"), 0.0)
                optimistic_patch["position"] = min(dur, cur_pos + 10.0) if dur > 0 else cur_pos + 10.0
            else:
                optimistic_patch["position"] = max(0.0, cur_pos - 10.0)
        return sent_ok, optimistic_patch

    if action == "toggle_like":
        sent_ok = bool(app.mqtt.send_media_command("toggle_like"))
        if sent_ok and is_active:
            optimistic_patch["is_liked"] = not media_state.get("is_liked", False)
        return sent_ok, optimistic_patch

    sent_ok = bool(app.mqtt.send_media_command(action))
    if sent_ok:
        with _optional_lock(app):
            app.last_player_edit_time = 0.0
    return sent_ok, optimistic_patch


def _answer_player_callback(
    app,
    action: str,
    callback_id: str,
    sent_ok: bool,
    is_active: bool,
    optimistic_patch: dict[str, Any],
) -> None:
    if action == "toggle_like":
        if not sent_ok:
            app.ui.answer_callback(callback_id, text="❌ Команда не отправлена: MQTT недоступен", alert=True)
        elif is_active:
            toast = "❤️ Добавлено в Мою волну / Любимые" if optimistic_patch.get("is_liked") else "💔 Удалено из любимых"
            app.ui.answer_callback(callback_id, text=toast)
        else:
            app.ui.answer_callback(callback_id)
        return

    if sent_ok:
        app.ui.answer_callback(callback_id)
    else:
        app.ui.answer_callback(
            callback_id,
            "Команда управления плеером не доставлена (MQTT/ПК недоступен).",
            alert=True,
        )


def _apply_optimistic_player_patch(app, chat_id: int, message_id: int, optimistic_patch: dict[str, Any]) -> None:
    with _optional_lock(app):
        current = _snapshot_media_state(app)
        current.update(optimistic_patch)
        app.latest_media_state = current
        app.last_player_edit_time = time.time()
        render_state = dict(current)
    app.player.render_and_send_player(chat_id, message_id, render_state)


def _handle_player_action(
    app,
    action: str,
    chat_id: int,
    message_id: int,
    callback_id: str,
    business_connection_id: str | None,
) -> None:
    if action not in _ALLOWED_PLAYER_ACTIONS:
        app.ui.answer_callback(callback_id, "Неизвестное действие плеера", alert=True)
        return

    media_state = _claim_active_player_card(app, chat_id, message_id, business_connection_id)
    is_active = bool(media_state.get("active"))
    sent_ok, optimistic_patch = _dispatch_player_command(app, action, media_state, is_active)
    _answer_player_callback(app, action, callback_id, sent_ok, is_active, optimistic_patch)

    if optimistic_patch and message_id:
        _apply_optimistic_player_patch(app, chat_id, message_id, optimistic_patch)


def _handle_sound_menu(app, chat_id: int, message_id: int, callback_id: str) -> None:
    app.current_menu_view = "sound_menu"
    app.ui.answer_callback(callback_id)
    vol = None
    if hasattr(app, "monitoring") and app.monitoring.latest_telemetry:
        vol = app.monitoring.latest_telemetry.get("volume")
    app.ui.send_message(
        chat_id,
        app.ui.sound_menu_text(volume=vol),
        reply_markup=app.ui.sound_menu_markup(),
        message_id=message_id,
    )


def _handle_volume_callback(app, value: str, callback_id: str) -> None:
    args: dict[str, Any]
    if value == "toggle":
        args = {"toggle": True}
    elif value in {"25", "50", "75", "100"}:
        args = {"percent": int(value)}
    else:
        app.ui.answer_callback(callback_id, "Неизвестный уровень громкости", alert=True)
        return
    if app.mqtt.publish_desktop_action("volume", args):
        app.ui.answer_callback(callback_id, "Меняю громкость...")
    else:
        app.ui.answer_callback(callback_id, "Не удалось изменить громкость: MQTT недоступен.", alert=True)


def route_player_callback(app, data: str, chat_id: int, message_id: int, callback_id: str, business_connection_id: str | None = None) -> bool:
    """Handle media player and sound callback queries. Returns True if handled, False otherwise."""
    if data.startswith("player_"):
        _handle_player_action(app, data.replace("player_", "", 1), chat_id, message_id, callback_id, business_connection_id)
        return True
    if data == "sound_menu":
        _handle_sound_menu(app, chat_id, message_id, callback_id)
        return True
    if data.startswith("volume:"):
        _handle_volume_callback(app, data.split(":", 1)[1], callback_id)
        return True
    return False
