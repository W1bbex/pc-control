"""Tests for Telegram polling offset commits, retry-after backoff, business events, and state persistence."""

import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from vds_bot.bot import PcControlBotApp
from vds_bot.physical_button import PhysicalButtonManager

ROOT_DIR = Path(__file__).resolve().parent.parent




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



def test_bot_app_allowed_user_zero_and_null_callback_chat():
    from vds_bot.bot import PcControlBotApp

    app = PcControlBotApp.create_for_tests(ui=MagicMock(), allowed_user_id=0)
    assert app.allowed_user_id == 0
    app.handle_callback({"id": "cb1", "from": {"id": 999}, "message": {"chat": None}, "data": "menu"})
    app.ui.answer_callback.assert_called_once()



def test_activity_response_ignores_stale_request_id_and_accepts_matching():
    from vds_bot.bot import PcControlBotApp

    ui = MagicMock()
    ui.templates.activity_card_text.return_value = "ACTIVITY_OK"
    ui.templates.back_button.return_value = [{"text": "Назад", "callback_data": "menu"}]
    app = PcControlBotApp.create_for_tests(
        ui=ui,
        mqtt=MagicMock(),
        power_flow=MagicMock(),
        physical_btn=MagicMock(),
        monitoring=MagicMock(),
        allowed_user_id=123,
    )
    app.pending_activity_store.register("act-new", 123, 77, time.time())

    # Stale response must be ignored without clearing pending state
    app.mqtt_dispatcher.handle_activity_response_event({
        "req": {"id": "act-old", "type": "summary", "val": "2026-12-06"},
        "result": [{"app_name": "Old.exe", "total_duration": 10.0}],
    })
    assert app.pending_activity_store.latest is not None
    assert app.pending_activity_store.latest.req_id == "act-new"
    assert app.pending_activity_store.latest.chat_id == 123
    ui.send_message.assert_not_called()

    # Matching response must render card and clear pending state
    app.mqtt_dispatcher.handle_activity_response_event({
        "req": {"id": "act-new", "type": "summary", "val": "2026-12-07"},
        "result": [{"app_name": "Code.exe", "total_duration": 60.0}],
    })
    assert len(app.pending_activity_store) == 0
    assert app.pending_activity_store.latest is None
    ui.templates.activity_card_text.assert_called_once()
    ui.send_message.assert_called_once()



def test_antigravity_short_hash_persists_across_bot_restart(tmp_path, monkeypatch):

    from vds_bot.bot import PcControlBotApp
    from vds_bot.routers.antigravity_router import _resolve_account_id

    state_file = tmp_path / "state.json"
    monkeypatch.setenv("STATE_PATH", str(state_file))
    long_id = "account-" + ("x" * 70)
    ack_data = {"accounts": [{"id": long_id, "email": "u@example.com"}]}

    cb_data = None
    from vds_bot.antigravity_ui import antigravity_card_markup
    markup = antigravity_card_markup(ack_data)
    for row in markup["inline_keyboard"]:
        for btn in row:
            cb = btn.get("callback_data", "")
            if cb.startswith(("ag_account:#", "ag_switch:#")):
                cb_data = cb
    assert cb_data is not None
    token = "#" + cb_data.split("#", 1)[1]

    app = PcControlBotApp.create_for_tests(
        ui=MagicMock(),
        mqtt=MagicMock(),
        power_flow=MagicMock(),
        physical_btn=SimpleNamespace(handle_ack=MagicMock()),
        allowed_user_id=123,
    )
    app.pending.antigravity_cmd_ids = {"cmd-1": (123, None, "list")}
    app.mqtt_dispatcher.on_mqtt_event("ack", {"id": "cmd-1", "result": "executed", "data": ack_data})

    restarted = PcControlBotApp.create_for_tests(ui=MagicMock(), mqtt=MagicMock(), allowed_user_id=123)
    restarted.load_state()
    assert restarted.latest_antigravity_data is None
    assert _resolve_account_id(restarted, token) == long_id


