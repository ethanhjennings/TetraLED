#pragma once

#include <Arduino.h>
#include <driver/rmt_tx.h>
#include <driver/rmt_encoder.h>
#include <soc/soc_caps.h>
#include "config.h"

struct RmtLedTimings {
  rmt_symbol_word_t bit0;
  rmt_symbol_word_t bit1;
  rmt_symbol_word_t reset;
};

// DRAM-resident timings for 20 MHz RMT clock (50 ns per tick)
static RmtLedTimings g_timings800k;
static RmtLedTimings g_timings400k;

static inline rmt_symbol_word_t makeRmtSymbol(uint16_t d0, uint16_t l0, uint16_t d1, uint16_t l1) {
  rmt_symbol_word_t sym = {};
  sym.duration0 = d0;
  sym.level0 = l0;
  sym.duration1 = d1;
  sym.level1 = l1;
  return sym;
}

static inline void initLedTimings() {
  // 800 kHz: WS2812B, WS2811, WS2813, WS2815, SK6812, WS2814, TM1814, WS2805, FW1906
  g_timings800k.bit0  = makeRmtSymbol(7, 1, 17, 0);     // 350 ns HIGH, 850 ns LOW
  g_timings800k.bit1  = makeRmtSymbol(16, 1, 8, 0);     // 800 ns HIGH, 400 ns LOW
  g_timings800k.reset = makeRmtSymbol(3000, 0, 3000, 0); // 300 us LOW latch pulse

  // 400 kHz: Legacy WS2811 400kHz
  g_timings400k.bit0  = makeRmtSymbol(10, 1, 40, 0);    // 500 ns HIGH, 2000 ns LOW
  g_timings400k.bit1  = makeRmtSymbol(24, 1, 26, 0);    // 1200 ns HIGH, 1300 ns LOW
  g_timings400k.reset = makeRmtSymbol(3000, 0, 3000, 0); // 300 us LOW latch pulse
}

static size_t IRAM_ATTR ledEncodeCallback(
    const void* data,
    size_t data_size,
    size_t symbols_written,
    size_t symbols_free,
    rmt_symbol_word_t* symbols,
    bool* done,
    void* arg) {
  const RmtLedTimings* t = static_cast<const RmtLedTimings*>(arg);
  const uint8_t* bytes = static_cast<const uint8_t*>(data);

  const size_t total_data_symbols = data_size * 8;
  size_t encoded = 0;

  if (symbols_written < total_data_symbols) {
    if (symbols_free < 8) {
      return 0;
    }
    size_t byte_idx = symbols_written >> 3;
    while (byte_idx < data_size && (encoded + 8) <= symbols_free) {
      uint8_t b = bytes[byte_idx++];
      symbols[encoded++] = (b & 0x80) ? t->bit1 : t->bit0;
      symbols[encoded++] = (b & 0x40) ? t->bit1 : t->bit0;
      symbols[encoded++] = (b & 0x20) ? t->bit1 : t->bit0;
      symbols[encoded++] = (b & 0x10) ? t->bit1 : t->bit0;
      symbols[encoded++] = (b & 0x08) ? t->bit1 : t->bit0;
      symbols[encoded++] = (b & 0x04) ? t->bit1 : t->bit0;
      symbols[encoded++] = (b & 0x02) ? t->bit1 : t->bit0;
      symbols[encoded++] = (b & 0x01) ? t->bit1 : t->bit0;
    }
    if (byte_idx == data_size && (encoded + 1) <= symbols_free) {
      symbols[encoded++] = t->reset;
      *done = true;
    }
    return encoded;
  }

  if (symbols_free >= 1) {
    symbols[0] = t->reset;
    *done = true;
    return 1;
  }
  return 0;
}

class MultiStripLedDriver {
 public:
  MultiStripLedDriver() : _activeCount(0), _maxBrightness(255), _maxWireTimeUs(0), _lastRmtDurationUs(0), _rmtErrors(0) {
    memset(_channels, 0, sizeof(_channels));
  }

  ~MultiStripLedDriver() {
    end();
  }

