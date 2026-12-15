#!/usr/bin/env python3
"""
Power Scheduling and Lifecycle Watchdog Service for PC Control Bot.
Handles delayed power-off countdowns, SHUTDOWN_OBSERVED confirmation loops, auto-LED cooling watchdog, and dashboard auto-refresh.
"""

import html
import logging
import math
import os
import threading
import time
from datetime import datetime

from .power_ui import (
    get_activity_timeout_card,
    get_ag_timeout_card,
    get_shutdown_schedule_confirm_card,
    get_shutdown_timeout_card,
)
from .tz import MOSCOW

LOG = logging.getLogger("pc-control-bot.scheduler")
ALLOWED_USER_ID = int(os.environ.get("TELEGRAM_ALLOWED_USER_ID") or 0)
SCREENSHOT_TIMEOUT_SECONDS = 35
SHUTDOWN_CONFIRM_TIMEOUT_SECONDS = 120


def get_app_state_lock(app):
    """Return the app's state_lock, creating a reusable fallback lock if omitted in mocks."""
    lock = getattr(app, "state_lock", None)
    if lock is None:
        lock = getattr(app, "_fallback_state_lock", None)
        if lock is None:
            lock = threading.RLock()
            app._fallback_state_lock = lock
    return lock


def is_pc_online_for_auto_led(app, sys_status, desk_status, session):
    """Single source of truth for whether the cooler Auto-LED should stay powered."""
    pc_online = (
        sys_status == "online"
        or desk_status == "online"
        or session in ("unlocked", "locked", "login_screen")
    )
    telem_age = None
    monitoring = getattr(app, "monitoring", None)
    if monitoring is not None and hasattr(monitoring, "telemetry_age"):
        telem_age = monitoring.telemetry_age()
        if isinstance(telem_age, (int, float)) and not isinstance(telem_age, bool) and telem_age > 45.0:
            if not (sys_status == "online" and session in ("login_screen", "locked")):
                pc_online = False
    return pc_online, telem_age


_AUTO_LED_SEND_LOCK = threading.Lock()


def sync_auto_led(app, pc_online, esp_just_reconnected=False, force_off=False, source="Auto-LED", detail=""):
    """Compute target Auto-LED state and publish MQTT command sequentially under _AUTO_LED_SEND_LOCK."""
    mqtt_gw = getattr(app, "mqtt", None)
    if not mqtt_gw or not hasattr(mqtt_gw, "publish_esp_action"):
        return

    with _AUTO_LED_SEND_LOCK:
        with get_app_state_lock(app):
            user_led_pref = getattr(app, "user_led_state", "on")
            color = getattr(app, "user_led_color", None)
            current_state = getattr(app, "last_auto_led_state", None)
            desired_state = "off" if (force_off or user_led_pref == "off" or not pc_online) else "on"

            if not esp_just_reconnected and not force_off and current_state == desired_state:
                return

            epoch = getattr(app, "_auto_led_seq", 0) + 1
            app._auto_led_seq = epoch
            if desired_state == "off":
                action, value = "LED_OFF", None
            elif color:
                action, value = "LED_COLOR", color
            else:
                action, value = "LED_ON", None

        published = mqtt_gw.publish_esp_action("LED_COLOR", value=value) if action == "LED_COLOR" else mqtt_gw.publish_esp_action(action)
        if not published:
            return

        with get_app_state_lock(app):
            if getattr(app, "_auto_led_seq", epoch) == epoch:
                app.last_auto_led_state = desired_state

        suffix = f" ({detail})" if detail else ""
        LOG.info("%s: -> %s%s", source, action, suffix)