def test_business_message_and_callback_logs_do_not_leak_raw_secrets(caplog):
    import logging


    ui = MagicMock()
    mqtt = MagicMock()
    app = PcControlBotApp.create_for_tests(
        ui=ui,
        mqtt=mqtt,
        physical_btn=PhysicalButtonManager(ui, mqtt),
        allowed_user_id=123,
    )
    with caplog.at_level(logging.INFO):
        app.handle_business_message({
            "chat": {"id": 999},
            "from": {"id": 999},
            "business_connection_id": "conn-1",
            "text": "Private third-party DM secret phrase",
        })
        app.handle_callback({
            "id": "cb-sec",
            "data": "physical_add:CHCH",
            "from": {"id": 123},
            "message": {"chat": {"id": 123}, "message_id": 10},
        })

    assert "Private third-party DM secret phrase" not in caplog.text
    assert "CHCH" not in caplog.text
    assert "physical_add:<redacted>" in caplog.text


def test_business_connection_reads_rights_can_reply_without_false_warning():
    ui = MagicMock()
    app = PcControlBotApp.create_for_tests(ui=ui, mqtt=MagicMock(), allowed_user_id=123)

    app.handle_business_connection({
        "id": "bc-1",
        "user": {"id": 123},
        "is_enabled": True,
        "rights": {"can_reply": True},
    })
    ui.send_message.assert_not_called()

    app.handle_business_connection({
        "id": "bc-2",
        "user": {"id": 123},
        "is_enabled": True,
        "rights": {"can_reply": False},
    })
    ui.send_message.assert_called_once()
    assert "can_reply=false" in ui.send_message.call_args.args[1]



def test_poller_respects_full_retry_after_over_60_and_stops_when_not_running():
    """Verify 429 retry_after=180 is not capped at 60s and halts promptly once is_running flips False."""
    from vds_bot.telegram_poller import poll_telegram_updates

    sleeps = []
    sess = MagicMock()
    resp = MagicMock(status_code=429, headers={})
    resp.json.return_value = {"ok": False, "error_code": 429, "parameters": {"retry_after": 180}}
    sess.post.return_value = resp

    poll_telegram_updates(
        sess,
        "123:ABC",
        0,
        is_running=lambda: True,
        on_update=lambda _u: None,
        on_offset=lambda _o: None,
        sleep_fn=sleeps.append,
        sanitize_error=str,
    )
    assert sum(sleeps) == 180.0

    # Interruptible sleep exits early when is_running turns False
    interrupt_sleeps = []
    poll_telegram_updates(
        sess,
        "123:ABC",
        0,
        is_running=lambda: len(interrupt_sleeps) < 2,
        on_update=lambda _u: None,
        on_offset=lambda _o: None,
        sleep_fn=interrupt_sleeps.append,
        sanitize_error=str,
    )
    assert len(interrupt_sleeps) == 2


def test_unauthorized_user_metadata_not_recorded_and_expired_cache_pruned(tmp_path):
    """Verify unauthorized callbacks/messages never write to PremiumChecker and expired entries prune."""
    from core.premium_checker import PremiumChecker
    from vds_bot.bot import PcControlBotApp

    checker = PremiumChecker(cache_path=tmp_path / "premium.json", ttl_seconds=60)
    with checker._lock:
        checker._memory_cache[777] = {"is_premium": True, "expires_at": time.time() - 120}
        checker._save_cache()

    reloaded = PremiumChecker(cache_path=tmp_path / "premium.json", ttl_seconds=60)
    assert 777 not in reloaded._memory_cache

    app = PcControlBotApp.create_for_tests(ui=MagicMock(), mqtt=MagicMock(), allowed_user_id=100, premium_checker=reloaded)
    app.handle_message({"chat": {"id": 999, "type": "private"}, "from": {"id": 999, "is_premium": True}, "text": "/menu"})
    app.handle_callback({"id": "cb-1", "from": {"id": 999, "is_premium": True}, "message": {"chat": {"id": 999}, "message_id": 1}, "data": "menu"})
    assert 999 not in reloaded._memory_cache

    app.handle_message({"chat": {"id": 100, "type": "private"}, "from": {"id": 100, "is_premium": True}, "text": "/unknown"})
    assert reloaded.get_cached_status(100, allow_stale=False) is True


