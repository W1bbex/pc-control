#!/usr/bin/env python3
"""Antigravity Switcher Engine: Safe, cross-platform Antigravity account management.

Supports:
- Windows host and Linux/VDS environments.
- Decrypting/encrypting accounts & tokens from ~/.antigravity-agent/cloud_accounts.db.
- Auto-refreshing OAuth access tokens via Google OAuth.
- Injecting credentials into Antigravity IDE state (state.vscdb & storage.json).
- Auto-switching accounts when quotas are depleted.
- Portable export/import of accounts across machines (Windows -> Linux/VDS).
"""

from __future__ import annotations

import base64
import json
import logging
import math
import os
import shutil
import sqlite3
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from core.antigravity_crypto import AntigravityCrypto, ProtobufHelper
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
from core.atomic_files import write_json_atomic, write_text_atomic
from core.private_files import write_private_json
from core.runtime_config import ensure_env_loaded

LOG = logging.getLogger("pc-control.antigravity")

# Google OAuth Constants
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
DEFAULT_CLIENT_ID = os.getenv("ANTIGRAVITY_CLIENT_ID", "")
DEFAULT_CLIENT_SECRET = os.getenv("ANTIGRAVITY_CLIENT_SECRET", "")


def _resolve_oauth_credentials() -> Tuple[str, str]:
    ensure_env_loaded()
    client_id = DEFAULT_CLIENT_ID or os.getenv("ANTIGRAVITY_CLIENT_ID", "")
    client_secret = DEFAULT_CLIENT_SECRET or os.getenv("ANTIGRAVITY_CLIENT_SECRET", "")
    return client_id, client_secret


def _coerce_expiry_timestamp(raw_val: Any, default: float = 0.0) -> float:
    if raw_val is None or isinstance(raw_val, bool):
        return default
    try:
        val = float(raw_val)
    except (TypeError, ValueError):
        return default
    return val if math.isfinite(val) else default


# =====================================================================
# Main Antigravity Account Switcher Manager
# =====================================================================

