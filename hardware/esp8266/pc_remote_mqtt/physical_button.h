#pragma once

#include <EEPROM.h>
#include <stddef.h>

static const unsigned long BUTTON_DEBOUNCE_MS = 35;
static const unsigned long HOLD_THRESHOLD_MS = 500;
static const unsigned long ATTEMPT_QUIET_MS = 5000;
static const unsigned long SUCCESS_QUIET_MS = 3000;
static const unsigned long RECORDING_TIMEOUT_MS = 60000;
static const unsigned long PHYSICAL_TEST_TIMEOUT_MS = 120000;
static const uint8_t PASSWORD_MIN_STEPS = 4;
static const uint8_t PASSWORD_MAX_STEPS = 12;
static const uint8_t MAX_FAILED_ATTEMPTS = 3;
static const uint32_t PHYSICAL_CONFIG_MAGIC = 0x50435044;
static const uint8_t PHYSICAL_MODE_DISABLED = 0;
static const uint8_t PHYSICAL_MODE_ONE_CLICK = 1;
static const uint8_t PHYSICAL_MODE_PASSWORD = 2;

// --- ISR Queue for Physical Input ---
#define ISR_QUEUE_SIZE 16
volatile unsigned long isrTimeQueue[ISR_QUEUE_SIZE];
volatile int isrStateQueue[ISR_QUEUE_SIZE];
volatile uint8_t isrQueueHead = 0;
volatile uint8_t isrQueueTail = 0;
volatile bool isrQueueOverflow = false;

static inline int IRAM_ATTR fastReadButtonPin() {
  if (PHYSICAL_BUTTON_PIN == 16) {
    return (GP16I & 0x01) ? HIGH : LOW;
  }
  return (GPI & (1UL << PHYSICAL_BUTTON_PIN)) ? HIGH : LOW;
}

void IRAM_ATTR physicalButtonISR() {
  const unsigned long nowMs = millis();
  const int rawState = fastReadButtonPin();

  uint8_t nextHead = (isrQueueHead + 1) % ISR_QUEUE_SIZE;
  if (nextHead != isrQueueTail) {
    isrTimeQueue[isrQueueHead] = nowMs;
    isrStateQueue[isrQueueHead] = rawState;
    isrQueueHead = nextHead;
  } else {
    isrQueueOverflow = true;
  }
}
// ------------------------------------

int buttonStableState = HIGH;
unsigned long buttonLastChangeMs = 0;
unsigned long buttonPressedAtMs = 0;
bool buttonIsPressed = false;
bool buttonDebouncePending = false;

struct __attribute__((packed)) PhysicalConfig {
  uint32_t magic;
  uint8_t passwordLength;
  char password[PASSWORD_MAX_STEPS];
  uint8_t failedAttempts;
  uint8_t locked;
  uint8_t buttonMode;
  uint8_t checksum;
};
PhysicalConfig physicalConfig;
bool physicalConfigValid = false;

bool physicalSuccessPending = false;
unsigned long lastPhysicalEventMs = (unsigned long)-ATTEMPT_QUIET_MS;
bool physicalRecording = false;
char recordedPassword[PASSWORD_MAX_STEPS];
uint8_t recordedPasswordLength = 0;
unsigned long recordingLastEventMs = 0;
unsigned long recordingStartedMs = 0;
uint8_t attemptLength = 0;
char attemptBuffer[PASSWORD_MAX_STEPS];

bool physicalTestMode = false;
unsigned long physicalTestStartedMs = 0;
bool physicalUnlockRecording = false;
unsigned long physicalUnlockRecordingStartedMs = 0;

uint8_t physicalChecksum(const struct PhysicalConfig& config) {
  const uint8_t* bytes = reinterpret_cast<const uint8_t*>(&config);
  uint8_t value = 0;
  for (size_t i = 0; i < offsetof(PhysicalConfig, checksum); ++i) value ^= bytes[i];
  return value;
}

