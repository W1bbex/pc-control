"""VPN management mixin for Happ VPN and INCY VPN automation."""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

import psutil

from core.process_utils import shell_execute_runas
from core.runtime_config import sanitized_child_env
from desktop.vpn_probes import (
    check_happ_vpn_active,
    check_incy_vpn_active,
    get_incy_servers,
    load_incy_preferences,
    probe_google_https,
    run_network_probe,
    select_target_incy_server,
    stop_incy_processes,
    write_incy_preferences_atomic,
)

LOG = logging.getLogger("pc-control-agent")

DEFAULT_HAPP_EXECUTABLE = r"C:\Program Files\FlyFrogLLC\Happ\Happ.exe"
HAPP_CONNECT_URI = "happ://connect"


class VpnManagerMixin:
    """Provides methods to check and connect Happ and INCY VPN services."""

    _init_lock = threading.Lock()
    if TYPE_CHECKING:
        config: dict[str, Any]
        _incy_lock: threading.RLock
        _incy_generation: int

    def _get_incy_lock(self) -> threading.RLock:
        lock = getattr(self, "_incy_lock", None)
        if lock is None:
            with VpnManagerMixin._init_lock:
                lock = getattr(self, "_incy_lock", None)
                if lock is None:
                    lock = threading.RLock()
                    self._incy_lock = lock
        return lock

    _stop_incy_processes = staticmethod(stop_incy_processes)
    _load_incy_preferences = staticmethod(load_incy_preferences)
    _write_incy_preferences_atomic = staticmethod(write_incy_preferences_atomic)
    _run_network_probe = staticmethod(run_network_probe)
    probe_google_https = staticmethod(probe_google_https)
    _select_target_incy_server = staticmethod(select_target_incy_server)

    @classmethod
    def check_happ_vpn_active(cls) -> bool:
        return check_happ_vpn_active(probe_fn=cls._run_network_probe)

    @classmethod
    def check_incy_vpn_active(cls) -> bool:
        return check_incy_vpn_active(probe_fn=cls._run_network_probe)

    @classmethod
    def get_incy_servers(cls) -> list[dict[str, Any]]:
        return get_incy_servers()

    @staticmethod
    def _launch_with_uac_fallback(resolved_exe: str, uri: str = "") -> tuple[bool, int | None]:
        cmd = [resolved_exe, uri] if uri else [resolved_exe]
        creationflags = (
            getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        )
        try:
            subprocess.Popen(
                cmd,
                cwd=str(Path(resolved_exe).parent),
                env=sanitized_child_env(),
                creationflags=creationflags,
            )
            return True, None
        except OSError as e:
            if getattr(e, "winerror", None) == 740:
                LOG.warning("WinError 740 for %s, elevating via ShellExecuteW 'runas'", resolved_exe)
                ret = shell_execute_runas(str(resolved_exe), uri, str(Path(resolved_exe).parent))
                if ret <= 32:
                    LOG.warning("ShellExecuteW 'runas' for %s failed or cancelled (code=%s)", resolved_exe, ret)
                    return False, ret
                return True, None
            raise

    @classmethod
    def _launch_incy_executable(cls, resolved_exe: str) -> tuple[bool, int | None]:
        return cls._launch_with_uac_fallback(resolved_exe)

    @classmethod
    def _launch_happ_uri(cls, resolved_exe: str, uri: str) -> tuple[bool, int | None]:
        return cls._launch_with_uac_fallback(resolved_exe, uri)

    def _finalize_incy_connection(self, verify_google: bool, already_connected: bool = False) -> dict[str, Any]:
        if verify_google and not self.probe_google_https(timeout=3.0):
            LOG.warning("INCY connected, but Google HTTPS probe failed! Auto-switching server...")
            heal_res = self.switch_next_incy_server()
            if heal_res.get("success") and self.probe_google_https(timeout=3.5):
                return {"verified": True, "server": heal_res.get("server")}
            return {
                "verified": False,
                "reason": "google_https_probe_failed",
                "error": heal_res.get("error") or "Google HTTPS probe failed after server switch",
            }
        result: dict[str, Any] = {"verified": True}
        if already_connected:
            result["already_connected"] = True
        return result

    def _ensure_incy_autoconnect_preference(self, gen: int) -> bool:
        with self._get_incy_lock():
            if getattr(self, "_incy_generation", gen) != gen:
                return False
            try:
                pref_path = Path(os.path.expandvars(r"%APPDATA%\incy\preferences.json"))
                if pref_path.exists():
                    prefs = self._load_incy_preferences(pref_path)
                    if not prefs.get("autoConnect"):
                        prefs["autoConnect"] = True
                        self._write_incy_preferences_atomic(pref_path, prefs)
                        LOG.info("Enabled autoConnect in INCY preferences.json")
            except Exception as e:
                LOG.warning("Could not update INCY preferences: %s", e)
            return getattr(self, "_incy_generation", gen) == gen

    def _wait_for_incy_activation(self, gen: int, timeout: int, cancel_event: threading.Event | None, verify_google: bool) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if cancel_event and cancel_event.is_set():
                return {"cancelled": True}
            if getattr(self, "_incy_generation", gen) != gen:
                return {"verified": False, "reason": "superseded"}
            if self.check_incy_vpn_active():
                LOG.info("INCY VPN connection successfully verified via network probe")
                return self._finalize_incy_connection(verify_google)
            time.sleep(0.5)
        if self.check_incy_vpn_active():
            LOG.info("INCY VPN connection verified at deadline")
            return self._finalize_incy_connection(verify_google)
        LOG.warning("INCY VPN verification timed out after %ds", timeout)
        return {"verified": False, "reason": "vpn_verification_timeout"}

    def connect_incy_vpn(self, cancel_event: threading.Event | None = None, timeout: int | None = None, verify_google: bool = True) -> dict[str, Any]:
        """Ensure INCY VPN is connected, autoConnect enabled, and Google HTTPS reachable."""
        LOG.info("Verifying INCY VPN connection")
        if self.check_incy_vpn_active():
            LOG.info("INCY VPN is already active and verified")
            return self._finalize_incy_connection(verify_google, already_connected=True)
        if cancel_event and cancel_event.is_set():
            return {"cancelled": True}
        resolved_exe = os.path.expandvars(str(self.config.get("apps", {}).get("INCY", r"C:\Program Files\INCY\incy.exe")))
        if not Path(resolved_exe).exists():
            LOG.warning("INCY executable not found: %s", resolved_exe)
            return {"verified": False, "reason": "executable_not_found"}
        with self._get_incy_lock():
            gen = getattr(self, "_incy_generation", 0) + 1
            self._incy_generation = gen
        is_running = any((p.info["name"] or "").lower() == "incy.exe" for p in psutil.process_iter(["name"]))
        if is_running and not self._stop_incy_processes():
            LOG.warning("Failed to stop running INCY process; aborting autoConnect update")
            return {"verified": False, "reason": "failed_to_stop_existing_incy"}
        if cancel_event and cancel_event.is_set():
            return {"cancelled": True}
        if not self._ensure_incy_autoconnect_preference(gen):
            return {"verified": False, "reason": "superseded"}
        if cancel_event and cancel_event.is_set():
            return {"cancelled": True}
        LOG.info("Launching INCY: %s", resolved_exe)
        launched, err_code = self._launch_incy_executable(resolved_exe)
        if not launched:
            return {"verified": False, "reason": "uac_denied_or_failed", "code": err_code}
        if timeout is None:
            timeout = max(45, int(self.config.get("vpn_ready_delay_seconds", self.config.get("happ_ready_delay_seconds", 45))))
        return self._wait_for_incy_activation(gen, timeout, cancel_event, verify_google)

    def _apply_incy_server_preference(self, pref_path: Path, servers: list[dict[str, Any]], target_server_id: str | None, gen: int) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        with self._get_incy_lock():
            if getattr(self, "_incy_generation", 0) != gen:
                return None, {"success": False, "error": "Superseded by a newer server switch request"}
            try:
                prefs = self._load_incy_preferences(pref_path)
            except Exception as e:
                LOG.warning("Refusing to overwrite unreadable INCY preferences: %s", e)
                return None, {"success": False, "error": str(e)}

            target = self._select_target_incy_server(servers, prefs.get("selectedServerId"), target_server_id)
            LOG.info("Switching INCY VPN server to: %s (%s, %dms)", target["name"], target["id"], target["latency"])
            prefs["selectedServerId"] = target["id"]
            prefs["lastConnectedServerId"] = target["id"]
            prefs["autoConnect"] = True
            try:
                self._write_incy_preferences_atomic(pref_path, prefs)
            except Exception as e:
                LOG.warning("Failed to write INCY preferences: %s", e)
                return None, {"success": False, "error": f"Failed to write preferences: {e}"}
            return target, None

    def _wait_for_incy_server_reconnect(self, target: dict[str, Any], gen: int, timeout: float = 25.0) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if getattr(self, "_incy_generation", 0) != gen:
                LOG.info("Another INCY server switch was requested, superseding switch to %s", target["name"])
                return {
                    "success": False,
                    "error": "Superseded by a newer server switch request",
                    "server": target["name"],
                    "server_id": target["id"],
                }
            if self.check_incy_vpn_active():
                LOG.info("INCY VPN reconnected on server %s", target["name"])
                return {
                    "success": True,
                    "server": target["name"],
                    "server_id": target["id"],
                    "latency": target["latency"],
                }
            time.sleep(0.5)
        return {
            "success": False,
            "error": "Timeout waiting for INCY tunnel after server switch",
            "server": target["name"],
            "server_id": target["id"],
        }

    def switch_next_incy_server(self, target_server_id: str | None = None) -> dict[str, Any]:
        """Stop INCY, atomically select target/next server in preferences.json, relaunch and wait."""
        servers = self.get_incy_servers()
        if not servers:
            return {"success": False, "error": "No available servers in INCY database"}

        with self._get_incy_lock():
            gen = getattr(self, "_incy_generation", 0) + 1
            self._incy_generation = gen

        if not self._stop_incy_processes():
            return {"success": False, "error": "Failed to stop running INCY VPN processes before updating preferences"}

        pref_path = Path(os.path.expandvars(r"%APPDATA%\incy\preferences.json"))
        target, err_res = self._apply_incy_server_preference(pref_path, servers, target_server_id, gen)
        if err_res is not None:
            return err_res
        if target is None:
            return {"success": False, "error": "Failed to select INCY server"}

        with self._get_incy_lock():
            if getattr(self, "_incy_generation", 0) != gen:
                return {
                    "success": False,
                    "error": "Superseded by a newer server switch request",
                    "server": target["name"],
                    "server_id": target["id"],
                }

        incy_cmd = self.config.get("apps", {}).get("INCY", r"C:\Program Files\INCY\incy.exe")
        resolved_exe = os.path.expandvars(str(incy_cmd))
        if Path(resolved_exe).exists():
            launched, err_code = self._launch_incy_executable(resolved_exe)
            if not launched:
                return {
                    "success": False,
                    "error": f"Elevation failed or was cancelled (code {err_code})",
                    "server": target["name"],
                    "server_id": target["id"],
                }
        else:
            if self.check_incy_vpn_active():
                return {
                    "success": True,
                    "server": target["name"],
                    "server_id": target["id"],
                    "latency": target.get("latency", 0),
                }
            LOG.warning("INCY executable not found at %s", resolved_exe)
            return {
                "success": False,
                "error": f"INCY executable not found at {resolved_exe}",
                "server": target["name"],
                "server_id": target["id"],
            }

        return self._wait_for_incy_server_reconnect(target, gen)

    @staticmethod
    def _kill_antigravity_for_heal() -> None:
        try:
            from core.antigravity.process import kill_ide
            kill_ide()
        except Exception:
            for p in psutil.process_iter(["name", "pid"]):
                if "antigravity" in (p.info["name"] or "").lower():
                    try:
                        p.kill()
                    except (psutil.Error, OSError) as exc:
                        LOG.debug("Failed killing Antigravity pid %s: %s", p.info.get("pid"), exc)

    def _relaunch_antigravity_after_heal(self) -> tuple[bool, str | None]:
        restarted = False
        launch_error = None
        try:
            from core.antigravity.process import launch_ide
            restarted = bool(launch_ide())
        except Exception as e:
            launch_error = str(e)
            LOG.error("Failed to launch Antigravity via switcher: %s", e)

        if not restarted:
            ag_cmd = self.config.get("apps", {}).get("Antigravity", r"%LOCALAPPDATA%\Programs\antigravity\Antigravity.exe")
            ag_exe = os.path.expandvars(str(ag_cmd))
            if Path(ag_exe).exists():
                try:
                    subprocess.Popen(
                        [ag_exe],
                        cwd=str(Path(ag_exe).parent),
                        env=sanitized_child_env(),
                        creationflags=getattr(subprocess, "DETACHED_PROCESS", 0),
                    )
                    restarted = True
                except Exception as e:
                    launch_error = str(e)
                    LOG.error("Failed to launch Antigravity executable %s: %s", ag_exe, e)
        return restarted, launch_error

    @staticmethod
    def _sleep_cancelable(seconds: float, cancel_event: threading.Event | None) -> bool:
        if cancel_event is not None:
            return bool(cancel_event.wait(seconds))
        time.sleep(seconds)
        return False

    def _find_working_incy_server(self, attempts: int, cancel_event: threading.Event | None) -> dict[str, Any] | None:
        for attempt in range(1, attempts + 1):
            if cancel_event and cancel_event.is_set():
                return {"cancelled": True}
            LOG.info("Healing attempt %d/%d: switching INCY server", attempt, attempts)
            switch_res = self.switch_next_incy_server()
            if not switch_res.get("success"):
                LOG.warning("Server switch attempt %d failed: %s", attempt, switch_res.get("error"))
                if self._sleep_cancelable(1.0, cancel_event):
                    return {"cancelled": True}
                continue
            if self._sleep_cancelable(1.5, cancel_event):
                return {"cancelled": True}
            if self.probe_google_https(timeout=4.0):
                LOG.info("Google HTTPS probe succeeded on server %s", switch_res.get("server"))
                return switch_res
            LOG.warning("Google HTTPS probe failed on server %s; trying next", switch_res.get("server"))
        return None

    def heal_vpn_and_antigravity(self, attempts: int = 3, cancel_event: threading.Event | None = None) -> dict[str, Any]:
        """Kill stuck IDE, rotate INCY server until Google HTTPS works, and relaunch IDE."""
        LOG.info("Starting Antigravity & VPN healing routine (attempts=%d)", attempts)
        if cancel_event and cancel_event.is_set():
            return {"success": False, "cancelled": True, "error": "Cancelled"}
        self._kill_antigravity_for_heal()
        working_server = self._find_working_incy_server(attempts, cancel_event)
        if working_server and working_server.get("cancelled"):
            return {"success": False, "cancelled": True, "error": "Cancelled"}
        if not working_server:
            if not (self.check_incy_vpn_active() and self.probe_google_https(timeout=4.0)):
                return {"success": False, "error": "Не удалось найти сервер INCY с рабочим доступом к Google HTTPS"}
            working_server = {"server": "Текущий сервер INCY", "latency": 0}
        restarted, launch_error = self._relaunch_antigravity_after_heal()
        base = {"server": working_server.get("server"), "latency": working_server.get("latency", 0), "google_https_ok": True, "restarted_ide": restarted}
        if not restarted:
            return {"success": False, **base, "error": launch_error or "Не удалось запустить Antigravity IDE"}
        return {"success": True, **base}

    def _resolve_happ_executable(self) -> str:
        happ_cmd = self.config.get("apps", {}).get("Happ", DEFAULT_HAPP_EXECUTABLE)
        resolved = os.path.expandvars(str(happ_cmd))
        if Path(resolved).exists():
            return resolved
        return shutil.which(resolved) or resolved

    def _wait_for_happ_verification(self, started_at: float, timeout: float | None, cancel_event: threading.Event | None) -> dict[str, Any]:
        if timeout is not None:
            verify_timeout = max(0.0, float(timeout) - (time.monotonic() - started_at))
        else:
            verify_timeout = max(
                35,
                int(self.config.get("happ_ready_delay_seconds", self.config.get("vpn_ready_delay_seconds", 35))),
            )
        verify_deadline = time.monotonic() + verify_timeout
        while time.monotonic() < verify_deadline:
            if cancel_event and cancel_event.is_set():
                return {"cancelled": True}
            if self.check_happ_vpn_active():
                LOG.info("HAPP VPN connection successfully verified via network probe")
                return {"verified": True, "method": "url_scheme"}
            time.sleep(0.5)
        if self.check_happ_vpn_active():
            LOG.info("HAPP VPN connection verified at deadline")
            return {"verified": True, "method": "url_scheme"}
        LOG.warning("HAPP VPN connection verification timed out after %ds", verify_timeout)
        return {"verified": False, "reason": "vpn_verification_timeout"}

    def connect_happ_vpn(self, cancel_event: threading.Event | None = None, timeout: float | None = None) -> dict[str, Any]:
        """Ensure Happ VPN is connected using the `happ://connect` URL scheme."""
        LOG.info("Connecting HAPP VPN via URL scheme")
        if self.check_happ_vpn_active():
            LOG.info("HAPP VPN is already active and verified; skipping URL scheme trigger")
            return {"verified": True, "already_connected": True}
        if cancel_event and cancel_event.is_set():
            return {"cancelled": True}

        resolved_exe = self._resolve_happ_executable()
        if not Path(resolved_exe).exists():
            LOG.warning("HAPP executable not found: %s", resolved_exe)
            return {"verified": False, "reason": "executable_not_found"}

        started_at = time.monotonic()
        launched, err_code = self._launch_happ_uri(resolved_exe, HAPP_CONNECT_URI)
        if not launched:
            return {"verified": False, "reason": "uac_denied_or_failed", "code": err_code}
        return self._wait_for_happ_verification(started_at, timeout, cancel_event)
