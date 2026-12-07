#!/usr/bin/env python3
"""Monitoring Router: handles callbacks for dashboard navigation, settings, telemetry, screenshots, history charts, sound, and LED."""

import logging
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone

try:
    from zoneinfo import ZoneInfo
    MOSCOW = ZoneInfo("Europe/Moscow")
except Exception:
    MOSCOW = timezone(timedelta(hours=3))

try:
    from vds_bot.action_helpers import (
        LED_WHITE_PRESETS,
        apply_led_power,
        apply_led_preset,
        led_brightness_percent,
    )
    from vds_bot.power_flow import PowerFlowStage
    from vds_bot.power_scheduler import get_app_state_lock
    from vds_bot.telegram_ui import ICONS
except ImportError:
    from action_helpers import (
        LED_WHITE_PRESETS,
        apply_led_power,
        apply_led_preset,
        led_brightness_percent,
    )
    from power_flow import PowerFlowStage
    from power_scheduler import get_app_state_lock
    from telegram_ui import ICONS

LOG = logging.getLogger("pc-control-bot.routers.monitoring")
_CHART_INIT_LOCK = threading.Lock()


def _get_chart_render_state(app):
    lock = getattr(app, "_chart_render_lock", None)
    slots = getattr(app, "_chart_render_slots", None)
    if (
        isinstance(slots, dict)
        and lock is not None
        and hasattr(lock, "__enter__")
        and type(lock).__name__ != "MagicMock"
    ):
        return lock, slots
    with _CHART_INIT_LOCK:
        lock = getattr(app, "_chart_render_lock", None)
        slots = getattr(app, "_chart_render_slots", None)
        if not (
            isinstance(slots, dict)
            and lock is not None
            and hasattr(lock, "__enter__")
            and type(lock).__name__ != "MagicMock"
        ):
            lock = threading.Lock()
            slots = {}
            app._chart_render_lock = lock
            app._chart_render_slots = slots
        return lock, slots


