"""Network probes, process/interface checks, and INCY preference/DB helpers."""

from __future__ import annotations

import json
import logging
import os
import socket
import sqlite3
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

import psutil

from core.atomic_files import write_json_atomic

LOG = logging.getLogger("pc-control-agent")


def stop_incy_processes() -> bool:
    """Terminate running incy.exe processes, escalating to kill if needed."""
    try:
        incy_procs = [
            p for p in psutil.process_iter(["name", "pid"])
            if (p.info["name"] or "").lower() == "incy.exe"
        ]
    except Exception as e:
        LOG.warning("Failed to enumerate INCY processes: %s", e)
        return False
    if not incy_procs:
        return True

    for p in incy_procs:
        try:
            p.terminate()
        except psutil.NoSuchProcess:
            pass
        except Exception as e:
            LOG.warning("Failed terminating INCY process pid=%s: %s", getattr(p, "pid", "?"), e)

    try:
        _gone, alive = psutil.wait_procs(incy_procs, timeout=3.0)
    except Exception as e:
        LOG.warning("Failed waiting for INCY termination: %s", e)
        return False

    if alive:
        LOG.warning("INCY processes still running after terminate (%d); escalating to kill", len(alive))
        for p in alive:
            try:
                p.kill()
            except psutil.NoSuchProcess:
                pass
            except Exception as e:
                LOG.warning("Failed killing INCY process pid=%s: %s", getattr(p, "pid", "?"), e)
        try:
            _gone2, alive = psutil.wait_procs(alive, timeout=2.0)
        except Exception as e:
            LOG.warning("Failed waiting for INCY kill: %s", e)
            return False

    if alive:
        pids = [getattr(p, "pid", "?") for p in alive]
        LOG.error("INCY processes did not terminate (PIDs: %s); aborting preferences update", pids)
        return False
    return True


def load_incy_preferences(pref_path: Path) -> dict:
    """Load INCY preferences.json, raising ValueError if corrupt or non-dict."""
    if not pref_path.exists():
        return {}
    try:
        with open(pref_path, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    except Exception as e:
        raise ValueError(f"Corrupted INCY preferences at {pref_path}: {e}") from e
    if not isinstance(data, dict):
        raise ValueError(f"Invalid INCY preferences structure at {pref_path}")
    return data


def write_incy_preferences_atomic(pref_path: Path, prefs: dict) -> None:
    """Persist INCY preferences.json atomically."""
    write_json_atomic(pref_path, prefs, indent=2)


def run_network_probe(timeout: float = 2.0) -> bool:
    """Check general outbound connectivity via TCP DNS ports or HTTP 204 probe."""
    probe_targets = (
        ("1.1.1.1", 53),
        ("8.8.8.8", 53),
        ("77.88.88.8", 53),
    )
    for host, port in probe_targets:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.settimeout(min(1.5, timeout))
                s.connect((host, port))
                return True
        except OSError as exc:
            LOG.debug("TCP probe to %s:%s failed: %s", host, port, exc)
    try:
        req = urllib.request.Request(
            "http://www.google.com/generate_204",
            headers={"User-Agent": "PCControlAgent/2.0"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.getcode() in (200, 204):
                return True
    except Exception as exc:
        LOG.debug("HTTP probe failed: %s", exc)
    return False


def probe_google_https(timeout: float = 3.5) -> bool:
    """Verify TLS/HTTPS reachability to Google endpoints required by Antigravity IDE."""
    probe_urls = (
        "https://www.google.com/generate_204",
        "https://oauth2.googleapis.com",
    )
    for url in probe_urls:
        try:
            req = urllib.request.Request(
                url,
                headers={"User-Agent": "PCControlAgent/2.0"},
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                if resp.getcode() in (200, 204):
                    return True
        except urllib.error.HTTPError as e:
            if e.code in (200, 204, 400, 401, 403, 404):
                return True
        except Exception as exc:
            LOG.debug("Google HTTPS probe to %s failed: %s", url, exc)
    return False


def _has_active_vpn_interface(iface_substrings: tuple[str, ...]) -> bool:
    addrs = psutil.net_if_addrs()
    stats = psutil.net_if_stats()
    for iface, if_addrs in addrs.items():
        if any(k in iface.lower() for k in iface_substrings):
            if_stat = stats.get(iface)
            if if_stat and not if_stat.isup:
                continue
            if any(
                a.family == socket.AF_INET
                and a.address
                and not a.address.startswith("169.254")
                for a in if_addrs
            ):
                return True
    return False


def check_happ_vpn_active(probe_fn: Callable[..., bool] = run_network_probe) -> bool:
    """Verify Happ VPN process, tunnel interface, and outbound network probe."""
    try:
        has_proc = any(
            (p.info["name"] or "").lower() in ("happ.exe", "flyfrogllc.happ.exe")
            for p in psutil.process_iter(["name"])
        )
        if not has_proc or not _has_active_vpn_interface(("happ",)):
            return False
        return probe_fn(timeout=2.5)
    except Exception as e:
        LOG.warning("Error checking Happ VPN active status: %s", e)
        return False


def check_incy_vpn_active(probe_fn: Callable[..., bool] = run_network_probe) -> bool:
    """Verify INCY VPN process, tunnel interface, and outbound network probe."""
    try:
        has_proc = any(
            (p.info["name"] or "").lower() == "incy.exe"
            for p in psutil.process_iter(["name"])
        )
        if not has_proc or not _has_active_vpn_interface(("wwan99", "wintun", "incy")):
            return False
        return probe_fn(timeout=2.5)
    except Exception as e:
        LOG.warning("Error checking INCY VPN active status: %s", e)
        return False


def get_incy_servers() -> list[dict]:
    """Read non-Russian servers from %LOCALAPPDATA%\\incy\\incy.db sorted by latency."""
    db_path = Path(os.path.expandvars(r"%LOCALAPPDATA%\incy\incy.db"))
    if not db_path.exists():
        return []
    conn = None
    try:
        conn = sqlite3.connect(str(db_path))
        cur = conn.cursor()
        cur.execute("SELECT id, name, latency FROM servers WHERE name NOT LIKE '%Россия%'")
        rows = cur.fetchall()
        servers: list[dict[str, Any]] = [
            {
                "id": str(s_id),
                "name": str(s_name),
                "latency": int(s_lat) if s_lat is not None and s_lat >= 0 else 9999,
            }
            for s_id, s_name, s_lat in rows
        ]
        servers.sort(key=lambda s: s["latency"])
        return servers
    except Exception as e:
        LOG.warning("Failed to query INCY servers from db: %s", e)
        return []
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception as exc:
                LOG.debug("Error closing SQLite connection: %s", exc)


def select_target_incy_server(servers: list[dict], current_id: str | None, target_server_id: str | None) -> dict:
    """Pick the requested server ID or rotate to the next server in latency order."""
    if target_server_id:
        for server in servers:
            if str(server["id"]) == str(target_server_id):
                return server
    current_idx = -1
    for idx, server in enumerate(servers):
        if str(server["id"]) == str(current_id):
            current_idx = idx
            break
    return servers[(current_idx + 1) % len(servers)]
