"""Behavioral tests for boot_agent.py and agent.py main loops and shutdown paths."""

from __future__ import annotations

import queue
import threading
import time
from unittest.mock import MagicMock, patch

import pytest

import agent
import boot_agent

pytestmark = pytest.mark.windows


def test_boot_agent_shutdown_window_message_and_run_loop() -> None:
    sa = boot_agent.SystemAgent.__new__(boot_agent.SystemAgent)
    sa.config = {"telemetry_interval_seconds": 5}
    sa.mqtt = MagicMock()
    pub_info = MagicMock()
    sa.mqtt.publish.return_value = pub_info
    sa.mqtt_online = True
    sa.stop_event = threading.Event()
    sa.command_queue = queue.Queue()
    sa.command_queue.put({"action": "telemetry", "id": "c1"})
    sa.boot_id = "sys-test"
    sa.ensure_mqtt_connection = MagicMock()
    sa.process_command = MagicMock(side_effect=lambda _cmd: sa.stop_event.set())
    sa.publish_status = MagicMock()
    sa.collect_telemetry = MagicMock(return_value={"cpu": 10})
    sa._ensure_hosts_mapping = MagicMock()
    sa._start_shutdown_watcher = MagicMock()
    sa._shutdown_action_executor = MagicMock()
    sa._turn_off_led_esp = MagicMock()
    sa.connect_with_retry = MagicMock(return_value=True)

    with (
        patch("boot_agent.psutil.cpu_percent"),
        patch("boot_agent.time.sleep"),
    ):
        assert sa._handle_shutdown_window_message(1, 0x0016, 1, 0, default_handler=lambda *_a: 99) == 0
        assert sa._shutdown_detected is True
        assert sa._handle_shutdown_window_message(1, 0x9999, 0, 0, default_handler=lambda *_a: 42) == 42
        sa.stop_event.clear()
        sa.run()

    sa.process_command.assert_called_once()
    sa.publish_status.assert_called()
    sa.collect_telemetry.assert_called()
    sa._shutdown_action_executor.assert_called_once()
    assert sa._turn_off_led_esp.call_count == 2
    sa.mqtt.loop_stop.assert_called_once()
    sa.mqtt.disconnect.assert_called_once()


def test_boot_agent_run_returns_when_connect_fails_and_main_lifecycle() -> None:
    sa = boot_agent.SystemAgent.__new__(boot_agent.SystemAgent)
    sa.config = {}
    sa.mqtt = MagicMock()
    sa.stop_event = threading.Event()
    sa._ensure_hosts_mapping = MagicMock()
    sa._start_shutdown_watcher = MagicMock()
    sa._shutdown_action_executor = MagicMock()
    sa._turn_off_led_esp = MagicMock()
    sa.connect_with_retry = MagicMock(return_value=False)

    with (
        patch("boot_agent.psutil.cpu_percent"),
        patch("boot_agent.time.sleep"),
    ):
        sa.run()
    sa.mqtt.loop_start.assert_not_called()

    fake_agent = MagicMock()
    fake_agent.stop_event = threading.Event()
    with (
        patch("boot_agent.ensure_env_loaded"),
        patch("boot_agent.acquire_single_instance", return_value=77),
        patch("boot_agent.SystemAgent", return_value=fake_agent),
        patch("boot_agent.signal.signal"),
        patch("boot_agent.release_single_instance") as rel,
    ):
        boot_agent.main()
    fake_agent.run.assert_called_once()
    rel.assert_called_once_with(77)


def test_desktop_agent_prune_activity_db_cases() -> None:
    ag = agent.PCControlAgent.__new__(agent.PCControlAgent)
    ag.config = {"activity_logging": {"retention_days": False}}
    assert ag._prune_activity_db_if_due(force=True) == 0

    ag.config = {"activity_logging": {"retention_days": "bad"}}
    assert ag._prune_activity_db_if_due(force=True) == 0

    ag.config = {"activity_logging": {"retention_days": 0}}
    assert ag._prune_activity_db_if_due(force=True) == 0

    ag.config = {"activity_logging": {"retention_days": 15}}
    fake_db = MagicMock()
    fake_db.prune_old_sessions.return_value = 3
    with patch("core.activity_db.get_activity_db", return_value=fake_db):
        assert ag._prune_activity_db_if_due(force=True) == 3
    # Non-forced call within 24h returns 0 without hitting DB
    assert ag._prune_activity_db_if_due(force=False) == 0

    with patch("core.activity_db.get_activity_db", side_effect=RuntimeError("db down")):
        assert ag._prune_activity_db_if_due(force=True) == 0


