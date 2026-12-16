"""Action execution and command validation mixin for desktop agent."""

import concurrent.futures
import ctypes
import logging
import os
import subprocess
import time
from ctypes import wintypes

from core.agent_common import (
    execute_common_agent_action,
    get_bounded_pending_semaphore,
    parse_and_validate_command,
    submit_command_with_deadline,
    suspend_windows_system,
)
from desktop.codex_launch import diagnose_codex_launch
from desktop.constants import BASE_DIR, TOPIC_COMMAND

LOG = logging.getLogger("pc-control-agent")
EXPORT_PATH = BASE_DIR / "data" / "exports" / "antigravity-accounts.json"


class ActionDispatcherMixin:
    """Dispatches incoming remote MQTT commands to corresponding handlers."""

    def execute_action(self, command_id, action, args):
        try:
            if action == "diagnose_codex_launch":
                variant = str(args.get("variant", ""))
                try:
                    raw_chatgpt = self.config.get("apps", {}).get("ChatGPT", "")
                    chatgpt_path = raw_chatgpt if isinstance(raw_chatgpt, str) else (raw_chatgpt[0] if isinstance(raw_chatgpt, list) and raw_chatgpt else str(raw_chatgpt or ""))
                    result = diagnose_codex_launch(variant, chatgpt_path, self._has_visible_window)
                except (OSError, ValueError) as error:
                    LOG.exception("Codex diagnostic variant %s failed", variant)
                    result = {"codex_diagnostic": True, "variant": variant, "state": "error", "error": str(error)}
                self.acknowledge(command_id, "executed", result)
                return

            if action == "telemetry":
                data = self.collect_telemetry()
                self.acknowledge(command_id, "executed", data)
                return

            if action == "top_processes":
                self.acknowledge(
                    command_id,
                    "executed",
                    {"processes": self.top_processes()},
                )
                return

            if action == "screenshot":
                data = self.make_screenshot(command_id)
                self.acknowledge(command_id, "executed", data)
                return

            if action == "lock":
                lock_fn = ctypes.windll.user32.LockWorkStation
                try:
                    lock_fn.argtypes = []
                    lock_fn.restype = wintypes.BOOL
                except (AttributeError, TypeError):
                    pass
                if not lock_fn():
                    raise RuntimeError("LockWorkStation() returned 0")
                self.acknowledge(command_id, "executed")
                return

            def _pre_suspend_led(act_name):
                tag = {"sleep": "sleep", "hibernate": "hib", "shutdown": "shut", "restart": "rst"}.get(act_name, act_name)
                try:
                    self.mqtt.publish("pc/main/command", f"LED_OFF|agent-{tag}-{int(time.time())}|{int(time.time())+30}", qos=1)
                except Exception:
                    pass

            if execute_common_agent_action(
                command_id,
                action,
                args,
                acknowledge=self.acknowledge,
                pre_suspend_cb=_pre_suspend_led,
                kill_process_fn=lambda name: self.kill_process(name),
                kill_pid_fn=lambda pid: self.kill_process_by_pid(pid),
                restart_service_fn=lambda svc: self.restart_service(svc),
                default_cwd=os.environ.get("USERPROFILE") or "C:\\",
                shutdown_comment="PC CONTROL: удалённое выключение",
                restart_comment="PC CONTROL: удалённая перезагрузка",
                popen_fn=subprocess.Popen,
                sleep_fn=time.sleep,
                suspend_fn=suspend_windows_system,
            ):
                return

            if action == "launch_app":
                def report_progress(data):
                    self.acknowledge(command_id, "progress", data)

                raw_ws = args.get("workspace_id")
                ws_id = (str(raw_ws).strip() if raw_ws is not None else "") or command_id
                res = self.launch_app(
                    args.get("app"),
                    workspace_id=ws_id,
                    progress_callback=report_progress,
                    vpn=args.get("vpn"),
                    **({"connect_vpn": False} if args.get("connect_vpn") is False else {}),
                )
                if isinstance(res, dict) and (res.get("cancelled") or res.get("success") is False):
                    status = "cancelled" if res.get("cancelled") else "failed"
                    self.acknowledge(command_id, status, res)
                else:
                    self.acknowledge(command_id, "executed", res)
                return

            if action == "cancel_workspace":
                raw_cancel_ws = args.get("workspace_id")
                self.acknowledge(
                    command_id,
                    "executed",
                    self.cancel_workspace(str(raw_cancel_ws) if raw_cancel_ws is not None else ""),
                )
                return

            if action == "minimize_all":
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
                return

            if action == "screen_off":
                self.acknowledge(
                    command_id,
                    "executed",
                    self.turn_off_displays(),
                )
                return

            if action in ("stealth_mode", "blackout_mode"):
                state = args.get("state", "toggle")
                res = self.handle_stealth_action(
                    state=state,
                    hotkey=args.get("hotkey"),
                    timeout=args.get("timeout"),
                )
                ack_status = "failed" if isinstance(res, dict) and res.get("stealth") == "failed" else "executed"
                self.acknowledge(command_id, ack_status, res)
                return

            if action == "volume":
                data = self.set_volume(
                    percent=args.get("percent"),
                    mute=args.get("mute"),
                    toggle=bool(args.get("toggle", False)),
                )
                ack_status = "executed" if data is not None else "failed"
                self.acknowledge(command_id, ack_status, data or {"error": "set_volume_failed"})
                return

            if action in {"press_esc", "send_key_esc", "send_key"}:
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
                return

            if action == "antigravity_list":
                svc = getattr(self, "antigravity_service", None) or getattr(self, "antigravity_manager", None)
                live = bool(args.get("live", False)) if isinstance(args, dict) else False
                self.acknowledge(command_id, "executed", svc.get_overview(refresh_live=live))
                return

            if action == "antigravity_switch":
                svc = getattr(self, "antigravity_service", None) or getattr(self, "antigravity_manager", None)
                acc_id = args.get("account_id") if isinstance(args, dict) else None
                target = args.get("target") if isinstance(args, dict) else None
                restart = bool(args.get("restart", True)) if isinstance(args, dict) else True
                res = svc.switch_account(acc_id or "auto", target=target, restart_ide=restart)
                self.acknowledge(command_id, "executed", res)
                return

            if action == "antigravity_warmup":
                svc = getattr(self, "antigravity_service", None) or getattr(self, "antigravity_manager", None)
                target_email = args.get("email") if isinstance(args, dict) else None
                res = svc.run_warmup(target_email=target_email)
                self.acknowledge(
                    command_id,
                    "executed" if res.get("success") else "failed",
                    res,
                )
                return

            if action == "antigravity_settings":
                svc = getattr(self, "antigravity_service", None) or getattr(self, "antigravity_manager", None)
                key = str(args.get("key") or "") if isinstance(args, dict) else ""
                val = args.get("value") if isinstance(args, dict) else None
                res = svc.update_setting(key, val)
                self.acknowledge(command_id, "executed", res)
                return

            if action == "antigravity_restart":
                svc = getattr(self, "antigravity_service", None) or getattr(self, "antigravity_manager", None)
                res = svc.restart_ide()
                self.acknowledge(
                    command_id,
                    "executed" if res.get("restarted") else "failed",
                    res,
                )
                return

            if action in ("heal_antigravity", "fix_antigravity", "antigravity_heal"):
                raw_attempts = args.get("attempts") if isinstance(args, dict) else None
                attempts = int(raw_attempts if raw_attempts is not None else 3)
                res = self.heal_vpn_and_antigravity(attempts=attempts)
                self.acknowledge(
                    command_id,
                    "executed" if res.get("success") else "failed",
                    res,
                )
                return

            if action == "antigravity_export":
                svc = getattr(self, "antigravity_service", None) or getattr(self, "antigravity_manager", None)
                bundle = svc.export_accounts(dest_path=EXPORT_PATH)
                self.acknowledge(
                    command_id,
                    "executed",
                    {"accounts_count": len(bundle.get("accounts", [])), "exported_at": bundle.get("exported_at"), "export_path": str(EXPORT_PATH)},
                )
                return

            self.acknowledge(command_id, "unknown_action")

        except PermissionError as error:
            LOG.warning("Permission denied for %s: %s", action, error)
            self.acknowledge(command_id, "permission_denied", {"error": str(error)})
        except Exception as error:
            LOG.exception("Action failed: %s", action)
            self.acknowledge(command_id, "failed", {"error": str(error)})

    def _get_action_executor(self):
        executor = getattr(self, "_action_executor", None)
        if executor is None:
            executor = concurrent.futures.ThreadPoolExecutor(
                max_workers=8,
                thread_name_prefix="desktop-action",
            )
            self._action_executor = executor
        return executor

    def _shutdown_action_executor(self):
        executor = getattr(self, "_action_executor", None)
        self._action_pending_sem = None
        if executor is not None:
            self._action_executor = None
            executor.shutdown(wait=False, cancel_futures=True)

    def process_command(self, command):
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
        command_id, action, args, expires = parsed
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
            log=LOG,
            label=f"desktop action={action}",
        )
