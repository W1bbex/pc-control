"""Paths, native Vault token store, and unified session refresh helpers for Antigravity."""

from __future__ import annotations

import json
import os
import secrets
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

from core.antigravity.models import AccountRecord, TokenData
from core.antigravity.oauth_refresh import refresh_access_token
from core.antigravity.payloads import (
    build_unified_credential_payload,
    build_windows_agent_credential_payload,
)
from core.antigravity.quota_client import parse_iso_timestamp
from core.antigravity.win_cred import (
    WINDOWS_CREDENTIAL_TARGET,
    read_unified_windows_credential,
    read_windows_credential_snapshot,
    write_unified_windows_credential,
    write_windows_credential,
)
from core.atomic_files import write_bytes_atomic
from core.runtime_config import get_env

_NATIVE_STORE_LOCK = threading.RLock()


def write_file_atomically(path: Path, data: str | bytes) -> None:
    """Atomically write a file in its target directory and confirm exact readback."""
    raw = data.encode("utf-8") if isinstance(data, str) else data
    write_bytes_atomic(path, raw, verify_readback=True)


def get_ide_state_db_path(appdata: Path | None = None) -> Path:
    if appdata is None:
        env_appdata = get_env("APPDATA")
        base = Path(env_appdata) if env_appdata else (Path.home() / "AppData" / "Roaming")
    else:
        base = Path(appdata)
    return base / "Antigravity IDE" / "User" / "globalStorage" / "state.vscdb"


def get_standalone_token_path(home: Path | None = None) -> Path:
    base = Path.home() if home is None else Path(home)
    return base / ".gemini" / "jetski-standalone-oauth-token"


def get_agy_cli_token_path(home: Path | None = None) -> Path:
    base = Path.home() if home is None else Path(home)
    return base / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"


def get_google_oauth_creds_path(home: Path | None = None) -> Path:
    base = Path.home() if home is None else Path(home)
    return base / ".gemini" / "oauth_creds.json"


def get_google_accounts_path(home: Path | None = None) -> Path:
    base = Path.home() if home is None else Path(home)
    return base / ".gemini" / "google_accounts.json"


def get_unified_session_marker_path(home: Path | None = None) -> Path:
    base = Path.home() if home is None else Path(home)
    return base / ".gemini" / "antigravity-unified-session"


def touch_unified_session_marker(home: Path | None = None) -> Path:
    """Create or update ~/.gemini/antigravity-unified-session with a single write event."""
    marker = get_unified_session_marker_path(home)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_bytes(b"")
    return marker


def get_native_tokens_path(home: Path | None = None) -> Path:
    if home is not None:
        return Path(home) / ".open-ag-local" / "native_tokens.json"
    override = get_env("AG_NATIVE_TOKENS_PATH", "").strip()
    if override:
        return Path(override)
    return Path.home() / ".open-ag-local" / "native_tokens.json"


def _load_native_store_internal(home: Path | None = None, *, raise_on_io_error: bool = False) -> dict[str, Any]:
    path = get_native_tokens_path(home)
    if not path.is_file():
        return {"last_writer_id": "", "native_accounts": {}}
    try:
        raw_text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {"last_writer_id": "", "native_accounts": {}}
    except OSError:
        if raise_on_io_error:
            raise
        return {"last_writer_id": "", "native_accounts": {}}
    try:
        parsed = json.loads(raw_text)
    except (json.JSONDecodeError, ValueError):
        return {"last_writer_id": "", "native_accounts": {}}
    if not isinstance(parsed, dict):
        return {"last_writer_id": "", "native_accounts": {}}
    last_id = parsed.get("last_writer_id")
    native_map = parsed.get("native_accounts")
    return {
        "last_writer_id": last_id if isinstance(last_id, str) else "",
        "native_accounts": native_map if isinstance(native_map, dict) else {},
    }


def load_native_store(home: Path | None = None) -> dict[str, Any]:
    with _NATIVE_STORE_LOCK:
        return _load_native_store_internal(home, raise_on_io_error=False)


def save_native_store(data: dict[str, Any], home: Path | None = None) -> None:
    write_file_atomically(
        get_native_tokens_path(home),
        json.dumps(data, indent=2),
    )


def get_native_account_token(email: str, *, home: Path | None = None) -> dict[str, Any] | None:
    """Return cached native Antigravity 2.0 OAuth token dict for email if present."""
    clean = (email or "").strip().lower()
    if not clean:
        return None
    store = load_native_store(home)
    entry = store.get("native_accounts", {}).get(clean)
    if isinstance(entry, dict) and isinstance(entry.get("token"), dict):
        tok = dict(entry["token"])
        if tok.get("access_token") and tok.get("refresh_token"):
            return tok
    return None


def _parse_native_unified_payload(raw_payload: str | None) -> tuple[str, str, dict[str, Any], str] | None:
    if not raw_payload:
        return None
    try:
        parsed = json.loads(raw_payload)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(parsed, dict) or parsed.get("unified") is not True:
        return None
    email = parsed.get("id_token_email")
    writer_id = parsed.get("writer_id")
    tok = parsed.get("token")
    if not (isinstance(email, str) and isinstance(writer_id, str) and isinstance(tok, dict)):
        return None
    email_low = email.strip().lower()
    writer_clean = writer_id.strip()
    rt = str(tok.get("refresh_token") or "").strip()
    at = str(tok.get("access_token") or "").strip()
    if not (email_low and writer_clean and rt and at):
        return None
    return email_low, writer_clean, tok, rt


