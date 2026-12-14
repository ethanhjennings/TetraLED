#pragma once

#include <Arduino.h>
#include <Preferences.h>
#include <soc/soc_caps.h>

#define TETRANODE_FW_VERSION "1.6.0"

// Maximum strips supported by this chip's hardware RMT TX channels (capped at 8)
#if defined(SOC_RMT_TX_CANDIDATES_PER_GROUP) && (SOC_RMT_TX_CANDIDATES_PER_GROUP < 8)
#define MAX_STRIPS SOC_RMT_TX_CANDIDATES_PER_GROUP
#else
#define MAX_STRIPS 8
#endif

#define MAX_TOTAL_CHANNELS 6144
#define DEFAULT_DATA1_PIN  16    // Default DATA1 pin (GPIO 16)
#define DEFAULT_LED_COUNT  300

enum ColorOrder : uint8_t {
  ORDER_GRB = 0,  // Default for WS2812B / SK6812 / FW1906
  ORDER_RGB = 1,
  ORDER_BRG = 2,
  ORDER_RBG = 3,
  ORDER_GBR = 4,
  ORDER_BGR = 5
};

// Supported addressable strip protocols (aligned with WLED)
enum StripType : uint8_t {
  STRIP_WS281X      = 0,  // WS2812B / WS2811 (800kHz) / WS2813 / WS2815 / SK6812 RGB (3 wire bytes)
  STRIP_WS2811_400K = 1,  // Legacy WS2811 400kHz RGB (3 wire bytes)
  STRIP_SK6812_RGBW = 2,  // SK6812 / WS2814 RGBW (4 wire bytes)
  STRIP_TM1814      = 3,  // TM1814 RGBW (4 wire bytes, inverted signal + 8-byte current header)
  STRIP_WS2805      = 4,  // WS2805 RGBCCT (5 wire bytes: RGB + WW + CW)
  STRIP_FW1906      = 5,  // FW1906 / WS2811 RGBCCT (6 wire bytes: RGB + CW + WW + 0x00 pad)
  STRIP_WS2812_WWA  = 6   // WS2812 WWA (3 wire bytes: CW + WW + Amber)
};

enum WhiteSwap : uint8_t {
  SWAP_NONE    = 0,  // Standard channel order for strip type
  SWAP_WW_CW   = 1,  // Swap Warm White & Cool White (common on FW1906/WS2811 RGBCCT & WS2805)
  SWAP_W_FIRST = 2   // Place white channel(s) before RGB on wire
};

inline uint8_t stripDdpChannels(uint8_t stripType) {
  switch (stripType) {
    case STRIP_SK6812_RGBW:
    case STRIP_TM1814:
      return 4;  // R, G, B, W
    case STRIP_WS2805:
    case STRIP_FW1906:
      return 5;  // R, G, B, WW, CW (FW1906 appends 6th pad byte on wire automatically)
    default:
      return 3;  // R, G, B (or CW, WW, A)
  }
}

inline uint8_t stripWireBytes(uint8_t stripType) {
  switch (stripType) {
    case STRIP_SK6812_RGBW:
    case STRIP_TM1814:
      return 4;
    case STRIP_WS2805:
      return 5;
    case STRIP_FW1906:
      return 6;  // 6-channel IC (RGB + CW + WW + unused 6th slot)
    default:
      return 3;
  }
}

inline const char* stripTypeName(uint8_t stripType) {
  switch (stripType) {
    case STRIP_WS281X:      return "ws281x";
    case STRIP_WS2811_400K: return "ws2811_400k";
    case STRIP_SK6812_RGBW: return "sk6812_rgbw";
    case STRIP_TM1814:      return "tm1814";
    case STRIP_WS2805:      return "ws2805";
    case STRIP_FW1906:      return "fw1906";
    case STRIP_WS2812_WWA:  return "ws2812_wwa";
    default:                return "ws281x";
  }
}

