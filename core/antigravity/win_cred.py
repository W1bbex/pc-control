from __future__ import annotations

import ctypes
import sys
from ctypes import wintypes
from dataclasses import dataclass
from typing import Any

WINDOWS_CREDENTIAL_TARGET = "gemini:antigravity"
WINDOWS_CREDENTIAL_USERNAME = "antigravity"
WINDOWS_UNIFIED_CREDENTIAL_TARGET = "gemini:antigravity-unified"
WINDOWS_UNIFIED_CREDENTIAL_USERNAME = "antigravity-unified"

CRED_TYPE_GENERIC = 1
CRED_PERSIST_LOCAL_MACHINE = 2
ERROR_NOT_FOUND = 1168
MAX_CREDENTIAL_BYTES = 5120


class FILETIME(ctypes.Structure):
    _fields_ = [
        ("dwLowDateTime", wintypes.DWORD),
        ("dwHighDateTime", wintypes.DWORD),
    ]


class CREDENTIALW(ctypes.Structure):
    _fields_ = [
        ("Flags", wintypes.DWORD),
        ("Type", wintypes.DWORD),
        ("TargetName", wintypes.LPWSTR),
        ("Comment", wintypes.LPWSTR),
        ("LastWritten", FILETIME),
        ("CredentialBlobSize", wintypes.DWORD),
        ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
        ("Persist", wintypes.DWORD),
        ("AttributeCount", wintypes.DWORD),
        ("Attributes", ctypes.c_void_p),
        ("TargetAlias", wintypes.LPWSTR),
        ("UserName", wintypes.LPWSTR),
    ]


PCREDENTIALW = ctypes.POINTER(CREDENTIALW)


@dataclass(frozen=True, slots=True)
class WindowsCredentialSnapshot:
    flags: int
    type: int
    target_name: str
    comment: str | None
    persist: int
    target_alias: str | None
    username: str | None
    blob: bytes


def _get_last_error() -> int:
    fn = getattr(ctypes, "get_last_error", None)
    return int(fn()) if callable(fn) else 0


def _load_advapi() -> Any:
    if sys.platform != "win32":
        raise RuntimeError("Windows Credential Manager is only available on Windows")
    advapi = ctypes.WinDLL("advapi32", use_last_error=True)

    advapi.CredReadW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(PCREDENTIALW),
    ]
    advapi.CredReadW.restype = wintypes.BOOL

    advapi.CredWriteW.argtypes = [PCREDENTIALW, wintypes.DWORD]
    advapi.CredWriteW.restype = wintypes.BOOL

    advapi.CredDeleteW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
    advapi.CredDeleteW.restype = wintypes.BOOL

    advapi.CredFree.argtypes = [ctypes.c_void_p]
    advapi.CredFree.restype = None
    return advapi


def read_windows_credential_snapshot(
    target: str = WINDOWS_CREDENTIAL_TARGET,
) -> WindowsCredentialSnapshot | None:
    """Read raw Windows Credential Manager entry and metadata, or None if absent/non-Windows."""
    if sys.platform != "win32":
        return None
    advapi = _load_advapi()
    cred_ptr = PCREDENTIALW()
    ok = advapi.CredReadW(target, CRED_TYPE_GENERIC, 0, ctypes.byref(cred_ptr))
    if not ok:
        err = _get_last_error()
        if err == ERROR_NOT_FOUND:
            return None
        raise OSError(err, f"CredReadW failed for {target} ({err})")
    if not cred_ptr:
        raise RuntimeError("CredReadW returned a null pointer")
    try:
        cred = cred_ptr.contents
        size = int(cred.CredentialBlobSize)
        if size > MAX_CREDENTIAL_BYTES:
            raise ValueError(f"Windows credential blob exceeds {MAX_CREDENTIAL_BYTES} bytes")
        if size == 0:
            blob = b""
        elif not cred.CredentialBlob:
            raise RuntimeError("Windows credential has no payload allocation")
        else:
            blob = bytes(ctypes.string_at(cred.CredentialBlob, size))
        return WindowsCredentialSnapshot(
            flags=int(cred.Flags),
            type=int(cred.Type),
            target_name=cred.TargetName or target,
            comment=cred.Comment,
            persist=int(cred.Persist),
            target_alias=cred.TargetAlias,
            username=cred.UserName,
            blob=blob,
        )
    finally:
        advapi.CredFree(cred_ptr)


