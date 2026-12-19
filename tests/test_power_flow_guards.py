"""Domain tests for PowerFlowManager state persistence, save_lock, and transition guards."""

"""Domain tests for PowerFlowManager state machine, persistence, and unlock/reboot orchestration."""

import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from vds_bot.power_flow import PowerFlowManager, PowerFlowStage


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
    mock_ui.templates.back_button.return_value = [{"text": "Назад", "callback_data": "menu"}]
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


def test_reboot_flow_survives_graceful_shutdown_and_completes_on_new_boot(tmp_path, monkeypatch):
    """Verify reboot -> live graceful_shutdown -> new boot heartbeat completes unlock + workspace chain."""
    import json

    import vds_bot.power_flow as pf_mod
    from vds_bot.bot import PcControlBotApp
    from vds_bot.health_engine import HealthEngine
    from vds_bot.mqtt_dispatcher import MqttDispatcher
    from vds_bot.mqtt_gateway import TOPIC_SYSTEM_STATUS, MqttGateway
    from vds_bot.routers.power_router import route_power_callback

    flow_path = tmp_path / "flow_state.json"
    monkeypatch.setattr(pf_mod, "FLOW_STATE_PATH", flow_path)
    monkeypatch.setattr("vds_bot.power_state.FLOW_STATE_PATH", flow_path)

    ui = MagicMock()
    ui.templates.back_button.return_value = [{"text": "Назад", "callback_data": "menu"}]
    ui.send_message.return_value = {"message_id": 888}

    gateway = MqttGateway.__new__(MqttGateway)
    gateway.health = HealthEngine()
    gateway.health.update("mqtt_broker", "online")
    gateway.health.update("windows_system", "online", boot_id="boot-1", ts=time.time())
    gateway.health.update("windows_session", "unlocked", boot_id="boot-1", ts=time.time())
    gateway.publish_system_action = MagicMock(side_effect=["cmd-restart-1", "cmd-unlock-1"])
    gateway.publish_esp_action = MagicMock(return_value="esp-1")

    emitted_events = []
    gateway._emit = lambda ev, data: emitted_events.append((ev, data))
    gateway._emit_health_state = lambda: None

    flow = PowerFlowManager(ui, gateway)
    app = PcControlBotApp.create_for_tests(
        ui=ui,
        mqtt=gateway,
        power_flow=flow,
        allowed_user_id=12345,
    )
    ws_started = MagicMock()
    flow.on_workspace_start_cb = ws_started
    app.scheduler = MagicMock()
    dispatcher = MqttDispatcher(app)

    assert route_power_callback(app, "reboot_unlock:incy", chat_id=12345, message_id=888, callback_id="cb-r")
    assert flow.stage == PowerFlowStage.REBOOTING
    assert flow.target_workspace_vpn == "incy"

    now = time.time()
    shutdown_msg = SimpleNamespace(
        topic=TOPIC_SYSTEM_STATUS,
        payload=json.dumps({
            "state": "offline",
            "session": "unknown",
            "event": "graceful_shutdown",
            "reason": "windows_shutdown",
            "boot_id": "boot-1",
            "ts": now + 1.0,
        }).encode("utf-8"),
        retain=False,
    )
    gateway._on_message(None, None, shutdown_msg)
    assert emitted_events[-1][0] == "graceful_shutdown"
    dispatcher.on_mqtt_event(*emitted_events[-1])

    assert flow.stage == PowerFlowStage.REBOOTING
    assert flow.reboot_offline_detected is True
    assert flow.target_workspace_vpn == "incy"

    # Simulate new Windows boot reporting login_screen on new boot_id
    gateway.health.update("windows_system", "online", boot_id="boot-2", ts=now + 10.0)
    gateway.health.update("windows_session", "login_screen", boot_id="boot-2", ts=now + 10.0)
    dispatcher.on_mqtt_event("system_status", {"system_status": "online", "session": "login_screen"})

    assert flow.stage == PowerFlowStage.UNLOCKING
    unlock_cmd = flow.pending_unlock_command_id
    assert unlock_cmd
    gateway.publish_system_action.assert_called_with("unlock", timeout=45, command_id=unlock_cmd)

    # Unlock finishes and launches pre-selected workspace VPN
    gateway.health.update("windows_session", "unlocked", boot_id="boot-2", ts=now + 14.0)
    dispatcher.on_mqtt_event("system_status", {"system_status": "online", "session": "unlocked"})
    assert flow.stage == PowerFlowStage.WORKSPACE_RUNNING
    ws_started.assert_called_once()
    assert ws_started.call_args.kwargs.get("vpn") == "incy"


