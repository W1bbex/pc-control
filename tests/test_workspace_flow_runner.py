"""Integration tests for workspace flow execution, cancellation, card recovery, and binary screenshot parsing."""

import json
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import vds_bot.bot as bot_mod
import vds_bot.power_flow as power_flow_mod
from agent import PCControlAgent
from vds_bot.bot import PcControlBotApp
from vds_bot.health_engine import HealthEngine
from vds_bot.history import TelemetryHistory
from vds_bot.monitoring import MonitoringManager
from vds_bot.mqtt_dispatcher import unpack_screenshot_payload
from vds_bot.physical_button import PhysicalButtonManager
from vds_bot.power_flow import PowerFlowManager, PowerFlowStage
from vds_bot.routers.workspace_router import route_workspace_callback
from vds_bot.telegram_ui import TelegramBotApi


class MockTelegramUi:
    def __init__(self):
        self.sent_messages = []
        self.edited_messages = []
        self.photos = []
        self.callback_answers = []
        self.templates = self

    def send_message(self, chat_id, text, reply_markup=None, message_id=None):
        msg = {
            "chat_id": chat_id,
            "text": text,
            "reply_markup": reply_markup,
            "message_id": message_id or len(self.sent_messages) + 100,
        }
        if message_id:
            self.edited_messages.append(msg)
        else:
            self.sent_messages.append(msg)
        return {"message_id": msg["message_id"]}

    def send_photo(self, chat_id, image_bytes, caption=None, filename="screenshot.jpg"):
        self.photos.append({"chat_id": chat_id, "bytes": image_bytes, "caption": caption, "filename": filename})
        return {"message_id": 999}

    def answer_callback(self, callback_id, text=None, alert=False):
        self.callback_answers.append({"id": callback_id, "text": text, "alert": alert})

    def back_button(self, target="menu"):
        return [{"text": "↩ Назад", "callback_data": target}]

    def main_menu_markup(self, *args, **kwargs):
        return {"inline_keyboard": []}

    def power_menu_markup(self, *args, **kwargs):
        return {"inline_keyboard": []}

    def monitoring_menu_markup(self, *args, **kwargs):
        return {"inline_keyboard": []}

    def apps_menu_markup(self, *args, **kwargs):
        return {"inline_keyboard": []}

    def history_menu_markup(self, *args, **kwargs):
        return {"inline_keyboard": []}

    def settings_menu_markup(self, *args, **kwargs):
        return {"inline_keyboard": []}

    def power_menu_text(self, *args, **kwargs):
        return "<b>⚡ ПК и экран</b>\n\nСостояние: Готов к работе"

    def apps_menu_text(self, *args, **kwargs):
        return "<b>Программы</b>"

    def sound_menu_text(self, *args, **kwargs):
        return "<b>Звук</b>"

    def history_menu_text(self, *args, **kwargs):
        return "<b>Графики</b>"

    def workspace_vpn_choice_text(self, *args, **kwargs):
        return "<b>Запуск рабочего сетапа</b>\n\nВыберите VPN для подключения:"


class MockMqttGateway:
    def __init__(self):
        self.published_messages = []
        self.system_status = "online"
        self.system_session = "unlocked"
        self.esp_status = "online"
        self.desktop_status = "online"
        self.mqtt_online = True
        self.health = HealthEngine()
        self.health.update("mqtt_broker", "online")
        self.health.update("windows_system", "online", ts=time.time())
        self.health.update("windows_desktop", "online", ts=time.time())
        self.health.update("windows_session", "unlocked", ts=time.time())
        self.health.update("telemetry", "fresh", ts=time.time())

    def publish_esp_action(self, action, value=None):
        cmd_id = f"esp-mock-{len(self.published_messages)}"
        self.published_messages.append(("esp", action, value, cmd_id))
        return cmd_id

    def publish_system_action(self, action, args=None, **kwargs):
        cmd_id = kwargs.get("command_id") or f"sys-mock-{len(self.published_messages)}"
        self.published_messages.append(("system", action, args, cmd_id))
        return cmd_id

    def publish_desktop_action(self, action, args=None, **kwargs):
        cmd_id = kwargs.get("command_id") or f"desk-mock-{len(self.published_messages)}"
        self.published_messages.append(("desktop", action, args, cmd_id))
        return cmd_id


