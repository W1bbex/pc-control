"""Workspace launch ordering and VPN readiness."""

from __future__ import annotations

import threading
from pathlib import Path
from unittest.mock import Mock

import pytest

from desktop.launcher import LauncherMixin

pytestmark = pytest.mark.windows


@pytest.fixture
def workspace(monkeypatch):
    agent = LauncherMixin()
    steps = [
        {"id": key, "command": [exe]}
        for key, exe in (
            ("telegram", "Telegram.exe"),
            ("yandex_music", "YandexMusic.exe"),
            ("happ_vpn", "Happ.exe"),
            ("chrome", "chrome.exe"),
            ("antigravity", "Antigravity.exe"),
            ("chatgpt", "chatgpt-desktop.exe"),
        )
    ]
    agent.config = {"apps": {"Рабочий сетап": {"steps": steps, "inter_app_delay_seconds": 0}}}
    agent.check_happ_vpn_active = agent.check_incy_vpn_active = lambda: False
    agent.probe_google_https = lambda **kwargs: True
    monkeypatch.setattr("desktop.launch_plan.shutil.which", lambda exe: exe)
    monkeypatch.setattr("desktop.launcher.psutil.process_iter", lambda attrs: [])
    monkeypatch.setattr("desktop.launcher.time.sleep", lambda seconds: None)
    spawned = []
    process = Mock()
    process.poll.return_value = None

    def spawn(cmd, **kwargs):
        spawned.append(Path(cmd[0]).name)
        return process

    monkeypatch.setattr("desktop.launcher.subprocess.Popen", spawn)
    codex = Mock(return_value={"state": "window_visible"})
    monkeypatch.setattr("desktop.launcher.diagnose_codex_launch", codex)
    return agent, steps, spawned, codex


@pytest.mark.parametrize("vpn", ["happ", "incy"])
def test_workspace_starts_three_independent_steps_together(workspace, vpn):
    agent, _, spawned, codex = workspace
    rendezvous = threading.Barrier(3, timeout=3)
    ready = threading.Event()

    def progress(event):
        if event["state"] != "starting":
            return
        if event["step_id"] in {"telegram", "yandex_music"}:
            rendezvous.wait()
        elif event["step_id"] in {"chrome", "antigravity", "chatgpt"}:
            assert ready.is_set()

    def connect(**kwargs):
        rendezvous.wait()
        ready.set()
        return {"verified": True}

    agent.connect_happ_vpn = agent.connect_incy_vpn = connect
    result = agent.launch_app("Рабочий сетап", vpn=vpn, progress_callback=progress)
    assert result["success"]
    assert result["verified_steps"] == ["telegram", "yandex_music", f"{vpn}_vpn", "chrome", "antigravity", "chatgpt"]
    assert sorted(spawned[:2]) == ["Telegram.exe", "YandexMusic.exe"]
    assert sorted(spawned[2:]) == ["Antigravity.exe", "chrome.exe"]
    codex.assert_called_once()


@pytest.mark.parametrize("misordered", [False, True])
def test_failed_workspace_vpn_blocks_all_dependent_apps(workspace, misordered):
    agent, steps, spawned, codex = workspace
    if misordered:
        steps[2]["required"] = False
        steps.append(steps.pop(2))
    agent.connect_happ_vpn = lambda **kwargs: {"verified": False}
    result = agent.launch_app("Рабочий сетап", vpn="happ")
    assert result["failed_step"] == "happ_vpn"
    assert sorted(spawned) == ["Telegram.exe", "YandexMusic.exe"]
    assert result["verified_steps"] == ["telegram", "yandex_music"]
    codex.assert_not_called()


def test_cancel_during_connection_blocks_dependent_apps(workspace):
    agent, _, spawned, codex = workspace

    def connect(**kwargs):
        assert agent.cancel_workspace("ws")["state"] == "cancelling"
        return {"verified": True}

    agent.connect_happ_vpn = connect
    result = agent.launch_app("Рабочий сетап", workspace_id="ws", vpn="happ")
    assert result["cancelled"]
    assert set(spawned) <= {"Telegram.exe", "YandexMusic.exe"}
    codex.assert_not_called()
    assert agent.cancel_workspace("ws")["state"] == "not_running"


