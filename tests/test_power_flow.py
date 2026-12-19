"""Domain tests for PowerFlowManager state machine, persistence, and unlock/reboot orchestration."""

import json
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import vds_bot.power_flow as power_flow_mod
from vds_bot.bot import PcControlBotApp
from vds_bot.power_flow import PowerFlowManager, PowerFlowStage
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


def test_power_flow_check_timeout_expires_waiting_workspace_decision():
    ui = MagicMock()
    ui.templates.back_button.side_effect = lambda target: {"inline_keyboard": [[{"text": "Back", "callback_data": target}]]}
    flow = PowerFlowManager(telegram_ui=ui, mqtt_gateway=MagicMock())
    flow.stage = PowerFlowStage.WAITING_WORKSPACE_DECISION
    flow.chat_id = 123
    flow.expires_at = time.time() - 100
    assert flow.check_timeout(now=time.time()) is True
    assert flow.stage == PowerFlowStage.IDLE


def test_reboot_waits_for_login_or_observed_disconnect(tmp_path, monkeypatch):
    monkeypatch.setattr(power_flow_mod, "FLOW_STATE_PATH", tmp_path / "flow.json")
    clock = [100.0]
    monkeypatch.setattr(power_flow_mod.time, "time", lambda: clock[0])
    mqtt = MagicMock(system_status="online")
    mqtt.health.components = {"windows_system": MagicMock(boot_id="boot-1")}
    flow = PowerFlowManager(MagicMock(), mqtt)
    flow.start_reboot_flow(123, unlock=False)

    # Elapsed >= 25s alone on the same boot_id without offline must NOT confirm reboot
    clock[0] = 130.0
    flow.on_system_session_update("locked", 123)
    assert flow.stage == PowerFlowStage.REBOOTING

    # Observed boot_id change or offline signal confirms reboot
    mqtt.health.components["windows_system"].boot_id = "boot-2"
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
    flow.update_launch_card(force=False)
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
    flow.stage = PowerFlowStage.UNLOCKING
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


def test_power_flow_concurrent_check_and_trigger_unlock_dispatches_once():
    mock_ui = MagicMock()
    mock_mqtt = MagicMock()
    mock_mqtt.system_status = "online"
    mock_mqtt.system_session = "locked"

    def _slow_publish(action, command_id=None, timeout=30):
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


def test_power_transitions_helpers():
    from vds_bot.power_transitions import (
        decide_powering_on_session,
        decide_unlocking_session,
        is_stale_graceful_shutdown,
        parse_graceful_shutdown_ts,
    )

    assert decide_powering_on_session(
        "unlocked", auto_launch_workspace=True, auto_launch_game=False, selecting_mode=False
    ) == ("unlock_success", False)
    assert decide_powering_on_session(
        "unlocked", auto_launch_workspace=False, auto_launch_game=False, selecting_mode=False
    ) == ("unlock_success_manual", False)
    assert decide_powering_on_session(
        "unlocked", auto_launch_workspace=False, auto_launch_game=False, selecting_mode=True
    ) == (None, True)

    assert decide_unlocking_session("unlocked", pending_unlock_command_id="x", unlock_attempts=2) == (
        "unlock_success", False
    )
    assert decide_unlocking_session("login_screen", pending_unlock_command_id=None, unlock_attempts=1) == (
        "check_unlock", False
    )
    assert decide_unlocking_session("locked", pending_unlock_command_id=None, unlock_attempts=2) == (
        "unlock_fail", False
    )
    assert decide_unlocking_session("no_console", pending_unlock_command_id=None, unlock_attempts=0) == (
        None, True
    )

    assert parse_graceful_shutdown_ts("123.5") == 123.5
    assert parse_graceful_shutdown_ts(True) is None
    assert parse_graceful_shutdown_ts(float("nan")) is None
    assert is_stale_graceful_shutdown(90.0, 100.0) is True
    assert is_stale_graceful_shutdown(97.0, 100.0) is False


