#pragma once

#include <Arduino.h>
#include <Preferences.h>
#include <esp_chip_info.h>
#include <esp_flash_encrypt.h>
#include <esp_partition.h>
#include <esp_random.h>
#include <esp_secure_boot.h>
#include <soc/soc_caps.h>

#include <mbedtls/aes.h>
#include <mbedtls/base64.h>
#include <mbedtls/gcm.h>
#include <mbedtls/md.h>
#include <mbedtls/pkcs5.h>
#include <mbedtls/platform_util.h>
#include <mbedtls/sha256.h>

#define TETRA_PBKDF2_ITERS 20000
#define TETRA_FLEET_SALT   "TetraLED-Fleet-v1"

// TetraSecure DDP (TSDP) wire constants (UDP 4048, coexists unambiguously with DDP v1 0x40..0x7F)
#define TSDP_MAGIC_0       0xD4
#define TSDP_MAGIC_1       0x53
#define TSDP_VER_AUTH      0x10  // Authenticated plaintext DDP (HMAC-SHA256-128 + replay window)
#define TSDP_VER_ENCRYPTED 0x11  // Hardware AES-256-GCM encrypted + authenticated DDP + replay window
#define TSDP_HDR_LEN       16    // magic(2) + flags(1) + rsv(1) + epoch_lo(4) + counter(8)
#define TSDP_TAG_LEN       16    // 128-bit authentication tag

enum SecMode : uint8_t {
  SEC_OPEN      = 0,  // Legacy / unauthenticated (compatible with vanilla xLights direct DDP)
  SEC_AUTH      = 1,  // HMAC-SHA256 authenticated HTTP/OTA/DDP/Sync/Discovery, CORS & ArduinoOTA locked
  SEC_ENCRYPTED = 2   // Full Hardware AES-256-GCM encrypted DDP/HTTP + AES-256-CTR encrypted OTA
};

inline const char* secModeName(uint8_t mode) {
  switch (mode) {
    case SEC_AUTH:      return "auth";
    case SEC_ENCRYPTED: return "encrypted";
    default:            return "open";
  }
}

inline uint8_t parseSecMode(const String& s) {
  String u = s;
  u.trim();
  u.toLowerCase();
  if (u == "encrypted" || u == "enc" || u == "strict" || u == "2") return SEC_ENCRYPTED;
  if (u == "auth" || u == "authenticated" || u == "1") return SEC_AUTH;
  return SEC_OPEN;
}

struct HwSecInfo {
  const char* chipModel;
  uint16_t chipRevMajor;
  uint16_t chipRevMinor;
  bool hwAes;
  bool hwSha;
  bool hwTrng;
  bool flashEncEnabled;
  const char* flashEncMode;
  bool secureBootEnabled;
  bool secureBootV2Supported;
  bool nvsEncPartition;
};

struct SecCounters {
  uint32_t httpAuthErrors;
  uint32_t ddpAuthErrors;
  uint32_t ddpReplayDrops;
  uint32_t syncAuthErrors;
  uint32_t discAuthErrors;
};

class TetraSecurity {
 public:
  TetraSecurity()
      : _paired(false),
        _mode(SEC_OPEN),
        _keyGen(0),
        _ddpGcmReady(false),
        _ddpGcmKeyGen(0),
        _replayInit(false),
        _replayEpoch(0),
        _replayMax(0),
        _replayMask(0),
        _oldEpochHead(0),
        _oldEpochCount(0),
        _challengeHead(0),
        _consecAuthFail(0),
        _lockoutUntilMs(0),
        _lastPiHelloTs(0),
        _httpAuthErrors(0),
        _ddpAuthErrors(0),
        _ddpReplayDrops(0),
        _syncAuthErrors(0),
        _discAuthErrors(0) {
    _mux = portMUX_INITIALIZER_UNLOCKED;
    memset(_nodeKey, 0, sizeof(_nodeKey));
    memset(_kHttp, 0, sizeof(_kHttp));
    memset(_kHttpEnc, 0, sizeof(_kHttpEnc));
    memset(_kOtaEnc, 0, sizeof(_kOtaEnc));
    memset(_kDdp, 0, sizeof(_kDdp));
    memset(_kSync, 0, sizeof(_kSync));
    memset(_kDisc, 0, sizeof(_kDisc));
    memset(_keyFp, 0, sizeof(_keyFp));
    memset(_oldEpochs, 0, sizeof(_oldEpochs));
    memset(_challenges, 0, sizeof(_challenges));
    mbedtls_gcm_init(&_ddpGcmCtx);
  }

  ~TetraSecurity() {
    mbedtls_gcm_free(&_ddpGcmCtx);
    zeroKeysLocked();
  }

  void begin(const String& macHex) {
    _macHex = macHex;
    _macHex.toLowerCase();
    probeHardwareSecurity();
    loadFromNvs();
    Serial.printf("[SEC] Mode=%s paired=%s fp=%s | HW: %s rev %u.%u AES=%d SHA=%d TRNG=1 FlashEnc=%s SecBoot=%d\n",
                  secModeName(_mode),
                  _paired ? "yes" : "no",
                  _paired ? _keyFp : "none",
                  _hwInfo.chipModel,
                  (unsigned)_hwInfo.chipRevMajor,
                  (unsigned)_hwInfo.chipRevMinor,
                  _hwInfo.hwAes ? 1 : 0,
                  _hwInfo.hwSha ? 1 : 0,
                  _hwInfo.flashEncMode,
                  _hwInfo.secureBootEnabled ? 1 : 0);
  }

  bool isPaired() const {
    portENTER_CRITICAL(&_mux);
    bool p = _paired;
    portEXIT_CRITICAL(&_mux);
    return p;
  }

  SecMode mode() const {
    portENTER_CRITICAL(&_mux);
    SecMode m = (SecMode)_mode;
    portEXIT_CRITICAL(&_mux);
    return m;
  }

  bool requiresAuth() const {
    portENTER_CRITICAL(&_mux);
    bool r = _paired && (_mode >= SEC_AUTH);
    portEXIT_CRITICAL(&_mux);
    return r;
  }

  bool requiresEncryption() const {
    portENTER_CRITICAL(&_mux);
    bool r = _paired && (_mode >= SEC_ENCRYPTED);
    portEXIT_CRITICAL(&_mux);
    return r;
  }

