import threading
from unittest.mock import MagicMock, patch

import pytest
import requests

from scripts.deploy_vds import compute_manifest
from vds_bot.bot import PcControlBotApp
from vds_bot.mqtt_gateway import MqttGateway
from vds_bot.power_flow import PowerFlowManager, PowerFlowStage
from vds_bot.telegram_client import TelegramBotApi
from vds_bot.telegram_delivery import TelegramDelivery, send_message_with_callback


def test_slow_telegram_does_not_delay_next_mqtt_ack():
    started = threading.Event()
    release = threading.Event()
    ack_received = threading.Event()
    ui = TelegramBotApi("test")
    ui._send_message = MagicMock(side_effect=lambda *args: (started.set(), release.wait(3)))
    monitoring = MagicMock()
    monitoring.latest_telemetry = {}
    monitoring.process_telemetry.return_value = ["alert"]
    power_flow = MagicMock()
    power_flow.handle_ack.side_effect = lambda data: ack_received.set()
    app = PcControlBotApp.create_for_tests(
        ui=ui,
        allowed_user_id=123,
        monitoring=monitoring,
        power_flow=power_flow,
        physical_btn=MagicMock(),
    )
    app.scheduler.is_user_in_telegram_on_pc = lambda: False
    gateway = MqttGateway("offline", "offline", on_event_callback=app.mqtt_dispatcher.on_mqtt_event_with_delivery)
    app.mqtt = gateway
    gateway._dispatch_thread.start()
    try:
        gateway._emit("telemetry", {})
        assert started.wait(2)
        gateway._emit("ack", {"id": "next", "result": "executed", "data": {}})
        assert ack_received.wait(2)
    finally:
        release.set()
        gateway.stop(timeout=3)
        ui.close_sessions()


def test_delivery_module_is_in_release_manifest():
    assert "vds_bot/telegram_delivery.py" in compute_manifest()["files"]


def test_same_chat_preserves_order_and_delivers_actual_message_id():
    started = threading.Event()
    release = threading.Event()
    received = []
    ui = TelegramBotApi("test")

    def send(chat_id, text, *args):
        if text == "first":
            started.set()
            assert release.wait(3)
        received.append(text)
        return {"message_id": 55}

    ui._send_message = send
    result_ids = []
    try:
        with ui.delivery.event_context():
            send_message_with_callback(ui, 123, "first", lambda res: result_ids.append(res["message_id"]))
            assert started.wait(2)
            ui.send_message(123, "second", message_id=55)
        release.set()
        ui.delivery.close()
        assert received == ["first", "second"]
        assert result_ids == [55]
    finally:
        release.set()
        ui.close_sessions()


def test_synchronous_reply_waits_for_prior_event_and_uses_callers_thread():
    started = threading.Event()
    release = threading.Event()
    delivered = []
    ui = TelegramBotApi("test")

    def send(chat_id, text, *args):
        if text == "event":
            started.set()
            assert release.wait(3)
        delivered.append((text, threading.current_thread().name))
        return {"message_id": 44}

    ui._send_message = send
    try:
        with ui.delivery.event_context():
            ui.send_message(123, "event", message_id=44)
        assert started.wait(2)
        user_thread = threading.Thread(target=lambda: ui.send_message(123, "reply", message_id=44), name="telegram-callback")
        user_thread.start()
        assert user_thread.is_alive()
        release.set()
        user_thread.join(timeout=3)
        assert not user_thread.is_alive()
        assert [text for text, _ in delivered] == ["event", "reply"]
        assert delivered[-1][1] == "telegram-callback"
    finally:
        release.set()
        ui.close_sessions()


def test_delivery_timeout_cancels_queued_work():
    started = threading.Event()
    release = threading.Event()
    ui = TelegramBotApi("test")
    ui._send_message = MagicMock(side_effect=lambda *args: (started.set(), release.wait(3)))
    try:
        with ui.delivery.event_context():
            ui.send_message(123, "first")
            assert started.wait(2)
            ui.send_message(123, "second")
        ui.delivery.close(timeout=0.05)
        release.set()
        ui.delivery._executor.shutdown(wait=True)
        assert ui._send_message.call_count == 1
    finally:
        release.set()
        ui.close_sessions()


def test_delivery_queue_limit_reports_rejection():
    started = threading.Event()
    release = threading.Event()
    delivery = TelegramDelivery(workers=1, max_pending=1)
    try:
        delivery.submit(1, lambda: (started.set(), release.wait(3)))
        assert started.wait(2)
        rejected = delivery.submit(1, lambda: None)
        assert isinstance(rejected.exception(timeout=1), RuntimeError)
    finally:
        release.set()
        delivery.close()


