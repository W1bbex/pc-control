"""Centralized environment variable access and lazy settings for vds_bot."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

DEFAULT_STATE_PATH = "/var/lib/pc-control-bot/state.json"
DEFAULT_FLOW_STATE_PATH = "/var/lib/pc-control-bot/flow_state.json"
DEFAULT_HISTORY_DB_PATH = "/var/lib/pc-control-bot/telemetry_history.db"


def get_env(name: str, default: str = "") -> str:
    """Return environment variable value or default when unset."""
    val = os.environ.get(name)
    return val if val is not None else default


def get_allowed_user_id() -> int:
    """Return configured Telegram allowed user ID, or 0 when unset."""
    return int(get_env("TELEGRAM_ALLOWED_USER_ID") or 0)


def get_state_path() -> Path:
    """Return persisted bot state.json path."""
    return Path(get_env("STATE_PATH", DEFAULT_STATE_PATH))


def get_lock_path(state_path: Path | None = None) -> Path:
    """Return single-instance bot.lock path."""
    base_state = state_path if state_path is not None else get_state_path()
    return Path(get_env("BOT_LOCK_PATH", str(base_state.parent / "bot.lock")))


def get_flow_state_path() -> Path:
    """Return persisted PowerFlow state path."""
    return Path(get_env("FLOW_STATE_PATH", DEFAULT_FLOW_STATE_PATH))


def get_history_db_path() -> Path:
    """Return telemetry history SQLite DB path."""
    return Path(get_env("TELEMETRY_HISTORY_DB_PATH", DEFAULT_HISTORY_DB_PATH))


def _parse_bool_env(name: str, default: bool) -> bool:
    """Parse an optional boolean environment variable with a strict allowlist."""
    raw = get_env(name, "").strip().lower()
    if not raw:
        return default
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"Invalid boolean value for {name}: {raw!r}")


@dataclass(frozen=True, slots=True)
class VdsBotSettings:
    """Snapshot of runtime settings loaded lazily from environment."""

    telegram_token: str
    allowed_user_id: int
    mqtt_username: str
    mqtt_password: str
    mqtt_host: str
    mqtt_port: int
    state_path: Path
    lock_path: Path
    flow_state_path: Path
    history_db_path: Path
    mqtt_use_tls: bool = False
    mqtt_ca_certs: str = ""


def load_settings() -> VdsBotSettings:
    """Load VDS bot settings from the current process environment."""
    state_path = get_state_path()
    raw_port = get_env("MQTT_PORT", "").strip()
    mqtt_port = int(raw_port) if raw_port else 1883
    if not (1 <= mqtt_port <= 65535):
        raise ValueError(f"MQTT_PORT out of range (1..65535): {mqtt_port}")
    return VdsBotSettings(
        telegram_token=get_env("TELEGRAM_BOT_TOKEN", ""),
        allowed_user_id=get_allowed_user_id(),
        mqtt_username=get_env("MQTT_USERNAME", "telegram_bot"),
        mqtt_password=get_env("MQTT_PASSWORD", ""),
        mqtt_host=get_env("MQTT_HOST", "127.0.0.1"),
        mqtt_port=mqtt_port,
        state_path=state_path,
        lock_path=get_lock_path(state_path),
        flow_state_path=get_flow_state_path(),
        history_db_path=get_history_db_path(),
        mqtt_use_tls=_parse_bool_env("MQTT_USE_TLS", mqtt_port == 8883),
        mqtt_ca_certs=get_env("MQTT_CA_CERTS", "").strip(),
    )
