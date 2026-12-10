import json
import logging
import shutil
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from vds_bot.mqtt_gateway import TOPIC_ESP_STATUS, MqttGateway


def message(data, retained=False):
    return SimpleNamespace(topic=TOPIC_ESP_STATUS,
                           payload=json.dumps(data).encode(), retain=retained)


def test_diagnostic_replay_does_not_replace_live_health(caplog):
    gateway = MqttGateway("test", "unused")
    gateway.health.update("esp", "online", ts=time.time())
    gateway._emit_health_state = Mock()
    with caplog.at_level(logging.INFO):
        gateway._on_message(None, None, message({
            "event": "mqtt_connect_failed", "uptime_ms": 3000,
            "detail": "mqtt=-2 tls=-40", "heap": 7000,
        }))
    assert gateway.esp_status == "online"
    gateway._emit_health_state.assert_not_called()
    assert "mqtt_connect_failed" in caplog.text
    assert "tls=-40" in caplog.text


def test_live_heartbeat_keeps_metrics_in_server_log(caplog):
    gateway = MqttGateway("test", "unused")
    gateway._emit_health_state = Mock()
    with caplog.at_level(logging.INFO):
        gateway._on_message(None, None, message({
            "state": "online", "boot_id": "test-boot", "ts": time.time(),
            "heap": 12345, "rssi": -65, "version": "2.1",
        }))
    assert gateway.esp_status == "online"
    assert '"heap": 12345' in caplog.text
    gateway._emit_health_state.assert_called_once()


def test_lwt_still_marks_esp_offline():
    gateway = MqttGateway("test", "unused")
    gateway._emit_health_state = Mock()
    gateway._on_message(None, None, message({"state": "offline"}))
    assert gateway.esp_status == "offline"


@pytest.mark.parametrize(("action", "logged_action"), [
    ("SET_PHYSICAL_PASSWORD", "SET_PHYSICAL_PASSWORD"),
    ("INVALID\nACTION", "[invalid]"),
])
def test_serial_command_log_prints_only_metadata(tmp_path, action, logged_action):
    compiler = shutil.which("g++") or shutil.which("clang++")
    if compiler is None:
        pytest.skip("Host C++ compiler unavailable")
    include = Path(__file__).resolve().parents[1] / "hardware" / "esp8266" / "pc_remote_mqtt"
    executable = tmp_path / "command-log.exe"
    program = """
#include <iostream>
#include "command_log.h"

struct SerialOutput {
    void print(const char* value) { std::cout << value; }
    void println(const char* value) { std::cout << value << '\\n'; }
};

int main(int, char** argv) {
    SerialOutput serial;
    logCommandMetadata(serial, argv[1], argv[2]);
}
"""
    build = subprocess.run(
        [compiler, "-std=c++11", "-I", str(include), "-x", "c++", "-", "-o", str(executable)],
        input=program, capture_output=True, encoding="utf-8", timeout=30,
    )
    assert build.returncode == 0, build.stderr
    result = subprocess.run(
        [str(executable), action, "esp-command"],
        capture_output=True, encoding="utf-8", check=True, timeout=5,
    )
    assert result.stdout == f"COMMAND: {logged_action} id=esp-command\n"
