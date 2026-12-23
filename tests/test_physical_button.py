"""Tests for PhysicalButtonManager Morse eligibility, unlock gestures, diagnostics mode, and ACK guards."""

import threading
import time
from unittest.mock import MagicMock

from vds_bot.physical_button import PhysicalButtonManager
from vds_bot.power_flow import PowerFlowManager, PowerFlowStage
from vds_bot.routers.physical_router import route_physical_callback


class TestPhysicalButtonManager:
    def setup_method(self):
        self.mock_ui = MagicMock()
        self.mock_mqtt = MagicMock()
        self.mock_mqtt.esp_status = "online"
        self.mgr = PhysicalButtonManager(self.mock_ui, self.mock_mqtt)

    def test_morse_unlock_ineligible_by_default(self):
        ok, reason = self.mgr.is_morse_unlock_eligible()
        assert not (ok)

        assert "не вводился" in reason


    def test_morse_unlock_eligible_within_five_minutes(self):
        now = time.time()
        self.mgr.handle_event({"event": "success"}, chat_id=123)
        ok, reason = self.mgr.is_morse_unlock_eligible(now=now + 120.0)
        assert ok

        assert reason == ""


    def test_morse_unlock_expires_after_five_minutes(self):
        now = time.time()
        self.mgr.handle_event({"event": "success"}, chat_id=123)
        ok, reason = self.mgr.is_morse_unlock_eligible(now=now + 301.0)
        assert not (ok)

        assert "более 5 минут" in reason


    def test_morse_eligibility_revoked_explicitly(self):
        self.mgr.handle_event({"event": "success"}, chat_id=123)
        self.mgr.revoke_morse_eligibility()
        ok, reason = self.mgr.is_morse_unlock_eligible()
        assert not (ok)

        assert "не вводился" in reason


    def test_double_click_gesture_triggers_and_consumes_unlock(self):
        triggered = []
        self.mgr.on_trigger_unlock_cb = lambda cid: triggered.append(cid)
        self.mgr.handle_event({"event": "success"}, chat_id=123)

        self.mgr.handle_event({"event": "press", "kind": "click", "duration_ms": 100}, chat_id=123)
        assert len(triggered) == 0

        self.mgr.handle_event({"event": "press", "kind": "click", "duration_ms": 110}, chat_id=123)
        assert triggered == [123]

        assert not (self.mgr.physical_morse_unlock_eligible)


    def test_custom_unlock_pattern_matches_click_then_hold(self):
        triggered = []
        self.mgr.on_trigger_unlock_cb = lambda cid: triggered.append(cid)
        self.mgr.saved_unlock_pattern = "CH"
        self.mgr.handle_event({"event": "success"}, chat_id=123)

        self.mgr.handle_event({"event": "press", "kind": "click", "duration_ms": 100}, chat_id=123)
        self.mgr.handle_event({"event": "press", "kind": "click", "duration_ms": 100}, chat_id=123)
        assert len(triggered) == 0


        self.mgr.handle_event({"event": "press", "kind": "click", "duration_ms": 100}, chat_id=123)
        self.mgr.handle_event({"event": "press", "kind": "hold", "duration_ms": 600}, chat_id=123)
        assert len(triggered) == 1


    def test_hold_hold_alone_does_not_trigger_unlock_or_combo(self):
        unlock_triggered = []
        combo_triggered = []
        self.mgr.on_trigger_unlock_cb = lambda cid: unlock_triggered.append(cid)
        self.mgr.on_trigger_unlock_and_workspace_cb = lambda cid: combo_triggered.append(cid)

        self.mgr.handle_event({"event": "press", "kind": "hold", "duration_ms": 700}, chat_id=123)
        self.mgr.handle_event({"event": "press", "kind": "hold", "duration_ms": 750}, chat_id=123)

        assert len(unlock_triggered) == 0

        assert len(combo_triggered) == 0


    def test_click_click_then_hold_hold_triggers_unlock_and_workspace_combo(self):
        unlock_triggered = []
        combo_triggered = []
        self.mgr.on_trigger_unlock_cb = lambda cid: unlock_triggered.append(cid)
        self.mgr.on_trigger_unlock_and_workspace_cb = lambda cid: combo_triggered.append(cid)
        self.mgr.handle_event({"event": "success"}, chat_id=123)

        self.mgr.handle_event({"event": "press", "kind": "click", "duration_ms": 100}, chat_id=123)
        self.mgr.handle_event({"event": "press", "kind": "click", "duration_ms": 110}, chat_id=123)
        assert len(unlock_triggered) == 1

        assert len(combo_triggered) == 0


        self.mgr.handle_event({"event": "press", "kind": "hold", "duration_ms": 650}, chat_id=123)
        self.mgr.handle_event({"event": "press", "kind": "hold", "duration_ms": 700}, chat_id=123)
        assert combo_triggered == [123]


    def test_workspace_combo_rejected_when_morse_ineligible(self):
        combo_triggered = []
        self.mgr.on_trigger_unlock_and_workspace_cb = lambda cid: combo_triggered.append(cid)

        for kind, duration in [("click", 100), ("click", 110), ("hold", 600), ("hold", 650)]:
            self.mgr.handle_event({"event": "press", "kind": kind, "duration_ms": duration}, chat_id=123)

        assert len(combo_triggered) == 0

        assert len(self.mgr._gesture_tracker.gesture_buffer) == 0


    def test_single_click_after_debounce_does_not_retrigger_unlock(self):
        unlock_triggered = []
        self.mgr.on_trigger_unlock_cb = lambda cid: unlock_triggered.append(cid)
        self.mgr.handle_event({"event": "success"}, chat_id=123)

        self.mgr.handle_event({"event": "press", "kind": "click", "duration_ms": 100}, chat_id=123)
        self.mgr.handle_event({"event": "press", "kind": "click", "duration_ms": 110}, chat_id=123)
        assert len(unlock_triggered) == 1


        self.mgr.physical_morse_unlock_eligible = True
        self.mgr._gesture_tracker.last_unlock_triggered_at -= 3.5
        self.mgr.handle_event({"event": "press", "kind": "click", "duration_ms": 100}, chat_id=123)
        assert len(unlock_triggered) == 1


        self.mgr.handle_event({"event": "press", "kind": "click", "duration_ms": 100}, chat_id=123)
        assert len(unlock_triggered) == 2


    def test_gesture_timeout_resets_consumed_count_for_subsequent_clicks(self):
        unlock_calls = []
        self.mgr.on_trigger_unlock_cb = lambda cid: unlock_calls.append(cid)

        self.mgr.handle_event({"event": "success"}, chat_id=123)
        self.mgr.handle_event({"event": "press", "kind": "click", "duration_ms": 100}, chat_id=123)
        self.mgr.handle_event({"event": "press", "kind": "click", "duration_ms": 110}, chat_id=123)
        assert len(unlock_calls) == 1

        assert self.mgr._gesture_tracker.last_unlock_consumed_count == 2


        self.mgr.physical_morse_unlock_eligible = True
        self.mgr._gesture_tracker.gesture_buffer = [(s, t - 10.0) for (s, t) in self.mgr._gesture_tracker.gesture_buffer]
        self.mgr._gesture_tracker.last_unlock_triggered_at -= 10.0

        self.mgr.handle_event({"event": "press", "kind": "click", "duration_ms": 100}, chat_id=123)
        assert self.mgr._gesture_tracker.last_unlock_consumed_count == 0

        assert len(self.mgr._gesture_tracker.gesture_buffer) == 1


        self.mgr.handle_event({"event": "press", "kind": "click", "duration_ms": 100}, chat_id=123)
        assert len(unlock_calls) == 2


    def test_clicks_without_morse_eligibility_do_not_trigger_unlock(self):
        unlock_triggered = []
        self.mgr.on_trigger_unlock_cb = lambda cid: unlock_triggered.append(cid)
        self.mgr.physical_morse_unlock_eligible = False

        self.mgr.handle_event({"event": "press", "kind": "click", "duration_ms": 100}, chat_id=123)
        self.mgr.handle_event({"event": "press", "kind": "click", "duration_ms": 100}, chat_id=123)
        assert len(unlock_triggered) == 0


    def test_failed_morse_notifies_user_with_attempt_counter(self):
        self.mgr.handle_event({"event": "failed", "failed_attempts": 1}, chat_id=123)
        self.mock_ui.send_message.assert_called()
        last_call_text = self.mock_ui.send_message.call_args[0][1]
        assert "Неверный пароль" in last_call_text

        assert "1 из 3" in last_call_text


    def test_failed_morse_shortly_after_unlock_gesture_is_suppressed(self):
        self.mgr._gesture_tracker.last_unlock_gesture_at = time.time()
        self.mock_ui.send_message.reset_mock()
        self.mgr.handle_event({"event": "failed", "failed_attempts": 1}, chat_id=123)
        self.mock_ui.send_message.assert_not_called()
        self.mock_mqtt.publish_esp_action.assert_called_with("UNLOCK_PHYSICAL_INPUT")

    def test_failed_morse_event_suppressed_and_unlocked_in_test_mode(self):
        self.mgr.mode = "test"
        self.mgr.handle_event({"event": "failed", "failed_attempts": 1}, 12345)
        assert self.mock_mqtt.publish_esp_action.call_args[0][0] == "UNLOCK_PHYSICAL_INPUT"

        self.mock_ui.send_message.assert_not_called()

    def test_test_mode_suppresses_failed_and_locked_events(self):
        self.mgr.mode = "test"
        self.mgr.esp_locked = False

        self.mgr.handle_event({"event": "failed", "failed_attempts": 2}, 123456)
        assert not (self.mgr.esp_locked)

        self.mock_mqtt.publish_esp_action.assert_called_with("UNLOCK_PHYSICAL_INPUT")

        self.mgr.handle_event({"event": "locked"}, 123456)
        assert not (self.mgr.esp_locked)

        self.mock_ui.send_message.assert_not_called()

    def test_physical_test_callback_toggles_esp_diagnostics_mode(self):
        app = MagicMock()
        app.ui = self.mock_ui
        app.mqtt = self.mock_mqtt
        app.physical_btn = self.mgr

        assert route_physical_callback(app, "physical_test", 123456, 999, "cb_test")

        self.mock_mqtt.publish_esp_action.assert_called_with(
            "START_PHYSICAL_TEST", value=None, command_id=self.mgr.pending_command_id
        )
        assert self.mgr.mode is None

        self.mgr.handle_ack({"id": self.mgr.pending_command_id, "result": "executed"}, chat_id=123456)
        assert self.mgr.mode == "test"


        self.mock_mqtt.publish_esp_action.reset_mock()
        assert route_physical_callback(app, "physical_button", 123456, 999, "cb_back")

        assert self.mgr.mode is None

        self.mock_mqtt.publish_esp_action.assert_called_with("STOP_PHYSICAL_TEST")

    def test_handle_ack_ignores_none_when_no_pending_command(self):
        self.mgr.pending_command_id = None
        self.mgr.saved_password = "EXISTING_PASSWORD"

        self.mgr.handle_ack({"id": None, "result": "executed"}, chat_id=123)
        assert self.mgr.saved_password == "EXISTING_PASSWORD"

        self.mock_ui.send_message.assert_not_called()

    def test_physical_button_does_not_hijack_when_mode_is_none_even_if_input_msg_remains(self):
        self.mgr.mode = None
        self.mgr.input_message_id = 9999
        self.mgr.input_entries = []

        self.mgr.handle_event({"event": "press", "kind": "click", "duration_ms": 120}, 123456)
        assert len(self.mgr.input_entries) == 0



