"""Tests for monitoring dashboard formatting, menu navigation view state, and auto-refresh behavior."""

import json
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import vds_bot.monitoring as monitoring_mod
from vds_bot.bot import PcControlBotApp, resolve_menu_view
from vds_bot.health_engine import HealthEngine
from vds_bot.monitoring import MonitoringManager
from vds_bot.mqtt_gateway import TOPIC_TELEMETRY, MqttGateway
from vds_bot.routers.antigravity_router import _resolve_account_id
from vds_bot.telegram_ui import TelegramBotApi


class FakeMqtt:
    system_status = "online"
    system_session = "unlocked"
    desktop_status = "online"
    esp_status = "online"
    mqtt_online = True

    def __init__(self):
        self.health = HealthEngine()
        self.health.update("mqtt_broker", "online")
        self.health.update("windows_system", "online", ts=time.time())
        self.health.update("windows_desktop", "online", ts=time.time())
        self.health.update("windows_session", "unlocked", ts=time.time())
        self.health.update("telemetry", "fresh", ts=time.time())
        self.health.update("esp", "online", ts=time.time())


class FakeHistory:
    def insert(self, payload):
        self.payload = payload


def test_dashboard_uses_nested_agent_telemetry_schema():
    manager = MonitoringManager.__new__(MonitoringManager)
    manager.mqtt = FakeMqtt()
    manager.history = FakeHistory()
    manager.alerts = {}
    manager.latest_telemetry = None
    manager.latest_received_at = 0.0
    manager.process_telemetry(
        {
            "timestamp": 1_700_000_000,
            "uptime_seconds": 2820,
            "session_seconds": 2760,
            "user_active": True,
            "active_application": "Google Chrome",
            "cpu": {"load_percent": 9, "temp_c": 47},
            "gpu": {"load_percent": 14, "temp_c": 37, "power_w": 9.7},
            "memory": {"used_percent": 51, "used_gb": 8.7, "total_gb": 17.1},
            "disks": [
                {"drive": "C:", "used_percent": 87.5, "free_gb": 63.9},
                {"drive": "E:", "used_percent": 55.4, "free_gb": 114.1},
            ],
        }
    )
    text = manager.dashboard_text()
    for expected in ("Google Chrome", "CPU: 9% · 47°C", "GPU: 14% · 37°C · 9.7 Вт", "[C:] 87.5%", "[E:] 55.4%"):
        assert expected in text, text


def test_gateway_accepts_legacy_telemetry_timestamp():
    gateway = MqttGateway.__new__(MqttGateway)
    gateway.health = HealthEngine()
    events = []
    gateway._emit_health_state = lambda: None
    gateway._emit = lambda name, data: events.append((name, data))

    message = type(
        "Message",
        (),
        {
            "topic": TOPIC_TELEMETRY,
            "payload": json.dumps({"timestamp": int(time.time())}).encode(),
            "retain": False,
        },
    )()
    gateway._on_message(None, None, message)

    assert gateway.health.get_status("telemetry") == "fresh"
    assert events and events[-1][0] == "telemetry"


@pytest.mark.parametrize(("memory", "expected"), [
    ({"used_percent": 54.9, "used_gb": 9.4, "total_gb": 17.1}, "54.9% · 8.8 ГиБ / 15.9 ГиБ"),
    ({"used_percent": 54.9, "used_bytes": int(8.74 * 2**30), "total_bytes": 17_098_002_432,
      "used_gb": 9.4, "total_gb": 17.1}, "54.9% · 8.7 ГиБ / 15.9 ГиБ"),
    ({"used_percent": 0, "used_bytes": 0, "total_bytes": 16 * 2**30}, "0.0% · 0.0 ГиБ / 16.0 ГиБ"),
    ({}, "н/д · н/д / н/д"),
])
def test_dashboard_displays_ram_in_binary_units(tmp_path, memory, expected):
    manager = MonitoringManager(None, FakeMqtt(), history_db_path=tmp_path / "history.db")
    manager.process_telemetry({"memory": memory})
    assert f"RAM: {expected}" in manager.dashboard_text()


