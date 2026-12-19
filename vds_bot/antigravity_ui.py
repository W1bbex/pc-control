#!/usr/bin/env python3
"""Clean Telegram UI builders for Antigravity accounts, live quotas, warmup, and settings.

Strictly follows the tg-bot-ui standard:
- Zero standalone Unicode emojis outside <tg-emoji> fallback tags.
- Adaptive custom emoji icons via ICONS registry.
- Semantically styled inline buttons (primary / success / danger).
- Box-drawing hierarchy (├, └) and middle-dot separators (·).
"""

from __future__ import annotations

import hashlib
import html
import math
import time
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


def _mask_token(local: str) -> str:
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
            return f"{_mask_token(local)}@{domain}"
        return _mask_token(clean)
    return email or ""


def hash_account_id(acc_id: str) -> str:
    """Return short deterministic SHA-256 prefix for callback_data account references."""
    return hashlib.sha256(str(acc_id or "").encode("utf-8")).hexdigest()[:16]


def encode_account_ref(acc_id: str) -> str:
    """Encode account ID for <=64-byte Telegram callback_data."""
    raw = str(acc_id or "")
    if len(f"ag_switch:classic:{raw}".encode("utf-8")) <= 64:
        return raw
    return "#" + hash_account_id(raw)


def _resolve_acc_from_data(data: dict, account_ref: str) -> dict | None:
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


def format_account_label(acc: dict, accounts: list, email_mode: str = "full") -> str:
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
            return f"{base_name} ({_mask_token(raw_email.split('@')[0])})"
        local_part = shown.split("@")[0] if "@" in shown else shown
        if local_part and local_part.casefold() != norm_target:
            return f"{base_name} ({local_part})"
        return f"{base_name} ({shown})"
    return base_name


def _short_tier(tier: str, restricted: bool) -> str:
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


def _spaced_timer(timer: str) -> str:
    if not timer or timer in ("idle", "ready"):
        return timer
    for sep in ("d", "h"):
        if sep in timer and f"{sep} " not in timer:
            head, tail = timer.split(sep, 1)
            if tail:
                return f"{head}{sep} {tail}"
    return timer


def _format_pct(pct_exact: float, exact_percent: bool = True) -> str:
    if exact_percent:
        return "100%" if pct_exact >= 100.0 else f"{pct_exact:.2f}%"
    if pct_exact >= 100.0:
        return "100%"
    if 0 < pct_exact < 1:
        return "<1%"
    if 99 < pct_exact < 100:
        return ">99%"
    return f"{pct_exact:.0f}%"


def _safe_float(value: Any, default: float | None = None) -> float | None:
    if value is None or isinstance(value, bool):
        return default
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    return parsed if math.isfinite(parsed) else default


def _format_bucket_text(bucket: Any, *, exact_percent: bool = True, compact: bool = False) -> str:
    if not isinstance(bucket, dict):
        return "--"
    pct_val = _safe_float(bucket.get("pct_exact"))
    if pct_val is None:
        pct_val = _safe_float(bucket.get("pct"))
    if pct_val is None:
        return "--"
    pct_str = _format_pct(max(0.0, min(100.0, pct_val)), exact_percent=exact_percent)

    state = str(bucket.get("timer_state") or "").lower()
    raw_timer = str(bucket.get("timer") or "")
    if state == "idle" or raw_timer == "idle":
        return f"{pct_str} Idle" if compact else f"{pct_str} (Idle · ждет соо)"
    if state == "expired" or raw_timer == "ready":
        return f"{pct_str} Reset" if compact else f"{pct_str} (Reset ready)"
    if raw_timer:
        return f"{pct_str} ({_spaced_timer(raw_timer)})"
    return pct_str


def _format_age(stamp: Any, now: float) -> str:
    ts = _safe_float(stamp)
    if ts is None or not 0 < ts <= now:
        return "Кэш квот"
    seconds = int(now - ts)
    for interval, unit in ((86400, "д"), (3600, "ч"), (60, "мин")):
        if seconds >= interval:
            return f"Обновлено {seconds // interval} {unit} назад"
    return "Обновлено только что"


