#!/usr/bin/env python3
"""Antigravity Router: manages remote account switching and quota inspection."""

import hashlib
import logging
import time
import uuid
from typing import Optional

from vds_bot.power_scheduler import get_app_state_lock

LOG = logging.getLogger("pc-control-bot.routers.antigravity")

ANTIGRAVITY_HEAL_TIMEOUT_SECONDS = 120


def _register_ag_cmd(app, cmd_id: str, item: tuple, *, ttl: float = 60.0) -> None:
    now = time.time()
    with get_app_state_lock(app):
        if not hasattr(app, "pending_antigravity_cmd_ids"):
            app.pending_antigravity_cmd_ids = {}
        if not hasattr(app, "pending_cmd_timestamps"):
            app.pending_cmd_timestamps = {}
        if not hasattr(app, "pending_cmd_deadlines"):
            app.pending_cmd_deadlines = {}
        app.pending_antigravity_cmd_ids[cmd_id] = item
        app.pending_cmd_timestamps[cmd_id] = now
        app.pending_cmd_deadlines[cmd_id] = now + float(ttl)


def _publish_ag_cmd(app, action, args, item, *, timeout: Optional[int] = None):
    cmd_id = f"desk-{uuid.uuid4().hex}"
    ttl = max(60.0, float(timeout) + 15.0) if timeout is not None else 60.0
    _register_ag_cmd(app, cmd_id, item, ttl=ttl)
    if timeout is not None:
        sent_id = app.mqtt.publish_desktop_action(action, args, timeout=timeout, command_id=cmd_id)
    else:
        sent_id = app.mqtt.publish_desktop_action(action, args, command_id=cmd_id)
    if not sent_id:
        with get_app_state_lock(app):
            app.pending_antigravity_cmd_ids.pop(cmd_id, None)
            app.pending_cmd_timestamps.pop(cmd_id, None)
            app.pending_cmd_deadlines.pop(cmd_id, None)
    return sent_id


def _resolve_account_id(app, account_id: str) -> str:
    if not account_id.startswith("#"):
        return account_id
    target_hash = account_id[1:]
    raw_data = getattr(app, "latest_antigravity_data", None)
    data = raw_data if isinstance(raw_data, dict) else {}
    accounts = data.get("accounts")
    if isinstance(accounts, list):
        for acc in accounts:
            if not isinstance(acc, dict):
                continue
            raw_id = str(acc.get("id", ""))
            if hashlib.sha256(raw_id.encode("utf-8")).hexdigest()[:16] == target_hash:
                return raw_id
    saved_hashes = getattr(app, "antigravity_id_hashes", None)
    if isinstance(saved_hashes, dict) and target_hash in saved_hashes:
        return str(saved_hashes[target_hash])
    return account_id


def route_antigravity_command(app, chat_id: int, text: str) -> bool:
    """Handle /antigravity, /ag, /fix_ag and text commands. Returns True if handled."""
    lower = text.lower().strip()
    if lower in {"/fix_ag", "/heal_ag", "/ag_fix", "почини аг", "лечение аг", "лечение antigravity"}:
        heal_antigravity(app, chat_id)
        return True
    if lower in {"/antigravity", "/ag", "antigravity", "аккаунты", "профили", "аккаунты антигравити"}:
        open_antigravity_menu(app, chat_id)
        return True
    if lower.startswith(("/ag ", "/antigravity ")):
        parts = text.split(None, 1)
        sub = parts[1].strip() if len(parts) > 1 else ""
        sub_lower = sub.lower()
        if sub_lower in ("heal", "fix", "лечение", "почини"):
            heal_antigravity(app, chat_id)
            return True
        elif sub_lower in ("auto", "авто", "лучший", "best"):
            switch_antigravity_account(app, chat_id, account_id="auto")
            return True
        elif sub_lower in ("restart", "рестарт", "перезапуск"):
            restart_antigravity_ide(app, chat_id)
            return True
        elif sub_lower in ("export", "экспорт"):
            export_antigravity_accounts(app, chat_id)
            return True
        else:
            # Maybe email or account id
            switch_antigravity_account(app, chat_id, account_id=sub)
            return True
    return False


