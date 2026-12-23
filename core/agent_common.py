#!/usr/bin/env python3
"""Shared lifecycle, MQTT setup, validation, and action helpers for desktop and system agents."""

from __future__ import annotations

import ctypes
import logging
import ssl
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from ctypes import wintypes
from typing import Any

import certifi
import paho.mqtt.client as mqtt
from paho.mqtt.enums import CallbackAPIVersion

from core.command_auth import verify_command_signature
from core.process_utils import run_shell_command

LOG = logging.getLogger("pc-control-agent.common")


def stop_mqtt_client_safely(client: Any) -> None:
    """Stop loop and disconnect an existing paho-mqtt client without raising."""
    if not client:
        return
    try:
        client.loop_stop()
    except Exception as exc:
        LOG.debug("MQTT loop_stop failed during cleanup: %s", exc)
    try:
        client.disconnect()
    except Exception as exc:
        LOG.debug("MQTT disconnect failed during cleanup: %s", exc)


def build_paho_mqtt_client(
    mqtt_cfg: dict[str, Any],
    *,
    client_id: str,
    will_topic: str,
    will_payload: str,
    on_connect: Any,
    on_disconnect: Any,
    on_message: Any,
    default_client_cls: Any = mqtt.Client,
    fallback_client_cls: Any = None,
    old_client: Any = None,
) -> Any:
    """Create and configure a TLS-enabled paho-mqtt client with optional fallback IP."""
    stop_mqtt_client_safely(old_client)
    fallback_ip = mqtt_cfg.get("fallback_ip")
    client_class = fallback_client_cls if (fallback_ip and fallback_client_cls is not None) else default_client_cls
    fallback_options = {"fallback_ip": fallback_ip} if fallback_ip else {}
    client = client_class(
        CallbackAPIVersion.VERSION2,
        client_id=client_id,
        clean_session=True,
        protocol=mqtt.MQTTv311,
        **fallback_options,
    )
    mqtt_user = mqtt_cfg.get("username", "")
    mqtt_pw = mqtt_cfg.get("password", "")
    if mqtt_user:
        client.username_pw_set(mqtt_user, mqtt_pw)
    client.tls_set(
        ca_certs=certifi.where(),
        tls_version=ssl.PROTOCOL_TLS_CLIENT,
    )
    client.reconnect_delay_set(1, 30)
    client.will_set(will_topic, payload=will_payload, qos=1, retain=True)
    client.on_connect = on_connect
    client.on_disconnect = on_disconnect
    client.on_message = on_message
    return client


def ensure_mqtt_thread(
    agent: Any,
    *,
    setup_fn: Callable[[], Any],
    connect_fn: Callable[..., Any],
    label: str,
    log: logging.Logger = LOG,
    retry_interval: float = 10.0,
    timeout_per_attempt: int = 5,
) -> None:
    """Restart the paho-mqtt network loop thread if it died, rate-limited by retry_interval."""
    mqtt_client = getattr(agent, "mqtt", None)
    mqtt_thread = getattr(mqtt_client, "_thread", None) if mqtt_client is not None else None
    if mqtt_thread is not None and mqtt_thread.is_alive():
        return

    agent.mqtt_online = False
    now = time.time()
    last_attempt = getattr(agent, "_last_reconnect_attempt", 0.0)
    if now - last_attempt < retry_interval:
        return

    agent._last_reconnect_attempt = now
    log.warning("%s MQTT loop thread died! Resurrecting MQTT client...", label)
    try:
        setup_fn()
        if connect_fn(max_attempts=1, timeout_per_attempt=timeout_per_attempt):
            agent.mqtt.loop_start()
            log.info("%s MQTT loop restarted successfully", label)
    except Exception:
        agent.mqtt_online = False
        log.exception("Failed to recover MQTT in %s ensure_mqtt_connection", label.lower())


