#!/usr/bin/env python3
"""
Unit and integration tests for interactive physical button workflows:
- Live physical button press tracking during password recording
- Live physical button press tracking during Windows unlock pattern setup
- ESP 'recorded' event finalization
- Gesture recognition isolation during active configuration modes
- Dynamic markup generation (delete password and emergency unlock buttons)
"""

import sys
from pathlib import Path
from unittest.mock import MagicMock

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR))
sys.path.insert(0, str(ROOT_DIR / "vds_bot"))

from vds_bot.physical_button import PhysicalButtonManager


def test_record_password_live_physical_presses():
    """Verify physical button presses dynamically update message in record_password mode."""
    mock_ui = MagicMock()
    mock_ui.send_message.return_value = {"message_id": 999}
    mock_mqtt = MagicMock()
    mgr = PhysicalButtonManager(mock_ui, mock_mqtt)

    mgr.mode = "record_password"
    mgr.active_message_id = 999
    mgr.password_draft = []

    # Press 1: Click 164 ms
    mgr.handle_event({"event": "press", "kind": "click", "duration_ms": 164}, chat_id=123)
    assert mgr.password_draft == ["C"]
    assert mgr.last_press_info == "Click (164 ms)"
    assert mock_ui.send_message.call_count == 1
    args, kwargs = mock_ui.send_message.call_args
    assert kwargs.get("message_id") == 999
    assert "CLICK" in args[1]
    assert "164 ms" in args[1]
    assert "1 / 12" in args[1]

    # Press 2: Hold 935 ms
    mgr.handle_event({"event": "press", "kind": "hold", "duration_ms": 935}, chat_id=123)
    assert mgr.password_draft == ["C", "H"]
    assert mgr.last_press_info == "Hold (935 ms)"
    assert mock_ui.send_message.call_count == 2
    args, kwargs = mock_ui.send_message.call_args
    assert "CLICK · HOLD" in args[1]
    assert "935 ms" in args[1]
    assert "2 / 12" in args[1]


def test_record_password_recorded_event_finalization():
    """Verify ESP 'recorded' event finalizes draft and prompts for saving to ESP."""
    mock_ui = MagicMock()
    mock_ui.send_message.return_value = {"message_id": 999}
    mock_mqtt = MagicMock()
    mgr = PhysicalButtonManager(mock_ui, mock_mqtt)

    mgr.mode = "record_password"
    mgr.active_message_id = 999
    mgr.password_draft = ["C", "H", "C", "C"]

    mgr.handle_event({"event": "recorded", "sequence": "CHCC"}, chat_id=123)
    assert mgr.mode is None
    assert mgr.active_message_id is None
    assert mgr.password_draft == ["C", "H", "C", "C"]

    mock_ui.send_message.assert_called_once()
    args, kwargs = mock_ui.send_message.call_args
    assert "Пароль на кнопке зафиксирован (4 шагов)" in args[1]
    markup = kwargs.get("reply_markup", {})
    inline = markup.get("inline_keyboard", [])
    save_callbacks = [btn.get("callback_data", "") for row in inline for btn in row if btn.get("callback_data", "").startswith("physical_record_save:")]
    assert len(save_callbacks) == 1
    assert "CHCC" not in save_callbacks[0]
    token = save_callbacks[0].split(":", 1)[1]
    assert mgr.resolve_recorded_draft(token) == "CHCC"


def test_unlock_pattern_live_physical_presses():
    """Verify physical button presses dynamically update message in record_unlock_pattern mode."""
    mock_ui = MagicMock()
    mock_ui.send_message.return_value = {"message_id": 888}
    mock_mqtt = MagicMock()
    mgr = PhysicalButtonManager(mock_ui, mock_mqtt)

    mgr.mode = "record_unlock_pattern"
    mgr.active_message_id = 888
    mgr.unlock_draft = []

    mgr.handle_event({"event": "press", "kind": "click", "duration_ms": 120}, chat_id=123)
    mgr.handle_event({"event": "press", "kind": "hold", "duration_ms": 750}, chat_id=123)
    assert mgr.unlock_draft == ["C", "H"]
    assert mgr.last_press_info == "Hold (750 ms)"
    args, kwargs = mock_ui.send_message.call_args
    assert "CLICK · HOLD" in args[1]
    assert "750 ms" in args[1]
    assert kwargs.get("message_id") == 888


