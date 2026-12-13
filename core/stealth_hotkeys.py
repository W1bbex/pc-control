#!/usr/bin/env python3
"""Hotkey parsing, modifier checks, and sequence matching for StealthOverlay."""

from __future__ import annotations

import logging
from typing import Callable, Optional, Set, Tuple

LOG = logging.getLogger("stealth_guard.hotkeys")

MODIFIER_VKS = {0x10, 0x11, 0x12, 0x5B, 0x5C, 0xA0, 0xA1, 0xA2, 0xA3, 0xA4, 0xA5}

MODIFIER_VK_MAP = {
    0x5B: "win",
    0x5C: "win",
    0x11: "ctrl",
    0xA2: "ctrl",
    0xA3: "ctrl",
    0x12: "alt",
    0xA4: "alt",
    0xA5: "alt",
    0x10: "shift",
    0xA0: "shift",
    0xA1: "shift",
}

RUSSIAN_KEY_MAP = {
    "й": ord("Q"), "ц": ord("W"), "у": ord("E"), "к": ord("R"), "е": ord("T"),
    "н": ord("Y"), "г": ord("U"), "ш": ord("I"), "щ": ord("O"), "з": ord("P"),
    "х": 0xDB,     "ъ": 0xDD,     "ф": ord("A"), "ы": ord("S"), "в": ord("D"),
    "а": ord("F"), "п": ord("G"), "р": ord("H"), "о": ord("J"), "л": ord("K"),
    "д": ord("L"), "ж": 0xBA,     "э": 0xDE,     "я": ord("Z"), "ч": ord("X"),
    "с": ord("C"), "м": ord("V"), "и": ord("B"), "т": ord("N"), "ь": ord("M"),
    "б": 0xBC,     "ю": 0xBE,
}

VK_MAP = {
    "esc": 0x1B, "escape": 0x1B, "tab": 0x09, "space": 0x20,
    "enter": 0x0D, "return": 0x0D, "backspace": 0x08, "delete": 0x2E,
    "del": 0x2E, "insert": 0x2D, "home": 0x24, "end": 0x23,
    "pageup": 0x21, "pagedown": 0x22, "pause": 0x13,
}

for _i in range(1, 13):
    VK_MAP[f"f{_i}"] = 0x6F + _i

for _i in range(10):
    VK_MAP[f"num{_i}"] = 0x60 + _i
    VK_MAP[f"numpad{_i}"] = 0x60 + _i

_MODIFIER_ALIASES = {
    "ctrl": "ctrl", "control": "ctrl",
    "alt": "alt", "menu": "alt",
    "shift": "shift",
    "win": "win", "windows": "win", "super": "win",
}


def normalize_vk(vk: int) -> int:
    """Normalize numpad digit keys (0x60-0x69) to top-row digit keys (0x30-0x39)."""
    if 0x60 <= vk <= 0x69:
        return vk - 0x60 + 0x30
    return vk


def vk_matches(candidate: int, target: int) -> bool:
    """Check if candidate VK code matches target VK code (accounting for numpad digits)."""
    return candidate == target or normalize_vk(candidate) == normalize_vk(target)


def _resolve_key_part(part: str) -> Optional[int]:
    if part in VK_MAP:
        return normalize_vk(VK_MAP[part])
    if part in RUSSIAN_KEY_MAP:
        return normalize_vk(RUSSIAN_KEY_MAP[part])
    if len(part) == 1 and ("a" <= part <= "z" or "0" <= part <= "9"):
        return normalize_vk(ord(part.upper()))
    return None


def parse_hotkey(hotkey_str: str) -> Tuple[Set[str], Set[int]]:
    """Parse hotkey string into (required_modifiers_set, required_vk_codes_set)."""
    parts = [p.strip().lower() for p in hotkey_str.split("+") if p.strip()]
    modifiers: Set[str] = set()
    vks: Set[int] = set()

    for part in parts:
        mod = _MODIFIER_ALIASES.get(part)
        if mod:
            modifiers.add(mod)
            continue
        vk = _resolve_key_part(part)
        if vk is not None:
            vks.add(vk)
        else:
            LOG.warning("Unknown key in hotkey: %s", part)

    if not vks:
        vks.add(0x1B)
    return modifiers, vks


def parse_hotkey_sequence(hotkey_str: str) -> list[int]:
    """Extract ordered list of normalized non-modifier VK codes from hotkey string."""
    parts = [p.strip().lower() for p in hotkey_str.split("+") if p.strip()]
    seq: list[int] = []
    for part in parts:
        if part in _MODIFIER_ALIASES:
            continue
        vk = _resolve_key_part(part)
        if vk is not None:
            seq.append(vk)
    return seq


def check_modifiers_matching(
    required_mods: Set[str],
    down_keys: Set[int],
    get_async_key_state: Optional[Callable[[int], int]],
) -> bool:
    """Check whether required modifiers are held via async key state or tracked hook keys."""
    try:
        if get_async_key_state is None:
            raise RuntimeError("No GetAsyncKeyState")
        ctrl_hw = bool(get_async_key_state(0x11) & 0x8000)
        alt_hw = bool(get_async_key_state(0x12) & 0x8000)
        shift_hw = bool(get_async_key_state(0x10) & 0x8000)
        win_hw = bool((get_async_key_state(0x5B) | get_async_key_state(0x5C)) & 0x8000)
    except Exception:
        ctrl_hw = alt_hw = shift_hw = win_hw = False

    active = {
        "ctrl": ctrl_hw or any(k in down_keys for k in (0x11, 0xA2, 0xA3)),
        "alt": alt_hw or any(k in down_keys for k in (0x12, 0xA4, 0xA5)),
        "shift": shift_hw or any(k in down_keys for k in (0x10, 0xA0, 0xA1)),
        "win": win_hw or any(k in down_keys for k in (0x5B, 0x5C)),
    }
    return all(active.get(mod, False) for mod in required_mods)


def is_chord_matched(
    norm_vk: int,
    required_vks: Set[int],
    down_keys: Set[int],
    get_async_key_state: Optional[Callable[[int], int]],
) -> bool:
    if not required_vks:
        return False
    for req_vk in required_vks:
        req_norm = normalize_vk(req_vk)
        hw_down = bool(get_async_key_state(req_vk) & 0x8000) if get_async_key_state else False
        is_down = (
            req_norm == norm_vk
            or hw_down
            or any(normalize_vk(k) == req_norm for k in down_keys)
        )
        if not is_down:
            return False
    return True
