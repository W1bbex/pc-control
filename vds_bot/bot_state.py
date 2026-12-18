#!/usr/bin/env python3
"""Runtime state defaults, menu view mapping, and atomic state.json persistence."""

from __future__ import annotations

import inspect
import json
import logging
import math
import os
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from .workspace_runner import WORKSPACE_STEPS

LOG = logging.getLogger("pc-control-bot.state")

_SENSITIVE_CALLBACK_PREFIXES = (
    "physical_record_save:",
    "physical_add:",
    "physical_unlock_add:",
)

_EXACT_MENU_VIEWS = {
    "menu": "main",
    "main": "main",
    "flow_unlock_no": "main",
    "console_close": "main",
    "apps_menu": "apps_menu",
    "power_menu": "power_menu",
    "shutdown_menu": "shutdown_menu",
    "shutdown_pc": "shutdown_menu",
    "reboot_menu": "reboot_menu",
    "stealth_menu": "stealth_menu",
    "sound_menu": "sound_menu",
    "settings_menu": "settings_menu",
    "monitoring_menu": "monitoring_menu",
    "menu_activity": "activity_menu",
    "history_menu": "history_menu",
    "led_menu": "led_menu",
    "led_palette": "led_menu",
    "console_open": "console",
    "console": "console",
    "antigravity_menu": "antigravity_menu",
    "ag_refresh": "antigravity_menu",
    "game_start_direct": "game_menu",
    "flow_unlock_and_game": "game_menu",
    "workspace_start_direct": "workspace_menu",
    "flow_unlock_and_workspace": "workspace_menu",
    "physical_button": "physical_menu",
    "physical_test": "physical_menu",
    "physical_record_begin": "physical_menu",
    "player": "player_menu",
    "player_refresh": "player_menu",
}

_PREFIX_MENU_VIEWS = (
    ("shutdown_after:", "shutdown_menu"),
    ("shutdown_schedule", "shutdown_menu"),
    ("volume:", "sound_menu"),
    ("history_period:", "history_menu"),
    ("history:", "history_menu"),
    ("led_", "led_menu"),
    ("console_", "console"),
    ("ag_", "antigravity_menu"),
    ("flow_game", "game_menu"),
    ("direct_game", "game_menu"),
    ("workspace_vpn:", "workspace_menu"),
    ("physical_", "physical_menu"),
)


def sanitize_callback_for_log(data: str) -> str:
    """Redact button pattern payloads before writing callback_data to logs."""
    for prefix in _SENSITIVE_CALLBACK_PREFIXES:
        if data.startswith(prefix):
            return f"{prefix}<redacted>"
    return data


def resolve_menu_view(data: str) -> Optional[str]:
    """Resolve whether callback_data navigates to a named menu view, else None."""
    if not isinstance(data, str):
        return None
    if data in ("ag_heal", "ag_fix"):
        return None
    view = _EXACT_MENU_VIEWS.get(data)
    if view is not None:
        return view
    for prefix, prefix_view in _PREFIX_MENU_VIEWS:
        if data.startswith(prefix):
            return prefix_view
    return None


def get_app_state_lock(app: Any) -> threading.RLock:
    """Return the app's state_lock, creating a reusable fallback lock if omitted in mocks."""
    lock = getattr(app, "state_lock", None)
    if lock is None:
        lock = getattr(app, "_fallback_state_lock", None)
        if lock is None:
            lock = threading.RLock()
            app._fallback_state_lock = lock
    return lock


@dataclass(frozen=True)
class PendingActivityEntry:
    """Single in-flight desktop activity query tracked by the bot."""

    req_id: str
    chat_id: int
    msg_id: Optional[int]
    requested_at: float