  String keyFingerprint() const {
    char buf[10] = {};
    portENTER_CRITICAL(&_mux);
    if (_paired) strlcpy(buf, _keyFp, sizeof(buf));
    portEXIT_CRITICAL(&_mux);
    return String(buf);
  }

  const HwSecInfo& hwInfo() const { return _hwInfo; }

  SecCounters getCounters() const {
    SecCounters c = {};
    c.httpAuthErrors = _httpAuthErrors;
    c.ddpAuthErrors = _ddpAuthErrors;
    c.ddpReplayDrops = _ddpReplayDrops;
    c.syncAuthErrors = _syncAuthErrors;
    c.discAuthErrors = _discAuthErrors;
    return c;
  }

  void resetCounters() {
    _httpAuthErrors = 0;
    _ddpAuthErrors = 0;
    _ddpReplayDrops = 0;
    _syncAuthErrors = 0;
    _discAuthErrors = 0;
  }

  // Install a 32-byte per-node key and security mode, persist to NVS
  bool setNodeKey(const uint8_t key32[32], SecMode newMode) {
    if (!key32) return false;
    uint8_t kHttp[32], kHttpEnc[32], kOtaEnc[32], kDdp[32], kSync[32], kDisc[32];
    char fp[9] = {};
    deriveAllSubkeys(key32, kHttp, kHttpEnc, kOtaEnc, kDdp, kSync, kDisc, fp);

    portENTER_CRITICAL(&_mux);
    memcpy(_nodeKey, key32, 32);
    memcpy(_kHttp, kHttp, 32);
    memcpy(_kHttpEnc, kHttpEnc, 32);
    memcpy(_kOtaEnc, kOtaEnc, 32);
    memcpy(_kDdp, kDdp, 32);
    memcpy(_kSync, kSync, 32);
    memcpy(_kDisc, kDisc, 32);
    strlcpy(_keyFp, fp, sizeof(_keyFp));
    _paired = true;
    _mode = (uint8_t)newMode;
    _keyGen++;
    _replayInit = false;
    _oldEpochCount = 0;
    _lastPiHelloTs = 0;
    portEXIT_CRITICAL(&_mux);

    mbedtls_platform_zeroize(kHttp, 32);
    mbedtls_platform_zeroize(kHttpEnc, 32);
    mbedtls_platform_zeroize(kOtaEnc, 32);
    mbedtls_platform_zeroize(kDdp, 32);
    mbedtls_platform_zeroize(kSync, 32);
    mbedtls_platform_zeroize(kDisc, 32);

    return saveToNvs();
  }

  bool setNodeKeyHex(const String& hexKey, SecMode newMode) {
    uint8_t key[32];
    if (!fromHex(hexKey, key, 32)) return false;
    bool ok = setNodeKey(key, newMode);
    mbedtls_platform_zeroize(key, 32);
    return ok;
  }

  // Derive per-node key from Fleet Password using hardware-accelerated PBKDF2-HMAC-SHA256
  bool pairWithFleetPassword(const String& fleetPassword, SecMode newMode) {
    if (fleetPassword.length() == 0) return false;
    uint8_t fleetKey[32] = {};
    uint8_t nodeKey[32] = {};
    int rc = mbedtls_pkcs5_pbkdf2_hmac_ext(
        MBEDTLS_MD_SHA256,
        reinterpret_cast<const unsigned char*>(fleetPassword.c_str()),
        fleetPassword.length(),
        reinterpret_cast<const unsigned char*>(TETRA_FLEET_SALT),
        strlen(TETRA_FLEET_SALT),
        TETRA_PBKDF2_ITERS,
        32,
        fleetKey);
    if (rc != 0) {
      mbedtls_platform_zeroize(fleetKey, 32);
      return false;
    }

    String info = String("TetraNode-v1|") + _macHex;
    bool ok = hmacSha256(fleetKey, 32,
                         reinterpret_cast<const uint8_t*>(info.c_str()),
                         info.length(), nodeKey);
    mbedtls_platform_zeroize(fleetKey, 32);
    if (!ok) {
      mbedtls_platform_zeroize(nodeKey, 32);
      return false;
    }
    bool saved = setNodeKey(nodeKey, newMode);
    mbedtls_platform_zeroize(nodeKey, 32);
    return saved;
  }

  bool setMode(SecMode newMode) {
    if (newMode >= SEC_AUTH && !isPaired()) {
      return false;  // Cannot enforce auth/encrypted without a key
    }
    portENTER_CRITICAL(&_mux);
    _mode = (uint8_t)newMode;
    portEXIT_CRITICAL(&_mux);
    return saveToNvs();
  }

  // Physical USB factory reset or authenticated unpair
  bool resetSecurity() {
    portENTER_CRITICAL(&_mux);
    zeroKeysLocked();
    _paired = false;
    _mode = SEC_OPEN;
    _keyGen++;
    _replayInit = false;
    _oldEpochCount = 0;
    _lastPiHelloTs = 0;
    _consecAuthFail = 0;
    _lockoutUntilMs = 0;
    memset(_challenges, 0, sizeof(_challenges));
    portEXIT_CRITICAL(&_mux);

    Preferences prefs;
    if (prefs.begin("tetrasec", false)) {
      prefs.clear();
      prefs.end();
    }
    return true;
  }

  // ------------------------------------------------------------------
  // Core crypto utilities (ESP32 Hardware AES / SHA / TRNG backed)
  // ------------------------------------------------------------------
  static bool sha256(const uint8_t* data, size_t len, uint8_t out32[32]) {
    mbedtls_sha256_context ctx;
    mbedtls_sha256_init(&ctx);
    int rc = mbedtls_sha256_starts(&ctx, 0);
    if (rc == 0 && len > 0) rc = mbedtls_sha256_update(&ctx, data, len);
    if (rc == 0) rc = mbedtls_sha256_finish(&ctx, out32);
    mbedtls_sha256_free(&ctx);
    return rc == 0;
  }

