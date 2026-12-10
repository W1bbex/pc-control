"""Domain tests for MQTT command HMAC-SHA256 signing and fail-closed verification."""

import json
import time

import pytest

import vds_bot.bot as bot_module
from core.command_auth import (
    sign_command_payload,
    verify_command_signature,
)
from vds_bot.mqtt_gateway import (
    TOPIC_ACTIVITY_QUERY,
    TOPIC_DESKTOP_COMMAND,
    TOPIC_MEDIA_COMMAND,
    TOPIC_SYSTEM_COMMAND,
    MqttGateway,
)


def test_command_auth_sign_and_verify_fail_closed(monkeypatch):
    monkeypatch.setenv("MQTT_HMAC_SECRET", "super-secret-key-123")
    monkeypatch.delenv("MQTT_REQUIRE_HMAC", raising=False)

    unsigned = {"id": "cmd-1", "action": "unlock", "expires": 1800000000, "args": {"z": 1, "a": 2}}
    signed = sign_command_payload(unsigned, topic=TOPIC_SYSTEM_COMMAND)
    assert isinstance(signed.get("sig"), str)
    assert len(signed["sig"]) == 64

    # Key order invariance
    reordered = {"args": {"a": 2, "z": 1}, "sig": signed["sig"], "action": "unlock", "id": "cmd-1", "expires": 1800000000}
    assert verify_command_signature(reordered, topic=TOPIC_SYSTEM_COMMAND) == (True, "ok")

    # Tampered argument or action must fail
    tampered = dict(signed, args={"z": 9, "a": 2})
    assert verify_command_signature(tampered, topic=TOPIC_SYSTEM_COMMAND) == (False, "signature_mismatch")

    # Missing signature must fail when secret is set
    assert verify_command_signature(unsigned, topic=TOPIC_SYSTEM_COMMAND) == (False, "missing_signature")

    # Non-string / NaN payload fails cleanly
    assert verify_command_signature(dict(signed, sig=123), topic=TOPIC_SYSTEM_COMMAND) == (False, "missing_signature")

    # Explicit require flag rejects even when secret is cleared
    monkeypatch.delenv("MQTT_HMAC_SECRET", raising=False)
    monkeypatch.setenv("MQTT_REQUIRE_HMAC", "1")
    assert verify_command_signature(unsigned, topic=TOPIC_SYSTEM_COMMAND) == (False, "missing_hmac_secret")


@pytest.mark.parametrize("topic", [
    TOPIC_SYSTEM_COMMAND, TOPIC_DESKTOP_COMMAND, TOPIC_MEDIA_COMMAND, TOPIC_ACTIVITY_QUERY,
])
def test_signature_is_bound_to_the_mqtt_topic(topic):
    payload = {"id": "request", "action": "telemetry", "args": {}}
    signed = sign_command_payload(payload, topic=topic, secret="test-key")
    assert verify_command_signature(signed, topic=topic, secret="test-key") == (True, "ok")
    assert verify_command_signature(signed, topic="test/unrelated", secret="test-key") == (
        False, "signature_mismatch",
    )


def test_non_ascii_signature_is_rejected():
    assert verify_command_signature(
        {"sig": "é" * 64}, topic=TOPIC_SYSTEM_COMMAND, secret="test-key",
    ) == (False, "signature_mismatch")


def test_bot_rejects_missing_required_hmac_secret_before_startup(monkeypatch, caplog):
    monkeypatch.setenv("MQTT_REQUIRE_HMAC", "1")
    monkeypatch.setenv("MQTT_HMAC_SECRET", "")
    monkeypatch.setattr(bot_module, "TELEGRAM_TOKEN", "test-token")
    monkeypatch.setattr(bot_module, "ALLOWED_USER_ID", 123)

    with pytest.raises(SystemExit) as exc_info:
        bot_module.PcControlBotApp()

    assert exc_info.value.code == 1
    assert "MQTT_HMAC_SECRET must be configured" in caplog.text
    assert not bot_module.LOCK_PATH.exists()


def test_mqtt_gateway_signs_system_desktop_media_and_activity_commands(monkeypatch):
    monkeypatch.setenv("MQTT_HMAC_SECRET", "gateway-hmac-secret")

    gw = MqttGateway("bot", "pass")
    gw.mqtt_online = True
    published = []

    def fake_publish(topic, payload, qos=1):
        published.append((topic, json.loads(payload)))
        return True

    gw.publish = fake_publish  # type: ignore[method-assign]

    cmd_sys = gw.publish_system_action("restart", {"reason": "test"}, command_id="sys-hmac-1")
    cmd_desk = gw.publish_desktop_action("launch_app", {"app": "Chrome"}, command_id="desk-hmac-1")
    ok_media = gw.send_media_command("play_pause", id="media-hmac-1", expires=int(time.time()) + 30)
    ok_act = gw.query_activity("summary", "2026-12-09", request_id="act-hmac-1")

    assert cmd_sys == "sys-hmac-1"
    assert cmd_desk == "desk-hmac-1"
    assert ok_media is True
    assert ok_act is True

    by_topic = dict(published)
    assert set(by_topic) == {TOPIC_SYSTEM_COMMAND, TOPIC_DESKTOP_COMMAND, TOPIC_MEDIA_COMMAND, TOPIC_ACTIVITY_QUERY}
    for topic, payload in by_topic.items():
        assert isinstance(payload.get("sig"), str), topic
        ok, reason = verify_command_signature(payload, topic=topic)
        assert (ok, reason) == (True, "ok"), (topic, reason)
        tampered = dict(payload, sig="0" * 64)
        assert verify_command_signature(tampered, topic=topic)[0] is False
