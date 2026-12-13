#pragma once

#include <Arduino.h>
#include <WiFi.h>
#include <WebServer.h>
#include <Update.h>
#include <lwip/sockets.h>
#include <fcntl.h>
#include "config.h"
#include "led_driver.h"
#include "clock_sync.h"
#include "ddp_receiver.h"
#include "ota_rollback.h"

#define DISCOVERY_PORT 4050

namespace MiniJson {

inline String escape(const char* s) {
  String out;
  for (size_t i = 0; s[i]; i++) {
    char c = s[i];
    if (c == '"' || c == '\\') out += '\\';
    out += c;
  }
  return out;
}

inline int findKey(const String& json, const char* key, int start = 0, int end = -1) {
  if (end < 0 || end > (int)json.length()) end = json.length();
  String needle = String("\"") + key + "\"";
  int pos = json.indexOf(needle, start);
  while (pos >= 0 && pos < end) {
    int colon = json.indexOf(':', pos + needle.length());
    if (colon >= 0 && colon < end) {
      return colon + 1;
    }
    pos = json.indexOf(needle, pos + 1);
  }
  return -1;
}

inline bool getString(const String& json, const char* key, String& out, int start = 0, int end = -1) {
  int p = findKey(json, key, start, end);
  if (p < 0) return false;
  if (end < 0 || end > (int)json.length()) end = json.length();
  while (p < end && isspace((unsigned char)json[p])) p++;
  if (p >= end || json[p] != '"') return false;
  p++;
  String val;
  while (p < end && json[p] != '"') {
    if (json[p] == '\\' && p + 1 < end) p++;
    val += json[p++];
  }
  out = val;
  return true;
}

inline bool getInt(const String& json, const char* key, long& out, int start = 0, int end = -1) {
  int p = findKey(json, key, start, end);
  if (p < 0) return false;
  if (end < 0 || end > (int)json.length()) end = json.length();
  while (p < end && isspace((unsigned char)json[p])) p++;
  if (p >= end) return false;
  int s = p;
  if (json[p] == '-') p++;
  while (p < end && isdigit((unsigned char)json[p])) p++;
  if (p == s) return false;
  out = json.substring(s, p).toInt();
  return true;
}

inline bool getBool(const String& json, const char* key, bool& out, int start = 0, int end = -1) {
  int p = findKey(json, key, start, end);
  if (p < 0) return false;
  if (end < 0 || end > (int)json.length()) end = json.length();
  while (p < end && isspace((unsigned char)json[p])) p++;
  if (json.startsWith("true", p)) { out = true; return true; }
  if (json.startsWith("false", p)) { out = false; return true; }
  if (json[p] == '1') { out = true; return true; }
  if (json[p] == '0') { out = false; return true; }
  return false;
}

}  // namespace MiniJson

class NodeControlApi {
 public:
  typedef void (*ApplyConfigCb)();
  typedef void (*IdentifyCb)();
  typedef void (*OtaStateCb)(bool active);

  NodeControlApi(NodeConfig& cfg, MultiStripLedDriver& led, ClockSyncClient& sync, DdpReceiver& ddp, OtaRollbackGuard& otaGuard)
      : _cfg(cfg),
        _led(led),
        _sync(sync),
        _ddp(ddp),
        _otaGuard(otaGuard),
        _server(80),
        _discSock(-1),
        _hasPiIp(false),
        _lastHeartbeatMs(0),
        _wifiReconnects(nullptr),
        _resetReason("unknown"),
        _onApplyConfig(nullptr),
        _onIdentify(nullptr),
        _onOtaState(nullptr),
        _otaOk(false),
        _otaError("") {}

  void setSystemTelemetry(const volatile uint32_t* wifiReconnects, const char* resetReason) {
    _wifiReconnects = wifiReconnects;
    _resetReason = resetReason ? resetReason : "unknown";
  }

  void begin(const String& macHex, ApplyConfigCb applyCb, IdentifyCb identifyCb, OtaStateCb otaCb = nullptr) {
    _macHex = macHex;
    _onApplyConfig = applyCb;
    _onIdentify = identifyCb;
    _onOtaState = otaCb;

    // Configure static Pi host if specified
    if (_cfg.piHost[0] != '\0') {
      IPAddress ip;
      if (ip.fromString(_cfg.piHost)) {
        _piIp = ip;
        _hasPiIp = true;
        _sync.setServer(ip, SYNC_PORT_DEFAULT);
      }
    }

    openDiscoverySocket();
    setupHttpRoutes();
    _server.begin();
    Serial.println("[API] HTTP server listening on port 80; Discovery on UDP 4050");
  }

