"""Shared constants and environment configuration for desktop agent modules."""

from __future__ import annotations

import json
import logging
import sys
import time
import uuid
from pathlib import Path
from typing import Any

from core.runtime_config import (
    AGENT_VERSION as AGENT_VERSION,
)
from core.runtime_config import (
    CONFIG_PATH as CONFIG_PATH,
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
    resolve_state_path,
)

BASE_DIR = Path(__file__).resolve().parent.parent
CORE_DIR = BASE_DIR / "core"
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))
if str(CORE_DIR) not in sys.path:
    sys.path.insert(0, str(CORE_DIR))

AGENT_BOOT_ID = f"desktop-{uuid.uuid4().hex[:12]}"

STATE_PATH = resolve_state_path("state.json", require_data_dir=False)
AGENT_START_TIME = time.time()


def _load_canonical_icons() -> dict[str, Any]:
    candidate = BASE_DIR / "resources" / "icons.json"
    if candidate.exists():
        try:
            with open(candidate, encoding="utf-8") as f:
                data = json.load(f)
                return data if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError) as exc:
            logging.getLogger("pc-control-agent.constants").warning(
                "Failed to load canonical icons from %s: %s", candidate, exc
            )
    return {}


ICONS = _load_canonical_icons()

TOPIC_COMMAND = "pc/main/windows/command"
TOPIC_ACK = "pc/main/windows/ack"
TOPIC_STATUS = "pc/main/windows/status"
TOPIC_TELEMETRY = "pc/main/windows/telemetry"
TOPIC_SCREENSHOT = "pc/main/windows/screenshot"
TOPIC_MEDIA_STATUS = "pc/main/windows/media/status"
TOPIC_MEDIA_COMMAND = "pc/main/windows/media/command"
TOPIC_ACTIVITY_QUERY = "pc/main/windows/activity/query"
TOPIC_ACTIVITY_RESPONSE = "pc/main/windows/activity/response"


def __getattr__(name: str) -> Any:
    if name == "REAL_BOOT_TIME":
        return get_cached_boot_time()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

