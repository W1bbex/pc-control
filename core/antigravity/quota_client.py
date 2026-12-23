from __future__ import annotations

import logging
import math
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import replace
from typing import Any

from core.antigravity.models import AccountRecord, QuotaBucket, QuotaSummary
from core.antigravity.oauth_refresh import is_token_expired, refresh_access_token
from core.antigravity.quota_cache import (
    get_quota_cache_path,
    load_quota_cache,
    merge_quota_cache,
    save_quota_cache,
)
from core.antigravity.quota_view import (
    DEFAULT_WARMUP_MODEL,
    WARMUP_WORDS,
    classify_bucket_timer_state,
    fallback_gemini_bucket,
    find_warmup_candidates,
    format_countdown,
    fraction_to_pct_exact,
    is_restricted_account,
    is_sliding_full_reset,
    make_bucket_view,
    parse_iso_timestamp,
    pick_warmup_model,
    pick_warmup_word,
    summarize_account_quotas,
)
from core.antigravity.warmup_client import (
    CONTENT_USER_AGENT,
    INTERNAL_GENERATE_BASES,
)
from core.antigravity.warmup_client import post_json as _post_json
from core.antigravity.warmup_client import send_warmup_ping as _send_warmup_ping_impl

LOG = logging.getLogger("pc-control-agent.antigravity.quota")

LOAD_CODE_ASSIST_URLS = (
    "https://daily-cloudcode-pa.googleapis.com/v1internal:loadCodeAssist",
    "https://daily-cloudcode-pa.sandbox.googleapis.com/v1internal:loadCodeAssist",
    "https://cloudcode-pa.googleapis.com/v1internal:loadCodeAssist",
)
FETCH_MODELS_URLS = (
    "https://daily-cloudcode-pa.googleapis.com/v1internal:fetchAvailableModels",
    "https://daily-cloudcode-pa.sandbox.googleapis.com/v1internal:fetchAvailableModels",
)
QUOTA_SUMMARY_URLS = (
    "https://daily-cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary",
    "https://daily-cloudcode-pa.sandbox.googleapis.com/v1internal:retrieveUserQuotaSummary",
)

CLI_USER_AGENT = "antigravity/cli/2.41.1 windows/amd64"
HUB_QUOTA_USER_AGENT = "antigravity/hub/2.26.0 (aidev_client; os_type=windows; arch=amd64)"

__all__ = [
    "CLI_USER_AGENT",
    "CONTENT_USER_AGENT",
    "DEFAULT_WARMUP_MODEL",
    "FETCH_MODELS_URLS",
    "HUB_QUOTA_USER_AGENT",
    "INTERNAL_GENERATE_BASES",
    "LOAD_CODE_ASSIST_URLS",
    "QUOTA_SUMMARY_URLS",
    "WARMUP_WORDS",
    "classify_bucket_timer_state",
    "fallback_gemini_bucket",
    "fetch_account_quota",
    "fetch_project_context",
    "find_warmup_candidates",
    "format_countdown",
    "fraction_to_pct_exact",
    "get_quota_cache_path",
    "is_restricted_account",
    "is_sliding_full_reset",
    "load_quota_cache",
    "make_bucket_view",
    "merge_quota_cache",
    "parse_iso_timestamp",
    "pick_warmup_model",
    "pick_warmup_word",
    "refresh_all_quotas",
    "save_quota_cache",
    "send_warmup_ping",
    "summarize_account_quotas",
]


def _tier_text_fields(tier_obj: dict[str, Any]) -> tuple[str, str, str, str]:
    return (
        str(tier_obj.get("name") or "").strip().lower(),
        str(tier_obj.get("id") or "").strip().lower(),
        str(tier_obj.get("description") or "").strip().lower(),
        str(tier_obj.get("upgradeSubscriptionText") or "").strip().lower(),
    )


