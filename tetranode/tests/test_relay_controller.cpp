// Host-side C++ unit test for tetranode/esp32/relay_controller.h!
// Compile & run:
//   g++ -std=c++17 -O2 -Wall -Wextra -DTETRA_HOST_TEST -I../esp32 test_relay_controller.cpp -o /tmp/test_relay_controller && /tmp/test_relay_controller

#include <cassert>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <vector>

struct PinEvent {
  enum Kind { DRIVE, RELEASE } kind;
  uint8_t pin;
  bool high;
  bool firstClaim;
};

static std::vector<PinEvent> g_events;
static bool g_pinHigh[64] = {};
static bool g_pinDriven[64] = {};

static inline bool relayPinCanDrive(uint8_t pin) {
  if (pin >= 6 && pin <= 11) return false;
  if (pin >= 34 && pin <= 39) return false;
  return pin <= 39;
}

static inline void relayPinDrive(uint8_t pin, bool high, bool firstClaim) {
  g_events.push_back({PinEvent::DRIVE, pin, high, firstClaim});
  g_pinHigh[pin] = high;
  g_pinDriven[pin] = true;
}

static inline void relayPinRelease(uint8_t pin) {
  g_events.push_back({PinEvent::RELEASE, pin, false, false});
  g_pinDriven[pin] = false;
}

#include "relay_controller.h"

static void resetSim() {
  g_events.clear();
  std::memset(g_pinHigh, 0, sizeof(g_pinHigh));
  std::memset(g_pinDriven, 0, sizeof(g_pinDriven));
}