bool savePhysicalConfig() {
  physicalConfig.checksum = physicalChecksum(physicalConfig);
  EEPROM.put(0, physicalConfig);
  bool ok = EEPROM.commit();
  if (!ok) {
    Serial.println("[EEPROM] Failed to commit physicalConfig");
  }
  return ok;
}

void restorePhysicalConfigBuffer(const PhysicalConfig& prevConfig, const bool prevValid) {
  physicalConfig = prevConfig;
  physicalConfigValid = prevValid;
  EEPROM.put(0, physicalConfig);
}

bool loadPhysicalConfig() {
  EEPROM.get(0, physicalConfig);
  const bool validHeader = (physicalConfig.magic == PHYSICAL_CONFIG_MAGIC) &&
                           (physicalConfig.checksum == physicalChecksum(physicalConfig));
  const bool validPassword = (physicalConfig.buttonMode == PHYSICAL_MODE_PASSWORD) &&
                             (physicalConfig.passwordLength >= PASSWORD_MIN_STEPS) &&
                             (physicalConfig.passwordLength <= PASSWORD_MAX_STEPS);
  const bool validOneClick = (physicalConfig.buttonMode == PHYSICAL_MODE_ONE_CLICK) &&
                             (physicalConfig.passwordLength == 0);
  const bool validDisabled = (physicalConfig.buttonMode == PHYSICAL_MODE_DISABLED) &&
                             (physicalConfig.passwordLength == 0);
  if (!validHeader || !(validPassword || validOneClick || validDisabled)) {
    memset(&physicalConfig, 0, sizeof(physicalConfig));
    physicalConfig.magic = PHYSICAL_CONFIG_MAGIC;
    physicalConfig.buttonMode = PHYSICAL_MODE_DISABLED;
    physicalConfigValid = false;
    return false;
  }
  physicalConfigValid = true;
  return true;
}

const char* physicalButtonModeName() {
  if (!physicalConfigValid) return "disabled";
  if (physicalConfig.buttonMode == PHYSICAL_MODE_ONE_CLICK) return "one_click";
  if (physicalConfig.buttonMode == PHYSICAL_MODE_PASSWORD) return "password";
  return "disabled";
}

void publishPhysicalEvent(const char* event) {
  char payload[160];
  snprintf(payload, sizeof(payload), "{\"event\":\"%s\",\"failed_attempts\":%u}", event, physicalConfig.failedAttempts);
  if (mqtt.connected()) mqtt.publish(TOPIC_PHYSICAL_INPUT, payload, false);
}

void publishRecordedPassword() {
  char sequence[PASSWORD_MAX_STEPS + 1] = {0};
  memcpy(sequence, recordedPassword, recordedPasswordLength);
  char payload[160];
  snprintf(payload, sizeof(payload), "{\"event\":\"recorded\",\"sequence\":\"%s\"}", sequence);
  if (mqtt.connected()) mqtt.publish(TOPIC_PHYSICAL_INPUT, payload, false);
}

void publishPhysicalButtonPress(const unsigned long durationMs) {
  const char* kind = durationMs >= HOLD_THRESHOLD_MS ? "hold" : "click";
  char payload[140];
  snprintf(payload, sizeof(payload), "{\"event\":\"press\",\"kind\":\"%s\",\"duration_ms\":%lu}", kind, durationMs);

  if (mqtt.connected()) {
    mqtt.publish(TOPIC_PHYSICAL_INPUT, payload, false);
  } else {
    Serial.println("PHYSICAL BUTTON: MQTT offline, event not sent");
  }
}

void resetPhysicalAttempt() {
  physicalSuccessPending = false;
  attemptLength = 0;
  for (uint8_t i = 0; i < PASSWORD_MAX_STEPS; i++) attemptBuffer[i] = 0;
}

