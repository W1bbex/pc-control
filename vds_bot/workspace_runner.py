#!/usr/bin/env python3
"""
Workspace and Game Launch Automation Runner for PC Control Bot.
Handles launching applications, VPN connectivity verification, and progress reporting.
"""

import html
import inspect
import logging
import threading
import time
import uuid
from typing import Optional

from .power_state import OperationToken
from .telegram_ui import ICONS
from .workspace_ui import (
    build_minimize_failed_markup,
    build_setup_cancel_markup,
    build_setup_checklist_text,
    build_setup_locked_card,
    build_setup_retry_markup,
    build_setup_success_markup,
)

LOG = logging.getLogger("pc-control-bot.workspace")


def get_workspace_steps(vpn="incy"):
    vpn_is_happ = str(vpn).lower() == "happ"
    vpn_item = (
        {
            "id": "happ_vpn",
            "label": "Happ (VPN)",
            "emoji_id": ICONS.get("app_happ"),
            "fallback_emoji": "🌐",
            "icon_key": "app_happ",
        }
        if vpn_is_happ
        else {
            "id": "incy_vpn",
            "label": "INCY (VPN)",
            "emoji_id": ICONS.get("app_incy"),
            "fallback_emoji": "🌐",
            "icon_key": "app_incy",
        }
    )
    return [
        {
            "id": "telegram",
            "label": "Telegram",
            "emoji_id": ICONS.get("app_telegram") or ICONS.get("telegram"),
            "fallback_emoji": "💬",
            "icon_key": "telegram",
        },
        {
            "id": "yandex_music",
            "label": "Yandex Music",
            "emoji_id": ICONS.get("app_yandex_music") or ICONS.get("music"),
            "fallback_emoji": "🎵",
            "icon_key": "music",
        },
        vpn_item,
        {
            "id": "chrome",
            "label": "Google Chrome",
            "emoji_id": ICONS.get("app_chrome") or ICONS.get("chrome"),
            "fallback_emoji": "🌐",
            "icon_key": "chrome",
        },
        {
            "id": "antigravity",
            "label": "Antigravity",
            "emoji_id": ICONS.get("app_antigravity") or ICONS.get("terminal"),
            "fallback_emoji": "🚀",
            "icon_key": "terminal",
        },
        {
            "id": "chatgpt",
            "label": "ChatGPT",
            "emoji_id": ICONS.get("app_chatgpt") or ICONS.get("bot"),
            "fallback_emoji": "🤖",
            "icon_key": "bot",
        },
    ]


GAME_INFO = {
    "minecraft": {
        "id": "game_minecraft",
        "name": "Minecraft",
        "scenario": "Игровой сетап: Minecraft",
        "emoji_id": ICONS.get("game_minecraft") or ICONS.get("game"),
        "fallback_emoji": "⛏",
    },
    "warcraft3": {
        "id": "game_warcraft3",
        "name": "Warcraft 3",
        "scenario": "Игровой сетап: Warcraft 3",
        "emoji_id": ICONS.get("game_warcraft3") or ICONS.get("game"),
        "fallback_emoji": "⚔",
    },
    "gta5": {
        "id": "game_gta5",
        "name": "GTA 5 Legacy",
        "scenario": "Игровой сетап: GTA 5 Legacy",
        "emoji_id": ICONS.get("game_gta5") or ICONS.get("game"),
        "fallback_emoji": "🚗",
    },
    "roblox": {
        "id": "game_roblox",
        "name": "Roblox",
        "scenario": "Игровой сетап: Roblox",
        "emoji_id": ICONS.get("game_roblox") or ICONS.get("game"),
        "fallback_emoji": "🟥",
    },
    "gtasa": {
        "id": "game_gtasa",
        "name": "GTA SA",
        "scenario": "Игровой сетап: GTA SA",
        "emoji_id": ICONS.get("game_gtasa") or ICONS.get("game"),
        "fallback_emoji": "🚗",
    },
}


