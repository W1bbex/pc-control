#!/usr/bin/env python3
"""Pure HTML & Markup Formatters for MQTT Event Notifications."""

from __future__ import annotations

import html
from collections.abc import Callable
from typing import Any

_CODEX_DIAGNOSTIC_MESSAGES = {
    "already_running": "Codex ещё работает. Полностью закрой его и повтори проверку.",
    "busy": "Предыдущая проверка ещё выполняется. Дождись результата.",
    "window_visible": "Окно Codex появилось. Проверь, что приложение работает.",
    "process_without_window": "Процесс работает, но видимое окно за 15 секунд не появилось.",
    "process_exited": "Процесс появился, но завершился до появления окна.",
    "not_started": "Окно и процесс за 15 секунд не появились.",
    "error": "Не удалось выполнить проверку запуска.",
}

_STEALTH_EXIT_REASONS = {
    "local_hotkey": (
        "🔓 <b>Режим скрытности отключен локально</b> (хоткей <code>Win+W+1</code>)",
        "<i>Локальный выход: <code>Win+W+1</code></i>",
    ),
    "emergency_escape": (
        "🔓 <b>Режим скрытности отключен</b> (экстренный выход 5x <code>Escape</code>)",
        "<i>Экстренный выход: 5x <code>Escape</code></i>",
    ),
    "network_offline": (
        "⚠️ <b>Режим скрытности отключен по таймауту сети</b> (ПК не в сети)",
        "<i>Аварийный таймер: отсутствие связи</i>",
    ),
    "watchdog_timeout": (
        "⏱ <b>Режим скрытности отключен по таймеру</b> (watchdog)",
        "<i>Сработал таймер автоотключения</i>",
    ),
    "remote_command": (
        "🔓 <b>Режим скрытности отключен удаленно</b>",
        "<i>Команда управления</i>",
    ),
}


def format_screenshot_caption(captured_at: str) -> str:
    return f"<b>🖼️ Скриншот экрана ПК</b>\n{captured_at} МСК"


def format_codex_diagnostic_text(ack_data: dict[str, Any]) -> str:
    variant = html.escape(str(ack_data.get("variant", "?")))
    state = ack_data.get("state")
    detail = _CODEX_DIAGNOSTIC_MESSAGES.get(str(state or ""), "Неизвестный результат.")
    code = ack_data.get("exit_code")
    if code is not None:
        detail += f"\nКод процесса запуска: <code>{html.escape(str(code))}</code>."
    if state == "error" and ack_data.get("error"):
        detail += f"\n<code>{html.escape(str(ack_data['error']))}</code>"
    return f"<b>Codex · вариант {variant}</b>\n\n{detail}"


def format_stealth_exit_messages(reason: Any) -> tuple[str, str, str]:
    reason_key = str(reason) if reason is not None else "local_hotkey"
    if reason_key in _STEALTH_EXIT_REASONS:
        alert_header, footer_reason = _STEALTH_EXIT_REASONS[reason_key]
    else:
        alert_header = "🔓 <b>Режим скрытности отключен</b>"
        footer_reason = f"<i>Причина: <code>{html.escape(reason_key)}</code></i>"

    active_card_text = (
        "<b>🔓 Режим скрытности отключен</b>\n\n"
        "• Дисплеи разбужены\n"
        "• Поглощение ввода снято\n"
        "• Звук восстановлен\n\n"
        f"{footer_reason}"
    )
    standalone_text = (
        f"{alert_header}\n\n"
        "• Дисплеи разбужены\n"
        "• Ввод мыши и клавиатуры восстановлен\n"
        "• Звук восстановлен"
    )
    return alert_header, active_card_text, standalone_text


def format_force_off_timeout_card(back_button_fn: Callable[[str], Any]) -> tuple[str, dict[str, Any]]:
    text = "<b>⏱ Таймаут аварийного выключения</b>\n\nESP8266 не подтвердил команду. Питание ПК могло остаться включённым."
    return text, {"inline_keyboard": [back_button_fn("power_menu")]}


def format_force_off_ack_card(result: Any, back_button_fn: Callable[[str], Any]) -> tuple[str, dict[str, Any]]:
    if result == "executed":
        text = (
            "<b>⚡ Аварийное выключение принято ESP8266</b>\n\n"
            "Контроллер запустил удержание кнопки питания (5 секунд).\n"
            "Проверьте, что ПК перешёл в оффлайн."
        )
        return text, {"inline_keyboard": [back_button_fn("menu")]}

    text = (
        "<b>❌ Аварийное выключение отклонено ESP8266</b>\n\n"
        f"Причина: <code>{html.escape(str(result))}</code>.\n"
        "Питание ПК могло остаться включённым."
    )
    return text, {"inline_keyboard": [back_button_fn("power_menu")]}


def format_shutdown_ack_accepted_text() -> str:
    return "<b>✅ Windows приняла команду выключения.</b>\n\nОжидаю подтверждение, что ПК действительно перешёл в offline…"


def format_shutdown_ack_rejected_text(result: Any, ack_data: Any) -> str:
    detail = ""
    if isinstance(ack_data, dict):
        err = ack_data.get("error")
        code = ack_data.get("exit_code")
        if err:
            detail = f"\nПричина: <code>{html.escape(str(err)[:300])}</code>"
        elif code is not None:
            detail = f"\nКод завершения: <code>{html.escape(str(code))}</code>"
    return f"<b>❌ Выключение отклонено.</b>\n\nОтвет агента: <code>{html.escape(str(result))}</code>{detail}"


def format_shutdown_command_timeout_text() -> str:
    return "<b>❌ Выключение не подтверждено.</b>\n\nСистемный агент не ответил. ПК мог остаться включённым."


def format_console_command_timeout_text(command: Any, target: Any) -> str:
    safe_c = html.escape(str(command))
    return (
        f"⏱ <b>Таймаут выполнения команды:</b> <code>{safe_c}</code>\n\n"
        f"Агент <b>{str(target).upper()}</b> не ответил за отведённое время."
    )


def format_activity_error_card(
    date_str: str,
    error: Any,
    back_button_fn: Callable[[str], Any],
) -> tuple[str, dict[str, Any]]:
    safe_date = html.escape(date_str)
    safe_err = html.escape(str(error)[:200])
    markup = {
        "inline_keyboard": [
            [{"text": "Повторить", "style": "primary", "callback_data": "menu_activity"}],
            back_button_fn("menu"),
        ]
    }
    return f"❌ <b>Не удалось получить статистику за {safe_date}</b>\n\n<code>{safe_err}</code>", markup
