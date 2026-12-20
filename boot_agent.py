#!/usr/bin/env python3

from __future__ import annotations

import concurrent.futures
import json
import os
import queue
import signal
import socket
import sys
import threading
import time

import paho.mqtt.client as mqtt
import psutil

from core.agent_common import (
    build_paho_mqtt_client,
    ensure_mqtt_thread,
    get_bounded_pending_semaphore,
    parse_and_validate_command,
    submit_command_with_deadline,
)
from core.command_auth import validate_hmac_configuration
from core.mqtt_fallback import MqttClientWithIpFallback, patch_paho_sockpair
from core.runtime_config import get_env, load_json_config_file
from system.action_dispatcher import ActionDispatcher
from system.command_history import (
    MAX_COMMAND_ID_LENGTH,
    MAX_PROCESSED_IDS,
    load_command_history,
    save_command_history,
)

# Re-export symbols from system package for backward compatibility
from system.constants import (
    AGENT_BOOT_ID,
    AGENT_VERSION,
    CONFIG_PATH,
    LOG,
    STATE_PATH,
    TOPIC_ACK,
    TOPIC_COMMAND,
    TOPIC_STATUS,
    TOPIC_TELEMETRY,
    ensure_env_loaded,
)
from system.hardware_monitor import HardwareMonitorMixin
from system.process_manager import ProcessManagerMixin
from system.session_manager import (
    WTSINFOEX_LEVEL1_W as WTSINFOEX_LEVEL1_W,
)
from system.session_manager import (
    WTSINFOEXW as WTSINFOEXW,
)
from system.session_manager import (
    acquire_single_instance,
    active_console_session,
    get_boot_info,
    release_single_instance,
)
from system.session_manager import (
    find_active_interactive_session_id as find_active_interactive_session_id,
)

patch_paho_sockpair(LOG)


