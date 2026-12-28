#include <Arduino.h>
#include <WiFi.h>
#include <ESPmDNS.h>
#include <ArduinoOTA.h>
#include <esp_wifi.h>
#include <esp_mac.h>
#include <esp_timer.h>
#include <esp_system.h>

#include "config.h"
#include "led_driver.h"
#include "clock_sync.h"
#include "ddp_receiver.h"
#include "ota_rollback.h"
#include "relay_controller.h"
#include "security.h"
#include "web_api.h"

// Global subsystems
static NodeConfig g_cfg;
static MultiStripLedDriver g_ledDriver;
static ClockSyncClient g_clockSync;
static DdpReceiver g_ddp;
static OtaRollbackGuard g_otaGuard;
static RelayController g_relay;
static TetraSecurity g_sec;
static NodeControlApi g_api(g_cfg, g_ledDriver, g_clockSync, g_ddp, g_otaGuard, g_sec);
static bool g_ddpReady = false;

static SemaphoreHandle_t g_ledMutex = nullptr;
static String g_macHex;
static uint64_t g_nodeId = 0;

// Identify, OTA, & local test state
static volatile int64_t g_identifyUntilUs = 0;
static volatile bool g_localTestMode = false;
static volatile bool g_otaInProgress = false;
static uint32_t g_lastWifiAttemptMs = 0;
static bool g_wifiInitDone = false;
static bool g_arduinoOtaActive = false;
static bool g_wifiWasConnected = false;
static volatile uint32_t g_wifiReconnects = 0;
static uint32_t g_lastLockGen = 0;

static const char* resetReasonStr(esp_reset_reason_t r) {
  switch (r) {
    case ESP_RST_POWERON:  return "poweron";
    case ESP_RST_EXT:      return "ext";
    case ESP_RST_SW:       return "sw";
    case ESP_RST_PANIC:    return "panic";
    case ESP_RST_INT_WDT:  return "int_wdt";
    case ESP_RST_TASK_WDT: return "task_wdt";
    case ESP_RST_WDT:      return "wdt";
    case ESP_RST_DEEPSLEEP:return "deepsleep";
    case ESP_RST_BROWNOUT: return "brownout";
    case ESP_RST_SDIO:     return "sdio";
    default:               return "unknown";
  }
}
static int64_t g_resetDropsAtUs = 0;
static String g_serialLine;

// Forward declarations
static bool applyConfigLive();
static void applyRelayConfig();
static void onRelayWake();
static void triggerIdentify();
static void onOtaStateChanged(bool active);
static void onSecurityChanged();
static void startWifi();
static void handleSerialCli();

static void computeNodeIdentity() {
  uint8_t mac[6] = {};
  esp_read_mac(mac, ESP_MAC_WIFI_STA);
  g_nodeId = 0;
  char hex[13];
  for (int i = 0; i < 6; i++) {
    g_nodeId = (g_nodeId << 8) | mac[i];
  }
  snprintf(hex, sizeof(hex), "%02x%02x%02x%02x%02x%02x",
           mac[0], mac[1], mac[2], mac[3], mac[4], mac[5]);
  g_macHex = String(hex);
}

static void syncDdpWhiteMaskFromConfig() {
  g_ddp.clearWhiteChannelMask();
  uint32_t cursor = 0;
  for (int i = 0; i < g_cfg.stripCount && i < MAX_STRIPS; i++) {
    const StripConfig& sc = g_cfg.strips[i];
    if (!sc.enabled || sc.count == 0) continue;
    uint8_t bpp = stripDdpChannels(sc.stripType);
    uint32_t start = (sc.startChannel == 0xFFFF) ? cursor : sc.startChannel;
    g_ddp.markWhiteChannelRange(start, sc.count, bpp, sc.stripType == STRIP_WS2812_WWA);
    cursor = start + (uint32_t)sc.count * bpp;
  }
}

static bool relayPinConflictsWithStrips(uint8_t pin) {
  for (int i = 0; i < g_cfg.stripCount && i < MAX_STRIPS; i++) {
    if (g_cfg.strips[i].enabled && g_cfg.strips[i].pin == pin) {
      return true;
    }
  }
  return false;
}

static int8_t g_ethOffActivePin = -1;

static void applyEthOffPinUnlocked(bool isInitialBoot) {
  int8_t want = g_cfg.ethOffPin;
  bool valid = false;
  bool conflict = false;
  if (want >= 0 && want <= 48) {
    uint8_t pin = static_cast<uint8_t>(want);
    conflict = relayPinConflictsWithStrips(pin) || (g_cfg.relayEnabled && g_cfg.relayPin == pin);
    valid = !conflict && relayPinCanDrive(pin);
  }
  if (g_ethOffActivePin >= 0 && (!valid || g_ethOffActivePin != want)) {
    uint8_t prev = static_cast<uint8_t>(g_ethOffActivePin);
    if (!relayPinConflictsWithStrips(prev) && !(g_cfg.relayEnabled && g_cfg.relayPin == prev)) {
      relayPinRelease(prev);
    }
    g_ethOffActivePin = -1;
  }
  if (valid) {
    const bool firstClaim = (g_ethOffActivePin != want);
    relayPinDrive(static_cast<uint8_t>(want), false, firstClaim);
    g_ethOffActivePin = want;
    if (isInitialBoot || firstClaim) {
      Serial.printf("[ETH] GPIO %d held LOW (unused Ethernet PHY/oscillator powered off for clean Wi-Fi)\n", (int)want);
    }
  } else if (want >= 0 && conflict) {
    Serial.printf("[ETH] eth_off_pin GPIO %d skipped (PIN CONFLICT WITH STRIP/RELAY!)\n", (int)want);
  }
}

