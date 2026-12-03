"""Atomic persistence for local JSON state."""

import json
import logging
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

LOG = logging.getLogger(__name__)


def write_json_atomic(path: Path, payload: dict) -> None:
    """Write and flush a sibling temporary file before replacing the target."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with NamedTemporaryFile(
            mode="w", encoding="utf-8", prefix=f".{path.name}.", suffix=".tmp",
            dir=path.parent, delete=False,
        ) as handle:
            temporary = Path(handle.name)
            json.dump(payload, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                LOG.warning("Could not remove temporary JSON file %s", temporary, exc_info=True)
        raise
