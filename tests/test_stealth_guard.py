import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from core.stealth_guard import StealthManager, parse_hotkey
from vds_bot.bot import PcControlBotApp
from vds_bot.telegram_client import TelegramBotApi

pytestmark = pytest.mark.windows

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))


def test_parse_hotkey():
    mods, vks = parse_hotkey("Ctrl+Alt+Shift+Escape")
    assert mods == {"ctrl", "alt", "shift"}
    assert vks == {0x1B}

    mods, vks = parse_hotkey("Win+W+1")
    assert mods == {"win"}
    assert vks == {ord("W"), ord("1")}

    mods, vks = parse_hotkey("Ctrl+Shift+F12")
    assert mods == {"ctrl", "shift"}
    assert vks == {0x7B}

    mods, vks = parse_hotkey("Win+Alt+K")
    assert mods == {"win", "alt"}
    assert vks == {ord("K")}

    mods, vks = parse_hotkey("Escape")
    assert mods == set()
    assert vks == {0x1B}


def test_stealth_manager_init():
    cfg = {
        "stealth_mode": {
            "secret_hotkey": "Ctrl+Shift+F10",
            "watchdog_timeout_minutes": 120,
            "mute_audio": False,
            "turn_off_displays": False,
        }
    }
    mgr = StealthManager(cfg)
    assert mgr.default_hotkey == "Ctrl+Shift+F10"
    assert mgr.default_timeout_minutes == 120
    assert mgr.mute_audio is False
    assert mgr.turn_off_displays is False
    assert not mgr.is_active()


def test_stealth_manager_lifecycle():
    mgr = StealthManager()
    with patch("subprocess.Popen") as mock_popen:
        mock_proc = MagicMock()
        mock_proc.poll.return_value = None
        mock_proc.pid = 9999
        mock_popen.return_value = mock_proc

        assert mgr.activate() is True
        assert mgr.is_active() is True
        status = mgr.get_status()
        assert status["active"] is True
        assert status["pid"] == 9999

        assert mgr.deactivate() is True
        assert mgr.is_active() is False


def test_agent_handle_stealth_action():
    from agent import PCControlAgent

    with patch.object(PCControlAgent, "__init__", lambda self: None):
        agent = PCControlAgent()
        agent.stealth_mgr = MagicMock()
        agent.stealth_mgr.mute_audio = True
        agent.stealth_mgr.turn_off_displays = True
        agent.stealth_mgr.is_active.return_value = False
        agent._prev_mute_state = None
        agent.get_volume = MagicMock(return_value={"muted": False, "percent": 50})
        agent.set_volume = MagicMock()
        agent.turn_off_displays = MagicMock()
        agent.wake_displays = MagicMock()

        # Test ON
        res_on = agent.handle_stealth_action("on")
        assert res_on["active"] is True
        assert agent._prev_mute_state is False
        agent.set_volume.assert_called_with(mute=True)
        agent.stealth_mgr.activate.assert_called_once()
        agent.turn_off_displays.assert_called_once()

        # Test OFF
        agent.stealth_mgr.is_active.return_value = True
        res_off = agent.handle_stealth_action("off")
        assert res_off["active"] is False
        agent.stealth_mgr.deactivate.assert_called_once()
        agent.set_volume.assert_called_with(mute=False)
        agent.wake_displays.assert_called_once()


def test_handle_stealth_action_rolls_back_mute_on_activation_failure():
    from agent import PCControlAgent

    with patch.object(PCControlAgent, "__init__", lambda self: None):
        agent = PCControlAgent()
        agent.stealth_mgr = MagicMock()
        agent.stealth_mgr.mute_audio = True
        agent.stealth_mgr.turn_off_displays = True
        agent.stealth_mgr.activate.return_value = False
        agent.get_volume = MagicMock(return_value={"muted": False, "percent": 50})
        agent.set_volume = MagicMock()
        agent.turn_off_displays = MagicMock()

        res = agent.handle_stealth_action("on")

        assert res["active"] is False
        assert res["stealth"] == "failed"
        assert agent._stealth_is_active is False
        assert agent._prev_mute_state is None
        assert [c.kwargs for c in agent.set_volume.call_args_list] == [{"mute": True}, {"mute": False}]
        agent.turn_off_displays.assert_not_called()


def test_check_stealth_process_exit_ignored_during_activation():
    from agent import PCControlAgent

    with patch.object(PCControlAgent, "__init__", lambda self: None):
        agent = PCControlAgent()
        agent.stealth_mgr = MagicMock()
        agent.stealth_mgr.mute_audio = True
        agent.stealth_mgr.is_active.return_value = False
        agent._stealth_activating = True
        agent._stealth_is_active = True
        agent._prev_mute_state = False
        agent.set_volume = MagicMock()
        agent.wake_displays = MagicMock()
        agent.mqtt = MagicMock()

        agent.check_stealth_process_exit()

        agent.set_volume.assert_not_called()
        agent.wake_displays.assert_not_called()
        agent.mqtt.publish.assert_not_called()


