"""Config validation and Win32 shutdown watcher helpers for SystemAgent."""

from __future__ import annotations

import json
import logging
import os
import sys
import threading
import time
from typing import Any

from core.runtime_config import get_env


def apply_env_overrides(config: dict[str, Any]) -> None:
    """Apply tier-1 environment overrides onto SystemAgent JSON configuration."""
    def _set(section: str, field: str, value: object) -> None:
        sec = config.get(section)
        if not isinstance(sec, dict):
            sec = {}
            config[section] = sec
        sec[field] = value

    for env_key, section, field in (
        ("MQTT_HOST", "mqtt", "host"),
        ("MQTT_FALLBACK_IP", "mqtt", "fallback_ip"),
        ("MQTT_USERNAME", "mqtt", "username"),
        ("MQTT_PASSWORD", "mqtt", "password"),
        ("WINDOWS_PASSWORD", "unlock", "password"),
    ):
        val = get_env(env_key)
        if val:
            _set(section, field, val)

    mqtt_port_env = get_env("MQTT_PORT")
    if mqtt_port_env is not None and mqtt_port_env.strip():
        raw = mqtt_port_env.strip()
        parsed: object = int(raw) if (raw.isascii() and raw.isdigit() and 1 <= int(raw) <= 65535) else raw
        _set("mqtt", "port", parsed)


def validate_mqtt_config(config: dict[str, Any], log: logging.Logger) -> None:
    """Fail-fast validation of mqtt.host and mqtt.port for SystemAgent."""
    mqtt_cfg = config.get("mqtt")
    if not isinstance(mqtt_cfg, dict) or not str(mqtt_cfg.get("host") or "").strip():
        log.error("Missing required 'mqtt.host' configuration")
        sys.exit(1)
    try:
        mqtt_port = int(mqtt_cfg.get("port", 8883))
        if not (1 <= mqtt_port <= 65535):
            raise ValueError("port out of range")
        mqtt_cfg["port"] = mqtt_port
    except (TypeError, ValueError):
        log.error("Invalid 'mqtt.port' configuration: %r", mqtt_cfg.get("port"))
        sys.exit(1)


def handle_shutdown_window_message(
    agent: Any,
    hwnd: Any,
    msg: int,
    wparam: Any,
    lparam: Any,
    *,
    topic_status: str,
    agent_boot_id: str,
    log: logging.Logger,
    default_handler: Any = None,
) -> int:
    """Handle Win32 WM_QUERYENDSESSION and WM_ENDSESSION messages for SystemAgent."""
    import win32con

    if msg == win32con.WM_QUERYENDSESSION:
        log.info("Windows queried session end (WM_QUERYENDSESSION, lparam=0x%x). Acknowledging readiness.", lparam)
        return 1

    if msg == win32con.WM_ENDSESSION:
        if not wparam:
            log.info("Windows shutdown cancelled (WM_ENDSESSION with wparam=0, lparam=0x%x)", lparam)
            return 0
        if int(lparam) & 0x80000000:
            log.info("Ignoring user session logoff in SystemAgent (WM_ENDSESSION lparam=0x%x)", lparam)
            return 0
        log.info("Windows shutdown confirmed in SystemAgent via WM_ENDSESSION (wparam=%s, lparam=0x%x)", wparam, lparam)
        agent._shutdown_detected = True
        agent._turn_off_led_esp()
        try:
            status_payload = {
                "state": "offline",
                "event": "graceful_shutdown",
                "reason": "windows_shutdown",
                "agent": "system",
                "session": "unknown",
                "ts": time.time(),
                "boot_id": getattr(agent, "boot_id", agent_boot_id),
            }
            pub_info = agent.mqtt.publish(
                topic_status, json.dumps(status_payload, ensure_ascii=False), qos=1, retain=True,
            )
            try:
                pub_info.wait_for_publish(timeout=1.5)
            except Exception as exc:
                log.debug("Shutdown status wait_for_publish failed: %s", exc)
            time.sleep(0.3)
        except Exception as exc:
            log.debug("Failed to publish windows_shutdown status: %s", exc)
        agent.stop_event.set()
        return 0
    if default_handler is not None:
        return int(default_handler(hwnd, msg, wparam, lparam))
    return 0


def start_shutdown_watcher(
    handler_fn: Any,
    log: logging.Logger,
) -> None:
    """Spawn hidden Win32 message-loop thread listening for system shutdown events."""
    def _watcher() -> None:
        try:
            import win32gui

            def wndproc(hwnd: Any, msg: int, wparam: Any, lparam: Any) -> int:
                return int(handler_fn(hwnd, msg, wparam, lparam, default_handler=win32gui.DefWindowProc))

            wc = win32gui.WNDCLASS()
            wc.lpfnWndProc = wndproc
            wc.lpszClassName = f"PCControlSystemShutdownWatcher_{os.getpid()}"
            hinst = wc.hInstance = win32gui.GetModuleHandle(None)
            class_atom = win32gui.RegisterClass(wc)
            hwnd = win32gui.CreateWindow(
                class_atom, "PCControlSystemShutdownWatcher", 0, 0, 0, 0, 0, 0, 0, hinst, None,
            )
            log.info("System shutdown watcher window initialized (hwnd=%s)", hwnd)
            win32gui.PumpMessages()
        except Exception:
            log.exception("System shutdown watcher window failed to initialize")

    threading.Thread(target=_watcher, name="system-shutdown-watcher", daemon=True).start()