class PendingActivityStore:
    """Unified store for concurrent pending activity requests and fallback correlation."""

    def __init__(self) -> None:
        self._entries: dict[str, PendingActivityEntry] = {}
        self._latest_req_id: Optional[str] = None

    @property
    def latest(self) -> Optional[PendingActivityEntry]:
        if self._latest_req_id is None:
            return None
        return self._entries.get(self._latest_req_id)

    def __len__(self) -> int:
        return len(self._entries)

    def __contains__(self, req_id: object) -> bool:
        return req_id in self._entries

    def register(
        self, req_id: str, chat_id: int, msg_id: Optional[int], now: float
    ) -> PendingActivityEntry:
        entry = PendingActivityEntry(
            req_id=req_id,
            chat_id=chat_id,
            msg_id=msg_id,
            requested_at=now,
        )
        self._entries[req_id] = entry
        self._latest_req_id = req_id
        return entry

    def cancel(self, req_id: str) -> Optional[PendingActivityEntry]:
        removed = self._entries.pop(req_id, None)
        if self._latest_req_id == req_id:
            self._latest_req_id = None
        return removed

    def consume(self, resp_req_id: Optional[str]) -> Optional[PendingActivityEntry]:
        normalized = str(resp_req_id).strip() if resp_req_id is not None else ""
        if normalized:
            entry = self._entries.pop(normalized, None)
            if entry is not None and self._latest_req_id == normalized:
                self._latest_req_id = None
            return entry
        if self._latest_req_id is not None:
            latest_id = self._latest_req_id
            self._latest_req_id = None
            return self._entries.pop(latest_id, None)
        return None

    def clear(self) -> None:
        self._entries.clear()
        self._latest_req_id = None

    def expire_entries(self, now: float, ttl: float = 15.0) -> list[PendingActivityEntry]:
        expired: list[PendingActivityEntry] = []
        for req_id, entry in list(self._entries.items()):
            if (now - float(entry.requested_at)) >= ttl:
                self._entries.pop(req_id, None)
                if self._latest_req_id == req_id:
                    self._latest_req_id = None
                expired.append(entry)
        return expired

    def expire(self, now: float, ttl: float = 15.0) -> list[tuple[int, Optional[int]]]:
        return [(entry.chat_id, entry.msg_id) for entry in self.expire_entries(now, ttl=ttl) if entry.chat_id]

    def as_dict(self) -> dict[str, dict[str, Any]]:
        return {
            req_id: {
                "chat_id": entry.chat_id,
                "msg_id": entry.msg_id,
                "requested_at": entry.requested_at,
            }
            for req_id, entry in self._entries.items()
        }


def _get_or_create_activity_store(app: Any) -> PendingActivityStore:
    store = getattr(app, "pending_activity_store", None)
    if isinstance(store, PendingActivityStore):
        return store
    store = PendingActivityStore()
    app.pending_activity_store = store
    return store


def _clear_legacy_flat_pending_activity_attrs(app: Any) -> None:
    app.pending_activity_chat_id = None
    app.pending_activity_msg_id = None
    app.pending_activity_requested_at = None
    app.pending_activity_req_id = None


def _sync_legacy_pending_activity_attrs(app: Any, store: PendingActivityStore) -> None:
    app.pending_activity_requests = store.as_dict()
    latest = store.latest
    if latest is None:
        _clear_legacy_flat_pending_activity_attrs(app)
    else:
        app.pending_activity_chat_id = latest.chat_id
        app.pending_activity_msg_id = latest.msg_id
        app.pending_activity_requested_at = latest.requested_at
        app.pending_activity_req_id = latest.req_id


def _hydrate_legacy_dict_entries(app: Any, store: PendingActivityStore) -> None:
    raw_requests = getattr(app, "pending_activity_requests", None)
    if not isinstance(raw_requests, dict):
        return
    for req_id, raw in list(raw_requests.items()):
        if req_id in store or not (isinstance(req_id, str) and isinstance(raw, dict)):
            continue
        chat_id = raw.get("chat_id")
        if not (isinstance(chat_id, int) and not isinstance(chat_id, bool)):
            continue
        raw_msg_id = raw.get("msg_id")
        msg_id = raw_msg_id if (isinstance(raw_msg_id, int) and not isinstance(raw_msg_id, bool)) else None
        raw_ts = raw.get("requested_at")
        requested_at = (
            float(raw_ts) if (isinstance(raw_ts, (int, float)) and not isinstance(raw_ts, bool)) else 0.0
        )
        store._entries[req_id] = PendingActivityEntry(
            req_id=req_id,
            chat_id=chat_id,
            msg_id=msg_id,
            requested_at=requested_at,
        )