def test_workspace_optional_music_missing_keeps_warning(workspace, monkeypatch):
    agent, steps, spawned, codex = workspace
    steps[1]["required"] = False
    agent.connect_happ_vpn = lambda **kwargs: {"verified": True}

    def resolve(exe):
        if exe == "YandexMusic.exe":
            raise FileNotFoundError(exe)
        return exe

    monkeypatch.setattr("desktop.launch_plan.shutil.which", resolve)
    result = agent.launch_app("Рабочий сетап", vpn="happ")
    assert result["success"]
    assert result["warnings"] == ["yandex_music: YandexMusic.exe"]
    assert "yandex_music" not in result["verified_steps"]
    assert spawned[0] == "Telegram.exe"
    assert sorted(spawned[1:]) == ["Antigravity.exe", "chrome.exe"]
    codex.assert_called_once()


def test_workspace_cannot_skip_vpn_by_omitting_step_or_disabling_connect(workspace):
    agent, steps, spawned, codex = workspace
    steps.pop(2)
    steps[0]["command"] = ["chrome.exe"]
    agent.connect_incy_vpn = Mock(return_value={"verified": False})
    result = agent.launch_app("Рабочий сетап", connect_vpn=False)
    agent.connect_incy_vpn.assert_called_once()
    assert result["failed_step"] == "incy_vpn"
    assert spawned == ["YandexMusic.exe"]
    codex.assert_not_called()


@pytest.mark.parametrize("vpn", ["happ", "incy"])
def test_workspace_dependent_apps_launch_together_without_delay(workspace, monkeypatch, vpn):
    agent, _, spawned, codex = workspace
    config = agent.config["apps"]["Рабочий сетап"]
    config.update(inter_app_delay_seconds=1.5, minimize_after=True)
    agent.connect_happ_vpn = agent.connect_incy_vpn = Mock(return_value={"verified": True})
    agent.minimize_workspace_windows = Mock(return_value=True)
    pause = Mock()
    monkeypatch.setattr("desktop.launcher.time.sleep", pause)
    group = threading.Barrier(3, timeout=2)
    verified = threading.Event()

    def progress(event):
        if event["step_id"] == f"{vpn}_vpn" and event["state"] == "verified":
            verified.set()
        if event["step_id"] in {"chrome", "antigravity", "chatgpt"} and event["state"] == "starting":
            assert verified.is_set()
            group.wait()

    result = agent.launch_app("Рабочий сетап", vpn=vpn, progress_callback=progress)
    assert result["success"] and result["desktop_minimized"]
    agent.minimize_workspace_windows.assert_called_once()
    assert sorted(spawned[2:]) == ["Antigravity.exe", "chrome.exe"]
    codex.assert_called_once()
    assert all(call.args != (1.5,) for call in pause.call_args_list)


def test_connected_incy_must_confirm_google_before_workspace_apps(workspace):
    agent, _, spawned, codex = workspace
    agent.check_incy_vpn_active = lambda: True
    agent.connect_incy_vpn = Mock(return_value={"verified": False, "reason": "google_https_probe_failed"})
    result = agent.launch_app("Рабочий сетап", vpn="incy")
    agent.connect_incy_vpn.assert_called_once()
    assert result["failed_step"] == "incy_vpn"
    assert sorted(spawned) == ["Telegram.exe", "YandexMusic.exe"]
    codex.assert_not_called()


def test_parallel_codex_failure_keeps_sibling_results_and_skips_minimize(workspace):
    agent, _, _, codex = workspace
    agent.config["apps"]["Рабочий сетап"]["minimize_after"] = True
    agent.connect_happ_vpn = Mock(return_value={"verified": True})
    agent.minimize_all_windows = Mock()
    codex.return_value = {"state": "not_started"}
    result = agent.launch_app("Рабочий сетап", vpn="happ")
    assert result["failed_step"] == "chatgpt"
    assert result["verified_steps"] == ["telegram", "yandex_music", "happ_vpn", "chrome", "antigravity"]
    agent.minimize_all_windows.assert_not_called()
