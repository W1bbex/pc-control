#!/usr/bin/env python3
"""Thin Telegram router for Antigravity accounts, live quotas, warmup, and settings."""

from __future__ import annotations

import logging
import time
import uuid
from typing import Any

from vds_bot.antigravity_ui import (
    antigravity_account_markup,
    antigravity_account_text,
    antigravity_card_markup,
    antigravity_card_text,
    antigravity_settings_markup,
    antigravity_settings_text,
)
from vds_bot.antigravity_ui_format import (
    hash_account_id,
    tg_icon,
)
from vds_bot.bot_state import get_app_state_lock
from vds_bot.card_ownership import (
    discard_card_lease,
    navigate_card,
    record_card_lease,
)

LOG = logging.getLogger("pc-control-bot.routers.antigravity")

ANTIGRAVITY_HEAL_TIMEOUT_SECONDS = 120


def _register_ag_cmd(
    app: Any,
    cmd_id: str,
    item: tuple[Any, ...],
    *,
    ttl: float = 60.0,
    capture_lease: bool = False,
) -> None:
    now = time.time()
    with get_app_state_lock(app):
        app.pending.antigravity_cmd_ids[cmd_id] = item
        app.pending.timestamps[cmd_id] = now
        app.pending.deadlines[cmd_id] = now + float(ttl)
        if capture_lease and len(item) >= 2 and item[1] is not None:
            record_card_lease(app, cmd_id, chat_id=item[0], message_id=item[1])


def _publish_ag_cmd(
    app: Any,
    action: str,
    args: dict[str, Any],
    item: tuple[Any, ...],
    *,
    timeout: int | None = None,
    capture_lease: bool = False,
) -> Any:
    cmd_id = f"desk-{uuid.uuid4().hex}"
    ttl = max(60.0, float(timeout) + 15.0) if timeout is not None else 60.0
    _register_ag_cmd(app, cmd_id, item, ttl=ttl, capture_lease=capture_lease)
    if timeout is not None:
        sent_id = app.mqtt.publish_desktop_action(action, args, timeout=timeout, command_id=cmd_id)
    else:
        sent_id = app.mqtt.publish_desktop_action(action, args, command_id=cmd_id)
    if not sent_id:
        with get_app_state_lock(app):
            app.pending.antigravity_cmd_ids.pop(cmd_id, None)
            app.pending.timestamps.pop(cmd_id, None)
            app.pending.deadlines.pop(cmd_id, None)
            discard_card_lease(app, cmd_id)
    return sent_id


def _resolve_account_id(app: Any, account_ref: str) -> str:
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
            if hash_account_id(raw_id) == target_hash:
                return raw_id
    saved_hashes = getattr(app, "antigravity_id_hashes", None)
    if isinstance(saved_hashes, dict) and target_hash in saved_hashes:
        return str(saved_hashes[target_hash])
    return account_ref


def _find_account_email(app: Any, account_ref: str) -> str | None:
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


def _back_markup(app: Any, target: str) -> dict[str, Any]:
    if hasattr(app.ui.templates, "back_button"):
        return {"inline_keyboard": [app.ui.templates.back_button(target)]}
    return {"inline_keyboard": [[{"text": "Назад", "callback_data": target}]]}


def route_antigravity_command(app: Any, chat_id: int, text: str) -> bool:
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


def _parse_ag_switch_callback(tail: str) -> tuple[str | None, str]:
    target: str | None = None
    acc_ref = tail
    if ":" in tail:
        maybe_target, maybe_ref = tail.split(":", 1)
        if maybe_target in ("all", "ide", "classic", "agy", "default"):
            target = None if maybe_target == "default" else maybe_target
            acc_ref = maybe_ref.strip()
    return target, acc_ref


def _render_cached_ag_view(
    app: Any,
    view_name: str,
    chat_id: int,
    message_id: int,
    *,
    acc_ref: str = "",
) -> None:
    cached = getattr(app, "latest_antigravity_data", None)
    if not isinstance(cached, dict):
        open_antigravity_menu(app, chat_id, message_id=message_id, refresh_live=False)
        return
    if view_name == "antigravity_menu" and cached.get("accounts") is not None:
        text = antigravity_card_text(cached)
        markup = antigravity_card_markup(cached)
    elif view_name == "antigravity_account" and cached.get("accounts"):
        text = antigravity_account_text(cached, acc_ref)
        markup = antigravity_account_markup(cached, acc_ref)
    elif view_name == "antigravity_settings" and isinstance(cached.get("settings"), dict):
        text = antigravity_settings_text(cached)
        markup = antigravity_settings_markup(cached)
    else:
        open_antigravity_menu(app, chat_id, message_id=message_id, refresh_live=False)
        return
    with get_app_state_lock(app):
        navigate_card(app, view_name, chat_id=chat_id, message_id=message_id)
    app.ui.send_message(
        chat_id,
        text,
        reply_markup=markup,
        message_id=message_id,
    )


