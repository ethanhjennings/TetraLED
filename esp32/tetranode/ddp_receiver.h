#pragma once

#include <Arduino.h>
#include <esp_timer.h>
#include <lwip/sockets.h>
#include <fcntl.h>
#include <errno.h>
#include "config.h"
#include "security.h"

#define DDP_PORT            4048
#define DDP_FLAG1_VER_MASK  0xC0
#define DDP_FLAG1_VER1      0x40
#define DDP_FLAG1_TIMECODE  0x10
#define DDP_FLAG1_PUSH      0x01
#define DDP_MAX_PACKET_SIZE 1500

struct DdpStats {
  uint32_t rxPackets;
  uint32_t rxFrames;
  uint32_t txFrames;
  uint32_t droppedLate;
  uint32_t droppedFull;
  uint32_t framesIncomplete;
  uint32_t framesSuperseded;
  uint16_t bufDepth;
  uint16_t bufCapacity;
  int64_t  lastPacketAgeMs;
  int32_t  lastLeadMs;
  uint32_t lastFrameTs;
  int32_t  playoutErrorUs;
  uint32_t playoutErrorP99Us;
};

class DdpReceiver {
 public:
  DdpReceiver()
      : _sock(-1),
        _sec(nullptr),
        _mutex(nullptr),
        _frameBytes(900),
        _slotCount(0),
        _slotPool(nullptr),
        _slots(nullptr),
        _stagingBuf(nullptr),
        _stagingTs(0),
        _stagingValid(false),
        _immStaging(nullptr),
        _immFrame(nullptr),
        _immPending(false),
        _rxPackets(0),
        _rxFrames(0),
        _txFrames(0),
        _droppedLate(0),
        _droppedFull(0),
        _framesIncomplete(0),
        _framesSuperseded(0),
        _lastPacketLocalUs(0),
        _lastLeadMs(0),
        _lastFrameTs(0),
        _playoutErrorUs(0),
        _errRingHead(0),
        _errRingCount(0) {}

  ~DdpReceiver() {
    freeBuffers();
    if (_sock >= 0) close(_sock);
    if (_mutex) vSemaphoreDelete(_mutex);
  }

  bool begin(size_t frameChannels, TetraSecurity* sec = nullptr) {
    _sec = sec;
    if (!_mutex) {
      _mutex = xSemaphoreCreateMutex();
    }
    if (!reconfigure(frameChannels)) {
      return false;
    }
    return openSocket();
  }

  void setSecurity(TetraSecurity* sec) { _sec = sec; }

  bool reconfigure(size_t frameChannels) {
    if (frameChannels < 64) frameChannels = 64;
    if (frameChannels > MAX_TOTAL_CHANNELS) frameChannels = MAX_TOTAL_CHANNELS;

    if (_mutex) xSemaphoreTake(_mutex, portMAX_DELAY);
    freeBuffers();

    _frameBytes = frameChannels;
    size_t cap = 73728 / _frameBytes;
    if (cap < 8) cap = 8;
    if (cap > 64) cap = 64;
    _slotCount = cap;

    _slotPool = static_cast<uint8_t*>(calloc(_slotCount, _frameBytes));
    _slots = static_cast<FrameSlot*>(calloc(_slotCount, sizeof(FrameSlot)));
    _stagingBuf = static_cast<uint8_t*>(calloc(1, _frameBytes));
    _immStaging = static_cast<uint8_t*>(calloc(1, _frameBytes));
    _immFrame = static_cast<uint8_t*>(calloc(1, _frameBytes));

    bool ok = (_slotPool && _slots && _stagingBuf && _immStaging && _immFrame);
    if (ok) {
      for (size_t i = 0; i < _slotCount; i++) {
        _slots[i].occupied = false;
        _slots[i].targetMs = 0;
        _slots[i].data = _slotPool + (i * _frameBytes);
      }
      _stagingValid = false;
      _immPending = false;
      _droppedLate = 0;
      _droppedFull = 0;
      _framesIncomplete = 0;
      _framesSuperseded = 0;
      _errRingHead = 0;
      _errRingCount = 0;
    } else {
      freeBuffers();
    }

    if (_mutex) xSemaphoreGive(_mutex);
    if (ok) {
      Serial.printf("[DDP] Buffer configured: %u bytes/frame x %u slots (%u KB)\n",
                    (unsigned)_frameBytes, (unsigned)_slotCount,
                    (unsigned)((_frameBytes * _slotCount) / 1024));
    }
    return ok;
  }