  void poll() {
    _server.handleClient();
    if (WiFi.status() != WL_CONNECTED) return;

    pollDiscovery();

    uint32_t nowMs = millis();
    if (nowMs - _lastHeartbeatMs >= 3000) {
      _lastHeartbeatMs = nowMs;
      sendHeartbeat();
    }
  }

  bool hasPiIp() const { return _hasPiIp; }
  IPAddress piIp() const { return _piIp; }

  String buildStatusJson() const {
    ClockSyncStats cs = _sync.getStats();
    DdpStats ds = _ddp.getStats();

    String j;
    j.reserve(1024);
    j += "{\"type\":\"node_hello\"";
    j += ",\"id\":\"" + _macHex + "\"";
    j += ",\"name\":\"" + MiniJson::escape(_cfg.nodeName) + "\"";
    j += ",\"ip\":\"" + WiFi.localIP().toString() + "\"";
    j += ",\"fw\":\"" TETRANODE_FW_VERSION "\"";
    j += ",\"rssi\":" + String(WiFi.RSSI());
    j += ",\"uptime_s\":" + String(millis() / 1000);
    j += ",\"free_heap\":" + String(ESP.getFreeHeap());
    j += ",\"min_free_heap\":" + String(ESP.getMinFreeHeap());
    j += ",\"wifi_reconnects\":" + String(_wifiReconnects ? (unsigned long)(*_wifiReconnects) : 0UL);
    j += ",\"reset_reason\":\"" + String(_resetReason) + "\"";
    j += ",\"boot_partition\":\"" + String(_otaGuard.partitionLabel()) + "\"";
    j += ",\"ota_state\":\"" + String(_otaGuard.stateString()) + "\"";
    j += ",\"can_rollback\":" + String(_otaGuard.canRollback() ? "true" : "false");
    j += ",\"total_leds\":" + String(_cfg.totalLeds());
    j += ",\"total_channels\":" + String(_cfg.totalChannels());
    j += ",\"max_strips\":" + String(MAX_STRIPS);
    j += ",\"max_brightness\":" + String(_cfg.maxBrightness);
    j += ",\"sync_interval_s\":" + String(_cfg.syncIntervalSec);
    j += ",\"synced\":" + String(cs.synced ? "true" : "false");
    j += ",\"rtt_us\":" + String((long)cs.lastRttUs);
    j += ",\"min_rtt_us\":" + String((long)cs.minRttUs);
    j += ",\"offset_us\":" + String((long long)cs.offsetUs);
    j += ",\"skew_ppm\":" + String(cs.skewPpm, 2);
    j += ",\"sync_count\":" + String(cs.syncCount);
    j += ",\"last_sync_age_ms\":" + String((long)cs.lastSyncAgeMs);
    j += ",\"buf_depth\":" + String(ds.bufDepth);
    j += ",\"buf_cap\":" + String(ds.bufCapacity);
    j += ",\"lead_ms\":" + String(ds.lastLeadMs);
    j += ",\"rx_packets\":" + String(ds.rxPackets);
    j += ",\"rx_frames\":" + String(ds.rxFrames);
    j += ",\"tx_frames\":" + String(ds.txFrames);
    j += ",\"dropped_late\":" + String(ds.droppedLate);
    j += ",\"dropped_full\":" + String(ds.droppedFull);
    j += ",\"frames_incomplete\":" + String(ds.framesIncomplete);
    j += ",\"frames_superseded\":" + String(ds.framesSuperseded);
    j += ",\"playout_error_us\":" + String((long)ds.playoutErrorUs);
    j += ",\"playout_error_p99_us\":" + String((unsigned long)ds.playoutErrorP99Us);
    j += ",\"wire_time_us\":" + String((unsigned long)_led.maxWireTimeUs());
    j += ",\"rmt_duration_us\":" + String((unsigned long)_led.lastRmtDurationUs());
    j += ",\"rmt_errors\":" + String((unsigned long)_led.rmtErrors());
    j += ",\"last_frame_ts\":" + String((unsigned long)ds.lastFrameTs);
    j += ",\"last_pkt_age_ms\":" + String((long)ds.lastPacketAgeMs);
    j += ",\"strips\":";
    j += buildStripsJson();
    j += "}";
    return j;
  }