def test_gestures_isolated_during_active_configuration_modes():
    """Verify normal unlock gestures never fire while in record_password, record_unlock_pattern, or test modes."""
    mock_ui = MagicMock()
    mock_mqtt = MagicMock()
    mgr = PhysicalButtonManager(mock_ui, mock_mqtt)
    triggered = []
    mgr.on_trigger_unlock_cb = lambda cid: triggered.append(cid)
    mgr.physical_morse_unlock_eligible = True

    # In record_password mode:
    mgr.mode = "record_password"
    mgr.active_message_id = 100
    mgr.handle_event({"event": "press", "kind": "click", "duration_ms": 100}, chat_id=123)
    mgr.handle_event({"event": "press", "kind": "click", "duration_ms": 100}, chat_id=123)
    assert len(triggered) == 0, "Unlock must not trigger during password recording!"

    # In test mode:
    mgr.mode = "test"
    mgr.active_message_id = 101
    mgr.handle_event({"event": "press", "kind": "click", "duration_ms": 100}, chat_id=123)
    mgr.handle_event({"event": "press", "kind": "click", "duration_ms": 100}, chat_id=123)
    assert len(triggered) == 0, "Unlock must not trigger during diagnostic test!"


def test_physical_control_markup_dynamic_buttons():
    """Verify clean physical button menu shows buttons conditionally."""
    mock_ui = MagicMock()
    mock_ui.templates.back_button.return_value = [{"text": "⬅ Назад", "callback_data": "settings_menu"}]
    mock_mqtt = MagicMock()
    mgr = PhysicalButtonManager(mock_ui, mock_mqtt)

    # 1. Default state: No password, not locked
    markup = mgr.physical_control_markup()
    flat_buttons = [btn["text"] for row in markup["inline_keyboard"] for btn in row]
    flat_callbacks = [btn["callback_data"] for row in markup["inline_keyboard"] for btn in row]

    assert "Задать пароль включения" in flat_buttons
    assert "physical_record_begin" in flat_callbacks
    assert not any("Удалить" in t for t in flat_buttons)
    assert not any("Разблокировать" in t for t in flat_buttons)

    # 2. Password set
    mgr.saved_password = "CHCC"
    markup2 = mgr.physical_control_markup()
    flat_buttons2 = [btn["text"] for row in markup2["inline_keyboard"] for btn in row]
    assert "Изменить пароль включения" in flat_buttons2
    assert any("Удалить" in t for t in flat_buttons2)
    assert not any("Разблокировать" in t for t in flat_buttons2)

    # 3. ESP Locked
    mgr.esp_locked = True
    markup3 = mgr.physical_control_markup()
    flat_buttons3 = [btn["text"] for row in markup3["inline_keyboard"] for btn in row]
    assert any("Разблокировать" in t for t in flat_buttons3)