def _read_legacy_flat_activity(
    app: Any,
) -> tuple[Optional[int], Optional[int], Optional[float], Optional[str]]:
    raw_chat = getattr(app, "pending_activity_chat_id", None)
    chat_id = raw_chat if (isinstance(raw_chat, int) and not isinstance(raw_chat, bool)) else None
    raw_msg = getattr(app, "pending_activity_msg_id", None)
    msg_id = raw_msg if (isinstance(raw_msg, int) and not isinstance(raw_msg, bool)) else None
    raw_ts = getattr(app, "pending_activity_requested_at", None)
    requested_at = float(raw_ts) if (isinstance(raw_ts, (int, float)) and not isinstance(raw_ts, bool)) else None
    raw_req = getattr(app, "pending_activity_req_id", None)
    req_id = raw_req.strip() if isinstance(raw_req, str) and raw_req.strip() else None
    return chat_id, msg_id, requested_at, req_id


def register_pending_activity(
    app: Any, req_id: str, chat_id: int, msg_id: Optional[int], now: float
) -> PendingActivityEntry:
    """Register a pending activity request on app and synchronize legacy attributes."""
    store = _get_or_create_activity_store(app)
    entry = store.register(req_id, chat_id, msg_id, now)
    _sync_legacy_pending_activity_attrs(app, store)
    return entry


def cancel_pending_activity(app: Any, req_id: str) -> Optional[PendingActivityEntry]:
    """Cancel a pending activity request after publish failure."""
    discard_card_lease(app, req_id)
    store = _get_or_create_activity_store(app)
    _hydrate_legacy_dict_entries(app, store)
    removed = store.cancel(req_id)
    if removed is not None:
        _sync_legacy_pending_activity_attrs(app, store)
        return removed
    app.pending_activity_requests = store.as_dict()
    _, _, _, pending_req_id = _read_legacy_flat_activity(app)
    if pending_req_id == req_id:
        _clear_legacy_flat_pending_activity_attrs(app)
    return None


def clear_pending_activity(app: Any) -> None:
    """Clear all pending activity state when navigating away to main menu."""
    store = _get_or_create_activity_store(app)
    for req_id in list(store._entries):
        discard_card_lease(app, req_id)
    store.clear()
    _sync_legacy_pending_activity_attrs(app, store)


def consume_pending_activity(app: Any, resp_req_id: Optional[str]) -> Optional[PendingActivityEntry]:
    """Pop matching pending activity request (or fallback to legacy flat attrs), ignoring stale req_ids."""
    store = _get_or_create_activity_store(app)
    _hydrate_legacy_dict_entries(app, store)
    entry = store.consume(resp_req_id)
    if entry is not None:
        _sync_legacy_pending_activity_attrs(app, store)
        return entry

    chat_id, msg_id, requested_at, pending_req_id = _read_legacy_flat_activity(app)
    if chat_id is None:
        return None
    norm_resp = str(resp_req_id).strip() if resp_req_id is not None else ""
    if pending_req_id and norm_resp and norm_resp != pending_req_id:
        LOG.debug("Ignoring stale activity response req_id=%s (expected %s)", norm_resp, pending_req_id)
        return None
    if pending_req_id:
        store.cancel(pending_req_id)
    _clear_legacy_flat_pending_activity_attrs(app)
    app.pending_activity_requests = store.as_dict()
    return PendingActivityEntry(
        req_id=pending_req_id or norm_resp,
        chat_id=chat_id,
        msg_id=msg_id,
        requested_at=requested_at or 0.0,
    )


