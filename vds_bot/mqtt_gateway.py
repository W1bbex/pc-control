#!/usr/bin/env python3

import json
import logging
import queue
import time
import secrets
import threading
import paho.mqtt.client as mqtt

try:
    from .health_engine import HealthEngine, _parse_ts
except ImportError:
    from health_engine import HealthEngine, _parse_ts

LOG = logging.getLogger("pc-control-bot.mqtt_gateway")
UNLOCK_CONFIRM_SECONDS = 3.0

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

        self._event_queue = queue.Queue(maxsize=1000)
        self._dispatch_thread = threading.Thread(target=self._dispatch_loop, daemon=True, name="mqtt-event-dispatcher")

        self.client = mqtt.Client(
            callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
            client_id=f"pc-control-bot-{secrets.token_hex(4)}",
            clean_session=True,
        )
        self.client.reconnect_delay_set(min_delay=1, max_delay=120)
        self.client.username_pw_set(self.username, self.password)
        self.client.on_connect = self._on_connect
        self.client.on_disconnect = self._on_disconnect
        self.client.on_message = self._on_message

    def start(self):
        self._stop_event.clear()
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
        for th in (getattr(self, "_dispatch_thread", None), getattr(self, "health_thread", None)):
            if th is not None and th.is_alive() and th is not threading.current_thread():
                th.join(timeout=timeout)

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
            LOG.info("MQTT connected successfully")
            self.mqtt_online = True
            self.health.update("mqtt_broker", "online")
            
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
            self.client.subscribe(topics)
        else:
            LOG.warning("MQTT connection failed with code: %s", reason_code)

    def _on_disconnect(self, client, userdata, flags, reason_code, properties=None):
        LOG.warning("MQTT disconnected: %s", reason_code)
        self.mqtt_online = False
        self._unlock_candidate = None
        self.health.update("mqtt_broker", "unknown")
        
        # When broker drops, MQTT statuses become unknown
        self.health.set_all_unknown(exclude=["telegram"])
        self._emit_health_state()

    def _record_windows_session(self, session, current, boot_id, ts, retained, source):
        component = self.health.components["windows_session"]
        sample_ts = _parse_ts(ts)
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

    def _on_message(self, client, userdata, message):
        topic = message.topic
        if topic == TOPIC_SCREENSHOT:
            # Binary image payload
            self._emit("screenshot_image", message.payload)
            return

        payload = message.payload.decode("utf-8", errors="replace").strip()

        if topic == TOPIC_MEDIA_STATUS:
            try:
                media_state = json.loads(payload)
                if not isinstance(media_state, dict):
                    raise ValueError("Media status must be a JSON object")
                self.last_media_state = media_state
                self._emit("media_status", media_state)
            except Exception as e:
                LOG.warning("Failed parsing media status: %s", e)
            return

        if topic == TOPIC_ACTIVITY_RESPONSE:
            try:
                data = json.loads(payload)
                self._emit("activity_response", data)
            except Exception as e:
                LOG.warning("Failed parsing activity response: %s", e)
            return

        if topic == TOPIC_ESP_STATUS:
            try:
                data = json.loads(payload)
                if isinstance(data, dict) and "event" in data and "state" not in data:
                    LOG.info("ESP diagnostic retained=%s data=%s", message.retain, payload[:1024])
                    return
                current = str(data.get("state", "unknown"))
                boot_id = data.get("boot_id")
                ts = data.get("ts")
                LOG.info("ESP status retained=%s data=%s", message.retain, payload[:1024])
            except Exception:
                current, boot_id, ts = payload, None, None
                
            try:
                self.health.update("esp", current, boot_id=boot_id, ts=ts, is_retained=message.retain)
                self._emit_health_state()
            except Exception as e:
                LOG.warning("Failed to update esp health: %s", e)
            return

        if topic == TOPIC_SYSTEM_STATUS:
            try:
                data = json.loads(payload)
                current = str(data.get("state", "unknown"))
                session = str(data.get("session", "unknown"))
                boot_id = data.get("boot_id")
                ts = data.get("ts")
            except Exception:
                data = {}
                current, session, boot_id, ts = payload, "unknown", None, None
                
            try:
                if isinstance(data, dict):
                    if data.get("event") == "graceful_shutdown" or data.get("state") in ("shutdown", "graceful_shutdown"):
                        self.health.set_graceful_shutdown(ts=ts, reason=data.get("reason", "windows_shutdown"))
                        self._emit("graceful_shutdown", data)
                    elif data.get("event") == "stealth_exit":
                        self._emit("stealth_exit", data)
                self.health.update("windows_system", current, boot_id=boot_id, ts=ts, is_retained=message.retain)
                self._record_windows_session(session, current, boot_id, ts, message.retain, data.get("session_source"))
                self._emit_health_state()
            except Exception as e:
                LOG.warning("Failed to update windows_system/session health: %s", e)
            return

        if topic == TOPIC_DESKTOP_STATUS:
            try:
                data = json.loads(payload)
                current = str(data.get("state", "unknown"))
                boot_id = data.get("boot_id")
                ts = data.get("ts")
            except Exception:
                data = {}
                current, boot_id, ts = payload, None, None
                
            try:
                if isinstance(data, dict):
                    if data.get("event") == "graceful_shutdown" or data.get("state") in ("shutdown", "graceful_shutdown"):
                        self.health.set_graceful_shutdown(ts=ts, reason=data.get("reason", "windows_shutdown"))
                        self._emit("graceful_shutdown", data)
                    elif data.get("event") == "stealth_exit":
                        self._emit("stealth_exit", data)
                self.health.update("windows_desktop", current, boot_id=boot_id, ts=ts, is_retained=message.retain)
                self._emit_health_state()
            except Exception as e:
                LOG.warning("Failed to update windows_desktop health: %s", e)
            return

        if topic == TOPIC_PHYSICAL_INPUT:
            try:
                event_data = json.loads(payload)
                self._emit("physical_input", event_data)
            except Exception as e:
                LOG.warning("Failed parsing physical_input payload: %s", e)
            return

        if topic in {TOPIC_SYSTEM_ACK, TOPIC_DESKTOP_ACK, TOPIC_GENERAL_ACK}:
            try:
                ack_data = json.loads(payload)
                self._handle_ack(ack_data)
                self._emit("ack", ack_data)
            except Exception as e:
                LOG.warning("Failed handling ACK on %s: %s", topic, e)
            return

        if topic in {TOPIC_TELEMETRY, TOPIC_TELEMETRY_LEGACY, TOPIC_SYSTEM_TELEMETRY}:
            try:
                telemetry_data = json.loads(payload)
                # Older agents only sent ``timestamp``. Accept both fields so
                # valid telemetry is not downgraded to ``unknown`` while
                # Windows agents are being rolled out.
                ts = telemetry_data.get("ts", telemetry_data.get("timestamp"))
                boot_id = telemetry_data.get("boot_id")
                self.health.update("telemetry", "fresh", ts=ts, boot_id=boot_id, is_retained=message.retain)
                self._emit_health_state()
                self._emit("telemetry", telemetry_data)
            except Exception as e:
                LOG.warning("Failed parsing telemetry on %s: %s", topic, e)
            return

    def _handle_ack(self, ack_data):
        cmd_id = ack_data.get("id")
        if not cmd_id:
            return
        result = ack_data.get("result")
        with self.pending_lock:
            if cmd_id in self.pending_commands:
                if result == "progress":
                    entry = self.pending_commands[cmd_id]
                    t_val = entry.get("timeout")
                    timeout_sec = int(t_val) if t_val is not None else 30
                    entry["expires"] = int(time.time()) + timeout_sec
                elif result == "duplicate_ignored":
                    LOG.debug("Duplicate delivery ACK for cmd %s; keeping pending command entry", cmd_id)
                else:
                    del self.pending_commands[cmd_id]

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
                        expired.append((cmd_id, data))
                        del self.pending_commands[cmd_id]
            
            for cmd_id, data in expired:
                LOG.warning("Command %s timed out", cmd_id)
                self._emit("command_timeout", {"id": cmd_id, "action": data.get("action")})

    def _emit_health_state(self):
        self._emit("health_update", {
            "esp_status": self.health.get_status("esp"),
            "system_status": self.health.get_status("windows_system"),
            "system_session": self.health.get_status("windows_session"),
            "desktop_status": self.health.get_status("windows_desktop"),
            "telemetry": self.health.get_status("telemetry"),
            "mqtt_broker": self.health.get_status("mqtt_broker"),
        })

    def _emit(self, event_name, data):
        if not self.on_event_callback:
            return
        q = getattr(self, "_event_queue", None)
        if q is not None:
            try:
                q.put_nowait((event_name, data))
            except queue.Full:
                LOG.warning("Event queue full, dropping event: %s", event_name)
        else:
            try:
                self.on_event_callback(event_name, data)
            except Exception:
                LOG.exception("Error in event callback for %s", event_name)

    def _dispatch_loop(self):
        while not self._stop_event.is_set() or not self._event_queue.empty():
            try:
                try:
                    event_name, data = self._event_queue.get(timeout=0.2)
                except queue.Empty:
                    continue
                try:
                    if self.on_event_callback:
                        self.on_event_callback(event_name, data)
                except Exception:
                    LOG.exception("Error in event callback for %s", event_name)
                finally:
                    self._event_queue.task_done()
            except Exception:
                LOG.exception("Unhandled error in mqtt dispatch loop")

    def publish(self, topic, payload, qos=1):
        if not self.mqtt_online:
            LOG.warning("Cannot publish to %s: MQTT offline", topic)
            return False
        try:
            msg_info = self.client.publish(topic, payload, qos=qos)
            return msg_info.rc == mqtt.MQTT_ERR_SUCCESS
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
        payload_data = {
            "id": action_id,
            "action": action.lower(),
            "expires": expires,
            "args": args or {},
        }
        
        with self.pending_lock:
            self.pending_commands[action_id] = {"action": action, "expires": expires, "timeout": timeout_sec, "target": "system"}
            
        success = self.publish(TOPIC_SYSTEM_COMMAND, json.dumps(payload_data))
        if not success:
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
        payload_data = {
            "id": action_id,
            "action": action.lower(),
            "expires": expires,
            "args": args or {},
        }
        
        with self.pending_lock:
            self.pending_commands[action_id] = {"action": action, "expires": expires, "timeout": timeout_sec, "target": "desktop"}
            
        success = self.publish(TOPIC_DESKTOP_COMMAND, json.dumps(payload_data))
        if not success:
            with self.pending_lock:
                self.pending_commands.pop(action_id, None)
            return None
            
        return action_id
 
    def send_media_command(self, action: str, **kwargs):
        payload = json.dumps({"action": action, **kwargs}, ensure_ascii=False)
        return self.publish(TOPIC_MEDIA_COMMAND, payload, qos=1)

    def query_activity(self, qtype: str, val: str):
        payload = json.dumps({"type": qtype, "val": val}, ensure_ascii=False)
        return self.publish(TOPIC_ACTIVITY_QUERY, payload, qos=1)