static void applyRelayConfigUnlocked(bool isInitialBoot) {
  const bool conflict = relayPinConflictsWithStrips(g_cfg.relayPin);
  g_relay.configure(
      g_cfg.relayEnabled,
      g_cfg.relayPin,
      g_cfg.relayInvert,
      g_cfg.relayPowerSave,
      g_cfg.relayIdleOffSec,
      g_cfg.relayBootDelayMs,
      conflict,
      esp_timer_get_time(),
      isInitialBoot);
  if (g_cfg.relayEnabled) {
    Serial.printf("[RELAY] GPIO=%u inv=%u powerSave=%u idle=%lus boot=%ums -> %s%s\n",
                  (unsigned)g_cfg.relayPin,
                  g_cfg.relayInvert ? 1U : 0U,
                  g_cfg.relayPowerSave ? 1U : 0U,
                  (unsigned long)g_cfg.relayIdleOffSec,
                  (unsigned)g_cfg.relayBootDelayMs,
                  g_relay.stateStr(),
                  conflict ? " (PIN CONFLICT WITH STRIP!)" : "");
  } else if (!isInitialBoot) {
    Serial.println("[RELAY] Disabled (GPIO released)");
  }
  applyEthOffPinUnlocked(isInitialBoot);
}

static void applyRelayConfig() {
  if (g_ledMutex) xSemaphoreTake(g_ledMutex, portMAX_DELAY);
  applyRelayConfigUnlocked(false);
  if (g_ledMutex) xSemaphoreGive(g_ledMutex);
}

static void onRelayWake() {
  if (!g_relay.isEnabled()) return;
  if (g_ledMutex) xSemaphoreTake(g_ledMutex, portMAX_DELAY);
  const bool wasEnergized = g_relay.isEnergized();
  bool justReady = false;
  g_relay.requestWake(esp_timer_get_time(), &justReady);
  if (justReady) {
    g_ledDriver.clear();
  }
  const char* st = g_relay.stateStr();
  if (g_ledMutex) xSemaphoreGive(g_ledMutex);
  if (!wasEnergized) {
    Serial.printf("[RELAY] Wake requested -> %s\n", st);
  }
}

static bool applyConfigLive() {
  bool ledOk = true;
  if (g_ledMutex) xSemaphoreTake(g_ledMutex, portMAX_DELAY);
  g_ledDriver.end();
  applyRelayConfigUnlocked(false);
  ledOk = g_ledDriver.begin(g_cfg, g_relay.isOutputReady());
  g_ddp.reconfigure(g_cfg.totalChannels());
  g_ddp.setInterpEnabled(g_cfg.frameInterp);
  g_ddp.setTemporalDither(g_cfg.temporalDither);
  g_ddp.setWhiteDither(g_cfg.whiteDither);
  syncDdpWhiteMaskFromConfig();
  g_ddp.setWireTimeUs(g_ledDriver.maxWireTimeUs());
  g_clockSync.setSyncInterval(g_cfg.syncIntervalSec);
  if (g_ledMutex) xSemaphoreGive(g_ledMutex);
  Serial.printf("[SYS] Config applied (rmt_ok=%u): %u strips (%d active), %u LEDs, %u channels, interp=%s tdither=%s wdither=%s (max %u Hz)\n",
                ledOk ? 1U : 0U, g_cfg.stripCount, g_ledDriver.activeStripCount(),
                g_cfg.totalLeds(), g_cfg.totalChannels(),
                g_cfg.frameInterp ? "ON" : "OFF",
                g_cfg.temporalDither ? "ON" : "OFF",
                g_cfg.whiteDither ? "ON" : "OFF",
                (unsigned)g_ddp.getStats().maxInterpFps);
  return ledOk;
}

static void triggerIdentify() {
  int64_t extraUs = 0;
  if (g_relay.isEnabled() && !g_relay.isOutputReady()) {
    onRelayWake();
    extraUs = (int64_t)g_cfg.relayBootDelayMs * 1000LL;
  }
  g_identifyUntilUs = esp_timer_get_time() + 3000000LL + extraUs;  // 3 seconds (+ warmup if sleeping)
}

static void onOtaStateChanged(bool active) {
  g_otaInProgress = active;
  if (active) {
    g_ddp.clearQueue();
  }
}

static void onSecurityChanged() {
  if (g_sec.requiresAuth() && g_arduinoOtaActive) {
    ArduinoOTA.end();
    g_arduinoOtaActive = false;
    Serial.println("[SEC] ArduinoOTA disabled (authenticated HTTP /api/ota enforced)");
  }
}

// High-priority Core 0 task: fast non-blocking UDP DDP, Clock Sync & Discovery/Heartbeat crypto
static void netPollTask(void* param) {
  (void)param;
  while (true) {
    if (!g_otaInProgress && WiFi.status() == WL_CONNECTED) {
      g_clockSync.poll();
      // Reset timestamp history and stale queued frames BEFORE ingesting packets on a new epoch.
      g_ddp.syncClockGeneration(g_clockSync.lockGeneration());
      g_ddp.poll(g_clockSync.nowPiMs(), g_clockSync.isSynced());
      g_api.pollNetwork();
    }
    vTaskDelay(1);  // 1 tick (~1 ms) yield to LwIP & Wi-Fi driver
  }
}