class AntigravityAccountManager:
    """High-level management of Antigravity accounts, tokens, quotas, and switching."""

    def __init__(self, crypto: Optional[AntigravityCrypto] = None):
        self.crypto = crypto or AntigravityCrypto()
        self.proto = ProtobufHelper()

    # --- Path Resolvers ---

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
            # Linux / POSIX / VDS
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

        vscdb_path = next((p for p in candidates_vscdb if p.exists()), None)
        storage_path = next((p for p in candidates_storage if p.exists()), None)
        return vscdb_path, storage_path

    # --- Account & Quota Operations ---

    @staticmethod
    def _parse_iso_ts(value: Any) -> Optional[float]:
        return parse_iso_timestamp(value)

    @classmethod
    def _parse_quota_payload(cls, quota_dict: Dict[str, Any]) -> Dict[str, Any]:
        """Parse both nested AntigravityManager quota_json and legacy flat model maps."""
        return parse_quota_payload(quota_dict)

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
            cur = conn.cursor()
            rows = cur.execute(
                "SELECT id, provider, email, name, avatar_url, token_json, quota_json, "
                "device_profile_json, created_at, last_used, status, is_active FROM accounts"
            ).fetchall()

            for r in rows:
                item = dict(r)
                is_active = bool(item.get("is_active"))

                # Decrypt quota
                quota_raw = item.get("quota_json")
                parsed_quota = empty_quota_summary()
                if quota_raw:
                    try:
                        quota_dict = self.crypto.decrypt_payload(quota_raw) or {}
                        parsed_quota = self._parse_quota_payload(quota_dict)
                    except Exception as e:
                        LOG.debug("Could not decrypt quota for %s: %s", item.get("email"), e)

                # Token status
                has_valid_token = False
                token_raw = item.get("token_json")
                if token_raw:
                    try:
                        token_dict = self.crypto.decrypt_payload(token_raw) or {}
                        has_valid_token = bool(token_dict.get("refresh_token") or token_dict.get("access_token"))
                    except Exception:
                        pass

                raw_email = item.get("email") or ""
                accounts.append({
                    "id": item["id"],
                    "email": raw_email,
                    "name": item.get("name") or raw_email.split("@")[0],
                    "is_active": is_active,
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

        # Sort: active first, then by last_used descending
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
        except Exception:
            return None
        if not isinstance(data, dict):
            return None
        visibility = data.get("model_visibility")
        if not isinstance(visibility, dict):
            return None
        enabled = [str(model_id) for model_id, flag in visibility.items() if flag is True]
        return enabled or None

    def find_best_account(self, preferred_model: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """Finds the account with the highest available quota to switch to.

        Useful for auto-switching when current account reaches rate limit.
        """
        visible_models = self.get_visible_models()
        return select_best_account(
            self.list_accounts(),
            preferred_model=preferred_model,
            visible_models=visible_models,
        )

    # --- Token Refresh ---

    def refresh_token_if_needed(self, account_row: Dict[str, Any], force: bool = False) -> Dict[str, Any]:
        """Refreshes the OAuth access token if expired or close to expiry."""
        token_raw = account_row.get("token_json")
        if not token_raw:
            raise ValueError(f"Account {account_row.get('email')} has no token_json")

        token_obj = self.crypto.decrypt_payload(token_raw) or {}
        access_token = token_obj.get("access_token")
        refresh_token = token_obj.get("refresh_token")
        expiry = _coerce_expiry_timestamp(token_obj.get("expiry_timestamp"), 0.0)

        now = int(time.time())
        # If valid for at least 5 more minutes, reuse
        if access_token and not force and expiry > now + 300:
            return token_obj

        if not refresh_token:
            if access_token:
                LOG.warning("No refresh token for %s; returning existing access token", account_row.get("email"))
                return token_obj
            raise ValueError(f"No refresh_token found for {account_row.get('email')}")

        LOG.info("Refreshing Google OAuth access token for %s...", account_row.get("email"))

        client_id, client_secret = _resolve_oauth_credentials()
        payload = urllib.parse.urlencode({
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        }).encode("utf-8")

        req = urllib.request.Request(GOOGLE_TOKEN_URL, data=payload, method="POST")
        req.add_header("Content-Type", "application/x-www-form-urlencoded")

        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                res_data = json.loads(resp.read().decode("utf-8"))
        except Exception as e:
            LOG.error("Failed to refresh token for %s: %s", account_row.get("email"), e)
            if access_token and now < expiry:
                LOG.warning("Reusing valid existing access token despite refresh error")
                return token_obj
            raise

        if not isinstance(res_data, dict):
            raise ValueError(f"Google OAuth refresh response is not a JSON object for {account_row.get('email')}")
        new_access_token = res_data.get("access_token")
        if not new_access_token or not isinstance(new_access_token, str):
            raise ValueError(f"Google OAuth refresh response missing access_token for {account_row.get('email')}")
        raw_expires = res_data.get("expires_in")
        if raw_expires is None or isinstance(raw_expires, bool):
            expires_in = 3600
        else:
            try:
                expires_in = max(0, int(raw_expires))
            except (TypeError, ValueError, OverflowError):
                expires_in = 3600
        token_obj["access_token"] = new_access_token
        token_obj["expiry_timestamp"] = now + expires_in
        if "id_token" in res_data:
            token_obj["id_token"] = res_data["id_token"]

        # Encrypt and save back to cloud_accounts.db
        new_enc = self.crypto.encrypt_payload(token_obj)
        db_path = self.get_cloud_db_path()
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute(
                "UPDATE accounts SET token_json = ? WHERE id = ?",
                (new_enc, account_row["id"]),
            )
            conn.commit()
        finally:
            conn.close()

        LOG.info("Successfully refreshed and saved token for %s", account_row.get("email"))
        return token_obj

    # --- Process Management ---

    IDE_PROCESS_NAMES = IDE_PROCESS_NAMES

    @staticmethod
    def is_ide_running() -> bool:
        """Checks if Antigravity.exe / Antigravity IDE.exe is running."""
        return is_ide_running()

    @staticmethod
    def kill_ide(timeout_sec: float = 8.0) -> None:
        """Gracefully terminates Antigravity.exe / Antigravity IDE.exe processes."""
        kill_ide(timeout_sec=timeout_sec)

    @staticmethod
    def launch_ide() -> bool:
        """Launches Antigravity.exe non-blocking or raises RuntimeError on failure."""
        return launch_ide()

    # --- Switch Execution ---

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
        raw_json = account_row.get("device_profile_json")
        if not raw_json:
            return {}
        try:
            parsed_dev = json.loads(raw_json)
            if isinstance(parsed_dev, dict):
                raw_profile = parsed_dev.get("profile")
                if isinstance(raw_profile, dict):
                    return raw_profile
        except Exception:
            pass
        return {}

    @staticmethod
    def _apply_device_profile_to_storage(
        storage_path: Optional[Path],
        dev_profile: Dict[str, Any],
    ) -> Tuple[Optional[Path], bool]:
        if not (storage_path and storage_path.exists()):
            return None, False

        storage_backup = storage_path.with_suffix(".json.backup")
        shutil.copy2(storage_path, storage_backup)
        try:
            parsed_storage = json.loads(storage_path.read_text(encoding="utf-8"))
            storage_data = parsed_storage if isinstance(parsed_storage, dict) else {}
        except json.JSONDecodeError as err:
            LOG.warning("Corrupt storage.json at %s (%s); resetting to empty dict", storage_path, err)
            storage_data = {}

        if dev_profile.get("machineId"):
            storage_data["telemetry.machineId"] = dev_profile["machineId"]
        if dev_profile.get("macMachineId"):
            storage_data["telemetry.macMachineId"] = dev_profile["macMachineId"]
        if dev_profile.get("devDeviceId"):
            storage_data["telemetry.devDeviceId"] = dev_profile["devDeviceId"]
            storage_data["storage.serviceMachineId"] = dev_profile["devDeviceId"]
        if dev_profile.get("sqmId"):
            storage_data["telemetry.sqmId"] = dev_profile["sqmId"]

        write_json_atomic(storage_path, storage_data, indent=2)
        LOG.info("Updated device fingerprint in %s", storage_path)
        return storage_backup, True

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
        if not vscdb_path.exists():
            return None, False

        email = account_row["email"]
        vscdb_backup = vscdb_path.with_suffix(".vscdb.backup")
        src_bk = sqlite3.connect(str(vscdb_path), timeout=5.0)
        try:
            dst_bk = sqlite3.connect(str(vscdb_backup))
            try:
                src_bk.backup(dst_bk)
            finally:
                dst_bk.close()
        finally:
            src_bk.close()

        state_conn = sqlite3.connect(str(vscdb_path), timeout=5.0)
        try:
            s_cur = state_conn.cursor()
            auth_status = json.dumps({
                "name": account_row.get("name") or email.split("@")[0],
                "email": email,
                "apiKey": access_token,
            })
            s_cur.execute(
                "INSERT INTO ItemTable (key, value) VALUES ('antigravityAuthStatus', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (auth_status,),
            )
            s_cur.execute(
                "INSERT INTO ItemTable (key, value) VALUES ('antigravityOnboarding', 'true') "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
            )
            if dev_profile.get("devDeviceId"):
                s_cur.execute(
                    "INSERT INTO ItemTable (key, value) VALUES ('storage.serviceMachineId', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (dev_profile["devDeviceId"],),
                )

            user_status_payload = self.proto.create_minimal_user_status_payload(email)
            user_status_entry = self.proto.create_unified_state_entry("userStatusSentinelKey", user_status_payload)
            s_cur.execute(
                "INSERT INTO ItemTable (key, value) VALUES ('antigravityUnifiedStateSync.userStatus', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (user_status_entry,),
            )

            oauth_payload = self.proto.create_oauth_info(
                access_token=access_token,
                refresh_token=refresh_token,
                expiry_timestamp=expiry,
                is_gcp_tos=False,
                id_token=id_token,
                email=email,
            )
            existing_oauth_row = s_cur.execute(
                "SELECT value FROM ItemTable WHERE key = 'antigravityUnifiedStateSync.oauthToken'"
            ).fetchone()
            if existing_oauth_row and existing_oauth_row[0]:
                try:
                    existing_bytes = base64.b64decode(existing_oauth_row[0])
                    merged = self.proto.replace_unified_topic_entry(
                        existing_bytes, "oauthTokenInfoSentinelKey", oauth_payload
                    )
                    oauth_val = base64.b64encode(merged).decode("ascii")
                except Exception as e:
                    LOG.warning("Failed to merge unified oauth state; creating new: %s", e)
                    oauth_val = self.proto.create_unified_state_entry("oauthTokenInfoSentinelKey", oauth_payload)
            else:
                oauth_val = self.proto.create_unified_state_entry("oauthTokenInfoSentinelKey", oauth_payload)

            s_cur.execute(
                "INSERT INTO ItemTable (key, value) VALUES ('antigravityUnifiedStateSync.oauthToken', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (oauth_val,),
            )
            s_cur.execute("DELETE FROM ItemTable WHERE key = 'jetskiStateSync.agentManagerInitState'")
            state_conn.commit()
            LOG.info("Successfully injected OAuth tokens and auth status into state.vscdb")
            return vscdb_backup, True
        finally:
            state_conn.close()

    @staticmethod
    def _mark_cloud_account_active(db_path: Path, account_id: str) -> None:
        now_ts = int(time.time())
        db_conn = sqlite3.connect(str(db_path))
        try:
            db_conn.execute("UPDATE accounts SET is_active = 0")
            db_conn.execute(
                "UPDATE accounts SET is_active = 1, last_used = ? WHERE id = ?",
                (now_ts, account_id),
            )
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
        if vscdb_modified and vscdb_backup and vscdb_backup.exists() and vscdb_path:
            try:
                for sidecar in (Path(f"{vscdb_path}-wal"), Path(f"{vscdb_path}-shm")):
                    sidecar.unlink(missing_ok=True)
                shutil.copy2(vscdb_backup, vscdb_path)
            except Exception:
                LOG.exception("Failed restoring state.vscdb backup during rollback")
        if storage_modified and storage_backup and storage_backup.exists() and storage_path:
            try:
                shutil.copy2(storage_backup, storage_path)
            except Exception:
                LOG.exception("Failed restoring storage.json backup during rollback")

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

    # --- Portability & Export/Import ---

    def export_accounts(self, dest_path: Optional[Path] = None) -> Dict[str, Any]:
        """Exports all accounts with decrypted tokens into portable JSON.

        Allows transferring all 5 accounts to Linux/VDS or creating offline backup.
        """
        db_path = self.get_cloud_db_path()
        if not db_path.exists():
            raise FileNotFoundError(f"Accounts DB not found at {db_path}")

        master_key_hex = self.crypto.get_master_key().hex()
        conn = sqlite3.connect(str(db_path))
        conn.row_factory = sqlite3.Row
        accounts_export = []
        try:
            rows = conn.execute("SELECT * FROM accounts").fetchall()
            for r in rows:
                row_dict = dict(r)
                # Decrypt token
                token_obj = None
                if row_dict.get("token_json"):
                    try:
                        token_obj = self.crypto.decrypt_payload(row_dict["token_json"])
                    except Exception:
                        pass
                quota_obj = None
                if row_dict.get("quota_json"):
                    try:
                        quota_obj = self.crypto.decrypt_payload(row_dict["quota_json"])
                    except Exception:
                        pass

                row_dict["token_decrypted"] = token_obj
                row_dict["quota_decrypted"] = quota_obj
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
        conn.execute("""
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
        """)

    def _reencrypt_existing_linux_accounts(
        self,
        conn: sqlite3.Connection,
        accounts: List[Dict[str, Any]],
        target_crypto: AntigravityCrypto,
    ) -> None:
        imported_ids = {a["id"] for a in accounts if "id" in a}
        existing_rows = conn.execute("SELECT id, token_json, quota_json FROM accounts").fetchall()
        for row_id, ex_tok, ex_quota in existing_rows:
            if row_id in imported_ids:
                continue
            new_tok = ex_tok
            new_quota = ex_quota
            for attr_val, is_quota in ((ex_tok, False), (ex_quota, True)):
                if not attr_val:
                    continue
                try:
                    decrypted = self.crypto.decrypt_payload(attr_val)
                    if decrypted is not None:
                        reencrypted = target_crypto.encrypt_payload(decrypted)
                        if is_quota:
                            new_quota = reencrypted
                        else:
                            new_tok = reencrypted
                except Exception:
                    pass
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
                email = excluded.email,
                token_json = excluded.token_json,
                quota_json = excluded.quota_json,
                name = excluded.name,
                device_profile_json = excluded.device_profile_json,
                status = excluded.status,
                last_used = excluded.last_used,
                is_active = excluded.is_active
        """, (
            account["id"], account.get("provider", "google"), account["email"], account.get("name"),
            account.get("avatar_url"), token_json, quota_json, account.get("device_profile_json"),
            account.get("device_history_json"), account.get("created_at", int(time.time())),
            account.get("last_used"), account.get("status", "active"), account.get("status_reason"),
            is_active_flag, account.get("proxy_url")
        ))

    @staticmethod
    def _commit_import_with_master_key_rollback(
        conn: sqlite3.Connection,
        master_key_hex: Optional[str],
    ) -> bool:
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
        if isinstance(source_path_or_bundle, (str, Path)):
            bundle = json.loads(Path(source_path_or_bundle).read_text(encoding="utf-8"))
        else:
            bundle = source_path_or_bundle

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
                token_json, quota_json = self._resolve_imported_account_payloads(
                    acc, source_crypto, target_crypto,
                )
                is_active_flag = 1 if (acc.get("is_active") and not seen_active) else 0
                if is_active_flag:
                    seen_active = True

                self._upsert_account_row(conn, acc, token_json, quota_json, is_active_flag)
                imported_count += 1

            wrote_key = self._commit_import_with_master_key_rollback(conn, master_key_hex)
            if wrote_key:
                self.crypto = target_crypto
        finally:
            conn.close()

        LOG.info("Imported %d accounts into %s", imported_count, db_path)
        return imported_count
