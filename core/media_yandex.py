"""Bounded resolve cache, HTTP retry, and Yandex Music like/state helpers for MediaManager."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Any, cast

import requests

from core.media_catalog import resolve_catalog_track
from core.yandex_music_client import (
    fetch_liked_track_ids,
    post_track_like_toggle,
)

LOG = logging.getLogger("media_manager")

MAX_RESOLVE_CACHE_SIZE = 500
ResolvedTrack = tuple[str, str, str | None, bool, str | None]


def store_resolve_cache(
    cache: dict[Any, Any],
    cache_key: tuple[str, str, float],
    res: ResolvedTrack,
    *,
    max_size: int = MAX_RESOLVE_CACHE_SIZE,
) -> None:
    """Insert resolved track metadata using bounded FIFO eviction."""
    if len(cache) >= max_size and cache_key not in cache:
        try:
            del cache[next(iter(cache))]
        except (StopIteration, KeyError) as exc:
            LOG.debug("Cache eviction skipped: %s", exc)
    cache[cache_key] = res


def patch_cached_like_state(
    cache: dict[Any, Any],
    last_title: str,
    last_artist: str,
    last_duration: float,
    new_liked_state: bool,
) -> None:
    """Update cached like flag in-place when the current track is present."""
    if not last_title:
        return
    cache_key = (last_title, last_artist, round(last_duration, 0))
    if cache_key in cache:
        cached = cache[cache_key]
        cache[cache_key] = (
            cached[0],
            cached[1],
            cached[2],
            new_liked_state,
            cached[4] if len(cached) > 4 else None,
        )


def lookup_cached_track(
    cache: dict[Any, Any],
    cache_key: tuple[str, str, float],
    liked_track_ids: set[str],
) -> ResolvedTrack | None:
    """Return cached resolution with live liked_track_ids override if present."""
    if cache_key not in cache:
        return None
    cached = cache[cache_key]
    tid = cached[2]
    is_liked = (str(tid) in liked_track_ids) if tid else cached[3]
    cover_url = cached[4] if len(cached) > 4 else None
    return cached[0], cached[1], tid, is_liked, cover_url


def resolve_with_cache(
    title: str,
    artist: str,
    duration: float,
    *,
    lock: Any,
    get_cache: Callable[[], dict[Any, Any]],
    get_likes: Callable[[], set[str]],
    sync_likes: Callable[[], None],
    request: Callable[..., Any],
    get_headers: Callable[[], dict[str, str]],
) -> ResolvedTrack:
    """Resolve track metadata via cache or Yandex Music catalog."""
    title = title or ""
    artist = artist or ""
    if not title and not artist:
        return title, artist, None, False, None

    cache_key = (title, artist, round(duration, 0))
    with lock:
        cached = lookup_cached_track(get_cache(), cache_key, get_likes())
        if cached is not None:
            return cached

    sync_likes()

    def snapshot_likes() -> set[str]:
        with lock:
            return set(get_likes())

    result = resolve_catalog_track(
        title,
        artist,
        duration,
        request=request,
        get_headers=get_headers,
        snapshot_likes=snapshot_likes,
    )
    with lock:
        store_resolve_cache(get_cache(), cache_key, result)
    return result


def _dispatch_session_call(session: requests.Session, method: str, url: str, **kwargs: Any) -> requests.Response:
    func = getattr(session, method.lower(), None)
    if callable(func) and func is not session.request:
        return cast(requests.Response, func(url, **kwargs))
    return session.request(method, url, **kwargs)


def request_with_session_retry(
    owner: Any,
    method: str,
    url: str,
    *,
    session_factory: Callable[[], requests.Session],
    mount_adapter: Callable[[requests.Session], None],
    **kwargs: Any,
) -> requests.Response:
    """Execute HTTP request on owner's session, recreating it once on OSError."""
    with owner._session_lock:
        if owner._stopped:
            raise RuntimeError("MediaManager is stopped")
        session: requests.Session = owner._http_session
    try:
        return _dispatch_session_call(session, method, url, **kwargs)
    except OSError as e:
        LOG.warning(
            "Yandex Music request failed with OSError (%s: %s). Recreating session with refreshed LAN binding...",
            type(e).__name__,
            e,
        )
        with owner._session_lock:
            if owner._stopped:
                raise
            if owner._http_session is session:
                try:
                    session.close()
                except Exception as close_exc:
                    LOG.debug("Session close error skipped: %s", close_exc)
                recreated = session_factory()
                mount_adapter(recreated)
                owner._http_session = recreated
            new_session: requests.Session = owner._http_session
        return _dispatch_session_call(new_session, method, url, **kwargs)


