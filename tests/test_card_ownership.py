"""Tests for card ownership leases, stale ACK/activity rejection, and delivery queue guards."""

import threading
import time
from unittest.mock import MagicMock

from vds_bot.bot import PcControlBotApp
from vds_bot.monitoring import MonitoringManager


def test_card_ownership_unit_and_stale_lease_rejection():
    from vds_bot.card_ownership import (
        CardOwnership,
        capture_card_lease,
        is_card_owner,
        navigate_card,
        replace_card_message_id,
    )

    ownership = CardOwnership(chat_id=10, message_id=50, view="main", revision=1)
    lease_main = ownership.capture()
    assert ownership.is_owner(lease_main) is True

    # Replacing message_id requires matching expected_message_id
    assert ownership.replace_message_id(999, 51) is False
    assert ownership.replace_message_id(50, 51) is True
    assert ownership.is_owner(lease_main) is False

    rev = ownership.navigate("monitoring_menu", chat_id=10, message_id=51)
    assert rev == 2
    assert ownership.is_owner(lease_main) is False

    app = PcControlBotApp.create_for_tests(
        ui=MagicMock(),
        mqtt=MagicMock(),
        monitoring=MagicMock(),
        power_flow=MagicMock(),
        physical_btn=MagicMock(),
        allowed_user_id=123,
        active_main_menu_message_id=50,
        current_menu_view="main",
    )
    app_lease = capture_card_lease(app, view="main")
    assert is_card_owner(app, app_lease) is True
    assert replace_card_message_id(app, app_lease, 52) is True
    assert app.active_main_menu_message_id == 52

    navigate_card(app, "settings_menu", chat_id=123, message_id=52)
    assert app.current_menu_view == "settings_menu"
    assert app._menu_nav_gen == 1
    assert is_card_owner(app, app_lease) is False


def test_stale_antigravity_ack_and_timeout_do_not_clobber_navigated_menu():
    from vds_bot.routers.antigravity_router import route_antigravity_callback

    ui = MagicMock()
    mqtt = MagicMock(desktop_status="online")
    mqtt.publish_desktop_action.side_effect = lambda _a, _args, **_kw: _kw.get("command_id")
    app = PcControlBotApp.create_for_tests(
        ui=ui,
        mqtt=mqtt,
        monitoring=MagicMock(telemetry_age=MagicMock(return_value=100.0)),
        power_flow=MagicMock(),
        physical_btn=MagicMock(),
        allowed_user_id=123,
        current_menu_view="main",
        active_main_menu_message_id=50,
    )
    app._main_menu_markup = MagicMock(return_value={"inline_keyboard": []})
    app.save_state = MagicMock()

    assert route_antigravity_callback(app, "ag_refresh_live", 123, 50, "cb-ag") is True
    cmd_id = next(iter(app.pending.antigravity_cmd_ids))

    # User navigates back to main menu before Antigravity ACK arrives
    app.handle_callback({
        "id": "cb-menu",
        "data": "menu",
        "from": {"id": 123},
        "message": {"chat": {"id": 123}, "message_id": 50},
    })
    assert app.current_menu_view == "main"
    ui.send_message.reset_mock()

    fresh_overview = {"schema_version": 2, "accounts": [{"id": "a1", "email": "a@example.com"}], "settings": {}}
    app.mqtt_dispatcher.on_mqtt_event("ack", {"id": cmd_id, "result": "executed", "data": fresh_overview})
    assert app.latest_antigravity_data == fresh_overview
    assert app.current_menu_view == "main"
    ui.send_message.assert_not_called()

    # Stale timeout (both command_timeout and scheduler_tick) must not overwrite navigated view
    assert route_antigravity_callback(app, "ag_refresh_live", 123, 50, "cb-ag2") is True
    cmd_to = next(iter(app.pending.antigravity_cmd_ids))
    app.handle_callback({
        "id": "cb-menu2",
        "data": "menu",
        "from": {"id": 123},
        "message": {"chat": {"id": 123}, "message_id": 50},
    })
    ui.send_message.reset_mock()
    app.mqtt_dispatcher.on_mqtt_event("command_timeout", {"id": cmd_to})
    ui.send_message.assert_not_called()

    assert route_antigravity_callback(app, "ag_refresh_live", 123, 50, "cb-ag3") is True
    cmd_sched = next(iter(app.pending.antigravity_cmd_ids))
    app.pending.timestamps[cmd_sched] = time.time() - 100.0
    app.pending.deadlines[cmd_sched] = time.time() - 10.0
    app.handle_callback({
        "id": "cb-menu3",
        "data": "menu",
        "from": {"id": 123},
        "message": {"chat": {"id": 123}, "message_id": 50},
    })
    ui.send_message.reset_mock()
    app.scheduler.scheduler_tick()
    ui.send_message.assert_not_called()


