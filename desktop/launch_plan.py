"""Plan workspace dependencies and collect concurrent launch results in display order."""

from __future__ import annotations

import glob
import os
import shutil
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path, PureWindowsPath
from typing import Any

Step = dict[str, Any]
WORKSPACE = "Рабочий сетап"
_VPN_IDS = {"vpn", "happ_vpn", "incy_vpn"}
_INDEPENDENT = {
    "telegram": {"telegram.exe", "ayugram.exe", "ayugram_fix.exe"},
    "yandex_music": {"яндекс музыка.exe", "yandexmusic.exe"},
}


def _step_id(step: Step) -> str:
    return str(step.get("id") or step.get("step_id") or "").lower()


def _command(step: Step) -> list[str]:
    return step.get("command") or [step.get("executable") or ""]


def _targets_vpn(step: Step) -> bool:
    verification = step.get("verification")
    kind = verification.get("type") if isinstance(verification, dict) else verification
    executable = str(_command(step)[0]).lower()
    return (
        _step_id(step) in _VPN_IDS or str(kind).lower() in _VPN_IDS
        or "happ.exe" in executable or "incy.exe" in executable
    )


def _workspace_plan(steps: list[Step], vpn_step: Step) -> tuple[list[Step], int]:
    independent = []
    remaining = []
    seen: set[str] = set()
    for step in steps:
        if _targets_vpn(step):
            continue
        key = _step_id(step)
        exe = PureWindowsPath(os.path.expandvars(str(_command(step)[0]))).name.lower()
        if key not in seen and exe in _INDEPENDENT.get(key, set()):
            independent.append(step)
            seen.add(key)
        else:
            remaining.append(step)
    return [*independent, vpn_step, *remaining], len(independent) + 1


def plan_launch(
    steps: list[Step], app_key: str, vpn: str | None, connect_vpn: bool, is_scenario: bool,
) -> tuple[list[Step], int]:
    """Return ordered steps and the number that can start together."""
    vpn_step = {"id": "vpn", "label": "VPN", "command": ["vpn"], "required": True, "verification": {"type": "vpn"}}
    if app_key == WORKSPACE and steps:
        return _workspace_plan(steps, vpn_step)
    if vpn is None or not connect_vpn or not is_scenario or not steps:
        return steps, 0
    if app_key.lower() in {"happ", "incy"} or any(_targets_vpn(step) for step in steps):
        return steps, 0

    dependent_ids = {"chrome", "antigravity", "chatgpt", "dolphin", "cursor", "codex"}
    dependent_exes = ("chrome.exe", "antigravity.exe", "chatgpt", "dolphin", "cursor.exe", "codex")
    for idx, step in enumerate(steps):
        exe_text = " ".join(str(x).lower() for x in _command(step))
        if _step_id(step) in dependent_ids or any(exe in exe_text for exe in dependent_exes):
            return [*steps[:idx], vpn_step, *steps[idx:]], 0
    return [*steps, vpn_step], 0


@dataclass(slots=True)
class LaunchOutcome:
    launched: list[str] = field(default_factory=list)
    verified: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    codex_verified: bool = False
    early: Step | None = None


RunStep = Callable[[int, LaunchOutcome], bool]


def _run_parallel(indices: range, run: RunStep, total: LaunchOutcome) -> None:
    """Join verified results in plan order before starting the next group."""
    first_error: BaseException | None = None
    with ThreadPoolExecutor(max_workers=len(indices), thread_name_prefix="workspace") as pool:
        outcomes = [LaunchOutcome() for _ in indices]
        futures = [pool.submit(run, idx, item) for idx, item in zip(indices, outcomes, strict=True)]
        for future, item in zip(futures, outcomes, strict=True):
            try:
                future.result()
            except BaseException as exc:
                if first_error is None:
                    first_error = exc
                continue
            total.launched.extend(item.launched)
            total.verified.extend(item.verified)
            total.warnings.extend(item.warnings)
            total.codex_verified |= item.codex_verified
            if item.early is not None and (total.early is None or item.early.get("cancelled")):
                total.early = item.early
    if first_error is not None:
        raise first_error
    if total.early is not None:
        extras: dict[str, Any] = {"launched": total.launched, "verified_steps": total.verified}
        if total.warnings:
            extras["warnings"] = total.warnings
        total.early = dict(total.early, **extras)


