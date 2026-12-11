#pragma once

#include <Arduino.h>
#include <esp_timer.h>
#include <lwip/sockets.h>
#include <fcntl.h>
#include <errno.h>
#include "config.h"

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
  uint16_t bufDepth;
  uint16_t bufCapacity;
  int64_t  lastPacketAgeMs;
  int32_t  lastLeadMs;
};

class DdpReceiver {
 public:
  DdpReceiver()
      : _sock(-1),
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
        _lastPacketLocalUs(0),
        _lastLeadMs(0) {}

  ~DdpReceiver() {
    freeBuffers();
    if (_sock >= 0) close(_sock);
    if (_mutex) vSemaphoreDelete(_mutex);
  }

  bool begin(size_t frameChannels) {
    if (!_mutex) {
      _mutex = xSemaphoreCreateMutex();
    }
    if (!reconfigure(frameChannels)) {
      return false;
    }
    return openSocket();
  }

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
      _rxPackets++;
      _lastPacketLocalUs = esp_timer_get_time();

      uint8_t flags1 = pkt[0];
      if ((flags1 & DDP_FLAG1_VER_MASK) != DDP_FLAG1_VER1) continue;

      bool hasTimecode = (flags1 & DDP_FLAG1_TIMECODE) != 0;
      bool isPush = (flags1 & DDP_FLAG1_PUSH) != 0;
      size_t hdrLen = hasTimecode ? 14 : 10;
      if ((size_t)n < hdrLen) continue;

      uint32_t offset = ((uint32_t)pkt[4] << 24) | ((uint32_t)pkt[5] << 16) |
                        ((uint32_t)pkt[6] << 8)  | (uint32_t)pkt[7];
      uint16_t dataLen = ((uint16_t)pkt[8] << 8) | (uint16_t)pkt[9];
      if (hdrLen + dataLen > (size_t)n) {
        dataLen = (uint16_t)(n - hdrLen);
      }

      const uint8_t* payload = pkt + hdrLen;

      if (hasTimecode) {
        uint32_t targetMs = ((uint32_t)pkt[10] << 24) | ((uint32_t)pkt[11] << 16) |
                            ((uint32_t)pkt[12] << 8)  | (uint32_t)pkt[13];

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

  // Called by Core 1 scheduler to fetch the next frame due at nowMs.
  // Returns true if a frame was copied into outBuf; otherwise sets waitMsOut.
  bool popDueFrame(uint32_t nowMs, bool isSynced, uint8_t* outBuf, size_t outBufSize, int32_t& waitMsOut) {
    waitMsOut = 10;
    if (!_mutex || !_slots) return false;

    if (xSemaphoreTake(_mutex, pdMS_TO_TICKS(5)) != pdTRUE) {
      return false;
    }

    size_t copyLen = (_frameBytes < outBufSize) ? _frameBytes : outBufSize;

    // 1. Immediate legacy DDP takes precedence if present
    if (_immPending) {
      memcpy(outBuf, _immFrame, copyLen);
      _immPending = false;
      _txFrames++;
      xSemaphoreGive(_mutex);
      return true;
    }

    // 2. Scan timestamped buffer for due frames (or earliest future frame)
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
        _txFrames++;
        xSemaphoreGive(_mutex);
        return true;
      }
      waitMsOut = 5;
      xSemaphoreGive(_mutex);
      return false;
    }

    // When synced:
    // - Pick the LATEST frame that is already due (deltaMs <= 0) and drop any older superseded
    //   due frames so strips operating above their physical wire FPS stay dead-locked in time.
    // - Otherwise wait for the EARLIEST future frame (deltaMs > 0).
    int latestDueIdx = -1;
    uint32_t latestDueTs = 0;
    int earliestFutureIdx = -1;
    int32_t earliestFutureDelta = INT32_MAX;

    for (size_t i = 0; i < _slotCount; i++) {
      if (!_slots[i].occupied) continue;
      int32_t deltaMs = (int32_t)(_slots[i].targetMs - nowMs);
      if (deltaMs < -120) {
        _slots[i].occupied = false;
        _droppedLate++;
        continue;
      }
      if (deltaMs <= 0) {
        if (latestDueIdx < 0 || (int32_t)(_slots[i].targetMs - latestDueTs) > 0) {
          if (latestDueIdx >= 0) {
            // Supersede older due frame
            _slots[latestDueIdx].occupied = false;
            _droppedLate++;
          }
          latestDueIdx = (int)i;
          latestDueTs = _slots[i].targetMs;
        } else {
          _slots[i].occupied = false;
          _droppedLate++;
        }
      } else {
        if (deltaMs < earliestFutureDelta) {
          earliestFutureDelta = deltaMs;
          earliestFutureIdx = (int)i;
        }
      }
    }

    if (latestDueIdx >= 0) {
      memcpy(outBuf, _slots[latestDueIdx].data, copyLen);
      _slots[latestDueIdx].occupied = false;
      _txFrames++;
      xSemaphoreGive(_mutex);
      return true;
    }

    if (earliestFutureIdx >= 0) {
      waitMsOut = (earliestFutureDelta > 20) ? 20 : earliestFutureDelta;
    }
    xSemaphoreGive(_mutex);
    return false;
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
    st.bufDepth = depth;
    st.bufCapacity = (uint16_t)_slotCount;
    st.lastLeadMs = _lastLeadMs;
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
  volatile int64_t  _lastPacketLocalUs;
  volatile int32_t  _lastLeadMs;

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