def _classify_tier_entry(key: str, tier_obj: dict[str, Any], has_paid_tier: bool) -> str:
    name, tier_id, desc, upgrade_text = _tier_text_fields(tier_obj)
    combined = f"{name} {tier_id} {desc}".strip()
    if not combined:
        return ""
    if "trial" in combined or "pro trial" in upgrade_text:
        return "ultra-trial" if "ultra" in combined else "pro-trial"
    if "ultra" in combined:
        return "ultra"
    if "pro" in combined or tier_id == "g1-pro-tier":
        return "pro"
    if "free" in combined or tier_id == "free-tier":
        return "free"
    if tier_id == "standard-tier" and key == "currentTier" and has_paid_tier:
        return ""
    return name or tier_id


def _extract_tier(load_data: dict[str, Any]) -> str:
    """Detect subscription tier including Trial vs Paid Pro from loadCodeAssist."""
    has_paid_tier = isinstance(load_data.get("paidTier"), dict)
    for key in ("paidTier", "currentTier"):
        tier_obj = load_data.get(key)
        if not isinstance(tier_obj, dict):
            continue
        detected = _classify_tier_entry(key, tier_obj, has_paid_tier)
        if detected:
            return detected
    return ""


def fetch_project_context(
    access_token: str,
    timeout: float = 15.0,
    opener: Callable[..., Any] = urllib.request.urlopen,
) -> tuple[str | None, str]:
    body = {"metadata": {"ideType": "ANTIGRAVITY"}}
    project_id: str | None = None
    tier = ""
    last_err: Exception | None = None

    for url in LOAD_CODE_ASSIST_URLS:
        try:
            status, payload = _post_json(
                url, access_token, body, HUB_QUOTA_USER_AGENT, timeout=timeout, opener=opener
            )
        except urllib.error.URLError as exc:
            last_err = RuntimeError(f"loadCodeAssist network error: {exc.reason}")
            continue
        if 200 <= status < 300 and isinstance(payload, dict):
            proj = payload.get("cloudaicompanionProject")
            if isinstance(proj, str) and proj.strip():
                project_id = proj.strip()
            tier = _extract_tier(payload)
            return project_id, tier
        if status == 401:
            raise PermissionError("UNAUTHORIZED")
        last_err = RuntimeError(f"loadCodeAssist HTTP {status}")
        if status not in (404, 408, 429) and status < 500:
            break

    if last_err:
        raise last_err
    return project_id, tier