def test_physical_button_none_attempts_and_delete_confirm():
    ui = MagicMock()
    mqtt = MagicMock()
    mqtt.esp_status = "online"
    mqtt.publish_esp_action.return_value = "cmd-esp-1"
    pb = PhysicalButtonManager(telegram_ui=ui, mqtt_gateway=mqtt)

    pb.handle_event({"event": "failed", "failed_attempts": None}, 123)
    assert "попытка 1 из 3" in ui.send_message.call_args[0][1]

    app = MagicMock()
    app.physical_btn = pb
    app.mqtt = mqtt
    app.ui = ui
    route_physical_callback(app, "physical_password_delete", 123, 55, "cb1")
    assert "physical_password_delete_confirm" in str(ui.send_message.call_args.kwargs["reply_markup"])
    mqtt.publish_esp_action.assert_not_called()

    route_physical_callback(app, "physical_password_delete_confirm", 123, 55, "cb2")
    mqtt.publish_esp_action.assert_called_once_with(
        "DELETE_PHYSICAL_PASSWORD", value=None, command_id=pb.pending_command_id,
    )

def test_power_flow_and_physical_button_concurrency_and_timeout_helpers():
    from vds_bot.physical_button import PhysicalButtonManager
    from vds_bot.physical_events import handle_unlock_gesture_triggered

    ui = MagicMock()
    mqtt = MagicMock()
    pf = PowerFlowManager(ui, mqtt)
    pf.stage = PowerFlowStage.UNLOCKING
    pf.pending_unlock_command_id = "cmd-timeout"
    pf.chat_id = 123

    lock_held_during_callback = []
    pf.on_unlock_failed = lambda cid, reason: lock_held_during_callback.append(pf._lock.locked())
    pf.handle_unlock_timeout("cmd-timeout", 999)
    assert pf.pending_unlock_command_id is None
    assert lock_held_during_callback == [False]

    btn = PhysicalButtonManager(MagicMock(), MagicMock())
    btn.physical_morse_unlock_eligible = True
    btn.last_physical_morse_success_at = time.time()
    triggered = []
    barrier = threading.Barrier(4)
    btn.on_trigger_unlock_cb = lambda cid: triggered.append(cid)

    def worker():
        barrier.wait(timeout=5)
        handle_unlock_gesture_triggered(btn, 42)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5)
    assert len(triggered) == 1

