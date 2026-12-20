"""Behavioral tests for desktop sensors, os_events, and mqtt_runtime helpers."""

from __future__ import annotations

import io
import json
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from desktop import mqtt_runtime, os_events
from desktop.sensors import SensorHelper

pytestmark = pytest.mark.windows


def test_sensor_helper_start_missing_and_snapshot_retries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    missing = tmp_path / "missing.exe"
    helper = SensorHelper(missing)
    helper.start()
    assert helper.process is None

    # Valid admin snapshot file overrides empty latest
    snap_file = tmp_path / "admin-sensors.json"
    snap_file.write_text(json.dumps([{"name": "CPU", "value": 55}]), encoding="utf-8")
    monkeypatch.setattr(helper, "_find_admin_snapshot", lambda: snap_file)
    assert helper.snapshot() == [{"name": "CPU", "value": 55}]

    # Invalid JSON falls back to in-memory latest
    snap_file.write_text("{broken", encoding="utf-8")
    helper.latest = [{"name": "Fallback", "value": 1}]
    assert helper.snapshot() == [{"name": "Fallback", "value": 1}]

    # Stop with hanging process escalates to kill and closes streams
    proc = MagicMock()
    proc.poll.return_value = None
    proc.wait.side_effect = [subprocess.TimeoutExpired("s", 2), 0]
    proc.stdout = io.StringIO('[{"name":"GPU"}]\nbad-json\n')
    proc.stderr = io.StringIO("warn line\n")
    helper.process = proc
    helper._read_stdout()
    helper._read_stderr()
    assert helper.latest == [{"name": "GPU"}]
    helper.stop()
    proc.kill.assert_called_once()
    assert proc.stdout.closed and proc.stderr.closed

    # Stop when already None is a no-op
    helper.stop()


def test_sensor_helper_start_spawns_process_and_handles_error(tmp_path: Path) -> None:
    exe = tmp_path / "sensor.exe"
    exe.write_bytes(b"")
    helper = SensorHelper(exe)
    with patch("desktop.sensors.subprocess.Popen", side_effect=OSError("fail")):
        helper.start()
    assert helper.process is None

    fake_proc = MagicMock()
    fake_proc.stdout = io.StringIO("")
    fake_proc.stderr = io.StringIO("")
    with patch("desktop.sensors.subprocess.Popen", return_value=fake_proc):
        helper.start()
    assert helper.process is fake_proc
    helper.stop()


