#!/usr/bin/env python3
"""Workspace Router: handles callbacks for apps menu, single app launches, workspace setup, and game launches."""

from __future__ import annotations

import html
import logging
from typing import Any

from vds_bot.bot_state import get_app_state_lock
from vds_bot.card_ownership import navigate_card

from ..workspace_steps import GAME_INFO

LOG = logging.getLogger("pc-control-bot.routers.workspace")


def _vpn_label(vpn: str) -> str:
    return "INCY" if vpn == "incy" else "Happ"


def _set_selecting_mode(app: Any, value: bool) -> None:
    app.power_flow.selecting_mode = value


def _start_direct_setup(app: Any, chat_id: int, message_id: int, callback_id: str, *, prefix: str) -> str | None:
    from vds_bot.power_flow import PowerFlowStage

    sys_status = getattr(app.mqtt, "system_status", None)
    sess_status = getattr(app.mqtt, "system_session", None)
    if sys_status != "online" or sess_status != "unlocked":
        app.ui.answer_callback(callback_id, "🔒 Windows заблокирована или недоступна. Сначала разблокируйте ПК.", alert=True)
        return None
    if getattr(app.power_flow, "stage", None) == PowerFlowStage.WORKSPACE_RUNNING:
        app.ui.answer_callback(callback_id, "ℹ️ Сценарий уже запускается.", alert=True)
        return None
    ws_id = app.power_flow.start_direct_setup(chat_id, message_id=message_id, prefix=prefix, reject_if_running=True)
    if not ws_id:
        app.ui.answer_callback(callback_id, "ℹ️ Сценарий уже запускается.", alert=True)
        return None
    return str(ws_id)


def _prompt_locked_screen(
    app: Any,
    chat_id: int,
    message_id: int,
    *,
    button_text: str,
    icon_key: str,
    confirm_callback: str,
) -> None:
    from vds_bot.ui_icons import ICONS

    markup = {
        "inline_keyboard": [
            [
                {
                    "text": button_text,
                    "style": "success",
                    "icon_custom_emoji_id": ICONS.get(icon_key),
                    "callback_data": confirm_callback,
                },
            ],
            [
                {
                    "text": "Отмена",
                    "style": "danger",
                    "icon_custom_emoji_id": ICONS.get("cross"),
                    "callback_data": "menu",
                },
            ],
        ]
    }
    app.ui.send_message(chat_id, "<b>Windows не разблокирована.</b>\n\nРазблокировать сейчас?", reply_markup=markup, message_id=message_id)


def _handle_apps_menu(app: Any, data: str, chat_id: int, message_id: int, callback_id: str) -> bool:
    with get_app_state_lock(app):
        navigate_card(app, "apps_menu", chat_id=chat_id, message_id=message_id)
    app.ui.answer_callback(callback_id)
    app.ui.send_message(chat_id, app.ui.templates.apps_menu_text(), reply_markup=app.ui.templates.apps_menu_markup(), message_id=message_id)
    return True


def _handle_press_esc(app: Any, data: str, chat_id: int, message_id: int, callback_id: str) -> bool:
    cmd_id = app.mqtt.publish_desktop_action("press_esc", {"count": 1})
    if cmd_id:
        app.ui.answer_callback(callback_id, "Команда ESC отправлена.")
    else:
        app.ui.answer_callback(callback_id, "Не удалось отправить ESC. MQTT недоступен.", alert=True)
    return True


def _handle_noop(app: Any, data: str, chat_id: int, message_id: int, callback_id: str) -> bool:
    app.ui.answer_callback(callback_id)
    return True


def _handle_power_game_menu(app: Any, data: str, chat_id: int, message_id: int, callback_id: str) -> bool:
    with get_app_state_lock(app):
        navigate_card(app, "game_menu", chat_id=chat_id, message_id=message_id)
    app.ui.answer_callback(callback_id)
    app.ui.send_message(
        chat_id,
        "<b>Игра после включения ПК</b>\n\nВыберите игру, затем VPN.",
        reply_markup=app.ui.templates.game_choice_markup("power_game"),
        message_id=message_id,
    )
    return True


