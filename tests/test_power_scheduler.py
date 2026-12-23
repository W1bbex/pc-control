"""Domain tests for PowerScheduler watchdog loops, scheduled shutdowns, and Auto-LED synchronization."""

import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from vds_bot.bot import PcControlBotApp
from vds_bot.health_engine import HealthEngine, PCState
from vds_bot.mqtt_gateway import TOPIC_ESP_COMMAND, TOPIC_SYSTEM_COMMAND, MqttGateway
from vds_bot.power_flow import PowerFlowManager, PowerFlowStage
from vds_bot.power_scheduler import PowerScheduler
from vds_bot.routers.command_router import route_message
from vds_bot.routers.monitoring_router import route_monitoring_callback


def test_shutdown_releases_pending_id_when_signing_fails(monkeypatch, caplog):
    monkeypatch.setenv("MQTT_REQUIRE_HMAC", "1")
    monkeypatch.setenv("MQTT_HMAC_SECRET", "")
    mqtt = MqttGateway("test", "unused")
    mqtt.mqtt_online = True
    mqtt.health.update("windows_system", "online", ts=time.time())
    mqtt.publish = MagicMock(return_value=True)
    app = PcControlBotApp.create_for_tests(
        ui=MagicMock(), mqtt=mqtt, power_flow=MagicMock(), physical_btn=MagicMock(),
        monitoring=MagicMock(telemetry_age=MagicMock(return_value=1.0)),
    )
    app.save_state = MagicMock(return_value=True)

    assert app.scheduler.request_shutdown(123, "manual") is False
    assert app.shutdown.pending_cmd_id is None
    assert app.shutdown.pending_started_at is None
    assert not mqtt.pending_commands
    mqtt.publish.assert_not_called()
    app.save_state.assert_called_once()
    assert "MQTT_HMAC_SECRET must be configured" in caplog.text

    monkeypatch.setenv("MQTT_HMAC_SECRET", "test-key")
    assert app.scheduler.request_shutdown(123, "manual") is True
    assert app.shutdown.pending_cmd_id in mqtt.pending_commands
    assert [call.args[0] for call in mqtt.publish.call_args_list] == [TOPIC_SYSTEM_COMMAND, TOPIC_ESP_COMMAND]


def test_cooler_led_off_persists_and_blocks_led_on_at_power_on():
    ui = MagicMock()
    mqtt = MagicMock()
    mqtt.esp_status = "online"

    app = MagicMock()
    app.ui = ui
    app.mqtt = mqtt
    app.user_led_state = "on"
    app.user_led_color = "255,150,125"
    app.save_state = MagicMock()

    assert route_monitoring_callback(app, "led_action:off", 123456, 999, "cb_off") is True
    assert app.user_led_state == "off"
    app.save_state.assert_called()
    mqtt.publish_esp_action.assert_called_with("LED_OFF")

    flow = PowerFlowManager(
        ui,
        mqtt,
        get_user_led_prefs=lambda: (app.user_led_state, app.user_led_color),
    )
    mqtt.publish_esp_action.reset_mock()

    flow.start_power_on(123456)
    for call_args in mqtt.publish_esp_action.call_args_list:
        assert call_args[0][0] != "LED_ON"
        assert call_args[0][0] != "LED_COLOR"


def test_cooler_led_custom_color_persists_and_restores_on_power_on():
    ui = MagicMock()
    mqtt = MagicMock()
    mqtt.esp_status = "online"

    app = MagicMock()
    app.ui = ui
    app.mqtt = mqtt
    app.user_led_state = "off"
    app.user_led_color = None
    app.save_state = MagicMock()

    assert route_monitoring_callback(app, "led_action:preset:3", 123456, 999, "cb_color") is True
    assert app.user_led_state == "on"
    assert app.user_led_color == "255,130,155"
    app.save_state.assert_called()
    mqtt.publish_esp_action.assert_called_with("LED_COLOR", value="255,130,155")

    flow = PowerFlowManager(
        ui,
        mqtt,
        get_user_led_prefs=lambda: (app.user_led_state, app.user_led_color),
    )
    mqtt.publish_esp_action.reset_mock()

    flow.start_power_on(123456)
    mqtt.publish_esp_action.assert_called_with("LED_COLOR", value="255,130,155")


