"""Extended tests for core.antigravity auth, refresh, error paths, and edge cases."""

from __future__ import annotations

import io
import json
import sqlite3
import time
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

from core.antigravity import (
    AccountRecord,
    AntigravityService,
    AppSettings,
    QuotaBucket,
    QuotaSummary,
    TokenData,
    load_settings,
)
from core.antigravity.native_store import (
    capture_native_unified_credential,
    get_native_tokens_path,
    get_unified_session_marker_path,
)
from core.antigravity.payloads import (
    build_unified_credential_payload,
    extract_email_from_credential_payload,
    extract_refresh_token_from_credential_payload,
)
from core.antigravity.process import find_blocking_processes
from core.antigravity.writers import (
    detect_current_accounts,
    switch_account,
)


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class _FakeHTTPResponse:
    def __init__(self, body: object, status: int = 200) -> None:
        raw = json.dumps(body).encode("utf-8") if isinstance(body, (dict, list)) else str(body).encode("utf-8")
        self._buf = io.BytesIO(raw)
        self.status = status

    def read(self, n: int = -1) -> bytes:
        return self._buf.read(n)

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, *_args: object) -> bool:
        return False


def _create_cloud_db(db_path: Path, accounts: list[dict[str, object]]) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(db_path))
    try:
        con.execute(
            """
            CREATE TABLE accounts (
                id TEXT PRIMARY KEY,
                provider TEXT,
                email TEXT,
                name TEXT,
                token_json TEXT,
                quota_json TEXT,
                device_profile_json TEXT,
                status TEXT,
                is_active INTEGER,
                last_used INTEGER
            )
            """
        )
        for acc in accounts:
            con.execute(
                "INSERT INTO accounts VALUES (?, 'google', ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    acc["id"],
                    acc["email"],
                    acc.get("name", "User"),
                    json.dumps(acc["token"]),
                    json.dumps(acc["quota"]) if acc.get("quota") is not None else None,
                    json.dumps(acc["device_profile"]) if acc.get("device_profile") is not None else None,
                    acc.get("status", "active"),
                    1 if acc.get("is_active") else 0,
                    acc.get("last_used", 0),
                ),
            )
        con.commit()
    finally:
        con.close()


def test_unified_payload_refresh_fallback_and_session_marker(tmp_path):
    home = tmp_path / "home"
    appdata = tmp_path / "appdata"
    acc = AccountRecord(
        id="id-u",
        email="todd@gmail.com",
        name="Todd",
        token=TokenData("at-u", "1//rt-u", int(time.time()) + 3600, id_token="hdr.payload.sig", project_id="proj-u"),
    )
    p1 = json.loads(build_unified_credential_payload(acc))
    p2 = json.loads(build_unified_credential_payload(acc))
    assert set(p1.keys()) == {"token", "auth_method", "unified", "id_token_email", "writer_id"}
    assert "project_id" not in p1["token"]
    assert p1["unified"] is True
    assert p1["id_token_email"] == "todd@gmail.com"
    assert len(p1["writer_id"]) == 43
    assert p1["writer_id"] != p2["writer_id"]

    stripped = json.dumps({"token": {"refresh_token": "1//rt-u"}})
    assert extract_refresh_token_from_credential_payload(stripped) == "1//rt-u"
    assert extract_email_from_credential_payload(stripped) is None
    assert extract_email_from_credential_payload(stripped, accounts=[acc]) == "todd@gmail.com"

    stale_accounts = home / ".gemini" / "google_accounts.json"
    stale_accounts.parent.mkdir(parents=True, exist_ok=True)
    stale_accounts.write_text(json.dumps({"active": "old@gmail.com", "old": []}), encoding="utf-8")

    writes: list[str] = []
    switch_account(
        acc,
        "classic",
        refresh_if_expired=False,
        home=home,
        appdata=appdata,
        write_cred=writes.append,
    )
    assert len(writes) == 1
    assert get_unified_session_marker_path(home).is_file()
    assert json.loads(writes[0])["unified"] is True

    writes.clear()
    switch_account(
        acc,
        "all",
        refresh_if_expired=False,
        home=home,
        appdata=appdata,
        read_snapshot=lambda _t: writes[-1] if writes else None,
        restore_snapshot=lambda _s, _t: None,
        write_cred=writes.append,
    )
    assert len(writes) == 1

    detected = detect_current_accounts(
        home=home,
        appdata=appdata,
        read_cred=lambda: json.dumps({"token": {"refresh_token": "1//rt-u"}}),
        accounts=[acc],
    )
    assert detected["credential_store"] == "todd@gmail.com"
    assert detected["agy"] == "todd@gmail.com"
    assert find_blocking_processes("classic") == []
    assert find_blocking_processes("agy") == []


