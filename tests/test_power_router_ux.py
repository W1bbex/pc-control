"""Regression tests for power menu confirmation steps and card cleanup."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from vds_bot.power_scheduler import PowerScheduler
from vds_bot.routers.power_router import route_power_callback
from vds_bot.routers.workspace_router import route_workspace_callback
from vds_bot.ui_markups import UiMarkupsMixin


class DummyUi(UiMarkupsMixin):
    def __init__(self):
        self.sent = []
        self.callbacks = []

    def send_message(self, chat_id, text, reply_markup=None, message_id=None):
        self.sent.append((chat_id, text, reply_markup, message_id))
        return {"message_id": message_id or len(self.sent)}

    def answer_callback(self, callback_id, text=None, alert=False):
        self.callbacks.append((callback_id, text, alert))


class DummySchedulerApp:
    def __init__(self, ui):
        self.ui = ui
        self.pending_shutdown_cmd_id = None
        self.pending_shutdown_started_at = None
        self.shutdown_acknowledged = False
        self.shutdown_offline_detected_at = None
        self.monitoring = SimpleNamespace(telemetry_age=lambda: 1.0)
        self.mqtt = SimpleNamespace(
            mqtt_online=True,
            system_status="online",
            desktop_status="online",
            health=SimpleNamespace(
                evaluate_pc_state=lambda age, now=None: SimpleNamespace(state="READY")
            ),
            publish_system_action=MagicMock(return_value="cmd-shut-1"),
            publish_desktop_action=MagicMock(return_value="cmd-shut-d1"),
            publish_esp_action=MagicMock(),
        )
        self.save_state = MagicMock()
        self.scheduler = PowerScheduler(self)

    def _power_menu_markup(self):
        return {"inline_keyboard": [self.ui.back_button("menu")]}


def test_shutdown_and_reboot_markups_require_confirmation_step():
    ui = DummyUi()
    shutdown_buttons = [
        btn["callback_data"]
        for row in ui.shutdown_menu_markup()["inline_keyboard"]
        for btn in row
    ]
    assert "shutdown_now" in shutdown_buttons
    assert "shutdown_now_confirm" not in shutdown_buttons

    reboot_buttons = [
        btn["callback_data"]
        for row in ui.reboot_menu_markup()["inline_keyboard"]
        for btn in row
    ]
    assert "reboot_ask:unlock" in reboot_buttons
    assert "reboot_ask:plain" in reboot_buttons
    assert "reboot_unlock" not in reboot_buttons
    assert "reboot_confirm" not in reboot_buttons


def test_shutdown_now_asks_confirmation_then_updates_card_on_confirm():
    ui = DummyUi()
    app = DummySchedulerApp(ui)

    handled = route_power_callback(app, "shutdown_now", chat_id=101, message_id=55, callback_id="cb-1")
    assert handled is True
    app.mqtt.publish_system_action.assert_not_called()
    assert len(ui.sent) == 1
    _, text, markup, msg_id = ui.sent[0]
    assert msg_id == 55
    assert "Вы уверены" in text
    callbacks = [btn["callback_data"] for row in markup["inline_keyboard"] for btn in row]
    assert callbacks == ["shutdown_now_confirm", "shutdown_pc"]

    handled = route_power_callback(app, "shutdown_now_confirm", chat_id=101, message_id=55, callback_id="cb-2")
    assert handled is True
    app.mqtt.publish_system_action.assert_called_once_with("shutdown")
    assert len(ui.sent) == 2
    _, sent_text, sent_markup, sent_msg_id = ui.sent[1]
    assert sent_msg_id == 55
    assert "Команда выключения отправлена" in sent_text
    assert sent_markup == {"inline_keyboard": [ui.back_button("power_menu")]}


def test_reboot_ask_shows_confirmation_and_guards_offline():
    ui = DummyUi()
    app = SimpleNamespace(
        ui=ui,
        mqtt=SimpleNamespace(system_status="online", desktop_status="offline", publish_system_action=MagicMock()),
        power_flow=SimpleNamespace(start_reboot_flow=MagicMock()),
    )

    assert route_power_callback(app, "reboot_ask:unlock", chat_id=101, message_id=77, callback_id="cb-r1")
    app.mqtt.publish_system_action.assert_not_called()
    _, text_unlock, markup_unlock, msg_id_unlock = ui.sent[-1]
    assert msg_id_unlock == 77
    assert "Выберите VPN" in text_unlock
    assert [b["callback_data"] for r in markup_unlock["inline_keyboard"] for b in r] == [
        "reboot_unlock:incy", "reboot_unlock:happ", "reboot_unlock", "reboot_pc",
    ]

    assert route_power_callback(app, "reboot_ask:plain", chat_id=101, message_id=78, callback_id="cb-r2")
    app.mqtt.publish_system_action.assert_not_called()
    _, _, markup_plain, msg_id_plain = ui.sent[-1]
    assert msg_id_plain == 78
    assert [b["callback_data"] for r in markup_plain["inline_keyboard"] for b in r] == ["reboot_confirm", "reboot_pc"]

    app.mqtt.system_status = "offline"
    sent_before = len(ui.sent)
    assert route_power_callback(app, "reboot_ask:plain", chat_id=101, message_id=79, callback_id="cb-r3")
    assert len(ui.sent) == sent_before
    assert ui.callbacks[-1][2] is True

    assert route_power_callback(app, "reboot_unlock:happ", chat_id=101, message_id=77, callback_id="cb-r4")
    app.mqtt.publish_system_action.assert_not_called()
    app.power_flow.start_reboot_flow.assert_not_called()


@pytest.mark.parametrize("entry, confirmation, online", [
    ("power_on", "power_start:happ", False),
    ("unlock_windows_manual", "unlock_start:happ", True),
])
def test_startup_entry_selects_vpn_before_dispatch(entry, confirmation, online):
    ui = DummyUi()
    app = DummySchedulerApp(ui)
    app.power_flow = MagicMock()
    app.physical_btn = MagicMock()
    status = "online" if online else "offline"
    app.mqtt.system_status = app.mqtt.desktop_status = status
    app.mqtt.esp_status = "online"
    app.mqtt.health.evaluate_pc_state = lambda age: SimpleNamespace(state="LOCKED" if online else "SHUTDOWN_OBSERVED")

    assert route_power_callback(app, entry, chat_id=101, message_id=77, callback_id="choose")
    assert confirmation in {btn["callback_data"] for row in ui.sent[-1][2]["inline_keyboard"] for btn in row}
    app.power_flow.start_power_on.assert_not_called()
    app.power_flow.start_manual_unlock.assert_not_called()

    assert route_power_callback(app, confirmation, chat_id=101, message_id=77, callback_id="start")
    if online:
        app.power_flow.start_manual_unlock.assert_called_once_with(101, message_id=77, auto_launch_workspace=True, workspace_vpn="happ")
    else:
        app.power_flow.start_power_on.assert_called_once_with(101, message_id=77, vpn="happ", game=None)


def test_offline_game_menu_keeps_game_and_vpn_until_power_on_confirmation():
    ui = DummyUi()
    app = DummySchedulerApp(ui)
    app.power_flow = MagicMock()
    app.physical_btn = MagicMock()
    app.mqtt.system_status = app.mqtt.desktop_status = "offline"
    app.mqtt.esp_status = "online"
    app.mqtt.health.evaluate_pc_state = lambda age: SimpleNamespace(
        state="SHUTDOWN_OBSERVED", session_status="unknown", label="Выключен", reason="ПК выключен",
    )

    assert route_workspace_callback(app, "game_start_direct", 101, 77, "games")
    assert ui.sent[-1][2]["inline_keyboard"][0][0]["callback_data"] == "power_game:minecraft"
    assert route_workspace_callback(app, "power_game:minecraft", 101, 77, "game")
    callback = ui.sent[-1][2]["inline_keyboard"][0][1]["callback_data"]
    assert callback == "power_start_game:minecraft:happ"
    app.power_flow.start_power_on.assert_not_called()

    assert route_power_callback(app, callback, 101, 77, "confirm")
    app.power_flow.start_power_on.assert_called_once_with(101, message_id=77, vpn="happ", game="minecraft")


def test_sleep_pc_and_sleep_confirm_update_card_and_check_online():
    ui = DummyUi()
    app = SimpleNamespace(
        ui=ui,
        mqtt=SimpleNamespace(
            system_status="online",
            desktop_status="offline",
            publish_system_action=MagicMock(return_value="cmd-sleep"),
            publish_desktop_action=MagicMock(),
            publish_esp_action=MagicMock(),
        ),
    )

    assert route_power_callback(app, "sleep_pc", chat_id=101, message_id=88, callback_id="cb-s1")
    _, _, confirm_markup, confirm_msg_id = ui.sent[-1]
    assert confirm_msg_id == 88
    cancel_btn = confirm_markup["inline_keyboard"][0][1]
    assert cancel_btn["callback_data"] == "power_menu"
    assert "✖" not in cancel_btn["text"]

    assert route_power_callback(app, "sleep_confirm", chat_id=101, message_id=88, callback_id="cb-s2")
    app.mqtt.publish_system_action.assert_called_once_with("sleep")
    app.mqtt.publish_esp_action.assert_called_once_with("LED_OFF")
    _, sent_text, sent_markup, sent_msg_id = ui.sent[-1]
    assert sent_msg_id == 88
    assert "Команда сна отправлена" in sent_text
    assert sent_markup == {"inline_keyboard": [ui.back_button("power_menu")]}

    app.mqtt.system_status = "offline"
    assert route_power_callback(app, "sleep_confirm", chat_id=101, message_id=89, callback_id="cb-s3")
    assert app.mqtt.publish_system_action.call_count == 1
    assert ui.callbacks[-1][2] is True


def test_power_router_passes_message_id_to_start_power_on():
    """Verify route_power_callback passes message_id to power_flow.start_power_on for in-place edit."""
    app = SimpleNamespace()
    app.monitoring = SimpleNamespace(telemetry_age=MagicMock(return_value=None))
    app.mqtt = SimpleNamespace(
        esp_status="online",
        system_status="offline",
        desktop_status="offline",
        health=MagicMock(),
    )
    app.mqtt.health.evaluate_pc_state.return_value = MagicMock(state="SHUTDOWN_OBSERVED")
    app.physical_btn = SimpleNamespace(revoke_morse_eligibility=MagicMock())
    app.save_state = MagicMock()
    app.ui = SimpleNamespace(answer_callback=MagicMock())
    app.power_flow = SimpleNamespace(start_power_on=MagicMock())

    handled = route_power_callback(app, data="power_start:plain", chat_id=123, message_id=777, callback_id="cb1")
    assert handled is True
    app.power_flow.start_power_on.assert_called_once_with(123, message_id=777)

def test_power_router_publish_failure_answers_toast():
    """Verify power router notifies user with alert toast when desktop/system actions fail to publish."""
    from vds_bot.routers.power_router import route_power_callback

    app = MagicMock()
    app.mqtt.publish_desktop_action.return_value = None
    app.mqtt.publish_system_action.return_value = None
    app.mqtt.publish_esp_action.return_value = None
    app.mqtt.system_status = "online"
    app.mqtt.desktop_status = "online"
    app.mqtt.esp_status = "online"
    app.ui.answer_callback = MagicMock()

    # Lock failure
    handled = route_power_callback(app, "lock_windows", 123, 456, callback_id="cb-lock")
    assert handled is True
    app.ui.answer_callback.assert_called_with("cb-lock", "❌ Не удалось отправить команду блокировки: MQTT недоступен", alert=True)

    # Lock offline guard
    app.mqtt.system_status = "offline"
    app.mqtt.desktop_status = "offline"
    assert route_power_callback(app, "lock_windows", 123, 456, callback_id="cb-lock-off") is True
    assert app.ui.answer_callback.call_args.kwargs["alert"] is True

    # Emergency power off failure
    handled = route_power_callback(app, "emergency_power_off_confirm", 123, 456, callback_id="cb-emerg")
    assert handled is True
    app.ui.answer_callback.assert_called_with("cb-emerg", "❌ Сбой отправки команды на ESP8266: MQTT недоступен", alert=True)


def test_shutdown_schedule_rejects_non_finite_and_out_of_range_minutes():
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
    )
    app.save_state = MagicMock()

    for bad_ts in ("nan", "inf", "-inf"):
        assert route_power_callback(app, f"shutdown_schedule_confirm:{bad_ts}", 123, 10, "cb-nan") is True
        assert app.scheduled_shutdown_ts is None
        assert ui.answer_callback.call_args[1]["alert"] is True

    assert app.scheduler.set_shutdown_schedule(123, float("nan"), message_id=10) is False
    assert app.scheduled_shutdown_ts is None
    app.save_state.assert_not_called()

    for bad_min in ("-5", "0", "999999999"):
        ui.reset_mock()
        assert route_power_callback(app, f"shutdown_after:{bad_min}", 123, 10, "cb-min") is True
        assert ui.answer_callback.call_args[1]["alert"] is True


def test_power_router_emergency_sets_selecting_mode_and_schedule_error_edits_message_id():
    import time

    from vds_bot.bot import PcControlBotApp
    from vds_bot.power_flow import PowerFlowManager, PowerFlowStage
    from vds_bot.routers.power_router import route_power_callback

    ui = MagicMock()
    mqtt = MagicMock(esp_status="online", system_status="offline", desktop_status="offline")
    flow = PowerFlowManager(ui, mqtt)
    flow.stage = PowerFlowStage.POWERING_ON
    flow.message_id = 777
    app = PcControlBotApp.create_for_tests(ui=ui, mqtt=mqtt, power_flow=flow, allowed_user_id=123, console_active_chat_id=123)

    assert route_power_callback(app, "emergency_power_off", 123, 777, "cb-em") is True
    assert flow.selecting_mode is True

    assert route_power_callback(app, "power_on", 123, 777, "cb-pon") is True
    flow.stage = PowerFlowStage.WORKSPACE_RUNNING
    assert route_power_callback(app, "power_on", 123, 777, "cb-ws") is True
    assert ui.answer_callback.call_args.kwargs["alert"] is True

    assert route_power_callback(app, "shutdown_at_time", 123, 777, "cb-sat") is True
    assert app.console_active_chat_id is None

    ui.send_message.reset_mock()
    assert app.scheduler.set_shutdown_schedule(123, time.time() - 60, message_id=777) is False
    assert ui.send_message.call_args.kwargs.get("message_id") == 777


def test_unreachable_power_on_requires_explicit_confirmation_across_ui_and_router():
    from vds_bot.ui_markups import UiMarkupsMixin

    ui = DummyUi()
    markups = UiMarkupsMixin()
    unreach_state = SimpleNamespace(
        state="UNREACHABLE",
        session_status="unknown",
        system_status="offline",
        label="Связь потеряна",
    )

    main_kb = markups.main_menu_markup(pc_state=unreach_state)["inline_keyboard"]
    assert main_kb[-1][0]["callback_data"] == "power_menu"
    assert "power_on" not in [b["callback_data"] for row in main_kb for b in row]

    power_kb = markups.power_menu_markup(pc_state=unreach_state)["inline_keyboard"]
    power_cbs = [b["callback_data"] for row in power_kb for b in row]
    assert "power_on" not in power_cbs
    assert "power_on_force" in power_cbs
    assert "emergency_power_off" in power_cbs

    app = DummySchedulerApp(ui)
    app.power_flow = MagicMock()
    app.physical_btn = MagicMock()
    app.mqtt.system_status = app.mqtt.desktop_status = "offline"
    app.mqtt.esp_status = "online"
    app.mqtt.health.evaluate_pc_state = lambda _age=None: unreach_state

    for cb, expected_confirm in (
        ("power_on", "power_force_confirm:plain"),
        ("power_on_force", "power_force_confirm:plain"),
        ("power_start:happ", "power_force_confirm:happ"),
        ("power_start_game:minecraft:happ", "power_force_game:minecraft:happ"),
    ):
        assert route_power_callback(app, cb, chat_id=101, message_id=77, callback_id=f"cb-{cb}") is True
        app.power_flow.start_power_on.assert_not_called()
        sent_text, sent_markup, sent_mid = ui.sent[-1][1], ui.sent[-1][2], ui.sent[-1][3]
        assert sent_mid == 77
        assert "Состояние ПК неизвестно" in sent_text
        assert expected_confirm in [b["callback_data"] for row in sent_markup["inline_keyboard"] for b in row]

    assert route_power_callback(app, "power_force_confirm:happ", chat_id=101, message_id=77, callback_id="cb-ok1") is True
    app.power_flow.start_power_on.assert_called_once_with(
        101, message_id=77, allow_unreachable=True, vpn="happ", game=None,
    )

    app.power_flow.start_power_on.reset_mock()
    assert route_power_callback(app, "power_force_game:minecraft:happ", chat_id=101, message_id=78, callback_id="cb-ok2") is True
    app.power_flow.start_power_on.assert_called_once_with(
        101, message_id=78, allow_unreachable=True, vpn="happ", game="minecraft",
    )