void clearPhysicalInteractiveModes() {
  physicalRecording = false;
  physicalTestMode = false;
  physicalUnlockRecording = false;
  recordedPasswordLength = 0;
  recordingLastEventMs = 0;
  recordingStartedMs = 0;
  resetPhysicalAttempt();
}

void failPhysicalAttempt() {
  resetPhysicalAttempt();
  physicalConfig.failedAttempts++;
  if (physicalConfig.failedAttempts >= MAX_FAILED_ATTEMPTS) {
    physicalConfig.failedAttempts = MAX_FAILED_ATTEMPTS;
    physicalConfig.locked = 1;
    savePhysicalConfig();
    publishPhysicalEvent("locked");
  } else {
    savePhysicalConfig();
    publishPhysicalEvent("failed");
  }
}

void processPhysicalSymbol(const char symbol, const unsigned long evtTime) {
  if (physicalRecording) {
    recordingLastEventMs = evtTime;
    if (recordedPasswordLength < PASSWORD_MAX_STEPS) {
      recordedPassword[recordedPasswordLength++] = symbol;
    }
    return;
  }
  if (physicalTestMode || physicalUnlockRecording) {
    return;
  }
  if (!physicalConfigValid || physicalConfig.locked || physicalConfig.buttonMode == PHYSICAL_MODE_DISABLED) {
    return;
  }
  if (physicalConfig.buttonMode == PHYSICAL_MODE_ONE_CLICK) {
    const unsigned long nowMs = millis();
    if (!relayActive && (!relayHasPressed || (nowMs - lastRelayPressMs >= RELAY_COOLDOWN_MS))) {
      resetPhysicalAttempt();
      if (physicalConfig.failedAttempts != 0) {
        physicalConfig.failedAttempts = 0;
        savePhysicalConfig();
      }
      if (pressRelay()) {
        lastRelayPressMs = nowMs;
        relayHasPressed = true;
        publishPhysicalEvent("one_click");
      }
    }
    return;
  }
  if (physicalConfig.buttonMode != PHYSICAL_MODE_PASSWORD ||
      physicalConfig.passwordLength < PASSWORD_MIN_STEPS ||
      physicalConfig.passwordLength > PASSWORD_MAX_STEPS) {
    return;
  }

  if (attemptLength == 0 && (evtTime - lastPhysicalEventMs < ATTEMPT_QUIET_MS)) {
    lastPhysicalEventMs = evtTime;
    return;
  }

  if (physicalSuccessPending) {
    failPhysicalAttempt();
    lastPhysicalEventMs = evtTime;
    return;
  }

  if (attemptLength < physicalConfig.passwordLength) {
    attemptBuffer[attemptLength++] = symbol;
    lastPhysicalEventMs = evtTime;
  }

  if (attemptLength == physicalConfig.passwordLength) {
    bool match = true;
    for (uint8_t i = 0; i < physicalConfig.passwordLength; ++i) {
      if (attemptBuffer[i] != physicalConfig.password[i]) {
        match = false;
        break;
      }
    }
    if (match) {
      physicalSuccessPending = true;
    } else {
      failPhysicalAttempt();
    }
  }
}