def route_antigravity_callback(app, data: str, chat_id: int, message_id: int, callback_id: str) -> bool:
    """Handle inline button callbacks for Antigravity menu."""
    if data == "ag_noop":
        app.ui.answer_callback(callback_id, "Этот профиль уже активен.")
        return True

    if data == "ag_overflow_info":
        app.ui.answer_callback(callback_id, "Показаны первые 25 аккаунтов.")
        return True

    if data in {"antigravity_menu", "ag_refresh"}:
        app.ui.answer_callback(callback_id, "Обновляю данные профилей...")
        open_antigravity_menu(app, chat_id, message_id=message_id)
        return True

    if data.startswith("ag_switch:"):
        account_id = data.split(":", 1)[1].strip()
        app.ui.answer_callback(callback_id, "Переключаю аккаунт...")
        switch_antigravity_account(app, chat_id, account_id=account_id, message_id=message_id)
        return True

    if data == "ag_restart":
        app.ui.answer_callback(callback_id, "Перезапускаю IDE...")
        restart_antigravity_ide(app, chat_id, message_id=message_id)
        return True

    if data in ("ag_heal", "ag_fix"):
        app.ui.answer_callback(callback_id, "Запускаю лечение VPN и Antigravity...")
        heal_antigravity(app, chat_id, message_id=message_id)
        return True

    return False


def open_antigravity_menu(app, chat_id: int, message_id: Optional[int] = None) -> None:
    """Requests account list from desktop agent and renders/updates card."""
    app.current_menu_view = "antigravity_menu"
    if not hasattr(app, "pending_antigravity_cmd_ids"):
        app.pending_antigravity_cmd_ids = {}

    # If desktop is offline, warn or show cached data
    if getattr(app.mqtt, "desktop_status", None) != "online":
        cached = getattr(app, "latest_antigravity_data", None)
        if cached:
            text = app.ui.antigravity_card_text(cached) + "\n\n<i>⚠️ Desktop-агент не в сети (показаны сохраненные квоты).</i>"
            app.ui.send_message(chat_id, text, reply_markup=app.ui.antigravity_card_markup(cached), message_id=message_id)
            return
        app.ui.send_message(
            chat_id,
            "⚠️ <b>ПК сейчас не в сети</b>\nУправление профилями Antigravity доступно при включенном ПК.",
            reply_markup=_back_markup(app, "menu"),
            message_id=message_id,
        )
        return

    target_msg_id = message_id
    if target_msg_id is None:
        res = app.ui.send_message(
            chat_id,
            "🔄 <b>Загружаю профили Antigravity...</b>",
            reply_markup=_back_markup(app, "menu"),
        )
        if isinstance(res, dict) and res.get("message_id"):
            target_msg_id = res["message_id"]

    cmd_id = _publish_ag_cmd(app, "antigravity_list", {}, (chat_id, target_msg_id, "list"))
    if not cmd_id:
        app.ui.send_message(
            chat_id,
            "❌ <b>Не удалось запросить список аккаунтов:</b> MQTT недоступен.",
            reply_markup=_back_markup(app, "menu"),
            message_id=target_msg_id,
        )
        return


def _back_markup(app, target: str) -> dict:
    if hasattr(app.ui, "back_button"):
        return {"inline_keyboard": [app.ui.back_button(target)]}
    return {"inline_keyboard": [[{"text": "Назад", "callback_data": target}]]}


def switch_antigravity_account(app, chat_id: int, account_id: str, message_id: Optional[int] = None) -> None:
    """Sends switch command to desktop agent."""
    if not hasattr(app, "pending_antigravity_cmd_ids"):
        app.pending_antigravity_cmd_ids = {}

    account_id = _resolve_account_id(app, account_id)
    back_markup = _back_markup(app, "antigravity_menu" if message_id else "menu")

    if getattr(app.mqtt, "desktop_status", None) != "online":
        app.ui.send_message(chat_id, "❌ Desktop-агент не в сети. Невозможно сменить профиль.", reply_markup=back_markup, message_id=message_id)
        return

    target_msg_id = message_id
    if target_msg_id is None:
        res = app.ui.send_message(chat_id, "🔄 <b>Переключаю профиль Antigravity...</b>", reply_markup=back_markup)
        if isinstance(res, dict) and res.get("message_id"):
            target_msg_id = res["message_id"]

    cmd_id = _publish_ag_cmd(app, "antigravity_switch", {"account_id": account_id, "restart": True}, (chat_id, target_msg_id, "switch"))
    if not cmd_id:
        app.ui.send_message(chat_id, "❌ Не удалось отправить команду переключения: MQTT недоступен.", reply_markup=back_markup, message_id=target_msg_id)
        return