def test_dashboard_renders_media_playback_when_active():
    manager = MonitoringManager.__new__(MonitoringManager)
    fake_mqtt = FakeMqtt()
    fake_mqtt.last_media_state = {
        "active": True,
        "title": "ZAN PREPORAN",
        "artist": "home4circus",
        "is_playing": True,
        "is_liked": True,
    }
    manager.mqtt = fake_mqtt
    manager.history = FakeHistory()
    manager.alerts = {}
    manager.latest_telemetry = None
    manager.latest_received_at = 0.0
    manager.latest_desktop_at = 0.0
    manager.process_telemetry({"active_application": "Visual Studio Code"})
    text = manager.dashboard_text()
    assert f'├ Открыт: <tg-emoji emoji-id="{monitoring_mod.EMOJI_DEFAULT_APP}">🪟</tg-emoji> Visual Studio Code' in text
    assert "ZAN PREPORAN" in text
    assert "home4circus" in text
    assert f'<tg-emoji emoji-id="{monitoring_mod.EMOJI_PLAYER_PLAY}">▶️</tg-emoji>' in text
    assert f'<tg-emoji emoji-id="{monitoring_mod.EMOJI_PLAYER_HEART}">❤️</tg-emoji>' in text
    assert (
        f' └ Музыка: <tg-emoji emoji-id="{monitoring_mod.EMOJI_PLAYER_PLAY}">▶️</tg-emoji> '
        f'ZAN PREPORAN — home4circus '
        f'<tg-emoji emoji-id="{monitoring_mod.EMOJI_PLAYER_HEART}">❤️</tg-emoji>'
    ) in text


def test_dashboard_omits_media_when_inactive():
    manager = MonitoringManager.__new__(MonitoringManager)
    fake_mqtt = FakeMqtt()
    fake_mqtt.last_media_state = {"active": False}
    manager.mqtt = fake_mqtt
    manager.history = FakeHistory()
    manager.alerts = {}
    manager.latest_telemetry = None
    manager.latest_received_at = 0.0
    manager.latest_desktop_at = 0.0
    manager.process_telemetry({"active_application": "Visual Studio Code"})
    text = manager.dashboard_text()
    assert "Музыка:" not in text
    assert f'└ Открыт: <tg-emoji emoji-id="{monitoring_mod.EMOJI_DEFAULT_APP}">🪟</tg-emoji> Visual Studio Code' in text


def test_main_menu_markup_excludes_player_and_activity():
    ui = TelegramBotApi("dummy_token")
    markup = ui.main_menu_markup()
    callbacks = [btn["callback_data"] for row in markup["inline_keyboard"] for btn in row]
    assert "menu_player" not in callbacks
    assert "menu_activity" not in callbacks


def test_main_menu_markup_structure_and_custom_emojis():
    from vds_bot import ui_icons

    ui = TelegramBotApi("dummy_token")
    markup = ui.main_menu_markup()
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
    markup = ui.settings_menu_markup()
    callbacks = [btn["callback_data"] for row in markup["inline_keyboard"] for btn in row]
    assert "monitoring_menu" in callbacks
    assert "history_menu" in callbacks
    assert "physical_button" in callbacks
    assert "menu" in callbacks


def test_is_user_in_telegram_on_pc():
    app = PcControlBotApp.create_for_tests(mqtt=MagicMock(), monitoring=MagicMock())

    app.mqtt.system_session = "unlocked"
    app.monitoring.telemetry_age.return_value = 5.0
    app.monitoring.latest_telemetry = {
        "active_application": "AyuGram.exe",
        "idle_seconds": 10,
    }
    assert app.scheduler.is_user_in_telegram_on_pc() is True

    app.monitoring.latest_telemetry["active_application"] = "telegram.exe"
    assert app.scheduler.is_user_in_telegram_on_pc() is True

    app.monitoring.latest_telemetry["active_application"] = "chrome.exe"
    assert app.scheduler.is_user_in_telegram_on_pc() is False

    app.monitoring.latest_telemetry["active_application"] = "AyuGram.exe"
    app.mqtt.system_session = "locked"
    assert app.scheduler.is_user_in_telegram_on_pc() is False

    app.mqtt.system_session = "unlocked"
    app.monitoring.latest_telemetry["idle_seconds"] = 600
    assert app.scheduler.is_user_in_telegram_on_pc() is False

    app.monitoring.latest_telemetry["idle_seconds"] = 10
    app.monitoring.telemetry_age.return_value = 45.0
    assert app.scheduler.is_user_in_telegram_on_pc() is False

    app.mqtt.system_session = "unknown"
    app.mqtt.desktop_status = "online"
    app.monitoring.telemetry_age.return_value = 5.0
    assert app.scheduler.is_user_in_telegram_on_pc() is True


