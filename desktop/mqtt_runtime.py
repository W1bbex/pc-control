"""MQTT command, media, activity query, and lifecycle runtime helpers for agent.py."""

from __future__ import annotations

import json
import logging
import math
import threading
import time
from typing import Any

from core.command_auth import verify_command_signature
from desktop.constants import (
    AGENT_BOOT_ID,
    TOPIC_ACTIVITY_QUERY,
    TOPIC_ACTIVITY_RESPONSE,
    TOPIC_MEDIA_COMMAND,
    TOPIC_STATUS,
)

LOG = logging.getLogger("pc-control-agent")
_MEDIA_DEDUP_LOCK = threading.Lock()
_INFLIGHT_MEDIA_COMMANDS: set[tuple[int, str]] = set()


def _is_media_command_expired(action: Any, command_id: str, expires: Any) -> bool:
    if expires is None:
        return False
    try:
        expires_ts = float(expires)
    except (TypeError, ValueError):
        LOG.warning("Ignoring media command %s with invalid expires=%r", action, expires)
        return True
    if not math.isfinite(expires_ts) or time.time() > expires_ts:
        LOG.info("Ignoring expired media command %s (%s)", action, command_id)
        return True
    return False


def _claim_media_inflight(agent: Any, action: Any, command_id: str) -> tuple[int, str] | None:
    is_processed_fn = getattr(agent, "is_command_processed", None)
    with _MEDIA_DEDUP_LOCK:
        if callable(is_processed_fn) and is_processed_fn(command_id):
            LOG.info("Ignoring duplicate media command %s (%s)", action, command_id)
            return None
        key = (id(agent), command_id)
        if key in _INFLIGHT_MEDIA_COMMANDS:
            LOG.info("Ignoring in-flight duplicate media command %s (%s)", action, command_id)
            return None
        _INFLIGHT_MEDIA_COMMANDS.add(key)
        return key


def handle_media_command_payload(agent: Any, payload_str: str) -> None:
    inflight_key: tuple[int, str] | None = None
    try:
        cmd = json.loads(payload_str)
        if not isinstance(cmd, dict):
            LOG.warning("Invalid media command payload type: %s", type(cmd).__name__)
            return
        sig_ok, sig_reason = verify_command_signature(cmd, topic=TOPIC_MEDIA_COMMAND)
        if not sig_ok:
            LOG.warning("Rejecting media command %r: HMAC verification failed (%s)", cmd.get("id"), sig_reason)
            return
        action = cmd.get("action")
        raw_id = cmd.get("id")
        command_id = str(raw_id).strip() if raw_id is not None else ""
        if _is_media_command_expired(action, command_id, cmd.get("expires")):
            return
        if command_id:
            inflight_key = _claim_media_inflight(agent, action, command_id)
            if inflight_key is None:
                return
        kwargs = {k: v for k, v in cmd.items() if k not in {"action", "id", "expires", "sig"}}
        LOG.info("Received media command: %s (args: %s)", action, kwargs)
        if agent.media_manager.execute_command(action, **kwargs) is False:
            LOG.warning("Media command %s (%s) was not executed; leaving ID unrecorded for retry", action, command_id)
            return
        if command_id:
            agent.remember_command(command_id)
    except Exception:
        LOG.exception("Failed executing media command")
    finally:
        if inflight_key is not None:
            with _MEDIA_DEDUP_LOCK:
                _INFLIGHT_MEDIA_COMMANDS.discard(inflight_key)


def _execute_activity_query_db(db: Any, req: dict[str, Any], live_session: Any) -> Any:
    from core.activity_db import merge_live_session_into_summary, merge_live_session_into_timeline

    qtype, qval = req.get("type", "summary"), req.get("val", "")
    if qtype in ("summary", "timeline"):
        bounds = db._resolve_day_bounds(qval, day_start_ts=req.get("day_start_ts"), day_end_ts=req.get("day_end_ts"))
        if bounds is None:
            return []
        b_start, b_end = bounds
        if live_session and hasattr(db, "has_recorded_session") and db.has_recorded_session(live_session["app_name"], live_session["started_at"]):
            live_session = None
        if qtype == "summary":
            return merge_live_session_into_summary(db.get_day_summary(qval, day_start_ts=b_start, day_end_ts=b_end), live_session, b_start, b_end)
        return merge_live_session_into_timeline(db.get_day_timeline(qval, day_start_ts=b_start, day_end_ts=b_end), live_session, b_start, b_end)
    if qtype == "at":
        target_ts = float(qval)
        res = db.get_activity_at(target_ts)
        if res is None and isinstance(live_session, dict) and float(live_session["started_at"]) <= target_ts <= float(live_session["ended_at"]):
            return {**live_session, "duration_sec": round(float(live_session["ended_at"]) - float(live_session["started_at"]), 2), "active": True}
        return res
    return []


