#!/usr/bin/env python3
"""Runtime state defaults, menu view mapping, and atomic state.json persistence."""

from __future__ import annotations

import json
import logging
import math
import os
import threading
from pathlib import Path
from typing import Any, Optional

from .workspace_runner import WORKSPACE_STEPS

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


def resolve_menu_view(data: str) -> Optional[str]:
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

    app.pending_screenshots = {}
    app.pending_telemetry_cmd_ids = {}
    app.pending_telemetry_views = {}
    app.pending_antigravity_cmd_ids = {}
    app.pending_cmd_timestamps = {}
    app.pending_cmd_deadlines = {}
    app.pending_force_off = {}
    app.latest_antigravity_data = None
    app.antigravity_id_hashes = {}

    app.awaiting_shutdown_time_chat_id = None
    app.shutdown_candidate_ts = None
    app.scheduled_shutdown_ts = None
    app._scheduled_shutdown_seq = 0
    app.pending_shutdown_cmd_id = None
    app.pending_shutdown_started_at = None
    app.shutdown_acknowledged = False
    app.shutdown_offline_detected_at = None
    app.last_schedule_attempt_at = 0.0

    app.active_workspace_cmd_id = None
    app.pending_minimize_cmd_id = None
    app.workspace_card_msg_id = None
    app.app_statuses = {}
    app.active_stealth_card = None
    app.last_stealth_exit_ts = 0.0

    app.active_player_message_id = None
    app.active_player_chat_id = None
    app.last_player_edit_time = 0.0
    app.player_edit_lock = threading.Lock()
    app.latest_media_state = {}
    app.pending_activity_chat_id = None
    app.pending_activity_msg_id = None
    app.pending_activity_requested_at = None
    app.pending_activity_req_id = None
    app.pending_activity_requests = {}

    app._chart_render_lock = threading.Lock()
    app._chart_render_slots = {}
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

    app.console_active_chat_id = None
    app.console_target = "desktop"
    app.console_shell = "powershell"
    app.pending_console_cmds = {}
    app.early_console_acks = {}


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
            app.scheduled_shutdown_ts = sched_val
    pending_shutdown = data.get("pending_shutdown")
    if isinstance(pending_shutdown, dict):
        app.pending_shutdown_cmd_id = pending_shutdown.get("id")
        app.pending_shutdown_started_at = pending_shutdown.get("started_at")
        app.shutdown_acknowledged = bool(pending_shutdown.get("acknowledged"))


def _restore_player_state(app: Any, data: dict[str, Any]) -> None:
    active_p = data.get("active_player")
    if isinstance(active_p, dict) and active_p.get("message_id"):
        app.active_player_message_id = active_p.get("message_id")
        app.active_player_chat_id = active_p.get("chat_id")
        app.active_player_business_connection_id = active_p.get("business_connection_id")
        app.active_player_is_photo = bool(active_p.get("is_photo", False))
        app.active_player_cover_url = active_p.get("cover_url")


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

        restorers = (
            ("telegram_offset", lambda: setattr(app, "offset", int(data.get("telegram_offset", 0) or 0))),
            ("physical_btn", lambda: _restore_physical_state(app, data)),
            ("shutdown", lambda: _restore_shutdown_state(app, data)),
            ("active_player", lambda: _restore_player_state(app, data)),
            ("active_main_menu_message_id", lambda: setattr(app, "active_main_menu_message_id", data.get("active_main_menu_message_id"))),
            ("current_menu_view", lambda: setattr(app, "current_menu_view", str(data.get("current_menu_view") or "main"))),
            ("chosen_vpn", lambda: setattr(app, "chosen_vpn", data.get("chosen_vpn") if data.get("chosen_vpn") in ("incy", "happ") else getattr(app, "chosen_vpn", "incy"))),
            ("console_target", lambda: setattr(app, "console_target", str(data.get("console_target") or "desktop"))),
            ("console_shell", lambda: setattr(app, "console_shell", str(data.get("console_shell") or "powershell"))),
            ("user_led_state", lambda: setattr(app, "user_led_state", str(data.get("user_led_state") or "on"))),
            ("user_led_color", lambda: setattr(app, "user_led_color", str(data.get("user_led_color") or "255,150,125"))),
            ("user_led_brightness", lambda: setattr(app, "user_led_brightness", int(data.get("user_led_brightness", 160)))),
            ("antigravity_id_hashes", lambda: _restore_ag_hashes(app, data)),
        )
        for field, fn in restorers:
            try:
                fn()
            except Exception as exc:
                LOG.warning("Ignoring corrupt state.json field %r: %s", field, exc)


def save_app_state(app: Any, state_path: Path, lock: threading.RLock) -> bool:
    with lock:
        temp = state_path.with_suffix(f".tmp.{os.getpid()}.{threading.get_ident()}")
        try:
            state_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            if os.name != "nt":
                os.chmod(state_path.parent, 0o700)
            phys_btn = getattr(app, "physical_btn", None)
            raw_hashes = getattr(app, "antigravity_id_hashes", None)
            data = {
                "telegram_offset": getattr(app, "offset", 0),
                "physical_password": getattr(phys_btn, "saved_password", None),
                "physical_unlock_pattern": getattr(phys_btn, "saved_unlock_pattern", "CC"),
                "last_physical_morse_success_at": getattr(phys_btn, "last_physical_morse_success_at", 0.0),
                "physical_morse_unlock_eligible": getattr(phys_btn, "physical_morse_unlock_eligible", False),
                "esp_locked": getattr(phys_btn, "esp_locked", False),
                "scheduled_shutdown_ts": getattr(app, "scheduled_shutdown_ts", None),
                "pending_shutdown": {
                    "id": getattr(app, "pending_shutdown_cmd_id", None),
                    "started_at": getattr(app, "pending_shutdown_started_at", None),
                    "acknowledged": getattr(app, "shutdown_acknowledged", False),
                } if getattr(app, "pending_shutdown_cmd_id", None) else None,
                "active_player": {
                    "message_id": getattr(app, "active_player_message_id", None),
                    "chat_id": getattr(app, "active_player_chat_id", None),
                    "business_connection_id": getattr(app, "active_player_business_connection_id", None),
                    "is_photo": getattr(app, "active_player_is_photo", False),
                    "cover_url": getattr(app, "active_player_cover_url", None),
                } if getattr(app, "active_player_message_id", None) else None,
                "active_main_menu_message_id": getattr(app, "active_main_menu_message_id", None),
                "current_menu_view": getattr(app, "current_menu_view", "main"),
                "chosen_vpn": getattr(app, "chosen_vpn", "incy"),
                "console_target": getattr(app, "console_target", "desktop"),
                "console_shell": getattr(app, "console_shell", "powershell"),
                "user_led_state": getattr(app, "user_led_state", "on"),
                "user_led_color": getattr(app, "user_led_color", "255,150,125"),
                "user_led_brightness": getattr(app, "user_led_brightness", 160),
                "antigravity_id_hashes": dict(raw_hashes) if isinstance(raw_hashes, dict) else {},
            }
            if temp.exists():
                temp.unlink(missing_ok=True)
            fd = os.open(str(temp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh, indent=2, allow_nan=False)
            os.chmod(temp, 0o600)
            os.replace(temp, state_path)
            return True
        except Exception:
            LOG.exception("Could not save state.json")
            try:
                temp.unlink(missing_ok=True)
            except OSError as exc:
                LOG.debug("Failed removing temp state file %s: %s", temp, exc)
            return False