def _handle_power_game_select(app: Any, data: str, chat_id: int, message_id: int, callback_id: str) -> bool:
    game = data.split(":", 1)[1]
    if game not in GAME_INFO:
        return False
    app.ui.answer_callback(callback_id)
    game_name = html.escape(str(GAME_INFO[game]["name"] or game))
    app.ui.send_message(
        chat_id,
        f"<b>{game_name}</b>\n\nВыберите VPN. ПК включится, а игра запустится после входа в Windows.",
        reply_markup=app.ui.templates.game_vpn_choice_markup(game, "power_start_game"),
        message_id=message_id,
    )
    return True


def _handle_flow_unlock_and_workspace(app: Any, data: str, chat_id: int, message_id: int, callback_id: str) -> bool:
    app.ui.answer_callback(callback_id)
    _set_selecting_mode(app, True)
    text = "<b>🌐 Выберите VPN для рабочего сетапа:</b>\n\nСетап и VPN запустятся автоматически сразу после разблокировки ПК."
    markup = app.ui.templates.workspace_vpn_choice_markup(active_vpn=getattr(app, "chosen_vpn", "incy"), prefix="flow_workspace_vpn")
    app.ui.send_message(chat_id, text, reply_markup=markup, message_id=message_id)
    return True


def _handle_flow_workspace_vpn(app: Any, data: str, chat_id: int, message_id: int, callback_id: str) -> bool:
    selected_vpn = data.split(":", 1)[1] if ":" in data else "incy"
    app.chosen_vpn = selected_vpn
    app.save_state()
    app.ui.answer_callback(callback_id, f"🚀 Сетап ({_vpn_label(selected_vpn)} VPN) запланирован!")
    app.power_flow.selecting_mode = False
    app.power_flow.set_auto_launch_workspace(True, vpn=selected_vpn, chat_id=chat_id, message_id=message_id)
    return True


def _handle_flow_unlock_decision(app: Any, data: str, chat_id: int, message_id: int, callback_id: str) -> bool:
    app.ui.answer_callback(callback_id)
    _set_selecting_mode(app, False)
    app.power_flow.handle_unlock_decision(data, chat_id, message_id=message_id)
    return True


def _handle_flow_unlock_retry(app: Any, data: str, chat_id: int, message_id: int, callback_id: str) -> bool:
    app.ui.answer_callback(callback_id, "Повторяю разблокировку...")
    _set_selecting_mode(app, False)
    app.power_flow.handle_unlock_retry(chat_id)
    return True


def _handle_flow_unlock_cancel(app: Any, data: str, chat_id: int, message_id: int, callback_id: str) -> bool:
    app.ui.answer_callback(callback_id)
    _set_selecting_mode(app, False)
    app.power_flow.handle_unlock_cancel(chat_id)
    return True


def _handle_flow_unlock_and_game(app: Any, data: str, chat_id: int, message_id: int, callback_id: str) -> bool:
    from vds_bot.ui_icons import ICONS

    with get_app_state_lock(app):
        navigate_card(app, "game_menu", chat_id=chat_id, message_id=message_id)
    app.ui.answer_callback(callback_id)
    _set_selecting_mode(app, True)
    game_icon = ICONS.get("game")
    game_tag = f'<tg-emoji emoji-id="{game_icon}">🎮</tg-emoji> ' if game_icon else ""
    text = f"<b>{game_tag}Выберите игру для запуска:</b>\n\nИгра и VPN запустятся автоматически после разблокировки ПК."
    app.ui.send_message(chat_id, text, reply_markup=app.ui.templates.game_choice_markup("flow_game"), message_id=message_id)
    return True


