"""Tests for monitoring dashboard formatting, menu navigation view state, and auto-refresh behavior."""

import json
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import vds_bot.monitoring as monitoring_mod
from vds_bot.bot import PcControlBotApp
from vds_bot.health_engine import HealthEngine
from vds_bot.monitoring import MonitoringManager
from vds_bot.mqtt_gateway import TOPIC_TELEMETRY, MqttGateway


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
    from vds_bot.card_ownership import navigate_card

    navigate_card(app, "settings_menu", message_id=999)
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


def test_monitoring_preserves_stealth_mode_on_system_telemetry_and_escapes_html(tmp_path):
    from vds_bot.monitoring import MonitoringManager
    from vds_bot.power_ui import get_already_on_text
    from vds_bot.workspace_ui import build_setup_checklist_text

    mgr = MonitoringManager(MagicMock(), MagicMock(system_session="unlocked", desktop_status="online", esp_status="online"), history_db_path=tmp_path / "h.db")
    mgr.process_telemetry({"agent_mode": "desktop", "stealth_mode": True, "active_application": "A" * 120, "active_application_emoji_id": '1" onmouseover="x'})
    dash = mgr.dashboard_text({"active": True, "is_playing": True, "title": "Song", "ui_icons": {"tag_status_play": '2" onerror="y'}})
    assert 'onmouseover="' not in dash
    assert 'onerror="' not in dash
    assert "&quot;" in dash

    mgr.latest_desktop_at -= 30.0
    mgr.process_telemetry({"agent_mode": "system", "cpu": {"load_percent": 10}})
    assert mgr.latest_telemetry["stealth_mode"] is True

    assert "&lt;script&gt;" in build_setup_checklist_text("<script>", [], {})
    assert "&lt;b&gt;" in get_already_on_text("<b>bad</b>")


def test_mqtt_gateway_and_dispatcher_reject_non_dict_and_stale_retained_stealth(tmp_path):
    import json

    from vds_bot.bot import PcControlBotApp
    from vds_bot.monitoring import MonitoringManager
    from vds_bot.mqtt_dispatcher import unpack_screenshot_payload
    from vds_bot.mqtt_gateway import TOPIC_DESKTOP_STATUS, MqttGateway

    gw = MqttGateway("u", "p")
    gw._emit_health_state = MagicMock()
    gw._on_message(None, None, SimpleNamespace(topic=TOPIC_DESKTOP_STATUS, payload=json.dumps({"state": None}).encode(), retain=False))
    assert gw.desktop_status == "unknown"

    bad_hdr = json.dumps(["not-dict"]).encode("utf-8")
    with pytest.raises(ValueError, match="JSON object"):
        unpack_screenshot_payload(len(bad_hdr).to_bytes(4, "big") + bad_hdr + b"\xff\xd8")

    ui = MagicMock()
    app = PcControlBotApp.create_for_tests(
        ui=ui,
        mqtt=gw,
        monitoring=MonitoringManager(ui, gw, history_db_path=tmp_path / "mon.db"),
        allowed_user_id=123,
        active_stealth_card=(123, 55),
    )
    app.monitoring.latest_telemetry = {"stealth_mode": True}
    app.monitoring.latest_received_at = 100.0
    app.mqtt_dispatcher.on_mqtt_event(
        "telemetry",
        {"_retained": True, "agent_mode": "desktop", "stealth_mode": False, "ts": time.time() - 120.0},
    )
    assert app.monitoring.latest_telemetry["stealth_mode"] is True
    assert app.active_stealth_card == (123, 55)

    app.handle_callback({"id": "cb-nav", "message": {"chat": {"id": 123}, "message_id": 55}, "from": {"id": 123}, "data": "power_menu"})
    assert app.active_stealth_card is None


