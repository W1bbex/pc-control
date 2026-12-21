"""Domain tests for VDS Telegram UI markups, template escaping, and monitoring/power routers."""

import time
from types import SimpleNamespace
from unittest.mock import MagicMock

from vds_bot.bot import PcControlBotApp, resolve_menu_view
from vds_bot.routers.antigravity_router import _resolve_account_id
from vds_bot.telegram_client import TelegramBotApi


def test_main_menu_markup_excludes_player_and_activity():
    ui = TelegramBotApi("dummy_token")
    markup = ui.templates.main_menu_markup()
    callbacks = [btn["callback_data"] for row in markup["inline_keyboard"] for btn in row]
    assert "menu_player" not in callbacks
    assert "menu_activity" not in callbacks


def test_main_menu_markup_structure_and_custom_emojis():
    from vds_bot import ui_icons

    ui = TelegramBotApi("dummy_token")
    markup = ui.templates.main_menu_markup()
    rows = markup["inline_keyboard"]
    assert all(1 <= len(row) <= 2 for row in rows)
    buttons = {btn["callback_data"]: btn for row in rows for btn in row}

    assert buttons["power_menu"]["text"] == "Питание"
    assert buttons["power_menu"]["icon_custom_emoji_id"] == ui_icons.EMOJI_BTN_POWER

    assert buttons["screenshot"]["text"] == "Скриншот"
    assert buttons["screenshot"]["icon_custom_emoji_id"] == ui_icons.EMOJI_BTN_SCREENSHOT

    assert buttons["apps_menu"]["text"] == "Программы"
    assert buttons["apps_menu"]["icon_custom_emoji_id"] == ui_icons.EMOJI_BTN_APPS

    assert buttons["sound_menu"]["text"] == "Звук"
    assert buttons["sound_menu"]["icon_custom_emoji_id"] == ui_icons.EMOJI_BTN_SOUND

    assert buttons["settings_menu"]["text"] == "Настройки"
    assert buttons["settings_menu"]["icon_custom_emoji_id"] == ui_icons.EMOJI_BTN_SETTINGS

    assert any(
        cb in buttons for cb in ("shutdown_pc", "unlock_windows_manual", "power_on")
    )


def test_settings_menu_markup_contains_submenus():
    ui = TelegramBotApi("dummy_token")
    markup = ui.templates.settings_menu_markup()
    callbacks = [btn["callback_data"] for row in markup["inline_keyboard"] for btn in row]
    assert "monitoring_menu" in callbacks
    assert "history_menu" in callbacks
    assert "physical_button" in callbacks
    assert "menu" in callbacks


def test_sound_menu_markup_has_numeric_custom_emoji_ids():
    ui = TelegramBotApi("dummy_token")
    markup = ui.templates.sound_menu_markup()
    buttons = [btn for row in markup["inline_keyboard"] for btn in row]
    for btn in buttons:
        if "icon_custom_emoji_id" in btn:
            val = btn["icon_custom_emoji_id"]
            assert val is not None, f"Button {btn.get('text')} has null icon_custom_emoji_id"
            assert str(val).isdigit(), f"Button {btn.get('text')} has non-numeric icon_custom_emoji_id: {val}"


def test_sanitize_reply_markup_strips_null_and_invalid_emoji_ids():
    bad_markup = {
        "inline_keyboard": [
            [{"text": "Bad Null", "icon_custom_emoji_id": None, "callback_data": "test:1"}],
            [{"text": "Bad String Null", "icon_custom_emoji_id": "null", "callback_data": "test:2"}],
            [{"text": "Bad Empty", "icon_custom_emoji_id": "", "callback_data": "test:3"}],
            [{"text": "Good Numeric", "icon_custom_emoji_id": "5330140476890718558", "callback_data": "test:4"}],
            [{"text": "Good Int", "icon_custom_emoji_id": 5330140476890718558, "callback_data": "test:5"}],
        ]
    }
    cleaned = TelegramBotApi._sanitize_reply_markup(bad_markup)
    rows = cleaned["inline_keyboard"]
    assert "icon_custom_emoji_id" not in rows[0][0]
    assert "icon_custom_emoji_id" not in rows[1][0]
    assert "icon_custom_emoji_id" not in rows[2][0]
    assert rows[3][0]["icon_custom_emoji_id"] == "5330140476890718558"
    assert rows[4][0]["icon_custom_emoji_id"] == "5330140476890718558"


