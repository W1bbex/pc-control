"""Configuration, logging, single-instance mutex, and pruning helpers for desktop agent."""

from __future__ import annotations

import ctypes
import logging
import logging.handlers
import sys
import time
from ctypes import wintypes
from pathlib import Path
from typing import Any

from core.command_auth import validate_hmac_configuration
from core.runtime_config import get_env, load_json_config_file
from desktop.constants import CONFIG_PATH, LOG_DIR, ensure_env_loaded


def ensure_dict_section(cfg: dict[str, Any], key: str) -> dict[str, Any]:
    section = cfg.get(key)
    if not isinstance(section, dict):
        section = {}
        cfg[key] = section
    return section


def load_agent_config(path: Path = CONFIG_PATH) -> dict[str, Any]:
    """Load desktop agent JSON config and apply tier-1 environment overrides."""
    ensure_env_loaded()
    if not path.exists():
        return {}
    config = load_json_config_file(path)

    for env_key, section, cfg_key in (
        ("MQTT_HOST", "mqtt", "host"),
        ("MQTT_FALLBACK_IP", "mqtt", "fallback_ip"),
        ("MQTT_USERNAME", "mqtt", "username"),
        ("MQTT_PASSWORD", "mqtt", "password"),
        ("WINDOWS_PASSWORD", "unlock", "password"),
    ):
        val = get_env(env_key)
        if val:
            ensure_dict_section(config, section)[cfg_key] = val

    mqtt_port_env = get_env("MQTT_PORT")
    if mqtt_port_env is not None and mqtt_port_env.strip():
        raw_port = mqtt_port_env.strip()
        parsed_port: object = (
            int(raw_port)
            if (raw_port.isascii() and raw_port.isdigit() and 1 <= int(raw_port) <= 65535)
            else raw_port
        )
        ensure_dict_section(config, "mqtt")["port"] = parsed_port
    return config


def configure_logging() -> logging.Logger:
    """Configure rotating file and optional TTY console logging for desktop agent."""
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("pc-control-agent")
    logger.setLevel(logging.INFO)
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(threadName)s %(message)s")

    file_handler = logging.handlers.RotatingFileHandler(
        LOG_DIR / "agent.log", maxBytes=10 * 1024 * 1024, backupCount=5, encoding="utf-8",
    )
    file_handler.setFormatter(formatter)

    root = logging.getLogger()
    root.setLevel(logging.INFO)
    if not any(isinstance(h, logging.handlers.RotatingFileHandler) for h in root.handlers):
        root.addHandler(file_handler)

    logger.propagate = False
    if not any(isinstance(h, logging.handlers.RotatingFileHandler) for h in logger.handlers):
        logger.addHandler(file_handler)

    if sys.stdout and getattr(sys.stdout, "isatty", lambda: False)():
        stream_handler = logging.StreamHandler()
        stream_handler.setFormatter(formatter)
        if not any(isinstance(h, logging.StreamHandler) for h in logger.handlers):
            logger.addHandler(stream_handler)

    return logger


def acquire_single_instance(log: logging.Logger) -> Any:
    """Acquire atomic Win32 named mutex or exit cleanly when already running."""
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.ReleaseMutex.restype = wintypes.BOOL
    kernel32.ReleaseMutex.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

    mutex = kernel32.CreateMutexW(None, True, "Local\\W1bbexPCControlAgent")
    if ctypes.get_last_error() == 183:
        if mutex:
            try:
                kernel32.CloseHandle(mutex)
            except OSError as exc:
                log.debug("Closing duplicate mutex handle failed: %s", exc)
        raise SystemExit("PC Control Agent is already running")
    return mutex


def release_single_instance(mutex: Any, log: logging.Logger) -> None:
    """Release and close the desktop agent single-instance mutex."""
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.ReleaseMutex.restype = wintypes.BOOL
        kernel32.ReleaseMutex.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.ReleaseMutex(mutex)
        kernel32.CloseHandle(mutex)
    except Exception as exc:
        log.debug("Single-instance mutex cleanup skipped: %s", exc)


