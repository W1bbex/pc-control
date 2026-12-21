from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import requests

from core.atomic_files import write_json_atomic
from core.runtime_config import ensure_env_loaded, get_env

_extract_icon: Callable[..., Any] | None = None
try:
    from .icon_extractor import extract_app_icon_png as _extract_icon
except (ImportError, AttributeError, OSError):
    try:
        from icon_extractor import extract_app_icon_png as _extract_icon  # type: ignore[no-redef]
    except (ImportError, AttributeError, OSError):
        _extract_icon = None
extract_app_icon_png: Callable[..., Any] | None = _extract_icon

LOG = logging.getLogger("app_emoji_manager")

_parent = Path(__file__).resolve().parent
BASE_DIR = _parent.parent if _parent.name == "core" else _parent
DATA_DIR = BASE_DIR / "data"
_data_cache = DATA_DIR / "app_icon_cache.json"
_root_cache = BASE_DIR / "app_icon_cache.json"
CACHE_FILE = _data_cache if _data_cache.exists() or not _root_cache.exists() else _root_cache

def _resolve_emoji_defaults() -> tuple[str, int, str]:
    ensure_env_loaded()
    token = globals().get("DEFAULT_TOKEN")
    if token is None:
        token = get_env("TELEGRAM_BOT_TOKEN", "")
    user_id = globals().get("DEFAULT_USER_ID")
    if user_id is None:
        def_tg_uid = get_env("TELEGRAM_USER_ID", "0")
        try:
            user_id = int(def_tg_uid) if def_tg_uid else 0
        except (ValueError, TypeError):
            user_id = 0
    pack_name = globals().get("DEFAULT_PACK_NAME")
    if pack_name is None:
        pack_name = get_env("TELEGRAM_APPS_EMOJI_PACK", "pc_apps_pack")
    return token, user_id, pack_name


def __getattr__(name: str) -> Any:
    if name in ("DEFAULT_TOKEN", "DEFAULT_USER_ID", "DEFAULT_PACK_NAME"):
        token, user_id, pack_name = _resolve_emoji_defaults()
        return {
            "DEFAULT_TOKEN": token,
            "DEFAULT_USER_ID": user_id,
            "DEFAULT_PACK_NAME": pack_name,
        }[name]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

IGNORED_PROCESSES = {
    "idle",
    "system",
    "dwm.exe",
    "lsass.exe",
    "svchost.exe",
    "csrss.exe",
    "wininit.exe",
    "winlogon.exe",
    "services.exe",
    "searchhost.exe",
    "startmenuexperiencehost.exe",
    "shellexperiencehost.exe",
    "textinputhost.exe",
    "lockapp.exe",
    "applicationframehost.exe",
    "python.exe",
    "pythonw.exe",
    "psexec64.exe",
    "psexec.exe",
    "cmd.exe",
    "powershell.exe",
    "conhost.exe",
    "taskmgr.exe",
    "systemsettings.exe",
    "runtimebroker.exe",
}


