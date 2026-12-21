#!/usr/bin/env python3
"""Console Router: handles callbacks for interactive terminal, target/shell toggling, and quick commands."""

from __future__ import annotations

import logging
from typing import Any

from vds_bot.card_ownership import navigate_card

LOG = logging.getLogger("pc-control-bot.routers.console")


def _apply_console_changes(
    app: Any,
    *,
    active_chat_id: Any = ...,
    target: Any = ...,
    shell: Any = ...,
    awaiting_shutdown_time_chat_id: Any = ...,
    view: str | None = None,
    chat_id: int | None = None,
    message_id: int | None = None,
    set_main: bool = False,
) -> None:
    if active_chat_id is not ...:
        app.console_state.active_chat_id = active_chat_id
    if target is not ...:
        app.console_state.target = target
    if shell is not ...:
        app.console_state.shell = shell
    if awaiting_shutdown_time_chat_id is not ...:
        app.shutdown.awaiting_time_chat_id = awaiting_shutdown_time_chat_id
    if view is not None:
        navigate_card(app, view, chat_id=chat_id, message_id=message_id, set_main_menu_id=set_main)


def _update_console_state(app: Any, **changes: Any) -> None:
    lock = getattr(app, "state_lock", None)
    if lock is not None:
        with lock:
            _apply_console_changes(app, **changes)
    else:
        _apply_console_changes(app, **changes)


def route_console_callback(app: Any, data: str, chat_id: int, message_id: int, callback_id: str) -> bool:
    """Handle console callback queries. Returns True if handled, False otherwise."""
    # 1. Open Console
    if data == "console_open":
        _update_console_state(
            app,
            active_chat_id=chat_id,
            awaiting_shutdown_time_chat_id=None,
            view="console",
            chat_id=chat_id,
            message_id=message_id,
        )
        app.ui.answer_callback(callback_id)
        text = app.ui.templates.console_card_text(target=app.console_state.target, shell=app.console_state.shell)
        markup = app.ui.templates.console_menu_markup(target=app.console_state.target, shell=app.console_state.shell)
        app.ui.send_message(chat_id, text, reply_markup=markup, message_id=message_id)
        return True

    # 2. Close Console
    if data == "console_close":
        _update_console_state(
            app,
            active_chat_id=None,
            view="main",
            chat_id=chat_id,
            message_id=message_id,
            set_main=bool(message_id),
        )
        app.ui.answer_callback(callback_id)
        if hasattr(app, "save_state"):
            app.save_state()
        app.ui.send_message(
            chat_id,
            app.monitoring.dashboard_text(),
            reply_markup=app._main_menu_markup(),
            message_id=message_id,
        )
        return True

    # 3. Toggle Shell (CMD <-> PowerShell)
    if data == "console_toggle_shell":
        new_shell = "cmd" if app.console_state.shell == "powershell" else "powershell"
        _update_console_state(app, shell=new_shell)
        app.ui.answer_callback(callback_id)
        app.save_state()
        text = app.ui.templates.console_card_text(target=app.console_state.target, shell=app.console_state.shell)
        markup = app.ui.templates.console_menu_markup(target=app.console_state.target, shell=app.console_state.shell)
        app.ui.send_message(chat_id, text, reply_markup=markup, message_id=message_id)
        return True

    # 4. Toggle Target (Desktop <-> SYSTEM)
    if data == "console_toggle_target":
        new_target = "system" if app.console_state.target == "desktop" else "desktop"
        _update_console_state(app, target=new_target)
        app.ui.answer_callback(callback_id)
        app.save_state()
        text = app.ui.templates.console_card_text(target=app.console_state.target, shell=app.console_state.shell)
        markup = app.ui.templates.console_menu_markup(target=app.console_state.target, shell=app.console_state.shell)
        app.ui.send_message(chat_id, text, reply_markup=markup, message_id=message_id)
        return True

    # 5. Quick Console Commands
    if data.startswith("console_quick:"):
        q_cmd = data.split(":", 1)[1]
        app.ui.answer_callback(callback_id, f"Выполняю {q_cmd}...")
        app.console.execute_console_command(chat_id, q_cmd, target=app.console_state.target, shell=app.console_state.shell)
        return True

    return False
