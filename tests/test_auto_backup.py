import json
import logging
from unittest.mock import MagicMock, patch
from zipfile import ZipFile

import pytest

from scripts import auto_backup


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
    from scripts import auto_backup

    logger = MagicMock()
    bad_proc = MagicMock(returncode=2, stdout=b"corrupt", stderr=b"fatal tar err")
    with patch.object(auto_backup.subprocess, "run", return_value=bad_proc), \
         patch.object(auto_backup, "run_ssh_command", return_value=(1, "", "err")):
        res = auto_backup.collect_vds_code_files(logger)
    assert res == {}

    archive_path = tmp_path / "out.zip"
    temp_path = archive_path.with_suffix(".tmp.zip")
    with patch.object(auto_backup.zipfile, "ZipFile", side_effect=OSError("disk full")):
        with pytest.raises(OSError):
            auto_backup.create_backup_archive(archive_path, [], {}, {}, tmp_path, logger)
    assert not temp_path.exists()

def test_auto_backup_refuses_partial_backup_on_vds_failure(tmp_path, monkeypatch):
    """Verify auto_backup refuses to overwrite full backup history when VDS files cannot be fetched."""
    from scripts import auto_backup

    backups = tmp_path / "backups"
    logs_dir = tmp_path / "logs"
    monkeypatch.setattr(auto_backup, "BACKUPS_DIR", backups)
    monkeypatch.setattr(auto_backup, "STATE_FILE", backups / ".backup_state.json")
    monkeypatch.setattr(auto_backup, "LOGS_DIR", logs_dir)
    monkeypatch.setattr(auto_backup, "LOG_FILE", logs_dir / "auto_backup.log")

    with patch("scripts.auto_backup.collect_vds_code_files", side_effect=RuntimeError("VDS SSH down")), \
         patch("scripts.auto_backup.collect_local_code_files", return_value={"test.py": b"print(1)"}):
        exit_code = auto_backup.run_backup(force=False, dry_run=False, skip_vds=False, scheduled=False)
        assert exit_code == 1
    assert "telegram_delivery.py" in auto_backup.VDS_MANIFEST_FILES
    assert "core/premium_checker.py" in auto_backup.VDS_MANIFEST_FILES
