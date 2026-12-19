import threading
from unittest.mock import MagicMock

import pytest

from vds_bot.action_helpers import apply_stealth_state
from vds_bot.bot import PcControlBotApp
from vds_bot.physical_button import PhysicalButtonManager
from vds_bot.routers.command_router import route_message
from vds_bot.routers.monitoring_router import route_monitoring_callback
from vds_bot.routers.physical_router import route_physical_callback
from vds_bot.routers.power_router import route_power_callback
from vds_bot.routers.workspace_router import route_workspace_callback


def make_app():
    app = MagicMock()
    app.allowed_user_id = 123
    app.mqtt.system_status = "online"
    app.mqtt.desktop_status = "online"
    app.mqtt.esp_status = "online"
    app.ui.templates.back_button.return_value = [{"text": "Назад", "callback_data": "power_menu"}]
    return app


def test_sleep_publish_failure_does_not_report_success_or_turn_off_led():
    app = make_app()
    app.mqtt.publish_system_action.return_value = None
    assert route_power_callback(app, "sleep_confirm", 123, 42, "cb")
    app.mqtt.publish_esp_action.assert_not_called()
    app.ui.send_message.assert_not_called()
    assert app.ui.answer_callback.call_args.kwargs["alert"] is True


def test_reboot_publish_failure_answers_callback_and_offers_back():
    app = make_app()
    app.mqtt.generate_command_id.return_value = "sys-reboot-1"
    app.mqtt.publish_system_action.return_value = None
    assert route_power_callback(app, "reboot_confirm", 123, 42, "cb")
    app.power_flow.start_reboot_flow.assert_called_once()
    app.power_flow.reset_flow.assert_called_once()
    app.power_flow.send_rebooting_card.assert_not_called()
    app.ui.answer_callback.assert_called_once()
    assert app.ui.answer_callback.call_args.kwargs["alert"] is True
    assert app.ui.send_message.call_args.kwargs["reply_markup"]


def test_esc_publish_failure_answers_callback_with_error():
    app = make_app()
    app.mqtt.publish_desktop_action.return_value = None
    assert route_workspace_callback(app, "press_esc", 123, 42, "cb")
    assert app.ui.answer_callback.call_args.kwargs["alert"] is True


@pytest.mark.parametrize("state", ["on", "off"])
def test_stealth_publish_failure_preserves_active_card(state):
    app = make_app()
    app.active_stealth_card = (123, 42)
    app.mqtt.publish_desktop_action.return_value = None
    apply_stealth_state(app, 123, state, message_id=42)
    assert app.active_stealth_card == (123, 42)
    assert app.ui.send_message.call_args.kwargs.get("message_id") is None


def test_physical_diagnostic_publish_failure_clears_test_mode():
    app = make_app()
    app.physical_btn = PhysicalButtonManager(app.ui, app.mqtt)
    app.mqtt.publish_esp_action.return_value = None
    assert route_physical_callback(app, "physical_test", 123, 42, "cb")
    assert app.physical_btn.mode is None
    assert app.physical_btn.input_entries == []
    assert app.ui.answer_callback.call_args.kwargs["alert"] is True


def test_invalid_led_preset_never_reaches_console():
    app = make_app()
    app.console_state.active_chat_id = 123
    route_message(app, {"chat": {"id": 123}, "from": {"id": 123}, "text": "подсветка неизвестная"})
    app.console.execute_console_command.assert_not_called()
    app.ui.send_message.assert_called_once()


def test_chart_send_failure_displays_error_with_history_navigation(monkeypatch):
    app = make_app()
    app.monitoring.history.render_chart.return_value = (b"chart", 3)
    app.ui.send_photo.return_value = None

    class ImmediateThread:
        def __init__(self, target, **kwargs):
            self.target = target

        def start(self):
            self.target()

    monkeypatch.setattr(threading, "Thread", ImmediateThread)
    assert route_monitoring_callback(app, "history:1h", 123, 42, "cb")
    assert "Не удалось отправить график" in app.ui.send_message.call_args.args[1]
    assert app.ui.send_message.call_args.kwargs["message_id"] == 42


def test_heal_back_button_uses_view_from_normal_callback_entry():
    ui = MagicMock()
    ui.templates.back_button.side_effect = lambda target: [{"text": "Назад", "callback_data": target}]
    app = PcControlBotApp.create_for_tests(
        ui=ui,
        mqtt=MagicMock(desktop_status="online"),
        allowed_user_id=123,
        current_menu_view="apps_menu",
    )
    app.handle_callback({"id": "cb", "data": "ag_heal", "from": {"id": 123}, "message": {"message_id": 42, "chat": {"id": 123}}})
    markup = app.ui.send_message.call_args.kwargs["reply_markup"]
    assert markup["inline_keyboard"][0][0]["callback_data"] == "apps_menu"