  void end() {
    for (int i = 0; i < MAX_STRIPS; i++) {
      if (_channels[i].chan) {
        rmt_tx_wait_all_done(_channels[i].chan, 200);
        rmt_disable(_channels[i].chan);
        rmt_del_channel(_channels[i].chan);
        _channels[i].chan = nullptr;
      }
      if (_channels[i].encoder) {
        rmt_del_encoder(_channels[i].encoder);
        _channels[i].encoder = nullptr;
      }
      if (_channels[i].wireBuf) {
        free(_channels[i].wireBuf);
        _channels[i].wireBuf = nullptr;
      }
      _channels[i].active = false;
    }
    _activeCount = 0;
    _maxWireTimeUs = 0;
  }

  bool begin(const NodeConfig& cfg) {
    end();
    initLedTimings();
    _maxBrightness = cfg.maxBrightness;

    // Count enabled strips so we can allocate deeper hardware RMT memory blocks per strip!
    // Classic ESP32 has 8 total blocks (512 symbols): giving 1-2 strip nodes 256 symbols (4 blocks)
    // raises RMT refill interrupt margin from 38 us -> 153 us and eliminates mid-strip flicker glitches.
    int desiredStrips = 0;
    for (int i = 0; i < cfg.stripCount && i < MAX_STRIPS; i++) {
      if (cfg.strips[i].enabled && cfg.strips[i].count > 0) desiredStrips++;
    }
    if (desiredStrips < 1) desiredStrips = 1;
    int blocksPerStrip = MAX_STRIPS / desiredStrips;
    if (blocksPerStrip < 1) blocksPerStrip = 1;
    if (blocksPerStrip > 4) blocksPerStrip = 4;  // Cap at 4 blocks (256 symbols = 153.6 us half-FIFO margin)
    size_t memSymbols = (size_t)blocksPerStrip * SOC_RMT_MEM_WORDS_PER_CHANNEL;

    for (int i = 0; i < cfg.stripCount && i < MAX_STRIPS; i++) {
      const StripConfig& sc = cfg.strips[i];
      if (!sc.enabled || sc.count == 0) continue;

      size_t wireBpp = stripWireBytes(sc.stripType);
      size_t headerLen = (sc.stripType == STRIP_TM1814) ? 8 : 0;
      size_t wireLen = headerLen + (size_t)sc.count * wireBpp;

      rmt_tx_channel_config_t txCfg = {};
      txCfg.gpio_num = static_cast<gpio_num_t>(sc.pin);
      txCfg.clk_src = RMT_CLK_SRC_DEFAULT;
      txCfg.resolution_hz = 20000000;  // 20 MHz -> 50 ns ticks
      txCfg.mem_block_symbols = memSymbols;
      txCfg.trans_queue_depth = 2;
      txCfg.intr_priority = 3;  // Highest C-callable ISR priority so Wi-Fi/crypto never delays RMT refill
      txCfg.flags.invert_out = (sc.stripType == STRIP_TM1814) ? 1 : 0;
      txCfg.flags.with_dma = 0;

      rmt_channel_handle_t chan = nullptr;
      esp_err_t err = rmt_new_tx_channel(&txCfg, &chan);
      if (err != ESP_OK) {
        // Fallback to single block & default priority if RMT resources are tight
        txCfg.mem_block_symbols = SOC_RMT_MEM_WORDS_PER_CHANNEL;
        txCfg.intr_priority = 0;
        err = rmt_new_tx_channel(&txCfg, &chan);
      }
      if (err != ESP_OK) {
        Serial.printf("[LED] Failed to create RMT channel for strip %d (GPIO %d): err=%d\n",
                      i, sc.pin, (int)err);
        continue;
      }

      rmt_simple_encoder_config_t encCfg = {};
      encCfg.callback = ledEncodeCallback;
      encCfg.arg = (sc.stripType == STRIP_WS2811_400K) ? &g_timings400k : &g_timings800k;
      encCfg.min_chunk_size = 8;

      rmt_encoder_handle_t enc = nullptr;
      err = rmt_new_simple_encoder(&encCfg, &enc);
      if (err != ESP_OK) {
        Serial.printf("[LED] Failed to create RMT encoder for strip %d: err=%d\n", i, (int)err);
        rmt_del_channel(chan);
        continue;
      }

      err = rmt_enable(chan);
      if (err != ESP_OK) {
        Serial.printf("[LED] Failed to enable RMT channel %d: err=%d\n", i, (int)err);
        rmt_del_encoder(enc);
        rmt_del_channel(chan);
        continue;
      }

      uint8_t* buf = static_cast<uint8_t*>(calloc(1, wireLen));
      if (!buf) {
        Serial.printf("[LED] OOM allocating %u bytes for strip %d\n", (unsigned)wireLen, i);
        rmt_disable(chan);
        rmt_del_encoder(enc);
        rmt_del_channel(chan);
        continue;
      }

      // TM1814 requires an 8-byte current control header (C1 + ~C1) before pixel bytes
      if (sc.stripType == STRIP_TM1814) {
        buf[0] = 0x9F; buf[1] = 0x9F; buf[2] = 0x9F; buf[3] = 0x9F;
        buf[4] = 0x60; buf[5] = 0x60; buf[6] = 0x60; buf[7] = 0x60;
      }

      _channels[_activeCount].active = true;
      _channels[_activeCount].cfg = sc;
      _channels[_activeCount].chan = chan;
      _channels[_activeCount].encoder = enc;
      _channels[_activeCount].wireBuf = buf;
      _channels[_activeCount].wireLen = wireLen;
      _channels[_activeCount].headerLen = headerLen;
      _channels[_activeCount].wireBpp = wireBpp;
      _channels[_activeCount].ddpCh = stripDdpChannels(sc.stripType);
      // Compute exact RMT wire transmission duration (bits * bit_ns / 1000 + 300 us reset latch)
      // At 20 MHz RMT clock: 800 kHz = 24 ticks/bit (1200 ns); 400 kHz = 50 ticks/bit (2500 ns)
      uint32_t bitNs = (sc.stripType == STRIP_WS2811_400K) ? 2500U : 1200U;
      uint32_t wireUs = (uint32_t)(((uint64_t)wireLen * 8ULL * bitNs) / 1000ULL) + 300U;
      _channels[_activeCount].wireTimeUs = wireUs;
      if (wireUs > _maxWireTimeUs) _maxWireTimeUs = wireUs;
      _activeCount++;

      Serial.printf("[LED] Strip %d ready: GPIO %d, %u LEDs, type=%s, order=%s, swap=%s, ch_off=%u, wire=%uus%s\n",
                    _activeCount - 1, sc.pin, sc.count, stripTypeName(sc.stripType),
                    colorOrderName(sc.colorOrder), whiteSwapName(sc.swapWhite),
                    sc.startChannel, (unsigned)wireUs, sc.reversed ? " [REV]" : "");
    }

    clear();
    return _activeCount > 0;
  }