def _route_ag_prefix_callback(app: Any, data: str, chat_id: int, message_id: int, callback_id: str) -> bool:
    if data.startswith("ag_account:"):
        acc_ref = data.split(":", 1)[1].strip()
        app.ui.answer_callback(callback_id, "")
        _render_cached_ag_view(app, "antigravity_account", chat_id, message_id, acc_ref=acc_ref)
        return True

    if data.startswith("ag_switch:"):
        target, acc_ref = _parse_ag_switch_callback(data.split(":", 1)[1].strip())
        app.ui.answer_callback(callback_id, "Переключаю аккаунт...")
        switch_antigravity_account(app, chat_id, account_id=acc_ref, message_id=message_id, target=target)
        return True

    if data.startswith("ag_ping:"):
        acc_ref = data.split(":", 1)[1].strip()
        email = _find_account_email(app, acc_ref)
        app.ui.answer_callback(callback_id, "Отправляю тест-пинг...")
        warmup_antigravity(app, chat_id, email=email, message_id=message_id)
        return True

    if data.startswith("ag_cfg:"):
        key = data.split(":", 1)[1].strip()
        app.ui.answer_callback(callback_id, "Сохраняю настройку...")
        update_antigravity_setting(app, chat_id, key=key, message_id=message_id)
        return True

    return False


_SIMPLE_AG_CALLBACKS = {
    "ag_noop": "Этот профиль уже активен.",
    "ag_overflow_info": "Показаны первые 25 аккаунтов.",
}


def route_antigravity_callback(app: Any, data: str, chat_id: int, message_id: int, callback_id: str) -> bool:
    """Handle inline button callbacks for unified Antigravity UI."""
    simple_msg = _SIMPLE_AG_CALLBACKS.get(data)
    if simple_msg is not None:
        app.ui.answer_callback(callback_id, simple_msg)
        return True

    if data in {"antigravity_menu", "ag_refresh", "ag_refresh_live"}:
        refresh_live = data == "ag_refresh_live"
        app.ui.answer_callback(
            callback_id,
            "Запрашиваю live-квоты Google API..." if refresh_live else "Загружаю профили и квоты...",
        )
        open_antigravity_menu(app, chat_id, message_id=message_id, refresh_live=refresh_live)
        return True

    if data in {"ag_back_list", "ag_settings"}:
        app.ui.answer_callback(callback_id, "")
        view = "antigravity_menu" if data == "ag_back_list" else "antigravity_settings"
        _render_cached_ag_view(app, view, chat_id, message_id)
        return True

    if data == "ag_warmup":
        app.ui.answer_callback(callback_id, "Запускаю прогрев готовых аккаунтов...")
        warmup_antigravity(app, chat_id, message_id=message_id)
        return True

    if data == "ag_restart":
        app.ui.answer_callback(callback_id, "Перезапускаю IDE...")
        restart_antigravity_ide(app, chat_id, message_id=message_id)
        return True

    if data in ("ag_heal", "ag_fix"):
        app.ui.answer_callback(callback_id, "Запускаю лечение VPN и Antigravity...")
        heal_antigravity(app, chat_id, message_id=message_id)
        return True

    return _route_ag_prefix_callback(app, data, chat_id, message_id, callback_id)


def open_antigravity_menu(
    app: Any,
    chat_id: int,
    message_id: int | None = None,
    *,
    refresh_live: bool = False,
) -> None:
    """Request account overview from desktop agent and render/update card."""
    with get_app_state_lock(app):
        navigate_card(app, "antigravity_menu", chat_id=chat_id, message_id=message_id)

    if getattr(app.mqtt, "desktop_status", None) != "online":
        cached = getattr(app, "latest_antigravity_data", None)
        if cached:
            notice = "ПК не в сети — показан сохраненный кэш квот."
            app.ui.send_message(
                chat_id,
                antigravity_card_text(cached, notice=notice),
                reply_markup=antigravity_card_markup(cached),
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
        capture_lease=(target_msg_id is not None),
    )
    if not cmd_id:
        app.ui.send_message(
            chat_id,
            f"{tg_icon('cross')} <b>Не удалось запросить список аккаунтов:</b> MQTT недоступен.",
            reply_markup=_back_markup(app, "menu"),
            message_id=target_msg_id,
        )


def _run_ag_action(
    app: Any,
    chat_id: int,
    *,
    action: str,
    args: dict[str, Any],
    kind: str,
    message_id: int | None = None,
    back_target: str | None = None,
    offline_text: str = "Desktop-агент не в сети.",
    pending_text: str | None = None,
    error_text: str = "Не удалось отправить команду: MQTT недоступен.",
    timeout: int | None = None,
    capture_on_msg_id: bool = True,
) -> str | None:
    """Shared offline-check, placeholder-card, publish, and error-reply flow."""
    resolved_back = back_target or ("antigravity_menu" if message_id else "menu")
    back_markup = _back_markup(app, resolved_back)
    if getattr(app.mqtt, "desktop_status", None) != "online":
        app.ui.send_message(chat_id, f"{tg_icon('cross')} {offline_text}", reply_markup=back_markup, message_id=message_id)
        return None

    target_msg_id = message_id
    if target_msg_id is None and pending_text is not None:
        res = app.ui.send_message(chat_id, pending_text, reply_markup=back_markup)
        if isinstance(res, dict) and res.get("message_id"):
            target_msg_id = res["message_id"]

    cmd_id = _publish_ag_cmd(
        app, action, args, (chat_id, target_msg_id, kind),
        timeout=timeout, capture_lease=(capture_on_msg_id and target_msg_id is not None),
    )
    if not cmd_id:
        app.ui.send_message(chat_id, f"{tg_icon('cross')} {error_text}", reply_markup=back_markup, message_id=target_msg_id)
        return None
    return str(cmd_id)