def test_desktop_agent_main_loop_iteration_and_run_lifecycle() -> None:
    ag = agent.PCControlAgent.__new__(agent.PCControlAgent)
    ag.config = {"telemetry_interval_seconds": 10}
    ag.state_lock = threading.Lock()
    ag.stop_event = threading.Event()
    ag.command_queue = queue.Queue()
    ag.command_queue.put({"action": "ping", "id": "p1"})
    ag.mqtt_online = True
    ag.in_pc_control_chat = True
    ag.mqtt = MagicMock()
    ag.media_manager = MagicMock()
    ag.sensor_helper = MagicMock()
    ag.activity_tracker = MagicMock()
    ag.antigravity_service = MagicMock()
    ag.fast_watcher_thread = None
    ag.ensure_mqtt_connection = MagicMock()
    ag.check_stealth_offline_watchdog = MagicMock()
    ag.check_stealth_process_exit = MagicMock()
    ag.process_command = MagicMock()
    ag.publish_telemetry = MagicMock()
    ag.publish_status = MagicMock()
    ag._prune_activity_db_if_due = MagicMock()
    ag._shutdown_action_executor = MagicMock()
    ag._shutdown_aux_executor = MagicMock()

    next_t = ag._run_main_loop_iteration(10, 0.0)
    assert next_t > time.time()
    ag.process_command.assert_called_once()
    ag.publish_telemetry.assert_called_once()
    ag.publish_status.assert_called_once()

    # Full run() connect->stop path
    ag._start_background_services = MagicMock()
    ag.connect_with_retry = MagicMock(return_value=True)
    ag._flush_active_activity_session = MagicMock()
    ag._publish_exit_notifications = MagicMock()
    ag.stop_event.set()
    with patch("core.activity_db.close_activity_db"):
        ag.run()
    ag._flush_active_activity_session.assert_called_once()
    ag._publish_exit_notifications.assert_called_once()
    ag.media_manager.stop.assert_called_once()
    ag.antigravity_service.stop.assert_called_once()

    # main() acquires mutex, calls run, releases mutex
    fake_ag = MagicMock()
    fake_ag.stop_event = threading.Event()
    fake_k32 = MagicMock()
    with (
        patch("agent.ensure_env_loaded"),
        patch("agent.acquire_single_instance", return_value=99),
        patch("agent.PCControlAgent", return_value=fake_ag),
        patch("agent.signal.signal"),
        patch("desktop.agent_bootstrap.ctypes.WinDLL", create=True, return_value=fake_k32),
    ):
        agent.main()
    fake_ag.run.assert_called_once()
    fake_k32.ReleaseMutex.assert_called_once_with(99)
    fake_k32.CloseHandle.assert_called_once_with(99)


def test_system_agent_config_validation_and_env_overrides(tmp_path, monkeypatch):
    import boot_agent

    missing_cfg = tmp_path / "missing.json"
    monkeypatch.setattr(boot_agent, "CONFIG_PATH", missing_cfg)
    monkeypatch.setattr(boot_agent, "ensure_env_loaded", lambda: None)
    with pytest.raises(SystemExit):
        boot_agent.SystemAgent()

    bad_cfg = tmp_path / "bad.json"
    bad_cfg.write_text("{invalid", encoding="utf-8")
    monkeypatch.setattr(boot_agent, "CONFIG_PATH", bad_cfg)
    with pytest.raises(SystemExit):
        boot_agent.SystemAgent()

    valid_cfg = tmp_path / "config.json"
    valid_cfg.write_text('{"mqtt": {}}', encoding="utf-8")
    monkeypatch.setattr(boot_agent, "CONFIG_PATH", valid_cfg)
    monkeypatch.setenv("MQTT_HOST", "broker.local")
    monkeypatch.setenv("MQTT_PORT", "1883")
    monkeypatch.setenv("MQTT_FALLBACK_IP", "10.0.0.2")
    monkeypatch.setenv("MQTT_USERNAME", "sys")
    monkeypatch.setenv("MQTT_PASSWORD", "pw")
    monkeypatch.setenv("WINDOWS_PASSWORD", "winpw")
    monkeypatch.setattr(boot_agent.SystemAgent, "load_state", lambda self: None)
    monkeypatch.setattr(boot_agent.SystemAgent, "setup_mqtt_client", lambda self: None)
    sa = boot_agent.SystemAgent()
    assert sa.config["mqtt"]["host"] == "broker.local"
    assert sa.config["mqtt"]["port"] == 1883
    assert sa.config["mqtt"]["fallback_ip"] == "10.0.0.2"
    assert sa.config["unlock"]["password"] == "winpw"


