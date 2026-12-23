"""Controlled, user-triggered comparison of Windows application launch methods."""

from __future__ import annotations

import logging
import os
import subprocess
import threading
import time
from typing import Any

import psutil

from core.runtime_config import get_env, sanitized_child_env

LOG = logging.getLogger("pc-control-agent")
_launch_lock = threading.Lock()
_PACKAGE_APP_ID = "OpenAI.Codex_2p2nqsd0c76g0!App"


def _codex_processes() -> list[int]:
    return [p.info["pid"] for p in psutil.process_iter(["pid", "name"])
            if (p.info.get("name") or "").lower() == "chatgpt.exe"]


def _wait_codex_window(variant: str, process: Any, has_visible_window: Any, timeout: float, cancel_event: Any) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    seen, last_window, visible_since = False, None, None
    while time.monotonic() < deadline:
        if cancel_event is not None and cancel_event.is_set():
            return {"codex_diagnostic": True, "variant": variant, "state": "cancelled"}
        pids = _codex_processes()
        seen = seen or bool(pids)
        window = has_visible_window(["chatgpt.exe"]) if pids else None
        if window:
            if window != last_window:
                visible_since = time.monotonic()
            elif visible_since is not None and time.monotonic() - visible_since >= 2:
                LOG.info("Codex diagnostic variant %s: visible window, pids=%s", variant, pids)
                return {"codex_diagnostic": True, "variant": variant, "state": "window_visible", "pids": pids}
        else:
            visible_since = None
        last_window = window
        time.sleep(0.5)
    pids = _codex_processes()
    exit_code = process.poll()
    state = "process_without_window" if pids else "process_exited" if seen else "not_started"
    LOG.warning("Codex diagnostic variant %s: %s, launcher exit=%s", variant, state, exit_code)
    return {"codex_diagnostic": True, "variant": variant, "state": state, "exit_code": exit_code}


def diagnose_codex_launch(
    variant: Any, alias: Any, has_visible_window: Any, timeout: float = 15,
    allow_existing: bool = False, cancel_event: Any = None,
) -> dict[str, Any]:
    variant = str(variant)
    if variant not in {"1", "2", "3"}:
        raise ValueError("Unknown Codex launch variant")
    if not _launch_lock.acquire(blocking=False):
        return {"codex_diagnostic": True, "variant": variant, "state": "busy"}
    try:
        existing = _codex_processes()
        if existing:
            if not allow_existing:
                return {"codex_diagnostic": True, "variant": variant, "state": "already_running"}
            if has_visible_window(["chatgpt.exe"]):
                return {"codex_diagnostic": True, "variant": variant, "state": "window_visible", "pids": existing}
        if cancel_event is not None and cancel_event.is_set():
            return {"codex_diagnostic": True, "variant": variant, "state": "cancelled"}
        alias = os.path.expandvars(alias) if alias else ""
        if variant in {"1", "2"} and not os.path.isfile(alias):
            raise FileNotFoundError("Codex application alias is unavailable")
        explorer = os.path.join(get_env("WINDIR", ""), "explorer.exe")
        commands = {"1": [alias], "2": [explorer, alias], "3": [explorer, "shell:AppsFolder\\" + _PACKAGE_APP_ID]}
        LOG.info("Starting Codex diagnostic variant %s", variant)
        process = subprocess.Popen(
            commands[variant],
            cwd=(os.path.dirname(alias) or None) if variant == "1" else None,
            env=sanitized_child_env(),
            creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP,
        )
        return _wait_codex_window(variant, process, has_visible_window, timeout, cancel_event)
    finally:
        _launch_lock.release()
