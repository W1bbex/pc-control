#!/usr/bin/env python3
"""Pure Antigravity quota parsing and fallback account scoring helpers."""

from __future__ import annotations

import math
import time
from datetime import datetime, timezone
from typing import Any, Callable, Collection, Dict, List, Optional, Tuple


def empty_quota_summary() -> Dict[str, Any]:
    """Return an empty parsed quota structure."""
    return {
        "models_quota": {},
        "quota_groups": [],
        "min_quota": 0,
        "has_quota_data": False,
        "reset_time": None,
        "subscription_tier": None,
        "is_forbidden": False,
    }


def parse_iso_timestamp(value: Any) -> Optional[float]:
    """Parse an ISO-8601 timestamp string into a UTC POSIX timestamp."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        raw = value.strip()
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


def _clamp_percentage(raw_value: Any, *, scale: float = 1.0) -> Optional[int]:
    """Convert numeric percentage or fraction into bounded integer 0..100."""
    if raw_value is None or isinstance(raw_value, bool):
        return None
    try:
        num = float(raw_value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num):
        return None
    return max(0, min(100, round(num * scale)))


def _parse_models_quota(
    models_source: Dict[str, Any],
    record_reset: Callable[[Any], None],
) -> Tuple[Dict[str, Dict[str, Any]], List[int]]:
    """Parse flat or nested per-model quota objects."""
    quotas: Dict[str, Dict[str, Any]] = {}
    percentages: List[int] = []
    for model_key, model_val in models_source.items():
        if not isinstance(model_val, dict) or "percentage" not in model_val:
            continue
        pct = _clamp_percentage(model_val["percentage"])
        if pct is None:
            continue
        model_reset = model_val.get("resetTime") or model_val.get("reset_time")
        quotas[model_key] = {
            "percentage": pct,
            "reset_time": model_reset,
            "name": model_val.get("display_name") or model_key,
        }
        percentages.append(pct)
        record_reset(model_reset)
    return quotas, percentages


def _parse_quota_groups(
    raw_groups: Any,
    record_reset: Callable[[Any], None],
) -> Tuple[List[Dict[str, Any]], List[int]]:
    """Parse weekly/group bucket quotas."""
    quota_groups: List[Dict[str, Any]] = []
    percentages: List[int] = []
    if not isinstance(raw_groups, list):
        return quota_groups, percentages

    for grp in raw_groups:
        if not isinstance(grp, dict):
            continue
        buckets_out: List[Dict[str, Any]] = []
        for bucket in grp.get("buckets") or []:
            if not isinstance(bucket, dict):
                continue
            bucket_pct: Optional[int] = None
            if bucket.get("remaining_fraction") is not None:
                bucket_pct = _clamp_percentage(bucket["remaining_fraction"], scale=100.0)
            elif bucket.get("percentage") is not None:
                bucket_pct = _clamp_percentage(bucket["percentage"])
            if bucket_pct is not None:
                percentages.append(bucket_pct)
            bucket_reset = bucket.get("reset_time") or bucket.get("resetTime")
            record_reset(bucket_reset)
            buckets_out.append({
                "bucket_id": bucket.get("bucket_id") or "",
                "window": bucket.get("window") or "",
                "percentage": bucket_pct,
                "reset_time": bucket_reset,
                "display_name": bucket.get("display_name") or "",
            })
        if buckets_out:
            quota_groups.append({
                "display_name": grp.get("display_name") or "",
                "buckets": buckets_out,
            })

    return quota_groups, percentages


def parse_quota_payload(quota_dict: Any) -> Dict[str, Any]:
    """Parse both nested AntigravityManager quota_json and legacy flat model maps."""
    if not isinstance(quota_dict, dict):
        return empty_quota_summary()

    models_source = quota_dict.get("models")
    if not isinstance(models_source, dict):
        # Legacy flat format: {model_id: {"percentage": ...}}
        models_source = quota_dict

    reset_candidates: List[Tuple[float, str]] = []
    fallback_reset: Optional[str] = None

    def _record_reset(raw_reset: Any) -> None:
        nonlocal fallback_reset
        if not isinstance(raw_reset, str) or not raw_reset.strip():
            return
        if fallback_reset is None:
            fallback_reset = raw_reset
        ts = parse_iso_timestamp(raw_reset)
        if ts is not None:
            reset_candidates.append((ts, raw_reset))

    quotas, model_pcts = _parse_models_quota(models_source, _record_reset)
    quota_groups, group_pcts = _parse_quota_groups(quota_dict.get("quota_groups"), _record_reset)

    all_pcts = model_pcts + group_pcts
    has_quota_data = bool(all_pcts)
    min_quota = min(all_pcts) if all_pcts else 0
    reset_time = min(reset_candidates, key=lambda item: item[0])[1] if reset_candidates else fallback_reset

    return {
        "models_quota": quotas,
        "quota_groups": quota_groups,
        "min_quota": min_quota,
        "has_quota_data": has_quota_data,
        "reset_time": reset_time,
        "subscription_tier": quota_dict.get("subscription_tier"),
        "is_forbidden": bool(quota_dict.get("is_forbidden", False)),
    }


def score_account_for_fallback(
    acc: Dict[str, Any],
    preferred_model: Optional[str] = None,
    *,
    now: Optional[float] = None,
    visible_models: Optional[Collection[str]] = None,
) -> float:
    """Compute fallback preference score dynamically from actual account quotas."""
    score = 0.0
    quotas = acc.get("models_quota", {})
    eff_min = acc.get("min_quota", 0) if acc.get("has_quota_data", True) else -100.0
    if preferred_model and preferred_model in quotas:
        score += quotas[preferred_model]["percentage"] * 2.0 + max(0.0, eff_min) * 0.5
    else:
        matched_pcts: List[float] = []
        if visible_models:
            matched_pcts = [
                float(quotas[k]["percentage"])
                for k in visible_models
                if k in quotas and quotas[k].get("percentage") is not None
            ]
        if not matched_pcts and isinstance(quotas, dict):
            matched_pcts = [
                float(m["percentage"])
                for m in quotas.values()
                if isinstance(m, dict) and m.get("percentage") is not None
            ]

        if matched_pcts and acc.get("has_quota_data", True):
            peak_pct = max(matched_pcts)
            avg_pct = sum(matched_pcts) / len(matched_pcts)
            score += min(peak_pct, eff_min) * 1.5 + avg_pct * 0.2
        else:
            score += eff_min * 1.5

    if acc["is_active"]:
        score -= 500.0

    current_ts = time.time() if now is None else now
    elapsed_hours = (current_ts - acc.get("last_used", 0)) / 3600.0
    score += min(elapsed_hours * 2.0, 20.0)
    return score


def is_account_viable_for_fallback(
    acc: Dict[str, Any],
    preferred_model: Optional[str] = None,
) -> bool:
    """Check whether an account still has usable quota for fallback switching."""
    if not acc.get("has_quota_data", True):
        return bool(acc.get("has_valid_token", True))
    quotas = acc.get("models_quota", {})
    if preferred_model and preferred_model in quotas:
        return quotas[preferred_model].get("percentage", 0) > 0
    if acc.get("min_quota", 0) > 0:
        return True
    return any(m.get("percentage", 0) > 0 for m in quotas.values())


def select_best_account(
    accounts: List[Dict[str, Any]],
    preferred_model: Optional[str] = None,
    *,
    visible_models: Optional[Collection[str]] = None,
) -> Optional[Dict[str, Any]]:
    """Select the highest-scoring eligible active account."""
    if not accounts:
        return None

    candidates = [
        a for a in accounts
        if a["status"] == "active" and a["has_valid_token"] and not a.get("is_forbidden", False)
    ]
    if not candidates:
        return None

    viable = [acc for acc in candidates if is_account_viable_for_fallback(acc, preferred_model=preferred_model)]
    if not viable:
        return None

    now = time.time()
    viable.sort(
        key=lambda acc: (
            bool(acc.get("has_quota_data", True)),
            score_account_for_fallback(
                acc,
                preferred_model=preferred_model,
                now=now,
                visible_models=visible_models,
            ),
        ),
        reverse=True,
    )
    return viable[0]