def run_launch_plan(steps: list[Step], concurrent: int, run: RunStep, delay: float) -> LaunchOutcome:
    result = LaunchOutcome()
    idx = 0
    if concurrent:
        _run_parallel(range(concurrent), run, result)
        if result.early is not None:
            return result
        idx = concurrent
        available = {"chrome", "antigravity", "codex"}
        while idx < len(steps):
            key = _step_id(steps[idx])
            app = "codex" if key == "chatgpt" else key
            if app not in available:
                break
            available.remove(app)
            idx += 1
        if idx > concurrent:
            _run_parallel(range(concurrent, idx), run, result)
            if result.early is not None:
                return result

    for pos in range(idx, len(steps)):
        executed = run(pos, result)
        if result.early is not None:
            break
        if executed and pos < len(steps) - 1:
            time.sleep(delay)
    return result


def build_simple_step(cmd_list: list[str], label: str | None = None) -> Step:
    """Wrap a bare command list into a normalized launch step definition."""
    exe_name = Path(cmd_list[0]).stem if cmd_list else "app"
    return {
        "id": exe_name.lower(),
        "label": label or exe_name,
        "command": cmd_list,
        "required": True,
        "verification": {"type": "process_name", "targets": [Path(cmd_list[0]).name.lower()]} if cmd_list else {},
    }


def normalize_launch_steps(raw_steps: Any, app_key: str) -> list[Step]:
    """Normalize string, command list, or mixed step entries into step dicts."""
    if isinstance(raw_steps, str):
        return [build_simple_step([raw_steps], label=app_key or None)]
    if not isinstance(raw_steps, list):
        return []
    if raw_steps and all(isinstance(x, str) for x in raw_steps):
        return [build_simple_step(raw_steps, label=app_key or None)]

    normalized: list[Step] = []
    for item in raw_steps:
        if isinstance(item, dict):
            normalized.append(item)
        elif isinstance(item, list):
            normalized.append(build_simple_step(item))
        elif isinstance(item, str):
            normalized.append(build_simple_step([item]))
    return normalized


def parse_step_verification(verification: Any) -> tuple[str, list[str]]:
    """Extract verification type and lowercased target process names."""
    if isinstance(verification, str):
        return verification, []
    ver_type = str(verification.get("type", "process_name"))
    targets = [str(t).lower() for t in verification.get("targets", [])]
    return ver_type, targets


def configure_vpn_launch_step(
    step_id: str,
    label: str,
    executable: str,
    cmd: list[str],
    ver_type: str,
    app_key: str,
    selected_vpn: str,
    connect_vpn: bool,
    apps_cfg: dict[str, Any],
) -> tuple[str, str, str, list[str], bool, bool]:
    """Resolve VPN step identity, executable, and Happ/INCY flags."""
    is_vpn = (
        step_id in ("happ_vpn", "incy_vpn", "vpn")
        or ver_type in ("happ_vpn", "incy_vpn", "vpn")
        or any(k in str(executable).lower() for k in ("happ.exe", "incy.exe"))
    )
    if (app_key or "").lower() in ("happ", "incy") and not connect_vpn:
        is_vpn = False

    if not is_vpn:
        exe_low = str(executable).lower()
        is_happ = connect_vpn and ((ver_type == "happ_vpn") or ("happ.exe" in exe_low))
        is_incy = connect_vpn and ((ver_type == "incy_vpn") or ("incy.exe" in exe_low))
        return step_id, label, executable, cmd, is_happ, is_incy

    is_happ = selected_vpn == "happ"
    cfg_key = "Happ" if is_happ else "INCY"
    default_exe = r"C:\Program Files\FlyFrogLLC\Happ\Happ.exe" if is_happ else r"C:\Program Files\INCY\incy.exe"
    resolved_exe = os.path.expandvars(str(apps_cfg.get(cfg_key, default_exe)))
    return (
        "happ_vpn" if is_happ else "incy_vpn",
        "Happ (VPN)" if is_happ else "INCY (VPN)",
        resolved_exe,
        [resolved_exe],
        is_happ,
        not is_happ,
    )


def resolve_executable_path(executable: str, cmd: list[str]) -> str:
    """Resolve wildcard executable patterns via mtime or PATH lookup."""
    if "*" in str(executable) or "?" in str(executable):
        matched = glob.glob(str(executable))
        if matched:
            executable = sorted(matched, key=os.path.getmtime, reverse=True)[0]
            cmd[0] = executable

    resolved_exe = shutil.which(executable)
    if resolved_exe:
        return resolved_exe
    if not Path(executable).exists():
        raise FileNotFoundError(executable)
    return executable
