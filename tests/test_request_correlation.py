"""Exercise synchronous transport replies against real gateway and UI handlers."""

import json
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from vds_bot.bot import PcControlBotApp
from vds_bot.mqtt_gateway import MqttGateway
from vds_bot.physical_button import PhysicalButtonManager
from vds_bot.power_flow import PowerFlowManager, PowerFlowStage
from vds_bot.routers.antigravity_router import (
    export_antigravity_accounts,
    heal_antigravity,
    open_antigravity_menu,
    restart_antigravity_ide,
    switch_antigravity_account,
)
from vds_bot.routers.monitoring_router import route_monitoring_callback


@pytest.fixture
def app():
    ui = MagicMock()
    ui.send_message.return_value = {"message_id": 555}
    ui.templates.back_button.return_value = [{"text": "Назад", "callback_data": "menu"}]
    mqtt = MqttGateway("offline", "offline")
    mqtt.mqtt_online = True
    now = time.time()
    mqtt.health.update("windows_system", "online", ts=now)
    mqtt.health.update("windows_desktop", "online", ts=now)
    mqtt.health.evaluate_pc_state = MagicMock(return_value=SimpleNamespace(state="ONLINE"))
    app = PcControlBotApp.create_for_tests(
        allowed_user_id=123,
        ui=ui,
        mqtt=mqtt,
        power_flow=MagicMock(),
        physical_btn=MagicMock(),
        monitoring=MagicMock(),
        executor=SimpleNamespace(submit=lambda fn, *args: fn(*args)),
    )
    app.save_state = MagicMock()
    app._main_menu_markup = MagicMock(return_value={})
    app._power_menu_markup = MagicMock(return_value={})
    return app


def reply_from_publish(app, result="executed"):
    def publish(topic, payload, qos=1):
        if not payload.startswith("{"):
            return True
        request = json.loads(payload)
        ack = {"id": request["id"], "result": result, "host": "offline", "timestamp": 1000}
        if request["action"] in {"cmd", "powershell"}:
            ack["data"] = {"exit_code": 0, "stdout": "offline reply", "stderr": ""}
        app.mqtt._handle_ack(ack)
        app.mqtt_dispatcher.on_mqtt_event("ack", ack)
        return True
    return publish


@pytest.mark.parametrize("target", ["desktop", "system"])
def test_console_fast_real_ack_is_delivered_once(app, target):
    app.mqtt.publish = reply_from_publish(app)
    app.console.handle_console_ack = MagicMock()
    app.console.execute_console_command(123, "echo offline", target=target, shell="cmd")
    app.console.handle_console_ack.assert_called_once()
    assert app.console_state.pending_cmds == {}
    assert app.mqtt.pending_commands == {}


def test_console_publish_failure_clears_registered_request(app):
    app.mqtt.publish = MagicMock(return_value=False)
    app.console.execute_console_command(123, "echo offline", target="desktop", shell="cmd")
    assert app.console_state.pending_cmds == {}
    assert app.mqtt.pending_commands == {}


def test_screenshot_fast_reply_is_not_discarded(app):
    def publish(topic, payload, qos=1):
        request = json.loads(payload)
        header = json.dumps({"id": request["id"], "format": "jpeg", "width": 1, "height": 1}).encode()
        image = b"\xff\xd8offline\xff\xd9"
        app.mqtt_dispatcher.on_mqtt_event("screenshot_image", len(header).to_bytes(4, "big") + header + image)
        return True
    app.mqtt.publish = publish
    assert route_monitoring_callback(app, "screenshot", 123, 555, "callback")
    app.ui.send_photo.assert_called_once()
    assert app.pending.screenshots == {}


def test_screenshot_publish_failure_clears_registered_request(app):
    app.mqtt.publish = MagicMock(return_value=False)
    assert route_monitoring_callback(app, "screenshot", 123, 555, "callback")
    assert app.pending.screenshots == {}


def test_telemetry_reply_during_publish_is_delivered(app):
    app.pending.telemetry_cmd_ids = {}
    app.pending.timestamps = {}
    app.monitoring.process_telemetry.return_value = []
    app.mqtt.publish = reply_from_publish(app)
    assert route_monitoring_callback(app, "telemetry_now", 123, 555, "callback")
    app.monitoring.process_telemetry.assert_called_once()
    assert app.pending.telemetry_cmd_ids == {}
    assert app.pending.timestamps == {}


def test_antigravity_reply_during_publish_is_delivered(app):
    app.pending.antigravity_cmd_ids = {}
    app.pending.timestamps = {}
    app.mqtt.publish = reply_from_publish(app)
    open_antigravity_menu(app, 123, 555)
    app.ui.send_message.assert_called_once()
    assert app.pending.antigravity_cmd_ids == {}
    assert app.pending.timestamps == {}


@pytest.mark.parametrize("operation", [
    lambda app: open_antigravity_menu(app, 123, 555),
    lambda app: switch_antigravity_account(app, 123, "account", 555),
    lambda app: restart_antigravity_ide(app, 123, 555),
    lambda app: export_antigravity_accounts(app, 123),
    lambda app: heal_antigravity(app, 123, 555),
])
def test_antigravity_publish_failure_clears_registration(app, operation):
    app.pending.antigravity_cmd_ids = {}
    app.pending.timestamps = {}
    app.mqtt.publish = MagicMock(return_value=False)
    operation(app)
    assert app.pending.antigravity_cmd_ids == {}
    assert app.pending.timestamps == {}
    assert app.mqtt.pending_commands == {}