def test_led_slash_commands_persist_user_led_state():
    ui = MagicMock()
    mqtt = MagicMock()
    mqtt.esp_status = "online"

    app = MagicMock()
    app.ui = ui
    app.mqtt = mqtt
    app.user_led_state = "on"
    app.allowed_user_id = 123456
    app.save_state = MagicMock()

    route_message(app, {"chat": {"id": 123456}, "from": {"id": 123456}, "text": "/led_off"})
    assert app.user_led_state == "off"
    app.save_state.assert_called()
    mqtt.publish_esp_action.assert_called_with("LED_OFF")

    app.save_state.reset_mock()
    mqtt.publish_esp_action.reset_mock()
    route_message(app, {"chat": {"id": 123456}, "from": {"id": 123456}, "text": "/led_on"})
    assert app.user_led_state == "on"
    app.save_state.assert_called()


def test_power_scheduler_evicts_stale_telemetry_and_antigravity_cmd_ids():
    mqtt = MagicMock()
    mqtt.system_status = "online"
    monitoring = MagicMock()
    monitoring.telemetry_age = MagicMock(return_value=1.0)
    from vds_bot.bot_state import ConsoleState, PendingCommands, ShutdownState

    app = SimpleNamespace(
        running=True,
        monitoring=monitoring,
        mqtt=mqtt,
        shutdown=ShutdownState(),
        console_state=ConsoleState(),
        pending=PendingCommands(
            telemetry_cmd_ids={
                None: (123, 456),
                "stale_telem": (123, 456),
                "fresh_telem": (123, 456),
            },
            antigravity_cmd_ids={
                None: (123, 456, "list"),
                "stale_ag": (123, 456, "list"),
                "fresh_ag": (123, 456, "list"),
            },
            timestamps={
                "stale_telem": time.time() - 120.0,
                "fresh_telem": time.time() - 5.0,
                "stale_ag": time.time() - 120.0,
                "fresh_ag": time.time() - 5.0,
            },
        ),
    )

    PowerScheduler(app).scheduler_tick()

    assert None not in app.pending.telemetry_cmd_ids
    assert "stale_telem" not in app.pending.telemetry_cmd_ids
    assert "fresh_telem" in app.pending.telemetry_cmd_ids

    assert None not in app.pending.antigravity_cmd_ids
    assert "stale_ag" not in app.pending.antigravity_cmd_ids
    assert "fresh_ag" in app.pending.antigravity_cmd_ids


def test_unlock_failed_recovers_to_waiting_workspace_decision():
    with patch.object(PowerFlowManager, "load_state"), patch.object(PowerFlowManager, "save_state"):
        flow = PowerFlowManager(MagicMock(), MagicMock(system_status="online"))
        flow.stage = PowerFlowStage.UNLOCK_FAILED
        flow.chat_id = 12345
        flow.on_system_session_update("unlocked", 12345)
        assert flow.stage == PowerFlowStage.WAITING_WORKSPACE_DECISION


def test_on_unlock_success_auto_launches_workspace_when_enabled():
    with patch.object(PowerFlowManager, "load_state"), patch.object(PowerFlowManager, "save_state"):
        flow = PowerFlowManager(MagicMock(), MagicMock())
        ws_started = []
        flow.on_workspace_start_cb = lambda cid, card_message_id=None, workspace_id=None, vpn="incy": ws_started.append((cid, workspace_id, vpn))
        flow.auto_launch_workspace = True
        flow.target_workspace_vpn = "happ"
        flow.stage = PowerFlowStage.UNLOCKING

        flow.on_unlock_success(12345)
        assert flow.stage == PowerFlowStage.WORKSPACE_RUNNING
        assert flow.auto_launch_workspace is False
        assert len(ws_started) == 1
        assert ws_started[0][0] == 12345
        assert ws_started[0][2] == "happ"


