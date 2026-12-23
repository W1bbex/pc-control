import hashlib
import io
import itertools
import json
import logging
import tarfile
from pathlib import Path
from unittest.mock import MagicMock, patch
from zipfile import ZipFile

import pytest

from scripts import auto_backup, backup_collectors


def test_backup_omits_private_config_and_keeps_example(tmp_path, monkeypatch):
    backups = tmp_path / "backups"
    monkeypatch.setattr(auto_backup, "BASE_DIR", tmp_path)
    monkeypatch.setattr(auto_backup, "BACKUPS_DIR", backups)
    monkeypatch.setattr(auto_backup, "STATE_FILE", backups / ".backup_state.json")
    monkeypatch.setattr(auto_backup, "setup_logger", lambda _: logging.getLogger(__name__))

    (tmp_path / "config.json").write_text('{"unlock": {"password": "dummy"}}', encoding="utf-8")
    (tmp_path / ".env").write_text("WINDOWS_PASSWORD=dummy", encoding="utf-8")
    (tmp_path / "config.example.json").write_text("{}", encoding="utf-8")
    (tmp_path / "agent.py").write_text("value = 1\n", encoding="utf-8")

    assert auto_backup.run_backup(skip_vds=True) == 0

    archive_path, = backups.glob("pc_control_backup_*.zip")
    with ZipFile(archive_path) as archive:
        assert set(archive.namelist()) == {
            "backup_manifest.json",
            "local/agent.py",
            "local/config.example.json",
        }
        manifest = json.loads(archive.read("backup_manifest.json"))

    assert set(manifest["files"]) == {"local:agent.py", "local:config.example.json"}
    state = json.loads((backups / ".backup_state.json").read_text(encoding="utf-8"))
    assert state == manifest


def test_auto_backup_rejects_tar_exit_2_and_cleans_temp_zip(tmp_path):
    logger = MagicMock()
    bad_proc = MagicMock(returncode=2, stdout=b"corrupt", stderr=b"fatal tar err")
    with patch.object(backup_collectors.subprocess, "run", return_value=bad_proc), \
         patch.object(backup_collectors, "run_ssh_command", return_value=(1, "", "err")):
        res = backup_collectors.collect_vds_code_files(logger)
    assert res == {}

    archive_path = tmp_path / "out.zip"
    with patch.object(auto_backup.zipfile, "ZipFile", side_effect=OSError("disk full")):
        with pytest.raises(OSError):
            auto_backup.create_backup_archive(archive_path, [], {}, {}, tmp_path, logger)
    assert not list(tmp_path.glob("*.tmp.*"))

def test_auto_backup_refuses_partial_backup_on_vds_failure(tmp_path, monkeypatch):
    """Verify auto_backup refuses to overwrite full backup history when VDS files cannot be fetched."""
    from scripts import auto_backup

    backups = tmp_path / "backups"
    logs_dir = tmp_path / "logs"
    local_file = tmp_path / "test.py"
    local_file.write_text("print(1)\n", encoding="utf-8")
    monkeypatch.setattr(auto_backup, "BASE_DIR", tmp_path)
    monkeypatch.setattr(auto_backup, "BACKUPS_DIR", backups)
    monkeypatch.setattr(auto_backup, "STATE_FILE", backups / ".backup_state.json")
    monkeypatch.setattr(auto_backup, "LOGS_DIR", logs_dir)
    monkeypatch.setattr(auto_backup, "LOG_FILE", logs_dir / "auto_backup.log")

    with patch("scripts.auto_backup.collect_vds_code_files", side_effect=RuntimeError("VDS SSH down")), \
         patch("scripts.auto_backup.collect_local_code_files", return_value=[local_file]):
        exit_code = auto_backup.run_backup(force=False, dry_run=False, skip_vds=False, scheduled=False)
        assert exit_code == 1
    assert "vds_bot/telegram_delivery.py" in auto_backup.VDS_MANIFEST_FILES
    assert "core/command_auth.py" in auto_backup.VDS_MANIFEST_FILES
    assert "core/premium_checker.py" in auto_backup.VDS_MANIFEST_FILES


