#!/usr/bin/env python3
"""Pure parsing and signed-payload builders for VDS MQTT gateway messages."""

from __future__ import annotations

import json
import logging
import time
from typing import Any

from core.command_auth import sign_command_payload

LOG = logging.getLogger("pc-control-bot.mqtt_protocol")


def parse_json_dict(payload: str, label: str) -> dict[str, Any]:
    """Decode JSON text and require a top-level dict object."""
    data = json.loads(payload)
    if not isinstance(data, dict):
        raise ValueError(f"{label} must be a JSON object")
    return data


def is_suback_failure(reason_code_list: Any) -> list[Any]:
    """Return any rejected MQTT SUBACK reason codes."""
    codes = reason_code_list if isinstance(reason_code_list, (list, tuple)) else [reason_code_list]
    failed: list[Any] = []
    for code in codes:
        if getattr(code, "is_failure", False):
            failed.append(code)
        elif isinstance(code, int) and code >= 128:
            failed.append(code)
    return failed


def parse_esp_status(payload: str, retain: bool) -> tuple[bool, str, Any, Any, bool | None]:
    """Parse ESP status JSON or plain-text payload.

    Returns (should_process, state, boot_id, ts, pbtn_locked).
    """
    pbtn_locked: bool | None = None
    try:
        data = parse_json_dict(payload, "ESP status payload")
        if "event" in data and "state" not in data:
            LOG.info("ESP diagnostic retained=%s data=%s", retain, payload[:1024])
            return False, "unknown", None, None, None
        raw_state = data.get("state")
        current = str(raw_state) if raw_state is not None else "unknown"
        boot_id = data.get("boot_id")
        ts = data.get("ts")
        if isinstance(data.get("pbtn_locked"), bool):
            pbtn_locked = data["pbtn_locked"]
        LOG.info("ESP status retained=%s data=%s", retain, payload[:1024])
        return True, current, boot_id, ts, pbtn_locked
    except Exception:
        LOG.debug("ESP status payload parsed as plain text (retained=%s)", retain)
        return True, payload, None, None, None


def parse_system_status(payload: str) -> tuple[dict[str, Any], str, str, Any, Any]:
    """Parse Windows system status JSON or plain-text fallback."""
    try:
        data = parse_json_dict(payload, "System status payload")
        current = str(data["state"]) if data.get("state") is not None else "unknown"
        session = str(data["session"]) if data.get("session") is not None else "unknown"
        return data, current, session, data.get("boot_id"), data.get("ts")
    except Exception:
        LOG.debug("System status payload parsed as plain text")
        return {}, payload, "unknown", None, None


def parse_desktop_status(payload: str) -> tuple[dict[str, Any], str, Any, Any]:
    """Parse Windows desktop status JSON or plain-text fallback."""
    try:
        data = parse_json_dict(payload, "Desktop status payload")
        current = str(data["state"]) if data.get("state") is not None else "unknown"
        return data, current, data.get("boot_id"), data.get("ts")
    except Exception:
        LOG.debug("Desktop status payload parsed as plain text")
        return {}, payload, None, None


def validate_ack_payload(ack_data: Any) -> tuple[str, str]:
    """Validate ACK envelope and return (command_id, result)."""
    if not isinstance(ack_data, dict):
        raise ValueError("ACK must be a JSON object")
    cmd_id = ack_data.get("id")
    result = ack_data.get("result")
    if not isinstance(cmd_id, str) or not cmd_id or not isinstance(result, str) or not result:
        raise ValueError("ACK must have a command ID and result")
    return cmd_id, result


def build_signed_action_envelope(
    action_id: str,
    action: str,
    args: dict[str, Any] | None,
    timeout: int | None,
    topic: str,
) -> tuple[int, int, str]:
    """Build HMAC-signed JSON payload for system/desktop command topics."""
    timeout_sec = int(timeout) if timeout is not None else 30
    expires = int(time.time()) + timeout_sec
    payload_data = sign_command_payload(
        {
            "id": action_id,
            "action": action.lower(),
            "expires": expires,
            "args": args or {},
        },
        topic=topic,
    )
    return timeout_sec, expires, json.dumps(payload_data)


def format_esp_action_payload(action: str, action_id: str, expires: int, value: Any = None) -> str:
    """Format pipe-delimited command string for ESP8266."""
    payload = f"{action}|{action_id}|{expires}"
    if value is not None:
        payload += f"|{value}"
    return payload


def apply_status_graceful_shutdown(
    health: Any,
    component_name: str,
    data: dict[str, Any],
    boot_id: Any,
    ts: Any,
    retain: bool,
) -> tuple[bool, Any]:
    """Handle graceful_shutdown flag inside a status message transaction.

    Returns (should_continue, resolved_event).
    """
    event = data.get("event")
    if event == "graceful_shutdown" or data.get("state") in ("shutdown", "graceful_shutdown"):
        accepted = health.set_graceful_shutdown(
            ts=ts,
            reason=data.get("reason", "windows_shutdown"),
            component=component_name,
            boot_id=boot_id,
            is_retained=retain,
        )
        if not accepted:
            return False, event
        return True, "graceful_shutdown"
    return True, event


def evaluate_unlocked_session_candidate(
    session: str,
    current: str,
    boot_id: Any,
    sample_ts: float | None,
    retained: bool,
    source: Any,
    stale_threshold: float,
    component_status: str,
    previous: Any,
    wall_now: float,
    mono_now: float,
    confirm_seconds: float,
) -> tuple[str, Any]:
    """Require sustained non-retained unlocked samples before promoting windows_session."""
    if session != "unlocked":
        return session, None
    eligible = (
        current == "online"
        and not retained
        and sample_ts is not None
        and sample_ts > 0
        and abs(wall_now - sample_ts) <= stale_threshold
        and source not in ("input_desktop_accessible", "logonui_not_running")
    )
    if not eligible:
        return "unknown", None
    if previous and previous[0] == boot_id and component_status != "stale":
        candidate = previous
    else:
        candidate = (boot_id, sample_ts, mono_now)
    if min(sample_ts - candidate[1], mono_now - candidate[2]) >= confirm_seconds:
        return "unlocked", candidate
    return "unknown", candidate


def build_media_command_payload(action: str, command_id: str, topic: str, **kwargs: Any) -> str:
    """Build HMAC-signed JSON payload for media player control commands."""
    expires = kwargs.pop("expires", None)
    if expires is None:
        expires = int(time.time()) + 30
    payload_dict = sign_command_payload(
        {"id": command_id, "action": action, "expires": expires, **kwargs},
        topic=topic,
    )
    return json.dumps(payload_dict, ensure_ascii=False)


def build_activity_query_payload(
    request_id: str,
    qtype: str,
    val: str,
    topic: str,
    *,
    day_start_ts: float | None = None,
    day_end_ts: float | None = None,
) -> str:
    """Build HMAC-signed JSON payload for activity history queries."""
    payload_dict: dict[str, Any] = {"id": request_id, "type": qtype, "val": val}
    if day_start_ts is not None and day_end_ts is not None:
        payload_dict["day_start_ts"] = float(day_start_ts)
        payload_dict["day_end_ts"] = float(day_end_ts)
    return json.dumps(sign_command_payload(payload_dict, topic=topic), ensure_ascii=False)