def test_workspace_setup_driven_by_progress_acks_and_minimize_all(tmp_path, monkeypatch):
    monkeypatch.setattr(bot_mod, "ALLOWED_USER_ID", 12345)
    monkeypatch.setattr(power_flow_mod, "FLOW_STATE_PATH", tmp_path / "flow_state.json")

    ui = MockTelegramUi()
    mqtt = MockMqttGateway()

    app = PcControlBotApp.create_for_tests(
        ui=ui,
        mqtt=mqtt,
        power_flow=PowerFlowManager(ui, mqtt),
        physical_btn=PhysicalButtonManager(ui, mqtt),
        monitoring=MonitoringManager(ui, mqtt, history_db_path=tmp_path / "telemetry_history.db"),
        chosen_vpn="happ",
    )

    ws_id = "desk-ws-test-1"
    runner_thread = threading.Thread(
        target=app.workspace.run_workspace_setup_steps,
        args=(12345, None, ws_id),
        daemon=True,
    )
    runner_thread.start()
    time.sleep(0.2)

    assert len(mqtt.published_messages) == 1
    _, action, args, cmd_id = mqtt.published_messages[0]
    assert action == "launch_app"
    assert args["app"] == "Рабочий сетап"
    assert args["workspace_id"] == ws_id
    assert args.get("vpn") in {"happ", "incy"}

    for step_id, app_name in [
        ("telegram", "Telegram"),
        ("yandex_music", "YandexMusic"),
        ("dolphin", "Dolphin"),
        ("chrome", "Chrome"),
        ("chatgpt", "ChatGPT"),
    ]:
        app.mqtt_dispatcher.on_mqtt_event("ack", {
            "id": cmd_id,
            "result": "progress",
            "data": {"step_id": step_id, "app": app_name, "state": "verified"},
        })
        time.sleep(0.05)

    app.mqtt_dispatcher.on_mqtt_event("ack", {
        "id": cmd_id,
        "result": "progress",
        "data": {"step_id": "happ_vpn", "app": "Happ", "state": "connecting"},
    })
    time.sleep(0.05)

    app.mqtt_dispatcher.on_mqtt_event("ack", {
        "id": cmd_id,
        "result": "progress",
        "data": {"step_id": "happ_vpn", "app": "Happ", "state": "verified"},
    })
    assert app.happ_ready_event.is_set(), "Happ ready event not set"

    app.mqtt_dispatcher.on_mqtt_event("ack", {
        "id": cmd_id,
        "result": "progress",
        "data": {"step_id": "antigravity", "app": "Antigravity", "state": "verified"},
    })
    time.sleep(0.05)

    app.mqtt_dispatcher.on_mqtt_event("ack", {
        "id": cmd_id,
        "result": "executed",
        "data": {"desktop_minimized": False},
    })

    time.sleep(0.2)
    assert len(mqtt.published_messages) == 2
    assert mqtt.published_messages[1][1] == "minimize_all"
    min_cmd_id = mqtt.published_messages[1][3]

    app.mqtt_dispatcher.on_mqtt_event("ack", {
        "id": min_cmd_id,
        "result": "executed",
        "data": {},
    })

    runner_thread.join(timeout=2.0)
    assert not runner_thread.is_alive(), "Runner thread did not terminate"

    last_edited = ui.edited_messages[-1]
    assert "✅ Рабочий сетап успешно запущен!" in last_edited["text"]


def test_workspace_setup_cancellation_aborts_before_minimize_all(tmp_path, monkeypatch):
    monkeypatch.setattr(bot_mod, "ALLOWED_USER_ID", 12345)
    monkeypatch.setattr(power_flow_mod, "FLOW_STATE_PATH", tmp_path / "flow_state.json")

    ui = MockTelegramUi()
    mqtt = MockMqttGateway()

    app = PcControlBotApp.create_for_tests(
        ui=ui,
        mqtt=mqtt,
        power_flow=PowerFlowManager(ui, mqtt),
    )

    ws_id = "desk-ws-cancel-test"
    app.power_flow.stage = PowerFlowStage.WORKSPACE_RUNNING
    app.power_flow.active_workspace_id = ws_id
    app.power_flow.workspace_cancelled = False

    runner_thread = threading.Thread(
        target=app.workspace.run_workspace_setup_steps,
        args=(12345, None, ws_id),
        daemon=True,
    )
    runner_thread.start()
    time.sleep(0.2)

    assert len(mqtt.published_messages) == 1
    assert mqtt.published_messages[0][1] == "launch_app"

    app.power_flow.cancel_workspace(12345)
    app.workspace_cancel_event.set()

    assert len(mqtt.published_messages) == 2
    assert mqtt.published_messages[1][1] == "cancel_workspace"
    assert mqtt.published_messages[1][2] == {"workspace_id": ws_id}

    runner_thread.join(timeout=2.0)
    assert not runner_thread.is_alive(), "Runner thread did not terminate after cancellation"

    published_actions = [msg[1] for msg in mqtt.published_messages]
    assert "minimize_all" not in published_actions, "minimize_all must not run after cancellation"

    all_texts = [msg["text"] for msg in ui.sent_messages + ui.edited_messages]
    assert not any("Рабочий сетап успешно запущен" in t for t in all_texts)

    assert app.power_flow.stage == PowerFlowStage.IDLE
    assert app.power_flow.workspace_cancelled is False


