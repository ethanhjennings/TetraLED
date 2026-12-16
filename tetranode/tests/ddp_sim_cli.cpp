// Lightweight host-side C++ end-to-end wire simulator CLI compiling the REAL TetraNode
// `ddp_receiver.h` + `pixel_codec.h` (identical to ESP32 firmware LedDriver color ordering).
//
// Build (Linux/Pi/WSL):
//   g++ -std=c++17 -O2 -Wall -Wextra -DTETRA_HOST_TEST -I../esp32 ddp_sim_cli.cpp -o /tmp/ddp_sim_cli
//
// Line-oriented stdin protocol:
//   INIT <frame_bytes> <strip_type> <color_order> <swap_white> <wire_time_us> <interp_enabled>
//   PKT <arrival_us> <hex_ddp_bytes>
//   TICK <now_us>
//   STATS

#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <fcntl.h>
#include <iostream>
#include <netinet/in.h>
#include <sstream>
#include <string>
#include <sys/socket.h>
#include <unistd.h>
#include <vector>

#define MAX_TOTAL_CHANNELS 6144
#define TSDP_MAGIC_0 0x54
#define TSDP_MAGIC_1 0x53

typedef int* SemaphoreHandle_t;
#define pdTRUE 1
#define portMAX_DELAY 0xFFFFFFFFU
static inline uint32_t pdMS_TO_TICKS(uint32_t ms) { return ms; }
static inline SemaphoreHandle_t xSemaphoreCreateMutex() { return new int(1); }
static inline void vSemaphoreDelete(SemaphoreHandle_t m) { delete m; }
static inline int xSemaphoreTake(SemaphoreHandle_t, uint32_t) { return pdTRUE; }
static inline void xSemaphoreGive(SemaphoreHandle_t) {}

static int64_t g_sim_us = 0;
static inline int64_t esp_timer_get_time() { return g_sim_us; }

struct _SimSerial {
  template <typename... Args>
  void printf(const char*, Args...) {}
  void println(const char*) {}
};
static _SimSerial Serial;

class TetraSecurity {
 public:
  bool requiresAuth() const { return false; }
  bool unwrapSecureDdp(uint8_t*, size_t, const uint8_t*&, size_t&) { return false; }
  void recordPlaintextDdpRejected() {}
};

#include "ddp_receiver.h"
#include "pixel_codec.h"

static bool hexToBytes(const std::string& hex, std::vector<uint8_t>& out) {
  if (hex.size() % 2 != 0) return false;
  out.resize(hex.size() / 2);
  for (size_t i = 0; i < out.size(); i++) {
    auto nib = [](char c) -> int {
      if (c >= '0' && c <= '9') return c - '0';
      if (c >= 'a' && c <= 'f') return c - 'a' + 10;
      if (c >= 'A' && c <= 'F') return c - 'A' + 10;
      return -1;
    };
    int hi = nib(hex[2 * i]);
    int lo = nib(hex[2 * i + 1]);
    if (hi < 0 || lo < 0) return false;
    out[i] = (uint8_t)((hi << 4) | lo);
  }
  return true;
}

static std::string bytesToHex(const uint8_t* data, size_t n) {
  static const char kHex[] = "0123456789abcdef";
  std::string out;
  out.resize(n * 2);
  for (size_t i = 0; i < n; i++) {
    out[2 * i] = kHex[(data[i] >> 4) & 0x0F];
    out[2 * i + 1] = kHex[data[i] & 0x0F];
  }
  return out;
}

