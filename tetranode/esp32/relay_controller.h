#pragma once

#include <stdint.h>
#include <stddef.h>
#include <string.h>

#if !defined(TETRA_HOST_TEST)
#include <Arduino.h>
#include <driver/gpio.h>
#endif

enum RelayState : uint8_t {
  RELAY_DISABLED = 0,  // Relay feature disabled (GPIO untouched)
  RELAY_CONFLICT = 1,  // Invalid GPIO or conflicts with an enabled LED strip pin
  RELAY_OFF      = 2,  // Power-saving sleep: relay de-energized, LED data suppressed
  RELAY_WARMING  = 3,  // Relay energized, waiting bootDelayMs for strip/PSU startup
  RELAY_ON       = 4,  // Relay energized, LED data output active
};

inline const char* relayStateName(RelayState st) {
  switch (st) {
    case RELAY_DISABLED: return "disabled";
    case RELAY_CONFLICT: return "conflict";
    case RELAY_OFF:      return "off";
    case RELAY_WARMING:  return "warming";
    case RELAY_ON:       return "on";
    default:             return "disabled";
  }
}

// Strict-aliasing & unaligned-safe fast check for any non-zero channel byte (< 1 us for 1500 B).
static inline bool relayBufferHasNonZero(const uint8_t* data, size_t len) {
  if (!data || len == 0) return false;
  size_t i = 0;
  while (i + sizeof(uint64_t) <= len) {
    uint64_t v = 0;
    memcpy(&v, data + i, sizeof(uint64_t));
    if (v != 0) return true;
    i += sizeof(uint64_t);
  }
  while (i < len) {
    if (data[i++] != 0) return true;
  }
  return false;
}

#if !defined(TETRA_HOST_TEST)
static inline bool relayPinCanDrive(uint8_t pin) {
#if defined(CONFIG_IDF_TARGET_ESP32)
  // Protect classic ESP32 integrated SPI flash pins (GPIO 6..11)
  if (pin >= 6 && pin <= 11) return false;
#endif
  return digitalPinIsValid(pin) && digitalPinCanOutput(pin);
}

static inline void relayPinDrive(uint8_t pin, bool high, bool firstClaim) {
  // On ESP32 Arduino Core 3.x, digitalWrite() BEFORE pinMode() is silently dropped by
  // periman ("IO X is not set as GPIO"), leaving OUTPUT enabled at its reset latch (LOW).
  // Pre-load the hardware output latch directly via ESP-IDF gpio_set_level() before
  // pinMode(OUTPUT) for a glitch-free initial edge, then write again via digitalWrite()
  // once periman owns the pin as GPIO.
  if (firstClaim) {
    gpio_set_level(static_cast<gpio_num_t>(pin), high ? 1 : 0);
    pinMode(pin, OUTPUT);
    digitalWrite(pin, high ? HIGH : LOW);
  } else {
    digitalWrite(pin, high ? HIGH : LOW);
  }
}

static inline void relayPinRelease(uint8_t pin) {
  pinMode(pin, INPUT);
}
#endif

// Optional power-relay state machine for controllers with switched LED V+ outputs
// (e.g., Gledopto Elite 4D-EXMU / GL-C-618WL: GPIO 18, active-LOW).
//
// Thread-safety contract:
//   - Mutating methods (`configure`, `noteDemand`, `requestWake`, `poll`, `enterSleep`)
//     must be serialized under `g_ledMutex`.
//   - Read-only telemetry getters (`isEnabled`, `state`, `isEnergized`, `isWarming`,
//     `isOutputReady`) read volatile bytes for lock-free heartbeat access from Core 0.
class RelayController {
 public:
  RelayController()
      : _enabled(false),
        _state(RELAY_DISABLED),
        _pinOwned(false),
        _activePin(18),
        _pin(18),
        _invert(true),
        _powerSave(false),
        _idleOffSec(300),
        _bootDelayMs(250),
        _lastActivityUs(0),
        _wakeStartUs(0) {}

