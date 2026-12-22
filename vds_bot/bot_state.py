#!/usr/bin/env python3
"""Runtime state defaults, menu view mapping, and atomic state.json persistence."""

from __future__ import annotations

import json
import logging
import math
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from core.atomic_files import write_json_atomic

from .card_ownership import CardOwnership, get_card_ownership
from .pending_activity import PendingActivityStore
from .workspace_steps import WORKSPACE_STEPS


@dataclass(slots=True)
class ShutdownState:
    """Runtime and persisted shutdown timer / confirmation state."""

    scheduled_ts: float | None = None
    candidate_ts: float | None = None
    seq: int = 0
    pending_cmd_id: str | None = None
    pending_started_at: float | None = None
    acknowledged: bool = False
    offline_detected_at: float | None = None
    last_schedule_attempt_at: float = 0.0
    awaiting_time_chat_id: int | None = None


@dataclass(slots=True)
class PlayerCardState:
    """Active Telegram media player card state and latest playback payload."""

    message_id: int | None = None
    chat_id: int | None = None
    business_connection_id: str | None = None
    is_photo: bool = False
    cover_url: str | None = None
    last_edit_time: float = 0.0
    edit_lock: threading.Lock = field(default_factory=threading.Lock)
    latest_media: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class ConsoleState:
    """Interactive remote console session state and pending/early ACKs."""

    active_chat_id: int | None = None
    target: str = "desktop"
    shell: str = "powershell"
    pending_cmds: dict[str, Any] = field(default_factory=dict)
    early_acks: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class PendingCommands:
    """In-flight non-console MQTT request maps and deadline metadata."""

    screenshots: dict[str, Any] = field(default_factory=dict)
    telemetry_cmd_ids: dict[str, Any] = field(default_factory=dict)
    telemetry_views: dict[str, Any] = field(default_factory=dict)
    antigravity_cmd_ids: dict[str, Any] = field(default_factory=dict)
    timestamps: dict[str, float] = field(default_factory=dict)
    deadlines: dict[str, float] = field(default_factory=dict)
    force_off: dict[str, Any] = field(default_factory=dict)

LOG = logging.getLogger("pc-control-bot.state")

_SENSITIVE_CALLBACK_PREFIXES = (
    "physical_record_save:",
    "physical_add:",
    "physical_unlock_add:",
)

_EXACT_MENU_VIEWS = {
    "menu": "main",
    "main": "main",
    "flow_unlock_no": "main",
    "console_close": "main",
    "apps_menu": "apps_menu",
    "power_menu": "power_menu",
    "shutdown_menu": "shutdown_menu",
    "shutdown_pc": "shutdown_menu",
    "reboot_menu": "reboot_menu",
    "stealth_menu": "stealth_menu",
    "sound_menu": "sound_menu",
    "settings_menu": "settings_menu",
    "monitoring_menu": "monitoring_menu",
    "menu_activity": "activity_menu",
    "history_menu": "history_menu",
    "led_menu": "led_menu",
    "led_palette": "led_menu",
    "console_open": "console",
    "console": "console",
    "antigravity_menu": "antigravity_menu",
    "ag_refresh": "antigravity_menu",
    "game_start_direct": "game_menu",
    "flow_unlock_and_game": "game_menu",
    "workspace_start_direct": "workspace_menu",
    "flow_unlock_and_workspace": "workspace_menu",
    "physical_button": "physical_menu",
    "physical_test": "physical_menu",
    "physical_record_begin": "physical_menu",
    "player": "player_menu",
    "player_refresh": "player_menu",
}

_PREFIX_MENU_VIEWS = (
    ("shutdown_after:", "shutdown_menu"),
    ("shutdown_schedule", "shutdown_menu"),
    ("volume:", "sound_menu"),
    ("history_period:", "history_menu"),
    ("history:", "history_menu"),
    ("led_", "led_menu"),
    ("console_", "console"),
    ("ag_", "antigravity_menu"),
    ("flow_game", "game_menu"),
    ("direct_game", "game_menu"),
    ("workspace_vpn:", "workspace_menu"),
    ("physical_", "physical_menu"),
)


def sanitize_callback_for_log(data: str) -> str:
    """Redact button pattern payloads before writing callback_data to logs."""
    for prefix in _SENSITIVE_CALLBACK_PREFIXES:
        if data.startswith(prefix):
            return f"{prefix}<redacted>"
    return data