def test_bot_restart_during_unlock_updates_card_with_retry(tmp_path, monkeypatch):
    monkeypatch.setattr(power_flow_mod, "FLOW_STATE_PATH", tmp_path / "flow_state.json")

    ui = MockTelegramUi()
    mqtt = MockMqttGateway()

    flow_init = PowerFlowManager(ui, mqtt)
    flow_init.stage = PowerFlowStage.UNLOCKING
    flow_init.chat_id = 12345
    flow_init.message_id = 777
    flow_init.created_at = time.time()
    flow_init.expires_at = time.time() + 900
    flow_init.save_state()

    flow_reloaded = PowerFlowManager(ui, mqtt)
    assert flow_reloaded.stage == PowerFlowStage.UNLOCK_FAILED

    assert len(ui.edited_messages) == 1
    edited = ui.edited_messages[0]
    assert edited["message_id"] == 777
    assert "Разблокировка была прервана перезапуском бота" in edited["text"]
    assert edited["reply_markup"]["inline_keyboard"][0][0]["callback_data"] == "flow_unlock_retry"


def test_unpack_and_dispatch_binary_screenshot_payload():
    ui = MockTelegramUi()
    mqtt = MockMqttGateway()

    app = PcControlBotApp.create_for_tests(
        ui=ui,
        mqtt=mqtt,
        pending_screenshot_cmd_id="desk-sc-123",
    )

    header_dict = {"id": "desk-sc-123", "format": "jpeg", "width": 1600, "height": 1000}
    header_bytes = json.dumps(header_dict).encode("utf-8")
    header_len = len(header_bytes)
    jpeg_dummy_data = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x01\x00\x48\x00\x48\x00\x00\xff\xd9"
    full_payload = header_len.to_bytes(4, "big") + header_bytes + jpeg_dummy_data

    parsed_header, parsed_jpeg = unpack_screenshot_payload(full_payload)
    assert parsed_header["id"] == "desk-sc-123"
    assert parsed_header["width"] == 1600
    assert parsed_jpeg == jpeg_dummy_data

    app.mqtt_dispatcher.on_mqtt_event("screenshot_image", full_payload)
    assert len(ui.photos) == 1
    assert ui.photos[0]["bytes"] == jpeg_dummy_data
    assert "Скриншот экрана ПК" in ui.photos[0]["caption"]


def test_workspace_minimize_all_failure_renders_retry_button(tmp_path, monkeypatch):
    monkeypatch.setattr(bot_mod, "ALLOWED_USER_ID", 12345)
    monkeypatch.setattr(power_flow_mod, "FLOW_STATE_PATH", tmp_path / "flow_state.json")

    ui = MockTelegramUi()
    mqtt = MockMqttGateway()

    app = PcControlBotApp.create_for_tests(
        ui=ui,
        mqtt=mqtt,
        power_flow=PowerFlowManager(ui, mqtt),
        physical_btn=PhysicalButtonManager(ui, mqtt),
        monitoring=MonitoringManager(ui, mqtt, history_db_path=tmp_path / "telemetry_history.db"),
        pending_screenshot_cmd_id=None,
        chosen_vpn="happ",
    )

    ws_id = "desk-ws-test-5"
    runner_thread = threading.Thread(
        target=app.workspace.run_workspace_setup_steps,
        args=(12345, None, ws_id),
        daemon=True,
    )
    runner_thread.start()
    time.sleep(0.1)

    cmd_id = mqtt.published_messages[0][3]
    for step_id in ["telegram", "yandex_music", "dolphin", "chrome", "happ_vpn", "antigravity", "chatgpt"]:
        app.mqtt_dispatcher.on_mqtt_event("ack", {"id": cmd_id, "result": "progress", "data": {"step_id": step_id, "state": "verified"}})
    app.mqtt_dispatcher.on_mqtt_event("ack", {"id": cmd_id, "result": "executed", "data": {}})

    time.sleep(0.2)
    min_cmd_id = mqtt.published_messages[1][3]

    app.mqtt_dispatcher.on_mqtt_event("ack", {"id": min_cmd_id, "result": "failed", "data": {}})
    runner_thread.join(timeout=2.0)

    last_edited = ui.edited_messages[-1]
    assert "не удалось свернуть окна" in last_edited["text"]
    assert last_edited["reply_markup"]["inline_keyboard"][0][0]["callback_data"] == "minimize_windows"


def test_agent_get_idle_seconds_returns_int_or_none():
    idle = PCControlAgent.get_idle_seconds()
    assert idle is None or isinstance(idle, int), "get_idle_seconds must return int or None"


