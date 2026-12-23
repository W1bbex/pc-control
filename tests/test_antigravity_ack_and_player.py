"""Behavioral tests for vds_bot antigravity_ack, player_manager, and player_router."""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

from vds_bot import antigravity_ack
from vds_bot.bot_state import PendingCommands, PlayerCardState
from vds_bot.card_ownership import capture_card_lease, navigate_card
from vds_bot.player_manager import PlayerManager
from vds_bot.routers.player_router import route_player_callback


def _make_app() -> SimpleNamespace:
    ui = MagicMock()
    ui.send_message.return_value = {"message_id": 100}
    ui.send_photo.return_value = {"message_id": 101}
    ui.edit_message_media.return_value = {"message_id": 101}
    ui.delete_message.return_value = True
    ui.templates.back_button.return_value = [{"text": "Back", "callback_data": "back"}]
    ui.templates.sound_menu_text.return_value = "Sound"
    ui.templates.sound_menu_markup.return_value = {"inline_keyboard": []}
    mqtt = MagicMock()
    mqtt.send_media_command.return_value = True
    mqtt.publish_desktop_action.return_value = True
    monitoring = MagicMock()
    monitoring.dashboard_text.return_value = "Dashboard"
    monitoring.latest_telemetry = {"volume": 42}
    return SimpleNamespace(
        ui=ui,
        mqtt=mqtt,
        monitoring=monitoring,
        allowed_user_id=123,
        state_lock=threading.Lock(),
        pending=PendingCommands(),
        player_state=PlayerCardState(edit_lock=threading.Lock()),
        current_menu_view="antigravity_menu",
        active_main_menu_message_id=50,
        active_main_menu_chat_id=123,
        menu_generation=1,
        antigravity_id_hashes={},
        latest_antigravity_data=None,
        pending_card_leases={},
        failed_cover_url=None,
        save_state=MagicMock(),
        _main_menu_markup=MagicMock(return_value={"inline_keyboard": []}),
        refresh_antigravity_menu=MagicMock(),
    )


def _sample_overview() -> dict:
    return {
        "accounts": [{"id": "acc-1", "email": "a@example.com", "name": "A", "status": "active", "buckets": []}],
        "settings": {"email_display": "full"},
    }


def test_store_antigravity_id_hashes_caps_at_200() -> None:
    app = _make_app()
    antigravity_ack.store_antigravity_id_hashes(app, {"accounts": [{"id": f"id-{i}"} for i in range(210)]})
    assert len(app.antigravity_id_hashes) == 200
    app.save_state.assert_called_once()


