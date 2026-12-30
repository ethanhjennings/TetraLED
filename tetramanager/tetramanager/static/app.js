const STRIP_TYPES = [
  { id: "ws281x",      label: "WS281x (WS2812B/WS2811/WS2815)", short: "WS281x",        ch: 3 },
  { id: "fw1906",      label: "FW1906/WS2811 RGBCCT (6-ch)",     short: "FW1906 RGBCCT", ch: 5 },
  { id: "ws2805",      label: "WS2805 RGBCCT (5-ch)",            short: "WS2805 RGBCCT", ch: 5 },
  { id: "sk6812_rgbw", label: "SK6812/WS2814 RGBW (4-ch)",       short: "SK6812 RGBW",   ch: 4 },
  { id: "tm1814",      label: "TM1814 RGBW (4-ch)",              short: "TM1814 RGBW",   ch: 4 },
  { id: "ws2811_400k", label: "WS2811 400kHz (Legacy)",          short: "WS2811 400k",   ch: 3 },
  { id: "ws2812_wwa",  label: "WS2812 WWA (CW/WW/Amber)",        short: "WWA",           ch: 3 },
];

const KELVIN_MIN = 1500;
const KELVIN_MAX = 10000;

function legacyWarmthToKelvin(w) {
  const cw = Math.max(0, Math.min(1, Number(w ?? 0.55)));
  let mirek;
  if (cw <= 0.733) {
    const ww = Math.min(1.0, 0.45 + 0.75 * cw);
    const cool = Math.max(0.0, 0.55 - 0.75 * cw);
    const tot = Math.max(1e-6, ww + cool);
    mirek = (ww * 370.0 + cool * 153.0) / tot;
  } else {
    const extra = (cw - 0.733) / 0.267;
    mirek = 370.0 + extra * 84.0;
  }
  const raw = Math.round(1000000 / mirek / 50) * 50;
  return Math.max(KELVIN_MIN, Math.min(KELVIN_MAX, raw));
}

function kelvinToWarmth(k) {
  const ck = Math.max(KELVIN_MIN, Math.min(KELVIN_MAX, Number(k || 2950)));
  return Math.max(0, Math.min(1, (KELVIN_MAX - ck) / (KELVIN_MAX - KELVIN_MIN)));
}

function resolveWarmWhiteKelvin(ww) {
  if (ww && ww.kelvin != null && !Number.isNaN(Number(ww.kelvin))) {
    return Math.max(KELVIN_MIN, Math.min(KELVIN_MAX, Math.round(Number(ww.kelvin))));
  }
  return legacyWarmthToKelvin(ww?.warmth ?? 0.55);
}

function fmtKelvin(k) {
  return `${Math.round(Math.max(KELVIN_MIN, Math.min(KELVIN_MAX, Number(k || 2950))))} K`;
}

function normalizeWhiteBalance(wb) {
  const clamp = (v) => {
    const n = Number(v);
    if (!Number.isFinite(n)) return 1.0;
    return Math.max(0, Math.min(1, Math.round(n * 100) / 100));
  };
  return {
    r: clamp(wb?.r ?? 1.0),
    g: clamp(wb?.g ?? 1.0),
    b: clamp(wb?.b ?? 1.0),
    ww: clamp(wb?.ww ?? 1.0),
    cw: clamp(wb?.cw ?? 1.0),
  };
}

function getWhiteBalanceChannelsForStrip(stripType) {
  const meta = stripTypeMeta(stripType);
  if (stripType === "ws2812_wwa") {
    return [
      { key: "cw", label: "CW", color: "#d8eeff" },
      { key: "ww", label: "WW", color: "#ffd399" },
      { key: "r", label: "Amber", color: "#ff9b26" },
    ];
  }
  if (meta.ch >= 5) {
    return [
      { key: "r", label: "R", color: "#ff5c72" },
      { key: "g", label: "G", color: "#4ce68a" },
      { key: "b", label: "B", color: "#58b4ff" },
      { key: "ww", label: "WW", color: "#ffd399" },
      { key: "cw", label: "CW", color: "#d8eeff" },
    ];
  }
  if (meta.ch === 4) {
    return [
      { key: "r", label: "R", color: "#ff5c72" },
      { key: "g", label: "G", color: "#4ce68a" },
      { key: "b", label: "B", color: "#58b4ff" },
      { key: "ww", label: "W", color: "#fff3df" },
    ];
  }
  return [
    { key: "r", label: "R", color: "#ff5c72" },
    { key: "g", label: "G", color: "#4ce68a" },
    { key: "b", label: "B", color: "#58b4ff" },
  ];
}

function formatWhiteBalanceSummary(strip) {
  const wb = normalizeWhiteBalance(strip?.white_balance);
  const chs = getWhiteBalanceChannelsForStrip(strip?.strip_type);
  const isDefault = chs.every((c) => wb[c.key] >= 0.995);
  if (isDefault) return "";
  return " · WB " + chs.map((c) => `${c.label}${Math.round(wb[c.key] * 100)}`).join("/");
}

const COLOR_ORDERS = ["GRB", "RGB", "BRG", "RBG", "GBR", "BGR"];
// Matches PREVIEW_ZONE_PALETTE in effects.py
const ZONE_COLORS = [
  "#00dcff", // Cyan
  "#ff40c8", // Magenta
  "#ffbe1e", // Amber
  "#50ff5a", // Lime
  "#5a82ff", // Blue
  "#ff5f46", // Coral
  "#b964ff", // Violet
  "#28f5c3", // Teal
];

let appConfig = null;
let filesCache = { fseq: [], media: [] };
let controllersCache = [];
let editingStrips = [];
let editorPreview = { active: false, ctrlId: "", stripIdx: -1, zoneIdx: -1 };
let previewTimer = null;
let settingsTimer = null;
let pendingOtaTarget = null;
let activeShowId = "";
let activeShowFseq = "";
let activeShowPaused = false;
let activeShowName = "";
let activeMediaFile = "";
let activeMediaType = "";
let activeMediaLoop = false;
let activeMediaPaused = false;
let activeEngineMode = "idle";
let activeSceneId = "";
let _masterAnimUntil = 0;
let _deferredHomeRenderTimer = null;
let activeShowAvMs = 0;
let tvAudioDelayMs = 0;
let playbackVolume = 100;
let _lastNonZeroVolume = 100;
let npAvDragging = false;
let npTvAvDragging = false;
let npVolDragging = false;
const showAvTimers = {};
const briTimers = {};
const groupBriTimers = {};
let effModalTarget = null;
let effModalDraft = null;
let effModalInheritedBase = null;
let effModalTransition = null;
let effModalTimer = null;
let securityState = null;
let _secFleetDirty = false;
let _secUiAuthDirty = false;
let _lastBridgeStatus = null;
let authRole = "admin";
let authRequiredLocked = false;
let revealedApiToken = "";
let usbActiveTab = "pi";
let usbDetectedInfo = null;
let wsPort = null;
let wsPortIsWebUsb = false;
let wsReader = null;
let wsReadBuffer = "";
let wsReading = false;
let customEffectsCache = [];
let _tapBpmTimes = [];

const EFFECT_MODE_LABELS = {
  global: "Global",
  warm_white_shimmer: "White",
  solid: "Solid",
  pattern: "Pattern",
  gradient: "Pattern",
  palette: "Pattern",
  breathe: "Breathe",
  shimmer: "Shimmer",
  twinkle: "Twinkle",
  meteor: "Meteor",
  fire: "Fire",
  marquee: "Marquee",
  rainbow: "Rainbow",
  chase_strobe: "Chase + Strobe",
  fast_chase: "Fast Chase",
  sync_strobe: "Sync Strobe",
  custom_effect: "Studio FX",
  off: "Off",
};

const SHIMMER_PALETTE_LABELS = {
  warm_gold: "Warm Gold",
  cool_ice: "Cool Ice",
  prism_rainbow: "Prism",
  aurora: "Aurora",
  sunset_fire: "Sunset",
  custom: "Custom",
};

const SCENE_SWATCHES = [
  "#f5b95b",
  "#38e4ff",
  "#ff5c8a",
  "#3ddc84",
  "#9b6bff",
  "#ff7a3d",
  "#68a0ff",
  "#ffffff",
];

function fmtSignedMs(ms) {
  const n = Math.round(Number(ms) || 0);
  return `${n > 0 ? "+" : ""}${n} ms`;
}

function stripTypeMeta(id) {
  return STRIP_TYPES.find((t) => t.id === id) || STRIP_TYPES[0];
}

function esc(s) {
  return String(s ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function pct(val255) {
  return Math.round((Math.max(0, Math.min(255, Number(val255) || 0)) / 255) * 100) + "%";
}

function cleanNodeDisplayName(name) {
  return String(name || "Node").replace(/^TetraNode[-_ ]?/i, "") || name;
}

function toast(msg, durationMs = 2800) {
  const el = document.getElementById("toast");
  if (!el) return;
  el.textContent = msg;
  el.classList.remove("hidden");
  clearTimeout(el._t);
  el._t = setTimeout(() => el.classList.add("hidden"), durationMs);
}

function setButtonBusy(btn, busy, busyLabel = "Working…") {
  if (!btn) return;
  const target = btn.querySelector?.(".btn-label") || btn;
  if (busy) {
    if (btn.dataset._tetraBusy !== "1") {
      btn.dataset._tetraBusy = "1";
      target.dataset._origHtml = target.innerHTML;
      if ("disabled" in btn) btn.dataset._origDisabled = btn.disabled ? "1" : "0";
    }
    btn.classList?.add("is-busy");
    btn.setAttribute?.("aria-busy", "true");
    if ("disabled" in btn) btn.disabled = true;
    const nestedInput = target !== btn ? btn.querySelector?.("input") : null;
    if (nestedInput) nestedInput.disabled = true;
    target.innerHTML = `<span class="btn-spinner" aria-hidden="true"></span>${esc(busyLabel)}`;
  } else if (btn.dataset._tetraBusy === "1") {
    if (target.dataset._origHtml !== undefined) {
      target.innerHTML = target.dataset._origHtml;
      delete target.dataset._origHtml;
    }
    if ("disabled" in btn && btn.dataset._origDisabled !== undefined) {
      btn.disabled = btn.dataset._origDisabled === "1";
      delete btn.dataset._origDisabled;
    }
    const nestedInput = target !== btn ? btn.querySelector?.("input") : null;
    if (nestedInput) nestedInput.disabled = false;
    btn.classList?.remove("is-busy");
    btn.removeAttribute?.("aria-busy");
    delete btn.dataset._tetraBusy;
  }
}

async function withButtonSpinner(btn, busyLabel, fn) {
  const el = typeof btn === "string" ? document.getElementById(btn) : btn;
  if (el && el.dataset._tetraBusy === "1") return undefined;
  setButtonBusy(el, true, busyLabel);
  const setLabel = (nextLabel) => {
    if (el && el.dataset._tetraBusy === "1") setButtonBusy(el, true, nextLabel);
  };
  try {
    return await fn(setLabel);
  } finally {
    setButtonBusy(el, false);
  }
}

window.TetraUI = { setButtonBusy, withButtonSpinner };

function _matchWsRoute(url, method, bodyObj) {
  const m = (method || "GET").toUpperCase();
  if (m === "PATCH" && url === "/api/settings") return ["settings.patch", bodyObj || {}];
  if (m === "POST" && url === "/api/lights/master-power") return ["lights.master_power", bodyObj || {}];
  if (m === "POST" && url === "/api/effects/reset-overrides") return ["effects.reset", {}];
  if (m === "POST" && url === "/api/playback/start") return ["playback.start", bodyObj || {}];
  if (m === "POST" && url === "/api/playback/stop") return ["playback.stop", {}];
  if (m === "POST" && url === "/api/playback/pause") return ["playback.pause", bodyObj || {}];
  if (m === "POST" && url === "/api/playback/seek") return ["playback.seek", bodyObj || {}];
  let r;
  if (m === "POST" && (r = url.match(/^\/api\/controllers\/([^/]+)\/power$/))) {
    return ["controller.power", { controller_id: decodeURIComponent(r[1]), ...(bodyObj || {}) }];
  }
  if (m === "PATCH" && (r = url.match(/^\/api\/controllers\/([^/]+)\/brightness$/))) {
    return ["controller.brightness", { controller_id: decodeURIComponent(r[1]), ...(bodyObj || {}) }];
  }
  if (m === "PATCH" && (r = url.match(/^\/api\/controllers\/([^/]+)\/strips\/(\d+)\/zones\/(\d+)$/))) {
    return ["zone.patch", { controller_id: decodeURIComponent(r[1]), strip_index: +r[2], zone_index: +r[3], ...(bodyObj || {}) }];
  }
  if (m === "PATCH" && (r = url.match(/^\/api\/controllers\/([^/]+)\/strips\/(\d+)$/))) {
    return ["strip.patch", { controller_id: decodeURIComponent(r[1]), strip_index: +r[2], ...(bodyObj || {}) }];
  }
  if (m === "PATCH" && (r = url.match(/^\/api\/hue\/channels\/(\d+)$/))) {
    return ["hue.patch", { channel_id: +r[1], ...(bodyObj || {}) }];
  }
  if (m === "PATCH" && (r = url.match(/^\/api\/kasa\/devices\/([^/]+)$/))) {
    return ["kasa.patch", { device_id: decodeURIComponent(r[1]), ...(bodyObj || {}) }];
  }
  if (m === "PATCH" && (r = url.match(/^\/api\/groups\/([^/]+)\/state$/))) {
    return ["group.state", { group_id: decodeURIComponent(r[1]), ...(bodyObj || {}) }];
  }
  if (m === "POST" && (r = url.match(/^\/api\/scenes\/([^/]+)\/activate$/))) {
    return ["scene.activate", { scene_id: decodeURIComponent(r[1]) }];
  }
  if (m === "PATCH" && (r = url.match(/^\/api\/shows\/([^/]+)\/av-offset$/))) {
    return ["show.av_offset", { show_id: decodeURIComponent(r[1]), ...(bodyObj || {}) }];
  }
  return null;
}

async function api(url, opts = {}) {
  // Prefer instant WebSocket RPC for all live control routes when connected!
  if (window.TetraWS && window.TetraWS.connected && !(opts.body instanceof FormData)) {
    let parsedBody = null;
    if (typeof opts.body === "string") {
      try { parsedBody = JSON.parse(opts.body); } catch {}
    }
    const mapped = _matchWsRoute(url, opts.method || "GET", parsedBody);
    if (mapped) {
      try {
        return await window.TetraWS.call(mapped[0], mapped[1]);
      } catch (err) {
        if (err && err.message !== "WS_OFFLINE" && err.message !== "WebSocket disconnected") {
          throw err;
        }
      }
    }
  }
  const res = await fetch(url, opts);
  const data = await res.json().catch(() => ({}));
  if (res.status === 401 && data.auth_required) {
    authRequiredLocked = true;
    window.location.replace("/");
    throw new Error("Authentication required");
  }
  if (!res.ok) {
    const detailMsg =
      typeof data.detail === "string"
        ? data.detail
        : data.detail && typeof data.detail === "object"
        ? data.detail.error || JSON.stringify(data.detail)
        : `HTTP ${res.status}`;
    const err = new Error(detailMsg || `HTTP ${res.status}`);
    err.status = res.status;
    err.detail = data.detail;
    throw err;
  }
  return data;
}

function fmtTime(sec) {
  sec = Math.max(0, Math.floor(sec || 0));
  return `${Math.floor(sec / 60)}:${(sec % 60).toString().padStart(2, "0")}`;
}

function fmtBytes(n) {
  if (!n) return "0 B";
  if (n < 1024) return `${n} B`;
  if (n < 1048576) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / 1048576).toFixed(1)} MB`;
}

window.closeModal = function (id) {
  if (id === "controllerModal") {
    if (editorPreview.active) {
      stopEditorPreview(false);
    }
    clearStripWhiteBalancePreview();
  }
  if (id === "effectModal") {
    if (typeof _flushEffModalPendingMeta === "function") _flushEffModalPendingMeta(true);
    if (typeof _stopSolidBlinkPreview === "function") _stopSolidBlinkPreview();
    effModalTarget = null;
    effModalDraft = null;
    effModalInheritedBase = null;
    effModalTransition = null;
    const frame = document.getElementById("effModalFrame");
    if (frame) frame.classList.remove("is-settings-tab");
    document.getElementById("effPresetSaveForm")?.classList.add("hidden");
    effModalWb = null;
    effModalWbStrip = null;
    effModalGlobalOverridesCleared = false;
    _effModalPendingIconSpec = null;
    _effModalPendingWb = false;
    _effModalPendingDefOpenLight = null;
    if (typeof _setEffModalStatus === "function") _setEffModalStatus("");
  }
  if (id === "usbSetupModal") {
    if (window.TetraFlasher && window.TetraFlasher.isBusy()) {
      toast("Flashing in progress — wait until it finishes before closing.");
      return;
    }
    if (window.TetraFlasher) window.TetraFlasher.onModalClosed();
  }
  document.getElementById(id).classList.add("hidden");
};

// ---------------- Instant Leading+Trailing Live Slider Engine ----------------
// Fires immediately (0 ms) on first finger movement, streams continuously at 60 Hz over
// WebSocket with single-flight coalescing (never starves drags, never piles up backlogs),
// and guarantees a durable disk commit on release.
const _activeSliders = new WeakSet();
const _sliderTouchTs = new WeakMap();
const _sliderMoved = new WeakSet();
const _sliderChanged = new WeakSet();
let _lastActiveSlider = null;
const _liveDispatchers = new Map();

function _isSliderEl(el) {
  return !!(el && el.tagName === "INPUT" && (el.type === "range" || el.type === "color"));
}

function _markSliderDown(el) {
  _activeSliders.add(el);
  _sliderTouchTs.set(el, performance.now());
  _sliderMoved.delete(el);
  _sliderChanged.delete(el);
  _lastActiveSlider = el;
  if (typeof _cancelFadeForSliderEl === "function") _cancelFadeForSliderEl(el);
}

document.addEventListener("pointerdown", (e) => {
  if (_isSliderEl(e.target)) _markSliderDown(e.target);
}, true);
document.addEventListener("touchstart", (e) => {
  if (_isSliderEl(e.target)) _markSliderDown(e.target);
}, { capture: true, passive: true });
document.addEventListener("mousedown", (e) => {
  if (_isSliderEl(e.target)) _markSliderDown(e.target);
}, true);
document.addEventListener("input", (e) => {
  if (_isSliderEl(e.target)) {
    _sliderTouchTs.set(e.target, performance.now());
    _sliderMoved.add(e.target);
    _sliderChanged.delete(e.target);
    _lastActiveSlider = e.target;
  }
}, true);
document.addEventListener("change", (e) => {
  if (_isSliderEl(e.target)) {
    _sliderChanged.add(e.target);
    _sliderMoved.delete(e.target);
  }
}, true);
for (const evName of ["pointerup", "pointercancel", "touchend", "touchcancel", "mouseup"]) {
  document.addEventListener(evName, (e) => {
    const el = _isSliderEl(e.target) ? e.target : _lastActiveSlider;
    if (!el || !_isSliderEl(el)) return;
    _activeSliders.delete(el);
    _sliderTouchTs.set(el, performance.now());
    if (_lastActiveSlider === el) _lastActiveSlider = null;
    // Browsers skip `change` when a drag starts and ends on the exact same value (e.g. 50 -> 200 -> 50);
    // synthesize one so the backend still receives a final release commit to flush Hue immediately.
    if (_sliderMoved.has(el)) {
      _sliderMoved.delete(el);
      setTimeout(() => {
        if (!_sliderChanged.has(el) && !_activeSliders.has(el) && el.isConnected) {
          _sliderChanged.add(el);
          el.dispatchEvent(new Event("change", { bubbles: true }));
        }
      }, 30);
    }
  }, { capture: true, passive: true });
}

function isSliderBusy(el) {
  if (!el) return false;
  if (_activeSliders.has(el)) return true;
  if (el.matches && el.matches(":active")) return true;
  const ts = _sliderTouchTs.get(el) || 0;
  return ts > 0 && performance.now() - ts < 450;
}

function setSliderIfIdle(el, value, lblEl = null, labelText = null) {
  if (!el || isSliderBusy(el)) return false;
  if (String(el.value) !== String(value)) el.value = value;
  if (lblEl && labelText !== null) lblEl.textContent = labelText;
  return true;
}

function liveDispatch(key, value, sendFn, opts = {}) {
  const isFinal = !!opts.final;
  const wsConnected = !!(window.TetraWS && window.TetraWS.connected);
  const intervalMs = opts.intervalMs ?? (wsConnected ? 16 : 45);
  let st = _liveDispatchers.get(key);
  if (!st) {
    st = {
      timer: null,
      inFlight: false,
      hasPending: false,
      pendingVal: null,
      pendingFinal: false,
      lastSentAt: 0,
      sendFn,
    };
    _liveDispatchers.set(key, st);
  }
  st.sendFn = sendFn;
  st.pendingVal = opts.merge && st.hasPending ? opts.merge(st.pendingVal, value) : value;
  st.hasPending = true;
  if (isFinal) st.pendingFinal = true;

  const flush = () => {
    st.timer = null;
    if (st.inFlight || !st.hasPending) return;
    const valToSend = st.pendingVal;
    const finalToSend = st.pendingFinal;
    st.hasPending = false;
    st.pendingFinal = false;
    st.inFlight = true;
    st.lastSentAt = performance.now();
    Promise.resolve()
      .then(() => st.sendFn(valToSend, !finalToSend))
      .catch(() => {})
      .finally(() => {
        st.inFlight = false;
        if (!st.hasPending) return;
        const elapsed = performance.now() - st.lastSentAt;
        const wait = st.pendingFinal ? 0 : Math.max(0, intervalMs - elapsed);
        if (wait <= 1) flush();
        else if (!st.timer) st.timer = setTimeout(flush, wait);
      });
  };

  if (st.inFlight) return;
  const elapsed = performance.now() - st.lastSentAt;
  if (isFinal || elapsed >= intervalMs) {
    if (st.timer) {
      clearTimeout(st.timer);
      st.timer = null;
    }
    flush();
  } else if (!st.timer) {
    st.timer = setTimeout(flush, Math.max(1, intervalMs - elapsed));
  }
}

function _mergeSettingsPatch(base, add) {
  const out = { ...(base || {}), ...(add || {}) };
  for (const nested of ["warm_white", "shimmer", "solid_blink"]) {
    if (base && base[nested] && add && add[nested]) {
      out[nested] = { ...base[nested], ...add[nested] };
    }
  }
  return out;
}

function _applySettingsOptimistic(patch) {
  if (!appConfig || !patch) return;
  let colorTouched = false;
  for (const [k, v] of Object.entries(patch)) {
    if ((k === "warm_white" || k === "shimmer" || k === "solid_blink") && v && typeof v === "object") {
      appConfig[k] = { ...(appConfig[k] || {}), ...v };
      colorTouched = true;
    } else if (k !== "live") {
      appConfig[k] = v;
      if (
        k === "solid_color" ||
        k === "solid_blink" ||
        k === "idle_mode" ||
        k === "color_fx" ||
        k === "custom_effect_id" ||
        k === "global_brightness"
      ) {
        colorTouched = true;
      }
    }
  }
  if (colorTouched && typeof refreshStaticHueCardColors === "function") {
    refreshStaticHueCardColors();
  }
}

function scheduleSettingsPatch(patch, isLive = false) {
  _applySettingsOptimistic(patch);
  liveDispatch(
    "settings",
    patch,
    async (mergedPatch, liveFlag) => {
      try {
        const body = liveFlag ? { ...mergedPatch, live: true } : mergedPatch;
        const res = await api("/api/settings", {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
        });
        const st = _liveDispatchers.get("settings");
        if (!liveFlag || !st || !st.hasPending) {
          appConfig = res;
        }
      } catch (e) {
        toast("Save failed: " + e.message);
      }
    },
    {
      final: !isLive,
      merge: _mergeSettingsPatch,
    }
  );
}

// ---------------- Navigation Tabs & Settings Sidebar Sub-Tabs ----------------
let activeSettingsPane = "global";
let _activeMainTab = "home";

window.openSettingsSubtab = function (paneKey) {
  const key = paneKey || "global";
  activeSettingsPane = key;
  _activeMainTab = "settings";
  const settingsTabBtn = document.querySelector('.tab[data-tab="settings"]');
  const settingsPanel = document.getElementById("tab-settings");
  if (settingsTabBtn && settingsPanel && !settingsPanel.classList.contains("active")) {
    document.querySelectorAll(".tab").forEach((b) => b.classList.remove("active"));
    document.querySelectorAll(".tab-panel").forEach((p) => p.classList.remove("active"));
    settingsTabBtn.classList.add("active");
    settingsPanel.classList.add("active");
    document.body.classList.remove("studio-wide-mode");
  }
  document.querySelectorAll(".settings-nav-btn").forEach((b) => {
    b.classList.toggle("active", b.dataset.settingsPane === key);
  });
  document.querySelectorAll("#tab-settings .settings-pane").forEach((p) => {
    p.classList.toggle("active", p.dataset.settingsPane === key || p.id === "settings-pane-" + key);
  });

  if (key === "global") {
    loadAudioOutputStatus();
  } else if (key === "nodes") {
    loadControllers();
    window.TetraPlugins?.loadAllStates();
  } else if (key === "plugins") {
    window.TetraPlugins?.syncWithServer();
  } else if (key === "autogroups") {
    loadAutoGroupsStatus();
  } else if (key === "security") {
    loadSecurityStatus();
  } else if (key === "domain") {
    loadDomainStatus();
  } else if (key.startsWith("plugin:")) {
    const pid = key.slice(7);
    window.TetraPlugins?.loadPluginState(pid);
  }
};

document.querySelectorAll(".settings-nav-btn").forEach((btn) => {
  btn.addEventListener("click", () => {
    window.openSettingsSubtab(btn.dataset.settingsPane || "global");
  });
});

window.switchMainTab = function (tab) {
  const target = tab || "home";
  const panel = document.getElementById("tab-" + target);
  const btn = document.querySelector(`.tab[data-tab="${target}"]`);
  if (!panel || !btn) return;
  _activeMainTab = target;
  document.querySelectorAll(".tab").forEach((b) => b.classList.remove("active"));
  document.querySelectorAll(".tab-panel").forEach((p) => p.classList.remove("active"));
  btn.classList.add("active");
  panel.classList.add("active");

  let isWide = target === "sequencer" || target === "mapper";
  for (const mod of window.TetraPlugins?.getEnabledModules?.() || []) {
    const hit = (mod.topTabs || []).find((t) => t.id === target);
    if (hit && hit.wide) isWide = true;
  }
  document.body.classList.toggle("studio-wide-mode", isWide);

  if (target === "home") {
    loadControllers();
    window.TetraPlugins?.loadAllStates();
  }
  if (target === "shows") loadFiles();
  if (target === "settings") {
    window.openSettingsSubtab(activeSettingsPane || "global");
  }
  for (const mod of window.TetraPlugins?.getEnabledModules?.() || []) {
    try {
      mod.onTabChange?.(target);
    } catch (_) {}
  }
};

document.querySelectorAll(".tab").forEach((btn) => {
  btn.addEventListener("click", () => {
    window.switchMainTab(btn.dataset.tab || "home");
  });
});

// ---------------- Dynamic Plugin Host (Light Providers & Feature Plugins) ----------------
(function initPluginHostRegistry() {
  const registered = new Map();
  const loadedScripts = new Map(); // pluginId -> Promise<void>
  const loadedAssets = new Map(); // assetUrl -> Promise<void>
  let manifestsCache = [];

  function loadAssetScriptOnce(url) {
    if (!url) return Promise.resolve();
    if (loadedAssets.has(url)) return loadedAssets.get(url);
    const p = new Promise((resolve) => {
      const s = document.createElement("script");
      s.src = url + (url.includes("?") ? "&" : "?") + "v=" + Date.now();
      s.async = false;
      s.onload = () => resolve();
      s.onerror = () => {
        loadedAssets.delete(url);
        resolve();
      };
      document.head.appendChild(s);
    });
    loadedAssets.set(url, p);
    return p;
  }

  function loadScriptOnce(pluginId, url) {
    if (registered.has(pluginId)) return Promise.resolve();
    if (loadedScripts.has(pluginId)) return loadedScripts.get(pluginId);
    const p = new Promise((resolve) => {
      const s = document.createElement("script");
      s.src = `${url}${url.includes("?") ? "&" : "?"}v=${Date.now()}`;
      s.async = false;
      s.onload = () => resolve();
      s.onerror = () => {
        loadedScripts.delete(pluginId);
        resolve();
      };
      document.head.appendChild(s);
    });
    loadedScripts.set(pluginId, p);
    return p;
  }

  function refreshHomeViews() {
    renderHomeGroups();
    renderHomeStrips();
    updateOverridesBar();
  }

  function renderTopPluginTabs() {
    const slot = document.getElementById("pluginTopTabsSlot");
    if (!slot) return;
    const isGuest = authRole === "guest";
    const desiredTabs = [];
    for (const m of manifestsCache) {
      if (!m.enabled) continue;
      const mod = registered.get(m.id);
      if (!mod || !Array.isArray(mod.topTabs)) continue;
      for (const t of mod.topTabs) {
        if (isGuest && t.adminOnly !== false) continue;
        desiredTabs.push({ ...t, pluginId: m.id });
      }
    }
    const desiredIds = new Set(desiredTabs.map((t) => t.id));
    Array.from(slot.children).forEach((el) => {
      if (!desiredIds.has(el.dataset?.tab)) el.remove();
    });
    let cursor = 0;
    for (const t of desiredTabs) {
      let btn = slot.querySelector(`button.tab[data-tab="${t.id}"]`);
      if (!btn) {
        btn = document.createElement("button");
        btn.type = "button";
        btn.className = "tab";
        btn.dataset.tab = t.id;
        btn.dataset.pluginTab = t.pluginId;
        btn.textContent = t.label;
        btn.addEventListener("click", () => window.switchMainTab(t.id));
      }
      btn.classList.toggle("active", _activeMainTab === t.id);
      const atCursor = slot.children[cursor];
      if (atCursor !== btn) slot.insertBefore(btn, atCursor || null);
      cursor++;
    }
    if (!["home", "shows", "settings"].includes(_activeMainTab) && !desiredIds.has(_activeMainTab)) {
      window.switchMainTab("home");
    }
  }

  function syncRequiresPluginVisibility() {
    const enabledIds = new Set(manifestsCache.filter((m) => m.enabled).map((m) => m.id));
    document.querySelectorAll("[data-requires-plugin]").forEach((el) => {
      const reqPid = el.dataset.requiresPlugin;
      const allowed = !reqPid || enabledIds.has(reqPid);
      el.classList.toggle("hidden", !allowed);
    });
  }

  function renderSidebarAndDynamicPanes() {
    if (authRole === "guest") return;
    const linksEl = document.getElementById("settingsSidebarPluginLinks");
    const panesEl = document.getElementById("settingsDynamicPluginPanes");
    const nodesWrap = document.getElementById("pluginLightNodesWrap");
    const fadeSlot = document.getElementById("pluginFadeSettingsSlot");
    const sideBadge = document.getElementById("sidebarPluginsBadge");
    const enabledManifests = manifestsCache.filter((m) => m.enabled);
    const settingsManifests = enabledManifests.filter((m) => m.has_settings_pane !== false);

    if (sideBadge) {
      sideBadge.textContent = String(enabledManifests.length);
      sideBadge.className = enabledManifests.length ? "badge badge-ok" : "badge";
    }

    if (linksEl) {
      linksEl.innerHTML = settingsManifests
        .map((m) => {
          const paneKey = `plugin:${m.id}`;
          const isAct = activeSettingsPane === paneKey;
          const shortName = (m.name || m.id).replace(/\s+Bridge$|\s+Lights\s*&\s*Plugs$/i, "");
          return `<button type="button" class="settings-nav-btn is-plugin-sub ${isAct ? "active" : ""}" data-settings-pane="${esc(paneKey)}" onclick="openSettingsSubtab(this.dataset.settingsPane)"><span>&rdsh; ${esc(shortName)}</span></button>`;
        })
        .join("");
    }

    const enabledSettingsIds = new Set(settingsManifests.map((m) => m.id));
    if (panesEl) {
      Array.from(panesEl.children).forEach((child) => {
        const pid = child.dataset?.pluginPaneId;
        if (pid && !enabledSettingsIds.has(pid)) child.remove();
      });
    }
    for (const m of enabledManifests) {
      const mod = registered.get(m.id);
      if (!mod) continue;
      if (panesEl && m.has_settings_pane !== false && typeof mod.renderSettingsPane === "function") {
        let pane = panesEl.querySelector(`[data-plugin-pane-id="${m.id}"]`);
        if (!pane) {
          pane = document.createElement("div");
          pane.className = "settings-pane";
          pane.dataset.pluginPaneId = m.id;
          pane.dataset.settingsPane = `plugin:${m.id}`;
          panesEl.appendChild(pane);
        }
        pane.classList.toggle("active", activeSettingsPane === `plugin:${m.id}`);
        mod.renderSettingsPane(pane);
      }
      if (nodesWrap && typeof mod.renderNodeCards === "function") {
        mod.renderNodeCards(nodesWrap);
      }
      if (fadeSlot && typeof mod.renderFadeSettings === "function") {
        mod.renderFadeSettings(fadeSlot);
      }
    }

    const reorderPluginChildren = (container, attrName) => {
      if (!container) return;
      let cursor = 0;
      for (const m of enabledManifests) {
        const el = container.querySelector(`:scope > [${attrName}="${m.id}"]`);
        if (!el) continue;
        const atCursor = container.children[cursor];
        if (atCursor !== el) {
          container.insertBefore(el, atCursor || null);
        }
        cursor++;
      }
    };
    reorderPluginChildren(panesEl, "data-plugin-pane-id");
    reorderPluginChildren(nodesWrap, "data-plugin-nodes");
    reorderPluginChildren(fadeSlot, "data-plugin-fade");

    if (activeSettingsPane.startsWith("plugin:") && !enabledSettingsIds.has(activeSettingsPane.slice(7))) {
      window.openSettingsSubtab("plugins");
    }
  }

  function renderPluginManagerCard() {
    const grid = document.getElementById("pluginsManagerGrid");
    const badge = document.getElementById("pluginsMgrBadge");
    if (!grid) return;
    const enabledCount = manifestsCache.filter((m) => m.enabled).length;
    if (badge) {
      badge.textContent = `${enabledCount}/${manifestsCache.length} ENABLED`;
      badge.className = enabledCount ? "badge badge-ok" : "badge";
    }
    if (!manifestsCache.length) {
      grid.innerHTML = `<div class="muted">No plugins discovered.</div>`;
      return;
    }
    grid.innerHTML = manifestsCache
      .map((m) => {
        const stBadge = !m.available
          ? `<span class="badge badge-warn">UNAVAILABLE</span>`
          : m.enabled
          ? `<span class="badge badge-ok">ENABLED</span>`
          : `<span class="badge">DISABLED</span>`;
        const caps = (m.capabilities || [])
          .map((c) => `<span class="plugin-cap-chip">${esc(c)}</span>`)
          .join("");
        const unavailNote = !m.available && m.unavailable_reason
          ? `<div class="muted" style="font-size:0.76rem; color:var(--warn, #f5b95b);">${esc(m.unavailable_reason)}</div>`
          : "";
        const savedNote = !m.enabled && m.has_saved_config
          ? `<span class="muted" style="font-size:0.74rem;">Saved config preserved</span>`
          : "";
        const catBadge = m.category === "feature"
          ? `<span class="badge" style="font-size:0.64rem; opacity:0.8;">FEATURE</span>`
          : `<span class="badge" style="font-size:0.64rem; opacity:0.8;">LIGHTS</span>`;
        const mod = registered.get(m.id);
        const firstTab = (mod && Array.isArray(mod.topTabs) && mod.topTabs.length) ? mod.topTabs[0] : null;
        const actionBtn = !m.enabled
          ? ""
          : m.has_settings_pane !== false
          ? `<button type="button" class="btn btn-sm btn-primary" data-pid="${esc(m.id)}" onclick="openSettingsSubtab('plugin:' + this.dataset.pid)">Configure &rarr;</button>`
          : firstTab
          ? `<button type="button" class="btn btn-sm btn-primary" data-tabid="${esc(firstTab.id)}" onclick="window.switchMainTab(this.dataset.tabid)">Open ${esc(firstTab.label)} &rarr;</button>`
          : "";
        return `
          <div class="plugin-mgr-card ${m.enabled ? "is-enabled" : ""}">
            <div class="node-head" style="align-items:flex-start;">
              <div style="min-width:0;">
                <div class="node-title-row">
                  <span class="status-dot ${m.enabled ? "on" : "off"}"></span>
                  <span>${esc(m.name)}</span>
                  ${stBadge}
                  ${catBadge}
                </div>
                <div class="muted" style="font-size:0.78rem; margin-top:4px; line-height:1.45;">${esc(m.description || "")}</div>
              </div>
              <label class="power-switch" title="${m.enabled ? "Disable plugin" : "Enable plugin"}">
                <input type="checkbox" ${m.enabled ? "checked" : ""} ${!m.available ? "disabled" : ""} data-pid="${esc(m.id)}" onchange="window.togglePluginEnabled(this.dataset.pid, this.checked)" />
                <span class="power-slider"></span>
              </label>
            </div>
            <div class="plugin-cap-row">${caps}</div>
            ${unavailNote}
            <div class="btn-row" style="margin-top:auto; padding-top:4px; justify-content:space-between; align-items:center;">
              <div>${savedNote}</div>
              <div class="btn-row">
                ${actionBtn}
                ${m.has_saved_config ? `<button type="button" class="btn btn-sm btn-danger" data-pid="${esc(m.id)}" data-pname="${esc(m.name)}" onclick="window.clearPluginSavedData(this.dataset.pid, this.dataset.pname, this)">Reset Data</button>` : ""}
              </div>
            </div>
          </div>`;
      })
      .join("");
  }

  window.togglePluginEnabled = async function (pluginId, enable) {
    try {
      const endpoint = enable
        ? `/api/plugins/${encodeURIComponent(pluginId)}/enable`
        : `/api/plugins/${encodeURIComponent(pluginId)}/disable`;
      await api(endpoint, { method: "POST" });
      await window.TetraPlugins.syncWithServer();
      await loadConfig();
      if (authRole !== "guest") loadAutoGroupsStatus();
      toast(enable ? `Enabled ${pluginId} plugin` : `Disabled ${pluginId} plugin (saved config kept)`);
    } catch (e) {
      toast("Plugin toggle failed: " + e.message);
      await window.TetraPlugins.syncWithServer();
    }
  };

  window.clearPluginSavedData = async function (pluginId, name, btn) {
    if (!window.confirm(`Reset all saved settings, paired bridges/devices, and credentials for "${name}"?`)) return;
    await withButtonSpinner(btn, "Resetting…", async () => {
      try {
        await api(`/api/plugins/${encodeURIComponent(pluginId)}/data`, { method: "DELETE" });
        await window.TetraPlugins.syncWithServer();
        await loadConfig();
        if (authRole !== "guest") loadAutoGroupsStatus();
        toast(`Cleared saved data for ${name}`);
      } catch (e) {
        toast("Reset plugin data failed: " + e.message);
      }
    });
  };

  window.TetraPlugins = {
    api,
    esc,
    pct,
    toast,
    setButtonBusy,
    withButtonSpinner,
    liveDispatch,
    setSliderIfIdle,
    scheduleSettingsPatch,
    getAppConfig: () => appConfig,
    getAuthRole: () => authRole,
    markLightTilePowerUi: (id, p) => _markLightTilePowerUi(id, p),
    renderHomeGroups: () => renderHomeGroups(),
    syncMasterPowerToggle: (f) => syncMasterPowerToggle(f),
    refreshHomeViews,
    loadAssetScriptOnce,
    isEnabled(pluginId) {
      return manifestsCache.some((m) => m.id === pluginId && m.enabled);
    },
    register(mod) {
      if (!mod || !mod.id) return;
      registered.set(mod.id, mod);
    },
    get(id) {
      return registered.get(id) || null;
    },
    getEnabledModules() {
      const enabledSet = new Set(manifestsCache.filter((m) => m.enabled).map((m) => m.id));
      const out = [];
      for (const m of manifestsCache) {
        if (enabledSet.has(m.id) && registered.has(m.id)) out.push(registered.get(m.id));
      }
      return out;
    },
    async syncWithServer() {
      try {
        const res = await api("/api/plugins");
        manifestsCache = res.plugins || [];
      } catch (_) {
        return;
      }
      const enabledIds = new Set(manifestsCache.filter((m) => m.enabled).map((m) => m.id));
      for (const [pid, mod] of registered.entries()) {
        if (!enabledIds.has(pid)) {
          try {
            mod.unmount?.();
          } catch (_) {}
        }
      }
      await Promise.all(
        manifestsCache
          .filter((m) => m.enabled && m.ui_url)
          .map((m) => loadScriptOnce(m.id, m.ui_url))
      );
      await Promise.all(
        this.getEnabledModules().map((mod) =>
          typeof mod.mount === "function" ? Promise.resolve(mod.mount()).catch(() => {}) : Promise.resolve()
        )
      );
      renderTopPluginTabs();
      syncRequiresPluginVisibility();
      renderSidebarAndDynamicPanes();
      if (authRole !== "guest") renderPluginManagerCard();
      for (const mod of this.getEnabledModules()) {
        try {
          mod.onPluginsChanged?.();
        } catch (_) {}
      }
      await this.loadAllStates();
      await window.loadCustomEffectsCatalog?.();
      await loadGuestAiStatus();
      refreshHomeViews();
    },
    async loadAllStates() {
      const mods = this.getEnabledModules();
      await Promise.all(mods.map((m) => (typeof m.loadState === "function" ? m.loadState() : Promise.resolve())));
      renderSidebarAndDynamicPanes();
      refreshHomeViews();
    },
    async loadPluginState(pluginId) {
      const mod = registered.get(pluginId);
      if (mod && typeof mod.loadState === "function") {
        await mod.loadState();
        refreshHomeViews();
      }
    },
    handleWsScopes(scopes) {
      const all = scopes.has("all");
      for (const mod of this.getEnabledModules()) {
        const match = all || (mod.wsScopes || []).some((s) => scopes.has(s));
        if (match && typeof mod.loadState === "function") {
          mod.loadState().then(() => refreshHomeViews());
        }
      }
    },
    notifyConfigSynced() {
      for (const mod of this.getEnabledModules()) {
        try {
          mod.onConfigSynced?.();
        } catch (_) {}
      }
    },
    setAllPowerLocal(desired, powerMap = null) {
      for (const mod of this.getEnabledModules()) {
        try {
          mod.setAllPowerLocal?.(desired, powerMap);
        } catch (_) {}
      }
    },
    getAllPluginHomeLights() {
      const out = [];
      for (const mod of this.getEnabledModules()) {
        if (typeof mod.getHomeLights === "function") {
          out.push(...mod.getHomeLights());
        }
      }
      return out;
    },
  };
})();

// ---------------- Config & Settings ----------------
async function loadConfig() {
  appConfig = await api("/api/config");
  if (!_appliedDefaultOpenLights && appConfig && Array.isArray(appConfig.groups)) {
    _appliedDefaultOpenLights = true;
    _expandParentsForLights(appConfig.default_open_lights, appConfig.groups);
  }
  syncControlsFromConfig();
  renderHomeScenes();
  renderHomeGroups();
  renderHomeStrips();
  updateOverridesBar();
  renderShows();
  if (typeof renderVirtualStripsNodes === "function") renderVirtualStripsNodes();
  if (effModalDraft && typeof renderEffPresetsBar === "function") renderEffPresetsBar(true);
}

const _VIS_RANK = { public: 0, private: 1, invisible: 2 };
const _VIS_DESC = {
  public: "Visible and controllable by everyone (Settings tab is disabled in Guest Mode).",
  private: "Shown grayed out in Guest Mode matching real state, but cannot be controlled by guests.",
  invisible: "Only visible when signed in as admin — completely hidden from Guest Mode.",
};
function _normVis(vis, legacyPriv) {
  if (vis === "public" || vis === "private" || vis === "invisible") return vis;
  return legacyPriv ? "invisible" : "public";
}
function _maxVis(...vals) {
  let best = "public";
  let bestR = 0;
  for (const v of vals) {
    const r = _VIS_RANK[v] || 0;
    if (r > bestR) {
      bestR = r;
      best = v;
    }
  }
  return best;
}
function _visBadgeHtml(vis, { title = "", mini = true } = {}) {
  const cls = mini ? " hue-pill-mini" : "";
  if (vis === "invisible") {
    return `<span class="badge badge-invisible${cls} admin-only" title="${esc(title || "Admin only — hidden from Guest Mode")}">Invisible</span>`;
  }
  if (vis === "private") {
    return `<span class="badge badge-private${cls}" title="${esc(title || "Visible read-only in Guest Mode")}">Private</span>`;
  }
  return "";
}
function _syncVisibilityPills(containerId, ownVis, minVis = "public", hintEl = null, inheritNote = "") {
  const wrap = document.getElementById(containerId);
  const effVis = _maxVis(ownVis, minVis);
  const minR = _VIS_RANK[minVis] || 0;
  if (wrap) {
    wrap.querySelectorAll(".pill[data-vis]").forEach((p) => {
      const v = p.dataset.vis;
      const locked = (_VIS_RANK[v] || 0) < minR;
      p.disabled = locked;
      p.classList.toggle("active", v === effVis);
    });
  }
  if (hintEl) {
    const base = _VIS_DESC[effVis] || "";
    hintEl.textContent = minR > 0 && inheritNote ? `${inheritNote} ${base}` : base;
    hintEl.classList.remove("hidden");
  }
}

function _isGuestControllableLight(l) {
  if (l?.disabled) return false;
  if (authRole !== "guest") return true;
  return !l?.isPrivate;
}

function _syncEffModalTabsForRole(isGlobal) {
  const tabs = document.getElementById("effModalTabs");
  if (tabs) tabs.classList.toggle("hidden", !!isGlobal);
  const sBtn = document.getElementById("effSettingsTabBtn") || tabs?.querySelector('.pill[data-eff-tab="settings"]');
  if (sBtn) {
    const disabled = authRole === "guest" || !!isGlobal;
    sBtn.disabled = disabled;
    sBtn.title = authRole === "guest" ? "Admin login required to edit settings" : "";
  }
}

function syncGlobalBriSliderDisplay() {
  if (!appConfig) return;
  const lights = getAllHomeLights().filter(_isGuestControllableLight);
  const masterOn = !lights.length || !!activeShowId || lights.some((l) => isLightEffectivelyOn(l));
  const saved = appConfig.global_brightness ?? 255;
  const fade = lights.length > 0
    ? _trackPowerFade("global", masterOn, saved, _resolveGlobalFadeMs(masterOn))
    : null;
  const shown = fade ? fade.shownBri : (masterOn ? saved : 0);
  setSliderIfIdle(
    document.getElementById("globalBriSlider"),
    shown,
    document.getElementById("globalBriPct"),
    pct(shown)
  );
}

function syncControlsFromConfig() {
  if (!appConfig) return;
  syncGlobalBriSliderDisplay();

  setSliderIfIdle(
    document.getElementById("lookaheadSlider"),
    appConfig.lookahead_ms,
    document.getElementById("lookaheadVal"),
    appConfig.lookahead_ms
  );
  const bto = appConfig.bridge_idle_timeout_sec ?? 30;
  setSliderIfIdle(
    document.getElementById("bridgeTimeoutSlider"),
    bto,
    document.getElementById("bridgeTimeoutVal"),
    bto
  );
  setSliderIfIdle(
    document.getElementById("avOffsetSlider"),
    appConfig.av_offset_ms,
    document.getElementById("avOffsetVal"),
    appConfig.av_offset_ms
  );
  syncTvAudioDelayUi(appConfig.media_audio_delay_ms ?? 0);
  syncVolumeUi(appConfig.volume ?? 100);
  setSliderIfIdle(
    document.getElementById("gammaSlider"),
    appConfig.gamma,
    document.getElementById("gammaVal"),
    Number(appConfig.gamma).toFixed(1)
  );
  const bfVal = appConfig.black_floor ?? 0.5;
  setSliderIfIdle(
    document.getElementById("blackFloorSlider"),
    bfVal,
    document.getElementById("blackFloorVal"),
    fmtBlackFloor(bfVal)
  );
  document.getElementById("hdmiVoSelect").value = appConfig.hdmi_video_output || "auto";
  document.getElementById("hdmiBlackScreenToggle").checked = appConfig.hdmi_black_screen !== false;
  const stModeEl = document.getElementById("showStaticModeSelect");
  if (stModeEl) stModeEl.value = appConfig.show_static_lights_mode || "turn_off";
  const stDimPct = Math.max(1, Math.min(100, Math.round(Number(appConfig.show_static_lights_dim_pct ?? 15))));
  setSliderIfIdle(
    document.getElementById("showStaticDimSlider"),
    stDimPct,
    document.getElementById("showStaticDimVal"),
    `${stDimPct}%`
  );
  const stExclPrivEl = document.getElementById("showStaticExcludePrivateToggle");
  if (stExclPrivEl) stExclPrivEl.checked = !!appConfig.show_static_lights_exclude_private;
  const stSeqEl = document.getElementById("showStaticApplySeqToggle");
  if (stSeqEl) stSeqEl.checked = appConfig.show_static_lights_apply_sequencer !== false;
  const stBridgeEl = document.getElementById("showStaticApplyBridgeToggle");
  if (stBridgeEl) stBridgeEl.checked = appConfig.show_static_lights_apply_bridge !== false;
  const interpEl = document.getElementById("nodeFrameInterpToggle");
  if (interpEl) interpEl.checked = appConfig.node_frame_interp !== false;
  const ditherEl = document.getElementById("enableDitheringToggle");
  if (ditherEl) ditherEl.checked = !!appConfig.enable_dithering;
  const whiteDitherEl = document.getElementById("enableWhiteDitheringToggle");
  if (whiteDitherEl) whiteDitherEl.checked = !!appConfig.enable_white_dithering;
  const pOn = appConfig.power_on_ms ?? 420;
  const pOff = appConfig.power_off_ms ?? 550;
  setSliderIfIdle(document.getElementById("powerOnMsSlider"), pOn, document.getElementById("powerOnMsVal"), fmtFadeMs(pOn));
  setSliderIfIdle(document.getElementById("powerOffMsSlider"), pOff, document.getElementById("powerOffMsVal"), fmtFadeMs(pOff));
  const matchFadeEl = document.getElementById("sliderFadeModePills");
  if (matchFadeEl) {
    const sfm = _getSliderFadeMode();
    matchFadeEl.querySelectorAll(".pill[data-sfm]").forEach((p) => {
      p.classList.toggle("active", p.dataset.sfm === sfm);
    });
  }
  window.TetraPlugins?.notifyConfigSynced();

  const ww = appConfig.warm_white;
  const wwK = resolveWarmWhiteKelvin(ww);
  setSliderIfIdle(
    document.getElementById("wwBriSlider"),
    ww.brightness,
    document.getElementById("wwBriVal"),
    ww.brightness
  );
  setSliderIfIdle(
    document.getElementById("wwWarmthSlider"),
    wwK,
    document.getElementById("wwWarmthVal"),
    fmtKelvin(wwK)
  );

  const tSpeed = Number(appConfig.test_speed || 1.0);
  setSliderIfIdle(
    document.getElementById("testSpeedSlider"),
    Math.round(tSpeed * 100),
    document.getElementById("testSpeedVal"),
    tSpeed.toFixed(2) + "x"
  );

  const fps = ww.fps || 40;
  setSliderIfIdle(
    document.getElementById("ambientFpsSlider"),
    fps,
    document.getElementById("ambientFpsVal"),
    fps
  );
  setSliderIfIdle(
    document.getElementById("settingsFpsSlider"),
    fps,
    document.getElementById("settingsFpsVal"),
    fps
  );

  const sm = appConfig.shimmer || {};
  syncShimmerUi(sm);

  const [r, g, b] = appConfig.solid_color || [255, 190, 100];
  setSliderIfIdle(
    document.getElementById("solidColorPicker"),
    "#" + [r, g, b].map((v) => v.toString(16).padStart(2, "0")).join("")
  );
  if (homeSolidPicker) {
    homeSolidPicker.setRgb([r, g, b]);
    homeSolidPicker.refreshSaved();
  }
  if (homeColorFxEditor) {
    homeColorFxEditor.setState(appConfig.idle_mode, appConfig.color_fx);
    homeColorFxEditor.refreshSaved();
  }

  updateIdleModeUi(appConfig.idle_mode);
}

function syncShimmerUi(sm) {
  const pal = sm.palette || "warm_gold";
  const [sr, sg, sb] = sm.base_color || [255, 185, 110];
  const smInt = Number(sm.intensity ?? 0.45);
  const smSpd = Number(sm.speed ?? 1.2);
  const smSpk = Number(sm.sparkle_density ?? 0.30);
  const smShp = Number(sm.sharpness ?? 2.0);
  const smSpr = Number(sm.color_spread ?? 0.35);
  const smFlw = Number(sm.wave_flow ?? 0.30);
  const smBst = Number(sm.strobe_burst ?? 0.0);

  const palSel = document.getElementById("smPaletteSelect");
  if (palSel) palSel.value = pal;
  document.getElementById("smCustomColorWrap")?.classList.toggle("hidden", pal !== "custom");
  setSliderIfIdle(
    document.getElementById("smColorPicker"),
    "#" + [sr, sg, sb].map((v) => Math.max(0, Math.min(255, Math.round(v))).toString(16).padStart(2, "0")).join("")
  );

  setSliderIfIdle(document.getElementById("smIntSlider"), Math.round(smInt * 100), document.getElementById("smIntVal"), Math.round(smInt * 100) + "%");
  setSliderIfIdle(document.getElementById("smSpdSlider"), Math.round(smSpd * 100), document.getElementById("smSpdVal"), smSpd.toFixed(2) + "x");
  setSliderIfIdle(document.getElementById("smSpkSlider"), Math.round(smSpk * 100), document.getElementById("smSpkVal"), Math.round(smSpk * 100) + "%");
  setSliderIfIdle(document.getElementById("smShpSlider"), Math.round(smShp * 10), document.getElementById("smShpVal"), smShp.toFixed(1));
  setSliderIfIdle(document.getElementById("smSprSlider"), Math.round(smSpr * 100), document.getElementById("smSprVal"), Math.round(smSpr * 100) + "%");
  setSliderIfIdle(document.getElementById("smFlwSlider"), Math.round(smFlw * 100), document.getElementById("smFlwVal"), Math.round(smFlw * 100) + "%");
  setSliderIfIdle(document.getElementById("smBstSlider"), Math.round(smBst * 100), document.getElementById("smBstVal"), Math.round(smBst * 100) + "%");
}

const SHIMMER_PRESETS = {
  subtle:  { palette: "warm_gold",     intensity: 0.20, speed: 0.50, sparkle_density: 0.10, sharpness: 1.2, color_spread: 0.15, wave_flow: 0.20, strobe_burst: 0.00 },
  fairy:   { palette: "warm_gold",     intensity: 0.58, speed: 1.40, sparkle_density: 0.50, sharpness: 3.2, color_spread: 0.35, wave_flow: 0.25, strobe_burst: 0.00 },
  prism:   { palette: "prism_rainbow", intensity: 0.78, speed: 2.80, sparkle_density: 0.65, sharpness: 3.6, color_spread: 0.85, wave_flow: 0.85, strobe_burst: 0.15 },
  extreme: { palette: "prism_rainbow", intensity: 1.00, speed: 10.50, sparkle_density: 1.00, sharpness: 8.5, color_spread: 1.00, wave_flow: 0.65, strobe_burst: 0.90 },
};

window.applyShimmerPreset = function (name) {
  const p = SHIMMER_PRESETS[name];
  if (!p) return;
  syncShimmerUi({ ...(appConfig?.shimmer || {}), ...p });
  scheduleSettingsPatch({ idle_mode: "shimmer", shimmer: p });
};

function updateIdleModeUi(mode) {
  document.querySelectorAll("#idleModePills .pill").forEach((p) => {
    p.classList.toggle("active", p.dataset.mode === mode);
  });
  document.getElementById("warmWhiteControls")?.classList.toggle("hidden", mode !== "warm_white_shimmer");
  document.getElementById("shimmerControls")?.classList.toggle("hidden", mode !== "shimmer");
  document.getElementById("testEffectControls")?.classList.toggle(
    "hidden",
    !["fast_chase", "sync_strobe", "chase_strobe"].includes(mode)
  );
  const isColorFx = !!(window.TetraColor && window.TetraColor.isColorFxMode(mode));
  document.getElementById("solidControls")?.classList.toggle("hidden", mode !== "solid");
  document.getElementById("colorFxControls")?.classList.toggle("hidden", !isColorFx);
  document.getElementById("customEffectControls")?.classList.toggle("hidden", mode !== "custom_effect");
  if (document.getElementById("homeSolidColorPickerMount") && mode === "solid") ensureHomeSolidPicker();
  if (document.getElementById("homeColorFxMount") && isColorFx) ensureHomeColorFxEditor(mode);
  if (document.getElementById("homeCustomEffectSelect") && mode === "custom_effect") syncHomeCustomEffectUi();
  const gBtn = document.getElementById("btnGlobalEffect");
  if (gBtn) {
    const lbl = EFFECT_MODE_LABELS[mode] || mode || "Global";
    gBtn.textContent = mode && mode !== "off" ? `Global · ${lbl}` : "Global Effect";
  }
}

function renderDynamicEffectSliders(containerEl, effObj, valuesMap, onChangeFn) {
  if (!containerEl) return;
  const sliders = (effObj && effObj.sliders) || [];
  if (!sliders.length) {
    containerEl.innerHTML = "";
    return;
  }
  const sig = `${effObj.id}:${sliders.map((s) => s.id).join(",")}`;
  if (containerEl.dataset.sliderSig !== sig) {
    containerEl.dataset.sliderSig = sig;
    containerEl.innerHTML = sliders
      .map((sp) => {
        const cur = valuesMap[sp.id] ?? sp.default;
        if (sp.type === "color") {
          return `<label class="color-inline"><span>${esc(sp.label)}</span><input type="color" data-csid="${esc(sp.id)}" value="${esc(cur || "#00f5ff")}" /></label>`;
        }
        if (sp.type === "toggle") {
          return `<label class="checkbox-row"><input type="checkbox" data-csid="${esc(sp.id)}" ${cur ? "checked" : ""} /><span>${esc(sp.label)}</span></label>`;
        }
        const dec = Number(sp.step || 0.05) >= 1 ? 0 : 2;
        return `<label><span>${esc(sp.label)} <strong data-csval="${esc(sp.id)}">${Number(cur).toFixed(dec)}${esc(sp.unit || "")}</strong></span><input type="range" data-csid="${esc(sp.id)}" min="${sp.min}" max="${sp.max}" step="${sp.step || 0.05}" value="${cur}" /></label>`;
      })
      .join("");
    containerEl.querySelectorAll("[data-csid]").forEach((inp) => {
      const sid = inp.dataset.csid;
      const sp = sliders.find((s) => s.id === sid);
      const fire = (isLive) => {
        let val;
        if (inp.type === "checkbox") val = inp.checked;
        else if (inp.type === "color") val = inp.value;
        else {
          val = parseFloat(inp.value);
          const lbl = containerEl.querySelector(`[data-csval="${sid}"]`);
          const dec = Number(sp?.step || 0.05) >= 1 ? 0 : 2;
          if (lbl) lbl.textContent = val.toFixed(dec) + (sp?.unit || "");
        }
        onChangeFn(sid, val, isLive);
      };
      inp.addEventListener("input", () => fire(true));
      inp.addEventListener("change", () => fire(false));
      if (inp.type === "color" && window.TetraColor) {
        window.TetraColor.enhanceColorInput(inp);
      }
    });
  } else {
    sliders.forEach((sp) => {
      const inp = containerEl.querySelector(`[data-csid="${sp.id}"]`);
      if (!inp || isSliderBusy(inp)) return;
      const cur = valuesMap[sp.id] ?? sp.default;
      if (inp.type === "checkbox") inp.checked = !!cur;
      else if (inp.type === "color") inp.value = cur || "#00f5ff";
      else {
        inp.value = cur;
        const lbl = containerEl.querySelector(`[data-csval="${sp.id}"]`);
        const dec = Number(sp.step || 0.05) >= 1 ? 0 : 2;
        if (lbl) lbl.textContent = Number(cur).toFixed(dec) + (sp.unit || "");
      }
    });
  }
}

function _resolveValidCustomEffectId(rawId) {
  const id = String(rawId || "").trim();
  if (id && customEffectsCache.some((e) => e.id === id)) return id;
  if (customEffectsCache.length) return customEffectsCache[0].id || "";
  return authRole === "guest" ? "" : id;
}

function syncHomeCustomEffectUi() {
  const sel = document.getElementById("homeCustomEffectSelect");
  const bpmEl = document.getElementById("homeBpmVal");
  if (bpmEl && appConfig) bpmEl.textContent = Math.round(appConfig.home_bpm || 120);
  if (!sel) return;
  const curId = _resolveValidCustomEffectId(appConfig && appConfig.custom_effect_id);
  const optsSig = customEffectsCache.map((e) => `${e.id}:${e.name}`).join("|");
  if (sel.dataset.optsSig !== optsSig) {
    sel.dataset.optsSig = optsSig;
    sel.innerHTML = customEffectsCache.length
      ? customEffectsCache.map((e) => `<option value="${esc(e.id)}">[${esc(e.category || "Custom")}] ${esc(e.name)}</option>`).join("")
      : `<option value="">No Studio Effects yet</option>`;
  }
  if (curId && sel.value !== curId) sel.value = curId;
  const effObj = customEffectsCache.find((e) => e.id === sel.value);
  const vals = { ...(effObj?.slider_values || {}), ...((appConfig && appConfig.custom_effect_params) || {}) };
  renderDynamicEffectSliders(
    document.getElementById("homeCustomEffectSliders"),
    effObj,
    vals,
    (sid, val, isLive) => {
      const nextP = { ...((appConfig && appConfig.custom_effect_params) || {}), [sid]: val };
      if (appConfig) appConfig.custom_effect_params = nextP;
      scheduleSettingsPatch({ idle_mode: "custom_effect", custom_effect_id: sel.value, custom_effect_params: nextP }, isLive);
    }
  );
}

window.loadCustomEffectsCatalog = async function () {
  if (window.TetraPlugins && !window.TetraPlugins.isEnabled("effect_studio")) {
    customEffectsCache = [];
    syncHomeCustomEffectUi();
    if (effModalDraft) syncEffectModalUi();
    renderHomeGroups();
    renderHomeStrips();
    return;
  }
  try {
    const res = await api("/api/effects/custom");
    customEffectsCache = res.effects || [];
    syncHomeCustomEffectUi();
    if (effModalDraft) syncEffectModalUi();
    renderHomeGroups();
    renderHomeStrips();
  } catch (_) {}
};

document.getElementById("homeCustomEffectSelect")?.addEventListener("change", (e) => {
  const id = e.target.value;
  if (!id) return;
  const effObj = customEffectsCache.find((x) => x.id === id);
  const defP = { ...(effObj?.slider_values || {}) };
  if (appConfig) {
    appConfig.idle_mode = "custom_effect";
    appConfig.custom_effect_id = id;
    appConfig.custom_effect_params = defP;
  }
  syncHomeCustomEffectUi();
  scheduleSettingsPatch({ idle_mode: "custom_effect", custom_effect_id: id, custom_effect_params: defP }, false);
});

document.getElementById("btnHomeOpenStudio")?.addEventListener("click", () => {
  const id = document.getElementById("homeCustomEffectSelect")?.value || (appConfig && appConfig.custom_effect_id);
  window.EffectStudio?.openEffectById(id);
});
document.getElementById("btnEffOpenStudio")?.addEventListener("click", () => {
  const id = document.getElementById("effCustomEffectSelect")?.value || (appConfig && appConfig.custom_effect_id);
  closeModal("effectModal");
  window.EffectStudio?.openEffectById(id);
});

document.getElementById("btnHomeTapBpm")?.addEventListener("click", () => {
  const now = performance.now();
  if (_tapBpmTimes.length && now - _tapBpmTimes[_tapBpmTimes.length - 1] > 2200) _tapBpmTimes = [];
  _tapBpmTimes.push(now);
  if (_tapBpmTimes.length > 6) _tapBpmTimes.shift();
  if (_tapBpmTimes.length >= 2) {
    let sum = 0;
    for (let i = 1; i < _tapBpmTimes.length; i++) sum += _tapBpmTimes[i] - _tapBpmTimes[i - 1];
    const bpm = Math.max(40, Math.min(240, Math.round(60000 / (sum / (_tapBpmTimes.length - 1)))));
    const el = document.getElementById("homeBpmVal");
    if (el) el.textContent = bpm;
    scheduleSettingsPatch({ home_bpm: bpm }, false);
  }
});

// Sandboxed Guest AI Vibe Generator (strictly Ollama / Gemini Flash-Lite — NEVER Antigravity!)
async function loadGuestAiStatus() {
  const card = document.getElementById("guestAiCard");
  if (!card) return;
  if (authRole !== "guest" || (window.TetraPlugins && !window.TetraPlugins.isEnabled("effect_studio"))) {
    card.classList.add("hidden");
    return;
  }
  try {
    const res = await api("/api/guest/ai/status");
    const ga = res.guest_ai || {};
    card.classList.toggle("hidden", !ga.enabled);
    const st = document.getElementById("guestAiStatus");
    if (st && ga.enabled) {
      const pLbl = ga.provider === "ollama_local" ? "Local On-Device AI" : ga.provider === "gemini_flash_lite" ? "Fast Cloud AI" : "Instant AI";
      st.textContent = `Powered by ${pLbl} · Up to ${ga.per_min || 3} vibes/min`;
    }
  } catch (_) {
    card.classList.add("hidden");
  }
}

document.getElementById("btnGuestAiGen")?.addEventListener("click", async () => {
  const inp = document.getElementById("guestAiPromptInput");
  const btn = document.getElementById("btnGuestAiGen");
  const st = document.getElementById("guestAiStatus");
  const promptTxt = (inp?.value || "").trim();
  if (!promptTxt) return toast("Describe a lighting mood first!");
  if (btn) { btn.disabled = true; btn.textContent = "Creating..."; }
  if (st) st.textContent = "Generating custom lighting vibe...";
  try {
    const res = await api("/api/guest/ai/generate", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ prompt: promptTxt, apply_global: true }),
    });
    await window.loadCustomEffectsCatalog();
    await loadConfig();
    if (st) st.textContent = `Live: "${res.effect?.name || "AI Vibe"}"`;
    toast(`Applied "${res.effect?.name || "AI Vibe"}"!`);
  } catch (err) {
    if (st) st.textContent = err.message;
    toast("AI Vibe failed: " + err.message);
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = "Generate"; }
  }
});

function bindSlider(id, valId, formatter, buildPatch, mirrorId = null, mirrorValId = null) {
  const el = document.getElementById(id);
  if (!el) return;
  const apply = (isLive) => {
    const formatted = formatter(el.value);
    const vEl = document.getElementById(valId);
    if (vEl) vEl.textContent = formatted;
    if (mirrorId) {
      const mEl = document.getElementById(mirrorId);
      if (mEl) mEl.value = el.value;
    }
    if (mirrorValId) {
      const mvEl = document.getElementById(mirrorValId);
      if (mvEl) mvEl.textContent = formatted;
    }
    scheduleSettingsPatch(buildPatch(el.value), isLive);
  };
  el.addEventListener("input", () => apply(true));
  el.addEventListener("change", () => apply(false));
}

let _masterBriTurningOn = false;
(() => {
  const el = document.getElementById("globalBriSlider");
  if (!el) return;
  const apply = (isLive) => {
    const val = Math.max(0, Math.min(255, Math.round(+el.value || 0)));
    _snapPowerFade("global", val > 0);
    const vEl = document.getElementById("globalBriPct");
    if (vEl) vEl.textContent = pct(val);
    const lights = getAllHomeLights().filter(_isGuestControllableLight);
    const wasMasterOff = lights.length > 0 && !activeShowId && !lights.some((l) => isLightEffectivelyOn(l));
    if (val === 0 && wasMasterOff) return;
    if (val > 0 && wasMasterOff && !_masterBriTurningOn) {
      _masterBriTurningOn = true;
      if (appConfig) appConfig.global_brightness = val;
      (async () => {
        try {
          await api("/api/settings", {
            method: "PATCH",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(isLive ? { global_brightness: val, live: true } : { global_brightness: val }),
          });
          await setMasterPower(true, { restoreLast: true });
        } catch (e) {
          toast("Save failed: " + e.message);
        } finally {
          _masterBriTurningOn = false;
        }
      })();
      return;
    }
    scheduleSettingsPatch({ global_brightness: val }, isLive);
  };
  el.addEventListener("input", () => apply(true));
  el.addEventListener("change", () => apply(false));
})();
bindSlider("lookaheadSlider", "lookaheadVal", (v) => v, (v) => ({ lookahead_ms: +v }));
bindSlider("bridgeTimeoutSlider", "bridgeTimeoutVal", (v) => v, (v) => ({ bridge_idle_timeout_sec: +v }));
bindSlider("avOffsetSlider", "avOffsetVal", (v) => v, (v) => ({ av_offset_ms: +v }));
bindSlider(
  "mediaAudioDelaySlider",
  "mediaAudioDelayVal",
  (v) => fmtSignedMs(v),
  (v) => {
    tvAudioDelayMs = Math.round(+v || 0);
    const npS = document.getElementById("npTvAvSlider");
    const npV = document.getElementById("npTvAvVal");
    if (npS && !npTvAvDragging) npS.value = Math.max(-1000, Math.min(1000, tvAudioDelayMs));
    if (npV) npV.textContent = fmtSignedMs(tvAudioDelayMs);
    return { media_audio_delay_ms: tvAudioDelayMs };
  }
);
bindSlider("volumeSlider", "volumeVal", (v) => v, (v) => {
  const clamped = Math.max(0, Math.min(100, Math.round(+v || 0)));
  if (appConfig) appConfig.volume = clamped;
  syncVolumeUi(clamped, { skipSettings: true });
  return { volume: clamped };
});
bindSlider("gammaSlider", "gammaVal", (v) => (+v).toFixed(1), (v) => ({ gamma: +v }));
function fmtBlackFloor(v) {
  const n = Math.max(0, Math.min(1, Number(v ?? 0.5)));
  if (Math.abs(n - 0.5) < 0.005) return "0.50 (Default)";
  if (n <= 0.005) return "0.00 (Always lit)";
  return n.toFixed(2) + " PWM";
}
bindSlider("blackFloorSlider", "blackFloorVal", (v) => fmtBlackFloor(v), (v) => ({ black_floor: +(+v).toFixed(2) }));
function fmtFadeMs(ms) {
  const n = Math.max(0, Math.round(+ms || 0));
  if (n === 0) return "0 ms (Instant)";
  if (n >= 1000) return +(n / 1000).toFixed(2) + " s";
  return n + " ms";
}
function fmtFadeShort(tr) {
  if (!tr || (tr.on_ms == null && tr.off_ms == null)) return "";
  const f = (v) => (v == null ? "—" : v === 0 ? "0ms" : v >= 1000 ? +(v / 1000).toFixed(1) + "s" : v + "ms");
  if (tr.on_ms != null && tr.off_ms != null && tr.on_ms === tr.off_ms) return `Fade ${f(tr.on_ms)}`;
  return `Fade ${f(tr.on_ms)}/${f(tr.off_ms)}`;
}
bindSlider("powerOnMsSlider", "powerOnMsVal", (v) => fmtFadeMs(v), (v) => ({ power_on_ms: Math.round(+v) }));
bindSlider("powerOffMsSlider", "powerOffMsVal", (v) => fmtFadeMs(v), (v) => ({ power_off_ms: Math.round(+v) }));
document.querySelectorAll("#sliderFadeModePills .pill[data-sfm]").forEach((pill) => {
  pill.addEventListener("click", () => {
    const mode = pill.dataset.sfm;
    if (mode !== "instant" && mode !== "slight" && mode !== "match") return;
    document.querySelectorAll("#sliderFadeModePills .pill[data-sfm]").forEach((p) => {
      p.classList.toggle("active", p === pill);
    });
    if (appConfig) {
      appConfig.slider_fade_mode = mode;
      appConfig.slider_match_power_fade = mode === "match";
    }
    if (mode === "instant" && typeof _cancelAllPowerFades === "function") {
      _cancelAllPowerFades();
      renderHomeGroups();
      renderHomeStrips();
      syncGlobalBriSliderDisplay();
    }
    scheduleSettingsPatch({ slider_fade_mode: mode, slider_match_power_fade: mode === "match" });
  });
});
window.applyGlobalFadePreset = function (onMs, offMs, hueLeadMs = null) {
  const sOn = document.getElementById("powerOnMsSlider");
  const sOff = document.getElementById("powerOffMsSlider");
  if (sOn) sOn.value = onMs;
  if (sOff) sOff.value = offMs;
  const vOn = document.getElementById("powerOnMsVal");
  const vOff = document.getElementById("powerOffMsVal");
  if (vOn) vOn.textContent = fmtFadeMs(onMs);
  if (vOff) vOff.textContent = fmtFadeMs(offMs);
  const patch = { power_on_ms: onMs, power_off_ms: offMs };
  if (hueLeadMs !== null && hueLeadMs !== undefined) {
    patch.hue_turn_on_lead_ms = hueLeadMs;
    const hSl = document.getElementById("hueTurnOnLeadSlider");
    const hVal = document.getElementById("hueTurnOnLeadVal");
    if (hSl) hSl.value = hueLeadMs;
    if (hVal) hVal.textContent = hueLeadMs > 0 ? `+${hueLeadMs} ms` : `${hueLeadMs} ms`;
  }
  scheduleSettingsPatch(patch, false);
};
bindSlider("wwBriSlider", "wwBriVal", (v) => v, (v) => ({ warm_white: { brightness: +v } }));
bindSlider("wwWarmthSlider", "wwWarmthVal", (v) => fmtKelvin(v), (v) => {
  const k = Math.max(KELVIN_MIN, Math.min(KELVIN_MAX, Math.round(+v)));
  return { warm_white: { kelvin: k, warmth: kelvinToWarmth(k) } };
});
window.applyHomeKelvinPreset = function (k) {
  const ck = Math.max(KELVIN_MIN, Math.min(KELVIN_MAX, Math.round(+k)));
  const sl = document.getElementById("wwWarmthSlider");
  const vl = document.getElementById("wwWarmthVal");
  if (sl) sl.value = ck;
  if (vl) vl.textContent = fmtKelvin(ck);
  scheduleSettingsPatch({ warm_white: { kelvin: ck, warmth: kelvinToWarmth(ck) } }, false);
};
bindSlider("smIntSlider", "smIntVal", (v) => v + "%", (v) => ({ shimmer: { intensity: +v / 100 } }));
bindSlider("smSpdSlider", "smSpdVal", (v) => (+v / 100).toFixed(2) + "x", (v) => ({ shimmer: { speed: +v / 100 } }));
bindSlider("smSpkSlider", "smSpkVal", (v) => v + "%", (v) => ({ shimmer: { sparkle_density: +v / 100 } }));
bindSlider("smShpSlider", "smShpVal", (v) => (+v / 10).toFixed(1), (v) => ({ shimmer: { sharpness: +v / 10 } }));
bindSlider("smSprSlider", "smSprVal", (v) => v + "%", (v) => ({ shimmer: { color_spread: +v / 100 } }));
bindSlider("smFlwSlider", "smFlwVal", (v) => v + "%", (v) => ({ shimmer: { wave_flow: +v / 100 } }));
bindSlider("smBstSlider", "smBstVal", (v) => v + "%", (v) => ({ shimmer: { strobe_burst: +v / 100 } }));
document.getElementById("smPaletteSelect")?.addEventListener("change", (e) => {
  const pal = e.target.value;
  document.getElementById("smCustomColorWrap")?.classList.toggle("hidden", pal !== "custom");
  scheduleSettingsPatch({ shimmer: { palette: pal } });
});
const _pushSmColor = (e, isLive) => {
  const hex = e.target.value.replace("#", "");
  const rgb = [
    parseInt(hex.slice(0, 2), 16),
    parseInt(hex.slice(2, 4), 16),
    parseInt(hex.slice(4, 6), 16),
  ];
  scheduleSettingsPatch({ shimmer: { base_color: rgb } }, isLive);
};
document.getElementById("smColorPicker")?.addEventListener("input", (e) => _pushSmColor(e, true));
document.getElementById("smColorPicker")?.addEventListener("change", (e) => _pushSmColor(e, false));
bindSlider("testSpeedSlider", "testSpeedVal", (v) => (+v / 100).toFixed(2) + "x", (v) => ({ test_speed: +v / 100 }));
bindSlider("ambientFpsSlider", "ambientFpsVal", (v) => v, (v) => ({ warm_white: { fps: +v } }), "settingsFpsSlider", "settingsFpsVal");
bindSlider("settingsFpsSlider", "settingsFpsVal", (v) => v, (v) => ({ warm_white: { fps: +v } }), "ambientFpsSlider", "ambientFpsVal");

document.getElementById("hdmiVoSelect").addEventListener("change", (e) => {
  scheduleSettingsPatch({ hdmi_video_output: e.target.value });
});

document.getElementById("hdmiBlackScreenToggle").addEventListener("change", (e) => {
  scheduleSettingsPatch({ hdmi_black_screen: e.target.checked });
});
document.getElementById("showStaticModeSelect")?.addEventListener("change", (e) => {
  scheduleSettingsPatch({ show_static_lights_mode: e.target.value }, false);
});
bindSlider("showStaticDimSlider", "showStaticDimVal", (v) => `${Math.round(+v)}%`, (v) => ({
  show_static_lights_dim_pct: Math.max(1, Math.min(100, Math.round(+v))),
}));
document.getElementById("showStaticExcludePrivateToggle")?.addEventListener("change", (e) => {
  scheduleSettingsPatch({ show_static_lights_exclude_private: e.target.checked }, false);
});
document.getElementById("showStaticApplySeqToggle")?.addEventListener("change", (e) => {
  scheduleSettingsPatch({ show_static_lights_apply_sequencer: e.target.checked }, false);
});
document.getElementById("showStaticApplyBridgeToggle")?.addEventListener("change", (e) => {
  scheduleSettingsPatch({ show_static_lights_apply_bridge: e.target.checked }, false);
});
window.resetPlaybackStaticOverrides = async function () {
  try {
    await api("/api/playback/static-lights/reset", { method: "POST" });
    if (window.TetraPlugins?.loadAllStates) await window.TetraPlugins.loadAllStates();
    pollStatus();
    toast("Temporary static light changes reset to playback rule");
  } catch (e) {
    toast("Reset failed: " + e.message);
  }
};

document.getElementById("nodeFrameInterpToggle")?.addEventListener("change", (e) => {
  scheduleSettingsPatch({ node_frame_interp: e.target.checked });
});

document.getElementById("enableDitheringToggle")?.addEventListener("change", (e) => {
  scheduleSettingsPatch({ enable_dithering: e.target.checked });
});

document.getElementById("enableWhiteDitheringToggle")?.addEventListener("change", (e) => {
  scheduleSettingsPatch({ enable_white_dithering: e.target.checked });
});

const _pushSolidColor = (e, isLive) => {
  const hex = e.target.value.replace("#", "");
  const rgb = [
    parseInt(hex.slice(0, 2), 16),
    parseInt(hex.slice(2, 4), 16),
    parseInt(hex.slice(4, 6), 16),
  ];
  scheduleSettingsPatch({ solid_color: rgb }, isLive);
};
document.getElementById("solidColorPicker")?.addEventListener("input", (e) => _pushSolidColor(e, true));
document.getElementById("solidColorPicker")?.addEventListener("change", (e) => _pushSolidColor(e, false));

// ---- Advanced Color Picker & Gradient/Palette Studio Integration ----
let homeSolidPicker = null;
let homeColorFxEditor = null;
let effSolidPicker = null;
let effColorFxEditor = null;

if (window.TetraColor) {
  window.TetraColor.setPersistenceCallbacks({
    getServerColors: () => (appConfig && Array.isArray(appConfig.custom_colors) ? appConfig.custom_colors : []),
    getServerPalettes: () => (appConfig && Array.isArray(appConfig.custom_palettes) ? appConfig.custom_palettes : []),
    canSyncServer: () => authRole !== "guest",
    onSaveColors: (cols) => {
      if (appConfig) appConfig.custom_colors = cols;
      scheduleSettingsPatch({ custom_colors: cols }, false);
    },
    onSavePalettes: (pals) => {
      if (appConfig) appConfig.custom_palettes = pals;
      scheduleSettingsPatch({ custom_palettes: pals }, false);
      if (effColorFxEditor && !effColorFxEditor.isBusy?.()) effColorFxEditor.refreshSaved();
      if (homeColorFxEditor && !homeColorFxEditor.isBusy?.()) homeColorFxEditor.refreshSaved();
      if (typeof refreshStaticHueCardColors === "function") refreshStaticHueCardColors();
    },
  });
  ["smColorPicker", "effSmColorPicker", "sceneColorPicker", "studioEffColor"].forEach((id) => {
    window.TetraColor.enhanceColorInput(document.getElementById(id));
  });
}

function ensureHomeSolidPicker() {
  if (!window.TetraColor) return;
  const mount = document.getElementById("homeSolidColorPickerMount");
  if (!mount) return;
  const rgb = (appConfig && appConfig.solid_color) || [255, 190, 100];
  if (!homeSolidPicker) {
    homeSolidPicker = window.TetraColor.mountColorPicker(mount, {
      rgb,
      compact: false,
      showHarmonies: true,
      showPalettes: true,
      onChange(nextRgb, isFinal) {
        const inp = document.getElementById("solidColorPicker");
        if (inp) inp.value = window.TetraColor.rgbToHex(nextRgb);
        if (appConfig) appConfig.solid_color = [...nextRgb];
        scheduleSettingsPatch({ solid_color: nextRgb }, !isFinal);
      },
      onUseAsGradient(stops, paletteId) {
        const rawPid = paletteId || "custom";
        const linked = rawPid !== "custom" && (!window.TetraColor.isServerSyncedSource || window.TetraColor.isServerSyncedSource(rawPid));
        const pid = linked ? rawPid : "custom";
        const nextCfx = {
          ...window.TetraColor.normalizeColorFx(appConfig?.color_fx),
          source_kind: "gradient",
          palette_id: pid,
          stops: linked ? [] : stops,
          colors: [],
          layers: window.TetraPattern
            ? [window.TetraPattern.defaultLayer(0, { source_kind: "gradient", palette_id: pid, linked, stops: linked ? [] : stops })]
            : [],
        };
        if (appConfig) {
          appConfig.idle_mode = "pattern";
          appConfig.color_fx = nextCfx;
        }
        updateIdleModeUi("pattern");
        scheduleSettingsPatch({ idle_mode: "pattern", color_fx: nextCfx }, false);
      },
    });
  } else {
    homeSolidPicker.setRgb(rgb);
    homeSolidPicker.refreshSaved();
  }
}

function ensureHomeColorFxEditor(mode) {
  if (!window.TetraColor) return;
  const mount = document.getElementById("homeColorFxMount");
  if (!mount) return;
  if (!homeColorFxEditor) {
    homeColorFxEditor = window.TetraColor.mountGradientEditor(mount, {
      mode,
      config: appConfig?.color_fx,
      onChange(nextCfg, isFinal) {
        const curMode = appConfig?.idle_mode;
        const patch = { color_fx: nextCfg };
        if (curMode === "gradient" || curMode === "palette") {
          if (appConfig) appConfig.idle_mode = "pattern";
          patch.idle_mode = "pattern";
        }
        if (appConfig) appConfig.color_fx = nextCfg;
        scheduleSettingsPatch(patch, !isFinal);
      },
    });
  } else {
    homeColorFxEditor.setState(mode, appConfig?.color_fx);
    homeColorFxEditor.refreshSaved();
  }
}

document.querySelectorAll("#idleModePills .pill").forEach((pill) => {
  pill.addEventListener("click", () => {
    const mode = pill.dataset.mode;
    if (appConfig) appConfig.idle_mode = mode;
    updateIdleModeUi(mode);
    syncMasterPowerToggle(true);
    scheduleSettingsPatch({ idle_mode: mode });
  });
});

function isLightEffectivelyOn(l) {
  if (!l || !l.power) return false;
  let effMode = (appConfig && appConfig.idle_mode) || "warm_white_shimmer";
  if (l.effect && l.effect.mode && l.effect.mode !== "global") {
    effMode = l.effect.mode;
  } else {
    const grpOv = findGroupOverrideForLight(l.id);
    if (grpOv && grpOv.effect && grpOv.effect.mode && grpOv.effect.mode !== "global") {
      effMode = grpOv.effect.mode;
    }
  }
  return effMode !== "off";
}

function resolveMasterRestoreMap() {
  const mem = appConfig && appConfig.master_power_memory;
  if (!mem || typeof mem !== "object") return null;
  const lights = getAllHomeLights().filter(_isGuestControllableLight);
  if (lights.some((l) => !!mem[l.id])) return mem;
  return null;
}

function syncMasterPowerToggle(force = false) {
  const el = document.getElementById("masterPowerToggle");
  const wrap = document.getElementById("masterPowerSwitchWrap");
  if (!el) return;
  if (!force && performance.now() < _masterAnimUntil) return;
  const lights = getAllHomeLights().filter(_isGuestControllableLight);
  const anyOn = !!activeShowId || lights.some((l) => isLightEffectivelyOn(l));
  if (el.checked !== anyOn) el.checked = anyOn;
  syncGlobalBriSliderDisplay();
  if (wrap) {
    if (anyOn) {
      wrap.title = "Master Power: ON — click to turn all visible lights OFF (remembers current lights)";
    } else if (resolveMasterRestoreMap()) {
      wrap.title = "Master Power: OFF — click to restore your last active lights";
    } else {
      wrap.title = "Master Power: OFF — click to turn all visible lights ON";
    }
  }
}

function _cssEsc(val) {
  const s = String(val ?? "");
  return typeof CSS !== "undefined" && typeof CSS.escape === "function"
    ? CSS.escape(s)
    : s.replace(/["\\]/g, "\\$&");
}

function _briPctStr(val) {
  const n = Math.max(0, Math.min(255, Number(val) || 0));
  return `${((n / 255) * 100).toFixed(1)}%`;
}

function _setRangeFill(rng, val) {
  if (!rng) return;
  rng.style.setProperty("--bri-pct", _briPctStr(val));
}

function _setTileSliderVisual(tile, shownBri, explicitLbl = null) {
  if (!tile) return;
  const rng = tile.querySelector('.strip-tile-bri input[type="range"]');
  if (rng) {
    if (!isSliderBusy(rng)) {
      if (+rng.value !== shownBri) rng.value = shownBri;
      _setRangeFill(rng, shownBri);
      const lbl = explicitLbl || tile.querySelector(".strip-tile-bri strong");
      if (lbl) lbl.textContent = pct(shownBri);
    } else {
      _setRangeFill(rng, rng.value);
    }
  }
}

function _syncLightBriVisuals(lightId, shownBri) {
  const sel = `.strip-tile[data-light-id="${_cssEsc(lightId)}"]`;
  document.querySelectorAll(sel).forEach((tile) => {
    const rng = tile.querySelector('.strip-tile-bri input[type="range"]');
    if (rng) {
      if (!isSliderBusy(rng) && +rng.value !== shownBri) rng.value = shownBri;
      _setRangeFill(rng, shownBri);
    }
    const lbl = tile.querySelector(".strip-tile-bri strong");
    if (lbl) lbl.textContent = pct(shownBri);
  });
}

function _syncGroupBriVisuals(groupId, shownBri) {
  const sel = `.group-tile[data-group-id="${_cssEsc(groupId)}"]`;
  document.querySelectorAll(sel).forEach((tile) => {
    const rng = tile.querySelector('.strip-tile-bri input[type="range"]');
    if (rng) {
      if (!isSliderBusy(rng) && +rng.value !== shownBri) rng.value = shownBri;
      _setRangeFill(rng, shownBri);
    }
    const lbl = tile.querySelector(".strip-tile-bri strong") || document.getElementById(`gbri-${groupId}`);
    if (lbl) lbl.textContent = pct(shownBri);
  });
}

// ---------------- Realtime Toggle Fade Estimator (Sliders + Card Glow) ----------------
const _powerFadeTracks = new Map(); // key -> { fromFrac, toFrac, targetOn, savedBri, startTs, durMs }
const _lastPowerState = new Map();  // key -> boolean (seeded on first sight so initial load never fades)
let _powerFadeRaf = 0;

function _resolveGlobalFadeMs(turningOn) {
  const raw = turningOn ? (appConfig?.power_on_ms ?? 650) : (appConfig?.power_off_ms ?? 800);
  return Math.max(0, Number(raw) || 0);
}

function _resolveLightFadeMs(l, turningOn) {
  if (l && l.pluginId === "kasa" && l.supportsDimming === false) return 0;
  const field = turningOn ? "on_ms" : "off_ms";
  if (l?.transition && l.transition[field] != null) return Math.max(0, Number(l.transition[field]) || 0);
  const grp = l ? findGroupTransitionForLight(l.id) : null;
  if (grp?.transition && grp.transition[field] != null) return Math.max(0, Number(grp.transition[field]) || 0);
  return _resolveGlobalFadeMs(turningOn);
}

function _resolveGroupFadeMs(g, turningOn, byId = null) {
  const field = turningOn ? "on_ms" : "off_ms";
  if (g?.transition && g.transition[field] != null) return Math.max(0, Number(g.transition[field]) || 0);
  const map = byId || buildGroupTreeMeta((appConfig && appConfig.groups) || []).byId;
  const inh = g ? findInheritedGroupTransition(g, map) : null;
  if (inh?.transition && inh.transition[field] != null) return Math.max(0, Number(inh.transition[field]) || 0);
  return _resolveGlobalFadeMs(turningOn);
}

const _SLIGHT_SLIDER_FADE_MS = 180;
function _getSliderFadeMode() {
  const m = appConfig?.slider_fade_mode;
  if (m === "instant" || m === "slight" || m === "match") return m;
  return appConfig?.slider_match_power_fade ? "match" : "instant";
}

function _evalPowerFadeFrac(tr, now) {
  if (!tr || tr.durMs <= 0) return tr ? tr.toFrac : 0;
  const raw = Math.max(0, Math.min(1, (now - tr.startTs) / tr.durMs));
  const t = tr.ease ? 1 - Math.pow(1 - raw, 3) : raw;
  return tr.fromFrac + (tr.toFrac - tr.fromFrac) * t;
}

function _clearTileFadeStyles(tile) {
  if (!tile) return;
  tile.classList.remove("is-fading");
  tile.style.removeProperty("--fade-dur-ms");
  if (tile.style.opacity !== "") tile.style.opacity = "";
  tile._fadeStartTs = 0;
  const bgEl = tile._bgEl && tile._bgEl.isConnected ? tile._bgEl : tile.querySelector(":scope > .hue-card-bg");
  if (bgEl && bgEl.style.opacity !== "") bgEl.style.opacity = "";
}

function _cancelPowerFade(key, { clearDom = true } = {}) {
  const had = _powerFadeTracks.delete(key);
  if (!clearDom || key === "global") return had;
  if (key.startsWith("group:")) {
    const gid = key.slice(6);
    const tile = document.querySelector(`.group-tile[data-group-id="${_cssEsc(gid)}"]`);
    if (tile) _clearTileFadeStyles(tile);
  } else {
    document.querySelectorAll(`.strip-tile[data-light-id="${_cssEsc(key)}"]`).forEach(_clearTileFadeStyles);
  }
  return had;
}

function _cancelAllPowerFades() {
  if (_powerFadeRaf) {
    cancelAnimationFrame(_powerFadeRaf);
    _powerFadeRaf = 0;
  }
  const keys = Array.from(_powerFadeTracks.keys());
  _powerFadeTracks.clear();
  for (const k of keys) {
    if (k === "global") continue;
    if (k.startsWith("group:")) {
      const gid = k.slice(6);
      const tile = document.querySelector(`.group-tile[data-group-id="${_cssEsc(gid)}"]`);
      if (tile) _clearTileFadeStyles(tile);
    } else {
      document.querySelectorAll(`.strip-tile[data-light-id="${_cssEsc(k)}"]`).forEach(_clearTileFadeStyles);
    }
  }
}

function _snapPowerFade(key, isOn) {
  _lastPowerState.set(key, !!isOn);
  _cancelPowerFade(key);
}

function _cancelFadeForSliderEl(el) {
  if (!el || !_powerFadeTracks.size) return;
  if (el.id === "globalBriSlider") {
    _cancelPowerFade("global", { clearDom: false });
    return;
  }
  const card = el.closest && el.closest(".hue-card");
  if (!card) return;
  if (card.dataset.lightId) _cancelPowerFade(card.dataset.lightId);
  else if (card.dataset.groupId) _cancelPowerFade(`group:${card.dataset.groupId}`);
}

function _getActivePowerFade(key, now = performance.now()) {
  const tr = _powerFadeTracks.get(key);
  if (!tr) return null;
  const remMs = tr.startTs + tr.durMs - now;
  if (remMs <= 0) {
    _powerFadeTracks.delete(key);
    return null;
  }
  const frac = _evalPowerFadeFrac(tr, now);
  return {
    frac,
    shownBri: Math.round(tr.savedBri * frac),
    remMs,
    durMs: tr.durMs,
    startTs: tr.startTs,
    targetOn: tr.targetOn,
    savedBri: tr.savedBri,
  };
}

function _trackPowerFade(key, nextOn, savedBri, baseDurMs, { now = performance.now(), instant = false } = {}) {
  const on = !!nextOn;
  const sb = Math.max(0, Math.min(255, Number(savedBri ?? 255) || 0));
  const existing = _powerFadeTracks.get(key);
  const fadeMode = _getSliderFadeMode();
  if (instant || fadeMode === "instant" || (typeof _prefersReducedMotion === "function" && _prefersReducedMotion())) {
    _lastPowerState.set(key, on);
    if (existing) _powerFadeTracks.delete(key);
    return null;
  }
  const effBaseMs = fadeMode === "slight" ? _SLIGHT_SLIDER_FADE_MS : (Number(baseDurMs) || 0);
  const useEase = fadeMode === "slight";
  if (!_lastPowerState.has(key)) {
    _lastPowerState.set(key, on);
    return null;
  }
  if (existing) {
    const curFrac = _evalPowerFadeFrac(existing, now);
    if (existing.targetOn === on) {
      existing.savedBri = sb;
      const remMs = existing.startTs + existing.durMs - now;
      if (remMs <= 0) {
        _powerFadeTracks.delete(key);
        _lastPowerState.set(key, on);
        return null;
      }
      return { frac: curFrac, shownBri: Math.round(sb * curFrac), remMs, durMs: existing.durMs, startTs: existing.startTs, targetOn: on, savedBri: sb };
    }
    const toFrac = on ? 1 : 0;
    const durMs = Math.max(0, Math.round(effBaseMs * Math.abs(toFrac - curFrac)));
    _lastPowerState.set(key, on);
    if (durMs <= 16 || sb <= 0) {
      _powerFadeTracks.delete(key);
      return null;
    }
    const tr = { fromFrac: curFrac, toFrac, targetOn: on, savedBri: sb, startTs: now, durMs, ease: useEase };
    _powerFadeTracks.set(key, tr);
    _ensurePowerFadeLoop();
    return { frac: curFrac, shownBri: Math.round(sb * curFrac), remMs: durMs, durMs, startTs: now, targetOn: on, savedBri: sb };
  }
  const prevOn = _lastPowerState.get(key);
  _lastPowerState.set(key, on);
  if (prevOn === on) return null;
  const durMs = Math.max(0, Math.round(effBaseMs));
  if (durMs <= 16 || sb <= 0) return null;
  const fromFrac = prevOn ? 1 : 0;
  const toFrac = on ? 1 : 0;
  const tr = { fromFrac, toFrac, targetOn: on, savedBri: sb, startTs: now, durMs, ease: useEase };
  _powerFadeTracks.set(key, tr);
  _ensurePowerFadeLoop();
  return { frac: fromFrac, shownBri: Math.round(sb * fromFrac), remMs: durMs, durMs, startTs: now, targetOn: on, savedBri: sb };
}

function _paintTileFadeState(tile, fade, on, savedBri, explicitLbl = null) {
  if (!tile) return;
  if (fade) {
    if (tile._fadeStartTs !== fade.startTs || !tile.classList.contains("is-fading")) {
      tile._fadeStartTs = fade.startTs;
      tile.style.setProperty("--fade-dur-ms", `${Math.max(16, Math.round(fade.remMs))}ms`);
      tile.classList.add("is-fading");
    }
    if (!tile.classList.contains("is-offline") && !tile.classList.contains("is-guest-locked") && !tile.classList.contains("is-disabled-light")) {
      tile.style.opacity = (0.72 + 0.28 * fade.frac).toFixed(3);
      let bgEl = tile._bgEl;
      if (!bgEl || !bgEl.isConnected) {
        bgEl = tile.querySelector(":scope > .hue-card-bg");
        tile._bgEl = bgEl;
      }
      if (bgEl) bgEl.style.opacity = fade.frac.toFixed(3);
    }
    _setTileSliderVisual(tile, fade.shownBri, explicitLbl);
  } else {
    if (tile.classList.contains("is-fading") || tile.style.opacity !== "") {
      _clearTileFadeStyles(tile);
    }
    _setTileSliderVisual(tile, on ? savedBri : 0, explicitLbl);
  }
}

function _ensurePowerFadeLoop() {
  if (!_powerFadeRaf && _powerFadeTracks.size > 0) {
    _powerFadeRaf = requestAnimationFrame(_stepPowerFades);
  }
}

function _stepPowerFades(now) {
  _powerFadeRaf = 0;
  if (!_powerFadeTracks.size) return;
  const canPaintHome = _activeMainTab === "home" && document.visibilityState === "visible";
  const lightTiles = new Map();
  const groupTiles = new Map();
  if (canPaintHome) {
    const activeGrid = _isStripsViewActive()
      ? document.getElementById("homeStripsGrid")
      : document.getElementById("homeGroupsGrid");
    if (activeGrid) {
      for (const el of activeGrid.querySelectorAll(".hue-card")) {
        if (typeof _isInCollapsedGroupBranch === "function" && _isInCollapsedGroupBranch(el)) continue;
        const gid = el.dataset.groupId;
        if (gid && _powerFadeTracks.has(`group:${gid}`)) {
          groupTiles.set(gid, el);
          continue;
        }
        const lid = el.dataset.lightId;
        if (lid && _powerFadeTracks.has(lid)) {
          let arr = lightTiles.get(lid);
          if (!arr) {
            arr = [];
            lightTiles.set(lid, arr);
          }
          arr.push(el);
        }
      }
    }
  }

  const finishedKeys = [];
  for (const [key, tr] of _powerFadeTracks.entries()) {
    const remMs = tr.startTs + tr.durMs - now;
    const done = remMs <= 0;
    const frac = done ? tr.toFrac : _evalPowerFadeFrac(tr, now);
    const shownBri = done ? (tr.targetOn ? tr.savedBri : 0) : Math.round(tr.savedBri * frac);
    if (key === "global") {
      setSliderIfIdle(
        document.getElementById("globalBriSlider"),
        shownBri,
        document.getElementById("globalBriPct"),
        pct(shownBri)
      );
      if (done) finishedKeys.push(key);
      continue;
    }
    if (key.startsWith("group:")) {
      const gid = key.slice(6);
      const tile = groupTiles.get(gid);
      if (done) {
        finishedKeys.push(key);
        if (tile) {
          _clearTileFadeStyles(tile);
          _setTileSliderVisual(tile, shownBri, document.getElementById(`gbri-${gid}`));
        } else {
          const hiddenTile = document.querySelector(`.group-tile[data-group-id="${_cssEsc(gid)}"]`);
          if (hiddenTile) _clearTileFadeStyles(hiddenTile);
        }
      } else if (tile) {
        _paintTileFadeState(
          tile,
          { frac, shownBri, remMs, durMs: tr.durMs, startTs: tr.startTs, targetOn: tr.targetOn, savedBri: tr.savedBri },
          tr.targetOn,
          tr.savedBri,
          document.getElementById(`gbri-${gid}`)
        );
      }
      continue;
    }
    const tiles = lightTiles.get(key);
    if (done) {
      finishedKeys.push(key);
      if (tiles && tiles.length) {
        for (const t of tiles) {
          _clearTileFadeStyles(t);
          _setTileSliderVisual(t, shownBri);
        }
      } else {
        document.querySelectorAll(`.strip-tile[data-light-id="${_cssEsc(key)}"]`).forEach(_clearTileFadeStyles);
      }
    } else if (tiles && tiles.length) {
      const fade = { frac, shownBri, remMs, durMs: tr.durMs, startTs: tr.startTs, targetOn: tr.targetOn, savedBri: tr.savedBri };
      for (const t of tiles) {
        _paintTileFadeState(t, fade, tr.targetOn, tr.savedBri);
      }
    }
  }
  for (const k of finishedKeys) _powerFadeTracks.delete(k);
  if (_powerFadeTracks.size > 0) _ensurePowerFadeLoop();
}

function animateVisibleSwitchesInPlace(targetPower, powerMap = null) {
  const desired = !!targetPower;
  const isGuest = authRole === "guest";
  const now = performance.now();
  const allLights = getAllHomeLights();
  const lightById = new Map(allLights.map((l) => [l.id, l]));
  const fadeByLight = new Map();
  for (const l of allLights) {
    if (l.disabled || (isGuest && l.isPrivate)) continue;
    const on = powerMap ? !!powerMap[l.id] : desired;
    const saved = l.brightness ?? 255;
    fadeByLight.set(l.id, _trackPowerFade(l.id, on, saved, _resolveLightFadeMs(l, on), { now }));
  }
  document.querySelectorAll('.strip-tile[data-light-id]').forEach((tile) => {
    const lid = tile.dataset.lightId || "";
    const lObj = lightById.get(lid);
    if (lObj?.disabled || (isGuest && lObj?.isPrivate)) return;
    const on = powerMap ? !!powerMap[lid] : desired;
    const cb = tile.querySelector('.power-switch input[type="checkbox"]');
    if (cb && cb.checked !== on) cb.checked = on;
    tile.classList.toggle("is-on", on);
    tile.classList.toggle("is-off", !on);
    const saved = lObj?.brightness ?? 255;
    _paintTileFadeState(tile, fadeByLight.get(lid) || null, on, saved);
  });
  const groups = (appConfig && appConfig.groups) || [];
  const { byId: groupsById } = buildGroupTreeMeta(groups);
  const fadeByGroup = new Map();
  for (const g of groups) {
    if (isGuest && _isGroupPrivateEffective(g, groupsById, lightById)) continue;
    const members = g.members || [];
    let on = desired;
    if (powerMap) {
      on = members.length ? members.some((m) => !!powerMap[m] && !lightById.get(m)?.disabled) : !!powerMap[`group:${g.id}`];
    } else if (desired && members.length && !members.some((m) => _isGuestControllableLight(lightById.get(m)))) {
      on = false;
    }
    const saved = g.brightness ?? 255;
    fadeByGroup.set(g.id, _trackPowerFade(`group:${g.id}`, on, saved, _resolveGroupFadeMs(g, on, groupsById), { now }));
  }
  const groupsGrid = document.getElementById("homeGroupsGrid");
  if (groupsGrid) {
    groupsGrid.querySelectorAll('.group-tile[data-group-id]').forEach((tile) => {
      const gid = tile.dataset.groupId || "";
      const g = groupsById.get(gid);
      if (isGuest && g && _isGroupPrivateEffective(g, groupsById, lightById)) return;
      const members = (g && g.members) || [];
      let on = desired;
      if (powerMap) {
        on = members.length ? members.some((m) => !!powerMap[m] && !lightById.get(m)?.disabled) : !!powerMap[`group:${gid}`];
      } else if (desired && members.length && !members.some((m) => _isGuestControllableLight(lightById.get(m)))) {
        on = false;
      }
      const cb = tile.querySelector('.power-switch input[type="checkbox"]');
      if (cb && cb.checked !== on) cb.checked = on;
      tile.classList.toggle("is-on", on);
      tile.classList.toggle("is-off", !on);
      _paintTileFadeState(tile, fadeByGroup.get(gid) || null, on, g?.brightness ?? 255, document.getElementById(`gbri-${gid}`));
    });
  }
  if (typeof refreshStaticHueCardColors === "function") refreshStaticHueCardColors();
  const gbSaved = appConfig?.global_brightness ?? 255;
  const gbFade = _trackPowerFade("global", desired, gbSaved, _resolveGlobalFadeMs(desired), { now });
  const gbShown = gbFade ? gbFade.shownBri : (desired ? gbSaved : 0);
  setSliderIfIdle(
    document.getElementById("globalBriSlider"),
    gbShown,
    document.getElementById("globalBriPct"),
    pct(gbShown)
  );
  const nodesEl = document.getElementById("nodesList");
  if (nodesEl && !powerMap) {
    nodesEl.querySelectorAll('.node-card .power-switch input[type="checkbox"]').forEach((cb) => {
      if (cb.disabled) return;
      if (cb.checked !== desired) cb.checked = desired;
    });
  }
}

function applyOptimisticMasterPowerCaches(targetPower, powerMap = null) {
  const desired = !!targetPower;
  const isGuest = authRole === "guest";
  const allLights = getAllHomeLights();
  const lightById = new Map(allLights.map((l) => [l.id, l]));
  const { byId: groupsById } = buildGroupTreeMeta((appConfig && appConfig.groups) || []);
  if (!desired && appConfig) {
    // Optimistically snapshot currently visible ON states before turning OFF
    const lights = allLights.filter(_isGuestControllableLight);
    if (lights.some((l) => !!l.power)) {
      const mem = {};
      for (const l of lights) mem[l.id] = !!l.power;
      for (const g of appConfig.groups || []) {
        if (isGuest && _isGroupPrivateEffective(g, groupsById, lightById)) continue;
        mem[`group:${g.id}`] = !!g.power;
      }
      appConfig.master_power_memory = mem;
    }
  }
  if (desired && appConfig && appConfig.idle_mode === "off") {
    appConfig.idle_mode = "warm_white_shimmer";
  }
  for (const item of controllersCache) {
    const c = item.config;
    if (!c) continue;
    if (isGuest && c.private) continue;
    const activeStrips = (c.strips || []).filter((s) => s.enabled && s.count > 0);
    const hasAnyPriv = isGuest && activeStrips.some((s) => s.private || (s.zones || []).some((z) => z.private));
    const logicalCount = activeStrips.reduce((acc, s) => acc + ((s.zones && s.zones.length) ? s.zones.length : 1), 0);
    if (powerMap) {
      let ctrlAny = false;
      (c.strips || []).forEach((s, si) => {
        if (!s.enabled || s.count <= 0) return;
        const sIdx = s.strip_idx != null ? s.strip_idx : si;
        if (s.disabled) {
          s.power = false;
          for (const z of s.zones || []) z.power = false;
          return;
        }
        if (isGuest && s.private) {
          if (s.power) ctrlAny = true;
          return;
        }
        if (s.zones && s.zones.length) {
          let stripAny = false;
          s.zones.forEach((z, zi) => {
            if (z.disabled) {
              z.power = false;
              return;
            }
            if (isGuest && z.private) {
              if (z.power) stripAny = true;
              return;
            }
            const zIdx = z.zone_idx != null ? z.zone_idx : zi;
            z.power = !!powerMap[`zone:${c.id}:${sIdx}:${zIdx}`];
            if (z.power) stripAny = true;
          });
          s.power = stripAny;
          if (stripAny) ctrlAny = true;
        } else {
          s.power = !!powerMap[`strip:${c.id}:${sIdx}`];
          if (s.power) ctrlAny = true;
        }
      });
      c.enabled = ctrlAny;
    } else if (desired) {
      let ctrlAny = false;
      for (const s of activeStrips) {
        if (s.disabled) {
          s.power = false;
          for (const z of s.zones || []) z.power = false;
          continue;
        }
        if (isGuest && s.private) {
          if (s.power) ctrlAny = true;
          continue;
        }
        if (s.zones && s.zones.length) {
          let stripAny = false;
          for (const z of s.zones) {
            if (z.disabled) {
              z.power = false;
              continue;
            }
            if (isGuest && z.private) {
              if (z.power) stripAny = true;
              continue;
            }
            z.power = true;
            stripAny = true;
          }
          s.power = stripAny;
          if (stripAny) ctrlAny = true;
        } else {
          s.power = true;
          ctrlAny = true;
        }
      }
      if (ctrlAny || !activeStrips.length) c.enabled = true;
    } else if (logicalCount <= 1 && !hasAnyPriv) {
      c.enabled = false;
    } else {
      for (const s of activeStrips) {
        if (s.disabled) {
          s.power = false;
          for (const z of s.zones || []) z.power = false;
          continue;
        }
        if (isGuest && s.private) continue;
        if (s.zones && s.zones.length) {
          for (const z of s.zones) {
            if (z.disabled) {
              z.power = false;
              continue;
            }
            if (isGuest && z.private) continue;
            z.power = false;
          }
          if (isGuest) s.power = s.zones.some((z) => z.power && !z.disabled);
        } else {
          s.power = false;
        }
      }
    }
  }
  window.TetraPlugins?.setAllPowerLocal(desired, powerMap);
  if (appConfig && Array.isArray(appConfig.virtual_strips)) {
    for (const vs of appConfig.virtual_strips) {
      const lObj = lightById.get(`virtual:${vs.id}`);
      if (isGuest && lObj?.isPrivate) continue;
      if (vs.disabled) { vs.power = false; continue; }
      if (powerMap) vs.power = !!powerMap[`virtual:${vs.id}`];
      else if (!desired) vs.power = false;
    }
  }
  if (appConfig && Array.isArray(appConfig.groups)) {
    for (const g of appConfig.groups) {
      if (isGuest && _isGroupPrivateEffective(g, groupsById, lightById)) continue;
      const members = g.members || [];
      if (powerMap) {
        g.power = members.length ? members.some((m) => !!powerMap[m] && !lightById.get(m)?.disabled) : !!powerMap[`group:${g.id}`];
      } else if (desired && members.length && !members.some((m) => _isGuestControllableLight(lightById.get(m)))) {
        g.power = false;
      } else {
        g.power = desired;
      }
    }
  }
}

// Short optimistic power guards prevent staggered poll/WS refreshes from flipping switches back and forth
const _pendingPowerGuards = new Map(); // id -> { power: boolean, until: number }
function _setPendingPower(ids, power, ttlMs = 2500) {
  const until = performance.now() + ttlMs;
  const val = !!power;
  for (const id of ids || []) {
    if (id) _pendingPowerGuards.set(id, { power: val, until });
  }
}
function _setPendingPowerMap(powerMap, ttlMs = 2500) {
  const until = performance.now() + ttlMs;
  for (const [id, val] of Object.entries(powerMap || {})) {
    if (id) _pendingPowerGuards.set(id, { power: !!val, until });
  }
}
function _shrinkPendingPower(ids, ttlMs = 220) {
  const until = performance.now() + ttlMs;
  for (const id of ids || []) {
    const g = _pendingPowerGuards.get(id);
    if (g && g.until > until) g.until = until;
  }
}
function _clearPendingPower(ids) {
  for (const id of ids || []) _pendingPowerGuards.delete(id);
}
function _applyPendingPower(id, reported) {
  const g = _pendingPowerGuards.get(id);
  if (!g) return !!reported;
  if (performance.now() >= g.until) {
    _pendingPowerGuards.delete(id);
    return !!reported;
  }
  return g.power;
}

async function setMasterPower(targetPower, { restoreLast = false } = {}) {
  const desired = !!targetPower;
  const useRestore = desired && !!restoreLast;
  const powerMap = useRestore ? resolveMasterRestoreMap() : null;
  const masterEl = document.getElementById("masterPowerToggle");
  if (masterEl && masterEl.checked !== desired) masterEl.checked = desired;
  // Hold full DOM rebuilds briefly so every toggle plays the exact same smooth slide as a manual click
  _masterAnimUntil = performance.now() + 230;
  const allLights = getAllHomeLights();
  const isGuest = authRole === "guest";
  const lightById = new Map(allLights.map((l) => [l.id, l]));
  const { byId: groupsById } = buildGroupTreeMeta((appConfig && appConfig.groups) || []);
  const allLightIds = allLights.filter(_isGuestControllableLight).map((l) => l.id);
  const allGroupKeys = ((appConfig && appConfig.groups) || [])
    .filter((g) => !(isGuest && _isGroupPrivateEffective(g, groupsById, lightById)))
    .map((g) => `group:${g.id}`);
  const guardedIds = [...allLightIds, ...allGroupKeys];
  if (powerMap) {
    const fullMap = {};
    for (const lid of allLightIds) fullMap[lid] = !!powerMap[lid];
    for (const g of (appConfig && appConfig.groups) || []) {
      const mem = g.members || [];
      fullMap[`group:${g.id}`] = mem.length ? mem.some((m) => !!powerMap[m]) : !!powerMap[`group:${g.id}`];
    }
    _setPendingPowerMap(fullMap, 2800);
  } else {
    _setPendingPower(guardedIds, desired, 2800);
  }
  animateVisibleSwitchesInPlace(desired, powerMap);
  applyOptimisticMasterPowerCaches(desired, powerMap);
  if (desired && appConfig && appConfig.idle_mode === "off") {
    updateIdleModeUi("warm_white_shimmer");
  }
  if (!desired) {
    activeShowId = "";
    activeShowFseq = "";
    activeShowPaused = false;
    activeShowName = "";
    activeEngineMode = "idle";
    renderHomeShows();
    _syncShowStateUi();
  }
  activeSceneId = "";

  try {
    const res = await api("/api/lights/master-power", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ power: desired, restore_last: useRestore }),
    });
    if (res && res.config) {
      appConfig = res.config;
      syncControlsFromConfig();
    }
    const remainingMs = Math.max(0, _masterAnimUntil - performance.now());
    if (remainingMs > 0) await new Promise((r) => setTimeout(r, remainingMs));
    await Promise.all([loadControllers(), window.TetraPlugins?.loadAllStates()]);
    _shrinkPendingPower(guardedIds, 220);
    renderHomeScenes();
    syncMasterPowerToggle(true);
  } catch (e) {
    toast("Master toggle failed: " + e.message);
    _masterAnimUntil = 0;
    _clearPendingPower(guardedIds);
    await Promise.all([loadConfig(), loadControllers(), window.TetraPlugins?.loadAllStates()]);
    syncMasterPowerToggle(true);
  }
}

document.getElementById("masterPowerToggle")?.addEventListener("change", (e) => {
  setMasterPower(e.target.checked, { restoreLast: e.target.checked });
});

document.getElementById("btnAllStripsOn")?.addEventListener("click", () => setMasterPower(true, { restoreLast: false }));
document.getElementById("btnAllStripsOff")?.addEventListener("click", () => setMasterPower(false, { restoreLast: false }));

// ---------------- Live Status Polling (WebSocket Push + HTTP Fallback) ----------------
function applyStatusPayload(st) {
  if (!st) return;
  const badge = document.getElementById("statusBadge");
  const mpvBadge = document.getElementById("mpvBadge");
  const backendLabel = st.media_backend === "vlc" ? "VLC" : (st.media_backend || "mpv");
  if (mpvBadge) {
    mpvBadge.textContent = st.mpv_available
      ? `Media: ready (${backendLabel} · Audio + HDMI)`
      : "Media: not installed";
    mpvBadge.className = "badge " + (st.mpv_available ? "badge-ok" : "badge-warn");
  }

  const npCard = document.getElementById("nowPlayingCard");
  const seek = document.getElementById("seekBar");
  const btnPause = document.getElementById("btnPause");
  const prevShowId = activeShowId;
  const prevShowFseq = activeShowFseq;
  const prevShowPaused = activeShowPaused;
  const prevEngineMode = activeEngineMode;
  const prevShowName = activeShowName;
  const prevMediaFile = activeMediaFile;
  const prevMediaType = activeMediaType;
  const prevMediaLoop = activeMediaLoop;
  const prevMediaPaused = activeMediaPaused;
  if (st.volume !== undefined && !npVolDragging) {
    syncVolumeUi(st.volume);
  }
  const sp = st.static_playback || null;
  if (sp && sp.rev !== undefined) {
    if (window._lastStaticPlaybackRev !== undefined && window._lastStaticPlaybackRev !== sp.rev) {
      window.TetraPlugins?.loadAllStates?.();
    }
    window._lastStaticPlaybackRev = sp.rev;
  }
  const npStaticWrap = document.getElementById("npStaticWrap");
  const npStaticText = document.getElementById("npStaticText");
  const btnNpResetStatic = document.getElementById("btnNpResetStatic");
  if (npStaticWrap && npStaticText) {
    const showBar = !!(sp && sp.active && st.mode === "show");
    npStaticWrap.classList.toggle("hidden", !showBar);
    if (showBar) {
      const modeLbl =
        sp.mode === "dim"
          ? `Dimmed to ${sp.dim_pct || 15}% (restores on stop)`
          : sp.mode === "keep"
          ? "Kept on (per-light overrides may apply)"
          : "Turned off (restores on stop)";
      const ovCnt = Number(sp.overrides_count || 0);
      npStaticText.textContent =
        ovCnt > 0
          ? `Static lights: ${modeLbl} · ${ovCnt} temp override${ovCnt === 1 ? "" : "s"}`
          : `Static lights: ${modeLbl}`;
      if (btnNpResetStatic) btnNpResetStatic.classList.toggle("hidden", ovCnt <= 0);
    }
  }

  const npAvWrap = document.getElementById("npAvWrap");
  const npVolWrap = document.getElementById("npVolumeWrap");
  if (st.mode === "sequencer") {
    activeEngineMode = "sequencer";
    activeShowId = "";
    activeShowFseq = "";
    activeShowPaused = false;
    activeShowName = "";
    activeMediaFile = "";
    activeMediaType = "";
    activeMediaLoop = false;
    activeMediaPaused = false;
    npCard?.classList.add("hidden");
    badge.textContent = `Sequencer Live · ${st.fps} Hz`;
  } else if (st.mode === "show" && st.active_show) {
    activeEngineMode = "show";
    activeMediaFile = "";
    activeMediaType = "";
    activeMediaLoop = false;
    activeMediaPaused = false;
    badge.textContent = `${st.paused ? "Paused" : "Playing"} · ${st.active_show.name}`;
    npCard.classList.remove("hidden");
    if (npAvWrap) npAvWrap.classList.remove("hidden");
    if (npVolWrap) npVolWrap.classList.remove("hidden");
    activeShowId = st.active_show.id || "";
    activeShowFseq = st.active_show.fseq_file || "";
    activeShowPaused = !!st.paused;
    activeShowName = st.active_show.name || "";
    const srvAv = Math.round(Number(st.active_show.av_offset_ms) || 0);
    document.getElementById("npTitle").textContent = st.active_show.name;
    const mediaTag = st.active_show.media_file
      ? `${st.active_show.media_type.toUpperCase()}: ${st.active_show.media_file}`
      : "Lights only";
    document.getElementById("npSub").textContent = `${st.active_show.fseq_file} · ${st.fps} Hz · ${mediaTag}`;
    seek.max = Math.max(1, st.duration_sec);
    if (!isSliderBusy(seek)) seek.value = st.position_sec;
    document.getElementById("timeCur").textContent = fmtTime(st.position_sec);
    document.getElementById("timeDur").textContent = fmtTime(st.duration_sec);
    btnPause.textContent = st.paused ? "Resume" : "Pause";
    btnPause.dataset.paused = st.paused ? "1" : "0";
    const npAvSlider = document.getElementById("npAvSlider");
    if (npAvSlider && !npAvDragging && !isSliderBusy(npAvSlider)) {
      activeShowAvMs = srvAv;
      npAvSlider.value = Math.max(-1000, Math.min(1000, srvAv));
      document.getElementById("npAvVal").textContent = fmtSignedMs(srvAv);
    }
    const isVideoShow = !!(st.active_show.media_file && st.active_show.media_type === "video");
    const npTvWrap = document.getElementById("npTvAvWrap");
    if (npTvWrap) npTvWrap.classList.toggle("hidden", !isVideoShow);
    const npTvSlider = document.getElementById("npTvAvSlider");
    if (isVideoShow && npTvSlider && !npTvAvDragging && !isSliderBusy(npTvSlider)) {
      syncTvAudioDelayUi(st.media_audio_delay_ms ?? 0);
    }
  } else if (st.mode === "bridge" && st.bridge) {
    activeEngineMode = "bridge";
    activeShowId = "";
    activeShowFseq = "";
    activeShowPaused = false;
    activeShowName = "";
    activeMediaFile = "";
    activeMediaType = "";
    activeMediaLoop = false;
    activeMediaPaused = false;
    npCard.classList.add("hidden");
    const src = st.bridge.source_ip || "xLights";
    if (st.bridge.streaming) {
      badge.textContent = `Live xLights Bridge · ${src} · ${st.fps} Hz`;
    } else {
      const rem = Math.ceil(st.bridge.hold_remaining_sec || 0);
      badge.textContent = `xLights Bridge · Holding (${rem}s)`;
    }
  } else {
    activeEngineMode = "idle";
    activeShowId = "";
    activeShowFseq = "";
    activeShowPaused = false;
    activeShowName = "";
    const activeMedia = st.active_media && st.active_media.filename ? st.active_media : null;
    if (activeMedia) {
      activeMediaFile = activeMedia.filename;
      activeMediaType = activeMedia.media_type || "audio";
      activeMediaLoop = !!activeMedia.loop;
      activeMediaPaused = !!st.paused;
      npCard.classList.remove("hidden");
      if (npAvWrap) npAvWrap.classList.add("hidden");
      if (npVolWrap) npVolWrap.classList.remove("hidden");
      document.getElementById("npTitle").textContent = activeMediaFile;
      const isVideoMedia = activeMediaType === "video";
      document.getElementById("npSub").textContent =
        `${isVideoMedia ? "HDMI Video" : "Audio"}${activeMediaLoop ? " · Loop" : ""} · Room lights active`;
      const dur = Number(st.duration_sec) || 0;
      const pos = Number(st.position_sec) || 0;
      seek.max = Math.max(1, dur);
      if (!isSliderBusy(seek)) seek.value = Math.min(seek.max, Math.max(0, pos));
      document.getElementById("timeCur").textContent = fmtTime(pos);
      document.getElementById("timeDur").textContent = dur > 0 ? fmtTime(dur) : "--:--";
      btnPause.textContent = activeMediaPaused ? "Resume" : "Pause";
      btnPause.dataset.paused = activeMediaPaused ? "1" : "0";
      const npTvWrap = document.getElementById("npTvAvWrap");
      if (npTvWrap) npTvWrap.classList.toggle("hidden", !isVideoMedia);
      const npTvSlider = document.getElementById("npTvAvSlider");
      if (isVideoMedia && npTvSlider && !npTvAvDragging && !isSliderBusy(npTvSlider)) {
        syncTvAudioDelayUi(st.media_audio_delay_ms ?? 0);
      }
    } else {
      activeMediaFile = "";
      activeMediaType = "";
      activeMediaLoop = false;
      activeMediaPaused = false;
      npCard.classList.add("hidden");
    }
    if (st.active_scene_id !== undefined && st.active_scene_id !== activeSceneId) {
      activeSceneId = st.active_scene_id || "";
      renderHomeScenes();
    }
    const modeNames = {
      warm_white_shimmer: "White",
      shimmer: "Shimmer",
      pattern: "Pattern",
      gradient: "Pattern",
      palette: "Pattern",
      breathe: "Breathe",
      twinkle: "Twinkle",
      meteor: "Meteor",
      fire: "Fire",
      marquee: "Marquee",
      chase_strobe: "Chase + Strobe",
      fast_chase: "Fast Chase",
      sync_strobe: "Sync Strobe",
      solid: "Solid",
      rainbow: "Rainbow",
      off: "Off",
    };
    const ovSuffix = st.custom_effects_count > 0 ? ` · ${st.custom_effects_count} custom` : "";
    const mediaSuffix = activeMediaFile ? ` · ${activeMediaPaused ? "Media Paused" : "Playing Media"}` : "";
    badge.textContent = `${modeNames[st.idle_mode] || st.idle_mode}${ovSuffix}${mediaSuffix} · ${st.fps} Hz`;
  }
  if (audioOutState && typeof st.audio_calibration_active === "boolean" && audioOutState.calibration_active !== st.audio_calibration_active) {
    audioOutState.calibration_active = st.audio_calibration_active;
    renderAudioOutputCard({ skipSlider: true });
  }

  const statsEl = document.getElementById("statsInline");
  if (statsEl) {
    statsEl.textContent = `${(st.frames_sent || 0).toLocaleString()} frames · ${(st.packets_sent || 0).toLocaleString()} DDP pkts`;
  }
  if (typeof window.onSequencerStatusTick === "function") {
    window.onSequencerStatusTick(st);
  }
  if (
    activeShowId !== prevShowId ||
    activeShowFseq !== prevShowFseq ||
    activeShowPaused !== prevShowPaused ||
    activeEngineMode !== prevEngineMode ||
    activeShowName !== prevShowName
  ) {
    renderHomeShows();
  }
  if (
    activeMediaFile !== prevMediaFile ||
    activeMediaType !== prevMediaType ||
    activeMediaLoop !== prevMediaLoop ||
    activeMediaPaused !== prevMediaPaused ||
    activeShowId !== prevShowId
  ) {
    renderMediaList();
  }
  _syncShowStateUi();
  _syncBridgeBlockedUi(st.bridge);
  syncMasterPowerToggle();
}

async function pollStatus() {
  try {
    const st = await api("/api/status");
    applyStatusPayload(st);
  } catch {
    document.getElementById("statusBadge").textContent = "Offline";
  }
}

document.getElementById("btnStop").addEventListener("click", async () => {
  await stopQuickShow();
});

document.getElementById("btnPause").addEventListener("click", async (e) => {
  const paused = e.target.dataset.paused !== "1";
  if (activeShowId) {
    activeShowPaused = paused;
    renderHomeShows();
    _syncShowStateUi();
  } else if (activeMediaFile) {
    activeMediaPaused = paused;
    renderMediaList();
  }
  try {
    await api("/api/playback/pause", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ paused }),
    });
  } catch (err) {
    toast("Pause failed: " + err.message);
  }
  pollStatus();
});

document.getElementById("seekBar").addEventListener("change", async (e) => {
  await api("/api/playback/seek", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ seconds: +e.target.value }),
  });
});

function syncShowAvUi(showId, ms) {
  const clamped = Math.max(-2000, Math.min(2000, Math.round(Number(ms) || 0)));
  if (appConfig && appConfig.shows) {
    const found = appConfig.shows.find((s) => s.id === showId);
    if (found) found.av_offset_ms = clamped;
  }
  if (activeShowId === showId) {
    activeShowAvMs = clamped;
    const npSlider = document.getElementById("npAvSlider");
    const npVal = document.getElementById("npAvVal");
    if (npSlider) npSlider.value = Math.max(-1000, Math.min(1000, clamped));
    if (npVal) npVal.textContent = fmtSignedMs(clamped);
  }
  const listSlider = document.getElementById(`showAvSlider-${showId}`);
  const listVal = document.getElementById(`showAvVal-${showId}`);
  if (listSlider && !isSliderBusy(listSlider)) {
    listSlider.value = Math.max(-1000, Math.min(1000, clamped));
  }
  if (listVal) listVal.textContent = fmtSignedMs(clamped);
}

function pushShowAvOffset(showId, ms, immediate = false) {
  if (!showId) return;
  const clamped = Math.max(-2000, Math.min(2000, Math.round(Number(ms) || 0)));
  syncShowAvUi(showId, clamped);
  liveDispatch(
    `showAv:${showId}`,
    clamped,
    async (val) => {
      try {
        await api(`/api/shows/${encodeURIComponent(showId)}/av-offset`, {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ av_offset_ms: val }),
        });
      } catch (e) {
        toast("A/V delay save failed: " + e.message);
      }
    },
    { final: immediate, intervalMs: window.TetraWS && window.TetraWS.connected ? 25 : 60 }
  );
}

window.onShowListAvInput = function (showId, val, isFinal = false) {
  pushShowAvOffset(showId, +val, !!isFinal);
};

window.setActiveShowAv = function (ms) {
  if (!activeShowId) return;
  pushShowAvOffset(activeShowId, ms, true);
};

window.nudgeActiveShowAv = function (delta) {
  if (!activeShowId) return;
  pushShowAvOffset(activeShowId, activeShowAvMs + delta, true);
};

const npAvEl = document.getElementById("npAvSlider");
if (npAvEl) {
  npAvEl.addEventListener("pointerdown", () => { npAvDragging = true; });
  npAvEl.addEventListener("pointerup", () => { npAvDragging = false; });
  npAvEl.addEventListener("pointercancel", () => { npAvDragging = false; });
  npAvEl.addEventListener("input", (e) => {
    if (!activeShowId) return;
    pushShowAvOffset(activeShowId, +e.target.value, false);
  });
  npAvEl.addEventListener("change", (e) => {
    npAvDragging = false;
    if (!activeShowId) return;
    pushShowAvOffset(activeShowId, +e.target.value, true);
  });
}

function syncVolumeUi(vol, { skipSettings = false, skipNowPlaying = false } = {}) {
  const clamped = Math.max(0, Math.min(100, Math.round(Number(vol ?? 100))));
  playbackVolume = clamped;
  if (clamped > 0) _lastNonZeroVolume = clamped;
  const s1 = document.getElementById("volumeSlider");
  const v1 = document.getElementById("volumeVal");
  const s2 = document.getElementById("npVolumeSlider");
  const v2 = document.getElementById("npVolumeVal");
  const btnMute = document.getElementById("btnNpMute");
  if (!skipSettings && s1 && !isSliderBusy(s1)) s1.value = clamped;
  if (v1) v1.textContent = clamped;
  if (!skipNowPlaying && s2 && !npVolDragging && !isSliderBusy(s2)) s2.value = clamped;
  if (v2) v2.textContent = `${clamped}%`;
  if (btnMute) btnMute.textContent = clamped <= 0 ? "Unmute" : "Mute";
}

window.setPlaybackVolume = function (vol, isLive = false) {
  const clamped = Math.max(0, Math.min(100, Math.round(Number(vol ?? 100))));
  if (appConfig) appConfig.volume = clamped;
  syncVolumeUi(clamped);
  scheduleSettingsPatch({ volume: clamped }, isLive);
};

window.togglePlaybackMute = function () {
  const next = playbackVolume <= 0 ? Math.max(10, _lastNonZeroVolume || 100) : 0;
  setPlaybackVolume(next, false);
};

const npVolEl = document.getElementById("npVolumeSlider");
if (npVolEl) {
  npVolEl.addEventListener("pointerdown", () => { npVolDragging = true; });
  npVolEl.addEventListener("pointerup", () => { npVolDragging = false; });
  npVolEl.addEventListener("pointercancel", () => { npVolDragging = false; });
  npVolEl.addEventListener("input", (e) => {
    setPlaybackVolume(+e.target.value, true);
  });
  npVolEl.addEventListener("change", (e) => {
    npVolDragging = false;
    setPlaybackVolume(+e.target.value, false);
  });
}

function syncTvAudioDelayUi(ms) {
  const clamped = Math.max(-2000, Math.min(2000, Math.round(Number(ms) || 0)));
  tvAudioDelayMs = clamped;
  const s1 = document.getElementById("mediaAudioDelaySlider");
  const v1 = document.getElementById("mediaAudioDelayVal");
  const s2 = document.getElementById("npTvAvSlider");
  const v2 = document.getElementById("npTvAvVal");
  if (s1 && !isSliderBusy(s1)) s1.value = Math.max(-1000, Math.min(1000, clamped));
  if (v1) v1.textContent = fmtSignedMs(clamped);
  if (s2 && !isSliderBusy(s2)) s2.value = Math.max(-1000, Math.min(1000, clamped));
  if (v2) v2.textContent = fmtSignedMs(clamped);
}

window.setTvAudioDelay = function (ms, isLive = false) {
  const clamped = Math.max(-2000, Math.min(2000, Math.round(Number(ms) || 0)));
  syncTvAudioDelayUi(clamped);
  scheduleSettingsPatch({ media_audio_delay_ms: clamped }, isLive);
};

window.nudgeTvAudioDelay = function (delta) {
  setTvAudioDelay(tvAudioDelayMs + delta, false);
};

const npTvAvEl = document.getElementById("npTvAvSlider");
if (npTvAvEl) {
  npTvAvEl.addEventListener("pointerdown", () => { npTvAvDragging = true; });
  npTvAvEl.addEventListener("pointerup", () => { npTvAvDragging = false; });
  npTvAvEl.addEventListener("pointercancel", () => { npTvAvDragging = false; });
  npTvAvEl.addEventListener("input", (e) => {
    setTvAudioDelay(+e.target.value, true);
  });
  npTvAvEl.addEventListener("change", (e) => {
    npTvAvDragging = false;
    setTvAudioDelay(+e.target.value, false);
  });
}

// ---------------- HOME TAB: Clean Strip Tiles ----------------
let _loadControllersSeq = 0;
async function loadControllers() {
  const seq = ++_loadControllersSeq;
  const data = await api("/api/controllers");
  if (seq !== _loadControllersSeq) return;
  controllersCache = data.controllers || [];
  renderHomeGroups();
  renderHomeStrips();
  updateOverridesBar();
  renderNodesTree();
  renderSettingsRelayPanel();
}

function rgbToHex(rgb, fallback = "#ffbe64") {
  if (!Array.isArray(rgb) || rgb.length < 3) return fallback;
  return (
    "#" +
    rgb
      .slice(0, 3)
      .map((v) => Math.max(0, Math.min(255, Math.round(Number(v) || 0))).toString(16).padStart(2, "0"))
      .join("")
  );
}

function hexToRgb(hex) {
  const h = String(hex || "#ffbe64").replace("#", "");
  if (h.length !== 6) return [255, 190, 100];
  return [parseInt(h.slice(0, 2), 16), parseInt(h.slice(2, 4), 16), parseInt(h.slice(4, 6), 16)];
}

function hasCustomEffect(eff) {
  return !!(eff && eff.mode && eff.mode !== "global");
}

function describeEffect(eff) {
  if (!hasCustomEffect(eff)) return "Global";
  if (eff.mode === "custom_effect") {
    const hit = customEffectsCache.find((e) => e.id === eff.custom_effect_id);
    return hit ? hit.name : "Studio FX";
  }
  const base = EFFECT_MODE_LABELS[eff.mode] || eff.mode;
  if (eff.mode === "solid" && eff.solid_blink && eff.solid_blink.enabled) {
    return "Solid Blink";
  }
  if (eff.mode === "shimmer" && eff.shimmer && eff.shimmer.palette) {
    const pal = SHIMMER_PALETTE_LABELS[eff.shimmer.palette] || eff.shimmer.palette;
    return `${base} · ${pal}`;
  }
  if (window.TetraColor && window.TetraColor.isColorFxMode(eff.mode) && eff.color_fx) {
    const canon = window.TetraColor.canonicalColorFxMode(eff.mode);
    const layers = Array.isArray(eff.color_fx.layers) ? eff.color_fx.layers : [];
    if (canon === "pattern" && layers.length > 1) {
      return `Pattern · ${layers.length} layers`;
    }
    const ly0 = canon === "pattern" && layers.length === 1 ? layers[0] : null;
    const pid = ly0 ? ly0.palette_id : eff.color_fx.palette_id;
    const pname = window.TetraColor.getPaletteName(pid);
    const hasBlink = ly0 ? (ly0.anim === "blink" || !!(ly0.blink && ly0.blink.enabled)) : !!(eff.color_fx.blink && eff.color_fx.blink.enabled);
    return hasBlink ? `${base} · ${pname} · Blink` : `${base} · ${pname}`;
  }
  return base;
}

function effectDotStyle(eff) {
  if (!hasCustomEffect(eff)) return "background:var(--muted);";
  if (eff.mode === "custom_effect") {
    const hit = customEffectsCache.find((e) => e.id === eff.custom_effect_id);
    return `background:${hit?.accent_color || "#38e4ff"};`;
  }
  switch (eff.mode) {
    case "solid":
      return `background:${rgbToHex(eff.solid_color)};`;
    case "pattern": {
      if (window.TetraPattern && typeof window.TetraPattern.getPatternCardStops === "function") {
        const cols = window.TetraPattern.getPatternCardStops(eff.color_fx);
        if (Array.isArray(cols) && cols.length) {
          const cs = cols.map((c) => `rgb(${c[0]},${c[1]},${c[2]})`).join(",");
          return `background:linear-gradient(135deg,${cs});`;
        }
      }
      if (window.TetraColor) {
        const stops = window.TetraColor.resolveStopsForConfig(eff.color_fx);
        return `background:${window.TetraColor.stopsToCssGradient(stops, eff.color_fx?.blend || "smooth")};`;
      }
      return "background:linear-gradient(135deg,#ff3b1f,#ffd166);";
    }
    case "gradient":
    case "palette":
    case "breathe":
    case "twinkle":
    case "meteor":
    case "fire":
    case "marquee": {
      if (window.TetraColor) {
        if (eff.color_fx?.source_kind === "palette" && typeof window.TetraColor.resolveSourceForConfig === "function") {
          const src = window.TetraColor.resolveSourceForConfig(eff.color_fx);
          return `background:${window.TetraColor.colorsToCssSwatches(src.colors)};`;
        }
        const stops = window.TetraColor.resolveStopsForConfig(eff.color_fx);
        return `background:${window.TetraColor.stopsToCssGradient(stops, eff.color_fx?.blend || "smooth")};`;
      }
      return "background:linear-gradient(135deg,#ff3b1f,#ffd166);";
    }
    case "rainbow":
      return "background:conic-gradient(#ff2e4c,#ffaa00,#3ddc84,#38e4ff,#9b6bff,#ff2e4c);";
    case "shimmer": {
      const pal = eff.shimmer?.palette || "warm_gold";
      if (pal === "prism_rainbow") return "background:conic-gradient(#ff2e4c,#ffaa00,#3ddc84,#38e4ff,#9b6bff,#ff2e4c);";
      if (pal === "cool_ice") return "background:#58dcff;";
      if (pal === "aurora") return "background:linear-gradient(135deg,#00f57a,#7d3cff);";
      if (pal === "sunset_fire") return "background:linear-gradient(135deg,#ff3b1f,#ffbe2e);";
      if (pal === "custom") return `background:${rgbToHex(eff.shimmer?.base_color)};`;
      return "background:#f5b95b;";
    }
    case "warm_white_shimmer":
      return "background:#ffd89b;";
    case "off":
      return "background:#495264;";
    default:
      return "background:var(--accent);";
  }
}

function getAllHomeLights() {
  const lights = [];
  for (const item of controllersCache) {
    const c = item.config;
    const online = !!(item.telemetry && item.telemetry.online);
    const nodeLabel = cleanNodeDisplayName(c.name);
    const stripTotalOnNode = countLogicalStrips(c);

    (c.strips || []).forEach((s, sIdx) => {
      if (!s.enabled || !s.count) return;
      const realSIdx = s.strip_idx ?? sIdx;
      const zones = s.zones || [];
      if (zones.length === 0) {
        const isSingle = stripTotalOnNode === 1;
        const label = s.name || (isSingle ? nodeLabel : `${nodeLabel} · GPIO ${s.pin}`);
        const parentHint = !isSingle && s.name ? nodeLabel : "";
        const cVis = _normVis(c.visibility, c.private);
        const ownVisibility = _normVis(s.visibility, s.private);
        const parentVisibility = cVis;
        const visibility = _maxVis(ownVisibility, parentVisibility);
        const ownPrivate = ownVisibility !== "public";
        const parentPrivate = parentVisibility !== "public";
        const ownDisabled = !!s.disabled;
        const disabled = ownDisabled;
        lights.push({
          id: `strip:${c.id}:${realSIdx}`,
          kind: "strip",
          name: label,
          parent: parentHint || nodeLabel,
          parentHint,
          online,
          isSingle,
          power: disabled ? false : (c.enabled && s.power !== false),
          brightness: s.brightness ?? 255,
          effect: s.effect || null,
          transition: s.transition || null,
          ownPrivate,
          parentPrivate,
          isPrivate: ownPrivate || parentPrivate,
          ownVisibility,
          parentVisibility,
          visibility,
          ownDisabled,
          parentDisabled: false,
          disabled,
          ctrlId: c.id,
          stripIdx: realSIdx,
          zoneIdx: -1,
          ledCount: Number(s.count) || 0,
        });
      } else {
        zones.forEach((z, zIdx) => {
          const realZIdx = z.zone_idx ?? zIdx;
          const isSingle = stripTotalOnNode === 1;
          const ownVisibility = _normVis(z.visibility, z.private);
          const parentVisibility = _maxVis(_normVis(c.visibility, c.private), _normVis(s.visibility, s.private));
          const visibility = _maxVis(ownVisibility, parentVisibility);
          const ownPrivate = ownVisibility !== "public";
          const parentPrivate = parentVisibility !== "public";
          const ownDisabled = !!z.disabled;
          const parentDisabled = !!s.disabled;
          const disabled = ownDisabled || parentDisabled;
          lights.push({
            id: `zone:${c.id}:${realSIdx}:${realZIdx}`,
            kind: "zone",
            name: z.name || `Strip ${realZIdx + 1}`,
            parent: nodeLabel,
            parentHint: nodeLabel,
            online,
            isSingle,
            power: disabled ? false : (c.enabled && s.power !== false && z.power !== false),
            brightness: z.brightness ?? 255,
            effect: z.effect || null,
            transition: z.transition || null,
            ownPrivate,
            parentPrivate,
            isPrivate: ownPrivate || parentPrivate,
            ownVisibility,
            parentVisibility,
            visibility,
            ownDisabled,
            parentDisabled,
            disabled,
            ctrlId: c.id,
            stripIdx: realSIdx,
            zoneIdx: realZIdx,
            ledCount: Math.max(0, (Number(z.stop_led ?? s.count) || 0) - (Number(z.start_led ?? 0) || 0)),
          });
        });
      }
    });
  }

  if (window.TetraPlugins) {
    lights.push(...window.TetraPlugins.getAllPluginHomeLights());
  }

  const vstrips = Array.isArray(appConfig?.virtual_strips) ? appConfig.virtual_strips : [];
  if (vstrips.length) {
    const baseMap = new Map(lights.map((l) => [l.id, l]));
    for (const vs of vstrips) {
      if (!vs || !vs.id) continue;
      const segs = Array.isArray(vs.segments) ? vs.segments : [];
      let totalLeds = 0;
      let anyOnline = false;
      let foundAny = false;
      let parentVisibility = "public";
      for (const seg of segs) {
        const m = baseMap.get(seg.target_id);
        if (m) {
          foundAny = true;
          if (m.online) anyOnline = true;
          parentVisibility = _maxVis(parentVisibility, m.visibility || "public");
          const baseLen = m.kind === "strip" || m.kind === "zone" ? Math.max(0, Number(m.ledCount) || 0) : 1;
          const s0 = seg.start_led != null ? Math.max(0, Math.min(baseLen, Number(seg.start_led) || 0)) : 0;
          const s1 = seg.stop_led != null ? Math.max(s0, Math.min(baseLen, Number(seg.stop_led) || baseLen)) : baseLen;
          totalLeds += (s1 - s0) + Math.max(0, Number(seg.gap_after) || 0);
        } else if (seg.target_id && seg.target_id.startsWith("strip:")) {
          const zPrefix = "zone:" + seg.target_id.slice(6) + ":";
          const matchedZones = lights.filter((l) => l.kind === "zone" && l.id.startsWith(zPrefix));
          if (matchedZones.length) {
            foundAny = true;
            for (const zm of matchedZones) {
              if (zm.online) anyOnline = true;
              parentVisibility = _maxVis(parentVisibility, zm.visibility || "public");
            }
          }
          const parts = seg.target_id.split(":");
          const ci = controllersCache.find((x) => x.config && x.config.id === parts[1]);
          const si = Number(parts[2]);
          const st = ci && ci.config && Array.isArray(ci.config.strips) ? ci.config.strips[si] : null;
          if (st && st.enabled && st.count > 0) {
            const baseLen = Number(st.count) || 0;
            const s0 = seg.start_led != null ? Math.max(0, Math.min(baseLen, Number(seg.start_led) || 0)) : 0;
            const s1 = seg.stop_led != null ? Math.max(s0, Math.min(baseLen, Number(seg.stop_led) || baseLen)) : baseLen;
            totalLeds += (s1 - s0) + Math.max(0, Number(seg.gap_after) || 0);
          }
        } else if (seg.target_id && !seg.target_id.startsWith("zone:")) {
          totalLeds += 1 + Math.max(0, Number(seg.gap_after) || 0);
        }
      }
      const ownVisibility = _normVis(vs.visibility, vs.private);
      const visibility = _maxVis(ownVisibility, parentVisibility);
      const ownPrivate = ownVisibility !== "public";
      const parentPrivate = parentVisibility !== "public";
      const ownDisabled = !!vs.disabled;
      lights.push({
        id: `virtual:${vs.id}`,
        kind: "virtual",
        pluginId: "",
        virtualId: vs.id,
        name: vs.name || "Combo Strip",
        parent: `Combo · ${segs.length} part${segs.length === 1 ? "" : "s"} · ${totalLeds} LED${totalLeds === 1 ? "" : "s"}`,
        parentHint: "Combo",
        online: foundAny ? anyOnline : true,
        isSingle: false,
        power: ownDisabled ? false : !!vs.power,
        brightness: vs.brightness ?? 255,
        effect: vs.effect || null,
        transition: vs.transition || null,
        ownPrivate,
        parentPrivate,
        isPrivate: ownPrivate || parentPrivate,
        ownVisibility,
        parentVisibility,
        visibility,
        ownDisabled,
        parentDisabled: false,
        disabled: ownDisabled,
        ctrlId: "",
        stripIdx: -1,
        zoneIdx: -1,
        segments: segs,
        ledCount: totalLeds,
        supportsDimming: true,
      });
    }
  }
  if (_pendingPowerGuards.size > 0) {
    for (const l of lights) {
      l.power = l.disabled ? false : _applyPendingPower(l.id, l.power);
    }
  }
  return lights;
}

function findGroupOverrideForLight(targetId) {
  const groups = (appConfig && appConfig.groups) || [];
  let match = null;
  for (const g of groups) {
    if (hasCustomEffect(g.effect) && (g.members || []).includes(targetId)) {
      match = g;
    }
  }
  return match;
}

function hasCustomTransition(tr) {
  return !!(tr && (tr.on_ms != null || tr.off_ms != null));
}

function findGroupTransitionForLight(targetId) {
  const groups = (appConfig && appConfig.groups) || [];
  let match = null;
  for (const g of groups) {
    if (hasCustomTransition(g.transition) && (g.members || []).includes(targetId)) {
      match = g;
    }
  }
  return match;
}

function updateOverridesBar() {
  const bar = document.getElementById("customOverridesBar");
  const txt = document.getElementById("customOverridesText");
  if (!bar || !txt) return;
  let count = 0;
  for (const l of getAllHomeLights()) {
    if (hasCustomEffect(l.effect)) count++;
  }
  for (const g of (appConfig && appConfig.groups) || []) {
    if (hasCustomEffect(g.effect)) count++;
  }
  bar.classList.toggle("hidden", count === 0);
  txt.textContent = count === 1 ? "1 custom effect" : `${count} custom effects`;
}

document.getElementById("btnResetOverrides")?.addEventListener("click", async () => {
  try {
    const res = await api("/api/effects/reset-overrides", { method: "POST" });
    if (res.config) appConfig = res.config;
    activeSceneId = "";
    await Promise.all([loadControllers(), window.TetraPlugins?.loadAllStates()]);
    renderHomeScenes();
    toast("All lights & groups reset to Global mode");
  } catch (e) {
    toast("Reset failed: " + e.message);
  }
});

// ---------------- HOME TAB: SCENES BAR ----------------
function renderHomeScenes() {
  const wrap = document.getElementById("homeScenesList");
  const secEl = document.getElementById("homeScenesSection");
  if (!wrap) return;
  const scenes = (appConfig && appConfig.scenes) || [];
  if (secEl) secEl.classList.toggle("hidden", authRole === "guest" && !scenes.length);
  if (!scenes.length) {
    wrap.innerHTML = `<div class="muted">No saved scenes yet — dial in your lights, groups &amp; effects and click <strong>+ Save Scene</strong>.</div>`;
    return;
  }

  wrap.innerHTML = scenes
    .map((sc) => {
      const isActive = activeSceneId && activeSceneId === sc.id;
      const customCount =
        Object.values(sc.lights || {}).filter((x) => hasCustomEffect(x?.effect)).length +
        Object.values(sc.groups || {}).filter((x) => hasCustomEffect(x?.effect)).length;
      const modeLbl = EFFECT_MODE_LABELS[sc.idle_mode] || sc.idle_mode || "Ambient";
      const sub = customCount > 0 ? `${modeLbl} · ${customCount} custom` : modeLbl;
      const col = esc(sc.accent_color || "#f5b95b");
      const privBadge = sc.private
        ? `<span class="badge badge-private admin-only" title="Hidden from Guest Mode">Private</span>`
        : "";
      return `
        <div class="scene-chip ${isActive ? "active" : ""} ${sc.private ? "is-private-scene" : ""}" style="--scene-accent:${col};" onclick="activateScene('${esc(sc.id)}')">
          <span class="scene-dot"></span>
          <div class="scene-chip-text">
            <span class="scene-chip-name">${esc(sc.name)} ${privBadge}</span>
            <span class="scene-chip-sub">${esc(sub)}</span>
          </div>
          <button type="button" class="scene-edit-btn" title="Edit or update scene" onclick="event.stopPropagation(); openSceneModal('${esc(sc.id)}')">&#9998;</button>
        </div>`;
    })
    .join("");
}

function renderSceneSwatches(selectedColor) {
  const wrap = document.getElementById("sceneSwatches");
  if (!wrap) return;
  const sel = (selectedColor || "#f5b95b").toLowerCase();
  wrap.innerHTML = SCENE_SWATCHES.map(
    (c) =>
      `<button type="button" class="color-swatch-btn ${c.toLowerCase() === sel ? "active" : ""}" style="background:${c};" onclick="pickSceneSwatch('${c}')"></button>`
  ).join("");
}

window.pickSceneSwatch = function (color) {
  document.getElementById("sceneColorPicker").value = color;
  renderSceneSwatches(color);
};

document.getElementById("sceneColorPicker")?.addEventListener("input", (e) => {
  renderSceneSwatches(e.target.value);
});

document.getElementById("btnSaveScene")?.addEventListener("click", () => openSceneModal(null));

window.openSceneModal = function (sceneId) {
  const existing = sceneId ? ((appConfig && appConfig.scenes) || []).find((s) => s.id === sceneId) : null;
  document.getElementById("sceneModalTitle").textContent = existing ? `Edit Scene` : "Save Current Room as Scene";
  document.getElementById("sceneId").value = existing ? existing.id : "";
  document.getElementById("sceneName").value = existing ? existing.name : "";
  const col = existing ? existing.accent_color || "#f5b95b" : "#f5b95b";
  document.getElementById("sceneColorPicker").value = col;
  renderSceneSwatches(col);
  document.getElementById("sceneIncludeBri").checked = existing ? existing.global_brightness !== null : true;
  const scPrivEl = document.getElementById("scenePrivate");
  if (scPrivEl) scPrivEl.checked = !!(existing && existing.private);
  document.getElementById("sceneIncludeBriRow").classList.toggle("hidden", !!existing);
  document.getElementById("sceneRecaptureWrap").classList.toggle("hidden", !existing);
  document.getElementById("sceneHint").classList.toggle("hidden", !!existing);
  document.getElementById("btnDeleteScene").classList.toggle("hidden", !existing);
  document.getElementById("btnSubmitScene").textContent = existing ? "Save Changes" : "Save Scene";
  document.getElementById("sceneModal").classList.remove("hidden");
  setTimeout(() => document.getElementById("sceneName").focus(), 30);
};

document.getElementById("sceneForm")?.addEventListener("submit", async (e) => {
  e.preventDefault();
  const id = document.getElementById("sceneId").value.trim();
  const name = document.getElementById("sceneName").value.trim();
  const accent_color = document.getElementById("sceneColorPicker").value || "#f5b95b";
  const include_global_brightness = document.getElementById("sceneIncludeBri").checked;
  const is_private = !!document.getElementById("scenePrivate")?.checked;
  if (!name) return;

  try {
    if (id) {
      await api(`/api/scenes/${encodeURIComponent(id)}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name, accent_color, private: is_private }),
      });
      toast(`Updated scene "${name}"`);
    } else {
      const res = await api("/api/scenes/capture", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name, accent_color, include_global_brightness, private: is_private }),
      });
      activeSceneId = res.scene?.id || "";
      toast(`Saved scene "${name}"`);
    }
    closeModal("sceneModal");
    await loadConfig();
  } catch (err) {
    toast("Save scene failed: " + err.message);
  }
});

document.getElementById("btnRecaptureScene")?.addEventListener("click", async () => {
  const id = document.getElementById("sceneId").value.trim();
  const name = document.getElementById("sceneName").value.trim();
  const accent_color = document.getElementById("sceneColorPicker").value || "#f5b95b";
  const is_private = !!document.getElementById("scenePrivate")?.checked;
  if (!id || !name) return;
  try {
    await api("/api/scenes/capture", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ id, name, accent_color, include_global_brightness: true, private: is_private }),
    });
    activeSceneId = id;
    closeModal("sceneModal");
    await loadConfig();
    toast(`Re-captured current lights into "${name}"`);
  } catch (err) {
    toast("Capture failed: " + err.message);
  }
});

document.getElementById("btnDeleteScene")?.addEventListener("click", async () => {
  const id = document.getElementById("sceneId").value.trim();
  if (!id) return;
  try {
    await api(`/api/scenes/${encodeURIComponent(id)}`, { method: "DELETE" });
    if (activeSceneId === id) activeSceneId = "";
    closeModal("sceneModal");
    await loadConfig();
    toast("Scene deleted");
  } catch (err) {
    toast("Delete failed: " + err.message);
  }
});

window.activateScene = async function (sceneId) {
  try {
    const res = await api(`/api/scenes/${encodeURIComponent(sceneId)}/activate`, { method: "POST" });
    if (res.config) appConfig = res.config;
    activeSceneId = sceneId;
    syncControlsFromConfig();
    renderHomeScenes();
    await Promise.all([loadControllers(), window.TetraPlugins?.loadAllStates()]);
    const sc = (appConfig.scenes || []).find((s) => s.id === sceneId);
    toast(`Scene "${sc ? sc.name : sceneId}" active`);
    pollStatus();
  } catch (err) {
    toast("Activate scene failed: " + err.message);
  }
};

// ---------------- HOME TAB: LIGHT GROUPS & POPUP GROUP EDITOR ----------------
const MAX_GROUP_NESTING_DEPTH = 10;
const EXPANDED_GROUPS_KEY = "tetra_expanded_groups";

function loadIdSetFromStorage(key) {
  try {
    const raw = localStorage.getItem(key);
    const arr = raw ? JSON.parse(raw) : [];
    return new Set(Array.isArray(arr) ? arr.filter((x) => typeof x === "string") : []);
  } catch (_) {
    return new Set();
  }
}

let expandedGroupIds = loadIdSetFromStorage(EXPANDED_GROUPS_KEY);
let _appliedDefaultOpenLights = false;
let homeShowingAllLights = false;
let homeLightsFilter = "all";
let _lastRenderedShowKey = "idle|||0|";
const _showPaletteCache = new Map(); // `${showId}|${fseqFile}` -> palette payload
const _showPaletteInflight = new Map(); // `${showId}|${fseqFile}` -> Promise

function saveExpandedGroups() {
  try {
    localStorage.setItem(EXPANDED_GROUPS_KEY, JSON.stringify(Array.from(expandedGroupIds)));
  } catch (_) {}
}

function _expandParentsForLights(lightIds, groups) {
  const want = new Set((lightIds || []).filter((x) => typeof x === "string" && x));
  if (!want.size || !Array.isArray(groups) || !groups.length) return false;
  const byId = new Map(groups.filter((g) => g && g.id).map((g) => [g.id, g]));
  let changed = false;
  const addChain = (gid) => {
    const seen = new Set();
    let cur = gid;
    while (cur && byId.has(cur) && !seen.has(cur)) {
      seen.add(cur);
      if (!expandedGroupIds.has(cur)) {
        expandedGroupIds.add(cur);
        changed = true;
      }
      cur = (byId.get(cur).parent_id || "").trim();
    }
  };
  for (const g of groups) {
    if (!g || !Array.isArray(g.members)) continue;
    if (g.members.some((mid) => want.has(mid))) {
      addChain(g.id);
    }
  }
  return changed;
}

function _isStripsViewActive() {
  const sec = document.getElementById("homeStripsSection");
  return !!(sec && !sec.classList.contains("hidden"));
}

function syncHomeLightsViewVisibility() {
  const groups = (appConfig && appConfig.groups) || [];
  const guestEmpty = authRole === "guest" && !groups.length;
  const showLights = homeShowingAllLights || guestEmpty;
  document.getElementById("homeGroupsSection")?.classList.toggle("hidden", showLights);
  document.getElementById("homeStripsSection")?.classList.toggle("hidden", !showLights);
  document.getElementById("btnBackToGroups")?.classList.toggle("hidden", guestEmpty);
}

function setHomeLightsView(show) {
  homeShowingAllLights = !!show;
  if (homeShowingAllLights && typeof setGroupArrangeMode === "function" && groupArrangeMode) {
    setGroupArrangeMode(false, { rerender: false });
  }
  syncHomeLightsViewVisibility();
  if (homeShowingAllLights) {
    renderHomeStrips();
  } else {
    renderHomeGroups();
  }
}

document.getElementById("btnGlobalEffect")?.addEventListener("click", () => {
  if (typeof window.openGlobalEffectEditor === "function") window.openGlobalEffectEditor();
});
document.getElementById("btnToggleHomeLightsView")?.addEventListener("click", () => setHomeLightsView(true));
document.getElementById("btnBackToGroups")?.addEventListener("click", () => setHomeLightsView(false));
document.querySelectorAll("#homeLightsFilterPills .pill").forEach((pill) => {
  pill.addEventListener("click", () => {
    homeLightsFilter = pill.dataset.filter || "all";
    document.querySelectorAll("#homeLightsFilterPills .pill").forEach((p) => {
      p.classList.toggle("active", p === pill);
    });
    renderHomeStrips();
  });
});

const _HUE_CONTROL_SEL = "button, input, label.power-switch, .hue-actions, .strip-tile-bri, select, a, .group-drag-handle, .group-arrange-actions";
let _hueControlPointerActive = false;
let _suppressHueCardClickUntil = 0;

function _isPointNearHueControls(card, x, y) {
  if (!card) return false;
  const bri = card.querySelector(":scope > .hue-row > .strip-tile-bri");
  if (bri) {
    const r = bri.getBoundingClientRect();
    if (r.width > 0 && r.height > 0 && x >= r.left - 16 && x <= r.right + 16 && y >= r.top - 16 && y <= r.bottom + 16) {
      return true;
    }
  }
  const act = card.querySelector(":scope > .hue-row > .hue-actions");
  if (act) {
    const r = act.getBoundingClientRect();
    if (r.width > 0 && r.height > 0 && x >= r.left - 14 && y >= r.top - 16 && y <= r.bottom + 16) {
      return true;
    }
  }
  return false;
}

function _onHueGridPointerDown(ev) {
  const card = ev.target && ev.target.closest ? ev.target.closest(".hue-card") : null;
  if (!card || card.classList.contains("is-guest-locked")) return;
  const onDirectOpen = !!(ev.target && ev.target.closest && ev.target.closest(".hue-icon-badge, .hue-name"));
  const onCtrl = !!(ev.target && ev.target.closest && ev.target.closest(_HUE_CONTROL_SEL));
  const nearCtrl = onDirectOpen ? false : _isPointNearHueControls(card, ev.clientX, ev.clientY);
  if (onCtrl || nearCtrl) {
    _hueControlPointerActive = true;
    _suppressHueCardClickUntil = 0;
  } else {
    _hueControlPointerActive = false;
    _suppressHueCardClickUntil = 0;
  }
}

window.addEventListener(
  "pointerup",
  () => {
    if (_hueControlPointerActive) {
      _hueControlPointerActive = false;
      _suppressHueCardClickUntil = performance.now() + 120;
    }
  },
  { passive: true }
);
window.addEventListener(
  "pointercancel",
  () => {
    _hueControlPointerActive = false;
  },
  { passive: true }
);

function _onHueGridClick(ev) {
  if (ev.target && ev.target.closest && ev.target.closest(_HUE_CONTROL_SEL)) {
    return;
  }
  const onDirectOpen = !!(ev.target && ev.target.closest && ev.target.closest(".hue-icon-badge, .hue-name"));
  if (!onDirectOpen && performance.now() < _suppressHueCardClickUntil) return;
  const card = ev.target && ev.target.closest ? ev.target.closest(".hue-card") : null;
  if (!card || card.classList.contains("is-guest-locked")) return;
  if (!onDirectOpen && (ev.detail !== 0 || ev.clientX !== 0 || ev.clientY !== 0) && _isPointNearHueControls(card, ev.clientX, ev.clientY)) {
    return;
  }
  if (groupArrangeMode && card.closest("#homeGroupsGrid")) return;
  if (card.dataset.groupId) {
    window.openGroupEffectEditor(card.dataset.groupId);
  } else if (card.dataset.lightId) {
    window.openLightEffectEditor(card.dataset.lightId);
  }
}
for (const gridId of ["homeGroupsGrid", "homeStripsGrid"]) {
  const el = document.getElementById(gridId);
  el?.addEventListener("pointerdown", _onHueGridPointerDown, { passive: true });
  el?.addEventListener("click", _onHueGridClick);
}

function _getGlobalEffectiveEffect() {
  const c = appConfig || {};
  return {
    mode: c.idle_mode || "warm_white_shimmer",
    solid_color: c.solid_color,
    solid_blink: window.TetraColor ? window.TetraColor.normalizeBlink(c.solid_blink) : { ...(c.solid_blink || {}) },
    test_speed: c.test_speed,
    warm_white: c.warm_white,
    shimmer: c.shimmer,
    color_fx: c.color_fx,
    custom_effect_id: c.custom_effect_id,
    custom_effect_params: c.custom_effect_params,
  };
}

function _resolveEffectiveEffectForGroup(g, byId) {
  if (g && hasCustomEffect(g.effect)) return g.effect;
  const inh = g ? findInheritedGroupEffect(g, byId) : null;
  if (inh && hasCustomEffect(inh.effect)) return inh.effect;
  return _getGlobalEffectiveEffect();
}

function _resolveEffectiveEffectForLight(l) {
  if (l && hasCustomEffect(l.effect)) return l.effect;
  const grpOv = l ? findGroupOverrideForLight(l.id) : null;
  if (grpOv && hasCustomEffect(grpOv.effect)) return grpOv.effect;
  return _getGlobalEffectiveEffect();
}

function _isLightInActiveShow(l) {
  if (activeEngineMode !== "show" || !l) return false;
  if (l.disabled || l.playbackStatus || l.power === false) return false;
  return l.kind === "strip" || l.kind === "zone" || (l.pluginId === "hue" && l.inEntertainment !== false);
}

function _collectRecursiveShowLeafIds(g, byId, childrenByParent, lightMap) {
  if (!g || activeEngineMode !== "show") return [];
  const leafIds = new Set();
  const seenGroups = new Set();
  const visit = (grp) => {
    if (!grp || !grp.id || seenGroups.has(grp.id)) return;
    seenGroups.add(grp.id);
    for (const mid of grp.members || []) {
      const l = lightMap ? lightMap.get(mid) : null;
      if (l && _isLightInActiveShow(l)) leafIds.add(l.id);
    }
    const kids = (childrenByParent && childrenByParent.get(grp.id)) || [];
    for (const k of kids) {
      visit(k && k.id ? k : byId && byId.get(k));
    }
  };
  visit(g);
  return Array.from(leafIds).sort();
}

function _showPaletteKey(showId = activeShowId, fseqFile = activeShowFseq) {
  return showId ? `${showId}|${fseqFile || ""}` : "";
}

function _getActiveShowPalette() {
  if (activeEngineMode !== "show" || !activeShowId) return null;
  return _showPaletteCache.get(_showPaletteKey()) || null;
}

function _invalidateShowPalettes() {
  _showPaletteCache.clear();
  _showPaletteInflight.clear();
  if (activeEngineMode === "show" && activeShowId && !authRequiredLocked) {
    _ensureActiveShowPalette(activeShowId, activeShowFseq, true);
  }
}

function _ensureActiveShowPalette(showId = activeShowId, fseqFile = activeShowFseq, force = false) {
  if (activeEngineMode !== "show" || !showId || authRequiredLocked) return;
  const key = _showPaletteKey(showId, fseqFile);
  if (!key) return;
  if (!force && (_showPaletteCache.has(key) || _showPaletteInflight.has(key))) return;
  const p = api(`/api/shows/${encodeURIComponent(showId)}/palette`)
    .then((data) => {
      if (data && typeof data === "object") {
        // Bound cache size
        while (_showPaletteCache.size >= 12) {
          _showPaletteCache.delete(_showPaletteCache.keys().next().value);
        }
        _showPaletteCache.set(key, data);
        if (activeEngineMode === "show" && _showPaletteKey() === key) {
          if (typeof refreshStaticHueCardColors === "function") refreshStaticHueCardColors();
        }
      }
    })
    .catch(() => {})
    .finally(() => {
      if (_showPaletteInflight.get(key) === p) _showPaletteInflight.delete(key);
    });
  _showPaletteInflight.set(key, p);
}

function _renderShowMiniPill() {
  const paused = !!activeShowPaused;
  const label = paused ? "Paused" : "Show";
  const tip = paused ? "Show is paused" : "Actively driven by the running show";
  return `<span class="badge hue-pill-mini hue-show-pill ${paused ? "is-paused" : ""}" title="${tip}"><span class="show-pill-dot" aria-hidden="true"></span>${label}</span>`;
}

function _syncShowRunningPill() {
  const pill = document.getElementById("showRunningPill");
  const txt = document.getElementById("showRunningPillText");
  if (!pill) return;
  const showActive = activeEngineMode === "show" || !!activeShowId;
  pill.classList.toggle("hidden", !showActive);
  if (!showActive) return;
  pill.classList.toggle("is-paused", !!activeShowPaused);
  const name = (activeShowName || "").trim();
  const label = activeShowPaused
    ? (name ? `Paused · ${name}` : "Show Paused")
    : (name ? `Show · ${name}` : "Show Running");
  if (txt) txt.textContent = label;
  pill.title = label;
}

function _syncShowStateUi() {
  const key = `${activeEngineMode}|${activeShowId}|${activeShowFseq}|${activeShowPaused ? 1 : 0}|${activeShowName}`;
  if (key === _lastRenderedShowKey) return;
  _lastRenderedShowKey = key;
  _syncShowRunningPill();
  if (activeEngineMode === "show" && activeShowId) {
    _ensureActiveShowPalette(activeShowId, activeShowFseq);
  }
  if (typeof renderHomeGroups === "function") renderHomeGroups();
  if (typeof renderHomeStrips === "function") renderHomeStrips();
  if (typeof refreshStaticHueCardColors === "function") refreshStaticHueCardColors();
}

function _computeCardColorState(eff, isOn, bri, showCtx = null) {
  const ti = window.TetraIcons;
  if (!ti) return { isAnimated: false, vars: null, anim: null };
  if (!isOn) return { isAnimated: false, vars: null, anim: null };
  const bf = Math.max(0, Math.min(1, (Number(bri ?? 255) || 0) / 255));
  if (showCtx && activeEngineMode === "show" && typeof ti.buildShowCardAnim === "function") {
    const pal = _getActiveShowPalette();
    if (pal) {
      const showRes = ti.buildShowCardAnim(showCtx.leafIds, pal, showCtx.spaceKey, bf);
      if (showRes) return showRes;
    }
  }
  const info = ti.effectToCardStops(eff, customEffectsCache);
  return { isAnimated: false, vars: ti.stopsToCardVars(info.stops, bf), anim: null };
}

function _cardAccentVarsToInlineStyle(vars, anim = null) {
  let out = "";
  if (vars) {
    out += `--card-border:${vars.border};--card-accent:${vars.accent};--card-accent-rgb:${vars.accentRgb};`;
  }
  if (anim) {
    out += `--show-border-a:${anim.borderA};--show-border-b:${anim.borderB};`;
  }
  return out;
}

function _cardBgInlineStyle(cState, bgOpacityCss = "") {
  if (cState && cState.anim) {
    const a = cState.anim;
    return ` style="--show-grad:${esc(a.gradient)};--show-dur:${a.durationSec}s;--show-delay:${a.delaySec}s${bgOpacityCss}"`;
  }
  if (cState && cState.vars && cState.vars.glow) {
    return ` style="background:${esc(cState.vars.glow)}${bgOpacityCss}"`;
  }
  return bgOpacityCss ? ` style="${bgOpacityCss.replace(/^;/, "")}"` : "";
}

function _getCardBgEl(el) {
  if (!el) return null;
  let bgEl = el._bgEl;
  if (!bgEl || !bgEl.isConnected) {
    bgEl = el.querySelector(":scope > .hue-card-bg");
    el._bgEl = bgEl;
  }
  return bgEl;
}

function _applyCardBg(el, glow, anim = null) {
  const bgEl = _getCardBgEl(el);
  if (!bgEl) return;
  if (anim) {
    const durStr = `${anim.durationSec}s`;
    const delayStr = `${anim.delaySec}s`;
    if (bgEl.style.background) bgEl.style.background = "";
    if (bgEl.style.getPropertyValue("--show-grad") !== anim.gradient) {
      bgEl.style.setProperty("--show-grad", anim.gradient);
    }
    if (bgEl.style.getPropertyValue("--show-dur") !== durStr) {
      bgEl.style.setProperty("--show-dur", durStr);
    }
    if (bgEl.style.getPropertyValue("--show-delay") !== delayStr) {
      bgEl.style.setProperty("--show-delay", delayStr);
    }
    el.classList.add("has-show-anim");
    el._lastBgKey = "";
    return;
  }
  if (el.classList.contains("has-show-anim")) {
    el.classList.remove("has-show-anim");
    bgEl.style.removeProperty("--show-grad");
    bgEl.style.removeProperty("--show-dur");
    bgEl.style.removeProperty("--show-delay");
    el._lastBgKey = null;
  }
  const key = glow || "";
  if (el._lastBgKey === key) return;
  el._lastBgKey = key;
  bgEl.style.background = key;
}

function _applyCardVarsToEl(el, vars, isOn, anim = null, keepBgWhileFading = false) {
  if (!el) return;
  if (!isOn || !vars) {
    if (el._lastStaticKey !== "") {
      el._lastStaticKey = "";
      el.style.removeProperty("--card-border");
      el.style.removeProperty("--card-accent");
      el.style.removeProperty("--card-accent-rgb");
      el.style.removeProperty("--show-border-a");
      el.style.removeProperty("--show-border-b");
    }
    if (keepBgWhileFading && (vars || anim)) {
      _applyCardBg(el, vars ? vars.glow : "", anim);
    } else if (!keepBgWhileFading) {
      _applyCardBg(el, "", null);
    }
    return;
  }
  const borderA = anim ? anim.borderA : "";
  const borderB = anim ? anim.borderB : "";
  const sKey = `${vars.border}|${vars.accentRgb}|${borderA}|${borderB}`;
  if (el._lastStaticKey !== sKey) {
    el._lastStaticKey = sKey;
    el.style.setProperty("--card-border", vars.border);
    el.style.setProperty("--card-accent", vars.accent);
    el.style.setProperty("--card-accent-rgb", vars.accentRgb);
    if (anim) {
      el.style.setProperty("--show-border-a", borderA);
      el.style.setProperty("--show-border-b", borderB);
    } else {
      el.style.removeProperty("--show-border-a");
      el.style.removeProperty("--show-border-b");
    }
  }
  _applyCardBg(el, vars.glow, anim);
}

function _prefersReducedMotion() {
  return !!(window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches);
}

function refreshStaticHueCardColors() {
  if (!window.TetraIcons) return;
  const activeGrid = _isStripsViewActive()
    ? document.getElementById("homeStripsGrid")
    : document.getElementById("homeGroupsGrid");
  if (!activeGrid) return;
  const groups = (appConfig && appConfig.groups) || [];
  const { byId, childrenByParent } = buildGroupTreeMeta(groups);
  const lightMap = new Map(getAllHomeLights().map((l) => [l.id, l]));
  activeGrid.querySelectorAll('.hue-card.group-tile[data-group-id]').forEach((tile) => {
    const g = byId.get(tile.dataset.groupId || "");
    if (!g) return;
    const isOn = tile.classList.contains("is-on");
    const fade = _getActivePowerFade(`group:${g.id}`);
    const rng = tile.querySelector('.strip-tile-bri input[type="range"]');
    const bri = fade ? fade.savedBri : (rng && isOn ? +rng.value : (g.brightness ?? 255));
    const eff = _resolveEffectiveEffectForGroup(g, byId);
    const inShow = tile.classList.contains("is-in-show");
    const showCtx = inShow
      ? { leafIds: _collectRecursiveShowLeafIds(g, byId, childrenByParent, lightMap), spaceKey: `group:${g.id}` }
      : null;
    const st = _computeCardColorState(eff, isOn || !!fade, bri, showCtx);
    _applyCardVarsToEl(tile, st.vars, isOn, st.anim, !!fade);
  });
  activeGrid.querySelectorAll('.hue-card.hue-light-row[data-light-id]').forEach((tile) => {
    const l = lightMap.get(tile.dataset.lightId || "");
    if (!l) return;
    const isOn = tile.classList.contains("is-on");
    const fade = _getActivePowerFade(l.id);
    const rng = tile.querySelector('.strip-tile-bri input[type="range"]');
    const bri = fade ? fade.savedBri : (rng && isOn ? +rng.value : (l.brightness ?? 255));
    const eff = _resolveEffectiveEffectForLight(l);
    const inShow = tile.classList.contains("is-in-show");
    const showCtx = inShow ? { leafIds: [l.id], spaceKey: l.id } : null;
    const st = _computeCardColorState(eff, isOn || !!fade, bri, showCtx);
    _applyCardVarsToEl(tile, st.vars, isOn, st.anim, !!fade);
  });
}

function _getDirectGroupLights(g, childrenByParent, lightMap) {
  const kids = childrenByParent.get(g.id) || [];
  const childMemberIds = new Set();
  for (const k of kids) {
    for (const mid of k.members || []) childMemberIds.add(mid);
  }
  const out = [];
  for (const mid of g.members || []) {
    if (childMemberIds.has(mid)) continue;
    const l = lightMap.get(mid);
    if (l) out.push(l);
  }
  return out;
}

function _dragHandleSvg() {
  return `<svg width="14" height="14" viewBox="0 0 14 14" fill="currentColor" aria-hidden="true"><circle cx="4.5" cy="3" r="1.2"/><circle cx="9.5" cy="3" r="1.2"/><circle cx="4.5" cy="7" r="1.2"/><circle cx="9.5" cy="7" r="1.2"/><circle cx="4.5" cy="11" r="1.2"/><circle cx="9.5" cy="11" r="1.2"/></svg>`;
}

function renderHueLightRow(l, opts = {}) {
  const inGroup = !!opts.inGroup;
  const isTopLevel = !!opts.isTopLevel;
  const omitDomId = inGroup || isTopLevel;
  const arr = opts.arrange || null;
  const arranging = !!arr;
  const sig = opts.sig != null ? opts.sig : _lightTileSig(l, opts);
  const ti = window.TetraIcons;
  const iconId = (appConfig && appConfig.light_icons && appConfig.light_icons[l.id]) || "";
  const iconKind = l.pluginId || l.kind;
  const iconSvg = ti
    ? ti.renderIconSvg(iconId, { name: l.name, kind: iconKind, supportsDimming: l.supportsDimming })
    : "";
  const editSvg = ti ? ti.pencilSvg() : "&#9998;";
  const isDisabled = !!l.disabled;
  const isOn = isDisabled ? false : !!l.power;
  const inShow = isDisabled ? false : _isLightInActiveShow(l);
  const bri = l.brightness ?? 255;
  const fade = isDisabled ? null : _getActivePowerFade(l.id);
  const shownBri = isDisabled ? 0 : (fade ? fade.shownBri : (isOn ? bri : 0));
  const eff = _resolveEffectiveEffectForLight(l);
  const showCtx = inShow ? { leafIds: [l.id], spaceKey: l.id } : null;
  const cState = _computeCardColorState(eff, isOn || !!fade, bri, showCtx);
  const isOffline = !l.online;
  const vis = _normVis(l.visibility, l.isPrivate);
  const isGuestLocked = authRole === "guest" && (vis !== "public" || isDisabled);
  const isCtrlLocked = isDisabled || isGuestLocked;
  const fadeCardCss = fade
    ? `--fade-dur-ms:${Math.max(16, Math.round(fade.remMs))}ms;${(isOffline || isCtrlLocked) ? "" : `opacity:${(0.72 + 0.28 * fade.frac).toFixed(3)};`}`
    : "";
  const baseVarsCss = isOn ? _cardAccentVarsToInlineStyle(cState.vars, cState.anim) : "";
  const styleAttr = (baseVarsCss || fadeCardCss) ? ` style="${esc(baseVarsCss + fadeCardCss)}"` : "";
  const bgOpacityCss = fade && !isOffline && !isCtrlLocked ? `;opacity:${fade.frac.toFixed(3)}` : "";
  const bgStyleAttr = _cardBgInlineStyle(cState, bgOpacityCss);

  const disAttr = isCtrlLocked ? " disabled" : "";
  const disabledTitle = l.parentDisabled && !l.ownDisabled
    ? "Disabled via parent GPIO strip — locked off"
    : "Disabled — locked off and ignored by group/master toggles";
  const disabledBadge = isDisabled
    ? `<span class="badge badge-disabled hue-pill-mini" title="${esc(disabledTitle)}">Disabled</span>`
    : "";
  const privTitle = vis === "invisible"
    ? (l.parentVisibility === "invisible" && l.ownVisibility !== "invisible" ? "Inherited from invisible parent node/GPIO" : "Admin only — hidden from Guest Mode")
    : isGuestLocked
    ? "Private — visible only (cannot be controlled in Guest Mode)"
    : (l.parentPrivate && !l.ownPrivate ? "Inherited from private parent node/GPIO" : "Visible read-only in Guest Mode");
  const privBadge = _visBadgeHtml(vis, { title: privTitle });
  const pbBadge =
    l.playbackStatus === "override"
      ? `<span class="badge badge-warn hue-pill-mini" title="Temporarily changed during playback — automatically restores when playback stops">Temp</span>`
      : l.playbackStatus === "turned_off"
      ? `<span class="badge hue-pill-mini" style="opacity:0.82;" title="Turned off for playback — toggle anytime to turn on temporarily; restores on stop">Show: Off</span>`
      : l.playbackStatus === "dimmed"
      ? `<span class="badge hue-pill-mini" style="opacity:0.86;" title="Dimmed for playback — adjust anytime temporarily; restores on stop">Show: Dim</span>`
      : "";
  const showBadge = inShow ? _renderShowMiniPill() : "";
  const offlineDot = isOffline ? `<span class="hue-offline-dot" title="Disconnected / unreachable"></span>` : "";
  const offlineBadge = isOffline
    ? `<span class="badge hue-pill-mini hue-offline-pill" title="Disconnected / unreachable — click to edit effect &amp; settings">Disconnected</span>`
    : "";
  const subHint = !inGroup && !arranging && l.parentHint ? `<span class="hue-sub-hint">${esc(l.parentHint)}</span>` : "";
  const fillStyle = `--bri-pct:${_briPctStr(shownBri)}`;

  let rightControlsHtml = "";
  if (arranging) {
    const srcGid = arr.groupId || "";
    const outTitle = arr.parentGroupName ? `Move out to ${arr.parentGroupName}` : "Move to top level";
    const inTitle = arr.indentGroupName ? `Move into ${arr.indentGroupName}` : "No group to move into";
    const leftOrRemoveBtn = arr.isTop
      ? `<button type="button" class="group-arrange-btn is-remove" title="Remove from Home list" aria-label="Remove ${esc(l.name)} from Home" data-lid="${esc(l.id)}" onclick="removeHomeTopLight(this.dataset.lid, event)">&times;</button>`
      : `<button type="button" class="group-arrange-btn" title="${esc(outTitle)}" aria-label="${esc(outTitle)}" data-lid="${esc(l.id)}" data-gid="${esc(srcGid)}" onclick="moveLightStep(this.dataset.lid, this.dataset.gid, 'outdent', event)">&#8592;</button>`;
    rightControlsHtml = `<div class="group-arrange-actions">
      <button type="button" class="group-arrange-btn" title="Move up" aria-label="Move ${esc(l.name)} up" ${arr.idx <= 0 ? "disabled" : ""} data-lid="${esc(l.id)}" data-gid="${esc(srcGid)}" onclick="moveLightStep(this.dataset.lid, this.dataset.gid, 'up', event)">&#8593;</button>
      <button type="button" class="group-arrange-btn" title="Move down" aria-label="Move ${esc(l.name)} down" ${arr.idx >= arr.len - 1 ? "disabled" : ""} data-lid="${esc(l.id)}" data-gid="${esc(srcGid)}" onclick="moveLightStep(this.dataset.lid, this.dataset.gid, 'down', event)">&#8595;</button>
      ${leftOrRemoveBtn}
      <button type="button" class="group-arrange-btn" title="${esc(inTitle)}" aria-label="${esc(inTitle)}" ${!arr.canIndent ? "disabled" : ""} data-lid="${esc(l.id)}" data-gid="${esc(srcGid)}" onclick="moveLightStep(this.dataset.lid, this.dataset.gid, 'indent', event)">&#8594;</button>
    </div>`;
  } else {
    let briHtml = "";
    let toggleHtml = "";
    if (l.pluginId) {
      if (l.supportsDimming !== false) {
        const idAttr = omitDomId ? "" : ` id="pbri-${esc(l.id)}"`;
        briHtml = `<div class="strip-tile-bri">
          <input type="range" min="0" max="255" value="${shownBri}" style="${fillStyle}" data-pid="${esc(l.pluginId)}" data-lid="${esc(l.id)}"${disAttr} oninput="homeBriPluginLight(this.dataset.pid, this.dataset.lid, +this.value, false)" onchange="homeBriPluginLight(this.dataset.pid, this.dataset.lid, +this.value, true)" />
          <strong${idAttr} data-bri-lbl-for="${esc(l.id)}">${pct(shownBri)}</strong>
        </div>`;
      } else {
        briHtml = `<div class="hue-bri-spacer">Switch</div>`;
      }
      toggleHtml = `<label class="power-switch">
        <input type="checkbox" ${isOn ? "checked" : ""} data-pid="${esc(l.pluginId)}" data-lid="${esc(l.id)}"${disAttr} onchange="homeTogglePluginLight(this.dataset.pid, this.dataset.lid, this.checked)" />
        <span class="power-slider"></span>
      </label>`;
    } else if (l.kind === "virtual") {
      const idAttr = omitDomId ? "" : ` id="vbri-${esc(l.virtualId)}"`;
      briHtml = `<div class="strip-tile-bri">
        <input type="range" min="0" max="255" value="${shownBri}" style="${fillStyle}" data-vid="${esc(l.virtualId)}"${disAttr} oninput="homeBriVirtual(this.dataset.vid, +this.value, false)" onchange="homeBriVirtual(this.dataset.vid, +this.value, true)" />
        <strong${idAttr} data-bri-lbl-for="${esc(l.id)}">${pct(shownBri)}</strong>
      </div>`;
      toggleHtml = `<label class="power-switch">
        <input type="checkbox" ${isOn ? "checked" : ""} data-vid="${esc(l.virtualId)}"${disAttr} onchange="homeToggleVirtual(this.dataset.vid, this.checked)" />
        <span class="power-slider"></span>
      </label>`;
    } else {
      const briId = l.zoneIdx >= 0 ? `hbri-${l.ctrlId}-${l.stripIdx}-${l.zoneIdx}` : `hbri-${l.ctrlId}-${l.stripIdx}`;
      const idAttr = omitDomId ? "" : ` id="${esc(briId)}"`;
      briHtml = `<div class="strip-tile-bri">
        <input type="range" min="0" max="255" value="${shownBri}" style="${fillStyle}"${disAttr} oninput="homeBriStrip('${esc(l.ctrlId)}', ${l.stripIdx}, ${l.zoneIdx}, +this.value, false)" onchange="homeBriStrip('${esc(l.ctrlId)}', ${l.stripIdx}, ${l.zoneIdx}, +this.value, true)" />
        <strong${idAttr} data-bri-lbl-for="${esc(l.id)}">${pct(shownBri)}</strong>
      </div>`;
      toggleHtml = `<label class="power-switch">
        <input type="checkbox" ${isOn ? "checked" : ""}${disAttr} onchange="homeToggleStrip('${esc(l.ctrlId)}', ${l.stripIdx}, ${l.zoneIdx}, ${l.isSingle}, this.checked)" />
        <span class="power-slider"></span>
      </label>`;
    }
    rightControlsHtml = `${briHtml}<div class="hue-actions">${toggleHtml}</div>`;
  }

  const editTitle = arranging
    ? "Drag handle to reorder or move to another group, or use arrows"
    : isDisabled
    ? (authRole === "guest"
      ? "Disabled light — locked off"
      : l.parentDisabled && !l.ownDisabled
      ? "Disabled via parent GPIO strip — click to view settings"
      : "Disabled — locked off (click to re-enable in Settings)")
    : isGuestLocked
    ? "Private light — read-only in Guest Mode"
    : (authRole === "guest" ? "Click to edit effect" : "Click to edit effect & settings");
  const showCls = inShow ? (activeShowPaused ? "is-in-show is-show-paused" : "is-in-show") : "";
  const showAnimCls = cState.anim ? "has-show-anim" : "";
  const visCls = vis === "invisible" ? "is-invisible-tile" : vis === "private" ? "is-private-tile" : "";
  const arrangeAttrs = inGroup || isTopLevel
    ? ` data-arrange-group="${esc(opts.groupId || (arr ? arr.groupId : "") || "")}" data-top-light="${isTopLevel ? "1" : "0"}"`
    : "";
  const dragHandleHtml = arranging
    ? `<button type="button" class="group-drag-handle" data-drag-light="${esc(l.id)}" data-drag-src-group="${esc(arr.groupId || "")}" title="Drag to reorder or move" aria-label="Drag ${esc(l.name)}">${_dragHandleSvg()}</button>`
    : "";
  const topCls = isTopLevel ? "is-top-light" : "";
  return `
    <div class="strip-tile hue-card hue-light-row ${topCls} ${isOn ? "is-on" : "is-off"} ${isOffline ? "is-offline" : ""} ${isDisabled ? "is-disabled-light" : ""} ${isGuestLocked ? "is-guest-locked" : ""} ${fade ? "is-fading" : ""} ${showCls} ${showAnimCls} ${visCls}" data-light-id="${esc(l.id)}"${arrangeAttrs} data-tile-sig="${esc(sig)}" title="${editTitle}"${styleAttr}>
      <div class="hue-card-bg" aria-hidden="true"${bgStyleAttr}></div>
      <div class="hue-row">
        ${dragHandleHtml}
        <span class="hue-icon-badge" aria-hidden="true">${iconSvg}${offlineDot}</span>
        <div class="hue-title-wrap">
          <div class="hue-name-row">
            <span class="hue-name">${esc(l.name)}</span>
            ${showBadge}${disabledBadge}${offlineBadge}${pbBadge}${privBadge}
          </div>
          ${subHint}
        </div>
        ${rightControlsHtml}
      </div>
    </div>`;
}

function _patchLightRowInPlace(tile, l) {
  if (!tile || !l) return;
  const isDisabled = !!l.disabled;
  const isOn = isDisabled ? false : !!l.power;
  const isGuestLocked = authRole === "guest" && (!!l.isPrivate || isDisabled);
  const isCtrlLocked = isDisabled || isGuestLocked;
  const cb = tile.querySelector('.power-switch input[type="checkbox"]');
  if (cb) {
    if (cb.checked !== isOn) cb.checked = isOn;
    cb.disabled = isCtrlLocked;
  }
  const rng = tile.querySelector('.strip-tile-bri input[type="range"]');
  if (rng) rng.disabled = isCtrlLocked;
  tile.classList.toggle("is-on", isOn);
  tile.classList.toggle("is-off", !isOn);
  tile.classList.toggle("is-offline", !l.online);
  tile.classList.toggle("is-disabled-light", isDisabled);
  tile.classList.toggle("is-guest-locked", isGuestLocked);
  const savedBri = l.brightness ?? 255;
  let fade = null;
  if (isDisabled) {
    _snapPowerFade(l.id, false);
  } else {
    fade = _trackPowerFade(l.id, isOn, savedBri, _resolveLightFadeMs(l, isOn));
  }
  _paintTileFadeState(tile, fade, isOn, isDisabled ? 0 : savedBri);
  const eff = _resolveEffectiveEffectForLight(l);
  const inShow = isDisabled ? false : _isLightInActiveShow(l);
  const showCtx = inShow ? { leafIds: [l.id], spaceKey: l.id } : null;
  const cState = _computeCardColorState(eff, isOn || !!fade, savedBri, showCtx);
  _applyCardVarsToEl(tile, cState.vars, isOn, cState.anim, !!fade);
}

function buildGroupTreeMeta(groups) {
  const byId = new Map();
  for (const g of groups || []) {
    if (g && g.id) byId.set(g.id, g);
  }
  const childrenByParent = new Map();
  const depths = new Map();
  const roots = [];

  for (const g of groups || []) {
    if (!g || !g.id) continue;
    let d = 0;
    const seen = new Set([g.id]);
    let cur = (g.parent_id || "").trim();
    let validParent = "";
    if (cur && cur !== g.id && byId.has(cur)) {
      let probe = cur;
      let cycle = false;
      while (probe && byId.has(probe)) {
        if (seen.has(probe)) {
          cycle = true;
          break;
        }
        seen.add(probe);
        d += 1;
        probe = (byId.get(probe).parent_id || "").trim();
      }
      if (!cycle) validParent = cur;
      else d = 0;
    }
    depths.set(g.id, d);
    if (validParent) {
      if (!childrenByParent.has(validParent)) childrenByParent.set(validParent, []);
      childrenByParent.get(validParent).push(g);
    } else {
      roots.push(g);
    }
  }

  const subtreeHeights = new Map();
  const calcHeight = (gid, seen = new Set()) => {
    if (subtreeHeights.has(gid)) return subtreeHeights.get(gid);
    if (seen.has(gid)) return 0;
    seen.add(gid);
    const kids = childrenByParent.get(gid) || [];
    let best = 0;
    for (const k of kids) {
      best = Math.max(best, 1 + calcHeight(k.id, seen));
    }
    seen.delete(gid);
    subtreeHeights.set(gid, best);
    return best;
  };
  for (const g of groups || []) {
    if (g && g.id) calcHeight(g.id);
  }
  return { byId, childrenByParent, roots, depths, subtreeHeights };
}

function getGroupDescendantIds(groupId, childrenByParent) {
  const out = [];
  const seen = new Set([groupId]);
  const q = [...(childrenByParent.get(groupId) || [])];
  while (q.length) {
    const g = q.shift();
    if (!g || seen.has(g.id)) continue;
    seen.add(g.id);
    out.push(g.id);
    for (const k of childrenByParent.get(g.id) || []) q.push(k);
  }
  return out;
}

function getGroupBreadcrumb(groupId, byId) {
  const names = [];
  const seen = new Set();
  let cur = groupId;
  while (cur && byId.has(cur) && !seen.has(cur)) {
    seen.add(cur);
    const g = byId.get(cur);
    names.unshift(g.name || "Group");
    cur = (g.parent_id || "").trim();
  }
  return names.join(" › ");
}

function findInheritedGroupEffect(group, byId) {
  const seen = new Set([group.id]);
  let cur = (group.parent_id || "").trim();
  while (cur && byId.has(cur) && !seen.has(cur)) {
    seen.add(cur);
    const anc = byId.get(cur);
    if (hasCustomEffect(anc.effect)) return anc;
    cur = (anc.parent_id || "").trim();
  }
  return null;
}

function getGroupAncestorVisibility(group, byId) {
  let best = "public";
  const seen = new Set([group && group.id]);
  let cur = ((group && group.parent_id) || "").trim();
  while (cur && byId.has(cur) && !seen.has(cur)) {
    seen.add(cur);
    const anc = byId.get(cur);
    best = _maxVis(best, _normVis(anc.visibility, anc.private));
    if (best === "invisible") return "invisible";
    cur = (anc.parent_id || "").trim();
  }
  return best;
}

function hasPrivateGroupAncestor(group, byId) {
  return getGroupAncestorVisibility(group, byId) !== "public";
}

function _getGroupEffectiveVisibility(group, byId, lightMap) {
  const ownVis = _normVis(group.visibility, group.private);
  const parentVis = getGroupAncestorVisibility(group, byId);
  const members = (group.members || []).map((id) => lightMap && lightMap.get(id)).filter(Boolean);
  let membersVis = "public";
  if (members.length > 0 && members.every((m) => _normVis(m.visibility, m.isPrivate) !== "public")) {
    membersVis = members.every((m) => _normVis(m.visibility, m.isPrivate) === "invisible") ? "invisible" : "private";
  }
  return {
    ownVis,
    parentVis,
    membersVis,
    effectiveVis: _maxVis(ownVis, parentVis, membersVis),
  };
}

function _isGroupPrivateEffective(group, byId, lightMap) {
  return _getGroupEffectiveVisibility(group, byId, lightMap).effectiveVis !== "public";
}

function findInheritedGroupTransition(group, byId) {
  const seen = new Set([group.id]);
  let cur = (group.parent_id || "").trim();
  while (cur && byId.has(cur) && !seen.has(cur)) {
    seen.add(cur);
    const anc = byId.get(cur);
    if (hasCustomTransition(anc.transition)) return anc;
    cur = (anc.parent_id || "").trim();
  }
  return null;
}

window.toggleGroupCollapse = function (groupId, ev) {
  if (ev) {
    ev.preventDefault();
    ev.stopPropagation();
  }
  if (expandedGroupIds.has(groupId)) expandedGroupIds.delete(groupId);
  else expandedGroupIds.add(groupId);
  saveExpandedGroups();
  renderHomeGroups();
};

document.getElementById("btnToggleAllGroupsCollapse")?.addEventListener("click", () => {
  const groups = (appConfig && appConfig.groups) || [];
  const { childrenByParent } = buildGroupTreeMeta(groups);
  const lightMap = new Map(getAllHomeLights().map((l) => [l.id, l]));
  const expandable = groups.filter((g) => {
    const hasKids = (childrenByParent.get(g.id) || []).length > 0;
    return hasKids || _getDirectGroupLights(g, childrenByParent, lightMap).length > 0;
  });
  if (!expandable.length) return;
  const anyExpanded = expandable.some((g) => expandedGroupIds.has(g.id));
  if (anyExpanded) {
    expandedGroupIds.clear();
  } else {
    for (const g of expandable) expandedGroupIds.add(g.id);
  }
  saveExpandedGroups();
  renderHomeGroups();
});

let groupArrangeMode = false;
let _groupMoveInFlight = false;
let _groupDrag = null;
let _groupRenderDeferred = false;

function _getOrderedHomeTopEntries(roots, lightMap) {
  const rootById = new Map(roots.map((g) => [g.id, g]));
  const rawHomeLights = Array.isArray(appConfig?.home_lights) ? appConfig.home_lights : [];
  const validHomeLights = [];
  const hlSet = new Set();
  for (const lid of rawHomeLights) {
    if (lid && !hlSet.has(lid) && lightMap.has(lid)) {
      hlSet.add(lid);
      validHomeLights.push(lid);
    }
  }
  const rawOrder = Array.isArray(appConfig?.home_order) ? appConfig.home_order : [];
  const out = [];
  const seen = new Set();
  const pushKey = (k) => {
    if (!k || seen.has(k)) return;
    if (k.startsWith("group:")) {
      const g = rootById.get(k.slice(6));
      if (g) {
        seen.add(k);
        out.push({ kind: "group", key: k, g });
      }
    } else if (hlSet.has(k)) {
      const l = lightMap.get(k);
      if (l) {
        seen.add(k);
        out.push({ kind: "light", key: k, l });
      }
    }
  };
  for (const k of rawOrder) pushKey(k);
  for (const g of roots) pushKey(`group:${g.id}`);
  for (const lid of validHomeLights) pushKey(lid);
  return out;
}

function _canArrangeHome() {
  if (authRole === "guest") return false;
  const groups = (appConfig && appConfig.groups) || [];
  const allLights = getAllHomeLights();
  const lightMap = new Map(allLights.map((l) => [l.id, l]));
  const { roots } = buildGroupTreeMeta(groups);
  const topEntries = _getOrderedHomeTopEntries(roots, lightMap);
  if (topEntries.length >= 2 || groups.length >= 2) return true;
  if (groups.some((g) => (g.members || []).some((m) => lightMap.has(m)))) return true;
  return topEntries.some((e) => e.kind === "light");
}

function _syncGroupArrangeChrome(canArrangeOverride = null) {
  const canArrange = authRole !== "guest" && (canArrangeOverride !== null ? !!canArrangeOverride : _canArrangeHome());
  if (!canArrange && groupArrangeMode) {
    if (_groupDrag) _cancelGroupDrag();
    groupArrangeMode = false;
  }
  const btn = document.getElementById("btnArrangeGroups");
  const banner = document.getElementById("groupArrangeBanner");
  const grid = document.getElementById("homeGroupsGrid");
  if (btn) {
    btn.classList.toggle("hidden", !canArrange);
    btn.classList.toggle("btn-primary", groupArrangeMode);
    btn.classList.toggle("btn-subtle", !groupArrangeMode);
    btn.textContent = groupArrangeMode ? "Done Arranging" : "Arrange";
  }
  if (banner) banner.classList.toggle("hidden", !groupArrangeMode);
  if (grid) grid.classList.toggle("is-arranging-groups", groupArrangeMode);
}

function setGroupArrangeMode(on, { rerender = true } = {}) {
  const canArrange = _canArrangeHome();
  const next = !!on && canArrange;
  if (!next && _groupDrag) _cancelGroupDrag();
  if (groupArrangeMode === next) {
    _syncGroupArrangeChrome(canArrange);
    return;
  }
  const beforeRects = rerender ? _captureVisibleGroupRects() : null;
  groupArrangeMode = next;
  _syncGroupArrangeChrome(canArrange);
  if (rerender) {
    renderHomeGroups();
    _playGroupFlip(beforeRects);
  }
}

function _syncHomeLightsSettingsBadge() {
  const badge = document.getElementById("homeLightsCountBadge");
  if (!badge) return;
  const lightIds = new Set(getAllHomeLights().map((l) => l.id));
  const cur = (Array.isArray(appConfig?.home_lights) ? appConfig.home_lights : []).filter((id) => lightIds.has(id));
  badge.textContent = `${cur.length} SHOWN`;
  badge.className = cur.length > 0 ? "badge ok" : "badge";
}

function renderHomeGroups() {
  if (_groupDrag) {
    _groupRenderDeferred = true;
    return;
  }
  const grid = document.getElementById("homeGroupsGrid");
  const collapseAllBtn = document.getElementById("btnToggleAllGroupsCollapse");
  const allLightsBtn = document.getElementById("btnToggleHomeLightsView");
  if (!grid) return;
  const groups = (appConfig && appConfig.groups) || [];
  const allLights = getAllHomeLights();
  const { byId, childrenByParent, roots, depths, subtreeHeights } = buildGroupTreeMeta(groups);
  const lightMap = new Map(allLights.map((l) => [l.id, l]));
  const topEntries = _getOrderedHomeTopEntries(roots, lightMap);
  const canArrange =
    authRole !== "guest" &&
    (topEntries.length >= 2 ||
      groups.length >= 2 ||
      groups.some((g) => (g.members || []).some((m) => lightMap.has(m))) ||
      topEntries.some((e) => e.kind === "light"));
  _syncGroupArrangeChrome(canArrange);
  _syncHomeLightsSettingsBadge();
  const arranging = groupArrangeMode;
  if (allLightsBtn) {
    allLightsBtn.textContent = allLights.length ? `All Lights · ${allLights.length}` : "All Lights";
  }
  syncHomeLightsViewVisibility();
  if (!topEntries.length) {
    if (collapseAllBtn) collapseAllBtn.classList.add("hidden");
    delete grid.dataset.treeSig;
    grid.innerHTML = `<div class="muted">No groups or lights on Home yet — click <strong>+</strong> to add a group or single light, or open <strong>All Lights</strong>.</div>`;
    return;
  }

  const sibPosById = new Map();
  const indexSibs = (list) => {
    const len = list.length;
    for (let i = 0; i < len; i++) {
      sibPosById.set(list[i].id, { idx: i, len, prevId: i > 0 ? list[i - 1].id : "" });
    }
  };
  for (const list of childrenByParent.values()) indexSibs(list);
  // For root groups, use their position inside `topEntries` for up/down and nearest preceding root group for indent
  let lastRootGroupId = "";
  topEntries.forEach((entry, ti) => {
    if (entry.kind === "group") {
      sibPosById.set(entry.g.id, { idx: ti, len: topEntries.length, prevId: lastRootGroupId });
      lastRootGroupId = entry.g.id;
    }
  });

  const itemById = new Map();
  let expandableCount = 0;
  let anyExpanded = false;
  for (const g of groups) {
    const members = (g.members || []).map((id) => lightMap.get(id)).filter(Boolean);
    const rawAnyOn = members.length ? members.some((m) => m.power) : g.power !== false;
    const anyOn = _applyPendingPower(`group:${g.id}`, rawAnyOn);
    const bri = g.brightness ?? 255;
    const visMeta = _getGroupEffectiveVisibility(g, byId, lightMap);
    const ownVis = visMeta.ownVis;
    const parentVis = visMeta.parentVis;
    const effectiveVis = visMeta.effectiveVis;
    const parentPrivate = ownVis === "public" && parentVis !== "public";
    const allMembersPrivate = ownVis === "public" && parentVis === "public" && visMeta.membersVis !== "public";
    const isGuestLocked = authRole === "guest" && effectiveVis !== "public";
    const depth = depths.get(g.id) || 0;
    const children = childrenByParent.get(g.id) || [];
    const directLights = _getDirectGroupLights(g, childrenByParent, lightMap);
    const hasExpandable = children.length > 0 || directLights.length > 0;
    const expanded = hasExpandable && expandedGroupIds.has(g.id);
    if (hasExpandable) {
      expandableCount++;
      if (expanded) anyExpanded = true;
    }
    const sp = sibPosById.get(g.id) || { idx: 0, len: 1, prevId: "" };
    const subH = subtreeHeights.get(g.id) || 0;
    const canIndent = !!sp.prevId && (depths.get(sp.prevId) || 0) + 1 + subH < MAX_GROUP_NESTING_DEPTH;
    const canOutdent = depth > 0;
    const desc = (g.description || "").trim();
    const iconId = g.icon || "";
    const eff = _resolveEffectiveEffectForGroup(g, byId);
    const showLeafIds = _collectRecursiveShowLeafIds(g, byId, childrenByParent, lightMap);
    const inShow = showLeafIds.length > 0;
    const showSig = inShow ? (activeShowPaused ? "2" : "1") : "0";
    const arrSig = arranging ? `|1|${sp.idx}/${sp.len}|${canIndent ? 1 : 0}${canOutdent ? 1 : 0}|${members.length}` : "|0";
    const sig = `${g.name}|${iconId}|${desc}|${g.parent_id || ""}|${depth}|${children.length}|${directLights.length}|${ownVis}|${parentVis}|${effectiveVis}|${isGuestLocked ? 1 : 0}|${showSig}${arrSig}`;
    itemById.set(g.id, {
      g, members, directLights, anyOn, bri, desc, iconId, eff, inShow, showLeafIds,
      parentPrivate, allMembersPrivate, ownVis, parentVis, effectiveVis, isGuestLocked,
      depth, children, hasExpandable, expanded, sig,
      sibIdx: sp.idx, sibLen: sp.len, canIndent, canOutdent,
    });
  }

  if (collapseAllBtn) {
    collapseAllBtn.classList.toggle("hidden", expandableCount === 0);
    if (expandableCount > 0) {
      collapseAllBtn.textContent = anyExpanded ? "Collapse All" : "Expand All";
    }
  }

  const makeLightOpts = (l, { inGroup, isTopLevel, groupId, idx, len, parentGroupName, canIndent, indentGroupName }) => ({
    inGroup,
    isTopLevel,
    groupId,
    arrange: arranging
      ? { groupId, isTop: isTopLevel, idx, len, parentGroupName, canIndent, indentGroupName }
      : null,
  });

  const visibleItems = [];
  const visibleSubLights = [];
  const treeTokens = [];
  const collectVisibleGroup = (g) => {
    const it = itemById.get(g.id);
    if (!it) return;
    visibleItems.push(it);
    const dlIds = it.directLights.map((l) => l.id).join(";");
    treeTokens.push(`G:${g.id}@${it.depth}:${it.hasExpandable ? `${it.children.length}+${it.directLights.length}[${dlIds}]` : "l"}`);
    if (it.hasExpandable) {
      for (const c of it.children) collectVisibleGroup(c);
      const pName = g.parent_id ? (byId.get(g.parent_id)?.name || "") : "";
      const lastKid = it.children.length ? it.children[it.children.length - 1] : null;
      it.directLights.forEach((l, li) => {
        const opts = makeLightOpts(l, {
          inGroup: true,
          isTopLevel: false,
          groupId: g.id,
          idx: li,
          len: it.directLights.length,
          parentGroupName: pName,
          canIndent: !!lastKid,
          indentGroupName: lastKid ? lastKid.name : "",
        });
        visibleSubLights.push({ l, sig: _lightTileSig(l, opts) });
      });
    }
  };
  let prevTopGroup = null;
  topEntries.forEach((entry, ti) => {
    if (entry.kind === "group") {
      collectVisibleGroup(entry.g);
      prevTopGroup = entry.g;
    } else {
      treeTokens.push(`L:${entry.l.id}`);
      const opts = makeLightOpts(entry.l, {
        inGroup: false,
        isTopLevel: true,
        groupId: "",
        idx: ti,
        len: topEntries.length,
        parentGroupName: "",
        canIndent: !!prevTopGroup,
        indentGroupName: prevTopGroup ? prevTopGroup.name : "",
      });
      visibleSubLights.push({ l: entry.l, sig: _lightTileSig(entry.l, opts) });
    }
  });
  const treeSig = (arranging ? "A:" : "N:") + treeTokens.join(",");

  // Fast-path: patch switches, sliders, and colors in place across all depths so transitions never snap
  const existingGroups = Array.from(grid.querySelectorAll('.group-tile[data-group-id]'));
  const existingLights = Array.from(grid.querySelectorAll('.hue-light-row[data-light-id]'));
  if (
    grid.dataset.treeSig === treeSig &&
    existingGroups.length === visibleItems.length &&
    existingLights.length === visibleSubLights.length &&
    visibleItems.every((it, idx) => existingGroups[idx].dataset.groupId === it.g.id && existingGroups[idx].dataset.tileSig === it.sig) &&
    visibleSubLights.every((sl, idx) => existingLights[idx].dataset.lightId === sl.l.id && existingLights[idx].dataset.tileSig === sl.sig)
  ) {
    visibleItems.forEach((it, idx) => {
      const tile = existingGroups[idx];
      if (it.hasExpandable) {
        const branch = tile.closest(`.group-tree-branch[data-branch-id="${CSS.escape(it.g.id)}"]`);
        if (branch) {
          branch.classList.toggle("is-expanded", it.expanded);
          branch.classList.toggle("is-collapsed", !it.expanded);
        }
        tile.classList.toggle("is-branch-head", it.expanded);
        const cBtn = tile.querySelector(":scope > .hue-row > .group-collapse-btn");
        if (cBtn && cBtn.classList.contains("is-expanded") !== it.expanded) {
          cBtn.classList.toggle("is-expanded", it.expanded);
          cBtn.setAttribute("aria-expanded", it.expanded ? "true" : "false");
          const expHint = `${it.expanded ? "Collapse" : "Expand"} (${it.children.length ? `${it.children.length} sub-group${it.children.length === 1 ? "" : "s"}` : ""}${it.children.length && it.directLights.length ? ", " : ""}${it.directLights.length ? `${it.directLights.length} light${it.directLights.length === 1 ? "" : "s"}` : ""})`;
          cBtn.title = expHint;
          cBtn.setAttribute("aria-label", expHint);
        }
      }
      const cb = tile.querySelector('.power-switch input[type="checkbox"]');
      if (cb) {
        if (cb.checked !== it.anyOn) cb.checked = it.anyOn;
        cb.disabled = !!it.isGuestLocked;
      }
      const gRng = tile.querySelector('.strip-tile-bri input[type="range"]');
      if (gRng) gRng.disabled = !!it.isGuestLocked;
      tile.classList.toggle("is-on", it.anyOn);
      tile.classList.toggle("is-off", !it.anyOn);
      tile.classList.toggle("is-guest-locked", !!it.isGuestLocked);
      const fade = _trackPowerFade(`group:${it.g.id}`, it.anyOn, it.bri, _resolveGroupFadeMs(it.g, it.anyOn, byId));
      _paintTileFadeState(tile, fade, it.anyOn, it.bri, document.getElementById(`gbri-${it.g.id}`));
      const showCtx = it.inShow ? { leafIds: it.showLeafIds, spaceKey: `group:${it.g.id}` } : null;
      const cState = _computeCardColorState(it.eff, it.anyOn || !!fade, it.bri, showCtx);
      _applyCardVarsToEl(tile, cState.vars, it.anyOn, cState.anim, !!fade);
    });
    visibleSubLights.forEach((sl, idx) => _patchLightRowInPlace(existingLights[idx], sl.l));
    return;
  }

  const nowRebuild = performance.now();
  for (const it of visibleItems) {
    _trackPowerFade(`group:${it.g.id}`, it.anyOn, it.bri, _resolveGroupFadeMs(it.g, it.anyOn, byId), { now: nowRebuild });
  }
  for (const sl of visibleSubLights) {
    _trackPowerFade(sl.l.id, !!sl.l.power, sl.l.brightness ?? 255, _resolveLightFadeMs(sl.l, !!sl.l.power), { now: nowRebuild });
  }

  const ti = window.TetraIcons;
  const chevronHtml = ti ? ti.chevronSvg() : "&#9662;";

  const renderTile = (it, isBranchHead) => {
    const {
      g, members, directLights, anyOn, bri, desc, iconId, eff, inShow, showLeafIds,
      parentPrivate, allMembersPrivate, ownVis, parentVis, effectiveVis, isGuestLocked,
      depth, children, hasExpandable, expanded, sig,
      sibIdx, sibLen, canIndent, canOutdent,
    } = it;
    const fade = _getActivePowerFade(`group:${g.id}`);
    const shownBri = fade ? fade.shownBri : (anyOn ? bri : 0);
    const showCtx = inShow ? { leafIds: showLeafIds, spaceKey: `group:${g.id}` } : null;
    const cState = _computeCardColorState(eff, anyOn || !!fade, bri, showCtx);
    const fadeCardCss = fade
      ? `--fade-dur-ms:${Math.max(16, Math.round(fade.remMs))}ms;${isGuestLocked ? "" : `opacity:${(0.72 + 0.28 * fade.frac).toFixed(3)};`}`
      : "";
    const baseVarsCss = anyOn ? _cardAccentVarsToInlineStyle(cState.vars, cState.anim) : "";
    const styleAttr = (baseVarsCss || fadeCardCss) ? ` style="${esc(baseVarsCss + fadeCardCss)}"` : "";
    const bgOpacityCss = fade && !isGuestLocked ? `;opacity:${fade.frac.toFixed(3)}` : "";
    const bgStyleAttr = _cardBgInlineStyle(cState, bgOpacityCss);
    const iconSvg = ti
      ? ti.renderIconSvg(iconId, { name: g.name, kind: "group", autoType: g.auto_type })
      : "";
    const expHint = `${expanded ? "Collapse" : "Expand"} (${children.length ? `${children.length} sub-group${children.length === 1 ? "" : "s"}` : ""}${children.length && directLights.length ? ", " : ""}${directLights.length ? `${directLights.length} light${directLights.length === 1 ? "" : "s"}` : ""})`;
    const collapseBtn = hasExpandable
      ? `<button type="button" class="group-collapse-btn ${expanded ? "is-expanded" : ""}" title="${esc(expHint)}" aria-label="${esc(expHint)}" aria-expanded="${expanded ? "true" : "false"}" onclick="toggleGroupCollapse('${esc(g.id)}', event)">${chevronHtml}</button>`
      : `<span class="group-collapse-spacer" aria-hidden="true"></span>`;

    const visCls = effectiveVis === "invisible" ? "is-invisible-tile" : effectiveVis === "private" ? "is-private-tile" : "";
    const extraCls = [
      anyOn ? "is-on" : "is-off",
      fade ? "is-fading" : "",
      isGuestLocked ? "is-guest-locked" : "",
      inShow ? "is-in-show" : "",
      inShow && activeShowPaused ? "is-show-paused" : "",
      cState.anim ? "has-show-anim" : "",
      visCls,
      isBranchHead ? "is-branch-head" : "",
      depth > 0 ? "is-sub-tile" : "",
    ].filter(Boolean).join(" ");
    const privTitle = effectiveVis === "invisible"
      ? (ownVis === "invisible" ? "Admin only — hidden from Guest Mode" : parentVis === "invisible" ? "Inherited from invisible parent group" : "All lights in this group are invisible (admin only)")
      : isGuestLocked
      ? "Private group — visible only (cannot be controlled in Guest Mode)"
      : ownVis === "private"
      ? "Visible read-only in Guest Mode"
      : parentPrivate
      ? "Inherited from private parent group"
      : "All lights in this group are private (read-only in Guest Mode)";
    const privBadge = _visBadgeHtml(effectiveVis, { title: privTitle });
    const showBadge = inShow ? _renderShowMiniPill() : "";
    const disAttr = isGuestLocked ? " disabled" : "";

    const cardTitle = arranging
      ? "Drag handle to reorder or nest, or use arrows"
      : isGuestLocked
      ? "Private group — read-only in Guest Mode"
      : (authRole === "guest" ? "Click to edit group effect" : "Click to edit group effect & settings");
    const dragHandleHtml = arranging
      ? `<button type="button" class="group-drag-handle" data-drag-group="${esc(g.id)}" title="Drag to reorder or nest" aria-label="Drag ${esc(g.name)}"><svg width="14" height="14" viewBox="0 0 14 14" fill="currentColor" aria-hidden="true"><circle cx="4.5" cy="3" r="1.2"/><circle cx="9.5" cy="3" r="1.2"/><circle cx="4.5" cy="7" r="1.2"/><circle cx="9.5" cy="7" r="1.2"/><circle cx="4.5" cy="11" r="1.2"/><circle cx="9.5" cy="11" r="1.2"/></svg></button>`
      : "";
    const arrangeCountHtml = arranging
      ? `<span class="group-arrange-count">${members.length} light${members.length === 1 ? "" : "s"}</span>`
      : "";
    const rightControlsHtml = arranging
      ? `<div class="group-arrange-actions">
            <button type="button" class="group-arrange-btn" title="Move up" aria-label="Move ${esc(g.name)} up" ${sibIdx <= 0 ? "disabled" : ""} onclick="moveGroupStep('${esc(g.id)}', 'up', event)">&#8593;</button>
            <button type="button" class="group-arrange-btn" title="Move down" aria-label="Move ${esc(g.name)} down" ${sibIdx >= sibLen - 1 ? "disabled" : ""} onclick="moveGroupStep('${esc(g.id)}', 'down', event)">&#8595;</button>
            <button type="button" class="group-arrange-btn" title="Move out of parent" aria-label="Move ${esc(g.name)} out" ${!canOutdent ? "disabled" : ""} onclick="moveGroupStep('${esc(g.id)}', 'outdent', event)">&#8592;</button>
            <button type="button" class="group-arrange-btn" title="Nest inside previous group" aria-label="Nest ${esc(g.name)} inside previous group" ${!canIndent ? "disabled" : ""} onclick="moveGroupStep('${esc(g.id)}', 'indent', event)">&#8594;</button>
          </div>`
      : `<div class="strip-tile-bri">
            <input type="range" min="0" max="255" value="${shownBri}" style="--bri-pct:${_briPctStr(shownBri)}"${disAttr} oninput="homeBriGroup('${esc(g.id)}', +this.value, false)" onchange="homeBriGroup('${esc(g.id)}', +this.value, true)" />
            <strong id="gbri-${esc(g.id)}">${pct(shownBri)}</strong>
          </div>
          <div class="hue-actions">
            <label class="power-switch">
              <input type="checkbox" ${anyOn ? "checked" : ""}${disAttr} onchange="homeToggleGroup('${esc(g.id)}', this.checked)" />
              <span class="power-slider"></span>
            </label>
          </div>`;
    return `
      <div class="strip-tile hue-card group-tile ${extraCls}" data-group-id="${esc(g.id)}" data-depth="${depth}" data-tile-sig="${esc(sig)}" title="${cardTitle}"${styleAttr}>
        <div class="hue-card-bg" aria-hidden="true"${bgStyleAttr}></div>
        <div class="hue-row">
          ${dragHandleHtml}
          ${collapseBtn}
          <span class="hue-icon-badge" aria-hidden="true">${iconSvg}</span>
          <div class="hue-title-wrap">
            <div class="hue-name-row">
              <span class="hue-name">${esc(g.name)}</span>
              ${arrangeCountHtml}
              ${privBadge}
              ${showBadge}
            </div>
          </div>
          ${rightControlsHtml}
        </div>
        ${!arranging && desc ? `<div class="hue-desc-line" title="${esc(desc)}">${esc(desc)}</div>` : ""}
      </div>`;
  };

  const renderNode = (g) => {
    const it = itemById.get(g.id);
    if (!it) return "";
    if (it.hasExpandable) {
      const subGroupHtml = it.children.map(renderNode).join("");
      const pName = g.parent_id ? (byId.get(g.parent_id)?.name || "") : "";
      const lastKid = it.children.length ? it.children[it.children.length - 1] : null;
      const subLightHtml = it.directLights
        .map((l, li) =>
          renderHueLightRow(
            l,
            makeLightOpts(l, {
              inGroup: true,
              isTopLevel: false,
              groupId: g.id,
              idx: li,
              len: it.directLights.length,
              parentGroupName: pName,
              canIndent: !!lastKid,
              indentGroupName: lastKid ? lastKid.name : "",
            })
          )
        )
        .join("");
      return `
        <div class="group-tree-branch ${it.expanded ? "is-expanded" : "is-collapsed"} ${it.depth >= 5 ? "is-deep" : ""}" data-branch-id="${esc(g.id)}" data-depth="${it.depth}">
          ${renderTile(it, it.expanded)}
          <div class="group-children-wrap">
            <div class="group-children-inner">
              <div class="group-children-list">
                ${subGroupHtml}
                ${subLightHtml}
              </div>
            </div>
          </div>
        </div>`;
    }
    return renderTile(it, false);
  };

  let renderPrevTopGroup = null;
  const topHtml = topEntries
    .map((entry, ti) => {
      if (entry.kind === "group") {
        renderPrevTopGroup = entry.g;
        return renderNode(entry.g);
      }
      return renderHueLightRow(
        entry.l,
        makeLightOpts(entry.l, {
          inGroup: false,
          isTopLevel: true,
          groupId: "",
          idx: ti,
          len: topEntries.length,
          parentGroupName: "",
          canIndent: !!renderPrevTopGroup,
          indentGroupName: renderPrevTopGroup ? renderPrevTopGroup.name : "",
        })
      );
    })
    .join("");
  const rootDropHtml = arranging
    ? `<div id="groupRootDropzone" class="group-root-dropzone hidden">Drop here to move to top level</div>`
    : "";
  grid.dataset.treeSig = treeSig;
  grid.innerHTML = topHtml + rootDropHtml;
}

function _flipKeyForCard(el) {
  if (el.dataset.groupId) return `g:${el.dataset.groupId}`;
  if (el.dataset.lightId) return `l:${el.dataset.arrangeGroup || ""}:${el.dataset.lightId}`;
  return "";
}

function _captureVisibleGroupRects() {
  if (_prefersReducedMotion()) return null;
  const grid = document.getElementById("homeGroupsGrid");
  if (!grid) return null;
  const map = new Map();
  for (const el of grid.querySelectorAll('.group-tile[data-group-id], .hue-light-row[data-light-id]')) {
    if (_isInCollapsedGroupBranch(el)) continue;
    const key = _flipKeyForCard(el);
    if (!key) continue;
    const r = el.getBoundingClientRect();
    if (r.width > 0 && r.height > 0) {
      map.set(key, { left: r.left, top: r.top });
    }
  }
  return map;
}

function _playGroupFlip(beforeRects) {
  if (!beforeRects || !beforeRects.size || _prefersReducedMotion()) return;
  const grid = document.getElementById("homeGroupsGrid");
  if (!grid) return;
  const moved = [];
  for (const el of grid.querySelectorAll('.group-tile[data-group-id], .hue-light-row[data-light-id]')) {
    if (_isInCollapsedGroupBranch(el)) continue;
    const key = _flipKeyForCard(el);
    const prev = key ? beforeRects.get(key) : null;
    if (!prev) continue;
    const cur = el.getBoundingClientRect();
    const dx = prev.left - cur.left;
    const dy = prev.top - cur.top;
    if (Math.abs(dx) >= 1 || Math.abs(dy) >= 1) {
      el.style.transition = "none";
      el.style.transform = `translate3d(${dx}px, ${dy}px, 0)`;
      moved.push(el);
    }
  }
  if (!moved.length) return;
  void grid.offsetHeight;
  requestAnimationFrame(() => {
    for (const el of moved) {
      el.style.transition = "transform 0.24s cubic-bezier(0.22, 1, 0.36, 1)";
      el.style.transform = "";
      const clear = () => {
        el.style.transition = "";
        el.removeEventListener("transitionend", onEnd);
      };
      const onEnd = (ev) => {
        if (ev.target === el && ev.propertyName === "transform") clear();
      };
      el.addEventListener("transitionend", onEnd);
      setTimeout(clear, 300);
    }
  });
}

function _expandGroupAncestorsInUi(parentId, byId) {
  if (!parentId) return;
  let cur = parentId;
  let changed = false;
  const seen = new Set();
  while (cur && !seen.has(cur)) {
    seen.add(cur);
    if (!expandedGroupIds.has(cur)) {
      expandedGroupIds.add(cur);
      changed = true;
    }
    const anc = byId.get(cur);
    cur = anc ? (anc.parent_id || "").trim() : "";
  }
  if (changed) saveExpandedGroups();
}

async function commitGroupMove(groupId, targetParentId, targetIndex, opts = {}) {
  if (_groupMoveInFlight) return;
  const groups = (appConfig && appConfig.groups) || [];
  const { byId, childrenByParent, roots } = buildGroupTreeMeta(groups);
  const grp = byId.get(groupId);
  if (!grp) return;
  const oldParentId = (grp.parent_id || "").trim();
  const nextParentId = (targetParentId || "").trim();
  const parent = nextParentId ? byId.get(nextParentId) || null : null;
  if (nextParentId && !parent) return;

  const targetHomeIndex = opts && opts.targetHomeIndex != null ? opts.targetHomeIndex : null;
  const curSibs = (oldParentId ? childrenByParent.get(oldParentId) : roots) || [];
  const curIdx = curSibs.findIndex((g) => g.id === groupId);
  const postSibs = ((nextParentId ? childrenByParent.get(nextParentId) : roots) || []).filter((g) => g.id !== groupId);
  const normIdx = targetIndex < 0 || targetIndex >= postSibs.length ? postSibs.length : Math.max(0, targetIndex);
  if (nextParentId === oldParentId && normIdx === curIdx && targetHomeIndex === null) return;

  let expandAncestors = false;
  if (parent) {
    const pSet = new Set(parent.members || []);
    const missing = (grp.members || []).filter((m) => !pSet.has(m));
    if (missing.length > 0) {
      const ok = confirm(
        `"${parent.name}" does not include ${missing.length} light${missing.length === 1 ? "" : "s"} from "${grp.name}".\n\nClick OK to move "${grp.name}" inside "${parent.name}" and add those lights to "${parent.name}" (and any parent groups above it), or Cancel to leave it where it is.`
      );
      if (!ok) return;
      expandAncestors = true;
    }
  }

  _groupMoveInFlight = true;
  try {
    const body = {
      group_id: groupId,
      parent_id: nextParentId,
      target_index: normIdx,
      expand_ancestors: expandAncestors,
    };
    if (nextParentId === "" && targetHomeIndex !== null) {
      body.target_home_index = targetHomeIndex;
    }
    const res = await api("/api/groups/move", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    const beforeRects = _captureVisibleGroupRects();
    if (appConfig) {
      if (Array.isArray(res.groups)) appConfig.groups = res.groups;
      if (Array.isArray(res.home_lights)) appConfig.home_lights = res.home_lights;
      if (Array.isArray(res.home_order)) appConfig.home_order = res.home_order;
    }
    if (nextParentId) {
      const updatedMeta = buildGroupTreeMeta((appConfig && appConfig.groups) || []);
      _expandGroupAncestorsInUi(nextParentId, updatedMeta.byId);
    }
    renderHomeGroups();
    _playGroupFlip(beforeRects);
    if (nextParentId !== oldParentId) {
      toast(
        parent
          ? `Moved "${grp.name}" inside "${parent.name}"`
          : `Moved "${grp.name}" to top level`
      );
    }
  } catch (err) {
    toast("Move group failed: " + err.message);
    await loadConfig();
  } finally {
    _groupMoveInFlight = false;
  }
}

async function commitLightMove(lightId, sourceGroupId, targetGroupId, targetIndex) {
  if (_groupMoveInFlight || !lightId) return;
  const srcId = (sourceGroupId || "").trim();
  const dstId = (targetGroupId || "").trim();
  const allLights = getAllHomeLights();
  const lightMap = new Map(allLights.map((l) => [l.id, l]));
  const lObj = lightMap.get(lightId);
  const groups = (appConfig && appConfig.groups) || [];
  const { byId, childrenByParent, roots } = buildGroupTreeMeta(groups);
  const dstGrp = dstId ? byId.get(dstId) || null : null;

  // Quick no-op guard for same-container move
  if (srcId === dstId) {
    if (!srcId) {
      const top = _getOrderedHomeTopEntries(roots, lightMap);
      const curIdx = top.findIndex((e) => e.kind === "light" && e.l.id === lightId);
      const postLen = top.length - (curIdx >= 0 ? 1 : 0);
      const norm = targetIndex < 0 || targetIndex >= postLen ? postLen : Math.max(0, targetIndex);
      if (curIdx >= 0 && norm === curIdx) return;
    } else if (dstGrp) {
      const direct = _getDirectGroupLights(dstGrp, childrenByParent, lightMap);
      const curIdx = direct.findIndex((l) => l.id === lightId);
      const postLen = direct.length - (curIdx >= 0 ? 1 : 0);
      const norm = targetIndex < 0 || targetIndex >= postLen ? postLen : Math.max(0, targetIndex);
      if (curIdx >= 0 && norm === curIdx) return;
    }
  }

  _groupMoveInFlight = true;
  try {
    const res = await api("/api/lights/move", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        light_id: lightId,
        source_group_id: srcId,
        target_group_id: dstId,
        target_index: targetIndex,
      }),
    });
    const beforeRects = _captureVisibleGroupRects();
    if (appConfig) {
      if (Array.isArray(res.groups)) appConfig.groups = res.groups;
      if (Array.isArray(res.home_lights)) appConfig.home_lights = res.home_lights;
      if (Array.isArray(res.home_order)) appConfig.home_order = res.home_order;
    }
    if (dstId) {
      const updatedMeta = buildGroupTreeMeta((appConfig && appConfig.groups) || []);
      _expandGroupAncestorsInUi(dstId, updatedMeta.byId);
    }
    renderHomeGroups();
    _playGroupFlip(beforeRects);
    if (srcId !== dstId) {
      const lname = lObj ? lObj.name : "Light";
      const expCount = Array.isArray(res.expanded_ancestors) ? res.expanded_ancestors.length : 0;
      const expNote = expCount > 0 ? ` (+${expCount} parent group${expCount === 1 ? "" : "s"})` : "";
      toast(
        dstGrp
          ? `Moved "${lname}" into "${dstGrp.name}"${expNote}`
          : `Moved "${lname}" to top level`
      );
    }
  } catch (err) {
    toast("Move light failed: " + err.message);
    await loadConfig();
  } finally {
    _groupMoveInFlight = false;
  }
}

window.moveGroupStep = function (groupId, dir, ev) {
  if (ev) {
    ev.preventDefault();
    ev.stopPropagation();
  }
  const groups = (appConfig && appConfig.groups) || [];
  const { byId, childrenByParent, roots, depths, subtreeHeights } = buildGroupTreeMeta(groups);
  const grp = byId.get(groupId);
  if (!grp) return;
  const pid = (grp.parent_id || "").trim();
  if (!pid) {
    const lightMap = new Map(getAllHomeLights().map((l) => [l.id, l]));
    const top = _getOrderedHomeTopEntries(roots, lightMap);
    const tIdx = top.findIndex((e) => e.kind === "group" && e.g.id === groupId);
    if (tIdx < 0) return;
    if (dir === "up" && tIdx > 0) {
      commitGroupMove(groupId, "", -1, { targetHomeIndex: tIdx - 1 });
    } else if (dir === "down" && tIdx < top.length - 1) {
      commitGroupMove(groupId, "", -1, { targetHomeIndex: tIdx + 1 });
    } else if (dir === "indent") {
      let prevGrp = null;
      for (let i = tIdx - 1; i >= 0; i--) {
        if (top[i].kind === "group") { prevGrp = top[i].g; break; }
      }
      if (prevGrp) {
        const subH = subtreeHeights.get(groupId) || 0;
        if ((depths.get(prevGrp.id) || 0) + 1 + subH < MAX_GROUP_NESTING_DEPTH) {
          commitGroupMove(groupId, prevGrp.id, -1);
        }
      }
    }
    return;
  }
  const sibs = childrenByParent.get(pid) || [];
  const idx = sibs.findIndex((g) => g.id === groupId);
  if (idx < 0) return;

  if (dir === "up" && idx > 0) {
    commitGroupMove(groupId, pid, idx - 1);
  } else if (dir === "down" && idx < sibs.length - 1) {
    commitGroupMove(groupId, pid, idx + 1);
  } else if (dir === "outdent" && pid) {
    const parent = byId.get(pid);
    const gpId = parent ? (parent.parent_id || "").trim() : "";
    if (!gpId) {
      const lightMap = new Map(getAllHomeLights().map((l) => [l.id, l]));
      const top = _getOrderedHomeTopEntries(roots, lightMap);
      const pTopIdx = top.findIndex((e) => e.kind === "group" && e.g.id === pid);
      commitGroupMove(groupId, "", -1, { targetHomeIndex: pTopIdx >= 0 ? pTopIdx + 1 : -1 });
    } else {
      const gpSibs = childrenByParent.get(gpId) || [];
      const pIdx = gpSibs.findIndex((g) => g.id === pid);
      commitGroupMove(groupId, gpId, pIdx >= 0 ? pIdx + 1 : -1);
    }
  } else if (dir === "indent" && idx > 0) {
    const prev = sibs[idx - 1];
    const subH = subtreeHeights.get(groupId) || 0;
    if ((depths.get(prev.id) || 0) + 1 + subH < MAX_GROUP_NESTING_DEPTH) {
      commitGroupMove(groupId, prev.id, -1);
    }
  }
};

window.moveLightStep = function (lightId, sourceGroupId, dir, ev) {
  if (ev) {
    ev.preventDefault();
    ev.stopPropagation();
  }
  const srcId = (sourceGroupId || "").trim();
  const groups = (appConfig && appConfig.groups) || [];
  const { byId, childrenByParent, roots } = buildGroupTreeMeta(groups);
  const lightMap = new Map(getAllHomeLights().map((l) => [l.id, l]));

  if (!srcId) {
    const top = _getOrderedHomeTopEntries(roots, lightMap);
    const tIdx = top.findIndex((e) => e.kind === "light" && e.l.id === lightId);
    if (tIdx < 0) return;
    if (dir === "up" && tIdx > 0) {
      commitLightMove(lightId, "", "", tIdx - 1);
    } else if (dir === "down" && tIdx < top.length - 1) {
      commitLightMove(lightId, "", "", tIdx + 1);
    } else if (dir === "indent") {
      for (let i = tIdx - 1; i >= 0; i--) {
        if (top[i].kind === "group") {
          commitLightMove(lightId, "", top[i].g.id, -1);
          break;
        }
      }
    }
    return;
  }

  const grp = byId.get(srcId);
  if (!grp) return;
  const direct = _getDirectGroupLights(grp, childrenByParent, lightMap);
  const idx = direct.findIndex((l) => l.id === lightId);
  if (dir === "up" && idx > 0) {
    commitLightMove(lightId, srcId, srcId, idx - 1);
  } else if (dir === "down" && idx >= 0 && idx < direct.length - 1) {
    commitLightMove(lightId, srcId, srcId, idx + 1);
  } else if (dir === "outdent") {
    const pid = (grp.parent_id || "").trim();
    if (pid) {
      commitLightMove(lightId, srcId, pid, -1);
    } else {
      const top = _getOrderedHomeTopEntries(roots, lightMap);
      const gTopIdx = top.findIndex((e) => e.kind === "group" && e.g.id === srcId);
      commitLightMove(lightId, srcId, "", gTopIdx >= 0 ? gTopIdx + 1 : -1);
    }
  } else if (dir === "indent") {
    const kids = childrenByParent.get(srcId) || [];
    if (kids.length) {
      commitLightMove(lightId, srcId, kids[kids.length - 1].id, -1);
    }
  }
};

window.removeHomeTopLight = async function (lightId, ev) {
  if (ev) {
    ev.preventDefault();
    ev.stopPropagation();
  }
  if (!lightId || _groupMoveInFlight) return;
  _groupMoveInFlight = true;
  try {
    const beforeRects = _captureVisibleGroupRects();
    const res = await api("/api/home/lights", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ action: "remove", light_ids: [lightId] }),
    });
    if (appConfig) {
      if (Array.isArray(res.home_lights)) appConfig.home_lights = res.home_lights;
      if (Array.isArray(res.home_order)) appConfig.home_order = res.home_order;
      appConfig.home_lights_initialized = true;
    }
    renderHomeGroups();
    _playGroupFlip(beforeRects);
  } catch (err) {
    toast("Remove light failed: " + err.message);
  } finally {
    _groupMoveInFlight = false;
  }
};

function _clearGroupDropIndicators() {
  const grid = document.getElementById("homeGroupsGrid");
  if (!grid) return;
  grid.querySelectorAll(".drop-before, .drop-after, .drop-after-first, .drop-inside").forEach((el) => {
    el.classList.remove("drop-before", "drop-after", "drop-after-first", "drop-inside");
  });
  document.getElementById("groupRootDropzone")?.classList.remove("is-active");
}

function _cleanupGroupDragDom() {
  const d = _groupDrag;
  if (!d) return;
  if (d.scrollRaf) cancelAnimationFrame(d.scrollRaf);
  _clearGroupDropIndicators();
  d.sourceEl?.classList.remove("is-drag-source");
  d.ghostEl?.remove();
  document.getElementById("groupRootDropzone")?.classList.add("hidden");
  window.removeEventListener("pointermove", _onGroupDragMove);
  window.removeEventListener("pointerup", _onGroupDragUp);
  window.removeEventListener("pointercancel", _onGroupDragCancel);
  window.removeEventListener("keydown", _onGroupDragKey);
  _groupDrag = null;
  if (_groupRenderDeferred) {
    _groupRenderDeferred = false;
    renderHomeGroups();
  }
}

function _cancelGroupDrag() {
  _cleanupGroupDragDom();
}

function _updateGroupDragTarget(clientY) {
  const d = _groupDrag;
  if (!d || !d.active) return;
  _clearGroupDropIndicators();
  d.target = null;
  let hint = "Drop to place";

  const rootZone = document.getElementById("groupRootDropzone");
  if (rootZone && !rootZone.classList.contains("hidden")) {
    const rr = rootZone.getBoundingClientRect();
    if (clientY >= rr.top - 10 && clientY <= rr.bottom + 36) {
      rootZone.classList.add("is-active");
      d.target = d.dragKind === "light"
        ? { targetGroupId: "", index: -1 }
        : { parentId: "", index: -1, targetHomeIndex: -1 };
      hint = "Top level (end)";
      if (d.hintEl) d.hintEl.textContent = hint;
      return;
    }
  }

  const grid = document.getElementById("homeGroupsGrid");
  if (!grid) return;

  const postTopIdx = (refKey, dragKey) => {
    const list = d.topEntries.filter((e) => e.key !== dragKey);
    return list.findIndex((e) => e.key === refKey);
  };

  if (d.dragKind === "light") {
    const tiles = Array.from(grid.querySelectorAll('.group-tile[data-group-id], .hue-light-row[data-light-id]')).filter(
      (el) => el !== d.sourceEl && !_isInCollapsedGroupBranch(el)
    );
    if (!tiles.length) return;
    let chosen = null;
    let bestDist = Infinity;
    for (const el of tiles) {
      const r = el.getBoundingClientRect();
      if (r.height <= 0) continue;
      const dist = clientY < r.top ? r.top - clientY : (clientY > r.bottom ? clientY - r.bottom : 0);
      if (dist < bestDist) {
        bestDist = dist;
        chosen = { el, r };
        if (dist === 0) break;
      }
    }
    if (!chosen || bestDist > 42) {
      if (d.hintEl) d.hintEl.textContent = "";
      return;
    }
    const { el, r } = chosen;
    const rel = (clientY - r.top) / Math.max(1, r.height);
    const dragTopKey = d.sourceGroupId ? "" : d.lightId;

    if (el.dataset.groupId) {
      const tid = el.dataset.groupId;
      const tGrp = d.meta.byId.get(tid);
      if (!tGrp) return;
      const isRoot = !(tGrp.parent_id || "").trim();
      const hasVisibleKids = expandedGroupIds.has(tid) && (
        (d.meta.childrenByParent.get(tid) || []).length > 0 ||
        _getDirectGroupLights(tGrp, d.meta.childrenByParent, d.lightMap).length > 0
      );
      if (isRoot && rel < 0.22) {
        const idx = postTopIdx(`group:${tid}`, dragTopKey);
        if (idx >= 0) {
          el.classList.add("drop-before");
          d.target = { targetGroupId: "", index: idx };
          hint = `Above ${tGrp.name} (top level)`;
        }
      } else if (isRoot && !hasVisibleKids && rel > 0.78) {
        const idx = postTopIdx(`group:${tid}`, dragTopKey);
        if (idx >= 0) {
          el.classList.add("drop-after");
          d.target = { targetGroupId: "", index: idx + 1 };
          hint = `Below ${tGrp.name} (top level)`;
        }
      } else if (hasVisibleKids && rel > 0.78) {
        el.classList.add("drop-after-first");
        d.target = { targetGroupId: tid, index: 0 };
        hint = `Top of ${tGrp.name}`;
      } else {
        el.classList.add("drop-inside");
        d.target = { targetGroupId: tid, index: -1 };
        hint = `Inside ${tGrp.name}`;
      }
    } else if (el.dataset.lightId) {
      const tlid = el.dataset.lightId;
      const tgid = (el.dataset.arrangeGroup || "").trim();
      const tLight = d.lightMap.get(tlid);
      const tName = tLight ? tLight.name : "light";
      const above = rel < 0.5;
      if (!tgid) {
        const idx = postTopIdx(tlid, dragTopKey);
        if (idx >= 0) {
          el.classList.add(above ? "drop-before" : "drop-after");
          d.target = { targetGroupId: "", index: above ? idx : idx + 1 };
          hint = `${above ? "Above" : "Below"} ${tName} (top level)`;
        }
      } else {
        const tGrp = d.meta.byId.get(tgid);
        if (tGrp) {
          const direct = _getDirectGroupLights(tGrp, d.meta.childrenByParent, d.lightMap)
            .filter((l) => !(d.sourceGroupId === tgid && l.id === d.lightId));
          const idx = direct.findIndex((l) => l.id === tlid);
          if (idx >= 0) {
            el.classList.add(above ? "drop-before" : "drop-after");
            d.target = { targetGroupId: tgid, index: above ? idx : idx + 1 };
            hint = `${above ? "Above" : "Below"} ${tName}`;
          }
        }
      }
    }
    if (d.hintEl) d.hintEl.textContent = d.target ? hint : "";
    return;
  }

  const tiles = Array.from(grid.querySelectorAll('.group-tile[data-group-id], .hue-light-row[data-top-light="1"]')).filter(
    (el) => !(el.dataset.groupId && d.blockedIds.has(el.dataset.groupId)) && !_isInCollapsedGroupBranch(el)
  );
  if (!tiles.length) return;

  let chosen = null;
  let bestDist = Infinity;
  for (const el of tiles) {
    const r = el.getBoundingClientRect();
    if (r.height <= 0) continue;
    const dist = clientY < r.top ? r.top - clientY : (clientY > r.bottom ? clientY - r.bottom : 0);
    if (dist < bestDist) {
      bestDist = dist;
      chosen = { el, r };
      if (dist === 0) break;
    }
  }
  if (!chosen || bestDist > 42) {
    if (d.hintEl) d.hintEl.textContent = "";
    return;
  }

  const { el, r } = chosen;
  const rel = (clientY - r.top) / Math.max(1, r.height);
  if (el.dataset.lightId && el.dataset.topLight === "1") {
    const tlid = el.dataset.lightId;
    const tLight = d.lightMap.get(tlid);
    const tName = tLight ? tLight.name : "light";
    const above = rel < 0.5;
    const hIdx = postTopIdx(tlid, `group:${d.groupId}`);
    if (hIdx >= 0) {
      el.classList.add(above ? "drop-before" : "drop-after");
      d.target = { parentId: "", index: -1, targetHomeIndex: above ? hIdx : hIdx + 1 };
      hint = `${above ? "Above" : "Below"} ${tName} (top level)`;
    }
    if (d.hintEl) d.hintEl.textContent = d.target ? hint : "";
    return;
  }

  const tid = el.dataset.groupId;
  const tGrp = d.meta.byId.get(tid);
  if (!tGrp) return;
  const tParent = (tGrp.parent_id || "").trim();
  const tDepth = d.meta.depths.get(tid) || 0;
  const tParentDepth = tParent ? (d.meta.depths.get(tParent) || 0) : -1;
  const canSibling = tParentDepth + 1 + d.subH < MAX_GROUP_NESTING_DEPTH;
  const canNest = tDepth + 1 + d.subH < MAX_GROUP_NESTING_DEPTH;

  const postSibIdx = (pid, refId) => {
    const list = ((pid ? d.meta.childrenByParent.get(pid) : d.meta.roots) || []).filter((g) => g.id !== d.groupId);
    return list.findIndex((g) => g.id === refId);
  };
  const hasVisibleKids =
    expandedGroupIds.has(tid) &&
    (d.meta.childrenByParent.get(tid) || []).some((c) => !d.blockedIds.has(c.id));

  if (canSibling && rel < (canNest ? 0.28 : 0.5)) {
    const idx = postSibIdx(tParent, tid);
    if (idx >= 0) {
      el.classList.add("drop-before");
      const hIdx = !tParent ? postTopIdx(`group:${tid}`, `group:${d.groupId}`) : null;
      d.target = { parentId: tParent, index: idx, targetHomeIndex: hIdx != null && hIdx >= 0 ? hIdx : null };
      hint = `Above ${tGrp.name}`;
    }
  } else if (canNest && (rel <= 0.72 || !canSibling)) {
    el.classList.add("drop-inside");
    d.target = { parentId: tid, index: -1 };
    hint = `Inside ${tGrp.name}`;
  } else if (canNest && hasVisibleKids) {
    el.classList.add("drop-after-first");
    d.target = { parentId: tid, index: 0 };
    hint = `First sub-group of ${tGrp.name}`;
  } else if (canSibling) {
    const idx = postSibIdx(tParent, tid);
    if (idx >= 0) {
      el.classList.add("drop-after");
      const hIdx = !tParent ? postTopIdx(`group:${tid}`, `group:${d.groupId}`) : null;
      d.target = { parentId: tParent, index: idx + 1, targetHomeIndex: hIdx != null && hIdx >= 0 ? hIdx + 1 : null };
      hint = `Below ${tGrp.name}`;
    }
  }
  if (d.hintEl) d.hintEl.textContent = d.target ? hint : "Too deeply nested";
}

function _tickGroupDragScroll() {
  const d = _groupDrag;
  if (!d || !d.active) return;
  const margin = 64;
  let dy = 0;
  if (d.lastY < margin) dy = -Math.ceil(((margin - d.lastY) / margin) * 14);
  else if (d.lastY > window.innerHeight - margin) dy = Math.ceil(((d.lastY - (window.innerHeight - margin)) / margin) * 14);
  if (dy !== 0) {
    window.scrollBy(0, dy);
    _updateGroupDragTarget(d.lastY);
  }
  d.scrollRaf = requestAnimationFrame(_tickGroupDragScroll);
}

function _onGroupDragMove(ev) {
  const d = _groupDrag;
  if (!d || ev.pointerId !== d.pointerId) return;
  d.lastX = ev.clientX;
  d.lastY = ev.clientY;
  if (!d.active) {
    if (Math.hypot(ev.clientX - d.startX, ev.clientY - d.startY) < 4) return;
    d.active = true;
    d.sourceEl?.classList.add("is-drag-source");
    const ghost = document.createElement("div");
    ghost.className = "group-drag-ghost";
    ghost.innerHTML = `<span>${esc(d.label)}</span><span class="group-drag-ghost-hint"></span>`;
    document.body.appendChild(ghost);
    d.ghostEl = ghost;
    d.hintEl = ghost.querySelector(".group-drag-ghost-hint");
    if (d.hasParent || d.topEntries.length > 1) {
      document.getElementById("groupRootDropzone")?.classList.remove("hidden");
    }
    d.scrollRaf = requestAnimationFrame(_tickGroupDragScroll);
  }
  if (d.ghostEl) {
    d.ghostEl.style.left = `${ev.clientX}px`;
    d.ghostEl.style.top = `${ev.clientY}px`;
  }
  _updateGroupDragTarget(ev.clientY);
}

function _onGroupDragUp(ev) {
  const d = _groupDrag;
  if (!d || ev.pointerId !== d.pointerId) return;
  const target = d.active ? d.target : null;
  const dragKind = d.dragKind;
  const gid = d.groupId;
  const lid = d.lightId;
  const srcGid = d.sourceGroupId;
  _cleanupGroupDragDom();
  if (target) {
    if (dragKind === "light") {
      commitLightMove(lid, srcGid, target.targetGroupId, target.index);
    } else {
      commitGroupMove(gid, target.parentId, target.index, {
        targetHomeIndex: target.targetHomeIndex != null ? target.targetHomeIndex : null,
      });
    }
  }
}

function _onGroupDragCancel(ev) {
  const d = _groupDrag;
  if (!d || (ev && ev.pointerId !== d.pointerId)) return;
  _cleanupGroupDragDom();
}

function _onGroupDragKey(ev) {
  if (ev.key === "Escape") _cleanupGroupDragDom();
}

document.getElementById("homeGroupsGrid")?.addEventListener(
  "pointerdown",
  (ev) => {
    if (!groupArrangeMode || _groupMoveInFlight) return;
    if (ev.button != null && ev.button !== 0) return;
    const handle = ev.target && ev.target.closest ? ev.target.closest(".group-drag-handle") : null;
    if (!handle) return;
    const gid = (handle.dataset.dragGroup || "").trim();
    const lid = (handle.dataset.dragLight || "").trim();
    const groups = (appConfig && appConfig.groups) || [];
    const meta = buildGroupTreeMeta(groups);
    const lightMap = new Map(getAllHomeLights().map((l) => [l.id, l]));
    const topEntries = _getOrderedHomeTopEntries(meta.roots, lightMap);

    if (lid) {
      const lObj = lightMap.get(lid);
      if (!lObj) return;
      const srcGid = (handle.dataset.dragSrcGroup || "").trim();
      ev.preventDefault();
      ev.stopPropagation();
      try { handle.setPointerCapture(ev.pointerId); } catch {}
      const tile = handle.closest(".hue-light-row");
      _groupDrag = {
        dragKind: "light",
        pointerId: ev.pointerId,
        lightId: lid,
        sourceGroupId: srcGid,
        label: lObj.name || "Light",
        hasParent: !!srcGid,
        startX: ev.clientX,
        startY: ev.clientY,
        lastX: ev.clientX,
        lastY: ev.clientY,
        active: false,
        meta,
        lightMap,
        topEntries,
        blockedIds: new Set(),
        subH: 0,
        sourceEl: tile,
        ghostEl: null,
        hintEl: null,
        target: null,
        scrollRaf: 0,
      };
    } else {
      const grp = meta.byId.get(gid);
      if (!grp) return;
      ev.preventDefault();
      ev.stopPropagation();
      try { handle.setPointerCapture(ev.pointerId); } catch {}
      const tile = handle.closest(".group-tile");
      const branch = tile?.closest(`.group-tree-branch[data-branch-id="${CSS.escape(gid)}"]`);
      _groupDrag = {
        dragKind: "group",
        pointerId: ev.pointerId,
        groupId: gid,
        label: grp.name || "Group",
        hasParent: !!(grp.parent_id || "").trim(),
        startX: ev.clientX,
        startY: ev.clientY,
        lastX: ev.clientX,
        lastY: ev.clientY,
        active: false,
        meta,
        lightMap,
        topEntries,
        blockedIds: new Set([gid, ...getGroupDescendantIds(gid, meta.childrenByParent)]),
        subH: meta.subtreeHeights.get(gid) || 0,
        sourceEl: branch || tile,
        ghostEl: null,
        hintEl: null,
        target: null,
        scrollRaf: 0,
      };
    }
    window.addEventListener("pointermove", _onGroupDragMove, { passive: true });
    window.addEventListener("pointerup", _onGroupDragUp);
    window.addEventListener("pointercancel", _onGroupDragCancel);
    window.addEventListener("keydown", _onGroupDragKey);
  },
  { passive: false }
);

document.getElementById("btnArrangeGroups")?.addEventListener("click", () => setGroupArrangeMode(!groupArrangeMode));
document.getElementById("btnArrangeGroupsDone")?.addEventListener("click", () => setGroupArrangeMode(false));

function _closeHomeAddMenu() {
  document.getElementById("homeAddMenu")?.classList.add("hidden");
  document.getElementById("btnHomeAdd")?.setAttribute("aria-expanded", "false");
}

document.getElementById("btnHomeAdd")?.addEventListener("click", (e) => {
  e.stopPropagation();
  const menu = document.getElementById("homeAddMenu");
  if (!menu) return;
  const open = menu.classList.toggle("hidden") === false;
  document.getElementById("btnHomeAdd")?.setAttribute("aria-expanded", open ? "true" : "false");
});
document.addEventListener("click", (e) => {
  const wrap = document.getElementById("homeAddMenuWrap");
  if (wrap && !wrap.contains(e.target)) _closeHomeAddMenu();
});
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") _closeHomeAddMenu();
});
document.getElementById("btnHomeAddGroup")?.addEventListener("click", () => {
  _closeHomeAddMenu();
  openGroupEditor(null, "");
});
document.getElementById("btnHomeAddLight")?.addEventListener("click", () => {
  _closeHomeAddMenu();
  openAddHomeLightModal();
});
document.getElementById("btnHomeAddVirtualStrip")?.addEventListener("click", () => {
  _closeHomeAddMenu();
  openVirtualStripEditor("");
});

let _homeLightDraft = new Set();
function _renderAddHomeLightList() {
  const wrap = document.getElementById("addHomeLightList");
  const cntEl = document.getElementById("addHomeLightCount");
  if (!wrap) return;
  const q = (document.getElementById("addHomeLightSearch")?.value || "").trim().toLowerCase();
  const lights = getAllHomeLights();
  const groupedSet = new Set();
  for (const g of (appConfig && appConfig.groups) || []) {
    for (const m of g.members || []) groupedSet.add(m);
  }
  const filtered = q
    ? lights.filter((l) => (l.name || "").toLowerCase().includes(q) || (l.parent || "").toLowerCase().includes(q))
    : lights;
  const strips = filtered.filter((l) => !l.pluginId);
  const pluginMods = window.TetraPlugins ? window.TetraPlugins.getEnabledModules() : [];
  const renderSection = (title, items) => {
    if (!items.length) return "";
    return `
      <div>
        <div class="member-cat-title">${esc(title)}</div>
        <div class="member-grid">
          ${items
            .map((l) => {
              const sel = _homeLightDraft.has(l.id);
              const inGrp = groupedSet.has(l.id);
              return `
                <label class="member-check-card ${sel ? "selected" : ""}">
                  <input type="checkbox" ${sel ? "checked" : ""} data-hlid="${esc(l.id)}" onchange="toggleHomeLightDraft(this.dataset.hlid, this.checked)" />
                  <span class="member-check-meta">
                    <span class="member-check-name">${esc(l.name)}${l.isPrivate ? " " + _visBadgeHtml(l.visibility, { mini: false }) : ""}${l.disabled ? ` <span class="badge badge-disabled">Disabled</span>` : ""}${inGrp ? ` <span class="badge" style="font-size:0.65rem; opacity:0.75;">In group</span>` : ""}</span>
                    <span class="member-check-sub">${esc(l.parent)}</span>
                  </span>
                </label>`;
            })
            .join("")}
        </div>
      </div>`;
  };
  let html = renderSection("LED Strips & Zones", strips);
  for (const mod of pluginMods) {
    html += renderSection(mod.pickerTitle || mod.name || mod.id, filtered.filter((l) => l.pluginId === mod.id));
  }
  wrap.innerHTML = html || `<div class="muted">${q ? "No lights match your filter." : "No lights configured yet."}</div>`;
  if (cntEl) cntEl.textContent = `${_homeLightDraft.size} selected`;
}

window.toggleHomeLightDraft = function (id, checked) {
  if (checked) _homeLightDraft.add(id);
  else _homeLightDraft.delete(id);
  const cb = document.querySelector(`#addHomeLightList input[data-hlid="${_cssEsc(id)}"]`);
  cb?.closest(".member-check-card")?.classList.toggle("selected", !!checked);
  const cntEl = document.getElementById("addHomeLightCount");
  if (cntEl) cntEl.textContent = `${_homeLightDraft.size} selected`;
};

window.openAddHomeLightModal = function () {
  const validIds = new Set(getAllHomeLights().map((l) => l.id));
  _homeLightDraft = new Set(
    (Array.isArray(appConfig?.home_lights) ? appConfig.home_lights : []).filter((id) => validIds.has(id))
  );
  const searchEl = document.getElementById("addHomeLightSearch");
  if (searchEl) searchEl.value = "";
  _renderAddHomeLightList();
  document.getElementById("addHomeLightModal")?.classList.remove("hidden");
  setTimeout(() => searchEl?.focus(), 30);
};

document.getElementById("addHomeLightSearch")?.addEventListener("input", _renderAddHomeLightList);
document.getElementById("btnAddHomeLightAll")?.addEventListener("click", () => {
  _homeLightDraft = new Set(getAllHomeLights().map((l) => l.id));
  _renderAddHomeLightList();
});
document.getElementById("btnAddHomeLightNone")?.addEventListener("click", () => {
  _homeLightDraft.clear();
  _renderAddHomeLightList();
});
document.getElementById("btnAddHomeLightUngrouped")?.addEventListener("click", () => {
  const groupedSet = new Set();
  for (const g of (appConfig && appConfig.groups) || []) {
    for (const m of g.members || []) groupedSet.add(m);
  }
  _homeLightDraft = new Set(getAllHomeLights().filter((l) => !groupedSet.has(l.id)).map((l) => l.id));
  _renderAddHomeLightList();
});
document.getElementById("btnSaveAddHomeLights")?.addEventListener("click", async () => {
  // Preserve existing order for retained lights, append newly added lights in getAllHomeLights() order
  const existing = Array.isArray(appConfig?.home_lights) ? appConfig.home_lights : [];
  const ordered = existing.filter((id) => _homeLightDraft.has(id));
  const seen = new Set(ordered);
  for (const l of getAllHomeLights()) {
    if (_homeLightDraft.has(l.id) && !seen.has(l.id)) {
      ordered.push(l.id);
      seen.add(l.id);
    }
  }
  try {
    const res = await api("/api/home/lights", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ action: "set", light_ids: ordered }),
    });
    if (appConfig) {
      if (Array.isArray(res.home_lights)) appConfig.home_lights = res.home_lights;
      if (Array.isArray(res.home_order)) appConfig.home_order = res.home_order;
      appConfig.home_lights_initialized = true;
    }
    closeModal("addHomeLightModal");
    renderHomeGroups();
    toast(`Updated Home standalone lights (${ordered.length} shown)`);
  } catch (err) {
    toast("Save failed: " + err.message);
  }
});

let groupDraftMembers = new Set();
let groupExpandAncestors = false;
let _groupPrevParentId = "";

function getSelectedParentGroupObj() {
  const pid = (document.getElementById("groupParentId")?.value || "").trim();
  if (!pid) return null;
  return ((appConfig && appConfig.groups) || []).find((g) => g.id === pid) || null;
}

function getAllowedGroupPickerLights() {
  const all = getAllHomeLights();
  const parent = getSelectedParentGroupObj();
  if (!parent) return all;
  const allowed = new Set(parent.members || []);
  if (groupExpandAncestors) {
    for (const m of groupDraftMembers) allowed.add(m);
  }
  return all.filter((l) => allowed.has(l.id));
}

function updateGroupPruneHint() {
  const hint = document.getElementById("groupPruneHint");
  if (!hint) return;
  const id = (document.getElementById("groupId")?.value || "").trim();
  if (!id) {
    hint.classList.add("hidden");
    return;
  }
  const groups = (appConfig && appConfig.groups) || [];
  const { byId, childrenByParent } = buildGroupTreeMeta(groups);
  const descIds = getGroupDescendantIds(id, childrenByParent);
  if (!descIds.length) {
    hint.classList.add("hidden");
    return;
  }
  let affectedGroups = 0;
  const droppedLights = new Set();
  for (const did of descIds) {
    const dg = byId.get(did);
    if (!dg) continue;
    let touched = false;
    for (const m of dg.members || []) {
      if (!groupDraftMembers.has(m)) {
        droppedLights.add(m);
        touched = true;
      }
    }
    if (touched) affectedGroups += 1;
  }
  if (affectedGroups > 0) {
    hint.textContent = `Removing ${droppedLights.size} light${droppedLights.size === 1 ? "" : "s"} will also remove ${droppedLights.size === 1 ? "it" : "them"} from ${affectedGroups} nested sub-group${affectedGroups === 1 ? "" : "s"} (sub-groups must remain subsets of their parent).`;
    hint.classList.remove("hidden");
  } else {
    hint.classList.add("hidden");
  }
}

function renderGroupMembersPicker() {
  const wrap = document.getElementById("groupMembersPicker");
  const countEl = document.getElementById("groupSelCount");
  const quickEl = document.getElementById("groupPluginQuickBtns");
  const scopeHint = document.getElementById("groupParentScopeHint");
  if (!wrap) return;
  const parent = getSelectedParentGroupObj();
  if (parent && !groupExpandAncestors) {
    const allowed = new Set(parent.members || []);
    for (const m of Array.from(groupDraftMembers)) {
      if (!allowed.has(m)) groupDraftMembers.delete(m);
    }
  }
  const lights = getAllowedGroupPickerLights();
  if (scopeHint) {
    if (parent) {
      const { byId } = buildGroupTreeMeta((appConfig && appConfig.groups) || []);
      const path = getGroupBreadcrumb(parent.id, byId);
      const pSet = new Set(parent.members || []);
      const extraCnt = groupExpandAncestors ? Array.from(groupDraftMembers).filter((m) => !pSet.has(m)).length : 0;
      scopeHint.textContent = extraCnt > 0
        ? `Saving will also add ${extraCnt} missing light${extraCnt === 1 ? "" : "s"} to "${path}" (and its parents) so nothing is removed.`
        : `Scoped to the ${lights.length} light${lights.length === 1 ? "" : "s"} in "${path}" (sibling sub-groups may overlap).`;
      scopeHint.classList.remove("hidden");
    } else {
      scopeHint.classList.add("hidden");
    }
  }
  const strips = lights.filter((l) => !l.pluginId);
  const pluginMods = window.TetraPlugins ? window.TetraPlugins.getEnabledModules() : [];
  if (countEl) countEl.textContent = String(groupDraftMembers.size);
  if (quickEl) {
    quickEl.innerHTML = pluginMods
      .filter((m) => m.quickSelectLabel && lights.some((l) => l.pluginId === m.id))
      .map(
        (m) =>
          `<button type="button" class="btn btn-sm" onclick="groupSelectHelper('plugin:${esc(m.id)}')">${esc(m.quickSelectLabel)}</button>`
      )
      .join("");
  }

  const renderSection = (title, items) => {
    if (!items.length) return "";
    return `
      <div>
        <div class="member-cat-title">${esc(title)}</div>
        <div class="member-grid">
          ${items
            .map((l) => {
              const sel = groupDraftMembers.has(l.id);
              return `
                <label class="member-check-card ${sel ? "selected" : ""}">
                  <input type="checkbox" ${sel ? "checked" : ""} onchange="toggleGroupMember('${esc(l.id)}', this.checked)" />
                  <span class="member-check-meta">
                    <span class="member-check-name">${esc(l.name)}${l.isPrivate ? " " + _visBadgeHtml(l.visibility, { mini: false }) : ""}</span>
                    <span class="member-check-sub">${esc(l.parent)}</span>
                  </span>
                </label>`;
            })
            .join("")}
        </div>
      </div>`;
  };

  let html = renderSection("LED Strips & Zones", strips);
  for (const mod of pluginMods) {
    const pLights = lights.filter((l) => l.pluginId === mod.id);
    html += renderSection(mod.pickerTitle || mod.name || mod.id, pLights);
  }
  wrap.innerHTML = html || (parent
    ? `<div class="muted">Parent group "${esc(parent.name)}" currently has no lights. Add lights to it first.</div>`
    : `<div class="muted">No lights configured yet.</div>`);
  updateGroupPruneHint();
}

document.getElementById("groupParentId")?.addEventListener("change", (e) => {
  const sel = e.target;
  const parent = getSelectedParentGroupObj();
  groupExpandAncestors = false;
  if (parent && groupDraftMembers.size > 0) {
    const allowed = new Set(parent.members || []);
    const missing = Array.from(groupDraftMembers).filter((m) => !allowed.has(m));
    if (missing.length > 0) {
      const ok = confirm(
        `"${parent.name}" does not include ${missing.length} light${missing.length === 1 ? "" : "s"} currently in this group.\n\nClick OK to keep all lights and automatically add them to "${parent.name}" (and any parent groups above it), or Cancel to keep the previous parent.`
      );
      if (ok) {
        groupExpandAncestors = true;
      } else {
        sel.value = _groupPrevParentId || "";
        return;
      }
    }
  }
  _groupPrevParentId = (sel.value || "").trim();
  _refreshGroupModalVisibilityUi();
  renderGroupMembersPicker();
});

function _refreshGroupModalVisibilityUi() {
  const hiddenEl = document.getElementById("groupVisibility");
  const ownVis = _normVis(hiddenEl?.value, false);
  const parent = getSelectedParentGroupObj();
  const { byId } = buildGroupTreeMeta((appConfig && appConfig.groups) || []);
  const minVis = parent ? _maxVis(_normVis(parent.visibility, parent.private), getGroupAncestorVisibility(parent, byId)) : "public";
  const inheritNote = minVis !== "public" && parent ? `Inherited minimum (${minVis}) from "${parent.name}".` : "";
  _syncVisibilityPills("groupVisibilityPills", ownVis, minVis, document.getElementById("groupVisibilityHint"), inheritNote);
}
document.querySelectorAll("#groupVisibilityPills .pill[data-vis]").forEach((pill) => {
  pill.addEventListener("click", () => {
    if (pill.disabled) return;
    const hiddenEl = document.getElementById("groupVisibility");
    if (hiddenEl) hiddenEl.value = pill.dataset.vis || "public";
    _refreshGroupModalVisibilityUi();
  });
});

window.toggleGroupMember = function (id, checked) {
  if (checked) groupDraftMembers.add(id);
  else groupDraftMembers.delete(id);
  renderGroupMembersPicker();
};

window.groupSelectHelper = function (mode) {
  const lights = getAllowedGroupPickerLights();
  if (mode === "none") {
    groupDraftMembers.clear();
  } else if (mode === "all") {
    groupDraftMembers = new Set(lights.map((l) => l.id));
  } else if (mode === "strips") {
    for (const l of lights) {
      if (!l.pluginId) groupDraftMembers.add(l.id);
    }
  } else if (mode.startsWith("plugin:")) {
    const pid = mode.slice(7);
    for (const l of lights) {
      if (l.pluginId === pid) groupDraftMembers.add(l.id);
    }
  }
  renderGroupMembersPicker();
};

window.openGroupEditor = function (groupId, defaultParentId = "") {
  const groups = (appConfig && appConfig.groups) || [];
  const { byId, childrenByParent, roots, depths, subtreeHeights } = buildGroupTreeMeta(groups);
  const existing = groupId ? byId.get(groupId) || null : null;
  const blockedIds = existing ? new Set([existing.id, ...getGroupDescendantIds(existing.id, childrenByParent)]) : new Set();
  const subHeight = existing ? (subtreeHeights.get(existing.id) || 0) : 0;

  const parentSel = document.getElementById("groupParentId");
  if (parentSel) {
    const opts = [`<option value="">None (Top-level group)</option>`];
    const addOpt = (g) => {
      if (!g || blockedIds.has(g.id)) return;
      const d = depths.get(g.id) || 0;
      const tooDeep = d + 1 + subHeight >= MAX_GROUP_NESTING_DEPTH;
      const indent = d > 0 ? "— ".repeat(d) : "";
      const cnt = (g.members || []).length;
      opts.push(
        `<option value="${esc(g.id)}" ${tooDeep ? "disabled" : ""}>${esc(indent + g.name)} (${cnt} light${cnt === 1 ? "" : "s"})${tooDeep ? " · max depth" : ""}</option>`
      );
      for (const k of childrenByParent.get(g.id) || []) addOpt(k);
    };
    for (const r of roots) addOpt(r);
    parentSel.innerHTML = opts.join("");
    const wantParent = existing ? (existing.parent_id || "") : (defaultParentId || "");
    parentSel.value = wantParent && byId.has(wantParent) && !blockedIds.has(wantParent) ? wantParent : "";
    _groupPrevParentId = (parentSel.value || "").trim();
  }
  groupExpandAncestors = false;

  const chosenParent = getSelectedParentGroupObj();
  document.getElementById("groupModalTitle").textContent = existing
    ? `Edit Group · ${existing.name}`
    : chosenParent
    ? `New Sub-Group · ${chosenParent.name}`
    : "New Light Group";
  document.getElementById("groupId").value = existing ? existing.id : "";
  document.getElementById("groupName").value = existing ? existing.name : "";
  const grpDescEl = document.getElementById("groupDescription");
  if (grpDescEl) grpDescEl.value = existing ? (existing.description || "") : "";
  const grpIconEl = document.getElementById("groupIcon");
  const curIcon = existing ? (existing.icon || "") : "";
  if (grpIconEl) grpIconEl.value = curIcon;
  window.TetraIcons?.renderIconPicker(
    document.getElementById("groupIconPicker"),
    curIcon,
    (chosen) => {
      if (grpIconEl) grpIconEl.value = chosen;
    },
    { name: existing ? existing.name : "", kind: "group", autoType: existing ? existing.auto_type || "" : "" }
  );
  document.getElementById("groupAutoHint")?.classList.toggle("hidden", !(existing && existing.auto_type));
  const grpVisEl = document.getElementById("groupVisibility");
  if (grpVisEl) grpVisEl.value = existing ? _normVis(existing.visibility, existing.private) : "public";
  _refreshGroupModalVisibilityUi();
  groupDraftMembers = new Set(existing ? existing.members || [] : []);
  document.getElementById("btnDeleteGroup").classList.toggle("hidden", !existing);

  const descCount = existing ? getGroupDescendantIds(existing.id, childrenByParent).length : 0;
  const cascWrap = document.getElementById("groupDeleteCascadeWrap");
  const cascCb = document.getElementById("groupDeleteCascade");
  const cascLbl = document.getElementById("groupDeleteCascadeLabel");
  if (cascWrap && cascCb && cascLbl) {
    cascCb.checked = false;
    cascWrap.classList.toggle("hidden", !existing || descCount === 0);
    cascLbl.textContent = `Delete ${descCount} sub-group${descCount === 1 ? "" : "s"} too`;
  }

  renderGroupMembersPicker();
  document.getElementById("groupModal").classList.remove("hidden");
  setTimeout(() => document.getElementById("groupName").focus(), 30);
};

document.getElementById("groupForm")?.addEventListener("submit", async (e) => {
  e.preventDefault();
  const id = document.getElementById("groupId").value.trim();
  const name = document.getElementById("groupName").value.trim();
  const parent_id = (document.getElementById("groupParentId")?.value || "").trim();
  if (!name) return;
  const existing = id ? ((appConfig && appConfig.groups) || []).find((g) => g.id === id) : null;
  if (existing) {
    const groups = (appConfig && appConfig.groups) || [];
    const { byId, childrenByParent } = buildGroupTreeMeta(groups);
    let affectedGroups = 0;
    const droppedLights = new Set();
    for (const did of getGroupDescendantIds(existing.id, childrenByParent)) {
      const dg = byId.get(did);
      if (!dg) continue;
      let touched = false;
      for (const m of dg.members || []) {
        if (!groupDraftMembers.has(m)) {
          droppedLights.add(m);
          touched = true;
        }
      }
      if (touched) affectedGroups++;
    }
    if (affectedGroups > 0 && droppedLights.size > 0) {
      if (
        !confirm(
          `Saving "${name}" will also remove ${droppedLights.size} light${droppedLights.size === 1 ? "" : "s"} from ${affectedGroups} nested sub-group${affectedGroups === 1 ? "" : "s"}. Continue?`
        )
      ) {
        return;
      }
    }
  }
  const payload = {
    id,
    name,
    description: (document.getElementById("groupDescription")?.value || "").trim(),
    icon: (document.getElementById("groupIcon")?.value || "").trim(),
    parent_id,
    members: Array.from(groupDraftMembers),
    power: existing ? existing.power : true,
    brightness: existing ? existing.brightness : 255,
    effect: existing ? existing.effect || null : null,
    transition: existing ? existing.transition || null : null,
    private: _normVis(document.getElementById("groupVisibility")?.value, false) !== "public",
    visibility: _normVis(document.getElementById("groupVisibility")?.value, false),
    auto_type: existing ? existing.auto_type || "" : "",
  };
  try {
    const url = groupExpandAncestors && parent_id ? "/api/groups?expand_ancestors=true" : "/api/groups";
    const res = await api(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    if (parent_id) {
      const { byId } = buildGroupTreeMeta((appConfig && appConfig.groups) || []);
      let cur = parent_id;
      let changedExp = false;
      const seen = new Set();
      while (cur && !seen.has(cur)) {
        seen.add(cur);
        if (!expandedGroupIds.has(cur)) {
          expandedGroupIds.add(cur);
          changedExp = true;
        }
        const anc = byId.get(cur);
        cur = anc ? (anc.parent_id || "").trim() : "";
      }
      if (changedExp) saveExpandedGroups();
    }
    closeModal("groupModal");
    await loadConfig();
    if (authRole !== "guest") loadAutoGroupsStatus();
    const prunedN = Array.isArray(res.pruned_descendants) ? res.pruned_descendants.length : 0;
    const prunedSuffix = prunedN > 0 ? ` (updated ${prunedN} sub-group${prunedN === 1 ? "" : "s"})` : "";
    toast((existing ? `Saved group "${name}"` : `Created group "${name}"`) + prunedSuffix);
  } catch (err) {
    toast("Save group failed: " + err.message);
  }
});

async function deleteGroupById(id, { cascade = false, modalToClose = "", confirmAlways = false } = {}) {
  const gid = (id || "").trim();
  if (!gid) return false;
  const groups = (appConfig && appConfig.groups) || [];
  const { byId, childrenByParent } = buildGroupTreeMeta(groups);
  const existing = byId.get(gid);
  const descIds = getGroupDescendantIds(gid, childrenByParent);
  const descCount = descIds.length;
  const doCascade = descCount > 0 && !!cascade;
  if (descCount > 0) {
    const msg = doCascade
      ? `Delete "${existing?.name || "this group"}" AND its ${descCount} nested sub-group${descCount === 1 ? "" : "s"}?`
      : `Delete "${existing?.name || "this group"}"? Its ${descCount} sub-group${descCount === 1 ? "" : "s"} will be kept and moved up one level.`;
    if (!confirm(msg)) return false;
  } else if (confirmAlways) {
    if (!confirm(`Delete group "${existing?.name || "this group"}"? Individual lights will not be removed.`)) {
      return false;
    }
  }
  try {
    if (_effMetaDebounceTimer) {
      clearTimeout(_effMetaDebounceTimer);
      _effMetaDebounceTimer = null;
    }
    if (effModalDirty) effModalDirty.meta = false;
    const metaDisp = _liveDispatchers.get(`effGroupMeta:${gid}`);
    if (metaDisp) {
      if (metaDisp.timer) clearTimeout(metaDisp.timer);
      metaDisp.hasPending = false;
      _liveDispatchers.delete(`effGroupMeta:${gid}`);
    }
    await api(`/api/groups/${encodeURIComponent(gid)}?cascade=${doCascade ? "true" : "false"}`, { method: "DELETE" });
    const removedIds = doCascade ? [gid, ...descIds] : [gid];
    let expChanged = false;
    for (const rid of removedIds) {
      if (expandedGroupIds.delete(rid)) expChanged = true;
    }
    if (expChanged) saveExpandedGroups();
    if (modalToClose) closeModal(modalToClose);
    await loadConfig();
    if (authRole !== "guest") loadAutoGroupsStatus();
    toast(
      existing && existing.auto_type
        ? `Deleted auto group "${existing.name}" (regenerate anytime in Settings)`
        : doCascade
        ? `Deleted "${existing?.name || "group"}" and ${descCount} sub-group${descCount === 1 ? "" : "s"}`
        : descCount > 0
        ? `Deleted "${existing?.name || "group"}" (sub-groups moved up)`
        : "Group deleted"
    );
    return true;
  } catch (err) {
    toast("Delete group failed: " + err.message);
    return false;
  }
}

document.getElementById("btnDeleteGroup")?.addEventListener("click", async () => {
  const id = document.getElementById("groupId").value.trim();
  const cascade = !!document.getElementById("groupDeleteCascade")?.checked;
  await deleteGroupById(id, { cascade, modalToClose: "groupModal" });
});

async function loadAutoGroupsStatus() {
  if (authRole === "guest") return;
  const badge = document.getElementById("autoGroupsBadge");
  const activeEl = document.getElementById("autoGroupsActiveList");
  const disWrap = document.getElementById("autoGroupsDismissedWrap");
  const disEl = document.getElementById("autoGroupsDismissedList");
  const delAllBtn = document.getElementById("btnDeleteAllAutoGroups");
  if (!activeEl) return;
  try {
    const data = await api("/api/groups/auto/status");
    const active = data.active || [];
    const dismissed = data.dismissed || [];
    if (badge) {
      if (data.total_available === 0) {
        badge.textContent = "NO LIGHTS YET";
        badge.className = "badge";
      } else if (dismissed.length > 0) {
        badge.textContent = `${active.length} ACTIVE · ${dismissed.length} DELETED`;
        badge.className = "badge";
      } else {
        badge.textContent = `${active.length} ACTIVE`;
        badge.className = "badge ok";
      }
    }
    if (delAllBtn) delAllBtn.disabled = active.length === 0;
    if (active.length) {
      activeEl.innerHTML = active
        .map(
          (g) => `
          <span class="badge" style="display:inline-flex; align-items:center; gap:6px; padding:4px 8px; font-size:0.78rem; background:rgba(56,228,255,0.1); border:1px solid rgba(56,228,255,0.28); color:var(--text);">
            <span>${esc(g.name)}</span>
            <span class="muted" style="font-size:0.72rem;">(${g.member_count})</span>
            <button type="button" title="Delete this automatic group" data-gid="${esc(g.id)}" data-gname="${esc(g.name)}" onclick="deleteAutoGroupFromSettings(this.dataset.gid, this.dataset.gname)" style="background:none; border:none; color:var(--muted); cursor:pointer; padding:0 2px; font-size:0.9rem; line-height:1;">&times;</button>
          </span>`
        )
        .join("");
    } else if (data.total_available === 0) {
      activeEl.innerHTML = `<span class="muted" style="font-size:0.8rem;">Add LED nodes, Hue bulbs, or Kasa lights to auto-generate light-type groups.</span>`;
    } else {
      activeEl.innerHTML = `<span class="muted" style="font-size:0.8rem;">All automatic groups are currently deleted. Click <strong>Regenerate Auto Groups</strong> to restore them.</span>`;
    }
    if (disWrap && disEl) {
      disWrap.classList.toggle("hidden", dismissed.length === 0);
      disEl.innerHTML = dismissed
        .map(
          (d) => `
          <span class="badge" style="display:inline-flex; align-items:center; gap:6px; padding:4px 8px; font-size:0.78rem; opacity:0.85;">
            <span>${esc(d.name)}</span>
            <span class="muted" style="font-size:0.72rem;">(${d.member_count})</span>
            <button type="button" class="btn btn-sm" style="padding:1px 6px; font-size:0.7rem;" data-atype="${esc(d.auto_type)}" data-gname="${esc(d.name)}" onclick="restoreSingleAutoGroup(this.dataset.atype, this.dataset.gname)">+ Restore</button>
          </span>`
        )
        .join("");
    }
  } catch (_) {}
}

window.deleteAutoGroupFromSettings = async function (groupId, name) {
  try {
    await api(`/api/groups/${encodeURIComponent(groupId)}`, { method: "DELETE" });
    await Promise.all([loadConfig(), loadAutoGroupsStatus()]);
    toast(`Deleted "${name}" (restore anytime here)`);
  } catch (err) {
    toast("Delete auto group failed: " + err.message);
  }
};

window.restoreSingleAutoGroup = async function (autoType, name) {
  try {
    await api("/api/groups/auto/regenerate", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ restore_deleted: true, auto_types: [autoType] }),
    });
    await Promise.all([loadConfig(), loadAutoGroupsStatus()]);
    toast(`Restored "${name}"`);
  } catch (err) {
    toast("Restore failed: " + err.message);
  }
};

document.getElementById("btnRegenAutoGroups")?.addEventListener("click", (ev) =>
  withButtonSpinner(ev.currentTarget, "Regenerating…", async () => {
    try {
      const res = await api("/api/groups/auto/regenerate", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ restore_deleted: true }),
      });
      await Promise.all([loadConfig(), loadAutoGroupsStatus()]);
      const createdN = (res.created || []).length;
      const updatedN = (res.updated || []).length;
      if (createdN > 0 || updatedN > 0) {
        toast(`Auto groups synced · ${createdN} created, ${updatedN} updated (${res.active_count} active)`);
      } else {
        toast(`All ${res.active_count} automatic groups are already up to date`);
      }
    } catch (err) {
      toast("Regenerate auto groups failed: " + err.message);
    }
  })
);

async function _runHomeLightsAction(action, label) {
  try {
    const res = await api("/api/home/lights", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ action }),
    });
    if (appConfig) {
      if (Array.isArray(res.home_lights)) appConfig.home_lights = res.home_lights;
      if (Array.isArray(res.home_order)) appConfig.home_order = res.home_order;
      appConfig.home_lights_initialized = !!res.home_lights_initialized;
    }
    renderHomeGroups();
    _syncHomeLightsSettingsBadge();
    toast(`${label} (${(res.home_lights || []).length} shown on Home)`);
  } catch (err) {
    toast(`${label} failed: ` + err.message);
  }
}

document.getElementById("btnHomeLightsPopAll")?.addEventListener("click", (ev) =>
  withButtonSpinner(ev.currentTarget, "Populating…", () => _runHomeLightsAction("populate_all", "Populated all Home lights"))
);
document.getElementById("btnHomeLightsPopUngrouped")?.addEventListener("click", (ev) =>
  withButtonSpinner(ev.currentTarget, "Adding…", () => _runHomeLightsAction("populate_ungrouped", "Added ungrouped Home lights"))
);
document.getElementById("btnHomeLightsClear")?.addEventListener("click", (ev) =>
  withButtonSpinner(ev.currentTarget, "Clearing…", () => _runHomeLightsAction("clear", "Cleared Home standalone lights"))
);

document.getElementById("btnDeleteAllAutoGroups")?.addEventListener("click", (ev) =>
  withButtonSpinner(ev.currentTarget, "Deleting…", async () => {
    try {
      const res = await api("/api/groups/auto", { method: "DELETE" });
      await Promise.all([loadConfig(), loadAutoGroupsStatus()]);
      toast(`Deleted ${res.deleted_count || 0} automatic group${res.deleted_count === 1 ? "" : "s"} (custom groups kept)`);
    } catch (err) {
      toast("Delete all auto groups failed: " + err.message);
    }
  })
);

window.homeToggleGroup = async function (groupId, power) {
  const desired = !!power;
  const isGuest = authRole === "guest";
  const groups = (appConfig && appConfig.groups) || [];
  const { byId, childrenByParent } = buildGroupTreeMeta(groups);
  const g = byId.get(groupId);
  const allLights = getAllHomeLights();
  const allLightMap = new Map(allLights.map((l) => [l.id, l]));
  if (isGuest && g && _isGroupPrivateEffective(g, byId, allLightMap)) {
    toast("Private group — cannot be controlled in Guest Mode");
    renderHomeGroups();
    return;
  }
  const guardedIds = [];
  if (g) {
    const memberSet = new Set(
      (g.members || []).filter((mid) => _isGuestControllableLight(allLightMap.get(mid)))
    );
    const hasEnabledMembers = !(g.members || []).length || memberSet.size > 0;
    const effDesired = desired ? hasEnabledMembers : false;
    g.power = effDesired;
    const lightBriById = new Map(allLights.map((l) => [l.id, l.brightness ?? 255]));
    const affectedIds = new Set(
      [groupId, ...getGroupDescendantIds(groupId, childrenByParent)].filter((aid) => {
        if (!isGuest) return true;
        const ag = byId.get(aid);
        return !ag || !_isGroupPrivateEffective(ag, byId, allLightMap);
      })
    );
    const agDesiredMap = new Map();
    for (const aid of affectedIds) {
      const ag = byId.get(aid);
      const agMembers = (ag && ag.members) || [];
      const agOn = desired && (agMembers.length ? agMembers.some((m) => memberSet.has(m)) : true);
      agDesiredMap.set(aid, agOn);
      guardedIds.push(`group:${aid}`);
    }
    for (const mid of memberSet) guardedIds.push(mid);
    if (effDesired) {
      let cur = (g.parent_id || "").trim();
      const seen = new Set([groupId]);
      while (cur && byId.has(cur) && !seen.has(cur)) {
        seen.add(cur);
        const cg = byId.get(cur);
        if (!(isGuest && cg && _isGroupPrivateEffective(cg, byId, allLightMap))) {
          guardedIds.push(`group:${cur}`);
        }
        cur = (cg.parent_id || "").trim();
      }
    }
    _setPendingPower(guardedIds, effDesired, 2800);
    for (const [aid, agOn] of agDesiredMap.entries()) {
      _setPendingPower([`group:${aid}`], agOn, 2800);
    }
    const now = performance.now();
    const memberFades = new Map();
    for (const mid of memberSet) {
      const l = allLightMap.get(mid);
      const saved = lightBriById.get(mid) ?? 255;
      memberFades.set(mid, _trackPowerFade(mid, effDesired, saved, _resolveLightFadeMs(l, effDesired), { now }));
    }
    document.querySelectorAll('.strip-tile[data-light-id]').forEach((tile) => {
      const lid = tile.dataset.lightId;
      if (memberSet.has(lid)) {
        const cb = tile.querySelector('.power-switch input[type="checkbox"]');
        if (cb && cb.checked !== effDesired) cb.checked = effDesired;
        tile.classList.toggle("is-on", effDesired);
        tile.classList.toggle("is-off", !effDesired);
        _paintTileFadeState(tile, memberFades.get(lid) || null, effDesired, lightBriById.get(lid) ?? 255);
      }
    });
    const gGrid = document.getElementById("homeGroupsGrid");
    const groupFades = new Map();
    for (const aid of affectedIds) {
      const ag = byId.get(aid);
      if (ag) {
        const agOn = !!agDesiredMap.get(aid);
        ag.power = agOn;
        groupFades.set(aid, _trackPowerFade(`group:${aid}`, agOn, ag.brightness ?? 255, _resolveGroupFadeMs(ag, agOn, byId), { now }));
      }
    }
    if (gGrid) {
      gGrid.querySelectorAll('.group-tile[data-group-id]').forEach((tile) => {
        const aid = tile.dataset.groupId;
        if (affectedIds.has(aid)) {
          const agOn = !!agDesiredMap.get(aid);
          const cb = tile.querySelector('.power-switch input[type="checkbox"]');
          if (cb && cb.checked !== agOn) cb.checked = agOn;
          tile.classList.toggle("is-on", agOn);
          tile.classList.toggle("is-off", !agOn);
          const ag = byId.get(aid);
          _paintTileFadeState(
            tile,
            groupFades.get(aid) || null,
            agOn,
            ag?.brightness ?? 255,
            document.getElementById(`gbri-${aid}`)
          );
        }
      });
    }
    refreshStaticHueCardColors();
  }
  if (desired && (!g || !(g.members || []).length || (g.members || []).some((mid) => _isGuestControllableLight(allLightMap.get(mid))))) {
    const masterEl = document.getElementById("masterPowerToggle");
    if (masterEl && !masterEl.checked) masterEl.checked = true;
  }
  try {
    await api(`/api/groups/${encodeURIComponent(groupId)}/state`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ power: desired }),
    });
    activeSceneId = "";
    await Promise.all([loadConfig(), loadControllers(), window.TetraPlugins?.loadAllStates()]);
    _shrinkPendingPower(guardedIds, 220);
    syncMasterPowerToggle(true);
  } catch (err) {
    _clearPendingPower(guardedIds);
    toast("Group toggle failed: " + err.message);
    await Promise.all([loadConfig(), loadControllers(), window.TetraPlugins?.loadAllStates()]);
  }
};

const _grpBriTurnedOn = new Set();

function _applyGroupBrightnessOptimistic(groupId, brightness, turnOn = false) {
  const isGuest = authRole === "guest";
  const groups = (appConfig && appConfig.groups) || [];
  const { byId, childrenByParent } = buildGroupTreeMeta(groups);
  const grp = byId.get(groupId);
  if (!grp) return;
  const allLightMap = new Map(getAllHomeLights().map((l) => [l.id, l]));
  if (isGuest && _isGroupPrivateEffective(grp, byId, allLightMap)) return;
  grp.brightness = brightness;
  if (turnOn) {
    grp.power = true;
    _snapPowerFade(`group:${groupId}`, true);
  } else {
    _cancelPowerFade(`group:${groupId}`);
  }
  const descIds = getGroupDescendantIds(groupId, childrenByParent).filter((did) => {
    if (!isGuest) return true;
    const dg = byId.get(did);
    return !dg || !_isGroupPrivateEffective(dg, byId, allLightMap);
  });
  const descSet = new Set(descIds);
  for (const did of descIds) {
    const dg = byId.get(did);
    if (dg) {
      dg.brightness = brightness;
      if (turnOn) {
        dg.power = true;
        _snapPowerFade(`group:${did}`, true);
      } else {
        _cancelPowerFade(`group:${did}`);
      }
    }
  }
  const gGrid = document.getElementById("homeGroupsGrid");
  if (gGrid) {
    gGrid.querySelectorAll('.group-tile[data-group-id]').forEach((tile) => {
      const tid = tile.dataset.groupId;
      if (turnOn && (tid === groupId || descSet.has(tid))) {
        const cb = tile.querySelector('.power-switch input[type="checkbox"]');
        if (cb && !cb.checked) cb.checked = true;
        tile.classList.add("is-on");
        tile.classList.remove("is-off");
      }
      if (descSet.has(tid)) {
        const dg = byId.get(tid);
        const rng = tile.querySelector('.strip-tile-bri input[type="range"]');
        const show = turnOn || !dg || dg.power !== false ? brightness : 0;
        if (rng && !isSliderBusy(rng)) {
          rng.value = show;
          _setRangeFill(rng, show);
        }
        const lbl = document.getElementById(`gbri-${tid}`);
        if (lbl) lbl.textContent = pct(show);
      }
    });
  }
  const memberSet = new Set(
    (grp.members || []).filter((mid) => _isGuestControllableLight(allLightMap.get(mid)))
  );
  for (const mid of memberSet) {
    if (turnOn) _snapPowerFade(mid, true);
    else _cancelPowerFade(mid);
  }
  for (const mid of memberSet) {
    if (mid.startsWith("strip:") || mid.startsWith("zone:")) {
      const parts = mid.split(":");
      const item = controllersCache.find((x) => x.config.id === parts[1]);
      const c = item?.config;
      const st = c?.strips?.[+parts[2]];
      if (st) {
        if (turnOn && c) {
          c.enabled = true;
          st.power = true;
        }
        if (parts[0] === "zone") {
          const zn = st.zones?.[+parts[3]];
          if (zn) {
            zn.brightness = brightness;
            if (turnOn) zn.power = true;
          }
        } else {
          st.brightness = brightness;
        }
      }
    }
  }
  if (memberSet.size) {
    document.querySelectorAll('.strip-tile[data-light-id]').forEach((tile) => {
      if (!memberSet.has(tile.dataset.lightId)) return;
      if (turnOn) {
        const cb = tile.querySelector('.power-switch input[type="checkbox"]');
        if (cb && !cb.checked) cb.checked = true;
        tile.classList.add("is-on");
        tile.classList.remove("is-off");
      }
      const isOnNow = turnOn || tile.classList.contains("is-on");
      const rng = tile.querySelector('.strip-tile-bri input[type="range"]');
      if (rng && !isSliderBusy(rng) && isOnNow) {
        rng.value = brightness;
        _setRangeFill(rng, brightness);
        const lbl = tile.querySelector(".strip-tile-bri strong");
        if (lbl) lbl.textContent = pct(brightness);
      }
    });
  }
  refreshStaticHueCardColors();
  if (turnOn) {
    const masterEl = document.getElementById("masterPowerToggle");
    if (masterEl && !masterEl.checked) masterEl.checked = true;
    setSliderIfIdle(
      document.getElementById("globalBriSlider"),
      appConfig?.global_brightness ?? 255,
      document.getElementById("globalBriPct"),
      pct(appConfig?.global_brightness ?? 255)
    );
  }
}

window.homeBriGroup = function (groupId, brightness, isFinal = false) {
  const groups = (appConfig && appConfig.groups) || [];
  const { byId } = buildGroupTreeMeta(groups);
  const grp = byId.get(groupId);
  const lightMap = new Map(getAllHomeLights().map((l) => [l.id, l]));
  if (authRole === "guest" && grp && _isGroupPrivateEffective(grp, byId, lightMap)) {
    renderHomeGroups();
    return;
  }
  const members = ((grp && grp.members) || []).map((id) => lightMap.get(id)).filter(Boolean);
  const wasOff = members.length ? !members.some((m) => m.power) : grp?.power === false;
  if (brightness === 0 && wasOff) {
    _syncGroupBriVisuals(groupId, 0);
    return;
  }
  const turnOn = brightness > 0 && wasOff && !_grpBriTurnedOn.has(groupId);
  if (turnOn) _grpBriTurnedOn.add(groupId);
  _syncGroupBriVisuals(groupId, brightness);
  _applyGroupBrightnessOptimistic(groupId, brightness, turnOn);
  liveDispatch(
    `grpBri:${groupId}`,
    { brightness, power: turnOn },
    async (payload, isLive) => {
      try {
        const body = { brightness: payload.brightness };
        if (payload.power) body.power = true;
        if (isLive) body.live = true;
        await api(`/api/groups/${encodeURIComponent(groupId)}/state`, {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
        });
        if (!isLive && _grpBriTurnedOn.delete(groupId)) {
          await Promise.all([loadConfig(), loadControllers(), window.TetraPlugins?.loadAllStates()]);
          syncMasterPowerToggle(true);
        }
      } catch (err) {
        _grpBriTurnedOn.delete(groupId);
        toast("Group brightness failed: " + err.message);
      }
    },
    {
      final: !!isFinal,
      merge: (a, b) => ({ brightness: b.brightness, power: !!(a.power || b.power) }),
    }
  );
};

window.clearGroupEffect = async function (groupId) {
  try {
    await api(`/api/groups/${encodeURIComponent(groupId)}/state`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ clear_effect: true }),
    });
    activeSceneId = "";
    await loadConfig();
    toast("Group reset to Global mode");
  } catch (err) {
    toast("Clear group effect failed: " + err.message);
  }
};

window.clearLightEffect = async function (lightId) {
  try {
    const light = getAllHomeLights().find((l) => l.id === lightId);
    if (!light) return;
    if (light.pluginId) {
      const mod = window.TetraPlugins?.get(light.pluginId);
      if (mod && typeof mod.patchLight === "function") {
        await mod.patchLight(light, { clear_effect: true }, false);
      }
    } else if (light.kind === "virtual") {
      await api(`/api/virtual-strips/${encodeURIComponent(light.virtualId)}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ clear_effect: true }),
      });
      await loadConfig();
    } else {
      const url =
        light.kind === "zone"
          ? `/api/controllers/${light.ctrlId}/strips/${light.stripIdx}/zones/${light.zoneIdx}`
          : `/api/controllers/${light.ctrlId}/strips/${light.stripIdx}`;
      await api(url, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ clear_effect: true }),
      });
      await loadControllers();
    }
    activeSceneId = "";
    renderHomeScenes();
    toast("Light reset to inherit effect");
  } catch (err) {
    toast("Clear effect failed: " + err.message);
  }
};

// ---------------- POPUP PER-LIGHT / GROUP EFFECT EDITOR ----------------
function buildDefaultEffectFromGlobal(mode = "global") {
  const g = appConfig || {};
  return {
    mode,
    solid_color: [...(g.solid_color || [255, 190, 100])],
    solid_blink: window.TetraColor
      ? window.TetraColor.normalizeBlink(g.solid_blink)
      : { enabled: false, off_chance: 3.0, on_chance: 15.0, on_speed: 1.0, off_speed: 1.0, ...(g.solid_blink || {}) },
    test_speed: Number(g.test_speed ?? 1.0),
    test_fps: Number(g.warm_white?.fps ?? 40),
    warm_white: {
      brightness: g.warm_white?.brightness ?? 255,
      warmth: g.warm_white?.warmth ?? 0.55,
      kelvin: resolveWarmWhiteKelvin(g.warm_white),
      shimmer_amount: 0.0,
      shimmer_speed: 0.85,
      fps: g.warm_white?.fps ?? 40,
    },
    shimmer: {
      palette: g.shimmer?.palette || "warm_gold",
      base_color: [...(g.shimmer?.base_color || [255, 185, 110])],
      intensity: Number(g.shimmer?.intensity ?? 0.45),
      speed: Number(g.shimmer?.speed ?? 1.2),
      sparkle_density: Number(g.shimmer?.sparkle_density ?? 0.3),
      sharpness: Number(g.shimmer?.sharpness ?? 2.0),
      color_spread: Number(g.shimmer?.color_spread ?? 0.35),
      wave_flow: Number(g.shimmer?.wave_flow ?? 0.3),
      strobe_burst: Number(g.shimmer?.strobe_burst ?? 0.0),
    },
    color_fx: window.TetraColor ? window.TetraColor.normalizeColorFx(g.color_fx) : { ...(g.color_fx || {}) },
    custom_effect_id: _resolveValidCustomEffectId(g.custom_effect_id),
    custom_effect_params: { ...(g.custom_effect_params || {}) },
  };
}

function mergeEffectDraft(existing) {
  const base = buildDefaultEffectFromGlobal("global");
  if (!existing) return base;
  const resolvedCid = existing.custom_effect_id
    ? (customEffectsCache.length && !customEffectsCache.some((e) => e.id === existing.custom_effect_id)
      ? base.custom_effect_id
      : existing.custom_effect_id)
    : base.custom_effect_id;
  return {
    mode: existing.mode || "global",
    solid_color: [...(existing.solid_color || base.solid_color)],
    solid_blink: window.TetraColor
      ? window.TetraColor.normalizeBlink(existing.solid_blink || base.solid_blink)
      : { ...base.solid_blink, ...(existing.solid_blink || {}) },
    test_speed: Number(existing.test_speed ?? base.test_speed),
    test_fps: Number(existing.test_fps >= 10 ? existing.test_fps : base.test_fps),
    warm_white: { ...base.warm_white, ...(existing.warm_white || {}) },
    shimmer: {
      ...base.shimmer,
      ...(existing.shimmer || {}),
      base_color: [...(existing.shimmer?.base_color || base.shimmer.base_color)],
    },
    color_fx: window.TetraColor
      ? window.TetraColor.normalizeColorFx(existing.color_fx || base.color_fx)
      : { ...(base.color_fx || {}), ...(existing.color_fx || {}) },
    custom_effect_id: resolvedCid,
    custom_effect_params: { ...(existing.custom_effect_params || {}) },
  };
}

function _initEffModalDraft(effObj, inheritedBase = null) {
  effModalInheritedBase = inheritedBase ? JSON.parse(JSON.stringify(inheritedBase)) : null;
  effModalDraft = mergeEffectDraft(effObj || buildDefaultEffectFromGlobal("global"));
  document.getElementById("effPresetSaveForm")?.classList.add("hidden");
  _applyEffModalFrameTabUi();
}

function _buildEffModalPayload() {
  if (!effModalDraft) return null;
  const flat = mergeEffectDraft(effModalDraft);
  if (!flat.mode || flat.mode === "global") return { ...flat, mode: "global" };
  return flat;
}

function _applyEffModalFrameTabUi() {
  const frame = document.getElementById("effModalFrame");
  if (frame) frame.classList.toggle("is-settings-tab", effModalTab !== "effect");
}

function renderEffPresetsBar(force = false) {
  const strip = document.getElementById("effPresetsStrip");
  if (!strip) return;
  const presets = Array.isArray(appConfig?.effect_presets) ? appConfig.effect_presets : [];
  const isAdmin = authRole !== "guest";
  const sig = `${isAdmin ? 1 : 0}|` + presets.map((p) => `${p.id}:${p.name}:${p.effect?.mode}`).join("|");
  if (!force && strip.dataset.sig === sig) return;
  strip.dataset.sig = sig;

  if (!presets.length) {
    strip.innerHTML = isAdmin ? `<span class="eff-presets-empty">No saved presets</span>` : "";
    return;
  }
  strip.innerHTML = presets
    .map((p) => {
      const dot = effectDotStyle(p.effect);
      const priv = p.private ? " (private)" : "";
      return `
        <div class="eff-preset-chip" role="button" tabindex="0" data-epid="${esc(p.id)}" title="Apply ${esc(p.name)}${priv}">
          <span class="eff-preset-dot" style="${dot}"></span>
          <span>${esc(p.name)}</span>
          ${isAdmin ? `<button type="button" class="eff-preset-del" data-epid="${esc(p.id)}" title="Delete preset">&times;</button>` : ""}
        </div>`;
    })
    .join("");

  strip.querySelectorAll(".eff-preset-chip").forEach((chip) => {
    const apply = () => _applyEffPreset(chip.dataset.epid);
    chip.addEventListener("click", (ev) => {
      if (ev.target.closest(".eff-preset-del")) return;
      apply();
    });
    chip.addEventListener("keydown", (ev) => {
      if (ev.key === "Enter" || ev.key === " ") {
        ev.preventDefault();
        apply();
      }
    });
  });
  strip.querySelectorAll(".eff-preset-del").forEach((btn) => {
    btn.addEventListener("click", (ev) => {
      ev.stopPropagation();
      _deleteEffPreset(btn.dataset.epid);
    });
  });
}

function _applyEffPreset(presetId) {
  const presets = Array.isArray(appConfig?.effect_presets) ? appConfig.effect_presets : [];
  const hit = presets.find((p) => p.id === presetId);
  if (!hit || !hit.effect || !effModalTarget) return;
  _initEffModalDraft(hit.effect, effModalInheritedBase);
  syncEffectModalUi();
  pushEffectModalLive(true);
  toast(`Applied preset "${hit.name}"`);
}

async function _saveCurrentEffPreset() {
  if (authRole === "guest" || !effModalTarget) return;
  const inp = document.getElementById("effPresetNameInput");
  const privCb = document.getElementById("effPresetPrivateToggle");
  const name = (inp?.value || "").trim();
  if (!name) {
    toast("Enter a preset name");
    inp?.focus();
    return;
  }
  let payload = _buildEffModalPayload();
  if (!payload || !payload.mode || payload.mode === "global") {
    const inh = effModalInheritedBase || _getGlobalEffectiveEffect();
    payload = mergeEffectDraft(inh);
    if (!payload.mode || payload.mode === "global") payload.mode = "warm_white_shimmer";
  }
  const normName = name.toLowerCase();
  const existing = (appConfig?.effect_presets || []).find(
    (p) => String(p.name || "").trim().toLowerCase() === normName
  );
  const wantPrivate = !!privCb?.checked;
  if (existing) {
    const privNote = existing.private
      ? (wantPrivate ? " (private preset)" : " (private preset — overwriting will make it public)")
      : "";
    if (!window.confirm(`Overwrite existing preset "${existing.name}"${privNote}?`)) {
      return;
    }
  }
  try {
    const res = await api("/api/effect-presets", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        id: existing ? existing.id : "",
        name,
        effect: payload,
        private: !!privCb?.checked,
      }),
    });
    if (res && res.preset && appConfig) {
      const list = Array.isArray(appConfig.effect_presets) ? [...appConfig.effect_presets] : [];
      const idx = list.findIndex((p) => p.id === res.preset.id);
      if (idx >= 0) list[idx] = res.preset;
      else list.push(res.preset);
      appConfig.effect_presets = list;
    }
    document.getElementById("effPresetSaveForm")?.classList.add("hidden");
    if (inp) inp.value = "";
    if (privCb) privCb.checked = false;
    renderEffPresetsBar(true);
    toast(existing ? `Updated preset "${name}"` : `Saved preset "${name}"`);
  } catch (err) {
    toast("Save preset failed: " + err.message);
  }
}

async function _deleteEffPreset(presetId) {
  if (authRole === "guest" || !presetId) return;
  const hit = (appConfig?.effect_presets || []).find((p) => p.id === presetId);
  try {
    await api(`/api/effect-presets/${encodeURIComponent(presetId)}`, { method: "DELETE" });
    if (appConfig && Array.isArray(appConfig.effect_presets)) {
      appConfig.effect_presets = appConfig.effect_presets.filter((p) => p.id !== presetId);
    }
    renderEffPresetsBar(true);
    toast(`Deleted preset "${hit?.name || "Preset"}"`);
  } catch (err) {
    toast("Delete preset failed: " + err.message);
  }
}

function _syncEffModePillsActive(draft) {
  const mode = draft?.mode || "global";
  const pillMode = window.TetraColor ? window.TetraColor.canonicalColorFxMode(mode) : mode;
  let pillSrcKind = "";
  if (pillMode === "pattern") {
    const layers = Array.isArray(draft?.color_fx?.layers) ? draft.color_fx.layers : [];
    const base = layers.find((l) => l && l.enabled !== false) || layers[0];
    pillSrcKind = (base ? base.source_kind : draft?.color_fx?.source_kind) === "palette" ? "palette" : "gradient";
  }
  document.querySelectorAll("#effModePills .pill").forEach((p) => {
    const sameMode = p.dataset.mode === pillMode;
    const sameKind = !p.dataset.sourceKind || p.dataset.sourceKind === pillSrcKind;
    p.classList.toggle("active", sameMode && sameKind);
  });
}

function syncEffectModalUi(opts = {}) {
  if (!effModalDraft || !effModalTarget) return;
  const deferHeavy = !!(opts && opts.deferHeavy);
  const d = effModalDraft;
  const mode = d.mode || "global";

  const inheritPillEl = document.getElementById("effInheritPill");
  if (inheritPillEl) {
    inheritPillEl.classList.toggle("hidden", effModalTarget.kind === "global");
  }
  _syncEffModePillsActive(d);

  document.getElementById("effGlobalNote").classList.toggle("hidden", mode !== "global");
  document.getElementById("effWarmWhiteControls").classList.toggle("hidden", mode !== "warm_white_shimmer");
  document.getElementById("effShimmerControls").classList.toggle("hidden", mode !== "shimmer");
  document.getElementById("effTestControls").classList.toggle(
    "hidden",
    !["fast_chase", "sync_strobe", "chase_strobe"].includes(mode)
  );
  const isEffColorFx = !!(window.TetraColor && window.TetraColor.isColorFxMode(mode));
  document.getElementById("effSolidControls").classList.toggle("hidden", mode !== "solid");
  document.getElementById("effColorFxControls")?.classList.toggle("hidden", !isEffColorFx);
  document.getElementById("effCustomControls")?.classList.toggle("hidden", mode !== "custom_effect");
  if (mode === "solid" && window.TetraColor) {
    const mount = document.getElementById("effSolidColorPickerMount");
    if (mount) {
      if (!effSolidPicker) {
        if (deferHeavy) {
          requestAnimationFrame(() => { if (effModalDraft && effModalTarget && effModalDraft.mode === "solid") syncEffectModalUi(); });
        } else {
          effSolidPicker = window.TetraColor.mountColorPicker(mount, {
            rgb: d.solid_color,
            compact: false,
            showHarmonies: true,
            showPalettes: true,
            onChange(nextRgb, isFinal) {
              if (!effModalDraft) return;
              effModalDraft.solid_color = [...nextRgb];
              const inp = document.getElementById("effSolidColorPicker");
              if (inp) inp.value = window.TetraColor.rgbToHex(nextRgb);
              pushEffectModalLive(isFinal);
            },
            onUseAsGradient(stops, paletteId) {
              if (!effModalDraft) return;
              const rawPid = paletteId || "custom";
              const linked = rawPid !== "custom" && (!window.TetraColor.isServerSyncedSource || window.TetraColor.isServerSyncedSource(rawPid));
              const pid = linked ? rawPid : "custom";
              effModalDraft.mode = "pattern";
              effModalDraft.color_fx = {
                ...window.TetraColor.normalizeColorFx(effModalDraft.color_fx),
                source_kind: "gradient",
                palette_id: pid,
                stops: linked ? [] : stops,
                colors: [],
                layers: window.TetraPattern
                  ? [window.TetraPattern.defaultLayer(0, { source_kind: "gradient", palette_id: pid, linked, stops: linked ? [] : stops })]
                  : [],
              };
              syncEffectModalUi();
              pushEffectModalLive(true);
            },
          });
        }
      } else {
        effSolidPicker.setRgb(d.solid_color);
        effSolidPicker.refreshSaved();
      }
    }
  }
  if (isEffColorFx && window.TetraColor) {
    const mount = document.getElementById("effColorFxMount");
    if (mount) {
      if (!effColorFxEditor) {
        if (deferHeavy) {
          requestAnimationFrame(() => {
            if (effModalDraft && effModalTarget && window.TetraColor?.isColorFxMode(effModalDraft.mode)) syncEffectModalUi();
          });
        } else {
          effColorFxEditor = window.TetraColor.mountGradientEditor(mount, {
            mode,
            config: d.color_fx,
            onChange(nextCfg, isFinal) {
              if (!effModalDraft) return;
              if (effModalDraft.mode === "gradient" || effModalDraft.mode === "palette") {
                effModalDraft.mode = "pattern";
              }
              effModalDraft.color_fx = nextCfg;
              _syncEffModePillsActive(effModalDraft);
              pushEffectModalLive(isFinal);
            },
          });
        }
      } else {
        effColorFxEditor.setState(mode, d.color_fx);
        effColorFxEditor.refreshSaved();
      }
    }
  }
  if (mode === "custom_effect") {
    const cSel = document.getElementById("effCustomEffectSelect");
    if (cSel) {
      const sig = customEffectsCache.map((e) => `${e.id}:${e.name}`).join("|");
      if (cSel.dataset.sig !== sig) {
        cSel.dataset.sig = sig;
        cSel.innerHTML = customEffectsCache.length
          ? customEffectsCache.map((e) => `<option value="${esc(e.id)}">[${esc(e.category || "Custom")}] ${esc(e.name)}</option>`).join("")
          : `<option value="">No Studio Effects</option>`;
      }
      d.custom_effect_id = _resolveValidCustomEffectId(d.custom_effect_id);
      cSel.value = d.custom_effect_id || "";
      const cObj = customEffectsCache.find((e) => e.id === cSel.value);
      const cVals = { ...(cObj?.slider_values || {}), ...(d.custom_effect_params || {}) };
      renderDynamicEffectSliders(
        document.getElementById("effCustomSliders"),
        cObj,
        cVals,
        (sid, val, isLive) => {
          if (!effModalDraft) return;
          effModalDraft.custom_effect_params = { ...(effModalDraft.custom_effect_params || {}), [sid]: val };
          pushEffectModalLive(!isLive);
        }
      );
    }
  }

  // Warm White (Exact Kelvin 1500K-10000K)
  const ww = d.warm_white;
  const effK = resolveWarmWhiteKelvin(ww);
  setSliderIfIdle(document.getElementById("effWwWarmthSlider"), effK, document.getElementById("effWwWarmthVal"), fmtKelvin(effK));
  setSliderIfIdle(document.getElementById("effWwBriSlider"), ww.brightness, document.getElementById("effWwBriVal"), ww.brightness);

  // Shimmer
  const sm = d.shimmer;
  document.getElementById("effSmPaletteSelect").value = sm.palette || "warm_gold";
  document.getElementById("effSmCustomColorWrap").classList.toggle("hidden", sm.palette !== "custom");
  setSliderIfIdle(document.getElementById("effSmColorPicker"), rgbToHex(sm.base_color, "#ffb96e"));
  setSliderIfIdle(document.getElementById("effSmIntSlider"), Math.round(sm.intensity * 100), document.getElementById("effSmIntVal"), Math.round(sm.intensity * 100) + "%");
  setSliderIfIdle(document.getElementById("effSmSpdSlider"), Math.round(sm.speed * 100), document.getElementById("effSmSpdVal"), Number(sm.speed).toFixed(2) + "x");
  setSliderIfIdle(document.getElementById("effSmSpkSlider"), Math.round(sm.sparkle_density * 100), document.getElementById("effSmSpkVal"), Math.round(sm.sparkle_density * 100) + "%");
  setSliderIfIdle(document.getElementById("effSmShpSlider"), Math.round(sm.sharpness * 10), document.getElementById("effSmShpVal"), Number(sm.sharpness).toFixed(1));
  setSliderIfIdle(document.getElementById("effSmSprSlider"), Math.round(sm.color_spread * 100), document.getElementById("effSmSprVal"), Math.round(sm.color_spread * 100) + "%");
  setSliderIfIdle(document.getElementById("effSmFlwSlider"), Math.round(sm.wave_flow * 100), document.getElementById("effSmFlwVal"), Math.round(sm.wave_flow * 100) + "%");
  setSliderIfIdle(document.getElementById("effSmBstSlider"), Math.round(sm.strobe_burst * 100), document.getElementById("effSmBstVal"), Math.round(sm.strobe_burst * 100) + "%");

  // Test Speed, Test Framerate & Solid Color
  setSliderIfIdle(document.getElementById("effTestSpeedSlider"), Math.round(d.test_speed * 100), document.getElementById("effTestSpeedVal"), Number(d.test_speed).toFixed(2) + "x");
  const effFps = Math.max(10, Math.min(200, Math.round(Number(d.test_fps >= 10 ? d.test_fps : (appConfig?.warm_white?.fps || 40)))));
  setSliderIfIdle(document.getElementById("effTestFpsSlider"), effFps, document.getElementById("effTestFpsVal"), effFps + " Hz");
  setSliderIfIdle(document.getElementById("effSolidColorPicker"), rgbToHex(d.solid_color, "#ffbe64"));
  if (window.TetraColor) {
    d.solid_blink = window.TetraColor.normalizeBlink(d.solid_blink);
    const sb = d.solid_blink;
    const cbSb = document.getElementById("effSolidBlinkEnabled");
    if (cbSb) cbSb.checked = !!sb.enabled;
    document.getElementById("effSolidBlinkSliders")?.classList.toggle("hidden", !sb.enabled);
    document.getElementById("effSolidBlinkPreview")?.classList.toggle("hidden", !sb.enabled);
    setSliderIfIdle(document.getElementById("effSolidBlinkOffChance"), window.TetraColor.blinkChanceToSlider(sb.off_chance), document.getElementById("effSolidBlinkOffChanceVal"), window.TetraColor.fmtBlinkChance(sb.off_chance));
    setSliderIfIdle(document.getElementById("effSolidBlinkOnChance"), window.TetraColor.blinkChanceToSlider(sb.on_chance), document.getElementById("effSolidBlinkOnChanceVal"), window.TetraColor.fmtBlinkChance(sb.on_chance));
    setSliderIfIdle(document.getElementById("effSolidBlinkOnSpeed"), window.TetraColor.twinkleSpeedToSlider(sb.on_speed), document.getElementById("effSolidBlinkOnSpeedVal"), window.TetraColor.fmtTwinkleSpeed(sb.on_speed));
    setSliderIfIdle(document.getElementById("effSolidBlinkOffSpeed"), window.TetraColor.twinkleSpeedToSlider(sb.off_speed), document.getElementById("effSolidBlinkOffSpeedVal"), window.TetraColor.fmtTwinkleSpeed(sb.off_speed));
    if (mode === "solid" && sb.enabled) _startSolidBlinkPreview();
    else _stopSolidBlinkPreview();
  }

  // Per-light / Per-group On/Off Fade Speed (Admin only)
  const trSec = document.getElementById("effTransitionSection");
  if (trSec && effModalTransition) {
    const tr = effModalTransition;
    const isCustom = !!tr.custom;
    document.querySelectorAll("#effTrModePills .pill").forEach((p) => {
      p.classList.toggle("active", p.dataset.trMode === (isCustom ? "custom" : "inherit"));
    });
    document.getElementById("effTrInheritNote")?.classList.toggle("hidden", isCustom);
    document.getElementById("effTrCustomControls")?.classList.toggle("hidden", !isCustom);
    setSliderIfIdle(document.getElementById("effTrOnSlider"), tr.on_ms, document.getElementById("effTrOnVal"), fmtFadeMs(tr.on_ms));
    setSliderIfIdle(document.getElementById("effTrOffSlider"), tr.off_ms, document.getElementById("effTrOffVal"), fmtFadeMs(tr.off_ms));
  }
  renderEffPresetsBar();
}

let effModalTab = "effect";
let effModalWb = null;
let effModalWbStrip = null; // { ctrlId, stripIdx, stripId, stripType, label }
let effModalIcon = "";
let effModalPrivate = false;
let effModalVisibility = "public";
let effModalMinVisibility = "public";
let effModalInheritVisNote = "";
let effModalDirty = { effect: false, transition: false, meta: false };
let effModalGlobalOverridesCleared = false;
let _effMetaDebounceTimer = null;
let _effModalStatusTimer = null;

function _setEffModalStatus(text, autoClearMs = 0) {
  const el = document.getElementById("effModalStatus");
  if (_effModalStatusTimer) {
    clearTimeout(_effModalStatusTimer);
    _effModalStatusTimer = null;
  }
  if (!el) return;
  el.textContent = text || "";
  if (text && autoClearMs > 0) {
    _effModalStatusTimer = setTimeout(() => {
      _effModalStatusTimer = null;
      if (el.textContent === text) el.textContent = "";
    }, autoClearMs);
  }
}

function _pushEffModalWb(immediate = false) {
  if (!effModalWbStrip || !effModalWb || !effModalWbStrip.ctrlId || authRole === "guest") return;
  const { ctrlId, stripIdx } = effModalWbStrip;
  const wb = normalizeWhiteBalance(effModalWb);
  const ctrlItem = controllersCache.find((x) => x.config.id === ctrlId);
  const stObj = ctrlItem?.config?.strips?.[stripIdx];
  if (stObj) stObj.white_balance = { ...wb };
  liveDispatch(
    `effModalWb:${ctrlId}:${stripIdx}`,
    wb,
    async (payload, isLive) => {
      _setEffModalStatus("Updating…");
      try {
        await api(`/api/controllers/${encodeURIComponent(ctrlId)}/strips/${stripIdx}`, {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(isLive ? { white_balance: payload, live: true } : { white_balance: payload }),
        });
        if (!isLive) {
          await loadControllers();
          _setEffModalStatus("Saved", 1400);
        }
      } catch (err) {
        if (!isLive) {
          _setEffModalStatus("");
          toast("White balance update failed: " + err.message);
        }
      }
    },
    { final: immediate }
  );
}

function _renderEffWbSliders() {
  const wrap = document.getElementById("effWbSliders");
  if (!wrap || !effModalWbStrip || !effModalWb) return;
  const channels = getWhiteBalanceChannelsForStrip(effModalWbStrip.stripType || "ws281x");
  wrap.innerHTML = channels
    .map((ch) => {
      const pctVal = Math.round((Number(effModalWb[ch.key] ?? 1.0) || 0) * 100);
      return `<label>
        <span><span style="display:inline-block;width:8px;height:8px;border-radius:50%;background:${ch.color};margin-right:5px;"></span>${esc(ch.label)} <strong id="effWbVal-${ch.key}">${pctVal}%</strong></span>
        <input type="range" min="0" max="100" step="1" value="${pctVal}" data-wb-key="${ch.key}" />
      </label>`;
    })
    .join("");
  wrap.querySelectorAll("input[data-wb-key]").forEach((inp) => {
    const key = inp.dataset.wbKey;
    const handle = (isFinal) => {
      if (!effModalWb) return;
      const pctVal = Math.max(0, Math.min(100, Math.round(+inp.value)));
      effModalWb[key] = Math.round(pctVal) / 100;
      const lbl = document.getElementById(`effWbVal-${key}`);
      if (lbl) lbl.textContent = `${pctVal}%`;
      _pushEffModalWb(isFinal);
    };
    inp.addEventListener("input", () => handle(false));
    inp.addEventListener("change", () => handle(true));
  });
}

function _sendEffModalGroupMetaNow(targetSnap) {
  if (!targetSnap || targetSnap.kind !== "group" || authRole === "guest") return;
  const grp = ((appConfig && appConfig.groups) || []).find((g) => g.id === targetSnap.groupId);
  if (!grp) return;
  const nameInput = document.getElementById("effGroupName");
  const descInput = document.getElementById("effGroupDesc");
  const rawName = (nameInput ? nameInput.value : grp.name || "").trim();
  const nextName = rawName || grp.name || "Group";
  const nextDesc = (descInput ? descInput.value : grp.description || "").trim();
  grp.name = nextName;
  grp.description = nextDesc;
  grp.icon = effModalIcon || "";
  grp.visibility = _normVis(effModalVisibility, effModalPrivate);
  grp.private = grp.visibility !== "public";
  if (effModalTarget && effModalTarget.kind === "group" && effModalTarget.groupId === grp.id) {
    effModalTarget.name = nextName;
    const titleEl = document.getElementById("effModalTitle");
    if (titleEl && rawName) titleEl.textContent = nextName;
  }
  effModalDirty.meta = false;
  renderHomeGroups();
  const payload = {
    groupId: grp.id,
    name: nextName,
    description: nextDesc,
    icon: effModalIcon || "",
    visibility: grp.visibility,
    private: grp.private,
  };
  liveDispatch(
    `effGroupMeta:${grp.id}`,
    payload,
    async (p) => {
      _setEffModalStatus("Updating…");
      try {
        const cur = ((appConfig && appConfig.groups) || []).find((g) => g.id === p.groupId);
        if (!cur) return;
        await api("/api/groups", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            id: cur.id,
            name: p.name,
            description: p.description,
            icon: p.icon,
            parent_id: cur.parent_id || "",
            members: cur.members || [],
            power: cur.power,
            brightness: cur.brightness,
            effect: cur.effect || null,
            transition: cur.transition || null,
            private: p.private,
            visibility: p.visibility,
            auto_type: cur.auto_type || "",
          }),
        });
        await loadConfig();
        _setEffModalStatus("Saved", 1400);
      } catch (err) {
        _setEffModalStatus("");
        toast("Group update failed: " + err.message);
      }
    },
    { final: true }
  );
}

function _flushEffModalPendingMeta(onlyIfDirty = false) {
  const hadTimer = !!_effMetaDebounceTimer;
  if (_effMetaDebounceTimer) {
    clearTimeout(_effMetaDebounceTimer);
    _effMetaDebounceTimer = null;
  }
  if (!effModalTarget || effModalTarget.kind !== "group") return;
  if (onlyIfDirty && !hadTimer && !effModalDirty.meta) return;
  _sendEffModalGroupMetaNow({ ...effModalTarget });
}

function _scheduleEffModalGroupMetaText() {
  if (!effModalTarget || effModalTarget.kind !== "group" || authRole === "guest") return;
  effModalDirty.meta = true;
  const rawName = (document.getElementById("effGroupName")?.value || "").trim();
  if (rawName) {
    const titleEl = document.getElementById("effModalTitle");
    if (titleEl) titleEl.textContent = rawName;
    effModalTarget.name = rawName;
    const grp = ((appConfig && appConfig.groups) || []).find((g) => g.id === effModalTarget.groupId);
    if (grp) {
      grp.name = rawName;
      grp.description = (document.getElementById("effGroupDesc")?.value || "").trim();
      renderHomeGroups();
    }
  }
  if (_effMetaDebounceTimer) clearTimeout(_effMetaDebounceTimer);
  _effMetaDebounceTimer = setTimeout(() => {
    _effMetaDebounceTimer = null;
    if (!effModalTarget || effModalTarget.kind !== "group") return;
    if (!(document.getElementById("effGroupName")?.value || "").trim()) return;
    _sendEffModalGroupMetaNow({ ...effModalTarget });
  }, 280);
}

async function _pushEffModalLightVisibility(nextVis, prevVis) {
  const t = effModalTarget ? { ...effModalTarget } : null;
  if (!t || t.kind === "group" || t.kind === "global" || authRole === "guest") return;
  const vis = _normVis(nextVis, false);
  const body = { visibility: vis, private: vis !== "public" };
  _setEffModalStatus("Updating…");
  try {
    if (t.pluginId) {
      const mod = window.TetraPlugins?.get(t.pluginId);
      if (mod && typeof mod.patchLight === "function") {
        await mod.patchLight(t, body, false);
      }
    } else if (t.kind === "virtual") {
      await api(`/api/virtual-strips/${encodeURIComponent(t.virtualId)}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      await loadConfig();
    } else if (t.kind === "zone") {
      await api(`/api/controllers/${encodeURIComponent(t.ctrlId)}/strips/${t.stripIdx}/zones/${t.zoneIdx}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      await loadControllers();
    } else {
      await api(`/api/controllers/${encodeURIComponent(t.ctrlId)}/strips/${t.stripIdx}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      await loadControllers();
    }
    renderHomeGroups();
    renderHomeStrips();
    _setEffModalStatus("Saved", 1400);
  } catch (err) {
    _setEffModalStatus("");
    effModalVisibility = _normVis(prevVis, false);
    effModalPrivate = effModalVisibility !== "public";
    _syncVisibilityPills("effVisibilityPills", effModalVisibility, effModalMinVisibility, document.getElementById("effPrivateHint"), effModalInheritVisNote);
    toast("Visibility update failed: " + err.message);
  }
}

async function _pushEffModalLightIcon(chosen) {
  const t = effModalTarget ? { ...effModalTarget } : null;
  if (!t || t.kind === "group" || t.kind === "global" || authRole === "guest" || !t.id) return;
  if (appConfig) {
    const nextIcons = { ...(appConfig.light_icons || {}) };
    if (chosen) nextIcons[t.id] = chosen;
    else delete nextIcons[t.id];
    appConfig.light_icons = nextIcons;
    renderHomeGroups();
    renderHomeStrips();
  }
  _setEffModalStatus("Updating…");
  try {
    const res = await api("/api/lights/icon", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ light_id: t.id, icon: chosen || "" }),
    });
    if (res && res.light_icons && appConfig) appConfig.light_icons = res.light_icons;
    _setEffModalStatus("Saved", 1400);
  } catch (err) {
    _setEffModalStatus("");
    toast("Icon update failed: " + err.message);
    loadConfig();
  }
}

async function _pushEffModalDefaultOpen(nextVal) {
  const t = effModalTarget ? { ...effModalTarget } : null;
  if (!t || t.kind === "group" || t.kind === "global" || authRole === "guest" || !t.id) return;
  if (appConfig) {
    const cur = Array.isArray(appConfig.default_open_lights) ? [...appConfig.default_open_lights] : [];
    const idx = cur.indexOf(t.id);
    if (nextVal && idx === -1) cur.push(t.id);
    else if (!nextVal && idx !== -1) cur.splice(idx, 1);
    appConfig.default_open_lights = cur;
    if (nextVal && _expandParentsForLights([t.id], appConfig.groups)) {
      renderHomeGroups();
    }
  }
  _setEffModalStatus("Updating…");
  try {
    const res = await api("/api/lights/default-open", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ light_id: t.id, default_open: !!nextVal }),
    });
    if (res && Array.isArray(res.default_open_lights) && appConfig) {
      appConfig.default_open_lights = res.default_open_lights;
    }
    _setEffModalStatus("Saved", 1400);
  } catch (err) {
    _setEffModalStatus("");
    const cb = document.getElementById("effDefaultOpenToggle");
    if (cb) cb.checked = !nextVal;
    toast("Update failed: " + err.message);
    loadConfig();
  }
}

async function _pushEffModalLightDisabled(nextVal) {
  const t = effModalTarget ? { ...effModalTarget } : null;
  if (!t || t.kind === "group" || t.kind === "global" || authRole === "guest" || !t.id) return;
  const val = !!nextVal;
  _setEffModalStatus("Updating…");
  try {
    if (t.pluginId) {
      const mod = window.TetraPlugins?.get(t.pluginId);
      if (mod && typeof mod.patchLight === "function") {
        await mod.patchLight(t, { disabled: val }, false);
      }
    } else if (t.kind === "virtual") {
      await api(`/api/virtual-strips/${encodeURIComponent(t.virtualId)}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ disabled: val }),
      });
      await loadConfig();
    } else if (t.kind === "zone") {
      await api(`/api/controllers/${encodeURIComponent(t.ctrlId)}/strips/${t.stripIdx}/zones/${t.zoneIdx}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ disabled: val }),
      });
      await loadControllers();
    } else {
      await api(`/api/controllers/${encodeURIComponent(t.ctrlId)}/strips/${t.stripIdx}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ disabled: val }),
      });
      await loadControllers();
    }
    if (val) {
      const clearIds = [t.id];
      if (t.kind === "strip") {
        const item = controllersCache.find((x) => x.config.id === t.ctrlId);
        const st = item?.config?.strips?.[t.stripIdx];
        (st?.zones || []).forEach((z, zi) => {
          clearIds.push(`zone:${t.ctrlId}:${t.stripIdx}:${z.zone_idx ?? zi}`);
        });
      }
      _clearPendingPower(clearIds);
      for (const cid of clearIds) _snapPowerFade(cid, false);
    }
    renderHomeGroups();
    renderHomeStrips();
    syncMasterPowerToggle(true);
    _setEffModalStatus(val ? "Light disabled" : "Light enabled", 1500);
  } catch (err) {
    _setEffModalStatus("");
    const cb = document.getElementById("effDisabledToggle");
    if (cb) cb.checked = !val;
    toast("Update failed: " + err.message);
  }
}

let _effModalPendingIconSpec = null;
let _effModalPendingWb = false;
let _effModalPendingDefOpenLight = null;

function _ensureEffModalSettingsRendered() {
  if (_effModalPendingWb) {
    _effModalPendingWb = false;
    if (effModalWb && effModalWbStrip) _renderEffWbSliders();
  }
  if (_effModalPendingIconSpec) {
    const spec = _effModalPendingIconSpec;
    _effModalPendingIconSpec = null;
    _mountEffModalIconPicker(spec.curIcon, spec.fallbackSpec);
  }
  if (_effModalPendingDefOpenLight) {
    const light = _effModalPendingDefOpenLight;
    _effModalPendingDefOpenLight = null;
    const defOpenHint = document.getElementById("effDefaultOpenHint");
    if (defOpenHint) {
      const groups = (appConfig && appConfig.groups) || [];
      const { byId, childrenByParent } = buildGroupTreeMeta(groups);
      const parentPaths = [];
      const singleMap = new Map([[light.id, light]]);
      for (const g of groups) {
        if (_getDirectGroupLights(g, childrenByParent, singleMap).length > 0) {
          parentPaths.push(getGroupBreadcrumb(g.id, byId));
        }
      }
      defOpenHint.textContent = parentPaths.length
        ? `Expands: ${parentPaths.join(", ")}`
        : "Not currently in any group — only appears under All Lights.";
      defOpenHint.classList.remove("hidden");
    }
  }
}

function setEffectModalTab(tab) {
  effModalTab = tab === "settings" && authRole !== "guest" && effModalTarget?.kind !== "global" ? "settings" : "effect";
  if (effModalTab === "settings") _ensureEffModalSettingsRendered();
  document.querySelectorAll("#effModalTabs .pill").forEach((p) => {
    p.classList.toggle("active", p.dataset.effTab === effModalTab);
  });
  document.getElementById("effTabEffect")?.classList.toggle("hidden", effModalTab !== "effect");
  document.getElementById("effTabSettings")?.classList.toggle("hidden", effModalTab !== "settings");
  _applyEffModalFrameTabUi();
  const card = document.querySelector("#effectModal .modal-card");
  if (card) card.scrollTop = 0;
}

document.querySelectorAll("#effModalTabs .pill").forEach((pill) => {
  pill.addEventListener("click", () => setEffectModalTab(pill.dataset.effTab || "effect"));
});

document.getElementById("effGroupName")?.addEventListener("input", _scheduleEffModalGroupMetaText);
document.getElementById("effGroupDesc")?.addEventListener("input", _scheduleEffModalGroupMetaText);
document.getElementById("effGroupName")?.addEventListener("change", () => _flushEffModalPendingMeta(true));
document.getElementById("effGroupDesc")?.addEventListener("change", () => _flushEffModalPendingMeta(true));
document.querySelectorAll("#effVisibilityPills .pill[data-vis]").forEach((pill) => {
  pill.addEventListener("click", () => {
    if (pill.disabled || authRole === "guest") return;
    const prevVis = effModalVisibility;
    const nextVis = _normVis(pill.dataset.vis, false);
    if (nextVis === prevVis) return;
    effModalVisibility = nextVis;
    effModalPrivate = nextVis !== "public";
    _syncVisibilityPills("effVisibilityPills", effModalVisibility, effModalMinVisibility, document.getElementById("effPrivateHint"), effModalInheritVisNote);
    if (effModalTarget?.kind === "group") {
      effModalDirty.meta = true;
      _flushEffModalPendingMeta(false);
    } else {
      _pushEffModalLightVisibility(nextVis, prevVis);
    }
  });
});
document.getElementById("effDefaultOpenToggle")?.addEventListener("change", (e) => {
  _pushEffModalDefaultOpen(!!e.target.checked);
});
document.getElementById("effDisabledToggle")?.addEventListener("change", (e) => {
  _pushEffModalLightDisabled(!!e.target.checked);
});
document.getElementById("effGroupApplyMembers")?.addEventListener("change", (e) => {
  const checked = !!e.target.checked;
  if (!checked) {
    effModalGlobalOverridesCleared = false;
    return;
  }
  if (!effModalTarget) return;
  if (effModalTarget.kind === "group") {
    if (effModalDirty.effect && effModalDirty.transition) pushEffectModalLive(true, "both");
    else if (effModalDirty.effect) pushEffectModalLive(true, "effect");
    else if (effModalDirty.transition) pushEffectModalLive(true, "transition");
  } else if (effModalTarget.kind === "global" && effModalDirty.effect && !effModalGlobalOverridesCleared) {
    pushEffectModalLive(true, "effect");
  }
});
document.getElementById("btnEffWbReset")?.addEventListener("click", () => {
  if (!effModalWb) return;
  effModalWb = { r: 1, g: 1, b: 1, ww: 1, cw: 1 };
  _renderEffWbSliders();
  _pushEffModalWb(true);
});
document.getElementById("btnEffEditGroupMembers")?.addEventListener("click", () => {
  const gid = effModalTarget && effModalTarget.kind === "group" ? effModalTarget.groupId : "";
  if (!gid) return;
  closeModal("effectModal");
  window.openGroupEditor(gid);
});
document.getElementById("btnEffAddSubGroup")?.addEventListener("click", () => {
  const gid = effModalTarget && effModalTarget.kind === "group" ? effModalTarget.groupId : "";
  if (!gid) return;
  closeModal("effectModal");
  window.openGroupEditor(null, gid);
});
document.getElementById("btnEffDeleteGroup")?.addEventListener("click", async () => {
  const gid = effModalTarget && effModalTarget.kind === "group" ? effModalTarget.groupId : "";
  if (!gid) return;
  const cascade = !!document.getElementById("effGroupDeleteCascade")?.checked;
  await deleteGroupById(gid, { cascade, modalToClose: "effectModal", confirmAlways: true });
});

function _applyMemberEffectClearOptimistic(memberIds, clearEff, clearTr) {
  const set = new Set(memberIds || []);
  if (!set.size) return;
  const isGuest = authRole === "guest";
  const isPriv = (obj) => !!(obj && (obj.private || (obj.visibility && obj.visibility !== "public")));
  for (const item of controllersCache) {
    const c = item?.config;
    if (!c || (isGuest && isPriv(c))) continue;
    (c.strips || []).forEach((s, sIdx) => {
      if (isGuest && isPriv(s)) return;
      const sid = s.strip_idx ?? sIdx;
      if (set.has(`strip:${c.id}:${sid}`)) {
        if (clearEff) s.effect = null;
        if (clearTr) s.transition = null;
      }
      (s.zones || []).forEach((z, zIdx) => {
        if (isGuest && isPriv(z)) return;
        const zid = z.zone_idx ?? zIdx;
        if (set.has(`zone:${c.id}:${sid}:${zid}`)) {
          if (clearEff) z.effect = null;
          if (clearTr) z.transition = null;
        }
      });
    });
  }
  for (const vs of (appConfig?.virtual_strips || [])) {
    if (isGuest && isPriv(vs)) continue;
    if (set.has(`virtual:${vs.id}`)) {
      if (clearEff) vs.effect = null;
      if (clearTr) vs.transition = null;
    }
  }
}

function _applyEffectModalOptimistic(target, draft, isClear, scope, trDraft, applyMembers) {
  if (!target) return;
  const touchEff = scope === "effect" || scope === "both";
  const touchTr = (scope === "transition" || scope === "both") && !!trDraft && authRole !== "guest";
  const effObj = isClear ? null : draft;
  const trObj = touchTr && trDraft.custom
    ? { on_ms: Math.round(trDraft.on_ms), off_ms: Math.round(trDraft.off_ms) }
    : null;

  if (target.kind === "global") {
    if (appConfig && touchEff && effObj) {
      appConfig.idle_mode = effObj.mode || "warm_white_shimmer";
      appConfig.solid_color = [...(effObj.solid_color || appConfig.solid_color || [255, 190, 100])];
      if (effObj.solid_blink) appConfig.solid_blink = { ...(appConfig.solid_blink || {}), ...effObj.solid_blink };
      if (effObj.warm_white) appConfig.warm_white = { ...(appConfig.warm_white || {}), ...effObj.warm_white };
      if (effObj.shimmer) appConfig.shimmer = { ...(appConfig.shimmer || {}), ...effObj.shimmer };
      if (effObj.color_fx) appConfig.color_fx = JSON.parse(JSON.stringify(effObj.color_fx));
      if (effObj.test_speed !== undefined) appConfig.test_speed = effObj.test_speed;
      appConfig.custom_effect_id = effObj.custom_effect_id || "";
      appConfig.custom_effect_params = { ...(effObj.custom_effect_params || {}) };
      if (applyMembers) {
        const isGuest = authRole === "guest";
        const isPriv = (obj) => !!(obj && (obj.private || (obj.visibility && obj.visibility !== "public")));
        for (const g of appConfig.groups || []) {
          if (isGuest && isPriv(g)) continue;
          g.effect = null;
        }
        for (const item of controllersCache) {
          if (isGuest && isPriv(item?.config)) continue;
          for (const s of item?.config?.strips || []) {
            if (isGuest && isPriv(s)) continue;
            if (!isGuest || !(s.zones && s.zones.length)) s.effect = null;
            for (const z of s.zones || []) {
              if (isGuest && isPriv(z)) continue;
              z.effect = null;
            }
          }
        }
        for (const vs of appConfig.virtual_strips || []) {
          if (isGuest && isPriv(vs)) continue;
          vs.effect = null;
        }
      }
    }
    refreshStaticHueCardColors();
    return;
  }

  if (target.kind === "group") {
    const groups = (appConfig && appConfig.groups) || [];
    const { byId, childrenByParent } = buildGroupTreeMeta(groups);
    const grp = byId.get(target.groupId);
    if (grp) {
      if (touchEff) grp.effect = effObj ? JSON.parse(JSON.stringify(effObj)) : null;
      if (touchTr) grp.transition = trObj;
      if (applyMembers) {
        const isGuest = authRole === "guest";
        const isPriv = (obj) => !!(obj && (obj.private || (obj.visibility && obj.visibility !== "public")));
        for (const did of getGroupDescendantIds(grp.id, childrenByParent)) {
          const dg = byId.get(did);
          if (!dg || (isGuest && isPriv(dg))) continue;
          if (touchEff) dg.effect = null;
          if (touchTr) dg.transition = null;
        }
        _applyMemberEffectClearOptimistic(grp.members, touchEff, touchTr);
      }
    }
    if (touchEff) refreshStaticHueCardColors();
    return;
  }

  if (target.kind === "virtual") {
    const vs = (appConfig?.virtual_strips || []).find((v) => v.id === target.virtualId);
    if (vs) {
      if (touchEff) vs.effect = effObj ? JSON.parse(JSON.stringify(effObj)) : null;
      if (touchTr) vs.transition = trObj;
    }
    if (touchEff) refreshStaticHueCardColors();
    return;
  }

  if (target.kind === "strip" || target.kind === "zone") {
    const item = controllersCache.find((x) => x.config.id === target.ctrlId);
    const st = item?.config?.strips?.[target.stripIdx];
    if (st) {
      const dst = target.kind === "zone" ? st.zones?.[target.zoneIdx] : st;
      if (dst) {
        if (touchEff) dst.effect = effObj ? JSON.parse(JSON.stringify(effObj)) : null;
        if (touchTr) dst.transition = trObj;
      }
    }
    if (touchEff) refreshStaticHueCardColors();
    return;
  }

  if (touchEff && target.id && effObj && window.TetraIcons) {
    document.querySelectorAll(`.hue-card.hue-light-row.is-on[data-light-id="${_cssEsc(target.id)}"]`).forEach((tile) => {
      const rng = tile.querySelector('.strip-tile-bri input[type="range"]');
      const bri = rng ? +rng.value : 255;
      const showCtx = tile.classList.contains("is-in-show") ? { leafIds: [target.id], spaceKey: target.id } : null;
      const st = _computeCardColorState(effObj, true, bri, showCtx);
      _applyCardVarsToEl(tile, st.vars, true, st.anim);
    });
  }
}

function pushEffectModalLive(immediate = false, scope = "effect") {
  if (!effModalTarget || !effModalDraft) return;
  if (scope === "effect" || scope === "both") effModalDirty.effect = true;
  if (scope === "transition" || scope === "both") effModalDirty.transition = true;

  const target = { ...effModalTarget };
  const builtPayload = _buildEffModalPayload();
  const draft = JSON.parse(JSON.stringify(builtPayload || effModalDraft));
  const trDraft = effModalTransition ? { ...effModalTransition } : null;
  const isClear = !draft.mode || draft.mode === "global";
  const applyMembers = !!(document.getElementById("effGroupApplyMembers")?.checked);
  _applyEffectModalOptimistic(target, draft, isClear, scope, trDraft, applyMembers);

  const key = `effModal:${scope}:${target.kind}:${target.id || target.groupId || target.channelId || target.kasaId || "global"}`;
  liveDispatch(
    key,
    { target, draft, trDraft, isClear, scope, applyMembers },
    async (item, isLive) => {
      _setEffModalStatus("Updating…");
      try {
        activeSceneId = "";
        const t = item.target;
        const d = item.draft;
        const tr = item.trDraft;
        const clr = item.isClear;

        if (t.kind === "global") {
          const patch = {
            idle_mode: d.mode || "warm_white_shimmer",
            solid_color: d.solid_color,
            solid_blink: d.solid_blink,
            warm_white: d.warm_white,
            shimmer: d.shimmer,
            color_fx: d.color_fx,
            test_speed: d.test_speed,
            custom_effect_id: d.custom_effect_id || "",
            custom_effect_params: d.custom_effect_params || {},
          };
          if (isLive) patch.live = true;
          const res = await api("/api/settings", {
            method: "PATCH",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(patch),
          });
          if (res && res.idle_mode !== undefined) appConfig = res;
          if (item.applyMembers && !effModalGlobalOverridesCleared) {
            effModalGlobalOverridesCleared = true;
            const r2 = await api("/api/effects/reset-overrides", { method: "POST" });
            if (r2 && r2.config) appConfig = r2.config;
          }
          if (!isLive) {
            if (item.applyMembers) {
              await Promise.all([loadConfig(), loadControllers(), window.TetraPlugins?.loadAllStates()]);
            } else {
              await loadConfig();
            }
            renderHomeScenes();
            _setEffModalStatus("Saved", 1400);
          }
          return;
        }

        const baseBody = {};
        if (item.scope === "effect" || item.scope === "both") {
          baseBody.effect = clr ? null : d;
          baseBody.clear_effect = clr;
        }
        if ((item.scope === "transition" || item.scope === "both") && tr && authRole !== "guest") {
          if (tr.custom) {
            baseBody.transition = { on_ms: Math.round(tr.on_ms), off_ms: Math.round(tr.off_ms) };
            baseBody.clear_transition = false;
          } else {
            baseBody.transition = null;
            baseBody.clear_transition = true;
          }
        }
        if (isLive) baseBody.live = true;

        if (t.kind === "group") {
          await api(`/api/groups/${encodeURIComponent(t.groupId)}/state`, {
            method: "PATCH",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ ...baseBody, apply_to_members: !!item.applyMembers }),
          });
          if (!isLive) {
            if (item.applyMembers) {
              await Promise.all([loadConfig(), loadControllers(), window.TetraPlugins?.loadAllStates()]);
            } else {
              await loadConfig();
            }
            renderHomeScenes();
            _setEffModalStatus("Saved", 1400);
          }
        } else if (t.pluginId) {
          const mod = window.TetraPlugins?.get(t.pluginId);
          if (mod && typeof mod.patchLight === "function") {
            await mod.patchLight(t, baseBody, isLive);
          }
          if (!isLive) {
            renderHomeScenes();
            _setEffModalStatus("Saved", 1400);
          }
        } else if (t.kind === "virtual") {
          const res = await api(`/api/virtual-strips/${encodeURIComponent(t.virtualId)}`, {
            method: "PATCH",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(baseBody),
          });
          if (res && res.virtual_strip && appConfig && Array.isArray(appConfig.virtual_strips)) {
            const idx = appConfig.virtual_strips.findIndex((v) => v.id === t.virtualId);
            if (idx >= 0) appConfig.virtual_strips[idx] = res.virtual_strip;
          }
          if (!isLive) {
            renderHomeGroups();
            renderHomeStrips();
            renderHomeScenes();
            _setEffModalStatus("Saved", 1400);
          }
        } else if (t.kind === "zone") {
          await api(`/api/controllers/${encodeURIComponent(t.ctrlId)}/strips/${t.stripIdx}/zones/${t.zoneIdx}`, {
            method: "PATCH",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(baseBody),
          });
          if (!isLive) {
            await loadControllers();
            renderHomeScenes();
            _setEffModalStatus("Saved", 1400);
          }
        } else {
          await api(`/api/controllers/${encodeURIComponent(t.ctrlId)}/strips/${t.stripIdx}`, {
            method: "PATCH",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(baseBody),
          });
          if (!isLive) {
            await loadControllers();
            renderHomeScenes();
            _setEffModalStatus("Saved", 1400);
          }
        }
      } catch (err) {
        if (!isLive) {
          _setEffModalStatus("");
          toast("Update failed: " + err.message);
        }
      }
    },
    { final: immediate }
  );
}

function _resetEffModalDirty() {
  effModalDirty = { effect: false, transition: false, meta: false };
  effModalGlobalOverridesCleared = false;
  if (_effMetaDebounceTimer) {
    clearTimeout(_effMetaDebounceTimer);
    _effMetaDebounceTimer = null;
  }
  _setEffModalStatus("");
}

function _mountEffModalIconPicker(curIcon, fallbackSpec) {
  const sec = document.getElementById("effIconSection");
  const picker = document.getElementById("effIconPicker");
  effModalIcon = curIcon || "";
  if (sec && picker && window.TetraIcons && authRole !== "guest") {
    sec.classList.remove("hidden");
    window.TetraIcons.renderIconPicker(
      picker,
      effModalIcon,
      (chosen) => {
        effModalIcon = chosen || "";
        if (effModalTarget?.kind === "group") {
          effModalDirty.meta = true;
          _flushEffModalPendingMeta(false);
        } else {
          _pushEffModalLightIcon(effModalIcon);
        }
      },
      fallbackSpec
    );
  } else if (sec) {
    sec.classList.add("hidden");
  }
}

window.openLightEffectEditor = function (targetId) {
  const light = getAllHomeLights().find((l) => l.id === targetId);
  if (!light) return;
  if (authRole === "guest" && (light.isPrivate || light.disabled)) return;
  _flushEffModalPendingMeta(true);
  _resetEffModalDirty();
  const grpOv = findGroupOverrideForLight(targetId);
  const grpTr = findGroupTransitionForLight(targetId);
  const gOn = appConfig?.power_on_ms ?? 650;
  const gOff = appConfig?.power_off_ms ?? 800;
  const inhOn = grpTr?.transition?.on_ms ?? gOn;
  const inhOff = grpTr?.transition?.off_ms ?? gOff;
  effModalTarget = {
    kind: light.kind,
    pluginId: light.pluginId || "",
    virtualId: light.virtualId || "",
    id: light.id,
    ctrlId: light.ctrlId,
    stripIdx: light.stripIdx,
    zoneIdx: light.zoneIdx,
    channelId: light.channelId,
    kasaId: light.kasaId,
    name: light.name,
  };
  _initEffModalDraft(light.effect, grpOv?.effect || _getGlobalEffectiveEffect());
  effModalTransition = {
    custom: hasCustomTransition(light.transition),
    on_ms: light.transition?.on_ms ?? inhOn,
    off_ms: light.transition?.off_ms ?? inhOff,
  };
  effModalVisibility = _normVis(light.ownVisibility, light.ownPrivate);
  effModalMinVisibility = _normVis(light.parentVisibility, light.parentPrivate);
  effModalInheritVisNote = effModalMinVisibility !== "public"
    ? (light.kind === "virtual"
      ? `Inherited minimum (${effModalMinVisibility}) from a merged strip or light.`
      : `Inherited minimum (${effModalMinVisibility}) from parent node/GPIO.`)
    : "";
  effModalPrivate = effModalVisibility !== "public";
  document.getElementById("effModalTitle").textContent = light.name;
  document.getElementById("effModalSub").textContent = grpOv
    ? `${light.parent} · Inherits "${grpOv.name}" (${describeEffect(grpOv.effect)}) · Updates in real time`
    : `${light.parent} · Updates in real time`;

  const inheritPill = document.getElementById("effInheritPill");
  const inheritLbl = grpOv ? `Inherit from ${grpOv.name}` : "Inherit from Global";
  if (inheritPill) {
    inheritPill.classList.remove("hidden");
    inheritPill.textContent = inheritLbl;
  }
  const resetBtn = document.getElementById("btnEffResetGlobal");
  if (resetBtn) {
    resetBtn.classList.remove("hidden");
    resetBtn.textContent = inheritLbl;
  }
  const globalNote = document.getElementById("effGlobalNote");
  if (globalNote) {
    globalNote.textContent = grpOv
      ? `Inherits its effect automatically from "${grpOv.name}" (${describeEffect(grpOv.effect)}).`
      : `Inherits its effect automatically from the Global default (${describeEffect(_getGlobalEffectiveEffect())}).`;
  }

  _syncEffModalTabsForRole(false);
  document.getElementById("effGroupMetaSection")?.classList.add("hidden");
  document.getElementById("effTransitionSection")?.classList.remove("hidden");
  document.getElementById("effGroupApplyRow")?.classList.add("hidden");

  const trInhPill = document.getElementById("effTrInheritPill");
  const trInhNote = document.getElementById("effTrInheritNote");
  if (trInhPill) trInhPill.textContent = grpTr ? `Inherit (${grpTr.name})` : "Inherit from Global";
  if (trInhNote) {
    trInhNote.textContent = grpTr
      ? `Inherits ${fmtFadeMs(inhOn)} on / ${fmtFadeMs(inhOff)} off from "${grpTr.name}".`
      : `Inherits ${fmtFadeMs(gOn)} on / ${fmtFadeMs(gOff)} off from Global settings.`;
  }

  // White balance override for LED strips & parent GPIO strip for zones
  const wbSec = document.getElementById("effWbSection");
  const wbZoneNote = document.getElementById("effWbZoneNote");
  effModalWb = null;
  effModalWbStrip = null;
  if (authRole !== "guest" && (light.kind === "strip" || light.kind === "zone")) {
    const ctrlItem = controllersCache.find((x) => x.config.id === light.ctrlId);
    const stObj = ctrlItem?.config?.strips?.[light.stripIdx];
    if (stObj) {
      effModalWb = normalizeWhiteBalance(stObj.white_balance);
      effModalWbStrip = {
        ctrlId: light.ctrlId,
        stripIdx: light.stripIdx,
        stripId: stObj.id || "",
        stripType: stObj.strip_type || "ws281x",
        label: stObj.name || `GPIO ${stObj.pin}`,
      };
      wbSec?.classList.remove("hidden");
      if (wbZoneNote) {
        if (light.kind === "zone") {
          wbZoneNote.textContent = `Applies to the shared parent GPIO strip (${effModalWbStrip.label}).`;
          wbZoneNote.classList.remove("hidden");
        } else {
          wbZoneNote.classList.add("hidden");
        }
      }
      _effModalPendingWb = true;
    } else {
      _effModalPendingWb = false;
      wbSec?.classList.add("hidden");
    }
  } else {
    _effModalPendingWb = false;
    wbSec?.classList.add("hidden");
  }

  const curIcon = (appConfig && appConfig.light_icons && appConfig.light_icons[light.id]) || "";
  effModalIcon = curIcon;
  _effModalPendingIconSpec = { curIcon, fallbackSpec: { name: light.name, kind: light.pluginId || light.kind, supportsDimming: light.supportsDimming } };

  const defOpenSec = document.getElementById("effDefaultOpenSection");
  document.getElementById("effGroupDeleteSection")?.classList.add("hidden");
  const vsSec = document.getElementById("effVirtualStripSection");
  if (vsSec) {
    const showVs = light.kind === "virtual" && authRole !== "guest";
    vsSec.classList.toggle("hidden", !showVs);
    if (showVs) {
      const sumEl = document.getElementById("effVirtualStripSummary");
      if (sumEl) sumEl.textContent = _formatVirtualStripChain(light.segments || []);
    }
  }
  const defOpenCb = document.getElementById("effDefaultOpenToggle");
  if (defOpenSec) defOpenSec.classList.toggle("hidden", authRole === "guest");
  if (defOpenCb) {
    defOpenCb.checked = Array.isArray(appConfig?.default_open_lights) && appConfig.default_open_lights.includes(light.id);
  }
  _effModalPendingDefOpenLight = authRole === "guest" ? null : light;

  const disSec = document.getElementById("effDisabledSection");
  const disCb = document.getElementById("effDisabledToggle");
  const disHint = document.getElementById("effDisabledHint");
  if (disSec) disSec.classList.toggle("hidden", authRole === "guest");
  if (disCb) {
    disCb.checked = !!light.ownDisabled || !!light.parentDisabled;
    disCb.disabled = !!light.parentDisabled;
  }
  if (disHint) {
    if (light.parentDisabled && !light.ownDisabled) {
      disHint.textContent = "Parent GPIO strip is disabled — re-enable the parent strip first.";
      disHint.classList.remove("hidden");
    } else if (light.parentDisabled) {
      disHint.textContent = "Parent GPIO strip is also disabled.";
      disHint.classList.remove("hidden");
    } else {
      disHint.textContent = "";
      disHint.classList.add("hidden");
    }
  }

  const privSec = document.getElementById("effPrivacySection");
  const privHint = document.getElementById("effPrivateHint");
  privSec?.classList.remove("hidden");
  _syncVisibilityPills("effVisibilityPills", effModalVisibility, effModalMinVisibility, privHint, effModalInheritVisNote);

  setEffectModalTab("effect");
  renderEffPresetsBar(true);
  syncEffectModalUi({ deferHeavy: true });
  document.getElementById("effectModal").classList.remove("hidden");
};

window.openGroupEffectEditor = function (groupId) {
  const groups = (appConfig && appConfig.groups) || [];
  const { byId, childrenByParent, depths } = buildGroupTreeMeta(groups);
  const grp = byId.get(groupId);
  if (!grp) return;
  const lightMap = new Map(getAllHomeLights().map((l) => [l.id, l]));
  if (authRole === "guest" && _isGroupPrivateEffective(grp, byId, lightMap)) return;
  _flushEffModalPendingMeta(true);
  _resetEffModalDirty();
  const inhEffGrp = findInheritedGroupEffect(grp, byId);
  const inhTrGrp = findInheritedGroupTransition(grp, byId);
  const gOn = appConfig?.power_on_ms ?? 650;
  const gOff = appConfig?.power_off_ms ?? 800;
  const inhOn = inhTrGrp?.transition?.on_ms ?? gOn;
  const inhOff = inhTrGrp?.transition?.off_ms ?? gOff;
  effModalTarget = { kind: "group", groupId: grp.id, name: grp.name };
  _initEffModalDraft(grp.effect, inhEffGrp?.effect || _getGlobalEffectiveEffect());
  effModalTransition = {
    custom: hasCustomTransition(grp.transition),
    on_ms: grp.transition?.on_ms ?? inhOn,
    off_ms: grp.transition?.off_ms ?? inhOff,
  };
  effModalWb = null;
  effModalWbStrip = null;
  effModalVisibility = _normVis(grp.visibility, grp.private);
  effModalMinVisibility = getGroupAncestorVisibility(grp, byId);
  effModalInheritVisNote = effModalMinVisibility !== "public" ? `Inherited minimum (${effModalMinVisibility}) from a parent group.` : "";
  effModalPrivate = effModalVisibility !== "public";

  const memberCount = (grp.members || []).length;
  document.getElementById("effModalTitle").textContent = grp.name;
  document.getElementById("effModalSub").textContent = `${memberCount} light${memberCount === 1 ? "" : "s"} · Updates in real time`;

  const inheritPill = document.getElementById("effInheritPill");
  const inheritLbl = inhEffGrp ? `Inherit from ${inhEffGrp.name}` : (grp.parent_id && byId.has(grp.parent_id) ? `Inherit from ${byId.get(grp.parent_id).name}` : "Inherit from Global");
  if (inheritPill) {
    inheritPill.classList.remove("hidden");
    inheritPill.textContent = inheritLbl;
  }
  const resetBtn = document.getElementById("btnEffResetGlobal");
  if (resetBtn) {
    resetBtn.classList.remove("hidden");
    resetBtn.textContent = inheritLbl;
  }
  const globalNote = document.getElementById("effGlobalNote");
  if (globalNote) {
    globalNote.textContent = inhEffGrp
      ? `Inherits its effect automatically from parent group "${inhEffGrp.name}" (${describeEffect(inhEffGrp.effect)}).`
      : `Inherits its effect automatically from the Global default (${describeEffect(_getGlobalEffectiveEffect())}).`;
  }

  _syncEffModalTabsForRole(false);
  document.getElementById("effGroupMetaSection")?.classList.remove("hidden");
  document.getElementById("effTransitionSection")?.classList.remove("hidden");
  document.getElementById("effWbSection")?.classList.add("hidden");

  const nameEl = document.getElementById("effGroupName");
  const descEl = document.getElementById("effGroupDesc");
  const sumEl = document.getElementById("effGroupMembersSummary");
  if (nameEl) nameEl.value = grp.name || "";
  if (descEl) descEl.value = grp.description || "";
  if (sumEl) {
    const lightMap = new Map(getAllHomeLights().map((l) => [l.id, l.name]));
    const names = (grp.members || []).map((id) => lightMap.get(id)).filter(Boolean);
    const preview = names.slice(0, 6).join(", ") + (names.length > 6 ? ` +${names.length - 6} more` : "");
    sumEl.textContent = names.length ? `Lights: ${preview}` : "No lights assigned yet.";
  }
  const canAddSub = (depths.get(grp.id) || 0) + 1 < MAX_GROUP_NESTING_DEPTH;
  document.getElementById("btnEffAddSubGroup")?.classList.toggle("hidden", !canAddSub);

  const trInhPill = document.getElementById("effTrInheritPill");
  const trInhNote = document.getElementById("effTrInheritNote");
  if (trInhPill) trInhPill.textContent = inhTrGrp ? `Inherit (${inhTrGrp.name})` : "Inherit from Global";
  if (trInhNote) {
    trInhNote.textContent = inhTrGrp
      ? `Inherits ${fmtFadeMs(inhOn)} on / ${fmtFadeMs(inhOff)} off from "${inhTrGrp.name}".`
      : `Inherits ${fmtFadeMs(gOn)} on / ${fmtFadeMs(gOff)} off from Global settings.`;
  }

  effModalIcon = grp.icon || "";
  _effModalPendingIconSpec = { curIcon: grp.icon || "", fallbackSpec: { name: grp.name, kind: "group", autoType: grp.auto_type || "" } };
  _effModalPendingWb = false;
  _effModalPendingDefOpenLight = null;

  document.getElementById("effDefaultOpenSection")?.classList.add("hidden");
  document.getElementById("effDisabledSection")?.classList.add("hidden");
  document.getElementById("effVirtualStripSection")?.classList.add("hidden");
  const privSec = document.getElementById("effPrivacySection");
  const privHint = document.getElementById("effPrivateHint");
  privSec?.classList.remove("hidden");
  _syncVisibilityPills("effVisibilityPills", effModalVisibility, effModalMinVisibility, privHint, effModalInheritVisNote);

  const delSec = document.getElementById("effGroupDeleteSection");
  if (delSec) delSec.classList.toggle("hidden", authRole === "guest");
  const descCount = getGroupDescendantIds(grp.id, childrenByParent).length;
  const delCascWrap = document.getElementById("effGroupDeleteCascadeWrap");
  const delCascCb = document.getElementById("effGroupDeleteCascade");
  const delCascLbl = document.getElementById("effGroupDeleteCascadeLabel");
  if (delCascWrap && delCascCb && delCascLbl) {
    delCascCb.checked = false;
    delCascWrap.classList.toggle("hidden", descCount === 0);
    delCascLbl.textContent = `Delete ${descCount} sub-group${descCount === 1 ? "" : "s"} too`;
  }

  const applyRow = document.getElementById("effGroupApplyRow");
  const applyCb = document.getElementById("effGroupApplyMembers");
  const applyLbl = document.getElementById("effGroupApplyLabel");
  applyRow?.classList.remove("hidden");
  if (applyCb) applyCb.checked = true;
  if (applyLbl) applyLbl.innerHTML = `Also update sub-groups &amp; individual lights <small class="muted">(clears their effect/fade overrides)</small>`;

  setEffectModalTab("effect");
  renderEffPresetsBar(true);
  syncEffectModalUi({ deferHeavy: true });
  document.getElementById("effectModal").classList.remove("hidden");
};

window.openGlobalEffectEditor = function () {
  _flushEffModalPendingMeta(true);
  _resetEffModalDirty();
  effModalTarget = { kind: "global", name: "Global Default" };
  const gEff = _getGlobalEffectiveEffect();
  _initEffModalDraft(gEff.mode === "off" ? { ...gEff, mode: "warm_white_shimmer" } : gEff, gEff);
  effModalTransition = null;
  effModalWb = null;
  effModalWbStrip = null;

  document.getElementById("effModalTitle").textContent = "Global Default Effect";
  document.getElementById("effModalSub").textContent = "Used by any group or light set to Inherit from Global · Updates in real time";
  document.getElementById("effInheritPill")?.classList.add("hidden");
  document.getElementById("btnEffResetGlobal")?.classList.add("hidden");
  _syncEffModalTabsForRole(true);
  document.getElementById("effDisabledSection")?.classList.add("hidden");
  document.getElementById("effGroupDeleteSection")?.classList.add("hidden");
  document.getElementById("effVirtualStripSection")?.classList.add("hidden");

  const applyRow = document.getElementById("effGroupApplyRow");
  const applyCb = document.getElementById("effGroupApplyMembers");
  const applyLbl = document.getElementById("effGroupApplyLabel");
  applyRow?.classList.remove("hidden");
  const isGuest = authRole === "guest";
  if (applyCb) applyCb.checked = isGuest;
  if (applyLbl) {
    applyLbl.innerHTML = isGuest
      ? `Also update all public groups &amp; lights <small class="muted">(clears public overrides; private rooms stay untouched)</small>`
      : `Also update all groups &amp; individual lights <small class="muted">(clears all custom overrides)</small>`;
  }

  setEffectModalTab("effect");
  renderEffPresetsBar(true);
  syncEffectModalUi({ deferHeavy: true });
  document.getElementById("effectModal").classList.remove("hidden");
};

function saveEffectModal() {
  _flushEffModalPendingMeta(true);
  closeModal("effectModal");
}

document.getElementById("btnEffSave")?.addEventListener("click", saveEffectModal);

window.applyModalShimmerPreset = function (name) {
  const p = SHIMMER_PRESETS[name];
  if (!p || !effModalDraft) return;
  effModalDraft.mode = "shimmer";
  effModalDraft.shimmer = { ...effModalDraft.shimmer, ...p };
  syncEffectModalUi();
  pushEffectModalLive(true);
};

document.querySelectorAll("#effModePills .pill").forEach((pill) => {
  pill.addEventListener("click", () => {
    if (!effModalDraft) return;
    effModalDraft.mode = pill.dataset.mode;
    const wantKind = pill.dataset.sourceKind;
    if (pill.dataset.mode === "pattern" && (wantKind === "gradient" || wantKind === "palette") && window.TetraColor) {
      const cfx = window.TetraColor.normalizeColorFx(effModalDraft.color_fx);
      const layers = window.TetraPattern && typeof window.TetraPattern.ensureLayers === "function"
        ? window.TetraPattern.ensureLayers(cfx)
        : (Array.isArray(cfx.layers) ? cfx.layers : []);
      const activeIdx = layers.length ? Math.max(0, layers.findIndex((l) => l && l.enabled !== false)) : -1;
      const curKind = activeIdx >= 0 ? layers[activeIdx].source_kind : cfx.source_kind;
      if (curKind !== wantKind) {
        const list = window.TetraColor.getAllSources(wantKind);
        const first = list.find((x) => window.TetraColor.isServerSyncedSource(x)) || list[0];
        const defPid = first && window.TetraColor.isServerSyncedSource(first)
          ? first.id
          : (wantKind === "palette" ? "pal_christmas" : "sunset");
        cfx.source_kind = wantKind;
        cfx.palette_id = defPid;
        cfx.stops = [];
        cfx.colors = [];
        if (window.TetraPattern && typeof window.TetraPattern.defaultLayer === "function") {
          const nextLayer = window.TetraPattern.defaultLayer(activeIdx >= 0 ? activeIdx : 0, {
            source_kind: wantKind,
            palette_id: defPid,
            linked: true,
          });
          if (activeIdx >= 0) layers[activeIdx] = nextLayer;
          else layers.push(nextLayer);
          cfx.layers = layers;
        }
        effModalDraft.color_fx = cfx;
      }
    }
    syncEffectModalUi();
    pushEffectModalLive(true);
  });
});

document.getElementById("btnEffResetGlobal")?.addEventListener("click", () => {
  if (!effModalDraft) return;
  _initEffModalDraft(buildDefaultEffectFromGlobal("global"), effModalInheritedBase);
  syncEffectModalUi();
  pushEffectModalLive(true);
});

// Effect presets event bindings
document.getElementById("btnEffSavePresetOpen")?.addEventListener("click", () => {
  if (authRole === "guest") return;
  const form = document.getElementById("effPresetSaveForm");
  const inp = document.getElementById("effPresetNameInput");
  if (!form) return;
  const willOpen = form.classList.contains("hidden");
  form.classList.toggle("hidden", !willOpen);
  if (willOpen && inp) {
    const payload = _buildEffModalPayload();
    if (!inp.value && payload && payload.mode !== "global") {
      inp.placeholder = `Preset name (e.g. ${describeEffect(payload)})…`;
    }
    inp.focus();
  }
});
document.getElementById("btnEffPresetSaveCancel")?.addEventListener("click", () => {
  document.getElementById("effPresetSaveForm")?.classList.add("hidden");
});
document.getElementById("btnEffPresetSaveConfirm")?.addEventListener("click", () => {
  _saveCurrentEffPreset();
});
document.getElementById("effPresetNameInput")?.addEventListener("keydown", (e) => {
  if (e.key === "Enter") {
    e.preventDefault();
    _saveCurrentEffPreset();
  } else if (e.key === "Escape") {
    document.getElementById("effPresetSaveForm")?.classList.add("hidden");
  }
});

function bindEffSlider(id, applyFn) {
  const el = document.getElementById(id);
  if (!el) return;
  const handle = (isFinal) => {
    if (!effModalDraft) return;
    applyFn(el.value, effModalDraft);
    syncEffectModalUi();
    // Update the edited slider's readout immediately (syncEffectModalUi skips busy sliders)
    const valId = id.replace(/Slider$/, "Val");
    const vEl = document.getElementById(valId);
    if (vEl && effModalDraft) {
      const d = effModalDraft;
      if (id === "effWwWarmthSlider") vEl.textContent = fmtKelvin(resolveWarmWhiteKelvin(d.warm_white));
      else if (id === "effWwBriSlider") vEl.textContent = d.warm_white.brightness;
      else if (id === "effSmIntSlider") vEl.textContent = Math.round(d.shimmer.intensity * 100) + "%";
      else if (id === "effSmSpdSlider") vEl.textContent = Number(d.shimmer.speed).toFixed(2) + "x";
      else if (id === "effSmSpkSlider") vEl.textContent = Math.round(d.shimmer.sparkle_density * 100) + "%";
      else if (id === "effSmShpSlider") vEl.textContent = Number(d.shimmer.sharpness).toFixed(1);
      else if (id === "effSmSprSlider") vEl.textContent = Math.round(d.shimmer.color_spread * 100) + "%";
      else if (id === "effSmFlwSlider") vEl.textContent = Math.round(d.shimmer.wave_flow * 100) + "%";
      else if (id === "effSmBstSlider") vEl.textContent = Math.round(d.shimmer.strobe_burst * 100) + "%";
      else if (id === "effTestSpeedSlider") vEl.textContent = Number(d.test_speed).toFixed(2) + "x";
      else if (id === "effTestFpsSlider") vEl.textContent = Math.round(d.test_fps) + " Hz";
    }
    pushEffectModalLive(isFinal);
  };
  el.addEventListener("input", () => handle(false));
  el.addEventListener("change", () => handle(true));
}

bindEffSlider("effWwWarmthSlider", (v, d) => {
  const k = Math.max(KELVIN_MIN, Math.min(KELVIN_MAX, Math.round(+v)));
  d.warm_white.kelvin = k;
  d.warm_white.warmth = kelvinToWarmth(k);
});
window.applyModalKelvinPreset = function (k) {
  if (!effModalDraft) return;
  const ck = Math.max(KELVIN_MIN, Math.min(KELVIN_MAX, Math.round(+k)));
  effModalDraft.warm_white.kelvin = ck;
  effModalDraft.warm_white.warmth = kelvinToWarmth(ck);
  const sl = document.getElementById("effWwWarmthSlider");
  const vl = document.getElementById("effWwWarmthVal");
  if (sl) sl.value = ck;
  if (vl) vl.textContent = fmtKelvin(ck);
  pushEffectModalLive(true);
};
bindEffSlider("effWwBriSlider", (v, d) => { d.warm_white.brightness = +v; });

bindEffSlider("effSmIntSlider", (v, d) => { d.shimmer.intensity = +v / 100; });
bindEffSlider("effSmSpdSlider", (v, d) => { d.shimmer.speed = +v / 100; });
bindEffSlider("effSmSpkSlider", (v, d) => { d.shimmer.sparkle_density = +v / 100; });
bindEffSlider("effSmShpSlider", (v, d) => { d.shimmer.sharpness = +v / 10; });
bindEffSlider("effSmSprSlider", (v, d) => { d.shimmer.color_spread = +v / 100; });
bindEffSlider("effSmFlwSlider", (v, d) => { d.shimmer.wave_flow = +v / 100; });
bindEffSlider("effSmBstSlider", (v, d) => { d.shimmer.strobe_burst = +v / 100; });
document.getElementById("effSmPaletteSelect")?.addEventListener("change", (e) => {
  if (!effModalDraft) return;
  effModalDraft.shimmer.palette = e.target.value;
  syncEffectModalUi();
  pushEffectModalLive(true);
});
document.getElementById("effSmColorPicker")?.addEventListener("input", (e) => {
  if (!effModalDraft) return;
  effModalDraft.shimmer.base_color = hexToRgb(e.target.value);
  pushEffectModalLive(false);
});
document.getElementById("effSmColorPicker")?.addEventListener("change", (e) => {
  if (!effModalDraft) return;
  effModalDraft.shimmer.base_color = hexToRgb(e.target.value);
  pushEffectModalLive(true);
});

bindEffSlider("effTestSpeedSlider", (v, d) => { d.test_speed = +v / 100; });
bindEffSlider("effTestFpsSlider", (v, d) => { d.test_fps = +v; });
document.getElementById("effSolidColorPicker")?.addEventListener("input", (e) => {
  if (!effModalDraft) return;
  effModalDraft.solid_color = hexToRgb(e.target.value);
  pushEffectModalLive(false);
});
document.getElementById("effSolidColorPicker")?.addEventListener("change", (e) => {
  if (!effModalDraft) return;
  effModalDraft.solid_color = hexToRgb(e.target.value);
  pushEffectModalLive(true);
});

let _solidBlinkPreviewRaf = 0;
let _solidBlinkPreviewT0 = 0;
const _solidBlinkPreviewStore = new Map();

function _stopSolidBlinkPreview() {
  if (_solidBlinkPreviewRaf) {
    cancelAnimationFrame(_solidBlinkPreviewRaf);
    _solidBlinkPreviewRaf = 0;
  }
}

function _drawSolidBlinkPreview(now) {
  _solidBlinkPreviewRaf = 0;
  const canvas = document.getElementById("effSolidBlinkPreview");
  if (
    !canvas ||
    !canvas.isConnected ||
    canvas.offsetParent === null ||
    document.visibilityState !== "visible" ||
    !effModalDraft ||
    effModalDraft.mode !== "solid" ||
    !(effModalDraft.solid_blink && effModalDraft.solid_blink.enabled) ||
    !window.TetraColor
  ) {
    return;
  }
  if (!_solidBlinkPreviewT0) _solidBlinkPreviewT0 = now;
  const tSec = (now - _solidBlinkPreviewT0) / 1000;
  const n = 48;
  const lum = window.TetraColor.stepBlinkState(_solidBlinkPreviewStore, "solid_preview", n, tSec, effModalDraft.solid_blink);
  const ctx = canvas.getContext("2d");
  const w = canvas.width;
  const h = canvas.height;
  ctx.fillStyle = "#080b12";
  ctx.fillRect(0, 0, w, h);
  const rgb = effModalDraft.solid_color || [255, 190, 100];
  const cell = w / n;
  for (let i = 0; i < n; i++) {
    const l = lum ? lum[i] : 1;
    const r = Math.round((rgb[0] ?? 255) * l);
    const g = Math.round((rgb[1] ?? 190) * l);
    const b = Math.round((rgb[2] ?? 100) * l);
    ctx.fillStyle = `rgb(${r},${g},${b})`;
    ctx.fillRect(Math.floor(i * cell), 2, Math.max(1, Math.ceil(cell) - 1), h - 4);
  }
  _solidBlinkPreviewRaf = requestAnimationFrame(_drawSolidBlinkPreview);
}

function _startSolidBlinkPreview() {
  if (_solidBlinkPreviewRaf) return;
  _solidBlinkPreviewRaf = requestAnimationFrame(_drawSolidBlinkPreview);
}

document.getElementById("effSolidBlinkEnabled")?.addEventListener("change", (e) => {
  if (!effModalDraft || !window.TetraColor) return;
  effModalDraft.solid_blink = window.TetraColor.normalizeBlink(effModalDraft.solid_blink);
  effModalDraft.solid_blink.enabled = !!e.target.checked;
  if (!effModalDraft.solid_blink.enabled) _solidBlinkPreviewStore.clear();
  syncEffectModalUi();
  pushEffectModalLive(true);
});

const _bindSolidBlinkRange = (id, valId, fromSlider, fmt, field) => {
  const el = document.getElementById(id);
  const vl = document.getElementById(valId);
  if (!el) return;
  const apply = (isFinal) => {
    if (!effModalDraft || !window.TetraColor) return;
    effModalDraft.solid_blink = window.TetraColor.normalizeBlink(effModalDraft.solid_blink);
    const next = fromSlider(+el.value);
    effModalDraft.solid_blink[field] = next;
    if (vl) vl.textContent = fmt(next);
    pushEffectModalLive(isFinal);
  };
  el.addEventListener("input", () => apply(false));
  el.addEventListener("change", () => apply(true));
};
if (window.TetraColor) {
  _bindSolidBlinkRange("effSolidBlinkOffChance", "effSolidBlinkOffChanceVal", window.TetraColor.blinkChanceFromSlider, window.TetraColor.fmtBlinkChance, "off_chance");
  _bindSolidBlinkRange("effSolidBlinkOnChance", "effSolidBlinkOnChanceVal", window.TetraColor.blinkChanceFromSlider, window.TetraColor.fmtBlinkChance, "on_chance");
  _bindSolidBlinkRange("effSolidBlinkOnSpeed", "effSolidBlinkOnSpeedVal", window.TetraColor.twinkleSpeedFromSlider, window.TetraColor.fmtTwinkleSpeed, "on_speed");
  _bindSolidBlinkRange("effSolidBlinkOffSpeed", "effSolidBlinkOffSpeedVal", window.TetraColor.twinkleSpeedFromSlider, window.TetraColor.fmtTwinkleSpeed, "off_speed");
}

document.getElementById("effCustomEffectSelect")?.addEventListener("change", (e) => {
  if (!effModalDraft) return;
  effModalDraft.mode = "custom_effect";
  effModalDraft.custom_effect_id = e.target.value;
  const cObj = customEffectsCache.find((x) => x.id === e.target.value);
  effModalDraft.custom_effect_params = { ...(cObj?.slider_values || {}) };
  syncEffectModalUi();
  pushEffectModalLive(true);
});

// Per-light / Per-group On/Off Fade Speed controls (Admin only)
document.querySelectorAll("#effTrModePills .pill").forEach((pill) => {
  pill.addEventListener("click", () => {
    if (!effModalTransition) return;
    effModalTransition.custom = pill.dataset.trMode === "custom";
    syncEffectModalUi();
    pushEffectModalLive(true, "transition");
  });
});

window.applyModalFadePreset = function (onMs, offMs) {
  if (!effModalTransition) return;
  effModalTransition.custom = true;
  effModalTransition.on_ms = onMs;
  effModalTransition.off_ms = offMs;
  syncEffectModalUi();
  pushEffectModalLive(true, "transition");
};

["effTrOnSlider", "effTrOffSlider"].forEach((id) => {
  const el = document.getElementById(id);
  if (!el) return;
  const key = id === "effTrOnSlider" ? "on_ms" : "off_ms";
  const valId = id === "effTrOnSlider" ? "effTrOnVal" : "effTrOffVal";
  const handle = (isFinal) => {
    if (!effModalTransition) return;
    effModalTransition.custom = true;
    effModalTransition[key] = Math.round(+el.value);
    const vEl = document.getElementById(valId);
    if (vEl) vEl.textContent = fmtFadeMs(effModalTransition[key]);
    pushEffectModalLive(isFinal, "transition");
  };
  el.addEventListener("input", () => handle(false));
  el.addEventListener("change", () => handle(true));
});

function countLogicalStrips(ctrl) {
  let n = 0;
  for (const s of ctrl.strips || []) {
    if (!s.enabled || !s.count) continue;
    n += (s.zones && s.zones.length) ? s.zones.length : 1;
  }
  return n;
}

const LOCK_SVG_CLOSED = `<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><rect x="4" y="11" width="16" height="10" rx="2"/><path d="M8 11V7a4 4 0 0 1 8 0v4"/></svg>`;
const LOCK_SVG_OPEN = `<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="4" y="11" width="16" height="10" rx="2"/><path d="M8 11V7a4 4 0 0 1 7.4-2"/></svg>`;

window.toggleLightPrivate = async function (lightId) {
  const light = getAllHomeLights().find((l) => l.id === lightId);
  if (!light) return;
  const nextVal = !light.ownPrivate;
  const parentPrivate = !!light.parentPrivate;
  if (parentPrivate && nextVal) {
    toast("Already hidden from Guests because parent node/GPIO is Private (edit in Settings → Node)");
    return;
  }
  try {
    if (light.pluginId) {
      const mod = window.TetraPlugins?.get(light.pluginId);
      if (mod && typeof mod.patchLight === "function") {
        await mod.patchLight(light, { private: nextVal }, false);
      }
    } else if (light.kind === "virtual") {
      await api(`/api/virtual-strips/${encodeURIComponent(light.virtualId)}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ private: nextVal }),
      });
      await loadConfig();
    } else {
      const url =
        light.kind === "zone"
          ? `/api/controllers/${light.ctrlId}/strips/${light.stripIdx}/zones/${light.zoneIdx}`
          : `/api/controllers/${light.ctrlId}/strips/${light.stripIdx}`;
      await api(url, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ private: nextVal }),
      });
      await loadControllers();
    }
    if (parentPrivate && !nextVal) {
      toast("Light un-marked, but parent node/GPIO is still Private");
    } else {
      toast(nextVal ? "Hidden from Guest Mode (Private)" : "Visible in Guest Mode");
    }
  } catch (err) {
    toast("Privacy update failed: " + err.message);
  }
};

function renderLightEffectRow(light) {
  const isPriv = !!light.isPrivate;
  const isInherited = !!light.parentPrivate && !light.ownPrivate;
  const privTitle = isInherited
    ? "Private (inherited from parent node/GPIO — edit in Settings → Node)"
    : isPriv
    ? "Private — hidden from Guest Mode (click to make visible)"
    : "Visible to Guests (click to mark Private)";
  const privBtn = `<button type="button" class="tile-private-btn admin-only ${isPriv ? "is-private" : ""} ${isInherited ? "is-inherited" : ""}" title="${esc(privTitle)}" data-lid="${esc(light.id)}" onclick="toggleLightPrivate(this.dataset.lid)">${isPriv ? LOCK_SVG_CLOSED : LOCK_SVG_OPEN}</button>`;

  if (light.pluginId && light.supportsDimming === false) {
    return `
      <div class="tile-effect-row">
        <span class="muted" style="font-size:0.74rem; flex:1;">On/Off Switch · Non-Show</span>
        ${privBtn}
      </div>`;
  }

  const ownCustom = hasCustomEffect(light.effect);
  const grpOv = !ownCustom ? findGroupOverrideForLight(light.id) : null;
  let pillClass = "";
  let label = "Effect · Global";
  let dotStyle = "background:var(--muted);";

  if (ownCustom) {
    pillClass = "is-custom";
    label = describeEffect(light.effect);
    dotStyle = effectDotStyle(light.effect);
  } else if (grpOv) {
    pillClass = "is-group-inherited";
    label = `${grpOv.name} · ${describeEffect(grpOv.effect)}`;
    dotStyle = effectDotStyle(grpOv.effect);
  }

  const clearBtn = ownCustom
    ? `<button type="button" class="effect-clear-btn" title="Reset to inherit effect" data-lid="${esc(light.id)}" onclick="clearLightEffect(this.dataset.lid)">&times;</button>`
    : "";
  const fadeLbl = hasCustomTransition(light.transition) ? fmtFadeShort(light.transition) : "";
  const fadeTag = fadeLbl
    ? `<span class="badge admin-only" style="font-size:0.66rem; padding:1px 5px; flex-shrink:0;" title="Custom On/Off fade timing">${esc(fadeLbl)}</span>`
    : "";

  return `
    <div class="tile-effect-row">
      <button type="button" class="effect-pill-btn ${pillClass}" onclick="openLightEffectEditor('${esc(light.id)}')">
        <span class="effect-dot" style="${dotStyle}"></span>
        <span class="eff-label">${esc(label)}</span>
      </button>
      ${fadeTag}
      ${clearBtn}
      ${privBtn}
    </div>`;
}

function _lightTileSig(l, opts = {}) {
  const grpOv = !hasCustomEffect(l.effect) ? findGroupOverrideForLight(l.id) : null;
  const effSig = hasCustomEffect(l.effect)
    ? `own:${describeEffect(l.effect)}:${effectDotStyle(l.effect)}`
    : grpOv
    ? `grp:${grpOv.name}:${describeEffect(grpOv.effect)}:${effectDotStyle(grpOv.effect)}`
    : "global";
  const trSig = hasCustomTransition(l.transition) ? fmtFadeShort(l.transition) : "";
  const iconId = (appConfig && appConfig.light_icons && appConfig.light_icons[l.id]) || "";
  const inShow = _isLightInActiveShow(l);
  const showSig = inShow ? (activeShowPaused ? 2 : 1) : 0;
  const visSig = `${_normVis(l.visibility, l.isPrivate)}|${_normVis(l.ownVisibility, l.ownPrivate)}|${_normVis(l.parentVisibility, l.parentPrivate)}|${authRole === "guest" ? 1 : 0}`;
  const disSig = `${l.disabled ? 1 : 0}${l.ownDisabled ? 1 : 0}${l.parentDisabled ? 1 : 0}`;
  const arr = opts && opts.arrange ? opts.arrange : null;
  const arrSig = arr ? `A:${arr.groupId || ""}:${arr.isTop ? 1 : 0}:${arr.idx}/${arr.len}:${arr.canIndent ? 1 : 0}` : `N:${opts?.groupId || ""}:${opts?.isTopLevel ? 1 : 0}`;
  return `${l.kind}|${l.name}|${iconId}|${l.parentHint}|${l.online ? 1 : 0}|${visSig}|${disSig}|${arrSig}|${l.isSingle ? 1 : 0}|${l.supportsDimming ? 1 : 0}|${l.playbackStatus || ""}|${showSig}|${effSig}|${trSig}`;
}

function _matchesHomeLightsFilter(l, filter) {
  if (!filter || filter === "all") return true;
  if (filter === "led") return l.kind === "strip" || l.kind === "zone" || l.kind === "virtual";
  if (filter === "hue") return l.pluginId === "hue" || l.kind === "hue";
  if (filter === "kasa") return l.pluginId === "kasa" || l.kind === "kasa";
  return true;
}

function renderHomeStrips() {
  const grid = document.getElementById("homeStripsGrid");
  if (!grid) return;

  const allLights = getAllHomeLights();
  const allLightsBtn = document.getElementById("btnToggleHomeLightsView");
  if (allLightsBtn) {
    allLightsBtn.textContent = allLights.length ? `All Lights · ${allLights.length}` : "All Lights";
  }
  // Skip building/patching hidden individual light cards while the Groups view is active
  if (!_isStripsViewActive()) {
    syncMasterPowerToggle();
    return;
  }
  const lights = allLights.filter((l) => _matchesHomeLightsFilter(l, homeLightsFilter));
  const prepared = lights.map((l) => ({ l, sig: _lightTileSig(l) }));

  // Fast-path: patch switches, sliders, and colors in place so CSS slide transitions never snap
  const existing = Array.from(grid.children).filter((el) => el.dataset && el.dataset.lightId);
  if (
    existing.length === prepared.length &&
    prepared.length > 0 &&
    prepared.every((p, idx) => existing[idx].dataset.lightId === p.l.id && existing[idx].dataset.tileSig === p.sig)
  ) {
    prepared.forEach(({ l }, idx) => _patchLightRowInPlace(existing[idx], l));
    syncMasterPowerToggle();
    return;
  }

  // If a master switch slide animation is mid-flight, defer full innerHTML rebuild until it lands
  if (performance.now() < _masterAnimUntil && existing.length > 0) {
    clearTimeout(_deferredHomeRenderTimer);
    _deferredHomeRenderTimer = setTimeout(() => {
      renderHomeGroups();
      renderHomeStrips();
    }, Math.max(20, Math.ceil(_masterAnimUntil - performance.now()) + 10));
    return;
  }

  const nowStripRebuild = performance.now();
  for (const { l } of prepared) {
    _trackPowerFade(l.id, !!l.power, l.brightness ?? 255, _resolveLightFadeMs(l, !!l.power), { now: nowStripRebuild });
  }
  const tiles = prepared.map(({ l, sig }) => renderHueLightRow(l, { inGroup: false, sig }));
  const emptyMsg = allLights.length
    ? `<div class="muted">No lights match this filter.</div>`
    : `<div class="muted">No lights yet. Power on a TetraNode or configure one in <strong>Settings &rarr; Node</strong>.</div>`;
  grid.innerHTML = tiles.length ? tiles.join("") : emptyMsg;
  syncMasterPowerToggle();
}

function _markLightTilePowerUi(lightId, power, { instant = false } = {}) {
  const on = !!power;
  const light = getAllHomeLights().find((l) => l.id === lightId) || null;
  const savedBri = light?.brightness ?? 255;
  const fade = _trackPowerFade(lightId, on, savedBri, _resolveLightFadeMs(light, on), { instant });
  const eff = light ? _resolveEffectiveEffectForLight(light) : null;
  document.querySelectorAll(`.strip-tile[data-light-id="${_cssEsc(lightId)}"]`).forEach((tile) => {
    const cb = tile.querySelector('.power-switch input[type="checkbox"]');
    if (cb && cb.checked !== on) cb.checked = on;
    tile.classList.toggle("is-on", on);
    tile.classList.toggle("is-off", !on);
    _paintTileFadeState(tile, fade, on, savedBri);
    if (eff) {
      const showCtx = tile.classList.contains("is-in-show") ? { leafIds: [lightId], spaceKey: lightId } : null;
      const cState = _computeCardColorState(eff, on || !!fade, savedBri, showCtx);
      _applyCardVarsToEl(tile, cState.vars, on, cState.anim, !!fade);
    }
  });
}

// ---------------- VIRTUAL / COMBO STRIPS (MERGED ORDERED STRIPS) ----------------
let _vsDraftSegs = [];
let _vsDragIdx = -1;

function _getNonVirtualHomeLights() {
  return getAllHomeLights().filter((l) => l.kind !== "virtual");
}

function _formatVirtualStripChain(segments) {
  const byId = new Map(_getNonVirtualHomeLights().map((l) => [l.id, l]));
  const segs = Array.isArray(segments) ? segments : [];
  if (!segs.length) return "No strips or lights merged yet.";
  let totalLeds = 0;
  const parts = segs.map((seg) => {
    const m = byId.get(seg.target_id);
    const name = m ? m.name : `(missing: ${seg.target_id})`;
    const len = m ? (m.kind === "strip" || m.kind === "zone" ? Math.max(0, Number(m.ledCount) || 0) : 1) : 0;
    const gap = Math.max(0, Number(seg.gap_after) || 0);
    totalLeds += len + gap;
    let lbl = seg.reversed ? `${name} (⇄)` : name;
    if (gap > 0) lbl += ` +${gap}`;
    return lbl;
  });
  return `${parts.join(" → ")} · ${totalLeds} LED${totalLeds === 1 ? "" : "s"}`;
}

window.homeToggleVirtual = async function (virtualId, power) {
  const vs = (appConfig?.virtual_strips || []).find((v) => v.id === virtualId);
  const lightId = `virtual:${virtualId}`;
  const lObj = getAllHomeLights().find((l) => l.id === lightId);
  if (!vs || lObj?.disabled || (authRole === "guest" && lObj?.isPrivate)) {
    renderHomeGroups();
    renderHomeStrips();
    return;
  }
  const desired = !!power;
  _setPendingPower([lightId], desired, 2500);
  vs.power = desired;
  _markLightTilePowerUi(lightId, desired);
  renderHomeGroups();
  syncMasterPowerToggle(true);
  try {
    const res = await api(`/api/virtual-strips/${encodeURIComponent(virtualId)}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ power: desired }),
    });
    if (res && res.virtual_strip) {
      Object.assign(vs, res.virtual_strip);
    }
    _shrinkPendingPower([lightId], 220);
  } catch (e) {
    _clearPendingPower([lightId]);
    toast("Toggle failed: " + e.message);
    await loadConfig();
  }
};

window.homeBriVirtual = function (virtualId, brightness, isFinal = false) {
  const vs = (appConfig?.virtual_strips || []).find((v) => v.id === virtualId);
  const lightId = `virtual:${virtualId}`;
  const lObj = getAllHomeLights().find((l) => l.id === lightId);
  if (!vs || lObj?.disabled || (authRole === "guest" && lObj?.isPrivate)) {
    renderHomeGroups();
    renderHomeStrips();
    return;
  }
  const bri = Math.max(0, Math.min(255, Math.round(+brightness || 0)));
  const wasOff = !vs.power;
  if (bri === 0 && wasOff) {
    _syncLightBriVisuals(lightId, 0);
    return;
  }
  const turnOn = bri > 0 && wasOff;
  if (turnOn) {
    _snapPowerFade(lightId, true);
    vs.power = true;
    _markLightTilePowerUi(lightId, true);
  } else {
    _cancelPowerFade(lightId);
  }
  vs.brightness = bri;
  _syncLightBriVisuals(lightId, bri);
  if (lObj && (vs.power || bri > 0)) {
    const eff = _resolveEffectiveEffectForLight({ ...lObj, power: vs.power, brightness: bri });
    document.querySelectorAll(`.hue-card.hue-light-row.is-on[data-light-id="${_cssEsc(lightId)}"]`).forEach((tile) => {
      const cState = _computeCardColorState(eff, true, bri, null);
      _applyCardVarsToEl(tile, cState.vars, true, cState.anim);
    });
  }
  const body = turnOn ? { brightness: bri, power: true } : { brightness: bri };
  liveDispatch(
    `vbri:${virtualId}`,
    body,
    async (payload, isLive) => {
      try {
        const res = await api(`/api/virtual-strips/${encodeURIComponent(virtualId)}`, {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(isLive ? { ...payload, live: true } : payload),
        });
        if (res && res.virtual_strip) Object.assign(vs, res.virtual_strip);
      } catch (e) {
        if (!isLive) {
          toast("Brightness update failed: " + e.message);
          loadConfig();
        }
      }
    },
    { final: !!isFinal }
  );
};

function _virtualStripMemberNote(m) {
  if (!m) return "";
  if (m.kind === "kasa" && !m.canAnimate) {
    return m.supportsDimming ? "static only (enable Kasa animation)" : "relay/switch (static only)";
  }
  if (m.kind === "hue" && m.inEntertainment === false) {
    return "non-Entertainment (static only)";
  }
  return "";
}

function _renderVirtualStripEditorLists() {
  const segWrap = document.getElementById("vsSegmentsList");
  const pickWrap = document.getElementById("vsPickerList");
  const badge = document.getElementById("vsSummaryBadge");
  const allLights = _getNonVirtualHomeLights();
  const byId = new Map(allLights.map((l) => [l.id, l]));

  let totalLeds = 0;
  if (segWrap) {
    if (!_vsDraftSegs.length) {
      segWrap.innerHTML = `<div class="vs-empty">No strips added yet. Click any strip or light below to append it.</div>`;
    } else {
      segWrap.innerHTML = _vsDraftSegs
        .map((seg, idx) => {
          const m = byId.get(seg.target_id);
          const name = m ? m.name : seg.target_id;
          const isLed = m && (m.kind === "strip" || m.kind === "zone");
          const len = m ? (isLed ? Math.max(0, Number(m.ledCount) || 0) : 1) : 0;
          const gap = Math.max(0, Number(seg.gap_after) || 0);
          totalLeds += len + gap;
          const note = _virtualStripMemberNote(m);
          const meta = m
            ? `${m.parent || m.kind} · ${isLed ? `${len} LEDs` : "1 px"}${m.online ? "" : " · offline"}${note ? ` · ${note}` : ""}`
            : "Missing light (will be skipped)";
          return `
            <div class="vs-seg-row" draggable="true" data-vsi="${idx}">
              <span class="vs-drag-handle" title="Drag to reorder">&#8942;&#8942;</span>
              <span class="vs-seg-idx">${idx + 1}</span>
              <span class="vs-seg-info">
                <span class="vs-seg-name">${esc(name)}</span>
                <span class="muted vs-seg-meta">${esc(meta)}</span>
              </span>
              <button type="button" class="vs-seg-rev ${seg.reversed ? "active" : ""}" data-vsi="${idx}" title="${seg.reversed ? "Reversed (End → Start)" : "Normal (Start → End)"}">&harr;</button>
              <label class="vs-seg-gap" title="Optional dark spacer LEDs after this segment">
                <span>Gap</span>
                <input type="number" class="vs-gap-inp" data-vsi="${idx}" min="0" max="512" step="1" value="${gap}" />
              </label>
              <span class="vs-seg-acts">
                <button type="button" class="tpat-mini-btn vs-mv-up" data-vsi="${idx}" ${idx === 0 ? "disabled" : ""} title="Move up">&uarr;</button>
                <button type="button" class="tpat-mini-btn vs-mv-dn" data-vsi="${idx}" ${idx === _vsDraftSegs.length - 1 ? "disabled" : ""} title="Move down">&darr;</button>
                <button type="button" class="tpat-mini-btn vs-rm" data-vsi="${idx}" title="Remove">&times;</button>
              </span>
            </div>`;
        })
        .join("");

      segWrap.querySelectorAll(".vs-seg-row").forEach((row) => {
        row.addEventListener("dragstart", (ev) => {
          _vsDragIdx = +row.dataset.vsi;
          row.classList.add("is-dragging");
          ev.dataTransfer.effectAllowed = "move";
          try { ev.dataTransfer.setData("text/plain", String(_vsDragIdx)); } catch (_) {}
        });
        row.addEventListener("dragend", () => {
          _vsDragIdx = -1;
          segWrap.querySelectorAll(".vs-seg-row").forEach((r) => r.classList.remove("is-dragging", "is-drop-over"));
        });
        row.addEventListener("dragover", (ev) => {
          if (_vsDragIdx < 0) return;
          ev.preventDefault();
          row.classList.add("is-drop-over");
        });
        row.addEventListener("dragleave", () => row.classList.remove("is-drop-over"));
        row.addEventListener("drop", (ev) => {
          ev.preventDefault();
          row.classList.remove("is-drop-over");
          const to = +row.dataset.vsi;
          if (_vsDragIdx < 0 || _vsDragIdx === to) return;
          const [moved] = _vsDraftSegs.splice(_vsDragIdx, 1);
          _vsDraftSegs.splice(to, 0, moved);
          _vsDragIdx = -1;
          _renderVirtualStripEditorLists();
        });
      });
      segWrap.querySelectorAll(".vs-seg-rev").forEach((btn) => {
        btn.addEventListener("click", () => {
          const i = +btn.dataset.vsi;
          _vsDraftSegs[i].reversed = !_vsDraftSegs[i].reversed;
          _renderVirtualStripEditorLists();
        });
      });
      segWrap.querySelectorAll(".vs-gap-inp").forEach((inp) => {
        inp.addEventListener("change", () => {
          const i = +inp.dataset.vsi;
          _vsDraftSegs[i].gap_after = Math.max(0, Math.min(512, Math.round(+inp.value || 0)));
          _renderVirtualStripEditorLists();
        });
      });
      segWrap.querySelectorAll(".vs-mv-up").forEach((btn) => {
        btn.addEventListener("click", () => {
          const i = +btn.dataset.vsi;
          if (i <= 0) return;
          [_vsDraftSegs[i - 1], _vsDraftSegs[i]] = [_vsDraftSegs[i], _vsDraftSegs[i - 1]];
          _renderVirtualStripEditorLists();
        });
      });
      segWrap.querySelectorAll(".vs-mv-dn").forEach((btn) => {
        btn.addEventListener("click", () => {
          const i = +btn.dataset.vsi;
          if (i >= _vsDraftSegs.length - 1) return;
          [_vsDraftSegs[i + 1], _vsDraftSegs[i]] = [_vsDraftSegs[i], _vsDraftSegs[i + 1]];
          _renderVirtualStripEditorLists();
        });
      });
      segWrap.querySelectorAll(".vs-rm").forEach((btn) => {
        btn.addEventListener("click", () => {
          _vsDraftSegs.splice(+btn.dataset.vsi, 1);
          _renderVirtualStripEditorLists();
        });
      });
    }
  }
  if (badge) {
    badge.textContent = `${_vsDraftSegs.length} part${_vsDraftSegs.length === 1 ? "" : "s"} · ${totalLeds} LED${totalLeds === 1 ? "" : "s"}`;
  }

  if (pickWrap) {
    const q = (document.getElementById("vsPickerSearch")?.value || "").trim().toLowerCase();
    const counts = new Map();
    for (const s of _vsDraftSegs) counts.set(s.target_id, (counts.get(s.target_id) || 0) + 1);
    const filtered = allLights.filter((l) => !q || l.name.toLowerCase().includes(q) || (l.parent || "").toLowerCase().includes(q));
    if (!filtered.length) {
      pickWrap.innerHTML = `<div class="vs-empty">No matching strips or lights.</div>`;
    } else {
      pickWrap.innerHTML = filtered
        .map((l) => {
          const c = counts.get(l.id) || 0;
          const isLed = l.kind === "strip" || l.kind === "zone";
          const sz = isLed ? `${l.ledCount || 0} LEDs` : "1 px";
          const note = _virtualStripMemberNote(l);
          return `
            <div class="vs-pick-row ${c > 0 ? "is-added" : ""}${note ? " is-static-note" : ""}" data-lid="${esc(l.id)}" role="button" tabindex="0"${note ? ` title="Preserved as a spacer; ${esc(note)}"` : ""}>
              <span class="vs-seg-info">
                <span class="vs-seg-name">${esc(l.name)}</span>
                <span class="muted vs-seg-meta">${esc(l.parent || l.kind)} · ${sz}${l.online ? "" : " · offline"}${note ? ` · ${esc(note)}` : ""}</span>
              </span>
              <span class="btn btn-sm btn-subtle" style="pointer-events:none;">${c > 0 ? `Added (${c}) +` : "+ Add"}</span>
            </div>`;
        })
        .join("");
      pickWrap.querySelectorAll(".vs-pick-row").forEach((row) => {
        const add = () => {
          if (_vsDraftSegs.length >= 64) { toast("Maximum 64 segments per combo strip"); return; }
          _vsDraftSegs.push({ target_id: row.dataset.lid, reversed: false, gap_after: 0 });
          _renderVirtualStripEditorLists();
        };
        row.addEventListener("click", add);
        row.addEventListener("keydown", (ev) => {
          if (ev.key === "Enter" || ev.key === " ") { ev.preventDefault(); add(); }
        });
      });
    }
  }
}

window.openVirtualStripEditor = function (virtualId = "") {
  if (authRole === "guest") return;
  const existing = virtualId ? (appConfig?.virtual_strips || []).find((v) => v.id === virtualId) : null;
  document.getElementById("vsEditId").value = existing ? existing.id : "";
  document.getElementById("vsModalTitle").textContent = existing ? "Edit Combo Strip" : "New Combo Strip";
  document.getElementById("vsNameInput").value = existing ? (existing.name || "") : "";
  document.getElementById("vsPickerSearch").value = "";
  document.getElementById("vsAddToHomeWrap")?.classList.toggle("hidden", !!existing);
  const addHomeCb = document.getElementById("vsAddToHome");
  if (addHomeCb) addHomeCb.checked = true;
  document.getElementById("btnVsDelete")?.classList.toggle("hidden", !existing);
  _vsDraftSegs = existing
    ? (existing.segments || []).map((s) => ({
        target_id: s.target_id,
        reversed: !!s.reversed,
        gap_after: Math.max(0, Number(s.gap_after) || 0),
        start_led: s.start_led ?? null,
        stop_led: s.stop_led ?? null,
      }))
    : [];
  _renderVirtualStripEditorLists();
  document.getElementById("virtualStripModal")?.classList.remove("hidden");
  document.getElementById("vsNameInput")?.focus();
};

async function deleteVirtualStripById(virtualId, modalToClose = "") {
  const existing = (appConfig?.virtual_strips || []).find((v) => v.id === virtualId);
  if (!existing) return;
  if (!window.confirm(`Delete combo strip "${existing.name}"? The underlying strips and lights will stay intact.`)) return;
  try {
    const res = await api(`/api/virtual-strips/${encodeURIComponent(virtualId)}`, { method: "DELETE" });
    if (res && res.config) appConfig = res.config;
    if (modalToClose) closeModal(modalToClose);
    renderHomeGroups();
    renderHomeStrips();
    renderVirtualStripsNodes();
    syncMasterPowerToggle(true);
    toast(`Deleted combo strip "${existing.name}"`);
  } catch (e) {
    toast("Delete failed: " + e.message);
  }
}

function renderVirtualStripsNodes() {
  const wrap = document.getElementById("virtualStripsNodesWrap");
  if (!wrap) return;
  if (authRole === "guest") {
    wrap.innerHTML = "";
    return;
  }
  const list = Array.isArray(appConfig?.virtual_strips) ? appConfig.virtual_strips : [];
  if (!list.length) {
    wrap.innerHTML = "";
    return;
  }
  wrap.innerHTML = `
    <div class="card vs-nodes-card">
      <div class="card-head" style="margin-bottom:4px;">
        <div>
          <h3 style="margin:0; font-size:0.98rem;">Combo / Merged Strips</h3>
          <div class="muted" style="font-size:0.75rem; margin-top:2px;">Virtual strips combining multiple strips, zones, or lights end-to-end into one continuous effect.</div>
        </div>
        <span class="badge">${list.length}</span>
      </div>
      <div class="vs-nodes-list">
        ${list
          .map(
            (vs) => `
          <div class="vs-nodes-row">
            <div style="flex:1 1 200px; min-width:0;">
              <div style="display:flex; align-items:center; gap:6px; flex-wrap:wrap;">
                <strong style="font-size:0.86rem;">${esc(vs.name)}</strong>
                <span class="badge ${vs.power ? "badge-ok" : ""}" style="font-size:0.65rem;">${vs.disabled ? "Disabled" : vs.power ? "Active" : "Standby"}</span>
              </div>
              <div class="vs-nodes-chain">${esc(_formatVirtualStripChain(vs.segments))}</div>
            </div>
            <div class="btn-row" style="gap:6px;">
              <button type="button" class="btn btn-sm" data-vid="${esc(vs.id)}" onclick="openVirtualStripEditor(this.dataset.vid)">Edit</button>
              <button type="button" class="btn btn-sm btn-danger" data-vid="${esc(vs.id)}" onclick="deleteVirtualStripById(this.dataset.vid)">Delete</button>
            </div>
          </div>`
          )
          .join("")}
      </div>
    </div>`;
}

document.getElementById("btnAddVirtualStrip")?.addEventListener("click", () => openVirtualStripEditor(""));
document.getElementById("vsPickerSearch")?.addEventListener("input", _renderVirtualStripEditorLists);
document.getElementById("btnVsReverseAll")?.addEventListener("click", () => {
  if (!_vsDraftSegs.length) return;
  _vsDraftSegs = _vsDraftSegs.slice().reverse().map((s) => ({ ...s, reversed: !s.reversed }));
  _renderVirtualStripEditorLists();
});
document.getElementById("btnVsDelete")?.addEventListener("click", () => {
  const vid = document.getElementById("vsEditId")?.value || "";
  if (vid) deleteVirtualStripById(vid, "virtualStripModal");
});
document.getElementById("btnEffEditVirtualStrip")?.addEventListener("click", () => {
  const vid = effModalTarget?.kind === "virtual" ? effModalTarget.virtualId : "";
  if (!vid) return;
  closeModal("effectModal");
  openVirtualStripEditor(vid);
});
document.getElementById("btnEffDeleteVirtualStrip")?.addEventListener("click", () => {
  const vid = effModalTarget?.kind === "virtual" ? effModalTarget.virtualId : "";
  if (vid) deleteVirtualStripById(vid, "effectModal");
});
document.getElementById("virtualStripForm")?.addEventListener("submit", async (e) => {
  e.preventDefault();
  const name = (document.getElementById("vsNameInput")?.value || "").trim();
  const id = (document.getElementById("vsEditId")?.value || "").trim();
  if (!name) { toast("Enter a name"); return; }
  if (!_vsDraftSegs.length) { toast("Add at least one strip or light to merge"); return; }
  const btn = document.getElementById("btnVsSave");
  const addToHome = !id && !!document.getElementById("vsAddToHome")?.checked;
  await withButtonSpinner(btn, "Saving…", async () => {
    try {
      const res = await api("/api/virtual-strips", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ id, name, segments: _vsDraftSegs, add_to_home: addToHome }),
      });
      if (res && res.config) appConfig = res.config;
      closeModal("virtualStripModal");
      renderHomeGroups();
      renderHomeStrips();
      renderVirtualStripsNodes();
      syncMasterPowerToggle(true);
      toast(id ? `Updated combo strip "${name}"` : `Created combo strip "${name}"`);
    } catch (err) {
      toast("Save failed: " + err.message);
    }
  });
});

window.homeTogglePluginLight = async function (pluginId, lightId, power) {
  const mod = window.TetraPlugins?.get(pluginId);
  const light = getAllHomeLights().find((l) => l.id === lightId);
  if (light?.disabled || (authRole === "guest" && light?.isPrivate)) {
    renderHomeGroups();
    renderHomeStrips();
    return;
  }
  if (mod && light && typeof mod.toggleLight === "function") {
    _setPendingPower([lightId], !!power, 2500);
    try {
      await mod.toggleLight(light, !!power);
      _shrinkPendingPower([lightId], 220);
    } catch (e) {
      _clearPendingPower([lightId]);
      throw e;
    }
  }
};

window.homeBriPluginLight = function (pluginId, lightId, brightness, isFinal = false) {
  const mod = window.TetraPlugins?.get(pluginId);
  const light = getAllHomeLights().find((l) => l.id === lightId);
  if (light?.disabled || (authRole === "guest" && light?.isPrivate)) {
    renderHomeGroups();
    renderHomeStrips();
    return;
  }
  if (brightness > 0) _snapPowerFade(lightId, true);
  else _cancelPowerFade(lightId);
  if (mod && light && typeof mod.setLightBrightness === "function") {
    mod.setLightBrightness(light, brightness, !!isFinal);
  }
  _syncLightBriVisuals(lightId, brightness);
  if (light && (light.power || brightness > 0)) {
    const eff = _resolveEffectiveEffectForLight(light);
    document.querySelectorAll(`.hue-card.hue-light-row.is-on[data-light-id="${_cssEsc(lightId)}"]`).forEach((tile) => {
      const showCtx = tile.classList.contains("is-in-show") ? { leafIds: [lightId], spaceKey: lightId } : null;
      const cState = _computeCardColorState(eff, true, brightness, showCtx);
      _applyCardVarsToEl(tile, cState.vars, true, cState.anim);
    });
  }
};

// Smart strip power toggle: never gets stuck behind a disabled parent node
window.homeToggleStrip = async function (ctrlId, stripIdx, zoneIdx, isSingleOnNode, turnOn) {
  const item = controllersCache.find((x) => x.config.id === ctrlId);
  if (!item) return;
  const c = item.config;
  const desired = !!turnOn;
  const lightId = zoneIdx >= 0 ? `zone:${ctrlId}:${stripIdx}:${zoneIdx}` : `strip:${ctrlId}:${stripIdx}`;
  const lObj = getAllHomeLights().find((l) => l.id === lightId);
  if (lObj?.disabled || (authRole === "guest" && lObj?.isPrivate)) {
    renderHomeGroups();
    renderHomeStrips();
    return;
  }
  _setPendingPower([lightId], desired, 2500);

  // Optimistic local state + instant Master Power Toggle reaction
  const sObj = (c.strips || []).find((s, idx) => (s.strip_idx ?? idx) === stripIdx);
  if (isSingleOnNode) {
    c.enabled = desired;
    if (desired && sObj) {
      sObj.power = true;
      if (zoneIdx >= 0) {
        const zObj = (sObj.zones || []).find((z, idx) => (z.zone_idx ?? idx) === zoneIdx);
        if (zObj) zObj.power = true;
      }
    }
  } else {
    if (desired) c.enabled = true;
    if (sObj) {
      if (zoneIdx >= 0) {
        if (desired) sObj.power = true;
        const zObj = (sObj.zones || []).find((z, idx) => (z.zone_idx ?? idx) === zoneIdx);
        if (zObj) zObj.power = desired;
      } else {
        sObj.power = desired;
      }
    }
  }
  _markLightTilePowerUi(lightId, desired);
  renderHomeGroups();
  syncMasterPowerToggle(true);

  try {
    if (isSingleOnNode) {
      // Single strip on node -> toggle node power cleanly (instant blackout on off)
      if (turnOn) {
        if (zoneIdx >= 0) {
          await api(`/api/controllers/${ctrlId}/strips/${stripIdx}/zones/${zoneIdx}`, {
            method: "PATCH",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ power: true }),
          });
        }
        await api(`/api/controllers/${ctrlId}/strips/${stripIdx}`, {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ power: true }),
        });
      }
      await api(`/api/controllers/${ctrlId}/power`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ enabled: turnOn }),
      });
    } else {
      // Multi-strip node: if parent node was OFF and user turns one strip ON, wake node cleanly
      if (turnOn && !c.enabled) {
        await api(`/api/controllers/${ctrlId}/power`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ enabled: true }),
        });
      }
      if (zoneIdx >= 0) {
        if (turnOn) {
          await api(`/api/controllers/${ctrlId}/strips/${stripIdx}`, {
            method: "PATCH",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ power: true }),
          });
        }
        await api(`/api/controllers/${ctrlId}/strips/${stripIdx}/zones/${zoneIdx}`, {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ power: turnOn }),
        });
      } else {
        await api(`/api/controllers/${ctrlId}/strips/${stripIdx}`, {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ power: turnOn }),
        });
      }
    }
    await loadControllers();
    _shrinkPendingPower([lightId], 220);
  } catch (e) {
    _clearPendingPower([lightId]);
    toast("Toggle failed: " + e.message);
    await loadControllers();
  }
};

window.homeBriStrip = function (ctrlId, stripIdx, zoneIdx, brightness, isFinal = false) {
  const lblId = zoneIdx >= 0 ? `hbri-${ctrlId}-${stripIdx}-${zoneIdx}` : `hbri-${ctrlId}-${stripIdx}`;
  const lightId = zoneIdx >= 0 ? `zone:${ctrlId}:${stripIdx}:${zoneIdx}` : `strip:${ctrlId}:${stripIdx}`;
  const lObj = getAllHomeLights().find((l) => l.id === lightId);
  if (lObj?.disabled || (authRole === "guest" && lObj?.isPrivate)) {
    renderHomeGroups();
    renderHomeStrips();
    return;
  }
  const item = controllersCache.find((x) => x.config.id === ctrlId);
  const c = item?.config;
  const st = c?.strips?.[stripIdx];
  const zn = zoneIdx >= 0 ? st?.zones?.[zoneIdx] : null;
  const cWasOn = !!(c && c.enabled);
  const sWasOn = !!(st && st.power);
  const zWasOn = zoneIdx < 0 || !!(zn && zn.power);
  const wasOff = !(cWasOn && sWasOn && zWasOn);
  if (brightness === 0 && wasOff) {
    _syncLightBriVisuals(lightId, 0);
    return;
  }
  const turnOn = brightness > 0 && wasOff;
  if (turnOn) _snapPowerFade(lightId, true);
  else _cancelPowerFade(lightId);
  _syncLightBriVisuals(lightId, brightness);
  if (st) {
    if (turnOn && c) {
      c.enabled = true;
      st.power = true;
    }
    if (zoneIdx >= 0) {
      if (zn) {
        zn.brightness = brightness;
        if (turnOn) zn.power = true;
      }
    } else {
      st.brightness = brightness;
    }
  }
  if (turnOn) {
    _markLightTilePowerUi(lightId, true, { instant: true });
    renderHomeGroups();
    syncMasterPowerToggle(true);
  } else {
    const lightObj = getAllHomeLights().find((l) => l.id === lightId);
    if (lightObj) {
      const eff = _resolveEffectiveEffectForLight(lightObj);
      document.querySelectorAll(`.hue-card.hue-light-row.is-on[data-light-id="${_cssEsc(lightId)}"]`).forEach((tile) => {
        const showCtx = tile.classList.contains("is-in-show") ? { leafIds: [lightId], spaceKey: lightId } : null;
        const cState = _computeCardColorState(eff, true, brightness, showCtx);
        _applyCardVarsToEl(tile, cState.vars, true, cState.anim);
      });
    }
  }
  liveDispatch(
    lblId,
    {
      brightness,
      power: turnOn,
      needStripOn: turnOn && zoneIdx >= 0 && !sWasOn,
      needCtrlOn: turnOn && !cWasOn,
    },
    async (payload, isLive) => {
      try {
        const url = zoneIdx >= 0
          ? `/api/controllers/${ctrlId}/strips/${stripIdx}/zones/${zoneIdx}`
          : `/api/controllers/${ctrlId}/strips/${stripIdx}`;
        const body = { brightness: payload.brightness };
        if (payload.power) body.power = true;
        if (isLive) body.live = true;
        await api(url, {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
        });
        if (payload.needStripOn) {
          await api(`/api/controllers/${ctrlId}/strips/${stripIdx}`, {
            method: "PATCH",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ power: true }),
          });
        }
        if (payload.needCtrlOn) {
          await api(`/api/controllers/${ctrlId}/power`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ enabled: true }),
          });
        }
      } catch (e) {
        toast("Brightness failed: " + e.message);
      }
    },
    {
      final: !!isFinal,
      merge: (a, b) => ({
        brightness: b.brightness,
        power: !!(a.power || b.power),
        needStripOn: !!(a.needStripOn || b.needStripOn),
        needCtrlOn: !!(a.needCtrlOn || b.needCtrlOn),
      }),
    }
  );
};

// ---------------- NODES & GPIOs TAB: Hierarchy View ----------------
function isLegacyNodeFw(fwStr) {
  if (!fwStr) return false;
  const parts = String(fwStr).split(".");
  const maj = parseInt(parts[0], 10);
  const min = parseInt(parts[1] || "0", 10);
  if (Number.isNaN(maj) || Number.isNaN(min)) return true;
  return maj < 1 || (maj === 1 && min < 5);
}

function computeControllerStripRanges(ctrl) {
  const ranges = [];
  let xCursor = Math.max(1, +(ctrl?.fseq_start_channel) || 1);
  let ddpCursor = 0;
  let minX = null;
  let maxX = 0;
  for (const [si, s] of (ctrl?.strips || []).entries()) {
    const enabled = s.enabled !== false;
    const count = Math.max(0, +s.count || 0);
    const meta = stripTypeMeta(s.strip_type);
    const fseqBpp = meta.ch > 3 && s.fseq_mode !== "native" ? 3 : meta.ch;
    const xCount = count * fseqBpp;
    const ddpCount = count * meta.ch;
    const rawX = s.fseq_start_channel != null && s.fseq_start_channel !== "" ? +s.fseq_start_channel : null;
    const hasCustomX = rawX !== null && Number.isFinite(rawX) && rawX >= 1;
    const xStart = hasCustomX ? Math.floor(rawX) : xCursor;
    const xEnd = xCount > 0 ? xStart + xCount - 1 : xStart;
    const ddpStart = s.start_channel != null && +s.start_channel >= 0 ? Math.floor(+s.start_channel) : ddpCursor;
    const hasCustomDdp = enabled && count > 0 && ddpStart !== ddpCursor;
    const ddpEnd = ddpCount > 0 ? ddpStart + ddpCount - 1 : ddpStart;
    ranges.push({
      si,
      enabled,
      count,
      fseqBpp,
      ddpBpp: meta.ch,
      xStart,
      xEnd,
      xCount,
      hasCustomX,
      ddpStart,
      ddpEnd,
      ddpCount,
      hasCustomDdp,
    });
    if (enabled && count > 0) {
      if (minX === null || xStart < minX) minX = xStart;
      if (xEnd > maxX) maxX = xEnd;
      xCursor = xStart + xCount;
      ddpCursor = ddpStart + ddpCount;
    }
  }
  return {
    ranges,
    minX: minX !== null ? minX : Math.max(1, +(ctrl?.fseq_start_channel) || 1),
    maxX: minX !== null ? maxX : Math.max(1, +(ctrl?.fseq_start_channel) || 1),
    hasLit: minX !== null,
  };
}

function renderNodesTree() {
  if (typeof renderVirtualStripsNodes === "function") renderVirtualStripsNodes();
  const wrap = document.getElementById("nodesTree");
  if (!wrap || authRole === "guest") return;

  if (!controllersCache.length) {
    wrap._cardHtmlById = new Map();
    wrap.innerHTML = `<div class="card muted">No TetraNodes found yet. Power on a TetraNode on the same Wi-Fi, or click <strong>+ Add Node</strong>.</div>`;
    return;
  }

  // Detect overlapping/shared xLights channel ranges across nodes (informational; allowed for duplicates)
  const rangesByCtrl = new Map();
  for (const item of controllersCache) {
    rangesByCtrl.set(item.config.id, computeControllerStripRanges(item.config));
  }
  const sharedPeersByCtrl = new Map();
  for (let i = 0; i < controllersCache.length; i++) {
    const a = controllersCache[i].config;
    const ra = rangesByCtrl.get(a.id).ranges.filter((r) => r.enabled && r.xCount > 0);
    for (let j = i + 1; j < controllersCache.length; j++) {
      const b = controllersCache[j].config;
      const rb = rangesByCtrl.get(b.id).ranges.filter((r) => r.enabled && r.xCount > 0);
      const overlaps = ra.some((xa) => rb.some((xb) => xa.xStart <= xb.xEnd && xb.xStart <= xa.xEnd));
      if (overlaps) {
        if (!sharedPeersByCtrl.has(a.id)) sharedPeersByCtrl.set(a.id, []);
        if (!sharedPeersByCtrl.has(b.id)) sharedPeersByCtrl.set(b.id, []);
        sharedPeersByCtrl.get(a.id).push(b.name);
        sharedPeersByCtrl.get(b.id).push(a.name);
      }
    }
  }

  const nextCards = controllersCache
    .map((item) => {
      const c = item.config;
      const t = item.telemetry;
      const online = !!(t && t.online);
      const rtt = Number.isFinite(t?.rtt_us) ? (t.rtt_us / 1000).toFixed(2) + " ms" : "—";
      const skew = Number.isFinite(t?.skew_ppm) ? t.skew_ppm.toFixed(1) + " ppm" : "—";
      const buf = t && t.buf_cap != null ? `${t.buf_depth}/${t.buf_cap} (${t.lead_ms}ms)` : "—";
      const drops = t && t.dropped_late != null ? `${t.dropped_late}/${t.dropped_full}` : "—";
      const rssi = Number.isFinite(t?.rssi) ? `${t.rssi} dBm` : "—";
      const fw = t && t.fw ? `v${t.fw}` : "";
      const syncBadge =
        online && t.synced
          ? `<span class="badge badge-ok">SYNCED</span>`
          : online
          ? `<span class="badge badge-warn">SYNCING</span>`
          : `<span class="badge">OFFLINE</span>`;

      const fwStr = t && t.fw ? String(t.fw) : "";
      const isLegacyFw = isLegacyNodeFw(fwStr);
      const secMode = (t && t.sec_mode) || c.security_mode || "open";
      const secPaired = t ? !!t.sec_paired : c.security_mode !== "open";
      const keyMatch = t ? t.key_match : null;
      let secBadge = `<span class="badge">OPEN</span>`;
      if (isLegacyFw) {
        secBadge = `<span class="badge badge-warn" title="Upgrade to v1.5.0+ via OTA to enable hardware encryption">LEGACY</span>`;
      } else if (secPaired && keyMatch === false) {
        secBadge = `<span class="badge badge-sec-warn" title="Node key fingerprint does not match current Fleet Password">KEY MISMATCH</span>`;
      } else if (secPaired && secMode === "encrypted") {
        secBadge = `<span class="badge badge-sec-enc" title="Hardware AES-256-GCM encrypted DDP, HTTP, and OTA">ENCRYPTED</span>`;
      } else if (secPaired && secMode === "auth") {
        secBadge = `<span class="badge badge-sec-auth" title="HMAC-SHA256 authenticated HTTP, OTA, DDP, Sync &amp; Discovery">AUTH</span>`;
      } else if (online && !isLegacyFw) {
        secBadge = `<span class="badge" title="v1.5.0 security ready — click Security to pair">OPEN</span>`;
      }
      const hwSec = (t && t.hw_sec) || {};
      const hwChip = hwSec.chip_model ? `${hwSec.chip_model} r${hwSec.chip_rev || ""}` : "";
      const secErrTotal = t
        ? (t.sec_http_err || 0) + (t.sec_ddp_err || 0) + (t.sec_replay_drop || 0) + (t.sec_sync_err || 0) + (t.sec_disc_err || 0)
        : 0;

      const ctrlRangesInfo = rangesByCtrl.get(c.id) || computeControllerStripRanges(c);
      const { diffs: configDiffs, livePinByCfgPin } = computeNodeConfigDiffs(c, t);
      const gpiosHtml = (c.strips || [])
        .map((s, si) => ({ s, si, r: ctrlRangesInfo.ranges[si] }))
        .filter(({ s }) => s.enabled)
        .map(({ s, si, r }, enabledIdx) => {
          const meta = stripTypeMeta(s.strip_type);
          const swapTxt = s.swap_white === "ww_cw" ? " · WW↔CW" : s.swap_white === "w_first" ? " · W-first" : "";
          const wbTxt = formatWhiteBalanceSummary(s);
          const fseqBpp = r ? r.fseqBpp : meta.ch > 3 && s.fseq_mode !== "native" ? 3 : meta.ch;
          const xChCount = r ? r.xCount : s.count * fseqBpp;
          const ddpChCount = r ? r.ddpCount : s.count * meta.ch;
          const xStart = r ? r.xStart : c.fseq_start_channel || 1;
          const xEnd = r ? r.xEnd : xStart + Math.max(0, xChCount - 1);
          const ddpStart = r ? r.ddpStart : s.start_channel || 0;
          const customXTag = r?.hasCustomX ? " (custom)" : "";
          const ddpOffTag = r?.hasCustomDdp ? ` @ DDP ${ddpStart}` : "";
          const chInfo =
            ddpChCount !== xChCount
              ? ` · xLights Ch ${xStart}–${xEnd}${customXTag} (${fseqBpp}ch/px) · DDP ${ddpChCount} ch (${meta.ch}ch/px)${ddpOffTag}`
              : ` · xLights Ch ${xStart}–${xEnd}${customXTag} (${xChCount} ch)${ddpOffTag}`;
          const zones = s.zones || [];

          let leavesHtml = "";
          if (zones.length === 0) {
            const label = s.name || `Full Output`;
            leavesHtml = `
              <span class="strip-leaf ${s.disabled || s.power === false ? "leaf-off" : ""}">
                <span>${esc(label)}</span>
                ${s.disabled ? `<span class="badge badge-disabled" title="Disabled — locked off">Disabled</span>` : ""}
                ${_visBadgeHtml(_normVis(s.visibility, s.private), { mini: false })}
                <span class="strip-leaf-range">${s.count} LEDs (#0–${Math.max(0, s.count - 1)})</span>
                <span class="strip-leaf-ch">Ch ${xStart}–${xEnd}</span>
                <button type="button" class="leaf-light-btn" title="Light up this strip for 5s (Green=Start, Red=End)" onclick="quickPreviewStrip('${c.id}', ${si}, -1, '${esc(label)}')">Light</button>
              </span>`;
          } else {
            const covered = new Set();
            leavesHtml = zones
              .map((z, zi) => {
                const st = Math.max(0, Math.min(s.count, z.start_led));
                const en = Math.max(st, Math.min(s.count, z.stop_led));
                const zCount = Math.max(0, en - st);
                for (let p = st; p < en; p++) covered.add(p);
                const zChStart = xStart + st * fseqBpp;
                const zChEnd = en > st ? xStart + en * fseqBpp - 1 : zChStart;
                const zColor = ZONE_COLORS[zi % ZONE_COLORS.length];
                return `
                  <span class="strip-leaf ${s.disabled || z.disabled || !z.power ? "leaf-off" : ""}">
                    <span class="strip-swatch" style="background:${zColor};"></span>
                    <span>${esc(z.name)}${z.reversed ? " ↺" : ""}</span>
                    ${s.disabled || z.disabled ? `<span class="badge badge-disabled" title="${s.disabled && !z.disabled ? "Disabled via parent GPIO strip" : "Disabled — locked off"}">Disabled</span>` : ""}
                    ${_visBadgeHtml(_normVis(z.visibility, z.private), { mini: false })}
                    <span class="strip-leaf-range">${zCount} LEDs (#${st}–${Math.max(st, en - 1)})</span>
                    <span class="strip-leaf-ch">Ch ${zChStart}–${zChEnd}</span>
                    <button type="button" class="leaf-light-btn" title="Light up this strip for 5s (Green=Start, Red=End)" onclick="quickPreviewStrip('${c.id}', ${si}, ${zi}, '${esc(z.name)}')">Light</button>
                  </span>`;
              })
              .join("");
            const dark = Math.max(0, s.count - covered.size);
            if (dark > 0) {
              leavesHtml += `<span class="strip-leaf leaf-off"><span class="strip-leaf-range">${dark} uncovered (black)</span></span>`;
            }
          }

          const livePin = (+s.count || 0) > 0 ? livePinByCfgPin.get(Math.floor(+s.pin)) : undefined;
          const pinMismatchBadge =
            livePin != null && livePin !== Math.floor(+s.pin)
              ? `<span class="badge badge-warn" title="ESP32 is currently outputting on GPIO ${livePin} (Pi saved GPIO ${s.pin}) — click Push Config">Node: IO${livePin}</span>`
              : "";
          return `
            <div class="gpio-branch">
              <div class="gpio-branch-head">
                <div class="btn-row">
                  <span class="gpio-pill">GPIO ${s.pin}</span>
                  ${pinMismatchBadge}
                  <strong>${s.count} LEDs</strong>
                  ${zones.length > 0 && s.disabled ? `<span class="badge badge-disabled" title="Disabled — locked off">Disabled</span>` : ""}
                  ${zones.length > 0 ? _visBadgeHtml(_normVis(s.visibility, s.private), { mini: false }) : ""}
                  <span class="muted">${meta.short} · ${s.color_order}${swapTxt}${wbTxt}${s.reversed ? " · Rev" : ""}${chInfo}</span>
                </div>
              </div>
              <div class="strip-leaf-list">${leavesHtml}</div>
            </div>`;
        })
        .join("");

      const fseqChTotal = item.total_fseq_channels ?? item.total_channels;
      const ddpChTotal = item.total_channels ?? 0;
      const xRangeStart = ctrlRangesInfo.minX;
      const xRangeEnd = ctrlRangesInfo.maxX;
      const sharedPeers = sharedPeersByCtrl.get(c.id) || [];
      const sharedBadge = sharedPeers.length
        ? `<span class="badge badge-warn" title="Shares/overlaps xLights channels with: ${esc(sharedPeers.join(", "))}">SHARED CH</span>`
        : "";
      const relayCfgOn = !!c.relay_enabled;
      const relayTelemOn = !!(t && t.relay_enabled);
      const relayState = String((t && t.relay_state) || "disabled").toLowerCase();
      let relayBadge = "";
      let relayMetric = "";
      if (relayCfgOn || relayTelemOn) {
        const rPin = relayTelemOn ? (t.relay_pin ?? c.relay_pin ?? 18) : (c.relay_pin ?? 18);
        const rPs = relayTelemOn ? !!t.relay_power_save : !!c.relay_power_save;
        const rIdle = relayTelemOn ? (t.relay_idle_off_s ?? c.relay_idle_off_s ?? 300) : (c.relay_idle_off_s ?? 300);
        const rBoot = relayTelemOn ? (t.relay_boot_delay_ms ?? c.relay_boot_delay_ms ?? 250) : (c.relay_boot_delay_ms ?? 250);
        const psSuffix = rPs ? ` · sleep ${fmtRelayDuration(rIdle)} / ${rBoot}ms` : "";
        if (!online) {
          relayBadge = `<span class="badge" title="Power relay configured on GPIO ${rPin}">RELAY GPIO ${rPin}</span>`;
          relayMetric = `GPIO ${rPin} · offline${psSuffix}`;
        } else if (relayCfgOn && !relayTelemOn) {
          relayBadge = `<span class="badge badge-warn" title="Relay enabled in config — Save &amp; Push or update node to v1.6.5+">RELAY PENDING</span>`;
          relayMetric = `GPIO ${rPin} · pending push`;
        } else if (relayState === "on") {
          relayBadge = `<span class="badge badge-ok" title="Power relay energized (GPIO ${rPin})">RELAY ON</span>`;
          relayMetric = `GPIO ${rPin} · ON${psSuffix}`;
        } else if (relayState === "warming") {
          relayBadge = `<span class="badge badge-warn" title="Power relay energized — waiting ${rBoot} ms for strip boot">RELAY BOOTING</span>`;
          relayMetric = `GPIO ${rPin} · booting (${rBoot}ms)`;
        } else if (relayState === "off") {
          relayBadge = `<span class="badge" title="Power-saving sleep (GPIO ${rPin}) — wakes automatically when lights turn on">RELAY SLEEP</span>`;
          relayMetric = `GPIO ${rPin} · SLEEP${psSuffix}`;
        } else if (relayState === "conflict") {
          relayBadge = `<span class="badge badge-err" title="Relay GPIO ${rPin} is invalid or conflicts with a strip pin">RELAY CONFLICT</span>`;
          relayMetric = `GPIO ${rPin} · CONFLICT`;
        }
      }
      const ipLabel = c.ip ? esc(c.ip) : "No IP";
      const hasIp = !!c.ip;
      const interpLabel = !t
        ? "—"
        : t.frame_interp === false
        ? "OFF"
        : t.interp_fps > 0
        ? `${t.interp_fps} Hz`
        : t.max_interp_fps > 0
        ? `ON (max ${t.max_interp_fps} Hz)`
        : "ON";

      const driftBadge = configDiffs.length
        ? `<span class="badge badge-warn" title="Node settings differ from Pi:&#10;${esc(configDiffs.join("\n"))}">OUT OF SYNC</span>`
        : "";
      const _opBusy = (op) => _nodeBusyOps.get(`${c.id}:${op}`) || "";
      const _opBtn = (op, idle, attrs, extraCls = "") => {
        const lbl = _opBusy(op);
        if (lbl) {
          return `<button class="btn btn-sm ${extraCls} is-busy" disabled aria-busy="true"><span class="btn-spinner" aria-hidden="true"></span>${esc(lbl)}</button>`;
        }
        return `<button class="btn btn-sm ${extraCls}" ${attrs}>${idle}</button>`;
      };
      return {
        id: String(c.id || ""),
        html: `
        <div class="node-card ${!c.enabled ? "node-off" : ""}" data-ctrl-id="${esc(c.id)}">
          <div class="node-head">
            <div>
              <div class="node-title-row">
                <span class="status-dot ${online ? "on" : "off"}"></span>
                <span>${esc(c.name)}</span>
                ${syncBadge}
                ${secBadge}
                ${relayBadge}
                ${driftBadge}
                ${sharedBadge}
                ${_visBadgeHtml(_normVis(c.visibility, c.private), { mini: false, title: _normVis(c.visibility, c.private) === "invisible" ? "All lights on this node are hidden from Guest Mode" : "All lights on this node are read-only in Guest Mode" })}
                ${fw ? `<span class="badge">${fw}</span>` : ""}
                ${!c.enabled ? `<span class="badge badge-err">OFF</span>` : ""}
              </div>
              <div class="muted" style="margin-top:2px;">
                ${ipLabel} · ID ${esc(c.id)} · ${item.total_leds} LEDs · xLights Ch ${xRangeStart}–${xRangeEnd} (${fseqChTotal} ch) · DDP ${ddpChTotal} ch
              </div>
            </div>

            <div class="btn-row">
              ${configDiffs.length && hasIp ? _opBtn("push", "Push Config", `title="Push Pi's saved settings to this ESP32" onclick="pushControllerConfig('${esc(c.id)}', '${esc(c.name)}')"`, "btn-warn") : ""}
              <button class="btn btn-primary btn-sm" onclick="openControllerEditor('${esc(c.id)}')">Configure</button>
              <button class="btn btn-sm" title="Swap or replace hardware IP/MAC while preserving channels &amp; settings" onclick="openControllerTransferModal('${esc(c.id)}', 'replace')">Swap</button>
              <button class="btn btn-sm" title="Duplicate this node preserving channels &amp; settings with a new IP" onclick="openControllerTransferModal('${esc(c.id)}', 'duplicate')">Duplicate</button>
              <button class="btn btn-sm" onclick="openNodeSecurityModal('${esc(c.id)}')">Security</button>
              ${_opBtn("identify", "Identify", `${!hasIp ? "disabled" : ""} onclick="ctrlAction('${esc(c.id)}', 'identify')"`)}
              ${online && hasIp && relayState === "off" ? _opBtn("wake", "Wake", `title="Energize power relay immediately" onclick="ctrlAction('${esc(c.id)}', 'wake')"`) : ""}
              ${_opBtn("ota", "OTA", `${!hasIp ? "disabled" : ""} onclick="startSingleOta('${esc(c.id)}', '${esc(c.name)}')"`)}
              ${_opBtn("resync", "Resync", `${!hasIp ? "disabled" : ""} onclick="ctrlAction('${esc(c.id)}', 'resync')"`)}
              ${_opBtn("reboot", "Reboot", `${!hasIp ? "disabled" : ""} onclick="ctrlAction('${esc(c.id)}', 'reboot')"`)}
              ${_opBtn("remove", "Remove", `onclick="removeController('${esc(c.id)}')"`, "btn-danger")}
              <label class="power-switch" title="Node power">
                <input type="checkbox" ${c.enabled ? "checked" : ""} onchange="toggleControllerPower('${esc(c.id)}', '${esc(c.name)}', this.checked)" />
                <span class="power-slider"></span>
              </label>
            </div>
          </div>

          <div class="node-metrics">
            <span>RTT <strong>${rtt}</strong></span>
            <span>Skew <strong>${skew}</strong></span>
            <span>Buffer <strong>${buf}</strong></span>
            <span>RSSI <strong>${rssi}</strong></span>
            <span>Drops <strong>${drops}</strong></span>
            ${t ? `<span>Interp <strong>${interpLabel}</strong></span>` : ""}
            ${relayMetric ? `<span>Relay <strong>${esc(relayMetric)}</strong></span>` : ""}
            ${hwChip ? `<span>HW <strong>${esc(hwChip)} ${hwSec.hw_aes ? "AES+SHA" : ""}</strong></span>` : ""}
            ${!isLegacyFw && t ? `<span>Sec Err <strong>${secErrTotal}</strong></span>` : ""}
          </div>

          <div class="gpio-tree-list">
            ${gpiosHtml || '<div class="muted">No GPIO outputs configured</div>'}
          </div>
        </div>`,
      };
    });

  // Preserve DOM nodes & scroll anchoring when the controller order hasn't changed
  const existing = Array.from(wrap.children).filter((el) => el.dataset && el.dataset.ctrlId !== undefined);
  const sameOrder =
    existing.length === nextCards.length &&
    nextCards.every((card, idx) => existing[idx].dataset.ctrlId === card.id);
  if (sameOrder) {
    if (!wrap._cardHtmlById) wrap._cardHtmlById = new Map();
    nextCards.forEach((card, idx) => {
      if (wrap._cardHtmlById.get(card.id) === card.html) return;
      const tpl = document.createElement("template");
      tpl.innerHTML = card.html.trim();
      const fresh = tpl.content.firstElementChild;
      if (fresh) {
        existing[idx].replaceWith(fresh);
        wrap._cardHtmlById.set(card.id, card.html);
      }
    });
  } else {
    wrap._cardHtmlById = new Map(nextCards.map((c) => [c.id, c.html]));
    wrap.innerHTML = nextCards.map((c) => c.html).join("");
  }
}

window.toggleControllerPower = async function (id, name, enabled) {
  try {
    await api(`/api/controllers/${id}/power`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ enabled }),
    });
    toast(`${name} turned ${enabled ? "ON" : "OFF"}`);
    await loadControllers();
  } catch (e) {
    toast("Power toggle failed: " + e.message);
    await loadControllers();
  }
};

const _nodeBusyOps = new Map();
function setNodeOpBusy(id, op, label) {
  const key = `${id}:${op}`;
  if (label) _nodeBusyOps.set(key, label);
  else _nodeBusyOps.delete(key);
  renderControllers();
  if (op === "push" || op === "wake") renderSettingsRelayPanel();
}

function computeNodeConfigDiffs(c, t) {
  const diffs = [];
  const livePinByCfgPin = new Map();
  if (!c || !t || !t.online) return { diffs, livePinByCfgPin };

  if (Array.isArray(t.strips) && (t.strips.length > 0 || (t.total_leds || 0) === 0)) {
    // Mirror ControllerConfig.hardware_strips(): merge logical strips sharing a GPIO pin.
    const grouped = new Map();
    const pinOrder = [];
    for (const s of c.strips || []) {
      if (!s || s.enabled === false || (+s.count || 0) <= 0) continue;
      const pin = Math.floor(+s.pin);
      if (!grouped.has(pin)) {
        pinOrder.push(pin);
        grouped.set(pin, {
          pin,
          count: Math.floor(+s.count),
          strip_type: String(s.strip_type || "ws281x"),
          color_order: String(s.color_order || "GRB"),
          swap_white: String(s.swap_white || "none"),
          reversed: !!s.reversed,
        });
      } else {
        const g = grouped.get(pin);
        g.count += Math.floor(+s.count);
        g.reversed = false;
      }
    }
    const cfgStrips = pinOrder.map((p) => grouped.get(p));
    const liveStrips = t.strips.filter((s) => s && s.enabled !== false && (+s.count || 0) > 0);
    if (liveStrips.length !== cfgStrips.length) {
      diffs.push(`Enabled outputs: node has ${liveStrips.length}, Pi has ${cfgStrips.length}`);
    }
    const n = Math.min(cfgStrips.length, liveStrips.length);
    for (let i = 0; i < n; i++) {
      const cs = cfgStrips[i];
      const ls = liveStrips[i];
      const cPin = cs.pin;
      const lPin = Math.floor(+ls.pin);
      livePinByCfgPin.set(cPin, lPin);
      if (cPin !== lPin) {
        diffs.push(`Strip ${i + 1} pin: node has IO${lPin}, Pi has IO${cPin}`);
      }
      if (cs.count !== Math.floor(+ls.count)) {
        diffs.push(`Strip ${i + 1} count: node has ${ls.count}, Pi has ${cs.count}`);
      }
      if (cs.strip_type !== String(ls.strip_type || "ws281x")) {
        diffs.push(`Strip ${i + 1} type: node has ${ls.strip_type}, Pi has ${cs.strip_type}`);
      }
      if (cs.color_order !== String(ls.color_order || "GRB")) {
        diffs.push(`Strip ${i + 1} order: node has ${ls.color_order}, Pi has ${cs.color_order}`);
      }
      if (cs.swap_white !== String(ls.swap_white || "none")) {
        diffs.push(`Strip ${i + 1} white swap: node has ${ls.swap_white || "none"}, Pi has ${cs.swap_white}`);
      }
      if (cs.reversed !== !!ls.reversed) {
        diffs.push(`Strip ${i + 1} reversed: node has ${ls.reversed ? "yes" : "no"}, Pi has ${cs.reversed ? "yes" : "no"}`);
      }
    }
  }

  const cRelay = !!c.relay_enabled;
  const lRelay = !!t.relay_enabled;
  if (cRelay !== lRelay) {
    diffs.push(`Relay: node has ${lRelay ? "ON" : "OFF"}, Pi has ${cRelay ? "ON" : "OFF"}`);
  } else if (cRelay && lRelay) {
    if (Math.floor(c.relay_pin ?? 18) !== Math.floor(t.relay_pin ?? 18)) {
      diffs.push(`Relay pin: node has IO${t.relay_pin}, Pi has IO${c.relay_pin}`);
    }
    if ((c.relay_invert !== false) !== (t.relay_invert !== false)) {
      diffs.push(`Relay invert: node has ${t.relay_invert !== false ? "Active-Low" : "Active-High"}, Pi has ${c.relay_invert !== false ? "Active-Low" : "Active-High"}`);
    }
    if (!!c.relay_power_save !== !!t.relay_power_save) {
      diffs.push(`Relay power save: node has ${t.relay_power_save ? "ON" : "OFF"}, Pi has ${c.relay_power_save ? "ON" : "OFF"}`);
    }
  }

  const cEth = Math.trunc(c.eth_off_pin ?? -1);
  const lEth = Math.trunc(t.eth_off_pin ?? -1);
  if ((cEth >= 0 || lEth >= 0) && cEth !== lEth) {
    diffs.push(`Eth PHY off pin: node has ${lEth >= 0 ? "IO" + lEth : "off"}, Pi has ${cEth >= 0 ? "IO" + cEth : "off"}`);
  }

  return { diffs, livePinByCfgPin };
}

async function waitForNodeOnline(id, { prevUptime = null, prevPart = "", waitForReboot = true, requireNewPartition = !!prevPart, timeoutMs = 60000, onStage = null } = {}) {
  const deadline = Date.now() + timeoutMs;
  let sawOffline = false;
  let sawRebooted = !waitForReboot;
  const normId = String(id || "").toLowerCase().replace(/[^0-9a-f]/g, "");
  const findItem = () =>
    (controllersCache || []).find((x) => {
      const cid = String(x.config?.id || "").toLowerCase();
      return cid === String(id || "").toLowerCase() || (normId && cid.replace(/[^0-9a-f]/g, "") === normId);
    });

  await new Promise((r) => setTimeout(r, waitForReboot ? 2500 : 1200));
  while (Date.now() < deadline) {
    try {
      await loadControllers();
    } catch (_) {}
    const item = findItem();
    const t = item && item.telemetry;
    const online = !!(t && t.online);
    if (!online) {
      sawOffline = true;
    } else {
      const up = Number(t.uptime_s ?? 0);
      if (
        !sawRebooted &&
        (sawOffline ||
          (prevUptime != null && up < prevUptime) ||
          (prevPart && t.boot_partition && t.boot_partition !== prevPart) ||
          (prevUptime == null && up < 30))
      ) {
        sawRebooted = true;
      }
      if (sawRebooted) {
        if (t.ota_state === "pending_verify") {
          onStage?.("Verifying…");
        } else if (t.ota_state === "invalid" || t.ota_state === "aborted") {
          return { ok: false, rolledBack: true, item, telemetry: t, pendingVerify: false };
        } else if (requireNewPartition && prevPart && t.boot_partition && t.boot_partition === prevPart) {
          return { ok: false, rolledBack: true, unchangedPartition: true, item, telemetry: t, pendingVerify: false };
        } else {
          return { ok: true, item, telemetry: t, pendingVerify: false };
        }
      }
    }
    await new Promise((r) => setTimeout(r, 2000));
  }
  const last = findItem();
  const lt = last && last.telemetry;
  if (lt && lt.online && sawRebooted && lt.ota_state === "pending_verify") {
    return { ok: false, timedOut: true, item: last, telemetry: lt, pendingVerify: true };
  }
  return { ok: false, timedOut: true, item: last, telemetry: lt, pendingVerify: false };
}

window.pushControllerConfig = async function (id, name) {
  const key = `${id}:push`;
  if (_nodeBusyOps.has(key)) return;
  setNodeOpBusy(id, "push", "Pushing…");
  try {
    await api(`/api/controllers/${encodeURIComponent(id)}/push`, { method: "POST" });
    await loadControllers();
    toast(`Pushed config to ${name || "TetraNode"} — in sync`, 3600);
  } catch (e) {
    toast(`Push to ${name || "node"} failed: ${e.message}`, 4500);
  } finally {
    setNodeOpBusy(id, "push", "");
  }
};

window.applyNodeLiveConfigToEditor = function () {
  const id = document.getElementById("ctrlId")?.value;
  const found = (controllersCache || []).find((x) => x.config.id === id);
  const t = found && found.telemetry;
  if (!t || !t.online) return;
  if (Array.isArray(t.strips) && t.strips.length) {
    editingStrips = t.strips.map((ls, i) => {
      const prev = editingStrips[i] || {};
      return {
        ...prev,
        id: prev.id || ("st_" + Math.random().toString(16).slice(2, 10)),
        name: prev.name || "",
        enabled: ls.enabled !== false,
        power: prev.power !== false,
        brightness: prev.brightness ?? 255,
        pin: ls.pin ?? 16,
        count: ls.count ?? 100,
        strip_type: ls.strip_type || "ws281x",
        color_order: ls.color_order || "GRB",
        swap_white: ls.swap_white || "none",
        fseq_mode: prev.fseq_mode || "rgb_auto_white",
        rgb_only: !!prev.rgb_only,
        reversed: !!ls.reversed,
        start_channel: ls.start_channel ?? 0,
        white_balance: prev.white_balance || normalizeWhiteBalance(null),
        zones: Array.isArray(prev.zones) ? prev.zones : [],
      };
    });
    renderStripsEditor();
  }
  const enEl = document.getElementById("ctrlRelayEnabled");
  if (enEl) enEl.checked = !!t.relay_enabled;
  const pinEl = document.getElementById("ctrlRelayPin");
  if (pinEl) pinEl.value = t.relay_pin ?? 18;
  const invEl = document.getElementById("ctrlRelayInvert");
  if (invEl) invEl.checked = t.relay_invert !== false;
  const psEl = document.getElementById("ctrlRelayPowerSave");
  if (psEl) psEl.checked = !!t.relay_power_save;
  const ethEl = document.getElementById("ctrlEthOffPin");
  if (ethEl) ethEl.value = t.eth_off_pin ?? -1;
  updateControllerRelayUi();
  toast("Loaded live values from ESP32 — click Save & Push to confirm");
};

window.ctrlAction = async function (id, action) {
  if (_nodeBusyOps.has(`${id}:${action}`)) return;
  const found = (controllersCache || []).find((x) => x.config.id === id);
  const name = found?.config?.name || "node";
  const prevUptime = found?.telemetry?.uptime_s ?? null;
  const prevPart = found?.telemetry?.boot_partition || "";
  const busyLabels = {
    identify: "Blinking…",
    resync: "Resyncing…",
    reboot: "Rebooting…",
    rollback: "Rolling back…",
    wake: "Waking…",
  };
  setNodeOpBusy(id, action, busyLabels[action] || "Working…");
  try {
    await api(`/api/controllers/${encodeURIComponent(id)}/${action}`, { method: "POST" });
    if (action === "reboot" || action === "rollback") {
      const wr = await waitForNodeOnline(id, {
        prevUptime,
        prevPart,
        waitForReboot: true,
        requireNewPartition: action === "rollback",
        timeoutMs: 45000,
        onStage: (s) => setNodeOpBusy(id, action, s),
      });
      if (wr.ok) {
        const fwStr = wr.telemetry?.fw ? ` (v${wr.telemetry.fw})` : "";
        toast(`${name} is back online${fwStr}`, 3800);
      } else {
        toast(`${name} ${action} sent — still coming back online`, 4500);
      }
    } else {
      await loadControllers();
      toast(`${name}: '${action}' succeeded`);
    }
  } catch (e) {
    toast(`${name} ${action} failed: ${e.message}`, 4500);
  } finally {
    setNodeOpBusy(id, action, "");
  }
};

window.removeController = async function (id) {
  if (_nodeBusyOps.has(`${id}:remove`)) return;
  setNodeOpBusy(id, "remove", "Removing…");
  try {
    await api(`/api/controllers/${encodeURIComponent(id)}`, { method: "DELETE" });
    await loadControllers();
    toast("Node removed");
  } catch (e) {
    toast("Remove failed: " + e.message, 4500);
  } finally {
    setNodeOpBusy(id, "remove", "");
  }
};

// ---------------- NODE -> GPIO -> STRIPS MODAL EDITOR ----------------
document.getElementById("btnAddController").addEventListener("click", () => openControllerEditor(null));

window.openControllerEditor = function (id) {
  const found = controllersCache.find((x) => x.config.id === id);
  const c = found
    ? found.config
    : {
        id: "",
        name: "TetraNode",
        ip: "",
        enabled: true,
        fseq_start_channel: 1,
        max_brightness: 255,
        sync_interval_s: 60,
        strips: [{ name: "", enabled: true, power: true, brightness: 255, pin: 16, count: 100, strip_type: "ws281x", color_order: "GRB", swap_white: "none", fseq_mode: "rgb_auto_white", reversed: false, start_channel: 0, white_balance: normalizeWhiteBalance(null), zones: [] }],
      };

  document.getElementById("ctrlModalTitle").textContent = found ? `Configure ${c.name}` : "Add TetraNode";
  document.getElementById("ctrlId").value = c.id;
  document.getElementById("ctrlName").value = c.name;
  document.getElementById("ctrlIp").value = c.ip;
  document.getElementById("ctrlStartCh").value = c.fseq_start_channel;
  document.getElementById("ctrlMaxBri").value = c.max_brightness;
  document.getElementById("ctrlSyncInt").value = c.sync_interval_s;
  document.getElementById("ctrlEnabled").checked = c.enabled;
  const ctrlInterpEl = document.getElementById("ctrlFrameInterp");
  if (ctrlInterpEl) ctrlInterpEl.checked = c.frame_interp !== false;
  const ctrlVisEl = document.getElementById("ctrlVisibility");
  if (ctrlVisEl) ctrlVisEl.value = _normVis(c.visibility, c.private);
  const ctrlRelayEnEl = document.getElementById("ctrlRelayEnabled");
  if (ctrlRelayEnEl) ctrlRelayEnEl.checked = !!c.relay_enabled;
  const ctrlRelayPinEl = document.getElementById("ctrlRelayPin");
  if (ctrlRelayPinEl) ctrlRelayPinEl.value = c.relay_pin ?? 18;
  const ctrlRelayInvEl = document.getElementById("ctrlRelayInvert");
  if (ctrlRelayInvEl) ctrlRelayInvEl.checked = c.relay_invert !== false;
  const ctrlRelayPsEl = document.getElementById("ctrlRelayPowerSave");
  if (ctrlRelayPsEl) ctrlRelayPsEl.checked = !!c.relay_power_save;
  const ctrlRelayIdleEl = document.getElementById("ctrlRelayIdleOffSec");
  if (ctrlRelayIdleEl) ctrlRelayIdleEl.value = c.relay_idle_off_s ?? 300;
  const ctrlRelayBootEl = document.getElementById("ctrlRelayBootDelayMs");
  if (ctrlRelayBootEl) ctrlRelayBootEl.value = c.relay_boot_delay_ms ?? 250;
  const ctrlEthOffEl = document.getElementById("ctrlEthOffPin");
  if (ctrlEthOffEl) ctrlEthOffEl.value = c.eth_off_pin ?? -1;
  updateControllerRelayUi();

  let ddpCursorLoad = 0;
  editingStrips = (c.strips || []).map((s) => {
    const enabled = s.enabled !== false;
    const count = s.count ?? 100;
    const meta = stripTypeMeta(s.strip_type || "ws281x");
    const sc = s.start_channel != null ? Math.max(0, Math.floor(+s.start_channel)) : ddpCursorLoad;
    const customDdp = enabled && count > 0 && sc !== ddpCursorLoad;
    if (enabled && count > 0) ddpCursorLoad = sc + count * meta.ch;
    return {
      id: s.id || ("st_" + Math.random().toString(16).slice(2, 10)),
      name: s.name || "",
      enabled,
      power: s.power !== false,
      brightness: s.brightness ?? 255,
      pin: s.pin ?? 16,
      count,
      strip_type: s.strip_type || "ws281x",
      color_order: s.color_order || "GRB",
      swap_white: s.swap_white || "none",
      fseq_mode: s.fseq_mode || "rgb_auto_white",
      rgb_only: !!s.rgb_only,
      reversed: !!s.reversed,
      start_channel: sc,
      fseq_start_channel: s.fseq_start_channel != null && +s.fseq_start_channel >= 1 ? Math.floor(+s.fseq_start_channel) : null,
      _custom_ddp_start: customDdp,
      private: !!s.private,
      visibility: _normVis(s.visibility, s.private),
      disabled: !!s.disabled,
      white_balance: normalizeWhiteBalance(s.white_balance),
      zones: (s.zones || []).map((z) => ({
        id: z.id || ("zn_" + Math.random().toString(16).slice(2, 10)),
        name: z.name || "Strip",
        start_led: z.start_led ?? 0,
        stop_led: z.stop_led ?? 50,
        power: z.power !== false,
        brightness: z.brightness ?? 255,
        reversed: !!z.reversed,
        private: !!z.private,
        visibility: _normVis(z.visibility, z.private),
        disabled: !!z.disabled,
      })),
    };
  });
  if (!editingStrips.length) {
    editingStrips.push({ id: "st_" + Math.random().toString(16).slice(2, 10), name: "", enabled: true, power: true, brightness: 255, pin: 16, count: 100, strip_type: "ws281x", color_order: "GRB", swap_white: "none", fseq_mode: "rgb_auto_white", rgb_only: false, reversed: false, start_channel: 0, fseq_start_channel: null, _custom_ddp_start: false, private: false, disabled: false, white_balance: normalizeWhiteBalance(null), zones: [] });
  }
  editorWbPreviewCtrlId = c.id || "";
  editorWbPreviewDirty = false;
  editorPreview = { active: false, ctrlId: c.id || "", stripIdx: -1, zoneIdx: -1 };
  updatePreviewBanner();
  renderStripsEditor();
  const syncBanner = document.getElementById("ctrlSyncWarningBanner");
  if (syncBanner) {
    const { diffs } = found ? computeNodeConfigDiffs(c, found.telemetry) : { diffs: [] };
    if (diffs.length) {
      syncBanner.innerHTML = `
        <div class="ctrl-sync-banner-head">
          <strong>ESP32 config differs from Pi's saved settings</strong>
          <button type="button" class="btn btn-sm btn-subtle" onclick="applyNodeLiveConfigToEditor()">Load Live Values from Node</button>
        </div>
        <ul>${diffs.map((d) => `<li>${esc(d)}</li>`).join("")}</ul>
        <div class="muted" style="margin-top:4px;">Click <strong>Save &amp; Push to TetraNode</strong> below to send Pi's settings to the ESP32, or load the node's live values first.</div>`;
      syncBanner.classList.remove("hidden");
    } else {
      syncBanner.innerHTML = "";
      syncBanner.classList.add("hidden");
    }
  }
  document.getElementById("controllerModal").classList.remove("hidden");
};

// ---------------- LIVE STRIP LIGHT-UP PREVIEW ----------------
window.quickPreviewStrip = async function (ctrlId, stripIdx, zoneIdx, label) {
  try {
    await api(`/api/controllers/${ctrlId}/preview`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        active: true,
        highlight_strip: stripIdx,
        highlight_zone: zoneIdx,
        duration_sec: 5.0,
      }),
    });
    toast(`Lighting up "${label}" for 5s (Green = Start, Red = End)`);
  } catch (e) {
    toast("Light up failed: " + e.message);
  }
};

function updatePreviewBanner() {
  const banner = document.getElementById("previewBanner");
  const btnAll = document.getElementById("btnPreviewAllStrips");
  const btnStop = document.getElementById("btnPreviewStop");
  const ctrlId = document.getElementById("ctrlId").value || "";
  if (!banner || !btnAll || !btnStop) return;

  btnAll.disabled = !ctrlId;
  btnAll.classList.toggle("active", editorPreview.active && editorPreview.stripIdx < 0);
  btnStop.classList.toggle("hidden", !editorPreview.active);

  if (!editorPreview.active) {
    banner.classList.add("hidden");
    return;
  }
  banner.classList.remove("hidden");
  if (editorPreview.stripIdx < 0) {
    banner.innerHTML = `<span><strong>Live Light-Up (All Strips):</strong> Color-coded to match the strip bars below · Uncovered pixels stay black</span>`;
  } else {
    const s = editingStrips[editorPreview.stripIdx];
    const z = s && editorPreview.zoneIdx >= 0 ? (s.zones || [])[editorPreview.zoneIdx] : null;
    const label = z ? `${z.name || "Strip"} (GPIO ${s.pin})` : s ? `GPIO ${s.pin} (Full Output)` : "Strip";
    banner.innerHTML = `
      <span><strong>Lighting Up ${esc(label)}:</strong>
        <span class="legend-dot" style="background:#00ff44;"></span>Start LED &nbsp;
        <span class="legend-dot" style="background:#28d7ff;"></span>Strip Body &nbsp;
        <span class="legend-dot" style="background:#ff2222;"></span>End LED
      </span>`;
  }
}

function scheduleEditorPreviewPush() {
  if (!editorPreview.active || !editorPreview.ctrlId) return;
  const ctrlId = editorPreview.ctrlId;
  const payload = {
    active: true,
    strips: editingStrips,
    highlight_strip: editorPreview.stripIdx,
    highlight_zone: editorPreview.zoneIdx,
    duration_sec: 45.0,
  };
  liveDispatch(
    `editorPreview:${ctrlId}`,
    payload,
    async (body) => {
      try {
        await api(`/api/controllers/${ctrlId}/preview`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
        });
      } catch {
        // Ignore transient network blips while sliding
      }
    },
    { intervalMs: 25 }
  );
}

window.toggleEditorPreview = function (stripIdx, zoneIdx) {
  const ctrlId = document.getElementById("ctrlId").value || "";
  if (!ctrlId) return toast("Save the new node first before lighting up strips");

  const same =
    editorPreview.active &&
    editorPreview.ctrlId === ctrlId &&
    editorPreview.stripIdx === stripIdx &&
    editorPreview.zoneIdx === zoneIdx;

  if (same) {
    stopEditorPreview(true);
    return;
  }
  editorPreview = { active: true, ctrlId, stripIdx, zoneIdx };
  updatePreviewBanner();
  renderStripsEditor();
  scheduleEditorPreviewPush();
};

window.stopEditorPreview = async function (rerender = true) {
  clearTimeout(previewTimer);
  const ctrlId = editorPreview.ctrlId || document.getElementById("ctrlId").value || "";
  editorPreview = { active: false, ctrlId, stripIdx: -1, zoneIdx: -1 };
  updatePreviewBanner();
  if (rerender) renderStripsEditor();
  if (ctrlId) {
    try {
      await api(`/api/controllers/${ctrlId}/preview`, { method: "DELETE" });
    } catch {
      // Ignore
    }
  }
};

document.getElementById("btnPreviewAllStrips").addEventListener("click", () => toggleEditorPreview(-1, -1));
document.getElementById("btnPreviewStop").addEventListener("click", () => stopEditorPreview(true));
document.getElementById("ctrlStartCh").addEventListener("input", () => renderStripsEditor());

document.getElementById("btnAutoPackChannels")?.addEventListener("click", () => {
  for (const s of editingStrips) {
    s.fseq_start_channel = null;
    s._custom_ddp_start = false;
  }
  recalcStripOffsets(true);
  renderStripsEditor();
  toast("Auto-packed xLights & DDP channel offsets");
});

function recalcStripOffsets(forcePack = false) {
  const allAuto = forcePack || editingStrips.every((s) => !s._custom_ddp_start);
  if (allAuto) {
    // Group enabled strips by physical GPIO pin so shared pins occupy a single contiguous DDP range.
    const pinOrder = [];
    const byPin = new Map();
    for (const s of editingStrips) {
      if (!s.enabled || !(s.count > 0)) continue;
      const pin = Math.floor(+s.pin || 0);
      if (!byPin.has(pin)) {
        pinOrder.push(pin);
        byPin.set(pin, []);
      }
      byPin.get(pin).push(s);
    }
    let cursor = 0;
    for (const pin of pinOrder) {
      for (const s of byPin.get(pin)) {
        s.start_channel = cursor;
        cursor += s.count * stripTypeMeta(s.strip_type).ch;
      }
    }
    for (const s of editingStrips) {
      if (!s.enabled || !(s.count > 0)) s.start_channel = cursor;
    }
    return;
  }
  let cursor = 0;
  for (const s of editingStrips) {
    if (!s._custom_ddp_start) {
      s.start_channel = cursor;
    } else {
      s.start_channel = Math.max(0, Math.floor(+s.start_channel || 0));
    }
    if (s.enabled && s.count > 0) {
      cursor = s.start_channel + s.count * stripTypeMeta(s.strip_type).ch;
    }
  }
}

function buildCoverageBar(count, zones) {
  if (!count || !zones.length) return "";
  const segs = zones
    .map((z, zi) => {
      const s = Math.max(0, Math.min(count, z.start_led));
      const e = Math.max(s, Math.min(count, z.stop_led));
      const left = (s / count) * 100;
      const width = ((e - s) / count) * 100;
      const col = ZONE_COLORS[zi % ZONE_COLORS.length];
      return `<div class="coverage-seg" style="left:${left.toFixed(2)}%;width:${width.toFixed(2)}%;background:${col};opacity:${z.power ? 0.92 : 0.25};" title="${esc(z.name)}: LEDs ${s}–${Math.max(s, e - 1)}"></div>`;
    })
    .join("");
  return `<div class="coverage-bar" title="Colored = active strips, dark = black uncovered pixels">${segs}</div>`;
}

function renderStripsEditor() {
  const wrap = document.getElementById("stripsEditor");
  const ctrlId = document.getElementById("ctrlId").value || "";
  const nodeStartCh = Math.max(1, +document.getElementById("ctrlStartCh").value || 1);
  let xCursor = nodeStartCh;
  let totalXCh = 0;
  let maxXEnd = nodeStartCh;

  wrap.innerHTML = editingStrips
    .map((s, i) => {
      const meta = stripTypeMeta(s.strip_type);
      const hasWhite = meta.ch > 3 || s.strip_type === "ws2812_wwa";
      const fseqBpp = meta.ch > 3 && s.fseq_mode !== "native" ? 3 : meta.ch;
      const xChCount = (s.count || 0) * fseqBpp;
      const ddpChCount = (s.count || 0) * meta.ch;
      const autoXStart = xCursor;
      const hasCustomX = s.fseq_start_channel != null && +s.fseq_start_channel >= 1;
      const gpioXStart = hasCustomX ? Math.floor(+s.fseq_start_channel) : autoXStart;
      const gpioXEnd = gpioXStart + Math.max(0, xChCount - 1);
      const ddpStart = Math.max(0, Math.floor(+s.start_channel || 0));
      const ddpEnd = ddpStart + Math.max(0, ddpChCount - 1);
      if (s.enabled !== false && s.count > 0) {
        xCursor = gpioXStart + xChCount;
        totalXCh += xChCount;
        if (gpioXEnd > maxXEnd) maxXEnd = gpioXEnd;
      }

      const zones = s.zones || [];
      const maxEnd = Math.max(0, (s.count || 0) - 1);
      const gpioLit = editorPreview.active && editorPreview.stripIdx === i && editorPreview.zoneIdx < 0;

      const subzonesBody = zones.length
        ? buildCoverageBar(s.count, zones) +
          zones
            .map((z, zi) => {
              const st = Math.max(0, Math.min(s.count || 0, z.start_led));
              const en = Math.max(st, Math.min(s.count || 0, z.stop_led));
              const len = Math.max(0, en - st);
              const zEnd = Math.max(st, en - 1);
              const zChStart = gpioXStart + st * fseqBpp;
              const zChEnd = en > st ? gpioXStart + en * fseqBpp - 1 : zChStart;
              const zColor = ZONE_COLORS[zi % ZONE_COLORS.length];
              const isLit = editorPreview.active && editorPreview.stripIdx === i && editorPreview.zoneIdx === zi;
              return `
              <div class="subzone-card" style="border-left:3px solid ${zColor};">
                <div class="subzones-head">
                  <div class="btn-row">
                    <span class="strip-swatch" style="background:${zColor};"></span>
                    <strong style="color:var(--text);">${esc(z.name || `Strip ${zi + 1}`)}</strong>
                    <span class="muted">${len} LEDs (#${st}–${zEnd})</span>
                    <span class="strip-leaf-ch">xLights Ch ${zChStart}–${zChEnd}</span>
                  </div>
                  <div class="btn-row">
                    <button type="button" class="btn btn-sm btn-lightup ${isLit ? "active" : ""}" ${!ctrlId ? "disabled" : ""} onclick="toggleEditorPreview(${i}, ${zi})">${isLit ? "Lighting Up" : "Light Up"}</button>
                    <button type="button" class="btn btn-danger btn-sm" onclick="removeStripZone(${i}, ${zi})">Remove</button>
                  </div>
                </div>
                <div class="strip-grid">
                  <label>
                    <span>Strip Name</span>
                    <input type="text" value="${esc(z.name)}" placeholder="Top Half" onchange="updateStripZone(${i}, ${zi}, 'name', this.value, true)" />
                  </label>
                  <label>
                    <span>Start LED (0-based)</span>
                    <div class="range-nudge">
                      <button type="button" class="btn-nudge" onclick="nudgeStripZone(${i}, ${zi}, 'start_led', -1)">−</button>
                      <input type="number" min="0" max="${maxEnd}" value="${z.start_led}" onchange="updateStripZone(${i}, ${zi}, 'start_led', +this.value, true, true)" />
                      <button type="button" class="btn-nudge" onclick="nudgeStripZone(${i}, ${zi}, 'start_led', 1)">+</button>
                    </div>
                  </label>
                  <label>
                    <span>Stop LED (exclusive)</span>
                    <div class="range-nudge">
                      <button type="button" class="btn-nudge" onclick="nudgeStripZone(${i}, ${zi}, 'stop_led', -1)">−</button>
                      <input type="number" min="1" max="${Math.max(1, s.count || 1)}" value="${z.stop_led}" onchange="updateStripZone(${i}, ${zi}, 'stop_led', +this.value, true, true)" />
                      <button type="button" class="btn-nudge" onclick="nudgeStripZone(${i}, ${zi}, 'stop_led', 1)">+</button>
                    </div>
                  </label>
                  <label class="checkbox-label" style="padding-top:18px;">
                    <input type="checkbox" ${z.reversed ? "checked" : ""} onchange="updateStripZone(${i}, ${zi}, 'reversed', this.checked, false, true)" />
                    <span>Reversed</span>
                  </label>
                  <label style="min-width:110px;">
                    <span>Visibility</span>
                    <select onchange="updateStripZone(${i}, ${zi}, 'visibility', this.value, false, false)">
                      <option value="public" ${_normVis(z.visibility, z.private) === "public" ? "selected" : ""}>Public</option>
                      <option value="private" ${_normVis(z.visibility, z.private) === "private" ? "selected" : ""}>Private</option>
                      <option value="invisible" ${_normVis(z.visibility, z.private) === "invisible" ? "selected" : ""}>Invisible</option>
                    </select>
                  </label>
                </div>
                <div class="zone-sliders">
                  <div class="zone-slider-row">
                    <span>Start</span>
                    <input type="range" min="0" max="${maxEnd}" value="${st}" oninput="slideStripZone(${i}, ${zi}, 'start_led', +this.value)" onchange="renderStripsEditor()" />
                    <strong id="zsl-s-${i}-${zi}">${st}</strong>
                  </div>
                  <div class="zone-slider-row">
                    <span>Stop</span>
                    <input type="range" min="1" max="${Math.max(1, s.count || 1)}" value="${en}" oninput="slideStripZone(${i}, ${zi}, 'stop_led', +this.value)" onchange="renderStripsEditor()" />
                    <strong id="zsl-e-${i}-${zi}">${en}</strong>
                  </div>
                </div>
              </div>`;
            })
            .join("")
        : `
          <div class="strip-grid">
            <label>
              <span>Strip Name (shown on Home)</span>
              <input type="text" value="${esc(s.name || "")}" placeholder="e.g. Tree Lights or Star" onchange="updateStrip(${i}, 'name', this.value)" />
            </label>
            <div class="muted" style="padding-top:18px;">Covers all ${s.count} LEDs (0–${maxEnd}) · <span class="strip-leaf-ch">xLights Ch ${gpioXStart}–${gpioXEnd}</span></div>
          </div>`;

      return `
      <div class="gpio-editor-card">
        <div class="gpio-editor-head">
          <div class="btn-row">
            <span class="gpio-pill">GPIO ${s.pin}</span>
            <strong>Output ${i + 1}</strong>
            <span class="muted">${s.count} LEDs · ${meta.short} · xLights Ch ${gpioXStart}–${gpioXEnd} (${xChCount} ch) · DDP ${ddpStart}–${ddpEnd} (${ddpChCount} ch)</span>
          </div>
          <div class="btn-row">
            <button type="button" class="btn btn-sm btn-lightup ${gpioLit ? "active" : ""}" ${!ctrlId ? "disabled" : ""} onclick="toggleEditorPreview(${i}, -1)">${gpioLit ? "Lighting Up" : "Light Up GPIO"}</button>
            <button type="button" class="btn btn-danger btn-sm" onclick="removeStrip(${i})" ${editingStrips.length <= 1 ? "disabled" : ""}>Remove GPIO</button>
          </div>
        </div>

        <div class="strip-grid">
          <label>
            <span>GPIO Pin</span>
            <input type="number" min="0" max="48" value="${s.pin}" onchange="updateStrip(${i}, 'pin', +this.value, true)" />
          </label>
          <label>
            <span>Total LEDs</span>
            <input type="number" min="0" max="2048" value="${s.count}" onchange="updateStrip(${i}, 'count', +this.value, true)" />
          </label>
          <label>
            <span>Strip Type</span>
            <select onchange="updateStrip(${i}, 'strip_type', this.value, true)">
              ${STRIP_TYPES.map((t) => `<option value="${t.id}" ${s.strip_type === t.id ? "selected" : ""}>${t.label}</option>`).join("")}
            </select>
          </label>
          <label>
            <span>Color Order</span>
            <select onchange="updateStrip(${i}, 'color_order', this.value)">
              ${COLOR_ORDERS.map((o) => `<option value="${o}" ${s.color_order === o ? "selected" : ""}>${o}</option>`).join("")}
            </select>
          </label>
          ${hasWhite ? `
          <label>
            <span>White Swap</span>
            <select onchange="updateStrip(${i}, 'swap_white', this.value)">
              <option value="none" ${s.swap_white === "none" ? "selected" : ""}>Standard</option>
              <option value="ww_cw" ${s.swap_white === "ww_cw" ? "selected" : ""}>Swap WW &amp; CW</option>
              <option value="w_first" ${s.swap_white === "w_first" ? "selected" : ""}>White First</option>
            </select>
          </label>` : ""}
          ${meta.ch > 3 ? `
          <label>
            <span>xLights Input</span>
            <select onchange="updateStrip(${i}, 'fseq_mode', this.value, true)">
              <option value="rgb_auto_white" ${s.fseq_mode === "rgb_auto_white" ? "selected" : ""}>3ch RGB + Auto White</option>
              <option value="rgb_only" ${s.fseq_mode === "rgb_only" ? "selected" : ""}>3ch RGB Only</option>
              <option value="native" ${s.fseq_mode === "native" ? "selected" : ""}>Native (${meta.ch}ch)</option>
            </select>
          </label>` : ""}
          ${meta.ch >= 5 ? `
          <label class="checkbox-label" style="padding-top:18px;" title="Mix white using RGB only instead of dedicated WW/CW channels">
            <input type="checkbox" ${s.rgb_only ? "checked" : ""} onchange="updateStrip(${i}, 'rgb_only', this.checked, true)" />
            <span>RGB Only White</span>
          </label>` : ""}
          <label title="Optional 1-based xLights/FSEQ start channel override for this GPIO (leave blank to auto-chain)">
            <span>xLights Start Ch</span>
            <input type="number" min="1" value="${hasCustomX ? gpioXStart : ""}" placeholder="Auto (${autoXStart})" onchange="updateStripFseqStart(${i}, this.value)" />
          </label>
          <label title="0-based local DDP byte offset on this TetraNode">
            <span>DDP Start Ch</span>
            <input type="number" min="0" value="${ddpStart}" onchange="updateStripDdpStart(${i}, this.value)" />
          </label>
          <label class="checkbox-label" style="padding-top:18px;">
            <input type="checkbox" ${s.reversed ? "checked" : ""} onchange="updateStrip(${i}, 'reversed', this.checked)" />
            <span>Reversed</span>
          </label>
          <label style="min-width:110px;">
            <span>Visibility</span>
            <select onchange="updateStrip(${i}, 'visibility', this.value)">
              <option value="public" ${_normVis(s.visibility, s.private) === "public" ? "selected" : ""}>Public</option>
              <option value="private" ${_normVis(s.visibility, s.private) === "private" ? "selected" : ""}>Private</option>
              <option value="invisible" ${_normVis(s.visibility, s.private) === "invisible" ? "selected" : ""}>Invisible</option>
            </select>
          </label>
        </div>

        <div class="wb-panel">
          <div class="wb-head">
            <span>White Balance (GPIO ${s.pin} · ${meta.short})${meta.ch >= 5 && s.rgb_only ? ` <span class="muted" style="font-weight:400;">· RGB Only White</span>` : ""}${ctrlId ? ` <span class="muted" style="font-weight:400;">· Live preview</span>` : ""}</span>
            <button type="button" class="btn btn-sm btn-subtle" onclick="resetStripWhiteBalance(${i})">Reset 100%</button>
          </div>
          <div class="wb-sliders">
            ${getWhiteBalanceChannelsForStrip(s.strip_type).map((ch) => {
              const wb = normalizeWhiteBalance(s.white_balance);
              const pctVal = Math.round(wb[ch.key] * 100);
              const bypassed = meta.ch >= 5 && !!s.rgb_only && (ch.key === "ww" || ch.key === "cw");
              return `
                <label class="wb-ch-row"${bypassed ? ` style="opacity:0.45;" title="Bypassed while RGB Only White is enabled"` : ""}>
                  <span><span class="wb-dot" style="background:${ch.color};"></span>${ch.label} <strong id="wbVal-${i}-${ch.key}">${pctVal}%</strong>${bypassed ? ` <small class="muted">(off)</small>` : ""}</span>
                  <input type="range" min="0" max="100" step="1" value="${pctVal}"
                    oninput="updateStripWhiteBalance(${i}, '${ch.key}', +this.value, true)"
                    onchange="updateStripWhiteBalance(${i}, '${ch.key}', +this.value, false)" />
                </label>`;
            }).join("")}
          </div>
        </div>

        <div class="subzones-wrap">
          <div class="subzones-head">
            <span>Strips on GPIO ${s.pin}</span>
            <button type="button" class="btn btn-sm" onclick="addStripZone(${i})">+ Split / Add Strip</button>
          </div>
          ${subzonesBody}
        </div>
      </div>`;
    })
    .join("");
  const rangeHint = document.getElementById("ctrlChRangeHint");
  if (rangeHint) {
    rangeHint.textContent = totalXCh > 0 ? `(ends Ch ${maxXEnd} · ${totalXCh} ch)` : "";
  }
}

window.updateStripFseqStart = function (idx, rawVal) {
  const s = editingStrips[idx];
  if (!s) return;
  const trimmed = String(rawVal ?? "").trim();
  if (!trimmed) {
    s.fseq_start_channel = null;
  } else {
    const n = Math.floor(Number(trimmed));
    s.fseq_start_channel = Number.isFinite(n) && n >= 1 ? n : null;
  }
  renderStripsEditor();
};

window.updateStripDdpStart = function (idx, rawVal) {
  const s = editingStrips[idx];
  if (!s) return;
  const trimmed = String(rawVal ?? "").trim();
  if (!trimmed) {
    s._custom_ddp_start = false;
  } else {
    const n = Math.max(0, Math.floor(Number(trimmed) || 0));
    s.start_channel = n;
    s._custom_ddp_start = true;
  }
  recalcStripOffsets(false);
  renderStripsEditor();
};

window.updateStrip = function (idx, field, val, rerender = false) {
  editingStrips[idx][field] = val;
  if (rerender) {
    recalcStripOffsets();
    renderStripsEditor();
  }
};

let editorWbPreviewCtrlId = "";
let editorWbPreviewDirty = false;

async function clearStripWhiteBalancePreview() {
  const ctrlId = editorWbPreviewCtrlId || document.getElementById("ctrlId")?.value || "";
  const wasDirty = editorWbPreviewDirty;
  editorWbPreviewDirty = false;
  if (!ctrlId || !wasDirty) return;
  try {
    await api(`/api/controllers/${encodeURIComponent(ctrlId)}/white-balance-preview`, {
      method: "DELETE",
    });
  } catch (_) {}
}

function pushLiveStripWhiteBalance(stripIdx, isLive) {
  const ctrlId = document.getElementById("ctrlId")?.value || "";
  if (!ctrlId) return;
  const strip = editingStrips[stripIdx];
  if (!strip || !strip.id) return;
  const existing = controllersCache.find((x) => x.config.id === ctrlId);
  if (!existing || !(existing.config.strips || []).some((s) => s.id === strip.id)) return;
  const stripId = strip.id;
  const wb = normalizeWhiteBalance(strip.white_balance);
  editorWbPreviewCtrlId = ctrlId;
  editorWbPreviewDirty = true;
  liveDispatch(
    `wb:${ctrlId}:${stripId}`,
    wb,
    async (wbVal) => {
      try {
        await api(`/api/controllers/${encodeURIComponent(ctrlId)}/white-balance-preview`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ strip_id: stripId, white_balance: wbVal }),
        });
      } catch (_) {}
    },
    { final: !isLive, intervalMs: 25 }
  );
}

window.updateStripWhiteBalance = function (idx, chKey, pctVal, isLive) {
  const s = editingStrips[idx];
  if (!s) return;
  s.white_balance = normalizeWhiteBalance(s.white_balance);
  const clampedPct = Math.max(0, Math.min(100, Math.round(+pctVal || 0)));
  s.white_balance[chKey] = Math.round(clampedPct) / 100;
  const lbl = document.getElementById(`wbVal-${idx}-${chKey}`);
  if (lbl) lbl.textContent = clampedPct + "%";
  pushLiveStripWhiteBalance(idx, !!isLive);
};

window.resetStripWhiteBalance = function (idx) {
  const s = editingStrips[idx];
  if (!s) return;
  s.white_balance = normalizeWhiteBalance(null);
  renderStripsEditor();
  pushLiveStripWhiteBalance(idx, false);
};

window.removeStrip = function (idx) {
  editingStrips.splice(idx, 1);
  recalcStripOffsets();
  renderStripsEditor();
};

window.addStripZone = function (stripIdx) {
  const s = editingStrips[stripIdx];
  const total = Math.max(1, s.count || 1);
  const zones = s.zones || (s.zones = []);
  const inheritedBri = zones.length === 0 ? (s.brightness ?? 255) : 255;
  // Clear hidden parent GPIO brightness once split into per-zone sliders
  s.brightness = 255;
  const prevEnd = zones.length ? zones[zones.length - 1].stop_led : 0;
  const start = Math.min(prevEnd, Math.max(0, total - 1));
  const stop = zones.length ? total : Math.max(1, Math.floor(total / 2));
  zones.push({
    id: "zn_" + Math.random().toString(16).slice(2, 10),
    name: `Strip ${zones.length + 1}`,
    start_led: start,
    stop_led: Math.max(start + 1, stop),
    power: true,
    brightness: inheritedBri,
    reversed: false,
    private: false,
  });
  const newZoneIdx = zones.length - 1;
  const ctrlId = document.getElementById("ctrlId").value || "";
  if (ctrlId) {
    editorPreview = { active: true, ctrlId, stripIdx, zoneIdx: newZoneIdx };
    updatePreviewBanner();
    scheduleEditorPreviewPush();
  }
  renderStripsEditor();
};

function _autoFocusZonePreview(stripIdx, zoneIdx) {
  const ctrlId = document.getElementById("ctrlId").value || "";
  if (!ctrlId) return;
  // If previewing "All Strips", keep All Strips updated; otherwise focus this zone!
  if (!editorPreview.active || editorPreview.stripIdx >= 0) {
    editorPreview = { active: true, ctrlId, stripIdx, zoneIdx };
    updatePreviewBanner();
  }
  scheduleEditorPreviewPush();
}

window.updateStripZone = function (stripIdx, zoneIdx, field, val, rerender = false, livePreview = false) {
  const s = editingStrips[stripIdx];
  const z = s.zones[zoneIdx];
  if (field === "start_led") {
    val = Math.max(0, Math.min(Math.max(0, (s.count || 1) - 1), val));
    if (z.stop_led <= val) z.stop_led = Math.min(s.count || 1, val + 1);
  } else if (field === "stop_led") {
    val = Math.max(1, Math.min(Math.max(1, s.count || 1), val));
    if (z.start_led >= val) z.start_led = Math.max(0, val - 1);
  }
  z[field] = val;
  if (livePreview) _autoFocusZonePreview(stripIdx, zoneIdx);
  if (rerender) renderStripsEditor();
};

window.nudgeStripZone = function (stripIdx, zoneIdx, field, delta) {
  const z = editingStrips[stripIdx].zones[zoneIdx];
  updateStripZone(stripIdx, zoneIdx, field, (z[field] || 0) + delta, true, true);
};

window.slideStripZone = function (stripIdx, zoneIdx, field, val) {
  const s = editingStrips[stripIdx];
  const z = s.zones[zoneIdx];
  if (field === "start_led") {
    z.start_led = Math.max(0, Math.min(Math.max(0, (s.count || 1) - 1), val));
    if (z.stop_led <= z.start_led) z.stop_led = Math.min(s.count || 1, z.start_led + 1);
  } else {
    z.stop_led = Math.max(1, Math.min(Math.max(1, s.count || 1), val));
    if (z.start_led >= z.stop_led) z.start_led = Math.max(0, z.stop_led - 1);
  }
  const sLbl = document.getElementById(`zsl-s-${stripIdx}-${zoneIdx}`);
  const eLbl = document.getElementById(`zsl-e-${stripIdx}-${zoneIdx}`);
  if (sLbl) sLbl.textContent = z.start_led;
  if (eLbl) eLbl.textContent = z.stop_led;
  _autoFocusZonePreview(stripIdx, zoneIdx);
};

window.removeStripZone = function (stripIdx, zoneIdx) {
  editingStrips[stripIdx].zones.splice(zoneIdx, 1);
  if (editorPreview.active && editorPreview.stripIdx === stripIdx && editorPreview.zoneIdx >= editingStrips[stripIdx].zones.length) {
    editorPreview.zoneIdx = -1;
    updatePreviewBanner();
  }
  renderStripsEditor();
  scheduleEditorPreviewPush();
};

document.getElementById("btnAddStrip").addEventListener("click", () => {
  const ctrlId = document.getElementById("ctrlId")?.value || "";
  const existing = controllersCache.find((x) => x.config.id === ctrlId);
  const hwMax = Math.max(1, Math.min(8, Number(existing?.telemetry?.max_strips) || 8));
  if (editingStrips.length >= 8) return toast("Max 8 strip entries per TetraNode");
  const defaultPins = [16, 2, 17, 18, 19, 21, 22, 23];
  const used = new Set(editingStrips.filter((s) => s.enabled !== false && (+s.count || 0) > 0).map((s) => +s.pin));
  let nextPin = defaultPins.find((p) => !used.has(p)) ?? 17;
  if (used.size >= hwMax) {
    // Board is at its physical RMT pin limit (e.g. 4 pins on ESP32-S3): default to sharing an existing pin!
    nextPin = editingStrips[editingStrips.length - 1]?.pin ?? 16;
    toast(`This board supports up to ${hwMax} physical GPIO pins — sharing GPIO ${nextPin}`, 3400);
  }
  editingStrips.push({
    id: "st_" + Math.random().toString(16).slice(2, 10),
    name: "",
    enabled: true,
    power: true,
    brightness: 255,
    pin: nextPin,
    count: 50,
    strip_type: editingStrips[0]?.strip_type || "ws281x",
    color_order: editingStrips[0]?.color_order || "GRB",
    swap_white: editingStrips[0]?.swap_white || "none",
    fseq_mode: editingStrips[0]?.fseq_mode || "rgb_auto_white",
    rgb_only: false,
    reversed: false,
    start_channel: 0,
    fseq_start_channel: null,
    _custom_ddp_start: false,
    private: false,
    disabled: false,
    white_balance: normalizeWhiteBalance(null),
    zones: [],
  });
  recalcStripOffsets();
  renderStripsEditor();
});

document.getElementById("controllerForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  recalcStripOffsets(false);
  const id = document.getElementById("ctrlId").value || "";
  const existing = controllersCache.find((x) => x.config.id === id);
  const cleanStrips = editingStrips.map((s) => {
    const copy = { ...s };
    delete copy._custom_ddp_start;
    if (copy.fseq_start_channel === "" || copy.fseq_start_channel === 0 || copy.fseq_start_channel == null) {
      copy.fseq_start_channel = null;
    } else {
      copy.fseq_start_channel = Math.max(1, Math.floor(+copy.fseq_start_channel));
    }
    copy.visibility = _normVis(copy.visibility, copy.private);
    copy.private = copy.visibility !== "public";
    copy.disabled = !!copy.disabled;
    copy.rgb_only = !!(copy.rgb_only && stripTypeMeta(copy.strip_type).ch >= 5);
    if (copy.disabled) copy.power = false;
    if (Array.isArray(copy.zones)) {
      copy.zones = copy.zones.map((z) => {
        const zv = _normVis(z.visibility, z.private);
        const zd = !!z.disabled;
        return { ...z, visibility: zv, private: zv !== "public", disabled: zd, power: zd ? false : z.power };
      });
    }
    copy.start_channel = Math.max(0, Math.floor(+copy.start_channel || 0));
    return copy;
  });
  const relay_enabled = !!document.getElementById("ctrlRelayEnabled")?.checked;
  const relay_pin = Math.max(0, Math.min(48, Math.floor(+(document.getElementById("ctrlRelayPin")?.value ?? 18))));
  const relay_invert = document.getElementById("ctrlRelayInvert")?.checked !== false;
  const relay_power_save = !!document.getElementById("ctrlRelayPowerSave")?.checked;
  const relay_idle_off_s = Math.max(5, Math.min(86400, Math.floor(+(document.getElementById("ctrlRelayIdleOffSec")?.value ?? 300) || 300)));
  const relay_boot_delay_ms = Math.max(0, Math.min(5000, Math.floor(+(document.getElementById("ctrlRelayBootDelayMs")?.value ?? 250) || 0)));
  const rawEthOff = document.getElementById("ctrlEthOffPin")?.value;
  const parsedEthOff = rawEthOff === "" || rawEthOff == null ? -1 : Number(rawEthOff);
  const eth_off_pin = Number.isFinite(parsedEthOff) ? Math.max(-1, Math.min(48, Math.trunc(parsedEthOff))) : -1;
  if (relay_enabled) {
    const conflictStrip = cleanStrips.find((s) => s.enabled !== false && Math.floor(+s.pin) === relay_pin);
    if (conflictStrip) {
      toast(`Relay GPIO ${relay_pin} conflicts with an enabled LED strip on GPIO ${relay_pin}`);
      return;
    }
  }
  const rawMaxBri = document.getElementById("ctrlMaxBri")?.value;
  const parsedMaxBri = rawMaxBri === "" || rawMaxBri == null ? 255 : Number(rawMaxBri);
  const max_brightness = Number.isFinite(parsedMaxBri)
    ? Math.max(0, Math.min(255, Math.round(parsedMaxBri)))
    : 255;
  const payload = {
    id,
    name: document.getElementById("ctrlName").value.trim(),
    ip: document.getElementById("ctrlIp").value.trim(),
    enabled: document.getElementById("ctrlEnabled").checked,
    brightness: existing ? (existing.config.brightness ?? 255) : 255,
    fseq_start_channel: +document.getElementById("ctrlStartCh").value || 1,
    max_brightness,
    frame_interp: document.getElementById("ctrlFrameInterp")?.checked !== false,
    temporal_dither: existing ? !!existing.config.temporal_dither : false,
    white_dither: existing ? !!existing.config.white_dither : false,
    visibility: _normVis(document.getElementById("ctrlVisibility")?.value, false),
    private: _normVis(document.getElementById("ctrlVisibility")?.value, false) !== "public",
    sync_interval_s: +document.getElementById("ctrlSyncInt").value || 60,
    relay_enabled,
    relay_pin,
    relay_invert,
    relay_power_save,
    relay_idle_off_s,
    relay_boot_delay_ms,
    eth_off_pin,
    strips: cleanStrips,
  };
  const saveBtn = document.getElementById("btnSaveController");
  await withButtonSpinner(saveBtn, payload.ip ? "Saving & pushing…" : "Saving…", async () => {
    try {
      const res = await api("/api/controllers?push=true", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      await loadControllers();
      closeModal("controllerModal");
      if (!payload.ip) toast("Saved (no IP set — not pushed)", 3400);
      else if (res.pushed) toast(`Saved & pushed to ${payload.name || "TetraNode"}`, 3600);
      else toast(`Saved on Pi — push failed (${res.push_error || "offline"}). Click Push Config when online.`, 5200);
    } catch (err) {
      toast("Save error: " + err.message, 4500);
    }
  });
});

// ---------------- POWER RELAY & IDLE POWER-SAVING HELPERS ----------------
function fmtRelayDuration(sec) {
  const s = Math.max(0, Math.round(Number(sec) || 0));
  if (s < 60) return `${s}s`;
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const rem = s % 60;
  if (h > 0) return rem > 0 ? `${h}h ${m}m ${rem}s` : m > 0 ? `${h}h ${m}m` : `${h}h`;
  return rem > 0 ? `${m}m ${rem}s` : `${m}m`;
}

function updateControllerRelayUi() {
  const en = !!document.getElementById("ctrlRelayEnabled")?.checked;
  const ps = !!document.getElementById("ctrlRelayPowerSave")?.checked;
  const wrap = document.getElementById("ctrlRelayFieldsWrap");
  const idleWrap = document.getElementById("ctrlRelayIdleWrap");
  const idleEl = document.getElementById("ctrlRelayIdleOffSec");
  const hintEl = document.getElementById("ctrlRelayIdleHint");
  if (wrap) wrap.classList.toggle("hidden", !en);
  if (idleWrap) idleWrap.style.opacity = ps ? "1" : "0.5";
  if (idleEl) idleEl.disabled = !ps;
  if (hintEl) {
    const val = +(idleEl?.value ?? 300) || 300;
    hintEl.textContent = ps ? `(${fmtRelayDuration(val)})` : "(off)";
  }
}

document.getElementById("ctrlRelayEnabled")?.addEventListener("change", updateControllerRelayUi);
document.getElementById("ctrlRelayPowerSave")?.addEventListener("change", updateControllerRelayUi);
document.getElementById("ctrlRelayIdleOffSec")?.addEventListener("input", updateControllerRelayUi);
document.getElementById("btnCtrlRelayPresetElite4d")?.addEventListener("click", () => {
  const en = document.getElementById("ctrlRelayEnabled");
  const pin = document.getElementById("ctrlRelayPin");
  const inv = document.getElementById("ctrlRelayInvert");
  const boot = document.getElementById("ctrlRelayBootDelayMs");
  const ethOff = document.getElementById("ctrlEthOffPin");
  if (en) en.checked = true;
  if (pin) pin.value = 18;
  if (inv) inv.checked = false;
  if (boot && (!boot.value || +boot.value === 0)) boot.value = 250;
  if (ethOff) ethOff.value = 5;
  updateControllerRelayUi();
  toast("Applied Elite 4D-EXMU preset (Relay GPIO 18 Active-High, Eth PHY Off GPIO 5) — click Save & Push");
});

window.saveNodeRelayPatch = async function (id, patch) {
  try {
    const res = await api(`/api/controllers/${encodeURIComponent(id)}/relay?push=true`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(patch),
    });
    await loadControllers();
    if (res.pushed) toast("Relay settings saved & pushed");
    else if (res.controller && !res.controller.ip) toast("Relay settings saved (no IP set)");
    else toast("Relay settings saved (node offline: " + (res.push_error || "unreachable") + ")");
  } catch (err) {
    toast("Relay update failed: " + err.message);
    await loadControllers();
  }
};

function renderSettingsRelayPanel() {
  const wrap = document.getElementById("settingsRelayNodesList");
  if (!wrap) return;
  const activeEl = document.activeElement;
  if (activeEl && wrap.contains(activeEl) && (activeEl.tagName === "INPUT" || activeEl.tagName === "SELECT")) {
    return;
  }
  if (!Array.isArray(controllersCache) || !controllersCache.length) {
    wrap.innerHTML = `<div class="muted" style="font-size:0.82rem;">No ESP32 TetraNodes configured yet.</div>`;
    return;
  }
  const active = controllersCache.filter((x) => x.config && x.config.relay_enabled);
  const others = controllersCache.filter((x) => x.config && !x.config.relay_enabled);

  const rowsHtml = active.length
    ? active
        .map((item) => {
          const c = item.config;
          const t = item.telemetry;
          const online = !!(t && t.online);
          const st = String((t && t.relay_state) || "disabled").toLowerCase();
          const relayDrift =
            online &&
            t.relay_enabled &&
            (Math.floor(t.relay_pin ?? 18) !== Math.floor(c.relay_pin ?? 18) ||
              (t.relay_invert !== false) !== (c.relay_invert !== false));
          const stBadge = !online
            ? `<span class="badge">OFFLINE</span>`
            : !t.relay_enabled
            ? `<span class="badge badge-warn">PENDING</span>`
            : relayDrift
            ? `<span class="badge badge-warn" title="ESP32 has IO${t.relay_pin} (${t.relay_invert !== false ? "active-low" : "active-high"}) — click Push Config">OUT OF SYNC</span>`
            : st === "on"
            ? `<span class="badge badge-ok">ON</span>`
            : st === "warming"
            ? `<span class="badge badge-warn">BOOTING</span>`
            : st === "off"
            ? `<span class="badge">SLEEP</span>`
            : st === "conflict"
            ? `<span class="badge badge-err">CONFLICT</span>`
            : `<span class="badge">${esc(st.toUpperCase())}</span>`;
          const idleS = c.relay_idle_off_s ?? 300;
          const bootMs = c.relay_boot_delay_ms ?? 250;
          const pol = c.relay_invert !== false ? "active-low" : "active-high";
          return `
            <div style="display:flex; flex-wrap:wrap; align-items:center; justify-content:space-between; gap:10px; padding:10px 12px; border:1px solid var(--border); border-radius:8px; margin-bottom:8px;">
              <div style="min-width:190px;">
                <div class="btn-row" style="gap:6px;">
                  <strong>${esc(c.name)}</strong>
                  <span class="gpio-pill">GPIO ${c.relay_pin ?? 18}</span>
                  ${stBadge}
                </div>
                <div class="muted" style="font-size:0.75rem; margin-top:2px;">
                  ${pol} &middot; ${c.relay_power_save ? `auto-off after ${fmtRelayDuration(idleS)}` : "always on while booted"} &middot; boot delay ${bootMs} ms
                </div>
              </div>
              <div class="btn-row" style="flex-wrap:wrap; gap:10px; align-items:center;">
                <label class="checkbox-label" style="margin:0; font-size:0.82rem;">
                  <input type="checkbox" checked onchange="saveNodeRelayPatch('${esc(c.id)}', { relay_enabled: this.checked })" />
                  <span>Relay</span>
                </label>
                <label class="checkbox-label" style="margin:0; font-size:0.82rem;">
                  <input type="checkbox" ${c.relay_power_save ? "checked" : ""} onchange="saveNodeRelayPatch('${esc(c.id)}', { relay_power_save: this.checked })" />
                  <span>Power Save</span>
                </label>
                <label style="display:flex; align-items:center; gap:4px; margin:0; font-size:0.78rem;">
                  <span class="muted">Idle (s)</span>
                  <input type="number" min="5" max="86400" step="5" value="${idleS}" ${c.relay_power_save ? "" : "disabled"} style="width:76px; padding:4px 6px;" onchange="saveNodeRelayPatch('${esc(c.id)}', { relay_idle_off_s: Math.max(5, Math.min(86400, Math.floor(+this.value || 300))) })" />
                </label>
                <label style="display:flex; align-items:center; gap:4px; margin:0; font-size:0.78rem;">
                  <span class="muted">Boot (ms)</span>
                  <input type="number" min="0" max="5000" step="10" value="${bootMs}" style="width:72px; padding:4px 6px;" onchange="saveNodeRelayPatch('${esc(c.id)}', { relay_boot_delay_ms: Math.max(0, Math.min(5000, Math.floor(+this.value || 0))) })" />
                </label>
                ${c.ip && (relayDrift || (online && !t.relay_enabled)) ? (_nodeBusyOps.get(`${c.id}:push`) ? `<button type="button" class="btn btn-sm btn-warn is-busy" disabled aria-busy="true"><span class="btn-spinner" aria-hidden="true"></span>${esc(_nodeBusyOps.get(`${c.id}:push`))}</button>` : `<button type="button" class="btn btn-sm btn-warn" onclick="pushControllerConfig('${esc(c.id)}', '${esc(c.name)}')">Push Config</button>`) : ""}
                ${online && c.ip && st === "off" ? (_nodeBusyOps.get(`${c.id}:wake`) ? `<button type="button" class="btn btn-sm is-busy" disabled aria-busy="true"><span class="btn-spinner" aria-hidden="true"></span>${esc(_nodeBusyOps.get(`${c.id}:wake`))}</button>` : `<button type="button" class="btn btn-sm" onclick="ctrlAction('${esc(c.id)}', 'wake')">Wake</button>`) : ""}
                <button type="button" class="btn btn-sm btn-subtle" onclick="openControllerEditor('${esc(c.id)}')">Configure</button>
              </div>
            </div>`;
        })
        .join("")
    : `<div class="muted" style="font-size:0.82rem; margin-bottom:10px;">No nodes currently have a power relay enabled. Enable one below (or under <strong>Node &rarr; Configure</strong>).</div>`;

  const addHtml = others.length
    ? `<div class="btn-row" style="gap:8px; margin-top:4px; flex-wrap:wrap;">
         <select id="settingsRelayAddSelect" style="max-width:280px;">
           ${others.map((x) => `<option value="${esc(x.config.id)}">${esc(x.config.name)}${x.config.ip ? ` (${esc(x.config.ip)})` : ""}</option>`).join("")}
         </select>
         <button type="button" class="btn btn-sm" onclick="openControllerEditor(document.getElementById('settingsRelayAddSelect').value)">Configure Relay&hellip;</button>
       </div>`
    : "";

  wrap.innerHTML = rowsHtml + addHtml;
}

// ---------------- SWAP / REPLACE / DUPLICATE NODE MODAL ----------------
function updateControllerTransferModalUi() {
  const mode = document.getElementById("ctrlTransferMode")?.value || "replace";
  const targetWrap = document.getElementById("ctrlTransferTargetWrap");
  const swapIdsWrap = document.getElementById("ctrlTransferSwapIdsWrap");
  const ipWrap = document.getElementById("ctrlTransferIpWrap");
  const nameWrap = document.getElementById("ctrlTransferNameWrap");
  const copyMemWrap = document.getElementById("ctrlTransferCopyMemWrap");
  const helpEl = document.getElementById("ctrlTransferHelp");
  const targetLbl = document.getElementById("ctrlTransferTargetLabel");
  const ipLbl = document.getElementById("ctrlTransferIpLabel");
  const newIpEl = document.getElementById("ctrlTransferNewIp");
  const newIdEl = document.getElementById("ctrlTransferNewId");
  const submitBtn = document.getElementById("ctrlTransferSubmitBtn");

  const needsTarget = mode === "replace" || mode === "swap";
  targetWrap?.classList.toggle("hidden", !needsTarget);
  swapIdsWrap?.classList.toggle("hidden", mode !== "swap");
  ipWrap?.classList.toggle("hidden", needsTarget);
  nameWrap?.classList.toggle("hidden", mode !== "duplicate");
  copyMemWrap?.classList.toggle("hidden", mode !== "duplicate");

  if (mode === "replace") {
    if (targetLbl) targetLbl.textContent = "Replacement Node (target hardware)";
    if (helpEl) helpEl.textContent = "Moves this node's name, channel numbers, GPIOs, zones, white balance, groups, scenes, 3D map, and sequencer tracks onto the selected ESP32, then removes its old entry.";
    if (submitBtn) submitBtn.textContent = "Replace Hardware";
  } else if (mode === "swap") {
    if (targetLbl) targetLbl.textContent = "Node to Swap Hardware With";
    if (helpEl) helpEl.textContent = "Exchanges IP address (and Node ID/MAC + security if checked) between both nodes while keeping each node's channels, strips, groups, scenes, and 3D map intact.";
    if (submitBtn) submitBtn.textContent = "Swap Hardware";
  } else if (mode === "update_ip") {
    if (ipLbl) ipLbl.textContent = "New IP Address";
    if (newIpEl) newIpEl.placeholder = "192.168.0.205";
    if (newIdEl) newIdEl.placeholder = "Leave blank to keep current Node ID";
    if (helpEl) helpEl.textContent = "Preserves channel numbers and all settings while pointing this node at a new IP address (and optionally remapping its Node ID / MAC).";
    if (submitBtn) submitBtn.textContent = "Update IP / ID";
  } else {
    if (ipLbl) ipLbl.textContent = "New IP Address (optional)";
    if (newIpEl) newIpEl.placeholder = "Leave blank to assign later";
    if (newIdEl) newIdEl.placeholder = "Auto-generated if blank";
    if (helpEl) helpEl.textContent = "Creates a duplicate node keeping the exact same channel numbers, GPIOs, zones, white balance, and settings with a separate IP address.";
    if (submitBtn) submitBtn.textContent = "Duplicate Node";
  }
}

window.openControllerTransferModal = function (id, initialMode = "replace") {
  const found = controllersCache.find((x) => x.config.id === id);
  if (!found) return;
  const c = found.config;
  const rInfo = computeControllerStripRanges(c);
  document.getElementById("ctrlTransferSourceId").value = c.id;
  document.getElementById("ctrlTransferTitle").textContent = `Swap / Duplicate · ${c.name}`;
  document.getElementById("ctrlTransferSourceSummary").textContent =
    `${c.name} · ${c.ip || "No IP"} · ID ${c.id} · ${found.total_leds} LEDs · xLights Ch ${rInfo.minX}–${rInfo.maxX}`;

  const others = controllersCache
    .filter((x) => x.config.id !== c.id)
    .sort((a, b) => Number(!!b.telemetry?.online) - Number(!!a.telemetry?.online));
  const sel = document.getElementById("ctrlTransferTargetId");
  sel.innerHTML = others.length
    ? others
        .map((x) => {
          const oc = x.config;
          const st = x.telemetry?.online ? "online" : "offline";
          return `<option value="${esc(oc.id)}">${esc(oc.name)} · ${esc(oc.ip || "No IP")} · ${esc(oc.id)} (${st})</option>`;
        })
        .join("")
    : `<option value="">No other nodes available</option>`;

  const modeEl = document.getElementById("ctrlTransferMode");
  let chosen = initialMode;
  if ((chosen === "replace" || chosen === "swap") && !others.length) {
    chosen = "update_ip";
  }
  modeEl.value = chosen;
  document.getElementById("ctrlTransferNewName").value = `${c.name} (Copy)`;
  document.getElementById("ctrlTransferNewIp").value = "";
  document.getElementById("ctrlTransferNewId").value = "";
  document.getElementById("ctrlTransferSwapIds").checked = true;
  document.getElementById("ctrlTransferCopyMemberships").checked = false;
  document.getElementById("ctrlTransferPush").checked = true;

  updateControllerTransferModalUi();
  document.getElementById("controllerTransferModal").classList.remove("hidden");
};

document.getElementById("ctrlTransferMode")?.addEventListener("change", updateControllerTransferModalUi);

let _ctrlTransferBusy = false;
document.getElementById("controllerTransferForm")?.addEventListener("submit", async (e) => {
  e.preventDefault();
  if (_ctrlTransferBusy) return;
  const srcId = document.getElementById("ctrlTransferSourceId").value;
  const mode = document.getElementById("ctrlTransferMode").value;
  const push = !!document.getElementById("ctrlTransferPush").checked;
  if (!srcId) return;

  const submitBtn = document.getElementById("ctrlTransferSubmitBtn");
  const origLabel = submitBtn ? submitBtn.textContent : "";
  const busyLabel =
    mode === "duplicate"
      ? (push ? "Duplicating & pushing…" : "Duplicating…")
      : mode === "replace"
      ? (push ? "Replacing & pushing…" : "Replacing…")
      : mode === "swap"
      ? (push ? "Swapping & pushing…" : "Swapping…")
      : (push ? "Updating & pushing…" : "Updating…");

  const setBusy = (busy) => {
    _ctrlTransferBusy = busy;
    setButtonBusy(submitBtn, busy, busyLabel);
    if (!busy && submitBtn) submitBtn.textContent = origLabel;
  };

  try {
    if (mode === "duplicate") {
      setBusy(true);
      const res = await api(`/api/controllers/${encodeURIComponent(srcId)}/duplicate?push=${push ? "true" : "false"}`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          new_name: document.getElementById("ctrlTransferNewName").value.trim(),
          new_ip: document.getElementById("ctrlTransferNewIp").value.trim(),
          new_id: document.getElementById("ctrlTransferNewId").value.trim(),
          copy_memberships: !!document.getElementById("ctrlTransferCopyMemberships").checked,
        }),
      });
      closeModal("controllerTransferModal");
      await Promise.all([loadControllers(), loadConfig()]);
      const name = res.controller?.name || "Copy";
      if (!res.controller?.ip) toast(`Duplicated '${name}' (no IP set)`);
      else if (res.pushed) toast(`Duplicated '${name}' & pushed config`);
      else toast(`Duplicated '${name}' (push failed: ${res.push_error || "offline"})`);
      return;
    }

    const body = {
      mode,
      target_id: document.getElementById("ctrlTransferTargetId").value,
      new_ip: document.getElementById("ctrlTransferNewIp").value.trim(),
      new_id: document.getElementById("ctrlTransferNewId").value.trim(),
      swap_ids: !!document.getElementById("ctrlTransferSwapIds").checked,
    };
    if ((mode === "replace" || mode === "swap") && !body.target_id) {
      return toast("Select a target node first");
    }
    if (mode === "update_ip" && !body.new_ip) {
      return toast("Enter a new IP address");
    }
    setBusy(true);
    const res = await api(`/api/controllers/${encodeURIComponent(srcId)}/swap?push=${push ? "true" : "false"}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    closeModal("controllerTransferModal");
    await Promise.all([loadControllers(), loadConfig()]);
    const errs = Object.values(res.push_errors || {});
    const label = mode === "replace" ? "Replaced node" : mode === "swap" ? "Swapped nodes" : "Updated node IP/ID";
    const pushNote = errs.length ? ` (push offline: ${errs[0]})` : (res.pushed_ids?.length ? " & pushed config" : "");
    toast(`${label}${pushNote}`);
  } catch (err) {
    toast("Operation failed: " + err.message);
  } finally {
    setBusy(false);
  }
});

// ---------------- OTA & xLights XML Import ----------------
window.startSingleOta = function (id, name) {
  pendingOtaTarget = { id, name };
  const input = document.getElementById("otaSingleInput");
  input.value = "";
  input.click();
};

document.getElementById("otaSingleInput").addEventListener("change", async (e) => {
  const file = e.target.files[0];
  if (!file || !pendingOtaTarget) return;
  const { id, name } = pendingOtaTarget;
  pendingOtaTarget = null;
  e.target.value = "";
  if (_nodeBusyOps.has(`${id}:ota`)) return;
  const found = (controllersCache || []).find((x) => x.config.id === id);
  const prevUptime = found?.telemetry?.uptime_s ?? null;
  const prevPart = found?.telemetry?.boot_partition || "";
  const fd = new FormData();
  fd.append("file", file);
  setNodeOpBusy(id, "ota", "Uploading…");
  try {
    const res = await api(`/api/controllers/${encodeURIComponent(id)}/ota`, { method: "POST", body: fd });
    const targetFw = res?.response?.fw || "";
    setNodeOpBusy(id, "ota", "Rebooting…");
    const wr = await waitForNodeOnline(id, {
      prevUptime,
      prevPart,
      waitForReboot: true,
      timeoutMs: 105000,
      onStage: (s) => setNodeOpBusy(id, "ota", s),
    });
    if (wr.ok) {
      const liveFw = wr.telemetry?.fw || targetFw;
      toast(`${name} updated${liveFw ? ` to v${liveFw}` : ""} and verified online`, 4800);
    } else if (wr.rolledBack) {
      toast(`OTA warning: ${name} booted back into its previous partition (${wr.telemetry?.boot_partition || prevPart})`, 6000);
    } else if (wr.pendingVerify) {
      toast(`OTA uploaded to ${name} — still pending self-test verification`, 5500);
    } else {
      toast(`OTA uploaded to ${name} — still rebooting (check status shortly)`, 5200);
    }
  } catch (err) {
    toast(`OTA failed for ${name}: ${err.message}`, 5200);
  } finally {
    setNodeOpBusy(id, "ota", "");
  }
});

document.getElementById("otaAllInput").addEventListener("change", async (e) => {
  const file = e.target.files[0];
  if (!file) return;
  e.target.value = "";
  const fd = new FormData();
  fd.append("file", file);
  const preById = new Map();
  for (const x of controllersCache || []) {
    if (x.config?.id && x.telemetry?.online) {
      preById.set(x.config.id, {
        name: x.config.name || x.config.id,
        uptime: x.telemetry.uptime_s ?? null,
        part: x.telemetry.boot_partition || "",
      });
    }
  }
  await withButtonSpinner("btnOtaAllLabel", "Uploading OTA…", async (setLabel) => {
    try {
      const res = await api("/api/controllers/ota-all", { method: "POST", body: fd });
      const okTargets = (res.results || []).filter((r) => r.ok && r.id);
      if (!okTargets.length) {
        toast(`Fleet OTA finished: ${res.succeeded || 0}/${res.total || 0} updated`, 4800);
        await loadControllers();
        return;
      }
      let done = 0;
      const updateLbl = () => setLabel(`Rebooting ${done}/${okTargets.length}…`);
      updateLbl();
      okTargets.forEach((r) => setNodeOpBusy(r.id, "ota", "Rebooting…"));
      const waits = await Promise.all(
        okTargets.map(async (r) => {
          const pre = preById.get(r.id) || {};
          try {
            const wr = await waitForNodeOnline(r.id, {
              prevUptime: pre.uptime ?? null,
              prevPart: pre.part || "",
              waitForReboot: true,
              timeoutMs: 105000,
              onStage: (s) => setNodeOpBusy(r.id, "ota", s),
            });
            return { r, wr };
          } finally {
            done++;
            updateLbl();
            setNodeOpBusy(r.id, "ota", "");
          }
        })
      );
      const backOk = waits.filter((w) => w.wr.ok).length;
      const pending = waits.filter((w) => !w.wr.ok && w.wr.pendingVerify).length;
      const rolled = waits.filter((w) => !w.wr.ok && w.wr.rolledBack).length;
      const timed = waits.filter((w) => !w.wr.ok && !w.wr.pendingVerify && !w.wr.rolledBack).length;
      const failedUpload = (res.total || 0) - okTargets.length;
      const notes = [];
      if (pending > 0) notes.push(`${pending} pending verify`);
      if (rolled > 0) notes.push(`${rolled} rolled back`);
      if (timed > 0) notes.push(`${timed} timed out`);
      if (failedUpload > 0) notes.push(`${failedUpload} failed upload`);
      const extra = notes.length ? ` (${notes.join(", ")})` : "";
      toast(`Fleet OTA complete: ${backOk}/${res.total} verified${extra}`, 5600);
    } catch (err) {
      toast("Fleet OTA failed: " + err.message, 5200);
    }
  });
});

document.getElementById("importXmlInput").addEventListener("change", async (e) => {
  const file = e.target.files[0];
  if (!file) return;
  e.target.value = "";
  const fd = new FormData();
  fd.append("file", file);
  await withButtonSpinner("btnImportXmlLabel", "Importing…", async () => {
    try {
      const res = await api("/api/import/xlights-networks", { method: "POST", body: fd });
      await loadControllers();
      toast(`Imported ${res.imported} nodes from xLights`, 3600);
    } catch (err) {
      toast("Import failed: " + err.message, 4500);
    }
  });
});

const SHOW_PROGRESS_STAGES = [
  { id: "finished",        label: "Finished" },
  { id: "nearly_complete", label: "Nearly Complete" },
  { id: "in_progress",     label: "In Progress" },
  { id: "just_starting",   label: "Just Starting" },
  { id: "idea",            label: "Idea" },
];
let activeShowFilter = "all";

function showProgressMeta(stage) {
  return SHOW_PROGRESS_STAGES.find((p) => p.id === stage) || SHOW_PROGRESS_STAGES[0];
}

// ---------------- Shows & Files ----------------
window.setShowProgressFilter = function (stage) {
  activeShowFilter = stage || "all";
  renderShows();
};

window.onShowProgressChange = async function (showId, progress) {
  try {
    const res = await api(`/api/shows/${encodeURIComponent(showId)}/progress`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ progress }),
    });
    const show = ((appConfig && appConfig.shows) || []).find((s) => s.id === showId);
    if (show && res.show) show.progress = res.show.progress;
    renderShows();
    const meta = showProgressMeta(progress);
    toast(`Moved to "${meta.label}"`);
  } catch (e) {
    toast("Update failed: " + e.message);
    renderShows();
  }
};

const QUICK_ICON_PLAY = `<svg width="12" height="12" viewBox="0 0 12 12" fill="currentColor" aria-hidden="true"><polygon points="2.5,1.5 10.5,6 2.5,10.5"/></svg>`;
const QUICK_ICON_PAUSE = `<svg width="12" height="12" viewBox="0 0 12 12" fill="currentColor" aria-hidden="true"><rect x="2" y="1.5" width="3" height="9" rx="0.7"/><rect x="7" y="1.5" width="3" height="9" rx="0.7"/></svg>`;
const QUICK_ICON_STOP = `<svg width="11" height="11" viewBox="0 0 12 12" fill="currentColor" aria-hidden="true"><rect x="2" y="2" width="8" height="8" rx="1.2"/></svg>`;

function renderHomeShows() {
  const shows = (appConfig && appConfig.shows) || [];
  const stageRank = Object.fromEntries(SHOW_PROGRESS_STAGES.map((p, idx) => [p.id, idx]));

  // Home tab quick-play shows (only playable shows with an attached .fseq, ordered Finished -> Idea)
  const homeSec = document.getElementById("homeShowsSection");
  const homeList = document.getElementById("homeShowsList");
  if (!homeSec || !homeList) return;
  const playableShows = shows
    .filter((s) => !!s.fseq_file)
    .slice()
    .sort((a, b) => (stageRank[a.progress || "finished"] ?? 0) - (stageRank[b.progress || "finished"] ?? 0));

  if (playableShows.length) {
    homeSec.classList.remove("hidden");
    homeList.innerHTML = playableShows
      .map((s) => {
        const prog = s.progress || "finished";
        const meta = showProgressMeta(prog);
        const isActive = activeShowId === s.id;
        const isPlaying = isActive && !activeShowPaused;
        const cardCls = isActive
          ? isPlaying
            ? "quick-show-card is-playing"
            : "quick-show-card is-playing is-paused"
          : "quick-show-card";
        return `
        <div class="${cardCls}">
          <div class="quick-show-meta">
            <span class="prog-dot prog-${esc(prog)}" title="${esc(meta.label)}"></span>
            <strong title="${esc(s.name)} (${esc(meta.label)})">${esc(s.name)}</strong>
            ${s.private ? `<span class="badge badge-private admin-only" title="Hidden from Guest Mode">Private</span>` : ""}
          </div>
          <div class="btn-row">
            <button type="button" class="btn btn-primary btn-sm quick-show-btn" title="${isPlaying ? "Pause" : isActive ? "Resume" : "Play"}" aria-label="${isPlaying ? "Pause" : isActive ? "Resume" : "Play"} ${esc(s.name)}" onclick="toggleQuickShow('${esc(s.id)}')">${isPlaying ? QUICK_ICON_PAUSE : QUICK_ICON_PLAY}</button>
            ${
              isActive
                ? `<button type="button" class="btn btn-danger btn-sm quick-show-btn" title="Stop" aria-label="Stop ${esc(s.name)}" onclick="stopQuickShow()">${QUICK_ICON_STOP}</button>`
                : ""
            }
          </div>
        </div>`;
      })
      .join("");
  } else {
    homeSec.classList.add("hidden");
  }
}

function renderShows() {
  const shows = (appConfig && appConfig.shows) || [];
  renderHomeShows();

  // Filter pills with per-stage counts
  const filterBar = document.getElementById("showProgressFilters");
  if (filterBar) {
    const counts = { all: shows.length };
    for (const p of SHOW_PROGRESS_STAGES) counts[p.id] = 0;
    for (const s of shows) {
      const k = s.progress || "finished";
      counts[k] = (counts[k] || 0) + 1;
    }
    const pills = [
      `<button type="button" class="show-filter-pill ${activeShowFilter === "all" ? "active" : ""}" onclick="setShowProgressFilter('all')">All <span class="show-filter-count">${counts.all}</span></button>`,
      ...SHOW_PROGRESS_STAGES.map(
        (p) =>
          `<button type="button" class="show-filter-pill ${activeShowFilter === p.id ? "active" : ""}" onclick="setShowProgressFilter('${p.id}')"><span class="prog-dot prog-${p.id}"></span>${esc(p.label)} <span class="show-filter-count">${counts[p.id] || 0}</span></button>`
      ),
    ];
    filterBar.innerHTML = pills.join("");
  }

  // Shows & Media tab list (grouped cleanly by progress category)
  const list = document.getElementById("showsList");
  if (!shows.length) {
    list.innerHTML = `<div class="muted">No shows yet. Click <strong>+ New Show</strong> to log an Idea or link an xLights .fseq sequence.</div>`;
    return;
  }

  const renderShowRow = (s) => {
    const prog = s.progress || "finished";
    const hasFseq = !!s.fseq_file;
    const mBadge = s.media_file
      ? `<span class="badge ${s.media_type === "video" ? "badge-video" : "badge-ok"}">${s.media_type === "video" ? "HDMI Video" : "Audio"}: ${esc(s.media_file)}</span>`
      : `<span class="badge">Lights Only</span>`;
    const fseqMeta = hasFseq
      ? `${esc(s.fseq_file)} ${mBadge}`
      : `<span class="badge">No .fseq yet</span> ${s.media_file ? mBadge : ""}`;
    const avMs = Math.round(Number(s.av_offset_ms) || 0);
    const progOpts = SHOW_PROGRESS_STAGES.slice()
      .reverse()
      .map((p) => `<option value="${p.id}" ${p.id === prog ? "selected" : ""}>${esc(p.label)}</option>`)
      .join("");
    return `
      <div class="list-item">
        <div style="flex:1; min-width:220px;">
          <div class="show-title-row">
            <strong>${esc(s.name)}</strong>
            <select class="show-prog-select prog-${esc(prog)}" title="Change development progress" onchange="onShowProgressChange('${esc(s.id)}', this.value)">${progOpts}</select>
            ${s.private ? `<span class="badge badge-private admin-only" title="Hidden from Guest Mode">Private</span>` : ""}
          </div>
          <div class="muted" style="margin-top:3px;">${fseqMeta}</div>
          ${s.notes ? `<div class="show-notes-line">${esc(s.notes)}</div>` : ""}
          ${
            hasFseq
              ? `<div class="show-av-inline">
                  <span>A/V Delay:</span>
                  <input id="showAvSlider-${esc(s.id)}" type="range" min="-1000" max="1000" step="5" value="${Math.max(-1000, Math.min(1000, avMs))}" oninput="onShowListAvInput('${esc(s.id)}', this.value, false)" onchange="onShowListAvInput('${esc(s.id)}', this.value, true)" />
                  <strong id="showAvVal-${esc(s.id)}">${fmtSignedMs(avMs)}</strong>
                  <button type="button" class="btn btn-sm btn-subtle" onclick="onShowListAvInput('${esc(s.id)}', 0)">0</button>
                </div>`
              : ""
          }
        </div>
        <div class="btn-row">
          ${
            hasFseq
              ? `<button class="btn btn-primary btn-sm" onclick="playShow('${esc(s.id)}', false)">&#9654; Play</button>
                 <button class="btn btn-sm" onclick="playShow('${esc(s.id)}', true)">&#128257; Loop</button>`
              : ""
          }
          <button class="btn btn-sm" onclick="editShow('${esc(s.id)}')">Edit</button>
          <button class="btn btn-danger btn-sm" onclick="deleteShow('${esc(s.id)}')">Delete</button>
        </div>
      </div>`;
  };

  const stagesToShow =
    activeShowFilter === "all"
      ? SHOW_PROGRESS_STAGES
      : SHOW_PROGRESS_STAGES.filter((p) => p.id === activeShowFilter);

  const sections = [];
  for (const st of stagesToShow) {
    const items = shows.filter((s) => (s.progress || "finished") === st.id);
    if (!items.length) continue;
    if (activeShowFilter === "all") {
      sections.push(
        `<div class="show-group-head"><span class="prog-dot prog-${st.id}"></span><span>${esc(st.label)}</span><span class="show-filter-count">${items.length}</span></div>`
      );
    }
    sections.push(...items.map(renderShowRow));
  }

  list.innerHTML = sections.length
    ? sections.join("")
    : `<div class="muted">No shows in "${esc(showProgressMeta(activeShowFilter).label)}" yet.</div>`;
}

function populateShowFseqSelect(selectedName = "") {
  const fSel = document.getElementById("showFseqSelect");
  const list = filesCache.fseq || [];
  let opts = `<option value="" ${!selectedName ? "selected" : ""}>None (Idea / No sequence yet)</option>`;
  if (list.length) {
    opts += list
      .map(
        (f) =>
          `<option value="${esc(f.filename)}" ${f.filename === selectedName ? "selected" : ""}>${esc(f.filename)} (${f.duration_sec || "?"}s @ ${f.fps || "?"}fps)</option>`
      )
      .join("");
    if (selectedName && !list.some((f) => f.filename === selectedName)) {
      opts = `<option value="${esc(selectedName)}" selected>${esc(selectedName)}</option>` + opts;
    }
  } else if (selectedName) {
    opts = `<option value="${esc(selectedName)}" selected>${esc(selectedName)}</option>` + opts;
  }
  fSel.innerHTML = opts;
}

window.editShow = async function (showId) {
  const show = ((appConfig && appConfig.shows) || []).find((s) => s.id === showId);
  if (!show) return;
  await loadFiles();
  document.querySelector("#showModal h2").textContent = "Edit Show";
  document.getElementById("showId").value = show.id;
  document.getElementById("showName").value = show.name;
  document.getElementById("showProgressSelect").value = show.progress || "finished";
  document.getElementById("showAvOffset").value = Math.round(Number(show.av_offset_ms) || 0);
  document.getElementById("showNotes").value = show.notes || "";
  const shPrivEl = document.getElementById("showPrivate");
  if (shPrivEl) shPrivEl.checked = !!show.private;

  populateShowFseqSelect(show.fseq_file || "");

  const mSel = document.getElementById("showMediaSelect");
  mSel.innerHTML =
    `<option value="">None (Lights only)</option>` +
    filesCache.media.map((m) => `<option value="${esc(m.filename)}" ${m.filename === show.media_file ? "selected" : ""}>[${m.media_type.toUpperCase()}] ${esc(m.filename)}</option>`).join("");

  document.getElementById("showModal").classList.remove("hidden");
};

window.playShow = async function (showId, loop) {
  const foundShow = (appConfig && appConfig.shows || []).find((s) => s.id === showId);
  activeEngineMode = "show";
  activeShowId = showId;
  activeShowFseq = (foundShow && foundShow.fseq_file) || "";
  activeShowPaused = false;
  activeShowName = (foundShow && foundShow.name) || "";
  renderHomeShows();
  _syncShowStateUi();
  try {
    await api("/api/playback/start", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ show_id: showId, loop: !!loop }),
    });
    toast(loop ? "Show looping" : "Show started");
    pollStatus();
  } catch (e) {
    toast("Start failed: " + e.message);
    pollStatus();
  }
};

window.toggleQuickShow = async function (showId) {
  if (activeShowId === showId) {
    const nextPaused = !activeShowPaused;
    activeShowPaused = nextPaused;
    renderHomeShows();
    _syncShowStateUi();
    try {
      await api("/api/playback/pause", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ paused: nextPaused }),
      });
    } catch (e) {
      toast((nextPaused ? "Pause" : "Resume") + " failed: " + e.message);
    }
    pollStatus();
    return;
  }
  await playShow(showId, false);
};

window.stopQuickShow = async function () {
  const wasMediaOnly = !activeShowId && !!activeMediaFile;
  activeEngineMode = "idle";
  activeShowId = "";
  activeShowFseq = "";
  activeShowPaused = false;
  activeShowName = "";
  activeMediaFile = "";
  activeMediaType = "";
  activeMediaLoop = false;
  activeMediaPaused = false;
  renderHomeShows();
  renderMediaList();
  _syncShowStateUi();
  try {
    await api("/api/playback/stop", { method: "POST" });
    toast(wasMediaOnly ? "Media stopped" : "Show stopped");
  } catch (e) {
    toast("Stop failed: " + e.message);
  }
  pollStatus();
};

window.deleteShow = async function (showId) {
  await api(`/api/shows/${showId}`, { method: "DELETE" });
  await loadConfig();
  toast("Show deleted");
};

document.getElementById("btnNewShow").addEventListener("click", async () => {
  await loadFiles();
  document.querySelector("#showModal h2").textContent = "New Show";
  document.getElementById("showId").value = "";
  document.getElementById("showName").value = "";
  document.getElementById("showProgressSelect").value =
    activeShowFilter !== "all" ? activeShowFilter : "idea";
  document.getElementById("showAvOffset").value = "0";
  document.getElementById("showNotes").value = "";
  const shPrivEl = document.getElementById("showPrivate");
  if (shPrivEl) shPrivEl.checked = false;

  populateShowFseqSelect("");

  const mSel = document.getElementById("showMediaSelect");
  mSel.innerHTML =
    `<option value="">None (Lights only)</option>` +
    filesCache.media.map((m) => `<option value="${esc(m.filename)}">[${m.media_type.toUpperCase()}] ${esc(m.filename)}</option>`).join("");

  document.getElementById("showModal").classList.remove("hidden");
});

document.getElementById("showForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const fseq = document.getElementById("showFseqSelect").value || "";
  const progress = document.getElementById("showProgressSelect").value || "idea";
  const media = document.getElementById("showMediaSelect").value || null;
  const mediaMeta = filesCache.media.find((m) => m.filename === media);
  const notes = document.getElementById("showNotes").value.trim();

  await api("/api/shows", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      id: document.getElementById("showId").value || "",
      name: document.getElementById("showName").value.trim(),
      fseq_file: fseq,
      media_file: media,
      media_type: mediaMeta ? mediaMeta.media_type : "none",
      av_offset_ms: +document.getElementById("showAvOffset").value || 0,
      progress,
      notes,
      private: !!document.getElementById("showPrivate")?.checked,
    }),
  });
  closeModal("showModal");
  await loadConfig();
  toast("Show saved");
});

async function loadFiles() {
  filesCache = await api("/api/files");
  const fl = document.getElementById("fseqList");
  fl.innerHTML = filesCache.fseq.length
    ? filesCache.fseq
        .map(
          (f, idx) => `
          <div class="list-item">
            <div style="flex:1; min-width:0; word-break:break-word;">
              <strong>${esc(f.filename)}</strong>
              <div class="muted">${f.error ? esc(f.error) : `v${f.version} · ${f.duration_sec}s @ ${f.fps} Hz · ${f.channels} ch · ${fmtBytes(f.size_bytes)}`}</div>
            </div>
            <div class="btn-row">
              <button class="btn btn-sm" onclick="openEditFile('fseq', ${idx})">Edit</button>
              <button class="btn btn-danger btn-sm" onclick="deleteFileByIndex('fseq', ${idx})">Delete</button>
            </div>
          </div>`
        )
        .join("")
    : `<div class="muted">No .fseq files uploaded yet.</div>`;

  renderMediaList();
  if (authRole !== "guest" && !_ytPollTimer) {
    loadYouTubeDownloads(true);
  }
}

function renderMediaList() {
  const ml = document.getElementById("mediaList");
  if (!ml) return;
  const media = (filesCache && filesCache.media) || [];
  ml.innerHTML = media.length
    ? media
        .map((m, idx) => {
          const isPlaying = !activeShowId && activeMediaFile === m.filename;
          const statusBadge = isPlaying
            ? ` <span class="badge ${activeMediaPaused ? "badge-warn" : "badge-ok"}">${activeMediaPaused ? "PAUSED" : (activeMediaLoop ? "LOOPING" : "PLAYING")}</span>`
            : "";
          const playBtns = isPlaying
            ? `<button class="btn btn-danger btn-sm" onclick="stopQuickShow()">Stop</button>`
            : `<button class="btn btn-primary btn-sm" onclick="playMediaFile(${idx}, false)">&#9654; Play</button>
              <button class="btn btn-sm" onclick="playMediaFile(${idx}, true)" title="Play continuously on loop">Loop</button>`;
          return `
          <div class="list-item"${isPlaying ? ' style="border-color:rgba(124,92,255,0.55);"' : ""}>
            <div style="flex:1; min-width:0; word-break:break-word;">
              <strong>${esc(m.filename)}</strong>
              <div class="muted"><span class="badge ${m.media_type === "video" ? "badge-video" : "badge-ok"}">${m.media_type.toUpperCase()}</span>${statusBadge} ${fmtBytes(m.size_bytes)}</div>
            </div>
            <div class="btn-row">
              ${playBtns}
              <button class="btn btn-sm" onclick="openEditFile('media', ${idx})">Edit</button>
              <button class="btn btn-danger btn-sm" onclick="deleteFileByIndex('media', ${idx})">Delete</button>
            </div>
          </div>`;
        })
        .join("")
    : `<div class="muted">No audio or video files uploaded yet.</div>`;
}

window.playMediaFile = async function (idx, loop = false) {
  const m = ((filesCache && filesCache.media) || [])[idx];
  if (!m) return;
  try {
    await api("/api/playback/media/start", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ filename: m.filename, loop: !!loop }),
    });
    activeShowId = "";
    activeShowFseq = "";
    activeShowPaused = false;
    activeShowName = "";
    activeMediaFile = m.filename;
    activeMediaType = m.media_type || "audio";
    activeMediaLoop = !!loop;
    activeMediaPaused = false;
    renderMediaList();
    toast(`Playing ${m.filename}${loop ? " (loop)" : ""}`);
  } catch (e) {
    toast("Play media failed: " + e.message);
  }
  pollStatus();
};

function setFileEditModalDetails(kind, f) {
  const isFseq = kind === "fseq";
  document.getElementById("fileEditKind").value = kind;
  document.getElementById("fileEditOrigName").value = f.filename;
  document.getElementById("fileEditTitle").textContent = isFseq ? "Edit Sequence" : "Edit Media";
  const inputEl = document.getElementById("fileEditRenameInput");
  inputEl.value = f.filename;
  inputEl.placeholder = isFseq ? "MyShow.fseq" : "song.mp4";
  document.getElementById("fileEditMeta").textContent = isFseq
    ? f.error
      ? f.error
      : `v${f.version} · ${f.duration_sec}s @ ${f.fps} Hz · ${f.channels} ch · ${fmtBytes(f.size_bytes)}`
    : `${(f.media_type || "media").toUpperCase()} · ${fmtBytes(f.size_bytes)}`;
  document.getElementById("fileEditReplaceTitle").textContent = isFseq
    ? "Replace Sequence Data"
    : "Replace Media File";
  document.getElementById("fileEditReplaceBtnText").textContent = isFseq
    ? "Upload Replacement .fseq"
    : "Upload Replacement Media";
  document.getElementById("fileEditReplaceInput").accept = isFseq
    ? ".fseq"
    : ".mp3,.wav,.ogg,.flac,.m4a,.mp4,.mkv,.mov,.webm";
}

window.openEditFile = function (kind, idx) {
  const list = kind === "fseq" ? filesCache.fseq : filesCache.media;
  const f = (list || [])[idx];
  if (!f) return;
  setFileEditModalDetails(kind, f);
  document.getElementById("fileEditModal").classList.remove("hidden");
};

document.getElementById("fileEditForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const kind = document.getElementById("fileEditKind").value;
  const orig = document.getElementById("fileEditOrigName").value;
  const newName = document.getElementById("fileEditRenameInput").value.trim();
  if (!kind || !orig || !newName) return;
  if (newName === orig || (kind === "fseq" && (newName.toLowerCase().endsWith(".fseq") ? newName : newName + ".fseq") === orig)) {
    closeModal("fileEditModal");
    return;
  }
  try {
    const res = await api(`/api/files/${kind}/${encodeURIComponent(orig)}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ new_filename: newName }),
    });
    if (res.file) setFileEditModalDetails(kind, res.file);
    await Promise.all([loadConfig(), loadFiles()]);
    const showMsg = res.updated_shows ? ` (updated ${res.updated_shows} show${res.updated_shows > 1 ? "s" : ""})` : "";
    toast(`Renamed to ${res.filename}${showMsg}`);
    closeModal("fileEditModal");
  } catch (err) {
    toast("Rename failed: " + err.message);
  }
});

document.getElementById("fileEditReplaceInput").addEventListener("change", async (e) => {
  const file = e.target.files[0];
  const kind = document.getElementById("fileEditKind").value;
  const orig = document.getElementById("fileEditOrigName").value;
  if (!file || !kind || !orig) return;
  const fd = new FormData();
  fd.append("file", file);
  toast(`Uploading replacement for ${orig}...`);
  try {
    const res = await api(`/api/files/${kind}/${encodeURIComponent(orig)}/replace`, {
      method: "POST",
      body: fd,
    });
    if (res.file) setFileEditModalDetails(kind, res.file);
    await loadFiles();
    const f = res.file || {};
    toast(
      kind === "fseq"
        ? `Replaced ${orig} (${f.fps || "?"} Hz, ${f.duration_sec || "?"}s)`
        : `Replaced ${orig} (${fmtBytes(f.size_bytes)})`
    );
  } catch (err) {
    toast("Replace failed: " + err.message);
  }
  e.target.value = "";
});

window.deleteFileByIndex = async function (kind, idx) {
  const list = kind === "fseq" ? filesCache.fseq : filesCache.media;
  const item = (list || [])[idx];
  if (!item) return;
  try {
    await api(`/api/files/${kind}/${encodeURIComponent(item.filename)}`, { method: "DELETE" });
    await loadFiles();
    toast("Deleted " + item.filename);
  } catch (err) {
    toast("Delete failed: " + err.message);
  }
};

async function handleUpload(inputEl, endpoint) {
  const file = inputEl.files[0];
  if (!file) return;
  const fd = new FormData();
  fd.append("file", file);
  toast("Uploading " + file.name + "...");
  try {
    await api(endpoint, { method: "POST", body: fd });
    toast("Uploaded " + file.name);
    await loadFiles();
  } catch (err) {
    toast("Upload failed: " + err.message);
  }
  inputEl.value = "";
}

document.getElementById("uploadFseqInput").addEventListener("change", (e) => handleUpload(e.target, "/api/files/fseq"));
document.getElementById("uploadMediaInput").addEventListener("change", (e) => handleUpload(e.target, "/api/files/media"));

// ---------------- YOUTUBE DOWNLOAD (yt-dlp) ----------------
let ytJobsCache = [];
let ytCapabilities = { available: true, tool: "", ffmpeg_available: true };
let _ytPollTimer = null;
let _ytHydrated = false;
const _ytDismissedIds = new Set();
const _ytNotifiedDone = new Set();

function renderYouTubeDownloadJobs() {
  const el = document.getElementById("ytDownloadJobs");
  if (!el) return;
  const visible = (ytJobsCache || []).filter((j) => {
    if (_ytDismissedIds.has(j.id)) return false;
    return j.status === "queued" || j.status === "downloading" || j.status === "processing" || _ytHydrated;
  }).filter((j) => !_ytDismissedIds.has(j.id) && (j.status === "queued" || j.status === "downloading" || j.status === "processing" || j.status === "error" || j.status === "done"));

  if (!visible.length) {
    el.classList.add("hidden");
    el.innerHTML = "";
    return;
  }
  el.classList.remove("hidden");
  el.innerHTML = visible
    .slice(0, 6)
    .map((j) => {
      const active = j.status === "queued" || j.status === "downloading" || j.status === "processing";
      const pct = Math.max(0, Math.min(100, Number(j.progress_pct) || 0));
      const fmtBadge = `<span class="badge ${j.format === "mp4" ? "badge-video" : "badge-ok"}">${esc((j.format || "mp4").toUpperCase())}</span>`;
      const label = j.filename || j.title || j.requested_filename || j.url;
      let statusLine = esc(j.phase || j.status);
      if (j.status === "done") {
        statusLine = `Saved (${fmtBytes(j.size_bytes || 0)})`;
      } else if (j.status === "error") {
        statusLine = `<span style="color:var(--danger,#ef4444);">${esc(j.error || "Download failed")}</span>`;
      }
      const progressBar = active
        ? `<div style="height:5px; border-radius:999px; background:rgba(255,255,255,0.09); overflow:hidden; margin-top:6px;">
             <div style="height:100%; width:${pct}%; background:var(--accent,#7c5cff); transition:width 0.25s ease;"></div>
           </div>`
        : "";
      const actions = active
        ? `<button type="button" class="btn btn-danger btn-sm" onclick="cancelYouTubeJob('${esc(j.id)}')">Cancel</button>`
        : j.status === "done" && j.filename
        ? `<button type="button" class="btn btn-primary btn-sm" data-filename="${esc(j.filename)}" onclick="playMediaByFilename(this.dataset.filename)">&#9654; Play</button>
           <button type="button" class="btn btn-sm btn-subtle" onclick="dismissYouTubeJob('${esc(j.id)}')" title="Dismiss">&times;</button>`
        : `<button type="button" class="btn btn-sm btn-subtle" onclick="dismissYouTubeJob('${esc(j.id)}')" title="Dismiss">&times;</button>`;
      return `
        <div class="list-item" style="border-color:rgba(124,92,255,0.35);">
          <div style="flex:1; min-width:0; word-break:break-word;">
            <div>${fmtBadge} <strong>${esc(label)}</strong></div>
            <div class="muted" style="margin-top:2px;">${statusLine}</div>
            ${progressBar}
          </div>
          <div class="btn-row">${actions}</div>
        </div>`;
    })
    .join("");
}

function _scheduleYouTubePoll() {
  if (_ytPollTimer) {
    clearTimeout(_ytPollTimer);
    _ytPollTimer = null;
  }
  const hasActive = (ytJobsCache || []).some(
    (j) => j.status === "queued" || j.status === "downloading" || j.status === "processing"
  );
  if (hasActive) {
    _ytPollTimer = setTimeout(() => {
      _ytPollTimer = null;
      loadYouTubeDownloads(true);
    }, 1000);
  }
}

async function loadYouTubeDownloads(quiet = true) {
  if (authRole === "guest") return;
  try {
    const res = await api("/api/files/media/youtube");
    ytCapabilities = {
      available: !!res.available,
      tool: res.tool || "",
      ffmpeg_available: !!res.ffmpeg_available,
    };
    const jobs = Array.isArray(res.jobs) ? res.jobs : [];
    const wasHydrated = _ytHydrated;
    _ytHydrated = true;

    let anyNewDone = false;
    for (const j of jobs) {
      if (j.status === "done" && !_ytNotifiedDone.has(j.id)) {
        _ytNotifiedDone.add(j.id);
        if (wasHydrated) {
          anyNewDone = true;
          toast(`Saved ${j.filename || "YouTube media"}`);
        } else {
          // Don't clutter Media card with old already-finished jobs from before page reload
          _ytDismissedIds.add(j.id);
        }
      } else if (!wasHydrated && (j.status === "error" || j.status === "cancelled")) {
        _ytDismissedIds.add(j.id);
      }
    }
    ytJobsCache = jobs;
    renderYouTubeDownloadJobs();
    if (anyNewDone) {
      await loadFiles();
    }
    _scheduleYouTubePoll();
  } catch (err) {
    if (!quiet) toast("YouTube status check failed: " + err.message);
  }
}

window.openYouTubeDownloadModal = async function () {
  const urlEl = document.getElementById("ytUrlInput");
  const fnEl = document.getElementById("ytFilenameInput");
  const warnEl = document.getElementById("ytToolWarning");
  const submitEl = document.getElementById("btnYtDownloadSubmit");
  if (urlEl) urlEl.value = "";
  if (fnEl) fnEl.value = "";
  openModal("ytDownloadModal");
  setTimeout(() => urlEl?.focus(), 40);
  await loadYouTubeDownloads(true);
  if (warnEl) {
    if (!ytCapabilities.available) {
      warnEl.textContent = "yt-dlp is not installed on the server. Install yt-dlp in the Pi virtualenv to enable downloads.";
      warnEl.classList.remove("hidden");
    } else if (!ytCapabilities.ffmpeg_available) {
      warnEl.textContent = "ffmpeg is not installed — MP3 conversion and some MP4 merges require ffmpeg.";
      warnEl.classList.remove("hidden");
    } else {
      warnEl.classList.add("hidden");
      warnEl.textContent = "";
    }
  }
  if (submitEl) submitEl.disabled = !ytCapabilities.available;
};

document.getElementById("ytDownloadForm")?.addEventListener("submit", async (e) => {
  e.preventDefault();
  const url = (document.getElementById("ytUrlInput")?.value || "").trim();
  const format = document.getElementById("ytFormatSelect")?.value || "mp4";
  const filename = (document.getElementById("ytFilenameInput")?.value || "").trim();
  const submitEl = document.getElementById("btnYtDownloadSubmit");
  if (!url) return;
  if (submitEl) submitEl.disabled = true;
  try {
    const res = await api("/api/files/media/youtube", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ url, format, filename: filename || null }),
    });
    if (res && res.job) {
      _ytHydrated = true;
      _ytDismissedIds.delete(res.job.id);
      ytJobsCache = [res.job, ...(ytJobsCache || []).filter((j) => j.id !== res.job.id)];
      renderYouTubeDownloadJobs();
      _scheduleYouTubePoll();
    }
    closeModal("ytDownloadModal");
    toast(`Downloading YouTube ${format.toUpperCase()}…`);
  } catch (err) {
    toast("YouTube download failed: " + err.message, 4500);
  } finally {
    if (submitEl) submitEl.disabled = !ytCapabilities.available;
  }
});

window.cancelYouTubeJob = async function (jobId) {
  if (!jobId) return;
  try {
    await api(`/api/files/media/youtube/${encodeURIComponent(jobId)}/cancel`, { method: "POST" });
    toast("Download cancelled");
    await loadYouTubeDownloads(true);
  } catch (err) {
    toast("Cancel failed: " + err.message);
  }
};

window.dismissYouTubeJob = function (jobId) {
  if (!jobId) return;
  _ytDismissedIds.add(jobId);
  renderYouTubeDownloadJobs();
};

window.playMediaByFilename = async function (filename) {
  if (!filename) return;
  const idx = ((filesCache && filesCache.media) || []).findIndex((m) => m.filename === filename);
  if (idx >= 0) {
    await window.playMediaFile(idx, false);
    return;
  }
  await loadFiles();
  const idx2 = ((filesCache && filesCache.media) || []).findIndex((m) => m.filename === filename);
  if (idx2 >= 0) {
    await window.playMediaFile(idx2, false);
  }
};

// ---------------- WEB UI LOGIN & SESSION LOCK ----------------
function setPasswordInputVisible(inputId, visible) {
  const inp = document.getElementById(inputId);
  if (!inp) return;
  const show = !!visible;
  inp.type = show ? "text" : "password";
  document.querySelectorAll(`[data-toggle-password="${inputId}"]`).forEach((btn) => {
    btn.classList.toggle("is-visible", show);
    btn.setAttribute("aria-pressed", show ? "true" : "false");
    btn.setAttribute("aria-label", show ? "Hide password" : "Show password");
    btn.title = show ? "Hide password" : "Show password";
  });
}

document.addEventListener("click", (e) => {
  const btn = e.target?.closest?.("[data-toggle-password]");
  if (!btn) return;
  e.preventDefault();
  const inputId = btn.getAttribute("data-toggle-password");
  const inp = inputId ? document.getElementById(inputId) : null;
  if (!inp) return;
  const nextVisible = inp.type === "password";
  setPasswordInputVisible(inputId, nextVisible);
  inp.focus();
});

function showLoginOverlay() {
  authRequiredLocked = true;
  setPasswordInputVisible("loginPassword", false);
  const ov = document.getElementById("loginOverlay");
  if (ov) {
    ov.classList.remove("hidden");
    setTimeout(() => document.getElementById("loginPassword")?.focus(), 40);
  }
}

function hideLoginOverlay() {
  authRequiredLocked = false;
  setPasswordInputVisible("loginPassword", false);
  document.getElementById("loginOverlay")?.classList.add("hidden");
  const err = document.getElementById("loginError");
  if (err) {
    err.textContent = "";
    err.classList.add("hidden");
  }
}

document.getElementById("loginForm")?.addEventListener("submit", async (e) => {
  e.preventDefault();
  const pw = document.getElementById("loginPassword").value;
  const remember = document.getElementById("loginRemember").checked;
  const errEl = document.getElementById("loginError");
  errEl.classList.add("hidden");
  try {
    const res = await fetch("/api/auth/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ password: pw, remember }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      errEl.textContent = data.detail || "Login failed";
      errEl.classList.remove("hidden");
      return;
    }
    document.getElementById("loginPassword").value = "";
    hideLoginOverlay();
    document.getElementById("btnLogout")?.classList.remove("hidden");
    await bootAuthenticatedData();
    toast("Unlocked TetraManager");
  } catch (err) {
    errEl.textContent = err.message || "Connection error";
    errEl.classList.remove("hidden");
  }
});

document.getElementById("btnLogout")?.addEventListener("click", async () => {
  window.TetraWS?.disconnect();
  try {
    await fetch("/api/auth/logout", { method: "POST" });
  } catch (_) {}
  authRequiredLocked = true;
  window.location.replace("/");
});

// ---------------- SECURITY & HARDWARE ENCRYPTION PANEL ----------------
function _updateSecDirtyUi() {
  const hint = document.getElementById("secFleetUnsavedHint");
  if (hint) hint.classList.toggle("hidden", !_secFleetDirty);
}

function _syncBridgeBlockedUi(bridgeSt) {
  if (bridgeSt && typeof bridgeSt === "object") {
    _lastBridgeStatus = bridgeSt;
  }
  const br = _lastBridgeStatus;
  const isBlocked = !!(authRole !== "guest" && br && br.blocked_active);
  const srcIp = (br && br.blocked_source_ip) || "";
  const reason = (br && br.blocked_reason) || "";
  const totalBlk = Number((br && br.blocked_packets) || 0);
  const reasonText =
    reason === "ip_not_allowed"
      ? `${srcIp || "Sender IP"} is not in Allowed xLights Sender IP(s).`
      : "Live xLights DDP Bridge is disabled in Security Settings.";

  const pill = document.getElementById("bridgeBlockedPill");
  const pillTxt = document.getElementById("bridgeBlockedPillText");
  if (pill && pillTxt) {
    pill.classList.toggle("hidden", !isBlocked);
    if (isBlocked) {
      pillTxt.textContent = srcIp ? `xLights Blocked · ${srcIp}` : "xLights Blocked";
      pill.title = `${totalBlk.toLocaleString()} UDP 4048 packet(s) dropped — ${reasonText} Click to configure.`;
    }
  }

  const alertBox = document.getElementById("secDdpBridgeBlockedAlert");
  const alertTitle = document.getElementById("secDdpBridgeBlockedTitle");
  const alertDesc = document.getElementById("secDdpBridgeBlockedDesc");
  const allowBtn = document.getElementById("btnQuickAllowBlockedBridge");
  if (alertBox) {
    alertBox.classList.toggle("hidden", !isBlocked);
    if (isBlocked) {
      if (alertTitle) {
        alertTitle.textContent = srcIp
          ? `Blocked xLights DDP packets from ${srcIp}`
          : "Blocked inbound xLights DDP packets";
      }
      if (alertDesc) {
        alertDesc.textContent = `${totalBlk.toLocaleString()} packet(s) dropped on UDP ${br.port || 4048} — ${reasonText}`;
      }
      if (allowBtn) {
        allowBtn.dataset.blockedIp = srcIp;
        allowBtn.textContent = srcIp ? `Enable & Allow ${srcIp}` : "Enable DDP Bridge";
      }
    }
  }
}

document.getElementById("bridgeBlockedPill")?.addEventListener("click", () => {
  window.openSettingsSubtab("security");
});

async function loadSecurityStatus(opts = {}) {
  try {
    securityState = await api("/api/security/status");
    renderSecuritySettings(opts);
  } catch (_) {}
}

function renderSecuritySettings(opts = {}) {
  if (!securityState) return;
  const forceForm = !!opts.forceForm;
  const s = securityState;
  const badge = document.getElementById("secFleetBadge");
  if (badge) {
    badge.textContent = s.fleet_configured ? `ACTIVE (${s.fleet_default_mode.toUpperCase()})` : "NOT CONFIGURED";
    badge.className = "badge " + (s.fleet_configured ? (s.fleet_default_mode === "encrypted" ? "badge-sec-enc" : "badge-sec-auth") : "");
  }
  const fpEl = document.getElementById("secFleetFp");
  if (fpEl) {
    fpEl.textContent = s.fleet_configured ? `· Fleet ID ${s.fleet_key_fp}` : "";
  }
  const c = s.counts || {};
  const cntEl = document.getElementById("secFleetCounts");
  if (cntEl) {
    const parts = [];
    if (c.encrypted) parts.push(`${c.encrypted} Encrypted`);
    if (c.auth) parts.push(`${c.auth} Authenticated`);
    if (c.open) parts.push(`${c.open} Open`);
    if (c.mismatch) parts.push(`${c.mismatch} Mismatch`);
    if (c.legacy) parts.push(`${c.legacy} Legacy v1.4.1`);
    cntEl.textContent = parts.length ? parts.join(" · ") : "No nodes discovered yet";
  }
  if (forceForm || !_secFleetDirty) {
    const modeSel = document.getElementById("secDefaultMode");
    if (modeSel && s.fleet_default_mode) modeSel.value = s.fleet_default_mode;
    const strictEl = document.getElementById("secStrictDisc");
    if (strictEl) strictEl.checked = !!s.strict_discovery;
    const brEnEl = document.getElementById("secDdpBridgeEnabled");
    if (brEnEl) brEnEl.checked = !!s.ddp_bridge_enabled;
    const brIpsEl = document.getElementById("secDdpBridgeIps");
    if (brIpsEl && (forceForm || document.activeElement !== brIpsEl)) {
      brIpsEl.value = (s.ddp_bridge_allowed_ips || []).join(", ");
    }
  }
  _updateSecDirtyUi();
  if (s.bridge) _syncBridgeBlockedUi(s.bridge);

  const sslBadge = document.getElementById("secSslBadge");
  const sslInfo = document.getElementById("secSslInfo");
  if (sslBadge && sslInfo) {
    if (s.ssl_enabled) {
      sslBadge.textContent = `TLS ACTIVE (:${s.ssl_https_port || 8443})`;
      sslBadge.className = "badge badge-sec-enc";
      const fpShort = s.ssl_ca_sha256 ? s.ssl_ca_sha256.slice(0, 16) + "…" : "";
      sslInfo.textContent = `HTTPS ECDSA P-256 active · CA SHA-256: ${fpShort}. Install Root CA once on your PC/phone for a green padlock & LAN Web Serial.`;
    } else {
      sslBadge.textContent = "HTTP ONLY";
      sslBadge.className = "badge badge-warn";
      sslInfo.textContent = "TLS is disabled (--no-ssl). Restart TetraManager without --no-ssl to enable HTTPS.";
    }
  }

  const uiBadge = document.getElementById("secUiBadge");
  if (uiBadge) {
    uiBadge.textContent = s.ui_auth_enabled ? "LOCKED" : "UNLOCKED";
    uiBadge.className = "badge " + (s.ui_auth_enabled ? "badge-sec-auth" : "");
  }
  if (forceForm || !_secUiAuthDirty) {
    const uiChk = document.getElementById("secUiAuthEnabled");
    if (uiChk) uiChk.checked = !!s.ui_auth_enabled;
    const guestChk = document.getElementById("secGuestModeEnabled");
    if (guestChk) guestChk.checked = s.guest_mode_enabled !== false;
  }
  document.getElementById("btnLogout")?.classList.toggle("hidden", !s.ui_auth_enabled);
}

["secDefaultMode", "secStrictDisc", "secDdpBridgeEnabled", "secDdpBridgeIps"].forEach((id) => {
  const el = document.getElementById(id);
  if (!el) return;
  const markDirty = () => {
    _secFleetDirty = true;
    _updateSecDirtyUi();
  };
  el.addEventListener("change", markDirty);
  if (el.tagName === "INPUT" && el.type === "text") {
    el.addEventListener("input", markDirty);
  }
});

["secUiAuthEnabled", "secGuestModeEnabled"].forEach((id) => {
  document.getElementById(id)?.addEventListener("change", () => {
    _secUiAuthDirty = true;
  });
});

function generateStrongPassword(len = 20) {
  const chars = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789!@#$%-_";
  const arr = new Uint32Array(len);
  crypto.getRandomValues(arr);
  return Array.from(arr, (x) => chars[x % chars.length]).join("");
}

document.getElementById("btnGenFleetPass")?.addEventListener("click", () => {
  const inp = document.getElementById("secFleetPass");
  inp.value = generateStrongPassword(20);
  inp.type = "text";
  document.getElementById("btnToggleFleetPass").textContent = "Hide";
  toast("Generated strong Fleet Password — click Save Fleet Security to apply");
});

document.getElementById("btnToggleFleetPass")?.addEventListener("click", () => {
  const inp = document.getElementById("secFleetPass");
  const show = inp.type === "password";
  inp.type = show ? "text" : "password";
  document.getElementById("btnToggleFleetPass").textContent = show ? "Hide" : "Show";
});

document.getElementById("btnUseMyIpBridge")?.addEventListener("click", () => {
  const myIp = securityState?.client_ip || "";
  if (!myIp) return toast("Could not detect client IP");
  document.getElementById("secDdpBridgeIps").value = myIp;
  document.getElementById("secDdpBridgeEnabled").checked = true;
  _secFleetDirty = true;
  _updateSecDirtyUi();
  toast(`Filled your IP (${myIp}) — click Save Fleet Security to apply`);
});

document.getElementById("btnQuickAllowBlockedBridge")?.addEventListener("click", async (ev) => {
  const btn = ev.currentTarget;
  const blockedIp = (btn?.dataset?.blockedIp || "").trim();
  const existing = (document.getElementById("secDdpBridgeIps")?.value || "")
    .split(",")
    .map((x) => x.trim())
    .filter(Boolean);
  const nextIps = blockedIp
    ? Array.from(new Set([...existing, blockedIp]))
    : existing;
  await withButtonSpinner(btn, "Allowing…", async () => {
    try {
      const res = await api("/api/security/fleet", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          ddp_bridge_enabled: true,
          ddp_bridge_allowed_ips: nextIps,
        }),
      });
      securityState = res.security;
      _secFleetDirty = false;
      renderSecuritySettings({ forceForm: true });
      toast(
        blockedIp
          ? `Enabled Live xLights DDP Bridge and allowed ${blockedIp}`
          : "Enabled Live xLights DDP Bridge",
        3800
      );
    } catch (e) {
      toast("Failed to enable DDP Bridge: " + e.message, 4500);
    }
  });
});

document.getElementById("btnSaveFleetSec")?.addEventListener("click", async (ev) => {
  const pw = document.getElementById("secFleetPass").value;
  const default_mode = document.getElementById("secDefaultMode").value;
  const strict_discovery = document.getElementById("secStrictDisc").checked;
  const ddp_bridge_enabled = document.getElementById("secDdpBridgeEnabled").checked;
  const ddp_bridge_allowed_ips = document
    .getElementById("secDdpBridgeIps")
    .value.split(",")
    .map((x) => x.trim())
    .filter(Boolean);
  const rotate_online_nodes = document.getElementById("secRotateOnline").checked;
  await withButtonSpinner(ev.currentTarget, rotate_online_nodes ? "Saving & rotating…" : "Saving…", async () => {
    try {
      const res = await api("/api/security/fleet", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          password: pw || null,
          default_mode,
          strict_discovery,
          ddp_bridge_enabled,
          ddp_bridge_allowed_ips,
          rotate_online_nodes,
        }),
      });
      securityState = res.security;
      _secFleetDirty = false;
      document.getElementById("secFleetPass").value = "";
      renderSecuritySettings({ forceForm: true });
      await loadControllers();
      const rotOk = (res.rotated || []).filter((r) => r.ok).length;
      const rotTot = (res.rotated || []).length;
      if (rotTot > 0) {
        toast(`Fleet Security saved & rotated ${rotOk}/${rotTot} paired node(s)`, 4000);
      } else {
        toast("Fleet Security saved", 3200);
      }
    } catch (e) {
      toast("Save failed: " + e.message, 4500);
    }
  });
});

async function runPairAllNodes(onlyUnpaired, triggerBtn = null) {
  if (!securityState || !securityState.fleet_configured) {
    toast("Set and save a Fleet Security Password in Settings first");
    document.querySelector('.tab[data-tab="settings"]')?.click();
    return;
  }
  const sec_mode = document.getElementById("secDefaultMode")?.value || securityState.fleet_default_mode || "encrypted";
  await withButtonSpinner(triggerBtn, onlyUnpaired ? "Pairing…" : "Updating fleet…", async () => {
    try {
      const res = await api("/api/security/pair-all", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ sec_mode, only_unpaired: onlyUnpaired }),
      });
      securityState = res.security;
      renderSecuritySettings();
      await loadControllers();
      if (res.total === 0) {
        toast("No eligible online nodes needed pairing");
      } else {
        const fails = (res.results || []).filter((r) => !r.ok);
        if (fails.length) {
          toast(`Secured ${res.succeeded}/${res.total} nodes (${fails[0].name}: ${fails[0].error})`, 4800);
        } else {
          toast(`Secured ${res.succeeded}/${res.total} nodes (${sec_mode})`, 4000);
        }
      }
    } catch (e) {
      toast("Fleet pairing failed: " + e.message, 4500);
    }
  });
}

document.getElementById("btnPairUnpaired")?.addEventListener("click", (ev) => runPairAllNodes(true, ev.currentTarget));
document.getElementById("btnLockAllNodes")?.addEventListener("click", (ev) => runPairAllNodes(false, ev.currentTarget));
document.getElementById("btnQuickPairFleet")?.addEventListener("click", (ev) => runPairAllNodes(false, ev.currentTarget));

document.getElementById("btnCopyFleetToUiPass")?.addEventListener("click", () => {
  const fp = document.getElementById("secFleetPass").value;
  if (!fp) return toast("Enter a Fleet Password first (or type any Web UI password directly)");
  document.getElementById("secUiPassword").value = fp;
  document.getElementById("secUiAuthEnabled").checked = true;
  _secUiAuthDirty = true;
  toast("Copied Fleet Password to Web UI password field — click Save Web UI Lock");
});

document.getElementById("btnSaveUiAuth")?.addEventListener("click", async (ev) => {
  const enabled = document.getElementById("secUiAuthEnabled").checked;
  const guest_mode_enabled = document.getElementById("secGuestModeEnabled")?.checked ?? true;
  const password = document.getElementById("secUiPassword").value;
  await withButtonSpinner(ev.currentTarget, "Saving…", async () => {
    try {
      const res = await api("/api/security/ui-auth", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ enabled, guest_mode_enabled, password: password || null }),
      });
      securityState = res.security;
      _secUiAuthDirty = false;
      document.getElementById("secUiPassword").value = "";
      renderSecuritySettings({ forceForm: true });
      toast(enabled ? "Web UI lock settings saved" : "TetraManager Web UI lock disabled", 3200);
    } catch (e) {
      toast("Web UI lock failed: " + e.message, 4500);
    }
  });
});

document.getElementById("btnRevealApiToken")?.addEventListener("click", async () => {
  const el = document.getElementById("secApiTokenVal");
  if (revealedApiToken) {
    revealedApiToken = "";
    el.textContent = "••••••••••••••••••••••••••••••••";
    document.getElementById("btnRevealApiToken").textContent = "Reveal";
    return;
  }
  try {
    const res = await api("/api/security/api-token");
    revealedApiToken = res.api_token || "";
    el.textContent = revealedApiToken;
    document.getElementById("btnRevealApiToken").textContent = "Hide";
  } catch (e) {
    toast("Failed to load API token: " + e.message);
  }
});

document.getElementById("btnCopyApiToken")?.addEventListener("click", async () => {
  try {
    const tok = revealedApiToken || (await api("/api/security/api-token")).api_token;
    await navigator.clipboard.writeText(tok);
    toast("Copied Bearer API token");
  } catch (e) {
    toast("Copy failed: " + e.message);
  }
});

document.getElementById("btnRotateApiToken")?.addEventListener("click", async (ev) => {
  if (!confirm("Rotate the Bearer API token? Existing scripts using the old token will need updating.")) return;
  await withButtonSpinner(ev.currentTarget, "Rotating…", async () => {
    try {
      const res = await api("/api/security/api-token/rotate", { method: "POST" });
      revealedApiToken = res.api_token || "";
      document.getElementById("secApiTokenVal").textContent = revealedApiToken;
      document.getElementById("btnRevealApiToken").textContent = "Hide";
      toast("API token rotated", 3200);
    } catch (e) {
      toast("Rotate failed: " + e.message, 4500);
    }
  });
});

// ---------------- PER-NODE SECURITY & HARDWARE INSPECTOR MODAL ----------------
window.openNodeSecurityModal = async function (ctrlId) {
  await loadSecurityStatus();
  const item = controllersCache.find((x) => x.config.id === ctrlId);
  if (!item) return;
  const c = item.config;
  const t = item.telemetry || {};
  const fw = t.fw || "";
  const isLegacy = isLegacyNodeFw(fw);
  const hw = t.hw_sec || {};

  document.getElementById("nodeSecId").value = c.id;
  document.getElementById("nodeSecTitle").textContent = `Security · ${c.name}`;
  document.getElementById("nodeSecSub").textContent = `${c.ip} · MAC ${c.id} · FW ${fw || "unknown"}`;

  const modeLbl = isLegacy
    ? "Legacy v1.4.1 (Upgrade via OTA)"
    : t.sec_paired
    ? `${(t.sec_mode || "open").toUpperCase()}${t.key_match === false ? " (KEY MISMATCH)" : ""}`
    : "OPEN (Unpaired)";

  const kvHtml = [
    ["Status", modeLbl],
    ["Key Fingerprint", t.key_fp || "—"],
    ["Discovery Auth", t.disc_verified ? "Verified (HMAC)" : t.sec_paired ? "Unverified" : "Open"],
    ["Blocked Packets", `HTTP:${t.sec_http_err || 0} DDP:${t.sec_ddp_err || 0} Replay:${t.sec_replay_drop || 0}`],
  ]
    .map(
      ([k, v]) =>
        `<div class="sec-kv"><span class="sec-kv-lbl">${esc(k)}</span><span class="sec-kv-val">${esc(v)}</span></div>`
    )
    .join("");
  document.getElementById("nodeSecStatusGrid").innerHTML = kvHtml;

  const hwGrid = document.getElementById("nodeSecHwGrid");
  if (isLegacy || !hw.chip_model) {
    hwGrid.innerHTML = `<div class="muted">${
      isLegacy
        ? "This node is running firmware v" + esc(fw) + ". Push TetraNode v1.5.0+ via <strong>OTA</strong> to unlock Hardware AES-256-GCM encryption, authenticated OTA, and silicon diagnostics."
        : "Waiting for node hardware security telemetry..."
    }</div>`;
  } else {
    const pill = (ok, txt) =>
      `<span class="badge ${ok ? "badge-sec-enc" : ""}">${ok ? "✓" : "○"} ${esc(txt)}</span>`;
    hwGrid.innerHTML = `
      <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:6px;">
        <strong>Silicon Hardware Security (${esc(hw.chip_model)} rev ${esc(hw.chip_rev || "?")})</strong>
        <span class="muted">Active Crypto Peripherals &amp; eFuse State</span>
      </div>
      <div class="sec-hw-pills">
        ${pill(!!hw.hw_aes, "HW AES-256")}
        ${pill(!!hw.hw_sha, "HW SHA-256")}
        ${pill(!!hw.hw_trng, "HW TRNG")}
        ${pill(!!hw.flash_enc, `eFuse Flash Enc: ${hw.flash_enc_mode || "off"}`)}
        ${pill(!!hw.secure_boot, `eFuse Secure Boot: ${hw.secure_boot ? "ON" : "off"}`)}
        ${pill(!!hw.nvs_enc, `NVS Encryption: ${hw.nvs_enc ? "ON" : "off"}`)}
      </div>
      <div class="muted" style="font-size:0.75rem;">
        ${
          hw.secure_boot_v2_supported
            ? "This silicon revision supports Secure Boot v2 (RSA-3072) &amp; AES-256-XTS Flash Encryption via an advanced ESP-IDF custom bootloader (irreversible eFuses — never burned automatically)."
            : "This ESP32 silicon revision (< v3.0) supports AES-256-XTS Flash Encryption via ESP-IDF eFuses; Hardware AES-256-GCM, SHA-256, TRNG &amp; Authenticated Encrypted OTA are active right now in firmware."
        }
      </div>`;
  }

  const targetSel = document.getElementById("nodeSecModeSelect");
  targetSel.value =
    t.sec_paired && t.sec_mode && t.sec_mode !== "open"
      ? t.sec_mode
      : securityState?.fleet_default_mode || "encrypted";
  document.getElementById("nodeSecOldPassWrap").classList.toggle("hidden", !(t.sec_paired && t.key_match === false));
  document.getElementById("nodeSecOldPass").value = "";
  document.getElementById("btnNodeSecApply").disabled = isLegacy;
  document.getElementById("btnNodeSecReset").disabled = isLegacy || !t.sec_paired;
  document.getElementById("nodeSecModal").classList.remove("hidden");
};

document.getElementById("nodeSecForm")?.addEventListener("submit", async (e) => {
  e.preventDefault();
  const id = document.getElementById("nodeSecId").value;
  const sec_mode = document.getElementById("nodeSecModeSelect").value;
  const old_password = document.getElementById("nodeSecOldPass").value || null;
  if (!securityState?.fleet_configured) {
    toast("Set and save a Fleet Security Password in Settings first");
    return;
  }
  await withButtonSpinner("btnNodeSecApply", "Applying…", async () => {
    try {
      const res = await api(`/api/security/nodes/${encodeURIComponent(id)}`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ sec_mode, reset: false, old_password }),
      });
      securityState = res.security;
      renderSecuritySettings();
      await loadControllers();
      closeModal("nodeSecModal");
      toast(`Node paired & switched to ${sec_mode.toUpperCase()} (fp ${res.node_security?.key_fp || ""})`, 4000);
    } catch (err) {
      toast("Security update failed: " + err.message, 4500);
    }
  });
});

document.getElementById("btnNodeSecReset")?.addEventListener("click", async (ev) => {
  const id = document.getElementById("nodeSecId").value;
  const old_password = document.getElementById("nodeSecOldPass").value || null;
  if (!confirm("Unpair this node and return it to OPEN unauthenticated mode?")) return;
  await withButtonSpinner(ev.currentTarget, "Resetting…", async () => {
    try {
      const res = await api(`/api/security/nodes/${encodeURIComponent(id)}`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ sec_mode: "open", reset: true, old_password }),
      });
      securityState = res.security;
      renderSecuritySettings();
      await loadControllers();
      closeModal("nodeSecModal");
      toast("Node unpaired and reset to OPEN", 3600);
    } catch (err) {
      toast("Reset failed: " + err.message, 4500);
    }
  });
});

// ---------------- USB NODE SETUP WIZARD (Pi USB Serial + Web Serial) ----------------
function setUsbTab(tab) {
  if (window.TetraFlasher && window.TetraFlasher.isBusy() && tab !== "flash") {
    toast("Flashing in progress — wait until it finishes.");
    return;
  }
  usbActiveTab = tab;
  document.querySelectorAll("#usbModeTabs .pill").forEach((b) => {
    b.classList.toggle("active", b.dataset.usbTab === tab);
  });
  document.getElementById("usbPanePi").classList.toggle("hidden", tab !== "pi");
  document.getElementById("usbPaneWebSerial").classList.toggle("hidden", tab !== "webserial");
  document.getElementById("usbPaneFlash")?.classList.toggle("hidden", tab !== "flash");
  document.getElementById("usbPaneCli").classList.toggle("hidden", tab !== "cli");
  document.getElementById("usbProvisionFormWrap").classList.toggle("hidden", tab === "cli" || tab === "flash");
  if (tab === "flash" && window.TetraFlasher) {
    window.TetraFlasher.onTabShown();
  }
}

document.querySelectorAll("#usbModeTabs .pill").forEach((btn) => {
  btn.addEventListener("click", () => setUsbTab(btn.dataset.usbTab));
});

async function openUsbSetupWizard(initialTab = null) {
  await loadSecurityStatus();
  const hasWebSerial = typeof navigator !== "undefined" && "serial" in navigator;
  const banner = document.getElementById("usbWebSerialBanner");
  if (hasWebSerial) {
    banner.innerHTML = `<strong>Web Serial Ready:</strong> Plug your ESP32 into this computer's USB port and click <strong>Connect USB ESP32</strong> to configure Wi-Fi &amp; Encryption right from your browser.`;
    document.getElementById("btnWebSerialConnect").disabled = false;
  } else {
    banner.innerHTML = `<strong>Browser Web Serial requires HTTPS or localhost</strong> (Chrome/Edge). You're currently on <code>${esc(location.origin)}</code> — use the <strong>Raspberry Pi USB Port</strong> tab (plug ESP32 into the Pi) or the <strong>Windows flash.ps1 CLI</strong> tab instead!`;
    document.getElementById("btnWebSerialConnect").disabled = true;
  }

  document.getElementById("usbSecMode").value = securityState?.fleet_default_mode || "encrypted";
  document.getElementById("usbApplySec").checked = !!(securityState && securityState.fleet_configured);
  document.getElementById("usbDetectedBox").classList.add("hidden");
  document.getElementById("usbLogOut").classList.add("hidden");
  usbDetectedInfo = null;

  if (window.TetraFlasher) {
    window.TetraFlasher.init({
      releaseWebSerialPort,
      connectAndProvision: async (port, opts = {}) => {
        setUsbTab("webserial");
        try {
          await connectWebSerialWithPort(port, {
            isWebUsb: !!opts.isWebUsb,
            bootDelayMs: opts.bootDelayMs ?? 1200,
            probeRetries: 4,
            resetIfSilent: true,
          });
        } catch (e) {
          toast("Reconnect failed: " + e.message);
        }
      },
      toast,
      setButtonBusy,
      withButtonSpinner,
      waitForNodeOnlineByMac: async (mac, opts = {}) => {
        const norm = String(mac || "").toLowerCase().replace(/[^0-9a-f]/g, "");
        if (!norm) return { ok: false, timedOut: true };
        const found = (controllersCache || []).find(
          (x) => String(x.config?.id || "").toLowerCase().replace(/[^0-9a-f]/g, "") === norm
        );
        return waitForNodeOnline(norm, {
          prevUptime: found?.telemetry?.uptime_s ?? null,
          prevPart: found?.telemetry?.boot_partition || "",
          waitForReboot: true,
          timeoutMs: opts.timeoutMs ?? 30000,
          onStage: opts.onStage,
        });
      },
      isKnownNodeMac: (mac) => {
        const norm = String(mac || "").toLowerCase().replace(/[^0-9a-f]/g, "");
        return !!norm && (controllersCache || []).some(
          (x) => String(x.config?.id || "").toLowerCase().replace(/[^0-9a-f]/g, "") === norm
        );
      },
    });
  }

  const validTabs = new Set(["pi", "webserial", "flash", "cli"]);
  const chosenTab = typeof initialTab === "string" && validTabs.has(initialTab)
    ? initialTab
    : hasWebSerial
      ? "webserial"
      : "pi";
  setUsbTab(chosenTab);
  document.getElementById("usbSetupModal").classList.remove("hidden");
  await scanPiUsbPorts();
}

document.getElementById("btnOpenUsbWizard")?.addEventListener("click", () => openUsbSetupWizard());
document.getElementById("btnOpenUsbWizardSettings")?.addEventListener("click", () => openUsbSetupWizard());
document.getElementById("btnOpenUsbFlasher")?.addEventListener("click", () => openUsbSetupWizard("flash"));

function renderUsbDetectedNode(info, logText) {
  usbDetectedInfo = info || null;
  const box = document.getElementById("usbDetectedBox");
  const logEl = document.getElementById("usbLogOut");
  if (logText) {
    logEl.textContent = logText;
    logEl.classList.remove("hidden");
  }
  if (!info) {
    box.classList.add("hidden");
    return;
  }
  const hw = info.hw_sec || {};
  box.innerHTML = [
    ["Detected Node", `${info.name || "?"} (${info.fw || "?"})`],
    ["MAC ID", info.id || "?"],
    ["Wi-Fi", info.wifi_connected ? `${info.ip} (${info.ssid})` : info.ssid ? `Saved: ${info.ssid}` : "Not set"],
    ["Security", info.sec_paired ? `${(info.sec_mode || "open").toUpperCase()} (fp ${info.key_fp || ""})` : "OPEN (Unpaired)"],
    ["Hardware", hw.chip_model ? `${hw.chip_model} r${hw.chip_rev || "?"} AES+SHA` : "ESP32"],
  ]
    .map(
      ([k, v]) =>
        `<div class="sec-kv"><span class="sec-kv-lbl">${esc(k)}</span><span class="sec-kv-val">${esc(v)}</span></div>`
    )
    .join("");
  box.classList.remove("hidden");
  if (info.name && !document.getElementById("usbNodeName").value) {
    document.getElementById("usbNodeName").placeholder = info.name;
  }
}

async function scanPiUsbPorts() {
  const sel = document.getElementById("usbPiPortSelect");
  if (!sel) return;
  try {
    const res = await api("/api/usb/ports");
    const ports = res.ports || [];
    if (!ports.length) {
      sel.innerHTML = `<option value="">No USB serial devices detected on Raspberry Pi</option>`;
    } else {
      sel.innerHTML = ports
        .map((p) => `<option value="${esc(p.port)}">${esc(p.port)} — ${esc(p.description || "USB Serial")}</option>`)
        .join("");
    }
  } catch (e) {
    sel.innerHTML = `<option value="">Scan failed: ${esc(e.message)}</option>`;
  }
}

document.getElementById("btnUsbScanPi")?.addEventListener("click", (ev) =>
  withButtonSpinner(ev.currentTarget, "Scanning…", () => scanPiUsbPorts())
);

document.getElementById("btnUsbProbePi")?.addEventListener("click", async (ev) => {
  const port = document.getElementById("usbPiPortSelect").value;
  if (!port) return toast("Plug an ESP32 into a Pi USB port and click Scan Pi USB");
  await withButtonSpinner(ev.currentTarget, "Reading…", async () => {
    try {
      const res = await api("/api/usb/probe", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ port }),
      });
      renderUsbDetectedNode(res.info, res.log);
      toast(res.info ? `Detected ${res.info.name} (${res.info.id})` : "Serial responded (legacy firmware)");
    } catch (e) {
      toast(e.message, 4500);
    }
  });
});

// ---- Browser Web Serial Transport ----
async function wsSendLine(line) {
  if (!wsPort || !wsPort.writable) throw new Error("USB serial port not connected");
  const enc = new TextEncoder();
  const writer = wsPort.writable.getWriter();
  try {
    await writer.write(enc.encode(line + "\n"));
  } finally {
    writer.releaseLock();
  }
}

async function wsWaitOutput(ms, marker = null) {
  let startLen = wsReadBuffer.length;
  const deadline = Date.now() + ms;
  while (Date.now() < deadline) {
    await new Promise((r) => setTimeout(r, 60));
    if (wsReadBuffer.length < startLen) startLen = 0;
    const slice = wsReadBuffer.slice(startLen);
    if (marker) {
      const idx = slice.indexOf(marker);
      if (idx >= 0 && slice.indexOf("\n", idx) >= 0) return slice;
    }
  }
  return wsReadBuffer.slice(startLen);
}

function parseTetraInfoFromText(txt) {
  const lines = String(txt || "").split(/\r?\n/).reverse();
  for (const line of lines) {
    const idx = line.indexOf("TETRA_INFO ");
    if (idx >= 0) {
      try {
        return JSON.parse(line.slice(idx + 11).trim());
      } catch (_) {}
    }
  }
  return null;
}

async function wsStartReadLoop() {
  if (!wsPort || !wsPort.readable) return;
  wsReading = true;
  const dec = new TextDecoder();
  while (wsReading && wsPort && wsPort.readable) {
    wsReader = wsPort.readable.getReader();
    try {
      while (true) {
        const { value, done } = await wsReader.read();
        if (done) break;
        if (value) {
          wsReadBuffer += dec.decode(value, { stream: true });
          if (wsReadBuffer.length > 16000) wsReadBuffer = wsReadBuffer.slice(-8000);
        }
      }
    } catch (_) {
      break;
    } finally {
      try { wsReader.releaseLock(); } catch (_) {}
      wsReader = null;
    }
  }
}

async function wsPulseHardReset() {
  if (!wsPort || typeof wsPort.setSignals !== "function") return false;
  try {
    // Keep DTR=false so IO0 stays HIGH (normal flash boot, not download mode).
    await wsPort.setSignals({ dataTerminalReady: false, requestToSend: false });
    await new Promise((r) => setTimeout(r, 20));
    await wsPort.setSignals({ dataTerminalReady: false, requestToSend: true });
    await new Promise((r) => setTimeout(r, 120));
    await wsPort.setSignals({ dataTerminalReady: false, requestToSend: false });
    return true;
  } catch (_) {
    return false;
  }
}

async function wsProbeNode({ showEmptyLog = false } = {}) {
  // Leading newline flushes any partial line or baud-switch noise in g_serialLine.
  await wsSendLine("\ninfojson");
  const out = await wsWaitOutput(1500, "TETRA_INFO ");
  const info = parseTetraInfoFromText(out) || parseTetraInfoFromText(wsReadBuffer);
  const displayLog = (out || "").trim() || (wsReadBuffer || "").trim();
  if (displayLog || showEmptyLog) {
    renderUsbDetectedNode(
      info,
      displayLog || "(no serial output received — ESP32 may still be in flasher/bootloader mode; click Reset Board or unplug/replug USB)"
    );
  } else {
    renderUsbDetectedNode(info, "");
  }
  return info;
}

async function wsResetAndProbe() {
  if (!wsPort) return null;
  const st = document.getElementById("usbWebSerialState");
  const baseLabel = wsPortIsWebUsb ? "Connected via WebUSB @ 115200 baud" : "Connected @ 115200 baud";
  if (st) st.textContent = "Resetting ESP32 into firmware…";
  wsReadBuffer = "";
  const ok = await wsPulseHardReset();
  if (!ok) {
    if (st) st.textContent = baseLabel;
    toast("Port does not support RTS reset — unplug/replug the USB cable or press EN/RST");
    return null;
  }
  await new Promise((r) => setTimeout(r, 1800));
  let info = null;
  for (let i = 0; i < 3; i++) {
    info = await wsProbeNode({ showEmptyLog: i === 2 });
    if (info) break;
    if (i < 2) await new Promise((r) => setTimeout(r, 900));
  }
  if (st) st.textContent = info ? baseLabel : `${baseLabel} (no response — try unplug/replug USB)`;
  toast(info ? `Connected to ${info.name} (${info.id})` : "Still no TetraNode response — press EN/RST or unplug/replug USB");
  return info;
}

async function releaseWebSerialPort() {
  const prevPort = wsPort;
  const prevIsWebUsb = wsPortIsWebUsb;
  wsReading = false;
  try { if (wsReader) await wsReader.cancel(); } catch (_) {}
  await new Promise((r) => setTimeout(r, 80));
  try { if (wsPort) await wsPort.close(); } catch (_) {}
  wsPort = null;
  wsPortIsWebUsb = false;
  wsReadBuffer = "";
  usbDetectedInfo = null;
  document.getElementById("btnWebSerialConnect")?.classList.remove("hidden");
  document.getElementById("btnWebSerialDisconnect")?.classList.add("hidden");
  document.getElementById("btnWebSerialProbe")?.classList.add("hidden");
  document.getElementById("btnWebSerialReset")?.classList.add("hidden");
  const st = document.getElementById("usbWebSerialState");
  if (st) st.textContent = "Not connected";
  return prevPort ? { port: prevPort, isWebUsb: prevIsWebUsb } : null;
}

async function connectWebSerialWithPort(
  port,
  { isWebUsb = false, bootDelayMs = 300, probeRetries = 2, resetIfSilent = false } = {}
) {
  await releaseWebSerialPort();
  const st = document.getElementById("usbWebSerialState");
  const baseLabel = isWebUsb ? "Connected via WebUSB @ 115200 baud" : "Connected @ 115200 baud";
  if (bootDelayMs > 500 && st) st.textContent = "Waiting for ESP32 to boot…";
  if (bootDelayMs > 0) await new Promise((r) => setTimeout(r, bootDelayMs));
  wsPort = port;
  wsPortIsWebUsb = !!isWebUsb;
  try {
    await wsPort.open({ baudRate: 115200 });
    try {
      await wsPort.setSignals({ dataTerminalReady: false, requestToSend: false });
    } catch (_) {}
    wsReadBuffer = "";
    wsStartReadLoop();
    await new Promise((r) => setTimeout(r, 250));
    document.getElementById("btnWebSerialConnect")?.classList.add("hidden");
    document.getElementById("btnWebSerialDisconnect")?.classList.remove("hidden");
    document.getElementById("btnWebSerialProbe")?.classList.remove("hidden");
    document.getElementById("btnWebSerialReset")?.classList.remove("hidden");
    if (st) st.textContent = baseLabel;
    let info = null;
    let didReset = false;
    const attempts = Math.max(1, probeRetries);
    for (let i = 0; i < attempts; i++) {
      info = await wsProbeNode({ showEmptyLog: i + 1 === attempts });
      if (info) break;
      const inDownloadMode = /waiting for download|DOWNLOAD_BOOT/i.test(wsReadBuffer);
      const shouldReset = !didReset && (inDownloadMode || (resetIfSilent && i === 1 && wsReadBuffer.trim() === ""));
      if (shouldReset) {
        didReset = true;
        if (st) st.textContent = "Resetting ESP32 out of bootloader…";
        wsReadBuffer = "";
        if (await wsPulseHardReset()) {
          await new Promise((r) => setTimeout(r, 1800));
          if (st) st.textContent = baseLabel;
          continue;
        }
        if (st) st.textContent = baseLabel;
      }
      if (i + 1 < attempts) await new Promise((r) => setTimeout(r, 900));
    }
    if (st && !info) st.textContent = `${baseLabel} (no response — click Reset Board)`;
    toast(
      info
        ? `Connected to ${info.name} (${info.id})`
        : "Connected, but no TetraNode response — click Reset Board or unplug/replug USB"
    );
    return info;
  } catch (e) {
    await releaseWebSerialPort();
    throw e;
  }
}

document.getElementById("btnWebSerialConnect")?.addEventListener("click", (ev) =>
  withButtonSpinner(ev.currentTarget, "Connecting…", async () => {
    try {
      const port = await navigator.serial.requestPort();
      await connectWebSerialWithPort(port, { isWebUsb: false, bootDelayMs: 300, probeRetries: 2, resetIfSilent: false });
    } catch (e) {
      toast("Web Serial connect failed: " + e.message, 4500);
    }
  })
);

document.getElementById("btnWebSerialDisconnect")?.addEventListener("click", async () => {
  await releaseWebSerialPort();
});

document.getElementById("btnWebSerialProbe")?.addEventListener("click", (ev) =>
  withButtonSpinner(ev.currentTarget, "Reading…", async () => {
    try {
      const info = await wsProbeNode({ showEmptyLog: true });
      toast(info ? `Read ${info.name}` : "No TETRA_INFO response — click Reset Board or check serial log below");
    } catch (e) {
      toast(e.message, 4500);
    }
  })
);

document.getElementById("btnWebSerialReset")?.addEventListener("click", (ev) =>
  withButtonSpinner(ev.currentTarget, "Resetting…", async () => {
    try {
      await wsResetAndProbe();
    } catch (e) {
      toast("Reset failed: " + e.message, 4500);
    }
  })
);

async function runUsbAction({ resetSecurity = false, identifyOnly = false } = {}) {
  const triggerBtn = identifyOnly
    ? document.getElementById("btnUsbIdentify")
    : resetSecurity
    ? document.getElementById("btnUsbResetSec")
    : document.getElementById("btnUsbProvision");
  const busyText = identifyOnly ? "Blinking…" : resetSecurity ? "Resetting…" : "Provisioning…";
  const node_name = document.getElementById("usbNodeName").value.trim();
  const pi_host = document.getElementById("usbPiHost").value.trim();
  const wifi_ssid = document.getElementById("usbWifiSsid").value.trim();
  const wifi_pass = document.getElementById("usbWifiPass").value;
  const apply_fleet_security = document.getElementById("usbApplySec").checked;
  const sec_mode = document.getElementById("usbSecMode").value;

  if (usbActiveTab === "pi") {
    const port = document.getElementById("usbPiPortSelect").value;
    if (!port) return toast("Select a Pi USB serial port first");
    await withButtonSpinner(triggerBtn, busyText, async (setLabel) => {
      try {
        const res = await api("/api/usb/provision", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            port,
            node_name: identifyOnly || resetSecurity ? "" : node_name,
            wifi_ssid: identifyOnly || resetSecurity ? "" : wifi_ssid,
            wifi_pass: identifyOnly || resetSecurity ? "" : wifi_pass,
            pi_host: identifyOnly || resetSecurity ? "" : pi_host,
            apply_fleet_security: !identifyOnly && !resetSecurity && apply_fleet_security,
            sec_mode,
            reset_security: resetSecurity,
            identify: identifyOnly,
          }),
        });
        renderUsbDetectedNode(res.info, res.log);
        document.getElementById("usbWifiPass").value = "";
        await loadControllers();
        if (identifyOnly) {
          toast("Identify triggered!");
        } else if (resetSecurity) {
          toast("Node security reset to OPEN");
        } else if (res.info?.id && (wifi_ssid || res.info?.wifi_connected)) {
          setLabel("Waiting for node…");
          const wr = await waitForNodeOnline(res.info.id, { waitForReboot: false, timeoutMs: 25000 });
          const label = node_name || res.info.name || "USB node";
          toast(wr.ok ? `${label} provisioned & online!` : `${label} provisioned — waiting for Wi-Fi connection`, 4500);
        } else {
          toast("USB node provisioned!", 3600);
        }
      } catch (e) {
        toast("USB provisioning failed: " + e.message, 4800);
      }
    });
    return;
  }

  if (usbActiveTab === "webserial") {
    if (!wsPort) return toast("Click Connect USB ESP32 first");
    const cleanQ = (s) => `"${String(s || "").replace(/["\r\n]/g, "")}"`;
    const logs = [];
    await withButtonSpinner(triggerBtn, busyText, async (setLabel) => {
      try {
        if (identifyOnly) {
          await wsSendLine("identify");
          logs.push((await wsWaitOutput(350)).trim());
          renderUsbDetectedNode(usbDetectedInfo, logs.join("\n"));
          toast("Identify blink sent!");
          return;
        }
        if (resetSecurity) {
          await wsSendLine("security reset");
          logs.push((await wsWaitOutput(500)).trim());
          const info = await wsProbeNode();
          renderUsbDetectedNode(info, logs.join("\n"));
          toast("Node security reset to OPEN over USB");
          return;
        }
        let info = usbDetectedInfo || (await wsProbeNode({ showEmptyLog: true }));
        if (apply_fleet_security) {
          if (!securityState?.fleet_configured) {
            toast("Set a Fleet Security Password in Settings first");
            return;
          }
          if (!info || !info.id) {
            const hasAnyText = wsReadBuffer.trim().length > 0 && !/waiting for download|DOWNLOAD_BOOT/i.test(wsReadBuffer);
            throw new Error(
              hasAnyText
                ? "Could not read node MAC (ensure node runs v1.5.0+; see serial log below)"
                : "Could not read node MAC — ESP32 did not respond (it may still be in flasher/bootloader mode). Click Reset Board or unplug/replug USB, then retry."
            );
          }
        }
        if (node_name) {
          await wsSendLine(`name ${cleanQ(node_name)}`);
          logs.push((await wsWaitOutput(350)).trim());
        }
        if (pi_host) {
          await wsSendLine(`pi ${cleanQ(pi_host)}`);
          logs.push((await wsWaitOutput(350)).trim());
        }
        if (apply_fleet_security) {
          const derived = await api("/api/security/derive-node-key", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ mac: info.id }),
          });
          await wsSendLine(`key ${derived.node_key} ${sec_mode}`);
          logs.push((await wsWaitOutput(600)).trim());
        }
        if (wifi_ssid) {
          setLabel("Connecting Wi-Fi…");
          await wsSendLine(`wifi ${cleanQ(wifi_ssid)} ${cleanQ(wifi_pass)}`);
          logs.push((await wsWaitOutput(6500, "[WIFI] Connected!")).trim());
        }
        document.getElementById("usbWifiPass").value = "";
        info = await wsProbeNode();
        renderUsbDetectedNode(info, logs.filter(Boolean).join("\n"));
        await loadControllers();
        if (info?.id && (wifi_ssid || info?.wifi_connected)) {
          setLabel("Waiting for node…");
          const wr = await waitForNodeOnline(info.id, { waitForReboot: false, timeoutMs: 25000 });
          const label = node_name || info.name || "Node";
          toast(wr.ok ? `${label} provisioned & online!` : `${label} provisioned — waiting for Wi-Fi connection`, 4500);
        } else {
          toast("Provisioned over Browser Web Serial!", 3600);
        }
      } catch (e) {
        toast("Web Serial provisioning failed: " + e.message, 4800);
      }
    });
  }
}

document.getElementById("usbProvisionForm")?.addEventListener("submit", async (e) => {
  e.preventDefault();
  await runUsbAction({});
});
document.getElementById("btnUsbIdentify")?.addEventListener("click", () => runUsbAction({ identifyOnly: true }));
document.getElementById("btnUsbResetSec")?.addEventListener("click", () => {
  if (confirm("Reset security key on the USB-connected ESP32 back to OPEN?")) {
    runUsbAction({ resetSecurity: true });
  }
});

// ---------------- Custom Domain & Trusted HTTPS (Let's Encrypt DNS-01) ----------------
let domainState = null;

function syncDomainProviderUi() {
  const prov = document.getElementById("domProviderSelect")?.value || "manual";
  const isManual = prov === "manual";
  const isUpload = prov === "upload";
  const isAuto = !isManual && !isUpload;
  const usesToken = ["cloudflare", "duckdns", "digitalocean", "webhook"].includes(prov);
  const usesKeySecret = ["porkbun", "namecheap"].includes(prov);
  const supportsARecord = ["cloudflare", "porkbun", "duckdns"].includes(prov);

  document.getElementById("domProvTokenRow")?.classList.toggle("hidden", !usesToken);
  document.getElementById("domWebhookUrlWrap")?.classList.toggle("hidden", prov !== "webhook");
  document.getElementById("domProvKeySecretRow")?.classList.toggle("hidden", !usesKeySecret);
  document.getElementById("domApiUserWrap")?.classList.toggle("hidden", prov !== "namecheap");
  document.getElementById("domApiSecretWrap")?.classList.toggle("hidden", prov !== "porkbun");
  document.getElementById("domUploadRow")?.classList.toggle("hidden", !isUpload);
  document.getElementById("domAutoRenewWrap")?.classList.toggle("hidden", !isAuto);

  const tokLbl = document.getElementById("domApiTokenLabel");
  if (tokLbl) {
    const saved = domainState?.config?.has_api_token ? "(saved)" : "";
    const txt =
      prov === "cloudflare"
        ? "Cloudflare API Token (Zone:DNS:Edit)"
        : prov === "duckdns"
        ? "DuckDNS Token"
        : prov === "digitalocean"
        ? "DigitalOcean API Token"
        : "Webhook Bearer Token (optional)";
    tokLbl.innerHTML = `${txt} <small id="domTokenStatus" class="muted">${saved}</small>`;
  }

  const hasPending = !!(domainState?.tls?.pending_manual?.challenges?.length);
  document.getElementById("btnSetDomainARecord")?.classList.toggle("hidden", !supportsARecord);
  document.getElementById("btnDomStartManual")?.classList.toggle("hidden", !isManual);
  document.getElementById("btnDomCompleteManual")?.classList.toggle("hidden", !(isManual && hasPending));
  document.getElementById("btnDomIssueAuto")?.classList.toggle("hidden", !isAuto);

  const hasSec = !!(
    domainState?.config?.has_api_token ||
    domainState?.config?.has_api_key ||
    domainState?.config?.has_api_secret
  );
  document.getElementById("btnDomClearSecrets")?.classList.toggle("hidden", !hasSec);
}

function renderDomainStatus() {
  if (!domainState) return;
  const c = domainState.config || {};
  const tls = domainState.tls || {};
  const cert = tls.cert || null;
  const hint = domainState.dns_hint || {};
  const httpsPort = domainState.https_port || 8443;

  const badge = document.getElementById("domStatusBadge");
  if (badge) {
    if (c.enabled && tls.active_sni && cert && !cert.is_expired) {
      badge.className = cert.is_staging ? "badge badge-warn" : "badge badge-ok";
      badge.textContent = cert.is_staging
        ? `STAGING CERT · ${Math.round(cert.days_remaining)}d`
        : `TRUSTED HTTPS · ${Math.round(cert.days_remaining)}d`;
    } else if (tls.pending_manual?.challenges?.length) {
      badge.className = "badge badge-warn";
      badge.textContent = "AWAITING DNS TXT";
    } else if (c.domain) {
      badge.className = "badge badge-warn";
      badge.textContent = c.enabled ? "CERT NEEDED" : "SAVED (OFF)";
    } else {
      badge.className = "badge";
      badge.textContent = "NOT CONFIGURED";
    }
  }

  const setIfIdle = (id, val) => {
    const el = document.getElementById(id);
    if (el && !el.matches(":focus")) el.value = val ?? "";
  };
  setIfIdle("domNameInput", c.domain || "");
  setIfIdle("domEmailInput", c.email || "");
  setIfIdle("domProviderSelect", c.provider || "manual");
  setIfIdle("domApiUserInput", c.api_user || "");
  setIfIdle("domWebhookUrlInput", c.webhook_url || "");

  const setCb = (id, val) => {
    const el = document.getElementById(id);
    if (el && !el.matches(":focus")) el.checked = !!val;
  };
  setCb("domEnabledCb", c.enabled);
  setCb("domWildcardCb", c.wildcard);
  setCb("domAutoRenewCb", c.auto_renew !== false);
  setCb("domRedirectHttpCb", c.redirect_http_to_domain);
  setCb("domStagingCb", c.staging);

  const keySt = document.getElementById("domKeyStatus");
  if (keySt) keySt.textContent = c.has_api_key ? "(saved)" : "";
  const secSt = document.getElementById("domSecretStatus");
  if (secSt) secSt.textContent = c.has_api_secret ? "(saved)" : "";

  // Active cert banner
  const banner = document.getElementById("domActiveCertBanner");
  if (banner) {
    banner.classList.toggle("hidden", !cert);
    if (cert) {
      const titleEl = document.getElementById("domCertTitle");
      const metaEl = document.getElementById("domCertMeta");
      const openEl = document.getElementById("domOpenLink");
      const sans = (cert.sans || []).join(", ");
      const sniBadge = tls.active_sni && c.enabled
        ? `<span class="badge badge-ok" style="margin-left:6px;">SNI HOT-RELOAD ACTIVE</span>`
        : `<span class="badge badge-warn" style="margin-left:6px;">INACTIVE</span>`;
      if (titleEl) titleEl.innerHTML = `${esc(sans || cert.subject_cn || c.domain)} ${sniBadge}`;
      if (metaEl) {
        metaEl.textContent = `Issuer: ${cert.issuer || "Unknown"} · Expires in ${cert.days_remaining} days (${(cert.not_after || "").slice(0, 10)}) · SHA-256: ${(cert.sha256 || "").slice(0, 16)}…`;
      }
      if (openEl) {
        openEl.href = domainState.access_url || "#";
        openEl.classList.toggle("hidden", !domainState.access_url);
      }
    }
  }

  // Guided Manual DNS-01 pending box
  const pendBox = document.getElementById("domManualPendingBox");
  const pend = tls.pending_manual;
  if (pendBox) {
    if (pend && (pend.challenges || []).length) {
      pendBox.classList.remove("hidden");
      const rows = pend.challenges
        .map((ch) => {
          const validTag = ch.already_valid ? `<span class="badge badge-ok">VALID</span>` : `<span class="badge badge-warn">ADD TXT</span>`;
          return `
            <div style="margin-top:8px; padding:8px 10px; background:rgba(0,0,0,0.22); border:1px solid var(--border); border-radius:8px;">
              <div style="display:flex; justify-content:space-between; align-items:center; gap:8px; flex-wrap:wrap;">
                <strong>${esc(ch.domain)}</strong> ${validTag}
              </div>
              <div class="muted" style="margin-top:4px; font-size:0.78rem;">
                Type: <code>TXT</code> &nbsp;·&nbsp; Host / Name: <code>${esc(ch.relative_host)}</code> <span style="opacity:0.7;">(FQDN: <code>${esc(ch.fqdn)}</code>)</span>
              </div>
              <div style="display:flex; align-items:center; gap:8px; margin-top:5px;">
                <code class="mono-code" style="font-size:0.76rem; word-break:break-all; flex:1;">${esc(ch.txt_value)}</code>
                <button type="button" class="btn btn-sm" onclick="copyTextVal('${esc(ch.txt_value)}', 'TXT value copied!')">Copy Value</button>
              </div>
            </div>`;
        })
        .join("");
      pendBox.innerHTML = `
        <strong>Pending Manual Let&rsquo;s Encrypt DNS-01 Challenge</strong>
        <div class="muted" style="margin-top:3px;">Add the TXT record(s) below in your DNS registrar (TTL 1 min / Auto), click <strong>Check DNS</strong> until propagated, then click <strong>Step 2: Verify TXT &amp; Issue Cert</strong>.</div>
        ${rows}`;
    } else {
      pendBox.classList.add("hidden");
    }
  }

  // Quick setup & Port 443 guide
  const guideEl = document.getElementById("domQuickGuide");
  if (guideEl) {
    const dom = c.domain || "lights.example.com";
    const hostLabel = hint.host || "lights";
    const apexLabel = hint.apex || "example.com";
    const lanIp = hint.lan_ip || "192.168.0.x";
    const portNote =
      httpsPort === 443
        ? `<strong>Port 443 Active:</strong> Guests can visit <a href="https://${esc(dom)}/" target="_blank" rel="noopener"><code>https://${esc(dom)}/</code></a> with no port number!`
        : `<strong>Optional Clean No-Port URL (Port 443):</strong> Currently on port <code>:${httpsPort}</code>. Run once on the Pi to switch to clean <code>https://${esc(dom)}/</code>: <code>bash ~/TetraLED/tetramanager/setup_port443.sh</code>`;
    const errNote = tls.last_error
      ? `<div style="margin-top:6px; color:var(--danger);"><strong>Last ACME Error:</strong> ${esc(tls.last_error)}</div>`
      : "";
    guideEl.innerHTML = `
      <strong>DNS A Record Setup (Required Once):</strong> In <strong>${esc(apexLabel)}</strong> DNS, add an <code>A</code> record: Host <code>${esc(hostLabel)}</code> &rarr; Value <code>${esc(lanIp)}</code> (your Pi&rsquo;s LAN IP).
      <div style="margin-top:5px;">${portNote}</div>
      ${errNote}`;
  }

  syncDomainProviderUi();
}

window.copyTextVal = async function (txt, msg) {
  try {
    await navigator.clipboard.writeText(txt);
    toast(msg || "Copied!");
  } catch {
    toast("Select and copy manually");
  }
};

async function loadDomainStatus() {
  try {
    domainState = await api("/api/domain/status");
    renderDomainStatus();
  } catch {
    // Ignore when not logged in as admin
  }
}

document.getElementById("domProviderSelect")?.addEventListener("change", syncDomainProviderUi);

async function saveDomainSettings(silent = false) {
  const payload = {
    enabled: !!document.getElementById("domEnabledCb")?.checked,
    domain: (document.getElementById("domNameInput")?.value || "").trim(),
    email: (document.getElementById("domEmailInput")?.value || "").trim(),
    provider: document.getElementById("domProviderSelect")?.value || "manual",
    wildcard: !!document.getElementById("domWildcardCb")?.checked,
    auto_renew: !!document.getElementById("domAutoRenewCb")?.checked,
    redirect_http_to_domain: !!document.getElementById("domRedirectHttpCb")?.checked,
    staging: !!document.getElementById("domStagingCb")?.checked,
    api_user: (document.getElementById("domApiUserInput")?.value || "").trim(),
    webhook_url: (document.getElementById("domWebhookUrlInput")?.value || "").trim(),
  };
  const tok = (document.getElementById("domApiTokenInput")?.value || "").trim();
  const key = (document.getElementById("domApiKeyInput")?.value || "").trim();
  const sec = (document.getElementById("domApiSecretInput")?.value || "").trim();
  if (tok) payload.api_token = tok;
  if (key) payload.api_key = key;
  if (sec) payload.api_secret = sec;

  domainState = await api("/api/domain/config", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  ["domApiTokenInput", "domApiKeyInput", "domApiSecretInput"].forEach((id) => {
    const el = document.getElementById(id);
    if (el) el.value = "";
  });
  renderDomainStatus();
  if (!silent) toast("Custom domain settings saved");
}

document.getElementById("btnSaveDomain")?.addEventListener("click", (ev) =>
  withButtonSpinner(ev.currentTarget, "Saving…", async () => {
    try {
      await saveDomainSettings(false);
    } catch (e) {
      toast("Save domain failed: " + e.message, 4500);
    }
  })
);

document.getElementById("btnCheckDomainDns")?.addEventListener("click", (ev) =>
  withButtonSpinner(ev.currentTarget, "Checking DNS…", async () => {
    const box = document.getElementById("domDnsResultBox");
    const txt = document.getElementById("domDnsResultText");
    const dom = (document.getElementById("domNameInput")?.value || "").trim();
    try {
      const res = await api("/api/domain/check-dns", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ domain: dom || undefined }),
      });
      if (box && txt) {
        box.classList.remove("hidden");
        const pubA = (res.public_a || []).join(", ") || "none yet";
        const locA = (res.local_a || []).join(", ") || "none";
        const aBadge = res.a_matches_lan
          ? `<span class="badge badge-ok">A RECORD OK (${esc(res.lan_ip)})</span>`
          : `<span class="badge badge-warn">A RECORD NOT POINTING TO ${esc(res.lan_ip)}</span>`;
        let html = `<div>${aBadge} &nbsp; Public DoH: <code>${esc(pubA)}</code> · Local Pi DNS: <code>${esc(locA)}</code></div>`;
        if (res.rebinding_suspected) {
          html += `<div style="margin-top:4px; color:var(--warn);"><strong>Router DNS Rebinding Protection Detected:</strong> Public DNS sees <code>${esc(pubA)}</code>, but your router blocked local resolution of a private IP. Whitelist your domain in your router's DNS rebinding settings or add a local DNS entry.</div>`;
        }
        if (res.txt_fqdn) {
          const tBadge = res.txt_matched
            ? `<span class="badge badge-ok">ACME TXT PROPAGATED!</span>`
            : `<span class="badge badge-warn">ACME TXT NOT SEEN YET</span>`;
          const tVals = (res.txt_records || []).join(", ") || "none";
          html += `<div style="margin-top:4px;">${tBadge} &nbsp; <code>${esc(res.txt_fqdn)}</code> &rarr; <code>${esc(tVals)}</code></div>`;
        }
        txt.innerHTML = html;
      }
      toast(res.a_matches_lan ? "DNS check complete — A record matches Pi" : "DNS check complete", 3200);
    } catch (e) {
      toast("DNS check failed: " + e.message, 4500);
    }
  })
);

document.getElementById("btnSetDomainARecord")?.addEventListener("click", (ev) =>
  withButtonSpinner(ev.currentTarget, "Updating DNS…", async () => {
    try {
      await saveDomainSettings(true);
      const res = await api("/api/domain/set-a-record", { method: "POST" });
      toast(`Set ${res.domain} → ${res.ip} in ${res.zone}!`, 4000);
    } catch (e) {
      toast("Set A record failed: " + e.message, 4500);
    }
  })
);

document.getElementById("btnDomStartManual")?.addEventListener("click", (ev) =>
  withButtonSpinner(ev.currentTarget, "Starting ACME…", async () => {
    try {
      await saveDomainSettings(true);
      domainState = await api("/api/domain/acme/start-manual", { method: "POST" });
      renderDomainStatus();
      toast("Challenge ready! Add the TXT record shown below, then click Step 2.", 4800);
    } catch (e) {
      toast("ACME start failed: " + e.message, 4500);
    }
  })
);

document.getElementById("btnDomCompleteManual")?.addEventListener("click", (ev) =>
  withButtonSpinner(ev.currentTarget, "Verifying & issuing…", async () => {
    try {
      domainState = await api("/api/domain/acme/complete-manual", { method: "POST" });
      renderDomainStatus();
      await loadSecurityStatus();
      toast("Trusted Let's Encrypt certificate issued & hot-reloaded!", 4800);
    } catch (e) {
      toast("Certificate validation failed: " + e.message, 4800);
      await loadDomainStatus();
    }
  })
);

document.getElementById("btnDomIssueAuto")?.addEventListener("click", (ev) =>
  withButtonSpinner(ev.currentTarget, "Issuing cert…", async () => {
    try {
      await saveDomainSettings(true);
      domainState = await api("/api/domain/acme/issue", { method: "POST" });
      renderDomainStatus();
      await loadSecurityStatus();
      toast("Trusted Let's Encrypt certificate issued & hot-reloaded!", 4800);
    } catch (e) {
      toast("Automated ACME issuance failed: " + e.message, 4800);
      await loadDomainStatus();
    }
  })
);

document.getElementById("btnDomUploadCert")?.addEventListener("click", async (ev) => {
  const cert_pem = (document.getElementById("domCertPemInput")?.value || "").trim();
  const key_pem = (document.getElementById("domKeyPemInput")?.value || "").trim();
  if (!cert_pem || !key_pem) return toast("Paste both Certificate PEM and Private Key PEM");
  await withButtonSpinner(ev.currentTarget, "Uploading…", async () => {
    try {
      await saveDomainSettings(true);
      domainState = await api("/api/domain/cert/upload", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ cert_pem, key_pem }),
      });
      document.getElementById("domCertPemInput").value = "";
      document.getElementById("domKeyPemInput").value = "";
      renderDomainStatus();
      await loadSecurityStatus();
      toast("Custom certificate installed & hot-reloaded!", 4500);
    } catch (e) {
      toast("Cert upload failed: " + e.message, 4500);
    }
  });
});

document.getElementById("btnDomRemoveCert")?.addEventListener("click", (ev) =>
  withButtonSpinner(ev.currentTarget, "Removing…", async () => {
    try {
      domainState = await api("/api/domain/cert", { method: "DELETE" });
      renderDomainStatus();
      await loadSecurityStatus();
      toast("Custom certificate removed (reverted to local CA)", 3800);
    } catch (e) {
      toast("Remove cert failed: " + e.message, 4500);
    }
  })
);

document.getElementById("btnDomClearSecrets")?.addEventListener("click", (ev) =>
  withButtonSpinner(ev.currentTarget, "Clearing…", async () => {
    try {
      domainState = await api("/api/domain/config", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ clear_secrets: true }),
      });
      renderDomainStatus();
      toast("Cleared stored DNS API secrets");
    } catch (e) {
      toast("Clear secrets failed: " + e.message);
    }
  })
);

// ---------------- WebSocket Real-Time State Sync Wiring ----------------
let _wsSyncTimer = null;
const _wsPendingScopes = new Set();
function initWebSocketBridge() {
  if (!window.TetraWS) return;
  const pill = document.getElementById("wsStatusPill");
  const txt = document.getElementById("wsStatusText");
  let wsWasDisconnected = false;
  window.TetraWS.on("connection", ({ connected, rttMs }) => {
    if (pill) pill.classList.toggle("live", !!connected);
    if (txt) txt.textContent = connected ? (rttMs ? `WS · ${rttMs}ms` : "WS LIVE") : "HTTP";
    if (!connected) {
      wsWasDisconnected = true;
    } else if (wsWasDisconnected && !authRequiredLocked) {
      wsWasDisconnected = false;
      loadConfig().catch(() => {});
      loadControllers().catch(() => {});
      window.TetraPlugins?.syncWithServer().catch(() => {});
      window.loadCustomEffectsCatalog?.().catch(() => {});
      if (authRole !== "guest") loadAutoGroupsStatus().catch(() => {});
      _invalidateShowPalettes();
    }
  });
  window.TetraWS.on("status", (st) => {
    if (!authRequiredLocked) {
      applyStatusPayload(st);
    }
  });
  window.TetraWS.on("state_changed", ({ scope } = {}) => {
    if (authRequiredLocked) return;
    _wsPendingScopes.add(scope || "all");
    clearTimeout(_wsSyncTimer);
    const delayMs = Math.max(90, Math.ceil(_masterAnimUntil - performance.now()) + 15);
    _wsSyncTimer = setTimeout(() => {
      const scopes = new Set(_wsPendingScopes);
      _wsPendingScopes.clear();
      const all = scopes.has("all");
      if (all || scopes.has("config")) loadConfig();
      if (all || scopes.has("controllers")) loadControllers();
      if (all || scopes.has("config") || scopes.has("controllers")) _invalidateShowPalettes();
      window.TetraPlugins?.handleWsScopes(scopes);
      if (authRole !== "guest") loadAutoGroupsStatus();
      if (all || scopes.has("custom_effects")) window.loadCustomEffectsCatalog?.();
    }, delayMs);
  });
  window.TetraWS.on("plugins_changed", () => {
    if (authRequiredLocked) return;
    window.TetraPlugins?.syncWithServer();
  });
  window.TetraWS.on("auth_revoked", () => {
    authRequiredLocked = true;
    window.location.replace("/");
  });
}

// ---------------- Boot ----------------
function applyAuthRoleUi(role, uiAuthEnabled) {
  authRole = role || "admin";
  const isGuest = authRole === "guest";
  document.body.classList.toggle("guest-mode", isGuest);
  document.getElementById("guestModeBadge")?.classList.toggle("hidden", !isGuest);
  const logoutBtn = document.getElementById("btnLogout");
  if (logoutBtn) {
    logoutBtn.classList.toggle("hidden", !uiAuthEnabled && !isGuest);
    logoutBtn.textContent = isGuest ? "Admin Sign In" : "Lock UI";
    logoutBtn.title = isGuest ? "Exit Guest Mode and sign in as Admin" : "Lock & sign out of TetraManager";
  }
}

// =========================================================================
// Audio Output Routing, Bluetooth A2DP Speakers & Live Sync Calibration
// =========================================================================
let audioOutState = null;
let _audioProfileTimer = null;
let _btScanPollTimer = null;

function _activeAudioSinkKey() {
  return (
    document.getElementById("audioSinkSelect")?.value ||
    audioOutState?.active_sink?.sink_key ||
    audioOutState?.active_profile?.sink_key ||
    ""
  );
}

async function loadAudioOutputStatus(opts = {}) {
  if (authRole === "guest") return;
  const includeUnnamed = !!document.getElementById("btShowAllToggle")?.checked;
  const qs = `?include_devices=true&include_unnamed=${includeUnnamed ? "true" : "false"}`;
  try {
    audioOutState = await api("/api/audio/status" + qs);
    renderAudioOutputCard(opts);
  } catch (err) {
    const badge = document.getElementById("audioOutBadge");
    if (badge) {
      badge.textContent = "UNAVAILABLE";
      badge.className = "badge";
    }
  }
}

function renderAudioOutputCard(opts = {}) {
  const st = audioOutState;
  if (!st) return;
  const badge = document.getElementById("audioOutBadge");
  const sel = document.getElementById("audioSinkSelect");
  const metaEl = document.getElementById("audioSinkMeta");
  const slider = document.getElementById("audioProfileOffsetSlider");
  const valEl = document.getElementById("audioProfileOffsetVal");
  const autoHint = document.getElementById("audioProfileAutoHint");
  const syncVid = document.getElementById("audioSyncVideoToggle");
  const calibBtn = document.getElementById("btnAudioCalibToggle");
  const scanBtn = document.getElementById("btnBtScan");
  const devList = document.getElementById("btDevicesList");

  const active = st.active_sink || null;
  const prof = st.active_profile || null;
  const offsetMs = Math.round(Number(prof?.av_offset_ms ?? 0));

  if (badge) {
    if (!st.pipewire_available) {
      badge.textContent = "NO PIPEWIRE";
      badge.className = "badge";
    } else if (active?.is_bluetooth) {
      const codecTxt = active.codec ? ` · ${String(active.codec).toUpperCase()}` : "";
      badge.textContent = `BT${codecTxt} · ${fmtSignedMs(offsetMs)}`;
      badge.className = "badge ok";
    } else if (active) {
      badge.textContent = active.is_hdmi ? "HDMI" : "AUDIO";
      badge.className = "badge ok";
    } else {
      badge.textContent = "NO OUTPUT";
      badge.className = "badge";
    }
  }

  if (sel) {
    const sinks = Array.isArray(st.sinks) ? st.sinks : [];
    if (!sinks.length) {
      sel.innerHTML = `<option value="">${st.pipewire_available ? "No audio outputs detected" : "PipeWire audio control available on Raspberry Pi"}</option>`;
      sel.disabled = true;
    } else {
      sel.disabled = false;
      sel.innerHTML = sinks
        .map((s) => {
          const tag = s.is_bluetooth ? `Bluetooth${s.codec ? " · " + String(s.codec).toUpperCase() : ""}` : s.is_hdmi ? "HDMI" : "Audio";
          const selAttr = s.is_default ? "selected" : "";
          return `<option value="${esc(s.sink_key)}" ${selAttr}>${esc(s.name)} (${esc(tag)})</option>`;
        })
        .join("");
    }
  }

  if (metaEl) {
    if (active?.is_bluetooth) {
      const rep = active.reported_latency_ms != null ? `AVDTP ${active.reported_latency_ms} ms` : `est. ${active.estimated_latency_ms || 185} ms`;
      metaEl.textContent = `(${active.mac || "BT"} · ${rep})`;
    } else if (active) {
      metaEl.textContent = `(${active.device_api || "alsa"})`;
    } else {
      metaEl.textContent = "";
    }
  }

  if (slider && !isSliderBusy(slider) && !opts.skipSlider) {
    slider.value = Math.max(-500, Math.min(800, offsetMs));
  }
  if (valEl && (!slider || !isSliderBusy(slider)) && !opts.skipSlider) {
    valEl.textContent = fmtSignedMs(offsetMs);
  }
  if (autoHint) {
    if (prof?.auto_latency_ms != null && active?.is_bluetooth) {
      autoHint.textContent = `· speaker baseline ${prof.auto_latency_ms} ms`;
    } else {
      autoHint.textContent = "";
    }
  }
  if (syncVid) {
    syncVid.checked = prof ? prof.sync_video_to_audio !== false : true;
    syncVid.disabled = !active;
  }

  if (calibBtn) {
    const isCalib = !!st.calibration_active;
    calibBtn.textContent = isCalib ? "Stop Calibration" : "Calibrate Sync (Click + Flash)";
    calibBtn.classList.toggle("btn-danger", isCalib);
    calibBtn.classList.toggle("btn-primary", !isCalib);
  }

  const scanning = !!st.adapter?.discovering;
  if (scanBtn) {
    scanBtn.disabled = !st.bluetooth_available;
    scanBtn.textContent = scanning ? "Stop Scan" : "Scan for Speakers";
    scanBtn.classList.toggle("btn-danger", scanning);
    scanBtn.classList.toggle("btn-primary", !scanning);
  }
  if (scanning && !_btScanPollTimer) {
    _btScanPollTimer = setInterval(() => {
      if (document.getElementById("tab-settings")?.classList.contains("active") && activeSettingsPane === "global") {
        loadAudioOutputStatus({ skipSlider: true });
      } else {
        clearInterval(_btScanPollTimer);
        _btScanPollTimer = null;
      }
    }, 2500);
  } else if (!scanning && _btScanPollTimer) {
    clearInterval(_btScanPollTimer);
    _btScanPollTimer = null;
  }

  if (devList) {
    if (!st.bluetooth_available) {
      devList.innerHTML = `<div class="muted" style="font-size:0.82rem;">Bluetooth adapter not detected on this host.</div>`;
    } else {
      const devs = Array.isArray(st.devices) ? st.devices : [];
      if (!devs.length) {
        devList.innerHTML = `<div class="muted" style="font-size:0.82rem;">${scanning ? "Scanning for nearby Bluetooth speakers…" : "No paired or nearby speakers found yet. Put your speaker in pairing mode and click <strong>Scan for Speakers</strong>."}</div>`;
      } else {
        devList.innerHTML = devs
          .map((d) => {
            const pills = [];
            const audioOk = !!d.audio_connected;
            if (d.connected && audioOk) {
              pills.push(`<span class="badge ok" style="font-size:0.68rem;">AUDIO CONNECTED</span>`);
            } else if (d.connected && !audioOk) {
              pills.push(`<span class="badge" style="font-size:0.68rem; border-color:rgba(245,185,91,0.55); color:#f5b95b;">NO AUDIO (BLE)</span>`);
            } else if (d.paired) {
              pills.push(`<span class="badge" style="font-size:0.68rem;">PAIRED</span>`);
            }
            if (d.is_audio && !(d.connected && audioOk)) pills.push(`<span class="badge" style="font-size:0.68rem;">AUDIO</span>`);
            if (d.battery_pct != null) pills.push(`<span class="muted" style="font-size:0.72rem;">🔋 ${d.battery_pct}%</span>`);
            else if (d.rssi != null) pills.push(`<span class="muted" style="font-size:0.72rem;">${d.rssi} dBm</span>`);

            const savedProf = st.profiles?.[d.sink_key];
            const savedTxt = savedProf ? ` · sync ${fmtSignedMs(savedProf.av_offset_ms || 0)}` : "";
            const actBtns =
              d.connected && audioOk
                ? `<button type="button" class="btn btn-sm" onclick="btSpeakerAction('disconnect','${esc(d.mac)}',this)">Disconnect</button>`
                : d.connected && !audioOk
                ? `<button type="button" class="btn btn-sm btn-primary" onclick="btSpeakerAction('connect','${esc(d.mac)}',this)">Connect Audio</button><button type="button" class="btn btn-sm" onclick="btSpeakerAction('disconnect','${esc(d.mac)}',this)">Disconnect</button>`
                : `<button type="button" class="btn btn-sm btn-primary" onclick="btSpeakerAction('connect','${esc(d.mac)}',this)">${d.paired ? "Connect" : "Pair &amp; Connect"}</button>`;
            const forgetBtn = d.paired
              ? `<button type="button" class="btn btn-sm btn-subtle" onclick="btSpeakerAction('forget','${esc(d.mac)}',this)" title="Forget speaker">Forget</button>`
              : "";

            return `
              <div style="display:flex; align-items:center; justify-content:space-between; gap:8px; padding:7px 10px; border:1px solid var(--border); border-radius:8px; background:rgba(255,255,255,0.02);">
                <div style="min-width:0;">
                  <div style="display:flex; align-items:center; gap:6px; flex-wrap:wrap;">
                    <strong style="font-size:0.84rem;">${esc(d.name)}</strong>
                    ${pills.join("")}
                  </div>
                  <div class="muted" style="font-size:0.72rem;">${esc(d.mac)}${esc(savedTxt)}</div>
                </div>
                <div class="btn-row" style="gap:5px; flex-shrink:0;">
                  ${actBtns}
                  ${forgetBtn}
                </div>
              </div>`;
          })
          .join("");
      }
    }
  }
}

function scheduleAudioProfilePatch(patch, immediate = false) {
  const skey = _activeAudioSinkKey();
  if (!skey) return;
  const run = async () => {
    try {
      const res = await api("/api/audio/profile", {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ sink_key: skey, ...patch }),
      });
      if (audioOutState && res?.profile) {
        audioOutState.active_profile = res.profile;
        audioOutState.profiles = audioOutState.profiles || {};
        audioOutState.profiles[skey] = res.profile;
        renderAudioOutputCard({ skipSlider: !immediate });
      }
    } catch (err) {
      toast("Audio profile update failed: " + err.message, 3500);
    }
  };
  clearTimeout(_audioProfileTimer);
  if (immediate) run();
  else _audioProfileTimer = setTimeout(run, 60);
}

window.nudgeAudioProfileOffset = function (deltaMs) {
  const slider = document.getElementById("audioProfileOffsetSlider");
  const valEl = document.getElementById("audioProfileOffsetVal");
  const cur = Math.round(Number(slider?.value ?? audioOutState?.active_profile?.av_offset_ms ?? 0));
  const next = Math.max(-500, Math.min(800, cur + Math.round(Number(deltaMs) || 0)));
  if (slider) slider.value = next;
  if (valEl) valEl.textContent = fmtSignedMs(next);
  scheduleAudioProfilePatch({ av_offset_ms: next }, true);
};

window.btSpeakerAction = async function (action, mac, btnEl) {
  const orig = btnEl?.textContent || "";
  if (btnEl) {
    btnEl.disabled = true;
    btnEl.textContent = action === "connect" ? "Connecting…" : action === "disconnect" ? "Disconnecting…" : "Removing…";
  }
  try {
    const res = await api(`/api/audio/bluetooth/${action}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ mac }),
    });
    if (res?.warning) toast(res.warning, 4000);
    else if (action === "connect") toast(`Bluetooth speaker connected (${mac})`, 3000);
    else if (action === "disconnect") toast("Bluetooth speaker disconnected (switched back to HDMI)", 3000);
    else if (action === "forget") toast(`Removed Bluetooth device ${mac}`, 2500);
    await loadAudioOutputStatus();
  } catch (err) {
    toast(`Bluetooth ${action} failed: ${err.message}`, 4500);
    if (btnEl) {
      btnEl.disabled = false;
      btnEl.textContent = orig;
    }
  }
};

document.getElementById("btnAudioRefresh")?.addEventListener("click", () => {
  loadAudioOutputStatus();
});

document.getElementById("btShowAllToggle")?.addEventListener("change", () => {
  loadAudioOutputStatus({ skipSlider: true });
});

document.getElementById("audioSinkSelect")?.addEventListener("change", async (e) => {
  const sink = e.target.value;
  if (!sink) return;
  try {
    await api("/api/audio/sink", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ sink }),
    });
    toast("Switched active audio output", 2200);
    await loadAudioOutputStatus();
  } catch (err) {
    toast("Audio switch failed: " + err.message, 4000);
  }
});

{
  const s = document.getElementById("audioProfileOffsetSlider");
  const v = document.getElementById("audioProfileOffsetVal");
  if (s) {
    s.addEventListener("input", () => {
      markSliderBusy(s);
      const ms = Math.round(+s.value || 0);
      if (v) v.textContent = fmtSignedMs(ms);
      scheduleAudioProfilePatch({ av_offset_ms: ms }, false);
    });
    s.addEventListener("change", () => {
      const ms = Math.round(+s.value || 0);
      if (v) v.textContent = fmtSignedMs(ms);
      scheduleAudioProfilePatch({ av_offset_ms: ms }, true);
    });
  }
}

document.getElementById("audioSyncVideoToggle")?.addEventListener("change", (e) => {
  scheduleAudioProfilePatch({ sync_video_to_audio: !!e.target.checked }, true);
});

document.getElementById("btnBtScan")?.addEventListener("click", async () => {
  const scanning = !!audioOutState?.adapter?.discovering;
  try {
    if (scanning) {
      await api("/api/audio/bluetooth/scan/stop", { method: "POST" });
      toast("Bluetooth scan stopped", 2000);
    } else {
      await api("/api/audio/bluetooth/scan", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ duration_sec: 15 }),
      });
      toast("Scanning for Bluetooth speakers for 15 s…", 3000);
    }
    await loadAudioOutputStatus({ skipSlider: true });
  } catch (err) {
    toast("Bluetooth scan error: " + err.message, 4000);
  }
});

document.getElementById("btnAudioCalibToggle")?.addEventListener("click", async () => {
  const isCalib = !!audioOutState?.calibration_active;
  try {
    await api(`/api/audio/calibrate/${isCalib ? "stop" : "start"}`, { method: "POST" });
    if (!isCalib) {
      toast("1 Hz Click + LED Flash started — adjust offset until click & flash lock together", 4500);
    } else {
      toast("Sync calibration stopped", 2000);
    }
    await loadAudioOutputStatus({ skipSlider: true });
  } catch (err) {
    toast("Calibration failed: " + err.message, 4500);
  }
});

async function bootAuthenticatedData() {
  window.TetraWS?.connect();
  await loadConfig();
  await loadControllers();
  await window.TetraPlugins?.syncWithServer();
  if (authRole !== "guest") {
    await loadFiles();
    await loadSecurityStatus();
    await loadDomainStatus();
    await loadAutoGroupsStatus();
    loadAudioOutputStatus();
  }
  await pollStatus();
}

(async function init() {
  initWebSocketBridge();
  try {
    const authRes = await fetch("/api/auth/status").then((r) => r.json());
    applyAuthRoleUi(authRes.role || "admin", !!authRes.ui_auth_enabled);
    if (authRes.ui_auth_enabled && !authRes.authenticated) {
      showLoginOverlay();
    } else {
      await bootAuthenticatedData();
    }
  } catch (_) {
    await bootAuthenticatedData();
  }
  setInterval(() => {
    if (!authRequiredLocked && !(window.TetraWS && window.TetraWS.connected)) {
      pollStatus();
    }
  }, 1500);
  setInterval(() => {
    if (authRequiredLocked) return;
    const wsConnected = !!(window.TetraWS && window.TetraWS.connected);
    if (!wsConnected && document.getElementById("tab-home")?.classList.contains("active")) {
      loadConfig();
      loadControllers();
      window.TetraPlugins?.loadAllStates();
    }
    if (authRole !== "guest" && document.getElementById("tab-settings")?.classList.contains("active")) {
      if (activeSettingsPane === "nodes") {
        loadControllers();
        window.TetraPlugins?.loadAllStates();
      } else if (activeSettingsPane === "security") {
        loadSecurityStatus();
      } else if (activeSettingsPane.startsWith("plugin:")) {
        window.TetraPlugins?.loadPluginState(activeSettingsPane.slice(7));
      }
    }
  }, 3000);
})();
