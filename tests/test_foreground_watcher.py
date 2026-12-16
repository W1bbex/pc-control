from threading import Lock
from types import SimpleNamespace
from unittest.mock import Mock, call

from desktop import foreground_watcher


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
