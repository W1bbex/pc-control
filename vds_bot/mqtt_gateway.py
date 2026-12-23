#!/usr/bin/env python3

from __future__ import annotations

import json
import logging
import secrets
import threading
import time
from collections import deque
from typing import Any

import paho.mqtt.client as mqtt
from paho.mqtt.enums import CallbackAPIVersion

from . import mqtt_protocol
from .health_engine import HealthEngine, parse_ts

LOG = logging.getLogger("pc-control-bot.mqtt_gateway")
UNLOCK_CONFIRM_SECONDS = 3.0
EVENT_QUEUE_LIMIT = 1000

# ESP Topics
TOPIC_ESP_COMMAND = "pc/main/command"
TOPIC_ESP_STATUS = "pc/main/esp/status"
TOPIC_PHYSICAL_INPUT = "pc/main/physical_input"

# System Agent (boot_agent.py) Topics
TOPIC_SYSTEM_COMMAND = "pc/main/windows/system/command"
TOPIC_SYSTEM_STATUS = "pc/main/windows/system/status"
TOPIC_SYSTEM_ACK = "pc/main/windows/system/ack"

# Desktop Agent (agent.py) Topics
TOPIC_DESKTOP_COMMAND = "pc/main/windows/command"
TOPIC_DESKTOP_STATUS = "pc/main/windows/status"
TOPIC_DESKTOP_ACK = "pc/main/windows/ack"

# General ACK, Telemetry & Screenshot Topics
TOPIC_GENERAL_ACK = "pc/main/ack"
TOPIC_TELEMETRY = "pc/main/windows/telemetry"
TOPIC_SYSTEM_TELEMETRY = "pc/main/windows/system/telemetry"
TOPIC_TELEMETRY_LEGACY = "pc/main/telemetry"
TOPIC_SCREENSHOT = "pc/main/windows/screenshot"
TOPIC_MEDIA_STATUS = "pc/main/windows/media/status"
TOPIC_MEDIA_COMMAND = "pc/main/windows/media/command"
TOPIC_ACTIVITY_QUERY = "pc/main/windows/activity/query"
TOPIC_ACTIVITY_RESPONSE = "pc/main/windows/activity/response"