def _parse_models_response(data: dict[str, Any]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    raw_models = data.get("models")
    if not isinstance(raw_models, dict):
        return out
    for name, info in raw_models.items():
        if not isinstance(info, dict):
            continue
        qinfo = info.get("quotaInfo")
        if not isinstance(qinfo, dict):
            continue
        frac = qinfo.get("remainingFraction")
        if not isinstance(frac, (int, float)) or isinstance(frac, bool) or not math.isfinite(frac):
            continue
        out[name] = {
            "percentage": int(frac * 100),
            "remaining_fraction": float(frac),
            "resetTime": str(qinfo.get("resetTime") or "").strip(),
            "display_name": str(info.get("displayName") or name),
            "supports_thinking": bool(info.get("supportsThinking", False)),
        }
    return out


def _parse_quota_summary(data: dict[str, Any]) -> tuple[QuotaBucket, ...]:
    buckets: list[QuotaBucket] = []
    for grp in data.get("groups") or ():
        if not isinstance(grp, dict):
            continue
        group_name = str(grp.get("displayName") or "").strip()
        for b in grp.get("buckets") or ():
            if not isinstance(b, dict):
                continue
            frac = b.get("remainingFraction")
            if not isinstance(frac, (int, float)) or isinstance(frac, bool) or not math.isfinite(frac):
                continue
            buckets.append(
                QuotaBucket(
                    bucket_id=str(b.get("bucketId") or "").strip(),
                    window=str(b.get("window") or "").strip(),
                    remaining_fraction=max(0.0, min(1.0, float(frac))),
                    reset_time=str(b.get("resetTime") or "").strip(),
                    display_name=str(b.get("displayName") or "").strip(),
                    group_name=group_name,
                )
            )
    return tuple(buckets)


def _fetch_models_from_endpoint(
    url: str,
    access_token: str,
    payload_body: dict[str, Any],
    *,
    timeout: float,
    opener: Callable[..., Any],
) -> tuple[dict[str, dict[str, Any]] | None, bool, Exception | None]:
    current_body = dict(payload_body)
    last_error: Exception | None = None
    for _attempt in range(2):
        try:
            status, data = _post_json(
                url, access_token, current_body, CLI_USER_AGENT, timeout=timeout, opener=opener
            )
        except urllib.error.URLError as exc:
            return None, False, RuntimeError(f"Network error: {exc.reason}")
        if status == 401:
            raise PermissionError("UNAUTHORIZED")
        if status == 403:
            if current_body.get("project"):
                current_body = {}
                continue
            return None, True, RuntimeError("FORBIDDEN")
        if 200 <= status < 300 and isinstance(data, dict):
            return _parse_models_response(data), False, None
        last_error = RuntimeError(f"HTTP {status}")
        if status != 429 and status < 500:
            break
    return None, False, last_error


def _fetch_models_map(
    access_token: str,
    payload_body: dict[str, Any],
    *,
    timeout: float,
    opener: Callable[..., Any],
) -> tuple[dict[str, dict[str, Any]] | None, bool, Exception | None]:
    last_error: Exception | None = None
    for url in FETCH_MODELS_URLS:
        models_map, is_forbidden, err = _fetch_models_from_endpoint(
            url, access_token, payload_body, timeout=timeout, opener=opener
        )
        if err is not None:
            last_error = err
        if models_map is not None or is_forbidden:
            return models_map, is_forbidden, last_error
    return None, False, last_error


def _fetch_buckets_from_endpoint(
    url: str,
    access_token: str,
    payload_body: dict[str, Any],
    *,
    timeout: float,
    opener: Callable[..., Any],
) -> tuple[QuotaBucket, ...]:
    current_body = dict(payload_body)
    for _attempt in range(2):
        try:
            status, data = _post_json(
                url,
                access_token,
                current_body,
                HUB_QUOTA_USER_AGENT,
                timeout=timeout,
                opener=opener,
            )
        except urllib.error.URLError:
            return ()
        if status == 403 and current_body.get("project"):
            current_body = {}
            continue
        if 200 <= status < 300 and isinstance(data, dict):
            return _parse_quota_summary(data)
        if status not in (408, 429) and status < 500:
            return ()
    return ()


def _fetch_quota_buckets(
    access_token: str,
    payload_body: dict[str, Any],
    *,
    timeout: float,
    opener: Callable[..., Any],
) -> tuple[QuotaBucket, ...]:
    for url in QUOTA_SUMMARY_URLS:
        buckets = _fetch_buckets_from_endpoint(
            url, access_token, payload_body, timeout=timeout, opener=opener
        )
        if buckets:
            return buckets
    return ()


def _fetch_quota_once(
    account: AccountRecord,
    timeout: float = 15.0,
    opener: Callable[..., Any] = urllib.request.urlopen,
) -> tuple[AccountRecord, QuotaSummary]:
    token = account.token
    project_id = token.project_id
    tier = account.quota.subscription_tier if account.quota else ""

    try:
        ctx_project, ctx_tier = fetch_project_context(
            token.access_token, timeout=timeout, opener=opener
        )
        project_id = ctx_project or project_id
        tier = ctx_tier or tier
    except PermissionError:
        raise
    except Exception as exc:
        LOG.debug("Project context lookup failed for %s: %s", account.email, exc)

    payload_body = {"project": project_id} if project_id else {}
    models_map, is_forbidden, last_error = _fetch_models_map(
        token.access_token, payload_body, timeout=timeout, opener=opener
    )
    if models_map is None and not is_forbidden:
        raise (last_error or RuntimeError("Quota check failed"))

    buckets = _fetch_quota_buckets(token.access_token, payload_body, timeout=timeout, opener=opener)
    updated_token = replace(token, project_id=project_id) if project_id != token.project_id else token
    summary = QuotaSummary(
        subscription_tier=tier or ("restricted" if is_forbidden else ""),
        is_forbidden=is_forbidden,
        buckets=buckets,
        models=models_map,
        fetched_at=int(time.time()),
    )
    return replace(account, token=updated_token, quota=summary), summary


def fetch_account_quota(
    account: AccountRecord,
    *,
    timeout: float = 15.0,
    refresher: Callable[..., Any] = refresh_access_token,
    opener: Callable[..., Any] = urllib.request.urlopen,
) -> tuple[AccountRecord, QuotaSummary]:
    """Fetch live model quotas and 5h/weekly summary buckets for one account."""
    current = account
    refreshed = False
    if is_token_expired(current.token) and current.token.refresh_token:
        current = replace(current, token=refresher(current.token))
        refreshed = True

    try:
        return _fetch_quota_once(current, timeout=timeout, opener=opener)
    except PermissionError:
        if not refreshed and current.token.refresh_token:
            current = replace(current, token=refresher(current.token))
            return _fetch_quota_once(current, timeout=timeout, opener=opener)
        raise


def _stamp_account_bucket_timers(prev_acc: AccountRecord, new_acc: AccountRecord) -> AccountRecord:
    if new_acc.quota is None:
        return new_acc
    prev_quota = prev_acc.quota
    prev_by_id = (
        {b.bucket_id: b for b in prev_quota.buckets}
        if prev_quota and prev_quota.buckets
        else {}
    )
    prev_fetched = prev_quota.fetched_at if prev_quota else None
    stamped_buckets = tuple(
        replace(
            b,
            timer_state=classify_bucket_timer_state(
                b,
                prev_bucket=prev_by_id.get(b.bucket_id),
                now=new_acc.quota.fetched_at,
                anchor_time=new_acc.quota.fetched_at,
                prev_fetched_at=prev_fetched,
            ),
        )
        for b in new_acc.quota.buckets
    )
    return replace(new_acc, quota=replace(new_acc.quota, buckets=stamped_buckets))


def refresh_all_quotas(
    accounts: list[AccountRecord],
    *,
    max_workers: int = 5,
    timeout: float = 15.0,
    refresher: Callable[..., Any] = refresh_access_token,
    opener: Callable[..., Any] = urllib.request.urlopen,
    persist_cache: bool = True,
) -> tuple[list[AccountRecord], dict[str, str]]:
    """Fetch live quotas for all accounts concurrently without touching cloud_accounts.db."""
    if not accounts:
        return [], {}
    updated = list(accounts)
    errors: dict[str, str] = {}
    with ThreadPoolExecutor(max_workers=min(max_workers, len(accounts))) as pool:
        future_map = {
            pool.submit(
                fetch_account_quota, acc, timeout=timeout, refresher=refresher, opener=opener
            ): idx
            for idx, acc in enumerate(accounts)
        }
        for fut in as_completed(future_map):
            idx = future_map[fut]
            acc = accounts[idx]
            try:
                new_acc, _ = fut.result()
                updated[idx] = _stamp_account_bucket_timers(acc, new_acc)
            except Exception as exc:
                errors[acc.email] = str(exc)
    if persist_cache and len(errors) < len(updated):
        try:
            save_quota_cache(updated)
        except OSError as exc:
            LOG.debug("Failed saving quota cache: %s", exc)
    return updated, errors


def send_warmup_ping(
    account: AccountRecord,
    *,
    model: str | None = None,
    prompt_word: str | None = None,
    timeout: float = 25.0,
    refresher: Callable[..., Any] = refresh_access_token,
    opener: Callable[..., Any] = urllib.request.urlopen,
) -> dict[str, Any]:
    """Send a minimal v1internal generation request to trigger the account's quota timer."""
    return _send_warmup_ping_impl(
        account, model=model, prompt_word=prompt_word, timeout=timeout,
        refresher=refresher, opener=opener, fetch_project_context_fn=fetch_project_context,
    )
