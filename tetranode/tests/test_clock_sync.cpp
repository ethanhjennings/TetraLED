// Host-side C++ unit test for tetranode/esp32/clock_sync.h
// Compile & run:
//   g++ -std=c++17 -O2 -Wall -Wextra -DTETRA_HOST_TEST -I../esp32 test_clock_sync.cpp -o /tmp/test_clock_sync && /tmp/test_clock_sync

#include <cassert>
#include <climits>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <string>

static int64_t g_nowUs = 10000000LL;  // 10s
static inline int64_t esp_timer_get_time() { return g_nowUs; }

using portMUX_TYPE = int;
#define portMUX_INITIALIZER_UNLOCKED 0
static inline void portENTER_CRITICAL(portMUX_TYPE*) {}
static inline void portEXIT_CRITICAL(portMUX_TYPE*) {}

#define WL_CONNECTED 3
struct MockWiFi {
  int status() const { return WL_CONNECTED; }
};
static MockWiFi WiFi;

struct MockString {
  std::string s;
  MockString(const char* p = "") : s(p ? p : "") {}
  const char* c_str() const { return s.c_str(); }
};

struct IPAddress {
  uint8_t b[4];
  IPAddress() : b{0, 0, 0, 0} {}
  IPAddress(uint8_t a, uint8_t c, uint8_t d, uint8_t e) : b{a, c, d, e} {}
  bool operator==(const IPAddress& o) const { return std::memcmp(b, o.b, 4) == 0; }
  bool operator!=(const IPAddress& o) const { return !(*this == o); }
  MockString toString() const { return MockString("192.168.0.53"); }
};

struct MockSerial {
  template <typename... Args>
  void printf(const char*, Args...) {}
};
static MockSerial Serial;

class TetraSecurity {};

#include "clock_sync.h"

static constexpr int64_t MS = 1000LL;
static constexpr int64_t SEC = 1000000LL;

static void testNoisyInitialLockUpgradesToClean() {
  g_nowUs = 10 * SEC;
  ClockSyncClient cs;
  cs.begin(0x1000, 60);  // nodeId % 2000 == 0x1000 % 2000 == 96

  // 1. First lock arrives with noisy 74 ms RTT (biased +35 ms high)
  cs.testInjectBurstAndFinish(true, g_nowUs, 1000 * SEC + 35 * MS, 74 * MS, 1);
  ClockSyncStats st = cs.getStats();
  assert(st.synced);
  assert(st.minRttUs == 74 * MS);
  // Must keep hunting at 3s without burning fast-lock cycles
  assert(cs.testNextCycleUs() == g_nowUs + 3 * SEC);
  assert(cs.testFastCyclesRemaining() == 6);

  // 2. Worse 180 ms RTT spike while hunting must be rejected and NOT burn fast cycles
  g_nowUs += 3 * SEC;
  cs.testInjectBurstAndFinish(true, g_nowUs, 1000 * SEC + 90 * MS, 180 * MS, 1);
  st = cs.getStats();
  assert(st.syncCount == 1);
  assert(st.offsetUs == 1000 * SEC + 35 * MS);
  assert(cs.testFastCyclesRemaining() == 6);
  assert(cs.testNextCycleUs() == g_nowUs + 3 * SEC);

  // 3. Dropped burst while hunting must NOT burn fast cycles
  g_nowUs += 3 * SEC;
  cs.testInjectBurstAndFinish(false, g_nowUs, 0, 0, 1);
  assert(cs.getStats().syncCount == 1);
  assert(cs.testFastCyclesRemaining() == 6);

  // 4. Clean 4.5 ms RTT sample arrives -> snaps out of noisy 74 ms provisional lock
  g_nowUs += 3 * SEC;
  uint32_t genBefore = cs.lockGeneration();
  cs.testInjectBurstAndFinish(true, g_nowUs, 1000 * SEC, 4500, 1);
  st = cs.getStats();
  assert(st.minRttUs == 4500);
  assert(st.syncCount == 2);
  assert(std::llabs(cs.nowPiUs() - (g_nowUs + 1000 * SEC)) < 500);
  assert(cs.lockGeneration() == genBefore + 1);
  assert(st.skewPpm == 0.0);
  // Now on clean lock: 1 fast cycle consumed (6 -> 5)
  assert(cs.testFastCyclesRemaining() == 5);
}