def test_resolve_menu_view_mapping():
    assert resolve_menu_view("apps_menu") == "apps_menu"
    assert resolve_menu_view("power_menu") == "power_menu"
    assert resolve_menu_view("shutdown_menu") == "shutdown_menu"
    assert resolve_menu_view("shutdown_after:15") == "shutdown_menu"
    assert resolve_menu_view("reboot_menu") == "reboot_menu"
    assert resolve_menu_view("stealth_menu") == "stealth_menu"
    assert resolve_menu_view("sound_menu") == "sound_menu"
    assert resolve_menu_view("volume:50") == "sound_menu"
    assert resolve_menu_view("settings_menu") == "settings_menu"
    assert resolve_menu_view("monitoring_menu") == "monitoring_menu"
    assert resolve_menu_view("history_menu") == "history_menu"
    assert resolve_menu_view("history_period:7d") == "history_menu"
    assert resolve_menu_view("led_menu") == "led_menu"
    assert resolve_menu_view("led_set:255,255,255") == "led_menu"
    assert resolve_menu_view("console_open") == "console"
    assert resolve_menu_view("console") == "console"
    assert resolve_menu_view("antigravity_menu") == "antigravity_menu"
    assert resolve_menu_view("ag_refresh") == "antigravity_menu"
    assert resolve_menu_view("game_start_direct") == "game_menu"
    assert resolve_menu_view("flow_unlock_and_game") == "game_menu"
    assert resolve_menu_view("flow_game:minecraft") == "game_menu"
    assert resolve_menu_view("direct_game:gta5") == "game_menu"
    assert resolve_menu_view("workspace_start_direct") == "workspace_menu"
    assert resolve_menu_view("flow_unlock_and_workspace") == "workspace_menu"
    assert resolve_menu_view("workspace_vpn:incy") == "workspace_menu"

    assert resolve_menu_view("menu") == "main"
    assert resolve_menu_view("main") == "main"
    assert resolve_menu_view("flow_unlock_no") == "main"

    assert resolve_menu_view("kill_process:5432") is None
    assert resolve_menu_view("app:Telegram") is None
    assert resolve_menu_view("press_esc") is None
    assert resolve_menu_view("power_on") is None
    assert resolve_menu_view("sleep_confirm") is None


def test_apps_menu_navigation_prevents_dashboard_auto_refresh(monkeypatch):

    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_ID", str(12345))
    app = PcControlBotApp.create_for_tests(
        allowed_user_id=12345,
        ui=MagicMock(),
        monitoring=MagicMock(),
        power_flow=MagicMock(),
        mqtt=MagicMock(),
        active_main_menu_message_id=999,
        current_menu_view="main",
        last_dashboard_auto_refresh=100.0,
    )
    app._main_menu_markup = MagicMock(return_value={"inline_keyboard": []})
    app.scheduler.is_user_in_telegram_on_pc = MagicMock(return_value=True)
    app.monitoring.latest_telemetry = {"in_pc_control_chat": True}

    call = {
        "id": "cb-apps-1",
        "from": {"id": 12345},
        "message": {"message_id": 999, "chat": {"id": 12345}},
        "data": "apps_menu",
    }
    app.handle_callback(call)
    assert app.current_menu_view == "apps_menu"

    app.ui.send_message.reset_mock()
    app.scheduler.check_dashboard_auto_refresh(115.0)
    assert app.ui.send_message.call_count == 0

    call_launch = {
        "id": "cb-apps-2",
        "from": {"id": 12345},
        "message": {"message_id": 999, "chat": {"id": 12345}},
        "data": "app:Telegram",
    }
    app.mqtt.desktop_status = "online"
    app.handle_callback(call_launch)
    assert app.current_menu_view == "apps_menu"

    app.scheduler.check_dashboard_auto_refresh(130.0)
    assert app.ui.send_message.call_count == 0

    call_back = {
        "id": "cb-apps-3",
        "from": {"id": 12345},
        "message": {"message_id": 999, "chat": {"id": 12345}},
        "data": "menu",
    }
    app.handle_callback(call_back)
    assert app.current_menu_view == "main"