  void setMaxBrightness(uint8_t maxBri) {
    _maxBrightness = maxBri;
  }

  void clear() {
    for (int s = 0; s < _activeCount; s++) {
      StripChannel& ch = _channels[s];
      memset(ch.wireBuf + ch.headerLen, 0, ch.wireLen - ch.headerLen);
    }
    transmitAll();
  }

  // Output solid color across all configured strips (used for Identify / boot flash)
  void fillSolid(uint8_t r, uint8_t g, uint8_t b, uint8_t ww = 0, uint8_t cw = 0) {
    uint16_t scale = _maxBrightness;
    uint8_t sr  = (uint8_t)(((uint16_t)r  * scale) >> 8);
    uint8_t sg  = (uint8_t)(((uint16_t)g  * scale) >> 8);
    uint8_t sb  = (uint8_t)(((uint16_t)b  * scale) >> 8);
    uint8_t sww = (uint8_t)(((uint16_t)ww * scale) >> 8);
    uint8_t scw = (uint8_t)(((uint16_t)cw * scale) >> 8);

    for (int s = 0; s < _activeCount; s++) {
      StripChannel& ch = _channels[s];
      uint8_t* pixels = ch.wireBuf + ch.headerLen;
      for (uint16_t p = 0; p < ch.cfg.count; p++) {
        writePixel(pixels + (size_t)p * ch.wireBpp,
                   ch.cfg.stripType, ch.cfg.colorOrder, ch.cfg.swapWhite,
                   sr, sg, sb, sww, scw);
      }
    }
    transmitAll();
  }