def test_monitoring_async_history_does_not_block_acks_on_sqlite_stall_or_error(tmp_path):
    from vds_bot.monitoring import MonitoringManager
    from vds_bot.mqtt_gateway import MqttGateway

    mgr = MonitoringManager(None, FakeMqtt(), history_db_path=tmp_path / "async_hist.db")
    insert_started = threading.Event()
    release_insert = threading.Event()
    recorded = []

    def stalled_insert(payload):
        if payload.get("stall"):
            insert_started.set()
            assert release_insert.wait(timeout=3.0)
            raise RuntimeError("simulated sqlite lock failure")
        recorded.append(payload.get("cpu", {}).get("load_percent"))

    mgr.history.insert = stalled_insert

    gw = MqttGateway("u", "p")
    gw.pending_commands["cmd-fast"] = {"action": "telemetry", "expires": int(time.time()) + 30}
    dispatched = []
    ack_seen = threading.Event()
    second_telem_seen = threading.Event()

    def on_event(ev, data):
        dispatched.append(ev)
        if ev == "telemetry":
            mgr.process_telemetry(data)
            if isinstance(data, dict) and data.get("stall") is False:
                second_telem_seen.set()
        elif ev == "ack":
            ack_seen.set()

    gw.on_event_callback = on_event
    gw._dispatch_thread = threading.Thread(target=gw._dispatch_loop, daemon=True)
    gw._dispatch_thread.start()
    try:
        t0 = time.monotonic()
        gw._emit("telemetry", {"stall": True, "cpu": {"temp_c": 92}})
        assert insert_started.wait(timeout=2.0)

        # Even while history.insert is blocked inside SQLite, subsequent telemetry + ACK dispatch immediately
        gw._emit("telemetry", {"stall": False, "cpu": {"load_percent": 44}})
        gw._handle_ack({"id": "cmd-fast", "result": "executed"})
        assert ack_seen.wait(timeout=1.0)
        assert second_telem_seen.wait(timeout=1.0)
        elapsed = time.monotonic() - t0
        assert elapsed < 1.0
        assert mgr.latest_telemetry == {"stall": False, "cpu": {"load_percent": 44}}
        assert "ack" in dispatched

        release_insert.set()
        assert mgr.flush_history(timeout=2.0) is True
        assert recorded == [44]
    finally:
        release_insert.set()
        mgr.stop(timeout=2.0)
        gw.stop()


def test_monitoring_ack_updates_metrics_without_overwriting_navigated_screen():
    """Verify delayed telemetry ACK updates monitoring state but skips editing card after user went back to main."""
    from vds_bot.bot import PcControlBotApp
    from vds_bot.routers.monitoring_router import route_monitoring_callback

    ui = MagicMock()
    mqtt = MagicMock(desktop_status="online", system_status="online")
    mqtt.publish_desktop_action.side_effect = lambda _a, command_id=None: command_id
    monitoring = MonitoringManager(ui, mqtt)
    app = PcControlBotApp.create_for_tests(
        ui=ui,
        mqtt=mqtt,
        monitoring=monitoring,
        power_flow=MagicMock(),
        physical_btn=MagicMock(),
        allowed_user_id=123,
        current_menu_view="monitoring_menu",
        active_main_menu_message_id=50,
    )
    app._main_menu_markup = MagicMock(return_value={"inline_keyboard": []})
    app.save_state = MagicMock()

    assert route_monitoring_callback(app, "telemetry_now", 123, 50, "cb-telem") is True
    cmd_id = next(iter(app.pending.telemetry_cmd_ids))

    # User presses Back -> returns to main menu before telemetry ACK arrives
    app.handle_callback({
        "id": "cb-back",
        "data": "menu",
        "from": {"id": 123},
        "message": {"chat": {"id": 123}, "message_id": 50},
    })
    assert app.current_menu_view == "main"
    ui.send_message.reset_mock()

    app.mqtt_dispatcher.on_mqtt_event("ack", {
        "id": cmd_id,
        "result": "executed",
        "data": {"cpu": {"load_percent": 37.0}},
    })
    assert monitoring.latest_telemetry["cpu"]["load_percent"] == 37.0
    ui.send_message.assert_not_called()


def test_dashboard_auto_refresh_persists_replaced_message_id():
    """Verify background dashboard auto-refresh saves replacement message_id so ticks don't spawn duplicates."""
    ui = MagicMock()
    ui.send_message.return_value = {"message_id": 1001}
    app = PcControlBotApp.create_for_tests(
        mqtt=MagicMock(),
        monitoring=MagicMock(),
        ui=ui,
        active_main_menu_message_id=999,
        current_menu_view="main",
        last_dashboard_auto_refresh=100.0,
    )
    app.save_state = MagicMock()
    app._main_menu_markup = MagicMock(return_value={"inline_keyboard": []})
    app.scheduler.is_user_in_telegram_on_pc = MagicMock(return_value=True)
    app.monitoring.dashboard_text.return_value = "Dashboard"

    app.scheduler.check_dashboard_auto_refresh(120.0)
    assert app.active_main_menu_message_id == 1001
    app.save_state.assert_called_once()


