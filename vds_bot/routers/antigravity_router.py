#!/usr/bin/env python3
"""Thin Telegram router for Antigravity accounts, live quotas, warmup, and settings."""

from __future__ import annotations

import hashlib
import logging
import time
import uuid
from typing import Optional

from vds_bot.antigravity_ui import tg_icon
from vds_bot.bot_state import discard_card_lease, navigate_card, record_card_lease
from vds_bot.power_scheduler import get_app_state_lock

LOG = logging.getLogger("pc-control-bot.routers.antigravity")

ANTIGRAVITY_HEAL_TIMEOUT_SECONDS = 120


def _register_ag_cmd(
    app,
    cmd_id: str,
    item: tuple,
    *,
    ttl: float = 60.0,
    capture_lease: bool = False,
) -> None:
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
        if capture_lease and len(item) >= 2 and item[1] is not None:
            record_card_lease(app, cmd_id, chat_id=item[0], message_id=item[1])


def _publish_ag_cmd(
    app,
    action,
    args,
    item,
    *,
    timeout: Optional[int] = None,
    capture_lease: bool = False,
):
    cmd_id = f"desk-{uuid.uuid4().hex}"
    ttl = max(60.0, float(timeout) + 15.0) if timeout is not None else 60.0
    _register_ag_cmd(app, cmd_id, item, ttl=ttl, capture_lease=capture_lease)
    if timeout is not None:
        sent_id = app.mqtt.publish_desktop_action(action, args, timeout=timeout, command_id=cmd_id)
    else:
        sent_id = app.mqtt.publish_desktop_action(action, args, command_id=cmd_id)
    if not sent_id:
        with get_app_state_lock(app):
            app.pending_antigravity_cmd_ids.pop(cmd_id, None)
            app.pending_cmd_timestamps.pop(cmd_id, None)
            app.pending_cmd_deadlines.pop(cmd_id, None)
            discard_card_lease(app, cmd_id)
    return sent_id


def _resolve_account_id(app, account_ref: str) -> str:
    if not account_ref.startswith("#"):
        return account_ref
    target_hash = account_ref[1:]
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
    return account_ref


def _find_account_email(app, account_ref: str) -> Optional[str]:
    resolved_id = _resolve_account_id(app, account_ref)
    raw_data = getattr(app, "latest_antigravity_data", None)
    data = raw_data if isinstance(raw_data, dict) else {}
    accounts = data.get("accounts")
    if isinstance(accounts, list):
        for acc in accounts:
            if not isinstance(acc, dict):
                continue
            if str(acc.get("id") or "") == resolved_id or str(acc.get("email") or "").lower() == resolved_id.lower():
                email = str(acc.get("email") or "").strip()
                if email:
                    return email
    return resolved_id if "@" in resolved_id else None


def _back_markup(app, target: str) -> dict:
    if hasattr(app.ui, "back_button"):
        return {"inline_keyboard": [app.ui.back_button(target)]}
    return {"inline_keyboard": [[{"text": "Назад", "callback_data": target}]]}


def route_antigravity_command(app, chat_id: int, text: str) -> bool:
    """Handle /antigravity, /ag, /fix_ag and text commands."""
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
        if sub_lower in ("live", "refresh", "обновить", "квоты"):
            open_antigravity_menu(app, chat_id, refresh_live=True)
            return True
        if sub_lower in ("warmup", "ping", "прогрев", "пинг"):
            warmup_antigravity(app, chat_id)
            return True
        if sub_lower in ("auto", "авто", "лучший", "best"):
            switch_antigravity_account(app, chat_id, account_id="auto")
            return True
        if sub_lower in ("restart", "рестарт", "перезапуск"):
            restart_antigravity_ide(app, chat_id)
            return True
        if sub_lower in ("export", "экспорт"):
            export_antigravity_accounts(app, chat_id)
            return True
        switch_antigravity_account(app, chat_id, account_id=sub)
        return True
    return False


