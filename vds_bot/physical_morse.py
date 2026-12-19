"""Pure Morse gesture tracker and timed-mode helpers for physical button control."""

from __future__ import annotations

import logging
import secrets
import time

from .physical_ui import MORSE_UNLOCK_WINDOW_SECONDS

LOG = logging.getLogger("pc-control-bot.physical_button")

PHYSICAL_TEST_TIMEOUT_SECONDS = 120.0  # Matches PHYSICAL_TEST_TIMEOUT_MS on ESP8266
PHYSICAL_RECORD_TIMEOUT_SECONDS = 90.0  # Matches 60s ESP RECORDING_TIMEOUT_MS + grace


class MorseGestureTracker:
    """Tracks 6-second button press sequences to detect Morse unlock and workspace combos."""

    def __init__(self) -> None:
        self.gesture_buffer: list[tuple[str, float]] = []
        self.last_unlock_triggered_at: float = 0.0
        self.last_unlock_gesture_at: float = 0.0
        self.last_unlock_consumed_count: int = 0

    def reset(self) -> None:
        self.gesture_buffer.clear()
        self.last_unlock_consumed_count = 0

    def is_within_combo_window(self, now: float) -> bool:
        return (now - self.last_unlock_gesture_at <= 6.0) and len(self.gesture_buffer) > 0

    def process_press(self, symbol: str, now: float, unlock_pattern: str) -> str | None:
        old_len = len(self.gesture_buffer)
        self.gesture_buffer = [(s, t) for (s, t) in self.gesture_buffer if now - t <= 6.0]
        if len(self.gesture_buffer) < old_len or (now - self.last_unlock_triggered_at > 6.0):
            self.last_unlock_consumed_count = 0
        self.gesture_buffer.append((symbol, now))

        ws_pattern = unlock_pattern + "HH"
        ws_len = len(ws_pattern)
        if len(self.gesture_buffer) >= ws_len:
            recent_ws = "".join(s for (s, _) in self.gesture_buffer[-ws_len:])
            if recent_ws == ws_pattern:
                self.reset()
                return "unlock_and_workspace"

        pattern_len = len(unlock_pattern)
        if len(self.gesture_buffer) >= pattern_len:
            recent = "".join(s for (s, _) in self.gesture_buffer[-pattern_len:])
            if recent == unlock_pattern:
                new_presses = len(self.gesture_buffer) - min(self.last_unlock_consumed_count, len(self.gesture_buffer))
                if (now - self.last_unlock_triggered_at > 3.0) and new_presses >= pattern_len:
                    self.last_unlock_triggered_at = now
                    self.last_unlock_consumed_count = len(self.gesture_buffer)
                    return "unlock"

        return None


def store_recorded_draft_token(drafts: dict[str, str], seq: str, *, max_entries: int = 10) -> str:
    """Insert a recorded sequence behind a short opaque callback token with bounded FIFO."""
    token = secrets.token_hex(6)
    drafts[token] = seq
    while len(drafts) > max_entries:
        drafts.pop(next(iter(drafts)), None)
    return token


def evaluate_morse_unlock_eligibility(
    eligible: bool,
    last_success_at: float | None,
    *,
    now: float | None = None,
) -> tuple[bool, str]:
    """Return whether physical Morse unlock is permitted within the 5-minute window."""
    if not eligible:
        return False, "Пароль включения на кнопке не вводился (или уже использован)."
    ts = time.time() if now is None else float(now)
    if last_success_at is None:
        return False, "Пароль включения на кнопке не зафиксирован."
    if ts - last_success_at > MORSE_UNLOCK_WINDOW_SECONDS:
        return False, "Прошло более 5 минут с момента включения ПК кнопкой."
    return True, ""


def is_timed_mode_expired(mode_started_at: float, timeout_seconds: float, now: float) -> bool:
    """Return True when an interactive recording/test mode has exceeded its deadline."""
    return mode_started_at > 0.0 and (now - mode_started_at) >= timeout_seconds
