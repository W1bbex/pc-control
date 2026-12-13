#!/usr/bin/env python3
"""Power Router: handles callbacks for power, locks, displays, stealth, sleep, reboot, and shutdown."""

import logging
import math
import time
import uuid
from datetime import datetime, timedelta
from typing import Any

from vds_bot.power_scheduler import get_app_state_lock
from vds_bot.tz import MOSCOW

from .workspace_router import GAME_INFO

LOG = logging.getLogger("pc-control-bot.routers.power")


def _is_pc_agent_online(app) -> bool:
    return (
        getattr(app.mqtt, "system_status", None) == "online"
        or getattr(app.mqtt, "desktop_status", None) == "online"
    )


def _send_confirm_card(app, chat_id: int, message_id: int, text: str, confirm_btn: dict, cancel_target: str) -> None:
    markup = {
        "inline_keyboard": [
            [
                confirm_btn,
                {"text": "Отмена", "callback_data": cancel_target},
            ]
        ]
    }
    app.ui.send_message(chat_id, text, reply_markup=markup, message_id=message_id)


def _next_command_id(mqtt, prefix: str) -> str:
    gen = getattr(mqtt, "generate_command_id", None)
    if callable(gen):
        cand = gen(prefix)
        if isinstance(cand, str) and cand:
            return cand
    return f"{prefix}-{uuid.uuid4().hex}"


def _trigger_reboot(app, chat_id: int, message_id: int, callback_id: str, *, unlock: bool, workspace_vpn=None) -> None:
    if not _is_pc_agent_online(app):
        app.ui.answer_callback(callback_id, "ПК не в сети. Перезагрузка невозможна.", alert=True)
        return

    use_system = app.mqtt.system_status == "online"
    use_desktop = not use_system and getattr(app.mqtt, "desktop_status", None) == "online"
    if not (use_system or use_desktop):
        app.ui.answer_callback(callback_id, "Не удалось отправить команду перезагрузки.", alert=True)
        app.ui.send_message(chat_id, "Не удалось отправить команду перезагрузки. MQTT недоступен.", reply_markup={"inline_keyboard": [app.ui.back_button("power_menu")]}, message_id=message_id)
        return

    cmd_id = _next_command_id(app.mqtt, "sys" if use_system else "desk")
    flow_id = app.power_flow.start_reboot_flow(
        chat_id,
        message_id=message_id,
        unlock=unlock,
        workspace_vpn=workspace_vpn,
        reboot_cmd_id=cmd_id,
        send_card=False,
    )

    if use_system:
        sent_id = app.mqtt.publish_system_action("restart", command_id=cmd_id)
    else:
        sent_id = app.mqtt.publish_desktop_action("restart", command_id=cmd_id)

    if not sent_id:
        if hasattr(app.power_flow, "reset_flow"):
            app.power_flow.reset_flow()
        app.ui.answer_callback(callback_id, "Не удалось отправить команду перезагрузки.", alert=True)
        app.ui.send_message(chat_id, "Не удалось отправить команду перезагрузки. MQTT недоступен.", reply_markup={"inline_keyboard": [app.ui.back_button("power_menu")]}, message_id=message_id)
        return

    if hasattr(app.power_flow, "send_rebooting_card"):
        app.power_flow.send_rebooting_card(flow_id)
    toast = "Перезагружаю с авторазблоком..." if unlock else "Перезагружаю..."
    app.ui.answer_callback(callback_id, toast)
    if hasattr(app.mqtt, "publish_esp_action"):
        app.mqtt.publish_esp_action("LED_OFF")


