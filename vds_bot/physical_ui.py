#!/usr/bin/env python3
"""Pure UI text and inline-keyboard builders for physical button and Morse unlock flows."""

from __future__ import annotations

import time
from typing import Any

from .telegram_ui import ICONS

MORSE_UNLOCK_WINDOW_SECONDS = 300.0  # 5 minutes


def format_password_display(password_str: str | None) -> str:
    if not password_str:
        return "<i>Не задан</i>"
    return " · ".join("CLICK" if c == "C" else "HOLD" for c in password_str)


def render_physical_control_text(
    saved_password: str | None,
    saved_unlock_pattern: str | None,
    unlock_eligible: bool,
    last_morse_success_at: float | None,
    now: float | None = None,
) -> str:
    game_id = ICONS.get("game")
    game_tag = f'<tg-emoji emoji-id="{game_id}">🎮</tg-emoji> ' if game_id else ""
    pwd_display = "••••" if saved_password else "<i>Не задан</i>"
    count_str = f" ({len(saved_password)} шагов)" if saved_password else ""
    unlock_display = format_password_display(saved_unlock_pattern or "CC")
    unlock_count = f" ({len(saved_unlock_pattern)} шага)" if saved_unlock_pattern else " (по умолчанию)"
    ws_pattern = (saved_unlock_pattern or "CC") + "HH"
    ws_display = format_password_display(ws_pattern)

    pulse_green = ICONS.get("status_active") or "5345809221961167372"
    pulse_red = ICONS.get("status_inactive") or "5345825096160291312"

    if unlock_eligible:
        cur_ts = time.time() if now is None else float(now)
        elapsed = int(cur_ts - (last_morse_success_at or 0))
        remaining = max(0, int(MORSE_UNLOCK_WINDOW_SECONDS - elapsed))
        if remaining > 0:
            icon_tag = f'<tg-emoji emoji-id="{pulse_green}">🟢</tg-emoji> '
            status_line = f"{icon_tag}Активна ({remaining} сек)"
        else:
            icon_tag = f'<tg-emoji emoji-id="{pulse_red}">🔴</tg-emoji> '
            status_line = f"{icon_tag}Истекла"
    else:
        icon_tag = f'<tg-emoji emoji-id="{pulse_red}">🔴</tg-emoji> '
        status_line = f"{icon_tag}Неактивна"

    lock_id = ICONS.get("lock")
    lock_tag = f'<tg-emoji emoji-id="{lock_id}">🔒</tg-emoji> ' if lock_id else ""

    return (
        f"{game_tag}<b>Физическая кнопка</b>\n\n"
        f"{lock_tag}<b>Морзе-управление (ESP8266)</b>\n"
        f" ├ Пароль включения: {pwd_display}{count_str}\n"
        f" ├ Жест разблокировки: {unlock_display}{unlock_count}\n"
        f" ├ Жест сетапа: {ws_display}\n"
        f" └ Окно разблокировки: {status_line}"
    )


def render_physical_control_markup(ui: Any, has_password: bool, esp_locked: bool) -> dict[str, Any]:
    keyboard = []
    pwd_btn_text = "Изменить пароль включения" if has_password else "Задать пароль включения"
    pwd_btn: dict[str, Any] = {
        "text": pwd_btn_text,
        "style": "primary",
        "callback_data": "physical_record_begin",
    }
    if ICONS.get("pencil"):
        pwd_btn["icon_custom_emoji_id"] = ICONS.get("pencil")
    keyboard.append([pwd_btn])

    unlock_btn: dict[str, Any] = {
        "text": "Жест разблокировки",
        "style": "primary",
        "callback_data": "physical_unlock_pattern_begin",
    }
    if ICONS.get("lock"):
        unlock_btn["icon_custom_emoji_id"] = ICONS.get("lock")

    test_btn: dict[str, Any] = {"text": "Тест нажатий", "style": "primary", "callback_data": "physical_test"}
    if ICONS.get("game"):
        test_btn["icon_custom_emoji_id"] = ICONS.get("game")

    keyboard.append([unlock_btn, test_btn])

    if has_password:
        del_btn: dict[str, Any] = {
            "text": "Удалить пароль включения",
            "style": "danger",
            "callback_data": "physical_password_delete",
        }
        if ICONS.get("trash"):
            del_btn["icon_custom_emoji_id"] = ICONS.get("trash")
        keyboard.append([del_btn])

    if esp_locked:
        unl_btn: dict[str, Any] = {
            "text": "Кнопка заблокирована — Разблокировать",
            "style": "success",
            "callback_data": "physical_unlock",
        }
        if ICONS.get("check"):
            unl_btn["icon_custom_emoji_id"] = ICONS.get("check")
        keyboard.append([unl_btn])

    keyboard.append(ui.templates.back_button("settings_menu"))
    return {"inline_keyboard": keyboard}


