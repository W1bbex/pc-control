"""Domain tests for test_deploy_vds."""
import hashlib
import shlex
import shutil
import subprocess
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
    assert any("chown" in c and "/core" in c for c in commands)
    cmd_str = deploy_vds.build_deploy_command("r2", "/opt/pc-control-bot/releases/r2", prev_tag="r1")
    assert "mktemp" in cmd_str
    assert '.previous_release.tmp"' not in cmd_str
    assert '.current_release.tmp"' not in cmd_str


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


def _find_working_posix_shell():
    from pathlib import Path

    candidates = [shutil.which(name) for name in ("sh", "bash")]
    git_bin = shutil.which("git")
    if git_bin:
        git_root = Path(git_bin).resolve().parent.parent
        candidates.extend(
            str(git_root / rel)
            for rel in ("bin/sh.exe", "usr/bin/sh.exe", "bin/bash.exe")
        )
    seen = set()
    for sh_bin in candidates:
        if not sh_bin or sh_bin in seen or not Path(sh_bin).is_file():
            continue
        seen.add(sh_bin)
        try:
            probe = subprocess.run([sh_bin, "-c", "true"], capture_output=True, timeout=5)
        except Exception:
            continue
        if probe.returncode == 0:
            return sh_bin
    return None


def test_build_deploy_command_aborts_on_mid_swap_failure_in_real_shell(tmp_path):
    sh_bin = _find_working_posix_shell()
    if sh_bin is None:
        pytest.skip("Working POSIX shell unavailable")

    remote_base = tmp_path / "prod"
    release_dir = tmp_path / "release"
    remote_base.mkdir()
    release_dir.mkdir()
    (release_dir / "a.py").write_text("print('new a')\n", encoding="utf-8")
    (release_dir / "b.py").write_text("print('new b')\n", encoding="utf-8")
    (remote_base / "current_release").write_text("20261206-050000\n", encoding="utf-8")
    # Place a non-empty directory where b.py should move so mv -fT fails mid-swap.
    (remote_base / "b.py").mkdir()
    (remote_base / "b.py" / "blocker").write_text("x", encoding="utf-8")

    marker = tmp_path / "restarted.flag"
    cmd_fail = deploy_vds.build_deploy_command(
        "20261207-040000",
        release_dir.as_posix(),
        prev_tag="20261206-050000",
        remote_base=remote_base.as_posix(),
        manifest_files=["a.py", "b.py"],
        restart_cmd=f"printf restarted > {shlex.quote(marker.as_posix())}",
    )
    res_fail = subprocess.run([sh_bin, "-c", cmd_fail], capture_output=True, text=True, timeout=15)
    assert res_fail.returncode != 0
    assert (remote_base / "current_release").read_text(encoding="utf-8").strip() == "20261206-050000"
    assert not marker.exists()

    # Clear the blocker and verify clean swap + release metadata + restart execution.
    shutil.rmtree(remote_base / "b.py")
    res_ok = subprocess.run([sh_bin, "-c", cmd_fail], capture_output=True, text=True, timeout=15)
    assert res_ok.returncode == 0, res_ok.stderr
    assert "DEPLOY_START_TS=" in res_ok.stdout
    assert (remote_base / "a.py").read_text(encoding="utf-8") == "print('new a')\n"
    assert (remote_base / "b.py").read_text(encoding="utf-8") == "print('new b')\n"
    assert (remote_base / "current_release").read_text(encoding="utf-8").strip() == "20261207-040000"
    assert (remote_base / "previous_release").read_text(encoding="utf-8").strip() == "20261206-050000"
    assert marker.read_text(encoding="utf-8") == "restarted"


def test_verify_remote_hashes_without_manifest_file_checks_production_files():
    content = b"print('prod')\n"
    expected_manifest = {
        "files": {
            "bot.py": {
                "size_bytes": len(content),
                "sha256": hashlib.sha256(content).hexdigest(),
            }
        }
    }
    scripts = []

    def fake_ssh_ok(_cmd, input_bytes=None, **_kwargs):
        scripts.append(input_bytes.decode("utf-8"))
        return MagicMock(stdout="HASHES_VERIFIED_OK\n", stderr="")

    with patch.object(deploy_vds, "run_ssh", side_effect=fake_ssh_ok):
        deploy_vds.verify_remote_hashes("/opt/pc-control-bot", expected_manifest, check_manifest_file=False)

    assert len(scripts) == 1
    assert "if False:" in scripts[0]

    with patch.object(deploy_vds, "run_ssh", return_value=MagicMock(stdout="ERRORS: Hash mismatch for bot.py", stderr="")):
        with pytest.raises(RuntimeError, match="Remote hash verification failed"):
            deploy_vds.verify_remote_hashes("/opt/pc-control-bot", expected_manifest, check_manifest_file=False)


def test_deploy_and_verify_verifies_production_hashes_and_rolls_back_on_mismatch():
    manifest = {"files": {"bot.py": {"sha256": "deadbeef"}}}

    def fake_ssh(cmd, **_kwargs):
        if "current_release" in cmd and "set -e" not in cmd:
            return MagicMock(stdout="20261206-050000\n", stderr="")
        if "DEPLOY_START_TS=" in cmd:
            return MagicMock(stdout="DEPLOY_START_TS=1700000000\n", stderr="")
        return MagicMock(stdout="", stderr="")

    with patch.object(deploy_vds, "run_ssh", side_effect=fake_ssh), \
         patch.object(deploy_vds, "verify_remote_hashes", side_effect=RuntimeError("Hash mismatch for bot.py")) as mock_verify, \
         patch.object(deploy_vds, "rollback_to_previous", return_value=True) as mock_rollback:
        with pytest.raises(RuntimeError, match="post-swap hash check"):
            deploy_vds.deploy_and_verify(
                "20261207-040000",
                "/opt/pc-control-bot/releases/20261207-040000",
                expected_manifest=manifest,
            )

    mock_verify.assert_called_once_with(deploy_vds.REMOTE_BASE, manifest, check_manifest_file=False)
    mock_rollback.assert_called_once_with(target_release="20261206-050000")
