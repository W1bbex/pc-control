"""Tests for clean tg-bot-ui Antigravity cards, router, and in-place ACK handlers."""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from vds_bot.antigravity_ui import (
    antigravity_account_markup,
    antigravity_account_text,
    antigravity_card_markup,
    antigravity_card_text,
    antigravity_settings_markup,
    antigravity_settings_text,
)
from vds_bot.bot import PcControlBotApp
from vds_bot.routers.antigravity_router import (
    route_antigravity_callback,
    route_antigravity_command,
)

RAW_EMOJI_RE = re.compile(r"[\U0001f000-\U0001faff\u2600-\u27bf\u2300-\u23ff\u2b50]")


def _strip_tg_emoji(html_text: str) -> str:
    return re.sub(r"<tg-emoji\b[^>]*>.*?</tg-emoji>", "", html_text, flags=re.DOTALL)


def _sample_overview(default_target: str = "ask", email_display: str = "full") -> dict:
    return {
        "schema_version": 2,
        "is_running": True,
        "syncing": False,
        "last_sync_at": 1_800_000_000,
        "last_warmup_event": "",
        "detected": {
            "credential_store": "alice@gmail.com",
            "ide": "alice@gmail.com",
            "agy": "bob@gmail.com",
        },
        "settings": {
            "auto_refresh": True,
            "refresh_interval_min": 5,
            "refresh_on_startup": True,
            "auto_warmup": False,
            "warmup_scope": "both",
            "skip_restricted": True,
            "email_display": email_display,
            "default_target": default_target,
            "auto_close_clients": False,
            "show_3p_quotas": False,
            "exact_percent": True,
        },
        "accounts": [
            {
                "id": "acc-1",
                "email": "alice@gmail.com",
                "name": "Alice",
                "tier": "pro-trial",
                "restricted": False,
                "active_clients": ["2.0", "IDE"],
                "is_active": True,
                "g5h": {"pct": 93, "pct_exact": 93.67, "timer": "1h13m", "timer_state": "running", "ready": False},
                "gwk": {"pct": 25, "pct_exact": 25.06, "timer": "3d12h", "timer_state": "running", "ready": False},
            },
            {
                "id": "acc-2",
                "email": "bob@gmail.com",
                "name": "Bob",
                "tier": "pro",
                "restricted": False,
                "active_clients": ["CLI"],
                "is_active": False,
                "g5h": {"pct": 100, "pct_exact": 100.0, "timer": "idle", "timer_state": "idle", "ready": True},
                "gwk": {"pct": 99, "pct_exact": 99.97, "timer": "3d13h", "timer_state": "running", "ready": False},
            },
        ],
        "active": {"id": "acc-1", "email": "alice@gmail.com", "name": "Alice"},
    }


def test_tg_bot_ui_compliance_zero_raw_emojis_in_text_or_buttons():
    ov = _sample_overview()
    texts = [
        antigravity_card_text(ov, notice="Переключен Все клиенты -> alice@gmail.com"),
        antigravity_account_text(ov, "acc-2"),
        antigravity_settings_text(ov),
    ]
    for txt in texts:
        # Every <tg-emoji> tag MUST contain a valid Unicode emoji inside (Telegram rejects •/▸ with ENTITY_TEXT_INVALID)
        for inner in re.findall(r"<tg-emoji\b[^>]*>(.*?)</tg-emoji>", txt, flags=re.DOTALL):
            assert RAW_EMOJI_RE.search(inner), f"Invalid non-emoji fallback inside <tg-emoji>: {inner!r}"
        stripped = _strip_tg_emoji(txt)
        assert not RAW_EMOJI_RE.search(stripped), f"Raw standalone emoji found outside <tg-emoji>: {stripped!r}"

    markups = [
        antigravity_card_markup(ov),
        antigravity_account_markup(ov, "acc-2"),
        antigravity_settings_markup(ov),
    ]
    for kb in markups:
        for row in kb["inline_keyboard"]:
            for btn in row:
                assert not RAW_EMOJI_RE.search(btn["text"]), f"Raw emoji in button label: {btn['text']!r}"

    # Verify router source contains zero raw emoji literals (exempt fallback table lives only in antigravity_ui)
    root = Path(__file__).resolve().parents[1]
    src = (root / "vds_bot/routers/antigravity_router.py").read_text(encoding="utf-8")
    assert not RAW_EMOJI_RE.search(src), "Raw emoji literal found in antigravity_router.py"