  // Show a raw DDP channel buffer across all configured strips in parallel hardware RMT.
  // Returns true if all RMT channels completed cleanly.
  bool showFrame(const uint8_t* frameData, size_t frameLen) {
    uint16_t scale = _maxBrightness;
    bool applyScale = (scale < 255);

    for (int s = 0; s < _activeCount; s++) {
      StripChannel& ch = _channels[s];
      uint32_t base = ch.cfg.startChannel;
      uint8_t* pixels = ch.wireBuf + ch.headerLen;

      for (uint16_t p = 0; p < ch.cfg.count; p++) {
        uint16_t dstIdx = ch.cfg.reversed ? (ch.cfg.count - 1 - p) : p;
        size_t srcOff = base + (size_t)p * ch.ddpCh;

        uint8_t r = 0, g = 0, b = 0, ww = 0, cw = 0;
        if (srcOff + 2 < frameLen) {
          r = frameData[srcOff];
          g = frameData[srcOff + 1];
          b = frameData[srcOff + 2];
          if (ch.ddpCh >= 4 && (srcOff + 3 < frameLen)) {
            ww = frameData[srcOff + 3];
          }
          if (ch.ddpCh >= 5 && (srcOff + 4 < frameLen)) {
            cw = frameData[srcOff + 4];
          }
        }
        if (applyScale) {
          r  = (uint8_t)(((uint16_t)r  * scale) >> 8);
          g  = (uint8_t)(((uint16_t)g  * scale) >> 8);
          b  = (uint8_t)(((uint16_t)b  * scale) >> 8);
          ww = (uint8_t)(((uint16_t)ww * scale) >> 8);
          cw = (uint8_t)(((uint16_t)cw * scale) >> 8);
        }
        writePixel(pixels + (size_t)dstIdx * ch.wireBpp,
                   ch.cfg.stripType, ch.cfg.colorOrder, ch.cfg.swapWhite,
                   r, g, b, ww, cw);
      }
    }

    return transmitAll();
  }

  int activeStripCount() const { return _activeCount; }
  uint32_t maxWireTimeUs() const { return _maxWireTimeUs; }
  uint32_t lastRmtDurationUs() const { return _lastRmtDurationUs; }
  uint32_t rmtErrors() const { return _rmtErrors; }

 private:
  struct StripChannel {
    bool active;
    StripConfig cfg;
    rmt_channel_handle_t chan;
    rmt_encoder_handle_t encoder;
    uint8_t* wireBuf;
    size_t wireLen;
    size_t headerLen;
    size_t wireBpp;
    size_t ddpCh;
    uint32_t wireTimeUs;
  };

  StripChannel _channels[MAX_STRIPS];
  int _activeCount;
  uint8_t _maxBrightness;
  uint32_t _maxWireTimeUs;
  volatile uint32_t _lastRmtDurationUs;
  volatile uint32_t _rmtErrors;

  static inline void orderRgb(uint8_t order, uint8_t r, uint8_t g, uint8_t b,
                              uint8_t& c0, uint8_t& c1, uint8_t& c2) {
    switch (order) {
      case ORDER_GRB: c0 = g; c1 = r; c2 = b; break;
      case ORDER_RGB: c0 = r; c1 = g; c2 = b; break;
      case ORDER_BRG: c0 = b; c1 = r; c2 = g; break;
      case ORDER_RBG: c0 = r; c1 = b; c2 = g; break;
      case ORDER_GBR: c0 = g; c1 = b; c2 = r; break;
      case ORDER_BGR: c0 = b; c1 = g; c2 = r; break;
      default:        c0 = g; c1 = r; c2 = b; break;
    }
  }

