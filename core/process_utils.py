"""Shared process inspection utilities for Windows agents."""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import threading
import time
from collections.abc import Collection
from typing import Any

import psutil

LOG = logging.getLogger("pc-control.process_utils")

MAX_SHELL_STDOUT_CHARS = 8000
MAX_SHELL_STDERR_CHARS = 4000
MAX_SHELL_CAPTURE_BYTES = 256 * 1024


def _drain_pipe_bounded(pipe: Any, max_bytes: int) -> tuple[bytes, int]:
    """Read stream chunks keeping at most max_bytes in memory while draining excess."""
    if pipe is None:
        return b"", 0
    limit = max(0, int(max_bytes))
    kept = bytearray()
    dropped = 0
    try:
        while True:
            chunk = pipe.read(4096)
            if not chunk:
                break
            if isinstance(chunk, str):
                chunk = chunk.encode("utf-8", errors="replace")
            remaining = limit - len(kept)
            if remaining > 0:
                kept.extend(chunk[:remaining])
                if len(chunk) > remaining:
                    dropped += len(chunk) - remaining
            else:
                dropped += len(chunk)
    except (OSError, ValueError) as exc:
        LOG.debug("Pipe drain interrupted: %s", exc)
    return bytes(kept), dropped


def get_top_processes(limit: int = 10, sample_delay: float = 0.7) -> list[dict[str, Any]]:
    """Return top processes sorted by CPU percentage and memory usage."""
    tracked = {}
    for process in psutil.process_iter(["pid", "name"]):
        try:
            process.cpu_percent(None)
            tracked[process.pid] = process
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue

    time.sleep(max(0.0, float(sample_delay)))

    processes = []
    cpu_count = max(1, psutil.cpu_count() or 1)
    for pid, process in tracked.items():
        if pid == 0:
            continue
        try:
            cpu_percent = process.cpu_percent(None) / cpu_count
            try:
                mem = process.memory_info()
            except Exception:
                mem = None
            rss_bytes = getattr(mem, "rss", 0) if mem else 0
            name = process.info.get("name") if hasattr(process, "info") and process.info else None
            if not name:
                try:
                    name = process.name()
                except Exception:
                    name = "unknown"
            processes.append(
                {
                    "pid": pid,
                    "name": name or "unknown",
                    "cpu_percent": round(cpu_percent, 1),
                    "memory_mb": round(rss_bytes / 1_000_000, 1),
                }
            )
        except (psutil.NoSuchProcess, psutil.AccessDenied, AttributeError, TypeError):
            continue

    processes.sort(
        key=lambda item: (item["cpu_percent"], item["memory_mb"]),
        reverse=True,
    )
    return processes[:limit]


def _close_quietly(stream: Any) -> None:
    if stream is not None:
        try:
            stream.close()
        except OSError as exc:
            LOG.debug("Stream close failed: %s", exc)


def _terminate_timed_out_shell(proc: Any, t_out: threading.Thread, t_err: threading.Thread) -> None:
    pid = getattr(proc, "pid", None)
    if os.name == "nt" and type(pid) is int and pid > 0:
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=3,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except (OSError, subprocess.SubprocessError) as exc:
            LOG.debug("taskkill failed for pid %s: %s", proc.pid, exc)
    try:
        proc.kill()
    except OSError as exc:
        LOG.debug("Process kill failed after timeout: %s", exc)
    try:
        proc.wait(timeout=5)
    except (OSError, subprocess.SubprocessError) as exc:
        LOG.debug("Process wait failed after timeout kill: %s", exc)
    t_out.join(timeout=2.0)
    t_err.join(timeout=2.0)
    if not t_out.is_alive():
        _close_quietly(proc.stdout)
    if not t_err.is_alive():
        _close_quietly(proc.stderr)


def _cleanup_failed_shell(proc: Any) -> None:
    if proc is None:
        return
    try:
        proc.kill()
    except OSError as exc:
        LOG.debug("Process kill failed during error cleanup: %s", exc)
    try:
        proc.wait(timeout=1)
    except (OSError, subprocess.SubprocessError) as exc:
        LOG.debug("Process wait failed during error cleanup: %s", exc)
    _close_quietly(proc.stdout)
    _close_quietly(proc.stderr)


def _format_shell_output(text: str, dropped_bytes: int, *, max_chars: int, include_counts: bool) -> str:
    if len(text) > max_chars:
        if include_counts:
            clipped = len(text) - max_chars
            extra = f" + {dropped_bytes} Б" if dropped_bytes > 0 else ""
            return text[:max_chars] + f"\n... [обрезано {clipped} симв.{extra}]"
        return text[:max_chars] + "\n... [обрезано]"
    if dropped_bytes > 0:
        if include_counts:
            return text + f"\n... [обрезано +{dropped_bytes} Б]"
        return text + "\n... [обрезано]"
    return text