def test_dashboard_auto_refresh_every_10s():
    app = PcControlBotApp.create_for_tests(
        mqtt=MagicMock(),
        monitoring=MagicMock(),
        ui=MagicMock(),
        active_main_menu_message_id=999,
        current_menu_view="main",
        last_dashboard_auto_refresh=100.0,
    )
    app._main_menu_markup = MagicMock(return_value={"inline_keyboard": []})
    app.scheduler.is_user_in_telegram_on_pc = MagicMock(return_value=True)
    app.monitoring.dashboard_text.return_value = "Dashboard Updated"

    app.scheduler.check_dashboard_auto_refresh(105.0)
    assert app.ui.send_message.call_count == 0

    app.scheduler.check_dashboard_auto_refresh(110.1)
    assert app.ui.send_message.call_count == 1
    assert app.last_dashboard_auto_refresh == 110.1

    app.scheduler.is_user_in_telegram_on_pc.return_value = False
    app.scheduler.check_dashboard_auto_refresh(125.0)
    assert app.ui.send_message.call_count == 1

    app.scheduler.is_user_in_telegram_on_pc.return_value = True
    app.current_menu_view = "settings_menu"
    app.scheduler.check_dashboard_auto_refresh(135.0)
    assert app.ui.send_message.call_count == 1


def test_system_telemetry_preserves_desktop_session_fields():
    manager = MonitoringManager.__new__(MonitoringManager)
    manager.mqtt = FakeMqtt()
    manager.history = FakeHistory()
    manager.alerts = {}
    manager.latest_telemetry = None
    manager.latest_received_at = 0.0
    manager.latest_desktop_at = 0.0

    desktop_data = {
        "agent_mode": "desktop",
        "session_seconds": 3600,
        "active_application": "Happ.exe",
        "active_application_emoji_id": "5251339414830880848",
        "user_active": True,
        "cpu": {"load_percent": 10, "temp_c": 45},
    }
    manager.process_telemetry(desktop_data)
    assert manager.latest_telemetry["session_seconds"] == 3600
    assert manager.latest_telemetry["active_application"] == "Happ.exe"
    assert manager.latest_telemetry["user_active"] is True

    system_data = {
        "agent_mode": "system",
        "cpu": {"load_percent": 15, "temp_c": 48},
        "uptime_seconds": 7200,
    }
    manager.process_telemetry(system_data)

    assert manager.latest_telemetry["session_seconds"] == 3600
    assert manager.latest_telemetry["active_application"] == "Happ.exe"
    assert manager.latest_telemetry["active_application_emoji_id"] == "5251339414830880848"
    assert manager.latest_telemetry["user_active"] is True
    assert manager.latest_telemetry["cpu"]["load_percent"] == 15
    assert manager.latest_telemetry["uptime_seconds"] == 7200


def test_dashboard_formats_telegram_chat_title():
    manager = MonitoringManager.__new__(MonitoringManager)
    manager.mqtt = FakeMqtt()
    manager.history = FakeHistory()
    manager.alerts = {}
    manager.latest_telemetry = None
    manager.latest_received_at = 0.0
    manager.latest_desktop_at = 0.0

    manager.process_telemetry({
        "agent_mode": "desktop",
        "active_application": "AyuGram.exe",
        "active_window_title": "(1) PC Control @ W1bbex! (2029400)",
        "active_application_emoji_id": "5251740431632344455",
    })
    text = manager.dashboard_text()
    assert "Telegram — PC Control" in text


