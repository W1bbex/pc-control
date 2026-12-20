"""Application launcher, workspace coordinator and process killer mixin."""

from __future__ import annotations

import ctypes
import glob
import inspect
import logging
import math
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

import psutil

from core.process_utils import (
    kill_process_by_name,
    restart_windows_service,
    shell_execute_runas,
)
from core.process_utils import (
    kill_process_by_pid as kill_process_pid,
)
from core.runtime_config import sanitized_child_env
from desktop.codex_launch import diagnose_codex_launch
from desktop.constants import PROTECTED_PROCESSES
from desktop.window_utils import (
    find_visible_window,
    minimize_workspace_windows_impl,
    simulate_key_esc,
)

LOG = logging.getLogger("pc-control-agent")


class LauncherMixin:
    """Provides application launch, workspace orchestration, keystroke simulation and process management."""

    config: dict[str, Any]

    if TYPE_CHECKING:
        def check_happ_vpn_active(self) -> bool: ...
        def check_incy_vpn_active(self) -> bool: ...
        def connect_happ_vpn(self, *args: Any, **kwargs: Any) -> dict[str, Any]: ...
        def connect_incy_vpn(self, *args: Any, **kwargs: Any) -> dict[str, Any]: ...
        def heal_vpn_and_antigravity(self, *args: Any, **kwargs: Any) -> dict[str, Any]: ...
        def minimize_all_windows(self) -> Any: ...
        def probe_google_https(self, *args: Any, **kwargs: Any) -> bool: ...

    def _get_workspace_lock(self):
        lock = getattr(self, "workspace_lock", None)
        if lock is None:
            lock = threading.Lock()
            self.workspace_lock = lock
        if getattr(self, "workspace_cancellations", None) is None:
            self.workspace_cancellations = {}
        return lock

    @staticmethod
    def send_key_esc(count=1, delay=0.3):
        """Simulate pressing Escape using hardware scan codes."""
        count = max(1, min(int(count), 50))
        delay = float(delay)
        if not math.isfinite(delay):
            delay = 0.3
        delay = max(0.05, min(delay, 5.0))
        return simulate_key_esc(ctypes.windll.user32, count=count, delay=delay)

    @staticmethod
    def _has_visible_window(target_names):
        return bool(LauncherMixin._find_visible_window(target_names))

    @staticmethod
    def _find_visible_window(target_names, *, exclude_minimized=False):
        """Return a visible top-level HWND owned by one of the target processes."""
        return find_visible_window(
            ctypes.windll.user32, psutil, target_names, exclude_minimized=exclude_minimized,
        )

    def minimize_workspace_windows(self, cancel_event=None):
        """Minimize the workspace and check for a Codex window restored during startup."""
        if cancel_event is None:
            cancel_event = threading.Event()
        return minimize_workspace_windows_impl(
            ctypes.windll.user32,
            self.minimize_all_windows,
            self._find_visible_window,
            cancel_event,
        )

    @staticmethod
    def _build_simple_step(cmd_list, label=None):
        exe_name = Path(cmd_list[0]).stem if cmd_list else "app"
        return {
            "id": exe_name.lower(),
            "label": label or exe_name,
            "command": cmd_list,
            "required": True,
            "verification": {"type": "process_name", "targets": [Path(cmd_list[0]).name.lower()]} if cmd_list else {},
        }

    @classmethod
    def _normalize_launch_steps(cls, raw_steps, app_key):
        if isinstance(raw_steps, str):
            return [cls._build_simple_step([raw_steps], label=app_key or None)]
        if not isinstance(raw_steps, list):
            return []
        if raw_steps and all(isinstance(x, str) for x in raw_steps):
            return [cls._build_simple_step(raw_steps, label=app_key or None)]

        normalized = []
        for item in raw_steps:
            if isinstance(item, dict):
                normalized.append(item)
            elif isinstance(item, list):
                normalized.append(cls._build_simple_step(item))
            elif isinstance(item, str):
                normalized.append(cls._build_simple_step([item]))
        return normalized

    @staticmethod
    def _step_targets_vpn(step):
        step_id = str(step.get("id") or step.get("step_id") or "").lower()
        ver = step.get("verification")
        ver_type = str(ver.get("type") or "").lower() if isinstance(ver, dict) else str(ver or "").lower()
        cmd = step.get("command") or ([step.get("executable")] if step.get("executable") else [])
        exe_text = " ".join(str(x).lower() for x in cmd)
        return (
            step_id in ("vpn", "happ_vpn", "incy_vpn")
            or ver_type in ("vpn", "happ_vpn", "incy_vpn")
            or "happ.exe" in exe_text
            or "incy.exe" in exe_text
        )

    @classmethod
    def _ensure_required_vpn_step(cls, normalized_steps, app_key, vpn, connect_vpn, is_scenario):
        if vpn is None or not connect_vpn or not is_scenario or not normalized_steps:
            return normalized_steps
        if (app_key or "").lower() in {"happ", "incy"} or any(cls._step_targets_vpn(step) for step in normalized_steps):
            return normalized_steps

        dependent_ids = {"chrome", "antigravity", "chatgpt", "dolphin", "cursor", "codex"}
        dependent_exes = ("chrome.exe", "antigravity.exe", "chatgpt", "dolphin", "cursor.exe", "codex")
        insert_idx = len(normalized_steps)
        for idx, step in enumerate(normalized_steps):
            step_id = str(step.get("id") or step.get("step_id") or "").lower()
            cmd = step.get("command") or ([step.get("executable")] if step.get("executable") else [])
            exe_text = " ".join(str(x).lower() for x in cmd)
            if step_id in dependent_ids or any(exe in exe_text for exe in dependent_exes):
                insert_idx = idx
                break

        updated = list(normalized_steps)
        updated.insert(
            insert_idx,
            {"id": "vpn", "label": "VPN", "command": ["vpn"], "required": True, "verification": {"type": "vpn"}},
        )
        LOG.info("Injected required VPN step at index %d before dependent apps for scenario %r", insert_idx, app_key)
        return updated

    @staticmethod
    def _parse_step_verification(verification):
        if isinstance(verification, str):
            return verification, []
        ver_type = verification.get("type", "process_name")
        targets = [t.lower() for t in verification.get("targets", [])]
        return ver_type, targets

    @staticmethod
    def _configure_vpn_launch_step(
        step_id, label, executable, cmd, ver_type, app_key, selected_vpn, connect_vpn, apps_cfg
    ):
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

    @staticmethod
    def _resolve_executable_path(executable, cmd):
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

    def _resolve_launch_step(self, step, idx, app_key, selected_vpn, connect_vpn, total_steps=1):
        step_id = step.get("id") or step.get("step_id", f"step_{idx}")
        label = step.get("label", step_id)
        raw_cmd = step.get("command") or ([step.get("executable")] if step.get("executable") else [])
        cmd = [os.path.expandvars(str(c)) for c in raw_cmd]
        required = bool(step.get("required", True))
        verification = step.get("verification") or {}
        ver_type, targets = self._parse_step_verification(verification)

        if not cmd:
            return None

        executable = cmd[0]
        is_codex = step_id.lower() in ("chatgpt", "codex") or (app_key == "ChatGPT" and total_steps == 1)
        if is_codex:
            return {
                "step_id": step_id, "label": label, "cmd": cmd, "executable": executable,
                "required": required, "verification": verification, "ver_type": ver_type,
                "targets": targets, "is_codex": True, "is_happ": False, "is_incy": False,
            }

        step_id, label, executable, cmd, is_happ, is_incy = self._configure_vpn_launch_step(
            step_id, label, executable, cmd, ver_type, app_key, selected_vpn, connect_vpn, self.config.get("apps", {}),
        )
        executable = self._resolve_executable_path(executable, cmd)
        return {
            "step_id": step_id, "label": label, "cmd": cmd, "executable": executable,
            "required": required, "verification": verification, "ver_type": ver_type,
            "targets": targets, "is_codex": False, "is_happ": is_happ, "is_incy": is_incy,
        }

    def _run_codex_step(self, spec, app_key, launched, verified_steps, cancel_event, progress_callback):
        step_id, label, verification = spec["step_id"], spec["label"], spec["verification"]
        if progress_callback:
            progress_callback({"step_id": step_id, "app": label, "state": "starting"})
        try:
            raw_to = verification.get("timeout") if isinstance(verification, dict) else None
            result = diagnose_codex_launch(
                "2",
                spec["executable"],
                self._find_visible_window,
                timeout=float(raw_to) if raw_to is not None else 20.0,
                allow_existing=True,
                cancel_event=cancel_event,
            )
        except (OSError, ValueError) as error:
            LOG.exception("Codex launch through Explorer failed")
            result = {"state": "error", "error": str(error)}

        state = result.get("state")
        if state == "cancelled":
            return False, self._build_launch_result(app_key, launched, verified_steps, cancelled=True)
        if state != "window_visible":
            LOG.error("Codex launch was not verified: %s", state)
            if progress_callback:
                progress_callback({"step_id": step_id, "app": label, "state": "failed", "error": state})
            if spec["required"]:
                return False, self._build_launch_result(
                    app_key, launched, verified_steps, failed_step=step_id, reason=f"step_{step_id}_failed_verification",
                )
            return False, None

        launched.append(label)
        verified_steps.append(step_id)
        if progress_callback:
            progress_callback({"step_id": step_id, "app": label, "state": "verified"})
        return True, None

    def _is_step_already_running(self, spec):
        if spec["is_happ"] or spec["is_incy"]:
            return self.check_happ_vpn_active() if spec["is_happ"] else self.check_incy_vpn_active()

        target_names = spec["targets"] if spec["targets"] else [Path(spec["executable"]).name.lower()]
        is_browser_or_bg = any(b in t for t in target_names for b in ("chrome", "msedge", "brave", "opera", "browser"))
        matching_procs = [p for p in psutil.process_iter(["name"]) if (p.info["name"] or "").lower() in target_names]
        if not matching_procs:
            return False
        return self._has_visible_window(target_names) if is_browser_or_bg else True

    def _maybe_heal_antigravity(self, spec, app_key, selected_vpn, launched, verified_steps, cancel_event, progress_callback):
        is_ag = (spec["step_id"] == "antigravity") or ("antigravity.exe" in str(spec["executable"]).lower())
        if not is_ag or spec["is_happ"] or spec["is_incy"] or selected_vpn != "incy":
            return False, None
        google_ok = self.probe_google_https(timeout=2.5)
        if cancel_event and cancel_event.is_set():
            return True, self._build_launch_result(app_key, launched, verified_steps, cancelled=True, reason="cancelled")
        if google_ok:
            return False, None

        LOG.warning("Pre-launch check for Antigravity: Google HTTPS unreachable! Running auto-heal...")
        heal_kwargs = {"attempts": 2}
        try:
            sig = inspect.signature(self.heal_vpn_and_antigravity)
            if "cancel_event" in sig.parameters or any(p.kind == p.VAR_KEYWORD for p in sig.parameters.values()):
                heal_kwargs["cancel_event"] = cancel_event
        except (TypeError, ValueError):
            pass
        heal_res = self.heal_vpn_and_antigravity(**heal_kwargs)
        if heal_res.get("cancelled") or (cancel_event and cancel_event.is_set()):
            return True, self._build_launch_result(app_key, launched, verified_steps, cancelled=True)
        if not heal_res.get("success"):
            if progress_callback:
                progress_callback({"step_id": spec["step_id"], "app": spec["label"], "state": "failed"})
            if spec["required"]:
                return True, self._build_launch_result(
                    app_key, launched, verified_steps,
                    failed_step=spec["step_id"],
                    reason=heal_res.get("error") or "antigravity_heal_failed",
                )
            return True, None
        LOG.info("Auto-healed VPN before Antigravity launch (server: %s)", heal_res.get("server"))
        launched.append(spec["label"])
        verified_steps.append(spec["step_id"])
        if progress_callback:
            progress_callback({"step_id": spec["step_id"], "app": spec["label"], "state": "verified"})
        return True, None

    @staticmethod
    def _spawn_step_process(cmd, executable, is_vpn_managed):
        try:
            process = None if is_vpn_managed else subprocess.Popen(
                cmd, cwd=str(Path(executable).parent),
                creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP,
                env=sanitized_child_env(),
            )
        except OSError as e:
            if getattr(e, "winerror", None) != 740:
                raise
            LOG.warning("WinError 740 for %s, elevating via ShellExecuteW 'runas'", executable)
            params_str = subprocess.list2cmdline([str(p) for p in cmd[1:]]) if len(cmd) > 1 else ""
            ret = shell_execute_runas(str(executable), params_str, str(Path(executable).parent))
            if ret <= 32:
                raise RuntimeError(f"ShellExecuteW 'runas' failed with code {ret} for {executable}") from e
            process = None

        if not is_vpn_managed:
            time.sleep(0.3)
        exit_code = process.poll() if process is not None else None
        if exit_code not in (None, 0):
            raise RuntimeError(f"Application exited immediately with code {exit_code}: {executable}")
        return process

    def _verify_vpn_step(self, spec, app_key, launched, verified_steps, cancel_event, progress_callback):
        step_id, label = spec["step_id"], spec["label"]
        if progress_callback:
            progress_callback({"step_id": step_id, "app": label, "state": "connecting"})
        vpn_res = self.connect_happ_vpn(cancel_event=cancel_event) if spec["is_happ"] else self.connect_incy_vpn(cancel_event=cancel_event)
        if vpn_res.get("cancelled"):
            return self._build_launch_result(app_key, launched, verified_steps, cancelled=True)
        if not vpn_res.get("verified"):
            if progress_callback:
                progress_callback({"step_id": step_id, "app": label, "state": "failed", "error": vpn_res.get("reason", "vpn_failed")})
            if spec["required"]:
                LOG.error("Required VPN step %s failed; halting scenario", step_id)
                return self._build_launch_result(
                    app_key, launched, verified_steps, failed_step=step_id, reason="vpn_verification_failed",
                )
            return None

        verified_steps.append(step_id)
        if progress_callback:
            progress_callback({"step_id": step_id, "app": label, "state": "verified"})
        return None

    def _verify_process_step(self, spec, process, app_key, launched, verified_steps, cancel_event, progress_callback):
        step_id, label, executable, verification = spec["step_id"], spec["label"], spec["executable"], spec["verification"]
        time.sleep(0.5)
        target_names = spec["targets"] if spec["targets"] else [Path(executable).name.lower()]
        raw_ver_to = verification.get("timeout") if isinstance(verification, dict) else None
        ver_deadline = time.time() + max(0.5, float(raw_ver_to) if raw_ver_to is not None else 1.0)
        process_verified = False
        is_bootstrap_loader = bool(spec["targets"]) and Path(executable).name.lower() not in target_names

        while True:
            target_running = any((p.info["name"] or "").lower() in target_names for p in psutil.process_iter(["name"]))
            process_verified = target_running if is_bootstrap_loader else (target_running or (process is not None and process.poll() is None))
            if (cancel_event and cancel_event.is_set()) or process_verified or time.time() >= ver_deadline:
                break
            time.sleep(0.5)

        if cancel_event and cancel_event.is_set():
            LOG.info("Launch cancelled during verification of step %s", step_id)
            return self._build_launch_result(
                app_key, launched, verified_steps, failed_step=None, cancelled=True, reason="cancelled",
            )
        if process_verified:
            verified_steps.append(step_id)
            if progress_callback:
                progress_callback({"step_id": step_id, "app": label, "state": "verified"})
            return None

        if progress_callback:
            progress_callback({"step_id": step_id, "app": label, "state": "failed"})
        if spec["required"]:
            LOG.error("Required app step %s failed verification; halting scenario", step_id)
            return self._build_launch_result(
                app_key, launched, verified_steps, failed_step=step_id, reason=f"step_{step_id}_failed_verification",
            )
        return None

    @staticmethod
    def _build_launch_result(
        app_key,
        launched,
        verified_steps,
        *,
        success=False,
        cancelled=False,
        desktop_minimized=False,
        **extra,
    ):
        res = {
            "app": app_key,
            "launched": launched,
            "verified_steps": verified_steps,
            "success": success,
            "desktop_minimized": desktop_minimized,
        }
        if cancelled:
            res["cancelled"] = True
        res.update(extra)
        return res

    def _execute_launch_step(
        self, spec, app_key, selected_vpn, launched, verified_steps, cancel_event, progress_callback,
    ):
        if spec["is_codex"]:
            step_codex_ok, early = self._run_codex_step(
                spec, app_key, launched, verified_steps, cancel_event, progress_callback,
            )
            return step_codex_ok, early

        if self._is_step_already_running(spec):
            LOG.info("Step %s (%s) is already running verified", spec["step_id"], spec["label"])
            launched.append(f"{spec['label']} (already running verified)")
            verified_steps.append(spec["step_id"])
            if progress_callback:
                progress_callback({"step_id": spec["step_id"], "app": spec["label"], "state": "already_running_verified"})
            return False, None

        healed_or_handled, early = self._maybe_heal_antigravity(
            spec, app_key, selected_vpn, launched, verified_steps, cancel_event, progress_callback,
        )
        if early is not None or healed_or_handled:
            return False, early

        if cancel_event and cancel_event.is_set():
            return False, self._build_launch_result(
                app_key, launched, verified_steps, cancelled=True, reason="cancelled",
            )

        if progress_callback:
            progress_callback({"step_id": spec["step_id"], "app": spec["label"], "state": "starting"})
        process = self._spawn_step_process(
            spec["cmd"], spec["executable"], spec["is_incy"] or spec["is_happ"],
        )
        launched.append(spec["label"])
        if spec["is_happ"] or spec["is_incy"]:
            early = self._verify_vpn_step(spec, app_key, launched, verified_steps, cancel_event, progress_callback)
        else:
            early = self._verify_process_step(
                spec, process, app_key, launched, verified_steps, cancel_event, progress_callback,
            )
        return False, early

    def _minimize_after_launch(self, minimize_after, codex_verified, cancel_event):
        if not minimize_after or (cancel_event and cancel_event.is_set()):
            return False
        try:
            if codex_verified:
                return self.minimize_workspace_windows(cancel_event)
            self.minimize_all_windows()
            return True
        except Exception:
            LOG.exception("Workspace launched but windows could not be minimized")
            return False

    def launch_app(self, app_key, workspace_id=None, progress_callback=None, vpn=None, connect_vpn=True):
        app_config = self.config.get("apps", {}).get(app_key) or self.config.get("scenarios", {}).get(app_key)
        if not app_config:
            raise ValueError("Application is not configured")
        if isinstance(app_config, str) and app_config in self.config.get("scenarios", {}):
            app_config = self.config["scenarios"][app_config]

        scenario = app_config if isinstance(app_config, dict) else {}
        minimize_after = bool(scenario.get("minimize_after", False))
        inter_app_delay = max(0.0, float(scenario.get("inter_app_delay_seconds", 1.5)))
        raw_steps = scenario.get("steps") if scenario else app_config
        direct_vpn = app_key.lower() if isinstance(app_key, str) and app_key.lower() in {"happ", "incy"} else None
        selected_vpn = str(vpn or direct_vpn or self.config.get("default_vpn", "incy")).lower().strip()

        cancel_event = None
        if workspace_id:
            cancel_event = threading.Event()
            with self._get_workspace_lock():
                self.workspace_cancellations[workspace_id] = cancel_event

        normalized_steps = self._ensure_required_vpn_step(
            self._normalize_launch_steps(raw_steps, app_key),
            app_key,
            vpn,
            connect_vpn,
            bool(scenario),
        )
        launched: list[str] = []
        verified_steps: list[dict] = []
        warnings: list[str] = []
        codex_verified = False
        try:
            for idx, step in enumerate(normalized_steps):
                if cancel_event and cancel_event.is_set():
                    LOG.info("Workspace launch cancelled before step %s (%s)", idx + 1, step.get("id"))
                    return self._build_launch_result(app_key, launched, verified_steps, cancelled=True)

                try:
                    spec = self._resolve_launch_step(
                        step, idx, app_key, selected_vpn, connect_vpn, total_steps=len(normalized_steps),
                    )
                except (FileNotFoundError, OSError) as err:
                    if bool(step.get("required", True)):
                        raise
                    step_id = step.get("id") or f"step_{idx + 1}"
                    label = step.get("label") or step_id
                    LOG.warning("Skipping optional step %s (%s): %s", step_id, label, err)
                    warnings.append(f"{label}: {err}")
                    if progress_callback:
                        progress_callback({"step_id": step_id, "app": label, "state": "skipped_optional", "reason": str(err)})
                    continue
                if spec is None:
                    continue

                step_codex_ok, early = self._execute_launch_step(
                    spec, app_key, selected_vpn, launched, verified_steps, cancel_event, progress_callback,
                )
                codex_verified = codex_verified or step_codex_ok
                if early is not None:
                    return early

                if idx < len(normalized_steps) - 1:
                    time.sleep(inter_app_delay)

            desktop_minimized = self._minimize_after_launch(minimize_after, codex_verified, cancel_event)
            if cancel_event and cancel_event.is_set():
                return self._build_launch_result(
                    app_key, launched, verified_steps, cancelled=True, desktop_minimized=desktop_minimized,
                )
            extra = {"warnings": warnings} if warnings else {}
            return self._build_launch_result(
                app_key, launched, verified_steps, success=True, desktop_minimized=desktop_minimized, **extra,
            )
        finally:
            if cancel_event and workspace_id:
                with self._get_workspace_lock():
                    self.workspace_cancellations.pop(workspace_id, None)

    def cancel_workspace(self, workspace_id):
        with self._get_workspace_lock():
            cancel_event = self.workspace_cancellations.get(workspace_id)
        if not cancel_event:
            return {"workspace_id": workspace_id, "state": "not_running"}
        cancel_event.set()
        return {"workspace_id": workspace_id, "state": "cancelling"}

    @staticmethod
    def kill_process(process_name):
        return kill_process_by_name(process_name, PROTECTED_PROCESSES, allow_desktop_agent_alias=False)

    @staticmethod
    def kill_process_by_pid(pid):
        return kill_process_pid(pid, PROTECTED_PROCESSES)

    def restart_service(self, service_key):
        return restart_windows_service(service_key, self.config.get("services"))
