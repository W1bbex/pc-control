"""Playback commands for a Windows media session or keyboard fallback."""

import ctypes
import logging
import sys
from ctypes import wintypes
from datetime import timedelta

LOG = logging.getLogger("media_manager")


async def execute_session_command(action: str, session, **kwargs) -> bool:
    if not session:
        if sys.platform != "win32":
            return False
        LOG.info("No active SMTC session for %s, simulating Windows media key", action)
        user32 = ctypes.windll.user32
        user32.keybd_event.argtypes = [ctypes.c_ubyte, ctypes.c_ubyte, wintypes.DWORD, ctypes.c_size_t]
        user32.keybd_event.restype = None
        if action in ("toggle_play", "play", "pause"):
            user32.keybd_event(0xB3, 0, 0, 0)
            user32.keybd_event(0xB3, 0, 2, 0)
            return True
        elif action in ("next", "wave"):
            user32.keybd_event(0xB0, 0, 0, 0)
            user32.keybd_event(0xB0, 0, 2, 0)
            return True
        elif action == "prev":
            user32.keybd_event(0xB1, 0, 0, 0)
            user32.keybd_event(0xB1, 0, 2, 0)
            return True
        return False

    if action == "toggle_play":
        return await session.try_toggle_play_pause_async()
    elif action == "play":
        return await session.try_play_async()
    elif action == "pause":
        return await session.try_pause_async()
    elif action == "next":
        return await session.try_skip_next_async()
    elif action == "prev":
        return await session.try_skip_previous_async()
    elif action == "seek":
        raw_delta = kwargs.get("delta", 10.0)
        delta = 10.0 if raw_delta is None else float(raw_delta)
        timeline = session.get_timeline_properties()
        current_pos = timeline.position.total_seconds() if timeline and timeline.position is not None else 0.0
        end_pos = timeline.end_time.total_seconds() if timeline and timeline.end_time is not None else 300.0
        target_pos = max(0.0, min(end_pos, current_pos + delta))
        try:
            return await session.try_change_playback_position_async(timedelta(seconds=target_pos))
        except TypeError:
            ticks = int(target_pos * 10_000_000)
            return await session.try_change_playback_position_async(ticks)
    elif action == "wave":
        # For Yandex Music: skip to next track in My Wave or play
        return await session.try_skip_next_async()
    else:
        LOG.warning("Unknown media control action: %s", action)
        return False
