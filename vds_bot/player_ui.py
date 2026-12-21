"""Pure text, caption, and inline markup formatters for the Telegram media player card."""

from __future__ import annotations

import html
import math
from typing import Any

from .ui_icons import DEFAULT_PLAYER_ICONS, ICONS


def safe_finite_float(val: Any, default: float = 0.0) -> float:
    if val is None or isinstance(val, bool):
        return default
    try:
        parsed = float(val)
    except (TypeError, ValueError):
        return default
    return parsed if math.isfinite(parsed) else default


def safe_emoji_attr(val: Any) -> str:
    return html.escape(str(val), quote=True)


def _truncate_text(raw: object, limit: int) -> str:
    text = str(raw).strip()
    return (text[: limit - 1] + "…") if len(text) > limit else text


def _build_player_badges(media_state: dict[str, Any], icons: dict[str, Any], is_playing: bool) -> tuple[str, str, str]:
    tag_note = icons.get("tag_note")
    note_badge = f'<tg-emoji emoji-id="{safe_emoji_attr(tag_note)}">🎵</tg-emoji> ' if tag_note else ""

    artist_avatar_id = media_state.get("artist_avatar_id")
    tag_artist = icons.get("tag_artist")
    if artist_avatar_id:
        artist_badge = f'<tg-emoji emoji-id="{safe_emoji_attr(artist_avatar_id)}">👤</tg-emoji> '
    elif tag_artist:
        artist_badge = f'<tg-emoji emoji-id="{safe_emoji_attr(tag_artist)}">🎧</tg-emoji> '
    else:
        artist_badge = ""

    btn_play = icons.get("btn_play") or ICONS.get("play", "5330015871299527534")
    btn_pause = icons.get("btn_pause") or ICONS.get("pause", "5330570905628222348")
    status_eid = (btn_play if is_playing else btn_pause) or icons.get(
        "tag_status_play" if is_playing else "tag_status_pause"
    )
    fallback = "▶️" if is_playing else "⏸"
    status_badge = f'<tg-emoji emoji-id="{safe_emoji_attr(status_eid)}">{fallback}</tg-emoji>' if status_eid else fallback
    return note_badge, artist_badge, status_badge


