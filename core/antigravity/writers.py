from __future__ import annotations

import base64
import json
import os
import secrets
import sqlite3
import tempfile
import time
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable

from core.antigravity.models import (
    AccountRecord,
    SwitchTarget,
    TokenData,
    validate_account,
)
from core.antigravity.oauth_refresh import is_token_expired, refresh_access_token
from core.antigravity.payloads import (
    build_antigravity_credential_payload,
    build_google_oauth_creds_json,
    build_next_google_accounts,
    build_unified_credential_payload,
    build_windows_agent_credential_payload,
    extract_email_from_credential_payload,
)
from core.antigravity.process import (
    find_blocking_processes,
    find_running_processes,
    stop_target_processes,
)
from core.antigravity.protobuf_codec import (
    create_minimal_user_status_payload,
    create_oauth_info,
    create_string_value_payload,
    create_unified_state_entry,
    decode_unified_state_topic_entries,
    replace_unified_topic_entry,
)
from core.antigravity.quota_client import parse_iso_timestamp
from core.antigravity.win_cred import (
    WINDOWS_CREDENTIAL_TARGET,
    WINDOWS_UNIFIED_CREDENTIAL_TARGET,
    read_active_windows_credential,
    read_unified_windows_credential,
    read_windows_credential_snapshot,
    restore_windows_credential_snapshot,
    write_unified_windows_credential,
    write_windows_credential,
)


def write_file_atomically(path: Path, data: str | bytes) -> None:
    """Atomically write a file in its target directory and confirm exact readback."""
    target = Path(path)
    raw = data.encode("utf-8") if isinstance(data, str) else data
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp-", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_path, target)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise

    if target.read_bytes() != raw:
        raise RuntimeError(f"Credential file write could not be confirmed: {target}")


def get_ide_state_db_path(appdata: Path | None = None) -> Path:
    if appdata is None:
        env_appdata = os.environ.get("APPDATA")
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
    override = os.environ.get("AG_NATIVE_TOKENS_PATH", "").strip()
    if override:
        return Path(override)
    return Path.home() / ".open-ag-local" / "native_tokens.json"


def _load_native_store(home: Path | None = None) -> dict:
    path = get_native_tokens_path(home)
    if not path.is_file():
        return {"last_writer_id": "", "native_accounts": {}}
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {"last_writer_id": "", "native_accounts": {}}
    if not isinstance(parsed, dict):
        return {"last_writer_id": "", "native_accounts": {}}
    last_id = parsed.get("last_writer_id")
    native_map = parsed.get("native_accounts")
    return {
        "last_writer_id": last_id if isinstance(last_id, str) else "",
        "native_accounts": native_map if isinstance(native_map, dict) else {},
    }


def _save_native_store(data: dict, home: Path | None = None) -> None:
    write_file_atomically(
        get_native_tokens_path(home),
        json.dumps(data, indent=2),
    )


def get_native_account_token(email: str, *, home: Path | None = None) -> dict | None:
    """Return cached native Antigravity 2.0 OAuth token dict for email if present."""
    clean = (email or "").strip().lower()
    if not clean:
        return None
    store = _load_native_store(home)
    entry = store.get("native_accounts", {}).get(clean)
    if isinstance(entry, dict) and isinstance(entry.get("token"), dict):
        tok = dict(entry["token"])
        if tok.get("access_token") and tok.get("refresh_token"):
            return tok
    return None


def capture_native_unified_credential(
    raw_payload: str | None,
    *,
    home: Path | None = None,
    accounts: Sequence[AccountRecord] | None = None,
) -> bool:
    """Capture a genuine Antigravity 2.0 native Vault token when detected."""
    if not raw_payload:
        return False
    try:
        parsed = json.loads(raw_payload)
    except (json.JSONDecodeError, TypeError):
        return False
    if not isinstance(parsed, dict) or parsed.get("unified") is not True:
        return False
    email = parsed.get("id_token_email")
    writer_id = parsed.get("writer_id")
    tok = parsed.get("token")
    if (
        not isinstance(email, str)
        or not email.strip()
        or not isinstance(writer_id, str)
        or not writer_id.strip()
        or not isinstance(tok, dict)
    ):
        return False
    rt = str(tok.get("refresh_token") or "").strip()
    at = str(tok.get("access_token") or "").strip()
    if not rt or not at:
        return False

    email_low = email.strip().lower()
    store = _load_native_store(home)
    if writer_id.strip() == store.get("last_writer_id"):
        return False
    if accounts:
        for acc in accounts:
            if acc.email.lower() == email_low and acc.token.refresh_token == rt:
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
    _save_native_store(store, home=home)
    return True


