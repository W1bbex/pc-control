#pragma once

#include <Adafruit_NeoPixel.h>
#include <EEPROM.h>
#include <stddef.h>

Adafruit_NeoPixel strip(ARGB_NUM_LEDS, ARGB_PIN, NEO_GRB + NEO_KHZ800);
static bool argbEnabled = false;
static uint8_t argbBrightness = 160;
static uint8_t argbR = 255;
static uint8_t argbG = 150;
static uint8_t argbB = 125;

static const uint32_t LED_CONFIG_MAGIC = 0x4C454431;
static const int EEPROM_LED_OFFSET = 32;

struct __attribute__((packed)) LedConfig {
  uint32_t magic;
  uint8_t enabled;
  uint8_t brightness;
  uint8_t r;
  uint8_t g;
  uint8_t b;
  uint8_t checksum;
};
LedConfig ledConfig;

void applyArgbColor(uint8_t r, uint8_t g, uint8_t b) {
  argbR = r;
  argbG = g;
  argbB = b;
  strip.setBrightness(argbBrightness);
  for (uint16_t i = 0; i < ARGB_NUM_LEDS; i++) {
    strip.setPixelColor(i, strip.Color(r, g, b));
  }
  strip.show();
}

void setArgbOn() {
  applyArgbColor(argbR, argbG, argbB);
  argbEnabled = true;
}

void setArgbOff() {
  strip.clear();
  strip.show();
  argbEnabled = false;
}

bool parseRgbComponent(const String& part, uint8_t& out) {
  String s = part;
  s.trim();
  if (!s.length() || s.length() > 3) return false;
  int parsed = 0;
  for (size_t i = 0; i < s.length(); i++) {
    char c = s[i];
    if (c < '0' || c > '9') return false;
    parsed = parsed * 10 + (c - '0');
  }
  if (parsed < 0 || parsed > 255) return false;
  out = (uint8_t)parsed;
  return true;
}

uint8_t ledChecksum(const struct LedConfig& config) {
  const uint8_t* bytes = reinterpret_cast<const uint8_t*>(&config);
  uint8_t value = 0;
  for (size_t i = 0; i < offsetof(LedConfig, checksum); ++i) value ^= bytes[i];
  return value;
}

bool saveLedConfig() {
  ledConfig.checksum = ledChecksum(ledConfig);
  EEPROM.put(EEPROM_LED_OFFSET, ledConfig);
  bool ok = EEPROM.commit();
  if (!ok) {
    Serial.println("[EEPROM] Failed to commit ledConfig");
  }
  return ok;
}

void restoreLedConfigBuffer(const LedConfig& prevLed) {
  ledConfig = prevLed;
  EEPROM.put(EEPROM_LED_OFFSET, ledConfig);
}

void loadLedConfig() {
  EEPROM.get(EEPROM_LED_OFFSET, ledConfig);
  if (ledConfig.magic != LED_CONFIG_MAGIC ||
      ledConfig.checksum != ledChecksum(ledConfig)) {
    ledConfig.magic = LED_CONFIG_MAGIC;
    ledConfig.enabled = 0;
    ledConfig.brightness = 160;
    ledConfig.r = 255;
    ledConfig.g = 150;
    ledConfig.b = 125;
    saveLedConfig();
  }
  argbBrightness = ledConfig.brightness;
  argbR = ledConfig.r;
  argbG = ledConfig.g;
  argbB = ledConfig.b;
  argbEnabled = (ledConfig.enabled == 1);
  if (argbEnabled) {
    applyArgbColor(argbR, argbG, argbB);
  } else {
    strip.clear();
    strip.show();
  }
}

bool handleLedCommand(const String& action, const String& id, const String& value) {
  if (action == "LED_ON") {
    LedConfig prevLed = ledConfig;
    ledConfig.enabled = 1;
    if (!saveLedConfig()) {
      restoreLedConfigBuffer(prevLed);
      publishAck(id, "eeprom_commit_failed");
      return true;
    }
    setArgbOn();
    rememberCommandId(id);
    publishAck(id, "executed");
    return true;
  }

  if (action == "LED_OFF") {
    LedConfig prevLed = ledConfig;
    ledConfig.enabled = 0;
    if (!saveLedConfig()) {
      restoreLedConfigBuffer(prevLed);
      publishAck(id, "eeprom_commit_failed");
      return true;
    }
    setArgbOff();
    rememberCommandId(id);
    publishAck(id, "executed");
    return true;
  }

  if (action == "LED_BRIGHTNESS") {
    uint8_t b = 0;
    if (!parseRgbComponent(value, b)) {
      publishAck(id, "invalid_brightness");
      return true;
    }
    LedConfig prevLed = ledConfig;
    ledConfig.brightness = b;
    if (!saveLedConfig()) {
      restoreLedConfigBuffer(prevLed);
      publishAck(id, "eeprom_commit_failed");
      return true;
    }
    argbBrightness = b;
    if (b == 0) {
      // Blank pixels without clearing argbEnabled so raising brightness restores light.
      strip.clear();
      strip.show();
    } else if (argbEnabled) {
      setArgbOn();
    }
    rememberCommandId(id);
    publishAck(id, "executed");
    return true;
  }

  if (action == "LED_COLOR") {
    int firstComma = value.indexOf(',');
    int secondComma = value.indexOf(',', firstComma + 1);
    int extraComma = secondComma >= 0 ? value.indexOf(',', secondComma + 1) : -1;
    uint8_t r = 0, g = 0, b = 0;
    if (
      firstComma <= 0 ||
      secondComma <= firstComma ||
      extraComma >= 0 ||
      !parseRgbComponent(value.substring(0, firstComma), r) ||
      !parseRgbComponent(value.substring(firstComma + 1, secondComma), g) ||
      !parseRgbComponent(value.substring(secondComma + 1), b)
    ) {
      publishAck(id, "invalid_color");
      return true;
    }
    LedConfig prevLed = ledConfig;
    ledConfig.r = r;
    ledConfig.g = g;
    ledConfig.b = b;
    ledConfig.enabled = 1;
    if (!saveLedConfig()) {
      restoreLedConfigBuffer(prevLed);
      publishAck(id, "eeprom_commit_failed");
      return true;
    }
    argbR = r;
    argbG = g;
    argbB = b;
    applyArgbColor(r, g, b);
    argbEnabled = true;
    rememberCommandId(id);
    publishAck(id, "executed");
    return true;
  }

  return false;
}
