"""Behavioral tests for core.antigravity.win_cred using an in-memory advapi32 fake."""

from __future__ import annotations

import ctypes
from unittest.mock import patch

import pytest

from core.antigravity import win_cred


class _FakeAdvapi:
    """Minimal in-memory mock of Win32 CredReadW/CredWriteW/CredDeleteW/CredFree."""

    def __init__(self) -> None:
        self.store: dict[str, win_cred.WindowsCredentialSnapshot] = {}
        self.last_error = 0
        self.freed = 0
        self.allocated_bufs: list[ctypes.Array] = []
        self.allocated_creds: list[win_cred.CREDENTIALW] = []
        self.read_null_ptr = False
        self.read_null_blob_size: int | None = None
        self.read_override_error: int | None = None
        self.write_override_error: int | None = None
        self.delete_override_error: int | None = None
        self.skip_write_mutation = False
        self.skip_delete_mutation = False

    def CredReadW(self, target: str, _cred_type: int, _flags: int, ptr_out) -> int:
        if self.read_override_error is not None:
            self.last_error = self.read_override_error
            return 0
        snap = self.store.get(target)
        if snap is None:
            self.last_error = win_cred.ERROR_NOT_FOUND
            return 0
        if self.read_null_ptr:
            return 1
        if self.read_null_blob_size is not None:
            cred = win_cred.CREDENTIALW(
                Flags=snap.flags,
                Type=snap.type,
                TargetName=snap.target_name,
                Comment=snap.comment,
                CredentialBlobSize=self.read_null_blob_size,
                CredentialBlob=None,
                Persist=snap.persist,
                TargetAlias=snap.target_alias,
                UserName=snap.username,
            )
        else:
            buf = (ctypes.c_ubyte * len(snap.blob)).from_buffer_copy(snap.blob) if snap.blob else None
            if buf is not None:
                self.allocated_bufs.append(buf)
            cred = win_cred.CREDENTIALW(
                Flags=snap.flags,
                Type=snap.type,
                TargetName=snap.target_name,
                Comment=snap.comment,
                CredentialBlobSize=len(snap.blob),
                CredentialBlob=buf,
                Persist=snap.persist,
                TargetAlias=snap.target_alias,
                UserName=snap.username,
            )
        self.allocated_creds.append(cred)
        ptr_out._obj.contents = cred
        return 1

    def CredWriteW(self, cred_ptr, _flags: int) -> int:
        if self.write_override_error is not None:
            self.last_error = self.write_override_error
            return 0
        if self.skip_write_mutation:
            return 1
        cred = cred_ptr._obj
        size = int(cred.CredentialBlobSize)
        blob = bytes(ctypes.string_at(cred.CredentialBlob, size)) if size > 0 and cred.CredentialBlob else b""
        snap = win_cred.WindowsCredentialSnapshot(
            flags=int(cred.Flags),
            type=int(cred.Type),
            target_name=cred.TargetName,
            comment=cred.Comment,
            persist=int(cred.Persist),
            target_alias=cred.TargetAlias,
            username=cred.UserName,
            blob=blob,
        )
        self.store[snap.target_name] = snap
        return 1

    def CredDeleteW(self, target: str, _cred_type: int, _flags: int) -> int:
        if self.delete_override_error is not None:
            self.last_error = self.delete_override_error
            return 0
        if self.skip_delete_mutation:
            return 1
        if target not in self.store:
            self.last_error = win_cred.ERROR_NOT_FOUND
            return 0
        del self.store[target]
        return 1

    def CredFree(self, _ptr) -> None:
        self.freed += 1