def test_refresh_access_token_requires_and_uses_env_credentials(monkeypatch):
    import urllib.parse

    import core.antigravity.oauth_refresh as oauth_refresh

    token = TokenData("old-at", "1//rt-test", int(time.time()) + 60)

    monkeypatch.setattr(oauth_refresh, "DEFAULT_CLIENT_ID", "")
    monkeypatch.setattr(oauth_refresh, "DEFAULT_CLIENT_SECRET", "")
    monkeypatch.setattr(oauth_refresh, "ensure_env_loaded", lambda: False)
    monkeypatch.delenv("ANTIGRAVITY_CLIENT_ID", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_CLIENT_SECRET", raising=False)

    with pytest.raises(RuntimeError, match="ANTIGRAVITY_CLIENT_ID"):
        oauth_refresh.refresh_access_token(token, opener=lambda *_a, **_k: None)

    monkeypatch.setenv("ANTIGRAVITY_CLIENT_ID", "env-client-id")
    monkeypatch.setenv("ANTIGRAVITY_CLIENT_SECRET", "env-client-secret")
    captured: dict[str, str] = {}

    def fake_opener(req, timeout=15.0):
        body = req.data.decode("utf-8")
        captured.update({k: v[0] for k, v in urllib.parse.parse_qs(body).items()})
        return _FakeHTTPResponse({"access_token": "fresh-at", "expires_in": 3600})

    refreshed = oauth_refresh.refresh_access_token(token, opener=fake_opener)
    assert refreshed.access_token == "fresh-at"
    assert captured["client_id"] == "env-client-id"
    assert captured["client_secret"] == "env-client-secret"


def test_switch_account_enforces_auto_close_clients_setting(tmp_path, monkeypatch):
    assert AppSettings().auto_close_clients is True

    db_path = tmp_path / "cloud_accounts.db"
    cfg_path = tmp_path / "settings.json"
    qcache = tmp_path / "quota_cache.json"
    home = tmp_path / "home"
    appdata = tmp_path / "appdata"
    now = int(time.time())

    _create_cloud_db(
        db_path,
        [
            {
                "id": "acc1",
                "email": "one@gmail.com",
                "name": "One",
                "token": {"access_token": "at1", "refresh_token": "1//rt1", "expiry_timestamp": now + 3600},
                "is_active": False,
            }
        ],
    )

    cred_box: dict[str, str | None] = {"val": None}

    def fake_blocking(target: str) -> list[str]:
        return ["Antigravity IDE.exe"] if target in ("ide", "all") else []

    monkeypatch.setenv("AG_QUOTA_CACHE", str(qcache))
    with patch.object(AntigravityService, "is_ide_running", return_value=True), \
         patch("core.antigravity.service.find_blocking_processes", side_effect=fake_blocking), \
         patch("core.antigravity.service.stop_target_processes", return_value=True) as mock_stop, \
         patch("core.antigravity.service.launch_ide", return_value=True) as mock_launch:
        svc = AntigravityService(
            db_path=db_path,
            settings_path=cfg_path,
            quota_cache_path=qcache,
            home=home,
            appdata=appdata,
            refresh_fn=lambda accs: (list(accs), {}),
            read_cred=lambda: cred_box["val"],
            write_cred=lambda p: cred_box.__setitem__("val", p),
            read_snapshot=lambda _t: cred_box["val"],
            restore_snapshot=lambda s, _t: cred_box.__setitem__("val", s),
            worker_poll_sec=0.05,
        )

        # Disabling auto_close_clients blocks IDE / ALL switches while process is running
        upd = svc.update_setting("auto_close_clients", False)
        assert upd["settings"]["auto_close_clients"] is False
        assert load_settings(cfg_path).auto_close_clients is False

        with pytest.raises(RuntimeError, match=r"Antigravity IDE\.exe.*auto_close_clients"):
            svc.switch_account("one@gmail.com", target="ide")
        with pytest.raises(RuntimeError, match="auto_close_clients"):
            svc.switch_account("one@gmail.com", target="all")
        mock_stop.assert_not_called()

        # Hot-swap targets remain allowed even when auto_close_clients=False
        sw_classic = svc.switch_account("one@gmail.com", target="classic")
        assert sw_classic["success"] is True
        assert sw_classic["hot_swapped"] is True
        mock_stop.assert_not_called()

        # Re-enabling auto_close_clients allows closing blocking IDE process and relaunching
        svc.update_setting("auto_close_clients", True)
        assert load_settings(cfg_path).auto_close_clients is True
        sw_ide = svc.switch_account("one@gmail.com", target="ide", restart_ide=True)
        assert sw_ide["success"] is True
        assert sw_ide["hot_swapped"] is False
        assert sw_ide["restarted_ide"] is True
        mock_stop.assert_called_once_with("ide")
        mock_launch.assert_called_once()


def test_switch_account_45min_leeway_and_native_token_capture_reuse(tmp_path):
    home = tmp_path / "home"
    appdata = tmp_path / "appdata"
    now = int(time.time())

    # 1) Token with 200s remaining must refresh under 45-min leeway
    near_exp = AccountRecord(
        id="acc-near",
        email="near@gmail.com",
        name="Near",
        token=TokenData("at-old", "1//db-rt", now + 200),
    )
    writes: list[str] = []
    updated, warn = switch_account(
        near_exp,
        "classic",
        home=home,
        appdata=appdata,
        refresher=lambda tok: replace(tok, access_token="at-fresh", expiry_timestamp=now + 3600),
        write_cred=writes.append,
    )
    assert warn is None
    assert updated.token.access_token == "at-fresh"
    assert json.loads(writes[0])["token"]["access_token"] == "at-fresh"

    # 2) Capture native Antigravity 2.0 token and reuse its native refresh_token on subsequent switch
    native_payload = json.dumps(
        {
            "token": {
                "access_token": "at-native",
                "token_type": "Bearer",
                "refresh_token": "1//native-rt",
                "expiry": "2027-01-01T00:00:00Z",
            },
            "auth_method": "consumer",
            "unified": True,
            "id_token_email": "near@gmail.com",
            "writer_id": "native-writer-123",
        }
    )
    assert capture_native_unified_credential(native_payload, home=home, accounts=[near_exp]) is True
    assert get_native_tokens_path(home).is_file()

    reused_writes: list[str] = []
    switch_account(
        near_exp,
        "classic",
        refresh_if_expired=False,
        home=home,
        appdata=appdata,
        write_cred=reused_writes.append,
    )
    reused_obj = json.loads(reused_writes[0])
    assert reused_obj["token"]["refresh_token"] == "1//native-rt"
    assert reused_obj["writer_id"] != "native-writer-123"


def test_db_reader_payloads_and_protobuf_error_paths(tmp_path, monkeypatch):
    from core.antigravity import db_reader, payloads, protobuf_codec

    # Env override and default DB path
    monkeypatch.setenv("AG_ACCOUNTS_DB", str(tmp_path / "custom.db"))
    assert db_reader.get_default_accounts_db_path() == tmp_path / "custom.db"
    monkeypatch.delenv("AG_ACCOUNTS_DB", raising=False)
    monkeypatch.setenv("ANTIGRAVITY_CLOUD_DB", str(tmp_path / "legacy.db"))
    assert db_reader.get_default_accounts_db_path() == tmp_path / "legacy.db"
    monkeypatch.delenv("ANTIGRAVITY_CLOUD_DB", raising=False)
    assert db_reader.get_default_accounts_db_path().name == "cloud_accounts.db"

    with pytest.raises(FileNotFoundError):
        db_reader.load_accounts(tmp_path / "missing.db")

    # SQLite DB without quota_json column and with malformed rows
    db_no_quota = tmp_path / "no_quota.db"
    con = sqlite3.connect(db_no_quota)
    con.execute(
        "CREATE TABLE accounts (id TEXT, email TEXT, name TEXT, token_json TEXT, status TEXT, is_active INT, last_used INT, device_profile_json TEXT)"
    )
    con.execute(
        "INSERT INTO accounts VALUES (?,?,?,?,?,?,?,?)",
        ("1", "", "EmptyEmail", "{}", "active", 0, 0, None),
    )
    con.execute(
        "INSERT INTO accounts VALUES (?,?,?,?,?,?,?,?)",
        ("2", "bad@gmail.com", "BadTok", "not-json", "active", 0, 0, "not-json"),
    )
    con.execute(
        "INSERT INTO accounts VALUES (?,?,?,?,?,?,?,?)",
        (
            "3",
            "iso@gmail.com",
            " ",
            json.dumps({"access_token": "at", "refresh_token": None, "expiry": "2027-01-01T00:00:00Z"}),
            "active",
            1,
            5,
            json.dumps({"serviceMachineId": "mid-123"}),
        ),
    )
    con.commit()
    con.close()
    loaded, skipped = db_reader.load_accounts(db_no_quota)
    assert skipped == 2 and len(loaded) == 1
    assert loaded[0].name == "iso" and loaded[0].service_machine_id == "mid-123"

    # Helper edge cases
    assert db_reader._extract_expiry_timestamp({"expiry_timestamp": "nope"}) is None
    assert db_reader._extract_expiry_timestamp({"expiry": "not-an-iso"}) is None
    assert db_reader._extract_service_machine_id("[]") is None
    assert db_reader._parse_quota_buckets("bad") == ((), None)
    assert db_reader._parse_quota_json("bad") is None
    assert db_reader._parse_quota_json("[]") is None
    q = db_reader._parse_quota_json(
        json.dumps(
            {
                "subscription_tier": "pro",
                "models": {"gemini-flash": {}},
                "quota_groups": [
                    "skip",
                    {
                        "display_name": "G",
                        "buckets": [
                            "skip",
                            {"remaining_fraction": True},
                            {"remaining_fraction": 0.5, "observed_at": 1_800_000_000_000, "bucket_id": "b1"},
                        ],
                    },
                ],
            }
        )
    )
    assert q is not None and q.subscription_tier == "pro-trial" and q.fetched_at == 1_800_000_000
    assert db_reader._parse_token_json("[]") is None
    assert db_reader._parse_token_json(json.dumps({"access_token": ""})) is None
    assert db_reader._parse_token_json(json.dumps({"access_token": "at", "refresh_token": 123})) is None
    assert db_reader._parse_token_json(json.dumps({"access_token": "at"})) is None

    # payloads edge cases
    with pytest.raises(ValueError):
        payloads.build_next_google_accounts("bad", "a@b.com")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        payloads.build_next_google_accounts({"active": 123, "old": []}, "a@b.com")
    with pytest.raises(ValueError):
        payloads.build_next_google_accounts({"active": "x@b.com", "old": [123]}, "a@b.com")
    assert payloads.build_next_google_accounts(None, "a@b.com") == {"active": "a@b.com", "old": []}
    assert payloads.extract_refresh_token_from_credential_payload(None) is None
    assert payloads.extract_refresh_token_from_credential_payload("not-json") is None
    assert payloads.extract_refresh_token_from_credential_payload("[]") is None
    assert payloads.extract_refresh_token_from_credential_payload(json.dumps({"refresh_token": "rt-top"})) == "rt-top"
    assert payloads.extract_email_from_credential_payload(None) is None
    assert payloads.extract_email_from_credential_payload("not-json") is None
    assert payloads.extract_email_from_credential_payload("[]") is None
    # Invalid JWT falls through to refresh_token account match
    acc = AccountRecord(id="a1", email="match@gmail.com", name="M", token=TokenData("at", "rt-match", 1_900_000_000))
    assert payloads.extract_email_from_credential_payload(
        json.dumps({"id_token": "bad.jwt", "refresh_token": "rt-match"}), accounts=[acc]
    ) == "match@gmail.com"
    assert payloads.extract_email_from_credential_payload(
        json.dumps({"id_token": "a.!!!.c"})
    ) is None

    # protobuf_codec edge cases
    with pytest.raises(ValueError, match="negative"):
        protobuf_codec.encode_varint(-1)
    with pytest.raises(ValueError, match="Incomplete"):
        protobuf_codec.read_varint(b"\x80", 0)
    assert protobuf_codec.skip_field(b"\x01" * 8, 0, 1) == 8
    with pytest.raises(ValueError, match="Truncated 64-bit"):
        protobuf_codec.skip_field(b"\x01", 0, 1)
    with pytest.raises(ValueError, match="Truncated length-delimited"):
        protobuf_codec.skip_field(b"\x05abc", 0, 2)
    assert protobuf_codec.skip_field(b"\x01" * 4, 0, 5) == 4
    with pytest.raises(ValueError, match="Truncated 32-bit"):
        protobuf_codec.skip_field(b"\x01", 0, 5)
    with pytest.raises(ValueError, match="Unknown wire type"):
        protobuf_codec.skip_field(b"\x00", 0, 7)
    varint_field = protobuf_codec.encode_varint_field(1, 42)
    assert protobuf_codec.get_field(varint_field, 1) is None
    with pytest.raises(ValueError, match="key not found"):
        protobuf_codec._decode_topic_data_entry(b"")
    with pytest.raises(ValueError, match="row not found"):
        protobuf_codec._decode_topic_data_entry(protobuf_codec.encode_string_field(1, "k"))
    with pytest.raises(ValueError, match="value not found"):
        protobuf_codec._decode_topic_data_entry(
            protobuf_codec.encode_string_field(1, "k") + protobuf_codec.encode_len_delim_field(2, b"")
        )
    blob = protobuf_codec.create_unified_topic_entry("k1", b"v1") + protobuf_codec.create_unified_topic_entry("k2", b"v2")
    remaining = protobuf_codec.decode_unified_state_topic_entries(protobuf_codec.remove_unified_topic_entry(blob, "k1"))
    assert remaining == [("k2", b"v2")]


def test_antigravity_settings_edge_cases_and_masking(tmp_path, monkeypatch):
    from core.antigravity import settings as ag_settings

    monkeypatch.setenv("AG_SETTINGS_PATH", str(tmp_path / "ag.json"))
    assert ag_settings.get_settings_path() == tmp_path / "ag.json"
    monkeypatch.delenv("AG_SETTINGS_PATH", raising=False)
    assert ag_settings.get_settings_path().name == "settings.json"

    # Missing, corrupt, and non-dict files return defaults
    defaults = ag_settings.AppSettings()
    assert ag_settings.load_settings(tmp_path / "missing.json") == defaults
    bad = tmp_path / "bad.json"
    bad.write_text("{corrupt", encoding="utf-8")
    assert ag_settings.load_settings(bad) == defaults
    arr = tmp_path / "arr.json"
    arr.write_text("[]", encoding="utf-8")
    assert ag_settings.load_settings(arr) == defaults

    # Type guards fall back to defaults
    weird = tmp_path / "weird.json"
    weird.write_text(json.dumps({"refresh_interval_min": True, "warmup_scope": "invalid", "auto_refresh": "yes"}), encoding="utf-8")
    loaded = ag_settings.load_settings(weird)
    assert loaded.refresh_interval_min == defaults.refresh_interval_min
    assert loaded.warmup_scope == defaults.warmup_scope
    assert loaded.auto_refresh == defaults.auto_refresh

    # Email masking modes
    assert ag_settings.mask_email("alice@gmail.com", "full") == "alice@gmail.com"
    assert ag_settings.mask_email("alice@gmail.com", "name", name="Alice") == "Alice"
    assert ag_settings.mask_email("alice@gmail.com", "name", name=" ") == "***"
    assert ag_settings.mask_email("", "masked") == ""
    assert ag_settings.mask_email("ab@gmail.com", "masked") == "a***@gmail.com"
    assert ag_settings.mask_email("abcd@gmail.com", "masked") == "a***d@gmail.com"
    assert ag_settings.mask_email("no_domain", "masked") == "no***in"
    assert ag_settings.mask_email("alice@gmail.com", "unknown_mode") == "alice@gmail.com"


def test_antigravity_service_best_account_and_switch_errors(tmp_path):
    now = int(time.time())
    inactive = AccountRecord(
        id="i1", email="inactive@gmail.com", name="In", status="disabled",
        token=TokenData("at", "rt", now + 3600),
    )
    expired = AccountRecord(
        id="e1", email="exp@gmail.com", name="Ex", status="active",
        token=TokenData("at", "", now - 10),
    )
    restricted = AccountRecord(
        id="r1", email="res@gmail.com", name="Re", status="active",
        token=TokenData("at", "rt", now + 3600),
        quota=QuotaSummary(is_forbidden=True),
    )
    exhausted = AccountRecord(
        id="x1", email="exh@gmail.com", name="Xh", status="active",
        token=TokenData("at", "rt", now + 3600),
        quota=QuotaSummary(buckets=(QuotaBucket("b", "5h", 0.0, "2027-01-01T00:00:00Z"),)),
    )
    best = AccountRecord(
        id="b1", email="best@gmail.com", name="Best", status="active",
        token=TokenData("at", "rt", now + 3600),
        quota=QuotaSummary(buckets=(QuotaBucket("b", "5h", 0.9, "2027-01-01T00:00:00Z"),)),
    )
    assert AntigravityService._best_account([inactive, expired, restricted, exhausted], {}) is None
    assert AntigravityService._best_account([inactive, expired, restricted, exhausted, best], {}) is best

    # switch_account raises on empty DB, unknown account, and no eligible auto account
    svc = AntigravityService(
        db_path=tmp_path / "missing.db",
        settings_path=tmp_path / "cfg.json",
        quota_cache_path=tmp_path / "qc.json",
        home=tmp_path / "home",
        appdata=tmp_path / "appdata",
        refresh_fn=lambda accs: (list(accs), {}),
    )
    with patch.object(svc.worker, "reload_from_db", return_value=[]):
        with pytest.raises(FileNotFoundError):
            svc.switch_account("auto")
    with patch.object(svc.worker, "reload_from_db", return_value=[restricted]):
        with pytest.raises(RuntimeError, match="No eligible"):
            svc.switch_account("auto")
        with pytest.raises(ValueError, match="not found"):
            svc.switch_account("nobody@gmail.com")