def test_telegram_ui_stealth_markups():
    ui = TelegramBotApi("token")
    pm_off = ui.templates.power_menu_markup(pc_state="READY", session="unlocked", stealth_active=False)
    buttons_off = [btn for row in pm_off["inline_keyboard"] for btn in row]
    assert any(b.get("callback_data") == "stealth_on" for b in buttons_off)

    pm_on = ui.templates.power_menu_markup(pc_state="READY", session="unlocked", stealth_active=True)
    buttons_on = [btn for row in pm_on["inline_keyboard"] for btn in row]
    assert any(b.get("callback_data") == "stealth_off" for b in buttons_on)

    sm_off = ui.templates.stealth_menu_markup(active=False)
    assert any(b.get("callback_data") == "stealth_on" for row in sm_off["inline_keyboard"] for b in row)

    sm_on = ui.templates.stealth_menu_markup(active=True)
    assert any(b.get("callback_data") == "stealth_off" for row in sm_on["inline_keyboard"] for b in row)

    mon_markup = ui.templates.monitoring_menu_markup()
    mon_btns = [btn for row in mon_markup["inline_keyboard"] for btn in row]
    assert any(b.get("callback_data") == "menu_activity" for b in mon_btns)


def test_bot_stealth_callbacks_and_commands(monkeypatch):
    uid = 12345
    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_ID", str(uid))
    ui = TelegramBotApi("token")
    ui.send_message = MagicMock()
    ui.answer_callback = MagicMock()
    mqtt = MagicMock()
    mqtt.desktop_status = "online"

    monitoring = MagicMock()
    monitoring.latest_telemetry = {"stealth_mode": False}
    app = PcControlBotApp.create_for_tests(
        allowed_user_id=uid,
        ui=ui,
        mqtt=mqtt,
        monitoring=monitoring,
    )

    # Test callback stealth_toggle
    cb_query = {
        "id": "cb1",
        "from": {"id": uid},
        "message": {"chat": {"id": uid}, "message_id": 10},
        "data": "stealth_toggle",
    }
    app.handle_callback(cb_query)
    app.mqtt.publish_desktop_action.assert_called_with("stealth_mode", {"state": "toggle"})

    # Test command /stealth on
    msg_on = {
        "chat": {"id": uid, "type": "private"},
        "from": {"id": uid},
        "text": "/stealth on",
        "message_id": 11,
    }
    app.handle_message(msg_on)
    app.mqtt.publish_desktop_action.assert_called_with("stealth_mode", {"state": "on"})

    # Test command /stealth off
    msg_off = {
        "chat": {"id": uid, "type": "private"},
        "from": {"id": uid},
        "text": "/stealth off",
        "message_id": 12,
    }
    app.handle_message(msg_off)
    app.mqtt.publish_desktop_action.assert_called_with("stealth_mode", {"state": "off"})


def test_stealth_manager_offline_timeout_args():
    cfg = {
        "stealth_mode": {
            "secret_hotkey": "Win+W+1",
            "watchdog_timeout_minutes": 120,
            "offline_timeout_minutes": 15,
        }
    }
    mgr = StealthManager(cfg)
    assert mgr.default_offline_timeout_minutes == 15

    with patch("subprocess.Popen") as mock_popen:
        mock_proc = MagicMock()
        mock_proc.poll.return_value = None
        mock_proc.pid = 1234
        mock_popen.return_value = mock_proc

        mgr.activate()
        assert mock_popen.called
        cmd_args = mock_popen.call_args[0][0]
        assert "--offline-timeout" in cmd_args
        idx = cmd_args.index("--offline-timeout")
        assert cmd_args[idx + 1] == str(15 * 60)


def test_agent_offline_watchdog_timeout():
    import time

    from agent import PCControlAgent

    with patch.object(PCControlAgent, "__init__", lambda self: None):
        agent = PCControlAgent()
        agent.config = {"stealth_mode": {"offline_timeout_minutes": 10}}
        agent.stealth_mgr = MagicMock()
        agent.stealth_mgr.is_active.return_value = True
        agent.stealth_mgr.mute_audio = True
        agent.stealth_mgr.turn_off_displays = True
        agent._prev_mute_state = False
        agent.set_volume = MagicMock()
        agent.turn_off_displays = MagicMock()
        agent.wake_displays = MagicMock()

        # PC is offline
        agent.mqtt_online = False
        # Simulating 601 seconds elapsed offline
        agent._stealth_offline_since = time.time() - 601

        agent.check_stealth_offline_watchdog()

        # Should deactivate overlay
        agent.stealth_mgr.deactivate.assert_called_once()
        # Should restore audio mute
        agent.set_volume.assert_called_with(mute=False)
        # Should turn off displays via DPMS
        agent.turn_off_displays.assert_called_once()
        # MUST NOT wake displays
        assert not agent.wake_displays.called
        # Should reset timer
        assert agent._stealth_offline_since is None


