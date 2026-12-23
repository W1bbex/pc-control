"""Shared runtime paths, environment loading, boot time, and safety constants for Windows agents."""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

import psutil

LOG = logging.getLogger("pc-control-agent.runtime_config")

BASE_DIR = Path(__file__).resolve().parent.parent
AGENT_VERSION = "2.0"

DATA_DIR = BASE_DIR / "data"
CONFIG_PATH = BASE_DIR / "config.json"
LOG_DIR = BASE_DIR / "logs"

PROTECTED_PROCESSES = {
    "csrss.exe",
    "dwm.exe",
    "lsass.exe",
    "services.exe",
    "smss.exe",
    "system",
    "wininit.exe",
    "winlogon.exe",
    "python.exe",
    "pythonw.exe",
    "svchost.exe",
    "spoolsv.exe",
}


def get_env(name: str, default: str = "") -> str:
    """Return environment variable value or default when unset."""
    val = os.environ.get(name)
    return val if val is not None else default


def load_env_file(path: Path) -> None:
    """Populate os.environ from a .env file without overriding existing variables."""
    if not path.exists():
        return
    try:
        from dotenv import load_dotenv

        load_dotenv(path, interpolate=False)
        return
    except ImportError:
        pass
    except (OSError, ValueError) as e:
        LOG.warning("python-dotenv failed reading %s: %s", path, e)
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            if line.startswith("export "):
                line = line[7:].strip()
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
                value = value[1:-1]
            if key and key not in os.environ:
                os.environ[key] = value
    except (OSError, UnicodeDecodeError) as e:
        LOG.warning("Failed reading .env fallback from %s: %s", path, e)


@dataclass(slots=True)
class _EnvLoadState:
    loaded: bool = False
    lock: threading.Lock = field(default_factory=threading.Lock)


_ENV_STATE = _EnvLoadState()


def ensure_env_loaded(path: Path | None = None) -> bool:
    """Load .env once on demand without triggering filesystem I/O at import time."""
    if path is not None:
        load_env_file(path)
        return True
    with _ENV_STATE.lock:
        if _ENV_STATE.loaded:
            return False
        load_env_file(BASE_DIR / ".env")
        _ENV_STATE.loaded = True
        return True


def load_json_config_file(path: Path) -> dict[str, Any]:
    """Load a JSON object configuration file accepting optional UTF-8 BOM."""
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        raise ValueError(f"Failed reading configuration file {path}: {exc}") from exc
    try:
        raw = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON in configuration file {path}: {exc}") from exc
    return raw if isinstance(raw, dict) else {}


def activity_privacy_flags(config: Any) -> tuple[bool, bool, bool]:
    """Return (enabled, include_window_titles, include_process_paths) from agent config."""
    cfg = config if isinstance(config, dict) else {}
    act = cfg.get("activity_logging")
    act_cfg = act if isinstance(act, dict) else {}
    enabled = bool(act_cfg.get("enabled", True))
    include_titles = enabled and bool(act_cfg.get("include_window_titles", True))
    include_paths = enabled and bool(act_cfg.get("include_process_paths", True))
    return enabled, include_titles, include_paths


_SENSITIVE_CHILD_ENV_KEYS = frozenset({
    "MQTT_PASSWORD",
    "MQTT_USERNAME",
    "TELEGRAM_BOT_TOKEN",
    "TELEGRAM_ALLOWED_USER_ID",
    "TELEGRAM_USER_ID",
    "WINDOWS_PASSWORD",
    "COMMAND_HMAC_SECRET",
    "ANTIGRAVITY_CLIENT_SECRET",
    "ANTIGRAVITY_CLIENT_ID",
    "YANDEX_MUSIC_TOKEN",
    "YANDEX_TOKEN",
    "YANDEX_UID",
    "API_HOSTS_IP",
    "API_HOSTS_DOMAIN",
})


def sanitized_child_env(base_env: Any = None) -> dict[str, str]:
    """Return a copy of process environment stripped of pc-control credentials and secrets."""
    source = os.environ if base_env is None else base_env
    cleaned: dict[str, str] = {}
    for key, val in source.items():
        upper = str(key).upper()
        if upper in _SENSITIVE_CHILD_ENV_KEYS or upper.endswith(("_SECRET", "_TOKEN", "_PASSWORD", "_HMAC_KEY")):
            continue
        cleaned[key] = val
    return cleaned


def resolve_state_path(filename: str, *, require_data_dir: bool = False) -> Path:
    """Resolve persistent JSON state path inside data/ with legacy root fallback."""
    data_state = DATA_DIR / filename
    root_state = BASE_DIR / filename
    if require_data_dir:
        return data_state if (DATA_DIR.exists() or not root_state.exists()) else root_state
    return data_state if (data_state.exists() or not root_state.exists()) else root_state


def get_real_boot_time() -> float:
    """Return actual boot timestamp using Windows Kernel-Boot event log or psutil fallback."""
    try:
        import xml.etree.ElementTree as ET
        from datetime import datetime

        import win32evtlog

        query_str = (
            '*[System[Provider[@Name="Microsoft-Windows-Kernel-Boot"] '
            "and (EventID=27 or EventID=20)]]"
        )
        query = win32evtlog.EvtQuery(
            "System",
            win32evtlog.EvtQueryChannelPath | win32evtlog.EvtQueryReverseDirection,
            query_str,
        )
        try:
            events = win32evtlog.EvtNext(query, 1)
            if events:
                try:
                    xml_data = win32evtlog.EvtRender(events[0], win32evtlog.EvtRenderEventXml)
                    root = ET.fromstring(xml_data)
                    for elem in root.iter():
                        if elem.tag.endswith("TimeCreated") and "SystemTime" in elem.attrib:
                            system_time = elem.attrib["SystemTime"]
                            dt = datetime.fromisoformat(system_time.replace("Z", "+00:00"))
                            return dt.timestamp()
                finally:
                    try:
                        win32evtlog.EvtClose(events[0])
                    except Exception as exc:
                        LOG.debug("EvtClose(event) failed: %s", exc)
        finally:
            try:
                win32evtlog.EvtClose(query)
            except Exception as exc:
                LOG.debug("EvtClose(query) failed: %s", exc)
    except Exception as exc:
        LOG.debug("EventLog boot time lookup failed, falling back to psutil: %s", exc)
    try:
        return float(psutil.boot_time())
    except Exception:
        return time.time()


@lru_cache(maxsize=1)
def get_cached_boot_time() -> float:
    """Lazily resolve and cache the OS boot timestamp."""
    return get_real_boot_time()


def __getattr__(name: str) -> Any:
    if name == "REAL_BOOT_TIME":
        return get_cached_boot_time()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