def sync_likes_if_needed(owner: Any, *, force: bool = False) -> None:
    """Refresh liked Yandex Music track IDs at most once per minute unless forced."""
    if not owner.yandex_token or not owner.yandex_uid:
        return
    now = time.time()
    with owner._lock:
        last_fetch = owner._last_liked_fetch
    if not force and now - last_fetch < 60.0:
        return
    try:
        new_liked = fetch_liked_track_ids(
            owner._request_with_retry,
            owner.yandex_uid,
            owner._get_yandex_headers(),
        )
        if new_liked is not None:
            with owner._lock:
                owner.liked_track_ids = new_liked
                owner._last_liked_fetch = now
            LOG.info("Synced %d liked tracks from Yandex Music", len(new_liked))
    except Exception as e:
        LOG.warning("Failed syncing Yandex Music likes: %s", e)


def _resolve_current_track_for_like(owner: Any) -> tuple[str | None, bool, str, str, float, bool]:
    with owner._lock:
        track_id = owner.current_track_id
        last_title = owner._last_title
        last_artist = owner._last_artist
        last_duration = owner._last_duration
        is_liked = owner.current_is_liked

    if not track_id and last_title:
        res_info = owner._resolve_track(last_title, last_artist, last_duration)
        with owner._lock:
            if (owner._last_title, owner._last_artist, owner._last_duration) != (last_title, last_artist, last_duration):
                return None, False, last_title, last_artist, last_duration, True
            owner.current_track_id = res_info[2]
            owner.current_is_liked = res_info[3]
            if len(res_info) > 4:
                owner.current_cover_url = res_info[4]
            track_id = owner.current_track_id
            is_liked = owner.current_is_liked

    return track_id, is_liked, last_title, last_artist, last_duration, False


def _apply_like_state_update(
    owner: Any,
    track_id: str,
    new_liked_state: bool,
    last_title: str,
    last_artist: str,
    last_duration: float,
) -> dict[str, Any] | None:
    with owner._lock:
        if new_liked_state:
            owner.liked_track_ids.add(str(track_id))
        else:
            owner.liked_track_ids.discard(str(track_id))
        current_track_matches = (
            owner.current_track_id == track_id
            and owner._last_title == last_title
            and owner._last_artist == last_artist
        )
        if current_track_matches:
            owner.current_is_liked = new_liked_state
        patch_cached_like_state(owner._resolve_cache, last_title, last_artist, last_duration, new_liked_state)
        if isinstance(owner.last_state, dict) and current_track_matches:
            updated_state = dict(owner.last_state)
            updated_state["is_liked"] = new_liked_state
            owner.last_state = updated_state
            return dict(updated_state)
    return None


def toggle_like(owner: Any) -> bool:
    """Toggle like state for the active track in Yandex Music and local caches."""
    if not owner.yandex_token or not owner.yandex_uid:
        LOG.warning("Cannot toggle like: Yandex Music credentials are missing")
        return False

    track_id, is_liked, last_title, last_artist, last_duration, stale_race = _resolve_current_track_for_like(owner)
    if stale_race:
        return False
    if not track_id:
        LOG.warning("Cannot toggle like: track ID could not be resolved for '%s'", last_title)
        return False

    try:
        if not post_track_like_toggle(
            owner._request_with_retry, owner.yandex_uid, owner._get_yandex_headers(), track_id, is_liked
        ):
            return False
        state_copy = _apply_like_state_update(owner, track_id, not is_liked, last_title, last_artist, last_duration)
        if state_copy and owner.on_status_change:
            owner.on_status_change(state_copy)
        return True
    except Exception as e:
        LOG.error("Failed toggling track like: %s", e)
        return False