def route_antigravity_callback(app, data: str, chat_id: int, message_id: int, callback_id: str) -> bool:
    """Handle inline button callbacks for unified Antigravity UI."""
    if data == "ag_noop":
        app.ui.answer_callback(callback_id, "Этот профиль уже активен.")
        return True

    if data == "ag_overflow_info":
        app.ui.answer_callback(callback_id, "Показаны первые 25 аккаунтов.")
        return True

    if data in {"antigravity_menu", "ag_refresh"}:
        app.ui.answer_callback(callback_id, "Загружаю профили и квоты...")
        open_antigravity_menu(app, chat_id, message_id=message_id, refresh_live=False)
        return True

    if data == "ag_refresh_live":
        app.ui.answer_callback(callback_id, "Запрашиваю live-квоты Google API...")
        open_antigravity_menu(app, chat_id, message_id=message_id, refresh_live=True)
        return True

    if data == "ag_back_list":
        app.ui.answer_callback(callback_id, "")
        cached = getattr(app, "latest_antigravity_data", None)
        if isinstance(cached, dict) and cached.get("accounts") is not None:
            with get_app_state_lock(app):
                navigate_card(app, "antigravity_menu", chat_id=chat_id, message_id=message_id)
            app.ui.send_message(
                chat_id,
                app.ui.antigravity_card_text(cached),
                reply_markup=app.ui.antigravity_card_markup(cached),
                message_id=message_id,
            )
        else:
            open_antigravity_menu(app, chat_id, message_id=message_id, refresh_live=False)
        return True

    if data.startswith("ag_account:"):
        acc_ref = data.split(":", 1)[1].strip()
        app.ui.answer_callback(callback_id, "")
        cached = getattr(app, "latest_antigravity_data", None)
        if isinstance(cached, dict) and cached.get("accounts"):
            with get_app_state_lock(app):
                navigate_card(app, "antigravity_account", chat_id=chat_id, message_id=message_id)
            app.ui.send_message(
                chat_id,
                app.ui.antigravity_account_text(cached, acc_ref),
                reply_markup=app.ui.antigravity_account_markup(cached, acc_ref),
                message_id=message_id,
            )
        else:
            open_antigravity_menu(app, chat_id, message_id=message_id)
        return True

    if data.startswith("ag_switch:"):
        tail = data.split(":", 1)[1].strip()
        target: Optional[str] = None
        acc_ref = tail
        if ":" in tail:
            maybe_target, maybe_ref = tail.split(":", 1)
            if maybe_target in ("all", "ide", "classic", "agy", "default"):
                target = None if maybe_target == "default" else maybe_target
                acc_ref = maybe_ref.strip()
        app.ui.answer_callback(callback_id, "Переключаю аккаунт...")
        switch_antigravity_account(app, chat_id, account_id=acc_ref, message_id=message_id, target=target)
        return True

    if data == "ag_warmup":
        app.ui.answer_callback(callback_id, "Запускаю прогрев готовых аккаунтов...")
        warmup_antigravity(app, chat_id, message_id=message_id)
        return True

    if data.startswith("ag_ping:"):
        acc_ref = data.split(":", 1)[1].strip()
        email = _find_account_email(app, acc_ref)
        app.ui.answer_callback(callback_id, "Отправляю тест-пинг...")
        warmup_antigravity(app, chat_id, email=email, message_id=message_id)
        return True

    if data == "ag_settings":
        app.ui.answer_callback(callback_id, "")
        cached = getattr(app, "latest_antigravity_data", None)
        if isinstance(cached, dict) and isinstance(cached.get("settings"), dict):
            with get_app_state_lock(app):
                navigate_card(app, "antigravity_settings", chat_id=chat_id, message_id=message_id)
            app.ui.send_message(
                chat_id,
                app.ui.antigravity_settings_text(cached),
                reply_markup=app.ui.antigravity_settings_markup(cached),
                message_id=message_id,
            )
        else:
            open_antigravity_menu(app, chat_id, message_id=message_id)
        return True

    if data.startswith("ag_cfg:"):
        key = data.split(":", 1)[1].strip()
        app.ui.answer_callback(callback_id, "Сохраняю настройку...")
        update_antigravity_setting(app, chat_id, key=key, message_id=message_id)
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


def open_antigravity_menu(
    app,
    chat_id: int,
    message_id: Optional[int] = None,
    *,
    refresh_live: bool = False,
) -> None:
    """Request account overview from desktop agent and render/update card."""
    with get_app_state_lock(app):
        navigate_card(app, "antigravity_menu", chat_id=chat_id, message_id=message_id)
    if not hasattr(app, "pending_antigravity_cmd_ids"):
        app.pending_antigravity_cmd_ids = {}

    if getattr(app.mqtt, "desktop_status", None) != "online":
        cached = getattr(app, "latest_antigravity_data", None)
        if cached:
            notice = "ПК не в сети — показан сохраненный кэш квот."
            app.ui.send_message(
                chat_id,
                app.ui.antigravity_card_text(cached, notice=notice),
                reply_markup=app.ui.antigravity_card_markup(cached),
                message_id=message_id,
            )
            return
        app.ui.send_message(
            chat_id,
            f"{tg_icon('status_warning')} <b>ПК сейчас не в сети</b>\nУправление профилями Antigravity доступно при включенном ПК.",
            reply_markup=_back_markup(app, "menu"),
            message_id=message_id,
        )
        return

    target_msg_id = message_id
    if target_msg_id is None:
        label = "Загружаю live-квоты Antigravity..." if refresh_live else "Загружаю профили Antigravity..."
        res = app.ui.send_message(
            chat_id,
            f"{tg_icon('refresh')} <b>{label}</b>",
            reply_markup=_back_markup(app, "menu"),
        )
        if isinstance(res, dict) and res.get("message_id"):
            target_msg_id = res["message_id"]

    timeout_sec = 30 if refresh_live else 15
    cmd_id = _publish_ag_cmd(
        app,
        "antigravity_list",
        {"live": bool(refresh_live)},
        (chat_id, target_msg_id, "list"),
        timeout=timeout_sec,
        capture_lease=(message_id is not None),
    )
    if not cmd_id:
        app.ui.send_message(
            chat_id,
            f"{tg_icon('cross')} <b>Не удалось запросить список аккаунтов:</b> MQTT недоступен.",
            reply_markup=_back_markup(app, "menu"),
            message_id=target_msg_id,
        )


