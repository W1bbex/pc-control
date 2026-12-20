import json
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

pytestmark = pytest.mark.windows

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))


import vds_bot.bot as bot_mod
from core.stealth_guard import StealthManager, parse_hotkey
from desktop.stealth import StealthMixin
from vds_bot.bot import PcControlBotApp
from vds_bot.telegram_ui import TelegramBotApi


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
    monkeypatch.setattr(bot_mod, "ALLOWED_USER_ID", uid)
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


def test_mqtt_gateway_emits_stealth_exit():
    import json

    from vds_bot.mqtt_gateway import TOPIC_DESKTOP_STATUS, MqttGateway

    gw = MqttGateway.__new__(MqttGateway)
    gw.client = MagicMock()
    gw.health = MagicMock()
    emitted = []
    gw._emit = lambda evt, data: emitted.append((evt, data))

    msg = MagicMock()
    msg.topic = TOPIC_DESKTOP_STATUS
    msg.retain = False
    msg.payload = json.dumps({"event": "stealth_exit", "reason": "local_hotkey"}).encode("utf-8")

    gw._on_message(gw.client, None, msg)

    assert any(e[0] == "stealth_exit" for e in emitted)
    stealth_evt = next(e for e in emitted if e[0] == "stealth_exit")
    assert stealth_evt[1]["reason"] == "local_hotkey"


def test_power_router_tracks_active_stealth_card():
    from vds_bot.routers.power_router import route_power_callback

    uid = 12345
    ui = TelegramBotApi("token")
    ui.answer_callback = MagicMock()
    ui.send_message = MagicMock(return_value={"message_id": 777})
    mqtt = MagicMock()
    mqtt.desktop_status = "online"

    monitoring = MagicMock()
    monitoring.latest_telemetry = {"stealth_mode": False}
    app = PcControlBotApp.create_for_tests(
        allowed_user_id=uid,
        ui=ui,
        mqtt=mqtt,
        monitoring=monitoring,
        active_stealth_card=None,
    )

    # Test stealth_on callback
    handled = route_power_callback(app, "stealth_on", uid, 50, "cb_id_1")
    assert handled is True
    assert app.active_stealth_card == (uid, 777)

    # Test stealth_off callback
    handled_off = route_power_callback(app, "stealth_off", uid, 777, "cb_id_2")
    assert handled_off is True
    assert app.active_stealth_card is None


def test_check_network_connectivity_closes_socket_on_timeout():
    from core.stealth_guard import check_network_connectivity

    mock_sock = MagicMock()
    mock_sock.connect.side_effect = socket.timeout("Timed out")
    with patch("core.stealth_guard.socket.socket", return_value=mock_sock):
        assert check_network_connectivity(timeout=0.1) is False
        assert mock_sock.close.called


def test_stealth_manager_deactivate_kills_unresponsive_process():
    import threading

    mgr = StealthManager.__new__(StealthManager)
    mgr._lock = threading.Lock()
    mock_proc = MagicMock()
    mock_proc.stdin = MagicMock()
    mock_proc.poll.return_value = None
    mock_proc.wait.side_effect = [
        subprocess.TimeoutExpired(cmd="overlay", timeout=2.0),
        subprocess.TimeoutExpired(cmd="overlay", timeout=1.0),
        0,
    ]
    mgr._process = mock_proc

    assert mgr.deactivate() is True
    assert mock_proc.terminate.called
    assert mock_proc.kill.called
    assert mgr._process is None


def test_desktop_stealth_publishes_exit_reason_from_manager():
    from desktop.stealth import StealthMixin

    agent = StealthMixin()
    agent.stealth_mgr = MagicMock()
    agent.stealth_mgr.is_active.return_value = False
    agent.stealth_mgr.get_last_exit_reason.return_value = "emergency_escape"
    agent.stealth_mgr.mute_audio = False
    agent._stealth_is_active = True
    agent._prev_mute_state = None
    agent.wake_displays = MagicMock()
    agent.publish_telemetry = MagicMock()
    agent.get_session_seconds = MagicMock(return_value=123)
    agent.mqtt = MagicMock()

    agent.check_stealth_process_exit()
    assert agent.mqtt.publish.called
    payload = json.loads(agent.mqtt.publish.call_args[0][1])
    assert payload["event"] == "stealth_exit"
    assert payload["reason"] == "emergency_escape"


def test_stealth_manager_deactivate_unclips_cursor():
    mgr = StealthManager()
    mgr._process = None

    with patch("core.stealth_guard.user32") as mock_user32:
        mock_user32.ShowCursor.return_value = 0
        mgr.deactivate()
        mock_user32.ClipCursor.assert_called_with(None)


