#!/usr/bin/env python3
"""
Main Application Controller for PC Control Bot (VDS).
Integrates modular services: UI Templates, Workspace Runner, Player Manager, Console Service,
Power Scheduler, MQTT Dispatcher, and Telegram routers.
"""

from __future__ import annotations

import concurrent.futures
import logging
import signal
import sys
import threading
import time
from pathlib import Path
from typing import Any

import requests

from core.command_auth import validate_hmac_configuration

from . import bot_lifecycle
from .bot_state import (
    ConsoleState,
    PendingCommands,
    PlayerCardState,
    ShutdownState,
    get_app_state_lock,
    init_app_runtime_state,
    load_app_state,
    resolve_menu_view,
    sanitize_callback_for_log,
    save_app_state,
)
from .card_ownership import get_card_ownership, navigate_card
from .config import (
    VdsBotSettings,
    get_allowed_user_id,
    get_lock_path,
    get_state_path,
    load_settings,
)
from .console_service import ConsoleService
from .monitoring import MonitoringManager
from .mqtt_dispatcher import MqttDispatcher
from .mqtt_gateway import MqttGateway
from .physical_button import PhysicalButtonManager
from .player_manager import PlayerManager
from .power_flow import PowerFlowManager
from .power_scheduler import PowerScheduler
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
from .telegram_client import TelegramBotApi
from .telegram_delivery import get_delivery, send_message_with_callback
from .telegram_poller import poll_telegram_updates
from .workspace_runner import WorkspaceRunner
from .workspace_steps import WORKSPACE_STEPS as WORKSPACE_STEPS

LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s %(message)s"
# stdout logging is captured by systemd journald without duplicating rotating files.
logging.basicConfig(level=logging.INFO, format=LOG_FORMAT)
LOG = logging.getLogger("pc-control-bot")

def _effective_state_path() -> Path:
    override = globals().get("STATE_PATH")
    return override if override is not None else get_state_path()


def _effective_lock_path() -> Path:
    override = globals().get("LOCK_PATH")
    return override if override is not None else get_lock_path(_effective_state_path())


def _effective_allowed_user_id() -> int:
    override = globals().get("ALLOWED_USER_ID")
    return override if override is not None else get_allowed_user_id()


def _effective_settings() -> VdsBotSettings:
    loaded = load_settings()
    g = globals()
    state_path = g["STATE_PATH"] if g.get("STATE_PATH") is not None else loaded.state_path
    lock_path = g["LOCK_PATH"] if g.get("LOCK_PATH") is not None else get_lock_path(state_path)
    mqtt_port = g["MQTT_PORT"] if g.get("MQTT_PORT") is not None else loaded.mqtt_port
    mqtt_use_tls = g["MQTT_USE_TLS"] if g.get("MQTT_USE_TLS") is not None else (
        mqtt_port == 8883 if g.get("MQTT_PORT") is not None else loaded.mqtt_use_tls
    )
    mqtt_ca_certs = g["MQTT_CA_CERTS"] if g.get("MQTT_CA_CERTS") is not None else loaded.mqtt_ca_certs
    return VdsBotSettings(
        telegram_token=g["TELEGRAM_TOKEN"] if g.get("TELEGRAM_TOKEN") is not None else loaded.telegram_token,
        allowed_user_id=g["ALLOWED_USER_ID"] if g.get("ALLOWED_USER_ID") is not None else loaded.allowed_user_id,
        mqtt_username=g["MQTT_USERNAME"] if g.get("MQTT_USERNAME") is not None else loaded.mqtt_username,
        mqtt_password=g["MQTT_PASSWORD"] if g.get("MQTT_PASSWORD") is not None else loaded.mqtt_password,
        mqtt_host=g["MQTT_HOST"] if g.get("MQTT_HOST") is not None else loaded.mqtt_host,
        mqtt_port=mqtt_port,
        state_path=state_path,
        lock_path=lock_path,
        flow_state_path=loaded.flow_state_path,
        history_db_path=loaded.history_db_path,
        mqtt_use_tls=mqtt_use_tls,
        mqtt_ca_certs=mqtt_ca_certs,
    )


