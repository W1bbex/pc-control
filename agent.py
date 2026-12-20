#!/usr/bin/env python3
"""Desktop agent for Windows PC Control.

Thin modular coordinator delegating to desktop mixins and services.
"""

from __future__ import annotations

import concurrent.futures
import ctypes
import json
import logging
import logging.handlers
import os
import queue
import signal
import socket
import sys
import threading
import time
from ctypes import wintypes
from pathlib import Path
from typing import Any

import paho.mqtt.client as mqtt
import psutil

from core.activity_logger import ActivityTracker
from core.agent_common import build_paho_mqtt_client, ensure_mqtt_thread
from core.antigravity import AntigravityService
from core.app_emoji_manager import AppEmojiManager
from core.atomic_files import write_json_atomic
from core.command_auth import validate_hmac_configuration
from core.mqtt_fallback import MqttClientWithIpFallback, patch_paho_sockpair
from core.runtime_config import get_env, load_json_config_file
from core.stealth_guard import StealthManager
from desktop.action_dispatcher import ActionDispatcherMixin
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


def _ensure_dict_section(cfg: dict, key: str) -> dict:
    section = cfg.get(key)
    if not isinstance(section, dict):
        section = {}
        cfg[key] = section
    return section


def load_agent_config(path: Path = CONFIG_PATH) -> dict:
    ensure_env_loaded()
    if not path.exists():
        return {}
    config = load_json_config_file(path)

    for env_key, section, cfg_key in (
        ("MQTT_HOST", "mqtt", "host"),
        ("MQTT_FALLBACK_IP", "mqtt", "fallback_ip"),
        ("MQTT_USERNAME", "mqtt", "username"),
        ("MQTT_PASSWORD", "mqtt", "password"),
        ("WINDOWS_PASSWORD", "unlock", "password"),
    ):
        val = get_env(env_key)
        if val:
            _ensure_dict_section(config, section)[cfg_key] = val

    mqtt_port_env = get_env("MQTT_PORT")
    if mqtt_port_env is not None and mqtt_port_env.strip():
        raw_port = mqtt_port_env.strip()
        parsed_port: object = (
            int(raw_port)
            if (raw_port.isascii() and raw_port.isdigit() and 1 <= int(raw_port) <= 65535)
            else raw_port
        )
        _ensure_dict_section(config, "mqtt")["port"] = parsed_port
    return config


def configure_logging():
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("pc-control-agent")
    logger.setLevel(logging.INFO)
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(threadName)s %(message)s")

    file_handler = logging.handlers.RotatingFileHandler(
        LOG_DIR / "agent.log", maxBytes=10 * 1024 * 1024, backupCount=5, encoding="utf-8",
    )
    file_handler.setFormatter(formatter)

    root = logging.getLogger()
    root.setLevel(logging.INFO)
    if not any(isinstance(h, logging.handlers.RotatingFileHandler) for h in root.handlers):
        root.addHandler(file_handler)

    logger.propagate = False
    if not any(isinstance(h, logging.handlers.RotatingFileHandler) for h in logger.handlers):
        logger.addHandler(file_handler)

    if sys.stdout and getattr(sys.stdout, "isatty", lambda: False)():
        stream_handler = logging.StreamHandler()
        stream_handler.setFormatter(formatter)
        if not any(isinstance(h, logging.StreamHandler) for h in logger.handlers):
            logger.addHandler(stream_handler)

    return logger


LOG = configure_logging()
patch_paho_sockpair(LOG)


def acquire_single_instance():
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.ReleaseMutex.restype = wintypes.BOOL
    kernel32.ReleaseMutex.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

    mutex = kernel32.CreateMutexW(None, True, "Local\\W1bbexPCControlAgent")
    if ctypes.get_last_error() == 183:
        if mutex:
            try:
                kernel32.CloseHandle(mutex)
            except OSError as exc:
                LOG.debug("Closing duplicate mutex handle failed: %s", exc)
        raise SystemExit("PC Control Agent is already running")
    return mutex