def test_on_unlock_success_prompts_workspace_decision_when_disabled():
    mock_ui = MagicMock()
    with patch.object(PowerFlowManager, "load_state"), patch.object(PowerFlowManager, "save_state"):
        flow = PowerFlowManager(mock_ui, MagicMock())
        ws_started = []
        flow.on_workspace_start_cb = lambda cid, card_message_id=None, workspace_id=None, vpn=None: ws_started.append(cid)
        flow.auto_launch_workspace = False
        flow.stage = PowerFlowStage.UNLOCKING

        flow.on_unlock_success(12345)
        assert flow.stage == PowerFlowStage.WAITING_WORKSPACE_DECISION
        assert len(ws_started) == 0
        assert mock_ui.send_message.called


def test_shutdown_sustain_requires_full_20_seconds():
    mqtt = MagicMock()
    mqtt.mqtt_online = True
    mqtt.system_status = "offline"
    mqtt.desktop_status = "offline"
    mqtt.health = HealthEngine()
    mqtt.health.update("mqtt_broker", "online")

    monitoring = MagicMock()
    monitoring.telemetry_age.return_value = 25.0
    from vds_bot.bot_state import ShutdownState

    app = PcControlBotApp.create_for_tests(
        ui=MagicMock(),
        mqtt=mqtt,
        monitoring=monitoring,
        shutdown=ShutdownState(
            pending_cmd_id="sys-shutdown-1",
            pending_started_at=1000.0,
            acknowledged=True,
            offline_detected_at=None,
        ),
    )

    assert app.scheduler.check_shutdown_confirmation(now=1005.0) is False
    assert app.shutdown.offline_detected_at == 1005.0
    assert app.scheduler.check_shutdown_confirmation(now=1020.0) is False
    assert app.scheduler.check_shutdown_confirmation(now=1025.5) is True
    assert mqtt.health.evaluate_pc_state(now=1025.5).state == PCState.SHUTDOWN_OBSERVED


def test_start_power_on_dispatches_press_and_led_on_when_esp_online():
    mock_ui = MagicMock()
    mock_mqtt = MagicMock()
    mock_mqtt.health.evaluate_pc_state.return_value = MagicMock(state="SHUTDOWN_OBSERVED", label="Выключен")
    mock_mqtt.system_status = "offline"
    mock_mqtt.desktop_status = "offline"
    mock_mqtt.esp_status = "online"
    mock_mqtt.publish_esp_action.return_value = "esp-press-cmd-1"

    flow = PowerFlowManager(mock_ui, mock_mqtt)
    flow.start_power_on(12345)

    assert flow.stage == PowerFlowStage.POWERING_ON
    mock_mqtt.publish_esp_action.assert_any_call("PRESS")
    mock_mqtt.publish_esp_action.assert_any_call("LED_ON")


def test_esp_reconnect_resyncs_cooler_led_on():
    mqtt = MagicMock()
    mqtt.system_status = "online"
    mqtt.desktop_status = "online"
    mqtt.system_session = "unlocked"
    mqtt.esp_status = "offline"
    app = PcControlBotApp.create_for_tests(
        ui=MagicMock(),
        mqtt=mqtt,
        power_flow=MagicMock(),
        monitoring=MagicMock(),
        physical_btn=MagicMock(),
        last_esp_status="offline",
        last_auto_led_state="on",
        user_led_color=None,
    )
    app.scheduler.check_shutdown_confirmation = MagicMock(return_value=False)

    app.mqtt_dispatcher.on_mqtt_event("health_update", {
        "esp_status": "online",
        "system_status": "online",
        "desktop_status": "online",
        "session": "unlocked",
    })

    app.mqtt.publish_esp_action.assert_called_with("LED_ON")
    assert app.last_esp_status == "online"
    assert app.last_auto_led_state == "on"