  String buildConfigJson() const {
    String j;
    j.reserve(768);
    j += "{\"id\":\"" + _macHex + "\"";
    j += ",\"name\":\"" + MiniJson::escape(_cfg.nodeName) + "\"";
    j += ",\"pi_host\":\"" + MiniJson::escape(_cfg.piHost) + "\"";
    j += ",\"sync_interval_s\":" + String(_cfg.syncIntervalSec);
    j += ",\"max_brightness\":" + String(_cfg.maxBrightness);
    j += ",\"max_strips\":" + String(MAX_STRIPS);
    j += ",\"strips\":";
    j += buildStripsJson();
    j += "}";
    return j;
  }

 private:
  NodeConfig& _cfg;
  MultiStripLedDriver& _led;
  ClockSyncClient& _sync;
  DdpReceiver& _ddp;
  OtaRollbackGuard& _otaGuard;
  WebServer _server;
  int _discSock;
  String _macHex;
  IPAddress _piIp;
  bool _hasPiIp;
  uint32_t _lastHeartbeatMs;
  const volatile uint32_t* _wifiReconnects;
  const char* _resetReason;
  ApplyConfigCb _onApplyConfig;
  IdentifyCb _onIdentify;
  OtaStateCb _onOtaState;
  bool _otaOk;
  String _otaError;

  String buildStripsJson() const {
    String j = "[";
    for (int i = 0; i < _cfg.stripCount && i < MAX_STRIPS; i++) {
      if (i > 0) j += ",";
      const StripConfig& s = _cfg.strips[i];
      j += "{\"enabled\":" + String(s.enabled ? "true" : "false");
      j += ",\"pin\":" + String(s.pin);
      j += ",\"count\":" + String(s.count);
      j += ",\"strip_type\":\"" + String(stripTypeName(s.stripType)) + "\"";
      j += ",\"color_order\":\"" + String(colorOrderName(s.colorOrder)) + "\"";
      j += ",\"swap_white\":\"" + String(whiteSwapName(s.swapWhite)) + "\"";
      j += ",\"reversed\":" + String(s.reversed ? "true" : "false");
      j += ",\"start_channel\":" + String(s.startChannel);
      j += "}";
    }
    j += "]";
    return j;
  }

  void sendCorsHeaders() {
    _server.sendHeader("Access-Control-Allow-Origin", "*");
    _server.sendHeader("Access-Control-Allow-Methods", "GET,POST,OPTIONS");
    _server.sendHeader("Access-Control-Allow-Headers", "Content-Type");
  }

