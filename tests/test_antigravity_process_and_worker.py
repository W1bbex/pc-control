"""Behavioral tests for core.antigravity process, bg_worker, and native_store modules."""

from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import psutil
import pytest

from core.antigravity import native_store, process
from core.antigravity.bg_worker import BackgroundQuotaWorker
from core.antigravity.models import AccountRecord, QuotaBucket, QuotaSummary, TokenData
from core.antigravity.settings import AppSettings


def _make_account(
    email: str = "alice@example.com",
    *,
    refresh_token: str = "rt-1",
    quota: QuotaSummary | None = None,
) -> AccountRecord:
    return AccountRecord(
        id=f"id-{email}",
        email=email,
        name="Alice",
        token=TokenData(
            access_token="at-1",
            refresh_token=refresh_token,
            expiry_timestamp=int(time.time()) + 3600,
        ),
        quota=quota,
    )


def test_process_is_ide_running_and_kill_ide() -> None:
    gone_proc = MagicMock()
    gone_proc.info = {"pid": 1, "name": "Antigravity.exe"}
    alive_proc = MagicMock()
    alive_proc.info = {"pid": 2, "name": "antigravity ide.exe"}
    alive_proc.terminate.side_effect = psutil.AccessDenied(2)
    alive_proc.kill.side_effect = psutil.NoSuchProcess(2)

    with patch("core.antigravity.process.psutil.process_iter", return_value=[gone_proc, alive_proc]):
        assert process.is_ide_running() is True

    with patch("core.antigravity.process.psutil.process_iter", return_value=[]):
        assert process.is_ide_running() is False
        process.kill_ide()

    with (
        patch("core.antigravity.process.psutil.process_iter", return_value=[alive_proc]),
        patch("core.antigravity.process.psutil.wait_procs", side_effect=[([], [alive_proc]), psutil.Error("x")]),
    ):
        process.kill_ide(timeout_sec=0.1)


def test_process_launch_ide_and_stop_target_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(process.sys, "platform", "linux")
    assert process.launch_ide() is True

    monkeypatch.setattr(process.sys, "platform", "win32")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("PROGRAMFILES", str(tmp_path / "pf"))
    exe = tmp_path / "Programs" / "antigravity" / "Antigravity.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"")

    with patch("core.antigravity.process.subprocess.Popen") as popen:
        assert process.launch_ide() is True
        popen.assert_called_once()

    with patch("core.antigravity.process.subprocess.Popen", side_effect=OSError("blocked")):
        with pytest.raises(RuntimeError, match="Failed to launch"):
            process.launch_ide()

    exe.unlink()
    with (
        patch("core.antigravity.process.shutil.which", return_value=r"C:\bin\Antigravity.exe"),
        patch("core.antigravity.process.subprocess.Popen") as popen_which,
    ):
        assert process.launch_ide() is True
        assert popen_which.call_args.args[0] == [r"C:\bin\Antigravity.exe"]

    with (
        patch("core.antigravity.process.shutil.which", return_value=None),
        patch("core.antigravity.process.subprocess.Popen", side_effect=OSError("missing")),
    ):
        with pytest.raises(RuntimeError, match="Failed to launch"):
            process.launch_ide()

    monkeypatch.setattr(process, "os", SimpleNamespace(name="posix"))
    assert process.find_running_processes("ide") == []
    assert process.stop_target_processes("ide") is True

    proc_obj = MagicMock()
    proc_obj.info = {"pid": 10, "name": "Antigravity IDE.exe"}
    monkeypatch.setattr(process, "os", SimpleNamespace(name="nt"))
    with (
        patch("core.antigravity.process.psutil.process_iter", return_value=[proc_obj]),
        patch("core.antigravity.process.psutil.wait_procs", side_effect=[([], [proc_obj]), ([], [])]),
        patch("core.antigravity.process.find_running_processes", return_value=[]),
    ):
        assert process.stop_target_processes("ide", timeout_sec=0.1) is True


