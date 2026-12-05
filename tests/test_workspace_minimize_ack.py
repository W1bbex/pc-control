import threading
import time
from unittest.mock import MagicMock

import pytest

from vds_bot.bot import PcControlBotApp


@pytest.mark.parametrize("minimized, relocked", [(True, False), (False, False), (None, False), (True, True)])
def test_workspace_uses_minimize_and_session_status_to_report_success(minimized, relocked):
    ui = MagicMock()
    ui.send_message.return_value = {"message_id": 1}
    mqtt = MagicMock(system_status="online", system_session="unlocked")
    mqtt.desktop_status = "online"
    published = threading.Event()

    def publish(action, *args, **kwargs):
        if action == "launch_app":
            published.set()
            return kwargs["command_id"]
        return kwargs.get("command_id", "cancel")

    mqtt.publish_desktop_action.side_effect = publish
    app = PcControlBotApp.create_for_tests(
        ui=ui,
        mqtt=mqtt,
        power_flow=MagicMock(),
        physical_btn=MagicMock(),
    )
    app.save_state = MagicMock()
    runner = threading.Thread(target=app.workspace.run_workspace_setup_steps, args=(123, None, "ws-1"), daemon=True)
    runner.start()
    try:
        assert published.wait(2)
        # Wait for assignment of the command ID before dispatching its ACKs.
        for _ in range(200):
            if app.active_workspace_cmd_id:
                break
            threading.Event().wait(0.01)
        workspace_id = app.active_workspace_cmd_id
        assert workspace_id
        for step in app.current_workspace_steps:
            app.mqtt_dispatcher.on_mqtt_event("ack", {"id": workspace_id, "result": "progress", "data": {"step_id": step["id"], "state": "verified"}})
        data = {} if minimized is None else {"desktop_minimized": minimized}
        if relocked:
            app.mqtt.system_session = "locked"
        app.mqtt_dispatcher.on_mqtt_event("ack", {"id": workspace_id, "result": "executed", "data": data})
        if minimized is not True:
            for _ in range(200):
                if app.pending_minimize_cmd_id:
                    break
                threading.Event().wait(0.01)
            minimize_id = app.pending_minimize_cmd_id
            assert minimize_id
            app.mqtt.publish_desktop_action.assert_called_with("minimize_all", {"verify_codex": True}, command_id=minimize_id)
            app.mqtt_dispatcher.on_mqtt_event("ack", {"id": minimize_id, "result": "executed", "data": {}})
        runner.join(timeout=2)
        assert not runner.is_alive()
        actions = [call.args[0] for call in app.mqtt.publish_desktop_action.call_args_list]
        assert actions == (["launch_app"] if minimized is True else ["launch_app", "minimize_all"])
        texts = [call.args[1] for call in app.ui.send_message.call_args_list]
        assert any("Рабочий сетап успешно запущен" in text for text in texts) is not relocked
        if relocked:
            assert "Сетап не подтверждён" in texts[-1]
    finally:
        app.workspace_cancel_event.set()
        runner.join(timeout=2)


@pytest.mark.parametrize("scenario", ["workspace", "game"])
@pytest.mark.parametrize("result", ["busy", "failed"])
def test_early_terminal_ack_interrupts_vpn_wait(scenario, result):
    ui = MagicMock()
    ui.send_message.return_value = {"message_id": 1}
    mqtt = MagicMock(system_status="online", system_session="unlocked", desktop_status="online")
    app = PcControlBotApp.create_for_tests(
        ui=ui,
        mqtt=mqtt,
        power_flow=MagicMock(),
        physical_btn=MagicMock(),
    )

    def publish(action, *args, **kwargs):
        if action == "launch_app":
            command_id = kwargs["command_id"]
            app.mqtt_dispatcher.on_mqtt_event("ack", {"id": command_id, "result": result, "data": {"error": "agent unavailable"}})
            return command_id
        return "cancel"

    app.mqtt.publish_desktop_action.side_effect = publish
    started = time.monotonic()
    if scenario == "workspace":
        app.workspace.run_workspace_setup_steps(123, vpn="incy")
    else:
        app.workspace.run_game_setup_steps(123, game="gta5", vpn="incy")
    assert time.monotonic() - started < 2
    assert app.workspace_execution_result == result
    assert any("agent unavailable" in call.args[1] for call in app.ui.send_message.call_args_list)


def test_fast_launch_and_minimize_acks_finish_workspace():
    ui = MagicMock()
    ui.send_message.return_value = {"message_id": 1}
    mqtt = MagicMock(system_status="online", system_session="unlocked", desktop_status="online")
    app = PcControlBotApp.create_for_tests(
        ui=ui,
        mqtt=mqtt,
        power_flow=MagicMock(),
        physical_btn=MagicMock(),
    )

    def publish(action, *args, **kwargs):
        command_id = kwargs["command_id"]
        if action == "launch_app":
            for step in app.current_workspace_steps:
                app.mqtt_dispatcher.on_mqtt_event("ack", {"id": command_id, "result": "progress", "data": {"step_id": step["id"], "state": "verified"}})
        app.mqtt_dispatcher.on_mqtt_event("ack", {"id": command_id, "result": "executed", "data": {}})
        return command_id

    app.mqtt.publish_desktop_action.side_effect = publish
    app.workspace.run_workspace_setup_steps(123, vpn="incy")
    assert any("Рабочий сетап успешно запущен" in call.args[1] for call in app.ui.send_message.call_args_list)