static void testFastLockJitterDoesNotRailSkew() {
  g_nowUs = 10 * SEC;
  ClockSyncClient cs;
  cs.begin(2000, 60);  // jitter = 0

  // Initial clean lock at 4.5 ms RTT (consumes 1 fast cycle: 6 -> 5)
  cs.testInjectBurstAndFinish(true, g_nowUs, 500 * SEC, 4500, 1);
  assert(cs.getStats().skewPpm == 0.0);
  assert(cs.testFastCyclesRemaining() == 5);

  // Jittery 18 ms RTT sample 3s later with -3 ms offset error (used to slam skew to -150 ppm!)
  // phaseRttLimit = 4.5*2 + 6 = 15 ms -> rejected outright, fastCycles unchanged (5)!
  g_nowUs += 3 * SEC;
  cs.testInjectBurstAndFinish(true, g_nowUs, 500 * SEC - 3 * MS, 18 * MS, 1);
  assert(cs.getStats().syncCount == 1);
  assert(cs.getStats().skewPpm == 0.0);
  assert(cs.testFastCyclesRemaining() == 5);

  // Moderately jittery 12 ms RTT sample 3s later (accepted for damped phase, dt < 20s -> NO skew!)
  g_nowUs += 3 * SEC;
  cs.testInjectBurstAndFinish(true, g_nowUs, 500 * SEC - 4 * MS, 12 * MS, 1);
  assert(cs.getStats().syncCount == 2);
  assert(cs.getStats().skewPpm == 0.0);
  // Lighter divisor (4) because 12 ms > 4.5 + 2 ms -> only shifted by -1 ms, not -2 ms
  assert(std::llabs(cs.nowPiUs() - (g_nowUs + 500 * SEC - 1 * MS)) < 200);
}

static void testSteadyStateOutlierRejectionAndRetry() {
  g_nowUs = 10 * SEC;
  ClockSyncClient cs;
  cs.begin(2000, 60);  // jitter = 0

  // Lock + finish 6 fast cycles with clean 4.5 ms samples
  cs.testInjectBurstAndFinish(true, g_nowUs, 100 * SEC, 4500, 1);
  for (int i = 0; i < 6; i++) {
    g_nowUs += 3 * SEC;
    cs.testInjectBurstAndFinish(true, g_nowUs, 100 * SEC, 4500, 1);
  }
  assert(cs.testFastCyclesRemaining() == 0);
  assert(cs.testNextCycleUs() == g_nowUs + 60 * SEC);
  uint32_t genBefore = cs.lockGeneration();

  // Noisy 74 ms asymmetric spike (+37 ms offset) must NOT snap or update phase
  g_nowUs += 60 * SEC;
  cs.testInjectBurstAndFinish(true, g_nowUs, 100 * SEC + 37 * MS, 74 * MS, 1);
  assert(cs.lockGeneration() == genBefore);
  assert(std::llabs(cs.nowPiUs() - (g_nowUs + 100 * SEC)) < 200);
  assert(cs.getStats().syncCount == 7);
  // Retries in 5s instead of waiting 60s
  assert(cs.testNextCycleUs() == g_nowUs + 5 * SEC);

  // After 6 consecutive rejects, backs off gently to 15s
  for (int i = 0; i < 5; i++) {
    g_nowUs += 5 * SEC;
    cs.testInjectBurstAndFinish(true, g_nowUs, 100 * SEC + 37 * MS, 74 * MS, 1);
  }
  assert(cs.testConsecutiveRejects() == 6);
  assert(cs.testNextCycleUs() == g_nowUs + 15 * SEC);

  // Clean sample arrives -> resets consecutiveRejects and returns to 60s steady state
  g_nowUs += 15 * SEC;
  cs.testInjectBurstAndFinish(true, g_nowUs, 100 * SEC, 4500, 1);
  assert(cs.testConsecutiveRejects() == 0);
  assert(cs.testNextCycleUs() == g_nowUs + 60 * SEC);
  assert(cs.getStats().syncCount == 8);
}