def restart_antigravity_ide(app, chat_id: int, message_id: Optional[int] = None) -> None:
    """Sends restart IDE command to desktop agent."""
    if not hasattr(app, "pending_antigravity_cmd_ids"):
        app.pending_antigravity_cmd_ids = {}

    back_markup = _back_markup(app, "antigravity_menu" if message_id else "menu")

    if getattr(app.mqtt, "desktop_status", None) != "online":
        app.ui.send_message(chat_id, "❌ Desktop-агент не в сети.", reply_markup=back_markup, message_id=message_id)
        return

    target_msg_id = message_id
    if target_msg_id is None:
        res = app.ui.send_message(chat_id, "🔄 <b>Перезапускаю Antigravity IDE...</b>", reply_markup=back_markup)
        if isinstance(res, dict) and res.get("message_id"):
            target_msg_id = res["message_id"]

    cmd_id = _publish_ag_cmd(app, "antigravity_restart", {}, (chat_id, target_msg_id, "restart"))
    if not cmd_id:
        app.ui.send_message(chat_id, "❌ Не удалось отправить команду перезапуска IDE: MQTT недоступен.", reply_markup=back_markup, message_id=target_msg_id)
        return


def export_antigravity_accounts(app, chat_id: int) -> None:
    """Exports accounts from desktop agent."""
    if not hasattr(app, "pending_antigravity_cmd_ids"):
        app.pending_antigravity_cmd_ids = {}

    if getattr(app.mqtt, "desktop_status", None) != "online":
        app.ui.send_message(chat_id, "❌ Desktop-агент не в сети.", reply_markup=_back_markup(app, "menu"))
        return

    wait_msg_id = None
    res = app.ui.send_message(chat_id, "📦 <b>Экспортирую профили Antigravity...</b>", reply_markup=_back_markup(app, "menu"))
    if isinstance(res, dict) and res.get("message_id"):
        wait_msg_id = res["message_id"]

    cmd_id = _publish_ag_cmd(app, "antigravity_export", {}, (chat_id, wait_msg_id, "export"))
    if not cmd_id:
        app.ui.send_message(chat_id, "❌ Не удалось отправить команду экспорта: MQTT недоступен.", reply_markup=_back_markup(app, "menu"), message_id=wait_msg_id)
        return


def heal_antigravity(app, chat_id: int, message_id: Optional[int] = None) -> None:
    """Sends heal/fix command to desktop agent to rotate VPN and restart Antigravity."""
    if not hasattr(app, "pending_antigravity_cmd_ids"):
        app.pending_antigravity_cmd_ids = {}

    back_target = "apps_menu" if getattr(app, "current_menu_view", None) == "apps_menu" else ("antigravity_menu" if message_id else "menu")
    back_markup = {"inline_keyboard": [app.ui.back_button(back_target)]}

    if getattr(app.mqtt, "desktop_status", None) != "online":
        app.ui.send_message(chat_id, "❌ Desktop-агент не в сети. Лечение недоступно при выключенном ПК.", reply_markup=back_markup, message_id=message_id)
        return

    cmd_id = _publish_ag_cmd(
        app,
        "heal_antigravity",
        {"attempts": 3},
        (chat_id, message_id, "heal"),
        timeout=ANTIGRAVITY_HEAL_TIMEOUT_SECONDS,
    )
    if not cmd_id:
        app.ui.send_message(chat_id, "❌ Не удалось запустить лечение: MQTT недоступен.", reply_markup=back_markup, message_id=message_id)
        return

    app.ui.send_message(
        chat_id,
        "🔄 <b>Запущено авто-лечение Antigravity & VPN:</b>\n"
        "├ Завершаю зависшие процессы IDE...\n"
        "├ Переключаю сервер INCY VPN на рабочую страну...\n"
        "├ Проверяю HTTPS-связь с серверами Google...\n"
        "└ Перезапускаю Antigravity IDE.",
        reply_markup=back_markup,
        message_id=message_id,
    )
