#!/usr/bin/env python3

import logging
import math
import threading
import time
import uuid

LOG = logging.getLogger("pc-control-bot.power_flow")

from .power_state import (
    FLOW_STATE_PATH,
    FLOW_TTL_SECONDS,
    PowerFlowStage,
    clear_persisted_flow_state,
    load_persisted_flow_state,
    save_persisted_flow_state,
)
from .power_transitions import (
    can_confirm_reboot,
    has_reboot_offline_signal,
    unlock_ack_expired,
)
from .power_ui import (
    get_already_on_text,
    get_esp_offline_text,
    get_esp_send_failed_text,
    get_flow_timeout_card,
    get_reboot_done_card,
    get_reboot_failed_card,
    get_rebooting_card,
    get_setup_cancelled_card,
    get_unlock_cancelled_card,
    get_unlock_failed_markup,
    get_unlock_skipped_card,
    get_unlock_success_markup,
    get_unlocking_markup,
    get_workspace_skipped_card,
    resolve_target_mode_info,
)
from .telegram_delivery import get_delivery, send_message_with_callback


class PowerFlowManager:
    def __init__(self, telegram_ui, mqtt_gateway, get_user_led_prefs=None):
        self.ui = telegram_ui
        self.mqtt = mqtt_gateway
        self.get_user_led_prefs = get_user_led_prefs
        self.flow_id = None
        self.chat_id = None
        self.stage = PowerFlowStage.IDLE
        self.message_id = None
        self.created_at = 0.0
        self.expires_at = 0.0
        self.unlock_attempts = 0
        self.pending_unlock_command_id = None
        self.pending_unlock_sent_at = 0.0
        self.active_workspace_id = None
        self.workspace_card_msg_id = None
        self.workspace_cancelled = False
        self.auto_launch_workspace = False
        self.auto_launch_game = False
        self.target_game = None
        self.target_game_vpn = None
        self.target_workspace_vpn = None
        self.reboot_with_unlock = False
        self.reboot_started_at = 0.0
        self.reboot_offline_detected = False
        self.reboot_cmd_id = None
        self.on_workspace_start_cb = None
        self.on_game_start_cb = None
        self.on_workspace_timeout_cb = None
        self.last_card_update_at = 0.0
        self.win_online_at = None
        self.logon_ready_at = None
        self.unlocked_at = None
        self.selecting_mode = False
        self._starting_power_on = False
        self._unlock_dispatch_in_flight = False
        self._lock = threading.Lock()
        self._save_lock = threading.Lock()

        self.load_state()

    def load_state(self):
        try:
            data = load_persisted_flow_state(FLOW_STATE_PATH)
            if not data:
                return
            expires_at = float(data.get("expires_at", 0))
            if time.time() > expires_at:
                LOG.info("Persisted flow_state expired. Resetting to IDLE.")
                self.reset_flow()
                return

            self.flow_id = data.get("flow_id")
            self.chat_id = data.get("chat_id")
            self.stage = data.get("stage", PowerFlowStage.IDLE)
            self.message_id = data.get("message_id")
            self.created_at = float(data.get("created_at", 0))
            self.expires_at = expires_at
            self.unlock_attempts = int(data.get("unlock_attempts", 0))
            self.active_workspace_id = data.get("active_workspace_id")
            self.auto_launch_workspace = bool(data.get("auto_launch_workspace", False))
            self.auto_launch_game = bool(data.get("auto_launch_game", False))
            self.target_game = data.get("target_game")
            self.target_game_vpn = data.get("target_game_vpn")
            self.target_workspace_vpn = data.get("target_workspace_vpn")
            self.reboot_with_unlock = bool(data.get("reboot_with_unlock", False))
            self.reboot_started_at = float(data.get("reboot_started_at", 0.0))
            self.reboot_offline_detected = bool(data.get("reboot_offline_detected", False))
            self.reboot_cmd_id = data.get("reboot_cmd_id")

            if self.stage == PowerFlowStage.UNLOCKING:
                LOG.info("Bot restarted during UNLOCKING. Pausing auto-retry, requiring user interaction.")
                self.stage = PowerFlowStage.UNLOCK_FAILED
                self.pending_unlock_command_id = None
                self.pending_unlock_sent_at = 0.0
                if self.chat_id and self.message_id:
                    try:
                        self.on_unlock_failed(self.chat_id, "Разблокировка была прервана перезапуском бота.")
                    except Exception as e:
                        LOG.warning("Could not send unlock failed notification during startup: %s", e)
                else:
                    self.save_state()
            elif self.stage == PowerFlowStage.WORKSPACE_RUNNING:
                LOG.warning("Bot restarted during WORKSPACE_RUNNING. Background thread was lost; resetting flow to IDLE.")
                self.reset_flow()

            LOG.info("Loaded active flow_state: stage=%s, message_id=%s", self.stage, self.message_id)
        except Exception:
            LOG.exception("Could not load flow_state.json")
            self.reset_flow()

    def _ensure_save_lock(self):
        save_lock = getattr(self, "_save_lock", None)
        if save_lock is None:
            save_lock = threading.Lock()
            self._save_lock = save_lock
        return save_lock

    def save_state(self):
        with self._ensure_save_lock():
            with self._lock:
                msg_id = None
                if isinstance(self.message_id, int):
                    msg_id = self.message_id
                elif isinstance(self.message_id, str) and self.message_id.isdigit():
                    msg_id = int(self.message_id)

                chat_id = None
                if isinstance(self.chat_id, int):
                    chat_id = self.chat_id
                elif isinstance(self.chat_id, str) and self.chat_id.isdigit():
                    chat_id = int(self.chat_id)

                data = {
                    "flow_id": str(self.flow_id) if self.flow_id else None,
                    "chat_id": chat_id,
                    "stage": str(self.stage),
                    "message_id": msg_id,
                    "created_at": float(self.created_at) if isinstance(self.created_at, (int, float)) else 0.0,
                    "expires_at": float(self.expires_at) if isinstance(self.expires_at, (int, float)) else 0.0,
                    "unlock_attempts": int(self.unlock_attempts) if isinstance(self.unlock_attempts, (int, float)) else 0,
                    "active_workspace_id": str(self.active_workspace_id) if self.active_workspace_id else None,
                    "auto_launch_workspace": bool(self.auto_launch_workspace),
                    "auto_launch_game": bool(self.auto_launch_game),
                    "target_game": str(self.target_game) if self.target_game else None,
                    "target_game_vpn": str(self.target_game_vpn) if self.target_game_vpn else None,
                    "target_workspace_vpn": str(self.target_workspace_vpn) if getattr(self, "target_workspace_vpn", None) else None,
                    "reboot_with_unlock": bool(self.reboot_with_unlock),
                    "reboot_started_at": float(self.reboot_started_at) if isinstance(self.reboot_started_at, (int, float)) else 0.0,
                    "reboot_offline_detected": bool(self.reboot_offline_detected),
                    "reboot_cmd_id": str(self.reboot_cmd_id) if getattr(self, "reboot_cmd_id", None) else None,
                }
            return save_persisted_flow_state(data, FLOW_STATE_PATH)

    def reset_flow(self):
        with self._ensure_save_lock():
            with self._lock:
                self.flow_id = None
                self.chat_id = None
                self.stage = PowerFlowStage.IDLE
                self.message_id = None
                self.created_at = 0.0
                self.expires_at = 0.0
                self.unlock_attempts = 0
                self.pending_unlock_command_id = None
                self.pending_unlock_sent_at = 0.0
                self.active_workspace_id = None
                self.workspace_card_msg_id = None
                self.workspace_cancelled = False
                self.auto_launch_workspace = False
                self.auto_launch_game = False
                self.target_game = None
                self.target_game_vpn = None
                self.target_workspace_vpn = None
                self.reboot_with_unlock = False
                self.reboot_started_at = 0.0
                self.reboot_offline_detected = False
                self.reboot_cmd_id = None
                self.last_card_update_at = 0.0
                self.win_online_at = None
                self.logon_ready_at = None
                self.unlocked_at = None
                self.selecting_mode = False
            clear_persisted_flow_state(FLOW_STATE_PATH)

    def start_power_on(self, chat_id, message_id=None, *, vpn=None, game=None):
        with self._lock:
            if (
                self.stage in (
                    PowerFlowStage.POWERING_ON,
                    PowerFlowStage.REBOOTING,
                    PowerFlowStage.UNLOCKING,
                    PowerFlowStage.WORKSPACE_RUNNING,
                    PowerFlowStage.WAITING_WORKSPACE_DECISION,
                )
                or getattr(self, "_starting_power_on", False)
            ):
                LOG.warning("start_power_on ignored: a power or unlock flow is active (stage=%s)", self.stage)
                return
            self._starting_power_on = True
            mid = message_id or self.message_id

        try:
            if not self._request_power_on(chat_id, mid):
                return

            with self._lock:
                if message_id:
                    self.message_id = message_id
                self.workspace_card_msg_id = None
                self.flow_id = str(uuid.uuid4())
                self.chat_id = chat_id
                self.stage = PowerFlowStage.UNLOCKING if vpn else PowerFlowStage.POWERING_ON
                self.auto_launch_workspace = bool(vpn and not game)
                self.auto_launch_game = bool(vpn and game)
                self.target_workspace_vpn = vpn if self.auto_launch_workspace else None
                self.target_game, self.target_game_vpn = (game, vpn) if self.auto_launch_game else (None, None)
                self.selecting_mode = False
                self.created_at = time.time()
                self.expires_at = self.created_at + FLOW_TTL_SECONDS
                self.unlock_attempts = 0
                self.pending_unlock_command_id = None
                self.pending_unlock_sent_at = 0.0
                self.active_workspace_id = None
                self.workspace_cancelled = False
                self.reboot_with_unlock = False
                self.reboot_started_at = 0.0
                self.reboot_offline_detected = False
                self.reboot_cmd_id = None
                self.last_card_update_at = self.created_at
                self.win_online_at = None
                self.logon_ready_at = None
                self.unlocked_at = None

            self.save_state()

            # Send LED command via ESP if enabled by user (best-effort; never block power flow persistence)
            try:
                if callable(getattr(self, "get_user_led_prefs", None)):
                    led_state, user_color = self.get_user_led_prefs()
                else:
                    led_state, user_color = "on", None
                if led_state != "off":
                    if user_color:
                        self.mqtt.publish_esp_action("LED_COLOR", value=user_color)
                    else:
                        self.mqtt.publish_esp_action("LED_ON")
            except Exception:
                LOG.exception("Failed sending optional LED action on power on")
        finally:
            with self._lock:
                self._starting_power_on = False

        self._update_launch_card(force=True, is_initial=True)

    def _request_power_on(self, chat_id, mid):
        # Hardware protection: NEVER pulse power button if PC is already on/booting
        pc_state = self.mqtt.health.evaluate_pc_state()
        state_str = getattr(getattr(pc_state, "state", None), "value", str(getattr(pc_state, "state", "")))
        if (
            state_str in ("READY", "DEGRADED", "LOCKED", "BOOTING")
            or self.mqtt.system_status == "online"
            or self.mqtt.desktop_status == "online"
        ):
            LOG.warning("start_power_on ignored: PC is already running (state=%s, system=%s)", state_str, self.mqtt.system_status)
            self.ui.send_message(
                chat_id,
                get_already_on_text(pc_state.label),
                reply_markup=self.ui.power_menu_markup(pc_state=pc_state, session=self.mqtt.system_session, system_status=self.mqtt.system_status)
            )
            return False

        # 2. Check ESP connectivity: ESP MUST be online to pulse power button
        if getattr(self.mqtt, "esp_status", None) != "online":
            LOG.warning("start_power_on rejected: ESP8266 is not online (status=%s)", getattr(self.mqtt, "esp_status", None))
            text = get_esp_offline_text(getattr(self.mqtt, "esp_status", "offline"))
            self.ui.send_message(
                chat_id,
                text,
                reply_markup=self.ui.power_menu_markup(pc_state=pc_state, session=self.mqtt.system_session, system_status=self.mqtt.system_status),
                message_id=mid
            )
            return False

        press_cmd_id = self.mqtt.publish_esp_action("PRESS")
        if not press_cmd_id:
            LOG.error("Failed to publish PRESS command to ESP")
            self.ui.send_message(
                chat_id,
                get_esp_send_failed_text(),
                reply_markup=self.ui.power_menu_markup(pc_state=pc_state, session=self.mqtt.system_session, system_status=self.mqtt.system_status),
                message_id=mid
            )
            return False
        return True

    def _get_target_mode_info(self):
        return resolve_target_mode_info(
            auto_launch_workspace=getattr(self, "auto_launch_workspace", False),
            auto_launch_game=getattr(self, "auto_launch_game", False),
            target_workspace_vpn=getattr(self, "target_workspace_vpn", None),
            target_game=getattr(self, "target_game", None),
            target_game_vpn=getattr(self, "target_game_vpn", None),
            stage=self.stage,
        )

    def _update_launch_card(self, force=False, is_initial=False, chat_id=None):
        now = time.time()
        with self._lock:
            if self.stage not in (PowerFlowStage.POWERING_ON, PowerFlowStage.UNLOCKING):
                return
            if getattr(self, "selecting_mode", False):
                return
            cid = chat_id or self.chat_id
            if not cid:
                return
            self.chat_id = cid
            mid = self.message_id
            flow_id = self.flow_id

            if not force and not is_initial and (now - getattr(self, "last_card_update_at", 0.0) < 2.5):
                return

            stage = self.stage
            created = getattr(self, "created_at", now)
            elapsed = max(0, int(now - created))
            is_delayed = elapsed >= 60

            target_mode, target_detail, target_label = self._get_target_mode_info()

            win_elapsed = (int(self.win_online_at - created) if getattr(self, "win_online_at", None) else None)
            logon_elapsed = (int(self.logon_ready_at - created) if getattr(self, "logon_ready_at", None) else None)
            unlocked_elapsed = (int(self.unlocked_at - created) if getattr(self, "unlocked_at", None) else None)
            unlock_attempts = self.unlock_attempts
            self.last_card_update_at = now

        sys_status = getattr(self.mqtt, "system_status", "offline")
        sys_session = getattr(self.mqtt, "system_session", "unknown")

        if hasattr(self.ui, "launch_card_text") and hasattr(self.ui, "launch_card_markup"):
            text = self.ui.launch_card_text(
                stage=stage,
                elapsed_seconds=elapsed,
                session_status=sys_session,
                system_status=sys_status,
                target_mode=target_mode,
                target_detail=target_detail,
                unlock_attempts=unlock_attempts,
                win_online_elapsed=win_elapsed,
                logon_ready_elapsed=logon_elapsed,
                unlocked_elapsed=unlocked_elapsed,
                is_delayed=is_delayed,
            )
            markup = self.ui.launch_card_markup(
                stage=stage,
                target_mode=target_mode,
                target_label=target_label,
                show_emergency=is_delayed,
            )
        else:
            text = "<b>ПК запускается...</b>"
            markup = self._get_unlocking_markup()

        def remember_card(res):
            if not res or not res.get("message_id") or mid:
                return
            updated_msg_id = False
            with self._lock:
                if self.flow_id == flow_id and self.stage != PowerFlowStage.IDLE and not self.message_id:
                    self.message_id = res["message_id"]
                    updated_msg_id = True
            if updated_msg_id:
                self.save_state()

        target_message = mid
        if not mid and get_delivery(self.ui) is not None:
            def target_message():
                return self.message_id if self.flow_id == flow_id else None
        send_message_with_callback(self.ui, cid, text, remember_card, reply_markup=markup, message_id=target_message)

    def tick(self, now=None):
        now = time.time() if now is None else float(now)
        if self.check_timeout(now):
            return True
        with self._lock:
            stage = self.stage
        if stage in (PowerFlowStage.POWERING_ON, PowerFlowStage.UNLOCKING):
            self._update_launch_card(force=False)
        return False

    def handle_unlock_decision(self, choice, chat_id, message_id=None):
        if choice == "flow_unlock_no":
            with self._lock:
                mid = self.message_id or message_id
                stage = self.stage
            text, markup = get_unlock_skipped_card(stage == PowerFlowStage.POWERING_ON, self.ui.back_button)
            self.ui.send_message(chat_id, text, reply_markup=markup, message_id=mid)
            self.reset_flow()
            return

        if choice in {"flow_unlock_yes", "flow_unlock_and_workspace", "flow_unlock_and_game", "flow_unlock_retry"}:
            now = time.time()
            already_unlocking = False
            with self._lock:
                if choice == "flow_unlock_retry" and self.stage != PowerFlowStage.UNLOCK_FAILED:
                    return
                if self.stage in (PowerFlowStage.WORKSPACE_RUNNING, PowerFlowStage.REBOOTING):
                    LOG.info("Ignoring %s while stage=%s", choice, self.stage)
                    return
                if not self.flow_id:
                    self.flow_id = str(uuid.uuid4())
                if not self.created_at:
                    self.created_at = now
                self.expires_at = now + FLOW_TTL_SECONDS
                already_unlocking = (self.stage == PowerFlowStage.UNLOCKING)
                if not already_unlocking:
                    self.unlock_attempts = 0
                    self.pending_unlock_command_id = None
                self.stage = PowerFlowStage.UNLOCKING
                if choice == "flow_unlock_and_workspace":
                    self.auto_launch_workspace = True
                    self.auto_launch_game = False
                    if not getattr(self, "target_workspace_vpn", None):
                        self.target_workspace_vpn = "incy"
                elif choice == "flow_unlock_and_game":
                    self.auto_launch_game = True
                    self.auto_launch_workspace = False
                elif choice == "flow_unlock_yes":
                    self.auto_launch_workspace = False
                    self.auto_launch_game = False
                if chat_id:
                    self.chat_id = chat_id
            self.save_state()
            self._update_launch_card(force=True, chat_id=chat_id)
            if not already_unlocking:
                self.check_and_trigger_unlock(chat_id)

    @staticmethod
    def _invoke_cb_filtered(cb, cb_name, chat_id, card_message_id, optional_kwargs, **fixed_kwargs):
        if not cb:
            return
        try:
            import inspect
            sig = inspect.signature(cb)
            accepts_var_kw = any(p.kind == p.VAR_KEYWORD for p in sig.parameters.values())
            kwargs = dict(fixed_kwargs)
            for k, v in optional_kwargs.items():
                if accepts_var_kw or k in sig.parameters:
                    kwargs[k] = v
            cb(chat_id, card_message_id=card_message_id, **kwargs)
        except Exception:
            LOG.exception("Failed to invoke %s", cb_name)

    def _get_unlocking_markup(self):
        return get_unlocking_markup(
            auto_game=getattr(self, "auto_launch_game", False),
            auto_workspace=getattr(self, "auto_launch_workspace", False),
        )

    def set_auto_launch_workspace(self, enable=True, vpn="incy", chat_id=None, message_id=None):
        cid = None
        now = time.time()
        already_unlocking = False
        with self._lock:
            if self.stage in (PowerFlowStage.WORKSPACE_RUNNING, PowerFlowStage.REBOOTING):
                LOG.info("Ignoring set_auto_launch_workspace while stage=%s", self.stage)
                return
            self.auto_launch_workspace = bool(enable)
            if enable:
                self.flow_id = self.flow_id or str(uuid.uuid4())
                if not self.created_at:
                    self.created_at = now
                self.expires_at = now + FLOW_TTL_SECONDS
                already_unlocking = (self.stage == PowerFlowStage.UNLOCKING)
                if not already_unlocking:
                    self.unlock_attempts = 0
                    self.pending_unlock_command_id = None
                self.workspace_cancelled = False
                self.auto_launch_game = False
                self.target_workspace_vpn = str(vpn)
                self.stage = PowerFlowStage.UNLOCKING
                if chat_id:
                    self.chat_id = chat_id
                if message_id is not None:
                    self.message_id = message_id
                cid = chat_id or self.chat_id
        self.save_state()
        if enable and cid:
            self._update_launch_card(force=True, chat_id=cid)
            if not already_unlocking:
                self.check_and_trigger_unlock(cid)

    def set_auto_launch_game(self, game="gta5", vpn="incy", chat_id=None, message_id=None):
        cid = None
        now = time.time()
        already_unlocking = False
        with self._lock:
            if self.stage in (PowerFlowStage.WORKSPACE_RUNNING, PowerFlowStage.REBOOTING):
                LOG.info("Ignoring set_auto_launch_game while stage=%s", self.stage)
                return
            self.flow_id = self.flow_id or str(uuid.uuid4())
            if not self.created_at:
                self.created_at = now
            self.expires_at = now + FLOW_TTL_SECONDS
            already_unlocking = (self.stage == PowerFlowStage.UNLOCKING)
            if not already_unlocking:
                self.unlock_attempts = 0
                self.pending_unlock_command_id = None
            self.workspace_cancelled = False
            self.auto_launch_game = True
            self.auto_launch_workspace = False
            self.target_game = str(game)
            self.target_game_vpn = str(vpn)
            self.stage = PowerFlowStage.UNLOCKING
            if chat_id:
                self.chat_id = chat_id
            if message_id is not None:
                self.message_id = message_id
            cid = chat_id or self.chat_id
        self.save_state()

        if cid:
            self._update_launch_card(force=True, chat_id=cid)
            if not already_unlocking:
                self.check_and_trigger_unlock(cid)

    def prepare_unlock_waiting(self, chat_id, auto_launch_workspace=False):
        now = time.time()
        with self._lock:
            self.flow_id = self.flow_id or str(uuid.uuid4())
            self.created_at = self.created_at or now
            self.expires_at = now + FLOW_TTL_SECONDS
            self.stage = PowerFlowStage.UNLOCKING
            self.unlock_attempts = 0
            self.pending_unlock_command_id = None
            self.workspace_cancelled = False
            if auto_launch_workspace:
                self.auto_launch_workspace = True
            self.chat_id = chat_id
        self.save_state()

    def start_direct_setup(self, chat_id, message_id=None, prefix="ws", reject_if_running=False):
        now = time.time()
        ws_id = f"{prefix}-{int(now)}"
        with self._lock:
            if reject_if_running and self.stage == PowerFlowStage.WORKSPACE_RUNNING:
                return None
            self.flow_id = self.flow_id or str(uuid.uuid4())
            self.created_at = self.created_at or now
            self.expires_at = now + FLOW_TTL_SECONDS
            self.chat_id = chat_id
            if message_id is not None:
                self.message_id = message_id
            self.stage = PowerFlowStage.WORKSPACE_RUNNING
            self.workspace_cancelled = False
            self.active_workspace_id = ws_id
        self.save_state()
        return ws_id

    def start_reboot_flow(self, chat_id, message_id=None, unlock=True, *, workspace_vpn=None, reboot_cmd_id=None):
        with self._lock:
            self.flow_id = str(uuid.uuid4())
            self.chat_id = chat_id
            self.message_id = message_id
            self.stage = PowerFlowStage.REBOOTING
            self.reboot_with_unlock = bool(unlock)
            self.reboot_started_at = time.time()
            self.reboot_offline_detected = False
            self.reboot_cmd_id = reboot_cmd_id
            self.created_at = time.time()
            self.expires_at = self.created_at + FLOW_TTL_SECONDS
            self.unlock_attempts = 0
            self.pending_unlock_command_id = None
            self.workspace_cancelled = False
            self.selecting_mode = False
            self.target_workspace_vpn = workspace_vpn if unlock else None
            self.auto_launch_workspace = bool(self.target_workspace_vpn)
            self.auto_launch_game = False
            _, workspace_vpn_label, _ = self._get_target_mode_info()
            flow_id = self.flow_id

        self.save_state()

        text, markup = get_rebooting_card(unlock, workspace_vpn_label)
        self._send_flow_card(flow_id, chat_id, text, markup)

    def _send_flow_card(self, flow_id, chat_id, text, markup):
        def remember_card(res):
            if res and res.get("message_id"):
                with self._lock:
                    if self.flow_id != flow_id:
                        return
                    self.message_id = res["message_id"]
                self.save_state()

        with self._lock:
            mid = self.message_id
        send_message_with_callback(self.ui, chat_id, text, remember_card, reply_markup=markup, message_id=mid)

    def start_manual_unlock(self, chat_id, message_id=None, auto_launch_workspace=False, *, workspace_vpn=None):
        already_in_flight = False
        with self._lock:
            if self.stage == PowerFlowStage.UNLOCKING and self.pending_unlock_command_id:
                already_in_flight = True
                if auto_launch_workspace:
                    self.auto_launch_workspace = True
                    self.auto_launch_game = False
                    self.target_workspace_vpn = workspace_vpn or self.target_workspace_vpn
            else:
                self.flow_id = str(uuid.uuid4())
                self.chat_id = chat_id
                self.message_id = message_id
                self.stage = PowerFlowStage.UNLOCKING
                self.created_at = time.time()
                self.expires_at = self.created_at + FLOW_TTL_SECONDS
                self.unlock_attempts = 0
                self.pending_unlock_command_id = None
                self.workspace_cancelled = False
                self.auto_launch_workspace = bool(auto_launch_workspace)
                self.auto_launch_game = self.selecting_mode = False
                self.target_workspace_vpn = workspace_vpn if auto_launch_workspace else None
            flow_id = self.flow_id
            existing_mid = self.message_id

        if already_in_flight:
            LOG.info("Manual unlock requested while an unlock command is already in-flight. Ignoring duplicate trigger.")
            if auto_launch_workspace:
                self.save_state()
            text = (
                "<b>🔐 Разблокировка уже выполняется...</b>\n\n"
                "Ожидаю подтверждения от Windows."
            )
            self.ui.send_message(chat_id, text, reply_markup=None, message_id=message_id or existing_mid)
            return

        self.save_state()

        text = (
            "<b>🔐 Ожидаю экран входа Windows...</b>\n\n"
            "Как только система сообщит о готовности к вводу, будет передан пароль."
        )
        markup = self._get_unlocking_markup()
        self._send_flow_card(flow_id, chat_id, text, markup)

        self.check_and_trigger_unlock(chat_id)

    def check_and_trigger_unlock(self, chat_id):
        session = self.mqtt.system_session
        system_online = self.mqtt.system_status == "online"

        with self._lock:
            stage = self.stage
            pending_cmd = self.pending_unlock_command_id
            attempts = self.unlock_attempts

        LOG.info(
            "check_and_trigger_unlock: system_online=%s, session=%s, pending_cmd=%s, attempts=%d",
            system_online, session, pending_cmd, attempts
        )

        if stage != PowerFlowStage.UNLOCKING:
            return

        if system_online and session == "unlocked":
            # Session is already unlocked!
            self.on_unlock_success(chat_id)
            return

        # Note: no_console is NOT a ready login screen (ready states are login_screen or locked)
        if not (system_online and session in {"login_screen", "locked"}):
            return

        now = time.time()
        dispatch, fail_reason = self._claim_unlock_attempt(now)
        if fail_reason:
            self.on_unlock_failed(chat_id, fail_reason)
        elif dispatch:
            self._dispatch_unlock(now)

    def _claim_unlock_attempt(self, now):
        action = None
        fail_reason = None
        with self._lock:
            if self.stage != PowerFlowStage.UNLOCKING:
                return False, None
            if self.pending_unlock_command_id:
                sent_at = getattr(self, "pending_unlock_sent_at", 0.0)
                if unlock_ack_expired(sent_at, now):
                    LOG.warning("Unlock command %s timed out waiting for ACK after 45s", self.pending_unlock_command_id)
                    self.pending_unlock_command_id = None
                    if self.unlock_attempts >= 2:
                        action = "fail"
                        fail_reason = "Таймаут ответа от агента при разблокировке."
                else:
                    LOG.info("Already waiting for an in-flight unlock command ACK (%s)", self.pending_unlock_command_id)
                    return False, None

            if action is None:
                if getattr(self, "_unlock_dispatch_in_flight", False):
                    LOG.info("Unlock dispatch already in progress; skipping duplicate trigger")
                    return False, None
                if self.unlock_attempts >= 2:
                    action = "fail"
                    fail_reason = "Не удалось разблокировать Windows за 2 попытки."
                else:
                    self.unlock_attempts += 1
                    self._unlock_dispatch_in_flight = True
                    action = "dispatch"

        return action == "dispatch", fail_reason

    def _dispatch_unlock(self, now):
        try:
            self.save_state()
            self._update_launch_card(force=True)
            with self._lock:
                if self.stage != PowerFlowStage.UNLOCKING:
                    return
                cmd_id = f"sys-{uuid.uuid4().hex}"
                self.pending_unlock_command_id = cmd_id
                self.pending_unlock_sent_at = now
            # Send unlock command to boot_agent.py
            sent_id = self.mqtt.publish_system_action("unlock", command_id=cmd_id)
            if not sent_id:
                LOG.warning("Failed to publish unlock action (MQTT offline or publish error)")
                with self._lock:
                    if self.pending_unlock_command_id == cmd_id:
                        self.pending_unlock_command_id = None
                        self.pending_unlock_sent_at = None
                        self.unlock_attempts = max(0, self.unlock_attempts - 1)
                return
            LOG.info("Sent unlock action to boot_agent.py (cmd_id=%s)", cmd_id)
        finally:
            with self._lock:
                self._unlock_dispatch_in_flight = False

    def handle_unlock_timeout(self, cmd_id, fallback_chat_id=0):
        """Clear timed-out pending unlock command under lock before notifying user."""
        cid = None
        with self._lock:
            if cmd_id and self.pending_unlock_command_id and cmd_id == self.pending_unlock_command_id:
                self.pending_unlock_command_id = None
                cid = self.chat_id or fallback_chat_id
        if cid is not None:
            self.on_unlock_failed(cid, "Таймаут ожидания ответа от агента при разблокировке.")

    def handle_ack(self, ack_data):
        if not isinstance(ack_data, dict):
            return
        cmd_id = ack_data.get("id")
        result = ack_data.get("result")
        raw_data = ack_data.get("data")
        data = raw_data if isinstance(raw_data, dict) else {}
        if result == "duplicate_ignored":
            LOG.debug("Ignoring duplicate_ignored unlock ACK (cmd_id=%s)", cmd_id)
            return

        matched = False
        reboot_failed_reason = None
        attempts = 0
        cid = 0
        mid = None
        with self._lock:
            if self.stage == PowerFlowStage.REBOOTING and cmd_id and cmd_id == getattr(self, "reboot_cmd_id", None):
                if result == "executed":
                    self.reboot_cmd_id = None
                elif result not in ("progress", "duplicate_ignored"):
                    cid = self.chat_id or 0
                    mid = self.message_id
                    err = data.get("error")
                    reboot_failed_reason = str(err) if err else f"Ответ агента: {result}"
            elif self.stage == PowerFlowStage.UNLOCKING:
                if cmd_id and cmd_id == self.pending_unlock_command_id:
                    self.pending_unlock_command_id = None
                    matched = True
                    if result == "busy" and self.unlock_attempts > 0:
                        self.unlock_attempts -= 1
                    attempts = self.unlock_attempts
                    cid = self.chat_id or 0
                    mid = self.message_id

        if reboot_failed_reason is not None:
            LOG.warning("Reboot command %s rejected: %s", cmd_id, reboot_failed_reason)
            self.reset_flow()
            if cid:
                text, markup = get_reboot_failed_card(reboot_failed_reason, self.ui.back_button)
                self.ui.send_message(cid, text, reply_markup=markup, message_id=mid)
            return

        if matched:
            sess = data.get("session") or self.mqtt.system_session
            if result == "executed":
                if sess == "unlocked" and self.mqtt.system_session == "unlocked" and self.mqtt.system_status == "online":
                    self.on_unlock_success(cid)
                else:
                    LOG.info(
                        "Unlock attempt %d keystrokes injected successfully. Awaiting session update (current session=%s)...",
                        attempts,
                        sess,
                    )
            elif result == "busy":
                LOG.info("System agent reported unlock busy (already running)")
            else:
                LOG.warning("Unlock attempt %d ACK failed: result=%s session=%s", attempts, result, sess)
                if attempts < 2:
                    text = (
                        "<b>⚠️ Первая попытка ввода пароля не подтверждена.</b>\n\n"
                        "Ожидаю стабилизации экрана входа перед второй попыткой..."
                    )
                    self.ui.send_message(cid, text, reply_markup=None, message_id=mid)
                else:
                    self.on_unlock_failed(cid, f"Разблокировка не подтверждена ({result}).")

    def on_graceful_shutdown(self, event_ts=None, is_retained=False):
        """Handle Windows graceful_shutdown without discarding active reboot or newer flows."""
        if is_retained:
            LOG.debug("Ignoring retained graceful_shutdown event in PowerFlowManager")
            return False

        parsed_ts = None
        if event_ts is not None and not isinstance(event_ts, bool):
            try:
                val = float(event_ts)
                if math.isfinite(val):
                    parsed_ts = val
            except (ValueError, TypeError):
                parsed_ts = None

        save_needed = False
        should_reset = False
        with self._lock:
            if self.stage == PowerFlowStage.IDLE:
                return True
            flow_started_at = max(float(self.created_at or 0.0), float(self.reboot_started_at or 0.0))
            if (
                parsed_ts is not None
                and parsed_ts > 0.0
                and flow_started_at > 0.0
                and (parsed_ts + 5.0) < flow_started_at
            ):
                LOG.info(
                    "Ignoring stale graceful_shutdown event (event_ts=%.2f < flow_started_at=%.2f)",
                    parsed_ts,
                    flow_started_at,
                )
                return False
            if self.stage == PowerFlowStage.REBOOTING:
                if not getattr(self, "reboot_offline_detected", False):
                    self.reboot_offline_detected = True
                    save_needed = True
                LOG.info("Graceful shutdown received during REBOOTING; preserving reboot flow and awaiting new boot.")
            else:
                should_reset = True

        if save_needed:
            self.save_state()
        elif should_reset:
            self.reset_flow()
        return True

    def on_system_session_update(self, session, chat_id):
        """
        CRITICAL: Sole proof of unlocked session is system_session == 'unlocked'.
        desktop-agent online status is NEVER used as proof of session unlock.
        """
        now = time.time()
        sys_status = getattr(self.mqtt, "system_status", "unknown")
        if session == "unlocked" and sys_status != "online":
            return

        action = None
        save_needed = False
        update_power_card = False
        mid = None

        with self._lock:
            LOG.info(
                "on_system_session_update: session=%s, stage=%s, pending_cmd=%s, attempts=%d",
                session, self.stage, self.pending_unlock_command_id, self.unlock_attempts
            )
            if sys_status == "online" and not getattr(self, "win_online_at", None):
                self.win_online_at = now
            if session in {"login_screen", "locked", "unlocked"} and not getattr(self, "logon_ready_at", None):
                self.logon_ready_at = now
            if session == "unlocked" and not getattr(self, "unlocked_at", None):
                self.unlocked_at = now

            if self.stage == PowerFlowStage.POWERING_ON:
                if session == "unlocked":
                    if self.auto_launch_workspace or self.auto_launch_game:
                        action = "unlock_success"
                    elif not getattr(self, "selecting_mode", False):
                        action = "unlock_success_manual"
                    else:
                        update_power_card = True
                else:
                    update_power_card = True

            if self.stage == PowerFlowStage.REBOOTING:
                if has_reboot_offline_signal(sys_status, session):
                    if not getattr(self, "reboot_offline_detected", False):
                        self.reboot_offline_detected = True
                        LOG.info("Reboot flow: offline state confirmed.")
                        save_needed = True
                    if sys_status == "offline":
                        action = "return"

                if action is None:
                    is_back_online = can_confirm_reboot(
                        sys_status, session, getattr(self, "reboot_offline_detected", False),
                        now - getattr(self, "reboot_started_at", 0.0),
                    )
                    if is_back_online:
                        LOG.info("PC returned online after reboot (session=%s, unlock=%s)", session, getattr(self, "reboot_with_unlock", False))
                        mid = self.message_id
                        if getattr(self, "reboot_with_unlock", False):
                            self.stage = PowerFlowStage.UNLOCKING
                            self.unlock_attempts = 0
                            self.pending_unlock_command_id = None
                            save_needed = True
                            action = "unlock_success" if session == "unlocked" else "reboot_unlock_wait"
                        else:
                            self.stage = PowerFlowStage.IDLE
                            action = "reboot_done"
                    else:
                        action = "return"

            elif self.stage == PowerFlowStage.UNLOCKING:
                if session == "unlocked":
                    action = "unlock_success"
                elif session in {"login_screen", "locked"}:
                    if not self.pending_unlock_command_id:
                        if self.unlock_attempts < 2:
                            action = "check_unlock"
                        else:
                            action = "unlock_fail"
                elif session in {"no_console", "unknown"}:
                    LOG.info("PC boot session '%s' reported, waiting for login_screen/locked...", session)
            elif self.stage == PowerFlowStage.UNLOCK_FAILED:
                if session == "unlocked":
                    LOG.info("Session became unlocked manually after unlock failure, auto-recovering power flow")
                    action = "unlock_success_manual"

        if update_power_card:
            self._update_launch_card(force=True)
        if save_needed:
            self.save_state()

        if action == "unlock_success":
            self.on_unlock_success(chat_id)
        elif action == "unlock_success_manual":
            self.on_unlock_success(chat_id, manual=True)
        elif action == "unlock_fail":
            self.on_unlock_failed(chat_id, "Не удалось разблокировать Windows за 2 попытки.")
        elif action == "check_unlock":
            self.check_and_trigger_unlock(chat_id)
        elif action == "reboot_unlock_wait":
            text = (
                "<b>ПК перезагрузился!</b>\n\n"
                "Ожидаю готовность экрана входа Windows для ввода пароля..."
            )
            self.ui.send_message(chat_id, text, reply_markup=self._get_unlocking_markup(), message_id=mid)
            self.check_and_trigger_unlock(chat_id)
        elif action == "reboot_done":
            text, markup = get_reboot_done_card(session, self.ui.back_button)
            self.ui.send_message(chat_id, text, reply_markup=markup, message_id=mid)
            self.reset_flow()

    def on_unlock_success(self, chat_id, manual=False):
        mode = None
        game_key = None
        vpn_key = None
        ws_id = None
        mid = None

        with self._lock:
            if self.stage not in (
                PowerFlowStage.UNLOCKING,
                PowerFlowStage.POWERING_ON,
                PowerFlowStage.UNLOCK_FAILED,
            ):
                LOG.info("Ignoring stale on_unlock_success while stage=%s", self.stage)
                return
            self.pending_unlock_command_id = None
            mid = self.message_id
            flow_id = self.flow_id
            if getattr(self, "auto_launch_game", False) and getattr(self, "target_game", None):
                mode = "game"
                game_key = self.target_game
                vpn_key = getattr(self, "target_game_vpn", None) or "incy"
                self.auto_launch_game = False
                self.stage = PowerFlowStage.WORKSPACE_RUNNING
                self.expires_at = time.time() + FLOW_TTL_SECONDS
                self.workspace_cancelled = False
                ws_id = f"game-{int(time.time())}"
                self.active_workspace_id = ws_id
            elif getattr(self, "auto_launch_workspace", False):
                mode = "workspace"
                vpn_key = getattr(self, "target_workspace_vpn", None) or "incy"
                self.auto_launch_workspace = False
                self.stage = PowerFlowStage.WORKSPACE_RUNNING
                self.expires_at = time.time() + FLOW_TTL_SECONDS
                self.workspace_cancelled = False
                ws_id = f"ws-{int(time.time())}"
                self.active_workspace_id = ws_id
            else:
                mode = "decision"
                self.stage = PowerFlowStage.WAITING_WORKSPACE_DECISION
                self.auto_launch_workspace = False

        self.save_state()

        delivery = get_delivery(self.ui)
        if mode in ("game", "workspace") and not mid and delivery is not None and delivery.in_event_context():
            def start_after_card():
                with self._lock:
                    if self.flow_id != flow_id or self.active_workspace_id != ws_id or self.stage != PowerFlowStage.WORKSPACE_RUNNING:
                        return
                    card_id = self.message_id
                if mode == "game":
                    self._invoke_cb_filtered(
                        self.on_game_start_cb, "on_game_start_cb", chat_id, card_id,
                        {"workspace_id": ws_id}, game=game_key, vpn=vpn_key,
                    )
                else:
                    self._invoke_cb_filtered(
                        self.on_workspace_start_cb, "on_workspace_start_cb", chat_id, card_id,
                        {"vpn": vpn_key}, workspace_id=ws_id,
                    )

            pending = delivery.submit(chat_id, start_after_card)
            if not pending.done() or pending.exception() is None:
                return
            LOG.error("Could not queue workspace start after Telegram card; starting without waiting")

        if mode == "game":
            self._invoke_cb_filtered(
                self.on_game_start_cb, "on_game_start_cb", chat_id, mid,
                {"workspace_id": ws_id}, game=game_key, vpn=vpn_key,
            )
            return

        if mode == "workspace":
            self._invoke_cb_filtered(
                self.on_workspace_start_cb, "on_workspace_start_cb", chat_id, mid,
                {"vpn": vpn_key}, workspace_id=ws_id,
            )
            return

        text, markup = get_unlock_success_markup(manual=manual)
        target_message = mid
        if not mid and get_delivery(self.ui) is not None:
            def target_message():
                return self.message_id if self.flow_id == flow_id else None
        self.ui.send_message(chat_id, text, reply_markup=markup, message_id=target_message)

    def on_unlock_failed(self, chat_id, reason):
        with self._lock:
            if self.stage not in (
                PowerFlowStage.UNLOCKING,
                PowerFlowStage.POWERING_ON,
                PowerFlowStage.REBOOTING,
                PowerFlowStage.UNLOCK_FAILED,
            ):
                LOG.info("Ignoring stale on_unlock_failed while stage=%s", self.stage)
                return
            self.stage = PowerFlowStage.UNLOCK_FAILED
            mid = self.message_id
            flow_id = self.flow_id
        self.save_state()

        text, markup = get_unlock_failed_markup(reason)
        target_message = mid
        if not mid and get_delivery(self.ui) is not None:
            def target_message():
                return self.message_id if self.flow_id == flow_id else None
        self.ui.send_message(chat_id, text, reply_markup=markup, message_id=target_message)

    def handle_unlock_retry(self, chat_id):
        self.handle_unlock_decision("flow_unlock_retry", chat_id)

    def handle_unlock_cancel(self, chat_id):
        with self._lock:
            mid = self.message_id
        text, markup = get_unlock_cancelled_card(self.ui.back_button)
        self.ui.send_message(chat_id, text, reply_markup=markup, message_id=mid)
        self.reset_flow()

    def handle_workspace_decision(self, choice, chat_id, runner_func, message_id=None):
        if choice == "flow_workspace_no":
            with self._lock:
                mid = self.message_id or message_id
            text, markup = get_workspace_skipped_card(self.ui.back_button)
            self.ui.send_message(chat_id, text, reply_markup=markup, message_id=mid)
            self.reset_flow()
            return

        if choice == "flow_workspace_yes":
            with self._lock:
                self.stage = PowerFlowStage.WORKSPACE_RUNNING
                self.workspace_cancelled = False
                ws_id = f"ws-{int(time.time())}"
                self.active_workspace_id = ws_id
                mid = self.message_id
            self.save_state()
            runner_func(chat_id, card_message_id=mid, workspace_id=ws_id)

    def cancel_workspace(self, chat_id):
        with self._lock:
            self.workspace_cancelled = True
            ws_id = self.active_workspace_id
            mid = self.message_id or getattr(self, "workspace_card_msg_id", None)
        if ws_id:
            # Publish real cancel_workspace command with workspace_id to desktop agent
            self.mqtt.publish_desktop_action("cancel_workspace", {"workspace_id": ws_id})

        text, markup = get_setup_cancelled_card(bool(ws_id and str(ws_id).startswith("game")), self.ui.back_button)
        self.ui.send_message(chat_id, text, reply_markup=markup, message_id=mid)
        # Note: reset_flow() is called by the workspace runner thread upon clean exit so workspace_cancelled remains True while runner halts.

    def check_timeout(self, now=None):
        """
        Runtime watchdog called periodically (e.g. from scheduler_tick).
        If an active power/unlock flow has exceeded FLOW_TTL_SECONDS,
        it is cleanly expired, resetting to IDLE and notifying the user.
        """
        now = time.time() if now is None else float(now)
        with self._lock:
            if self.stage in (
                PowerFlowStage.IDLE,
                PowerFlowStage.WAITING_WORKSPACE_DECISION,
            ):
                return False

            if not (self.expires_at > 0 and now > self.expires_at):
                return False

            flow_id = self.flow_id
            stage_at_timeout = self.stage
            created_at = self.created_at
            expires_at = self.expires_at
            chat_id = self.chat_id
            msg_id = self.message_id
            ws_id = self.active_workspace_id
            if stage_at_timeout == PowerFlowStage.WORKSPACE_RUNNING:
                self.workspace_cancelled = True

        LOG.warning(
            "PowerFlowManager: flow %s expired at stage %s (created_at=%.1f, expires_at=%.1f, now=%.1f)",
            flow_id, stage_at_timeout, created_at, expires_at, now
        )
        if stage_at_timeout == PowerFlowStage.WORKSPACE_RUNNING:
            cancel_cb = getattr(self, "on_workspace_timeout_cb", None)
            if callable(cancel_cb):
                try:
                    cancel_cb()
                except Exception:
                    LOG.exception("Failed invoking on_workspace_timeout_cb")
            if ws_id:
                try:
                    self.mqtt.publish_desktop_action("cancel_workspace", {"workspace_id": ws_id})
                except Exception:
                    LOG.exception("Failed publishing cancel_workspace on flow timeout")
        self.reset_flow()

        if chat_id:
            try:
                text, markup = get_flow_timeout_card(stage_at_timeout == PowerFlowStage.REBOOTING, self.ui.back_button)
                self.ui.send_message(chat_id, text, reply_markup=markup, message_id=msg_id)
            except Exception:
                LOG.exception("Failed to send flow timeout notification to chat %s", chat_id)
        return True
