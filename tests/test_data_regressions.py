import sqlite3
import os
import subprocess
import sys
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from core.antigravity_crypto import AntigravityCrypto
from core.antigravity_switcher import AntigravityAccountManager
from core.hardware_utils import query_nvidia_gpu
from core.media_manager import MediaManager
from vds_bot.mqtt_gateway import MqttGateway, TOPIC_MEDIA_STATUS


def media_manager():
    manager = MediaManager.__new__(MediaManager)
    manager._lock = threading.Lock()
    manager.yandex_token = "test"
    manager.yandex_uid = 12
    manager.liked_track_ids = {"old"}
    manager._last_liked_fetch = 0
    manager.current_track_id = "track-a"
    manager.current_is_liked = False
    manager._last_title = "A"
    manager._last_artist = "artist"
    manager._last_duration = 100
    manager.last_state = {"title": "A", "is_liked": False}
    manager._resolve_cache = {}
    manager.on_status_change = MagicMock()
    return manager


def test_empty_likes_clears_cache_but_missing_data_does_not():
    manager = media_manager()
    manager._request_with_retry = MagicMock(return_value=SimpleNamespace(status_code=200, json=lambda: {"result": {"library": {"tracks": []}}}))
    manager._sync_likes_if_needed(force=True)
    assert manager.liked_track_ids == set()
    assert manager._last_liked_fetch > 0
    manager._sync_likes_if_needed()
    assert manager._request_with_retry.call_count == 1
    manager.liked_track_ids = {"keep"}
    manager._request_with_retry.return_value = SimpleNamespace(status_code=200, json=lambda: {"result": {}})
    manager._sync_likes_if_needed(force=True)
    assert manager.liked_track_ids == {"keep"}


def test_like_reply_does_not_overwrite_new_track():
    manager = media_manager()

    def request(*args, **kwargs):
        with manager._lock:
            manager.current_track_id = "track-b"
            manager.current_is_liked = False
            manager._last_title = "B"
            manager.last_state = {"title": "B", "is_liked": False}
        return SimpleNamespace(status_code=200)

    manager._request_with_retry = request
    assert manager._toggle_like()
    assert "track-a" in manager.liked_track_ids
    assert manager.current_track_id == "track-b"
    assert manager.current_is_liked is False
    assert manager.last_state["is_liked"] is False
    manager.on_status_change.assert_not_called()


def test_invalid_media_status_preserves_last_valid_object():
    gateway = MqttGateway("test", "test")
    gateway.last_media_state = {"title": "valid"}
    gateway._emit = MagicMock()
    gateway._on_message(None, None, SimpleNamespace(topic=TOPIC_MEDIA_STATUS, payload=b'["invalid"]'))
    assert gateway.last_media_state == {"title": "valid"}
    gateway._emit.assert_not_called()


def test_gpu_unavailable_sensor_keeps_other_metrics():
    output = "GPU, 50, 40, 100, 200, [Not Supported], 65, 900, 800\n"
    with patch("core.hardware_utils.subprocess.run", return_value=SimpleNamespace(stdout=output)):
        result = query_nvidia_gpu()
    assert result["temp_c"] == 50
    assert result["fan_percent"] is None
    assert result["power_w"] == 65


def test_windows_import_uses_destination_key_and_preserves_existing_accounts(tmp_path, monkeypatch):
    target_crypto = AntigravityCrypto("11" * 32)
    source_crypto = AntigravityCrypto("22" * 32)
    database = tmp_path / "accounts.db"
    manager = AntigravityAccountManager(crypto=target_crypto)
    manager.get_cloud_db_path = lambda: database
    monkeypatch.setattr("core.antigravity_switcher.sys.platform", "win32")
    manager.import_accounts({"accounts": [{"id": "old", "email": "old@example.com", "token_decrypted": {"access_token": "old"}}]})
    manager.import_accounts({"master_key_hex": "22" * 32, "accounts": [{"id": "new", "email": "new@example.com", "token_json": source_crypto.encrypt_payload({"access_token": "new"})}]})
    with sqlite3.connect(database) as conn:
        rows = dict(conn.execute("SELECT id, token_json FROM accounts"))
    reopened = AntigravityAccountManager(crypto=AntigravityCrypto("11" * 32))
    reopened.get_cloud_db_path = lambda: database
    assert reopened.crypto.decrypt_payload(rows["old"])["access_token"] == "old"
    assert reopened.crypto.decrypt_payload(rows["new"])["access_token"] == "new"


def test_windows_import_rolls_back_when_source_cannot_be_decrypted(tmp_path, monkeypatch):
    manager = AntigravityAccountManager(crypto=AntigravityCrypto("11" * 32))
    database = tmp_path / "accounts.db"
    manager.get_cloud_db_path = lambda: database
    monkeypatch.setattr("core.antigravity_switcher.sys.platform", "win32")
    manager.import_accounts({"accounts": [{"id": "old", "email": "old@example.com", "token_decrypted": {"access_token": "old"}}]})
    invalid = AntigravityCrypto("33" * 32).encrypt_payload({"access_token": "bad"})
    bundle = {"master_key_hex": "22" * 32, "accounts": [
        {"id": "new", "email": "new@example.com", "token_decrypted": {"access_token": "new"}},
        {"id": "bad", "email": "bad@example.com", "token_json": invalid},
    ]}
    with pytest.raises(ValueError, match="Cannot decrypt imported token"):
        manager.import_accounts(bundle)
    with sqlite3.connect(database) as conn:
        assert [row[0] for row in conn.execute("SELECT id FROM accounts")] == ["old"]


def test_invalid_media_identifiers_are_reported_at_initialization():
    env = os.environ.copy()
    env["YANDEX_MUSIC_UID"] = "invalid"
    env["TELEGRAM_USER_ID"] = "123"
    script = (
        "from core.media_manager import MediaManager; "
        "\ntry: MediaManager()"
        "\nexcept ValueError as error: print(str(error))"
        "\nelse: raise SystemExit(1)"
    )
    result = subprocess.run([sys.executable, "-u", "-c", script], env=env, capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr
    assert "YANDEX_MUSIC_UID" in result.stdout
