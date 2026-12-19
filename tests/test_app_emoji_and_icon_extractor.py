"""Domain tests for Windows icon extraction, AppEmojiManager caching, and PremiumChecker."""

"""Tests for telemetry collection, GPU queries, process sampling, activity tracking/DB, icon extraction, and emoji caching."""

import ctypes
import json
import logging
import time
from ctypes import wintypes
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import requests

from core import icon_extractor
from core.app_emoji_manager import AppEmojiManager
from core.icon_extractor import extract_app_icon_png
from core.premium_checker import PremiumChecker
from vds_bot.monitoring import MonitoringManager

pytestmark = pytest.mark.windows

ROOT_DIR = Path(__file__).resolve().parent.parent


def test_icon_extractor_gdi_and_shell_win64_signatures():
    assert icon_extractor.user32.GetDC.argtypes == [wintypes.HWND]
    assert icon_extractor.user32.GetDC.restype == wintypes.HDC
    assert icon_extractor.user32.ReleaseDC.argtypes == [wintypes.HWND, wintypes.HDC]
    assert icon_extractor.user32.ReleaseDC.restype == ctypes.c_int
    assert icon_extractor.gdi32.CreateCompatibleDC.argtypes == [wintypes.HDC]
    assert icon_extractor.gdi32.CreateCompatibleDC.restype == wintypes.HDC
    assert icon_extractor.gdi32.DeleteDC.argtypes == [wintypes.HDC]
    assert icon_extractor.gdi32.DeleteDC.restype == wintypes.BOOL
    assert icon_extractor.shell32.SHGetFileInfoW.argtypes == [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.POINTER(icon_extractor.SHFILEINFOW),
        wintypes.UINT,
        wintypes.UINT,
    ]
    assert icon_extractor.shell32.SHGetFileInfoW.restype == ctypes.c_void_p


def test_icon_extractor_defines_bitmap_struct_and_getobject_signature():
    assert hasattr(icon_extractor, "BITMAP")
    assert hasattr(icon_extractor.gdi32, "GetObjectW")
    assert icon_extractor.gdi32.GetObjectW.argtypes is not None


def test_icon_extractor_handles_invalid_private_extract_icons_code(tmp_path):
    dummy_exe = tmp_path / "dummy.exe"
    dummy_exe.write_bytes(b"dummy")

    with patch("core.icon_extractor.user32.PrivateExtractIconsW", return_value=0xFFFFFFFF):
        res = extract_app_icon_png(str(dummy_exe))
        assert res is None or isinstance(res, bytes)


def test_app_emoji_manager_and_icon_extractor_handle_none_path():
    assert extract_app_icon_png(None) is None

    mgr = AppEmojiManager.__new__(AppEmojiManager)
    mgr.upload_lock = MagicMock()
    mgr.cache = {}
    assert mgr.get_or_create_emoji_id(None, "dummy.exe") is None


def test_app_emoji_sync_creates_pack_with_authenticated_bot_username(tmp_path, monkeypatch):
    executable = tmp_path / "AyuGram_Fix.exe"
    executable.touch()
    monkeypatch.setattr("core.app_emoji_manager.CACHE_FILE", tmp_path / "app_icon_cache.json")
    monkeypatch.setattr("core.app_emoji_manager.DEFAULT_PACK_NAME", "pc_apps_pack")
    manager = AppEmojiManager(token="token", user_id=123)

    def response(payload):
        result = MagicMock()
        result.json.return_value = payload
        return result

    with patch("core.app_emoji_manager.extract_app_icon_png", return_value=b"icon"), \
         patch("requests.get", side_effect=[
             response({"ok": True, "result": {"username": "PcControlBot"}}),
             response({"ok": True, "result": {"stickers": [{"custom_emoji_id": "123456"}]}}),
         ]) as get, \
         patch("requests.post", side_effect=[
             response({"ok": False, "description": "Bad Request: invalid sticker set name is specified"}),
             response({"ok": True, "result": True}),
         ]) as post:
        assert manager.notify_app_opened(str(executable), executable.name) == "123456"

    pack_name = "pc_apps_pack_by_pccontrolbot"
    assert [call.args[0].rsplit("/", 1)[1] for call in get.call_args_list] == ["getMe", "getStickerSet"]
    assert get.call_args.kwargs["params"] == {"name": pack_name}
    add, create = post.call_args_list
    assert add.args[0].endswith("/addStickerToSet")
    assert create.args[0].endswith("/createNewStickerSet")
    assert add.kwargs["data"]["name"] == create.kwargs["data"]["name"] == pack_name
    assert create.kwargs["data"]["sticker_type"] == "custom_emoji"
    assert AppEmojiManager(token="token", user_id=123).get_cached_emoji_id(executable.name) == "123456"


