"""Atomic persistence for local JSON state."""

import json
import logging
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, Optional

LOG = logging.getLogger(__name__)


def write_text_atomic(path: Path | str, content: str, *, mode: Optional[int] = None) -> None:
    """Write and fsync text into a sibling temporary file before atomic replace."""
    target_path = Path(path)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with NamedTemporaryFile(
            mode="w", encoding="utf-8", prefix=f".{target_path.name}.", suffix=".tmp",
            dir=target_path.parent, delete=False,
        ) as handle:
            temporary = Path(handle.name)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        if mode is not None:
            try:
                os.chmod(temporary, mode)
            except OSError:
                pass
        os.replace(temporary, target_path)
        if mode is not None:
            try:
                os.chmod(target_path, mode)
            except OSError:
                pass
    except BaseException:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                LOG.warning("Could not remove temporary file %s", temporary, exc_info=True)
        raise


def write_json_atomic(
    path: Path | str,
    payload: Any,
    *,
    indent: Optional[int] = None,
    ensure_ascii: bool = True,
) -> None:
    """Serialize JSON and write atomically via a sibling temporary file."""
    content = json.dumps(payload, indent=indent, ensure_ascii=ensure_ascii, allow_nan=False)
    write_text_atomic(path, content)
