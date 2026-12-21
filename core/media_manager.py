#!/usr/bin/env python3
"""Windows Media Manager for PCControlAgent using WinRT GSMTC.
Provides media telemetry (track, artist, album, duration, position, cover URL)
and hardware playback control (play, pause, next, prev, seek).
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from pathlib import Path
from typing import Any

import requests
import winrt.windows.media.control as wmc

from core.media_commands import execute_session_command
from core.media_defaults import get_ui_icons, resolve_media_defaults
from core.media_yandex import (
    MAX_RESOLVE_CACHE_SIZE,
    ResolvedTrack,
    request_with_session_retry,
    resolve_with_cache,
    store_resolve_cache,
    sync_likes_if_needed,
    toggle_like,
)
from core.yandex_music_client import (
    build_yandex_headers,
    mount_physical_lan_adapter,
)

LOG = logging.getLogger("media_manager")

_parent = Path(__file__).resolve().parent
BASE_DIR = _parent.parent if _parent.name == "core" else _parent
CONFIG_PATH = BASE_DIR / "config.json"


def _resolve_defaults() -> dict[str, Any]:
    overrides: dict[str, Any] = {
        k: globals()[k] for k in ("DEFAULT_TOKEN", "DEFAULT_USER_ID", "YANDEX_TOKEN", "YANDEX_UID") if k in globals()
    }
    return resolve_media_defaults(CONFIG_PATH, overrides=overrides)


def __getattr__(name: str) -> Any:
    mapping = {
        "DEFAULT_TOKEN": "default_token",
        "DEFAULT_USER_ID": "default_user_id",
        "YANDEX_TOKEN": "yandex_token",
        "YANDEX_UID": "yandex_uid",
    }
    if name in mapping:
        return _resolve_defaults()[mapping[name]]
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
        token: str | None = None,
        user_id: int | None = None,
        on_status_change: Any = None,
        yandex_token: str | None = None,
        yandex_uid: int | None = None,
    ) -> None:
        defaults = _resolve_defaults()
        self.token = token if token is not None else defaults["default_token"]
        try:
            self.user_id = int(user_id if user_id is not None else defaults["default_user_id"])
        except (TypeError, ValueError) as error:
            raise ValueError("Invalid TELEGRAM_USER_ID / telegram.user_id") from error
        self.on_status_change = on_status_change
        self.last_state: dict[str, Any] = {}
        self._lock = threading.Lock()
        self._session_lock = threading.Lock()
        self._loop_lock = threading.Lock()
        self._async_poll_lock: asyncio.Lock | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._toggle_like_thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._stopped = False

        self.yandex_token = yandex_token if yandex_token is not None else defaults["yandex_token"]
        try:
            self.yandex_uid = int(yandex_uid if yandex_uid is not None else defaults["yandex_uid"])
        except (TypeError, ValueError) as error:
            raise ValueError("Invalid YANDEX_MUSIC_UID / yandex_music.uid") from error
        self.liked_track_ids: set[str] = set()
        self._last_liked_fetch = 0.0
        self.current_track_id: str | None = None
        self.current_cover_url: str | None = None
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
        self._resolve_cache: dict[Any, Any] = {}
        self._session_manager: Any = None

        threading.Thread(
            target=self._sync_likes_if_needed,
            kwargs={"force": True},
            name="media-likes-prewarm",
            daemon=True,
        ).start()

    @staticmethod
    def _mount_phys_adapter(session: requests.Session) -> None:
        mount_physical_lan_adapter(session)

    def _schedule_coro(self, coro: Any) -> bool:
        with self._loop_lock:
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

    def _request_with_retry(self, method: str, url: str, **kwargs: Any) -> requests.Response:
        return request_with_session_retry(
            self,
            method,
            url,
            session_factory=requests.Session,
            mount_adapter=self._mount_phys_adapter,
            **kwargs,
        )

    async def _get_manager(self) -> Any:
        if self._session_manager is None:
            self._session_manager = await wmc.GlobalSystemMediaTransportControlsSessionManager.request_async()
        return self._session_manager

    def _get_yandex_headers(self) -> dict[str, str]:
        return build_yandex_headers(self.yandex_token)

    def _sync_likes_if_needed(self, force: bool = False) -> None:
        sync_likes_if_needed(self, force=force)

    def _resolve_track(self, title: str, artist: str, duration: float = 0.0) -> ResolvedTrack:
        return resolve_with_cache(
            title,
            artist,
            duration,
            lock=self._lock,
            get_cache=lambda: self._resolve_cache,
            get_likes=lambda: self.liked_track_ids,
            sync_likes=self._sync_likes_if_needed,
            request=self._request_with_retry,
            get_headers=self._get_yandex_headers,
        )

    def _store_resolve_cache(self, cache_key: tuple[str, str, float], res: ResolvedTrack) -> None:
        store_resolve_cache(self._resolve_cache, cache_key, res, max_size=MAX_RESOLVE_CACHE_SIZE)

    def _toggle_like(self) -> bool:
        return toggle_like(self)

    def _get_target_session(self, manager: Any) -> Any:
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
            if curr and not any(m in (curr.source_app_user_model_id or "").lower() for m in ignored_apps):
                return curr
            return None
        except Exception as exc:
            LOG.debug("WinRT session enumeration failed: %s", exc)
            return None

    @staticmethod
    async def _read_session_snapshot(session: Any) -> tuple[str, str, str, str, bool, str, float, float]:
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
        self, title: str, artist: str, duration: float, position: float, is_playing: bool,
    ) -> tuple[str, str, float, str | None, bool]:
        now = time.time()
        with self._lock:
            prev_duration = float(self._last_duration or 0.0)
            duration_changed = duration > 0.0 and prev_duration > 0.0 and abs(duration - prev_duration) >= 3.0
            track_changed = title != self._last_title or artist != self._last_artist or duration_changed

        if track_changed:
            resolved_title, resolved_artist, tid, is_liked, cover_url = await asyncio.to_thread(
                self._resolve_track, title, artist, duration
            )
            with self._lock:
                self._last_title, self._last_artist, self._last_duration = title, artist, duration
                self._anchor_time, self._anchor_pos = time.time(), position
                self._last_playing, self._last_raw_position = is_playing, position
                self.current_track_id, self.current_is_liked, self.current_cover_url = tid, is_liked, cover_url
                if resolved_title and ("\ufffd" not in resolved_title or "\ufffd" in title):
                    title = resolved_title
                if resolved_artist and ("\ufffd" not in resolved_artist or "\ufffd" in artist):
                    artist = resolved_artist
                self._resolved_title, self._resolved_artist = title, artist
            now = time.time()
        else:
            with self._lock:
                title = getattr(self, "_resolved_title", title)
                artist = getattr(self, "_resolved_artist", artist)
                if self.current_track_id:
                    self.current_is_liked = str(self.current_track_id) in self.liked_track_ids
                if is_playing != self._last_playing or position != self._last_raw_position:
                    self._last_playing, self._last_raw_position = is_playing, position
                    self._anchor_time, self._anchor_pos = now, position

        with self._lock:
            if is_playing:
                calculated_pos = self._anchor_pos + (now - self._anchor_time)
                if duration > 0:
                    calculated_pos = min(duration, max(0.0, calculated_pos))
            else:
                calculated_pos = position
                self._anchor_time, self._anchor_pos = now, position
            return title, artist, calculated_pos, self.current_cover_url, bool(self.current_is_liked)

    async def get_current_state(self) -> dict[str, Any]:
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

    async def _execute_control_async(self, action: str, **kwargs: Any) -> bool:
        try:
            if action == "toggle_like":
                return await asyncio.to_thread(self._toggle_like)
            manager = await self._get_manager()
            return await execute_session_command(action, self._get_target_session(manager), **kwargs)
        except Exception as e:
            LOG.exception("Error executing media control %s: %s", action, e)
            return False

    def execute_command(self, action: str, **kwargs: Any) -> bool:
        if action == "toggle_like":
            async def _run_like() -> None:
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

        async def _run_command() -> None:
            try:
                await self._execute_control_async(action, **kwargs)
            except Exception as e:
                LOG.error("Control execution failed: %s", e)
            finally:
                self.trigger_poll()
                if action in ("next", "prev", "wave"):
                    with self._loop_lock:
                        loop = self._loop
                        if loop and loop.is_running():
                            loop.call_later(0.35, self.trigger_poll)
                            loop.call_later(0.8, self.trigger_poll)

        return self._schedule_coro(_run_command())

    def _get_async_poll_lock(self) -> asyncio.Lock:
        if self._async_poll_lock is None:
            self._async_poll_lock = asyncio.Lock()
        return self._async_poll_lock

    def trigger_poll(self) -> None:
        self._schedule_coro(self._poll_step(force=True))

    def publish_cached_state(self) -> None:
        """Re-publish the latest cached playback snapshot (e.g. after MQTT reconnect)."""
        if not self.on_status_change:
            return
        with self._lock:
            snapshot = dict(self.last_state) if self.last_state else None
        if snapshot:
            self.on_status_change(snapshot)

    @staticmethod
    def _state_changed(prev: dict[str, Any], cur: dict[str, Any], now: float, last_pub: float) -> bool:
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
            with self._lock:
                changed = force or self._state_changed(self.last_state, state, now, self._last_published_time)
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
            with self._lock:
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

        def _target() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            with self._loop_lock:
                self._loop = loop
            try:
                loop.run_until_complete(self._run_loop())
            finally:
                with self._loop_lock:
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
        if self._toggle_like_thread is not None and self._toggle_like_thread.is_alive():
            self._toggle_like_thread.join(timeout=2.0)
        with self._session_lock:
            self._stopped = True
            if self._http_session:
                try:
                    self._http_session.close()
                except Exception as exc:
                    LOG.debug("HTTP session close failed: %s", exc)
        LOG.info("MediaManager stopped.")