def test_dashboard_uses_telegram_icon_until_ayugram_icon_syncs(tmp_path):
    from vds_bot.monitoring import ICONS

    manager = MonitoringManager(None, FakeMqtt(), history_db_path=tmp_path / "history.db")
    telemetry = {
        "agent_mode": "desktop",
        "active_application": "AyuGram_Fix.exe",
        "active_window_title": "PC Control @ Test! (123)",
    }
    manager.process_telemetry(telemetry)
    assert f'emoji-id="{ICONS["app_telegram"]}">🪟</tg-emoji> Telegram — PC Control' in manager.dashboard_text()

    manager.process_telemetry({**telemetry, "active_application_emoji_id": "123456"})
    assert 'emoji-id="123456">🪟</tg-emoji> Telegram — PC Control' in manager.dashboard_text()


def test_dashboard_auto_refresh_every_5s_in_pc_control_chat():
    app = PcControlBotApp.create_for_tests(
        mqtt=MagicMock(),
        monitoring=MagicMock(),
        ui=MagicMock(),
        active_main_menu_message_id=999,
        current_menu_view="main",
        last_dashboard_auto_refresh=100.0,
    )
    app._main_menu_markup = MagicMock(return_value={"inline_keyboard": []})
    app.scheduler.is_user_in_telegram_on_pc = MagicMock(return_value=True)
    app.monitoring.latest_telemetry = {"in_pc_control_chat": True}
    app.monitoring.dashboard_text.return_value = "Dashboard Fast"

    app.scheduler.check_dashboard_auto_refresh(104.0)
    assert app.ui.send_message.call_count == 0

    app.scheduler.check_dashboard_auto_refresh(105.1)
    assert app.ui.send_message.call_count == 1
    assert app.last_dashboard_auto_refresh == 105.1


def test_session_lines_cover_active_idle_locked_and_offline_states():
    manager = MonitoringManager.__new__(MonitoringManager)
    fake_mqtt = FakeMqtt()
    manager.mqtt = fake_mqtt
    manager.history = FakeHistory()
    manager.alerts = {}
    manager.latest_received_at = time.time()

    fake_mqtt.system_session = "unlocked"
    icon, dur = manager._session_lines({"user_active": True, "session_seconds": 3600})
    assert "🟢" in icon
    assert dur == "1 ч"

    fake_mqtt.system_session = "unknown"
    fake_mqtt.desktop_status = "online"
    icon, dur = manager._session_lines({"user_active": True, "session_seconds": 120})
    assert "🟢" in icon
    assert dur == "2 мин"

    icon, dur = manager._session_lines({"user_active": False, "session_seconds": 60})
    assert "🟡" in icon
    assert dur == "1 мин"

    fake_mqtt.system_session = "locked"
    icon, dur = manager._session_lines({"user_active": True, "session_seconds": 120})
    assert "🔴" in icon
    assert monitoring_mod.EMOJI_STATUS_INACTIVE in icon
    assert dur == "н/д"

    fake_mqtt.system_session = "unknown"
    fake_mqtt.desktop_status = "offline"
    manager.latest_received_at = 0.0
    icon, dur = manager._session_lines({})
    assert "🔴" in icon
    assert monitoring_mod.EMOJI_STATUS_INACTIVE in icon
    assert dur == "н/д"


def test_sound_menu_markup_has_numeric_custom_emoji_ids():
    ui = TelegramBotApi("dummy_token")
    markup = ui.sound_menu_markup()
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


