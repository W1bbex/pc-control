#!/usr/bin/env python3
"""Pure formatting, masking, and icon helpers for Antigravity Telegram UI."""

from __future__ import annotations

import hashlib
import html
import math
from typing import Any

from .ui_icons import ICONS

_TG_EMOJI_FALLBACKS: dict[str, str] = {
    "app_antigravity": "\U0001f4f1",
    "apps": "\U0001f4f1",
    "pc": "\U0001f4bb",
    "user": "\U0001f464",
    "clock": "\U0001f552",
    "chart": "\U0001f4ca",
    "gear": "\u2699\ufe0f",
    "refresh": "\U0001f504",
    "wave": "\u26a1",
    "wifi": "\U0001f310",
    "terminal": "\U0001f4bb",
    "folder": "\U0001f4c1",
    "check": "\u2705",
    "cross": "\u274c",
    "status_active": "\U0001f7e2",
    "status_inactive": "\U0001f534",
    "status_warning": "\u26a0\ufe0f",
    "dot": "\u26aa",
}


def tg_icon(key: str, fallback: str = "\u26aa") -> str:
    """Return an adaptive <tg-emoji> HTML tag with a valid Unicode emoji fallback."""
    emoji_id = ICONS.get(key)
    if emoji_id:
        safe_id = html.escape(str(emoji_id), quote=True)
        fb = _TG_EMOJI_FALLBACKS.get(key, fallback)
        return f'<tg-emoji emoji-id="{safe_id}">{html.escape(fb, quote=False)}</tg-emoji>'
    return "•"


def mask_token(local: str) -> str:
    if len(local) <= 2:
        return f"{local[:1]}***"
    if len(local) <= 4:
        return f"{local[:1]}***{local[-1:]}"
    return f"{local[:2]}***{local[-2:]}"


def mask_email(email: str, mode: str = "full", *, name: str = "") -> str:
    """Format an email address according to privacy mode ('full', 'masked', 'name')."""
    norm = (mode or "full").strip().lower()
    if norm == "name":
        clean_name = (name or "").strip()
        return clean_name if clean_name else "***"
    if norm == "masked":
        clean = (email or "").strip()
        if not clean:
            return ""
        if "@" in clean:
            local, domain = clean.split("@", 1)
            return f"{mask_token(local)}@{domain}"
        return mask_token(clean)
    return email or ""


def hash_account_id(acc_id: str) -> str:
    """Return short deterministic SHA-256 prefix for callback_data account references."""
    return hashlib.sha256(str(acc_id or "").encode("utf-8")).hexdigest()[:16]


def encode_account_ref(acc_id: str) -> str:
    """Encode account ID for <=64-byte Telegram callback_data."""
    raw = str(acc_id or "")
    if len(f"ag_switch:classic:{raw}".encode()) <= 64:
        return raw
    return "#" + hash_account_id(raw)


def resolve_acc_from_data(data: dict[str, Any], account_ref: str) -> dict[str, Any] | None:
    accounts = data.get("accounts") if isinstance(data, dict) else None
    if not isinstance(accounts, list):
        return None
    ref = str(account_ref or "")
    if ref.startswith("#"):
        target_hash = ref[1:]
        for acc in accounts:
            if not isinstance(acc, dict):
                continue
            raw_id = str(acc.get("id") or "")
            if hash_account_id(raw_id) == target_hash:
                return acc
    for acc in accounts:
        if not isinstance(acc, dict):
            continue
        if str(acc.get("id") or "") == ref or str(acc.get("email") or "").lower() == ref.lower():
            return acc
    return None


def format_account_label(acc: dict[str, Any], accounts: list[dict[str, Any]], email_mode: str = "full") -> str:
    """Return readable display label, disambiguating duplicate names without leaking masked emails."""
    raw_email = str(acc.get("email") or "").strip()
    raw_name = str(acc.get("name") or "").strip()
    base_name = raw_name or (raw_email.split("@")[0] if "@" in raw_email else "Без имени")

    norm_target = base_name.casefold()
    same_name_count = 0
    for other in accounts or ():
        if not isinstance(other, dict):
            continue
        o_email = str(other.get("email") or "").strip()
        o_name = str(other.get("name") or "").strip() or (
            o_email.split("@")[0] if "@" in o_email else "Без имени"
        )
        if o_name.casefold() == norm_target:
            same_name_count += 1

    if same_name_count > 1 and raw_email:
        shown = mask_email(raw_email, email_mode, name=base_name)
        if email_mode == "name":
            return f"{base_name} ({mask_token(raw_email.split('@')[0])})"
        local_part = shown.split("@")[0] if "@" in shown else shown
        if local_part and local_part.casefold() != norm_target:
            return f"{base_name} ({local_part})"
        return f"{base_name} ({shown})"
    return base_name


