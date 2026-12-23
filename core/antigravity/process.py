from __future__ import annotations

import logging
import os
import shutil
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

import psutil

from core.antigravity.models import SwitchTarget
from core.runtime_config import get_env

LOG = logging.getLogger("pc-control.antigravity.process")

IDE_PROCESS_NAMES: Sequence[str] = (
    "antigravity.exe",
    "antigravity",
    "antigravity ide.exe",
    "antigravity ide",
)

IDE_ONLY_PROCESS_NAMES: tuple[str, ...] = ("Antigravity IDE.exe",)

TARGET_PROCESS_NAMES: dict[SwitchTarget, tuple[str, ...]] = {
    "ide": IDE_ONLY_PROCESS_NAMES,
    "classic": ("Antigravity.exe", "language_server.exe"),
    "agy": ("agy.exe",),
    "all": ("Antigravity IDE.exe", "Antigravity.exe", "language_server.exe", "agy.exe"),
}


def is_ide_running(process_names: Sequence[str] = IDE_PROCESS_NAMES) -> bool:
    """Return True when any Antigravity client process is currently running."""
    wanted = {name.lower() for name in process_names}
    for proc in psutil.process_iter(["name"]):
        try:
            name = (proc.info["name"] or "").lower()
            if name in wanted:
                return True
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return False


def _iter_matching_processes(process_names: Sequence[str]) -> list[psutil.Process]:
    wanted = {name.lower() for name in process_names}
    targets: list[psutil.Process] = []
    for proc in psutil.process_iter(["pid", "name"]):
        try:
            name = (proc.info["name"] or "").lower()
            if name in wanted:
                targets.append(proc)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return targets


def _terminate_matching_processes(
    process_names: Sequence[str],
    timeout_sec: float,
    kill_wait_sec: float,
    *,
    label: str,
    log_start: bool = False,
) -> None:
    targets = _iter_matching_processes(process_names)
    if not targets:
        return

    if log_start:
        LOG.info("Terminating %d %s process(es)...", len(targets), label)
    for proc in targets:
        try:
            proc.terminate()
        except psutil.Error as exc:
            LOG.debug("Failed to terminate %s process: %s", label, exc)

    _gone, alive = psutil.wait_procs(targets, timeout=timeout_sec)
    for proc in alive:
        try:
            proc.kill()
        except psutil.Error as exc:
            LOG.debug("Failed to kill %s process: %s", label, exc)
    if alive:
        try:
            psutil.wait_procs(alive, timeout=kill_wait_sec)
        except psutil.Error as exc:
            LOG.debug("wait_procs failed after %s kill: %s", label, exc)


def kill_ide(timeout_sec: float = 8.0, process_names: Sequence[str] = IDE_PROCESS_NAMES) -> None:
    """Gracefully terminate Antigravity client processes with force-kill fallback."""
    _terminate_matching_processes(
        process_names, timeout_sec, 3.0, label="Antigravity", log_start=True
    )


def _ide_launch_candidates() -> list[Path]:
    candidates: list[Path] = []
    local_app_data = get_env("LOCALAPPDATA", "").strip()
    if local_app_data:
        base_local = Path(local_app_data)
        candidates.extend([
            base_local / "Programs" / "antigravity" / "Antigravity.exe",
            base_local / "Programs" / "Antigravity IDE" / "Antigravity IDE.exe",
            base_local / "Programs" / "Antigravity IDE" / "Antigravity.exe",
        ])
    program_files = get_env("PROGRAMFILES", "").strip()
    if program_files:
        base_pf = Path(program_files)
        candidates.extend([
            base_pf / "Antigravity" / "Antigravity.exe",
            base_pf / "Antigravity IDE" / "Antigravity IDE.exe",
        ])
    return candidates


def launch_ide() -> bool:
    """Launch Antigravity executable non-blocking or raise RuntimeError on Windows if missing."""
    if sys.platform != "win32":
        LOG.info("launch_ide called on non-win32 platform; skipping GUI launch.")
        return True

    candidates = _ide_launch_candidates()
    flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NO_WINDOW", 0)
    for candidate in candidates:
        if candidate.exists():
            try:
                subprocess.Popen(
                    [str(candidate)],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    close_fds=True,
                    creationflags=flags,
                )
                return True
            except Exception as exc:
                LOG.error("Failed to launch Antigravity at %s: %s", candidate, exc)
                raise RuntimeError(f"Failed to launch Antigravity IDE at {candidate}: {exc}") from exc

    for exe_name in ("Antigravity.exe", "Antigravity IDE.exe"):
        resolved = shutil.which(exe_name)
        if resolved:
            try:
                subprocess.Popen(
                    [resolved],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    close_fds=True,
                    creationflags=flags,
                )
                return True
            except Exception as exc:
                LOG.error("Failed to launch Antigravity at %s: %s", resolved, exc)
                raise RuntimeError(f"Failed to launch Antigravity IDE: {exc}") from exc

    try:
        subprocess.Popen(
            ["Antigravity.exe"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            creationflags=flags,
        )
        return True
    except Exception as exc:
        LOG.error("Failed to launch Antigravity: %s", exc)
        raise RuntimeError(f"Failed to launch Antigravity IDE: {exc}") from exc


def find_running_processes(target: SwitchTarget) -> list[str]:
    """Return display names of running processes belonging to a switch target."""
    if os.name != "nt":
        return []
    wanted = {name.lower(): name for name in TARGET_PROCESS_NAMES[target]}
    found: dict[str, str] = {}
    for proc in psutil.process_iter(["name"]):
        try:
            name = (proc.info["name"] or "").lower()
            if name in wanted:
                found[name] = wanted[name]
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return list(found.values())


def find_blocking_processes(target: SwitchTarget) -> list[str]:
    """Return processes that must be closed before switching the given target.

    Antigravity 2.0 and CLI support hot-swap via the unified Windows Vault entry
    and ~/.gemini/antigravity-unified-session; only legacy Antigravity IDE.exe
    holds state.vscdb open across restarts.
    """
    if target in ("classic", "agy"):
        return []
    return find_running_processes("ide")


def stop_target_processes(target: SwitchTarget, timeout_sec: float = 6.0) -> bool:
    """Terminate running processes belonging to a switch target."""
    if os.name != "nt":
        return True
    _terminate_matching_processes(
        TARGET_PROCESS_NAMES[target], timeout_sec, 2.0, label="target"
    )
    return not find_running_processes(target)
