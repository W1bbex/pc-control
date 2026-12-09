"""Resolve catalog metadata and cover URLs for a Windows media session."""

import logging

import requests

LOG = logging.getLogger("media_manager")


def resolve_catalog_track(title, artist, duration, *, request, get_headers, snapshot_likes):
    clean_title = "".join(c for c in title if c != "\ufffd" and ord(c) != 0xFFFD).strip(" ()[]-–_")
    clean_artist = "".join(c for c in artist if c != "\ufffd" and ord(c) != 0xFFFD).strip()

    queries_to_try = []
    if clean_title and clean_artist:
        queries_to_try.append(f"{clean_title} {clean_artist}")
    if clean_title:
        queries_to_try.append(clean_title)
    if clean_artist:
        queries_to_try.append(clean_artist)

    tracks = []
    for q in queries_to_try:
        try:
            resp = request(
                "GET",
                f"https://api.music.yandex.net/search?text={requests.utils.quote(q)}&type=all&page=0",
                headers=get_headers(),
                timeout=3,
            )
            status = getattr(resp, "status_code", None)
            if isinstance(status, int) and status >= 400:
                LOG.warning("Yandex search query '%s' returned HTTP %s", q, status)
                continue
            r = resp.json()
            raw_res = r.get("result") if isinstance(r, dict) else None
            res = raw_res if isinstance(raw_res, dict) else (r if isinstance(r, dict) else {})
            raw_tracks = res.get("tracks")
            tracks_data = raw_tracks if isinstance(raw_tracks, dict) else {}
            found = tracks_data.get("results") or tracks_data.get("items") or []
            if found:
                tracks.extend(found)
                break
        except Exception as e:
            LOG.warning("Yandex search query '%s' failed: %s", q, e)

    liked_ids = snapshot_likes()

    best_track = None
    best_score = 9999.0
    best_diff = 9999.0
    for t in tracks:
        if not isinstance(t, dict):
            continue
        t_dur = (t.get("durationMs") or 0) / 1000.0
        diff = abs(t_dur - duration) if duration > 0 else 0.0
        t_title = (t.get("title") or "").lower()
        t_artists = [(a.get("name") or "").lower() for a in (t.get("artists") or []) if isinstance(a, dict)]
        t_matched = bool(clean_title and (clean_title.lower() in t_title or t_title in clean_title.lower()))
        a_matched = bool(clean_artist and any(clean_artist.lower() in a or a in clean_artist.lower() for a in t_artists))

        # Strictly require title match if clean_title is present!
        # Never match another song just because the artist or likes match!
        if clean_title and not t_matched:
            continue

        raw_t_id = t.get("id")
        raw_t_real_id = t.get("realId")
        t_id = str(raw_t_id) if raw_t_id is not None else None
        t_real_id = str(raw_t_real_id) if raw_t_real_id is not None else None
        t_liked = bool((t_id and t_id in liked_ids) or (t_real_id and t_real_id in liked_ids))

        bonus = 0.0
        if t_matched:
            bonus += 15.0
        if a_matched:
            bonus += 15.0
        if t_liked:
            bonus += 5.0

        score = diff - bonus
        if score < best_score:
            best_score = score
            best_diff = diff
            best_track = t

    is_good_match = False
    if best_track:
        artist_matched = any(
            clean_artist.lower() in (a.get("name") or "").lower() or (a.get("name") or "").lower() in clean_artist.lower()
            for a in (best_track.get("artists") or []) if isinstance(a, dict)
        ) if (best_track and clean_artist) else False
        best_t_title = (best_track.get("title") or "").lower()
        title_matched = bool(clean_title and (clean_title.lower() in best_t_title or best_t_title in clean_title.lower())) if (best_track and clean_title) else False

        # Title match is strictly required if clean_title is present
        if clean_title and not title_matched:
            is_good_match = False
        elif best_diff < 5.0 and (title_matched or artist_matched):
            is_good_match = True
        elif title_matched and artist_matched and best_diff < 60.0:
            is_good_match = True
        elif title_matched and best_diff < 15.0:
            is_good_match = True
        elif (title_matched or not clean_title) and not duration:
            is_good_match = True

    if best_track and is_good_match:
        real_title = best_track.get("title") or title
        version = best_track.get("version")
        if version and version not in real_title:
            real_title = f"{real_title} ({version})"
        artists_list = [a for a in (best_track.get("artists") or []) if isinstance(a, dict)]
        real_artist = ", ".join((a.get("name") or "") for a in artists_list if a.get("name")) if artists_list else artist
        raw_tid = best_track.get("id")
        raw_real_id = best_track.get("realId")
        tid = str(raw_tid) if raw_tid is not None else None
        real_id = str(raw_real_id) if raw_real_id is not None else None

        # Check if this ID, realId, or ANY matching version in search is in likes
        is_liked = bool((tid and tid in liked_ids) or (real_id and real_id in liked_ids))
        if not is_liked:
            for cand in tracks:
                if not isinstance(cand, dict):
                    continue
                c_title = (cand.get("title") or "").lower()
                c_artists = [
                    (a.get("name") or "").lower()
                    for a in (cand.get("artists") or [])
                    if isinstance(a, dict)
                ]
                c_t_matched = bool(clean_title and clean_title.lower() in c_title)
                c_a_matched = bool(clean_artist and any(clean_artist.lower() in a for a in c_artists))
                if c_t_matched and (not clean_artist or c_a_matched):
                    raw_cid = cand.get("id")
                    raw_creal = cand.get("realId")
                    c_id = str(raw_cid) if raw_cid is not None else None
                    c_real = str(raw_creal) if raw_creal is not None else None
                    if (c_id and c_id in liked_ids) or (c_real and c_real in liked_ids):
                        is_liked = True
                        tid = c_id if (c_id and c_id in liked_ids) else c_real
                        break

        cover_uri = best_track.get("coverUri")
        cover_url = ("https://" + cover_uri.replace("%%", "400x400")) if cover_uri else None
        LOG.info(
            "Track '%s' by '%s' resolved to ID %s ('%s' by '%s', liked=%s, diff=%.2fs, cover=%s)",
            title, artist, tid, real_title, real_artist, is_liked, best_diff, cover_url
        )
        return real_title, real_artist, tid, is_liked, cover_url

    return title, artist, None, False, None