def test_led_action_rejects_when_esp_offline(monkeypatch):
    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_ID", str(12345))
    mqtt = MagicMock()
    mqtt.esp_status = "offline"
    app = PcControlBotApp.create_for_tests(ui=MagicMock(), mqtt=mqtt)

    app.handle_callback({
        "id": "cb-123",
        "data": "led_action:on",
        "from": {"id": 12345},
        "message": {"chat": {"id": 12345}, "message_id": 99},
    })
    app.ui.answer_callback.assert_called_with(
        "cb-123",
        "❌ Модуль управления кулером (ESP8266) не в сети!",
        alert=True,
    )
    app.mqtt.publish_esp_action.assert_not_called()

    app.handle_message({
        "chat": {"id": 12345},
        "from": {"id": 12345},
        "text": "/led_on",
    })
    app.ui.send_message.assert_called_with(
        12345,
        "❌ Модуль управления кулером (ESP8266) не в сети!",
    )


def test_esp_reconnect_respects_user_led_state_off():
    mqtt = MagicMock()
    mqtt.system_status = "online"
    mqtt.desktop_status = "online"
    mqtt.system_session = "unlocked"
    mqtt.esp_status = "offline"
    app = PcControlBotApp.create_for_tests(
        ui=MagicMock(),
        mqtt=mqtt,
        power_flow=MagicMock(),
        monitoring=MagicMock(),
        physical_btn=MagicMock(),
        user_led_state="off",
        last_esp_status="offline",
        last_auto_led_state=None,
    )
    app.scheduler.check_shutdown_confirmation = MagicMock(return_value=False)

    app.mqtt_dispatcher.on_mqtt_event("health_update", {
        "esp_status": "online",
        "system_status": "online",
        "desktop_status": "online",
        "session": "unlocked",
    })

    app.mqtt.publish_esp_action.assert_called_with("LED_OFF")
    assert app.last_auto_led_state == "off"


def test_scheduler_watchdog_enforces_user_led_state_off():
    mqtt = MagicMock()
    mqtt.system_status = "online"
    mqtt.desktop_status = "online"
    mqtt.system_session = "unlocked"
    monitoring = MagicMock()
    monitoring.telemetry_age.return_value = 5.0
    app = PcControlBotApp.create_for_tests(
        ui=MagicMock(),
        mqtt=mqtt,
        monitoring=monitoring,
        power_flow=MagicMock(),
        user_led_state="off",
        last_auto_led_state="on",
    )
    app.scheduler.check_dashboard_auto_refresh = MagicMock()

    app.scheduler.scheduler_tick(time.time())
    app.mqtt.publish_esp_action.assert_called_with("LED_OFF")
    assert app.last_auto_led_state == "off"

    app.mqtt.publish_esp_action.reset_mock()
    app.scheduler.scheduler_tick(time.time())
    app.mqtt.publish_esp_action.assert_not_called()


def test_shutdown_confirmation_is_claimed_once_by_concurrent_checks():
    monitoring = MagicMock()
    barrier = threading.Barrier(2)

    def telemetry_age():
        barrier.wait(timeout=2)
        return 30.0

    monitoring.telemetry_age.side_effect = telemetry_age
    monitoring.latest_received_at = 90.0
    from vds_bot.bot_state import ShutdownState

    app = PcControlBotApp.create_for_tests(
        monitoring=monitoring,
        mqtt=MagicMock(system_status="offline", desktop_status="offline", mqtt_online=True),
        shutdown=ShutdownState(
            pending_cmd_id="shutdown-1",
            pending_started_at=100.0,
            acknowledged=True,
            offline_detected_at=110.0,
        ),
    )
    app.save_state = MagicMock()
    results = []

    def check():
        results.append(app.scheduler.check_shutdown_confirmation(now=140.0))

    threads = [threading.Thread(target=check) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=2)
    assert sorted(results) == [False, True]
    app.mqtt.health.set_shutdown_observed.assert_called_once()