  static bool hmacSha256(const uint8_t* key, size_t keyLen,
                         const uint8_t* msg, size_t msgLen,
                         uint8_t out32[32]) {
    const mbedtls_md_info_t* md = mbedtls_md_info_from_type(MBEDTLS_MD_SHA256);
    if (!md) return false;
    return mbedtls_md_hmac(md, key, keyLen, msg, msgLen, out32) == 0;
  }

  static bool constantTimeEqual(const uint8_t* a, const uint8_t* b, size_t len) {
    uint8_t diff = 0;
    for (size_t i = 0; i < len; i++) {
      diff |= (uint8_t)(a[i] ^ b[i]);
    }
    return diff == 0;
  }

  static String toHex(const uint8_t* data, size_t len) {
    static const char HEXC[] = "0123456789abcdef";
    String s;
    s.reserve(len * 2);
    for (size_t i = 0; i < len; i++) {
      s += HEXC[(data[i] >> 4) & 0x0F];
      s += HEXC[data[i] & 0x0F];
    }
    return s;
  }

  static bool fromHex(const String& hex, uint8_t* out, size_t expectedBytes) {
    if (hex.length() != expectedBytes * 2) return false;
    for (size_t i = 0; i < expectedBytes; i++) {
      int hi = hexNibble(hex[i * 2]);
      int lo = hexNibble(hex[i * 2 + 1]);
      if (hi < 0 || lo < 0) return false;
      out[i] = (uint8_t)((hi << 4) | lo);
    }
    return true;
  }

  static bool aes256GcmEncrypt(const uint8_t key32[32],
                               const uint8_t iv12[12],
                               const uint8_t* aad, size_t aadLen,
                               const uint8_t* pt, size_t ptLen,
                               uint8_t* ctOut, uint8_t tag16Out[16]) {
    mbedtls_gcm_context ctx;
    mbedtls_gcm_init(&ctx);
    int rc = mbedtls_gcm_setkey(&ctx, MBEDTLS_CIPHER_ID_AES, key32, 256);
    if (rc == 0) {
      rc = mbedtls_gcm_crypt_and_tag(&ctx, MBEDTLS_GCM_ENCRYPT,
                                     ptLen, iv12, 12,
                                     aad, aadLen,
                                     pt, ctOut,
                                     16, tag16Out);
    }
    mbedtls_gcm_free(&ctx);
    return rc == 0;
  }

  static bool aes256GcmDecrypt(const uint8_t key32[32],
                               const uint8_t iv12[12],
                               const uint8_t* aad, size_t aadLen,
                               const uint8_t* ct, size_t ctLen,
                               const uint8_t tag16[16],
                               uint8_t* ptOut) {
    mbedtls_gcm_context ctx;
    mbedtls_gcm_init(&ctx);
    int rc = mbedtls_gcm_setkey(&ctx, MBEDTLS_CIPHER_ID_AES, key32, 256);
    if (rc == 0) {
      rc = mbedtls_gcm_auth_decrypt(&ctx, ctLen, iv12, 12,
                                    aad, aadLen,
                                    tag16, 16,
                                    ct, ptOut);
    }
    mbedtls_gcm_free(&ctx);
    return rc == 0;
  }

  // ------------------------------------------------------------------
  // HTTP Challenge-Response HMAC-SHA256 + AES-256-GCM Control Plane
  // ------------------------------------------------------------------
  String issueChallengeHex() {
    uint8_t raw[16];
    esp_fill_random(raw, sizeof(raw));
    uint32_t nowMs = millis();

    ChallengeSlot& slot = _challenges[_challengeHead];
    _challengeHead = (_challengeHead + 1) % CHALLENGE_SLOTS;
    memcpy(slot.nonce, raw, 16);
    slot.issuedMs = nowMs;
    slot.active = true;

    return toHex(raw, 16);
  }

  bool verifyHttpAuth(const char* method, const char* path,
                      const String& nonceHex,
                      const uint8_t* rawBody, size_t rawBodyLen,
                      const String& bodyShaHeader,
                      const String& authHex,
                      int& httpStatusOut, String& errOut) {
    if (isLockedOut()) {
      httpStatusOut = 429;
      errOut = "rate_limited";
      return false;
    }

    uint8_t bodyHash[32];
    if (!sha256(rawBody, rawBodyLen, bodyHash)) {
      httpStatusOut = 500;
      errOut = "hash_failed";
      return false;
    }
    String computedBodySha = toHex(bodyHash, 32);
    if (bodyShaHeader.length() > 0 && !bodyShaHeader.equalsIgnoreCase(computedBodySha)) {
      recordHttpAuthFailure();
      httpStatusOut = 401;
      errOut = "body_hash_mismatch";
      return false;
    }

    if (!consumeChallenge(nonceHex)) {
      recordHttpAuthFailure();
      httpStatusOut = 401;
      errOut = "invalid_or_expired_nonce";
      return false;
    }

    uint8_t expectedMac[32];
    uint8_t providedMac[32];
    if (!fromHex(authHex, providedMac, 32)) {
      recordHttpAuthFailure();
      httpStatusOut = 401;
      errOut = "malformed_auth";
      return false;
    }

    uint8_t kHttp[32];
    if (!copyKey(_kHttp, kHttp)) {
      httpStatusOut = 401;
      errOut = "node_unpaired";
      return false;
    }

    String canonical = String(method) + "\n" + String(path) + "\n" + nonceHex + "\n" + computedBodySha;
    bool macOk = hmacSha256(kHttp, 32,
                            reinterpret_cast<const uint8_t*>(canonical.c_str()),
                            canonical.length(), expectedMac);
    mbedtls_platform_zeroize(kHttp, 32);

    if (!macOk || !constantTimeEqual(expectedMac, providedMac, 32)) {
      recordHttpAuthFailure();
      httpStatusOut = 401;
      errOut = "invalid_auth";
      return false;
    }

    _consecAuthFail = 0;
    httpStatusOut = 200;
    return true;
  }

