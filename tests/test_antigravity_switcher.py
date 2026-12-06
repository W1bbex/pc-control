#!/usr/bin/env python3
"""Comprehensive unit tests for Antigravity Switcher engine and Telegram UI."""

import base64
import json
import sqlite3
import sys
import tempfile
from pathlib import Path

import pytest

# Ensure project root in sys.path
BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

import time
from unittest.mock import MagicMock, patch

from core.antigravity_crypto import (
    AntigravityCrypto,
    ProtobufHelper,
)
from core.antigravity_switcher import AntigravityAccountManager
from vds_bot.routers.antigravity_router import (
    route_antigravity_callback,
    route_antigravity_command,
)
from vds_bot.telegram_ui import TelegramBotApi

# =====================================================================
# 1. Crypto Tests
# =====================================================================

def test_crypto_roundtrip():
    # 32-byte key (64 hex characters)
    test_key_hex = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
    crypto = AntigravityCrypto(master_key_hex=test_key_hex)
    assert crypto.get_master_key() == bytes.fromhex(test_key_hex)

    data = {
        "access_token": "ya29.test_token_12345",
        "refresh_token": "1//test_refresh_token_67890",
        "expiry_timestamp": 1800000000,
        "is_gcp_tos": False,
    }

    enc = crypto.encrypt_payload(data)
    assert enc.startswith("agm_enc_v1:")
    assert len(enc.split(":")) == 4  # prefix + iv + tag + ct

    dec = crypto.decrypt_payload(enc)
    assert dec == data


def test_crypto_plain_json_fallback():
    crypto = AntigravityCrypto(master_key_hex="01" * 32)
    plain = '{"key": "value"}'
    assert crypto.decrypt_payload(plain) == {"key": "value"}
    assert crypto.decrypt_payload("") is None
    assert crypto.decrypt_payload(None) is None


# =====================================================================
# 2. Protobuf Serialization Tests
# =====================================================================

def test_protobuf_varint_and_len_delim():
    proto = ProtobufHelper()
    encoded = proto.encode_varint(300)
    val, pos = proto.read_varint(encoded, 0)
    assert val == 300
    assert pos == len(encoded)

    s_bytes = proto.encode_string(1, "hello")
    tag, pos = proto.read_varint(s_bytes, 0)
    assert tag >> 3 == 1
    assert tag & 7 == 2


def test_create_oauth_info_and_unified_entry():
    proto = ProtobufHelper()
    oauth_bytes = proto.create_oauth_info(
        access_token="test_at",
        refresh_token="test_rt",
        expiry_timestamp=1799999999,
        is_gcp_tos=False,
        id_token="test_id",
        email="user@gmail.com",
    )
    assert len(oauth_bytes) > 20
    assert b"test_at" in oauth_bytes
    assert b"test_rt" in oauth_bytes
    assert b"Bearer" in oauth_bytes

    unified_b64 = proto.create_unified_state_entry("oauthTokenInfoSentinelKey", oauth_bytes)
    assert isinstance(unified_b64, str)
    raw = base64.b64decode(unified_b64)
    assert b"oauthTokenInfoSentinelKey" in raw


def test_replace_unified_topic_entry():
    proto = ProtobufHelper()
    # Create entry A and entry B
    entry_a = proto.create_unified_topic_entry("keyA", b"payloadA")
    entry_b = proto.create_unified_topic_entry("keyB", b"payloadB")
    combined = entry_a + entry_b

    # Replace keyA with new payload
    replaced = proto.replace_unified_topic_entry(combined, "keyA", b"newPayloadA")
    assert b"keyA" in replaced
    assert b"keyB" in replaced
    assert base64.b64encode(b"newPayloadA") in replaced
    assert base64.b64encode(b"payloadA") not in replaced


def test_launch_ide_raises_runtime_error_when_binary_missing(tmp_path):
    from unittest.mock import patch

    with patch("core.antigravity_process.sys.platform", "win32"), \
         patch.dict("core.antigravity_process.os.environ", {"LOCALAPPDATA": str(tmp_path)}), \
         patch("core.antigravity_process.subprocess.Popen", side_effect=FileNotFoundError("Antigravity.exe")):
        with pytest.raises(RuntimeError, match="Failed to launch Antigravity IDE"):
            AntigravityAccountManager.launch_ide()


# =====================================================================
# 3. Account Manager Integration Tests (Isolated Temp DB)
# =====================================================================

