"""Tests for the ESP8266 firmware static timeout verification helper."""

import sys
from pathlib import Path

import pytest

from hardware.esp8266.check_esp_timeouts import check_timeouts

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR / "hardware" / "esp8266") not in sys.path:
    sys.path.insert(0, str(ROOT_DIR / "hardware" / "esp8266"))


def test_check_esp_timeouts_accepts_valid_connect_mqtt(tmp_path):
    ino = tmp_path / "valid.ino"
    ino.write_text(
        """
void helper() {
  secureClient.stop();
}

void connectMqtt() {
  secureClient.stop();
  secureClient.setTimeout(3000);
  mqtt.connect("esp");
}
""",
        encoding="utf-8",
    )
    with pytest.raises(SystemExit) as exc:
        check_timeouts(str(ino))
    assert exc.value.code == 0


def test_check_esp_timeouts_rejects_stop_outside_connect_mqtt(tmp_path):
    ino = tmp_path / "invalid_scope.ino"
    ino.write_text(
        """
void serviceNetworkRecovery() {
  secureClient.stop();
}

void connectMqtt() {
  secureClient.setTimeout(3000);
  mqtt.connect("esp");
}
""",
        encoding="utf-8",
    )
    with pytest.raises(SystemExit) as exc:
        check_timeouts(str(ino))
    assert exc.value.code == 1


def test_check_esp_timeouts_rejects_wrong_order_inside_connect_mqtt(tmp_path):
    ino = tmp_path / "wrong_order.ino"
    ino.write_text(
        """
void connectMqtt() {
  secureClient.setTimeout(3000);
  secureClient.stop();
  mqtt.connect("esp");
}
""",
        encoding="utf-8",
    )
    with pytest.raises(SystemExit) as exc:
        check_timeouts(str(ino))
    assert exc.value.code == 1


def test_check_esp_timeouts_accepts_real_firmware_sketch():
    ino = ROOT_DIR / "hardware" / "esp8266" / "pc_remote_mqtt" / "pc_remote_mqtt.ino"
    with pytest.raises(SystemExit) as exc:
        check_timeouts(str(ino))
    assert exc.value.code == 0


def test_check_esp_timeouts_ignores_braces_in_comments_and_strings(tmp_path):
    ino = tmp_path / "comments.ino"
    ino.write_text(
        """
void connectMqtt() {
  // closing brace } in line comment
  /* closing brace } in block comment */
  const char* msg = "}";
  secureClient.stop();
  secureClient.setTimeout(3000);
  mqtt.connect("esp");
}
""",
        encoding="utf-8",
    )
    with pytest.raises(SystemExit) as exc:
        check_timeouts(str(ino))
    assert exc.value.code == 0