def test_menu_navigation_edits_existing_message_and_ignores_not_modified(tmp_path, monkeypatch):
    monkeypatch.setattr(bot_mod, "ALLOWED_USER_ID", 12345)

    ui = MockTelegramUi()
    mqtt = MockMqttGateway()

    app = PcControlBotApp.create_for_tests(
        ui=ui,
        mqtt=mqtt,
        monitoring=MonitoringManager(ui, mqtt, history_db_path=tmp_path / "telemetry_history.db"),
        physical_btn=PhysicalButtonManager(ui, mqtt),
    )

    callback = {
        "id": "cb1",
        "from": {"id": 12345},
        "message": {"chat": {"id": 12345}, "message_id": 555},
        "data": "power_menu",
    }
    app.handle_callback(callback)

    assert len(ui.edited_messages) == 1
    assert ui.edited_messages[0]["message_id"] == 555
    assert len(ui.sent_messages) == 0

    real_api = TelegramBotApi("dummy_token")

    class MockSession:
        def post(self, url, json=None, timeout=None):
            class Response:
                status_code = 400

                def json(self):
                    return {
                        "ok": False,
                        "description": "Bad Request: message is not modified: specified new message content and reply markup are exactly the same as a current content and reply markup of the message",
                    }

            return Response()

    real_api.session = MockSession()
    res = real_api.send_message(12345, "same text", message_id=555)
    assert res is not None
    assert res.get("not_modified") is True


def test_telemetry_refresh_ack_edits_original_card(tmp_path, monkeypatch):
    monkeypatch.setattr(bot_mod, "ALLOWED_USER_ID", 12345)
    monkeypatch.setattr(power_flow_mod, "FLOW_STATE_PATH", tmp_path / "flow_state.json")

    ui = MockTelegramUi()
    mqtt = MockMqttGateway()

    app = PcControlBotApp.create_for_tests(
        ui=ui,
        mqtt=mqtt,
        power_flow=PowerFlowManager(ui, mqtt),
        physical_btn=PhysicalButtonManager(ui, mqtt),
        monitoring=MonitoringManager(ui, mqtt, history_db_path=tmp_path / "telemetry_history.db"),
        chosen_vpn="happ",
    )

    callback = {
        "id": "cb2",
        "from": {"id": 12345},
        "message": {"chat": {"id": 12345}, "message_id": 888},
        "data": "telemetry_now",
    }
    app.handle_callback(callback)

    assert len(mqtt.published_messages) == 1
    cmd_id = mqtt.published_messages[0][3]
    assert app.pending.telemetry_cmd_ids[cmd_id] == (12345, 888)

    app.mqtt_dispatcher.on_mqtt_event("ack", {
        "id": cmd_id,
        "result": "executed",
        "data": {"cpu": {"load_percent": 12.5}},
    })

    assert len(ui.edited_messages) == 1
    assert ui.edited_messages[0]["message_id"] == 888
    assert len(ui.sent_messages) == 0


def test_telemetry_history_operations_close_sqlite(tmp_path):
    db_path = tmp_path / "test.db"
    history = TelemetryHistory(db_path)
    history.insert({"timestamp": int(time.time()), "cpu": {"load_percent": 15}})
    rows = history.rows(3600)
    stats = history.stats()
    history.cleanup()
    assert len(rows) >= 1
    assert stats["count"] >= 1


def test_manual_unlock_alerts_when_pc_offline(tmp_path, monkeypatch):
    monkeypatch.setattr(bot_mod, "ALLOWED_USER_ID", 12345)
    monkeypatch.setattr(power_flow_mod, "FLOW_STATE_PATH", tmp_path / "flow_state.json")

    ui = MockTelegramUi()
    mqtt = MockMqttGateway()
    mqtt.system_status = "offline"
    mqtt.health.update("windows_system", "offline")
    mqtt.health.update("windows_desktop", "offline")

    flow = PowerFlowManager(ui, mqtt)
    flow.reset_flow()
    app = PcControlBotApp.create_for_tests(
        ui=ui,
        mqtt=mqtt,
        power_flow=flow,
        monitoring=MonitoringManager(ui, mqtt, history_db_path=tmp_path / "telemetry_history.db"),
    )

    callback = {
        "id": "cb3",
        "from": {"id": 12345},
        "message": {"chat": {"id": 12345}, "message_id": 999},
        "data": "unlock_windows_manual",
    }
    app.handle_callback(callback)

    assert len(ui.callback_answers) == 1
    assert "ПК недоступен. Сначала включи его." in ui.callback_answers[0]["text"]
    assert ui.callback_answers[0]["alert"] is True
    assert app.power_flow.stage == PowerFlowStage.IDLE