def _install_fake(fake: _FakeAdvapi, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(win_cred.sys, "platform", "win32")
    monkeypatch.setattr(win_cred, "_load_advapi", lambda: fake)
    monkeypatch.setattr(win_cred, "_get_last_error", lambda: fake.last_error)


def test_load_advapi_rejects_non_win32(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(win_cred.sys, "platform", "linux")
    with pytest.raises(RuntimeError, match="only available on Windows"):
        win_cred._load_advapi()


def test_read_and_write_windows_credential_roundtrip(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeAdvapi()
    _install_fake(fake, monkeypatch)

    assert win_cred.read_windows_credential() is None
    assert win_cred.read_active_windows_credential() is None

    win_cred.write_windows_credential('{"legacy":true}')
    assert win_cred.read_active_windows_credential() == '{"legacy":true}'

    win_cred.write_unified_windows_credential('{"unified":true}')
    assert win_cred.read_unified_windows_credential() == '{"unified":true}'
    assert win_cred.read_active_windows_credential() == '{"unified":true}'
    assert fake.freed >= 4


def test_read_snapshot_handles_empty_blob_and_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeAdvapi()
    _install_fake(fake, monkeypatch)

    fake.store["t"] = win_cred.WindowsCredentialSnapshot(
        flags=0,
        type=win_cred.CRED_TYPE_GENERIC,
        target_name="t",
        comment=None,
        persist=win_cred.CRED_PERSIST_LOCAL_MACHINE,
        target_alias=None,
        username="u",
        blob=b"",
    )
    snap = win_cred.read_windows_credential_snapshot("t")
    assert snap is not None and snap.blob == b""
    assert fake.freed == 1

    fake.read_null_blob_size = win_cred.MAX_CREDENTIAL_BYTES + 1
    with pytest.raises(ValueError, match="exceeds"):
        win_cred.read_windows_credential_snapshot("t")

    fake.read_null_blob_size = 16
    with pytest.raises(RuntimeError, match="no payload allocation"):
        win_cred.read_windows_credential_snapshot("t")

    fake.read_null_blob_size = None
    fake.read_null_ptr = True
    with pytest.raises(RuntimeError, match="null pointer"):
        win_cred.read_windows_credential_snapshot("t")

    fake.read_null_ptr = False
    fake.read_override_error = 5
    with pytest.raises(OSError, match="CredReadW failed"):
        win_cred.read_windows_credential_snapshot("t")


def test_write_windows_credential_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeAdvapi()
    _install_fake(fake, monkeypatch)

    with pytest.raises(ValueError, match="exceeds"):
        win_cred.write_windows_credential("x" * (win_cred.MAX_CREDENTIAL_BYTES + 1))

    fake.write_override_error = 87
    with pytest.raises(OSError, match="CredWriteW failed"):
        win_cred.write_windows_credential("ok")

    fake.write_override_error = None
    fake.skip_write_mutation = True
    with pytest.raises(RuntimeError, match="could not be confirmed"):
        win_cred.write_windows_credential("ok")


def test_restore_snapshot_delete_and_rollback(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeAdvapi()
    _install_fake(fake, monkeypatch)

    # Deleting absent entry succeeds silently on ERROR_NOT_FOUND
    win_cred.restore_windows_credential_snapshot(None, target="t")

    # Deleting with unexpected Win32 error raises OSError
    fake.delete_override_error = 5
    with pytest.raises(OSError, match="CredDeleteW failed"):
        win_cred.restore_windows_credential_snapshot(None, target="t")

    fake.delete_override_error = None
    original = win_cred.WindowsCredentialSnapshot(
        flags=1,
        type=win_cred.CRED_TYPE_GENERIC,
        target_name="t",
        comment="orig",
        persist=win_cred.CRED_PERSIST_LOCAL_MACHINE,
        target_alias="alias",
        username="user1",
        blob=b"secret-payload",
    )
    win_cred.restore_windows_credential_snapshot(original, target="t")
    assert fake.store["t"] == original

    # Failed delete verification raises RuntimeError
    fake.skip_delete_mutation = True
    with pytest.raises(RuntimeError, match="deletion rollback"):
        win_cred.restore_windows_credential_snapshot(None, target="t")

    # Failed write verification raises RuntimeError
    fake.store.pop("t", None)
    fake.skip_delete_mutation = False
    fake.skip_write_mutation = True
    with pytest.raises(RuntimeError, match="snapshot rollback"):
        win_cred.restore_windows_credential_snapshot(original, target="t")


def test_non_win32_read_and_restore_noop(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(win_cred.sys, "platform", "linux")
    assert win_cred.read_windows_credential_snapshot() is None
    win_cred.restore_windows_credential_snapshot(None)


def test_load_advapi_configures_ctypes_signatures(monkeypatch: pytest.MonkeyPatch) -> None:
    class _FakeDll:
        def __init__(self) -> None:
            self.CredReadW = type("_Fn", (), {})()
            self.CredWriteW = type("_Fn", (), {})()
            self.CredDeleteW = type("_Fn", (), {})()
            self.CredFree = type("_Fn", (), {})()

    fake_dll = _FakeDll()
    monkeypatch.setattr(win_cred.sys, "platform", "win32")
    with patch.object(win_cred.ctypes, "WinDLL", create=True, return_value=fake_dll):
        loaded = win_cred._load_advapi()
    assert loaded is fake_dll
    assert loaded.CredFree.restype is None
    assert loaded.CredReadW.restype is ctypes.wintypes.BOOL
