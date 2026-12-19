#!/usr/bin/env python3
"""In-flight desktop activity query tracking paired with card leases."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional

from .card_ownership import CardLease, discard_card_lease, is_card_owner, pop_card_lease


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

    def clear(self) -> list[str]:
        removed_ids = list(self._entries)
        self._entries.clear()
        self._latest_req_id = None
        return removed_ids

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


def register_pending_activity(
    app: Any, req_id: str, chat_id: int, msg_id: Optional[int], now: float
) -> PendingActivityEntry:
    """Register a pending activity request in app.pending_activity_store."""
    return _get_or_create_activity_store(app).register(req_id, chat_id, msg_id, now)


def cancel_pending_activity(app: Any, req_id: str) -> Optional[PendingActivityEntry]:
    """Cancel a pending activity request and discard its card lease."""
    discard_card_lease(app, req_id)
    return _get_or_create_activity_store(app).cancel(req_id)


def clear_pending_activity(app: Any) -> None:
    """Clear all pending activity requests and leases when navigating away to main menu."""
    store = _get_or_create_activity_store(app)
    for req_id in store.clear():
        discard_card_lease(app, req_id)


def consume_pending_activity(app: Any, resp_req_id: Optional[str]) -> Optional[PendingActivityEntry]:
    """Pop matching pending activity request, ignoring stale req_ids."""
    return _get_or_create_activity_store(app).consume(resp_req_id)


def expire_pending_activity_with_leases(
    app: Any, now: float, ttl: float = 15.0
) -> list[tuple[int, Optional[int], Optional[CardLease]]]:
    """Expire stale pending activity requests, filtering out requests whose card lease is no longer owned."""
    store = _get_or_create_activity_store(app)
    result: list[tuple[int, Optional[int], Optional[CardLease]]] = []
    for entry in store.expire_entries(now, ttl=ttl):
        lease = pop_card_lease(app, entry.req_id)
        if lease is not None and not is_card_owner(app, lease):
            continue
        if entry.chat_id:
            result.append((entry.chat_id, entry.msg_id, lease))
    return result


def expire_pending_activity(app: Any, now: float, ttl: float = 15.0) -> list[tuple[int, Optional[int]]]:
    """Expire stale pending activity requests and return (chat_id, msg_id) tuples still owning their card."""
    return [(chat_id, msg_id) for chat_id, msg_id, _lease in expire_pending_activity_with_leases(app, now, ttl=ttl)]