  size_t frameBytes() const { return _frameBytes; }

  // Drain all waiting UDP DDP packets (called continuously from Core 0)
  void poll(uint32_t currentPiMs, bool isSynced) {
    if (_sock < 0) return;

    uint8_t pkt[DDP_MAX_PACKET_SIZE];
    struct sockaddr_in from;
    socklen_t fromLen = sizeof(from);

    int processed = 0;
    while (processed < 64) {
      int n = recvfrom(_sock, pkt, sizeof(pkt), 0, (struct sockaddr*)&from, &fromLen);
      if (n < 10) break;
      processed++;

      const uint8_t* ddpPtr = pkt;
      size_t ddpLen = (size_t)n;

      if (pkt[0] == TSDP_MAGIC_0 && pkt[1] == TSDP_MAGIC_1) {
        if (!_sec || !_sec->unwrapSecureDdp(pkt, (size_t)n, ddpPtr, ddpLen)) {
          continue;
        }
      } else if (_sec && _sec->requiresAuth()) {
        _sec->recordPlaintextDdpRejected();
        continue;
      }

      if (ddpLen < 10) continue;
      _rxPackets++;
      _lastPacketLocalUs = esp_timer_get_time();

      uint8_t flags1 = ddpPtr[0];
      if ((flags1 & DDP_FLAG1_VER_MASK) != DDP_FLAG1_VER1) continue;

      bool hasTimecode = (flags1 & DDP_FLAG1_TIMECODE) != 0;
      bool isPush = (flags1 & DDP_FLAG1_PUSH) != 0;
      size_t hdrLen = hasTimecode ? 14 : 10;
      if (ddpLen < hdrLen) continue;

      uint32_t offset = ((uint32_t)ddpPtr[4] << 24) | ((uint32_t)ddpPtr[5] << 16) |
                        ((uint32_t)ddpPtr[6] << 8)  | (uint32_t)ddpPtr[7];
      uint16_t dataLen = ((uint16_t)ddpPtr[8] << 8) | (uint16_t)ddpPtr[9];
      if (hdrLen + dataLen > ddpLen) {
        dataLen = (uint16_t)(ddpLen - hdrLen);
      }

      const uint8_t* payload = ddpPtr + hdrLen;

      if (hasTimecode) {
        uint32_t targetMs = ((uint32_t)ddpPtr[10] << 24) | ((uint32_t)ddpPtr[11] << 16) |
                            ((uint32_t)ddpPtr[12] << 8)  | (uint32_t)ddpPtr[13];

        if (_stagingValid && targetMs != _stagingTs) {
          // Previous timestamped frame started arriving but never got PUSH before a newer frame arrived
          _framesIncomplete++;
        }
        if (!_stagingValid || targetMs != _stagingTs) {
          _stagingTs = targetMs;
          _stagingValid = true;
        }

        if (offset < _frameBytes && dataLen > 0) {
          size_t copyLen = dataLen;
          if (offset + copyLen > _frameBytes) copyLen = _frameBytes - offset;
          memcpy(_stagingBuf + offset, payload, copyLen);
        }

        if (isPush) {
          if (isSynced) {
            _lastLeadMs = (int32_t)(targetMs - currentPiMs);
          }
          commitTimestampedFrame(targetMs, _stagingBuf);
          _stagingValid = false;
          _rxFrames++;
        }
      } else {
        // Legacy immediate DDP (backwards compatible with vanilla xLights)
        if (offset < _frameBytes && dataLen > 0) {
          size_t copyLen = dataLen;
          if (offset + copyLen > _frameBytes) copyLen = _frameBytes - offset;
          memcpy(_immStaging + offset, payload, copyLen);
        }
        if (isPush) {
          if (xSemaphoreTake(_mutex, pdMS_TO_TICKS(5)) == pdTRUE) {
            memcpy(_immFrame, _immStaging, _frameBytes);
            _immPending = true;
            xSemaphoreGive(_mutex);
          }
          _rxFrames++;
        }
      }
    }
  }

