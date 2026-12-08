import asyncio
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from core.media_manager import MediaManager
from vds_bot.telegram_ui import TelegramBotApi


class TestMediaPlayerUI(unittest.TestCase):
    def setUp(self):
        self.ui = TelegramBotApi("dummy_token")

    def test_player_card_text_with_emojis(self):
        state = {
            "active": True,
            "title": "Meant To Be X Lucky Number 3",
            "artist": "Virtuals",
            "position": 75.0,
            "duration": 255.0,
            "is_playing": True,
            "emoji_ids": ["111", "222", "333", "444"],
            "ui_icons": {
                "tag_note": "555",
                "tag_artist": "666",
                "tag_status_play": "777",
            }
        }
        text = self.ui.player_card_text(state)
        # Check that 2x2 custom emoji cover grid is not in text (cover sent as photo)
        self.assertNotIn('<tg-emoji emoji-id="111">⬛</tg-emoji>', text)
        self.assertNotIn('<tg-emoji emoji-id="333">⬛</tg-emoji>', text)
        # Check track title and artist
        self.assertIn("<b>Meant To Be X Lucky Number 3</b>", text)
        self.assertIn("<i>Virtuals</i>", text)
        # Check timeline formatted (+2s latency compensation: 75s+2s=77s -> 01:17)
        self.assertIn("01:17", text)
        self.assertIn('<tg-emoji emoji-id="5330193051585391352">⚪</tg-emoji>', text)

    def test_player_card_with_artist_avatar_and_white_icon(self):
        state = {
            "active": True,
            "title": "Numb",
            "artist": "Linkin Park",
            "position": 30.0,
            "duration": 185.0,
            "is_playing": True,
            "artist_avatar_id": "999999",
            "ui_icons": {
                "btn_play": "10",
                "btn_pause": "11",
                "tag_status_play": "777",
            }
        }
        text = self.ui.player_card_text(state)
        # Verify artist avatar emoji is rendered
        self.assertIn('<tg-emoji emoji-id="999999">👤</tg-emoji>', text)
        # Verify white btn_play emoji is used instead of colored tag_status_play
        self.assertIn('<tg-emoji emoji-id="10">▶️</tg-emoji>', text)


    def test_player_card_markup_styles_and_icons(self):
        state = {
            "active": True,
            "is_playing": True,
            "ui_icons": {
                "btn_play": "10",
                "btn_pause": "11",
                "btn_fwd10": "12",
                "btn_back10": "13",
                "btn_prev": "14",
                "btn_next": "15",
                "btn_wave": "16",
            }
        }
        markup = self.ui.player_card_markup(state)
        rows = markup["inline_keyboard"]
        self.assertEqual(len(rows), 3)  # Exactly 3 rows: controls, navigation, like

        # Row 1: back10, pause (primary blue), fwd10
        r1 = rows[0]
        self.assertEqual(len(r1), 3)
        self.assertEqual(r1[0]["text"], "10с")
        self.assertEqual(r1[0]["icon_custom_emoji_id"], "13")
        self.assertEqual(r1[1]["text"], "Пауза")
        self.assertEqual(r1[1]["style"], "primary")
        self.assertEqual(r1[1]["icon_custom_emoji_id"], "11")
        self.assertEqual(r1[2]["text"], "10с")
        self.assertEqual(r1[2]["icon_custom_emoji_id"], "12")

        # Row 2: prev, wave (success green), next (3 buttons)
        r2 = rows[1]
        self.assertEqual(len(r2), 3)
        self.assertEqual(r2[0]["text"], "Пред")
        self.assertEqual(r2[0]["icon_custom_emoji_id"], "14")
        self.assertEqual(r2[1]["text"], "Волна")
        self.assertEqual(r2[1]["style"], "success")
        self.assertEqual(r2[1]["icon_custom_emoji_id"], "16")
        self.assertEqual(r2[2]["text"], "След")
        self.assertEqual(r2[2]["icon_custom_emoji_id"], "15")

        # Row 3: like button alone (no duplicate emoji in text)
        r3 = rows[2]
        self.assertEqual(len(r3), 1)
        self.assertEqual(r3[0]["text"], "В избранное")
        self.assertEqual(r3[0]["callback_data"], "player_toggle_like")

    def test_player_card_paused_state(self):
        state = {
            "active": True,
            "is_playing": False,
            "ui_icons": {"btn_play": "10"}
        }
        markup = self.ui.player_card_markup(state)
        # Button should show 'Плей' when paused
        self.assertEqual(markup["inline_keyboard"][0][1]["text"], "Плей")
    def test_settings_menu_has_activity(self):
        markup = self.ui.settings_menu_markup()
        all_cbs = [btn["callback_data"] for row in markup["inline_keyboard"] for btn in row]
        self.assertIn("menu_activity", all_cbs)

    def test_seek_ticks_conversion(self):
        import asyncio
        from datetime import timedelta

        from core.media_manager import MediaManager

        mm = MediaManager.__new__(MediaManager)
        calls = []

        class FakeSession:
            def get_timeline_properties(self):
                return MagicMock(position=timedelta(seconds=5.5), end_time=timedelta(seconds=120.0))

            async def try_change_playback_position_async(self, value):
                calls.append(value)
                if isinstance(value, timedelta):
                    raise TypeError("expected ticks")
                return True

        mm._get_manager = MagicMock(return_value=asyncio.sleep(0, result=MagicMock()))
        mm._get_target_session = MagicMock(return_value=FakeSession())
        ok = asyncio.run(mm._execute_control_async("seek", delta=10.0))
        self.assertTrue(ok)
        self.assertEqual(calls[0], timedelta(seconds=15.5))
        self.assertEqual(calls[1], 155000000)

    def test_multi_artist_matching_in_resolve_track(self):
        from core.media_manager import MediaManager
        mm = MediaManager.__new__(MediaManager)
        mm._lock = MagicMock()
        mm.yandex_token = "dummy"
        mm.yandex_uid = 123
        mm.liked_track_ids = {"155806688"}
        mm._last_liked_fetch = 9999999999.0
        mm._http_session = MagicMock()

        # Mock Yandex search returning track with list of artists
        fake_track = {
            "id": 155806688,
            "realId": 155806688,
            "title": "idk",
            "artists": [{"name": "седьмоенебо"}, {"name": "sekairotten"}],
            "durationMs": 125340,
            "coverUri": "covers.example.test/track/%%",
        }
        mm._http_session.get.return_value.json.return_value = {
            "tracks": {"results": [fake_track]}
        }

        # Search with comma-separated artists and slight duration difference
        title, artist, tid, is_liked, cover = mm._resolve_track("idk", "седьмоенебо, sekairotten", 130.0)
        self.assertEqual(tid, "155806688")
        self.assertTrue(is_liked)
        self.assertEqual(cover, "https://covers.example.test/track/400x400")

    def test_obsolete_heart_emoji_id_remapped(self):
        from vds_bot.telegram_ui import TelegramBotApi

        ui = TelegramBotApi("dummy")
        # Obsolete heart ID in ui_icons
        state = {
            "active": True,
            "title": "idk",
            "artist": "test",
            "is_playing": True,
            "is_liked": True,
            "ui_icons": {
                "tag_heart_liked": "5330276670303674347",
            }
        }
        markup = ui.player_card_markup(state)
        # Check that like button remapped obsolete ID to 5346267379007530615
        btn_heart = markup["inline_keyboard"][2][0]
        self.assertEqual(btn_heart["icon_custom_emoji_id"], "5346267379007530615")

    def test_unliked_heart_crossed_out(self):
        from vds_bot.monitoring import MonitoringManager
        from vds_bot.telegram_ui import TelegramBotApi

        ui = TelegramBotApi("dummy")
        state = {
            "active": True,
            "title": "sekairotten",
            "artist": "sekairotten",
            "is_playing": True,
            "is_liked": False,
            "ui_icons": {
                "tag_heart_unliked": "5346165399304055198",
            }
        }
        markup = ui.player_card_markup(state)
        btn_heart = markup["inline_keyboard"][2][0]
        self.assertEqual(btn_heart["icon_custom_emoji_id"], "5346165399304055198")
        self.assertEqual(btn_heart["text"], "В избранное")

        # In monitoring dashboard text
        mock_mqtt = MagicMock()
        mock_mqtt.system_status = "online"
        mock_mqtt.system_session = "unlocked"
        mock_mqtt.desktop_status = "online"
        with tempfile.TemporaryDirectory() as tmpdir:
            mm = MonitoringManager(ui, mock_mqtt, history_db_path=Path(tmpdir) / "telemetry.db")
            mm.latest_received_at = 9999999999.0
            mm.latest_telemetry = {"user_active": True}
            text = mm.dashboard_text(state)
        self.assertIn("5346165399304055198", text)
        self.assertIn("💔", text)

    def test_title_match_required_in_resolve_track(self):
        from core.media_manager import MediaManager
        mm = MediaManager.__new__(MediaManager)
        mm._lock = MagicMock()
        mm.yandex_token = "dummy"
        mm.yandex_uid = 123
        mm.liked_track_ids = {"155806688"}  # 'idk' is in likes
        mm._last_liked_fetch = 9999999999.0
        mm._http_session = MagicMock()

        # Mock search returning:
        # 1) 'sekairotten' by 'sekairotten' (not liked)
        # 2) 'idk' by 'седьмоенебо, sekairotten' (liked)
        mm._http_session.get.return_value.json.return_value = {
            "tracks": {
                "results": [
                    {
                        "id": 154887343,
                        "realId": 154887343,
                        "title": "sekairotten",
                        "artists": [{"name": "sekairotten"}],
                        "durationMs": 122000,
                    },
                    {
                        "id": 155806688,
                        "realId": 155806688,
                        "title": "idk",
                        "artists": [{"name": "седьмоенебо"}, {"name": "sekairotten"}],
                        "durationMs": 125340,
                    },
                ]
            }
        }

        # Resolve 'sekairotten' - must NEVER pick 'idk' despite 'idk' being in likes!
        title, artist, tid, is_liked, cover = mm._resolve_track("sekairotten", "sekairotten", 122.0)
        self.assertEqual(title, "sekairotten")
        self.assertEqual(tid, "154887343")
        self.assertFalse(is_liked)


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


