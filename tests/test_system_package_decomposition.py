"""Tests for system agent wiring and supported imports."""

from pathlib import Path
import pytest

import boot_agent
from system import (
    STATE_PATH,
    TOPIC_COMMAND,
    TOPIC_STATUS,
    active_console_session,
    find_active_interactive_session_id,
    get_boot_info,
)


def test_system_agent_wires_telemetry_to_dispatcher(tmp_path, monkeypatch):
    from unittest.mock import MagicMock

    config = tmp_path / "config.json"
    config.write_text('{"mqtt": {"host": "localhost"}}', encoding="utf-8")
    telemetry = {"uptime": 12}
    acknowledge = MagicMock()
    monkeypatch.setattr(boot_agent, "CONFIG_PATH", config)
    monkeypatch.setattr(boot_agent.SystemAgent, "load_state", lambda self: None)
    monkeypatch.setattr(boot_agent.SystemAgent, "setup_mqtt_client", lambda self: None)
    monkeypatch.setattr(boot_agent.SystemAgent, "collect_telemetry", lambda self: telemetry)
    monkeypatch.setattr(boot_agent.SystemAgent, "acknowledge", acknowledge)
    agent = boot_agent.SystemAgent()

    agent.execute_action("state", "telemetry", {})

    acknowledge.assert_called_once_with("state", "executed", telemetry)


def test_backward_compatibility_reexports_on_boot_agent():
    """Verify legacy scripts and tests can import symbols directly from boot_agent."""
    assert hasattr(boot_agent, "STATE_PATH")
    assert hasattr(boot_agent, "TOPIC_COMMAND")
    assert hasattr(boot_agent, "TOPIC_STATUS")
    assert hasattr(boot_agent, "TOPIC_ACK")
    assert hasattr(boot_agent, "TOPIC_TELEMETRY")
    assert hasattr(boot_agent, "WTSINFOEX_LEVEL1_W")
    assert hasattr(boot_agent, "WTSINFOEXW")
    assert hasattr(boot_agent, "active_console_session")
    assert hasattr(boot_agent, "find_active_interactive_session_id")
    assert hasattr(boot_agent, "get_boot_info")
    assert hasattr(boot_agent, "acquire_single_instance")
    assert hasattr(boot_agent, "LOG")


def test_system_package_exports():
    """Verify system package exports all public symbols correctly."""
    import system
    expected_exports = [
        "AGENT_VERSION",
        "AGENT_BOOT_ID",
        "BASE_DIR",
        "DATA_DIR",
        "CONFIG_PATH",
        "STATE_PATH",
        "LOG_DIR",
        "TOPIC_COMMAND",
        "TOPIC_ACK",
        "TOPIC_STATUS",
        "TOPIC_TELEMETRY",
        "REAL_BOOT_TIME",
        "PROTECTED_PROCESSES",
        "LOG",
        "get_real_boot_time",
        "configure_logging",
        "acquire_single_instance",
        "get_boot_info",
        "WTSINFOEX_LEVEL1_W",
        "WTSINFOEXW",
        "active_console_session",
        "find_active_interactive_session_id",
        "HardwareMonitorMixin",
        "ProcessManagerMixin",
    ]
    for export_name in expected_exports:
        assert hasattr(system, export_name), f"system package is missing export {export_name}"