def test_process_error_paths_and_blocking_targets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # find_blocking_processes returns empty for hot-swap targets
    assert process.find_blocking_processes("classic") == []
    assert process.find_blocking_processes("agy") == []

    # find_running_processes & stop_target_processes ignore NoSuchProcess / AccessDenied
    bad_proc = MagicMock()
    bad_proc.info = {"pid": 99, "name": "Antigravity IDE.exe"}
    bad_proc.terminate.side_effect = psutil.AccessDenied(99)
    bad_proc.kill.side_effect = psutil.NoSuchProcess(99)
    monkeypatch.setattr(process, "os", SimpleNamespace(name="nt"))
    with (
        patch("core.antigravity.process.psutil.process_iter", return_value=[bad_proc]),
        patch("core.antigravity.process.psutil.wait_procs", side_effect=[([], [bad_proc]), psutil.Error("wait")]),
    ):
        assert process.stop_target_processes("ide", timeout_sec=0.05) is False

    # No running targets short-circuits cleanly
    with patch("core.antigravity.process.psutil.process_iter", return_value=[]):
        assert process.stop_target_processes("ide", timeout_sec=0.05) is True

    # launch_ide fallback to bare Antigravity.exe on PATH when shutil.which returns None
    monkeypatch.setattr(process.sys, "platform", "win32")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "empty"))
    monkeypatch.setenv("PROGRAMFILES", str(tmp_path / "empty_pf"))
    with (
        patch("core.antigravity.process.shutil.which", return_value=None),
        patch("core.antigravity.process.subprocess.Popen") as popen,
    ):
        assert process.launch_ide() is True
        assert popen.call_args.args[0] == ["Antigravity.exe"]


def test_bg_worker_lifecycle_sync_reload_and_warmup() -> None:
    acc = _make_account(
        "alice@example.com",
        quota=QuotaSummary(
            buckets=(
                QuotaBucket(
                    bucket_id="b1",
                    window="5h",
                    remaining_fraction=1.0,
                    reset_time="2020-01-01T00:00:00Z",
                    timer_state="running",
                ),
            ),
            fetched_at=100,
        ),
    )
    settings = AppSettings(auto_refresh=False, refresh_on_startup=False, auto_warmup=False)
    refreshed_calls = 0
    ping_calls = 0

    def fake_refresh(accounts):
        nonlocal refreshed_calls
        refreshed_calls += 1
        return list(accounts), {}

    def fake_ping(account, model=None):
        nonlocal ping_calls
        ping_calls += 1
        return {"account": account, "model": model or "m", "prompt": "hi", "status": 200}

    worker = BackgroundQuotaWorker(
        [acc],
        settings,
        refresh_fn=fake_refresh,
        ping_fn=fake_ping,
        load_fn=lambda cur: (list(cur), []),
        poll_tick_sec=0.05,
        post_ping_delay_sec=0.0,
    )
    assert worker._has_newly_expired_running_bucket([acc], time.time()) is True
    assert worker.reload_from_db() == [acc]
    assert worker.get_version() == 1

    # Sync empty accounts
    worker.set_accounts([])
    assert worker.sync_now(blocking=True) == ([], {})
    assert worker.warmup_now()["skipped_msg"] == "No usable accounts found."

    worker.set_accounts([acc])
    assert worker.warmup_now(target_email="missing@example.com")["skipped_msg"].startswith("Account not found")

    res = worker.warmup_now(target_email="alice@example.com")
    assert len(res["pinged"]) == 1
    assert ping_calls == 1
    assert worker.get_snapshot()["last_warmup_event"] != ""

    # Prune stale dedup entry
    worker._recently_pinged[("alice@example.com", "5h")] = time.time() - 700
    worker._prune_recently_pinged(time.time())
    assert worker._recently_pinged == {}

    # Start / idempotent double start / update_settings / non-blocking sync / stop
    worker.start()
    worker.start()
    worker.update_settings(AppSettings(auto_refresh=False, refresh_on_startup=False, auto_warmup=True))
    assert worker.sync_now(blocking=False) is None
    time.sleep(0.12)
    worker.stop(timeout=2.0)
    assert refreshed_calls >= 1


def test_native_store_paths_corruption_and_capture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APPDATA", str(tmp_path / "roaming"))
    assert "Antigravity IDE" in str(native_store.get_ide_state_db_path())

    override_path = tmp_path / "custom_native.json"
    monkeypatch.setenv("AG_NATIVE_TOKENS_PATH", str(override_path))
    assert native_store.get_native_tokens_path() == override_path

    override_path.write_text("{broken", encoding="utf-8")
    assert native_store.load_native_store() == {"last_writer_id": "", "native_accounts": {}}
    override_path.write_text("[]", encoding="utf-8")
    assert native_store.load_native_store() == {"last_writer_id": "", "native_accounts": {}}

    assert native_store.get_native_account_token("", home=tmp_path) is None
    assert native_store.capture_native_unified_credential(None, home=tmp_path) is False
    assert native_store.capture_native_unified_credential("{bad", home=tmp_path) is False
    assert native_store.capture_native_unified_credential('{"unified":false}', home=tmp_path) is False
    assert native_store.capture_native_unified_credential('{"unified":true}', home=tmp_path) is False
    assert (
        native_store.capture_native_unified_credential(
            json.dumps({"unified": True, "id_token_email": "a@b.com", "writer_id": "w1", "token": {}}),
            home=tmp_path,
        )
        is False
    )

    payload = json.dumps(
        {
            "unified": True,
            "id_token_email": "alice@example.com",
            "writer_id": "external-writer",
            "token": {"access_token": "at-nat", "refresh_token": "rt-nat"},
        }
    )
    # Matching account refresh_token skips capture
    assert native_store.capture_native_unified_credential(
        payload, home=tmp_path, accounts=[_make_account(refresh_token="rt-nat")]
    ) is False
    # New native token is captured, duplicate write is skipped
    assert native_store.capture_native_unified_credential(payload, home=tmp_path) is True
    assert native_store.capture_native_unified_credential(payload, home=tmp_path) is False
    assert native_store.get_native_account_token("alice@example.com", home=tmp_path) == {
        "access_token": "at-nat",
        "refresh_token": "rt-nat",
    }

    written_unified: list[str] = []
    written_legacy: list[str] = []
    native_store.write_vault_credentials(
        _make_account(),
        home=tmp_path,
        write_cred=written_legacy.append,
        write_unified_cred=written_unified.append,
    )
    assert len(written_unified) == 1
    assert len(written_legacy) == 1
    assert json.loads(written_unified[0])["token"]["access_token"] == "at-nat"


