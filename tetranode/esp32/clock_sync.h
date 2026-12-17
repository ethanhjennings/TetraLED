#pragma once

#include <Arduino.h>
#include <WiFi.h>
#include <esp_timer.h>
#include <lwip/sockets.h>
#include <lwip/netdb.h>
#include <fcntl.h>
#include <errno.h>
#include "security.h"

#define SYNC_PORT_DEFAULT   4049
#define SYNC_MAGIC_REQ      0x53594E43UL  // "SYNC"
#define SYNC_MAGIC_RESP     0x53594E52UL  // "SYNR"

#pragma pack(push, 1)
struct SyncRequestPacket {
  uint32_t magic;
  uint8_t  version;
  uint8_t  flags;
  uint16_t seq;
  int64_t  t1_us;
  uint64_t node_id;
};

struct SyncResponsePacket {
  uint32_t magic;
  uint8_t  version;
  uint8_t  flags;
  uint16_t seq;
  int64_t  t1_us;
  int64_t  t2_us;
  int64_t  t3_us;
  uint64_t epoch_id;
};

struct SyncRequestPacketV2 {
  SyncRequestPacket base;
  uint8_t tag[16];
};

struct SyncResponsePacketV2 {
  SyncResponsePacket base;
  uint8_t tag[16];
};
#pragma pack(pop)

struct ClockSyncStats {
  bool     synced;
  int64_t  lastRttUs;
  int64_t  minRttUs;
  int64_t  offsetUs;
  double   skewPpm;
  uint32_t syncCount;
  uint64_t epochId;
  int64_t  lastSyncAgeMs;
};

class ClockSyncClient {
 public:
  ClockSyncClient()
      : _sock(-1),
        _sec(nullptr),
        _hasServer(false),
        _serverPort(SYNC_PORT_DEFAULT),
        _nodeId(0),
        _seq(0),
        _syncIntervalSec(60),
        _synced(false),
        _epochId(0),
        _refLocalUs(0),
        _refPiUs(0),
        _skew(0.0),
        _lastRttUs(0),
        _minRttUs(INT64_MAX),
        _lastOffsetUs(0),
        _syncCount(0),
        _lockGeneration(0),
        _fastCyclesRemaining(6),
        _lastSyncLocalUs(0),
        _nextCycleUs(0),
        _burstActive(false),
        _burstSent(0),
        _nextPingUs(0),
        _burstEndUs(0),
        _burstHasBest(false),
        _burstBestRttUs(INT64_MAX),
        _burstBestOffsetUs(0),
        _burstBestLocalUs(0),
        _burstBestEpoch(0),
        _inflightHead(0) {
    _mux = portMUX_INITIALIZER_UNLOCKED;
    memset(_inflight, 0, sizeof(_inflight));
  }

  void begin(uint64_t nodeId, uint16_t syncIntervalSec, TetraSecurity* sec = nullptr) {
    _nodeId = nodeId;
    _syncIntervalSec = syncIntervalSec;
    _sec = sec;
    openSocket();
  }

  void setSecurity(TetraSecurity* sec) { _sec = sec; }

  void setSyncInterval(uint16_t sec) {
    if (sec < 5) sec = 5;
    if (sec > 600) sec = 600;
    _syncIntervalSec = sec;
  }

  void setServer(IPAddress ip, uint16_t port = SYNC_PORT_DEFAULT) {
    if (ip == IPAddress(0, 0, 0, 0)) return;
    bool changed = (!_hasServer || _serverIp != ip || _serverPort != port);
    _serverIp = ip;
    _serverPort = port;
    _hasServer = true;
    if (changed) {
      Serial.printf("[SYNC] Pi server set to %s:%u\n", _serverIp.toString().c_str(), _serverPort);
      _nextCycleUs = esp_timer_get_time() + 100000LL;  // Start syncing right away
    }
  }

  void forceResync() {
    _fastCyclesRemaining = 6;
    _nextCycleUs = esp_timer_get_time() + 100000LL;
  }