def test_collect_vds_code_files_rejects_partial_vds_fetch(tmp_path, monkeypatch):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, body in (("bot.py", b"print('bot')\n"), ("monitoring.py", b"print('mon')\n")):
            info = tarfile.TarInfo(name=name)
            info.size = len(body)
            tar.addfile(info, io.BytesIO(body))

    partial_proc = MagicMock(returncode=0, stdout=buf.getvalue(), stderr=b"")
    logger = logging.getLogger(__name__)
    with patch.object(backup_collectors.subprocess, "run", return_value=partial_proc), \
         patch.object(backup_collectors, "run_ssh_command", return_value=(1, "", "ssh closed")):
        assert backup_collectors.collect_vds_code_files(logger) == {}

    backups = tmp_path / "backups"
    backups.mkdir(parents=True, exist_ok=True)
    state_file = backups / ".backup_state.json"
    prev_state = {"combined_sha256": "prev", "files": {"vds:bot.py": {"size": 1, "sha256": "prev"}}}
    state_file.write_text(json.dumps(prev_state), encoding="utf-8")

    logs_dir = tmp_path / "logs"
    (tmp_path / "agent.py").write_text("value = 1\n", encoding="utf-8")
    monkeypatch.setattr(auto_backup, "BASE_DIR", tmp_path)
    monkeypatch.setattr(auto_backup, "BACKUPS_DIR", backups)
    monkeypatch.setattr(auto_backup, "STATE_FILE", state_file)
    monkeypatch.setattr(auto_backup, "LOGS_DIR", logs_dir)
    monkeypatch.setattr(auto_backup, "LOG_FILE", logs_dir / "auto_backup.log")
    monkeypatch.setattr(auto_backup, "setup_logger", lambda _scheduled=False: logger)

    with patch.object(auto_backup, "collect_vds_code_files", return_value={"bot.py": b"partial"}):
        assert auto_backup.run_backup(force=False, skip_vds=False) == 1
        assert json.loads(state_file.read_text(encoding="utf-8")) == prev_state

        assert auto_backup.run_backup(force=True, skip_vds=False) == 0
        assert json.loads(state_file.read_text(encoding="utf-8")) == prev_state


def test_local_backup_manifest_matches_zip_bytes_even_if_file_mutates(tmp_path, monkeypatch):
    backups = tmp_path / "backups"
    logs_dir = tmp_path / "logs"
    agent_file = tmp_path / "agent.py"
    agent_file.write_bytes(b"version_1\n")
    (tmp_path / "config.example.json").write_bytes(b"{}\n")

    monkeypatch.setattr(auto_backup, "BASE_DIR", tmp_path)
    monkeypatch.setattr(auto_backup, "BACKUPS_DIR", backups)
    monkeypatch.setattr(auto_backup, "STATE_FILE", backups / ".backup_state.json")
    monkeypatch.setattr(auto_backup, "LOGS_DIR", logs_dir)
    monkeypatch.setattr(auto_backup, "LOG_FILE", logs_dir / "auto_backup.log")
    monkeypatch.setattr(auto_backup, "setup_logger", lambda _scheduled=False: logging.getLogger(__name__))

    orig_compare = auto_backup.compare_manifests

    def mutate_before_archive(current, previous):
        agent_file.write_bytes(b"mutated_version_2_diff_len\n")
        return orig_compare(current, previous)

    monkeypatch.setattr(auto_backup, "compare_manifests", mutate_before_archive)
    assert auto_backup.run_backup(skip_vds=True) == 0

    archive_path, = backups.glob("pc_control_backup_*.zip")
    with ZipFile(archive_path) as archive:
        manifest = json.loads(archive.read("backup_manifest.json"))
        assert archive.read("local/agent.py") == b"version_1\n"
        for key, meta in manifest["files"].items():
            assert key.startswith("local:")
            rel = key[len("local:"):]
            content = archive.read(f"local/{rel}")
            assert hashlib.sha256(content).hexdigest() == meta["sha256"]
            assert len(content) == meta["size"]