def test_app_emoji_manager_redacts_bot_token_in_error_logs(tmp_path, monkeypatch):
    import core.app_emoji_manager as aem

    dummy_exe = tmp_path / "test.exe"
    dummy_exe.write_bytes(b"MZ")
    monkeypatch.setattr(aem, "CACHE_FILE", tmp_path / "app_icon_cache.json")

    mgr = AppEmojiManager(token="SECRET_BOT_TOKEN_12345", user_id=100)
    with patch.object(aem, "extract_app_icon_png", return_value=b"PNG"), \
         patch(
             "requests.post",
             side_effect=requests.exceptions.ConnectionError(
                 "Failed connecting to https://api.telegram.org/botSECRET_BOT_TOKEN_12345/addStickerToSet"
             ),
         ), \
         patch.object(logging.Logger, "warning") as mock_warn:
        emoji_id = mgr.get_or_create_emoji_id(str(dummy_exe), "test.exe")
        assert emoji_id is None
        assert mock_warn.call_count >= 1
        for call in mock_warn.call_args_list:
            assert "SECRET_BOT_TOKEN_12345" not in str(call)


def test_core_package_init_has_no_utf8_bom():
    init_path = ROOT_DIR / "core" / "__init__.py"
    assert not init_path.read_bytes().startswith(b"\xef\xbb\xbf")


def test_app_emoji_manager_releases_upload_lock_and_discards_cleared_epoch(tmp_path):
    from core.app_emoji_manager import AppEmojiManager

    dummy_exe = tmp_path / "dummy.exe"
    dummy_exe.write_bytes(b"MZ")
    cache_file = tmp_path / "icon_cache.json"

    with patch("core.app_emoji_manager.CACHE_FILE", cache_file):
        mgr = AppEmojiManager(token="tok", user_id=123, pack_name="pack_by_bot")
        mgr.cache = {}

    lock_free_in_extract = []

    def _extract(_path):
        free = mgr.upload_lock.acquire(blocking=False)
        lock_free_in_extract.append(free)
        if free:
            mgr.upload_lock.release()
        return b"png-bytes"

    def _post(*args, **kwargs):
        free = mgr.upload_lock.acquire(blocking=False)
        lock_free_in_extract.append(free)
        if free:
            mgr.upload_lock.release()
        mgr.clear_all_emojis()
        res = MagicMock()
        res.json.return_value = {"ok": True}
        return res

    fake_get = MagicMock()
    fake_get.json.return_value = {
        "ok": True,
        "result": {"stickers": [{"custom_emoji_id": "999888777"}]},
    }

    with patch("core.app_emoji_manager.CACHE_FILE", cache_file), \
         patch("core.app_emoji_manager.extract_app_icon_png", side_effect=_extract), \
         patch("requests.post", side_effect=_post), \
         patch("requests.get", return_value=fake_get):
        emoji_id = mgr.get_or_create_emoji_id(str(dummy_exe), "dummy.exe")

    assert lock_free_in_extract == [True, True]
    assert emoji_id == "999888777"
    assert "dummy.exe" not in mgr.cache


def test_premium_checker_saves_cache_atomically(tmp_path):
    cache_file = tmp_path / "premium_cache.json"
    checker = PremiumChecker(cache_path=cache_file)
    checker._memory_cache = {12345: {"is_premium": True, "cached_at": 1000.0}}
    checker._save_cache()

    assert cache_file.exists()
    data = json.loads(cache_file.read_text(encoding="utf-8"))
    assert data["12345"]["is_premium"] is True


def test_premium_checker_allow_stale_returns_expired_entry(tmp_path):
    checker = PremiumChecker(cache_path=tmp_path / "premium.json")
    with checker._lock:
        checker._memory_cache[999] = {
            "is_premium": True,
            "expires_at": time.time() - 100,
            "source": "test",
        }

    assert checker.get_cached_status(999, allow_stale=False) is False
    assert checker.get_cached_status(999, allow_stale=True) is True