def get_game_steps(game_key="gta5", vpn="incy"):
    vpn_is_happ = str(vpn).lower() == "happ"
    vpn_item = (
        {
            "id": "happ_vpn",
            "label": "Happ (VPN)",
            "emoji_id": ICONS.get("app_happ"),
            "fallback_emoji": "🌐",
            "icon_key": "app_happ",
        }
        if vpn_is_happ
        else {
            "id": "incy_vpn",
            "label": "INCY (VPN)",
            "emoji_id": ICONS.get("app_incy"),
            "fallback_emoji": "🌐",
            "icon_key": "app_incy",
        }
    )
    g_info = GAME_INFO.get(game_key, GAME_INFO["gta5"])
    return [
        vpn_item,
        {
            "id": "antigravity",
            "label": "Antigravity",
            "emoji_id": ICONS.get("app_antigravity") or ICONS.get("terminal"),
            "fallback_emoji": "🚀",
            "icon_key": "terminal",
        },
        {
            "id": g_info["id"],
            "label": g_info["name"],
            "emoji_id": g_info["emoji_id"],
            "fallback_emoji": g_info["fallback_emoji"],
            "icon_key": "game",
        },
    ]


WORKSPACE_STEPS = get_workspace_steps("happ")


class WorkspaceRunner:
    """Service executing asynchronous workspace and gaming setup flows."""

    def __init__(self, app) -> None:
        self.app = app
        self._workspace_start_lock = threading.Lock()
        self._dispatch_lock = threading.Lock()
        self._workspace_running = False
        self._active_token: Optional[OperationToken] = None

    def _bind_operation_token(self, ws_id: str) -> Optional[OperationToken]:
        pf = getattr(self.app, "power_flow", None)
        getter = getattr(pf, "current_operation_token", None)
        if callable(getter):
            token = getter()
            if isinstance(token, OperationToken) and token.workspace_id == ws_id:
                return token
        return None

    def _is_operation_cancelled(self, op_token: Optional[OperationToken] = None) -> bool:
        cancel_ev = getattr(self.app, "workspace_cancel_event", None)
        if cancel_ev is not None and cancel_ev.is_set():
            return True
        pf = getattr(self.app, "power_flow", None)
        if op_token is not None and pf is not None:
            is_cur = getattr(pf, "is_current", None)
            if callable(is_cur):
                res = is_cur(op_token)
                if isinstance(res, bool):
                    return not res
        return getattr(pf, "workspace_cancelled", False) is True

    def _reset_flow_for_workspace(self, ws_id=None, *, op_token: Optional[OperationToken] = None):
        pf = getattr(self.app, "power_flow", None)
        if not pf:
            return
        if op_token is not None:
            try:
                pf.reset_flow(expected_token=op_token)
                return
            except TypeError:
                pass
        if ws_id is None:
            pf.reset_flow()
            return
        try:
            pf.reset_flow(expected_workspace_id=ws_id)
        except TypeError:
            pf.reset_flow()

    def stop_workspace_if_locked(self, chat_id, message_id, *, ws_id=None, op_token: Optional[OperationToken] = None):
        app = self.app
        if app.mqtt.system_status == "online" and app.mqtt.system_session == "unlocked":
            return False
        LOG.warning("Workspace cannot continue without a confirmed unlocked Windows session")
        if op_token is None or not self._is_operation_cancelled(op_token):
            text, markup = build_setup_locked_card()
            app.ui.send_message(chat_id, text, reply_markup=markup, message_id=message_id)
        self._reset_flow_for_workspace(ws_id, op_token=op_token)
        return True

    def wait_event_or_cancel(self, event, timeout, *, op_token: Optional[OperationToken] = None):
        start = time.time()
        while time.time() - start < timeout:
            if self._is_operation_cancelled(op_token):
                return False
            if event.wait(timeout=0.5):
                return True
        return False

    def update_workspace_card_ui(self):
        app = self.app
        if self._active_token is not None and self._is_operation_cancelled(self._active_token):
            return
        msg_id = getattr(app, "workspace_card_msg_id", None)
        if not msg_id:
            return

        title = getattr(app, "current_scenario_title", None) or "Запуск рабочего сетапа..."
        steps = getattr(app, "current_workspace_steps", WORKSPACE_STEPS)
        text = build_setup_checklist_text(title, steps, getattr(app, "app_statuses", {}))
        markup = build_setup_cancel_markup()

        target_user = getattr(app, "workspace_card_chat_id", None) or getattr(app, "allowed_user_id", None)
        app.ui.send_message(target_user, text, reply_markup=markup, message_id=msg_id)

    def _start_async_runner(self, runner_fn, thread_name, log_label):
        with self._workspace_start_lock:
            if self._workspace_running:
                LOG.warning("%s runner is already active, ignoring duplicate start request", log_label)
                return
            self._workspace_running = True

        def _runner():
            try:
                runner_fn()
            except Exception:
                LOG.exception("%s runner crashed unexpectedly", log_label)
                try:
                    self._reset_flow_for_workspace(op_token=self._active_token)
                except Exception as exc:
                    LOG.debug("Failed resetting flow after runner crash: %s", exc)
            finally:
                with self._workspace_start_lock:
                    self._workspace_running = False

        threading.Thread(
            target=_runner,
            name=thread_name,
            daemon=True,
        ).start()

    def start_async_workspace_setup(self, chat_id, card_message_id=None, workspace_id=None, vpn=None):
        selected_vpn = vpn or getattr(self.app, "chosen_vpn", None) or "incy"

        def _invoke():
            sig = inspect.signature(self.run_workspace_setup_steps)
            if "vpn" in sig.parameters or any(p.kind == p.VAR_KEYWORD for p in sig.parameters.values()):
                self.run_workspace_setup_steps(chat_id, card_message_id, workspace_id, vpn=selected_vpn)
            else:
                self.run_workspace_setup_steps(chat_id, card_message_id, workspace_id)

        self._start_async_runner(_invoke, "workspace-runner-thread", "Workspace setup")

    def _wait_desktop_online(self, *, op_token: Optional[OperationToken] = None):
        app = self.app
        if self._is_operation_cancelled(op_token):
            return "cancelled"
        if app.mqtt.desktop_status == "online":
            return "online"
        LOG.info("Desktop agent not online yet, waiting up to 15s...")
        for _ in range(30):
            if self._is_operation_cancelled(op_token):
                return "cancelled"
            if app.mqtt.desktop_status == "online":
                return "online"
            time.sleep(0.5)
        if self._is_operation_cancelled(op_token):
            return "cancelled"
        return "online" if app.mqtt.desktop_status == "online" else "offline"

    def _finish_setup_message(
        self, chat_id, msg_id, text, markup, *, ws_id=None, op_token: Optional[OperationToken] = None
    ):
        if op_token is not None and self._is_operation_cancelled(op_token):
            self._reset_flow_for_workspace(ws_id, op_token=op_token)
            return
        self.app.ui.send_message(chat_id, text, reply_markup=markup, message_id=msg_id)
        self._reset_flow_for_workspace(ws_id, op_token=op_token)

    def _run_minimize_windows_step(
        self, chat_id, msg_id, render_checklist, *, ws_id=None, op_token: Optional[OperationToken] = None
    ):
        app = self.app
        if app.workspace_execution_data.get("desktop_minimized") is True:
            return True

        min_cmd_id = f"desk-{uuid.uuid4().hex}"
        app.pending_minimize_cmd_id = min_cmd_id
        sent_id = app.mqtt.publish_desktop_action("minimize_all", {"verify_codex": True}, command_id=min_cmd_id)
        min_ack_received = (
            self.wait_event_or_cancel(app.minimize_ack_event, 10.0, op_token=op_token) if sent_id else False
        )

        if self._is_operation_cancelled(op_token):
            LOG.info("Runner thread detected cancellation during minimize_all wait. Halting.")
            self._reset_flow_for_workspace(ws_id, op_token=op_token)
            return False

        if not min_ack_received or app.minimize_ack_result != "executed":
            notice_text = render_checklist() + "\n\n<b>Рабочий сетап запущен, но не удалось свернуть окна.</b>"
            self._finish_setup_message(
                chat_id, msg_id, notice_text, build_minimize_failed_markup(), ws_id=ws_id, op_token=op_token
            )
            return False
        return True

    def _prepare_setup_session(self, active_vpn, steps, title, minimize_windows):
        app = self.app
        app.chosen_vpn = active_vpn
        app.current_workspace_steps = steps
        app.app_statuses = {step["id"]: "⏳ В очереди" for step in steps}
        app.workspace_cancel_event.clear()
        for attr in ("vpn_ready_event", "happ_ready_event"):
            ev = getattr(app, attr, None)
            if ev:
                ev.clear()
        app.workspace_executed_event.clear()
        if minimize_windows:
            app.minimize_ack_event.clear()
            app.minimize_ack_result = None
        app.workspace_execution_result = None
        app.workspace_execution_data = {}
        app.current_scenario_title = f"{title}..."

    def _dispatch_and_wait_vpn(
        self, chat_id, msg_id, render_checklist, *, launch_app_name, ws_id, active_vpn,
        retry_label, retry_callback, vpn_fail_note, op_token: Optional[OperationToken] = None,
    ) -> bool:
        app = self.app
        pf = getattr(app, "power_flow", None)
        dispatch_lock = getattr(pf, "_workspace_dispatch_lock", None) or self._dispatch_lock
        cmd_id = f"desk-{uuid.uuid4().hex}"
        with dispatch_lock:
            if self._is_operation_cancelled(op_token):
                LOG.info("Runner thread detected cancellation right before launch_app publish. Halting.")
                self._reset_flow_for_workspace(ws_id, op_token=op_token)
                return False
            app.active_workspace_cmd_id = cmd_id
            sent_id = app.mqtt.publish_desktop_action(
                "launch_app",
                {"app": launch_app_name, "workspace_id": ws_id, "vpn": active_vpn},
                timeout=120,
                command_id=cmd_id,
            )
        if not sent_id:
            LOG.error("Failed to publish launch_app action (%s) to MQTT broker", launch_app_name)
            error_text = render_checklist() + "\n\n<b>Не удалось отправить команду запуска в MQTT.</b>\nПроверь статус соединения с брокером."
            self._finish_setup_message(
                chat_id,
                msg_id,
                error_text,
                build_setup_retry_markup(retry_label, retry_callback, cancel_menu=True),
                ws_id=ws_id,
                op_token=op_token,
            )
            return False

        vpn_event = getattr(app, "vpn_ready_event", None) or getattr(app, "happ_ready_event", None)
        vpn_ready = self.wait_event_or_cancel(vpn_event, 55.0, op_token=op_token) if vpn_event else True
        if self._is_operation_cancelled(op_token):
            LOG.info("Runner thread detected cancellation during VPN wait. Halting.")
            if op_token is None or (pf is not None and pf.is_current(op_token)):
                if not app.mqtt.publish_desktop_action("cancel_workspace", {"workspace_id": ws_id}):
                    LOG.warning("Failed to publish cancel_workspace during VPN wait for %s", ws_id)
            self._reset_flow_for_workspace(ws_id, op_token=op_token)
            return False

        vpn_step_id = "incy_vpn" if active_vpn == "incy" else "happ_vpn"
        vpn_name = "INCY" if active_vpn == "incy" else "Happ"
        terminal_failure = app.workspace_execution_result not in (None, "executed")
        vpn_failed = (not vpn_ready and bool(vpn_event and not vpn_event.is_set())) or app.app_statuses.get(vpn_step_id) in ("❌", "❌ Ошибка VPN")
        if not terminal_failure and vpn_failed:
            cancel_sent = app.mqtt.publish_desktop_action("cancel_workspace", {"workspace_id": ws_id})
            app.app_statuses[vpn_step_id] = "❌ Ошибка VPN"
            error_text = render_checklist() + f"\n\n<b>Не удалось подтвердить подключение {vpn_name} (VPN).</b>\n{vpn_fail_note}"
            if not cancel_sent:
                LOG.warning("Failed to publish cancel_workspace after VPN failure for %s", ws_id)
                error_text += "\n⚠️ Команда отмены не доставлена на ПК (сбой MQTT) — агент мог продолжить запуск."
            self._finish_setup_message(
                chat_id,
                msg_id,
                error_text,
                build_setup_retry_markup(retry_label, retry_callback, include_screenshot=True),
                ws_id=ws_id,
                op_token=op_token,
            )
            return False
        return True

    def _wait_and_verify_setup_execution(
        self, chat_id, msg_id, render_checklist, *, ws_id, retry_label, retry_callback,
        cancelled_header, exec_fail_header, incomplete_header, op_token: Optional[OperationToken] = None,
    ) -> bool:
        app = self.app
        pf = getattr(app, "power_flow", None)
        ws_executed = self.wait_event_or_cancel(app.workspace_executed_event, 65.0, op_token=op_token)
        if self._is_operation_cancelled(op_token):
            LOG.info("Runner thread detected cancellation during setup execution wait. Halting.")
            if op_token is None or (pf is not None and pf.is_current(op_token)):
                if not app.mqtt.publish_desktop_action("cancel_workspace", {"workspace_id": ws_id}):
                    LOG.warning("Failed to publish cancel_workspace during setup execution wait for %s", ws_id)
            self._reset_flow_for_workspace(ws_id, op_token=op_token)
            return False

        if getattr(app, "workspace_execution_result", None) == "cancelled":
            LOG.info("Desktop agent reported setup execution cancelled.")
            self._finish_setup_message(
                chat_id,
                msg_id,
                render_checklist() + f"\n\n<b>{cancelled_header}</b>",
                build_setup_retry_markup(retry_label, retry_callback),
                ws_id=ws_id,
                op_token=op_token,
            )
            return False

        if not ws_executed or app.workspace_execution_result != "executed":
            cancel_sent = app.mqtt.publish_desktop_action("cancel_workspace", {"workspace_id": ws_id})
            error_text = render_checklist() + f"\n\n<b>{exec_fail_header}</b>\nDesktop-агент сообщил о сбое или запуск превысил таймаут."
            if app.workspace_execution_result:
                reason = app.workspace_execution_data.get("error") or app.workspace_execution_result
                error_text += f"\nПричина: {html.escape(str(reason))}"
            if not cancel_sent:
                LOG.warning("Failed to publish cancel_workspace after execution timeout/failure for %s", ws_id)
                error_text += "\n⚠️ Команда отмены не доставлена на ПК (сбой MQTT) — агент мог продолжить запуск."
            self._finish_setup_message(
                chat_id,
                msg_id,
                error_text,
                build_setup_retry_markup(retry_label, retry_callback, include_screenshot=True),
                ws_id=ws_id,
                op_token=op_token,
            )
            return False

        unverified = [
            s["label"]
            for s in app.current_workspace_steps
            if s.get("required", True) and app.app_statuses.get(s["id"]) != "✅"
        ]
        if unverified:
            notice_text = render_checklist() + f"\n\n<b>{incomplete_header}</b>\nНе подтверждены: {', '.join(unverified)}"
            self._finish_setup_message(
                chat_id,
                msg_id,
                notice_text,
                build_setup_retry_markup(retry_label, retry_callback, include_screenshot=True),
                ws_id=ws_id,
                op_token=op_token,
            )
            return False
        return True

    def _run_setup_flow(
        self,
        chat_id,
        *,
        active_vpn,
        steps,
        title,
        launch_app_name,
        ws_id,
        retry_label,
        retry_callback,
        vpn_fail_note,
        cancelled_header,
        exec_fail_header,
        incomplete_header,
        success_body,
        minimize_windows=False,
        include_esc=False,
        card_message_id=None,
    ):
        app = self.app
        op_token = self._bind_operation_token(ws_id)
        if op_token is not None and self._is_operation_cancelled(op_token):
            self._reset_flow_for_workspace(ws_id, op_token=op_token)
            return
        self._prepare_setup_session(active_vpn, steps, title, minimize_windows)
        self._active_token = op_token

        def render_checklist():
            return build_setup_checklist_text(app.current_scenario_title, app.current_workspace_steps, app.app_statuses)

        res = app.ui.send_message(chat_id, render_checklist(), reply_markup=build_setup_cancel_markup(), message_id=card_message_id)
        msg_id = res["message_id"] if res and res.get("message_id") else card_message_id
        app.workspace_card_msg_id = msg_id
        app.workspace_card_chat_id = chat_id
        if hasattr(app, "power_flow") and app.power_flow:
            with getattr(app.power_flow, "_lock", threading.Lock()):
                if not getattr(app.power_flow, "message_id", None):
                    app.power_flow.message_id = msg_id
                app.power_flow.workspace_card_msg_id = msg_id

        try:
            online_state = self._wait_desktop_online(op_token=op_token)
            if online_state == "cancelled":
                self._reset_flow_for_workspace(ws_id, op_token=op_token)
                return
            if online_state != "online":
                LOG.warning("Desktop agent still not online after 15s wait.")
                error_text = render_checklist() + "\n\n<b>Desktop-агент не в сети.</b>\nWindows загружается или desktop-агент ещё не подключился к брокеру."
                self._finish_setup_message(
                    chat_id,
                    msg_id,
                    error_text,
                    build_setup_retry_markup(retry_label, retry_callback, cancel_menu=True),
                    ws_id=ws_id,
                    op_token=op_token,
                )
                return

            if self.stop_workspace_if_locked(chat_id, msg_id, ws_id=ws_id, op_token=op_token):
                return
            if not self._dispatch_and_wait_vpn(
                chat_id, msg_id, render_checklist, launch_app_name=launch_app_name, ws_id=ws_id,
                active_vpn=active_vpn, retry_label=retry_label, retry_callback=retry_callback,
                vpn_fail_note=vpn_fail_note, op_token=op_token,
            ):
                return
            if not self._wait_and_verify_setup_execution(
                chat_id, msg_id, render_checklist, ws_id=ws_id, retry_label=retry_label, retry_callback=retry_callback,
                cancelled_header=cancelled_header, exec_fail_header=exec_fail_header,
                incomplete_header=incomplete_header, op_token=op_token,
            ):
                return
            if self.stop_workspace_if_locked(chat_id, msg_id, ws_id=ws_id, op_token=op_token):
                return
            if minimize_windows and not self._run_minimize_windows_step(
                chat_id, msg_id, render_checklist, ws_id=ws_id, op_token=op_token
            ):
                return
            if minimize_windows and self.stop_workspace_if_locked(chat_id, msg_id, ws_id=ws_id, op_token=op_token):
                return

            skipped_optional = [
                s["label"]
                for s in app.current_workspace_steps
                if not s.get("required", True) and app.app_statuses.get(s["id"]) != "✅"
            ]
            body = render_checklist() + f"\n\n{success_body}"
            if skipped_optional:
                body += f"\n\n⚠️ Необязательные шаги пропущены: {', '.join(html.escape(str(x)) for x in skipped_optional)}."
            self._finish_setup_message(
                chat_id, msg_id, body, build_setup_success_markup(include_esc=include_esc), ws_id=ws_id, op_token=op_token,
            )
        finally:
            if op_token is None or self._active_token == op_token:
                app.active_workspace_cmd_id = None
                app.pending_minimize_cmd_id = None
            if self._active_token == op_token:
                self._active_token = None

    def run_workspace_setup_steps(self, chat_id, card_message_id=None, workspace_id=None, vpn=None):
        """
        Asynchronous workspace setup steps driven entirely by real progress ACKs from agent.py:
        - Issue launch_app command with workspace_id and selected vpn.
        - Checklist card updates dynamically as progress ACKs arrive with step_id.
        - Strict VPN check: verifies VPN ready ACK. Halts & renders error if VPN fails/times out.
        - Strict full execution ACK check: verifies launch_app executed ACK.
        - Strict verification check: every step must be verified (no queued/unverified checkmarks).
        - Strict minimize_all ACK check: verifies minimize_all executed ACK before rendering final success.
        """
        app = self.app
        active_vpn = vpn or getattr(app, "chosen_vpn", None)
        if not active_vpn:
            if hasattr(app, "happ_ready_event") and not hasattr(app, "vpn_ready_event"):
                active_vpn = "happ"
            else:
                active_vpn = "incy"

        self._run_setup_flow(
            chat_id,
            active_vpn=active_vpn,
            steps=get_workspace_steps(active_vpn),
            title="Запуск рабочего сетапа",
            launch_app_name="Рабочий сетап",
            ws_id=workspace_id or f"desk-ws-{int(time.time())}",
            retry_label="Повторить сетап",
            retry_callback="workspace_start_direct",
            vpn_fail_note="Запуск зависимых приложений отменён в целях безопасности.",
            cancelled_header="Запуск рабочего сетапа отменён.",
            exec_fail_header="Ошибка выполнения рабочего сетапа.",
            incomplete_header="Рабочий сетап завершён с неполным подтверждением.",
            success_body="<b>✅ Рабочий сетап успешно запущен!</b>\nВсе приложения открыты, VPN активен, окна свернуты.",
            minimize_windows=True,
            include_esc=False,
            card_message_id=card_message_id,
        )

    def start_async_game_setup(self, chat_id, card_message_id=None, game="gta5", vpn=None, workspace_id=None):
        selected_vpn = vpn or getattr(self.app, "chosen_vpn", None) or "incy"
        self._start_async_runner(
            lambda: self.run_game_setup_steps(chat_id, card_message_id, game=game, vpn=selected_vpn, workspace_id=workspace_id),
            "game-runner-thread",
            "Game setup",
        )

    def run_game_setup_steps(self, chat_id, card_message_id=None, game="gta5", vpn=None, workspace_id=None):
        active_vpn = vpn or getattr(self.app, "chosen_vpn", None) or "incy"
        g_info = GAME_INFO.get(game, GAME_INFO["gta5"])
        game_name = g_info["name"]
        scenario_name = g_info["scenario"]
        vpn_name = "INCY" if active_vpn == "incy" else "Happ"

        self._run_setup_flow(
            chat_id,
            active_vpn=active_vpn,
            steps=get_game_steps(game, active_vpn),
            title=scenario_name,
            launch_app_name=scenario_name,
            ws_id=workspace_id or f"game-ws-{int(time.time())}",
            retry_label="Повторить запуск",
            retry_callback=f"direct_game_vpn:{game}:{active_vpn}",
            vpn_fail_note="Запуск игры отменён в целях безопасности.",
            cancelled_header=f"Запуск {game_name} отменён.",
            exec_fail_header=f"Ошибка запуска {game_name}.",
            incomplete_header="Игровой сетап завершён с неполным подтверждением.",
            success_body=f"<b>✅ Игровой сетап успешно запущен!</b>\n{vpn_name} VPN подключен, Antigravity активен, {game_name} запущена.",
            minimize_windows=False,
            include_esc=True,
            card_message_id=card_message_id,
        )
