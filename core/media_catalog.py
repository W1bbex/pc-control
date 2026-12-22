"""Resolve catalog metadata and cover URLs for a Windows media session."""

from __future__ import annotations

import logging
from collections.abc import Callable, Collection
from typing import Any
from urllib.parse import quote

LOG = logging.getLogger("media_manager")


def _strip_replacement_char(value: str) -> str:
    return "".join(c for c in value if c != "\ufffd" and ord(c) != 0xFFFD)


def _build_search_queries(title: str, artist: str) -> tuple[str, str, list[str]]:
    clean_title = _strip_replacement_char(title).strip(" ()[]-–_")
    clean_artist = _strip_replacement_char(artist).strip()
    queries: list[str] = []
    if clean_title and clean_artist:
        queries.append(f"{clean_title} {clean_artist}")
    if clean_title:
        queries.append(clean_title)
    if clean_artist:
        queries.append(clean_artist)
    return clean_title, clean_artist, queries


def _fetch_search_tracks(queries: list[str], *, request: Callable[..., Any], get_headers: Callable[[], dict[str, str]]) -> list[dict[str, Any]]:
    for query in queries:
        try:
            resp = request(
                "GET",
                f"https://api.music.yandex.net/search?text={quote(query)}&type=all&page=0",
                headers=get_headers(),
                timeout=3,
            )
            status = getattr(resp, "status_code", None)
            if isinstance(status, int) and status >= 400:
                LOG.warning("Yandex search query '%s' returned HTTP %s", query, status)
                continue
            payload = resp.json()
            raw_res = payload.get("result") if isinstance(payload, dict) else None
            res = raw_res if isinstance(raw_res, dict) else (payload if isinstance(payload, dict) else {})
            raw_tracks = res.get("tracks")
            tracks_data = raw_tracks if isinstance(raw_tracks, dict) else {}
            found = tracks_data.get("results") or tracks_data.get("items") or []
            if found:
                return [item for item in found if isinstance(item, dict)]
        except Exception as exc:
            LOG.warning("Yandex search query '%s' failed: %s", query, exc)
    return []


def _extract_track_ids(track: dict[str, Any]) -> tuple[str | None, str | None]:
    raw_tid = track.get("id")
    raw_real_id = track.get("realId")
    tid = str(raw_tid) if raw_tid is not None else None
    real_id = str(raw_real_id) if raw_real_id is not None else None
    return tid, real_id


def _is_track_liked(track: dict[str, Any], liked_ids: Collection[str]) -> bool:
    tid, real_id = _extract_track_ids(track)
    return bool((tid and tid in liked_ids) or (real_id and real_id in liked_ids))


def _track_matches(track: dict[str, Any], clean_title: str, clean_artist: str) -> tuple[bool, bool]:
    t_title = (track.get("title") or "").lower()
    t_artists = [(a.get("name") or "").lower() for a in (track.get("artists") or []) if isinstance(a, dict)]
    title_low = clean_title.lower()
    artist_low = clean_artist.lower()
    t_matched = bool(clean_title and (title_low in t_title or t_title in title_low))
    a_matched = bool(clean_artist and any(artist_low in a or a in artist_low for a in t_artists))
    return t_matched, a_matched


def _select_best_track(tracks: list[dict[str, Any]], clean_title: str, clean_artist: str, duration: float, liked_ids: Collection[str]) -> tuple[dict[str, Any] | None, float, bool, bool]:
    best_track = None
    best_score = 9999.0
    best_diff = 9999.0
    best_title_matched = False
    best_artist_matched = False

    for track in tracks:
        t_matched, a_matched = _track_matches(track, clean_title, clean_artist)
        # Strictly require title match when clean_title is present so an artist/like alone never picks a wrong song.
        if clean_title and not t_matched:
            continue

        t_dur = (track.get("durationMs") or 0) / 1000.0
        diff = abs(t_dur - duration) if duration > 0 else 0.0
        bonus = (15.0 if t_matched else 0.0) + (15.0 if a_matched else 0.0) + (5.0 if _is_track_liked(track, liked_ids) else 0.0)
        score = diff - bonus
        if score < best_score:
            best_score = score
            best_diff = diff
            best_track = track
            best_title_matched = t_matched
            best_artist_matched = a_matched

    return best_track, best_diff, best_title_matched, best_artist_matched


def _is_good_catalog_match(
    clean_title: str,
    duration: float,
    best_diff: float,
    title_matched: bool,
    artist_matched: bool,
) -> bool:
    if clean_title and not title_matched:
        return False
    if best_diff < 5.0 and (title_matched or artist_matched):
        return True
    if title_matched and artist_matched and best_diff < 60.0:
        return True
    if title_matched and best_diff < 15.0:
        return True
    return bool((title_matched or not clean_title) and not duration)


def _format_resolved_track(best_track: dict[str, Any], title: str, artist: str, liked_ids: Collection[str], best_diff: float) -> tuple[str, str, str | None, bool, str | None]:
    real_title = best_track.get("title") or title
    version = best_track.get("version")
    if version and version not in real_title:
        real_title = f"{real_title} ({version})"
    artists_list = [a for a in (best_track.get("artists") or []) if isinstance(a, dict)]
    real_artist = ", ".join((a.get("name") or "") for a in artists_list if a.get("name")) if artists_list else artist
    tid, real_id = _extract_track_ids(best_track)
    is_liked = bool((tid and tid in liked_ids) or (real_id and real_id in liked_ids))
    cover_uri = best_track.get("coverUri")
    cover_url = ("https://" + cover_uri.replace("%%", "400x400")) if cover_uri else None
    LOG.info(
        "Track '%s' by '%s' resolved to ID %s ('%s' by '%s', liked=%s, diff=%.2fs, cover=%s)",
        title, artist, tid, real_title, real_artist, is_liked, best_diff, cover_url,
    )
    return real_title, real_artist, tid, is_liked, cover_url


def resolve_catalog_track(title: str, artist: str, duration: float, *, request: Callable[..., Any], get_headers: Callable[[], dict[str, str]], snapshot_likes: Callable[[], Collection[str]]) -> tuple[str, str, str | None, bool, str | None]:
    clean_title, clean_artist, queries_to_try = _build_search_queries(title, artist)
    tracks = _fetch_search_tracks(queries_to_try, request=request, get_headers=get_headers)
    liked_ids = snapshot_likes()
    best_track, best_diff, title_matched, artist_matched = _select_best_track(
        tracks, clean_title, clean_artist, duration, liked_ids
    )
    if best_track and _is_good_catalog_match(clean_title, duration, best_diff, title_matched, artist_matched):
        return _format_resolved_track(best_track, title, artist, liked_ids, best_diff)
    return title, artist, None, False, None
