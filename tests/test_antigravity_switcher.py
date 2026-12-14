#!/usr/bin/env python3
"""Comprehensive unit tests for Antigravity Switcher engine and Telegram UI."""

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
)
from core.antigravity_switcher import AntigravityAccountManager

# =====================================================================
# 1. Crypto Tests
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


def test_find_best_account_selects_fallback_when_quota_data_missing(temp_environment):
    mgr = temp_environment["mgr"]
    crypto = temp_environment["crypto"]
    cloud_db = temp_environment["cloud_db"]

    tok = crypto.encrypt_payload({"access_token": "at", "refresh_token": "rt", "expiry_timestamp": 1900000000})
    zero_quota = crypto.encrypt_payload({"models": {"gemini-3-flash": {"percentage": 0}}})

    conn = sqlite3.connect(str(cloud_db))
    conn.execute(
        "INSERT INTO accounts (id, provider, email, name, token_json, quota_json, device_profile_json, created_at, last_used, status, is_active) "
        "VALUES (?, 'google', ?, ?, ?, ?, '{}', 1000, 100, 'active', 1)",
        ("acc_active", "active@gmail.com", "Active", tok, zero_quota),
    )
    conn.execute(
        "INSERT INTO accounts (id, provider, email, name, token_json, quota_json, device_profile_json, created_at, last_used, status, is_active) "
        "VALUES (?, 'google', ?, ?, ?, ?, '{}', 1000, 50, 'active', 0)",
        ("acc_missing_quota", "missing@gmail.com", "Missing", tok, "corrupt-or-empty"),
    )
    conn.commit()
    conn.close()

    best = mgr.find_best_account()
    assert best is not None
    assert best["id"] == "acc_missing_quota"


def test_refresh_token_handles_non_dict_and_null_expires_in(temp_environment):
    mgr = temp_environment["mgr"]
    crypto = temp_environment["crypto"]
    cloud_db = temp_environment["cloud_db"]

    tok = crypto.encrypt_payload({"access_token": "old_at", "refresh_token": "rt", "expiry_timestamp": 0})
    conn = sqlite3.connect(str(cloud_db))
    conn.execute(
        "INSERT INTO accounts (id, provider, email, name, token_json, quota_json, device_profile_json, created_at, last_used, status, is_active) "
        "VALUES (?, 'google', ?, ?, ?, NULL, '{}', 1000, 100, 'active', 1)",
        ("acc_oauth", "oauth@gmail.com", "OAuth", tok),
    )
    conn.commit()
    conn.close()

    row = {"id": "acc_oauth", "email": "oauth@gmail.com", "token_json": tok}

    class FakeResp:
        def __init__(self, body):
            self._body = body

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return self._body

    with patch("urllib.request.urlopen", return_value=FakeResp(b'["bad"]')):
        with pytest.raises(ValueError, match="not a JSON object"):
            mgr.refresh_token_if_needed(row, force=True)

    with patch("urllib.request.urlopen", return_value=FakeResp(b'{"access_token": "new_at", "expires_in": null}')):
        refreshed = mgr.refresh_token_if_needed(row, force=True)
    assert refreshed["access_token"] == "new_at"
    assert refreshed["expiry_timestamp"] > int(time.time())


def test_switch_account_handles_null_device_profile_without_crashing(temp_environment, tmp_path):
    mgr = temp_environment["mgr"]
    crypto = temp_environment["crypto"]
    cloud_db = temp_environment["cloud_db"]

    tok = crypto.encrypt_payload({"access_token": "at_ok", "refresh_token": "rt", "expiry_timestamp": int(time.time()) + 3600})
    conn = sqlite3.connect(str(cloud_db))
    conn.execute(
        "INSERT INTO accounts (id, provider, email, name, token_json, quota_json, device_profile_json, created_at, last_used, status, is_active) "
        "VALUES (?, 'google', ?, ?, ?, NULL, ?, 1000, 100, 'active', 0)",
        ("acc_null_prof", "nullprof@gmail.com", "NullProf", tok, '{"profile": null}'),
    )
    conn.commit()
    conn.close()

    ide_dir = tmp_path / "ide_state"
    ide_dir.mkdir()
    vscdb = ide_dir / "state.vscdb"
    storage = ide_dir / "storage.json"
    storage.write_text('{"existing": 1}', encoding="utf-8")
    vsc = sqlite3.connect(str(vscdb))
    vsc.execute("CREATE TABLE ItemTable (key TEXT PRIMARY KEY, value TEXT)")
    vsc.commit()
    vsc.close()

    mgr.get_ide_state_paths = MagicMock(return_value=(vscdb, storage))
    mgr.is_ide_running = MagicMock(return_value=False)

    res = mgr.switch_account("acc_null_prof", restart_ide=False)
    assert res["email"] == "nullprof@gmail.com"


