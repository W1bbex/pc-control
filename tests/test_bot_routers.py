"""Domain tests for VDS bot callback/command routers and UI markup/template helpers."""

import json
import re
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from vds_bot.routers.command_router import route_message
from vds_bot.routers.monitoring_router import route_monitoring_callback
from vds_bot.routers.power_router import route_power_callback
from vds_bot.routers.workspace_router import route_workspace_callback
from vds_bot.telegram_client import EMOJI_PREFIX_RE, TelegramBotApi
from vds_bot.ui_markups import UiMarkupsMixin

ROOT_DIR = Path(__file__).resolve().parent.parent


def test_player_cards_tolerate_null_position_and_duration():
    null_state = {
        "active": True,
        "title": "Song",
        "artist": "Artist",
        "position": None,
        "duration": None,
        "is_playing": False,
    }
    from vds_bot.player_ui import player_card_caption, player_card_text

    assert "Song" in player_card_text(null_state)
    assert "Song" in player_card_caption(null_state)



def test_player_card_caption_matches_player_card_text():
    from vds_bot.player_ui import player_card_caption, player_card_text

    state = {"active": True, "title": "Song", "artist": "Artist", "position": 10, "duration": 100}
    assert player_card_caption(state) == player_card_text(state)



def test_edit_message_media_strips_invalid_custom_emoji_fields():
    ui = TelegramBotApi.__new__(TelegramBotApi)
    ui.api_url = "https://api.telegram.org/bot123456:fake"
    ui.session = MagicMock()
    mock_post = MagicMock()
    mock_post.json.return_value = {"ok": True, "result": {}}
    ui.session.post.return_value = mock_post

    dirty_markup = {
        "inline_keyboard": [[
            {"text": "Test", "callback_data": "t", "icon_custom_emoji_id": None}
        ]]
    }
    ui.edit_message_media(12345, 67890, "https://example.com/pic.jpg", reply_markup=dirty_markup)
    called_data = ui.session.post.call_args[1]["data"]
    parsed_markup = json.loads(called_data["reply_markup"])
    btn = parsed_markup["inline_keyboard"][0][0]
    assert "icon_custom_emoji_id" not in btn



def test_telegram_ui_sanitizer_strips_leading_unicode_emojis():
    markup = {
        "inline_keyboard": [
            [
                {"text": "🔮 Профили AG", "style": "primary", "icon_custom_emoji_id": "5348024810905581079", "callback_data": "antigravity_menu"},
                {"text": "⚡ Нажать ESC", "style": "primary", "icon_custom_emoji_id": "5346172035028531557", "callback_data": "press_esc"},
            ],
            [
                {"text": "📊 Активность за день", "style": "primary", "icon_custom_emoji_id": "5330473500064912704", "callback_data": "menu_activity"},
                {"text": "🕶️ Скрытность (Blackout)", "style": "primary", "icon_custom_emoji_id": "5346102804450681939", "callback_data": "stealth_on"},
            ],
        ]
    }
    sanitized = TelegramBotApi._sanitize_reply_markup(markup)
    rows = sanitized["inline_keyboard"]
    assert rows[0][0]["text"] == "Профили AG"
    assert rows[0][0]["icon_custom_emoji_id"] == "5348024810905581079"
    assert rows[0][1]["text"] == "Нажать ESC"
    assert rows[0][1]["icon_custom_emoji_id"] == "5346172035028531557"
    assert rows[1][0]["text"] == "Активность за день"
    assert rows[1][1]["text"] == "Скрытность (Blackout)"



def test_emoji_prefix_regex_strips_unicode_symbols_and_selectors():
    samples = [
        ("🔮 Crystal", "Crystal"),
        ("⚡ Lightning", "Lightning"),
        ("📊 Chart", "Chart"),
        ("✖ Cross", "Cross"),
        ("☀️ Sun", "Sun"),
        ("🕶️ Shades", "Shades"),
        ("🔄 Restart", "Restart"),
        ("⚙️ Gear", "Gear"),
        ("⌨️ ⚡ Double Emoji", "Double Emoji"),
        ("Already Clean", "Already Clean"),
    ]
    for raw, expected in samples:
        assert EMOJI_PREFIX_RE.sub("", raw).strip() == expected



