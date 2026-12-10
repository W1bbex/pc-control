import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
from unittest.mock import Mock

import pytest

from scripts import deploy_vds
from scripts.restore_release import restore_release


def make_release(base):
    release = base / "releases" / "old"
    release.mkdir(parents=True)
    files = {"bot.py": b"old bot", "routers/menu.py": b"old menu"}
    manifest = {"files": {}}
    for name, content in files.items():
        path = release / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        manifest["files"][name] = {"sha256": hashlib.sha256(content).hexdigest()}
        target = base / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"current")
    (release / "release_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    (base / "current_release").write_text("current\n", encoding="utf-8")
    return release


def test_restore_valid_release(tmp_path):
    make_release(tmp_path)
    restore_release(tmp_path, "old")
    assert (tmp_path / "bot.py").read_bytes() == b"old bot"
    assert (tmp_path / "routers/menu.py").read_bytes() == b"old menu"
    assert (tmp_path / "current_release").read_text() == "old\n"
    assert (tmp_path / "previous_release").read_text() == "current\n"

    restore_release(tmp_path, "old")
    assert not (tmp_path / "previous_release").exists()


@pytest.mark.parametrize("problem", ["missing", "corrupt"])
def test_restore_rejects_incomplete_release(tmp_path, problem):
    release = make_release(tmp_path)
    path = release / "routers/menu.py"
    if problem == "missing":
        path.unlink()
    else:
        path.write_bytes(b"corrupt")
    with pytest.raises(ValueError):
        restore_release(tmp_path, "old")
    assert (tmp_path / "bot.py").read_bytes() == b"current"
    assert (tmp_path / "current_release").read_text() == "current\n"


def test_restore_recovers_from_partial_activation(tmp_path, monkeypatch):
    make_release(tmp_path)
    replace = os.replace
    failed = False

    def fail_once(source, destination):
        nonlocal failed
        if str(destination).endswith("menu.py") and not failed:
            failed = True
            raise OSError("activation failed")
        return replace(source, destination)

    monkeypatch.setattr(os, "replace", fail_once)
    with pytest.raises(OSError):
        restore_release(tmp_path, "old")
    assert (tmp_path / "bot.py").read_bytes() == b"current"
    assert (tmp_path / "routers/menu.py").read_bytes() == b"current"
    assert (tmp_path / "current_release").read_text() == "current\n"


@pytest.mark.parametrize("had_current", [True, False])
def test_restore_rolls_back_files_and_current_marker_when_previous_marker_update_fails(
    tmp_path, monkeypatch, had_current,
):
    make_release(tmp_path)
    current = tmp_path / "current_release"
    previous = tmp_path / "previous_release"
    previous.write_text("older\n", encoding="utf-8")
    if not had_current:
        current.unlink()
    replace = os.replace

    def replace_with_failure(source, target):
        if target == previous:
            raise PermissionError("previous marker update failed")
        return replace(source, target)

    if had_current:
        monkeypatch.setattr(os, "replace", replace_with_failure)
    else:
        from pathlib import Path

        unlink = Path.unlink

        def unlink_with_failure(path, *, missing_ok=False):
            if path == previous:
                raise PermissionError("previous marker update failed")
            return unlink(path, missing_ok=missing_ok)

        monkeypatch.setattr(Path, "unlink", unlink_with_failure)

    with pytest.raises(PermissionError, match="previous marker update failed"):
        restore_release(tmp_path, "old")

    assert (tmp_path / "bot.py").read_bytes() == b"current"
    assert (tmp_path / "routers/menu.py").read_bytes() == b"current"
    assert previous.read_text(encoding="utf-8") == "older\n"
    assert current.exists() == had_current
    if had_current:
        assert current.read_text(encoding="utf-8") == "current\n"


def test_manifest_includes_extracted_runtime_dependencies():
    manifest = deploy_vds.compute_manifest()
    assert "core/__init__.py" in manifest["files"]
    assert "core/command_auth.py" in manifest["files"]
    assert "core/premium_checker.py" in manifest["files"]
    assert "vds_bot/__init__.py" in manifest["files"]
    assert "vds_bot/power_transitions.py" in manifest["files"]


def test_staged_package_imports_premium_checker(tmp_path, monkeypatch):
    uploads = []

    def fake_ssh(command, check=True, input_bytes=None):
        if input_bytes:
            uploads.append(input_bytes)
        return Mock(stdout="", returncode=0)

    monkeypatch.setattr(deploy_vds, "run_ssh", fake_ssh)
    deploy_vds.stage_release()
    base_resolved = tmp_path.resolve()
    with tarfile.open(fileobj=io.BytesIO(uploads[0]), mode="r:gz") as archive:
        for member in archive.getmembers():
            if not member.isfile():
                continue
            target = (tmp_path / member.name).resolve()
            assert target.is_relative_to(base_resolved)
            target.parent.mkdir(parents=True, exist_ok=True)
            extracted = archive.extractfile(member)
            assert extracted is not None
            target.write_bytes(extracted.read())
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            (
                "import sys; sys.path.insert(0, sys.argv[1]); "
                "from core.command_auth import sign_command_payload; "
                "from core.premium_checker import PremiumChecker; "
                "import vds_bot.bot; import vds_bot.routers"
            ),
            str(tmp_path),
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