def test_fast_reboot_rejection_before_answer_callback_is_not_lost_or_overwritten(tmp_path, monkeypatch):
    from vds_bot.bot import PcControlBotApp
    from vds_bot.routers.power_router import route_power_callback

    monkeypatch.setattr(power_flow_mod, "FLOW_STATE_PATH", tmp_path / "flow.json")
    ui = MagicMock()
    ui.templates.back_button.side_effect = lambda target: [{"text": "Назад", "callback_data": target}]
    mqtt = MagicMock(system_status="online", desktop_status="online", system_session="unlocked")
    mqtt.health.components = {"windows_system": MagicMock(boot_id="boot-1")}
    mqtt.generate_command_id.return_value = "sys-fast-reject"
    app = PcControlBotApp.create_for_tests(ui=ui, mqtt=mqtt, allowed_user_id=123)
    app.power_flow = PowerFlowManager(ui, mqtt)

    def immediate_reject(action, args=None, command_id=None, timeout=30):
        app.power_flow.handle_ack({"id": command_id, "result": "failed", "data": {"error": "Restart vetoed"}})
        return command_id

    mqtt.publish_system_action.side_effect = immediate_reject

    assert route_power_callback(app, "reboot_confirm", 123, 55, "cb-fast")
    assert app.power_flow.stage == PowerFlowStage.IDLE
    sent_texts = [call.args[1] for call in ui.send_message.call_args_list]
    assert len(sent_texts) == 1
    assert "Перезагрузка отклонена" in sent_texts[0]
    assert "Перезагружаю ПК" not in sent_texts[0]


def test_unlock_dispatch_uses_45s_timeout_and_timeout_triggers_second_attempt(tmp_path, monkeypatch):
    monkeypatch.setattr(power_flow_mod, "FLOW_STATE_PATH", tmp_path / "flow.json")
    ui = MagicMock()
    ui.templates.back_button.side_effect = lambda target: [{"text": "Назад", "callback_data": target}]
    mqtt = MagicMock(system_status="online", system_session="locked")
    dispatched = []
    mqtt.publish_system_action.side_effect = lambda action, **kw: dispatched.append((action, kw)) or kw["command_id"]
    flow = PowerFlowManager(ui, mqtt)
    flow.stage = PowerFlowStage.UNLOCKING
    flow.chat_id = 123

    flow.check_and_trigger_unlock(123)
    assert len(dispatched) == 1
    assert dispatched[0][0] == "unlock"
    assert dispatched[0][1]["timeout"] == 45
    first_cmd_id = dispatched[0][1]["command_id"]

    # First timeout should trigger attempt 2 instead of immediate failure
    flow.handle_unlock_timeout(first_cmd_id, 123)
    assert len(dispatched) == 2
    assert flow.unlock_attempts == 2
    assert flow.stage == PowerFlowStage.UNLOCKING

    # Second timeout exhausts MAX_UNLOCK_ATTEMPTS and fails the flow
    second_cmd_id = dispatched[1][1]["command_id"]
    flow.handle_unlock_timeout(second_cmd_id, 123)
    assert flow.stage == PowerFlowStage.UNLOCK_FAILED


def test_cancel_workspace_warns_when_mqtt_publish_fails(tmp_path, monkeypatch):
    monkeypatch.setattr(power_flow_mod, "FLOW_STATE_PATH", tmp_path / "flow.json")
    ui = MagicMock()
    ui.templates.back_button.side_effect = lambda target: [{"text": "Назад", "callback_data": target}]
    mqtt = MagicMock()
    mqtt.publish_desktop_action.return_value = None
    flow = PowerFlowManager(ui, mqtt)
    flow.stage = PowerFlowStage.WORKSPACE_RUNNING
    flow.active_workspace_id = "ws-999"
    flow.message_id = 77

    flow.cancel_workspace(123)
    assert flow.workspace_cancelled is True
    sent_text = ui.send_message.call_args.args[1]
    assert "не доставлена" in sent_text.lower()