def test_slow_chat_does_not_block_delivery_to_another_chat():
    started = threading.Event()
    release = threading.Event()
    other_delivered = threading.Event()
    ui = TelegramBotApi("test")

    def send(chat_id, text, *args):
        if chat_id == 1:
            started.set()
            assert release.wait(3)
        else:
            other_delivered.set()
        return {"message_id": 42}

    ui._send_message = send
    try:
        with ui.delivery.event_context():
            ui.send_message(1, "slow")
            assert started.wait(2)
            ui.send_message(2, "other")
        assert other_delivered.wait(2)
    finally:
        release.set()
        ui.close_sessions()


def test_failed_delivery_does_not_prevent_later_updates():
    delivered = []
    ui = TelegramBotApi("test")

    def send(chat_id, text, *args):
        if text == "first":
            raise RuntimeError("failed")
        delivered.append(text)
        return {"message_id": 42}

    ui._send_message = send
    try:
        with ui.delivery.event_context():
            ui.send_message(123, "first")
            ui.send_message(123, "second")
        ui.delivery.close()
        assert delivered == ["second"]
    finally:
        ui.close_sessions()


def test_pending_power_card_uses_returned_id_for_later_update(monkeypatch):
    started = threading.Event()
    release = threading.Event()
    calls = []
    ui = TelegramBotApi("test")

    def send(chat_id, text, markup, message_id, business_id):
        calls.append(message_id)
        if len(calls) == 1:
            started.set()
            assert release.wait(3)
        return {"message_id": 55}

    ui._send_message = send
    mqtt = MagicMock(system_status="online", system_session="locked")
    monkeypatch.setattr(PowerFlowManager, "load_state", lambda self: None)
    monkeypatch.setattr(PowerFlowManager, "save_state", lambda self: None)
    flow = PowerFlowManager(ui, mqtt)
    flow.flow_id = "active-flow"
    flow.stage = PowerFlowStage.UNLOCKING
    flow.chat_id = 123
    try:
        with ui.delivery.event_context():
            flow.update_launch_card(force=True)
            assert started.wait(2)
            flow.on_unlock_success(123)
        release.set()
        ui.delivery.close()
        assert calls == [None, 55]
        assert flow.message_id == 55
    finally:
        release.set()
        ui.close_sessions()


@pytest.mark.parametrize("mode", ["workspace", "game"])
def test_autostart_receives_pending_card_id_without_blocking_mqtt(monkeypatch, mode):
    started = threading.Event()
    release = threading.Event()
    ui = TelegramBotApi("test")

    def send(*args):
        started.set()
        assert release.wait(3)
        return {"message_id": 55}

    ui._send_message = send
    monkeypatch.setattr(PowerFlowManager, "load_state", lambda self: None)
    monkeypatch.setattr(PowerFlowManager, "save_state", lambda self: None)
    flow = PowerFlowManager(ui, MagicMock(system_status="online", system_session="locked"))
    flow.flow_id = "active-flow"
    flow.stage = PowerFlowStage.UNLOCKING
    flow.chat_id = 123
    if mode == "workspace":
        flow.auto_launch_workspace = True
        callback = flow.on_workspace_start_cb = MagicMock()
    else:
        flow.auto_launch_game = True
        flow.target_game = "gta5"
        callback = flow.on_game_start_cb = MagicMock()
    try:
        with ui.delivery.event_context():
            flow.update_launch_card(force=True)
            assert started.wait(2)
            flow.on_unlock_success(123)
            callback.assert_not_called()
        release.set()
        ui.delivery.close()
        expected = {"card_message_id": 55, "vpn": "incy", "workspace_id": flow.active_workspace_id}
        if mode == "game":
            expected["game"] = "gta5"
        callback.assert_called_once_with(123, **expected)
    finally:
        release.set()
        ui.close_sessions()