def test_card_ownership_unit_and_stale_lease_rejection():
    from vds_bot.card_ownership import (
        CardOwnership,
        capture_card_lease,
        is_card_owner,
        navigate_card,
        replace_card_message_id,
    )

    ownership = CardOwnership(chat_id=10, message_id=50, view="main", revision=1)
    lease_main = ownership.capture()
    assert ownership.is_owner(lease_main) is True

    # Replacing message_id requires matching expected_message_id
    assert ownership.replace_message_id(999, 51) is False
    assert ownership.replace_message_id(50, 51) is True
    assert ownership.is_owner(lease_main) is False

    rev = ownership.navigate("monitoring_menu", chat_id=10, message_id=51)
    assert rev == 2
    assert ownership.is_owner(lease_main) is False

    app = PcControlBotApp.create_for_tests(
        ui=MagicMock(),
        mqtt=MagicMock(),
        monitoring=MagicMock(),
        power_flow=MagicMock(),
        physical_btn=MagicMock(),
        allowed_user_id=123,
        active_main_menu_message_id=50,
        current_menu_view="main",
    )
    app_lease = capture_card_lease(app, view="main")
    assert is_card_owner(app, app_lease) is True
    assert replace_card_message_id(app, app_lease, 52) is True
    assert app.active_main_menu_message_id == 52

    navigate_card(app, "settings_menu", chat_id=123, message_id=52)
    assert app.current_menu_view == "settings_menu"
    assert app._menu_nav_gen == 1
    assert is_card_owner(app, app_lease) is False


def test_stale_antigravity_ack_and_timeout_do_not_clobber_navigated_menu():
    from vds_bot.routers.antigravity_router import route_antigravity_callback

    ui = MagicMock()
    mqtt = MagicMock(desktop_status="online")
    mqtt.publish_desktop_action.side_effect = lambda _a, _args, **_kw: _kw.get("command_id")
    app = PcControlBotApp.create_for_tests(
        ui=ui,
        mqtt=mqtt,
        monitoring=MagicMock(telemetry_age=MagicMock(return_value=100.0)),
        power_flow=MagicMock(),
        physical_btn=MagicMock(),
        allowed_user_id=123,
        current_menu_view="main",
        active_main_menu_message_id=50,
    )
    app._main_menu_markup = MagicMock(return_value={"inline_keyboard": []})
    app.save_state = MagicMock()

    assert route_antigravity_callback(app, "ag_refresh_live", 123, 50, "cb-ag") is True
    cmd_id = next(iter(app.pending.antigravity_cmd_ids))

    # User navigates back to main menu before Antigravity ACK arrives
    app.handle_callback({
        "id": "cb-menu",
        "data": "menu",
        "from": {"id": 123},
        "message": {"chat": {"id": 123}, "message_id": 50},
    })
    assert app.current_menu_view == "main"
    ui.send_message.reset_mock()

    fresh_overview = {"schema_version": 2, "accounts": [{"id": "a1", "email": "a@example.com"}], "settings": {}}
    app.mqtt_dispatcher.on_mqtt_event("ack", {"id": cmd_id, "result": "executed", "data": fresh_overview})
    assert app.latest_antigravity_data == fresh_overview
    assert app.current_menu_view == "main"
    ui.send_message.assert_not_called()

    # Stale timeout (both command_timeout and scheduler_tick) must not overwrite navigated view
    assert route_antigravity_callback(app, "ag_refresh_live", 123, 50, "cb-ag2") is True
    cmd_to = next(iter(app.pending.antigravity_cmd_ids))
    app.handle_callback({
        "id": "cb-menu2",
        "data": "menu",
        "from": {"id": 123},
        "message": {"chat": {"id": 123}, "message_id": 50},
    })
    ui.send_message.reset_mock()
    app.mqtt_dispatcher.on_mqtt_event("command_timeout", {"id": cmd_to})
    ui.send_message.assert_not_called()

    assert route_antigravity_callback(app, "ag_refresh_live", 123, 50, "cb-ag3") is True
    cmd_sched = next(iter(app.pending.antigravity_cmd_ids))
    app.pending.timestamps[cmd_sched] = time.time() - 100.0
    app.pending.deadlines[cmd_sched] = time.time() - 10.0
    app.handle_callback({
        "id": "cb-menu3",
        "data": "menu",
        "from": {"id": 123},
        "message": {"chat": {"id": 123}, "message_id": 50},
    })
    ui.send_message.reset_mock()
    app.scheduler.scheduler_tick()
    ui.send_message.assert_not_called()