def resolve_menu_view(data: str) -> str | None:
    """Resolve whether callback_data navigates to a named menu view, else None."""
    if not isinstance(data, str):
        return None
    if data in ("ag_heal", "ag_fix"):
        return None
    view = _EXACT_MENU_VIEWS.get(data)
    if view is not None:
        return view
    for prefix, prefix_view in _PREFIX_MENU_VIEWS:
        if data.startswith(prefix):
            return prefix_view
    return None


def get_app_state_lock(app: Any) -> threading.RLock:
    """Return the app's state_lock, creating a reusable fallback lock if omitted in mocks."""
    lock = getattr(app, "state_lock", None)
    if lock is None:
        lock = getattr(app, "_fallback_state_lock", None)
        if lock is None:
            lock = threading.RLock()
            app._fallback_state_lock = lock
    return lock


def init_app_runtime_state(app: Any) -> None:
    """Initialize all runtime fields on PcControlBotApp with safe typed defaults."""
    app.state_lock = threading.RLock()
    app.offset = 0
    app.running = True
    app.workspace_cancel_event = threading.Event()
    app.happ_ready_event = threading.Event()
    app.vpn_ready_event = app.happ_ready_event
    app.chosen_vpn = "incy"
    app.current_workspace_steps = WORKSPACE_STEPS
    app.workspace_executed_event = threading.Event()
    app.minimize_ack_event = threading.Event()
    app.workspace_execution_result = None
    app.workspace_execution_data = {}
    app.minimize_ack_result = None

    app.pending = PendingCommands()
    app.latest_antigravity_data = None
    app.antigravity_id_hashes = {}

    app.shutdown = ShutdownState()

    app.active_workspace_cmd_id = None
    app.pending_minimize_cmd_id = None
    app.workspace_card_msg_id = None
    app.app_statuses = {}
    app.active_stealth_card = None
    app.last_stealth_exit_ts = 0.0

    app.player_state = PlayerCardState()
    app.pending_activity_store = PendingActivityStore()

    app._chart_render_lock = threading.Lock()
    app._chart_render_slots = {}
    app.card_ownership = CardOwnership()
    app.pending_card_leases = {}
    app.active_main_menu_message_id = None
    app.current_menu_view = "main"
    app._menu_nav_gen = 0
    app.last_dashboard_auto_refresh = 0.0
    app._dashboard_refresh_in_flight = False
    app.last_esp_status = None
    app.last_auto_led_state = None
    app._auto_led_seq = 0
    app.user_led_state = "on"
    app.user_led_color = "255,150,125"
    app.user_led_brightness = 160

    app.console_state = ConsoleState()


def _restore_physical_state(app: Any, data: dict[str, Any]) -> None:
    pwd = data.get("physical_password")
    if pwd:
        app.physical_btn.set_saved_password(pwd)
    unlock_pat = data.get("physical_unlock_pattern")
    if unlock_pat:
        app.physical_btn.saved_unlock_pattern = unlock_pat
    app.physical_btn.last_physical_morse_success_at = data.get("last_physical_morse_success_at")
    app.physical_btn.physical_morse_unlock_eligible = bool(data.get("physical_morse_unlock_eligible", False))
    app.physical_btn.esp_locked = bool(data.get("esp_locked", False))


def _restore_shutdown_state(app: Any, data: dict[str, Any]) -> None:
    scheduled = data.get("scheduled_shutdown_ts")
    if scheduled is not None and not isinstance(scheduled, bool):
        sched_val = float(scheduled)
        if math.isfinite(sched_val) and 0 < sched_val <= 4_102_444_800:
            app.shutdown.scheduled_ts = sched_val
    pending_shutdown = data.get("pending_shutdown")
    if isinstance(pending_shutdown, dict):
        app.shutdown.pending_cmd_id = pending_shutdown.get("id")
        app.shutdown.pending_started_at = pending_shutdown.get("started_at")
        app.shutdown.acknowledged = bool(pending_shutdown.get("acknowledged"))


def _restore_player_state(app: Any, data: dict[str, Any]) -> None:
    active_p = data.get("active_player")
    if isinstance(active_p, dict) and active_p.get("message_id"):
        app.player_state.message_id = active_p.get("message_id")
        app.player_state.chat_id = active_p.get("chat_id")
        app.player_state.business_connection_id = active_p.get("business_connection_id")
        app.player_state.is_photo = bool(active_p.get("is_photo", False))
        app.player_state.cover_url = active_p.get("cover_url")


def _restore_ag_hashes(app: Any, data: dict[str, Any]) -> None:
    raw_hashes = data.get("antigravity_id_hashes")
    if isinstance(raw_hashes, dict):
        app.antigravity_id_hashes = {
            str(k): str(v)
            for k, v in list(raw_hashes.items())[-200:]
            if isinstance(k, str) and isinstance(v, str)
        }