def test_stealth_manager_preserves_zero_offline_timeout_and_locks_get_status():
    cfg = {
        "stealth_mode": {
            "secret_hotkey": "Win+W+1",
            "watchdog_timeout_minutes": 60,
            "offline_timeout_minutes": 10,
        }
    }
    mgr = StealthManager(cfg)
    mock_lock = MagicMock()
    mock_lock.__enter__ = MagicMock(return_value=None)
    mock_lock.__exit__ = MagicMock(return_value=False)
    mgr._lock = mock_lock

    with patch("subprocess.Popen") as mock_popen:
        proc = MagicMock()
        proc.poll.return_value = None
        proc.pid = 4321
        mock_popen.return_value = proc

        assert mgr.activate(offline_timeout_minutes=0) is True
        cmd = mock_popen.call_args[0][0]
        assert cmd[cmd.index("--offline-timeout") + 1] == "0"

        status = mgr.get_status()
        assert status["active"] is True
        assert status["pid"] == 4321
        assert mock_lock.__enter__.call_count >= 2


def test_desktop_stealth_skips_wake_displays_on_network_offline_exit():
    from desktop.stealth import StealthMixin

    agent = StealthMixin()
    agent.stealth_mgr = MagicMock()
    agent.stealth_mgr.is_active.return_value = False
    agent.stealth_mgr.get_last_exit_reason.return_value = "network_offline"
    agent.stealth_mgr.mute_audio = False
    agent._stealth_is_active = True
    agent._prev_mute_state = None
    agent.wake_displays = MagicMock()
    agent.publish_telemetry = MagicMock()
    agent.get_session_seconds = MagicMock(return_value=10)
    agent.mqtt = MagicMock()

    agent.check_stealth_process_exit()
    agent.wake_displays.assert_not_called()


def test_system_telemetry_without_stealth_field_does_not_trigger_telemetry_diff(tmp_path):
    from types import SimpleNamespace

    from vds_bot.monitoring import MonitoringManager
    from vds_bot.mqtt_dispatcher import MqttDispatcher

    ui = MagicMock()
    monitoring = MonitoringManager(ui, MagicMock(), history_db_path=tmp_path / "telemetry.db")
    scheduler = MagicMock()
    scheduler.is_user_in_telegram_on_pc.return_value = False
    app = SimpleNamespace(
        ui=ui,
        allowed_user_id=12345,
        active_stealth_card=(12345, 777),
        last_stealth_exit_ts=0.0,
        monitoring=monitoring,
        scheduler=scheduler,
    )
    dispatcher = MqttDispatcher(app)

    # Desktop telemetry sets stealth_mode=True
    dispatcher.on_mqtt_event("telemetry", {"agent_mode": "desktop", "stealth_mode": True})
    assert monitoring.latest_telemetry["stealth_mode"] is True
    assert app.active_stealth_card == (12345, 777)
    app.ui.send_message.assert_not_called()

    # System telemetry lacks stealth_mode and must NOT fire telemetry_diff exit
    dispatcher.on_mqtt_event("telemetry", {"agent_mode": "system", "uptime_seconds": 100})
    assert app.active_stealth_card == (12345, 777)
    assert monitoring.latest_telemetry["stealth_mode"] is True
    app.ui.send_message.assert_not_called()


def test_desktop_telemetry_stealth_false_still_triggers_telemetry_diff(tmp_path):
    from types import SimpleNamespace

    from vds_bot.monitoring import MonitoringManager
    from vds_bot.mqtt_dispatcher import MqttDispatcher

    ui = MagicMock()
    monitoring = MonitoringManager(ui, MagicMock(), history_db_path=tmp_path / "telemetry.db")
    scheduler = MagicMock()
    scheduler.is_user_in_telegram_on_pc.return_value = False
    app = SimpleNamespace(
        ui=ui,
        allowed_user_id=12345,
        active_stealth_card=(12345, 777),
        last_stealth_exit_ts=0.0,
        monitoring=monitoring,
        scheduler=scheduler,
    )
    dispatcher = MqttDispatcher(app)

    dispatcher.on_mqtt_event("telemetry", {"agent_mode": "desktop", "stealth_mode": True})
    dispatcher.on_mqtt_event("telemetry", {"agent_mode": "desktop", "stealth_mode": False})

    assert app.active_stealth_card is None
    assert monitoring.latest_telemetry["stealth_mode"] is False
    assert app.ui.send_message.call_count == 2
    assert "telemetry_diff" in app.ui.send_message.call_args_list[0][0][1]


def test_stealth_guard_deactivate_releases_lock_before_process_wait():
    """Verify StealthManager.deactivate releases internal lock before calling wait/terminate on process."""
    from core.stealth_guard import StealthManager

    sm = StealthManager()
    mock_proc = MagicMock()
    mock_proc.poll.return_value = None

    lock_held_during_wait = []

    def fake_wait(timeout=None):
        lock_held_during_wait.append(sm._lock.acquire(blocking=False))
        if lock_held_during_wait[-1]:
            sm._lock.release()

    mock_proc.wait.side_effect = fake_wait
    sm._process = mock_proc

    ok = sm.deactivate()
    assert ok is True
    assert sm._process is None
    assert lock_held_during_wait == [True]  # Lock was free during wait!


