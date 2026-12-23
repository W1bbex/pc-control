from __future__ import annotations

import json
import math
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

from core.antigravity.models import (
    AccountRecord,
    QuotaBucket,
    QuotaSummary,
    TokenData,
    normalize_expiry_timestamp,
)
from core.runtime_config import get_env


def get_default_accounts_db_path() -> Path:
    """Return the Antigravity Manager cloud_accounts.db path."""
    for env_key in ("AG_ACCOUNTS_DB", "ANTIGRAVITY_CLOUD_DB"):
        override = get_env(env_key, "").strip()
        if override:
            return Path(override)
    return Path.home() / ".antigravity-agent" / "cloud_accounts.db"


def _extract_expiry_timestamp(payload: dict[str, Any]) -> int | None:
    for key in ("expiry_timestamp", "expiry_date"):
        raw = payload.get(key)
        if raw is not None and not isinstance(raw, bool):
            try:
                return normalize_expiry_timestamp(float(raw))
            except (OverflowError, TypeError, ValueError):
                return None
    raw_iso = payload.get("expiry")
    if isinstance(raw_iso, str) and raw_iso.strip():
        try:
            iso_text = raw_iso.strip().replace("Z", "+00:00")
            return normalize_expiry_timestamp(int(datetime.fromisoformat(iso_text).timestamp()))
        except ValueError:
            return None
    return None


def _extract_service_machine_id(raw_device_profile: str | None) -> str | None:
    if not raw_device_profile or not isinstance(raw_device_profile, str):
        return None
    try:
        profile = json.loads(raw_device_profile)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(profile, dict):
        return None
    for key in ("serviceMachineId", "telemetry.serviceMachineId", "service_machine_id"):
        value = profile.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _normalize_quota_tier(tier: str, models: dict[str, Any] | None) -> str:
    if tier.lower() != "pro" or not models:
        return tier
    has_full_pro_models = any(
        k.startswith("claude-") or "neon" in k or "carbon" in k
        for k in models
    )
    return tier if has_full_pro_models else "pro-trial"


def _parse_quota_buckets(raw_groups: object) -> tuple[tuple[QuotaBucket, ...], int | None]:
    buckets: list[QuotaBucket] = []
    observed_ts: int | None = None
    if not isinstance(raw_groups, list):
        return (), None

    for grp in raw_groups:
        if not isinstance(grp, dict):
            continue
        group_name = str(grp.get("display_name") or "").strip()
        for b in grp.get("buckets") or ():
            if not isinstance(b, dict):
                continue
            frac = b.get("remaining_fraction")
            if not isinstance(frac, (int, float)) or isinstance(frac, bool) or not math.isfinite(frac):
                continue
            obs = b.get("observed_at")
            if isinstance(obs, (int, float)) and not isinstance(obs, bool) and math.isfinite(obs):
                ts = int(obs // 1000 if obs > 10_000_000_000 else obs)
                observed_ts = max(observed_ts or 0, ts)
            buckets.append(
                QuotaBucket(
                    bucket_id=str(b.get("bucket_id") or "").strip(),
                    window=str(b.get("window") or "").strip(),
                    remaining_fraction=max(0.0, min(1.0, float(frac))),
                    reset_time=str(b.get("reset_time") or "").strip(),
                    display_name=str(b.get("display_name") or "").strip(),
                    group_name=group_name,
                )
            )
    return tuple(buckets), observed_ts


def _parse_quota_json(raw_quota_json: str | None) -> QuotaSummary | None:
    if not raw_quota_json or not isinstance(raw_quota_json, str):
        return None
    try:
        parsed = json.loads(raw_quota_json)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(parsed, dict):
        return None

    raw_models = parsed.get("models")
    models = raw_models if isinstance(raw_models, dict) else None
    tier = _normalize_quota_tier(str(parsed.get("subscription_tier") or "").strip(), models)
    buckets, observed_ts = _parse_quota_buckets(parsed.get("quota_groups"))

    return QuotaSummary(
        subscription_tier=tier,
        is_forbidden=bool(parsed.get("is_forbidden") or parsed.get("isForbidden")),
        buckets=buckets,
        models=models,
        fetched_at=observed_ts,
    )


def _parse_token_json(raw_token_json: str) -> TokenData | None:
    if not raw_token_json or not isinstance(raw_token_json, str):
        return None
    try:
        parsed = json.loads(raw_token_json)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(parsed, dict):
        return None

    access_token = parsed.get("access_token")
    refresh_token = parsed.get("refresh_token")
    if not isinstance(access_token, str) or not access_token.strip():
        return None
    if refresh_token is None:
        refresh_token = ""
    if not isinstance(refresh_token, str):
        return None

    expiry_timestamp = _extract_expiry_timestamp(parsed)
    if expiry_timestamp is None:
        return None

    id_token = parsed.get("id_token")
    project_id = parsed.get("project_id")
    oauth_client_key = parsed.get("oauth_client_key")
    token_type = parsed.get("token_type")

    return TokenData(
        access_token=access_token.strip(),
        refresh_token=refresh_token.strip(),
        expiry_timestamp=expiry_timestamp,
        id_token=id_token.strip() if isinstance(id_token, str) and id_token.strip() else None,
        project_id=project_id.strip() if isinstance(project_id, str) and project_id.strip() else None,
        is_gcp_tos=bool(parsed.get("is_gcp_tos", False)),
        oauth_client_key=(
            oauth_client_key.strip()
            if isinstance(oauth_client_key, str) and oauth_client_key.strip()
            else None
        ),
        token_type=token_type.strip() if isinstance(token_type, str) and token_type.strip() else "Bearer",
    )


def load_accounts(db_path: Path | None = None) -> tuple[list[AccountRecord], int]:
    """Load saved accounts strictly read-only from Antigravity Manager's SQLite DB."""
    target = Path(db_path) if db_path is not None else get_default_accounts_db_path()
    if not target.is_file():
        raise FileNotFoundError(f"Accounts database not found: {target}")

    uri = f"file:{target.resolve().as_posix()}?mode=ro"
    con = sqlite3.connect(uri, uri=True, timeout=3.0)
    try:
        cols = {row[1] for row in con.execute("PRAGMA table_info(accounts)").fetchall()}
        quota_expr = "quota_json" if "quota_json" in cols else "NULL"
        rows = con.execute(
            f"""
            SELECT id, email, name, token_json, status, is_active, last_used,
                   device_profile_json, {quota_expr}
            FROM accounts
            ORDER BY is_active DESC, last_used DESC, email ASC
            """
        ).fetchall()
    finally:
        con.close()

    accounts: list[AccountRecord] = []
    skipped = 0
    for row in rows:
        (
            acc_id,
            email,
            name,
            token_json,
            status,
            is_active,
            last_used,
            device_profile_json,
            quota_json,
        ) = row
        if not isinstance(email, str) or not email.strip():
            skipped += 1
            continue
        token = _parse_token_json(token_json)
        if token is None:
            skipped += 1
            continue
        clean_email = email.strip()
        clean_name = name.strip() if isinstance(name, str) and name.strip() else clean_email.split("@")[0]
        accounts.append(
            AccountRecord(
                id=str(acc_id),
                email=clean_email,
                name=clean_name,
                token=token,
                status=str(status or "active"),
                is_active=bool(is_active),
                last_used=int(last_used or 0),
                service_machine_id=_extract_service_machine_id(device_profile_json),
                quota=_parse_quota_json(quota_json),
            )
        )
    return accounts, skipped
