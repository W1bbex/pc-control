"""Tests for PowerFlowManager state transitions, PowerScheduler watchdogs, and cooler LED persistence."""

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import vds_bot.bot as bot_mod
import vds_bot.power_flow as power_flow_mod
from vds_bot.bot import PcControlBotApp
from vds_bot.health_engine import HealthEngine, PCState
from vds_bot.power_flow import PowerFlowManager, PowerFlowStage
from vds_bot.power_scheduler import PowerScheduler
from vds_bot.routers.command_router import route_message
from vds_bot.routers.monitoring_router import route_monitoring_callback
from vds_bot.routers.workspace_router import route_workspace_callback
from vds_bot.workspace_runner import WorkspaceRunner


def test_power_flow_manager_initializes_thread_lock():
    manager = PowerFlowManager(telegram_ui=MagicMock(), mqtt_gateway=MagicMock())
    assert hasattr(manager, "_lock")
    assert isinstance(manager._lock, type(threading.Lock()))


def test_power_flow_load_state_survives_telegram_error_during_unlock_recovery(tmp_path, monkeypatch):
    state_file = tmp_path / "flow_state.json"
    state_file.write_text(
        json.dumps({
            "stage": "UNLOCKING",
            "chat_id": 12345,
            "message_id": 67890,
            "expires_at": time.time() + 300,
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(power_flow_mod, "FLOW_STATE_PATH", state_file)

    fake_ui = MagicMock()
    fake_ui.send_message.side_effect = ConnectionError("Telegram API down")
    flow = PowerFlowManager(fake_ui, MagicMock())
    assert flow.stage == PowerFlowStage.UNLOCK_FAILED


def test_power_flow_unlock_executed_ack_awaits_unlocked_session():
    flow = PowerFlowManager(telegram_ui=MagicMock(), mqtt_gateway=MagicMock())
    flow.stage = PowerFlowStage.UNLOCKING
    flow.pending_unlock_command_id = "unlock-1"
    flow.unlock_attempts = 1
    flow.chat_id = 123
    flow.message_id = 456
    flow.ui = MagicMock()
    flow.mqtt = MagicMock()
    flow.mqtt.system_session = "login_screen"
    flow.on_unlock_failed = MagicMock()
    flow.on_unlock_success = MagicMock()

    flow.handle_ack({"id": "unlock-1", "result": "executed", "data": {"session": "login_screen"}})
    assert not flow.on_unlock_failed.called
    assert not flow.on_unlock_success.called


def test_unlock_retry_launches_persisted_workspace_with_selected_vpn():
    ui = MagicMock()
    mqtt = MagicMock(system_status="online", system_session="login_screen")
    mqtt.publish_system_action.side_effect = ["unlock-1", "unlock-2"]
    flow = PowerFlowManager(ui, mqtt)
    flow.set_auto_launch_workspace(vpn="happ", chat_id=123, message_id=456)
    flow.on_unlock_failed(123, "Разблокировка прервана")

    flow = PowerFlowManager(ui, mqtt)
    flow.on_workspace_start_cb = MagicMock()
    app = MagicMock(ui=ui, power_flow=flow)
    assert route_workspace_callback(app, "flow_unlock_retry", 123, 456, "callback-1")
    assert route_workspace_callback(app, "flow_unlock_retry", 123, 456, "callback-2")
    assert mqtt.publish_system_action.call_count == 2

    flow.on_system_session_update("unlocked", 123)
    assert flow.stage == PowerFlowStage.WORKSPACE_RUNNING
    flow.on_workspace_start_cb.assert_called_once_with(
        123, card_message_id=456, workspace_id=flow.active_workspace_id, vpn="happ",
    )


def test_power_flow_check_timeout_ignores_waiting_workspace_decision():
    flow = PowerFlowManager(telegram_ui=MagicMock(), mqtt_gateway=MagicMock())
    flow.stage = PowerFlowStage.WAITING_WORKSPACE_DECISION
    flow.expires_at = time.time() - 100
    assert flow.check_timeout(now=time.time()) is False


def test_reboot_waits_for_login_or_observed_disconnect(tmp_path, monkeypatch):
    monkeypatch.setattr(power_flow_mod, "FLOW_STATE_PATH", tmp_path / "flow.json")
    clock = [100.0]
    monkeypatch.setattr(power_flow_mod.time, "time", lambda: clock[0])
    mqtt = MagicMock(system_status="online")
    flow = PowerFlowManager(MagicMock(), mqtt)
    flow.start_reboot_flow(123, unlock=False)

    clock[0] = 124.9
    flow.on_system_session_update("locked", 123)
    assert flow.stage == PowerFlowStage.REBOOTING

    clock[0] = 125.0
    flow.on_system_session_update("unlocked", 123)
    assert flow.stage == PowerFlowStage.REBOOTING

    flow.on_system_session_update("locked", 123)
    assert flow.stage == PowerFlowStage.IDLE


def test_power_flow_auto_launch_workspace_returns_without_waiting_decision():
    mgr = PowerFlowManager(telegram_ui=MagicMock(), mqtt_gateway=MagicMock(system_status="online"))
    mgr.stage = PowerFlowStage.UNLOCKING
    mgr.auto_launch_workspace = True
    mgr.on_workspace_start_cb = None

    mgr.on_system_session_update("unlocked", 123)
    assert mgr.stage == PowerFlowStage.WORKSPACE_RUNNING
    assert mgr.auto_launch_workspace is False


def test_power_on_reserves_selected_workspace_before_windows_is_online():
    mqtt = MagicMock(system_status="offline", system_session="unknown", desktop_status="offline", esp_status="online")
    mqtt.health.evaluate_pc_state.return_value = MagicMock(state="SHUTDOWN_OBSERVED")
    flow = PowerFlowManager(MagicMock(), mqtt)
    flow.on_workspace_start_cb = MagicMock()
    flow.start_power_on(123, message_id=456, vpn="happ")
    assert flow.stage == PowerFlowStage.UNLOCKING
    assert flow.target_workspace_vpn == "happ"
    assert mqtt.publish_esp_action.call_args_list[0].args == ("PRESS",)
    mqtt.publish_system_action.assert_not_called()
    flow.on_workspace_start_cb.assert_not_called()

    mqtt.system_status = "online"
    mqtt.system_session = "unlocked"
    flow.on_system_session_update("unlocked", 123)
    flow.on_workspace_start_cb.assert_called_once_with(
        123, card_message_id=456, workspace_id=flow.active_workspace_id, vpn="happ",
    )


def test_power_flow_workspace_callback_exception_invoked_once():
    mgr = PowerFlowManager(telegram_ui=MagicMock(), mqtt_gateway=MagicMock())
    mgr.stage = PowerFlowStage.UNLOCKING
    mgr.auto_launch_workspace = True

    call_count = 0

    def faulty_callback(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        raise RuntimeError("Callback crashed!")

    mgr.on_workspace_start_cb = faulty_callback
    mgr.on_unlock_success(123)
    assert call_count == 1
    assert mgr.stage == PowerFlowStage.WORKSPACE_RUNNING


def test_workspace_runner_resets_power_flow_on_crash():
    app = SimpleNamespace(
        power_flow=MagicMock(spec=PowerFlowManager),
        chosen_vpn="incy",
    )
    runner = WorkspaceRunner(app)
    runner.run_workspace_setup_steps = MagicMock(side_effect=RuntimeError("Runner crashed!"))
    runner.start_async_workspace_setup(123)
    time.sleep(0.15)
    assert app.power_flow.reset_flow.called


def test_selecting_workspace_mode_blocks_periodic_launch_card_overwrite():
    ui = MagicMock()
    mqtt = MagicMock()
    mqtt.esp_status = "online"

    flow = PowerFlowManager(ui, mqtt)
    flow.chat_id = 123456
    flow.message_id = 999
    flow.stage = PowerFlowStage.POWERING_ON
    flow.last_card_update_at = time.time() - 10

    app = MagicMock()
    app.power_flow = flow
    app.ui = ui
    app.chosen_vpn = "incy"

    assert route_workspace_callback(app, "flow_unlock_and_workspace", 123456, 999, "cb_1") is True
    assert flow.selecting_mode is True

    ui.send_message.reset_mock()
    flow._update_launch_card(force=False)
    ui.send_message.assert_not_called()

    assert route_workspace_callback(app, "flow_workspace_vpn:incy", 123456, 999, "cb_2") is True
    assert flow.selecting_mode is False
    assert flow.auto_launch_workspace is True
    assert flow.target_workspace_vpn == "incy"


def test_selecting_game_and_vpn_clears_mode_lock_and_sets_auto_launch():
    ui = MagicMock()
    mqtt = MagicMock()
    flow = PowerFlowManager(ui, mqtt)
    app = MagicMock()
    app.power_flow = flow
    app.ui = ui

    route_workspace_callback(app, "flow_unlock_and_game", 123456, 999, "cb_g1")
    assert flow.selecting_mode is True

    route_workspace_callback(app, "flow_game:minecraft", 123456, 999, "cb_g2")
    assert flow.selecting_mode is True

    route_workspace_callback(app, "flow_game_vpn:minecraft:happ", 123456, 999, "cb_g3")
    assert flow.selecting_mode is False
    assert flow.auto_launch_game is True
    assert flow.target_game == "minecraft"
    assert flow.target_game_vpn == "happ"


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


def test_power_flow_blocks_duplicate_start_power_on_while_powering_on():
    mock_ui = MagicMock()
    mock_mqtt = MagicMock()
    mock_mqtt.system_status = "offline"
    mock_mqtt.desktop_status = "offline"
    mock_mqtt.esp_status = "online"
    mock_mqtt.publish_esp_action = MagicMock(return_value="cmd_1")
    pc_state = MagicMock()
    pc_state.state = "OFFLINE"
    mock_mqtt.health.evaluate_pc_state = MagicMock(return_value=pc_state)

    flow = PowerFlowManager(mock_ui, mock_mqtt)
    flow.reset_flow()
    flow.start_power_on(123)
    assert flow.stage == PowerFlowStage.POWERING_ON
    assert mock_mqtt.publish_esp_action.call_count == 2

    flow.start_power_on(123)
    assert mock_mqtt.publish_esp_action.call_count == 2
    flow.reset_flow()


def test_power_flow_auto_launch_game_sets_workspace_id_for_cancel():
    flow = PowerFlowManager(MagicMock(), MagicMock())
    flow.reset_flow()
    flow.auto_launch_game = True
    flow.target_game = "gta5"
    flow.message_id = 999
    flow.on_unlock_success(123)

    assert flow.stage == PowerFlowStage.WORKSPACE_RUNNING
    assert flow.active_workspace_id is not None
    assert flow.active_workspace_id.startswith("game-")

    flow.cancel_workspace(123)
    flow.mqtt.publish_desktop_action.assert_called_with("cancel_workspace", {"workspace_id": flow.active_workspace_id})
    flow.reset_flow()


def test_power_scheduler_evicts_stale_telemetry_and_antigravity_cmd_ids():
    mqtt = MagicMock()
    mqtt.system_status = "online"
    monitoring = MagicMock()
    monitoring.telemetry_age = MagicMock(return_value=1.0)
    app = SimpleNamespace(
        running=True,
        monitoring=monitoring,
        mqtt=mqtt,
        pending_screenshots={},
        pending_shutdown_cmd_id=None,
        scheduled_shutdown_ts=None,
        pending_telemetry_cmd_ids={
            None: (123, 456),
            "stale_telem": (123, 456),
            "fresh_telem": (123, 456),
        },
        pending_antigravity_cmd_ids={
            None: (123, 456, "list"),
            "stale_ag": (123, 456, "list"),
            "fresh_ag": (123, 456, "list"),
        },
        pending_cmd_timestamps={
            "stale_telem": time.time() - 120.0,
            "fresh_telem": time.time() - 5.0,
            "stale_ag": time.time() - 120.0,
            "fresh_ag": time.time() - 5.0,
        },
    )

    PowerScheduler(app).scheduler_tick()

    assert None not in app.pending_telemetry_cmd_ids
    assert "stale_telem" not in app.pending_telemetry_cmd_ids
    assert "fresh_telem" in app.pending_telemetry_cmd_ids

    assert None not in app.pending_antigravity_cmd_ids
    assert "stale_ag" not in app.pending_antigravity_cmd_ids
    assert "fresh_ag" in app.pending_antigravity_cmd_ids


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
        flow.on_workspace_start_cb = lambda cid, card_message_id=None, workspace_id=None: ws_started.append(cid)
        flow.auto_launch_workspace = False
        flow.stage = PowerFlowStage.UNLOCKING

        flow.on_unlock_success(12345)
        assert flow.stage == PowerFlowStage.WAITING_WORKSPACE_DECISION
        assert len(ws_started) == 0
        assert mock_ui.send_message.called


def test_start_async_workspace_setup_blocks_concurrent_runs():
    app = PcControlBotApp.create_for_tests()
    runs = []

    def fake_runner(chat_id, card_message_id=None, workspace_id=None):
        runs.append(workspace_id)
        time.sleep(0.1)

    app.workspace.run_workspace_setup_steps = fake_runner
    app.workspace.start_async_workspace_setup(123, workspace_id="ws-1")
    time.sleep(0.02)
    assert app.workspace._workspace_running is True

    app.workspace.start_async_workspace_setup(123, workspace_id="ws-2")
    assert len(runs) == 1

    time.sleep(0.15)
    assert app.workspace._workspace_running is False


def test_power_flow_blocks_duplicate_in_flight_unlock():
    mqtt = MagicMock()
    mqtt.system_status = "online"
    mqtt.system_session = "locked"
    mqtt.publish_system_action.return_value = "sys-unlock-1"

    flow = PowerFlowManager(MagicMock(), mqtt)
    flow.stage = PowerFlowStage.UNLOCKING
    flow.pending_unlock_command_id = "sys-unlock-1"
    flow.unlock_attempts = 1

    flow.check_and_trigger_unlock(12345)
    assert mqtt.publish_system_action.call_count == 0

    flow.start_manual_unlock(12345)
    assert mqtt.publish_system_action.call_count == 0


def test_power_flow_stops_and_fails_after_two_unlock_attempts():
    mqtt = MagicMock()
    mqtt.system_status = "online"
    mqtt.system_session = "locked"
    mqtt.publish_system_action.return_value = "sys-unlock-cmd"

    flow = PowerFlowManager(MagicMock(), mqtt)
    flow.stage = PowerFlowStage.UNLOCKING
    flow.unlock_attempts = 2
    flow.pending_unlock_command_id = None

    flow.check_and_trigger_unlock(12345)
    assert flow.stage == PowerFlowStage.UNLOCK_FAILED
    assert mqtt.publish_system_action.call_count == 0


def test_power_flow_retries_unlock_after_45s_timeout():
    mqtt = MagicMock()
    mqtt.system_status = "online"
    mqtt.system_session = "locked"

    flow = PowerFlowManager(MagicMock(), mqtt)
    flow.stage = PowerFlowStage.UNLOCKING
    flow.pending_unlock_command_id = "sys-unlock-old"
    flow.pending_unlock_sent_at = time.time() - 50.0
    flow.unlock_attempts = 1

    flow.check_and_trigger_unlock(12345)
    assert flow.pending_unlock_command_id != "sys-unlock-old"
    assert flow.unlock_attempts == 2


def test_shutdown_sustain_requires_full_20_seconds():
    mqtt = MagicMock()
    mqtt.mqtt_online = True
    mqtt.system_status = "offline"
    mqtt.desktop_status = "offline"
    mqtt.health = HealthEngine()
    mqtt.health.update("mqtt_broker", "online")

    monitoring = MagicMock()
    monitoring.telemetry_age.return_value = 25.0
    app = PcControlBotApp.create_for_tests(
        ui=MagicMock(),
        mqtt=mqtt,
        monitoring=monitoring,
        pending_shutdown_cmd_id="sys-shutdown-1",
        pending_shutdown_started_at=1000.0,
        shutdown_acknowledged=True,
        shutdown_offline_detected_at=None,
    )

    assert app.scheduler.check_shutdown_confirmation(now=1005.0) is False
    assert app.shutdown_offline_detected_at == 1005.0
    assert app.scheduler.check_shutdown_confirmation(now=1020.0) is False
    assert app.scheduler.check_shutdown_confirmation(now=1025.5) is True
    assert mqtt.health.evaluate_pc_state(now=1025.5).state == PCState.SHUTDOWN_OBSERVED


def test_start_power_on_rejects_when_esp_offline():
    mock_ui = MagicMock()
    mock_mqtt = MagicMock()
    mock_mqtt.health.evaluate_pc_state.return_value = MagicMock(state="SHUTDOWN_OBSERVED", label="Выключен")
    mock_mqtt.system_status = "offline"
    mock_mqtt.desktop_status = "offline"
    mock_mqtt.esp_status = "offline"

    flow = PowerFlowManager(mock_ui, mock_mqtt)
    flow.start_power_on(12345)

    assert flow.stage == PowerFlowStage.IDLE
    mock_mqtt.publish_esp_action.assert_not_called()
    sent_text = mock_ui.send_message.call_args[0][1]
    assert "ESP8266" in sent_text
    assert "не в сети" in sent_text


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


def test_power_flow_timeout_expires_after_five_minutes():
    mock_ui = MagicMock()
    mock_mqtt = MagicMock()
    mock_mqtt.health.evaluate_pc_state.return_value = MagicMock(state="SHUTDOWN_OBSERVED", label="Выключен")
    mock_mqtt.system_status = "offline"
    mock_mqtt.desktop_status = "offline"
    mock_mqtt.esp_status = "online"
    mock_mqtt.publish_esp_action.return_value = "cmd-1"

    flow = PowerFlowManager(mock_ui, mock_mqtt)
    flow.reset_flow()
    now = 1000.0
    with patch("time.time", return_value=now):
        flow.start_power_on(12345)

    assert flow.stage == PowerFlowStage.POWERING_ON
    assert flow.expires_at == now + 300.0
    assert not flow.check_timeout(now=1240.0)
    assert flow.check_timeout(now=1301.0)
    assert flow.stage == PowerFlowStage.IDLE
    flow.reset_flow()
    assert "Время ожидания запуска ПК истекло" in mock_ui.send_message.call_args[0][1]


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
    monkeypatch.setattr(bot_mod, "ALLOWED_USER_ID", 12345)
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


def test_power_flow_concurrent_check_and_trigger_unlock_dispatches_once():
    mock_ui = MagicMock()
    mock_mqtt = MagicMock()
    mock_mqtt.system_status = "online"
    mock_mqtt.system_session = "locked"

    def _slow_publish(action, command_id=None):
        time.sleep(0.05)
        return command_id

    mock_mqtt.publish_system_action.side_effect = _slow_publish

    with patch.object(PowerFlowManager, "load_state"), patch.object(PowerFlowManager, "save_state"):
        flow = PowerFlowManager(mock_ui, mock_mqtt)
        flow.stage = PowerFlowStage.UNLOCKING
        flow.chat_id = 12345
        flow.message_id = 777

        barrier = threading.Barrier(5)
        errors = []

        def _worker():
            try:
                barrier.wait(timeout=2.0)
                flow.check_and_trigger_unlock(12345)
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=_worker) for _ in range(5)]
        for th in threads:
            th.start()
        for th in threads:
            th.join(timeout=3.0)

        assert not errors
        assert mock_mqtt.publish_system_action.call_count == 1
        assert flow.unlock_attempts == 1
        assert flow.pending_unlock_command_id == mock_mqtt.publish_system_action.call_args.kwargs["command_id"]


def test_shutdown_confirmation_is_claimed_once_by_concurrent_checks():
    monitoring = MagicMock()
    barrier = threading.Barrier(2)

    def telemetry_age():
        barrier.wait(timeout=2)
        return 30.0

    monitoring.telemetry_age.side_effect = telemetry_age
    monitoring.latest_received_at = 90.0
    app = PcControlBotApp.create_for_tests(
        monitoring=monitoring,
        mqtt=MagicMock(system_status="offline", desktop_status="offline", mqtt_online=True),
        pending_shutdown_cmd_id="shutdown-1",
        pending_shutdown_started_at=1000.0 if False else 100.0,
        shutdown_acknowledged=True,
        shutdown_offline_detected_at=110.0,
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


def test_power_flow_concurrent_on_unlock_success_invokes_workspace_once():
    mock_ui = MagicMock()
    mock_mqtt = MagicMock()
    cb_calls = []

    with patch.object(PowerFlowManager, "load_state"), patch.object(PowerFlowManager, "save_state"):
        flow = PowerFlowManager(mock_ui, mock_mqtt)
        flow.stage = PowerFlowStage.UNLOCKING
        flow.auto_launch_workspace = True
        flow.target_workspace_vpn = "incy"
        flow.on_workspace_start_cb = lambda *args, **kwargs: cb_calls.append(kwargs.get("workspace_id"))

        barrier = threading.Barrier(5)
        errors = []

        def _worker():
            try:
                barrier.wait(timeout=2.0)
                flow.on_unlock_success(12345)
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=_worker) for _ in range(5)]
        for th in threads:
            th.start()
        for th in threads:
            th.join(timeout=3.0)

        assert not errors
        assert len(cb_calls) == 1
        assert flow.stage == PowerFlowStage.WORKSPACE_RUNNING


def test_power_flow_set_auto_launch_workspace_saves_state_once():
    mock_ui = MagicMock()
    mock_mqtt = MagicMock()
    mock_mqtt.system_status = "offline"
    mock_mqtt.system_session = "unknown"

    with patch.object(PowerFlowManager, "load_state"), patch.object(PowerFlowManager, "save_state") as mock_save:
        flow = PowerFlowManager(mock_ui, mock_mqtt)
        flow.message_id = 999
        flow.set_auto_launch_workspace(enable=True, vpn="happ", chat_id=12345)
        assert mock_save.call_count == 1
        assert flow.target_workspace_vpn == "happ"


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
    app = PcControlBotApp.create_for_tests(
        ui=MagicMock(),
        mqtt=mqtt,
        monitoring=monitoring,
        pending_shutdown_cmd_id="sd-cmd-1",
        pending_shutdown_started_at=110.0,
        shutdown_acknowledged=True,
        shutdown_offline_detected_at=120.0,
    )
    app._main_menu_markup = MagicMock(return_value={"inline_keyboard": []})
    app.save_state = MagicMock()

    confirmed = app.scheduler.check_shutdown_confirmation(now=145.0)
    assert confirmed is True
    app.mqtt.health.set_shutdown_observed.assert_called_once()
    assert app.pending_shutdown_cmd_id is None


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
    app = SimpleNamespace(
        running=False,
        scheduled_shutdown_ts=time.time() - 5,
        last_schedule_attempt_at=0.0,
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

def test_power_flow_ttl_and_reboot_session_transitions(tmp_path):
    ui = MagicMock()
    mqtt = MagicMock()
    with patch("vds_bot.power_flow.FLOW_STATE_PATH", tmp_path / "flow.json"):
        pf = PowerFlowManager(telegram_ui=ui, mqtt_gateway=mqtt)
        pf.handle_unlock_decision("flow_unlock_yes", 123, message_id=99)
        assert pf.stage == PowerFlowStage.UNLOCKING
        assert pf.expires_at > pf.created_at > 0
        assert pf.flow_id

        pf.stage = PowerFlowStage.POWERING_ON
        pf.chat_id = 123
        pf.selecting_mode = False
        mqtt.system_status = "online"
        pf.on_system_session_update("unlocked", 123)
        assert pf.stage == PowerFlowStage.WAITING_WORKSPACE_DECISION

        # REBOOTING must wait for system agent offline, not only desktop offline
        pf.stage = PowerFlowStage.REBOOTING
        pf.reboot_offline_detected = False
        pf.reboot_started_at = time.time()
        mqtt.system_status = "online"
        mqtt.desktop_status = "offline"
        pf.on_system_session_update("locked", 123)
        assert pf.reboot_offline_detected is False
        mqtt.system_status = "offline"
        pf.on_system_session_update("unknown", 123)
        assert pf.reboot_offline_detected is True

def test_player_manager_async_dashboard_dispatch_and_power_scheduler_timeout():
    from vds_bot.bot import PcControlBotApp

    mqtt = MagicMock()
    mqtt.system_status = "online"
    mqtt.desktop_status = "online"
    mqtt.system_session = "unlocked"
    monitoring = MagicMock()
    monitoring.dashboard_text.return_value = "new-text"
    monitoring.telemetry_age.return_value = None
    app = PcControlBotApp.create_for_tests(
        allowed_user_id=123,
        async_dispatch=True,
        executor=ThreadPoolExecutor(max_workers=2),
        ui=MagicMock(),
        mqtt=mqtt,
        user_led_state="on",
        user_led_color=None,
        last_auto_led_state="on",
        monitoring=monitoring,
        active_main_menu_message_id=42,
        current_menu_view="main",
        power_flow=MagicMock(stage=PowerFlowStage.IDLE),
        pending_activity_chat_id=123,
        pending_activity_msg_id=99,
        pending_activity_requested_at=time.time() - 20,
    )
    app._main_menu_markup = MagicMock(return_value={})

    try:
        app.player.update_dashboard_on_media({})
        app.scheduler.scheduler_tick()
        time.sleep(0.2)
    finally:
        app._executor.shutdown(wait=True)

    assert app.pending_activity_chat_id is None
    assert app.pending_activity_requested_at is None
    assert app.ui.send_message.call_count >= 2

def test_extracted_power_state_atomic_persistence(tmp_path):
    from vds_bot.power_state import (
        clear_persisted_flow_state,
        load_persisted_flow_state,
        save_persisted_flow_state,
    )
    state_file = tmp_path / "flow.json"
    data = {"stage": "POWERING_ON", "created_at": 100.0, "expires_at": 400.0}

    assert save_persisted_flow_state(data, path=state_file) is True
    loaded = load_persisted_flow_state(path=state_file)
    assert loaded == data

    clear_persisted_flow_state(path=state_file)
    assert not state_file.exists()

def test_power_flow_unlock_fails_immediately_when_two_attempts_exhausted():
    """Verify on_system_session_update transitions to UNLOCK_FAILED when 2 unlock attempts are exhausted."""
    from vds_bot.power_flow import PowerFlowManager, PowerFlowStage

    mock_ui = MagicMock()
    mock_mqtt = MagicMock()
    flow = PowerFlowManager(mock_ui, mock_mqtt)
    flow.stage = PowerFlowStage.UNLOCKING
    flow.unlock_attempts = 2
    flow.pending_unlock_command_id = None
    flow.chat_id = 12345
    flow.message_id = 999

    flow.on_system_session_update("login_screen", 12345)
    assert flow.stage == PowerFlowStage.UNLOCK_FAILED
    mock_ui.send_message.assert_called_once()
    args, kwargs = mock_ui.send_message.call_args
    assert "Не удалось разблокировать Windows за 2 попытки" in args[1]

def test_power_flow_load_state_resets_workspace_running(tmp_path, monkeypatch):
    """Verify load_state resets flow to IDLE if bot restarted while a workspace was running."""
    import vds_bot.power_flow as pf
    from vds_bot.power_flow import PowerFlowManager, PowerFlowStage
    from vds_bot.power_state import save_persisted_flow_state

    state_file = tmp_path / "flow_state.json"
    monkeypatch.setattr(pf, "FLOW_STATE_PATH", state_file)
    monkeypatch.setattr("vds_bot.power_state.FLOW_STATE_PATH", state_file)

    save_persisted_flow_state({
        "flow_id": "test-flow",
        "chat_id": 123,
        "stage": PowerFlowStage.WORKSPACE_RUNNING,
        "expires_at": time.time() + 300,
    }, path=state_file)

    flow = PowerFlowManager(MagicMock(), MagicMock())
    assert flow.stage == PowerFlowStage.IDLE

def test_power_flow_check_timeout_expires_workspace_running():
    """Verify check_timeout cleans up expired WORKSPACE_RUNNING flows."""
    from vds_bot.power_flow import PowerFlowManager, PowerFlowStage

    mock_ui = MagicMock()
    flow = PowerFlowManager(mock_ui, MagicMock())
    flow.stage = PowerFlowStage.WORKSPACE_RUNNING
    flow.flow_id = "ws-expired"
    flow.chat_id = 123
    flow.message_id = 456
    flow.created_at = time.time() - 400
    flow.expires_at = time.time() - 50

    expired = flow.check_timeout(now=time.time())
    assert expired is True
    assert flow.stage == PowerFlowStage.IDLE
    mock_ui.send_message.assert_called_once()

def test_is_pc_online_for_auto_led_preserves_cooling_at_login_screen():
    """Verify cooling Auto-LED stays powered on at Windows login screen despite stale desktop telemetry."""
    from vds_bot.power_scheduler import is_pc_online_for_auto_led

    app = MagicMock()
    app.monitoring.telemetry_age.return_value = 120.0  # desktop agent not yet launched

    # When boot_agent is online in Session 0, cooler must stay ON
    pc_online, telem_age = is_pc_online_for_auto_led(app, "online", "offline", "login_screen")
    assert pc_online is True
    assert telem_age == 120.0

    # When PC is offline and session is unknown, stale telemetry turns cooler OFF
    pc_online, _ = is_pc_online_for_auto_led(app, "offline", "offline", "unknown")
    assert pc_online is False

def test_save_persisted_flow_state_handles_mkdir_permission_error_safely(tmp_path):
    """Verify save_persisted_flow_state returns False without UnboundLocalError when mkdir fails."""
    from vds_bot.power_state import save_persisted_flow_state

    failing_path = tmp_path / "sub" / "flow_state.json"
    with patch.object(Path, "mkdir", side_effect=PermissionError("Permission denied")):
        ok = save_persisted_flow_state({"stage": "IDLE"}, path=failing_path)
        assert ok is False

def test_power_flow_pre_registers_unlock_cmd_id_and_reverts_on_failure():
    """Verify power_flow registers pending_unlock_command_id before publish and rolls back on publish failure."""
    from vds_bot.power_state import PowerFlowStage

    ui = MagicMock()
    mqtt = MagicMock()
    mqtt.publish_system_action.return_value = None  # simulate MQTT failure

    flow = PowerFlowManager(ui, mqtt)
    flow.stage = PowerFlowStage.UNLOCKING
    flow.unlock_attempts = 0

    flow.check_and_trigger_unlock(12345)

    # Attempts should be rolled back to 0 because publish failed
    assert flow.unlock_attempts == 0
    assert flow.pending_unlock_command_id is None

def test_power_flow_set_auto_launch_preserves_active_unlock_state():
    """Verify set_auto_launch_workspace and set_auto_launch_game do not reset unlock attempts or pending unlock cmd."""
    from vds_bot.power_state import PowerFlowStage

    ui = MagicMock()
    mqtt = MagicMock()
    flow = PowerFlowManager(ui, mqtt)
    flow.stage = PowerFlowStage.UNLOCKING
    flow.pending_unlock_command_id = "cmd-unlock-existing"
    flow.unlock_attempts = 1

    flow.set_auto_launch_workspace(chat_id=12345)
    assert flow.auto_launch_workspace is True
    assert flow.stage == PowerFlowStage.UNLOCKING
    assert flow.pending_unlock_command_id == "cmd-unlock-existing"
    assert flow.unlock_attempts == 1
    mqtt.publish_system_action.assert_not_called()

    flow.set_auto_launch_game(game="gta5", vpn="incy", chat_id=12345)
    assert flow.auto_launch_game is True
    assert flow.target_game == "gta5"
    assert flow.stage == PowerFlowStage.UNLOCKING
    assert flow.pending_unlock_command_id == "cmd-unlock-existing"
    assert flow.unlock_attempts == 1
    mqtt.publish_system_action.assert_not_called()

def test_power_scheduler_tick_snapshot_protects_pending_structures():
    """Verify scheduler_tick iterates pending dicts safely and does not crash when modified concurrently."""
    from vds_bot.power_scheduler import PowerScheduler

    now = time.time()
    app = SimpleNamespace(
        state_lock=threading.Lock(),
        ui=MagicMock(),
        monitoring=SimpleNamespace(telemetry_age=MagicMock(return_value=1.0)),
        mqtt=SimpleNamespace(
            system_status="online",
            desktop_status="online",
            system_session="unlocked",
            health=MagicMock(),
        ),
        allowed_user_id=12345,
        user_led_state="off",
        last_auto_led_state="off",
        pending_screenshots={"s1": {"requested_at": now - 40.0, "chat_id": 12345}},
        pending_console_cmds={"c1": {"started_at": now - 70.0, "chat_id": 12345, "command": "dir"}},
        pending_telemetry_cmd_ids={"t1": "status"},
        pending_antigravity_cmd_ids={"a1": "switch"},
        pending_cmd_timestamps={"t1": now - 70.0, "a1": now - 70.0},
        pending_activity_chat_id=12345,
        pending_activity_requested_at=now - 20.0,
        pending_shutdown_cmd_id=None,
        scheduled_shutdown_ts=None,
    )
    PowerScheduler(app).scheduler_tick()

    assert "s1" not in app.pending_screenshots
    assert "c1" not in app.pending_console_cmds
    assert "t1" not in app.pending_telemetry_cmd_ids
    assert "a1" not in app.pending_antigravity_cmd_ids
    assert app.pending_activity_chat_id is None
    assert app.ui.send_message.call_count >= 2

def test_power_flow_handle_unlock_decision_when_pc_is_already_running():
    """Verify handle_unlock_decision with flow_unlock_no does not claim PC is starting when PC was already running."""
    from vds_bot.power_flow import PowerFlowManager, PowerFlowStage

    mock_ui = MagicMock()
    mock_ui.back_button.return_value = [{"text": "Назад", "callback_data": "menu"}]
    mock_mqtt = MagicMock()
    flow = PowerFlowManager(mock_ui, mock_mqtt)
    flow.stage = PowerFlowStage.WAITING_WORKSPACE_DECISION
    flow.message_id = 100

    flow.handle_unlock_decision("flow_unlock_no", chat_id=123, message_id=100)

    mock_ui.send_message.assert_called_once()
    sent_text = mock_ui.send_message.call_args[0][1]
    assert "ПК запускается" not in sent_text
    assert "Разблокировка Windows пропущена" in sent_text
    assert "Запуск сценария отменён" in sent_text
    assert flow.stage == PowerFlowStage.IDLE

def test_power_scheduler_pending_antigravity_timeout_notification():
    """Verify scheduler_tick evicts timed-out antigravity commands and sends notification with back button."""
    from vds_bot.bot import PcControlBotApp

    mock_ui = MagicMock()
    mock_ui.back_button.return_value = [{"text": "Назад", "callback_data": "antigravity_menu"}]
    mock_mqtt = MagicMock()
    mock_mqtt.mqtt_online = True
    mock_mqtt.system_status = "online"
    mock_mqtt.desktop_status = "online"
    app = PcControlBotApp.create_for_tests(
        ui=mock_ui,
        mqtt=mock_mqtt,
        power_flow=MagicMock(),
        monitoring=MagicMock(),
        physical_btn=MagicMock(),
        pending_antigravity_cmd_ids={
            "cmd-ag-stale": (123, 456, "switch")
        },
        pending_cmd_timestamps={
            "cmd-ag-stale": time.time() - 75.0
        },
    )

    with patch("vds_bot.power_scheduler.sync_auto_led"):
        app.scheduler.scheduler_tick()

    assert "cmd-ag-stale" not in app.pending_antigravity_cmd_ids
    assert "cmd-ag-stale" not in app.pending_cmd_timestamps
    app.ui.send_message.assert_called_once()
    sent_text = app.ui.send_message.call_args[0][1]
    assert "Таймаут: переключение профиля" in sent_text


def test_power_flow_workspace_timeout_cancels_runner_and_refreshes_ttl():
    from vds_bot.power_flow import PowerFlowManager, PowerFlowStage

    ui = MagicMock()
    mqtt = MagicMock()
    mqtt.system_status = "online"
    mqtt.system_session = "unlocked"
    flow = PowerFlowManager(ui, mqtt)
    cancelled_cb = MagicMock()
    flow.on_workspace_timeout_cb = cancelled_cb
    flow.on_workspace_start_cb = MagicMock()

    flow.stage = PowerFlowStage.UNLOCKING
    flow.chat_id = 123
    flow.message_id = 77
    flow.auto_launch_workspace = True
    flow.expires_at = time.time() - 10.0

    flow.on_unlock_success(123)
    assert flow.stage == PowerFlowStage.WORKSPACE_RUNNING
    assert flow.expires_at > time.time() + 100.0

    ws_id = flow.active_workspace_id
    assert flow.check_timeout(now=flow.expires_at + 1.0) is True
    cancelled_cb.assert_called_once()
    mqtt.publish_desktop_action.assert_called_with("cancel_workspace", {"workspace_id": ws_id})
    assert flow.stage == PowerFlowStage.IDLE


def test_power_flow_busy_ack_rolls_back_attempt_and_rejects_stale_unlock_click():
    from vds_bot.power_flow import PowerFlowManager, PowerFlowStage

    ui = MagicMock()
    mqtt = MagicMock()
    flow = PowerFlowManager(ui, mqtt)
    flow.stage = PowerFlowStage.UNLOCKING
    flow.chat_id = 123
    flow.pending_unlock_command_id = "cmd-busy"
    flow.unlock_attempts = 2

    flow.handle_ack({"id": "cmd-busy", "result": "busy", "data": "non-dict"})
    assert flow.unlock_attempts == 1
    assert flow.pending_unlock_command_id is None

    flow.stage = PowerFlowStage.WORKSPACE_RUNNING
    flow.handle_unlock_decision("flow_unlock_yes", 123)
    assert flow.stage == PowerFlowStage.WORKSPACE_RUNNING


def test_request_shutdown_skips_led_off_on_mqtt_failure_and_graceful_shutdown_ts():
    from vds_bot.bot import PcControlBotApp
    from vds_bot.health_engine import HealthEngine

    ui = MagicMock()
    mqtt = MagicMock()
    mqtt.mqtt_online = True
    mqtt.system_status = "online"
    mqtt.publish_system_action.return_value = None
    mqtt.health.evaluate_pc_state.return_value = MagicMock(state="LOCKED")

    app = PcControlBotApp.create_for_tests(
        ui=ui,
        mqtt=mqtt,
        power_flow=MagicMock(),
        physical_btn=MagicMock(),
        monitoring=MagicMock(telemetry_age=MagicMock(return_value=1.0)),
    )
    assert app.scheduler.request_shutdown(123, "manual") is False
    mqtt.publish_esp_action.assert_not_called()

    health = HealthEngine()
    health.set_graceful_shutdown(ts="bad-ts")
    assert health.graceful_shutdown_until > time.time()
    health.set_graceful_shutdown(ts=float("nan"))
    assert health.graceful_shutdown_until > time.time()


def test_scheduled_shutdown_cancelled_mid_tick_does_not_execute():
    from vds_bot.bot import PcControlBotApp
    from vds_bot.routers.power_router import route_power_callback

    now = time.time()
    ui = MagicMock()
    mqtt = MagicMock()
    mqtt.mqtt_online = True
    mqtt.system_status = "online"
    mqtt.desktop_status = "online"
    mqtt.system_session = "unlocked"
    mqtt.health.evaluate_pc_state.return_value = MagicMock(state="READY")

    app = PcControlBotApp.create_for_tests(
        ui=ui,
        mqtt=mqtt,
        power_flow=MagicMock(),
        physical_btn=MagicMock(),
        monitoring=MagicMock(telemetry_age=MagicMock(return_value=1.0)),
        scheduled_shutdown_ts=now - 5.0,
        last_schedule_attempt_at=0.0,
        pending_screenshots={"s1": {"chat_id": 123, "requested_at": now - 60.0}},
    )

    def cancel_during_ui_send(*args, **kwargs):
        route_power_callback(app, "shutdown_schedule_cancel", chat_id=123, message_id=10, callback_id="cb-cancel")
        return {"message_id": 10}

    ui.send_message.side_effect = cancel_during_ui_send
    app.scheduler.scheduler_tick(now=now)

    mqtt.publish_system_action.assert_not_called()
    mqtt.publish_desktop_action.assert_not_called()
    assert app.scheduled_shutdown_ts is None


def test_scheduled_shutdown_rescheduled_mid_tick_is_not_clobbered():
    from vds_bot.bot import PcControlBotApp

    now = time.time()
    new_target = now + 3600.0
    ui = MagicMock()
    mqtt = MagicMock()
    mqtt.mqtt_online = True
    mqtt.system_status = "online"
    mqtt.desktop_status = "online"
    mqtt.system_session = "unlocked"

    def reschedule_on_eval(*args, **kwargs):
        app.scheduler.set_shutdown_schedule(123, new_target)
        return MagicMock(state="SHUTDOWN_OBSERVED")

    mqtt.health.evaluate_pc_state.side_effect = reschedule_on_eval

    app = PcControlBotApp.create_for_tests(
        ui=ui,
        mqtt=mqtt,
        power_flow=MagicMock(),
        physical_btn=MagicMock(),
        monitoring=MagicMock(telemetry_age=MagicMock(return_value=1.0)),
        scheduled_shutdown_ts=now - 5.0,
        last_schedule_attempt_at=0.0,
    )
    app.save_state = MagicMock(return_value=True)

    app.scheduler.scheduler_tick(now=now)

    mqtt.publish_system_action.assert_not_called()
    mqtt.publish_desktop_action.assert_not_called()
    assert app.scheduled_shutdown_ts == new_target


def test_set_shutdown_schedule_rolls_back_when_save_state_fails():
    from vds_bot.bot import PcControlBotApp
    from vds_bot.routers.power_router import route_power_callback

    ui = MagicMock()
    old_target = time.time() + 1800.0
    new_target = time.time() + 3600.0
    app = PcControlBotApp.create_for_tests(
        ui=ui,
        mqtt=MagicMock(),
        power_flow=MagicMock(),
        physical_btn=MagicMock(),
        monitoring=MagicMock(),
        allowed_user_id=123,
        scheduled_shutdown_ts=old_target,
    )
    app.save_state = MagicMock(return_value=False)
    seq_before = getattr(app, "_scheduled_shutdown_seq", 0)

    ok = app.scheduler.set_shutdown_schedule(123, new_target, message_id=10)
    assert ok is False
    assert app.scheduled_shutdown_ts == old_target
    assert app._scheduled_shutdown_seq > seq_before
    assert "state.json" in ui.send_message.call_args[0][1]

    ui.reset_mock()
    handled = route_power_callback(
        app,
        f"shutdown_schedule_confirm:{int(new_target)}",
        chat_id=123,
        message_id=11,
        callback_id="cb-fail",
    )
    assert handled is True
    assert app.scheduled_shutdown_ts == old_target
    ui.answer_callback.assert_called_once_with("cb-fail", "Не удалось установить таймер", alert=True)


def test_shutdown_schedule_cancel_warns_when_save_state_fails():
    from vds_bot.bot import PcControlBotApp
    from vds_bot.routers.power_router import route_power_callback

    ui = MagicMock()
    app = PcControlBotApp.create_for_tests(
        ui=ui,
        mqtt=MagicMock(),
        power_flow=MagicMock(),
        physical_btn=MagicMock(),
        monitoring=MagicMock(),
        allowed_user_id=123,
        scheduled_shutdown_ts=time.time() + 3600.0,
    )
    app.save_state = MagicMock(return_value=False)

    handled = route_power_callback(
        app,
        "shutdown_schedule_cancel",
        chat_id=123,
        message_id=12,
        callback_id="cb-cancel-fail",
    )
    assert handled is True
    assert app.scheduled_shutdown_ts is None
    ui.answer_callback.assert_called_once_with(
        "cb-cancel-fail",
        "Таймер отменён, но state.json не сохранился",
        alert=True,
    )
    msg_text = ui.send_message.call_args[0][1]
    assert "state.json" in msg_text
    assert "перезапуска" in msg_text
