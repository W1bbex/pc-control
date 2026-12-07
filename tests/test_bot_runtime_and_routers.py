"""Tests for PcControlBotApp lockfile, polling resilience, Telegram UI sanitization, routers, history, backup, and deploy manifest."""

import json
import os
import re
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import psutil

import scripts.auto_backup as auto_backup
import scripts.deploy_vds as deploy_vds
import vds_bot.bot as bot_mod
from vds_bot.bot import PcControlBotApp
from vds_bot.health_engine import PCState
from vds_bot.history import TelemetryHistory
from vds_bot.physical_button import PhysicalButtonManager
from vds_bot.power_flow import PowerFlowManager, PowerFlowStage
from vds_bot.routers.command_router import route_message
from vds_bot.routers.monitoring_router import route_monitoring_callback
from vds_bot.routers.player_router import route_player_callback
from vds_bot.routers.power_router import route_power_callback
from vds_bot.routers.workspace_router import route_workspace_callback
from vds_bot.telegram_ui import EMOJI_PREFIX_RE, TelegramBotApi
from vds_bot.ui_markups import UiMarkupsMixin
from vds_bot.ui_templates import UiTemplatesMixin

ROOT_DIR = Path(__file__).resolve().parent.parent


def test_bot_single_instance_lock_creates_and_releases_file(tmp_path, monkeypatch):
    lock_file = tmp_path / "bot.lock"
    monkeypatch.setattr(bot_mod, "LOCK_PATH", lock_file)

    app = PcControlBotApp.create_for_tests()
    app._acquire_lock()
    assert lock_file.exists()
    assert lock_file.read_text(encoding="utf-8").strip() == str(os.getpid())

    app._release_lock()
    app2 = PcControlBotApp.create_for_tests()
    app2._acquire_lock()
    assert lock_file.read_text(encoding="utf-8").strip() == str(os.getpid())
    app2._release_lock()


def test_bot_acquire_lock_overwrites_pid_owned_by_unrelated_process(tmp_path, monkeypatch):
    lock_file = tmp_path / "bot.lock"
    lock_file.write_text("99999", encoding="utf-8")
    monkeypatch.setattr(bot_mod, "LOCK_PATH", lock_file)

    bot = PcControlBotApp.create_for_tests()
    mock_proc = MagicMock()
    mock_proc.name.return_value = "redis-server"
    mock_proc.cmdline.return_value = ["/usr/bin/redis-server"]

    with patch("psutil.pid_exists", return_value=True), \
         patch("psutil.Process", return_value=mock_proc), \
         patch("sys.exit") as mock_exit:
        bot._acquire_lock()
        assert not mock_exit.called
        assert lock_file.read_text(encoding="utf-8") == str(os.getpid())


def test_bot_acquire_lock_recovers_when_stale_pid_disappears(tmp_path, monkeypatch):
    lock_file = tmp_path / "bot.lock"
    lock_file.write_text("999999", encoding="utf-8")
    monkeypatch.setattr(bot_mod, "LOCK_PATH", lock_file)

    app = PcControlBotApp.create_for_tests()
    with patch("psutil.pid_exists", return_value=True), \
         patch("psutil.Process", side_effect=psutil.NoSuchProcess(999999)):
        app._acquire_lock()
        assert lock_file.read_text(encoding="utf-8").strip() == str(os.getpid())


def test_bot_register_commands_registers_all_slash_commands():
    app = PcControlBotApp.create_for_tests(ui=MagicMock())

    app.register_commands()
    assert app.ui.call.called
    call_args = app.ui.call.call_args
    assert call_args[0][0] == "setMyCommands"
    registered_cmds = [c["command"] for c in call_args[0][1]["commands"]]
    for expected in ("menu", "player", "stealth", "activity", "antigravity", "esc", "console", "cmd", "ps", "shutdown", "start"):
        assert expected in registered_cmds


def test_bot_uses_dedicated_polling_session_without_unused_base64():
    import requests

    import vds_bot.bot as bot_mod

    assert not hasattr(bot_mod, "base64")
    ui_mock = MagicMock()
    ui_mock.session = requests.Session()
    app = PcControlBotApp.create_for_tests(ui=ui_mock)
    app.polling_session = requests.Session()
    app.save_state = MagicMock()
    app.handle_update = MagicMock()
    try:
        mock_res = MagicMock(status_code=200)
        mock_res.json.return_value = {"ok": True, "result": []}
        with patch.object(app.polling_session, "post", return_value=mock_res) as post_mock:
            app.poll_updates()
        assert app.polling_session is not app.ui.session
        post_mock.assert_called_once()
        app.ui.session.post.assert_not_called() if hasattr(app.ui.session.post, "assert_not_called") else None
    finally:
        app.ui.session.close()
        app.polling_session.close()


