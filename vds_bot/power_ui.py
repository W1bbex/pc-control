#!/usr/bin/env python3
"""Power Flow Presentation & Keyboard Markup Layer.

Pure presentation layer conforming to User Rule 3:
- Accepts state DTOs and parameters.
- Returns formatted strings and Telegram inline markups.
- Contains ZERO network I/O, database access, or state mutations.
"""

from __future__ import annotations

import html
from collections.abc import Callable
from typing import Any

from .ui_icons import ICONS


def build_flow_btn(text: str, style: str, callback_data: str, icon: str | None = None) -> dict[str, Any]:
    """Helper to build consistent Telegram inline keyboard button dict."""
    btn: dict[str, Any] = {"text": text, "style": style, "callback_data": callback_data}
    if icon:
        btn["icon_custom_emoji_id"] = icon
    return btn


def get_rebooting_card(unlock: bool, workspace_vpn_label: str | None) -> tuple[str, dict[str, Any]]:
    text = "<b>Перезагрузка ПК</b>\n\nКоманда отправлена. Жду перезапуска Windows."
    if workspace_vpn_label:
        text += f"\nПосле входа запущу рабочий сетап с {html.escape(workspace_vpn_label)}."
    elif unlock:
        text += "\nКогда появится экран входа, разблокирую Windows."
    cancel = build_flow_btn("Отменить ожидание", "danger", "flow_reboot_cancel", ICONS.get("cross"))
    return text, {"inline_keyboard": [[cancel]]}


def resolve_target_mode_info(
    auto_launch_workspace: bool,
    auto_launch_game: bool,
    target_workspace_vpn: str | None,
    target_game: str | None,
    target_game_vpn: str | None,
    stage: str,
) -> tuple[str | None, str | None, str | None]:
    """Resolves target mode identifiers and human labels."""
    if auto_launch_workspace:
        vpn = target_workspace_vpn or "incy"
        vpn_label = "INCY VPN" if vpn == "incy" else "Happ VPN"
        return "workspace", vpn_label, f"Сетап ({vpn_label})"
    elif auto_launch_game:
        game = target_game or "Игра"
        game_map = {
            "minecraft": "Minecraft",
            "warcraft3": "Warcraft 3",
            "gta5": "GTA 5 Legacy",
            "roblox": "Roblox",
            "gtasa": "GTA SA",
        }
        game_label = game_map.get(str(game).lower(), str(game))
        vpn = target_game_vpn or "incy"
        vpn_label = "INCY VPN" if vpn == "incy" else "Happ VPN"
        return "game", f"{game_label} ({vpn_label})", f"Игра: {game_label}"
    elif stage == "UNLOCKING":
        return "unlock", None, "Разблок запланирован"
    return None, None, None


def get_unlocking_markup(auto_game: bool = False, auto_workspace: bool = False) -> dict[str, Any]:
    """Builds inline keyboard for in-progress unlocking stage."""
    cancel_btn = build_flow_btn("Отмена", "danger", "flow_unlock_no", ICONS.get("cross"))
    if auto_game:
        top_btn = build_flow_btn("Игра запланирована", "success", "noop", ICONS.get("game") or ICONS.get("check"))
    elif auto_workspace:
        top_btn = build_flow_btn("Сетап запланирован", "success", "noop", ICONS.get("check"))
    else:
        top_btn = build_flow_btn("+ Запустить рабочий сетап", "primary", "flow_unlock_and_workspace", ICONS.get("apps"))
    return {"inline_keyboard": [[top_btn], [cancel_btn]]}


def get_unlock_success_markup(manual: bool = False) -> tuple[str, dict[str, Any]]:
    """Builds message text and markup for successful unlock."""
    status_title = "<b>ℹ️ Windows разблокирована вручную.</b>" if manual else "<b>✅ Windows разблокирована!</b>"
    happ_icon = ICONS.get("app_happ") or ICONS.get("network")
    incy_icon = ICONS.get("app_incy") or ICONS.get("network")
    cancel_btn = build_flow_btn("Не сейчас", "danger", "flow_workspace_no", ICONS.get("cross"))

    text = f"{status_title}\n\nЗапустить рабочий сетап? Выберите VPN:"
    markup = {
        "inline_keyboard": [
            [
                build_flow_btn("Сетап с INCY", "primary", "workspace_vpn:incy", incy_icon),
                build_flow_btn("Сетап с Happ", "primary", "workspace_vpn:happ", happ_icon),
            ],
            [cancel_btn],
        ]
    }
    return text, markup