def _notice_block(notice: str) -> str:
    clean = (notice or "").strip()
    if not clean:
        return ""
    return f"{tg_icon('check')} <i>{html.escape(clean, quote=False)}</i>\n\n"


def _settings_from_data(data: dict) -> dict[str, Any]:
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


def _build_active_clients_lines(
    payload: dict[str, Any],
    accounts: list[dict[str, Any]],
    detected: dict[str, Any],
    *,
    email_mode: str,
    is_running: bool,
    auto_warmup: bool,
    now: float,
) -> list[str]:
    vault_email = detected.get("credential_store")
    ide_email = detected.get("ide")
    agy_email = detected.get("agy")
    active = payload.get("active") if isinstance(payload.get("active"), dict) else None
    if not vault_email and not ide_email and active:
        ide_email = active.get("email")

    def _fmt_client_email(raw_val: Any) -> str:
        if not raw_val:
            return "—"
        e_str = str(raw_val)
        matched = next((a for a in accounts if str(a.get("email") or "").lower() == e_str.lower()), None)
        shown = mask_email(e_str, email_mode, name=str(matched.get("name") or "") if matched else "")
        return f"<code>{html.escape(shown, quote=False)}</code>"

    lines = [f"{tg_icon('pc')} <b>Активные клиенты</b>"]
    ide_state = "Запущена" if is_running else "Остановлена"
    client_rows: list[tuple[str, str]] = [
        ("Vault / 2.0", _fmt_client_email(vault_email)),
        ("IDE", f"{_fmt_client_email(ide_email)} · {ide_state}"),
    ]
    if agy_email and str(agy_email).lower() != str(vault_email or "").lower():
        client_rows.append(("CLI agy", _fmt_client_email(agy_email)))
    for idx, (c_label, c_val) in enumerate(client_rows):
        branch = "└" if idx == len(client_rows) - 1 else "├"
        lines.append(f" {branch} <b>{c_label}:</b> {c_val}")

    sync_str = (
        "Идет обновление квот..."
        if payload.get("syncing")
        else _format_age(payload.get("last_sync_at"), now)
    )
    ping_state = "Авто-пинг ВКЛ" if auto_warmup else "Авто-пинг ВЫКЛ"
    lines.append(f"{tg_icon('clock')} <i>{html.escape(sync_str, quote=False)} · {ping_state}</i>")
    if payload.get("last_warmup_event"):
        lines.append(f" └ <i>Последний пинг: {html.escape(str(payload['last_warmup_event']), quote=False)}</i>")
    lines.append("")
    return lines


def _format_overview_account_block(
    acc: dict[str, Any],
    accounts: list[dict[str, Any]],
    *,
    email_mode: str,
    exact_pct: bool,
) -> str:
    is_active = bool(acc.get("is_active"))
    restricted = bool(acc.get("restricted"))
    tier = _short_tier(str(acc.get("tier") or acc.get("subscription_tier") or ""), restricted)
    icon = tg_icon("status_active" if is_active else ("status_inactive" if restricted else "dot"))
    label = format_account_label(acc, accounts, email_mode=email_mode)
    tier_part = f" <code>[{html.escape(tier, quote=False)}]</code>" if tier else ""
    active_part = " <b>(активен)</b>" if is_active else ""

    raw_email = str(acc.get("email") or "").strip()
    email_part = ""
    if email_mode != "name" and raw_email:
        shown_e = mask_email(raw_email, email_mode, name=label)
        email_part = f" · <code>{html.escape(shown_e, quote=False)}</code>"

    if restricted:
        quota_str = "Аккаунт ограничен Google"
    elif acc.get("g5h") is not None or acc.get("gwk") is not None:
        q5 = _format_bucket_text(acc.get("g5h"), exact_percent=exact_pct, compact=True)
        qw = _format_bucket_text(acc.get("gwk"), exact_percent=exact_pct, compact=True)
        quota_str = f"5h <code>{html.escape(q5, quote=False)}</code> · Wk <code>{html.escape(qw, quote=False)}</code>"
    elif acc.get("min_quota") is not None and acc.get("has_quota_data", True):
        quota_str = f"квота <b>{html.escape(str(acc.get('min_quota')), quote=False)}%</b>"
    else:
        quota_str = "нет данных"

    return f"{icon} <b>{html.escape(label, quote=False)}</b>{tier_part}{active_part}{email_part}\n   {quota_str}"


