#!/usr/bin/env python3
"""Desktop agent for Windows PC Control.

Thin modular coordinator delegating to desktop mixins and services.
"""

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
from typing import Any

import paho.mqtt.client as mqtt
import psutil

from core.activity_logger import ActivityTracker
from core.agent_common import build_paho_mqtt_client, ensure_mqtt_thread
from core.antigravity import AntigravityService
from core.app_emoji_manager import AppEmojiManager
from core.atomic_files import write_json_atomic
from core.mqtt_fallback import MqttClientWithIpFallback, patch_paho_sockpair
from core.stealth_guard import StealthManager
from desktop.action_dispatcher import ActionDispatcherMixin
from desktop.agent_bootstrap import (
    acquire_single_instance as _acquire_single_instance,
)
from desktop.agent_bootstrap import (
    configure_logging,
    load_agent_config,
    prune_activity_db_if_due,
    release_single_instance,
    stop_background_services,
    validate_runtime_config,
)
from desktop.constants import (
    AGENT_BOOT_ID,
    AGENT_VERSION,
    BASE_DIR,
    CONFIG_PATH,
    LOG_DIR,
    STATE_PATH,
    TOPIC_ACK,
    TOPIC_ACTIVITY_QUERY,
    TOPIC_COMMAND,
    TOPIC_MEDIA_COMMAND,
    TOPIC_MEDIA_STATUS,
    TOPIC_SCREENSHOT,
    TOPIC_STATUS,
    ensure_env_loaded,
)
from desktop.foreground_watcher import (
    flush_active_activity_session,
    run_fast_foreground_watcher,
)
from desktop.launcher import LauncherMixin
from desktop.mqtt_runtime import (
    connect_mqtt_with_retry,
    handle_activity_query,
    handle_media_command_payload,
    publish_agent_shutdown_notice,
)
from desktop.os_events import (
    capture_desktop_screenshot,
    start_shutdown_watcher,
)
from desktop.os_events import (
    get_window_title as get_window_title,
)
from desktop.os_events import (
    is_telegram_control_chat as is_telegram_control_chat,
)
from desktop.os_events import (
    resolve_hwnd_app_info as resolve_hwnd_app_info,
)
from desktop.sensors import SensorHelper
from desktop.stealth import StealthMixin
from desktop.telemetry import TelemetryMixin
from desktop.vpn_manager import VpnManagerMixin

LOG = configure_logging()
patch_paho_sockpair(LOG)


def acquire_single_instance() -> Any:
    return _acquire_single_instance(LOG)