  // Call frequently from Core 0 network loop
  void poll() {
    if (!_hasServer || WiFi.status() != WL_CONNECTED) return;
    if (_sock < 0) {
      openSocket();
      if (_sock < 0) return;
    }

    // 1. Drain any incoming sync responses immediately for accurate t4_us
    receiveResponses();

    int64_t now = esp_timer_get_time();

    // 2. Start a new 3-ping burst if due
    if (!_burstActive && now >= _nextCycleUs) {
      _burstActive = true;
      _burstSent = 0;
      _burstHasBest = false;
      _burstBestRttUs = INT64_MAX;
      _nextPingUs = now;
      _burstEndUs = now + 700000LL;  // 700 ms total window for 3 pings
    }

    // 3. Send staggered pings inside burst (3 pings, 150 ms apart)
    if (_burstActive && _burstSent < 3 && now >= _nextPingUs) {
      sendPing();
      _burstSent++;
      _nextPingUs = now + 150000LL;
    }

    // 4. Finish burst and apply best (minimum RTT) sample
    if (_burstActive && _burstSent >= 3 && now >= _burstEndUs) {
      _burstActive = false;
      if (_burstHasBest) {
        applyBestSample(_burstBestLocalUs, _burstBestOffsetUs, _burstBestRttUs, _burstBestEpoch);
      }
      int64_t intervalUs;
      if (!_synced) {
        intervalUs = 2000000LL;  // Retry every 2s until first lock
      } else if (_fastCyclesRemaining > 0) {
        _fastCyclesRemaining--;
        intervalUs = 3000000LL;  // Fast-lock & initial skew phase (every 3s for ~18s)
      } else {
        // Steady state: configurable (default 60s) +/- small jitter to stagger 20 nodes
        int64_t jitterUs = (int64_t)((_nodeId % 2000) * 1000LL);
        intervalUs = (int64_t)_syncIntervalSec * 1000000LL + jitterUs;
      }
      _nextCycleUs = now + intervalUs;
    }
  }

  // Thread-safe (Core 1 safe): returns estimated Pi master clock in microseconds
  int64_t nowPiUs() const {
    int64_t local = esp_timer_get_time();
    portENTER_CRITICAL(&_mux);
    bool s = _synced;
    int64_t refL = _refLocalUs;
    int64_t refP = _refPiUs;
    double sk = _skew;
    portEXIT_CRITICAL(&_mux);

    if (!s) return local;
    int64_t dt = local - refL;
    return refP + dt + (int64_t)((double)dt * sk);
  }

  uint32_t nowPiMs() const {
    return (uint32_t)(nowPiUs() / 1000LL);
  }

  bool isSynced() const {
    portENTER_CRITICAL(&_mux);
    bool s = _synced;
    portEXIT_CRITICAL(&_mux);
    return s;
  }

  uint32_t lockGeneration() const {
    portENTER_CRITICAL(&_mux);
    uint32_t g = _lockGeneration;
    portEXIT_CRITICAL(&_mux);
    return g;
  }

  uint64_t epochId() const {
    portENTER_CRITICAL(&_mux);
    uint64_t e = _epochId;
    portEXIT_CRITICAL(&_mux);
    return e;
  }

  ClockSyncStats getStats() const {
    int64_t now = esp_timer_get_time();
    ClockSyncStats st;
    portENTER_CRITICAL(&_mux);
    st.synced = _synced;
    st.lastRttUs = _lastRttUs;
    st.minRttUs = (_minRttUs == INT64_MAX) ? 0 : _minRttUs;
    st.offsetUs = _lastOffsetUs;
    st.skewPpm = _skew * 1e6;
    st.syncCount = _syncCount;
    st.epochId = _epochId;
    st.lastSyncAgeMs = _synced ? ((now - _lastSyncLocalUs) / 1000LL) : -1;
    portEXIT_CRITICAL(&_mux);
    return st;
  }

 private:
  mutable portMUX_TYPE _mux;
  int _sock;
  TetraSecurity* _sec;
  bool _hasServer;
  IPAddress _serverIp;
  uint16_t _serverPort;
  uint64_t _nodeId;
  uint16_t _seq;
  uint16_t _syncIntervalSec;