  void setupHttpRoutes() {
    _server.onNotFound([this]() {
      sendCorsHeaders();
      if (_server.method() == HTTP_OPTIONS) {
        _server.send(204);
      } else {
        _server.send(404, "application/json", "{\"error\":\"not_found\"}");
      }
    });

    _server.on("/api/status", HTTP_GET, [this]() {
      sendCorsHeaders();
      _server.send(200, "application/json", buildStatusJson());
    });

    _server.on("/api/config", HTTP_GET, [this]() {
      sendCorsHeaders();
      _server.send(200, "application/json", buildConfigJson());
    });

    _server.on("/api/config", HTTP_POST, [this]() {
      sendCorsHeaders();
      String body = _server.arg("plain");
      if (body.length() == 0) {
        _server.send(400, "application/json", "{\"error\":\"empty_body\"}");
        return;
      }

      String sVal;
      long iVal = 0;
      if (MiniJson::getString(body, "name", sVal) && sVal.length() > 0) {
        strlcpy(_cfg.nodeName, sVal.c_str(), sizeof(_cfg.nodeName));
      }
      if (MiniJson::getString(body, "pi_host", sVal)) {
        strlcpy(_cfg.piHost, sVal.c_str(), sizeof(_cfg.piHost));
        if (_cfg.piHost[0] != '\0') {
          IPAddress ip;
          if (ip.fromString(_cfg.piHost)) {
            _piIp = ip;
            _hasPiIp = true;
            _sync.setServer(ip, SYNC_PORT_DEFAULT);
          }
        }
      }
      if (MiniJson::getInt(body, "sync_interval_s", iVal)) {
        _cfg.syncIntervalSec = (uint16_t)constrain(iVal, 5, 600);
        _sync.setSyncInterval(_cfg.syncIntervalSec);
      }
      if (MiniJson::getInt(body, "max_brightness", iVal)) {
        _cfg.maxBrightness = (uint8_t)constrain(iVal, 0, 255);
      }

      // Parse strips array if present
      int stripsKey = MiniJson::findKey(body, "strips");
      if (stripsKey >= 0) {
        int arrStart = body.indexOf('[', stripsKey);
        int arrEnd = (arrStart >= 0) ? body.indexOf(']', arrStart) : -1;
        if (arrStart >= 0 && arrEnd > arrStart) {
          uint8_t newCount = 0;
          int cursor = arrStart + 1;
          while (cursor < arrEnd && newCount < MAX_STRIPS) {
            int objStart = body.indexOf('{', cursor);
            if (objStart < 0 || objStart >= arrEnd) break;
            int objEnd = body.indexOf('}', objStart);
            if (objEnd < 0 || objEnd > arrEnd) break;

            StripConfig sc = {};
            sc.enabled = true;
            sc.pin = DEFAULT_DATA1_PIN;
            sc.count = 0;
            sc.stripType = STRIP_WS281X;
            sc.colorOrder = ORDER_GRB;
            sc.swapWhite = SWAP_NONE;
            sc.reversed = false;
            sc.startChannel = 0xFFFF;

            bool bVal = false;
            if (MiniJson::getBool(body, "enabled", bVal, objStart, objEnd)) sc.enabled = bVal;
            if (MiniJson::getInt(body, "pin", iVal, objStart, objEnd)) sc.pin = (uint8_t)constrain(iVal, 0, 48);
            if (MiniJson::getInt(body, "count", iVal, objStart, objEnd)) sc.count = (uint16_t)constrain(iVal, 0, 2048);
            if (MiniJson::getString(body, "strip_type", sVal, objStart, objEnd)) {
              sc.stripType = parseStripType(sVal);
            } else if (MiniJson::getBool(body, "rgbw", bVal, objStart, objEnd) && bVal) {
              sc.stripType = STRIP_SK6812_RGBW;
            }
            if (MiniJson::getString(body, "color_order", sVal, objStart, objEnd)) sc.colorOrder = parseColorOrder(sVal);
            if (MiniJson::getString(body, "swap_white", sVal, objStart, objEnd)) sc.swapWhite = parseWhiteSwap(sVal);
            if (MiniJson::getBool(body, "reversed", bVal, objStart, objEnd)) sc.reversed = bVal;
            if (MiniJson::getInt(body, "start_channel", iVal, objStart, objEnd) && iVal >= 0) {
              sc.startChannel = (uint16_t)iVal;
            }

            _cfg.strips[newCount++] = sc;
            cursor = objEnd + 1;
          }
          if (newCount > 0) {
            _cfg.stripCount = newCount;
            for (int i = newCount; i < MAX_STRIPS; i++) {
              _cfg.strips[i].enabled = false;
            }
          }
        }
      }

      _cfg.normalizeChannels();
      ConfigStore::save(_cfg);
      if (_onApplyConfig) _onApplyConfig();

      _server.send(200, "application/json", buildConfigJson());
    });

    _server.on("/api/identify", HTTP_POST, [this]() {
      sendCorsHeaders();
      if (_onIdentify) _onIdentify();
      _server.send(200, "application/json", "{\"ok\":true}");
    });

    _server.on("/api/resync", HTTP_POST, [this]() {
      sendCorsHeaders();
      _sync.forceResync();
      _server.send(200, "application/json", "{\"ok\":true}");
    });

    _server.on("/api/reset-stats", HTTP_POST, [this]() {
      sendCorsHeaders();
      _ddp.resetDropStats();
      _server.send(200, "application/json", "{\"ok\":true}");
    });

    _server.on("/api/reboot", HTTP_POST, [this]() {
      sendCorsHeaders();
      _server.send(200, "application/json", "{\"ok\":true,\"rebooting\":true}");
      delay(250);
      ESP.restart();
    });

    _server.on("/api/rollback", HTTP_POST, [this]() {
      sendCorsHeaders();
      String targetPart, err;
      if (!_otaGuard.prepareManualRollback(targetPart, err)) {
        _server.send(400, "application/json",
                     "{\"ok\":false,\"error\":\"" + MiniJson::escape(err.c_str()) + "\"}");
        return;
      }
      _server.send(200, "application/json",
                   "{\"ok\":true,\"rolling_back_to\":\"" + MiniJson::escape(targetPart.c_str()) + "\"}");
      delay(250);
      _otaGuard.executeRollbackReboot();
    });

    // Streaming HTTP multipart OTA firmware update (POST /api/ota with form field 'firmware')
    _server.on(
        "/api/ota",
        HTTP_POST,
        [this]() {
          sendCorsHeaders();
          if (_otaOk && !Update.hasError()) {
            _server.send(200, "application/json",
                         "{\"ok\":true,\"rebooting\":true,\"fw\":\"" TETRANODE_FW_VERSION "\"}");
            delay(300);
            ESP.restart();
          } else {
            if (_onOtaState) _onOtaState(false);
            String errMsg = _otaError.length() ? _otaError : String(Update.errorString());
            _server.send(500, "application/json",
                         "{\"ok\":false,\"error\":\"" + MiniJson::escape(errMsg.c_str()) + "\"}");
          }
        },
        [this]() {
          HTTPUpload& upload = _server.upload();
          if (upload.status == UPLOAD_FILE_START) {
            _otaOk = false;
            _otaError = "";
            if (_onOtaState) _onOtaState(true);
            Serial.printf("[OTA] HTTP update start: %s\n", upload.filename.c_str());
            if (!Update.begin(UPDATE_SIZE_UNKNOWN, U_FLASH)) {
              _otaError = Update.errorString();
              Serial.printf("[OTA] Update.begin failed: %s\n", _otaError.c_str());
            }
          } else if (upload.status == UPLOAD_FILE_WRITE) {
            if (Update.isRunning()) {
              if (Update.write(upload.buf, upload.currentSize) != upload.currentSize) {
                _otaError = Update.errorString();
                Serial.printf("[OTA] Update.write failed: %s\n", _otaError.c_str());
              }
            }
          } else if (upload.status == UPLOAD_FILE_END) {
            if (Update.end(true)) {
              _otaOk = true;
              Serial.printf("[OTA] Success: %u bytes written. Rebooting...\n", upload.totalSize);
            } else {
              _otaError = Update.errorString();
              Serial.printf("[OTA] Update.end failed: %s\n", _otaError.c_str());
            }
          } else if (upload.status == UPLOAD_FILE_ABORTED) {
            Update.abort();
            _otaError = "upload_aborted";
            if (_onOtaState) _onOtaState(false);
            Serial.println("[OTA] Upload aborted");
          }
        });
  }

