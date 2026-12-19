"""Tests for Windows desktop/boot agent MQTT watchdogs and paho sockpair resilience."""

import json
import os
import subprocess
import sys
import threading
from pathlib import Path
from unittest.mock import MagicMock, patch

import paho.mqtt.client as mqtt
import pytest

from core.mqtt_fallback import patch_paho_sockpair

pytestmark = pytest.mark.windows


def test_patch_paho_sockpair_catches_winerror_10054_and_1236():
    orig_loop = mqtt.Client._loop
    orig_packet_queue = mqtt.Client._packet_queue
    orig_flag = getattr(mqtt.Client, "_sockpair_patched", False)

    def failing_loop(self, timeout=1.0):
        raise ConnectionResetError(10054, "WinError 10054")

    def failing_packet_queue(self, command, packet, mid=0, qos=0, info=None):
        err = OSError("The network connection was aborted by the local system")
        err.winerror = 1236
        raise err

    try:
        mqtt.Client._sockpair_patched = False
        mqtt.Client._loop = failing_loop
        mqtt.Client._packet_queue = failing_packet_queue
        patch_paho_sockpair()
        assert mqtt.Client._sockpair_patched is True

        client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
        assert client._loop(1.0) == mqtt.MQTT_ERR_CONN_LOST
        assert client._packet_queue(mqtt.PUBLISH, b"dummy", 1, 0, None) == mqtt.MQTT_ERR_NO_CONN
    finally:
        mqtt.Client._loop = orig_loop
        mqtt.Client._packet_queue = orig_packet_queue
        mqtt.Client._sockpair_patched = orig_flag


def test_boot_agent_watchdog_reconnects_when_offline_or_thread_dead():
    import boot_agent

    agent = boot_agent.SystemAgent.__new__(boot_agent.SystemAgent)
    agent.config = {"mqtt": {"host": "127.0.0.1", "port": 1883, "username": "u", "password": "p"}}
    agent.stop_event = threading.Event()
    agent.mqtt_online = False
    agent._last_reconnect_attempt = 0.0

    setup_called = False
    connect_called = False

    def mock_setup():
        nonlocal setup_called
        setup_called = True
        agent.mqtt = MagicMock()
        agent.mqtt._thread = None
        agent.mqtt.is_connected.return_value = False

    def mock_connect(max_attempts=None, timeout_per_attempt=20):
        nonlocal connect_called
        connect_called = True
        agent.mqtt_online = True
        return True

    agent.setup_mqtt_client = mock_setup
    agent.connect_with_retry = mock_connect
    agent.mqtt = MagicMock()
    agent.mqtt._thread = None
    agent.mqtt.is_connected.return_value = False

    agent.ensure_mqtt_connection()
    assert setup_called is True
    assert connect_called is True
    assert agent.mqtt.loop_start.called


def test_desktop_agent_watchdog_reconnects_when_offline_or_thread_dead():
    import agent as desktop_agent_mod

    agent = desktop_agent_mod.PCControlAgent.__new__(desktop_agent_mod.PCControlAgent)
    agent.config = {"mqtt": {"host": "127.0.0.1", "port": 1883, "username": "u", "password": "p"}}
    agent.stop_event = threading.Event()
    agent.mqtt_online = False
    agent._last_reconnect_attempt = 0.0

    setup_called = False
    connect_called = False

    def mock_setup():
        nonlocal setup_called
        setup_called = True
        agent.mqtt = MagicMock()
        agent.mqtt._thread = None
        agent.mqtt.is_connected.return_value = False

    def mock_connect(max_attempts=None, timeout_per_attempt=20):
        nonlocal connect_called
        connect_called = True
        agent.mqtt_online = True
        return True

    agent.setup_mqtt_client = mock_setup
    agent.connect_with_retry = mock_connect
    agent.mqtt = MagicMock()
    agent.mqtt._thread = None
    agent.mqtt.is_connected.return_value = False

    agent.ensure_mqtt_connection()
    assert setup_called is True
    assert connect_called is True
    assert agent.mqtt.loop_start.called


def test_patch_paho_sockpair_preserves_reconnect_state_and_pops_orphaned_packet():
    patch_paho_sockpair()
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="sockpair-resilience-test")
    conn_state = getattr(mqtt, "_ConnectionState", None)
    if conn_state is not None:
        client._state = conn_state.MQTT_CS_CONNECTED

    fake_sock = MagicMock()
    fake_sock.pending.return_value = 0
    client._sock = fake_sock
    broken_reader = MagicMock()
    broken_reader.recv.side_effect = ConnectionResetError(10054, "Connection reset by peer")
    client._sockpairR = broken_reader
    broken_writer = MagicMock()
    broken_writer.send.side_effect = ConnectionResetError(10054, "Connection reset by peer")
    client._sockpairW = broken_writer

    with patch("paho.mqtt.client.select.select", return_value=([broken_reader], [], [])):
        client.disconnect = MagicMock()
        rc = client._loop(timeout=0.1)

    assert rc == mqtt.MQTT_ERR_CONN_LOST
    client.disconnect.assert_not_called()
    if conn_state is not None:
        assert client._state == conn_state.MQTT_CS_CONNECTION_LOST
    assert client._sock is None
    assert client._sockpairW is None

    # Re-arm broken writer for _packet_queue failure and confirm queued packet is rolled back
    client._sock = MagicMock()
    client._sockpairR = MagicMock()
    client._sockpairW = broken_writer
    client._out_packet.clear()
    info = mqtt.MQTTMessageInfo(42)

    rc_pub = client._packet_queue(0x30, b"payload", mid=42, qos=1, info=info)
    assert rc_pub == mqtt.MQTT_ERR_NO_CONN
    assert len(client._out_packet) == 0
    assert info.rc == mqtt.MQTT_ERR_NO_CONN


