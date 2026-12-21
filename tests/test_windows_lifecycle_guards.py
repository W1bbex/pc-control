"""Windows desktop/system agent lifecycle, COM/socket cleanup, and race guards."""

import sqlite3
import threading
from unittest.mock import MagicMock, patch

import pytest

from core.app_emoji_manager import AppEmojiManager
from core.media_manager import MediaManager
from desktop.telemetry import TelemetryMixin
from desktop.vpn_manager import VpnManagerMixin

pytestmark = pytest.mark.windows


class DummyTelemetry(TelemetryMixin):
    def __init__(self):
        self.state_lock = threading.Lock()
        self.current_session_app = "notepad.exe"
        self.current_session_title = "Untitled"
        self.current_session_emoji_id = None
        self.published_updates = []

    def publish_active_app_update(self, exe_name, emoji_id, title):
        with self.state_lock:
            self.published_updates.append((exe_name, emoji_id, title))


def test_vpn_manager_sqlite_handle_closed_on_query_error(tmp_path, monkeypatch):
    incy_dir = tmp_path / "incy"
    incy_dir.mkdir(parents=True, exist_ok=True)
    fake_db = incy_dir / "incy.db"
    fake_db.touch()

    mock_conn = MagicMock()
    mock_cursor = MagicMock()
    mock_cursor.execute.side_effect = sqlite3.DatabaseError("Corrupt disk image")
    mock_conn.cursor.return_value = mock_cursor

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    with patch("desktop.vpn_probes.sqlite3.connect", return_value=mock_conn):
        servers = VpnManagerMixin.get_incy_servers()
        assert servers == []
        mock_conn.close.assert_called_once()


def test_media_manager_http_session_closed_before_recreation():
    mgr = MediaManager(yandex_token="token", yandex_uid="123")
    old_session = MagicMock()
    old_session.get.side_effect = OSError("Network unreachable")
    mgr._http_session = old_session

    with patch("core.media_manager.requests.Session") as mock_new_session_cls:
        new_session = MagicMock()
        mock_new_session_cls.return_value = new_session

        mgr._request_with_retry("GET", "https://api.music.yandex.net/test")

        old_session.close.assert_called_once()
        assert mgr._http_session is new_session


def test_app_emoji_manager_clear_all_thread_safety(tmp_path):
    with patch("core.app_emoji_manager.CACHE_FILE", tmp_path / "cache.json"):
        mgr = AppEmojiManager(token="dummy")
        mgr.cache = {"app.exe": {"emoji_id": 123}}

        mock_lock = MagicMock()
        mgr.upload_lock = mock_lock
        with patch.object(mgr, "_save_cache"):
            mgr.clear_all_emojis()
            mock_lock.__enter__.assert_called_once()
            assert mgr.cache == {}


def test_telemetry_active_app_drift_prevention():
    dummy = DummyTelemetry()
    mock_emoji_mgr = MagicMock()
    mock_emoji_mgr.cache = {}
    mock_emoji_mgr.notify_app_opened.return_value = "emoji-notepad"
    dummy.emoji_manager = mock_emoji_mgr

    # Simulate race where user switched to game.exe while notify was querying Telegram
    def switched_notify(exe_path, exe_name, title):
        dummy.current_session_app = "game.exe"
        return "emoji-notepad"

    mock_emoji_mgr.notify_app_opened.side_effect = switched_notify

    dummy._handle_active_app_change(r"C:\notepad.exe", "notepad.exe", "Notes")

    # Wait for the background thread to finish
    for th in threading.enumerate():
        if th.name == "emoji-notify-fast":
            th.join(timeout=2.0)

    # current_session_emoji_id must not be overridden with notepad's emoji
    assert dummy.current_session_emoji_id != "emoji-notepad"


def test_media_manager_loop_closed_in_target(tmp_path, monkeypatch):
    monkeypatch.setattr("core.media_manager.CONFIG_PATH", tmp_path / "missing_config.json")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "")
    monkeypatch.setenv("TELEGRAM_USER_ID", "0")
    mgr = MediaManager(token="", user_id=0)
    mgr._stop_event.set()

    mock_loop = MagicMock()
    mock_loop.run_until_complete.side_effect = lambda coro: coro.close()

    try:
        with patch("core.media_manager.asyncio.new_event_loop", return_value=mock_loop):
            with patch("core.media_manager.asyncio.set_event_loop"):
                mgr.start()
                if mgr._thread:
                    mgr._thread.join(timeout=2.0)

                mock_loop.close.assert_called_once()
    finally:
        mgr.stop()


def test_agent_config_safe_mqtt_get():
    from agent import PCControlAgent

    agent = PCControlAgent.__new__(PCControlAgent)
    agent.config = {}

    with patch("paho.mqtt.client.Client"):
        with patch("certifi.where", return_value="dummy.pem"):
            agent.setup_mqtt_client()
            assert hasattr(agent, "mqtt")


def test_boot_agent_fail_fast_missing_config(tmp_path):
    from boot_agent import SystemAgent

    missing_config_path = tmp_path / "nonexistent_config.json"
    with patch("boot_agent.CONFIG_PATH", missing_config_path):
        with pytest.raises(SystemExit) as exc:
            SystemAgent()
        assert exc.value.code == 1


def test_launcher_has_visible_window_closes_desktop_handle():
    from desktop.launcher import LauncherMixin

    mock_user32 = MagicMock()
    mock_user32.OpenDesktopW.return_value = 999
    mock_user32.GetThreadDesktop.return_value = 111

    with patch("desktop.launcher.ctypes.windll") as mock_windll:
        mock_windll.user32 = mock_user32
        mock_windll.kernel32.GetCurrentThreadId.return_value = 42
        with patch("psutil.process_iter", side_effect=RuntimeError("Process scan failed")):
            res = LauncherMixin._has_visible_window(["notepad.exe"])
            assert res is False
            mock_user32.OpenDesktopW.assert_called_once_with("Default", 0, False, 0x0141)
            mock_user32.CloseDesktop.assert_called_once_with(999)