def expire_pending_activity_with_leases(
    app: Any, now: float, ttl: float = 15.0
) -> list[tuple[int, Optional[int], Optional[CardLease]]]:
    """Expire stale pending activity requests, filtering out requests whose card lease is no longer owned."""
    store = _get_or_create_activity_store(app)
    _hydrate_legacy_dict_entries(app, store)
    expired_entries = store.expire_entries(now, ttl=ttl)
    result: list[tuple[int, Optional[int], Optional[CardLease]]] = []
    if expired_entries:
        for entry in expired_entries:
            lease = pop_card_lease(app, entry.req_id)
            if lease is not None and not is_card_owner(app, lease):
                continue
            if entry.chat_id:
                result.append((entry.chat_id, entry.msg_id, lease))
        _sync_legacy_pending_activity_attrs(app, store)

    chat_id, msg_id, requested_at, pending_req_id = _read_legacy_flat_activity(app)
    if chat_id is not None and requested_at is not None and (now - requested_at >= ttl):
        lease = pop_card_lease(app, pending_req_id) if pending_req_id else None
        _clear_legacy_flat_pending_activity_attrs(app)
        if lease is None or is_card_owner(app, lease):
            result.append((chat_id, msg_id, lease))
    return result


def expire_pending_activity(app: Any, now: float, ttl: float = 15.0) -> list[tuple[int, Optional[int]]]:
    """Expire stale pending activity requests and return (chat_id, msg_id) tuples still owning their card."""
    return [(chat_id, msg_id) for chat_id, msg_id, _lease in expire_pending_activity_with_leases(app, now, ttl=ttl)]


@dataclass(frozen=True)
class CardLease:
    """Snapshot of the active Telegram card ownership at async-dispatch time."""

    chat_id: Optional[int]
    message_id: Optional[int]
    view: str
    revision: int


@dataclass
class CardOwnership:
    """Single source of truth for the active Telegram card's chat, message_id, view, and revision."""

    chat_id: Optional[int] = None
    message_id: Optional[int] = None
    view: str = "main"
    revision: int = 0
    _synced_view: str = "main"
    _synced_main_mid: Optional[int] = None
    _synced_gen: int = 0

    def navigate(
        self,
        view: str,
        *,
        chat_id: Optional[int] = None,
        message_id: Optional[int] = None,
        update_message_id: bool = False,
    ) -> int:
        self.view = view
        if chat_id is not None:
            self.chat_id = chat_id
        if update_message_id or message_id is not None:
            self.message_id = message_id
        self.revision += 1
        return self.revision

    def replace_message_id(self, expected_message_id: Optional[int], new_message_id: int) -> bool:
        if expected_message_id is not None and self.message_id != expected_message_id:
            return False
        self.message_id = new_message_id
        return True

    def capture(
        self,
        *,
        chat_id: Optional[int] = None,
        message_id: Optional[int] = None,
        view: Optional[str] = None,
    ) -> CardLease:
        return CardLease(
            chat_id=chat_id if chat_id is not None else self.chat_id,
            message_id=message_id if message_id is not None else self.message_id,
            view=view if view is not None else self.view,
            revision=self.revision,
        )

    def is_owner(self, lease: CardLease, *, allow_same_view_revision: bool = False) -> bool:
        if lease.view and self.view != lease.view:
            return False
        if not allow_same_view_revision and self.revision != lease.revision:
            return False
        if self.message_id is not None and lease.message_id is not None and self.message_id != lease.message_id:
            return False
        if self.chat_id is not None and lease.chat_id is not None and self.chat_id != lease.chat_id:
            return False
        return True


def _as_opt_int(val: Any) -> Optional[int]:
    return val if (isinstance(val, int) and not isinstance(val, bool)) else None


