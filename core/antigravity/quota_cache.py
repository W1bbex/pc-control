"""Atomic File Cache & Merge Helpers for Antigravity Quota Snapshots."""

from __future__ import annotations

import json
import logging
import math
import os
import tempfile
from dataclasses import replace
from pathlib import Path
from typing import Any

from core.antigravity.models import AccountRecord, QuotaBucket, QuotaSummary
from core.runtime_config import get_env

LOG = logging.getLogger("pc-control-agent.antigravity.quota_cache")


def get_quota_cache_path() -> Path:
    override = get_env("AG_QUOTA_CACHE", "").strip()
    if override:
        return Path(override)
    return Path.home() / ".open-ag-local" / "quota_cache.json"


def _serialize_quota_entry(quota: QuotaSummary) -> dict[str, Any]:
    return {
        "subscription_tier": quota.subscription_tier,
        "is_forbidden": quota.is_forbidden,
        "fetched_at": quota.fetched_at,
        "buckets": [
            {
                "bucket_id": b.bucket_id,
                "window": b.window,
                "remaining_fraction": b.remaining_fraction,
                "reset_time": b.reset_time,
                "display_name": b.display_name,
                "group_name": b.group_name,
                "timer_state": b.timer_state,
            }
            for b in quota.buckets
        ],
    }


def save_quota_cache(accounts: list[AccountRecord], cache_path: Path | None = None) -> None:
    """Persist live quota & plan snapshot without touching cloud_accounts.db."""
    target = Path(cache_path) if cache_path is not None else get_quota_cache_path()
    payload = {
        acc.email.lower(): _serialize_quota_entry(acc.quota)
        for acc in accounts
        if acc.quota is not None
    }
    target.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(payload, indent=2).encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp-qcache-", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
        os.replace(tmp_path, target)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _parse_cached_summary(entry: dict[str, Any]) -> QuotaSummary:
    buckets_list: list[QuotaBucket] = []
    for b in entry.get("buckets") or ():
        if not isinstance(b, dict):
            continue
        raw_frac = b.get("remaining_fraction", 0.0)
        if raw_frac is None or isinstance(raw_frac, bool):
            continue
        try:
            frac = float(raw_frac)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(frac):
            continue
        buckets_list.append(
            QuotaBucket(
                bucket_id=str(b.get("bucket_id") or ""),
                window=str(b.get("window") or ""),
                remaining_fraction=max(0.0, min(1.0, frac)),
                reset_time=str(b.get("reset_time") or ""),
                display_name=str(b.get("display_name") or ""),
                group_name=str(b.get("group_name") or ""),
                timer_state=str(b.get("timer_state") or ""),
            )
        )
    raw_fetched = entry.get("fetched_at")
    fetched_at = (
        int(raw_fetched)
        if isinstance(raw_fetched, (int, float)) and not isinstance(raw_fetched, bool) and math.isfinite(raw_fetched)
        else None
    )
    return QuotaSummary(
        subscription_tier=str(entry.get("subscription_tier") or ""),
        is_forbidden=bool(entry.get("is_forbidden", False)),
        buckets=tuple(buckets_list),
        models=None,
        fetched_at=fetched_at,
    )


def load_quota_cache(cache_path: Path | None = None) -> dict[str, QuotaSummary]:
    target = Path(cache_path) if cache_path is not None else get_quota_cache_path()
    if not target.is_file():
        return {}
    try:
        parsed = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError, TypeError) as exc:
        LOG.debug("Could not load quota cache from %s: %s", target, exc)
        return {}
    if not isinstance(parsed, dict):
        return {}
    return {
        str(email_key).lower(): _parse_cached_summary(entry)
        for email_key, entry in parsed.items()
        if isinstance(entry, dict)
    }


def _merge_single_account_quota(acc: AccountRecord, cached_summary: QuotaSummary | None) -> AccountRecord:
    if cached_summary is None:
        return acc
    q = acc.quota
    if q is None:
        return replace(acc, quota=cached_summary)
    c_ts = cached_summary.fetched_at or 0
    q_ts = q.fetched_at or 0
    if c_ts >= q_ts and cached_summary.buckets:
        return replace(
            acc,
            quota=QuotaSummary(
                subscription_tier=cached_summary.subscription_tier or q.subscription_tier,
                is_forbidden=cached_summary.is_forbidden,
                buckets=cached_summary.buckets,
                models=q.models,
                fetched_at=cached_summary.fetched_at,
            ),
        )
    if cached_summary.subscription_tier and (
        cached_summary.subscription_tier == "pro-trial" or q.subscription_tier in ("", "pro")
    ):
        return replace(acc, quota=replace(q, subscription_tier=cached_summary.subscription_tier))
    return acc


def merge_quota_cache(
    accounts: list[AccountRecord], cache_path: Path | None = None
) -> list[AccountRecord]:
    """Overlay newer live quota & verified plan labels from local quota_cache.json."""
    cached = load_quota_cache(cache_path)
    if not cached:
        return accounts
    return [_merge_single_account_quota(acc, cached.get(acc.email.lower())) for acc in accounts]