int main() {
  // 1. relayBufferHasNonZero edge cases (empty, aligned, unaligned, tail)
  assert(!relayBufferHasNonZero(nullptr, 10));
  uint8_t buf[31] = {};
  assert(!relayBufferHasNonZero(buf, 0));
  assert(!relayBufferHasNonZero(buf, sizeof(buf)));
  buf[30] = 1;
  assert(relayBufferHasNonZero(buf, sizeof(buf)));
  assert(!relayBufferHasNonZero(buf, 30));
  buf[30] = 0;
  buf[13] = 0x80;
  assert(relayBufferHasNonZero(buf + 1, 20));
  assert(!relayBufferHasNonZero(buf + 14, 17));

  // 2. Disabled relay never touches any GPIO and output is always ready
  resetSim();
  RelayController r;
  r.configure(false, 18, true, false, 300, 250, false, 1000, true);
  assert(!r.isEnabled());
  assert(r.state() == RELAY_DISABLED);
  assert(r.isOutputReady());
  assert(!r.isEnergized());
  assert(g_events.empty());
  assert(r.noteDemand(2000));
  assert(g_events.empty());

  // 3. Always-on active-LOW (Elite 4D-EXMU): drives LOW on firstClaim, warms for bootDelayMs
  resetSim();
  r.configure(true, 18, true, false, 300, 250, false, 1000000, true);
  assert(r.isEnabled());
  assert(r.state() == RELAY_WARMING);
  assert(r.isEnergized());
  assert(!r.isOutputReady());
  assert(g_events.size() == 1);
  assert(g_events[0].kind == PinEvent::DRIVE && g_events[0].pin == 18 && !g_events[0].high && g_events[0].firstClaim);
  assert(r.remainingWarmupUs(1100000) == 150000);

  bool needClear = false, justReady = false;
  r.poll(1249999, needClear, justReady);
  assert(!needClear && !justReady && r.state() == RELAY_WARMING);
  r.poll(1250000, needClear, justReady);
  assert(!needClear && justReady && r.state() == RELAY_ON && r.isOutputReady());

  // Always-on stays ON indefinitely even without demand
  r.poll(1250000 + 3600LL * 1000000LL, needClear, justReady);
  assert(!needClear && !justReady && r.state() == RELAY_ON);

  // Re-configuring with powerSave=true while already ON preserves ON and resets idle timer
  int64_t tEnablePs = 2000000000LL;
  r.configure(true, 18, true, true, 10, 200, false, tEnablePs, false);
  assert(r.state() == RELAY_ON);
  r.poll(tEnablePs + 9LL * 1000000LL, needClear, justReady);
  assert(!needClear && r.state() == RELAY_ON);
  r.poll(tEnablePs + 10LL * 1000000LL, needClear, justReady);
  assert(needClear && r.state() == RELAY_ON);
  r.enterSleep();
  assert(r.state() == RELAY_OFF && !r.isEnergized() && !r.isOutputReady());
  assert(g_pinHigh[18] == true);  // active-LOW -> HIGH is OFF

  // 4. Power-saving boot starts OFF without glitching ON (firstClaim writes inactive HIGH)
  resetSim();
  RelayController rPs;
  rPs.configure(true, 18, true, true, 30, 150, false, 500, true);
  assert(rPs.state() == RELAY_OFF);
  assert(g_events.size() == 1);
  assert(g_events[0].kind == PinEvent::DRIVE && g_events[0].pin == 18 && g_events[0].high && g_events[0].firstClaim);

  // Instant wake on demand -> WARMING -> ON after 150ms
  bool readyNow = rPs.noteDemand(1000000, &justReady);
  assert(!readyNow && !justReady && rPs.state() == RELAY_WARMING);
  assert(g_pinHigh[18] == false);  // energized LOW immediately
  rPs.poll(1149000, needClear, justReady);
  assert(!justReady && rPs.state() == RELAY_WARMING);
  rPs.poll(1150000, needClear, justReady);
  assert(justReady && rPs.state() == RELAY_ON && rPs.isOutputReady());

  // Continuous demand resets idle timer
  assert(rPs.noteDemand(1150000 + 25LL * 1000000LL));
  rPs.poll(1150000 + 50LL * 1000000LL, needClear, justReady);
  assert(!needClear && rPs.state() == RELAY_ON);
  rPs.poll(1150000 + 55LL * 1000000LL, needClear, justReady);
  assert(needClear);
  rPs.enterSleep();
  assert(rPs.state() == RELAY_OFF);

  // 5. bootDelayMs == 0 wakes straight to ON on requestWake / noteDemand
  rPs.configure(true, 18, true, true, 10, 0, false, 100000000LL, false);
  assert(rPs.state() == RELAY_OFF);
  readyNow = rPs.requestWake(100001000LL, &justReady);
  assert(readyNow && justReady && rPs.state() == RELAY_ON);

  // 6. Active-HIGH polarity, pin switch releases old pin, disable releases pin
  resetSim();
  RelayController rHi;
  rHi.configure(true, 19, false, false, 60, 0, false, 0, true);
  assert(rHi.state() == RELAY_ON && g_pinDriven[19] && g_pinHigh[19]);
  rHi.configure(true, 21, false, false, 60, 0, false, 100, false);
  assert(!g_pinDriven[19] && g_pinDriven[21] && g_pinHigh[21]);
  rHi.configure(false, 21, false, false, 60, 0, false, 200, false);
  assert(!g_pinDriven[21] && rHi.state() == RELAY_DISABLED);

  // 7. Pin conflict with strip and invalid input-only / flash pins
  resetSim();
  RelayController rBad;
  rBad.configure(true, 16, true, false, 60, 0, true, 0, true);
  assert(rBad.state() == RELAY_CONFLICT && rBad.isOutputReady() && !rBad.isEnergized() && g_events.empty());
  rBad.configure(true, 34, true, false, 60, 0, false, 10, false);  // input-only
  assert(rBad.state() == RELAY_CONFLICT && g_events.empty());
  rBad.configure(true, 6, true, false, 60, 0, false, 20, false);   // SPI flash
  assert(rBad.state() == RELAY_CONFLICT && g_events.empty());

  std::printf("tetranode/tests/test_relay_controller.cpp OK (ALL C++ assertions passed)\n");
  return 0;
}
