#!/usr/bin/env python3

from __future__ import annotations

import json
import logging
import secrets
import threading
import time
from collections import deque

import paho.mqtt.client as mqtt

from core.command_auth import sign_command_payload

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
    def __init__(self, username, password, host="127.0.0.1", port=1883, on_event_callback=None):
        self.username = username
        self.password = password
        self.host = host
        self.port = port
        self.on_event_callback = on_event_callback

        self.mqtt_online = False
        self.health = HealthEngine()
        self._unlock_candidate = None
        self.health.update("telegram", "unknown")

        self.pending_commands = {}
        self.pending_lock = threading.Lock()
        self.last_media_state = {}
        self._stop_event = threading.Event()
        self.health_thread = threading.Thread(target=self._health_loop, daemon=True)

        self._event_queue: deque = deque()
        self._command_acks: deque = deque()
        self._events_available = threading.Condition()
        self._dispatch_stopping = False
        self._dispatch_thread = threading.Thread(target=self._dispatch_loop, daemon=True, name="mqtt-event-dispatcher")

        self.client = mqtt.Client(
            callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
            client_id=f"pc-control-bot-{secrets.token_hex(4)}",
            clean_session=True,
        )
        self.client.reconnect_delay_set(min_delay=1, max_delay=120)
        self.client.username_pw_set(self.username, self.password)
        self.client.on_connect = self._on_connect
        self.client.on_subscribe = self._on_subscribe
        self.client.on_disconnect = self._on_disconnect
        self.client.on_message = self._on_message
        self._pending_subscribe_mid = None
        self.last_publish_outcome = "rejected"

    def start(self):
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

    def stop(self, timeout=2.0):
        self._stop_event.set()
        try:
            if hasattr(self, "client") and self.client is not None:
                self.client.loop_stop()
                self.client.disconnect()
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
    def system_status(self):
        return self.health.get_status("windows_system")

    @property
    def system_session(self):
        return self.health.get_status("windows_session")

    @property
    def desktop_status(self):
        return self.health.get_status("windows_desktop")

    @property
    def esp_status(self):
        return self.health.get_status("esp")

    def _on_connect(self, client, userdata, flags, reason_code, properties=None):
        if reason_code == 0:
            topics = [
                (TOPIC_SYSTEM_STATUS, 1),
                (TOPIC_DESKTOP_STATUS, 1),
                (TOPIC_ESP_STATUS, 1),
                (TOPIC_PHYSICAL_INPUT, 1),
                (TOPIC_SYSTEM_ACK, 1),
                (TOPIC_DESKTOP_ACK, 1),
                (TOPIC_GENERAL_ACK, 1),
                (TOPIC_TELEMETRY, 1),
                (TOPIC_SYSTEM_TELEMETRY, 1),
                (TOPIC_TELEMETRY_LEGACY, 1),
                (TOPIC_SCREENSHOT, 1),
                (TOPIC_MEDIA_STATUS, 1),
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

    def _on_subscribe(self, client, userdata, mid, reason_code_list, properties=None):
        if self._pending_subscribe_mid is not None and mid != self._pending_subscribe_mid:
            return
        codes = reason_code_list if isinstance(reason_code_list, (list, tuple)) else [reason_code_list]
        failed = []
        for code in codes:
            if getattr(code, "is_failure", False):
                failed.append(code)
            elif isinstance(code, int) and code >= 128:
                failed.append(code)
        if failed:
            LOG.warning("MQTT SUBACK rejected subscriptions: %s", failed)
            self.mqtt_online = False
            self.health.update("mqtt_broker", "offline")
            return
        self._pending_subscribe_mid = None
        self.mqtt_online = True
        self.health.update("mqtt_broker", "online")
        LOG.info("MQTT connected and subscribed successfully")

    def _on_disconnect(self, client, userdata, flags, reason_code, properties=None):
        LOG.warning("MQTT disconnected: %s", reason_code)
        self.mqtt_online = False
        self._unlock_candidate = None
        self._esp_pbtn_locked = None
        with self.health.transaction():
            self.health.update("mqtt_broker", "unknown")
            self.health.set_all_unknown(exclude=["telegram"])
        self._emit_health_state()

    def _record_windows_session(self, session, current, boot_id, ts, retained, source):
        component = self.health.components["windows_session"]
        sample_ts = parse_ts(ts)
        candidate = None
        if session == "unlocked":
            session = "unknown"
            if (current == "online" and not retained and sample_ts and sample_ts > 0
                    and abs(time.time() - sample_ts) <= component.stale_threshold
                    and source not in ("input_desktop_accessible", "logonui_not_running")):
                now = time.monotonic()
                previous = getattr(self, "_unlock_candidate", None)
                if previous and previous[0] == boot_id and component.status != "stale":
                    candidate = previous
                else:
                    candidate = (boot_id, sample_ts, now)
                if min(sample_ts - candidate[1], now - candidate[2]) >= UNLOCK_CONFIRM_SECONDS:
                    session = "unlocked"

        if self.health.update("windows_session", session, boot_id=boot_id, ts=ts, is_retained=retained):
            self._unlock_candidate = candidate

    def _emit_lifecycle_event(self, event, data, retain):
        emit_data = dict(data) if isinstance(data, dict) else {}
        emit_data["_retained"] = bool(retain)
        self._emit(event, emit_data)

    @staticmethod
    def _parse_json_dict(payload: str, label: str) -> dict:
        data = json.loads(payload)
        if not isinstance(data, dict):
            raise ValueError(f"{label} must be a JSON object")
        return data

    def _on_esp_status_message(self, payload: str, retain: bool) -> None:
        pbtn_locked = None
        try:
            data = self._parse_json_dict(payload, "ESP status payload")
            if "event" in data and "state" not in data:
                LOG.info("ESP diagnostic retained=%s data=%s", retain, payload[:1024])
                return
            raw_state = data.get("state")
            current = str(raw_state) if raw_state is not None else "unknown"
            boot_id = data.get("boot_id")
            ts = data.get("ts")
            if isinstance(data.get("pbtn_locked"), bool):
                pbtn_locked = data["pbtn_locked"]
            LOG.info("ESP status retained=%s data=%s", retain, payload[:1024])
        except Exception:
            current, boot_id, ts = payload, None, None

        try:
            updated = self.health.update("esp", current, boot_id=boot_id, ts=ts, is_retained=retain)
            if pbtn_locked is not None and (updated or not retain):
                self._esp_pbtn_locked = pbtn_locked
            self._emit_health_state()
        except Exception as e:
            LOG.warning("Failed to update esp health: %s", e)

    def _on_system_status_message(self, payload: str, retain: bool) -> None:
        try:
            data = self._parse_json_dict(payload, "System status payload")
            current = str(data["state"]) if data.get("state") is not None else "unknown"
            session = str(data["session"]) if data.get("session") is not None else "unknown"
            boot_id, ts = data.get("boot_id"), data.get("ts")
        except Exception:
            data = {}
            current, session, boot_id, ts = payload, "unknown", None, None

        try:
            event = data.get("event")
            with self.health.transaction():
                if event == "graceful_shutdown" or data.get("state") in ("shutdown", "graceful_shutdown"):
                    accepted = self.health.set_graceful_shutdown(
                        ts=ts,
                        reason=data.get("reason", "windows_shutdown"),
                        component="windows_system",
                        boot_id=boot_id,
                        is_retained=retain,
                    )
                    if not accepted:
                        return
                    event = "graceful_shutdown"
                self.health.update("windows_system", current, boot_id=boot_id, ts=ts, is_retained=retain)
                self._record_windows_session(session, current, boot_id, ts, retain, data.get("session_source"))
            if event in ("graceful_shutdown", "stealth_exit"):
                self._emit_lifecycle_event(event, data, retain)
            self._emit_health_state()
        except Exception as e:
            LOG.warning("Failed to update windows_system/session health: %s", e)

    def _on_desktop_status_message(self, payload: str, retain: bool) -> None:
        try:
            data = self._parse_json_dict(payload, "Desktop status payload")
            current = str(data["state"]) if data.get("state") is not None else "unknown"
            boot_id, ts = data.get("boot_id"), data.get("ts")
        except Exception:
            data = {}
            current, boot_id, ts = payload, None, None

        try:
            event = data.get("event")
            with self.health.transaction():
                if event == "graceful_shutdown" or data.get("state") in ("shutdown", "graceful_shutdown"):
                    accepted = self.health.set_graceful_shutdown(
                        ts=ts,
                        reason=data.get("reason", "windows_shutdown"),
                        component="windows_desktop",
                        boot_id=boot_id,
                        is_retained=retain,
                    )
                    if not accepted:
                        return
                    event = "graceful_shutdown"
                self.health.update("windows_desktop", current, boot_id=boot_id, ts=ts, is_retained=retain)
            if event in ("graceful_shutdown", "stealth_exit"):
                self._emit_lifecycle_event(event, data, retain)
            self._emit_health_state()
        except Exception as e:
            LOG.warning("Failed to update windows_desktop health: %s", e)

    def _on_telemetry_message(self, topic: str, payload: str, retain: bool) -> None:
        try:
            telemetry_data = self._parse_json_dict(payload, "Telemetry payload")
            ts = telemetry_data.get("ts", telemetry_data.get("timestamp"))
            boot_id = telemetry_data.get("boot_id")
            accepted = self.health.update("telemetry", "fresh", ts=ts, boot_id=boot_id, is_retained=retain)
            self._emit_health_state()
            if accepted and self.health.get_status("telemetry") == "fresh":
                emitted_payload = {**telemetry_data, "_retained": True} if retain else telemetry_data
                self._emit("telemetry", emitted_payload)
            else:
                LOG.debug(
                    "Ignoring stale/rejected telemetry on %s (retained=%s, status=%s)",
                    topic, retain, self.health.get_status("telemetry"),
                )
        except Exception as e:
            LOG.warning("Failed parsing telemetry on %s: %s", topic, e)

    def _on_message(self, client, userdata, message):
        topic = message.topic
        if topic == TOPIC_SCREENSHOT:
            self._emit("screenshot_image", message.payload)
            return

        payload = message.payload.decode("utf-8", errors="replace").strip()

        if topic in (TOPIC_MEDIA_STATUS, TOPIC_ACTIVITY_RESPONSE, TOPIC_PHYSICAL_INPUT):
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
            return

        if topic == TOPIC_ESP_STATUS:
            self._on_esp_status_message(payload, message.retain)
        elif topic == TOPIC_SYSTEM_STATUS:
            self._on_system_status_message(payload, message.retain)
        elif topic == TOPIC_DESKTOP_STATUS:
            self._on_desktop_status_message(payload, message.retain)
        elif topic in {TOPIC_SYSTEM_ACK, TOPIC_DESKTOP_ACK, TOPIC_GENERAL_ACK}:
            try:
                self._handle_ack(json.loads(payload))
            except ValueError as e:
                LOG.warning("Failed handling ACK on %s: %s", topic, e)
        elif topic in {TOPIC_TELEMETRY, TOPIC_TELEMETRY_LEGACY, TOPIC_SYSTEM_TELEMETRY}:
            self._on_telemetry_message(topic, payload, message.retain)

    def _handle_ack(self, ack_data):
        if not isinstance(ack_data, dict):
            raise ValueError("ACK must be a JSON object")
        cmd_id = ack_data.get("id")
        result = ack_data.get("result")
        if not isinstance(cmd_id, str) or not cmd_id or not isinstance(result, str) or not result:
            raise ValueError("ACK must have a command ID and result")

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

    def _health_loop(self):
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

    def _emit_health_state(self):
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

    def _emit(self, event_name, data, *, required=False):
        if not self.on_event_callback:
            return
        with self._events_available:
            # Keep timeouts in arrival order so a queued screenshot can be delivered first.
            if required or len(self._event_queue) < EVENT_QUEUE_LIMIT:
                self._event_queue.append((event_name, data))
                self._events_available.notify()
                return
        LOG.warning("Event queue full, dropping event: %s", event_name)

    def _dispatch_loop(self):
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

    def publish(self, topic, payload, qos=1):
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
                LOG.warning(
                    "Publish to %s queued in Paho outbox while disconnected (mid=%s)",
                    topic,
                    msg_info.mid,
                )
            return False
        except Exception:
            LOG.exception("Publish to %s failed", topic)
            return False

    def publish_esp_action(self, action, value=None, command_id=None):
        action_id = command_id or self.generate_command_id("esp")
        expires = int(time.time()) + 30
        payload = f"{action}|{action_id}|{expires}"
        if value is not None:
            payload += f"|{value}"

        with self.pending_lock:
            self.pending_commands[action_id] = {"action": action, "expires": expires, "timeout": 30, "target": "esp"}

        success = self.publish(TOPIC_ESP_COMMAND, payload)
        if not success:
            if self.last_publish_outcome != "queued_uncertain":
                with self.pending_lock:
                    self.pending_commands.pop(action_id, None)
            return None

        return action_id

    @staticmethod
    def generate_command_id(prefix: str) -> str:
        return f"{prefix}-{int(time.time()*1000)}-{secrets.token_hex(3)}"

    def publish_system_action(self, action, args=None, timeout=30, command_id=None):
        """
        Publishes to pc/main/windows/system/command (boot_agent.py).
        Actions: "unlock", "lock", "sleep", "restart", "shutdown"
        Payload schema: {"id": "...", "action": "...", "expires": <unix_ts>, "args": {...}}
        """
        action_id = command_id or self.generate_command_id("sys")
        timeout_sec = int(timeout) if timeout is not None else 30
        expires = int(time.time()) + timeout_sec
        payload_data = sign_command_payload({
            "id": action_id,
            "action": action.lower(),
            "expires": expires,
            "args": args or {},
        }, topic=TOPIC_SYSTEM_COMMAND)

        with self.pending_lock:
            self.pending_commands[action_id] = {"action": action, "expires": expires, "timeout": timeout_sec, "target": "system"}

        success = self.publish(TOPIC_SYSTEM_COMMAND, json.dumps(payload_data))
        if not success:
            if self.last_publish_outcome != "queued_uncertain":
                with self.pending_lock:
                    self.pending_commands.pop(action_id, None)
            return None

        return action_id

    def publish_desktop_action(self, action, args=None, timeout=30, command_id=None):
        """
        Publishes to pc/main/windows/command (agent.py).
        Actions: "launch_app", "cancel_workspace", "screen_off", "lock", "sleep", "restart", "shutdown", "volume"
        Payload schema: {"id": "...", "action": "...", "expires": <unix_ts>, "args": {...}}
        """
        if action.lower() == "screenshot" and (timeout == 30 or timeout is None):
            timeout = 35
        action_id = command_id or self.generate_command_id("desk")
        timeout_sec = int(timeout) if timeout is not None else 30
        expires = int(time.time()) + timeout_sec
        payload_data = sign_command_payload({
            "id": action_id,
            "action": action.lower(),
            "expires": expires,
            "args": args or {},
        }, topic=TOPIC_DESKTOP_COMMAND)

        with self.pending_lock:
            self.pending_commands[action_id] = {"action": action, "expires": expires, "timeout": timeout_sec, "target": "desktop"}

        success = self.publish(TOPIC_DESKTOP_COMMAND, json.dumps(payload_data))
        if not success:
            if self.last_publish_outcome != "queued_uncertain":
                with self.pending_lock:
                    self.pending_commands.pop(action_id, None)
            return None

        return action_id

    def send_media_command(self, action: str, **kwargs):
        command_id = kwargs.pop("id", None) or self.generate_command_id("media")
        expires = kwargs.pop("expires", None)
        if expires is None:
            expires = int(time.time()) + 30
        payload_dict = sign_command_payload(
            {"id": command_id, "action": action, "expires": expires, **kwargs},
            topic=TOPIC_MEDIA_COMMAND,
        )
        payload = json.dumps(payload_dict, ensure_ascii=False)
        return self.publish(TOPIC_MEDIA_COMMAND, payload, qos=1)

    def query_activity(
        self,
        qtype: str,
        val: str,
        *,
        request_id: str | None = None,
        day_start_ts: float | None = None,
        day_end_ts: float | None = None,
    ):
        req_id = request_id or self.generate_command_id("act")
        payload_dict: dict = {"id": req_id, "type": qtype, "val": val}
        if day_start_ts is not None and day_end_ts is not None:
            payload_dict["day_start_ts"] = float(day_start_ts)
            payload_dict["day_end_ts"] = float(day_end_ts)
        payload = json.dumps(sign_command_payload(payload_dict, topic=TOPIC_ACTIVITY_QUERY), ensure_ascii=False)
        return self.publish(TOPIC_ACTIVITY_QUERY, payload, qos=1)
