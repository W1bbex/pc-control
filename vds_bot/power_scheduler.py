#!/usr/bin/env python3
"""Power Scheduling and Lifecycle Watchdog Service for PC Control Bot."""

import logging
import math
import os
import time
from datetime import datetime

from .auto_led import _AUTO_LED_SEND_LOCK, is_pc_online_for_auto_led, sync_auto_led
from .bot_state import get_app_state_lock
from .dashboard_refresher import (
    check_dashboard_auto_refresh as _check_dashboard_auto_refresh,
)
from .dashboard_refresher import (
    is_user_in_telegram_on_pc as _is_user_in_telegram_on_pc,
)
from .pending_timeouts import (
    SCREENSHOT_TIMEOUT_SECONDS,
    collect_expired_pending_locked,
    notify_timed_out_items,
)
from .power_ui import (
    get_shutdown_confirmed_text,
    get_shutdown_dispatched_text,
    get_shutdown_schedule_confirm_card,
    get_shutdown_schedule_save_error_text,
    get_shutdown_schedule_set_text,
    get_shutdown_timeout_card,
)
from .tz import MOSCOW

LOG = logging.getLogger("pc-control-bot.scheduler")
ALLOWED_USER_ID = int(os.environ.get("TELEGRAM_ALLOWED_USER_ID") or 0)
SHUTDOWN_CONFIRM_TIMEOUT_SECONDS = 120

__all__ = [
    "ALLOWED_USER_ID",
    "SCREENSHOT_TIMEOUT_SECONDS",
    "SHUTDOWN_CONFIRM_TIMEOUT_SECONDS",
    "_AUTO_LED_SEND_LOCK",
    "PowerScheduler",
    "get_app_state_lock",
    "is_pc_online_for_auto_led",
    "sync_auto_led",
]