def short_tier(tier: str, restricted: bool) -> str:
    low = (tier or "").lower()
    if restricted or "restricted" in low:
        return "Restricted"
    if low == "ultra-trial":
        return "Ultra · Trial"
    if "ultra" in low:
        return "Ultra"
    if low == "pro-trial" or "trial" in low:
        return "Pro · Trial"
    if "pro" in low:
        return "Pro"
    if "free" in low:
        return "Free"
    return (tier or "")[:14]


def spaced_timer(timer: str) -> str:
    if not timer or timer in ("idle", "ready"):
        return timer
    for sep in ("d", "h"):
        if sep in timer and f"{sep} " not in timer:
            head, tail = timer.split(sep, 1)
            if tail:
                return f"{head}{sep} {tail}"
    return timer


def format_pct(pct_exact: float, exact_percent: bool = True) -> str:
    if exact_percent:
        return "100%" if pct_exact >= 100.0 else f"{pct_exact:.2f}%"
    if pct_exact >= 100.0:
        return "100%"
    if 0 < pct_exact < 1:
        return "<1%"
    if 99 < pct_exact < 100:
        return ">99%"
    return f"{pct_exact:.0f}%"


def safe_float(value: Any, default: float | None = None) -> float | None:
    if value is None or isinstance(value, bool):
        return default
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    return parsed if math.isfinite(parsed) else default


def format_bucket_text(bucket: Any, *, exact_percent: bool = True, compact: bool = False) -> str:
    if not isinstance(bucket, dict):
        return "--"
    pct_val = safe_float(bucket.get("pct_exact"))
    if pct_val is None:
        pct_val = safe_float(bucket.get("pct"))
    if pct_val is None:
        return "--"
    pct_str = format_pct(max(0.0, min(100.0, pct_val)), exact_percent=exact_percent)

    state = str(bucket.get("timer_state") or "").lower()
    raw_timer = str(bucket.get("timer") or "")
    if state == "idle" or raw_timer == "idle":
        return f"{pct_str} Idle" if compact else f"{pct_str} (Idle · ждет соо)"
    if state == "expired" or raw_timer == "ready":
        return f"{pct_str} Reset" if compact else f"{pct_str} (Reset ready)"
    if raw_timer:
        return f"{pct_str} ({spaced_timer(raw_timer)})"
    return pct_str


def format_age(stamp: Any, now: float) -> str:
    ts = safe_float(stamp)
    if ts is None or not 0 < ts <= now:
        return "Кэш квот"
    seconds = int(now - ts)
    for interval, unit in ((86400, "д"), (3600, "ч"), (60, "мин")):
        if seconds >= interval:
            return f"Обновлено {seconds // interval} {unit} назад"
    return "Обновлено только что"


def truncate_raw(text: str, max_len: int) -> str:
    """Slice plain text before HTML escaping and tag wrapping to preserve valid markup."""
    if len(text) <= max_len:
        return text
    if max_len <= 1:
        return text[:max_len]
    return text[: max_len - 1].rstrip() + "…"


def notice_block(notice: str) -> str:
    clean = (notice or "").strip()
    if not clean:
        return ""
    return f"{tg_icon('check')} <i>{html.escape(truncate_raw(clean, 400), quote=False)}</i>\n\n"


def settings_from_data(data: dict[str, Any]) -> dict[str, Any]:
    raw = data.get("settings") if isinstance(data, dict) else None
    cfg = raw if isinstance(raw, dict) else {}
    return {
        "auto_refresh": bool(cfg.get("auto_refresh", True)),
        "refresh_interval_min": int(cfg.get("refresh_interval_min", 5) or 5),
        "refresh_on_startup": bool(cfg.get("refresh_on_startup", True)),
        "auto_warmup": bool(cfg.get("auto_warmup", False)),
        "warmup_scope": str(cfg.get("warmup_scope", "both") or "both"),
        "skip_restricted": bool(cfg.get("skip_restricted", True)),
        "email_display": str(cfg.get("email_display", "full") or "full"),
        "default_target": str(cfg.get("default_target", "ask") or "ask"),
        "auto_close_clients": bool(cfg.get("auto_close_clients", True)),
        "show_3p_quotas": bool(cfg.get("show_3p_quotas", False)),
        "exact_percent": bool(cfg.get("exact_percent", True)),
    }
