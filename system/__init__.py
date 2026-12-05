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


def __getattr__(name: str):
    if name == "REAL_BOOT_TIME":
        return get_cached_boot_time()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