def test_bot_callback_workflow():
    """Verify bot callback handling for new unified recording actions."""
    import vds_bot.bot as bot
    user_id = bot.ALLOWED_USER_ID
    ui = MagicMock()
    mqtt = MagicMock()
    mqtt.esp_status = "online"
    app = bot.PcControlBotApp.create_for_tests(
        ui=ui,
        mqtt=mqtt,
        physical_btn=PhysicalButtonManager(ui, mqtt),
        allowed_user_id=user_id,
    )
    app.save_state = MagicMock()

    # 1. Start unified recording via physical_record_begin (waits for ESP ACK)
    app.ui.send_message.return_value = {"message_id": 555}
    cb = {
        "id": "cb1",
        "data": "physical_record_begin",
        "from": {"id": user_id},
        "message": {"chat": {"id": user_id}, "message_id": 500},
    }
    app.handle_callback(cb)
    assert app.mqtt.publish_esp_action.call_args[0][0] == "START_PHYSICAL_RECORDING"
    rec_cmd_id = app.mqtt.publish_esp_action.call_args.kwargs["command_id"]
    assert app.physical_btn.mode is None
    app.physical_btn.handle_ack({"id": rec_cmd_id, "result": "executed"}, chat_id=user_id)
    assert app.physical_btn.mode == "record_password"
    assert app.physical_btn.active_message_id == 555

    # 2. Add via bot button
    cb_add = {
        "id": "cb2",
        "data": "physical_add:C",
        "from": {"id": user_id},
        "message": {"chat": {"id": user_id}, "message_id": 555},
    }
    app.handle_callback(cb_add)
    assert app.physical_btn.password_draft == ["C"]
    assert app.physical_btn.last_press_info == "Введено в боте"

    # 3. Clear draft
    cb_clear = {
        "id": "cb3",
        "data": "physical_clear",
        "from": {"id": user_id},
        "message": {"chat": {"id": user_id}, "message_id": 555},
    }
    app.handle_callback(cb_clear)
    assert app.physical_btn.password_draft == []

    # 4. Cancel recording
    cb_cancel = {
        "id": "cb4",
        "data": "physical_cancel_record",
        "from": {"id": user_id},
        "message": {"chat": {"id": user_id}, "message_id": 555},
    }
    app.handle_callback(cb_cancel)
    assert app.physical_btn.mode is None
    assert app.physical_btn.active_message_id is None


def test_expired_physical_test_mode_does_not_suppress_failed_or_locked(monkeypatch):
    import vds_bot.physical_button as pbtn_mod

    clock = [1000.0]
    monkeypatch.setattr(pbtn_mod.time, "time", lambda: clock[0])
    mock_ui = MagicMock()
    mock_mqtt = MagicMock()
    mgr = PhysicalButtonManager(mock_ui, mock_mqtt)
    mgr.mode = "test"
    mgr.mode_started_at = 1000.0

    # After ESP 120s test timeout, bot should NOT suppress errors or send UNLOCK_PHYSICAL_INPUT
    clock[0] = 1125.0
    mgr.handle_event({"event": "failed", "failed_attempts": 2}, chat_id=123)
    assert mgr.mode is None
    mock_mqtt.publish_esp_action.assert_not_called()
    assert "Неверный пароль" in mock_ui.send_message.call_args[0][1]

    # Locked event after timeout must persist esp_locked=True
    mgr.handle_event({"event": "locked"}, chat_id=123)
    assert mgr.esp_locked is True
    assert "заблокирована" in mock_ui.send_message.call_args[0][1]


