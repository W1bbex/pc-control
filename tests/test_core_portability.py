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


def test_hardware_utils_nvidia_gpu_and_network_rates_edge_cases(monkeypatch):
    import logging
    import subprocess
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from core import hardware_utils

    # get_local_ip failure fallback
    class _FailSock:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def connect(self, _addr):
            raise OSError("no route")

    monkeypatch.setattr(hardware_utils.socket, "socket", lambda *_a, **_kw: _FailSock())
    assert hardware_utils.get_local_ip() == "unknown"

    # memory_telemetry
    mem = hardware_utils.memory_telemetry(SimpleNamespace(used=4_000_000_000, total=16_000_000_000, percent=25.04))
    assert mem == {"used_bytes": 4_000_000_000, "total_bytes": 16_000_000_000, "used_gb": 4.0, "total_gb": 16.0, "used_percent": 25.0}

    # query_nvidia_gpu success with N/A fields
    ok_proc = subprocess.CompletedProcess(
        [], 0, "RTX 4070, 50, 12, 1024, 12288, N/A, 45.5, [N/A], 5000\n", ""
    )
    monkeypatch.setattr(hardware_utils.subprocess, "run", lambda *_a, **_kw: ok_proc)
    gpu = hardware_utils.query_nvidia_gpu()
    assert gpu is not None and gpu["name"] == "RTX 4070" and gpu["fan_percent"] is None and gpu["clock_mhz"] is None

    # empty stdout -> None
    monkeypatch.setattr(hardware_utils.subprocess, "run", lambda *_a, **_kw: subprocess.CompletedProcess([], 0, "\n", ""))
    assert hardware_utils.query_nvidia_gpu() is None

    # too few columns -> ValueError handled
    logger = MagicMock(spec=logging.Logger)
    monkeypatch.setattr(hardware_utils.subprocess, "run", lambda *_a, **_kw: subprocess.CompletedProcess([], 0, "RTX,50\n", ""))
    assert hardware_utils.query_nvidia_gpu(logger=logger, warn_on_error=True) is None
    logger.warning.assert_called_once()

    # debug branch when warn_on_error=False
    logger.reset_mock()
    assert hardware_utils.query_nvidia_gpu(logger=logger, warn_on_error=False) is None
    logger.debug.assert_called_once()

    # FileNotFoundError logs once per holder
    def _raise_missing(*_a, **_kw):
        raise FileNotFoundError("nvidia-smi")

    monkeypatch.setattr(hardware_utils.subprocess, "run", _raise_missing)
    holder = SimpleNamespace()
    logger.reset_mock()
    assert hardware_utils.query_nvidia_gpu(logger=logger, missing_flag_holder=holder) is None
    assert hardware_utils.query_nvidia_gpu(logger=logger, missing_flag_holder=holder) is None
    assert logger.debug.call_count == 1
    assert hardware_utils.query_nvidia_gpu(logger=logger) is None
    assert logger.debug.call_count == 2

    # compute_network_rates initial + delta + None
    import threading

    lock = threading.Lock()
    state = SimpleNamespace()
    monkeypatch.setattr(hardware_utils.psutil, "net_io_counters", lambda: None)
    assert hardware_utils.compute_network_rates(state, lock)["download_mbps"] == 0.0

    monkeypatch.setattr(hardware_utils.time, "time", lambda: 100.0)
    monkeypatch.setattr(hardware_utils.psutil, "net_io_counters", lambda: SimpleNamespace(bytes_recv=1_000_000, bytes_sent=500_000))
    assert hardware_utils.compute_network_rates(state, lock)["download_mbps"] == 0.0

    monkeypatch.setattr(hardware_utils.time, "time", lambda: 102.0)
    monkeypatch.setattr(hardware_utils.psutil, "net_io_counters", lambda: SimpleNamespace(bytes_recv=2_000_000, bytes_sent=1_000_000))
    rates = hardware_utils.compute_network_rates(state, lock)
    assert rates["download_mbps"] == 4.0 and rates["upload_mbps"] == 2.0