def run_shell_command(
    cmd_text: str,
    use_ps: bool = False,
    timeout_s: int = 60,
    cwd: str | None = None,
    max_capture_bytes: int = MAX_SHELL_CAPTURE_BYTES,
) -> tuple[int, str, str]:
    """Execute a CMD or PowerShell command headlessly with bounded output buffering."""
    if use_ps:
        exec_cmd: str | list[str] = [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-Command",
            f"[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; {cmd_text}",
        ]
    else:
        exec_cmd = f'cmd.exe /s /c "chcp 65001 >nul & {cmd_text}"'

    capture_limit = max(0, int(max_capture_bytes))
    proc = None
    out_result: list[tuple[bytes, int]] = [(b"", 0)]
    err_result: list[tuple[bytes, int]] = [(b"", 0)]

    def _reader(stream: Any, sink: list[tuple[bytes, int]]) -> None:
        sink[0] = _drain_pipe_bounded(stream, capture_limit)

    try:
        proc = subprocess.Popen(
            exec_cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            cwd=cwd,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        t_out = threading.Thread(target=_reader, args=(proc.stdout, out_result), daemon=True)
        t_err = threading.Thread(target=_reader, args=(proc.stderr, err_result), daemon=True)
        t_out.start()
        t_err.start()
        try:
            proc.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            _terminate_timed_out_shell(proc, t_out, t_err)
            return 124, "", f"Command timed out after {timeout_s}s"

        t_out.join(timeout=2.0)
        t_err.join(timeout=2.0)
        _close_quietly(proc.stdout)
        _close_quietly(proc.stderr)
        raw_out, dropped_out = out_result[0]
        raw_err, dropped_err = err_result[0]
        stdout = raw_out.decode("utf-8", errors="replace")
        stderr = raw_err.decode("utf-8", errors="replace")
        code = int(proc.returncode if proc.returncode is not None else 0)
    except Exception as e:
        _cleanup_failed_shell(proc)
        return -1, "", f"Execution error: {e}"

    stdout = _format_shell_output(stdout, dropped_out, max_chars=MAX_SHELL_STDOUT_CHARS, include_counts=True)
    stderr = _format_shell_output(stderr, dropped_err, max_chars=MAX_SHELL_STDERR_CHARS, include_counts=False)
    return code, stdout, stderr


def _kill_desktop_agent_processes() -> dict[str, Any]:
    killed = []
    self_pid = os.getpid()
    for process in psutil.process_iter(["pid", "name", "cmdline"]):
        try:
            pname = (process.info["name"] or "").lower()
            cmd = " ".join(process.info.get("cmdline") or [])
            if (
                pname in {"python.exe", "pythonw.exe"}
                and "agent.py" in cmd
                and "boot_agent.py" not in cmd
                and process.info["pid"] != self_pid
            ):
                process.terminate()
                killed.append(process.info["pid"])
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return {"name": "desktop_agent", "terminated_pids": killed}


def kill_process_by_name(
    process_name: str,
    protected_processes: Collection[str],
    allow_desktop_agent_alias: bool = False,
) -> dict[str, Any]:
    """Terminate matching Windows processes unless they belong to protected processes."""
    if not process_name:
        raise ValueError("Process name is required")
    normalized = str(process_name).lower().strip()
    if allow_desktop_agent_alias and normalized in {"desktop_agent", "agent.py"}:
        return _kill_desktop_agent_processes()

    if normalized in protected_processes:
        raise PermissionError("Protected Windows process")

    killed = []
    self_pid = os.getpid()
    for process in psutil.process_iter(["pid", "name"]):
        try:
            if process.info["pid"] == self_pid:
                continue
            if (process.info["name"] or "").lower() == normalized:
                process.terminate()
                killed.append(process.info["pid"])
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return {"name": process_name, "terminated_pids": killed}


def kill_process_by_pid(pid: int | str, protected_processes: Collection[str]) -> dict[str, Any]:
    """Terminate a single Windows process by PID unless it is self or protected."""
    process = psutil.Process(int(pid))
    name = (process.name() or "").lower()
    if process.pid == os.getpid() or name in protected_processes:
        raise PermissionError("Protected Windows process")
    original_name = process.name()
    process.terminate()
    return {"name": original_name, "terminated_pid": int(pid)}


def restart_windows_service(service_key: str, services_config: dict[str, str] | None) -> dict[str, str]:
    """Stop, wait for STOPPED state, and start a configured Windows service."""
    service_name = (services_config or {}).get(service_key)
    if not service_name:
        raise ValueError("Service is not configured")

    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    stop_res = subprocess.run(
        ["sc.exe", "stop", service_name],
        capture_output=True,
        text=True,
        errors="replace",
        timeout=20,
        creationflags=creationflags,
    )
    if stop_res.returncode not in (0, 1062):
        raise RuntimeError(stop_res.stdout or stop_res.stderr or f"sc stop failed ({stop_res.returncode})")
    for _ in range(10):
        time.sleep(1)
        query = subprocess.run(
            ["sc.exe", "query", service_name],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=10,
            creationflags=creationflags,
        )
        if "STOPPED" in (query.stdout or ""):
            break
    completed = subprocess.run(
        ["sc.exe", "start", service_name],
        capture_output=True,
        text=True,
        errors="replace",
        timeout=20,
        creationflags=creationflags,
    )
    if completed.returncode != 0:
        raise RuntimeError(completed.stdout or completed.stderr)
    return {"service": service_key}


def shell_execute_runas(
    executable: str,
    params: str = "",
    cwd: str | None = None,
    show_cmd: int = 1,
) -> int:
    """Elevate an executable via ShellExecuteW 'runas' with correct 64-bit HINSTANCE handling."""
    if sys.platform != "win32":
        raise RuntimeError("ShellExecuteW elevation is supported on Windows only")
    import ctypes
    from ctypes import wintypes

    shell32 = ctypes.windll.shell32
    shell32.ShellExecuteW.argtypes = [
        wintypes.HWND,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        ctypes.c_int,
    ]
    shell32.ShellExecuteW.restype = wintypes.HINSTANCE
    ret = shell32.ShellExecuteW(
        None,
        "runas",
        str(executable),
        params,
        str(cwd) if cwd else None,
        show_cmd,
    )
    return int(ret or 0)


