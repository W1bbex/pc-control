#!/usr/bin/env python3
"""
Remote Console Execution Service for PC Control Bot.
Handles dispatching PowerShell / CMD commands to Desktop and SYSTEM agents, and formatting streaming outputs.
"""

from __future__ import annotations

import html
import logging
import time
from typing import Any

from .bot_state import get_app_state_lock

LOG = logging.getLogger("pc-control-bot.console")


def _send_or_edit(ui: Any, chat_id: int, text: str, message_id: int | None = None) -> None:
    res = ui.send_message(chat_id, text, message_id=message_id) if message_id else None
    if not res:
        ui.send_message(chat_id, text)


def _build_console_header(cmd_text: str, target: str, shell: str, exit_code: Any, elapsed: float) -> str:
    status_badge = "✅" if exit_code == 0 else f"❌ ({exit_code})"
    shell_badge = "PowerShell" if shell == "powershell" else "CMD"
    target_badge = "Desktop" if target == "desktop" else "SYSTEM"
    safe_cmd = cmd_text if len(cmd_text) <= 250 else cmd_text[:247] + "..."
    return (
        f"💻 <b>Консоль [{target_badge} | {shell_badge}]</b>\n"
        f"Команда: <code>{html.escape(safe_cmd)}</code>\n"
        f"Статус: {status_badge} | Время: <code>{elapsed:.2f}s</code>\n"
    )


def _combine_console_output(ack_data: dict[str, Any]) -> str:
    stdout = (ack_data.get("stdout") or "").strip()
    stderr = (ack_data.get("stderr") or "").strip()
    parts = [p for p in (stdout, f"--- STDERR ---\n{stderr}" if stdout and stderr else stderr) if p]
    return "\n".join(parts) if parts else "(нет вывода)"


def _truncate_escaped_preview(full_output: str, header_len: int) -> str:
    max_preview_escaped = max(200, 3500 - header_len)
    raw_limit = min(1000, max_preview_escaped)
    preview = full_output[:raw_limit]
    while preview and len(html.escape(preview)) > max_preview_escaped:
        raw_limit = max(50, raw_limit - 50)
        preview = full_output[:raw_limit]
    return html.escape(preview)


