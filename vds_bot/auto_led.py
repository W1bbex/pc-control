#!/usr/bin/env python3
"""Auto-LED Cooler Watchdog State and MQTT Synchronization."""

from __future__ import annotations

import logging
import threading
from typing import Any, Optional, Tuple

from .bot_state import get_app_state_lock

LOG = logging.getLogger("pc-control-bot.auto_led")

_AUTO_LED_SEND_LOCK = threading.Lock()


def is_pc_online_for_auto_led(
    app: Any,
    sys_status: str,
    desk_status: str,
    session: str,
) -> Tuple[bool, Optional[float]]:
    """Single source of truth for whether the cooler Auto-LED should stay powered."""
    pc_online = (
        sys_status == "online"
        or desk_status == "online"
        or session in ("unlocked", "locked", "login_screen")
    )
    telem_age = None
    monitoring = getattr(app, "monitoring", None)
    if monitoring is not None and hasattr(monitoring, "telemetry_age"):
        telem_age = monitoring.telemetry_age()
        if isinstance(telem_age, (int, float)) and not isinstance(telem_age, bool) and telem_age > 45.0:
            if not (sys_status == "online" and session in ("login_screen", "locked")):
                pc_online = False
    return pc_online, telem_age


def _choose_led_command(desired_state: str, color: Any) -> Tuple[str, Any]:
    if desired_state == "off":
        return "LED_OFF", None
    if color:
        return "LED_COLOR", color
    return "LED_ON", None


def _prepare_led_transition(
    app: Any,
    pc_online: bool,
    esp_just_reconnected: bool,
    force_off: bool,
) -> Optional[Tuple[int, str, str, Any]]:
    with get_app_state_lock(app):
        user_led_pref = getattr(app, "user_led_state", "on")
        color = getattr(app, "user_led_color", None)
        current_state = getattr(app, "last_auto_led_state", None)
        desired_state = "off" if (force_off or user_led_pref == "off" or not pc_online) else "on"

        if not esp_just_reconnected and not force_off and current_state == desired_state:
            return None

        epoch = getattr(app, "_auto_led_seq", 0) + 1
        app._auto_led_seq = epoch
        action, value = _choose_led_command(desired_state, color)
        return epoch, desired_state, action, value


def sync_auto_led(
    app: Any,
    pc_online: bool,
    esp_just_reconnected: bool = False,
    force_off: bool = False,
    source: str = "Auto-LED",
    detail: str = "",
) -> None:
    """Compute target Auto-LED state and publish MQTT command sequentially under _AUTO_LED_SEND_LOCK."""
    mqtt_gw = getattr(app, "mqtt", None)
    if not mqtt_gw or not hasattr(mqtt_gw, "publish_esp_action"):
        return

    with _AUTO_LED_SEND_LOCK:
        transition = _prepare_led_transition(app, pc_online, esp_just_reconnected, force_off)
        if transition is None:
            return
        epoch, desired_state, action, value = transition

        published = (
            mqtt_gw.publish_esp_action("LED_COLOR", value=value)
            if action == "LED_COLOR"
            else mqtt_gw.publish_esp_action(action)
        )
        if not published:
            return

        with get_app_state_lock(app):
            if getattr(app, "_auto_led_seq", epoch) == epoch:
                app.last_auto_led_state = desired_state

        suffix = f" ({detail})" if detail else ""
        LOG.info("%s: -> %s%s", source, action, suffix)