  // Clock model state (protected by _mux)
  bool _synced;
  uint64_t _epochId;
  int64_t _refLocalUs;
  int64_t _refPiUs;
  double _skew;
  int64_t _lastRttUs;
  int64_t _minRttUs;
  int64_t _lastOffsetUs;
  uint32_t _syncCount;
  uint32_t _lockGeneration;
  int _fastCyclesRemaining;
  int64_t _lastSyncLocalUs;

  // Burst state (Core 0 only)
  int64_t _nextCycleUs;
  bool _burstActive;
  int _burstSent;
  int64_t _nextPingUs;
  int64_t _burstEndUs;
  bool _burstHasBest;
  int64_t _burstBestRttUs;
  int64_t _burstBestOffsetUs;
  int64_t _burstBestLocalUs;
  uint64_t _burstBestEpoch;

  struct InflightPing {
    uint16_t seq;
    int64_t  t1_us;
    bool     valid;
  };
  static const size_t INFLIGHT_SLOTS = 4;
  InflightPing _inflight[INFLIGHT_SLOTS];
  size_t _inflightHead;

  void recordInflight(uint16_t seq, int64_t t1_us) {
    _inflight[_inflightHead].seq = seq;
    _inflight[_inflightHead].t1_us = t1_us;
    _inflight[_inflightHead].valid = true;
    _inflightHead = (_inflightHead + 1) % INFLIGHT_SLOTS;
  }

  bool consumeInflight(uint16_t seq, int64_t t1_us) {
    for (size_t i = 0; i < INFLIGHT_SLOTS; i++) {
      if (_inflight[i].valid && _inflight[i].seq == seq && _inflight[i].t1_us == t1_us) {
        _inflight[i].valid = false;
        return true;
      }
    }
    return false;
  }

  void openSocket() {
    if (_sock >= 0) close(_sock);
    _sock = socket(AF_INET, SOCK_DGRAM, IPPROTO_UDP);
    if (_sock < 0) return;

    int flags = fcntl(_sock, F_GETFL, 0);
    fcntl(_sock, F_SETFL, flags | O_NONBLOCK);

    struct sockaddr_in addr = {};
    addr.sin_family = AF_INET;
    addr.sin_port = htons(0);
    addr.sin_addr.s_addr = htonl(INADDR_ANY);
    bind(_sock, (struct sockaddr*)&addr, sizeof(addr));
  }

  void sendPing() {
    bool useAuth = (_sec != nullptr && _sec->requiresAuth());
    SyncRequestPacketV2 req2 = {};
    req2.base.magic = SYNC_MAGIC_REQ;
    req2.base.version = useAuth ? 2 : 1;
    req2.base.flags = 0;
    req2.base.seq = ++_seq;
    req2.base.node_id = _nodeId;
    req2.base.t1_us = esp_timer_get_time();

    recordInflight(req2.base.seq, req2.base.t1_us);

    struct sockaddr_in dest = {};
    dest.sin_family = AF_INET;
    dest.sin_port = htons(_serverPort);
    dest.sin_addr.s_addr = (uint32_t)_serverIp;

    if (useAuth) {
      if (!_sec->computeSyncTag(reinterpret_cast<const uint8_t*>(&req2.base),
                                sizeof(SyncRequestPacket), req2.tag)) {
        return;
      }
      sendto(_sock, &req2, sizeof(req2), 0, (struct sockaddr*)&dest, sizeof(dest));
    } else {
      sendto(_sock, &req2.base, sizeof(req2.base), 0, (struct sockaddr*)&dest, sizeof(dest));
    }
  }