def _sync_card_ownership_from_app(app: Any, ownership: CardOwnership) -> None:
    app_view = getattr(app, "current_menu_view", None)
    app_mid = _as_opt_int(getattr(app, "active_main_menu_message_id", None))
    app_gen = _as_opt_int(getattr(app, "_menu_nav_gen", None))

    mutated = False
    if isinstance(app_view, str) and app_view != ownership._synced_view:
        ownership.view = app_view
        ownership._synced_view = app_view
        mutated = True

    if app_mid != ownership._synced_main_mid:
        if app_mid is not None:
            if ownership._synced_main_mid is not None:
                mutated = True
            ownership.message_id = app_mid
        elif ownership._synced_main_mid is not None and ownership.message_id == ownership._synced_main_mid:
            ownership.message_id = None
            mutated = True
        ownership._synced_main_mid = app_mid

    if app_gen is not None and app_gen != ownership._synced_gen:
        if app_gen > ownership.revision:
            ownership.revision = app_gen
        ownership._synced_gen = app_gen
    elif mutated:
        ownership.revision += 1
        ownership._synced_gen = ownership.revision
        app._menu_nav_gen = ownership.revision


def get_card_ownership(app: Any) -> CardOwnership:
    """Return app's CardOwnership, synchronizing any external legacy field writes (e.g., tests)."""
    ownership = getattr(app, "card_ownership", None)
    if isinstance(ownership, CardOwnership):
        _sync_card_ownership_from_app(app, ownership)
        return ownership

    raw_view = getattr(app, "current_menu_view", "main")
    view = raw_view if isinstance(raw_view, str) else "main"
    main_mid = _as_opt_int(getattr(app, "active_main_menu_message_id", None))
    nav_gen = _as_opt_int(getattr(app, "_menu_nav_gen", None))
    rev = nav_gen if nav_gen is not None else 0
    ownership = CardOwnership(
        chat_id=None,
        message_id=main_mid,
        view=view,
        revision=rev,
        _synced_view=view,
        _synced_main_mid=main_mid,
        _synced_gen=rev,
    )
    app.card_ownership = ownership
    return ownership


def navigate_card(
    app: Any,
    view: str,
    *,
    chat_id: Optional[int] = None,
    message_id: Optional[int] = None,
    set_main_menu_id: bool = False,
) -> int:
    """Advance card ownership to a new view/message and sync legacy attributes."""
    ownership = get_card_ownership(app)
    rev = ownership.navigate(view, chat_id=chat_id, message_id=message_id)
    app.current_menu_view = ownership.view
    app._menu_nav_gen = rev
    ownership._synced_view = ownership.view
    ownership._synced_gen = rev
    if set_main_menu_id and message_id is not None:
        app.active_main_menu_message_id = message_id
        ownership._synced_main_mid = message_id
    return rev


def capture_card_lease(
    app: Any,
    *,
    chat_id: Optional[int] = None,
    message_id: Optional[int] = None,
    view: Optional[str] = None,
) -> CardLease:
    """Capture an immutable ownership lease for the current or specified card view."""
    ownership = get_card_ownership(app)
    return ownership.capture(chat_id=chat_id, message_id=message_id, view=view)


def is_card_owner(
    app: Any,
    lease: CardLease,
    *,
    allow_same_view_revision: bool = False,
) -> bool:
    """Check whether lease still owns the active Telegram card."""
    ownership = get_card_ownership(app)
    return ownership.is_owner(lease, allow_same_view_revision=allow_same_view_revision)


def replace_card_message_id(app: Any, lease: CardLease, new_message_id: int) -> bool:
    """Atomically replace card message_id when lease still owns it."""
    ownership = get_card_ownership(app)
    if not ownership.is_owner(lease):
        return False
    if not ownership.replace_message_id(lease.message_id, new_message_id):
        return False
    if lease.view == "main" or _as_opt_int(getattr(app, "active_main_menu_message_id", None)) == lease.message_id:
        app.active_main_menu_message_id = new_message_id
        ownership._synced_main_mid = new_message_id
    return True


def _get_or_create_card_leases(app: Any) -> dict[str, CardLease]:
    leases = getattr(app, "pending_card_leases", None)
    if isinstance(leases, dict):
        return leases
    leases = {}
    app.pending_card_leases = leases
    return leases