def test_manual_unlock_online_locked_pc_updates_card_and_dispatches_unlock(tmp_path, monkeypatch):
    monkeypatch.setattr(bot_mod, "ALLOWED_USER_ID", 12345)
    monkeypatch.setattr(power_flow_mod, "FLOW_STATE_PATH", tmp_path / "flow_state.json")

    ui = MockTelegramUi()
    mqtt = MockMqttGateway()
    mqtt.system_status = "online"
    mqtt.system_session = "locked"
    mqtt.health.update("windows_system", "online", ts=time.time())
    mqtt.health.update("windows_session", "locked", ts=time.time())

    app = PcControlBotApp.create_for_tests(
        ui=ui,
        mqtt=mqtt,
        power_flow=PowerFlowManager(ui, mqtt),
        physical_btn=PhysicalButtonManager(ui, mqtt),
        monitoring=MonitoringManager(ui, mqtt, history_db_path=tmp_path / "telemetry_history.db"),
        chosen_vpn="happ",
    )

    callback = {
        "id": "cb4",
        "from": {"id": 12345},
        "message": {"chat": {"id": 12345}, "message_id": 777},
        "data": "unlock_start:plain",
    }
    app.handle_callback(callback)

    assert app.power_flow.chat_id == 12345
    assert app.power_flow.message_id == 777
    assert app.power_flow.flow_id is not None
    assert app.power_flow.expires_at > time.time()
    assert app.power_flow.stage == PowerFlowStage.UNLOCKING

    assert len(mqtt.published_messages) == 1
    _, action, _, cmd_id = mqtt.published_messages[0]
    assert action == "unlock"

    app.mqtt_dispatcher.on_mqtt_event("ack", {
        "id": cmd_id,
        "result": "executed",
        "data": {"session": "unlocked"},
    })

    assert app.power_flow.stage == PowerFlowStage.UNLOCKING
    mqtt.system_session = "unlocked"
    app.power_flow.on_system_session_update("unlocked", 12345)

    assert app.power_flow.stage == PowerFlowStage.WAITING_WORKSPACE_DECISION
    assert len(ui.edited_messages) >= 1
    last_edited = ui.edited_messages[-1]
    assert last_edited["message_id"] == 777
    assert last_edited["chat_id"] == 12345
    assert "✅ Windows разблокирована!" in last_edited["text"]
    assert not any(msg["chat_id"] == 0 for msg in ui.sent_messages + ui.edited_messages)


def test_vpn_failed_ack_wakes_waiter_and_halts_workspace_immediately():
    ui = MockTelegramUi()
    mqtt = MockMqttGateway()
    mqtt.desktop_status = "online"

    app = PcControlBotApp.create_for_tests(
        allowed_user_id=12345,
        ui=ui,
        mqtt=mqtt,
        power_flow=PowerFlowManager(ui, mqtt),
        physical_btn=PhysicalButtonManager(ui, mqtt),
        monitoring=type("M", (), {"telemetry_age": lambda s: 1.0})(),
        current_workspace_steps=bot_mod.WORKSPACE_STEPS,
        workspace_card_msg_id=888,
    )
    app.save_state = lambda: None

    orig_publish = mqtt.publish_desktop_action

    def _emit_vpn_fail(action, args=None, **kwargs):
        cid = orig_publish(action, args, **kwargs)
        if action == "launch_app":
            app.active_workspace_cmd_id = cid
            app.mqtt_dispatcher.on_mqtt_event("ack", {
                "id": cid,
                "result": "progress",
                "data": {"step_id": "incy_vpn", "state": "failed"},
            })
        return cid

    mqtt.publish_desktop_action = _emit_vpn_fail
    t0 = time.monotonic()
    app.workspace.run_workspace_setup_steps(12345, card_message_id=888, workspace_id="ws-vpn-fail", vpn="incy")
    elapsed = time.monotonic() - t0

    assert elapsed < 2.0
    assert app.vpn_ready_event.is_set()
    assert app.app_statuses["incy_vpn"] == "❌ Ошибка VPN"
    assert any("Не удалось подтвердить подключение INCY" in msg["text"] for msg in ui.edited_messages)