def __getattr__(name: str) -> Any:
    if name == "TELEGRAM_TOKEN":
        return load_settings().telegram_token
    if name == "ALLOWED_USER_ID":
        return get_allowed_user_id()
    if name == "MQTT_USERNAME":
        return load_settings().mqtt_username
    if name == "MQTT_PASSWORD":
        return load_settings().mqtt_password
    if name == "MQTT_HOST":
        return load_settings().mqtt_host
    if name == "MQTT_PORT":
        return load_settings().mqtt_port
    if name == "STATE_PATH":
        return get_state_path()
    if name == "LOCK_PATH":
        return get_lock_path(_effective_state_path())
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

_sanitize_callback_for_log = sanitize_callback_for_log
_clear_stale_physical_mode_on_callback = bot_lifecycle.clear_stale_physical_mode_on_callback


class PcControlBotApp:
    """Main VDS Telegram bot controller composed of dedicated domain services."""

    state_lock: Any
    offset: int
    running: bool
    chosen_vpn: str
    shutdown: ShutdownState
    player_state: PlayerCardState
    console_state: ConsoleState
    pending: PendingCommands
    last_dashboard_auto_refresh: float
    last_esp_status: str | None
    last_auto_led_state: str | None
    user_led_state: str
    user_led_color: str
    user_led_brightness: int
    latest_antigravity_data: dict[str, Any] | None
    antigravity_id_hashes: dict[str, str]
    current_menu_view: str
    active_main_menu_message_id: int | None
    active_stealth_card: Any
    pending_card_leases: dict[str, Any]
    card_ownership: Any
    pending_activity_store: Any
    polling_session: Any

    @property
    def allowed_user_id(self) -> int:
        val = getattr(self, "_allowed_user_id", None)
        return val if val is not None else _effective_allowed_user_id()

    @allowed_user_id.setter
    def allowed_user_id(self, val: int) -> None:
        self._allowed_user_id = val

    def __init__(self, *, acquire_lock: bool = True) -> None:
        settings = _effective_settings()
        self._settings = settings
        if not settings.telegram_token or not settings.allowed_user_id:
            LOG.error("TELEGRAM_BOT_TOKEN and TELEGRAM_ALLOWED_USER_ID must be set.")
            sys.exit(1)

        try:
            validate_hmac_configuration()
        except RuntimeError as err:
            LOG.error("%s", err)
            sys.exit(1)

        if acquire_lock:
            self._acquire_lock()

        self.ui = TelegramBotApi(settings.telegram_token)
        self.polling_session = requests.Session()
        polling_adapter = requests.adapters.HTTPAdapter(pool_connections=10, pool_maxsize=10, max_retries=3)
        self.polling_session.mount("https://", polling_adapter)
        self.polling_session.mount("http://", polling_adapter)

        self._executor = concurrent.futures.ThreadPoolExecutor(max_workers=8, thread_name_prefix="tg-worker")
        self.async_dispatch = True

        self._init_runtime_state()
        self._init_services()

        self.mqtt = MqttGateway(
            username=settings.mqtt_username,
            password=settings.mqtt_password,
            host=settings.mqtt_host,
            port=settings.mqtt_port,
            use_tls=settings.mqtt_use_tls,
            ca_certs=settings.mqtt_ca_certs or None,
            on_event_callback=self.mqtt_dispatcher.on_mqtt_event_with_delivery,
        )
        self.power_flow = PowerFlowManager(
            self.ui,
            self.mqtt,
            get_user_led_prefs=lambda: (self.user_led_state, self.user_led_color),
        )
        self.physical_btn = PhysicalButtonManager(self.ui, self.mqtt)
        self.monitoring = MonitoringManager(self.ui, self.mqtt)
        self.premium_checker: Any | None = None
        try:
            from core.premium_checker import PremiumChecker
            self.premium_checker = PremiumChecker(cache_path=settings.state_path.parent / "premium_cache.json")
        except Exception as exc:
            LOG.debug("PremiumChecker disabled during startup: %s", exc)
            self.premium_checker = None

        self._bind_dependency_callbacks()
        self.load_state()

    @classmethod
    def create_for_tests(
        cls,
        *,
        ui: Any = None, mqtt: Any = None, power_flow: Any = None, physical_btn: Any = None,
        monitoring: Any = None, allowed_user_id: int = 12345, executor: Any = None,
        async_dispatch: bool = False, premium_checker: Any = None, **state_overrides: Any,
    ) -> PcControlBotApp:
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
        if "card_ownership" not in state_overrides:
            # Mirror initial menu overrides into CardOwnership without runtime compat-sync.
            app.card_ownership = None
            get_card_ownership(app)
        app._init_services()
        app._bind_dependency_callbacks()
        return app

    def _init_runtime_state(self) -> None:
        init_app_runtime_state(self)

    def _init_services(self) -> None:
        self.console = ConsoleService(self)
        self.player = PlayerManager(self)
        self.scheduler = PowerScheduler(self)
        self.workspace = WorkspaceRunner(self)
        self.mqtt_dispatcher = MqttDispatcher(self)

    def _bind_dependency_callbacks(self) -> None:
        bot_lifecycle.bind_dependency_callbacks(self)

    def handle_physical_unlock_trigger(self, chat_id: int) -> None:
        bot_lifecycle.handle_physical_unlock_trigger(self, chat_id)

    def refresh_antigravity_menu(self, chat_id: int, message_id: int | None = None) -> None:
        open_antigravity_menu(self, chat_id, message_id=message_id)

    def _remember_unlock_gesture_message(self, res: Any) -> None:
        bot_lifecycle.remember_unlock_gesture_message(self, res)

    def _send_unlock_gesture_update(self, chat_id: int, text: str) -> None:
        def send() -> None:
            previous = getattr(self, "last_unlock_gesture_msg_id", None)
            recent = previous and time.time() - getattr(self, "last_unlock_gesture_time", 0.0) < 5.0
            send_message_with_callback(self.ui, chat_id, text, self._remember_unlock_gesture_message, message_id=previous if recent else None)

        delivery = get_delivery(self.ui)
        if delivery is not None:
            delivery.run(chat_id, send)
        else:
            send()

    def handle_physical_unlock_and_workspace_trigger(self, chat_id: int) -> None:
        bot_lifecycle.handle_physical_unlock_and_workspace_trigger(self, chat_id)

    def load_state(self) -> None:
        load_app_state(self, _effective_state_path(), get_app_state_lock(self))

    def save_state(self) -> Any:
        return save_app_state(self, _effective_state_path(), get_app_state_lock(self))

    def _main_menu_markup(self) -> dict[str, Any]:
        pc_state = self.mqtt.health.evaluate_pc_state(self.monitoring.telemetry_age())
        return self.ui.templates.main_menu_markup(
            pc_state=pc_state,
            session=self.mqtt.system_session,
            system_status=self.mqtt.system_status,
        )

    def _power_menu_markup(self) -> dict[str, Any]:
        pc_state = self.mqtt.health.evaluate_pc_state(self.monitoring.telemetry_age())
        stealth_active = bool(self.monitoring.latest_telemetry.get("stealth_mode")) if self.monitoring.latest_telemetry else False
        return self.ui.templates.power_menu_markup(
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

    def _parse_callback_context(self, callback: dict[str, Any]) -> tuple[Any, Any, Any, Any, Any, str]:
        msg = callback.get("message") or {}
        is_msg = isinstance(msg, dict)
        chat_obj = msg.get("chat") if is_msg else None
        from_obj = callback.get("from")
        from_user_id = from_obj.get("id") if isinstance(from_obj, dict) else None
        chat_id = chat_obj.get("id") if isinstance(chat_obj, dict) else None
        if chat_id is None:
            chat_id = from_user_id
        message_id = msg.get("message_id") if is_msg else None
        conn_id = callback.get("business_connection_id") or (msg.get("business_connection_id") if is_msg else None)
        raw_data = callback.get("data")
        data = raw_data if isinstance(raw_data, str) else ""
        return callback.get("id", ""), chat_id, from_user_id, message_id, conn_id, data

    def handle_callback(self, callback: dict[str, Any]) -> None:
        if not isinstance(callback, dict):
            return
        callback_id, chat_id, from_user_id, message_id, business_connection_id, data = self._parse_callback_context(callback)
        if not callback_id:
            return
        target_user = self.allowed_user_id
        if type(target_user) is not int or target_user <= 0 or type(from_user_id) is not int or from_user_id != target_user:
            self.ui.answer_callback(callback_id, "Отказано", alert=True)
            return
        if chat_id != target_user and not data.startswith("player_"):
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

        for router in (
            route_power_callback,
            route_workspace_callback,
            lambda a, d, c, m, cb: route_player_callback(a, d, c, m, cb, business_connection_id=business_connection_id),
            route_console_callback,
            route_monitoring_callback,
            route_physical_callback,
            route_antigravity_callback,
        ):
            if router(self, data, chat_id, message_id, callback_id):
                return
        self.ui.answer_callback(callback_id)

    def handle_message(self, message: dict[str, Any]) -> None:
        if isinstance(message, dict):
            raw_chat = message.get("chat")
            chat_obj = raw_chat if isinstance(raw_chat, dict) else {}
            chat_id = chat_obj.get("id")
            chat_type = chat_obj.get("type", "private")
            raw_from = message.get("from")
            from_id = raw_from.get("id") if isinstance(raw_from, dict) else None
            allowed_id = getattr(self, "allowed_user_id", _effective_allowed_user_id())
            is_authorized = bool(
                allowed_id
                and from_id == allowed_id
                and (chat_type != "private" or chat_id == allowed_id)
            )
            if is_authorized:
                self._record_premium_user(message.get("from"))
        route_message(self, message)

    def handle_business_message(self, message: dict[str, Any]) -> None:
        bot_lifecycle.handle_business_message(self, message)

    def handle_business_connection(self, connection: dict[str, Any]) -> None:
        bot_lifecycle.handle_business_connection(self, connection)

    def _dispatch_update(self, update: dict[str, Any]) -> None:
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

    def poll_updates(self) -> None:
        def _commit_offset(next_offset: int) -> None:
            with get_app_state_lock(self):
                self.offset = max(int(getattr(self, "offset", 0) or 0), next_offset)
            self.save_state()

        token = _effective_settings().telegram_token
        poll_telegram_updates(
            self.polling_session,
            token,
            self.offset,
            is_running=lambda: getattr(self, "running", True),
            on_update=self._dispatch_update,
            on_offset=_commit_offset,
            sleep_fn=time.sleep,
            sanitize_error=getattr(self.ui, "sanitize_error", str),
        )

    def _acquire_lock(self) -> None:
        bot_lifecycle.acquire_instance_lock(self, _effective_lock_path())

    def _release_lock(self) -> None:
        bot_lifecycle.release_instance_lock(self)

    def _shutdown_executor(self) -> None:
        bot_lifecycle.shutdown_executor(self)

    def _stop_mqtt(self) -> None:
        bot_lifecycle.stop_mqtt(self)

    def _cancel_player_timer(self) -> None:
        bot_lifecycle.cancel_player_timer(self)

    def stop(self) -> None:
        bot_lifecycle.stop_app(self)

    def register_commands(self) -> None:
        bot_lifecycle.register_commands(self)

    def run(self) -> None:
        if getattr(self, "_instance_lock", None) is None:
            self._acquire_lock()

        def _sig_handler(signum: int, frame: Any) -> None:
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