def render_password_record_text(draft: list[str], last_press_info: str | None) -> str:
    seq_display = (
        format_password_display("".join(draft))
        if draft
        else "<i>Нажимай физическую кнопку на корпусе ПК...</i>"
    )
    count = len(draft)
    status_steps = f"{count} / 12 шагов"
    check_id = ICONS.get("check")
    if count < 4:
        status_steps += " (минимум 4)"
    else:
        status_steps += f' <tg-emoji emoji-id="{check_id}">✅</tg-emoji>' if check_id else " (готово)"

    last_press = f"\nПоследнее нажатие: <code>{last_press_info}</code>" if last_press_info else ""
    pencil_id = ICONS.get("pencil")
    pencil_tag = f'<tg-emoji emoji-id="{pencil_id}">✏️</tg-emoji> ' if pencil_id else ""

    return (
        f"{pencil_tag}<b>Запись пароля включения ПК</b>\n\n"
        "Нажимай кнопку на корпусе ПК или используй кнопки ниже:\n"
        "• <b>CLICK</b> — короче 500 мс\n"
        "• <b>HOLD</b> — от 500 мс\n\n"
        f"Текущая комбинация:\n<blockquote><b>{seq_display}</b></blockquote>\n"
        f"Шагов: <b>{status_steps}</b>{last_press}\n\n"
        "<i>Пауза 3 сек сохранит комбинацию, либо нажми кнопку ниже.</i>"
    )


def render_password_record_markup(draft: list[str]) -> dict[str, Any]:
    keyboard: list[Any] = [
        [
            {"text": "+ CLICK", "style": "primary", "callback_data": "physical_add:C"},
            {"text": "+ HOLD", "style": "primary", "callback_data": "physical_add:H"},
        ]
    ]
    edit_row: list[dict[str, Any]] = []
    if draft:
        back_btn: dict[str, Any] = {"text": "Стереть шаг", "style": "primary", "callback_data": "physical_back"}
        if ICONS.get("back"):
            back_btn["icon_custom_emoji_id"] = ICONS.get("back")
        edit_row.append(back_btn)

        clear_btn: dict[str, Any] = {"text": "Очистить", "style": "primary", "callback_data": "physical_clear"}
        if ICONS.get("trash") or ICONS.get("refresh"):
            clear_btn["icon_custom_emoji_id"] = ICONS.get("trash") or ICONS.get("refresh")
        edit_row.append(clear_btn)
    if edit_row:
        keyboard.append(edit_row)

    action_row: list[dict[str, Any]] = []
    if len(draft) >= 4:
        save_btn: dict[str, Any] = {"text": "Сохранить", "style": "success", "callback_data": "physical_save"}
        if ICONS.get("check"):
            save_btn["icon_custom_emoji_id"] = ICONS.get("check")
        action_row.append(save_btn)
    cancel_btn: dict[str, Any] = {"text": "Отмена", "style": "danger", "callback_data": "physical_cancel_record"}
    if ICONS.get("cross"):
        cancel_btn["icon_custom_emoji_id"] = ICONS.get("cross")
    action_row.append(cancel_btn)
    keyboard.append(action_row)
    return {"inline_keyboard": keyboard}


def render_unlock_builder_text(
    saved_unlock_pattern: str | None,
    draft: list[str],
    last_press_info: str | None,
) -> str:
    cur = format_password_display(saved_unlock_pattern or "CC")
    draft_display = format_password_display("".join(draft))
    last_press = f"\n⚡️ Последнее нажатие: <code>{last_press_info}</code>" if last_press_info else ""
    return (
        "<b>🔓 Настройка жеста разблокировки Windows</b>\n\n"
        f"Текущий жест:\n<blockquote><b>{cur}</b></blockquote>\n\n"
        f"Новый жест:\n<blockquote><b>{draft_display if draft else 'Нажимай кнопку на корпусе или кнопки ниже'}</b></blockquote>\n"
        f"Шагов: {len(draft)} / 8 (минимум 2, по умолчанию 2 клика){last_press}\n\n"
        "<i>Этот жест вводится на кнопке для разблокировки Windows в течение 5 минут после морзе-включения.</i>"
    )


def render_unlock_builder_markup(draft_len: int) -> dict[str, Any]:
    keyboard: list[Any] = [
        [
            {"text": "➕ CLICK (короткое)", "callback_data": "unlock_pat_add:C"},
            {"text": "➕ HOLD (длинное)", "callback_data": "unlock_pat_add:H"},
        ],
        [
            {"text": "↩ Убрать", "callback_data": "unlock_pat_back"},
            {"text": "🔄 Сброс (2 клика)", "callback_data": "unlock_pat_reset"},
        ],
    ]
    if draft_len >= 2:
        keyboard.append([{"text": "✅ Сохранить жест", "callback_data": "unlock_pat_save"}])
    keyboard.append([{"text": "✖ Отмена", "callback_data": "physical_button"}])
    return {"inline_keyboard": keyboard}


def render_recorded_confirmation(ui: Any, target_seq: str, draft_token: str) -> tuple[str, dict[str, Any]]:
    labels = format_password_display(target_seq)
    text = (
        f"<b>🎙 Пароль на кнопке зафиксирован ({len(target_seq)} шагов):</b>\n\n"
        f"<blockquote><b>{labels}</b></blockquote>\n\n"
        "Сохранить эту комбинацию в память ESP?"
    )
    markup = {
        "inline_keyboard": [
            [{"text": "💾 Сохранить в ESP", "callback_data": f"physical_record_save:{draft_token}"}],
            [{"text": "🔁 Натикать заново", "callback_data": "physical_record_begin"}],
            ui.templates.back_button("physical_button"),
        ]
    }
    return text, markup
