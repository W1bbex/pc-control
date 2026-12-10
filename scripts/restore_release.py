"""Restore a verified release while preserving the current installation on failure."""

import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path, PurePosixPath


def restore_release(base, release):
    base = Path(base).resolve()
    if release in (".", "..") or not re.fullmatch(r"[a-zA-Z0-9._-]+", release):
        raise ValueError("Invalid release name")
    source = (base / "releases" / release).resolve()
    if not source.is_relative_to(base / "releases"):
        raise ValueError("Release directory escapes the releases directory")
    manifest = json.loads((source / "release_manifest.json").read_text(encoding="utf-8"))
    files = manifest.get("files")
    if not isinstance(files, dict) or not files:
        raise ValueError("Release manifest has no files")

    current_marker = PurePosixPath("current_release")
    previous_marker = PurePosixPath("previous_release")
    release_markers = {current_marker.name, previous_marker.name}

    with tempfile.TemporaryDirectory(prefix=".restore-", dir=base) as temporary:
        stage = Path(temporary) / "stage"
        backup = Path(temporary) / "backup"
        operations: dict[PurePosixPath, Path | None] = {}
        for name, metadata in files.items():
            path = PurePosixPath(name)
            if (
                path.is_absolute() or not path.parts or ".." in path.parts or "\\" in name
                or path.parts[0] in release_markers or path in operations
            ):
                raise ValueError(f"Invalid release path: {name}")
            original = source.joinpath(*path.parts)
            target = base.joinpath(*path.parts)
            if not original.resolve().is_relative_to(source) or not target.resolve().is_relative_to(base):
                raise ValueError(f"Release path escapes its directory: {name}")
            if not original.is_file() or not isinstance(metadata, dict):
                raise ValueError(f"Missing release file: {name}")
            destination = stage.joinpath(*path.parts)
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(original, destination)
            digest_state = hashlib.sha256()
            with destination.open("rb") as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    digest_state.update(chunk)
            digest = digest_state.hexdigest()
            if digest != metadata.get("sha256"):
                raise ValueError(f"Release hash mismatch: {name}")
            operations[path] = destination

        current_file = base / current_marker
        prior_current = current_file.read_text(encoding="utf-8").strip() if current_file.is_file() else ""
        next_current = stage / current_marker
        next_current.write_text(release + "\n", encoding="utf-8")
        operations[current_marker] = next_current

        if prior_current and prior_current != release:
            next_previous = stage / previous_marker
            next_previous.write_text(prior_current + "\n", encoding="utf-8")
            operations[previous_marker] = next_previous
        else:
            operations[previous_marker] = None

        for path in operations:
            target = base.joinpath(*path.parts)
            if target.exists():
                saved = backup.joinpath(*path.parts)
                saved.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(target, saved)

        replaced = []
        try:
            for path, replacement in operations.items():
                target = base.joinpath(*path.parts)
                if replacement is None:
                    target.unlink(missing_ok=True)
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    os.replace(replacement, target)
                replaced.append(path)
        except Exception:
            for path in reversed(replaced):
                target = base.joinpath(*path.parts)
                saved = backup.joinpath(*path.parts)
                if saved.exists():
                    os.replace(saved, target)
                else:
                    target.unlink(missing_ok=True)
            raise


if __name__ == "__main__":
    restore_release(sys.argv[1], sys.argv[2])