def _parse_command_envelope(
    command: Any,
    *,
    acknowledge: Callable[..., Any],
    max_id_len: int,
    log: logging.Logger,
    label: str,
) -> tuple[str, str, dict[str, Any], int] | None:
    if not isinstance(command, dict):
        log.warning("Ignoring non-object %s payload", label)
        return None
    raw_id = command.get("id")
    command_id = str(raw_id).strip() if raw_id is not None else ""
    raw_action = command.get("action")
    action = str(raw_action) if raw_action is not None else ""
    try:
        raw_exp = command.get("expires")
        if isinstance(raw_exp, bool):
            raise TypeError("bool expires")
        expires = int(raw_exp if raw_exp is not None else 0)
    except (TypeError, ValueError, OverflowError):
        log.warning("Ignoring %s with invalid expiry: %s", label, command_id)
        if command_id and len(command_id) <= max_id_len:
            acknowledge(command_id, "invalid_command")
        return None
    raw_args = command.get("args")
    args = {} if raw_args is None else raw_args
    if not isinstance(args, dict):
        log.warning("Ignoring %s with invalid args: %s", label, command_id)
        if command_id and len(command_id) <= max_id_len:
            acknowledge(command_id, "invalid_command")
        return None
    if not command_id or len(command_id) > max_id_len:
        log.warning("Ignoring %s with invalid or missing id: %r", label, command_id)
        return None
    return command_id, action, args, expires


def parse_and_validate_command(
    command: Any,
    *,
    topic: str,
    acknowledge: Callable[..., Any],
    remember_command: Callable[[str], bool],
    max_id_len: int = 80,
    log: logging.Logger = LOG,
    label: str = "command",
    return_expires: bool = False,
) -> tuple[str, str, dict[str, Any]] | tuple[str, str, dict[str, Any], int] | None:
    """Validate envelope, expiry, args schema, and idempotency for incoming MQTT commands.

    Returns ``(command_id, action, args)`` (or 4-tuple with ``expires`` when
    ``return_expires=True``) when ready for execution, or ``None`` if ignored/rejected.
    """
    parsed = _parse_command_envelope(
        command,
        acknowledge=acknowledge,
        max_id_len=max_id_len,
        log=log,
        label=label,
    )
    if parsed is None:
        return None
    command_id, action, args, expires = parsed

    sig_ok, sig_reason = verify_command_signature(command, topic=topic)
    if not sig_ok:
        log.warning("Rejecting %s id=%s: HMAC verification failed (%s)", label, command_id, sig_reason)
        acknowledge(command_id, "invalid_signature", {"error": sig_reason})
        return None

    now = int(time.time())
    if expires < now - 30 or expires > now + 300:
        acknowledge(command_id, "expired")
        return None
    try:
        accepted = remember_command(command_id)
    except OSError:
        acknowledge(command_id, "failed", {"error": "state_persistence_failed"})
        return None
    if not accepted:
        acknowledge(command_id, "duplicate_ignored")
        return None

    if return_expires:
        return command_id, action, args, expires
    return command_id, action, args


_PENDING_SEM_INIT_LOCK = threading.Lock()


def get_bounded_pending_semaphore(
    owner: Any,
    capacity: int,
    attr_name: str = "_action_pending_sem",
) -> threading.BoundedSemaphore:
    """Return per-instance BoundedSemaphore, lazily initialized for __new__ mocks."""
    sem = getattr(owner, attr_name, None)
    if sem is None:
        with _PENDING_SEM_INIT_LOCK:
            sem = getattr(owner, attr_name, None)
            if sem is None:
                sem = threading.BoundedSemaphore(capacity)
                setattr(owner, attr_name, sem)
    return sem


def forget_command_id(owner: Any, command_id: str, *, log: logging.Logger = LOG) -> None:
    """Best-effort rollback of a deduplication ID when rejected before execution (e.g. queue busy)."""
    lock = getattr(owner, "state_lock", None)
    if lock is None:
        return
    with lock:
        processed = getattr(owner, "processed_ids", None)
        if not isinstance(processed, list) or command_id not in processed:
            return
        owner.processed_ids = [cid for cid in processed if cid != command_id]
        save_fn = getattr(owner, "save_state", None)
        if callable(save_fn):
            try:
                save_fn()
            except OSError as exc:
                log.warning("Failed persisting rollback of command_id=%s: %s", command_id, exc)