def test_run_backup_aborts_on_unreadable_local_file_and_protects_state_on_force(tmp_path, monkeypatch):
    backups = tmp_path / "backups"
    backups.mkdir(parents=True, exist_ok=True)
    state_file = backups / ".backup_state.json"
    prev_state = {"combined_sha256": "prev", "archive_name": "old.zip", "files": {"local:ok.py": {"size": 1, "sha256": "x"}}}
    state_file.write_text(json.dumps(prev_state), encoding="utf-8")

    (tmp_path / "ok.py").write_text("value = 1\n", encoding="utf-8")
    (tmp_path / "locked.py").write_text("secret = 2\n", encoding="utf-8")

    monkeypatch.setattr(auto_backup, "BASE_DIR", tmp_path)
    monkeypatch.setattr(auto_backup, "BACKUPS_DIR", backups)
    monkeypatch.setattr(auto_backup, "STATE_FILE", state_file)
    monkeypatch.setattr(auto_backup, "setup_logger", lambda _scheduled=False: logging.getLogger(__name__))

    orig_read_bytes = Path.read_bytes

    def fail_on_locked(self):
        if self.name == "locked.py":
            raise PermissionError("Access denied")
        return orig_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", fail_on_locked)

    assert auto_backup.run_backup(force=False, skip_vds=True) == 1
    assert list(backups.glob("pc_control_backup_*.zip")) == []
    assert json.loads(state_file.read_text(encoding="utf-8")) == prev_state

    with patch.object(auto_backup, "rotate_backups") as mock_rotate:
        assert auto_backup.run_backup(force=True, skip_vds=True) == 0

    mock_rotate.assert_not_called()
    assert len(list(backups.glob("pc_control_backup_*.zip"))) == 1
    assert json.loads(state_file.read_text(encoding="utf-8")) == prev_state


def test_run_backup_rebuilds_when_recorded_archive_is_missing_or_corrupt(tmp_path, monkeypatch):
    backups = tmp_path / "backups"
    (tmp_path / "agent.py").write_text("value = 1\n", encoding="utf-8")
    monkeypatch.setattr(auto_backup, "BASE_DIR", tmp_path)
    monkeypatch.setattr(auto_backup, "BACKUPS_DIR", backups)
    monkeypatch.setattr(auto_backup, "STATE_FILE", backups / ".backup_state.json")
    monkeypatch.setattr(auto_backup, "setup_logger", lambda _scheduled=False: logging.getLogger(__name__))

    with patch.object(auto_backup, "create_backup_archive", wraps=auto_backup.create_backup_archive) as mock_create:
        assert auto_backup.run_backup(skip_vds=True) == 0
        assert mock_create.call_count == 1

        state = json.loads((backups / ".backup_state.json").read_text(encoding="utf-8"))
        recorded_arc = backups / state["archive_name"]
        assert recorded_arc.is_file()

        # Healthy archive with unchanged hashes skips rebuild
        assert auto_backup.run_backup(skip_vds=True) == 0
        assert mock_create.call_count == 1

        # Missing archive triggers rebuild even when hashes match
        recorded_arc.unlink()
        assert auto_backup.run_backup(skip_vds=True) == 0
        assert mock_create.call_count == 2
        state_after_missing = json.loads((backups / ".backup_state.json").read_text(encoding="utf-8"))
        rebuilt_arc = backups / state_after_missing["archive_name"]
        with ZipFile(rebuilt_arc) as zf:
            assert zf.testzip() is None

        # Corrupt archive triggers rebuild even when hashes match
        rebuilt_arc.write_bytes(b"corrupted zip bytes")
        assert auto_backup.run_backup(skip_vds=True) == 0
        assert mock_create.call_count == 3
        state_after_corrupt = json.loads((backups / ".backup_state.json").read_text(encoding="utf-8"))
        healed_arc = backups / state_after_corrupt["archive_name"]
        with ZipFile(healed_arc) as zf:
            assert zf.testzip() is None