def get_unlock_failed_markup(reason: str) -> tuple[str, dict[str, Any]]:
    """Builds message text and markup for failed unlock."""
    safe_reason = html.escape(str(reason))
    text = (
        f"<b>Ошибка разблокировки Windows</b>\n\n"
        f"{safe_reason}\n\n"
        "Пароль отклонён или экран входа недоступен."
    )
    retry_btn = build_flow_btn("Попробовать снова", "success", "flow_unlock_retry", ICONS.get("refresh"))
    cancel_btn = build_flow_btn("Отмена", "danger", "flow_unlock_cancel", ICONS.get("cross"))
    emerg_btn = build_flow_btn("Аварийное выключение", "danger", "emergency_power_off", ICONS.get("power"))
    markup = {"inline_keyboard": [[retry_btn, cancel_btn], [emerg_btn]]}
    return text, markup


def back_markup(back_button_fn: Callable[[str], Any], target: str = "menu") -> dict[str, Any]:
    return {"inline_keyboard": [back_button_fn(target)]}


def get_already_on_text(label: str) -> str:
    return f"ℹ️ <b>Компьютер уже включен!</b>\n\nТекущее состояние: {html.escape(str(label))}"


def get_esp_offline_text(esp_status: Any) -> str:
    safe_status = html.escape(str(esp_status))
    return (
        "<b>❌ Модуль питания (ESP8266) не в сети!</b>\n\n"
        f"Статус платы: <code>{safe_status}</code>.\n\n"
        "Плата ESP8266 отключена от питания или потеряла связь с сервером.\n"
        "Сигнал включения (импульс реле) не может быть доставлен.\n\n"
        "👉 <i>Подключите плату к питанию или включите ПК вручную кнопкой на корпусе.</i>"
    )


def get_esp_send_failed_text() -> str:
    return (
        "<b>❌ Ошибка отправки команды на ESP8266</b>\n\n"
        "Не удалось отправить команду включения в MQTT."
    )


def get_reboot_done_card(session: Any, back_button_fn: Callable[[str], Any]) -> tuple[str, dict[str, Any]]:
    text = f"<b>ПК успешно перезагружен!</b>\n\nСостояние: {html.escape(str(session))}"
    lock_btn = build_flow_btn("Разблокировать Windows", "success", "unlock_windows_manual", ICONS.get("lock"))
    markup = {"inline_keyboard": [[lock_btn], back_button_fn("menu")]}
    return text, markup


def get_reboot_failed_card(reason: str, back_button_fn: Callable[[str], Any]) -> tuple[str, dict[str, Any]]:
    safe_reason = html.escape(str(reason)[:300])
    text = (
        "<b>❌ Перезагрузка отклонена.</b>\n\n"
        f"{safe_reason}"
    )
    return text, back_markup(back_button_fn, "power_menu")


def get_unlock_skipped_card(powering_on: bool, back_button_fn: Callable[[str], Any]) -> tuple[str, dict[str, Any]]:
    if powering_on:
        text = "<b>ПК запускается</b>\n\nРазблокировка Windows пропущена."
    else:
        text = "<b>Разблокировка Windows пропущена</b>\n\nЗапуск сценария отменён."
    return text, back_markup(back_button_fn, "menu")


def get_unlock_cancelled_card(back_button_fn: Callable[[str], Any]) -> tuple[str, dict[str, Any]]:
    return "<b>Разблокировка отменена.</b>", back_markup(back_button_fn, "menu")


def get_workspace_skipped_card(back_button_fn: Callable[[str], Any]) -> tuple[str, dict[str, Any]]:
    text = "<b>Windows готова к работе</b>\n\nЗапуск рабочего сетапа пропущен."
    return text, back_markup(back_button_fn, "menu")


def get_setup_cancelled_card(
    is_game: bool, back_button_fn: Callable[[str], Any], *, delivered: bool = True
) -> tuple[str, dict[str, Any]]:
    if not delivered:
        text = (
            "<b>⚠️ Отмена не доставлена на ПК (сбой MQTT)</b>\n\n"
            "Мониторинг остановлен, но агент мог продолжить локальный запуск."
        )
        return text, back_markup(back_button_fn, "menu")
    text = "<b>Запуск игры отменён.</b>" if is_game else "<b>Запуск рабочего сетапа отменён.</b>"
    return text, back_markup(back_button_fn, "menu")