def test_poll_updates_continues_remaining_updates_after_exception():
    app = PcControlBotApp.create_for_tests(offset=100)
    app.polling_session = MagicMock()
    app.save_state = MagicMock()

    fake_updates = [
        {"update_id": 100, "message": {"text": "bad"}},
        {"update_id": 101, "message": {"text": "good"}},
    ]
    app.polling_session.post.return_value.status_code = 200
    app.polling_session.post.return_value.json.return_value = {"ok": True, "result": fake_updates}

    processed = []

    def fake_handle_message(msg):
        if msg.get("text") == "bad":
            raise ValueError("Boom!")
        processed.append(msg.get("text"))

    app.handle_message = fake_handle_message
    app.poll_updates()

    assert processed == ["good"]
    assert app.offset == 102
    assert app.save_state.called


def test_bot_ignores_group_commands_from_unauthorized_users():
    bot = PcControlBotApp.create_for_tests(ui=MagicMock(), mqtt=MagicMock(), latest_media_state=None)
    bot.player.send_player_card = MagicMock()

    bot.handle_message({
        "chat": {"id": -100999999, "type": "supergroup"},
        "from": {"id": 9999999},
        "text": "/player",
    })
    bot.player.send_player_card.assert_not_called()


def test_bot_action_callback_does_not_overwrite_current_menu_view(monkeypatch):
    monkeypatch.setattr(bot_mod, "ALLOWED_USER_ID", 12345)
    app = PcControlBotApp.create_for_tests(ui=MagicMock(), allowed_user_id=12345, current_menu_view="main")

    callback = {
        "id": "cb1",
        "from": {"id": 12345},
        "message": {"chat": {"id": 12345}, "message_id": 999},
        "data": "kill_process:5432",
    }
    with patch("vds_bot.bot.route_power_callback", return_value=True):
        app.handle_callback(callback)

    assert app.current_menu_view == "main"


def test_bot_handle_callback_tolerates_none_message(monkeypatch):
    monkeypatch.setattr(bot_mod, "ALLOWED_USER_ID", 12345)
    bot = PcControlBotApp.create_for_tests(
        ui=MagicMock(),
        monitoring=MagicMock(),
        allowed_user_id=12345,
        current_menu_view="menu",
    )
    bot.save_state = MagicMock()
    bot._main_menu_markup = MagicMock(return_value={})

    bot.handle_callback({
        "id": "cb_999",
        "data": "menu",
        "message": None,
        "from": {"id": 12345},
    })
    bot.ui.answer_callback.assert_called_with("cb_999")


def test_scheduler_tick_discards_stale_scheduled_shutdown():
    monitoring = MagicMock()
    monitoring.telemetry_age.return_value = 100.0
    bot = PcControlBotApp.create_for_tests(
        ui=MagicMock(),
        mqtt=MagicMock(),
        monitoring=monitoring,
        scheduled_shutdown_ts=time.time() - 700.0,
        last_dashboard_refresh_at=time.time(),
        dashboard_refresh_interval=60.0,
    )
    bot.save_state = MagicMock()
    bot.scheduler.request_shutdown = MagicMock()

    bot.scheduler.scheduler_tick()
    assert bot.scheduled_shutdown_ts is None
    bot.save_state.assert_called_once()
    bot.scheduler.request_shutdown.assert_not_called()


def test_telegram_ui_configures_http_adapter_and_thread_local_sessions():
    api = TelegramBotApi("123456:FAKE_TOKEN")
    main_session = api.session
    assert "https://" in main_session.adapters
    adapter = main_session.adapters["https://"]
    assert getattr(adapter, "_pool_connections", 0) >= 10
    assert api.session is main_session

    worker_sessions = []

    def _collect():
        worker_sessions.append(api.session)

    t1 = threading.Thread(target=_collect)
    t2 = threading.Thread(target=_collect)
    t1.start()
    t2.start()
    t1.join(timeout=2.0)
    t2.join(timeout=2.0)

    assert len(worker_sessions) == 2
    assert worker_sessions[0] is not worker_sessions[1]
    assert worker_sessions[0] is not main_session
    assert worker_sessions[1] is not main_session

    override = MagicMock()
    api.session = override
    assert api.session is override
    api.session = None
    assert api.session is main_session
    api.close_sessions()


def test_bot_stop_closes_mqtt_and_telegram_sessions():
    app = PcControlBotApp.create_for_tests(ui=MagicMock(), mqtt=MagicMock(), running=True)
    app._release_lock = MagicMock()

    app.stop()
    assert app.running is False
    app.mqtt.stop.assert_called_once()
    app.ui.close_sessions.assert_called_once()
    app._release_lock.assert_called_once()


def test_bot_stop_drains_executor_without_cancelling_futures():
    fake_executor = MagicMock()
    fake_executor._threads = []
    app = PcControlBotApp.create_for_tests(ui=MagicMock(), mqtt=MagicMock(), executor=fake_executor, running=True)
    app._release_lock = MagicMock()

    app.stop()

    fake_executor.shutdown.assert_called_once_with(wait=False, cancel_futures=False)


def test_telegram_ui_sanitize_error_redacts_bot_token():
    ui = TelegramBotApi("123456:SECRET_TEST_TOKEN")
    err_msg = "Failed at https://api.telegram.org/bot123456:SECRET_TEST_TOKEN/sendMessage?chat_id=123"
    sanitized = ui.sanitize_error(err_msg)
    assert "SECRET_TEST_TOKEN" not in sanitized
    assert "[REDACTED_BOT_TOKEN]" in sanitized


