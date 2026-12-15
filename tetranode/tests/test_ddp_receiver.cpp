// Host-side C++ simulation test for the REAL tetranode/esp32/ddp_receiver.h firmware!
// Compile & run (Linux/WSL):
//   g++ -std=c++17 -O2 -Wall -Wextra -DTETRA_HOST_TEST -I../esp32 test_ddp_receiver.cpp -o /tmp/test_ddp_receiver && /tmp/test_ddp_receiver

#include <cassert>
#include <cerrno>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <fcntl.h>
#include <netinet/in.h>
#include <sys/socket.h>
#include <unistd.h>
#include <vector>

// Minimal ESP32 / FreeRTOS / Arduino shims for host simulation of ddp_receiver.h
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

struct _FakeSerial {
  template <typename... Args>
  void printf(const char*, Args...) {}
  void println(const char*) {}
};
static _FakeSerial Serial;

class TetraSecurity {
 public:
  bool requiresAuth() const { return false; }
  bool unwrapSecureDdp(uint8_t*, size_t, const uint8_t*&, size_t&) { return false; }
  void recordPlaintextDdpRejected() {}
};

#include "ddp_receiver.h"

static std::vector<uint8_t> makeDdpPacket(
    uint32_t targetMs,
    uint32_t offset,
    const uint8_t* payload,
    uint16_t dataLen,
    bool push) {
  std::vector<uint8_t> pkt(14 + dataLen, 0);
  pkt[0] = DDP_FLAG1_VER1 | DDP_FLAG1_TIMECODE | (push ? DDP_FLAG1_PUSH : 0);
  pkt[1] = 0;
  pkt[2] = 1;
  pkt[3] = 1;
  pkt[4] = (uint8_t)((offset >> 24) & 0xFF);
  pkt[5] = (uint8_t)((offset >> 16) & 0xFF);
  pkt[6] = (uint8_t)((offset >> 8) & 0xFF);
  pkt[7] = (uint8_t)(offset & 0xFF);
  pkt[8] = (uint8_t)((dataLen >> 8) & 0xFF);
  pkt[9] = (uint8_t)(dataLen & 0xFF);
  pkt[10] = (uint8_t)((targetMs >> 24) & 0xFF);
  pkt[11] = (uint8_t)((targetMs >> 16) & 0xFF);
  pkt[12] = (uint8_t)((targetMs >> 8) & 0xFF);
  pkt[13] = (uint8_t)(targetMs & 0xFF);
  if (dataLen > 0 && payload) {
    memcpy(pkt.data() + 14, payload, dataLen);
  }
  return pkt;
}

static void sendFullFrame(DdpReceiver& rx, uint32_t targetMs, const std::vector<uint8_t>& frame, uint32_t currentPiMs) {
  const size_t chunkMax = 1440;
  size_t off = 0;
  while (off < frame.size()) {
    size_t len = frame.size() - off;
    if (len > chunkMax) len = chunkMax;
    bool push = (off + len >= frame.size());
    auto pkt = makeDdpPacket(targetMs, (uint32_t)off, frame.data() + off, (uint16_t)len, push);
    rx.processPacket(pkt.data(), pkt.size(), currentPiMs, true);
    off += len;
  }
}