def test_workspace_cancelled_and_unknown_action_acks_unblock_runner():
    ui = MockTelegramUi()
    mqtt = MockMqttGateway()
    mqtt.desktop_status = "online"

    app = PcControlBotApp.create_for_tests(
        allowed_user_id=12345,
        ui=ui,
        mqtt=mqtt,
        power_flow=PowerFlowManager(ui, mqtt),
        physical_btn=PhysicalButtonManager(ui, mqtt),
        monitoring=type("M", (), {"telemetry_age": lambda s: 1.0})(),
        current_workspace_steps=bot_mod.WORKSPACE_STEPS,
        workspace_card_msg_id=889,
    )
    app.save_state = lambda: None

    def _emit_acks(result_value):
        orig = mqtt.publish_desktop_action

        def _pub(action, args=None, **kwargs):
            cid = orig(action, args, **kwargs)
            if action == "launch_app":
                app.active_workspace_cmd_id = cid
                app.mqtt_dispatcher.on_mqtt_event("ack", {
                    "id": cid,
                    "result": "progress",
                    "data": {"step_id": "incy_vpn", "state": "vpn_connected"},
                })
                app.mqtt_dispatcher.on_mqtt_event("ack", {"id": cid, "result": result_value, "data": {}})
            return cid

        return _pub

    mqtt.publish_desktop_action = _emit_acks("cancelled")
    t0 = time.monotonic()
    app.workspace.run_workspace_setup_steps(12345, card_message_id=889, workspace_id="ws-cancel", vpn="incy")
    assert time.monotonic() - t0 < 2.0
    assert "отменён" in ui.edited_messages[-1]["text"]

    ui.edited_messages.clear()
    mqtt.publish_desktop_action = _emit_acks("unknown_action")
    t1 = time.monotonic()
    app.workspace.run_workspace_setup_steps(12345, card_message_id=889, workspace_id="ws-unknown", vpn="incy")
    assert time.monotonic() - t1 < 2.0
    assert "Ошибка выполнения рабочего сетапа" in ui.edited_messages[-1]["text"]


def test_workspace_router_blocks_when_status_is_none():
    """Verify workspace router rejects launch when session status is None or locked."""
    app = MagicMock()
    app.mqtt.desktop_status = None
    app.mqtt.system_session = None

    handled = route_workspace_callback(app, "workspace_vpn:incy", chat_id=1, message_id=10, callback_id="cb1")
    assert handled is True
    assert app.ui.answer_callback.called
    toast_msg = app.ui.answer_callback.call_args[0][1]
    assert "заблокирована" in toast_msg

    app.mqtt.desktop_status = "online"
    app.mqtt.system_session = "locked"
    handled_locked = route_workspace_callback(app, "workspace_vpn:incy", chat_id=1, message_id=10, callback_id="cb2")
    assert handled_locked is True
    toast_locked = app.ui.answer_callback.call_args[0][1]
    assert "заблокирована" in toast_locked

def test_workspace_router_enforces_online_unlocked_and_escapes_html():
    app = MagicMock()
    app.allowed_user_id = 123
    app.mqtt.desktop_status = "offline"
    app.mqtt.system_session = "locked"
    app.power_flow.stage = PowerFlowStage.IDLE

    route_workspace_callback(app, "direct_game_vpn:custom:happ", 123, 44, "cb1")
    assert "заблокирована" in app.ui.answer_callback.call_args[0][1].lower()

    app.mqtt.desktop_status = "online"
    route_workspace_callback(app, "workspace_vpn:incy", 123, 44, "cb2")
    assert "заблокирована" in app.ui.answer_callback.call_args[0][1].lower()

    route_workspace_callback(app, "direct_game:<Bad&Game>", 123, 44, "cb3")
    sent_text = app.ui.send_message.call_args[0][1]
    assert "<Bad&Game>" not in sent_text
    assert "&lt;Bad&amp;Game&gt;" in sent_text

def test_workspace_runner_resets_cmd_ids_on_publish_failure():
    """Verify workspace and game runners reset active_workspace_cmd_id in finally block when publish fails."""
    from vds_bot.workspace_runner import WorkspaceRunner

    app = SimpleNamespace(
        ui=MagicMock(),
        mqtt=SimpleNamespace(
            desktop_status="online",
            system_status="online",
            system_session="unlocked",
            publish_desktop_action=MagicMock(return_value=None),
        ),
        power_flow=SimpleNamespace(reset_flow=MagicMock()),
        workspace_cancel_event=threading.Event(),
        workspace_executed_event=threading.Event(),
        minimize_ack_event=threading.Event(),
        current_workspace_steps=[],
        app_statuses={},
        active_workspace_cmd_id=None,
        pending_minimize_cmd_id=None,
    )
    runner = WorkspaceRunner(app)
    runner.run_workspace_setup_steps(12345)
    assert app.active_workspace_cmd_id is None
    assert app.pending_minimize_cmd_id is None
    app.power_flow.reset_flow.assert_called_once()

    app.power_flow.reset_flow.reset_mock()
    runner.run_game_setup_steps(12345, game="gta5")
    assert app.active_workspace_cmd_id is None
    assert app.pending_minimize_cmd_id is None
    app.power_flow.reset_flow.assert_called_once()