def capture_native_unified_credential(
    raw_payload: str | None,
    *,
    home: Path | None = None,
    accounts: Sequence[AccountRecord] | None = None,
) -> bool:
    """Capture a genuine Antigravity 2.0 native Vault token when detected."""
    parsed = _parse_native_unified_payload(raw_payload)
    if parsed is None:
        return False
    email_low, writer_id, tok, rt = parsed

    with _NATIVE_STORE_LOCK:
        store = _load_native_store_internal(home, raise_on_io_error=True)
        if writer_id == store.get("last_writer_id"):
            return False
        if accounts and any(acc.email.lower() == email_low and acc.token.refresh_token == rt for acc in accounts):
            return False

        native_map = dict(store.get("native_accounts") or {})
        prev = native_map.get(email_low)
        prev_tok = prev.get("token") if isinstance(prev, dict) else None
        if prev_tok == tok:
            return False

        native_map[email_low] = {
            "token": dict(tok),
            "saved_at": int(time.time()),
        }
        store["native_accounts"] = native_map
        save_native_store(store, home=home)
        return True


def write_vault_credentials(
    account: AccountRecord,
    *,
    home: Path | None = None,
    write_cred: Callable[[str], None] = write_windows_credential,
    write_unified_cred: Callable[[str], None] | None = None,
    include_legacy_if_absent: bool = False,
) -> None:
    can_persist_store = (
        home is not None
        or (write_unified_cred is None and write_cred is write_windows_credential)
        or bool(get_env("AG_NATIVE_TOKENS_PATH", "").strip())
    )
    writer_id = secrets.token_urlsafe(32)
    native_tok = get_native_account_token(account.email, home=home) if can_persist_store else None
    if native_tok is not None:
        unified_payload = json.dumps(
            {
                "token": native_tok,
                "auth_method": "consumer",
                "unified": True,
                "id_token_email": account.email,
                "writer_id": writer_id,
            },
            separators=(",", ":"),
        )
    else:
        unified_payload = build_unified_credential_payload(account, writer_id=writer_id)

    legacy_payload = build_windows_agent_credential_payload(account)

    def _record_unified_write() -> None:
        if can_persist_store:
            with _NATIVE_STORE_LOCK:
                store = _load_native_store_internal(home, raise_on_io_error=True)
                store["last_writer_id"] = writer_id
                save_native_store(store, home=home)
        touch_unified_session_marker(home)

    if write_unified_cred is not None:
        write_unified_cred(unified_payload)
        _record_unified_write()
        if write_cred is not write_windows_credential:
            write_cred(legacy_payload)
        return
    if write_cred is not write_windows_credential:
        write_cred(unified_payload)
        _record_unified_write()
        return
    if os.name != "nt":
        return
    write_unified_windows_credential(unified_payload)
    _record_unified_write()
    if include_legacy_if_absent or read_windows_credential_snapshot(WINDOWS_CREDENTIAL_TARGET) is not None:
        write_windows_credential(legacy_payload)


def _parse_unified_vault_entry(raw: str | None) -> tuple[str, str, dict[str, Any]] | None:
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(parsed, dict) or parsed.get("unified") is not True:
        return None
    email = str(parsed.get("id_token_email") or "").strip()
    writer_id = str(parsed.get("writer_id") or "").strip()
    tok = parsed.get("token")
    if not email or not writer_id or not isinstance(tok, dict):
        return None
    return email, writer_id, tok


def keep_active_vault_token_fresh(
    accounts: Sequence[AccountRecord],
    *,
    home: Path | None = None,
    leeway_seconds: int = 900,
    now: float | None = None,
    refresher: Callable[[TokenData], TokenData] = refresh_access_token,
    read_unified_cred: Callable[[], str | None] = read_unified_windows_credential,
    write_unified_cred: Callable[[str], None] = write_unified_windows_credential,
) -> bool:
    """Preemptively refresh Vault access_token for our written unified sessions before LS tries."""
    entry = _parse_unified_vault_entry(read_unified_cred())
    if entry is None:
        return False
    email, writer_id, tok = entry

    store = load_native_store(home)
    if writer_id != store.get("last_writer_id"):
        return False

    vault_rt = str(tok.get("refresh_token") or "").strip()
    matched = next(
        (
            acc
            for acc in accounts
            if acc.email.lower() == email.lower() and acc.token.refresh_token == vault_rt
        ),
        None,
    )
    if matched is None:
        return False

    cur_ts = time.time() if now is None else float(now)
    exp_ts = parse_iso_timestamp(str(tok.get("expiry") or ""))
    if exp_ts is not None and exp_ts - cur_ts > leeway_seconds:
        return False

    refreshed = refresher(matched.token)
    updated_acc = replace(matched, token=refreshed)
    new_writer_id = secrets.token_urlsafe(32)
    payload = build_unified_credential_payload(updated_acc, writer_id=new_writer_id)
    with _NATIVE_STORE_LOCK:
        # Re-read Vault and store under lock so a concurrent account switch is never overwritten.
        latest = _parse_unified_vault_entry(read_unified_cred())
        if latest is None or latest[1] != writer_id:
            return False
        latest_store = _load_native_store_internal(home, raise_on_io_error=True)
        if latest_store.get("last_writer_id") != writer_id:
            return False
        write_unified_cred(payload)
        latest_store["last_writer_id"] = new_writer_id
        save_native_store(latest_store, home=home)
        touch_unified_session_marker(home)
    return True
