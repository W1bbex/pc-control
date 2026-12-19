"""Domain tests for Telegram media player UI templates, PlayerManager, and player_router."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from vds_bot.player_ui import player_card_caption, player_card_markup, player_card_text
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
        text = player_card_text(state)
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
        text = player_card_text(state)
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
        markup = player_card_markup(state)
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
        markup = player_card_markup(state)
        # Button should show 'Плей' when paused
        self.assertEqual(markup["inline_keyboard"][0][1]["text"], "Плей")
    def test_settings_menu_has_activity(self):
        markup = self.ui.templates.settings_menu_markup()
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
        mm._session_lock = MagicMock()
        mm._stopped = False
        mm._resolve_cache = {}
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
        markup = player_card_markup(state)
        # Check that like button remapped obsolete ID to 5346267379007530615
        btn_heart = markup["inline_keyboard"][2][0]
        self.assertEqual(btn_heart["icon_custom_emoji_id"], "5346267379007530615")

    def test_unliked_heart_crossed_out(self):
        from vds_bot.monitoring import MonitoringManager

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
        markup = player_card_markup(state)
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
        mm._session_lock = MagicMock()
        mm._stopped = False
        mm._resolve_cache = {}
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


def test_player_manager_failed_cover_prevents_card_recreation_loop():
    from vds_bot.bot import PcControlBotApp
    from vds_bot.bot_state import PlayerCardState
    from vds_bot.player_manager import PlayerManager

    bot = PcControlBotApp.create_for_tests(
        ui=MagicMock(),
        allowed_user_id=12345,
        player_state=PlayerCardState(
            business_connection_id=None,
            is_photo=False,
            cover_url=None,
        ),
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
    bot.ui.templates.player_card_markup.return_value = {}
    bot.ui.templates.player_card_caption.return_value = "Caption"
    bot.ui.templates.player_card_text.return_value = "Text"

    res = player.send_player_card(chat_id, data)
    assert res == {"message_id": 999}
    assert bot.player_state.message_id == 999
    assert bot.player_state.is_photo is False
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


def test_player_card_caption_escapes_before_truncating_and_handles_nan():
    state = {
        "active": True,
        "title": '&<>' * 120,
        "artist": '"Artist"' * 60,
        "position": float("nan"),
        "duration": float("inf"),
        "is_playing": True,
    }
    cap = player_card_caption(state)
    assert len(cap) <= 1024
    assert cap.count("<b>") == cap.count("</b>")
    assert cap.count("<i>") == cap.count("</i>")
    assert cap.count("<tg-emoji") == cap.count("</tg-emoji>")


def test_player_router_only_patches_toggled_field_and_resets_photo_flag_on_old_card():
    from vds_bot.bot_state import PlayerCardState
    from vds_bot.routers.player_router import route_player_callback

    app = MagicMock()
    app.allowed_user_id = 123
    app.player_state = PlayerCardState(
        message_id=999,
        is_photo=True,
        cover_url="https://img/old.jpg",
        latest_media={"active": True, "title": "Old Track", "is_playing": False},
    )

    def send_cmd(action, **kw):
        app.player_state.latest_media = {"active": True, "title": "New Track", "is_playing": False}
        return True

    app.mqtt.send_media_command.side_effect = send_cmd
    assert route_player_callback(app, "player_toggle_play", 123, 555, "cb1") is True
    assert app.player_state.is_photo is False
    assert app.player_state.latest_media["title"] == "New Track"
    assert app.player_state.latest_media["is_playing"] is True
    assert route_player_callback(app, "player_next", 123, 555, "cb2") is True


def test_player_manager_ignores_non_dict_and_guards_cover_url_under_lock():
    from vds_bot.bot import PcControlBotApp
    from vds_bot.bot_state import PlayerCardState

    ui = MagicMock()
    ui.templates.player_card_markup.return_value = {"inline_keyboard": []}
    ui.templates.player_card_caption.return_value = "Caption"
    app = PcControlBotApp.create_for_tests(
        ui=ui,
        mqtt=MagicMock(),
        allowed_user_id=123,
        player_state=PlayerCardState(
            message_id=77,
            chat_id=123,
            is_photo=True,
            cover_url="https://old.jpg",
        ),
    )

    app.player.handle_media_status_event("not-a-dict")
    ui.edit_message_media.assert_not_called()

    def replace_active_card(*_args, **_kwargs):
        app.player_state.message_id = 88
        app.player_state.cover_url = "https://newer-card.jpg"
        return {"message_id": 77}

    ui.edit_message_media.side_effect = replace_active_card
    app.player.render_and_send_player(123, 77, {"title": "T", "cover_url": "https://stale.jpg"})
    assert app.player_state.cover_url == "https://newer-card.jpg"


def test_delete_old_player_card_preserves_id_on_failure_and_updates_replaced_text_card_id():
    """Verify failed deletion keeps old card tracking and fallback replacement updates active_player_message_id."""
    from vds_bot.bot import PcControlBotApp
    from vds_bot.bot_state import PlayerCardState

    ui = MagicMock()
    ui.delete_message.return_value = False
    ui.templates.player_card_markup.return_value = {"inline_keyboard": []}
    ui.templates.player_card_text.return_value = "Updated Player"
    ui.send_message.return_value = {"message_id": 902}

    app = PcControlBotApp.create_for_tests(
        ui=ui,
        mqtt=MagicMock(),
        allowed_user_id=123,
        player_state=PlayerCardState(message_id=901, chat_id=123, is_photo=False),
    )
    app.save_state = MagicMock()

    assert app.player.delete_old_player_card() is False
    assert app.player_state.message_id == 901

    app.player.render_and_send_player(123, 901, {"active": True, "title": "New Song"})
    assert app.player_state.message_id == 902
    assert app.save_state.called
