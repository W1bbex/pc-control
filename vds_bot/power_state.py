#!/usr/bin/env python3
"""Power Flow State and Persistence Layer.

Provides:
- PowerFlowStage state enumeration.
- PowerFlowState typed dataclass with single-source dict serialization/validation.
- Atomic file-based state serialization to flow_state.json.
- Typed load results distinguishing missing, corrupt, and unreadable state files.
"""

from __future__ import annotations

import json
import logging
import math
import os
import threading
from dataclasses import dataclass, fields
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Dict, Literal, Optional, Tuple

LOG = logging.getLogger("pc-control-bot.power_state")

FLOW_STATE_PATH = Path(os.environ.get("FLOW_STATE_PATH", "/var/lib/pc-control-bot/flow_state.json"))
FLOW_TTL_SECONDS = 300  # 5 minutes


class PowerFlowStage(str, Enum):
    IDLE = "IDLE"
    POWERING_ON = "POWERING_ON"
    REBOOTING = "REBOOTING"
    UNLOCKING = "UNLOCKING"
    UNLOCK_FAILED = "UNLOCK_FAILED"
    WAITING_WORKSPACE_DECISION = "WAITING_WORKSPACE_DECISION"
    WORKSPACE_RUNNING = "WORKSPACE_RUNNING"

    def __str__(self) -> str:
        return self.value


def coerce_optional_int_id(value: Any) -> Optional[int]:
    """Convert numeric ID (int or ASCII digit string) to int, rejecting booleans."""
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, str) and value.isascii() and value.isdigit():
        return int(value)
    return None


def parse_flow_stage(value: Any) -> PowerFlowStage:
    """Validate and convert persisted stage into PowerFlowStage."""
    if isinstance(value, PowerFlowStage):
        return value
    if isinstance(value, str):
        try:
            return PowerFlowStage(value)
        except ValueError as exc:
            raise ValueError(f"Unknown PowerFlowStage: {value!r}") from exc
    raise ValueError(f"Invalid PowerFlowStage type: {type(value).__name__}")


def _parse_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    raise ValueError(f"Expected boolean, got {type(value).__name__}")


def _parse_float(value: Any) -> float:
    if value is None:
        return 0.0
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"Expected float, got {type(value).__name__}")
    parsed = float(value)
    if not math.isfinite(parsed):
        raise ValueError("Non-finite float value")
    return parsed


def _parse_int(value: Any) -> int:
    if value is None:
        return 0
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"Expected int, got {type(value).__name__}")
    return value


def _parse_optional_int_id(value: Any) -> Optional[int]:
    if value is None:
        return None
    parsed = coerce_optional_int_id(value)
    if parsed is None:
        raise ValueError(f"Invalid integer ID: {value!r}")
    return parsed


def _parse_optional_str(value: Any) -> Optional[str]:
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise ValueError(f"Expected string, got {type(value).__name__}")
    return value


def _serialize_stage(value: Any) -> str:
    return value.value if isinstance(value, PowerFlowStage) else str(value)


def _serialize_optional_str(value: Any) -> Optional[str]:
    return str(value) if value else None


def _serialize_float(value: Any) -> float:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        parsed = float(value)
        if math.isfinite(parsed):
            return parsed
    return 0.0


def _serialize_int(value: Any) -> int:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return int(value)
    return 0


def _serialize_bool(value: Any) -> bool:
    return bool(value)


@dataclass(frozen=True)
class _PersistedFieldSpec:
    name: str
    default: Any
    parse: Callable[[Any], Any]
    serialize: Callable[[Any], Any]


