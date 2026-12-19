"""Manifest building, validation, archive verification, and rotation for code backups."""

from __future__ import annotations

import hashlib
import json
import logging
import time
import zipfile
from datetime import datetime
from pathlib import Path

try:
    from scripts.backup_collectors import VDS_MANIFEST_FILES, read_local_code_files
except ImportError:
    from backup_collectors import VDS_MANIFEST_FILES, read_local_code_files

MAX_BACKUP_RETENTION = 12  # Keep last 12 weekly archives


def _is_nonneg_int(val: object) -> bool:
    return isinstance(val, int) and not isinstance(val, bool) and val >= 0


def _is_valid_manifest(manifest: object) -> bool:
    """Validate structure and nested member types of a backup manifest dictionary."""
    if not isinstance(manifest, dict) or not manifest:
        return False
    combined = manifest.get("combined_sha256")
    if not isinstance(combined, str) or not combined:
        return False
    if not _is_nonneg_int(manifest.get("total_code_bytes")):
        return False
    files = manifest.get("files")
    if not isinstance(files, dict):
        return False
    for key, meta in files.items():
        if not isinstance(key, str) or not key.startswith(("local:", "vds:")):
            return False
        if not isinstance(meta, dict):
            return False
        if not isinstance(meta.get("sha256"), str):
            return False
        if not _is_nonneg_int(meta.get("size")):
            return False
    return True


def _manifest_mode(manifest: dict) -> str:
    if manifest.get("incomplete") is True or manifest.get("backup_mode") == "partial":
        return "partial"
    files = manifest.get("files")
    if isinstance(files, dict) and any(k.startswith("vds:") for k in files):
        return "full"
    return "local"


def _mode_state_file(state_file: Path, mode: str) -> Path:
    return state_file.with_name(f"{state_file.stem}.{mode}{state_file.suffix}")


def _read_manifest_file(path: Path, logger: logging.Logger) -> dict | None:
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.warning("Failed to read previous state file %s: %s", path.name, exc)
        return None
    if not _is_valid_manifest(loaded):
        logger.warning("Ignoring malformed previous state in %s", path.name)
        return None
    return loaded


def _load_previous_manifest(state_file: Path, run_mode: str, logger: logging.Logger) -> dict:
    mode_file = _mode_state_file(state_file, run_mode)
    if mode_file.exists():
        loaded = _read_manifest_file(mode_file, logger)
        return loaded if loaded is not None else {}
    if state_file.exists():
        loaded = _read_manifest_file(state_file, logger)
        if loaded is not None and _manifest_mode(loaded) == run_mode:
            return loaded
    return {}


def build_manifest(
    local_files: list[Path] | dict[str, bytes],
    vds_files: dict[str, bytes],
    base_path: Path,
) -> dict:
    file_map = {}
    total_bytes = 0
    tree_hasher = hashlib.sha256()

    local_blobs = (
        {k: local_files[k] for k in sorted(local_files)}
        if isinstance(local_files, dict)
        else read_local_code_files(local_files, base_path)
    )

    for rel, content in local_blobs.items():
        h = hashlib.sha256(content).hexdigest()
        size = len(content)
        total_bytes += size
        file_map[f"local:{rel}"] = {"size": size, "sha256": h}
        tree_hasher.update(f"{rel}:{h}\n".encode("utf-8"))

    for fn, content in sorted(vds_files.items()):
        h = hashlib.sha256(content).hexdigest()
        size = len(content)
        total_bytes += size
        file_map[f"vds:{fn}"] = {"size": size, "sha256": h}
        tree_hasher.update(f"vds:{fn}:{h}\n".encode("utf-8"))

    return {
        "timestamp": int(time.time()),
        "iso_date": datetime.now().isoformat(timespec="seconds"),
        "total_code_bytes": total_bytes,
        "total_files": len(file_map),
        "combined_sha256": tree_hasher.hexdigest(),
        "files": file_map,
    }


def compare_manifests(current: dict, previous: dict) -> tuple[bool, list[str], int]:
    if not _is_valid_manifest(previous):
        return True, ["Initial backup (no previous state found)"], current["total_code_bytes"]

    if current["combined_sha256"] == previous.get("combined_sha256"):
        return False, [], 0

    curr_files = current["files"]
    prev_files = previous["files"]

    changes: list[str] = []
    for k, v in curr_files.items():
        if k not in prev_files:
            changes.append(f"+ Added: {k} ({v['size']} bytes)")
        elif v["sha256"] != prev_files[k]["sha256"]:
            delta = v["size"] - prev_files[k]["size"]
            sign = "+" if delta >= 0 else ""
            changes.append(f"~ Modified: {k} (delta {sign}{delta} bytes)")

    for k in prev_files:
        if k not in curr_files:
            changes.append(f"- Removed: {k}")

    size_delta = current["total_code_bytes"] - previous["total_code_bytes"]
    return True, changes, size_delta


