"""Domain tests for Antigravity DPAPI/AES crypto, protobuf helpers, Telegram UI, and router."""

#!/usr/bin/env python3
"""Comprehensive unit tests for Antigravity Switcher engine and Telegram UI."""

import base64
import sys
from pathlib import Path

import pytest

# Ensure project root in sys.path
BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from unittest.mock import MagicMock, patch

from core.antigravity_crypto import (
    AntigravityCrypto,
    ProtobufHelper,
)
from core.antigravity_switcher import AntigravityAccountManager
from vds_bot.routers.antigravity_router import (
    route_antigravity_callback,
    route_antigravity_command,
)
from vds_bot.telegram_ui import TelegramBotApi

# =====================================================================
# 1. Crypto Tests
# =====================================================================

def test_crypto_roundtrip():
    # 32-byte key (64 hex characters)
    test_key_hex = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
    crypto = AntigravityCrypto(master_key_hex=test_key_hex)
    assert crypto.get_master_key() == bytes.fromhex(test_key_hex)

    data = {
        "access_token": "ya29.test_token_12345",
        "refresh_token": "1//test_refresh_token_67890",
        "expiry_timestamp": 1800000000,
        "is_gcp_tos": False,
    }

    enc = crypto.encrypt_payload(data)
    assert enc.startswith("agm_enc_v1:")
    assert len(enc.split(":")) == 4  # prefix + iv + tag + ct

    dec = crypto.decrypt_payload(enc)
    assert dec == data


def test_crypto_plain_json_fallback():
    crypto = AntigravityCrypto(master_key_hex="01" * 32)
    plain = '{"key": "value"}'
    assert crypto.decrypt_payload(plain) == {"key": "value"}
    assert crypto.decrypt_payload("") is None
    assert crypto.decrypt_payload(None) is None


def test_protobuf_varint_and_len_delim():
    proto = ProtobufHelper()
    encoded = proto.encode_varint(300)
    val, pos = proto.read_varint(encoded, 0)
    assert val == 300
    assert pos == len(encoded)

    s_bytes = proto.encode_string(1, "hello")
    tag, pos = proto.read_varint(s_bytes, 0)
    assert tag >> 3 == 1
    assert tag & 7 == 2


def test_create_oauth_info_and_unified_entry():
    proto = ProtobufHelper()
    oauth_bytes = proto.create_oauth_info(
        access_token="test_at",
        refresh_token="test_rt",
        expiry_timestamp=1799999999,
        is_gcp_tos=False,
        id_token="test_id",
        email="user@gmail.com",
    )
    assert len(oauth_bytes) > 20
    assert b"test_at" in oauth_bytes
    assert b"test_rt" in oauth_bytes
    assert b"Bearer" in oauth_bytes

    unified_b64 = proto.create_unified_state_entry("oauthTokenInfoSentinelKey", oauth_bytes)
    assert isinstance(unified_b64, str)
    raw = base64.b64decode(unified_b64)
    assert b"oauthTokenInfoSentinelKey" in raw


def test_replace_unified_topic_entry():
    proto = ProtobufHelper()
    # Create entry A and entry B
    entry_a = proto.create_unified_topic_entry("keyA", b"payloadA")
    entry_b = proto.create_unified_topic_entry("keyB", b"payloadB")
    combined = entry_a + entry_b

    # Replace keyA with new payload
    replaced = proto.replace_unified_topic_entry(combined, "keyA", b"newPayloadA")
    assert b"keyA" in replaced
    assert b"keyB" in replaced
    assert base64.b64encode(b"newPayloadA") in replaced
    assert base64.b64encode(b"payloadA") not in replaced


def test_launch_ide_raises_runtime_error_when_binary_missing(tmp_path):
    from unittest.mock import patch

    with patch("core.antigravity_process.sys.platform", "win32"), \
         patch.dict("core.antigravity_process.os.environ", {"LOCALAPPDATA": str(tmp_path)}), \
         patch("core.antigravity_process.subprocess.Popen", side_effect=FileNotFoundError("Antigravity.exe")):
        with pytest.raises(RuntimeError, match="Failed to launch Antigravity IDE"):
            AntigravityAccountManager.launch_ide()