def test_antigravity_card_markup_handles_null_email_and_valid_styles():
    from vds_bot.antigravity_ui import antigravity_card_markup

    markup = antigravity_card_markup({
        "accounts": [
            {"id": "a1", "email": None, "name": None, "is_active": True, "min_quota": 90},
            {"id": "a2", "email": "user@example.com", "name": "", "is_active": False, "min_quota": 40},
        ]
    })
    allowed_styles = {"primary", "success", "danger"}
    for row in markup["inline_keyboard"]:
        for btn in row:
            if "style" in btn:
                assert btn["style"] in allowed_styles

    sanitized = TelegramBotApi._sanitize_reply_markup({
        "inline_keyboard": [[{"text": "Bad", "style": "secondary", "callback_data": "x"}]]
    })
    assert "style" not in sanitized["inline_keyboard"][0][0]


def test_sound_menu_text_formats_dict_volume_and_mute():
    ui = TelegramBotApi("dummy_token")
    text_unmuted = ui.templates.sound_menu_text(volume={"percent": 65, "muted": False})
    assert "65%" in text_unmuted
    assert "{'percent'" not in text_unmuted

    text_muted = ui.templates.sound_menu_text(volume={"percent": 30, "muted": True})
    assert "30%" in text_muted
    assert "без звука" in text_muted


def test_ui_templates_escape_html_clamp_limits_and_hash_long_callbacks():
    from vds_bot.antigravity_ui import antigravity_card_markup, antigravity_card_text
    from vds_bot.player_ui import player_card_caption

    api = TelegramBotApi("123:TOKEN")
    cap = player_card_caption({
        "active": True,
        "title": "X" * 900,
        "artist": "Y" * 400,
        "position": -5,
        "duration": -10,
    })
    assert len(cap) <= 1024
    assert "-0" not in cap

    ag_text = antigravity_card_text({
        "accounts": [
            {
                "id": "a" * 80,
                "email": "<user&1>@example.com",
                "name": "<Acc&Test>",
                "is_active": True,
                "tier": "pro-trial",
            }
        ],
        "detected": {"ide": "<user&1>@example.com"},
    })
    assert "<Acc&Test>" not in ag_text
    assert "&lt;Acc&amp;Test&gt;" in ag_text
    assert "&lt;user&amp;1&gt;@example.com" in ag_text

    long_id = "account-" + ("z" * 80)
    markup = antigravity_card_markup({
        "accounts": [{"id": long_id, "email": "user@example.com", "is_active": False}]
    })
    switch_cbs = [
        btn["callback_data"]
        for row in markup["inline_keyboard"]
        for btn in row
        if btn.get("callback_data", "").startswith(("ag_account:", "ag_switch:"))
    ]
    assert len(switch_cbs) == 1
    assert len(switch_cbs[0].encode("utf-8")) <= 64
    assert "#" in switch_cbs[0]

    app = MagicMock()
    app.latest_antigravity_data = {"accounts": [{"id": long_id, "email": "user@example.com"}]}
    assert _resolve_account_id(app, "#" + switch_cbs[0].split("#", 1)[1]) == long_id
    api.close_sessions()


def test_ui_sound_menu_markup_has_two_by_two_grid():
    """Verify sound menu organizes volume options into 2 rows of 2 buttons for mobile ergonomics."""
    ui = TelegramBotApi("dummy_token")
    markup = ui.templates.sound_menu_markup()
    keyboard = markup["inline_keyboard"]

    # Row 0: Toggle
    # Row 1: 25%, 50%
    # Row 2: 75%, 100%
    # Row 3: Back
    assert len(keyboard) == 4
    assert len(keyboard[1]) == 2
    assert keyboard[1][0]["text"] == "25%"
    assert keyboard[1][1]["text"] == "50%"
    assert len(keyboard[2]) == 2
    assert keyboard[2][0]["text"] == "75%"
    assert keyboard[2][1]["text"] == "100%"


