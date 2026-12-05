"""Tests for hardware/SHA256SUMS.txt and scripts/install/download_hardware_tools.ps1."""

import hashlib
import shutil
import subprocess
import zipfile
from pathlib import Path

import pytest

ROOT_DIR = Path(__file__).resolve().parent.parent
SCRIPT_PATH = ROOT_DIR / "scripts" / "install" / "download_hardware_tools.ps1"
SUMS_PATH = ROOT_DIR / "hardware" / "SHA256SUMS.txt"


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest().lower()


def _run_ps_installer(*args: str) -> subprocess.CompletedProcess:
    pwsh = shutil.which("powershell") or shutil.which("pwsh")
    if not pwsh:
        pytest.skip("PowerShell not available")
    return subprocess.run(
        [pwsh, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(SCRIPT_PATH), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )


def test_sha256sums_manifest_has_expected_entries():
    lines = SUMS_PATH.read_text(encoding="utf-8").splitlines()
    entries = {}
    for line in lines:
        digest, rel = line.split(None, 1)
        assert len(digest) == 64
        entries[rel] = digest

    assert "pc-control-sensors-win-x64.zip" in entries
    assert "hardware/PsExec64.exe" in entries
    sensor_entries = [k for k in entries if k.startswith("hardware/sensors/")]
    assert len(sensor_entries) == 25
    assert "hardware/sensors/AdminSensorCollector.exe" in entries


def test_download_hardware_tools_verify_only_passes_on_valid_tree(tmp_path):
    hw_dir = tmp_path / "hardware"
    sensors_dir = hw_dir / "sensors"
    sensors_dir.mkdir(parents=True)

    payload_a = b"sensor-exe-bytes"
    payload_p = b"psexec-bytes"
    (sensors_dir / "AdminSensorCollector.exe").write_bytes(payload_a)
    (hw_dir / "PsExec64.exe").write_bytes(payload_p)

    manifest = (
        f"{_sha256_bytes(b'zip')}  pc-control-sensors-win-x64.zip\n"
        f"{_sha256_bytes(payload_p)}  hardware/PsExec64.exe\n"
        f"{_sha256_bytes(payload_a)}  hardware/sensors/AdminSensorCollector.exe\n"
    )
    (hw_dir / "SHA256SUMS.txt").write_text(manifest, encoding="utf-8")

    res = _run_ps_installer("-VerifyOnly", "-RootDir", str(tmp_path))
    assert res.returncode == 0, res.stderr + res.stdout


def test_download_hardware_tools_installs_verified_local_archive_and_rejects_bad_hash(tmp_path):
    hw_dir = tmp_path / "hardware"
    hw_dir.mkdir(parents=True)

    sensor_bytes = b"collector-payload-v1"
    psexec_bytes = b"psexec-payload-v1"
    zip_path = tmp_path / "sensors.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("AdminSensorCollector.exe", sensor_bytes)
    zip_hash = _sha256_bytes(zip_path.read_bytes())

    psexec_src = tmp_path / "PsExec64.exe"
    psexec_src.write_bytes(psexec_bytes)

    manifest = (
        f"{zip_hash}  pc-control-sensors-win-x64.zip\n"
        f"{_sha256_bytes(psexec_bytes)}  hardware/PsExec64.exe\n"
        f"{_sha256_bytes(sensor_bytes)}  hardware/sensors/AdminSensorCollector.exe\n"
    )
    (hw_dir / "SHA256SUMS.txt").write_text(manifest, encoding="utf-8")

    res = _run_ps_installer(
        "-RootDir",
        str(tmp_path),
        "-SensorsArchivePath",
        str(zip_path),
        "-PsExecPath",
        str(psexec_src),
    )
    assert res.returncode == 0, res.stderr + res.stdout
    assert (hw_dir / "sensors" / "AdminSensorCollector.exe").read_bytes() == sensor_bytes
    assert (hw_dir / "PsExec64.exe").read_bytes() == psexec_bytes

    # Corrupt zip hash -> fail closed without extracting into target
    (hw_dir / "sensors" / "AdminSensorCollector.exe").unlink()
    bad_zip = tmp_path / "bad.zip"
    with zipfile.ZipFile(bad_zip, "w") as zf:
        zf.writestr("AdminSensorCollector.exe", b"tampered")
    res_bad = _run_ps_installer(
        "-RootDir",
        str(tmp_path),
        "-SensorsArchivePath",
        str(bad_zip),
        "-SkipPsExec",
    )
    assert res_bad.returncode != 0
    assert "SHA-256 mismatch" in (res_bad.stderr + res_bad.stdout)
    assert not (hw_dir / "sensors" / "AdminSensorCollector.exe").exists()


def test_download_hardware_tools_rejects_zip_slip_even_if_archive_hash_matches(tmp_path):
    hw_dir = tmp_path / "hardware"
    hw_dir.mkdir(parents=True)

    evil_zip = tmp_path / "evil.zip"
    with zipfile.ZipFile(evil_zip, "w") as zf:
        zf.writestr("../escaped.exe", b"evil")
        zf.writestr("AdminSensorCollector.exe", b"ok")

    manifest = (
        f"{_sha256_bytes(evil_zip.read_bytes())}  pc-control-sensors-win-x64.zip\n"
        f"{_sha256_bytes(b'ok')}  hardware/sensors/AdminSensorCollector.exe\n"
    )
    (hw_dir / "SHA256SUMS.txt").write_text(manifest, encoding="utf-8")

    res = _run_ps_installer(
        "-RootDir",
        str(tmp_path),
        "-SensorsArchivePath",
        str(evil_zip),
        "-SkipPsExec",
    )
    assert res.returncode != 0
    assert "Zip Slip" in (res.stderr + res.stdout)
    assert not (tmp_path / "escaped.exe").exists()