@pytest.fixture
def temp_environment():
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        cloud_db = tmp / "cloud_accounts.db"
        vscdb_path = tmp / "state.vscdb"
        storage_path = tmp / "storage.json"

        # Init cloud_accounts.db
        conn = sqlite3.connect(str(cloud_db))
        conn.execute("""
            CREATE TABLE accounts (
                id TEXT PRIMARY KEY,
                provider TEXT NOT NULL,
                email TEXT NOT NULL,
                name TEXT,
                avatar_url TEXT,
                token_json TEXT,
                quota_json TEXT,
                device_profile_json TEXT,
                device_history_json TEXT,
                created_at INTEGER NOT NULL,
                last_used INTEGER,
                status TEXT NOT NULL,
                status_reason TEXT,
                is_active INTEGER DEFAULT 0,
                proxy_url TEXT
            )
        """)
        conn.execute("CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        conn.commit()
        conn.close()

        # Init state.vscdb
        v_conn = sqlite3.connect(str(vscdb_path))
        v_conn.execute("CREATE TABLE ItemTable (key TEXT PRIMARY KEY, value TEXT)")
        v_conn.commit()
        v_conn.close()

        # Init storage.json
        storage_path.write_text("{}", encoding="utf-8")

        test_key = "ab" * 32
        crypto = AntigravityCrypto(master_key_hex=test_key)
        mgr = AntigravityAccountManager(crypto=crypto)

        # Monkeypatch paths
        mgr.get_cloud_db_path = lambda: cloud_db
        mgr.get_ide_state_paths = lambda: (vscdb_path, storage_path)
        # Disable real process killing/launching
        mgr.is_ide_running = lambda: False
        mgr.kill_ide = lambda: None
        mgr.launch_ide = lambda: True

        yield {
            "mgr": mgr,
            "crypto": crypto,
            "cloud_db": cloud_db,
            "vscdb_path": vscdb_path,
            "storage_path": storage_path,
        }


def test_manager_list_and_best_account(temp_environment):
    mgr = temp_environment["mgr"]
    crypto = temp_environment["crypto"]
    cloud_db = temp_environment["cloud_db"]

    # Insert two test accounts
    token1 = crypto.encrypt_payload({"access_token": "at1", "refresh_token": "rt1", "expiry_timestamp": 1900000000})
    quota1 = crypto.encrypt_payload({"gemini-3.1-pro-high": {"percentage": 20, "resetTime": "2026-10-15T00:00:00Z"}})
    dev1 = json.dumps({"schemaVersion": 1, "profile": {"machineId": "m1", "macMachineId": "mac1", "devDeviceId": "dev1", "sqmId": "{sqm1}"}})

    token2 = crypto.encrypt_payload({"access_token": "at2", "refresh_token": "rt2", "expiry_timestamp": 1900000000})
    quota2 = crypto.encrypt_payload({"gemini-3.1-pro-high": {"percentage": 100, "resetTime": "2026-10-15T00:00:00Z"}})
    dev2 = json.dumps({"schemaVersion": 1, "profile": {"machineId": "m2", "macMachineId": "mac2", "devDeviceId": "dev2", "sqmId": "{sqm2}"}})

    conn = sqlite3.connect(str(cloud_db))
    conn.execute(
        "INSERT INTO accounts (id, provider, email, name, token_json, quota_json, device_profile_json, created_at, last_used, status, is_active) "
        "VALUES (?, 'google', ?, ?, ?, ?, ?, 1000, 1000, 'active', 1)",
        ("acc1", "acc1@gmail.com", "Account One", token1, quota1, dev1),
    )
    conn.execute(
        "INSERT INTO accounts (id, provider, email, name, token_json, quota_json, device_profile_json, created_at, last_used, status, is_active) "
        "VALUES (?, 'google', ?, ?, ?, ?, ?, 1000, 500, 'active', 0)",
        ("acc2", "acc2@gmail.com", "Account Two", token2, quota2, dev2),
    )
    conn.commit()
    conn.close()

    accounts = mgr.list_accounts()
    assert len(accounts) == 2
    assert accounts[0]["email"] == "acc1@gmail.com"
    assert accounts[0]["is_active"] is True
    assert accounts[0]["models_quota"]["gemini-3.1-pro-high"]["percentage"] == 20

    active = mgr.get_active_account()
    assert active["id"] == "acc1"

    # Best account should pick acc2 because it has 100% quota and acc1 has only 20%
    best = mgr.find_best_account()
    assert best is not None
    assert best["id"] == "acc2"


def test_manager_switch_account(temp_environment):
    mgr = temp_environment["mgr"]
    crypto = temp_environment["crypto"]
    cloud_db = temp_environment["cloud_db"]
    vscdb_path = temp_environment["vscdb_path"]
    storage_path = temp_environment["storage_path"]

    token = crypto.encrypt_payload({"access_token": "sw_at", "refresh_token": "sw_rt", "expiry_timestamp": 1900000000})
    quota = crypto.encrypt_payload({"gemini-3.7-flash-high": {"percentage": 90}})
    dev = json.dumps({"schemaVersion": 1, "profile": {"machineId": "sw_m", "macMachineId": "sw_mac", "devDeviceId": "sw_dev", "sqmId": "{sw_sqm}"}})

    conn = sqlite3.connect(str(cloud_db))
    conn.execute(
        "INSERT INTO accounts (id, provider, email, name, token_json, quota_json, device_profile_json, created_at, last_used, status, is_active) "
        "VALUES ('target_id', 'google', 'target@test.com', 'Target User', ?, ?, ?, 1000, 1000, 'active', 0)",
        (token, quota, dev),
    )
    conn.commit()
    conn.close()

    res = mgr.switch_account("target_id", restart_ide=False)
    assert res["success"] is True
    assert res["email"] == "target@test.com"

    # Verify cloud_accounts.db updated
    c_conn = sqlite3.connect(str(cloud_db))
    row = c_conn.execute("SELECT is_active FROM accounts WHERE id = 'target_id'").fetchone()
    assert row[0] == 1
    c_conn.close()

    # Verify storage.json has new machine IDs
    st_data = json.loads(storage_path.read_text(encoding="utf-8"))
    assert st_data.get("telemetry.machineId") == "sw_m"
    assert st_data.get("telemetry.devDeviceId") == "sw_dev"

    # Verify state.vscdb injected
    v_conn = sqlite3.connect(str(vscdb_path))
    v_rows = dict(v_conn.execute("SELECT key, value FROM ItemTable").fetchall())
    v_conn.close()

    assert "antigravityAuthStatus" in v_rows
    auth_obj = json.loads(v_rows["antigravityAuthStatus"])
    assert auth_obj["email"] == "target@test.com"
    assert auth_obj["apiKey"] == "sw_at"
    assert v_rows.get("antigravityOnboarding") == "true"
    assert v_rows.get("storage.serviceMachineId") == "sw_dev"
    assert "antigravityUnifiedStateSync.oauthToken" in v_rows


def test_manager_export_import(temp_environment):
    mgr = temp_environment["mgr"]
    crypto = temp_environment["crypto"]
    cloud_db = temp_environment["cloud_db"]

    token = crypto.encrypt_payload({"access_token": "exp_at", "refresh_token": "exp_rt"})
    conn = sqlite3.connect(str(cloud_db))
    conn.execute(
        "INSERT INTO accounts (id, provider, email, name, token_json, quota_json, device_profile_json, created_at, last_used, status, is_active) "
        "VALUES ('exp_id', 'google', 'export@test.com', 'Export User', ?, NULL, NULL, 1000, 1000, 'active', 1)",
        (token,),
    )
    conn.commit()
    conn.close()

    bundle = mgr.export_accounts()
    assert bundle["version"] == 1
    assert len(bundle["accounts"]) == 1
    assert bundle["accounts"][0]["email"] == "export@test.com"
    assert bundle["accounts"][0]["token_decrypted"]["access_token"] == "exp_at"

    # Test import into a fresh db
    with tempfile.TemporaryDirectory() as tmp2:
        new_db = Path(tmp2) / "new_cloud.db"
        mgr2 = AntigravityAccountManager(crypto=crypto)
        mgr2.get_cloud_db_path = lambda: new_db
        count = mgr2.import_accounts(bundle)
        assert count == 1
        accs = mgr2.list_accounts()
        assert len(accs) == 1
        assert accs[0]["email"] == "export@test.com"


# =====================================================================
# 4. Telegram UI & Router Tests
# =====================================================================

def test_telegram_ui_rendering():
    ui = TelegramBotApi("mock_token")
    mock_data = {
        "accounts": [
            {
                "id": "acc1",
                "email": "user1@gmail.com",
                "name": "User 1",
                "is_active": True,
                "min_quota": 80,
                "reset_time": "2026-10-15T03:00:00Z",
                "models_quota": {
                    "gemini-3.1-pro-high": {"percentage": 85},
                    "gemini-3.7-flash-high": {"percentage": 100},
                },
            },
            {
                "id": "acc2",
                "email": "user2@gmail.com",
                "name": "User 2",
                "is_active": False,
                "min_quota": 100,
                "reset_time": None,
                "models_quota": {},
            },
        ],
        "active": {
            "id": "acc1",
            "email": "user1@gmail.com",
            "name": "User 1",
            "is_active": True,
            "min_quota": 80,
            "reset_time": "2026-10-15T03:00:00Z",
            "models_quota": {
                "gemini-3.1-pro-high": {"percentage": 85},
                "gemini-3.7-flash-high": {"percentage": 100},
            },
        },
        "is_running": True,
    }

    text = ui.antigravity_card_text(mock_data)
    assert "Antigravity • Управление аккаунтами" in text
    assert "User 1" in text
    assert "user1@gmail.com" in text
    assert "Gemini 3.1 Pro" in text
    assert "85%" in text
    assert "User 2" in text

    markup = ui.antigravity_card_markup(mock_data)
    buttons = [btn["callback_data"] for row in markup["inline_keyboard"] for btn in row]
    assert "ag_noop" in buttons
    assert "ag_switch:acc2" in buttons
    assert "ag_switch:auto" in buttons
    assert "ag_restart" in buttons
    assert "ag_refresh" in buttons


class DummyApp:
    def __init__(self):
        self.pending_antigravity_cmd_ids = {}
        self.published_actions = []
        self.answered_callbacks = []
        self.sent_messages = []
        self.ui = self
        self.mqtt = self
        self.desktop_status = "online"

    def publish_desktop_action(self, action, args=None, command_id=None):
        self.published_actions.append((action, args))
        return command_id or f"cmd_{len(self.published_actions)}"

    def answer_callback(self, cb_id, text=None, alert=False):
        self.answered_callbacks.append((cb_id, text, alert))

    def send_message(self, chat_id, text, reply_markup=None, message_id=None):
        self.sent_messages.append((chat_id, text, reply_markup, message_id))


def test_antigravity_router_commands():
    app = DummyApp()
    assert route_antigravity_command(app, 123, "/antigravity") is True
    assert len(app.published_actions) == 1
    assert app.published_actions[0][0] == "antigravity_list"

    assert route_antigravity_command(app, 123, "/ag auto") is True
    assert len(app.published_actions) == 2
    assert app.published_actions[1][0] == "antigravity_switch"
    assert app.published_actions[1][1]["account_id"] == "auto"

    assert route_antigravity_command(app, 123, "/ag restart") is True
    assert len(app.published_actions) == 3
    assert app.published_actions[2][0] == "antigravity_restart"


def test_antigravity_router_callbacks():
    app = DummyApp()
    assert route_antigravity_callback(app, "ag_noop", 123, 456, "cb_1") is True
    assert len(app.answered_callbacks) == 1
    assert "уже активен" in app.answered_callbacks[0][1]

    assert route_antigravity_callback(app, "ag_switch:acc_test", 123, 456, "cb_2") is True
    assert len(app.published_actions) == 1
    assert app.published_actions[0][0] == "antigravity_switch"
    assert app.published_actions[0][1]["account_id"] == "acc_test"

    assert route_antigravity_callback(app, "ag_restart", 123, 456, "cb_3") is True
    assert len(app.published_actions) == 2
    assert app.published_actions[1][0] == "antigravity_restart"


def test_refresh_token_rejects_missing_access_token_in_oauth_response(temp_environment):
    import io
    from unittest.mock import patch

    mgr = temp_environment["mgr"]
    crypto = temp_environment["crypto"]
    cloud_db = temp_environment["cloud_db"]

    enc_token = crypto.encrypt_payload({"access_token": "old_at", "refresh_token": "rt1", "expiry_timestamp": 0})
    conn = sqlite3.connect(str(cloud_db))
    conn.execute(
        "INSERT INTO accounts (id, provider, email, name, token_json, quota_json, device_profile_json, created_at, last_used, status, is_active) "
        "VALUES (?, 'google', ?, ?, ?, '', '{}', 1000, 1000, 'active', 0)",
        ("acc_bad_refresh", "badrefresh@gmail.com", "BadRefresh", enc_token),
    )
    conn.commit()
    conn.close()

    class _FakeResp(io.BytesIO):
        def __enter__(self):
            return self
        def __exit__(self, exc_type, exc, tb):
            return False

    row = {"id": "acc_bad_refresh", "email": "badrefresh@gmail.com", "token_json": enc_token}
    with patch("urllib.request.urlopen", return_value=_FakeResp(b'{"expires_in": 3600}')):
        with pytest.raises(ValueError, match="access_token"):
            mgr.refresh_token_if_needed(row)


def test_switch_account_aborts_before_killing_ide_on_missing_access_token(temp_environment):
    from unittest.mock import MagicMock

    mgr = temp_environment["mgr"]
    crypto = temp_environment["crypto"]
    cloud_db = temp_environment["cloud_db"]
    storage_path = temp_environment["storage_path"]

    enc_token = crypto.encrypt_payload({"access_token": "", "refresh_token": "rt", "expiry_timestamp": 1900000000})
    dev = json.dumps({"schemaVersion": 1, "profile": {"machineId": "m9", "macMachineId": "mac9", "devDeviceId": "dev9", "sqmId": "{sqm9}"}})
    conn = sqlite3.connect(str(cloud_db))
    conn.execute(
        "INSERT INTO accounts (id, provider, email, name, token_json, quota_json, device_profile_json, created_at, last_used, status, is_active) "
        "VALUES (?, 'google', ?, ?, ?, '', ?, 1000, 1000, 'active', 0)",
        ("acc_empty_at", "emptyat@gmail.com", "EmptyAt", enc_token, dev),
    )
    conn.commit()
    conn.close()

    kill_mock = MagicMock()
    mgr.is_ide_running = lambda: True
    mgr.kill_ide = kill_mock
    mgr.refresh_token_if_needed = MagicMock(return_value={"access_token": None, "refresh_token": "rt"})

    with pytest.raises(ValueError, match="access_token"):
        mgr.switch_account("acc_empty_at")

    kill_mock.assert_not_called()
    assert storage_path.read_text(encoding="utf-8") == "{}"


def test_create_oauth_info_allows_optional_refresh_and_rejects_empty_access():
    payload = ProtobufHelper.create_oauth_info("at_only", None, 1900000000)
    assert isinstance(payload, bytes) and len(payload) > 0

    with pytest.raises(ValueError, match="access_token"):
        ProtobufHelper.create_oauth_info("", "rt", 1900000000)


def test_list_accounts_corrupt_or_empty_quota_not_ranked_as_100(temp_environment):
    mgr = temp_environment["mgr"]
    crypto = temp_environment["crypto"]
    cloud_db = temp_environment["cloud_db"]

    tok = crypto.encrypt_payload({"access_token": "at", "refresh_token": "rt", "expiry_timestamp": 1900000000})
    good_quota = crypto.encrypt_payload({"gemini-3.1-pro-high": {"percentage": 45, "resetTime": "2026-10-15T00:00:00Z"}})
    conn = sqlite3.connect(str(cloud_db))
    conn.execute(
        "INSERT INTO accounts (id, provider, email, name, token_json, quota_json, device_profile_json, created_at, last_used, status, is_active) "
        "VALUES (?, 'google', ?, ?, ?, ?, '{}', 1000, 900, 'active', 1)",
        ("acc_good", "good@gmail.com", "Good", tok, good_quota),
    )
    conn.execute(
        "INSERT INTO accounts (id, provider, email, name, token_json, quota_json, device_profile_json, created_at, last_used, status, is_active) "
        "VALUES (?, 'google', ?, ?, ?, ?, '{}', 1000, 100, 'active', 0)",
        ("acc_corrupt", "corrupt@gmail.com", "Corrupt", tok, "corrupt-cipher-text"),
    )
    conn.commit()
    conn.close()

    accounts = {a["id"]: a for a in mgr.list_accounts()}
    assert accounts["acc_corrupt"]["min_quota"] == 0
    assert accounts["acc_corrupt"]["has_quota_data"] is False
    assert accounts["acc_good"]["min_quota"] == 45
    assert accounts["acc_good"]["has_quota_data"] is True

    best = mgr.find_best_account()
    assert best is not None
    assert best["id"] == "acc_good"


def test_list_accounts_parses_nested_models_and_quota_groups(temp_environment):
    mgr = temp_environment["mgr"]
    crypto = temp_environment["crypto"]
    cloud_db = temp_environment["cloud_db"]

    tok = crypto.encrypt_payload({"access_token": "at", "refresh_token": "rt", "expiry_timestamp": 1900000000})
    nested_quota_low = crypto.encrypt_payload({
        "models": {
            "gemini-4-hydrogen-xhigh": {"percentage": 100, "resetTime": "2026-11-16T02:33:59Z", "display_name": "Gemini 4 Hydrogen (XHigh)"},
            "gemini-4-argon-high": {"percentage": 96, "resetTime": "2026-11-21T12:41:44Z", "display_name": "Gemini 4 Argon (High)"},
        },
        "quota_groups": [
            {
                "display_name": "Gemini Models",
                "buckets": [
                    {"bucket_id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.43, "reset_time": "2026-11-21T09:53:13Z"},
                    {"bucket_id": "gemini-5h", "window": "5h", "remaining_fraction": 1.0, "reset_time": "2026-11-16T02:34:00Z"},
                ],
            }
        ],
        "subscription_tier": "Google AI Pro",
        "is_forbidden": False,
    })
    nested_quota_high = crypto.encrypt_payload({
        "models": {
            "gemini-4-hydrogen-xhigh": {"percentage": 100, "resetTime": "2026-11-16T02:34:05Z"},
        },
        "quota_groups": [
            {
                "display_name": "Gemini Models",
                "buckets": [
                    {"bucket_id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.86, "reset_time": "2026-11-22T01:25:46Z"},
                ],
            }
        ],
        "is_forbidden": False,
    })
    forbidden_quota = crypto.encrypt_payload({
        "models": {"gemini-4-hydrogen-xhigh": {"percentage": 100}},
        "is_forbidden": True,
    })

    conn = sqlite3.connect(str(cloud_db))
    conn.execute(
        "INSERT INTO accounts (id, provider, email, name, token_json, quota_json, device_profile_json, created_at, last_used, status, is_active) "
        "VALUES (?, 'google', ?, ?, ?, ?, '{}', 1000, 1000, 'active', 1)",
        ("acc_low", "low@gmail.com", "LowWeekly", tok, nested_quota_low),
    )
    conn.execute(
        "INSERT INTO accounts (id, provider, email, name, token_json, quota_json, device_profile_json, created_at, last_used, status, is_active) "
        "VALUES (?, 'google', ?, ?, ?, ?, '{}', 1000, 900, 'active', 0)",
        ("acc_high", "high@gmail.com", "HighWeekly", tok, nested_quota_high),
    )
    conn.execute(
        "INSERT INTO accounts (id, provider, email, name, token_json, quota_json, device_profile_json, created_at, last_used, status, is_active) "
        "VALUES (?, 'google', ?, ?, ?, ?, '{}', 1000, 800, 'active', 0)",
        ("acc_forb", "forb@gmail.com", "Forbidden", tok, forbidden_quota),
    )
    conn.commit()
    conn.close()

    accounts = {a["id"]: a for a in mgr.list_accounts()}
    assert accounts["acc_low"]["has_quota_data"] is True
    assert accounts["acc_low"]["min_quota"] == 43
    assert accounts["acc_low"]["reset_time"] == "2026-11-16T02:33:59Z"
    assert accounts["acc_low"]["models_quota"]["gemini-4-hydrogen-xhigh"]["percentage"] == 100
    assert accounts["acc_low"]["subscription_tier"] == "Google AI Pro"
    assert accounts["acc_high"]["min_quota"] == 86

    best = mgr.find_best_account()
    assert best is not None
    assert best["id"] == "acc_high"


def test_telegram_ui_disambiguates_duplicate_account_names_and_renders_groups():
    ui = TelegramBotApi("mock_token")
    accounts = [
        {
            "id": "a1",
            "email": "active@gmail.com",
            "name": "ActiveUser",
            "is_active": True,
            "min_quota": 43,
            "has_quota_data": True,
            "reset_time": "2026-11-16T02:33:59Z",
            "models_quota": {
                "gemini-4-hydrogen-xhigh": {"percentage": 100},
                "gemini-4-argon-high": {"percentage": 96},
            },
            "quota_groups": [
                {
                    "display_name": "Gemini Models",
                    "buckets": [
                        {"bucket_id": "gemini-weekly", "window": "weekly", "percentage": 43},
                        {"bucket_id": "gemini-5h", "window": "5h", "percentage": 100},
                    ],
                }
            ],
        },
        {
            "id": "a2",
            "email": "w1bbex69@gmail.com",
            "name": "W1bbex",
            "is_active": False,
            "min_quota": 58,
            "has_quota_data": True,
            "models_quota": {},
        },
        {
            "id": "a3",
            "email": "w1bbex52@gmail.com",
            "name": "W1bbex",
            "is_active": False,
            "min_quota": 86,
            "has_quota_data": True,
            "models_quota": {},
        },
    ]
    data = {"accounts": accounts, "active": accounts[0], "is_running": True}

    text = ui.antigravity_card_text(data)
    assert "Gemini 4 Hydrogen" in text
    assert "Gemini 4 Argon" in text
    assert "Лимиты групп" in text
    assert "W1bbex (w1bbex69)" in text
    assert "W1bbex (w1bbex52)" in text
    assert "58%" in text
    assert "86%" in text

    markup = ui.antigravity_card_markup(data)
    btn_texts = [btn["text"] for row in markup["inline_keyboard"] for btn in row]
    assert "W1bbex (w1bbex69) (58%)" in btn_texts
    assert "W1bbex (w1bbex52) (86%)" in btn_texts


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

def test_antigravity_find_best_account_checks_primary_quota():
    """Verify account with high quota on primary model is selected despite 0% on secondary model."""
    mgr = AntigravityAccountManager.__new__(AntigravityAccountManager)
    mgr.list_accounts = MagicMock(return_value=[
        {
            "id": 1,
            "status": "active",
            "has_valid_token": True,
            "has_quota_data": True,
            "min_quota": 0,  # min over all models is 0 because old flash model expired
            "models_quota": {
                "gemini-3.1-pro-high": {"percentage": 100},
                "gemini-legacy": {"percentage": 0},
            },
            "is_active": False,
            "last_used": 0,
        }
    ])

    best = mgr.find_best_account(preferred_model="gemini-3.1-pro-high")
    assert best is not None
    assert best["id"] == 1

def test_antigravity_refresh_token_refuses_expired_token_on_network_failure():
    """Verify refresh_token_if_needed raises when token is expired and network call fails."""
    mgr = AntigravityAccountManager.__new__(AntigravityAccountManager)
    mgr.crypto = MagicMock()
    # Token expired 10 seconds ago
    expired_token = {
        "access_token": "old_expired_tok",
        "refresh_token": "valid_refresh_tok",
        "expiry_timestamp": int(time.time()) - 10,
    }
    mgr.crypto.decrypt_payload.return_value = expired_token

    with patch("urllib.request.urlopen", side_effect=OSError("Network unreachable")):
        with pytest.raises(OSError):
            mgr.refresh_token_if_needed({"email": "test@gmail.com", "token_json": "{}"})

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

def test_antigravity_crypto_master_key_fallback_to_portable(tmp_path, monkeypatch):
    """Verify AntigravityCrypto falls back to portable master_key.hex when Local State is absent."""
    fake_home = tmp_path / "home"
    portable_dir = fake_home / ".antigravity-agent"
    portable_dir.mkdir(parents=True)
    portable_key = portable_dir / "master_key.hex"
    expected_hex = "0102030405060708090a0b0c0d0e0f10" * 2
    portable_key.write_text(expected_hex, encoding="utf-8")

    monkeypatch.setattr(Path, "home", lambda: fake_home)
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata_empty"))

    crypto = AntigravityCrypto()
    key_bytes = crypto.get_master_key()
    assert key_bytes == bytes.fromhex(expected_hex)

def test_antigravity_manager_recognizes_ide_process_variant():
    """Verify is_ide_running and kill_ide handle 'Antigravity IDE.exe' process name."""
    mock_proc = MagicMock()
    mock_proc.info = {"pid": 5555, "name": "Antigravity IDE.exe"}

    with patch("psutil.process_iter", return_value=[mock_proc]):
        assert AntigravityAccountManager.is_ide_running() is True

def test_antigravity_manager_switch_account_raises_when_vscdb_missing(tmp_path):
    """Verify switch_account raises FileNotFoundError when state.vscdb does not exist."""
    db_path = tmp_path / "cloud_accounts.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "CREATE TABLE accounts (id TEXT PRIMARY KEY, email TEXT, token_json TEXT, is_active INTEGER, last_used INTEGER)"
    )
    conn.execute(
        "INSERT INTO accounts VALUES ('acc1', 'a@b.com', '{\"access_token\": \"abc\"}', 0, 0)"
    )
    conn.commit()
    conn.close()

    mgr = AntigravityAccountManager()
    mgr.get_cloud_db_path = MagicMock(return_value=db_path)
    mgr.refresh_token_if_needed = MagicMock(return_value={"access_token": "valid_token"})
    mgr.get_ide_state_paths = MagicMock(return_value=(tmp_path / "missing.vscdb", tmp_path / "storage.json"))
    mgr.kill_ide = MagicMock()
    mgr.is_ide_running = MagicMock(return_value=False)

    with pytest.raises(FileNotFoundError, match="state.vscdb"):
        mgr.switch_account("acc1", restart_ide=False)
    mgr.kill_ide.assert_not_called()

def test_extracted_antigravity_crypto_and_protobuf_helpers():
    from core.antigravity_crypto import ProtobufHelper
    encoded = ProtobufHelper.encode_varint(300)
    val, pos = ProtobufHelper.read_varint(encoded, 0)
    assert val == 300
    assert pos == len(encoded)

    oauth_bytes = ProtobufHelper.create_oauth_info("token123", "refresh123", 1800000000)
    assert b"token123" in oauth_bytes
    assert b"Bearer" in oauth_bytes

def test_extracted_antigravity_process_helpers():
    from core.antigravity_process import is_ide_running, kill_ide
    mock_proc = MagicMock()
    mock_proc.info = {"pid": 9999, "name": "antigravity.exe"}

    with patch("core.antigravity_process.psutil.process_iter", return_value=[mock_proc]):
        assert is_ide_running() is True

    with patch("core.antigravity_process.psutil.process_iter", return_value=[mock_proc]), \
         patch("core.antigravity_process.psutil.wait_procs", return_value=([mock_proc], [])):
        kill_ide(timeout_sec=0.1)
        assert mock_proc.terminate.called

def test_antigravity_crypto_topic_entry_buffer_bounds_check():
    """Verify replace_unified_topic_entry handles malformed varint length without raising IndexError."""
    from core.antigravity_crypto import ProtobufHelper
    corrupted_entry = bytes([0x0A, 100, 0x01, 0x02])
    res = ProtobufHelper.replace_unified_topic_entry(corrupted_entry, "test_sentinel", b"payload")
    assert len(res) > 0


def test_antigravity_crypto_rejects_non_dict_and_negative_varint():
    from core.antigravity_crypto import AntigravityCrypto, ProtobufHelper

    crypto = AntigravityCrypto("11" * 32)
    assert crypto.decrypt_payload("[1, 2, 3]") is None
    assert crypto.decrypt_payload(crypto.encrypt_payload([1, 2])) is None

    with pytest.raises(ValueError):
        ProtobufHelper.encode_varint(-1)


def test_antigravity_refresh_loads_oauth_env_lazily_and_handles_bad_expiry(tmp_path, monkeypatch):
    import core.antigravity_switcher as sw

    db_path = tmp_path / "cloud.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE accounts (id TEXT PRIMARY KEY, token_json TEXT)")
    conn.execute("INSERT INTO accounts VALUES ('a1', '{}')")
    conn.commit()
    conn.close()

    mgr = sw.AntigravityAccountManager()
    mgr.get_cloud_db_path = MagicMock(return_value=db_path)
    mgr.crypto = MagicMock()
    mgr.crypto.decrypt_payload.return_value = {
        "access_token": "old",
        "refresh_token": "ref",
        "expiry_timestamp": "not-a-number",
    }
    mgr.crypto.encrypt_payload.return_value = "enc-new"

    monkeypatch.setattr(sw, "DEFAULT_CLIENT_ID", "")
    monkeypatch.setattr(sw, "DEFAULT_CLIENT_SECRET", "")
    monkeypatch.setenv("ANTIGRAVITY_CLIENT_ID", "lazy-cid")
    monkeypatch.setenv("ANTIGRAVITY_CLIENT_SECRET", "lazy-csec")

    captured = {}
    fake_resp = MagicMock()
    fake_resp.__enter__.return_value = fake_resp
    fake_resp.read.return_value = b'{"access_token": "fresh_tok", "expires_in": 3600}'

    def fake_urlopen(req, timeout=15):
        captured["body"] = req.data.decode("utf-8")
        return fake_resp

    with patch("urllib.request.urlopen", side_effect=fake_urlopen):
        tok = mgr.refresh_token_if_needed({"id": "a1", "email": "u@example.com", "token_json": "raw"})

    assert tok["access_token"] == "fresh_tok"
    assert "client_id=lazy-cid" in captured["body"]
    assert "client_secret=lazy-csec" in captured["body"]


def test_antigravity_switch_account_does_not_wipe_storage_on_permission_error(tmp_path):
    from core.antigravity_switcher import AntigravityAccountManager

    db_path = tmp_path / "cloud.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "CREATE TABLE accounts (id TEXT PRIMARY KEY, provider TEXT, email TEXT, name TEXT, "
        "token_json TEXT, quota_json TEXT, device_profile_json TEXT, device_history_json TEXT, "
        "created_at INTEGER, last_used INTEGER, status TEXT, status_reason TEXT, is_active INTEGER, proxy_url TEXT)"
    )
    conn.execute(
        "INSERT INTO accounts VALUES ('a1', 'google', 'u@example.com', 'User', '{}', NULL, NULL, NULL, 1, 1, 'active', NULL, 0, NULL)"
    )
    conn.commit()
    conn.close()

    storage_path = tmp_path / "storage.json"
    storage_path.write_text('{"existing": "keep"}', encoding="utf-8")
    vscdb_path = tmp_path / "state.vscdb"
    vscdb_path.write_bytes(b"")

    mgr = AntigravityAccountManager()
    mgr.get_cloud_db_path = MagicMock(return_value=db_path)
    mgr.get_ide_state_paths = MagicMock(return_value=(vscdb_path, storage_path))
    mgr.refresh_token_if_needed = MagicMock(return_value={"access_token": "tok"})
    mgr.is_ide_running = MagicMock(return_value=False)

    orig_read_text = Path.read_text

    def failing_read_text(self, *args, **kwargs):
        if self == storage_path:
            raise PermissionError("file locked")
        return orig_read_text(self, *args, **kwargs)

    with patch.object(Path, "read_text", failing_read_text):
        with pytest.raises(PermissionError):
            mgr.switch_account("a1", restart_ide=False)

    assert storage_path.read_text(encoding="utf-8") == '{"existing": "keep"}'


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