class PowerScheduler:
    """Service managing shutdown scheduling, confirmation loops, and periodic watchdog ticks."""

    def __init__(self, app):
        self.app = app

    def _is_shutdown_criteria_met(self, p_started, telem_age, ack: bool) -> bool:
        app = self.app
        telem_absent = (
            telem_age is None
            or telem_age >= 20.0
            or (p_started is not None and app.monitoring.latest_received_at < p_started)
        )
        both_offline = (
            app.mqtt.system_status in ("offline", "stale", "unknown")
            and app.mqtt.desktop_status in ("offline", "stale", "unknown")
        )
        return bool(ack and getattr(app.mqtt, "mqtt_online", False) and both_offline and telem_absent)

    def _reset_shutdown_sustain_window(self, pending_id, s_offline) -> None:
        app = self.app
        with get_app_state_lock(app):
            if (
                pending_id
                and app.pending_shutdown_cmd_id == pending_id
                and app.shutdown_offline_detected_at == s_offline
                and s_offline is not None
            ):
                LOG.info("Shutdown criteria broken, resetting sustain window")
                app.shutdown_offline_detected_at = None

    def _confirm_shutdown_observed_locked(self, pending_id, p_started, s_offline, now: float) -> bool:
        app = self.app
        with get_app_state_lock(app):
            if (
                not pending_id
                or getattr(app, "pending_shutdown_cmd_id", None) != pending_id
                or app.pending_shutdown_started_at != p_started
                or not app.shutdown_acknowledged
                or app.shutdown_offline_detected_at != s_offline
            ):
                return False
            LOG.info("Shutdown criteria sustained for >= 20s. Confirming SHUTDOWN_OBSERVED.")
            app.mqtt.health.set_shutdown_observed(ttl=3600.0, now=now)
            self._clear_pending_shutdown_locked()
        return True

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

        if not self._is_shutdown_criteria_met(p_started, telem_age, ack):
            self._reset_shutdown_sustain_window(pending_id, s_offline)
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

        if not self._confirm_shutdown_observed_locked(pending_id, p_started, s_offline, now):
            return False
        app.save_state()
        return True

    def notify_shutdown_confirmed(self, chat_id=None):
        app = self.app
        target_user = chat_id or getattr(app, "allowed_user_id", ALLOWED_USER_ID)
        try:
            app.ui.send_message(target_user, get_shutdown_confirmed_text(), reply_markup=app._main_menu_markup())
        except Exception as exc:
            LOG.warning("Failed to send shutdown confirmation message: %s", exc)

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

        if app.save_state() is False:
            with app_lock:
                if getattr(app, "_scheduled_shutdown_seq", 0) == new_seq:
                    app.scheduled_shutdown_ts = prev_ts
                    app.shutdown_candidate_ts = prev_candidate
                    app.last_schedule_attempt_at = prev_attempt
                    app._scheduled_shutdown_seq = new_seq + 1
                current_ts = getattr(app, "scheduled_shutdown_ts", None)
            app.ui.send_message(
                chat_id,
                get_shutdown_schedule_save_error_text(),
                reply_markup=app.ui.shutdown_menu_markup(current_ts),
                message_id=message_id,
            )
            return False

        target_text = datetime.fromtimestamp(target_ts, MOSCOW).strftime("%d.%m.%Y в %H:%M МСК")
        app.ui.send_message(
            chat_id,
            get_shutdown_schedule_set_text(target_text),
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
        with get_app_state_lock(app):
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

        app.ui.send_message(chat_id, get_shutdown_dispatched_text(source), reply_markup=back_markup, message_id=message_id)
        return True

    def _set_pending_shutdown_locked(self, cmd_id: str, now: float, source: str, expected_schedule) -> None:
        app = self.app
        app.pending_shutdown_cmd_id = cmd_id
        app.pending_shutdown_started_at = now
        app.shutdown_acknowledged = False
        app.shutdown_offline_detected_at = None
        if source == "schedule" and expected_schedule is not None:
            app.scheduled_shutdown_ts = None
            app._scheduled_shutdown_seq = int(expected_schedule[1]) + 1

    def _notify_shutdown_publish_failure(self, chat_id, message_id, back_markup, *, queued_text: str) -> None:
        app = self.app
        uncertain = getattr(app.mqtt, "last_publish_outcome", "rejected") == "queued_uncertain"
        msg = queued_text if uncertain else "❌ MQTT недоступен. Выключение не отправлено."
        app.ui.send_message(chat_id, msg, reply_markup=back_markup, message_id=message_id)

    def _dispatch_shutdown_with_id(self, publish_target, chat_id, source, now, message_id, expected_schedule, back_markup) -> bool:
        app = self.app
        app_lock = get_app_state_lock(app)
        cmd_id = app.mqtt.generate_command_id("sys" if publish_target == "system" else "desk")
        with app_lock:
            if not self._matches_expected_schedule(source, expected_schedule):
                return False
            already_pending = bool(getattr(app, "pending_shutdown_cmd_id", None))
            if not already_pending:
                self._set_pending_shutdown_locked(cmd_id, now, source, expected_schedule)
        if already_pending:
            app.ui.send_message(chat_id, "⏳ Команда выключения уже отправлена. Ожидаю подтверждение.", reply_markup=back_markup, message_id=message_id)
            return False

        if not self._publish_shutdown(publish_target, command_id=cmd_id):
            uncertain = getattr(app.mqtt, "last_publish_outcome", "rejected") == "queued_uncertain"
            if not uncertain:
                with app_lock:
                    if getattr(app, "pending_shutdown_cmd_id", None) == cmd_id:
                        self._clear_pending_shutdown_locked()
            app.save_state()
            self._notify_shutdown_publish_failure(
                chat_id,
                message_id,
                back_markup,
                queued_text="⚠️ Связь с MQTT нестабильна — команда выключения поставлена в очередь и может дойти до истечения срока. Ожидаю подтверждение.",
            )
            return False

        if hasattr(app.mqtt, "publish_esp_action"):
            app.mqtt.publish_esp_action("LED_OFF")
        with app_lock:
            should_save = getattr(app, "pending_shutdown_cmd_id", None) == cmd_id
        if should_save:
            app.save_state()
        return True

    def _dispatch_shutdown_legacy(self, publish_target, chat_id, source, now, message_id, expected_schedule, back_markup) -> bool:
        app = self.app
        app_lock = get_app_state_lock(app)
        with app_lock:
            if not self._matches_expected_schedule(source, expected_schedule):
                return False
            if source == "schedule" and expected_schedule is not None:
                app.scheduled_shutdown_ts = None
                app._scheduled_shutdown_seq = int(expected_schedule[1]) + 1

        cmd_id = self._publish_shutdown(publish_target)
        if not cmd_id:
            self._notify_shutdown_publish_failure(
                chat_id,
                message_id,
                back_markup,
                queued_text="⚠️ Связь с MQTT нестабильна — команда выключения поставлена в очередь.",
            )
            return False

        if hasattr(app.mqtt, "publish_esp_action"):
            app.mqtt.publish_esp_action("LED_OFF")
        with app_lock:
            self._set_pending_shutdown_locked(cmd_id, now, source="manual", expected_schedule=None)
        app.save_state()
        return True

    def _dispatch_shutdown_command(self, publish_target, chat_id, source, now, message_id, expected_schedule, back_markup):
        gen_id = getattr(type(self.app.mqtt), "generate_command_id", None)
        if callable(gen_id):
            return self._dispatch_shutdown_with_id(publish_target, chat_id, source, now, message_id, expected_schedule, back_markup)
        return self._dispatch_shutdown_legacy(publish_target, chat_id, source, now, message_id, expected_schedule, back_markup)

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
        return _is_user_in_telegram_on_pc(self.app)

    def check_dashboard_auto_refresh(self, now):
        _check_dashboard_auto_refresh(
            self.app,
            now,
            allowed_user_id=ALLOWED_USER_ID,
            is_in_telegram_fn=self.is_user_in_telegram_on_pc,
        )

    def _collect_expired_pending_locked(self, now):
        return collect_expired_pending_locked(self.app, now)

    def _notify_timed_out_items(self, timed_out_screenshots, timed_out_console, timed_out_ag, timed_out_activity):
        notify_timed_out_items(self.app, timed_out_screenshots, timed_out_console, timed_out_ag, timed_out_activity)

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

    def _tick_power_flow(self, now: float) -> None:
        app = self.app
        if not hasattr(app, "power_flow"):
            return
        try:
            if hasattr(app.power_flow, "tick"):
                app.power_flow.tick(now)
            elif hasattr(app.power_flow, "check_timeout"):
                app.power_flow.check_timeout(now)
        except Exception:
            LOG.exception("power_flow.tick failed in scheduler_tick")

    def _collect_tick_snapshot_locked(self, now: float):
        app = self.app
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
        return expired_items, p_cmd, p_started, sched_ts, sched_seq, schedule_action

    def _tick_pending_shutdown(self, now: float, p_cmd, p_started) -> tuple[bool, bool | None]:
        if not (p_cmd and p_started):
            return False, None
        if self.check_shutdown_confirmation(now):
            return True, None
        if now - float(p_started) < SHUTDOWN_CONFIRM_TIMEOUT_SECONDS:
            return False, None

        app = self.app
        timeout_acknowledged = None
        cleared_timeout = False
        with get_app_state_lock(app):
            if getattr(app, "pending_shutdown_cmd_id", None) == p_cmd:
                timeout_acknowledged = getattr(app, "shutdown_acknowledged", False)
                self._clear_pending_shutdown_locked()
                cleared_timeout = True
        if cleared_timeout:
            app.save_state()
        return False, timeout_acknowledged

    def scheduler_tick(self, now=None):
        app = self.app
        now = time.time() if now is None else float(now)
        target_user = getattr(app, "allowed_user_id", ALLOWED_USER_ID)

        self.check_dashboard_auto_refresh(now)
        self._tick_power_flow(now)

        sys_status = getattr(app.mqtt, "system_status", "unknown")
        desk_status = getattr(app.mqtt, "desktop_status", "unknown")
        sys_session = getattr(app.mqtt, "system_session", "unknown")
        watchdog_pc_online, telem_age = is_pc_online_for_auto_led(app, sys_status, desk_status, sys_session)
        sync_auto_led(app, watchdog_pc_online, source="Auto-LED Watchdog", detail=f"telem_age={telem_age}")

        with get_app_state_lock(app):
            expired_items, p_cmd, p_started, sched_ts, sched_seq, schedule_action = self._collect_tick_snapshot_locked(now)

        shutdown_confirmed_notify, shutdown_timeout_acknowledged = self._tick_pending_shutdown(now, p_cmd, p_started)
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
