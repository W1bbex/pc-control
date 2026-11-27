import json
import logging
from zipfile import ZipFile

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
