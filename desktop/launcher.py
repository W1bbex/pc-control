"""Application launcher, workspace coordinator and process killer mixin."""

from __future__ import annotations

import ctypes
import inspect
import logging
import math
import os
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
from desktop.launch_plan import (
    WORKSPACE,
    LaunchOutcome,
    build_simple_step,
    configure_vpn_launch_step,
    normalize_launch_steps,
    parse_step_verification,
    plan_launch,
    resolve_executable_path,
    run_launch_plan,
)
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
        workspace_lock: threading.Lock
        workspace_cancellations: dict[str, threading.Event]
        def check_happ_vpn_active(self) -> bool: ...
        def check_incy_vpn_active(self) -> bool: ...
        def connect_happ_vpn(self, *args: Any, **kwargs: Any) -> dict[str, Any]: ...
        def connect_incy_vpn(self, *args: Any, **kwargs: Any) -> dict[str, Any]: ...
        def heal_vpn_and_antigravity(self, *args: Any, **kwargs: Any) -> dict[str, Any]: ...
        def minimize_all_windows(self) -> Any: ...
        def probe_google_https(self, *args: Any, **kwargs: Any) -> bool: ...

    def _get_workspace_lock(self) -> threading.Lock:
        lock = getattr(self, "workspace_lock", None)
        if lock is None:
            lock = threading.Lock()
            self.workspace_lock = lock
        if getattr(self, "workspace_cancellations", None) is None:
            self.workspace_cancellations = {}
        return lock

    @staticmethod
    def send_key_esc(count: int = 1, delay: float = 0.3) -> Any:
        """Simulate pressing Escape using hardware scan codes."""
        count = max(1, min(int(count), 50))
        delay = float(delay)
        if not math.isfinite(delay):
            delay = 0.3
        delay = max(0.05, min(delay, 5.0))
        return simulate_key_esc(ctypes.windll.user32, count=count, delay=delay)

    @staticmethod
    def _has_visible_window(target_names: Any) -> bool:
        return bool(LauncherMixin._find_visible_window(target_names))

    @staticmethod
    def _find_visible_window(target_names: Any, *, exclude_minimized: bool = False) -> Any:
        """Return a visible top-level HWND owned by one of the target processes."""
        return find_visible_window(
            ctypes.windll.user32, psutil, target_names, exclude_minimized=exclude_minimized,
        )

    def minimize_workspace_windows(self, cancel_event: threading.Event | None = None) -> Any:
        """Minimize the workspace and check for a Codex window restored during startup."""
        if cancel_event is None:
            cancel_event = threading.Event()
        return minimize_workspace_windows_impl(
            ctypes.windll.user32,
            self.minimize_all_windows,
            self._find_visible_window,
            cancel_event,
        )

    _build_simple_step = staticmethod(build_simple_step)
    _normalize_launch_steps = staticmethod(normalize_launch_steps)
    _parse_step_verification = staticmethod(parse_step_verification)
    _configure_vpn_launch_step = staticmethod(configure_vpn_launch_step)
    _resolve_executable_path = staticmethod(resolve_executable_path)

    def _resolve_launch_step(self, step: dict[str, Any], idx: int, app_key: str, selected_vpn: str, connect_vpn: bool, total_steps: int = 1) -> dict[str, Any] | None:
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

    def _run_codex_step(self, spec: dict[str, Any], app_key: str, launched: list[str], verified_steps: list[str], cancel_event: threading.Event | None, progress_callback: Any) -> tuple[bool, dict[str, Any] | None]:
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

    def _is_step_already_running(self, spec: dict[str, Any]) -> bool:
        if spec["is_happ"] or spec["is_incy"]:
            return self.check_happ_vpn_active() if spec["is_happ"] else self.check_incy_vpn_active()

        target_names = spec["targets"] if spec["targets"] else [Path(spec["executable"]).name.lower()]
        is_browser_or_bg = any(b in t for t in target_names for b in ("chrome", "msedge", "brave", "opera", "browser"))
        matching_procs = [p for p in psutil.process_iter(["name"]) if (p.info["name"] or "").lower() in target_names]
        if not matching_procs:
            return False
        return self._has_visible_window(target_names) if is_browser_or_bg else True

    def _invoke_vpn_heal(self, cancel_event: threading.Event | None) -> dict[str, Any]:
        heal_kwargs: dict[str, Any] = {"attempts": 2}
        try:
            sig = inspect.signature(self.heal_vpn_and_antigravity)
            if "cancel_event" in sig.parameters or any(p.kind == p.VAR_KEYWORD for p in sig.parameters.values()):
                heal_kwargs["cancel_event"] = cancel_event
        except (TypeError, ValueError):
            LOG.debug("Could not inspect heal_vpn_and_antigravity signature; omitting cancel_event")
        return self.heal_vpn_and_antigravity(**heal_kwargs)

    def _maybe_heal_antigravity(self, spec: dict[str, Any], app_key: str, selected_vpn: str, launched: list[str], verified_steps: list[str], cancel_event: threading.Event | None, progress_callback: Any) -> tuple[bool, dict[str, Any] | None]:
        is_ag = (spec["step_id"] == "antigravity") or ("antigravity.exe" in str(spec["executable"]).lower())
        if app_key == WORKSPACE or not is_ag or spec["is_happ"] or spec["is_incy"] or selected_vpn != "incy":
            return False, None
        google_ok = self.probe_google_https(timeout=2.5)
        if cancel_event and cancel_event.is_set():
            return True, self._build_launch_result(app_key, launched, verified_steps, cancelled=True, reason="cancelled")
        if google_ok:
            return False, None

        LOG.warning("Pre-launch check for Antigravity: Google HTTPS unreachable! Running auto-heal...")
        heal_res = self._invoke_vpn_heal(cancel_event)
        if heal_res.get("cancelled") or (cancel_event and cancel_event.is_set()):
            return True, self._build_launch_result(app_key, launched, verified_steps, cancelled=True)
        if not heal_res.get("success"):
            if progress_callback:
                progress_callback({"step_id": spec["step_id"], "app": spec["label"], "state": "failed"})
            if not spec["required"]:
                return True, None
            return True, self._build_launch_result(
                app_key, launched, verified_steps,
                failed_step=spec["step_id"],
                reason=heal_res.get("error") or "antigravity_heal_failed",
            )
        LOG.info("Auto-healed VPN before Antigravity launch (server: %s)", heal_res.get("server"))
        launched.append(spec["label"])
        verified_steps.append(spec["step_id"])
        if progress_callback:
            progress_callback({"step_id": spec["step_id"], "app": spec["label"], "state": "verified"})
        return True, None

    @staticmethod
    def _spawn_step_process(cmd: list[str], executable: str, is_vpn_managed: bool) -> subprocess.Popen[bytes] | None:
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

    def _verify_vpn_step(self, spec: dict[str, Any], app_key: str, launched: list[str], verified_steps: list[str], cancel_event: threading.Event | None, progress_callback: Any) -> dict[str, Any] | None:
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

    def _verify_process_step(self, spec: dict[str, Any], process: subprocess.Popen[bytes] | None, app_key: str, launched: list[str], verified_steps: list[str], cancel_event: threading.Event | None, progress_callback: Any) -> dict[str, Any] | None:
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
        app_key: str,
        launched: list[str],
        verified_steps: list[str],
        *,
        success: bool = False,
        cancelled: bool = False,
        desktop_minimized: bool = False,
        **extra: Any,
    ) -> dict[str, Any]:
        res: dict[str, Any] = {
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
        self, spec: dict[str, Any], app_key: str, selected_vpn: str, launched: list[str], verified_steps: list[str], cancel_event: threading.Event | None, progress_callback: Any,
    ) -> tuple[bool, dict[str, Any] | None]:
        if spec["is_codex"]:
            step_codex_ok, early = self._run_codex_step(
                spec, app_key, launched, verified_steps, cancel_event, progress_callback,
            )
            return step_codex_ok, early

        # INCY must finish Google verification and any server switch before parallel launches.
        verify_incy = app_key == WORKSPACE and spec["is_incy"]
        if not verify_incy and self._is_step_already_running(spec):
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

    def _minimize_after_launch(self, minimize_after: bool, codex_verified: bool, cancel_event: threading.Event | None) -> bool:
        if not minimize_after or (cancel_event and cancel_event.is_set()):
            return False
        try:
            if codex_verified:
                return bool(self.minimize_workspace_windows(cancel_event))
            self.minimize_all_windows()
            return True
        except Exception:
            LOG.exception("Workspace launched but windows could not be minimized")
            return False

    def _prepare_launch_request(self, app_key: str, vpn: str | None, connect_vpn: bool) -> tuple[list[dict[str, Any]], int, str, bool, float]:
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
        steps, concurrent = plan_launch(
            self._normalize_launch_steps(raw_steps, app_key), app_key, vpn, connect_vpn, bool(scenario),
        )
        return steps, concurrent, selected_vpn, minimize_after, inter_app_delay

    def _run_single_launch_step(
        self, step: dict[str, Any], idx: int, total_steps: int, outcome: LaunchOutcome, app_key: str, selected_vpn: str, connect_vpn: bool, cancel_event: threading.Event | None, progress_callback: Any,
    ) -> bool:
        if cancel_event is not None and cancel_event.is_set():
            outcome.early = self._build_launch_result(app_key, outcome.launched, outcome.verified, cancelled=True)
            return False
        try:
            spec = self._resolve_launch_step(step, idx, app_key, selected_vpn, connect_vpn, total_steps=total_steps)
        except OSError as err:
            if step.get("required", True):
                raise
            step_id = step.get("id") or f"step_{idx + 1}"
            label = step.get("label") or step_id
            LOG.warning("Skipping optional step %s (%s): %s", step_id, label, err)
            outcome.warnings.append(f"{label}: {err}")
            if progress_callback:
                progress_callback({"step_id": step_id, "app": label, "state": "skipped_optional", "reason": str(err)})
            return False
        if spec is None:
            return False
        codex_ok, outcome.early = self._execute_launch_step(
            spec, app_key, selected_vpn, outcome.launched, outcome.verified, cancel_event, progress_callback,
        )
        outcome.codex_verified |= codex_ok
        return True

    def launch_app(self, app_key: str, workspace_id: str | None = None, progress_callback: Any = None, vpn: str | None = None, connect_vpn: bool = True) -> dict[str, Any]:
        steps, concurrent, selected_vpn, minimize_after, inter_app_delay = self._prepare_launch_request(
            app_key, vpn, connect_vpn,
        )
        cancel_event = None
        if workspace_id:
            cancel_event = threading.Event()
            with self._get_workspace_lock():
                self.workspace_cancellations[workspace_id] = cancel_event

        def run(idx: int, outcome: LaunchOutcome) -> bool:
            return self._run_single_launch_step(
                steps[idx], idx, len(steps), outcome, app_key, selected_vpn, connect_vpn, cancel_event, progress_callback,
            )

        try:
            result = run_launch_plan(steps, concurrent, run, inter_app_delay)
            if result.early is not None:
                return result.early
            minimized = self._minimize_after_launch(minimize_after, result.codex_verified, cancel_event)
            cancelled = cancel_event is not None and cancel_event.is_set()
            extra = {"warnings": result.warnings} if result.warnings else {}
            return self._build_launch_result(
                app_key, result.launched, result.verified, success=not cancelled, cancelled=cancelled,
                desktop_minimized=minimized, **extra,
            )
        finally:
            if cancel_event and workspace_id:
                with self._get_workspace_lock():
                    if self.workspace_cancellations.get(workspace_id) is cancel_event:
                        self.workspace_cancellations.pop(workspace_id, None)

    def cancel_workspace(self, workspace_id: str) -> dict[str, Any]:
        with self._get_workspace_lock():
            cancel_event = self.workspace_cancellations.get(workspace_id)
        if not cancel_event:
            return {"workspace_id": workspace_id, "state": "not_running"}
        cancel_event.set()
        return {"workspace_id": workspace_id, "state": "cancelling"}

    @staticmethod
    def kill_process(process_name: str) -> Any:
        return kill_process_by_name(process_name, PROTECTED_PROCESSES, allow_desktop_agent_alias=False)

    @staticmethod
    def kill_process_by_pid(pid: int) -> Any:
        return kill_process_pid(pid, PROTECTED_PROCESSES)

    def restart_service(self, service_key: str) -> Any:
        return restart_windows_service(service_key, self.config.get("services"))
