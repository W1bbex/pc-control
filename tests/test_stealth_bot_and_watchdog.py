"""Tests for stealth watchdog, exit-reason sync, MQTT/router hooks, and manager edge cases."""

import json
import subprocess
import threading
import time
from unittest.mock import MagicMock, patch

import pytest

from core.stealth_guard import StealthManager
from desktop.stealth import StealthMixin
from vds_bot.bot import PcControlBotApp
from vds_bot.telegram_client import TelegramBotApi

pytestmark = pytest.mark.windows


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
    mock_sock.connect.side_effect = TimeoutError("Timed out")
    with patch("core.stealth_process.socket.socket", return_value=mock_sock):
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


def test_stealth_process_stop_errors_and_network_watchdog_transitions():
    from types import SimpleNamespace

    from core import stealth_process

    proc = MagicMock()
    proc.stdin.write.side_effect = OSError("broken pipe")
    proc.stdin.close.side_effect = OSError("already closed")
    proc.wait.side_effect = [
        subprocess.TimeoutExpired(cmd="overlay", timeout=2.0),
        subprocess.TimeoutExpired(cmd="overlay", timeout=1.0),
        OSError("wait failed"),
    ]
    stealth_process.stop_overlay_process(proc)
    proc.terminate.assert_called_once()
    proc.kill.assert_called_once()

    wait_calls = 0

    class _FakeStopped:
        def is_set(self) -> bool:
            return wait_calls >= 3

        def wait(self, _timeout: float) -> bool:
            nonlocal wait_calls
            wait_calls += 1
            return False

    overlay = SimpleNamespace(
        _stopped=_FakeStopped(),
        _offline_start_time=None,
        offline_timeout_seconds=10.0,
        stop=MagicMock(),
    )
    user32_mod = MagicMock()
    user32_mod.SendMessageTimeoutW.side_effect = RuntimeError("dpms fail")
    logger = MagicMock()

    with (
        patch.object(stealth_process, "check_network_connectivity", side_effect=[False, True, False]),
        patch.object(stealth_process.time, "time", side_effect=[100.0, 102.0, 105.0]),
    ):
        stealth_process.run_network_probe_loop(overlay, user32_mod, logger)

    assert overlay._offline_start_time == 105.0
    logger.info.assert_called_once()
    overlay.stop.assert_not_called()

    # Now verify offline timeout triggers DPMS retry (swallowing RuntimeError) and stops overlay
    overlay2 = SimpleNamespace(
        _stopped=SimpleNamespace(is_set=lambda: False, wait=lambda _t: False),
        _offline_start_time=50.0,
        offline_timeout_seconds=10.0,
        stop=MagicMock(),
    )
    with (
        patch.object(stealth_process, "check_network_connectivity", return_value=False),
        patch.object(stealth_process.time, "time", return_value=65.0),
    ):
        stealth_process.run_network_probe_loop(overlay2, user32_mod, logger)

    user32_mod.SendMessageTimeoutW.assert_called_once()
    overlay2.stop.assert_called_once_with(reason="network_offline")