def test_auto_backup_includes_toml_and_blocks_rotation_on_walk_error(tmp_path, monkeypatch):
    backups = tmp_path / "backups"
    backups.mkdir(parents=True, exist_ok=True)
    state_file = backups / ".backup_state.json"
    prev_state = {"combined_sha256": "prev", "files": {"local:agent.py": {"size": 1, "sha256": "prev"}}}
    state_file.write_text(json.dumps(prev_state), encoding="utf-8")

    (tmp_path / "agent.py").write_text("value = 1\n", encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text("[tool.pytest.ini_options]\ntestpaths = ['tests']\n", encoding="utf-8")
    locked_dir = tmp_path / "locked_sub"
    locked_dir.mkdir()

    monkeypatch.setattr(auto_backup, "BASE_DIR", tmp_path)
    monkeypatch.setattr(auto_backup, "BACKUPS_DIR", backups)
    monkeypatch.setattr(auto_backup, "STATE_FILE", state_file)
    monkeypatch.setattr(auto_backup, "setup_logger", lambda _scheduled=False: logging.getLogger(__name__))

    collected = auto_backup.collect_local_code_files(tmp_path)
    assert (tmp_path / "pyproject.toml") in collected

    real_walk = backup_collectors.os.walk

    def walk_with_perm_error(top, *args, **kwargs):
        onerror = kwargs.get("onerror")
        if callable(onerror):
            onerror(PermissionError(13, "Access is denied", str(locked_dir)))
        yield from real_walk(top, *args, **kwargs)

    with patch.object(backup_collectors.os, "walk", side_effect=walk_with_perm_error), \
         patch.object(auto_backup, "rotate_backups") as mock_rotate:
        assert auto_backup.run_backup(force=False, skip_vds=True) == 1
        mock_rotate.assert_not_called()

        assert auto_backup.run_backup(force=True, skip_vds=True) == 0
        mock_rotate.assert_not_called()
        assert json.loads(state_file.read_text(encoding="utf-8")) == prev_state

    archive_path, = backups.glob("pc_control_backup_*.zip")
    with ZipFile(archive_path) as archive:
        assert "local/pyproject.toml" in archive.namelist()


def test_auto_backup_verifies_member_completeness_and_separates_rotation_pools(tmp_path, monkeypatch):
    backups = tmp_path / "backups"
    backups.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger(__name__)
    monkeypatch.setattr(auto_backup, "BASE_DIR", tmp_path)
    monkeypatch.setattr(auto_backup, "BACKUPS_DIR", backups)
    monkeypatch.setattr(auto_backup, "STATE_FILE", backups / ".backup_state.json")
    monkeypatch.setattr(auto_backup, "setup_logger", lambda _scheduled=False: logger)

    # 1. Incomplete ZIP missing a declared manifest member must fail verify_existing_backup_archive
    (tmp_path / "a.py").write_bytes(b"a = 1\n")
    (tmp_path / "b.py").write_bytes(b"b = 2\n")
    manifest = auto_backup.build_manifest([tmp_path / "a.py", tmp_path / "b.py"], {}, tmp_path)
    manifest["archive_name"] = "pc_control_backup_20260101_000001.zip"
    incomplete_zip = backups / manifest["archive_name"]
    with ZipFile(incomplete_zip, "w") as zf:
        zf.writestr("local/a.py", b"a = 1\n")
        zf.writestr("backup_manifest.json", json.dumps(manifest))
    assert auto_backup.verify_existing_backup_archive(backups, manifest, logger) is False

    # 2. Rotation preserves the full VDS+local backup even when 12 local-only backups exist
    full_vds_map = {fn: f"# {fn}\n".encode() for fn in auto_backup.VDS_MANIFEST_FILES}
    full_zip = backups / "pc_control_backup_20260101_000002.zip"
    full_manifest = auto_backup.build_manifest([tmp_path / "a.py"], full_vds_map, tmp_path)
    with ZipFile(full_zip, "w") as zf:
        zf.writestr("local/a.py", b"a = 1\n")
        for fn, body in full_vds_map.items():
            zf.writestr(f"vds_server_live/{fn}", body)
        zf.writestr("backup_manifest.json", json.dumps(full_manifest))
    for idx in range(12):
        loc_zip = backups / f"pc_control_backup_20260102_0000{idx:02d}.zip"
        loc_manifest = auto_backup.build_manifest([tmp_path / "a.py"], {}, tmp_path)
        with ZipFile(loc_zip, "w") as zf:
            zf.writestr("local/a.py", b"a = 1\n")
            zf.writestr("backup_manifest.json", json.dumps(loc_manifest))
    auto_backup.rotate_backups(backups, logger, keep=10)
    assert full_zip.exists()

    # 3. Non-UTF8 VDS bytes are preserved verbatim without replacement chars and .cmd is included
    (tmp_path / "run.cmd").write_bytes(b"@echo off\r\n")
    assert (tmp_path / "run.cmd") in auto_backup.collect_local_code_files(tmp_path)
    cp1251_bytes = "# Комм\n".encode("cp1251")
    with patch.object(backup_collectors.subprocess, "run", return_value=MagicMock(returncode=1, stdout=b"", stderr=b"no")), \
         patch.object(backup_collectors, "VDS_MANIFEST_FILES", ["vds_bot/bot.py"]), \
         patch.object(backup_collectors, "VDS_OPTIONAL_FILES", []), \
         patch.object(backup_collectors, "run_ssh_command", return_value=(0, cp1251_bytes, "")):
        fetched = backup_collectors.collect_vds_code_files(logger)
        assert fetched["vds_bot/bot.py"] == cp1251_bytes

    # 4. List-shaped state file does not crash run_backup
    (backups / ".backup_state.json").write_text('["bad-shape"]', encoding="utf-8")
    assert auto_backup.run_backup(skip_vds=True) == 0


def test_auto_backup_unique_names_and_gitignore_respect(tmp_path, monkeypatch):
    import subprocess
    from datetime import datetime as real_dt

    backups = tmp_path / "backups"
    logger = logging.getLogger(__name__)
    monkeypatch.setattr(auto_backup, "BASE_DIR", tmp_path)
    monkeypatch.setattr(auto_backup, "BACKUPS_DIR", backups)
    monkeypatch.setattr(auto_backup, "STATE_FILE", backups / ".backup_state.json")
    monkeypatch.setattr(auto_backup, "setup_logger", lambda _scheduled=False: logger)

    class FixedDT:
        @staticmethod
        def now():
            return real_dt(2026, 12, 14, 12, 0, 0)

    monkeypatch.setattr(auto_backup, "datetime", FixedDT)
    (tmp_path / "app.py").write_bytes(b"print(1)\n")
    assert auto_backup.run_backup(skip_vds=True, force=True) == 0
    assert auto_backup.run_backup(skip_vds=True, force=True) == 0
    assert len(list(backups.glob("pc_control_backup_*.zip"))) == 2

    # Verify gitignore filtering when .git exists
    if subprocess.run(["git", "--version"], capture_output=True).returncode == 0:
        repo = tmp_path / "gitrepo"
        repo.mkdir()
        subprocess.run(["git", "-C", str(repo), "init"], capture_output=True, check=True)
        (repo / ".gitignore").write_text("private_local.json\n", encoding="utf-8")
        (repo / "private_local.json").write_text('{"token":"secret"}', encoding="utf-8")
        (repo / "pub.py").write_text("x=1\n", encoding="utf-8")
        names = {p.name for p in auto_backup.collect_local_code_files(repo)}
        assert "pub.py" in names
        assert "private_local.json" not in names


def test_rotation_ignores_corrupt_and_partial_vds_archives(tmp_path, monkeypatch):
    backups = tmp_path / "backups"
    backups.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger(__name__)
    (tmp_path / "a.py").write_bytes(b"a = 1\n")
    monkeypatch.setattr(auto_backup, "BASE_DIR", tmp_path)
    monkeypatch.setattr(auto_backup, "BACKUPS_DIR", backups)
    monkeypatch.setattr(auto_backup, "STATE_FILE", backups / ".backup_state.json")
    monkeypatch.setattr(auto_backup, "setup_logger", lambda _scheduled=False: logger)

    # Create 1 valid full backup and 2 valid local backups
    full_vds_map = {fn: f"# {fn}\n".encode() for fn in auto_backup.VDS_MANIFEST_FILES}
    valid_full = backups / "pc_control_backup_20260101_000001.zip"
    full_manifest = auto_backup.build_manifest([tmp_path / "a.py"], full_vds_map, tmp_path)
    with ZipFile(valid_full, "w") as zf:
        zf.writestr("local/a.py", b"a = 1\n")
        for fn, body in full_vds_map.items():
            zf.writestr(f"vds_server_live/{fn}", body)
        zf.writestr("backup_manifest.json", json.dumps(full_manifest))

    valid_local = backups / "pc_control_backup_20260101_000002.zip"
    loc_manifest = auto_backup.build_manifest([tmp_path / "a.py"], {}, tmp_path)
    with ZipFile(valid_local, "w") as zf:
        zf.writestr("local/a.py", b"a = 1\n")
        zf.writestr("backup_manifest.json", json.dumps(loc_manifest))

    # Add newer partial VDS archive (missing required VDS files) and newer 0-byte/corrupt ZIPs
    partial_vds = backups / "pc_control_backup_20260102_000001.zip"
    partial_manifest = auto_backup.build_manifest([tmp_path / "a.py"], {"vds_bot/bot.py": b"partial"}, tmp_path)
    with ZipFile(partial_vds, "w") as zf:
        zf.writestr("local/a.py", b"a = 1\n")
        zf.writestr("vds_server_live/vds_bot/bot.py", b"partial")
        zf.writestr("backup_manifest.json", json.dumps(partial_manifest))

    empty_zip = backups / "pc_control_backup_20260102_000002.zip"
    empty_zip.write_bytes(b"")
    corrupt_zip = backups / "pc_control_backup_20260102_000003.zip"
    corrupt_zip.write_bytes(b"not-a-zip")

    auto_backup.rotate_backups(backups, logger, keep=1)
    assert valid_full.exists()
    assert valid_local.exists()

    # No 0-byte target .zip exists while create_backup_archive is executing
    seen_targets_during_create = []
    orig_create = auto_backup.create_backup_archive

    def spy_create(archive_path, *args, **kwargs):
        seen_targets_during_create.append(archive_path.exists())
        return orig_create(archive_path, *args, **kwargs)

    monkeypatch.setattr(auto_backup, "create_backup_archive", spy_create)
    assert auto_backup.run_backup(skip_vds=True) == 0
    assert seen_targets_during_create == [False]


def test_git_index_failure_refuses_unfiltered_walk_and_malformed_manifest_shapes(tmp_path, monkeypatch):
    import subprocess

    backups = tmp_path / "backups"
    backups.mkdir(parents=True, exist_ok=True)
    state_file = backups / ".backup_state.json"
    logger = logging.getLogger(__name__)
    monkeypatch.setattr(auto_backup, "BASE_DIR", tmp_path)
    monkeypatch.setattr(auto_backup, "BACKUPS_DIR", backups)
    monkeypatch.setattr(auto_backup, "STATE_FILE", state_file)
    monkeypatch.setattr(auto_backup, "setup_logger", lambda _scheduled=False: logger)

    (tmp_path / ".git").mkdir()
    (tmp_path / ".gitignore").write_text("ignored_secret.json\n", encoding="utf-8")
    (tmp_path / "ignored_secret.json").write_text('{"api_key":"secret"}', encoding="utf-8")
    (tmp_path / "app.py").write_text("x = 1\n", encoding="utf-8")

    # Malformed manifest schemas must be safely ignored by compare_manifests and run_backup
    current = auto_backup.build_manifest([tmp_path / "app.py"], {}, tmp_path)
    for bad_prev in (
        {"combined_sha256": "abc", "total_code_bytes": 10, "files": None},
        {"combined_sha256": "abc", "total_code_bytes": 10, "files": {"local:app.py": {"size": 1}}},
        {"combined_sha256": "abc", "total_code_bytes": 10, "files": {"local:app.py": {"sha256": "z", "size": "1"}}},
        {"combined_sha256": "abc", "total_code_bytes": "10", "files": {}},
    ):
        changed, _changes, _delta = auto_backup.compare_manifests(current, bad_prev)
        assert changed is True

    # Git rc=128 in known repo must block backup (force=False) and not scan ignored_secret.json
    bad_git = MagicMock(returncode=128, stdout=b"", stderr=b"fatal: not a git repository")
    with patch.object(subprocess, "run", return_value=bad_git):
        walk_errors = []
        assert auto_backup.collect_local_code_files(tmp_path, walk_errors=walk_errors, logger=logger) == []
        assert walk_errors
        assert auto_backup.run_backup(force=False, skip_vds=True) == 1
        assert list(backups.glob("pc_control_backup_*.zip")) == []

        # Even under force=True, snapshot is incomplete, state is not overwritten, and ignored file stays excluded
        state_file.write_text('{"combined_sha256": "x", "total_code_bytes": "bad", "files": null}', encoding="utf-8")
        assert auto_backup.run_backup(force=True, skip_vds=True) == 0
        arc, = backups.glob("pc_control_backup_*.zip")
        with ZipFile(arc) as zf:
            assert "local/ignored_secret.json" not in zf.namelist()
            arc_manifest = json.loads(zf.read("backup_manifest.json"))
            assert arc_manifest.get("incomplete") is True


def test_full_and_local_modes_deduplicate_independently_across_alternating_runs(tmp_path, monkeypatch):
    backups = tmp_path / "backups"
    logger = logging.getLogger(__name__)
    (tmp_path / "app.py").write_text("x = 1\n", encoding="utf-8")
    monkeypatch.setattr(auto_backup, "BASE_DIR", tmp_path)
    monkeypatch.setattr(auto_backup, "BACKUPS_DIR", backups)
    monkeypatch.setattr(auto_backup, "STATE_FILE", backups / ".backup_state.json")
    monkeypatch.setattr(auto_backup, "setup_logger", lambda _scheduled=False: logger)

    full_vds_map = {fn: f"# {fn}\n".encode() for fn in auto_backup.VDS_MANIFEST_FILES}
    monkeypatch.setattr(auto_backup, "collect_vds_code_files", lambda _logger: full_vds_map)

    with patch.object(auto_backup, "create_backup_archive", wraps=auto_backup.create_backup_archive) as mock_create:
        # 1st full -> creates 1 archive
        assert auto_backup.run_backup(skip_vds=False) == 0
        assert mock_create.call_count == 1
        # 1st local -> creates 1 archive (2 total)
        assert auto_backup.run_backup(skip_vds=True) == 0
        assert mock_create.call_count == 2
        # 2nd full with no code change -> skipped!
        assert auto_backup.run_backup(skip_vds=False) == 0
        assert mock_create.call_count == 2
        # 2nd local with no code change -> skipped!
        assert auto_backup.run_backup(skip_vds=True) == 0
        assert mock_create.call_count == 2


def test_rotate_preserves_last_verified_full_backup_when_newer_hash_mismatches(tmp_path):
    import json
    from zipfile import ZipFile

    source = tmp_path / "source.py"
    source.write_bytes(b"good")
    vds = dict.fromkeys(auto_backup.VDS_MANIFEST_FILES, b"example")
    manifest = auto_backup.build_manifest([source], vds, tmp_path)
    good = tmp_path / "pc_control_backup_20260101_000001.zip"
    bad = tmp_path / "pc_control_backup_20260102_000001.zip"
    for path, content in ((good, b"good"), (bad, b"bad!")):
        with ZipFile(path, "w") as archive:
            archive.writestr("backup_manifest.json", json.dumps(manifest))
            archive.writestr("local/source.py", content)
            for name, body in vds.items():
                archive.writestr(f"vds_server_live/{name}", body)
    with ZipFile(bad) as archive:
        assert archive.testzip() is None

    auto_backup.rotate_backups(tmp_path, logging.getLogger(__name__), keep=1)

    assert good.exists()
    assert bad.exists()


@pytest.mark.parametrize(
    (
        "local_failed",
        "vds_failed",
        "skip_vds",
        "force",
        "dry_run",
        "has_changed",
        "existing_archive_ok",
        "expected",
    ),
    [
        # Local failures without force abort regardless of dry_run / VDS state
        (
            True,
            False,
            True,
            False,
            False,
            True,
            True,
            auto_backup.BackupDecision("abort", 1, "local_fetch_failed", True, False),
        ),
        (
            True,
            True,
            False,
            False,
            True,
            False,
            True,
            auto_backup.BackupDecision("abort", 1, "local_fetch_failed", True, False),
        ),
        # VDS failures abort only when skip_vds=False and force=False
        (
            False,
            True,
            False,
            False,
            False,
            True,
            True,
            auto_backup.BackupDecision("abort", 1, "vds_fetch_failed", True, False),
        ),
        # skip_vds=True ignores vds_failed
        (
            False,
            True,
            True,
            False,
            False,
            True,
            False,
            auto_backup.BackupDecision("write_complete", 0, "changes_detected", False, True),
        ),
        # Unchanged + verified skips (including when dry_run=True)
        (
            False,
            False,
            False,
            False,
            False,
            False,
            True,
            auto_backup.BackupDecision("skip", 0, "unchanged_verified", False, False),
        ),
        (
            False,
            False,
            True,
            False,
            True,
            False,
            True,
            auto_backup.BackupDecision("skip", 0, "unchanged_verified", False, False),
        ),
        # Unchanged + missing/corrupt archive rebuilds or runs dry-run
        (
            False,
            False,
            True,
            False,
            False,
            False,
            False,
            auto_backup.BackupDecision("write_complete", 0, "rebuild_missing_or_corrupt", False, True),
        ),
        (
            False,
            False,
            True,
            False,
            True,
            False,
            False,
            auto_backup.BackupDecision("dry_run", 0, "dry_run", False, False),
        ),
        # Dry-run on change, force, and forced-incomplete
        (
            False,
            False,
            False,
            False,
            True,
            True,
            True,
            auto_backup.BackupDecision("dry_run", 0, "dry_run", False, False),
        ),
        (
            False,
            False,
            True,
            True,
            True,
            False,
            True,
            auto_backup.BackupDecision("dry_run", 0, "dry_run", False, False),
        ),
        (
            True,
            False,
            True,
            True,
            True,
            False,
            True,
            auto_backup.BackupDecision("dry_run", 0, "dry_run", True, False),
        ),
        # Forced partial writes (never update state or rotate)
        (
            True,
            False,
            True,
            True,
            False,
            True,
            False,
            auto_backup.BackupDecision("write_partial", 0, "forced_incomplete", True, False),
        ),
        (
            False,
            True,
            False,
            True,
            False,
            False,
            True,
            auto_backup.BackupDecision("write_partial", 0, "forced_incomplete", True, False),
        ),
        # Complete forced write when unchanged & healthy
        (
            False,
            False,
            False,
            True,
            False,
            False,
            True,
            auto_backup.BackupDecision("write_complete", 0, "forced", False, True),
        ),
    ],
)
def test_decide_backup_action_matrix(
    local_failed,
    vds_failed,
    skip_vds,
    force,
    dry_run,
    has_changed,
    existing_archive_ok,
    expected,
):
    assert not hasattr(auto_backup, "_is_full_backup_archive")
    actual = auto_backup._decide_backup_action(
        local_failed=local_failed,
        vds_failed=vds_failed,
        skip_vds=skip_vds,
        force=force,
        dry_run=dry_run,
        has_changed=has_changed,
        existing_archive_ok=existing_archive_ok,
    )
    assert actual == expected


def test_decide_backup_action_exhaustive_invariants():
    for local_failed, vds_failed, skip_vds, force, dry_run, has_changed, existing_archive_ok in itertools.product(
        [False, True], repeat=7
    ):
        decision = auto_backup._decide_backup_action(
            local_failed=local_failed,
            vds_failed=vds_failed,
            skip_vds=skip_vds,
            force=force,
            dry_run=dry_run,
            has_changed=has_changed,
            existing_archive_ok=existing_archive_ok,
        )
        incomplete = local_failed or (vds_failed and not skip_vds)
        should_abort = incomplete and not force
        should_skip = (not should_abort) and (not force) and (not has_changed) and existing_archive_ok
        should_dry_run = (not should_abort) and (not should_skip) and dry_run
        should_write_partial = (not should_abort) and (not should_skip) and (not dry_run) and incomplete
        should_write_complete = (not should_abort) and (not should_skip) and (not dry_run) and (not incomplete)

        assert (decision.action == "abort") is should_abort
        assert decision.exit_code == (1 if should_abort else 0)
        assert decision.update_state_and_rotate is should_write_complete
        assert decision.mark_incomplete is incomplete
        assert (decision.action == "skip") is should_skip
        assert (decision.action == "dry_run") is should_dry_run
        assert (decision.action == "write_partial") is should_write_partial
        assert (decision.action == "write_complete") is should_write_complete


def test_run_backup_dry_run_skips_archive_and_state_creation(tmp_path, monkeypatch):
    backups = tmp_path / "backups"
    (tmp_path / "agent.py").write_text("value = 1\n", encoding="utf-8")
    monkeypatch.setattr(auto_backup, "BASE_DIR", tmp_path)
    monkeypatch.setattr(auto_backup, "BACKUPS_DIR", backups)
    monkeypatch.setattr(auto_backup, "STATE_FILE", backups / ".backup_state.json")
    monkeypatch.setattr(auto_backup, "setup_logger", lambda _scheduled=False: logging.getLogger(__name__))

    assert auto_backup.run_backup(dry_run=True, skip_vds=True) == 0
    assert list(backups.glob("pc_control_backup_*.zip")) == []
    assert not (backups / ".backup_state.json").exists()


def test_collect_vds_code_files_rejects_unexpected_tar_members_and_quotes_ssh_args():
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name in backup_collectors.VDS_MANIFEST_FILES:
            body = b"ok\n"
            info = tarfile.TarInfo(name=f"./{name}")
            info.size = len(body)
            tar.addfile(info, io.BytesIO(body))
        for evil in ("../../etc/passwd", "/etc/shadow", "unexpected/evil.py", "a/../bot.py"):
            body = b"evil\n"
            info = tarfile.TarInfo(name=evil)
            info.size = len(body)
            tar.addfile(info, io.BytesIO(body))

    ok_proc = MagicMock(returncode=0, stdout=buf.getvalue(), stderr=b"")
    logger = MagicMock()
    with patch.object(backup_collectors.subprocess, "run", return_value=ok_proc) as mock_run:
        res = backup_collectors.collect_vds_code_files(logger)

    assert set(res) == set(backup_collectors.VDS_MANIFEST_FILES)
    assert "../../etc/passwd" not in res
    assert "etc/passwd" not in res
    assert "unexpected/evil.py" not in res
    ssh_cmd = mock_run.call_args.args[0][-1]
    assert "-C /opt/pc-control-bot/current" in ssh_cmd or "-C '/opt/pc-control-bot/current'" in ssh_cmd
