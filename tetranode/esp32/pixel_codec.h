#pragma once

#include <stddef.h>
#include <stdint.h>

enum ColorOrder : uint8_t {
  ORDER_GRB = 0,  // Default for WS2812B / SK6812 / FW1906
  ORDER_RGB = 1,
  ORDER_BRG = 2,
  ORDER_RBG = 3,
  ORDER_GBR = 4,
  ORDER_BGR = 5
};

// Supported addressable strip protocols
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

static inline void tetraOrderRgb(uint8_t order, uint8_t r, uint8_t g, uint8_t b,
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

static inline void tetraWritePixel(uint8_t* dst, uint8_t stripType, uint8_t order, uint8_t swapWhite,
                                   uint8_t r, uint8_t g, uint8_t b, uint8_t ww, uint8_t cw) {
  uint8_t c0, c1, c2;
  tetraOrderRgb(order, r, g, b, c0, c1, c2);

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
      // FW1906 / WS2811 RGBCCT 6-byte IC (NeoGrbcwxFeature):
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
