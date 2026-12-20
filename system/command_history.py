"""Persistence for the system agent's bounded command history."""

from __future__ import annotations

import json
import logging
from pathlib import Path

from core.atomic_files import write_json_atomic

LOG = logging.getLogger(__name__)
MAX_PROCESSED_IDS = 50
MAX_COMMAND_ID_LENGTH = 80


def _read_ids(path: Path) -> list[str]:
    data = json.loads(path.read_text(encoding="utf-8"))
    ids = data.get("processed_ids") if isinstance(data, dict) else None
    if not isinstance(ids, list) or any(
        not isinstance(item, str) or not item or len(item) > MAX_COMMAND_ID_LENGTH for item in ids
    ):
        raise ValueError(f"Invalid command history in {path}")
    return ids[-MAX_PROCESSED_IDS:]


def _backup_path(path: Path) -> Path:
    return path.with_name(f"{path.name}.bak")


def resolve_command_history_path(base_dir: Path, data_dir: Path) -> Path:
    primary = data_dir / "boot-state.json"
    legacy = base_dir / primary.name
    if not (primary.exists() or _backup_path(primary).exists()):
        if legacy.exists() or _backup_path(legacy).exists():
            return legacy
    return primary


def load_command_history(path: Path) -> list[str]:
    backup = _backup_path(path)
    try:
        committed = _read_ids(backup)
    except (FileNotFoundError, ValueError) as backup_error:
        try:
            primary = _read_ids(path)
        except FileNotFoundError:
            if not isinstance(backup_error, FileNotFoundError):
                raise ValueError(f"No valid backup for system command history: {path}") from backup_error
            primary = []
        except ValueError as primary_error:
            raise ValueError(f"No valid backup for system command history: {path}") from primary_error
        # A legacy primary or the first startup needs a committed recovery point.
        write_json_atomic(backup, {"processed_ids": primary})
        return primary

    try:
        primary = _read_ids(path)
    except (FileNotFoundError, ValueError):
        LOG.warning("Using committed system command history from %s", backup)
    else:
        if primary != committed:
            LOG.warning("Primary system command history differs from committed backup %s", backup)
    return committed


def save_command_history(path: Path, ids: list[str]) -> None:
    payload = {"processed_ids": ids[-MAX_PROCESSED_IDS:]}
    write_json_atomic(path, payload)
    # Commands may be dispatched only after the recovery copy is committed.
    write_json_atomic(_backup_path(path), payload)
