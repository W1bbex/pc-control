"""Behavioral tests for desktop.telemetry Win32 helpers and core.stealth_guard overlay."""

from __future__ import annotations

import io
import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from core import stealth_guard
from desktop.telemetry import TelemetryMixin

pytestmark = pytest.mark.windows


def test_telemetry_active_application_info_and_foreground_safe() -> None:
    obj = TelemetryMixin()
    obj.state_lock = threading.Lock()

    fake_user32 = MagicMock()
    fake_user32.GetForegroundWindow.return_value = 0
    fake_kernel32 = MagicMock()
    with patch("desktop.telemetry.ctypes.windll", create=True, new=SimpleNamespace(user32=fake_user32, kernel32=fake_kernel32)):
        assert obj.get_foreground_window_safe() is None
        name, _emoji, title = obj.get_active_application_info()
    assert name == "Рабочий стол" and title is None

    # Active window with pid, exe name, and title
    def _fill_pid(_hwnd, ptr):
        ptr._obj.value = 1234
        return 1

    fake_user32.GetForegroundWindow.return_value = 555
    fake_user32.GetWindowThreadProcessId.side_effect = _fill_pid
    fake_user32.GetWindowTextLengthW.return_value = 7
    fake_user32.GetWindowTextW.side_effect = lambda _h, buf, _n: setattr(buf, "value", "My File")
    fake_user32.GetClassNameW.side_effect = lambda _h, buf, _n: setattr(buf, "value", "Edit")
    fake_kernel32.OpenProcess.return_value = 99
    fake_kernel32.QueryFullProcessImageNameW.side_effect = lambda _h, _f, buf, _sz: (setattr(buf, "value", r"C:\Apps\Code.exe"), 1)[1]
    with patch("desktop.telemetry.ctypes.windll", create=True, new=SimpleNamespace(user32=fake_user32, kernel32=fake_kernel32)):
        name, _emoji, title = obj.get_active_application_info()
    assert name == "Code.exe" and title == "My File"
    fake_kernel32.CloseHandle.assert_called_once_with(99)


def test_stealth_overlay_stdin_network_watchdog_and_exit_reason(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    exit_file = tmp_path / "exit.json"
    monkeypatch.setattr(stealth_guard, "EXIT_REASON_FILE", exit_file)

    ov = stealth_guard.StealthOverlay(timeout_seconds=10.0, offline_timeout_seconds=5.0)
    ov._persist_exit_reason("watchdog_timeout", target_path=exit_file)
    saved = json.loads(exit_file.read_text(encoding="utf-8"))
    assert saved["reason"] == "watchdog_timeout"

    mgr = stealth_guard.StealthManager.__new__(stealth_guard.StealthManager)
    assert mgr.get_last_exit_reason() == "watchdog_timeout"

    # Stale timestamp falls back to local_hotkey
    exit_file.write_text(json.dumps({"reason": "old", "timestamp": time.time() - 600}), encoding="utf-8")
    assert mgr.get_last_exit_reason() == "local_hotkey"

    # _listen_stdin handles stop command
    ov._stopped.clear()
    with (
        patch.object(ov, "stop") as mock_stop,
        patch.object(stealth_guard.sys, "stdin", io.StringIO("stop\n")),
    ):
        ov._listen_stdin()
    mock_stop.assert_called_once_with(reason="remote_command")

    # _listen_stdin handles EOF
    with (
        patch.object(ov, "stop") as mock_stop_eof,
        patch.object(stealth_guard.sys, "stdin", io.StringIO("")),
    ):
        ov._listen_stdin()
    mock_stop_eof.assert_called_once_with(reason="stdin_eof")

    # _on_watchdog_timeout calls stop
    with patch.object(ov, "stop") as mock_wd:
        ov._on_watchdog_timeout()
    mock_wd.assert_called_once_with(reason="watchdog_timeout")

    # _periodic_guard quits root when stopped
    fake_root = MagicMock()
    ov._root = fake_root
    ov._stopped.set()
    ov._periodic_guard()
    fake_root.quit.assert_called_once()

    # _network_probe_loop triggers emergency stop after offline timeout
    ov._stopped.clear()
    ov._offline_start_time = time.time() - 60.0
    with (
        patch("core.stealth_guard.check_network_connectivity", return_value=False),
        patch("core.stealth_guard.user32", create=True) as fake_u32,
        patch.object(ov, "stop") as mock_net_stop,
    ):
        ov._network_probe_loop()
    fake_u32.SendMessageTimeoutW.assert_called_once()
    mock_net_stop.assert_called_once_with(reason="network_offline")


def test_stealth_guard_main_wiring(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(stealth_guard, "LOG_DIR", tmp_path)
    fake_ov = MagicMock()
    with (
        patch("core.stealth_guard.sys.argv", ["stealth_guard", "--timeout", "30", "--offline-timeout", "0"]),
        patch("core.stealth_guard.StealthOverlay", return_value=fake_ov),
        patch("core.stealth_guard.signal.signal"),
    ):
        stealth_guard.main()
    fake_ov.run.assert_called_once()
