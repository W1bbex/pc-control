"""Action execution and command validation mixin for desktop agent."""

import concurrent.futures
import ctypes
import logging
import os
import subprocess
import time

from core.process_utils import run_shell_command
from desktop.codex_launch import diagnose_codex_launch
from desktop.constants import BASE_DIR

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
                if not ctypes.windll.user32.LockWorkStation():
                    raise RuntimeError("LockWorkStation() returned 0")
                self.acknowledge(command_id, "executed")
                return

            if action == "sleep":
                try:
                    self.mqtt.publish("pc/main/command", f"LED_OFF|agent-sleep-{int(time.time())}|{int(time.time())+30}", qos=1)
                except Exception:
                    pass
                # Send ACK before SetSuspendState because sleep freezes the OS and drops TCP immediately.
                self.acknowledge(command_id, "executed")
                time.sleep(1)
                ctypes.windll.powrprof.SetSuspendState(False, False, False)
                return

            if action == "hibernate":
                try:
                    self.mqtt.publish("pc/main/command", f"LED_OFF|agent-hib-{int(time.time())}|{int(time.time())+30}", qos=1)
                except Exception:
                    pass
                # Send ACK before shutdown /h because hibernation tears down network interfaces immediately.
                self.acknowledge(command_id, "executed")
                time.sleep(1)
                subprocess.Popen(["shutdown.exe", "/h"])
                return

            if action == "shutdown":
                subprocess.Popen(
                    [
                        "shutdown.exe",
                        "/s",
                        "/t",
                        "5",
                        "/c",
                        "PC CONTROL: удалённое выключение",
                    ]
                )
                try:
                    self.mqtt.publish("pc/main/command", f"LED_OFF|agent-shut-{int(time.time())}|{int(time.time())+30}", qos=1)
                except Exception:
                    pass
                self.acknowledge(command_id, "executed")
                return

            if action == "restart":
                subprocess.Popen(
                    [
                        "shutdown.exe",
                        "/r",
                        "/t",
                        "5",
                        "/c",
                        "PC CONTROL: удалённая перезагрузка",
                    ]
                )
                try:
                    self.mqtt.publish("pc/main/command", f"LED_OFF|agent-rst-{int(time.time())}|{int(time.time())+30}", qos=1)
                except Exception:
                    pass
                self.acknowledge(command_id, "executed")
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

            if action == "kill_process":
                self.acknowledge(
                    command_id,
                    "executed",
                    self.kill_process(args.get("name", "")),
                )
                return

            if action == "kill_pid":
                self.acknowledge(
                    command_id,
                    "executed",
                    self.kill_process_by_pid(args.get("pid")),
                )
                return

            if action == "restart_service":
                self.acknowledge(
                    command_id,
                    "executed",
                    self.restart_service(args.get("service")),
                )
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

            if action in ("cmd", "exec", "powershell"):
                cmd_text = args.get("command") or args.get("cmd") or ""
                use_ps = action == "powershell" or args.get("shell") == "powershell"
                raw_to = args.get("timeout")
                timeout_s = max(1, min(int(raw_to if raw_to is not None else 60), 300))
                cwd = args.get("cwd") or os.environ.get("USERPROFILE") or "C:\\"

                code, stdout, stderr = run_shell_command(
                    cmd_text,
                    use_ps=use_ps,
                    timeout_s=timeout_s,
                    cwd=cwd,
                )

                self.acknowledge(
                    command_id,
                    "executed" if code == 0 else "failed",
                    {
                        "stdout": stdout,
                        "stderr": stderr,
                        "exit_code": code,
                        "command": cmd_text,
                        "shell": "powershell" if use_ps else "cmd",
                    },
                )
                return

            if action == "antigravity_list":
                accounts = self.antigravity_manager.list_accounts()
                active = self.antigravity_manager.get_active_account()
                self.acknowledge(
                    command_id,
                    "executed",
                    {
                        "accounts": accounts,
                        "active": active,
                        "is_running": self.antigravity_manager.is_ide_running(),
                    },
                )
                return

            if action == "antigravity_switch":
                acc_id = args.get("account_id")
                restart = bool(args.get("restart", True))
                if acc_id == "auto":
                    best = self.antigravity_manager.find_best_account()
                    if not best:
                        self.acknowledge(command_id, "failed", {"error": "Нет доступных аккаунтов с остатком квоты"})
                        return
                    acc_id = best["id"]

                res = self.antigravity_manager.switch_account(acc_id, restart_ide=restart)
                self.acknowledge(command_id, "executed", res)
                return

            if action == "antigravity_restart":
                was_running = self.antigravity_manager.is_ide_running()
                if was_running:
                    self.antigravity_manager.kill_ide()
                try:
                    restarted = bool(self.antigravity_manager.launch_ide())
                except Exception as err:
                    self.acknowledge(
                        command_id,
                        "failed",
                        {"success": False, "restarted": False, "error": str(err)},
                    )
                    return
                if not restarted:
                    self.acknowledge(
                        command_id,
                        "failed",
                        {"success": False, "restarted": False, "error": "Failed to launch Antigravity IDE"},
                    )
                    return
                self.acknowledge(
                    command_id,
                    "executed",
                    {"success": True, "restarted": True},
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
                bundle = self.antigravity_manager.export_accounts(dest_path=EXPORT_PATH)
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
        if executor is not None:
            self._action_executor = None
            executor.shutdown(wait=False, cancel_futures=True)

    def process_command(self, command):
        if not isinstance(command, dict):
            LOG.warning("Ignoring non-object command payload")
            return
        raw_id = command.get("id")
        command_id = str(raw_id).strip() if raw_id is not None else ""
        if not command_id or len(command_id) > 80:
            LOG.warning("Ignoring command with invalid or missing id: %r", command_id)
            return
        raw_action = command.get("action")
        action = str(raw_action) if raw_action is not None else ""
        try:
            raw_exp = command.get("expires")
            expires = int(raw_exp if raw_exp is not None else 0)
        except (TypeError, ValueError):
            LOG.warning("Ignoring command with invalid expiry: %s", command_id)
            if command_id and len(command_id) <= 80:
                self.acknowledge(command_id, "invalid_command")
            return
        args = command.get("args") or {}
        if not isinstance(args, dict):
            LOG.warning("Ignoring command with invalid args: %s", command_id)
            if command_id and len(command_id) <= 80:
                self.acknowledge(command_id, "invalid_command")
            return
        now = int(time.time())

        if expires < now - 30 or expires > now + 300:
            self.acknowledge(command_id, "expired")
            return
        try:
            accepted = self.remember_command(command_id)
        except OSError:
            self.acknowledge(command_id, "failed", {"error": "state_persistence_failed"})
            return
        if not accepted:
            self.acknowledge(command_id, "duplicate_ignored")
            return

        LOG.info("Executing action=%s id=%s", action, command_id)
        self._get_action_executor().submit(self.execute_action, command_id, action, args)