def test_antigravity_ack_handlers_cover_all_actions() -> None:
    app = _make_app()
    overview = _sample_overview()

    # timeout with tuple/list/scalar
    antigravity_ack.notify_antigravity_timeout(app, None, 123)
    antigravity_ack.notify_antigravity_timeout(app, (123, 55), 123)
    antigravity_ack.notify_antigravity_timeout(app, True, 123)
    assert app.ui.send_message.call_count == 2

    # list success + failure
    app.pending.antigravity_cmd_ids["c-list-ok"] = (123, 50, "list")
    antigravity_ack.handle_antigravity_ack(app, "c-list-ok", "executed", overview)
    app.pending.antigravity_cmd_ids["c-list-err"] = (123, 50, "list")
    antigravity_ack.handle_antigravity_ack(app, "c-list-err", "failed", {"error": "down"})

    # switch with overview, without overview (triggers refresh), and error
    app.pending.antigravity_cmd_ids["c-sw-ov"] = (123, 50, "switch")
    antigravity_ack.handle_antigravity_ack(
        app, "c-sw-ov", "executed", {"email": "a@example.com", "target_label": "IDE", "hot_swapped": True, "overview": overview}
    )
    app.pending.antigravity_cmd_ids["c-sw-no-ov"] = (123, None, "switch")
    antigravity_ack.handle_antigravity_ack(
        app, "c-sw-no-ov", "executed", {"email": "a@example.com", "target_label": "IDE", "restarted_ide": True}
    )
    app.refresh_antigravity_menu.assert_called_once()
    app.pending.antigravity_cmd_ids["c-sw-err"] = (123, 50, "switch")
    antigravity_ack.handle_antigravity_ack(app, "c-sw-err", "failed", None)

    # warmup pinged+errors, only errors, skipped, non-dict error
    app.pending.antigravity_cmd_ids["c-w1"] = (123, 50, "warmup")
    antigravity_ack.handle_antigravity_ack(
        app, "c-w1", "executed", {"pinged": [{"email": "a@example.com"}], "errors": {"b": "429"}, "overview": overview}
    )
    app.pending.antigravity_cmd_ids["c-w2"] = (123, 50, "warmup")
    antigravity_ack.handle_antigravity_ack(app, "c-w2", "executed", {"errors": {"b": "boom"}})
    app.pending.antigravity_cmd_ids["c-w3"] = (123, 50, "warmup")
    antigravity_ack.handle_antigravity_ack(app, "c-w3", "executed", {})
    app.pending.antigravity_cmd_ids["c-w4"] = (123, 50, "warmup")
    antigravity_ack.handle_antigravity_ack(app, "c-w4", "failed", "raw")

    # settings success + error
    app.pending.antigravity_cmd_ids["c-s1"] = (123, 50, "settings")
    antigravity_ack.handle_antigravity_ack(app, "c-s1", "executed", {"key": "auto_refresh", "overview": overview})
    app.pending.antigravity_cmd_ids["c-s2"] = (123, 50, "settings")
    antigravity_ack.handle_antigravity_ack(app, "c-s2", "failed", {"error": "bad"})

    # restart with/without overview and failed
    app.pending.antigravity_cmd_ids["c-r1"] = (123, 50, "restart")
    antigravity_ack.handle_antigravity_ack(app, "c-r1", "executed", {"overview": overview})
    app.pending.antigravity_cmd_ids["c-r2"] = (123, 50, "restart")
    antigravity_ack.handle_antigravity_ack(app, "c-r2", "executed", {})
    app.pending.antigravity_cmd_ids["c-r3"] = (123, 50, "restart")
    antigravity_ack.handle_antigravity_ack(app, "c-r3", "failed", {})

    # export success + failed
    app.pending.antigravity_cmd_ids["c-e1"] = (123, 50, "export")
    antigravity_ack.handle_antigravity_ack(app, "c-e1", "executed", {"accounts_count": 2, "export_path": "out.json"})
    app.pending.antigravity_cmd_ids["c-e2"] = (123, 50, "export")
    antigravity_ack.handle_antigravity_ack(app, "c-e2", "failed", {"error": "disk full"})

    # heal success + failed
    app.pending.antigravity_cmd_ids["c-h1"] = (123, 50, "heal")
    antigravity_ack.handle_antigravity_ack(app, "c-h1", "executed", {"server": "NL-1", "latency": 45})
    app.pending.antigravity_cmd_ids["c-h2"] = (123, 50, "fix")
    antigravity_ack.handle_antigravity_ack(app, "c-h2", "failed", {"error": "no vpn"})

    # unknown cmd_id is ignored
    antigravity_ack.handle_antigravity_ack(app, "missing", "executed", {})

    # stale lease caches overview without sending card
    stale_lease = capture_card_lease(app, chat_id=123, message_id=50, view="antigravity_settings")
    app.pending_card_leases["c-stale"] = stale_lease
    app.pending.antigravity_cmd_ids["c-stale"] = (123, 50, "list")
    navigate_card(app, "main", chat_id=123, message_id=50)
    sent_before = app.ui.send_message.call_count
    antigravity_ack.handle_antigravity_ack(app, "c-stale", "executed", overview)
    assert app.ui.send_message.call_count == sent_before
    assert app.latest_antigravity_data == overview


