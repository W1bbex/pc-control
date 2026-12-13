#!/usr/bin/env python3
"""
MQTT Event Dispatcher and Message Handler for PC Control Bot.
Processes incoming telemetry, screenshot frames, action ACKs, and hardware events.
"""

import hashlib
import html
import json
import logging
import math
import os
import threading
import time
from datetime import datetime

from .power_scheduler import (
    get_app_state_lock,
    is_pc_online_for_auto_led,
    sync_auto_led,
)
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
        is_retained = isinstance(data, dict) and bool(data.get("_retained"))
        if is_retained:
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

        clear_pending = True
        parsed_ts = None
        if event_ts is not None and not isinstance(event_ts, bool):
            try:
                val = float(event_ts)
                if math.isfinite(val):
                    parsed_ts = val
            except (ValueError, TypeError):
                parsed_ts = None
        pending_started_at = getattr(app, "pending_shutdown_started_at", None)
        if (
            parsed_ts is not None
            and parsed_ts > 0.0
            and isinstance(pending_started_at, (int, float))
            and not isinstance(pending_started_at, bool)
            and (parsed_ts + 5.0) < float(pending_started_at)
        ):
            clear_pending = False
        if clear_pending:
            app.scheduler.clear_pending_shutdown()

        sync_auto_led(
            app,
            False,
            force_off=True,
            source="Auto-LED",
            detail="graceful_shutdown",
        )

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
                pending_screenshots = getattr(app, "pending_screenshots", {})
                pending = pending_screenshots.pop(cmd_id, None)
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

    def _handle_command_timeout(self, _event_type, data, target_user):
        app = self.app
        cmd_id = data.get("id")
        if data.get("action") == "diagnose_codex_launch":
            app.ui.send_message(target_user, "<b>Проверка Codex</b>\n\nАгент не ответил вовремя. Результат неизвестен.")
        with get_app_state_lock(app):
            pending = getattr(app, "pending_screenshots", {}).pop(cmd_id, None)
            getattr(app, "pending_telemetry_cmd_ids", {}).pop(cmd_id, None)
            getattr(app, "pending_cmd_timestamps", {}).pop(cmd_id, None)
            getattr(app, "pending_cmd_deadlines", {}).pop(cmd_id, None)
            pending_ag = getattr(app, "pending_antigravity_cmd_ids", {}).pop(cmd_id, None)
            pending_fo = getattr(app, "pending_force_off", {}).pop(cmd_id, None)
        if pending:
            app.ui.send_message(pending["chat_id"], "❌ Desktop-агент не прислал скриншот за 35 секунд.")
        if pending_ag:
            if isinstance(pending_ag, (tuple, list)):
                ag_chat_id = pending_ag[0] if len(pending_ag) > 0 and pending_ag[0] else target_user
                ag_msg_id = pending_ag[1] if len(pending_ag) > 1 else None
            else:
                ag_chat_id, ag_msg_id = target_user, None
            app.ui.send_message(
                ag_chat_id,
                "⏱ <b>Таймаут запроса к Antigravity.</b>\nDesktop-агент не ответил вовремя.",
                message_id=ag_msg_id,
            )

        if pending_fo and isinstance(pending_fo, dict):
            fo_chat = pending_fo.get("chat_id") or target_user
            fo_msg = pending_fo.get("message_id")
            app.ui.send_message(
                fo_chat,
                "<b>⏱ Таймаут аварийного выключения</b>\n\n"
                "ESP8266 не подтвердил команду. Питание ПК могло остаться включённым.",
                reply_markup={"inline_keyboard": [app.ui.back_button("power_menu")]},
                message_id=fo_msg,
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

        pending_cmd = None
        if hasattr(app, "pending_console_cmds"):
            with get_app_state_lock(app):
                pending_cmd = app.pending_console_cmds.pop(cmd_id, None)
        if pending_cmd:
            safe_c = html.escape(pending_cmd["command"])
            app.ui.send_message(
                pending_cmd["chat_id"],
                f"⏱ <b>Таймаут выполнения команды:</b> <code>{safe_c}</code>\n\n"
                f"Агент <b>{pending_cmd['target'].upper()}</b> не ответил за отведённое время.",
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
            elif state_val == "failed":
                app.app_statuses[step_id] = "❌"
                if step_id in {"happ_vpn", "incy_vpn"}:
                    self._wake_vpn_waiters()
            app.workspace.update_workspace_card_ui()
        elif result == "executed":
            LOG.info("Workspace setup launch_app executed ACK received.")
            app.workspace_execution_result = "executed"
            app.workspace_execution_data = ack_data
            app.workspace_executed_event.set()
        else:
            LOG.warning("Workspace setup %s ACK received: %s", result, ack_data)
            app.workspace_execution_result = result or "failed"
            app.workspace_execution_data = ack_data
            app.workspace_executed_event.set()
            self._wake_vpn_waiters()

    def _handle_telemetry_ack(self, cmd_id, result, ack_data, target_user):
        app = self.app
        with get_app_state_lock(app):
            pending_telemetry = getattr(app, "pending_telemetry_cmd_ids", {})
            target = pending_telemetry.pop(cmd_id, None)
            if target is not None:
                getattr(app, "pending_cmd_timestamps", {}).pop(cmd_id, None)
        if target is None:
            return
        if isinstance(target, tuple):
            req_chat_id, req_msg_id = target
        else:
            req_chat_id, req_msg_id = target, None
        if result == "executed" and isinstance(ack_data, dict):
            alerts = app.monitoring.process_telemetry(ack_data)
            for alert_text in alerts:
                app.ui.send_message(target_user, alert_text)
            app.ui.send_message(
                req_chat_id,
                app.monitoring.dashboard_text(),
                reply_markup=app.ui.monitoring_menu_markup(),
                message_id=req_msg_id,
            )

    def _store_antigravity_id_hashes(self, ack_data):
        app = self.app
        new_hashes = {}
        for acc in (ack_data.get("accounts") or []):
            if isinstance(acc, dict) and acc.get("id"):
                raw_id = str(acc["id"])
                short_hash = hashlib.sha256(raw_id.encode("utf-8")).hexdigest()[:16]
                new_hashes[short_hash] = raw_id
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

    def _handle_antigravity_ack(self, cmd_id, result, ack_data):
        app = self.app
        with get_app_state_lock(app):
            pending_ag = getattr(app, "pending_antigravity_cmd_ids", {})
            target = pending_ag.pop(cmd_id, None)
            if target is not None:
                getattr(app, "pending_cmd_timestamps", {}).pop(cmd_id, None)
                getattr(app, "pending_cmd_deadlines", {}).pop(cmd_id, None)
        if target is None:
            return
        req_chat_id, req_msg_id, action_kind = target

        def _extract_error(fallback):
            raw_err = ack_data.get("error") if isinstance(ack_data, dict) else None
            return raw_err if raw_err is not None else fallback

        if action_kind == "list":
            if result == "executed" and isinstance(ack_data, dict):
                app.latest_antigravity_data = ack_data
                self._store_antigravity_id_hashes(ack_data)
                app.ui.send_message(
                    req_chat_id,
                    app.ui.antigravity_card_text(ack_data),
                    reply_markup=app.ui.antigravity_card_markup(ack_data),
                    message_id=req_msg_id,
                )
            else:
                err = _extract_error("Не удалось загрузить аккаунты")
                app.ui.send_message(req_chat_id, f"❌ Ошибка получения профилей Antigravity: {html.escape(str(err))}", message_id=req_msg_id)
        elif action_kind == "switch":
            if result == "executed" and isinstance(ack_data, dict):
                switched_email = html.escape(str(ack_data.get("email", "—")))
                restarted = ack_data.get("restarted_ide", False)
                msg = f"✅ Профиль Antigravity переключен на <b>{switched_email}</b>!"
                if restarted:
                    msg += "\n🖥️ <i>IDE Antigravity успешно перезапущена с новым токеном.</i>"
                app.ui.send_message(req_chat_id, msg)
                refresh = getattr(app, "refresh_antigravity_menu", None)
                if refresh is not None:
                    try:
                        refresh(req_chat_id, message_id=req_msg_id)
                    except Exception:
                        pass
            else:
                err = _extract_error("Сбой при переключении")
                app.ui.send_message(req_chat_id, f"❌ Ошибка смены профиля Antigravity: {html.escape(str(err))}")
        elif action_kind == "restart":
            if result == "executed":
                app.ui.send_message(req_chat_id, "🔄 <b>Antigravity IDE перезапущена</b>", message_id=req_msg_id)
            else:
                app.ui.send_message(req_chat_id, "❌ Не удалось перезапустить IDE.", message_id=req_msg_id)
        elif action_kind == "export":
            if result == "executed" and isinstance(ack_data, dict):
                cnt = ack_data.get("accounts_count", 0)
                path = html.escape(str(ack_data.get("export_path") or ""))
                app.ui.send_message(
                    req_chat_id,
                    f"<b>Экспорт сохранён локально на ПК.</b>\nАккаунтов: {cnt}\nФайл: <code>{path}</code>",
                    message_id=req_msg_id,
                )
            else:
                error = html.escape(str(_extract_error(result or "Неизвестная ошибка")))
                app.ui.send_message(req_chat_id, f"Не удалось сохранить экспорт: <code>{error}</code>", message_id=req_msg_id)
        elif action_kind in ("heal", "fix"):
            back_markup = None
            if req_msg_id and hasattr(app.ui, "back_button"):
                back_target = "apps_menu" if getattr(app, "current_menu_view", None) == "apps_menu" else "antigravity_menu"
                back_markup = {"inline_keyboard": [app.ui.back_button(back_target)]}
            if result == "executed" and isinstance(ack_data, dict):
                srv = html.escape(str(ack_data.get("server", "—")))
                lat = ack_data.get("latency", 0)
                lat_str = f" ({lat}ms)" if lat else ""
                msg = (
                    f"🌐 <b>Antigravity & VPN успешно восстановлены!</b>\n"
                    f"├ Сервер INCY: <b>{srv}</b>{lat_str}\n"
                    f"├ Google HTTPS: <b>Доступен</b>\n"
                    f"└ Antigravity IDE: <b>Перезапущена</b>"
                )
                app.ui.send_message(req_chat_id, msg, reply_markup=back_markup, message_id=req_msg_id)
            else:
                err = _extract_error("Не удалось восстановить доступ к Google через VPN")
                app.ui.send_message(
                    req_chat_id,
                    f"❌ Ошибка лечения Antigravity: {html.escape(str(err))}",
                    reply_markup=back_markup,
                    message_id=req_msg_id,
                )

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
        if reason == "local_hotkey":
            alert_header = "🔓 <b>Режим скрытности отключен локально</b> (хоткей <code>Win+W+1</code>)"
            footer_reason = "<i>Локальный выход: <code>Win+W+1</code></i>"
        elif reason == "emergency_escape":
            alert_header = "🔓 <b>Режим скрытности отключен</b> (экстренный выход 5x <code>Escape</code>)"
            footer_reason = "<i>Экстренный выход: 5x <code>Escape</code></i>"
        elif reason == "network_offline":
            alert_header = "⚠️ <b>Режим скрытности отключен по таймауту сети</b> (ПК не в сети)"
            footer_reason = "<i>Аварийный таймер: отсутствие связи</i>"
        elif reason == "watchdog_timeout":
            alert_header = "⏱ <b>Режим скрытности отключен по таймеру</b> (watchdog)"
            footer_reason = "<i>Сработал таймер автоотключения</i>"
        elif reason == "remote_command":
            alert_header = "🔓 <b>Режим скрытности отключен удаленно</b>"
            footer_reason = "<i>Команда управления</i>"
        else:
            alert_header = "🔓 <b>Режим скрытности отключен</b>"
            clean_reason = html.escape(str(reason))
            footer_reason = f"<i>Причина: <code>{clean_reason}</code></i>"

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
                app.ui.send_message(
                    app.allowed_user_id,
                    alert_header,
                )
            except Exception as err:
                LOG.warning("Failed sending stealth exit alert: %s", err)
        else:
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
            chat_id = getattr(app, "pending_activity_chat_id", None)
            msg_id = getattr(app, "pending_activity_msg_id", None)
            pending_req_id = getattr(app, "pending_activity_req_id", None)
            if not chat_id:
                return
            if pending_req_id and resp_req_id and resp_req_id != str(pending_req_id).strip():
                LOG.debug(
                    "Ignoring stale activity response req_id=%s (expected %s)",
                    resp_req_id,
                    pending_req_id,
                )
                return
            app.pending_activity_chat_id = None
            app.pending_activity_msg_id = None
            app.pending_activity_requested_at = None
            app.pending_activity_req_id = None

        date_str = str(req.get("val") or datetime.now(MOSCOW).strftime("%Y-%m-%d"))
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
            app.ui.send_message(
                chat_id,
                f"❌ <b>Не удалось получить статистику за {safe_date}</b>\n\n<code>{safe_err}</code>",
                reply_markup=markup,
                message_id=msg_id,
            )
            return

        result = data.get("result", [])
        text = app.ui.activity_card_text(result, date_str)
        markup = {"inline_keyboard": [app.ui.back_button("menu")]}
        app.ui.send_message(chat_id, text, reply_markup=markup, message_id=msg_id)