// High-priority Core 1 task: precision timestamped frame scheduler + RMT output
static void ledOutputTask(void* param) {
  (void)param;
  uint8_t* frameBuf = static_cast<uint8_t*>(calloc(1, MAX_TOTAL_CHANNELS));
  if (!frameBuf) {
    Serial.println("[LED] FATAL: OOM allocating output frame buffer");
    vTaskDelete(nullptr);
    return;
  }

  bool wasIdentifying = false;
  uint8_t* pendingBuf = nullptr;
  size_t pendingLen = 0;
  bool hasPendingFrame = false;
  bool pendingNonZero = false;

  while (true) {
    if (g_otaInProgress) {
      vTaskDelay(pdMS_TO_TICKS(50));
      continue;
    }

    int64_t nowLocalUs = esp_timer_get_time();

    // 0. Optional power-relay poll (zero mutex/scan overhead when relay is disabled)
    if (g_relay.isEnabled()) {
      if (xSemaphoreTake(g_ledMutex, pdMS_TO_TICKS(20)) == pdTRUE) {
        bool needPreOffClear = false;
        bool justReady = false;
        g_relay.poll(nowLocalUs, needPreOffClear, justReady);
        if (needPreOffClear) {
          g_ledDriver.clear();
          g_relay.enterSleep();
          hasPendingFrame = false;
          pendingNonZero = false;
          Serial.println("[RELAY] Idle timeout reached -> OFF (power saving)");
        } else if (justReady || (hasPendingFrame && g_relay.isOutputReady())) {
          if (hasPendingFrame && pendingBuf && pendingLen > 0) {
            if (pendingNonZero) {
              g_ledDriver.showFrame(pendingBuf, pendingLen);
              g_relay.noteDemand(nowLocalUs);
            } else {
              g_ledDriver.clear();
            }
            hasPendingFrame = false;
            pendingNonZero = false;
          } else if (justReady) {
            // Latch clean black right after strip boot so pixels never linger on random power-on state
            g_ledDriver.clear();
          }
          if (justReady) {
            Serial.println("[RELAY] Strip boot delay complete -> ON");
          }
        }
        xSemaphoreGive(g_ledMutex);
      }
    } else if (hasPendingFrame) {
      hasPendingFrame = false;
      pendingNonZero = false;
    }

    // 1. Visual Identify flash (overrides stream for 3 seconds, then cleanly clears back to off)
    if (nowLocalUs < g_identifyUntilUs) {
      wasIdentifying = true;
      bool on = ((nowLocalUs / 200000LL) % 2) == 0;
      if (xSemaphoreTake(g_ledMutex, pdMS_TO_TICKS(20)) == pdTRUE) {
        if (!g_relay.isEnabled() || g_relay.noteDemand(nowLocalUs)) {
          if (on) g_ledDriver.fillSolid(255, 220, 140, 128, 128);
          else    g_ledDriver.fillSolid(0, 40, 120, 0, 0);
        }
        xSemaphoreGive(g_ledMutex);
      }
      vTaskDelay(pdMS_TO_TICKS(25));
      continue;
    } else if (wasIdentifying) {
      wasIdentifying = false;
      if (xSemaphoreTake(g_ledMutex, pdMS_TO_TICKS(50)) == pdTRUE) {
        if (g_relay.isOutputReady()) {
          g_ledDriver.clear();
        }
        xSemaphoreGive(g_ledMutex);
      }
    }

    // 2. Local standalone warm-white shimmer test (toggled via Serial `test`)
    if (g_localTestMode) {
      size_t chLen = g_ddp.frameBytes();
      memset(frameBuf, 0, chLen);
      float t = (float)(nowLocalUs / 1000000.0);
      for (int s = 0; s < g_cfg.stripCount && s < MAX_STRIPS; s++) {
        const StripConfig& sc = g_cfg.strips[s];
        if (!sc.enabled || sc.count == 0) continue;
        size_t bpp = stripDdpChannels(sc.stripType);
        for (uint16_t px = 0; px < sc.count; px++) {
          size_t off = sc.startChannel + (size_t)px * bpp;
          if (off + bpp > chLen) break;
          float wave = 0.82f + 0.18f * sinf(t * 2.1f + (float)px * 0.47f) *
                       sinf(t * 0.9f + (float)(px * 7 % 29));
          if (bpp >= 5) {
            // RGBCCT (FW1906 / WS2805): drive real Warm White diode + gentle Cool White
            frameBuf[off + 3] = (uint8_t)(235.0f * wave);
            frameBuf[off + 4] = (uint8_t)(35.0f * wave);
          } else if (bpp == 4) {
            // RGBW (SK6812 / TM1814): drive real White + subtle warm amber
            frameBuf[off]     = (uint8_t)(75.0f * wave);
            frameBuf[off + 1] = (uint8_t)(40.0f * wave);
            frameBuf[off + 3] = (uint8_t)(220.0f * wave);
          } else if (sc.stripType == STRIP_WS2812_WWA) {
            frameBuf[off]     = (uint8_t)(30.0f * wave);
            frameBuf[off + 1] = (uint8_t)(220.0f * wave);
            frameBuf[off + 2] = (uint8_t)(80.0f * wave);
          } else {
            frameBuf[off]     = (uint8_t)(255.0f * wave);
            frameBuf[off + 1] = (uint8_t)(185.0f * wave);
            frameBuf[off + 2] = (uint8_t)(95.0f * wave);
          }
        }
      }
      if (xSemaphoreTake(g_ledMutex, pdMS_TO_TICKS(20)) == pdTRUE) {
        if (!g_relay.isEnabled() || g_relay.noteDemand(nowLocalUs)) {
          g_ledDriver.showFrame(frameBuf, chLen);
        }
        xSemaphoreGive(g_ledMutex);
      }
      vTaskDelay(pdMS_TO_TICKS(25));
      continue;
    }

    // 3. Normal timestamped DDP playout with microsecond RMT wire-time latch pre-fire
    int64_t nowPiUs = g_clockSync.nowPiUs();
    bool synced = g_clockSync.isSynced();
    uint32_t wireTimeUs = g_ledDriver.maxWireTimeUs();
    int32_t waitUs = 10000;
    uint32_t frameTargetMs = 0;
    bool frameHasTs = false;
    int32_t playoutErrUs = 0;
    bool frameIsInterp = false;

    if (g_ddp.popDueFrame(nowPiUs, synced, wireTimeUs, frameBuf, MAX_TOTAL_CHANNELS,
                          waitUs, frameTargetMs, frameHasTs, playoutErrUs, frameIsInterp)) {
      const size_t chLen = g_ddp.frameBytes();
      bool hwOk = false;
      bool sentToHw = false;
      if (!g_relay.isEnabled()) {
        if (xSemaphoreTake(g_ledMutex, pdMS_TO_TICKS(20)) == pdTRUE) {
          hwOk = g_ledDriver.showFrame(frameBuf, chLen);
          sentToHw = true;
          xSemaphoreGive(g_ledMutex);
        }
      } else {
        const bool nonZero = relayBufferHasNonZero(frameBuf, chLen);
        if (xSemaphoreTake(g_ledMutex, pdMS_TO_TICKS(20)) == pdTRUE) {
          const bool wasEnergized = g_relay.isEnergized();
          if (nonZero) {
            g_relay.noteDemand(nowLocalUs);
            if (!wasEnergized && g_relay.isEnergized()) {
              Serial.printf("[RELAY] Active frame woke strip -> %s\n", g_relay.stateStr());
            }
          }
          if (g_relay.isOutputReady()) {
            hasPendingFrame = false;
            pendingNonZero = false;
            hwOk = g_ledDriver.showFrame(frameBuf, chLen);
            sentToHw = true;
          } else if (g_relay.isWarming()) {
            if (!pendingBuf) {
              pendingBuf = static_cast<uint8_t*>(malloc(MAX_TOTAL_CHANNELS));
            }
            if (pendingBuf && chLen <= MAX_TOTAL_CHANNELS) {
              memcpy(pendingBuf, frameBuf, chLen);
              pendingLen = chLen;
              pendingNonZero = nonZero;
              hasPendingFrame = true;
            }
          }
          // When RELAY_OFF and frame is all-zero, suppress RMT TX so we don't pulse an unpowered strip.
          xSemaphoreGive(g_ledMutex);
        }
      }
      if (sentToHw) {
        g_ddp.recordTxResult(hwOk, frameHasTs, frameTargetMs, playoutErrUs, frameIsInterp);
      }
    } else {
      if (g_relay.isWarming()) {
        int32_t remUs = 5000;
        if (xSemaphoreTake(g_ledMutex, pdMS_TO_TICKS(5)) == pdTRUE) {
          remUs = g_relay.remainingWarmupUs(nowLocalUs);
          xSemaphoreGive(g_ledMutex);
        }
        if (remUs <= 0) {
          continue;
        }
        if (remUs < waitUs) {
          waitUs = remUs;
        }
      }
      if (waitUs > 1500) {
        vTaskDelay(pdMS_TO_TICKS((waitUs - 1000) / 1000));
      } else if (waitUs > 120) {
        delayMicroseconds((waitUs > 250) ? 250 : waitUs);
      } else if (waitUs > 0) {
        delayMicroseconds(50);
      } else {
        vTaskDelay(1);
      }
    }
  }
}