def _handle_flow_game_select(app: Any, data: str, chat_id: int, message_id: int, callback_id: str) -> bool:
    from vds_bot.ui_icons import ICONS

    with get_app_state_lock(app):
        navigate_card(app, "game_menu", chat_id=chat_id, message_id=message_id)
    _set_selecting_mode(app, True)
    game_key = data.split(":", 1)[1]
    game_name = GAME_INFO.get(game_key, {}).get("name", game_key)
    app.ui.answer_callback(callback_id, f"Выбрана {game_name}")
    net_icon = ICONS.get("network") or ICONS.get("wifi")
    net_tag = f'<tg-emoji emoji-id="{net_icon}">🌐</tg-emoji> ' if net_icon else ""
    text = f"<b>{net_tag}Выберите VPN для {html.escape(str(game_name))}:</b>"
    app.ui.send_message(chat_id, text, reply_markup=app.ui.templates.game_vpn_choice_markup(game_key, "flow_game_vpn"), message_id=message_id)
    return True


def _handle_flow_game_vpn(app: Any, data: str, chat_id: int, message_id: int, callback_id: str) -> bool:
    parts = data.split(":")
    game_key = parts[1] if len(parts) > 1 else "gta5"
    selected_vpn = parts[2] if len(parts) > 2 else "incy"
    game_name = GAME_INFO.get(game_key, {}).get("name", game_key)
    app.ui.answer_callback(callback_id, f"{game_name} ({_vpn_label(selected_vpn)} VPN) запланирована!")
    app.power_flow.selecting_mode = False
    app.power_flow.set_auto_launch_game(game=game_key, vpn=selected_vpn, chat_id=chat_id, message_id=message_id)
    return True


def _handle_game_start_direct(app: Any, data: str, chat_id: int, message_id: int, callback_id: str) -> bool:
    from vds_bot.health_engine import PCState
    from vds_bot.ui_icons import ICONS

    with get_app_state_lock(app):
        navigate_card(app, "game_menu", chat_id=chat_id, message_id=message_id)
    pc_state = app.mqtt.health.evaluate_pc_state(app.monitoring.telemetry_age())
    if (pc_state.state != PCState.DEGRADED or getattr(pc_state, "system_status", None) == "online") and pc_state.session_status == "unlocked":
        app.ui.answer_callback(callback_id)
        game_icon = ICONS.get("game")
        game_tag = f'<tg-emoji emoji-id="{game_icon}">🎮</tg-emoji> ' if game_icon else ""
        text = f"<b>{game_tag}Запуск игрового сетапа</b>\n\nВыберите игру для запуска:"
        app.ui.send_message(chat_id, text, reply_markup=app.ui.templates.game_choice_markup("direct_game"), message_id=message_id)
    elif pc_state.state == PCState.DEGRADED:
        app.ui.answer_callback(callback_id)
        safe_label = html.escape(str(pc_state.label or "Ограниченная работа"))
        safe_reason = html.escape(str(pc_state.reason or "Системный агент не подтверждает состояние ПК"))
        text = f"<b>{safe_label}</b>\n\n{safe_reason}\n\nДождитесь восстановления системного агента перед запуском."
        app.ui.send_message(
            chat_id,
            text,
            reply_markup={"inline_keyboard": [app.ui.templates.back_button("menu")]},
            message_id=message_id,
        )
    elif pc_state.state in (PCState.LOCKED, PCState.BOOTING):
        app.ui.answer_callback(callback_id)
        _prompt_locked_screen(
            app,
            chat_id,
            message_id,
            button_text="Разблокировать и запустить игру",
            icon_key="game",
            confirm_callback="flow_unlock_and_game",
        )
    else:
        app.ui.answer_callback(callback_id)
        safe_label = html.escape(str(pc_state.label or ""))
        safe_reason = html.escape(str(pc_state.reason or ""))
        text = f"<b>{safe_label}</b>\n\n{safe_reason}\n\nВыберите игру для запуска после включения ПК."
        app.ui.send_message(chat_id, text, reply_markup=app.ui.templates.game_choice_markup("power_game"), message_id=message_id)
    return True