def test_physical_unlock_and_workspace_edits_existing_message_on_unlocked_session():
    """Verify handle_physical_unlock_and_workspace_trigger edits existing message instead of sending duplicate."""
    from vds_bot.bot import PcControlBotApp

    ui = MagicMock()
    ui.send_message.return_value = {"message_id": 777}
    mqtt = MagicMock()
    mqtt.system_session = "unlocked"
    mqtt.system_status = "online"
    power_flow = MagicMock()
    power_flow.stage = "IDLE"
    power_flow.start_direct_setup.return_value = "ws_test"
    app = PcControlBotApp.create_for_tests(ui=ui, mqtt=mqtt, power_flow=power_flow)
    app.workspace.start_async_workspace_setup = MagicMock()

    # 1. Trigger unlock when unlocked -> sends "Windows уже разблокирована"
    app.handle_physical_unlock_trigger(12345)
    assert app.last_unlock_gesture_msg_id == 777
    assert app.ui.send_message.call_count == 1

    # 2. Trigger combo 1 second later -> must edit message 777 rather than sending a new one
    app.handle_physical_unlock_and_workspace_trigger(12345)
    assert app.ui.send_message.call_count == 2
    args, kwargs = app.ui.send_message.call_args
    assert kwargs.get("message_id") == 777
    assert "запускаю рабочий сетап" in args[1]