def test_ui_antigravity_card_markup_caps_accounts():
    """Verify antigravity_card_markup caps accounts grid at 25 buttons to prevent Telegram 400 Bad Request."""
    from vds_bot.antigravity_ui import antigravity_card_markup

    large_account_list = [{"id": f"acc_{i}", "email": f"acc{i}@test.com", "min_quota": 80} for i in range(50)]
    markup = antigravity_card_markup({"accounts": large_account_list})
    rows = markup["inline_keyboard"]

    # Filter account rows (containing ag_account:acc_ or ag_switch:...:acc_)
    switch_rows = [
        r for r in rows
        if any(("ag_account:acc_" in str(btn.get("callback_data", "")) or ":acc_" in str(btn.get("callback_data", ""))) for btn in r)
    ]
    assert len(switch_rows) == 25
    assert any("Показаны 25 из 50" in str(btn.get("text", "")) for r in rows for btn in r)


def test_monitoring_router_led_action_unknown_answers_callback():
    """Verify unhandled led_action triggers callback answer instead of leaving Telegram spinner hanging."""
    from vds_bot.routers.monitoring_router import route_monitoring_callback

    app = MagicMock()
    app.mqtt.esp_status = "online"
    answered = []
    app.ui.answer_callback.side_effect = lambda cid, text=None, alert=False: answered.append((cid, text, alert))

    handled = route_monitoring_callback(app, "led_action:unsupported_subcommand", chat_id=123, message_id=456, callback_id="cb_456")
    assert handled is True
    assert len(answered) == 1
    assert answered[0][0] == "cb_456"
    assert "Неизвестное действие" in answered[0][1]


def test_monitoring_router_menu_clears_console_and_activity_state():
    """Verify pressing 'menu' clears console_active_chat_id and pending_activity_store."""
    from vds_bot.pending_activity import PendingActivityStore
    from vds_bot.routers.monitoring_router import route_monitoring_callback

    app = MagicMock()
    app.console_state.active_chat_id = 12345
    app.pending_activity_store = PendingActivityStore()
    app.pending_activity_store.register("act-menu-1", 12345, 555, time.time())
    app.monitoring.dashboard_text.return_value = "Dashboard"
    app._main_menu_markup.return_value = {}

    handled = route_monitoring_callback(app, "menu", chat_id=12345, message_id=888, callback_id="cb_menu")
    assert handled is True
    assert app.console_state.active_chat_id is None
    assert len(app.pending_activity_store) == 0
    assert app.pending_activity_store.latest is None


def test_ui_templates_antigravity_accounts_does_not_split_html_entities():
    """Verify antigravity_card_text trims whole lines to fit in 4000 chars without slicing HTML tags."""
    from vds_bot.antigravity_ui import antigravity_card_text

    # Create 80 dummy accounts with HTML names
    accounts = [
        {"id": f"acc_{i}", "email": f"user{i}@example.com", "name": f"<b>User {i}</b>", "min_quota": 80, "is_active": (i == 0)}
        for i in range(80)
    ]
    active_acc = accounts[0]
    active_acc["models_quota"] = {f"model_{j}": {"percentage": 90} for j in range(10)}

    text = antigravity_card_text({"accounts": accounts, "active": active_acc, "is_running": True})
    assert len(text) <= 4000
    assert text.rstrip().endswith("</i>")
    assert "Выберите аккаунт" in text
    # Verify no unclosed tags from slicing
    assert text.count("<b>") == text.count("</b>")
    assert text.count("<i>") == text.count("</i>")


def test_activity_card_text_safe_truncation_without_broken_html_tags():
    """Verify activity_card_text drops whole lines when character count exceeds Telegram limits instead of slicing tags."""
    from vds_bot.ui_templates import UiTemplatesMixin

    tmpl = UiTemplatesMixin()
    # Create 12 items with long names that exceed 4000 characters combined
    summary_data = [
        {"app_name": "A" * 70 + f"_{i}", "total_duration": 3600.0, "emoji_id": f"emoji_{i}"}
        for i in range(12)
    ]
    card_text = tmpl.activity_card_text(summary_data, "15.11.2026")
    assert len(card_text) <= 4096
    assert card_text.count("<b>") == card_text.count("</b>")
    assert card_text.count("<tg-emoji") == card_text.count("</tg-emoji>")