def handle_activity_query(agent: Any, payload_str: str) -> None:
    req: dict[str, Any] = {}
    try:
        parsed = json.loads(payload_str)
        if not isinstance(parsed, dict):
            raise ValueError(f"Expected JSON object for activity query, got {type(parsed).__name__}")
        req = parsed
        sig_ok, sig_reason = verify_command_signature(parsed, topic=TOPIC_ACTIVITY_QUERY)
        if not sig_ok:
            LOG.warning("Rejecting activity query %r: HMAC verification failed (%s)", parsed.get("id"), sig_reason)
            agent.mqtt.publish(TOPIC_ACTIVITY_RESPONSE, payload=json.dumps({"req": req, "result": [], "error": sig_reason}, ensure_ascii=False), qos=1)
            return
        from core.activity_db import get_activity_db

        live_session = agent.snapshot_active_session() if hasattr(agent, "snapshot_active_session") else None
        res = _execute_activity_query_db(get_activity_db(), req, live_session)
        agent.mqtt.publish(TOPIC_ACTIVITY_RESPONSE, payload=json.dumps({"req": req, "result": res}, ensure_ascii=False), qos=1)
    except Exception as e:
        LOG.exception("Failed handling activity query")
        try:
            agent.mqtt.publish(TOPIC_ACTIVITY_RESPONSE, payload=json.dumps({"req": req, "result": [], "error": str(e)}, ensure_ascii=False), qos=1)
        except Exception as pub_exc:
            LOG.debug("Failed publishing activity query error response: %s", pub_exc)


def connect_mqtt_with_retry(agent: Any, max_attempts: int | None = None, timeout_per_attempt: float = 20) -> bool:
    retry_delay = 1
    attempts = 0
    connect_timeout = max(1.0, min(float(timeout_per_attempt), 5.0))
    keepalive_s = max(20, int(timeout_per_attempt))
    mqtt_cfg = agent.config.get("mqtt", {})
    host = mqtt_cfg.get("host")
    port = int(mqtt_cfg.get("port", 8883))
    if not host:
        LOG.error("Missing mqtt.host in connect_with_retry")
        return False

    while not agent.stop_event.is_set():
        attempts += 1
        try:
            if hasattr(agent.mqtt, "_connect_timeout"):
                agent.mqtt._connect_timeout = connect_timeout
            agent.mqtt.connect(host, port, keepalive=keepalive_s)
            return True
        except Exception:
            LOG.warning("Desktop MQTT connection attempt %d failed", attempts)
            if max_attempts and attempts >= max_attempts:
                return False
            agent.stop_event.wait(retry_delay)
            retry_delay = min(5, retry_delay * 2)
    return False


def publish_agent_shutdown_notice(agent: Any, *, cmd_id_prefix: str, wait_sleep_sec: float, include_graceful: bool) -> None:
    try:
        now_ts = int(time.time())
        agent.mqtt.publish("pc/main/command", f"LED_OFF|{cmd_id_prefix}-{now_ts}|{now_ts + 30}", qos=1)
    except Exception as exc:
        LOG.debug("Skipping LED_OFF publish on shutdown (%s): %s", cmd_id_prefix, exc)

    try:
        status_payload: dict[str, Any] = {
            "state": "offline",
            "agent": "desktop",
            "ts": time.time(),
            "boot_id": AGENT_BOOT_ID,
        }
        if include_graceful:
            status_payload["event"] = "graceful_shutdown"
            status_payload["reason"] = "windows_shutdown"

        pub_info = agent.mqtt.publish(
            TOPIC_STATUS,
            json.dumps(status_payload, ensure_ascii=False),
            qos=1,
            retain=True,
        )
        try:
            pub_info.wait_for_publish(timeout=1.5)
        except Exception as wait_exc:
            LOG.debug("MQTT publish wait skipped on shutdown: %s", wait_exc)
        time.sleep(wait_sleep_sec)
    except Exception as exc:
        LOG.debug("Shutdown status publish failed: %s", exc)