def antigravity_card_text(data: dict, notice: str = "") -> str:
    """Build compact HTML overview card with active clients, live quotas, and accounts list."""
    payload = data if isinstance(data, dict) else {}
    raw_accounts = payload.get("accounts")
    accounts = [a for a in raw_accounts if isinstance(a, dict)] if isinstance(raw_accounts, list) else []
    cfg = _settings_from_data(payload)
    raw_detected = payload.get("detected")
    detected: dict[str, Any] = raw_detected if isinstance(raw_detected, dict) else {}

    lines: list[str] = [
        f"{tg_icon('app_antigravity')} <b>Antigravity · Аккаунты и квоты</b>",
        "",
    ]
    if notice:
        lines.append(_notice_block(notice).rstrip())
        lines.append("")

    if not accounts:
        lines.append("<i>Список аккаунтов пуст или не удалось прочитать базу.</i>")
        return "\n".join(lines)

    lines.extend(
        _build_active_clients_lines(
            payload,
            accounts,
            detected,
            email_mode=cfg["email_display"],
            is_running=bool(payload.get("is_running", False)),
            auto_warmup=cfg["auto_warmup"],
            now=time.time(),
        )
    )
    lines.append(f"{tg_icon('user')} <b>Аккаунты ({len(accounts)})</b>")
    account_blocks = [
        _format_overview_account_block(
            acc, accounts, email_mode=cfg["email_display"], exact_pct=cfg["exact_percent"]
        )
        for acc in accounts
    ]

    footer = "\n<i>Выберите аккаунт ниже для переключения или просмотра:</i>"
    header_len = sum(len(ln) + 1 for ln in lines)
    kept_blocks: list[str] = []
    cur_len = header_len + len(footer)
    for block in account_blocks:
        if cur_len + len(block) + 2 > 3950:
            break
        kept_blocks.append(block)
        cur_len += len(block) + 1

    if len(kept_blocks) < len(account_blocks):
        omitted = len(account_blocks) - len(kept_blocks)
        note_line = f"<i>...и ещё {omitted} аккаунт(ов)</i>"
        if cur_len + len(note_line) + 1 <= 3980:
            kept_blocks.append(note_line)

    lines.extend(kept_blocks)
    lines.append(footer.lstrip("\n"))
    return "\n".join(lines)[:4000]


def _format_account_button_stat(acc: dict[str, Any]) -> str:
    if acc.get("restricted"):
        return "Restricted"
    if acc.get("g5h") or acc.get("gwk"):
        g5 = acc.get("g5h") or {}
        gw = acc.get("gwk") or {}
        p5 = g5.get("pct")
        pw = gw.get("pct")
        p5_s = _format_pct(float(g5.get("pct_exact", p5 or 0)), exact_percent=False) if p5 is not None else "--"
        pw_s = _format_pct(float(gw.get("pct_exact", pw or 0)), exact_percent=False) if pw is not None else "--"
        return f"5h {p5_s} · Wk {pw_s}"
    if acc.get("has_quota_data", True) and acc.get("min_quota") is not None:
        return f"{acc.get('min_quota')}%"
    return "н/д"


def _build_account_button(
    acc: dict[str, Any],
    accounts: list[dict[str, Any]],
    *,
    email_mode: str,
    default_target: str,
) -> dict[str, Any]:
    is_active = bool(acc.get("is_active"))
    restricted = bool(acc.get("restricted"))
    acc_id = str(acc.get("id") or "")
    ref = encode_account_ref(acc_id)
    name = format_account_label(acc, accounts, email_mode=email_mode)
    cb_data = f"ag_switch:default:{ref}" if default_target != "ask" else f"ag_account:{ref}"
    if len(cb_data.encode("utf-8")) > 64:
        cb_data = f"ag_account:#{hash_account_id(acc_id)}"

    if is_active:
        btn: dict[str, Any] = {
            "text": f"{name} (Активен)",
            "style": "success",
            "callback_data": cb_data if default_target == "ask" else "ag_noop",
        }
        icon = ICONS.get("check")
    else:
        btn = {
            "text": f"{name} · {_format_account_button_stat(acc)}",
            "style": "danger" if restricted else "primary",
            "callback_data": cb_data,
        }
        icon = ICONS.get("user")
    if icon:
        btn["icon_custom_emoji_id"] = icon
    return btn