def test_dashboard_renders_adaptive_os_emoji_for_windows_and_linux():
    manager = MonitoringManager.__new__(MonitoringManager)
    manager.mqtt = FakeMqtt()
    manager.history = FakeHistory()
    manager.alerts = {}
    manager.latest_telemetry = None
    manager.latest_received_at = 0.0

    manager.process_telemetry({
        "timestamp": int(time.time()),
        "os": "windows",
        "windows": "Windows 10 Pro",
        "user_active": True,
        "cpu": {"load_percent": 12},
    })
    assert manager.get_os_type() == "windows"
    win_tag = manager.header_os_tag()
    assert monitoring_mod.EMOJI_OS_WINDOWS in win_tag
    assert "🪟" in win_tag
    win_dashboard = manager.dashboard_text()
    assert f"{win_tag} <b>PC Control</b>" in win_dashboard

    manager.process_telemetry({
        "timestamp": int(time.time()),
        "os": "linux",
        "user_active": True,
        "cpu": {"load_percent": 5},
    })
    assert manager.get_os_type() == "linux"
    linux_tag = manager.header_os_tag()
    assert monitoring_mod.EMOJI_OS_LINUX in linux_tag
    assert "🐧" in linux_tag
    linux_dashboard = manager.dashboard_text()
    assert f"{linux_tag} <b>PC Control</b>" in linux_dashboard

    manager.mqtt.health.update("windows_system", "offline")
    manager.mqtt.health.update("windows_desktop", "offline")
    manager.mqtt.health.update("telemetry", "stale")
    unreachable_text = manager.dashboard_text()
    assert f"{linux_tag} <b>PC Control</b> — " in unreachable_text
    assert "Linux: " in unreachable_text