  bool verifyOtaAuth(const String& nonceHex,
                     const String& ptShaHex,
                     const String& ctShaHex,
                     const String& ivHex,
                     const String& authHex,
                     int& httpStatusOut, String& errOut) {
    if (isLockedOut()) {
      httpStatusOut = 429;
      errOut = "rate_limited";
      return false;
    }
    if (ptShaHex.length() != 64) {
      recordHttpAuthFailure();
      httpStatusOut = 400;
      errOut = "missing_ota_sha256";
      return false;
    }
    if (!consumeChallenge(nonceHex)) {
      recordHttpAuthFailure();
      httpStatusOut = 401;
      errOut = "invalid_or_expired_nonce";
      return false;
    }

    uint8_t expectedMac[32];
    uint8_t providedMac[32];
    if (!fromHex(authHex, providedMac, 32)) {
      recordHttpAuthFailure();
      httpStatusOut = 401;
      errOut = "malformed_auth";
      return false;
    }

    uint8_t kHttp[32];
    if (!copyKey(_kHttp, kHttp)) {
      httpStatusOut = 401;
      errOut = "node_unpaired";
      return false;
    }

    String canonical = String("POST\n/api/ota\n") + nonceHex + "\n" + ptShaHex + "\n" + ctShaHex + "\n" + ivHex;
    bool macOk = hmacSha256(kHttp, 32,
                            reinterpret_cast<const uint8_t*>(canonical.c_str()),
                            canonical.length(), expectedMac);
    mbedtls_platform_zeroize(kHttp, 32);

    if (!macOk || !constantTimeEqual(expectedMac, providedMac, 32)) {
      recordHttpAuthFailure();
      httpStatusOut = 401;
      errOut = "invalid_ota_auth";
      return false;
    }

    _consecAuthFail = 0;
    httpStatusOut = 200;
    return true;
  }

  bool copyOtaEncKey(uint8_t out32[32]) const {
    return copyKey(_kOtaEnc, out32);
  }

  // Encrypt a JSON response into {"enc":1,"iv":"<24-hex>","ct":"<base64>","tag":"<32-hex>"}
  // using Hardware AES-256-GCM with AAD = "RESP\n<METHOD>\n<PATH>\n<nonce>"
  bool encryptHttpResponse(const char* method, const char* path,
                           const String& nonceHex, const String& plainJson,
                           String& envelopeOut) const {
    uint8_t kEnc[32];
    if (!copyKey(_kHttpEnc, kEnc)) return false;
    String aad = String("RESP\n") + String(method) + "\n" + String(path) + "\n" + nonceHex;
    bool ok = encryptJsonWithKey(kEnc, aad, plainJson, envelopeOut);
    mbedtls_platform_zeroize(kEnc, 32);
    return ok;
  }

  // Encrypt / Decrypt UDP 4050 Discovery payloads with Hardware AES-256-GCM (k_disc)
  bool encryptDiscoveryPayload(const char* kind, const String& plainJson,
                               String& ivHexOut, String& ctB64Out, String& tagHexOut) const {
    uint8_t kDisc[32];
    if (!copyKey(_kDisc, kDisc)) return false;
    String aad = String(kind) + "|" + _macHex;
    bool ok = encryptPartsWithKey(kDisc, aad, plainJson, ivHexOut, ctB64Out, tagHexOut);
    mbedtls_platform_zeroize(kDisc, 32);
    return ok;
  }

  bool decryptDiscoveryPayload(const char* kind,
                               const String& ivHex, const String& ctB64, const String& tagHex,
                               String& plainOut) {
    uint8_t kDisc[32];
    if (!copyKey(_kDisc, kDisc)) {
      _discAuthErrors++;
      return false;
    }
    String aad = String(kind) + "|" + _macHex;
    String err;
    bool ok = decryptPartsWithKey(kDisc, aad, ivHex, ctB64, tagHex, plainOut, err);
    mbedtls_platform_zeroize(kDisc, 32);
    if (!ok) _discAuthErrors++;
    return ok;
  }

  // Validate monotonic anti-replay timestamp for decrypted enc_pi_hello
  bool acceptPiHelloTimestamp(uint64_t tsVal) {
    if (tsVal > 0 && tsVal < _lastPiHelloTs) {
      _discAuthErrors++;
      return false;
    }
    _lastPiHelloTs = tsVal;
    return true;
  }

  // Decrypt an AES-256-GCM JSON envelope: {"enc":1,"iv":"<24-hex>","ct":"<base64>","tag":"<32-hex>"}
  bool decryptHttpEnvelope(const char* method, const char* path,
                           const String& nonceHex,
                           const String& ivHex, const String& ctB64, const String& tagHex,
                           String& plainOut, String& errOut) {
    uint8_t kEnc[32];
    if (!copyKey(_kHttpEnc, kEnc)) {
      errOut = "node_unpaired";
      return false;
    }
    String aad = String(method) + "\n" + String(path) + "\n" + nonceHex;
    bool ok = decryptPartsWithKey(kEnc, aad, ivHex, ctB64, tagHex, plainOut, errOut);
    mbedtls_platform_zeroize(kEnc, 32);
    if (!ok) recordHttpAuthFailure();
    return ok;
  }

  // ------------------------------------------------------------------
  // Authenticated Discovery (UDP 4050)
  // ------------------------------------------------------------------
  String signNodeHello(const String& ipStr, uint32_t uptimeMs) const {
    uint8_t kDisc[32];
    if (!copyKey(_kDisc, kDisc)) return "";
    String canonical = String("node_hello|") + _macHex + "|" + ipStr + "|" +
                       String(uptimeMs) + "|" + String(secModeName(mode())) + "|" + keyFingerprint();
    uint8_t mac[32];
    bool ok = hmacSha256(kDisc, 32,
                         reinterpret_cast<const uint8_t*>(canonical.c_str()),
                         canonical.length(), mac);
    mbedtls_platform_zeroize(kDisc, 32);
    return ok ? toHex(mac, 16) : "";
  }

  bool verifyPiHello(uint16_t syncPort, const String& epochIdStr,
                     uint64_t tsVal, const String& authHex) {
    if (!requiresAuth()) return true;
    uint8_t provided[16];
    if (!fromHex(authHex, provided, 16)) {
      _discAuthErrors++;
      return false;
    }
    uint8_t kDisc[32];
    if (!copyKey(_kDisc, kDisc)) {
      _discAuthErrors++;
      return false;
    }
    String canonical = String("pi_hello|") + _macHex + "|" + String(syncPort) + "|" +
                       epochIdStr + "|" + String((unsigned long long)tsVal);
    uint8_t expected[32];
    bool ok = hmacSha256(kDisc, 32,
                         reinterpret_cast<const uint8_t*>(canonical.c_str()),
                         canonical.length(), expected);
    mbedtls_platform_zeroize(kDisc, 32);
    if (!ok || !constantTimeEqual(expected, provided, 16)) {
      _discAuthErrors++;
      return false;
    }
    if (tsVal > 0 && tsVal < _lastPiHelloTs) {
      _discAuthErrors++;
      return false;
    }
    _lastPiHelloTs = tsVal;
    return true;
  }