def submit_command_with_deadline(
    executor: Any,
    execute_fn: Callable[..., Any],
    command_id: str,
    action: str,
    args: dict[str, Any],
    expires: int | float,
    *,
    acknowledge: Callable[..., Any],
    pending_sem: threading.BoundedSemaphore | None = None,
    on_busy: Callable[[str], None] | None = None,
    log: logging.Logger = LOG,
    label: str = "action",
) -> bool:
    """Enqueue an action only when capacity permits and drop it if TTL expires while queued."""
    if pending_sem is not None and not pending_sem.acquire(blocking=False):
        log.warning("Rejecting %s id=%s: pending queue is full", label, command_id)
        if on_busy is not None:
            on_busy(command_id)
        acknowledge(command_id, "busy", {"error": "action_queue_full"})
        return False

    def _run() -> None:
        try:
            if time.time() > expires:
                log.warning("Dropping queued %s id=%s: expired while waiting in executor", label, command_id)
                acknowledge(command_id, "expired")
                return
            execute_fn(command_id, action, args)
        finally:
            if pending_sem is not None:
                pending_sem.release()

    try:
        executor.submit(_run)
        return True
    except Exception:
        if pending_sem is not None:
            pending_sem.release()
        raise


def execute_shell_action(action: str, args: dict[str, Any], default_cwd: str) -> tuple[str, dict[str, Any]]:
    """Run remote cmd/powershell command and return ACK (status, payload)."""
    cmd_text = args.get("command") or args.get("cmd") or ""
    use_ps = action == "powershell" or args.get("shell") == "powershell"
    raw_to = args.get("timeout")
    try:
        parsed_to = 60 if raw_to is None or isinstance(raw_to, bool) else int(raw_to)
    except (TypeError, ValueError, OverflowError):
        parsed_to = 60
    timeout_s = max(1, min(parsed_to, 300))
    cwd = args.get("cwd") or default_cwd

    code, stdout, stderr = run_shell_command(
        cmd_text,
        use_ps=use_ps,
        timeout_s=timeout_s,
        cwd=cwd,
    )
    return (
        "executed" if code == 0 else "failed",
        {
            "stdout": stdout,
            "stderr": stderr,
            "exit_code": code,
            "command": cmd_text,
            "shell": "powershell" if use_ps else "cmd",
        },
    )


def suspend_windows_system() -> bool:
    """Invoke Win32 SetSuspendState(False, False, False) with exact ABI types."""
    if sys.platform != "win32":
        return False
    powrprof = ctypes.windll.powrprof
    powrprof.SetSuspendState.argtypes = [wintypes.BOOLEAN, wintypes.BOOLEAN, wintypes.BOOLEAN]
    powrprof.SetSuspendState.restype = wintypes.BOOLEAN
    return bool(powrprof.SetSuspendState(False, False, False))


def _decode_process_output(raw: Any) -> str:
    """Decode subprocess stdout/stderr across UTF-8 and Windows OEM codepages."""
    if raw is None:
        return ""
    if isinstance(raw, str):
        return raw.strip()
    if not isinstance(raw, (bytes, bytearray)):
        return ""
    data = bytes(raw)
    for enc in ("utf-8", "cp866"):
        try:
            return data.decode(enc).strip()
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace").strip()


def _wait_shutdown_process(proc: Any, *, use_pipes: bool, timeout: float) -> tuple[int | None, str, str]:
    if use_pipes:
        out, err = proc.communicate(timeout=timeout)
        return getattr(proc, "returncode", None), _decode_process_output(out), _decode_process_output(err)
    rc = None
    wait_fn = getattr(proc, "wait", None)
    if callable(wait_fn):
        wait_res = wait_fn(timeout=timeout)
        if type(wait_res) is int:
            rc = wait_res
    if rc is None:
        raw_rc = getattr(proc, "returncode", None)
        if type(raw_rc) is int:
            rc = raw_rc
    return rc, "", ""


def _reap_timed_out_process(proc: Any, *, use_pipes: bool) -> None:
    kill_fn = getattr(proc, "kill", None)
    if callable(kill_fn):
        try:
            kill_fn()
        except OSError:
            pass
    reap_fn = getattr(proc, "communicate", None) if use_pipes else getattr(proc, "wait", None)
    if callable(reap_fn):
        try:
            reap_fn(timeout=1.0)
        except (OSError, subprocess.SubprocessError) as exc:
            LOG.debug("shutdown.exe reap failed after timeout: %s", exc)


