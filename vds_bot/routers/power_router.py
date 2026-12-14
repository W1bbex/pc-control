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


def _set_power_flow_selecting_mode(app, value: bool, *, require_msg_id: int | None = None) -> None:
    pf = getattr(app, "power_flow", None)
    if pf is None:
        return
    if require_msg_id is not None and (not require_msg_id or getattr(pf, "message_id", None) != require_msg_id):
        return
    pf_lock = getattr(pf, "_lock", None)
    if pf_lock is not None:
        with pf_lock:
            pf.selecting_mode = value
    else:
        pf.selecting_mode = value


def _trigger_reboot(app, chat_id: int, message_id: int, callback_id: str, *, unlock: bool, workspace_vpn=None) -> None:
    if not _is_pc_agent_online(app):
        app.ui.answer_callback(callback_id, "ПК не в сети. Перезагрузка невозможна.", alert=True)
        return

    use_system = app.mqtt.system_status == "online"
    use_desktop = not use_system and getattr(app.mqtt, "desktop_status", None) == "online"
    if not (use_system or use_desktop):
        app.ui.answer_callback(callback_id, "Не удалось отправить команду перезагрузки.", alert=True)
        app.ui.send_message(
            chat_id,
            "Не удалось отправить команду перезагрузки. MQTT недоступен.",
            reply_markup={"inline_keyboard": [app.ui.back_button("power_menu")]},
            message_id=message_id,
        )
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
        app.ui.send_message(
            chat_id,
            "Не удалось отправить команду перезагрузки. MQTT недоступен.",
            reply_markup={"inline_keyboard": [app.ui.back_button("power_menu")]},
            message_id=message_id,
        )
        return

    if hasattr(app.power_flow, "send_rebooting_card"):
        app.power_flow.send_rebooting_card(flow_id)
    toast = "Перезагружаю с авторазблоком..." if unlock else "Перезагружаю..."
    app.ui.answer_callback(callback_id, toast)
    if hasattr(app.mqtt, "publish_esp_action"):
        app.mqtt.publish_esp_action("LED_OFF")


def _handle_power_menu(app, data: str, chat_id: int, message_id: int, callback_id: str) -> bool:
    with get_app_state_lock(app):
        app.current_menu_view = "power_menu"
        app.awaiting_shutdown_time_chat_id = None
    _set_power_flow_selecting_mode(app, False)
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


def _parse_power_on_selection(data: str) -> tuple[str | None, str | None] | None:
    if data == "power_on":
        return None, None
    if data.startswith("power_start_game:"):
        _, _, selection = data.partition(":")
        game, _, vpn = selection.partition(":")
        if game not in GAME_INFO or vpn not in {"incy", "happ"}:
            return None
        return game, vpn
    vpn = data.split(":", 1)[1]
    if vpn not in {"incy", "happ", "plain"}:
        return None
    return None, vpn


def _handle_power_on(app, data: str, chat_id: int, message_id: int, callback_id: str) -> bool:
    parsed = _parse_power_on_selection(data)
    if parsed is None:
        return False
    game, vpn = parsed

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
        app.ui.send_message(
            chat_id,
            "<b>Включение ПК</b>\n\nВыберите VPN для рабочего сетапа, игру или только включение.",
            reply_markup=app.ui.startup_options_markup(power_on=True),
            message_id=message_id,
        )
        return True

    app.physical_btn.revoke_morse_eligibility()
    app.save_state()
    app.ui.answer_callback(callback_id, "Запускаю ПК...")
    plan = {"vpn": vpn, "game": game} if vpn != "plain" else {}
    app.power_flow.start_power_on(chat_id, message_id=message_id, **plan)
    return True


def _handle_unlock_manual(app, data: str, chat_id: int, message_id: int, callback_id: str) -> bool:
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
        app.ui.send_message(
            chat_id,
            "<b>Разблокировка Windows</b>\n\nВыберите VPN для рабочего сетапа, игру или только разблокировку.",
            reply_markup=app.ui.startup_options_markup(power_on=False),
            message_id=message_id,
        )
        return True
    vpn = data.split(":", 1)[1]
    app.ui.answer_callback(callback_id, "Разблокирую...")
    unlock_plan: dict[str, Any] = {} if vpn == "plain" else {"auto_launch_workspace": True, "workspace_vpn": vpn}
    app.power_flow.start_manual_unlock(chat_id, message_id=message_id, **unlock_plan)
    return True