  // ------------------------------------------------------------------
  // Authenticated Clock Sync v2 (UDP 4049)
  // ------------------------------------------------------------------
  bool computeSyncTag(const uint8_t* data, size_t len, uint8_t tag16Out[16]) const {
    uint8_t kSync[32];
    if (!copyKey(_kSync, kSync)) return false;
    uint8_t full[32];
    bool ok = hmacSha256(kSync, 32, data, len, full);
    mbedtls_platform_zeroize(kSync, 32);
    if (ok) memcpy(tag16Out, full, 16);
    return ok;
  }

  bool verifySyncTag(const uint8_t* data, size_t len, const uint8_t tag16[16]) {
    uint8_t expected[16];
    if (!computeSyncTag(data, len, expected)) {
      _syncAuthErrors++;
      return false;
    }
    if (!constantTimeEqual(expected, tag16, 16)) {
      _syncAuthErrors++;
      return false;
    }
    return true;
  }

  void recordSyncAuthError() {
    _syncAuthErrors++;
  }

  // ------------------------------------------------------------------
  // Fast-path Core 0 TetraSecure DDP Unwrap (Auth HMAC or HW AES-256-GCM)
  // Decrypts in-place into pkt[TSDP_HDR_LEN..] when encrypted!
  // ------------------------------------------------------------------
  bool unwrapSecureDdp(uint8_t* pkt, size_t pktLen,
                       const uint8_t*& outDdpPtr, size_t& outDdpLen) {
    if (pktLen < (TSDP_HDR_LEN + 10 + TSDP_TAG_LEN)) {
      _ddpAuthErrors++;
      return false;
    }
    if (pkt[0] != TSDP_MAGIC_0 || pkt[1] != TSDP_MAGIC_1) {
      _ddpAuthErrors++;
      return false;
    }

    uint8_t verFlags = pkt[2];
    bool isEncrypted = (verFlags == TSDP_VER_ENCRYPTED);
    if (verFlags != TSDP_VER_AUTH && !isEncrypted) {
      _ddpAuthErrors++;
      return false;
    }

    // Snapshot key generation and mode cleanly
    uint8_t curMode;
    bool paired;
    uint32_t curGen;
    uint8_t kDdp[32];
    portENTER_CRITICAL(&_mux);
    curMode = _mode;
    paired = _paired;
    curGen = _keyGen;
    if (paired) memcpy(kDdp, _kDdp, 32);
    portEXIT_CRITICAL(&_mux);

    if (!paired) {
      _ddpAuthErrors++;
      return false;
    }
    if (curMode >= SEC_ENCRYPTED && !isEncrypted) {
      _ddpAuthErrors++;
      return false;
    }

    uint32_t epochLo = ((uint32_t)pkt[4] << 24) | ((uint32_t)pkt[5] << 16) |
                       ((uint32_t)pkt[6] << 8)  | (uint32_t)pkt[7];
    uint64_t counter = ((uint64_t)pkt[8] << 56)  | ((uint64_t)pkt[9] << 48)  |
                       ((uint64_t)pkt[10] << 40) | ((uint64_t)pkt[11] << 32) |
                       ((uint64_t)pkt[12] << 24) | ((uint64_t)pkt[13] << 16) |
                       ((uint64_t)pkt[14] << 8)  | (uint64_t)pkt[15];

    if (counter == 0) {
      _ddpAuthErrors++;
      mbedtls_platform_zeroize(kDdp, 32);
      return false;
    }

    // Quick pre-check of replay window before running crypto (read-only!)
    if (!checkReplayReadOnly(epochLo, counter)) {
      _ddpReplayDrops++;
      mbedtls_platform_zeroize(kDdp, 32);
      return false;
    }

    size_t innerLen = pktLen - TSDP_HDR_LEN - TSDP_TAG_LEN;
    uint8_t* bodyPtr = pkt + TSDP_HDR_LEN;
    const uint8_t* tagPtr = pkt + pktLen - TSDP_TAG_LEN;

    bool cryptoOk = false;
    if (isEncrypted) {
      // Reuse pre-keyed hardware AES-256-GCM context (avoids setkey per packet at 256 FPS!)
      if (!_ddpGcmReady || _ddpGcmKeyGen != curGen) {
        mbedtls_gcm_free(&_ddpGcmCtx);
        mbedtls_gcm_init(&_ddpGcmCtx);
        if (mbedtls_gcm_setkey(&_ddpGcmCtx, MBEDTLS_CIPHER_ID_AES, kDdp, 256) == 0) {
          _ddpGcmReady = true;
          _ddpGcmKeyGen = curGen;
        }
      }
      if (_ddpGcmReady) {
        // 12-byte IV = epoch_lo(4) || counter(8) = pkt[4..16], 16-byte AAD = pkt[0..16]
        // Decrypt in-place safely (mbedtls_gcm_auth_decrypt supports input == output)
        int rc = mbedtls_gcm_auth_decrypt(
            &_ddpGcmCtx, innerLen,
            pkt + 4, 12,
            pkt, TSDP_HDR_LEN,
            tagPtr, TSDP_TAG_LEN,
            bodyPtr, bodyPtr);
        cryptoOk = (rc == 0);
      }
    } else {
      uint8_t fullMac[32];
      if (hmacSha256(kDdp, 32, pkt, TSDP_HDR_LEN + innerLen, fullMac)) {
        cryptoOk = constantTimeEqual(fullMac, tagPtr, TSDP_TAG_LEN);
      }
    }

    mbedtls_platform_zeroize(kDdp, 32);

    if (!cryptoOk) {
      _ddpAuthErrors++;
      return false;
    }

    // Commit to sliding replay window ONLY AFTER cryptographic verification succeeds!
    if (!commitReplay(epochLo, counter)) {
      _ddpReplayDrops++;
      return false;
    }

    outDdpPtr = bodyPtr;
    outDdpLen = innerLen;
    return true;
  }

