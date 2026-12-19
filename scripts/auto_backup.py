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
import json
import logging
import os
import sys
import uuid
import zipfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal

try:
    from scripts.backup_collectors import (
        VDS_MANIFEST_FILES,
        collect_local_code_files,
        collect_vds_code_files,
        read_local_code_files,
    )
    from scripts.backup_manifest import (
        MAX_BACKUP_RETENTION,
        _load_previous_manifest,
        _mode_state_file,
        build_manifest,
        compare_manifests,
        rotate_backups,
        verify_existing_backup_archive,
    )
except ImportError:
    from backup_collectors import (
        VDS_MANIFEST_FILES,
        collect_local_code_files,
        collect_vds_code_files,
        read_local_code_files,
    )
    from backup_manifest import (
        MAX_BACKUP_RETENTION,
        _load_previous_manifest,
        _mode_state_file,
        build_manifest,
        compare_manifests,
        rotate_backups,
        verify_existing_backup_archive,
    )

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


def setup_logger(scheduled: bool = False) -> logging.Logger:
    logger = logging.getLogger("pc_control_backup")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()

    formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S")
    ch = logging.StreamHandler(sys.stdout)
    ch.setFormatter(formatter)
    logger.addHandler(ch)

    if scheduled or LOGS_DIR.exists():
        LOGS_DIR.mkdir(parents=True, exist_ok=True)
        fh = logging.FileHandler(str(LOG_FILE), encoding="utf-8")
        fh.setFormatter(formatter)
        logger.addHandler(fh)

    return logger


def create_backup_archive(
    archive_path: Path,
    local_files: list[Path] | dict[str, bytes],
    vds_files: dict[str, bytes],
    manifest: dict,
    base_path: Path,
    logger: logging.Logger,
) -> None:
    archive_path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = archive_path.with_name(f".{archive_path.name}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}")

    logger.info("Creating backup archive: %s", archive_path.name)
    try:
        with zipfile.ZipFile(temp_path, mode="w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            if isinstance(local_files, dict):
                for rel, content in sorted(local_files.items()):
                    zf.writestr(f"local/{rel}", content)
            else:
                for fp in local_files:
                    rel = str(fp.relative_to(base_path)).replace("\\", "/")
                    zf.write(fp, arcname=f"local/{rel}")

            for fn, content in vds_files.items():
                zf.writestr(f"vds_server_live/{fn}", content)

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
        return BackupDecision("abort", 1, "local_fetch_failed", True, False)
    if effective_vds_failed and not force:
        return BackupDecision("abort", 1, "vds_fetch_failed", True, False)
    if not has_changed and not force and existing_archive_ok:
        return BackupDecision("skip", 0, "unchanged_verified", False, False)
    is_complete = (not local_failed) and (not effective_vds_failed)
    if dry_run:
        return BackupDecision("dry_run", 0, "dry_run", not is_complete, False)
    if not is_complete:
        return BackupDecision("write_partial", 0, "forced_incomplete", True, False)
    if has_changed:
        reason = "changes_detected"
    elif force:
        reason = "forced"
    else:
        reason = "rebuild_missing_or_corrupt"
    return BackupDecision("write_complete", 0, reason, False, True)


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


def main() -> None:
    parser = argparse.ArgumentParser(description="Automated PCControlAgent Code Backup Tool")
    parser.add_argument("--force", action="store_true", help="Force backup creation even if no code changed")
    parser.add_argument("--dry-run", action="store_true", help="Scan and check differences without creating archive")
    parser.add_argument("--skip-vds", action="store_true", help="Skip fetching live code from VDS server")
    parser.add_argument("--scheduled", action="store_true", help="Run in scheduled mode (logs to file)")
    args = parser.parse_args()

    sys.exit(run_backup(force=args.force, dry_run=args.dry_run, skip_vds=args.skip_vds, scheduled=args.scheduled))


if __name__ == "__main__":
    main()