def test_media_manager_resolve_track_handles_none_title_and_artist():
    from core.media_manager import MediaManager

    mm = MediaManager.__new__(MediaManager)
    mm._lock = threading.Lock()
    mm._sync_likes_if_needed = lambda: None
    mm.liked_track_ids = set()

    assert mm._resolve_track("Прямой эфир", None)[0] == "Прямой эфир"
    assert mm._resolve_track(None, "Исполнитель")[1] == "Исполнитель"


def test_media_manager_toggle_like_async_thread_offload():
    from core.media_manager import MediaManager

    mm = MediaManager.__new__(MediaManager)
    mm._toggle_like = MagicMock(return_value=True)
    assert asyncio.run(mm._execute_control_async("toggle_like")) is True
    assert mm._toggle_like.called


def test_media_manager_execute_command_toggle_like_nonblocking():
    from core.media_manager import MediaManager

    mm = MediaManager.__new__(MediaManager)
    mm._toggle_like = MagicMock()
    mm.trigger_poll = MagicMock()
    mm._loop = MagicMock()
    mm._loop.is_running.return_value = True

    with patch("asyncio.run_coroutine_threadsafe") as mock_run:
        assert mm.execute_command("toggle_like") is True
        assert mock_run.called
        mock_run.call_args[0][0].close()


