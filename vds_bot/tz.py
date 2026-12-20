#!/usr/bin/env python3
"""Shared timezone helpers for the VDS bot service."""

from __future__ import annotations

from datetime import timedelta, timezone, tzinfo

MOSCOW: tzinfo
try:
    from zoneinfo import ZoneInfo

    MOSCOW = ZoneInfo("Europe/Moscow")
except Exception:
    MOSCOW = timezone(timedelta(hours=3))