class SystemAgent(HardwareMonitorMixin, ProcessManagerMixin):
    def __init__(self):
        ensure_env_loaded()
        try:
            validate_hmac_configuration()
        except RuntimeError as err:
            LOG.error("%s", err)
            sys.exit(1)
        if not CONFIG_PATH.exists():
            LOG.error("Required configuration file not found: %s", CONFIG_PATH)
            sys.exit(1)
        try:
            self.config = load_json_config_file(CONFIG_PATH)
        except ValueError as err:
            LOG.error("%s", err)
            sys.exit(1)

        def _ensure_section(key: str) -> dict:
            sec = self.config.get(key)
            if not isinstance(sec, dict):
                sec = {}
                self.config[key] = sec
            return sec

        mqtt_host = get_env("MQTT_HOST")
        if mqtt_host:
            _ensure_section("mqtt")["host"] = mqtt_host
        mqtt_port_env = get_env("MQTT_PORT")
        if mqtt_port_env is not None and mqtt_port_env.strip():
            raw_port = mqtt_port_env.strip()
            parsed_port = int(raw_port) if (raw_port.isascii() and raw_port.isdigit() and 1 <= int(raw_port) <= 65535) else raw_port
            _ensure_section("mqtt")["port"] = parsed_port
        mqtt_fallback_ip = get_env("MQTT_FALLBACK_IP")
        if mqtt_fallback_ip:
            _ensure_section("mqtt")["fallback_ip"] = mqtt_fallback_ip
        mqtt_user = get_env("MQTT_USERNAME")
        if mqtt_user:
            _ensure_section("mqtt")["username"] = mqtt_user
        mqtt_pw = get_env("MQTT_PASSWORD")
        if mqtt_pw:
            _ensure_section("mqtt")["password"] = mqtt_pw
        win_pw = get_env("WINDOWS_PASSWORD")
        if win_pw:
            _ensure_section("unlock")["password"] = win_pw

        mqtt_cfg = self.config.get("mqtt")
        if not isinstance(mqtt_cfg, dict) or not str(mqtt_cfg.get("host") or "").strip():
            LOG.error("Missing required 'mqtt.host' configuration")
            sys.exit(1)
        try:
            mqtt_port = int(mqtt_cfg.get("port", 8883))
            if not (1 <= mqtt_port <= 65535):
                raise ValueError("port out of range")
            mqtt_cfg["port"] = mqtt_port
        except (TypeError, ValueError):
            LOG.error("Invalid 'mqtt.port' configuration: %r", mqtt_cfg.get("port"))
            sys.exit(1)

        self.stop_event = threading.Event()
        self.command_queue = queue.Queue(maxsize=100)
        self.mqtt_online = False
        self.state_lock = threading.Lock()
        self.unlock_lock = threading.Lock()
        self.processed_ids = []
        self.last_session = None
        self.last_status_publish = 0
        self.previous_net = psutil.net_io_counters()
        self.previous_net_time = time.time()
        self._last_reconnect_attempt = 0.0
        self._shutdown_detected = False
        self.boot_id = AGENT_BOOT_ID
        self.load_state()
        self.action_dispatcher = self._build_action_dispatcher()
        self.setup_mqtt_client()

    def _build_action_dispatcher(self):
        return ActionDispatcher(
            self.config, self.unlock_lock,
            acknowledge=self.acknowledge,
            collect_telemetry=self.collect_telemetry,
            publish_status=self.publish_status,
            top_processes=self.top_processes,
            turn_off_led=self._turn_off_led_esp,
            kill_process=self.kill_process,
            kill_process_by_pid=self.kill_process_by_pid,
            restart_service=self.restart_service,
            restart_desktop_agent=self.restart_desktop_agent,
        )

    def execute_action(self, command_id, action, args):
        self.action_dispatcher.execute_action(command_id, action, args)

    def setup_mqtt_client(self):
        mqtt_cfg = self.config.get("mqtt", {})
        self.mqtt = build_paho_mqtt_client(
            mqtt_cfg,
            client_id=f"windows-system-{socket.gethostname().lower()}",
            will_topic=TOPIC_STATUS,
            will_payload='{"state":"offline"}',
            on_connect=self.on_connect,
            on_disconnect=self.on_disconnect,
            on_message=self.on_message,
            default_client_cls=mqtt.Client,
            fallback_client_cls=MqttClientWithIpFallback,
            old_client=getattr(self, "mqtt", None),
        )

    def ensure_mqtt_connection(self):
        ensure_mqtt_thread(
            self,
            setup_fn=self.setup_mqtt_client,
            connect_fn=self.connect_with_retry,
            label="System",
            log=LOG,
        )

    def load_state(self):
        try:
            self.processed_ids = load_command_history(STATE_PATH)
        except (OSError, ValueError):
            LOG.exception("Could not load system-agent state")
            raise

    def save_state(self):
        try:
            save_command_history(STATE_PATH, self.processed_ids)
        except OSError:
            LOG.exception("Could not save system-agent state")
            raise

    def remember_command(self, command_id):
        with self.state_lock:
            if command_id in self.processed_ids:
                return False
            previous_ids = self.processed_ids
            self.processed_ids = [*previous_ids, command_id]
            self.processed_ids = self.processed_ids[-MAX_PROCESSED_IDS:]
            try:
                self.save_state()
            except OSError:
                self.processed_ids = previous_ids
                raise
            return True

    def _get_status_lock(self):
        lock = getattr(self, "_status_lock", None)
        if lock is None:
            lock = threading.RLock()
            self._status_lock = lock
        return lock

    def status_payload(self, allow_boot_subprocess=True):
        session = active_console_session()
        boot_info = get_boot_info(allow_subprocess=allow_boot_subprocess)
        return {
            "state": "online",
            "session": session["session"],
            "session_id": session["session_id"],
            "user_logged_in": session["user_logged_in"],
            "session_source": session.get("source"),
            "boot_type": boot_info.get("boot_type"),
            "boot_label": boot_info.get("boot_label"),
            "fast_startup_enabled": boot_info.get("fast_startup_enabled"),
            "host": socket.gethostname(),
            "timestamp": int(time.time()),
            "ts": time.time(),
            "boot_id": AGENT_BOOT_ID,
            "version": AGENT_VERSION,
        }

    def _turn_off_led_esp(self):
        try:
            now = int(time.time())
            self.mqtt.publish("pc/main/command", f"LED_OFF|sys-led-off-{now}|{now+30}", qos=1)
        except Exception as exc:
            LOG.debug("Failed to publish LED_OFF during shutdown: %s", exc)

    def publish_status(self, force=False, allow_boot_subprocess=True):
        if not self.mqtt_online:
            return
        try:
            status = self.status_payload(allow_boot_subprocess=allow_boot_subprocess)
            session_key = (
                status["session"],
                status["session_id"],
                status["user_logged_in"],
            )
            with self._get_status_lock():
                now = time.time()
                should_publish = (
                    force
                    or session_key != self.last_session
                    or now - self.last_status_publish >= 5
                )
                if should_publish:
                    self.last_session = session_key
                    self.last_status_publish = now
                    self.mqtt.publish(
                        TOPIC_STATUS,
                        json.dumps(status, ensure_ascii=False),
                        qos=1,
                        retain=True,
                    )
        except Exception:
            LOG.exception("System status publication failed")

    def on_connect(self, client, userdata, flags, reason_code, properties):
        if reason_code.is_failure:
            LOG.error("MQTT rejected connection: %s", reason_code)
            return
        self.mqtt_online = True
        client.subscribe(TOPIC_COMMAND, qos=1)
        self.publish_status(force=True, allow_boot_subprocess=False)
        LOG.info("System MQTT connected")

    def on_disconnect(
        self,
        client,
        userdata,
        disconnect_flags,
        reason_code,
        properties,
    ):
        self.mqtt_online = False
        LOG.warning("System MQTT disconnected: %s", reason_code)

    def on_message(self, client, userdata, message):
        try:
            command = json.loads(message.payload.decode("utf-8"))
        except Exception:
            LOG.warning("Invalid system command payload")
            return
        try:
            self.command_queue.put_nowait(command)
        except queue.Full:
            LOG.warning("System command queue full; dropping command %s", command.get("id") if isinstance(command, dict) else None)

    def acknowledge(self, command_id, result, data=None):
        payload = {
            "id": command_id,
            "result": result,
            "host": socket.gethostname(),
            "timestamp": int(time.time()),
        }
        if data is not None:
            payload["data"] = data
        try:
            self.mqtt.publish(
                TOPIC_ACK,
                json.dumps(payload, ensure_ascii=False),
                qos=1,
                retain=False,
            )
        except Exception as e:
            LOG.warning("Failed to publish ACK for %s: %s", command_id, e)

    def _get_action_executor(self):
        executor = getattr(self, "_action_executor", None)
        if executor is None:
            executor = concurrent.futures.ThreadPoolExecutor(
                max_workers=6,
                thread_name_prefix="system-action",
            )
            self._action_executor = executor
        return executor

    def _shutdown_action_executor(self):
        executor = getattr(self, "_action_executor", None)
        self._action_pending_sem = None
        if executor is not None:
            self._action_executor = None
            executor.shutdown(wait=False, cancel_futures=True)

    def process_command(self, command):
        parsed = parse_and_validate_command(
            command,
            topic=TOPIC_COMMAND,
            acknowledge=self.acknowledge,
            remember_command=lambda cid: self.remember_command(cid),
            max_id_len=MAX_COMMAND_ID_LENGTH,
            log=LOG,
            label="system command",
            return_expires=True,
        )
        if parsed is None:
            return
        command_id, action, args, expires = parsed
        LOG.info("Executing system action=%s id=%s", action, command_id)
        pending_sem = get_bounded_pending_semaphore(self, 32)
        submit_command_with_deadline(
            self._get_action_executor(),
            self.execute_action,
            command_id,
            action,
            args,
            expires,
            acknowledge=self.acknowledge,
            pending_sem=pending_sem,
            log=LOG,
            label=f"system action={action}",
        )

    def connect_with_retry(self, max_attempts=None, timeout_per_attempt=20):
        retry_delay = 1
        attempts = 0
        connect_timeout = max(1.0, min(float(timeout_per_attempt), 5.0))
        keepalive_s = max(20, int(timeout_per_attempt))
        while not self.stop_event.is_set():
            attempts += 1
            try:
                if hasattr(self.mqtt, "_connect_timeout"):
                    self.mqtt._connect_timeout = connect_timeout
                self.mqtt.connect(
                    self.config["mqtt"]["host"],
                    int(self.config["mqtt"]["port"]),
                    keepalive=keepalive_s,
                )
                return True
            except Exception:
                LOG.warning("System MQTT connection attempt %d failed", attempts)
                if max_attempts and attempts >= max_attempts:
                    return False
                self.stop_event.wait(retry_delay)
                retry_delay = min(5, retry_delay * 2)
        return False

    def _handle_shutdown_window_message(self, hwnd, msg, wparam, lparam, default_handler=None):
        import win32con

        if msg == win32con.WM_QUERYENDSESSION:
            LOG.info("Windows queried session end (WM_QUERYENDSESSION, lparam=0x%x). Acknowledging readiness.", lparam)
            return 1

        if msg == win32con.WM_ENDSESSION:
            if not wparam:
                LOG.info("Windows shutdown cancelled (WM_ENDSESSION with wparam=0, lparam=0x%x)", lparam)
                return 0
            if int(lparam) & 0x80000000:
                LOG.info("Ignoring user session logoff in SystemAgent (WM_ENDSESSION lparam=0x%x)", lparam)
                return 0
            LOG.info("Windows shutdown confirmed in SystemAgent via WM_ENDSESSION (wparam=%s, lparam=0x%x)", wparam, lparam)
            self._shutdown_detected = True
            self._turn_off_led_esp()
            try:
                status_payload = {
                    "state": "offline",
                    "event": "graceful_shutdown",
                    "reason": "windows_shutdown",
                    "agent": "system",
                    "session": "unknown",
                    "ts": time.time(),
                    "boot_id": getattr(self, "boot_id", AGENT_BOOT_ID),
                }
                pub_info = self.mqtt.publish(
                    TOPIC_STATUS,
                    json.dumps(status_payload, ensure_ascii=False),
                    qos=1,
                    retain=True,
                )
                try:
                    pub_info.wait_for_publish(timeout=1.5)
                except Exception as exc:
                    LOG.debug("Shutdown status wait_for_publish failed: %s", exc)
                time.sleep(0.3)
            except Exception as exc:
                LOG.debug("Failed to publish windows_shutdown status: %s", exc)
            self.stop_event.set()
            return 0
        if default_handler is not None:
            return default_handler(hwnd, msg, wparam, lparam)
        return 0

    def _start_shutdown_watcher(self):
        def _watcher():
            try:
                import win32gui

                def wndproc(hwnd, msg, wparam, lparam):
                    return self._handle_shutdown_window_message(
                        hwnd, msg, wparam, lparam, default_handler=win32gui.DefWindowProc
                    )

                wc = win32gui.WNDCLASS()
                wc.lpfnWndProc = wndproc
                wc.lpszClassName = f"PCControlSystemShutdownWatcher_{os.getpid()}"
                hinst = wc.hInstance = win32gui.GetModuleHandle(None)
                class_atom = win32gui.RegisterClass(wc)
                hwnd = win32gui.CreateWindow(
                    class_atom, "PCControlSystemShutdownWatcher", 0, 0, 0, 0, 0, 0, 0, hinst, None
                )
                LOG.info("System shutdown watcher window initialized (hwnd=%s)", hwnd)
                win32gui.PumpMessages()
            except Exception:
                LOG.exception("System shutdown watcher window failed to initialize")

        threading.Thread(target=_watcher, name="system-shutdown-watcher", daemon=True).start()

    def run(self):
        self._ensure_hosts_mapping()
        self._start_shutdown_watcher()
        psutil.cpu_percent(interval=None)
        if not self.connect_with_retry():
            return
        self.mqtt.loop_start()
        interval = max(
            5,
            int(self.config.get("telemetry_interval_seconds", 15)),
        )
        next_telemetry = 0
        next_session_check = 0

        try:
            while not self.stop_event.is_set():
                try:
                    self.ensure_mqtt_connection()

                    try:
                        command = self.command_queue.get(timeout=0.2)
                        self.process_command(command)
                    except queue.Empty:
                        pass

                    now = time.time()
                    if self.mqtt_online and now >= next_session_check:
                        try:
                            self.publish_status()
                        except Exception:
                            LOG.exception("System status publication failed")
                        next_session_check = now + 2
                    if self.mqtt_online and now >= next_telemetry:
                        try:
                            telemetry = self.collect_telemetry()
                            self.mqtt.publish(
                                TOPIC_TELEMETRY,
                                json.dumps(telemetry, ensure_ascii=False),
                                qos=0,
                                retain=False,
                            )
                        except Exception:
                            LOG.exception("System telemetry collection failed")
                        next_telemetry = now + interval
                except Exception:
                    LOG.exception("System agent loop iteration failed")
                    self.stop_event.wait(2)
        finally:
            self._shutdown_action_executor()
            self._turn_off_led_esp()
            try:
                status_payload = {
                    "state": "offline",
                    "agent": "system",
                    "session": "unknown",
                    "ts": time.time(),
                    "boot_id": getattr(self, "boot_id", AGENT_BOOT_ID),
                }
                if getattr(self, "_shutdown_detected", False):
                    status_payload["event"] = "graceful_shutdown"
                    status_payload["reason"] = "windows_shutdown"

                pub_info = self.mqtt.publish(
                    TOPIC_STATUS,
                    json.dumps(status_payload, ensure_ascii=False),
                    qos=1,
                    retain=True,
                )
                try:
                    pub_info.wait_for_publish(timeout=1.5)
                except Exception as exc:
                    LOG.debug("Final status wait_for_publish failed: %s", exc)
                time.sleep(0.2)
            except Exception as exc:
                LOG.debug("Failed to publish offline status on stop: %s", exc)
            try:
                self.mqtt.loop_stop()
            except Exception as exc:
                LOG.debug("MQTT loop_stop failed on stop: %s", exc)
            try:
                self.mqtt.disconnect()
            except Exception as exc:
                LOG.debug("MQTT disconnect failed on stop: %s", exc)


def main():
    ensure_env_loaded()
    mutex = acquire_single_instance()
    agent = SystemAgent()

    def stop_agent(signum, frame):
        agent.stop_event.set()

    signal.signal(signal.SIGINT, stop_agent)
    signal.signal(signal.SIGTERM, stop_agent)
    try:
        agent.run()
    finally:
        release_single_instance(mutex)


if __name__ == "__main__":
    main()