  void recordPlaintextDdpRejected() {
    _ddpAuthErrors++;
  }

  // Build hardware security telemetry JSON snippet
  String buildHwSecJson() const {
    String j;
    j.reserve(256);
    j += "{\"chip_model\":\"" + String(_hwInfo.chipModel) + "\"";
    j += ",\"chip_rev\":\"" + String(_hwInfo.chipRevMajor) + "." + String(_hwInfo.chipRevMinor) + "\"";
    j += ",\"hw_aes\":" + String(_hwInfo.hwAes ? "true" : "false");
    j += ",\"hw_sha\":" + String(_hwInfo.hwSha ? "true" : "false");
    j += ",\"hw_trng\":" + String(_hwInfo.hwTrng ? "true" : "false");
    j += ",\"flash_enc\":" + String(_hwInfo.flashEncEnabled ? "true" : "false");
    j += ",\"flash_enc_mode\":\"" + String(_hwInfo.flashEncMode) + "\"";
    j += ",\"secure_boot\":" + String(_hwInfo.secureBootEnabled ? "true" : "false");
    j += ",\"secure_boot_v2_supported\":" + String(_hwInfo.secureBootV2Supported ? "true" : "false");
    j += ",\"nvs_enc\":" + String(_hwInfo.nvsEncPartition ? "true" : "false");
    j += "}";
    return j;
  }

 private:
  static const size_t CHALLENGE_SLOTS = 8;
  static const uint32_t CHALLENGE_TTL_MS = 20000;
  static const size_t OLD_EPOCH_SLOTS = 8;

  struct ChallengeSlot {
    uint8_t nonce[16];
    uint32_t issuedMs;
    bool active;
  };

  mutable portMUX_TYPE _mux;
  String _macHex;
  HwSecInfo _hwInfo;

  bool _paired;
  uint8_t _mode;
  uint32_t _keyGen;
  uint8_t _nodeKey[32];
  uint8_t _kHttp[32];
  uint8_t _kHttpEnc[32];
  uint8_t _kOtaEnc[32];
  uint8_t _kDdp[32];
  uint8_t _kSync[32];
  uint8_t _kDisc[32];
  char _keyFp[9];

  // Core 0 DDP fast-path pre-keyed hardware AES-GCM context & sliding replay window
  mbedtls_gcm_context _ddpGcmCtx;
  bool _ddpGcmReady;
  uint32_t _ddpGcmKeyGen;
  bool _replayInit;
  uint32_t _replayEpoch;
  uint64_t _replayMax;
  uint64_t _replayMask;
  uint32_t _oldEpochs[OLD_EPOCH_SLOTS];
  size_t _oldEpochHead;
  size_t _oldEpochCount;

  // HTTP challenge-response & brute-force lockout state (Core 1)
  ChallengeSlot _challenges[CHALLENGE_SLOTS];
  size_t _challengeHead;
  uint8_t _consecAuthFail;
  uint32_t _lockoutUntilMs;
  uint64_t _lastPiHelloTs;

  volatile uint32_t _httpAuthErrors;
  volatile uint32_t _ddpAuthErrors;
  volatile uint32_t _ddpReplayDrops;
  volatile uint32_t _syncAuthErrors;
  volatile uint32_t _discAuthErrors;

  static int hexNibble(char c) {
    if (c >= '0' && c <= '9') return c - '0';
    if (c >= 'a' && c <= 'f') return c - 'a' + 10;
    if (c >= 'A' && c <= 'F') return c - 'A' + 10;
    return -1;
  }

  static bool encryptPartsWithKey(const uint8_t key32[32], const String& aad,
                                  const String& plainJson,
                                  String& ivHexOut, String& ctB64Out, String& tagHexOut) {
    size_t ptLen = plainJson.length();
    if (ptLen > 8192) return false;
    uint8_t iv[12];
    esp_fill_random(iv, sizeof(iv));
    uint8_t tag[16];

    uint8_t* ctBuf = static_cast<uint8_t*>(malloc(ptLen > 0 ? ptLen : 1));
    size_t b64Max = ((ptLen + 2) / 3) * 4 + 4;
    uint8_t* b64Buf = static_cast<uint8_t*>(malloc(b64Max));
    if (!ctBuf || !b64Buf) {
      free(ctBuf);
      free(b64Buf);
      return false;
    }

    bool ok = aes256GcmEncrypt(
        key32, iv,
        reinterpret_cast<const uint8_t*>(aad.c_str()), aad.length(),
        reinterpret_cast<const uint8_t*>(plainJson.c_str()), ptLen,
        ctBuf, tag);
    size_t b64Len = 0;
    if (ok) {
      ok = (mbedtls_base64_encode(b64Buf, b64Max, &b64Len, ctBuf, ptLen) == 0);
    }
    free(ctBuf);
    if (!ok) {
      free(b64Buf);
      return false;
    }
    b64Buf[b64Len] = '\0';
    ivHexOut = toHex(iv, 12);
    ctB64Out = String(reinterpret_cast<const char*>(b64Buf));
    tagHexOut = toHex(tag, 16);
    free(b64Buf);
    return true;
  }

  static bool encryptJsonWithKey(const uint8_t key32[32], const String& aad,
                                 const String& plainJson, String& envelopeOut) {
    String ivHex, ctB64, tagHex;
    if (!encryptPartsWithKey(key32, aad, plainJson, ivHex, ctB64, tagHex)) return false;
    envelopeOut = String("{\"enc\":1,\"iv\":\"") + ivHex +
                  "\",\"ct\":\"" + ctB64 +
                  "\",\"tag\":\"" + tagHex + "\"}";
    return true;
  }

