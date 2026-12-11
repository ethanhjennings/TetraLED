#pragma once

#include <Arduino.h>
#include <Preferences.h>
#include <soc/soc_caps.h>

#define TETRANODE_FW_VERSION "1.1.0"

// Maximum strips supported by this chip's hardware RMT TX channels (capped at 8)
#if defined(SOC_RMT_TX_CANDIDATES_PER_GROUP) && (SOC_RMT_TX_CANDIDATES_PER_GROUP < 8)
#define MAX_STRIPS SOC_RMT_TX_CANDIDATES_PER_GROUP
#else
#define MAX_STRIPS 8
#endif

#define MAX_TOTAL_CHANNELS 6144  // Up to 2048 RGB LEDs per ESP32
#define DEFAULT_DATA1_PIN  16    // Default DATA1 pin (GPIO 16)
#define DEFAULT_LED_COUNT  300

enum ColorOrder : uint8_t {
  ORDER_GRB = 0,  // Default for WS2812B / SK6812
  ORDER_RGB = 1,
  ORDER_BRG = 2,
  ORDER_RBG = 3,
  ORDER_GBR = 4,
  ORDER_BGR = 5
};

struct StripConfig {
  bool enabled;
  uint8_t pin;
  uint16_t count;
  uint8_t colorOrder;  // ColorOrder
  bool rgbw;           // false = 3 bytes/LED, true = 4 bytes/LED
  bool reversed;
  uint16_t startChannel;  // Byte offset in this node's DDP buffer (0xFFFF = auto-pack)
};

struct NodeConfig {
  char wifiSsid[64];
  char wifiPass[64];
  char nodeName[32];
  char piHost[64];          // Empty = auto-discover via UDP 4050 PI_HELLO
  uint16_t syncIntervalSec; // Steady-state clock sync interval (default 60s)
  uint8_t maxBrightness;    // Controller-side max brightness cap (0..255)
  uint8_t stripCount;
  StripConfig strips[MAX_STRIPS];

  void setDefaults(const String& defaultName) {
    memset(this, 0, sizeof(NodeConfig));
    strlcpy(nodeName, defaultName.c_str(), sizeof(nodeName));
    piHost[0] = '\0';
    syncIntervalSec = 60;
    maxBrightness = 255;
    stripCount = 1;
    for (int i = 0; i < MAX_STRIPS; i++) {
      strips[i].enabled = false;
      strips[i].pin = 0;
      strips[i].count = 0;
      strips[i].colorOrder = ORDER_GRB;
      strips[i].rgbw = false;
      strips[i].reversed = false;
      strips[i].startChannel = 0;
    }
    // Default Strip 0: GPIO 16 (DATA1), 300 WS2812B LEDs (GRB)
    strips[0].enabled = true;
    strips[0].pin = DEFAULT_DATA1_PIN;
    strips[0].count = DEFAULT_LED_COUNT;
    strips[0].colorOrder = ORDER_GRB;
    strips[0].rgbw = false;
    strips[0].reversed = false;
    strips[0].startChannel = 0;
  }

  uint32_t totalLeds() const {
    uint32_t total = 0;
    for (int i = 0; i < stripCount && i < MAX_STRIPS; i++) {
      if (strips[i].enabled) total += strips[i].count;
    }
    return total;
  }

  uint32_t totalChannels() const {
    uint32_t maxEnd = 0;
    uint32_t cursor = 0;
    for (int i = 0; i < stripCount && i < MAX_STRIPS; i++) {
      if (!strips[i].enabled || strips[i].count == 0) continue;
      uint32_t bpp = strips[i].rgbw ? 4 : 3;
      uint32_t len = (uint32_t)strips[i].count * bpp;
      uint32_t start = (strips[i].startChannel == 0xFFFF) ? cursor : strips[i].startChannel;
      uint32_t end = start + len;
      if (end > maxEnd) maxEnd = end;
      cursor = end;
    }
    if (maxEnd > MAX_TOTAL_CHANNELS) maxEnd = MAX_TOTAL_CHANNELS;
    return maxEnd;
  }