int main() {
  std::ios::sync_with_stdio(false);
  std::cin.tie(nullptr);

  DdpReceiver rx;
  size_t frameBytes = 0;
  uint8_t stripType = STRIP_WS281X;
  uint8_t colorOrder = ORDER_GRB;
  uint8_t swapWhite = SWAP_NONE;
  uint32_t wireTimeUs = 0;
  std::vector<uint8_t> outBuf;
  std::vector<uint8_t> wirePx;

  std::string line;
  while (std::getline(std::cin, line)) {
    if (line.empty()) continue;
    std::istringstream iss(line);
    std::string cmd;
    iss >> cmd;
    if (cmd == "INIT") {
      size_t fb = 0;
      int st = 0, co = 0, sw = 0, interp = 0, tdither = 0, wdither = 0;
      uint32_t wt = 0;
      iss >> fb >> st >> co >> sw >> wt >> interp;
      if (!(iss >> tdither)) tdither = 0;
      if (!(iss >> wdither)) wdither = 0;
      frameBytes = fb;
      stripType = (uint8_t)st;
      colorOrder = (uint8_t)co;
      swapWhite = (uint8_t)sw;
      wireTimeUs = wt;
      if (!rx.begin(frameBytes)) {
        std::cout << "ERR init_failed\n";
        return 1;
      }
      rx.setInterpEnabled(interp != 0);
      rx.setTemporalDither(tdither != 0);
      rx.setWhiteDither(wdither != 0);
      uint8_t ddpBpp = (uint8_t)stripDdpChannels(stripType);
      if (ddpBpp >= 3) {
        rx.markWhiteChannelRange(0, frameBytes / ddpBpp, ddpBpp, stripType == STRIP_WS2812_WWA);
      }
      outBuf.assign(frameBytes, 0);
      wirePx.assign(stripWireBytes(stripType), 0);
      std::cout << "OK cap=" << rx.getStats().bufCapacity << "\n";
    } else if (cmd == "PKT") {
      int64_t arrUs = 0;
      std::string hex;
      iss >> arrUs >> hex;
      std::vector<uint8_t> pkt;
      if (!hexToBytes(hex, pkt)) {
        std::cout << "ERR bad_hex\n";
        return 1;
      }
      g_sim_us = arrUs;
      uint32_t arrMs = (uint32_t)(arrUs / 1000LL);
      rx.processPacket(pkt.data(), pkt.size(), arrMs, true);
    } else if (cmd == "TICK") {
      int64_t nowUs = 0;
      iss >> nowUs;
      g_sim_us = nowUs;
      int32_t waitUs = 0, errUs = 0;
      uint32_t outTs = 0;
      bool hasTs = false, isInterp = false;
      if (rx.popDueFrame(nowUs, true, wireTimeUs, outBuf.data(), outBuf.size(),
                         waitUs, outTs, hasTs, errUs, isInterp)) {
        rx.recordTxResult(true, outTs, hasTs, errUs, isInterp);
        size_t ddpBpp = stripDdpChannels(stripType);
        size_t wireBpp = stripWireBytes(stripType);
        uint8_t r = (outBuf.size() > 0) ? outBuf[0] : 0;
        uint8_t g = (outBuf.size() > 1) ? outBuf[1] : 0;
        uint8_t b = (outBuf.size() > 2) ? outBuf[2] : 0;
        uint8_t ww = (ddpBpp >= 4 && outBuf.size() > 3) ? outBuf[3] : 0;
        uint8_t cw = (ddpBpp >= 5 && outBuf.size() > 4) ? outBuf[4] : 0;
        wirePx.assign(wireBpp, 0);
        tetraWritePixel(wirePx.data(), stripType, colorOrder, swapWhite, r, g, b, ww, cw);

        uint8_t maxByte = 0;
        for (uint8_t v : outBuf) {
          if (v > maxByte) maxByte = v;
        }
        size_t ddpShowLen = (ddpBpp < outBuf.size()) ? ddpBpp : outBuf.size();
        std::cout << "FRAME " << nowUs << " " << outTs << " " << (hasTs ? 1 : 0) << " "
                  << (isInterp ? 1 : 0) << " " << bytesToHex(outBuf.data(), ddpShowLen) << " "
                  << bytesToHex(wirePx.data(), wireBpp) << " " << (unsigned)maxByte << "\n";
      }
    } else if (cmd == "STATS") {
      auto st = rx.getStats();
      std::cout << "STATS"
                << " rx_packets=" << st.rxPackets
                << " rx_frames=" << st.rxFrames
                << " tx_frames=" << st.txFrames
                << " dropped_late=" << st.droppedLate
                << " dropped_full=" << st.droppedFull
                << " incomplete=" << st.framesIncomplete
                << " superseded=" << st.framesSuperseded
                << " buf_cap=" << st.bufCapacity
                << " buf_depth=" << st.bufDepth << "\n";
    }
  }
  return 0;
}
