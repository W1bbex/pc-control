"""Foreground window watcher and active session flushing helpers for agent.py."""

from __future__ import annotations

import logging
import sys
import time
from typing import Any, Optional

from core.app_emoji_manager import IGNORED_PROCESSES
from core.runtime_config import activity_privacy_flags
from desktop.os_events import (
    get_window_title,
    is_telegram_control_chat,
    resolve_hwnd_app_info,
)

LOG = logging.getLogger("pc-control-agent")


def _resolve_os_fn(name: str, fallback: Any) -> Any:
    """Resolve an OS-event helper from the agent module so tests patching agent.<fn> apply."""
    agent_mod = sys.modules.get("agent")
    return getattr(agent_mod, name, fallback) if agent_mod is not None else fallback


def _update_title_and_emoji(
    agent: Any, exe_key: Optional[str], target_app: Any, title: Optional[str], in_chat: bool, *, publish_now: bool
) -> None:
    enabled, include_titles, _ = activity_privacy_flags(getattr(agent, "config", None))
    stored_title = title if include_titles else ""
    with agent.state_lock:
        if exe_key is not None:
            agent.current_session_title = stored_title if enabled else ""
        agent.in_pc_control_chat = in_chat
        resolved_app = agent.current_session_app or target_app

    if not enabled or not publish_now or not exe_key or exe_key in IGNORED_PROCESSES:
        return
    try:
        from core.app_emoji_manager import read_cached_emoji_id

        emoji_id = read_cached_emoji_id(agent.emoji_manager, exe_key)
        try:
            agent.publish_active_app_update(resolved_app, emoji_id, title if include_titles else None, is_pc_control=in_chat)
        except TypeError:
            agent.publish_active_app_update(resolved_app, emoji_id, title if include_titles else None)
    except Exception as exc:
        LOG.debug("Active app title publish skipped for %s: %s", exe_key, exc)


def run_fast_foreground_watcher(agent: Any) -> None:
    resolved_hwnd = None
    last_exe_key = None
    last_title = None
    unresolved_hwnd = None
    unresolved_retries = 0
    next_resolve_at = 0.0

    while not agent.stop_event.is_set():
        try:
            hwnd = agent.get_foreground_window_safe()
            if hwnd != resolved_hwnd or (not hwnd and unresolved_hwnd is not None):
                if not hwnd:
                    resolved_hwnd = hwnd
                    unresolved_hwnd = None
                    unresolved_retries = 0
                    next_resolve_at = 0.0
                    last_exe_key = None
                    last_title = None
                    agent._close_active_session()
                    with agent.state_lock:
                        agent.in_pc_control_chat = False
                    agent.stop_event.wait(0.5)
                    continue

                if hwnd != unresolved_hwnd:
                    unresolved_hwnd = hwnd
                    unresolved_retries = 0
                    next_resolve_at = 0.0

                if unresolved_retries >= 3 and time.monotonic() < next_resolve_at:
                    agent.stop_event.wait(0.5)
                    continue

                resolve_fn = _resolve_os_fn("resolve_hwnd_app_info", resolve_hwnd_app_info)
                chat_fn = _resolve_os_fn("is_telegram_control_chat", is_telegram_control_chat)
                exe_path, exe_name, title = resolve_fn(hwnd)
                if not exe_name:
                    unresolved_retries += 1
                    # No session remains associated with the previous resolved window.
                    resolved_hwnd = None
                    last_exe_key = None
                    last_title = None
                    agent._close_active_session()
                    with agent.state_lock:
                        agent.in_pc_control_chat = False
                    if unresolved_retries >= 3:
                        backoff = min(10.0, 2.0 * (2 ** min(unresolved_retries - 3, 2)))
                        next_resolve_at = time.monotonic() + backoff
                else:
                    resolved_hwnd = hwnd
                    unresolved_hwnd = None
                    unresolved_retries = 0
                    next_resolve_at = 0.0
                    exe_key = exe_name.lower()
                    in_chat = chat_fn(exe_key, title)
                    if exe_key != last_exe_key:
                        last_exe_key = exe_key
                        last_title = title
                        with agent.state_lock:
                            agent.in_pc_control_chat = in_chat
                        agent._handle_active_app_change(exe_path, exe_name, title)
                    elif title != last_title:
                        last_title = title
                        _update_title_and_emoji(agent, exe_key, exe_name, title, in_chat, publish_now=True)
            else:
                title_fn = _resolve_os_fn("get_window_title", get_window_title)
                chat_fn = _resolve_os_fn("is_telegram_control_chat", is_telegram_control_chat)
                title = title_fn(hwnd)
                if title != last_title:
                    last_title = title
                    in_chat = chat_fn(last_exe_key, title)
                    publish_now = bool(getattr(agent, "mqtt_online", False))
                    _update_title_and_emoji(agent, last_exe_key, last_exe_key, title, in_chat, publish_now=publish_now)
        except Exception as e:
            LOG.warning("Error in foreground watcher loop: %s", e)

        agent.stop_event.wait(0.5)


def flush_active_activity_session(agent: Any) -> None:
    enabled, include_titles, include_paths = activity_privacy_flags(getattr(agent, "config", None))
    with agent.state_lock:
        app_name = agent.current_session_app
        start_time = agent.current_session_start
        win_title = agent.current_session_title
        exe_p = agent.current_session_exe
        emoji_id = agent.current_session_emoji_id
        agent.current_session_app = None
        agent.current_session_start = None
        agent.current_session_title = ""
        agent.current_session_exe = None
        agent.current_session_emoji_id = None

    if not enabled or not (app_name and start_time):
        return
    try:
        from core.activity_db import get_activity_db

        get_activity_db().record_session(
            app_name=app_name,
            window_title=win_title if include_titles else "",
            exe_path=exe_p if include_paths else None,
            started_at=start_time,
            ended_at=time.time(),
            emoji_id=emoji_id,
        )
    except Exception as exc:
        LOG.debug("Failed flushing final activity session: %s", exc)