def test_stealth_mode_idempotent_volume_mute():
    """Verify multiple stealth activations keep the original unmute state and restore it upon exit."""
    class DummyAgent(StealthMixin):
        def __init__(self):
            self.config = {"stealth_mode": {"offline_timeout_minutes": 10}}
            self.stealth_mgr = MagicMock()
            self.stealth_mgr.mute_audio = True
            self.stealth_mgr.turn_off_displays = False
            self.stealth_mgr.activate.return_value = True
            self.stealth_mgr.deactivate.return_value = True
            self.vol_state = {"percent": 75, "muted": False}

        def get_volume(self):
            return dict(self.vol_state)

        def set_volume(self, mute=None, percent=None, toggle=False):
            if mute is not None:
                self.vol_state["muted"] = bool(mute)
            return dict(self.vol_state)

    agent = DummyAgent()
    # First activation: mutes audio and records original muted=False
    res1 = agent.handle_stealth_action("on")
    assert res1["active"] is True
    assert agent.vol_state["muted"] is True
    assert agent._prev_mute_state is False

    # Second activation (duplicate "on" call): should preserve original False instead of overwriting with True
    res2 = agent.handle_stealth_action("on")
    assert res2["active"] is True
    assert agent._prev_mute_state is False

    # Exit stealth: restores unmuted state
    agent.handle_stealth_action("off")
    assert agent.vol_state["muted"] is False


def test_stealth_offline_watchdog_zero_timeout_disabled():
    """Verify offline_timeout_minutes: 0 disables emergency exit instead of forcing 60s exit."""
    class DummyAgent(StealthMixin):
        def __init__(self):
            self.config = {"stealth_mode": {"offline_timeout_minutes": 0}}
            self._stealth_is_active = True
            self._stealth_activating = False
            self.mqtt_online = False
            self.stealth_mgr = MagicMock()

    agent = DummyAgent()
    agent.check_stealth_offline_watchdog()
    # Watchdog should not start when timeout <= 0
    assert getattr(agent, "_stealth_offline_since", None) is None
    assert agent._stealth_is_active is True


def test_stealth_manager_handles_null_config_and_serializes_concurrent_actions():
    from core.stealth_guard import StealthManager
    from desktop.stealth import StealthMixin

    mgr = StealthManager({"stealth_mode": None})
    assert mgr.default_hotkey == "Win+W+1"

    class DummyStealth(StealthMixin):
        def __init__(self):
            self.config = {}
            self.stealth_mgr = MagicMock()
            self.stealth_mgr.mute_audio = True
            self.stealth_mgr.turn_off_displays = False
            self.stealth_mgr.activate.side_effect = lambda **kw: (time.sleep(0.05), True)[1]
            self._mute = False

        def get_volume(self):
            return {"muted": self._mute}

        def set_volume(self, mute=False):
            self._mute = bool(mute)

    host = DummyStealth()
    t1 = threading.Thread(target=host.handle_stealth_action, kwargs={"state": "on"})
    t2 = threading.Thread(target=host.handle_stealth_action, kwargs={"state": "on"})
    t1.start()
    t2.start()
    t1.join(timeout=2)
    t2.join(timeout=2)
    assert host._prev_mute_state is False


def test_stealth_manager_edge_states_and_errors(tmp_path, monkeypatch):
    from core import stealth_guard

    mgr = StealthManager({"stealth_mode": {"secret_hotkey": "Win+W+1"}})
    exited = MagicMock()
    exited.poll.return_value = 0
    mgr._process = exited
    assert mgr.is_active() is False

    running = MagicMock(pid=1234)
    running.poll.return_value = None
    mgr._process = running
    assert mgr.activate() is True

    mgr._process = None
    with patch("subprocess.Popen", side_effect=OSError("no python")):
        assert mgr.activate() is False
        assert mgr.toggle() is False

    with patch("subprocess.Popen", return_value=running):
        assert mgr.toggle() is True
    assert mgr.toggle() is False

    bad_reason = tmp_path / "exit.json"
    bad_reason.write_text("{broken", encoding="utf-8")
    monkeypatch.setattr(stealth_guard, "EXIT_REASON_FILE", bad_reason)
    assert mgr.get_last_exit_reason() == "local_hotkey"


def test_stealth_overlay_callbacks_and_connectivity(tmp_path, monkeypatch):
    from core import stealth_guard

    overlay = stealth_guard.StealthOverlay(hotkey="Win+W+1")
    assert overlay._mouse_callback(0, 0, 0) == 1
    with patch.object(stealth_guard, "user32") as mock_u32:
        mock_u32.CallNextHookEx.return_value = 7
        assert overlay._mouse_callback(-1, 0, 0) == 7
        assert overlay._keyboard_callback(-1, 0, 0) == 7

    assert overlay._advance_sequence_hotkey(0x5B, 1.0) is False
    assert overlay._advance_sequence_hotkey(ord("W"), 1.0) is False
    assert overlay._advance_sequence_hotkey(ord("W"), 10.0) is False

    with patch.object(stealth_guard, "write_json_atomic", side_effect=OSError("disk full")):
        overlay._persist_exit_reason("test", tmp_path / "x.json")
    overlay._stopped.set()
    overlay.stop("ignored")
    assert overlay.exit_reason == "unknown"

    with patch("socket.socket") as mock_sock:
        mock_sock.return_value = MagicMock()
        assert stealth_guard.check_network_connectivity(timeout=0.1) is True