def test_media_manager_toggle_like_updates_liked_set_under_lock():
    from core.media_manager import MediaManager

    mm = MediaManager.__new__(MediaManager)
    mm.current_is_liked = False
    mm.current_track_id = 999
    mm.yandex_uid = "12345"
    mm.yandex_token = "fake_token"
    mm.liked_track_ids = set()
    mm._lock = MagicMock()
    mm._lock.__enter__ = MagicMock()
    mm._lock.__exit__ = MagicMock()
    mm._resolve_cache = {}
    mm._last_title = None

    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mm._http_session = MagicMock()
    mm._http_session.post.return_value = mock_resp

    mm._toggle_like()
    assert mm._lock.__enter__.called
    assert "999" in mm.liked_track_ids


def test_media_manager_resolve_track_tolerates_null_metadata():
    from core.media_manager import MediaManager

    mgr = MediaManager.__new__(MediaManager)
    mgr._lock = threading.Lock()
    mgr._last_title = "Test Song"
    mgr._last_artist = "Test Artist"
    mgr._last_duration = 180.0
    mgr._last_liked_fetch = 0.0
    mgr._resolve_cache = {}
    mgr.liked_track_ids = {"liked-99"}
    mgr._get_yandex_headers = MagicMock(return_value={})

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
    from core.media_manager import MediaManager

    mgr = MediaManager.__new__(MediaManager)
    mock_session = MagicMock()
    mock_session.get.side_effect = OSError(10049, "The requested address is not valid in its context")
    mgr._http_session = mock_session

    fallback_session = MagicMock()
    fallback_session.get.return_value = MagicMock(status_code=200)

    with patch("requests.Session", return_value=fallback_session):
        res = mgr._request_with_retry("GET", "https://api.music.yandex.net/test")
        assert res.status_code == 200
        assert mgr._http_session == fallback_session