def test_telegram_api_call_raw_and_call_redact_token_on_exception():
    fake_token = "9876543210:SECRET_TOKEN_ABCXYZ"
    api = TelegramBotApi(fake_token)

    with patch.object(api.session, "post", side_effect=Exception(f"ConnectionError to https://api.telegram.org/bot{fake_token}/getMe")):
        result = api.call_raw("getMe")
        assert result["ok"] is False
        assert fake_token not in result["description"]
        assert "[REDACTED_BOT_TOKEN]" in result["description"]

    with patch.object(api.session, "post", side_effect=Exception(f"Timeout connecting to /bot{fake_token}/sendMessage")):
        assert api.call("sendMessage", {"chat_id": 123, "text": "test"}) is None


def test_player_cards_tolerate_null_position_and_duration():
    ui = TelegramBotApi("123456:FAKE_TOKEN")
    null_state = {
        "active": True,
        "title": "Song",
        "artist": "Artist",
        "position": None,
        "duration": None,
        "is_playing": False,
    }
    assert "Song" in ui.player_card_text(null_state)
    assert "Song" in ui.player_card_caption(null_state)


def test_player_card_caption_matches_player_card_text():
    ui = UiTemplatesMixin()
    state = {"active": True, "title": "Song", "artist": "Artist", "position": 10, "duration": 100}
    assert ui.player_card_caption(state) == ui.player_card_text(state)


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
        mixin.emergency_power_off_confirm_markup(),
        mixin.antigravity_card_markup({"accounts": [{"id": "1", "email": "test@gmail.com", "is_active": True}]}),
    ]

    for m in menus:
        for row in m.get("inline_keyboard", []):
            for btn in row:
                if isinstance(btn, dict) and "text" in btn:
                    assert not emoji_check.search(btn["text"]), f"Raw emoji found in button text: {btn['text']!r}"


def test_antigravity_card_back_button_routes_to_main_menu():
    ui = UiMarkupsMixin()
    markup = ui.antigravity_card_markup({"accounts": []})
    all_callbacks = [btn.get("callback_data") for row in markup.get("inline_keyboard", []) for btn in row]
    assert "menu" in all_callbacks
    assert "main_menu" not in all_callbacks


def test_antigravity_card_wraps_tg_emoji_and_handles_nulls():
    ui = UiTemplatesMixin()
    null_data = {
        "accounts": [
            {"email": None, "name": None, "is_active": True},
            {"email": None, "name": None, "is_active": False},
        ],
        "active": {"email": None, "name": None, "reset_time": None},
        "is_running": False,
    }
    card = ui.antigravity_card_text(null_data)
    assert "Antigravity • Управление аккаунтами" in card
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


def test_dynamic_main_and_power_menu_buttons_by_pc_state():
    ui = TelegramBotApi("123456:TEST_TOKEN")

    unlocked_bottom = ui.main_menu_markup(session="unlocked")["inline_keyboard"][-1][0]
    assert unlocked_bottom["callback_data"] == "shutdown_pc"
    assert "Выключить" in unlocked_bottom["text"]

    locked_bottom = ui.main_menu_markup(session="locked")["inline_keyboard"][-1][0]
    assert locked_bottom["callback_data"] == "unlock_windows_manual"
    assert "Разблокировать" in locked_bottom["text"]

    login_bottom = ui.main_menu_markup(session="login_screen")["inline_keyboard"][-1][0]
    assert login_bottom["callback_data"] == "unlock_windows_manual"
    assert "Разблокировать" in login_bottom["text"]

    offline_bottom = ui.main_menu_markup(system_status="offline")["inline_keyboard"][-1][0]
    assert offline_bottom["callback_data"] == "power_on"
    assert "Включить" in offline_bottom["text"]

    main_callbacks = [btn["callback_data"] for row in ui.main_menu_markup(session="unlocked")["inline_keyboard"] for btn in row]
    assert "workspace_start_direct" not in main_callbacks

    apps_first = ui.apps_menu_markup()["inline_keyboard"][0][0]
    assert apps_first["callback_data"] == "workspace_start_direct"
    assert "рабочий сетап" in apps_first["text"].lower()

    pm_offline = ui.power_menu_markup(system_status="offline")
    assert [btn["callback_data"] for row in pm_offline["inline_keyboard"] for btn in row] == ["power_on", "menu"]
    assert pm_offline["inline_keyboard"][0][0]["text"] == "Включить ПК"
    assert pm_offline["inline_keyboard"][0][0]["style"] == "success"

    pm_unlocked = ui.power_menu_markup(session="unlocked", system_status="online")
    pm_unlocked_cbs = [btn["callback_data"] for row in pm_unlocked["inline_keyboard"] for btn in row]
    assert "shutdown_pc" in pm_unlocked_cbs
    assert "lock_windows" in pm_unlocked_cbs
    assert "power_on" not in pm_unlocked_cbs
    assert "unlock_windows_manual" not in pm_unlocked_cbs
    assert pm_unlocked["inline_keyboard"][0][0]["callback_data"] == "shutdown_pc"

    pm_locked = ui.power_menu_markup(session="locked", system_status="online")
    pm_locked_cbs = [btn["callback_data"] for row in pm_locked["inline_keyboard"] for btn in row]
    assert "shutdown_pc" in pm_locked_cbs
    assert "unlock_windows_manual" in pm_locked_cbs
    assert "power_on" not in pm_locked_cbs
    assert "lock_windows" not in pm_locked_cbs

    mock_state = MagicMock()
    mock_state.state = PCState.SHUTDOWN_OBSERVED
    mock_state.session_status = "offline"
    mock_state.system_status = "offline"
    obs_bottom = ui.main_menu_markup(pc_state=mock_state)["inline_keyboard"][-1][0]
    assert obs_bottom["callback_data"] == "power_on"
    assert "Включить" in obs_bottom["text"]