def switch_antigravity_account(
    app,
    chat_id: int,
    account_id: str,
    message_id: Optional[int] = None,
    *,
    target: Optional[str] = None,
) -> None:
    """Send switch command to desktop agent."""
    if not hasattr(app, "pending_antigravity_cmd_ids"):
        app.pending_antigravity_cmd_ids = {}

    resolved_id = _resolve_account_id(app, account_id)
    back_markup = _back_markup(app, "antigravity_menu" if message_id else "menu")

    if getattr(app.mqtt, "desktop_status", None) != "online":
        app.ui.send_message(
            chat_id,
            f"{tg_icon('cross')} Desktop-агент не в сети. Невозможно сменить профиль.",
            reply_markup=back_markup,
            message_id=message_id,
        )
        return

    target_msg_id = message_id
    if target_msg_id is None:
        res = app.ui.send_message(
            chat_id,
            f"{tg_icon('refresh')} <b>Переключаю профиль Antigravity...</b>",
            reply_markup=back_markup,
        )
        if isinstance(res, dict) and res.get("message_id"):
            target_msg_id = res["message_id"]

    args: dict = {"account_id": resolved_id, "restart": True}
    if target:
        args["target"] = target
    cmd_id = _publish_ag_cmd(
        app,
        "antigravity_switch",
        args,
        (chat_id, target_msg_id, "switch"),
        capture_lease=(message_id is not None),
    )
    if not cmd_id:
        app.ui.send_message(
            chat_id,
            f"{tg_icon('cross')} Не удалось отправить команду переключения: MQTT недоступен.",
            reply_markup=back_markup,
            message_id=target_msg_id,
        )


def warmup_antigravity(
    app,
    chat_id: int,
    *,
    email: Optional[str] = None,
    message_id: Optional[int] = None,
) -> None:
    """Trigger manual warmup ping cycle on desktop agent."""
    if not hasattr(app, "pending_antigravity_cmd_ids"):
        app.pending_antigravity_cmd_ids = {}

    back_markup = _back_markup(app, "antigravity_menu" if message_id else "menu")
    if getattr(app.mqtt, "desktop_status", None) != "online":
        app.ui.send_message(
            chat_id,
            f"{tg_icon('cross')} Desktop-агент не в сети.",
            reply_markup=back_markup,
            message_id=message_id,
        )
        return

    target_msg_id = message_id
    if target_msg_id is None:
        res = app.ui.send_message(
            chat_id,
            f"{tg_icon('wave')} <b>Запускаю прогрев квот Antigravity...</b>",
            reply_markup=back_markup,
        )
        if isinstance(res, dict) and res.get("message_id"):
            target_msg_id = res["message_id"]

    args = {"email": email} if email else {}
    cmd_id = _publish_ag_cmd(
        app,
        "antigravity_warmup",
        args,
        (chat_id, target_msg_id, "warmup"),
        timeout=35,
        capture_lease=(message_id is not None),
    )
    if not cmd_id:
        app.ui.send_message(
            chat_id,
            f"{tg_icon('cross')} Не удалось отправить команду прогрева: MQTT недоступен.",
            reply_markup=back_markup,
            message_id=target_msg_id,
        )


def update_antigravity_setting(
    app,
    chat_id: int,
    *,
    key: str,
    message_id: Optional[int] = None,
) -> None:
    """Toggle or cycle an Antigravity setting via desktop agent."""
    if not hasattr(app, "pending_antigravity_cmd_ids"):
        app.pending_antigravity_cmd_ids = {}

    back_markup = _back_markup(app, "ag_back_list")
    if getattr(app.mqtt, "desktop_status", None) != "online":
        app.ui.send_message(
            chat_id,
            f"{tg_icon('cross')} Desktop-агент не в сети.",
            reply_markup=back_markup,
            message_id=message_id,
        )
        return

    cmd_id = _publish_ag_cmd(
        app,
        "antigravity_settings",
        {"key": key},
        (chat_id, message_id, "settings"),
        capture_lease=(message_id is not None),
    )
    if not cmd_id:
        app.ui.send_message(
            chat_id,
            f"{tg_icon('cross')} Не удалось обновить настройку: MQTT недоступен.",
            reply_markup=back_markup,
            message_id=message_id,
        )


