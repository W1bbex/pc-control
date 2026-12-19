from threading import Lock
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from desktop import foreground_watcher

pytestmark = pytest.mark.windows


def test_return_to_resolved_window_after_failed_switch_restarts_session(monkeypatch):
    agent = Mock()
    agent.state_lock = Lock()
    agent.config = {}
    agent.get_foreground_window_safe.side_effect = [1, 2, 1, 1]
    agent.stop_event.is_set.side_effect = [False] * 4 + [True]
    app = (r"C:\Apps\editor.exe", "editor.exe", "Same document")
    resolve = Mock(side_effect=[app, (None, None, None), app])
    title = Mock(return_value=app[2])
    helpers = SimpleNamespace(
        resolve_hwnd_app_info=resolve,
        get_window_title=title,
        is_telegram_control_chat=Mock(return_value=False),
    )
    monkeypatch.setattr(foreground_watcher, "_resolve_os_fn", lambda name, _fallback: getattr(helpers, name))

    foreground_watcher.run_fast_foreground_watcher(agent)

    assert resolve.call_args_list == [call(1), call(2), call(1)]
    agent._close_active_session.assert_called_once_with()
    assert agent._handle_active_app_change.call_args_list == [call(*app), call(*app)]
    title.assert_called_once_with(1)


def test_state_return_to_resolved_after_failed_switch_requires_reopen():
    state = foreground_watcher.ForegroundWatcherState()
    assert state.needs_resolve(1, 10.0) == "resolve"
    assert state.on_resolved(1, "Editor.exe", "Doc") == "app_changed"

    assert state.needs_resolve(2, 11.0) == "resolve"
    state.on_resolve_failed(2, 11.0)
    assert state.resolved_hwnd is None
    assert state.last_exe_key is None
    assert state.last_title is None

    assert state.needs_resolve(1, 12.0) == "resolve"
    assert state.on_resolved(1, "Editor.exe", "Doc") == "app_changed"


def test_state_resolve_failure_backoff_and_reset():
    state = foreground_watcher.ForegroundWatcherState()
    assert state.needs_resolve(10, 100.0) == "resolve"
    assert state.on_resolved(10, "Code.exe", "Main") == "app_changed"

    # Retries 1 & 2 do not engage backoff
    state.on_resolve_failed(20, 101.0)
    assert state.needs_resolve(20, 101.5) == "resolve"
    state.on_resolve_failed(20, 102.0)
    assert state.needs_resolve(20, 102.5) == "resolve"

    # Retry 3 -> +2s, Retry 4 -> +4s, Retry 5 -> +8s, Retry 6 -> capped at +8s
    state.on_resolve_failed(20, 103.0)
    assert state.needs_resolve(20, 104.9) == "backoff_skip"
    assert state.needs_resolve(20, 105.0) == "resolve"

    state.on_resolve_failed(20, 105.0)
    assert state.needs_resolve(20, 108.9) == "backoff_skip"
    assert state.needs_resolve(20, 109.0) == "resolve"

    state.on_resolve_failed(20, 110.0)
    assert state.needs_resolve(20, 117.9) == "backoff_skip"
    assert state.needs_resolve(20, 118.0) == "resolve"

    state.on_resolve_failed(20, 120.0)
    assert state.needs_resolve(20, 127.9) == "backoff_skip"
    assert state.needs_resolve(20, 128.0) == "resolve"

    # Successful resolve clears unresolved backoff state
    assert state.on_resolved(20, "Browser.exe", "Home") == "app_changed"
    assert state.unresolved_hwnd is None
    assert state.unresolved_retries == 0
    assert state.next_resolve_at == 0.0


def test_state_empty_window_and_title_transitions():
    state = foreground_watcher.ForegroundWatcherState()
    assert state.needs_resolve(None, 1.0) == "empty"
    assert state.on_empty_window() is False

    # Unresolved -> empty resets state and returns True once
    state.on_resolve_failed(50, 2.0)
    assert state.on_empty_window() is True
    assert state.on_empty_window() is False

    # Title polling on same hwnd
    assert state.on_resolved(60, "Chrome.exe", "Tab 1") == "app_changed"
    assert state.needs_resolve(60, 3.0) == "title_only"
    assert state.on_title_polled("Tab 1") is False
    assert state.on_title_polled("Tab 2") is True

    # Same exe_key (case-insensitive) on a different hwnd
    assert state.needs_resolve(61, 4.0) == "resolve"
    assert state.on_resolved(61, "chrome.exe", "Tab 2") == "noop"
    assert state.resolved_hwnd == 61

    assert state.needs_resolve(62, 5.0) == "resolve"
    assert state.on_resolved(62, "CHROME.EXE", "Tab 3") == "title_changed"
    assert state.resolved_hwnd == 62