  // Called by Core 1 scheduler to fetch the next frame due at nowPiUs.
  // Pre-fires RMT by wireTimeUs so strips of different lengths physically latch simultaneously.
  // Caller MUST invoke recordTxResult() after hardware RMT completes.
  bool popDueFrame(int64_t nowPiUs, bool isSynced, uint32_t wireTimeUs,
                   uint8_t* outBuf, size_t outBufSize,
                   int32_t& waitUsOut, uint32_t& outTargetMs,
                   bool& outHasTs, int32_t& outPlayoutErrUs) {
    waitUsOut = 10000;
    outTargetMs = 0;
    outHasTs = false;
    outPlayoutErrUs = 0;
    if (!_mutex || !_slots) return false;

    if (xSemaphoreTake(_mutex, pdMS_TO_TICKS(5)) != pdTRUE) {
      return false;
    }

    size_t copyLen = (_frameBytes < outBufSize) ? _frameBytes : outBufSize;

    // 1. Immediate legacy DDP takes precedence if present
    if (_immPending) {
      memcpy(outBuf, _immFrame, copyLen);
      _immPending = false;
      xSemaphoreGive(_mutex);
      return true;
    }

    // 2. Unsynced fallback: drain earliest queued frame once >= 3 frames buffered
    if (!isSynced) {
      int bestIdx = -1;
      uint32_t bestTs = 0;
      size_t occupiedCount = 0;
      for (size_t i = 0; i < _slotCount; i++) {
        if (!_slots[i].occupied) continue;
        occupiedCount++;
        if (bestIdx < 0 || (int32_t)(_slots[i].targetMs - bestTs) < 0) {
          bestIdx = (int)i;
          bestTs = _slots[i].targetMs;
        }
      }
      if (bestIdx >= 0 && occupiedCount >= 3) {
        memcpy(outBuf, _slots[bestIdx].data, copyLen);
        _slots[bestIdx].occupied = false;
        outTargetMs = bestTs;
        xSemaphoreGive(_mutex);
        return true;
      }
      waitUsOut = 5000;
      xSemaphoreGive(_mutex);
      return false;
    }

    // 3. Synced microsecond scheduler with RMT wire-time latch pre-fire:
    //    Start RMT at (targetMs * 1000 - wireTimeUs) so the LED reset latch occurs at targetMs.
    uint32_t nowMs = (uint32_t)(nowPiUs / 1000LL);
    int64_t subMsUs = nowPiUs % 1000LL;
    if (subMsUs < 0) subMsUs += 1000LL;

    int latestDueIdx = -1;
    uint32_t latestDueTs = 0;
    int64_t latestDueDeltaUs = 0;
    int earliestFutureIdx = -1;
    int64_t earliestFutureDeltaUs = INT64_MAX;

    for (size_t i = 0; i < _slotCount; i++) {
      if (!_slots[i].occupied) continue;
      int64_t deltaToTargetUs = (int64_t)(int32_t)(_slots[i].targetMs - nowMs) * 1000LL - subMsUs;
      int64_t deltaToStartUs = deltaToTargetUs - (int64_t)wireTimeUs;

      if (deltaToStartUs < -120000LL) {
        _slots[i].occupied = false;
        _droppedLate++;
        continue;
      }
      if (deltaToStartUs <= 0) {
        if (latestDueIdx < 0 || (int32_t)(_slots[i].targetMs - latestDueTs) > 0) {
          if (latestDueIdx >= 0) {
            _slots[latestDueIdx].occupied = false;
            _framesSuperseded++;
          }
          latestDueIdx = (int)i;
          latestDueTs = _slots[i].targetMs;
          latestDueDeltaUs = deltaToStartUs;
        } else {
          _slots[i].occupied = false;
          _framesSuperseded++;
        }
      } else {
        if (deltaToStartUs < earliestFutureDeltaUs) {
          earliestFutureDeltaUs = deltaToStartUs;
          earliestFutureIdx = (int)i;
        }
      }
    }

    if (latestDueIdx >= 0) {
      memcpy(outBuf, _slots[latestDueIdx].data, copyLen);
      _slots[latestDueIdx].occupied = false;
      outTargetMs = latestDueTs;
      outHasTs = true;
      // Positive playoutErrUs = launched slightly late relative to ideal pre-fire start
      outPlayoutErrUs = (int32_t)(-latestDueDeltaUs);
      xSemaphoreGive(_mutex);
      return true;
    }

    if (earliestFutureIdx >= 0) {
      waitUsOut = (earliestFutureDeltaUs > 20000LL) ? 20000 : (int32_t)earliestFutureDeltaUs;
    }
    xSemaphoreGive(_mutex);
    return false;
  }