def get_flow_timeout_card(is_reboot: bool, back_button_fn: Callable[[str], Any]) -> tuple[str, dict[str, Any]]:
    if is_reboot:
        text = "<b>Время ожидания перезагрузки истекло.</b>\n\nПК не вернулся в сеть в течение 5 минут."
    else:
        text = (
            "⏱ <b>Время ожидания запуска ПК истекло.</b>\n\n"
            "Процесс был автоматически отменён по таймауту безопасности (5 минут)."
        )
    return text, back_markup(back_button_fn, "menu")


def get_shutdown_schedule_confirm_card(target_text: str, candidate_ts: float) -> tuple[str, dict[str, Any]]:
    markup = {
        "inline_keyboard": [
            [{"text": "Установить таймер", "style": "success", "callback_data": f"shutdown_schedule_confirm:{int(candidate_ts)}"}],
            [{"text": "Отмена", "callback_data": "shutdown_pc"}],
        ]
    }
    return f"<b>Подтверди выключение</b>\n\nПК будет выключен <b>{html.escape(target_text)}</b>.", markup


def get_shutdown_timeout_card(acknowledged: bool, back_button_fn: Callable[[str], Any]) -> tuple[str, dict[str, Any]]:
    emerg_btn = build_flow_btn("Аварийное выключение (ESP)", "danger", "emergency_power_off", ICONS.get("power"))
    markup = {"inline_keyboard": [[emerg_btn], back_button_fn("power_menu")]}
    if acknowledged:
        text = (
            "<b>⚠️ Связь потеряна, состояние ПК неизвестно.</b>\n\n"
            "Команда выключения была принята Windows, но подтверждение завершения работы не получено за 2 минуты."
        )
    else:
        text = "<b>❌ Выключение не подтверждено.</b>\n\nWindows не ответила на команду выключения за 2 минуты."
    return text, markup


def get_ag_timeout_card(action_kind: str, has_message_id: bool, back_button_fn: Callable[[str], Any]) -> tuple[str, dict[str, Any]]:
    action_name = {
        "list": "запрос списка профилей",
        "switch": "переключение профиля",
        "restart": "перезапуск IDE",
        "heal": "лечение Antigravity & VPN",
        "export": "экспорт аккаунтов",
    }.get(action_kind, "операция с Antigravity")
    back_target = "antigravity_menu" if has_message_id else "menu"
    text = f"⏱ <b>Таймаут: {action_name}</b>\n\nDesktop-агент не прислал ответ за 60 секунд."
    return text, back_markup(back_button_fn, back_target)


def get_activity_timeout_card(back_button_fn: Callable[[str], Any]) -> tuple[str, dict[str, Any]]:
    text = "⏱ <b>Desktop-агент не прислал статистику активности вовремя.</b>"
    return text, back_markup(back_button_fn, "menu")


def get_console_timeout_text(command: Any) -> str:
    cmd_short = html.escape(str(command)[:40])
    return f"⏱ <b>Таймаут выполнения команды:</b>\n<code>{cmd_short}</code>\n\nАгент не прислал ответ за 60 секунд."


def get_shutdown_confirmed_text() -> str:
    return "<b>✅ ПК перестал отвечать после принятой команды выключения.</b>"


def get_shutdown_schedule_save_error_text() -> str:
    return (
        "<b>❌ Не удалось сохранить таймер выключения.</b>\n\n"
        "Ошибка записи <code>state.json</code> на диск — таймер не установлен."
    )


def get_shutdown_schedule_set_text(target_text: str) -> str:
    safe_target = html.escape(target_text)
    return (
        f"<b>✅ Таймер установлен.</b>\n\n"
        f"ПК выключится <b>{safe_target}</b>. Таймер сохранится после перезапуска бота."
    )


def get_shutdown_dispatched_text(source: str) -> str:
    label = "по таймеру" if source == "schedule" else "вручную"
    return f"<b>🛑 Команда выключения отправлена {label}.</b>\n\nЖду ответ Windows…"