static void testFragmentRejectionAndReassembly() {
  DdpReceiver rx;
  assert(rx.begin(3600));
  rx.setInterpEnabled(false);

  // 1. Seed a complete frame filled with 0xAA at t=100ms
  std::vector<uint8_t> f1(3600, 0xAA);
  sendFullFrame(rx, 100, f1, 0);
  auto st0 = rx.getStats();
  assert(st0.rxFrames == 1 && st0.framesIncomplete == 0);

  // 2. Drop packet 0 (0..1439); send packets 1 & 2 (1440..2879, 2880..3599 PUSH) at t=120ms -> MUST NOT COMMIT!
  std::vector<uint8_t> f2(3600, 0x55);
  auto p1 = makeDdpPacket(120, 1440, f2.data() + 1440, 1440, false);
  auto p2 = makeDdpPacket(120, 2880, f2.data() + 2880, 720, true);
  rx.processPacket(p1.data(), p1.size(), 10, true);
  rx.processPacket(p2.data(), p2.size(), 10, true);
  assert(rx.getStats().rxFrames == 1);  // Torn frame NEVER committed!

  // 3. Drop middle packet (1440..2879); send packet 0 & packet 2 PUSH at t=140ms -> MUST NOT COMMIT!
  auto p0 = makeDdpPacket(140, 0, f2.data(), 1440, false);
  auto p2b = makeDdpPacket(140, 2880, f2.data() + 2880, 720, true);
  rx.processPacket(p0.data(), p0.size(), 20, true);
  rx.processPacket(p2b.data(), p2b.size(), 20, true);
  assert(rx.getStats().rxFrames == 1);

  // 4. Truncated early PUSH (only 0..1439 with PUSH for a 3600-ch node) -> MUST NOT COMMIT!
  auto pTrunc = makeDdpPacket(160, 0, f2.data(), 1440, true);
  rx.processPacket(pTrunc.data(), pTrunc.size(), 30, true);
  assert(rx.getStats().rxFrames == 1);

  // 5. Out-of-order + duplicate fragments INCLUDING PUSH arriving BEFORE middle fragment! -> MUST ACCEPT!
  std::vector<uint8_t> f3(3600, 0x77);
  auto q2 = makeDdpPacket(200, 2880, f3.data() + 2880, 720, true);   // PUSH arrives FIRST!
  auto q0 = makeDdpPacket(200, 0, f3.data(), 1440, false);
  auto q1 = makeDdpPacket(200, 1440, f3.data() + 1440, 1440, false); // Last missing fragment completes frame!
  rx.processPacket(q2.data(), q2.size(), 40, true);
  rx.processPacket(q0.data(), q0.size(), 40, true);
  rx.processPacket(q0.data(), q0.size(), 40, true);  // duplicate
  rx.processPacket(q1.data(), q1.size(), 40, true);
  auto st4 = rx.getStats();
  assert(st4.rxFrames == 2 && st4.framesIncomplete >= 1);

  // Pop frame 1 (t=100ms -> all 0xAA) and frame 3 (t=200ms -> all 0x77); frame 2 (0x55) must NEVER appear!
  // Advancing popDueFrame past t=120, 140, 160ms expires all 3 incomplete slots -> framesIncomplete == 3!
  std::vector<uint8_t> out(3600, 0);
  int32_t waitUs = 0, errUs = 0;
  uint32_t outTs = 0;
  bool hasTs = false, isInterp = false;
  assert(rx.popDueFrame(100000, true, 0, out.data(), out.size(), waitUs, outTs, hasTs, errUs, isInterp));
  assert(outTs == 100 && out[0] == 0xAA && out[3599] == 0xAA);
  assert(!rx.popDueFrame(150000, true, 0, out.data(), out.size(), waitUs, outTs, hasTs, errUs, isInterp));
  assert(rx.popDueFrame(200000, true, 0, out.data(), out.size(), waitUs, outTs, hasTs, errUs, isInterp));
  assert(outTs == 200 && out[0] == 0x77 && out[3599] == 0x77);
  assert(rx.getStats().framesIncomplete == 3);

  // 6. Small controller (< 64 channels, e.g. 30 channels = 10 RGB LEDs) accepts exact 30-byte PUSH frame!
  DdpReceiver rxSmall;
  assert(rxSmall.begin(30));
  std::vector<uint8_t> fSmall(30, 0xCC);
  sendFullFrame(rxSmall, 50, fSmall, 0);
  auto stSmall = rxSmall.getStats();
  assert(stSmall.rxFrames == 1 && stSmall.framesIncomplete == 0);
}

static void testHighFpsOverflowNoStarvationAndSafeLookahead() {
  // Astra's exact 3,600-ch / 100 FPS / 3s simulation:
  // buf_cap = 73728 / 3600 = 20 slots!
  // Case A: Overrun lookahead (250ms = 25 frames > 20 slots) MUST NOT stall to 0 frames!
  {
    DdpReceiver rx;
    assert(rx.begin(3600));
    rx.setInterpEnabled(false);
    auto stInit = rx.getStats();
    assert(stInit.bufCapacity == 20);

    std::vector<uint8_t> frame(3600, 0x42);
    std::vector<uint8_t> out(3600, 0);
    int displayed = 0;
    for (int i = 0; i < 300; i++) {
      uint32_t nowMs = (uint32_t)(i * 10);
      g_sim_us = (int64_t)nowMs * 1000LL;
      // Sender fires 250ms ahead (25 frames > 20 slots!)
      sendFullFrame(rx, nowMs + 250, frame, nowMs);
      int32_t waitUs = 0, errUs = 0;
      uint32_t outTs = 0;
      bool hasTs = false, isInterp = false;
      if (rx.popDueFrame(g_sim_us, true, 0, out.data(), out.size(), waitUs, outTs, hasTs, errUs, isInterp)) {
        rx.recordTxResult(true, outTs, true, errUs, false);
        displayed++;
      }
    }
    auto st = rx.getStats();
    // Previously this displayed 0 frames (100% starvation cascade)! Now near-term frames play smoothly!
    assert(displayed >= 180);
    assert(st.droppedFull > 0);
    std::printf("  Overrun 100Hz/250ms (cap=20): displayed=%d, droppedFull=%u (NO starvation!)\n",
                displayed, st.droppedFull);
  }

  // Case B: Safe capacity-aware lookahead (150ms = 15 frames < 20 slots) -> ZERO overflow drops!
  {
    DdpReceiver rx;
    assert(rx.begin(3600));
    rx.setInterpEnabled(false);

    std::vector<uint8_t> frame(3600, 0x42);
    std::vector<uint8_t> out(3600, 0);
    int displayed = 0;
    for (int i = 0; i < 300; i++) {
      uint32_t nowMs = (uint32_t)(i * 10);
      g_sim_us = (int64_t)nowMs * 1000LL;
      sendFullFrame(rx, nowMs + 150, frame, nowMs);
      int32_t waitUs = 0, errUs = 0;
      uint32_t outTs = 0;
      bool hasTs = false, isInterp = false;
      if (rx.popDueFrame(g_sim_us, true, 0, out.data(), out.size(), waitUs, outTs, hasTs, errUs, isInterp)) {
        rx.recordTxResult(true, outTs, true, errUs, false);
        displayed++;
      }
    }
    auto st = rx.getStats();
    assert(st.droppedFull == 0);
    assert(displayed >= 285);
    std::printf("  Safe    100Hz/150ms (cap=20): displayed=%d, droppedFull=%u (ZERO drops!)\n",
                displayed, st.droppedFull);
  }
}