def test_telegram_ui_rendering():
    ui = TelegramBotApi("mock_token")
    mock_data = {
        "accounts": [
            {
                "id": "acc1",
                "email": "user1@gmail.com",
                "name": "User 1",
                "is_active": True,
                "min_quota": 80,
                "reset_time": "2026-10-15T03:00:00Z",
                "models_quota": {
                    "gemini-3.1-pro-high": {"percentage": 85},
                    "gemini-3.7-flash-high": {"percentage": 100},
                },
            },
            {
                "id": "acc2",
                "email": "user2@gmail.com",
                "name": "User 2",
                "is_active": False,
                "min_quota": 100,
                "reset_time": None,
                "models_quota": {},
            },
        ],
        "active": {
            "id": "acc1",
            "email": "user1@gmail.com",
            "name": "User 1",
            "is_active": True,
            "min_quota": 80,
            "reset_time": "2026-10-15T03:00:00Z",
            "models_quota": {
                "gemini-3.1-pro-high": {"percentage": 85},
                "gemini-3.7-flash-high": {"percentage": 100},
            },
        },
        "is_running": True,
    }

    text = ui.antigravity_card_text(mock_data)
    assert "Antigravity • Управление аккаунтами" in text
    assert "User 1" in text
    assert "user1@gmail.com" in text
    assert "Gemini 3.1 Pro" in text
    assert "85%" in text
    assert "User 2" in text

    markup = ui.antigravity_card_markup(mock_data)
    buttons = [btn["callback_data"] for row in markup["inline_keyboard"] for btn in row]
    assert "ag_noop" in buttons
    assert "ag_switch:acc2" in buttons
    assert "ag_switch:auto" in buttons
    assert "ag_restart" in buttons
    assert "ag_refresh" in buttons


class DummyApp:
    def __init__(self):
        self.pending_antigravity_cmd_ids = {}
        self.published_actions = []
        self.answered_callbacks = []
        self.sent_messages = []
        self.ui = self
        self.mqtt = self
        self.desktop_status = "online"

    def publish_desktop_action(self, action, args=None, command_id=None):
        self.published_actions.append((action, args))
        return command_id or f"cmd_{len(self.published_actions)}"

    def answer_callback(self, cb_id, text=None, alert=False):
        self.answered_callbacks.append((cb_id, text, alert))

    def send_message(self, chat_id, text, reply_markup=None, message_id=None):
        self.sent_messages.append((chat_id, text, reply_markup, message_id))


def test_antigravity_router_commands():
    app = DummyApp()
    assert route_antigravity_command(app, 123, "/antigravity") is True
    assert len(app.published_actions) == 1
    assert app.published_actions[0][0] == "antigravity_list"

    assert route_antigravity_command(app, 123, "/ag auto") is True
    assert len(app.published_actions) == 2
    assert app.published_actions[1][0] == "antigravity_switch"
    assert app.published_actions[1][1]["account_id"] == "auto"

    assert route_antigravity_command(app, 123, "/ag restart") is True
    assert len(app.published_actions) == 3
    assert app.published_actions[2][0] == "antigravity_restart"


def test_antigravity_router_callbacks():
    app = DummyApp()
    assert route_antigravity_callback(app, "ag_noop", 123, 456, "cb_1") is True
    assert len(app.answered_callbacks) == 1
    assert "уже активен" in app.answered_callbacks[0][1]

    assert route_antigravity_callback(app, "ag_switch:acc_test", 123, 456, "cb_2") is True
    assert len(app.published_actions) == 1
    assert app.published_actions[0][0] == "antigravity_switch"
    assert app.published_actions[0][1]["account_id"] == "acc_test"

    assert route_antigravity_callback(app, "ag_restart", 123, 456, "cb_3") is True
    assert len(app.published_actions) == 2
    assert app.published_actions[1][0] == "antigravity_restart"


def test_create_oauth_info_allows_optional_refresh_and_rejects_empty_access():
    payload = ProtobufHelper.create_oauth_info("at_only", None, 1900000000)
    assert isinstance(payload, bytes) and len(payload) > 0

    with pytest.raises(ValueError, match="access_token"):
        ProtobufHelper.create_oauth_info("", "rt", 1900000000)


