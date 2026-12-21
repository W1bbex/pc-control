import asyncio
import json
import os
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from core.media_manager import MediaManager

pytestmark = pytest.mark.windows


def test_media_manager_uses_keyboard_when_no_playback_session():
    import asyncio

    from core.media_manager import MediaManager

    mm = MediaManager.__new__(MediaManager)
    mm._get_manager = MagicMock(return_value=asyncio.sleep(0, result=MagicMock()))
    mm._get_target_session = MagicMock(return_value=None)
    with patch("core.media_commands.ctypes.windll.user32.keybd_event") as mock_keybd:
        ok = asyncio.run(mm._execute_control_async("toggle_play"))

    assert ok is True
    assert mock_keybd.call_count == 2
    assert mock_keybd.call_args_list[0][0] == (0xB3, 0, 0, 0)
    assert mock_keybd.call_args_list[1][0] == (0xB3, 0, 2, 0)


def _new_bare_manager(**overrides):
    mm = MediaManager.__new__(MediaManager)
    mm._lock = threading.Lock()
    mm._session_lock = threading.Lock()
    mm._loop_lock = threading.Lock()
    mm._async_poll_lock = None
    mm._stopped = False
    mm._resolve_cache = {}
    mm._last_title = ""
    mm._last_artist = ""
    mm._last_duration = 0.0
    mm._last_liked_fetch = 0.0
    mm._last_published_pos = 0.0
    mm._last_published_time = 0.0
    mm.liked_track_ids = set()
    mm.last_state = {}
    mm.current_track_id = None
    mm.current_cover_url = None
    mm.current_is_liked = False
    mm.yandex_token = ""
    mm.yandex_uid = 0
    mm.on_status_change = None
    mm._toggle_like_thread = None
    mm._thread = None
    for k, v in overrides.items():
        setattr(mm, k, v)
    return mm


def test_media_manager_resolve_track_handles_none_title_and_artist():
    mm = _new_bare_manager(_sync_likes_if_needed=lambda: None)

    assert mm._resolve_track("Прямой эфир", None)[0] == "Прямой эфир"
    assert mm._resolve_track(None, "Исполнитель")[1] == "Исполнитель"


def test_media_manager_toggle_like_async_thread_offload():
    from core.media_manager import MediaManager

    mm = MediaManager.__new__(MediaManager)
    mm._toggle_like = MagicMock(return_value=True)
    assert asyncio.run(mm._execute_control_async("toggle_like")) is True
    assert mm._toggle_like.called


def test_media_manager_execute_command_toggle_like_nonblocking():
    loop = MagicMock()
    loop.is_running.return_value = True
    mm = _new_bare_manager(
        _toggle_like=MagicMock(),
        trigger_poll=MagicMock(),
        _loop=loop,
    )

    with patch("asyncio.run_coroutine_threadsafe") as mock_run:
        assert mm.execute_command("toggle_like") is True
        assert mock_run.called
        mock_run.call_args[0][0].close()


def test_media_manager_toggle_like_updates_liked_set_under_lock():
    lock = MagicMock()
    lock.__enter__ = MagicMock()
    lock.__exit__ = MagicMock()
    mm = _new_bare_manager(
        current_is_liked=False,
        current_track_id=999,
        yandex_uid="12345",
        yandex_token="fake_token",
        liked_track_ids=set(),
        _lock=lock,
        _resolve_cache={},
        _last_title=None,
    )

    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mm._http_session = MagicMock()
    mm._http_session.post.return_value = mock_resp

    mm._toggle_like()
    assert mm._lock.__enter__.called
    assert "999" in mm.liked_track_ids


def test_media_manager_resolve_track_tolerates_null_metadata():
    mgr = _new_bare_manager(
        _last_title="Test Song",
        _last_artist="Test Artist",
        _last_duration=180.0,
        liked_track_ids={"liked-99"},
        _get_yandex_headers=MagicMock(return_value={}),
    )

    mock_resp = MagicMock()
    mock_resp.json.return_value = {
        "result": {
            "tracks": {
                "results": [
                    {
                        "id": "12345",
                        "realId": "12345",
                        "title": None,
                        "durationMs": None,
                        "artists": [{"name": None}, None],
                    },
                    {
                        "id": "liked-99",
                        "realId": "liked-99",
                        "title": "Test Song",
                        "durationMs": 180000,
                        "artists": [{"name": "Test Artist"}],
                    },
                ]
            }
        }
    }
    mgr._request_with_retry = MagicMock(return_value=mock_resp)

    res = mgr._resolve_track("Test Song", "Test Artist", 180.0)
    assert isinstance(res, tuple)
    assert res[2] == "liked-99"
    assert res[3] is True