def test_auto_led_dispatcher_and_watchdog_consistent_without_holding_lock():
    mqtt = MagicMock()
    mqtt.system_status = "online"
    mqtt.desktop_status = "offline"
    mqtt.system_session = "unlocked"
    mqtt.esp_status = "online"
    monitoring = MagicMock()
    monitoring.telemetry_age.return_value = 90.0  # Stale telemetry (>45s)
    app = PcControlBotApp.create_for_tests(
        ui=MagicMock(),
        mqtt=mqtt,
        power_flow=MagicMock(),
        monitoring=monitoring,
        physical_btn=MagicMock(),
        state_lock=threading.Lock(),
        user_led_state="on",
        last_esp_status="online",
        last_auto_led_state="on",
    )
    app.scheduler.check_shutdown_confirmation = MagicMock(return_value=False)
    app.save_state = MagicMock()
    app._main_menu_markup = MagicMock(return_value={"inline_keyboard": []})

    lock_unlocked_during_io = []

    def _check_lock_during_publish(action, value=None):
        acquired = app.state_lock.acquire(blocking=False)
        lock_unlocked_during_io.append(acquired)
        if acquired:
            app.state_lock.release()
        return True

    app.mqtt.publish_esp_action.side_effect = _check_lock_during_publish

    app.mqtt_dispatcher.on_mqtt_event("health_update", {
        "system_status": "online",
        "desktop_status": "offline",
        "esp_status": "online",
        "session": "unlocked",
    })
    assert app.last_auto_led_state == "off"
    assert lock_unlocked_during_io == [True]
    app.mqtt.publish_esp_action.assert_called_once_with("LED_OFF")

    app.mqtt.publish_esp_action.reset_mock()
    app.scheduler.scheduler_tick(time.time())
    app.mqtt.publish_esp_action.assert_not_called()


def test_check_shutdown_confirmation_accepts_unknown_desktop_status():
    mqtt = MagicMock()
    mqtt.mqtt_online = True
    mqtt.system_status = "offline"
    mqtt.desktop_status = "unknown"
    monitoring = MagicMock()
    monitoring.telemetry_age.return_value = 40.0
    monitoring.latest_received_at = 100.0
    from vds_bot.bot_state import ShutdownState

    app = PcControlBotApp.create_for_tests(
        ui=MagicMock(),
        mqtt=mqtt,
        monitoring=monitoring,
        shutdown=ShutdownState(
            pending_cmd_id="sd-cmd-1",
            pending_started_at=110.0,
            acknowledged=True,
            offline_detected_at=120.0,
        ),
    )
    app._main_menu_markup = MagicMock(return_value={"inline_keyboard": []})
    app.save_state = MagicMock()

    confirmed = app.scheduler.check_shutdown_confirmation(now=145.0)
    assert confirmed is True
    app.mqtt.health.set_shutdown_observed.assert_called_once()
    assert app.shutdown.pending_cmd_id is None


def test_mqtt_dispatcher_ignores_none_shutdown_cmd_and_non_dict_ack_data():
    app = PcControlBotApp.create_for_tests(
        ui=MagicMock(),
        mqtt=MagicMock(),
        power_flow=MagicMock(),
        physical_btn=MagicMock(),
        monitoring=MagicMock(),
    )
    app.save_state = MagicMock()
    app._power_menu_markup = MagicMock(return_value={"inline_keyboard": []})

    app.mqtt_dispatcher.on_mqtt_event("ack", {
        "id": None,
        "result": "failed",
        "data": ["unexpected-list"],
    })
    app.ui.send_message.assert_not_called()