  static inline void writePixel(uint8_t* dst, uint8_t stripType, uint8_t order, uint8_t swapWhite,
                                uint8_t r, uint8_t g, uint8_t b, uint8_t ww, uint8_t cw) {
    uint8_t c0, c1, c2;
    orderRgb(order, r, g, b, c0, c1, c2);

    switch (stripType) {
      case STRIP_SK6812_RGBW:
        if (swapWhite == SWAP_W_FIRST) {
          dst[0] = ww; dst[1] = c0; dst[2] = c1; dst[3] = c2;
        } else {
          dst[0] = c0; dst[1] = c1; dst[2] = c2; dst[3] = ww;
        }
        break;

      case STRIP_TM1814:
        // TM1814 native wire order is W + RGB
        dst[0] = ww; dst[1] = c0; dst[2] = c1; dst[3] = c2;
        break;

      case STRIP_WS2805: {
        // WS2805 5-byte RGBCCT: default [C0, C1, C2, WW, CW]
        uint8_t w1 = (swapWhite == SWAP_WW_CW) ? cw : ww;
        uint8_t w2 = (swapWhite == SWAP_WW_CW) ? ww : cw;
        if (swapWhite == SWAP_W_FIRST) {
          dst[0] = w1; dst[1] = w2; dst[2] = c0; dst[3] = c1; dst[4] = c2;
        } else {
          dst[0] = c0; dst[1] = c1; dst[2] = c2; dst[3] = w1; dst[4] = w2;
        }
        break;
      }

      case STRIP_FW1906: {
        // FW1906 / WS2811 RGBCCT 6-byte IC (WLED NeoGrbcwxFeature):
        // Default: [C0, C1, C2, CW, WW, 0x00] (6th slot unused/pad)
        uint8_t w1 = (swapWhite == SWAP_WW_CW) ? ww : cw;
        uint8_t w2 = (swapWhite == SWAP_WW_CW) ? cw : ww;
        if (swapWhite == SWAP_W_FIRST) {
          dst[0] = w1; dst[1] = w2; dst[2] = 0; dst[3] = c0; dst[4] = c1; dst[5] = c2;
        } else {
          dst[0] = c0; dst[1] = c1; dst[2] = c2; dst[3] = w1; dst[4] = w2; dst[5] = 0;
        }
        break;
      }

      case STRIP_WS2812_WWA:
        // 3-ch white-only: [CW, WW, Amber] (r=CW, g=WW, b=Amber)
        if (swapWhite == SWAP_WW_CW) {
          dst[0] = g; dst[1] = r; dst[2] = b;
        } else {
          dst[0] = r; dst[1] = g; dst[2] = b;
        }
        break;

      case STRIP_WS281X:
      case STRIP_WS2811_400K:
      default:
        dst[0] = c0; dst[1] = c1; dst[2] = c2;
        break;
    }
  }

  bool transmitAll() {
    if (_activeCount == 0) return true;
    rmt_transmit_config_t txCfg = {};
    txCfg.loop_count = 0;
    txCfg.flags.eot_level = 0;

    int64_t t0 = esp_timer_get_time();
    bool ok = true;

    // Launch all strips in parallel across hardware RMT channels
    for (int s = 0; s < _activeCount; s++) {
      if (rmt_transmit(_channels[s].chan, _channels[s].encoder,
                       _channels[s].wireBuf, _channels[s].wireLen, &txCfg) != ESP_OK) {
        ok = false;
        _rmtErrors++;
      }
    }
    for (int s = 0; s < _activeCount; s++) {
      if (rmt_tx_wait_all_done(_channels[s].chan, 200) != ESP_OK) {
        ok = false;
        _rmtErrors++;
      }
    }
    int64_t dt = esp_timer_get_time() - t0;
    if (dt >= 0) _lastRmtDurationUs = (uint32_t)dt;
    return ok;
  }
};