def test_physical_router_recording_guards_and_esp_offline():
    """Verify physical router prevents starting recording if ESP is offline or publish fails, and cancel publishes to ESP."""
    from vds_bot.routers.physical_router import route_physical_callback

    app = MagicMock()
    app.mqtt.esp_status = "offline"
    app.physical_btn = MagicMock()
    app.physical_btn._lock = threading.Lock()
    app.ui.answer_callback = MagicMock()

    # ESP offline guard
    handled = route_physical_callback(app, "physical_record_begin", 123, 456, callback_id="cb-rec")
    assert handled is True
    app.ui.answer_callback.assert_called_with("cb-rec", "❌ Контроллер ESP8266 не в сети!", alert=True)

    # Cancel recording notifies ESP
    app.mqtt.esp_status = "online"
    handled = route_physical_callback(app, "physical_cancel_record", 123, 456, callback_id="cb-cancel")
    assert handled is True
    app.mqtt.publish_esp_action.assert_called_with("CANCEL_PHYSICAL_RECORDING")

def test_physical_button_dead_builder_methods_purged():
    """Verify dead physical_builder methods have been removed from PhysicalButtonManager."""
    from vds_bot.physical_button import PhysicalButtonManager
    pbtn = PhysicalButtonManager(MagicMock(), MagicMock())
    assert not hasattr(pbtn, "physical_builder_text")
    assert not hasattr(pbtn, "physical_builder_markup")


def test_physical_router_enforces_esp_online_and_minimum_lengths():
    from vds_bot.physical_button import PhysicalButtonManager
    from vds_bot.routers.physical_router import route_physical_callback

    app = MagicMock()
    app.mqtt.esp_status = "stale"
    app.physical_btn = PhysicalButtonManager(app.ui, app.mqtt)
    assert route_physical_callback(app, "physical_test", 123, 42, "cb1") is True
    assert app.physical_btn.mode is None
    assert app.ui.answer_callback.call_args.kwargs["alert"] is True

    app.mqtt.esp_status = "online"
    app.physical_btn.password_draft = ["C", "H"]
    assert route_physical_callback(app, "physical_save", 123, 42, "cb2") is True
    assert app.ui.answer_callback.call_args.kwargs["alert"] is True
    app.mqtt.publish_esp_action.assert_not_called()

    app.physical_btn.unlock_draft = ["C"]
    app.physical_btn.saved_unlock_pattern = "CC"
    assert route_physical_callback(app, "unlock_pat_save", 123, 42, "cb3") is True
    assert app.ui.answer_callback.call_args.kwargs["alert"] is True
    assert app.physical_btn.saved_unlock_pattern == "CC"