def _icon_button(text: str, callback_data: str, icon_key: str, *, style: str | None = None) -> dict[str, Any]:
    btn: dict[str, Any] = {"text": text, "callback_data": callback_data}
    if style is not None:
        btn["style"] = style
    icon = ICONS.get(icon_key)
    if icon:
        btn["icon_custom_emoji_id"] = icon
    return btn


def antigravity_card_markup(data: dict) -> dict:
    """Build inline keyboard for the unified Antigravity hub card."""
    payload = data if isinstance(data, dict) else {}
    raw_accounts = payload.get("accounts")
    accounts = [a for a in raw_accounts if isinstance(a, dict)] if isinstance(raw_accounts, list) else []
    cfg = _settings_from_data(payload)

    rows: list[list[dict[str, Any]]] = [
        [
            _build_account_button(
                acc,
                accounts,
                email_mode=cfg["email_display"],
                default_target=cfg["default_target"],
            )
        ]
        for acc in accounts[:25]
    ]
    if len(accounts) > 25:
        rows.append([
            {
                "text": f"Показаны 25 из {len(accounts)} аккаунтов",
                "callback_data": "ag_overflow_info",
            }
        ])

    rows.append([
        _icon_button("Live-квоты", "ag_refresh_live", "refresh", style="primary"),
        _icon_button("Прогрев", "ag_warmup", "wave", style="primary"),
    ])
    rows.append([
        _icon_button("Настройки", "ag_settings", "gear", style="primary"),
        _icon_button("Лечение AG & VPN", "ag_heal", "wifi", style="primary"),
    ])
    rows.append([
        _icon_button("Рестарт IDE", "ag_restart", "terminal"),
        _icon_button("Меню", "menu", "back"),
    ])
    return {"inline_keyboard": rows}


def antigravity_account_text(data: dict, account_ref: str, notice: str = "") -> str:
    """Build detail card text for a single selected Antigravity account."""
    payload = data if isinstance(data, dict) else {}
    acc = _resolve_acc_from_data(payload, account_ref)
    if acc is None:
        return antigravity_card_text(payload, notice=notice or "Аккаунт не найден в кэше.")

    cfg = _settings_from_data(payload)
    email_mode = cfg["email_display"]
    exact_pct = cfg["exact_percent"]
    name = str(acc.get("name") or acc.get("email") or "Аккаунт")
    raw_email = str(acc.get("email") or "")
    shown_email = mask_email(raw_email, email_mode, name=name) if raw_email else "—"
    restricted = bool(acc.get("restricted"))
    tier = _short_tier(str(acc.get("tier") or ""), restricted)
    clients = acc.get("active_clients") or ()
    clients_str = ", ".join(str(c) for c in clients) if clients else "не активен"

    lines: list[str] = [
        f"{tg_icon('user')} <b>{html.escape(name, quote=False)}</b>",
        "",
    ]
    if notice:
        lines.append(_notice_block(notice).rstrip())
        lines.append("")

    lines.append(f" ├ <b>Почта:</b> <code>{html.escape(shown_email, quote=False)}</code>")
    lines.append(f" ├ <b>Тариф:</b> <code>{html.escape(tier or '—', quote=False)}</code>")
    lines.append(f" └ <b>Активен в:</b> {html.escape(clients_str, quote=False)}")
    lines.append("")

    if restricted:
        lines.append(f"{tg_icon('status_inactive')} <b>Аккаунт ограничен Google</b>")
    else:
        g5h_text = _format_bucket_text(acc.get("g5h"), exact_percent=exact_pct, compact=False)
        gwk_text = _format_bucket_text(acc.get("gwk"), exact_percent=exact_pct, compact=False)
        lines.append(f"{tg_icon('chart')} <b>Квоты Gemini</b>")
        lines.append(f" ├ <b>5h:</b> <code>{html.escape(g5h_text, quote=False)}</code>")
        lines.append(f" └ <b>Wk:</b> <code>{html.escape(gwk_text, quote=False)}</code>")
        if cfg["show_3p_quotas"] and (acc.get("p3_5h") or acc.get("p3_wk")):
            p3_5 = _format_bucket_text(acc.get("p3_5h"), exact_percent=exact_pct, compact=False)
            p3_w = _format_bucket_text(acc.get("p3_wk"), exact_percent=exact_pct, compact=False)
            lines.append("")
            lines.append(f"{tg_icon('chart')} <b>Квоты Claude &amp; GPT</b>")
            lines.append(f" ├ <b>5h:</b> <code>{html.escape(p3_5, quote=False)}</code>")
            lines.append(f" └ <b>Wk:</b> <code>{html.escape(p3_w, quote=False)}</code>")

    lines.append("")
    lines.append("<i>Выберите клиент для переключения или отправьте тест-пинг:</i>")
    return "\n".join(lines)[:4000]


