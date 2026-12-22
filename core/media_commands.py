"""Playback commands for a Windows media session or keyboard fallback."""

from __future__ import annotations

import ctypes
import logging
import sys
from ctypes import wintypes
from datetime import timedelta
from typing import Any

LOG = logging.getLogger("media_manager")


_MEDIA_KEY_CODES = {
    "toggle_play": 0xB3,
    "play": 0xB3,
    "pause": 0xB3,
    "next": 0xB0,
    "wave": 0xB0,
    "prev": 0xB1,
}

_SESSION_METHOD_MAP = {
    "toggle_play": "try_toggle_play_pause_async",
    "play": "try_play_async",
    "pause": "try_pause_async",
    "next": "try_skip_next_async",
    "prev": "try_skip_previous_async",
    # For Yandex Music: skip to next track in My Wave or play
    "wave": "try_skip_next_async",
}


def _simulate_windows_media_key(action: str) -> bool:
    vk_code = _MEDIA_KEY_CODES.get(action)
    if vk_code is None or sys.platform != "win32":
        return False
    LOG.info("No active SMTC session for %s, simulating Windows media key", action)
    user32 = ctypes.windll.user32
    user32.keybd_event.argtypes = [ctypes.c_ubyte, ctypes.c_ubyte, wintypes.DWORD, ctypes.c_size_t]
    user32.keybd_event.restype = None
    user32.keybd_event(vk_code, 0, 0, 0)
    user32.keybd_event(vk_code, 0, 2, 0)
    return True


async def _seek_session(session: Any, raw_delta: Any) -> bool:
    delta = 10.0 if raw_delta is None else float(raw_delta)
    timeline = session.get_timeline_properties()
    current_pos = timeline.position.total_seconds() if timeline and timeline.position is not None else 0.0
    end_pos = timeline.end_time.total_seconds() if timeline and timeline.end_time is not None else 300.0
    target_pos = max(0.0, min(end_pos, current_pos + delta))
    try:
        return bool(await session.try_change_playback_position_async(timedelta(seconds=target_pos)))
    except TypeError:
        ticks = int(target_pos * 10_000_000)
        return bool(await session.try_change_playback_position_async(ticks))


async def execute_session_command(action: str, session: Any, **kwargs: Any) -> bool:
    if not session:
        return _simulate_windows_media_key(action)

    method_name = _SESSION_METHOD_MAP.get(action)
    if method_name is not None:
        return bool(await getattr(session, method_name)())

    if action == "seek":
        return await _seek_session(session, kwargs.get("delta", 10.0))

    LOG.warning("Unknown media control action: %s", action)
    return False
