import json
from unittest.mock import MagicMock

import pytest

import agent
import boot_agent

pytestmark = pytest.mark.windows


def test_boot_agent_payload():
    ag = boot_agent.SystemAgent.__new__(boot_agent.SystemAgent)
    payload = ag.status_payload()

    assert "ts" in payload
    assert "boot_id" in payload
    assert "version" in payload
    assert payload["version"] == "2.0"
    assert payload["boot_id"].startswith("sys-")
    assert "state" in payload
    assert payload["state"] == "online"


def test_desktop_agent_payload():
    ag = agent.PCControlAgent.__new__(agent.PCControlAgent)
    ag.mqtt = MagicMock()

    captured_payloads = []
    # Mock mqtt.publish to intercept the payload
    ag.mqtt.publish = lambda topic, payload, **kwargs: captured_payloads.append(json.loads(payload))
    ag.mqtt_online = True
    ag.publish_status(force=True)

    assert len(captured_payloads) == 1
    payload = captured_payloads[0]

    assert "ts" in payload
    assert "boot_id" in payload
    assert "version" in payload
    assert payload["version"] == "2.0"
    assert payload["boot_id"].startswith("desktop-")
    assert "state" in payload
    assert payload["state"] == "online"