def test_player_manager_debounce_flush_dashboard_and_delete() -> None:
    app = _make_app()
    mgr = PlayerManager(app)
    app.player_state.message_id = 101
    app.player_state.chat_id = 123
    app.player_state.is_photo = True
    app.player_state.cover_url = "https://img/a.jpg"
    app.player_state.last_edit_time = 0.0

    # Immediate render on first track
    mgr.handle_media_status_event({"active": True, "title": "Song 1", "artist": "Art", "cover_url": "https://img/b.jpg"})
    app.ui.edit_message_media.assert_called_once()
    assert app.player_state.cover_url == "https://img/b.jpg"

    # Rapid update schedules debounce timer; flush sends latest state
    app.player_state.last_edit_time = time.time()
    mgr.handle_media_status_event({"active": True, "title": "Song 2", "artist": "Art", "cover_url": "https://img/b.jpg"})
    assert getattr(app, "_player_timer_running", False) is True
    mgr.flush_pending_player_update()
    app.ui.edit_message_caption.assert_called()

    # Dashboard update on main view
    navigate_card(app, "main", chat_id=123, message_id=50)
    mgr.update_dashboard_on_media({"active": True, "title": "Song 2"})
    assert app.monitoring.dashboard_text.called

    # Delete success clears state; delete exception returns False
    assert mgr.delete_old_player_card() is True
    assert app.player_state.message_id is None
    assert mgr.delete_old_player_card() is True  # already empty

    app.player_state.message_id = 202
    app.player_state.chat_id = 123
    app.ui.delete_message.side_effect = RuntimeError("tg error")
    assert mgr.delete_old_player_card() is False


def test_player_router_seek_like_sound_volume_and_errors() -> None:
    app = _make_app()
    app.player_state.latest_media = {"active": True, "position": 10.0, "duration": 15.0, "is_liked": False}
    app.player = MagicMock()

    assert route_player_callback(app, "player_seek_fwd_10", 123, 50, "cb1") is True
    assert app.player_state.latest_media["position"] == 15.0
    assert route_player_callback(app, "player_seek_back_10", 123, 50, "cb2") is True
    assert app.player_state.latest_media["position"] == 5.0
    assert route_player_callback(app, "player_toggle_like", 123, 50, "cb3") is True
    assert app.player_state.latest_media["is_liked"] is True

    app.mqtt.send_media_command.return_value = False
    assert route_player_callback(app, "player_toggle_like", 123, 50, "cb4") is True
    assert app.ui.answer_callback.call_args.kwargs["alert"] is True
    assert route_player_callback(app, "player_unknown", 123, 50, "cb5") is True
    assert app.ui.answer_callback.call_args.kwargs["alert"] is True

    assert route_player_callback(app, "sound_menu", 123, 50, "cb6") is True
    assert route_player_callback(app, "volume:toggle", 123, 50, "cb7") is True
    assert route_player_callback(app, "volume:50", 123, 50, "cb8") is True
    assert route_player_callback(app, "volume:999", 123, 50, "cb9") is True
    app.mqtt.publish_desktop_action.return_value = False
    assert route_player_callback(app, "volume:75", 123, 50, "cb10") is True
    assert route_player_callback(app, "other", 123, 50, "cb11") is False


def test_antigravity_ack_errors_and_timeouts_preserve_back_markup() -> None:
    from vds_bot.antigravity_ack import handle_antigravity_ack, notify_antigravity_timeout

    app = _make_app()
    app.ui.templates.back_button.return_value = [{"text": "Назад", "callback_data": "antigravity_menu"}]

    for idx, kind in enumerate(("list", "switch", "warmup", "settings", "restart", "export")):
        app.ui.send_message.reset_mock()
        cmd_id = f"ag-err-{idx}"
        app.pending.antigravity_cmd_ids[cmd_id] = (123, 50 + idx, kind)
        handle_antigravity_ack(app, cmd_id, "failed", {"error": "boom"})
        markup = app.ui.send_message.call_args.kwargs.get("reply_markup")
        assert isinstance(markup, dict) and "inline_keyboard" in markup

    app.ui.send_message.reset_mock()
    notify_antigravity_timeout(app, (123, 77, "list"), 123)
    markup = app.ui.send_message.call_args.kwargs.get("reply_markup")
    assert isinstance(markup, dict) and "inline_keyboard" in markup
