#!/usr/bin/env python3
"""Pure Telegram presentation builders for workspace and game setup flows."""

import html

try:
    from .ui_icons import ICONS
except ImportError:
    from ui_icons import ICONS


def format_workspace_step_line(step, status_str):
    app_emoji_id = step.get("emoji_id")
    fallback = step.get("fallback_emoji", "📱")
    if app_emoji_id:
        app_icon_tag = f'<tg-emoji emoji-id="{app_emoji_id}">{fallback}</tg-emoji> '
    else:
        app_icon_tag = f"{fallback} "

    clock_id = ICONS.get("clock")
    check_id = ICONS.get("check")
    cross_id = ICONS.get("cross")
    refresh_id = ICONS.get("refresh")

    safe_label = html.escape(str(step.get("label", "")))
    raw_status = str(status_str or "⏳ В очереди")
    if raw_status in ("⏳ В очереди", "queued", "None"):
        status_display = f'<tg-emoji emoji-id="{clock_id}">⏳</tg-emoji> В очереди' if clock_id else "⏳ В очереди"
    elif raw_status in ("🔄 Запуск...", "starting", "running"):
        status_display = f'<tg-emoji emoji-id="{refresh_id}">🔄</tg-emoji> Запуск...' if refresh_id else "🔄 Запуск..."
    elif raw_status in ("✅", "✅ Запущен", "verified", "already_running_verified"):
        status_display = f'<tg-emoji emoji-id="{check_id}">✅</tg-emoji>' if check_id else "✅"
    elif "❌" in raw_status or "Ошибка" in raw_status or raw_status == "failed":
        clean_err = html.escape(raw_status.replace("❌", "").strip())
        status_display = f'<tg-emoji emoji-id="{cross_id}">❌</tg-emoji> {clean_err}' if cross_id else html.escape(raw_status)
    else:
        status_display = html.escape(raw_status)

    return f"{app_icon_tag}{safe_label} — {status_display}"


def _nav_row():
    return [
        {"text": "Скриншот", "style": "primary", "icon_custom_emoji_id": ICONS.get("screenshot"), "callback_data": "screenshot"},
        {"text": "Главное меню", "style": "primary", "icon_custom_emoji_id": ICONS.get("back"), "callback_data": "menu"},
    ]


def build_setup_checklist_text(title, steps, app_statuses):
    lines = [
        format_workspace_step_line(step, (app_statuses or {}).get(step["id"], "⏳ В очереди"))
        for step in steps
    ]
    safe_title = html.escape(str(title))
    return f"<b>{safe_title}</b>\n\n" + "\n".join(lines)


def build_setup_cancel_markup():
    cancel_btn = {"text": "Отменить запуск", "style": "danger", "callback_data": "flow_workspace_cancel"}
    if ICONS.get("cross"):
        cancel_btn["icon_custom_emoji_id"] = ICONS.get("cross")
    return {"inline_keyboard": [[cancel_btn]]}


def build_setup_locked_card():
    button = {"text": "Разблокировать Windows", "style": "primary", "callback_data": "unlock_windows_manual"}
    if ICONS.get("lock"):
        button["icon_custom_emoji_id"] = ICONS["lock"]
    text = "<b>Сетап не подтверждён</b>\n\nБот потерял подтверждение, что Windows разблокирована."
    return text, {"inline_keyboard": [[button]]}


def build_setup_retry_markup(retry_label, retry_callback, include_screenshot=False, cancel_menu=False):
    rows = [
        [{"text": retry_label, "style": "primary", "icon_custom_emoji_id": ICONS.get("refresh"), "callback_data": retry_callback}],
    ]
    if include_screenshot:
        rows.append(_nav_row())
    elif cancel_menu:
        rows.append([{"text": "Отмена", "style": "danger", "icon_custom_emoji_id": ICONS.get("cross"), "callback_data": "menu"}])
    else:
        rows.append([{"text": "Главное меню", "style": "primary", "icon_custom_emoji_id": ICONS.get("back"), "callback_data": "menu"}])
    return {"inline_keyboard": rows}


def build_minimize_failed_markup():
    return {
        "inline_keyboard": [
            [{"text": "Свернуть окна", "style": "primary", "icon_custom_emoji_id": ICONS.get("screen"), "callback_data": "minimize_windows"}],
            _nav_row(),
        ]
    }


def build_setup_success_markup(include_esc=False):
    rows = []
    if include_esc:
        rows.append([
            {"text": "Нажать ESC", "style": "primary", "icon_custom_emoji_id": ICONS.get("terminal"), "callback_data": "press_esc"},
        ])
    rows.append(_nav_row())
    return {"inline_keyboard": rows}