def record_card_lease(
    app: Any,
    key: str,
    *,
    chat_id: Optional[int] = None,
    message_id: Optional[int] = None,
    view: Optional[str] = None,
) -> CardLease:
    """Capture and associate a CardLease with an in-flight async request key."""
    lease = capture_card_lease(app, chat_id=chat_id, message_id=message_id, view=view)
    _get_or_create_card_leases(app)[key] = lease
    return lease


def pop_card_lease(app: Any, key: Optional[str]) -> Optional[CardLease]:
    """Pop and return the stored CardLease for key, if present."""
    if not key:
        return None
    leases = getattr(app, "pending_card_leases", None)
    if isinstance(leases, dict):
        return leases.pop(key, None)
    return None


def discard_card_lease(app: Any, key: Optional[str]) -> None:
    """Remove any stored CardLease for key without returning it."""
    pop_card_lease(app, key)


def _send_message_supports_guard(send_fn: Any) -> bool:
    try:
        return "guard" in inspect.signature(send_fn).parameters
    except (TypeError, ValueError):
        return False


def send_card_guarded(
    app: Any,
    chat_id: int,
    text: str,
    *,
    lease: Optional[CardLease] = None,
    lock: Any = None,
    reply_markup: Any = None,
    message_id: Optional[int] = None,
    allow_same_view_revision: bool = False,
) -> Any:
    """Send or edit a Telegram card only while `lease` owns it, checking both immediately and at delivery time."""
    send_fn = app.ui.send_message
    kwargs: dict[str, Any] = {}
    if reply_markup is not None:
        kwargs["reply_markup"] = reply_markup
    if message_id is not None:
        kwargs["message_id"] = message_id

    if lease is None:
        return send_fn(chat_id, text, **kwargs)

    def _guard() -> bool:
        if lock is not None:
            with lock:
                return is_card_owner(app, lease, allow_same_view_revision=allow_same_view_revision)
        return is_card_owner(app, lease, allow_same_view_revision=allow_same_view_revision)

    if not _guard():
        return None
    if _send_message_supports_guard(send_fn):
        kwargs["guard"] = _guard
    return send_fn(chat_id, text, **kwargs)


def init_app_runtime_state(app: Any) -> None:
    """Initialize all runtime fields on PcControlBotApp with safe typed defaults."""
    app.state_lock = threading.RLock()
    app.offset = 0
    app.running = True
    app.workspace_cancel_event = threading.Event()
    app.happ_ready_event = threading.Event()
    app.vpn_ready_event = app.happ_ready_event
    app.chosen_vpn = "incy"
    app.current_workspace_steps = WORKSPACE_STEPS
    app.workspace_executed_event = threading.Event()
    app.minimize_ack_event = threading.Event()
    app.workspace_execution_result = None
    app.workspace_execution_data = {}
    app.minimize_ack_result = None

    app.pending_screenshots = {}
    app.pending_telemetry_cmd_ids = {}
    app.pending_telemetry_views = {}
    app.pending_antigravity_cmd_ids = {}
    app.pending_cmd_timestamps = {}
    app.pending_cmd_deadlines = {}
    app.pending_force_off = {}
    app.latest_antigravity_data = None
    app.antigravity_id_hashes = {}

    app.awaiting_shutdown_time_chat_id = None
    app.shutdown_candidate_ts = None
    app.scheduled_shutdown_ts = None
    app._scheduled_shutdown_seq = 0
    app.pending_shutdown_cmd_id = None
    app.pending_shutdown_started_at = None
    app.shutdown_acknowledged = False
    app.shutdown_offline_detected_at = None
    app.last_schedule_attempt_at = 0.0

    app.active_workspace_cmd_id = None
    app.pending_minimize_cmd_id = None
    app.workspace_card_msg_id = None
    app.app_statuses = {}
    app.active_stealth_card = None
    app.last_stealth_exit_ts = 0.0

    app.active_player_message_id = None
    app.active_player_chat_id = None
    app.last_player_edit_time = 0.0
    app.player_edit_lock = threading.Lock()
    app.latest_media_state = {}
    app.pending_activity_store = PendingActivityStore()
    app.pending_activity_chat_id = None
    app.pending_activity_msg_id = None
    app.pending_activity_requested_at = None
    app.pending_activity_req_id = None
    app.pending_activity_requests = {}

    app._chart_render_lock = threading.Lock()
    app._chart_render_slots = {}
    app.card_ownership = CardOwnership()
    app.pending_card_leases = {}
    app.active_main_menu_message_id = None
    app.current_menu_view = "main"
    app._menu_nav_gen = 0
    app.last_dashboard_auto_refresh = 0.0
    app._dashboard_refresh_in_flight = False
    app.last_esp_status = None
    app.last_auto_led_state = None
    app._auto_led_seq = 0
    app.user_led_state = "on"
    app.user_led_color = "255,150,125"
    app.user_led_brightness = 160

    app.console_active_chat_id = None
    app.console_target = "desktop"
    app.console_shell = "powershell"
    app.pending_console_cmds = {}
    app.early_console_acks = {}


