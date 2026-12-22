#!/usr/bin/env python3
"""Active Telegram card ownership, leases, and guarded delivery helpers."""

from __future__ import annotations

import inspect
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class CardLease:
    """Snapshot of the active Telegram card ownership at async-dispatch time."""

    chat_id: int | None
    message_id: int | None
    view: str
    revision: int


@dataclass(slots=True)
class CardOwnership:
    """Single source of truth for the active Telegram card's chat, message_id, view, and revision."""

    chat_id: int | None = None
    message_id: int | None = None
    view: str = "main"
    revision: int = 0

    def navigate(
        self,
        view: str,
        *,
        chat_id: int | None = None,
        message_id: int | None = None,
        update_message_id: bool = False,
    ) -> int:
        self.view = view
        if chat_id is not None:
            self.chat_id = chat_id
        if update_message_id or message_id is not None:
            self.message_id = message_id
        self.revision += 1
        return self.revision

    def replace_message_id(self, expected_message_id: int | None, new_message_id: int) -> bool:
        if expected_message_id is not None and self.message_id != expected_message_id:
            return False
        self.message_id = new_message_id
        return True

    def capture(
        self,
        *,
        chat_id: int | None = None,
        message_id: int | None = None,
        view: str | None = None,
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


def _as_opt_int(val: Any) -> int | None:
    return val if (isinstance(val, int) and not isinstance(val, bool)) else None


def get_card_ownership(app: Any) -> CardOwnership:
    """Return app's CardOwnership, creating it once from legacy menu fields if missing."""
    ownership = getattr(app, "card_ownership", None)
    if isinstance(ownership, CardOwnership):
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
    )
    app.card_ownership = ownership
    return ownership


def navigate_card(
    app: Any,
    view: str,
    *,
    chat_id: int | None = None,
    message_id: int | None = None,
    set_main_menu_id: bool = False,
) -> int:
    """Advance card ownership to a new view/message and mirror public menu fields."""
    ownership = get_card_ownership(app)
    rev = ownership.navigate(view, chat_id=chat_id, message_id=message_id)
    app.current_menu_view = ownership.view
    app._menu_nav_gen = rev
    if set_main_menu_id and message_id is not None:
        app.active_main_menu_message_id = message_id
    return rev


def capture_card_lease(
    app: Any,
    *,
    chat_id: int | None = None,
    message_id: int | None = None,
    view: str | None = None,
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
    chat_id: int | None = None,
    message_id: int | None = None,
    view: str | None = None,
) -> CardLease:
    """Capture and associate a CardLease with an in-flight async request key."""
    lease = capture_card_lease(app, chat_id=chat_id, message_id=message_id, view=view)
    _get_or_create_card_leases(app)[key] = lease
    return lease


def pop_card_lease(app: Any, key: str | None) -> CardLease | None:
    """Pop and return the stored CardLease for key, if present."""
    if not key:
        return None
    leases = getattr(app, "pending_card_leases", None)
    if isinstance(leases, dict):
        lease = leases.pop(key, None)
        return lease if isinstance(lease, CardLease) else None
    return None


def discard_card_lease(app: Any, key: str | None) -> None:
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
    lease: CardLease | None = None,
    lock: Any = None,
    reply_markup: Any = None,
    message_id: int | None = None,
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