def test_agent_offline_watchdog_resets_on_reconnect():
    import time

    from agent import PCControlAgent

    with patch.object(PCControlAgent, "__init__", lambda self: None):
        agent = PCControlAgent()
        agent.config = {"stealth_mode": {"offline_timeout_minutes": 10}}
        agent.stealth_mgr = MagicMock()
        agent.stealth_mgr.is_active.return_value = True
        agent.turn_off_displays = MagicMock()
        agent.wake_displays = MagicMock()

        # Connection restored
        agent.mqtt_online = True
        agent._stealth_offline_since = time.time() - 300

        agent.check_stealth_offline_watchdog()

        # Timer should be reset, no deactivation
        assert agent._stealth_offline_since is None
        assert not agent.stealth_mgr.deactivate.called
        assert not agent.turn_off_displays.called


def test_agent_check_stealth_process_exit_publishes_event_and_telemetry():
    import json

    from agent import TOPIC_STATUS, PCControlAgent

    with patch.object(PCControlAgent, "__init__", lambda self: None):
        agent = PCControlAgent()
        agent.stealth_mgr = MagicMock()
        agent.stealth_mgr.is_active.return_value = False
        agent.stealth_mgr.mute_audio = True
        agent._stealth_is_active = True
        agent._prev_mute_state = False
        agent._stealth_offline_since = None
        agent.boot_id = "test-boot-123"
        agent.get_session_state = MagicMock(return_value="unlocked")
        agent.set_volume = MagicMock()
        agent.wake_displays = MagicMock()
        agent.publish_telemetry = MagicMock()
        agent.mqtt = MagicMock()

        agent.check_stealth_process_exit()

        assert agent._stealth_is_active is False
        assert agent._prev_mute_state is None
        agent.set_volume.assert_called_with(mute=False)
        agent.wake_displays.assert_called_once()
        agent.publish_telemetry.assert_called_once()
        assert agent.mqtt.publish.called

        topic = agent.mqtt.publish.call_args[0][0]
        payload = json.loads(agent.mqtt.publish.call_args[0][1])
        assert topic == TOPIC_STATUS
        assert payload["event"] == "stealth_exit"
        assert payload["reason"] == "local_hotkey"
        assert payload["stealth_mode"] is False


def test_bot_on_stealth_exit_updates_card_and_sends_notification():
    uid = 12345
    ui = TelegramBotApi("token")
    ui.send_message = MagicMock()

    monitoring = MagicMock()
    monitoring.latest_telemetry = {"stealth_mode": True}
    app = PcControlBotApp.create_for_tests(
        allowed_user_id=uid,
        ui=ui,
        monitoring=monitoring,
        active_stealth_card=(uid, 999),
    )

    app.mqtt_dispatcher.on_stealth_exit({"reason": "local_hotkey"})

    # Check that latest_telemetry was updated
    assert app.monitoring.latest_telemetry["stealth_mode"] is False
    # Check that active_stealth_card was cleared
    assert app.active_stealth_card is None

    # Check calls to ui.send_message:
    # 1. Edit card 999 with stealth_menu_markup(active=False)
    # 2. Send push notification to uid
    assert ui.send_message.call_count == 2

    first_call = ui.send_message.call_args_list[0]
    assert first_call[0][0] == uid
    assert first_call[1]["message_id"] == 999
    markup = first_call[1]["reply_markup"]
    buttons = [btn for row in markup["inline_keyboard"] for btn in row]
    assert any(b.get("callback_data") == "stealth_on" for b in buttons)

    second_call = ui.send_message.call_args_list[1]
    assert second_call[0][0] == uid
    assert "отключен локально" in second_call[0][1]


def test_bot_on_stealth_exit_fallback_when_no_card():
    uid = 12345
    ui = TelegramBotApi("token")
    ui.send_message = MagicMock()

    monitoring = MagicMock()
    monitoring.latest_telemetry = {"stealth_mode": True}
    app = PcControlBotApp.create_for_tests(
        allowed_user_id=uid,
        ui=ui,
        monitoring=monitoring,
        active_stealth_card=None,
    )

    app.mqtt_dispatcher.on_stealth_exit()

    assert ui.send_message.call_count == 1
    call = ui.send_message.call_args_list[0]
    assert call[0][0] == uid
    assert "отключен локально" in call[0][1]
    markup = call[1]["reply_markup"]
    buttons = [btn for row in markup["inline_keyboard"] for btn in row]
    assert any(b.get("callback_data") == "stealth_on" for b in buttons)