def test_telegram_ui_disambiguates_duplicate_account_names_and_renders_groups():
    ui = TelegramBotApi("mock_token")
    accounts = [
        {
            "id": "a1",
            "email": "active@gmail.com",
            "name": "ActiveUser",
            "is_active": True,
            "min_quota": 43,
            "has_quota_data": True,
            "reset_time": "2026-11-16T02:33:59Z",
            "models_quota": {
                "gemini-4-hydrogen-xhigh": {"percentage": 100},
                "gemini-4-argon-high": {"percentage": 96},
            },
            "quota_groups": [
                {
                    "display_name": "Gemini Models",
                    "buckets": [
                        {"bucket_id": "gemini-weekly", "window": "weekly", "percentage": 43},
                        {"bucket_id": "gemini-5h", "window": "5h", "percentage": 100},
                    ],
                }
            ],
        },
        {
            "id": "a2",
            "email": "w1bbex69@gmail.com",
            "name": "W1bbex",
            "is_active": False,
            "min_quota": 58,
            "has_quota_data": True,
            "models_quota": {},
        },
        {
            "id": "a3",
            "email": "w1bbex52@gmail.com",
            "name": "W1bbex",
            "is_active": False,
            "min_quota": 86,
            "has_quota_data": True,
            "models_quota": {},
        },
    ]
    data = {"accounts": accounts, "active": accounts[0], "is_running": True}

    text = ui.antigravity_card_text(data)
    assert "Gemini 4 Hydrogen" in text
    assert "Gemini 4 Argon" in text
    assert "Лимиты групп" in text
    assert "W1bbex (w1bbex69)" in text
    assert "W1bbex (w1bbex52)" in text
    assert "58%" in text
    assert "86%" in text

    markup = ui.antigravity_card_markup(data)
    btn_texts = [btn["text"] for row in markup["inline_keyboard"] for btn in row]
    assert "W1bbex (w1bbex69) (58%)" in btn_texts
    assert "W1bbex (w1bbex52) (86%)" in btn_texts


def test_antigravity_crypto_master_key_fallback_to_portable(tmp_path, monkeypatch):
    """Verify AntigravityCrypto falls back to portable master_key.hex when Local State is absent."""
    fake_home = tmp_path / "home"
    portable_dir = fake_home / ".antigravity-agent"
    portable_dir.mkdir(parents=True)
    portable_key = portable_dir / "master_key.hex"
    expected_hex = "0102030405060708090a0b0c0d0e0f10" * 2
    portable_key.write_text(expected_hex, encoding="utf-8")

    monkeypatch.setattr(Path, "home", lambda: fake_home)
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata_empty"))

    crypto = AntigravityCrypto()
    key_bytes = crypto.get_master_key()
    assert key_bytes == bytes.fromhex(expected_hex)


def test_antigravity_manager_recognizes_ide_process_variant():
    """Verify is_ide_running and kill_ide handle 'Antigravity IDE.exe' process name."""
    mock_proc = MagicMock()
    mock_proc.info = {"pid": 5555, "name": "Antigravity IDE.exe"}

    with patch("psutil.process_iter", return_value=[mock_proc]):
        assert AntigravityAccountManager.is_ide_running() is True


def test_extracted_antigravity_crypto_and_protobuf_helpers():
    from core.antigravity_crypto import ProtobufHelper
    encoded = ProtobufHelper.encode_varint(300)
    val, pos = ProtobufHelper.read_varint(encoded, 0)
    assert val == 300
    assert pos == len(encoded)

    oauth_bytes = ProtobufHelper.create_oauth_info("token123", "refresh123", 1800000000)
    assert b"token123" in oauth_bytes
    assert b"Bearer" in oauth_bytes


def test_extracted_antigravity_process_helpers():
    from core.antigravity_process import is_ide_running, kill_ide
    mock_proc = MagicMock()
    mock_proc.info = {"pid": 9999, "name": "antigravity.exe"}

    with patch("core.antigravity_process.psutil.process_iter", return_value=[mock_proc]):
        assert is_ide_running() is True

    with patch("core.antigravity_process.psutil.process_iter", return_value=[mock_proc]), \
         patch("core.antigravity_process.psutil.wait_procs", return_value=([mock_proc], [])):
        kill_ide(timeout_sec=0.1)
        assert mock_proc.terminate.called


def test_antigravity_crypto_topic_entry_buffer_bounds_check():
    """Verify replace_unified_topic_entry handles malformed varint length without raising IndexError."""
    from core.antigravity_crypto import ProtobufHelper
    corrupted_entry = bytes([0x0A, 100, 0x01, 0x02])
    res = ProtobufHelper.replace_unified_topic_entry(corrupted_entry, "test_sentinel", b"payload")
    assert len(res) > 0


def test_antigravity_crypto_rejects_non_dict_and_negative_varint():
    from core.antigravity_crypto import AntigravityCrypto, ProtobufHelper

    crypto = AntigravityCrypto("11" * 32)
    assert crypto.decrypt_payload("[1, 2, 3]") is None
    assert crypto.decrypt_payload(crypto.encrypt_payload([1, 2])) is None

    with pytest.raises(ValueError):
        ProtobufHelper.encode_varint(-1)
