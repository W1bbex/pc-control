"""Behavioral tests for core.media_commands and core.process_utils."""

from __future__ import annotations

import asyncio
import io
import subprocess
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import psutil
import pytest

from core import media_commands, process_utils

pytestmark = pytest.mark.windows


def test_media_commands_without_session_and_all_actions() -> None:
    with patch("core.media_commands.sys.platform", "linux"):
        assert asyncio.run(media_commands.execute_session_command("play", None)) is False

    fake_user32 = MagicMock()
    with (
        patch("core.media_commands.sys.platform", "win32"),
        patch("core.media_commands.ctypes.windll", create=True, new=SimpleNamespace(user32=fake_user32)),
    ):
        assert asyncio.run(media_commands.execute_session_command("next", None)) is True
        assert asyncio.run(media_commands.execute_session_command("prev", None)) is True
        assert asyncio.run(media_commands.execute_session_command("unknown", None)) is False
    assert fake_user32.keybd_event.call_count == 4

    sess = SimpleNamespace(
        try_toggle_play_pause_async=AsyncMock(return_value=True),
        try_play_async=AsyncMock(return_value=True),
        try_pause_async=AsyncMock(return_value=True),
        try_skip_next_async=AsyncMock(return_value=True),
        try_skip_previous_async=AsyncMock(return_value=True),
        try_change_playback_position_async=AsyncMock(return_value=True),
        get_timeline_properties=lambda: SimpleNamespace(
            position=timedelta(seconds=20), end_time=timedelta(seconds=100)
        ),
    )
    for act in ("toggle_play", "play", "pause", "next", "prev", "wave", "seek"):
        assert asyncio.run(media_commands.execute_session_command(act, sess, delta=None)) is True
    assert asyncio.run(media_commands.execute_session_command("nope", sess)) is False


def test_process_utils_drain_and_shell_truncation_timeout_error() -> None:
    assert process_utils._drain_pipe_bounded(None, 100) == (b"", 0)
    kept, dropped = process_utils._drain_pipe_bounded(io.BytesIO(b"abcdefghij"), 4)
    assert kept == b"abcd" and dropped == 6

    kept_str, dropped_str = process_utils._drain_pipe_bounded(io.StringIO("hello world"), 5)
    assert kept_str == b"hello" and dropped_str == 6

    # Successful PowerShell run with truncation
    big_out = ("A" * (process_utils.MAX_SHELL_STDOUT_CHARS + 50)).encode("utf-8")
    big_err = ("E" * (process_utils.MAX_SHELL_STDERR_CHARS + 20)).encode("utf-8")
    proc_ok = MagicMock()
    proc_ok.stdout = io.BytesIO(big_out)
    proc_ok.stderr = io.BytesIO(big_err)
    proc_ok.returncode = 0
    with patch("core.process_utils.subprocess.Popen", return_value=proc_ok):
        code, out, err = process_utils.run_shell_command("Write-Output 1", use_ps=True, timeout_s=5)
    assert code == 0
    assert "обрезано" in out and "обрезано" in err

    # Timeout path returns 124
    proc_timeout = MagicMock()
    proc_timeout.pid = 999999
    proc_timeout.stdout = io.BytesIO(b"")
    proc_timeout.stderr = io.BytesIO(b"")
    proc_timeout.wait.side_effect = [subprocess.TimeoutExpired("cmd", 1), 0]
    with (
        patch("core.process_utils.subprocess.Popen", return_value=proc_timeout),
        patch("core.process_utils.subprocess.run") as mock_taskkill,
    ):
        code, _, err = process_utils.run_shell_command("sleep", timeout_s=1)
    assert code == 124 and "timed out" in err
    mock_taskkill.assert_called_once()

    # Popen error path returns -1
    with patch("core.process_utils.subprocess.Popen", side_effect=OSError("spawn fail")):
        code, _, err = process_utils.run_shell_command("bad")
    assert code == -1 and "spawn fail" in err