class PowerScheduler:
    """Service managing shutdown scheduling, timeouts, auto-refresh, and periodic watchdog ticks."""

    def __init__(self, app):
        self.app = app

    def check_shutdown_confirmation(self, now=None):
        app = self.app
        now = time.time() if now is None else float(now)
        if not getattr(app, "pending_shutdown_cmd_id", None):
            return False

        telem_age = app.monitoring.telemetry_age()
        app_lock = get_app_state_lock(app)
        with app_lock:
            pending_id = getattr(app, "pending_shutdown_cmd_id", None)
            p_started = getattr(app, "pending_shutdown_started_at", None)
            s_offline = getattr(app, "shutdown_offline_detected_at", None)
            ack = getattr(app, "shutdown_acknowledged", False)

        telem_absent = (
            telem_age is None
            or telem_age >= 20.0
            or (p_started is not None and app.monitoring.latest_received_at < p_started)
        )
        both_offline = (
            app.mqtt.system_status in ("offline", "stale", "unknown")
            and app.mqtt.desktop_status in ("offline", "stale", "unknown")
        )

        if not (ack and getattr(app.mqtt, "mqtt_online", False) and both_offline and telem_absent):
            with app_lock:
                if (
                    pending_id
                    and app.pending_shutdown_cmd_id == pending_id
                    and app.shutdown_offline_detected_at == s_offline
                    and s_offline is not None
                ):
                    LOG.info("Shutdown criteria broken, resetting sustain window")
                    app.shutdown_offline_detected_at = None
            return False

        if s_offline is None:
            with app_lock:
                if (
                    pending_id
                    and app.pending_shutdown_cmd_id == pending_id
                    and app.shutdown_offline_detected_at is None
                    and app.shutdown_acknowledged
                ):
                    app.shutdown_offline_detected_at = now
            LOG.info("Shutdown criteria met, starting sustain window (20s) at %s", now)
            return False

        if (now - float(s_offline)) < 20.0:
            return False

        with app_lock:
            if not pending_id or getattr(app, "pending_shutdown_cmd_id", None) != pending_id:
                return False
            if app.pending_shutdown_started_at != p_started or not app.shutdown_acknowledged:
                return False
            if app.shutdown_offline_detected_at != s_offline:
                return False
            LOG.info("Shutdown criteria sustained for >= 20s. Confirming SHUTDOWN_OBSERVED.")
            app.mqtt.health.set_shutdown_observed(ttl=3600.0, now=now)
            self._clear_pending_shutdown_locked()
        app.save_state()
        return True

    def notify_shutdown_confirmed(self, chat_id=None):
        app = self.app
        target_user = chat_id or getattr(app, "allowed_user_id", ALLOWED_USER_ID)
        try:
            app.ui.send_message(
                target_user,
                "<b>✅ ПК перестал отвечать после принятой команды выключения.</b>",
                reply_markup=app._main_menu_markup(),
            )
        except Exception as e:
            LOG.warning("Failed to send shutdown confirmation message: %s", e)

    def show_shutdown_schedule_confirmation(self, chat_id, target, message_id=None):
        app = self.app
        app.shutdown_candidate_ts = target.timestamp()
        target_text = target.astimezone(MOSCOW).strftime("%d.%m.%Y в %H:%M МСК")
        text, markup = get_shutdown_schedule_confirm_card(target_text, app.shutdown_candidate_ts)
        app.ui.send_message(chat_id, text, reply_markup=markup, message_id=message_id)

    def set_shutdown_schedule(self, chat_id, target_ts, message_id=None):
        app = self.app
        if isinstance(target_ts, bool) or not isinstance(target_ts, (int, float)):
            app.ui.send_message(chat_id, "❌ Некорректное время выключения.", reply_markup=app.ui.shutdown_menu_markup(), message_id=message_id)
            return False
        target_ts = float(target_ts)
        if not math.isfinite(target_ts) or target_ts > 4_102_444_800:
            app.ui.send_message(chat_id, "❌ Некорректное время выключения.", reply_markup=app.ui.shutdown_menu_markup(), message_id=message_id)
            return False
        if target_ts <= time.time():
            app.ui.send_message(chat_id, "❌ Это время уже прошло. Выбери новое.", reply_markup=app.ui.shutdown_menu_markup(), message_id=message_id)
            return False
        app_lock = get_app_state_lock(app)
        with app_lock:
            prev_ts = getattr(app, "scheduled_shutdown_ts", None)
            prev_candidate = getattr(app, "shutdown_candidate_ts", None)
            prev_attempt = getattr(app, "last_schedule_attempt_at", 0.0)
            new_seq = getattr(app, "_scheduled_shutdown_seq", 0) + 1
            app.scheduled_shutdown_ts = target_ts
            app.shutdown_candidate_ts = None
            app.last_schedule_attempt_at = 0.0
            app._scheduled_shutdown_seq = new_seq
        saved = app.save_state()
        if saved is False:
            with app_lock:
                if getattr(app, "_scheduled_shutdown_seq", 0) == new_seq:
                    app.scheduled_shutdown_ts = prev_ts
                    app.shutdown_candidate_ts = prev_candidate
                    app.last_schedule_attempt_at = prev_attempt
                    app._scheduled_shutdown_seq = new_seq + 1
                current_ts = getattr(app, "scheduled_shutdown_ts", None)
            app.ui.send_message(
                chat_id,
                "<b>❌ Не удалось сохранить таймер выключения.</b>\n\n"
                "Ошибка записи <code>state.json</code> на диск — таймер не установлен.",
                reply_markup=app.ui.shutdown_menu_markup(current_ts),
                message_id=message_id,
            )
            return False
        target_text = datetime.fromtimestamp(target_ts, MOSCOW).strftime("%d.%m.%Y в %H:%M МСК")
        app.ui.send_message(
            chat_id,
            f"<b>✅ Таймер установлен.</b>\n\nПК выключится <b>{target_text}</b>. Таймер сохранится после перезапуска бота.",
            reply_markup=app.ui.shutdown_menu_markup(app.scheduled_shutdown_ts),
            message_id=message_id,
        )
        return True

    def _matches_expected_schedule(self, source, expected_schedule):
        if source != "schedule" or expected_schedule is None:
            return True
        app = self.app
        exp_ts, exp_seq = expected_schedule
        return (
            getattr(app, "scheduled_shutdown_ts", None) == exp_ts
            and getattr(app, "_scheduled_shutdown_seq", 0) == exp_seq
        )

    def _resolve_shutdown_target(self, chat_id, message_id, back_markup, now):
        app = self.app
        pc_state = app.mqtt.health.evaluate_pc_state(app.monitoring.telemetry_age(), now=now)
        if pc_state.state == "SHUTDOWN_OBSERVED":
            app.ui.send_message(chat_id, "ℹ️ ПК уже выключен (наблюдается).", reply_markup=app._power_menu_markup(), message_id=message_id)
            return None
        if not getattr(app.mqtt, "mqtt_online", False):
            app.ui.send_message(chat_id, "❌ MQTT недоступен. Выключение не отправлено.", reply_markup=back_markup, message_id=message_id)
            return None
        if app.mqtt.system_status == "online":
            return "system"
        if getattr(app.mqtt, "desktop_status", None) == "online":
            return "desktop"
        app.ui.send_message(
            chat_id,
            f"❌ Агенты Windows сейчас недоступны (system: {app.mqtt.system_status}, desktop: {getattr(app.mqtt, 'desktop_status', 'offline')}). Выключение не отправлено.",
            reply_markup=app._power_menu_markup(),
            message_id=message_id,
        )
        return None

    def request_shutdown(self, chat_id, source, now=None, message_id=None, expected_schedule=None):
        app = self.app
        now = time.time() if now is None else float(now)
        back_markup = {"inline_keyboard": [app.ui.back_button("power_menu")]}
        app_lock = get_app_state_lock(app)
        with app_lock:
            if not self._matches_expected_schedule(source, expected_schedule):
                return False
            already_pending = bool(getattr(app, "pending_shutdown_cmd_id", None))
        if already_pending:
            app.ui.send_message(chat_id, "⏳ Команда выключения уже отправлена. Ожидаю подтверждение.", reply_markup=back_markup, message_id=message_id)
            return False

        publish_target = self._resolve_shutdown_target(chat_id, message_id, back_markup, now)
        if not publish_target:
            return False

        if not self._dispatch_shutdown_command(publish_target, chat_id, source, now, message_id, expected_schedule, back_markup):
            return False

        label = "по таймеру" if source == "schedule" else "вручную"
        app.ui.send_message(
            chat_id,
            f"<b>🛑 Команда выключения отправлена {label}.</b>\n\nЖду ответ Windows…",
            reply_markup=back_markup,
            message_id=message_id,
        )
        return True

    def _dispatch_shutdown_command(self, publish_target, chat_id, source, now, message_id, expected_schedule, back_markup):
        app = self.app
        app_lock = get_app_state_lock(app)
        gen_id = getattr(type(app.mqtt), "generate_command_id", None)
        if callable(gen_id):
            cmd_id = app.mqtt.generate_command_id("sys" if publish_target == "system" else "desk")
            with app_lock:
                if not self._matches_expected_schedule(source, expected_schedule):
                    return False
                if getattr(app, "pending_shutdown_cmd_id", None):
                    already_pending = True
                else:
                    already_pending = False
                    app.pending_shutdown_cmd_id = cmd_id
                    app.pending_shutdown_started_at = now
                    app.shutdown_acknowledged = False
                    app.shutdown_offline_detected_at = None
                    if source == "schedule" and expected_schedule is not None:
                        app.scheduled_shutdown_ts = None
                        app._scheduled_shutdown_seq = int(expected_schedule[1]) + 1
            if already_pending:
                app.ui.send_message(chat_id, "⏳ Команда выключения уже отправлена. Ожидаю подтверждение.", reply_markup=back_markup, message_id=message_id)
                return False
            if not self._publish_shutdown(publish_target, command_id=cmd_id):
                uncertain = getattr(app.mqtt, "last_publish_outcome", "rejected") == "queued_uncertain"
                if uncertain:
                    app.save_state()
                    app.ui.send_message(
                        chat_id,
                        "⚠️ Связь с MQTT нестабильна — команда выключения поставлена в очередь и может дойти до истечения срока. Ожидаю подтверждение.",
                        reply_markup=back_markup,
                        message_id=message_id,
                    )
                    return False
                with app_lock:
                    if getattr(app, "pending_shutdown_cmd_id", None) == cmd_id:
                        self._clear_pending_shutdown_locked()
                app.save_state()
                app.ui.send_message(chat_id, "❌ MQTT недоступен. Выключение не отправлено.", reply_markup=back_markup, message_id=message_id)
                return False
            if hasattr(app.mqtt, "publish_esp_action"):
                app.mqtt.publish_esp_action("LED_OFF")
            with app_lock:
                should_save = getattr(app, "pending_shutdown_cmd_id", None) == cmd_id
            if should_save:
                app.save_state()
            return True

        with app_lock:
            if not self._matches_expected_schedule(source, expected_schedule):
                return False
            if source == "schedule" and expected_schedule is not None:
                app.scheduled_shutdown_ts = None
                app._scheduled_shutdown_seq = int(expected_schedule[1]) + 1
        cmd_id = self._publish_shutdown(publish_target)
        if not cmd_id:
            if getattr(app.mqtt, "last_publish_outcome", "rejected") == "queued_uncertain":
                app.ui.send_message(
                    chat_id,
                    "⚠️ Связь с MQTT нестабильна — команда выключения поставлена в очередь.",
                    reply_markup=back_markup,
                    message_id=message_id,
                )
                return False
            app.ui.send_message(chat_id, "❌ MQTT недоступен. Выключение не отправлено.", reply_markup=back_markup, message_id=message_id)
            return False
        if hasattr(app.mqtt, "publish_esp_action"):
            app.mqtt.publish_esp_action("LED_OFF")
        with app_lock:
            app.pending_shutdown_cmd_id = cmd_id
            app.pending_shutdown_started_at = now
            app.shutdown_acknowledged = False
            app.shutdown_offline_detected_at = None
        app.save_state()
        return True

    def _publish_shutdown(self, target, **kwargs):
        try:
            publish = self.app.mqtt.publish_system_action if target == "system" else self.app.mqtt.publish_desktop_action
            return publish("shutdown", **kwargs)
        except Exception:
            LOG.exception("Failed to publish shutdown command to the %s agent", target)
            return None

    def _clear_pending_shutdown_locked(self):
        app = self.app
        app.pending_shutdown_cmd_id = None
        app.pending_shutdown_started_at = None
        app.shutdown_acknowledged = False
        app.shutdown_offline_detected_at = None

    def clear_pending_shutdown(self):
        app = self.app
        with get_app_state_lock(app):
            self._clear_pending_shutdown_locked()
        app.save_state()

    def is_user_in_telegram_on_pc(self):
        app = self.app
        session = getattr(app.mqtt, "system_session", "")
        if session in ("locked", "login_screen"):
            return False
        desk_status = getattr(app.mqtt, "desktop_status", None)
        if session != "unlocked" and desk_status != "online":
            return False
        age = app.monitoring.telemetry_age()
        if age is None or age > 30.0:
            return False
        telemetry = app.monitoring.latest_telemetry or {}
        active_app = (telemetry.get("active_application") or "").lower()
        telegram_clients = ("telegram", "ayugram", "kotatogram", "64gram", "unigram")
        if not any(client in active_app for client in telegram_clients):
            return False
        idle = telemetry.get("idle_seconds")
        return not (idle is not None and idle > 300)

    def check_dashboard_auto_refresh(self, now):
        app = self.app
        if not getattr(app, "active_main_menu_message_id", None) or getattr(app, "current_menu_view", "main") != "main":
            return
        if not self.is_user_in_telegram_on_pc():
            return

        telemetry = app.monitoring.latest_telemetry
        if not isinstance(telemetry, dict):
            telemetry = {}
        in_pc_control = bool(telemetry.get("in_pc_control_chat") is True)
        if not in_pc_control:
            active_title = str(telemetry.get("active_window_title") or "").lower()
            bot_username = os.getenv("TELEGRAM_BOT_USERNAME", "").strip().lstrip("@").lower()
            in_pc_control = "pc control" in active_title or (bool(bot_username) and bot_username in active_title)

        refresh_interval = 5.0 if in_pc_control else 10.0
        app_lock = get_app_state_lock(app)
        with app_lock:
            if now - getattr(app, "last_dashboard_auto_refresh", 0.0) < refresh_interval:
                return
            if getattr(app, "_dashboard_refresh_in_flight", False):
                return
            app.last_dashboard_auto_refresh = now
            app._dashboard_refresh_in_flight = True

        def _send_refresh():
            try:
                with app_lock:
                    expected_mid = getattr(app, "active_main_menu_message_id", None)
                    if not expected_mid or getattr(app, "current_menu_view", "main") != "main":
                        return

                def _can_send_dashboard():
                    with app_lock:
                        return (
                            getattr(app, "active_main_menu_message_id", None) == expected_mid
                            and getattr(app, "current_menu_view", "main") == "main"
                        )

                target_user = getattr(app, "allowed_user_id", ALLOWED_USER_ID)
                text = app.monitoring.dashboard_text(getattr(app, "latest_media_state", None) or getattr(app.mqtt, "last_media_state", {}))
                markup = app._main_menu_markup()
                if not _can_send_dashboard():
                    return
                send_fn = app.ui.send_message
                try:
                    import inspect

                    params = inspect.signature(send_fn).parameters
                    supports_guard = "guard" in params or any(
                        p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
                    )
                except (TypeError, ValueError):
                    supports_guard = False
                if supports_guard:
                    res = send_fn(
                        target_user,
                        text,
                        reply_markup=markup,
                        message_id=expected_mid,
                        guard=_can_send_dashboard,
                    )
                else:
                    res = send_fn(target_user, text, reply_markup=markup, message_id=expected_mid)
                if isinstance(res, dict) and res.get("message_id") and not res.get("not_modified"):
                    new_mid = res["message_id"]
                    if new_mid != expected_mid:
                        updated = False
                        with app_lock:
                            if (
                                getattr(app, "active_main_menu_message_id", None) == expected_mid
                                and getattr(app, "current_menu_view", "main") == "main"
                            ):
                                app.active_main_menu_message_id = new_mid
                                updated = True
                        if updated:
                            app.save_state()
                elif not res:
                    LOG.debug("Auto-refresh of main menu message %s returned None", expected_mid)
            except Exception:
                LOG.exception("Failed to auto-refresh main menu")
            finally:
                with app_lock:
                    app._dashboard_refresh_in_flight = False

        executor = getattr(app, "_executor", None)
        if executor is not None and getattr(app, "async_dispatch", False):
            try:
                executor.submit(_send_refresh)
            except Exception:
                with app_lock:
                    app._dashboard_refresh_in_flight = False
        else:
            _send_refresh()

    def _collect_expired_pending_locked(self, now):
        app = self.app
        timed_out_screenshots = []
        for cmd_id, pending in list(getattr(app, "pending_screenshots", {}).items()):
            if now - pending.get("requested_at", 0) >= SCREENSHOT_TIMEOUT_SECONDS:
                app.pending_screenshots.pop(cmd_id, None)
                timed_out_screenshots.append(pending)

        timed_out_console = []
        for cmd_id, pending in list(getattr(app, "pending_console_cmds", {}).items()):
            started_at = pending.get("started_at", now) if isinstance(pending, dict) else now
            if now - started_at >= 60.0:
                app.pending_console_cmds.pop(cmd_id, None)
                timed_out_console.append(pending)

        pending_telem = getattr(app, "pending_telemetry_cmd_ids", {})
        pending_ag = getattr(app, "pending_antigravity_cmd_ids", {})
        cmd_timestamps = getattr(app, "pending_cmd_timestamps", {})
        cmd_deadlines = getattr(app, "pending_cmd_deadlines", {})
        pending_telem.pop(None, None)
        pending_ag.pop(None, None)

        timed_out_ag = []
        for cmd_id, ts in list(cmd_timestamps.items()):
            custom_deadline = cmd_deadlines.get(cmd_id)
            is_expired = now >= float(custom_deadline) if custom_deadline is not None else (now - float(ts) >= 60.0)
            if is_expired:
                cmd_timestamps.pop(cmd_id, None)
                cmd_deadlines.pop(cmd_id, None)
                pending_telem.pop(cmd_id, None)
                getattr(app, "pending_telemetry_views", {}).pop(cmd_id, None)
                ag_pending = pending_ag.pop(cmd_id, None)
                if ag_pending:
                    timed_out_ag.append(ag_pending)

        timed_out_activity = []
        act_requests = getattr(app, "pending_activity_requests", None)
        if isinstance(act_requests, dict):
            for req_id, entry in list(act_requests.items()):
                req_ts = entry.get("requested_at") if isinstance(entry, dict) else None
                if req_ts is not None and (now - float(req_ts) >= 15.0):
                    act_requests.pop(req_id, None)
                    if isinstance(entry, dict) and entry.get("chat_id"):
                        timed_out_activity.append((entry["chat_id"], entry.get("msg_id")))
                    if getattr(app, "pending_activity_req_id", None) == req_id:
                        app.pending_activity_chat_id = None
                        app.pending_activity_msg_id = None
                        app.pending_activity_requested_at = None
                        app.pending_activity_req_id = None

        act_chat = getattr(app, "pending_activity_chat_id", None)
        act_ts = getattr(app, "pending_activity_requested_at", None)
        if act_chat and act_ts is not None and (now - float(act_ts) >= 15.0):
            timed_out_activity.append((act_chat, getattr(app, "pending_activity_msg_id", None)))
            app.pending_activity_chat_id = None
            app.pending_activity_msg_id = None
            app.pending_activity_requested_at = None
            app.pending_activity_req_id = None

        return timed_out_screenshots, timed_out_console, timed_out_ag, timed_out_activity

    def _notify_timed_out_items(self, timed_out_screenshots, timed_out_console, timed_out_ag, timed_out_activity):
        app = self.app
        for pending in timed_out_screenshots:
            chat_id = pending.get("chat_id") if isinstance(pending, dict) else None
            if chat_id:
                try:
                    app.ui.send_message(chat_id, "❌ Скриншот не получен за 35 секунд. Попробуй ещё раз.")
                except Exception as exc:
                    LOG.debug("Screenshot timeout notify failed: %s", exc)

        for pending in timed_out_console:
            if isinstance(pending, dict) and pending.get("chat_id"):
                cmd_short = html.escape(str(pending.get("command", ""))[:40])
                fail_text = f"⏱ <b>Таймаут выполнения команды:</b>\n<code>{cmd_short}</code>\n\nАгент не прислал ответ за 60 секунд."
                try:
                    app.ui.send_message(pending["chat_id"], fail_text, message_id=pending.get("message_id"))
                except Exception as exc:
                    LOG.debug("Console timeout notify failed: %s", exc)

        for ag_item in timed_out_ag:
            if isinstance(ag_item, tuple) and len(ag_item) >= 3:
                c_id, m_id, act = ag_item
                try:
                    text, markup = get_ag_timeout_card(act, bool(m_id), app.ui.back_button)
                    app.ui.send_message(c_id, text, reply_markup=markup, message_id=m_id)
                except Exception as exc:
                    LOG.debug("Antigravity timeout notify failed: %s", exc)

        for act_chat, act_msg in (timed_out_activity or []):
            try:
                text, markup = get_activity_timeout_card(app.ui.back_button)
                app.ui.send_message(act_chat, text, reply_markup=markup, message_id=act_msg)
            except Exception:
                LOG.exception("Failed to send activity timeout notification")

    def _evaluate_scheduled_shutdown(self, now, target_user, sched_ts, sched_seq):
        app = self.app
        app_lock = get_app_state_lock(app)
        expected_schedule = (sched_ts, sched_seq)
        with app_lock:
            if not self._matches_expected_schedule("schedule", expected_schedule):
                return
        pc_state = app.mqtt.health.evaluate_pc_state(app.monitoring.telemetry_age(), now=now)
        if pc_state.state == "SHUTDOWN_OBSERVED":
            cleared = False
            with app_lock:
                if self._matches_expected_schedule("schedule", expected_schedule):
                    app.scheduled_shutdown_ts = None
                    app._scheduled_shutdown_seq = sched_seq + 1
                    cleared = True
            if cleared:
                app.save_state()
                app.ui.send_message(target_user, "ℹ️ Таймер сработал, но ПК уже был выключен (наблюдается).")
            return
        if app.mqtt.system_status != "online" and getattr(app.mqtt, "desktop_status", None) != "online":
            return
        if self.request_shutdown(target_user, source="schedule", now=now, expected_schedule=expected_schedule):
            with app_lock:
                if self._matches_expected_schedule("schedule", expected_schedule):
                    app.scheduled_shutdown_ts = None
                    app._scheduled_shutdown_seq = sched_seq + 1
            app.save_state()

    def scheduler_tick(self, now=None):
        app = self.app
        now = time.time() if now is None else float(now)
        target_user = getattr(app, "allowed_user_id", ALLOWED_USER_ID)

        self.check_dashboard_auto_refresh(now)

        if hasattr(app, "power_flow"):
            try:
                if hasattr(app.power_flow, "tick"):
                    app.power_flow.tick(now)
                elif hasattr(app.power_flow, "check_timeout"):
                    app.power_flow.check_timeout(now)
            except Exception:
                LOG.exception("power_flow.tick failed in scheduler_tick")

        sys_status = getattr(app.mqtt, "system_status", "unknown")
        desk_status = getattr(app.mqtt, "desktop_status", "unknown")
        sys_session = getattr(app.mqtt, "system_session", "unknown")
        watchdog_pc_online, telem_age = is_pc_online_for_auto_led(app, sys_status, desk_status, sys_session)
        sync_auto_led(app, watchdog_pc_online, source="Auto-LED Watchdog", detail=f"telem_age={telem_age}")

        app_lock = get_app_state_lock(app)
        with app_lock:
            expired_items = self._collect_expired_pending_locked(now)
            p_cmd = getattr(app, "pending_shutdown_cmd_id", None)
            p_started = getattr(app, "pending_shutdown_started_at", None)
            sched_ts = getattr(app, "scheduled_shutdown_ts", None)
            sched_seq = getattr(app, "_scheduled_shutdown_seq", 0)
            last_attempt = getattr(app, "last_schedule_attempt_at", 0.0)
            schedule_action = None
            if sched_ts and now >= sched_ts:
                if now - sched_ts > 600.0:
                    LOG.info("Discarding stale scheduled shutdown (scheduled_at=%s, now=%s)", sched_ts, now)
                    app.scheduled_shutdown_ts = None
                    app._scheduled_shutdown_seq = sched_seq + 1
                    schedule_action = "save_stale"
                elif now - last_attempt >= 15:
                    app.last_schedule_attempt_at = now
                    schedule_action = "evaluate"

        shutdown_confirmed_notify = False
        shutdown_timeout_acknowledged = None
        if p_cmd and p_started:
            if self.check_shutdown_confirmation(now):
                shutdown_confirmed_notify = True
            elif now - float(p_started) >= SHUTDOWN_CONFIRM_TIMEOUT_SECONDS:
                cleared_timeout = False
                with app_lock:
                    if getattr(app, "pending_shutdown_cmd_id", None) == p_cmd:
                        shutdown_timeout_acknowledged = getattr(app, "shutdown_acknowledged", False)
                        self._clear_pending_shutdown_locked()
                        cleared_timeout = True
                if cleared_timeout:
                    app.save_state()

        self._notify_timed_out_items(*expired_items)

        if shutdown_confirmed_notify:
            self.notify_shutdown_confirmed()
        if shutdown_timeout_acknowledged is not None:
            text, timeout_markup = get_shutdown_timeout_card(bool(shutdown_timeout_acknowledged), app.ui.back_button)
            app.ui.send_message(target_user, text, reply_markup=timeout_markup)

        if schedule_action == "save_stale":
            app.save_state()
            app.ui.send_message(
                target_user,
                "ℹ️ Таймер выключения просрочен (агент был недоступен более 10 минут) и отменён.",
                reply_markup=app.ui.shutdown_menu_markup(),
            )
        elif schedule_action == "evaluate":
            self._evaluate_scheduled_shutdown(now, target_user, sched_ts, sched_seq)

    def scheduler_loop(self):
        while getattr(self.app, "running", True):
            try:
                self.scheduler_tick()
            except Exception:
                LOG.exception("Shutdown scheduler tick failed")
            time.sleep(1)