def test_reboot_flow_ignores_mqtt_disconnect_and_same_boot_id(tmp_path, monkeypatch):
    monkeypatch.setattr(power_flow_mod, "FLOW_STATE_PATH", tmp_path / "flow.json")
    ui = MagicMock()
    mqtt = MagicMock()
    mqtt.mqtt_online = False
    mqtt.health.get_status.return_value = "offline"
    mqtt.health.components = {"windows_system": MagicMock(boot_id="boot-A")}

    flow = PowerFlowManager(ui, mqtt)
    flow.stage = PowerFlowStage.REBOOTING
    flow.chat_id = 123
    flow.message_id = 55
    flow.reboot_started_at = time.time() - 5.0
    flow.reboot_initial_boot_id = "boot-A"
    flow.reboot_offline_detected = False

    # MQTT broker offline signal must NOT flip reboot_offline_detected
    mqtt.system_status = "unknown"
    flow.on_system_session_update("unknown", 123)
    assert flow.reboot_offline_detected is False
    assert flow.stage == PowerFlowStage.REBOOTING

    # Broker recovers with same boot_id (VDS reconnect without actual Windows reboot)
    mqtt.mqtt_online = True
    mqtt.system_status = "online"
    mqtt.health.get_status.return_value = "online"
    flow.on_system_session_update("unlocked", 123)
    assert flow.stage == PowerFlowStage.REBOOTING

    # Actual reboot with new boot_id confirms reboot
    mqtt.health.components = {"windows_system": MagicMock(boot_id="boot-B")}
    flow.on_system_session_update("unlocked", 123)
    assert flow.stage == PowerFlowStage.IDLE


def test_waiting_workspace_decision_expires_on_check_timeout_and_allows_power_on(tmp_path, monkeypatch):
    monkeypatch.setattr(power_flow_mod, "FLOW_STATE_PATH", tmp_path / "flow.json")
    ui = MagicMock()
    ui.templates.back_button.side_effect = lambda target: {"inline_keyboard": [[{"text": "Back", "callback_data": target}]]}
    mqtt = MagicMock(esp_status="online")
    mqtt.publish_esp_action.return_value = "esp-1"

    flow = PowerFlowManager(ui, mqtt)
    flow.stage = PowerFlowStage.WAITING_WORKSPACE_DECISION
    flow.flow_id = "flow-dec-1"
    flow.chat_id = 123
    flow.message_id = 44
    now = time.time()
    flow.expires_at = now - 5.0

    assert flow.check_timeout(now=now) is True
    assert flow.stage == PowerFlowStage.IDLE

    # Even if check_timeout hasn't run yet, expired WAITING_WORKSPACE_DECISION must not block start_power_on
    flow.stage = PowerFlowStage.WAITING_WORKSPACE_DECISION
    flow.expires_at = now - 5.0
    flow.start_power_on(123, message_id=45)
    assert flow.stage == PowerFlowStage.POWERING_ON


def test_cancel_workspace_reports_not_delivered_when_workspace_id_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(power_flow_mod, "FLOW_STATE_PATH", tmp_path / "flow.json")
    ui = MagicMock()
    ui.templates.back_button.side_effect = lambda target: {"inline_keyboard": []}
    mqtt = MagicMock()
    flow = PowerFlowManager(ui, mqtt)
    flow.stage = PowerFlowStage.WORKSPACE_RUNNING
    flow.active_workspace_id = None
    flow.message_id = 88

    flow.cancel_workspace(123)
    sent_text = ui.send_message.call_args.args[1]
    assert "не доставлена" in sent_text.lower()
    mqtt.publish_desktop_action.assert_not_called()


def test_reset_flow_respects_expected_workspace_id_guard(tmp_path, monkeypatch):
    monkeypatch.setattr(power_flow_mod, "FLOW_STATE_PATH", tmp_path / "flow.json")
    flow = PowerFlowManager(MagicMock(), MagicMock())
    flow.stage = PowerFlowStage.WORKSPACE_RUNNING
    flow.active_workspace_id = "ws-new"

    assert flow.reset_flow(expected_workspace_id="ws-old") is False
    assert flow.stage == PowerFlowStage.WORKSPACE_RUNNING
    assert flow.active_workspace_id == "ws-new"

    assert flow.reset_flow(expected_workspace_id="ws-new") is True
    assert flow.stage == PowerFlowStage.IDLE