def route_monitoring_callback(app, data: str, chat_id: int, message_id: int, callback_id: str) -> bool:
    """Handle monitoring, dashboard, telemetry, screenshot, sound, and LED callbacks. Returns True if handled, False otherwise."""
    # 1. Main Dashboard Menu Navigation
    if data == "menu":
        app.awaiting_shutdown_time_chat_id = None
        app.console_active_chat_id = None
        with get_app_state_lock(app):
            app.pending_activity_chat_id = None
            app.pending_activity_msg_id = None
            app.pending_activity_requested_at = None
            app.pending_activity_req_id = None
        app.ui.answer_callback(callback_id)
        if hasattr(app, "power_flow") and getattr(app.power_flow, "stage", None) in (
            PowerFlowStage.WAITING_WORKSPACE_DECISION,
            PowerFlowStage.UNLOCK_FAILED,
        ):
            app.power_flow.reset_flow()
        app.current_menu_view = "main"
        app.active_main_menu_message_id = message_id
        app.save_state()
        app.ui.send_message(
            chat_id,
            app.monitoring.dashboard_text(),
            reply_markup=app._main_menu_markup(),
            message_id=message_id,
        )
        return True

    # 2. Settings Menu
    if data == "settings_menu":
        app.ui.answer_callback(callback_id)
        app.current_menu_view = "settings_menu"
        gear_icon = ICONS.get("gear")
        prefix = f'<tg-emoji emoji-id="{gear_icon}">⚙️</tg-emoji> ' if gear_icon else ""
        text = (
            f"{prefix}<b>Настройки и сервисы</b>\n\n"
            "Выбери нужный раздел:"
        )
        app.ui.send_message(
            chat_id,
            text,
            reply_markup=app.ui.settings_menu_markup(),
            message_id=message_id,
        )
        return True

    # 3. Monitoring Menu
    if data == "monitoring_menu":
        app.current_menu_view = "monitoring_menu"
        app.ui.answer_callback(callback_id)
        text = app.monitoring.dashboard_text()
        app.ui.send_message(chat_id, text, reply_markup=app.ui.monitoring_menu_markup(), message_id=message_id)
        return True

    # 4. Activity Query
    if data == "menu_activity":
        if getattr(app.mqtt, "desktop_status", None) != "online":
            app.ui.answer_callback(callback_id, "Desktop-агент не в сети.", alert=True)
            app.ui.send_message(
                chat_id,
                "⚠️ <b>Desktop-агент не в сети</b>\nСтатистика активности недоступна при выключенном ПК.",
                reply_markup={"inline_keyboard": [app.ui.back_button("menu")]},
                message_id=message_id,
            )
            return True
        moscow_now = datetime.now(MOSCOW)
        day_start = moscow_now.replace(hour=0, minute=0, second=0, microsecond=0)
        day_end = day_start + timedelta(days=1)
        today_str = day_start.strftime("%Y-%m-%d")
        req_id = f"act-{uuid.uuid4().hex[:12]}"
        app_lock = get_app_state_lock(app)
        with app_lock:
            app.pending_activity_chat_id = chat_id
            app.pending_activity_msg_id = message_id
            app.pending_activity_requested_at = time.time()
            app.pending_activity_req_id = req_id
        sent = app.mqtt.query_activity(
            "summary",
            today_str,
            request_id=req_id,
            day_start_ts=day_start.timestamp(),
            day_end_ts=day_end.timestamp(),
        )
        if not sent:
            with app_lock:
                if getattr(app, "pending_activity_req_id", None) == req_id:
                    app.pending_activity_chat_id = None
                    app.pending_activity_msg_id = None
                    app.pending_activity_requested_at = None
                    app.pending_activity_req_id = None
            app.ui.answer_callback(callback_id, "MQTT недоступен", alert=True)
            app.ui.send_message(
                chat_id,
                "❌ <b>Не удалось запросить активность:</b> MQTT недоступен.",
                reply_markup={"inline_keyboard": [app.ui.back_button("menu")]},
                message_id=message_id,
            )
            return True
        app.ui.answer_callback(callback_id, "Запрашиваю активность...")
        app.ui.send_message(
            chat_id,
            f"📊 Запрашиваю статистику за {today_str}...",
            reply_markup={"inline_keyboard": [app.ui.back_button("menu")]},
            message_id=message_id,
        )
        return True

    # 5. Screenshot
    if data == "screenshot":
        if getattr(app.mqtt, "desktop_status", None) != "online":
            app.ui.answer_callback(callback_id, "Desktop-агент недоступен — скриншот сделать нельзя.", alert=True)
            return True
        app.ui.answer_callback(callback_id, "Делаю скриншот...")
        app_lock = get_app_state_lock(app)
        gen_id = getattr(type(app.mqtt), "generate_command_id", None)
        if callable(gen_id):
            cmd_id = app.mqtt.generate_command_id("desk")
            with app_lock:
                app.pending_screenshots[cmd_id] = {"chat_id": chat_id, "requested_at": time.time()}
            sent_id = app.mqtt.publish_desktop_action("screenshot", timeout=35, command_id=cmd_id)
            if not sent_id:
                with app_lock:
                    app.pending_screenshots.pop(cmd_id, None)
                app.ui.send_message(chat_id, "❌ Не удалось отправить запрос скриншота: MQTT недоступен.")
            return True
        try:
            cmd_id = app.mqtt.publish_desktop_action("screenshot", timeout=35)
        except TypeError:
            cmd_id = app.mqtt.publish_desktop_action("screenshot")
        if not cmd_id:
            app.ui.send_message(chat_id, "❌ Не удалось отправить запрос скриншота: MQTT недоступен.")
            return True
        with app_lock:
            app.pending_screenshots[cmd_id] = {"chat_id": chat_id, "requested_at": time.time()}
        return True

    # 6. Telemetry History Menu
    if data == "history_menu":
        app.current_menu_view = "history_menu"
        app.ui.answer_callback(callback_id)
        stats = app.monitoring.history.stats()
        text = app.ui.history_menu_text(count=stats.get("count", 0))
        app.ui.send_message(chat_id, text, reply_markup=app.ui.history_menu_markup(), message_id=message_id)
        return True

    # 7. Render History Chart
    if data.startswith("history:"):
        period = data.split(":", 1)[1]
        periods = {
            "1h": (3600, "1 час"),
            "6h": (6 * 3600, "6 часов"),
            "24h": (24 * 3600, "24 часа"),
            "7d": (7 * 86400, "7 дней"),
            "30d": (30 * 86400, "30 дней"),
        }
        if period not in periods:
            app.ui.answer_callback(callback_id, "Неизвестный период", alert=True)
            return True
        seconds, title = periods[period]
        app.ui.answer_callback(callback_id, "Строю график...")

        chart_lock, chart_slots = _get_chart_render_state(app)
        spawn_worker = False
        worker_token = object()
        with chart_lock:
            slot = chart_slots.get(chat_id)
            if slot is None:
                slot = {"active": False, "seq": 0, "pending": None, "worker": None}
                chart_slots[chat_id] = slot
            slot["seq"] += 1
            req_seq = slot["seq"]
            slot["pending"] = (req_seq, seconds, title, message_id)
            if not slot["active"]:
                slot["active"] = True
                slot["worker"] = worker_token
                spawn_worker = True

        if not spawn_worker:
            return True

        def _build_and_send_chart():
            try:
                while True:
                    with chart_lock:
                        req = slot.get("pending")
                        slot["pending"] = None
                        if req is None:
                            slot["active"] = False
                            if slot.get("worker") is worker_token:
                                slot["worker"] = None
                            return
                        cur_seq, cur_seconds, cur_title, cur_msg_id = req

                    chart_bytes = None
                    count = 0
                    err_text = None
                    try:
                        chart_bytes, count = app.monitoring.history.render_chart(cur_seconds, cur_title)
                    except ValueError:
                        err_text = "<b>📈 Графики</b>\n\nНедостаточно данных: подожди, пока агент соберёт хотя бы две точки телеметрии."
                    except Exception:
                        LOG.exception("Could not render telemetry chart")
                        err_text = "<b>📈 Графики</b>\n\nНе удалось построить график. Состояние ПК продолжает работать."

                    with chart_lock:
                        is_latest = (slot["seq"] == cur_seq)
                    if not is_latest:
                        continue

                    if err_text is not None:
                        app.ui.send_message(
                            chat_id,
                            err_text,
                            reply_markup=app.ui.history_menu_markup(),
                            message_id=cur_msg_id,
                        )
                        continue

                    res = app.ui.send_photo(
                        chat_id,
                        chart_bytes,
                        filename="chart.png",
                        caption=f"<b>📈 Телеметрия за {cur_title}</b>\nТочек: {count}",
                    )
                    if not res or not isinstance(res, dict) or not res.get("message_id"):
                        LOG.warning("Failed to deliver telemetry chart photo to chat_id=%s", chat_id)
                        app.ui.send_message(
                            chat_id,
                            "<b>Графики</b>\n\nНе удалось отправить график. Попробуй ещё раз.",
                            reply_markup=app.ui.history_menu_markup(),
                            message_id=cur_msg_id,
                        )
            finally:
                with chart_lock:
                    if slot.get("worker") is worker_token:
                        slot["active"] = False
                        slot["worker"] = None

        try:
            threading.Thread(target=_build_and_send_chart, daemon=True, name="chart-renderer").start()
        except Exception:
            with chart_lock:
                if slot.get("worker") is worker_token:
                    slot["active"] = False
                    slot["worker"] = None
            raise
        return True

    # 8. Force Telemetry Now
    if data == "telemetry_now":
        if getattr(app.mqtt, "desktop_status", None) != "online":
            app.ui.answer_callback(callback_id, "Desktop-агент пока недоступен — свежую телеметрию получить нельзя.", alert=True)
            return True
        cmd_id = f"desk-{uuid.uuid4().hex}"
        with getattr(app, "state_lock", threading.RLock()):
            app.pending_telemetry_cmd_ids[cmd_id] = (chat_id, message_id)
            if not hasattr(app, "pending_cmd_timestamps"):
                app.pending_cmd_timestamps = {}
            app.pending_cmd_timestamps[cmd_id] = time.time()
        sent_id = app.mqtt.publish_desktop_action("telemetry", command_id=cmd_id)
        if sent_id:
            app.ui.answer_callback(callback_id, "Обновляю состояние...")
        else:
            with getattr(app, "state_lock", threading.RLock()):
                app.pending_telemetry_cmd_ids.pop(cmd_id, None)
                app.pending_cmd_timestamps.pop(cmd_id, None)
            app.ui.answer_callback(callback_id, "❌ Не удалось запросить телеметрию: сбой MQTT", alert=True)
        return True

    # 9. LED Menu
    if data == "led_menu":
        app.current_menu_view = "led_menu"
        app.ui.answer_callback(callback_id)
        text = (
            "<b>💡 Подсветка кулера</b>\n\n"
            "Кулер: <i>Ocypus Gamma A40 WH ARGB</i>\n"
            "Пин управления: <code>D2 (ESP8266)</code>\n\n"
            "<b>⚡ Быстрые режимы:</b>\n"
            "👁 <b>Для глаз:</b> <code>255, 150, 125</code> (Идеал вживую)\n"
            "📸 <b>Для фото:</b> <code>228, 245, 255</code> (Под сенсор камеры)\n\n"
            "<i>Для тонкой настройки оттенков нажмите «Все оттенки (1..12)».</i>"
        )
        app.ui.send_message(chat_id, text, reply_markup=app.ui.led_menu_markup(), message_id=message_id)
        return True

    # 10. LED Palette (All 1..12 shades)
    if data == "led_palette":
        app.current_menu_view = "led_palette"
        app.ui.answer_callback(callback_id)
        text = (
            "<b>🎨 Все оттенки белого (1..12)</b>\n\n"
            "Кулер: <i>Ocypus Gamma A40 WH ARGB</i> (Пин <code>D2</code>)\n\n"
            "1️⃣ <code>255, 150, 165</code> — Холодный снежный (зелень срезана)\n"
            "2️⃣ <code>255, 140, 160</code> — Арктический холодный (без циана)\n"
            "3️⃣ <code>255, 130, 155</code> — Ледяной кристалл\n"
            "4️⃣ <code>255, 120, 150</code> — Глубокий холодный\n"
            "5️⃣ <code>255, 160, 160</code> — Симметричный чистый (G=B)\n"
            "6️⃣ <code>255, 145, 145</code> — Симметричный нейтральный\n"
            "7️⃣ <code>255, 130, 130</code> — Сбалансированный белый\n"
            "8️⃣ <code>255, 115, 115</code> — Мягкий белый\n"
            "9️⃣ <code>255, 165, 140</code> — Светлый нейтральный\n"
            "🔟 <code>255, 150, 125</code> — ⭐️ <b>Идеальный белый (Калибровка)</b>\n"
            "1️⃣1️⃣ <code>255, 135, 100</code> — Естественный дневной\n"
            "1️⃣2️⃣ <code>255, 120, 75</code> — Тёплый ламповый\n\n"
            "<i>Нажимай кнопки 1..12 ниже — оттенок меняется мгновенно!</i>"
        )
        app.ui.send_message(chat_id, text, reply_markup=app.ui.led_palette_markup(), message_id=message_id)
        return True

    # 11. LED Actions
    if data.startswith("led_action:"):
        if getattr(app.mqtt, "esp_status", None) != "online":
            app.ui.answer_callback(callback_id, "❌ Модуль управления кулером (ESP8266) не в сети!", alert=True)
            return True
        action = data.split(":", 1)[1]
        if action == "on":
            cmd = apply_led_power(app, True)
            if cmd:
                app.ui.answer_callback(callback_id, "💡 Подсветка включена")
            else:
                app.ui.answer_callback(callback_id, "❌ Не удалось включить подсветку: сбой MQTT", alert=True)
        elif action == "off":
            cmd = apply_led_power(app, False)
            if cmd:
                app.ui.answer_callback(callback_id, "🌑 Подсветка выключена")
            else:
                app.ui.answer_callback(callback_id, "❌ Не удалось выключить подсветку: сбой MQTT", alert=True)
        elif action.startswith("bright:"):
            level_str = action.split(":", 1)[1].strip()
            try:
                level_int = int(level_str)
            except (TypeError, ValueError):
                app.ui.answer_callback(callback_id, "Некорректная яркость", alert=True)
                return True
            level_int = max(0, min(255, level_int))
            cmd_id = app.mqtt.publish_esp_action("LED_BRIGHTNESS", value=str(level_int))
            if cmd_id:
                app.user_led_brightness = level_int
                if hasattr(app, "save_state"):
                    app.save_state()
                pct = led_brightness_percent(level_int)
                app.ui.answer_callback(callback_id, f"🔆 Яркость: {pct}%")
            else:
                app.ui.answer_callback(callback_id, "❌ Не удалось изменить яркость: сбой MQTT", alert=True)
        elif action.startswith("preset:"):
            preset_id = action.split(":", 1)[1]
            if preset_id not in LED_WHITE_PRESETS:
                app.ui.answer_callback(callback_id, "Неизвестный пресет", alert=True)
                return True
            applied = apply_led_preset(app, preset_id)
            if applied:
                rgb, name, _cmd_id = applied
                app.ui.answer_callback(callback_id, f"#{preset_id}: {name} ({rgb})")
            else:
                app.ui.answer_callback(callback_id, "❌ Не удалось применить пресет: сбой MQTT", alert=True)
        else:
            app.ui.answer_callback(callback_id, "Неизвестное действие подсветки", alert=True)
        return True

    return False