def test_workspace_runner_card_ui_uses_scenario_title():
    """Verify update_workspace_card_ui renders the current scenario title in card header."""
    from vds_bot.workspace_runner import WorkspaceRunner

    app = SimpleNamespace(
        workspace_card_msg_id=888,
        current_scenario_title="Запуск игры GTA V...",
        current_workspace_steps=[{"id": "step1", "label": "Launcher", "emoji_id": None}],
        app_statuses={"step1": "✅"},
        allowed_user_id=777,
        ui=MagicMock(),
    )
    WorkspaceRunner(app).update_workspace_card_ui()

    app.ui.send_message.assert_called_once()
    args, kwargs = app.ui.send_message.call_args
    assert args[0] == 777
    assert "<b>Запуск игры GTA V...</b>" in args[1]
    assert kwargs.get("message_id") == 888

def test_workspace_router_app_launch_publish_failure_alerts_user():
    """Verify workspace router alerts user when publish_desktop_action fails to return a command ID."""
    from vds_bot.routers.workspace_router import route_workspace_callback

    app = MagicMock()
    app.mqtt.desktop_status = "online"
    app.mqtt.publish_desktop_action.return_value = None
    app.ui.answer_callback = MagicMock()

    handled = route_workspace_callback(app, "happ_launch:connect", 123, 456, callback_id="cb-happ")
    assert handled is True
    app.ui.answer_callback.assert_called_with("cb-happ", "❌ Не удалось отправить команду: сбой MQTT", alert=True)

def test_flow_workspace_cancel_signals_cancel_event():
    """Verify flow_workspace_cancel callback sets workspace_cancel_event before calling cancel_workspace."""
    from vds_bot.routers.workspace_router import route_workspace_callback

    app = MagicMock()
    app.workspace_cancel_event = threading.Event()
    app.power_flow = MagicMock()
    app.ui.answer_callback = MagicMock()

    handled = route_workspace_callback(app, "flow_workspace_cancel", 123, 456, callback_id="cb-cancel")
    assert handled is True
    assert app.workspace_cancel_event.is_set()
    app.power_flow.cancel_workspace.assert_called_once_with(123)


def test_workspace_router_atomic_rejects_duplicate_direct_setup_and_targets_chat_id():
    from vds_bot.bot import PcControlBotApp
    from vds_bot.power_flow import PowerFlowManager, PowerFlowStage
    from vds_bot.routers.workspace_router import route_workspace_callback

    ui = MagicMock()
    ui.send_message.return_value = {"message_id": 50}
    mqtt = MagicMock(system_status="online", system_session="unlocked", desktop_status="online")
    flow = PowerFlowManager(ui, mqtt)
    flow.stage = PowerFlowStage.IDLE
    app = PcControlBotApp.create_for_tests(
        ui=ui,
        mqtt=mqtt,
        power_flow=flow,
        physical_btn=MagicMock(),
        allowed_user_id=123,
    )
    app.workspace.start_async_workspace_setup = MagicMock()
    app.save_state = MagicMock()

    assert route_workspace_callback(app, "workspace_vpn:incy", 999, 50, "cb1") is True
    first_ws_id = flow.active_workspace_id
    assert flow.stage == PowerFlowStage.WORKSPACE_RUNNING

    # Second click while WORKSPACE_RUNNING must be rejected without overwriting active_workspace_id
    assert route_workspace_callback(app, "workspace_vpn:happ", 999, 50, "cb2") is True
    assert flow.active_workspace_id == first_ws_id
    assert app.ui.answer_callback.call_args.kwargs["alert"] is True

    # update_workspace_card_ui must edit workspace_card_chat_id (999) when set
    app.workspace_card_msg_id = 50
    app.workspace_card_chat_id = 999
    app.workspace.update_workspace_card_ui()
    assert ui.send_message.call_args[0][0] == 999


def test_workspace_runner_dispatch_skips_launch_app_when_cancelled_and_preserves_newer_flow():
    """Verify cancellation before dispatch skips launch_app and scoped reset keeps a newer flow intact."""
    app = PcControlBotApp.create_for_tests(
        ui=MagicMock(),
        mqtt=MagicMock(desktop_status="online"),
        power_flow=PowerFlowManager(MagicMock(), MagicMock()),
        allowed_user_id=123,
    )
    app.power_flow.stage = PowerFlowStage.WORKSPACE_RUNNING
    app.power_flow.active_workspace_id = "ws-new"
    app.workspace_cancel_event = threading.Event()
    app.workspace_cancel_event.set()
    app.current_scenario_title = "Test"
    app.current_workspace_steps = []
    app.app_statuses = {}
    app.workspace_execution_result = None

    ok = app.workspace._dispatch_and_wait_vpn(
        123,
        55,
        lambda: "card",
        launch_app_name="Рабочий сетап",
        ws_id="ws-old",
        active_vpn="incy",
        retry_label="Retry",
        retry_callback="workspace_start_direct",
        vpn_fail_note="note",
    )
    assert ok is False
    app.mqtt.publish_desktop_action.assert_not_called()
    assert app.power_flow.stage == PowerFlowStage.WORKSPACE_RUNNING
    assert app.power_flow.active_workspace_id == "ws-new"