def test_system_agent_connect_shutdown_and_run_loop():
    import queue

    import boot_agent

    sa = boot_agent.SystemAgent.__new__(boot_agent.SystemAgent)
    sa.config = {"mqtt": {"host": "broker.local", "port": 1883}, "telemetry_interval_seconds": 10}
    sa.stop_event = threading.Event()
    sa.mqtt = MagicMock()
    sa.mqtt._connect_timeout = None
    sa.mqtt.connect.side_effect = [OSError("down"), None]
    sa.stop_event.wait = MagicMock(return_value=False)
    assert sa.connect_with_retry(max_attempts=2, timeout_per_attempt=5) is True
    sa.mqtt.connect.side_effect = OSError("always down")
    assert sa.connect_with_retry(max_attempts=1, timeout_per_attempt=5) is False

    fake_con = MagicMock(WM_QUERYENDSESSION=17, WM_ENDSESSION=22)
    with patch.dict("sys.modules", {"win32con": fake_con}):
        assert sa._handle_shutdown_window_message(0, 17, 0, 0) == 1
        assert sa._handle_shutdown_window_message(0, 22, 0, 0) == 0
        assert sa._handle_shutdown_window_message(0, 22, 1, 0x80000000) == 0
        default_cb = MagicMock(return_value=9)
        assert sa._handle_shutdown_window_message(0, 999, 0, 0, default_handler=default_cb) == 9
        sa._turn_off_led_esp = MagicMock()
        with patch("boot_agent.time.sleep"):
            assert sa._handle_shutdown_window_message(0, 22, 1, 0) == 0
        assert sa._shutdown_detected is True
        assert sa.stop_event.is_set() is True

    sa.stop_event = threading.Event()
    sa.command_queue = queue.Queue()
    sa.command_queue.put({"id": "c1", "action": "telemetry"})
    sa.mqtt_online = True
    sa._ensure_hosts_mapping = MagicMock()
    sa._start_shutdown_watcher = MagicMock()
    sa.connect_with_retry = MagicMock(return_value=True)
    sa.ensure_mqtt_connection = MagicMock()
    sa.process_command = MagicMock(side_effect=lambda _cmd: sa.stop_event.set())
    sa.publish_status = MagicMock()
    sa.collect_telemetry = MagicMock(return_value={"ok": True})
    sa._shutdown_action_executor = MagicMock()
    sa._turn_off_led_esp = MagicMock()
    with patch("boot_agent.time.sleep"):
        sa.run()
    sa.process_command.assert_called_once()
    sa.publish_status.assert_called_once()
    sa.collect_telemetry.assert_called_once()
    sa.mqtt.loop_stop.assert_called_once()
    sa.mqtt.disconnect.assert_called_once()

    sa.stop_event = threading.Event()
    sa.command_queue = queue.Queue()
    sa.publish_status = MagicMock(side_effect=RuntimeError("status boom"))
    sa.collect_telemetry = MagicMock(side_effect=RuntimeError("tel boom"))
    sa.ensure_mqtt_connection = MagicMock(side_effect=[None, RuntimeError("loop boom")])
    sa.stop_event.wait = MagicMock(side_effect=lambda _s: sa.stop_event.set())
    with patch("boot_agent.time.sleep"):
        sa.run()
    sa.publish_status.assert_called_once()
    sa.collect_telemetry.assert_called_once()


def test_desktop_agent_state_media_and_loop_resilience(tmp_path, monkeypatch):
    import agent

    state_file = tmp_path / "state.json"
    monkeypatch.setattr(agent, "STATE_PATH", state_file)
    ag = agent.PCControlAgent.__new__(agent.PCControlAgent)
    ag.processed_ids = ["prev"]
    ag.load_state()
    assert ag.processed_ids == []

    state_file.write_text("{corrupt", encoding="utf-8")
    ag.processed_ids = ["keep"]
    ag.load_state()
    assert ag.processed_ids == ["keep"]

    state_file.write_text('{"processed_ids": ["a", "b"]}', encoding="utf-8")
    ag.load_state()
    assert ag.processed_ids == ["a", "b"]

    ag.mqtt_online = False
    ag.mqtt = MagicMock()
    ag.publish_media_status({"title": "Song", "is_playing": True})
    ag.mqtt.publish.assert_not_called()

    ag.mqtt_online = True
    ag.publish_media_status({"title": "Song", "is_playing": True})
    ag.mqtt.publish.assert_called_once()

    ag.state_lock = threading.Lock()
    ag.command_queue = MagicMock()
    ag.command_queue.get.side_effect = __import__("queue").Empty()
    ag.stop_event = threading.Event()
    ag.config = {"telemetry_interval_seconds": 10}
    ag.ensure_mqtt_connection = MagicMock()
    ag.check_stealth_offline_watchdog = MagicMock()
    ag.check_stealth_process_exit = MagicMock()
    ag.publish_telemetry = MagicMock(side_effect=RuntimeError("tel boom"))
    ag.publish_status = MagicMock(side_effect=RuntimeError("status boom"))
    ag._prune_activity_db_if_due = MagicMock()
    ag._run_main_loop_iteration(10, 0.0)
    ag.publish_telemetry.assert_called_once()
    ag.publish_status.assert_called_once()
