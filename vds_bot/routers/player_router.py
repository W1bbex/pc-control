#!/usr/bin/env python3
"""Player Router: handles callbacks for media player controls, tracks, and sound/volume."""

import logging
import math
import time
from typing import Any

LOG = logging.getLogger("pc-control-bot.routers.player")


def _safe_float(val, default=0.0):
    if val is None or isinstance(val, bool):
        return default
    try:
        parsed = float(val)
    except (TypeError, ValueError):
        return default
    return parsed if math.isfinite(parsed) else default


def route_player_callback(app, data: str, chat_id: int, message_id: int, callback_id: str, business_connection_id: str | None = None) -> bool:
    """Handle media player and sound callback queries. Returns True if handled, False otherwise."""
    # 1. Player Controls
    if data.startswith("player_"):
        action = data.replace("player_", "", 1)
        if action not in {"toggle_play", "seek_fwd_10", "seek_back_10", "next", "prev", "wave", "toggle_like"}:
            app.ui.answer_callback(callback_id, "Неизвестное действие плеера", alert=True)
            return True

        player_lock = getattr(app, "player_edit_lock", None)

        def _claim_active():
            prev_msg_id = getattr(app, "active_player_message_id", None)
            if message_id and prev_msg_id and message_id != prev_msg_id:
                app.active_player_is_photo = False
                app.active_player_cover_url = None
            app.active_player_message_id = message_id
            app.active_player_chat_id = chat_id
            app.active_player_business_connection_id = None if chat_id == app.allowed_user_id else business_connection_id
            return dict(getattr(app, "latest_media_state", None) or getattr(app.mqtt, "last_media_state", {}) or {})

        if player_lock:
            with player_lock:
                media_state = _claim_active()
        else:
            media_state = _claim_active()

        # Optimistic state update for instant UI button feedback (<50ms)
        is_active = bool(media_state.get("active"))
        optimistic_patch: dict[str, Any] = {}
        sent_ok = True

        def _reset_edit_throttle():
            if player_lock:
                with player_lock:
                    app.last_player_edit_time = 0.0
            else:
                app.last_player_edit_time = 0.0

        if action == "toggle_play":
            sent_ok = bool(app.mqtt.send_media_command("toggle_play"))
            if sent_ok and is_active:
                optimistic_patch["is_playing"] = not media_state.get("is_playing", False)
        elif action == "seek_fwd_10":
            sent_ok = bool(app.mqtt.send_media_command("seek", delta=10))
            if sent_ok and is_active:
                dur = _safe_float(media_state.get("duration"), 0.0)
                cur_pos = _safe_float(media_state.get("position"), 0.0)
                optimistic_patch["position"] = min(dur, cur_pos + 10.0) if dur > 0 else cur_pos + 10.0
        elif action == "seek_back_10":
            sent_ok = bool(app.mqtt.send_media_command("seek", delta=-10))
            if sent_ok and is_active:
                cur_pos = _safe_float(media_state.get("position"), 0.0)
                optimistic_patch["position"] = max(0.0, cur_pos - 10.0)
        elif action == "next":
            sent_ok = bool(app.mqtt.send_media_command("next"))
            if sent_ok:
                _reset_edit_throttle()
        elif action == "prev":
            sent_ok = bool(app.mqtt.send_media_command("prev"))
            if sent_ok:
                _reset_edit_throttle()
        elif action == "wave":
            sent_ok = bool(app.mqtt.send_media_command("wave"))
            if sent_ok:
                _reset_edit_throttle()
        elif action == "toggle_like":
            sent_ok = bool(app.mqtt.send_media_command("toggle_like"))
            if sent_ok and is_active:
                new_liked = not media_state.get("is_liked", False)
                optimistic_patch["is_liked"] = new_liked
                toast = "❤️ Добавлено в Мою волну / Любимые" if new_liked else "💔 Удалено из любимых"
                app.ui.answer_callback(callback_id, text=toast)
            elif not sent_ok:
                app.ui.answer_callback(callback_id, text="❌ Команда не отправлена: MQTT недоступен", alert=True)
            else:
                app.ui.answer_callback(callback_id)

        if action != "toggle_like":
            if sent_ok:
                app.ui.answer_callback(callback_id)
            else:
                app.ui.answer_callback(
                    callback_id,
                    "Команда управления плеером не доставлена (MQTT/ПК недоступен).",
                    alert=True,
                )

        if optimistic_patch and message_id:
            def _apply_patch():
                current = dict(getattr(app, "latest_media_state", None) or getattr(app.mqtt, "last_media_state", {}) or {})
                current.update(optimistic_patch)
                app.latest_media_state = current
                app.last_player_edit_time = time.time()
                return dict(current)

            if player_lock:
                with player_lock:
                    render_state = _apply_patch()
            else:
                render_state = _apply_patch()
            app.player.render_and_send_player(chat_id, message_id, render_state)
        return True

    # 3. Sound Menu Navigation
    if data == "sound_menu":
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
        return True

    # 4. Volume Adjustment
    if data.startswith("volume:"):
        value = data.split(":", 1)[1]
        args: dict[str, Any]
        if value == "toggle":
            args = {"toggle": True}
        elif value in {"25", "50", "75", "100"}:
            args = {"percent": int(value)}
        else:
            app.ui.answer_callback(callback_id, "Неизвестный уровень громкости", alert=True)
            return True
        cmd_id = app.mqtt.publish_desktop_action("volume", args)
        if cmd_id:
            app.ui.answer_callback(callback_id, "Меняю громкость...")
        else:
            app.ui.answer_callback(callback_id, "Не удалось изменить громкость: MQTT недоступен.", alert=True)
        return True

    return False