def test_slow_unlock_failure_message_does_not_block_next_ack(monkeypatch):
    started = threading.Event()
    release = threading.Event()
    next_ack = threading.Event()
    ui = TelegramBotApi("test")
    ui._send_message = MagicMock(side_effect=lambda *args: (started.set(), release.wait(3)))
    mqtt = MqttGateway("offline", "offline")
    monkeypatch.setattr(PowerFlowManager, "load_state", lambda self: None)
    monkeypatch.setattr(PowerFlowManager, "save_state", lambda self: None)
    flow = PowerFlowManager(ui, mqtt)
    flow.stage = PowerFlowStage.UNLOCKING
    flow.chat_id = 123
    flow.message_id = 55
    flow.pending_unlock_command_id = "first"
    flow.unlock_attempts = 1
    physical_btn = MagicMock()
    physical_btn.handle_ack.side_effect = lambda data, *args: next_ack.set() if data["id"] == "second" else None
    app = PcControlBotApp.create_for_tests(
        ui=ui,
        allowed_user_id=123,
        mqtt=mqtt,
        power_flow=flow,
        physical_btn=physical_btn,
    )
    app.save_state = MagicMock()
    mqtt.on_event_callback = app.mqtt_dispatcher.on_mqtt_event_with_delivery
    mqtt._dispatch_thread.start()
    try:
        mqtt._emit("ack", {"id": "first", "result": "failed", "data": {}})
        assert started.wait(2)
        mqtt._emit("ack", {"id": "second", "result": "executed", "data": {}})
        assert next_ack.wait(2)
    finally:
        release.set()
        mqtt.stop(timeout=3)
        ui.close_sessions()


def test_telegram_ui_omits_reply_markup_when_none_on_edit():
    api = TelegramBotApi("123:SECRET_TOKEN")
    with patch.object(api, "call_raw", return_value={"ok": True, "result": {}}) as call_mock:
        api.send_message(100, "hello", reply_markup=None, message_id=55)
    method, payload = call_mock.call_args[0]
    assert method == "editMessageText"
    assert "reply_markup" not in payload
    api.close_sessions()

def test_telegram_ui_prunes_dead_thread_sessions_and_masks_tokens():
    api = TelegramBotApi("98765:TOKEN_TO_MASK")

    def worker():
        _ = api.session

    t = threading.Thread(target=worker)
    t.start()
    t.join()

    # Main thread session access triggers dead-thread session pruning
    _ = api.session
    with api._sessions_lock:
        assert len(api._thread_sessions) == 1
        assert len(api._sessions) == 1
        assert api._thread_sessions[0][0]() is threading.current_thread()

    err_exc = requests.exceptions.ConnectionError("https://api.telegram.org/bot98765:TOKEN_TO_MASK/sendPhoto failed")
    with patch.object(api.session, "post", side_effect=err_exc):
        res = api.send_photo(100, b"img", caption="pic")
    assert res is None

    ok_resp = MagicMock(status_code=400)
    ok_resp.json.return_value = {"ok": False, "description": "Bad Request: message is not modified"}
    with patch.object(api.session, "post", return_value=ok_resp):
        assert api.edit_message_media(100, 10, b"img", caption="pic") == {"message_id": 10, "not_modified": True}

    api.close_sessions()

def test_telegram_ui_answer_callback_truncates_long_toast():
    """Verify TelegramBotApi.answer_callback truncates toast text exceeding 200 characters."""
    from vds_bot.telegram_client import TelegramBotApi

    bot_api = TelegramBotApi("fake_token")
    bot_api.call = MagicMock()

    long_toast = "A" * 250
    bot_api.answer_callback("cb123", text=long_toast)

    bot_api.call.assert_called_once()
    payload = bot_api.call.call_args[0][1]
    assert len(payload["text"]) <= 200
    assert payload["text"].endswith("...")


def test_telegram_delivery_reentrant_run_outside_event_context_does_not_deadlock():
    from vds_bot.telegram_delivery import TelegramDelivery

    delivery = TelegramDelivery(workers=2)
    try:
        res = delivery.run(123, lambda: delivery.run(123, lambda: "nested-ok"))
        assert res == "nested-ok"
    finally:
        delivery.close(timeout=2.0)


def test_telegram_ui_call_raw_rejects_non_dict_json():
    api = TelegramBotApi("123:TOKEN")
    try:
        bad_resp = MagicMock(status_code=200)
        bad_resp.json.return_value = ["unexpected-list"]
        with patch.object(api.session, "post", return_value=bad_resp):
            assert api.call("getMe") is None
            res = api.call_raw("getMe")
            assert res["ok"] is False
    finally:
        api.close_sessions()


def test_get_delivery_rejects_magicmock_and_bot_api_composes_templates():
    from vds_bot.telegram_delivery import get_delivery
    from vds_bot.ui_templates import UiTemplatesMixin

    assert get_delivery(MagicMock()) is None

    api = TelegramBotApi("123:TOKEN")
    try:
        assert isinstance(get_delivery(api), TelegramDelivery)
        assert not isinstance(api, UiTemplatesMixin)
        assert isinstance(api.templates, UiTemplatesMixin)
        assert isinstance(api.templates.main_menu_markup(), dict)
        assert not hasattr(api, "main_menu_markup")
    finally:
        api.close_sessions()