  // Called by Core 1 AFTER g_ledDriver.showFrame() finishes so txFrames reflects real HW output.
  void recordTxResult(bool hwOk, bool hasTs, uint32_t targetMs, int32_t playoutErrUs) {
    if (hwOk) {
      _txFrames++;
    }
    if (hasTs) {
      _lastFrameTs = targetMs;
      _playoutErrorUs = playoutErrUs;
      uint32_t absErr = (playoutErrUs < 0) ? (uint32_t)(-playoutErrUs) : (uint32_t)playoutErrUs;
      _errRing[_errRingHead] = absErr;
      _errRingHead = (_errRingHead + 1) & (ERR_RING_SIZE - 1);
      if (_errRingCount < ERR_RING_SIZE) _errRingCount++;
    }
  }

  DdpStats getStats() const {
    DdpStats st = {};
    uint16_t depth = 0;
    if (_mutex && _slots && xSemaphoreTake(_mutex, pdMS_TO_TICKS(5)) == pdTRUE) {
      for (size_t i = 0; i < _slotCount; i++) {
        if (_slots[i].occupied) depth++;
      }
      xSemaphoreGive(_mutex);
    }
    st.rxPackets = _rxPackets;
    st.rxFrames = _rxFrames;
    st.txFrames = _txFrames;
    st.droppedLate = _droppedLate;
    st.droppedFull = _droppedFull;
    st.framesIncomplete = _framesIncomplete;
    st.framesSuperseded = _framesSuperseded;
    st.bufDepth = depth;
    st.bufCapacity = (uint16_t)_slotCount;
    st.lastLeadMs = _lastLeadMs;
    st.lastFrameTs = _lastFrameTs;
    st.playoutErrorUs = _playoutErrorUs;
    st.playoutErrorP99Us = computePlayoutP99Us();
    if (_lastPacketLocalUs > 0) {
      st.lastPacketAgeMs = (esp_timer_get_time() - _lastPacketLocalUs) / 1000LL;
    } else {
      st.lastPacketAgeMs = -1;
    }
    return st;
  }

  void resetDropStats() {
    _droppedLate = 0;
    _droppedFull = 0;
    _framesIncomplete = 0;
    _framesSuperseded = 0;
    _errRingHead = 0;
    _errRingCount = 0;
  }

  void clearQueue() {
    if (_mutex && _slots && xSemaphoreTake(_mutex, pdMS_TO_TICKS(20)) == pdTRUE) {
      for (size_t i = 0; i < _slotCount; i++) {
        _slots[i].occupied = false;
      }
      _immPending = false;
      xSemaphoreGive(_mutex);
    }
  }

 private:
  struct FrameSlot {
    bool     occupied;
    uint32_t targetMs;
    uint8_t* data;
  };

  int _sock;
  TetraSecurity* _sec;
  SemaphoreHandle_t _mutex;
  size_t _frameBytes;
  size_t _slotCount;
  uint8_t* _slotPool;
  FrameSlot* _slots;
  uint8_t* _stagingBuf;
  uint32_t _stagingTs;
  bool _stagingValid;
  uint8_t* _immStaging;
  uint8_t* _immFrame;
  bool _immPending;

  volatile uint32_t _rxPackets;
  volatile uint32_t _rxFrames;
  volatile uint32_t _txFrames;
  volatile uint32_t _droppedLate;
  volatile uint32_t _droppedFull;
  volatile uint32_t _framesIncomplete;
  volatile uint32_t _framesSuperseded;
  volatile int64_t  _lastPacketLocalUs;
  volatile int32_t  _lastLeadMs;
  volatile uint32_t _lastFrameTs;
  volatile int32_t  _playoutErrorUs;