  void receiveResponses() {
    SyncResponsePacketV2 resp2;
    struct sockaddr_in from;
    socklen_t fromLen = sizeof(from);

    while (true) {
      int n = recvfrom(_sock, &resp2, sizeof(resp2), 0, (struct sockaddr*)&from, &fromLen);
      if (n < (int)sizeof(SyncResponsePacket)) break;
      int64_t t4_us = esp_timer_get_time();

      const SyncResponsePacket& resp = resp2.base;
      if (resp.magic != SYNC_MAGIC_RESP) continue;

      bool requireAuth = (_sec != nullptr && _sec->requiresAuth());
      if (requireAuth) {
        if (resp.version != 2 || n < (int)sizeof(SyncResponsePacketV2)) {
          _sec->recordSyncAuthError();
          continue;
        }
        if (!_sec->verifySyncTag(reinterpret_cast<const uint8_t*>(&resp2.base),
                                 sizeof(SyncResponsePacket), resp2.tag)) {
          continue;
        }
      } else {
        if (resp.version != 1 && resp.version != 2) continue;
        if (resp.version == 2 && _sec != nullptr && _sec->isPaired()) {
          if (n < (int)sizeof(SyncResponsePacketV2) ||
              !_sec->verifySyncTag(reinterpret_cast<const uint8_t*>(&resp2.base),
                                   sizeof(SyncResponsePacket), resp2.tag)) {
            continue;
          }
        }
      }

      if (!consumeInflight(resp.seq, resp.t1_us)) continue;

      int64_t rtt = (t4_us - resp.t1_us) - (resp.t3_us - resp.t2_us);
      if (rtt < 0 || rtt > 250000LL) continue;  // Reject impossible / >250ms outliers

      int64_t offset = ((resp.t2_us - resp.t1_us) + (resp.t3_us - t4_us)) / 2;

      if (!_burstHasBest || rtt < _burstBestRttUs) {
        _burstHasBest = true;
        _burstBestRttUs = rtt;
        _burstBestOffsetUs = offset;
        _burstBestLocalUs = t4_us;
        _burstBestEpoch = resp.epoch_id;
      }
    }
  }

  void applyBestSample(int64_t sampleLocalUs, int64_t sampleOffsetUs,
                       int64_t sampleRttUs, uint64_t epochId) {
    int64_t samplePiUs = sampleLocalUs + sampleOffsetUs;

    portENTER_CRITICAL(&_mux);
    bool epochChanged = (_synced && _epochId != epochId);
    if (sampleRttUs < _minRttUs) {
      _minRttUs = sampleRttUs;
    }

    if (!_synced || epochChanged) {
      _synced = true;
      _epochId = epochId;
      _refLocalUs = sampleLocalUs;
      _refPiUs = samplePiUs;
      _skew = 0.0;
      _minRttUs = sampleRttUs;
      _fastCyclesRemaining = 6;
      _lockGeneration++;
    } else {
      int64_t dt = sampleLocalUs - _refLocalUs;
      int64_t predictedPi = _refPiUs + dt + (int64_t)((double)dt * _skew);
      int64_t err = samplePiUs - predictedPi;

      if (llabs(err) > 25000LL) {
        // Large step (>25 ms): snap immediately
        _refLocalUs = sampleLocalUs;
        _refPiUs = samplePiUs;
        _fastCyclesRemaining = 4;
        _lockGeneration++;
      } else {
        // Update linear skew rate once we have a clean >= 2s baseline
        if (dt >= 2000000LL && sampleRttUs <= (_minRttUs * 3 + 5000LL)) {
          double deltaSkew = (double)err / (double)dt;
          // Damped update so single-sample Wi-Fi jitter doesn't whip skew
          double newSkew = _skew + 0.25 * deltaSkew;
          if (newSkew > 150e-6) newSkew = 150e-6;
          if (newSkew < -150e-6) newSkew = -150e-6;
          _skew = newSkew;
        }
        // Damped phase correction (keeps playback smooth without jumps)
        _refPiUs = predictedPi + (err / 2);
        _refLocalUs = sampleLocalUs;
      }
    }

    _lastRttUs = sampleRttUs;
    _lastOffsetUs = sampleOffsetUs;
    _lastSyncLocalUs = sampleLocalUs;
    _syncCount++;
    portEXIT_CRITICAL(&_mux);

    Serial.printf("[SYNC] rtt=%lldus min=%lldus skew=%.2fppm syncs=%u\n",
                  (long long)sampleRttUs, (long long)_minRttUs, _skew * 1e6, _syncCount);
  }
};
