#!/usr/bin/env python3
"""
MQTT Event Dispatcher and Message Handler for PC Control Bot.
Processes incoming telemetry, screenshot frames, action ACKs, and hardware events.
"""

import hashlib
import html
import json
import logging
import os
import threading
import time
from datetime import datetime

from .antigravity_ui import mask_email, tg_icon
from .bot_state import (
    capture_card_lease,
    consume_pending_activity,
    is_card_owner,
    navigate_card,
    pop_card_lease,
    send_card_guarded,
)
from .power_scheduler import (
    get_app_state_lock,
    is_pc_online_for_auto_led,
    sync_auto_led,
)
from .power_transitions import is_stale_graceful_shutdown, parse_graceful_shutdown_ts
from .telegram_delivery import get_delivery
from .tz import MOSCOW

LOG = logging.getLogger("pc-control-bot.mqtt_dispatcher")
ALLOWED_USER_ID = int(os.environ.get("TELEGRAM_ALLOWED_USER_ID") or 0)


def unpack_screenshot_payload(payload):
    """
    Unpacks binary screenshot payload sent by agent.py:
    [4 bytes big-endian header length] + [JSON header string] + [JPEG image binary data]
    """
    if not isinstance(payload, bytes) or len(payload) < 4:
        raise ValueError("Payload too short for screenshot header length")
    header_len = int.from_bytes(payload[:4], "big")
    if len(payload) < 4 + header_len:
        raise ValueError("Payload truncated inside screenshot JSON header")
    header_json = payload[4 : 4 + header_len].decode("utf-8", errors="replace")
    header_data = json.loads(header_json)
    if not isinstance(header_data, dict):
        raise ValueError("Screenshot header must be a JSON object")
    jpeg_bytes = payload[4 + header_len :]
    return header_data, jpeg_bytes


_STEP_KEYWORDS = (
    (("telegram", "ayugram"), "telegram"),
    (("music", "музыка"), "yandex_music"),
    (("dolphin",), "dolphin"),
    (("chrome",), "chrome"),
    (("happ",), "happ_vpn"),
    (("incy",), "incy_vpn"),
    (("antigravity",), "antigravity"),
    (("chatgpt", "gpt"), "chatgpt"),
    (("gta5", "gta 5"), "game_gta5"),
    (("roblox",), "game_roblox"),
    (("gtasa", "gta sa", "san andreas"), "game_gtasa"),
    (("minecraft", "tlauncher", "майн"), "game_minecraft"),
    (("warcraft", "war3", "frozen throne"), "game_warcraft3"),
)

_CODEX_DIAGNOSTIC_MESSAGES = {
    "already_running": "Codex ещё работает. Полностью закрой его и повтори проверку.",
    "busy": "Предыдущая проверка ещё выполняется. Дождись результата.",
    "window_visible": "Окно Codex появилось. Проверь, что приложение работает.",
    "process_without_window": "Процесс работает, но видимое окно за 15 секунд не появилось.",
    "process_exited": "Процесс появился, но завершился до появления окна.",
    "not_started": "Окно и процесс за 15 секунд не появились.",
    "error": "Не удалось выполнить проверку запуска.",
}

_STEALTH_EXIT_REASONS = {
    "local_hotkey": (
        "🔓 <b>Режим скрытности отключен локально</b> (хоткей <code>Win+W+1</code>)",
        "<i>Локальный выход: <code>Win+W+1</code></i>",
    ),
    "emergency_escape": (
        "🔓 <b>Режим скрытности отключен</b> (экстренный выход 5x <code>Escape</code>)",
        "<i>Экстренный выход: 5x <code>Escape</code></i>",
    ),
    "network_offline": (
        "⚠️ <b>Режим скрытности отключен по таймауту сети</b> (ПК не в сети)",
        "<i>Аварийный таймер: отсутствие связи</i>",
    ),
    "watchdog_timeout": (
        "⏱ <b>Режим скрытности отключен по таймеру</b> (watchdog)",
        "<i>Сработал таймер автоотключения</i>",
    ),
    "remote_command": (
        "🔓 <b>Режим скрытности отключен удаленно</b>",
        "<i>Команда управления</i>",
    ),
}


def resolve_workspace_step_id(step_id, app_name):
    """Resolve workspace step identifier from explicit step_id or human-readable app label."""
    if step_id or not app_name:
        return step_id
    normalized = str(app_name).lower()
    for keywords, mapped_id in _STEP_KEYWORDS:
        if any(keyword in normalized for keyword in keywords):
            return mapped_id
    return step_id


