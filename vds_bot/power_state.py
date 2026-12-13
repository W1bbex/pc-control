#!/usr/bin/env python3
"""Power Flow State and Persistence Layer.

Provides:
- PowerFlowStage state enumeration.
- Atomic file-based state serialization to flow_state.json.
- TTL expiration checking and state validation.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from pathlib import Path
from typing import Any, Dict, Optional

LOG = logging.getLogger("pc-control-bot.power_state")

FLOW_STATE_PATH = Path(os.environ.get("FLOW_STATE_PATH", "/var/lib/pc-control-bot/flow_state.json"))
FLOW_TTL_SECONDS = 300  # 5 minutes


class PowerFlowStage:
    IDLE = "IDLE"
    POWERING_ON = "POWERING_ON"
    REBOOTING = "REBOOTING"
    UNLOCKING = "UNLOCKING"
    UNLOCK_FAILED = "UNLOCK_FAILED"
    WAITING_WORKSPACE_DECISION = "WAITING_WORKSPACE_DECISION"
    WORKSPACE_RUNNING = "WORKSPACE_RUNNING"


def coerce_optional_int_id(value: Any) -> Optional[int]:
    """Convert numeric ID (int or digit string) to int, rejecting booleans."""
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, str) and value.isdigit():
        return int(value)
    return None


def build_flow_snapshot(flow: Any) -> Dict[str, Any]:
    """Serialize PowerFlowManager state attributes into a JSON-safe snapshot dict."""
    target_ws_vpn = getattr(flow, "target_workspace_vpn", None)
    reboot_cmd_id = getattr(flow, "reboot_cmd_id", None)
    reboot_boot_id = getattr(flow, "reboot_initial_boot_id", None)
    return {
        "flow_id": str(flow.flow_id) if flow.flow_id else None,
        "chat_id": coerce_optional_int_id(flow.chat_id),
        "stage": str(flow.stage),
        "message_id": coerce_optional_int_id(flow.message_id),
        "created_at": float(flow.created_at) if isinstance(flow.created_at, (int, float)) else 0.0,
        "expires_at": float(flow.expires_at) if isinstance(flow.expires_at, (int, float)) else 0.0,
        "unlock_attempts": int(flow.unlock_attempts) if isinstance(flow.unlock_attempts, (int, float)) else 0,
        "active_workspace_id": str(flow.active_workspace_id) if flow.active_workspace_id else None,
        "auto_launch_workspace": bool(flow.auto_launch_workspace),
        "auto_launch_game": bool(flow.auto_launch_game),
        "target_game": str(flow.target_game) if flow.target_game else None,
        "target_game_vpn": str(flow.target_game_vpn) if flow.target_game_vpn else None,
        "target_workspace_vpn": str(target_ws_vpn) if target_ws_vpn else None,
        "reboot_with_unlock": bool(flow.reboot_with_unlock),
        "reboot_started_at": float(flow.reboot_started_at) if isinstance(flow.reboot_started_at, (int, float)) else 0.0,
        "reboot_offline_detected": bool(flow.reboot_offline_detected),
        "reboot_cmd_id": str(reboot_cmd_id) if reboot_cmd_id else None,
        "reboot_initial_boot_id": str(reboot_boot_id) if reboot_boot_id else None,
    }


def load_persisted_flow_state(path: Path = FLOW_STATE_PATH) -> Optional[Dict[str, Any]]:
    """Loads and returns persisted flow state if present, else None."""
    try:
        if not path.exists():
            return None
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        LOG.exception("Could not read flow state from %s", path)
        return None


def save_persisted_flow_state(data: Dict[str, Any], path: Path = FLOW_STATE_PATH) -> bool:
    """Atomically writes flow state dict to target path using PID/tid temp file."""
    temp = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_suffix(f".tmp.{os.getpid()}.{threading.get_ident()}")
        temp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        try:
            os.chmod(temp, 0o600)
        except Exception:
            pass
        os.replace(temp, path)
        return True
    except Exception:
        LOG.exception("Could not atomically save flow state to %s", path)
        if temp is not None:
            try:
                temp.unlink(missing_ok=True)
            except Exception:
                pass
        return False


def clear_persisted_flow_state(path: Path = FLOW_STATE_PATH) -> None:
    """Safely removes persisted flow state file if present."""
    try:
        if path.exists():
            path.unlink(missing_ok=True)
    except Exception:
        LOG.warning("Failed to delete flow state at %s", path)
