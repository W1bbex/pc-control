#!/usr/bin/env python3
"""
MQTT Event Dispatcher and Message Handler for PC Control Bot.
Processes incoming telemetry, screenshot frames, action ACKs, and hardware events.
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime
from typing import Any

from .antigravity_ack import (
    handle_antigravity_ack,
    notify_antigravity_timeout,
    store_antigravity_id_hashes,
)
from .auto_led import is_pc_online_for_auto_led, sync_auto_led
from .bot_state import get_app_state_lock
from .card_ownership import is_card_owner, pop_card_lease, send_card_guarded
from .config import get_allowed_user_id
from .mqtt_event_helpers import (
    WORKSPACE_PROGRESS_LABELS as _WORKSPACE_PROGRESS_LABELS,
)
from .mqtt_event_helpers import (
    handle_activity_response_event as _handle_activity_response_impl,
)
from .mqtt_event_helpers import (
    handle_stealth_exit_event as _handle_stealth_exit_impl,
)
from .mqtt_event_helpers import (
    is_legacy_telemetry_screen_active as _is_legacy_telemetry_screen_active,
)
from .mqtt_event_helpers import (
    resolve_workspace_step_id,
    unpack_screenshot_payload,
)
from .mqtt_notifications import (
    format_codex_diagnostic_text,
    format_console_command_timeout_text,
    format_force_off_ack_card,
    format_force_off_timeout_card,
    format_screenshot_caption,
    format_shutdown_ack_accepted_text,
    format_shutdown_ack_rejected_text,
    format_shutdown_command_timeout_text,
)
from .power_transitions import is_stale_graceful_shutdown, parse_graceful_shutdown_ts
from .telegram_delivery import get_delivery
from .tz import MOSCOW

LOG = logging.getLogger("pc-control-bot.mqtt_dispatcher")


def __getattr__(name: str) -> Any:
    if name == "ALLOWED_USER_ID":
        return get_allowed_user_id()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


class MqttDispatcher:
    """Service routing incoming MQTT events to application components."""

    def __init__(self, app: Any) -> None:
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

    def on_mqtt_event_with_delivery(self, event_type: str, data: Any) -> None:
        with self.app.ui.delivery.event_context():
            self.on_mqtt_event(event_type, data)

    def on_mqtt_event(self, event_type: str, data: Any) -> None:
        handler = self._event_handlers.get(event_type)
        if handler is None:
            return
        override = globals().get("ALLOWED_USER_ID")
        fallback_user = override if override is not None else get_allowed_user_id()
        target_user = getattr(self.app, "allowed_user_id", fallback_user)
        handler(event_type, data, target_user)

    def _sync_esp_lock_state(self, esp_status: Any, esp_pbtn_locked: Any) -> None:
        app = self.app
        pbtn = getattr(app, "physical_btn", None)
        if pbtn is None or esp_status != "online" or not isinstance(esp_pbtn_locked, bool):
            return
        with pbtn._lock:
            lock_changed = getattr(pbtn, "esp_locked", False) != esp_pbtn_locked
            if lock_changed:
                pbtn.esp_locked = esp_pbtn_locked
        if lock_changed and hasattr(app, "save_state"):
            app.save_state()

    def _handle_status_event(self, event_type: str, data: Any, target_user: int) -> None:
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
        self._sync_esp_lock_state(esp_status, data.get("esp_pbtn_locked"))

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

    def _handle_graceful_shutdown(self, _event_type: str, data: Any, _target_user: int) -> None:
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
        pending_started_at = app.shutdown.pending_started_at
        started_val = (
            float(pending_started_at)
            if isinstance(pending_started_at, (int, float)) and not isinstance(pending_started_at, bool)
            else 0.0
        )
        if not is_stale_graceful_shutdown(parsed_ts, started_val):
            app.scheduler.clear_pending_shutdown()

        sync_auto_led(app, False, force_off=True, source="Auto-LED", detail="graceful_shutdown")

    def _handle_physical_input(self, _event_type: str, data: Any, target_user: int) -> None:
        self.app.physical_btn.handle_event(data, target_user)

    def _maybe_trigger_telemetry_stealth_exit(self, data: Any, prev_telemetry: Any, prev_received_at: float) -> None:
        app = self.app
        has_desktop_stealth = (
            isinstance(data, dict)
            and data.get("agent_mode", "desktop") == "desktop"
            and "stealth_mode" in data
        )
        if not has_desktop_stealth:
            return
        cur_telemetry = getattr(app.monitoring, "latest_telemetry", None)
        cur_received_at = getattr(app.monitoring, "latest_received_at", 0.0)
        if isinstance(data, dict) and bool(data.get("_retained")) and cur_telemetry is prev_telemetry and cur_received_at == prev_received_at:
            return
        prev_stealth = bool(prev_telemetry.get("stealth_mode")) if isinstance(prev_telemetry, dict) else False
        if prev_stealth and not bool(data.get("stealth_mode")) and getattr(app, "active_stealth_card", None):
            if time.time() - getattr(app, "last_stealth_exit_ts", 0.0) > 5.0:
                self.on_stealth_exit({"reason": "telemetry_diff"})

    def _handle_telemetry_event(self, _event_type: str, data: Any, _target_user: int) -> None:
        app = self.app
        prev_telemetry = getattr(app.monitoring, "latest_telemetry", None)
        prev_received_at = getattr(app.monitoring, "latest_received_at", 0.0)
        for alert_text in app.monitoring.process_telemetry(data):
            app.ui.send_message(app.allowed_user_id, alert_text)
        self._maybe_trigger_telemetry_stealth_exit(data, prev_telemetry, prev_received_at)
        now = time.time()
        if app.scheduler.is_user_in_telegram_on_pc() and (now - getattr(app, "last_dashboard_auto_refresh", 0.0) >= 10.0):
            app.scheduler.check_dashboard_auto_refresh(now)

    def _submit_screenshot_upload(self, target_chat_id: int, jpeg_bytes: bytes, caption: str) -> None:
        app = self.app

        def _send_photo_worker(cid: int, img_bytes: bytes, cap: str) -> None:
            try:
                if not app.ui.send_photo(cid, img_bytes, caption=cap, filename="pc-screenshot.jpg"):
                    app.ui.send_message(cid, "❌ Telegram не принял изображение. Попробуй ещё раз.")
            except Exception:
                LOG.exception("Failed to send screenshot photo to chat %s", cid)
                app.ui.send_message(cid, "❌ Сбой при отправке изображения в Telegram.")

        executor = getattr(app, "_executor", getattr(app, "executor", None))
        if executor:
            executor.submit(_send_photo_worker, target_chat_id, jpeg_bytes, caption)
        else:
            threading.Thread(target=_send_photo_worker, args=(target_chat_id, jpeg_bytes, caption), daemon=True).start()

    def _handle_screenshot_image(self, _event_type: str, data: Any, target_user: int) -> None:
        app = self.app
        try:
            header_data, jpeg_bytes = unpack_screenshot_payload(data)
            cmd_id = header_data.get("id")
            if not isinstance(cmd_id, str) or not cmd_id:
                LOG.info("Ignored unsolicited screenshot with missing or invalid id: %r", cmd_id)
                return
            with get_app_state_lock(app):
                pending = app.pending.screenshots.pop(cmd_id, None)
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
            caption = format_screenshot_caption(datetime.now(MOSCOW).strftime("%d.%m.%Y %H:%M:%S"))
            self._submit_screenshot_upload(pending["chat_id"], jpeg_bytes, caption)
        except Exception:
            LOG.exception("Failed to unpack screenshot binary payload")
            app.ui.send_message(target_user, "❌ Ошибка парсинга скриншота от desktop-агента.")

    def _notify_timed_out_ag_and_force_off(self, pending_ag: Any, pending_fo: Any, target_user: int, *, ag_lease: Any = None) -> None:
        app = self.app
        notify_antigravity_timeout(app, pending_ag, target_user, ag_lease=ag_lease)
        if pending_fo and isinstance(pending_fo, dict):
            text, markup = format_force_off_timeout_card(app.ui.templates.back_button)
            app.ui.send_message(
                pending_fo.get("chat_id") or target_user,
                text,
                reply_markup=markup,
                message_id=pending_fo.get("message_id"),
            )

    def _pop_timed_out_entries_locked(self, cmd_id: Any) -> tuple[Any, Any, Any, bool, Any, Any]:
        app = self.app
        pending_screenshot = app.pending.screenshots.pop(cmd_id, None)
        app.pending.telemetry_cmd_ids.pop(cmd_id, None)
        app.pending.telemetry_views.pop(cmd_id, None)
        app.pending.timestamps.pop(cmd_id, None)
        app.pending.deadlines.pop(cmd_id, None)
        pending_ag = app.pending.antigravity_cmd_ids.pop(cmd_id, None)
        ag_lease = pop_card_lease(app, cmd_id)
        ag_timeout_allowed = (ag_lease is None) or is_card_owner(app, ag_lease)
        pending_fo = app.pending.force_off.pop(cmd_id, None)
        pending_console = app.console_state.pending_cmds.pop(cmd_id, None)
        return pending_screenshot, pending_ag, ag_lease, ag_timeout_allowed, pending_fo, pending_console

    def _notify_subsystem_timeouts(self, cmd_id: Any, target_user: int) -> None:
        app = self.app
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

    def _handle_command_timeout(self, _event_type: str, data: Any, target_user: int) -> None:
        app = self.app
        cmd_id = data.get("id")
        if data.get("action") == "diagnose_codex_launch":
            app.ui.send_message(target_user, "<b>Проверка Codex</b>\n\nАгент не ответил вовремя. Результат неизвестен.")
        with get_app_state_lock(app):
            pending_screenshot, pending_ag, ag_lease, ag_allowed, pending_fo, pending_console = self._pop_timed_out_entries_locked(cmd_id)

        if pending_screenshot:
            app.ui.send_message(pending_screenshot["chat_id"], "❌ Desktop-агент не прислал скриншот за 35 секунд.")
        self._notify_timed_out_ag_and_force_off(pending_ag if ag_allowed else None, pending_fo, target_user, ag_lease=ag_lease)

        pending_shutdown = app.shutdown.pending_cmd_id
        if cmd_id and pending_shutdown and cmd_id == pending_shutdown:
            app.ui.send_message(target_user, format_shutdown_command_timeout_text(), reply_markup=app._power_menu_markup())
            app.scheduler.clear_pending_shutdown()

        self._notify_subsystem_timeouts(cmd_id, target_user)
        if pending_console:
            text = format_console_command_timeout_text(pending_console["command"], pending_console["target"])
            app.ui.send_message(pending_console["chat_id"], text)

    def _handle_ack_event(self, _event_type: str, data: Any, target_user: int) -> None:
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
        if pending_min and cmd_id == pending_min and result != "progress":
            LOG.info("minimize_all ACK received: result=%s", result)
            app.minimize_ack_result = result
            app.minimize_ack_event.set()

        if result != "progress":
            self._handle_telemetry_ack(cmd_id, result, ack_data, target_user)
            self._handle_antigravity_ack(cmd_id, result, ack_data)

    def _handle_codex_diagnostic_ack(self, ack_data: dict[str, Any], target_user: int) -> None:
        self.app.ui.send_message(target_user, format_codex_diagnostic_text(ack_data))

    def _handle_console_ack(self, cmd_id: Any, data: Any) -> None:
        app = self.app
        with get_app_state_lock(app):
            pending_cmd = app.console_state.pending_cmds.pop(cmd_id, None)
            if not pending_cmd:
                is_console_ack = (
                    (cmd_id and cmd_id.startswith("console-"))
                    or (isinstance(data, dict) and data.get("action") in ("cmd", "powershell", "execute_command"))
                )
                if is_console_ack:
                    while len(app.console_state.early_acks) >= 100:
                        app.console_state.early_acks.pop(next(iter(app.console_state.early_acks)), None)
                    app.console_state.early_acks[cmd_id] = data
        if not pending_cmd:
            return
        delivery = get_delivery(app.ui)
        if delivery is not None:
            delivery.submit(pending_cmd["chat_id"], lambda: app.console.handle_console_ack(pending_cmd, data))
        else:
            app.console.handle_console_ack(pending_cmd, data)

    def _handle_shutdown_ack(self, cmd_id: Any, result: Any, target_user: int, ack_data: Any = None) -> None:
        app = self.app
        pending_shutdown = app.shutdown.pending_cmd_id
        if not (cmd_id and pending_shutdown and cmd_id == pending_shutdown):
            return
        if result == "executed":
            app.shutdown.acknowledged = True
            app.save_state()
            app.ui.send_message(target_user, format_shutdown_ack_accepted_text())
        elif result not in {"progress", "duplicate_ignored"}:
            app.ui.send_message(
                target_user,
                format_shutdown_ack_rejected_text(result, ack_data),
                reply_markup=app._power_menu_markup(),
            )
            app.scheduler.clear_pending_shutdown()

    def _wake_vpn_waiters(self) -> None:
        for attr in ("vpn_ready_event", "happ_ready_event"):
            event = getattr(self.app, attr, None)
            if event:
                event.set()

    def _handle_workspace_ack(self, cmd_id: Any, result: Any, ack_data: dict[str, Any]) -> None:
        app = self.app
        active_ws_cmd = getattr(app, "active_workspace_cmd_id", None)
        if not (active_ws_cmd and cmd_id == active_ws_cmd):
            return

        if result == "progress":
            step_id = resolve_workspace_step_id(ack_data.get("step_id"), ack_data.get("app"))
            state_val = ack_data.get("state")
            if not step_id:
                return
            label = _WORKSPACE_PROGRESS_LABELS.get(str(state_val or ""))
            if label is not None:
                app.app_statuses[step_id] = label
            if step_id in {"happ_vpn", "incy_vpn"} and state_val in {
                "verified",
                "already_running_verified",
                "ready",
                "vpn_connected",
                "failed",
            }:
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

    def _handle_telemetry_ack(self, cmd_id: Any, result: Any, ack_data: Any, target_user: int) -> None:
        app = self.app
        with get_app_state_lock(app):
            target = app.pending.telemetry_cmd_ids.pop(cmd_id, None)
            if target is not None:
                view_info = app.pending.telemetry_views.pop(cmd_id, None)
                lease = pop_card_lease(app, cmd_id)
                app.pending.timestamps.pop(cmd_id, None)
                same_screen = is_card_owner(app, lease) if lease is not None else _is_legacy_telemetry_screen_active(app, target, view_info)
            else:
                lease = None
                same_screen = False
        if target is None:
            return
        req_chat_id, req_msg_id = target if isinstance(target, tuple) else (target, None)
        if result == "executed" and isinstance(ack_data, dict):
            for alert_text in app.monitoring.process_telemetry(ack_data):
                app.ui.send_message(target_user, alert_text)
            if same_screen:
                send_card_guarded(
                    app,
                    req_chat_id,
                    app.monitoring.dashboard_text(),
                    lease=lease,
                    lock=get_app_state_lock(app),
                    reply_markup=app.ui.templates.monitoring_menu_markup(),
                    message_id=req_msg_id,
                )

    def _store_antigravity_id_hashes(self, ack_data: dict[str, Any]) -> None:
        store_antigravity_id_hashes(self.app, ack_data)

    def _handle_antigravity_ack(self, cmd_id: Any, result: Any, ack_data: Any) -> None:
        handle_antigravity_ack(self.app, cmd_id, result, ack_data)

    def _handle_force_off_ack(self, cmd_id: Any, result: Any, target_user: int) -> None:
        app = self.app
        if not cmd_id or result == "progress":
            return
        with get_app_state_lock(app):
            pending = app.pending.force_off.pop(cmd_id, None)
        if not pending or not isinstance(pending, dict):
            return

        fo_chat = pending.get("chat_id") or target_user
        fo_msg = pending.get("message_id")
        if result == "executed":
            if hasattr(app.mqtt, "publish_esp_action"):
                app.mqtt.publish_esp_action("LED_OFF")
            if hasattr(app, "power_flow"):
                app.power_flow.reset_flow()
        text, markup = format_force_off_ack_card(result, app.ui.templates.back_button)
        app.ui.send_message(fo_chat, text, reply_markup=markup, message_id=fo_msg)

    def _handle_media_status(self, _event_type: str, data: Any, _target_user: int) -> None:
        app = self.app
        app.player_state.latest_media = data
        app.player.handle_media_status_event(data)
        app.player.update_dashboard_on_media(data)

    def _handle_activity_response(self, _event_type: str, data: Any, _target_user: int) -> None:
        self.handle_activity_response_event(data)

    def _handle_stealth_exit(self, _event_type: str, data: Any, _target_user: int) -> None:
        self.on_stealth_exit(data)

    def on_stealth_exit(self, data: Any = None) -> None:
        """Handle local stealth mode exit event and notify Telegram."""
        _handle_stealth_exit_impl(self.app, data)

    def handle_activity_response_event(self, data: Any) -> None:
        _handle_activity_response_impl(self.app, data)