def test_apps_menu_markup_removes_profiles_ag_and_exposes_heal():
    mixin = UiMarkupsMixin()
    markup = mixin.apps_menu_markup()
    keyboard = markup.get("inline_keyboard", [])

    all_button_texts = [btn["text"] for row in keyboard for btn in row if isinstance(btn, dict) and "text" in btn]
    all_callbacks = [btn.get("callback_data") for row in keyboard for btn in row if isinstance(btn, dict)]

    assert not any("профили ag" in t.lower() for t in all_button_texts)
    assert not any("🔮" in t for t in all_button_texts)
    assert "Нажать ESC" in all_button_texts
    assert not any("⚡ нажать esc" in t.lower() for t in all_button_texts)
    assert any("лечение" in t.lower() for t in all_button_texts)
    assert "ag_heal" in all_callbacks



def test_standard_ui_markups_have_no_leading_unicode_emojis():
    emoji_check = re.compile(r"^[\U0001f000-\U0001faff\u2600-\u27bf\u2300-\u23ff\u2b50]")
    mixin = UiMarkupsMixin()
    menus = [
        mixin.apps_menu_markup(),
        mixin.monitoring_menu_markup(),
        mixin.power_menu_markup(session="locked", system_status="online", stealth_active=False),
        mixin.power_menu_markup(session="unlocked", system_status="online", stealth_active=True),
        mixin.stealth_menu_markup(active=True),
        mixin.stealth_menu_markup(active=False),
        __import__("vds_bot.power_ui", fromlist=["emergency_power_off_confirm_markup"]).emergency_power_off_confirm_markup(),
        __import__("vds_bot.antigravity_ui", fromlist=["antigravity_card_markup"]).antigravity_card_markup({"accounts": [{"id": "1", "email": "test@gmail.com", "is_active": True}]}),
    ]

    for m in menus:
        for row in m.get("inline_keyboard", []):
            for btn in row:
                if isinstance(btn, dict) and "text" in btn:
                    assert not emoji_check.search(btn["text"]), f"Raw emoji found in button text: {btn['text']!r}"



def test_antigravity_card_back_button_routes_to_main_menu():
    from vds_bot.antigravity_ui import antigravity_card_markup

    markup = antigravity_card_markup({"accounts": []})
    all_callbacks = [btn.get("callback_data") for row in markup.get("inline_keyboard", []) for btn in row]
    assert "menu" in all_callbacks
    assert "main_menu" not in all_callbacks



def test_antigravity_card_wraps_tg_emoji_and_handles_nulls():
    from vds_bot.antigravity_ui import antigravity_card_text

    null_data = {
        "accounts": [
            {"email": None, "name": None, "is_active": True},
            {"email": None, "name": None, "is_active": False},
        ],
        "active": {"email": None, "name": None, "reset_time": None},
        "is_running": False,
    }
    card = antigravity_card_text(null_data)
    assert "Antigravity · Аккаунты и квоты" in card
    assert "Без имени" in card or "—" in card
    if "<tg-emoji" in card:
        assert "></tg-emoji>" not in card



def test_main_menu_markup_shows_shutdown_when_online_unlocked():
    class Ui(UiMarkupsMixin):
        pass

    ui = Ui()
    markup = ui.main_menu_markup(pc_state="READY", session="unlocked", system_status="online")
    flat_buttons = [btn for row in markup["inline_keyboard"] for btn in row]
    assert any(b.get("callback_data") == "shutdown_pc" for b in flat_buttons)



def test_reboot_menu_markup_returns_valid_2d_keyboard():
    from vds_bot.power_ui import reboot_menu_markup

    ui = TelegramBotApi("123:test_token")
    keyboard = reboot_menu_markup(ui.templates.back_button).get("inline_keyboard", [])
    assert isinstance(keyboard, list)
    for row in keyboard:
        assert isinstance(row, list)
        for btn in row:
            assert isinstance(btn, dict)
            assert "text" in btn and "callback_data" in btn



