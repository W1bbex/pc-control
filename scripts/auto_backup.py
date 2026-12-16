#!/usr/bin/env python3
"""
Automated Weekly Code Backup Engine for PCControlAgent.
Backs up pure source code across:
  1. Local PC Agent & Core Subsystems
  2. ESP8266 Firmware & Hardware Sensor collectors
  3. Live Production Code from VDS server (/opt/pc-control-bot)

Strictly ignores databases (activity.db), caches, logs, binaries, and venvs.
Detects code changes via SHA-256 tree hashing and size delta.
Only creates archives if code actually changed (or --force).
"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import io
import json
import logging
import os
import subprocess
import sys
import tarfile
import time
import uuid
import zipfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal

# Ensure UTF-8 on Windows
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

SCRIPT_DIR = Path(__file__).resolve().parent
BASE_DIR = SCRIPT_DIR.parent if SCRIPT_DIR.name == "scripts" else SCRIPT_DIR
BACKUPS_DIR = BASE_DIR / "backups"
STATE_FILE = BACKUPS_DIR / ".backup_state.json"
LOGS_DIR = BASE_DIR / "logs"
LOG_FILE = LOGS_DIR / "auto_backup.log"

VDS_HOST = os.getenv("VDS_HOST", "vds")
REMOTE_VDS_DIR = "/opt/pc-control-bot/current"

# Extensions considered "source code"
CODE_EXTENSIONS = {
    ".py", ".json", ".example", ".txt", ".ini", ".cfg", ".toml",
    ".cs", ".csproj", ".sln", ".config",
    ".ino", ".h", ".hpp", ".c", ".cpp",
    ".bat", ".cmd", ".ps1", ".sh", ".service", ".yaml", ".yml", ".md"
}

# Directories and patterns strictly excluded from code backup
EXCLUDE_DIRS = {
    "__pycache__", ".cache", ".pytest_cache", ".venv", "venv",
    ".git", ".agents", "backups", "logs", "data", "bin", "obj",
    "releases", "web_review"
}

EXCLUDE_FILES = {
    "*.db", "*.sqlite", "*.sqlite3", "*.wal", "*.shm",
    "*.exe", "*.dll", "*.pdb", "*.obj", "*.bin", "*.zip",
    "*.tar", "*.gz", "*.7z", "*.iso", "*.pyc", "*.pyo",
    "*.png", "*.jpg", "*.jpeg", "*.ico", "*.svg", "*.webp",
    "*.mp3", "*.wav", "*.flac", "*.log",
    ".env", "*.env", "config.json", "secrets.h", "*secrets.h*"
}

VDS_MANIFEST_FILES = [
    "vds_bot/__init__.py",
    "vds_bot/action_helpers.py",
    "vds_bot/antigravity_ui.py",
    "vds_bot/bot.py",
    "vds_bot/bot_state.py",
    "vds_bot/console_service.py",
    "vds_bot/health_engine.py",
    "vds_bot/history.py",
    "vds_bot/instance_lock.py",
    "vds_bot/monitoring.py",
    "vds_bot/mqtt_dispatcher.py",
    "vds_bot/mqtt_gateway.py",
    "vds_bot/physical_button.py",
    "vds_bot/physical_ui.py",
    "vds_bot/player_manager.py",
    "vds_bot/power_flow.py",
    "vds_bot/power_scheduler.py",
    "vds_bot/power_state.py",
    "vds_bot/power_transitions.py",
    "vds_bot/power_ui.py",
    "vds_bot/power_unlock.py",
    "vds_bot/telegram_delivery.py",
    "vds_bot/telegram_poller.py",
    "vds_bot/telegram_ui.py",
    "vds_bot/tz.py",
    "vds_bot/ui_icons.py",
    "vds_bot/ui_markups.py",
    "vds_bot/ui_templates.py",
    "vds_bot/workspace_runner.py",
    "vds_bot/workspace_ui.py",
    "requirements.txt",
    "resources/icons.json",
    "core/__init__.py",
    "core/command_auth.py",
    "core/premium_checker.py",
    "vds_bot/routers/__init__.py",
    "vds_bot/routers/command_router.py",
    "vds_bot/routers/console_router.py",
    "vds_bot/routers/monitoring_router.py",
    "vds_bot/routers/physical_router.py",
    "vds_bot/routers/player_router.py",
    "vds_bot/routers/power_router.py",
    "vds_bot/routers/workspace_router.py",
    "vds_bot/routers/antigravity_router.py",
]

VDS_OPTIONAL_FILES = [
    "pc-control-bot.env.example",
    "pc-control-bot.service",
]

MAX_BACKUP_RETENTION = 12  # Keep last 12 weekly archives


def setup_logger(scheduled: bool = False) -> logging.Logger:
    logger = logging.getLogger("pc_control_backup")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()

    formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S")

    # Console handler
    ch = logging.StreamHandler(sys.stdout)
    ch.setFormatter(formatter)
    logger.addHandler(ch)

    # File handler for scheduled / background runs
    if scheduled or LOGS_DIR.exists():
        LOGS_DIR.mkdir(parents=True, exist_ok=True)
        fh = logging.FileHandler(str(LOG_FILE), encoding="utf-8")
        fh.setFormatter(formatter)
        logger.addHandler(fh)

    return logger


def is_excluded_file(path: Path) -> bool:
    for part in path.parts:
        if part in EXCLUDE_DIRS:
            return True
    name = path.name.lower()
    for pat in EXCLUDE_FILES:
        if fnmatch.fnmatch(name, pat):
            return True
    if path.suffix.lower() not in CODE_EXTENSIONS and name not in {".gitignore"}:
        return True
    return False


def _collect_git_unignored_files(
    base_path: Path,
    *,
    git_errors: list[str] | None = None,
    logger: logging.Logger | None = None,
) -> list[Path] | None:
    if not (base_path / ".git").exists():
        return None
    git_dir = base_path / ".git"
    try:
        proc = subprocess.run(
            ["git", "-C", str(base_path), "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
            capture_output=True,
            timeout=15,
        )
    except Exception as exc:
        detail = f"{git_dir}: git ls-files failed ({exc})"
        if git_errors is not None:
            git_errors.append(detail)
        if logger is not None:
            logger.error("Failed reading git file index for backup: %s", detail)
        return None
    if proc.returncode != 0:
        err_out = proc.stderr.decode("utf-8", errors="replace").strip() if proc.stderr else ""
        detail = f"{git_dir}: git ls-files exited {proc.returncode}" + (f" ({err_out})" if err_out else "")
        if git_errors is not None:
            git_errors.append(detail)
        if logger is not None:
            logger.error("Failed reading git file index for backup: %s", detail)
        return None
    out: list[Path] = []
    for raw_rel in proc.stdout.split(b"\x00"):
        if not raw_rel:
            continue
        rel_str = raw_rel.decode("utf-8", errors="surrogateescape")
        rel_path = Path(rel_str)
        if not is_excluded_file(rel_path):
            cand = base_path / rel_path
            if cand.is_file():
                out.append(cand)
    out.sort(key=lambda p: str(p.relative_to(base_path)))
    return out


def collect_local_code_files(
    base_path: Path,
    *,
    walk_errors: list[str] | None = None,
    logger: logging.Logger | None = None,
) -> list[Path]:
    git_errors: list[str] = []
    git_files = _collect_git_unignored_files(base_path, git_errors=git_errors, logger=logger)
    if git_errors:
        if walk_errors is not None:
            walk_errors.extend(git_errors)
        if logger is not None:
            logger.error("Refusing unfiltered directory fallback after git index failure in %s", base_path)
        return []
    if git_files is not None and walk_errors is None:
        return git_files

    def _on_walk_error(exc: OSError) -> None:
        detail = f"{exc.filename or base_path}: {exc}"
        if walk_errors is not None:
            walk_errors.append(detail)
        if logger is not None:
            logger.warning("Failed traversing directory during backup scan: %s", detail)

    code_files: list[Path] = []
    for root, dirs, files in os.walk(base_path, onerror=_on_walk_error):
        dirs[:] = [d for d in dirs if d not in EXCLUDE_DIRS]
        root_path = Path(root)
        for f in files:
            p = root_path / f
            if not is_excluded_file(p.relative_to(base_path)):
                code_files.append(p)
    if git_files is not None:
        allowed = set(git_files)
        code_files = [p for p in code_files if p in allowed]
    code_files.sort(key=lambda p: str(p.relative_to(base_path)))
    return code_files


def run_ssh_command(cmd: str, timeout: int = 15, *, decode: bool = True) -> tuple[int, str | bytes, str]:
    try:
        kwargs = {}
        if sys.platform == "win32":
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        proc = subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", VDS_HOST, cmd],
            capture_output=True,
            text=False,
            timeout=timeout,
            **kwargs,
        )
        raw_out = proc.stdout or b""
        stdout: str | bytes = raw_out.decode("utf-8", errors="replace") if decode else raw_out
        stderr = proc.stderr.decode("utf-8", errors="replace") if proc.stderr else ""
        return proc.returncode, stdout, stderr
    except Exception as e:
        return 1, "" if decode else b"", str(e)


def collect_vds_code_files(logger: logging.Logger) -> dict[str, bytes]:
    logger.info("Connecting to VDS (%s) to fetch live production code in single batch...", VDS_HOST)
    vds_files: dict[str, bytes] = {}
    all_targets = [*VDS_MANIFEST_FILES, *VDS_OPTIONAL_FILES]

    # 1. Batch fetch via single SSH command and compressed tar stream
    try:
        kwargs = {}
        if sys.platform == "win32":
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        file_args = " ".join(all_targets)
        remote_cmd = f"tar --ignore-failed-read -czf - -C {REMOTE_VDS_DIR} {file_args} 2>/dev/null"
        proc = subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", VDS_HOST, remote_cmd],
            capture_output=True,
            timeout=20,
            **kwargs,
        )
        if proc.returncode == 0 and proc.stdout:
            with tarfile.open(fileobj=io.BytesIO(proc.stdout), mode="r:gz") as tar:
                for member in tar.getmembers():
                    if member.isfile():
                        f = tar.extractfile(member)
                        if f is not None:
                            with f:
                                clean_name = member.name.lstrip("./")
                                vds_files[clean_name] = f.read()
                                logger.debug("Fetched remote %s (%d bytes)", clean_name, len(vds_files[clean_name]))
        elif proc.returncode != 0:
            err_text = proc.stderr.decode("utf-8", errors="replace").strip() if isinstance(proc.stderr, bytes) else (proc.stderr or "")
            logger.warning("Single-batch fetch exited with code %s: %s", proc.returncode, err_text)
    except Exception as e:
        logger.warning("Single-batch fetch failed: %s. Falling back to per-file fetch...", e)

    # 2. Fallback for missing required files (and optional files only if batch yielded nothing)
    missing_required = [fn for fn in VDS_MANIFEST_FILES if fn not in vds_files]
    fallback_targets = missing_required if vds_files else all_targets
    for fn in fallback_targets:
        code, stdout, _stderr = run_ssh_command(f"cat {REMOTE_VDS_DIR}/{fn} 2>/dev/null", timeout=10, decode=False)
        if code == 0 and stdout is not None:
            raw_bytes = stdout if isinstance(stdout, bytes) else stdout.encode("utf-8")
            vds_files[fn] = raw_bytes
            logger.debug("Fetched remote %s (%d bytes)", fn, len(raw_bytes))
        else:
            logger.debug("Remote file %s not present on VDS", fn)

    still_missing = [fn for fn in VDS_MANIFEST_FILES if fn not in vds_files]
    if still_missing:
        logger.error(
            "Incomplete VDS backup: missing %d/%d required files (%s)",
            len(still_missing),
            len(VDS_MANIFEST_FILES),
            ", ".join(still_missing[:10]),
        )
        return {}

    logger.info("Fetched %d files from VDS production.", len(vds_files))
    return vds_files


def read_local_code_files(
    local_files: list[Path],
    base_path: Path,
    logger: logging.Logger | None = None,
    *,
    failed_files: list[str] | None = None,
) -> dict[str, bytes]:
    blobs: dict[str, bytes] = {}
    for fp in local_files:
        rel = str(fp.relative_to(base_path)).replace("\\", "/")
        try:
            blobs[rel] = fp.read_bytes()
        except Exception as exc:
            if failed_files is not None:
                failed_files.append(rel)
            if logger is not None:
                logger.warning("Skipping unreadable local file %s: %s", rel, exc)
    return {k: blobs[k] for k in sorted(blobs)}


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

    # 1. Local files
    for rel, content in local_blobs.items():
        h = hashlib.sha256(content).hexdigest()
        size = len(content)
        total_bytes += size
        file_map[f"local:{rel}"] = {"size": size, "sha256": h}
        tree_hasher.update(f"{rel}:{h}\n".encode("utf-8"))

    # 2. VDS files
    for fn, content in sorted(vds_files.items()):
        h = hashlib.sha256(content).hexdigest()
        size = len(content)
        total_bytes += size
        file_map[f"vds:{fn}"] = {"size": size, "sha256": h}
        tree_hasher.update(f"vds:{fn}:{h}\n".encode("utf-8"))

    combined_sha256 = tree_hasher.hexdigest()

    return {
        "timestamp": int(time.time()),
        "iso_date": datetime.now().isoformat(timespec="seconds"),
        "total_code_bytes": total_bytes,
        "total_files": len(file_map),
        "combined_sha256": combined_sha256,
        "files": file_map,
    }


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
):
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


def create_backup_archive(
    archive_path: Path,
    local_files: list[Path] | dict[str, bytes],
    vds_files: dict[str, bytes],
    manifest: dict,
    base_path: Path,
    logger: logging.Logger,
):
    archive_path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = archive_path.with_name(f".{archive_path.name}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}")

    logger.info("Creating backup archive: %s", archive_path.name)
    try:
        with zipfile.ZipFile(temp_path, mode="w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            # 1. Local files
            if isinstance(local_files, dict):
                for rel, content in sorted(local_files.items()):
                    zf.writestr(f"local/{rel}", content)
            else:
                for fp in local_files:
                    rel = str(fp.relative_to(base_path)).replace("\\", "/")
                    zf.write(fp, arcname=f"local/{rel}")

            # 2. VDS live production files
            for fn, content in vds_files.items():
                arc_name = f"vds_server_live/{fn}"
                zf.writestr(arc_name, content)

            # 3. Manifest
            manifest_str = json.dumps(manifest, indent=2, ensure_ascii=False)
            zf.writestr("backup_manifest.json", manifest_str)

        temp_path.replace(archive_path)
    except Exception:
        temp_path.unlink(missing_ok=True)
        raise
    logger.info("Backup archive finalized! File size: %.2f KB", archive_path.stat().st_size / 1024)


@dataclass(frozen=True)
class BackupDecision:
    """Pure outcome describing which branch run_backup should execute."""

    action: Literal["abort", "skip", "dry_run", "write_partial", "write_complete"]
    exit_code: int
    reason: str
    mark_incomplete: bool
    update_state_and_rotate: bool


def _decide_backup_action(
    *,
    local_failed: bool,
    vds_failed: bool,
    skip_vds: bool,
    force: bool,
    dry_run: bool,
    has_changed: bool,
    existing_archive_ok: bool,
) -> BackupDecision:
    effective_vds_failed = vds_failed and not skip_vds
    if local_failed and not force:
        return BackupDecision(
            action="abort",
            exit_code=1,
            reason="local_fetch_failed",
            mark_incomplete=True,
            update_state_and_rotate=False,
        )
    if effective_vds_failed and not force:
        return BackupDecision(
            action="abort",
            exit_code=1,
            reason="vds_fetch_failed",
            mark_incomplete=True,
            update_state_and_rotate=False,
        )
    if not has_changed and not force and existing_archive_ok:
        return BackupDecision(
            action="skip",
            exit_code=0,
            reason="unchanged_verified",
            mark_incomplete=False,
            update_state_and_rotate=False,
        )
    is_complete = (not local_failed) and (not effective_vds_failed)
    if dry_run:
        return BackupDecision(
            action="dry_run",
            exit_code=0,
            reason="dry_run",
            mark_incomplete=not is_complete,
            update_state_and_rotate=False,
        )
    if not is_complete:
        return BackupDecision(
            action="write_partial",
            exit_code=0,
            reason="forced_incomplete",
            mark_incomplete=True,
            update_state_and_rotate=False,
        )
    if has_changed:
        reason = "changes_detected"
    elif force:
        reason = "forced"
    else:
        reason = "rebuild_missing_or_corrupt"
    return BackupDecision(
        action="write_complete",
        exit_code=0,
        reason=reason,
        mark_incomplete=False,
        update_state_and_rotate=True,
    )


def _collect_vds_snapshot(skip_vds: bool, logger: logging.Logger) -> tuple[dict[str, bytes], bool]:
    """Fetch live VDS files unless skipped, returning (files, fetch_failed)."""
    if skip_vds:
        logger.info("VDS check skipped via --skip-vds flag.")
        return {}, False
    try:
        vds_files = collect_vds_code_files(logger)
        missing_required = [fn for fn in VDS_MANIFEST_FILES if fn not in vds_files]
        if not vds_files or missing_required:
            logger.warning(
                "VDS fetch incomplete (got %d files, missing %d required files). Treating as sync failure.",
                len(vds_files),
                len(missing_required),
            )
            return vds_files, True
        return vds_files, False
    except Exception as e:
        logger.warning("VDS fetch encountered an error: %s.", e)
        return {}, True


def _allocate_archive_target(backups_dir: Path) -> tuple[str, Path, Path]:
    """Reserve a unique archive filename via an exclusive sidecar lock file."""
    tag = datetime.now().strftime("%Y%m%d_%H%M%S")
    archive_name = f"pc_control_backup_{tag}.zip"
    archive_path = backups_dir / archive_name
    lock_path = backups_dir / f".{archive_name}.lock"
    for attempt in range(1, 1000):
        if archive_path.exists():
            archive_name = f"pc_control_backup_{tag}_{attempt}_{uuid.uuid4().hex[:6]}.zip"
            archive_path = backups_dir / archive_name
            lock_path = backups_dir / f".{archive_name}.lock"
            continue
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            os.close(fd)
        except FileExistsError:
            archive_name = f"pc_control_backup_{tag}_{attempt}_{uuid.uuid4().hex[:6]}.zip"
            archive_path = backups_dir / archive_name
            lock_path = backups_dir / f".{archive_name}.lock"
            continue
        if archive_path.exists():
            lock_path.unlink(missing_ok=True)
            archive_name = f"pc_control_backup_{tag}_{attempt}_{uuid.uuid4().hex[:6]}.zip"
            archive_path = backups_dir / archive_name
            lock_path = backups_dir / f".{archive_name}.lock"
            continue
        return archive_name, archive_path, lock_path
    raise RuntimeError("Could not allocate unique backup archive filename")


def _persist_backup_state(state_file: Path, run_mode: str, manifest: dict, logger: logging.Logger) -> None:
    """Atomically write mode-specific and global backup state files."""
    state_payload = json.dumps(manifest, indent=2, ensure_ascii=False)
    for target_state in (_mode_state_file(state_file, run_mode), state_file):
        tmp_state = target_state.with_name(f".{target_state.name}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}")
        try:
            tmp_state.write_text(state_payload, encoding="utf-8")
            tmp_state.replace(target_state)
        finally:
            tmp_state.unlink(missing_ok=True)
    logger.info("Updated backup state in %s", state_file.name)


def run_backup(force: bool = False, dry_run: bool = False, skip_vds: bool = False, scheduled: bool = False) -> int:
    logger = setup_logger(scheduled)
    logger.info("=== PCControlAgent Code Backup Started ===")

    BACKUPS_DIR.mkdir(parents=True, exist_ok=True)

    # 1. Collect local files
    local_walk_errors: list[str] = []
    local_files = collect_local_code_files(BASE_DIR, walk_errors=local_walk_errors, logger=logger)
    local_read_failures: list[str] = []
    local_blobs = read_local_code_files(local_files, BASE_DIR, logger, failed_files=local_read_failures)
    local_failures = [*local_walk_errors, *local_read_failures]
    local_fetch_failed = bool(local_failures)
    logger.info("Indexed %d local source code files.", len(local_blobs))

    # 2. Collect VDS files (skip SSH roundtrip if local already failed without --force)
    if force or not local_fetch_failed:
        vds_files, vds_fetch_failed = _collect_vds_snapshot(skip_vds, logger)
    else:
        vds_files, vds_fetch_failed = {}, False

    # 3. Build & compare manifests when we are not immediately aborting
    run_mode = "local" if skip_vds else "full"
    will_abort = (local_fetch_failed or (vds_fetch_failed and not skip_vds)) and not force
    if will_abort:
        current_manifest: dict = {}
        has_changed = False
        changes: list[str] = []
        size_delta = 0
        existing_archive_ok = False
    else:
        current_manifest = build_manifest(local_blobs, vds_files, BASE_DIR)
        current_size = current_manifest["total_code_bytes"]
        logger.info(
            "Current total clean code size: %d bytes (%.2f KB) across %d files.",
            current_size,
            current_size / 1024,
            current_manifest["total_files"],
        )
        previous_manifest = _load_previous_manifest(STATE_FILE, run_mode, logger)
        has_changed, changes, size_delta = compare_manifests(current_manifest, previous_manifest)
        existing_archive_ok = (
            verify_existing_backup_archive(BACKUPS_DIR, previous_manifest, logger)
            if (not has_changed and not force)
            else False
        )

    decision = _decide_backup_action(
        local_failed=local_fetch_failed,
        vds_failed=vds_fetch_failed,
        skip_vds=skip_vds,
        force=force,
        dry_run=dry_run,
        has_changed=has_changed,
        existing_archive_ok=existing_archive_ok,
    )

    if decision.action == "abort":
        if decision.reason == "local_fetch_failed":
            logger.error(
                "Refusing to generate partial backup due to %d local scan/read failures (%s).",
                len(local_failures),
                ", ".join(local_failures[:10]),
            )
        else:
            logger.error(
                "Refusing to generate partial backup without VDS files while VDS is enabled. "
                "This protects full backup archives from being rotated out by degraded snapshots. "
                "Use --skip-vds if you explicitly wish to back up local code only."
            )
        return decision.exit_code

    if decision.action == "skip":
        current_size = current_manifest["total_code_bytes"]
        logger.info("✓ No code changes detected since last backup. SHA-256 tree matches exactly.")
        logger.info("Backup skipped (archive not needed). Total code size unchanged: %.2f KB.", current_size / 1024)
        return decision.exit_code

    if has_changed:
        sign = "+" if size_delta >= 0 else ""
        logger.info("Detected code changes (%d items, total delta: %s%d bytes):", len(changes), sign, size_delta)
        for ch in changes[:15]:
            logger.info("  %s", ch)
        if len(changes) > 15:
            logger.info("  ... and %d more changes", len(changes) - 15)
    elif not force and not existing_archive_ok:
        logger.warning("State matches latest hash, but existing archive is missing or damaged; rebuilding backup.")
    elif force:
        logger.info("Force flag specified: generating backup regardless of changes.")

    if decision.action == "dry_run":
        logger.info("[DRY-RUN] Archive creation skipped.")
        return decision.exit_code

    if decision.mark_incomplete:
        current_manifest["incomplete"] = True

    archive_name, archive_path, lock_path = _allocate_archive_target(BACKUPS_DIR)
    current_manifest["archive_name"] = archive_name

    try:
        create_backup_archive(archive_path, local_blobs, vds_files, current_manifest, BASE_DIR, logger)
    except BaseException:
        archive_path.unlink(missing_ok=True)
        raise
    finally:
        lock_path.unlink(missing_ok=True)

    if decision.update_state_and_rotate:
        _persist_backup_state(STATE_FILE, run_mode, current_manifest, logger)
        rotate_backups(BACKUPS_DIR, logger, keep=MAX_BACKUP_RETENTION, buckets=(run_mode, "partial"))
    else:
        logger.warning(
            "Skipped overwriting %s and rotating backups because snapshot was incomplete "
            "(local_fetch_failed=%s, vds_fetch_failed=%s).",
            STATE_FILE.name,
            local_fetch_failed,
            vds_fetch_failed,
        )

    logger.info("=== PCControlAgent Code Backup Completed Successfully ===")
    return decision.exit_code


def main():
    parser = argparse.ArgumentParser(description="Automated PCControlAgent Code Backup Tool")
    parser.add_argument("--force", action="store_true", help="Force backup creation even if no code changed")
    parser.add_argument("--dry-run", action="store_true", help="Scan and check differences without creating archive")
    parser.add_argument("--skip-vds", action="store_true", help="Skip fetching live code from VDS server")
    parser.add_argument("--scheduled", action="store_true", help="Run in scheduled mode (logs to file)")
    args = parser.parse_args()

    sys.exit(run_backup(force=args.force, dry_run=args.dry_run, skip_vds=args.skip_vds, scheduled=args.scheduled))


if __name__ == "__main__":
    main()
