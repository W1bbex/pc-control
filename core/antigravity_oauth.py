#!/usr/bin/env python3
"""Google OAuth token refresh helpers for Antigravity accounts."""

from __future__ import annotations

import json
import logging
import math
import os
import sqlite3
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, Tuple

from core.runtime_config import ensure_env_loaded

LOG = logging.getLogger("pc-control.antigravity.oauth")

GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
DEFAULT_CLIENT_ID = os.getenv("ANTIGRAVITY_CLIENT_ID", "")
DEFAULT_CLIENT_SECRET = os.getenv("ANTIGRAVITY_CLIENT_SECRET", "")


def resolve_oauth_credentials(
    default_client_id: str = DEFAULT_CLIENT_ID,
    default_client_secret: str = DEFAULT_CLIENT_SECRET,
) -> Tuple[str, str]:
    ensure_env_loaded()
    client_id = default_client_id or os.getenv("ANTIGRAVITY_CLIENT_ID", "")
    client_secret = default_client_secret or os.getenv("ANTIGRAVITY_CLIENT_SECRET", "")
    return client_id, client_secret


def coerce_expiry_timestamp(raw_val: Any, default: float = 0.0) -> float:
    if raw_val is None or isinstance(raw_val, bool):
        return default
    try:
        val = float(raw_val)
    except (TypeError, ValueError):
        return default
    return val if math.isfinite(val) else default


def refresh_account_token(
    account_row: Dict[str, Any],
    crypto: Any,
    db_path: Path,
    *,
    force: bool = False,
    connect_fn: Callable[..., sqlite3.Connection] = sqlite3.connect,
    client_id_default: str = DEFAULT_CLIENT_ID,
    client_secret_default: str = DEFAULT_CLIENT_SECRET,
    token_url: str = GOOGLE_TOKEN_URL,
) -> Dict[str, Any]:
    """Refresh OAuth access token if expired or close to expiry and persist to cloud_accounts.db."""
    token_raw = account_row.get("token_json")
    if not token_raw:
        raise ValueError(f"Account {account_row.get('email')} has no token_json")

    token_obj = crypto.decrypt_payload(token_raw) or {}
    access_token = token_obj.get("access_token")
    refresh_token = token_obj.get("refresh_token")
    expiry = coerce_expiry_timestamp(token_obj.get("expiry_timestamp"), 0.0)

    now = int(time.time())
    if access_token and not force and expiry > now + 300:
        return token_obj

    if not refresh_token:
        if access_token:
            if expiry > 0.0 and expiry <= now:
                raise ValueError(
                    f"Access token for {account_row.get('email')} is expired and no refresh_token is available"
                )
            LOG.warning("No refresh token for %s; returning existing access token", account_row.get("email"))
            return token_obj
        raise ValueError(f"No refresh_token found for {account_row.get('email')}")

    LOG.info("Refreshing Google OAuth access token for %s...", account_row.get("email"))

    client_id, client_secret = resolve_oauth_credentials(client_id_default, client_secret_default)
    payload = urllib.parse.urlencode({
        "client_id": client_id,
        "client_secret": client_secret,
        "refresh_token": refresh_token,
        "grant_type": "refresh_token",
    }).encode("utf-8")

    req = urllib.request.Request(token_url, data=payload, method="POST")
    req.add_header("Content-Type", "application/x-www-form-urlencoded")

    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            res_data = json.loads(resp.read().decode("utf-8"))
    except Exception as e:
        LOG.error("Failed to refresh token for %s: %s", account_row.get("email"), e)
        if access_token and now < expiry:
            LOG.warning("Reusing valid existing access token despite refresh error")
            return token_obj
        raise

    if not isinstance(res_data, dict):
        raise ValueError(f"Google OAuth refresh response is not a JSON object for {account_row.get('email')}")
    new_access_token = res_data.get("access_token")
    if not new_access_token or not isinstance(new_access_token, str):
        raise ValueError(f"Google OAuth refresh response missing access_token for {account_row.get('email')}")

    raw_expires = res_data.get("expires_in")
    if raw_expires is None or isinstance(raw_expires, bool):
        expires_in = 3600
    else:
        try:
            expires_in = max(0, int(raw_expires))
        except (TypeError, ValueError, OverflowError):
            expires_in = 3600

    token_obj["access_token"] = new_access_token
    token_obj["expiry_timestamp"] = now + expires_in
    if "id_token" in res_data:
        token_obj["id_token"] = res_data["id_token"]

    new_enc = crypto.encrypt_payload(token_obj)
    conn = connect_fn(str(db_path))
    try:
        conn.execute(
            "UPDATE accounts SET token_json = ? WHERE id = ?",
            (new_enc, account_row["id"]),
        )
        conn.commit()
    finally:
        conn.close()

    LOG.info("Successfully refreshed and saved token for %s", account_row.get("email"))
    return token_obj
