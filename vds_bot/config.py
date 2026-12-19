"""Centralized environment variable access for vds_bot."""

from __future__ import annotations

import os


def get_env(name: str, default: str = "") -> str:
    """Return environment variable value or default when unset."""
    val = os.environ.get(name)
    return val if val is not None else default