def validate_runtime_config(config: dict[str, Any], log: logging.Logger) -> tuple[str, int]:
    """Fail-fast validation of HMAC secret, MQTT host/port, and Telegram credentials."""
    try:
        validate_hmac_configuration()
    except RuntimeError as err:
        log.error("%s", err)
        sys.exit(1)
    mqtt_cfg = config.get("mqtt")
    if not isinstance(mqtt_cfg, dict) or not str(mqtt_cfg.get("host") or "").strip():
        log.error("Missing required 'mqtt.host' configuration")
        sys.exit(1)
    try:
        raw_port = mqtt_cfg.get("port", 8883)
        if isinstance(raw_port, bool):
            raise ValueError("bool port is invalid")
        mqtt_port = int(raw_port)
        if not (1 <= mqtt_port <= 65535):
            raise ValueError("port out of range")
        mqtt_cfg["port"] = mqtt_port
    except (TypeError, ValueError):
        log.error("Invalid 'mqtt.port' configuration: %r", mqtt_cfg.get("port") if isinstance(mqtt_cfg, dict) else None)
        sys.exit(1)

    raw_tg_conf = config.get("telegram")
    tg_conf = raw_tg_conf if isinstance(raw_tg_conf, dict) else {}
    telegram_token = get_env("TELEGRAM_BOT_TOKEN") or tg_conf.get("token") or tg_conf.get("bot_token") or ""
    raw_tg_uid = get_env("TELEGRAM_USER_ID") or tg_conf.get("user_id") or 0
    try:
        if isinstance(raw_tg_uid, bool):
            raise ValueError("bool user_id is invalid")
        telegram_user_id = int(raw_tg_uid) if raw_tg_uid else 0
    except (TypeError, ValueError):
        log.error("Invalid TELEGRAM_USER_ID / telegram.user_id")
        sys.exit(1)
    return telegram_token, telegram_user_id


def prune_activity_db_if_due(agent: Any, log: logging.Logger, *, force: bool = False) -> int:
    """Prune expired SQLite activity sessions at most once every 24 hours unless forced."""
    now = time.time()
    if not force and (now - getattr(agent, "_last_activity_prune_at", 0.0)) < 86400.0:
        return 0
    activity_cfg = agent.config.get("activity_logging", {}) if isinstance(getattr(agent, "config", None), dict) else {}
    if not isinstance(activity_cfg, dict):
        activity_cfg = {}
    raw_days = activity_cfg.get("retention_days", 30)
    retention_days = 30 if raw_days is None else raw_days
    if isinstance(retention_days, bool):
        return 0
    try:
        days = int(retention_days)
    except (TypeError, ValueError):
        return 0
    agent._last_activity_prune_at = now
    if days <= 0:
        return 0
    try:
        from core.activity_db import get_activity_db

        deleted = get_activity_db().prune_old_sessions(days, now=now)
        if deleted > 0:
            log.info("Pruned %d expired activity sessions older than %d days", deleted, days)
        return deleted
    except Exception:
        log.exception("Failed pruning expired activity sessions")
        return 0


def stop_background_services(agent: Any, log: logging.Logger) -> None:
    """Stop media manager, MQTT client, antigravity, sensors, watcher, executors, and SQLite DB."""
    agent.media_manager.stop()
    for label, fn in (("mqtt loop_stop", agent.mqtt.loop_stop), ("mqtt disconnect", agent.mqtt.disconnect)):
        try:
            fn()
        except Exception as exc:
            log.debug("%s error on shutdown: %s", label, exc)
    if hasattr(agent, "antigravity_service"):
        agent.antigravity_service.stop()
    agent.sensor_helper.stop()
    if agent.activity_tracker:
        agent.activity_tracker.stop()
    fast_watcher = getattr(agent, "fast_watcher_thread", None)
    if fast_watcher is not None and hasattr(fast_watcher, "is_alive") and fast_watcher.is_alive():
        try:
            fast_watcher.join(timeout=1.0)
        except Exception as exc:
            log.debug("Foreground watcher join failed: %s", exc)
    agent._shutdown_action_executor()
    agent._shutdown_aux_executor(wait=True)
    try:
        from core.activity_db import close_activity_db

        close_activity_db()
    except Exception as exc:
        log.debug("Activity DB close failed: %s", exc)