def test_stale_inline_activity_and_queued_media_update_skip_navigated_card():
    from concurrent.futures import ThreadPoolExecutor

    from vds_bot.card_ownership import navigate_card
    from vds_bot.routers.monitoring_router import route_monitoring_callback

    ui = MagicMock()
    mqtt = MagicMock(desktop_status="online", system_status="online")
    mqtt.query_activity.return_value = True
    monitoring = MagicMock()
    monitoring.dashboard_text.return_value = "Dashboard"
    app = PcControlBotApp.create_for_tests(
        ui=ui,
        mqtt=mqtt,
        monitoring=monitoring,
        power_flow=MagicMock(),
        physical_btn=MagicMock(),
        allowed_user_id=123,
        active_main_menu_message_id=50,
        current_menu_view="main",
    )
    app._main_menu_markup = MagicMock(return_value={"inline_keyboard": []})
    app.save_state = MagicMock()

    # Request inline activity, then navigate to settings_menu (not "menu", so pending store wasn't cleared)
    assert route_monitoring_callback(app, "menu_activity", 123, 50, "cb-act") is True
    assert app.pending_activity_store.latest is not None
    req_id = app.pending_activity_store.latest.req_id
    assert route_monitoring_callback(app, "settings_menu", 123, 50, "cb-set") is True
    ui.send_message.reset_mock()

    app.mqtt_dispatcher.handle_activity_response_event({"req": {"id": req_id, "val": "2026-12-17"}, "result": []})
    ui.send_message.assert_not_called()

    # Media update queued on main card must abort if user navigates away before executor runs
    executor = ThreadPoolExecutor(max_workers=1)
    app._executor = executor
    app.async_dispatch = True
    navigate_card(app, "main", chat_id=123, message_id=50, set_main_menu_id=True)
    gate = threading.Event()
    started = threading.Event()

    def _blocker():
        started.set()
        gate.wait(timeout=2.0)

    executor.submit(_blocker)
    assert started.wait(timeout=2.0)
    app.player.update_dashboard_on_media({"title": "Track"})
    navigate_card(app, "settings_menu", chat_id=123, message_id=50)
    gate.set()
    executor.shutdown(wait=True)
    ui.send_message.assert_not_called()


def test_stale_inline_activity_timeout_skips_navigated_card():
    from vds_bot.routers.monitoring_router import route_monitoring_callback

    ui = MagicMock()
    mqtt = MagicMock(desktop_status="online", system_status="online")
    mqtt.query_activity.return_value = True
    monitoring = MagicMock(telemetry_age=MagicMock(return_value=100.0))
    app = PcControlBotApp.create_for_tests(
        ui=ui,
        mqtt=mqtt,
        monitoring=monitoring,
        power_flow=MagicMock(),
        physical_btn=MagicMock(),
        allowed_user_id=123,
        active_main_menu_message_id=50,
        current_menu_view="main",
    )
    app.save_state = MagicMock()

    assert route_monitoring_callback(app, "menu_activity", 123, 50, "cb-act-to") is True
    assert app.pending_activity_store.latest is not None
    assert route_monitoring_callback(app, "settings_menu", 123, 50, "cb-set-to") is True
    ui.send_message.reset_mock()

    app.scheduler.scheduler_tick(now=time.time() + 20.0)
    assert len(app.pending_activity_store) == 0
    ui.send_message.assert_not_called()