inline uint8_t parseStripType(const String& s) {
  String u = s;
  u.toLowerCase();
  if (u == "ws2811_400k" || u == "400k") return STRIP_WS2811_400K;
  if (u == "sk6812_rgbw" || u == "sk6812" || u == "ws2814" || u == "rgbw") return STRIP_SK6812_RGBW;
  if (u == "tm1814") return STRIP_TM1814;
  if (u == "ws2805") return STRIP_WS2805;
  if (u == "fw1906" || u == "rgbcct" || u == "ws2811_rgbcct") return STRIP_FW1906;
  if (u == "ws2812_wwa" || u == "wwa") return STRIP_WS2812_WWA;
  return STRIP_WS281X;
}

inline const char* whiteSwapName(uint8_t swap) {
  switch (swap) {
    case SWAP_WW_CW:   return "ww_cw";
    case SWAP_W_FIRST: return "w_first";
    default:           return "none";
  }
}

inline uint8_t parseWhiteSwap(const String& s) {
  String u = s;
  u.toLowerCase();
  if (u == "ww_cw" || u == "wwcw") return SWAP_WW_CW;
  if (u == "w_first" || u == "wfirst") return SWAP_W_FIRST;
  return SWAP_NONE;
}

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

// Legacy v1.0/v1.1 StripConfig layout for seamless NVS migration on OTA
struct LegacyStripConfigV1 {
  bool enabled;
  uint8_t pin;
  uint16_t count;
  uint8_t colorOrder;
  bool rgbw;
  bool reversed;
  uint16_t startChannel;
};

struct StripConfig {
  bool enabled;
  uint8_t pin;
  uint16_t count;
  uint8_t stripType;      // StripType enum
  uint8_t colorOrder;     // ColorOrder enum
  uint8_t swapWhite;      // WhiteSwap enum
  bool reversed;
  uint16_t startChannel;  // Byte offset in this node's DDP buffer (0xFFFF = auto-pack)
};

struct NodeConfig {
  char wifiSsid[64];
  char wifiPass[64];
  char nodeName[32];
  char piHost[64];          // Empty = auto-discover via UDP 4050 pi_hello
  uint16_t syncIntervalSec; // Steady-state clock sync interval (default 60s)
  uint8_t maxBrightness;    // Controller-side max brightness cap (0..255)
  bool frameInterp;         // Sub-frame linear interpolation when node HW FPS > global stream FPS
  uint8_t stripCount;
  StripConfig strips[MAX_STRIPS];

  void setDefaults(const String& defaultName) {
    memset(this, 0, sizeof(NodeConfig));
    strlcpy(nodeName, defaultName.c_str(), sizeof(nodeName));
    piHost[0] = '\0';
    syncIntervalSec = 60;
    maxBrightness = 255;
    frameInterp = true;
    stripCount = 1;
    for (int i = 0; i < MAX_STRIPS; i++) {
      strips[i].enabled = false;
      strips[i].pin = 0;
      strips[i].count = 0;
      strips[i].stripType = STRIP_WS281X;
      strips[i].colorOrder = ORDER_GRB;
      strips[i].swapWhite = SWAP_NONE;
      strips[i].reversed = false;
      strips[i].startChannel = 0;
    }
    // Default Strip 0: GPIO 16 (DATA1), 300 WS281x LEDs (GRB)
    strips[0].enabled = true;
    strips[0].pin = DEFAULT_DATA1_PIN;
    strips[0].count = DEFAULT_LED_COUNT;
    strips[0].stripType = STRIP_WS281X;
    strips[0].colorOrder = ORDER_GRB;
    strips[0].swapWhite = SWAP_NONE;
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
      uint32_t chPerLed = stripDdpChannels(strips[i].stripType);
      uint32_t len = (uint32_t)strips[i].count * chPerLed;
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
      uint32_t chPerLed = stripDdpChannels(strips[i].stripType);
      cursor = strips[i].startChannel + (uint32_t)strips[i].count * chPerLed;
    }
    if (syncIntervalSec < 5) syncIntervalSec = 5;
    if (syncIntervalSec > 600) syncIntervalSec = 600;
  }
};