def test_telemetry_publish_failure_clears_registration(app):
    app.pending.telemetry_cmd_ids = {}
    app.pending.timestamps = {}
    app.mqtt.publish = MagicMock(return_value=False)
    assert route_monitoring_callback(app, "telemetry_now", 123, 555, "callback")
    assert app.pending.telemetry_cmd_ids == {}
    assert app.pending.timestamps == {}
    assert app.mqtt.pending_commands == {}


@pytest.mark.parametrize("method,value,kind", [
    ("start_save_password", "CH", "save"),
    ("start_delete_password", None, "delete"),
    ("start_unlock_input", None, "unlock_input"),
])
def test_physical_ack_during_publish(app, method, value, kind):
    manager = PhysicalButtonManager(app.ui, app.mqtt)
    manager.saved_password = "old"
    manager.esp_locked = True

    def publish(topic, payload, qos=1):
        cmd_id = payload.split("|")[1]
        manager.handle_ack({"id": cmd_id, "result": "executed"}, 123)
        return True

    app.mqtt.publish = publish
    args = (value, 123) if kind == "save" else (123,)
    assert getattr(manager, method)(*args)
    assert manager.pending_command_id is None
    if kind == "save":
        assert manager.saved_password == value
    elif kind == "delete":
        assert manager.saved_password is None
    else:
        assert not manager.esp_locked


def test_physical_publish_failure_clears_registration(app):
    manager = PhysicalButtonManager(app.ui, app.mqtt)
    app.mqtt.publish = MagicMock(return_value=False)
    assert manager.start_save_password("CH", 123) is None
    assert manager.pending_command_id is None
    assert manager.pending_password_value is None
    assert app.mqtt.pending_commands == {}


def test_unlock_ack_during_publish_is_processed_once(app, monkeypatch):
    manager = PowerFlowManager(app.ui, app.mqtt)
    monkeypatch.setattr(manager, "save_state", lambda: None)
    monkeypatch.setattr(manager, "update_launch_card", lambda **kwargs: None)
    manager.stage = PowerFlowStage.UNLOCKING
    manager.chat_id = 123
    app.mqtt.health.update("windows_system", "online", ts=time.time())
    app.mqtt.health.update("windows_session", "locked", ts=time.time())

    def publish(topic, payload, qos=1):
        request = json.loads(payload)
        manager.handle_ack({"id": request["id"], "result": "failed", "data": {}})
        return True

    app.mqtt.publish = publish
    manager.check_and_trigger_unlock(123)
    assert manager.unlock_attempts == 1
    assert manager.pending_unlock_command_id is None
    assert app.ui.send_message.call_count == 1


def test_shutdown_fast_ack_remains_acknowledged(app):
    app.mqtt.publish = reply_from_publish(app)
    assert app.scheduler.request_shutdown(123, "manual")
    assert app.shutdown.acknowledged is True


def test_shutdown_fast_rejection_does_not_restore_pending(app):
    app.mqtt.publish = reply_from_publish(app, result="failed")
    app.scheduler.request_shutdown(123, "manual")
    assert app.shutdown.pending_cmd_id is None
    assert app.shutdown.acknowledged is False


def test_shutdown_publish_failure_clears_registered_request(app):
    app.mqtt.publish = MagicMock(return_value=False)
    assert not app.scheduler.request_shutdown(123, "manual")
    assert app.shutdown.pending_cmd_id is None


def test_antigravity_heal_ack_and_timeout_edit_req_msg_id_and_handle_null_error(app):
    app.pending.antigravity_cmd_ids = {"cmd-heal-ok": (123, 555, "heal")}
    app.mqtt_dispatcher.on_mqtt_event(
        "ack",
        {"id": "cmd-heal-ok", "result": "executed", "data": {"server": "DE", "latency": 42}},
    )
    assert app.ui.send_message.call_args.kwargs.get("message_id") == 555

    app.ui.send_message.reset_mock()
    app.pending.antigravity_cmd_ids = {"cmd-heal-null-err": (123, 556, "heal")}
    app.mqtt_dispatcher.on_mqtt_event(
        "ack",
        {"id": "cmd-heal-null-err", "result": "failed", "data": {"error": None}},
    )
    assert app.ui.send_message.call_args.kwargs.get("message_id") == 556
    assert "None" not in app.ui.send_message.call_args[0][1]

    app.ui.send_message.reset_mock()
    app.pending.antigravity_cmd_ids = {"cmd-ag-to": (123, 557, "list")}
    app.mqtt_dispatcher.on_mqtt_event("command_timeout", {"id": "cmd-ag-to"})
    assert app.ui.send_message.call_args.kwargs.get("message_id") == 557


@pytest.mark.parametrize("bad_header", [{"format": "jpeg", "width": 1, "height": 1}, {"id": None, "format": "jpeg"}, {"id": "", "format": "jpeg"}, {"id": 42, "format": "jpeg"}])
def test_screenshot_with_missing_or_null_id_is_rejected(app, bad_header):
    app.pending.screenshots = {}
    app.pending_screenshot_cmd_id = None
    header = json.dumps(bad_header).encode()
    image = b"\xff\xd8offline\xff\xd9"
    app.mqtt_dispatcher.on_mqtt_event("screenshot_image", len(header).to_bytes(4, "big") + header + image)
    app.ui.send_photo.assert_not_called()