def test_system_agent_exits_when_mqtt_config_invalid(tmp_path, monkeypatch):
    import boot_agent

    bad_host_cfg = tmp_path / "bad_host.json"
    bad_host_cfg.write_text(json.dumps({"mqtt": {"port": 8883}}), encoding="utf-8")
    with monkeypatch.context() as env:
        env.setenv("MQTT_HOST", "")
        env.setattr(boot_agent, "CONFIG_PATH", bad_host_cfg)
        with pytest.raises(SystemExit) as exc_info:
            boot_agent.SystemAgent()
        assert exc_info.value.code == 1

    bad_port_cfg = tmp_path / "bad_port.json"
    bad_port_cfg.write_text(json.dumps({"mqtt": {"host": "127.0.0.1", "port": 70000}}), encoding="utf-8")
    with monkeypatch.context() as env:
        env.delenv("MQTT_PORT", raising=False)
        env.setattr(boot_agent, "CONFIG_PATH", bad_port_cfg)
        with pytest.raises(SystemExit) as exc_info2:
            boot_agent.SystemAgent()
        assert exc_info2.value.code == 1


@pytest.mark.skipif(sys.platform != "win32", reason="Windows drops empty values when restoring os.environ")
def test_agent_environment_overrides_preserve_git_subprocess_environment():
    env = {**os.environ, "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "pccontrol.testvalue", "GIT_CONFIG_VALUE_0": ""}
    root = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [
            sys.executable, "-u", "-m", "pytest", "-q",
            "tests/test_agent_mqtt_watchdog.py::test_system_agent_exits_when_mqtt_config_invalid",
            "tests/test_antigravity_engine.py::test_service_overview_switch_warmup_and_settings",
            "tests/test_antigravity_engine.py::test_launch_ide_raises_runtime_error_when_binary_missing",
            "tests/test_bot_runtime.py::test_auto_backup_and_gitignore_exclude_secrets_and_firmware_builds",
        ],
        cwd=root, env=env, capture_output=True, encoding="utf-8", timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_system_agent_ensure_mqtt_connection_clears_online_and_bounds_connect():
    import boot_agent

    sa = boot_agent.SystemAgent.__new__(boot_agent.SystemAgent)
    sa.mqtt = MagicMock()
    sa.mqtt._thread = MagicMock()
    sa.mqtt._thread.is_alive.return_value = False
    sa.mqtt_online = True
    sa._last_reconnect_attempt = 0.0

    with patch.object(sa, "setup_mqtt_client") as mock_setup, \
         patch.object(sa, "connect_with_retry", return_value=False) as mock_conn:
        sa.ensure_mqtt_connection()

    assert sa.mqtt_online is False
    mock_setup.assert_called_once()
    mock_conn.assert_called_once_with(max_attempts=1, timeout_per_attempt=5)


def test_desktop_agent_ensure_mqtt_connection_clears_online_and_bounds_connect():
    from agent import PCControlAgent

    with patch.object(PCControlAgent, "__init__", lambda self: None):
        da = PCControlAgent()
        da.mqtt = MagicMock()
        da.mqtt._thread = MagicMock()
        da.mqtt._thread.is_alive.return_value = False
        da.mqtt_online = True
        da._last_reconnect_attempt = 0.0

        with patch.object(da, "setup_mqtt_client") as mock_setup, \
             patch.object(da, "connect_with_retry", return_value=False) as mock_conn:
            da.ensure_mqtt_connection()

        assert da.mqtt_online is False
        mock_setup.assert_called_once()
        mock_conn.assert_called_once_with(max_attempts=1, timeout_per_attempt=5)


def test_foreground_watcher_retries_after_three_resolve_failures_with_backoff(monkeypatch):
    import threading

    from desktop import foreground_watcher

    stop_event = threading.Event()
    calls = []
    clock = [100.0]

    class _FakeStopEvent:
        def __init__(self):
            self.ticks = 0

        def is_set(self):
            return stop_event.is_set()

        def wait(self, timeout):
            clock[0] += 1.0
            self.ticks += 1
            if self.ticks > 20:
                stop_event.set()
            return False

    agent_obj = MagicMock()
    agent_obj.stop_event = _FakeStopEvent()
    agent_obj.state_lock = threading.Lock()
    agent_obj.get_foreground_window_safe.return_value = 777

    def fake_resolve(hwnd):
        calls.append(hwnd)
        if len(calls) < 4:
            return (None, None, None)
        stop_event.set()
        return (r"C:\Apps\demo.exe", "demo.exe", "Demo Window")

    import agent as agent_mod

    monkeypatch.setattr(foreground_watcher.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(foreground_watcher, "resolve_hwnd_app_info", fake_resolve)
    monkeypatch.setattr(agent_mod, "resolve_hwnd_app_info", fake_resolve, raising=False)
    monkeypatch.setattr(foreground_watcher, "is_telegram_control_chat", lambda *_a: False)
    monkeypatch.setattr(agent_mod, "is_telegram_control_chat", lambda *_a: False, raising=False)

    foreground_watcher.run_fast_foreground_watcher(agent_obj)

    assert len(calls) == 4
    agent_obj._handle_active_app_change.assert_called_once_with(r"C:\Apps\demo.exe", "demo.exe", "Demo Window")