def test_player_manager_failed_cover_prevents_card_recreation_loop():
    from vds_bot.bot import PcControlBotApp
    from vds_bot.player_manager import PlayerManager

    bot = PcControlBotApp.create_for_tests(
        ui=MagicMock(),
        allowed_user_id=12345,
        active_player_business_connection_id=None,
        active_player_is_photo=False,
        active_player_cover_url=None,
        failed_cover_url=None,
    )
    bot.save_state = lambda: None
    player = PlayerManager(bot)

    chat_id = 12345
    broken_url = "https://example.com/broken_cover.jpg"
    data = {
        "title": "Test Track",
        "artist": "Test Artist",
        "cover_url": broken_url,
        "is_playing": True,
    }

    bot.ui.send_photo.return_value = None
    bot.ui.send_message.return_value = {"message_id": 999}
    bot.ui.player_card_markup.return_value = {}
    bot.ui.player_card_caption.return_value = "Caption"
    bot.ui.player_card_text.return_value = "Text"

    res = player.send_player_card(chat_id, data)
    assert res == {"message_id": 999}
    assert bot.active_player_message_id == 999
    assert bot.active_player_is_photo is False
    assert bot.failed_cover_url == broken_url

    bot.ui.send_photo.reset_mock()
    bot.ui.send_message.reset_mock()
    bot.ui.delete_message.reset_mock()

    with patch.object(player, "send_player_card") as mock_send_card:
        player.render_and_send_player(chat_id, 999, data)
        assert mock_send_card.call_count == 0

    new_data = dict(data, cover_url="https://example.com/new_cover.jpg")
    with patch.object(player, "send_player_card") as mock_send_card:
        player.render_and_send_player(chat_id, 999, new_data)
        assert mock_send_card.call_count == 1


def test_media_manager_concurrent_oserror_recreates_http_session_once():
    from core.media_manager import MediaManager

    mgr = MediaManager.__new__(MediaManager)
    mgr._session_lock = threading.Lock()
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
    from core.media_manager import MediaManager

    mgr = MediaManager.__new__(MediaManager)
    mgr._lock = threading.Lock()
    mgr._session_lock = threading.Lock()
    mgr.yandex_token = "dummy"
    mgr.yandex_uid = 123
    mgr.liked_track_ids = {str(i) for i in range(200)}
    mgr._last_liked_fetch = time.time()
    mgr._resolve_cache = {}
    mgr._http_session = MagicMock()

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
            for j in range(15):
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
    from core.media_manager import MediaManager

    mgr = MediaManager.__new__(MediaManager)
    mgr._lock = threading.RLock()
    mgr._session_lock = threading.Lock()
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
    from core.media_manager import MediaManager

    mgr = MediaManager.__new__(MediaManager)
    mgr._lock = threading.RLock()
    mgr._session_lock = threading.Lock()
    mgr.yandex_uid = "42"
    mgr.yandex_token = "tok"
    mgr.liked_track_ids = set()
    mgr.current_track_id = "777"
    mgr.current_is_liked = False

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