def test_monitoring_router_led_and_telemetry_publish_failure_toast():
    """Verify monitoring router answers callback with error toast when MQTT publish returns None."""
    from vds_bot.routers.monitoring_router import route_monitoring_callback

    app = MagicMock()
    app.mqtt.desktop_status = "online"
    app.mqtt.esp_status = "online"
    app.mqtt.publish_desktop_action.return_value = None
    app.mqtt.publish_esp_action.return_value = None
    app.ui.answer_callback = MagicMock()

    # Telemetry failure
    handled = route_monitoring_callback(app, "telemetry_now", 123, 456, callback_id="cb-telem")
    assert handled is True
    app.ui.answer_callback.assert_called_with("cb-telem", "❌ Не удалось запросить телеметрию: сбой MQTT", alert=True)

    # LED Power failure
    handled = route_monitoring_callback(app, "led_action:on", 123, 456, callback_id="cb-led")
    assert handled is True
    app.ui.answer_callback.assert_called_with("cb-led", "❌ Не удалось включить подсветку: сбой MQTT", alert=True)


def test_ui_templates_power_menu_escapes_session_name():
    """Verify power_menu_text properly escapes unknown session name in HTML."""
    from vds_bot.ui_templates import UiTemplatesMixin

    tmpl = UiTemplatesMixin()
    text = tmpl.power_menu_text(SimpleNamespace(label="Готов к работе"), session="custom<session>_state")
    assert "&lt;session&gt;" in text
    assert "<session>" not in text


def test_apps_menu_markup_two_buttons_per_row_ergonomics():
    """Verify apps_menu_markup has at most 2 buttons per row to prevent text truncation on mobile screens."""
    from vds_bot.ui_markups import UiMarkupsMixin

    markups = UiMarkupsMixin()
    kb = markups.apps_menu_markup()["inline_keyboard"]
    for row_idx, row in enumerate(kb):
        assert len(row) <= 2, f"Row {row_idx} exceeds 2 buttons: {[b.get('text') for b in row]}"


def test_led_menu_and_palette_markup_structure():
    """Verify led_menu_markup delegates full numbered grid to led_palette_markup."""
    from vds_bot.ui_markups import UiMarkupsMixin

    markups = UiMarkupsMixin()
    led_kb = markups.led_menu_markup()["inline_keyboard"]
    all_callbacks = [btn["callback_data"] for row in led_kb for btn in row]

    # Main menu must have on/off, quick presets, brightness, palette link, back
    assert "led_action:on" in all_callbacks
    assert "led_action:off" in all_callbacks
    assert "led_action:preset:eye" in all_callbacks
    assert "led_action:preset:photo" in all_callbacks
    assert "led_palette" in all_callbacks

    # Numbered 1..12 buttons must NOT clutter the main led_menu
    for i in range(1, 13):
        assert f"led_action:preset:{i}" not in all_callbacks

    # Palette markup must contain all 1..12 numbered buttons and back to led_menu
    palette_kb = markups.led_palette_markup()["inline_keyboard"]
    palette_callbacks = [btn["callback_data"] for row in palette_kb for btn in row]
    for i in range(1, 13):
        assert f"led_action:preset:{i}" in palette_callbacks
    assert "led_menu" in palette_callbacks


def test_monitoring_router_led_palette_callback():
    """Verify monitoring router displays palette text and markup on led_palette callback."""
    from vds_bot.routers.monitoring_router import route_monitoring_callback

    mock_app = MagicMock()
    mock_app.ui.templates.led_palette_markup.return_value = {"inline_keyboard": []}

    handled = route_monitoring_callback(mock_app, "led_palette", 12345, 99, "42")
    assert handled is True
    assert mock_app.current_menu_view == "led_palette"
    mock_app.ui.answer_callback.assert_called_once_with("42")
    mock_app.ui.send_message.assert_called_once()
    msg_call = mock_app.ui.send_message.call_args
    assert "Все оттенки белого (1..12)" in msg_call[0][1]
    assert msg_call[1]["message_id"] == 99


