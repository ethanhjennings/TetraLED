#pragma once

#ifndef TETRA_HOST_TEST
#include <Arduino.h>
#include <esp_timer.h>
#include <lwip/sockets.h>
#include <fcntl.h>
#include <errno.h>
#include "config.h"
#include "security.h"
#endif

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
  uint32_t interpFrames;
  uint16_t interpFps;
  uint16_t maxInterpFps;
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
        _expectedFrameBytes(900),
        _slotCount(0),
        _slotPool(nullptr),
        _slots(nullptr),
        _stagingPool(nullptr),
        _immStaging(nullptr),
        _immFrame(nullptr),
        _immPending(false),
        _immHasNonPush(false),
        _immHadFullFrame(false),
        _isWhiteCh(nullptr),
        _lastFrame(nullptr),
        _lastFrameTargetMs(0),
        _lastFrameValid(false),
        _interpEnabled(true),
        _temporalDither(false),
        _whiteDither(false),
        _interpTargetBMs(0),
        _interpSubIdx(0),
        _interpFrames(0),
        _interpFps(0),
        _maxInterpFps(0),
        _lastInterpLocalUs(0),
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

  void setInterpEnabled(bool enabled) {
    _interpEnabled = enabled;
    if (!enabled) {
      _interpFps = 0;
    }
  }

  bool interpEnabled() const { return _interpEnabled; }

  void setTemporalDither(bool enabled) { _temporalDither = enabled; }
  bool temporalDither() const { return _temporalDither; }

  void setWhiteDither(bool enabled) { _whiteDither = enabled; }
  bool whiteDither() const { return _whiteDither; }

  void clearWhiteChannelMask() {
    if (_mutex) xSemaphoreTake(_mutex, portMAX_DELAY);
    if (_isWhiteCh && _frameBytes > 0) {
      memset(_isWhiteCh, 0, _frameBytes);
    }
    if (_mutex) xSemaphoreGive(_mutex);
  }

  void markWhiteChannelRange(size_t startCh, size_t countLeds, uint8_t bpp, bool isWwa = false) {
    if (!_isWhiteCh || countLeds == 0 || bpp < 3) return;
    if (_mutex) xSemaphoreTake(_mutex, portMAX_DELAY);
    for (size_t p = 0; p < countLeds; p++) {
      size_t base = startCh + p * (size_t)bpp;
      if (isWwa) {
        if (base < _frameBytes) _isWhiteCh[base] = 1;
        if (base + 1 < _frameBytes) _isWhiteCh[base + 1] = 1;
      } else if (bpp == 4) {
        if (base + 3 < _frameBytes) _isWhiteCh[base + 3] = 1;
      } else if (bpp >= 5) {
        if (base + 3 < _frameBytes) _isWhiteCh[base + 3] = 1;
        if (base + 4 < _frameBytes) _isWhiteCh[base + 4] = 1;
      }
    }
    if (_mutex) xSemaphoreGive(_mutex);
  }

  static inline uint32_t calcMinSubPeriodUs(uint32_t wireTimeUs) {
    // Wire transmission time + 850 us headroom (~17x measured 50 us RMT overhead), capped at 300 Hz
    uint32_t p = wireTimeUs + 850U;
    return (p < 3333U) ? 3333U : p;
  }

  void setWireTimeUs(uint32_t wireTimeUs) {
    uint32_t minP = calcMinSubPeriodUs(wireTimeUs);
    _maxInterpFps = (minP > 0) ? (uint16_t)(1000000U / minP) : 0;
  }

  bool reconfigure(size_t frameChannels) {
    size_t expected = frameChannels;
    if (expected > MAX_TOTAL_CHANNELS) expected = MAX_TOTAL_CHANNELS;
    if (frameChannels < 64) frameChannels = 64;
    if (frameChannels > MAX_TOTAL_CHANNELS) frameChannels = MAX_TOTAL_CHANNELS;

    if (_mutex) xSemaphoreTake(_mutex, portMAX_DELAY);
    freeBuffers();

    _expectedFrameBytes = expected;
    _frameBytes = frameChannels;
    size_t cap = 73728 / _frameBytes;
    if (cap < 8) cap = 8;
    if (cap > 64) cap = 64;
    _slotCount = cap;

    _slotPool = static_cast<uint8_t*>(calloc(_slotCount, _frameBytes));
    _slots = static_cast<FrameSlot*>(calloc(_slotCount, sizeof(FrameSlot)));
    _stagingPool = static_cast<uint8_t*>(calloc(REASSEMBLY_SLOTS, _frameBytes));
    _immStaging = static_cast<uint8_t*>(calloc(1, _frameBytes));
    _immFrame = static_cast<uint8_t*>(calloc(1, _frameBytes));
    _isWhiteCh = static_cast<uint8_t*>(calloc(1, _frameBytes));
    _lastFrame = static_cast<uint8_t*>(calloc(1, _frameBytes));

    bool ok = (_slotPool && _slots && _stagingPool && _immStaging && _immFrame && _isWhiteCh && _lastFrame);
    if (ok) {
      for (size_t i = 0; i < _slotCount; i++) {
        _slots[i].occupied = false;
        _slots[i].targetMs = 0;
        _slots[i].data = _slotPool + (i * _frameBytes);
      }
      for (size_t i = 0; i < REASSEMBLY_SLOTS; i++) {
        _reasm[i].valid = false;
        _reasm[i].pushSeen = false;
        _reasm[i].overflowed = false;
        _reasm[i].rangeCount = 0;
        _reasm[i].targetMs = 0;
        _reasm[i].buf = _stagingPool + (i * _frameBytes);
      }
      _immReasm.valid = false;
      _immReasm.pushSeen = false;
      _immReasm.overflowed = false;
      _immReasm.rangeCount = 0;
      _immReasm.targetMs = 0;
      _immReasm.buf = _immStaging;
      _immPending = false;
      _immHasNonPush = false;
      _immHadFullFrame = false;
      _immLastSeq = 0;
      _lastFrameValid = false;
      _interpSubIdx = 0;
      _interpFps = 0;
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

  // Process one raw UDP DDP (or TSDP-wrapped) datagram into the staging/jitter buffer.
  // Exposed publicly so both Core-0 socket polling and host-side C++ simulation tests run identical code.
  void processPacket(uint8_t* pkt, size_t n, uint32_t currentPiMs, bool isSynced) {
    if (!pkt || n < 10 || !_stagingPool) return;

    const uint8_t* ddpPtr = pkt;
    size_t ddpLen = n;

    if (pkt[0] == TSDP_MAGIC_0 && pkt[1] == TSDP_MAGIC_1) {
      if (!_sec || !_sec->unwrapSecureDdp(pkt, n, ddpPtr, ddpLen)) {
        return;
      }
    } else if (_sec && _sec->requiresAuth()) {
      _sec->recordPlaintextDdpRejected();
      return;
    }

    if (ddpLen < 10) return;
    _rxPackets++;
    _lastPacketLocalUs = esp_timer_get_time();

    uint8_t flags1 = ddpPtr[0];
    if ((flags1 & DDP_FLAG1_VER_MASK) != DDP_FLAG1_VER1) return;

    bool hasTimecode = (flags1 & DDP_FLAG1_TIMECODE) != 0;
    bool isPush = (flags1 & DDP_FLAG1_PUSH) != 0;
    size_t hdrLen = hasTimecode ? 14 : 10;
    if (ddpLen < hdrLen) return;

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

      if (!_mutex || xSemaphoreTake(_mutex, pdMS_TO_TICKS(5)) != pdTRUE) return;

      // Expire any stale incomplete reassembly slots whose display time already passed
      if (isSynced) {
        expireReassemblyLocked(currentPiMs);
      }

      // Locate matching reassembly slot (handles out-of-order fragments & jitter-interleaved frames!)
      int rIdx = -1;
      int freeR = -1;
      int oldestR = -1;
      uint32_t oldestTs = 0;
      for (size_t i = 0; i < REASSEMBLY_SLOTS; i++) {
        if (_reasm[i].valid) {
          if (_reasm[i].targetMs == targetMs) {
            rIdx = (int)i;
            break;
          }
          if (oldestR < 0 || (int32_t)(_reasm[i].targetMs - oldestTs) < 0) {
            oldestR = (int)i;
            oldestTs = _reasm[i].targetMs;
          }
        } else if (freeR < 0) {
          freeR = (int)i;
        }
      }

      if (rIdx < 0) {
        if (freeR >= 0) {
          rIdx = freeR;
        } else {
          // Evict oldest incomplete reassembly slot and record packet loss
          rIdx = oldestR;
          _framesIncomplete++;
        }
        _reasm[rIdx].valid = true;
        _reasm[rIdx].pushSeen = false;
        _reasm[rIdx].overflowed = false;
        _reasm[rIdx].rangeCount = 0;
        _reasm[rIdx].targetMs = targetMs;
      }

      ReassemblySlot& rs = _reasm[rIdx];
      if (offset < _frameBytes && dataLen > 0) {
        size_t copyLen = dataLen;
        if (offset + copyLen > _frameBytes) copyLen = _frameBytes - offset;
        memcpy(rs.buf + offset, payload, copyLen);
        addStagingRange(rs, (uint32_t)offset, (uint32_t)(offset + copyLen));
      }
      if (isPush) {
        rs.pushSeen = true;
      }

      if (rs.pushSeen && isStagingComplete(rs)) {
        if (isSynced) {
          _lastLeadMs = (int32_t)(targetMs - currentPiMs);
        }
        commitTimestampedFrameLocked(targetMs, rs.buf);
        _rxFrames++;
        _immHadFullFrame = true;
        _immReasm.rangeCount = 0;
        _immReasm.overflowed = false;
        _immHasNonPush = false;
        _immLastSeq = 0;
        rs.valid = false;
        rs.pushSeen = false;
        rs.rangeCount = 0;
        rs.overflowed = false;
      }
      xSemaphoreGive(_mutex);
    } else {
      // Immediate DDP with multi-packet coverage tracking (rejects incomplete multi-packet
      // full frames while preserving compatibility with legitimate single-packet partial updates!)
      if (!_mutex || xSemaphoreTake(_mutex, pdMS_TO_TICKS(5)) != pdTRUE) return;

      const uint8_t seq = (uint8_t)(ddpPtr[1] & 0x0F);

      // If a DDP sequence number (1..15) skips ahead mid-assembly, a fragment (including
      // possibly a prior frame's PUSH) was lost. Discard the stale partial frame first so two
      // frames can never be stitched together into a torn output.
      if (_immHasNonPush && _immLastSeq != 0 && seq != 0) {
        const uint8_t expectedSeq = (uint8_t)((_immLastSeq >= 15) ? 1 : (_immLastSeq + 1));
        if (seq != expectedSeq) {
          _framesIncomplete++;
          _immReasm.rangeCount = 0;
          _immReasm.overflowed = false;
          _immHasNonPush = false;
          _immLastSeq = 0;
        }
      }

      // If a previous multi-packet immediate frame lost its PUSH packet and a new frame starts at offset 0,
      // count it as incomplete and reset the staging coverage tracker cleanly.
      if (_immHasNonPush && offset == 0 && _immReasm.rangeCount > 0 && _immReasm.ranges[0].start == 0) {
        _framesIncomplete++;
        _immReasm.rangeCount = 0;
        _immReasm.overflowed = false;
        _immHasNonPush = false;
        _immLastSeq = 0;
      }

      size_t copyLen = 0;
      if (offset < _frameBytes && dataLen > 0) {
        copyLen = dataLen;
        if (offset + copyLen > _frameBytes) copyLen = _frameBytes - offset;
        memcpy(_immStaging + offset, payload, copyLen);
        addStagingRange(_immReasm, (uint32_t)offset, (uint32_t)(offset + copyLen));
      }

      if (!isPush) {
        _immHasNonPush = true;
        _immLastSeq = seq;
        xSemaphoreGive(_mutex);
        return;
      }

      bool completeFull = isStagingComplete(_immReasm);
      bool commit = false;
      bool isPartialSingle = false;

      if (_immHasNonPush) {
        // Multi-packet immediate transmission MUST cover [0.._expectedFrameBytes) with zero gaps!
        if (completeFull) {
          commit = true;
        } else {
          _framesIncomplete++;
        }
      } else if (completeFull) {
        // Single-packet full immediate frame
        commit = true;
      } else if (copyLen > 0) {
        // Single packet with PUSH covering only a sub-range: reject if it looks like the orphaned
        // tail packet of a dropped multi-packet full frame (>1440B frame ending at _expectedFrameBytes);
        // otherwise honor legitimate single-packet partial DDP update cleanly.
        bool orphanedTail =
            ((_immHadFullFrame || _lastFrameValid || seq != 0) &&
             _expectedFrameBytes > 1440 && offset > 0 && (offset + copyLen) >= _expectedFrameBytes);
        if (orphanedTail) {
          _framesIncomplete++;
        } else {
          commit = true;
          isPartialSingle = true;
        }
      }

      if (commit) {
        if (isPartialSingle) {
          memcpy(_immFrame + offset, _immStaging + offset, copyLen);
        } else {
          memcpy(_immFrame, _immStaging, _frameBytes);
          _immHadFullFrame = true;
        }
        _immPending = true;
        // Flush any previously queued future timestamped frames & in-flight reassembly slots
        // so immediate pause/seek/stop output is never overwritten by stale buffered frames.
        for (size_t i = 0; i < _slotCount; i++) {
          _slots[i].occupied = false;
        }
        for (size_t i = 0; i < REASSEMBLY_SLOTS; i++) {
          _reasm[i].valid = false;
          _reasm[i].pushSeen = false;
          _reasm[i].rangeCount = 0;
          _reasm[i].overflowed = false;
        }
        _lastFrameValid = false;
        _interpFps = 0;
        _rxFrames++;
      }

      _immReasm.rangeCount = 0;
      _immReasm.overflowed = false;
      _immHasNonPush = false;
      _immLastSeq = 0;
      xSemaphoreGive(_mutex);
    }
  }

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
      processPacket(pkt, (size_t)n, currentPiMs, isSynced);
    }
  }

  // Called by Core 1 scheduler to fetch the next frame due at nowPiUs (or a hardware-paced
  // interpolated sub-frame between the previous real frame and the next queued lookahead frame
  // whenever this node can refresh faster than the incoming global stream framerate).
  // Pre-fires RMT by wireTimeUs so strips of different lengths physically latch simultaneously.
  // Caller MUST invoke recordTxResult() after hardware RMT completes.
  bool popDueFrame(int64_t nowPiUs, bool isSynced, uint32_t wireTimeUs,
                   uint8_t* outBuf, size_t outBufSize,
                   int32_t& waitUsOut, uint32_t& outTargetMs,
                   bool& outHasTs, int32_t& outPlayoutErrUs,
                   bool& outIsInterp) {
    waitUsOut = 10000;
    outTargetMs = 0;
    outHasTs = false;
    outPlayoutErrUs = 0;
    outIsInterp = false;
    if (!_mutex || !_slots) return false;

    if (xSemaphoreTake(_mutex, pdMS_TO_TICKS(5)) != pdTRUE) {
      return false;
    }

    size_t copyLen = (_frameBytes < outBufSize) ? _frameBytes : outBufSize;

    // 1. Immediate legacy DDP takes precedence if present
    if (_immPending) {
      memcpy(outBuf, _immFrame, copyLen);
      _immPending = false;
      _lastFrameValid = false;
      _interpFps = 0;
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
        _lastFrameValid = false;
        _interpFps = 0;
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
    expireReassemblyLocked(nowMs);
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
      if (_lastFrameValid && (int32_t)(_slots[i].targetMs - _lastFrameTargetMs) <= 0) {
        _slots[i].occupied = false;
        _framesSuperseded++;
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

    // Real streamed frames ALWAYS take strict priority over interpolated sub-frames
    if (latestDueIdx >= 0) {
      memcpy(outBuf, _slots[latestDueIdx].data, copyLen);
      if (_lastFrame) {
        memcpy(_lastFrame, _slots[latestDueIdx].data, _frameBytes);
        _lastFrameTargetMs = latestDueTs;
        _lastFrameValid = true;
        _interpSubIdx = 0;
      }
      _slots[latestDueIdx].occupied = false;
      outTargetMs = latestDueTs;
      outHasTs = true;
      // Positive playoutErrUs = launched slightly late relative to ideal pre-fire start
      outPlayoutErrUs = (int32_t)(-latestDueDeltaUs);
      xSemaphoreGive(_mutex);
      return true;
    }

    // 4. Adaptive On-Node Sub-Frame Interpolation:
    //    Between last displayed real frame A (_lastFrame @ tA) and earliest queued future frame B
    //    (_slots[earliestFutureIdx] @ tB), subdivide [tA, tB] evenly into N = dt / minPeriodUs
    //    steps whenever N >= 2 (node HW refresh capability > global streamed framerate).
    if (earliestFutureIdx >= 0) {
      int64_t nextWakeUs = earliestFutureDeltaUs;
      uint32_t minPeriodUs = calcMinSubPeriodUs(wireTimeUs);
      _maxInterpFps = (minPeriodUs > 0) ? (uint16_t)(1000000U / minPeriodUs) : 0;

      if (_interpEnabled && _lastFrameValid && _lastFrame) {
        uint32_t nextTargetMs = _slots[earliestFutureIdx].targetMs;
        int32_t dtMs = (int32_t)(nextTargetMs - _lastFrameTargetMs);
        if (dtMs >= 4 && dtMs <= 500) {
          int64_t dtUs = (int64_t)dtMs * 1000LL;
          int32_t subdiv = (int32_t)(dtUs / (int64_t)minPeriodUs);
          if (subdiv >= 2) {
            if (nextTargetMs != _interpTargetBMs) {
              _interpTargetBMs = nextTargetMs;
              _interpSubIdx = 0;
            }
            const uint8_t* nextData = _slots[earliestFutureIdx].data;
            // Skip redundant sub-frame bus traffic when consecutive frames are identical (static/off)
            if (memcmp(_lastFrame, nextData, copyLen) != 0) {
              int64_t stepUs = dtUs / (int64_t)subdiv;
              int64_t elapsedUs = dtUs - earliestFutureDeltaUs;
              int32_t nextK = _interpSubIdx + 1;
              if (nextK < subdiv) {
                int64_t subWaitUs = (int64_t)nextK * stepUs - elapsedUs;
                if (subWaitUs <= 0) {
                  // Golden Non-Intrusion Guard: only transmit if RMT completes >= 600 us BEFORE Frame B starts
                  if (elapsedUs > 0 && elapsedUs < dtUs &&
                      earliestFutureDeltaUs > (int64_t)wireTimeUs + 600LL) {
                    int32_t dueK = (int32_t)(elapsedUs / stepUs);
                    if (dueK < nextK) dueK = nextK;
                    if (dueK >= subdiv) dueK = subdiv - 1;

                    // Exact physical latch-time blend factor (0..256) in linear LED wire PWM space
                    uint32_t alpha256 = (uint32_t)((elapsedUs * 256LL + (dtUs >> 1)) / dtUs);
                    if (alpha256 < 1U) alpha256 = 1U;
                    if (alpha256 > 255U) alpha256 = 255U;
                    uint32_t invAlpha = 256U - alpha256;

                    const uint8_t* a = _lastFrame;
                    const uint8_t* b = nextData;
                    int64_t effFps = (1000000LL * (int64_t)subdiv + (dtUs >> 1)) / dtUs;
                    if (effFps > 1000LL) effFps = 1000LL;
                    // Temporal dithering is strictly gated by `_temporalDither` (and `_whiteDither`
                    // on dedicated WW/CW channels) so disabling dithering in TetraManager guarantees
                    // deterministic nearest-integer rounding (bias 128) with zero 0<->1 flicker!
                    uint32_t bias = (_temporalDither && effFps >= 100LL)
                        ? (((_interpFrames & 1U) == 0U) ? 64U : 192U)
                        : 128U;
                    if (bias == 128U || _whiteDither || !_isWhiteCh) {
                      for (size_t i = 0; i < copyLen; i++) {
                        uint32_t acc = (uint32_t)a[i] * invAlpha + (uint32_t)b[i] * alpha256;
                        uint32_t v = (acc + bias) >> 8;
                        outBuf[i] = (v > 255U) ? 255U : (uint8_t)v;
                      }
                    } else {
                      for (size_t i = 0; i < copyLen; i++) {
                        uint32_t acc = (uint32_t)a[i] * invAlpha + (uint32_t)b[i] * alpha256;
                        uint32_t chBias = _isWhiteCh[i] ? 128U : bias;
                        uint32_t v = (acc + chBias) >> 8;
                        outBuf[i] = (v > 255U) ? 255U : (uint8_t)v;
                      }
                    }

                    _interpSubIdx = dueK;
                    _interpFps = (uint16_t)effFps;
                    _lastInterpLocalUs = esp_timer_get_time();
                    outIsInterp = true;
                    xSemaphoreGive(_mutex);
                    return true;
                  }
                } else if (subWaitUs < nextWakeUs) {
                  nextWakeUs = subWaitUs;
                }
              }
            }
          } else {
            _interpFps = 0;
          }
        }
      }

      waitUsOut = (nextWakeUs > 20000LL) ? 20000 : (int32_t)nextWakeUs;
    }
    xSemaphoreGive(_mutex);
    return false;
  }

  // Called by Core 1 AFTER g_ledDriver.showFrame() finishes so txFrames/interpFrames reflect real HW output.
  void recordTxResult(bool hwOk, bool hasTs, uint32_t targetMs, int32_t playoutErrUs, bool isInterp = false) {
    if (isInterp) {
      if (hwOk) {
        _interpFrames++;
      }
      return;
    }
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
    st.interpFrames = _interpFrames;
    int64_t nowUs = esp_timer_get_time();
    st.interpFps = (_interpEnabled && _lastInterpLocalUs > 0 && (nowUs - _lastInterpLocalUs) <= 600000LL)
                       ? _interpFps
                       : 0;
    st.maxInterpFps = _maxInterpFps;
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
    _interpFrames = 0;
    _errRingHead = 0;
    _errRingCount = 0;
  }

  // Called whenever the clock sync generation changes (initial lock, Pi reboot/epoch change,
  // or large step). Clears queued frames, partial assemblies, and `_lastFrameValid` exactly once
  // per generation so lower timestamps on a new epoch are never rejected as superseded while
  // avoiding double-clearing frames already accepted on the new epoch.
  bool syncClockGeneration(uint32_t lockGen) {
    if (_mutex && _slots && xSemaphoreTake(_mutex, pdMS_TO_TICKS(20)) == pdTRUE) {
      if (_hasClockGen && lockGen == _clockGen) {
        xSemaphoreGive(_mutex);
        return false;
      }
      _hasClockGen = true;
      _clockGen = lockGen;
      for (size_t i = 0; i < _slotCount; i++) {
        _slots[i].occupied = false;
      }
      for (size_t i = 0; i < REASSEMBLY_SLOTS; i++) {
        _reasm[i].valid = false;
        _reasm[i].pushSeen = false;
        _reasm[i].rangeCount = 0;
        _reasm[i].overflowed = false;
      }
      _immPending = false;
      _immReasm.rangeCount = 0;
      _immReasm.overflowed = false;
      _immHasNonPush = false;
      _immLastSeq = 0;
      _lastFrameValid = false;
      _interpSubIdx = 0;
      _interpFps = 0;
      xSemaphoreGive(_mutex);
      return true;
    }
    return false;
  }

  void clearQueue() {
    if (_mutex && _slots && xSemaphoreTake(_mutex, pdMS_TO_TICKS(20)) == pdTRUE) {
      for (size_t i = 0; i < _slotCount; i++) {
        _slots[i].occupied = false;
      }
      for (size_t i = 0; i < REASSEMBLY_SLOTS; i++) {
        _reasm[i].valid = false;
        _reasm[i].pushSeen = false;
        _reasm[i].rangeCount = 0;
        _reasm[i].overflowed = false;
      }
      _immPending = false;
      _immReasm.rangeCount = 0;
      _immReasm.overflowed = false;
      _immHasNonPush = false;
      _immLastSeq = 0;
      _lastFrameValid = false;
      _interpSubIdx = 0;
      _interpFps = 0;
      xSemaphoreGive(_mutex);
    }
  }

 private:
  struct FrameSlot {
    bool     occupied;
    uint32_t targetMs;
    uint8_t* data;
  };

  struct ByteRange {
    uint16_t start;
    uint16_t end;
  };
  static const size_t MAX_STAGING_RANGES = 32;
  static const size_t REASSEMBLY_SLOTS = 3;

  struct ReassemblySlot {
    bool      valid;
    bool      pushSeen;
    bool      overflowed;
    uint8_t   rangeCount;
    uint32_t  targetMs;
    uint8_t*  buf;
    ByteRange ranges[MAX_STAGING_RANGES];
  };

  int _sock;
  TetraSecurity* _sec;
  SemaphoreHandle_t _mutex;
  size_t _frameBytes;
  size_t _expectedFrameBytes;
  size_t _slotCount;
  uint8_t* _slotPool;
  FrameSlot* _slots;
  uint8_t* _stagingPool;
  ReassemblySlot _reasm[REASSEMBLY_SLOTS];
  uint8_t* _immStaging;
  uint8_t* _immFrame;
  ReassemblySlot _immReasm;
  bool _immPending;
  bool _immHasNonPush;
  bool _immHadFullFrame;
  uint8_t _immLastSeq = 0;
  uint8_t* _isWhiteCh;
  uint8_t* _lastFrame;
  uint32_t _lastFrameTargetMs;
  bool _lastFrameValid;
  uint32_t _clockGen = 0;
  bool _hasClockGen = false;
  volatile bool _interpEnabled;
  volatile bool _temporalDither;
  volatile bool _whiteDither;
  uint32_t _interpTargetBMs;
  int32_t _interpSubIdx;
  volatile uint32_t _interpFrames;
  volatile uint16_t _interpFps;
  volatile uint16_t _maxInterpFps;
  volatile int64_t  _lastInterpLocalUs;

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
    free(_slotPool);    _slotPool = nullptr;
    free(_slots);       _slots = nullptr;
    free(_stagingPool); _stagingPool = nullptr;
    for (size_t i = 0; i < REASSEMBLY_SLOTS; i++) {
      _reasm[i].valid = false;
      _reasm[i].buf = nullptr;
    }
    free(_immStaging);  _immStaging = nullptr;
    free(_immFrame);   _immFrame = nullptr;
    free(_isWhiteCh);  _isWhiteCh = nullptr;
    free(_lastFrame);  _lastFrame = nullptr;
    _immReasm.buf = nullptr;
    _immReasm.rangeCount = 0;
    _immReasm.overflowed = false;
    _immHasNonPush = false;
    _immHadFullFrame = false;
    _lastFrameValid = false;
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
#if defined(TETRA_HOST_TEST) && defined(SO_REUSEPORT)
    // macOS/BSD require SO_REUSEPORT to host-test multiple DdpReceiver instances concurrently.
    setsockopt(_sock, SOL_SOCKET, SO_REUSEPORT, &reuse, sizeof(reuse));
#endif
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

  void expireReassemblyLocked(uint32_t nowMs) {
    for (size_t i = 0; i < REASSEMBLY_SLOTS; i++) {
      if (_reasm[i].valid && (int32_t)(_reasm[i].targetMs - nowMs) < 0) {
        _reasm[i].valid = false;
        _reasm[i].pushSeen = false;
        _reasm[i].rangeCount = 0;
        _reasm[i].overflowed = false;
        _framesIncomplete++;
      }
    }
  }

  void addStagingRange(ReassemblySlot& rs, uint32_t start, uint32_t end) {
    if (end <= start || rs.overflowed) return;
    uint16_t s = (uint16_t)start;
    uint16_t e = (uint16_t)end;

    // Insert sorted by `start` and merge any overlapping or directly adjacent intervals in-place
    size_t pos = 0;
    while (pos < rs.rangeCount && rs.ranges[pos].end < s) {
      pos++;
    }
    if (pos < rs.rangeCount && rs.ranges[pos].start <= e) {
      if (s < rs.ranges[pos].start) rs.ranges[pos].start = s;
      if (e > rs.ranges[pos].end) rs.ranges[pos].end = e;
      size_t nxt = pos + 1;
      while (nxt < rs.rangeCount && rs.ranges[nxt].start <= rs.ranges[pos].end) {
        if (rs.ranges[nxt].end > rs.ranges[pos].end) {
          rs.ranges[pos].end = rs.ranges[nxt].end;
        }
        nxt++;
      }
      size_t removed = nxt - (pos + 1);
      if (removed > 0) {
        for (size_t k = nxt; k < rs.rangeCount; k++) {
          rs.ranges[k - removed] = rs.ranges[k];
        }
        rs.rangeCount = (uint8_t)(rs.rangeCount - removed);
      }
      return;
    }
    if (rs.rangeCount >= MAX_STAGING_RANGES) {
      rs.overflowed = true;
      return;
    }
    for (size_t k = rs.rangeCount; k > pos; k--) {
      rs.ranges[k] = rs.ranges[k - 1];
    }
    rs.ranges[pos] = {s, e};
    rs.rangeCount++;
  }

  bool isStagingComplete(const ReassemblySlot& rs) const {
    if (rs.overflowed || rs.rangeCount != 1) return false;
    if (rs.ranges[0].start != 0) return false;
    if (_expectedFrameBytes > 0 && rs.ranges[0].end < _expectedFrameBytes) return false;
    return rs.ranges[0].end > 0;
  }

  void commitTimestampedFrameLocked(uint32_t targetMs, const uint8_t* data) {
    if (!_slots) return;
    if (_lastFrameValid && (int32_t)(targetMs - _lastFrameTargetMs) <= 0) {
      _framesSuperseded++;
      return;
    }

    // 1. Overwrite if this exact timestamp is already queued; otherwise locate free slot & furthest-future slot
    int freeIdx = -1;
    int newestIdx = -1;
    uint32_t newestTs = 0;

    for (size_t i = 0; i < _slotCount; i++) {
      if (_slots[i].occupied) {
        if (_slots[i].targetMs == targetMs) {
          memcpy(_slots[i].data, data, _frameBytes);
          return;
        }
        if (newestIdx < 0 || (int32_t)(_slots[i].targetMs - newestTs) > 0) {
          newestIdx = (int)i;
          newestTs = _slots[i].targetMs;
        }
      } else if (freeIdx < 0) {
        freeIdx = (int)i;
      }
    }

    int slot = freeIdx;
    if (slot < 0) {
      // Queue full: NEVER evict the soonest-to-play frame (which causes a 100% starvation
      // cascade when lookahead > buf_cap!). Drop furthest-future frames so near-term frames play smoothly.
      _droppedFull++;
      if (newestIdx < 0 || (int32_t)(targetMs - newestTs) >= 0) {
        return;
      }
      slot = newestIdx;
    }

    _slots[slot].occupied = true;
    _slots[slot].targetMs = targetMs;
    memcpy(_slots[slot].data, data, _frameBytes);
  }
};
