"""Restore a verified release while preserving the current symlink on failure."""

import hashlib
import json
import os
import re
import sys
import tempfile
from pathlib import Path, PurePosixPath


def _atomic_write_text(target: Path, content: str, *, mode: int = 0o644) -> None:
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.tmp.", dir=target.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, target)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _atomic_swap_symlink(link_path: Path, target_str: str) -> None:
    # Unlinking a freshly reserved random path leaves no pre-existing entry before symlink creation,
    # then os.replace() swaps the production symlink in a single rename syscall.
    fd, tmp_name = tempfile.mkstemp(prefix=f".{link_path.name}.tmp.", dir=link_path.parent)
    os.close(fd)
    tmp_path = Path(tmp_name)
    tmp_path.unlink(missing_ok=True)
    try:
        os.symlink(target_str, tmp_path)
        os.replace(tmp_path, link_path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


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

    current_marker_name = "current_release"
    previous_marker_name = "previous_release"
    release_markers = {current_marker_name, previous_marker_name, "current"}
    seen_paths: set[PurePosixPath] = set()

    for name, metadata in files.items():
        path = PurePosixPath(name)
        if (
            path.is_absolute()
            or not path.parts
            or ".." in path.parts
            or "\\" in name
            or path.parts[0] in release_markers
            or path in seen_paths
        ):
            raise ValueError(f"Invalid release path: {name}")
        seen_paths.add(path)
        original = source.joinpath(*path.parts)
        if not original.resolve().is_relative_to(source):
            raise ValueError(f"Release path escapes its directory: {name}")
        if not original.is_file() or not isinstance(metadata, dict):
            raise ValueError(f"Missing release file: {name}")
        digest_state = hashlib.sha256()
        with original.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest_state.update(chunk)
        if digest_state.hexdigest() != metadata.get("sha256"):
            raise ValueError(f"Release hash mismatch: {name}")

    current_link = base / "current"
    if current_link.exists() and not current_link.is_symlink():
        raise ValueError("Expected 'current' to be a symlink before restore")

    prior_link_target = os.readlink(current_link) if current_link.is_symlink() else None
    current_file = base / current_marker_name
    previous_file = base / previous_marker_name
    had_current_file = current_file.is_file()
    prior_current_text = current_file.read_text(encoding="utf-8") if had_current_file else ""
    had_previous_file = previous_file.is_file()
    prior_previous_text = previous_file.read_text(encoding="utf-8") if had_previous_file else ""

    next_target = f"releases/{release}"
    _atomic_swap_symlink(current_link, next_target)
    try:
        _atomic_write_text(current_file, release + "\n")
        prior_tag = prior_current_text.strip()
        if prior_tag and prior_tag != release:
            _atomic_write_text(previous_file, prior_tag + "\n")
        else:
            previous_file.unlink(missing_ok=True)
    except BaseException:
        if had_previous_file:
            try:
                _atomic_write_text(previous_file, prior_previous_text)
            except OSError:
                pass
        else:
            try:
                previous_file.unlink(missing_ok=True)
            except OSError:
                pass

        if had_current_file:
            try:
                _atomic_write_text(current_file, prior_current_text)
            except OSError:
                pass
        else:
            try:
                current_file.unlink(missing_ok=True)
            except OSError:
                pass

        if prior_link_target is not None:
            _atomic_swap_symlink(current_link, prior_link_target)
        else:
            current_link.unlink(missing_ok=True)
        raise


if __name__ == "__main__":
    restore_release(sys.argv[1], sys.argv[2])