def test_workspace_router_offline_fallback_returns_2d_keyboard():
    app = MagicMock()
    app.mqtt.health.evaluate_pc_state.return_value = MagicMock(state="OFFLINE", label="Выключен", reason="ПК выключен")
    app.ui.templates.workspace_vpn_choice_markup = TelegramBotApi("123:test_token").templates.workspace_vpn_choice_markup

    route_workspace_callback(
        app=app,
        data="workspace_start_direct",
        chat_id=12345,
        message_id=99,
        callback_id="cb_test",
    )
    assert app.ui.send_message.called
    sent_args, sent_kwargs = app.ui.send_message.call_args
    markup = sent_kwargs.get("reply_markup") or sent_args[2]
    keyboard = markup.get("inline_keyboard", [])
    assert len(keyboard) == 2
    assert [button["callback_data"] for button in keyboard[0]] == ["power_start:incy", "power_start:happ"]
    for row in keyboard:
        assert isinstance(row, list)
        for btn in row:
            assert isinstance(btn, dict) and "text" in btn



def test_workspace_router_escapes_html_in_state_message():
    app = MagicMock()
    app.monitoring.telemetry_age = MagicMock(return_value=5.0)
    pc_state = MagicMock()
    pc_state.session_status = "locked"
    pc_state.state = "OFFLINE"
    pc_state.label = "Bad <Tag> & Label"
    pc_state.reason = "Crash <Error>"
    app.mqtt.health.evaluate_pc_state = MagicMock(return_value=pc_state)
    app.ui.templates.back_button = MagicMock(return_value=[])

    assert route_workspace_callback(app, "game_start_direct", chat_id=123, message_id=456, callback_id="cb_1") is True
    sent_text = app.ui.send_message.call_args[0][1]
    assert "&lt;Tag&gt;" in sent_text
    assert "&amp;" in sent_text
    assert "<Tag>" not in sent_text
    assert "<Error>" not in sent_text



def test_power_router_rejects_power_on_when_esp_offline():
    app = MagicMock()
    app.mqtt.health.evaluate_pc_state.return_value = MagicMock(state="OFFLINE")
    app.mqtt.system_status = "offline"
    app.mqtt.desktop_status = "offline"
    app.mqtt.esp_status = "offline"

    assert route_power_callback(app=app, data="power_on", chat_id=12345, message_id=99, callback_id="cb_power") is True
    app.ui.answer_callback.assert_called_with("cb_power", "❌ Модуль питания (ESP8266) не в сети!", alert=True)
    app.power_flow.start_power_on.assert_not_called()



def test_monitoring_router_sends_history_chart_with_png_filename():
    app = MagicMock()
    app.monitoring = MagicMock()
    app.monitoring.history.render_chart.return_value = (b"\x89PNG\r\n\x1a\nfake", 10)

    with patch("vds_bot.routers.monitoring_router.threading.Thread") as mock_thread:
        route_monitoring_callback(app, "history:24h", 12345, 999, "cb_id")
        thread_target = mock_thread.call_args[1]["target"]
        thread_target()

        assert app.ui.send_photo.called
        assert app.ui.send_photo.call_args[1].get("filename") == "chart.png"



def test_command_router_esc_requires_slash_command_token():
    app = MagicMock()
    app.allowed_user_id = 12345
    app.mqtt.desktop_status = "online"
    app.mqtt.publish_desktop_action.return_value = "cmd-esc-1"

    route_message(app, {"chat": {"id": 12345, "type": "private"}, "from": {"id": 12345}, "text": "escape from tarkov"})
    assert not app.mqtt.publish_desktop_action.called

    route_message(app, {"chat": {"id": 12345, "type": "private"}, "from": {"id": 12345}, "text": "/esc ²"})
    assert not app.mqtt.publish_desktop_action.called
    assert "от 1 до 20" in app.ui.send_message.call_args[0][1]

    route_message(app, {"chat": {"id": 12345, "type": "private"}, "from": {"id": 12345}, "text": "/esc 3"})
    assert app.mqtt.publish_desktop_action.called
    assert app.mqtt.publish_desktop_action.call_args[0][1] == {"count": 3}

    app.mqtt.publish_desktop_action.reset_mock()
    app.mqtt.desktop_status = "offline"
    route_message(app, {"chat": {"id": 12345, "type": "private"}, "from": {"id": 12345}, "text": "/esc 2"})
    assert not app.mqtt.publish_desktop_action.called
    assert "не в сети" in app.ui.send_message.call_args[0][1]

    app.mqtt.desktop_status = "online"
    app.mqtt.publish_desktop_action.return_value = None
    route_message(app, {"chat": {"id": 12345, "type": "private"}, "from": {"id": 12345}, "text": "/esc 2"})
    assert "MQTT недоступен" in app.ui.send_message.call_args[0][1]