def test_retained_and_stale_graceful_shutdown_do_not_reset_newer_flows(tmp_path, monkeypatch):
    """Verify retained replays and older timestamps do not clobber newer flows or pending shutdowns."""
    import json

    import vds_bot.power_flow as pf_mod
    from vds_bot.bot import PcControlBotApp
    from vds_bot.health_engine import HealthEngine
    from vds_bot.mqtt_dispatcher import MqttDispatcher
    from vds_bot.mqtt_gateway import TOPIC_DESKTOP_STATUS, MqttGateway

    flow_path = tmp_path / "flow_state.json"
    monkeypatch.setattr(pf_mod, "FLOW_STATE_PATH", flow_path)
    monkeypatch.setattr("vds_bot.power_state.FLOW_STATE_PATH", flow_path)

    ui = MagicMock()
    ui.templates.back_button.return_value = [{"text": "Назад", "callback_data": "menu"}]
    gateway = MqttGateway.__new__(MqttGateway)
    gateway.health = HealthEngine()
    gateway.health.update("mqtt_broker", "online")
    events = []
    gateway._emit = lambda ev, data: events.append((ev, data))
    gateway._emit_health_state = lambda: None

    flow = PowerFlowManager(ui, gateway)
    now = time.time()
    flow.stage = PowerFlowStage.UNLOCKING
    flow.flow_id = "new-flow"
    flow.created_at = now
    flow.expires_at = now + 300.0
    flow.chat_id = 12345

    from vds_bot.bot_state import ShutdownState

    app = PcControlBotApp.create_for_tests(
        ui=ui,
        mqtt=gateway,
        power_flow=flow,
        allowed_user_id=12345,
        shutdown=ShutdownState(pending_cmd_id="shut-new", pending_started_at=now),
    )
    app.scheduler = MagicMock()
    dispatcher = MqttDispatcher(app)

    # 1. Retained graceful_shutdown replay from desktop status must be ignored by dispatcher
    retained_msg = SimpleNamespace(
        topic=TOPIC_DESKTOP_STATUS,
        payload=json.dumps({
            "state": "offline",
            "event": "graceful_shutdown",
            "ts": now + 1.0,
        }).encode("utf-8"),
        retain=True,
    )
    gateway._on_message(None, None, retained_msg)
    assert events[-1][1]["_retained"] is True
    dispatcher.on_mqtt_event(*events[-1])
    assert flow.stage == PowerFlowStage.UNLOCKING
    app.scheduler.clear_pending_shutdown.assert_not_called()

    # 2. Live non-retained replay carrying a timestamp older than the current flow must not reset it
    dispatcher.on_mqtt_event("graceful_shutdown", {"event": "graceful_shutdown", "ts": now - 60.0, "_retained": False})
    assert flow.stage == PowerFlowStage.UNLOCKING
    app.scheduler.clear_pending_shutdown.assert_not_called()

    # 3. Failed restart ACK cleanly cancels REBOOTING flow instead of hanging until timeout
    flow.start_reboot_flow(12345, message_id=99, unlock=True, reboot_cmd_id="cmd-rst-fail")
    flow.handle_ack({"id": "cmd-rst-fail", "result": "failed", "data": {"exit_code": 5, "error": "Access denied"}})
    assert flow.stage == PowerFlowStage.IDLE
    assert "Перезагрузка отклонена" in ui.send_message.call_args[0][1]


def test_start_power_on_allows_unreachable_when_esp_online(tmp_path, monkeypatch):
    import vds_bot.power_flow as pf_mod

    monkeypatch.setattr(pf_mod, "FLOW_STATE_PATH", tmp_path / "flow_state.json")

    ui = MagicMock()
    mqtt = MagicMock(esp_status="online", system_status="offline", desktop_status="offline", system_session="unknown")
    mqtt.health.evaluate_pc_state.return_value = SimpleNamespace(
        state="UNREACHABLE",
        session_status="unknown",
        system_status="offline",
        label="Связь потеряна",
    )
    mqtt.publish_esp_action.return_value = "esp-cmd-1"

    flow = PowerFlowManager(ui, mqtt)
    flow.start_power_on(12345, message_id=55)

    assert flow.stage == PowerFlowStage.POWERING_ON
    assert mqtt.publish_esp_action.call_args_list[0].args == ("PRESS",)


def test_power_flow_state_round_trip_preserves_all_persisted_fields():
    import json

    from vds_bot.power_state import PERSISTED_FLOW_FIELD_NAMES, PowerFlowState

    state = PowerFlowState(
        flow_id="flow-42",
        chat_id=987654,
        stage=PowerFlowStage.REBOOTING,
        message_id=321,
        created_at=1000.5,
        expires_at=1300.5,
        unlock_attempts=2,
        active_workspace_id="ws-99",
        workspace_card_msg_id=654,
        workspace_cancelled=True,
        auto_launch_workspace=True,
        auto_launch_game=True,
        target_game="cs2",
        target_game_vpn="vless",
        target_workspace_vpn="incy",
        reboot_with_unlock=True,
        reboot_started_at=1010.25,
        reboot_offline_detected=True,
        reboot_cmd_id="sys-rst-1",
        reboot_initial_boot_id="boot-abc",
    )

    payload = json.loads(json.dumps(state.to_dict()))
    assert tuple(payload.keys()) == PERSISTED_FLOW_FIELD_NAMES

    restored = PowerFlowState.from_dict(payload)
    assert isinstance(restored.stage, PowerFlowStage)
    assert str(restored.stage) == "REBOOTING"
    for field_name in PERSISTED_FLOW_FIELD_NAMES:
        assert getattr(restored, field_name) == getattr(state, field_name)