def _handle_direct_game_select(app: Any, data: str, chat_id: int, message_id: int, callback_id: str) -> bool:
    game_key = data.split(":", 1)[1]
    game_name = GAME_INFO.get(game_key, {}).get("name", game_key)
    app.ui.answer_callback(callback_id, f"Выбрана {game_name}")
    text = f"<b>🌐 Выберите VPN для {html.escape(str(game_name))}:</b>"
    app.ui.send_message(chat_id, text, reply_markup=app.ui.templates.game_vpn_choice_markup(game_key, "direct_game_vpn"), message_id=message_id)
    return True


def _handle_direct_game_vpn(app: Any, data: str, chat_id: int, message_id: int, callback_id: str) -> bool:
    parts = data.split(":")
    game_key = parts[1] if len(parts) > 1 else "gta5"
    selected_vpn = parts[2] if len(parts) > 2 else "incy"
    ws_id = _start_direct_setup(app, chat_id, message_id, callback_id, prefix="game")
    if not ws_id:
        return True
    game_name = GAME_INFO.get(game_key, {}).get("name", game_key)
    app.ui.answer_callback(callback_id, f"Запускаю {game_name} ({_vpn_label(selected_vpn)} VPN)...")
    app.workspace.start_async_game_setup(
        chat_id,
        card_message_id=message_id,
        game=game_key,
        vpn=selected_vpn,
        workspace_id=ws_id,
    )
    return True


def _handle_flow_workspace_no(app: Any, data: str, chat_id: int, message_id: int, callback_id: str) -> bool:
    app.ui.answer_callback(callback_id)
    app.power_flow.handle_workspace_decision(data, chat_id, app.workspace.start_async_workspace_setup, message_id=message_id)
    return True


def _handle_workspace_vpn(app: Any, data: str, chat_id: int, message_id: int, callback_id: str) -> bool:
    selected_vpn = data.split(":", 1)[1]
    ws_id = _start_direct_setup(app, chat_id, message_id, callback_id, prefix="ws")
    if not ws_id:
        return True
    app.chosen_vpn = selected_vpn
    app.save_state()
    app.ui.answer_callback(callback_id, f"Выбран {_vpn_label(selected_vpn)} VPN! Запускаю...")
    app.workspace.start_async_workspace_setup(
        chat_id,
        card_message_id=message_id,
        workspace_id=ws_id,
        vpn=selected_vpn,
    )
    return True


def _handle_workspace_start_direct(app: Any, data: str, chat_id: int, message_id: int, callback_id: str) -> bool:
    from vds_bot.health_engine import PCState

    with get_app_state_lock(app):
        navigate_card(app, "workspace_menu", chat_id=chat_id, message_id=message_id)
    pc_state = app.mqtt.health.evaluate_pc_state(app.monitoring.telemetry_age())
    if (pc_state.state != PCState.DEGRADED or getattr(pc_state, "system_status", None) == "online") and pc_state.session_status == "unlocked":
        app.ui.answer_callback(callback_id)
        text = app.ui.templates.workspace_vpn_choice_text()
        if not isinstance(text, str) or not text:
            text = "<b>Запуск рабочего сетапа</b>\n\nВыберите VPN для подключения:"
        markup = app.ui.templates.workspace_vpn_choice_markup(active_vpn=getattr(app, "chosen_vpn", "incy"))
        app.ui.send_message(chat_id, text, reply_markup=markup, message_id=message_id)
    elif pc_state.state == PCState.DEGRADED:
        app.ui.answer_callback(callback_id)
        safe_label = html.escape(str(pc_state.label or "Ограниченная работа"))
        safe_reason = html.escape(str(pc_state.reason or "Системный агент не подтверждает состояние ПК"))
        text = f"<b>{safe_label}</b>\n\n{safe_reason}\n\nДождитесь восстановления системного агента перед запуском."
        app.ui.send_message(
            chat_id,
            text,
            reply_markup={"inline_keyboard": [app.ui.templates.back_button("menu")]},
            message_id=message_id,
        )
    elif pc_state.state in (PCState.LOCKED, PCState.BOOTING):
        app.ui.answer_callback(callback_id)
        _prompt_locked_screen(
            app,
            chat_id,
            message_id,
            button_text="Разблокировать и запустить",
            icon_key="apps",
            confirm_callback="flow_unlock_and_workspace",
        )
    else:
        app.ui.answer_callback(callback_id)
        safe_label = html.escape(str(pc_state.label or ""))
        safe_reason = html.escape(str(pc_state.reason or ""))
        text = f"<b>{safe_label}</b>\n\n{safe_reason}\n\nВыберите VPN. ПК включится, а сетап запустится после входа в Windows."
        markup = app.ui.templates.workspace_vpn_choice_markup(prefix="power_start")
        app.ui.send_message(chat_id, text, reply_markup=markup, message_id=message_id)
    return True