static void testImmediatePushClearsStaleQueuedFrames() {
  DdpReceiver rx;
  assert(rx.begin(12));
  rx.setInterpEnabled(false);

  // Queue 5 future timestamped frames (frames 30..34 with red bytes 30..34 at t=1001..1101 ms)
  for (int k = 0; k < 5; k++) {
    std::vector<uint8_t> f(12, 0);
    f[0] = (uint8_t)(30 + k);
    sendFullFrame(rx, (uint32_t)(1001 + k * 25), f, 950);
  }
  assert(rx.getStats().bufDepth == 5);

  // Send immediate (non-timestamped) pause-seek frame 120 at t=997ms!
  std::vector<uint8_t> immPkt(10 + 12, 0);
  immPkt[0] = DDP_FLAG1_VER1 | DDP_FLAG1_PUSH;
  immPkt[2] = 1;
  immPkt[3] = 1;
  immPkt[9] = 12;
  immPkt[10] = 120;
  rx.processPacket(immPkt.data(), immPkt.size(), 997, true);

  // Stale timestamped slots MUST be flushed immediately!
  assert(rx.getStats().bufDepth == 0);

  std::vector<uint8_t> out(12, 0);
  int32_t waitUs = 0, errUs = 0;
  uint32_t outTs = 0;
  bool hasTs = false, isInterp = false;
  assert(rx.popDueFrame(997000, true, 0, out.data(), out.size(), waitUs, outTs, hasTs, errUs, isInterp));
  assert(out[0] == 120 && !hasTs);

  // Advancing across 1001..1150ms MUST NOT emit any stale queued frames 30..34!
  for (int64_t tUs = 1001000; tUs <= 1150000; tUs += 10000) {
    assert(!rx.popDueFrame(tUs, true, 0, out.data(), out.size(), waitUs, outTs, hasTs, errUs, isInterp));
  }
}

static void testInterpolationOrderedDithering() {
  DdpReceiver rx;
  assert(rx.begin(12));
  rx.setInterpEnabled(true);

  // Frame A at t=100ms: pixel 0 = (0, 0, 255); Frame B at t=150ms (20 Hz): pixel 0 = (1, 0, 255)
  std::vector<uint8_t> fA(12, 0);
  std::vector<uint8_t> fB(12, 0);
  fA[2] = 255;
  fB[0] = 1;
  fB[2] = 255;
  sendFullFrame(rx, 100, fA, 50);
  sendFullFrame(rx, 150, fB, 50);

  std::vector<uint8_t> out(12, 0);
  int32_t waitUs = 0, errUs = 0;
  uint32_t outTs = 0;
  bool hasTs = false, isInterp = false;

  // Pop real Frame A at t=100ms
  assert(rx.popDueFrame(100000, true, 300, out.data(), out.size(), waitUs, outTs, hasTs, errUs, isInterp));
  assert(hasTs && !isInterp && out[0] == 0 && out[1] == 0 && out[2] == 255);

  // Step through interpolated sub-frames between 100ms and 150ms:
  // ch 0 transitions smoothly 0 -> 1 via dithered pulses; ch 1 (0->0) stays strictly 0; ch 2 (255->255) stays 255!
  int interpCount = 0;
  int onesSeen = 0;
  int zerosSeen = 0;
  for (int64_t tUs = 101000; tUs < 149000; tUs += 1000) {
    if (rx.popDueFrame(tUs, true, 300, out.data(), out.size(), waitUs, outTs, hasTs, errUs, isInterp)) {
      rx.recordTxResult(true, outTs, hasTs, errUs, isInterp);
      assert(isInterp);
      assert(out[1] == 0);    // 0 -> 0 MUST never sparkle!
      assert(out[2] == 255);  // 255 -> 255 MUST never droop!
      assert(out[0] <= 1);
      if (out[0] == 1) onesSeen++;
      else zerosSeen++;
      interpCount++;
    }
  }
  assert(interpCount >= 8 && onesSeen >= 2 && zerosSeen >= 2);
}

int main() {
  testFragmentRejectionAndReassembly();
  testHighFpsOverflowNoStarvationAndSafeLookahead();
  testImmediatePushClearsStaleQueuedFrames();
  testInterpolationOrderedDithering();
  std::printf("tetranode/tests/test_ddp_receiver.cpp OK (ALL C++ assertions passed)\n");
  return 0;
}
