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
        rx.recordTxResult(true, true, outTs, errUs, false);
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
        rx.recordTxResult(true, true, outTs, errUs, false);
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

static std::vector<uint8_t> makeImmDdpPacket(
    uint32_t offset,
    const uint8_t* payload,
    uint16_t dataLen,
    bool push) {
  std::vector<uint8_t> pkt(10 + dataLen, 0);
  pkt[0] = DDP_FLAG1_VER1 | (push ? DDP_FLAG1_PUSH : 0);
  pkt[1] = 0;
  pkt[2] = 1;
  pkt[3] = 1;
  pkt[4] = (uint8_t)((offset >> 24) & 0xFF);
  pkt[5] = (uint8_t)((offset >> 16) & 0xFF);
  pkt[6] = (uint8_t)((offset >> 8) & 0xFF);
  pkt[7] = (uint8_t)(offset & 0xFF);
  pkt[8] = (uint8_t)((dataLen >> 8) & 0xFF);
  pkt[9] = (uint8_t)(dataLen & 0xFF);
  if (dataLen > 0 && payload) {
    memcpy(pkt.data() + 10, payload, dataLen);
  }
  return pkt;
}

static void testImmediateFragmentCoverageAndPartialUpdates() {
  DdpReceiver rx;
  assert(rx.begin(3600));
  rx.setInterpEnabled(false);

  // 1. Send complete 3-packet immediate frame filled with 0x10
  std::vector<uint8_t> f1(3600, 0x10);
  for (size_t off = 0; off < 3600; off += 1440) {
    size_t len = (off + 1440 <= 3600) ? 1440 : (3600 - off);
    bool push = (off + len >= 3600);
    auto p = makeImmDdpPacket((uint32_t)off, f1.data() + off, (uint16_t)len, push);
    rx.processPacket(p.data(), p.size(), 100, true);
  }
  std::vector<uint8_t> out(3600, 0);
  int32_t waitUs = 0, errUs = 0;
  uint32_t outTs = 0;
  bool hasTs = false, isInterp = false;
  assert(rx.popDueFrame(100000, true, 0, out.data(), out.size(), waitUs, outTs, hasTs, errUs, isInterp));
  assert(!hasTs && out[0] == 0x10 && out[1800] == 0x10 && out[3599] == 0x10);
  assert(rx.getStats().framesIncomplete == 0);

  // 2. Drop middle packet [1440..2880) of Frame 2 (0x20) -> MUST REJECT & count incomplete (NO 20/10/20 tear!)
  std::vector<uint8_t> f2(3600, 0x20);
  auto p1 = makeImmDdpPacket(0, f2.data(), 1440, false);
  auto p3 = makeImmDdpPacket(2880, f2.data() + 2880, 720, true);
  rx.processPacket(p1.data(), p1.size(), 110, true);
  rx.processPacket(p3.data(), p3.size(), 110, true);
  assert(!rx.popDueFrame(110000, true, 0, out.data(), out.size(), waitUs, outTs, hasTs, errUs, isInterp));
  assert(rx.getStats().framesIncomplete == 1);

  // 3. Drop first packet [0..1440) of Frame 3 -> MUST REJECT & count incomplete!
  auto q2 = makeImmDdpPacket(1440, f2.data() + 1440, 1440, false);
  auto q3 = makeImmDdpPacket(2880, f2.data() + 2880, 720, true);
  rx.processPacket(q2.data(), q2.size(), 120, true);
  rx.processPacket(q3.data(), q3.size(), 120, true);
  assert(!rx.popDueFrame(120000, true, 0, out.data(), out.size(), waitUs, outTs, hasTs, errUs, isInterp));
  assert(rx.getStats().framesIncomplete == 2);

  // 4. Legitimate single-packet partial immediate update [30..60) = 0x55 -> MUST succeed & preserve other bytes!
  std::vector<uint8_t> part(30, 0x55);
  auto pp = makeImmDdpPacket(30, part.data(), 30, true);
  rx.processPacket(pp.data(), pp.size(), 130, true);
  assert(rx.popDueFrame(130000, true, 0, out.data(), out.size(), waitUs, outTs, hasTs, errUs, isInterp));
  assert(out[0] == 0x10 && out[30] == 0x55 && out[59] == 0x55 && out[60] == 0x10 && out[1800] == 0x10);
  assert(rx.getStats().framesIncomplete == 2);
}