class MqttDispatcher:
    """Service routing incoming MQTT events to application components."""

    def __init__(self, app):
        self.app = app
        self._event_handlers = {
            "system_status": self._handle_status_event,
            "health_update": self._handle_status_event,
            "graceful_shutdown": self._handle_graceful_shutdown,
            "physical_input": self._handle_physical_input,
            "telemetry": self._handle_telemetry_event,
            "screenshot_image": self._handle_screenshot_image,
            "command_timeout": self._handle_command_timeout,
            "ack": self._handle_ack_event,
            "media_status": self._handle_media_status,
            "activity_response": self._handle_activity_response,
            "stealth_exit": self._handle_stealth_exit,
        }

    def on_mqtt_event_with_delivery(self, event_type, data):
        with self.app.ui.delivery.event_context():
            self.on_mqtt_event(event_type, data)

    def on_mqtt_event(self, event_type, data):
        handler = self._event_handlers.get(event_type)
        if handler is None:
            return
        target_user = getattr(self.app, "allowed_user_id", ALLOWED_USER_ID)
        handler(event_type, data, target_user)

    def _handle_status_event(self, event_type, data, target_user):
        app = self.app
        session = data.get("session") or data.get("system_session")
        if session == "unlocked":
            session = app.mqtt.system_session
        LOG.info("on_mqtt_event %s: system_session=%s (system_status=%s)", event_type, session, data.get("system_status"))
        app.power_flow.on_system_session_update(session, target_user)
        if app.scheduler.check_shutdown_confirmation(time.time()):
            app.scheduler.notify_shutdown_confirmed(target_user)

        sys_status = data.get("system_status") or app.mqtt.system_status
        desk_status = data.get("desktop_status") or app.mqtt.desktop_status
        esp_status = data.get("esp_status") or getattr(app.mqtt, "esp_status", "unknown")
        esp_pbtn_locked = data.get("esp_pbtn_locked")
        pbtn = getattr(app, "physical_btn", None)
        if pbtn is not None and esp_status == "online" and isinstance(esp_pbtn_locked, bool):
            with pbtn._lock:
                lock_changed = getattr(pbtn, "esp_locked", False) != esp_pbtn_locked
                if lock_changed:
                    pbtn.esp_locked = esp_pbtn_locked
            if lock_changed and hasattr(app, "save_state"):
                app.save_state()
        pc_online, _ = is_pc_online_for_auto_led(app, sys_status, desk_status, session)

        with get_app_state_lock(app):
            prev_esp_status = getattr(app, "last_esp_status", None)
            app.last_esp_status = esp_status

        esp_just_reconnected = prev_esp_status is not None and prev_esp_status != "online" and esp_status == "online"
        if esp_just_reconnected:
            LOG.info("Auto-LED: ESP reconnected (status=%s, prev=%s, pc_online=%s)", esp_status, prev_esp_status, pc_online)

        sync_auto_led(
            app,
            pc_online,
            esp_just_reconnected=esp_just_reconnected,
            source="Auto-LED",
            detail=f"sys={sys_status}, desk={desk_status}, sess={session}",
        )

    def _handle_graceful_shutdown(self, _event_type, data, _target_user):
        app = self.app
        if isinstance(data, dict) and bool(data.get("_retained")):
            LOG.debug("Ignoring retained graceful_shutdown event: %s", data)
            return

        event_ts = data.get("ts") if isinstance(data, dict) else None
        LOG.info("Graceful shutdown event received from Windows: %s", data)
        pf = getattr(app, "power_flow", None)
        if pf is not None and hasattr(pf, "on_graceful_shutdown"):
            if not pf.on_graceful_shutdown(event_ts=event_ts, is_retained=False):
                return
        elif pf is not None and hasattr(pf, "reset_flow"):
            pf.reset_flow()

        parsed_ts = parse_graceful_shutdown_ts(event_ts)
        pending_started_at = getattr(app, "pending_shutdown_started_at", None)
        started_val = (
            float(pending_started_at)
            if isinstance(pending_started_at, (int, float)) and not isinstance(pending_started_at, bool)
            else 0.0
        )
        if not is_stale_graceful_shutdown(parsed_ts, started_val):
            app.scheduler.clear_pending_shutdown()

        sync_auto_led(app, False, force_off=True, source="Auto-LED", detail="graceful_shutdown")

    def _handle_physical_input(self, _event_type, data, target_user):
        self.app.physical_btn.handle_event(data, target_user)

    def _handle_telemetry_event(self, _event_type, data, _target_user):
        app = self.app
        prev_telemetry = getattr(app.monitoring, "latest_telemetry", None)
        prev_stealth = bool(prev_telemetry.get("stealth_mode")) if isinstance(prev_telemetry, dict) else False
        prev_received_at = getattr(app.monitoring, "latest_received_at", 0.0)
        has_desktop_stealth = (
            isinstance(data, dict)
            and data.get("agent_mode", "desktop") == "desktop"
            and "stealth_mode" in data
        )
        alerts = app.monitoring.process_telemetry(data)
        for alert_text in alerts:
            app.ui.send_message(app.allowed_user_id, alert_text)
        cur_telemetry = getattr(app.monitoring, "latest_telemetry", None)
        cur_received_at = getattr(app.monitoring, "latest_received_at", 0.0)
        was_retained_ignored = (
            isinstance(data, dict)
            and bool(data.get("_retained"))
            and cur_telemetry is prev_telemetry
            and cur_received_at == prev_received_at
        )
        if has_desktop_stealth and not was_retained_ignored:
            new_stealth = bool(data.get("stealth_mode"))
            if prev_stealth and not new_stealth and getattr(app, "active_stealth_card", None):
                if time.time() - getattr(app, "last_stealth_exit_ts", 0.0) > 5.0:
                    self.on_stealth_exit({"reason": "telemetry_diff"})
        now = time.time()
        if app.scheduler.is_user_in_telegram_on_pc() and (now - getattr(app, "last_dashboard_auto_refresh", 0.0) >= 10.0):
            app.scheduler.check_dashboard_auto_refresh(now)

    def _handle_screenshot_image(self, _event_type, data, target_user):
        app = self.app
        try:
            header_data, jpeg_bytes = unpack_screenshot_payload(data)
            cmd_id = header_data.get("id")
            with get_app_state_lock(app):
                pending = getattr(app, "pending_screenshots", {}).pop(cmd_id, None)
            if pending is None and cmd_id == getattr(app, "pending_screenshot_cmd_id", None):
                pending = {"chat_id": target_user, "requested_at": time.time()}
            if pending is None:
                LOG.info("Ignored unsolicited or expired screenshot with id %s", cmd_id)
                return
            if header_data.get("format") != "jpeg" or not jpeg_bytes.startswith(b"\xff\xd8"):
                raise ValueError("Screenshot payload is not a JPEG image")
            if not jpeg_bytes.endswith(b"\xff\xd9"):
                raise ValueError("Screenshot JPEG is truncated")
            LOG.info("Parsed screenshot JPEG (%d bytes, %dx%d)", len(jpeg_bytes), header_data.get("width", 0), header_data.get("height", 0))
            captured_at = datetime.now(MOSCOW).strftime("%d.%m.%Y %H:%M:%S")
            target_chat_id = pending["chat_id"]

            def _send_photo_worker(cid, img_bytes, cap):
                try:
                    sent = app.ui.send_photo(cid, img_bytes, caption=cap, filename="pc-screenshot.jpg")
                    if not sent:
                        app.ui.send_message(cid, "❌ Telegram не принял изображение. Попробуй ещё раз.")
                except Exception:
                    LOG.exception("Failed to send screenshot photo to chat %s", cid)
                    app.ui.send_message(cid, "❌ Сбой при отправке изображения в Telegram.")

            caption = f"<b>🖼️ Скриншот экрана ПК</b>\n{captured_at} МСК"
            executor = getattr(app, "_executor", getattr(app, "executor", None))
            if executor:
                executor.submit(_send_photo_worker, target_chat_id, jpeg_bytes, caption)
            else:
                threading.Thread(target=_send_photo_worker, args=(target_chat_id, jpeg_bytes, caption), daemon=True).start()
        except Exception:
            LOG.exception("Failed to unpack screenshot binary payload")
            app.ui.send_message(target_user, "❌ Ошибка парсинга скриншота от desktop-агента.")

    def _notify_timed_out_ag_and_force_off(self, pending_ag, pending_fo, target_user, *, ag_lease=None):
        app = self.app
        if pending_ag:
            if isinstance(pending_ag, (tuple, list)):
                ag_chat_id = pending_ag[0] if len(pending_ag) > 0 and pending_ag[0] else target_user
                ag_msg_id = pending_ag[1] if len(pending_ag) > 1 else None
            else:
                ag_chat_id, ag_msg_id = target_user, None
            send_card_guarded(
                app,
                ag_chat_id,
                f"{tg_icon('clock')} <b>Таймаут запроса к Antigravity.</b>\nDesktop-агент не ответил вовремя.",
                lease=ag_lease,
                lock=get_app_state_lock(app),
                message_id=ag_msg_id,
            )

        if pending_fo and isinstance(pending_fo, dict):
            fo_chat = pending_fo.get("chat_id") or target_user
            fo_msg = pending_fo.get("message_id")
            app.ui.send_message(
                fo_chat,
                "<b>⏱ Таймаут аварийного выключения</b>\n\nESP8266 не подтвердил команду. Питание ПК могло остаться включённым.",
                reply_markup={"inline_keyboard": [app.ui.back_button("power_menu")]},
                message_id=fo_msg,
            )

    def _handle_command_timeout(self, _event_type, data, target_user):
        app = self.app
        cmd_id = data.get("id")
        if data.get("action") == "diagnose_codex_launch":
            app.ui.send_message(target_user, "<b>Проверка Codex</b>\n\nАгент не ответил вовремя. Результат неизвестен.")
        with get_app_state_lock(app):
            pending_screenshot = getattr(app, "pending_screenshots", {}).pop(cmd_id, None)
            getattr(app, "pending_telemetry_cmd_ids", {}).pop(cmd_id, None)
            getattr(app, "pending_cmd_timestamps", {}).pop(cmd_id, None)
            getattr(app, "pending_cmd_deadlines", {}).pop(cmd_id, None)
            pending_ag = getattr(app, "pending_antigravity_cmd_ids", {}).pop(cmd_id, None)
            ag_lease = pop_card_lease(app, cmd_id)
            ag_timeout_allowed = (ag_lease is None) or is_card_owner(app, ag_lease)
            pending_fo = getattr(app, "pending_force_off", {}).pop(cmd_id, None)
            pending_console = app.pending_console_cmds.pop(cmd_id, None) if hasattr(app, "pending_console_cmds") else None

        if pending_screenshot:
            app.ui.send_message(pending_screenshot["chat_id"], "❌ Desktop-агент не прислал скриншот за 35 секунд.")
        self._notify_timed_out_ag_and_force_off(
            pending_ag if ag_timeout_allowed else None,
            pending_fo,
            target_user,
            ag_lease=ag_lease,
        )

        pending_shutdown = getattr(app, "pending_shutdown_cmd_id", None)
        if cmd_id and pending_shutdown and cmd_id == pending_shutdown:
            app.ui.send_message(
                target_user,
                "<b>❌ Выключение не подтверждено.</b>\n\nСистемный агент не ответил. ПК мог остаться включённым.",
                reply_markup=app._power_menu_markup(),
            )
            app.scheduler.clear_pending_shutdown()

        if hasattr(app.power_flow, "handle_unlock_timeout"):
            app.power_flow.handle_unlock_timeout(cmd_id, target_user)
        elif getattr(app.power_flow, "pending_unlock_command_id", None) and cmd_id == app.power_flow.pending_unlock_command_id:
            app.power_flow.pending_unlock_command_id = None
            app.power_flow.on_unlock_failed(app.power_flow.chat_id or target_user, "Таймаут ожидания ответа от агента при разблокировке.")

        if hasattr(app.physical_btn, "handle_command_timeout"):
            app.physical_btn.handle_command_timeout(cmd_id, target_user)
        elif getattr(app.physical_btn, "pending_command_id", None) and cmd_id == app.physical_btn.pending_command_id:
            app.physical_btn.pending_command_id = None
            app.ui.send_message(target_user, "❌ Таймаут ожидания ответа от ESP.")

        if pending_console:
            safe_c = html.escape(pending_console["command"])
            app.ui.send_message(
                pending_console["chat_id"],
                f"⏱ <b>Таймаут выполнения команды:</b> <code>{safe_c}</code>\n\n"
                f"Агент <b>{pending_console['target'].upper()}</b> не ответил за отведённое время.",
            )

    def _handle_ack_event(self, _event_type, data, target_user):
        app = self.app
        LOG.debug("MQTT ACK received: %s", data)
        cmd_id = data.get("id")
        result = data.get("result")
        if result == "duplicate_ignored":
            LOG.debug("Ignoring duplicate_ignored ACK for cmd_id=%s while original execution completes", cmd_id)
            return

        app.power_flow.handle_ack(data)
        app.physical_btn.handle_ack(data, target_user, app.save_state)

        raw_ack_data = data.get("data")
        ack_data = raw_ack_data if isinstance(raw_ack_data, dict) else {}

        if ack_data.get("codex_diagnostic") is True:
            self._handle_codex_diagnostic_ack(ack_data, target_user)

        self._handle_console_ack(cmd_id, data)
        self._handle_force_off_ack(cmd_id, result, target_user)
        self._handle_shutdown_ack(cmd_id, result, target_user, ack_data=ack_data)
        self._handle_workspace_ack(cmd_id, result, ack_data)

        pending_min = getattr(app, "pending_minimize_cmd_id", None)
        if pending_min and cmd_id == pending_min:
            LOG.info("minimize_all ACK received: result=%s", result)
            app.minimize_ack_result = result
            app.minimize_ack_event.set()

        if result != "progress":
            self._handle_telemetry_ack(cmd_id, result, ack_data, target_user)
            self._handle_antigravity_ack(cmd_id, result, ack_data)

    def _handle_codex_diagnostic_ack(self, ack_data, target_user):
        variant = html.escape(str(ack_data.get("variant", "?")))
        state = ack_data.get("state")
        detail = _CODEX_DIAGNOSTIC_MESSAGES.get(state, "Неизвестный результат.")
        code = ack_data.get("exit_code")
        if code is not None:
            detail += f"\nКод процесса запуска: <code>{html.escape(str(code))}</code>."
        if state == "error" and ack_data.get("error"):
            detail += f"\n<code>{html.escape(str(ack_data['error']))}</code>"
        self.app.ui.send_message(target_user, f"<b>Codex · вариант {variant}</b>\n\n{detail}")

    def _handle_console_ack(self, cmd_id, data):
        app = self.app
        pending_cmd = None
        with get_app_state_lock(app):
            if hasattr(app, "pending_console_cmds"):
                pending_cmd = app.pending_console_cmds.pop(cmd_id, None)
            if not pending_cmd:
                is_console_ack = (
                    (cmd_id and cmd_id.startswith("console-"))
                    or (isinstance(data, dict) and data.get("action") in ("cmd", "powershell", "execute_command"))
                )
                if is_console_ack:
                    if not hasattr(app, "early_console_acks"):
                        app.early_console_acks = {}
                    while len(app.early_console_acks) >= 100:
                        app.early_console_acks.pop(next(iter(app.early_console_acks)), None)
                    app.early_console_acks[cmd_id] = data
        if not pending_cmd:
            return
        delivery = get_delivery(app.ui)
        if delivery is not None:
            delivery.submit(pending_cmd["chat_id"], lambda: app.console.handle_console_ack(pending_cmd, data))
        else:
            app.console.handle_console_ack(pending_cmd, data)

    def _handle_shutdown_ack(self, cmd_id, result, target_user, ack_data=None):
        app = self.app
        pending_shutdown = getattr(app, "pending_shutdown_cmd_id", None)
        if not (cmd_id and pending_shutdown and cmd_id == pending_shutdown):
            return
        if result == "executed":
            app.shutdown_acknowledged = True
            app.save_state()
            app.ui.send_message(
                target_user,
                "<b>✅ Windows приняла команду выключения.</b>\n\nОжидаю подтверждение, что ПК действительно перешёл в offline…",
            )
        elif result not in {"progress", "duplicate_ignored"}:
            detail = ""
            if isinstance(ack_data, dict):
                err = ack_data.get("error")
                code = ack_data.get("exit_code")
                if err:
                    detail = f"\nПричина: <code>{html.escape(str(err)[:300])}</code>"
                elif code is not None:
                    detail = f"\nКод завершения: <code>{html.escape(str(code))}</code>"
            app.ui.send_message(
                target_user,
                f"<b>❌ Выключение отклонено.</b>\n\nОтвет агента: <code>{html.escape(str(result))}</code>{detail}",
                reply_markup=app._power_menu_markup(),
            )
            app.scheduler.clear_pending_shutdown()

    def _wake_vpn_waiters(self):
        for attr in ("vpn_ready_event", "happ_ready_event"):
            event = getattr(self.app, attr, None)
            if event:
                event.set()

    def _handle_workspace_ack(self, cmd_id, result, ack_data):
        app = self.app
        active_ws_cmd = getattr(app, "active_workspace_cmd_id", None)
        if not (active_ws_cmd and cmd_id == active_ws_cmd):
            return

        if result == "progress":
            step_id = resolve_workspace_step_id(ack_data.get("step_id"), ack_data.get("app"))
            state_val = ack_data.get("state")
            if not step_id:
                return
            if state_val in {"verified", "already_running_verified", "ready", "vpn_connected"}:
                app.app_statuses[step_id] = "✅"
                if step_id in {"happ_vpn", "incy_vpn"}:
                    self._wake_vpn_waiters()
            elif state_val == "connecting":
                app.app_statuses[step_id] = "⏳ Подключение VPN..."
            elif state_val == "starting":
                app.app_statuses[step_id] = "⏳ Запуск..."
            elif state_val == "skipped_optional":
                app.app_statuses[step_id] = "⚠️ Пропущено"
            elif state_val == "failed":
                app.app_statuses[step_id] = "❌"
                if step_id in {"happ_vpn", "incy_vpn"}:
                    self._wake_vpn_waiters()
            app.workspace.update_workspace_card_ui()
            return

        if result == "executed":
            LOG.info("Workspace setup launch_app executed ACK received.")
            app.workspace_execution_result = "executed"
        else:
            LOG.warning("Workspace setup %s ACK received: %s", result, ack_data)
            app.workspace_execution_result = result or "failed"
            self._wake_vpn_waiters()
        app.workspace_execution_data = ack_data
        app.workspace_executed_event.set()

    def _handle_telemetry_ack(self, cmd_id, result, ack_data, target_user):
        app = self.app
        with get_app_state_lock(app):
            pending_telemetry = getattr(app, "pending_telemetry_cmd_ids", {})
            target = pending_telemetry.pop(cmd_id, None)
            if target is not None:
                view_info = getattr(app, "pending_telemetry_views", {}).pop(cmd_id, None)
                lease = pop_card_lease(app, cmd_id)
                getattr(app, "pending_cmd_timestamps", {}).pop(cmd_id, None)
                if lease is not None:
                    same_screen = is_card_owner(app, lease)
                else:
                    current_view = getattr(app, "current_menu_view", None)
                    current_nav_gen = getattr(app, "_menu_nav_gen", 0)
                    active_menu_mid = getattr(app, "active_main_menu_message_id", None)
                    _req_chat_id_tmp, req_msg_id_tmp = target if isinstance(target, tuple) else (target, None)
                    if isinstance(view_info, tuple):
                        expected_nav_gen, expected_view = view_info
                    else:
                        expected_nav_gen, expected_view = view_info, None
                    same_screen = (
                        (expected_view is None or current_view == expected_view)
                        and (expected_nav_gen is None or current_nav_gen == expected_nav_gen)
                        and (active_menu_mid is None or req_msg_id_tmp is None or active_menu_mid == req_msg_id_tmp)
                    )
            else:
                lease = None
                same_screen = False
        if target is None:
            return
        req_chat_id, req_msg_id = target if isinstance(target, tuple) else (target, None)
        if result == "executed" and isinstance(ack_data, dict):
            alerts = app.monitoring.process_telemetry(ack_data)
            for alert_text in alerts:
                app.ui.send_message(target_user, alert_text)
            if same_screen:
                send_card_guarded(
                    app,
                    req_chat_id,
                    app.monitoring.dashboard_text(),
                    lease=lease,
                    lock=get_app_state_lock(app),
                    reply_markup=app.ui.monitoring_menu_markup(),
                    message_id=req_msg_id,
                )

    def _store_antigravity_id_hashes(self, ack_data):
        app = self.app
        new_hashes = {}
        for acc in (ack_data.get("accounts") or []):
            if isinstance(acc, dict) and acc.get("id"):
                raw_id = str(acc["id"])
                new_hashes[hashlib.sha256(raw_id.encode("utf-8")).hexdigest()[:16]] = raw_id
        if not new_hashes:
            return
        with get_app_state_lock(app):
            existing = getattr(app, "antigravity_id_hashes", None)
            merged = dict(existing) if isinstance(existing, dict) else {}
            merged.update(new_hashes)
            while len(merged) > 200:
                merged.pop(next(iter(merged)), None)
            app.antigravity_id_hashes = merged
        if hasattr(app, "save_state"):
            app.save_state()

    def _handle_force_off_ack(self, cmd_id, result, target_user):
        app = self.app
        if not cmd_id or result == "progress":
            return
        with get_app_state_lock(app):
            pending_fo_map = getattr(app, "pending_force_off", None)
            pending = pending_fo_map.pop(cmd_id, None) if isinstance(pending_fo_map, dict) else None
        if not pending or not isinstance(pending, dict):
            return

        fo_chat = pending.get("chat_id") or target_user
        fo_msg = pending.get("message_id")
        if result == "executed":
            if hasattr(app.mqtt, "publish_esp_action"):
                app.mqtt.publish_esp_action("LED_OFF")
            if hasattr(app, "power_flow"):
                app.power_flow.reset_flow()
            app.ui.send_message(
                fo_chat,
                "<b>⚡ Аварийное выключение принято ESP8266</b>\n\n"
                "Контроллер запустил удержание кнопки питания (5 секунд).\n"
                "Проверьте, что ПК перешёл в оффлайн.",
                reply_markup={"inline_keyboard": [app.ui.back_button("menu")]},
                message_id=fo_msg,
            )
            return

        app.ui.send_message(
            fo_chat,
            "<b>❌ Аварийное выключение отклонено ESP8266</b>\n\n"
            f"Причина: <code>{html.escape(str(result))}</code>.\n"
            "Питание ПК могло остаться включённым.",
            reply_markup={"inline_keyboard": [app.ui.back_button("power_menu")]},
            message_id=fo_msg,
        )

    @staticmethod
    def _extract_ag_error(ack_data, fallback):
        raw_err = ack_data.get("error") if isinstance(ack_data, dict) else None
        return raw_err if raw_err is not None else fallback

    def _ack_ag_list(self, req_chat_id, req_msg_id, result, ack_data, *, lease=None):
        app = self.app
        app_lock = get_app_state_lock(app)
        if result == "executed" and isinstance(ack_data, dict):
            app.latest_antigravity_data = ack_data
            self._store_antigravity_id_hashes(ack_data)
            send_card_guarded(
                app,
                req_chat_id,
                app.ui.antigravity_card_text(ack_data),
                lease=lease,
                lock=app_lock,
                reply_markup=app.ui.antigravity_card_markup(ack_data),
                message_id=req_msg_id,
            )
            return
        err = self._extract_ag_error(ack_data, "Не удалось загрузить аккаунты")
        send_card_guarded(
            app,
            req_chat_id,
            f"{tg_icon('cross')} Ошибка получения профилей Antigravity: {html.escape(str(err))}",
            lease=lease,
            lock=app_lock,
            message_id=req_msg_id,
        )

    def _render_overview_or_notice(self, req_chat_id, req_msg_id, overview, notice, *, fallback_markup=None, lease=None):
        app = self.app
        app_lock = get_app_state_lock(app)
        if isinstance(overview, dict) and isinstance(overview.get("accounts"), list):
            app.latest_antigravity_data = overview
            self._store_antigravity_id_hashes(overview)
            with app_lock:
                if lease is not None and not is_card_owner(app, lease):
                    return
                navigate_card(app, "antigravity_menu", chat_id=req_chat_id, message_id=req_msg_id)
                render_lease = (
                    capture_card_lease(app, chat_id=req_chat_id, message_id=req_msg_id, view="antigravity_menu")
                    if lease is not None
                    else None
                )
            send_card_guarded(
                app,
                req_chat_id,
                app.ui.antigravity_card_text(overview, notice=notice),
                lease=render_lease,
                lock=app_lock,
                reply_markup=app.ui.antigravity_card_markup(overview),
                message_id=req_msg_id,
            )
            return
        send_card_guarded(
            app,
            req_chat_id,
            f"{tg_icon('check')} {html.escape(notice)}",
            lease=lease,
            lock=app_lock,
            reply_markup=fallback_markup,
            message_id=req_msg_id,
        )

    def _ack_ag_switch(self, req_chat_id, req_msg_id, result, ack_data, *, lease=None):
        app = self.app
        app_lock = get_app_state_lock(app)
        if result == "executed" and isinstance(ack_data, dict):
            overview = ack_data.get("overview")
            email_mode = (overview or {}).get("settings", {}).get("email_display", "full") if isinstance(overview, dict) else "full"
            shown_email = mask_email(str(ack_data.get("email", "—")), email_mode, name=str(ack_data.get("name") or ""))
            target_label = str(ack_data.get("target_label") or "клиент")
            if ack_data.get("hot_swapped") and not ack_data.get("restarted_ide"):
                notice = f"Hot-swap {target_label} -> {shown_email} (без рестарта)"
            else:
                notice = f"Переключен {target_label} -> {shown_email}"
                if ack_data.get("restarted_ide", False):
                    notice += " (IDE перезапущена)"
            if isinstance(overview, dict) and isinstance(overview.get("accounts"), list):
                self._render_overview_or_notice(req_chat_id, req_msg_id, overview, notice, lease=lease)
                return
            send_card_guarded(
                app,
                req_chat_id,
                f"{tg_icon('check')} <b>{html.escape(notice)}</b>",
                lease=lease,
                lock=app_lock,
                message_id=req_msg_id,
            )
            refresh = getattr(app, "refresh_antigravity_menu", None)
            if refresh is not None and req_msg_id is None:
                try:
                    refresh(req_chat_id, message_id=req_msg_id)
                except Exception as exc:
                    LOG.debug("Failed refreshing Antigravity menu after switch: %s", exc)
            return
        err = self._extract_ag_error(ack_data, "Сбой при переключении")
        send_card_guarded(
            app,
            req_chat_id,
            f"{tg_icon('cross')} Ошибка смены профиля Antigravity: {html.escape(str(err))}",
            lease=lease,
            lock=app_lock,
            message_id=req_msg_id,
        )

    def _ack_ag_warmup(self, req_chat_id, req_msg_id, result, ack_data, *, lease=None):
        if isinstance(ack_data, dict):
            overview = ack_data.get("overview")
            pinged = ack_data.get("pinged") or []
            errors = ack_data.get("errors") or {}
            email_mode = (overview or {}).get("settings", {}).get("email_display", "full") if isinstance(overview, dict) else "full"
            if pinged:
                names = ", ".join(
                    mask_email(str(p.get("email") or ""), email_mode, name=str(p.get("name") or ""))
                    for p in pinged
                )
                notice = f"Пинг OK ({len(pinged)}): {names}"
                if errors:
                    notice += f" · ошибок: {len(errors)}"
            elif errors:
                first_err = next(iter(errors.values()))
                notice = f"Ошибка пинга: {first_err}"
            else:
                notice = str(ack_data.get("skipped_msg") or "Нет аккаунтов для прогрева (таймеры уже идут).")
            self._render_overview_or_notice(req_chat_id, req_msg_id, overview, notice, lease=lease)
            return
        err = self._extract_ag_error(ack_data, "Ошибка прогрева")
        send_card_guarded(
            self.app,
            req_chat_id,
            f"{tg_icon('cross')} Ошибка прогрева Antigravity: {html.escape(str(err))}",
            lease=lease,
            lock=get_app_state_lock(self.app),
            message_id=req_msg_id,
        )

    def _ack_ag_settings(self, req_chat_id, req_msg_id, result, ack_data, *, lease=None):
        app = self.app
        app_lock = get_app_state_lock(app)
        if result == "executed" and isinstance(ack_data, dict):
            overview = ack_data.get("overview")
            if isinstance(overview, dict):
                app.latest_antigravity_data = overview
                self._store_antigravity_id_hashes(overview)
                with app_lock:
                    if lease is not None and not is_card_owner(app, lease):
                        return
                    navigate_card(app, "antigravity_settings", chat_id=req_chat_id, message_id=req_msg_id)
                    render_lease = (
                        capture_card_lease(app, chat_id=req_chat_id, message_id=req_msg_id, view="antigravity_settings")
                        if lease is not None
                        else None
                    )
                key = ack_data.get("key")
                notice = f"Параметр '{key}' обновлен." if key else "Настройки обновлены."
                send_card_guarded(
                    app,
                    req_chat_id,
                    app.ui.antigravity_settings_text(overview, notice=notice),
                    lease=render_lease,
                    lock=app_lock,
                    reply_markup=app.ui.antigravity_settings_markup(overview),
                    message_id=req_msg_id,
                )
                return
        err = self._extract_ag_error(ack_data, "Не удалось обновить настройку")
        send_card_guarded(
            app,
            req_chat_id,
            f"{tg_icon('cross')} Ошибка настроек Antigravity: {html.escape(str(err))}",
            lease=lease,
            lock=app_lock,
            message_id=req_msg_id,
        )

    def _ack_ag_restart(self, req_chat_id, req_msg_id, result, ack_data, *, lease=None):
        overview = ack_data.get("overview") if isinstance(ack_data, dict) else None
        if result == "executed" and isinstance(overview, dict):
            self._render_overview_or_notice(
                req_chat_id, req_msg_id, overview, "Antigravity IDE перезапущена.", lease=lease
            )
            return
        text = (
            f"{tg_icon('refresh')} <b>Antigravity IDE перезапущена</b>"
            if result == "executed"
            else f"{tg_icon('cross')} Не удалось перезапустить IDE."
        )
        send_card_guarded(
            self.app,
            req_chat_id,
            text,
            lease=lease,
            lock=get_app_state_lock(self.app),
            message_id=req_msg_id,
        )

    def _ack_ag_export(self, req_chat_id, req_msg_id, result, ack_data, *, lease=None):
        app_lock = get_app_state_lock(self.app)
        if result == "executed" and isinstance(ack_data, dict):
            cnt = ack_data.get("accounts_count", 0)
            path = html.escape(str(ack_data.get("export_path") or ""))
            send_card_guarded(
                self.app,
                req_chat_id,
                f"<b>Экспорт сохранён локально на ПК.</b>\nАккаунтов: {cnt}\nФайл: <code>{path}</code>",
                lease=lease,
                lock=app_lock,
                message_id=req_msg_id,
            )
            return
        error = html.escape(str(self._extract_ag_error(ack_data, result or "Неизвестная ошибка")))
        send_card_guarded(
            self.app,
            req_chat_id,
            f"Не удалось сохранить экспорт: <code>{error}</code>",
            lease=lease,
            lock=app_lock,
            message_id=req_msg_id,
        )

    def _ack_ag_heal(self, req_chat_id, req_msg_id, result, ack_data, *, lease=None):
        app = self.app
        app_lock = get_app_state_lock(app)
        back_markup = None
        if req_msg_id and hasattr(app.ui, "back_button"):
            back_target = "apps_menu" if getattr(app, "current_menu_view", None) == "apps_menu" else "antigravity_menu"
            back_markup = {"inline_keyboard": [app.ui.back_button(back_target)]}
        if result == "executed" and isinstance(ack_data, dict):
            srv = html.escape(str(ack_data.get("server", "—")))
            lat = ack_data.get("latency", 0)
            lat_str = f" ({lat}ms)" if lat else ""
            msg = (
                f"{tg_icon('wifi')} <b>Antigravity &amp; VPN успешно восстановлены!</b>\n"
                f" ├ Сервер INCY: <b>{srv}</b>{lat_str}\n"
                f" ├ Google HTTPS: <b>Доступен</b>\n"
                f" └ Antigravity IDE: <b>Перезапущена</b>"
            )
            send_card_guarded(
                app,
                req_chat_id,
                msg,
                lease=lease,
                lock=app_lock,
                reply_markup=back_markup,
                message_id=req_msg_id,
            )
            return
        err = self._extract_ag_error(ack_data, "Не удалось восстановить доступ к Google через VPN")
        send_card_guarded(
            app,
            req_chat_id,
            f"{tg_icon('cross')} Ошибка лечения Antigravity: {html.escape(str(err))}",
            lease=lease,
            lock=app_lock,
            reply_markup=back_markup,
            message_id=req_msg_id,
        )

    def _cache_overview_from_stale_ag_ack(self, action_kind, result, ack_data):
        if result != "executed" or not isinstance(ack_data, dict):
            return
        overview = ack_data if action_kind == "list" else ack_data.get("overview")
        if isinstance(overview, dict) and (isinstance(overview.get("accounts"), list) or isinstance(overview.get("settings"), dict)):
            self.app.latest_antigravity_data = overview
            self._store_antigravity_id_hashes(overview)

    def _handle_antigravity_ack(self, cmd_id, result, ack_data):
        app = self.app
        with get_app_state_lock(app):
            pending_ag = getattr(app, "pending_antigravity_cmd_ids", {})
            target = pending_ag.pop(cmd_id, None)
            if target is not None:
                lease = pop_card_lease(app, cmd_id)
                owns_card = (lease is None) or is_card_owner(app, lease)
                getattr(app, "pending_cmd_timestamps", {}).pop(cmd_id, None)
                getattr(app, "pending_cmd_deadlines", {}).pop(cmd_id, None)
            else:
                lease = None
                owns_card = False
        if target is None:
            return
        req_chat_id, req_msg_id, action_kind = target
        if not owns_card:
            LOG.debug("Skipping stale Antigravity ACK UI render for cmd_id=%s (%s)", cmd_id, action_kind)
            self._cache_overview_from_stale_ag_ack(action_kind, result, ack_data)
            return
        ag_handlers = {
            "list": self._ack_ag_list,
            "switch": self._ack_ag_switch,
            "warmup": self._ack_ag_warmup,
            "settings": self._ack_ag_settings,
            "restart": self._ack_ag_restart,
            "export": self._ack_ag_export,
            "heal": self._ack_ag_heal,
            "fix": self._ack_ag_heal,
        }
        handler = ag_handlers.get(action_kind)
        if handler is not None:
            handler(req_chat_id, req_msg_id, result, ack_data, lease=lease)

    def _handle_media_status(self, _event_type, data, _target_user):
        app = self.app
        app.latest_media_state = data
        app.player.handle_media_status_event(data)
        app.player.update_dashboard_on_media(data)

    def _handle_activity_response(self, _event_type, data, _target_user):
        self.handle_activity_response_event(data)

    def _handle_stealth_exit(self, _event_type, data, _target_user):
        self.on_stealth_exit(data)

    def on_stealth_exit(self, data=None):
        """
        Handles local stealth mode exit event (triggered via hotkey Win+W+1, 5x Esc, or watchdog).
        Updates telemetry cache, updates the stale card's button from 'Выйти' to 'Включить',
        and sends a push notification to Telegram.
        """
        app = self.app
        LOG.info("Handling stealth_exit event: %s", data)
        app.last_stealth_exit_ts = time.time()
        if app.monitoring.latest_telemetry:
            app.monitoring.latest_telemetry["stealth_mode"] = False

        card = getattr(app, "active_stealth_card", None)
        app.active_stealth_card = None

        reason = (data or {}).get("reason", "local_hotkey")
        if reason in _STEALTH_EXIT_REASONS:
            alert_header, footer_reason = _STEALTH_EXIT_REASONS[reason]
        else:
            alert_header = "🔓 <b>Режим скрытности отключен</b>"
            footer_reason = f"<i>Причина: <code>{html.escape(str(reason))}</code></i>"

        if card and isinstance(card, (tuple, list)) and len(card) == 2:
            chat_id, msg_id = card
            try:
                app.ui.send_message(
                    chat_id,
                    "<b>🔓 Режим скрытности отключен</b>\n\n"
                    "• Дисплеи разбужены\n"
                    "• Поглощение ввода снято\n"
                    "• Звук восстановлен\n\n"
                    f"{footer_reason}",
                    reply_markup=app.ui.stealth_menu_markup(active=False),
                    message_id=msg_id,
                )
            except Exception as err:
                LOG.warning("Failed editing active stealth card %s: %s", msg_id, err)

            try:
                app.ui.send_message(app.allowed_user_id, alert_header)
            except Exception as err:
                LOG.warning("Failed sending stealth exit alert: %s", err)
            return

        try:
            app.ui.send_message(
                app.allowed_user_id,
                f"{alert_header}\n\n"
                "• Дисплеи разбужены\n"
                "• Ввод мыши и клавиатуры восстановлен\n"
                "• Звук восстановлен",
                reply_markup=app.ui.stealth_menu_markup(active=False),
            )
        except Exception as err:
            LOG.warning("Failed sending stealth exit notification: %s", err)

    def handle_activity_response_event(self, data):
        if not isinstance(data, dict):
            return
        app = self.app
        req = data.get("req")
        if not isinstance(req, dict):
            req = {}
        raw_req_id = req.get("id")
        resp_req_id = str(raw_req_id).strip() if raw_req_id is not None else ""

        with get_app_state_lock(app):
            entry = consume_pending_activity(app, resp_req_id)
            lease = pop_card_lease(app, entry.req_id) if (entry is not None and entry.req_id) else None
            if entry is None or (lease is not None and not is_card_owner(app, lease)):
                return
        chat_id = entry.chat_id
        msg_id = entry.msg_id

        date_str = str(req.get("val") or datetime.now(MOSCOW).strftime("%Y-%m-%d"))
        app_lock = get_app_state_lock(app)
        error = data.get("error")
        if error:
            safe_date = html.escape(date_str)
            safe_err = html.escape(str(error)[:200])
            markup = {
                "inline_keyboard": [
                    [{"text": "Повторить", "style": "primary", "callback_data": "menu_activity"}],
                    app.ui.back_button("menu"),
                ]
            }
            send_card_guarded(
                app,
                chat_id,
                f"❌ <b>Не удалось получить статистику за {safe_date}</b>\n\n<code>{safe_err}</code>",
                lease=lease,
                lock=app_lock,
                reply_markup=markup,
                message_id=msg_id,
            )
            return

        result = data.get("result", [])
        text = app.ui.activity_card_text(result, date_str)
        markup = {"inline_keyboard": [app.ui.back_button("menu")]}
        send_card_guarded(
            app,
            chat_id,
            text,
            lease=lease,
            lock=app_lock,
            reply_markup=markup,
            message_id=msg_id,
        )
