"""Tests for the modular core.antigravity subsystem."""

from __future__ import annotations

import io
import json
import sqlite3
import time
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from core.antigravity import (
    AccountRecord,
    AntigravityService,
    AppSettings,
    QuotaBucket,
    QuotaSummary,
    TokenData,
    get_default_accounts_db_path,
    load_accounts,
    load_settings,
    mask_email,
    save_settings,
)
from core.antigravity.native_store import (
    capture_native_unified_credential,
    get_agy_cli_token_path,
    get_google_accounts_path,
    get_google_oauth_creds_path,
    get_ide_state_db_path,
    get_native_tokens_path,
    get_unified_session_marker_path,
)
from core.antigravity.payloads import (
    build_unified_credential_payload,
    extract_email_from_credential_payload,
    extract_refresh_token_from_credential_payload,
)
from core.antigravity.process import find_blocking_processes, kill_ide, launch_ide
from core.antigravity.protobuf_codec import (
    create_minimal_user_status_payload,
    create_oauth_info,
    create_unified_state_entry,
    decode_unified_state_topic_entries,
    replace_unified_topic_entry,
)
from core.antigravity.quota_client import (
    _extract_tier,
    classify_bucket_timer_state,
    find_warmup_candidates,
    summarize_account_quotas,
)
from core.antigravity.writers import (
    detect_current_accounts,
    switch_account,
)


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class _FakeHTTPResponse:
    def __init__(self, body, status: int = 200):
        raw = json.dumps(body).encode("utf-8") if isinstance(body, (dict, list)) else body.encode("utf-8")
        self._buf = io.BytesIO(raw)
        self.status = status

    def read(self, n: int = -1):
        return self._buf.read(n)

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


def _create_cloud_db(db_path: Path, accounts: list[dict]) -> None:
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


def test_db_reader_is_strictly_read_only_and_supports_env_overrides(tmp_path, monkeypatch):
    db_path = tmp_path / "cloud_accounts.db"
    _create_cloud_db(
        db_path,
        [
            {
                "id": "a1",
                "email": "alice@gmail.com",
                "name": "Alice",
                "token": {
                    "access_token": "at-1",
                    "refresh_token": "rt-1",
                    "expiry_timestamp": (int(time.time()) + 3600) * 1000,
                },
                "is_active": True,
                "last_used": 100,
            }
        ],
    )
    mtime_before = db_path.stat().st_mtime_ns
    monkeypatch.setenv("ANTIGRAVITY_CLOUD_DB", str(db_path))
    assert get_default_accounts_db_path() == db_path

    accounts, skipped = load_accounts()
    assert skipped == 0
    assert len(accounts) == 1
    assert accounts[0].email == "alice@gmail.com"
    assert accounts[0].token.expiry_timestamp < 10_000_000_000
    assert db_path.stat().st_mtime_ns == mtime_before


def test_settings_roundtrip_and_masking(tmp_path):
    cfg = tmp_path / "settings.json"
    assert load_settings(cfg) == AppSettings()
    custom = AppSettings(
        auto_refresh=False,
        refresh_interval_min=10,
        auto_warmup=True,
        warmup_scope="weekly",
        email_display="masked",
        default_target="all",
    )
    save_settings(custom, cfg)
    assert load_settings(cfg) == custom
    assert mask_email("w1bbex52@gmail.com", "masked") == "w1***52@gmail.com"
    assert mask_email("w1bbex52@gmail.com", "name", name="W1bbex") == "W1bbex"


def test_protobuf_codec_roundtrip():
    oauth = create_oauth_info("at-1", "rt-1", 1_900_000_000, is_gcp_tos=True, email="a@gmail.com")
    merged = replace_unified_topic_entry(b"", "oauthTokenInfoSentinelKey", oauth)
    entries = decode_unified_state_topic_entries(merged)
    assert entries == [("oauthTokenInfoSentinelKey", oauth)]
    assert create_unified_state_entry("userStatusSentinelKey", create_minimal_user_status_payload("a@gmail.com"))


