"""Domain tests for player/activity/physical/callback router guards and pending activity."""

import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from vds_bot.bot import PcControlBotApp
from vds_bot.routers.command_router import route_message
from vds_bot.routers.monitoring_router import route_monitoring_callback
from vds_bot.routers.player_router import route_player_callback


def test_player_router_aborts_optimistic_update_when_mqtt_fails():
    app = MagicMock()
    app.allowed_user_id = 123
    app.player_state.edit_lock = threading.Lock()
    app.player_state.latest_media = {"active": True, "is_playing": True, "is_liked": False, "title": "Song", "artist": "Art"}
    app.mqtt.send_media_command.return_value = None

    with patch("vds_bot.routers.player_router.time.sleep"):
        route_player_callback(app, "player_toggle_play", 123, 77, "cb1")
    assert app.player_state.latest_media["is_playing"] is True
    app.ui.send_message.assert_not_called()
    assert "не доставлена" in app.ui.answer_callback.call_args[0][1]
    assert app.ui.answer_callback.call_args.kwargs.get("alert") is True

    app.player_state.latest_media = {"active": False}
    route_player_callback(app, "player_toggle_like", 123, 77, "cb2")
    assert app.mqtt.send_media_command.call_count == 2
    assert "MQTT недоступен" in app.ui.answer_callback.call_args.kwargs["text"]



def test_player_router_optimistic_update_and_business_id():
    """Verify route_player_callback stays private via callback alert on failure and merges optimistic updates."""
    from vds_bot.bot_state import PlayerCardState
    from vds_bot.routers.player_router import route_player_callback

    app = SimpleNamespace()
    app.allowed_user_id = 99999
    app.player_state = PlayerCardState(
        message_id=None,
        chat_id=None,
        business_connection_id=None,
        edit_lock=threading.Lock(),
        latest_media={"active": True, "title": "Song", "is_playing": True},
        last_edit_time=0.0,
    )
    app.player = SimpleNamespace(render_and_send_player=MagicMock())
    app.ui = SimpleNamespace(answer_callback=MagicMock(), send_message=MagicMock())
    app.mqtt = SimpleNamespace(
        last_media_state={},
        send_media_command=MagicMock(return_value=True),
    )

    # Success case: toggle_play updates is_playing optimistically while keeping title
    res = route_player_callback(app, "player_toggle_play", chat_id=111, message_id=222, callback_id="cb_play", business_connection_id="biz_1")
    assert res is True
    assert app.player_state.latest_media["is_playing"] is False
    assert app.player_state.latest_media["title"] == "Song"
    assert app.player_state.business_connection_id == "biz_1"
    app.player.render_and_send_player.assert_called_once()

    # Failure case: publish fails -> answers privately with alert=True and does NOT leak to third-party business chat
    app.mqtt.send_media_command.return_value = False
    route_player_callback(app, "player_toggle_play", chat_id=111, message_id=222, callback_id="cb_fail", business_connection_id="biz_2")
    app.ui.send_message.assert_not_called()
    assert app.ui.answer_callback.call_args[0][0] == "cb_fail"
    assert app.ui.answer_callback.call_args.kwargs.get("alert") is True



def test_apply_stealth_state_preserves_message_id_in_menu():
    """Verify apply_stealth_state edits existing message in-place when message_id is provided."""
    from vds_bot.action_helpers import apply_stealth_state

    app = MagicMock()
    app.mqtt.desktop_status = "online"
    app.ui.templates.stealth_menu_markup.return_value = {"inline_keyboard": []}
    app.ui.send_message.return_value = {"message_id": 999}

    apply_stealth_state(app, chat_id=123, state="on", message_id=999)

    app.mqtt.publish_desktop_action.assert_called_once_with("stealth_mode", {"state": "on"})
    app.ui.send_message.assert_called_once()
    assert app.ui.send_message.call_args[1].get("message_id") == 999
    assert app.active_stealth_card == (123, 999)



