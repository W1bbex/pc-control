#!/usr/bin/env python3
"""
Main Application Controller for PC Control Bot (VDS).
Integrates modular services: UI Templates, Workspace Runner, Player Manager, Console Service,
Power Scheduler, MQTT Dispatcher, and Telegram routers.
"""

import concurrent.futures
import logging
import os
import signal
import sys
import threading
import time
from pathlib import Path
from typing import Any, Optional

import requests

from core.command_auth import validate_hmac_configuration

from .bot_state import (
    init_app_runtime_state,
    load_app_state,
    navigate_card,
    resolve_menu_view,
    sanitize_callback_for_log,
    save_app_state,
)
from .console_service import ConsoleService
from .instance_lock import AlreadyRunningError, ProcessInstanceLock
from .monitoring import MonitoringManager
from .mqtt_dispatcher import MqttDispatcher
from .mqtt_gateway import MqttGateway
from .physical_button import PhysicalButtonManager
from .player_manager import PlayerManager
from .power_flow import PowerFlowManager, PowerFlowStage
from .power_scheduler import PowerScheduler, get_app_state_lock
from .routers import (
    route_antigravity_callback,
    route_console_callback,
    route_message,
    route_monitoring_callback,
    route_physical_callback,
    route_player_callback,
    route_power_callback,
    route_workspace_callback,
)
from .routers.antigravity_router import open_antigravity_menu
from .telegram_delivery import get_delivery, send_message_with_callback
from .telegram_poller import BOT_COMMANDS_SPEC, poll_telegram_updates
from .telegram_ui import TelegramBotApi
from .workspace_runner import WORKSPACE_STEPS as WORKSPACE_STEPS
from .workspace_runner import WorkspaceRunner

LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s %(message)s"
logging.basicConfig(level=logging.INFO, format=LOG_FORMAT)
LOG = logging.getLogger("pc-control-bot")

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
ALLOWED_USER_ID = int(os.environ.get("TELEGRAM_ALLOWED_USER_ID") or 0)
MQTT_USERNAME = os.environ.get("MQTT_USERNAME", "telegram_bot")
MQTT_PASSWORD = os.environ.get("MQTT_PASSWORD", "")
MQTT_HOST = os.environ.get("MQTT_HOST", "127.0.0.1")
MQTT_PORT = int(os.environ.get("MQTT_PORT") or 1883)

STATE_PATH = Path(os.environ.get("STATE_PATH", "/var/lib/pc-control-bot/state.json"))
LOCK_PATH = Path(os.environ.get("BOT_LOCK_PATH", str(STATE_PATH.parent / "bot.lock")))

_sanitize_callback_for_log = sanitize_callback_for_log


def _clear_stale_physical_mode_on_callback(phys: Any, mqtt: Any, data: str) -> None:
    is_record_action = data in {
        "physical_record_begin",
        "physical_back",
        "physical_clear",
        "physical_save",
        "physical_cancel_record",
    } or data.startswith(("physical_add:", "physical_record_save:"))
    is_unlock_record_action = data in {
        "physical_unlock_pattern_begin",
        "unlock_pat_back",
        "unlock_pat_reset",
        "unlock_pat_save",
    } or data.startswith("unlock_pat_add:")

    def _clear_active_phys_mode():
        mode = getattr(phys, "mode", None)
        stop_test = mode == "test" and data != "physical_test"
        cancel_record = mode == "record_password" and not is_record_action
        stop_unlock_record = mode == "record_unlock_pattern" and not is_unlock_record_action
        if stop_test:
            phys.mode = None
            phys.input_message_id = None
            phys.mode_started_at = 0.0
        elif cancel_record:
            phys.mode = None
            phys.active_message_id = None
            phys.mode_started_at = 0.0
            phys.password_draft = []
            phys.last_press_info = None
        elif stop_unlock_record:
            phys.mode = None
            phys.active_message_id = None
            phys.mode_started_at = 0.0
        return stop_test, cancel_record, stop_unlock_record

    phys_lock = getattr(phys, "_lock", None)
    if phys_lock is not None:
        with phys_lock:
            was_test, was_record, was_unlock_record = _clear_active_phys_mode()
    else:
        was_test, was_record, was_unlock_record = _clear_active_phys_mode()

    if not hasattr(mqtt, "publish_esp_action"):
        return
    if was_test:
        mqtt.publish_esp_action("STOP_PHYSICAL_TEST")
    elif was_record:
        mqtt.publish_esp_action("CANCEL_PHYSICAL_RECORDING")
    elif was_unlock_record:
        mqtt.publish_esp_action("STOP_PHYSICAL_UNLOCK_RECORDING")