static void testInterpolationOrderedDithering() {
  // 1. Default temporalDither=false: 0 -> 1 interpolation at >=100 Hz MUST be strictly monotonic (NO 0->1->0->1 flicker!)
  {
    DdpReceiver rxNoDith;
    assert(rxNoDith.begin(15));
    rxNoDith.setInterpEnabled(true);
    assert(!rxNoDith.temporalDither() && !rxNoDith.whiteDither());

    std::vector<uint8_t> fA(15, 0), fB(15, 0);
    fA[2] = 255;
    fB[0] = 1;
    fB[2] = 255;
    sendFullFrame(rxNoDith, 100, fA, 50);
    sendFullFrame(rxNoDith, 150, fB, 50);

    std::vector<uint8_t> out(15, 0);
    int32_t waitUs = 0, errUs = 0;
    uint32_t outTs = 0;
    bool hasTs = false, isInterp = false;
    assert(rxNoDith.popDueFrame(100000, true, 300, out.data(), out.size(), waitUs, outTs, hasTs, errUs, isInterp));
    assert(out[0] == 0);

    uint8_t prev0 = 0;
    int seenOne = 0;
    for (int64_t tUs = 101000; tUs < 149000; tUs += 1000) {
      if (rxNoDith.popDueFrame(tUs, true, 300, out.data(), out.size(), waitUs, outTs, hasTs, errUs, isInterp)) {
        rxNoDith.recordTxResult(true, hasTs, outTs, errUs, isInterp);
        assert(out[0] >= prev0);  // Strictly monotonic: NEVER drops 1 -> 0 when temporalDither=false!
        prev0 = out[0];
        if (out[0] == 1) seenOne++;
      }
    }
    assert(seenOne >= 2);
  }

  // 2. temporalDither=true, whiteDither=false on 5-ch RGBCCT strip:
  //    RGB ch0 dithers smoothly while dedicated WW ch3 stays strictly monotonic (zero white shimmer)!
  DdpReceiver rx;
  assert(rx.begin(15));  // 3 RGBCCT pixels (5 ch/LED)
  rx.setInterpEnabled(true);
  rx.setTemporalDither(true);
  rx.setWhiteDither(false);
  rx.markWhiteChannelRange(0, 3, 5, false);

  std::vector<uint8_t> fA(15, 0);
  std::vector<uint8_t> fB(15, 0);
  fA[2] = 255;
  fB[0] = 1;  // RGB red: 0 -> 1 (should dither!)
  fB[2] = 255;
  fB[3] = 1;  // WW channel: 0 -> 1 (whiteDither=false -> strictly monotonic!)
  sendFullFrame(rx, 100, fA, 50);
  sendFullFrame(rx, 150, fB, 50);

  std::vector<uint8_t> out(15, 0);
  int32_t waitUs = 0, errUs = 0;
  uint32_t outTs = 0;
  bool hasTs = false, isInterp = false;

  assert(rx.popDueFrame(100000, true, 300, out.data(), out.size(), waitUs, outTs, hasTs, errUs, isInterp));
  assert(hasTs && !isInterp && out[0] == 0 && out[1] == 0 && out[2] == 255 && out[3] == 0);

  int interpCount = 0;
  int onesSeen = 0;
  int zerosSeen = 0;
  int rgbOscillations = 0;
  uint8_t prevRgb0 = 0;
  uint8_t prevWw = 0;
  for (int64_t tUs = 101000; tUs < 149000; tUs += 1000) {
    if (rx.popDueFrame(tUs, true, 300, out.data(), out.size(), waitUs, outTs, hasTs, errUs, isInterp)) {
      rx.recordTxResult(true, hasTs, outTs, errUs, isInterp);
      assert(isInterp);
      assert(out[1] == 0);    // 0 -> 0 MUST never sparkle!
      assert(out[2] == 255);  // 255 -> 255 MUST never droop!
      assert(out[0] <= 1);
      assert(out[3] >= prevWw);  // WW channel MUST stay strictly monotonic when whiteDither=false!
      if (out[0] < prevRgb0) rgbOscillations++;
      prevRgb0 = out[0];
      prevWw = out[3];
      if (out[0] == 1) onesSeen++;
      else zerosSeen++;
      interpCount++;
    }
  }
  assert(interpCount >= 8 && onesSeen >= 2 && zerosSeen >= 2 && rgbOscillations >= 1);
}

