from __future__ import annotations

import json
import math
import os
import random
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Callable

from core.antigravity.models import AccountRecord, QuotaBucket, QuotaSummary
from core.antigravity.oauth_refresh import is_token_expired, refresh_access_token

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
INTERNAL_GENERATE_BASES = (
    "https://daily-cloudcode-pa.googleapis.com/v1internal",
    "https://daily-cloudcode-pa.sandbox.googleapis.com/v1internal",
)

CLI_USER_AGENT = "antigravity/cli/2.41.1 windows/amd64"
HUB_QUOTA_USER_AGENT = "antigravity/hub/2.26.0 (aidev_client; os_type=windows; arch=amd64)"
CONTENT_USER_AGENT = "antigravity/hub/2.17.0 (aidev_client; os_type=windows; arch=amd64; cl=986210228)"

DEFAULT_WARMUP_MODEL = "gemini-4-hydrogen-low"

WARMUP_WORDS: tuple[str, ...] = (
    "привет",
    "ок",
    "да",
    "тест",
    "пинг",
    "норм",
    "старт",
    "готов",
    "тут",
    "добро",
    "плюс",
    "ясно",
    "принято",
    "верно",
    "чекаем",
    "hi",
    "ok",
    "yes",
    "ping",
    "test",
    "hey",
    "yo",
    "ready",
    "check",
    "go",
    "ack",
    "up",
    "fine",
    "sure",
    "hello",
)


def get_quota_cache_path() -> Path:
    override = os.environ.get("AG_QUOTA_CACHE", "").strip()
    if override:
        return Path(override)
    return Path.home() / ".open-ag-local" / "quota_cache.json"


def _fraction_to_pct_exact(fraction: float) -> float:
    """Convert [0, 1] fraction to percentage without falsely rounding <1.0 up to 100.00%."""
    clamped = max(0.0, min(1.0, float(fraction)))
    if clamped >= 0.999999:
        return 100.0
    floored = math.floor(clamped * 10000.0) / 100.0
    return min(99.99, floored)


def parse_iso_timestamp(value: str | None) -> float | None:
    if not value or not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def is_sliding_full_reset(
    reset_time: str | None,
    remaining_fraction: float,
    window: str,
    *,
    now: float | None = None,
    anchor_time: float | None = None,
) -> bool:
    """Detect untouched 100% buckets whose server resetTime simply slides at now + 5h/7d."""
    if remaining_fraction < 0.99999:
        return False
    if not reset_time or not reset_time.strip():
        return True
    target_ts = parse_iso_timestamp(reset_time)
    if target_ts is None:
        return True
    ref = float(anchor_time) if anchor_time is not None else (time.time() if now is None else float(now))
    delta = target_ts - ref
    w = window.lower()
    if "week" in w or "7d" in w:
        return delta >= (7 * 86400 - 600)
    if "5h" in w or "model" in w:
        return delta >= (5 * 3600 - 180)
    return False


def classify_bucket_timer_state(
    bucket: QuotaBucket,
    *,
    prev_bucket: QuotaBucket | None = None,
    now: float | None = None,
    anchor_time: float | None = None,
    prev_fetched_at: int | None = None,
) -> str:
    """Classify bucket timer state as 'running', 'idle', or 'expired' using cross-poll drift and fallback rules."""
    cur_now = time.time() if now is None else float(now)
    ref = float(anchor_time) if anchor_time is not None else cur_now
    cur_ts = parse_iso_timestamp(bucket.reset_time)

    if bucket.remaining_fraction < 0.99999:
        if cur_ts is not None and cur_ts <= cur_now:
            return "expired"
        return "running"

    if prev_bucket is not None and prev_fetched_at is not None:
        prev_ts = parse_iso_timestamp(prev_bucket.reset_time)
        elapsed = ref - float(prev_fetched_at)
        if prev_ts is not None and cur_ts is not None and elapsed >= 45:
            drift = cur_ts - prev_ts
            if drift >= 30:
                return "idle"
            if abs(drift) <= 25:
                return "expired" if cur_ts <= cur_now else "running"

    if bucket.timer_state == "idle":
        return "idle"
    if is_sliding_full_reset(
        bucket.reset_time,
        bucket.remaining_fraction,
        bucket.window or bucket.bucket_id,
        now=cur_now,
        anchor_time=anchor_time,
    ):
        return "idle"
    if cur_ts is None or cur_ts <= cur_now:
        return "expired"
    return "running"