class PcControlBotApp:
    """Main VDS Telegram bot controller composed of dedicated domain services."""

    state_lock: Any
    offset: int
    running: bool
    chosen_vpn: str
    scheduled_shutdown_ts: Optional[float]
    pending_shutdown_cmd_id: Optional[str]
    pending_shutdown_started_at: Optional[float]
    shutdown_acknowledged: bool
    shutdown_offline_detected_at: Optional[float]
    last_schedule_attempt_at: float
    awaiting_shutdown_time_chat_id: Optional[int]
    shutdown_candidate_ts: Optional[float]
    last_dashboard_auto_refresh: float
    last_esp_status: Optional[str]
    last_auto_led_state: Optional[str]
    user_led_state: str
    user_led_color: str
    user_led_brightness: int
    latest_media_state: dict[str, Any]
    latest_antigravity_data: Optional[dict[str, Any]]
    antigravity_id_hashes: dict[str, str]
    console_active_chat_id: Optional[int]
    console_target: str
    console_shell: str
    current_menu_view: str
    active_main_menu_message_id: Optional[int]
    active_stealth_card: Any
    pending_screenshots: dict[str, Any]
    pending_console_cmds: dict[str, Any]
    pending_telemetry_cmd_ids: dict[str, Any]
    pending_telemetry_views: dict[str, Any]
    pending_antigravity_cmd_ids: dict[str, Any]
    pending_cmd_timestamps: dict[str, float]
    pending_cmd_deadlines: dict[str, float]
    pending_force_off: dict[str, Any]
    pending_card_leases: dict[str, Any]
    card_ownership: Any
    pending_activity_store: Any

    @property
    def allowed_user_id(self):
        val = getattr(self, "_allowed_user_id", None)
        return val if val is not None else ALLOWED_USER_ID

    @allowed_user_id.setter
    def allowed_user_id(self, val):
        self._allowed_user_id = val

    def __init__(self, *, acquire_lock: bool = True):
        if not TELEGRAM_TOKEN or not ALLOWED_USER_ID:
            LOG.error("TELEGRAM_BOT_TOKEN and TELEGRAM_ALLOWED_USER_ID must be set.")
            sys.exit(1)

        try:
            validate_hmac_configuration()
        except RuntimeError as err:
            LOG.error("%s", err)
            sys.exit(1)

        if acquire_lock:
            self._acquire_lock()

        self.ui = TelegramBotApi(TELEGRAM_TOKEN)
        self.polling_session = requests.Session()
        polling_adapter = requests.adapters.HTTPAdapter(pool_connections=10, pool_maxsize=10, max_retries=3)
        self.polling_session.mount("https://", polling_adapter)
        self.polling_session.mount("http://", polling_adapter)

        self._executor = concurrent.futures.ThreadPoolExecutor(max_workers=8, thread_name_prefix="tg-worker")
        self.async_dispatch = True

        self._init_runtime_state()
        self._init_services()

        self.mqtt = MqttGateway(
            username=MQTT_USERNAME,
            password=MQTT_PASSWORD,
            host=MQTT_HOST,
            port=MQTT_PORT,
            on_event_callback=self.mqtt_dispatcher.on_mqtt_event_with_delivery,
        )
        self.power_flow = PowerFlowManager(
            self.ui,
            self.mqtt,
            get_user_led_prefs=lambda: (self.user_led_state, self.user_led_color),
        )
        self.physical_btn = PhysicalButtonManager(self.ui, self.mqtt)
        self.monitoring = MonitoringManager(self.ui, self.mqtt)
        self.premium_checker: Optional[Any] = None
        try:
            from core.premium_checker import PremiumChecker
            self.premium_checker = PremiumChecker(cache_path=STATE_PATH.parent / "premium_cache.json")
        except Exception as exc:
            LOG.debug("PremiumChecker disabled during startup: %s", exc)
            self.premium_checker = None

        self._bind_dependency_callbacks()
        self.load_state()

    @classmethod
    def create_for_tests(
        cls,
        *,
        ui=None,
        mqtt=None,
        power_flow=None,
        physical_btn=None,
        monitoring=None,
        allowed_user_id=12345,
        executor=None,
        async_dispatch=False,
        premium_checker=None,
        **state_overrides,
    ):
        """Construct an isolated PcControlBotApp instance wired with services for unit tests."""
        app = cls.__new__(cls)
        app._allowed_user_id = allowed_user_id
        app.ui = ui
        app.mqtt = mqtt
        app.power_flow = power_flow
        app.physical_btn = physical_btn
        app.monitoring = monitoring
        app.premium_checker = premium_checker
        app._executor = executor
        app.async_dispatch = async_dispatch
        app.polling_session = None
        app._init_runtime_state()
        for key, value in state_overrides.items():
            setattr(app, key, value)
        app._init_services()
        app._bind_dependency_callbacks()
        return app

    def _init_runtime_state(self):
        init_app_runtime_state(self)

    def _init_services(self):
        self.console = ConsoleService(self)
        self.player = PlayerManager(self)
        self.scheduler = PowerScheduler(self)
        self.workspace = WorkspaceRunner(self)
        self.mqtt_dispatcher = MqttDispatcher(self)

    def _bind_dependency_callbacks(self):
        def _is_shutting_down():
            if not getattr(self, "pending_shutdown_cmd_id", None):
                return False
            started_at = getattr(self, "pending_shutdown_started_at", None)
            if not started_at:
                return False
            try:
                return time.time() - float(started_at) < 180
            except (ValueError, TypeError):
                return False

        if getattr(self, "monitoring", None) is not None:
            self.monitoring.is_shutting_down = _is_shutting_down
        if getattr(self, "physical_btn", None) is not None:
            self.physical_btn.on_trigger_unlock_cb = self.handle_physical_unlock_trigger
            self.physical_btn.on_trigger_unlock_and_workspace_cb = self.handle_physical_unlock_and_workspace_trigger
            self.physical_btn.on_state_change_cb = self.save_state
        if getattr(self, "power_flow", None) is not None:
            if getattr(self.power_flow, "get_user_led_prefs", None) is None:
                self.power_flow.get_user_led_prefs = lambda: (self.user_led_state, self.user_led_color)
            self.power_flow.on_workspace_start_cb = self.workspace.start_async_workspace_setup
            self.power_flow.on_game_start_cb = self.workspace.start_async_game_setup
            if getattr(self.power_flow, "on_workspace_timeout_cb", None) is None:
                self.power_flow.on_workspace_timeout_cb = lambda: self.workspace_cancel_event.set()

    def handle_physical_unlock_trigger(self, chat_id):
        session = self.mqtt.system_session
        system_online = self.mqtt.system_status == "online"

        if session == "unlocked":
            send_message_with_callback(self.ui, chat_id, "ℹ️ <b>Windows уже разблокирована.</b>", self._remember_unlock_gesture_message)
            return

        if system_online and session in {"login_screen", "locked"}:
            send_message_with_callback(
                self.ui,
                chat_id,
                "🔓 <b>Жест разблокировки принят!</b>\nВвожу пароль Windows...",
                self._remember_unlock_gesture_message,
            )
            self.power_flow.start_manual_unlock(chat_id)
        else:
            self.power_flow.prepare_unlock_waiting(chat_id, auto_launch_workspace=False)
            send_message_with_callback(
                self.ui,
                chat_id,
                "🔓 <b>Жест разблокировки принят!</b>\n⏳ ПК загружается — пароль будет введён автоматически при появлении экрана входа.",
                self._remember_unlock_gesture_message,
            )

    def refresh_antigravity_menu(self, chat_id, message_id=None):
        open_antigravity_menu(self, chat_id, message_id=message_id)

    def _remember_unlock_gesture_message(self, res):
        if res and isinstance(res, dict) and "message_id" in res:
            self.last_unlock_gesture_msg_id = res["message_id"]
            self.last_unlock_gesture_time = time.time()

    def _send_unlock_gesture_update(self, chat_id, text):
        def send():
            previous = getattr(self, "last_unlock_gesture_msg_id", None)
            recent = previous and time.time() - getattr(self, "last_unlock_gesture_time", 0.0) < 5.0
            send_message_with_callback(self.ui, chat_id, text, self._remember_unlock_gesture_message, message_id=previous if recent else None)

        delivery = get_delivery(self.ui)
        if delivery is not None:
            delivery.run(chat_id, send)
        else:
            send()

    def handle_physical_unlock_and_workspace_trigger(self, chat_id):
        session = self.mqtt.system_session
        system_online = self.mqtt.system_status == "online"

        if session == "unlocked":
            if self.power_flow.stage == PowerFlowStage.WORKSPACE_RUNNING:
                self.ui.send_message(chat_id, "ℹ️ <b>Рабочий сетап уже запускается.</b>")
                return
            ws_id = self.power_flow.start_direct_setup(chat_id, prefix="ws")
            msg_text = (
                "🚀 <b>Жест 'Разблок + Сетап' принят!</b>\n"
                "Windows уже разблокирована — запускаю рабочий сетап..."
            )
            self._send_unlock_gesture_update(chat_id, msg_text)
            self.workspace.start_async_workspace_setup(chat_id, workspace_id=ws_id)
            return

        if system_online and session in {"login_screen", "locked"}:
            msg_text = "🚀 <b>Жест 'Разблок + Сетап' принят!</b>\nРазблокирую Windows и сразу запускаю рабочий сетап..."
            self._send_unlock_gesture_update(chat_id, msg_text)
            if self.power_flow.stage != PowerFlowStage.UNLOCKING:
                self.power_flow.start_manual_unlock(chat_id, auto_launch_workspace=True)
            else:
                self.power_flow.set_auto_launch_workspace(True, chat_id=chat_id)
        else:
            self.power_flow.prepare_unlock_waiting(chat_id, auto_launch_workspace=True)
            msg_text = "🚀 <b>Жест 'Разблок + Сетап' принят!</b>\n⏳ ПК загружается — после разблокировки автоматически запустится рабочий сетап."
            self._send_unlock_gesture_update(chat_id, msg_text)

    def load_state(self):
        load_app_state(self, STATE_PATH, get_app_state_lock(self))

    def save_state(self):
        return save_app_state(self, STATE_PATH, get_app_state_lock(self))

    def _main_menu_markup(self):
        pc_state = self.mqtt.health.evaluate_pc_state(self.monitoring.telemetry_age())
        return self.ui.main_menu_markup(
            pc_state=pc_state,
            session=self.mqtt.system_session,
            system_status=self.mqtt.system_status,
        )

    def _power_menu_markup(self):
        pc_state = self.mqtt.health.evaluate_pc_state(self.monitoring.telemetry_age())
        stealth_active = bool(self.monitoring.latest_telemetry.get("stealth_mode")) if self.monitoring.latest_telemetry else False
        return self.ui.power_menu_markup(
            pc_state=pc_state,
            session=self.mqtt.system_session,
            system_status=self.mqtt.system_status,
            stealth_active=stealth_active,
        )

    def _record_premium_user(self, user_obj: Any) -> None:
        checker = getattr(self, "premium_checker", None)
        if not checker or not user_obj:
            return
        try:
            checker.record_user(user_obj)
        except Exception as exc:
            LOG.debug("Ignoring premium_checker error: %s", exc)

    def handle_callback(self, callback):
        callback_id = callback["id"]
        msg = callback.get("message") or {}
        chat_obj = msg.get("chat") if isinstance(msg, dict) else None
        chat_id = chat_obj.get("id") if isinstance(chat_obj, dict) else None
        from_user_id = (callback.get("from") or {}).get("id")
        if chat_id is None:
            chat_id = from_user_id
        message_id = msg.get("message_id") if isinstance(msg, dict) else None
        business_connection_id = callback.get("business_connection_id") or (msg.get("business_connection_id") if isinstance(msg, dict) else None)
        data = callback.get("data", "")

        target_user = self.allowed_user_id
        if from_user_id != target_user:
            self.ui.answer_callback(callback_id, "Отказано", alert=True)
            return

        if chat_id != target_user and not data.startswith("player_") and not business_connection_id:
            self.ui.answer_callback(callback_id, "Доступ запрещён", alert=True)
            return

        self._record_premium_user(callback.get("from"))
        LOG.info("Callback received: %s", _sanitize_callback_for_log(data))

        new_view = resolve_menu_view(data)
        if new_view is not None and chat_id == target_user and not business_connection_id:
            with get_app_state_lock(self):
                navigate_card(self, new_view, chat_id=chat_id, message_id=message_id)
                if new_view != "stealth_menu":
                    self.active_stealth_card = None

        phys = getattr(self, "physical_btn", None)
        if phys is not None:
            _clear_stale_physical_mode_on_callback(phys, self.mqtt, data)

        if route_power_callback(self, data, chat_id, message_id, callback_id):
            return
        if route_workspace_callback(self, data, chat_id, message_id, callback_id):
            return
        if route_player_callback(self, data, chat_id, message_id, callback_id, business_connection_id=business_connection_id):
            return
        if route_console_callback(self, data, chat_id, message_id, callback_id):
            return
        if route_monitoring_callback(self, data, chat_id, message_id, callback_id):
            return
        if route_physical_callback(self, data, chat_id, message_id, callback_id):
            return
        if route_antigravity_callback(self, data, chat_id, message_id, callback_id):
            return

        self.ui.answer_callback(callback_id)

    def handle_message(self, message):
        if isinstance(message, dict):
            chat_obj = message.get("chat") if isinstance(message.get("chat"), dict) else {}
            chat_id = chat_obj.get("id")
            chat_type = chat_obj.get("type", "private")
            from_id = message.get("from", {}).get("id") if isinstance(message.get("from"), dict) else None
            allowed_id = getattr(self, "allowed_user_id", ALLOWED_USER_ID)
            is_authorized = bool(
                allowed_id
                and from_id == allowed_id
                and (chat_type != "private" or chat_id == allowed_id)
            )
            if is_authorized:
                self._record_premium_user(message.get("from"))
        route_message(self, message)

    def handle_business_message(self, message):
        text = (message.get("text") or "").strip()
        chat_id = (message.get("chat") or {}).get("id") if isinstance(message, dict) else None
        conn_id = message.get("business_connection_id")
        from_id = (message.get("from") or {}).get("id") if isinstance(message, dict) else None

        LOG.info(
            "Business message received: chat_id=%s conn_id=%s from_id=%s text_len=%d",
            chat_id,
            conn_id,
            from_id,
            len(text),
        )

        if not text or not chat_id or not conn_id:
            return

        cmd = text.lower().split()[0]
        if cmd not in {"/player", "!player", "плеер", "музыка"}:
            return
        if from_id != self.allowed_user_id:
            LOG.warning("Ignoring /player from unauthorized user %s in business chat %s", from_id, chat_id)
            return

        actual_conn_id = None if chat_id == self.allowed_user_id else conn_id
        incoming_msg_id = message.get("message_id")
        if incoming_msg_id:
            try:
                self.ui.delete_message(chat_id, incoming_msg_id, business_connection_id=actual_conn_id)
            except Exception as exc:
                LOG.debug("Could not delete business /player command message %s: %s", incoming_msg_id, exc)

        media_state = getattr(self, "latest_media_state", None) or getattr(self.mqtt, "last_media_state", {})
        self.player.send_player_card(chat_id, media_state, business_connection_id=actual_conn_id)
        self.mqtt.send_media_command("refresh")

    def handle_business_connection(self, connection):
        conn_id = connection.get("id")
        user_id = connection.get("user", {}).get("id")
        is_enabled = connection.get("is_enabled", False)
        rights = connection.get("rights")
        if isinstance(rights, dict) and "can_reply" in rights:
            can_reply = bool(rights.get("can_reply", False))
        else:
            can_reply = bool(connection.get("can_reply", False))
        LOG.info("Telegram Business Connection update: id=%s user=%s enabled=%s can_reply=%s", conn_id, user_id, is_enabled, can_reply)
        if not can_reply and user_id == self.allowed_user_id and is_enabled:
            self.ui.send_message(
                self.allowed_user_id,
                "⚠️ <b>Внимание: Telegram Business</b>\n\n"
                "Бот подключен, но у него <b>выключено разрешение «Отвечать на сообщения»</b> (<code>can_reply=false</code>).\n\n"
                "Чтобы бот мог отправлять плеер в чат:\n"
                "1. Открой в Telegram: <b>Настройки</b> ➔ <b>Telegram для бизнеса</b> ➔ <b>Чат-боты</b>\n"
                "2. Нажми на бота и <b>ВКЛЮЧИ</b>: <b>«Отвечать на сообщения»</b>\n"
                "3. В пункте <b>«Чаты»</b> выбери <b>«Все личные чаты»</b> (а не только новые)",
            )

    def _dispatch_update(self, update):
        try:
            if "message" in update:
                self.handle_message(update["message"])
            elif "business_message" in update:
                self.handle_business_message(update["business_message"])
            elif "business_connection" in update:
                self.handle_business_connection(update["business_connection"])
            elif "callback_query" in update:
                self.handle_callback(update["callback_query"])
        except Exception:
            LOG.exception("Error processing Telegram update %s", update.get("update_id"))

    def poll_updates(self):
        def _commit_offset(next_offset: int) -> None:
            with get_app_state_lock(self):
                self.offset = max(int(getattr(self, "offset", 0) or 0), next_offset)
            self.save_state()

        poll_telegram_updates(
            self.polling_session,
            TELEGRAM_TOKEN,
            self.offset,
            is_running=lambda: getattr(self, "running", True),
            on_update=self._dispatch_update,
            on_offset=_commit_offset,
            sleep_fn=time.sleep,
            sanitize_error=getattr(self.ui, "sanitize_error", str),
        )

    def _acquire_lock(self):
        lock = ProcessInstanceLock(LOCK_PATH)
        try:
            lock.acquire()
        except AlreadyRunningError as error:
            LOG.error("Another bot instance is already running (PID %s). Aborting to prevent 409 conflict.", error.pid or "unknown")
            sys.exit(0)
            return
        except OSError as e:
            LOG.error("Fatal: Could not acquire single-instance lock at %s: %s", LOCK_PATH, e)
            sys.exit(1)
            return
        self._instance_lock = lock
        LOG.info("Acquired single-instance lock (PID %d) at %s", os.getpid(), LOCK_PATH)

    def _release_lock(self):
        lock = getattr(self, "_instance_lock", None)
        self._instance_lock = None
        try:
            if lock is not None:
                lock.release()
                LOG.info("Released single-instance lock (PID %d)", os.getpid())
        except Exception as e:
            LOG.warning("Could not release single-instance lock: %s", e)

    def _shutdown_executor(self):
        executor = getattr(self, "_executor", None)
        if executor is None:
            return
        try:
            executor.shutdown(wait=False, cancel_futures=False)
            for t in list(getattr(executor, "_threads", [])):
                t.join(timeout=2.5)
        except TypeError:
            try:
                executor.shutdown(wait=False)
            except Exception as exc:
                LOG.debug("Executor shutdown failed: %s", exc)
        except Exception as exc:
            LOG.warning("Error shutting down executor: %s", exc)

    def stop(self):
        if getattr(self, "_stopped", False):
            return
        self._stopped = True
        LOG.info("Stopping PC Control Bot...")
        self.running = False
        try:
            if getattr(self, "mqtt", None) is not None:
                if hasattr(self.mqtt, "stop") and callable(self.mqtt.stop):
                    self.mqtt.stop()
                elif hasattr(self.mqtt, "client"):
                    self.mqtt.client.loop_stop()
                    self.mqtt.client.disconnect()
        except Exception as exc:
            LOG.warning("Error stopping MQTT client: %s", exc)

        self._shutdown_executor()

        timer = getattr(self, "_player_timer", None)
        if timer is not None and hasattr(timer, "cancel"):
            try:
                timer.cancel()
            except Exception as exc:
                LOG.debug("Player timer cancel skipped: %s", exc)
        self._player_timer = None
        self._player_timer_running = False

        sched_thread = getattr(self, "_scheduler_thread", None)
        if sched_thread is not None and sched_thread.is_alive():
            sched_thread.join(timeout=2.5)

        for label, obj, method in (
            ("monitoring history writer", getattr(self, "monitoring", None), "stop"),
            ("Telegram polling session", getattr(self, "polling_session", None), "close"),
            ("Telegram HTTP sessions", getattr(self, "ui", None), "close_sessions"),
        ):
            if obj is not None and hasattr(obj, method):
                try:
                    getattr(obj, method)()
                except Exception as exc:
                    LOG.warning("Error stopping %s: %s", label, exc)

        self._release_lock()

    def register_commands(self):
        try:
            res = self.ui.call("setMyCommands", {"commands": BOT_COMMANDS_SPEC})
            if res:
                LOG.info("Telegram setMyCommands successfully registered")
            else:
                LOG.warning("Telegram setMyCommands failed or returned empty result: %r", res)
        except Exception as e:
            LOG.warning("Failed to register Telegram commands: %s", e)

    def run(self):
        if getattr(self, "_instance_lock", None) is None:
            self._acquire_lock()

        def _sig_handler(signum, frame):
            LOG.info("Received termination signal %s, initiating graceful shutdown...", signum)
            self.running = False

        try:
            signal.signal(signal.SIGINT, _sig_handler)
            signal.signal(signal.SIGTERM, _sig_handler)
        except Exception as e:
            LOG.warning("Could not register signal handlers: %s", e)

        LOG.info("Starting PC Control Bot application...")
        self.register_commands()
        self.mqtt.start()
        self._scheduler_thread = threading.Thread(target=self.scheduler.scheduler_loop, name="shutdown-scheduler", daemon=True)
        self._scheduler_thread.start()
        target_user = self.allowed_user_id
        res = self.ui.send_message(target_user, self.monitoring.dashboard_text(), reply_markup=self._main_menu_markup())
        if res and isinstance(res, dict) and "message_id" in res:
            with get_app_state_lock(self):
                navigate_card(self, "main", chat_id=target_user, message_id=res["message_id"], set_main_menu_id=True)
            self.save_state()

        try:
            while self.running:
                self.poll_updates()
        finally:
            self.stop()


if __name__ == "__main__":
    app = PcControlBotApp()
    app.run()