static String sanitizeHostname(const char* rawName) {
  String out;
  for (size_t i = 0; rawName[i] && out.length() < 31; i++) {
    char c = rawName[i];
    if (isalnum((unsigned char)c) || c == '-') out += c;
    else if (c == ' ' || c == '_') out += '-';
  }
  if (out.length() == 0) out = "TetraNode";
  return out;
}

static void startWifi() {
  if (g_cfg.wifiSsid[0] == '\0') {
    return;
  }
  String host = sanitizeHostname(g_cfg.nodeName);
  WiFi.mode(WIFI_STA);
  WiFi.setHostname(host.c_str());
  WiFi.setSleep(false);
  esp_wifi_set_ps(WIFI_PS_NONE);  // Critical for low Wi-Fi jitter!
  WiFi.begin(g_cfg.wifiSsid, g_cfg.wifiPass);
  g_lastWifiAttemptMs = millis();
  Serial.printf("[WIFI] Connecting to '%s' as '%s'...\n", g_cfg.wifiSsid, host.c_str());
}

static void printStatus() {
  ClockSyncStats cs = g_clockSync.getStats();
  DdpStats ds = g_ddp.getStats();
  Serial.println("========== TetraNode Status ==========");
  Serial.printf("Name:      %s (ID: %s, FW: %s)\n", g_cfg.nodeName, g_macHex.c_str(), TETRANODE_FW_VERSION);
  Serial.printf("WiFi:      %s | IP: %s | RSSI: %d dBm\n",
                (WiFi.status() == WL_CONNECTED) ? "CONNECTED" : "DISCONNECTED",
                WiFi.localIP().toString().c_str(), WiFi.RSSI());
  Serial.printf("Pi Host:   %s (static='%s')\n",
                g_api.hasPiIp() ? g_api.piIp().toString().c_str() : "discovering...",
                g_cfg.piHost);
  Serial.printf("Sync:      %s | RTT: %lldus (min %lldus) | Skew: %.2fppm | Interval: %us | Count: %u\n",
                cs.synced ? "LOCKED" : "WAITING",
                (long long)cs.lastRttUs, (long long)cs.minRttUs,
                cs.skewPpm, g_cfg.syncIntervalSec, cs.syncCount);
  Serial.printf("DDP:       buf=%u/%u lead=%dms rx=%u tx=%u interp=%u (%u/%uHz %s) dropLate=%u dropFull=%u\n",
                ds.bufDepth, ds.bufCapacity, (int)ds.lastLeadMs,
                ds.rxFrames, ds.txFrames, ds.interpFrames,
                (unsigned)ds.interpFps, (unsigned)ds.maxInterpFps,
                g_cfg.frameInterp ? "ON" : "OFF",
                ds.droppedLate, ds.droppedFull);
  Serial.printf("Strips:    %u configured, %u LEDs, %u ch, maxBri=%u, freeHeap=%u\n",
                g_cfg.stripCount, g_cfg.totalLeds(), g_cfg.totalChannels(),
                g_cfg.maxBrightness, ESP.getFreeHeap());
  Serial.printf("Relay:     %s | GPIO=%u | polarity=%s | powerSave=%s (idle=%lus, boot=%ums)\n",
                g_relay.stateStr(), (unsigned)g_cfg.relayPin,
                g_cfg.relayInvert ? "active-low" : "active-high",
                g_cfg.relayPowerSave ? "ON" : "OFF",
                (unsigned long)g_cfg.relayIdleOffSec, (unsigned)g_cfg.relayBootDelayMs);
  if (g_cfg.ethOffPin >= 0) {
    Serial.printf("EthOff:    GPIO=%d (%s)\n", (int)g_cfg.ethOffPin,
                  (g_ethOffActivePin == g_cfg.ethOffPin) ? "held LOW" : "skipped/conflict");
  }
  SecCounters sc = g_sec.getCounters();
  const HwSecInfo& hw = g_sec.hwInfo();
  Serial.printf("Security:  mode=%s paired=%s fp=%s arduinoOTA=%s | err(http=%u ddp=%u replay=%u sync=%u disc=%u)\n",
                secModeName(g_sec.mode()), g_sec.isPaired() ? "yes" : "no",
                g_sec.isPaired() ? g_sec.keyFingerprint().c_str() : "none",
                g_sec.requiresAuth() ? "disabled" : "open",
                (unsigned)sc.httpAuthErrors, (unsigned)sc.ddpAuthErrors,
                (unsigned)sc.ddpReplayDrops, (unsigned)sc.syncAuthErrors,
                (unsigned)sc.discAuthErrors);
  Serial.printf("HW Crypto: %s rev %u.%u | AES=%s SHA=%s TRNG=%s | FlashEnc=%s SecBoot=%s SBv2Capable=%s\n",
                hw.chipModel, (unsigned)hw.chipRevMajor, (unsigned)hw.chipRevMinor,
                hw.hwAes ? "HW" : "SW", hw.hwSha ? "HW" : "SW", hw.hwTrng ? "HW" : "SW",
                hw.flashEncMode, hw.secureBootEnabled ? "ON" : "off",
                hw.secureBootV2Supported ? "yes" : "no");
  for (int i = 0; i < g_cfg.stripCount && i < MAX_STRIPS; i++) {
    const StripConfig& s = g_cfg.strips[i];
    Serial.printf("  [%d] %s GPIO=%u count=%u type=%s order=%s swap=%s rev=%u startCh=%u\n",
                  i, s.enabled ? "ON " : "OFF", s.pin, s.count,
                  stripTypeName(s.stripType), colorOrderName(s.colorOrder),
                  whiteSwapName(s.swapWhite), s.reversed ? 1 : 0, s.startChannel);
  }
  Serial.println("======================================");
}

