#pragma once

#include <Arduino.h>
#include <driver/rmt_tx.h>
#include <driver/rmt_encoder.h>
#include <soc/soc_caps.h>
#include "config.h"

struct Ws2812Timings {
  rmt_symbol_word_t bit0;
  rmt_symbol_word_t bit1;
  rmt_symbol_word_t reset;
};

// DRAM-resident timings for 20 MHz RMT clock (50 ns per tick)
// Compatible with WS2812B, WS2811, WS2813, WS2815, SK6812 (RGB & RGBW)
static Ws2812Timings g_ws2812Timings;

static inline rmt_symbol_word_t makeRmtSymbol(uint16_t d0, uint16_t l0, uint16_t d1, uint16_t l1) {
  rmt_symbol_word_t sym = {};
  sym.duration0 = d0;
  sym.level0 = l0;
  sym.duration1 = d1;
  sym.level1 = l1;
  return sym;
}

static inline void initWs2812Timings() {
  g_ws2812Timings.bit0  = makeRmtSymbol(7, 1, 17, 0);     // 350 ns HIGH, 850 ns LOW
  g_ws2812Timings.bit1  = makeRmtSymbol(16, 1, 8, 0);     // 800 ns HIGH, 400 ns LOW
  g_ws2812Timings.reset = makeRmtSymbol(3000, 0, 3000, 0); // 300 us LOW latch pulse
}

static size_t IRAM_ATTR ws2812EncodeCallback(
    const void* data,
    size_t data_size,
    size_t symbols_written,
    size_t symbols_free,
    rmt_symbol_word_t* symbols,
    bool* done,
    void* arg) {
  const Ws2812Timings* t = static_cast<const Ws2812Timings*>(arg);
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

  // All data bytes already encoded; emit final reset pulse
  if (symbols_free >= 1) {
    symbols[0] = t->reset;
    *done = true;
    return 1;
  }
  return 0;
}

class MultiStripLedDriver {
 public:
  MultiStripLedDriver() : _activeCount(0), _maxBrightness(255) {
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
  }

  bool begin(const NodeConfig& cfg) {
    end();
    initWs2812Timings();
    _maxBrightness = cfg.maxBrightness;

    for (int i = 0; i < cfg.stripCount && i < MAX_STRIPS; i++) {
      const StripConfig& sc = cfg.strips[i];
      if (!sc.enabled || sc.count == 0) continue;

      size_t bpp = sc.rgbw ? 4 : 3;
      size_t wireLen = (size_t)sc.count * bpp;

      rmt_tx_channel_config_t txCfg = {};
      txCfg.gpio_num = static_cast<gpio_num_t>(sc.pin);
      txCfg.clk_src = RMT_CLK_SRC_DEFAULT;
      txCfg.resolution_hz = 20000000;  // 20 MHz -> 50 ns ticks
      txCfg.mem_block_symbols = SOC_RMT_MEM_WORDS_PER_CHANNEL;
      txCfg.trans_queue_depth = 2;
      txCfg.intr_priority = 0;
      txCfg.flags.invert_out = 0;
      txCfg.flags.with_dma = 0;

      rmt_channel_handle_t chan = nullptr;
      esp_err_t err = rmt_new_tx_channel(&txCfg, &chan);
      if (err != ESP_OK) {
        Serial.printf("[LED] Failed to create RMT channel for strip %d (GPIO %d): err=%d\n",
                      i, sc.pin, (int)err);
        continue;
      }

      rmt_simple_encoder_config_t encCfg = {};
      encCfg.callback = ws2812EncodeCallback;
      encCfg.arg = &g_ws2812Timings;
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

      _channels[_activeCount].active = true;
      _channels[_activeCount].cfg = sc;
      _channels[_activeCount].chan = chan;
      _channels[_activeCount].encoder = enc;
      _channels[_activeCount].wireBuf = buf;
      _channels[_activeCount].wireLen = wireLen;
      _activeCount++;

      Serial.printf("[LED] Strip %d ready: GPIO %d, %u LEDs (%s%s), ch_offset=%u%s\n",
                    _activeCount - 1, sc.pin, sc.count, colorOrderName(sc.colorOrder),
                    sc.rgbw ? "W" : "", sc.startChannel, sc.reversed ? " [REV]" : "");
    }

    // Clear all strips on init
    clear();
    return _activeCount > 0;
  }

  void setMaxBrightness(uint8_t maxBri) {
    _maxBrightness = maxBri;
  }

  void clear() {
    for (int s = 0; s < _activeCount; s++) {
      memset(_channels[s].wireBuf, 0, _channels[s].wireLen);
    }
    transmitAll();
  }

