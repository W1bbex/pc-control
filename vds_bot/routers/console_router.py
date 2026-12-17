#!/usr/bin/env python3
"""Console Router: handles callbacks for interactive terminal, target/shell toggling, and quick commands."""

import logging

from vds_bot.bot_state import navigate_card

LOG = logging.getLogger("pc-control-bot.routers.console")


def _update_console_state(app, **changes) -> None:
    lock = getattr(app, "state_lock", None)
    if lock is not None:
        with lock:
            view = changes.pop("current_menu_view", None)
            chat_id = changes.pop("_nav_chat_id", None)
            message_id = changes.pop("_nav_message_id", None)
            set_main = bool(changes.pop("_nav_set_main", False))
            for key, value in changes.items():
                setattr(app, key, value)
            if view is not None:
                navigate_card(app, view, chat_id=chat_id, message_id=message_id, set_main_menu_id=set_main)
    else:
        view = changes.pop("current_menu_view", None)
        chat_id = changes.pop("_nav_chat_id", None)
        message_id = changes.pop("_nav_message_id", None)
        set_main = bool(changes.pop("_nav_set_main", False))
        for key, value in changes.items():
            setattr(app, key, value)
        if view is not None:
            navigate_card(app, view, chat_id=chat_id, message_id=message_id, set_main_menu_id=set_main)


def route_console_callback(app, data: str, chat_id: int, message_id: int, callback_id: str) -> bool:
    """Handle console callback queries. Returns True if handled, False otherwise."""
    # 1. Open Console
    if data == "console_open":
        _update_console_state(
            app,
            console_active_chat_id=chat_id,
            awaiting_shutdown_time_chat_id=None,
            current_menu_view="console",
            _nav_chat_id=chat_id,
            _nav_message_id=message_id,
        )
        app.ui.answer_callback(callback_id)
        text = app.ui.console_card_text(target=app.console_target, shell=app.console_shell)
        markup = app.ui.console_menu_markup(target=app.console_target, shell=app.console_shell)
        app.ui.send_message(chat_id, text, reply_markup=markup, message_id=message_id)
        return True

    # 2. Close Console
    if data == "console_close":
        _update_console_state(
            app,
            console_active_chat_id=None,
            current_menu_view="main",
            _nav_chat_id=chat_id,
            _nav_message_id=message_id,
            _nav_set_main=bool(message_id),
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
        new_shell = "cmd" if app.console_shell == "powershell" else "powershell"
        _update_console_state(app, console_shell=new_shell)
        app.ui.answer_callback(callback_id)
        app.save_state()
        text = app.ui.console_card_text(target=app.console_target, shell=app.console_shell)
        markup = app.ui.console_menu_markup(target=app.console_target, shell=app.console_shell)
        app.ui.send_message(chat_id, text, reply_markup=markup, message_id=message_id)
        return True

    # 4. Toggle Target (Desktop <-> SYSTEM)
    if data == "console_toggle_target":
        new_target = "system" if app.console_target == "desktop" else "desktop"
        _update_console_state(app, console_target=new_target)
        app.ui.answer_callback(callback_id)
        app.save_state()
        text = app.ui.console_card_text(target=app.console_target, shell=app.console_shell)
        markup = app.ui.console_menu_markup(target=app.console_target, shell=app.console_shell)
        app.ui.send_message(chat_id, text, reply_markup=markup, message_id=message_id)
        return True

    # 5. Quick Console Commands
    if data.startswith("console_quick:"):
        q_cmd = data.split(":", 1)[1]
        app.ui.answer_callback(callback_id, f"Выполняю {q_cmd}...")
        app.console.execute_console_command(chat_id, q_cmd, target=app.console_target, shell=app.console_shell)
        return True

    return False
