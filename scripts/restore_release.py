"""Restore a verified release while preserving the current installation on failure."""

import hashlib
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path, PurePosixPath


def restore_release(base, release):
    base = Path(base)
    if not release or release in (".", "..") or "/" in release or "\\" in release:
        raise ValueError("Invalid release name")
    source = base / "releases" / release
    manifest = json.loads((source / "release_manifest.json").read_text(encoding="utf-8"))
    files = manifest.get("files")
    if not isinstance(files, dict) or not files:
        raise ValueError("Release manifest has no files")

    with tempfile.TemporaryDirectory(prefix=".restore-", dir=base) as temporary:
        stage = Path(temporary) / "stage"
        backup = Path(temporary) / "backup"
        paths = []
        for name, metadata in files.items():
            path = PurePosixPath(name)
            if path.is_absolute() or not path.parts or any(p in (".", "..") for p in path.parts) or "\\" in name:
                raise ValueError(f"Invalid release path: {name}")
            original = source.joinpath(*path.parts)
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
            paths.append(path)

        for path in paths:
            target = base.joinpath(*path.parts)
            if target.exists():
                saved = backup.joinpath(*path.parts)
                saved.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(target, saved)

        current_file = base / "current_release"
        prior_current = (
            current_file.read_text(encoding="utf-8").strip()
            if current_file.is_file()
            else ""
        )
        replaced = []
        try:
            for path in paths:
                target = base.joinpath(*path.parts)
                target.parent.mkdir(parents=True, exist_ok=True)
                os.replace(stage.joinpath(*path.parts), target)
                replaced.append(path)
            marker = Path(temporary) / "current_release"
            marker.write_text(release + "\n", encoding="utf-8")
            os.replace(marker, current_file)
            prev_file = base / "previous_release"
            if prior_current and prior_current != release:
                prev_marker = Path(temporary) / "previous_release"
                prev_marker.write_text(prior_current + "\n", encoding="utf-8")
                os.replace(prev_marker, prev_file)
            elif prev_file.exists():
                prev_file.unlink()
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