def test_stale_inline_activity_and_queued_media_update_skip_navigated_card():
    from concurrent.futures import ThreadPoolExecutor

    from vds_bot.card_ownership import navigate_card
    from vds_bot.routers.monitoring_router import route_monitoring_callback

    ui = MagicMock()
    mqtt = MagicMock(desktop_status="online", system_status="online")
    mqtt.query_activity.return_value = True
    monitoring = MagicMock()
    monitoring.dashboard_text.return_value = "Dashboard"
    app = PcControlBotApp.create_for_tests(
        ui=ui,
        mqtt=mqtt,
        monitoring=monitoring,
        power_flow=MagicMock(),
        physical_btn=MagicMock(),
        allowed_user_id=123,
        active_main_menu_message_id=50,
        current_menu_view="main",
    )
    app._main_menu_markup = MagicMock(return_value={"inline_keyboard": []})
    app.save_state = MagicMock()

    # Request inline activity, then navigate to settings_menu (not "menu", so pending store wasn't cleared)
    assert route_monitoring_callback(app, "menu_activity", 123, 50, "cb-act") is True
    assert app.pending_activity_store.latest is not None
    req_id = app.pending_activity_store.latest.req_id
    assert route_monitoring_callback(app, "settings_menu", 123, 50, "cb-set") is True
    ui.send_message.reset_mock()

    app.mqtt_dispatcher.handle_activity_response_event({"req": {"id": req_id, "val": "2026-12-17"}, "result": []})
    ui.send_message.assert_not_called()

    # Media update queued on main card must abort if user navigates away before executor runs
    executor = ThreadPoolExecutor(max_workers=1)
    app._executor = executor
    app.async_dispatch = True
    navigate_card(app, "main", chat_id=123, message_id=50, set_main_menu_id=True)
    gate = threading.Event()
    started = threading.Event()

    def _blocker():
        started.set()
        gate.wait(timeout=2.0)

    executor.submit(_blocker)
    assert started.wait(timeout=2.0)
    app.player.update_dashboard_on_media({"title": "Track"})
    navigate_card(app, "settings_menu", chat_id=123, message_id=50)
    gate.set()
    executor.shutdown(wait=True)
    ui.send_message.assert_not_called()


def test_stale_inline_activity_timeout_skips_navigated_card():
    from vds_bot.routers.monitoring_router import route_monitoring_callback

    ui = MagicMock()
    mqtt = MagicMock(desktop_status="online", system_status="online")
    mqtt.query_activity.return_value = True
    monitoring = MagicMock(telemetry_age=MagicMock(return_value=100.0))
    app = PcControlBotApp.create_for_tests(
        ui=ui,
        mqtt=mqtt,
        monitoring=monitoring,
        power_flow=MagicMock(),
        physical_btn=MagicMock(),
        allowed_user_id=123,
        active_main_menu_message_id=50,
        current_menu_view="main",
    )
    app.save_state = MagicMock()

    assert route_monitoring_callback(app, "menu_activity", 123, 50, "cb-act-to") is True
    assert app.pending_activity_store.latest is not None
    assert route_monitoring_callback(app, "settings_menu", 123, 50, "cb-set-to") is True
    ui.send_message.reset_mock()

    app.scheduler.scheduler_tick(now=time.time() + 20.0)
    assert len(app.pending_activity_store) == 0
    ui.send_message.assert_not_called()