def _restore_physical_state(app: Any, data: dict[str, Any]) -> None:
    pwd = data.get("physical_password")
    if pwd:
        app.physical_btn.set_saved_password(pwd)
    unlock_pat = data.get("physical_unlock_pattern")
    if unlock_pat:
        app.physical_btn.saved_unlock_pattern = unlock_pat
    app.physical_btn.last_physical_morse_success_at = data.get("last_physical_morse_success_at")
    app.physical_btn.physical_morse_unlock_eligible = bool(data.get("physical_morse_unlock_eligible", False))
    app.physical_btn.esp_locked = bool(data.get("esp_locked", False))


def _restore_shutdown_state(app: Any, data: dict[str, Any]) -> None:
    scheduled = data.get("scheduled_shutdown_ts")
    if scheduled is not None and not isinstance(scheduled, bool):
        sched_val = float(scheduled)
        if math.isfinite(sched_val) and 0 < sched_val <= 4_102_444_800:
            app.scheduled_shutdown_ts = sched_val
    pending_shutdown = data.get("pending_shutdown")
    if isinstance(pending_shutdown, dict):
        app.pending_shutdown_cmd_id = pending_shutdown.get("id")
        app.pending_shutdown_started_at = pending_shutdown.get("started_at")
        app.shutdown_acknowledged = bool(pending_shutdown.get("acknowledged"))


def _restore_player_state(app: Any, data: dict[str, Any]) -> None:
    active_p = data.get("active_player")
    if isinstance(active_p, dict) and active_p.get("message_id"):
        app.active_player_message_id = active_p.get("message_id")
        app.active_player_chat_id = active_p.get("chat_id")
        app.active_player_business_connection_id = active_p.get("business_connection_id")
        app.active_player_is_photo = bool(active_p.get("is_photo", False))
        app.active_player_cover_url = active_p.get("cover_url")


def _restore_ag_hashes(app: Any, data: dict[str, Any]) -> None:
    raw_hashes = data.get("antigravity_id_hashes")
    if isinstance(raw_hashes, dict):
        app.antigravity_id_hashes = {
            str(k): str(v)
            for k, v in list(raw_hashes.items())[-200:]
            if isinstance(k, str) and isinstance(v, str)
        }


