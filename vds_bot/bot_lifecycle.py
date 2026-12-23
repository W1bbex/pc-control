#!/usr/bin/env python3
"""Lifecycle, lock, shutdown, and business/unlock-gesture handlers for PcControlBotApp."""

from __future__ import annotations

import logging
import os
import sys
import time
from pathlib import Path
from typing import Any

from .instance_lock import AlreadyRunningError, ProcessInstanceLock
from .power_state import PowerFlowStage
from .telegram_delivery import send_message_with_callback
from .telegram_poller import BOT_COMMANDS_SPEC

LOG = logging.getLogger("pc-control-bot")


def clear_stale_physical_mode_on_callback(phys: Any, mqtt: Any, data: str) -> None:
    """Exit active physical-button test/recording mode when the user navigates elsewhere."""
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

    def _clear_active_phys_mode() -> tuple[bool, bool, bool]:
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


def acquire_instance_lock(app: Any, lock_path: Path) -> None:
    """Acquire atomic single-instance lock or exit cleanly/fatally."""
    lock = ProcessInstanceLock(lock_path)
    try:
        lock.acquire()
    except AlreadyRunningError as error:
        LOG.error("Another bot instance is already running (PID %s). Aborting to prevent 409 conflict.", error.pid or "unknown")
        sys.exit(0)
        return
    except OSError as e:
        LOG.error("Fatal: Could not acquire single-instance lock at %s: %s", lock_path, e)
        sys.exit(1)
        return
    app._instance_lock = lock
    LOG.info("Acquired single-instance lock (PID %d) at %s", os.getpid(), lock_path)


def release_instance_lock(app: Any) -> None:
    lock = getattr(app, "_instance_lock", None)
    app._instance_lock = None
    try:
        if lock is not None:
            lock.release()
            LOG.info("Released single-instance lock (PID %d)", os.getpid())
    except Exception as e:
        LOG.warning("Could not release single-instance lock: %s", e)


def shutdown_executor(app: Any) -> None:
    executor = getattr(app, "_executor", None)
    if executor is None:
        return
    try:
        executor.shutdown(wait=False, cancel_futures=False)
        for t in list(getattr(executor, "_threads", [])):
            t.join(timeout=2.5)
    except Exception as exc:
        LOG.warning("Error shutting down executor: %s", exc)


def stop_mqtt(app: Any) -> None:
    mqtt = getattr(app, "mqtt", None)
    if mqtt is None:
        return
    try:
        if hasattr(mqtt, "stop") and callable(mqtt.stop):
            mqtt.stop()
        elif hasattr(mqtt, "client"):
            mqtt.client.loop_stop()
            mqtt.client.disconnect()
    except Exception as exc:
        LOG.warning("Error stopping MQTT client: %s", exc)


def cancel_player_timer(app: Any) -> None:
    timer = getattr(app, "_player_timer", None)
    if timer is not None and hasattr(timer, "cancel"):
        try:
            timer.cancel()
        except Exception as exc:
            LOG.debug("Player timer cancel skipped: %s", exc)
    app._player_timer = None
    app._player_timer_running = False


def stop_app(app: Any) -> None:
    """Stop all bot threads, MQTT, HTTP sessions, and release single-instance lock."""
    if getattr(app, "_stopped", False):
        return
    app._stopped = True
    LOG.info("Stopping PC Control Bot...")
    app.running = False
    app._stop_mqtt()
    app._shutdown_executor()
    app._cancel_player_timer()
    sched_thread = getattr(app, "_scheduler_thread", None)
    if sched_thread is not None and sched_thread.is_alive():
        sched_thread.join(timeout=2.5)
    for label, obj, method in (
        ("monitoring history writer", getattr(app, "monitoring", None), "stop"),
        ("Telegram polling session", getattr(app, "polling_session", None), "close"),
        ("Telegram HTTP sessions", getattr(app, "ui", None), "close_sessions"),
    ):
        if obj is not None and hasattr(obj, method):
            try:
                getattr(obj, method)()
            except Exception as exc:
                LOG.warning("Error stopping %s: %s", label, exc)
    app._release_lock()


