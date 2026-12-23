#!/usr/bin/env python3
"""Antigravity MQTT ACK & Timeout Rendering Handlers."""

from __future__ import annotations

import html
import logging
from typing import Any

from .antigravity_ui import (
    antigravity_card_markup,
    antigravity_card_text,
    antigravity_settings_markup,
    antigravity_settings_text,
)
from .antigravity_ui_format import (
    hash_account_id,
    mask_email,
    tg_icon,
)
from .bot_state import get_app_state_lock
from .card_ownership import (
    capture_card_lease,
    is_card_owner,
    navigate_card,
    pop_card_lease,
    send_card_guarded,
)
from .power_ui import get_ag_timeout_card

LOG = logging.getLogger("pc-control-bot.antigravity_ack")


def store_antigravity_id_hashes(app: Any, ack_data: dict[str, Any]) -> None:
    """Persist short SHA-256 lookup hashes for account IDs returned in overview payloads."""
    new_hashes = {}
    for acc in (ack_data.get("accounts") or []):
        if isinstance(acc, dict) and acc.get("id"):
            raw_id = str(acc["id"])
            new_hashes[hash_account_id(raw_id)] = raw_id
    if not new_hashes:
        return
    with get_app_state_lock(app):
        existing = getattr(app, "antigravity_id_hashes", None)
        merged = dict(existing) if isinstance(existing, dict) else {}
        merged.update(new_hashes)
        while len(merged) > 200:
            merged.pop(next(iter(merged)), None)
        app.antigravity_id_hashes = merged
    if hasattr(app, "save_state"):
        app.save_state()


def extract_ag_error(ack_data: Any, fallback: str) -> Any:
    raw_err = ack_data.get("error") if isinstance(ack_data, dict) else None
    return raw_err if raw_err is not None else fallback


def _ag_back_markup(app: Any, has_message_id: bool) -> dict[str, Any] | None:
    templates = getattr(getattr(app, "ui", None), "templates", None)
    back_fn = getattr(templates, "back_button", None)
    if not callable(back_fn):
        return None
    target = "antigravity_menu" if has_message_id else "menu"
    return {"inline_keyboard": [back_fn(target)]}


def notify_antigravity_timeout(app: Any, pending_ag: Any, target_user: int, *, ag_lease: Any = None) -> None:
    if not pending_ag:
        return
    if isinstance(pending_ag, (tuple, list)):
        ag_chat_id = pending_ag[0] if len(pending_ag) > 0 and pending_ag[0] else target_user
        ag_msg_id = pending_ag[1] if len(pending_ag) > 1 else None
        action_kind = str(pending_ag[2]) if len(pending_ag) > 2 and pending_ag[2] else ""
    else:
        ag_chat_id, ag_msg_id, action_kind = target_user, None, ""
    templates = getattr(getattr(app, "ui", None), "templates", None)
    back_fn = getattr(templates, "back_button", None)
    if callable(back_fn):
        text, markup = get_ag_timeout_card(action_kind, ag_msg_id is not None, back_fn)
    else:
        text = f"{tg_icon('clock')} <b>Таймаут запроса к Antigravity.</b>\nDesktop-агент не ответил вовремя."
        markup = None
    send_card_guarded(
        app,
        ag_chat_id,
        text,
        lease=ag_lease,
        lock=get_app_state_lock(app),
        reply_markup=markup,
        message_id=ag_msg_id,
    )


def _render_overview_or_notice(
    app: Any,
    req_chat_id: int,
    req_msg_id: int | None,
    overview: Any,
    notice: str,
    *,
    fallback_markup: Any = None,
    lease: Any = None,
) -> None:
    app_lock = get_app_state_lock(app)
    if isinstance(overview, dict) and isinstance(overview.get("accounts"), list):
        app.latest_antigravity_data = overview
        store_antigravity_id_hashes(app, overview)
        with app_lock:
            if lease is not None and not is_card_owner(app, lease):
                return
            navigate_card(app, "antigravity_menu", chat_id=req_chat_id, message_id=req_msg_id)
            render_lease = (
                capture_card_lease(app, chat_id=req_chat_id, message_id=req_msg_id, view="antigravity_menu")
                if lease is not None
                else None
            )
        send_card_guarded(
            app,
            req_chat_id,
            antigravity_card_text(overview, notice=notice),
            lease=render_lease,
            lock=app_lock,
            reply_markup=antigravity_card_markup(overview),
            message_id=req_msg_id,
        )
        return
    send_card_guarded(
        app,
        req_chat_id,
        f"{tg_icon('check')} {html.escape(notice)}",
        lease=lease,
        lock=app_lock,
        reply_markup=fallback_markup if fallback_markup is not None else _ag_back_markup(app, req_msg_id is not None),
        message_id=req_msg_id,
    )