def format_countdown(
    reset_time: str | None,
    now: float | None = None,
    *,
    long: bool = False,
    anchor_time: float | None = None,
    window: str = "",
    remaining_fraction: float = 0.0,
) -> str:
    """Format an ISO reset timestamp into compact ('1h56m') or detailed ('1h 56m') countdown."""
    if is_sliding_full_reset(
        reset_time,
        remaining_fraction,
        window,
        now=now,
        anchor_time=anchor_time,
    ):
        return "idle"
    if not reset_time or not reset_time.strip():
        return "idle"
    target_ts = parse_iso_timestamp(reset_time)
    if target_ts is None:
        return "idle"
    current = time.time() if now is None else float(now)
    diff = int(target_ts - current)
    if diff <= 0:
        return "ready"
    minutes, _ = divmod(diff, 60)
    hours, mins = divmod(minutes, 60)
    days, hrs = divmod(hours, 24)
    if long:
        if days > 0:
            return f"{days}d {hrs:02d}h {mins:02d}m"
        if hours > 0:
            return f"{hours}h {mins:02d}m"
        return f"{max(1, mins)}m"
    if days > 0:
        return f"{days}d{hrs:02d}h"
    if hours > 0:
        return f"{hours}h{mins:02d}m"
    return f"{max(1, mins)}m"


