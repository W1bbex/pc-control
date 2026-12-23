"""Local and remote VDS source file collectors for PCControlAgent backups."""

from __future__ import annotations

import fnmatch
import io
import logging
import os
import shlex
import subprocess
import sys
import tarfile
from pathlib import Path

try:
    from scripts.vds_manifest import VDS_MANIFEST_FILES as _VDS_MANIFEST_FILES
except ImportError:
    from vds_manifest import VDS_MANIFEST_FILES as _VDS_MANIFEST_FILES

VDS_HOST = os.getenv("VDS_HOST", "vds")
REMOTE_VDS_DIR = "/opt/pc-control-bot/current"

CODE_EXTENSIONS = {
    ".py", ".json", ".example", ".txt", ".ini", ".cfg", ".toml",
    ".cs", ".csproj", ".sln", ".config",
    ".ino", ".h", ".hpp", ".c", ".cpp",
    ".bat", ".cmd", ".ps1", ".sh", ".service", ".yaml", ".yml", ".md",
}

EXCLUDE_DIRS = {
    "__pycache__", ".cache", ".pytest_cache", ".venv", "venv",
    ".git", ".agents", "backups", "logs", "data", "bin", "obj",
    "releases", "web_review",
}

EXCLUDE_FILES = {
    "*.db", "*.sqlite", "*.sqlite3", "*.wal", "*.shm",
    "*.exe", "*.dll", "*.pdb", "*.obj", "*.bin", "*.zip",
    "*.tar", "*.gz", "*.7z", "*.iso", "*.pyc", "*.pyo",
    "*.png", "*.jpg", "*.jpeg", "*.ico", "*.svg", "*.webp",
    "*.mp3", "*.wav", "*.flac", "*.log",
    ".env", ".env.*", "*.env", "config.json", "config.yaml", "secrets.json",
    "secrets.h", "*.pem", "*.key",
}

VDS_MANIFEST_FILES = list(_VDS_MANIFEST_FILES)
VDS_OPTIONAL_FILES = [
    "pc-control-bot.env.example",
    "pc-control-bot.service",
]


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
    allowed_targets = set(all_targets)

    # 1. Batch fetch via single SSH command and compressed tar stream
    try:
        kwargs = {}
        if sys.platform == "win32":
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        file_args = " ".join(shlex.quote(fn) for fn in all_targets)
        remote_cmd = f"tar --ignore-failed-read -czf - -C {shlex.quote(REMOTE_VDS_DIR)} {file_args} 2>/dev/null"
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
                        clean_name = member.name.removeprefix("./").replace("\\", "/")
                        if (
                            clean_name not in allowed_targets
                            or clean_name.startswith("/")
                            or ".." in Path(clean_name).parts
                        ):
                            logger.warning("Skipping unexpected remote tar entry: %s", member.name)
                            continue
                        f = tar.extractfile(member)
                        if f is not None:
                            with f:
                                vds_files[clean_name] = f.read()
                                logger.debug("Fetched remote %s (%d bytes)", clean_name, len(vds_files[clean_name]))
        elif proc.returncode != 0:
            err_text = (
                proc.stderr.decode("utf-8", errors="replace").strip()
                if isinstance(proc.stderr, bytes)
                else (proc.stderr or "")
            )
            logger.warning("Single-batch fetch exited with code %s: %s", proc.returncode, err_text)
    except Exception as e:
        logger.warning("Single-batch fetch failed: %s. Falling back to per-file fetch...", e)

    # 2. Fallback for missing required files (and optional files only if batch yielded nothing)
    missing_required = [fn for fn in VDS_MANIFEST_FILES if fn not in vds_files]
    fallback_targets = missing_required if vds_files else all_targets
    for fn in fallback_targets:
        remote_file = shlex.quote(f"{REMOTE_VDS_DIR}/{fn}")
        code, stdout, _stderr = run_ssh_command(f"cat {remote_file} 2>/dev/null", timeout=10, decode=False)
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