def _ack_ag_list(app: Any, req_chat_id: int, req_msg_id: int | None, result: Any, ack_data: Any, *, lease: Any = None) -> None:
    app_lock = get_app_state_lock(app)
    if result == "executed" and isinstance(ack_data, dict):
        app.latest_antigravity_data = ack_data
        store_antigravity_id_hashes(app, ack_data)
        send_card_guarded(
            app,
            req_chat_id,
            antigravity_card_text(ack_data),
            lease=lease,
            lock=app_lock,
            reply_markup=antigravity_card_markup(ack_data),
            message_id=req_msg_id,
        )
        return
    err = extract_ag_error(ack_data, "Не удалось загрузить аккаунты")
    send_card_guarded(
        app,
        req_chat_id,
        f"{tg_icon('cross')} Ошибка получения профилей Antigravity: {html.escape(str(err))}",
        lease=lease,
        lock=app_lock,
        reply_markup=_ag_back_markup(app, req_msg_id is not None),
        message_id=req_msg_id,
    )


def _format_switch_notice(ack_data: dict[str, Any], overview: Any) -> str:
    email_mode = (overview or {}).get("settings", {}).get("email_display", "full") if isinstance(overview, dict) else "full"
    shown_email = mask_email(str(ack_data.get("email", "—")), email_mode, name=str(ack_data.get("name") or ""))
    target_label = str(ack_data.get("target_label") or "клиент")
    if ack_data.get("hot_swapped") and not ack_data.get("restarted_ide"):
        return f"Hot-swap {target_label} -> {shown_email} (без рестарта)"
    notice = f"Переключен {target_label} -> {shown_email}"
    if ack_data.get("restarted_ide", False):
        notice += " (IDE перезапущена)"
    return notice


def _ack_ag_switch(app: Any, req_chat_id: int, req_msg_id: int | None, result: Any, ack_data: Any, *, lease: Any = None) -> None:
    app_lock = get_app_state_lock(app)
    if result == "executed" and isinstance(ack_data, dict):
        overview = ack_data.get("overview")
        notice = _format_switch_notice(ack_data, overview)
        if isinstance(overview, dict) and isinstance(overview.get("accounts"), list):
            _render_overview_or_notice(app, req_chat_id, req_msg_id, overview, notice, lease=lease)
            return
        send_card_guarded(
            app,
            req_chat_id,
            f"{tg_icon('check')} <b>{html.escape(notice)}</b>",
            lease=lease,
            lock=app_lock,
            reply_markup=_ag_back_markup(app, req_msg_id is not None),
            message_id=req_msg_id,
        )
        refresh = getattr(app, "refresh_antigravity_menu", None)
        if refresh is not None and req_msg_id is None:
            try:
                refresh(req_chat_id, message_id=req_msg_id)
            except Exception as exc:
                LOG.debug("Failed refreshing Antigravity menu after switch: %s", exc)
        return
    err = extract_ag_error(ack_data, "Сбой при переключении")
    send_card_guarded(
        app,
        req_chat_id,
        f"{tg_icon('cross')} Ошибка смены профиля Antigravity: {html.escape(str(err))}",
        lease=lease,
        lock=app_lock,
        reply_markup=_ag_back_markup(app, req_msg_id is not None),
        message_id=req_msg_id,
    )