class PCControlAgent(
    TelemetryMixin,
    VpnManagerMixin,
    StealthMixin,
    LauncherMixin,
    ActionDispatcherMixin,
):
    """Main Windows desktop agent coordinator."""

    def _validate_runtime_config(self):
        try:
            validate_hmac_configuration()
        except RuntimeError as err:
            LOG.error("%s", err)
            sys.exit(1)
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
            LOG.error("Invalid 'mqtt.port' configuration: %r", mqtt_cfg.get("port") if isinstance(mqtt_cfg, dict) else None)
            sys.exit(1)

        tg_conf = self.config.get("telegram", {})
        telegram_token = get_env("TELEGRAM_BOT_TOKEN") or tg_conf.get("token") or tg_conf.get("bot_token") or ""
        raw_tg_uid = get_env("TELEGRAM_USER_ID") or tg_conf.get("user_id") or 0
        try:
            telegram_user_id = int(raw_tg_uid) if raw_tg_uid else 0
        except (TypeError, ValueError):
            LOG.error("Invalid TELEGRAM_USER_ID / telegram.user_id")
            sys.exit(1)
        return telegram_token, telegram_user_id

    def _init_runtime_state(self) -> None:
        self.stop_event = threading.Event()
        self.boot_id = AGENT_BOOT_ID
        self.fast_watcher_thread = None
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

    def _init_subsystems(self, telegram_token, telegram_user_id):
        self.emoji_manager = AppEmojiManager(token=telegram_token, user_id=telegram_user_id)
        activity_config = self.config.get("activity_logging", {})
        self.activity_tracker = None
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

    def __init__(self):
        try:
            self.config = load_agent_config(CONFIG_PATH)
        except ValueError as err:
            LOG.error("%s", err)
            sys.exit(1)
        telegram_token, telegram_user_id = self._validate_runtime_config()
        self._init_runtime_state()
        self._init_subsystems(telegram_token, telegram_user_id)

    def setup_mqtt_client(self):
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

    def ensure_mqtt_connection(self):
        ensure_mqtt_thread(
            self, setup_fn=self.setup_mqtt_client, connect_fn=self.connect_with_retry, label="Desktop", log=LOG,
        )

    def publish_media_status(self, state):
        if not getattr(self, "mqtt_online", False):
            return
        try:
            payload = json.dumps(state, ensure_ascii=False)
            self.mqtt.publish(TOPIC_MEDIA_STATUS, payload=payload, qos=1, retain=True)
            LOG.info("Published media status: %s (playing=%s)", state.get("title"), state.get("is_playing"))
        except Exception:
            LOG.exception("Failed to publish media status")

    def load_state(self):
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

    def save_state(self):
        try:
            write_json_atomic(STATE_PATH, {"processed_ids": self.processed_ids[-50:]})
        except Exception:
            LOG.exception("Could not save state")
            raise

    def is_command_processed(self, command_id):
        ids = getattr(self, "processed_ids", None)
        if not isinstance(ids, list):
            return False
        lock = getattr(self, "state_lock", None)
        if lock is not None:
            with lock:
                return command_id in self.processed_ids
        return command_id in ids

    def remember_command(self, command_id):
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

    def on_connect(self, client, userdata, flags, reason_code, properties):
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

    def on_disconnect(self, client, userdata, disconnect_flags, reason_code, properties):
        self.mqtt_online = False
        LOG.warning("MQTT disconnected: %s", reason_code)

    def _get_aux_executor(self):
        executor = getattr(self, "_aux_executor", None)
        if executor is None:
            executor = concurrent.futures.ThreadPoolExecutor(max_workers=4, thread_name_prefix="desktop-aux")
            self._aux_executor = executor
        return executor

    def _shutdown_aux_executor(self, wait: bool = False):
        executor = getattr(self, "_aux_executor", None)
        if executor is not None:
            self._aux_executor = None
            executor.shutdown(wait=wait, cancel_futures=not wait)

    def on_message(self, client, userdata, message):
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
            self.mqtt.publish(TOPIC_ACK, json.dumps(payload, ensure_ascii=False), qos=1, retain=False)
        except Exception as err:
            LOG.warning("Failed publishing ACK for %s: %s", command_id, err)

    def _handle_activity_query(self, payload_str: str):
        handle_activity_query(self, payload_str)

    def _prune_activity_db_if_due(self, *, force: bool = False) -> int:
        now = time.time()
        if not force and (now - getattr(self, "_last_activity_prune_at", 0.0)) < 86400.0:
            return 0
        activity_cfg = self.config.get("activity_logging", {}) if isinstance(getattr(self, "config", None), dict) else {}
        if not isinstance(activity_cfg, dict):
            activity_cfg = {}
        raw_days = activity_cfg.get("retention_days", 30)
        retention_days = 30 if raw_days is None else raw_days
        if isinstance(retention_days, bool):
            return 0
        try:
            days = int(retention_days)
        except (TypeError, ValueError):
            return 0
        self._last_activity_prune_at = now
        if days <= 0:
            return 0
        try:
            from core.activity_db import get_activity_db

            deleted = get_activity_db().prune_old_sessions(days, now=now)
            if deleted > 0:
                LOG.info("Pruned %d expired activity sessions older than %d days", deleted, days)
            return deleted
        except Exception:
            LOG.exception("Failed pruning expired activity sessions")
            return 0

    def _on_foreground_change(self, exe_path, proc_name, title):
        """Route ActivityTracker transitions unless fast_watcher_thread is active."""
        if not getattr(self, "fast_watcher_thread", None) or not self.fast_watcher_thread.is_alive():
            self._handle_active_app_change(exe_path, proc_name, title)

    def publish_status(self, force=False):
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

    def make_screenshot(self, command_id):
        payload, meta = capture_desktop_screenshot(command_id)
        info = self.mqtt.publish(TOPIC_SCREENSHOT, payload=payload, qos=0, retain=False)
        if info.rc != mqtt.MQTT_ERR_SUCCESS:
            raise RuntimeError("MQTT rejected screenshot")
        return meta

    def _fast_foreground_watcher_loop(self):
        run_fast_foreground_watcher(self)

    def connect_with_retry(self, max_attempts=None, timeout_per_attempt=20):
        return connect_mqtt_with_retry(self, max_attempts=max_attempts, timeout_per_attempt=timeout_per_attempt)

    def _start_shutdown_watcher(self):
        def _on_shutdown(is_logoff: bool = False):
            self._shutdown_detected = not is_logoff
            publish_agent_shutdown_notice(
                self, cmd_id_prefix="agent-shutdown", wait_sleep_sec=0.3, include_graceful=not is_logoff,
            )
            self.stop_event.set()

        start_shutdown_watcher(_on_shutdown)

    def _start_background_services(self):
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

    def _stop_pre_connect_services(self):
        self._stop_background_services()

    def _run_main_loop_iteration(self, interval, next_telemetry):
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

    def _flush_active_activity_session(self):
        flush_active_activity_session(self)

    def _publish_exit_notifications(self):
        publish_agent_shutdown_notice(
            self,
            cmd_id_prefix="agent-exit",
            wait_sleep_sec=0.2,
            include_graceful=bool(getattr(self, "_shutdown_detected", False)),
        )

    def _stop_background_services(self):
        self.media_manager.stop()
        for label, fn in (("mqtt loop_stop", self.mqtt.loop_stop), ("mqtt disconnect", self.mqtt.disconnect)):
            try:
                fn()
            except Exception as exc:
                LOG.debug("%s error on shutdown: %s", label, exc)
        if hasattr(self, "antigravity_service"):
            self.antigravity_service.stop()
        self.sensor_helper.stop()
        if self.activity_tracker:
            self.activity_tracker.stop()
        fast_watcher = getattr(self, "fast_watcher_thread", None)
        if fast_watcher is not None and hasattr(fast_watcher, "is_alive") and fast_watcher.is_alive():
            try:
                fast_watcher.join(timeout=1.0)
            except Exception as exc:
                LOG.debug("Foreground watcher join failed: %s", exc)
        self._shutdown_action_executor()
        self._shutdown_aux_executor(wait=True)
        try:
            from core.activity_db import close_activity_db

            close_activity_db()
        except Exception as exc:
            LOG.debug("Activity DB close failed: %s", exc)

    def run(self):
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


def main():
    ensure_env_loaded()
    mutex = acquire_single_instance()
    agent = PCControlAgent()

    def stop_agent(signum, frame):
        agent.stop_event.set()

    signal.signal(signal.SIGINT, stop_agent)
    signal.signal(signal.SIGTERM, stop_agent)

    try:
        agent.run()
    finally:
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.ReleaseMutex.restype = wintypes.BOOL
            kernel32.ReleaseMutex.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle.restype = wintypes.BOOL
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.ReleaseMutex(mutex)
            kernel32.CloseHandle(mutex)
        except Exception as exc:
            LOG.debug("Single-instance mutex cleanup skipped: %s", exc)


if __name__ == "__main__":
    main()