def test_workspace_runner_optional_step_skipped_does_not_fail_setup():
    """Verify optional steps missing checkmarks warn instead of aborting setup execution."""
    app = PcControlBotApp.create_for_tests(
        ui=MagicMock(),
        mqtt=MagicMock(),
        power_flow=MagicMock(),
        allowed_user_id=123,
    )
    app.current_scenario_title = "Test"
    app.current_workspace_steps = [
        {"id": "antigravity", "label": "Antigravity", "required": True},
        {"id": "chatgpt", "label": "ChatGPT", "required": False},
    ]
    app.app_statuses = {"antigravity": "✅", "chatgpt": "⚠️ Пропущено"}
    app.workspace_execution_result = "executed"
    app.workspace_executed_event = threading.Event()
    app.workspace_executed_event.set()

    ok = app.workspace._wait_and_verify_setup_execution(
        123,
        55,
        lambda: "card",
        ws_id="ws-opt",
        retry_label="Retry",
        retry_callback="workspace_start_direct",
        cancelled_header="Cancelled",
        exec_fail_header="Failed",
        incomplete_header="Incomplete",
    )
    assert ok is True


def test_operation_token_generation_pinning_and_stale_runner_isolation(tmp_path, monkeypatch):
    monkeypatch.setattr(power_flow_mod, "FLOW_STATE_PATH", tmp_path / "flow_state.json")

    ui = MagicMock()
    mqtt = MagicMock(desktop_status="online", system_status="online", system_session="unlocked")
    flow = PowerFlowManager(ui, mqtt)
    app = PcControlBotApp.create_for_tests(
        ui=ui,
        mqtt=mqtt,
        power_flow=flow,
        allowed_user_id=123,
    )
    app.save_state = MagicMock()

    # Back-to-back direct starts (even reusing the same ws_id within the same second) mint unique generations
    ws1 = flow.start_direct_setup(123, message_id=10, prefix="ws")
    tok1 = flow.current_operation_token()
    assert tok1 is not None and tok1.workspace_id == ws1
    assert flow.is_current(tok1) is True

    # Reset and start again within the same timestamp
    flow.reset_flow(expected_token=tok1)
    assert flow.is_current(tok1) is False
    assert flow.current_operation_token() is None

    flow.start_direct_setup(123, message_id=10, prefix="ws")
    tok2 = flow.current_operation_token()
    assert tok2 is not None and tok2.generation > tok1.generation
    assert flow.is_current(tok1) is False
    assert flow.is_current(tok2) is True

    # Cancelling or resetting with stale tok1 must NOT affect tok2
    assert flow.cancel(tok1) is False
    assert flow.is_current(tok2) is True
    assert flow.cancel_workspace(123, expected_token=tok1) is False
    assert flow.reset_flow(expected_token=tok1) is False
    assert flow.stage == PowerFlowStage.WORKSPACE_RUNNING

    # Stale runner calls holding tok1 must not publish launch_app, overwrite UI, or reset tok2
    app.workspace_cancel_event = threading.Event()  # Even with event cleared, tok1 is stale
    app.current_scenario_title = "Test"
    app.current_workspace_steps = []
    app.app_statuses = {}
    app.workspace_execution_result = None
    ui.send_message.reset_mock()
    mqtt.publish_desktop_action.reset_mock()

    ok = app.workspace._dispatch_and_wait_vpn(
        123,
        10,
        lambda: "stale card",
        launch_app_name="Рабочий сетап",
        ws_id=tok1.workspace_id,
        active_vpn="incy",
        retry_label="Retry",
        retry_callback="workspace_start_direct",
        vpn_fail_note="note",
        op_token=tok1,
    )
    assert ok is False
    mqtt.publish_desktop_action.assert_not_called()
    app.workspace._finish_setup_message(
        123, 10, "stale finish", {"inline_keyboard": []}, ws_id=tok1.workspace_id, op_token=tok1
    )
    ui.send_message.assert_not_called()
    assert flow.stage == PowerFlowStage.WORKSPACE_RUNNING
    assert flow.is_current(tok2) is True

    # Token-only cancellation (even without setting workspace_cancel_event) halts waits & UI updates
    assert flow.cancel(tok2) is True
    assert flow.is_current(tok2) is False
    ev = threading.Event()
    assert app.workspace.wait_event_or_cancel(ev, 5.0, op_token=tok2) is False

    app.workspace_card_msg_id = 10
    app.workspace._active_token = tok2
    app.workspace.update_workspace_card_ui()
    ui.send_message.assert_not_called()

    assert flow.reset_flow(expected_token=tok2) is True
    assert flow.stage == PowerFlowStage.IDLE