static void printHelp() {
  Serial.println("Commands:");
  Serial.println("  wifi <ssid> <password>         - Save Wi-Fi credentials & connect");
  Serial.println("  name <node_name>               - Set controller display name");
  Serial.println("  pi <ip|auto>                   - Set static Pi IP or 'auto' discovery");
  Serial.println("  sync <seconds>                 - Set steady-state clock sync interval (5..600)");
  Serial.println("  bri <0..255>                   - Set controller max brightness cap");
  Serial.println("  interp <0|1>                   - Toggle on-node sub-frame interpolation (default 1)");
  Serial.println("  relay [off|wake|<pin> [inv:0|1] [idle_s] [boot_ms]] - Configure optional power relay");
  Serial.println("  ethoff <pin|-1>                - Hold unused Ethernet PHY power pin LOW (-1=off, 5=Elite 4D-EXMU)");
  Serial.println("  strip <idx> <pin> <count> [type:ws281x|fw1906|ws2805|sk6812_rgbw|tm1814|ws2811_400k|ws2812_wwa] [order] [swap:none|ww_cw|w_first] [rev:0|1]");
  Serial.println("  test                           - Toggle local warm-white shimmer test");
  Serial.println("  identify                       - Blink LEDs for 3s");
  Serial.println("  status                         - Show full status & sync telemetry");
  Serial.println("  security [status|reset]        - Show security/HW crypto status or factory-reset key");
  Serial.println("  pair <fleet_pass> [open|auth|encrypted] - Pair node using Fleet Password (HW PBKDF2)");
  Serial.println("  key <64_hex> [open|auth|encrypted]      - Install derived 256-bit per-node key");
  Serial.println("  secmode <open|auth|encrypted>  - Change security enforcement level");
  Serial.println("  infojson                       - Print single-line JSON info (for USB setup wizard)");
  Serial.println("  rollback                       - Roll back to previous OTA firmware slot");
  Serial.println("  reboot                         - Restart ESP32");
}