def load_app_state(app: Any, state_path: Path, lock: threading.RLock) -> None:
    with lock:
        try:
            if not state_path.exists():
                return
            data = json.loads(state_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return
        except Exception:
            LOG.exception("Could not load state.json")
            return

        restorers = (
            ("telegram_offset", lambda: setattr(app, "offset", int(data.get("telegram_offset", 0) or 0))),
            ("physical_btn", lambda: _restore_physical_state(app, data)),
            ("shutdown", lambda: _restore_shutdown_state(app, data)),
            ("active_player", lambda: _restore_player_state(app, data)),
            ("active_main_menu_message_id", lambda: setattr(app, "active_main_menu_message_id", data.get("active_main_menu_message_id"))),
            ("current_menu_view", lambda: setattr(app, "current_menu_view", str(data.get("current_menu_view") or "main"))),
            ("chosen_vpn", lambda: setattr(app, "chosen_vpn", data.get("chosen_vpn") if data.get("chosen_vpn") in ("incy", "happ") else getattr(app, "chosen_vpn", "incy"))),
            ("console_target", lambda: setattr(app, "console_target", str(data.get("console_target") or "desktop"))),
            ("console_shell", lambda: setattr(app, "console_shell", str(data.get("console_shell") or "powershell"))),
            ("user_led_state", lambda: setattr(app, "user_led_state", str(data.get("user_led_state") or "on"))),
            ("user_led_color", lambda: setattr(app, "user_led_color", str(data.get("user_led_color") or "255,150,125"))),
            ("user_led_brightness", lambda: setattr(app, "user_led_brightness", int(data.get("user_led_brightness", 160)))),
            ("antigravity_id_hashes", lambda: _restore_ag_hashes(app, data)),
        )
        for field, fn in restorers:
            try:
                fn()
            except Exception as exc:
                LOG.warning("Ignoring corrupt state.json field %r: %s", field, exc)
        get_card_ownership(app)


def save_app_state(app: Any, state_path: Path, lock: threading.RLock) -> bool:
    with lock:
        temp = state_path.with_suffix(f".tmp.{os.getpid()}.{threading.get_ident()}")
        try:
            state_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            if os.name != "nt":
                os.chmod(state_path.parent, 0o700)
            phys_btn = getattr(app, "physical_btn", None)
            raw_hashes = getattr(app, "antigravity_id_hashes", None)
            data = {
                "telegram_offset": getattr(app, "offset", 0),
                "physical_password": getattr(phys_btn, "saved_password", None),
                "physical_unlock_pattern": getattr(phys_btn, "saved_unlock_pattern", "CC"),
                "last_physical_morse_success_at": getattr(phys_btn, "last_physical_morse_success_at", 0.0),
                "physical_morse_unlock_eligible": getattr(phys_btn, "physical_morse_unlock_eligible", False),
                "esp_locked": getattr(phys_btn, "esp_locked", False),
                "scheduled_shutdown_ts": getattr(app, "scheduled_shutdown_ts", None),
                "pending_shutdown": {
                    "id": getattr(app, "pending_shutdown_cmd_id", None),
                    "started_at": getattr(app, "pending_shutdown_started_at", None),
                    "acknowledged": getattr(app, "shutdown_acknowledged", False),
                } if getattr(app, "pending_shutdown_cmd_id", None) else None,
                "active_player": {
                    "message_id": getattr(app, "active_player_message_id", None),
                    "chat_id": getattr(app, "active_player_chat_id", None),
                    "business_connection_id": getattr(app, "active_player_business_connection_id", None),
                    "is_photo": getattr(app, "active_player_is_photo", False),
                    "cover_url": getattr(app, "active_player_cover_url", None),
                } if getattr(app, "active_player_message_id", None) else None,
                "active_main_menu_message_id": getattr(app, "active_main_menu_message_id", None),
                "current_menu_view": getattr(app, "current_menu_view", "main"),
                "chosen_vpn": getattr(app, "chosen_vpn", "incy"),
                "console_target": getattr(app, "console_target", "desktop"),
                "console_shell": getattr(app, "console_shell", "powershell"),
                "user_led_state": getattr(app, "user_led_state", "on"),
                "user_led_color": getattr(app, "user_led_color", "255,150,125"),
                "user_led_brightness": getattr(app, "user_led_brightness", 160),
                "antigravity_id_hashes": dict(raw_hashes) if isinstance(raw_hashes, dict) else {},
            }
            if temp.exists():
                temp.unlink(missing_ok=True)
            fd = os.open(str(temp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh, indent=2, allow_nan=False)
            os.chmod(temp, 0o600)
            os.replace(temp, state_path)
            return True
        except Exception:
            LOG.exception("Could not save state.json")
            try:
                temp.unlink(missing_ok=True)
            except OSError as exc:
                LOG.debug("Failed removing temp state file %s: %s", temp, exc)
            return False