def register_commands(app: Any) -> None:
    """Register bot command menu via Telegram setMyCommands."""
    try:
        res = app.ui.call("setMyCommands", {"commands": BOT_COMMANDS_SPEC})
        if res:
            LOG.info("Telegram setMyCommands successfully registered")
        else:
            LOG.warning("Telegram setMyCommands failed or returned empty result: %r", res)
    except Exception as e:
        LOG.warning("Failed to register Telegram commands: %s", e)


def handle_physical_unlock_trigger(app: Any, chat_id: int) -> None:
    """Process physical-button gesture requesting Windows unlock."""
    session = app.mqtt.system_session
    system_online = app.mqtt.system_status == "online"

    if session == "unlocked":
        send_message_with_callback(app.ui, chat_id, "ℹ️ <b>Windows уже разблокирована.</b>", app._remember_unlock_gesture_message)
        return

    if system_online and session in {"login_screen", "locked"}:
        send_message_with_callback(
            app.ui,
            chat_id,
            "🔓 <b>Жест разблокировки принят!</b>\nВвожу пароль Windows...",
            app._remember_unlock_gesture_message,
        )
        app.power_flow.start_manual_unlock(chat_id)
    else:
        app.power_flow.prepare_unlock_waiting(chat_id, auto_launch_workspace=False)
        send_message_with_callback(
            app.ui,
            chat_id,
            "🔓 <b>Жест разблокировки принят!</b>\n⏳ ПК загружается — пароль будет введён автоматически при появлении экрана входа.",
            app._remember_unlock_gesture_message,
        )


def handle_physical_unlock_and_workspace_trigger(app: Any, chat_id: int) -> None:
    """Process physical-button gesture requesting unlock followed by workspace setup."""
    session = app.mqtt.system_session
    system_online = app.mqtt.system_status == "online"

    if session == "unlocked":
        if app.power_flow.stage == PowerFlowStage.WORKSPACE_RUNNING:
            app.ui.send_message(chat_id, "ℹ️ <b>Рабочий сетап уже запускается.</b>")
            return
        ws_id = app.power_flow.start_direct_setup(chat_id, prefix="ws")
        msg_text = (
            "🚀 <b>Жест 'Разблок + Сетап' принят!</b>\n"
            "Windows уже разблокирована — запускаю рабочий сетап..."
        )
        app._send_unlock_gesture_update(chat_id, msg_text)
        app.workspace.start_async_workspace_setup(chat_id, workspace_id=ws_id)
        return

    if system_online and session in {"login_screen", "locked"}:
        msg_text = "🚀 <b>Жест 'Разблок + Сетап' принят!</b>\nРазблокирую Windows и сразу запускаю рабочий сетап..."
        app._send_unlock_gesture_update(chat_id, msg_text)
        if app.power_flow.stage != PowerFlowStage.UNLOCKING:
            app.power_flow.start_manual_unlock(chat_id, auto_launch_workspace=True)
        else:
            app.power_flow.set_auto_launch_workspace(True, chat_id=chat_id)
    else:
        app.power_flow.prepare_unlock_waiting(chat_id, auto_launch_workspace=True)
        msg_text = "🚀 <b>Жест 'Разблок + Сетап' принят!</b>\n⏳ ПК загружается — после разблокировки автоматически запустится рабочий сетап."
        app._send_unlock_gesture_update(chat_id, msg_text)


