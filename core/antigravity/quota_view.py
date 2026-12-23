"""Pure Quota Projection, Countdown Formatting, and Warmup Candidate Selection."""

from __future__ import annotations

import math
import random
import time
from datetime import datetime
from typing import Any

from core.antigravity.models import AccountRecord, QuotaBucket, QuotaSummary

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


def fraction_to_pct_exact(fraction: float) -> float:
    """Convert [0, 1] fraction to percentage without falsely rounding <1.0 up to 100.00%."""
    raw = float(fraction)
    if not math.isfinite(raw):
        return 0.0
    clamped = max(0.0, min(1.0, raw))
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


def _classify_cross_poll_drift(
    cur_ts: float | None,
    cur_now: float,
    ref: float,
    prev_bucket: QuotaBucket | None,
    prev_fetched_at: int | None,
) -> str | None:
    if prev_bucket is None or prev_fetched_at is None:
        return None
    prev_ts = parse_iso_timestamp(prev_bucket.reset_time)
    elapsed = ref - float(prev_fetched_at)
    if prev_ts is None or cur_ts is None or elapsed < 45:
        return None
    drift = cur_ts - prev_ts
    if drift >= 30:
        return "idle"
    if abs(drift) <= 25:
        return "expired" if cur_ts <= cur_now else "running"
    return None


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
        return "expired" if (cur_ts is not None and cur_ts <= cur_now) else "running"

    drift_state = _classify_cross_poll_drift(cur_ts, cur_now, ref, prev_bucket, prev_fetched_at)
    if drift_state is not None:
        return drift_state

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
    return "expired" if (cur_ts is None or cur_ts <= cur_now) else "running"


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
    if days > 0:
        return f"{days}d {hrs:02d}h {mins:02d}m" if long else f"{days}d{hrs:02d}h"
    if hours > 0:
        return f"{hours}h {mins:02d}m" if long else f"{hours}h{mins:02d}m"
    return f"{max(1, mins)}m"


def _resolve_running_timers(
    bucket: QuotaBucket,
    now: float,
    anchor_time: float | None,
) -> tuple[str, str, str, bool]:
    win_hint = bucket.window or bucket.bucket_id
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
        return "expired", "ready", "reset (ready)", True
    if timer_short == "idle":
        return "idle", "idle", "idle (wait msg)", True
    return "running", timer_short, timer_long, False


def make_bucket_view(
    bucket: QuotaBucket | None,
    now: float,
    anchor_time: float | None = None,
) -> dict[str, Any] | None:
    if bucket is None:
        return None
    state = classify_bucket_timer_state(bucket, now=now, anchor_time=anchor_time)
    if state == "idle":
        timer_short, timer_long, ready = "idle", "idle (wait msg)", True
    elif state == "expired":
        timer_short, timer_long, ready = "ready", "reset (ready)", True
    else:
        state, timer_short, timer_long, ready = _resolve_running_timers(bucket, now, anchor_time)

    pct_exact = fraction_to_pct_exact(bucket.remaining_fraction)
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


def _extract_model_fraction(chosen: dict[str, Any]) -> float | None:
    raw_frac = chosen.get("remaining_fraction")
    if isinstance(raw_frac, (int, float)) and not isinstance(raw_frac, bool) and math.isfinite(raw_frac):
        return max(0.0, min(1.0, float(raw_frac)))
    pct = chosen.get("percentage")
    if isinstance(pct, (int, float)) and not isinstance(pct, bool) and math.isfinite(pct):
        return max(0.0, min(1.0, float(pct) / 100.0))
    return None


def fallback_gemini_bucket(quota: QuotaSummary, now: float) -> tuple[QuotaBucket | None, QuotaBucket | None]:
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
    frac = _extract_model_fraction(chosen)
    if frac is None:
        return None, None

    reset_time = str(chosen.get("resetTime") or "").strip()
    ts = parse_iso_timestamp(reset_time)
    anchor = quota.fetched_at or now
    synthetic = QuotaBucket(
        bucket_id="gemini-model",
        window="5h" if (ts is None or ts - anchor <= 6 * 3600) else "weekly",
        remaining_fraction=frac,
        reset_time=reset_time,
    )
    return (None, synthetic) if synthetic.window == "weekly" else (synthetic, None)


def _bucket_slot(bucket: QuotaBucket) -> tuple[bool, str] | None:
    bid = bucket.bucket_id.lower()
    win = bucket.window.lower()
    gname = bucket.group_name.lower()
    is_3p = bid.startswith("3p") or "claude" in gname or "3p" in gname
    if "week" in win or "week" in bid or "7d" in win:
        return (is_3p, "wk")
    if "5h" in win or "5h" in bid:
        return (is_3p, "5h")
    return None


def _classify_quota_buckets(
    buckets: tuple[QuotaBucket, ...],
) -> tuple[QuotaBucket | None, QuotaBucket | None, QuotaBucket | None, QuotaBucket | None]:
    slots: dict[tuple[bool, str], QuotaBucket] = {}
    for bucket in buckets:
        slot = _bucket_slot(bucket)
        if slot is not None and slot not in slots:
            slots[slot] = bucket
    return (
        slots.get((False, "5h")),
        slots.get((False, "wk")),
        slots.get((True, "5h")),
        slots.get((True, "wk")),
    )


def summarize_account_quotas(account: AccountRecord, now: float | None = None) -> dict[str, Any]:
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
    g5h, gwk, p3_5h, p3_wk = _classify_quota_buckets(quota.buckets)
    if g5h is None and gwk is None and quota.models:
        g5h, gwk = fallback_gemini_bucket(quota, current_now)

    return {
        "tier": tier,
        "restricted": restricted,
        "g5h": make_bucket_view(g5h, current_now, anchor_time=anchor),
        "gwk": make_bucket_view(gwk, current_now, anchor_time=anchor),
        "p3_5h": make_bucket_view(p3_5h, current_now, anchor_time=anchor),
        "p3_wk": make_bucket_view(p3_wk, current_now, anchor_time=anchor),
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
