"""Domain tests for test_deploy_vds."""
from unittest.mock import MagicMock, patch

import pytest

from scripts import deploy_vds


def test_deploy_vds_retry_stderr_and_manifest_check():
    from scripts import deploy_vds

    fail1 = MagicMock(returncode=255, stdout=b"", stderr=b"primary err")
    fail2 = MagicMock(returncode=255, stdout=b"", stderr=b"retry err")
    with patch.object(deploy_vds.subprocess, "run", side_effect=[fail1, fail2]), \
         patch.object(deploy_vds, "get_bind_ip", return_value="192.168.1.10"):
        with pytest.raises(RuntimeError) as exc:
            deploy_vds.run_ssh("echo hi")
    assert "retry err" in str(exc.value)
    assert "primary err" in str(exc.value)

    with patch.object(deploy_vds, "run_ssh") as ssh_mock:
        ssh_mock.return_value = MagicMock(stdout="ERRORS: Manifest file list mismatch", stderr="")
        with pytest.raises(RuntimeError):
            deploy_vds.verify_remote_hashes("/opt/pc-control-bot/releases/r1", {"files": {"a.py": {"sha256": "abc"}}})

def test_deploy_vds_pull_remote_handles_empty_files(tmp_path, monkeypatch):
    """Verify deploy_vds.pull_remote does not fail when remote file is empty (0 bytes)."""
    monkeypatch.setattr(deploy_vds, "LOCAL_DIR", tmp_path)
    monkeypatch.setattr(deploy_vds, "MANIFEST_FILES", ["empty.py"])

    fake_res = MagicMock(returncode=0, stdout="")
    with patch.object(deploy_vds, "run_ssh", return_value=fake_res):
        deploy_vds.pull_remote()
        assert (tmp_path / "empty.py").exists()
        assert (tmp_path / "empty.py").read_text(encoding="utf-8") == ""


def test_deploy_vds_pull_writes_lf_bytes_matching_manifest_and_rollback_exits_nonzero(tmp_path, monkeypatch):
    monkeypatch.setattr(deploy_vds, "LOCAL_DIR", tmp_path)
    monkeypatch.setattr(deploy_vds, "MANIFEST_FILES", ["bot.py"])

    fake_res = MagicMock(returncode=0, stdout="line1\nline2\n")
    with patch.object(deploy_vds, "run_ssh", return_value=fake_res):
        deploy_vds.pull_remote()

    raw = (tmp_path / "bot.py").read_bytes()
    assert b"\r\n" not in raw
    assert raw == b"line1\nline2\n"

    with patch.object(deploy_vds, "run_ssh", return_value=MagicMock(stdout="", stderr="")):
        assert deploy_vds.rollback_to_previous() is False


def test_rollback_to_previous_uses_explicit_target_release():
    commands = []

    def fake_ssh(cmd, **_kwargs):
        commands.append(cmd)
        return MagicMock(stdout="active\n", stderr="")

    with patch.object(deploy_vds, "run_ssh", side_effect=fake_ssh), \
         patch.object(deploy_vds.time, "sleep"):
        assert deploy_vds.rollback_to_previous(target_release="20261206-050000") is True

    assert not any("previous_release" in c for c in commands)
    assert any("20261206-050000" in c for c in commands)


def test_deploy_and_verify_rolls_back_and_cleans_stage_on_mid_deploy_error():
    commands = []

    def fake_ssh(cmd, **_kwargs):
        commands.append(cmd)
        if "current_release" in cmd and "set -e" not in cmd:
            return MagicMock(stdout="20261206-050000\n", stderr="")
        if "mv -fT" in cmd:
            raise RuntimeError("SSH connection reset mid-swap")
        return MagicMock(stdout="", stderr="")

    with patch.object(deploy_vds, "run_ssh", side_effect=fake_ssh), \
         patch.object(deploy_vds, "rollback_to_previous", return_value=True) as mock_rollback:
        with pytest.raises(RuntimeError, match="file swap/restart"):
            deploy_vds.deploy_and_verify("20261207-030000", "/opt/pc-control-bot/releases/20261207-030000")

    mock_rollback.assert_called_once_with(target_release="20261206-050000")
    assert any("rm -rf" in c and ".stage_20261207-030000" in c for c in commands)