def test_command_router_boundaries_activity_order_and_shutdown_time_reset():
    from vds_bot.routers.command_router import route_message
    from vds_bot.routers.console_router import route_console_callback

    app = MagicMock()
    app.allowed_user_id = 123
    app.state_lock = threading.RLock()
    app.mqtt.desktop_status = "online"
    app.console_state.active_chat_id = None
    app.shutdown.awaiting_time_chat_id = 123

    # /cmdfoo must not execute /cmd
    route_message(app, {"chat": {"id": 123, "type": "private"}, "from": {"id": 123}, "text": "/cmdfoo echo 1"})
    app.console.execute_console_command.assert_not_called()

    # console_open clears awaiting_shutdown_time_chat_id
    route_console_callback(app, "console_open", 123, 10, "cb1")
    assert app.shutdown.awaiting_time_chat_id is None

    # /activity sends placeholder before publishing query_activity
    events = []
    app.ui.send_message.side_effect = lambda *a, **kw: events.append("send_message") or {"message_id": 777}
    app.mqtt.query_activity.side_effect = lambda *a, **kw: events.append(("query_activity", app.pending_activity_store.latest.msg_id if app.pending_activity_store.latest else None)) or True
    app.shutdown.awaiting_time_chat_id = 123
    route_message(app, {"chat": {"id": 123, "type": "private"}, "from": {"id": 123}, "text": "/activity"})
    assert app.shutdown.awaiting_time_chat_id is None
    assert events == ["send_message", ("query_activity", 777)]



def test_heal_antigravity_skips_optimistic_message_when_mqtt_offline():
    from vds_bot.routers.antigravity_router import heal_antigravity

    app = MagicMock()
    app.state_lock = threading.RLock()
    app.mqtt.desktop_status = "online"
    app.mqtt.publish_desktop_action.return_value = None

    heal_antigravity(app, chat_id=123, message_id=None)
    app.ui.send_message.assert_called_once()
    assert "MQTT недоступен" in app.ui.send_message.call_args[0][1]



def test_activity_response_shows_error_card_with_retry_button():

    ui = MagicMock()
    ui.templates.back_button.return_value = [{"text": "Назад", "callback_data": "menu"}]
    app = PcControlBotApp.create_for_tests(
        ui=ui,
        mqtt=MagicMock(),
        power_flow=MagicMock(),
        physical_btn=MagicMock(),
        monitoring=MagicMock(),
        allowed_user_id=123,
    )
    app.pending_activity_store.register("act-1", 123, 55, time.time())

    app.mqtt_dispatcher.handle_activity_response_event({
        "req": {"id": "act-1", "type": "summary", "val": "2026-12-07"},
        "result": [],
        "error": "database is locked",
    })

    ui.templates.activity_card_text.assert_not_called()
    ui.send_message.assert_called_once()
    msg_text = ui.send_message.call_args[0][1]
    assert "Не удалось получить статистику" in msg_text
    assert "database is locked" in msg_text
    assert ui.send_message.call_args.kwargs["message_id"] == 55
    kb = ui.send_message.call_args.kwargs["reply_markup"]["inline_keyboard"]
    assert kb[0][0]["callback_data"] == "menu_activity"