def _format_warmup_notice(ack_data: dict[str, Any], overview: Any) -> str:
    pinged = ack_data.get("pinged") or []
    errors = ack_data.get("errors") or {}
    email_mode = (overview or {}).get("settings", {}).get("email_display", "full") if isinstance(overview, dict) else "full"
    if pinged:
        names = ", ".join(
            mask_email(str(p.get("email") or ""), email_mode, name=str(p.get("name") or ""))
            for p in pinged
        )
        notice = f"Пинг OK ({len(pinged)}): {names}"
        if errors:
            notice += f" · ошибок: {len(errors)}"
        return notice
    if errors:
        first_err = next(iter(errors.values()))
        return f"Ошибка пинга: {first_err}"
    return str(ack_data.get("skipped_msg") or "Нет аккаунтов для прогрева (таймеры уже идут).")


def _ack_ag_warmup(app: Any, req_chat_id: int, req_msg_id: int | None, _result: Any, ack_data: Any, *, lease: Any = None) -> None:
    if isinstance(ack_data, dict):
        overview = ack_data.get("overview")
        notice = _format_warmup_notice(ack_data, overview)
        _render_overview_or_notice(app, req_chat_id, req_msg_id, overview, notice, lease=lease)
        return
    err = extract_ag_error(ack_data, "Ошибка прогрева")
    send_card_guarded(
        app,
        req_chat_id,
        f"{tg_icon('cross')} Ошибка прогрева Antigravity: {html.escape(str(err))}",
        lease=lease,
        lock=get_app_state_lock(app),
        reply_markup=_ag_back_markup(app, req_msg_id is not None),
        message_id=req_msg_id,
    )


def _ack_ag_settings(app: Any, req_chat_id: int, req_msg_id: int | None, result: Any, ack_data: Any, *, lease: Any = None) -> None:
    app_lock = get_app_state_lock(app)
    if result == "executed" and isinstance(ack_data, dict):
        overview = ack_data.get("overview")
        if isinstance(overview, dict):
            app.latest_antigravity_data = overview
            store_antigravity_id_hashes(app, overview)
            with app_lock:
                if lease is not None and not is_card_owner(app, lease):
                    return
                navigate_card(app, "antigravity_settings", chat_id=req_chat_id, message_id=req_msg_id)
                render_lease = (
                    capture_card_lease(app, chat_id=req_chat_id, message_id=req_msg_id, view="antigravity_settings")
                    if lease is not None
                    else None
                )
            key = ack_data.get("key")
            notice = f"Параметр '{key}' обновлен." if key else "Настройки обновлены."
            send_card_guarded(
                app,
                req_chat_id,
                antigravity_settings_text(overview, notice=notice),
                lease=render_lease,
                lock=app_lock,
                reply_markup=antigravity_settings_markup(overview),
                message_id=req_msg_id,
            )
            return
    err = extract_ag_error(ack_data, "Не удалось обновить настройку")
    send_card_guarded(
        app,
        req_chat_id,
        f"{tg_icon('cross')} Ошибка настроек Antigravity: {html.escape(str(err))}",
        lease=lease,
        lock=app_lock,
        reply_markup=_ag_back_markup(app, req_msg_id is not None),
        message_id=req_msg_id,
    )


def _ack_ag_restart(app: Any, req_chat_id: int, req_msg_id: int | None, result: Any, ack_data: Any, *, lease: Any = None) -> None:
    overview = ack_data.get("overview") if isinstance(ack_data, dict) else None
    if result == "executed" and isinstance(overview, dict):
        _render_overview_or_notice(
            app, req_chat_id, req_msg_id, overview, "Antigravity IDE перезапущена.", lease=lease
        )
        return
    text = (
        f"{tg_icon('refresh')} <b>Antigravity IDE перезапущена</b>"
        if result == "executed"
        else f"{tg_icon('cross')} Не удалось перезапустить IDE."
    )
    send_card_guarded(
        app,
        req_chat_id,
        text,
        lease=lease,
        lock=get_app_state_lock(app),
        reply_markup=_ag_back_markup(app, req_msg_id is not None),
        message_id=req_msg_id,
    )


