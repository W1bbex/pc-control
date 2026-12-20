from __future__ import annotations

import base64
import json
import logging
import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

from core.antigravity.models import (
    AccountRecord,
    SwitchTarget,
    TokenData,
    validate_account,
)
from core.antigravity.native_store import (
    capture_native_unified_credential,
    get_agy_cli_token_path,
    get_google_accounts_path,
    get_google_oauth_creds_path,
    get_ide_state_db_path,
    get_standalone_token_path,
    get_unified_session_marker_path,
    write_file_atomically,
    write_vault_credentials,
)
from core.antigravity.oauth_refresh import is_token_expired, refresh_access_token
from core.antigravity.payloads import (
    build_antigravity_credential_payload,
    build_google_oauth_creds_json,
    build_next_google_accounts,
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
from core.antigravity.win_cred import (
    WINDOWS_CREDENTIAL_TARGET,
    WINDOWS_UNIFIED_CREDENTIAL_TARGET,
    read_active_windows_credential,
    read_windows_credential_snapshot,
    restore_windows_credential_snapshot,
    write_windows_credential,
)
from core.runtime_config import get_env

LOG = logging.getLogger(__name__)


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
        write_vault_credentials(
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
    write_vault_credentials(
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

        write_vault_credentials(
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


def _detect_ide_email(appdata: Path | None) -> str | None:
    ide_db = get_ide_state_db_path(appdata)
    if not ide_db.is_file():
        return None
    try:
        con = sqlite3.connect(f"file:{ide_db.resolve().as_posix()}?mode=ro", uri=True, timeout=1.5)
        try:
            raw_auth = _read_item(con, "antigravityAuthStatus")
        finally:
            con.close()
        parsed = json.loads(raw_auth) if raw_auth else None
        if isinstance(parsed, dict) and isinstance(parsed.get("email"), str):
            return parsed["email"].strip() or None
    except Exception:
        return None
    return None


def _detect_agy_email(
    home: Path | None,
    cred_email: str | None,
    accounts: Sequence[AccountRecord] | None,
) -> str | None:
    cli_token_file = get_agy_cli_token_path(home)
    if cli_token_file.is_file():
        try:
            agy_email = extract_email_from_credential_payload(cli_token_file.read_text(encoding="utf-8"), accounts=accounts)
            if agy_email:
                return agy_email
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            LOG.debug("Failed to read agy CLI token file %s: %s", cli_token_file, exc)
    marker = get_unified_session_marker_path(home)
    accounts_file = get_google_accounts_path(home)
    marker_exists = marker.is_file()
    accounts_exists = accounts_file.is_file()
    if marker_exists and cred_email and not accounts_exists:
        return cred_email
    if marker_exists and cred_email and accounts_exists:
        try:
            if marker.stat().st_mtime >= accounts_file.stat().st_mtime:
                return cred_email
        except OSError as exc:
            LOG.debug("Failed to stat session marker or accounts file: %s", exc)
    if accounts_exists:
        try:
            parsed = json.loads(accounts_file.read_text(encoding="utf-8"))
            if isinstance(parsed, dict) and isinstance(parsed.get("active"), str):
                active = parsed["active"].strip()
                if active:
                    return active
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            LOG.debug("Failed to read active account from %s: %s", accounts_file, exc)
    return cred_email if (marker_exists and cred_email) else None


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
        should_capture = home is not None or read_cred is read_active_windows_credential or bool(get_env("AG_NATIVE_TOKENS_PATH", "").strip())
        if raw_cred and should_capture:
            try:
                capture_native_unified_credential(raw_cred, home=home, accounts=accounts)
            except Exception as exc:
                logging.getLogger("pc-control.antigravity.writers").warning("Failed to capture native unified credential: %s", exc)
    except Exception:
        cred_email = None
    return {
        "credential_store": cred_email,
        "ide": _detect_ide_email(appdata),
        "agy": _detect_agy_email(home, cred_email, accounts),
    }


__all__ = [
    "detect_current_accounts",
    "find_blocking_processes",
    "find_running_processes",
    "stop_target_processes",
    "switch_account",
    "switch_agy",
    "switch_all",
    "switch_classic",
    "switch_ide",
    "write_ide_state_db",
]