class AppEmojiManager:
    def __init__(self, token: str | None = None, user_id: int | None = None, pack_name: str | None = None) -> None:
        default_token, default_user_id, default_pack_name = _resolve_emoji_defaults()
        self.token = default_token if token is None else token
        self.user_id = default_user_id if user_id is None else user_id
        self.pack_name = pack_name or default_pack_name
        self.cache = self._load_cache()
        self.last_notified_exe: str | None = None
        self.last_notified_time = 0.0
        self.upload_lock = threading.Lock()
        self._sticker_set_lock = threading.Lock()
        self._resolved_pack_name: str | None = None
        self._inflight: dict[str, threading.Event] = {}
        self._cache_epoch = 0

    def _get_sticker_set_lock(self) -> threading.Lock:
        lock = getattr(self, "_sticker_set_lock", None)
        if lock is None:
            lock = threading.Lock()
            self._sticker_set_lock = lock
        return lock

    def _get_inflight(self) -> dict[str, threading.Event]:
        inflight = getattr(self, "_inflight", None)
        if inflight is None:
            inflight = {}
            self._inflight = inflight
        return inflight

    def _resolve_pack_name(self) -> str:
        if not self._resolved_pack_name:
            if "_by_" in self.pack_name.lower():
                self._resolved_pack_name = self.pack_name
            else:
                data = requests.get(f"https://api.telegram.org/bot{self.token}/getMe", timeout=5).json()
                username = data.get("result", {}).get("username")
                if not data.get("ok") or not username:
                    raise ValueError("Could not resolve the Telegram bot username for the app icon pack")
                self._resolved_pack_name = f"{self.pack_name}_by_{username.lower()}"
        return self._resolved_pack_name

    def get_cached_emoji_id(self, key: str) -> str | None:
        normalized = (key or "").lower()
        if not normalized:
            return None
        with self.upload_lock:
            entry = self.cache.get(normalized)
            return entry.get("emoji_id") if isinstance(entry, dict) else None

    def _load_cache(self) -> dict[str, Any]:
        if CACHE_FILE.exists():
            try:
                with open(CACHE_FILE, encoding="utf-8") as f:
                    loaded = json.load(f)
                    return loaded if isinstance(loaded, dict) else {}
            except Exception as e:
                LOG.error("Failed to load icon cache: %s", e)
        return {}

    def _save_cache(self) -> None:
        try:
            write_json_atomic(CACHE_FILE, self.cache, indent=2, ensure_ascii=False)
        except Exception as e:
            LOG.error("Failed to save icon cache: %s", e)

    def _upload_sticker_and_fetch_emoji_id(self, key: str, exe_name: str, png_bytes: bytes) -> tuple[str | None, bool]:
        with self._get_sticker_set_lock():
            try:
                pack_name = self._resolve_pack_name()
                files = {"sticker": (f"{key}.png", png_bytes, "image/png")}
                stickers_data = {
                    "sticker": "attach://sticker",
                    "emoji_list": ["🪟"],
                    "format": "static",
                }
                res = requests.post(
                    f"https://api.telegram.org/bot{self.token}/addStickerToSet",
                    data={
                        "user_id": self.user_id,
                        "name": pack_name,
                        "sticker": json.dumps(stickers_data),
                    },
                    files=files,
                    timeout=5,
                )
                data = res.json()
                if not data.get("ok"):
                    desc = data.get("description", "")
                    if "STICKERSET_INVALID" in desc.upper() or "invalid sticker set name" in desc.lower():
                        LOG.info("Sticker set invalid/missing, recreating set via createNewStickerSet...")
                        c_res = requests.post(
                            f"https://api.telegram.org/bot{self.token}/createNewStickerSet",
                            data={
                                "user_id": self.user_id,
                                "name": pack_name,
                                "title": "PC Control App Icons",
                                "sticker_type": "custom_emoji",
                                "stickers": json.dumps([stickers_data]),
                            },
                            files={"sticker": (f"{key}.png", png_bytes, "image/png")},
                            timeout=5,
                        )
                        data = c_res.json()

                    if not data.get("ok"):
                        LOG.error("Failed adding sticker for %s: %s", exe_name, data)
                        return None, True

                set_res = requests.get(
                    f"https://api.telegram.org/bot{self.token}/getStickerSet",
                    params={"name": pack_name},
                    timeout=5,
                ).json()
                result_obj = set_res.get("result") if isinstance(set_res, dict) else None
                stickers = result_obj.get("stickers", []) if isinstance(result_obj, dict) else []
                emoji_id = stickers[-1].get("custom_emoji_id") if stickers else None
                return (emoji_id, False) if emoji_id else (None, True)
            except Exception as e:
                err_msg = str(e)
                if self.token and self.token in err_msg:
                    err_msg = err_msg.replace(self.token, "[REDACTED]")
                LOG.warning("Exception adding emoji for %s (will negative cache for 60s): %s", exe_name, err_msg)
                return None, True

    def _persist_emoji_result(
        self,
        key: str,
        exe_path: str,
        exe_name: str,
        epoch: int,
        emoji_id: str | None,
        should_negative_cache: bool,
    ) -> str | None:
        if emoji_id:
            with self.upload_lock:
                if getattr(self, "_cache_epoch", 0) == epoch:
                    self.cache[key] = {
                        "emoji_id": emoji_id,
                        "exe_path": exe_path,
                        "created_at": time.time(),
                    }
                    self._save_cache()
            LOG.info("Successfully added custom emoji for %s: %s", exe_name, emoji_id)
            return emoji_id

        if should_negative_cache:
            with self.upload_lock:
                if getattr(self, "_cache_epoch", 0) == epoch:
                    self.cache[key] = {"emoji_id": None, "failed_at": time.time()}
                    self._save_cache()
        return None

    def _claim_or_get_cached_emoji(self, key: str, exe_path: str) -> tuple[str, str | None, Any, int]:
        with self.upload_lock:
            if key in self.cache:
                entry = self.cache[key]
                if entry.get("emoji_id"):
                    return "hit", entry["emoji_id"], None, 0
                if entry.get("failed_at") and (time.time() - entry["failed_at"] < 60.0):
                    return "hit", None, None, 0
            if not exe_path:
                return "hit", None, None, 0

            inflight = self._get_inflight()
            if key in inflight:
                return "wait", None, inflight[key], 0
            epoch = getattr(self, "_cache_epoch", 0)
            my_event = threading.Event()
            inflight[key] = my_event
            return "claimed", None, my_event, epoch

    def get_or_create_emoji_id(self, exe_path: str, exe_name: str) -> str | None:
        token = getattr(self, "token", None)
        user_id = getattr(self, "user_id", None)
        key = (exe_name or "").lower()
        if not token or not user_id or not key:
            return None

        state, cached_id, event, epoch = self._claim_or_get_cached_emoji(key, exe_path)
        if state == "hit":
            return cached_id
        if state == "wait":
            event.wait(timeout=15.0)
            with self.upload_lock:
                entry = self.cache.get(key)
                return entry.get("emoji_id") if isinstance(entry, dict) else None

        try:
            if not os.path.exists(exe_path):
                return None

            # Extract real 100x100 transparent PNG outside upload_lock
            png_bytes = extract_app_icon_png(exe_path) if extract_app_icon_png is not None else None
            if not png_bytes:
                LOG.warning("Could not extract icon for %s (%s)", exe_name, exe_path)
                emoji_id, should_negative_cache = None, True
            else:
                emoji_id, should_negative_cache = self._upload_sticker_and_fetch_emoji_id(key, exe_name, png_bytes)

            return self._persist_emoji_result(key, exe_path, exe_name, epoch, emoji_id, should_negative_cache)
        finally:
            with self.upload_lock:
                inflight = self._get_inflight()
                if inflight.get(key) is event:
                    inflight.pop(key, None)
            event.set()

    def clear_all_emojis(self) -> None:
        """Wipe local cache and reset state."""
        with self.upload_lock:
            self._cache_epoch = getattr(self, "_cache_epoch", 0) + 1
            self.cache = {}
            self._save_cache()
            self.last_notified_exe = None
            self.last_notified_time = 0.0

    def notify_app_opened(self, exe_path: str, exe_name: str, window_title: str | None = None) -> str | None:
        key = (exe_name or "").lower()
        if not key or key in IGNORED_PROCESSES:
            return None

        now = time.time()
        with self.upload_lock:
            # Debounce: don't process same app repeatedly within 10 seconds
            if key == self.last_notified_exe and (now - self.last_notified_time < 10.0):
                entry = self.cache.get(key)
                return entry.get("emoji_id") if isinstance(entry, dict) else None

            self.last_notified_exe = key
            self.last_notified_time = now

        # Ensure icon is extracted and cached in custom emoji pack
        emoji_id = self.get_or_create_emoji_id(exe_path, exe_name)
        return emoji_id


def read_cached_emoji_id(emoji_manager: Any, exe_key: str) -> str | None:
    """Safely read an emoji_id from AppEmojiManager or compatible test mock."""
    if emoji_manager is None or not exe_key:
        return None
    if hasattr(type(emoji_manager), "get_cached_emoji_id"):
        return emoji_manager.get_cached_emoji_id(exe_key)
    entry = getattr(emoji_manager, "cache", {}).get(exe_key.lower())
    return entry.get("emoji_id") if isinstance(entry, dict) else None

