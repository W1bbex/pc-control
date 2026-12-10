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