static void processSerialCommand(String line) {
  line.trim();
  if (line.length() == 0) return;

  // Tokenize by spaces (supports quoted tokens for SSID/password with spaces)
  String tokens[8];
  int tokCount = 0;
  int i = 0;
  while (i < (int)line.length() && tokCount < 8) {
    while (i < (int)line.length() && isspace((unsigned char)line[i])) i++;
    if (i >= (int)line.length()) break;
    String tok;
    if (line[i] == '"') {
      i++;
      while (i < (int)line.length() && line[i] != '"') tok += line[i++];
      if (i < (int)line.length()) i++;
    } else {
      while (i < (int)line.length() && !isspace((unsigned char)line[i])) tok += line[i++];
    }
    tokens[tokCount++] = tok;
  }
  if (tokCount == 0) return;

  String cmd = tokens[0];
  cmd.toLowerCase();

  if (cmd == "help" || cmd == "?") {
    printHelp();
  } else if (cmd == "status") {
    printStatus();
  } else if (cmd == "infojson") {
    String j = "{\"id\":\"" + g_macHex + "\""
               ",\"name\":\"" + MiniJson::escape(g_cfg.nodeName) + "\""
               ",\"fw\":\"" TETRANODE_FW_VERSION "\""
               ",\"ip\":\"" + WiFi.localIP().toString() + "\""
               ",\"wifi_connected\":" + String(WiFi.status() == WL_CONNECTED ? "true" : "false") +
               ",\"ssid\":\"" + MiniJson::escape(g_cfg.wifiSsid) + "\""
               ",\"pi_host\":\"" + MiniJson::escape(g_cfg.piHost) + "\""
               ",\"sec_mode\":\"" + String(secModeName(g_sec.mode())) + "\""
               ",\"sec_paired\":" + String(g_sec.isPaired() ? "true" : "false") +
               ",\"key_fp\":\"" + g_sec.keyFingerprint() + "\""
               ",\"relay_enabled\":" + String(g_cfg.relayEnabled ? "true" : "false") +
               ",\"relay_state\":\"" + String(g_relay.stateStr()) + "\""
               ",\"hw_sec\":" + g_sec.buildHwSecJson() + "}";
    Serial.println("TETRA_INFO " + j);
  } else if (cmd == "security") {
    if (tokCount >= 2 && tokens[1].equalsIgnoreCase("reset")) {
      g_sec.resetSecurity();
      onSecurityChanged();
      g_clockSync.forceResync();
      Serial.println("[SEC] Security reset to OPEN (node key cleared).");
    } else {
      Serial.println("TETRA_SEC " + g_api.buildSecurityJson());
    }
  } else if (cmd == "pair" && tokCount >= 2) {
    SecMode target = (tokCount >= 3) ? (SecMode)parseSecMode(tokens[2]) : SEC_ENCRYPTED;
    if (g_sec.pairWithFleetPassword(tokens[1], target)) {
      onSecurityChanged();
      g_clockSync.forceResync();
      Serial.printf("[SEC] Paired OK! mode=%s fp=%s\n",
                    secModeName(g_sec.mode()), g_sec.keyFingerprint().c_str());
    } else {
      Serial.println("[SEC] Pairing failed.");
    }
  } else if (cmd == "key" && tokCount >= 2) {
    SecMode target = (tokCount >= 3) ? (SecMode)parseSecMode(tokens[2]) : SEC_ENCRYPTED;
    if (g_sec.setNodeKeyHex(tokens[1], target)) {
      onSecurityChanged();
      g_clockSync.forceResync();
      Serial.printf("[SEC] Node key installed! mode=%s fp=%s\n",
                    secModeName(g_sec.mode()), g_sec.keyFingerprint().c_str());
    } else {
      Serial.println("[SEC] Invalid key (expected 64 hex chars).");
    }
  } else if (cmd == "secmode" && tokCount >= 2) {
    SecMode target = (SecMode)parseSecMode(tokens[1]);
    if (g_sec.setMode(target)) {
      onSecurityChanged();
      g_clockSync.forceResync();
      Serial.printf("[SEC] Security mode set to %s\n", secModeName(g_sec.mode()));
    } else {
      Serial.println("[SEC] Cannot enable auth/encrypted before pairing a key (run 'pair' or 'key' first).");
    }
  } else if (cmd == "wifi" && tokCount >= 2) {
    strlcpy(g_cfg.wifiSsid, tokens[1].c_str(), sizeof(g_cfg.wifiSsid));
    strlcpy(g_cfg.wifiPass, (tokCount >= 3) ? tokens[2].c_str() : "", sizeof(g_cfg.wifiPass));
    ConfigStore::save(g_cfg);
    Serial.printf("[CLI] Saved Wi-Fi SSID '%s'\n", g_cfg.wifiSsid);
    startWifi();
  } else if (cmd == "name" && tokCount >= 2) {
    strlcpy(g_cfg.nodeName, tokens[1].c_str(), sizeof(g_cfg.nodeName));
    ConfigStore::save(g_cfg);
    Serial.printf("[CLI] Name set to '%s'\n", g_cfg.nodeName);
  } else if (cmd == "pi" && tokCount >= 2) {
    if (tokens[1].equalsIgnoreCase("auto")) {
      g_cfg.piHost[0] = '\0';
      Serial.println("[CLI] Pi discovery set to AUTO (UDP 4050)");
    } else {
      strlcpy(g_cfg.piHost, tokens[1].c_str(), sizeof(g_cfg.piHost));
      IPAddress ip;
      if (ip.fromString(g_cfg.piHost)) {
        g_clockSync.setServer(ip, SYNC_PORT_DEFAULT);
      }
      Serial.printf("[CLI] Static Pi IP set to '%s'\n", g_cfg.piHost);
    }
    ConfigStore::save(g_cfg);
  } else if (cmd == "interp" && tokCount >= 2) {
    bool en = (tokens[1] != "0" && !tokens[1].equalsIgnoreCase("false") && !tokens[1].equalsIgnoreCase("off"));
    g_cfg.frameInterp = en;
    g_ddp.setInterpEnabled(en);
    ConfigStore::save(g_cfg);
    Serial.printf("[CLI] Frame interpolation set to %s\n", en ? "ON" : "OFF");
  } else if (cmd == "relay") {
    if (tokCount == 1) {
      Serial.printf("[RELAY] enabled=%u state=%s pin=%u inv=%u powerSave=%u idle=%lus boot=%ums\n",
                    g_cfg.relayEnabled ? 1U : 0U, g_relay.stateStr(), (unsigned)g_cfg.relayPin,
                    g_cfg.relayInvert ? 1U : 0U, g_cfg.relayPowerSave ? 1U : 0U,
                    (unsigned long)g_cfg.relayIdleOffSec, (unsigned)g_cfg.relayBootDelayMs);
    } else if (tokens[1].equalsIgnoreCase("off") || tokens[1].equalsIgnoreCase("disable")) {
      g_cfg.relayEnabled = false;
      ConfigStore::save(g_cfg);
      applyRelayConfig();
    } else if (tokens[1].equalsIgnoreCase("wake")) {
      onRelayWake();
    } else {
      g_cfg.relayEnabled = true;
      g_cfg.relayPin = (uint8_t)constrain(tokens[1].toInt(), 0, 48);
      if (tokCount >= 3) {
        g_cfg.relayInvert = (tokens[2] != "0" && !tokens[2].equalsIgnoreCase("false") && !tokens[2].equalsIgnoreCase("high"));
      }
      if (tokCount >= 4) {
        long idleS = tokens[3].toInt();
        if (idleS <= 0) {
          g_cfg.relayPowerSave = false;
        } else {
          g_cfg.relayPowerSave = true;
          g_cfg.relayIdleOffSec = (uint32_t)constrain(idleS, 5, 86400);
        }
      }
      if (tokCount >= 5) {
        g_cfg.relayBootDelayMs = (uint16_t)constrain(tokens[4].toInt(), 0, 5000);
      }
      g_cfg.normalizeChannels();
      ConfigStore::save(g_cfg);
      applyRelayConfig();
    }
  } else if (cmd == "ethoff" && tokCount >= 2) {
    int p = tokens[1].toInt();
    g_cfg.ethOffPin = (p >= 0 && p <= 48) ? (int8_t)p : (int8_t)-1;
    ConfigStore::save(g_cfg);
    applyRelayConfig();
    Serial.printf("[CLI] eth_off_pin set to %d\n", (int)g_cfg.ethOffPin);
  } else if (cmd == "sync" && tokCount >= 2) {
    g_cfg.syncIntervalSec = (uint16_t)constrain(tokens[1].toInt(), 5, 600);
    g_clockSync.setSyncInterval(g_cfg.syncIntervalSec);
    ConfigStore::save(g_cfg);
    Serial.printf("[CLI] Sync interval set to %u s\n", g_cfg.syncIntervalSec);
  } else if (cmd == "bri" && tokCount >= 2) {
    g_cfg.maxBrightness = (uint8_t)constrain(tokens[1].toInt(), 0, 255);
    g_ledDriver.setMaxBrightness(g_cfg.maxBrightness);
    ConfigStore::save(g_cfg);
    Serial.printf("[CLI] Max brightness set to %u\n", g_cfg.maxBrightness);
  } else if (cmd == "strip" && tokCount >= 4) {
    int idx = tokens[1].toInt();
    if (idx < 0 || idx >= MAX_STRIPS) {
      Serial.printf("[CLI] Strip index must be 0..%d\n", MAX_STRIPS - 1);
      return;
    }
    int pin = tokens[2].toInt();
    int cnt = tokens[3].toInt();
    StripConfig& s = g_cfg.strips[idx];
    s.enabled = (cnt > 0);
    s.pin = (uint8_t)constrain(pin, 0, 48);
    s.count = (uint16_t)constrain(cnt, 0, 2048);
    s.stripType = (tokCount >= 5) ? parseStripType(tokens[4]) : STRIP_WS281X;
    s.colorOrder = (tokCount >= 6) ? parseColorOrder(tokens[5]) : ORDER_GRB;
    s.swapWhite = (tokCount >= 7) ? parseWhiteSwap(tokens[6]) : SWAP_NONE;
    s.reversed = (tokCount >= 8) ? (tokens[7].toInt() != 0) : false;
    s.startChannel = 0xFFFF;
    if (idx + 1 > g_cfg.stripCount) g_cfg.stripCount = idx + 1;
    g_cfg.normalizeChannels();
    ConfigStore::save(g_cfg);
    applyConfigLive();
  } else if (cmd == "test") {
    g_localTestMode = !g_localTestMode;
    Serial.printf("[CLI] Local warm-white shimmer test: %s\n", g_localTestMode ? "ON" : "OFF");
    if (!g_localTestMode && xSemaphoreTake(g_ledMutex, pdMS_TO_TICKS(50)) == pdTRUE) {
      g_ledDriver.clear();
      xSemaphoreGive(g_ledMutex);
    }
  } else if (cmd == "identify") {
    triggerIdentify();
    Serial.println("[CLI] Identifying (3s blink)...");
  } else if (cmd == "rollback") {
    String targetPart, err;
    if (g_otaGuard.prepareManualRollback(targetPart, err)) {
      Serial.printf("[CLI] Rolling back to partition '%s'...\n", targetPart.c_str());
      delay(150);
      g_otaGuard.executeRollbackReboot();
    } else {
      Serial.printf("[CLI] Rollback unavailable: %s\n", err.c_str());
    }
  } else if (cmd == "reboot") {
    Serial.println("[CLI] Rebooting...");
    delay(100);
    ESP.restart();
  } else {
    Serial.println("[CLI] Unknown command. Type 'help' for usage.");
  }
}