def test_overview_idle_masking_and_account_detail_flow():
    ov_masked = _sample_overview(default_target="ask", email_display="masked")
    txt = antigravity_card_text(ov_masked)
    assert "al***ce@gmail.com" in txt
    assert "alice@gmail.com" not in txt
    assert "100% Idle" in txt

    kb = antigravity_card_markup(ov_masked)["inline_keyboard"]
    assert any(b.get("callback_data") == "ag_account:acc-2" for r in kb for b in r)
    assert any(b.get("callback_data") == "ag_refresh_live" for r in kb for b in r)
    assert any(b.get("callback_data") == "ag_warmup" for r in kb for b in r)
    assert any(b.get("callback_data") == "ag_settings" for r in kb for b in r)

    detail_kb = antigravity_account_markup(ov_masked, "acc-2")["inline_keyboard"]
    detail_cbs = {b.get("callback_data") for r in detail_kb for b in r}
    assert {"ag_switch:all:acc-2", "ag_switch:classic:acc-2", "ag_switch:ide:acc-2", "ag_switch:agy:acc-2", "ag_ping:acc-2", "ag_back_list"} <= detail_cbs

    # One-tap callback when default_target != 'ask'
    ov_direct = _sample_overview(default_target="all")
    kb_direct = antigravity_card_markup(ov_direct)["inline_keyboard"]
    assert any(b.get("callback_data") == "ag_switch:default:acc-2" for r in kb_direct for b in r)


def test_router_and_mqtt_dispatcher_in_place_updates():
    ui = MagicMock()
    mqtt = MagicMock()
    mqtt.desktop_status = "online"
    mqtt.publish_desktop_action.return_value = "desk-1"

    app = PcControlBotApp.create_for_tests(
        ui=ui,
        mqtt=mqtt,
        power_flow=MagicMock(),
        physical_btn=SimpleNamespace(handle_ack=MagicMock()),
        allowed_user_id=123,
    )
    app.latest_antigravity_data = _sample_overview()

    # Tapping account opens detail card immediately without MQTT roundtrip
    assert route_antigravity_callback(app, "ag_account:acc-2", 123, 777, "cb1") is True
    mqtt.publish_desktop_action.assert_not_called()
    ui.send_message.assert_called_once()
    assert ui.send_message.call_args.kwargs["message_id"] == 777

    # Tapping settings toggles sends MQTT command
    ui.reset_mock()
    assert route_antigravity_callback(app, "ag_cfg:auto_warmup", 123, 777, "cb2") is True
    mqtt.publish_desktop_action.assert_called_once()
    assert mqtt.publish_desktop_action.call_args.args[0] == "antigravity_settings"

    # In-place switch ACK edits message instead of spamming a new message
    ui.reset_mock()
    mqtt.reset_mock()
    mqtt.publish_desktop_action.return_value = "desk-switch-1"
    assert route_antigravity_callback(app, "ag_switch:all:acc-2", 123, 777, "cb3") is True
    sent_cmd_id = mqtt.publish_desktop_action.call_args.kwargs["command_id"]
    app.mqtt_dispatcher.on_mqtt_event(
        "ack",
        {
            "id": sent_cmd_id,
            "result": "executed",
            "data": {
                "success": True,
                "email": "bob@gmail.com",
                "name": "Bob",
                "target": "all",
                "target_label": "All clients",
                "restarted_ide": False,
                "overview": _sample_overview(),
            },
        },
    )
    ui.send_message.assert_called_once()
    assert ui.send_message.call_args.kwargs["message_id"] == 777

    # Hot-swap ACK displays "Hot-swap ... (без рестарта)" in place
    ui.reset_mock()
    mqtt.reset_mock()
    mqtt.publish_desktop_action.return_value = "desk-switch-2"
    assert route_antigravity_callback(app, "ag_switch:classic:acc-2", 123, 777, "cb3b") is True
    sent_hot_id = mqtt.publish_desktop_action.call_args.kwargs["command_id"]
    app.mqtt_dispatcher.on_mqtt_event(
        "ack",
        {
            "id": sent_hot_id,
            "result": "executed",
            "data": {
                "success": True,
                "email": "bob@gmail.com",
                "name": "Bob",
                "target": "classic",
                "target_label": "Antigravity 2.0",
                "restarted_ide": False,
                "hot_swapped": True,
                "overview": _sample_overview(),
            },
        },
    )
    ui.send_message.assert_called_once()
    assert ui.send_message.call_args.kwargs["message_id"] == 777
    assert ui.antigravity_card_text.call_args.kwargs["notice"] == (
        "Hot-swap Antigravity 2.0 -> bob@gmail.com (без рестарта)"
    )

    # Commands /ag live & /ag warmup dispatch correctly
    mqtt.reset_mock()
    mqtt.publish_desktop_action.return_value = "desk-cmd"
    assert route_antigravity_command(app, 123, "/ag live") is True
    assert mqtt.publish_desktop_action.call_args.args == ("antigravity_list", {"live": True})
    assert route_antigravity_command(app, 123, "/ag warmup") is True
    assert mqtt.publish_desktop_action.call_args.args == ("antigravity_warmup", {})