if __name__ == "__main__":
    unittest.main()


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
    from core.media_manager import MediaManager
    mm = MediaManager.__new__(MediaManager)
    mm.current_track_id = None
    mm.current_is_liked = True
    mm._resolve_track = MagicMock(return_value=(None, None, None, False))
    mm._sync_lock = threading.RLock()
    mm._state_lock = threading.RLock()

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
        get_headers=lambda: {},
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
        get_headers=lambda: {},
        snapshot_likes=lambda: {"None"},
    )
    assert tid is None
    assert is_liked is False


def test_player_card_caption_escapes_before_truncating_and_handles_nan():
    from vds_bot.ui_templates import UiTemplatesMixin

    tmpl = UiTemplatesMixin()
    state = {
        "active": True,
        "title": '&<>' * 120,
        "artist": '"Artist"' * 60,
        "position": float("nan"),
        "duration": float("inf"),
        "is_playing": True,
    }
    cap = tmpl.player_card_caption(state)
    assert len(cap) <= 1024
    assert cap.count("<b>") == cap.count("</b>")
    assert cap.count("<i>") == cap.count("</i>")
    assert cap.count("<tg-emoji") == cap.count("</tg-emoji>")


def test_player_router_only_patches_toggled_field_and_resets_photo_flag_on_old_card():
    from vds_bot.routers.player_router import route_player_callback

    app = MagicMock()
    app.allowed_user_id = 123
    app.player_edit_lock = None
    app.active_player_message_id = 999
    app.active_player_is_photo = True
    app.active_player_cover_url = "https://img/old.jpg"
    app.latest_media_state = {"active": True, "title": "Old Track", "is_playing": False}

    def send_cmd(action, **kw):
        app.latest_media_state = {"active": True, "title": "New Track", "is_playing": False}
        return True

    app.mqtt.send_media_command.side_effect = send_cmd
    assert route_player_callback(app, "player_toggle_play", 123, 555, "cb1") is True
    assert app.active_player_is_photo is False
    assert app.latest_media_state["title"] == "New Track"
    assert app.latest_media_state["is_playing"] is True
    assert route_player_callback(app, "player_next", 123, 555, "cb2") is True


def test_media_manager_poll_step_offloads_on_status_change_to_thread():
    import asyncio

    mm = MediaManager.__new__(MediaManager)
    mm._lock = threading.Lock()
    mm._get_lock = lambda: mm._lock
    mm.last_state = {}
    mm._last_published_pos = 0.0
    mm._last_published_time = 0.0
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


def test_player_manager_ignores_non_dict_and_guards_cover_url_under_lock():
    from vds_bot.bot import PcControlBotApp

    ui = MagicMock()
    ui.player_card_markup.return_value = {"inline_keyboard": []}
    ui.player_card_caption.return_value = "Caption"
    app = PcControlBotApp.create_for_tests(
        ui=ui,
        mqtt=MagicMock(),
        allowed_user_id=123,
        active_player_message_id=77,
        active_player_chat_id=123,
        active_player_is_photo=True,
        active_player_cover_url="https://old.jpg",
    )

    app.player.handle_media_status_event("not-a-dict")
    ui.edit_message_media.assert_not_called()

    def replace_active_card(*_args, **_kwargs):
        app.active_player_message_id = 88
        app.active_player_cover_url = "https://newer-card.jpg"
        return {"message_id": 77}

    ui.edit_message_media.side_effect = replace_active_card
    app.player.render_and_send_player(123, 77, {"title": "T", "cover_url": "https://stale.jpg"})
    assert app.active_player_cover_url == "https://newer-card.jpg"