def test_writers_switch_all_and_detect_clients_and_rollback(tmp_path):
    home = tmp_path / "home"
    appdata = tmp_path / "appdata"
    acc = AccountRecord(
        id="id-1",
        email="alice@gmail.com",
        name="Alice",
        token=TokenData("at-new", "rt-new", int(time.time()) + 3600, project_id="proj-1"),
    )
    cred_box = {"val": None}

    def fake_write(payload: str) -> None:
        cred_box["val"] = payload

    def fake_read() -> str | None:
        return cred_box["val"]

    updated, _ = switch_account(
        acc,
        "all",
        home=home,
        appdata=appdata,
        write_cred=fake_write,
        read_snapshot=lambda _t: cred_box["val"],
        restore_snapshot=lambda snap, _t: cred_box.__setitem__("val", snap),
    )
    assert updated.email == "alice@gmail.com"
    assert get_ide_state_db_path(appdata).is_file()
    assert get_agy_cli_token_path(home).is_file()
    assert get_google_oauth_creds_path(home).is_file()
    assert get_google_accounts_path(home).is_file()

    detected = detect_current_accounts(home=home, appdata=appdata, read_cred=fake_read)
    assert detected == {
        "credential_store": "alice@gmail.com",
        "ide": "alice@gmail.com",
        "agy": "alice@gmail.com",
    }

    # Verify agy rollback restores prior file bytes if credential write fails
    prior_agy = get_agy_cli_token_path(home).read_bytes()
    acc2 = AccountRecord(
        id="id-2",
        email="bob@gmail.com",
        name="Bob",
        token=TokenData("at-bob", "rt-bob", int(time.time()) + 3600),
    )
    with pytest.raises(RuntimeError, match="vault blocked"):
        switch_account(
            acc2,
            "agy",
            home=home,
            appdata=appdata,
            write_cred=lambda _p: (_ for _ in ()).throw(RuntimeError("vault blocked")),
            read_snapshot=lambda _t: cred_box["val"],
            restore_snapshot=lambda snap, _t: cred_box.__setitem__("val", snap),
        )
    assert get_agy_cli_token_path(home).read_bytes() == prior_agy


def test_quota_client_cross_poll_tier_and_warmup():
    t0 = 1_800_000_000
    t1 = t0 + 300
    b_prev = QuotaBucket("gemini-5h", "5h", 1.0, _iso(t0 + 5 * 3600))
    b_slide = QuotaBucket("gemini-5h", "5h", 1.0, _iso(t1 + 5 * 3600))
    b_pin = QuotaBucket("gemini-5h", "5h", 1.0, _iso(t0 + 5 * 3600))
    assert classify_bucket_timer_state(b_slide, prev_bucket=b_prev, now=t1, anchor_time=t1, prev_fetched_at=t0) == "idle"
    assert classify_bucket_timer_state(b_pin, prev_bucket=b_prev, now=t1, anchor_time=t1, prev_fetched_at=t0) == "running"

    assert _extract_tier({"paidTier": {"id": "g1-pro-tier", "name": "Google AI Pro · Trial"}}) == "pro-trial"
    assert _extract_tier({"paidTier": {"id": "g1-pro-tier", "name": "Google AI Pro"}}) == "pro"
    assert _extract_tier({"paidTier": {"id": "g1-ultra-tier", "name": "Google AI Ultra"}}) == "ultra"

    acc = AccountRecord(
        id="1",
        email="u@gmail.com",
        name="U",
        token=TokenData("at", "rt", int(time.time()) + 3600, project_id="p1"),
        quota=QuotaSummary(
            subscription_tier="pro-trial",
            buckets=(
                QuotaBucket("gemini-5h", "5h", 0.99986666, _iso(t0 + 3600), timer_state="running"),
                QuotaBucket("gemini-weekly", "weekly", 1.0, _iso(t0 + 7 * 86400), timer_state="idle"),
            ),
            fetched_at=t0,
        ),
    )
    summary = summarize_account_quotas(acc, now=t0)
    assert summary["g5h"]["pct_exact"] == 99.98
    assert summary["gwk"]["timer_state"] == "idle"
    assert find_warmup_candidates([acc], scope="5h", now=t0) == []
    assert find_warmup_candidates([acc], scope="weekly", now=t0)[0][1] == ["weekly"]