  static bool decryptPartsWithKey(const uint8_t key32[32], const String& aad,
                                  const String& ivHex, const String& ctB64, const String& tagHex,
                                  String& plainOut, String& errOut) {
    uint8_t iv[12];
    uint8_t tag[16];
    if (!fromHex(ivHex, iv, 12) || !fromHex(tagHex, tag, 16)) {
      errOut = "bad_enc_iv_or_tag";
      return false;
    }
    size_t ctMaxLen = (ctB64.length() * 3) / 4 + 4;
    if (ctMaxLen > 8192) {
      errOut = "enc_body_too_large";
      return false;
    }
    uint8_t* ctBuf = static_cast<uint8_t*>(malloc(ctMaxLen));
    uint8_t* ptBuf = static_cast<uint8_t*>(malloc(ctMaxLen + 1));
    if (!ctBuf || !ptBuf) {
      free(ctBuf);
      free(ptBuf);
      errOut = "oom";
      return false;
    }
    size_t ctLen = 0;
    if (mbedtls_base64_decode(
            ctBuf, ctMaxLen, &ctLen,
            reinterpret_cast<const unsigned char*>(ctB64.c_str()), ctB64.length()) != 0) {
      free(ctBuf);
      free(ptBuf);
      errOut = "bad_base64";
      return false;
    }
    bool ok = aes256GcmDecrypt(
        key32, iv,
        reinterpret_cast<const uint8_t*>(aad.c_str()), aad.length(),
        ctBuf, ctLen, tag, ptBuf);
    free(ctBuf);
    if (!ok) {
      mbedtls_platform_zeroize(ptBuf, ctMaxLen + 1);
      free(ptBuf);
      errOut = "gcm_decrypt_failed";
      return false;
    }
    ptBuf[ctLen] = '\0';
    plainOut = String(reinterpret_cast<const char*>(ptBuf));
    mbedtls_platform_zeroize(ptBuf, ctMaxLen + 1);
    free(ptBuf);
    return true;
  }

  void zeroKeysLocked() {
    mbedtls_platform_zeroize(_nodeKey, sizeof(_nodeKey));
    mbedtls_platform_zeroize(_kHttp, sizeof(_kHttp));
    mbedtls_platform_zeroize(_kHttpEnc, sizeof(_kHttpEnc));
    mbedtls_platform_zeroize(_kOtaEnc, sizeof(_kOtaEnc));
    mbedtls_platform_zeroize(_kDdp, sizeof(_kDdp));
    mbedtls_platform_zeroize(_kSync, sizeof(_kSync));
    mbedtls_platform_zeroize(_kDisc, sizeof(_kDisc));
    memset(_keyFp, 0, sizeof(_keyFp));
  }

  bool copyKey(const uint8_t src[32], uint8_t dst[32]) const {
    portENTER_CRITICAL(&_mux);
    bool p = _paired;
    if (p) memcpy(dst, src, 32);
    portEXIT_CRITICAL(&_mux);
    return p;
  }

  static void deriveSubkey(const uint8_t nodeKey[32], const char* label, uint8_t out32[32]) {
    hmacSha256(nodeKey, 32, reinterpret_cast<const uint8_t*>(label), strlen(label), out32);
  }

  static void deriveAllSubkeys(const uint8_t nodeKey[32],
                               uint8_t kHttp[32], uint8_t kHttpEnc[32],
                               uint8_t kOtaEnc[32], uint8_t kDdp[32],
                               uint8_t kSync[32], uint8_t kDisc[32],
                               char fpOut[9]) {
    deriveSubkey(nodeKey, "tetra-http-v1", kHttp);
    deriveSubkey(nodeKey, "tetra-http-enc-v1", kHttpEnc);
    deriveSubkey(nodeKey, "tetra-ota-enc-v1", kOtaEnc);
    deriveSubkey(nodeKey, "tetra-ddp-v1", kDdp);
    deriveSubkey(nodeKey, "tetra-sync-v1", kSync);
    deriveSubkey(nodeKey, "tetra-disc-v1", kDisc);

    // Fingerprint: SHA256(nodeKey || "tetra-fp-v1")[:4] as 8 lowercase hex chars
    uint8_t fpInput[32 + 11];
    memcpy(fpInput, nodeKey, 32);
    memcpy(fpInput + 32, "tetra-fp-v1", 11);
    uint8_t fpHash[32];
    sha256(fpInput, sizeof(fpInput), fpHash);
    mbedtls_platform_zeroize(fpInput, sizeof(fpInput));
    String fpHex = toHex(fpHash, 4);
    strlcpy(fpOut, fpHex.c_str(), 9);
  }

  bool isLockedOut() const {
    if (_lockoutUntilMs == 0) return false;
    return (int32_t)(_lockoutUntilMs - millis()) > 0;
  }

  void recordHttpAuthFailure() {
    _httpAuthErrors++;
    if (_consecAuthFail < 255) _consecAuthFail++;
    if (_consecAuthFail >= 5) {
      _lockoutUntilMs = millis() + 3000;
      _consecAuthFail = 0;
    }
  }

  bool consumeChallenge(const String& nonceHex) {
    uint8_t target[16];
    if (!fromHex(nonceHex, target, 16)) return false;
    uint32_t nowMs = millis();
    for (size_t i = 0; i < CHALLENGE_SLOTS; i++) {
      ChallengeSlot& s = _challenges[i];
      if (!s.active) continue;
      if ((uint32_t)(nowMs - s.issuedMs) > CHALLENGE_TTL_MS) {
        s.active = false;
        continue;
      }
      if (constantTimeEqual(s.nonce, target, 16)) {
        s.active = false;  // Single-use nonce!
        return true;
      }
    }
    return false;
  }

  bool isRetiredEpoch(uint32_t epochLo) const {
    for (size_t i = 0; i < _oldEpochCount; i++) {
      if (_oldEpochs[i] == epochLo) return true;
    }
    return false;
  }

  bool checkReplayReadOnly(uint32_t epochLo, uint64_t counter) const {
    if (!_replayInit) return true;
    if (epochLo != _replayEpoch) {
      return !isRetiredEpoch(epochLo);
    }
    if (counter > _replayMax) return true;
    uint64_t diff = _replayMax - counter;
    if (diff >= 64) return false;
    return ((_replayMask >> diff) & 1ULL) == 0ULL;
  }