def _post_json(
    url: str,
    access_token: str,
    body: dict,
    user_agent: str,
    timeout: float = 15.0,
    opener=urllib.request.urlopen,
    stream: bool = False,
) -> tuple[int, dict | str]:
    raw_body = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=raw_body,
        headers={
            "Authorization": f"Bearer {access_token}",
            "User-Agent": user_agent,
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with opener(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            if stream:
                chunk = resp.read(256)
                return status, chunk.decode("utf-8", errors="replace")
            raw = resp.read().decode("utf-8", errors="replace")
            return status, json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace") if exc.fp else str(exc)
        return exc.code, detail


def _extract_tier(load_data: dict) -> str:
    """Detect subscription tier including Trial vs Paid Pro from loadCodeAssist."""
    for key in ("paidTier", "currentTier"):
        tier_obj = load_data.get(key)
        if not isinstance(tier_obj, dict):
            continue
        name = str(tier_obj.get("name") or "").strip().lower()
        tier_id = str(tier_obj.get("id") or "").strip().lower()
        desc = str(tier_obj.get("description") or "").strip().lower()
        upgrade_text = str(tier_obj.get("upgradeSubscriptionText") or "").strip().lower()
        combined = f"{name} {tier_id} {desc}"

        if not combined.strip():
            continue
        if "trial" in combined or "pro trial" in upgrade_text:
            if "ultra" in combined:
                return "ultra-trial"
            return "pro-trial"
        if "ultra" in combined:
            return "ultra"
        if "pro" in combined or tier_id == "g1-pro-tier":
            return "pro"
        if "free" in combined or tier_id == "free-tier":
            return "free"
        if tier_id == "standard-tier" and key == "currentTier" and isinstance(load_data.get("paidTier"), dict):
            continue
        return name or tier_id
    return ""


def fetch_project_context(
    access_token: str,
    timeout: float = 15.0,
    opener=urllib.request.urlopen,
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


def _parse_models_response(data: dict) -> dict[str, dict]:
    out: dict[str, dict] = {}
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
        if not isinstance(frac, (int, float)) or isinstance(frac, bool):
            continue
        out[name] = {
            "percentage": int(frac * 100),
            "remaining_fraction": float(frac),
            "resetTime": str(qinfo.get("resetTime") or "").strip(),
            "display_name": str(info.get("displayName") or name),
            "supports_thinking": bool(info.get("supportsThinking", False)),
        }
    return out


def _parse_quota_summary(data: dict) -> tuple[QuotaBucket, ...]:
    buckets: list[QuotaBucket] = []
    for grp in data.get("groups") or ():
        if not isinstance(grp, dict):
            continue
        group_name = str(grp.get("displayName") or "").strip()
        for b in grp.get("buckets") or ():
            if not isinstance(b, dict):
                continue
            frac = b.get("remainingFraction")
            if not isinstance(frac, (int, float)) or isinstance(frac, bool):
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


def save_quota_cache(accounts: list[AccountRecord], cache_path: Path | None = None) -> None:
    """Persist live quota & plan snapshot without touching cloud_accounts.db."""
    target = Path(cache_path) if cache_path is not None else get_quota_cache_path()
    payload: dict[str, dict] = {}
    for acc in accounts:
        if acc.quota is None:
            continue
        payload[acc.email.lower()] = {
            "subscription_tier": acc.quota.subscription_tier,
            "is_forbidden": acc.quota.is_forbidden,
            "fetched_at": acc.quota.fetched_at,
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
                for b in acc.quota.buckets
            ],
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


def load_quota_cache(cache_path: Path | None = None) -> dict[str, QuotaSummary]:
    target = Path(cache_path) if cache_path is not None else get_quota_cache_path()
    if not target.is_file():
        return {}
    try:
        parsed = json.loads(target.read_text(encoding="utf-8"))
    except Exception:
        return {}
    if not isinstance(parsed, dict):
        return {}
    out: dict[str, QuotaSummary] = {}
    for email_key, entry in parsed.items():
        if not isinstance(entry, dict):
            continue
        buckets = tuple(
            QuotaBucket(
                bucket_id=str(b.get("bucket_id") or ""),
                window=str(b.get("window") or ""),
                remaining_fraction=float(b.get("remaining_fraction", 0.0)),
                reset_time=str(b.get("reset_time") or ""),
                display_name=str(b.get("display_name") or ""),
                group_name=str(b.get("group_name") or ""),
                timer_state=str(b.get("timer_state") or ""),
            )
            for b in (entry.get("buckets") or ())
            if isinstance(b, dict)
        )
        out[str(email_key).lower()] = QuotaSummary(
            subscription_tier=str(entry.get("subscription_tier") or ""),
            is_forbidden=bool(entry.get("is_forbidden", False)),
            buckets=buckets,
            models=None,
            fetched_at=entry.get("fetched_at"),
        )
    return out


def merge_quota_cache(
    accounts: list[AccountRecord], cache_path: Path | None = None
) -> list[AccountRecord]:
    """Overlay newer live quota & verified plan labels from local quota_cache.json."""
    cached = load_quota_cache(cache_path)
    if not cached:
        return accounts
    merged: list[AccountRecord] = []
    for acc in accounts:
        c = cached.get(acc.email.lower())
        if c is None:
            merged.append(acc)
            continue
        q = acc.quota
        if q is None:
            merged.append(replace(acc, quota=c))
            continue
        c_ts = c.fetched_at or 0
        q_ts = q.fetched_at or 0
        if c_ts >= q_ts and c.buckets:
            merged.append(
                replace(
                    acc,
                    quota=QuotaSummary(
                        subscription_tier=c.subscription_tier or q.subscription_tier,
                        is_forbidden=c.is_forbidden,
                        buckets=c.buckets,
                        models=q.models,
                        fetched_at=c.fetched_at,
                    ),
                )
            )
        elif c.subscription_tier and (
            c.subscription_tier == "pro-trial"
            or q.subscription_tier in ("", "pro")
        ):
            merged.append(
                replace(
                    acc,
                    quota=replace(q, subscription_tier=c.subscription_tier),
                )
            )
        else:
            merged.append(acc)
    return merged


def _fetch_quota_once(
    account: AccountRecord,
    timeout: float = 15.0,
    opener=urllib.request.urlopen,
) -> tuple[AccountRecord, QuotaSummary]:
    token = account.token
    project_id = token.project_id
    tier = account.quota.subscription_tier if account.quota else ""

    try:
        ctx_project, ctx_tier = fetch_project_context(
            token.access_token, timeout=timeout, opener=opener
        )
        if ctx_project:
            project_id = ctx_project
        if ctx_tier:
            tier = ctx_tier
    except PermissionError:
        raise
    except Exception:
        pass

    payload_body = {"project": project_id} if project_id else {}
    models_map: dict[str, dict] | None = None
    last_error: Exception | None = None
    is_forbidden = False

    for url in FETCH_MODELS_URLS:
        current_body = dict(payload_body)
        for _attempt in range(2):
            try:
                status, data = _post_json(
                    url, token.access_token, current_body, CLI_USER_AGENT, timeout=timeout, opener=opener
                )
            except urllib.error.URLError as exc:
                last_error = RuntimeError(f"Network error: {exc.reason}")
                break
            if status == 401:
                raise PermissionError("UNAUTHORIZED")
            if status == 403:
                if current_body.get("project"):
                    current_body = {}
                    continue
                is_forbidden = True
                last_error = RuntimeError("FORBIDDEN")
                break
            if 200 <= status < 300 and isinstance(data, dict):
                models_map = _parse_models_response(data)
                break
            last_error = RuntimeError(f"HTTP {status}")
            if status != 429 and status < 500:
                break
        if models_map is not None or is_forbidden:
            break

    if models_map is None and not is_forbidden:
        raise (last_error or RuntimeError("Quota check failed"))

    buckets: tuple[QuotaBucket, ...] = ()
    for url in QUOTA_SUMMARY_URLS:
        current_body = dict(payload_body)
        for _attempt in range(2):
            try:
                status, data = _post_json(
                    url,
                    token.access_token,
                    current_body,
                    HUB_QUOTA_USER_AGENT,
                    timeout=timeout,
                    opener=opener,
                )
            except urllib.error.URLError:
                break
            if status == 403 and current_body.get("project"):
                current_body = {}
                continue
            if 200 <= status < 300 and isinstance(data, dict):
                buckets = _parse_quota_summary(data)
                break
            if status not in (408, 429) and status < 500:
                break
        if buckets:
            break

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
    refresher: Callable = refresh_access_token,
    opener=urllib.request.urlopen,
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


def refresh_all_quotas(
    accounts: list[AccountRecord],
    *,
    max_workers: int = 5,
    timeout: float = 15.0,
    refresher: Callable = refresh_access_token,
    opener=urllib.request.urlopen,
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
                if new_acc.quota is not None:
                    prev_quota = acc.quota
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
                    new_acc = replace(
                        new_acc,
                        quota=replace(new_acc.quota, buckets=stamped_buckets),
                    )
                updated[idx] = new_acc
            except Exception as exc:
                errors[acc.email] = str(exc)
    if persist_cache and len(errors) < len(updated):
        try:
            save_quota_cache(updated)
        except Exception:
            pass
    return updated, errors


def _make_bucket_view(
    bucket: QuotaBucket | None,
    now: float,
    anchor_time: float | None = None,
) -> dict | None:
    if bucket is None:
        return None
    win_hint = bucket.window or bucket.bucket_id
    state = classify_bucket_timer_state(bucket, now=now, anchor_time=anchor_time)
    if state == "idle":
        timer_short = "idle"
        timer_long = "idle (wait msg)"
        ready = True
    elif state == "expired":
        timer_short = "ready"
        timer_long = "reset (ready)"
        ready = True
    else:
        timer_short = format_countdown(
            bucket.reset_time,
            now=now,
            long=False,
            anchor_time=anchor_time,
            window=win_hint,
            remaining_fraction=bucket.remaining_fraction,
        )
        timer_long = format_countdown(
            bucket.reset_time,
            now=now,
            long=True,
            anchor_time=anchor_time,
            window=win_hint,
            remaining_fraction=bucket.remaining_fraction,
        )
        if timer_short == "ready":
            state = "expired"
            timer_long = "reset (ready)"
            ready = True
        elif timer_short == "idle":
            state = "idle"
            timer_long = "idle (wait msg)"
            ready = True
        else:
            ready = False
    pct_exact = _fraction_to_pct_exact(bucket.remaining_fraction)
    return {
        "fraction": bucket.remaining_fraction,
        "pct": int(pct_exact),
        "pct_exact": pct_exact,
        "timer": timer_short,
        "timer_long": timer_long,
        "reset_time": bucket.reset_time,
        "timer_state": state,
        "ready": ready,
    }


def _fallback_gemini_bucket(quota: QuotaSummary, now: float) -> tuple[QuotaBucket | None, QuotaBucket | None]:
    models = quota.models or {}
    preferred = (
        "gemini-4-hydrogen-low",
        "gemini-4-hydrogen-medium",
        "gemini-4-hydrogen-high",
        "gemini-3-flash",
    )
    chosen = next((models[k] for k in preferred if k in models), None)
    if chosen is None:
        chosen = next(
            (v for k, v in models.items() if "gemini" in k.lower() and "image" not in k.lower()),
            None,
        )
    if not isinstance(chosen, dict):
        return None, None

    raw_frac = chosen.get("remaining_fraction")
    if isinstance(raw_frac, (int, float)) and not isinstance(raw_frac, bool):
        frac = max(0.0, min(1.0, float(raw_frac)))
    else:
        pct = chosen.get("percentage")
        if not isinstance(pct, (int, float)):
            return None, None
        frac = max(0.0, min(1.0, float(pct) / 100.0))

    reset_time = str(chosen.get("resetTime") or "").strip()
    ts = parse_iso_timestamp(reset_time)
    anchor = quota.fetched_at or now
    synthetic = QuotaBucket(
        bucket_id="gemini-model",
        window="5h" if (ts is None or ts - anchor <= 6 * 3600) else "weekly",
        remaining_fraction=frac,
        reset_time=reset_time,
    )
    if synthetic.window == "weekly":
        return None, synthetic
    return synthetic, None


def summarize_account_quotas(account: AccountRecord, now: float | None = None) -> dict:
    """Return compact 5h / weekly / 3p quota view for UI rendering."""
    current_now = time.time() if now is None else float(now)
    quota = account.quota
    if quota is None:
        return {
            "tier": "",
            "restricted": False,
            "g5h": None,
            "gwk": None,
            "p3_5h": None,
            "p3_wk": None,
        }

    tier = quota.subscription_tier
    restricted = quota.is_forbidden or ("restricted" in tier.lower())
    anchor = quota.fetched_at

    g5h: QuotaBucket | None = None
    gwk: QuotaBucket | None = None
    p3_5h: QuotaBucket | None = None
    p3_wk: QuotaBucket | None = None

    for b in quota.buckets:
        bid = b.bucket_id.lower()
        win = b.window.lower()
        gname = b.group_name.lower()
        is_3p = bid.startswith("3p") or "claude" in gname or "3p" in gname
        is_wk = "week" in win or "week" in bid or "7d" in win
        is_5h = "5h" in win or "5h" in bid
        if is_3p:
            if is_wk and p3_wk is None:
                p3_wk = b
            elif is_5h and p3_5h is None:
                p3_5h = b
        else:
            if is_wk and gwk is None:
                gwk = b
            elif is_5h and g5h is None:
                g5h = b

    if g5h is None and gwk is None and quota.models:
        g5h, gwk = _fallback_gemini_bucket(quota, current_now)

    return {
        "tier": tier,
        "restricted": restricted,
        "g5h": _make_bucket_view(g5h, current_now, anchor_time=anchor),
        "gwk": _make_bucket_view(gwk, current_now, anchor_time=anchor),
        "p3_5h": _make_bucket_view(p3_5h, current_now, anchor_time=anchor),
        "p3_wk": _make_bucket_view(p3_wk, current_now, anchor_time=anchor),
    }


def is_restricted_account(account: AccountRecord) -> bool:
    if account.status and account.status.lower() != "active":
        return True
    if account.quota is None:
        return False
    return account.quota.is_forbidden or ("restricted" in account.quota.subscription_tier.lower())


def pick_warmup_model(account: AccountRecord, preferred: str = DEFAULT_WARMUP_MODEL) -> str:
    models = account.quota.models if account.quota and account.quota.models else {}
    if not models or preferred in models:
        return preferred
    for key in sorted(models):
        if key.startswith("gemini-4-hydrogen"):
            return key
    for fallback in ("gemini-3-flash", "gemini-3.5-flash-lite", "gemini-3.1-flash-lite"):
        if fallback in models:
            return fallback
    for key in sorted(models):
        if "gemini" in key.lower() and "image" not in key.lower():
            return key
    return preferred


def find_warmup_candidates(
    accounts: list[AccountRecord],
    *,
    skip_restricted: bool = True,
    now: float | None = None,
    scope: str = "both",
) -> list[tuple[AccountRecord, list[str]]]:
    """Find accounts whose Gemini 5h or weekly bucket is at 100% with idle/expired timer."""
    current_now = time.time() if now is None else float(now)
    norm_scope = (scope or "both").strip().lower()
    candidates: list[tuple[AccountRecord, list[str]]] = []
    for acc in accounts:
        if skip_restricted and is_restricted_account(acc):
            continue
        summary = summarize_account_quotas(acc, now=current_now)
        reasons: list[str] = []
        if norm_scope in ("both", "5h") and summary["g5h"] and summary["g5h"]["ready"]:
            reasons.append("5h")
        if norm_scope in ("both", "weekly") and summary["gwk"] and summary["gwk"]["ready"]:
            reasons.append("weekly")
        if reasons:
            candidates.append((acc, reasons))
    return candidates


def pick_warmup_word(rng: random.Random | None = None) -> str:
    source = rng if rng is not None else random
    return source.choice(WARMUP_WORDS)


def send_warmup_ping(
    account: AccountRecord,
    *,
    model: str | None = None,
    prompt_word: str | None = None,
    timeout: float = 25.0,
    refresher: Callable = refresh_access_token,
    opener=urllib.request.urlopen,
) -> dict:
    """Send a minimal v1internal generation request to trigger the account's quota timer."""
    current = account
    if is_token_expired(current.token) and current.token.refresh_token:
        current = replace(current, token=refresher(current.token))

    project_id = current.token.project_id
    if not project_id:
        try:
            project_id, _ = fetch_project_context(
                current.token.access_token, timeout=timeout, opener=opener
            )
            if project_id:
                current = replace(current, token=replace(current.token, project_id=project_id))
        except Exception:
            pass

    chosen_model = model or pick_warmup_model(current)
    word = prompt_word if prompt_word is not None else pick_warmup_word()
    body: dict = {
        "requestId": f"agent/{int(time.time() * 1000)}/{uuid.uuid4().hex[:8]}",
        "model": chosen_model,
        "userAgent": "antigravity",
        "requestType": "agent",
        "enabledCreditTypes": ["GOOGLE_ONE_AI"],
        "request": {
            "generationConfig": {
                "temperature": 0,
                "topK": 40,
                "topP": 1,
                "maxOutputTokens": 16,
            },
            "contents": [{"role": "user", "parts": [{"text": word}]}],
        },
    }
    if project_id:
        body["project"] = project_id

    last_err = "Warmup request failed"
    for base in INTERNAL_GENERATE_BASES:
        for suffix, is_stream in ((":streamGenerateContent?alt=sse", True), (":generateContent", False)):
            url = f"{base}{suffix}"
            try:
                status, detail = _post_json(
                    url,
                    current.token.access_token,
                    body,
                    CONTENT_USER_AGENT,
                    timeout=timeout,
                    opener=opener,
                    stream=is_stream,
                )
            except urllib.error.URLError as exc:
                last_err = f"Network error: {exc.reason}"
                continue

            if status == 401 and current.token.refresh_token:
                current = replace(current, token=refresher(current.token))
                status, detail = _post_json(
                    url,
                    current.token.access_token,
                    body,
                    CONTENT_USER_AGENT,
                    timeout=timeout,
                    opener=opener,
                    stream=is_stream,
                )

            if 200 <= status < 300:
                return {
                    "account": current,
                    "email": current.email,
                    "model": chosen_model,
                    "prompt": word,
                    "status": status,
                }
            last_err = f"HTTP {status}: {str(detail)[:160]}"
            if status in (401, 403, 429):
                raise RuntimeError(last_err)
    raise RuntimeError(last_err)