static void testSupersededTimestampedFramesRejectedAndWrapSafe() {
  DdpReceiver rx;
  assert(rx.begin(15));
  rx.setInterpEnabled(false);

  std::vector<uint8_t> out(15, 0);
  int32_t waitUs = 0, errUs = 0;
  uint32_t outTs = 0;
  bool hasTs = false, isInterp = false;

  // 1. Reproduce 1025 -> delayed 1000 (still inside 120 ms late window) -> 1050
  std::vector<uint8_t> f1025(15, 0x25);
  std::vector<uint8_t> f1000(15, 0x10);
  std::vector<uint8_t> f1050(15, 0x50);
  sendFullFrame(rx, 1025, f1025, 1000);
  assert(rx.popDueFrame(1025000, true, 0, out.data(), out.size(), waitUs, outTs, hasTs, errUs, isInterp));
  assert(hasTs && outTs == 1025 && out[0] == 0x25);

  // Delayed 1000 and duplicate 1025 arrive at 1030 ms -> MUST be rejected as superseded
  sendFullFrame(rx, 1000, f1000, 1030);
  sendFullFrame(rx, 1025, f1025, 1030);
  assert(!rx.popDueFrame(1030000, true, 0, out.data(), out.size(), waitUs, outTs, hasTs, errUs, isInterp));
  auto st = rx.getStats();
  assert(st.framesSuperseded >= 2 && st.bufDepth == 0);

  // Newer 1050 still plays normally
  sendFullFrame(rx, 1050, f1050, 1035);
  assert(rx.popDueFrame(1050000, true, 0, out.data(), out.size(), waitUs, outTs, hasTs, errUs, isInterp));
  assert(hasTs && outTs == 1050 && out[0] == 0x50);

  // 2. Immediate frame flush resets lastFrameValid so an earlier timestamp after pause/seek is accepted
  std::vector<uint8_t> imm(10 + 15, 0);
  imm[0] = DDP_FLAG1_VER1 | DDP_FLAG1_PUSH;
  imm[2] = 1;
  imm[3] = 1;
  imm[9] = 15;
  std::memset(imm.data() + 10, 0x77, 15);
  rx.processPacket(imm.data(), imm.size(), 1060, true);
  assert(rx.popDueFrame(1060000, true, 0, out.data(), out.size(), waitUs, outTs, hasTs, errUs, isInterp));
  assert(!hasTs && out[0] == 0x77);

  sendFullFrame(rx, 1000, f1000, 990);
  assert(rx.popDueFrame(1000000, true, 0, out.data(), out.size(), waitUs, outTs, hasTs, errUs, isInterp));
  assert(hasTs && outTs == 1000 && out[0] == 0x10);

  // 3. 32-bit uint32_t timestamp wraparound: 0xFFFFFFF0 -> reject 0xFFFFFFE0 -> accept 0x00000005 -> reject 0xFFFFFFF0
  rx.clearQueue();
  const uint32_t tsPre = 0xFFFFFFF0U;
  const uint32_t tsOld = 0xFFFFFFE0U;
  const uint32_t tsPost = 0x00000005U;
  std::vector<uint8_t> fPre(15, 0xA1);
  std::vector<uint8_t> fOld(15, 0xA2);
  std::vector<uint8_t> fPost(15, 0xA3);
  sendFullFrame(rx, tsPre, fPre, tsPre - 10);
  assert(rx.popDueFrame((int64_t)tsPre * 1000LL, true, 0, out.data(), out.size(), waitUs, outTs, hasTs, errUs, isInterp));
  assert(hasTs && outTs == tsPre && out[0] == 0xA1);

  sendFullFrame(rx, tsOld, fOld, tsPre + 2);
  assert(!rx.popDueFrame((int64_t)(tsPre + 2) * 1000LL, true, 0, out.data(), out.size(), waitUs, outTs, hasTs, errUs, isInterp));

  sendFullFrame(rx, tsPost, fPost, tsPre + 5);
  int64_t wrappedNowUs = ((int64_t)0x100000000LL + (int64_t)tsPost) * 1000LL;
  assert(rx.popDueFrame(wrappedNowUs, true, 0, out.data(), out.size(), waitUs, outTs, hasTs, errUs, isInterp));
  assert(hasTs && outTs == tsPost && out[0] == 0xA3);

  sendFullFrame(rx, tsPre, fPre, tsPost + 5);
  assert(!rx.popDueFrame(wrappedNowUs + 5000LL, true, 0, out.data(), out.size(), waitUs, outTs, hasTs, errUs, isInterp));
}