def test_power_scheduler_tick_triggers_when_desktop_online():
    """Verify scheduler_tick sends shutdown when desktop agent is online even if system is offline."""
    from vds_bot.bot_state import ConsoleState, PendingCommands, ShutdownState

    app = SimpleNamespace(
        running=False,
        shutdown=ShutdownState(scheduled_ts=time.time() - 5, last_schedule_attempt_at=0.0),
        console_state=ConsoleState(),
        pending=PendingCommands(),
        monitoring=SimpleNamespace(telemetry_age=lambda: 5.0),
        mqtt=SimpleNamespace(
            system_status="offline",
            desktop_status="online",
            health=SimpleNamespace(evaluate_pc_state=lambda age, now=None: SimpleNamespace(state="READY")),
        ),
        ui=MagicMock(),
        save_state=MagicMock(),
    )
    sched = PowerScheduler(app)
    sched.request_shutdown = MagicMock(return_value=True)
    sched.scheduler_tick()
    sched.request_shutdown.assert_called_once()


def test_scheduled_shutdown_dispatch_consumes_schedule_before_cancel():
    """Verify atomic schedule consumption prevents cancel race after shutdown dispatch begins."""
    from vds_bot.routers.power_router import route_power_callback

    ui = MagicMock()
    mqtt = MagicMock()
    mqtt.generate_command_id = MagicMock(return_value="sys-sched-race")
    mqtt.publish_system_action = MagicMock(return_value="sys-sched-race")
    app = PcControlBotApp.create_for_tests(
        ui=ui,
        mqtt=mqtt,
        power_flow=MagicMock(),
        physical_btn=MagicMock(),
        monitoring=MagicMock(),
    )
    app.save_state = MagicMock(return_value=True)
    app._power_menu_markup = MagicMock(return_value={"inline_keyboard": []})
    now = time.time()
    app.shutdown.scheduled_ts = now - 1.0
    app.shutdown.seq = 5

    # Simulate _dispatch_shutdown_command consuming schedule atomically
    ok = app.scheduler._dispatch_shutdown_command(
        "system",
        123,
        "schedule",
        now,
        None,
        (app.shutdown.scheduled_ts, 5),
        {"inline_keyboard": []},
    )
    assert ok is True
    assert app.shutdown.scheduled_ts is None
    assert app.shutdown.pending_cmd_id == "sys-sched-race"

    # Concurrent user cancel click must report that timer already fired rather than "cancelled"
    assert route_power_callback(app, "shutdown_schedule_cancel", 123, 77, "cb-cancel") is True
    assert ui.answer_callback.call_args.kwargs.get("alert") is True
    assert "уже сработал" in ui.send_message.call_args[0][1].lower()


def test_sync_auto_led_serializes_concurrent_calls():
    """Verify AUTO_LED_SEND_LOCK prevents out-of-order OFF -> ON publish interleaving."""
    from vds_bot.power_scheduler import sync_auto_led

    active_publishes = []
    overlap_detected = []

    class _MqttStub:
        def publish_esp_action(self, action, value=None):
            if active_publishes:
                overlap_detected.append((list(active_publishes), action))
            active_publishes.append(action)
            time.sleep(0.03)
            active_publishes.pop()
            return "esp-1"

    app = SimpleNamespace(
        mqtt=_MqttStub(),
        user_led_state="on",
        user_led_color=None,
        last_auto_led_state=None,
        _auto_led_seq=0,
    )

    t1 = threading.Thread(target=sync_auto_led, args=(app, True))
    t2 = threading.Thread(target=sync_auto_led, args=(app, False))
    t1.start()
    t2.start()
    t1.join(timeout=2.0)
    t2.join(timeout=2.0)
    assert overlap_detected == []