def _execute_windows_shutdown_command(
    command_id: str,
    action: str,
    flag: str,
    comment: str,
    *,
    popen_fn: Any,
    pre_suspend_cb: Callable[..., Any],
    acknowledge: Callable[..., Any],
    timeout: float = 5.0,
) -> bool:
    """Run shutdown.exe /s or /r, verify exit code within timeout, then ACK."""
    cmd = ["shutdown.exe", flag, "/t", "5", "/c", comment]
    use_pipes = isinstance(popen_fn, type) and issubclass(popen_fn, subprocess.Popen)
    if use_pipes:
        kwargs: dict[str, Any] = {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE}
        no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        if no_window:
            kwargs["creationflags"] = no_window
        proc = popen_fn(cmd, **kwargs)
    else:
        proc = popen_fn(cmd)

    try:
        rc, stdout_text, stderr_text = _wait_shutdown_process(proc, use_pipes=use_pipes, timeout=timeout)
    except subprocess.TimeoutExpired:
        _reap_timed_out_process(proc, use_pipes=use_pipes)
        LOG.warning("shutdown.exe %s timed out after %.1fs for command %s", flag, timeout, command_id)
        acknowledge(
            command_id,
            "failed",
            {"exit_code": None, "error": f"shutdown.exe timed out after {timeout:.0f}s"},
        )
        return True

    if rc == 0:
        pre_suspend_cb(action)
        acknowledge(command_id, "executed")
        return True

    detail = stderr_text or stdout_text or f"shutdown.exe exited with code {rc}"
    LOG.warning("shutdown.exe %s failed (rc=%r) for command %s: %s", flag, rc, command_id, detail)
    acknowledge(
        command_id,
        "failed",
        {"exit_code": rc, "error": detail},
    )
    return True


def execute_common_agent_action(
    command_id: str,
    action: str,
    args: dict[str, Any],
    *,
    acknowledge: Callable[..., Any],
    pre_suspend_cb: Callable[..., Any],
    kill_process_fn: Callable[..., Any],
    kill_pid_fn: Callable[..., Any],
    restart_service_fn: Callable[..., Any],
    default_cwd: str,
    shutdown_comment: str = "PC CONTROL: remote system shutdown",
    restart_comment: str = "PC CONTROL: remote system restart",
    popen_fn: Any = subprocess.Popen,
    sleep_fn: Callable[[float], Any] = time.sleep,
    suspend_fn: Callable[[], bool] = suspend_windows_system,
) -> bool:
    """Handle power, process, service, and shell actions shared between desktop and system agents."""
    if action == "shutdown":
        return _execute_windows_shutdown_command(
            command_id,
            "shutdown",
            "/s",
            shutdown_comment,
            popen_fn=popen_fn,
            pre_suspend_cb=pre_suspend_cb,
            acknowledge=acknowledge,
        )

    if action == "restart":
        return _execute_windows_shutdown_command(
            command_id,
            "restart",
            "/r",
            restart_comment,
            popen_fn=popen_fn,
            pre_suspend_cb=pre_suspend_cb,
            acknowledge=acknowledge,
        )

    if action == "sleep":
        pre_suspend_cb("sleep")
        # Send ACK before SetSuspendState because sleep freezes the OS and drops TCP immediately.
        acknowledge(command_id, "executed")
        sleep_fn(1)
        if not suspend_fn():
            LOG.warning("SetSuspendState returned False for command %s", command_id)
        return True

    if action == "hibernate":
        pre_suspend_cb("hibernate")
        # Send ACK before shutdown /h because hibernation tears down networking immediately.
        acknowledge(command_id, "executed")
        sleep_fn(1)
        popen_fn(["shutdown.exe", "/h"])
        return True

    if action == "kill_process":
        acknowledge(command_id, "executed", kill_process_fn(args.get("name", "")))
        return True

    if action == "kill_pid":
        acknowledge(command_id, "executed", kill_pid_fn(args.get("pid")))
        return True

    if action == "restart_service":
        acknowledge(command_id, "executed", restart_service_fn(args.get("service")))
        return True

    if action in ("cmd", "exec", "powershell"):
        status, payload = execute_shell_action(action, args, default_cwd)
        acknowledge(command_id, status, payload)
        return True

    return False
