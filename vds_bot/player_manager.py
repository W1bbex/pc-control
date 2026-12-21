#!/usr/bin/env python3
"""
Media Player Management Service for PC Control Bot.
Handles Yandex Music / Windows media transport cards, debounced live updates, and business chat routing.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any

from .bot_state import get_app_state_lock
from .card_ownership import capture_card_lease, is_card_owner, send_card_guarded
from .config import get_allowed_user_id
from .player_ui import player_card_caption, player_card_markup, player_card_text
from .telegram_delivery import get_delivery

LOG = logging.getLogger("pc-control-bot.player")


def _default_allowed_user_id() -> int:
    override = globals().get("ALLOWED_USER_ID")
    return override if override is not None else get_allowed_user_id()


def __getattr__(name: str) -> Any:
    if name == "ALLOWED_USER_ID":
        return get_allowed_user_id()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


class PlayerManager:
    """Service managing media player state updates and interactive cards."""

    def __init__(self, app: Any) -> None:
        self.app = app
        self._send_card_lock = threading.Lock()

    def handle_media_status_event(self, data: Any) -> None:
        if not isinstance(data, dict):
            return
        app = self.app
        data_copy = dict(data)
        now = time.time()
        lock = app.player_state.edit_lock

        with lock:
            msg_id = app.player_state.message_id
            chat_id = app.player_state.chat_id
            if not msg_id or not chat_id:
                return

            raw_last = getattr(app, "_last_rendered_media_data", {})
            last_rendered = raw_last if isinstance(raw_last, dict) else {}
            is_track_change = (
                not last_rendered
                or last_rendered.get("title") != data_copy.get("title")
                or last_rendered.get("artist") != data_copy.get("artist")
                or last_rendered.get("is_playing") != data_copy.get("is_playing")
                or last_rendered.get("is_liked") != data_copy.get("is_liked")
                or last_rendered.get("cover_url") != data_copy.get("cover_url")
                or last_rendered.get("emoji_ids") != data_copy.get("emoji_ids")
                or last_rendered.get("artist_avatar_id") != data_copy.get("artist_avatar_id")
            )
            min_interval = 0.5 if is_track_change else 2.8

            time_since = now - app.player_state.last_edit_time
            if time_since < min_interval:
                app._pending_player_data = data_copy
                if not getattr(app, "_player_timer_running", False):
                    app._player_timer_running = True
                    delay = max(0.1, min_interval - time_since)
                    timer = threading.Timer(delay, self.flush_pending_player_update)
                    app._player_timer = timer
                    timer.start()
                return
            existing_timer = getattr(app, "_player_timer", None)
            if existing_timer and existing_timer.is_alive():
                existing_timer.cancel()
            app._player_timer_running = False
            app.player_state.last_edit_time = now
            app._pending_player_data = None
            app._last_rendered_media_data = dict(data_copy)

        delivery = get_delivery(app.ui)
        if delivery is not None:
            delivery.submit(chat_id, lambda: self.render_and_send_player(chat_id, msg_id, data_copy))
        else:
            self.render_and_send_player(chat_id, msg_id, data_copy)

    def flush_pending_player_update(self) -> None:
        app = self.app
        lock = app.player_state.edit_lock
        with lock:
            app._player_timer_running = False
            data = getattr(app, "_pending_player_data", None)
            app._pending_player_data = None
            if not isinstance(data, dict) or not data:
                return
            msg_id = app.player_state.message_id
            chat_id = app.player_state.chat_id
            if not msg_id or not chat_id:
                return
            data_copy = dict(data)
            app.player_state.last_edit_time = time.time()
            app._last_rendered_media_data = dict(data_copy)

        delivery = get_delivery(app.ui)
        if delivery is not None:
            delivery.submit(chat_id, lambda: self.render_and_send_player(chat_id, msg_id, data_copy))
        else:
            self.render_and_send_player(chat_id, msg_id, data_copy)

    def update_dashboard_on_media(self, data: Any) -> None:
        app = self.app
        app_lock = get_app_state_lock(app)
        with app_lock:
            lease = capture_card_lease(app, view="main")
            menu_msg_id = lease.message_id
            if not menu_msg_id or not is_card_owner(app, lease):
                return

        def _send_update() -> None:
            try:
                text = app.monitoring.dashboard_text(data)
                markup = app._main_menu_markup()
                target_user_id = getattr(app, "allowed_user_id", _default_allowed_user_id())
                send_card_guarded(
                    app,
                    target_user_id,
                    text,
                    lease=lease,
                    lock=app_lock,
                    reply_markup=markup,
                    message_id=menu_msg_id,
                )
            except Exception:
                LOG.exception("Failed to update dashboard on media event")

        executor = getattr(app, "_executor", None)
        if executor is not None and getattr(app, "async_dispatch", False):
            try:
                executor.submit(_send_update)
            except RuntimeError as exc:
                LOG.debug("Skipped dashboard media update during shutdown: %s", exc)
        else:
            _send_update()

    @staticmethod
    def _clear_player_fields_if_match(app: Any, expected_msg_id: Any) -> None:
        if app.player_state.message_id != expected_msg_id:
            return
        app.player_state.message_id = None
        app.player_state.chat_id = None
        app.player_state.business_connection_id = None
        app.player_state.is_photo = False
        app.player_state.cover_url = None

    @staticmethod
    def _snapshot_and_cancel_player_timer(app: Any) -> tuple[Any, Any, Any]:
        timer = getattr(app, "_player_timer", None)
        if timer is not None:
            timer.cancel()
        app._player_timer_running = False
        app._pending_player_data = None
        return (
            app.player_state.message_id,
            app.player_state.chat_id,
            app.player_state.business_connection_id,
        )

    def delete_old_player_card(self, *, defer_cross_chat_delete: bool = False) -> bool:
        app = self.app
        lock = app.player_state.edit_lock
        with lock:
            old_msg_id, old_chat_id, old_conn_id = self._snapshot_and_cancel_player_timer(app)

        target_user_id = getattr(app, "allowed_user_id", _default_allowed_user_id())
        if old_chat_id == target_user_id:
            old_conn_id = None
        if not old_msg_id or not old_chat_id:
            return True

        delivery = get_delivery(app.ui)
        if defer_cross_chat_delete and delivery is not None:
            def _async_del() -> None:
                res = app.ui.delete_message(old_chat_id, old_msg_id, business_connection_id=old_conn_id)
                if res is not None and res is not False:
                    with lock:
                        self._clear_player_fields_if_match(app, old_msg_id)
            delivery.submit(old_chat_id, _async_del)
            return True

        try:
            res = app.ui.delete_message(old_chat_id, old_msg_id, business_connection_id=old_conn_id)
        except Exception as e:
            LOG.warning("Could not delete old player card %s in chat %s: %s", old_msg_id, old_chat_id, e)
            return False

        if res is None or res is False:
            LOG.warning("Old player card %s in chat %s was not deleted; preserving tracked reference", old_msg_id, old_chat_id)
            return False

        with lock:
            self._clear_player_fields_if_match(app, old_msg_id)
        return True

    def send_player_card(self, chat_id: int, media_state: Any, business_connection_id: str | None = None) -> Any:
        app = self.app
        delivery = get_delivery(app.ui)
        if delivery is not None:
            return delivery.run(
                chat_id,
                lambda: self._send_player_card_serialized(chat_id, media_state, business_connection_id=business_connection_id),
            )
        with self._send_card_lock:
            return self._send_player_card_serialized(chat_id, media_state, business_connection_id=business_connection_id)

    def _send_player_card_serialized(self, chat_id: int, media_state: Any, business_connection_id: str | None = None) -> Any:
        app = self.app
        target_user_id = getattr(app, "allowed_user_id", _default_allowed_user_id())
        if chat_id == target_user_id:
            business_connection_id = None
        lock = app.player_state.edit_lock
        with lock:
            old_chat_id = app.player_state.chat_id
        self.delete_old_player_card(defer_cross_chat_delete=bool(old_chat_id and old_chat_id != chat_id))
        cover_url = media_state.get("cover_url") if media_state else None
        markup = player_card_markup(media_state)

        res = None
        is_photo = False
        if cover_url:
            caption = player_card_caption(media_state)
            res = app.ui.send_photo(
                chat_id,
                cover_url,
                caption=caption,
                reply_markup=markup,
                business_connection_id=business_connection_id,
            )
            if res and isinstance(res, dict) and "message_id" in res:
                is_photo = True
                app.failed_cover_url = None
            else:
                app.failed_cover_url = cover_url
        else:
            app.failed_cover_url = None

        if not res or not isinstance(res, dict) or "message_id" not in res:
            text = player_card_text(media_state)
            res = app.ui.send_message(
                chat_id,
                text,
                reply_markup=markup,
                business_connection_id=business_connection_id,
            )
            is_photo = False

        if res and isinstance(res, dict) and "message_id" in res:
            def _store_active() -> None:
                app.player_state.message_id = res["message_id"]
                app.player_state.chat_id = chat_id
                app.player_state.business_connection_id = business_connection_id
                app.player_state.is_photo = is_photo
                app.player_state.cover_url = cover_url if is_photo else None
                app.player_state.last_edit_time = time.time()

            with app.player_state.edit_lock:
                _store_active()
            app.save_state()
            LOG.info("Active player set to chat %s msg %s (is_photo=%s, conn=%s)", chat_id, res["message_id"], is_photo, business_connection_id)
            return res
        return None

    def _update_photo_player_card(self, chat_id: int, msg_id: int, safe_data: dict[str, Any], cover_url: Any, last_cover: Any, markup: Any, conn_id: str | None) -> None:
        app = self.app
        caption = player_card_caption(safe_data)
        if cover_url and cover_url != last_cover:
            edit_res = app.ui.edit_message_media(
                chat_id,
                msg_id,
                cover_url,
                caption=caption,
                reply_markup=markup,
                business_connection_id=conn_id,
            )
            if isinstance(edit_res, dict) and "message_id" in edit_res:
                with app.player_state.edit_lock:
                    if app.player_state.message_id == msg_id:
                        app.player_state.cover_url = cover_url
                return
        app.ui.edit_message_caption(
            chat_id,
            msg_id,
            caption,
            reply_markup=markup,
            business_connection_id=conn_id,
        )

    def _update_text_player_card(self, chat_id: int, msg_id: int, safe_data: dict[str, Any], markup: Any, conn_id: str | None) -> None:
        app = self.app
        edit_res = app.ui.send_message(
            chat_id,
            player_card_text(safe_data),
            reply_markup=markup,
            message_id=msg_id,
            business_connection_id=conn_id,
        )
        if not (isinstance(edit_res, dict) and edit_res.get("message_id") and not edit_res.get("not_modified")):
            return
        new_mid = edit_res["message_id"]
        if new_mid != msg_id:
            with app.player_state.edit_lock:
                if app.player_state.message_id == msg_id:
                    app.player_state.message_id = new_mid
            app.save_state()

    def render_and_send_player(self, chat_id: int, msg_id: int, data: Any) -> None:
        app = self.app
        safe_data = data if isinstance(data, dict) else {}
        with app.player_state.edit_lock:
            if app.player_state.message_id != msg_id:
                return
            conn_id = app.player_state.business_connection_id
            is_photo = app.player_state.is_photo
            last_cover = app.player_state.cover_url
            failed_cover = getattr(app, "failed_cover_url", None)

        target_user_id = getattr(app, "allowed_user_id", _default_allowed_user_id())
        if chat_id == target_user_id:
            conn_id = None
        markup = player_card_markup(safe_data)
        cover_url = safe_data.get("cover_url")

        if not is_photo and cover_url and cover_url != failed_cover:
            self.send_player_card(chat_id, safe_data, business_connection_id=conn_id)
            return

        try:
            if is_photo:
                self._update_photo_player_card(chat_id, msg_id, safe_data, cover_url, last_cover, markup, conn_id)
            else:
                self._update_text_player_card(chat_id, msg_id, safe_data, markup, conn_id)
        except Exception as e:
            LOG.warning("Failed updating player card %s: %s", msg_id, e)