  bool commitReplay(uint32_t epochLo, uint64_t counter) {
    if (!_replayInit) {
      _replayInit = true;
      _replayEpoch = epochLo;
      _replayMax = counter;
      _replayMask = 1ULL;
      return true;
    }
    if (epochLo != _replayEpoch) {
      if (isRetiredEpoch(epochLo)) return false;
      // Retire previous epoch cleanly so old packets cannot be replayed after Pi reboot
      _oldEpochs[_oldEpochHead] = _replayEpoch;
      _oldEpochHead = (_oldEpochHead + 1) % OLD_EPOCH_SLOTS;
      if (_oldEpochCount < OLD_EPOCH_SLOTS) _oldEpochCount++;
      _replayEpoch = epochLo;
      _replayMax = counter;
      _replayMask = 1ULL;
      return true;
    }
    if (counter > _replayMax) {
      uint64_t shift = counter - _replayMax;
      if (shift >= 64) {
        _replayMask = 1ULL;
      } else {
        _replayMask = (_replayMask << shift) | 1ULL;
      }
      _replayMax = counter;
      return true;
    }
    uint64_t diff = _replayMax - counter;
    if (diff >= 64) return false;
    if ((_replayMask >> diff) & 1ULL) return false;
    _replayMask |= (1ULL << diff);
    return true;
  }

  bool loadFromNvs() {
    Preferences prefs;
    if (!prefs.begin("tetrasec", true)) return false;
    if (prefs.getUInt("magic", 0) != 0x54533031UL) {  // "TS01"
      prefs.end();
      return false;
    }
    bool paired = prefs.getBool("paired", false);
    uint8_t mode = prefs.getUChar("mode", SEC_OPEN);
    if (mode > SEC_ENCRYPTED) mode = SEC_OPEN;

    uint8_t key[32] = {};
    bool hasKey = paired && (prefs.getBytesLength("nkey") == 32) &&
                  (prefs.getBytes("nkey", key, 32) == 32);
    prefs.end();

    if (hasKey) {
      uint8_t kHttp[32], kHttpEnc[32], kOtaEnc[32], kDdp[32], kSync[32], kDisc[32];
      char fp[9] = {};
      deriveAllSubkeys(key, kHttp, kHttpEnc, kOtaEnc, kDdp, kSync, kDisc, fp);
      portENTER_CRITICAL(&_mux);
      memcpy(_nodeKey, key, 32);
      memcpy(_kHttp, kHttp, 32);
      memcpy(_kHttpEnc, kHttpEnc, 32);
      memcpy(_kOtaEnc, kOtaEnc, 32);
      memcpy(_kDdp, kDdp, 32);
      memcpy(_kSync, kSync, 32);
      memcpy(_kDisc, kDisc, 32);
      strlcpy(_keyFp, fp, sizeof(_keyFp));
      _paired = true;
      _mode = mode;
      _keyGen++;
      portEXIT_CRITICAL(&_mux);
      mbedtls_platform_zeroize(key, 32);
      mbedtls_platform_zeroize(kHttp, 32);
      mbedtls_platform_zeroize(kHttpEnc, 32);
      mbedtls_platform_zeroize(kOtaEnc, 32);
      mbedtls_platform_zeroize(kDdp, 32);
      mbedtls_platform_zeroize(kSync, 32);
      mbedtls_platform_zeroize(kDisc, 32);
      return true;
    }
    return false;
  }

  bool saveToNvs() const {
    uint8_t keyCopy[32] = {};
    bool pairedCopy = false;
    uint8_t modeCopy = SEC_OPEN;
    portENTER_CRITICAL(&_mux);
    pairedCopy = _paired;
    modeCopy = _mode;
    if (pairedCopy) memcpy(keyCopy, _nodeKey, 32);
    portEXIT_CRITICAL(&_mux);

    Preferences prefs;
    if (!prefs.begin("tetrasec", false)) {
      mbedtls_platform_zeroize(keyCopy, 32);
      return false;
    }
    prefs.putUInt("magic", 0x54533031UL);
    prefs.putBool("paired", pairedCopy);
    prefs.putUChar("mode", modeCopy);
    if (pairedCopy) {
      prefs.putBytes("nkey", keyCopy, 32);
    }
    prefs.end();
    mbedtls_platform_zeroize(keyCopy, 32);
    return true;
  }

  void probeHardwareSecurity() {
    esp_chip_info_t chip = {};
    esp_chip_info(&chip);
    switch (chip.model) {
      case CHIP_ESP32:   _hwInfo.chipModel = "ESP32"; break;
      case CHIP_ESP32S2: _hwInfo.chipModel = "ESP32-S2"; break;
      case CHIP_ESP32S3: _hwInfo.chipModel = "ESP32-S3"; break;
      case CHIP_ESP32C3: _hwInfo.chipModel = "ESP32-C3"; break;
      case CHIP_ESP32C6: _hwInfo.chipModel = "ESP32-C6"; break;
      case CHIP_ESP32H2: _hwInfo.chipModel = "ESP32-H2"; break;
      default:           _hwInfo.chipModel = "ESP32-Unknown"; break;
    }
    _hwInfo.chipRevMajor = chip.revision / 100;
    _hwInfo.chipRevMinor = chip.revision % 100;
#if defined(SOC_AES_SUPPORTED) && SOC_AES_SUPPORTED
    _hwInfo.hwAes = true;
#else
    _hwInfo.hwAes = false;
#endif
#if defined(SOC_SHA_SUPPORTED) && SOC_SHA_SUPPORTED
    _hwInfo.hwSha = true;
#else
    _hwInfo.hwSha = false;
#endif
    _hwInfo.hwTrng = true;

    _hwInfo.flashEncEnabled = esp_flash_encryption_enabled();
    if (_hwInfo.flashEncEnabled) {
      esp_flash_enc_mode_t m = esp_get_flash_encryption_mode();
      _hwInfo.flashEncMode = (m == ESP_FLASH_ENC_MODE_RELEASE) ? "release" : "development";
    } else {
      _hwInfo.flashEncMode = "disabled";
    }
    _hwInfo.secureBootEnabled = esp_secure_boot_enabled();
    _hwInfo.secureBootV2Supported =
        (chip.model != CHIP_ESP32) || (chip.revision >= 300);
    _hwInfo.nvsEncPartition =
        (esp_partition_find_first(ESP_PARTITION_TYPE_DATA,
                                  ESP_PARTITION_SUBTYPE_DATA_NVS_KEYS,
                                  nullptr) != nullptr);
  }
};
