from __future__ import annotations

import ipaddress
import os
import subprocess
from pathlib import Path
from typing import Any

from core.process_utils import (
    get_top_processes,
    kill_process_by_name,
    restart_windows_service,
)
from core.process_utils import (
    kill_process_by_pid as kill_process_pid,
)
from core.runtime_config import get_env
from system.constants import LOG, PROTECTED_PROCESSES


def _rewrite_hosts_bytes(raw_bytes: bytes, target_ip: str, target_domain: str) -> tuple[bytes, bool]:
    """Return updated hosts file bytes and whether a change was required."""
    raw_lines = raw_bytes.splitlines()
    eol = b"\r\n" if b"\r\n" in raw_bytes else b"\n"
    target_domain_l = target_domain.lower()
    found = False
    updated = False
    for i, line_bytes in enumerate(raw_lines):
        code_part = line_bytes.decode("utf-8", errors="replace").partition("#")[0].strip()
        parts = code_part.split()
        if len(parts) < 2 or target_domain_l not in [alias.lower() for alias in parts[1:]]:
            continue
        found = True
        if parts[0] != target_ip:
            _raw_code_bytes, sep_bytes, raw_comment_bytes = line_bytes.partition(b"#")
            if sep_bytes and raw_comment_bytes.strip():
                comment_suffix_bytes = b" #" + raw_comment_bytes
            else:
                comment_suffix_bytes = b" # pc-control direct" if len(parts) == 2 else b""
            if len(parts) == 2:
                raw_lines[i] = f"{target_ip} {target_domain}".encode() + comment_suffix_bytes
            else:
                remaining_aliases = [alias for alias in parts[1:] if alias.lower() != target_domain_l]
                raw_lines[i] = f"{parts[0]} {' '.join(remaining_aliases)}".encode() + comment_suffix_bytes
                raw_lines.append(f"{target_ip} {target_domain} # pc-control direct".encode())
            updated = True
        break

    if not found:
        raw_lines.append(f"{target_ip} {target_domain} # pc-control direct".encode())
        updated = True
    if not updated:
        return raw_bytes, False
    return eol.join(raw_lines) + (eol if raw_lines else b""), True


class ProcessManagerMixin:
    """Mixin for process inspection, process termination, service management, and hosts mapping."""

    config: dict[str, Any]

    @staticmethod
    def top_processes() -> list[dict[str, Any]]:
        return get_top_processes()

    @staticmethod
    def kill_process(process_name: Any) -> dict[str, Any]:
        return kill_process_by_name(
            process_name,
            PROTECTED_PROCESSES,
            allow_desktop_agent_alias=True,
        )

    @staticmethod
    def kill_process_by_pid(pid: Any) -> dict[str, Any]:
        return kill_process_pid(pid, PROTECTED_PROCESSES)

    def restart_service(self, service_key: Any) -> dict[str, Any]:
        return restart_windows_service(service_key, self.config.get("services"))

    @staticmethod
    def restart_desktop_agent() -> dict[str, Any]:
        task_name = "PC Control Desktop Agent"
        subprocess.run(
            ["schtasks.exe", "/End", "/TN", task_name],
            capture_output=True,
            timeout=15,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        completed = subprocess.run(
            ["schtasks.exe", "/Run", "/TN", task_name],
            capture_output=True,
            text=True,
            timeout=15,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        if completed.returncode != 0:
            err = (completed.stderr or "").strip() or (completed.stdout or "").strip() or f"schtasks failed with code {completed.returncode}"
            raise RuntimeError(err)
        return {"task": task_name}

    def _ensure_hosts_mapping(self) -> None:
        try:
            target_ip = get_env("API_HOSTS_IP", self.config.get("api_hosts_ip", "")).strip()
            if not target_ip:
                return
            try:
                target_ip = str(ipaddress.ip_address(target_ip))
            except ValueError:
                LOG.warning("Ignoring invalid API_HOSTS_IP value: %r", target_ip)
                return
            sys_root = get_env("SystemRoot", r"C:\Windows")
            hosts_path = Path(sys_root) / "System32" / "drivers" / "etc" / "hosts"
            if not hosts_path.exists():
                return
            target_domain = (
                get_env("API_HOSTS_DOMAIN")
                or self.config.get("api_hosts_domain")
                or get_env("MQTT_HOST")
                or self.config.get("mqtt", {}).get("host", "")
            ).strip()
            if not target_domain or target_domain == "mqtt.example.com" or any(ch.isspace() for ch in target_domain):
                return

            out_bytes, updated = _rewrite_hosts_bytes(hosts_path.read_bytes(), target_ip, target_domain)
            if updated:
                # Update existing hosts file in place to preserve Windows system DACLs/ACLs and non-UTF8 bytes.
                with open(hosts_path, "wb") as f:
                    f.write(out_bytes)
                    f.flush()
                    os.fsync(f.fileno())
                LOG.info("Updated hosts file: %s -> %s", target_domain, target_ip)
        except Exception as e:
            LOG.warning("Could not verify/update hosts file: %s", e)
