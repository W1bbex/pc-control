#!/usr/bin/env python3
"""Antigravity IDE state.vscdb & storage.json credential injection and rollback."""

from __future__ import annotations

import base64
import json
import logging
import shutil
import sqlite3
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

from core.atomic_files import write_json_atomic

LOG = logging.getLogger("pc-control.antigravity.vscdb")


def extract_device_profile(account_row: Dict[str, Any]) -> Dict[str, Any]:
    raw_json = account_row.get("device_profile_json")
    if not raw_json:
        return {}
    try:
        parsed_dev = json.loads(raw_json)
        if isinstance(parsed_dev, dict):
            raw_profile = parsed_dev.get("profile")
            if isinstance(raw_profile, dict):
                return raw_profile
    except (TypeError, ValueError) as exc:
        LOG.debug("Ignoring malformed device_profile_json: %s", exc)
    return {}


def apply_device_profile_to_storage(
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


def inject_credentials_into_vscdb(
    proto: Any,
    vscdb_path: Path,
    account_row: Dict[str, Any],
    dev_profile: Dict[str, Any],
    access_token: str,
    refresh_token: Optional[str],
    expiry: int,
    id_token: Optional[str],
    *,
    connect_fn: Callable[..., sqlite3.Connection] = sqlite3.connect,
) -> Tuple[Optional[Path], bool]:
    if not vscdb_path.exists():
        return None, False

    email = account_row["email"]
    vscdb_backup = vscdb_path.with_suffix(".vscdb.backup")
    src_bk = connect_fn(str(vscdb_path), timeout=5.0)
    try:
        dst_bk = connect_fn(str(vscdb_backup))
        try:
            src_bk.backup(dst_bk)
        finally:
            dst_bk.close()
    finally:
        src_bk.close()

    state_conn = connect_fn(str(vscdb_path), timeout=5.0)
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

        user_status_payload = proto.create_minimal_user_status_payload(email)
        user_status_entry = proto.create_unified_state_entry("userStatusSentinelKey", user_status_payload)
        s_cur.execute(
            "INSERT INTO ItemTable (key, value) VALUES ('antigravityUnifiedStateSync.userStatus', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (user_status_entry,),
        )

        oauth_payload = proto.create_oauth_info(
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
                merged = proto.replace_unified_topic_entry(
                    existing_bytes, "oauthTokenInfoSentinelKey", oauth_payload
                )
                oauth_val = base64.b64encode(merged).decode("ascii")
            except Exception as e:
                LOG.warning("Failed to merge unified oauth state; creating new: %s", e)
                oauth_val = proto.create_unified_state_entry("oauthTokenInfoSentinelKey", oauth_payload)
        else:
            oauth_val = proto.create_unified_state_entry("oauthTokenInfoSentinelKey", oauth_payload)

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


def rollback_ide_state(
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
