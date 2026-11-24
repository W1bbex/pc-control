import subprocess
import sys
from pathlib import Path


def test_premium_checker_imports_without_windows_ctypes():
    project_root = Path(__file__).resolve().parent.parent
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import ctypes, sys, psutil, requests; sys.platform = 'linux'; "
            "ctypes.__dict__.pop('windll', None); from core.premium_checker import PremiumChecker",
        ],
        cwd=project_root,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