def test_activity_routers_pass_request_id_and_moscow_day_bounds():
    from vds_bot.pending_activity import PendingActivityStore

    app = MagicMock()
    app.allowed_user_id = 123
    app.state_lock = threading.RLock()
    app.mqtt.desktop_status = "online"
    app.pending_activity_store = PendingActivityStore()

    observed = []

    order = []

    def capture_send(*args, **kwargs):
        order.append(("send_message", args[1]))
        return {"message_id": 88}

    def capture_query(*args, **kwargs):
        order.append(("query_activity", kwargs["request_id"]))
        latest = app.pending_activity_store.latest
        observed.append((args, kwargs, latest.req_id if latest else None))
        return True

    app.ui.send_message.side_effect = capture_send
    app.mqtt.query_activity.side_effect = capture_query

    route_message(app, {"chat": {"id": 123, "type": "private"}, "from": {"id": 123}, "text": "/activity"})
    route_monitoring_callback(app, "menu_activity", chat_id=123, message_id=99, callback_id="cb-act")

    # Menu callback must also send the waiting placeholder BEFORE publishing query_activity
    assert order[2][0] == "send_message"
    assert "Запрашиваю статистику" in order[2][1]
    assert order[3][0] == "query_activity"

    assert len(observed) == 2
    for _args, kwargs, pre_req_id in observed:
        assert pre_req_id is not None
        assert kwargs["request_id"] == pre_req_id
        assert kwargs["day_end_ts"] - kwargs["day_start_ts"] == 86400.0

    # Failure clears the failed pending activity entry cleanly
    app.mqtt.query_activity.side_effect = None
    app.mqtt.query_activity.return_value = False
    route_monitoring_callback(app, "menu_activity", chat_id=123, message_id=99, callback_id="cb-act-fail")
    assert app.pending_activity_store.latest is None



def test_html_escaping_in_workspace_step_line_and_stealth_exit():
    from vds_bot.workspace_ui import format_workspace_step_line

    line = format_workspace_step_line(
        {"id": "app", "label": "App <A&B>", "emoji_id": None, "fallback_emoji": "📱"},
        "❌ Error <tag> & detail",
    )
    assert "<A&B>" not in line
    assert "<tag>" not in line
    assert "&amp;" in line

    ui = MagicMock()
    app = PcControlBotApp.create_for_tests(
        ui=ui,
        mqtt=MagicMock(),
        monitoring=MagicMock(),
        allowed_user_id=123,
        active_stealth_card=(123, 456),
    )
    app.monitoring.latest_telemetry = {"stealth_mode": True}
    app.mqtt_dispatcher.on_stealth_exit({"reason": "foo & <bar>"})
    sent_text = ui.send_message.call_args_list[0][0][1]
    assert "<bar>" not in sent_text
    assert "foo &amp; &lt;bar&gt;" in sent_text


def test_bot_callback_rejects_missing_from_id_and_cancels_record_on_navigation():
    from vds_bot.bot import resolve_menu_view
    from vds_bot.physical_button import PhysicalButtonManager

    assert resolve_menu_view("menu_activity") == "activity_menu"

    ui = MagicMock()
    mqtt = MagicMock()
    pbtn = PhysicalButtonManager(ui, mqtt)
    pbtn.mode = "record_password"
    pbtn.password_draft = ["C", "H"]
    app = PcControlBotApp.create_for_tests(
        ui=ui,
        mqtt=mqtt,
        physical_btn=pbtn,
        monitoring=MagicMock(),
        allowed_user_id=123,
    )

    app.handle_callback({"id": "cb-nofrom", "message": {"chat": {"id": 123}, "message_id": 1}, "from": {}, "data": "menu"})
    ui.answer_callback.assert_called_with("cb-nofrom", "Отказано", alert=True)
    assert pbtn.mode == "record_password"

    app.handle_callback({"id": "cb-nav", "message": {"chat": {"id": 123}, "message_id": 1}, "from": {"id": 123}, "data": "power_menu"})
    assert pbtn.mode is None
    assert pbtn.password_draft == []
    mqtt.publish_esp_action.assert_called_with("CANCEL_PHYSICAL_RECORDING")