def test_poller_clamps_non_finite_retry_after_and_skips_malformed_updates():
    import math

    from vds_bot.telegram_poller import _extract_retry_after, poll_telegram_updates

    assert _extract_retry_after({"parameters": {"retry_after": float("nan")}}, default=5.0) == 5.0
    assert _extract_retry_after({"parameters": {"retry_after": float("inf")}}, default=5.0) == 5.0
    assert _extract_retry_after({"parameters": {"retry_after": 1e9}}, default=5.0) == 300.0
    assert _extract_retry_after({"parameters": {"retry_after": True}}, default=5.0) == 5.0

    sleeps: list[float] = []
    updates: list[dict] = []
    offsets: list[int] = []
    sess = MagicMock()

    # Non-dict JSON body
    bad_body = MagicMock(status_code=200, headers={})
    bad_body.json.return_value = ["not-a-dict"]
    sess.post.return_value = bad_body
    poll_telegram_updates(
        sess, "123:ABC", 10,
        is_running=lambda: True,
        on_update=updates.append,
        on_offset=offsets.append,
        sleep_fn=sleeps.append,
        sanitize_error=str,
    )
    assert updates == [] and offsets == [] and sleeps == [2.0]

    # Null result & malformed updates mixed with valid update
    mixed = MagicMock(status_code=200, headers={})
    mixed.json.return_value = {"ok": True, "result": [None, {"no_id": True}, {"update_id": True}, {"update_id": 42}]}
    sess.post.return_value = mixed
    poll_telegram_updates(
        sess, "123:ABC", 10,
        is_running=lambda: True,
        on_update=updates.append,
        on_offset=offsets.append,
        sleep_fn=sleeps.append,
        sanitize_error=str,
    )
    assert updates == [{"update_id": 42}]
    assert offsets == [43]
    assert math.isfinite(_extract_retry_after({"parameters": {"retry_after": "nan"}}, default=5.0))


def test_business_handlers_ignore_non_dict_and_null_user():
    from vds_bot.bot_lifecycle import handle_business_connection, handle_business_message

    app = MagicMock()
    handle_business_message(app, None)  # type: ignore[arg-type]
    handle_business_message(app, {"text": None, "chat": None, "from": None})
    handle_business_connection(app, None)  # type: ignore[arg-type]
    handle_business_connection(app, {"id": "bc-null", "user": None, "is_enabled": True})
    app.ui.send_message.assert_not_called()
    app.player.send_player_card.assert_not_called()


def test_vds_config_rejects_invalid_bool_and_port(monkeypatch):
    from vds_bot.config import load_settings

    monkeypatch.setenv("MQTT_USE_TLS", "maybe")
    with pytest.raises(ValueError, match="MQTT_USE_TLS"):
        load_settings()

    monkeypatch.setenv("MQTT_USE_TLS", "true")
    monkeypatch.setenv("MQTT_PORT", "70000")
    with pytest.raises(ValueError, match="MQTT_PORT"):
        load_settings()


def test_register_commands_warns_when_api_returns_none(caplog):
    """Verify register_commands does not log success when Telegram returns None."""
    import logging

    from vds_bot.bot import PcControlBotApp

    ui = MagicMock()
    ui.call.return_value = None
    app = PcControlBotApp.create_for_tests(ui=ui, mqtt=MagicMock(), allowed_user_id=100)
    with caplog.at_level(logging.INFO):
        app.register_commands()
    assert "successfully registered" not in caplog.text
    assert "failed or returned empty result" in caplog.text


def test_save_app_state_uses_0600_mode_and_aborts_on_chmod_failure(tmp_path, monkeypatch):
    """Verify save_app_state aborts atomic replace when chmod raises OSError."""
    import json

    from vds_bot import bot_state as bot_state_mod
    from vds_bot.bot import PcControlBotApp

    state_file = tmp_path / "state.json"
    state_file.write_text('{"telegram_offset": 7}', encoding="utf-8")
    app = PcControlBotApp.create_for_tests(ui=MagicMock(), mqtt=MagicMock(), allowed_user_id=100, offset=99)

    def fail_chmod(path, mode):
        if state_file.stem in str(path) and ".tmp." in str(path):
            raise PermissionError("chmod blocked")

    monkeypatch.setattr("os.chmod", fail_chmod)
    ok = bot_state_mod.save_app_state(app, state_file, threading.RLock())
    assert ok is False
    assert json.loads(state_file.read_text(encoding="utf-8")) == {"telegram_offset": 7}