class PCControlAgent(
    TelemetryMixin,
    VpnManagerMixin,
    StealthMixin,
    LauncherMixin,
    ActionDispatcherMixin,
):
    """Main Windows desktop agent coordinator."""

    _aux_executor: concurrent.futures.ThreadPoolExecutor | None

    def _validate_runtime_config(self) -> tuple[str, int]:
        return validate_runtime_config(self.config, LOG)

    def _init_runtime_state(self) -> None:
        self.stop_event = threading.Event()
        self.boot_id = AGENT_BOOT_ID
        self.fast_watcher_thread: threading.Thread | None = None
        self.command_queue: queue.Queue[Any] = queue.Queue(maxsize=100)
        self.state_lock = threading.Lock()
        self._incy_lock = threading.RLock()
        self._net_state_lock = threading.Lock()
        self.mqtt_online = False
        self.last_status_publish = 0.0
        self.last_telemetry: dict[str, Any] = {}
        self.processed_ids: list[str] = []
        self.previous_net = psutil.net_io_counters()
        self.previous_net_time = time.time()
        self.workspace_cancellations: dict[str, Any] = {}
        self.workspace_lock = threading.Lock()
        self._prev_mute_state = None
        self._stealth_offline_since = None
        self._stealth_is_active = False
        self._shutdown_detected = False
        self._last_reconnect_attempt = 0.0
        self.current_session_app = None
        self.current_session_title = None
        self.current_session_exe = None
        self.current_session_start = None
        self.current_session_emoji_id = None
        self.in_pc_control_chat = False
        self._last_activity_prune_at = 0.0

    def _init_subsystems(self, telegram_token: str, telegram_user_id: int) -> None:
        self.emoji_manager = AppEmojiManager(token=telegram_token, user_id=telegram_user_id)
        activity_config = self.config.get("activity_logging", {})
        self.activity_tracker: ActivityTracker | None = None
        if activity_config.get("enabled", True):
            self.activity_tracker = ActivityTracker(
                activity_config, LOG_DIR, self.stop_event, on_foreground_change=self._on_foreground_change,
            )
        self.stealth_mgr = StealthManager(self.config)
        self.antigravity_service = AntigravityService()
        self.antigravity_manager = self.antigravity_service

        self.load_state()

        helper_candidates = [
            BASE_DIR / "hardware" / "sensors" / "SensorHelper.exe",
            BASE_DIR / "hardware" / "SensorHelper.exe",
        ]
        helper_path = next((p for p in helper_candidates if p.exists()), helper_candidates[0])
        self.sensor_helper = SensorHelper(helper_path)

        from core.media_manager import MediaManager

        try:
            self.media_manager = MediaManager(
                token=telegram_token, user_id=telegram_user_id, on_status_change=self.publish_media_status,
            )
        except ValueError as error:
            LOG.error("Invalid media configuration: %s", error)
            sys.exit(1)

        self.setup_mqtt_client()

    def __init__(self) -> None:
        try:
            self.config = load_agent_config(CONFIG_PATH)
        except ValueError as err:
            LOG.error("%s", err)
            sys.exit(1)
        telegram_token, telegram_user_id = self._validate_runtime_config()
        self._init_runtime_state()
        self._init_subsystems(telegram_token, telegram_user_id)

    def setup_mqtt_client(self) -> None:
        mqtt_cfg = self.config.get("mqtt", {})
        self.mqtt = build_paho_mqtt_client(
            mqtt_cfg,
            client_id=f"windows-agent-{socket.gethostname().lower()}",
            will_topic=TOPIC_STATUS,
            will_payload=json.dumps({"state": "offline", "agent": "desktop"}),
            on_connect=self.on_connect,
            on_disconnect=self.on_disconnect,
            on_message=self.on_message,
            default_client_cls=mqtt.Client,
            fallback_client_cls=MqttClientWithIpFallback,
            old_client=getattr(self, "mqtt", None),
        )

    def ensure_mqtt_connection(self) -> None:
        ensure_mqtt_thread(
            self, setup_fn=self.setup_mqtt_client, connect_fn=self.connect_with_retry, label="Desktop", log=LOG,
        )

    def publish_media_status(self, state: dict[str, Any]) -> None:
        if not getattr(self, "mqtt_online", False):
            return
        try:
            payload = json.dumps(state, ensure_ascii=False)
            self.mqtt.publish(TOPIC_MEDIA_STATUS, payload=payload, qos=1, retain=True)
            LOG.info("Published media status: %s (playing=%s)", state.get("title"), state.get("is_playing"))
        except Exception:
            LOG.exception("Failed to publish media status")

    def load_state(self) -> None:
        try:
            data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("processed_ids"), list):
                self.processed_ids = list(data["processed_ids"])[-50:]
            else:
                self.processed_ids = getattr(self, "processed_ids", [])
        except FileNotFoundError:
            self.processed_ids = []
        except (json.JSONDecodeError, OSError):
            LOG.exception("Could not read state.json; keeping existing processed_ids")
            self.processed_ids = getattr(self, "processed_ids", [])

    def save_state(self) -> None:
        try:
            write_json_atomic(STATE_PATH, {"processed_ids": self.processed_ids[-50:]})
        except Exception:
            LOG.exception("Could not save state")
            raise

    def is_command_processed(self, command_id: str) -> bool:
        ids = getattr(self, "processed_ids", None)
        if not isinstance(ids, list):
            return False
        lock = getattr(self, "state_lock", None)
        if lock is not None:
            with lock:
                return command_id in self.processed_ids
        return command_id in ids

    def remember_command(self, command_id: str) -> bool:
        with self.state_lock:
            if command_id in self.processed_ids:
                return False
            previous_ids = self.processed_ids
            self.processed_ids = [*previous_ids, command_id][-50:]
            try:
                self.save_state()
            except OSError:
                self.processed_ids = previous_ids
                raise
            return True

    def on_connect(self, client: Any, userdata: Any, flags: Any, reason_code: Any, properties: Any) -> None:
        if reason_code.is_failure:
            LOG.error("MQTT rejected connection: %s", reason_code)
            return

        self.mqtt_online = True
        client.subscribe([(TOPIC_COMMAND, 1), (TOPIC_MEDIA_COMMAND, 1), (TOPIC_ACTIVITY_QUERY, 1)])
        self.publish_status(force=True)
        mm = getattr(self, "media_manager", None)
        if mm is not None:
            if hasattr(mm, "publish_cached_state"):
                mm.publish_cached_state()
            if hasattr(mm, "trigger_poll"):
                mm.trigger_poll()
        LOG.info("MQTT connected and subscribed to command, media, and activity topics")

    def on_disconnect(self, client: Any, userdata: Any, disconnect_flags: Any, reason_code: Any, properties: Any) -> None:
        self.mqtt_online = False
        LOG.warning("MQTT disconnected: %s", reason_code)

    def _get_aux_executor(self) -> concurrent.futures.ThreadPoolExecutor:
        executor: concurrent.futures.ThreadPoolExecutor | None = getattr(self, "_aux_executor", None)
        if executor is None:
            executor = concurrent.futures.ThreadPoolExecutor(max_workers=4, thread_name_prefix="desktop-aux")
            self._aux_executor = executor
        return executor

    def _shutdown_aux_executor(self, wait: bool = False) -> None:
        executor: Any = getattr(self, "_aux_executor", None)
        if executor is not None:
            self._aux_executor = None
            executor.shutdown(wait=wait, cancel_futures=not wait)

    def on_message(self, client: Any, userdata: Any, message: Any) -> None:
        topic = message.topic
        payload_str = message.payload.decode("utf-8", errors="replace")

        if topic == TOPIC_MEDIA_COMMAND:
            self._get_aux_executor().submit(handle_media_command_payload, self, payload_str)
            return

        if topic == TOPIC_ACTIVITY_QUERY:
            self._get_aux_executor().submit(self._handle_activity_query, payload_str)
            return

        try:
            command = json.loads(payload_str)
        except Exception:
            LOG.warning("Invalid command payload")
            return

        try:
            self.command_queue.put_nowait(command)
        except queue.Full:
            LOG.warning("Desktop command queue full; dropping command %s", command.get("id") if isinstance(command, dict) else None)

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
            self.mqtt.publish(TOPIC_ACK, json.dumps(payload, ensure_ascii=False), qos=1, retain=False)
        except Exception as err:
            LOG.warning("Failed publishing ACK for %s: %s", command_id, err)

    def _handle_activity_query(self, payload_str: str) -> None:
        handle_activity_query(self, payload_str)

    def _prune_activity_db_if_due(self, *, force: bool = False) -> int:
        return prune_activity_db_if_due(self, LOG, force=force)

    def _on_foreground_change(self, exe_path: str | None, proc_name: str, title: str | None) -> None:
        """Route ActivityTracker transitions unless fast_watcher_thread is active."""
        thread = getattr(self, "fast_watcher_thread", None)
        if thread is None or not thread.is_alive():
            self._handle_active_app_change(exe_path, proc_name, title)

    def publish_status(self, force: bool = False) -> None:
        if not getattr(self, "mqtt_online", False):
            return
        lock = getattr(self, "state_lock", None)
        if lock is None:
            lock = threading.Lock()
            self.state_lock = lock
        with lock:
            now = time.time()
            if not force and now - getattr(self, "last_status_publish", 0) < 5:
                return
            self.last_status_publish = now
        payload = {
            "state": "online",
            "host": socket.gethostname(),
            "timestamp": int(now),
            "ts": now,
            "boot_id": AGENT_BOOT_ID,
            "version": AGENT_VERSION,
            "agent": "desktop",
            "pid": os.getpid(),
            "capabilities": ["apps", "screenshot", "desktop"],
        }
        self.mqtt.publish(TOPIC_STATUS, json.dumps(payload, ensure_ascii=False), qos=1, retain=True)

    def make_screenshot(self, command_id: str) -> dict[str, Any]:
        payload, meta = capture_desktop_screenshot(command_id)
        info = self.mqtt.publish(TOPIC_SCREENSHOT, payload=payload, qos=0, retain=False)
        if info.rc != mqtt.MQTT_ERR_SUCCESS:
            raise RuntimeError("MQTT rejected screenshot")
        return meta

    def _fast_foreground_watcher_loop(self) -> None:
        run_fast_foreground_watcher(self)

    def connect_with_retry(self, max_attempts: int | None = None, timeout_per_attempt: float = 20) -> bool:
        return connect_mqtt_with_retry(self, max_attempts=max_attempts, timeout_per_attempt=timeout_per_attempt)

    def _start_shutdown_watcher(self) -> None:
        def _on_shutdown(is_logoff: bool = False) -> None:
            self._shutdown_detected = not is_logoff
            publish_agent_shutdown_notice(
                self, cmd_id_prefix="agent-shutdown", wait_sleep_sec=0.3, include_graceful=not is_logoff,
            )
            self.stop_event.set()

        start_shutdown_watcher(_on_shutdown)

    def _start_background_services(self) -> None:
        self.sensor_helper.start()
        self.media_manager.start()
        self._prune_activity_db_if_due(force=True)
        if self.activity_tracker:
            self.activity_tracker.start()

        if hasattr(self, "emoji_manager"):
            self.fast_watcher_thread = threading.Thread(
                target=self._fast_foreground_watcher_loop, name="fast-foreground-watcher", daemon=True,
            )
            self.fast_watcher_thread.start()

        if hasattr(self, "antigravity_service"):
            self.antigravity_service.start()

        self._start_shutdown_watcher()
        psutil.cpu_percent(interval=None)

    def _stop_pre_connect_services(self) -> None:
        self._stop_background_services()

    def _run_main_loop_iteration(self, interval: int, next_telemetry: float) -> float:
        self.ensure_mqtt_connection()
        self.check_stealth_offline_watchdog()
        self.check_stealth_process_exit()

        try:
            command = self.command_queue.get(timeout=0.5)
            self.process_command(command)
        except queue.Empty:
            pass

        with self.state_lock:
            in_pc_control_chat = getattr(self, "in_pc_control_chat", False)
        current_interval = 5 if in_pc_control_chat else interval
        if getattr(self, "mqtt_online", False) and time.time() >= next_telemetry:
            try:
                self.publish_telemetry()
            except Exception:
                LOG.exception("Telemetry collection failed")
            next_telemetry = time.time() + current_interval
        try:
            self.publish_status()
        except Exception:
            LOG.exception("Status publication failed")
        self._prune_activity_db_if_due()
        return next_telemetry

    def _flush_active_activity_session(self) -> None:
        flush_active_activity_session(self)

    def _publish_exit_notifications(self) -> None:
        publish_agent_shutdown_notice(
            self,
            cmd_id_prefix="agent-exit",
            wait_sleep_sec=0.2,
            include_graceful=bool(getattr(self, "_shutdown_detected", False)),
        )

    def _stop_background_services(self) -> None:
        stop_background_services(self, LOG)

    def run(self) -> None:
        connected = False
        try:
            self._start_background_services()

            if not self.connect_with_retry():
                return
            connected = True
            self.mqtt.loop_start()

            interval = max(5, int(self.config.get("telemetry_interval_seconds", 10)))
            next_telemetry = 0.0

            while not self.stop_event.is_set():
                try:
                    next_telemetry = self._run_main_loop_iteration(interval, next_telemetry)
                except Exception:
                    LOG.exception("Desktop agent loop iteration failed")
                    self.stop_event.wait(2)
        finally:
            self.stop_event.set()
            if connected:
                self._flush_active_activity_session()
                self._publish_exit_notifications()
            self._stop_background_services()


def main() -> None:
    ensure_env_loaded()
    mutex = acquire_single_instance()
    agent = PCControlAgent()

    def stop_agent(signum: int, frame: Any) -> None:
        agent.stop_event.set()

    signal.signal(signal.SIGINT, stop_agent)
    signal.signal(signal.SIGTERM, stop_agent)

    try:
        agent.run()
    finally:
        release_single_instance(mutex, LOG)


if __name__ == "__main__":
    main()
