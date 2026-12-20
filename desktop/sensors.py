"""Hardware sensor helper for reading elevated sensor snapshots."""

from __future__ import annotations

import json
import logging
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from core.runtime_config import get_env
from desktop.constants import BASE_DIR

LOG = logging.getLogger("pc-control-agent")


class SensorHelper:
    def __init__(self, executable: Path):
        self.executable = executable
        self.process: subprocess.Popen[str] | None = None
        self.latest: list[dict[str, Any]] = []
        self.latest_updated_at: float | None = None
        self._exit_logged = False
        self.lock = threading.Lock()

    def start(self):
        if not self.executable.exists():
            LOG.warning("Sensor helper is not installed")
            return

        try:
            self.process = subprocess.Popen(
                [str(self.executable)],
                cwd=str(self.executable.parent),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            threading.Thread(
                target=self._read_stdout,
                name="sensor-reader",
                daemon=True,
            ).start()
            threading.Thread(
                target=self._read_stderr,
                name="sensor-errors",
                daemon=True,
            ).start()
            LOG.info("Hardware sensor helper started")
        except Exception:
            LOG.exception("Could not start hardware sensor helper")

    def _read_stdout(self):
        try:
            proc = self.process
            if proc is None or proc.stdout is None:
                return
            for line in proc.stdout:
                try:
                    sensors = json.loads(line)
                    if isinstance(sensors, list):
                        with self.lock:
                            self.latest = sensors
                            self.latest_updated_at = time.monotonic()
                except json.JSONDecodeError:
                    LOG.warning("Invalid sensor helper output")
        except (ValueError, OSError):
            pass

    def _read_stderr(self):
        try:
            proc = self.process
            if proc is None or proc.stderr is None:
                return
            for line in proc.stderr:
                LOG.warning("Sensor helper: %s", line.rstrip())
        except (ValueError, OSError):
            pass

    def _find_admin_snapshot(self) -> Path:
        candidates = [
            BASE_DIR / "data" / "admin-sensors.json",
            self.executable.parent / "admin-sensors.json",
            BASE_DIR / "hardware" / "admin-sensors.json",
        ]
        program_data = get_env("PROGRAMDATA") or get_env("ALLUSERSPROFILE")
        if program_data:
            candidates.append(Path(program_data) / "PCControl" / "admin-sensors.json")
        existing = []
        for candidate in candidates:
            try:
                if candidate.exists():
                    existing.append((candidate.stat().st_mtime, candidate))
            except OSError:
                continue
        if existing:
            return max(existing, key=lambda item: item[0])[1]
        return BASE_DIR / "data" / "admin-sensors.json"

    def snapshot(self):
        target = self._find_admin_snapshot()
        for attempt in range(3):
            try:
                age = time.time() - target.stat().st_mtime
                if age < 15:
                    data = json.loads(target.read_text(encoding="utf-8"))
                    if isinstance(data, list):
                        return data
                break
            except FileNotFoundError:
                break
            except PermissionError:
                if attempt < 2:
                    time.sleep(0.1)
                    continue
                break
            except OSError:
                break
            except Exception:
                LOG.exception("Could not read elevated sensor snapshot")
                break

        with self.lock:
            if self.process and self.process.poll() is not None:
                if not self._exit_logged:
                    LOG.debug("SensorHelper process exited with code %s", self.process.poll())
                    self._exit_logged = True
            if self.latest_updated_at is not None and (time.monotonic() - self.latest_updated_at) > 60.0:
                return []
            return list(self.latest)

    def stop(self):
        with self.lock:
            proc = self.process
            self.process = None
        if proc is None:
            return
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2)
        except (OSError, subprocess.SubprocessError) as exc:
            LOG.debug("Sensor process stop failed: %s", exc)
        finally:
            for stream in (getattr(proc, "stdout", None), getattr(proc, "stderr", None)):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError as exc:
                        LOG.debug("Sensor stream close failed: %s", exc)