def test_media_manager_request_with_retry_recovers_from_oserror():
    mock_session = MagicMock()
    mock_session.get.side_effect = OSError(10049, "The requested address is not valid in its context")
    mgr = _new_bare_manager(_http_session=mock_session)

    fallback_session = MagicMock()
    fallback_session.get.return_value = MagicMock(status_code=200)

    with patch("requests.Session", return_value=fallback_session):
        res = mgr._request_with_retry("GET", "https://api.music.yandex.net/test")
        assert res.status_code == 200
        assert mgr._http_session == fallback_session


def test_media_manager_concurrent_oserror_recreates_http_session_once():
    mgr = _new_bare_manager()
    barrier = threading.Barrier(4)

    def _fail_together(*args, **kwargs):
        barrier.wait(timeout=2.0)
        raise OSError(10049, "The requested address is not valid in its context")

    old_session = MagicMock()
    old_session.get.side_effect = _fail_together
    mgr._http_session = old_session

    fallback_session = MagicMock()
    fallback_session.get.return_value = MagicMock(status_code=200)

    results = []
    errors = []

    def _worker():
        try:
            resp = mgr._request_with_retry("GET", "https://api.music.yandex.net/test")
            results.append(resp.status_code)
        except Exception as exc:
            errors.append(exc)

    with patch("core.media_manager.requests.Session", return_value=fallback_session) as mock_session_cls:
        threads = [threading.Thread(target=_worker) for _ in range(4)]
        for th in threads:
            th.start()
        for th in threads:
            th.join(timeout=3.0)

    assert not errors
    assert results == [200, 200, 200, 200]
    old_session.close.assert_called_once()
    assert mock_session_cls.call_count == 1
    assert mgr._http_session is fallback_session


def test_media_manager_resolve_track_snapshots_likes_safely_during_concurrent_sync():
    mgr = _new_bare_manager(
        yandex_token="dummy",
        yandex_uid=123,
        liked_track_ids={str(i) for i in range(200)},
        _last_liked_fetch=time.time(),
        _http_session=MagicMock(),
    )

    likes_payload = {"library": {"tracks": [{"id": str(i)} for i in range(200, 400)]}}
    search_payload = {
        "tracks": {
            "results": [
                {
                    "id": 250,
                    "realId": 250,
                    "title": f"Track {i}",
                    "artists": [{"name": "Artist"}],
                    "durationMs": 120000,
                }
                for i in range(20)
            ]
        }
    }

    def _mock_get(url, **kwargs):
        resp = MagicMock()
        if "likes/tracks" in url:
            resp.json.return_value = likes_payload
        else:
            resp.json.return_value = search_payload
        return resp

    mgr._http_session.get.side_effect = _mock_get
    errors = []

    def _sync_worker():
        try:
            for _ in range(15):
                mgr._sync_likes_if_needed(force=True)
        except Exception as exc:
            errors.append(exc)

    def _resolve_worker(idx):
        try:
            for _j in range(15):
                mgr._resolve_track("Track 0", "Artist", 120.0)
                with mgr._lock:
                    mgr._resolve_cache.clear()
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=_sync_worker)] + [
        threading.Thread(target=_resolve_worker, args=(i,)) for i in range(3)
    ]
    for th in threads:
        th.start()
    for th in threads:
        th.join(timeout=5.0)

    assert not errors


def test_request_with_retry_remounts_adapter_after_oserror():
    mgr = _new_bare_manager(_lock=threading.RLock())
    initial_session = MagicMock()
    initial_session.get.side_effect = OSError("network changed")
    mgr._http_session = initial_session

    recreated_session = MagicMock()
    ok_resp = MagicMock(status_code=200)
    recreated_session.get.return_value = ok_resp

    with patch("core.media_manager.requests.Session", return_value=recreated_session), \
         patch.object(MediaManager, "_mount_phys_adapter") as mock_mount:
        res = mgr._request_with_retry("GET", "https://api.music.yandex.net/account/status", timeout=5)

    assert res is ok_resp
    mock_mount.assert_called_once_with(recreated_session)
    assert mgr._http_session is recreated_session