def test_extracted_power_ui_presentation():
    from vds_bot.power_ui import (
        build_flow_btn,
        get_unlock_failed_markup,
        get_unlock_success_markup,
        get_unlocking_markup,
        resolve_target_mode_info,
    )
    btn = build_flow_btn("Test", "primary", "cb_test", icon="123")
    assert btn["text"] == "Test"
    assert btn["style"] == "primary"
    assert btn["icon_custom_emoji_id"] == "123"

    mode, _detail, label = resolve_target_mode_info(
        auto_launch_workspace=True,
        auto_launch_game=False,
        target_workspace_vpn="happ",
        target_game=None,
        target_game_vpn=None,
        stage="UNLOCKING",
    )
    assert mode == "workspace"
    assert "Happ" in label

    markup = get_unlocking_markup(auto_workspace=True)
    assert len(markup["inline_keyboard"]) == 2

    text, s_markup = get_unlock_success_markup(manual=True)
    assert "вручную" in text
    assert len(s_markup["inline_keyboard"]) == 2

    f_text, f_markup = get_unlock_failed_markup("Password rejected")
    assert "Password rejected" in f_text
    assert len(f_markup["inline_keyboard"]) == 2


def test_power_ui_get_unlock_failed_markup_escapes_html():
    """Verify get_unlock_failed_markup escapes reason string to prevent unclosed HTML tags."""
    from vds_bot.power_ui import get_unlock_failed_markup

    text, _markup = get_unlock_failed_markup("Failed due to <b>XSS</b> <script>")
    assert "&lt;script&gt;" in text
    assert "&lt;b&gt;XSS&lt;/b&gt;" in text
    assert "<script>" not in text


def test_antigravity_card_handles_null_accounts_bad_reset_time_and_overflow():
    from vds_bot.antigravity_ui import antigravity_card_markup, antigravity_card_text
    from vds_bot.routers.antigravity_router import route_antigravity_callback
    from vds_bot.ui_markups import UiMarkupsMixin

    assert "Список аккаунтов пуст" in antigravity_card_text({"accounts": None})

    text = antigravity_card_text({
        "accounts": [
            {
                "id": "a0",
                "email": "a0@example.com",
                "name": "Active",
                "is_active": True,
                "g5h": {"pct": 90, "pct_exact": 90.0, "timer": "2h10m", "timer_state": "running"},
                "gwk": None,
            }
        ],
        "detected": {"credential_store": "a0@example.com", "ide": "a0@example.com"},
        "is_running": True,
    })
    assert "a0@example.com" in text
    assert "90.00%" in text

    markups = UiMarkupsMixin()
    many_accounts = [{"id": f"id{i}", "email": f"u{i}@ex.com", "min_quota": 50} for i in range(30)]
    kb = antigravity_card_markup({"accounts": many_accounts})["inline_keyboard"]
    assert any(b.get("callback_data") == "ag_overflow_info" for row in kb for b in row)

    app = MagicMock()
    assert route_antigravity_callback(app, "ag_overflow_info", 123, 1, "cb1") is True
    assert "25" in app.ui.answer_callback.call_args[0][1]

    stealth_kb = markups.stealth_menu_markup(active=True)["inline_keyboard"]
    assert stealth_kb[-1][0]["callback_data"] == "power_menu"


def test_chart_render_state_initializes_real_lock_for_magicmock_app():
    from vds_bot.routers.monitoring_router import _LOCK_TYPES, _get_chart_render_state

    mock_app = MagicMock()
    lock, slots = _get_chart_render_state(mock_app)
    assert isinstance(lock, _LOCK_TYPES)
    assert isinstance(slots, dict)


def test_antigravity_card_formats_idle_and_masked_email():
    from vds_bot.antigravity_ui import antigravity_card_text

    text = antigravity_card_text({
        "settings": {"email_display": "masked", "exact_percent": True},
        "accounts": [
            {
                "id": "a1",
                "email": "w1bbex52@gmail.com",
                "name": "W1bbex",
                "tier": "pro-trial",
                "is_active": True,
                "g5h": {"pct": 100, "pct_exact": 100.0, "timer": "idle", "timer_state": "idle"},
                "gwk": {"pct": 43, "pct_exact": 43.82, "timer": "4d07h", "timer_state": "running"},
            },
        ],
        "detected": {"credential_store": "w1bbex52@gmail.com"},
        "is_running": True,
    })
    assert "w1***52@gmail.com" in text
    assert "w1bbex52@gmail.com" not in text
    assert "100% Idle" in text
    assert "43.82%" in text