def test_player_card_replacement_with_real_delivery_does_not_deadlock():
    """Verify render_and_send_player inside TelegramDelivery worker does not deadlock with send_player_card."""
    from vds_bot.bot import PcControlBotApp

    ui = TelegramBotApi("123:TOKEN")
    ui.send_photo = MagicMock(return_value={"message_id": 201})
    ui.send_message = MagicMock(return_value={"message_id": 202})
    ui.delete_message = MagicMock(return_value=True)
    ui.templates.player_card_markup = MagicMock(return_value={"inline_keyboard": []})
    ui.templates.player_card_caption = MagicMock(return_value="cap")
    ui.templates.player_card_text = MagicMock(return_value="txt")

    from vds_bot.bot_state import PlayerCardState

    app = PcControlBotApp.create_for_tests(
        ui=ui,
        mqtt=MagicMock(),
        allowed_user_id=123,
        player_state=PlayerCardState(message_id=200, chat_id=123, is_photo=False),
    )
    app.save_state = MagicMock()

    finished = threading.Event()
    errors = []

    def worker():
        try:
            app.player.render_and_send_player(
                123,
                200,
                {"active": True, "title": "Track", "artist": "Artist", "cover_url": "https://img/1.jpg"},
            )
            app.player.send_player_card(123, {"active": True, "title": "Track 2", "cover_url": "https://img/2.jpg"})
        except Exception as exc:
            errors.append(exc)
        finally:
            finished.set()

    try:
        t1 = threading.Thread(target=worker)
        t2 = threading.Thread(target=lambda: app.player.send_player_card(123, {"active": True, "title": "Direct"}))
        t1.start()
        t2.start()
        assert finished.wait(timeout=3.0)
        t2.join(timeout=3.0)
        assert not t1.is_alive() and not t2.is_alive()
        assert errors == []
    finally:
        ui.close_sessions()


def test_telegram_ui_business_delete_uses_delete_business_messages():
    """Verify deleting a business chat message uses Telegram deleteBusinessMessages API method."""
    ui = TelegramBotApi("123:TOKEN")
    calls = []
    ui.call = lambda method, payload=None, timeout=25: calls.append((method, payload)) or True
    try:
        ui._delete_message(999, 55, business_connection_id="bc-xyz")
        assert calls == [(
            "deleteBusinessMessages",
            {"business_connection_id": "bc-xyz", "message_ids": [55]},
        )]
    finally:
        ui.close_sessions()