def _ack_ag_export(app: Any, req_chat_id: int, req_msg_id: int | None, result: Any, ack_data: Any, *, lease: Any = None) -> None:
    app_lock = get_app_state_lock(app)
    back_markup = _ag_back_markup(app, req_msg_id is not None)
    if result == "executed" and isinstance(ack_data, dict):
        cnt = ack_data.get("accounts_count", 0)
        path = html.escape(str(ack_data.get("export_path") or ""))
        send_card_guarded(
            app,
            req_chat_id,
            f"<b>Экспорт сохранён локально на ПК.</b>\nАккаунтов: {cnt}\nФайл: <code>{path}</code>",
            lease=lease,
            lock=app_lock,
            reply_markup=back_markup,
            message_id=req_msg_id,
        )
        return
    error = html.escape(str(extract_ag_error(ack_data, result or "Неизвестная ошибка")))
    send_card_guarded(
        app,
        req_chat_id,
        f"Не удалось сохранить экспорт: <code>{error}</code>",
        lease=lease,
        lock=app_lock,
        reply_markup=back_markup,
        message_id=req_msg_id,
    )


def _ack_ag_heal(app: Any, req_chat_id: int, req_msg_id: int | None, result: Any, ack_data: Any, *, lease: Any = None) -> None:
    app_lock = get_app_state_lock(app)
    back_markup = None
    if req_msg_id and hasattr(app.ui.templates, "back_button"):
        back_target = "apps_menu" if getattr(app, "current_menu_view", None) == "apps_menu" else "antigravity_menu"
        back_markup = {"inline_keyboard": [app.ui.templates.back_button(back_target)]}
    if result == "executed" and isinstance(ack_data, dict):
        srv = html.escape(str(ack_data.get("server", "—")))
        lat = ack_data.get("latency", 0)
        lat_str = f" ({lat}ms)" if lat else ""
        msg = (
            f"{tg_icon('wifi')} <b>Antigravity &amp; VPN успешно восстановлены!</b>\n"
            f" ├ Сервер INCY: <b>{srv}</b>{lat_str}\n"
            f" ├ Google HTTPS: <b>Доступен</b>\n"
            f" └ Antigravity IDE: <b>Перезапущена</b>"
        )
        send_card_guarded(
            app,
            req_chat_id,
            msg,
            lease=lease,
            lock=app_lock,
            reply_markup=back_markup,
            message_id=req_msg_id,
        )
        return
    err = extract_ag_error(ack_data, "Не удалось восстановить доступ к Google через VPN")
    send_card_guarded(
        app,
        req_chat_id,
        f"{tg_icon('cross')} Ошибка лечения Antigravity: {html.escape(str(err))}",
        lease=lease,
        lock=app_lock,
        reply_markup=back_markup,
        message_id=req_msg_id,
    )


def _cache_overview_from_stale_ag_ack(app: Any, action_kind: str, result: Any, ack_data: Any) -> None:
    if result != "executed" or not isinstance(ack_data, dict):
        return
    overview = ack_data if action_kind == "list" else ack_data.get("overview")
    if isinstance(overview, dict) and (isinstance(overview.get("accounts"), list) or isinstance(overview.get("settings"), dict)):
        app.latest_antigravity_data = overview
        store_antigravity_id_hashes(app, overview)


_AG_ACK_HANDLERS = {
    "list": _ack_ag_list,
    "switch": _ack_ag_switch,
    "warmup": _ack_ag_warmup,
    "settings": _ack_ag_settings,
    "restart": _ack_ag_restart,
    "export": _ack_ag_export,
    "heal": _ack_ag_heal,
    "fix": _ack_ag_heal,
}


def handle_antigravity_ack(app: Any, cmd_id: Any, result: Any, ack_data: Any) -> None:
    """Process final Antigravity command ACKs and render or cache overviews safely."""
    with get_app_state_lock(app):
        target = app.pending.antigravity_cmd_ids.pop(cmd_id, None)
        if target is not None:
            lease = pop_card_lease(app, cmd_id)
            owns_card = (lease is None) or is_card_owner(app, lease)
            app.pending.timestamps.pop(cmd_id, None)
            app.pending.deadlines.pop(cmd_id, None)
        else:
            lease = None
            owns_card = False
    if target is None:
        return
    req_chat_id, req_msg_id, action_kind = target
    if not owns_card:
        LOG.debug("Skipping stale Antigravity ACK UI render for cmd_id=%s (%s)", cmd_id, action_kind)
        _cache_overview_from_stale_ag_ack(app, action_kind, result, ack_data)
        return
    handler = _AG_ACK_HANDLERS.get(action_kind)
    if handler is not None:
        handler(app, req_chat_id, req_msg_id, result, ack_data, lease=lease)