def test_physical_router_record_save_and_save_validate_esp_and_symbols():
    from vds_bot.physical_button import PhysicalButtonManager
    from vds_bot.routers.physical_router import route_physical_callback

    ui = MagicMock()
    mqtt = MagicMock(esp_status="offline")
    pbtn = PhysicalButtonManager(ui, mqtt)
    pbtn.password_draft = ["C", "H", "C", "H"]
    token_ok = pbtn.store_recorded_draft("CHCH")
    token_bad = pbtn.store_recorded_draft("CHX!")
    app = PcControlBotApp.create_for_tests(ui=ui, mqtt=mqtt, physical_btn=pbtn, allowed_user_id=123)

    assert route_physical_callback(app, f"physical_record_save:{token_ok}", 123, 10, "cb1") is True
    assert ui.answer_callback.call_args.kwargs["alert"] is True
    assert route_physical_callback(app, "physical_save", 123, 10, "cb2") is True
    assert ui.answer_callback.call_args.kwargs["alert"] is True

    mqtt.esp_status = "online"
    assert route_physical_callback(app, f"physical_record_save:{token_bad}", 123, 10, "cb3") is True
    assert ui.answer_callback.call_args.kwargs["alert"] is True
    mqtt.publish_esp_action.assert_not_called()

    assert route_physical_callback(app, f"physical_record_save:{token_ok}", 123, 10, "cb4") is True
    mqtt.publish_esp_action.assert_called_once()
    assert mqtt.publish_esp_action.call_args.args[0] == "SET_PHYSICAL_PASSWORD"
    assert mqtt.publish_esp_action.call_args.kwargs["value"] == "CHCH"


def test_player_router_preserves_photo_flag_and_alerts_volume_failure():
    ui = MagicMock()
    mqtt = MagicMock()
    mqtt.publish_desktop_action.return_value = None
    from vds_bot.bot_state import PlayerCardState

    app = PcControlBotApp.create_for_tests(
        ui=ui,
        mqtt=mqtt,
        allowed_user_id=123,
        player_state=PlayerCardState(message_id=10, is_photo=True, cover_url="https://img/cover.jpg"),
    )
    app.player = MagicMock()

    assert route_player_callback(app, "player_toggle_play", 123, 10, "cb-play") is True
    assert app.player_state.is_photo is True
    assert app.player_state.cover_url == "https://img/cover.jpg"

    assert route_player_callback(app, "volume:50", 123, 10, "cb-vol") is True
    ui.answer_callback.assert_called_with("cb-vol", "Не удалось изменить громкость: MQTT недоступен.", alert=True)
    ui.send_message.assert_not_called()


def test_antigravity_router_resolves_non_dict_safely_and_sends_slash_waiting_card():
    from vds_bot.routers.antigravity_router import (
        _resolve_account_id,
        route_antigravity_command,
    )

    ui = MagicMock()
    ui.send_message.return_value = {"message_id": 88}
    ui.templates.back_button.return_value = [{"text": "Назад", "callback_data": "menu"}]
    mqtt = MagicMock(desktop_status="online")
    mqtt.publish_desktop_action.side_effect = lambda _a, _args=None, command_id=None: command_id or "desk-ag-1"
    app = PcControlBotApp.create_for_tests(
        ui=ui,
        mqtt=mqtt,
        allowed_user_id=123,
        latest_antigravity_data={"accounts": [None, "bad", {"id": "real-id"}]},
    )

    assert _resolve_account_id(app, "#0000000000000000") == "#0000000000000000"
    assert route_antigravity_command(app, 123, "/ag auto") is True
    assert ui.send_message.called
    sent_cmd_id = mqtt.publish_desktop_action.call_args.kwargs["command_id"]
    assert app.pending.antigravity_cmd_ids[sent_cmd_id] == (123, 88, "switch")