def _handle_lock_windows(app, data: str, chat_id: int, message_id: int, callback_id: str) -> bool:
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


def _send_desktop_quick_action(
    app,
    callback_id: str,
    action: str,
    *,
    payload: dict[str, Any] | None = None,
    ok_toast: str,
    fail_toast: str,
) -> bool:
    if getattr(app.mqtt, "desktop_status", None) != "online":
        app.ui.answer_callback(callback_id, "Desktop-агент не в сети.", alert=True)
        return True
    cmd_id = app.mqtt.publish_desktop_action(action, payload) if payload is not None else app.mqtt.publish_desktop_action(action)
    if cmd_id:
        app.ui.answer_callback(callback_id, ok_toast)
    else:
        app.ui.answer_callback(callback_id, fail_toast, alert=True)
    return True


def _handle_toggle_screen(app, data: str, chat_id: int, message_id: int, callback_id: str) -> bool:
    return _send_desktop_quick_action(
        app,
        callback_id,
        "screen_off",
        ok_toast="Переключаю экран...",
        fail_toast="❌ Не удалось отправить команду: MQTT недоступен",
    )


def _handle_minimize_windows(app, data: str, chat_id: int, message_id: int, callback_id: str) -> bool:
    return _send_desktop_quick_action(
        app,
        callback_id,
        "minimize_all",
        ok_toast="Сворачиваю окна...",
        fail_toast="❌ Не удалось отправить команду: MQTT недоступен",
    )


def _handle_toggle_stealth(app, data: str, chat_id: int, message_id: int, callback_id: str) -> bool:
    return _send_desktop_quick_action(
        app,
        callback_id,
        "stealth_mode",
        payload={"state": "toggle"},
        ok_toast="Переключаю режим скрытности...",
        fail_toast="❌ Не удалось переключить скрытность: MQTT недоступен",
    )


def _handle_stealth_state(app, data: str, chat_id: int, message_id: int, callback_id: str) -> bool:
    from vds_bot.action_helpers import apply_stealth_state

    state = "on" if data == "stealth_on" else "off"
    apply_stealth_state(app, chat_id, state, message_id=message_id, is_command=False, callback_id=callback_id)
    return True


def _handle_sleep_pc(app, data: str, chat_id: int, message_id: int, callback_id: str) -> bool:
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


def _handle_sleep_confirm(app, data: str, chat_id: int, message_id: int, callback_id: str) -> bool:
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


def _handle_reboot_menu(app, data: str, chat_id: int, message_id: int, callback_id: str) -> bool:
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


def _handle_reboot_ask(app, data: str, chat_id: int, message_id: int, callback_id: str) -> bool:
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


def _handle_reboot_unlock(app, data: str, chat_id: int, message_id: int, callback_id: str) -> bool:
    _, _, vpn = data.partition(":")
    _trigger_reboot(app, chat_id, message_id, callback_id, unlock=True, workspace_vpn=vpn or None)
    return True


def _handle_reboot_confirm(app, data: str, chat_id: int, message_id: int, callback_id: str) -> bool:
    _trigger_reboot(app, chat_id, message_id, callback_id, unlock=False)
    return True


def _handle_flow_reboot_cancel(app, data: str, chat_id: int, message_id: int, callback_id: str) -> bool:
    app.ui.answer_callback(callback_id, "Ожидание отменено")
    app.power_flow.reset_flow()
    app.ui.send_message(
        chat_id,
        "<b>Ожидание перезагрузки отменено.</b>",
        reply_markup=app._power_menu_markup(),
        message_id=message_id,
    )
    return True


def _handle_shutdown_pc(app, data: str, chat_id: int, message_id: int, callback_id: str) -> bool:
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


def _handle_shutdown_now(app, data: str, chat_id: int, message_id: int, callback_id: str) -> bool:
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


def _handle_shutdown_now_confirm(app, data: str, chat_id: int, message_id: int, callback_id: str) -> bool:
    app.ui.answer_callback(callback_id)
    app.scheduler.request_shutdown(chat_id, source="manual", message_id=message_id)
    return True


def _handle_shutdown_at_time(app, data: str, chat_id: int, message_id: int, callback_id: str) -> bool:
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


