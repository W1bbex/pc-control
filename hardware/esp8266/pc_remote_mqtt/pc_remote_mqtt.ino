#include <ESP8266WiFi.h>
#include <WiFiClientSecureBearSSL.h>
#include <PubSubClient.h>
#include <time.h>
#include <EEPROM.h>
#include <Ticker.h>
#include <stddef.h>

#include "certs.h"
#include "command_log.h"
#include "secrets.h"

#define RELAY_PIN D1
#define PHYSICAL_BUTTON_PIN D5
#define ARGB_PIN D2
#define ARGB_NUM_LEDS 16

static const uint8_t RELAY_ON = HIGH;
static const uint8_t RELAY_OFF = LOW;
static const unsigned long RELAY_PRESS_MS = 500;
static const unsigned long RELAY_FORCE_OFF_MS = 5000;
static const unsigned long RELAY_COOLDOWN_MS = 5000;
static const unsigned long HEARTBEAT_INTERVAL_MS = 60000;

// MQTT_HOST is defined in secrets.h
static const uint16_t MQTT_PORT = 8883;

static const char TOPIC_COMMAND[] = "pc/main/command";
static const char TOPIC_ACK[] = "pc/main/ack";
static const char TOPIC_ESP_STATUS[] = "pc/main/esp/status";
static const char TOPIC_PHYSICAL_INPUT[] = "pc/main/physical_input";

BearSSL::WiFiClientSecure secureClient;
BearSSL::X509List trustAnchor(ISRG_ROOT_X1);
PubSubClient mqtt(secureClient);

String mqttClientId;
String espBootId;

static const uint8_t COMMAND_HISTORY_SIZE = 4;
String recentCommandIds[COMMAND_HISTORY_SIZE];
uint8_t recentCommandCursor = 0;

bool isDuplicateCommandId(const String& id) {
  if (!id.length()) return false;
  for (uint8_t i = 0; i < COMMAND_HISTORY_SIZE; i++) {
    if (recentCommandIds[i] == id) return true;
  }
  return false;
}

void rememberCommandId(const String& id) {
  if (!id.length()) return;
  recentCommandIds[recentCommandCursor] = id;
  recentCommandCursor = (recentCommandCursor + 1) % COMMAND_HISTORY_SIZE;
}

void escapeJsonString(const char* src, char* dst, size_t dstSize) {
  if (dstSize == 0) {
    return;
  }
  size_t pos = 0;
  if (src) {
    while (*src && pos < dstSize - 1) {
      const char c = *src++;
      if (c == '"' || c == '\\') {
        if (pos + 2 >= dstSize) {
          break;
        }
        dst[pos++] = '\\';
        dst[pos++] = c;
      } else if (static_cast<unsigned char>(c) >= 0x20) {
        dst[pos++] = c;
      }
    }
  }
  dst[pos] = '\0';
}

bool publishAck(const String& id, const char* result) {
  char idEsc[132];
  char resEsc[64];
  char devEsc[64];
  escapeJsonString(id.c_str(), idEsc, sizeof(idEsc));
  escapeJsonString(result ? result : "", resEsc, sizeof(resEsc));
  escapeJsonString(mqttClientId.c_str(), devEsc, sizeof(devEsc));

  char payload[300];
  snprintf(
    payload,
    sizeof(payload),
    "{\"id\":\"%s\",\"result\":\"%s\",\"device\":\"%s\"}",
    idEsc,
    resEsc,
    devEsc
  );

  bool ok = mqtt.publish(TOPIC_ACK, payload, false);
  Serial.print(ok ? "ACK: " : "ACK FAILED: ");
  Serial.println(payload);
  return ok;
}

