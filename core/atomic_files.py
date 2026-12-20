"""Atomic persistence for local text, binary, and JSON state."""

from __future__ import annotations

import json
import logging
import os
import tempfile
from pathlib import Path
from typing import Any

LOG = logging.getLogger(__name__)


def write_bytes_atomic(
    path: Path | str,
    content: bytes,
    *,
    mode: int | None = None,
    parent_mode: int | None = None,
    verify_readback: bool = False,
) -> None:
    """Write and fsync bytes into a unique sibling temp file before atomic replace."""
    target_path = Path(path)
    if parent_mode is not None:
        target_path.parent.mkdir(mode=parent_mode, parents=True, exist_ok=True)
        if os.name != "nt":
            os.chmod(target_path.parent, parent_mode)
    else:
        target_path.parent.mkdir(parents=True, exist_ok=True)

    # mkstemp opens with O_CREAT | O_EXCL | 0o600 and guarantees a unique sibling filename.
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target_path.name}.tmp.",
        suffix="",
        dir=str(target_path.parent),
    )
    temporary = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        if mode is not None:
            os.chmod(temporary, mode)
        os.replace(temporary, target_path)
        if mode is not None and os.name != "nt":
            os.chmod(target_path, mode)
    except BaseException:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            LOG.warning("Could not remove temporary file %s", temporary, exc_info=True)
        raise

    if verify_readback and target_path.read_bytes() != content:
        raise RuntimeError(f"Atomic file write could not be confirmed: {target_path}")


def write_text_atomic(
    path: Path | str,
    content: str,
    *,
    mode: int | None = None,
    parent_mode: int | None = None,
    verify_readback: bool = False,
) -> None:
    """Write and fsync UTF-8 text into a unique sibling temp file before atomic replace."""
    write_bytes_atomic(
        path,
        content.encode("utf-8"),
        mode=mode,
        parent_mode=parent_mode,
        verify_readback=verify_readback,
    )


def write_json_atomic(
    path: Path | str,
    payload: Any,
    *,
    indent: int | None = None,
    ensure_ascii: bool = True,
    mode: int | None = None,
    parent_mode: int | None = None,
    verify_readback: bool = False,
) -> None:
    """Serialize JSON and write atomically via a unique sibling temp file."""
    content = json.dumps(payload, indent=indent, ensure_ascii=ensure_ascii, allow_nan=False)
    write_text_atomic(
        path,
        content,
        mode=mode,
        parent_mode=parent_mode,
        verify_readback=verify_readback,
    )
