"""Private export and missing IDE-state checks with synthetic accounts only."""

import json
import os
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from core.antigravity_crypto import AntigravityCrypto
from core.antigravity_switcher import AntigravityAccountManager
from desktop import action_dispatcher
from vds_bot.bot import PcControlBotApp
from vds_bot.routers.antigravity_router import route_antigravity_callback
from vds_bot.routers.monitoring_router import route_monitoring_callback
from vds_bot.telegram_ui import TelegramBotApi


@pytest.fixture
def manager(tmp_path, monkeypatch):
    db = tmp_path / "accounts.db"
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("CREATE TABLE accounts (id TEXT PRIMARY KEY, email TEXT, token_json TEXT, is_active INTEGER, last_used INTEGER)")
        conn.execute("CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT)")
        conn.execute("INSERT INTO accounts VALUES ('old', 'old@example.test', '{}', 1, 0)")
        conn.execute("INSERT INTO accounts VALUES ('new', 'new@example.test', '{}', 0, 0)")
        conn.commit()
    mgr = AntigravityAccountManager(crypto=AntigravityCrypto(master_key_hex="ab" * 32))
    mgr.get_cloud_db_path = lambda: db
    mgr.is_ide_running = MagicMock(return_value=True)
    mgr.kill_ide = MagicMock()
    mgr.refresh_token_if_needed = MagicMock(return_value={"access_token": "offline-placeholder"})
    monkeypatch.setenv("APPDATA", str(tmp_path / "empty-appdata"))
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "empty-home")
    return mgr, db


def test_missing_real_resolver_state_fails_before_process_or_database_effects(manager):
    mgr, db = manager
    assert mgr.get_ide_state_paths() == (None, None)
    with pytest.raises(FileNotFoundError, match="state.vscdb"):
        mgr.switch_account("new", restart_ide=False)
    mgr.is_ide_running.assert_not_called()
    mgr.kill_ide.assert_not_called()
    mgr.refresh_token_if_needed.assert_not_called()
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT id FROM accounts WHERE is_active=1").fetchone()[0] == "old"


def test_remote_export_creates_local_file_and_ack_has_no_bundle(manager, tmp_path, monkeypatch):
    mgr, _ = manager
    destination = tmp_path / "exports" / "accounts.json"
    monkeypatch.setattr(action_dispatcher, "EXPORT_PATH", destination, raising=False)
    app = SimpleNamespace(antigravity_manager=mgr, acknowledge=MagicMock())
    action_dispatcher.ActionDispatcherMixin.execute_action(app, "desk-export", "antigravity_export", {})
    assert destination.is_file()
    bundle = json.loads(destination.read_text(encoding="utf-8"))
    assert len(bundle["accounts"]) == 2 and bundle["version"] == 1
    _, result, data = app.acknowledge.call_args.args
    assert result == "executed"
    assert data["export_path"] == str(destination)
    assert "accounts" not in data and "master_key_hex" not in data
    if os.name == "nt":
        import win32security
        descriptor = win32security.GetNamedSecurityInfo(str(destination), win32security.SE_FILE_OBJECT, win32security.DACL_SECURITY_INFORMATION)
        acl = descriptor.GetSecurityDescriptorDacl()
        assert descriptor.GetSecurityDescriptorControl()[0] & win32security.SE_DACL_PROTECTED
        assert acl.GetAceCount() <= 2
    else:
        assert destination.stat().st_mode & 0o777 == 0o600


def test_export_write_error_returns_failure_without_success_message(manager, tmp_path, monkeypatch):
    mgr, _ = manager
    destination = tmp_path / "exports" / "accounts.json"
    monkeypatch.setattr(action_dispatcher, "EXPORT_PATH", destination, raising=False)
    mgr.export_accounts = MagicMock(side_effect=OSError("offline disk full"))
    app = SimpleNamespace(antigravity_manager=mgr, acknowledge=MagicMock())
    action_dispatcher.ActionDispatcherMixin.execute_action(app, "desk-export", "antigravity_export", {})
    _, result, data = app.acknowledge.call_args.args
    assert result == "failed"
    bot = PcControlBotApp.create_for_tests(
        ui=MagicMock(),
        power_flow=MagicMock(),
        physical_btn=MagicMock(),
        allowed_user_id=123,
        pending_antigravity_cmd_ids={"desk-export": (123, None, "export")},
    )
    bot.save_state = MagicMock()
    bot.mqtt_dispatcher.on_mqtt_event("ack", {"id": "desk-export", "result": result, "data": data})
    texts = [call.args[1] for call in bot.ui.send_message.call_args_list]
    assert texts and any("экспорт" in text.lower() for text in texts)
    assert all("успешно" not in text.lower() for text in texts)


