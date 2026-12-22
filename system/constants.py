from __future__ import annotations

import logging
import logging.handlers
import uuid
from typing import Any

from core.runtime_config import (
    AGENT_VERSION as AGENT_VERSION,
)
from core.runtime_config import (
    BASE_DIR as BASE_DIR,
)
from core.runtime_config import (
    CONFIG_PATH as CONFIG_PATH,
)
from core.runtime_config import (
    DATA_DIR as DATA_DIR,
)
from core.runtime_config import (
    LOG_DIR as LOG_DIR,
)
from core.runtime_config import (
    PROTECTED_PROCESSES as PROTECTED_PROCESSES,
)
from core.runtime_config import (
    ensure_env_loaded as ensure_env_loaded,
)
from core.runtime_config import (
    get_cached_boot_time as get_cached_boot_time,
)
from core.runtime_config import (
    get_real_boot_time as get_real_boot_time,
)
from system.command_history import resolve_command_history_path

AGENT_BOOT_ID = f"sys-{uuid.uuid4().hex[:12]}"

STATE_PATH = resolve_command_history_path(BASE_DIR, DATA_DIR)

TOPIC_COMMAND = "pc/main/windows/system/command"
TOPIC_ACK = "pc/main/windows/system/ack"
TOPIC_STATUS = "pc/main/windows/system/status"
TOPIC_TELEMETRY = "pc/main/windows/system/telemetry"


def configure_logging() -> logging.Logger:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("pc-control-system-agent")
    logger.setLevel(logging.INFO)
    if logger.handlers:
        return logger

    formatter = logging.Formatter(
        "%(asctime)s %(levelname)s %(threadName)s %(message)s"
    )
    handler = logging.handlers.RotatingFileHandler(
        LOG_DIR / "boot-agent.log",
        maxBytes=10 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8",
    )
    handler.setFormatter(formatter)
    logger.addHandler(handler)
    return logger


LOG = configure_logging()


def __getattr__(name: str) -> Any:
    if name == "REAL_BOOT_TIME":
        return get_cached_boot_time()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