def test_toggle_like_http_500_returns_false_without_flipping_state():
    mgr = _new_bare_manager(
        _lock=threading.RLock(),
        yandex_uid="42",
        yandex_token="tok",
        liked_track_ids=set(),
        current_track_id="777",
        current_is_liked=False,
    )

    fail_resp = MagicMock(status_code=500)
    with patch.object(mgr, "_request_with_retry", return_value=fail_resp):
        result = mgr._toggle_like()

    assert result is False
    assert mgr.current_is_liked is False
    assert "777" not in mgr.liked_track_ids


def test_media_manager_import_defers_config_and_env_loading(tmp_path):
    script = (
        "import json, sys, os\n"
        "from pathlib import Path\n"
        "import core.runtime_config as rc\n"
        "tmp = Path(sys.argv[1])\n"
        "(tmp / 'config.json').write_text('{\"telegram\": {\"user_id\": 9876}}', encoding='utf-8')\n"
        "(tmp / '.env').write_text('MEDIA_DEFER_TEST_ENV=1\\n', encoding='utf-8')\n"
        "rc.BASE_DIR = tmp\n"
        "import core.media_manager as mm_mod\n"
        "mm_mod.BASE_DIR = tmp\n"
        "mm_mod.CONFIG_PATH = tmp / 'config.json'\n"
        "env_before = 'MEDIA_DEFER_TEST_ENV' in os.environ\n"
        "mgr = mm_mod.MediaManager(token='t')\n"
        "env_after = os.environ.get('MEDIA_DEFER_TEST_ENV')\n"
        "print(json.dumps({'before': env_before, 'after': env_after, 'uid': mgr.user_id}))\n"
    )
    env = os.environ.copy()
    env.pop("MEDIA_DEFER_TEST_ENV", None)
    env.pop("TELEGRAM_USER_ID", None)
    result = subprocess.run(
        [sys.executable, "-u", "-c", script, str(tmp_path)],
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout.strip())
    assert payload["before"] is False
    assert payload["after"] == "1"
    assert payload["uid"] == 9876


def _regressions_media_manager():
    manager = MediaManager.__new__(MediaManager)
    manager._lock = threading.Lock()
    manager.yandex_token = "test"
    manager.yandex_uid = 12
    manager.liked_track_ids = {"old"}
    manager._last_liked_fetch = 0
    manager.current_track_id = "track-a"
    manager.current_is_liked = False
    manager._last_title = "A"
    manager._last_artist = "artist"
    manager._last_duration = 100
    manager.last_state = {"title": "A", "is_liked": False}
    manager._resolve_cache = {}
    manager.on_status_change = MagicMock()
    return manager


def test_empty_likes_clears_cache_but_missing_data_does_not():
    manager = _regressions_media_manager()
    manager._request_with_retry = MagicMock(return_value=SimpleNamespace(status_code=200, json=lambda: {"result": {"library": {"tracks": []}}}))
    manager._sync_likes_if_needed(force=True)
    assert manager.liked_track_ids == set()
    assert manager._last_liked_fetch > 0
    manager._sync_likes_if_needed()
    assert manager._request_with_retry.call_count == 1
    manager.liked_track_ids = {"keep"}
    manager._request_with_retry.return_value = SimpleNamespace(status_code=200, json=lambda: {"result": {}})
    manager._sync_likes_if_needed(force=True)
    assert manager.liked_track_ids == {"keep"}


def test_like_reply_does_not_overwrite_new_track():
    manager = _regressions_media_manager()

    def request(*args, **kwargs):
        with manager._lock:
            manager.current_track_id = "track-b"
            manager.current_is_liked = False
            manager._last_title = "B"
            manager.last_state = {"title": "B", "is_liked": False}
        return SimpleNamespace(status_code=200)

    manager._request_with_retry = request
    assert manager._toggle_like()
    assert "track-a" in manager.liked_track_ids
    assert manager.current_track_id == "track-b"
    assert manager.current_is_liked is False
    assert manager.last_state["is_liked"] is False
    manager.on_status_change.assert_not_called()