bool parseCommand(
  const String& payload,
  String& action,
  String& id,
  time_t& expiresAt,
  String& value
) {
  const int first = payload.indexOf('|');
  const int second = payload.indexOf('|', first + 1);
  const int third = payload.indexOf('|', second + 1);
  const int fourth = third < 0 ? -1 : payload.indexOf('|', third + 1);

  if (first <= 0 || second <= first + 1 || fourth != -1) {
    return false;
  }

  action = payload.substring(0, first);
  id = payload.substring(first + 1, second);
  const String expStr = payload.substring(second + 1, third < 0 ? payload.length() : third);
  char* endptr = nullptr;
  const unsigned long expVal = strtoul(expStr.c_str(), &endptr, 10);
  if (endptr == expStr.c_str() || *endptr != '\0') {
    return false;
  }
  expiresAt = static_cast<time_t>(expVal);
  value = third < 0 ? "" : payload.substring(third + 1);

  if (id.length() < 1 || id.length() > 64 || expiresAt <= 0) {
    return false;
  }
  for (unsigned int i = 0; i < id.length(); ++i) {
    const char c = id[i];
    const bool allowed = (c >= 'A' && c <= 'Z') ||
                         (c >= 'a' && c <= 'z') ||
                         (c >= '0' && c <= '9') ||
                         c == '-' || c == '_' || c == '.';
    if (!allowed) {
      return false;
    }
  }

  return true;
}

unsigned long lastHeartbeatMs = 0;
unsigned long lastMqttAttemptMs = 0;
static unsigned long lastWifiAttemptMs = 0;
unsigned long lastRelayPressMs = 0;
bool relayHasPressed = false;
volatile unsigned long relayOnUntilMs = 0;
volatile bool relayActive = false;
Ticker relayOffTicker;

#include "network_diagnostics.h"
#include "led_control.h"

void relayOffHardware() {
  digitalWrite(RELAY_PIN, RELAY_OFF);
  relayActive = false;
  relayOnUntilMs = 0;
}

void relayOff() {
  relayOffTicker.detach();
  relayOffHardware();
}

bool startRelayPulse(const unsigned long durationMs, const bool turnOffArgb = false) {
  if (relayActive) {
    return false;
  }
  relayOffTicker.detach();
  relayActive = true;
  relayOnUntilMs = millis() + durationMs;
  digitalWrite(RELAY_PIN, RELAY_ON);
  if (turnOffArgb) {
    setArgbOff();
  }
  relayOffTicker.once_ms(durationMs, relayOffHardware);
  return true;
}

bool pressRelay() {
  return startRelayPulse(RELAY_PRESS_MS, false);
}

bool forcePowerOff() {
  return startRelayPulse(RELAY_FORCE_OFF_MS, true);
}

#include "physical_button.h"

static_assert(sizeof(PhysicalConfig) <= EEPROM_LED_OFFSET, "PhysicalConfig overlaps LedConfig in EEPROM");

void publishHeartbeat() {
  if (!mqtt.connected()) return;
  const time_t now = time(nullptr);
  const char* pbtnMode = physicalButtonModeName();
  const char* pbtnLocked = (physicalConfigValid && physicalConfig.locked) ? "true" : "false";

  char payload[420];
  snprintf(
    payload,
    sizeof(payload),
    "{\"state\":\"online\",\"ts\":%ld,\"boot_id\":\"%s\",\"version\":\"2.1\","
    "\"uptime_ms\":%lu,\"heap\":%u,\"max_block\":%u,\"rssi\":%d,\"pbtn_mode\":\"%s\",\"pbtn_locked\":%s}",
    (now >= 1700000000) ? (long)now : 0L,
    espBootId.c_str(), millis(), ESP.getFreeHeap(), ESP.getMaxFreeBlockSize(), WiFi.RSSI(), pbtnMode, pbtnLocked
  );
  if (!mqtt.publish(TOPIC_ESP_STATUS, payload, true)) {
    recordNetworkFailure("heartbeat_publish_failed", mqtt.state());
    secureClient.stop();
  }
}

