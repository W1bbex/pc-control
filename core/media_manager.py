#!/usr/bin/env python3
"""Windows Media Manager for PCControlAgent using WinRT GSMTC.
Provides media telemetry (track, artist, album, duration, position, cover URL)
and hardware playback control (play, pause, next, prev, seek).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

import requests
import winrt.windows.media.control as wmc

from core.media_catalog import resolve_catalog_track
from core.media_commands import execute_session_command
from core.runtime_config import ensure_env_loaded
from core.yandex_music_client import (
    build_yandex_headers,
    fetch_liked_track_ids,
    mount_physical_lan_adapter,
    post_track_like_toggle,
)

LOG = logging.getLogger("media_manager")
_MEDIA_LOCK_INIT_GUARD = threading.Lock()
_UI_ICONS_LOCK = threading.Lock()
_UI_ICONS_CACHE: Optional[Dict[str, str]] = None

_parent = Path(__file__).resolve().parent
BASE_DIR = _parent.parent if _parent.name == "core" else _parent
CONFIG_PATH = BASE_DIR / "config.json"
MAX_RESOLVE_CACHE_SIZE = 500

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


def _load_config_data() -> dict:
    if not CONFIG_PATH.exists():
        return {}
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except (OSError, ValueError) as exc:
        LOG.debug("Ignoring unreadable config.json at %s: %s", CONFIG_PATH, exc)
        return {}


def _load_canonical_icons() -> dict:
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
        canonical = _load_canonical_icons()
        icons = {
            ui_key: str(canonical.get(icon_key, fallback))
            for ui_key, (icon_key, fallback) in _DEFAULT_UI_ICONS.items()
        }
        icons["tag_heart_liked"] = str(canonical.get("heart_liked", canonical.get("heart", "5346267379007530615")))
        _UI_ICONS_CACHE = icons
        return dict(_UI_ICONS_CACHE)


def _resolve_media_defaults() -> Dict[str, Any]:
    """Load environment and config defaults lazily during MediaManager initialization."""
    ensure_env_loaded()
    cfg = _load_config_data()
    raw_tg = cfg.get("telegram")
    tg_cfg: Dict[str, Any] = raw_tg if isinstance(raw_tg, dict) else {}
    raw_ym = cfg.get("yandex_music")
    ym_cfg: Dict[str, Any] = raw_ym if isinstance(raw_ym, dict) else {}

    default_token = (
        globals().get("DEFAULT_TOKEN")
        or os.getenv("TELEGRAM_BOT_TOKEN")
        or tg_cfg.get("token")
        or tg_cfg.get("bot_token")
        or ""
    )
    default_user_id = globals().get("DEFAULT_USER_ID")
    if default_user_id is None:
        raw_tg_uid = os.getenv("TELEGRAM_USER_ID")
        if raw_tg_uid in (None, ""):
            raw_tg_uid = tg_cfg.get("user_id")
        default_user_id = 0 if raw_tg_uid in (None, "") else raw_tg_uid

    yandex_token = (
        globals().get("YANDEX_TOKEN")
        or os.getenv("YANDEX_MUSIC_TOKEN")
        or ym_cfg.get("token")
        or ""
    )
    yandex_uid = globals().get("YANDEX_UID")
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


def __getattr__(name: str):
    if name == "UI_ICONS":
        return get_ui_icons()
    if name in ("DEFAULT_TOKEN", "DEFAULT_USER_ID", "YANDEX_TOKEN", "YANDEX_UID"):
        defaults = _resolve_media_defaults()
        mapping = {
            "DEFAULT_TOKEN": "default_token",
            "DEFAULT_USER_ID": "default_user_id",
            "YANDEX_TOKEN": "yandex_token",
            "YANDEX_UID": "yandex_uid",
        }
        return defaults[mapping[name]]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


class MediaManager:
    _last_artist: str
    _last_duration: float
    _last_raw_position: float
    _resolved_title: str
    _resolved_artist: str
    _last_published_pos: float
    _last_published_time: float

    def __init__(
        self,
        token: Optional[str] = None,
        user_id: Optional[int] = None,
        on_status_change=None,
        yandex_token: Optional[str] = None,
        yandex_uid: Optional[int] = None,
    ):
        defaults = _resolve_media_defaults()
        self.token = token if token is not None else defaults["default_token"]
        try:
            self.user_id = int(user_id if user_id is not None else defaults["default_user_id"])
        except (TypeError, ValueError) as error:
            raise ValueError("Invalid TELEGRAM_USER_ID / telegram.user_id") from error
        self.on_status_change = on_status_change
        self.last_state: Dict[str, Any] = {}
        self._lock = threading.Lock()
        self._session_lock = threading.Lock()
        self._loop_lock = threading.Lock()
        self._async_poll_lock: Optional[asyncio.Lock] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._toggle_like_thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self._stopped = False

        self.yandex_token = yandex_token if yandex_token is not None else defaults["yandex_token"]
        try:
            self.yandex_uid = int(yandex_uid if yandex_uid is not None else defaults["yandex_uid"])
        except (TypeError, ValueError) as error:
            raise ValueError("Invalid YANDEX_MUSIC_UID / yandex_music.uid") from error
        self.liked_track_ids: set[str] = set()
        self._last_liked_fetch = 0.0
        self.current_track_id: Optional[str] = None
        self.current_cover_url: Optional[str] = None
        self.current_is_liked = False

        self._http_session = requests.Session()
        self._mount_phys_adapter(self._http_session)

        self._anchor_time = time.time()
        self._anchor_pos = 0.0
        self._last_title = ""
        self._last_artist = ""
        self._last_duration = 0.0
        self._last_playing = False
        self._last_raw_position = -1.0
        self._last_published_time = 0.0
        self._last_published_pos = 0.0
        self._resolve_cache: Dict[Any, Any] = {}
        self._session_manager = None

        threading.Thread(
            target=self._sync_likes_if_needed,
            kwargs={"force": True},
            name="media-likes-prewarm",
            daemon=True,
        ).start()

    def _ensure_guard_lock(self, attr_name: str) -> threading.Lock:
        lock = getattr(self, attr_name, None)
        if lock is not None:
            return lock
        with _MEDIA_LOCK_INIT_GUARD:
            lock = getattr(self, attr_name, None)
            if lock is None:
                lock = threading.Lock()
                setattr(self, attr_name, lock)
            return lock

    def _get_lock(self) -> threading.Lock:
        return self._ensure_guard_lock("_lock")

    def _get_session_lock(self) -> threading.Lock:
        return self._ensure_guard_lock("_session_lock")

    def _get_loop_lock(self) -> threading.Lock:
        return self._ensure_guard_lock("_loop_lock")

    @staticmethod
    def _mount_phys_adapter(session: requests.Session) -> None:
        mount_physical_lan_adapter(session)

    def _schedule_coro(self, coro) -> bool:
        with self._get_loop_lock():
            loop = self._loop
            if not loop or not loop.is_running():
                coro.close()
                return False
            try:
                asyncio.run_coroutine_threadsafe(coro, loop)
                return True
            except RuntimeError:
                coro.close()
                return False

    def _request_with_retry(self, method: str, url: str, **kwargs) -> requests.Response:
        session_lock = self._get_session_lock()
        with session_lock:
            if getattr(self, "_stopped", False):
                raise RuntimeError("MediaManager is stopped")
            session = self._http_session
            func = getattr(session, method.lower(), session.request)
        try:
            return func(url, **kwargs)
        except OSError as e:
            LOG.warning(
                "Yandex Music request failed with OSError (%s: %s). Recreating session with refreshed LAN binding...",
                type(e).__name__,
                e,
            )
            with session_lock:
                if getattr(self, "_stopped", False):
                    raise
                if self._http_session is session:
                    try:
                        session.close()
                    except Exception as close_exc:
                        LOG.debug("Session close error skipped: %s", close_exc)
                    recreated = requests.Session()
                    self._mount_phys_adapter(recreated)
                    self._http_session = recreated
                new_session = self._http_session
                func = getattr(new_session, method.lower(), new_session.request)
            return func(url, **kwargs)

    async def _get_manager(self):
        if self._session_manager is None:
            self._session_manager = await wmc.GlobalSystemMediaTransportControlsSessionManager.request_async()
        return self._session_manager

    def _get_yandex_headers(self) -> Dict[str, str]:
        return build_yandex_headers(self.yandex_token)

    def _sync_likes_if_needed(self, force: bool = False) -> None:
        if not getattr(self, "yandex_token", None) or not getattr(self, "yandex_uid", None):
            return
        now = time.time()
        lock = self._get_lock()
        with lock:
            last_fetch = getattr(self, "_last_liked_fetch", 0.0)
        if not force and now - last_fetch < 60.0:
            return
        try:
            new_liked = fetch_liked_track_ids(
                self._request_with_retry,
                self.yandex_uid,
                self._get_yandex_headers(),
            )
            if new_liked is not None:
                with lock:
                    self.liked_track_ids = new_liked
                    self._last_liked_fetch = now
                LOG.info("Synced %d liked tracks from Yandex Music", len(new_liked))
        except Exception as e:
            LOG.warning("Failed syncing Yandex Music likes: %s", e)

    def _resolve_track(self, title: str, artist: str, duration: float = 0.0) -> Tuple[str, str, Optional[str], bool, Optional[str]]:
        title = title or ""
        artist = artist or ""
        if not title and not artist:
            return title, artist, None, False, None

        cache_key = (title, artist, round(duration, 0))
        lock = self._get_lock()
        with lock:
            if hasattr(self, "_resolve_cache") and cache_key in self._resolve_cache:
                cached = self._resolve_cache[cache_key]
                tid = cached[2]
                is_liked = (str(tid) in self.liked_track_ids) if tid else cached[3]
                cover_url = cached[4] if len(cached) > 4 else None
                return cached[0], cached[1], tid, is_liked, cover_url

        self._sync_likes_if_needed()

        def snapshot_likes():
            with lock:
                return set(getattr(self, "liked_track_ids", ()))

        result = resolve_catalog_track(
            title, artist, duration,
            request=self._request_with_retry,
            get_headers=self._get_yandex_headers,
            snapshot_likes=snapshot_likes,
        )
        with lock:
            self._store_resolve_cache(cache_key, result)
        return result

    def _store_resolve_cache(self, cache_key: Tuple[str, str, float], res: Tuple[str, str, Optional[str], bool, Optional[str]]) -> None:
        """Store track resolution in cache with bounded FIFO eviction to prevent memory leaks."""
        if not hasattr(self, "_resolve_cache"):
            self._resolve_cache = {}
        if len(self._resolve_cache) >= MAX_RESOLVE_CACHE_SIZE and cache_key not in self._resolve_cache:
            try:
                del self._resolve_cache[next(iter(self._resolve_cache))]
            except (StopIteration, KeyError) as exc:
                LOG.debug("Cache eviction skipped: %s", exc)
        self._resolve_cache[cache_key] = res

    def _resolve_current_track_for_like(self) -> Tuple[Optional[str], bool, str, str, float, bool]:
        """Resolve track ID and metadata snapshot for toggling like."""
        lock = self._get_lock()
        with lock:
            track_id = self.current_track_id
            last_title = getattr(self, "_last_title", "")
            last_artist = getattr(self, "_last_artist", "")
            last_duration = getattr(self, "_last_duration", 0.0)
            is_liked = self.current_is_liked

        if not track_id and last_title:
            res_info = self._resolve_track(last_title, last_artist, last_duration)
            with lock:
                if (
                    getattr(self, "_last_title", ""),
                    getattr(self, "_last_artist", ""),
                    getattr(self, "_last_duration", 0.0),
                ) != (last_title, last_artist, last_duration):
                    return None, False, last_title, last_artist, last_duration, True
                self.current_track_id = res_info[2]
                self.current_is_liked = res_info[3]
                if len(res_info) > 4:
                    self.current_cover_url = res_info[4]
                track_id = self.current_track_id
                is_liked = self.current_is_liked

        return track_id, is_liked, last_title, last_artist, last_duration, False

    def _apply_like_state_update(
        self,
        track_id: str,
        new_liked_state: bool,
        last_title: str,
        last_artist: str,
        last_duration: float,
    ) -> Optional[Dict[str, Any]]:
        """Persist updated like state in memory caches under lock and return state copy if active."""
        with self._get_lock():
            if new_liked_state:
                self.liked_track_ids.add(str(track_id))
            else:
                self.liked_track_ids.discard(str(track_id))
            current_track_matches = (
                self.current_track_id == track_id
                and getattr(self, "_last_title", "") == last_title
                and getattr(self, "_last_artist", "") == last_artist
            )
            if current_track_matches:
                self.current_is_liked = new_liked_state

            if hasattr(self, "_resolve_cache") and last_title:
                cache_key = (last_title, last_artist, round(last_duration, 0))
                if cache_key in self._resolve_cache:
                    cached = self._resolve_cache[cache_key]
                    self._resolve_cache[cache_key] = (
                        cached[0],
                        cached[1],
                        cached[2],
                        new_liked_state,
                        cached[4] if len(cached) > 4 else None,
                    )
            last_st = getattr(self, "last_state", None)
            if isinstance(last_st, dict) and current_track_matches:
                updated_state = dict(last_st)
                updated_state["is_liked"] = new_liked_state
                self.last_state = updated_state
                return dict(updated_state)
        return None

    def _toggle_like(self) -> bool:
        if not getattr(self, "yandex_token", None) or not getattr(self, "yandex_uid", None):
            LOG.warning("Cannot toggle like: Yandex Music credentials are missing")
            return False

        track_id, is_liked, last_title, last_artist, last_duration, stale_race = (
            self._resolve_current_track_for_like()
        )
        if stale_race:
            return False
        if not track_id:
            LOG.warning("Cannot toggle like: track ID could not be resolved for '%s'", last_title)
            return False

        try:
            ok = post_track_like_toggle(
                self._request_with_retry,
                self.yandex_uid,
                self._get_yandex_headers(),
                track_id,
                is_liked,
            )
            if not ok:
                return False

            state_copy = self._apply_like_state_update(
                track_id, not is_liked, last_title, last_artist, last_duration,
            )
            if state_copy and getattr(self, "on_status_change", None):
                self.on_status_change(state_copy)
            return True
        except Exception as e:
            LOG.error("Failed toggling track like: %s", e)
            return False

    def _get_target_session(self, manager):
        try:
            sessions = manager.get_sessions()
            ignored_apps = {"ayugram", "telegram", "discord", "whatsapp", "viber", "skype"}

            for s in sessions:
                app_name = (s.source_app_user_model_id or "").lower()
                if any(m in app_name for m in ignored_apps):
                    continue
                if any(tag in app_name for tag in ("yandex", "яндекс", "music", "\ufffd")):
                    return s

            for s in sessions:
                app_name = (s.source_app_user_model_id or "").lower()
                if any(m in app_name for m in ignored_apps):
                    continue
                info = s.get_playback_info()
                if info and info.playback_status == 4:
                    return s

            curr = manager.get_current_session()
            if curr:
                app_name = (curr.source_app_user_model_id or "").lower()
                if not any(m in app_name for m in ignored_apps):
                    return curr
            return None
        except Exception as exc:
            LOG.debug("WinRT session enumeration failed: %s", exc)
            return None

    @staticmethod
    async def _read_session_snapshot(session: Any) -> Tuple[str, str, str, str, bool, str, float, float]:
        app_id = session.source_app_user_model_id or ""
        props = await session.try_get_media_properties_async()
        title = props.title if props else ""
        artist = props.artist if props else ""
        album = props.album_title if props else ""

        info = session.get_playback_info()
        status_code = info.playback_status if info else 0
        is_playing = status_code == 4
        status_str = "playing" if is_playing else ("paused" if status_code == 5 else "stopped")

        timeline = session.get_timeline_properties()
        position = round(timeline.position.total_seconds(), 1) if timeline and timeline.position else 0.0
        duration = round(timeline.end_time.total_seconds(), 1) if timeline and timeline.end_time else 0.0
        return app_id, title, artist, album, is_playing, status_str, position, duration

    async def _sync_track_metadata_and_clock(
        self,
        title: str,
        artist: str,
        duration: float,
        position: float,
        is_playing: bool,
    ) -> Tuple[str, str, float, Optional[str], bool]:
        now = time.time()
        with self._get_lock():
            prev_duration = float(getattr(self, "_last_duration", 0.0) or 0.0)
            duration_changed = duration > 0.0 and prev_duration > 0.0 and abs(duration - prev_duration) >= 3.0
            track_changed = (
                title != self._last_title
                or artist != getattr(self, "_last_artist", "")
                or duration_changed
            )

        if track_changed:
            resolved_title, resolved_artist, tid, is_liked, cover_url = await asyncio.to_thread(
                self._resolve_track, title, artist, duration
            )
            with self._get_lock():
                self._last_title = title
                self._last_artist = artist
                self._last_duration = duration
                self._anchor_time = time.time()
                self._anchor_pos = position
                self._last_playing = is_playing
                self._last_raw_position = position
                self.current_track_id = tid
                self.current_is_liked = is_liked
                self.current_cover_url = cover_url
                if resolved_title and ("\ufffd" not in resolved_title or "\ufffd" in title):
                    title = resolved_title
                if resolved_artist and ("\ufffd" not in resolved_artist or "\ufffd" in artist):
                    artist = resolved_artist
                self._resolved_title = title
                self._resolved_artist = artist
            now = time.time()
        else:
            with self._get_lock():
                title = getattr(self, "_resolved_title", title)
                artist = getattr(self, "_resolved_artist", artist)
                if getattr(self, "current_track_id", None):
                    self.current_is_liked = str(self.current_track_id) in self.liked_track_ids
                if is_playing != self._last_playing or position != getattr(self, "_last_raw_position", -1.0):
                    self._last_playing = is_playing
                    self._last_raw_position = position
                    self._anchor_time = now
                    self._anchor_pos = position

        with self._get_lock():
            if is_playing:
                calculated_pos = self._anchor_pos + (now - self._anchor_time)
                if duration > 0:
                    calculated_pos = min(duration, max(0.0, calculated_pos))
            else:
                calculated_pos = position
                self._anchor_time = now
                self._anchor_pos = position
            cover_snapshot = getattr(self, "current_cover_url", None)
            liked_snapshot = bool(self.current_is_liked)
        return title, artist, calculated_pos, cover_snapshot, liked_snapshot

    async def get_current_state(self) -> Dict[str, Any]:
        try:
            manager = await self._get_manager()
            session = self._get_target_session(manager)
            if not session:
                return {"active": False, "updated_at": time.time()}

            app_id, title, artist, album, is_playing, status_str, position, duration = (
                await self._read_session_snapshot(session)
            )
            title, artist, calculated_pos, cover_snapshot, liked_snapshot = (
                await self._sync_track_metadata_and_clock(title, artist, duration, position, is_playing)
            )
            return {
                "active": True,
                "app": app_id,
                "title": title,
                "artist": artist,
                "album": album,
                "is_playing": is_playing,
                "status": status_str,
                "position": round(calculated_pos, 1),
                "duration": duration,
                "cover_url": cover_snapshot,
                "emoji_ids": [],
                "artist_avatar_id": None,
                "is_liked": liked_snapshot,
                "ui_icons": get_ui_icons(),
                "updated_at": time.time(),
            }
        except Exception as e:
            LOG.exception("Error getting current media state: %s", e)
            self._session_manager = None
            return {"active": False, "error": str(e), "updated_at": time.time()}

    async def _execute_control_async(self, action: str, **kwargs) -> bool:
        try:
            if action == "toggle_like":
                return await asyncio.to_thread(self._toggle_like)
            manager = await self._get_manager()
            session = self._get_target_session(manager)
            return await execute_session_command(action, session, **kwargs)
        except Exception as e:
            LOG.exception("Error executing media control %s: %s", action, e)
            return False

    def execute_command(self, action: str, **kwargs) -> bool:
        if action == "toggle_like":
            async def _run_like():
                try:
                    await asyncio.to_thread(self._toggle_like)
                except Exception as e:
                    LOG.error("Toggle like failed: %s", e)
                finally:
                    self.trigger_poll()

            if self._schedule_coro(_run_like()):
                return True
            t = threading.Thread(target=self._toggle_like, daemon=True)
            self._toggle_like_thread = t
            t.start()
            return True

        async def _run_command():
            try:
                await self._execute_control_async(action, **kwargs)
            except Exception as e:
                LOG.error("Control execution failed: %s", e)
            finally:
                self.trigger_poll()
                if action in ("next", "prev", "wave"):
                    with self._get_loop_lock():
                        loop = self._loop
                        if loop and loop.is_running():
                            loop.call_later(0.35, self.trigger_poll)
                            loop.call_later(0.8, self.trigger_poll)

        return self._schedule_coro(_run_command())

    def _get_async_poll_lock(self) -> asyncio.Lock:
        lock = getattr(self, "_async_poll_lock", None)
        if lock is None:
            lock = asyncio.Lock()
            self._async_poll_lock = lock
        return lock

    def trigger_poll(self) -> None:
        self._schedule_coro(self._poll_step(force=True))

    def publish_cached_state(self) -> None:
        """Re-publish the latest cached playback snapshot (e.g. after MQTT reconnect)."""
        cb = getattr(self, "on_status_change", None)
        if not cb:
            return
        with self._get_lock():
            snapshot = dict(self.last_state) if getattr(self, "last_state", None) else None
        if snapshot:
            cb(snapshot)

    @staticmethod
    def _state_changed(prev: Dict[str, Any], cur: Dict[str, Any], now: float, last_pub: float) -> bool:
        if not prev:
            return True
        if any(prev.get(k) != cur.get(k) for k in ("title", "artist", "is_playing", "active", "is_liked", "cover_url")):
            return True
        return bool(cur.get("is_playing") and (now - last_pub >= 5.0))

    async def _poll_step(self, force: bool = False) -> None:
        poll_lock = self._get_async_poll_lock()
        if poll_lock.locked():
            return
        async with poll_lock:
            state = await self.get_current_state()
            now = time.time()
            with self._get_lock():
                changed = force or self._state_changed(
                    self.last_state, state, now, getattr(self, "_last_published_time", 0.0)
                )
                if changed:
                    self._last_published_pos = state.get("position", 0.0)
                    self._last_published_time = now
                    self.last_state = dict(state)

            if changed and self.on_status_change:
                try:
                    await asyncio.to_thread(self.on_status_change, dict(state))
                except Exception as e:
                    LOG.error("Error in on_status_change callback: %s", e)

    async def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await self._poll_step(force=False)
            except Exception as e:
                LOG.exception("Error in media manager poll step: %s", e)

            with self._get_lock():
                last_st = dict(self.last_state) if self.last_state else {}
            sleep_ticks = 35 if last_st.get("is_playing") else (40 if last_st.get("active") else 50)
            for _ in range(sleep_ticks):
                if self._stop_event.is_set():
                    break
                await asyncio.sleep(0.1)

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._stopped = False

        def _target():
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            with self._get_loop_lock():
                self._loop = loop
            try:
                loop.run_until_complete(self._run_loop())
            finally:
                with self._get_loop_lock():
                    self._loop = None
                    try:
                        loop.close()
                    except Exception as exc:
                        LOG.debug("Event loop close failed: %s", exc)
                self._async_poll_lock = None
                self._session_manager = None

        thread = threading.Thread(target=_target, name="media-manager-winrt", daemon=True)
        self._thread = thread
        thread.start()
        LOG.info("MediaManager started in background WinRT thread.")

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        like_thread = getattr(self, "_toggle_like_thread", None)
        if like_thread is not None and like_thread.is_alive():
            like_thread.join(timeout=2.0)
        with self._get_session_lock():
            self._stopped = True
            if hasattr(self, "_http_session") and self._http_session:
                try:
                    self._http_session.close()
                except Exception as exc:
                    LOG.debug("HTTP session close failed: %s", exc)
        LOG.info("MediaManager stopped.")