def handle_business_message(app: Any, message: dict[str, Any]) -> None:
    """Handle Telegram Business commands such as /player."""
    if not isinstance(message, dict):
        return
    raw_text = message.get("text")
    text = raw_text.strip() if isinstance(raw_text, str) else ""
    chat_obj = message.get("chat")
    chat_id = chat_obj.get("id") if isinstance(chat_obj, dict) else None
    conn_id = message.get("business_connection_id")
    from_obj = message.get("from")
    from_id = from_obj.get("id") if isinstance(from_obj, dict) else None

    LOG.info(
        "Business message received: chat_id=%s conn_id=%s from_id=%s text_len=%d",
        chat_id, conn_id, from_id, len(text),
    )
    if not text or not chat_id or not conn_id:
        return
    if text.lower().split()[0] not in {"/player", "!player", "плеер", "музыка"}:
        return
    if from_id != app.allowed_user_id:
        LOG.warning("Ignoring /player from unauthorized user %s in business chat %s", from_id, chat_id)
        return

    actual_conn_id = None if chat_id == app.allowed_user_id else conn_id
    incoming_msg_id = message.get("message_id")
    if incoming_msg_id:
        try:
            app.ui.delete_message(chat_id, incoming_msg_id, business_connection_id=actual_conn_id)
        except Exception as exc:
            LOG.debug("Could not delete business /player command message %s: %s", incoming_msg_id, exc)

    media_state = app.player_state.latest_media or getattr(app.mqtt, "last_media_state", {})
    app.player.send_player_card(chat_id, media_state, business_connection_id=actual_conn_id)
    app.mqtt.send_media_command("refresh")


def handle_business_connection(app: Any, connection: dict[str, Any]) -> None:
    """Log Telegram Business connection changes and warn when can_reply is disabled."""
    if not isinstance(connection, dict):
        return
    conn_id = connection.get("id")
    user_obj = connection.get("user")
    user_id = user_obj.get("id") if isinstance(user_obj, dict) else None
    is_enabled = connection.get("is_enabled", False)
    rights = connection.get("rights")
    if isinstance(rights, dict) and "can_reply" in rights:
        can_reply = bool(rights.get("can_reply", False))
    else:
        can_reply = bool(connection.get("can_reply", False))
    LOG.info("Telegram Business Connection update: id=%s user=%s enabled=%s can_reply=%s", conn_id, user_id, is_enabled, can_reply)
    if not can_reply and user_id == app.allowed_user_id and is_enabled:
        app.ui.send_message(
            app.allowed_user_id,
            "⚠️ <b>Внимание: Telegram Business</b>\n\n"
            "Бот подключен, но у него <b>выключено разрешение «Отвечать на сообщения»</b> (<code>can_reply=false</code>).\n\n"
            "Чтобы бот мог отправлять плеер в чат:\n"
            "1. Открой в Telegram: <b>Настройки</b> ➔ <b>Telegram для бизнеса</b> ➔ <b>Чат-боты</b>\n"
            "2. Нажми на бота и <b>ВКЛЮЧИ</b>: <b>«Отвечать на сообщения»</b>\n"
            "3. В пункте <b>«Чаты»</b> выбери <b>«Все личные чаты»</b> (а не только новые)",
        )


def remember_unlock_gesture_message(app: Any, res: Any) -> None:
    if res and isinstance(res, dict) and "message_id" in res:
        app.last_unlock_gesture_msg_id = res["message_id"]
        app.last_unlock_gesture_time = time.time()


def bind_dependency_callbacks(app: Any) -> None:
    """Wire callbacks between monitoring, physical_btn, power_flow, and workspace."""
    def _is_shutting_down() -> bool:
        if not app.shutdown.pending_cmd_id:
            return False
        started_at = app.shutdown.pending_started_at
        if not started_at:
            return False
        try:
            return time.time() - float(started_at) < 180
        except (ValueError, TypeError):
            return False

    if getattr(app, "monitoring", None) is not None:
        app.monitoring.is_shutting_down = _is_shutting_down
    if getattr(app, "physical_btn", None) is not None:
        app.physical_btn.on_trigger_unlock_cb = app.handle_physical_unlock_trigger
        app.physical_btn.on_trigger_unlock_and_workspace_cb = app.handle_physical_unlock_and_workspace_trigger
        app.physical_btn.on_state_change_cb = app.save_state
    if getattr(app, "power_flow", None) is not None:
        if getattr(app.power_flow, "get_user_led_prefs", None) is None:
            app.power_flow.get_user_led_prefs = lambda: (app.user_led_state, app.user_led_color)
        app.power_flow.on_workspace_start_cb = app.workspace.start_async_workspace_setup
        app.power_flow.on_game_start_cb = app.workspace.start_async_game_setup
        if getattr(app.power_flow, "on_workspace_timeout_cb", None) is None:
            app.power_flow.on_workspace_timeout_cb = lambda: app.workspace_cancel_event.set()