def test_process_utils_kill_by_name_and_pid() -> None:
    with pytest.raises(ValueError, match="required"):
        process_utils.kill_process_by_name("", set())
    with pytest.raises(PermissionError, match="Protected"):
        process_utils.kill_process_by_name("lsass.exe", {"lsass.exe"})

    agent_proc = MagicMock()
    agent_proc.info = {"pid": 4242, "name": "pythonw.exe", "cmdline": ["pythonw.exe", "agent.py"]}
    with patch("core.process_utils.psutil.process_iter", return_value=[agent_proc]):
        res = process_utils.kill_process_by_name("desktop_agent", set(), allow_desktop_agent_alias=True)
    assert res == {"name": "desktop_agent", "terminated_pids": [4242]}
    agent_proc.terminate.assert_called_once()

    target_proc = MagicMock()
    target_proc.info = {"pid": 5555, "name": "notepad.exe"}
    gone_proc = MagicMock()
    gone_proc.info = {"pid": 5556, "name": "notepad.exe"}
    gone_proc.terminate.side_effect = psutil.NoSuchProcess(5556)
    with patch("core.process_utils.psutil.process_iter", return_value=[target_proc, gone_proc]):
        res2 = process_utils.kill_process_by_name("notepad.exe", set())
    assert res2["terminated_pids"] == [5555]

    # kill_process_by_pid
    fake_proc = MagicMock()
    fake_proc.pid = 7777
    fake_proc.name.return_value = "calc.exe"
    with patch("core.process_utils.psutil.Process", return_value=fake_proc):
        assert process_utils.kill_process_by_pid(7777, {"lsass.exe"}) == {"name": "calc.exe", "terminated_pid": 7777}
    fake_proc.name.return_value = "lsass.exe"
    with (
        patch("core.process_utils.psutil.Process", return_value=fake_proc),
        pytest.raises(PermissionError, match="Protected"),
    ):
        process_utils.kill_process_by_pid(7777, {"lsass.exe"})

    # restart_windows_service
    with pytest.raises(ValueError, match="not configured"):
        process_utils.restart_windows_service("missing", {})
    with (
        patch("core.process_utils.time.sleep"),
        patch(
            "core.process_utils.subprocess.run",
            side_effect=[
                subprocess.CompletedProcess([], 0, "", ""),
                subprocess.CompletedProcess([], 0, "STATE : 1 STOPPED", ""),
                subprocess.CompletedProcess([], 0, "", ""),
            ],
        ),
    ):
        assert process_utils.restart_windows_service("svc", {"svc": "MySvc"}) == {"service": "svc"}

    # shell_execute_runas non-win32 guard
    with (
        patch("core.process_utils.sys.platform", "linux"),
        pytest.raises(RuntimeError, match="Windows only"),
    ):
        process_utils.shell_execute_runas("cmd.exe")


def test_media_manager_target_session_and_snapshot() -> None:
    from core.media_manager import MediaManager

    mm = MediaManager.__new__(MediaManager)
    ignored = SimpleNamespace(source_app_user_model_id="Telegram.exe", get_playback_info=lambda: SimpleNamespace(playback_status=4))
    yandex = SimpleNamespace(source_app_user_model_id="Yandex.Music", get_playback_info=lambda: SimpleNamespace(playback_status=5))
    playing = SimpleNamespace(source_app_user_model_id="Spotify.exe", get_playback_info=lambda: SimpleNamespace(playback_status=4))

    mgr1 = SimpleNamespace(get_sessions=lambda: [ignored, yandex], get_current_session=lambda: None)
    assert mm._get_target_session(mgr1) is yandex
    mgr2 = SimpleNamespace(get_sessions=lambda: [ignored, playing], get_current_session=lambda: None)
    assert mm._get_target_session(mgr2) is playing
    mgr3 = SimpleNamespace(get_sessions=lambda: [ignored], get_current_session=lambda: playing)
    assert mm._get_target_session(mgr3) is playing

    sess = SimpleNamespace(
        source_app_user_model_id="Yandex.Music",
        try_get_media_properties_async=AsyncMock(return_value=SimpleNamespace(title="T", artist="A", album_title="Al")),
        get_playback_info=lambda: SimpleNamespace(playback_status=4),
        get_timeline_properties=lambda: SimpleNamespace(position=timedelta(seconds=12.34), end_time=timedelta(seconds=200.0)),
    )
    snap = asyncio.run(mm._read_session_snapshot(sess))
    assert snap == ("Yandex.Music", "T", "A", "Al", True, "playing", 12.3, 200.0)