def test_unlock_pattern_begin_waits_for_esp_ack_and_stops_on_save_or_navigation():
    import vds_bot.bot as bot
    from vds_bot.routers.physical_router import route_physical_callback

    user_id = bot.ALLOWED_USER_ID
    ui = MagicMock()
    ui.send_message.return_value = {"message_id": 777}
    mqtt = MagicMock()
    mqtt.esp_status = "offline"
    pbtn = PhysicalButtonManager(ui, mqtt)
    app = bot.PcControlBotApp.create_for_tests(
        ui=ui,
        mqtt=mqtt,
        physical_btn=pbtn,
        allowed_user_id=user_id,
    )
    app.save_state = MagicMock()

    # Offline ESP must reject unlock pattern recording
    assert route_physical_callback(app, "physical_unlock_pattern_begin", user_id, 500, "cb-off") is True
    assert pbtn.mode is None
    assert ui.answer_callback.call_args.kwargs["alert"] is True

    # Online ESP: sends START_PHYSICAL_UNLOCK_RECORDING and waits for ACK before enabling mode
    mqtt.esp_status = "online"
    assert route_physical_callback(app, "physical_unlock_pattern_begin", user_id, 500, "cb-on") is True
    assert mqtt.publish_esp_action.call_args[0][0] == "START_PHYSICAL_UNLOCK_RECORDING"
    cmd_id = mqtt.publish_esp_action.call_args.kwargs["command_id"]
    assert pbtn.mode is None

    # Rejection ACK keeps mode disabled
    mqtt.publish_esp_action.return_value = "other-cmd"
    pbtn.handle_ack({"id": cmd_id, "result": "expired"}, user_id)
    assert pbtn.mode is None

    # Confirmed ACK activates record_unlock_pattern mode
    assert route_physical_callback(app, "physical_unlock_pattern_begin", user_id, 500, "cb-on2") is True
    cmd_id2 = mqtt.publish_esp_action.call_args.kwargs["command_id"]
    pbtn.handle_ack({"id": cmd_id2, "result": "executed"}, user_id)
    assert pbtn.mode == "record_unlock_pattern"
    assert pbtn.mode_started_at > 0.0

    # Navigating away via handle_callback must send STOP_PHYSICAL_UNLOCK_RECORDING
    app.handle_callback(
        {
            "id": "cb-nav",
            "data": "settings_menu",
            "from": {"id": user_id},
            "message": {"chat": {"id": user_id}, "message_id": 777},
        }
    )
    assert pbtn.mode is None
    assert any(c[0][0] == "STOP_PHYSICAL_UNLOCK_RECORDING" for c in mqtt.publish_esp_action.call_args_list)

    # Re-enter and save via unlock_pat_save -> stops ESP recording too
    pbtn.mode = "record_unlock_pattern"
    pbtn.mode_started_at = 10**12
    pbtn.unlock_draft = ["C", "H"]
    mqtt.publish_esp_action.reset_mock()
    assert route_physical_callback(app, "unlock_pat_save", user_id, 777, "cb-save") is True
    mqtt.publish_esp_action.assert_called_with("STOP_PHYSICAL_UNLOCK_RECORDING")
    assert pbtn.saved_unlock_pattern == "CH"
    assert pbtn.mode is None


def test_unlock_pattern_edits_rejected_when_session_expired(monkeypatch):
    import vds_bot.physical_button as pbtn_mod
    from vds_bot.routers.physical_router import route_physical_callback

    clock = [2000.0]
    monkeypatch.setattr(pbtn_mod.time, "time", lambda: clock[0])

    app = MagicMock()
    app.mqtt.esp_status = "online"
    app.physical_btn = PhysicalButtonManager(app.ui, app.mqtt)
    app.physical_btn.mode = "record_unlock_pattern"
    app.physical_btn.mode_started_at = 2000.0
    app.physical_btn.unlock_draft = ["C", "C"]

    clock[0] = 2125.0
    assert route_physical_callback(app, "unlock_pat_add:H", 123, 42, "cb-exp") is True
    assert app.ui.answer_callback.call_args.kwargs["alert"] is True
    assert app.physical_btn.mode is None
    assert app.physical_btn.unlock_draft == ["C", "C"]


def test_late_recording_events_ignored_after_manual_save():
    from vds_bot.routers.physical_router import route_physical_callback

    ui = MagicMock()
    ui.send_message.return_value = {"message_id": 999}
    mqtt = MagicMock()
    mqtt.esp_status = "online"
    app = MagicMock()
    app.ui = ui
    app.mqtt = mqtt
    pbtn = PhysicalButtonManager(ui, mqtt)
    app.physical_btn = pbtn

    assert route_physical_callback(app, "physical_record_begin", 123, 500, "cb1") is True
    pbtn.handle_ack({"id": pbtn.pending_command_id, "result": "executed"}, chat_id=123)
    pbtn.password_draft = ["C", "H", "C", "H"]
    assert route_physical_callback(app, "physical_save", 123, 999, "cb2") is True
    assert pbtn.mode is None
    assert pbtn.active_message_id is None
    ui.send_message.reset_mock()

    # Delayed 'recorded', 'record_too_short', and 'record_timeout' events must be ignored
    pbtn.handle_event({"event": "recorded", "sequence": "CCCC"}, chat_id=123)
    pbtn.handle_event({"event": "record_too_short"}, chat_id=123)
    pbtn.handle_event({"event": "record_timeout"}, chat_id=123)
    ui.send_message.assert_not_called()


