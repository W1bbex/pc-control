#!/usr/bin/env python3
"""
Media Player Management Service for PC Control Bot.
Handles Yandex Music / Windows media transport cards, debounced live updates, and business chat routing.
"""

import logging
import os
import threading
import time
from contextlib import nullcontext

LOG = logging.getLogger("pc-control-bot.player")
ALLOWED_USER_ID = int(os.environ.get("TELEGRAM_ALLOWED_USER_ID") or 0)

from .bot_state import capture_card_lease, is_card_owner
from .power_scheduler import get_app_state_lock
from .telegram_delivery import get_delivery


class PlayerManager:
    """Service managing media player state updates and interactive cards."""

    def __init__(self, app):
        self.app = app
        self._send_card_lock = threading.Lock()

    def handle_media_status_event(self, data):
        if not isinstance(data, dict):
            return
        app = self.app
        data_copy = dict(data)
        now = time.time()
        lock = getattr(app, "player_edit_lock", None) or nullcontext()

        with lock:
            msg_id = getattr(app, "active_player_message_id", None)
            chat_id = getattr(app, "active_player_chat_id", None)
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

            time_since = now - app.last_player_edit_time
            if time_since < min_interval:
                app._pending_player_data = data_copy
                if not getattr(app, "_player_timer_running", False):
                    app._player_timer_running = True
                    delay = max(0.1, min_interval - time_since)
                    timer = threading.Timer(delay, self.flush_pending_player_update)
                    app._player_timer = timer
                    timer.start()
                return
            timer = getattr(app, "_player_timer", None)
            if timer and timer.is_alive():
                timer.cancel()
            app._player_timer_running = False
            app.last_player_edit_time = now
            app._pending_player_data = None
            app._last_rendered_media_data = dict(data_copy)

        delivery = get_delivery(app.ui)
        if delivery is not None:
            delivery.submit(chat_id, lambda: self.render_and_send_player(chat_id, msg_id, data_copy))
        else:
            self.render_and_send_player(chat_id, msg_id, data_copy)

    def flush_pending_player_update(self):
        app = self.app
        lock = getattr(app, "player_edit_lock", None) or nullcontext()
        with lock:
            app._player_timer_running = False
            data = getattr(app, "_pending_player_data", None)
            app._pending_player_data = None
            if not isinstance(data, dict) or not data:
                return
            msg_id = getattr(app, "active_player_message_id", None)
            chat_id = getattr(app, "active_player_chat_id", None)
            if not msg_id or not chat_id:
                return
            data_copy = dict(data)
            app.last_player_edit_time = time.time()
            app._last_rendered_media_data = dict(data_copy)

        delivery = get_delivery(app.ui)
        if delivery is not None:
            delivery.submit(chat_id, lambda: self.render_and_send_player(chat_id, msg_id, data_copy))
        else:
            self.render_and_send_player(chat_id, msg_id, data_copy)

    def update_dashboard_on_media(self, data):
        app = self.app
        app_lock = get_app_state_lock(app)
        with app_lock:
            lease = capture_card_lease(app, view="main")
            menu_msg_id = lease.message_id
            if not menu_msg_id or not is_card_owner(app, lease):
                return

        def _send_update():
            try:
                with app_lock:
                    if not is_card_owner(app, lease):
                        return
                text = app.monitoring.dashboard_text(data)
                markup = app._main_menu_markup()
                target_user_id = getattr(app, "allowed_user_id", ALLOWED_USER_ID)
                app.ui.send_message(
                    target_user_id,
                    text,
                    reply_markup=markup,
                    message_id=menu_msg_id,
                )
            except Exception:
                LOG.exception("Failed to update dashboard on media event")

        executor = getattr(app, "_executor", None)
        if executor is not None and getattr(app, "async_dispatch", False):
            try:
                executor.submit(_send_update)
            except RuntimeError:
                pass
        else:
            _send_update()

    def delete_old_player_card(self, *, defer_cross_chat_delete: bool = False):
        app = self.app

        def _snapshot_fields():
            timer = getattr(app, "_player_timer", None)
            if timer is not None:
                timer.cancel()
            app._player_timer_running = False
            app._pending_player_data = None
            return (
                getattr(app, "active_player_message_id", None),
                getattr(app, "active_player_chat_id", None),
                getattr(app, "active_player_business_connection_id", None),
            )

        def _clear_fields_if_match(expected_msg_id):
            if getattr(app, "active_player_message_id", None) != expected_msg_id:
                return
            app.active_player_message_id = None
            app.active_player_chat_id = None
            app.active_player_business_connection_id = None
            app.active_player_is_photo = False
            app.active_player_cover_url = None

        lock = getattr(app, "player_edit_lock", None)
        if lock is not None:
            with lock:
                old_msg_id, old_chat_id, old_conn_id = _snapshot_fields()
        else:
            old_msg_id, old_chat_id, old_conn_id = _snapshot_fields()

        target_user_id = getattr(app, "allowed_user_id", ALLOWED_USER_ID)
        if old_chat_id == target_user_id:
            old_conn_id = None
        if not old_msg_id or not old_chat_id:
            return True

        delivery = get_delivery(app.ui)
        if defer_cross_chat_delete and delivery is not None:
            def _async_del():
                res = app.ui.delete_message(old_chat_id, old_msg_id, business_connection_id=old_conn_id)
                if res is not None and res is not False:
                    if lock is not None:
                        with lock:
                            _clear_fields_if_match(old_msg_id)
                    else:
                        _clear_fields_if_match(old_msg_id)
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

        if lock is not None:
            with lock:
                _clear_fields_if_match(old_msg_id)
        else:
            _clear_fields_if_match(old_msg_id)
        return True

    def send_player_card(self, chat_id, media_state, business_connection_id=None):
        app = self.app
        delivery = get_delivery(app.ui)
        if delivery is not None:
            return delivery.run(
                chat_id,
                lambda: self._send_player_card_serialized(chat_id, media_state, business_connection_id=business_connection_id),
            )
        with self._send_card_lock:
            return self._send_player_card_serialized(chat_id, media_state, business_connection_id=business_connection_id)

    def _send_player_card_serialized(self, chat_id, media_state, business_connection_id=None):
        app = self.app
        target_user_id = getattr(app, "allowed_user_id", ALLOWED_USER_ID)
        if chat_id == target_user_id:
            business_connection_id = None
        lock = getattr(app, "player_edit_lock", None)
        if lock is not None:
            with lock:
                old_chat_id = getattr(app, "active_player_chat_id", None)
        else:
            old_chat_id = getattr(app, "active_player_chat_id", None)
        self.delete_old_player_card(defer_cross_chat_delete=bool(old_chat_id and old_chat_id != chat_id))
        cover_url = media_state.get("cover_url") if media_state else None
        markup = app.ui.player_card_markup(media_state)

        res = None
        is_photo = False
        if cover_url:
            caption = app.ui.player_card_caption(media_state)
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
            text = app.ui.player_card_text(media_state)
            res = app.ui.send_message(
                chat_id,
                text,
                reply_markup=markup,
                business_connection_id=business_connection_id,
            )
            is_photo = False

        if res and isinstance(res, dict) and "message_id" in res:
            def _store_active():
                app.active_player_message_id = res["message_id"]
                app.active_player_chat_id = chat_id
                app.active_player_business_connection_id = business_connection_id
                app.active_player_is_photo = is_photo
                app.active_player_cover_url = cover_url if is_photo else None
                app.last_player_edit_time = time.time()

            lock = getattr(app, "player_edit_lock", None)
            if lock is not None:
                with lock:
                    _store_active()
            else:
                _store_active()
            app.save_state()
            LOG.info("Active player set to chat %s msg %s (is_photo=%s, conn=%s)", chat_id, res["message_id"], is_photo, business_connection_id)
            return res
        return None

    def render_and_send_player(self, chat_id, msg_id, data):
        app = self.app
        safe_data = data if isinstance(data, dict) else {}
        lock = getattr(app, "player_edit_lock", None) or nullcontext()
        with lock:
            if getattr(app, "active_player_message_id", None) != msg_id:
                return
            conn_id = getattr(app, "active_player_business_connection_id", None)
            is_photo = getattr(app, "active_player_is_photo", False)
            last_cover = getattr(app, "active_player_cover_url", None)
            failed_cover = getattr(app, "failed_cover_url", None)

        target_user_id = getattr(app, "allowed_user_id", ALLOWED_USER_ID)
        if chat_id == target_user_id:
            conn_id = None
        markup = app.ui.player_card_markup(safe_data)
        cover_url = safe_data.get("cover_url")

        if not is_photo and cover_url and cover_url != failed_cover:
            self.send_player_card(chat_id, safe_data, business_connection_id=conn_id)
            return

        try:
            if is_photo:
                caption = app.ui.player_card_caption(safe_data)
                if cover_url and cover_url != last_cover:
                    edit_res = app.ui.edit_message_media(
                        chat_id,
                        msg_id,
                        cover_url,
                        caption=caption,
                        reply_markup=markup,
                        business_connection_id=conn_id,
                    )
                    if edit_res and isinstance(edit_res, dict) and "message_id" in edit_res:
                        with lock:
                            if getattr(app, "active_player_message_id", None) == msg_id:
                                app.active_player_cover_url = cover_url
                        return
                app.ui.edit_message_caption(
                    chat_id,
                    msg_id,
                    caption,
                    reply_markup=markup,
                    business_connection_id=conn_id,
                )
            else:
                text = app.ui.player_card_text(safe_data)
                edit_res = app.ui.send_message(
                    chat_id,
                    text,
                    reply_markup=markup,
                    message_id=msg_id,
                    business_connection_id=conn_id,
                )
                if isinstance(edit_res, dict) and edit_res.get("message_id") and not edit_res.get("not_modified"):
                    new_mid = edit_res["message_id"]
                    if new_mid != msg_id:
                        with lock:
                            if getattr(app, "active_player_message_id", None) == msg_id:
                                app.active_player_message_id = new_mid
                        app.save_state()
        except Exception as e:
            LOG.warning("Failed updating player card %s: %s", msg_id, e)