def _read_verified_archive_manifest(arc_path: Path) -> dict:
    """Read an archive only if every member matches the manifest."""
    with zipfile.ZipFile(arc_path, "r") as zf:
        names = zf.namelist()
        if len(set(names)) != len(names):
            raise ValueError("Duplicate archive members")
        manifest = json.loads(zf.read("backup_manifest.json").decode("utf-8"))
        if not _is_valid_manifest(manifest):
            raise ValueError("Invalid archive manifest")
        expected_paths = {"backup_manifest.json"}
        for key, meta in manifest["files"].items():
            scope, relative_path = key.split(":", 1)
            prefix = "local" if scope == "local" else "vds_server_live"
            arc_name = f"{prefix}/{relative_path}"
            if zf.getinfo(arc_name).file_size != meta["size"]:
                raise ValueError(f"Size mismatch for {arc_name}")
            digest = hashlib.sha256()
            with zf.open(arc_name) as member:
                for chunk in iter(lambda: member.read(1024 * 1024), b""):
                    digest.update(chunk)
            if digest.hexdigest() != meta["sha256"]:
                raise ValueError(f"SHA-256 mismatch for {arc_name}")
            expected_paths.add(arc_name)
        if set(names) != expected_paths:
            raise ValueError("Unexpected archive members")
        return manifest


def verify_existing_backup_archive(
    backups_dir: Path,
    previous_manifest: dict,
    logger: logging.Logger,
) -> bool:
    if not isinstance(previous_manifest, dict):
        return False
    prev_name = previous_manifest.get("archive_name")
    candidate: Path | None = None
    if isinstance(prev_name, str) and prev_name.strip():
        try:
            resolved_dir = backups_dir.resolve()
            cand_path = (backups_dir / prev_name).resolve()
            if cand_path.parent != resolved_dir or not cand_path.is_file():
                logger.warning("Recorded backup archive is missing or invalid: %s", prev_name)
                return False
            candidate = cand_path
        except Exception as exc:
            logger.warning("Failed to resolve recorded backup archive %r: %s", prev_name, exc)
            return False
    else:
        archives = sorted(backups_dir.glob("pc_control_backup_*.zip"), key=lambda p: p.stat().st_mtime)
        if not archives:
            logger.warning("No existing backup archives found in %s despite unchanged state.", backups_dir)
            return False
        candidate = archives[-1]

    try:
        manifest = _read_verified_archive_manifest(candidate)
        if manifest["combined_sha256"] != previous_manifest.get("combined_sha256"):
            logger.warning("Existing backup archive %s manifest hash mismatch.", candidate.name)
            return False
        if manifest["files"] != previous_manifest.get("files"):
            logger.warning("Existing backup archive %s manifest file map mismatch.", candidate.name)
            return False
        return True
    except Exception as exc:
        logger.warning("Failed integrity check for existing backup archive %s: %s", candidate.name, exc)
        return False


def _classify_backup_archive(arc_path: Path) -> str:
    """Classify an existing backup ZIP as 'full', 'local', 'partial', or 'corrupt'."""
    try:
        manifest = _read_verified_archive_manifest(arc_path)
        if manifest.get("incomplete") is True or manifest.get("backup_mode") == "partial":
            return "partial"
        vds_names = {k[len("vds:"):] for k in manifest["files"] if k.startswith("vds:")}
        if not vds_names:
            return "local"
        if all(req in vds_names for req in VDS_MANIFEST_FILES):
            return "full"
        return "partial"
    except Exception:
        return "corrupt"


def rotate_backups(
    backups_dir: Path,
    logger: logging.Logger,
    keep: int = MAX_BACKUP_RETENTION,
    *,
    buckets: tuple[str, ...] = ("full", "local", "partial"),
) -> None:
    archives = sorted(backups_dir.glob("pc_control_backup_*.zip"), key=lambda p: (p.stat().st_mtime, p.name))
    grouped: dict[str, list[Path]] = {"full": [], "local": [], "partial": []}
    for arc in archives:
        kind = _classify_backup_archive(arc)
        if kind == "corrupt":
            logger.warning("Ignoring incomplete or unreadable archive during rotation: %s", arc.name)
            continue
        grouped[kind].append(arc)
    for kind in buckets:
        bucket = grouped.get(kind, [])
        if len(bucket) > keep:
            for arc in bucket[:-keep]:
                try:
                    arc.unlink()
                    logger.info("Rotated old %s backup archive: %s", kind, arc.name)
                except Exception as e:
                    logger.warning("Could not delete old archive %s: %s", arc.name, e)