  static const size_t ERR_RING_SIZE = 128;
  uint32_t _errRing[ERR_RING_SIZE];
  volatile size_t _errRingHead;
  volatile size_t _errRingCount;

  uint32_t computePlayoutP99Us() const {
    size_t n = _errRingCount;
    if (n == 0) return 0;
    if (n > ERR_RING_SIZE) n = ERR_RING_SIZE;
    uint32_t tmp[ERR_RING_SIZE];
    for (size_t i = 0; i < n; i++) tmp[i] = _errRing[i];
    // Simple insertion sort on <=128 samples (fast, zero heap alloc)
    for (size_t i = 1; i < n; i++) {
      uint32_t key = tmp[i];
      int j = (int)i - 1;
      while (j >= 0 && tmp[j] > key) {
        tmp[j + 1] = tmp[j];
        j--;
      }
      tmp[j + 1] = key;
    }
    size_t idx = (n * 99) / 100;
    if (idx >= n) idx = n - 1;
    return tmp[idx];
  }

  void freeBuffers() {
    free(_slotPool);   _slotPool = nullptr;
    free(_slots);      _slots = nullptr;
    free(_stagingBuf); _stagingBuf = nullptr;
    free(_immStaging); _immStaging = nullptr;
    free(_immFrame);   _immFrame = nullptr;
    _slotCount = 0;
  }

  bool openSocket() {
    if (_sock >= 0) close(_sock);
    _sock = socket(AF_INET, SOCK_DGRAM, IPPROTO_UDP);
    if (_sock < 0) {
      Serial.println("[DDP] Failed to create UDP socket");
      return false;
    }

    int reuse = 1;
    setsockopt(_sock, SOL_SOCKET, SO_REUSEADDR, &reuse, sizeof(reuse));
    int rcvBuf = 65536;
    setsockopt(_sock, SOL_SOCKET, SO_RCVBUF, &rcvBuf, sizeof(rcvBuf));

    int flags = fcntl(_sock, F_GETFL, 0);
    fcntl(_sock, F_SETFL, flags | O_NONBLOCK);

    struct sockaddr_in addr = {};
    addr.sin_family = AF_INET;
    addr.sin_port = htons(DDP_PORT);
    addr.sin_addr.s_addr = htonl(INADDR_ANY);

    if (bind(_sock, (struct sockaddr*)&addr, sizeof(addr)) < 0) {
      Serial.printf("[DDP] Bind failed on port %u: errno=%d\n", DDP_PORT, errno);
      close(_sock);
      _sock = -1;
      return false;
    }
    Serial.printf("[DDP] Listening on UDP %u\n", DDP_PORT);
    return true;
  }

  void commitTimestampedFrame(uint32_t targetMs, const uint8_t* data) {
    if (!_mutex || !_slots) return;
    if (xSemaphoreTake(_mutex, pdMS_TO_TICKS(5)) != pdTRUE) return;

    // 1. Overwrite if this exact timestamp is already queued
    int freeIdx = -1;
    int oldestIdx = 0;
    uint32_t oldestTs = 0;
    bool haveOldest = false;

    for (size_t i = 0; i < _slotCount; i++) {
      if (_slots[i].occupied) {
        if (_slots[i].targetMs == targetMs) {
          memcpy(_slots[i].data, data, _frameBytes);
          xSemaphoreGive(_mutex);
          return;
        }
        if (!haveOldest || (int32_t)(_slots[i].targetMs - oldestTs) < 0) {
          oldestIdx = (int)i;
          oldestTs = _slots[i].targetMs;
          haveOldest = true;
        }
      } else if (freeIdx < 0) {
        freeIdx = (int)i;
      }
    }

    int slot = freeIdx;
    if (slot < 0) {
      // Queue full: evict oldest frame
      slot = oldestIdx;
      _droppedFull++;
    }

    _slots[slot].occupied = true;
    _slots[slot].targetMs = targetMs;
    memcpy(_slots[slot].data, data, _frameBytes);

    xSemaphoreGive(_mutex);
  }
};