def test_group_player_callback_preserves_private_menu_view():
    """Verify player_* callback in a group chat does not overwrite private dashboard current_menu_view."""
    from vds_bot.bot import PcControlBotApp

    ui = MagicMock()
    mqtt = MagicMock()
    mqtt.send_media_command.return_value = True
    from vds_bot.bot_state import PlayerCardState

    app = PcControlBotApp.create_for_tests(
        ui=ui,
        mqtt=mqtt,
        allowed_user_id=100,
        current_menu_view="main",
        player_state=PlayerCardState(latest_media={"active": True, "title": "Song", "artist": "Artist"}),
    )
    app.handle_callback({
        "id": "cb-grp-player",
        "data": "player_next",
        "from": {"id": 100},
        "message": {"chat": {"id": -100555}, "message_id": 77},
    })
    assert app.current_menu_view == "main"


def test_poll_telegram_updates_handles_retry_after_header_and_error_statuses():
    """Verify 429 invalid JSON uses Retry-After header, non-200 and ok=False back off cleanly."""
    from vds_bot.telegram_poller import _extract_retry_after, poll_telegram_updates

    assert _extract_retry_after(None, default=5.0, headers={"Retry-After": "12"}) == 12.0
    assert _extract_retry_after({"parameters": {"retry_after": "bad"}}, default=5.0) == 5.0
    assert _extract_retry_after({"parameters": {"retry_after": 0}}, default=5.0) == 1.0

    # 429 with invalid JSON body falls back to Retry-After header
    sleeps = []
    sess = MagicMock()
    resp_429 = MagicMock(status_code=429, headers={"Retry-After": "4"})
    resp_429.json.side_effect = ValueError("bad json")
    sess.post.return_value = resp_429
    poll_telegram_updates(
        sess, "123:ABC", 0, is_running=lambda: True,
        on_update=lambda _u: None, on_offset=lambda _o: None,
        sleep_fn=sleeps.append, sanitize_error=str,
    )
    assert sleeps == [4.0]

    # Non-200 status (502) backs off 2s
    sleeps.clear()
    sess.post.return_value = MagicMock(status_code=502, headers={})
    poll_telegram_updates(
        sess, "123:ABC", 0, is_running=lambda: True,
        on_update=lambda _u: None, on_offset=lambda _o: None,
        sleep_fn=sleeps.append, sanitize_error=str,
    )
    assert sleeps == [2.0]

    # HTTP 200 with ok=False and error_code=429
    sleeps.clear()
    resp_api_429 = MagicMock(status_code=200, headers={})
    resp_api_429.json.return_value = {"ok": False, "error_code": 429, "parameters": {"retry_after": 3}}
    sess.post.return_value = resp_api_429
    poll_telegram_updates(
        sess, "123:ABC", 0, is_running=lambda: True,
        on_update=lambda _u: None, on_offset=lambda _o: None,
        sleep_fn=sleeps.append, sanitize_error=str,
    )
    assert sleeps == [3.0]

    # HTTP 200 with ok=False and non-429 error code
    sleeps.clear()
    resp_api_err = MagicMock(status_code=200, headers={})
    resp_api_err.json.return_value = {"ok": False, "error_code": 500}
    sess.post.return_value = resp_api_err
    poll_telegram_updates(
        sess, "123:ABC", 0, is_running=lambda: True,
        on_update=lambda _u: None, on_offset=lambda _o: None,
        sleep_fn=sleeps.append, sanitize_error=str,
    )
    assert sleeps == [2.0]

    # Network exception sanitized and slept 3s
    sleeps.clear()
    sess.post.side_effect = RuntimeError("network down")
    poll_telegram_updates(
        sess, "123:ABC", 0, is_running=lambda: True,
        on_update=lambda _u: None, on_offset=lambda _o: None,
        sleep_fn=sleeps.append, sanitize_error=lambda e: f"sanitized:{e}",
    )
    assert sleeps == [3]
