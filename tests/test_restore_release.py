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


def _require_symlinks(tmp_path):
    target = tmp_path / ".symlink_probe_target"
    probe_a = tmp_path / ".symlink_probe_a"
    probe_b = tmp_path / ".symlink_probe_b"
    target.mkdir(exist_ok=True)
    try:
        probe_a.symlink_to(target.name)
        probe_b.symlink_to(target.name)
        os.replace(probe_b, probe_a)
    except OSError:
        pytest.skip("Atomic POSIX symlink replacement unavailable on host")
    finally:
        probe_a.unlink(missing_ok=True)
        probe_b.unlink(missing_ok=True)
        try:
            target.rmdir()
        except OSError:
            pass


def make_release(base, name="old", files=None):
    release = base / "releases" / name
    release.mkdir(parents=True, exist_ok=True)
    file_map = files if files is not None else {"bot.py": b"old bot", "routers/menu.py": b"old menu"}
    manifest = {"files": {}}
    for rel_name, content in file_map.items():
        path = release / rel_name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        manifest["files"][rel_name] = {"sha256": hashlib.sha256(content).hexdigest()}
    (release / "release_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return release


def test_restore_valid_release(tmp_path):
    _require_symlinks(tmp_path)
    make_release(tmp_path, "current", {"bot.py": b"current", "routers/menu.py": b"current"})
    make_release(tmp_path, "old", {"bot.py": b"old bot", "routers/menu.py": b"old menu"})
    (tmp_path / "current").symlink_to("releases/current")
    (tmp_path / "current_release").write_text("current\n", encoding="utf-8")

    restore_release(tmp_path, "old")
    assert (tmp_path / "current").is_symlink()
    assert os.readlink(tmp_path / "current") == "releases/old"
    assert (tmp_path / "current" / "bot.py").read_bytes() == b"old bot"
    assert (tmp_path / "current" / "routers/menu.py").read_bytes() == b"old menu"
    assert (tmp_path / "current_release").read_text(encoding="utf-8") == "old\n"
    assert (tmp_path / "previous_release").read_text(encoding="utf-8") == "current\n"

    restore_release(tmp_path, "old")
    assert not (tmp_path / "previous_release").exists()


@pytest.mark.parametrize("problem", ["missing", "corrupt"])
def test_restore_rejects_incomplete_release(tmp_path, problem):
    release = make_release(tmp_path, "old")
    (tmp_path / "current_release").write_text("current\n", encoding="utf-8")
    path = release / "routers/menu.py"
    if problem == "missing":
        path.unlink()
    else:
        path.write_bytes(b"corrupt")
    with pytest.raises(ValueError):
        restore_release(tmp_path, "old")
    assert (tmp_path / "current_release").read_text(encoding="utf-8") == "current\n"
    assert not (tmp_path / "current").exists()


@pytest.mark.parametrize("had_current", [True, False])
def test_restore_rolls_back_symlink_and_current_marker_when_previous_marker_update_fails(
    tmp_path, monkeypatch, had_current,
):
    _require_symlinks(tmp_path)
    make_release(tmp_path, "current", {"bot.py": b"current"})
    make_release(tmp_path, "old", {"bot.py": b"old bot"})
    current_link = tmp_path / "current"
    if had_current:
        current_link.symlink_to("releases/current")
    current = tmp_path / "current_release"
    previous = tmp_path / "previous_release"
    current.write_text("current\n", encoding="utf-8")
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

    assert current_link.is_symlink() == had_current
    if had_current:
        assert os.readlink(current_link) == "releases/current"
    assert previous.read_text(encoding="utf-8") == "older\n"
    assert current.exists() == had_current
    if had_current:
        assert current.read_text(encoding="utf-8") == "current\n"


def test_restore_rejects_non_symlink_current_directory(tmp_path):
    make_release(tmp_path, "old")
    (tmp_path / "current").mkdir()
    with pytest.raises(ValueError, match="Expected 'current' to be a symlink"):
        restore_release(tmp_path, "old")


def test_restore_atomic_symlink_protocol_cross_platform(tmp_path, monkeypatch):
    from pathlib import Path

    make_release(tmp_path, "old", {"bot.py": b"old bot"})
    (tmp_path / "current_release").write_text("current\n", encoding="utf-8")
    (tmp_path / "previous_release").write_text("older\n", encoding="utf-8")

    symlink_state = {str(tmp_path / "current"): "releases/current"}
    tmp_targets = {}
    events = []

    orig_exists = Path.exists
    orig_is_symlink = Path.is_symlink
    orig_replace = os.replace

    monkeypatch.setattr(
        Path,
        "exists",
        lambda self: True if str(self) in symlink_state else orig_exists(self),
    )
    monkeypatch.setattr(
        Path,
        "is_symlink",
        lambda self: True if str(self) in symlink_state else orig_is_symlink(self),
    )
    monkeypatch.setattr(
        os,
        "readlink",
        lambda path: symlink_state[str(path)],
    )

    def fake_symlink(target, link_path):
        events.append(("symlink", str(target)))
        tmp_targets[str(link_path)] = str(target)

    def fake_replace(src, dst):
        if str(dst) == str(tmp_path / "current"):
            events.append(("swap_current", tmp_targets.pop(str(src))))
            symlink_state[str(dst)] = events[-1][1]
            return
        if str(dst) == str(tmp_path / "previous_release"):
            raise PermissionError("simulated marker error")
        return orig_replace(src, dst)

    monkeypatch.setattr(os, "symlink", fake_symlink)
    monkeypatch.setattr(os, "replace", fake_replace)

    with pytest.raises(PermissionError, match="simulated marker error"):
        restore_release(tmp_path, "old")

    assert events == [
        ("symlink", "releases/old"),
        ("swap_current", "releases/old"),
        ("symlink", "releases/current"),
        ("swap_current", "releases/current"),
    ]
    assert symlink_state[str(tmp_path / "current")] == "releases/current"
    assert (tmp_path / "current_release").read_text(encoding="utf-8") == "current\n"
    assert (tmp_path / "previous_release").read_text(encoding="utf-8") == "older\n"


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