def test_media_yandex_cache_retry_and_toggle_like_edges():
    import threading
    from types import SimpleNamespace
    from unittest.mock import MagicMock, patch

    from core import media_yandex

    # store_resolve_cache evicts oldest FIFO entry
    cache: dict = {}
    media_yandex.store_resolve_cache(cache, ("a", "x", 1.0), ("a", "x", "1", False, None), max_size=1)
    media_yandex.store_resolve_cache(cache, ("b", "x", 2.0), ("b", "x", "2", False, None), max_size=1)
    assert list(cache.keys()) == [("b", "x", 2.0)]

    # patch_cached_like_state ignores empty title
    media_yandex.patch_cached_like_state(cache, "", "x", 2.0, True)
    media_yandex.patch_cached_like_state(cache, "b", "x", 2.0, True)
    assert cache[("b", "x", 2.0)][3] is True

    # lookup_cached_track live like override + miss
    assert media_yandex.lookup_cached_track(cache, ("missing", "x", 1.0), set()) is None
    assert media_yandex.lookup_cached_track(cache, ("b", "x", 2.0), {"2"})[3] is True
    assert media_yandex.lookup_cached_track(cache, ("b", "x", 2.0), set())[3] is False

    # resolve_with_cache empty title/artist short-circuit
    assert media_yandex.resolve_with_cache(
        "", "", 0.0, lock=threading.Lock(), get_cache=lambda: cache,
        get_likes=set, sync_likes=lambda: None, request=MagicMock(), get_headers=dict,
    ) == ("", "", None, False, None)

    # request_with_session_retry recreates session on OSError and re-raises when stopped
    sess1 = MagicMock()
    sess1.get.side_effect = OSError("reset")
    sess2 = MagicMock()
    sess2.get.return_value = "ok"
    owner = SimpleNamespace(_session_lock=threading.Lock(), _stopped=False, _http_session=sess1)
    res = media_yandex.request_with_session_retry(
        owner, "GET", "https://example.invalid",
        session_factory=lambda: sess2, mount_adapter=lambda _s: None,
    )
    assert res == "ok" and owner._http_session is sess2
    sess1.close.assert_called_once()

    # sync_likes_if_needed skips missing creds / recent fetch / handles exception
    sync_owner = SimpleNamespace(
        yandex_token="", yandex_uid="", _lock=threading.Lock(),
        _last_liked_fetch=0.0, liked_track_ids=set(),
        _request_with_retry=MagicMock(), _get_yandex_headers=dict,
    )
    media_yandex.sync_likes_if_needed(sync_owner)
    sync_owner.yandex_token = "tok"
    sync_owner.yandex_uid = "1"
    with patch("core.media_yandex.fetch_liked_track_ids", side_effect=RuntimeError("boom")):
        media_yandex.sync_likes_if_needed(sync_owner, force=True)

    # toggle_like missing creds / unresolved track / stale race / API error
    like_owner = SimpleNamespace(
        yandex_token="", yandex_uid="", _lock=threading.Lock(),
        current_track_id=None, _last_title="T", _last_artist="A", _last_duration=10.0,
        current_is_liked=False, liked_track_ids=set(), _resolve_cache={}, last_state=None,
        _resolve_track=lambda *_a: ("T", "A", None, False, None),
        _request_with_retry=MagicMock(), _get_yandex_headers=dict, on_status_change=None,
    )
    assert media_yandex.toggle_like(like_owner) is False
    like_owner.yandex_token = "tok"
    like_owner.yandex_uid = "1"
    assert media_yandex.toggle_like(like_owner) is False

    like_owner.current_track_id = "42"
    with patch("core.media_yandex.post_track_like_toggle", return_value=False):
        assert media_yandex.toggle_like(like_owner) is False
    with patch("core.media_yandex.post_track_like_toggle", side_effect=RuntimeError("api err")):
        assert media_yandex.toggle_like(like_owner) is False

    changed = []
    like_owner.last_state = {"is_liked": False}
    like_owner.on_status_change = changed.append
    with patch("core.media_yandex.post_track_like_toggle", return_value=True):
        assert media_yandex.toggle_like(like_owner) is True
    assert changed == [{"is_liked": True}] and "42" in like_owner.liked_track_ids