void onMqttMessage(char* topic, byte* bytes, unsigned int length) {
  if (strcmp(topic, TOPIC_COMMAND) != 0 || length == 0 || length > 180) {
    return;
  }

  String payload;
  payload.reserve(length);
  for (unsigned int i = 0; i < length; ++i) {
    payload += static_cast<char>(bytes[i]);
  }

  String action;
  action.reserve(32);
  String id;
  id.reserve(64);
  String value;
  value.reserve(64);
  time_t expiresAt = 0;

  if (!parseCommand(payload, action, id, expiresAt, value)) {
    publishAck("unknown", "invalid_format");
    return;
  }
  logCommandMetadata(Serial, action.c_str(), id.c_str());

  const time_t now = time(nullptr);
  if (now < 1700000000) {
    publishAck(id, "clock_unavailable");
    return;
  }

  if (expiresAt < now - 30 || expiresAt > now + 300) {
    publishAck(id, "expired");
    return;
  }

  if (isDuplicateCommandId(id)) {
    publishAck(id, "duplicate_ignored");
    return;
  }

  if (handlePhysicalCommand(action, id, value)) {
    return;
  }

  if (handleLedCommand(action, id, value)) {
    return;
  }

  if (action == "PING") {
    rememberCommandId(id);
    publishAck(id, "pong");
    return;
  }

  if (action != "PRESS" && action != "FORCE_OFF") {
    publishAck(id, "unknown_action");
    return;
  }

  const unsigned long nowMs = millis();
  if (relayActive) {
    publishAck(id, "busy");
    return;
  }
  if (relayHasPressed && nowMs - lastRelayPressMs < RELAY_COOLDOWN_MS) {
    publishAck(id, "cooldown");
    return;
  }

  const bool isForceOff = (action == "FORCE_OFF");
  const bool started = isForceOff ? forcePowerOff() : pressRelay();
  if (!started) {
    publishAck(id, "busy");
    return;
  }
  rememberCommandId(id);
  lastRelayPressMs = nowMs;
  relayHasPressed = true;
  Serial.println(isForceOff ? "RELAY: emergency hold 5000 ms" : "RELAY: press 500 ms");
  publishAck(id, "executed");
}

void connectWiFi() {
  WiFi.persistent(false);
  WiFi.mode(WIFI_STA);
  WiFi.setAutoReconnect(true);
  WiFi.setAutoConnect(true);
  WiFi.setOutputPower(20.5);
  WiFi.hostname("pc-power-esp8266");
  WiFi.begin(WIFI_SSID, WIFI_PASSWORD);
  Serial.print("Wi-Fi connecting to ");
  Serial.println(WIFI_SSID);
}

void syncClock() {
  configTime(0, 0, "pool.ntp.org", "time.google.com", "time.cloudflare.com");
  Serial.println("NTP config initiated");
}

void connectMqtt() {
  const unsigned long nowMs = millis();
  if (mqtt.connected() || nowMs - lastMqttAttemptMs < 3000) {
    return;
  }
  if (WiFi.status() != WL_CONNECTED) {
    return;
  }
  lastMqttAttemptMs = nowMs;

  if (time(nullptr) < 1700000000) {
    Serial.println("Clock not synchronized yet. Delaying TLS MQTT connect.");
    recordNetworkFailure("ntp_pending", mqtt.state());
    return;
  }

  secureClient.stop();
  secureClient.setTimeout(3000);

  if (ESP.getFreeHeap() < 10000) {
    Serial.printf("Low heap (%u bytes). Delaying MQTT connect.\n", ESP.getFreeHeap());
    recordNetworkFailure("low_heap", mqtt.state());
    return;
  }

  IPAddress brokerIp;
  if (WiFi.hostByName(MQTT_HOST, brokerIp, 1500) != 1) {
    recordNetworkFailure("dns_failed", mqtt.state());
    return;
  }
  // Keep hostname (not IPAddress) so BearSSL sends SNI and validates SAN certificate hostnames.
  mqtt.setServer(MQTT_HOST, MQTT_PORT);
  static uint32_t lastConnectStartMs = 0;
  if (!lastConnectStartMs || millis() - lastConnectStartMs >= 60000) {
    lastConnectStartMs = millis();
    networkDiagnostics.record("mqtt_connect_start", brokerIp.toString().c_str());
  }

  Serial.printf("MQTT connecting... (Free heap: %u bytes)\n", ESP.getFreeHeap());
  const bool connected = mqtt.connect(
    mqttClientId.c_str(),
    MQTT_USERNAME,
    MQTT_PASSWORD,
    TOPIC_ESP_STATUS,
    1,
    true,
    "{\"state\":\"offline\"}"
  );

  if (!connected) {
    Serial.print("MQTT connect failed, state=");
    Serial.println(mqtt.state());
    char tlsDetail[120];
    const int tlsError = secureClient.getLastSSLError(tlsDetail, sizeof(tlsDetail));
    Serial.printf("TLS error=%d detail=%s connect_ms=%lu\n", tlsError, tlsDetail, millis() - nowMs);
    recordNetworkFailure("mqtt_connect_failed", mqtt.state(), tlsError, millis() - nowMs);
    return;
  }

  if (!mqtt.subscribe(TOPIC_COMMAND, 1)) {
    recordNetworkFailure("subscribe_failed", mqtt.state());
    secureClient.stop();
    return;
  }
  mqtt.loop();
  if (!mqtt.connected()) {
    recordNetworkFailure("subscribe_disconnected", mqtt.state());
    secureClient.stop();
    return;
  }
  char connectionDetail[100];
  snprintf(connectionDetail, sizeof(connectionDetail), "connect_ms=%lu ip=%s", millis() - nowMs, brokerIp.toString().c_str());
  networkDiagnostics.record("mqtt_connected", connectionDetail);
  publishHeartbeat();
  lastHeartbeatMs = millis();
  Serial.println("MQTT connected");
  networkDiagnostics.startReplay();
}