def test_monitoring_dashboard_renders_paused_media_without_name_error():
    mgr = MonitoringManager.__new__(MonitoringManager)
    mgr.mqtt = MagicMock()
    mgr.mqtt.health.evaluate_pc_state.return_value = MagicMock(state="READY", label="В сети")
    mgr.latest_telemetry = {"cpu": {"load": 10}, "timestamp": 12345}
    mgr.latest_received_at = 12345.0
    mgr.is_shutting_down = lambda: False
    mgr.get_os_type = lambda t=None: "windows"
    mgr.header_os_tag = lambda t=None: "🪟"

    media_state = {
        "active": True,
        "title": "Test Track",
        "artist": "Test Artist",
        "is_playing": False,
        "is_liked": True,
    }
    text = mgr.dashboard_text(media_state)
    assert "Test Track" in text
    assert "⏸️" in text


def test_app_emoji_manager_returns_none_when_token_or_user_id_missing(tmp_path, monkeypatch):
    """Verify get_or_create_emoji_id returns None immediately without network calls when credentials omitted."""
    monkeypatch.setattr("core.app_emoji_manager.CACHE_FILE", tmp_path / "app_icon_cache.json")
    mgr = AppEmojiManager(token="", user_id=0)
    mgr.cache = {}
    with patch("requests.post") as mock_post:
        result = mgr.get_or_create_emoji_id("C:\\Tools\\app_unique.exe", "app_unique.exe")
        assert result is None
        mock_post.assert_not_called()


def test_app_emoji_manager_locks_sticker_set_operations(tmp_path, monkeypatch):
    """Verify sticker upload and getStickerSet execute under _sticker_set_lock."""
    monkeypatch.setattr("core.app_emoji_manager.CACHE_FILE", tmp_path / "app_icon_cache.json")
    mgr = AppEmojiManager(token="fake_token", user_id=12345, pack_name="pc_apps_pack_by_test_bot")
    mgr.cache = {}
    lock_used = []

    with patch("os.path.exists", return_value=True), patch(
        "core.app_emoji_manager.extract_app_icon_png", return_value=b"fake_png_data"
    ), patch("requests.post") as mock_post, patch("requests.get") as mock_get:
        def verify_lock(*args, **kwargs):
            lock_used.append(mgr._get_sticker_set_lock().locked())
            return MagicMock(json=lambda: {"ok": True})

        mock_post.side_effect = verify_lock
        mock_get.return_value = MagicMock(json=lambda: {"ok": True, "result": {"stickers": [{"custom_emoji_id": "999"}]}})

        emoji_id = mgr.get_or_create_emoji_id("C:\\Tools\\unique_test_proc.exe", "unique_test_proc.exe")
        assert emoji_id == "999"
        assert lock_used == [True]
        mock_get.assert_called_once_with(
            "https://api.telegram.org/botfake_token/getStickerSet",
            params={"name": "pc_apps_pack_by_test_bot"}, timeout=5,
        )


def test_app_emoji_manager_handles_none_exe_and_corrupt_cache(tmp_path, monkeypatch):
    import core.app_emoji_manager as aem

    cache_file = tmp_path / "app_icon_cache.json"
    cache_file.write_text('["not-a-dict"]', encoding="utf-8")
    monkeypatch.setattr(aem, "CACHE_FILE", cache_file)

    mgr = AppEmojiManager(token="tok", user_id=123)
    assert mgr.cache == {}
    assert mgr.notify_app_opened("C:\\missing.exe", None) is None


def test_icon_utility_scripts_redact_bot_token_in_network_errors(monkeypatch):
    import pytest
    import requests

    from scripts import send_emoji_preview, unify_w1bbex_icons

    secret_token = "123456:ABC-SecretBotToken"
    err = requests.RequestException(f"HTTPSConnectionPool for url: https://api.telegram.org/bot{secret_token}/getStickerSet")

    with monkeypatch.context() as mp:
        mp.setattr(unify_w1bbex_icons.requests, "get", lambda *_a, **_kw: (_ for _ in ()).throw(err))
        with pytest.raises(RuntimeError) as exc_info:
            unify_w1bbex_icons._tg_call(unify_w1bbex_icons.requests.get, f"https://api.telegram.org/bot{secret_token}/getStickerSet")
        assert secret_token not in str(exc_info.value)
        assert "bot<REDACTED>" in str(exc_info.value)

    sanitized = send_emoji_preview._sanitize_telegram_error(err)
    assert secret_token not in sanitized
    assert "bot<REDACTED>" in sanitized