def test_scheduler_tick_notifies_user_when_stale_schedule_discarded():
    """Verify discarding a >10m expired scheduled shutdown notifies the user once."""
    ui = MagicMock()
    ui.templates.shutdown_menu_markup.return_value = {"inline_keyboard": []}
    app = PcControlBotApp.create_for_tests(
        ui=ui,
        mqtt=MagicMock(),
        power_flow=MagicMock(),
        physical_btn=MagicMock(),
        monitoring=MagicMock(),
        allowed_user_id=12345,
    )
    app.save_state = MagicMock()
    now = time.time()
    app.shutdown.scheduled_ts = now - 700.0

    app.scheduler.scheduler_tick(now=now)
    assert app.shutdown.scheduled_ts is None
    assert ui.send_message.called
    assert "просрочен" in ui.send_message.call_args[0][1].lower()


def test_dashboard_auto_refresh_aborts_if_screen_changes_before_delivery():
    """Verify a queued dashboard auto-refresh does not overwrite another menu inside TelegramDelivery."""
    from vds_bot.telegram_client import TelegramBotApi
    from vds_bot.telegram_delivery import TelegramDelivery

    ui = TelegramBotApi("dummy_token")
    ui.delivery = TelegramDelivery(workers=1)
    ui.call_raw = MagicMock(return_value={"ok": True, "result": {"message_id": 42}})

    monitoring = MagicMock()
    monitoring.telemetry_age.return_value = 5.0
    monitoring.latest_telemetry = {"active_application": "telegram.exe", "in_pc_control_chat": True}
    monitoring.dashboard_text.return_value = "Main Dashboard"

    app = PcControlBotApp.create_for_tests(
        ui=ui,
        mqtt=MagicMock(),
        power_flow=MagicMock(),
        physical_btn=MagicMock(),
        monitoring=monitoring,
        allowed_user_id=12345,
        active_main_menu_message_id=42,
        current_menu_view="main",
        last_dashboard_auto_refresh=0.0,
    )
    app._main_menu_markup = MagicMock(return_value={"inline_keyboard": []})
    app.save_state = MagicMock()

    # Block the per-chat delivery queue briefly so the user switches to monitoring_menu before refresh sends
    in_flight = threading.Event()
    release = threading.Event()

    def _blocking_nav():
        from vds_bot.card_ownership import navigate_card

        in_flight.set()
        release.wait(timeout=2.0)
        navigate_card(app, "monitoring_menu", message_id=42)

    ui.delivery.submit(12345, _blocking_nav)
    assert in_flight.wait(timeout=2.0)

    refresh_done = threading.Event()

    def _run_refresh():
        try:
            app.scheduler.check_dashboard_auto_refresh(time.time())
        finally:
            refresh_done.set()

    t = threading.Thread(target=_run_refresh)
    t.start()
    time.sleep(0.05)
    release.set()
    assert refresh_done.wait(timeout=2.0)
    t.join(timeout=2.0)
    ui.delivery.close(timeout=2.0)

    ui.call_raw.assert_not_called()


def test_rejected_scheduled_shutdown_restores_scheduled_ts():
    from vds_bot.bot_state import ShutdownState

    target_ts = time.time() - 5.0
    app = MagicMock()
    app.allowed_user_id = 12345
    app.shutdown = ShutdownState(scheduled_ts=target_ts, seq=3)
    app.mqtt.generate_command_id.return_value = "sys-sched-1"
    app.mqtt.publish_system_action.return_value = None
    app.mqtt.last_publish_outcome = "rejected"
    app.ui.templates.back_button.return_value = [{"text": "Назад", "callback_data": "menu"}]

    sched = PowerScheduler(app)
    ok = sched._dispatch_shutdown_with_id(
        "system", 12345, "schedule", time.time(), None, (target_ts, 3), {"inline_keyboard": []}
    )
    assert ok is False
    assert app.shutdown.pending_cmd_id is None
    assert app.shutdown.scheduled_ts == target_ts
