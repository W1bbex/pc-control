from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import replace
from typing import Any

from core.antigravity.models import TokenData
from core.runtime_config import ensure_env_loaded, get_env

TOKEN_URL = "https://oauth2.googleapis.com/token"
DEFAULT_CLIENT_ID = get_env("ANTIGRAVITY_CLIENT_ID", "")
DEFAULT_CLIENT_SECRET = get_env("ANTIGRAVITY_CLIENT_SECRET", "")


def resolve_oauth_credentials(
    default_client_id: str | None = None,
    default_client_secret: str | None = None,
) -> tuple[str, str]:
    """Resolve OAuth client credentials from explicit overrides, env, or .env."""
    ensure_env_loaded()
    client_id = (
        default_client_id
        if default_client_id is not None
        else (DEFAULT_CLIENT_ID or get_env("ANTIGRAVITY_CLIENT_ID", ""))
    ).strip()
    client_secret = (
        default_client_secret
        if default_client_secret is not None
        else (DEFAULT_CLIENT_SECRET or get_env("ANTIGRAVITY_CLIENT_SECRET", ""))
    ).strip()
    return client_id, client_secret


def is_token_expired(token: TokenData, leeway_seconds: int = 120, now: int | None = None) -> bool:
    """Return True if the access token is expired or within leeway_seconds of expiry."""
    current = int(time.time()) if now is None else int(now)
    return token.expiry_timestamp <= current + leeway_seconds


def refresh_access_token(
    token: TokenData,
    timeout: float = 15.0,
    opener: Any = urllib.request.urlopen,
) -> TokenData:
    """Exchange a refresh_token for a fresh access_token via Google OAuth."""
    if not token.refresh_token.strip():
        raise ValueError("Account has no refresh_token")

    client_id, client_secret = resolve_oauth_credentials()
    if not client_id or not client_secret:
        raise RuntimeError(
            "ANTIGRAVITY_CLIENT_ID and ANTIGRAVITY_CLIENT_SECRET must be configured in environment or .env"
        )

    form = urllib.parse.urlencode(
        {
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": token.refresh_token,
            "grant_type": "refresh_token",
        }
    ).encode("utf-8")

    request = urllib.request.Request(
        TOKEN_URL,
        data=form,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )

    try:
        with opener(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace") if exc.fp else str(exc)
        raise RuntimeError(f"OAuth token refresh failed ({exc.code}): {detail}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"OAuth token refresh network error: {exc.reason}") from exc

    data = json.loads(raw)
    new_access = data.get("access_token")
    if not isinstance(new_access, str) or not new_access.strip():
        raise RuntimeError("OAuth token refresh response did not include access_token")

    expires_in = int(data.get("expires_in") or 3599)
    new_refresh = data.get("refresh_token")
    new_id_token = data.get("id_token")

    return replace(
        token,
        access_token=new_access.strip(),
        refresh_token=(
            new_refresh.strip()
            if isinstance(new_refresh, str) and new_refresh.strip()
            else token.refresh_token
        ),
        expiry_timestamp=int(time.time()) + expires_in,
        id_token=(
            new_id_token.strip()
            if isinstance(new_id_token, str) and new_id_token.strip()
            else token.id_token
        ),
    )