def player_card_text(media_state: dict[str, Any] | None) -> str:
    if not media_state or not media_state.get("active"):
        return "🎵 <b>Яндекс Музыка</b>\n\n<i>Сейчас ничего не играет или плеер закрыт.</i>"

    pos = safe_finite_float(media_state.get("position"), 0.0)
    dur = safe_finite_float(media_state.get("duration"), 0.0)
    is_playing = bool(media_state.get("is_playing", False))
    icons = {**DEFAULT_PLAYER_ICONS, **(media_state.get("ui_icons") or {})}
    note_badge, artist_badge, status_badge = _build_player_badges(media_state, icons, is_playing)

    safe_title = html.escape(_truncate_text(media_state.get("title") or "Неизвестный трек", 180), quote=False)
    safe_artist = html.escape(_truncate_text(media_state.get("artist") or "Неизвестный исполнитель", 140), quote=False)

    # +2s latency compensation when playing, +1s on duration
    display_pos = max(0.0, (pos + 2.0) if is_playing else pos)
    display_dur = max(0.0, (dur + 1.0) if dur > 0 else 0.0)
    if display_dur > 0:
        display_pos = min(display_dur, display_pos)

    def _fmt_time(seconds: float) -> str:
        total_sec = max(0, round(seconds))
        return f"{total_sec // 60:02d}:{total_sec % 60:02d}"

    pos_str = _fmt_time(display_pos)
    dur_str = _fmt_time(display_dur) if display_dur > 0 else "--:--"

    tag_dot = icons.get("tag_slider_dot") or ICONS.get("dot", "5330193051585391352")
    dot = f'<tg-emoji emoji-id="{safe_emoji_attr(tag_dot)}">⚪</tg-emoji>'
    bar_len = 12
    if display_dur > 0:
        filled = round(min(1.0, max(0.0, display_pos / display_dur)) * (bar_len - 1))
        bar = "━" * filled + dot + "━" * (bar_len - 1 - filled)
    else:
        bar = "━" * (bar_len // 2) + dot + "━" * (bar_len // 2)

    return (
        f"{note_badge}<b>{safe_title}</b>\n"
        f"{artist_badge}<i>{safe_artist}</i>\n\n"
        f"{bar}\n"
        f"{status_badge} <b>{pos_str}</b> / {dur_str}"
    )


def player_card_caption(media_state: dict[str, Any] | None) -> str:
    text = player_card_text(media_state)
    if len(text) <= 1024:
        return text
    raw_title = str((media_state or {}).get("title") or "").strip()
    raw_artist = str((media_state or {}).get("artist") or "").strip()
    for t_limit, a_limit in ((60, 50), (36, 30), (20, 16), (8, 8)):
        trimmed_state = dict(media_state or {})
        trimmed_state["title"] = (raw_title[: t_limit - 1] + "…") if len(raw_title) > t_limit else raw_title
        trimmed_state["artist"] = (raw_artist[: a_limit - 1] + "…") if len(raw_artist) > a_limit else raw_artist
        text = player_card_text(trimmed_state)
        if len(text) <= 1024:
            return text
    trimmed_state = dict(media_state or {})
    trimmed_state["title"] = ""
    trimmed_state["artist"] = ""
    return player_card_text(trimmed_state)


def player_card_markup(media_state: dict[str, Any] | None) -> dict[str, Any]:
    is_playing = media_state.get("is_playing", False) if media_state else False
    icons = dict(DEFAULT_PLAYER_ICONS)
    if media_state and media_state.get("ui_icons"):
        icons.update(media_state["ui_icons"])

    btn_back10 = icons.get("btn_back10")
    btn_fwd10 = icons.get("btn_fwd10")
    btn_prev = icons.get("btn_prev")
    btn_next = icons.get("btn_next")
    btn_wave = icons.get("btn_wave")
    btn_play_pause = icons.get("btn_pause" if is_playing else "btn_play")

    r1 = [
        {"text": "10с", "callback_data": "player_seek_back_10"},
        {"text": "Пауза" if is_playing else "Плей", "style": "primary", "callback_data": "player_toggle_play"},
        {"text": "10с", "callback_data": "player_seek_fwd_10"},
    ]
    if btn_back10:
        r1[0]["icon_custom_emoji_id"] = btn_back10
    if btn_play_pause:
        r1[1]["icon_custom_emoji_id"] = btn_play_pause
    if btn_fwd10:
        r1[2]["icon_custom_emoji_id"] = btn_fwd10

    r2 = [
        {"text": "Пред", "callback_data": "player_prev"},
        {"text": "Волна", "style": "success", "callback_data": "player_wave"},
        {"text": "След", "callback_data": "player_next"},
    ]
    if btn_prev:
        r2[0]["icon_custom_emoji_id"] = btn_prev
    if btn_wave:
        r2[1]["icon_custom_emoji_id"] = btn_wave
    if btn_next:
        r2[2]["icon_custom_emoji_id"] = btn_next

    is_liked = media_state.get("is_liked", False) if media_state else False
    btn_heart = icons.get("tag_heart_liked" if is_liked else "tag_heart_unliked")
    if not btn_heart or btn_heart in ("5330276670303674347", "5346066056710498954", "5346025172916807121", "5348530607729190493"):
        btn_heart = "5346267379007530615" if is_liked else "5346165399304055198"
    r3_btn = {"text": "В любимых" if is_liked else "В избранное", "callback_data": "player_toggle_like"}
    if btn_heart:
        r3_btn["icon_custom_emoji_id"] = btn_heart

    return {"inline_keyboard": [r1, r2, [r3_btn]]}