static void handleSerialCli() {
  while (Serial.available()) {
    char c = (char)Serial.read();
    if (c == '\r' || c == '\n') {
      if (g_serialLine.length() > 0) {
        processSerialCommand(g_serialLine);
        g_serialLine = "";
      }
    } else if (g_serialLine.length() < 320) {
      g_serialLine += c;
    }
  }
}

void setup() {
  Serial.begin(115200);
  delay(250);
  Serial.println("\n=== TetraNode (TetraLED) Firmware v" TETRANODE_FW_VERSION " ===");
  g_otaGuard.begin();

  computeNodeIdentity();
  String macSuffix = g_macHex.substring(8);
  macSuffix.toUpperCase();
  String defaultName = "TetraNode-" + macSuffix;

  bool loaded = ConfigStore::load(g_cfg, defaultName);
  Serial.printf("[SYS] Node '%s' (%s) config %s\n",
                g_cfg.nodeName, g_macHex.c_str(), loaded ? "loaded from NVS" : "initialized defaults (GPIO 16)");

  // Power down any unused onboard Ethernet PHY/oscillator BEFORE Wi-Fi init so
  // its 50 MHz harmonic (e.g., 49x50=2450 MHz in ch 10) cannot corrupt RF calibration or links.
  applyEthOffPinUnlocked(true);

  // Initialize Wi-Fi / LwIP TCP/IP stack BEFORE creating any UDP/HTTP sockets
  String host = sanitizeHostname(g_cfg.nodeName);
  WiFi.mode(WIFI_STA);
  WiFi.setHostname(host.c_str());
  WiFi.setSleep(false);
  esp_wifi_set_ps(WIFI_PS_NONE);

  g_sec.begin(g_macHex);

  g_ledMutex = xSemaphoreCreateMutex();
  applyRelayConfigUnlocked(true);
  g_ledDriver.begin(g_cfg, g_relay.isOutputReady());
  g_ddpReady = g_ddp.begin(g_cfg.totalChannels(), &g_sec);
  g_ddp.setInterpEnabled(g_cfg.frameInterp);
  g_ddp.setTemporalDither(g_cfg.temporalDither);
  g_ddp.setWhiteDither(g_cfg.whiteDither);
  syncDdpWhiteMaskFromConfig();
  g_ddp.setWireTimeUs(g_ledDriver.maxWireTimeUs());
  g_clockSync.begin(g_nodeId, g_cfg.syncIntervalSec, &g_sec);

  startWifi();
  g_api.setSystemTelemetry(&g_wifiReconnects, resetReasonStr(esp_reset_reason()));
  g_api.setRelayHooks(&g_relay, applyRelayConfig, onRelayWake);
  g_api.begin(g_macHex, applyConfigLive, triggerIdentify, onOtaStateChanged, onSecurityChanged);

#if defined(CONFIG_FREERTOS_UNICORE) && CONFIG_FREERTOS_UNICORE
  xTaskCreate(netPollTask, "net_poll", 8192, nullptr, 4, nullptr);
  xTaskCreate(ledOutputTask, "led_out", 4096, nullptr, 5, nullptr);
#else
  xTaskCreatePinnedToCore(netPollTask, "net_poll", 8192, nullptr, 4, nullptr, 0);
  xTaskCreatePinnedToCore(ledOutputTask, "led_out", 4096, nullptr, 5, nullptr, 1);
#endif

  if (g_cfg.wifiSsid[0] == '\0') {
    Serial.println("[WIFI] No Wi-Fi configured yet. Run: wifi \"YourSSID\" \"YourPassword\"");
  }
  printHelp();
}