_PERSISTED_FIELD_SPECS: Tuple[_PersistedFieldSpec, ...] = (
    _PersistedFieldSpec("flow_id", None, _parse_optional_str, _serialize_optional_str),
    _PersistedFieldSpec("chat_id", None, _parse_optional_int_id, coerce_optional_int_id),
    _PersistedFieldSpec("stage", PowerFlowStage.IDLE, parse_flow_stage, _serialize_stage),
    _PersistedFieldSpec("message_id", None, _parse_optional_int_id, coerce_optional_int_id),
    _PersistedFieldSpec("created_at", 0.0, _parse_float, _serialize_float),
    _PersistedFieldSpec("expires_at", 0.0, _parse_float, _serialize_float),
    _PersistedFieldSpec("unlock_attempts", 0, _parse_int, _serialize_int),
    _PersistedFieldSpec("active_workspace_id", None, _parse_optional_str, _serialize_optional_str),
    _PersistedFieldSpec("workspace_card_msg_id", None, _parse_optional_int_id, coerce_optional_int_id),
    _PersistedFieldSpec("workspace_cancelled", False, _parse_bool, _serialize_bool),
    _PersistedFieldSpec("auto_launch_workspace", False, _parse_bool, _serialize_bool),
    _PersistedFieldSpec("auto_launch_game", False, _parse_bool, _serialize_bool),
    _PersistedFieldSpec("target_game", None, _parse_optional_str, _serialize_optional_str),
    _PersistedFieldSpec("target_game_vpn", None, _parse_optional_str, _serialize_optional_str),
    _PersistedFieldSpec("target_workspace_vpn", None, _parse_optional_str, _serialize_optional_str),
    _PersistedFieldSpec("reboot_with_unlock", False, _parse_bool, _serialize_bool),
    _PersistedFieldSpec("reboot_started_at", 0.0, _parse_float, _serialize_float),
    _PersistedFieldSpec("reboot_offline_detected", False, _parse_bool, _serialize_bool),
    _PersistedFieldSpec("reboot_cmd_id", None, _parse_optional_str, _serialize_optional_str),
    _PersistedFieldSpec("reboot_initial_boot_id", None, _parse_optional_str, _serialize_optional_str),
)

PERSISTED_FLOW_FIELD_NAMES = tuple(spec.name for spec in _PERSISTED_FIELD_SPECS)


@dataclass(frozen=True)
class OperationToken:
    """Immutable generation-pinned identity for an active power or workspace operation."""

    flow_id: Optional[str]
    generation: int
    workspace_id: Optional[str] = None


@dataclass(frozen=True)
class FlowStateLoadResult:
    """Typed outcome for reading and validating persisted flow state."""

    status: Literal["ok", "missing", "corrupt", "read_error"]
    data: Optional[Dict[str, Any]] = None
    error: Optional[str] = None


