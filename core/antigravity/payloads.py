from __future__ import annotations

import base64
import json
import secrets
from collections.abc import Sequence
from datetime import datetime, timezone
from typing import Any

from core.antigravity.models import AccountRecord, TokenData

GOOGLE_OAUTH_SCOPE = " ".join(
    (
        "openid",
        "https://www.googleapis.com/auth/cloud-platform",
        "https://www.googleapis.com/auth/userinfo.email",
        "https://www.googleapis.com/auth/userinfo.profile",
        "https://www.googleapis.com/auth/cclog",
        "https://www.googleapis.com/auth/experimentsandconfigs",
        "https://www.googleapis.com/auth/aicode",
    )
)


def format_expiry_iso(expiry_timestamp: int) -> str:
    """Format epoch seconds as UTC ISO-8601 ending in .000000Z."""
    dt = datetime.fromtimestamp(int(expiry_timestamp), tz=timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.000000Z")


def _build_oauth_token_dict(token: TokenData) -> dict[str, Any]:
    return {
        "access_token": token.access_token,
        "token_type": "Bearer",
        "refresh_token": token.refresh_token,
        "expiry": format_expiry_iso(token.expiry_timestamp),
    }


def build_antigravity_credential_payload(token: TokenData) -> str:
    """Build credential JSON shared by CLI and non-envelope stores."""
    inner = _build_oauth_token_dict(token)
    if token.id_token:
        inner["id_token"] = token.id_token
    if token.project_id:
        inner["project_id"] = token.project_id
    return json.dumps(
        {"token": inner, "auth_method": "consumer"},
        separators=(",", ":"),
    )


def build_windows_agent_credential_payload(account: AccountRecord) -> str:
    """Build Windows Agent credential envelope including id_token_email."""
    token = account.token
    inner = _build_oauth_token_dict(token)
    inner["expires_in"] = 3599
    if token.project_id:
        inner["project_id"] = token.project_id
    payload: dict[str, Any] = {
        "token": inner,
        "auth_method": "consumer",
        "id_token_email": account.email,
    }
    if token.id_token:
        payload["id_token"] = token.id_token
    return json.dumps(payload, separators=(",", ":"))


def build_unified_credential_payload(
    account: AccountRecord,
    *,
    writer_id: str | None = None,
) -> str:
    """Build Antigravity 2.0 unified Windows Vault credential envelope."""
    inner = _build_oauth_token_dict(account.token)
    payload: dict[str, Any] = {
        "token": inner,
        "auth_method": "consumer",
        "unified": True,
        "id_token_email": account.email,
        "writer_id": writer_id or secrets.token_urlsafe(32),
    }
    return json.dumps(payload, separators=(",", ":"))


def build_google_oauth_creds_json(token: TokenData) -> str:
    """Build ~/.gemini/oauth_creds.json payload."""
    expiry_date = (
        token.expiry_timestamp
        if token.expiry_timestamp > 10_000_000_000
        else token.expiry_timestamp * 1000
    )
    data: dict[str, Any] = {
        "access_token": token.access_token,
        "refresh_token": token.refresh_token,
        "token_type": "Bearer",
        "expiry_date": expiry_date,
    }
    if token.id_token is not None:
        data["id_token"] = token.id_token
    data["scope"] = GOOGLE_OAUTH_SCOPE
    return json.dumps(data, indent=2)


def build_next_google_accounts(current: dict[str, Any] | None, email: str) -> dict[str, Any]:
    """Update google_accounts.json structure preserving prior active email in old."""
    if current is None:
        active = None
        old_items: list[str] = []
    else:
        if not isinstance(current, dict):
            raise ValueError("Existing google_accounts.json is malformed")
        active = current.get("active")
        raw_old = current.get("old")
        if active is not None and not isinstance(active, str):
            raise ValueError("Existing google_accounts.json is malformed")
        if not isinstance(raw_old, list) or not all(isinstance(item, str) for item in raw_old):
            raise ValueError("Existing google_accounts.json is malformed")
        old_items = raw_old

    old = [item for item in old_items if item != email]
    if active and active != email and active not in old:
        old.append(active)
    return {"active": email, "old": old}


def _decode_jwt_email(id_token: str) -> str | None:
    parts = id_token.split(".")
    if len(parts) != 3:
        return None
    segment = parts[1]
    padding = "=" * (-len(segment) % 4)
    try:
        decoded = base64.urlsafe_b64decode(segment + padding)
        claims = json.loads(decoded.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    if isinstance(claims, dict):
        email = claims.get("email")
        if isinstance(email, str) and email.strip():
            return email.strip()
    return None


def extract_refresh_token_from_credential_payload(payload: str | None) -> str | None:
    """Extract OAuth refresh_token from a Windows credential or standalone JSON payload."""
    if not payload:
        return None
    try:
        parsed = json.loads(payload)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(parsed, dict):
        return None
    inner = parsed.get("token")
    if isinstance(inner, dict):
        rt = inner.get("refresh_token")
        if isinstance(rt, str) and rt.strip():
            return rt.strip()
    rt = parsed.get("refresh_token")
    if isinstance(rt, str) and rt.strip():
        return rt.strip()
    return None


def _extract_email_from_jwt_fields(parsed: dict[str, Any]) -> str | None:
    token_obj = parsed.get("token")
    candidates = (
        parsed.get("id_token"),
        token_obj.get("id_token") if isinstance(token_obj, dict) else None,
    )
    for candidate in candidates:
        if isinstance(candidate, str) and candidate.strip():
            email = _decode_jwt_email(candidate.strip())
            if email:
                return email
    return None


def extract_email_from_credential_payload(
    payload: str | None,
    *,
    accounts: Sequence[AccountRecord] | None = None,
) -> str | None:
    """Extract account email from a Windows credential or standalone JSON payload."""
    if not payload:
        return None
    try:
        parsed = json.loads(payload)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(parsed, dict):
        return None

    direct = parsed.get("id_token_email")
    if isinstance(direct, str) and direct.strip():
        return direct.strip()

    jwt_email = _extract_email_from_jwt_fields(parsed)
    if jwt_email:
        return jwt_email

    if accounts:
        rt = extract_refresh_token_from_credential_payload(payload)
        if rt:
            for acc in accounts:
                if acc.token.refresh_token and acc.token.refresh_token == rt:
                    return acc.email
    return None