def test_dashboard_renders_warning_pulse_when_esp_offline():
    manager = MonitoringManager.__new__(MonitoringManager)
    fake_mqtt = FakeMqtt()
    fake_mqtt.health.update("mqtt_broker", "online")
    fake_mqtt.health.update("windows_system", "online", ts=time.time())
    fake_mqtt.health.update("windows_desktop", "online", ts=time.time())
    fake_mqtt.health.update("windows_session", "unlocked", ts=time.time())
    fake_mqtt.health.update("telemetry", "fresh", ts=time.time())
    fake_mqtt.health.update("esp", "offline", ts=time.time())
    fake_mqtt.esp_status = "offline"

    manager.mqtt = fake_mqtt
    manager.history = FakeHistory()
    manager.alerts = {}
    manager.latest_telemetry = None
    manager.latest_received_at = 0.0
    manager.latest_desktop_at = 0.0

    manager.process_telemetry({
        "timestamp": int(time.time()),
        "user_active": True,
        "session_seconds": 120,
        "cpu": {"load_percent": 15, "temp_c": 45},
        "memory": {"used_percent": 30, "used_gb": 4.8, "total_gb": 16.0},
        "disks": [{"drive": "C:", "used_percent": 50, "free_gb": 200}],
        "active_application": "Chrome",
    })

    dashboard = manager.dashboard_text()
    assert monitoring_mod.EMOJI_STATUS_WARNING in dashboard
    assert "В сети (ESP недоступна)" in dashboard
    assert "Модуль ESP8266 недоступен" in dashboard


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
    import vds_bot.bot as bot_mod

    monkeypatch.setattr(bot_mod, "ALLOWED_USER_ID", 12345)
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
    ui = TelegramBotApi("dummy_token")
    markup = ui.antigravity_card_markup({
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
    text_unmuted = ui.sound_menu_text(volume={"percent": 65, "muted": False})
    assert "65%" in text_unmuted
    assert "{'percent'" not in text_unmuted

    text_muted = ui.sound_menu_text(volume={"percent": 30, "muted": True})
    assert "30%" in text_muted
    assert "без звука" in text_muted


def test_monitoring_media_escape_does_not_break_entities():
    """Verify truncating long track names does not break HTML entities like &amp;."""
    mgr = MonitoringManager.__new__(MonitoringManager)
    mgr.mqtt = MagicMock()
    mgr.mqtt.health.evaluate_pc_state.return_value = MagicMock(state="READY", label="В сети")
    mgr.latest_telemetry = {"cpu": {"load": 10}, "timestamp": int(time.time())}
    mgr.latest_received_at = time.time()
    mgr.is_shutting_down = lambda: False
    mgr.get_os_type = lambda t=None: "windows"
    mgr.header_os_tag = lambda t=None: "🪟"

    long_title = "A & B & C & D & E & F & G & H & I & J & K & L & M & N & O & P & Q"
    media_state = {
        "active": True,
        "title": long_title,
        "artist": "Artist & Band <Rock>",
        "is_playing": True,
        "is_liked": True,
    }
    card = mgr.dashboard_text(media_state=media_state)
    assert "&amp;" in card
    # Should not contain severed entity fragments like &am or &a
    assert "&am " not in card
    assert "& " not in card

def test_ui_templates_escape_html_clamp_limits_and_hash_long_callbacks():
    api = TelegramBotApi("123:TOKEN")
    cap = api.player_card_caption({
        "active": True,
        "title": "X" * 900,
        "artist": "Y" * 400,
        "position": -5,
        "duration": -10,
    })
    assert len(cap) <= 1024
    assert "-0" not in cap

    ag_text = api.antigravity_card_text({
        "accounts": [
            {
                "id": "a" * 80,
                "email": "user@example.com",
                "is_active": True,
            }
        ],
        "active": {
            "name": "Acc",
            "email": "user@example.com",
            "reset_time": "<soon>",
            "models_quota": {
                "custom-id": {"name": "<Model&Test>", "percentage": None},
            },
        },
    })
    assert "<Model&Test>" not in ag_text
    assert "&lt;Model&amp;Test&gt;" in ag_text
    assert "&lt;soon&gt;" in ag_text

    long_id = "account-" + ("z" * 80)
    markup = api.antigravity_card_markup({
        "accounts": [{"id": long_id, "email": "user@example.com", "is_active": False}]
    })
    switch_cbs = [
        btn["callback_data"]
        for row in markup["inline_keyboard"]
        for btn in row
        if btn.get("callback_data", "").startswith("ag_switch:") and btn["callback_data"] != "ag_switch:auto"
    ]
    assert len(switch_cbs) == 1
    assert len(switch_cbs[0].encode("utf-8")) <= 64
    assert switch_cbs[0].startswith("ag_switch:#")

    app = MagicMock()
    app.latest_antigravity_data = {"accounts": [{"id": long_id, "email": "user@example.com"}]}
    assert _resolve_account_id(app, switch_cbs[0].split(":", 1)[1]) == long_id
    api.close_sessions()

def test_ui_sound_menu_markup_has_two_by_two_grid():
    """Verify sound menu organizes volume options into 2 rows of 2 buttons for mobile ergonomics."""
    ui = TelegramBotApi("dummy_token")
    markup = ui.sound_menu_markup()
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
    ui = TelegramBotApi("dummy_token")
    large_account_list = [{"id": f"acc_{i}", "email": f"acc{i}@test.com", "min_quota": 80} for i in range(50)]
    markup = ui.antigravity_card_markup({"accounts": large_account_list})
    rows = markup["inline_keyboard"]

    # Filter switch rows for accounts (containing ag_switch:acc_)
    switch_rows = [r for r in rows if any("ag_switch:acc_" in str(btn.get("callback_data", "")) for btn in r)]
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
    """Verify pressing 'menu' clears console_active_chat_id and pending_activity_*."""
    from vds_bot.routers.monitoring_router import route_monitoring_callback

    app = MagicMock()
    app.console_active_chat_id = 12345
    app.pending_activity_chat_id = 12345
    app.pending_activity_msg_id = 555
    app.pending_activity_requested_at = time.time()
    app.monitoring.dashboard_text.return_value = "Dashboard"
    app._main_menu_markup.return_value = {}

    handled = route_monitoring_callback(app, "menu", chat_id=12345, message_id=888, callback_id="cb_menu")
    assert handled is True
    assert app.console_active_chat_id is None
    assert app.pending_activity_chat_id is None
    assert app.pending_activity_msg_id is None
    assert app.pending_activity_requested_at is None

def test_ui_templates_antigravity_accounts_does_not_split_html_entities():
    """Verify antigravity_card_text trims whole lines to fit in 4000 chars without slicing HTML tags."""
    from vds_bot.ui_templates import UiTemplatesMixin

    ui = UiTemplatesMixin()
    # Create 80 dummy accounts with HTML names
    accounts = [
        {"id": f"acc_{i}", "email": f"user{i}@example.com", "name": f"<b>User {i}</b>", "min_quota": 80, "is_active": (i == 0)}
        for i in range(80)
    ]
    active_acc = accounts[0]
    active_acc["models_quota"] = {f"model_{j}": {"percentage": 90} for j in range(10)}

    text = ui.antigravity_card_text({"accounts": accounts, "active": active_acc, "is_running": True})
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
    mock_app.ui.led_palette_markup.return_value = {"inline_keyboard": []}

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

    mode, detail, label = resolve_target_mode_info(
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

    text, markup = get_unlock_failed_markup("Failed due to <b>XSS</b> <script>")
    assert "&lt;script&gt;" in text
    assert "&lt;b&gt;XSS&lt;/b&gt;" in text
    assert "<script>" not in text


def test_antigravity_card_handles_null_accounts_bad_reset_time_and_overflow():
    from vds_bot.routers.antigravity_router import route_antigravity_callback
    from vds_bot.ui_markups import UiMarkupsMixin
    from vds_bot.ui_templates import UiTemplatesMixin

    tmpl = UiTemplatesMixin()
    assert "Список аккаунтов пуст" in tmpl.antigravity_card_text({"accounts": None})

    text = tmpl.antigravity_card_text({
        "accounts": [
            {
                "id": "a0",
                "email": "a0@example.com",
                "name": "Active",
                "is_active": True,
                "reset_time": 12345,
                "quota_groups": [{"display_name": "G1", "buckets": [{"percentage": "bad"}]}],
            }
        ],
        "active": {
            "email": "a0@example.com",
            "name": "Active",
            "reset_time": 12345,
            "quota_groups": [{"display_name": "G1", "buckets": [{"percentage": "bad"}]}],
        },
        "is_running": True,
    })
    assert "12345" in text

    markups = UiMarkupsMixin()
    many_accounts = [{"id": f"id{i}", "email": f"u{i}@ex.com", "min_quota": 50} for i in range(30)]
    kb = markups.antigravity_card_markup({"accounts": many_accounts})["inline_keyboard"]
    assert any(b.get("callback_data") == "ag_overflow_info" for row in kb for b in row)

    app = MagicMock()
    assert route_antigravity_callback(app, "ag_overflow_info", 123, 1, "cb1") is True
    assert "25" in app.ui.answer_callback.call_args[0][1]

    stealth_kb = markups.stealth_menu_markup(active=True)["inline_keyboard"]
    assert stealth_kb[-1][0]["callback_data"] == "power_menu"


def test_gateway_drops_retained_stale_telemetry_before_monitoring(tmp_path):
    gw = MqttGateway.__new__(MqttGateway)
    gw.health = HealthEngine()
    gw._emit_health_state = lambda: None

    manager = MonitoringManager(None, gw, history_db_path=tmp_path / "history.db")
    gw._emit = lambda name, data: manager.process_telemetry(data) if name == "telemetry" else None

    stale_ts = time.time() - 3600.0
    msg = SimpleNamespace(
        topic=TOPIC_TELEMETRY,
        payload=json.dumps({"ts": stale_ts, "boot_id": "old-boot", "cpu": {"temp_c": 99}}).encode("utf-8"),
        retain=True,
    )
    gw._on_message(None, None, msg)

    assert gw.health.get_status("telemetry") == "stale"
    assert manager.latest_telemetry is None
    assert manager.latest_received_at == 0.0
    assert manager.telemetry_age() is None


def test_gateway_drops_pre_shutdown_telemetry_and_fresh_retained_preserves_age(tmp_path):
    gw = MqttGateway.__new__(MqttGateway)
    gw.health = HealthEngine()
    gw._emit_health_state = lambda: None
    manager = MonitoringManager(None, gw, history_db_path=tmp_path / "history.db")
    gw._emit = lambda name, data: manager.process_telemetry(data) if name == "telemetry" else None

    now = time.time()
    gw.health.set_graceful_shutdown(ts=now)
    pre_shutdown_msg = SimpleNamespace(
        topic=TOPIC_TELEMETRY,
        payload=json.dumps({"ts": now - 5.0, "boot_id": "boot-1", "cpu": {"temp_c": 98}}).encode("utf-8"),
        retain=True,
    )
    gw._on_message(None, None, pre_shutdown_msg)
    assert manager.latest_telemetry is None

    gw2 = MqttGateway.__new__(MqttGateway)
    gw2.health = HealthEngine()
    gw2._emit_health_state = lambda: None
    manager2 = MonitoringManager(None, gw2, history_db_path=tmp_path / "history2.db")
    gw2._emit = lambda name, data: manager2.process_telemetry(data) if name == "telemetry" else None

    fresh_retained_ts = time.time() - 25.0
    fresh_msg = SimpleNamespace(
        topic=TOPIC_TELEMETRY,
        payload=json.dumps({"ts": fresh_retained_ts, "boot_id": "boot-2", "cpu": {"load_percent": 15}}).encode("utf-8"),
        retain=True,
    )
    gw2._on_message(None, None, fresh_msg)

    assert gw2.health.get_status("telemetry") == "fresh"
    assert manager2.latest_telemetry is not None
    assert "_retained" not in manager2.latest_telemetry
    age = manager2.telemetry_age()
    assert age is not None and 24.0 <= age <= 35.0


def test_history_chart_coalesces_rapid_clicks_and_discards_stale_result(monkeypatch):
    from vds_bot.routers.monitoring_router import route_monitoring_callback

    first_started = threading.Event()
    release_first = threading.Event()
    sent_done = threading.Event()
    rendered = []
    sent_captions = []

    ui = MagicMock()

    def fake_send_photo(_chat_id, _chart_bytes, **_kwargs):
        sent_captions.append(_kwargs.get("caption", ""))
        sent_done.set()
        return {"message_id": 500}

    ui.send_photo.side_effect = fake_send_photo

    monitoring = MagicMock()

    def fake_render_chart(_seconds, title):
        rendered.append(title)
        if title == "1 час":
            first_started.set()
            assert release_first.wait(timeout=5.0)
        return (f"png-{title}".encode("utf-8"), 5)

    monitoring.history.render_chart.side_effect = fake_render_chart

    app = PcControlBotApp.create_for_tests(
        ui=ui,
        mqtt=MagicMock(),
        power_flow=MagicMock(),
        physical_btn=MagicMock(),
        monitoring=monitoring,
        allowed_user_id=123,
    )

    orig_thread = threading.Thread
    spawned = []

    def counting_thread(*args, **kwargs):
        t = orig_thread(*args, **kwargs)
        spawned.append(t)
        return t

    monkeypatch.setattr("vds_bot.routers.monitoring_router.threading.Thread", counting_thread)

    assert route_monitoring_callback(app, "history:1h", 123, 1, "cb1") is True
    assert first_started.wait(timeout=5.0)

    assert route_monitoring_callback(app, "history:6h", 123, 1, "cb2") is True
    assert route_monitoring_callback(app, "history:24h", 123, 1, "cb3") is True
    assert route_monitoring_callback(app, "history:7d", 123, 1, "cb4") is True
    assert route_monitoring_callback(app, "history:30d", 123, 1, "cb5") is True

    assert len(spawned) == 1

    release_first.set()
    assert sent_done.wait(timeout=5.0)
    spawned[0].join(timeout=5.0)
    assert not spawned[0].is_alive()

    assert rendered == ["1 час", "30 дней"]
    assert len(sent_captions) == 1
    assert "30 дней" in sent_captions[0]
    assert app._chart_render_slots[123]["active"] is False


def test_chart_render_state_initializes_real_lock_for_magicmock_app():
    from vds_bot.routers.monitoring_router import _LOCK_TYPES, _get_chart_render_state

    mock_app = MagicMock()
    lock, slots = _get_chart_render_state(mock_app)
    assert isinstance(lock, _LOCK_TYPES)
    assert isinstance(slots, dict)
