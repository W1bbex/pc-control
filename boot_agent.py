#!/usr/bin/env python3

from __future__ import annotations

import concurrent.futures
import json
import queue
import signal
import socket
import sys
import threading
import time
from typing import Any

import paho.mqtt.client as mqtt
import psutil

from core.agent_common import (
    build_paho_mqtt_client,
    ensure_mqtt_thread,
    forget_command_id,
    get_bounded_pending_semaphore,
    parse_and_validate_command,
    submit_command_with_deadline,
)
from core.command_auth import validate_hmac_configuration
from core.mqtt_fallback import MqttClientWithIpFallback, patch_paho_sockpair
from core.runtime_config import load_json_config_file
from system.action_dispatcher import ActionDispatcher
from system.bootstrap import (
    apply_env_overrides,
    handle_shutdown_window_message,
    start_shutdown_watcher,
    validate_mqtt_config,
)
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
    _action_executor: concurrent.futures.ThreadPoolExecutor | None

    def _apply_env_overrides(self) -> None:
        apply_env_overrides(self.config)

    def _validate_mqtt_config(self) -> None:
        validate_mqtt_config(self.config, LOG)

    def __init__(self) -> None:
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
        self._apply_env_overrides()
        self._validate_mqtt_config()

        self.stop_event = threading.Event()
        self.command_queue: queue.Queue[Any] = queue.Queue(maxsize=100)
        self.mqtt_online = False
        self.state_lock = threading.Lock()
        self.unlock_lock = threading.Lock()
        self.processed_ids: list[str] = []
        self.last_session: tuple[Any, ...] | None = None
        self.last_status_publish = 0.0
        self.previous_net = psutil.net_io_counters()
        self.previous_net_time = time.time()
        self._last_reconnect_attempt = 0.0
        self._shutdown_detected = False
        self.boot_id = AGENT_BOOT_ID
        self.load_state()
        self.action_dispatcher = self._build_action_dispatcher()
        self.setup_mqtt_client()

    def _build_action_dispatcher(self) -> ActionDispatcher:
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

    def execute_action(self, command_id: str, action: str, args: dict[str, Any]) -> None:
        self.action_dispatcher.execute_action(command_id, action, args)

    def setup_mqtt_client(self) -> None:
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

    def ensure_mqtt_connection(self) -> None:
        ensure_mqtt_thread(
            self,
            setup_fn=self.setup_mqtt_client,
            connect_fn=self.connect_with_retry,
            label="System",
            log=LOG,
        )

    def load_state(self) -> None:
        try:
            self.processed_ids = load_command_history(STATE_PATH)
        except (OSError, ValueError):
            LOG.exception("Could not load system-agent state")
            raise

    def save_state(self) -> None:
        try:
            save_command_history(STATE_PATH, self.processed_ids)
        except OSError:
            LOG.exception("Could not save system-agent state")
            raise

    def remember_command(self, command_id: str) -> bool:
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

    def _get_status_lock(self) -> threading.RLock:
        lock: threading.RLock | None = getattr(self, "_status_lock", None)
        if lock is None:
            lock = threading.RLock()
            self._status_lock = lock
        return lock

    def status_payload(self, allow_boot_subprocess: bool = True) -> dict[str, Any]:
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

    def _turn_off_led_esp(self) -> None:
        try:
            now = int(time.time())
            self.mqtt.publish("pc/main/command", f"LED_OFF|sys-led-off-{now}|{now+30}", qos=1)
        except Exception as exc:
            LOG.debug("Failed to publish LED_OFF during shutdown: %s", exc)

    def publish_status(self, force: bool = False, allow_boot_subprocess: bool = True) -> None:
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

    def on_connect(self, client: Any, userdata: Any, flags: Any, reason_code: Any, properties: Any) -> None:
        if reason_code.is_failure:
            LOG.error("MQTT rejected connection: %s", reason_code)
            return
        self.mqtt_online = True
        client.subscribe(TOPIC_COMMAND, qos=1)
        self.publish_status(force=True, allow_boot_subprocess=False)
        LOG.info("System MQTT connected")

    def on_disconnect(self, client: Any, userdata: Any, disconnect_flags: Any, reason_code: Any, properties: Any) -> None:
        self.mqtt_online = False
        LOG.warning("System MQTT disconnected: %s", reason_code)

    def on_message(self, client: Any, userdata: Any, message: Any) -> None:
        try:
            command = json.loads(message.payload.decode("utf-8"))
        except Exception:
            LOG.warning("Invalid system command payload")
            return
        try:
            self.command_queue.put_nowait(command)
        except queue.Full:
            LOG.warning("System command queue full; dropping command %s", command.get("id") if isinstance(command, dict) else None)

    def acknowledge(self, command_id: str, result: str, data: Any = None) -> None:
        payload: dict[str, Any] = {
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

    def _get_action_executor(self) -> concurrent.futures.ThreadPoolExecutor:
        executor: concurrent.futures.ThreadPoolExecutor | None = getattr(self, "_action_executor", None)
        if executor is None:
            executor = concurrent.futures.ThreadPoolExecutor(
                max_workers=6,
                thread_name_prefix="system-action",
            )
            self._action_executor = executor
        return executor

    def _shutdown_action_executor(self) -> None:
        executor: Any = getattr(self, "_action_executor", None)
        self._action_pending_sem: Any = None
        if executor is not None:
            self._action_executor = None
            executor.shutdown(wait=False, cancel_futures=True)

    def process_command(self, command: Any) -> None:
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
        parsed_any: Any = parsed
        command_id, action, args, expires = parsed_any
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
            on_busy=lambda cid: forget_command_id(self, cid, log=LOG),
            log=LOG,
            label=f"system action={action}",
        )

    def connect_with_retry(self, max_attempts: int | None = None, timeout_per_attempt: float = 20) -> bool:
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

    def _handle_shutdown_window_message(self, hwnd: Any, msg: int, wparam: Any, lparam: Any, default_handler: Any = None) -> Any:
        return handle_shutdown_window_message(
            self, hwnd, msg, wparam, lparam,
            topic_status=TOPIC_STATUS, agent_boot_id=AGENT_BOOT_ID, log=LOG,
            default_handler=default_handler,
        )

    def _start_shutdown_watcher(self) -> None:
        start_shutdown_watcher(self._handle_shutdown_window_message, LOG)

    def _publish_offline_on_stop(self) -> None:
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
                TOPIC_STATUS, json.dumps(status_payload, ensure_ascii=False), qos=1, retain=True,
            )
            try:
                pub_info.wait_for_publish(timeout=1.5)
            except Exception as exc:
                LOG.debug("Final status wait_for_publish failed: %s", exc)
            time.sleep(0.2)
        except Exception as exc:
            LOG.debug("Failed to publish offline status on stop: %s", exc)
        for method in ("loop_stop", "disconnect"):
            try:
                getattr(self.mqtt, method)()
            except Exception as exc:
                LOG.debug("MQTT %s failed on stop: %s", method, exc)

    def _run_loop_step(self, interval: int, next_telemetry: float, next_session_check: float) -> tuple[float, float]:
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
                self.mqtt.publish(TOPIC_TELEMETRY, json.dumps(telemetry, ensure_ascii=False), qos=0, retain=False)
            except Exception:
                LOG.exception("System telemetry collection failed")
            next_telemetry = now + interval
        return next_telemetry, next_session_check

    def run(self) -> None:
        self._ensure_hosts_mapping()
        self._start_shutdown_watcher()
        psutil.cpu_percent(interval=None)
        if not self.connect_with_retry():
            return
        self.mqtt.loop_start()
        interval = max(5, int(self.config.get("telemetry_interval_seconds", 15)))
        next_telemetry = 0.0
        next_session_check = 0.0
        try:
            while not self.stop_event.is_set():
                try:
                    next_telemetry, next_session_check = self._run_loop_step(interval, next_telemetry, next_session_check)
                except Exception:
                    LOG.exception("System agent loop iteration failed")
                    self.stop_event.wait(2)
        finally:
            self._shutdown_action_executor()
            self._turn_off_led_esp()
            self._publish_offline_on_stop()


def main() -> None:
    ensure_env_loaded()
    mutex = acquire_single_instance()
    agent = SystemAgent()

    def stop_agent(signum: int, frame: Any) -> None:
        agent.stop_event.set()

    signal.signal(signal.SIGINT, stop_agent)
    signal.signal(signal.SIGTERM, stop_agent)
    try:
        agent.run()
    finally:
        release_single_instance(mutex)


if __name__ == "__main__":
    main()