def _handle_flow_workspace_cancel(app: Any, data: str, chat_id: int, message_id: int, callback_id: str) -> bool:
    app.ui.answer_callback(callback_id, "Отменяю...")
    app.workspace_cancel_event.set()
    app.power_flow.cancel_workspace(chat_id)
    return True


def _handle_codex_diagnostics(app: Any, data: str, chat_id: int, message_id: int, callback_id: str) -> bool:
    from vds_bot.ui_icons import ICONS

    app.ui.answer_callback(callback_id)
    icon = ICONS.get("app_chatgpt") or ICONS.get("apps")
    markup = {
        "inline_keyboard": [
            [{"text": "1 · Напрямую", "style": "primary", "icon_custom_emoji_id": icon, "callback_data": "codex_test:1"}],
            [{"text": "2 · Ярлык через Проводник", "style": "primary", "icon_custom_emoji_id": icon, "callback_data": "codex_test:2"}],
            [{"text": "3 · Приложение Windows", "style": "primary", "icon_custom_emoji_id": icon, "callback_data": "codex_test:3"}],
            app.ui.templates.back_button("apps_menu"),
        ]
    }
    app.ui.send_message(
        chat_id,
        "<b>Проверка запуска Codex</b>\n\nЗакрой Codex полностью и выбери вариант. Проверка займёт до 15 секунд.",
        reply_markup=markup,
        message_id=message_id,
    )
    return True


def _handle_codex_test(app: Any, data: str, chat_id: int, message_id: int, callback_id: str) -> bool:
    if getattr(app.mqtt, "desktop_status", None) != "online":
        app.ui.answer_callback(callback_id, "ПК заблокирован или выключен.", alert=True)
        return True
    variant = data.rsplit(":", 1)[1]
    command_id = app.mqtt.publish_desktop_action("diagnose_codex_launch", {"variant": variant}, timeout=40)
    app.ui.answer_callback(callback_id, "Проверяю запуск..." if command_id else "Агент недоступен", alert=not bool(command_id))
    return True


def _handle_happ_menu(app: Any, data: str, chat_id: int, message_id: int, callback_id: str) -> bool:
    from vds_bot.ui_icons import ICONS

    if getattr(app.mqtt, "desktop_status", None) != "online":
        app.ui.answer_callback(callback_id, "ПК заблокирован или выключен.", alert=True)
        return True
    app.ui.answer_callback(callback_id)
    markup = {
        "inline_keyboard": [
            [{"text": "Открыть и подключить VPN", "style": "success", "icon_custom_emoji_id": ICONS.get("app_happ"), "callback_data": "happ_launch:connect"}],
            [{"text": "Только открыть Happ", "style": "primary", "icon_custom_emoji_id": ICONS.get("app_happ"), "callback_data": "happ_launch:open"}],
            app.ui.templates.back_button("apps_menu"),
        ]
    }
    app.ui.send_message(chat_id, "<b>Запуск Happ</b>\n\nПодключить VPN или только открыть приложение?", reply_markup=markup, message_id=message_id)
    return True


