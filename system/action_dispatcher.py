from __future__ import annotations

import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, ClassVar

from core.agent_common import execute_common_agent_action, suspend_windows_system
from core.runtime_config import get_env
from system.constants import BASE_DIR, LOG
from system.session_manager import (
    active_console_session,
    find_active_interactive_session_id,
)


def _find_first_existing(candidates: list[str | None]) -> str | None:
    return next((p for p in candidates if p and Path(p).is_file()), None)


class ActionDispatcher:
    """Execute commands using the system agent’s supplied callbacks."""

    def __init__(
        self, config: dict[str, Any], unlock_lock: Any, *, acknowledge: Callable[..., Any], collect_telemetry: Callable[[], Any], publish_status: Callable[..., Any],
        top_processes: Callable[[], Any], turn_off_led: Callable[[], Any], kill_process: Callable[[Any], Any], kill_process_by_pid: Callable[[Any], Any],
        restart_service: Callable[[Any], Any], restart_desktop_agent: Callable[[], Any],
    ) -> None:
        self.config = config
        self.unlock_lock = unlock_lock
        self.acknowledge = acknowledge
        self.collect_telemetry = collect_telemetry
        self.publish_status = publish_status
        self.top_processes = top_processes
        self._turn_off_led_esp = turn_off_led
        self.kill_process = kill_process
        self.kill_process_by_pid = kill_process_by_pid
        self.restart_service = restart_service
        self.restart_desktop_agent = restart_desktop_agent

    def _find_psexec(self) -> tuple[str | None, list[str | None]]:
        unlock_cfg = self.config.get("unlock", {})
        candidates = [
            unlock_cfg.get("psexec_path"),
            str(BASE_DIR / "PsExec64.exe"),
            str(BASE_DIR / "hardware" / "PsExec64.exe"),
            shutil.which("PsExec64.exe"),
            shutil.which("PsExec.exe"),
        ]
        return _find_first_existing(candidates), candidates

    def _run_lock_tool(self, cmd: list[str], label: str, no_window: int) -> tuple[bool, str | None]:
        process = None
        try:
            process = subprocess.Popen(cmd, creationflags=no_window)
            code = process.wait(timeout=5)
            if code == 0:
                return True, None
            return False, f"{label} exited with code {code}"
        except subprocess.TimeoutExpired:
            if process is not None:
                process.kill()
            msg = f"{label} timed out"
            LOG.warning("%s", msg)
            return False, msg
        except Exception as err:
            LOG.warning("%s lock failed: %s", label, err)
            return False, str(err)

    def _resolve_unlock_tools(self) -> tuple[str, str, str]:
        unlock_cfg = self.config.get("unlock", {})
        psexec, psexec_candidates = self._find_psexec()
        if not psexec:
            LOG.error("PsExec64.exe not found in candidates: %s", psexec_candidates)
            raise FileNotFoundError(
                f"PsExec64.exe executable not found in local system (checked: {[c for c in psexec_candidates if c]})"
            )

        pythonw_candidates = [
            unlock_cfg.get("pythonw_path"),
            str(BASE_DIR / ".venv" / "Scripts" / "pythonw.exe"),
            str(Path(sys.executable).with_name("pythonw.exe")),
            shutil.which("pythonw.exe"),
            sys.executable,
        ]
        pythonw = _find_first_existing(pythonw_candidates)
        if not pythonw:
            LOG.error("pythonw.exe not found in candidates: %s", pythonw_candidates)
            raise FileNotFoundError(
                f"pythonw.exe not found in local system (checked: {[c for c in pythonw_candidates if c]})"
            )

        script_candidates = [
            unlock_cfg.get("script_path"),
            str(BASE_DIR / "scripts" / "type_password.py"),
            str(BASE_DIR / "type_password.py"),
        ]
        script = _find_first_existing(script_candidates)
        if not script:
            LOG.error("type_password.py not found in candidates: %s", script_candidates)
            raise FileNotFoundError("type_password.py script not found")
        return psexec, pythonw, script

    def _wait_for_unlock_confirmation(self, command_id: str) -> None:
        deadline = time.time() + 15
        while time.time() < deadline:
            session = active_console_session(ttl=0)
            if session["session"] == "unlocked":
                self.publish_status(force=True)
                self.acknowledge(command_id, "executed", {"session": "unlocked"})
                return
            time.sleep(0.3)

        self.publish_status(force=True)
        final_session = active_console_session(ttl=0)
        self.acknowledge(
            command_id,
            "unlock_not_confirmed",
            {"session": final_session["session"]},
        )

    def _action_telemetry(self, command_id: str, _args: dict[str, Any]) -> None:
        self.acknowledge(command_id, "executed", self.collect_telemetry())

    def _action_top_processes(self, command_id: str, _args: dict[str, Any]) -> None:
        self.acknowledge(command_id, "executed", {"processes": self.top_processes()})

    def _action_restart_desktop_agent(self, command_id: str, _args: dict[str, Any]) -> None:
        self.acknowledge(command_id, "executed", self.restart_desktop_agent())

    def _action_lock(self, command_id: str, _args: dict[str, Any]) -> None:
        sid = find_active_interactive_session_id()
        if not sid or sid in (0xFFFFFFFF, -1, 0):
            raise RuntimeError("No active interactive Windows session found to lock")

        no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        last_error = None
        psexec, _ = self._find_psexec()
        if psexec:
            ok, last_error = self._run_lock_tool(
                [psexec, "-accepteula", "-nobanner", "-i", str(sid), "-d", "-s", "rundll32.exe", "user32.dll,LockWorkStation"],
                "PsExec",
                no_window,
            )
            if ok:
                self.acknowledge(command_id, "executed", {"method": "psexec", "session_id": sid})
                return

        tsdiscon = shutil.which("tsdiscon.exe")
        if tsdiscon:
            ok, last_error = self._run_lock_tool([tsdiscon, str(sid)], "tsdiscon", no_window)
            if ok:
                self.acknowledge(command_id, "executed", {"method": "tsdiscon", "session_id": sid})
                return

        self.acknowledge(
            command_id,
            "failed",
            {"error": last_error or "Neither PsExec nor tsdiscon.exe is available in Session 0"},
        )

    def _action_unlock(self, command_id: str, _args: dict[str, Any]) -> None:
        if not self.unlock_lock.acquire(blocking=False):
            LOG.warning("Rejecting concurrent unlock command %s (unlock_lock is busy)", command_id)
            self.acknowledge(command_id, "busy", {"error": "Another unlock command is currently in progress"})
            return

        try:
            psexec, pythonw, script = self._resolve_unlock_tools()
            session = active_console_session(ttl=0)
            if session["session"] == "unlocked":
                self.acknowledge(command_id, "executed", {"session": "unlocked", "already_unlocked": True})
                return
            if session["session"] not in {"login_screen", "locked"}:
                self.acknowledge(command_id, "not_ready", {"session": session["session"]})
                return

            sid = find_active_interactive_session_id()
            if not sid or sid in (0xFFFFFFFF, -1, 0):
                raise RuntimeError("No active interactive Windows session found for unlock")

            completed = subprocess.run(
                [psexec, "-accepteula", "-nobanner", "-s", "-x", "-i", str(sid), pythonw, script],
                capture_output=True,
                text=True,
                timeout=30,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            if completed.returncode != 0:
                LOG.error(
                    "Password input process failed (rc=%s): stdout=%r stderr=%r",
                    completed.returncode,
                    completed.stdout,
                    completed.stderr,
                )
                raise RuntimeError(
                    f"Password input process failed (exit code {completed.returncode}): "
                    f"{completed.stderr.strip() or completed.stdout.strip()}"
                )
            self._wait_for_unlock_confirmation(command_id)
        finally:
            self.unlock_lock.release()

    def _execute_common_action(self, command_id: str, action: str, args: dict[str, Any]) -> bool:
        return execute_common_agent_action(
            command_id,
            action,
            args,
            acknowledge=self.acknowledge,
            pre_suspend_cb=lambda _act: self._turn_off_led_esp(),
            kill_process_fn=lambda name: self.kill_process(name),
            kill_pid_fn=lambda pid: self.kill_process_by_pid(pid),
            restart_service_fn=lambda svc: self.restart_service(svc),
            default_cwd=get_env("USERPROFILE") or "C:\\",
            popen_fn=subprocess.Popen,
            sleep_fn=time.sleep,
            suspend_fn=suspend_windows_system,
        )

    _ACTION_HANDLERS: ClassVar[dict[str, str]] = {
        "telemetry": "_action_telemetry",
        "top_processes": "_action_top_processes",
        "lock": "_action_lock",
        "restart_desktop_agent": "_action_restart_desktop_agent",
        "unlock": "_action_unlock",
    }

    def execute_action(self, command_id: str, action: str, args: dict[str, Any]) -> None:
        try:
            handler_name = self._ACTION_HANDLERS.get(action)
            if handler_name is not None:
                getattr(self, handler_name)(command_id, args)
                return
            if self._execute_common_action(command_id, action, args):
                return
            self.acknowledge(command_id, "unsupported_before_login")
        except PermissionError as error:
            self.acknowledge(command_id, "permission_denied", {"error": str(error)})
        except Exception as error:
            LOG.exception("System action failed: %s", action)
            self.acknowledge(command_id, "failed", {"error": str(error)})