def test_esp_timeout_and_one_click_events():
    ui = MagicMock()
    mqtt = MagicMock()
    pbtn = PhysicalButtonManager(ui, mqtt)

    # 1. test_timeout ends test session and updates message
    pbtn.mode = "test"
    pbtn.mode_started_at = 100.0
    pbtn.input_message_id = 50
    pbtn.input_entries = ["Click 100 ms"]
    pbtn.handle_event({"event": "test_timeout"}, chat_id=123)
    assert pbtn.mode is None
    assert pbtn.input_entries == []
    assert "таймауту" in ui.send_message.call_args[0][1]
    assert ui.send_message.call_args.kwargs.get("message_id") == 50

    # 2. unlock_record_timeout ends record_unlock_pattern session
    ui.send_message.reset_mock()
    pbtn.mode = "record_unlock_pattern"
    pbtn.mode_started_at = 200.0
    pbtn.active_message_id = 60
    pbtn.handle_event({"event": "unlock_record_timeout"}, chat_id=123)
    assert pbtn.mode is None
    assert "таймауту" in ui.send_message.call_args[0][1]
    assert ui.send_message.call_args.kwargs.get("message_id") == 60

    # 3. one_click does NOT arm Morse unlock eligibility
    ui.send_message.reset_mock()
    pbtn.physical_morse_unlock_eligible = False
    pbtn.handle_event({"event": "one_click"}, chat_id=123)
    assert pbtn.physical_morse_unlock_eligible is False
    ui.send_message.assert_not_called()


def test_late_recorded_event_cannot_hijack_other_active_mode():
    ui = MagicMock()
    mqtt = MagicMock()
    pbtn = PhysicalButtonManager(ui, mqtt)
    pbtn.mode = "test"
    pbtn.mode_started_at = 10**12
    pbtn.active_message_id = 777
    pbtn.input_message_id = 777

    pbtn.handle_event({"event": "recorded", "sequence": "CHCH"}, chat_id=123)
    assert pbtn.mode == "test"
    assert pbtn.active_message_id == 777
    ui.send_message.assert_not_called()


def test_bot_draft_edits_prevent_late_esp_recorded_overwrite():
    from vds_bot.routers.physical_router import route_physical_callback

    ui = MagicMock()
    ui.send_message.return_value = {"message_id": 999}
    mqtt = MagicMock()
    mqtt.esp_status = "online"
    mqtt.publish_esp_action.return_value = "cmd-rec-1"
    app = MagicMock()
    app.ui = ui
    app.mqtt = mqtt
    pbtn = PhysicalButtonManager(ui, mqtt)
    app.physical_btn = pbtn

    assert route_physical_callback(app, "physical_record_begin", 123, 500, "cb1") is True
    pbtn.handle_ack({"id": pbtn.pending_command_id, "result": "executed"}, chat_id=123)
    assert pbtn.mode == "record_password"
    mqtt.publish_esp_action.reset_mock()

    assert route_physical_callback(app, "physical_add:C", 123, 999, "cb2") is True
    assert route_physical_callback(app, "physical_add:H", 123, 999, "cb3") is True
    mqtt.publish_esp_action.assert_called_once_with("CANCEL_PHYSICAL_RECORDING")
    ui.send_message.reset_mock()

    # Even if a late ESP recorded packet arrives in flight, it must not overwrite the bot draft
    pbtn.handle_event({"event": "recorded", "sequence": "CCCC"}, chat_id=123)
    assert pbtn.password_draft == ["C", "H"]
    assert pbtn.mode == "record_password"
    ui.send_message.assert_not_called()
