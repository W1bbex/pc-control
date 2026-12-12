#!/usr/bin/env python3
"""Desktop agent for Windows PC Control.

Thin modular coordinator delegating to desktop mixins and services.
"""

import concurrent.futures
import ctypes
import json
import logging
import logging.handlers
import math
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
from core.agent_common import (
    build_paho_mqtt_client,
    ensure_mqtt_thread,
)
from core.antigravity_switcher import AntigravityAccountManager
from core.app_emoji_manager import IGNORED_PROCESSES, AppEmojiManager
from core.atomic_files import write_json_atomic
from core.command_auth import validate_hmac_configuration, verify_command_signature
from core.mqtt_fallback import MqttClientWithIpFallback, patch_paho_sockpair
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
    TOPIC_ACTIVITY_RESPONSE,
    TOPIC_COMMAND,
    TOPIC_MEDIA_COMMAND,
    TOPIC_MEDIA_STATUS,
    TOPIC_SCREENSHOT,
    TOPIC_STATUS,
    ensure_env_loaded,
)
from desktop.launcher import LauncherMixin
from desktop.os_events import (
    capture_desktop_screenshot,
    get_window_title,
    is_telegram_control_chat,
    resolve_hwnd_app_info,
    start_shutdown_watcher,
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
    raw = json.loads(path.read_text(encoding="utf-8"))
    config = raw if isinstance(raw, dict) else {}
    mqtt_host = os.getenv("MQTT_HOST")
    if mqtt_host:
        _ensure_dict_section(config, "mqtt")["host"] = mqtt_host
    mqtt_port_env = os.getenv("MQTT_PORT")
    if mqtt_port_env is not None and mqtt_port_env.strip():
        raw_port = mqtt_port_env.strip()
        parsed_port: object = int(raw_port) if (raw_port.isascii() and raw_port.isdigit() and 1 <= int(raw_port) <= 65535) else raw_port
        _ensure_dict_section(config, "mqtt")["port"] = parsed_port
    mqtt_fallback_ip = os.getenv("MQTT_FALLBACK_IP")
    if mqtt_fallback_ip:
        _ensure_dict_section(config, "mqtt")["fallback_ip"] = mqtt_fallback_ip
    mqtt_username = os.getenv("MQTT_USERNAME")
    if mqtt_username:
        _ensure_dict_section(config, "mqtt")["username"] = mqtt_username
    mqtt_password = os.getenv("MQTT_PASSWORD")
    if mqtt_password:
        _ensure_dict_section(config, "mqtt")["password"] = mqtt_password
    windows_password = os.getenv("WINDOWS_PASSWORD")
    if windows_password:
        _ensure_dict_section(config, "unlock")["password"] = windows_password
    return config


def configure_logging():
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("pc-control-agent")
    logger.setLevel(logging.INFO)

    formatter = logging.Formatter(
        "%(asctime)s %(levelname)s %(threadName)s %(message)s"
    )

    file_handler = logging.handlers.RotatingFileHandler(
        LOG_DIR / "agent.log",
        maxBytes=2_000_000,
        backupCount=3,
        encoding="utf-8",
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

    mutex = kernel32.CreateMutexW(
        None,
        True,
        "Local\\W1bbexPCControlAgent",
    )
    if ctypes.get_last_error() == 183:
        if mutex:
            try:
                kernel32.CloseHandle(mutex)
            except Exception:
                pass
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
        telegram_token = os.getenv("TELEGRAM_BOT_TOKEN") or tg_conf.get("token") or tg_conf.get("bot_token") or ""
        raw_tg_uid = os.getenv("TELEGRAM_USER_ID") or tg_conf.get("user_id") or 0
        try:
            telegram_user_id = int(raw_tg_uid) if raw_tg_uid else 0
        except (TypeError, ValueError):
            LOG.error("Invalid TELEGRAM_USER_ID / telegram.user_id")
            sys.exit(1)
        return telegram_token, telegram_user_id

    def _init_runtime_state(self):
        self.stop_event = threading.Event()
        self.boot_id = AGENT_BOOT_ID
        self.fast_watcher_thread = None
        self.command_queue = queue.Queue(maxsize=100)
        self.state_lock = threading.Lock()
        self._incy_lock = threading.RLock()
        self._net_state_lock = threading.Lock()
        self.mqtt_online = False
        self.last_status_publish = 0
        self.last_telemetry = {}
        self.processed_ids = []
        self.previous_net = psutil.net_io_counters()
        self.previous_net_time = time.time()
        self.workspace_cancellations = {}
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
        self.emoji_manager = AppEmojiManager(
            token=telegram_token,
            user_id=telegram_user_id,
        )
        activity_config = self.config.get("activity_logging", {})
        self.activity_tracker = None
        if activity_config.get("enabled", True):
            self.activity_tracker = ActivityTracker(
                activity_config,
                LOG_DIR,
                self.stop_event,
                on_foreground_change=self._on_foreground_change,
            )
        self.stealth_mgr = StealthManager(self.config)
        self.antigravity_manager = AntigravityAccountManager()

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
                token=telegram_token,
                user_id=telegram_user_id,
                on_status_change=self.publish_media_status,
            )
        except ValueError as error:
            LOG.error("Invalid media configuration: %s", error)
            sys.exit(1)

        self.setup_mqtt_client()

    def __init__(self):
        self.config = load_agent_config(CONFIG_PATH)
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
            self,
            setup_fn=self.setup_mqtt_client,
            connect_fn=self.connect_with_retry,
            label="Desktop",
            log=LOG,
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
        except json.JSONDecodeError:
            LOG.exception("Corrupt state.json; keeping existing processed_ids")
            self.processed_ids = getattr(self, "processed_ids", [])
        except OSError:
            LOG.exception("Could not read state.json; keeping existing processed_ids")
            self.processed_ids = getattr(self, "processed_ids", [])

    def save_state(self):
        try:
            write_json_atomic(STATE_PATH, {"processed_ids": self.processed_ids[-50:]})
        except Exception:
            LOG.exception("Could not save state")
            raise

    def remember_command(self, command_id):
        with self.state_lock:
            if command_id in self.processed_ids:
                return False
            previous_ids = self.processed_ids
            self.processed_ids = [*previous_ids, command_id]
            self.processed_ids = self.processed_ids[-50:]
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
        client.subscribe([
            (TOPIC_COMMAND, 1),
            (TOPIC_MEDIA_COMMAND, 1),
            (TOPIC_ACTIVITY_QUERY, 1),
        ])
        self.publish_status(force=True)
        LOG.info("MQTT connected and subscribed to command, media, and activity topics")

    def on_disconnect(
        self,
        client,
        userdata,
        disconnect_flags,
        reason_code,
        properties,
    ):
        self.mqtt_online = False
        LOG.warning("MQTT disconnected: %s", reason_code)

    def _get_aux_executor(self):
        executor = getattr(self, "_aux_executor", None)
        if executor is None:
            executor = concurrent.futures.ThreadPoolExecutor(
                max_workers=4,
                thread_name_prefix="desktop-aux",
            )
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
            def _run_media_cmd():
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
                    expires = cmd.get("expires")
                    if expires is not None:
                        try:
                            expires_ts = float(expires)
                        except (TypeError, ValueError):
                            LOG.warning("Ignoring media command %s with invalid expires=%r", action, expires)
                            return
                        if not math.isfinite(expires_ts) or time.time() > expires_ts:
                            LOG.info("Ignoring expired media command %s (%s)", action, command_id)
                            return
                    if command_id and not self.remember_command(command_id):
                        LOG.info("Ignoring duplicate media command %s (%s)", action, command_id)
                        return
                    kwargs = {k: v for k, v in cmd.items() if k not in {"action", "id", "expires", "sig"}}
                    LOG.info("Received media command: %s (args: %s)", action, kwargs)
                    self.media_manager.execute_command(action, **kwargs)
                except Exception:
                    LOG.exception("Failed executing media command")

            self._get_aux_executor().submit(_run_media_cmd)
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
            self.mqtt.publish(
                TOPIC_ACK,
                json.dumps(payload, ensure_ascii=False),
                qos=1,
                retain=False,
            )
        except Exception as err:
            LOG.warning("Failed publishing ACK for %s: %s", command_id, err)

    def _handle_activity_query(self, payload_str: str):
        req: dict = {}
        try:
            parsed = json.loads(payload_str)
            if not isinstance(parsed, dict):
                raise ValueError(f"Expected JSON object for activity query, got {type(parsed).__name__}")
            req = parsed
            sig_ok, sig_reason = verify_command_signature(parsed, topic=TOPIC_ACTIVITY_QUERY)
            if not sig_ok:
                LOG.warning("Rejecting activity query %r: HMAC verification failed (%s)", parsed.get("id"), sig_reason)
                err_payload = json.dumps({"req": req, "result": [], "error": sig_reason}, ensure_ascii=False)
                self.mqtt.publish(TOPIC_ACTIVITY_RESPONSE, payload=err_payload, qos=1)
                return
            qtype = req.get("type", "summary")
            qval = req.get("val", "")
            day_start_ts = req.get("day_start_ts")
            day_end_ts = req.get("day_end_ts")
            from core.activity_db import (
                get_activity_db,
                merge_live_session_into_summary,
                merge_live_session_into_timeline,
            )

            db = get_activity_db()
            live_session = self.snapshot_active_session() if hasattr(self, "snapshot_active_session") else None
            res: Any
            if qtype == "summary":
                bounds = db._resolve_day_bounds(
                    qval,
                    day_start_ts=day_start_ts,
                    day_end_ts=day_end_ts,
                )
                if bounds is None:
                    res = []
                else:
                    b_start, b_end = bounds
                    res = db.get_day_summary(qval, day_start_ts=b_start, day_end_ts=b_end)
                    res = merge_live_session_into_summary(res, live_session, b_start, b_end)
            elif qtype == "timeline":
                bounds = db._resolve_day_bounds(
                    qval,
                    day_start_ts=day_start_ts,
                    day_end_ts=day_end_ts,
                )
                if bounds is None:
                    res = []
                else:
                    b_start, b_end = bounds
                    res = db.get_day_timeline(qval, day_start_ts=b_start, day_end_ts=b_end)
                    res = merge_live_session_into_timeline(res, live_session, b_start, b_end)
            elif qtype == "at":
                target_ts = float(qval)
                res = db.get_activity_at(target_ts)
                if res is None and isinstance(live_session, dict):
                    if float(live_session["started_at"]) <= target_ts <= float(live_session["ended_at"]):
                        res = {
                            **live_session,
                            "duration_sec": round(float(live_session["ended_at"]) - float(live_session["started_at"]), 2),
                            "active": True,
                        }
            else:
                res = []
            resp_payload = json.dumps({"req": req, "result": res}, ensure_ascii=False)
            self.mqtt.publish(TOPIC_ACTIVITY_RESPONSE, payload=resp_payload, qos=1)
        except Exception as e:
            LOG.exception("Failed handling activity query")
            try:
                err_payload = json.dumps({"req": req, "result": [], "error": str(e)}, ensure_ascii=False)
                self.mqtt.publish(TOPIC_ACTIVITY_RESPONSE, payload=err_payload, qos=1)
            except Exception:
                pass

    def _prune_activity_db_if_due(self, *, force: bool = False) -> int:
        now = time.time()
        last_prune = getattr(self, "_last_activity_prune_at", 0.0)
        if not force and (now - last_prune) < 86400.0:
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
        self.mqtt.publish(
            TOPIC_STATUS,
            json.dumps(payload, ensure_ascii=False),
            qos=1,
            retain=True,
        )

    def make_screenshot(self, command_id):
        payload, meta = capture_desktop_screenshot(command_id)
        info = self.mqtt.publish(
            TOPIC_SCREENSHOT,
            payload=payload,
            qos=0,
            retain=False,
        )
        if info.rc != mqtt.MQTT_ERR_SUCCESS:
            raise RuntimeError("MQTT rejected screenshot")
        return meta

    def _fast_foreground_watcher_loop(self):
        last_hwnd = None
        last_exe_key = None
        last_title = None

        while not self.stop_event.is_set():
            try:
                hwnd = self.get_foreground_window_safe()

                if hwnd != last_hwnd:
                    last_hwnd = hwnd
                    if not hwnd:
                        last_exe_key = None
                        last_title = None
                        self._close_active_session()
                        with self.state_lock:
                            self.in_pc_control_chat = False
                        self.stop_event.wait(0.5)
                        continue

                    exe_path, exe_name, title = resolve_hwnd_app_info(hwnd)

                    if exe_name:
                        exe_key = exe_name.lower()
                        in_chat = is_telegram_control_chat(exe_key, title)

                        if exe_key != last_exe_key:
                            last_exe_key = exe_key
                            last_title = title
                            with self.state_lock:
                                self.in_pc_control_chat = in_chat
                            self._handle_active_app_change(exe_path, exe_name, title)
                        elif title != last_title:
                            last_title = title
                            with self.state_lock:
                                self.current_session_title = title
                                self.in_pc_control_chat = in_chat
                                target_app = self.current_session_app or exe_name
                            if exe_key not in IGNORED_PROCESSES:
                                from core.app_emoji_manager import read_cached_emoji_id
                                emoji_id = read_cached_emoji_id(self.emoji_manager, exe_key)
                                self.publish_active_app_update(target_app, emoji_id, title)
                    else:
                        last_exe_key = None
                        last_title = None
                        self._close_active_session()
                        with self.state_lock:
                            self.in_pc_control_chat = False
                else:
                    title = get_window_title(hwnd)
                    if title != last_title:
                        last_title = title
                        in_chat = is_telegram_control_chat(last_exe_key, title)
                        with self.state_lock:
                            if last_exe_key is not None:
                                self.current_session_title = title
                            self.in_pc_control_chat = in_chat
                            target_app = self.current_session_app or last_exe_key
                        if getattr(self, "mqtt_online", False) and last_exe_key and last_exe_key not in IGNORED_PROCESSES:
                            try:
                                from core.app_emoji_manager import read_cached_emoji_id
                                emoji_id = read_cached_emoji_id(self.emoji_manager, last_exe_key)
                                self.publish_active_app_update(target_app, emoji_id, title)
                            except Exception:
                                pass
            except Exception as e:
                LOG.warning("Error in foreground watcher loop: %s", e)

            self.stop_event.wait(0.5)

    def connect_with_retry(self, max_attempts=None, timeout_per_attempt=20):
        retry_delay = 1
        attempts = 0
        connect_timeout = max(1.0, min(float(timeout_per_attempt), 5.0))
        keepalive_s = max(20, int(timeout_per_attempt))
        mqtt_cfg = self.config.get("mqtt", {})
        host = mqtt_cfg.get("host")
        port = int(mqtt_cfg.get("port", 8883))
        if not host:
            LOG.error("Missing mqtt.host in connect_with_retry")
            return False

        while not self.stop_event.is_set():
            attempts += 1
            try:
                if hasattr(self.mqtt, "_connect_timeout"):
                    self.mqtt._connect_timeout = connect_timeout
                self.mqtt.connect(
                    host,
                    port,
                    keepalive=keepalive_s,
                )
                return True
            except Exception:
                LOG.warning("Desktop MQTT connection attempt %d failed", attempts)
                if max_attempts and attempts >= max_attempts:
                    return False
                self.stop_event.wait(retry_delay)
                retry_delay = min(5, retry_delay * 2)
        return False

    def _start_shutdown_watcher(self):
        def _on_shutdown():
            self._shutdown_detected = True
            try:
                now_ts = int(time.time())
                self.mqtt.publish(
                    "pc/main/command",
                    f"LED_OFF|agent-shutdown-{now_ts}|{now_ts+30}",
                    qos=1,
                )
                status_payload = {
                    "state": "offline",
                    "event": "graceful_shutdown",
                    "reason": "windows_shutdown",
                    "agent": "desktop",
                    "ts": time.time(),
                    "boot_id": AGENT_BOOT_ID,
                }
                pub_info = self.mqtt.publish(
                    TOPIC_STATUS,
                    json.dumps(status_payload, ensure_ascii=False),
                    qos=1,
                    retain=True,
                )
                try:
                    pub_info.wait_for_publish(timeout=1.5)
                except Exception:
                    pass
                time.sleep(0.3)
            except Exception:
                pass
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
                target=self._fast_foreground_watcher_loop,
                name="fast-foreground-watcher",
                daemon=True,
            )
            self.fast_watcher_thread.start()

        self._start_shutdown_watcher()
        psutil.cpu_percent(interval=None)

    def _stop_pre_connect_services(self):
        self.sensor_helper.stop()
        self.media_manager.stop()
        self._shutdown_action_executor()
        self._shutdown_aux_executor()
        if self.activity_tracker:
            self.activity_tracker.stop()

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
        with self.state_lock:
            app_name = self.current_session_app
            start_time = self.current_session_start
            win_title = self.current_session_title
            exe_p = self.current_session_exe
            emoji_id = self.current_session_emoji_id
            self.current_session_app = None
            self.current_session_start = None
            self.current_session_title = ""
            self.current_session_exe = None
            self.current_session_emoji_id = None

        if app_name and start_time:
            try:
                from core.activity_db import get_activity_db

                get_activity_db().record_session(
                    app_name=app_name,
                    window_title=win_title,
                    exe_path=exe_p,
                    started_at=start_time,
                    ended_at=time.time(),
                    emoji_id=emoji_id,
                )
            except Exception:
                pass

    def _publish_exit_notifications(self):
        try:
            now_ts = int(time.time())
            self.mqtt.publish(
                "pc/main/command",
                f"LED_OFF|agent-exit-{now_ts}|{now_ts+30}",
                qos=1,
            )
        except Exception:
            pass

        try:
            status_payload = {
                "state": "offline",
                "agent": "desktop",
                "ts": time.time(),
                "boot_id": AGENT_BOOT_ID,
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
            except Exception:
                pass
            time.sleep(0.2)
        except Exception:
            pass

    def _stop_background_services(self):
        self.media_manager.stop()
        try:
            self.mqtt.loop_stop()
        except Exception:
            pass
        try:
            self.mqtt.disconnect()
        except Exception:
            pass
        self.sensor_helper.stop()
        if self.activity_tracker:
            self.activity_tracker.stop()
        fast_watcher = getattr(self, "fast_watcher_thread", None)
        if fast_watcher is not None and hasattr(fast_watcher, "is_alive") and fast_watcher.is_alive():
            try:
                fast_watcher.join(timeout=1.0)
            except Exception:
                pass
        self._shutdown_action_executor()
        self._shutdown_aux_executor(wait=True)
        try:
            from core.activity_db import close_activity_db

            close_activity_db()
        except Exception:
            pass

    def run(self):
        self._start_background_services()

        if not self.connect_with_retry():
            self._stop_pre_connect_services()
            return
        self.mqtt.loop_start()

        interval = max(5, int(self.config.get("telemetry_interval_seconds", 10)))
        next_telemetry = 0

        try:
            while not self.stop_event.is_set():
                try:
                    next_telemetry = self._run_main_loop_iteration(interval, next_telemetry)
                except Exception:
                    LOG.exception("Desktop agent loop iteration failed")
                    self.stop_event.wait(2)
        finally:
            self.stop_event.set()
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
        except Exception:
            pass


if __name__ == "__main__":
    main()