def test_load_persisted_flow_state_rejects_non_dict_json_and_distinguishes_statuses(tmp_path):
    import pytest

    from vds_bot.power_state import (
        PowerFlowState,
        load_persisted_flow_state,
        load_persisted_flow_state_result,
    )

    missing_path = tmp_path / "missing.json"
    missing_res = load_persisted_flow_state_result(missing_path)
    assert missing_res.status == "missing"
    assert missing_res.data is None
    assert load_persisted_flow_state(missing_path) is None

    for raw in ('[]', '"hello"', '123', 'true', 'null', '{bad json'):
        bad_file = tmp_path / "flow.json"
        bad_file.write_text(raw, encoding="utf-8")
        res = load_persisted_flow_state_result(bad_file)
        assert res.status == "corrupt", f"Expected corrupt for {raw!r}, got {res}"
        assert res.data is None
        assert res.error
        assert load_persisted_flow_state(bad_file) is None

    locked_file = tmp_path / "locked.json"
    locked_file.write_text('{"stage": "IDLE"}', encoding="utf-8")
    with patch.object(Path, "read_text", side_effect=PermissionError("access denied")):
        err_res = load_persisted_flow_state_result(locked_file)
        assert err_res.status == "read_error"
        assert err_res.data is None
        assert "access denied" in (err_res.error or "")

    with pytest.raises(ValueError, match="Expected dict"):
        PowerFlowState.from_dict(["not", "a", "dict"])  # type: ignore[arg-type]


def test_power_flow_state_from_dict_rejects_string_booleans_and_unknown_stage():
    import pytest

    from vds_bot.power_state import PowerFlowState

    for bool_field in (
        "workspace_cancelled",
        "auto_launch_workspace",
        "auto_launch_game",
        "reboot_with_unlock",
        "reboot_offline_detected",
    ):
        for bad_val in ("false", "0", "no"):
            with pytest.raises(ValueError, match=bool_field):
                PowerFlowState.from_dict({"stage": "IDLE", bool_field: bad_val})

    with pytest.raises(ValueError, match="stage"):
        PowerFlowState.from_dict({"stage": "LEGACY_UNKNOWN_STAGE"})


def test_power_flow_load_state_deletes_corrupt_file_but_preserves_on_read_error(tmp_path, monkeypatch):
    import vds_bot.power_flow as pf_mod

    flow_path = tmp_path / "flow_state.json"
    monkeypatch.setattr(pf_mod, "FLOW_STATE_PATH", flow_path)
    monkeypatch.setattr("vds_bot.power_state.FLOW_STATE_PATH", flow_path)

    # 1. Valid non-dict JSON -> corrupt -> reset and unlink file
    flow_path.write_text('["bad"]', encoding="utf-8")
    flow = PowerFlowManager(MagicMock(), MagicMock())
    assert flow.stage == PowerFlowStage.IDLE
    assert not flow_path.exists()

    # 2. Unknown FSM stage -> ValueError in from_dict -> reset and unlink file
    flow_path.write_text(
        f'{{"stage": "LEGACY_STAGE", "expires_at": {time.time() + 300}}}',
        encoding="utf-8",
    )
    flow2 = PowerFlowManager(MagicMock(), MagicMock())
    assert flow2.stage == PowerFlowStage.IDLE
    assert not flow_path.exists()

    # 3. Transient OSError during read -> stays IDLE WITHOUT deleting persisted file
    flow_path.write_text(
        f'{{"stage": "POWERING_ON", "expires_at": {time.time() + 300}}}',
        encoding="utf-8",
    )
    with patch.object(Path, "read_text", side_effect=PermissionError("busy")):
        flow3 = PowerFlowManager(MagicMock(), MagicMock())
    assert flow3.stage == PowerFlowStage.IDLE
    assert flow_path.exists()

def test_timeout_does_not_edit_reused_card():
    mqtt, ui = MagicMock(), MagicMock()
    flow = PowerFlowManager(ui, mqtt)
    flow.start_direct_setup(123, 10)
    mqtt.publish_desktop_action.side_effect = lambda *_: flow.start_reboot_flow(123, 10, send_card=False)
    assert flow.check_timeout(now=flow.expires_at + 1)
    assert flow.stage == PowerFlowStage.REBOOTING
    ui.send_message.assert_not_called()

def test_timeout_delivery_guard_expires_on_next_generation():
    ui = MagicMock()
    flow = PowerFlowManager(ui, MagicMock())
    flow.start_direct_setup(123, 10)
    assert flow.check_timeout(now=flow.expires_at + 1)
    guard = ui.send_message.call_args.kwargs["guard"]
    assert guard()
    flow.start_reboot_flow(123, 10, send_card=False)
    assert flow.start_direct_setup(123, 10) is None
    assert flow.stage == PowerFlowStage.REBOOTING
    assert not guard()
    flow.reset_flow()
    assert not guard()