def switch_antigravity_account(
    app: Any, chat_id: int, account_id: str, message_id: int | None = None, *, target: str | None = None,
) -> None:
    """Send switch command to desktop agent."""
    args: dict[str, Any] = {"account_id": _resolve_account_id(app, account_id), "restart": True}
    if target:
        args["target"] = target
    _run_ag_action(
        app, chat_id, action="antigravity_switch", args=args, kind="switch", message_id=message_id,
        offline_text="Desktop-агент не в сети. Невозможно сменить профиль.",
        pending_text=f"{tg_icon('refresh')} <b>Переключаю профиль Antigravity...</b>",
        error_text="Не удалось отправить команду переключения: MQTT недоступен.",
    )


def warmup_antigravity(
    app: Any, chat_id: int, *, email: str | None = None, message_id: int | None = None,
) -> None:
    """Trigger manual warmup ping cycle on desktop agent."""
    _run_ag_action(
        app, chat_id, action="antigravity_warmup", args={"email": email} if email else {},
        kind="warmup", message_id=message_id, timeout=35,
        pending_text=f"{tg_icon('wave')} <b>Запускаю прогрев квот Antigravity...</b>",
        error_text="Не удалось отправить команду прогрева: MQTT недоступен.",
    )


def update_antigravity_setting(app: Any, chat_id: int, *, key: str, message_id: int | None = None) -> None:
    """Toggle or cycle an Antigravity setting via desktop agent."""
    _run_ag_action(
        app, chat_id, action="antigravity_settings", args={"key": key}, kind="settings",
        message_id=message_id, back_target="ag_back_list",
        error_text="Не удалось обновить настройку: MQTT недоступен.",
    )


def restart_antigravity_ide(app: Any, chat_id: int, message_id: int | None = None) -> None:
    """Send restart IDE command to desktop agent."""
    _run_ag_action(
        app, chat_id, action="antigravity_restart", args={}, kind="restart", message_id=message_id,
        pending_text=f"{tg_icon('terminal')} <b>Перезапускаю Antigravity IDE...</b>",
        error_text="Не удалось отправить команду перезапуска IDE: MQTT недоступен.",
    )


def export_antigravity_accounts(app: Any, chat_id: int) -> None:
    """Export accounts locally on desktop agent."""
    _run_ag_action(
        app, chat_id, action="antigravity_export", args={}, kind="export",
        back_target="menu", capture_on_msg_id=False,
        pending_text=f"{tg_icon('folder')} <b>Экспортирую профили Antigravity...</b>",
        error_text="Не удалось отправить команду экспорта: MQTT недоступен.",
    )


def heal_antigravity(app: Any, chat_id: int, message_id: int | None = None) -> None:
    """Send heal/fix command to desktop agent to rotate VPN and restart Antigravity."""
    back_target = (
        "apps_menu"
        if getattr(app, "current_menu_view", None) == "apps_menu"
        else ("antigravity_menu" if message_id else "menu")
    )
    pending_text = (
        f"{tg_icon('wifi')} <b>Запущено авто-лечение Antigravity &amp; VPN:</b>\n"
        " ├ Завершаю зависшие процессы IDE...\n"
        " ├ Переключаю сервер INCY VPN на рабочую страну...\n"
        " ├ Проверяю HTTPS-связь с серверами Google...\n"
        " └ Перезапускаю Antigravity IDE."
    )
    if message_id is not None and getattr(app.mqtt, "desktop_status", None) == "online":
        app.ui.send_message(
            chat_id,
            pending_text,
            reply_markup=_back_markup(app, back_target),
            message_id=message_id,
        )
    cmd_id = _run_ag_action(
        app, chat_id, action="heal_antigravity", args={"attempts": 3}, kind="heal",
        message_id=message_id, back_target=back_target, timeout=ANTIGRAVITY_HEAL_TIMEOUT_SECONDS,
        offline_text="Desktop-агент не в сети. Лечение недоступно при выключенном ПК.",
        pending_text=None,
        error_text="Не удалось запустить лечение: MQTT недоступен.",
    )
    if cmd_id and message_id is None:
        res = app.ui.send_message(
            chat_id,
            pending_text,
            reply_markup=_back_markup(app, back_target),
        )
        if isinstance(res, dict) and res.get("message_id"):
            with get_app_state_lock(app):
                if cmd_id in app.pending.antigravity_cmd_ids:
                    app.pending.antigravity_cmd_ids[cmd_id] = (chat_id, res["message_id"], "heal")