def test_antigravity_router_ag_heal_includes_reply_markup():
    """Verify ag_heal callback sends message with navigation reply markup attached."""
    from vds_bot.routers.antigravity_router import route_antigravity_callback

    app = MagicMock()
    app.mqtt.desktop_status = "online"
    app.mqtt.publish_desktop_action.return_value = "cmd-heal"
    app.pending_antigravity_cmd_ids = {}

    handled = route_antigravity_callback(app, "ag_heal", chat_id=123, message_id=456, callback_id="cb_heal")
    assert handled is True
    app.ui.send_message.assert_called_once()
    args, kwargs = app.ui.send_message.call_args
    assert "reply_markup" in kwargs
    assert kwargs["reply_markup"] is not None
    assert kwargs.get("message_id") == 456

def test_antigravity_router_heal_back_button_and_settings_menu_entry():
    """Verify heal_antigravity returns to apps_menu when launched from apps view, and settings menu has antigravity button."""
    from vds_bot.routers.antigravity_router import route_antigravity_callback
    from vds_bot.ui_markups import UiMarkupsMixin

    markups = UiMarkupsMixin()
    settings_kb = markups.settings_menu_markup()["inline_keyboard"]
    callbacks = [btn.get("callback_data") for row in settings_kb for btn in row]
    assert "antigravity_menu" in callbacks

    app = MagicMock()
    app.ui = markups
    app.ui.send_message = MagicMock()
    app.ui.answer_callback = MagicMock()
    app.mqtt.desktop_status = "online"
    app.mqtt.publish_desktop_action.return_value = "cmd-heal-1"
    app.current_menu_view = "apps_menu"
    app.pending_antigravity_cmd_ids = {}

    handled = route_antigravity_callback(app, "ag_heal", 123, 456, "cb1")
    assert handled is True
    app.ui.send_message.assert_called_once()
    call_kwargs = app.ui.send_message.call_args[1]
    reply_markup = call_kwargs.get("reply_markup", {})
    back_btn = reply_markup["inline_keyboard"][0][0]
    assert back_btn["callback_data"] == "apps_menu"

def test_monitoring_and_antigravity_offline_markups_and_led_brightness():
    app = MagicMock()
    app.allowed_user_id = 123
    app.ui = TelegramBotApi("123:TOKEN")
    app.mqtt.desktop_status = "offline"
    app.mqtt.esp_status = "online"
    app.latest_antigravity_data = None

    with patch.object(app.ui, "send_message") as send_mock, patch.object(app.ui, "answer_callback"):
        route_monitoring_callback(app, "menu_activity", 123, 55, "cb1")
        assert send_mock.call_args.kwargs["reply_markup"]["inline_keyboard"] == [app.ui.back_button("menu")]

        route_antigravity_callback(app, "antigravity_menu", 123, 56, "cb2")
        assert send_mock.call_args.kwargs["reply_markup"]["inline_keyboard"] == [app.ui.back_button("menu")]

    # LED invalid brightness & clamping percentage display
    with patch.object(app.ui, "answer_callback") as ans_mock:
        route_monitoring_callback(app, "led_action:bright:notanint", 123, 57, "cb3")
        ans_mock.assert_called_with("cb3", "Некорректная яркость", alert=True)

        app.mqtt.publish_esp_action.return_value = "cmd-led"
        route_monitoring_callback(app, "led_action:bright:300", 123, 57, "cb4")
        app.mqtt.publish_esp_action.assert_called_with("LED_BRIGHTNESS", value="255")
        assert "100%" in ans_mock.call_args[0][1]

    # Screenshot timeout is aligned to 35s
    app.mqtt.desktop_status = "online"
    app.mqtt.publish_desktop_action.return_value = "cmd-shot"
    app.pending_screenshots = {}
    with patch.object(app.ui, "send_message"), patch.object(app.ui, "answer_callback"):
        route_monitoring_callback(app, "screenshot", 123, 58, "cb5")
    app.mqtt.publish_desktop_action.assert_called_with("screenshot", timeout=35)
    app.ui.close_sessions()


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