  // Output solid RGB color across all configured strips (used for Identify / boot flash)
  void fillSolid(uint8_t r, uint8_t g, uint8_t b, uint8_t w = 0) {
    uint16_t scale = _maxBrightness;
    uint8_t sr = (uint8_t)(((uint16_t)r * scale) >> 8);
    uint8_t sg = (uint8_t)(((uint16_t)g * scale) >> 8);
    uint8_t sb = (uint8_t)(((uint16_t)b * scale) >> 8);
    uint8_t sw = (uint8_t)(((uint16_t)w * scale) >> 8);

    for (int s = 0; s < _activeCount; s++) {
      StripChannel& ch = _channels[s];
      size_t bpp = ch.cfg.rgbw ? 4 : 3;
      for (uint16_t p = 0; p < ch.cfg.count; p++) {
        writePixel(ch.wireBuf + (size_t)p * bpp, ch.cfg.colorOrder, ch.cfg.rgbw, sr, sg, sb, sw);
      }
    }
    transmitAll();
  }

  // Show a raw DDP channel buffer across all configured strips in parallel hardware RMT
  void showFrame(const uint8_t* frameData, size_t frameLen) {
    uint16_t scale = _maxBrightness;
    bool applyScale = (scale < 255);

    for (int s = 0; s < _activeCount; s++) {
      StripChannel& ch = _channels[s];
      size_t bpp = ch.cfg.rgbw ? 4 : 3;
      uint32_t base = ch.cfg.startChannel;

      for (uint16_t p = 0; p < ch.cfg.count; p++) {
        uint16_t dstIdx = ch.cfg.reversed ? (ch.cfg.count - 1 - p) : p;
        size_t srcOff = base + (size_t)p * bpp;

        uint8_t r = 0, g = 0, b = 0, w = 0;
        if (srcOff + 2 < frameLen) {
          r = frameData[srcOff];
          g = frameData[srcOff + 1];
          b = frameData[srcOff + 2];
          if (ch.cfg.rgbw && (srcOff + 3 < frameLen)) {
            w = frameData[srcOff + 3];
          }
        }
        if (applyScale) {
          r = (uint8_t)(((uint16_t)r * scale) >> 8);
          g = (uint8_t)(((uint16_t)g * scale) >> 8);
          b = (uint8_t)(((uint16_t)b * scale) >> 8);
          if (ch.cfg.rgbw) w = (uint8_t)(((uint16_t)w * scale) >> 8);
        }
        writePixel(ch.wireBuf + (size_t)dstIdx * bpp, ch.cfg.colorOrder, ch.cfg.rgbw, r, g, b, w);
      }
    }

    transmitAll();
  }

  int activeStripCount() const { return _activeCount; }

 private:
  struct StripChannel {
    bool active;
    StripConfig cfg;
    rmt_channel_handle_t chan;
    rmt_encoder_handle_t encoder;
    uint8_t* wireBuf;
    size_t wireLen;
  };

  StripChannel _channels[MAX_STRIPS];
  int _activeCount;
  uint8_t _maxBrightness;

  static inline void writePixel(uint8_t* dst, uint8_t order, bool rgbw,
                                uint8_t r, uint8_t g, uint8_t b, uint8_t w) {
    switch (order) {
      case ORDER_GRB: dst[0] = g; dst[1] = r; dst[2] = b; break;
      case ORDER_RGB: dst[0] = r; dst[1] = g; dst[2] = b; break;
      case ORDER_BRG: dst[0] = b; dst[1] = r; dst[2] = g; break;
      case ORDER_RBG: dst[0] = r; dst[1] = b; dst[2] = g; break;
      case ORDER_GBR: dst[0] = g; dst[1] = b; dst[2] = r; break;
      case ORDER_BGR: dst[0] = b; dst[1] = g; dst[2] = r; break;
      default:        dst[0] = g; dst[1] = r; dst[2] = b; break;
    }
    if (rgbw) dst[3] = w;
  }

  void transmitAll() {
    if (_activeCount == 0) return;
    rmt_transmit_config_t txCfg = {};
    txCfg.loop_count = 0;
    txCfg.flags.eot_level = 0;

    // Launch all strips in parallel across hardware RMT channels
    for (int s = 0; s < _activeCount; s++) {
      rmt_transmit(_channels[s].chan, _channels[s].encoder,
                   _channels[s].wireBuf, _channels[s].wireLen, &txCfg);
    }
    // Wait until all channels finish before wireBuf can be modified by next frame
    for (int s = 0; s < _activeCount; s++) {
      rmt_tx_wait_all_done(_channels[s].chan, 200);
    }
  }
};
