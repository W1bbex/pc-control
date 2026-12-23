"""Action execution and command validation mixin for desktop agent."""

from __future__ import annotations

import concurrent.futures
import ctypes
import logging
import subprocess
import time
from ctypes import wintypes
from typing import TYPE_CHECKING, Any, ClassVar

from core.agent_common import (
    execute_common_agent_action,
    forget_command_id,
    get_bounded_pending_semaphore,
    parse_and_validate_command,
    submit_command_with_deadline,
    suspend_windows_system,
)
from core.runtime_config import get_env
from desktop.codex_launch import diagnose_codex_launch
from desktop.constants import BASE_DIR, TOPIC_COMMAND

LOG = logging.getLogger("pc-control-agent")
EXPORT_PATH = BASE_DIR / "data" / "exports" / "antigravity-accounts.json"


class ActionDispatcherMixin:
    """Dispatches incoming remote MQTT commands to corresponding handlers."""

    config: dict[str, Any]
    mqtt: Any
    _action_executor: concurrent.futures.ThreadPoolExecutor | None

    if TYPE_CHECKING:
        def acknowledge(self, command_id: str, status: str, payload: Any = None) -> None: ...
        def remember_command(self, command_id: str) -> bool: ...
        def collect_telemetry(self) -> dict[str, Any]: ...
        def top_processes(self) -> list[dict[str, Any]]: ...
        def make_screenshot(self, command_id: str) -> dict[str, Any]: ...
        def launch_app(
            self,
            app_key: Any,
            *,
            workspace_id: str | None = None,
            progress_callback: Any = None,
            vpn: Any = None,
            connect_vpn: bool = True,
        ) -> dict[str, Any]: ...
        def cancel_workspace(self, workspace_id: str) -> dict[str, Any]: ...
        def minimize_all_windows(self) -> Any: ...
        def minimize_workspace_windows(self, cancel_event: Any = None) -> bool: ...
        def turn_off_displays(self) -> dict[str, Any]: ...
        def handle_stealth_action(self, state: str = "toggle", hotkey: Any = None, timeout: Any = None) -> dict[str, Any]: ...
        def set_volume(self, percent: Any = None, mute: Any = None, toggle: bool = False) -> Any: ...
        def send_key_esc(self, count: int = 1, delay: float = 0.3) -> dict[str, Any]: ...
        def heal_vpn_and_antigravity(self, attempts: int = 3) -> dict[str, Any]: ...
        def kill_process(self, name: str) -> Any: ...
        def kill_process_by_pid(self, pid: Any) -> Any: ...
        def restart_service(self, service: str) -> Any: ...
        def _has_visible_window(self, target_names: Any) -> bool: ...

    def _get_antigravity_service(self) -> Any:
        return getattr(self, "antigravity_service", None) or getattr(self, "antigravity_manager", None)

    def _pre_suspend_led(self, act_name: str) -> None:
        tag = {"sleep": "sleep", "hibernate": "hib", "shutdown": "shut", "restart": "rst"}.get(act_name, act_name)
        try:
            self.mqtt.publish("pc/main/command", f"LED_OFF|agent-{tag}-{int(time.time())}|{int(time.time())+30}", qos=1)
        except Exception as exc:
            LOG.debug("Pre-suspend LED publish failed: %s", exc)

    def _execute_common_action(self, command_id: str, action: str, args: dict[str, Any]) -> bool:
        return execute_common_agent_action(
            command_id,
            action,
            args,
            acknowledge=self.acknowledge,
            pre_suspend_cb=self._pre_suspend_led,
            kill_process_fn=lambda name: self.kill_process(name),
            kill_pid_fn=lambda pid: self.kill_process_by_pid(pid),
            restart_service_fn=lambda svc: self.restart_service(svc),
            default_cwd=get_env("USERPROFILE") or "C:\\",
            shutdown_comment="PC CONTROL: удалённое выключение",
            restart_comment="PC CONTROL: удалённая перезагрузка",
            popen_fn=subprocess.Popen,
            sleep_fn=time.sleep,
            suspend_fn=suspend_windows_system,
        )

    def _action_diagnose_codex_launch(self, command_id: str, args: dict[str, Any]) -> None:
        variant = str(args.get("variant", ""))
        try:
            raw_chatgpt = self.config.get("apps", {}).get("ChatGPT", "")
            if isinstance(raw_chatgpt, str):
                chatgpt_path = raw_chatgpt
            elif isinstance(raw_chatgpt, list) and raw_chatgpt:
                chatgpt_path = raw_chatgpt[0]
            else:
                chatgpt_path = str(raw_chatgpt or "")
            result = diagnose_codex_launch(variant, chatgpt_path, self._has_visible_window)
        except (OSError, ValueError) as error:
            LOG.exception("Codex diagnostic variant %s failed", variant)
            result = {"codex_diagnostic": True, "variant": variant, "state": "error", "error": str(error)}
        self.acknowledge(command_id, "executed", result)

    def _action_telemetry(self, command_id: str, _args: Any) -> None:
        self.acknowledge(command_id, "executed", self.collect_telemetry())

    def _action_top_processes(self, command_id: str, _args: Any) -> None:
        self.acknowledge(command_id, "executed", {"processes": self.top_processes()})

    def _action_screenshot(self, command_id: str, _args: Any) -> None:
        self.acknowledge(command_id, "executed", self.make_screenshot(command_id))

    def _action_lock(self, command_id: str, _args: Any) -> None:
        lock_fn = ctypes.windll.user32.LockWorkStation
        try:
            lock_fn.argtypes = []
            lock_fn.restype = wintypes.BOOL
        except (AttributeError, TypeError):
            pass
        if not lock_fn():
            raise RuntimeError("LockWorkStation() returned 0")
        self.acknowledge(command_id, "executed")

    def _action_launch_app(self, command_id: str, args: dict[str, Any]) -> None:
        def report_progress(data: Any) -> None:
            self.acknowledge(command_id, "progress", data)

        raw_ws = args.get("workspace_id")
        ws_id = (str(raw_ws).strip() if raw_ws is not None else "") or command_id
        extra = {"connect_vpn": False} if args.get("connect_vpn") is False else {}
        res = self.launch_app(
            args.get("app"),
            workspace_id=ws_id,
            progress_callback=report_progress,
            vpn=args.get("vpn"),
            **extra,
        )
        if isinstance(res, dict) and (res.get("cancelled") or res.get("success") is False):
            status = "cancelled" if res.get("cancelled") else "failed"
            self.acknowledge(command_id, status, res)
        else:
            self.acknowledge(command_id, "executed", res)

    def _action_cancel_workspace(self, command_id: str, args: dict[str, Any]) -> None:
        raw_cancel_ws = args.get("workspace_id")
        ws_id = str(raw_cancel_ws) if raw_cancel_ws is not None else ""
        self.acknowledge(command_id, "executed", self.cancel_workspace(ws_id))

    def _action_minimize_all(self, command_id: str, args: dict[str, Any]) -> None:
        try:
            if args.get("verify_codex"):
                if not self.minimize_workspace_windows():
                    self.acknowledge(command_id, "failed", {"reason": "codex_not_minimized"})
                    return
            else:
                self.minimize_all_windows()
            self.acknowledge(command_id, "executed")
        except Exception as error:
            LOG.exception("minimize_all failed")
            self.acknowledge(command_id, "failed", {"error": str(error)})

    def _action_screen_off(self, command_id: str, _args: Any) -> None:
        self.acknowledge(command_id, "executed", self.turn_off_displays())

    def _action_stealth_mode(self, command_id: str, args: dict[str, Any]) -> None:
        res = self.handle_stealth_action(
            state=args.get("state", "toggle"),
            hotkey=args.get("hotkey"),
            timeout=args.get("timeout"),
        )
        ack_status = "failed" if isinstance(res, dict) and res.get("stealth") == "failed" else "executed"
        self.acknowledge(command_id, ack_status, res)

    def _action_volume(self, command_id: str, args: dict[str, Any]) -> None:
        data = self.set_volume(
            percent=args.get("percent"),
            mute=args.get("mute"),
            toggle=bool(args.get("toggle", False)),
        )
        ack_status = "executed" if data is not None else "failed"
        self.acknowledge(command_id, ack_status, data or {"error": "set_volume_failed"})

    def _action_send_key(self, command_id: str, args: dict[str, Any]) -> None:
        raw_key = args.get("key")
        key = str(raw_key if raw_key is not None else "esc").lower()
        raw_count = args.get("count")
        count = int(raw_count if raw_count is not None else 1)
        raw_delay = args.get("delay")
        delay = float(raw_delay if raw_delay is not None else 0.3)
        if key in {"esc", "escape"}:
            res = self.send_key_esc(count=count, delay=delay)
            self.acknowledge(command_id, "executed" if res.get("success") else "failed", res)
        else:
            self.acknowledge(command_id, "failed", {"error": f"unsupported key: {key}"})

    def _action_antigravity_list(self, command_id: str, args: Any) -> None:
        svc = self._get_antigravity_service()
        live = bool(args.get("live", False)) if isinstance(args, dict) else False
        self.acknowledge(command_id, "executed", svc.get_overview(refresh_live=live))

    def _action_antigravity_switch(self, command_id: str, args: Any) -> None:
        svc = self._get_antigravity_service()
        acc_id = args.get("account_id") if isinstance(args, dict) else None
        target = args.get("target") if isinstance(args, dict) else None
        restart = bool(args.get("restart", True)) if isinstance(args, dict) else True
        res = svc.switch_account(acc_id or "auto", target=target, restart_ide=restart)
        self.acknowledge(command_id, "executed", res)

    def _action_antigravity_warmup(self, command_id: str, args: Any) -> None:
        svc = self._get_antigravity_service()
        target_email = args.get("email") if isinstance(args, dict) else None
        res = svc.run_warmup(target_email=target_email)
        self.acknowledge(command_id, "executed" if res.get("success") else "failed", res)

    def _action_antigravity_settings(self, command_id: str, args: Any) -> None:
        svc = self._get_antigravity_service()
        key = str(args.get("key") or "") if isinstance(args, dict) else ""
        val = args.get("value") if isinstance(args, dict) else None
        self.acknowledge(command_id, "executed", svc.update_setting(key, val))

    def _action_antigravity_restart(self, command_id: str, _args: Any) -> None:
        svc = self._get_antigravity_service()
        res = svc.restart_ide()
        self.acknowledge(command_id, "executed" if res.get("restarted") else "failed", res)

    def _action_antigravity_heal(self, command_id: str, args: Any) -> None:
        raw_attempts = args.get("attempts") if isinstance(args, dict) else None
        attempts = int(raw_attempts if raw_attempts is not None else 3)
        res = self.heal_vpn_and_antigravity(attempts=attempts)
        self.acknowledge(command_id, "executed" if res.get("success") else "failed", res)

    def _action_antigravity_export(self, command_id: str, _args: Any) -> None:
        svc = self._get_antigravity_service()
        bundle = svc.export_accounts(dest_path=EXPORT_PATH)
        self.acknowledge(
            command_id,
            "executed",
            {
                "accounts_count": len(bundle.get("accounts", [])),
                "exported_at": bundle.get("exported_at"),
                "export_path": str(EXPORT_PATH),
            },
        )

    _ACTION_HANDLERS: ClassVar[dict[str, str]] = {
        "diagnose_codex_launch": "_action_diagnose_codex_launch",
        "telemetry": "_action_telemetry",
        "top_processes": "_action_top_processes",
        "screenshot": "_action_screenshot",
        "lock": "_action_lock",
        "launch_app": "_action_launch_app",
        "cancel_workspace": "_action_cancel_workspace",
        "minimize_all": "_action_minimize_all",
        "screen_off": "_action_screen_off",
        "stealth_mode": "_action_stealth_mode",
        "blackout_mode": "_action_stealth_mode",
        "volume": "_action_volume",
        "press_esc": "_action_send_key",
        "send_key_esc": "_action_send_key",
        "send_key": "_action_send_key",
        "antigravity_list": "_action_antigravity_list",
        "antigravity_switch": "_action_antigravity_switch",
        "antigravity_warmup": "_action_antigravity_warmup",
        "antigravity_settings": "_action_antigravity_settings",
        "antigravity_restart": "_action_antigravity_restart",
        "heal_antigravity": "_action_antigravity_heal",
        "fix_antigravity": "_action_antigravity_heal",
        "antigravity_heal": "_action_antigravity_heal",
        "antigravity_export": "_action_antigravity_export",
    }

    def execute_action(self, command_id: str, action: str, args: dict[str, Any]) -> None:
        try:
            handler_name = self._ACTION_HANDLERS.get(action)
            if handler_name is not None:
                getattr(self, handler_name)(command_id, args)
                return
            if self._execute_common_action(command_id, action, args):
                return
            self.acknowledge(command_id, "unknown_action")
        except PermissionError as error:
            LOG.warning("Permission denied for %s: %s", action, error)
            self.acknowledge(command_id, "permission_denied", {"error": str(error)})
        except Exception as error:
            LOG.exception("Action failed: %s", action)
            self.acknowledge(command_id, "failed", {"error": str(error)})

    def _get_action_executor(self) -> concurrent.futures.ThreadPoolExecutor:
        executor: concurrent.futures.ThreadPoolExecutor | None = getattr(self, "_action_executor", None)
        if executor is None:
            executor = concurrent.futures.ThreadPoolExecutor(
                max_workers=8,
                thread_name_prefix="desktop-action",
            )
            self._action_executor = executor
        return executor

    def _shutdown_action_executor(self) -> None:
        executor: Any = getattr(self, "_action_executor", None)
        self._action_pending_sem: Any = None
        if executor is not None:
            self._action_executor = None
            executor.shutdown(wait=False, cancel_futures=True)

    def process_command(self, command: Any) -> None:
        parsed = parse_and_validate_command(
            command,
            topic=TOPIC_COMMAND,
            acknowledge=self.acknowledge,
            remember_command=lambda cid: self.remember_command(cid),
            max_id_len=80,
            log=LOG,
            label="command",
            return_expires=True,
        )
        if parsed is None:
            return
        parsed_any: Any = parsed
        command_id, action, args, expires = parsed_any
        LOG.info("Executing action=%s id=%s", action, command_id)
        pending_sem = get_bounded_pending_semaphore(self, 48)
        submit_command_with_deadline(
            self._get_action_executor(),
            self.execute_action,
            command_id,
            action,
            args,
            expires,
            acknowledge=self.acknowledge,
            pending_sem=pending_sem,
            on_busy=lambda cid: forget_command_id(self, cid, log=LOG),
            log=LOG,
            label=f"desktop action={action}",
        )