def _handle_happ_launch(app: Any, data: str, chat_id: int, message_id: int, callback_id: str) -> bool:
    if getattr(app.mqtt, "desktop_status", None) != "online":
        app.ui.answer_callback(callback_id, "ПК заблокирован или выключен.", alert=True)
        return True
    connect = data == "happ_launch:connect"
    cmd_id = app.mqtt.publish_desktop_action("launch_app", {"app": "Happ", "connect_vpn": connect})
    if cmd_id:
        app.ui.answer_callback(callback_id, "Запускаю Happ...")
        app.ui.send_message(
            chat_id,
            "<b>Happ запускается...</b>\n\nКоманда отправлена на desktop-агент.",
            reply_markup={"inline_keyboard": [app.ui.templates.back_button("apps_menu")]},
            message_id=message_id,
        )
    else:
        app.ui.answer_callback(callback_id, "❌ Не удалось отправить команду: сбой MQTT", alert=True)
    return True


def _handle_single_app_launch(app: Any, data: str, chat_id: int, message_id: int, callback_id: str) -> bool:
    app_name = data.split(":", 1)[1]
    if getattr(app.mqtt, "desktop_status", None) != "online":
        app.ui.answer_callback(
            callback_id,
            "ПК заблокирован или выключен. Разблокируйте Windows для запуска программ.",
            alert=True,
        )
        return True
    cmd_id = app.mqtt.publish_desktop_action("launch_app", {"app": app_name})
    if cmd_id:
        app.ui.answer_callback(callback_id, f"Запускаю {app_name}...")
    else:
        app.ui.answer_callback(callback_id, f"❌ Не удалось запустить {app_name}: сбой MQTT", alert=True)
    return True


_EXACT_HANDLERS = {
    "apps_menu": _handle_apps_menu,
    "press_esc": _handle_press_esc,
    "noop": _handle_noop,
    "power_game": _handle_power_game_menu,
    "flow_unlock_and_workspace": _handle_flow_unlock_and_workspace,
    "flow_unlock_yes": _handle_flow_unlock_decision,
    "flow_unlock_no": _handle_flow_unlock_decision,
    "flow_unlock_retry": _handle_flow_unlock_retry,
    "flow_unlock_cancel": _handle_flow_unlock_cancel,
    "flow_unlock_and_game": _handle_flow_unlock_and_game,
    "game_start_direct": _handle_game_start_direct,
    "flow_workspace_no": _handle_flow_workspace_no,
    "workspace_vpn:incy": _handle_workspace_vpn,
    "workspace_vpn:happ": _handle_workspace_vpn,
    "workspace_start_direct": _handle_workspace_start_direct,
    "flow_workspace_cancel": _handle_flow_workspace_cancel,
    "codex_diagnostics": _handle_codex_diagnostics,
    "codex_test:1": _handle_codex_test,
    "codex_test:2": _handle_codex_test,
    "codex_test:3": _handle_codex_test,
    "app:Happ": _handle_happ_menu,
    "happ_launch:connect": _handle_happ_launch,
    "happ_launch:open": _handle_happ_launch,
}

_PREFIX_HANDLERS = (
    ("power_game:", _handle_power_game_select),
    ("flow_workspace_vpn:", _handle_flow_workspace_vpn),
    ("flow_game:", _handle_flow_game_select),
    ("flow_game_vpn:", _handle_flow_game_vpn),
    ("direct_game:", _handle_direct_game_select),
    ("direct_game_vpn:", _handle_direct_game_vpn),
    ("app:", _handle_single_app_launch),
)


def route_workspace_callback(app: Any, data: str, chat_id: int, message_id: int, callback_id: str) -> bool:
    """Handle workspace, game, and app callback queries. Returns True if handled, False otherwise."""
    handler = _EXACT_HANDLERS.get(data)
    if handler is not None:
        return handler(app, data, chat_id, message_id, callback_id)

    for prefix, prefix_handler in _PREFIX_HANDLERS:
        if data.startswith(prefix):
            return prefix_handler(app, data, chat_id, message_id, callback_id)

    return False