def test_ui_templates_cards_and_launch_log_branches():
    from types import SimpleNamespace

    from vds_bot.ui_templates import (
        UiTemplatesMixin,
        _build_launch_log_lines,
        _format_launch_mmss,
        _resolve_launch_mode_and_status,
    )

    tpl = UiTemplatesMixin()
    assert _format_launch_mmss(None) == "--:--"
    assert _format_launch_mmss(125) == "02:05"

    # Mode and status branches
    assert _resolve_launch_mode_and_status("POWERING_ON", "unlocked", "online", "workspace", "Happ", 1)[0].startswith("Разблок + Сетап")
    assert _resolve_launch_mode_and_status("POWERING_ON", "login_screen", "online", "game", "CS2", 1)[0].startswith("Разблок + Игра")
    assert _resolve_launch_mode_and_status("UNLOCKING", "locked", "online", "unlock", None, 2)[2].startswith("Ввод пароля")
    assert _resolve_launch_mode_and_status("UNLOCK_FAILED", "login_screen", "online", None, None, 1)[2] == "Сбой ввода пароля"
    assert _resolve_launch_mode_and_status("POWERING_ON", "unknown", "online", "skip", None, 0)[0] == "Без авторазблокировки"
    assert _resolve_launch_mode_and_status("POWERING_ON", "unknown", "offline", None, None, 0)[0] == "Ожидание выбора режима"

    tags = {"check": "✓", "spinner": "⟳", "clock": "🕒", "lock": "🔒", "cross": "✕", "apps": "A", "game": "G"}
    lines_ws = _build_launch_log_lines("UNLOCKING", 30, "unknown", "online", "workspace", "INCY", 10, None, None, tags)
    assert any("Инициализация экрана входа" in ln for ln in lines_ws)
    assert any("Авторазблок в очереди" in ln for ln in lines_ws)
    lines_game = _build_launch_log_lines("UNLOCK_FAILED", 40, "login_screen", "offline", "game", "Dota", None, 20, None, tags)
    assert any("Ошибка ввода пароля" in ln for ln in lines_game)
    assert any("Игровой сетап" in ln for ln in lines_game)
    lines_skip = _build_launch_log_lines("DONE", 50, "unlocked", "online", "skip", None, 10, 20, 30, tags)
    assert any("Сессия разблокирована" in ln for ln in lines_skip)

    # activity_card_text empty + long app name + truncation
    assert "пока нет" in tpl.activity_card_text([], "2026-12-22")
    long_items = [{"app_name": "X" * 120, "total_duration": 3700, "emoji_id": "123"} for _ in range(12)]
    act = tpl.activity_card_text(long_items, "2026-12-22")
    assert "1ч 1м" in act and "…" in act

    # console_card_text executing vs idle
    assert "Выполняется" in tpl.console_card_text(target="system", shell="cmd", last_cmd="<b>ls</b>", is_executing=True)
    assert "Готова" in tpl.console_card_text(target="desktop", shell="powershell", is_executing=False)

    # power_menu_text branches
    for st, sess, desk, esp in (
        ("READY", "unlocked", "online", "online"),
        ("DEGRADED", "locked", "offline", "offline"),
        ("OFFLINE", "custom_state", "pending", "unknown"),
    ):
        txt = tpl.power_menu_text(
            SimpleNamespace(state=SimpleNamespace(value=st), label="🟢 Тест", reason="Причина"),
            session=sess,
            desktop_status=desk,
            esp_status=esp,
        )
        assert "ПК и экран" in txt and "Причина" in txt

    # sound_menu_text branches
    assert "без звука" in tpl.sound_menu_text({"percent": 40, "muted": True})
    assert "без звука" in tpl.sound_menu_text({"percent": None, "muted": True})
    assert "40%" not in tpl.sound_menu_text({"percent": None, "muted": False})
    assert "55%" in tpl.sound_menu_text(55)
    assert "Управление звуком" in tpl.sound_menu_text(None)
    assert "Программы" in tpl.apps_menu_text()
    assert "42" in tpl.history_menu_text(42)
    assert "VPN" in tpl.workspace_vpn_choice_text()


