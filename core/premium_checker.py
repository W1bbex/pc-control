"""
Module for checking Telegram Premium status of users with persistent 24-hour caching.
Prevents redundant calls to Telegram Bot API and enables graceful UI adaptation.
"""

from __future__ import annotations

import json
import logging
import math
import threading
import time
from pathlib import Path
from typing import Any

from core.atomic_files import write_json_atomic

LOG = logging.getLogger("pc-control-bot.premium_checker")

DEFAULT_CACHE_TTL = 86400  # 24 hours


class PremiumChecker:
    def __init__(self, cache_path: Path | None = None, ttl_seconds: int = DEFAULT_CACHE_TTL):
        self.ttl = ttl_seconds
        if cache_path is None:
            base_dir = Path(__file__).resolve().parent.parent / "data"
            self.cache_path = base_dir / "premium_cache.json"
        else:
            self.cache_path = Path(cache_path)

        self._lock = threading.Lock()
        self._memory_cache: dict[int, dict[str, Any]] = {}
        self._load_cache()

    def _load_cache(self) -> None:
        if not self.cache_path.exists():
            return
        try:
            with open(self.cache_path, encoding="utf-8") as f:
                data = json.load(f)
                if not isinstance(data, dict):
                    return
                for k, v in data.items():
                    if not isinstance(v, dict):
                        continue
                    try:
                        self._memory_cache[int(k)] = v
                    except (ValueError, TypeError):
                        pass
                if self._prune_expired_locked():
                    self._save_cache()
        except Exception as e:
            LOG.warning("Failed to load premium cache from %s: %s", self.cache_path, e)

    def _prune_expired_locked(self, now: float | None = None) -> bool:
        """Remove entries expired past the retention window (expires_at + ttl <= now)."""
        cur = time.time() if now is None else float(now)
        removed = False
        for uid in list(self._memory_cache.keys()):
            entry = self._memory_cache[uid]
            exp = entry.get("expires_at")
            if isinstance(exp, (int, float)) and not isinstance(exp, bool) and exp > 0 and (exp + self.ttl) <= cur:
                self._memory_cache.pop(uid, None)
                removed = True
        return removed

    @staticmethod
    def _is_entry_fresh(entry: dict[str, Any] | None, now: float) -> bool:
        if not isinstance(entry, dict):
            return False
        exp = entry.get("expires_at")
        return (
            isinstance(exp, (int, float))
            and not isinstance(exp, bool)
            and math.isfinite(exp)
            and exp > now
        )

    def _save_cache(self) -> None:
        try:
            write_json_atomic(self.cache_path, self._memory_cache, indent=2, ensure_ascii=False)
        except Exception as e:
            LOG.warning("Failed to save premium cache to %s: %s", self.cache_path, e)

    def record_user(self, user_obj: dict[str, Any] | None) -> bool:
        """Record or update premium status from an incoming Telegram User dictionary."""
        if not user_obj or not isinstance(user_obj, dict):
            return False
        user_id = user_obj.get("id")
        if not user_id:
            return False
        return self.update_from_user_obj(int(user_id), user_obj)

    def update_from_user_obj(self, user_id: int, user_obj: dict[str, Any] | None) -> bool:
        """Update cache directly from an incoming Telegram User object (e.g. from update)."""
        if not user_obj:
            return self.get_cached_status(user_id)

        is_premium = bool(user_obj.get("is_premium", False))
        with self._lock:
            self._prune_expired_locked()
            self._memory_cache[int(user_id)] = {
                "is_premium": is_premium,
                "expires_at": time.time() + self.ttl,
                "source": "incoming_event"
            }
            self._save_cache()
        return is_premium

    def get_cached_status(self, user_id: int, allow_stale: bool = True) -> bool:
        """Returns cached status if still valid; if allow_stale is True, returns last known value."""
        uid = int(user_id)
        with self._lock:
            entry = self._memory_cache.get(uid)
            if not entry:
                return False
            if self._is_entry_fresh(entry, time.time()):
                return bool(entry.get("is_premium", False))
            if allow_stale:
                return bool(entry.get("is_premium", False))
        return False

    def is_user_premium(
        self,
        user_id: int,
        user_obj: dict[str, Any] | None = None,
        bot_api: Any = None
    ) -> bool:
        """
        Determines if user has Telegram Premium:
        1. Uses user_obj if provided (zero API calls).
        2. Returns fresh cached value if TTL has not expired.
        3. Falls back to bot_api.call('getChat', ...) if cache is expired/missing.
        """
        uid = int(user_id)

        if user_obj is not None:
            return self.update_from_user_obj(uid, user_obj)

        with self._lock:
            entry = self._memory_cache.get(uid)
            if self._is_entry_fresh(entry, time.time()):
                return bool(entry["is_premium"]) if entry is not None else False

        # Need to query API if bot_api provided
        if bot_api:
            try:
                chat = bot_api.call("getChat", {"chat_id": uid})
                if chat and isinstance(chat, dict):
                    # Check explicit is_premium or indicators available only to Premium accounts
                    accent_color_id = chat.get("accent_color_id")
                    is_prem = bool(
                        chat.get("is_premium")
                        or chat.get("emoji_status_custom_emoji_id")
                        or (isinstance(accent_color_id, int) and not isinstance(accent_color_id, bool) and accent_color_id > 6)
                    )
                    with self._lock:
                        self._memory_cache[uid] = {
                            "is_premium": is_prem,
                            "expires_at": time.time() + self.ttl,
                            "source": "getChat"
                        }
                        self._save_cache()
                    return is_prem
            except Exception as e:
                LOG.warning("Failed getChat check for user %s: %s", uid, e)

        # Fallback to stale cached status or False
        return self.get_cached_status(uid)