def antigravity_account_markup(data: dict, account_ref: str) -> dict:
    """Build inline keyboard for selecting switch target or pinging a single account."""
    payload = data if isinstance(data, dict) else {}
    acc = _resolve_acc_from_data(payload, account_ref)
    if acc is None:
        return antigravity_card_markup(payload)

    ref = encode_account_ref(str(acc.get("id") or account_ref))
    check_icon = ICONS.get("check")
    pc_icon = ICONS.get("pc")
    apps_icon = ICONS.get("apps")
    term_icon = ICONS.get("terminal")
    wave_icon = ICONS.get("wave")
    back_icon = ICONS.get("back")

    hero_btn: dict[str, Any] = {
        "text": "Все клиенты (IDE + 2.0 + CLI)",
        "style": "success",
        "callback_data": f"ag_switch:all:{ref}",
    }
    if check_icon:
        hero_btn["icon_custom_emoji_id"] = check_icon

    row_clients: list[dict[str, Any]] = [
        {"text": "Antigravity 2.0", "style": "primary", "callback_data": f"ag_switch:classic:{ref}"},
        {"text": "Antigravity IDE", "style": "primary", "callback_data": f"ag_switch:ide:{ref}"},
    ]
    if pc_icon:
        row_clients[0]["icon_custom_emoji_id"] = pc_icon
    if apps_icon:
        row_clients[1]["icon_custom_emoji_id"] = apps_icon

    row_extra: list[dict[str, Any]] = [
        {"text": "CLI agy", "style": "primary", "callback_data": f"ag_switch:agy:{ref}"},
        {"text": "Тест-пинг", "style": "primary", "callback_data": f"ag_ping:{ref}"},
    ]
    if term_icon:
        row_extra[0]["icon_custom_emoji_id"] = term_icon
    if wave_icon:
        row_extra[1]["icon_custom_emoji_id"] = wave_icon

    back_btn: dict[str, Any] = {"text": "Назад к списку", "callback_data": "ag_back_list"}
    if back_icon:
        back_btn["icon_custom_emoji_id"] = back_icon

    return {"inline_keyboard": [[hero_btn], row_clients, row_extra, [back_btn]]}