def test_delivery_queue_guard_drops_stale_mqtt_card_edits_at_send_time():
    from vds_bot.card_ownership import navigate_card
    from vds_bot.monitoring import MonitoringManager
    from vds_bot.routers.antigravity_router import route_antigravity_callback
    from vds_bot.routers.monitoring_router import route_monitoring_callback
    from vds_bot.telegram_ui import TelegramBotApi

    ui = TelegramBotApi("test-token")
    ui.call_raw = MagicMock(return_value={"ok": True, "result": {"message_id": 50}})
    mqtt = MagicMock(desktop_status="online", system_status="online")
    mqtt.publish_desktop_action.side_effect = lambda *_a, **kw: kw.get("command_id")
    monitoring = MonitoringManager(ui, mqtt)

    app = PcControlBotApp.create_for_tests(
        ui=ui,
        mqtt=mqtt,
        monitoring=monitoring,
        power_flow=MagicMock(),
        physical_btn=MagicMock(),
        allowed_user_id=123,
        active_main_menu_message_id=50,
        current_menu_view="monitoring_menu",
    )
    app._main_menu_markup = MagicMock(return_value={"inline_keyboard": []})
    app.save_state = MagicMock()

    try:
        # 1. Stale telemetry ACK already queued in TelegramDelivery is dropped at send time
        assert route_monitoring_callback(app, "telemetry_now", 123, 50, "cb-telem") is True
        telem_cmd_id = next(iter(app.pending.telemetry_cmd_ids))
        ui.call_raw.reset_mock()

        blocked = threading.Event()
        release = threading.Event()

        def _nav_while_queued():
            blocked.set()
            assert release.wait(timeout=2.0)
            navigate_card(app, "main", chat_id=123, message_id=50)

        ui.delivery.submit(123, _nav_while_queued)
        assert blocked.wait(timeout=2.0)

        app.mqtt_dispatcher.on_mqtt_event_with_delivery(
            "ack",
            {"id": telem_cmd_id, "result": "executed", "data": {"cpu": {"load_percent": 41.0}}},
        )
        release.set()
        done1 = threading.Event()
        ui.delivery.submit(123, done1.set)
        assert done1.wait(timeout=2.0)
        ui.call_raw.assert_not_called()

        # 2. Stale Antigravity ACK queued in TelegramDelivery is dropped at send time
        assert route_antigravity_callback(app, "ag_refresh_live", 123, 50, "cb-ag") is True
        ag_cmd_id = next(iter(app.pending.antigravity_cmd_ids))
        ui.call_raw.reset_mock()

        blocked2 = threading.Event()
        release2 = threading.Event()

        def _nav_ag_while_queued():
            blocked2.set()
            assert release2.wait(timeout=2.0)
            navigate_card(app, "main", chat_id=123, message_id=50)

        ui.delivery.submit(123, _nav_ag_while_queued)
        assert blocked2.wait(timeout=2.0)

        overview = {"schema_version": 2, "accounts": [{"id": "a1", "email": "a@example.com"}], "settings": {}}
        app.mqtt_dispatcher.on_mqtt_event_with_delivery(
            "ack",
            {"id": ag_cmd_id, "result": "executed", "data": overview},
        )
        release2.set()
        done2 = threading.Event()
        ui.delivery.submit(123, done2.set)
        assert done2.wait(timeout=2.0)
        ui.call_raw.assert_not_called()

        # 3. Queued update_dashboard_on_media on main card is dropped if view changes before delivery runs
        blocked3 = threading.Event()
        release3 = threading.Event()

        def _nav_media_while_queued():
            blocked3.set()
            assert release3.wait(timeout=2.0)
            navigate_card(app, "settings_menu", chat_id=123, message_id=50)

        ui.delivery.submit(123, _nav_media_while_queued)
        assert blocked3.wait(timeout=2.0)

        media_done = threading.Event()

        def _run_media_update():
            try:
                app.player.update_dashboard_on_media({"title": "Track"})
            finally:
                media_done.set()

        t = threading.Thread(target=_run_media_update)
        t.start()
        time.sleep(0.05)
        release3.set()
        assert media_done.wait(timeout=2.0)
        t.join(timeout=2.0)
        ui.call_raw.assert_not_called()
    finally:
        ui.close_sessions()
