from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from core.antigravity.models import AccountRecord
from core.antigravity.native_store import keep_active_vault_token_fresh
from core.antigravity.quota_cache import save_quota_cache
from core.antigravity.quota_client import (
    find_warmup_candidates,
    is_restricted_account,
    parse_iso_timestamp,
    pick_warmup_model,
    refresh_all_quotas,
    send_warmup_ping,
)
from core.antigravity.settings import AppSettings, mask_email

LOG = logging.getLogger("pc-control.antigravity.bg_worker")


class BackgroundQuotaWorker:
    """Thread-safe background worker for live quota polling and optional auto-warmup."""

    def __init__(
        self,
        initial_accounts: list[AccountRecord],
        settings: AppSettings,
        *,
        home: Path | None = None,
        refresh_fn: Callable[..., Any] = refresh_all_quotas,
        ping_fn: Callable[..., Any] = send_warmup_ping,
        load_fn: Callable[..., Any] | None = None,
        poll_tick_sec: float = 15.0,
        post_ping_delay_sec: float = 1.5,
    ) -> None:
        self._accounts: list[AccountRecord] = list(initial_accounts or ())
        self._settings: AppSettings = settings
        self._home = home
        self._refresh_fn = refresh_fn
        self._ping_fn = ping_fn
        self._load_fn = load_fn
        self._poll_tick_sec = max(0.05, float(poll_tick_sec))
        self._post_ping_delay_sec = max(0.0, float(post_ping_delay_sec))

        self._lock = threading.Lock()
        self._sync_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._thread: threading.Thread | None = None

        self._syncing: bool = False
        self._last_sync_at: float | None = None
        self._last_sync_errors: dict[str, str] = {}
        self._last_warmup_event: str = ""
        self._last_warmup_at: float | None = None
        self._recently_pinged: dict[tuple[str, str], float] = {}
        self._expired_recheck_ts: float = 0.0
        self._warmup_pending: bool = False
        self._manual_sync_pending: bool = False
        self._version: int = 0

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._wake_event.clear()
            self._thread = threading.Thread(
                target=self._run_loop,
                name="ag-bg-quota-worker",
                daemon=True,
            )
            self._thread.start()

    def stop(self, timeout: float = 3.0) -> None:
        self._stop_event.set()
        self._wake_event.set()
        with self._lock:
            thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)
        with self._lock:
            self._thread = None

    def update_settings(self, settings: AppSettings) -> None:
        with self._lock:
            prev = self._settings
            self._settings = settings
            if settings.auto_warmup and not prev.auto_warmup:
                self._warmup_pending = True
        self._wake_event.set()

    def set_accounts(self, accounts: list[AccountRecord]) -> None:
        with self._lock:
            self._accounts = list(accounts or ())
            self._version += 1

    def reload_from_db(self) -> list[AccountRecord]:
        if self._load_fn is None:
            return self.get_accounts()
        with self._lock:
            current = list(self._accounts)
        loaded, _ = self._load_fn(current)
        with self._lock:
            self._accounts = list(loaded or ())
            self._version += 1
            return list(self._accounts)

    def get_accounts(self) -> list[AccountRecord]:
        with self._lock:
            return list(self._accounts)

    def get_version(self) -> int:
        with self._lock:
            return self._version

    def get_snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "accounts": list(self._accounts),
                "settings": self._settings,
                "syncing": self._syncing,
                "last_sync_at": self._last_sync_at,
                "last_sync_errors": dict(self._last_sync_errors),
                "last_warmup_event": self._last_warmup_event,
                "last_warmup_at": self._last_warmup_at,
                "version": self._version,
            }

    def sync_now(self, blocking: bool = False) -> tuple[list[AccountRecord], dict[str, str]] | None:
        if not blocking:
            with self._lock:
                self._manual_sync_pending = True
            self._wake_event.set()
            return None
        return self._perform_sync(run_auto_warmup=True)

    def warmup_now(
        self,
        target_email: str | None = None,
        *,
        skip_restricted: bool | None = None,
        scope: str | None = None,
    ) -> dict[str, Any]:
        with self._sync_lock:
            with self._lock:
                accounts = list(self._accounts)
                settings = self._settings
            eff_skip = settings.skip_restricted if skip_restricted is None else skip_restricted
            eff_scope = settings.warmup_scope if scope is None else scope
            return self._execute_warmup(
                accounts,
                settings=settings,
                target_email=target_email,
                skip_restricted=eff_skip,
                scope=eff_scope,
                use_dedup=target_email is None,
            )

    def _prune_recently_pinged(self, now: float) -> None:
        expired = [k for k, ts in self._recently_pinged.items() if now - ts > 600]
        for key in expired:
            self._recently_pinged.pop(key, None)

    def _has_newly_expired_running_bucket(self, accounts: list[AccountRecord], now: float) -> bool:
        for acc in accounts:
            if acc.quota is None or acc.quota.is_forbidden:
                continue
            for b in acc.quota.buckets:
                if b.timer_state == "running":
                    ts = parse_iso_timestamp(b.reset_time)
                    if ts is not None and ts <= now:
                        return True
        return False

    def _perform_sync(self, *, run_auto_warmup: bool) -> tuple[list[AccountRecord], dict[str, str]]:
        with self._sync_lock:
            with self._lock:
                self._syncing = True
                self._version += 1
                accounts = list(self._accounts)
                settings = self._settings
            try:
                if not accounts:
                    with self._lock:
                        self._last_sync_at = time.time()
                        self._last_sync_errors = {}
                        self._version += 1
                    return [], {}

                updated, errors = self._refresh_fn(accounts)
                with self._lock:
                    self._accounts = list(updated)
                    self._last_sync_at = time.time()
                    self._last_sync_errors = dict(errors)
                    self._version += 1
                    settings = self._settings

                if run_auto_warmup and settings.auto_warmup and not self._stop_event.is_set():
                    self._execute_warmup(
                        list(updated),
                        settings=settings,
                        target_email=None,
                        skip_restricted=settings.skip_restricted,
                        scope=settings.warmup_scope,
                        use_dedup=True,
                    )
                    with self._lock:
                        updated = list(self._accounts)

                if self._refresh_fn is refresh_all_quotas and not self._stop_event.is_set():
                    try:
                        keep_active_vault_token_fresh(list(updated), home=self._home)
                    except Exception as exc:
                        LOG.warning("Failed to refresh active vault token: %s", exc)
                return updated, errors
            finally:
                with self._lock:
                    self._syncing = False
                    self._version += 1

    def _select_warmup_candidates(
        self,
        accounts: list[AccountRecord],
        *,
        target_email: str | None,
        skip_restricted: bool,
        scope: str,
        use_dedup: bool,
        now: float,
        recent_snapshot: dict[tuple[str, str], float],
    ) -> tuple[list[tuple[AccountRecord, list[str]]], str]:
        if target_email is not None:
            target = next(
                (a for a in accounts if a.email.lower() == target_email.lower()),
                None,
            )
            if target is None:
                return [], f"Account not found: {target_email}"
            if skip_restricted and is_restricted_account(target):
                return [], f"{target.email} is Restricted."
            return [(target, ["manual"])], ""

        raw = find_warmup_candidates(
            accounts,
            skip_restricted=skip_restricted,
            now=now,
            scope=scope,
        )
        candidates: list[tuple[AccountRecord, list[str]]] = []
        for acc, reasons in raw:
            pending = (
                [r for r in reasons if (acc.email.lower(), r) not in recent_snapshot]
                if use_dedup
                else list(reasons)
            )
            if pending:
                candidates.append((acc, pending))
        if not candidates:
            return [], "No accounts ready for warmup."
        return candidates, ""

    def _refresh_pinged_accounts(
        self,
        updated_accounts: list[AccountRecord],
        pinged_indices: list[int],
    ) -> None:
        if self._post_ping_delay_sec > 0:
            self._stop_event.wait(self._post_ping_delay_sec)
        subset = [updated_accounts[idx] for idx in pinged_indices]
        try:
            if self._refresh_fn is refresh_all_quotas:
                refreshed_subset, _ = self._refresh_fn(subset, persist_cache=False)
            else:
                refreshed_subset, _ = self._refresh_fn(subset)
            for idx, ref_acc in zip(pinged_indices, refreshed_subset, strict=False):
                updated_accounts[idx] = ref_acc
            if self._refresh_fn is refresh_all_quotas:
                try:
                    save_quota_cache(updated_accounts)
                except OSError as exc:
                    LOG.debug("Failed saving full quota cache after warmup: %s", exc)
        except Exception as exc:
            LOG.warning("Post-warmup quota refresh failed: %s", exc)

    def _record_warmup_results(
        self,
        updated_accounts: list[AccountRecord],
        pinged: list[dict[str, Any]],
        settings: AppSettings,
    ) -> None:
        with self._lock:
            self._accounts = updated_accounts
            if pinged:
                last = pinged[-1]
                label = mask_email(
                    last["email"],
                    settings.email_display,
                    name=last["name"],
                )
                reason_txt = "+".join(last["reasons"])
                self._last_warmup_event = f"{label} ({reason_txt})"
                self._last_warmup_at = time.time()
            self._version += 1

    def _execute_warmup(
        self,
        accounts: list[AccountRecord],
        *,
        settings: AppSettings,
        target_email: str | None,
        skip_restricted: bool,
        scope: str,
        use_dedup: bool,
    ) -> dict[str, Any]:
        if not accounts:
            return {"pinged": [], "errors": {}, "skipped_msg": "No usable accounts found."}

        now = time.time()
        with self._lock:
            self._prune_recently_pinged(now)
            recent_snapshot = dict(self._recently_pinged)

        candidates, skipped_msg = self._select_warmup_candidates(
            accounts,
            target_email=target_email,
            skip_restricted=skip_restricted,
            scope=scope,
            use_dedup=use_dedup,
            now=now,
            recent_snapshot=recent_snapshot,
        )
        if not candidates:
            return {"pinged": [], "errors": {}, "skipped_msg": skipped_msg}

        pinged: list[dict[str, Any]] = []
        errors: dict[str, str] = {}
        updated_accounts = list(accounts)
        by_email = {a.email.lower(): idx for idx, a in enumerate(updated_accounts)}
        pinged_indices: list[int] = []

        for acc, reasons in candidates:
            if self._stop_event.is_set():
                break
            model = pick_warmup_model(acc)
            try:
                res = self._ping_fn(acc, model=model)
                pinged.append(
                    {
                        "email": acc.email,
                        "name": acc.name,
                        "reasons": reasons,
                        "model": res["model"],
                        "prompt": res["prompt"],
                        "status": res["status"],
                    }
                )
                with self._lock:
                    for reason in reasons:
                        if reason in ("5h", "weekly"):
                            self._recently_pinged[(acc.email.lower(), reason)] = time.time()
                idx = by_email.get(acc.email.lower())
                if idx is not None:
                    updated_accounts[idx] = res["account"]
                    pinged_indices.append(idx)
            except Exception as exc:
                errors[acc.email] = str(exc)

        if pinged_indices and not self._stop_event.is_set():
            self._refresh_pinged_accounts(updated_accounts, pinged_indices)

        self._record_warmup_results(updated_accounts, pinged, settings)
        return {"pinged": pinged, "errors": errors, "skipped_msg": ""}

    def _decide_cycle_action(self, now: float) -> tuple[bool, bool]:
        do_sync = False
        do_warmup_only = False
        with self._lock:
            settings = self._settings
            accounts = list(self._accounts)
            last_sync = self._last_sync_at
            if self._manual_sync_pending:
                self._manual_sync_pending = False
                do_sync = True
            elif self._has_newly_expired_running_bucket(accounts, now):
                if now - self._expired_recheck_ts >= 60.0:
                    self._expired_recheck_ts = now
                    do_sync = True
            elif settings.auto_refresh:
                interval_sec = max(60, int(settings.refresh_interval_min) * 60)
                if last_sync is None or (now - last_sync) >= interval_sec:
                    do_sync = True

            if self._warmup_pending:
                self._warmup_pending = False
                if settings.auto_warmup and not do_sync:
                    do_warmup_only = True
        return do_sync, do_warmup_only

    def _run_loop(self) -> None:
        with self._lock:
            startup_refresh = self._settings.auto_refresh and self._settings.refresh_on_startup
        if startup_refresh and not self._stop_event.is_set():
            try:
                self._perform_sync(run_auto_warmup=True)
            except Exception as exc:
                LOG.warning("Startup Antigravity quota sync failed: %s", exc)

        while not self._stop_event.is_set():
            self._wake_event.wait(self._poll_tick_sec)
            self._wake_event.clear()
            if self._stop_event.is_set():
                break

            do_sync, do_warmup_only = self._decide_cycle_action(time.time())
            try:
                if do_sync:
                    self._perform_sync(run_auto_warmup=True)
                elif do_warmup_only:
                    self.warmup_now()
            except Exception as exc:
                LOG.warning("Background Antigravity cycle failed: %s", exc)
