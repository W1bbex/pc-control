"""Domain tests for PowerFlowManager state machine, persistence, and unlock/reboot orchestration."""

import json
import threading
import time
from pathlib import Path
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


def test_reset_flow_serializes_with_save_state_under_save_lock(tmp_path, monkeypatch):
    import vds_bot.power_flow as pf_mod

    flow_path = tmp_path / "flow_state.json"
    monkeypatch.setattr(pf_mod, "FLOW_STATE_PATH", flow_path)

    flow = PowerFlowManager(MagicMock(), MagicMock())
    flow.stage = PowerFlowStage.UNLOCKING
    flow.flow_id = "f-race"
    flow.expires_at = time.time() + 120

    write_started = threading.Event()
    allow_write_finish = threading.Event()
    real_save = pf_mod.save_persisted_flow_state

    def slow_save(data, path):
        write_started.set()
        assert allow_write_finish.wait(timeout=3)
        return real_save(data, path)

    monkeypatch.setattr(pf_mod, "save_persisted_flow_state", slow_save)
    t_save = threading.Thread(target=flow.save_state)
    t_save.start()
    assert write_started.wait(timeout=2)

    reset_done = threading.Event()

    def run_reset():
        flow.reset_flow()
        reset_done.set()

    t_reset = threading.Thread(target=run_reset)
    t_reset.start()
    time.sleep(0.05)
    assert not reset_done.is_set()

    allow_write_finish.set()
    t_save.join(timeout=3)
    t_reset.join(timeout=3)
    assert reset_done.is_set()
    assert not flow_path.exists()
    assert flow.stage == PowerFlowStage.IDLE


def test_on_unlock_transitions_reject_idle_and_running_and_persist_headless_recovery(tmp_path, monkeypatch):
    import vds_bot.power_flow as pf_mod

    flow_path = tmp_path / "flow_state.json"
    flow_path.write_text(
        f'{{"stage": "UNLOCKING", "flow_id": "f1", "chat_id": null, "message_id": null, "expires_at": {time.time() + 300}}}',
        encoding="utf-8",
    )
    monkeypatch.setattr(pf_mod, "FLOW_STATE_PATH", flow_path)

    flow = PowerFlowManager(MagicMock(), MagicMock())
    assert flow.stage == PowerFlowStage.UNLOCK_FAILED
    assert '"UNLOCK_FAILED"' in flow_path.read_text(encoding="utf-8")

    flow.reset_flow()
    flow.on_unlock_success(123)
    assert flow.stage == PowerFlowStage.IDLE
    flow.on_unlock_failed(123, "stale")
    assert flow.stage == PowerFlowStage.IDLE

    flow.stage = PowerFlowStage.WORKSPACE_RUNNING
    flow.on_unlock_failed(123, "late timeout")
    assert flow.stage == PowerFlowStage.WORKSPACE_RUNNING


def test_start_power_on_guards_message_id_stage_and_resets_stale_fields(tmp_path, monkeypatch):
    import vds_bot.power_flow as pf_mod

    flow_path = tmp_path / "flow_state.json"
    monkeypatch.setattr(pf_mod, "FLOW_STATE_PATH", flow_path)

    ui = MagicMock()
    mqtt = MagicMock(esp_status="offline", system_status="offline", system_session="unknown")
    mqtt.health.evaluate_pc_state.return_value = SimpleNamespace(state="OFFLINE", label="Выключен")
    flow = PowerFlowManager(ui, mqtt)

    # Rejection by _request_power_on must NOT overwrite self.message_id
    flow.message_id = 111
    flow.start_power_on(123, message_id=999)
    assert flow.message_id == 111

    # WORKSPACE_RUNNING / WAITING_WORKSPACE_DECISION must be rejected
    mqtt.esp_status = "online"
    mqtt.publish_esp_action.return_value = "esp-1"
    for blocked in (PowerFlowStage.WORKSPACE_RUNNING, PowerFlowStage.WAITING_WORKSPACE_DECISION):
        flow.stage = blocked
        flow.start_power_on(123, message_id=555)
        mqtt.publish_esp_action.assert_not_called()

    # Successful start resets stale reboot/workspace fields and still saves if LED prefs fail
    flow.stage = PowerFlowStage.IDLE
    flow.reboot_with_unlock = True
    flow.reboot_started_at = 1234.0
    flow.reboot_offline_detected = True
    flow.active_workspace_id = "ws-old"
    flow.workspace_card_msg_id = 777
    flow.get_user_led_prefs = MagicMock(side_effect=RuntimeError("prefs broken"))

    flow.start_power_on(123, message_id=555)
    assert flow.stage == PowerFlowStage.POWERING_ON
    assert flow.reboot_with_unlock is False
    assert flow.reboot_started_at == 0.0
    assert flow.reboot_offline_detected is False
    assert flow.active_workspace_id is None
    assert flow.workspace_card_msg_id is None
    assert flow_path.exists()