def load_app_state(app: Any, state_path: Path, lock: threading.RLock) -> None:
    with lock:
        try:
            if not state_path.exists():
                return
            data = json.loads(state_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return
        except Exception:
            LOG.exception("Could not load state.json")
            return

        restorers: tuple[tuple[str, Callable[[], Any]], ...] = (
            ("telegram_offset", lambda: setattr(app, "offset", int(data.get("telegram_offset", 0) or 0))),
            ("physical_btn", lambda: _restore_physical_state(app, data)),
            ("shutdown", lambda: _restore_shutdown_state(app, data)),
            ("active_player", lambda: _restore_player_state(app, data)),
            ("active_main_menu_message_id", lambda: setattr(app, "active_main_menu_message_id", data.get("active_main_menu_message_id"))),
            ("current_menu_view", lambda: setattr(app, "current_menu_view", str(data.get("current_menu_view") or "main"))),
            ("chosen_vpn", lambda: setattr(app, "chosen_vpn", data.get("chosen_vpn") if data.get("chosen_vpn") in ("incy", "happ") else getattr(app, "chosen_vpn", "incy"))),
            ("console_target", lambda: setattr(app.console_state, "target", str(data.get("console_target") or "desktop"))),
            ("console_shell", lambda: setattr(app.console_state, "shell", str(data.get("console_shell") or "powershell"))),
            ("user_led_state", lambda: setattr(app, "user_led_state", str(data.get("user_led_state") or "on"))),
            ("user_led_color", lambda: setattr(app, "user_led_color", str(data.get("user_led_color") or "255,150,125"))),
            ("user_led_brightness", lambda: setattr(app, "user_led_brightness", int(data.get("user_led_brightness", 160)))),
            ("antigravity_id_hashes", lambda: _restore_ag_hashes(app, data)),
        )
        for field_name, fn in restorers:
            try:
                fn()
            except Exception as exc:
                LOG.warning("Ignoring corrupt state.json field %r: %s", field_name, exc)
        ownership = get_card_ownership(app)
        ownership.view = str(app.current_menu_view or "main")
        raw_mid = getattr(app, "active_main_menu_message_id", None)
        ownership.message_id = raw_mid if (isinstance(raw_mid, int) and not isinstance(raw_mid, bool)) else None


def save_app_state(app: Any, state_path: Path, lock: threading.RLock) -> bool:
    with lock:
        try:
            phys_btn = getattr(app, "physical_btn", None)
            raw_hashes = getattr(app, "antigravity_id_hashes", None)
            shutdown = app.shutdown
            player_st = app.player_state
            console_st = app.console_state
            data = {
                "telegram_offset": getattr(app, "offset", 0),
                "physical_password": getattr(phys_btn, "saved_password", None),
                "physical_unlock_pattern": getattr(phys_btn, "saved_unlock_pattern", "CC"),
                "last_physical_morse_success_at": getattr(phys_btn, "last_physical_morse_success_at", 0.0),
                "physical_morse_unlock_eligible": getattr(phys_btn, "physical_morse_unlock_eligible", False),
                "esp_locked": getattr(phys_btn, "esp_locked", False),
                "scheduled_shutdown_ts": shutdown.scheduled_ts,
                "pending_shutdown": {
                    "id": shutdown.pending_cmd_id,
                    "started_at": shutdown.pending_started_at,
                    "acknowledged": shutdown.acknowledged,
                } if shutdown.pending_cmd_id else None,
                "active_player": {
                    "message_id": player_st.message_id,
                    "chat_id": player_st.chat_id,
                    "business_connection_id": player_st.business_connection_id,
                    "is_photo": player_st.is_photo,
                    "cover_url": player_st.cover_url,
                } if player_st.message_id else None,
                "active_main_menu_message_id": getattr(app, "active_main_menu_message_id", None),
                "current_menu_view": getattr(app, "current_menu_view", "main"),
                "chosen_vpn": getattr(app, "chosen_vpn", "incy"),
                "console_target": console_st.target,
                "console_shell": console_st.shell,
                "user_led_state": getattr(app, "user_led_state", "on"),
                "user_led_color": getattr(app, "user_led_color", "255,150,125"),
                "user_led_brightness": getattr(app, "user_led_brightness", 160),
                "antigravity_id_hashes": dict(raw_hashes) if isinstance(raw_hashes, dict) else {},
            }
            write_json_atomic(
                state_path,
                data,
                indent=2,
                mode=0o600,
                parent_mode=0o700,
            )
            return True
        except Exception:
            LOG.exception("Could not save state.json")
            return False
