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


def test_core_helpers_handle_non_windows_platforms(monkeypatch):
    from core.agent_common import suspend_windows_system
    from core.hardware_utils import get_cpu_name

    monkeypatch.setattr("core.agent_common.sys.platform", "linux")
    assert suspend_windows_system() is False

    monkeypatch.setattr("core.hardware_utils.sys.platform", "linux")
    cpu_name = get_cpu_name()
    assert isinstance(cpu_name, str) and bool(cpu_name)


def test_send_emoji_preview_uses_parsed_env_and_escapes_html(tmp_path, monkeypatch):
    from unittest.mock import MagicMock, patch

    from scripts import send_emoji_preview

    env_path = tmp_path / ".env"
    env_path.write_text(
        "TELEGRAM_BOT_TOKEN=tok123\n"
        "TELEGRAM_ALLOWED_USER_ID=999\n"
        "TELEGRAM_ICONS_EMOJI_PACK=pack_<bad>&name\n",
        encoding="utf-8",
    )
    icons_path = tmp_path / "resources" / "icons.json"
    icons_path.parent.mkdir(parents=True)
    icons_path.write_text('{"pc": "111"}', encoding="utf-8")

    fake_script = tmp_path / "scripts" / "send_emoji_preview.py"
    fake_script.parent.mkdir(parents=True)
    fake_script.write_text("# stub\n", encoding="utf-8")
    monkeypatch.setattr(send_emoji_preview, "__file__", str(fake_script))
    monkeypatch.delenv("TELEGRAM_ICONS_EMOJI_PACK", raising=False)

    fake_resp = MagicMock()
    fake_resp.json.return_value = {"ok": True, "result": {"message_id": 1}}
    with patch("scripts.send_emoji_preview.requests.post", return_value=fake_resp) as mock_post:
        send_emoji_preview.send_preview()

    fake_resp.raise_for_status.assert_called_once()
    sent_text = mock_post.call_args.kwargs["json"]["text"]
    assert "pack_&lt;bad&gt;&amp;name" in sent_text
    assert "pack_<bad>&name" not in sent_text
