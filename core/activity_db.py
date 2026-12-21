#!/usr/bin/env python3
"""SQLite-backed activity database for PCControlAgent.
Stores window foreground sessions, durations, and app timestamps with high-performance indexing.
"""

from __future__ import annotations

import logging
import math
import sqlite3
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

LOG = logging.getLogger("activity_db")

_parent = Path(__file__).resolve().parent
BASE_DIR = _parent.parent if _parent.name == "core" else _parent
DATA_DIR = BASE_DIR / "data"
_data_db = DATA_DIR / "activity.db"
_root_db = BASE_DIR / "activity.db"
DB_PATH = _data_db if _data_db.exists() or not _root_db.exists() else _root_db



class ActivityDB:
    def __init__(self, db_path: Path | None = None):
        self.db_path = Path(db_path) if db_path else DB_PATH
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn: sqlite3.Connection | None = None
        self._recent_session_keys: deque[tuple[str, float]] = deque(maxlen=64)
        self._init_db()

    def _get_connection(self) -> sqlite3.Connection:
        if self._conn is None:
            conn = sqlite3.connect(
                str(self.db_path),
                timeout=30.0,
                check_same_thread=False
            )
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA busy_timeout=30000;")
            self._conn = conn
        return self._conn

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
                except sqlite3.Error as exc:
                    LOG.debug("WAL checkpoint on close skipped: %s", exc)
                try:
                    self._conn.close()
                except sqlite3.Error as exc:
                    LOG.debug("SQLite close failed: %s", exc)
                self._conn = None

    def __del__(self) -> None:
        conn = getattr(self, "_conn", None)
        self._conn = None
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                # Interpreter teardown may already have closed logging handlers.
                pass

    def _init_db(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            conn = self._get_connection()
            with conn:
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS app_sessions (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        app_name TEXT NOT NULL,
                        window_title TEXT,
                        exe_path TEXT,
                        started_at REAL NOT NULL,
                        ended_at REAL NOT NULL,
                        duration_sec REAL NOT NULL,
                        started_iso TEXT NOT NULL,
                        ended_iso TEXT NOT NULL,
                        date_str TEXT NOT NULL,
                        time_str TEXT NOT NULL,
                        emoji_id TEXT
                    );
                """)
                # Auto-migrate schema for legacy databases missing emoji_id
                cursor = conn.execute("PRAGMA table_info(app_sessions);")
                columns = [row["name"] for row in cursor.fetchall()]
                if "emoji_id" not in columns:
                    conn.execute("ALTER TABLE app_sessions ADD COLUMN emoji_id TEXT;")

                conn.execute("CREATE INDEX IF NOT EXISTS idx_sessions_date ON app_sessions(date_str);")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_sessions_time_range ON app_sessions(started_at, ended_at);")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_sessions_app ON app_sessions(app_name);")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_sessions_ended_at ON app_sessions(ended_at);")

    def record_session(
        self,
        app_name: str,
        window_title: str | None,
        exe_path: str | None,
        started_at: float,
        ended_at: float,
        emoji_id: str | None = None
    ) -> int | None:
        duration = max(0.0, round(ended_at - started_at, 2))
        if duration < 0.2:
            return None  # Filter out transient flickers

        start_dt = datetime.fromtimestamp(started_at).astimezone()
        end_dt = datetime.fromtimestamp(ended_at).astimezone()

        date_str = start_dt.strftime("%Y-%m-%d")
        time_str = start_dt.strftime("%H:%M:%S")
        started_iso = start_dt.isoformat(timespec="seconds")
        ended_iso = end_dt.isoformat(timespec="seconds")

        with self._lock:
            conn = self._get_connection()
            try:
                with conn:
                    cursor = conn.execute(
                        """
                        INSERT INTO app_sessions (
                            app_name, window_title, exe_path, started_at, ended_at,
                            duration_sec, started_iso, ended_iso, date_str, time_str, emoji_id
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            app_name or "unknown",
                            window_title or "",
                            exe_path or "",
                            started_at,
                            ended_at,
                            duration,
                            started_iso,
                            ended_iso,
                            date_str,
                            time_str,
                            emoji_id or ""
                        )
                    )
                    self._recent_session_keys.append((app_name or "unknown", round(float(started_at), 3)))
                    return cursor.lastrowid
            except Exception as e:
                LOG.exception("Failed to record session for %s: %s", app_name, e)
                raise

    def has_recorded_session(self, app_name: str, started_at: float) -> bool:
        """Return True if a session with matching app_name and started_at was already persisted."""
        try:
            started_val = float(started_at)
        except (TypeError, ValueError):
            return False
        target_key = (app_name or "unknown", round(started_val, 3))
        with self._lock:
            if target_key in self._recent_session_keys:
                return True
            conn = self._get_connection()
            row = conn.execute(
                "SELECT 1 FROM app_sessions WHERE app_name = ? AND ABS(started_at - ?) < 0.01 LIMIT 1",
                (app_name or "unknown", started_val),
            ).fetchone()
            return row is not None

    def get_activity_at(self, target_ts: float) -> dict[str, Any] | None:
        """Find the active app and window at an exact timestamp."""
        with self._lock:
            conn = self._get_connection()
            row = conn.execute(
                """
                SELECT * FROM app_sessions
                WHERE started_at <= ? AND ended_at >= ?
                ORDER BY started_at DESC
                LIMIT 1
                """,
                (target_ts, target_ts)
            ).fetchone()
            return dict(row) if row else None

    @staticmethod
    def _day_bounds_ts(date_str: str) -> tuple[float, float] | None:
        try:
            naive_start = datetime.strptime(date_str.strip(), "%Y-%m-%d")
        except (ValueError, AttributeError):
            return None
        day_start = naive_start.astimezone()
        day_end = (naive_start + timedelta(days=1)).astimezone()
        return day_start.timestamp(), day_end.timestamp()

    @classmethod
    def _resolve_day_bounds(
        cls,
        date_str: str,
        *,
        day_start_ts: float | None = None,
        day_end_ts: float | None = None,
    ) -> tuple[float, float] | None:
        if day_start_ts is not None and day_end_ts is not None:
            try:
                start_val = float(day_start_ts)
                end_val = float(day_end_ts)
            except (TypeError, ValueError):
                return None
            if not (math.isfinite(start_val) and math.isfinite(end_val) and end_val > start_val):
                return None
            return start_val, end_val
        return cls._day_bounds_ts(date_str)

    def prune_old_sessions(self, retention_days: int, *, now: float | None = None) -> int:
        """Delete closed sessions older than retention_days based on ended_at."""
        if retention_days is None or isinstance(retention_days, bool):
            return 0
        try:
            days = int(retention_days)
        except (TypeError, ValueError):
            return 0
        if days <= 0:
            return 0
        now_ts = time.time() if now is None else float(now)
        if not math.isfinite(now_ts):
            return 0
        cutoff_ts = now_ts - (days * 86400.0)
        with self._lock:
            conn = self._get_connection()
            with conn:
                cursor = conn.execute(
                    "DELETE FROM app_sessions WHERE ended_at < ?",
                    (cutoff_ts,),
                )
                return cursor.rowcount if cursor.rowcount is not None and cursor.rowcount >= 0 else 0

    def get_day_summary(
        self,
        date_str: str,
        *,
        day_start_ts: float | None = None,
        day_end_ts: float | None = None,
    ) -> list[dict[str, Any]]:
        """Get aggregate usage per app clipped to the bounds of a specific day."""
        bounds = self._resolve_day_bounds(
            date_str,
            day_start_ts=day_start_ts,
            day_end_ts=day_end_ts,
        )
        if bounds is None:
            return []
        day_start_ts, day_end_ts = bounds
        with self._lock:
            conn = self._get_connection()
            rows = conn.execute(
                """
                SELECT
                    app_name,
                    ROUND(SUM(MAX(0.0, MIN(ended_at, ?) - MAX(started_at, ?))), 1) as total_duration,
                    COUNT(*) as sessions_count,
                    COALESCE(MAX(CASE WHEN emoji_id != '' THEN emoji_id END), '') as emoji_id
                FROM app_sessions
                WHERE ended_at > ? AND started_at < ?
                GROUP BY app_name
                HAVING total_duration > 0
                ORDER BY total_duration DESC
                """,
                (day_end_ts, day_start_ts, day_start_ts, day_end_ts)
            ).fetchall()
            return [dict(r) for r in rows]

    def get_day_timeline(
        self,
        date_str: str,
        limit: int = 50,
        *,
        day_start_ts: float | None = None,
        day_end_ts: float | None = None,
    ) -> list[dict[str, Any]]:
        """Get chronological list of window switches clipped to a specific day."""
        bounds = self._resolve_day_bounds(
            date_str,
            day_start_ts=day_start_ts,
            day_end_ts=day_end_ts,
        )
        if bounds is None:
            return []
        day_start_ts, day_end_ts = bounds
        with self._lock:
            conn = self._get_connection()
            rows = conn.execute(
                """
                SELECT * FROM app_sessions
                WHERE ended_at > ? AND started_at < ?
                ORDER BY MAX(started_at, ?) DESC
                LIMIT ?
                """,
                (day_start_ts, day_end_ts, day_start_ts, limit)
            ).fetchall()

        results: list[dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            clipped_start = max(float(item["started_at"]), day_start_ts)
            clipped_end = min(float(item["ended_at"]), day_end_ts)
            if clipped_end <= clipped_start:
                continue
            if clipped_start != item["started_at"] or clipped_end != item["ended_at"]:
                s_dt = datetime.fromtimestamp(clipped_start).astimezone()
                e_dt = datetime.fromtimestamp(clipped_end).astimezone()
                item["started_at"] = clipped_start
                item["ended_at"] = clipped_end
                item["duration_sec"] = round(clipped_end - clipped_start, 2)
                item["started_iso"] = s_dt.isoformat(timespec="seconds")
                item["ended_iso"] = e_dt.isoformat(timespec="seconds")
                item["date_str"] = s_dt.strftime("%Y-%m-%d")
                item["time_str"] = s_dt.strftime("%H:%M:%S")
            results.append(item)
        return results


def _clip_live_session(
    live_session: dict[str, Any] | None,
    day_start_ts: float,
    day_end_ts: float,
) -> dict[str, Any] | None:
    if not isinstance(live_session, dict):
        return None
    app_name = str(live_session.get("app_name") or "").strip()
    if not app_name:
        return None
    try:
        started_at = float(live_session["started_at"])
        ended_at = float(live_session["ended_at"])
        b_start = float(day_start_ts)
        b_end = float(day_end_ts)
    except (KeyError, TypeError, ValueError):
        return None
    if not (
        math.isfinite(started_at)
        and math.isfinite(ended_at)
        and math.isfinite(b_start)
        and math.isfinite(b_end)
        and b_end > b_start
    ):
        return None
    clipped_start = max(started_at, b_start)
    clipped_end = min(ended_at, b_end)
    duration = clipped_end - clipped_start
    if duration < 0.2:
        return None
    return {
        "app_name": app_name,
        "window_title": str(live_session.get("window_title") or ""),
        "exe_path": str(live_session.get("exe_path") or ""),
        "started_at": clipped_start,
        "ended_at": clipped_end,
        "duration": duration,
        "emoji_id": str(live_session.get("emoji_id") or ""),
    }


def merge_live_session_into_summary(
    summary: list[dict[str, Any]],
    live_session: dict[str, Any] | None,
    day_start_ts: float,
    day_end_ts: float,
) -> list[dict[str, Any]]:
    """Return a copy of summary merged with the active in-memory session clipped to the day bounds."""
    merged = [dict(item) for item in summary]
    clipped = _clip_live_session(live_session, day_start_ts, day_end_ts)
    if clipped is None:
        return merged

    matched = None
    for item in merged:
        if item.get("app_name") == clipped["app_name"]:
            matched = item
            break

    if matched is not None:
        prev_dur = float(matched.get("total_duration") or 0.0)
        matched["total_duration"] = round(prev_dur + clipped["duration"], 1)
        matched["sessions_count"] = int(matched.get("sessions_count") or 0) + 1
        if not matched.get("emoji_id") and clipped["emoji_id"]:
            matched["emoji_id"] = clipped["emoji_id"]
    else:
        merged.append({
            "app_name": clipped["app_name"],
            "total_duration": round(clipped["duration"], 1),
            "sessions_count": 1,
            "emoji_id": clipped["emoji_id"],
        })

    merged.sort(key=lambda r: (-float(r.get("total_duration") or 0.0), str(r.get("app_name") or "")))
    return merged


def merge_live_session_into_timeline(
    timeline: list[dict[str, Any]],
    live_session: dict[str, Any] | None,
    day_start_ts: float,
    day_end_ts: float,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """Return a copy of timeline merged with the active in-memory session clipped to the day bounds."""
    merged = [dict(item) for item in timeline]
    clipped = _clip_live_session(live_session, day_start_ts, day_end_ts)
    if clipped is None:
        return merged[:limit] if limit >= 0 else merged
    for item in merged:
        if (
            item.get("app_name") == clipped["app_name"]
            and abs(float(item.get("started_at") or 0.0) - clipped["started_at"]) < 0.01
        ):
            return merged[:limit] if limit >= 0 else merged

    s_dt = datetime.fromtimestamp(clipped["started_at"], tz=timezone.utc).astimezone()
    e_dt = datetime.fromtimestamp(clipped["ended_at"], tz=timezone.utc).astimezone()
    merged.append({
        "app_name": clipped["app_name"],
        "window_title": clipped["window_title"],
        "exe_path": clipped["exe_path"],
        "started_at": clipped["started_at"],
        "ended_at": clipped["ended_at"],
        "duration_sec": round(clipped["duration"], 2),
        "started_iso": s_dt.isoformat(timespec="seconds"),
        "ended_iso": e_dt.isoformat(timespec="seconds"),
        "date_str": s_dt.strftime("%Y-%m-%d"),
        "time_str": s_dt.strftime("%H:%M:%S"),
        "emoji_id": clipped["emoji_id"],
        "active": True,
    })
    merged.sort(key=lambda r: float(r.get("started_at") or 0.0), reverse=True)
    return merged[:limit] if limit >= 0 else merged


@dataclass(slots=True)
class _ActivityDbState:
    db: ActivityDB | None = None
    lock: threading.Lock = field(default_factory=threading.Lock)


_DB_STATE = _ActivityDbState()


def get_activity_db() -> ActivityDB:
    if _DB_STATE.db is None:
        with _DB_STATE.lock:
            if _DB_STATE.db is None:
                _DB_STATE.db = ActivityDB()
    return _DB_STATE.db


def close_activity_db() -> None:
    """Close and clear the shared ActivityDB singleton if initialized."""
    with _DB_STATE.lock:
        db = _DB_STATE.db
        _DB_STATE.db = None
    if db is not None:
        db.close()