class MqttGateway:
    def __init__(
        self, username: str, password: str, host: str = "127.0.0.1", port: int = 1883,
        on_event_callback: Any = None, *, use_tls: bool | None = None, ca_certs: str | None = None,
    ) -> None:
        self.username = username
        self.password = password
        self.host = host
        self.port = port
        self.on_event_callback = on_event_callback
        self.use_tls = (port == 8883) if use_tls is None else bool(use_tls)
        self.ca_certs = (ca_certs or "").strip()

        self.mqtt_online = False
        self.health = HealthEngine()
        self._unlock_candidate: Any = None
        self.health.update("telegram", "unknown")

        self.pending_commands: dict[str, dict[str, Any]] = {}
        self.pending_lock = threading.Lock()
        self.last_media_state: dict[str, Any] = {}
        self._stop_event = threading.Event()
        self.health_thread = threading.Thread(target=self._health_loop, daemon=True)

        self._event_queue: deque[tuple[str, Any]] = deque()
        self._command_acks: deque[tuple[str, Any]] = deque()
        self._events_available = threading.Condition()
        self._dispatch_stopping = False
        self._dispatch_thread = threading.Thread(target=self._dispatch_loop, daemon=True, name="mqtt-event-dispatcher")

        self.client = mqtt.Client(
            callback_api_version=CallbackAPIVersion.VERSION2,
            client_id=f"pc-control-bot-{secrets.token_hex(4)}", clean_session=True,
        )
        self.client.reconnect_delay_set(min_delay=1, max_delay=120)
        self.client.username_pw_set(self.username, self.password)
        if self.use_tls:
            self.client.tls_set(ca_certs=self.ca_certs or None)
        self.client.on_connect = self._on_connect
        self.client.on_subscribe = self._on_subscribe
        self.client.on_disconnect = self._on_disconnect
        self.client.on_message = self._on_message
        self._pending_subscribe_mid: int | None = None
        self._esp_pbtn_locked: bool | None = None
        self._publish_local = threading.local()

    @property
    def last_publish_outcome(self) -> str:
        local = getattr(self, "_publish_local", None)
        return str(getattr(local, "outcome", "rejected")) if local is not None else "rejected"

    @last_publish_outcome.setter
    def last_publish_outcome(self, value: str) -> None:
        if getattr(self, "_publish_local", None) is None:
            self._publish_local = threading.local()
        self._publish_local.outcome = value

    def start(self) -> None:
        self._stop_event.clear()
        with self._events_available:
            self._dispatch_stopping = False
        if not self.health_thread.is_alive() and self.health_thread.ident is not None:
            self.health_thread = threading.Thread(target=self._health_loop, daemon=True)
        if not self._dispatch_thread.is_alive() and self._dispatch_thread.ident is not None:
            self._dispatch_thread = threading.Thread(target=self._dispatch_loop, daemon=True, name="mqtt-event-dispatcher")
        try:
            self.client.connect_async(self.host, self.port, keepalive=30)
            self.client.loop_start()
            if not self.health_thread.is_alive():
                self.health_thread.start()
            if not self._dispatch_thread.is_alive():
                self._dispatch_thread.start()
            LOG.info("MQTT gateway thread started")
        except Exception:
            LOG.exception("MQTT gateway connect failed")

    def stop(self, timeout: float = 2.0) -> None:
        self._stop_event.set()
        try:
            if hasattr(self, "client") and self.client is not None:
                self.client.disconnect()
                self.client.loop_stop()
        except Exception as e:
            LOG.warning("Error stopping MQTT client: %s", e)
        current = threading.current_thread()
        if self.health_thread.is_alive() and self.health_thread is not current:
            self.health_thread.join(timeout=timeout)
        with self._events_available:
            self._dispatch_stopping = True
            self._events_available.notify_all()
        if self._dispatch_thread.is_alive() and self._dispatch_thread is not current:
            self._dispatch_thread.join(timeout=timeout)

    @property
    def system_status(self) -> str:
        return self.health.get_status("windows_system")

    @property
    def system_session(self) -> str:
        return self.health.get_status("windows_session")

    @property
    def desktop_status(self) -> str:
        return self.health.get_status("windows_desktop")

    @property
    def esp_status(self) -> str:
        return self.health.get_status("esp")

    def _on_connect(self, client: Any, userdata: Any, flags: Any, reason_code: Any, properties: Any = None) -> None:
        if reason_code == 0:
            topics = [
                (TOPIC_SYSTEM_STATUS, 1), (TOPIC_DESKTOP_STATUS, 1), (TOPIC_ESP_STATUS, 1),
                (TOPIC_PHYSICAL_INPUT, 1), (TOPIC_SYSTEM_ACK, 1), (TOPIC_DESKTOP_ACK, 1),
                (TOPIC_GENERAL_ACK, 1), (TOPIC_TELEMETRY, 1), (TOPIC_SYSTEM_TELEMETRY, 1),
                (TOPIC_TELEMETRY_LEGACY, 1), (TOPIC_SCREENSHOT, 1), (TOPIC_MEDIA_STATUS, 1),
                (TOPIC_ACTIVITY_RESPONSE, 1),
            ]
            try:
                sub_res = self.client.subscribe(topics)
            except Exception:
                LOG.exception("MQTT subscribe failed after connect")
                self.mqtt_online = False
                self.health.update("mqtt_broker", "offline")
                return

            if isinstance(sub_res, tuple) and len(sub_res) >= 2:
                sub_rc, sub_mid = sub_res[0], sub_res[1]
            else:
                sub_rc, sub_mid = mqtt.MQTT_ERR_SUCCESS, None
            if sub_rc != mqtt.MQTT_ERR_SUCCESS:
                LOG.warning("MQTT subscribe returned error code: %s", sub_rc)
                self.mqtt_online = False
                self.health.update("mqtt_broker", "offline")
                return

            self._pending_subscribe_mid = sub_mid
            LOG.info("MQTT connected, awaiting SUBACK (mid=%s)", sub_mid)
        else:
            LOG.warning("MQTT connection failed with code: %s", reason_code)

    def _on_subscribe(self, client: Any, userdata: Any, mid: Any, reason_code_list: Any, properties: Any = None) -> None:
        if self._pending_subscribe_mid is not None and mid != self._pending_subscribe_mid:
            return
        failed = mqtt_protocol.is_suback_failure(reason_code_list)
        if failed:
            LOG.warning("MQTT SUBACK rejected subscriptions: %s", failed)
            self.mqtt_online = False
            self.health.update("mqtt_broker", "offline")
            return
        self._pending_subscribe_mid = None
        self.mqtt_online = True
        self.health.update("mqtt_broker", "online")
        LOG.info("MQTT connected and subscribed successfully")

    def _on_disconnect(self, client: Any, userdata: Any, flags: Any, reason_code: Any, properties: Any = None) -> None:
        LOG.warning("MQTT disconnected: %s", reason_code)
        self.mqtt_online = False
        self._pending_subscribe_mid = None
        self._unlock_candidate = None
        self._esp_pbtn_locked = None
        with self.health.transaction():
            self.health.update("mqtt_broker", "unknown")
            self.health.set_all_unknown(exclude=["telegram"])
        self._emit_health_state()

    def _record_windows_session(self, session: Any, current: Any, boot_id: Any, ts: Any, retained: bool, source: Any) -> None:
        component = self.health.components["windows_session"]
        session, candidate = mqtt_protocol.evaluate_unlocked_session_candidate(
            session, current, boot_id, parse_ts(ts), retained, source,
            component.stale_threshold, component.status,
            getattr(self, "_unlock_candidate", None),
            time.time(), time.monotonic(), UNLOCK_CONFIRM_SECONDS,
        )
        if self.health.update("windows_session", session, boot_id=boot_id, ts=ts, is_retained=retained):
            self._unlock_candidate = candidate

    def _emit_lifecycle_event(self, event: str, data: Any, retain: bool) -> None:
        emit_data = dict(data) if isinstance(data, dict) else {}
        emit_data["_retained"] = bool(retain)
        self._emit(event, emit_data)

    _parse_json_dict = staticmethod(mqtt_protocol.parse_json_dict)

    def _on_esp_status_message(self, payload: str, retain: bool) -> None:
        should_process, current, boot_id, ts, pbtn_locked = mqtt_protocol.parse_esp_status(payload, retain)
        if not should_process:
            return
        try:
            updated = self.health.update("esp", current, boot_id=boot_id, ts=ts, is_retained=retain)
            if pbtn_locked is not None and (updated or not retain):
                self._esp_pbtn_locked = pbtn_locked
            self._emit_health_state()
        except Exception as e:
            LOG.warning("Failed to update esp health: %s", e)

    def _on_system_status_message(self, payload: str, retain: bool) -> None:
        data, current, session, boot_id, ts = mqtt_protocol.parse_system_status(payload)
        try:
            with self.health.transaction():
                ok, event = mqtt_protocol.apply_status_graceful_shutdown(
                    self.health, "windows_system", data, boot_id, ts, retain,
                )
                if not ok:
                    return
                self.health.update("windows_system", current, boot_id=boot_id, ts=ts, is_retained=retain)
                self._record_windows_session(session, current, boot_id, ts, retain, data.get("session_source"))
            if event in ("graceful_shutdown", "stealth_exit"):
                self._emit_lifecycle_event(event, data, retain)
            self._emit_health_state()
        except Exception as e:
            LOG.warning("Failed to update windows_system/session health: %s", e)

    def _on_desktop_status_message(self, payload: str, retain: bool) -> None:
        data, current, boot_id, ts = mqtt_protocol.parse_desktop_status(payload)
        try:
            with self.health.transaction():
                ok, event = mqtt_protocol.apply_status_graceful_shutdown(
                    self.health, "windows_desktop", data, boot_id, ts, retain,
                )
                if not ok:
                    return
                self.health.update("windows_desktop", current, boot_id=boot_id, ts=ts, is_retained=retain)
            if event in ("graceful_shutdown", "stealth_exit"):
                self._emit_lifecycle_event(event, data, retain)
            self._emit_health_state()
        except Exception as e:
            LOG.warning("Failed to update windows_desktop health: %s", e)

    def _on_telemetry_message(self, topic: str, payload: str, retain: bool) -> None:
        try:
            telemetry_data = self._parse_json_dict(payload, "Telemetry payload")
            ts, boot_id = telemetry_data.get("ts", telemetry_data.get("timestamp")), telemetry_data.get("boot_id")
            accepted = self.health.update("telemetry", "fresh", ts=ts, boot_id=boot_id, is_retained=retain)
            self._emit_health_state()
            if accepted and self.health.get_status("telemetry") == "fresh":
                self._emit("telemetry", {**telemetry_data, "_retained": True} if retain else telemetry_data)
            else:
                LOG.debug("Ignoring stale/rejected telemetry on %s (retained=%s, status=%s)", topic, retain, self.health.get_status("telemetry"))
        except Exception as e:
            LOG.warning("Failed parsing telemetry on %s: %s", topic, e)

    def _on_json_event_message(self, topic: str, payload: str) -> None:
        label, event_name, update_media = {
            TOPIC_MEDIA_STATUS: ("media status", "media_status", True),
            TOPIC_ACTIVITY_RESPONSE: ("activity response", "activity_response", False),
            TOPIC_PHYSICAL_INPUT: ("physical_input payload", "physical_input", False),
        }[topic]
        try:
            data = self._parse_json_dict(payload, label)
            if update_media:
                self.last_media_state = data
            self._emit(event_name, data)
        except Exception as e:
            LOG.warning("Failed parsing %s: %s", label, e)

    def _on_message(self, client: Any, userdata: Any, message: Any) -> None:
        topic = message.topic
        if topic == TOPIC_SCREENSHOT:
            self._emit("screenshot_image", message.payload)
            return

        payload = message.payload.decode("utf-8", errors="replace").strip()
        if topic in (TOPIC_MEDIA_STATUS, TOPIC_ACTIVITY_RESPONSE, TOPIC_PHYSICAL_INPUT):
            self._on_json_event_message(topic, payload)
            return

        status_handlers = {
            TOPIC_ESP_STATUS: self._on_esp_status_message,
            TOPIC_SYSTEM_STATUS: self._on_system_status_message,
            TOPIC_DESKTOP_STATUS: self._on_desktop_status_message,
        }
        handler = status_handlers.get(topic)
        if handler is not None:
            handler(payload, message.retain)
        elif topic in {TOPIC_SYSTEM_ACK, TOPIC_DESKTOP_ACK, TOPIC_GENERAL_ACK}:
            try:
                self._handle_ack(json.loads(payload))
            except ValueError as e:
                LOG.warning("Failed handling ACK on %s: %s", topic, e)
        elif topic in {TOPIC_TELEMETRY, TOPIC_TELEMETRY_LEGACY, TOPIC_SYSTEM_TELEMETRY}:
            self._on_telemetry_message(topic, payload, message.retain)

    def _handle_ack(self, ack_data: Any) -> None:
        cmd_id, result = mqtt_protocol.validate_ack_payload(ack_data)

        callback = getattr(self, "on_event_callback", None)
        with self.pending_lock:
            entry = self.pending_commands.get(cmd_id)
            if entry is not None and result != "duplicate_ignored":
                if callback:
                    with self._events_available:
                        self._command_acks.append(("ack", ack_data))
                        self._events_available.notify()
                if result == "progress":
                    t_val = entry.get("timeout")
                    timeout_sec = int(t_val) if t_val is not None else 30
                    entry["expires"] = int(time.time()) + timeout_sec
                else:
                    del self.pending_commands[cmd_id]
                return

        if result == "duplicate_ignored":
            LOG.debug("Ignoring duplicate delivery ACK for cmd %s", cmd_id)
        if callback:
            self._emit("ack", ack_data)

    def _health_loop(self) -> None:
        while not self._stop_event.is_set():
            if self._stop_event.wait(5.0):
                break
            now = time.time()
            if self.mqtt_online:
                # Check for stale components
                changed = self.health.check_all_stale()
                if changed:
                    self._emit_health_state()

            # Check for timed out commands regardless of broker status so pending entries never leak
            expired = []
            with self.pending_lock:
                for cmd_id, data in list(self.pending_commands.items()):
                    if now > data["expires"]:
                        self._emit("command_timeout", {"id": cmd_id, "action": data.get("action")}, required=True)
                        expired.append(cmd_id)
                        del self.pending_commands[cmd_id]

            for cmd_id in expired:
                LOG.warning("Command %s timed out", cmd_id)

    def _emit_health_state(self) -> None:
        statuses = self.health.get_statuses()
        self._emit("health_update", {
            "esp_status": statuses["esp"],
            "esp_pbtn_locked": getattr(self, "_esp_pbtn_locked", None),
            "system_status": statuses["windows_system"],
            "system_session": statuses["windows_session"],
            "desktop_status": statuses["windows_desktop"],
            "telemetry": statuses["telemetry"],
            "mqtt_broker": statuses["mqtt_broker"],
        })

    def _emit(self, event_name: str, data: Any, *, required: bool = False) -> None:
        if not self.on_event_callback:
            return
        with self._events_available:
            # Keep timeouts in arrival order so a queued screenshot can be delivered first.
            if required or len(self._event_queue) < EVENT_QUEUE_LIMIT:
                self._event_queue.append((event_name, data))
                self._events_available.notify()
                return
        LOG.warning("Event queue full, dropping event: %s", event_name)

    def _dispatch_loop(self) -> None:
        while True:
            with self._events_available:
                self._events_available.wait_for(
                    lambda: self._command_acks or self._event_queue or self._dispatch_stopping
                )
                if self._command_acks:
                    event_name, data = self._command_acks.popleft()
                elif self._event_queue:
                    event_name, data = self._event_queue.popleft()
                else:
                    return
            try:
                if self.on_event_callback:
                    self.on_event_callback(event_name, data)
            except Exception:
                LOG.exception("Error in event callback for %s", event_name)

    def publish(self, topic: str, payload: Any, qos: int = 1) -> bool:
        self.last_publish_outcome = "rejected"
        if not self.mqtt_online:
            LOG.warning("Cannot publish to %s: MQTT offline", topic)
            return False
        if not self.client:
            return False
        try:
            msg_info = self.client.publish(topic, payload, qos=qos)
            if msg_info.rc == mqtt.MQTT_ERR_SUCCESS:
                self.last_publish_outcome = "sent"
                return True
            if (
                msg_info.rc == mqtt.MQTT_ERR_NO_CONN
                and qos >= 1
                and getattr(msg_info, "mid", None) is not None
                and isinstance(getattr(self.client, "_out_messages", None), dict)
                and msg_info.mid in self.client._out_messages
            ):
                self.last_publish_outcome = "queued_uncertain"
                LOG.warning("Publish to %s queued in Paho outbox while disconnected (mid=%s)", topic, msg_info.mid)
            return False
        except Exception:
            LOG.exception("Publish to %s failed", topic)
            return False

    def _publish_signed_target_action(self, target: str, topic: str, prefix: str, action: str, args: Any = None, timeout: int = 30, command_id: str | None = None) -> str | None:
        action_id = command_id or self.generate_command_id(prefix)
        timeout_sec, expires, payload = mqtt_protocol.build_signed_action_envelope(action_id, action, args, timeout, topic)
        with self.pending_lock:
            self.pending_commands[action_id] = {"action": action, "expires": expires, "timeout": timeout_sec, "target": target}
        success = self.publish(topic, payload)
        if not success and self.last_publish_outcome != "queued_uncertain":
            with self.pending_lock:
                self.pending_commands.pop(action_id, None)
        return action_id if success else None

    def publish_esp_action(self, action: str, value: Any = None, command_id: str | None = None) -> str | None:
        action_id = command_id or self.generate_command_id("esp")
        expires = int(time.time()) + 30
        payload = mqtt_protocol.format_esp_action_payload(action, action_id, expires, value=value)
        with self.pending_lock:
            self.pending_commands[action_id] = {"action": action, "expires": expires, "timeout": 30, "target": "esp"}
        success = self.publish(TOPIC_ESP_COMMAND, payload)
        if not success and self.last_publish_outcome != "queued_uncertain":
            with self.pending_lock:
                self.pending_commands.pop(action_id, None)
        return action_id if success else None

    @staticmethod
    def generate_command_id(prefix: str) -> str:
        return f"{prefix}-{int(time.time()*1000)}-{secrets.token_hex(3)}"

    def publish_system_action(self, action: str, args: Any = None, timeout: int = 30, command_id: str | None = None) -> str | None:
        """Publish signed action to boot_agent.py on TOPIC_SYSTEM_COMMAND."""
        return self._publish_signed_target_action("system", TOPIC_SYSTEM_COMMAND, "sys", action, args, timeout, command_id)

    def publish_desktop_action(self, action: str, args: Any = None, timeout: int = 30, command_id: str | None = None) -> str | None:
        """Publish signed action to agent.py on TOPIC_DESKTOP_COMMAND."""
        if action.lower() == "screenshot" and (timeout == 30 or timeout is None):
            timeout = 35
        return self._publish_signed_target_action("desktop", TOPIC_DESKTOP_COMMAND, "desk", action, args, timeout, command_id)

    def send_media_command(self, action: str, **kwargs: Any) -> bool:
        command_id = kwargs.pop("id", None) or self.generate_command_id("media")
        payload = mqtt_protocol.build_media_command_payload(action, command_id, TOPIC_MEDIA_COMMAND, **kwargs)
        return self.publish(TOPIC_MEDIA_COMMAND, payload, qos=1)

    def query_activity(
        self, qtype: str, val: str, *, request_id: str | None = None,
        day_start_ts: float | None = None, day_end_ts: float | None = None,
    ) -> bool:
        req_id = request_id or self.generate_command_id("act")
        payload = mqtt_protocol.build_activity_query_payload(
            req_id, qtype, val, TOPIC_ACTIVITY_QUERY, day_start_ts=day_start_ts, day_end_ts=day_end_ts,
        )
        return self.publish(TOPIC_ACTIVITY_QUERY, payload, qos=1)