  void openDiscoverySocket() {
    if (_discSock >= 0) close(_discSock);
    _discSock = socket(AF_INET, SOCK_DGRAM, IPPROTO_UDP);
    if (_discSock < 0) return;

    int reuse = 1;
    setsockopt(_discSock, SOL_SOCKET, SO_REUSEADDR, &reuse, sizeof(reuse));
    int bcast = 1;
    setsockopt(_discSock, SOL_SOCKET, SO_BROADCAST, &bcast, sizeof(bcast));
    int flags = fcntl(_discSock, F_GETFL, 0);
    fcntl(_discSock, F_SETFL, flags | O_NONBLOCK);

    struct sockaddr_in addr = {};
    addr.sin_family = AF_INET;
    addr.sin_port = htons(DISCOVERY_PORT);
    addr.sin_addr.s_addr = htonl(INADDR_ANY);
    bind(_discSock, (struct sockaddr*)&addr, sizeof(addr));
  }

  void pollDiscovery() {
    if (_discSock < 0) return;
    char buf[512];
    struct sockaddr_in from;
    socklen_t fromLen = sizeof(from);

    while (true) {
      int n = recvfrom(_discSock, buf, sizeof(buf) - 1, 0, (struct sockaddr*)&from, &fromLen);
      if (n <= 0) break;
      buf[n] = '\0';
      String msg(buf);
      String type;
      if (MiniJson::getString(msg, "type", type) && type == "pi_hello") {
        // Learn Pi IP automatically unless static pi_host is configured
        if (_cfg.piHost[0] == '\0') {
          IPAddress senderIp(from.sin_addr.s_addr);
          long syncPort = SYNC_PORT_DEFAULT;
          MiniJson::getInt(msg, "sync_port", syncPort);
          _piIp = senderIp;
          _hasPiIp = true;
          _sync.setServer(senderIp, (uint16_t)syncPort);
        }
      }
    }
  }

  void sendHeartbeat() {
    if (_discSock < 0) return;
    String payload = buildStatusJson();

    struct sockaddr_in dest = {};
    dest.sin_family = AF_INET;
    dest.sin_port = htons(DISCOVERY_PORT);
    if (_hasPiIp) {
      dest.sin_addr.s_addr = (uint32_t)_piIp;
    } else {
      dest.sin_addr.s_addr = htonl(INADDR_BROADCAST);
    }
    sendto(_discSock, payload.c_str(), payload.length(), 0, (struct sockaddr*)&dest, sizeof(dest));
  }
};