def test_switch_account_rollback_cleans_wal_sidecars_and_import_rolls_back_key_on_commit_error(temp_environment, tmp_path, monkeypatch):
    mgr = temp_environment["mgr"]
    crypto = temp_environment["crypto"]
    cloud_db = temp_environment["cloud_db"]

    tok = crypto.encrypt_payload({"access_token": "at_ok", "refresh_token": "rt", "expiry_timestamp": int(time.time()) + 3600})
    conn = sqlite3.connect(str(cloud_db))
    conn.execute(
        "INSERT INTO accounts (id, provider, email, name, token_json, quota_json, device_profile_json, created_at, last_used, status, is_active) "
        "VALUES (?, 'google', ?, ?, ?, NULL, '{}', 1000, 100, 'active', 0)",
        ("acc_rb", "rb@gmail.com", "RB", tok),
    )
    conn.commit()
    conn.close()

    ide_dir = tmp_path / "ide_rb"
    ide_dir.mkdir()
    vscdb = ide_dir / "state.vscdb"
    vsc = sqlite3.connect(str(vscdb))
    vsc.execute("CREATE TABLE ItemTable (key TEXT PRIMARY KEY, value TEXT)")
    vsc.commit()
    vsc.close()
    wal = Path(f"{vscdb}-wal")
    shm = Path(f"{vscdb}-shm")
    wal.write_bytes(b"stale-wal")
    shm.write_bytes(b"stale-shm")

    mgr.get_ide_state_paths = MagicMock(return_value=(vscdb, None))
    mgr.is_ide_running = MagicMock(return_value=False)

    orig_connect = sqlite3.connect
    cloud_connects = 0

    def fail_cloud_update(path, *args, **kwargs):
        nonlocal cloud_connects
        if Path(path) == cloud_db:
            cloud_connects += 1
            if cloud_connects >= 2:
                raise RuntimeError("cloud db write failed")
        return orig_connect(path, *args, **kwargs)

    with patch("core.antigravity_switcher.sqlite3.connect", side_effect=fail_cloud_update):
        with pytest.raises(RuntimeError, match="cloud db write failed"):
            mgr.switch_account("acc_rb", restart_ide=False)
    assert not wal.exists()
    assert not shm.exists()

    # import_accounts writes master_key.hex before commit and rolls it back if commit raises
    key_dir = tmp_path / ".antigravity-agent"
    key_dir.mkdir()
    key_file = key_dir / "master_key.hex"
    key_file.write_text("00" * 32, encoding="utf-8")
    monkeypatch.setattr("core.antigravity_switcher.sys.platform", "linux")
    monkeypatch.setattr("core.antigravity_switcher.Path.home", lambda: tmp_path)

    fake_conn = MagicMock()
    fake_conn.execute.return_value.fetchall.return_value = []
    fake_conn.commit.side_effect = sqlite3.OperationalError("commit failed")
    with patch("core.antigravity_switcher.sqlite3.connect", return_value=fake_conn):
        with pytest.raises(sqlite3.OperationalError, match="commit failed"):
            mgr.import_accounts({
                "master_key_hex": "ff" * 32,
                "accounts": [{"id": "a1", "email": "a1@test.com", "token_decrypted": {"access_token": "x"}}],
            })
    assert key_file.read_text(encoding="utf-8") == "00" * 32


def test_select_best_account_scores_dynamic_models_and_visible_config(tmp_path, monkeypatch):
    from core.antigravity_quota import select_best_account

    accounts = [
        {
            "id": "acc_future_low",
            "status": "active",
            "has_valid_token": True,
            "has_quota_data": True,
            "is_forbidden": False,
            "is_active": False,
            "last_used": 100,
            "min_quota": 25,
            "models_quota": {
                "gemini-5-nova-xhigh": {"percentage": 25},
                "gemini-5-nova-lite": {"percentage": 90},
            },
        },
        {
            "id": "acc_future_high",
            "status": "active",
            "has_valid_token": True,
            "has_quota_data": True,
            "is_forbidden": False,
            "is_active": False,
            "last_used": 100,
            "min_quota": 80,
            "models_quota": {
                "gemini-5-nova-xhigh": {"percentage": 85},
                "gemini-5-nova-lite": {"percentage": 80},
            },
        },
    ]
    best = select_best_account(accounts)
    assert best is not None
    assert best["id"] == "acc_future_high"

    ag_dir = tmp_path / ".antigravity-agent"
    ag_dir.mkdir(parents=True, exist_ok=True)
    (ag_dir / "gui_config.json").write_text(
        json.dumps({"model_visibility": {"gemini-5-nova-xhigh": True, "gemini-5-nova-lite": False}}),
        encoding="utf-8",
    )
    monkeypatch.setattr("core.antigravity_switcher.Path.home", lambda: tmp_path)
    mgr = AntigravityAccountManager.__new__(AntigravityAccountManager)
    assert mgr.get_visible_models() == ["gemini-5-nova-xhigh"]

    mgr.list_accounts = MagicMock(return_value=[
        {
            **accounts[0],
            "min_quota": 50,
            "models_quota": {"gemini-5-nova-xhigh": {"percentage": 50}, "gemini-5-nova-lite": {"percentage": 100}},
        },
        {
            **accounts[1],
            "min_quota": 70,
            "models_quota": {"gemini-5-nova-xhigh": {"percentage": 95}, "gemini-5-nova-lite": {"percentage": 70}},
        },
    ])
    best_mgr = mgr.find_best_account()
    assert best_mgr is not None
    assert best_mgr["id"] == "acc_future_high"


def test_expired_token_without_refresh_is_rejected_and_excluded(temp_environment):
    mgr = temp_environment["mgr"]
    conn = sqlite3.connect(str(mgr.get_cloud_db_path()))
    try:
        expired_tok = mgr.crypto.encrypt_payload({"access_token": "dead_at", "expiry_timestamp": 1})
        conn.execute(
            "INSERT INTO accounts (id, provider, email, name, token_json, quota_json, created_at, is_active, status) "
            "VALUES ('acc_exp_noref', 'google', 'exp@example.com', 'Exp', ?, '{}', 1700000000, 0, 'active')",
            (expired_tok,),
        )
        conn.commit()
    finally:
        conn.close()

    # list_accounts marks it invalid so fallback excludes it
    listed = {a["id"]: a for a in mgr.list_accounts()}
    assert listed["acc_exp_noref"]["has_valid_token"] is False

    # switch_account rejects before killing IDE
    mgr.kill_ide = MagicMock()
    with pytest.raises(ValueError, match="expired"):
        mgr.switch_account("acc_exp_noref", restart_ide=False)
    mgr.kill_ide.assert_not_called()