def test_reboot_menu_markup_returns_valid_2d_keyboard():
    ui = TelegramBotApi("123:test_token")
    keyboard = ui.reboot_menu_markup().get("inline_keyboard", [])
    assert isinstance(keyboard, list)
    for row in keyboard:
        assert isinstance(row, list)
        for btn in row:
            assert isinstance(btn, dict)
            assert "text" in btn and "callback_data" in btn


def test_workspace_router_offline_fallback_returns_2d_keyboard():
    app = MagicMock()
    app.mqtt.health.evaluate_pc_state.return_value = MagicMock(state="OFFLINE", label="Выключен", reason="ПК выключен")
    app.ui.workspace_vpn_choice_markup = TelegramBotApi("123:test_token").workspace_vpn_choice_markup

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
    app.ui.back_button = MagicMock(return_value=[])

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

    route_message(app, {"chat": {"id": 12345, "type": "private"}, "from": {"id": 12345}, "text": "escape from tarkov"})
    assert not app.mqtt.publish_desktop_action.called

    route_message(app, {"chat": {"id": 12345, "type": "private"}, "from": {"id": 12345}, "text": "/esc 3"})
    assert app.mqtt.publish_desktop_action.called
    assert app.mqtt.publish_desktop_action.call_args[0][1] == {"count": 3}


def test_command_router_scheduled_shutdown_preempts_console_input():
    app = MagicMock()
    app.allowed_user_id = 12345
    app.awaiting_shutdown_time_chat_id = 12345
    app.console_active_chat_id = 12345
    app.console_target = "host"
    app.console_shell = "powershell"

    route_message(app, {"chat": {"id": 12345}, "from": {"id": 12345}, "text": "23:45", "message_id": 99})
    assert app.scheduler.show_shutdown_schedule_confirmation.called
    assert not app.console.execute_console_command.called


def test_command_router_plain_shutdown_opens_shutdown_menu():
    app = MagicMock()
    app.ui.shutdown_menu_markup.return_value = {"inline_keyboard": []}
    app.scheduled_shutdown_ts = None
    app.awaiting_shutdown_time_chat_id = None
    app.active_stealth_card = None
    app.allowed_user_id = 12345
    app.console_active_chat_id = None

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
    app.latest_media_state = None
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
    app.awaiting_shutdown_time_chat_id = 123
    app._main_menu_markup = MagicMock(return_value={})

    route_message(app, {"chat": {"id": 123}, "text": "отмена", "from": {"id": 123}})
    assert app.awaiting_shutdown_time_chat_id is None
    app.ui.send_message.assert_called_with(123, "Ввод времени отменён.", reply_markup={})


def test_history_records_ts_field_correctly(tmp_path):
    hist = TelemetryHistory(tmp_path / "telem.db")
    test_ts = int(time.time()) - 30
    hist.insert({"ts": test_ts, "host": "test-pc", "cpu": {"load_percent": 15.0}})

    conn = hist._connect()
    try:
        rows = conn.execute("SELECT ts, host, cpu_load FROM telemetry").fetchall()
        assert len(rows) == 1
        assert rows[0][0] == test_ts
        assert rows[0][1] == "test-pc"
        assert rows[0][2] == 15.0
    finally:
        conn.close()


def test_auto_backup_imports_os_and_collects_code_files():
    assert hasattr(auto_backup, "os") and auto_backup.os is not None
    files = auto_backup.collect_local_code_files(auto_backup.BASE_DIR / "core")
    assert isinstance(files, list)


def test_auto_backup_excludes_env_files():
    assert ".env" not in auto_backup.CODE_EXTENSIONS
    assert ".env" in auto_backup.EXCLUDE_FILES
    assert "*.env" in auto_backup.EXCLUDE_FILES
    assert "pc-control-bot.env" not in auto_backup.VDS_MANIFEST_FILES

    assert auto_backup.is_excluded_file(Path(".env"))
    assert auto_backup.is_excluded_file(Path("sub/.env"))
    assert auto_backup.is_excluded_file(Path("config.env"))
    assert not auto_backup.is_excluded_file(Path(".gitignore"))
    assert not auto_backup.is_excluded_file(Path("pc-control-bot.env.example"))