  void configure(bool enabled,
                 uint8_t pin,
                 bool invert,
                 bool powerSave,
                 uint32_t idleOffSec,
                 uint16_t bootDelayMs,
                 bool pinConflictsWithStrip,
                 int64_t nowUs,
                 bool isInitialBoot = false) {
    if (idleOffSec < 5) idleOffSec = 5;
    if (idleOffSec > 86400) idleOffSec = 86400;
    if (bootDelayMs > 5000) bootDelayMs = 5000;

    if (!enabled) {
      releaseOwnedPin();
      _pin = pin;
      _invert = invert;
      _powerSave = powerSave;
      _idleOffSec = idleOffSec;
      _bootDelayMs = bootDelayMs;
      _state = RELAY_DISABLED;
      _enabled = false;
      return;
    }

    bool validPin = (pin <= 48) && !pinConflictsWithStrip && relayPinCanDrive(pin);
    if (!validPin) {
      releaseOwnedPin();
      _pin = pin;
      _invert = invert;
      _powerSave = powerSave;
      _idleOffSec = idleOffSec;
      _bootDelayMs = bootDelayMs;
      _state = RELAY_CONFLICT;
      _enabled = true;
      return;
    }

    const bool samePin = _pinOwned && (_activePin == pin);
    const bool samePolarity = (_invert == invert);
    const RelayState prevState = static_cast<RelayState>(_state);
    const bool prevPowerSave = _powerSave;

    if (_pinOwned && !samePin) {
      releaseOwnedPin();
    }

    const bool firstClaim = !_pinOwned;
    _activePin = pin;
    _pin = pin;
    _invert = invert;
    _powerSave = powerSave;
    _idleOffSec = idleOffSec;
    _bootDelayMs = bootDelayMs;
    _enabled = true;
    _pinOwned = true;

    if (!powerSave) {
      // Always-on mode while booted: energize immediately (preserve steady ON if unchanged)
      if (samePin && samePolarity && prevState == RELAY_ON) {
        driveActive(false);
        _state = RELAY_ON;
        return;
      }
      if (samePin && samePolarity && prevState == RELAY_WARMING) {
        driveActive(false);
        return;
      }
      driveActive(firstClaim);
      _wakeStartUs = nowUs;
      _lastActivityUs = nowUs;
      _state = (_bootDelayMs == 0) ? RELAY_ON : RELAY_WARMING;
      return;
    }

    // Power-saving mode enabled:
    // On initial boot (or pin/polarity change), start OFF so strips stay dark on power restore
    // until a non-zero frame or explicit wake arrives.
    if (isInitialBoot || !samePin || !samePolarity ||
        prevState == RELAY_DISABLED || prevState == RELAY_CONFLICT || prevState == RELAY_OFF) {
      driveInactive(firstClaim);
      _lastActivityUs = nowUs;
      _state = RELAY_OFF;
      return;
    }

    // Already energized on the same pin & polarity: stay ON/WARMING and reset idle timer if
    // the user just turned power-saving ON so active strips don't abruptly cut out.
    if (!prevPowerSave) {
      _lastActivityUs = nowUs;
    }
    driveActive(false);
  }

  // Signal that non-zero LED output (or an explicit pre-wake) is needed right now.
  // Returns true if the strip is energized and past bootDelayMs (safe to transmit LED data).
  bool noteDemand(int64_t nowUs, bool* justBecameReady = nullptr) {
    if (justBecameReady) *justBecameReady = false;
    RelayState st = static_cast<RelayState>(_state);
    if (!_enabled || st == RELAY_DISABLED || st == RELAY_CONFLICT) {
      return true;
    }
    _lastActivityUs = nowUs;

    if (st == RELAY_OFF) {
      driveActive(false);
      _wakeStartUs = nowUs;
      if (_bootDelayMs == 0) {
        _state = RELAY_ON;
        if (justBecameReady) *justBecameReady = true;
        return true;
      }
      _state = RELAY_WARMING;
      return false;
    }

    if (st == RELAY_WARMING) {
      if (warmupElapsed(nowUs)) {
        _state = RELAY_ON;
        if (justBecameReady) *justBecameReady = true;
        return true;
      }
      return false;
    }

    return true;
  }