def test_command_router_scheduled_shutdown_preempts_console_input():
    app = MagicMock()
    app.allowed_user_id = 12345
    app.shutdown.awaiting_time_chat_id = 12345
    app.console_state.active_chat_id = 12345
    app.console_state.target = "host"
    app.console_state.shell = "powershell"

    route_message(app, {"chat": {"id": 12345}, "from": {"id": 12345}, "text": "23:45", "message_id": 99})
    assert app.scheduler.show_shutdown_schedule_confirmation.called
    assert not app.console.execute_console_command.called



def test_command_router_plain_shutdown_opens_shutdown_menu():
    app = MagicMock()
    app.ui.templates.shutdown_menu_markup.return_value = {"inline_keyboard": []}
    app.shutdown.scheduled_ts = None
    app.shutdown.awaiting_time_chat_id = None
    app.active_stealth_card = None
    app.allowed_user_id = 12345
    app.console_state.active_chat_id = None

    route_message(app, {"chat": {"id": 12345}, "text": "/shutdown", "message_id": 42})
    app.ui.send_message.assert_called_once()
    assert "Выключение ПК" in app.ui.send_message.call_args[0][1]



def test_command_router_ignores_messages_missing_chat_dict():
    app = MagicMock()
    route_message(app, {})
    assert not app.ui.send_message.called
    route_message(app, {"chat": None})
    assert not app.ui.send_message.called
    route_message(app, {"chat": {}})
    assert not app.ui.send_message.called



def test_command_router_handles_antigravity_command():
    app = MagicMock()
    app.allowed_user_id = 12345
    app.ui = MagicMock()
    app.player_state.latest_media = None
    app.latest_antigravity_data = None
    app.mqtt = MagicMock()
    app.mqtt.desktop_status = "offline"
    route_message(app, {"chat": {"id": 12345, "type": "private"}, "from": {"id": 12345}, "text": "/antigravity"})
    app.ui.send_message.assert_called_once()
    args, kwargs = app.ui.send_message.call_args
    assert args[0] == 12345
    assert "не в сети" in args[1].lower()
    assert "reply_markup" in kwargs



def test_command_router_cancels_shutdown_time_input():
    app = MagicMock()
    app.allowed_user_id = 123
    app.shutdown.awaiting_time_chat_id = 123
    app._main_menu_markup = MagicMock(return_value={})

    route_message(app, {"chat": {"id": 123}, "text": "отмена", "from": {"id": 123}})
    assert app.shutdown.awaiting_time_chat_id is None
    app.ui.send_message.assert_called_with(123, "Ввод времени отменён.", reply_markup={})


@pytest.mark.parametrize("callback_data", ["game_start_direct", "workspace_start_direct"])
def test_workspace_router_degraded_back_markup_is_inline_keyboard(callback_data):
    from vds_bot.health_engine import PCState
    from vds_bot.routers.workspace_router import route_workspace_callback
    from vds_bot.ui_templates import UiTemplatesMixin

    app = MagicMock()
    app.ui.templates = UiTemplatesMixin()
    app.mqtt.health.evaluate_pc_state.return_value = MagicMock(
        state=PCState.DEGRADED,
        system_status="offline",
        session_status="unlocked",
        label="Ограниченно",
        reason="Системный агент недоступен",
    )
    assert route_workspace_callback(app, callback_data, 123, 55, "cb-deg") is True
    markup = app.ui.send_message.call_args.kwargs["reply_markup"]
    assert isinstance(markup, dict) and isinstance(markup.get("inline_keyboard"), list)
    assert markup["inline_keyboard"][0][0]["callback_data"] == "menu"