void loop() {
  handleSerialCli();

  // Wi-Fi connection monitoring + mDNS / legacy ArduinoOTA (disabled when security is enabled)
  if (WiFi.status() == WL_CONNECTED) {
    if (!g_wifiInitDone) {
      if (g_wifiWasConnected) {
        g_wifiReconnects++;
      }
      g_wifiWasConnected = true;
      esp_wifi_set_ps(WIFI_PS_NONE);
      String host = sanitizeHostname(g_cfg.nodeName);
      MDNS.begin(host.c_str());
      if (!g_sec.requiresAuth()) {
        ArduinoOTA.setHostname(host.c_str());
        ArduinoOTA.onStart([]() { onOtaStateChanged(true); });
        ArduinoOTA.onEnd([]() { onOtaStateChanged(false); });
        ArduinoOTA.onError([](ota_error_t) { onOtaStateChanged(false); });
        ArduinoOTA.begin();
        g_arduinoOtaActive = true;
      } else {
        g_arduinoOtaActive = false;
      }
      g_wifiInitDone = true;
      Serial.printf("[WIFI] Connected! Host=%s.local IP=%s RSSI=%d dBm Sec=%s\n",
                    host.c_str(), WiFi.localIP().toString().c_str(), WiFi.RSSI(),
                    secModeName(g_sec.mode()));
    }
    if (g_arduinoOtaActive && !g_sec.requiresAuth()) {
      ArduinoOTA.handle();
    }
  } else {
    g_wifiInitDone = false;
    g_arduinoOtaActive = false;
    if (g_cfg.wifiSsid[0] != '\0' && (millis() - g_lastWifiAttemptMs > 15000)) {
      startWifi();
    }
  }

  g_api.pollHttp();
  g_otaGuard.poll(g_cfg.wifiSsid[0] != '\0', g_ledDriver.activeStripCount() > 0, g_ddpReady);

  // Auto-reset drop counters once clock sync locks after boot, power loss, OTA, or Pi restart
  uint32_t lockGen = g_clockSync.lockGeneration();
  if (lockGen != g_lastLockGen) {
    g_lastLockGen = lockGen;
    g_ddp.syncClockGeneration(lockGen);
    g_ddp.resetDropStats();
    // Clear any transient startup/re-lock drops 1.5s after lock settles
    g_resetDropsAtUs = esp_timer_get_time() + 1500000LL;
  }
  if (g_resetDropsAtUs > 0 && esp_timer_get_time() >= g_resetDropsAtUs) {
    g_ddp.resetDropStats();
    g_resetDropsAtUs = 0;
  }

  delay(5);
}