def test_invalid_media_identifiers_are_reported_at_initialization():
    env = os.environ.copy()
    env["YANDEX_MUSIC_UID"] = "invalid"
    env["TELEGRAM_USER_ID"] = "123"
    script = (
        "from core.media_manager import MediaManager; "
        "\ntry: MediaManager()"
        "\nexcept ValueError as error: print(str(error))"
        "\nelse: raise SystemExit(1)"
    )
    result = subprocess.run([sys.executable, "-u", "-c", script], env=env, capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr
    assert "YANDEX_MUSIC_UID" in result.stdout


def test_media_manager_current_state_updates_under_lock():
    """Verify get_current_state updates track title atomically after resolution."""
    mm = MediaManager.__new__(MediaManager)
    mm._lock = threading.Lock()
    mm._get_lock = lambda: mm._lock
    mm._last_title = "Old Song"
    mm._last_artist = "Old Artist"
    mm._last_duration = 180
    mm._last_playing = True
    mm._last_raw_position = 10.0
    mm._anchor_time = time.time()
    mm._anchor_pos = 10.0
    mm.liked_track_ids = set()

    mm._get_manager = AsyncMock(return_value=MagicMock())
    mock_session = MagicMock()
    mock_props = MagicMock()
    mock_props.title = "New Song"
    mock_props.artist = "New Artist"
    mock_props.album_title = ""
    mock_session.try_get_media_properties_async = AsyncMock(return_value=mock_props)
    mock_session.source_app_user_model_id = "test.app"
    mock_session.get_playback_info.return_value = MagicMock(playback_status=4)
    mock_session.get_timeline_properties.return_value = MagicMock(position=None, end_time=None)
    mm._get_target_session = MagicMock(return_value=mock_session)

    mm._resolve_track = MagicMock(return_value=("Resolved New", "Resolved Artist", 999, False, None))

    state = asyncio.run(mm.get_current_state())
    assert state["title"] == "Resolved New"
    assert mm._last_title == "New Song"


def test_media_manager_sync_likes_skipped_when_credentials_missing():
    """Verify _sync_likes_if_needed returns early when yandex_token or yandex_uid are missing."""
    mm = MediaManager.__new__(MediaManager)
    mm.yandex_token = ""
    mm.yandex_uid = 0
    mm._get_lock = lambda: threading.Lock()
    mm._request_with_retry = MagicMock()

    mm._sync_likes_if_needed(force=True)
    mm._request_with_retry.assert_not_called()


def test_media_manager_resolve_cache_bounded_fifo():
    """Verify MediaManager._store_resolve_cache evicts oldest entries when reaching maxsize."""
    import core.media_manager as mm
    from core.media_manager import MediaManager

    manager = MediaManager.__new__(MediaManager)
    manager._resolve_cache = {}

    with patch.object(mm, "MAX_RESOLVE_CACHE_SIZE", 3):
        manager._store_resolve_cache(("t1", "a1", 100), ("T1", "A1", "1", False, None))
        manager._store_resolve_cache(("t2", "a2", 100), ("T2", "A2", "2", False, None))
        manager._store_resolve_cache(("t3", "a3", 100), ("T3", "A3", "3", False, None))
        assert len(manager._resolve_cache) == 3
        assert ("t1", "a1", 100) in manager._resolve_cache

        # Adding 4th item must evict 1st item (t1)
        manager._store_resolve_cache(("t4", "a4", 100), ("T4", "A4", "4", False, None))
        assert len(manager._resolve_cache) == 3
        assert ("t1", "a1", 100) not in manager._resolve_cache
        assert ("t4", "a4", 100) in manager._resolve_cache


def test_media_manager_poll_step_drops_concurrent_calls():
    """Verify _poll_step drops redundant calls when a poll step is already in flight."""
    import asyncio

    from core.media_manager import MediaManager

    async def _test():
        mgr = MediaManager(token="fake", user_id=1)
        call_count = 0

        async def slow_get_state():
            nonlocal call_count
            call_count += 1
            await asyncio.sleep(0.05)
            return {"active": False}

        mgr.get_current_state = slow_get_state

        # Run two polls concurrently
        t1 = asyncio.create_task(mgr._poll_step(force=True))
        await asyncio.sleep(0.005)  # ensure t1 acquires the lock
        t2 = asyncio.create_task(mgr._poll_step(force=True))

        await asyncio.gather(t1, t2)
        # The second poll should have dropped without calling get_current_state
        assert call_count == 1

    asyncio.run(_test())


def test_media_manager_toggle_like_missing_track_id_returns_false():
    """Verify MediaManager._toggle_like returns False when track ID cannot be resolved."""
    mm = _new_bare_manager(
        yandex_token="tok",
        yandex_uid="42",
        current_track_id=None,
        current_is_liked=True,
        _resolve_track=MagicMock(return_value=(None, None, None, False)),
    )

    result = mm._toggle_like()
    assert result is False


def test_media_manager_restart_resets_async_loop_and_lock():
    import asyncio

    from core.media_manager import MediaManager

    mgr = MediaManager(token="fake", user_id=1)

    async def fast_loop():
        lock = mgr._get_async_poll_lock()
        assert isinstance(lock, asyncio.Lock)
        mgr._stop_event.set()

    mgr._run_loop = fast_loop
    mgr.start()
    mgr._thread.join(timeout=2)
    assert mgr._loop is None
    assert mgr._async_poll_lock is None

    mgr._stop_event.clear()
    mgr.start()
    mgr._thread.join(timeout=2)
    assert mgr._loop is None
    mgr.stop()


def test_media_manager_toggle_like_requires_credentials_and_copies_last_state():
    mm = _regressions_media_manager()
    mm.yandex_token = ""
    assert mm._toggle_like() is False

    mm = _regressions_media_manager()
    original_state = mm.last_state
    mm._request_with_retry = MagicMock(return_value=SimpleNamespace(status_code=200))
    assert mm._toggle_like() is True
    assert original_state["is_liked"] is False
    assert mm.last_state["is_liked"] is True


def test_resolve_catalog_track_handles_null_fields_and_missing_id():
    from core.media_catalog import resolve_catalog_track

    resp_null = SimpleNamespace(status_code=200, json=lambda: {"result": None})
    title, artist, tid, is_liked, cover = resolve_catalog_track(
        "Song", "Artist", 120.0,
        request=lambda *a, **kw: resp_null,
        get_headers=dict,
        snapshot_likes=lambda: set(),
    )
    assert (title, artist, tid, is_liked, cover) == ("Song", "Artist", None, False, None)

    resp_no_id = SimpleNamespace(
        status_code=200,
        json=lambda: {"result": {"tracks": {"results": [{"title": "Song", "artists": [{"name": "Artist"}], "durationMs": 120000}]}}},
    )
    title, artist, tid, is_liked, cover = resolve_catalog_track(
        "Song", "Artist", 120.0,
        request=lambda *a, **kw: resp_no_id,
        get_headers=dict,
        snapshot_likes=lambda: {"None"},
    )
    assert tid is None
    assert is_liked is False


def test_media_manager_poll_step_offloads_on_status_change_to_thread():
    import asyncio

    mm = _new_bare_manager()
    observed_threads = []

    def callback(state):
        observed_threads.append(threading.get_ident())

    mm.on_status_change = callback

    async def fake_get_state():
        return {"active": True, "title": "Track", "artist": "Artist", "is_playing": True}

    mm.get_current_state = fake_get_state

    async def run():
        loop_tid = threading.get_ident()
        await mm._poll_step(force=True)
        return loop_tid

    loop_tid = asyncio.run(run())
    assert len(observed_threads) == 1
    assert observed_threads[0] != loop_tid


def test_media_commands_zero_end_time_and_null_delta_and_catalog_non_dict():
    import asyncio
    from datetime import timedelta

    from core.media_catalog import resolve_catalog_track
    from core.media_commands import execute_session_command

    timeline = MagicMock()
    timeline.position = timedelta(0)
    timeline.end_time = timedelta(0)
    session = MagicMock()
    session.get_timeline_properties.return_value = timeline
    recorded = []

    async def fake_seek(pos):
        recorded.append(pos)
        return True

    session.try_change_playback_position_async = fake_seek
    assert asyncio.run(execute_session_command("seek", session, delta=None)) is True
    assert recorded == [timedelta(0)]

    assert resolve_catalog_track(
        "Song",
        "Artist",
        0.0,
        request=lambda *_a, **_kw: MagicMock(
            status_code=200,
            json=lambda: {"result": {"tracks": {"results": [None, "bad"]}}},
        ),
        get_headers=dict,
        snapshot_likes=lambda: set(),
    ) == ("Song", "Artist", None, False, None)


def test_media_manager_schedule_coro_safe_when_loop_cleared():
    import pytest

    mm = _new_bare_manager(
        _loop=None,
        _stop_event=threading.Event(),
        _http_session=MagicMock(),
    )

    assert mm.execute_command("next") is False
    mm.trigger_poll()
    mm.stop()
    with pytest.raises(RuntimeError, match="stopped"):
        mm._request_with_retry("get", "https://example.invalid")


def test_resolve_catalog_track_does_not_steal_like_from_different_track():
    from core.media_catalog import resolve_catalog_track

    tracks = [
        {
            "id": 1,
            "realId": 1,
            "title": "Test",
            "durationMs": 180_000,
            "artists": [{"name": "Artist"}],
        },
        {
            "id": 2,
            "realId": 2,
            "title": "Test (Live)",
            "durationMs": 260_000,
            "artists": [{"name": "Artist"}],
        },
    ]
    _, _, tid, is_liked, _ = resolve_catalog_track(
        "Test",
        "Artist",
        180.0,
        request=lambda *_a, **_kw: MagicMock(status_code=200, json=lambda: {"result": {"tracks": {"results": tracks}}}),
        get_headers=dict,
        snapshot_likes=lambda: {"2"},
    )
    assert tid == "1"
    assert is_liked is False


def test_media_manager_detects_version_change_by_duration_and_republishes_on_mqtt_reconnect():
    import agent

    mm = MediaManager.__new__(MediaManager)
    mm._lock = threading.Lock()
    mm._last_title = "Same Song"
    mm._last_artist = "Artist"
    mm._last_duration = 180.0
    mm._anchor_time = 0.0
    mm._anchor_pos = 0.0
    mm._last_playing = True
    mm._last_raw_position = 10.0
    mm._resolved_title = "Same Song"
    mm._resolved_artist = "Artist"
    mm.current_track_id = "10"
    mm.current_is_liked = True
    mm.current_cover_url = "https://old.cover/10"
    mm.liked_track_ids = {"10"}
    mm._resolve_track = MagicMock(return_value=("Same Song (Extended)", "Artist", "20", False, "https://new.cover/20"))

    res = asyncio.run(mm._sync_track_metadata_and_clock("Same Song", "Artist", 270.0, 5.0, True))
    mm._resolve_track.assert_called_once_with("Same Song", "Artist", 270.0)
    assert res[3] == "https://new.cover/20"
    assert res[4] is False

    # Reconnect re-publishes cached media snapshot
    published = []
    mm.on_status_change = lambda st: published.append(st)
    mm.last_state = {"title": "Same Song (Extended)", "is_playing": False, "active": True}
    mm.trigger_poll = MagicMock()

    inst = agent.PCControlAgent.__new__(agent.PCControlAgent)
    inst.mqtt_online = False
    inst.media_manager = mm
    inst.publish_status = MagicMock()
    client = MagicMock()
    reason = MagicMock(is_failure=False)
    inst.on_connect(client, None, None, reason, None)
    assert published == [{"title": "Same Song (Extended)", "is_playing": False, "active": True}]
    mm.trigger_poll.assert_called_once()


def test_media_manager_get_current_state_and_control_branches():
    mm = _new_bare_manager(
        _session_manager=object(),
        _last_title="Track",
        _last_artist="Artist",
        _last_duration=180.0,
        _anchor_time=time.time() - 5.0,
        _anchor_pos=10.0,
        _last_playing=True,
        _last_raw_position=10.0,
        _resolved_title="Track",
        _resolved_artist="Artist",
        current_track_id="77",
        current_is_liked=False,
        current_cover_url="https://cover/77",
        liked_track_ids={"77"},
    )
    # Same track, playing advances clock and refreshes liked flag
    res_same = asyncio.run(mm._sync_track_metadata_and_clock("Track", "Artist", 180.0, 12.0, True))
    assert res_same[2] >= 12.0 and res_same[4] is True
    # Paused anchors clock to exact position
    res_paused = asyncio.run(mm._sync_track_metadata_and_clock("Track", "Artist", 180.0, 20.0, False))
    assert res_paused[2] == 20.0

    # get_current_state with no session -> inactive
    async def _mgr():
        return object()

    mm._get_manager = _mgr
    mm._get_target_session = lambda _m: None
    assert asyncio.run(mm.get_current_state())["active"] is False

    # get_current_state with session -> full snapshot
    mm._get_target_session = lambda _m: object()

    async def _snap(_s):
        return ("Yandex.Music", "Track", "Artist", "Album", False, "paused", 20.0, 180.0)

    mm._read_session_snapshot = _snap
    st = asyncio.run(mm.get_current_state())
    assert st["active"] is True and st["album"] == "Album" and st["position"] == 20.0

    # get_current_state exception clears _session_manager and returns error
    async def _boom():
        raise RuntimeError("winrt dead")

    mm._get_manager = _boom
    err_st = asyncio.run(mm.get_current_state())
    assert err_st["active"] is False and "winrt dead" in err_st["error"] and mm._session_manager is None

    # _execute_control_async toggle_like + error path
    mm._toggle_like = lambda: True
    assert asyncio.run(mm._execute_control_async("toggle_like")) is True
    assert asyncio.run(mm._execute_control_async("play")) is False