def _handle_shutdown_after(app, data: str, chat_id: int, message_id: int, callback_id: str) -> bool:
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


def _handle_shutdown_schedule_confirm(app, data: str, chat_id: int, message_id: int, callback_id: str) -> bool:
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


def _handle_shutdown_schedule_cancel(app, data: str, chat_id: int, message_id: int, callback_id: str) -> bool:
    with get_app_state_lock(app):
        had_schedule = getattr(app, "scheduled_shutdown_ts", None) is not None or getattr(app, "shutdown_candidate_ts", None) is not None
        already_dispatched = bool(not had_schedule and getattr(app, "pending_shutdown_cmd_id", None))
        app.scheduled_shutdown_ts = None
        app.shutdown_candidate_ts = None
        app._scheduled_shutdown_seq = getattr(app, "_scheduled_shutdown_seq", 0) + 1
    if already_dispatched:
        app.ui.answer_callback(callback_id, "Таймер уже сработал, команда выключения отправлена", alert=True)
        app.ui.send_message(
            chat_id,
            "<b>⏳ Таймер уже сработал, команда выключения отправлена.</b>\n\nОтменить его через таймер больше нельзя.",
            reply_markup=app.ui.shutdown_menu_markup(),
            message_id=message_id,
        )
        return True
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


def _handle_emergency_power_off(app, data: str, chat_id: int, message_id: int, callback_id: str) -> bool:
    if getattr(app.mqtt, "esp_status", None) != "online":
        app.ui.answer_callback(callback_id, "❌ Модуль питания (ESP8266) не в сети!", alert=True)
        return True

    _set_power_flow_selecting_mode(app, True, require_msg_id=message_id)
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


def _handle_emergency_power_off_confirm(app, data: str, chat_id: int, message_id: int, callback_id: str) -> bool:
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


_EXACT_HANDLERS = {
    "power_menu": _handle_power_menu,
    "power_on": _handle_power_on,
    "unlock_windows_manual": _handle_unlock_manual,
    "unlock_start:incy": _handle_unlock_manual,
    "unlock_start:happ": _handle_unlock_manual,
    "unlock_start:plain": _handle_unlock_manual,
    "lock_windows": _handle_lock_windows,
    "toggle_screen": _handle_toggle_screen,
    "minimize_windows": _handle_minimize_windows,
    "toggle_stealth": _handle_toggle_stealth,
    "stealth_toggle": _handle_toggle_stealth,
    "stealth_on": _handle_stealth_state,
    "stealth_off": _handle_stealth_state,
    "sleep_pc": _handle_sleep_pc,
    "sleep_confirm": _handle_sleep_confirm,
    "reboot_pc": _handle_reboot_menu,
    "reboot_ask:unlock": _handle_reboot_ask,
    "reboot_ask:plain": _handle_reboot_ask,
    "reboot_unlock": _handle_reboot_unlock,
    "reboot_unlock:incy": _handle_reboot_unlock,
    "reboot_unlock:happ": _handle_reboot_unlock,
    "reboot_confirm": _handle_reboot_confirm,
    "flow_reboot_cancel": _handle_flow_reboot_cancel,
    "shutdown_pc": _handle_shutdown_pc,
    "shutdown_now": _handle_shutdown_now,
    "shutdown_now_confirm": _handle_shutdown_now_confirm,
    "shutdown_at_time": _handle_shutdown_at_time,
    "shutdown_schedule_cancel": _handle_shutdown_schedule_cancel,
    "emergency_power_off": _handle_emergency_power_off,
    "emergency_power_off_confirm": _handle_emergency_power_off_confirm,
}

_PREFIX_HANDLERS = (
    ("power_start:", _handle_power_on),
    ("power_start_game:", _handle_power_on),
    ("shutdown_after:", _handle_shutdown_after),
    ("shutdown_schedule_confirm:", _handle_shutdown_schedule_confirm),
)


def route_power_callback(app, data: str, chat_id: int, message_id: int, callback_id: str) -> bool:
    """Handle power-related callback queries. Returns True if handled, False otherwise."""
    handler = _EXACT_HANDLERS.get(data)
    if handler is not None:
        return handler(app, data, chat_id, message_id, callback_id)

    for prefix, prefix_handler in _PREFIX_HANDLERS:
        if data.startswith(prefix):
            return prefix_handler(app, data, chat_id, message_id, callback_id)

    return False