@dataclass
class PowerFlowState:
    """Typed runtime state for PowerFlowManager flows."""

    flow_id: Optional[str] = None
    chat_id: Optional[int] = None
    stage: str = PowerFlowStage.IDLE
    message_id: Optional[int] = None
    created_at: float = 0.0
    expires_at: float = 0.0
    unlock_attempts: int = 0
    pending_unlock_command_id: Optional[str] = None
    pending_unlock_sent_at: float = 0.0
    active_workspace_id: Optional[str] = None
    workspace_card_msg_id: Optional[int] = None
    workspace_cancelled: bool = False
    auto_launch_workspace: bool = False
    auto_launch_game: bool = False
    target_game: Optional[str] = None
    target_game_vpn: Optional[str] = None
    target_workspace_vpn: Optional[str] = None
    reboot_with_unlock: bool = False
    reboot_started_at: float = 0.0
    reboot_offline_detected: bool = False
    reboot_cmd_id: Optional[str] = None
    reboot_initial_boot_id: Optional[str] = None
    last_card_update_at: float = 0.0
    win_online_at: Optional[float] = None
    logon_ready_at: Optional[float] = None
    unlocked_at: Optional[float] = None
    selecting_mode: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return build_flow_snapshot(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> PowerFlowState:
        if not isinstance(data, dict):
            raise ValueError(f"Expected dict for PowerFlowState, got {type(data).__name__}")
        kwargs: Dict[str, Any] = {}
        for spec in _PERSISTED_FIELD_SPECS:
            if spec.name not in data:
                kwargs[spec.name] = spec.default
                continue
            try:
                kwargs[spec.name] = spec.parse(data[spec.name])
            except ValueError as exc:
                raise ValueError(f"Invalid field {spec.name!r}: {exc}") from exc
        return cls(**kwargs)


FLOW_STATE_FIELD_NAMES = tuple(f.name for f in fields(PowerFlowState))


def build_flow_snapshot(flow: Any) -> Dict[str, Any]:
    """Serialize PowerFlowManager state attributes into a JSON-safe snapshot dict."""
    return {
        spec.name: spec.serialize(getattr(flow, spec.name, spec.default))
        for spec in _PERSISTED_FIELD_SPECS
    }


def load_persisted_flow_state_result(path: Path = FLOW_STATE_PATH) -> FlowStateLoadResult:
    """Load persisted flow state with explicit distinction between missing, corrupt, and I/O failures."""
    try:
        if not path.exists():
            return FlowStateLoadResult(status="missing")
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return FlowStateLoadResult(status="missing")
    except OSError as exc:
        LOG.exception("Could not read flow state from %s", path)
        return FlowStateLoadResult(status="read_error", error=str(exc))

    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        LOG.exception("Corrupt JSON in flow state at %s", path)
        return FlowStateLoadResult(status="corrupt", error=str(exc))

    if not isinstance(parsed, dict):
        msg = f"Expected JSON object in flow state, got {type(parsed).__name__}"
        LOG.warning("%s (%s)", msg, path)
        return FlowStateLoadResult(status="corrupt", error=msg)

    return FlowStateLoadResult(status="ok", data=parsed)


def load_persisted_flow_state(path: Path = FLOW_STATE_PATH) -> Optional[Dict[str, Any]]:
    """Load and validate persisted flow state dict if present and valid, else None."""
    result = load_persisted_flow_state_result(path)
    return result.data if result.status == "ok" else None


def save_persisted_flow_state(data: Dict[str, Any], path: Path = FLOW_STATE_PATH) -> bool:
    """Atomically write flow state dict to target path using PID/tid temp file."""
    temp = None
    try:
        if path.parent:
            path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_name(f"{path.name}.tmp.{os.getpid()}.{threading.get_ident()}")
        temp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        try:
            os.chmod(temp, 0o600)
        except OSError as exc:
            LOG.debug("Could not chmod temp flow state %s: %s", temp, exc)
        os.replace(temp, path)
        return True
    except (OSError, TypeError, ValueError):
        LOG.exception("Could not atomically save flow state to %s", path)
        if temp is not None:
            try:
                temp.unlink(missing_ok=True)
            except OSError as exc:
                LOG.debug("Could not remove temp flow state %s: %s", temp, exc)
        return False


def clear_persisted_flow_state(path: Path = FLOW_STATE_PATH) -> None:
    """Safely remove persisted flow state file if present."""
    try:
        if path.exists():
            path.unlink(missing_ok=True)
    except OSError:
        LOG.warning("Failed to delete flow state at %s", path)


@dataclass(frozen=True)
class StartupRecoveryPlan:
    """Pure decision describing how a persisted PowerFlowState should recover on startup."""

    action: Literal["apply", "reset_expired", "reset_workspace_lost", "pause_unlock_failed"]
    notify_unlock_interrupted: bool = False


def plan_startup_recovery(state: PowerFlowState, now: float) -> StartupRecoveryPlan:
    """Determine startup recovery action for a validated persisted PowerFlowState."""
    if now > state.expires_at:
        return StartupRecoveryPlan(action="reset_expired")
    if state.stage == PowerFlowStage.WORKSPACE_RUNNING:
        return StartupRecoveryPlan(action="reset_workspace_lost")
    if state.stage == PowerFlowStage.UNLOCKING:
        return StartupRecoveryPlan(
            action="pause_unlock_failed",
            notify_unlock_interrupted=bool(state.chat_id and state.message_id),
        )
    return StartupRecoveryPlan(action="apply")