def test_heal_antigravity_uses_120s_timeout_and_survives_60s_scheduler_sweep(monkeypatch):
    from vds_bot.power_scheduler import PowerScheduler
    from vds_bot.routers.antigravity_router import heal_antigravity

    clock = [1000.0]
    monkeypatch.setattr("vds_bot.routers.antigravity_router.time.time", lambda: clock[0])
    monkeypatch.setattr("vds_bot.power_scheduler.time.time", lambda: clock[0])
    ui = MagicMock()
    ui.templates.back_button.side_effect = lambda target: [{"text": "Назад", "callback_data": target}]
    mqtt = MagicMock(desktop_status="online", system_status="online", esp_status="online")
    mqtt.publish_desktop_action.side_effect = lambda _a, _args=None, timeout=30, command_id=None: command_id or "desk-heal-1"
    app = PcControlBotApp.create_for_tests(ui=ui, mqtt=mqtt, allowed_user_id=123)

    heal_antigravity(app, 123, message_id=42)
    assert mqtt.publish_desktop_action.call_args.kwargs["timeout"] == 120
    cmd_id = mqtt.publish_desktop_action.call_args.kwargs["command_id"]

    # After 70s, heal command must NOT be dropped by the default 60s cleanup
    clock[0] = 1070.0
    PowerScheduler(app).scheduler_tick()
    assert cmd_id in app.pending.antigravity_cmd_ids
    assert cmd_id in app.pending.timestamps



def test_concurrent_activity_queries_correlate_independently():
    """Verify second activity query does not strand the first pending card."""
    from vds_bot.routers.command_router import route_message

    ui = MagicMock()
    msg_ids = iter([{"message_id": 501}, {"message_id": 502}])
    ui.send_message.side_effect = lambda *args, **kwargs: next(msg_ids) if kwargs.get("message_id") is None else {"message_id": kwargs["message_id"]}
    mqtt = MagicMock(desktop_status="online")
    sent_req_ids = []
    mqtt.query_activity.side_effect = lambda _t, _v, request_id=None, **_kw: sent_req_ids.append(request_id) or True

    app = PcControlBotApp.create_for_tests(ui=ui, mqtt=mqtt, allowed_user_id=123)
    route_message(app, {"chat": {"id": 123, "type": "private"}, "from": {"id": 123}, "text": "/activity"})
    route_message(app, {"chat": {"id": 123, "type": "private"}, "from": {"id": 123}, "text": "/activity"})
    assert len(sent_req_ids) == 2
    req1, req2 = sent_req_ids
    assert req1 in app.pending_activity_store and req2 in app.pending_activity_store

    app.mqtt_dispatcher.handle_activity_response_event({"req": {"id": req1, "val": "2026-12-14"}, "total_seconds": 120})
    edited_mids = [call.kwargs.get("message_id") for call in ui.send_message.call_args_list if call.kwargs.get("message_id")]
    assert 501 in edited_mids
    assert req1 not in app.pending_activity_store and req2 in app.pending_activity_store


def test_pending_activity_store_lifecycle():
    from vds_bot.pending_activity import PendingActivityStore

    store = PendingActivityStore()
    e1 = store.register("req-1", chat_id=10, msg_id=101, now=100.0)
    e2 = store.register("req-2", chat_id=10, msg_id=102, now=105.0)
    assert len(store) == 2
    assert "req-1" in store and "req-2" in store
    assert store.latest == e2

    # Stale/unknown non-empty req_id must not consume any active entry
    assert store.consume("req-stale") is None
    assert len(store) == 2

    # Consuming req-1 leaves req-2 and latest intact
    assert store.consume("req-1") == e1
    assert "req-1" not in store
    assert store.latest == e2

    # Cancelling latest clears latest without removing remaining entries
    store.register("req-3", chat_id=10, msg_id=103, now=110.0)
    assert store.cancel("req-3") is not None
    assert store.latest is None
    assert "req-2" in store

    # Re-registering sets latest; empty/None response falls back to consuming latest
    e4 = store.register("req-4", chat_id=10, msg_id=104, now=118.0)
    assert store.consume("") == e4
    assert store.latest is None

    # Expire removes only entries at or past TTL and returns (chat_id, msg_id)
    expired = store.expire(now=120.0, ttl=15.0)
    assert expired == [(10, 102)]
    assert len(store) == 0

    # Clear removes everything and resets latest
    store.register("req-5", chat_id=20, msg_id=None, now=200.0)
    store.clear()
    assert len(store) == 0
    assert store.latest is None