def test_keep_active_vault_token_fresh_guards_and_refresh(tmp_path: Path) -> None:
    now = 1_700_000_000.0
    exp_iso = "2023-11-14T22:20:00Z"  # +400s from now -> within 900s leeway
    far_iso = "2023-11-15T01:00:00Z"  # far in future -> no refresh needed
    acc = _make_account("alice@example.com", refresh_token="rt-1")
    written: list[str] = []
    refreshed_calls: list[str] = []

    def _fake_refresh(tok: TokenData) -> TokenData:
        refreshed_calls.append(tok.refresh_token)
        return TokenData(
            access_token="at-fresh",
            refresh_token="rt-1",
            expiry_timestamp=int(now) + 7200,
        )

    def _call(raw: str | None, *, accounts: list[AccountRecord] | None = None, cur_now: float = now) -> bool:
        return native_store.keep_active_vault_token_fresh(
            [acc] if accounts is None else accounts,
            home=tmp_path,
            leeway_seconds=900,
            now=cur_now,
            refresher=_fake_refresh,
            read_unified_cred=lambda: raw,
            write_unified_cred=written.append,
        )

    # Empty, malformed, non-unified, and incomplete payloads
    assert _call(None) is False
    assert _call("{bad json") is False
    assert _call(json.dumps({"unified": False})) is False
    assert _call(json.dumps({"unified": True, "id_token_email": "alice@example.com", "writer_id": "w1"})) is False

    native_store.save_native_store({"last_writer_id": "w-ours", "accounts": {}}, home=tmp_path)

    def _payload(*, writer_id: str = "w-ours", email: str = "alice@example.com", rt: str = "rt-1", expiry: str = exp_iso) -> str:
        return json.dumps(
            {
                "unified": True,
                "id_token_email": email,
                "writer_id": writer_id,
                "token": {"access_token": "at-old", "refresh_token": rt, "expiry": expiry},
            }
        )

    # Foreign writer_id, mismatched account/refresh_token, and fresh token must not overwrite vault
    assert _call(_payload(writer_id="w-foreign")) is False
    assert _call(_payload(email="other@example.com")) is False
    assert _call(_payload(rt="rt-other")) is False
    assert _call(_payload(expiry=far_iso)) is False
    assert written == []
    assert refreshed_calls == []

    # Expiring token owned by our writer_id refreshes, writes new writer_id, updates store and marker
    assert _call(_payload(expiry=exp_iso)) is True
    assert refreshed_calls == ["rt-1"]
    assert len(written) == 1
    saved_payload = json.loads(written[0])
    assert saved_payload["unified"] is True
    assert saved_payload["id_token_email"] == "alice@example.com"
    assert saved_payload["token"]["access_token"] == "at-fresh"
    assert saved_payload["writer_id"] != "w-ours"
    updated_store = native_store.load_native_store(tmp_path)
    assert updated_store["last_writer_id"] == saved_payload["writer_id"]
    assert native_store.get_unified_session_marker_path(tmp_path).is_file()

    # CAS: if Vault writer_id changed during refresh, refresh must NOT overwrite the newer switch
    store_before = dict(updated_store)
    cur_wid = store_before["last_writer_id"]
    reads = [_payload(writer_id=cur_wid, expiry=exp_iso), _payload(writer_id="w-concurrent-switch", expiry=exp_iso)]
    written.clear()
    assert native_store.keep_active_vault_token_fresh(
        [acc],
        home=tmp_path,
        now=now,
        refresher=lambda t: TokenData("at-stale", t.refresh_token, int(now) + 3600),
        read_unified_cred=lambda: reads.pop(0),
        write_unified_cred=written.append,
    ) is False
    assert written == []