void updatePhysicalAttempt() {
  const unsigned long nowMs = millis();
  if (physicalTestMode) {
    if (nowMs - physicalTestStartedMs >= PHYSICAL_TEST_TIMEOUT_MS) {
      physicalTestMode = false;
      resetPhysicalAttempt();
      publishPhysicalEvent("test_timeout");
    }
    return;
  }
  if (physicalUnlockRecording) {
    if (nowMs - physicalUnlockRecordingStartedMs >= PHYSICAL_TEST_TIMEOUT_MS) {
      physicalUnlockRecording = false;
      resetPhysicalAttempt();
      publishPhysicalEvent("unlock_record_timeout");
    }
    return;
  }

  if (physicalRecording) {
    if (recordedPasswordLength && nowMs - recordingLastEventMs >= SUCCESS_QUIET_MS) {
      physicalRecording = false;
      if (recordedPasswordLength >= PASSWORD_MIN_STEPS) publishRecordedPassword();
      else publishPhysicalEvent("record_too_short");
    } else if (nowMs - recordingStartedMs >= RECORDING_TIMEOUT_MS) {
      physicalRecording = false;
      publishPhysicalEvent("record_timeout");
    }
    return;
  }

  if (physicalSuccessPending && nowMs - lastPhysicalEventMs >= SUCCESS_QUIET_MS) {
    if (relayActive || (relayHasPressed && nowMs - lastRelayPressMs < RELAY_COOLDOWN_MS)) {
      return;
    }
    resetPhysicalAttempt();
    if (physicalConfig.failedAttempts != 0) {
      physicalConfig.failedAttempts = 0;
      savePhysicalConfig();
    }
    if (pressRelay()) {
      lastRelayPressMs = nowMs;
      relayHasPressed = true;
      publishPhysicalEvent("success");
    }
  } else if (attemptLength > 0 && !physicalSuccessPending && nowMs - lastPhysicalEventMs >= ATTEMPT_QUIET_MS) {
    failPhysicalAttempt();
  }
}

void _applyDebouncedButtonTransition(const int nextState, const unsigned long evtTime) {
  buttonStableState = nextState;
  buttonLastChangeMs = evtTime;

  if (buttonStableState == LOW) {
    buttonIsPressed = true;
    buttonPressedAtMs = evtTime;
  } else if (buttonIsPressed) {
    buttonIsPressed = false;
    unsigned long durationMs = evtTime - buttonPressedAtMs;
    publishPhysicalButtonPress(durationMs);
    if (!physicalTestMode && !physicalUnlockRecording) {
      processPhysicalSymbol(durationMs >= HOLD_THRESHOLD_MS ? 'H' : 'C', evtTime);
    }
  }
}

void processInterruptQueue() {
  if (isrQueueOverflow) {
    noInterrupts();
    isrQueueOverflow = false;
    isrQueueHead = 0;
    isrQueueTail = 0;
    buttonIsPressed = false;
    interrupts();
    buttonDebouncePending = false;
    buttonStableState = digitalRead(PHYSICAL_BUTTON_PIN);
    buttonLastChangeMs = millis();
    resetPhysicalAttempt();
    publishPhysicalEvent("queue_overflow");
  }

  while (isrQueueTail != isrQueueHead) {
    unsigned long evtTime = isrTimeQueue[isrQueueTail];
    int evtState = isrStateQueue[isrQueueTail];
    isrQueueTail = (isrQueueTail + 1) % ISR_QUEUE_SIZE;

    if (evtTime - buttonLastChangeMs >= BUTTON_DEBOUNCE_MS) {
      buttonDebouncePending = false;
      if (evtState != buttonStableState) {
        _applyDebouncedButtonTransition(evtState, evtTime);
      }
    } else {
      buttonDebouncePending = true;
    }
  }

  if (buttonDebouncePending) {
    const unsigned long nowMs = millis();
    if (nowMs - buttonLastChangeMs >= BUTTON_DEBOUNCE_MS) {
      buttonDebouncePending = false;
      const int settledState = digitalRead(PHYSICAL_BUTTON_PIN);
      if (settledState != buttonStableState) {
        _applyDebouncedButtonTransition(settledState, nowMs);
      }
    }
  }
}