class ConsoleService:
    """Service providing remote terminal execution and command acknowledgements."""

    def __init__(self, app: Any) -> None:
        self.app = app

    def _validate_console_request(self, chat_id: int, cmd_text: str | None, target: str | None, shell: str | None) -> tuple[str, str, str] | None:
        app = self.app
        if not cmd_text or not cmd_text.strip():
            app.ui.send_message(chat_id, "⚠️ Команда не может быть пустой.")
            return None
        resolved_target = (target or app.console_state.target or "desktop").lower()
        resolved_shell = (shell or app.console_state.shell or "powershell").lower()
        if resolved_target == "desktop" and app.mqtt.desktop_status != "online":
            app.ui.send_message(
                chat_id,
                "❌ <b>Desktop-агент offline.</b>\nПереключитесь на <b>SYSTEM</b> или дождитесь разблокировки ПК.",
            )
            return None
        if resolved_target == "system" and app.mqtt.system_status != "online":
            app.ui.send_message(
                chat_id,
                "❌ <b>System-агент offline.</b>\nВключите ПК или проверьте службу boot_agent.",
            )
            return None
        return cmd_text.strip(), resolved_target, resolved_shell

    def _publish_console_action(self, target: str, action: str, args: dict[str, Any], timeout_s: int, command_id: str | None = None) -> Any:
        mqtt = self.app.mqtt
        kwargs: dict[str, Any] = {"args": args, "timeout": timeout_s}
        if command_id is not None:
            kwargs["command_id"] = command_id
        if target == "system":
            return mqtt.publish_system_action(action, **kwargs)
        return mqtt.publish_desktop_action(action, **kwargs)

    def execute_console_command(self, chat_id: int, cmd_text: str | None, target: str | None = None, shell: str | None = None) -> None:
        validated = self._validate_console_request(chat_id, cmd_text, target, shell)
        if validated is None:
            return
        cmd_text, target, shell = validated
        app = self.app
        timeout_s = 60
        action = "powershell" if shell == "powershell" else "cmd"
        args = {"command": cmd_text, "timeout": timeout_s, "shell": shell}

        shell_badge = "PowerShell" if shell == "powershell" else "CMD"
        target_badge = "Desktop" if target == "desktop" else "SYSTEM"
        status_msg = app.ui.send_message(
            chat_id,
            f"⏳ [<b>{target_badge}</b> | <b>{shell_badge}</b>] Выполняю:\n<code>{html.escape(cmd_text)}</code>",
        )
        status_msg_id = status_msg.get("message_id") if isinstance(status_msg, dict) else None
        pending_info = {
            "chat_id": chat_id,
            "message_id": status_msg_id,
            "command": cmd_text,
            "target": target,
            "shell": shell,
            "started_at": time.time(),
        }
        msg_fail = "❌ Не удалось отправить команду в MQTT (брокер недоступен)."

        if callable(getattr(type(app.mqtt), "generate_command_id", None)):
            cmd_id = app.mqtt.generate_command_id("sys" if target == "system" else "desk")
            with get_app_state_lock(app):
                app.console_state.pending_cmds[cmd_id] = pending_info
            if not self._publish_console_action(target, action, args, timeout_s, command_id=cmd_id):
                with get_app_state_lock(app):
                    app.console_state.pending_cmds.pop(cmd_id, None)
                _send_or_edit(app.ui, chat_id, msg_fail, message_id=status_msg_id)
            return

        cmd_id = self._publish_console_action(target, action, args, timeout_s)
        if not cmd_id:
            _send_or_edit(app.ui, chat_id, msg_fail, message_id=status_msg_id)
            return

        early_ack_data = None
        with get_app_state_lock(app):
            early_acks = app.console_state.early_acks
            if cmd_id in early_acks:
                early_ack_data = early_acks.pop(cmd_id)
            else:
                app.console_state.pending_cmds[cmd_id] = pending_info
        if early_ack_data is not None:
            self.handle_console_ack(pending_info, early_ack_data)

    def handle_console_ack(self, pending_cmd: dict[str, Any], data: dict[str, Any]) -> None:
        app = self.app
        chat_id = pending_cmd["chat_id"]
        status_msg_id = pending_cmd.get("message_id")
        cmd_text = pending_cmd["command"]
        elapsed = max(0.0, time.time() - pending_cmd.get("started_at", time.time()))

        ack_data = data.get("data")
        if not isinstance(ack_data, dict):
            ack_data = {"stderr": str(ack_data)} if ack_data else {}
        exit_code = ack_data.get("exit_code")
        if exit_code is None:
            exit_code = 0 if data.get("result") == "executed" else 1

        header = _build_console_header(cmd_text, pending_cmd["target"], pending_cmd["shell"], exit_code, elapsed)
        full_output = _combine_console_output(ack_data)
        escaped_output = html.escape(full_output)

        if len(header) + len(escaped_output) + 30 <= 3800:
            _send_or_edit(app.ui, chat_id, f"{header}\n<pre><code>{escaped_output}</code></pre>", status_msg_id)
            return

        escaped_preview = _truncate_escaped_preview(full_output, len(header))
        doc_res = app.ui.send_document(
            chat_id,
            full_output.encode("utf-8"),
            filename="console_output.txt",
            caption=f"📄 Вывод: {html.escape(cmd_text[:40])}",
        )
        note = (
            "Полный вывод прикреплён файлом."
            if doc_res
            else "но прикрепить файл не удалось. Показан сокращённый фрагмент:"
        )
        tail = "[см. вложенный файл]" if doc_res else "[обрезано]"
        summary_text = (
            f"{header}\n"
            f"⚠️ <i>Вывод слишком большой ({len(full_output)} симв.). {note}</i>\n\n"
            f"<pre><code>{escaped_preview}\n... {tail}</code></pre>"
        )
        _send_or_edit(app.ui, chat_id, summary_text, status_msg_id)