def test_service_overview_switch_warmup_and_settings(tmp_path):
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
                "token": {"access_token": "at1", "refresh_token": "rt1", "expiry_timestamp": now + 3600},
                "quota": {
                    "subscription_tier": "pro-trial",
                    "quota_groups": [
                        {
                            "display_name": "Gemini",
                            "buckets": [
                                {"bucket_id": "gemini-5h", "window": "5h", "remaining_fraction": 0.25, "reset_time": _iso(now + 1800), "observed_at": now}
                            ],
                        }
                    ],
                },
                "is_active": False,
            },
            {
                "id": "acc2",
                "email": "two@gmail.com",
                "name": "Two",
                "token": {"access_token": "at2", "refresh_token": "rt2", "expiry_timestamp": now + 3600},
                "quota": {
                    "subscription_tier": "pro",
                    "quota_groups": [
                        {
                            "display_name": "Gemini",
                            "buckets": [
                                {"bucket_id": "gemini-5h", "window": "5h", "remaining_fraction": 1.0, "reset_time": _iso(now + 5 * 3600), "observed_at": now},
                                {"bucket_id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.90, "reset_time": _iso(now + 5 * 86400), "observed_at": now},
                            ],
                        }
                    ],
                },
                "is_active": False,
            },
        ],
    )

    cred_box = {"val": None}
    pinged: list[str] = []

    def fake_refresh(accounts):
        return list(accounts), {}

    def fake_ping(acc, model=None):
        pinged.append(acc.email)
        return {"account": acc, "email": acc.email, "model": model or "gemini-4-hydrogen-low", "prompt": "тест", "status": 200}

    with patch.dict("os.environ", {"AG_QUOTA_CACHE": str(qcache)}), \
         patch.object(AntigravityService, "is_ide_running", return_value=False), \
         patch("core.antigravity.service.find_blocking_processes", return_value=[]), \
         patch("core.antigravity.service.stop_target_processes", return_value=True) as mock_stop, \
         patch("core.antigravity.service.kill_ide"), \
         patch("core.antigravity.service.launch_ide", return_value=True):
        svc = AntigravityService(
            db_path=db_path,
            settings_path=cfg_path,
            quota_cache_path=qcache,
            home=home,
            appdata=appdata,
            refresh_fn=fake_refresh,
            ping_fn=fake_ping,
            read_cred=lambda: cred_box["val"],
            write_cred=lambda p: cred_box.__setitem__("val", p),
            read_snapshot=lambda _t: cred_box["val"],
            restore_snapshot=lambda s, _t: cred_box.__setitem__("val", s),
            worker_poll_sec=0.05,
            post_ping_delay_sec=0.0,
        )

        # Auto switch picks Two (highest 5h quota = 100%)
        sw = svc.switch_account("auto", target="all", restart_ide=True)
        assert sw["success"] is True
        assert sw["email"] == "two@gmail.com"
        assert sw["target"] == "all"
        assert sw["restarted_ide"] is False
        assert sw["hot_swapped"] is True
        mock_stop.assert_not_called()

        sw_classic = svc.switch_account("one@gmail.com", target="classic", restart_ide=True)
        assert sw_classic["success"] is True
        assert sw_classic["hot_swapped"] is True
        assert sw_classic["restarted_ide"] is False
        mock_stop.assert_not_called()

        sw_back = svc.switch_account("two@gmail.com", target="all", restart_ide=True)
        assert sw_back["hot_swapped"] is True

        ov = svc.get_overview(refresh_live=True)
        assert ov["schema_version"] == 2
        assert ov["active"]["email"] == "two@gmail.com"
        assert ov["detected"]["ide"] == "two@gmail.com"
        assert ov["detected"]["agy"] == "two@gmail.com"

        wu = svc.run_warmup()
        assert len(wu["pinged"]) == 1
        assert pinged == ["two@gmail.com"]

        upd = svc.update_setting("email_display")
        assert upd["settings"]["email_display"] == "masked"
        assert load_settings(cfg_path).email_display == "masked"

        exp = svc.export_accounts(tmp_path / "export.json")
        assert len(exp["accounts"]) == 2
        assert (tmp_path / "export.json").is_file()


def test_kill_ide_waits_for_terminated_and_killed_processes():
    mock_proc1 = MagicMock()
    mock_proc1.info = {"name": "antigravity.exe"}
    mock_proc2 = MagicMock()
    mock_proc2.info = {"name": "antigravity.exe"}

    with patch("core.antigravity.process.psutil.process_iter", return_value=[mock_proc1, mock_proc2]), \
         patch("core.antigravity.process.psutil.wait_procs", side_effect=[
             ([mock_proc1], [mock_proc2]),
             ([mock_proc2], []),
         ]) as mock_wait:
        kill_ide()
        assert mock_proc2.kill.called
        assert mock_wait.call_count == 2


def test_launch_ide_raises_runtime_error_when_binary_missing(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    monkeypatch.setenv("PROGRAMFILES", str(tmp_path / "pf"))
    with patch("core.antigravity.process.sys.platform", "win32"), \
         patch("core.antigravity.process.shutil.which", return_value=None), \
         patch("core.antigravity.process.subprocess.Popen", side_effect=FileNotFoundError("not found")):
        with pytest.raises(RuntimeError, match="Failed to launch Antigravity IDE"):
            launch_ide()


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


def test_switch_account_enforces_auto_close_clients_setting(tmp_path):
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

    with patch.dict("os.environ", {"AG_QUOTA_CACHE": str(qcache)}), \
         patch.object(AntigravityService, "is_ide_running", return_value=True), \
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

        with pytest.raises(RuntimeError, match="Antigravity IDE\\.exe.*auto_close_clients"):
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