  void normalizeChannels() {
    uint32_t cursor = 0;
    if (stripCount > MAX_STRIPS) stripCount = MAX_STRIPS;
    for (int i = 0; i < stripCount; i++) {
      if (!strips[i].enabled) continue;
      if (strips[i].startChannel == 0xFFFF) {
        strips[i].startChannel = (uint16_t)cursor;
      }
      uint32_t bpp = strips[i].rgbw ? 4 : 3;
      cursor = strips[i].startChannel + (uint32_t)strips[i].count * bpp;
    }
    if (syncIntervalSec < 5) syncIntervalSec = 5;
    if (syncIntervalSec > 600) syncIntervalSec = 600;
  }
};

inline const char* colorOrderName(uint8_t order) {
  switch (order) {
    case ORDER_GRB: return "GRB";
    case ORDER_RGB: return "RGB";
    case ORDER_BRG: return "BRG";
    case ORDER_RBG: return "RBG";
    case ORDER_GBR: return "GBR";
    case ORDER_BGR: return "BGR";
    default: return "GRB";
  }
}

inline uint8_t parseColorOrder(const String& s) {
  String u = s;
  u.toUpperCase();
  if (u == "RGB") return ORDER_RGB;
  if (u == "BRG") return ORDER_BRG;
  if (u == "RBG") return ORDER_RBG;
  if (u == "GBR") return ORDER_GBR;
  if (u == "BGR") return ORDER_BGR;
  return ORDER_GRB;
}

class ConfigStore {
 public:
  static bool load(NodeConfig& cfg, const String& defaultName) {
    cfg.setDefaults(defaultName);

    // 1. Try current "tetranode" NVS namespace first
    if (loadFromNamespace("tetranode", 0x544E3031, cfg, defaultName, false)) {
      return true;
    }

    // 2. Seamless OTA migration from legacy "lightnode" NVS namespace (preserves Wi-Fi & strips)
    if (loadFromNamespace("lightnode", 0x4C4E3031, cfg, defaultName, true)) {
      save(cfg);
      return true;
    }

    return false;
  }

  static bool save(const NodeConfig& cfg) {
    Preferences prefs;
    if (!prefs.begin("tetranode", false)) {
      return false;
    }
    prefs.putUInt("magic", 0x544E3031);  // "TN01"
    prefs.putString("ssid", cfg.wifiSsid);
    prefs.putString("pass", cfg.wifiPass);
    prefs.putString("name", cfg.nodeName);
    prefs.putString("pi_host", cfg.piHost);
    prefs.putUShort("sync_s", cfg.syncIntervalSec);
    prefs.putUChar("max_bri", cfg.maxBrightness);
    prefs.putUChar("scount", cfg.stripCount);
    prefs.putBytes("strips", cfg.strips, sizeof(cfg.strips));
    prefs.end();
    return true;
  }

 private:
  static bool loadFromNamespace(const char* ns, uint32_t expectedMagic,
                                NodeConfig& cfg, const String& defaultName,
                                bool migrateLegacyName) {
    Preferences prefs;
    if (!prefs.begin(ns, true)) {
      return false;
    }
    uint32_t magic = prefs.getUInt("magic", 0);
    if (magic != expectedMagic) {
      prefs.end();
      return false;
    }
    String ssid = prefs.getString("ssid", "");
    String pass = prefs.getString("pass", "");
    String name = prefs.getString("name", defaultName);
    if (migrateLegacyName && name.startsWith("LIGHTNODE-")) {
      name = defaultName;
    }
    String pi = prefs.getString("pi_host", "");
    strlcpy(cfg.wifiSsid, ssid.c_str(), sizeof(cfg.wifiSsid));
    strlcpy(cfg.wifiPass, pass.c_str(), sizeof(cfg.wifiPass));
    strlcpy(cfg.nodeName, name.c_str(), sizeof(cfg.nodeName));
    strlcpy(cfg.piHost, pi.c_str(), sizeof(cfg.piHost));
    cfg.syncIntervalSec = prefs.getUShort("sync_s", 60);
    cfg.maxBrightness = prefs.getUChar("max_bri", 255);
    cfg.stripCount = prefs.getUChar("scount", 1);
    if (cfg.stripCount > MAX_STRIPS) cfg.stripCount = MAX_STRIPS;

    size_t blobLen = prefs.getBytesLength("strips");
    if (blobLen == sizeof(cfg.strips)) {
      prefs.getBytes("strips", cfg.strips, sizeof(cfg.strips));
    }
    prefs.end();
    cfg.normalizeChannels();
    return true;
  }
};
