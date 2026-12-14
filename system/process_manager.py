import ipaddress
import os
import subprocess
from pathlib import Path

from core.process_utils import (
    get_top_processes,
    kill_process_by_name,
    restart_windows_service,
)
from core.process_utils import (
    kill_process_by_pid as kill_process_pid,
)
from system.constants import LOG, PROTECTED_PROCESSES


class ProcessManagerMixin:
    """Mixin for process inspection, process termination, service management, and hosts mapping."""

    @staticmethod
    def top_processes():
        return get_top_processes()

    @staticmethod
    def kill_process(process_name):
        return kill_process_by_name(
            process_name,
            PROTECTED_PROCESSES,
            allow_desktop_agent_alias=True,
        )

    @staticmethod
    def kill_process_by_pid(pid):
        return kill_process_pid(pid, PROTECTED_PROCESSES)

    def restart_service(self, service_key):
        return restart_windows_service(service_key, self.config.get("services"))

    @staticmethod
    def restart_desktop_agent():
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

    def _ensure_hosts_mapping(self):
        try:
            target_ip = os.getenv("API_HOSTS_IP", self.config.get("api_hosts_ip", "")).strip()
            if not target_ip:
                return
            try:
                target_ip = str(ipaddress.ip_address(target_ip))
            except ValueError:
                LOG.warning("Ignoring invalid API_HOSTS_IP value: %r", target_ip)
                return
            sys_root = os.environ.get("SystemRoot", r"C:\Windows")
            hosts_path = Path(sys_root) / "System32" / "drivers" / "etc" / "hosts"
            if not hosts_path.exists():
                return
            raw_bytes = hosts_path.read_bytes()
            target_domain = (
                os.getenv("API_HOSTS_DOMAIN")
                or self.config.get("api_hosts_domain")
                or os.getenv("MQTT_HOST")
                or self.config.get("mqtt", {}).get("host", "")
            ).strip()
            if not target_domain or target_domain == "mqtt.example.com" or any(ch.isspace() for ch in target_domain):
                return

            raw_lines = raw_bytes.splitlines()
            eol = b"\r\n" if b"\r\n" in raw_bytes else b"\n"
            target_domain_l = target_domain.lower()
            found = False
            updated = False
            for i, line_bytes in enumerate(raw_lines):
                line = line_bytes.decode("utf-8", errors="replace")
                raw_code, _has_comment, _comment_body = line.partition("#")
                code_part = raw_code.strip()
                if not code_part:
                    continue
                parts = code_part.split()
                if len(parts) < 2:
                    continue
                aliases = [alias.lower() for alias in parts[1:]]
                if target_domain_l in aliases:
                    found = True
                    if parts[0] != target_ip:
                        _raw_code_bytes, sep_bytes, raw_comment_bytes = line_bytes.partition(b"#")
                        if sep_bytes and raw_comment_bytes.strip():
                            comment_suffix_bytes = b" #" + raw_comment_bytes
                        else:
                            comment_suffix_bytes = b" # pc-control direct" if len(parts) == 2 else b""
                        if len(parts) == 2:
                            raw_lines[i] = f"{target_ip} {target_domain}".encode("utf-8") + comment_suffix_bytes
                        else:
                            remaining_aliases = [alias for alias in parts[1:] if alias.lower() != target_domain_l]
                            raw_lines[i] = f"{parts[0]} {' '.join(remaining_aliases)}".encode("utf-8") + comment_suffix_bytes
                            raw_lines.append(f"{target_ip} {target_domain} # pc-control direct".encode("utf-8"))
                        updated = True
                    break

            if not found:
                raw_lines.append(f"{target_ip} {target_domain} # pc-control direct".encode("utf-8"))
                updated = True

            if updated:
                out_bytes = eol.join(raw_lines) + (eol if raw_lines else b"")
                # Update existing hosts file in place to preserve Windows system DACLs/ACLs and non-UTF8 bytes.
                with open(hosts_path, "wb") as f:
                    f.write(out_bytes)
                    f.flush()
                    os.fsync(f.fileno())
                LOG.info("Updated hosts file: %s -> %s", target_domain, target_ip)
        except Exception as e:
            LOG.warning("Could not verify/update hosts file: %s", e)