def _write_vault_credentials(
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
        or bool(os.environ.get("AG_NATIVE_TOKENS_PATH", "").strip())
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
    if write_unified_cred is not None:
        write_unified_cred(unified_payload)
        if can_persist_store:
            store = _load_native_store(home)
            store["last_writer_id"] = writer_id
            _save_native_store(store, home=home)
        touch_unified_session_marker(home)
        if write_cred is not write_windows_credential:
            write_cred(legacy_payload)
        return
    if write_cred is not write_windows_credential:
        write_cred(unified_payload)
        if can_persist_store:
            store = _load_native_store(home)
            store["last_writer_id"] = writer_id
            _save_native_store(store, home=home)
        touch_unified_session_marker(home)
        return
    if os.name != "nt":
        return
    write_unified_windows_credential(unified_payload)
    if can_persist_store:
        store = _load_native_store(home)
        store["last_writer_id"] = writer_id
        _save_native_store(store, home=home)
    touch_unified_session_marker(home)
    if include_legacy_if_absent or read_windows_credential_snapshot(WINDOWS_CREDENTIAL_TARGET) is not None:
        write_windows_credential(legacy_payload)


def _read_item(con: sqlite3.Connection, key: str) -> str | None:
    row = con.execute("SELECT value FROM ItemTable WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def _write_item(con: sqlite3.Connection, key: str, value: str) -> None:
    con.execute(
        "INSERT INTO ItemTable (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )
    if _read_item(con, key) != value:
        raise RuntimeError(f"Client SQLite write could not be confirmed for key: {key}")


def write_ide_state_db(db_path: Path, account: AccountRecord) -> None:
    """Back up and update Antigravity IDE state.vscdb with account credentials."""
    target = Path(db_path)
    existed = target.is_file()
    if existed:
        ro = sqlite3.connect(f"file:{target.resolve().as_posix()}?mode=ro", uri=True, timeout=3.0)
        try:
            existing_oauth = _read_item(ro, "antigravityUnifiedStateSync.oauthToken")
            if existing_oauth:
                decode_unified_state_topic_entries(base64.b64decode(existing_oauth, validate=True))
        finally:
            ro.close()

    target.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(target), timeout=3.0)
    try:
        if existed:
            backup_path = target.with_name(target.name + ".account-switch.backup")
            bak_con = sqlite3.connect(str(backup_path))
            try:
                con.backup(bak_con)
            finally:
                bak_con.close()
        else:
            con.execute("CREATE TABLE ItemTable (key TEXT PRIMARY KEY, value TEXT)")

        token = account.token
        is_gcp_tos = False if token.oauth_client_key == "antigravity_enterprise" else token.is_gcp_tos
        oauth_info = create_oauth_info(
            token.access_token,
            token.refresh_token,
            token.expiry_timestamp,
            is_gcp_tos=is_gcp_tos,
            id_token=token.id_token,
            email=account.email,
        )

        with con:
            existing_oauth = _read_item(con, "antigravityUnifiedStateSync.oauthToken")
            if existing_oauth:
                updated_blob = replace_unified_topic_entry(
                    base64.b64decode(existing_oauth, validate=True),
                    "oauthTokenInfoSentinelKey",
                    oauth_info,
                )
                oauth_value = base64.b64encode(updated_blob).decode("ascii")
            else:
                oauth_value = create_unified_state_entry("oauthTokenInfoSentinelKey", oauth_info)

            _write_item(con, "antigravityUnifiedStateSync.oauthToken", oauth_value)
            _write_item(
                con,
                "antigravityUnifiedStateSync.userStatus",
                create_unified_state_entry(
                    "userStatusSentinelKey",
                    create_minimal_user_status_payload(account.email),
                ),
            )

            project = (token.project_id or "").strip()
            if project:
                _write_item(
                    con,
                    "antigravityUnifiedStateSync.enterprisePreferences",
                    create_unified_state_entry(
                        "enterpriseGcpProjectId",
                        create_string_value_payload(project),
                    ),
                )
            else:
                con.execute(
                    "DELETE FROM ItemTable WHERE key = ?",
                    ("antigravityUnifiedStateSync.enterprisePreferences",),
                )
                if _read_item(con, "antigravityUnifiedStateSync.enterprisePreferences") is not None:
                    raise RuntimeError("Previous account project could not be cleared")

            _write_item(
                con,
                "antigravityAuthStatus",
                json.dumps(
                    {
                        "name": account.name or account.email,
                        "email": account.email,
                        "apiKey": token.access_token,
                    },
                    separators=(",", ":"),
                ),
            )
            _write_item(con, "antigravityOnboarding", "true")
            for stale_key in ("jetskiStateSync.agentManagerInitState", "google.antigravity"):
                con.execute("DELETE FROM ItemTable WHERE key = ?", (stale_key,))
    finally:
        con.close()


def switch_ide(
    account: AccountRecord,
    *,
    home: Path | None = None,
    appdata: Path | None = None,
    write_cred: Callable[[str], None] = write_windows_credential,
    write_unified_cred: Callable[[str], None] | None = None,
    write_vault: bool = True,
) -> None:
    """Switch active account for Antigravity IDE."""
    db_path = get_ide_state_db_path(appdata)
    write_ide_state_db(db_path, account)
    if write_vault:
        _write_vault_credentials(
            account,
            home=home,
            write_cred=write_cred,
            write_unified_cred=write_unified_cred,
            include_legacy_if_absent=True,
        )
    payload = build_windows_agent_credential_payload(account)
    write_file_atomically(get_standalone_token_path(home), payload)


def switch_classic(
    account: AccountRecord,
    *,
    home: Path | None = None,
    write_cred: Callable[[str], None] = write_windows_credential,
    write_unified_cred: Callable[[str], None] | None = None,
) -> None:
    """Hot-swap active account for Antigravity 2.0 via unified Windows Vault + session marker."""
    _write_vault_credentials(
        account,
        home=home,
        write_cred=write_cred,
        write_unified_cred=write_unified_cred,
        include_legacy_if_absent=False,
    )


def _read_bounded_bytes(path: Path) -> bytes | None:
    if not path.exists():
        return None
    if not path.is_file():
        raise ValueError(f"Destination is not a regular file: {path}")
    return path.read_bytes()


def _restore_file_bytes(path: Path, before: bytes | None, replacement: bytes) -> None:
    current = _read_bounded_bytes(path)
    if current == before:
        return
    if current != replacement:
        raise RuntimeError(f"Credential file changed externally during switch: {path}")
    if before is None:
        path.unlink(missing_ok=True)
    else:
        write_file_atomically(path, before)


def switch_agy(
    account: AccountRecord,
    *,
    home: Path | None = None,
    read_snapshot: Callable[[str], Any] = read_windows_credential_snapshot,
    restore_snapshot: Callable[[Any, str], None] = restore_windows_credential_snapshot,
    write_cred: Callable[[str], None] = write_windows_credential,
    write_unified_cred: Callable[[str], None] | None = None,
    include_legacy_if_absent: bool = False,
) -> None:
    """Switch active account for Antigravity CLI (agy) with rollback on error."""
    use_real_snapshot = (
        read_snapshot is read_windows_credential_snapshot
        and restore_snapshot is restore_windows_credential_snapshot
    )
    snap_target = WINDOWS_UNIFIED_CREDENTIAL_TARGET
    before_unified = read_snapshot(snap_target)
    before_legacy = read_snapshot(WINDOWS_CREDENTIAL_TARGET) if use_real_snapshot else None
    written_files: list[tuple[Path, bytes | None, bytes]] = []

    def staged_write(dest: Path, text: str) -> None:
        before = _read_bounded_bytes(dest)
        replacement = text.encode("utf-8")
        write_file_atomically(dest, replacement)
        written_files.append((dest, before, replacement))

    try:
        cli_path = get_agy_cli_token_path(home)
        creds_path = get_google_oauth_creds_path(home)
        accounts_path = get_google_accounts_path(home)

        current_accounts: dict | None = None
        if accounts_path.exists():
            current_accounts = json.loads(accounts_path.read_text(encoding="utf-8"))

        staged_write(cli_path, build_antigravity_credential_payload(account.token))
        staged_write(creds_path, build_google_oauth_creds_json(account.token))
        next_accounts = build_next_google_accounts(current_accounts, account.email)
        staged_write(accounts_path, json.dumps(next_accounts, indent=2))

        if read_snapshot(snap_target) != before_unified:
            raise RuntimeError("Windows credential changed before completing switch")

        _write_vault_credentials(
            account,
            home=home,
            write_cred=write_cred,
            write_unified_cred=write_unified_cred,
            include_legacy_if_absent=include_legacy_if_absent,
        )

        for dest, _, expected in written_files:
            if _read_bounded_bytes(dest) != expected:
                raise RuntimeError(f"Credential file changed during switch: {dest}")
    except Exception as exc:
        rollback_errors: list[Exception] = []
        try:
            restore_snapshot(before_unified, snap_target)
            if use_real_snapshot and before_legacy is not None:
                restore_snapshot(before_legacy, WINDOWS_CREDENTIAL_TARGET)
        except Exception as rb_err:
            rollback_errors.append(rb_err)
        for dest, before, replacement in reversed(written_files):
            try:
                _restore_file_bytes(dest, before, replacement)
            except Exception as rb_err:
                rollback_errors.append(rb_err)
        if rollback_errors:
            raise RuntimeError(f"Switch failed and rollback encountered errors: {rollback_errors[0]}") from exc
        raise


def switch_all(
    account: AccountRecord,
    *,
    home: Path | None = None,
    appdata: Path | None = None,
    read_snapshot: Callable[[str], Any] = read_windows_credential_snapshot,
    restore_snapshot: Callable[[Any, str], None] = restore_windows_credential_snapshot,
    write_cred: Callable[[str], None] = write_windows_credential,
    write_unified_cred: Callable[[str], None] | None = None,
) -> None:
    """Switch active account for IDE, Antigravity 2.0, and CLI agy with a single vault write."""
    switch_ide(
        account,
        home=home,
        appdata=appdata,
        write_cred=write_cred,
        write_unified_cred=write_unified_cred,
        write_vault=False,
    )
    switch_agy(
        account,
        home=home,
        read_snapshot=read_snapshot,
        restore_snapshot=restore_snapshot,
        write_cred=write_cred,
        write_unified_cred=write_unified_cred,
        include_legacy_if_absent=True,
    )


def switch_account(
    account: AccountRecord,
    target: SwitchTarget,
    *,
    refresh_if_expired: bool = True,
    home: Path | None = None,
    appdata: Path | None = None,
    refresher: Callable[[TokenData], TokenData] = refresh_access_token,
    read_snapshot: Callable[[str], Any] = read_windows_credential_snapshot,
    restore_snapshot: Callable[[Any, str], None] = restore_windows_credential_snapshot,
    write_cred: Callable[[str], None] = write_windows_credential,
    write_unified_cred: Callable[[str], None] | None = None,
) -> tuple[AccountRecord, str | None]:
    """Validate, optionally refresh token, and apply account to the selected target."""
    validated = validate_account(account)
    warning_msg: str | None = None

    if refresh_if_expired and is_token_expired(validated.token, leeway_seconds=2700):
        if validated.token.refresh_token:
            try:
                refreshed_token = refresher(validated.token)
                validated = replace(validated, token=refreshed_token)
            except Exception as exc:
                if is_token_expired(validated.token, leeway_seconds=300):
                    raise RuntimeError(f"Token expired and refresh failed: {exc}") from exc
                warning_msg = f"Token refresh failed (using existing token): {exc}"

    if target == "ide":
        switch_ide(
            validated,
            home=home,
            appdata=appdata,
            write_cred=write_cred,
            write_unified_cred=write_unified_cred,
        )
    elif target == "classic":
        switch_classic(
            validated,
            home=home,
            write_cred=write_cred,
            write_unified_cred=write_unified_cred,
        )
    elif target == "agy":
        switch_agy(
            validated,
            home=home,
            read_snapshot=read_snapshot,
            restore_snapshot=restore_snapshot,
            write_cred=write_cred,
            write_unified_cred=write_unified_cred,
        )
    elif target == "all":
        switch_all(
            validated,
            home=home,
            appdata=appdata,
            read_snapshot=read_snapshot,
            restore_snapshot=restore_snapshot,
            write_cred=write_cred,
            write_unified_cred=write_unified_cred,
        )
    else:
        raise ValueError(f"Unknown switch target: {target}")

    return validated, warning_msg


def detect_current_accounts(
    *,
    home: Path | None = None,
    appdata: Path | None = None,
    read_cred: Callable[[], str | None] = read_active_windows_credential,
    accounts: Sequence[AccountRecord] | None = None,
) -> dict[str, str | None]:
    """Detect currently active account emails across Windows Vault, IDE, and CLI."""
    cred_email: str | None = None
    try:
        raw_cred = read_cred()
        cred_email = extract_email_from_credential_payload(raw_cred, accounts=accounts)
        if raw_cred and (
            home is not None
            or read_cred is read_active_windows_credential
            or bool(os.environ.get("AG_NATIVE_TOKENS_PATH", "").strip())
        ):
            try:
                capture_native_unified_credential(raw_cred, home=home, accounts=accounts)
            except Exception:
                pass
    except Exception:
        cred_email = None

    ide_email: str | None = None
    ide_db = get_ide_state_db_path(appdata)
    if ide_db.is_file():
        try:
            con = sqlite3.connect(
                f"file:{ide_db.resolve().as_posix()}?mode=ro", uri=True, timeout=1.5
            )
            try:
                raw_auth = _read_item(con, "antigravityAuthStatus")
            finally:
                con.close()
            if raw_auth:
                parsed = json.loads(raw_auth)
                if isinstance(parsed, dict) and isinstance(parsed.get("email"), str):
                    ide_email = parsed["email"].strip() or None
        except Exception:
            ide_email = None

    agy_email: str | None = None
    cli_token_file = get_agy_cli_token_path(home)
    if cli_token_file.is_file():
        try:
            agy_email = extract_email_from_credential_payload(
                cli_token_file.read_text(encoding="utf-8"),
                accounts=accounts,
            )
        except Exception:
            agy_email = None

    if not agy_email:
        marker = get_unified_session_marker_path(home)
        accounts_file = get_google_accounts_path(home)
        marker_exists = marker.is_file()
        accounts_exists = accounts_file.is_file()
        prefer_unified = False
        if marker_exists and cred_email:
            if not accounts_exists:
                prefer_unified = True
            else:
                try:
                    prefer_unified = marker.stat().st_mtime >= accounts_file.stat().st_mtime
                except Exception:
                    prefer_unified = False
        if prefer_unified:
            agy_email = cred_email
        elif accounts_exists:
            try:
                parsed = json.loads(accounts_file.read_text(encoding="utf-8"))
                if isinstance(parsed, dict) and isinstance(parsed.get("active"), str):
                    agy_email = parsed["active"].strip() or None
            except Exception:
                agy_email = None
        if not agy_email and marker_exists and cred_email:
            agy_email = cred_email

    return {
        "credential_store": cred_email,
        "ide": ide_email,
        "agy": agy_email,
    }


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
    raw = read_unified_cred()
    if not raw:
        return False
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return False
    if not isinstance(parsed, dict) or parsed.get("unified") is not True:
        return False
    email = str(parsed.get("id_token_email") or "").strip()
    writer_id = str(parsed.get("writer_id") or "").strip()
    tok = parsed.get("token")
    if not email or not writer_id or not isinstance(tok, dict):
        return False

    store = _load_native_store(home)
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
    write_unified_cred(payload)
    store["last_writer_id"] = new_writer_id
    _save_native_store(store, home=home)
    touch_unified_session_marker(home)
    return True


__all__ = [
    "capture_native_unified_credential",
    "detect_current_accounts",
    "find_blocking_processes",
    "find_running_processes",
    "get_agy_cli_token_path",
    "get_google_accounts_path",
    "get_google_oauth_creds_path",
    "get_ide_state_db_path",
    "get_native_account_token",
    "get_native_tokens_path",
    "get_standalone_token_path",
    "get_unified_session_marker_path",
    "keep_active_vault_token_fresh",
    "stop_target_processes",
    "switch_account",
    "switch_agy",
    "switch_all",
    "switch_classic",
    "switch_ide",
    "touch_unified_session_marker",
    "write_file_atomically",
    "write_ide_state_db",
]