def route_power_callback(app, data: str, chat_id: int, message_id: int, callback_id: str) -> bool:
    """Handle power-related callback queries. Returns True if handled, False otherwise."""
    # 1. Power Menu Navigation
    if data == "power_menu":
        with get_app_state_lock(app):
            app.current_menu_view = "power_menu"
            app.awaiting_shutdown_time_chat_id = None
        pf = getattr(app, "power_flow", None)
        if pf is not None:
            pf_lock = getattr(pf, "_lock", None)
            if pf_lock is not None:
                with pf_lock:
                    pf.selecting_mode = False
            else:
                pf.selecting_mode = False
        app.ui.answer_callback(callback_id)
        pc_state = app.mqtt.health.evaluate_pc_state(app.monitoring.telemetry_age())
        text = (
            app.ui.power_menu_text(
                pc_state=pc_state,
                session=app.mqtt.system_session,
                desktop_status=app.mqtt.desktop_status,
                esp_status=app.mqtt.esp_status,
            )
            if hasattr(app.ui, "power_menu_text")
            else ""
        )
        if not isinstance(text, str) or not text:
            text = f"<b>ПК и экран</b>\n\n<b>Состояние:</b> {getattr(pc_state, 'label', 'Готов к работе')}"
        app.ui.send_message(chat_id, text, reply_markup=app._power_menu_markup(), message_id=message_id)
        return True

    # 2. Power On
    if data == "power_on" or data.startswith(("power_start:", "power_start_game:")):
        game = None
        vpn = None
        if data.startswith("power_start_game:"):
            _, _, selection = data.partition(":")
            game, _, vpn = selection.partition(":")
            if game not in GAME_INFO or vpn not in {"incy", "happ"}:
                return False
        elif data != "power_on":
            vpn = data.split(":", 1)[1]
            if vpn not in {"incy", "happ", "plain"}:
                return False
        stage = getattr(getattr(app, "power_flow", None), "stage", None)
        if stage in ("POWERING_ON", "REBOOTING", "UNLOCKING", "WORKSPACE_RUNNING", "WAITING_WORKSPACE_DECISION"):
            app.ui.answer_callback(callback_id, "Компьютер уже запускается...", alert=True)
            return True

        pc_state = app.mqtt.health.evaluate_pc_state(app.monitoring.telemetry_age())
        state_str = getattr(getattr(pc_state, "state", None), "value", str(getattr(pc_state, "state", "")))
        if (
            state_str in ("READY", "DEGRADED", "LOCKED", "BOOTING")
            or app.mqtt.system_status == "online"
            or app.mqtt.desktop_status == "online"
        ):
            app.ui.answer_callback(callback_id, "Компьютер уже включен!", alert=True)
            return True

        if getattr(app.mqtt, "esp_status", None) != "online":
            app.ui.answer_callback(callback_id, "❌ Модуль питания (ESP8266) не в сети!", alert=True)
            return True

        if data == "power_on":
            app.current_menu_view = "power_menu"
            app.ui.answer_callback(callback_id)
            app.ui.send_message(chat_id, "<b>Включение ПК</b>\n\nВыберите VPN для рабочего сетапа, игру или только включение.",
                                reply_markup=app.ui.startup_options_markup(power_on=True), message_id=message_id)
            return True

        app.physical_btn.revoke_morse_eligibility()
        app.save_state()
        app.ui.answer_callback(callback_id, "Запускаю ПК...")
        plan = {"vpn": vpn, "game": game} if vpn != "plain" else {}
        app.power_flow.start_power_on(chat_id, message_id=message_id, **plan)
        return True

    # 3. Manual Actions (Lock / Unlock / Screen / Minimize)
    if data in {"unlock_windows_manual", "unlock_start:incy", "unlock_start:happ", "unlock_start:plain"}:
        from vds_bot.power_state import PowerFlowStage
        if getattr(app.power_flow, "stage", None) in (
            PowerFlowStage.POWERING_ON,
            PowerFlowStage.REBOOTING,
            PowerFlowStage.WORKSPACE_RUNNING,
        ):
            app.ui.answer_callback(callback_id, "ℹ️ Сценарий питания или запуска уже выполняется.", alert=True)
            return True
        pc_state = app.mqtt.health.evaluate_pc_state(app.monitoring.telemetry_age())
        if pc_state.state in ("SHUTDOWN_OBSERVED", "UNREACHABLE") or app.mqtt.system_status != "online":
            app.ui.answer_callback(callback_id, "ПК недоступен. Сначала включи его.", alert=True)
            return True
        if data == "unlock_windows_manual":
            app.current_menu_view = "power_menu"
            app.ui.answer_callback(callback_id)
            app.ui.send_message(chat_id, "<b>Разблокировка Windows</b>\n\nВыберите VPN для рабочего сетапа, игру или только разблокировку.",
                                reply_markup=app.ui.startup_options_markup(power_on=False), message_id=message_id)
            return True
        vpn = data.split(":", 1)[1]
        app.ui.answer_callback(callback_id, "Разблокирую...")
        unlock_plan: dict[str, Any] = {} if vpn == "plain" else {"auto_launch_workspace": True, "workspace_vpn": vpn}
        app.power_flow.start_manual_unlock(chat_id, message_id=message_id, **unlock_plan)
        return True

    if data == "lock_windows":
        if not _is_pc_agent_online(app):
            app.ui.answer_callback(callback_id, "ПК не в сети. Блокировка невозможна.", alert=True)
            return True
        d_cmd = app.mqtt.publish_desktop_action("lock") if getattr(app.mqtt, "desktop_status", None) == "online" else None
        s_cmd = app.mqtt.publish_system_action("lock") if getattr(app.mqtt, "system_status", None) == "online" else None
        if d_cmd or s_cmd:
            app.ui.answer_callback(callback_id, "Блокирую...")
        else:
            app.ui.answer_callback(callback_id, "❌ Не удалось отправить команду блокировки: MQTT недоступен", alert=True)
        return True

    if data == "toggle_screen":
        if getattr(app.mqtt, "desktop_status", None) != "online":
            app.ui.answer_callback(callback_id, "Desktop-агент не в сети.", alert=True)
            return True
        cmd_id = app.mqtt.publish_desktop_action("screen_off")
        if cmd_id:
            app.ui.answer_callback(callback_id, "Переключаю экран...")
        else:
            app.ui.answer_callback(callback_id, "❌ Не удалось отправить команду: MQTT недоступен", alert=True)
        return True

    if data == "minimize_windows":
        if getattr(app.mqtt, "desktop_status", None) != "online":
            app.ui.answer_callback(callback_id, "Desktop-агент не в сети.", alert=True)
            return True
        cmd_id = app.mqtt.publish_desktop_action("minimize_all")
        if cmd_id:
            app.ui.answer_callback(callback_id, "Сворачиваю окна...")
        else:
            app.ui.answer_callback(callback_id, "❌ Не удалось отправить команду: MQTT недоступен", alert=True)
        return True

    # 4. Stealth Mode (Blackout)
    if data in ("toggle_stealth", "stealth_toggle"):
        if getattr(app.mqtt, "desktop_status", None) != "online":
            app.ui.answer_callback(callback_id, "Desktop-агент не в сети.", alert=True)
            return True
        cmd_id = app.mqtt.publish_desktop_action("stealth_mode", {"state": "toggle"})
        if cmd_id:
            app.ui.answer_callback(callback_id, "Переключаю режим скрытности...")
        else:
            app.ui.answer_callback(callback_id, "❌ Не удалось переключить скрытность: MQTT недоступен", alert=True)
        return True

    if data == "stealth_on":
        from vds_bot.action_helpers import apply_stealth_state

        apply_stealth_state(app, chat_id, "on", message_id=message_id, is_command=False, callback_id=callback_id)
        return True

    if data == "stealth_off":
        from vds_bot.action_helpers import apply_stealth_state

        apply_stealth_state(app, chat_id, "off", message_id=message_id, is_command=False, callback_id=callback_id)
        return True

    # 5. Sleep & Hibernate
    if data == "sleep_pc":
        app.ui.answer_callback(callback_id)
        _send_confirm_card(
            app,
            chat_id,
            message_id,
            "<b>💤 Перевод ПК в спящий режим</b>\n\nВы уверены?",
            confirm_btn={"text": "Да, перевести в сон", "style": "primary", "callback_data": "sleep_confirm"},
            cancel_target="power_menu",
        )
        return True

    if data == "sleep_confirm":
        if not _is_pc_agent_online(app):
            app.ui.answer_callback(callback_id, "ПК не в сети. Перевод в сон невозможен.", alert=True)
            return True
        cmd_id = None
        if app.mqtt.system_status == "online":
            cmd_id = app.mqtt.publish_system_action("sleep")
        elif getattr(app.mqtt, "desktop_status", None) == "online":
            cmd_id = app.mqtt.publish_desktop_action("sleep")
        if not cmd_id:
            app.ui.answer_callback(callback_id, "Не удалось отправить команду сна. MQTT недоступен.", alert=True)
            return True
        app.ui.answer_callback(callback_id, "Команда сна отправлена.")
        if hasattr(app.mqtt, "publish_esp_action"):
            app.mqtt.publish_esp_action("LED_OFF")
        app.ui.send_message(
            chat_id,
            "<b>💤 Команда сна отправлена.</b>\n\nПК переходит в спящий режим…",
            reply_markup={"inline_keyboard": [app.ui.back_button("power_menu")]},
            message_id=message_id,
        )
        return True

    # 6. Reboot
    if data == "reboot_pc":
        app.current_menu_view = "reboot_menu"
        app.ui.answer_callback(callback_id)
        app.ui.send_message(
            chat_id,
            "<b>🔄 Перезагрузка ПК</b>\n\nВыберите тип перезагрузки:\n\n"
            "• <b>Перезагрузка + Разблок</b> — бот войдёт в Windows после перезагрузки. VPN для рабочего сетапа можно выбрать заранее.\n"
            "• <b>Только перезагрузка</b> — обычный рестарт без авторазблокировки.",
            reply_markup=app.ui.reboot_menu_markup(),
            message_id=message_id,
        )
        return True

    if data in ("reboot_ask:unlock", "reboot_ask:plain"):
        if not _is_pc_agent_online(app):
            app.ui.answer_callback(callback_id, "ПК не в сети. Перезагрузка невозможна.", alert=True)
            return True
        app.ui.answer_callback(callback_id)
        if data == "reboot_ask:unlock":
            app.ui.send_message(
                chat_id,
                "<b>Перезагрузка с авторазблокировкой</b>\n\n"
                "Выберите VPN для рабочего сетапа или отложите выбор до входа. Нажатие подтвердит перезагрузку.",
                reply_markup=app.ui.reboot_unlock_confirmation_markup(),
                message_id=message_id,
            )
        else:
            _send_confirm_card(
                app,
                chat_id,
                message_id,
                "<b>🔄 Перезагрузка ПК</b>\n\nВы уверены, что хотите перезагрузить компьютер?",
                confirm_btn={"text": "Да, перезагрузить", "style": "primary", "callback_data": "reboot_confirm"},
                cancel_target="reboot_pc",
            )
        return True

    if data in ("reboot_unlock", "reboot_unlock:incy", "reboot_unlock:happ"):
        _, _, vpn = data.partition(":")
        _trigger_reboot(app, chat_id, message_id, callback_id, unlock=True, workspace_vpn=vpn or None)
        return True

    if data == "reboot_confirm":
        _trigger_reboot(app, chat_id, message_id, callback_id, unlock=False)
        return True

    if data == "flow_reboot_cancel":
        app.ui.answer_callback(callback_id, "Ожидание отменено")
        app.power_flow.reset_flow()
        app.ui.send_message(
            chat_id,
            "<b>Ожидание перезагрузки отменено.</b>",
            reply_markup=app._power_menu_markup(),
            message_id=message_id,
        )
        return True

    # 7. Shutdown
    if data == "shutdown_pc":
        app.current_menu_view = "shutdown_menu"
        app.awaiting_shutdown_time_chat_id = None
        app.ui.answer_callback(callback_id)
        app.ui.send_message(
            chat_id,
            "<b>Выключение ПК</b>\n\nВыключить сейчас или запланировать по московскому времени?",
            reply_markup=app.ui.shutdown_menu_markup(app.scheduled_shutdown_ts),
            message_id=message_id,
        )
        return True

    if data == "shutdown_now":
        app.ui.answer_callback(callback_id)
        _send_confirm_card(
            app,
            chat_id,
            message_id,
            "<b>🛑 Выключение ПК</b>\n\nВы уверены, что хотите выключить компьютер прямо сейчас?",
            confirm_btn={"text": "Да, выключить", "style": "danger", "callback_data": "shutdown_now_confirm"},
            cancel_target="shutdown_pc",
        )
        return True

    if data == "shutdown_now_confirm":
        app.ui.answer_callback(callback_id)
        app.scheduler.request_shutdown(chat_id, source="manual", message_id=message_id)
        return True

    if data == "shutdown_at_time":
        app.ui.answer_callback(callback_id)
        with get_app_state_lock(app):
            app.awaiting_shutdown_time_chat_id = chat_id
            app.console_active_chat_id = None
        app.ui.send_message(
            chat_id,
            "<b>Выключение по времени</b>\n\nОтправь время в формате <code>HH:MM</code>. Часовой пояс — Москва.\nНапример: <code>23:45</code>",
            reply_markup={"inline_keyboard": [app.ui.back_button("shutdown_pc")]},
            message_id=message_id,
        )
        return True

    if data.startswith("shutdown_after:"):
        try:
            minutes = int(data.split(":", 1)[1])
        except ValueError:
            app.ui.answer_callback(callback_id, "Некорректный таймер", alert=True)
            return True
        if not (1 <= minutes <= 43200):
            app.ui.answer_callback(callback_id, "Некорректный таймер", alert=True)
            return True
        app.ui.answer_callback(callback_id)
        target = datetime.now(MOSCOW) + timedelta(minutes=minutes)
        app.scheduler.show_shutdown_schedule_confirmation(chat_id, target, message_id)
        return True

    if data.startswith("shutdown_schedule_confirm:"):
        try:
            target_ts = float(data.rsplit(":", 1)[1])
        except ValueError:
            app.ui.answer_callback(callback_id, "Некорректное время", alert=True)
            return True
        if not math.isfinite(target_ts):
            app.ui.answer_callback(callback_id, "Некорректное время", alert=True)
            return True
        saved = app.scheduler.set_shutdown_schedule(chat_id, target_ts, message_id)
        app.ui.answer_callback(
            callback_id,
            "Не удалось установить таймер" if saved is False else "Таймер установлен",
            alert=(saved is False),
        )
        return True

    if data == "shutdown_schedule_cancel":
        with get_app_state_lock(app):
            app.scheduled_shutdown_ts = None
            app.shutdown_candidate_ts = None
            app._scheduled_shutdown_seq = getattr(app, "_scheduled_shutdown_seq", 0) + 1
        saved = app.save_state()
        if saved is False:
            app.ui.answer_callback(callback_id, "Таймер отменён, но state.json не сохранился", alert=True)
            app.ui.send_message(
                chat_id,
                "<b>⚠️ Таймер отменён в памяти, но не удалось сохранить state.json.</b>\n\n"
                "Пока бот работает, ПК не выключится, но после перезапуска бота старый таймер может восстановиться.",
                reply_markup=app.ui.shutdown_menu_markup(),
                message_id=message_id,
            )
            return True
        app.ui.answer_callback(callback_id, "Таймер отменён")
        app.ui.send_message(
            chat_id,
            "<b>Таймер выключения отменён.</b>",
            reply_markup=app.ui.shutdown_menu_markup(),
            message_id=message_id,
        )
        return True

    # 8. Emergency Power Off (ESP8266 FORCE_OFF)
    if data == "emergency_power_off":
        if getattr(app.mqtt, "esp_status", None) != "online":
            app.ui.answer_callback(callback_id, "❌ Модуль питания (ESP8266) не в сети!", alert=True)
            return True

        pf = getattr(app, "power_flow", None)
        if pf is not None and message_id and getattr(pf, "message_id", None) == message_id:
            pf_lock = getattr(pf, "_lock", None)
            if pf_lock is not None:
                with pf_lock:
                    pf.selecting_mode = True
            else:
                pf.selecting_mode = True
        app.ui.answer_callback(callback_id)
        text = (
            app.ui.emergency_power_off_confirm_text()
            if hasattr(app.ui, "emergency_power_off_confirm_text")
            else "<b>⚠️ Аварийное выключение ПК</b>\n\nЗажать кнопку питания на 5 секунд через ESP8266?"
        )
        markup = (
            app.ui.emergency_power_off_confirm_markup()
            if hasattr(app.ui, "emergency_power_off_confirm_markup")
            else {
                "inline_keyboard": [
                    [{"text": "⚡ Да, выключить принудительно", "style": "danger", "callback_data": "emergency_power_off_confirm"}],
                    [{"text": "Отмена", "callback_data": "power_menu"}],
                ]
            }
        )
        app.ui.send_message(chat_id, text, reply_markup=markup, message_id=message_id)
        return True

    if data == "emergency_power_off_confirm":
        if getattr(app.mqtt, "esp_status", None) != "online":
            app.ui.answer_callback(callback_id, "❌ Модуль питания (ESP8266) не в сети!", alert=True)
            return True

        LOG.warning("Emergency power off triggered by chat_id=%s via ESP8266 FORCE_OFF", chat_id)

        cmd_id = _next_command_id(app.mqtt, "esp")
        app_lock = get_app_state_lock(app)
        with app_lock:
            if not isinstance(getattr(app, "pending_force_off", None), dict):
                app.pending_force_off = {}
            app.pending_force_off[cmd_id] = {
                "chat_id": chat_id,
                "message_id": message_id,
                "ts": time.time(),
            }

        sent_id = app.mqtt.publish_esp_action("FORCE_OFF", command_id=cmd_id)
        if not sent_id:
            with app_lock:
                app.pending_force_off.pop(cmd_id, None)
            app.ui.answer_callback(callback_id, "❌ Сбой отправки команды на ESP8266: MQTT недоступен", alert=True)
            return True

        app.ui.answer_callback(callback_id, "Отправляю аварийное выключение на ESP8266...")

        with app_lock:
            still_pending = cmd_id in app.pending_force_off

        if still_pending:
            text = (
                "<b>⏳ Аварийное выключение отправлено</b>\n\n"
                "Команда удержания кнопки питания (5 секунд) отправлена на ESP8266.\n"
                "Ожидаю подтверждения от контроллера..."
            )
            back_markup = {"inline_keyboard": [app.ui.back_button("power_menu")]}
            app.ui.send_message(chat_id, text, reply_markup=back_markup, message_id=message_id)
        return True

    return False
