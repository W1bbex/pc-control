from __future__ import annotations

import json
import logging
import sqlite3
import time
from collections.abc import Callable
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

from core.antigravity.bg_worker import BackgroundQuotaWorker
from core.antigravity.db_reader import get_default_accounts_db_path, load_accounts
from core.antigravity.models import TARGET_LABELS, AccountRecord, SwitchTarget
from core.antigravity.oauth_refresh import is_token_expired
from core.antigravity.process import (
    IDE_PROCESS_NAMES,
    find_blocking_processes,
    is_ide_running,
    kill_ide,
    launch_ide,
    stop_target_processes,
)
from core.antigravity.quota_client import (
    merge_quota_cache,
    refresh_all_quotas,
    send_warmup_ping,
    summarize_account_quotas,
)
from core.antigravity.settings import (
    DEFAULT_TARGET_MODES,
    EMAIL_DISPLAY_MODES,
    REFRESH_INTERVAL_PRESETS,
    WARMUP_SCOPES,
    AppSettings,
    load_settings,
    save_settings,
)
from core.antigravity.win_cred import (
    read_active_windows_credential,
    read_windows_credential_snapshot,
    restore_windows_credential_snapshot,
    write_windows_credential,
)
from core.antigravity.writers import detect_current_accounts
from core.antigravity.writers import switch_account as writer_switch_account
from core.private_files import write_private_json
from core.runtime_config import get_env

LOG = logging.getLogger("pc-control.antigravity")

_VALID_TARGETS: tuple[SwitchTarget, ...] = ("ide", "classic", "agy", "all")


def _cycle(value: Any, presets: tuple[Any, ...]) -> Any:
    if value not in presets:
        return presets[0]
    return presets[(presets.index(value) + 1) % len(presets)]