void setup() {
  digitalWrite(RELAY_PIN, RELAY_OFF);
  pinMode(RELAY_PIN, OUTPUT);
  pinMode(PHYSICAL_BUTTON_PIN, INPUT_PULLUP);

  strip.begin();
  EEPROM.begin(128);
  const bool physicalConfigOk = loadPhysicalConfig();
  loadLedConfig();
  buttonStableState = digitalRead(PHYSICAL_BUTTON_PIN);

  attachInterrupt(digitalPinToInterrupt(PHYSICAL_BUTTON_PIN), physicalButtonISR, CHANGE);

  Serial.begin(115200);
  delay(50);
  Serial.println();
  Serial.println("PC remote controller boot (160MHz turbo)");
  if (!physicalConfigOk) {
    Serial.println("[EEPROM] Invalid physicalConfig; physical button disabled (fail-closed)");
  }

  mqttClientId = "pc-power-";
  mqttClientId += String(ESP.getChipId(), HEX);
  espBootId = "esp-" + String(ESP.getChipId(), HEX) + "-" + String(ESP.random(), HEX);

  networkDiagnostics.begin();
  wifiDisconnectHandler = WiFi.onStationModeDisconnected([](const WiFiEventStationModeDisconnected& event) {
    wifiDisconnectReason = event.reason;
  });

  connectWiFi();
  syncClock();

  secureClient.setTrustAnchors(&trustAnchor);
  secureClient.setBufferSizes(2048, 512);

  mqtt.setServer(MQTT_HOST, MQTT_PORT);
  mqtt.setCallback(onMqttMessage);
  mqtt.setBufferSize(512);
  mqtt.setKeepAlive(30);

  // Match TLS client timeout for CONNACK and packet reads
  mqtt.setSocketTimeout(3);

  lastMqttAttemptMs = millis() - 5000;
  lastNetworkOkMs = millis();
  connectMqtt();
}

void loop() {
  const unsigned long nowMs = millis();

  if (relayActive && (long)(nowMs - relayOnUntilMs) >= 0) {
    relayOff();
  }

  processInterruptQueue();
  updatePhysicalAttempt();

  static unsigned long lastLedRefreshMs = 0;
  if (argbEnabled && nowMs - lastLedRefreshMs >= 30000) {
    lastLedRefreshMs = nowMs;
    setArgbOn();
  }

  if (!relayActive) {
    if (WiFi.status() != WL_CONNECTED) {
      if (nowMs - lastWifiAttemptMs >= 15000) {
        lastWifiAttemptMs = nowMs;
        Serial.println("Wi-Fi reconnecting...");
        WiFi.reconnect();
      }
    } else {
      if (!mqtt.connected()) {
        connectMqtt();
      } else {
        if (!mqtt.loop()) recordNetworkFailure("mqtt_loop_failed", mqtt.state());

        if (nowMs - lastHeartbeatMs >= HEARTBEAT_INTERVAL_MS) {
          lastHeartbeatMs = nowMs;
          publishHeartbeat();
        }
      }
    }
  }
  serviceNetworkRecovery(WiFi.status() == WL_CONNECTED && mqtt.connected(), relayActive);
  if (!relayActive) networkDiagnostics.replay(mqtt);
}