def get_manual_unlock_in_flight_text() -> str:
    return "<b>🔐 Разблокировка уже выполняется...</b>\n\nОжидаю подтверждения от Windows."


def get_manual_unlock_waiting_text() -> str:
    return (
        "<b>🔐 Ожидаю экран входа Windows...</b>\n\n"
        "Как только система сообщит о готовности к вводу, будет передан пароль."
    )


def get_reboot_unlock_waiting_text() -> str:
    return (
        "<b>ПК перезагрузился!</b>\n\n"
        "Ожидаю готовность экрана входа Windows для ввода пароля..."
    )


def render_launch_card(
    ui: Any,
    *,
    stage: str,
    elapsed: int,
    session_status: str,
    system_status: str,
    target_mode: str | None,
    target_detail: str | None,
    target_label: str | None,
    unlock_attempts: int,
    win_elapsed: int | None,
    logon_elapsed: int | None,
    unlocked_elapsed: int | None,
    is_delayed: bool,
    auto_game: bool,
    auto_workspace: bool,
) -> tuple[str, dict[str, Any]]:
    """Build text and inline markup for the active power/unlock progress card."""
    templates = getattr(ui, "templates", None)
    if templates is not None and hasattr(templates, "launch_card_text"):
        text = templates.launch_card_text(
            stage=stage,
            elapsed_seconds=elapsed,
            session_status=session_status,
            system_status=system_status,
            target_mode=target_mode,
            target_detail=target_detail,
            unlock_attempts=unlock_attempts,
            win_online_elapsed=win_elapsed,
            logon_ready_elapsed=logon_elapsed,
            unlocked_elapsed=unlocked_elapsed,
            is_delayed=is_delayed,
        )
        markup = launch_card_markup(
            stage=stage,
            target_mode=target_mode,
            target_label=target_label,
            show_emergency=is_delayed,
        )
        return text, markup
    return "<b>ПК запускается...</b>", get_unlocking_markup(auto_game=auto_game, auto_workspace=auto_workspace)


def _icon_btn(text: str, style: str, callback_data: str, icon_id: str | None) -> dict[str, Any]:
    btn: dict[str, Any] = {"text": text, "style": style, "callback_data": callback_data}
    if icon_id:
        btn["icon_custom_emoji_id"] = icon_id
    return btn


def reboot_menu_markup(back_button_fn: Callable[[str], list[dict[str, Any]]]) -> dict[str, Any]:
    refresh = ICONS.get("refresh")
    return {
        "inline_keyboard": [
            [_icon_btn("Перезагрузка + Разблок", "success", "reboot_ask:unlock", refresh)],
            [_icon_btn("Только перезагрузка", "primary", "reboot_ask:plain", refresh)],
            back_button_fn("power_menu"),
        ]
    }


def launch_card_markup(
    stage: str = "POWERING_ON",
    target_mode: str | None = None,
    target_label: str | None = None,
    show_emergency: bool = False,
) -> dict[str, Any]:
    rows: list[list[dict[str, Any]]] = []
    if target_mode is None and stage == "POWERING_ON":
        rows.append([_icon_btn("Разблок + Сетап", "success", "flow_unlock_and_workspace", ICONS.get("apps"))])
        rows.append([
            _icon_btn("Только разблок", "primary", "flow_unlock_yes", ICONS.get("lock")),
            _icon_btn("Разблок + Игра", "primary", "flow_unlock_and_game", ICONS.get("game")),
        ])
        rows.append([_icon_btn("Без разблокировки", "danger", "flow_unlock_no", ICONS.get("cross"))])
    else:
        rows.append([_icon_btn(target_label or "Разблок запланирован", "success", "noop", ICONS.get("check"))])
        rows.append([_icon_btn("Отмена", "danger", "flow_unlock_no", ICONS.get("cross"))])

    if show_emergency:
        alert_icon = ICONS.get("alert") or ICONS.get("power")
        rows.append([_icon_btn("Аварийное выключение", "danger", "emergency_power_off", alert_icon)])
    return {"inline_keyboard": rows}


def emergency_power_off_confirm_markup() -> dict[str, Any]:
    return {
        "inline_keyboard": [
            [_icon_btn("Да, выключить принудительно", "danger", "emergency_power_off_confirm", ICONS.get("power"))],
            [_icon_btn("Отмена", "primary", "power_menu", ICONS.get("cross"))],
        ]
    }
