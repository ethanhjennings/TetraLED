#pragma once

#include <Arduino.h>
#include <WiFi.h>
#include <esp_ota_ops.h>
#include <esp_partition.h>

// Override Arduino-ESP32's weak hook in esp32-hal-misc.c so the core does NOT
// prematurely call esp_ota_mark_app_valid_cancel_rollback() before setup() runs.
// Instead, OtaRollbackGuard holds the partition in ESP_OTA_IMG_PENDING_VERIFY
// until Wi-Fi, RMT LEDs, DDP/HTTP sockets, and heap are proven healthy.
extern "C" bool verifyRollbackLater() {
  return true;
}

class OtaRollbackGuard {
 public:
  // Continuous healthy duration required after an OTA boot before confirming valid
  static const uint32_t HEALTHY_HOLD_MS = 15000;
  // Maximum time after an OTA boot to become healthy before automatic rollback
  static const uint32_t MAX_VERIFY_TIMEOUT_MS = 90000;
  // Minimum free heap required to consider the new firmware healthy
  static const uint32_t MIN_HEALTHY_HEAP = 32768;

  OtaRollbackGuard()
      : _pendingVerify(false),
        _canRollback(false),
        _bootMs(0),
        _healthySinceMs(0),
        _partitionLabel("unknown"),
        _stateStr("unknown") {}

  void begin() {
    _bootMs = millis();
    _healthySinceMs = 0;

    const esp_partition_t* running = esp_ota_get_running_partition();
    if (running && running->label[0] != '\0') {
      _partitionLabel = running->label;
    }

    _canRollback = esp_ota_check_rollback_is_possible();

    esp_ota_img_states_t otaState = ESP_OTA_IMG_UNDEFINED;
    if (running && esp_ota_get_state_partition(running, &otaState) == ESP_OK) {
      if (otaState == ESP_OTA_IMG_PENDING_VERIFY) {
        _pendingVerify = true;
        _stateStr = "pending_verify";
        Serial.printf("[OTA] Partition '%s' is PENDING_VERIFY (auto-rollback armed: hold=%us, timeout=%us, canRollback=%s)\n",
                      _partitionLabel, (unsigned)(HEALTHY_HOLD_MS / 1000),
                      (unsigned)(MAX_VERIFY_TIMEOUT_MS / 1000),
                      _canRollback ? "yes" : "no");
      } else if (otaState == ESP_OTA_IMG_VALID) {
        _pendingVerify = false;
        _stateStr = "valid";
        Serial.printf("[OTA] Running verified partition '%s' (canRollback=%s)\n",
                      _partitionLabel, _canRollback ? "yes" : "no");
      } else {
        _pendingVerify = false;
        _stateStr = "undefined";
      }
    } else {
      // Fresh serial flash (no otadata entry yet) — normal state
      _pendingVerify = false;
      _stateStr = "valid";
    }
  }

  // Call periodically from loop(). Returns false only if an automatic rollback reboot is triggered.
  void poll(bool wifiConfigured, bool ledReady, bool ddpReady) {
    if (!_pendingVerify) return;

    uint32_t nowMs = millis();
    bool wifiOk = (!wifiConfigured) || (WiFi.status() == WL_CONNECTED);
    bool heapOk = ESP.getFreeHeap() >= MIN_HEALTHY_HEAP;
    bool healthy = wifiOk && ledReady && ddpReady && heapOk;

    if (healthy) {
      if (_healthySinceMs == 0) {
        _healthySinceMs = nowMs;
      } else if ((uint32_t)(nowMs - _healthySinceMs) >= HEALTHY_HOLD_MS) {
        esp_err_t err = esp_ota_mark_app_valid_cancel_rollback();
        if (err == ESP_OK) {
          _pendingVerify = false;
          _stateStr = "valid";
          _canRollback = esp_ota_check_rollback_is_possible();
          Serial.printf("[OTA] Firmware on '%s' verified healthy after %us — rollback cancelled!\n",
                        _partitionLabel, (unsigned)((nowMs - _bootMs) / 1000));
        } else {
          Serial.printf("[OTA] esp_ota_mark_app_valid_cancel_rollback failed: err=%d\n", (int)err);
        }
        return;
      }
    } else {
      // Reset continuous healthy timer if Wi-Fi/heap blips during verification window
      _healthySinceMs = 0;
    }

    // If still not verified healthy within timeout, automatically roll back!
    if ((uint32_t)(nowMs - _bootMs) >= MAX_VERIFY_TIMEOUT_MS) {
      Serial.printf("[OTA] HEALTH CHECK TIMEOUT (%us: wifi=%d led=%d ddp=%d heap=%u) — ROLLING BACK!\n",
                    (unsigned)((nowMs - _bootMs) / 1000),
                    wifiOk ? 1 : 0, ledReady ? 1 : 0, ddpReady ? 1 : 0,
                    (unsigned)ESP.getFreeHeap());
      delay(150);
      if (esp_ota_check_rollback_is_possible()) {
        esp_ota_mark_app_invalid_rollback_and_reboot();
      } else {
        Serial.println("[OTA] No rollback partition available; restarting current image.");
        ESP.restart();
      }
    }
  }

  // Manual rollback to the other valid OTA slot (e.g. via POST /api/rollback or serial CLI).
  // Returns true if boot partition was switched (caller should respond HTTP 200 then ESP.restart()).
  bool prepareManualRollback(String& targetLabelOut, String& errOut) {
    if (_pendingVerify) {
      if (!esp_ota_check_rollback_is_possible()) {
        errOut = "no_rollback_partition";
        return false;
      }
      const esp_partition_t* other = esp_ota_get_next_update_partition(nullptr);
      targetLabelOut = (other && other->label[0]) ? String(other->label) : String("previous");
      return true;
    }

    const esp_partition_t* other = esp_ota_get_next_update_partition(nullptr);
    if (!other) {
      errOut = "no_alternate_partition";
      return false;
    }
    esp_ota_img_states_t otherState = ESP_OTA_IMG_UNDEFINED;
    esp_err_t stErr = esp_ota_get_state_partition(other, &otherState);
    if (stErr == ESP_OK && (otherState == ESP_OTA_IMG_INVALID || otherState == ESP_OTA_IMG_ABORTED)) {
      errOut = "alternate_partition_invalid";
      return false;
    }
    esp_app_desc_t desc = {};
    if (esp_ota_get_partition_description(other, &desc) != ESP_OK) {
      errOut = "alternate_partition_empty";
      return false;
    }
    esp_err_t setErr = esp_ota_set_boot_partition(other);
    if (setErr != ESP_OK) {
      errOut = String("set_boot_partition_failed_") + String((int)setErr);
      return false;
    }
    targetLabelOut = String(other->label);
    return true;
  }

  void executeRollbackReboot() {
    if (_pendingVerify && esp_ota_check_rollback_is_possible()) {
      esp_ota_mark_app_invalid_rollback_and_reboot();
    }
    ESP.restart();
  }

  bool isPendingVerify() const { return _pendingVerify; }
  bool canRollback() const { return _canRollback; }
  const char* partitionLabel() const { return _partitionLabel; }
  const char* stateString() const { return _stateStr; }

 private:
  bool _pendingVerify;
  bool _canRollback;
  uint32_t _bootMs;
  uint32_t _healthySinceMs;
  const char* _partitionLabel;
  const char* _stateStr;
};
