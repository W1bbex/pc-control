#!/usr/bin/env python3
"""Antigravity Switcher Engine: Safe, cross-platform Antigravity account management.

Supports:
- Windows host and Linux/VDS environments.
- Decrypting/encrypting accounts & tokens from ~/.antigravity-agent/cloud_accounts.db.
- Auto-refreshing OAuth access tokens via Google OAuth (core.antigravity_oauth).
- Injecting credentials into Antigravity IDE state (core.antigravity_vscdb).
- Auto-switching accounts when quotas are depleted.
- Portable export/import of accounts across machines (Windows -> Linux/VDS).
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from core.antigravity_crypto import AntigravityCrypto, ProtobufHelper
from core.antigravity_oauth import (
    GOOGLE_TOKEN_URL,
    coerce_expiry_timestamp,
    refresh_account_token,
    resolve_oauth_credentials,
)
from core.antigravity_process import (
    IDE_PROCESS_NAMES,
    is_ide_running,
    kill_ide,
    launch_ide,
)
from core.antigravity_quota import (
    empty_quota_summary,
    parse_iso_timestamp,
    parse_quota_payload,
    select_best_account,
)
from core.antigravity_vscdb import (
    apply_device_profile_to_storage,
    extract_device_profile,
    inject_credentials_into_vscdb,
    rollback_ide_state,
)
from core.atomic_files import write_text_atomic
from core.private_files import write_private_json

LOG = logging.getLogger("pc-control.antigravity")

DEFAULT_CLIENT_ID = os.getenv("ANTIGRAVITY_CLIENT_ID", "")
DEFAULT_CLIENT_SECRET = os.getenv("ANTIGRAVITY_CLIENT_SECRET", "")

_resolve_oauth_credentials = resolve_oauth_credentials
_coerce_expiry_timestamp = coerce_expiry_timestamp


class AntigravityAccountManager:
    """High-level management of Antigravity accounts, tokens, quotas, and switching."""

    IDE_PROCESS_NAMES = IDE_PROCESS_NAMES

    def __init__(self, crypto: Optional[AntigravityCrypto] = None):
        self.crypto = crypto or AntigravityCrypto()
        self.proto = ProtobufHelper()

    @staticmethod
    def get_cloud_db_path() -> Path:
        """Locates ~/.antigravity-agent/cloud_accounts.db."""
        custom = os.environ.get("ANTIGRAVITY_CLOUD_DB")
        if custom:
            return Path(custom)
        return Path.home() / ".antigravity-agent" / "cloud_accounts.db"

    @staticmethod
    def get_ide_state_paths() -> Tuple[Optional[Path], Optional[Path]]:
        """Returns (state.vscdb_path, storage.json_path)."""
        if sys.platform == "win32":
            appdata = os.environ.get("APPDATA", "")
            candidates_vscdb = [
                Path(appdata) / "Antigravity IDE" / "User" / "globalStorage" / "state.vscdb",
                Path(appdata) / "Antigravity" / "User" / "globalStorage" / "state.vscdb",
            ]
            candidates_storage = [
                Path(appdata) / "Antigravity IDE" / "User" / "globalStorage" / "storage.json",
                Path(appdata) / "Antigravity" / "User" / "globalStorage" / "storage.json",
                Path(appdata) / "Antigravity" / "storage.json",
            ]
        elif sys.platform == "darwin":
            home = Path.home()
            candidates_vscdb = [
                home / "Library" / "Application Support" / "Antigravity IDE" / "User" / "globalStorage" / "state.vscdb",
                home / "Library" / "Application Support" / "Antigravity" / "User" / "globalStorage" / "state.vscdb",
            ]
            candidates_storage = [
                home / "Library" / "Application Support" / "Antigravity IDE" / "User" / "globalStorage" / "storage.json",
                home / "Library" / "Application Support" / "Antigravity" / "User" / "globalStorage" / "storage.json",
            ]
        else:
            home = Path.home()
            candidates_vscdb = [
                home / ".config" / "Antigravity IDE" / "User" / "globalStorage" / "state.vscdb",
                home / ".config" / "Antigravity" / "User" / "globalStorage" / "state.vscdb",
                home / ".gemini" / "state.vscdb",
            ]
            candidates_storage = [
                home / ".config" / "Antigravity IDE" / "User" / "globalStorage" / "storage.json",
                home / ".config" / "Antigravity" / "User" / "globalStorage" / "storage.json",
                home / ".gemini" / "storage.json",
            ]

        return next((p for p in candidates_vscdb if p.exists()), None), next((p for p in candidates_storage if p.exists()), None)

    @staticmethod
    def _parse_iso_ts(value: Any) -> Optional[float]:
        return parse_iso_timestamp(value)

    @classmethod
    def _parse_quota_payload(cls, quota_dict: Dict[str, Any]) -> Dict[str, Any]:
        return parse_quota_payload(quota_dict)

    def _decrypt_optional_json(self, raw_payload: Optional[str], context: str) -> Optional[Dict[str, Any]]:
        if not raw_payload:
            return None
        try:
            data = self.crypto.decrypt_payload(raw_payload)
            return data if isinstance(data, dict) else None
        except Exception as exc:
            LOG.debug("Could not decrypt %s: %s", context, exc)
            return None

    def list_accounts(self) -> List[Dict[str, Any]]:
        """List all accounts with decrypted quotas and metadata."""
        db_path = self.get_cloud_db_path()
        if not db_path.exists():
            LOG.warning("Cloud accounts db not found at %s", db_path)
            return []

        conn = sqlite3.connect(str(db_path))
        conn.row_factory = sqlite3.Row
        accounts: List[Dict[str, Any]] = []

        try:
            rows = conn.execute(
                "SELECT id, provider, email, name, avatar_url, token_json, quota_json, "
                "device_profile_json, created_at, last_used, status, is_active FROM accounts"
            ).fetchall()

            for r in rows:
                item = dict(r)
                raw_email = item.get("email") or ""
                quota_dict = self._decrypt_optional_json(item.get("quota_json"), f"quota for {raw_email}")
                parsed_quota = self._parse_quota_payload(quota_dict) if quota_dict else empty_quota_summary()
                token_dict = self._decrypt_optional_json(item.get("token_json"), f"token for {raw_email}") or {}
                expiry_ts = _coerce_expiry_timestamp(token_dict.get("expiry_timestamp"), 0.0)
                has_unexpired_access = bool(token_dict.get("access_token")) and not (
                    expiry_ts > 0.0 and expiry_ts <= time.time()
                )
                has_valid_token = bool(token_dict.get("refresh_token")) or has_unexpired_access

                accounts.append({
                    "id": item["id"],
                    "email": raw_email,
                    "name": item.get("name") or raw_email.split("@")[0],
                    "is_active": bool(item.get("is_active")),
                    "status": item.get("status", "active"),
                    "last_used": item.get("last_used") or 0,
                    "min_quota": parsed_quota["min_quota"],
                    "has_quota_data": parsed_quota["has_quota_data"],
                    "reset_time": parsed_quota["reset_time"],
                    "models_quota": parsed_quota["models_quota"],
                    "quota_groups": parsed_quota["quota_groups"],
                    "subscription_tier": parsed_quota["subscription_tier"],
                    "is_forbidden": parsed_quota["is_forbidden"],
                    "has_valid_token": has_valid_token,
                })
        finally:
            conn.close()

        accounts.sort(key=lambda a: (not a["is_active"], -a["last_used"]))
        return accounts

    def get_active_account(self) -> Optional[Dict[str, Any]]:
        """Returns the currently active account."""
        accounts = self.list_accounts()
        for a in accounts:
            if a["is_active"]:
                return a
        return accounts[0] if accounts else None

    @staticmethod
    def get_visible_models() -> Optional[List[str]]:
        """Read user-enabled models from local Antigravity gui_config.json when present."""
        cfg_path = Path.home() / ".antigravity-agent" / "gui_config.json"
        if not cfg_path.is_file():
            return None
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            LOG.debug("Ignoring invalid gui_config.json at %s: %s", cfg_path, exc)
            return None
        if not isinstance(data, dict) or not isinstance(data.get("model_visibility"), dict):
            return None
        enabled = [str(model_id) for model_id, flag in data["model_visibility"].items() if flag is True]
        return enabled or None

    def find_best_account(self, preferred_model: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """Find account with highest available quota."""
        return select_best_account(
            self.list_accounts(),
            preferred_model=preferred_model,
            visible_models=self.get_visible_models(),
        )

    def refresh_token_if_needed(self, account_row: Dict[str, Any], force: bool = False) -> Dict[str, Any]:
        """Refreshes the OAuth access token if expired or close to expiry."""
        return refresh_account_token(
            account_row,
            self.crypto,
            self.get_cloud_db_path(),
            force=force,
            connect_fn=sqlite3.connect,
            client_id_default=DEFAULT_CLIENT_ID,
            client_secret_default=DEFAULT_CLIENT_SECRET,
            token_url=GOOGLE_TOKEN_URL,
        )

    @staticmethod
    def is_ide_running() -> bool:
        return is_ide_running()

    @staticmethod
    def kill_ide(timeout_sec: float = 8.0) -> None:
        kill_ide(timeout_sec=timeout_sec)

    @staticmethod
    def launch_ide() -> bool:
        return launch_ide()

    @staticmethod
    def _load_account_row(db_path: Path, account_id_or_email: str) -> Dict[str, Any]:
        conn = sqlite3.connect(str(db_path))
        conn.row_factory = sqlite3.Row
        try:
            target = conn.execute(
                "SELECT * FROM accounts WHERE id = ? OR email = ?",
                (account_id_or_email, account_id_or_email),
            ).fetchone()
            if not target:
                raise ValueError(f"Account '{account_id_or_email}' not found")
            return dict(target)
        finally:
            conn.close()

    @staticmethod
    def _extract_device_profile(account_row: Dict[str, Any]) -> Dict[str, Any]:
        return extract_device_profile(account_row)

    @staticmethod
    def _apply_device_profile_to_storage(
        storage_path: Optional[Path],
        dev_profile: Dict[str, Any],
    ) -> Tuple[Optional[Path], bool]:
        return apply_device_profile_to_storage(storage_path, dev_profile)

    def _inject_credentials_into_vscdb(
        self,
        vscdb_path: Path,
        account_row: Dict[str, Any],
        dev_profile: Dict[str, Any],
        access_token: str,
        refresh_token: Optional[str],
        expiry: int,
        id_token: Optional[str],
    ) -> Tuple[Optional[Path], bool]:
        return inject_credentials_into_vscdb(
            self.proto,
            vscdb_path,
            account_row,
            dev_profile,
            access_token,
            refresh_token,
            expiry,
            id_token,
            connect_fn=sqlite3.connect,
        )

    @staticmethod
    def _mark_cloud_account_active(db_path: Path, account_id: str) -> None:
        now_ts = int(time.time())
        db_conn = sqlite3.connect(str(db_path))
        try:
            db_conn.execute("UPDATE accounts SET is_active = 0")
            db_conn.execute("UPDATE accounts SET is_active = 1, last_used = ? WHERE id = ?", (now_ts, account_id))
            db_conn.execute(
                "INSERT INTO settings (key, value) VALUES ('active_cloud_account.classic', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (json.dumps(account_id),),
            )
            db_conn.commit()
            LOG.info("Updated cloud_accounts.db active state")
        finally:
            db_conn.close()

    @staticmethod
    def _rollback_ide_state(
        vscdb_path: Optional[Path],
        vscdb_backup: Optional[Path],
        vscdb_modified: bool,
        storage_path: Optional[Path],
        storage_backup: Optional[Path],
        storage_modified: bool,
    ) -> None:
        rollback_ide_state(
            vscdb_path,
            vscdb_backup,
            vscdb_modified,
            storage_path,
            storage_backup,
            storage_modified,
        )

    def switch_account(self, account_id_or_email: str, restart_ide: bool = True) -> Dict[str, Any]:
        """Switches the active Antigravity account, applying tokens and device profiles."""
        db_path = self.get_cloud_db_path()
        if not db_path.exists():
            raise FileNotFoundError(f"Accounts DB not found at {db_path}")

        account_row = self._load_account_row(db_path, account_id_or_email)
        email = account_row["email"]
        account_id = account_row["id"]
        vscdb_path, storage_path = self.get_ide_state_paths()
        if vscdb_path is None or not vscdb_path.is_file():
            raise FileNotFoundError("Antigravity IDE state database (state.vscdb) not found")
        LOG.info("Switching Antigravity account to %s (%s)...", email, account_id)

        token_obj = self.refresh_token_if_needed(account_row)
        access_token = token_obj.get("access_token")
        refresh_token = token_obj.get("refresh_token")
        expiry = int(_coerce_expiry_timestamp(token_obj.get("expiry_timestamp"), time.time() + 3600))
        id_token = token_obj.get("id_token")
        if not access_token or not isinstance(access_token, str):
            raise ValueError(f"Refreshed OAuth payload missing valid access_token for {account_row.get('email')}")

        was_running = self.is_ide_running()
        if was_running:
            self.kill_ide()

        dev_profile = self._extract_device_profile(account_row)
        storage_backup, storage_modified = self._apply_device_profile_to_storage(storage_path, dev_profile)
        vscdb_backup: Optional[Path] = None
        vscdb_modified = False

        try:
            vscdb_backup, vscdb_modified = self._inject_credentials_into_vscdb(
                vscdb_path, account_row, dev_profile, access_token, refresh_token, expiry, id_token,
            )
            self._mark_cloud_account_active(db_path, account_id)
        except Exception:
            self._rollback_ide_state(
                vscdb_path, vscdb_backup, vscdb_modified,
                storage_path, storage_backup, storage_modified,
            )
            raise

        restarted = False
        launch_error = None
        if restart_ide and was_running:
            try:
                restarted = bool(self.launch_ide())
            except Exception as e:
                launch_error = str(e)
                LOG.error("Account switched, but failed to relaunch Antigravity IDE: %s", e)

        result = {
            "success": True,
            "account_id": account_id,
            "email": email,
            "name": account_row.get("name") or email.split("@")[0],
            "restarted_ide": restarted,
        }
        if launch_error:
            result["launch_error"] = launch_error
        return result

    def export_accounts(self, dest_path: Optional[Path] = None) -> Dict[str, Any]:
        """Exports all accounts with decrypted tokens into portable JSON."""
        db_path = self.get_cloud_db_path()
        if not db_path.exists():
            raise FileNotFoundError(f"Accounts DB not found at {db_path}")

        master_key_hex = self.crypto.get_master_key().hex()
        conn = sqlite3.connect(str(db_path))
        conn.row_factory = sqlite3.Row
        accounts_export = []
        try:
            for r in conn.execute("SELECT * FROM accounts").fetchall():
                row_dict = dict(r)
                email_label = row_dict.get("email") or row_dict.get("id")
                row_dict["token_decrypted"] = self._decrypt_optional_json(
                    row_dict.get("token_json"), f"export token {email_label}"
                )
                row_dict["quota_decrypted"] = self._decrypt_optional_json(
                    row_dict.get("quota_json"), f"export quota {email_label}"
                )
                accounts_export.append(row_dict)
        finally:
            conn.close()

        bundle = {
            "version": 1,
            "exported_at": int(time.time()),
            "master_key_hex": master_key_hex,
            "accounts": accounts_export,
        }
        if dest_path:
            write_private_json(dest_path, bundle)
            LOG.info("Exported %d accounts to %s", len(accounts_export), dest_path)
        return bundle

    @staticmethod
    def _ensure_cloud_tables(conn: sqlite3.Connection) -> None:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS accounts (
                id TEXT PRIMARY KEY, provider TEXT NOT NULL, email TEXT NOT NULL,
                name TEXT, avatar_url TEXT, token_json TEXT, quota_json TEXT,
                device_profile_json TEXT, device_history_json TEXT,
                created_at INTEGER NOT NULL, last_used INTEGER, status TEXT NOT NULL,
                status_reason TEXT, is_active INTEGER DEFAULT 0, proxy_url TEXT
            )
        """)
        conn.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")

    def _reencrypt_existing_linux_accounts(
        self,
        conn: sqlite3.Connection,
        accounts: List[Dict[str, Any]],
        target_crypto: AntigravityCrypto,
    ) -> None:
        imported_ids = {a["id"] for a in accounts if "id" in a}
        for row_id, ex_tok, ex_quota in conn.execute("SELECT id, token_json, quota_json FROM accounts").fetchall():
            if row_id in imported_ids:
                continue
            new_tok, new_quota = ex_tok, ex_quota
            for attr_val, is_quota in ((ex_tok, False), (ex_quota, True)):
                decrypted = self._decrypt_optional_json(attr_val, f"re-encrypt row {row_id}")
                if decrypted is not None:
                    reencrypted = target_crypto.encrypt_payload(decrypted)
                    if is_quota:
                        new_quota = reencrypted
                    else:
                        new_tok = reencrypted
            if new_tok != ex_tok or new_quota != ex_quota:
                conn.execute(
                    "UPDATE accounts SET token_json = ?, quota_json = ? WHERE id = ?",
                    (new_tok, new_quota, row_id),
                )

    @staticmethod
    def _resolve_imported_account_payloads(
        account: Dict[str, Any],
        source_crypto: AntigravityCrypto,
        target_crypto: AntigravityCrypto,
    ) -> Tuple[Any, Any]:
        token_json = account.get("token_json")
        quota_json = account.get("quota_json")
        for field, raw in (("token", token_json), ("quota", quota_json)):
            decrypted = account.get(f"{field}_decrypted")
            if decrypted is None and raw and sys.platform == "win32":
                decrypted = source_crypto.decrypt_payload(raw)
                if decrypted is None:
                    raise ValueError(f"Cannot decrypt imported {field} for account {account.get('id')}")
            if decrypted is not None:
                encrypted = target_crypto.encrypt_payload(decrypted)
                if field == "token":
                    token_json = encrypted
                else:
                    quota_json = encrypted
        return token_json, quota_json

    @staticmethod
    def _upsert_account_row(
        conn: sqlite3.Connection,
        account: Dict[str, Any],
        token_json: Any,
        quota_json: Any,
        is_active_flag: int,
    ) -> None:
        conn.execute("""
            INSERT INTO accounts (
                id, provider, email, name, avatar_url, token_json, quota_json,
                device_profile_json, device_history_json, created_at, last_used,
                status, status_reason, is_active, proxy_url
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                email = excluded.email, token_json = excluded.token_json,
                quota_json = excluded.quota_json, name = excluded.name,
                device_profile_json = excluded.device_profile_json, status = excluded.status,
                last_used = excluded.last_used, is_active = excluded.is_active
        """, (
            account["id"], account.get("provider", "google"), account["email"], account.get("name"),
            account.get("avatar_url"), token_json, quota_json, account.get("device_profile_json"),
            account.get("device_history_json"), account.get("created_at", int(time.time())),
            account.get("last_used"), account.get("status", "active"), account.get("status_reason"),
            is_active_flag, account.get("proxy_url"),
        ))

    @staticmethod
    def _commit_import_with_master_key_rollback(conn: sqlite3.Connection, master_key_hex: Optional[str]) -> bool:
        p_key = Path.home() / ".antigravity-agent" / "master_key.hex"
        wrote_key = False
        had_old_key = False
        old_key_text = ""
        if master_key_hex and sys.platform != "win32":
            if p_key.exists():
                had_old_key = True
                old_key_text = p_key.read_text(encoding="utf-8")
            write_text_atomic(p_key, master_key_hex, mode=0o600)
            wrote_key = True

        try:
            conn.commit()
        except Exception:
            if wrote_key:
                try:
                    if had_old_key:
                        write_text_atomic(p_key, old_key_text, mode=0o600)
                    else:
                        p_key.unlink(missing_ok=True)
                except Exception:
                    LOG.exception("Failed rolling back master_key.hex after DB commit error")
            raise
        return wrote_key

    def import_accounts(self, source_path_or_bundle: Any) -> int:
        """Imports accounts from a portable bundle into cloud_accounts.db."""
        bundle = (
            json.loads(Path(source_path_or_bundle).read_text(encoding="utf-8"))
            if isinstance(source_path_or_bundle, (str, Path))
            else source_path_or_bundle
        )
        accounts = bundle.get("accounts", [])
        if not accounts:
            return 0

        master_key_hex = bundle.get("master_key_hex")
        source_crypto = AntigravityCrypto(master_key_hex) if master_key_hex else self.crypto
        target_crypto = self.crypto if sys.platform == "win32" else source_crypto

        db_path = self.get_cloud_db_path()
        db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(db_path))
        imported_count = 0
        try:
            self._ensure_cloud_tables(conn)
            if master_key_hex and sys.platform != "win32" and target_crypto is not self.crypto:
                self._reencrypt_existing_linux_accounts(conn, accounts, target_crypto)
            if any(bool(a.get("is_active")) for a in accounts):
                conn.execute("UPDATE accounts SET is_active = 0")

            seen_active = False
            for acc in accounts:
                token_json, quota_json = self._resolve_imported_account_payloads(acc, source_crypto, target_crypto)
                is_active_flag = 1 if (acc.get("is_active") and not seen_active) else 0
                if is_active_flag:
                    seen_active = True
                self._upsert_account_row(conn, acc, token_json, quota_json, is_active_flag)
                imported_count += 1

            if self._commit_import_with_master_key_rollback(conn, master_key_hex):
                self.crypto = target_crypto
        finally:
            conn.close()

        LOG.info("Imported %d accounts into %s", imported_count, db_path)
        return imported_count