def antigravity_settings_text(data: dict, notice: str = "") -> str:
    """Build settings summary text for Antigravity subsystem."""
    payload = data if isinstance(data, dict) else {}
    cfg = _settings_from_data(payload)

    scope_labels = {"both": "5h + Weekly", "5h": "Только 5h", "weekly": "Только Weekly"}
    email_labels = {"full": "Полные", "masked": "Маска (a***b)", "name": "Только имена"}
    target_labels = {
        "ask": "Спрашивать",
        "all": "Все клиенты",
        "ide": "IDE",
        "classic": "Antigravity 2.0",
        "agy": "CLI agy",
    }
    def on_off(v: bool) -> str:
        return "ВКЛ" if v else "ВЫКЛ"

    lines = [
        f"{tg_icon('gear')} <b>Antigravity · Настройки</b>",
        "",
    ]
    if notice:
        lines.append(_notice_block(notice).rstrip())
        lines.append("")

    rows = [
        ("Авто-обновление квот", f"{on_off(cfg['auto_refresh'])} ({cfg['refresh_interval_min']} мин)"),
        ("Авто-пинг (прогрев)", f"{on_off(cfg['auto_warmup'])} ({scope_labels.get(cfg['warmup_scope'], cfg['warmup_scope'])})"),
        ("Пропуск Restricted", on_off(cfg["skip_restricted"])),
        ("Отображение почт", email_labels.get(cfg["email_display"], cfg["email_display"])),
        ("Клиент по умолчанию", target_labels.get(cfg["default_target"], cfg["default_target"])),
        ("Закрывать клиент при свитче", on_off(cfg["auto_close_clients"])),
        ("Точные проценты (99.98%)", on_off(cfg["exact_percent"])),
        ("Квоты Claude & GPT (3p)", on_off(cfg["show_3p_quotas"])),
    ]
    for idx, (label, val) in enumerate(rows):
        branch = "└" if idx == len(rows) - 1 else "├"
        lines.append(f" {branch} <b>{label}:</b> <code>{html.escape(str(val), quote=False)}</code>")

    lines.append("")
    lines.append("<i>Нажмите на параметр, чтобы переключить (сохраняется на ПК):</i>")
    return "\n".join(lines)[:4000]


def antigravity_settings_markup(data: dict) -> dict:
    """Build inline keyboard for toggling persistent Antigravity settings."""
    payload = data if isinstance(data, dict) else {}
    cfg = _settings_from_data(payload)

    scope_short = {"both": "5h+Wk", "5h": "5h", "weekly": "Wk"}
    email_short = {"full": "Полные", "masked": "Маска", "name": "Имена"}
    target_short = {"ask": "Спрашивать", "all": "Все", "ide": "IDE", "classic": "2.0", "agy": "CLI"}

    def _btn(label: str, key: str, active: bool | None = None) -> dict[str, Any]:
        return {"text": label, "style": "success" if active else "primary", "callback_data": f"ag_cfg:{key}"}

    rows: list[list[dict[str, Any]]] = [
        [
            _btn(f"Авто-синк: {'ВКЛ' if cfg['auto_refresh'] else 'ВЫКЛ'}", "auto_refresh", cfg["auto_refresh"]),
            _btn(f"Интервал: {cfg['refresh_interval_min']} мин", "refresh_interval_min"),
        ],
        [
            _btn(f"Авто-пинг: {'ВКЛ' if cfg['auto_warmup'] else 'ВЫКЛ'}", "auto_warmup", cfg["auto_warmup"]),
            _btn(f"Зона пинга: {scope_short.get(cfg['warmup_scope'], cfg['warmup_scope'])}", "warmup_scope"),
        ],
        [
            _btn(f"Почты: {email_short.get(cfg['email_display'], cfg['email_display'])}", "email_display"),
            _btn(f"Клиент: {target_short.get(cfg['default_target'], cfg['default_target'])}", "default_target"),
        ],
        [
            _btn(f"Скип Restr: {'ВКЛ' if cfg['skip_restricted'] else 'ВЫКЛ'}", "skip_restricted", cfg["skip_restricted"]),
            _btn(f"Точные %: {'ВКЛ' if cfg['exact_percent'] else 'ВЫКЛ'}", "exact_percent", cfg["exact_percent"]),
        ],
        [
            _btn(f"Закрывать клиент: {'ВКЛ' if cfg['auto_close_clients'] else 'ВЫКЛ'}", "auto_close_clients", cfg["auto_close_clients"]),
            _btn(f"3p квоты: {'ВКЛ' if cfg['show_3p_quotas'] else 'ВЫКЛ'}", "show_3p_quotas", cfg["show_3p_quotas"]),
        ],
    ]

    back_icon = ICONS.get("back")
    back_btn: dict[str, Any] = {"text": "Назад к списку", "callback_data": "ag_back_list"}
    if back_icon:
        back_btn["icon_custom_emoji_id"] = back_icon
    rows.append([back_btn])

    return {"inline_keyboard": rows}