def test_delivery_queue_guard_drops_stale_mqtt_card_edits_at_send_time():
    from vds_bot.card_ownership import navigate_card
    from vds_bot.routers.antigravity_router import route_antigravity_callback
    from vds_bot.routers.monitoring_router import route_monitoring_callback
    from vds_bot.telegram_client import TelegramBotApi

    ui = TelegramBotApi("test-token")
    ui.call_raw = MagicMock(return_value={"ok": True, "result": {"message_id": 50}})
    mqtt = MagicMock(desktop_status="online", system_status="online")
    mqtt.publish_desktop_action.side_effect = lambda *_a, **kw: kw.get("command_id")
    monitoring = MonitoringManager(ui, mqtt)

    app = PcControlBotApp.create_for_tests(
        ui=ui,
        mqtt=mqtt,
        monitoring=monitoring,
        power_flow=MagicMock(),
        physical_btn=MagicMock(),
        allowed_user_id=123,
        active_main_menu_message_id=50,
        current_menu_view="monitoring_menu",
    )
    app._main_menu_markup = MagicMock(return_value={"inline_keyboard": []})
    app.save_state = MagicMock()

    try:
        # 1. Stale telemetry ACK already queued in TelegramDelivery is dropped at send time
        assert route_monitoring_callback(app, "telemetry_now", 123, 50, "cb-telem") is True
        telem_cmd_id = next(iter(app.pending.telemetry_cmd_ids))
        ui.call_raw.reset_mock()

        blocked = threading.Event()
        release = threading.Event()

        def _nav_while_queued():
            blocked.set()
            assert release.wait(timeout=2.0)
            navigate_card(app, "main", chat_id=123, message_id=50)

        ui.delivery.submit(123, _nav_while_queued)
        assert blocked.wait(timeout=2.0)

        app.mqtt_dispatcher.on_mqtt_event_with_delivery(
            "ack",
            {"id": telem_cmd_id, "result": "executed", "data": {"cpu": {"load_percent": 41.0}}},
        )
        release.set()
        done1 = threading.Event()
        ui.delivery.submit(123, done1.set)
        assert done1.wait(timeout=2.0)
        ui.call_raw.assert_not_called()

        # 2. Stale Antigravity ACK queued in TelegramDelivery is dropped at send time
        assert route_antigravity_callback(app, "ag_refresh_live", 123, 50, "cb-ag") is True
        ag_cmd_id = next(iter(app.pending.antigravity_cmd_ids))
        ui.call_raw.reset_mock()

        blocked2 = threading.Event()
        release2 = threading.Event()

        def _nav_ag_while_queued():
            blocked2.set()
            assert release2.wait(timeout=2.0)
            navigate_card(app, "main", chat_id=123, message_id=50)

        ui.delivery.submit(123, _nav_ag_while_queued)
        assert blocked2.wait(timeout=2.0)

        overview = {"schema_version": 2, "accounts": [{"id": "a1", "email": "a@example.com"}], "settings": {}}
        app.mqtt_dispatcher.on_mqtt_event_with_delivery(
            "ack",
            {"id": ag_cmd_id, "result": "executed", "data": overview},
        )
        release2.set()
        done2 = threading.Event()
        ui.delivery.submit(123, done2.set)
        assert done2.wait(timeout=2.0)
        ui.call_raw.assert_not_called()

        # 3. Queued update_dashboard_on_media on main card is dropped if view changes before delivery runs
        blocked3 = threading.Event()
        release3 = threading.Event()

        def _nav_media_while_queued():
            blocked3.set()
            assert release3.wait(timeout=2.0)
            navigate_card(app, "settings_menu", chat_id=123, message_id=50)

        ui.delivery.submit(123, _nav_media_while_queued)
        assert blocked3.wait(timeout=2.0)

        media_done = threading.Event()

        def _run_media_update():
            try:
                app.player.update_dashboard_on_media({"title": "Track"})
            finally:
                media_done.set()

        t = threading.Thread(target=_run_media_update)
        t.start()
        time.sleep(0.05)
        release3.set()
        assert media_done.wait(timeout=2.0)
        t.join(timeout=2.0)
        ui.call_raw.assert_not_called()
    finally:
        ui.close_sessions()


def test_new_antigravity_slash_card_captures_lease_on_target_msg_id():
    from vds_bot.card_ownership import navigate_card
    from vds_bot.routers.antigravity_router import open_antigravity_menu

    ui = MagicMock()
    ui.send_message.return_value = {"message_id": 777}
    mqtt = MagicMock(desktop_status="online")
    mqtt.publish_desktop_action.side_effect = lambda *_a, **kw: kw.get("command_id")
    app = PcControlBotApp.create_for_tests(
        ui=ui,
        mqtt=mqtt,
        power_flow=MagicMock(),
        physical_btn=MagicMock(),
        allowed_user_id=123,
    )
    open_antigravity_menu(app, 123, message_id=None)
    cmd_id = next(iter(app.pending.antigravity_cmd_ids))
    assert cmd_id in app.pending_card_leases
    assert app.pending_card_leases[cmd_id].message_id == 777

    # User navigates back to menu on the same card before ACK arrives
    navigate_card(app, "main", chat_id=123, message_id=777)
    ui.send_message.reset_mock()
    app.mqtt_dispatcher.on_mqtt_event(
        "ack",
        {"id": cmd_id, "result": "executed", "data": {"accounts": [], "settings": {}}},
    )
    ui.send_message.assert_not_called()