def read_windows_credential(target: str = WINDOWS_CREDENTIAL_TARGET) -> str | None:
    """Read UTF-8 payload from Windows Credential Manager, or None if absent."""
    snap = read_windows_credential_snapshot(target)
    if snap is None:
        return None
    return snap.blob.decode("utf-8")


def read_unified_windows_credential() -> str | None:
    """Read Antigravity 2.0 unified credential payload from Windows Credential Manager."""
    return read_windows_credential(WINDOWS_UNIFIED_CREDENTIAL_TARGET)


def write_unified_windows_credential(payload: str) -> None:
    """Write Antigravity 2.0 unified credential payload to Windows Credential Manager."""
    write_windows_credential(
        payload,
        target=WINDOWS_UNIFIED_CREDENTIAL_TARGET,
        username=WINDOWS_UNIFIED_CREDENTIAL_USERNAME,
    )


def read_active_windows_credential() -> str | None:
    """Read active Windows Vault credential, preferring Antigravity 2.0 unified target."""
    unified = read_unified_windows_credential()
    if unified and unified.strip():
        return unified
    return read_windows_credential(WINDOWS_CREDENTIAL_TARGET)


def _write_raw_credential(
    target: str,
    username: str | None,
    blob: bytes,
    flags: int = 0,
    persist: int = CRED_PERSIST_LOCAL_MACHINE,
    comment: str | None = None,
    target_alias: str | None = None,
) -> None:
    if len(blob) > MAX_CREDENTIAL_BYTES:
        raise ValueError(f"Credential payload exceeds {MAX_CREDENTIAL_BYTES} bytes")
    advapi = _load_advapi()
    blob_buf = (ctypes.c_ubyte * len(blob)).from_buffer_copy(blob) if blob else None
    cred = CREDENTIALW(
        Flags=flags,
        Type=CRED_TYPE_GENERIC,
        TargetName=target,
        Comment=comment,
        LastWritten=FILETIME(0, 0),
        CredentialBlobSize=len(blob),
        CredentialBlob=blob_buf,
        Persist=persist,
        AttributeCount=0,
        Attributes=None,
        TargetAlias=target_alias,
        UserName=username,
    )
    ok = advapi.CredWriteW(ctypes.byref(cred), 0)
    if not ok:
        err = _get_last_error()
        raise OSError(err, f"CredWriteW failed for {target} ({err})")


def write_windows_credential(
    payload: str,
    target: str = WINDOWS_CREDENTIAL_TARGET,
    username: str = WINDOWS_CREDENTIAL_USERNAME,
) -> None:
    """Write payload to Windows Credential Manager and verify exact readback."""
    blob = payload.encode("utf-8")
    _write_raw_credential(
        target=target,
        username=username,
        blob=blob,
        flags=0,
        persist=CRED_PERSIST_LOCAL_MACHINE,
    )
    if read_windows_credential(target) != payload:
        raise RuntimeError("Windows credential write could not be confirmed")


def restore_windows_credential_snapshot(
    snapshot: WindowsCredentialSnapshot | None,
    target: str = WINDOWS_CREDENTIAL_TARGET,
) -> None:
    """Restore a previously captured credential snapshot (or delete if previously absent)."""
    if sys.platform != "win32":
        return
    advapi = _load_advapi()
    if snapshot is None:
        ok = advapi.CredDeleteW(target, CRED_TYPE_GENERIC, 0)
        if not ok:
            err = _get_last_error()
            if err != ERROR_NOT_FOUND:
                raise OSError(err, f"CredDeleteW failed for {target} ({err})")
        if read_windows_credential_snapshot(target) is not None:
            raise RuntimeError("Windows credential deletion rollback could not be confirmed")
        return

    _write_raw_credential(
        target=snapshot.target_name or target,
        username=snapshot.username,
        blob=snapshot.blob,
        flags=snapshot.flags,
        persist=snapshot.persist,
        comment=snapshot.comment,
        target_alias=snapshot.target_alias,
    )
    restored = read_windows_credential_snapshot(target)
    if restored != snapshot:
        raise RuntimeError("Windows credential snapshot rollback could not be confirmed")
