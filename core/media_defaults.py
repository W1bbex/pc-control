"""Lazy configuration and canonical UI icon defaults for MediaManager."""

from __future__ import annotations

import json
import logging
import os
import threading
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Tuple

from core.runtime_config import ensure_env_loaded

LOG = logging.getLogger("media_manager")

_UI_ICONS_LOCK = threading.Lock()
_UI_ICONS_CACHE: Optional[Dict[str, str]] = None

_DEFAULT_UI_ICONS: Dict[str, Tuple[str, str]] = {
    "btn_play": ("play", "5330015871299527534"),
    "btn_pause": ("pause", "5330570905628222348"),
    "btn_next": ("next", "5330255053733276330"),
    "btn_prev": ("prev", "5330363570376977789"),
    "btn_fwd10": ("fwd10", "5330317725896059016"),
    "btn_back10": ("back10", "5330294859490179153"),
    "btn_wave": ("wave", "5330448799707998190"),
    "tag_note": ("music", "5330477356945551054"),
    "tag_artist": ("headphones", "5330526830673831881"),
    "tag_status_play": ("play", "5330015871299527534"),
    "tag_status_pause": ("pause", "5330570905628222348"),
    "tag_clock": ("clock", "5330473500064912704"),
    "tag_slider_dot": ("dot", "5330193051585391352"),
    "tag_heart_unliked": ("heart_unliked", "5346165399304055198"),
}


def load_config_data(config_path: Path) -> dict:
    """Load config.json safely as a dict, returning {} on missing or unreadable file."""
    if not config_path.exists():
        return {}
    try:
        with open(config_path, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except (OSError, ValueError) as exc:
        LOG.debug("Ignoring unreadable config.json at %s: %s", config_path, exc)
        return {}


def load_canonical_icons() -> dict:
    """Load resources/icons.json relative to the repository root."""
    for candidate in (
        Path(__file__).resolve().parent.parent / "resources" / "icons.json",
        Path(__file__).resolve().parent / "resources" / "icons.json",
    ):
        if candidate.exists():
            try:
                with open(candidate, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    return data if isinstance(data, dict) else {}
            except (OSError, ValueError) as exc:
                LOG.debug("Ignoring unreadable icons.json at %s: %s", candidate, exc)
    return {}


def get_ui_icons() -> Dict[str, str]:
    """Lazily load canonical media UI emoji icons without file I/O at import time."""
    global _UI_ICONS_CACHE
    with _UI_ICONS_LOCK:
        if _UI_ICONS_CACHE is not None:
            return dict(_UI_ICONS_CACHE)
        canonical = load_canonical_icons()
        icons = {
            ui_key: str(canonical.get(icon_key, fallback))
            for ui_key, (icon_key, fallback) in _DEFAULT_UI_ICONS.items()
        }
        icons["tag_heart_liked"] = str(canonical.get("heart_liked", canonical.get("heart", "5346267379007530615")))
        _UI_ICONS_CACHE = icons
        return dict(_UI_ICONS_CACHE)


def resolve_media_defaults(config_path: Path, overrides: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """Load environment and config defaults lazily during MediaManager initialization."""
    ensure_env_loaded()
    cfg = load_config_data(config_path)
    ov = overrides or {}
    raw_tg = cfg.get("telegram")
    tg_cfg: Dict[str, Any] = raw_tg if isinstance(raw_tg, dict) else {}
    raw_ym = cfg.get("yandex_music")
    ym_cfg: Dict[str, Any] = raw_ym if isinstance(raw_ym, dict) else {}

    default_token = (
        ov.get("DEFAULT_TOKEN")
        or os.getenv("TELEGRAM_BOT_TOKEN")
        or tg_cfg.get("token")
        or tg_cfg.get("bot_token")
        or ""
    )
    default_user_id = ov.get("DEFAULT_USER_ID")
    if default_user_id is None:
        raw_tg_uid = os.getenv("TELEGRAM_USER_ID")
        if raw_tg_uid in (None, ""):
            raw_tg_uid = tg_cfg.get("user_id")
        default_user_id = 0 if raw_tg_uid in (None, "") else raw_tg_uid

    yandex_token = (
        ov.get("YANDEX_TOKEN")
        or os.getenv("YANDEX_MUSIC_TOKEN")
        or ym_cfg.get("token")
        or ""
    )
    yandex_uid = ov.get("YANDEX_UID")
    if yandex_uid is None:
        raw_ym_uid = os.getenv("YANDEX_MUSIC_UID")
        if raw_ym_uid in (None, ""):
            raw_ym_uid = ym_cfg.get("uid")
        yandex_uid = 0 if raw_ym_uid in (None, "") else raw_ym_uid

    return {
        "default_token": default_token,
        "default_user_id": default_user_id,
        "yandex_token": yandex_token,
        "yandex_uid": yandex_uid,
    }