  bool requestWake(int64_t nowUs, bool* justBecameReady = nullptr) {
    return noteDemand(nowUs, justBecameReady);
  }

  // Periodic tick: advances WARMING -> ON and requests a pre-off blackout clear once idle.
  // When `needPreOffClear` is set to true, the caller should clear the strip and call `enterSleep()`.
  void poll(int64_t nowUs, bool& needPreOffClear, bool& justBecameReady) {
    needPreOffClear = false;
    justBecameReady = false;
    RelayState st = static_cast<RelayState>(_state);
    if (!_enabled || st == RELAY_DISABLED || st == RELAY_CONFLICT || st == RELAY_OFF) {
      return;
    }

    if (st == RELAY_WARMING) {
      if (warmupElapsed(nowUs)) {
        _state = RELAY_ON;
        _lastActivityUs = nowUs;
        justBecameReady = true;
      }
      return;
    }

    if (st == RELAY_ON && _powerSave) {
      uint64_t idleUs = (nowUs > _lastActivityUs) ? (uint64_t)(nowUs - _lastActivityUs) : 0ULL;
      if (idleUs >= (uint64_t)_idleOffSec * 1000000ULL) {
        needPreOffClear = true;
      }
    }
  }

  // Cut relay power immediately after the caller has latched an all-black frame.
  void enterSleep() {
    if (_pinOwned && static_cast<RelayState>(_state) == RELAY_ON) {
      driveInactive(false);
      _state = RELAY_OFF;
    }
  }

  bool isEnabled() const { return _enabled; }
  RelayState state() const { return static_cast<RelayState>(_state); }
  const char* stateStr() const { return relayStateName(static_cast<RelayState>(_state)); }
  bool isEnergized() const {
    RelayState st = static_cast<RelayState>(_state);
    return st == RELAY_ON || st == RELAY_WARMING;
  }
  bool isWarming() const { return static_cast<RelayState>(_state) == RELAY_WARMING; }
  bool isOutputReady() const {
    RelayState st = static_cast<RelayState>(_state);
    return st != RELAY_OFF && st != RELAY_WARMING;
  }
  int32_t remainingWarmupUs(int64_t nowUs) const {
    if (static_cast<RelayState>(_state) != RELAY_WARMING) return 0;
    uint64_t targetUs = (uint64_t)_bootDelayMs * 1000ULL;
    uint64_t elapsed = (nowUs > _wakeStartUs) ? (uint64_t)(nowUs - _wakeStartUs) : 0ULL;
    if (elapsed >= targetUs) return 0;
    uint64_t rem = targetUs - elapsed;
    return (rem > 5000000ULL) ? 5000000 : (int32_t)rem;
  }

  uint8_t pin() const { return _pin; }
  bool invert() const { return _invert; }
  bool powerSave() const { return _powerSave; }
  uint32_t idleOffSec() const { return _idleOffSec; }
  uint16_t bootDelayMs() const { return _bootDelayMs; }

 private:
  bool warmupElapsed(int64_t nowUs) const {
    uint64_t elapsed = (nowUs > _wakeStartUs) ? (uint64_t)(nowUs - _wakeStartUs) : 0ULL;
    return elapsed >= (uint64_t)_bootDelayMs * 1000ULL;
  }

  void driveActive(bool firstClaim) {
    if (!_pinOwned) return;
    relayPinDrive(_activePin, !_invert, firstClaim);
  }

  void driveInactive(bool firstClaim) {
    if (!_pinOwned) return;
    relayPinDrive(_activePin, _invert, firstClaim);
  }

  void releaseOwnedPin() {
    if (_pinOwned) {
      relayPinRelease(_activePin);
      _pinOwned = false;
    }
  }

  volatile bool _enabled;
  volatile uint8_t _state;
  bool _pinOwned;
  uint8_t _activePin;
  uint8_t _pin;
  bool _invert;
  bool _powerSave;
  uint32_t _idleOffSec;
  uint16_t _bootDelayMs;
  int64_t _lastActivityUs;
  int64_t _wakeStartUs;
};