def test_telegram_ui_media_document_caption_and_error_paths():
    """Verify multipart, photo, document, caption edit, media edit, delete, and callback truncation."""
    ui = TelegramBotApi("123:SECRET_TOKEN")
    try:
        # Empty delete arguments short-circuit
        assert ui._delete_message(0, 10) is None
        assert ui._delete_message(10, 0) is None

        # Regular delete calls deleteMessage
        calls = []
        ui.call = lambda method, payload=None, timeout=25: calls.append((method, payload)) or {"ok": True}
        ui._delete_message(123, 55)
        assert calls[-1] == ("deleteMessage", {"chat_id": 123, "message_id": 55})

        # _post_multipart: invalid JSON response
        bad_json_resp = MagicMock(status_code=502)
        bad_json_resp.json.side_effect = ValueError("not json")
        ui._session_override = MagicMock()
        ui._session_override.post.return_value = bad_json_resp
        assert ui._post_multipart("sendPhoto", {"chat_id": 1}) is None

        # _post_multipart: network exception
        ui._session_override.post.side_effect = requests.RequestException("boom 123:SECRET_TOKEN")
        assert ui._post_multipart("sendPhoto", {"chat_id": 1}, warn_on_error=True) is None

        # _post_multipart: message is not modified -> success dict
        not_mod_resp = MagicMock(status_code=400)
        not_mod_resp.json.return_value = {"ok": False, "description": "Bad Request: message is not modified"}
        ui._session_override.post.side_effect = None
        ui._session_override.post.return_value = not_mod_resp
        assert ui._post_multipart("editMessageMedia", {"chat_id": 1}, message_id=77) == {
            "message_id": 77,
            "not_modified": True,
        }

        # _post_multipart: ok response
        ok_resp = MagicMock(status_code=200)
        ok_resp.json.return_value = {"ok": True, "result": {"message_id": 88}}
        ui._session_override.post.return_value = ok_resp
        assert ui._send_photo(
            1, "https://example.com/a.jpg", caption="cap",
            reply_markup={"inline_keyboard": []}, business_connection_id="bc1",
        ) == {"message_id": 88}
        assert ui._send_photo(1, b"pngbytes", filename="cover.png") == {"message_id": 88}
        assert ui._send_document(
            1, "hello", filename="log.txt", caption="out",
            reply_markup={"inline_keyboard": []}, business_connection_id="bc1",
        ) == {"message_id": 88}
        assert ui._edit_message_media(
            1, 88, "https://example.com/b.jpg", caption="cap2",
            reply_markup={"inline_keyboard": []}, business_connection_id="bc1",
        ) == {"message_id": 88}
        assert ui._edit_message_media(1, 88, b"img", filename="c.png") == {"message_id": 88}

        # _edit_message_caption: ok, not modified, error
        ui.call_raw = lambda *_a, **_kw: {"ok": True, "result": {"message_id": 88}}
        assert ui._edit_message_caption(1, 88, "new", reply_markup={"inline_keyboard": []}, business_connection_id="bc1") == {"message_id": 88}
        ui.call_raw = lambda *_a, **_kw: {"ok": False, "description": "message is not modified"}
        assert ui._edit_message_caption(1, 88, "new") == {"message_id": 88, "not_modified": True}
        ui.call_raw = lambda *_a, **_kw: {"ok": False, "description": "forbidden 123:SECRET_TOKEN"}
        assert ui._edit_message_caption(1, 88, "new") is None

        # answer_callback: empty id ignored, long text truncated to 200 chars
        cb_calls = []
        ui.call = lambda method, payload=None, timeout=25: cb_calls.append((method, payload))
        ui.answer_callback("", text="ignored")
        assert cb_calls == []
        ui.answer_callback("cb-1", text="x" * 250, alert=True)
        assert cb_calls[0][0] == "answerCallbackQuery"
        assert len(cb_calls[0][1]["text"]) == 200
        assert cb_calls[0][1]["show_alert"] is True
    finally:
        ui.close_sessions()


def test_call_raw_retries_429_and_idempotent_5xx_only():
    ui = TelegramBotApi("123:TOKEN")
    try:
        r429 = MagicMock(status_code=429, headers={"Retry-After": "0.1"})
        r429.json.return_value = {"ok": False, "error_code": 429, "parameters": {"retry_after": 0.1}}
        r_ok = MagicMock(status_code=200, headers={})
        r_ok.json.return_value = {"ok": True, "result": {"message_id": 99}}

        ui._session_override = MagicMock()
        ui._session_override.post.side_effect = [r429, r_ok]
        with patch("vds_bot.telegram_client.time.sleep") as mock_sleep:
            res = ui.call_raw("sendMessage", {"chat_id": 1, "text": "hi"})
        assert res["ok"] is True
        assert ui._session_override.post.call_count == 2
        mock_sleep.assert_called_once()

        # Idempotent edit retries 503
        r503 = MagicMock(status_code=503, headers={})
        r503.json.return_value = {"ok": False, "description": "Bad Gateway"}
        ui._session_override.post.side_effect = [r503, r_ok]
        with patch("vds_bot.telegram_client.time.sleep"):
            res_edit = ui.call_raw("editMessageText", {"chat_id": 1, "message_id": 1, "text": "x"})
        assert res_edit["ok"] is True
        assert ui._session_override.post.call_count == 4

        # Non-idempotent sendMessage does NOT retry 503
        ui._session_override.post.side_effect = [r503, r_ok]
        with patch("vds_bot.telegram_client.time.sleep"):
            res_send = ui.call_raw("sendMessage", {"chat_id": 1, "text": "x"})
        assert res_send["ok"] is False
        assert ui._session_override.post.call_count == 5

        # Excessively long retry_after (>5s) returns immediately without blocking worker
        r429_long = MagicMock(status_code=429, headers={})
        r429_long.json.return_value = {"ok": False, "error_code": 429, "parameters": {"retry_after": 60}}
        ui._session_override.post.side_effect = [r429_long]
        with patch("vds_bot.telegram_client.time.sleep") as mock_sleep:
            res_long = ui.call_raw("sendMessage", {"chat_id": 1, "text": "x"})
        assert res_long["ok"] is False
        mock_sleep.assert_not_called()
    finally:
        ui.close_sessions()
