"""Subprocess control, network probe, and CLI runner helpers for stealth_guard."""

from __future__ import annotations

import argparse
import json
import logging
import signal
import socket
import subprocess
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

LOG = logging.getLogger("stealth_guard")


def check_network_connectivity(timeout: float = 2.0) -> bool:
    """Check whether network is reachable via TCP socket probe."""
    probes = (("1.1.1.1", 443), ("8.8.8.8", 443), ("77.88.8.8", 443))
    for host, port in probes:
        sock = None
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(timeout)
            sock.connect((host, port))
            return True
        except OSError:
            continue
        finally:
            if sock is not None:
                try:
                    sock.close()
                except OSError as exc:
                    LOG.debug("Socket close failed: %s", exc)
    return False


def stop_overlay_process(proc: subprocess.Popen[bytes]) -> None:
    """Gracefully stop overlay subprocess via stdin, escalating to terminate/kill."""
    if proc.stdin:
        try:
            proc.stdin.write(b"stop\n")
            proc.stdin.flush()
        except OSError as exc:
            LOG.debug("Stealth stdin stop write skipped: %s", exc)
        try:
            proc.stdin.close()
        except OSError as exc:
            LOG.debug("Stealth stdin close skipped: %s", exc)
    try:
        proc.wait(timeout=2.0)
        return
    except Exception:
        LOG.debug("Stealth process did not exit gracefully; escalating")
    try:
        proc.terminate()
        proc.wait(timeout=1.0)
    except Exception:
        try:
            proc.kill()
            proc.wait(timeout=1.0)
        except Exception as exc:
            LOG.debug("Stealth process force kill failed: %s", exc)


def read_last_exit_reason(exit_reason_file: Path, *, max_age_sec: float = 60.0) -> str:
    """Read persistent exit reason recorded by stealth overlay process."""
    try:
        if exit_reason_file.exists():
            data = json.loads(exit_reason_file.read_text(encoding="utf-8"))
            ts = float(data.get("timestamp", 0))
            if time.time() - ts < max_age_sec:
                return str(data.get("reason", "local_hotkey"))
    except Exception as err:
        LOG.debug("Error reading stealth exit reason: %s", err)
    return "local_hotkey"


def run_stealth_main(overlay_cls: type[Any], log_dir: Path, logger: logging.Logger) -> None:
    """Parse CLI args, configure rotating log file, install signal handlers, and run overlay."""
    parser = argparse.ArgumentParser(description="Stealth Blackout Guard")
    parser.add_argument("--hotkey", default="Ctrl+Alt+Shift+Escape", help="Secret exit hotkey")
    parser.add_argument("--timeout", type=float, default=14400.0, help="Watchdog timeout in seconds")
    parser.add_argument("--offline-timeout", type=float, default=600.0, help="Offline network emergency timeout in seconds")
    args = parser.parse_args()

    log_format = "%(asctime)s [%(levelname)s] %(message)s"
    logging.basicConfig(level=logging.INFO, format=log_format)
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(
            log_dir / "stealth-guard.log", maxBytes=10 * 1024 * 1024, backupCount=5, encoding="utf-8",
        )
    except OSError:
        logger.exception("Failed to open stealth guard log file")
    else:
        file_handler.setFormatter(logging.Formatter(log_format))
        logger.addHandler(file_handler)

    overlay = overlay_cls(
        hotkey=args.hotkey,
        timeout_seconds=args.timeout,
        offline_timeout_seconds=args.offline_timeout,
    )

    def sig_handler(signum: int, frame: Any) -> None:
        overlay.stop(reason="signal")

    signal.signal(signal.SIGINT, sig_handler)
    signal.signal(signal.SIGTERM, sig_handler)
    overlay.run()


def run_network_probe_loop(overlay: Any, user32_mod: Any, logger: logging.Logger) -> None:
    """Monitor connectivity and exit overlay cleanly after prolonged offline timeout."""
    while not overlay._stopped.is_set():
        if overlay.offline_timeout_seconds > 0:
            online = check_network_connectivity(timeout=2.0)
            now = time.time()
            if not online:
                if overlay._offline_start_time is None:
                    overlay._offline_start_time = now
                    logger.warning(
                        "StealthOverlay: Network offline detected. Emergency watchdog started (%ds timeout)",
                        int(overlay.offline_timeout_seconds),
                    )
                elif now - overlay._offline_start_time >= overlay.offline_timeout_seconds:
                    elapsed = now - overlay._offline_start_time
                    logger.warning(
                        "StealthOverlay: Network offline for %.1f minutes. Emergency watchdog triggered: blanking display and exiting.",
                        elapsed / 60.0,
                    )
                    try:
                        user32_mod.SendMessageTimeoutW(0xFFFF, 0x0112, 0xF170, 2, 0x0002, 1000, None)
                    except Exception as exc:
                        logger.debug("DPMS blank retry skipped: %s", exc)
                    overlay.stop(reason="network_offline")
                    break
            elif overlay._offline_start_time is not None:
                logger.info("StealthOverlay: Network connection restored. Resetting watchdog.")
                overlay._offline_start_time = None
        overlay._stopped.wait(10.0)