class ConfigStore {
 public:
  static bool load(NodeConfig& cfg, const String& defaultName) {
    cfg.setDefaults(defaultName);

    // 1. Current v1.2 format ("TN02")
    if (loadV2("tetranode", 0x544E3032, cfg, defaultName)) {
      return true;
    }

    // 2. Seamless OTA migration from v1.1 ("TN01")
    if (loadLegacyV1("tetranode", 0x544E3031, cfg, defaultName, false)) {
      save(cfg);
      return true;
    }

    // 3. Seamless OTA migration from legacy v1.0 ("LN01")
    if (loadLegacyV1("lightnode", 0x4C4E3031, cfg, defaultName, true)) {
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
    prefs.putUInt("magic", 0x544E3032);  // "TN02"
    prefs.putString("ssid", cfg.wifiSsid);
    prefs.putString("pass", cfg.wifiPass);
    prefs.putString("name", cfg.nodeName);
    prefs.putString("pi_host", cfg.piHost);
    prefs.putUShort("sync_s", cfg.syncIntervalSec);
    prefs.putUChar("max_bri", cfg.maxBrightness);
    prefs.putBool("interp", cfg.frameInterp);
    prefs.putUChar("scount", cfg.stripCount);
    prefs.putBytes("strips2", cfg.strips, sizeof(cfg.strips));
    prefs.end();
    return true;
  }

 private:
  static bool loadV2(const char* ns, uint32_t expectedMagic,
                     NodeConfig& cfg, const String& defaultName) {
    Preferences prefs;
    if (!prefs.begin(ns, true)) return false;
    if (prefs.getUInt("magic", 0) != expectedMagic) {
      prefs.end();
      return false;
    }
    loadCommonFields(prefs, cfg, defaultName, false);
    if (prefs.getBytesLength("strips2") == sizeof(cfg.strips)) {
      prefs.getBytes("strips2", cfg.strips, sizeof(cfg.strips));
    }
    prefs.end();
    cfg.normalizeChannels();
    return true;
  }

  static bool loadLegacyV1(const char* ns, uint32_t expectedMagic,
                           NodeConfig& cfg, const String& defaultName,
                           bool migrateLegacyName) {
    Preferences prefs;
    if (!prefs.begin(ns, true)) return false;
    if (prefs.getUInt("magic", 0) != expectedMagic) {
      prefs.end();
      return false;
    }
    loadCommonFields(prefs, cfg, defaultName, migrateLegacyName);
    LegacyStripConfigV1 oldStrips[MAX_STRIPS] = {};
    if (prefs.getBytesLength("strips") == sizeof(oldStrips)) {
      prefs.getBytes("strips", oldStrips, sizeof(oldStrips));
      for (int i = 0; i < MAX_STRIPS; i++) {
        cfg.strips[i].enabled = oldStrips[i].enabled;
        cfg.strips[i].pin = oldStrips[i].pin;
        cfg.strips[i].count = oldStrips[i].count;
        cfg.strips[i].stripType = oldStrips[i].rgbw ? STRIP_SK6812_RGBW : STRIP_WS281X;
        cfg.strips[i].colorOrder = oldStrips[i].colorOrder;
        cfg.strips[i].swapWhite = SWAP_NONE;
        cfg.strips[i].reversed = oldStrips[i].reversed;
        cfg.strips[i].startChannel = oldStrips[i].startChannel;
      }
    }
    prefs.end();
    cfg.normalizeChannels();
    return true;
  }

  static void loadCommonFields(Preferences& prefs, NodeConfig& cfg,
                               const String& defaultName, bool migrateLegacyName) {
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
    cfg.frameInterp = prefs.getBool("interp", true);
    cfg.stripCount = prefs.getUChar("scount", 1);
    if (cfg.stripCount > MAX_STRIPS) cfg.stripCount = MAX_STRIPS;
  }
};