def test_physical_button_handles_non_dict_payloads_and_null_sequence():
    from vds_bot.physical_button import PhysicalButtonManager

    ui = MagicMock()
    btn = PhysicalButtonManager(ui, MagicMock())
    btn.handle_ack("not-a-dict", 123)
    btn.handle_event(["not-a-dict"], 123)

    btn.mode = "record_password"
    btn.password_draft = []
    btn.active_message_id = 55
    btn.handle_event({"event": "recorded", "sequence": None}, 123)
    ui.send_message.assert_called_once()
    assert "(0 шагов)" in ui.send_message.call_args[0][1]


def test_physical_control_menu_masks_saved_password():
    ui = MagicMock()
    btn = PhysicalButtonManager(ui, MagicMock())
    btn.set_saved_password("CHCH")
    rendered = btn.physical_control_text()
    assert "Пароль включения: •••• (4 шагов)" in rendered
    pwd_line = next(line for line in rendered.splitlines() if "Пароль включения:" in line)
    assert "CLICK" not in pwd_line and "HOLD" not in pwd_line


def test_physical_test_and_record_require_positive_ack_before_entering_mode():
    ui = MagicMock()
    ui.send_message.return_value = {"message_id": 70}
    mqtt = MagicMock()
    mqtt.esp_status = "online"
    mqtt.publish_esp_action.return_value = "cmd-test-1"
    app = MagicMock()
    app.ui = ui
    app.mqtt = mqtt
    btn = PhysicalButtonManager(ui, mqtt)
    app.physical_btn = btn

    assert route_physical_callback(app, "physical_test", 123, 55, "cb-t") is True
    assert btn.mode is None
    btn.handle_ack({"id": btn.pending_command_id, "result": "cooldown"}, chat_id=123)
    assert btn.mode is None
    assert "cooldown" in ui.send_message.call_args[0][1]

    assert route_physical_callback(app, "physical_record_begin", 123, 55, "cb-r") is True
    assert btn.mode is None
    btn.handle_ack({"id": btn.pending_command_id, "result": "expired"}, chat_id=123)
    assert btn.mode is None
    assert "expired" in ui.send_message.call_args[0][1]


def test_esp_status_heartbeat_syncs_pbtn_locked_after_reconnect():
    from vds_bot.mqtt_dispatcher import MqttDispatcher
    from vds_bot.mqtt_gateway import MqttGateway

    gw = MqttGateway("127.0.0.1", 1883, "u", "p")
    gw._on_esp_status_message('{"state":"online","ts":1800000000,"pbtn_locked":true}', retain=False)
    assert gw._esp_pbtn_locked is True

    app = MagicMock()
    app.mqtt = gw
    app.physical_btn = PhysicalButtonManager(MagicMock(), gw)
    app.power_flow = MagicMock()
    app.scheduler = MagicMock()
    app.scheduler.check_shutdown_confirmation.return_value = False
    dispatcher = MqttDispatcher(app)
    dispatcher.on_mqtt_event("health_update", {
        "esp_status": "online",
        "esp_pbtn_locked": gw._esp_pbtn_locked,
        "system_status": "offline",
        "system_session": "unknown",
        "desktop_status": "offline",
    })
    assert app.physical_btn.esp_locked is True
    app.save_state.assert_called_once()


def test_physical_start_test_ack_binds_message_id_for_press_updates():
    ui = MagicMock()
    ui.send_message.return_value = {"message_id": 888}
    btn = PhysicalButtonManager(ui, MagicMock())
    btn.pending_command_id = "cmd-test-1"
    btn.pending_action_kind = "start_test"
    btn.pending_action_message_id = 42
    btn.input_message_id = None
    btn.active_message_id = None

    btn.handle_ack({"id": "cmd-test-1", "result": "executed"}, 123)
    assert btn.mode == "test"
    assert btn.input_message_id == 888
    assert btn.active_message_id == 888


def test_physical_router_rejects_invalid_pattern_symbols():
    from vds_bot.routers.physical_router import route_physical_callback

    app = MagicMock()
    app.physical_btn = PhysicalButtonManager(app.ui, app.mqtt)
    app.physical_btn.mode = "record_password"
    assert route_physical_callback(app, "physical_add:X", 123, 42, "cb-bad1") is True
    assert app.physical_btn.password_draft == []
    assert app.ui.answer_callback.call_args.kwargs["alert"] is True

    app.physical_btn.mode = "record_unlock_pattern"
    app.physical_btn.unlock_draft = ["C"]
    assert route_physical_callback(app, "unlock_pat_add:Z", 123, 42, "cb-bad2") is True
    assert app.physical_btn.unlock_draft == ["C"]
    assert app.ui.answer_callback.call_args.kwargs["alert"] is True