def test_monitoring_router_offline_errors_and_led_actions():
    from types import SimpleNamespace

    from vds_bot.routers import monitoring_router as mr

    app = MagicMock()
    app.ui.templates.back_button.return_value = [{"text": "Назад", "callback_data": "menu"}]
    app.ui.templates.history_menu_markup.return_value = {"inline_keyboard": []}
    app.ui.templates.monitoring_menu_markup.return_value = {"inline_keyboard": []}
    app.ui.templates.led_menu_markup.return_value = {"inline_keyboard": []}
    app.ui.templates.led_palette_markup.return_value = {"inline_keyboard": []}
    app.monitoring.dashboard_text.return_value = "DASH"
    app.monitoring.history.stats.return_value = {"count": 10}
    app.pending = SimpleNamespace(screenshots={}, telemetry_cmd_ids={}, telemetry_views={}, timestamps={})
    app.card_leases = {}

    # monitoring_menu, led_menu, led_palette
    assert mr.route_monitoring_callback(app, "monitoring_menu", 1, 2, "cb") is True
    assert mr.route_monitoring_callback(app, "led_menu", 1, 2, "cb") is True
    assert mr.route_monitoring_callback(app, "led_palette", 1, 2, "cb") is True
    assert mr.route_monitoring_callback(app, "history_menu", 1, 2, "cb") is True

    # Offline guards
    app.mqtt.desktop_status = "offline"
    app.ui.answer_callback.reset_mock()
    assert mr.route_monitoring_callback(app, "menu_activity", 1, 2, "cb") is True
    assert mr.route_monitoring_callback(app, "screenshot", 1, 2, "cb") is True
    assert mr.route_monitoring_callback(app, "telemetry_now", 1, 2, "cb") is True
    assert app.ui.answer_callback.call_count == 3
    assert all(call.kwargs.get("alert") is True for call in app.ui.answer_callback.call_args_list)

    # Online screenshot & telemetry MQTT failure paths
    app.mqtt.desktop_status = "online"
    app.mqtt.generate_command_id = lambda _p: "desk-1"
    app.mqtt.publish_desktop_action.return_value = None
    assert mr.route_monitoring_callback(app, "screenshot", 1, 2, "cb") is True
    assert not app.pending.screenshots
    assert mr.route_monitoring_callback(app, "telemetry_now", 1, 2, "cb") is True
    assert not app.pending.telemetry_cmd_ids

    # Screenshot fallback when generate_command_id is absent
    del app.mqtt.generate_command_id
    app.mqtt.publish_desktop_action.return_value = None
    assert mr.route_monitoring_callback(app, "screenshot", 1, 2, "cb") is True

    # Activity query MQTT failure cleans up pending
    app.mqtt.query_activity.return_value = False
    app.pending_activity_store = MagicMock()
    assert mr.route_monitoring_callback(app, "menu_activity", 1, 2, "cb") is True

    # Unknown chart period
    app.ui.answer_callback.reset_mock()
    assert mr.route_monitoring_callback(app, "history:99y", 1, 2, "cb") is True
    assert app.ui.answer_callback.call_args.kwargs.get("alert") is True

    # LED offline + invalid brightness + unknown preset + MQTT failure
    app.mqtt.esp_status = "offline"
    app.ui.answer_callback.reset_mock()
    assert mr.route_monitoring_callback(app, "led_action:on", 1, 2, "cb") is True
    assert app.ui.answer_callback.call_args.kwargs.get("alert") is True

    app.mqtt.esp_status = "online"
    app.mqtt.publish_esp_action.return_value = None
    for cb in ("led_action:on", "led_action:off", "led_action:bright:bad", "led_action:bright:128", "led_action:preset:999", "led_action:preset:1", "led_action:mystery"):
        assert mr.route_monitoring_callback(app, cb, 1, 2, "cb") is True

    # LED bright success clamps to 0..255
    app.mqtt.publish_esp_action.return_value = "esp-1"
    app.ui.answer_callback.reset_mock()
    assert mr.route_monitoring_callback(app, "led_action:bright:300", 1, 2, "cb") is True
    assert app.user_led_brightness == 255
    assert "100%" in app.ui.answer_callback.call_args.args[1]