def restart_antigravity_ide(app, chat_id: int, message_id: Optional[int] = None) -> None:
    """Send restart IDE command to desktop agent."""
    if not hasattr(app, "pending_antigravity_cmd_ids"):
        app.pending_antigravity_cmd_ids = {}

    back_markup = _back_markup(app, "antigravity_menu" if message_id else "menu")
    if getattr(app.mqtt, "desktop_status", None) != "online":
        app.ui.send_message(
            chat_id,
            f"{tg_icon('cross')} Desktop-агент не в сети.",
            reply_markup=back_markup,
            message_id=message_id,
        )
        return

    target_msg_id = message_id
    if target_msg_id is None:
        res = app.ui.send_message(
            chat_id,
            f"{tg_icon('terminal')} <b>Перезапускаю Antigravity IDE...</b>",
            reply_markup=back_markup,
        )
        if isinstance(res, dict) and res.get("message_id"):
            target_msg_id = res["message_id"]

    cmd_id = _publish_ag_cmd(
        app,
        "antigravity_restart",
        {},
        (chat_id, target_msg_id, "restart"),
        capture_lease=(message_id is not None),
    )
    if not cmd_id:
        app.ui.send_message(
            chat_id,
            f"{tg_icon('cross')} Не удалось отправить команду перезапуска IDE: MQTT недоступен.",
            reply_markup=back_markup,
            message_id=target_msg_id,
        )


def export_antigravity_accounts(app, chat_id: int) -> None:
    """Export accounts locally on desktop agent."""
    if not hasattr(app, "pending_antigravity_cmd_ids"):
        app.pending_antigravity_cmd_ids = {}

    if getattr(app.mqtt, "desktop_status", None) != "online":
        app.ui.send_message(chat_id, f"{tg_icon('cross')} Desktop-агент не в сети.", reply_markup=_back_markup(app, "menu"))
        return

    wait_msg_id = None
    res = app.ui.send_message(
        chat_id,
        f"{tg_icon('folder')} <b>Экспортирую профили Antigravity...</b>",
        reply_markup=_back_markup(app, "menu"),
    )
    if isinstance(res, dict) and res.get("message_id"):
        wait_msg_id = res["message_id"]

    cmd_id = _publish_ag_cmd(app, "antigravity_export", {}, (chat_id, wait_msg_id, "export"))
    if not cmd_id:
        app.ui.send_message(
            chat_id,
            f"{tg_icon('cross')} Не удалось отправить команду экспорта: MQTT недоступен.",
            reply_markup=_back_markup(app, "menu"),
            message_id=wait_msg_id,
        )


def heal_antigravity(app, chat_id: int, message_id: Optional[int] = None) -> None:
    """Send heal/fix command to desktop agent to rotate VPN and restart Antigravity."""
    if not hasattr(app, "pending_antigravity_cmd_ids"):
        app.pending_antigravity_cmd_ids = {}

    back_target = "apps_menu" if getattr(app, "current_menu_view", None) == "apps_menu" else ("antigravity_menu" if message_id else "menu")
    back_markup = _back_markup(app, back_target)

    if getattr(app.mqtt, "desktop_status", None) != "online":
        app.ui.send_message(
            chat_id,
            f"{tg_icon('cross')} Desktop-агент не в сети. Лечение недоступно при выключенном ПК.",
            reply_markup=back_markup,
            message_id=message_id,
        )
        return

    cmd_id = _publish_ag_cmd(
        app,
        "heal_antigravity",
        {"attempts": 3},
        (chat_id, message_id, "heal"),
        timeout=ANTIGRAVITY_HEAL_TIMEOUT_SECONDS,
        capture_lease=(message_id is not None),
    )
    if not cmd_id:
        app.ui.send_message(
            chat_id,
            f"{tg_icon('cross')} Не удалось запустить лечение: MQTT недоступен.",
            reply_markup=back_markup,
            message_id=message_id,
        )
        return

    app.ui.send_message(
        chat_id,
        f"{tg_icon('wifi')} <b>Запущено авто-лечение Antigravity &amp; VPN:</b>\n"
        " ├ Завершаю зависшие процессы IDE...\n"
        " ├ Переключаю сервер INCY VPN на рабочую страну...\n"
        " ├ Проверяю HTTPS-связь с серверами Google...\n"
        " └ Перезапускаю Antigravity IDE.",
        reply_markup=back_markup,
        message_id=message_id,
    )