def test_auto_backup_and_gitignore_exclude_secrets_and_firmware_builds():
    import subprocess

    assert auto_backup.is_excluded_file(Path("hardware/esp8266/pc_remote_mqtt/secrets.h"))
    assert auto_backup.is_excluded_file(Path("data/activity.db"))
    proc = subprocess.run(
        [
            "git",
            "check-ignore",
            "hardware/esp8266/pc_remote_mqtt/secrets.h",
            "hardware/esp8266/pc_remote_mqtt/build/sketch.bin",
            "flow_state.json",
            "bot.lock",
            "data/admin-sensors.json",
        ],
        cwd=ROOT_DIR,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    ignored = proc.stdout.replace("\\", "/")
    assert "hardware/esp8266/pc_remote_mqtt/secrets.h" in ignored
    assert "hardware/esp8266/pc_remote_mqtt/build/sketch.bin" in ignored
    assert "flow_state.json" in ignored
    assert "bot.lock" in ignored


def test_deploy_vds_manifest_includes_all_files_with_sha256():
    manifest = deploy_vds.compute_manifest()
    assert "timestamp" in manifest
    assert "files" in manifest
    for fn in deploy_vds.MANIFEST_FILES:
        assert fn in manifest["files"]
        meta = manifest["files"][fn]
        assert meta["size_bytes"] > 0
        assert len(meta["sha256"]) == 64


def test_poll_updates_sanitizes_telegram_token_in_error_log(caplog, monkeypatch):
    import logging

    secret_token = "99887766:AAFF_SECRET_TOKEN_XYZ"
    monkeypatch.setattr(bot_mod, "TELEGRAM_TOKEN", secret_token)
    app = PcControlBotApp.create_for_tests(ui=TelegramBotApi(secret_token))
    app.polling_session = MagicMock()
    app.polling_session.post.side_effect = RuntimeError(
        f"HTTPSConnectionPool(url='https://api.telegram.org/bot{secret_token}/getUpdates')"
    )

    with caplog.at_level(logging.ERROR), patch("time.sleep"):
        app.poll_updates()

    assert secret_token not in caplog.text
    assert "[REDACTED_BOT_TOKEN]" in caplog.text


def test_bot_stop_closes_polling_session_and_cancels_player_timer():
    mock_timer = MagicMock()
    app = PcControlBotApp.create_for_tests(
        ui=MagicMock(),
        mqtt=MagicMock(),
        executor=MagicMock(),
        running=True,
        _player_timer=mock_timer,
        _player_timer_running=True,
    )
    app.polling_session = MagicMock()

    with patch.object(app, "_release_lock"):
        app.stop()

    mock_timer.cancel.assert_called_once()
    app.polling_session.close.assert_called_once()
    app.ui.close_sessions.assert_called_once()
    assert app._player_timer is None
    assert app._player_timer_running is False


def test_player_manager_imports_with_empty_allowed_user_id_env(monkeypatch):
    import importlib

    import vds_bot.player_manager as pm

    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_ID", "")
    reloaded = importlib.reload(pm)
    assert reloaded.ALLOWED_USER_ID == 0
    monkeypatch.delenv("TELEGRAM_ALLOWED_USER_ID", raising=False)
    importlib.reload(pm)


def test_vds_imports_succeed_without_cryptography_or_wintypes():
    import subprocess
    import sys

    probe = (
        "import sys; "
        "sys.modules['cryptography'] = None; "
        "sys.modules['cryptography.hazmat'] = None; "
        "sys.modules['cryptography.hazmat.primitives'] = None; "
        "sys.modules['cryptography.hazmat.primitives.ciphers'] = None; "
        "sys.modules['cryptography.hazmat.primitives.ciphers.aead'] = None; "
        "sys.modules['ctypes.wintypes'] = None; "
        "from core.premium_checker import PremiumChecker; "
        "import vds_bot.bot; "
        "assert PremiumChecker is not None"
    )
    res = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=str(ROOT_DIR),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert res.returncode == 0, res.stderr


def test_player_router_aborts_optimistic_update_when_mqtt_fails():
    app = MagicMock()
    app.allowed_user_id = 123
    app.player_edit_lock = threading.Lock()
    app.latest_media_state = {"active": True, "is_playing": True, "is_liked": False, "title": "Song", "artist": "Art"}
    app.mqtt.send_media_command.return_value = None

    with patch("vds_bot.routers.player_router.time.sleep"):
        route_player_callback(app, "player_toggle_play", 123, 77, "cb1")
    assert app.latest_media_state["is_playing"] is True
    assert "не доставлена" in app.ui.send_message.call_args[0][1]

    app.latest_media_state = {"active": False}
    route_player_callback(app, "player_toggle_like", 123, 77, "cb2")
    assert app.mqtt.send_media_command.call_count == 2
    assert "MQTT недоступен" in app.ui.answer_callback.call_args.kwargs["text"]

def test_duplicate_ignored_ack_preserves_pending_state(tmp_path):
    from vds_bot.bot import PcControlBotApp
    from vds_bot.mqtt_gateway import MqttGateway

    gw = MqttGateway.__new__(MqttGateway)
    gw.pending_lock = threading.Lock()
    gw.pending_commands = {"cmd-dup": {"action": "shutdown", "expires": 9999999999}}
    gw._handle_ack({"id": "cmd-dup", "result": "duplicate_ignored"})
    assert "cmd-dup" in gw.pending_commands
    gw._handle_ack({"id": "cmd-dup", "result": "executed"})
    assert "cmd-dup" not in gw.pending_commands

    ui = MagicMock()
    mqtt = MagicMock()
    app = PcControlBotApp.create_for_tests(
        allowed_user_id=42,
        ui=ui,
        mqtt=mqtt,
        monitoring=MagicMock(),
        power_flow=PowerFlowManager(ui, mqtt),
        physical_btn=PhysicalButtonManager(ui, mqtt),
        pending_shutdown_cmd_id="cmd-shut",
        pending_shutdown_started_at=time.time(),
        shutdown_acknowledged=False,
    )
    app.save_state = MagicMock()
    app.scheduler.clear_pending_shutdown = MagicMock()
    app._power_menu_markup = lambda: None
    app.power_flow.stage = PowerFlowStage.UNLOCKING
    app.power_flow.pending_unlock_command_id = "cmd-unl"
    app.physical_btn.pending_command_id = "cmd-esp"

    app.mqtt_dispatcher.on_mqtt_event("ack", {"id": "cmd-shut", "result": "duplicate_ignored"})
    assert app.pending_shutdown_cmd_id == "cmd-shut"
    app.scheduler.clear_pending_shutdown.assert_not_called()
    app.ui.send_message.assert_not_called()

    app.power_flow.handle_ack({"id": "cmd-unl", "result": "duplicate_ignored"})
    assert app.power_flow.pending_unlock_command_id == "cmd-unl"

    app.physical_btn.handle_ack({"id": "cmd-esp", "result": "duplicate_ignored"}, 42)
    assert app.physical_btn.pending_command_id == "cmd-esp"

def test_bot_is_shutting_down_handles_malformed_timestamp_safely():
    """Verify is_shutting_down safely returns False if pending_shutdown_started_at is malformed."""
    import bot as bot_mod

    with patch.object(bot_mod, "TELEGRAM_TOKEN", "test_tok"), \
         patch.object(bot_mod, "ALLOWED_USER_ID", 123456), \
         patch.object(bot_mod, "TelegramBotApi"), \
         patch.object(bot_mod, "MqttGateway"):
        app = bot_mod.PcControlBotApp()
        app.pending_shutdown_cmd_id = "cmd-123"
        app.pending_shutdown_started_at = "corrupted_timestamp"

        assert app.monitoring.is_shutting_down() is False

        app.pending_shutdown_started_at = time.time()
        assert app.monitoring.is_shutting_down() is True

def test_player_router_optimistic_update_and_business_id():
    """Verify route_player_callback passes business_connection_id on failure and merges optimistic updates."""
    from vds_bot.routers.player_router import route_player_callback

    app = SimpleNamespace()
    app.allowed_user_id = 99999
    app.active_player_message_id = None
    app.active_player_chat_id = None
    app.active_player_business_connection_id = None
    app.player_edit_lock = threading.Lock()
    app.latest_media_state = {"active": True, "title": "Song", "is_playing": True}
    app.last_player_edit_time = 0.0
    app.player = SimpleNamespace(render_and_send_player=MagicMock())
    app.ui = SimpleNamespace(answer_callback=MagicMock(), send_message=MagicMock())
    app.mqtt = SimpleNamespace(
        last_media_state={},
        send_media_command=MagicMock(return_value=True),
    )

    # Success case: toggle_play updates is_playing optimistically while keeping title
    res = route_player_callback(app, "player_toggle_play", chat_id=111, message_id=222, callback_id="cb_play", business_connection_id="biz_1")
    assert res is True
    assert app.latest_media_state["is_playing"] is False
    assert app.latest_media_state["title"] == "Song"
    assert app.active_player_business_connection_id == "biz_1"
    app.player.render_and_send_player.assert_called_once()

    # Failure case: publish fails -> sends message with business_connection_id
    app.mqtt.send_media_command.return_value = False
    route_player_callback(app, "player_toggle_play", chat_id=111, message_id=222, callback_id="cb_fail", business_connection_id="biz_2")
    app.ui.send_message.assert_called_once()
    assert app.ui.send_message.call_args[1].get("business_connection_id") == "biz_2"

def test_apply_stealth_state_preserves_message_id_in_menu():
    """Verify apply_stealth_state edits existing message in-place when message_id is provided."""
    from vds_bot.action_helpers import apply_stealth_state

    app = MagicMock()
    app.mqtt.desktop_status = "online"
    app.ui.stealth_menu_markup.return_value = {"inline_keyboard": []}
    app.ui.send_message.return_value = {"message_id": 999}

    apply_stealth_state(app, chat_id=123, state="on", message_id=999)

    app.mqtt.publish_desktop_action.assert_called_once_with("stealth_mode", {"state": "on"})
    app.ui.send_message.assert_called_once()
    assert app.ui.send_message.call_args[1].get("message_id") == 999
    assert app.active_stealth_card == (123, 999)

def test_bot_app_idempotent_stop_and_signal_handling():
    """Verify bot app stop() is idempotent and avoids redundant teardown."""
    from vds_bot.bot import PcControlBotApp

    app = PcControlBotApp.create_for_tests(ui=MagicMock(), mqtt=MagicMock(), running=True)
    app._release_lock = MagicMock()

    app.stop()
    assert app.running is False
    assert getattr(app, "_stopped", False) is True
    assert app.mqtt.stop.call_count == 1

    # Second call must be a no-op
    app.stop()
    assert app.mqtt.stop.call_count == 1

def test_import_vds_bot_package_clean_resolution():
    """Verify vds_bot and monitoring modules resolve internal imports cleanly when imported as a package."""
    import vds_bot
    import vds_bot.bot
    import vds_bot.monitoring

    assert hasattr(vds_bot.monitoring, "MonitoringManager")
    assert hasattr(vds_bot.bot, "PcControlBotApp")


def test_poll_updates_dispatches_sequentially_and_commits_offset_after_completion():
    from vds_bot.bot import PcControlBotApp

    app = PcControlBotApp.create_for_tests(
        ui=MagicMock(),
        mqtt=MagicMock(),
        power_flow=MagicMock(),
        physical_btn=MagicMock(),
        monitoring=MagicMock(),
        allowed_user_id=123,
        async_dispatch=True,
    )
    app.offset = 50
    app._executor = MagicMock()
    app.polling_session = MagicMock()
    app.polling_session.post.return_value = MagicMock(
        status_code=200,
        json=lambda: {
            "ok": True,
            "result": [
                {"update_id": 50, "message": {"text": "first"}},
                {"update_id": 51, "message": {"text": "second"}},
            ],
        },
    )

    events = []
    saved_offsets = []

    def fake_handle_message(msg):
        events.append((msg["text"], app.offset))

    def fake_save_state():
        saved_offsets.append(app.offset)
        return True

    app.handle_message = fake_handle_message
    app.save_state = fake_save_state
    app.poll_updates()

    app._executor.submit.assert_not_called()
    assert events == [("first", 50), ("second", 51)]
    assert saved_offsets == [51, 52]
    assert app.offset == 52


def test_poll_updates_stops_and_preserves_unprocessed_offset_when_stopped():
    from vds_bot.bot import PcControlBotApp

    app = PcControlBotApp.create_for_tests(
        ui=MagicMock(),
        mqtt=MagicMock(),
        power_flow=MagicMock(),
        physical_btn=MagicMock(),
        monitoring=MagicMock(),
        allowed_user_id=123,
    )
    app.offset = 60
    app.save_state = MagicMock(return_value=True)
    app.polling_session = MagicMock()
    app.polling_session.post.return_value = MagicMock(
        status_code=200,
        json=lambda: {
            "ok": True,
            "result": [
                {"update_id": 60, "message": {"text": "first"}},
                {"update_id": 61, "message": {"text": "second"}},
            ],
        },
    )

    seen = []

    def fake_handle_message(msg):
        seen.append(msg["text"])
        app.running = False

    app.handle_message = fake_handle_message
    app.poll_updates()

    assert seen == ["first"]
    assert app.offset == 61
    app.save_state.assert_called_once()

    app.save_state.reset_mock()
    app.polling_session.post.return_value.json = lambda: {
        "ok": True,
        "result": [{"update_id": 61, "message": {"text": "third"}}],
    }
    app.poll_updates()
    assert seen == ["first"]
    assert app.offset == 61
    app.save_state.assert_not_called()


def test_command_router_boundaries_activity_order_and_shutdown_time_reset():
    from vds_bot.routers.command_router import route_message
    from vds_bot.routers.console_router import route_console_callback

    app = MagicMock()
    app.allowed_user_id = 123
    app.state_lock = threading.RLock()
    app.mqtt.desktop_status = "online"
    app.console_active_chat_id = None
    app.awaiting_shutdown_time_chat_id = 123

    # /cmdfoo must not execute /cmd
    route_message(app, {"chat": {"id": 123, "type": "private"}, "from": {"id": 123}, "text": "/cmdfoo echo 1"})
    app.console.execute_console_command.assert_not_called()

    # console_open clears awaiting_shutdown_time_chat_id
    route_console_callback(app, "console_open", 123, 10, "cb1")
    assert app.awaiting_shutdown_time_chat_id is None

    # /activity sends placeholder before publishing query_activity
    events = []
    app.ui.send_message.side_effect = lambda *a, **kw: events.append("send_message") or {"message_id": 777}
    app.mqtt.query_activity.side_effect = lambda *a, **kw: events.append(("query_activity", app.pending_activity_msg_id)) or True
    app.awaiting_shutdown_time_chat_id = 123
    route_message(app, {"chat": {"id": 123, "type": "private"}, "from": {"id": 123}, "text": "/activity"})
    assert app.awaiting_shutdown_time_chat_id is None
    assert events == ["send_message", ("query_activity", 777)]


def test_bot_app_allowed_user_zero_and_null_callback_chat():
    from vds_bot.bot import PcControlBotApp

    app = PcControlBotApp.create_for_tests(ui=MagicMock(), allowed_user_id=0)
    assert app.allowed_user_id == 0
    app.handle_callback({"id": "cb1", "from": {"id": 999}, "message": {"chat": None}, "data": "menu"})
    app.ui.answer_callback.assert_called_once()


def test_heal_antigravity_skips_optimistic_message_when_mqtt_offline():
    from vds_bot.routers.antigravity_router import heal_antigravity

    app = MagicMock()
    app.state_lock = threading.RLock()
    app.mqtt.desktop_status = "online"
    app.mqtt.publish_desktop_action.return_value = None

    heal_antigravity(app, chat_id=123, message_id=None)
    app.ui.send_message.assert_called_once()
    assert "MQTT недоступен" in app.ui.send_message.call_args[0][1]


def test_activity_response_shows_error_card_with_retry_button():
    from vds_bot.bot import PcControlBotApp

    ui = MagicMock()
    ui.back_button.return_value = [{"text": "Назад", "callback_data": "menu"}]
    app = PcControlBotApp.create_for_tests(
        ui=ui,
        mqtt=MagicMock(),
        power_flow=MagicMock(),
        physical_btn=MagicMock(),
        monitoring=MagicMock(),
        allowed_user_id=123,
        pending_activity_chat_id=123,
        pending_activity_msg_id=55,
        pending_activity_req_id="act-1",
    )

    app.mqtt_dispatcher.handle_activity_response_event({
        "req": {"id": "act-1", "type": "summary", "val": "2026-12-07"},
        "result": [],
        "error": "database is locked",
    })

    ui.activity_card_text.assert_not_called()
    ui.send_message.assert_called_once()
    msg_text = ui.send_message.call_args[0][1]
    assert "Не удалось получить статистику" in msg_text
    assert "database is locked" in msg_text
    assert ui.send_message.call_args.kwargs["message_id"] == 55
    kb = ui.send_message.call_args.kwargs["reply_markup"]["inline_keyboard"]
    assert kb[0][0]["callback_data"] == "menu_activity"


def test_activity_response_ignores_stale_request_id_and_accepts_matching():
    from vds_bot.bot import PcControlBotApp

    ui = MagicMock()
    ui.activity_card_text.return_value = "ACTIVITY_OK"
    ui.back_button.return_value = [{"text": "Назад", "callback_data": "menu"}]
    app = PcControlBotApp.create_for_tests(
        ui=ui,
        mqtt=MagicMock(),
        power_flow=MagicMock(),
        physical_btn=MagicMock(),
        monitoring=MagicMock(),
        allowed_user_id=123,
        pending_activity_chat_id=123,
        pending_activity_msg_id=77,
        pending_activity_requested_at=time.time(),
        pending_activity_req_id="act-new",
    )

    # Stale response must be ignored without clearing pending state
    app.mqtt_dispatcher.handle_activity_response_event({
        "req": {"id": "act-old", "type": "summary", "val": "2026-12-06"},
        "result": [{"app_name": "Old.exe", "total_duration": 10.0}],
    })
    assert app.pending_activity_req_id == "act-new"
    assert app.pending_activity_chat_id == 123
    ui.send_message.assert_not_called()

    # Matching response must render card and clear pending state
    app.mqtt_dispatcher.handle_activity_response_event({
        "req": {"id": "act-new", "type": "summary", "val": "2026-12-07"},
        "result": [{"app_name": "Code.exe", "total_duration": 60.0}],
    })
    assert app.pending_activity_req_id is None
    assert app.pending_activity_chat_id is None
    ui.activity_card_text.assert_called_once()
    ui.send_message.assert_called_once()


def test_activity_routers_pass_request_id_and_moscow_day_bounds():
    app = MagicMock()
    app.allowed_user_id = 123
    app.state_lock = threading.RLock()
    app.mqtt.desktop_status = "online"
    app.pending_activity_req_id = None

    observed = []

    def capture_query(*args, **kwargs):
        observed.append((args, kwargs, app.pending_activity_req_id))
        return True

    app.ui.send_message.return_value = {"message_id": 88}
    app.mqtt.query_activity.side_effect = capture_query

    route_message(app, {"chat": {"id": 123, "type": "private"}, "from": {"id": 123}, "text": "/activity"})
    route_monitoring_callback(app, "menu_activity", chat_id=123, message_id=99, callback_id="cb-act")

    assert len(observed) == 2
    for _args, kwargs, pre_req_id in observed:
        assert pre_req_id is not None
        assert kwargs["request_id"] == pre_req_id
        assert kwargs["day_end_ts"] - kwargs["day_start_ts"] == 86400.0

    # Failure clears pending_activity_req_id cleanly
    app.mqtt.query_activity.side_effect = None
    app.mqtt.query_activity.return_value = False
    route_monitoring_callback(app, "menu_activity", chat_id=123, message_id=99, callback_id="cb-act-fail")
    assert app.pending_activity_req_id is None
    assert app.pending_activity_chat_id is None