static void testClockEpochResetAndRecordTxTimestamp() {
  DdpReceiver rx;
  assert(rx.begin(15));
  rx.setInterpEnabled(false);

  std::vector<uint8_t> out(15, 0);
  int32_t waitUs = 0, errUs = 0;
  uint32_t outTs = 0;
  bool hasTs = false, isInterp = false;

  // 1. Display frame at 3,600,000 ms under clock generation 1
  assert(rx.syncClockGeneration(1));
  std::vector<uint8_t> fHigh(15, 0xCC);
  sendFullFrame(rx, 3600000, fHigh, 3599990);
  assert(rx.popDueFrame(3600000000LL, true, 0, out.data(), out.size(), waitUs, outTs, hasTs, errUs, isInterp));
  assert(hasTs && outTs == 3600000);

  // 2. Simulate Pi reboot (new clock generation 2): lower timestamps 10000, 10025, 10050 MUST be accepted
  assert(rx.syncClockGeneration(2));
  std::vector<uint8_t> f1(15, 0x11), f2(15, 0x22), f3(15, 0x33);
  sendFullFrame(rx, 10000, f1, 9990);
  sendFullFrame(rx, 10025, f2, 9990);
  // Repeated syncClockGeneration(2) (e.g. loop() catching up after netPollTask) MUST be a no-op!
  assert(!rx.syncClockGeneration(2));
  assert(rx.popDueFrame(10000000LL, true, 0, out.data(), out.size(), waitUs, outTs, hasTs, errUs, isInterp));
  assert(hasTs && outTs == 10000 && out[0] == 0x11);
  assert(rx.popDueFrame(10025000LL, true, 0, out.data(), out.size(), waitUs, outTs, hasTs, errUs, isInterp));
  assert(hasTs && outTs == 10025 && out[0] == 0x22);
  sendFullFrame(rx, 10050, f3, 10030);
  assert(rx.popDueFrame(10050000LL, true, 0, out.data(), out.size(), waitUs, outTs, hasTs, errUs, isInterp));
  assert(hasTs && outTs == 10050 && out[0] == 0x33);

  // 3. Stale-frame check remains active within generation 2
  sendFullFrame(rx, 10010, f1, 10055);
  assert(!rx.popDueFrame(10055000LL, true, 0, out.data(), out.size(), waitUs, outTs, hasTs, errUs, isInterp));

  // 4. recordTxResult records actual targetMs (both 0 and 12345), never the boolean hasTs flag!
  rx.recordTxResult(true, true, 12345U, 10, false);
  assert(rx.getStats().lastFrameTs == 12345U);
  rx.recordTxResult(true, true, 0U, 5, false);
  assert(rx.getStats().lastFrameTs == 0U);
}

int main() {
  testFragmentRejectionAndReassembly();
  testHighFpsOverflowNoStarvationAndSafeLookahead();
  testImmediatePushClearsStaleQueuedFrames();
  testImmediateFragmentCoverageAndPartialUpdates();
  testInterpolationOrderedDithering();
  testSupersededTimestampedFramesRejectedAndWrapSafe();
  testClockEpochResetAndRecordTxTimestamp();
  std::printf("tetranode/tests/test_ddp_receiver.cpp OK (ALL C++ assertions passed)\n");
  return 0;
}
