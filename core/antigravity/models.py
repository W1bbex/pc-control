from __future__ import annotations

import math
import time
from dataclasses import dataclass, replace
from typing import Any, Literal

SwitchTarget = Literal["ide", "classic", "agy", "all"]

TARGET_LABELS: dict[SwitchTarget, str] = {
    "ide": "Antigravity IDE",
    "classic": "Antigravity 2.0",
    "agy": "Antigravity CLI (agy)",
    "all": "All clients",
}

MAX_EPOCH_SECONDS = 10_000_000_000


@dataclass(frozen=True, slots=True)
class QuotaBucket:
    bucket_id: str
    window: str
    remaining_fraction: float
    reset_time: str = ""
    display_name: str = ""
    group_name: str = ""
    timer_state: str = ""


@dataclass(frozen=True, slots=True)
class QuotaSummary:
    subscription_tier: str = ""
    is_forbidden: bool = False
    buckets: tuple[QuotaBucket, ...] = ()
    models: dict[str, dict[str, Any]] | None = None
    fetched_at: int | None = None


@dataclass(frozen=True, slots=True)
class TokenData:
    access_token: str
    refresh_token: str
    expiry_timestamp: int
    id_token: str | None = None
    project_id: str | None = None
    is_gcp_tos: bool = False
    oauth_client_key: str | None = None
    token_type: str = "Bearer"


@dataclass(frozen=True, slots=True)
class AccountRecord:
    id: str
    email: str
    name: str
    token: TokenData
    status: str = "active"
    is_active: bool = False
    last_used: int = 0
    service_machine_id: str | None = None
    quota: QuotaSummary | None = None


def normalize_expiry_timestamp(raw_expiry: int | float) -> int:
    """Normalize epoch seconds/milliseconds into integer seconds."""
    if isinstance(raw_expiry, bool) or not isinstance(raw_expiry, (int, float)) or not math.isfinite(raw_expiry):
        raise ValueError("Selected account has an invalid token expiry")
    value = int(raw_expiry)
    if value > MAX_EPOCH_SECONDS:
        value //= 1000
    if value <= 0 or value > MAX_EPOCH_SECONDS:
        raise ValueError("Selected account has an invalid token expiry")
    return value


def validate_account(account: AccountRecord, now: int | None = None) -> AccountRecord:
    """Validate and normalize account credentials before switching."""
    email = account.email.strip()
    name = (account.name or email).strip() or email
    access_token = account.token.access_token.strip()
    refresh_token = account.token.refresh_token.strip()
    id_token = account.token.id_token.strip() if account.token.id_token else None
    project_id = account.token.project_id.strip() if account.token.project_id else None
    oauth_client_key = (
        account.token.oauth_client_key.strip() if account.token.oauth_client_key else None
    )

    if not email or not access_token:
        raise ValueError("Selected account has no usable identity or access token")

    expiry_timestamp = normalize_expiry_timestamp(account.token.expiry_timestamp)
    current_time = int(time.time()) if now is None else int(now)
    if not refresh_token and expiry_timestamp <= current_time:
        raise ValueError(
            "Selected account has an expired token without a refresh token. Please re-login."
        )

    normalized_token = replace(
        account.token,
        access_token=access_token,
        refresh_token=refresh_token,
        expiry_timestamp=expiry_timestamp,
        id_token=id_token or None,
        project_id=project_id or None,
        oauth_client_key=oauth_client_key or None,
    )
    return replace(
        account,
        email=email,
        name=name,
        token=normalized_token,
        service_machine_id=(account.service_machine_id or "").strip() or None,
    )
