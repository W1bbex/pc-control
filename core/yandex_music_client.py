#!/usr/bin/env python3
"""Yandex Music HTTP client helpers and physical LAN interface binding."""

from __future__ import annotations

import logging
import socket
from collections.abc import Callable
from typing import Any

import requests
from requests.adapters import HTTPAdapter

LOG = logging.getLogger("media_manager.yandex")


def build_yandex_headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"OAuth {token}",
        "X-Yandex-Music-Client": "YandexMusicDesktopAppWindows/5.34.1",
        "X-Yandex-Music-Frontend": "new",
        "X-Yandex-Music-Without-Invocation-Info": "1",
    }


def _get_best_phys_ip() -> str | None:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("77.88.8.8", 53))
            ip = sock.getsockname()[0]
            if isinstance(ip, str) and ip and not ip.startswith(("127.", "198.18.", "169.254.")):
                return ip
    except OSError as exc:
        LOG.debug("UDP route probe skipped: %s", exc)
    try:
        ips = socket.gethostbyname_ex(socket.gethostname())[2]
        phys_ips = [ip for ip in ips if not ip.startswith(("127.", "198.18.", "169.254."))]
        return phys_ips[0] if phys_ips else None
    except OSError as exc:
        LOG.debug("Hostname IP lookup failed: %s", exc)
        return None


class _SourceAddressAdapter(HTTPAdapter):
    def __init__(self, source_address: tuple[str, int], **kwargs: Any) -> None:
        self.source_address = source_address
        super().__init__(**kwargs)

    def init_poolmanager(self, *args: Any, **kwargs: Any) -> None:
        kwargs["source_address"] = self.source_address
        super().init_poolmanager(*args, **kwargs)


def mount_physical_lan_adapter(session: requests.Session) -> None:
    """Bind physical LAN interface for Yandex Music so requests bypass active VPN TUN."""
    try:
        phys_ip = _get_best_phys_ip()
        if phys_ip:
            adapter = _SourceAddressAdapter((phys_ip, 0))
            session.mount("https://api.music.yandex.net/", adapter)
            session.mount("http://api.music.yandex.net/", adapter)
    except Exception as exc:
        LOG.debug("Could not mount physical source address adapter: %s", exc)


def fetch_liked_track_ids(
    request_fn: Callable[..., Any],
    yandex_uid: int,
    headers: dict[str, str],
) -> set[str] | None:
    resp = request_fn(
        "GET",
        f"https://api.music.yandex.net/users/{yandex_uid}/likes/tracks",
        headers=headers,
        timeout=5,
    )
    status = getattr(resp, "status_code", None)
    if isinstance(status, int) and status >= 400:
        LOG.warning("Yandex Music likes sync returned HTTP %s", status)
        return None
    r = resp.json()
    data = r.get("result", r) if isinstance(r, dict) else {}
    library = data.get("library") if isinstance(data, dict) else None
    tracks = library.get("tracks") if isinstance(library, dict) else None
    if isinstance(tracks, list):
        return {str(x.get("id")) for x in tracks if x.get("id")}
    LOG.warning("Yandex Music likes sync returned unexpected payload (%s)", r.get("name") if isinstance(r, dict) else "")
    return None


def post_track_like_toggle(
    request_fn: Callable[..., Any],
    yandex_uid: int,
    headers: dict[str, str],
    track_id: str,
    currently_liked: bool,
) -> bool:
    target_url = (
        f"https://api.music.yandex.net/users/{yandex_uid}/likes/tracks/remove"
        if currently_liked
        else f"https://api.music.yandex.net/users/{yandex_uid}/likes/tracks/add-multiple"
    )
    r = request_fn("POST", target_url, data={"track-ids": str(track_id)}, headers=headers, timeout=5)
    status = getattr(r, "status_code", None)
    action_word = "Removed track" if currently_liked else "Added track"
    LOG.info("%s %s %s likes, status: %s", action_word, track_id, "from" if currently_liked else "to", status)
    if status != 200:
        if isinstance(status, int) and status >= 400:
            LOG.warning("Yandex Music toggle_like failed with HTTP %s for track %s", status, track_id)
        return False
    return True
