#!/usr/bin/env python3
"""Static workspace/game setup step definitions and checklist inspection helpers."""

from __future__ import annotations

from typing import Any

from .ui_icons import ICONS


def _vpn_step(vpn: str) -> dict[str, Any]:
    if str(vpn).lower() == "happ":
        return {
            "id": "happ_vpn",
            "label": "Happ (VPN)",
            "emoji_id": ICONS.get("app_happ"),
            "fallback_emoji": "🌐",
            "icon_key": "app_happ",
        }
    return {
        "id": "incy_vpn",
        "label": "INCY (VPN)",
        "emoji_id": ICONS.get("app_incy"),
        "fallback_emoji": "🌐",
        "icon_key": "app_incy",
    }


def get_workspace_steps(vpn: str = "incy") -> list[dict[str, Any]]:
    """Return ordered checklist steps for the default workspace setup flow."""
    return [
        {
            "id": "telegram",
            "label": "Telegram",
            "emoji_id": ICONS.get("app_telegram") or ICONS.get("telegram"),
            "fallback_emoji": "💬",
            "icon_key": "telegram",
        },
        {
            "id": "yandex_music",
            "label": "Yandex Music",
            "emoji_id": ICONS.get("app_yandex_music") or ICONS.get("music"),
            "fallback_emoji": "🎵",
            "icon_key": "music",
        },
        _vpn_step(vpn),
        {
            "id": "chrome",
            "label": "Google Chrome",
            "emoji_id": ICONS.get("app_chrome") or ICONS.get("chrome"),
            "fallback_emoji": "🌐",
            "icon_key": "chrome",
        },
        {
            "id": "antigravity",
            "label": "Antigravity",
            "emoji_id": ICONS.get("app_antigravity") or ICONS.get("terminal"),
            "fallback_emoji": "🚀",
            "icon_key": "terminal",
        },
        {
            "id": "chatgpt",
            "label": "ChatGPT",
            "emoji_id": ICONS.get("app_chatgpt") or ICONS.get("bot"),
            "fallback_emoji": "🤖",
            "icon_key": "bot",
        },
    ]


GAME_INFO: dict[str, dict[str, Any]] = {
    "minecraft": {
        "id": "game_minecraft",
        "name": "Minecraft",
        "scenario": "Игровой сетап: Minecraft",
        "emoji_id": ICONS.get("game_minecraft") or ICONS.get("game"),
        "fallback_emoji": "⛏",
    },
    "warcraft3": {
        "id": "game_warcraft3",
        "name": "Warcraft 3",
        "scenario": "Игровой сетап: Warcraft 3",
        "emoji_id": ICONS.get("game_warcraft3") or ICONS.get("game"),
        "fallback_emoji": "⚔",
    },
    "gta5": {
        "id": "game_gta5",
        "name": "GTA 5 Legacy",
        "scenario": "Игровой сетап: GTA 5 Legacy",
        "emoji_id": ICONS.get("game_gta5") or ICONS.get("game"),
        "fallback_emoji": "🚗",
    },
    "roblox": {
        "id": "game_roblox",
        "name": "Roblox",
        "scenario": "Игровой сетап: Roblox",
        "emoji_id": ICONS.get("game_roblox") or ICONS.get("game"),
        "fallback_emoji": "🟥",
    },
    "gtasa": {
        "id": "game_gtasa",
        "name": "GTA SA",
        "scenario": "Игровой сетап: GTA SA",
        "emoji_id": ICONS.get("game_gtasa") or ICONS.get("game"),
        "fallback_emoji": "🚗",
    },
}


def get_game_steps(game_key: str = "gta5", vpn: str = "incy") -> list[dict[str, Any]]:
    """Return ordered checklist steps for a game launch flow."""
    g_info = GAME_INFO.get(game_key, GAME_INFO["gta5"])
    return [
        _vpn_step(vpn),
        {
            "id": "antigravity",
            "label": "Antigravity",
            "emoji_id": ICONS.get("app_antigravity") or ICONS.get("terminal"),
            "fallback_emoji": "🚀",
            "icon_key": "terminal",
        },
        {
            "id": g_info["id"],
            "label": g_info["name"],
            "emoji_id": g_info["emoji_id"],
            "fallback_emoji": g_info["fallback_emoji"],
            "icon_key": "game",
        },
    ]


WORKSPACE_STEPS = get_workspace_steps("happ")


def find_unverified_steps(steps: list[dict[str, Any]], statuses: dict[str, Any]) -> list[str]:
    """Return labels of required setup steps that were not confirmed with a checkmark."""
    return [
        s["label"]
        for s in steps
        if s.get("required", True) and statuses.get(s["id"]) != "✅"
    ]


def find_skipped_optional_steps(steps: list[dict[str, Any]], statuses: dict[str, Any]) -> list[str]:
    """Return labels of optional setup steps that did not complete with a checkmark."""
    return [
        s["label"]
        for s in steps
        if not s.get("required", True) and statuses.get(s["id"]) != "✅"
    ]