void commitPhysicalConfigMode(const String& id, uint8_t mode, const char* password, uint8_t passwordLen) {
  PhysicalConfig prevConfig = physicalConfig;
  const bool prevValid = physicalConfigValid;
  physicalConfig.magic = PHYSICAL_CONFIG_MAGIC;
  memset(&physicalConfig.password, 0, sizeof(physicalConfig.password));
  for (uint8_t i = 0; i < passwordLen; ++i) {
    physicalConfig.password[i] = password[i];
  }
  physicalConfig.passwordLength = passwordLen;
  physicalConfig.failedAttempts = 0;
  physicalConfig.locked = 0;
  physicalConfig.buttonMode = mode;
  if (!savePhysicalConfig()) {
    restorePhysicalConfigBuffer(prevConfig, prevValid);
    publishAck(id, "eeprom_commit_failed");
    return;
  }
  physicalConfigValid = true;
  clearPhysicalInteractiveModes();
  rememberCommandId(id);
  publishAck(id, "executed");
}

bool handlePhysicalCommand(const String& action, const String& id, const String& value) {
  if (action == "SET_PHYSICAL_PASSWORD") {
    if (value.length() < PASSWORD_MIN_STEPS || value.length() > PASSWORD_MAX_STEPS) {
      publishAck(id, "invalid_password");
      return true;
    }
    for (uint8_t i = 0; i < value.length(); ++i) {
      if (value[i] != 'C' && value[i] != 'H') {
        publishAck(id, "invalid_password");
        return true;
      }
    }
    commitPhysicalConfigMode(id, PHYSICAL_MODE_PASSWORD, value.c_str(), value.length());
    return true;
  }

  if (action == "DELETE_PHYSICAL_PASSWORD") {
    commitPhysicalConfigMode(id, PHYSICAL_MODE_ONE_CLICK, "", 0);
    return true;
  }

  if (action == "DISABLE_PHYSICAL_BUTTON") {
    commitPhysicalConfigMode(id, PHYSICAL_MODE_DISABLED, "", 0);
    return true;
  }

  if (action == "UNLOCK_PHYSICAL_INPUT") {
    if (!physicalConfigValid) {
      publishAck(id, "eeprom_invalid");
      return true;
    }
    PhysicalConfig prevConfig = physicalConfig;
    physicalConfig.failedAttempts = 0;
    physicalConfig.locked = 0;
    if (!savePhysicalConfig()) {
      restorePhysicalConfigBuffer(prevConfig, physicalConfigValid);
      publishAck(id, "eeprom_commit_failed");
      return true;
    }
    resetPhysicalAttempt();
    rememberCommandId(id);
    publishAck(id, "executed");
    return true;
  }

  if (action == "START_PHYSICAL_RECORDING") {
    clearPhysicalInteractiveModes();
    physicalRecording = true;
    recordingStartedMs = millis();
    rememberCommandId(id);
    publishAck(id, "executed");
    return true;
  }

  if (action == "CANCEL_PHYSICAL_RECORDING") {
    physicalRecording = false;
    recordedPasswordLength = 0;
    recordingLastEventMs = 0;
    recordingStartedMs = 0;
    resetPhysicalAttempt();
    rememberCommandId(id);
    publishAck(id, "executed");
    return true;
  }

  if (action == "START_PHYSICAL_TEST") {
    clearPhysicalInteractiveModes();
    physicalTestMode = true;
    physicalTestStartedMs = millis();
    rememberCommandId(id);
    publishAck(id, "executed");
    return true;
  }

  if (action == "STOP_PHYSICAL_TEST") {
    physicalTestMode = false;
    physicalTestStartedMs = 0;
    resetPhysicalAttempt();
    rememberCommandId(id);
    publishAck(id, "executed");
    return true;
  }

  if (action == "START_PHYSICAL_UNLOCK_RECORDING") {
    clearPhysicalInteractiveModes();
    physicalUnlockRecording = true;
    physicalUnlockRecordingStartedMs = millis();
    rememberCommandId(id);
    publishAck(id, "executed");
    return true;
  }

  if (action == "STOP_PHYSICAL_UNLOCK_RECORDING") {
    physicalUnlockRecording = false;
    physicalUnlockRecordingStartedMs = 0;
    resetPhysicalAttempt();
    rememberCommandId(id);
    publishAck(id, "executed");
    return true;
  }

  return false;
}