def test_antigravity_switcher_rollback_and_import_atomicity(tmp_path, monkeypatch):
    import json

    from core.antigravity_crypto import AntigravityCrypto
    from core.antigravity_switcher import AntigravityAccountManager

    original_crypto = AntigravityCrypto("00" * 32)
    switcher = AntigravityAccountManager(crypto=original_crypto)

    storage_path = tmp_path / "storage.json"
    storage_path.write_text('{"telemetry.machineId": "old-id"}', encoding="utf-8")
    vscdb_path = tmp_path / "state.vscdb"
    conn = sqlite3.connect(str(vscdb_path))
    conn.execute("CREATE TABLE ItemTable (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute("INSERT INTO ItemTable (key, value) VALUES ('antigravityAuthStatus', 'old-auth')")
    conn.commit()
    conn.close()

    cloud_db_path = tmp_path / "cloud_accounts.db"
    c_conn = sqlite3.connect(str(cloud_db_path))
    c_conn.execute("CREATE TABLE accounts (id TEXT PRIMARY KEY, email TEXT, name TEXT, token_json TEXT, device_profile_json TEXT, is_active INTEGER, last_used INTEGER)")
    c_conn.execute(
        "INSERT INTO accounts (id, email, name, token_json, device_profile_json, is_active, last_used) VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("acc-1", "user@example.com", "User", "{}", json.dumps({"profile": {"machineId": "new-id"}}), 0, 0),
    )
    c_conn.commit()
    c_conn.close()

    monkeypatch.setattr(switcher, "get_cloud_db_path", lambda: cloud_db_path)
    monkeypatch.setattr(switcher, "get_ide_state_paths", lambda: (vscdb_path, storage_path))
    monkeypatch.setattr(switcher, "refresh_token_if_needed", lambda row: {
        "access_token": "tok",
        "refresh_token": "ref",
        "expiry_timestamp": int(time.time()) + 3600,
    })
    monkeypatch.setattr(switcher, "is_ide_running", lambda: False)

    real_connect = sqlite3.connect
    cloud_connects = [0]

    def failing_connect(path, *args, **kwargs):
        if Path(path) == cloud_db_path:
            cloud_connects[0] += 1
            if cloud_connects[0] >= 2:
                raise sqlite3.OperationalError("simulated db failure")
        return real_connect(path, *args, **kwargs)

    with patch("core.antigravity_switcher.sqlite3.connect", side_effect=failing_connect):
        with pytest.raises(sqlite3.OperationalError):
            switcher.switch_account("acc-1")

    assert json.loads(storage_path.read_text(encoding="utf-8"))["telemetry.machineId"] == "old-id"
    check_conn = sqlite3.connect(str(vscdb_path))
    val = check_conn.execute("SELECT value FROM ItemTable WHERE key = 'antigravityAuthStatus'").fetchone()[0]
    check_conn.close()
    assert val == "old-auth"

    bad_bundle = {
        "master_key_hex": AntigravityCrypto("11" * 32).get_master_key().hex(),
        "accounts": [{"id": "a1", "email": "e@example.com"}],
    }
    with patch("core.antigravity_switcher.sqlite3.connect", side_effect=sqlite3.OperationalError("write failed")):
        with pytest.raises(sqlite3.OperationalError):
            switcher.import_accounts(bad_bundle)
    assert switcher.crypto is original_crypto


def test_antigravity_import_accounts_reencrypts_existing_on_linux(tmp_path, monkeypatch):
    from core.antigravity_crypto import AntigravityCrypto
    from core.antigravity_switcher import AntigravityAccountManager

    old_crypto = AntigravityCrypto("11" * 32)
    new_key_hex = "22" * 32
    new_crypto = AntigravityCrypto(new_key_hex)

    db_path = tmp_path / "cloud.db"
    mgr = AntigravityAccountManager(crypto=old_crypto)
    mgr.get_cloud_db_path = MagicMock(return_value=db_path)

    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "CREATE TABLE accounts (id TEXT PRIMARY KEY, provider TEXT NOT NULL, email TEXT NOT NULL, name TEXT, "
        "avatar_url TEXT, token_json TEXT, quota_json TEXT, device_profile_json TEXT, device_history_json TEXT, "
        "created_at INTEGER NOT NULL, last_used INTEGER, status TEXT NOT NULL, status_reason TEXT, "
        "is_active INTEGER DEFAULT 0, proxy_url TEXT)"
    )
    conn.execute(
        "INSERT INTO accounts VALUES ('old1', 'google', 'old@example.com', 'Old', NULL, ?, NULL, NULL, NULL, 1, 1, 'active', NULL, 1, NULL)",
        (old_crypto.encrypt_payload({"access_token": "old_secret"}),),
    )
    conn.commit()
    conn.close()

    bundle = {
        "master_key_hex": new_key_hex,
        "accounts": [
            {
                "id": "new1",
                "email": "new@example.com",
                "token_json": new_crypto.encrypt_payload({"access_token": "new_secret"}),
                "is_active": 1,
            }
        ],
    }

    monkeypatch.setattr("core.antigravity_switcher.sys.platform", "linux")
    monkeypatch.setattr("core.antigravity_switcher.Path.home", lambda: tmp_path)
    assert mgr.import_accounts(bundle) == 1

    conn = sqlite3.connect(str(db_path))
    rows = {r[0]: (r[1], r[2]) for r in conn.execute("SELECT id, token_json, is_active FROM accounts").fetchall()}
    conn.close()

    assert rows["old1"][1] == 0
    assert rows["new1"][1] == 1
    assert mgr.crypto.decrypt_payload(rows["old1"][0]) == {"access_token": "old_secret"}
    assert mgr.crypto.decrypt_payload(rows["new1"][0]) == {"access_token": "new_secret"}


