#pragma once

#include <Arduino.h>
#include <WiFi.h>
#include <esp_wifi.h>
#include <WebServer.h>
#include <Update.h>
#include <lwip/sockets.h>
#include <fcntl.h>
#include <mbedtls/aes.h>
#include <mbedtls/sha256.h>
#include <mbedtls/platform_util.h>
#include "config.h"
#include "led_driver.h"
#include "clock_sync.h"
#include "ddp_receiver.h"
#include "ota_rollback.h"
#include "relay_controller.h"
#include "security.h"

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

inline bool getUint64(const String& json, const char* key, uint64_t& out, int start = 0, int end = -1) {
  int p = findKey(json, key, start, end);
  if (p < 0) return false;
  if (end < 0 || end > (int)json.length()) end = json.length();
  while (p < end && isspace((unsigned char)json[p])) p++;
  if (p >= end) return false;
  if (json[p] == '"') p++;
  uint64_t val = 0;
  bool any = false;
  while (p < end && isdigit((unsigned char)json[p])) {
    val = val * 10ULL + (uint64_t)(json[p] - '0');
    any = true;
    p++;
  }
  if (!any) return false;
  out = val;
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
  typedef bool (*ApplyConfigCb)();
  typedef void (*IdentifyCb)();
  typedef void (*OtaStateCb)(bool active);
  typedef void (*SecChangedCb)();
  typedef void (*RelayConfigCb)();
  typedef void (*WakeCb)();

  NodeControlApi(NodeConfig& cfg, MultiStripLedDriver& led, ClockSyncClient& sync,
                 DdpReceiver& ddp, OtaRollbackGuard& otaGuard, TetraSecurity& sec)
      : _cfg(cfg),
        _led(led),
        _sync(sync),
        _ddp(ddp),
        _otaGuard(otaGuard),
        _sec(sec),
        _server(80),
        _discSock(-1),
        _hasPiIp(false),
        _lastPiEpochId(""),
        _lastHeartbeatMs(0),
        _wifiReconnects(nullptr),
        _resetReason("unknown"),
        _onApplyConfig(nullptr),
        _onIdentify(nullptr),
        _onOtaState(nullptr),
        _onSecChanged(nullptr),
        _relay(nullptr),
        _onRelayConfig(nullptr),
        _onWake(nullptr),
        _otaOk(false),
        _otaHttpStatus(500),
        _otaError(""),
        _otaActive(false),
        _otaVerifyPtSha(false),
        _otaVerifyCtSha(false),
        _otaEncrypted(false),
        _otaCtrOff(0) {
    memset(_otaExpectedPtSha, 0, sizeof(_otaExpectedPtSha));
    memset(_otaExpectedCtSha, 0, sizeof(_otaExpectedCtSha));
    memset(_otaNonceCtr, 0, sizeof(_otaNonceCtr));
    memset(_otaStreamBlock, 0, sizeof(_otaStreamBlock));
    mbedtls_sha256_init(&_otaPtShaCtx);
    mbedtls_sha256_init(&_otaCtShaCtx);
    mbedtls_aes_init(&_otaAesCtx);
  }

  void setSystemTelemetry(const volatile uint32_t* wifiReconnects, const char* resetReason) {
    _wifiReconnects = wifiReconnects;
    _resetReason = resetReason ? resetReason : "unknown";
  }

  void setRelayHooks(const RelayController* relay, RelayConfigCb relayCfgCb, WakeCb wakeCb) {
    _relay = relay;
    _onRelayConfig = relayCfgCb;
    _onWake = wakeCb;
  }

  void begin(const String& macHex, ApplyConfigCb applyCb, IdentifyCb identifyCb,
             OtaStateCb otaCb = nullptr, SecChangedCb secCb = nullptr) {
    _macHex = macHex;
    _macHex.toLowerCase();
    _onApplyConfig = applyCb;
    _onIdentify = identifyCb;
    _onOtaState = otaCb;
    _onSecChanged = secCb;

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

  // Core 1: HTTP control server only (zero periodic crypto or UDP allocations on the RMT core!)
  void pollHttp() {
    _server.handleClient();
  }

  // Core 0: UDP discovery & encrypted heartbeats (serialized with DDP/Sync on Core 0 so
  // Hardware AES/SHA never contends across cores and Core 1 RMT LED output stays 100% glitch-free!)
  void pollNetwork() {
    if (WiFi.status() != WL_CONNECTED) return;

    pollDiscovery();

    uint32_t nowMs = millis();
    if (nowMs - _lastHeartbeatMs >= 3000) {
      _lastHeartbeatMs = nowMs;
      sendHeartbeat();
    }
  }

  void poll() {
    pollHttp();
    pollNetwork();
  }

  bool hasPiIp() const { return _hasPiIp; }
  IPAddress piIp() const { return _piIp; }

  String buildSecurityJson() const {
    SecCounters sc = _sec.getCounters();
    String j;
    j.reserve(512);
    j += "{\"id\":\"" + _macHex + "\"";
    j += ",\"fw\":\"" TETRANODE_FW_VERSION "\"";
    j += ",\"sec_mode\":\"" + String(secModeName(_sec.mode())) + "\"";
    j += ",\"sec_paired\":" + String(_sec.isPaired() ? "true" : "false");
    j += ",\"key_fp\":\"" + _sec.keyFingerprint() + "\"";
    j += ",\"arduino_ota_enabled\":" + String(_sec.requiresAuth() ? "false" : "true");
    j += ",\"sec_http_err\":" + String((unsigned long)sc.httpAuthErrors);
    j += ",\"sec_ddp_err\":" + String((unsigned long)sc.ddpAuthErrors);
    j += ",\"sec_replay_drop\":" + String((unsigned long)sc.ddpReplayDrops);
    j += ",\"sec_sync_err\":" + String((unsigned long)sc.syncAuthErrors);
    j += ",\"sec_disc_err\":" + String((unsigned long)sc.discAuthErrors);
    j += ",\"hw_sec\":" + _sec.buildHwSecJson();
    j += "}";
    return j;
  }

  String buildStatusJson(bool includeDiscAuth = false) const {
    ClockSyncStats cs = _sync.getStats();
    DdpStats ds = _ddp.getStats();
    SecCounters sc = _sec.getCounters();
    uint32_t uptimeMs = millis();
    String ipStr = WiFi.localIP().toString();

    String j;
    j.reserve(1536);
    j += "{\"type\":\"node_hello\"";
    j += ",\"id\":\"" + _macHex + "\"";
    j += ",\"name\":\"" + MiniJson::escape(_cfg.nodeName) + "\"";
    j += ",\"ip\":\"" + ipStr + "\"";
    j += ",\"fw\":\"" TETRANODE_FW_VERSION "\"";
    j += ",\"rssi\":" + String(WiFi.RSSI());
    if (!includeDiscAuth) {
      wifi_ps_type_t psType = WIFI_PS_NONE;
      int8_t txQdbm = 0;
      wifi_bandwidth_t bw = WIFI_BW_HT20;
      esp_wifi_get_ps(&psType);
      esp_wifi_get_max_tx_power(&txQdbm);
      esp_wifi_get_bandwidth(WIFI_IF_STA, &bw);
      j += ",\"wifi_bssid\":\"" + WiFi.BSSIDstr() + "\"";
      j += ",\"wifi_ch\":" + String(WiFi.channel());
      j += ",\"wifi_ps\":" + String((int)psType);
      j += ",\"wifi_tx_qdbm\":" + String((int)txQdbm);
      j += ",\"wifi_bw\":" + String(bw == WIFI_BW_HT40 ? 40 : 20);
    }
    j += ",\"uptime_s\":" + String(uptimeMs / 1000);
    j += ",\"free_heap\":" + String(ESP.getFreeHeap());
    j += ",\"min_free_heap\":" + String(ESP.getMinFreeHeap());
    j += ",\"wifi_reconnects\":" + String(_wifiReconnects ? (unsigned long)(*_wifiReconnects) : 0UL);
    j += ",\"reset_reason\":\"" + String(_resetReason) + "\"";
    j += ",\"boot_partition\":\"" + String(_otaGuard.partitionLabel()) + "\"";
    j += ",\"ota_state\":\"" + String(_otaGuard.stateString()) + "\"";
    j += ",\"can_rollback\":" + String(_otaGuard.canRollback() ? "true" : "false");
    j += ",\"sec_mode\":\"" + String(secModeName(_sec.mode())) + "\"";
    j += ",\"sec_paired\":" + String(_sec.isPaired() ? "true" : "false");
    j += ",\"key_fp\":\"" + _sec.keyFingerprint() + "\"";
    j += ",\"sec_http_err\":" + String((unsigned long)sc.httpAuthErrors);
    j += ",\"sec_ddp_err\":" + String((unsigned long)sc.ddpAuthErrors);
    j += ",\"sec_replay_drop\":" + String((unsigned long)sc.ddpReplayDrops);
    j += ",\"sec_sync_err\":" + String((unsigned long)sc.syncAuthErrors);
    j += ",\"sec_disc_err\":" + String((unsigned long)sc.discAuthErrors);
    j += ",\"hw_sec\":" + _sec.buildHwSecJson();
    if (includeDiscAuth && _sec.isPaired()) {
      String tag = _sec.signNodeHello(ipStr, uptimeMs);
      if (tag.length() > 0) {
        j += ",\"disc_ts\":" + String((unsigned long)uptimeMs);
        j += ",\"disc_auth\":\"" + tag + "\"";
      }
    }
    j += ",\"total_leds\":" + String(_cfg.totalLeds());
    j += ",\"total_channels\":" + String(_cfg.totalChannels());
    j += ",\"max_total_channels\":" + String(MAX_TOTAL_CHANNELS);
    j += ",\"max_strips\":" + String(MAX_STRIPS);
    j += ",\"active_strips\":" + String(_led.activeStripCount());
    j += ",\"rmt_init_ok\":" + String(_led.initOk() ? "true" : "false");
    j += ",\"max_brightness\":" + String(_cfg.maxBrightness);
    j += ",\"frame_interp\":" + String(_cfg.frameInterp ? "true" : "false");
    j += ",\"temporal_dither\":" + String(_cfg.temporalDither ? "true" : "false");
    j += ",\"white_dither\":" + String(_cfg.whiteDither ? "true" : "false");
    const char* rState = _relay ? _relay->stateStr() : "disabled";
    j += ",\"relay_enabled\":" + String(_cfg.relayEnabled ? "true" : "false");
    j += ",\"relay_state\":\"" + String(rState) + "\"";
    if (_cfg.relayEnabled) {
      j += ",\"relay_pin\":" + String(_cfg.relayPin);
      j += ",\"relay_invert\":" + String(_cfg.relayInvert ? "true" : "false");
      j += ",\"relay_power_save\":" + String(_cfg.relayPowerSave ? "true" : "false");
      j += ",\"relay_idle_off_s\":" + String((unsigned long)_cfg.relayIdleOffSec);
      j += ",\"relay_boot_delay_ms\":" + String(_cfg.relayBootDelayMs);
      j += ",\"relay_on\":" + String((_relay && _relay->isEnergized()) ? "true" : "false");
    }
    if (_cfg.ethOffPin >= 0) {
      j += ",\"eth_off_pin\":" + String((int)_cfg.ethOffPin);
    }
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
    j += ",\"interp_frames\":" + String(ds.interpFrames);
    j += ",\"interp_fps\":" + String(ds.interpFps);
    j += ",\"max_interp_fps\":" + String(ds.maxInterpFps);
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
    j += ",\"frame_interp\":" + String(_cfg.frameInterp ? "true" : "false");
    j += ",\"temporal_dither\":" + String(_cfg.temporalDither ? "true" : "false");
    j += ",\"white_dither\":" + String(_cfg.whiteDither ? "true" : "false");
    j += ",\"relay_enabled\":" + String(_cfg.relayEnabled ? "true" : "false");
    j += ",\"relay_pin\":" + String(_cfg.relayPin);
    j += ",\"relay_invert\":" + String(_cfg.relayInvert ? "true" : "false");
    j += ",\"relay_power_save\":" + String(_cfg.relayPowerSave ? "true" : "false");
    j += ",\"relay_idle_off_s\":" + String((unsigned long)_cfg.relayIdleOffSec);
    j += ",\"relay_boot_delay_ms\":" + String(_cfg.relayBootDelayMs);
    j += ",\"relay_state\":\"" + String(_relay ? _relay->stateStr() : "disabled") + "\"";
    j += ",\"eth_off_pin\":" + String((int)_cfg.ethOffPin);
    j += ",\"max_strips\":" + String(MAX_STRIPS);
    j += ",\"active_strips\":" + String(_led.activeStripCount());
    j += ",\"rmt_init_ok\":" + String(_led.initOk() ? "true" : "false");
    j += ",\"sec_mode\":\"" + String(secModeName(_sec.mode())) + "\"";
    j += ",\"sec_paired\":" + String(_sec.isPaired() ? "true" : "false");
    j += ",\"key_fp\":\"" + _sec.keyFingerprint() + "\"";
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
  TetraSecurity& _sec;
  WebServer _server;
  int _discSock;
  String _macHex;
  IPAddress _piIp;
  bool _hasPiIp;
  String _lastPiEpochId;
  uint32_t _lastHeartbeatMs;
  const volatile uint32_t* _wifiReconnects;
  const char* _resetReason;
  ApplyConfigCb _onApplyConfig;
  IdentifyCb _onIdentify;
  OtaStateCb _onOtaState;
  SecChangedCb _onSecChanged;
  const RelayController* _relay;
  RelayConfigCb _onRelayConfig;
  WakeCb _onWake;

  // Streaming OTA state (with hardware SHA-256 verification + optional AES-256-CTR decrypt)
  bool _otaOk;
  int _otaHttpStatus;
  String _otaError;
  bool _otaActive;
  bool _otaVerifyPtSha;
  bool _otaVerifyCtSha;
  bool _otaEncrypted;
  uint8_t _otaExpectedPtSha[32];
  uint8_t _otaExpectedCtSha[32];
  mbedtls_sha256_context _otaPtShaCtx;
  mbedtls_sha256_context _otaCtShaCtx;
  mbedtls_aes_context _otaAesCtx;
  size_t _otaCtrOff;
  uint8_t _otaNonceCtr[16];
  uint8_t _otaStreamBlock[16];

  void resetOtaCrypto() {
    mbedtls_sha256_free(&_otaPtShaCtx);
    mbedtls_sha256_init(&_otaPtShaCtx);
    mbedtls_sha256_free(&_otaCtShaCtx);
    mbedtls_sha256_init(&_otaCtShaCtx);
    mbedtls_aes_free(&_otaAesCtx);
    mbedtls_aes_init(&_otaAesCtx);
    mbedtls_platform_zeroize(_otaNonceCtr, sizeof(_otaNonceCtr));
    mbedtls_platform_zeroize(_otaStreamBlock, sizeof(_otaStreamBlock));
    _otaCtrOff = 0;
    _otaActive = false;
    _otaVerifyPtSha = false;
    _otaVerifyCtSha = false;
    _otaEncrypted = false;
  }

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

  void sendSecurityHeaders() {
    _server.sendHeader("X-Content-Type-Options", "nosniff");
    _server.sendHeader("Cache-Control", "no-store");
    // Only allow wildcard CORS in legacy open mode; block drive-by browser LAN CSRF when secured!
    if (!_sec.requiresAuth()) {
      _server.sendHeader("Access-Control-Allow-Origin", "*");
      _server.sendHeader("Access-Control-Allow-Methods", "GET,POST,OPTIONS");
      _server.sendHeader("Access-Control-Allow-Headers", "Content-Type,X-Tetra-Nonce,X-Tetra-Auth,X-Tetra-Body-SHA256");
    }
  }

  // Send JSON response — encrypted with Hardware AES-256-GCM when in encrypted mode
  void sendProtectedJson(int code, const char* method, const char* path,
                         const String& nonceHex, const String& plainJson) {
    if (_sec.requiresEncryption() && nonceHex.length() == 32) {
      String encEnv;
      if (_sec.encryptHttpResponse(method, path, nonceHex, plainJson, encEnv)) {
        _server.send(code, "application/json", encEnv);
        return;
      }
    }
    _server.send(code, "application/json", plainJson);
  }

  // Verify challenge-response HMAC and unwrap AES-256-GCM JSON envelope when present/required
  bool requireAuthenticatedRequest(const char* method, const char* path,
                                   String& plainBodyOut,
                                   String& nonceOut,
                                   bool forceRequireAuth = false) {
    String rawBody = _server.arg("plain");
    String nonceHex = _server.header("X-Tetra-Nonce");
    String authHex = _server.header("X-Tetra-Auth");
    String bodyShaHex = _server.header("X-Tetra-Body-SHA256");
    nonceOut = nonceHex;

    bool mustAuth = forceRequireAuth || _sec.requiresAuth();
    bool hasAuthHeaders = (nonceHex.length() > 0 || authHex.length() > 0);

    if (mustAuth || (hasAuthHeaders && _sec.isPaired())) {
      int st = 401;
      String err;
      if (!_sec.verifyHttpAuth(method, path, nonceHex,
                               reinterpret_cast<const uint8_t*>(rawBody.c_str()),
                               rawBody.length(), bodyShaHex, authHex, st, err)) {
        _server.send(st, "application/json",
                     "{\"ok\":false,\"error\":\"" + MiniJson::escape(err.c_str()) + "\"}");
        return false;
      }
    }

    // Check if body is an AES-256-GCM encrypted envelope
    long encFlag = 0;
    bool isEncryptedEnvelope = (rawBody.length() > 0 &&
                                MiniJson::getInt(rawBody, "enc", encFlag) &&
                                encFlag == 1);
    if (isEncryptedEnvelope) {
      String ivHex, ctB64, tagHex, err;
      if (!MiniJson::getString(rawBody, "iv", ivHex) ||
          !MiniJson::getString(rawBody, "ct", ctB64) ||
          !MiniJson::getString(rawBody, "tag", tagHex)) {
        _server.send(400, "application/json", "{\"ok\":false,\"error\":\"malformed_enc_envelope\"}");
        return false;
      }
      if (!_sec.decryptHttpEnvelope(method, path, nonceHex, ivHex, ctB64, tagHex, plainBodyOut, err)) {
        _server.send(401, "application/json",
                     "{\"ok\":false,\"error\":\"" + MiniJson::escape(err.c_str()) + "\"}");
        return false;
      }
      return true;
    }

    if (_sec.requiresEncryption() && rawBody.length() > 0) {
      _server.send(400, "application/json", "{\"ok\":false,\"error\":\"encryption_required\"}");
      return false;
    }

    plainBodyOut = rawBody;
    return true;
  }

  void setupHttpRoutes() {
    static const char* HEADER_KEYS[] = {
      "X-Tetra-Nonce",
      "X-Tetra-Auth",
      "X-Tetra-Body-SHA256",
      "X-Tetra-OTA-SHA256",
      "X-Tetra-OTA-CT-SHA256",
      "X-Tetra-OTA-Enc",
      "X-Tetra-OTA-IV"
    };
    _server.collectHeaders(HEADER_KEYS, 7);

    _server.onNotFound([this]() {
      sendSecurityHeaders();
      if (_server.method() == HTTP_OPTIONS) {
        _server.send(204);
      } else {
        _server.send(404, "application/json", "{\"error\":\"not_found\"}");
      }
    });

    _server.on("/api/auth/challenge", HTTP_GET, [this]() {
      sendSecurityHeaders();
      String nonce = _sec.issueChallengeHex();
      String j = "{\"nonce\":\"" + nonce + "\""
                 ",\"id\":\"" + _macHex + "\""
                 ",\"sec_mode\":\"" + String(secModeName(_sec.mode())) + "\""
                 ",\"sec_paired\":" + String(_sec.isPaired() ? "true" : "false") +
                 ",\"key_fp\":\"" + _sec.keyFingerprint() + "\"}";
      _server.send(200, "application/json", j);
    });

    _server.on("/api/security", HTTP_GET, [this]() {
      sendSecurityHeaders();
      String unused, nonce;
      if (!requireAuthenticatedRequest("GET", "/api/security", unused, nonce)) return;
      sendProtectedJson(200, "GET", "/api/security", nonce, buildSecurityJson());
    });

    _server.on("/api/security", HTTP_POST, [this]() {
      sendSecurityHeaders();
      // If already paired, ALWAYS require valid challenge-response HMAC with current key!
      // If unpaired, allow initial over-LAN pairing cleanly from TetraManager.
      String body, nonce;
      if (!requireAuthenticatedRequest("POST", "/api/security", body, nonce, _sec.isPaired())) {
        return;
      }
      if (body.length() == 0) {
        _server.send(400, "application/json", "{\"ok\":false,\"error\":\"empty_body\"}");
        return;
      }

      bool doReset = false;
      if (MiniJson::getBool(body, "reset", doReset) && doReset) {
        _sec.resetSecurity();
        if (_onSecChanged) _onSecChanged();
        Serial.println("[SEC] Security reset to OPEN via authenticated HTTP API");
        _server.send(200, "application/json", buildSecurityJson());
        return;
      }

      String modeStr;
      bool hasMode = MiniJson::getString(body, "sec_mode", modeStr);
      SecMode targetMode = hasMode ? (SecMode)parseSecMode(modeStr) : _sec.mode();

      String keyHex;
      String fleetPass;
      if (MiniJson::getString(body, "node_key", keyHex) && keyHex.length() > 0) {
        if (!hasMode && targetMode == SEC_OPEN) targetMode = SEC_AUTH;
        if (!_sec.setNodeKeyHex(keyHex, targetMode)) {
          _server.send(400, "application/json", "{\"ok\":false,\"error\":\"invalid_node_key\"}");
          return;
        }
        Serial.printf("[SEC] Node key updated via HTTP (mode=%s, fp=%s)\n",
                      secModeName(_sec.mode()), _sec.keyFingerprint().c_str());
      } else if (MiniJson::getString(body, "fleet_password", fleetPass) && fleetPass.length() > 0) {
        if (!hasMode && targetMode == SEC_OPEN) targetMode = SEC_AUTH;
        bool ok = _sec.pairWithFleetPassword(fleetPass, targetMode);
        if (!ok) {
          _server.send(400, "application/json", "{\"ok\":false,\"error\":\"pair_failed\"}");
          return;
        }
        Serial.printf("[SEC] Paired via fleet password (mode=%s, fp=%s)\n",
                      secModeName(_sec.mode()), _sec.keyFingerprint().c_str());
      } else if (hasMode) {
        if (!_sec.setMode(targetMode)) {
          _server.send(400, "application/json", "{\"ok\":false,\"error\":\"key_required_for_mode\"}");
          return;
        }
        Serial.printf("[SEC] Security mode updated to %s\n", secModeName(_sec.mode()));
      } else {
        _server.send(400, "application/json", "{\"ok\":false,\"error\":\"no_security_changes\"}");
        return;
      }

      if (_onSecChanged) _onSecChanged();
      _sync.forceResync();
      sendProtectedJson(200, "POST", "/api/security", nonce, buildSecurityJson());
    });

    _server.on("/api/status", HTTP_GET, [this]() {
      sendSecurityHeaders();
      String unused, nonce;
      if (!requireAuthenticatedRequest("GET", "/api/status", unused, nonce)) return;
      sendProtectedJson(200, "GET", "/api/status", nonce, buildStatusJson(false));
    });

    _server.on("/api/config", HTTP_GET, [this]() {
      sendSecurityHeaders();
      String unused, nonce;
      if (!requireAuthenticatedRequest("GET", "/api/config", unused, nonce)) return;
      sendProtectedJson(200, "GET", "/api/config", nonce, buildConfigJson());
    });

    _server.on("/api/config", HTTP_POST, [this]() {
      sendSecurityHeaders();
      String body, nonce;
      if (!requireAuthenticatedRequest("POST", "/api/config", body, nonce)) return;
      if (body.length() == 0) {
        _server.send(400, "application/json", "{\"error\":\"empty_body\"}");
        return;
      }

      // Stage the entire update into `nextCfg` before mutating live `_cfg` / hardware!
      NodeConfig prevCfg = _cfg;
      NodeConfig nextCfg = _cfg;
      String sVal;
      long iVal = 0;
      if (MiniJson::getString(body, "name", sVal) && sVal.length() > 0) {
        strlcpy(nextCfg.nodeName, sVal.c_str(), sizeof(nextCfg.nodeName));
      }
      bool piHostChanged = false;
      IPAddress nextPiIp;
      if (MiniJson::getString(body, "pi_host", sVal)) {
        strlcpy(nextCfg.piHost, sVal.c_str(), sizeof(nextCfg.piHost));
        if (nextCfg.piHost[0] != '\0' && nextPiIp.fromString(nextCfg.piHost)) {
          piHostChanged = true;
        }
      }
      if (MiniJson::getInt(body, "sync_interval_s", iVal)) {
        nextCfg.syncIntervalSec = (uint16_t)constrain(iVal, 5, 600);
      }
      if (MiniJson::getInt(body, "max_brightness", iVal)) {
        nextCfg.maxBrightness = (uint8_t)constrain(iVal, 0, 255);
      }
      bool bInterp = false;
      if (MiniJson::getBool(body, "frame_interp", bInterp)) {
        nextCfg.frameInterp = bInterp;
      }
      bool bTdither = false;
      if (MiniJson::getBool(body, "temporal_dither", bTdither)) {
        nextCfg.temporalDither = bTdither;
      }
      bool bWdither = false;
      if (MiniJson::getBool(body, "white_dither", bWdither)) {
        nextCfg.whiteDither = bWdither;
      }

      bool relayChanged = false;
      bool bRelay = false;
      if (MiniJson::getBool(body, "relay_enabled", bRelay)) {
        nextCfg.relayEnabled = bRelay;
        relayChanged = true;
      }
      if (MiniJson::getInt(body, "relay_pin", iVal)) {
        nextCfg.relayPin = (uint8_t)constrain(iVal, 0, 48);
        relayChanged = true;
      }
      if (MiniJson::getBool(body, "relay_invert", bRelay)) {
        nextCfg.relayInvert = bRelay;
        relayChanged = true;
      }
      if (MiniJson::getInt(body, "relay_idle_off_s", iVal)) {
        if (iVal <= 0) {
          nextCfg.relayPowerSave = false;
        } else {
          nextCfg.relayIdleOffSec = (uint32_t)constrain(iVal, 5, 86400);
        }
        relayChanged = true;
      }
      if (MiniJson::getBool(body, "relay_power_save", bRelay)) {
        nextCfg.relayPowerSave = bRelay;
        relayChanged = true;
      }
      if (MiniJson::getInt(body, "relay_boot_delay_ms", iVal)) {
        nextCfg.relayBootDelayMs = (uint16_t)constrain(iVal, 0, 5000);
        relayChanged = true;
      }
      if (MiniJson::getInt(body, "eth_off_pin", iVal)) {
        nextCfg.ethOffPin = (iVal >= 0 && iVal <= 48) ? (int8_t)iVal : (int8_t)-1;
        relayChanged = true;
      }

      // Parse strips array completely before committing; reject oversized lists or malformed arrays!
      int stripsKey = MiniJson::findKey(body, "strips");
      if (stripsKey >= 0) {
        int arrStart = body.indexOf('[', stripsKey);
        int arrEnd = (arrStart >= 0) ? body.indexOf(']', arrStart) : -1;
        if (arrStart < 0 || arrEnd <= arrStart) {
          sendProtectedJson(
              400, "POST", "/api/config", nonce,
              "{\"error\":\"Malformed strips array\"}");
          return;
        }
        StripConfig parsedStrips[MAX_STRIPS];
        uint8_t newCount = 0;
        uint16_t totalEntries = 0;
        uint32_t rawMaxEnd = 0;
        uint32_t rawCursor = 0;
        int cursor = arrStart + 1;
        while (cursor < arrEnd) {
          int objStart = body.indexOf('{', cursor);
          if (objStart < 0 || objStart >= arrEnd) break;
          int objEnd = body.indexOf('}', objStart);
          if (objEnd < 0 || objEnd > arrEnd) {
            sendProtectedJson(
                400, "POST", "/api/config", nonce,
                "{\"error\":\"Malformed strip object in strips array\"}");
            return;
          }
          totalEntries++;
          if (totalEntries > MAX_STRIPS) {
            sendProtectedJson(
                400,
                "POST",
                "/api/config",
                nonce,
                "{\"error\":\"Strip count exceeds hardware max_strips (" + String(MAX_STRIPS) +
                    ")\",\"max_strips\":" + String(MAX_STRIPS) +
                    ",\"requested_strips\":" + String(totalEntries) + "}");
            return;
          }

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

          if (sc.enabled && sc.count > 0) {
            for (int k = 0; k < newCount; k++) {
              if (parsedStrips[k].enabled && parsedStrips[k].count > 0 && parsedStrips[k].pin == sc.pin) {
                sendProtectedJson(
                    400, "POST", "/api/config", nonce,
                    "{\"error\":\"Duplicate enabled strip GPIO pin " + String(sc.pin) + "\"}");
                return;
              }
            }
            uint32_t len = (uint32_t)sc.count * stripDdpChannels(sc.stripType);
            uint32_t st = (sc.startChannel == 0xFFFF) ? rawCursor : (uint32_t)sc.startChannel;
            uint32_t en = st + len;
            if (en > rawMaxEnd) rawMaxEnd = en;
            rawCursor = en;
          }
          parsedStrips[newCount++] = sc;
          cursor = objEnd + 1;
        }
        if (rawMaxEnd > MAX_TOTAL_CHANNELS) {
          sendProtectedJson(
              400,
              "POST",
              "/api/config",
              nonce,
              "{\"error\":\"Strip layout exceeds max_total_channels (" + String(MAX_TOTAL_CHANNELS) + ")\"}");
          return;
        }
        // Explicit empty `strips: []` intentionally clears all configured strip outputs.
        for (int i = 0; i < newCount; i++) {
          nextCfg.strips[i] = parsedStrips[i];
        }
        nextCfg.stripCount = newCount;
        for (int i = newCount; i < MAX_STRIPS; i++) {
          nextCfg.strips[i].enabled = false;
          nextCfg.strips[i].count = 0;
        }
      }

      nextCfg.normalizeChannels();
      _cfg = nextCfg;
      if (piHostChanged) {
        _piIp = nextPiIp;
        _hasPiIp = true;
        _sync.setServer(nextPiIp, SYNC_PORT_DEFAULT);
      }

      if (stripsKey >= 0) {
        bool applyOk = _onApplyConfig ? _onApplyConfig() : true;
        if (!applyOk) {
          // Roll back to previous working hardware configuration on RMT init failure!
          _cfg = prevCfg;
          if (_onApplyConfig) _onApplyConfig();
          sendProtectedJson(
              500,
              "POST",
              "/api/config",
              nonce,
              "{\"error\":\"RMT hardware initialization failed for requested strip layout; previous config restored\",\"max_strips\":" +
                  String(MAX_STRIPS) + ",\"active_strips\":" + String(_led.activeStripCount()) + "}");
          return;
        }
      } else {
        _led.setMaxBrightness(_cfg.maxBrightness);
        _ddp.setInterpEnabled(_cfg.frameInterp);
        _ddp.setTemporalDither(_cfg.temporalDither);
        _ddp.setWhiteDither(_cfg.whiteDither);
        _sync.setSyncInterval(_cfg.syncIntervalSec);
        if (relayChanged && _onRelayConfig) _onRelayConfig();
      }
      ConfigStore::save(_cfg);

      sendProtectedJson(200, "POST", "/api/config", nonce, buildConfigJson());
    });

    _server.on("/api/identify", HTTP_POST, [this]() {
      sendSecurityHeaders();
      String unused, nonce;
      if (!requireAuthenticatedRequest("POST", "/api/identify", unused, nonce)) return;
      if (_onIdentify) _onIdentify();
      sendProtectedJson(200, "POST", "/api/identify", nonce, "{\"ok\":true}");
    });

    _server.on("/api/wake", HTTP_POST, [this]() {
      sendSecurityHeaders();
      String unused, nonce;
      if (!requireAuthenticatedRequest("POST", "/api/wake", unused, nonce)) return;
      if (_onWake) _onWake();
      const char* rState = _relay ? _relay->stateStr() : "disabled";
      sendProtectedJson(200, "POST", "/api/wake", nonce,
                        "{\"ok\":true,\"relay_state\":\"" + String(rState) + "\"}");
    });

    _server.on("/api/resync", HTTP_POST, [this]() {
      sendSecurityHeaders();
      String unused, nonce;
      if (!requireAuthenticatedRequest("POST", "/api/resync", unused, nonce)) return;
      _sync.forceResync();
      sendProtectedJson(200, "POST", "/api/resync", nonce, "{\"ok\":true}");
    });

    _server.on("/api/reset-stats", HTTP_POST, [this]() {
      sendSecurityHeaders();
      String unused, nonce;
      if (!requireAuthenticatedRequest("POST", "/api/reset-stats", unused, nonce)) return;
      _ddp.resetDropStats();
      _sec.resetCounters();
      sendProtectedJson(200, "POST", "/api/reset-stats", nonce, "{\"ok\":true}");
    });

    _server.on("/api/reboot", HTTP_POST, [this]() {
      sendSecurityHeaders();
      String unused, nonce;
      if (!requireAuthenticatedRequest("POST", "/api/reboot", unused, nonce)) return;
      sendProtectedJson(200, "POST", "/api/reboot", nonce, "{\"ok\":true,\"rebooting\":true}");
      delay(250);
      ESP.restart();
    });

    _server.on("/api/rollback", HTTP_POST, [this]() {
      sendSecurityHeaders();
      String unused, nonce;
      if (!requireAuthenticatedRequest("POST", "/api/rollback", unused, nonce)) return;
      String targetPart, err;
      if (!_otaGuard.prepareManualRollback(targetPart, err)) {
        _server.send(400, "application/json",
                     "{\"ok\":false,\"error\":\"" + MiniJson::escape(err.c_str()) + "\"}");
        return;
      }
      sendProtectedJson(200, "POST", "/api/rollback", nonce,
                        "{\"ok\":true,\"rolling_back_to\":\"" + MiniJson::escape(targetPart.c_str()) + "\"}");
      delay(250);
      _otaGuard.executeRollbackReboot();
    });

    // Authenticated, SHA-256 integrity-verified & optional hardware AES-256-CTR encrypted HTTP OTA
    _server.on(
        "/api/ota",
        HTTP_POST,
        [this]() {
          sendSecurityHeaders();
          if (_otaOk && !Update.hasError()) {
            _server.send(200, "application/json",
                         "{\"ok\":true,\"rebooting\":true,\"fw\":\"" TETRANODE_FW_VERSION "\"}");
            delay(300);
            ESP.restart();
          } else {
            if (_onOtaState) _onOtaState(false);
            String errMsg = _otaError.length() ? _otaError : String(Update.errorString());
            int status = (_otaHttpStatus >= 400 && _otaHttpStatus < 600) ? _otaHttpStatus : 500;
            _server.send(status, "application/json",
                         "{\"ok\":false,\"error\":\"" + MiniJson::escape(errMsg.c_str()) + "\"}");
          }
        },
        [this]() {
          HTTPUpload& upload = _server.upload();
          if (upload.status == UPLOAD_FILE_START) {
            resetOtaCrypto();
            _otaOk = false;
            _otaHttpStatus = 500;
            _otaError = "";

            String nonceHex = _server.header("X-Tetra-Nonce");
            String authHex = _server.header("X-Tetra-Auth");
            String ptShaHex = _server.header("X-Tetra-OTA-SHA256");
            String ctShaHex = _server.header("X-Tetra-OTA-CT-SHA256");
            String encAlg = _server.header("X-Tetra-OTA-Enc");
            String ivHex = _server.header("X-Tetra-OTA-IV");

            bool mustAuth = _sec.requiresAuth();
            bool hasAuth = (authHex.length() > 0 || nonceHex.length() > 0);
            if (mustAuth || (hasAuth && _sec.isPaired())) {
              int st = 401;
              String err;
              if (!_sec.verifyOtaAuth(nonceHex, ptShaHex, ctShaHex, ivHex, authHex, st, err)) {
                _otaHttpStatus = st;
                _otaError = err;
                Serial.printf("[OTA] Rejected unauthorized upload: %s\n", err.c_str());
                return;
              }
            }

            bool wantEnc = encAlg.equalsIgnoreCase("aes256-ctr");
            if (_sec.requiresEncryption() && !wantEnc) {
              _otaHttpStatus = 400;
              _otaError = "encrypted_ota_required";
              Serial.println("[OTA] Rejected unencrypted OTA in encrypted mode");
              return;
            }

            if (ptShaHex.length() > 0) {
              if (!TetraSecurity::fromHex(ptShaHex, _otaExpectedPtSha, 32)) {
                _otaHttpStatus = 400;
                _otaError = "invalid_ota_sha256";
                return;
              }
              _otaVerifyPtSha = true;
              mbedtls_sha256_starts(&_otaPtShaCtx, 0);
            }

            if (wantEnc) {
              uint8_t otaKey[32];
              if (!_sec.copyOtaEncKey(otaKey) ||
                  !TetraSecurity::fromHex(ivHex, _otaNonceCtr, 16) ||
                  !TetraSecurity::fromHex(ctShaHex, _otaExpectedCtSha, 32)) {
                mbedtls_platform_zeroize(otaKey, 32);
                _otaHttpStatus = 400;
                _otaError = "invalid_ota_enc_params";
                return;
              }
              if (mbedtls_aes_setkey_enc(&_otaAesCtx, otaKey, 256) != 0) {
                mbedtls_platform_zeroize(otaKey, 32);
                _otaHttpStatus = 500;
                _otaError = "aes_init_failed";
                return;
              }
              mbedtls_platform_zeroize(otaKey, 32);
              _otaEncrypted = true;
              _otaVerifyCtSha = true;
              _otaCtrOff = 0;
              memset(_otaStreamBlock, 0, sizeof(_otaStreamBlock));
              mbedtls_sha256_starts(&_otaCtShaCtx, 0);
            }

            if (_onOtaState) _onOtaState(true);
            Serial.printf("[OTA] HTTP update start: %s (enc=%s, sha=%s)\n",
                          upload.filename.c_str(),
                          _otaEncrypted ? "aes256-ctr" : "plain",
                          _otaVerifyPtSha ? "verified" : "none");
            if (!Update.begin(UPDATE_SIZE_UNKNOWN, U_FLASH)) {
              _otaError = Update.errorString();
              Serial.printf("[OTA] Update.begin failed: %s\n", _otaError.c_str());
              resetOtaCrypto();
              return;
            }
            _otaActive = true;
          } else if (upload.status == UPLOAD_FILE_WRITE) {
            if (!_otaActive || !Update.isRunning()) return;
            if (_otaEncrypted) {
              if (_otaVerifyCtSha) {
                mbedtls_sha256_update(&_otaCtShaCtx, upload.buf, upload.currentSize);
              }
              // Decrypt in 512-byte stack slices (zero heap alloc) via ESP32 hardware AES-256-CTR
              uint8_t decBuf[512];
              size_t pos = 0;
              while (pos < upload.currentSize) {
                size_t chunk = upload.currentSize - pos;
                if (chunk > sizeof(decBuf)) chunk = sizeof(decBuf);
                int rc = mbedtls_aes_crypt_ctr(&_otaAesCtx, chunk, &_otaCtrOff,
                                               _otaNonceCtr, _otaStreamBlock,
                                               upload.buf + pos, decBuf);
                if (rc != 0) {
                  _otaError = "aes_decrypt_failed";
                  Update.abort();
                  resetOtaCrypto();
                  return;
                }
                if (_otaVerifyPtSha) {
                  mbedtls_sha256_update(&_otaPtShaCtx, decBuf, chunk);
                }
                if (Update.write(decBuf, chunk) != chunk) {
                  _otaError = Update.errorString();
                  Serial.printf("[OTA] Update.write failed: %s\n", _otaError.c_str());
                  Update.abort();
                  resetOtaCrypto();
                  return;
                }
                pos += chunk;
              }
            } else {
              if (_otaVerifyPtSha) {
                mbedtls_sha256_update(&_otaPtShaCtx, upload.buf, upload.currentSize);
              }
              if (Update.write(upload.buf, upload.currentSize) != upload.currentSize) {
                _otaError = Update.errorString();
                Serial.printf("[OTA] Update.write failed: %s\n", _otaError.c_str());
                Update.abort();
                resetOtaCrypto();
              }
            }
          } else if (upload.status == UPLOAD_FILE_END) {
            if (!_otaActive) return;

            bool integrityOk = true;
            if (_otaVerifyCtSha) {
              uint8_t ctActual[32];
              mbedtls_sha256_finish(&_otaCtShaCtx, ctActual);
              if (!TetraSecurity::constantTimeEqual(ctActual, _otaExpectedCtSha, 32)) {
                integrityOk = false;
                _otaHttpStatus = 400;
                _otaError = "ota_ct_sha256_mismatch";
              }
            }
            if (integrityOk && _otaVerifyPtSha) {
              uint8_t ptActual[32];
              mbedtls_sha256_finish(&_otaPtShaCtx, ptActual);
              if (!TetraSecurity::constantTimeEqual(ptActual, _otaExpectedPtSha, 32)) {
                integrityOk = false;
                _otaHttpStatus = 400;
                _otaError = "ota_sha256_mismatch";
              }
            }

            if (!integrityOk) {
              Update.abort();
              Serial.printf("[OTA] Integrity check FAILED: %s — aborted without committing!\n",
                            _otaError.c_str());
              resetOtaCrypto();
              return;
            }

            if (Update.end(true)) {
              _otaOk = true;
              Serial.printf("[OTA] Verified & committed (%u bytes). Rebooting...\n", upload.totalSize);
            } else {
              _otaError = Update.errorString();
              Serial.printf("[OTA] Update.end failed: %s\n", _otaError.c_str());
            }
            resetOtaCrypto();
          } else if (upload.status == UPLOAD_FILE_ABORTED) {
            Update.abort();
            resetOtaCrypto();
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
    char buf[1536];
    struct sockaddr_in from;
    socklen_t fromLen = sizeof(from);

    while (true) {
      int n = recvfrom(_discSock, buf, sizeof(buf) - 1, 0, (struct sockaddr*)&from, &fromLen);
      if (n <= 0) break;
      buf[n] = '\0';
      String msg(buf);
      String type;
      if (!MiniJson::getString(msg, "type", type)) continue;

      if (type == "enc_pi_hello") {
        String targetId, ivHex, ctB64, tagHex;
        if (!MiniJson::getString(msg, "target_id", targetId) ||
            !targetId.equalsIgnoreCase(_macHex)) {
          continue;
        }
        if (!MiniJson::getString(msg, "iv", ivHex) ||
            !MiniJson::getString(msg, "ct", ctB64) ||
            !MiniJson::getString(msg, "tag", tagHex)) {
          continue;
        }
        String inner;
        if (!_sec.decryptDiscoveryPayload("pi_hello", ivHex, ctB64, tagHex, inner)) {
          continue;
        }
        long syncPort = SYNC_PORT_DEFAULT;
        MiniJson::getInt(inner, "sync_port", syncPort);
        String epochIdStr;
        MiniJson::getString(inner, "epoch_id", epochIdStr);
        uint64_t tsVal = 0;
        if (!MiniJson::getUint64(inner, "ts", tsVal) || !_sec.acceptPiHelloTimestamp(tsVal)) {
          continue;
        }
        applyPiHello(from, (uint16_t)syncPort, epochIdStr);
        continue;
      }

      if (type == "pi_hello") {
        if (_sec.requiresEncryption()) {
          // Strict encrypted mode rejects plaintext pi_hello completely!
          continue;
        }
        long syncPort = SYNC_PORT_DEFAULT;
        MiniJson::getInt(msg, "sync_port", syncPort);
        String epochIdStr;
        MiniJson::getString(msg, "epoch_id", epochIdStr);

        if (_sec.requiresAuth()) {
          String targetId;
          String authHex;
          uint64_t tsVal = 0;
          if (!MiniJson::getString(msg, "target_id", targetId) ||
              !targetId.equalsIgnoreCase(_macHex)) {
            continue;
          }
          if (!MiniJson::getString(msg, "disc_auth", authHex) ||
              !MiniJson::getUint64(msg, "ts", tsVal) ||
              !_sec.verifyPiHello((uint16_t)syncPort, epochIdStr, tsVal, authHex)) {
            continue;
          }
        }
        applyPiHello(from, (uint16_t)syncPort, epochIdStr);
      }
    }
  }

  void applyPiHello(const struct sockaddr_in& from, uint16_t syncPort, const String& epochIdStr) {
    if (_cfg.piHost[0] == '\0') {
      IPAddress senderIp(from.sin_addr.s_addr);
      _piIp = senderIp;
      _hasPiIp = true;
      _sync.setServer(senderIp, syncPort);
    }
    if (epochIdStr.length() > 0 && _lastPiEpochId.length() > 0 && epochIdStr != _lastPiEpochId) {
      _sync.forceResync();
    }
    if (epochIdStr.length() > 0) {
      _lastPiEpochId = epochIdStr;
    }
  }

  void sendHeartbeat() {
    if (_discSock < 0) return;
    bool useEnc = _sec.requiresEncryption();
    // When AES-256-GCM encrypting enc_hello, GCM already authenticates the entire payload,
    // so omit redundant disc_auth/disc_ts HMAC to keep packet compact & avoid extra SHA work.
    String payload = buildStatusJson(!useEnc);
    String wireMsg = payload;

    if (useEnc) {
      String ivHex, ctB64, tagHex;
      if (_sec.encryptDiscoveryPayload("node_hello", payload, ivHex, ctB64, tagHex)) {
        wireMsg = String("{\"type\":\"enc_hello\",\"id\":\"") + _macHex +
                  "\",\"key_fp\":\"" + _sec.keyFingerprint() +
                  "\",\"iv\":\"" + ivHex +
                  "\",\"ct\":\"" + ctB64 +
                  "\",\"tag\":\"" + tagHex + "\"}";
      }
    }

    struct sockaddr_in dest = {};
    dest.sin_family = AF_INET;
    dest.sin_port = htons(DISCOVERY_PORT);
    if (_hasPiIp) {
      dest.sin_addr.s_addr = (uint32_t)_piIp;
    } else {
      dest.sin_addr.s_addr = htonl(INADDR_BROADCAST);
    }
    sendto(_discSock, wireMsg.c_str(), wireMsg.length(), 0, (struct sockaddr*)&dest, sizeof(dest));
  }
};