static void testSkewConvergesSmoothlyAndEpochResets() {
  g_nowUs = 10 * SEC;
  ClockSyncClient cs;
  cs.begin(2000, 60);

  // Simulate true +45 ppm skew
  auto trueOffset = [](int64_t tUs) -> int64_t {
    return 100 * SEC + (int64_t)((double)(tUs - 10 * SEC) * 45e-6);
  };

  cs.testInjectBurstAndFinish(true, g_nowUs, trueOffset(g_nowUs), 4000, 1);
  for (int i = 0; i < 6; i++) {
    g_nowUs += 3 * SEC;
    cs.testInjectBurstAndFinish(true, g_nowUs, trueOffset(g_nowUs), 4000, 1);
  }
  // Feed 10 clean 60s intervals
  for (int i = 0; i < 10; i++) {
    g_nowUs += 60 * SEC;
    cs.testInjectBurstAndFinish(true, g_nowUs, trueOffset(g_nowUs), 4200, 1);
    double sk = cs.getStats().skewPpm;
    assert(sk > 0.0 && sk <= 60.0);
  }
  double finalSkew = cs.getStats().skewPpm;
  assert(std::fabs(finalSkew - 45.0) < 5.0);

  // Epoch change (Pi reboot) must be accepted even with a 120 ms RTT, resetting skew & hunting
  g_nowUs += 5 * SEC;
  uint32_t genBefore = cs.lockGeneration();
  cs.testInjectBurstAndFinish(true, g_nowUs, 999 * SEC, 120 * MS, 2);
  ClockSyncStats st = cs.getStats();
  assert(st.epochId == 2);
  assert(st.skewPpm == 0.0);
  assert(st.minRttUs == 120 * MS);
  assert(cs.lockGeneration() == genBefore + 1);
  assert(cs.testNextCycleUs() == g_nowUs + 3 * SEC);
}

static void testStaleFallbackAdaptsIfLinkPermanentlySlows() {
  g_nowUs = 10 * SEC;
  ClockSyncClient cs;
  cs.begin(2000, 60);

  cs.testInjectBurstAndFinish(true, g_nowUs, 100 * SEC, 4000, 1);
  for (int i = 0; i < 6; i++) {
    g_nowUs += 3 * SEC;
    cs.testInjectBurstAndFinish(true, g_nowUs, 100 * SEC, 4000, 1);
  }

  // Advance 200s (< 300s): 32 ms RTT must still be rejected
  g_nowUs += 200 * SEC;
  cs.testInjectBurstAndFinish(true, g_nowUs, 100 * SEC + 8 * MS, 32 * MS, 1);
  assert(cs.getStats().syncCount == 7);

  // Advance past 300s total staleness: 32 ms RTT accepted as gentle stale fallback
  g_nowUs += 110 * SEC;
  cs.testInjectBurstAndFinish(true, g_nowUs, 100 * SEC + 8 * MS, 32 * MS, 1);
  assert(cs.getStats().syncCount == 8);
  // minRtt gently relaxed: (4000*3 + 32000)/4 = 11000
  assert(cs.getStats().minRttUs == 11000);
  // Skew untouched during stale fallback
  assert(cs.getStats().skewPpm == 0.0);
}

int main() {
  testNoisyInitialLockUpgradesToClean();
  testFastLockJitterDoesNotRailSkew();
  testSteadyStateOutlierRejectionAndRetry();
  testSkewConvergesSmoothlyAndEpochResets();
  testStaleFallbackAdaptsIfLinkPermanentlySlows();
  std::printf("ALL clock_sync tests passed!\n");
  return 0;
}