class AntigravityService:
    """Unified multi-client Antigravity account, live quota, warmup, and settings facade."""

    IDE_PROCESS_NAMES = IDE_PROCESS_NAMES

    def __init__(
        self,
        *,
        db_path: Path | None = None,
        settings_path: Path | None = None,
        quota_cache_path: Path | None = None,
        home: Path | None = None,
        appdata: Path | None = None,
        refresh_fn: Callable[..., Any] = refresh_all_quotas,
        ping_fn: Callable[..., Any] = send_warmup_ping,
        read_cred: Callable[[], str | None] = read_active_windows_credential,
        write_cred: Callable[[str], None] = write_windows_credential,
        read_snapshot: Callable[[str], Any] = read_windows_credential_snapshot,
        restore_snapshot: Callable[[Any, str], None] = restore_windows_credential_snapshot,
        worker_poll_sec: float = 15.0,
        post_ping_delay_sec: float = 1.5,
    ) -> None:
        self._db_path = db_path
        self._settings_path = settings_path
        self._quota_cache_path = quota_cache_path
        self._home = home
        self._appdata = appdata
        self._read_cred = read_cred
        self._write_cred = write_cred
        self._read_snapshot = read_snapshot
        self._restore_snapshot = restore_snapshot

        self._settings = load_settings(self._settings_path)
        initial_accounts, _ = self._safe_load_accounts(None)
        self.worker = BackgroundQuotaWorker(
            initial_accounts,
            self._settings,
            home=self._home,
            refresh_fn=refresh_fn,
            ping_fn=ping_fn,
            load_fn=self._safe_load_accounts,
            poll_tick_sec=worker_poll_sec,
            post_ping_delay_sec=post_ping_delay_sec,
        )

    def _safe_load_accounts(self, existing: list[AccountRecord] | None = None) -> tuple[list[AccountRecord], int]:
        target_db = self._db_path if self._db_path is not None else get_default_accounts_db_path()
        try:
            accounts, skipped = load_accounts(target_db)
        except Exception:
            return list(existing or ()), 0

        accounts = merge_quota_cache(accounts, cache_path=self._quota_cache_path)
        if existing:
            by_email = {a.email.lower(): a for a in existing}
            merged: list[AccountRecord] = []
            for acc in accounts:
                prev = by_email.get(acc.email.lower())
                if (
                    prev
                    and prev.quota
                    and prev.quota.fetched_at
                    and (not acc.quota or not acc.quota.fetched_at or prev.quota.fetched_at > acc.quota.fetched_at)
                ):
                    merged.append(replace(acc, quota=prev.quota))
                else:
                    merged.append(acc)
            return merged, skipped
        return accounts, skipped

    def start(self) -> None:
        if get_env("AG_DISABLE_BG_WORKER") == "1":
            return
        self.worker.start()

    def stop(self, timeout: float = 3.0) -> None:
        self.worker.stop(timeout=timeout)

    def _detect_clients(self, accounts: list[AccountRecord] | None = None) -> dict[str, str | None]:
        return detect_current_accounts(
            home=self._home,
            appdata=self._appdata,
            read_cred=self._read_cred,
            accounts=accounts,
        )

    @staticmethod
    def _serialize_bucket(bucket: dict[str, Any] | None) -> dict[str, Any] | None:
        if bucket is None:
            return None
        return {
            "pct": bucket["pct"],
            "pct_exact": bucket["pct_exact"],
            "timer": bucket["timer"],
            "timer_long": bucket.get("timer_long", bucket["timer"]),
            "timer_state": bucket.get("timer_state", ""),
            "ready": bool(bucket.get("ready", False)),
            "reset_time": bucket.get("reset_time", ""),
        }

    def _serialize_account(
        self,
        acc: AccountRecord,
        detected: dict[str, str | None],
        sync_errors: dict[str, str],
        now: float,
    ) -> dict[str, Any]:
        summary = summarize_account_quotas(acc, now=now)
        active_clients: list[str] = []
        email_low = acc.email.lower()
        for key, label in (("credential_store", "2.0"), ("ide", "IDE"), ("agy", "CLI")):
            val = detected.get(key)
            if val and val.lower() == email_low:
                active_clients.append(label)

        primary = detected.get("credential_store") or detected.get("ide") or detected.get("agy")
        is_primary_active = bool(primary and primary.lower() == email_low)
        has_valid_token = bool(acc.token.refresh_token) or not is_token_expired(acc.token, leeway_seconds=0, now=int(now))

        return {
            "id": acc.id,
            "email": acc.email,
            "name": acc.name,
            "tier": summary["tier"],
            "restricted": bool(summary["restricted"] or (acc.status and acc.status.lower() != "active")),
            "active_clients": active_clients,
            "is_active": is_primary_active,
            "has_valid_token": has_valid_token,
            "last_used": acc.last_used,
            "g5h": self._serialize_bucket(summary["g5h"]),
            "gwk": self._serialize_bucket(summary["gwk"]),
            "p3_5h": self._serialize_bucket(summary["p3_5h"]),
            "p3_wk": self._serialize_bucket(summary["p3_wk"]),
            "fetched_at": acc.quota.fetched_at if acc.quota else None,
            "sync_error": sync_errors.get(acc.email, ""),
        }

    def get_overview(self, *, refresh_live: bool = False) -> dict[str, Any]:
        """Return v2 overview of accounts, live detected clients, quotas, warmup status, and settings."""
        self.worker.reload_from_db()
        if refresh_live:
            self.worker.sync_now(blocking=True)

        snap = self.worker.get_snapshot()
        accounts: list[AccountRecord] = snap["accounts"]
        settings: AppSettings = snap["settings"]
        self._settings = settings
        detected = self._detect_clients(accounts)
        sync_errors = snap.get("last_sync_errors") or {}
        now = time.time()

        items = [self._serialize_account(acc, detected, sync_errors, now) for acc in accounts]
        active_item = next((item for item in items if item["is_active"]), None)
        if active_item is None:
            for key in ("credential_store", "ide", "agy"):
                val = detected.get(key)
                if val:
                    active_item = next((item for item in items if item["email"].lower() == val.lower()), None)
                    if active_item is None:
                        active_item = {
                            "id": "",
                            "email": val,
                            "name": val.split("@")[0],
                            "tier": "",
                            "restricted": False,
                            "active_clients": [],
                            "is_active": True,
                        }
                    break

        return {
            "schema_version": 2,
            "detected": detected,
            "is_running": self.is_ide_running(),
            "syncing": bool(snap.get("syncing")),
            "last_sync_at": snap.get("last_sync_at"),
            "last_warmup_event": snap.get("last_warmup_event") or "",
            "last_warmup_at": snap.get("last_warmup_at"),
            "settings": asdict(settings),
            "accounts": items,
            "active": active_item,
        }

    def get_active_account(self) -> dict[str, Any] | None:
        return self.get_overview(refresh_live=False).get("active")

    @staticmethod
    def _best_account(accounts: list[AccountRecord], detected: dict[str, str | None]) -> AccountRecord | None:
        now = time.time()
        primary = (detected.get("credential_store") or detected.get("ide") or detected.get("agy") or "").lower()
        eligible: list[tuple[tuple[int, int, float, float, float], AccountRecord]] = []
        for acc in accounts:
            if acc.status and acc.status.lower() != "active":
                continue
            has_valid = bool(acc.token.refresh_token) or not is_token_expired(acc.token, leeway_seconds=0, now=int(now))
            if not has_valid:
                continue
            summary = summarize_account_quotas(acc, now=now)
            if summary["restricted"]:
                continue
            g5h = float(summary["g5h"]["pct_exact"]) if summary["g5h"] else -1.0
            gwk = float(summary["gwk"]["pct_exact"]) if summary["gwk"] else -1.0
            p3 = float(summary["p3_5h"]["pct_exact"]) if summary["p3_5h"] else -1.0
            is_not_current = 0 if (primary and acc.email.lower() == primary) else 1
            has_quota = 1 if (g5h >= 0 or gwk >= 0) else 0
            # Skip accounts with completely exhausted 5h or weekly bucket when known
            if summary["g5h"] and g5h <= 0.0:
                continue
            if summary["gwk"] and gwk <= 0.0:
                continue
            score = (is_not_current, has_quota, g5h, gwk, p3)
            eligible.append((score, acc))

        if not eligible:
            return None
        eligible.sort(key=lambda item: item[0], reverse=True)
        return eligible[0][1]

    def _select_switch_account(self, accounts: list[AccountRecord], detected: dict[str, str | None], account_id_or_email: str) -> AccountRecord:
        ref = str(account_id_or_email or "").strip()
        if ref.lower() in ("", "auto", "best"):
            selected = self._best_account(accounts, detected)
            if selected is None:
                raise RuntimeError("No eligible non-restricted account with remaining quota found")
            return selected
        ref_low = ref.lower()
        selected = next((a for a in accounts if a.id == ref or a.email.lower() == ref_low), None)
        if selected is None:
            raise ValueError(f"Account '{account_id_or_email}' not found")
        return selected

    def _resolve_switch_target(self, target: str | None) -> SwitchTarget:
        if isinstance(target, str) and target.strip().lower() in _VALID_TARGETS:
            return target.strip().lower()  # type: ignore[return-value]
        return self._settings.default_target if self._settings.default_target in _VALID_TARGETS else "all"

    def switch_account(
        self, account_id_or_email: str, target: str | None = None, *, restart_ide: bool = True,
    ) -> dict[str, Any]:
        """Switch active account cleanly on the selected client target."""
        accounts = self.worker.reload_from_db()
        if not accounts:
            raise FileNotFoundError(f"No usable accounts found in {self._db_path or get_default_accounts_db_path()}")
        selected = self._select_switch_account(accounts, self._detect_clients(accounts), account_id_or_email)
        eff_target = self._resolve_switch_target(target)
        blocking = find_blocking_processes(eff_target)
        restarted_ide, launch_error = False, None
        if eff_target in ("ide", "all"):
            if blocking:
                if not self._settings.auto_close_clients:
                    raise RuntimeError(
                        f"Cannot switch {TARGET_LABELS[eff_target]} while {', '.join(blocking)} is running; "
                        "enable 'auto_close_clients' or close the client first"
                    )
                if not stop_target_processes("ide"):
                    raise RuntimeError(
                        f"Could not stop {', '.join(blocking)} before switching {TARGET_LABELS[eff_target]}"
                    )
            hot_swapped = eff_target == "all" and not blocking
        else:
            hot_swapped = True
        updated, warning_msg = writer_switch_account(
            selected, eff_target, home=self._home, appdata=self._appdata,
            write_cred=self._write_cred, read_snapshot=self._read_snapshot, restore_snapshot=self._restore_snapshot,
        )
        self.worker.set_accounts([updated if a.email.lower() == updated.email.lower() else a for a in self.worker.get_accounts()])
        if restart_ide and blocking and eff_target in ("ide", "all"):
            try:
                restarted_ide = bool(self.launch_ide())
            except Exception as exc:
                launch_error = str(exc)
                LOG.error("Account switched, but failed to relaunch Antigravity IDE: %s", exc)
        result: dict[str, Any] = {
            "success": True, "account_id": updated.id, "email": updated.email, "name": updated.name,
            "target": eff_target, "target_label": TARGET_LABELS[eff_target], "restarted_ide": restarted_ide,
            "hot_swapped": hot_swapped, "warning": warning_msg or "", "overview": self.get_overview(refresh_live=False),
        }
        if launch_error:
            result["launch_error"] = launch_error
        return result

    def run_warmup(self, target_email: str | None = None) -> dict[str, Any]:
        """Trigger manual warmup cycle across ready accounts or a single target account."""
        self.worker.reload_from_db()
        res = self.worker.warmup_now(target_email=target_email)
        return {
            "success": not bool(res.get("errors")) or bool(res.get("pinged")),
            "pinged": res.get("pinged") or [],
            "errors": res.get("errors") or {},
            "skipped_msg": res.get("skipped_msg") or "",
            "overview": self.get_overview(refresh_live=False),
        }

    def update_setting(self, key: str, value: Any = None) -> dict[str, Any]:
        """Toggle/cycle or set an AppSettings field and persist to ~/.open-ag-local/settings.json."""
        norm_key = str(key or "").strip()
        cur = self._settings
        bool_keys = {
            "auto_refresh",
            "refresh_on_startup",
            "auto_warmup",
            "skip_restricted",
            "auto_close_clients",
            "show_3p_quotas",
            "exact_percent",
        }
        enum_presets: dict[str, tuple[Any, ...]] = {
            "refresh_interval_min": REFRESH_INTERVAL_PRESETS,
            "warmup_scope": WARMUP_SCOPES,
            "email_display": EMAIL_DISPLAY_MODES,
            "default_target": DEFAULT_TARGET_MODES,
        }

        if norm_key in bool_keys:
            new_val: Any = bool(value) if value is not None else (not getattr(cur, norm_key))
            fields = asdict(cur)
            fields[norm_key] = new_val
            updated = AppSettings(**fields)
        elif norm_key in enum_presets:
            presets = enum_presets[norm_key]
            if value is not None:
                if value not in presets:
                    raise ValueError(f"Invalid value {value!r} for {norm_key}")
                new_val = value
            else:
                new_val = _cycle(getattr(cur, norm_key), presets)
            fields = asdict(cur)
            fields[norm_key] = new_val
            updated = AppSettings(**fields)
        else:
            raise ValueError(f"Unknown setting key: {norm_key}")

        save_settings(updated, path=self._settings_path)
        self._settings = updated
        self.worker.update_settings(updated)
        return {
            "success": True,
            "key": norm_key,
            "settings": asdict(updated),
            "overview": self.get_overview(refresh_live=False),
        }

    def restart_ide(self) -> dict[str, Any]:
        """Stop running Antigravity IDE processes and relaunch."""
        if self.is_ide_running():
            self.kill_ide()
        restarted = bool(self.launch_ide())
        return {
            "success": restarted,
            "restarted": restarted,
            "overview": self.get_overview(refresh_live=False),
        }

    def export_accounts(self, dest_path: Path | None = None) -> dict[str, Any]:
        """Read-only export of saved accounts to a private JSON file."""
        target_db = self._db_path if self._db_path is not None else get_default_accounts_db_path()
        if not target_db.is_file():
            raise FileNotFoundError(f"Accounts DB not found at {target_db}")

        uri = f"file:{target_db.resolve().as_posix()}?mode=ro"
        con = sqlite3.connect(uri, uri=True, timeout=3.0)
        con.row_factory = sqlite3.Row
        rows_out: list[dict[str, Any]] = []
        try:
            for row in con.execute("SELECT * FROM accounts").fetchall():
                item = dict(row)
                for src_field, dst_field in (("token_json", "token_decrypted"), ("quota_json", "quota_decrypted")):
                    raw_val = item.get(src_field)
                    try:
                        parsed = json.loads(raw_val) if isinstance(raw_val, str) and raw_val else None
                    except Exception:
                        parsed = None
                    item[dst_field] = parsed if isinstance(parsed, dict) else None
                rows_out.append(item)
        finally:
            con.close()

        bundle = {
            "version": 2,
            "exported_at": int(time.time()),
            "accounts": rows_out,
        }
        if dest_path is not None:
            write_private_json(dest_path, bundle)
        return bundle

    @staticmethod
    def is_ide_running() -> bool:
        return is_ide_running()

    @staticmethod
    def kill_ide(timeout_sec: float = 8.0) -> None:
        kill_ide(timeout_sec=timeout_sec)

    @staticmethod
    def launch_ide() -> bool:
        return launch_ide()
