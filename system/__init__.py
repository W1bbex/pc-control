from __future__ import annotations

from typing import Any

from system.constants import (
    AGENT_BOOT_ID,
    AGENT_VERSION,
    BASE_DIR,
    CONFIG_PATH,
    DATA_DIR,
    LOG,
    LOG_DIR,
    PROTECTED_PROCESSES,
    STATE_PATH,
    TOPIC_ACK,
    TOPIC_COMMAND,
    TOPIC_STATUS,
    TOPIC_TELEMETRY,
    configure_logging,
    get_cached_boot_time,
    get_real_boot_time,
)
from system.hardware_monitor import HardwareMonitorMixin
from system.process_manager import ProcessManagerMixin
from system.session_manager import (
    WTSINFOEX_LEVEL1_W,
    WTSINFOEXW,
    acquire_single_instance,
    active_console_session,
    find_active_interactive_session_id,
    get_boot_info,
)

__all__ = [
    "AGENT_BOOT_ID",
    "AGENT_VERSION",
    "BASE_DIR",
    "CONFIG_PATH",
    "DATA_DIR",
    "LOG",
    "LOG_DIR",
    "PROTECTED_PROCESSES",
    "REAL_BOOT_TIME",
    "STATE_PATH",
    "TOPIC_ACK",
    "TOPIC_COMMAND",
    "TOPIC_STATUS",
    "TOPIC_TELEMETRY",
    "WTSINFOEXW",
    "WTSINFOEX_LEVEL1_W",
    "HardwareMonitorMixin",
    "ProcessManagerMixin",
    "acquire_single_instance",
    "active_console_session",
    "configure_logging",
    "find_active_interactive_session_id",
    "get_boot_info",
    "get_real_boot_time",
]


def __getattr__(name: str) -> Any:
    if name == "REAL_BOOT_TIME":
        return get_cached_boot_time()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