def test_os_events_screenshot_and_telegram_chat_detection(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_img = MagicMock()
    fake_img.width = 800
    fake_img.height = 600
    fake_img.convert.return_value = fake_img
    fake_img.save.side_effect = lambda buf, **_kw: buf.write(b"JPEGDATA")

    with patch("desktop.os_events.ImageGrab.grab", return_value=fake_img):
        payload, meta = os_events.capture_desktop_screenshot("cmd-1")
    hdr_len = int.from_bytes(payload[:4], "big")
    hdr = json.loads(payload[4 : 4 + hdr_len].decode("utf-8"))
    assert hdr["id"] == "cmd-1" and meta["bytes"] == len(b"JPEGDATA")

    with (
        patch("desktop.os_events.ImageGrab.grab", return_value=fake_img),
        pytest.raises(RuntimeError, match="safety limit"),
    ):
        os_events.capture_desktop_screenshot("cmd-2", max_payload_bytes=10)

    monkeypatch.setenv("TELEGRAM_BOT_USERNAME", "@my_pc_bot")
    assert os_events.is_telegram_control_chat(None, "title") is False
    assert os_events.is_telegram_control_chat("chrome.exe", "PC Control") is False
    assert os_events.is_telegram_control_chat("Telegram.exe", None) is False
    assert os_events.is_telegram_control_chat("AyuGram.exe", "Chat with my_pc_bot") is True
    assert os_events.is_telegram_control_chat("Telegram.exe", "PC Control Panel") is True

    monkeypatch.setattr(os_events.sys, "platform", "linux")
    assert os_events.resolve_hwnd_app_info(123) == (None, None, None)
    assert os_events.get_window_title(123) is None


def test_mqtt_runtime_connect_retry_and_shutdown_notice() -> None:
    agent = SimpleNamespace(
        config={"mqtt": {}},
        stop_event=threading.Event(),
        mqtt=MagicMock(),
    )
    assert mqtt_runtime.connect_mqtt_with_retry(agent) is False

    agent.config = {"mqtt": {"host": "broker.test", "port": 8883}}
    agent.mqtt.connect.side_effect = [OSError("net"), None]
    assert mqtt_runtime.connect_mqtt_with_retry(agent, max_attempts=3, timeout_per_attempt=2) is True
    assert agent.mqtt.connect.call_count == 2

    agent.mqtt.connect.side_effect = OSError("down")
    assert mqtt_runtime.connect_mqtt_with_retry(agent, max_attempts=2, timeout_per_attempt=2) is False

    pub_info = MagicMock()
    agent.mqtt.publish.return_value = pub_info
    mqtt_runtime.publish_agent_shutdown_notice(agent, cmd_id_prefix="test", wait_sleep_sec=0.0, include_graceful=True)
    assert agent.mqtt.publish.call_count == 2
    pub_info.wait_for_publish.assert_called_once()


def test_mqtt_runtime_media_command_validation_and_activity_error() -> None:
    agent = SimpleNamespace(
        media_manager=MagicMock(),
        remember_command=MagicMock(),
        is_command_processed=lambda _cid: False,
        mqtt=MagicMock(),
    )
    # Invalid JSON / non-dict / invalid expires
    mqtt_runtime.handle_media_command_payload(agent, "{bad")
    mqtt_runtime.handle_media_command_payload(agent, "[]")
    mqtt_runtime.handle_media_command_payload(agent, json.dumps({"action": "play", "expires": "nope"}))
    mqtt_runtime.handle_media_command_payload(agent, json.dumps({"action": "play", "expires": 1}))
    agent.media_manager.execute_command.assert_not_called()

    # Non-dict activity query publishes error response
    mqtt_runtime.handle_activity_query(agent, "[]")
    assert agent.mqtt.publish.called
    err_body = json.loads(agent.mqtt.publish.call_args.kwargs["payload"])
    assert "Expected JSON object" in err_body["error"]


def test_telemetry_helpers_and_os_events_win32_window_info(monkeypatch: pytest.MonkeyPatch) -> None:
    from desktop.telemetry import TelemetryMixin

    fake_explorer = MagicMock()
    fake_explorer.info = {"name": "explorer.exe", "create_time": 100.0}
    with (
        patch("desktop.telemetry.psutil.process_iter", return_value=[fake_explorer]),
        patch("desktop.telemetry.time.time", return_value=250.0),
    ):
        assert TelemetryMixin.get_session_seconds() == 150

    fake_user32 = MagicMock()
    fake_user32.GetForegroundWindow.return_value = 999
    fake_user32.GetWindowTextLengthW.return_value = 4
    fake_user32.GetWindowTextW.side_effect = lambda _h, buf, _n: setattr(buf, "value", "Test")
    fake_user32.GetClassNameW.side_effect = lambda _h, buf, _n: setattr(buf, "value", "Progman")
    fake_kernel32 = MagicMock()
    fake_kernel32.OpenProcess.return_value = 0
    monkeypatch.setattr(os_events.sys, "platform", "win32")
    monkeypatch.setattr(os_events._WIN32_SIG_STATE, "initialized", True)
    with patch("desktop.os_events.ctypes.windll", create=True, new=SimpleNamespace(user32=fake_user32, kernel32=fake_kernel32)):
        exe_path, exe_name, title = os_events.resolve_hwnd_app_info(999)
    assert exe_path is None
    assert exe_name == "explorer.exe"
    assert title == "Test"
