#!/usr/bin/env python3
"""Shared lifecycle, MQTT setup, validation, and action helpers for desktop and system agents."""

import ctypes
import logging
import ssl
import time
from ctypes import wintypes

import certifi
import paho.mqtt.client as mqtt

from core.process_utils import run_shell_command

LOG = logging.getLogger("pc-control-agent.common")


def stop_mqtt_client_safely(client) -> None:
    """Stop loop and disconnect an existing paho-mqtt client without raising."""
    if not client:
        return
    try:
        client.loop_stop()
    except Exception:
        pass
    try:
        client.disconnect()
    except Exception:
        pass


def build_paho_mqtt_client(
    mqtt_cfg: dict,
    *,
    client_id: str,
    will_topic: str,
    will_payload: str,
    on_connect,
    on_disconnect,
    on_message,
    default_client_cls=mqtt.Client,
    fallback_client_cls=None,
    old_client=None,
):
    """Create and configure a TLS-enabled paho-mqtt client with optional fallback IP."""
    stop_mqtt_client_safely(old_client)
    fallback_ip = mqtt_cfg.get("fallback_ip")
    client_class = fallback_client_cls if (fallback_ip and fallback_client_cls is not None) else default_client_cls
    fallback_options = {"fallback_ip": fallback_ip} if fallback_ip else {}
    client = client_class(
        mqtt.CallbackAPIVersion.VERSION2,
        client_id=client_id,
        clean_session=True,
        protocol=mqtt.MQTTv311,
        **fallback_options,
    )
    mqtt_user = mqtt_cfg.get("username", "")
    mqtt_pw = mqtt_cfg.get("password", "")
    if mqtt_user:
        client.username_pw_set(mqtt_user, mqtt_pw)
    client.tls_set(
        ca_certs=certifi.where(),
        tls_version=ssl.PROTOCOL_TLS_CLIENT,
    )
    client.reconnect_delay_set(1, 30)
    client.will_set(will_topic, payload=will_payload, qos=1, retain=True)
    client.on_connect = on_connect
    client.on_disconnect = on_disconnect
    client.on_message = on_message
    return client


def ensure_mqtt_thread(
    agent,
    *,
    setup_fn,
    connect_fn,
    label: str,
    log=LOG,
    retry_interval: float = 10.0,
    timeout_per_attempt: int = 5,
) -> None:
    """Restart the paho-mqtt network loop thread if it died, rate-limited by retry_interval."""
    mqtt_client = getattr(agent, "mqtt", None)
    mqtt_thread = getattr(mqtt_client, "_thread", None) if mqtt_client is not None else None
    if mqtt_thread is not None and mqtt_thread.is_alive():
        return

    agent.mqtt_online = False
    now = time.time()
    last_attempt = getattr(agent, "_last_reconnect_attempt", 0.0)
    if now - last_attempt < retry_interval:
        return

    agent._last_reconnect_attempt = now
    log.warning("%s MQTT loop thread died! Resurrecting MQTT client...", label)
    try:
        setup_fn()
        if connect_fn(max_attempts=1, timeout_per_attempt=timeout_per_attempt):
            agent.mqtt.loop_start()
            log.info("%s MQTT loop restarted successfully", label)
    except Exception:
        agent.mqtt_online = False
        log.exception("Failed to recover MQTT in %s ensure_mqtt_connection", label.lower())


def parse_and_validate_command(
    command,
    *,
    acknowledge,
    remember_command,
    max_id_len: int = 80,
    log=LOG,
    label: str = "command",
):
    """Validate envelope, expiry, args schema, and idempotency for incoming MQTT commands.

    Returns ``(command_id, action, args)`` when ready for execution, or ``None`` if ignored/rejected.
    """
    if not isinstance(command, dict):
        log.warning("Ignoring non-object %s payload", label)
        return None
    raw_id = command.get("id")
    command_id = str(raw_id).strip() if raw_id is not None else ""
    raw_action = command.get("action")
    action = str(raw_action) if raw_action is not None else ""
    try:
        raw_exp = command.get("expires")
        expires = int(raw_exp if raw_exp is not None else 0)
    except (TypeError, ValueError):
        log.warning("Ignoring %s with invalid expiry: %s", label, command_id)
        if command_id and len(command_id) <= max_id_len:
            acknowledge(command_id, "invalid_command")
        return None
    raw_args = command.get("args")
    args = {} if raw_args is None else raw_args
    if not isinstance(args, dict):
        log.warning("Ignoring %s with invalid args: %s", label, command_id)
        if command_id and len(command_id) <= max_id_len:
            acknowledge(command_id, "invalid_command")
        return None
    if not command_id or len(command_id) > max_id_len:
        log.warning("Ignoring %s with invalid or missing id: %r", label, command_id)
        return None

    now = int(time.time())
    if expires < now - 30 or expires > now + 300:
        acknowledge(command_id, "expired")
        return None
    try:
        accepted = remember_command(command_id)
    except OSError:
        acknowledge(command_id, "failed", {"error": "state_persistence_failed"})
        return None
    if not accepted:
        acknowledge(command_id, "duplicate_ignored")
        return None

    return command_id, action, args


def execute_shell_action(action: str, args: dict, default_cwd: str) -> tuple[str, dict]:
    """Run remote cmd/powershell command and return ACK (status, payload)."""
    cmd_text = args.get("command") or args.get("cmd") or ""
    use_ps = action == "powershell" or args.get("shell") == "powershell"
    raw_to = args.get("timeout")
    timeout_s = max(1, min(int(raw_to) if raw_to is not None else 60, 300))
    cwd = args.get("cwd") or default_cwd

    code, stdout, stderr = run_shell_command(
        cmd_text,
        use_ps=use_ps,
        timeout_s=timeout_s,
        cwd=cwd,
    )
    return (
        "executed" if code == 0 else "failed",
        {
            "stdout": stdout,
            "stderr": stderr,
            "exit_code": code,
            "command": cmd_text,
            "shell": "powershell" if use_ps else "cmd",
        },
    )


def suspend_windows_system() -> None:
    """Invoke Win32 SetSuspendState(False, False, False) with exact ABI types."""
    powrprof = ctypes.windll.powrprof
    powrprof.SetSuspendState.argtypes = [wintypes.BOOLEAN, wintypes.BOOLEAN, wintypes.BOOLEAN]
    powrprof.SetSuspendState.restype = wintypes.BOOLEAN
    powrprof.SetSuspendState(False, False, False)
