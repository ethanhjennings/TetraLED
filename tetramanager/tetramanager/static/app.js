const STRIP_TYPES = [
  { id: "ws281x",      label: "WS281x (WS2812B/WS2811/WS2815)", short: "WS281x",        ch: 3 },
  { id: "fw1906",      label: "FW1906/WS2811 RGBCCT (6-ch)",     short: "FW1906 RGBCCT", ch: 5 },
  { id: "ws2805",      label: "WS2805 RGBCCT (5-ch)",            short: "WS2805 RGBCCT", ch: 5 },
  { id: "sk6812_rgbw", label: "SK6812/WS2814 RGBW (4-ch)",       short: "SK6812 RGBW",   ch: 4 },
  { id: "tm1814",      label: "TM1814 RGBW (4-ch)",              short: "TM1814 RGBW",   ch: 4 },
  { id: "ws2811_400k", label: "WS2811 400kHz (Legacy)",          short: "WS2811 400k",   ch: 3 },
  { id: "ws2812_wwa",  label: "WS2812 WWA (CW/WW/Amber)",        short: "WWA",           ch: 3 },
];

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
let hueState = null;
let hueAreasCache = [];
let editingStrips = [];
let editorPreview = { active: false, ctrlId: "", stripIdx: -1, zoneIdx: -1 };
let previewTimer = null;
let settingsTimer = null;
let pendingOtaTarget = null;
let activeShowId = "";
let activeShowAvMs = 0;
let tvAudioDelayMs = 0;
let npAvDragging = false;
let npTvAvDragging = false;
const showAvTimers = {};
const briTimers = {};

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
    .replace(/"/g, "&quot;");
}

function pct(val255) {
  return Math.round((Math.max(0, Math.min(255, Number(val255) || 0)) / 255) * 100) + "%";
}

function cleanNodeDisplayName(name) {
  return String(name || "Node").replace(/^TetraNode[-_ ]?/i, "") || name;
}

function toast(msg) {
  const el = document.getElementById("toast");
  el.textContent = msg;
  el.classList.remove("hidden");
  clearTimeout(el._t);
  el._t = setTimeout(() => el.classList.add("hidden"), 2800);
}

async function api(url, opts = {}) {
  const res = await fetch(url, opts);
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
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
  if (id === "controllerModal" && editorPreview.active) {
    stopEditorPreview(false);
  }
  document.getElementById(id).classList.add("hidden");
};

function scheduleSettingsPatch(patch) {
  clearTimeout(settingsTimer);
  settingsTimer = setTimeout(async () => {
    try {
      appConfig = await api("/api/settings", {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(patch),
      });
    } catch (e) {
      toast("Save failed: " + e.message);
    }
  }, 100);
}

// ---------------- Navigation Tabs ----------------
document.querySelectorAll(".tab").forEach((btn) => {
  btn.addEventListener("click", () => {
    document.querySelectorAll(".tab").forEach((b) => b.classList.remove("active"));
    document.querySelectorAll(".tab-panel").forEach((p) => p.classList.remove("active"));
    btn.classList.add("active");
    document.getElementById("tab-" + btn.dataset.tab).classList.add("active");
    if (btn.dataset.tab === "nodes" || btn.dataset.tab === "home") {
      loadControllers();
      loadHueStatus();
    }
    if (btn.dataset.tab === "shows") loadFiles();
  });
});

// ---------------- Config & Settings ----------------
async function loadConfig() {
  appConfig = await api("/api/config");
  syncControlsFromConfig();
  renderShows();
}

function syncControlsFromConfig() {
  if (!appConfig) return;
  document.getElementById("globalBriSlider").value = appConfig.global_brightness;
  document.getElementById("globalBriPct").textContent = pct(appConfig.global_brightness);

  document.getElementById("lookaheadSlider").value = appConfig.lookahead_ms;
  document.getElementById("lookaheadVal").textContent = appConfig.lookahead_ms;
  const bto = appConfig.bridge_idle_timeout_sec ?? 30;
  document.getElementById("bridgeTimeoutSlider").value = bto;
  document.getElementById("bridgeTimeoutVal").textContent = bto;
  document.getElementById("avOffsetSlider").value = appConfig.av_offset_ms;
  document.getElementById("avOffsetVal").textContent = appConfig.av_offset_ms;
  syncTvAudioDelayUi(appConfig.media_audio_delay_ms ?? 0);
  document.getElementById("volumeSlider").value = appConfig.volume;
  document.getElementById("volumeVal").textContent = appConfig.volume;
  document.getElementById("gammaSlider").value = appConfig.gamma;
  document.getElementById("gammaVal").textContent = Number(appConfig.gamma).toFixed(1);
  document.getElementById("hdmiVoSelect").value = appConfig.hdmi_video_output || "auto";
  document.getElementById("hdmiBlackScreenToggle").checked = appConfig.hdmi_black_screen !== false;

  const ww = appConfig.warm_white;
  document.getElementById("wwBriSlider").value = ww.brightness;
  document.getElementById("wwBriVal").textContent = ww.brightness;
  document.getElementById("wwWarmthSlider").value = Math.round(ww.warmth * 100);
  document.getElementById("wwWarmthVal").textContent = Math.round(ww.warmth * 100) + "%";
  document.getElementById("wwShimmerSlider").value = Math.round(ww.shimmer_amount * 100);
  document.getElementById("wwShimmerVal").textContent = Math.round(ww.shimmer_amount * 100) + "%";
  document.getElementById("wwSpeedSlider").value = Math.round(ww.shimmer_speed * 100);
  document.getElementById("wwSpeedVal").textContent = ww.shimmer_speed.toFixed(2) + "x";

  const tSpeed = Number(appConfig.test_speed || 1.0);
  document.getElementById("testSpeedSlider").value = Math.round(tSpeed * 100);
  document.getElementById("testSpeedVal").textContent = tSpeed.toFixed(2) + "x";

  const fps = ww.fps || 40;
  document.getElementById("ambientFpsSlider").value = fps;
  document.getElementById("ambientFpsVal").textContent = fps;
  document.getElementById("settingsFpsSlider").value = fps;
  document.getElementById("settingsFpsVal").textContent = fps;

  const sm = appConfig.shimmer || {};
  syncShimmerUi(sm);

  const [r, g, b] = appConfig.solid_color || [255, 190, 100];
  document.getElementById("solidColorPicker").value =
    "#" + [r, g, b].map((v) => v.toString(16).padStart(2, "0")).join("");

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

  document.getElementById("smPaletteSelect").value = pal;
  document.getElementById("smCustomColorWrap").classList.toggle("hidden", pal !== "custom");
  document.getElementById("smColorPicker").value =
    "#" + [sr, sg, sb].map((v) => Math.max(0, Math.min(255, Math.round(v))).toString(16).padStart(2, "0")).join("");

  document.getElementById("smIntSlider").value = Math.round(smInt * 100);
  document.getElementById("smIntVal").textContent = Math.round(smInt * 100) + "%";
  document.getElementById("smSpdSlider").value = Math.round(smSpd * 100);
  document.getElementById("smSpdVal").textContent = smSpd.toFixed(2) + "x";
  document.getElementById("smSpkSlider").value = Math.round(smSpk * 100);
  document.getElementById("smSpkVal").textContent = Math.round(smSpk * 100) + "%";
  document.getElementById("smShpSlider").value = Math.round(smShp * 10);
  document.getElementById("smShpVal").textContent = smShp.toFixed(1);
  document.getElementById("smSprSlider").value = Math.round(smSpr * 100);
  document.getElementById("smSprVal").textContent = Math.round(smSpr * 100) + "%";
  document.getElementById("smFlwSlider").value = Math.round(smFlw * 100);
  document.getElementById("smFlwVal").textContent = Math.round(smFlw * 100) + "%";
  document.getElementById("smBstSlider").value = Math.round(smBst * 100);
  document.getElementById("smBstVal").textContent = Math.round(smBst * 100) + "%";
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
  document.getElementById("warmWhiteControls").classList.toggle("hidden", mode !== "warm_white_shimmer");
  document.getElementById("shimmerControls").classList.toggle("hidden", mode !== "shimmer");
  document.getElementById("testEffectControls").classList.toggle(
    "hidden",
    !["fast_chase", "sync_strobe", "chase_strobe"].includes(mode)
  );
  document.getElementById("solidControls").classList.toggle("hidden", mode !== "solid");
}

function bindSlider(id, valId, formatter, buildPatch, mirrorId = null, mirrorValId = null) {
  const el = document.getElementById(id);
  el.addEventListener("input", () => {
    const formatted = formatter(el.value);
    document.getElementById(valId).textContent = formatted;
    if (mirrorId) document.getElementById(mirrorId).value = el.value;
    if (mirrorValId) document.getElementById(mirrorValId).textContent = formatted;
    scheduleSettingsPatch(buildPatch(el.value));
  });
}

bindSlider("globalBriSlider", "globalBriPct", (v) => pct(v), (v) => ({ global_brightness: +v }));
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
bindSlider("volumeSlider", "volumeVal", (v) => v, (v) => ({ volume: +v }));
bindSlider("gammaSlider", "gammaVal", (v) => (+v).toFixed(1), (v) => ({ gamma: +v }));
bindSlider("wwBriSlider", "wwBriVal", (v) => v, (v) => ({ warm_white: { brightness: +v } }));
bindSlider("wwWarmthSlider", "wwWarmthVal", (v) => v + "%", (v) => ({ warm_white: { warmth: +v / 100 } }));
bindSlider("wwShimmerSlider", "wwShimmerVal", (v) => v + "%", (v) => ({ warm_white: { shimmer_amount: +v / 100 } }));
bindSlider("wwSpeedSlider", "wwSpeedVal", (v) => (+v / 100).toFixed(2) + "x", (v) => ({ warm_white: { shimmer_speed: +v / 100 } }));
bindSlider("smIntSlider", "smIntVal", (v) => v + "%", (v) => ({ shimmer: { intensity: +v / 100 } }));
bindSlider("smSpdSlider", "smSpdVal", (v) => (+v / 100).toFixed(2) + "x", (v) => ({ shimmer: { speed: +v / 100 } }));
bindSlider("smSpkSlider", "smSpkVal", (v) => v + "%", (v) => ({ shimmer: { sparkle_density: +v / 100 } }));
bindSlider("smShpSlider", "smShpVal", (v) => (+v / 10).toFixed(1), (v) => ({ shimmer: { sharpness: +v / 10 } }));
bindSlider("smSprSlider", "smSprVal", (v) => v + "%", (v) => ({ shimmer: { color_spread: +v / 100 } }));
bindSlider("smFlwSlider", "smFlwVal", (v) => v + "%", (v) => ({ shimmer: { wave_flow: +v / 100 } }));
bindSlider("smBstSlider", "smBstVal", (v) => v + "%", (v) => ({ shimmer: { strobe_burst: +v / 100 } }));
document.getElementById("smPaletteSelect").addEventListener("change", (e) => {
  const pal = e.target.value;
  document.getElementById("smCustomColorWrap").classList.toggle("hidden", pal !== "custom");
  scheduleSettingsPatch({ shimmer: { palette: pal } });
});
document.getElementById("smColorPicker").addEventListener("input", (e) => {
  const hex = e.target.value.replace("#", "");
  const rgb = [
    parseInt(hex.slice(0, 2), 16),
    parseInt(hex.slice(2, 4), 16),
    parseInt(hex.slice(4, 6), 16),
  ];
  scheduleSettingsPatch({ shimmer: { base_color: rgb } });
});
bindSlider("testSpeedSlider", "testSpeedVal", (v) => (+v / 100).toFixed(2) + "x", (v) => ({ test_speed: +v / 100 }));
bindSlider("ambientFpsSlider", "ambientFpsVal", (v) => v, (v) => ({ warm_white: { fps: +v } }), "settingsFpsSlider", "settingsFpsVal");
bindSlider("settingsFpsSlider", "settingsFpsVal", (v) => v, (v) => ({ warm_white: { fps: +v } }), "ambientFpsSlider", "ambientFpsVal");

document.getElementById("hdmiVoSelect").addEventListener("change", (e) => {
  scheduleSettingsPatch({ hdmi_video_output: e.target.value });
});

document.getElementById("hdmiBlackScreenToggle").addEventListener("change", (e) => {
  scheduleSettingsPatch({ hdmi_black_screen: e.target.checked });
});

document.getElementById("solidColorPicker").addEventListener("input", (e) => {
  const hex = e.target.value.replace("#", "");
  const rgb = [
    parseInt(hex.slice(0, 2), 16),
    parseInt(hex.slice(2, 4), 16),
    parseInt(hex.slice(4, 6), 16),
  ];
  scheduleSettingsPatch({ solid_color: rgb });
});

document.querySelectorAll("#idleModePills .pill").forEach((pill) => {
  pill.addEventListener("click", () => {
    const mode = pill.dataset.mode;
    updateIdleModeUi(mode);
    scheduleSettingsPatch({ idle_mode: mode });
  });
});

document.getElementById("btnAllOff").addEventListener("click", async () => {
  await api("/api/playback/stop", { method: "POST" });
  updateIdleModeUi("off");
  scheduleSettingsPatch({ idle_mode: "off" });
  toast("All lights off");
});

document.getElementById("btnAllStripsOn").addEventListener("click", () => setAllNodesPower(true));
document.getElementById("btnAllStripsOff").addEventListener("click", () => setAllNodesPower(false));

async function setAllNodesPower(enabled) {
  const reqs = controllersCache.map((item) =>
    api(`/api/controllers/${item.config.id}/power`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ enabled }),
    }).catch(() => {})
  );
  if (hueState && hueState.config && hueState.config.enabled) {
    for (const ch of hueState.config.channels || []) {
      reqs.push(
        api(`/api/hue/channels/${ch.channel_id}`, {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ power: enabled }),
        }).catch(() => {})
      );
    }
  }
  await Promise.all(reqs);
  toast(enabled ? "All lights turned ON" : "All lights turned OFF");
  await Promise.all([loadControllers(), loadHueStatus()]);
}

// ---------------- Live Status Polling ----------------
async function pollStatus() {
  try {
    const st = await api("/api/status");
    const badge = document.getElementById("statusBadge");
    const mpvBadge = document.getElementById("mpvBadge");
    const backendLabel = st.media_backend === "vlc" ? "VLC" : (st.media_backend || "mpv");
    mpvBadge.textContent = st.mpv_available
      ? `Media: ready (${backendLabel} · Audio + HDMI)`
      : "Media: not installed";
    mpvBadge.className = "badge " + (st.mpv_available ? "badge-ok" : "badge-warn");

    const npCard = document.getElementById("nowPlayingCard");
    const seek = document.getElementById("seekBar");
    const btnPause = document.getElementById("btnPause");

    if (st.mode === "show" && st.active_show) {
      badge.textContent = `Playing · ${st.active_show.name}`;
      npCard.classList.remove("hidden");
      activeShowId = st.active_show.id || "";
      const srvAv = Math.round(Number(st.active_show.av_offset_ms) || 0);
      document.getElementById("npTitle").textContent = st.active_show.name;
      const mediaTag = st.active_show.media_file
        ? `${st.active_show.media_type.toUpperCase()}: ${st.active_show.media_file}`
        : "Lights only";
      document.getElementById("npSub").textContent = `${st.active_show.fseq_file} · ${st.fps} Hz · ${mediaTag}`;
      seek.max = Math.max(1, st.duration_sec);
      if (!seek.matches(":active")) seek.value = st.position_sec;
      document.getElementById("timeCur").textContent = fmtTime(st.position_sec);
      document.getElementById("timeDur").textContent = fmtTime(st.duration_sec);
      btnPause.textContent = st.paused ? "Resume" : "Pause";
      btnPause.dataset.paused = st.paused ? "1" : "0";
      const npAvSlider = document.getElementById("npAvSlider");
      if (npAvSlider && !npAvDragging && !npAvSlider.matches(":active") && !showAvTimers[activeShowId]) {
        activeShowAvMs = srvAv;
        npAvSlider.value = Math.max(-1000, Math.min(1000, srvAv));
        document.getElementById("npAvVal").textContent = fmtSignedMs(srvAv);
      }
      const isVideoShow = !!(st.active_show.media_file && st.active_show.media_type === "video");
      const npTvWrap = document.getElementById("npTvAvWrap");
      if (npTvWrap) npTvWrap.classList.toggle("hidden", !isVideoShow);
      const npTvSlider = document.getElementById("npTvAvSlider");
      if (isVideoShow && npTvSlider && !npTvAvDragging && !npTvSlider.matches(":active") && !settingsTimer) {
        syncTvAudioDelayUi(st.media_audio_delay_ms ?? 0);
      }
    } else if (st.mode === "bridge" && st.bridge) {
      activeShowId = "";
      npCard.classList.add("hidden");
      const src = st.bridge.source_ip || "xLights";
      if (st.bridge.streaming) {
        badge.textContent = `Live xLights Bridge · ${src} · ${st.fps} Hz`;
      } else {
        const rem = Math.ceil(st.bridge.hold_remaining_sec || 0);
        badge.textContent = `xLights Bridge · Holding (${rem}s)`;
      }
    } else {
      activeShowId = "";
      npCard.classList.add("hidden");
      const modeNames = {
        warm_white_shimmer: "Warm White",
        shimmer: "Shimmer",
        chase_strobe: "Chase + Strobe",
        fast_chase: "Fast Chase",
        sync_strobe: "Sync Strobe",
        solid: "Solid",
        rainbow: "Rainbow",
        off: "Off",
      };
      badge.textContent = `${modeNames[st.idle_mode] || st.idle_mode} · ${st.fps} Hz`;
    }

    document.getElementById("statsInline").textContent =
      `${st.frames_sent.toLocaleString()} frames · ${st.packets_sent.toLocaleString()} DDP pkts`;
  } catch {
    document.getElementById("statusBadge").textContent = "Offline";
  }
}

document.getElementById("btnStop").addEventListener("click", async () => {
  await api("/api/playback/stop", { method: "POST" });
  toast("Show stopped");
  pollStatus();
});

document.getElementById("btnPause").addEventListener("click", async (e) => {
  const paused = e.target.dataset.paused !== "1";
  await api("/api/playback/pause", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ paused }),
  });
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
  if (listSlider && !listSlider.matches(":active")) {
    listSlider.value = Math.max(-1000, Math.min(1000, clamped));
  }
  if (listVal) listVal.textContent = fmtSignedMs(clamped);
}

function pushShowAvOffset(showId, ms, immediate = false) {
  if (!showId) return;
  const clamped = Math.max(-2000, Math.min(2000, Math.round(Number(ms) || 0)));
  syncShowAvUi(showId, clamped);
  clearTimeout(showAvTimers[showId]);
  const send = async () => {
    try {
      await api(`/api/shows/${encodeURIComponent(showId)}/av-offset`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ av_offset_ms: clamped }),
      });
    } catch (e) {
      toast("A/V delay save failed: " + e.message);
    } finally {
      delete showAvTimers[showId];
    }
  };
  if (immediate) {
    showAvTimers[showId] = setTimeout(send, 0);
  } else {
    showAvTimers[showId] = setTimeout(send, 45);
  }
}

window.onShowListAvInput = function (showId, val) {
  pushShowAvOffset(showId, +val, false);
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

function syncTvAudioDelayUi(ms) {
  const clamped = Math.max(-2000, Math.min(2000, Math.round(Number(ms) || 0)));
  tvAudioDelayMs = clamped;
  const s1 = document.getElementById("mediaAudioDelaySlider");
  const v1 = document.getElementById("mediaAudioDelayVal");
  const s2 = document.getElementById("npTvAvSlider");
  const v2 = document.getElementById("npTvAvVal");
  if (s1 && !s1.matches(":active")) s1.value = Math.max(-1000, Math.min(1000, clamped));
  if (v1) v1.textContent = fmtSignedMs(clamped);
  if (s2 && !s2.matches(":active")) s2.value = Math.max(-1000, Math.min(1000, clamped));
  if (v2) v2.textContent = fmtSignedMs(clamped);
}

window.setTvAudioDelay = function (ms) {
  const clamped = Math.max(-2000, Math.min(2000, Math.round(Number(ms) || 0)));
  syncTvAudioDelayUi(clamped);
  scheduleSettingsPatch({ media_audio_delay_ms: clamped });
};

window.nudgeTvAudioDelay = function (delta) {
  setTvAudioDelay(tvAudioDelayMs + delta);
};

const npTvAvEl = document.getElementById("npTvAvSlider");
if (npTvAvEl) {
  npTvAvEl.addEventListener("pointerdown", () => { npTvAvDragging = true; });
  npTvAvEl.addEventListener("pointerup", () => { npTvAvDragging = false; });
  npTvAvEl.addEventListener("pointercancel", () => { npTvAvDragging = false; });
  npTvAvEl.addEventListener("input", (e) => {
    setTvAudioDelay(+e.target.value);
  });
  npTvAvEl.addEventListener("change", (e) => {
    npTvAvDragging = false;
    setTvAudioDelay(+e.target.value);
  });
}

// ---------------- HOME TAB: Clean Strip Tiles ----------------
async function loadControllers() {
  const data = await api("/api/controllers");
  controllersCache = data.controllers || [];
  renderHomeStrips();
  renderNodesTree();
}

function countLogicalStrips(ctrl) {
  let n = 0;
  for (const s of ctrl.strips || []) {
    if (!s.enabled || !s.count) continue;
    n += (s.zones && s.zones.length) ? s.zones.length : 1;
  }
  return n;
}

function renderHomeStrips() {
  const grid = document.getElementById("homeStripsGrid");
  if (!grid) return;

  const tiles = [];
  for (const item of controllersCache) {
    const c = item.config;
    const t = item.telemetry;
    const online = !!(t && t.online);
    const nodeLabel = cleanNodeDisplayName(c.name);
    const stripTotalOnNode = countLogicalStrips(c);

    (c.strips || []).forEach((s, sIdx) => {
      if (!s.enabled || !s.count) return;
      const zones = s.zones || [];

      if (zones.length === 0) {
        const isSingle = stripTotalOnNode === 1;
        const label = s.name || (isSingle ? nodeLabel : `${nodeLabel} · GPIO ${s.pin}`);
        const parentHint = (!isSingle && s.name) ? nodeLabel : "";
        const isOn = c.enabled && s.power !== false;
        const bri = s.brightness ?? 255;
        tiles.push(`
          <div class="strip-tile ${isOn ? "is-on" : "is-off"}">
            <div class="strip-tile-head">
              <div style="min-width:0;">
                <div class="strip-tile-name">
                  <span class="status-dot ${online ? "on" : "off"}"></span>
                  <span class="txt">${esc(label)}</span>
                </div>
                ${parentHint ? `<div class="strip-tile-parent">${esc(parentHint)}</div>` : ""}
              </div>
              <label class="power-switch">
                <input type="checkbox" ${isOn ? "checked" : ""} onchange="homeToggleStrip('${c.id}', ${sIdx}, -1, ${isSingle}, this.checked)" />
                <span class="power-slider"></span>
              </label>
            </div>
            <div class="strip-tile-bri">
              <input type="range" min="0" max="255" value="${bri}" oninput="homeBriStrip('${c.id}', ${sIdx}, -1, +this.value)" />
              <strong id="hbri-${c.id}-${sIdx}">${pct(bri)}</strong>
            </div>
          </div>`);
      } else {
        zones.forEach((z, zIdx) => {
          const isSingle = stripTotalOnNode === 1;
          const label = z.name || `Strip ${zIdx + 1}`;
          const isOn = c.enabled && s.power !== false && z.power !== false;
          const bri = z.brightness ?? 255;
          tiles.push(`
            <div class="strip-tile ${isOn ? "is-on" : "is-off"}">
              <div class="strip-tile-head">
                <div style="min-width:0;">
                  <div class="strip-tile-name">
                    <span class="status-dot ${online ? "on" : "off"}"></span>
                    <span class="txt">${esc(label)}</span>
                  </div>
                  <div class="strip-tile-parent">${esc(nodeLabel)}</div>
                </div>
                <label class="power-switch">
                  <input type="checkbox" ${isOn ? "checked" : ""} onchange="homeToggleStrip('${c.id}', ${sIdx}, ${zIdx}, ${isSingle}, this.checked)" />
                  <span class="power-slider"></span>
                </label>
              </div>
              <div class="strip-tile-bri">
                <input type="range" min="0" max="255" value="${bri}" oninput="homeBriStrip('${c.id}', ${sIdx}, ${zIdx}, +this.value)" />
                <strong id="hbri-${c.id}-${sIdx}-${zIdx}">${pct(bri)}</strong>
              </div>
            </div>`);
        });
      }
    });
  }

  // Append enabled Philips Hue Entertainment bulbs cleanly alongside strips on Home
  if (hueState && hueState.config && hueState.config.enabled && (hueState.config.channels || []).length) {
    const hueOnline = !!(hueState.status && hueState.status.connected);
    const areaLabel = hueState.config.area_name || "Hue";
    for (const ch of hueState.config.channels) {
      const isOn = ch.power !== false;
      const bri = ch.brightness ?? 255;
      tiles.push(`
        <div class="strip-tile ${isOn ? "is-on" : "is-off"}">
          <div class="strip-tile-head">
            <div style="min-width:0;">
              <div class="strip-tile-name">
                <span class="status-dot ${hueOnline ? "on" : "off"}"></span>
                <span class="txt">${esc(ch.name)}</span>
              </div>
              <div class="strip-tile-parent">Hue · ${esc(areaLabel)}</div>
            </div>
            <label class="power-switch">
              <input type="checkbox" ${isOn ? "checked" : ""} onchange="homeToggleHue(${ch.channel_id}, this.checked)" />
              <span class="power-slider"></span>
            </label>
          </div>
          <div class="strip-tile-bri">
            <input type="range" min="0" max="255" value="${bri}" oninput="homeBriHue(${ch.channel_id}, +this.value)" />
            <strong id="huebri-${ch.channel_id}">${pct(bri)}</strong>
          </div>
        </div>`);
    }
  }

  grid.innerHTML = tiles.length
    ? tiles.join("")
    : `<div class="muted">No strips yet. Power on a TetraNode or configure one in <strong>Nodes &amp; Strips</strong>.</div>`;
}

window.homeToggleHue = async function (channelId, power) {
  try {
    await api(`/api/hue/channels/${channelId}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ power }),
    });
    await loadHueStatus();
  } catch (e) {
    toast("Hue toggle failed: " + e.message);
  }
};

window.homeBriHue = function (channelId, brightness) {
  const lblId = `huebri-${channelId}`;
  const lbl = document.getElementById(lblId);
  if (lbl) lbl.textContent = pct(brightness);
  clearTimeout(briTimers[lblId]);
  briTimers[lblId] = setTimeout(async () => {
    try {
      await api(`/api/hue/channels/${channelId}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ brightness }),
      });
    } catch (e) {
      toast("Hue brightness failed: " + e.message);
    }
  }, 70);
};

// Smart strip power toggle: never gets stuck behind a disabled parent node
window.homeToggleStrip = async function (ctrlId, stripIdx, zoneIdx, isSingleOnNode, turnOn) {
  const item = controllersCache.find((x) => x.config.id === ctrlId);
  if (!item) return;
  const c = item.config;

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
  } catch (e) {
    toast("Toggle failed: " + e.message);
    await loadControllers();
  }
};

window.homeBriStrip = function (ctrlId, stripIdx, zoneIdx, brightness) {
  const lblId = zoneIdx >= 0 ? `hbri-${ctrlId}-${stripIdx}-${zoneIdx}` : `hbri-${ctrlId}-${stripIdx}`;
  const lbl = document.getElementById(lblId);
  if (lbl) lbl.textContent = pct(brightness);

  clearTimeout(briTimers[lblId]);
  briTimers[lblId] = setTimeout(async () => {
    try {
      const url = zoneIdx >= 0
        ? `/api/controllers/${ctrlId}/strips/${stripIdx}/zones/${zoneIdx}`
        : `/api/controllers/${ctrlId}/strips/${stripIdx}`;
      await api(url, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ brightness }),
      });
    } catch (e) {
      toast("Brightness failed: " + e.message);
    }
  }, 70);
};

// ---------------- NODES & GPIOs TAB: Hierarchy View ----------------
function renderNodesTree() {
  const wrap = document.getElementById("nodesTree");
  if (!wrap) return;

  if (!controllersCache.length) {
    wrap.innerHTML = `<div class="card muted">No TetraNodes found yet. Power on a TetraNode on the same Wi-Fi, or click <strong>+ Add Node</strong>.</div>`;
    return;
  }

  wrap.innerHTML = controllersCache
    .map((item) => {
      const c = item.config;
      const t = item.telemetry;
      const online = !!(t && t.online);
      const rtt = t ? (t.rtt_us / 1000).toFixed(2) + " ms" : "—";
      const skew = t ? t.skew_ppm.toFixed(1) + " ppm" : "—";
      const buf = t ? `${t.buf_depth}/${t.buf_cap} (${t.lead_ms}ms)` : "—";
      const drops = t ? `${t.dropped_late}/${t.dropped_full}` : "—";
      const rssi = t ? `${t.rssi} dBm` : "—";
      const fw = t && t.fw ? `v${t.fw}` : "";
      const syncBadge =
        online && t.synced
          ? `<span class="badge badge-ok">SYNCED</span>`
          : online
          ? `<span class="badge badge-warn">SYNCING</span>`
          : `<span class="badge">OFFLINE</span>`;

      let xlightsCursor = c.fseq_start_channel || 1;
      const gpiosHtml = (c.strips || [])
        .map((s, si) => ({ s, si }))
        .filter(({ s }) => s.enabled)
        .map(({ s, si }) => {
          const meta = stripTypeMeta(s.strip_type);
          const swapTxt = s.swap_white === "ww_cw" ? " · WW↔CW" : s.swap_white === "w_first" ? " · W-first" : "";
          const fseqBpp = meta.ch > 3 && s.fseq_mode !== "native" ? 3 : meta.ch;
          const xChCount = s.count * fseqBpp;
          const ddpChCount = s.count * meta.ch;
          const xStart = xlightsCursor;
          const xEnd = xStart + Math.max(0, xChCount - 1);
          xlightsCursor += xChCount;
          const chInfo =
            ddpChCount !== xChCount
              ? ` · xLights Ch ${xStart}–${xEnd} (${fseqBpp}ch/px) · DDP ${ddpChCount} ch (${meta.ch}ch/px)`
              : ` · xLights Ch ${xStart}–${xEnd} (${xChCount} ch)`;
          const zones = s.zones || [];

          let leavesHtml = "";
          if (zones.length === 0) {
            const label = s.name || `Full Output`;
            leavesHtml = `
              <span class="strip-leaf ${s.power === false ? "leaf-off" : ""}">
                <span>${esc(label)}</span>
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
                  <span class="strip-leaf ${!z.power ? "leaf-off" : ""}">
                    <span class="strip-swatch" style="background:${zColor};"></span>
                    <span>${esc(z.name)}${z.reversed ? " ↺" : ""}</span>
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

          return `
            <div class="gpio-branch">
              <div class="gpio-branch-head">
                <div class="btn-row">
                  <span class="gpio-pill">GPIO ${s.pin}</span>
                  <strong>${s.count} LEDs</strong>
                  <span class="muted">${meta.short} · ${s.color_order}${swapTxt}${s.reversed ? " · Rev" : ""}${chInfo}</span>
                </div>
              </div>
              <div class="strip-leaf-list">${leavesHtml}</div>
            </div>`;
        })
        .join("");

      const fseqChTotal = item.total_fseq_channels ?? item.total_channels;
      const ddpChTotal = item.total_channels ?? 0;
      const xRangeEnd = c.fseq_start_channel + Math.max(0, fseqChTotal - 1);

      return `
        <div class="node-card ${!c.enabled ? "node-off" : ""}">
          <div class="node-head">
            <div>
              <div class="node-title-row">
                <span class="status-dot ${online ? "on" : "off"}"></span>
                <span>${esc(c.name)}</span>
                ${syncBadge}
                ${fw ? `<span class="badge">${fw}</span>` : ""}
                ${!c.enabled ? `<span class="badge badge-err">OFF</span>` : ""}
              </div>
              <div class="muted" style="margin-top:2px;">
                ${esc(c.ip)} · ${item.total_leds} LEDs · xLights Ch ${c.fseq_start_channel}–${xRangeEnd} (${fseqChTotal} ch) · DDP ${ddpChTotal} ch
              </div>
            </div>

            <div class="btn-row">
              <button class="btn btn-primary btn-sm" onclick="openControllerEditor('${c.id}')">Configure</button>
              <button class="btn btn-sm" onclick="ctrlAction('${c.id}', 'identify')">Identify</button>
              <button class="btn btn-sm" onclick="startSingleOta('${c.id}', '${esc(c.name)}')">OTA</button>
              <button class="btn btn-sm" onclick="ctrlAction('${c.id}', 'resync')">Resync</button>
              <button class="btn btn-sm" onclick="ctrlAction('${c.id}', 'reboot')">Reboot</button>
              <button class="btn btn-danger btn-sm" onclick="removeController('${c.id}')">Remove</button>
              <label class="power-switch" title="Node power">
                <input type="checkbox" ${c.enabled ? "checked" : ""} onchange="toggleControllerPower('${c.id}', '${esc(c.name)}', this.checked)" />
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
          </div>

          <div class="gpio-tree-list">
            ${gpiosHtml || '<div class="muted">No GPIO outputs configured</div>'}
          </div>
        </div>`;
    })
    .join("");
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

window.ctrlAction = async function (id, action) {
  try {
    await api(`/api/controllers/${id}/${action}`, { method: "POST" });
    toast(`Sent '${action}'`);
  } catch (e) {
    toast("Failed: " + e.message);
  }
};

window.removeController = async function (id) {
  await api(`/api/controllers/${id}`, { method: "DELETE" });
  await loadControllers();
  toast("Node removed");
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
        strips: [{ name: "", enabled: true, power: true, brightness: 255, pin: 16, count: 100, strip_type: "ws281x", color_order: "GRB", swap_white: "none", fseq_mode: "rgb_auto_white", reversed: false, start_channel: 0, zones: [] }],
      };

  document.getElementById("ctrlModalTitle").textContent = found ? `Configure ${c.name}` : "Add TetraNode";
  document.getElementById("ctrlId").value = c.id;
  document.getElementById("ctrlName").value = c.name;
  document.getElementById("ctrlIp").value = c.ip;
  document.getElementById("ctrlStartCh").value = c.fseq_start_channel;
  document.getElementById("ctrlMaxBri").value = c.max_brightness;
  document.getElementById("ctrlSyncInt").value = c.sync_interval_s;
  document.getElementById("ctrlEnabled").checked = c.enabled;

  editingStrips = (c.strips || []).map((s) => ({
    name: s.name || "",
    enabled: s.enabled !== false,
    power: s.power !== false,
    brightness: s.brightness ?? 255,
    pin: s.pin ?? 16,
    count: s.count ?? 100,
    strip_type: s.strip_type || "ws281x",
    color_order: s.color_order || "GRB",
    swap_white: s.swap_white || "none",
    fseq_mode: s.fseq_mode || "rgb_auto_white",
    reversed: !!s.reversed,
    start_channel: s.start_channel ?? 0,
    zones: (s.zones || []).map((z) => ({
      name: z.name || "Strip",
      start_led: z.start_led ?? 0,
      stop_led: z.stop_led ?? 50,
      power: z.power !== false,
      brightness: z.brightness ?? 255,
      reversed: !!z.reversed,
    })),
  }));
  if (!editingStrips.length) {
    editingStrips.push({ name: "", enabled: true, power: true, brightness: 255, pin: 16, count: 100, strip_type: "ws281x", color_order: "GRB", swap_white: "none", fseq_mode: "rgb_auto_white", reversed: false, start_channel: 0, zones: [] });
  }
  editorPreview = { active: false, ctrlId: c.id || "", stripIdx: -1, zoneIdx: -1 };
  updatePreviewBanner();
  renderStripsEditor();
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
  clearTimeout(previewTimer);
  previewTimer = setTimeout(async () => {
    try {
      await api(`/api/controllers/${editorPreview.ctrlId}/preview`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          active: true,
          strips: editingStrips,
          highlight_strip: editorPreview.stripIdx,
          highlight_zone: editorPreview.zoneIdx,
          duration_sec: 45.0,
        }),
      });
    } catch {
      // Ignore transient network blips while sliding
    }
  }, 45);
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

function recalcStripOffsets() {
  let cursor = 0;
  for (const s of editingStrips) {
    s.start_channel = cursor;
    if (s.enabled && s.count > 0) {
      cursor += s.count * stripTypeMeta(s.strip_type).ch;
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
  let xCursor = Math.max(1, +document.getElementById("ctrlStartCh").value || 1);

  wrap.innerHTML = editingStrips
    .map((s, i) => {
      const meta = stripTypeMeta(s.strip_type);
      const hasWhite = meta.ch > 3 || s.strip_type === "ws2812_wwa";
      const fseqBpp = meta.ch > 3 && s.fseq_mode !== "native" ? 3 : meta.ch;
      const xChCount = (s.count || 0) * fseqBpp;
      const ddpChCount = (s.count || 0) * meta.ch;
      const gpioXStart = xCursor;
      const gpioXEnd = gpioXStart + Math.max(0, xChCount - 1);
      if (s.enabled !== false && s.count > 0) xCursor += xChCount;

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
            <span class="muted">${s.count} LEDs · ${meta.short} · xLights Ch ${gpioXStart}–${gpioXEnd} (${xChCount} ch) / DDP ${ddpChCount} ch</span>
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
          <label class="checkbox-label" style="padding-top:18px;">
            <input type="checkbox" ${s.reversed ? "checked" : ""} onchange="updateStrip(${i}, 'reversed', this.checked)" />
            <span>Reversed</span>
          </label>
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
}

window.updateStrip = function (idx, field, val, rerender = false) {
  editingStrips[idx][field] = val;
  if (rerender) {
    recalcStripOffsets();
    renderStripsEditor();
  }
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
  const prevEnd = zones.length ? zones[zones.length - 1].stop_led : 0;
  const start = Math.min(prevEnd, Math.max(0, total - 1));
  const stop = zones.length ? total : Math.max(1, Math.floor(total / 2));
  zones.push({
    name: `Strip ${zones.length + 1}`,
    start_led: start,
    stop_led: Math.max(start + 1, stop),
    power: true,
    brightness: 255,
    reversed: false,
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
  if (editingStrips.length >= 8) return toast("Max 8 GPIO outputs per TetraNode");
  const defaultPins = [16, 2, 17, 18, 19, 21, 22, 23];
  const used = new Set(editingStrips.map((s) => s.pin));
  const nextPin = defaultPins.find((p) => !used.has(p)) ?? 17;
  editingStrips.push({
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
    reversed: false,
    start_channel: 0,
    zones: [],
  });
  recalcStripOffsets();
  renderStripsEditor();
});

document.getElementById("controllerForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  recalcStripOffsets();
  const id = document.getElementById("ctrlId").value || "";
  const existing = controllersCache.find((x) => x.config.id === id);
  const payload = {
    id,
    name: document.getElementById("ctrlName").value.trim(),
    ip: document.getElementById("ctrlIp").value.trim(),
    enabled: document.getElementById("ctrlEnabled").checked,
    brightness: existing ? (existing.config.brightness ?? 255) : 255,
    fseq_start_channel: +document.getElementById("ctrlStartCh").value || 1,
    max_brightness: +document.getElementById("ctrlMaxBri").value || 255,
    sync_interval_s: +document.getElementById("ctrlSyncInt").value || 60,
    strips: editingStrips,
  };
  try {
    const res = await api("/api/controllers?push=true", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    closeModal("controllerModal");
    await loadControllers();
    if (res.pushed) toast("Saved & pushed to TetraNode");
    else toast("Saved (TetraNode offline: " + (res.push_error || "unreachable") + ")");
  } catch (err) {
    toast("Save error: " + err.message);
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
  const fd = new FormData();
  fd.append("file", file);
  toast(`Pushing OTA to ${name}...`);
  try {
    await api(`/api/controllers/${id}/ota`, { method: "POST", body: fd });
    toast(`OTA succeeded for ${name} — rebooting`);
    setTimeout(loadControllers, 4500);
  } catch (err) {
    toast("OTA failed: " + err.message);
  }
  pendingOtaTarget = null;
  e.target.value = "";
});

document.getElementById("otaAllInput").addEventListener("change", async (e) => {
  const file = e.target.files[0];
  if (!file) return;
  const fd = new FormData();
  fd.append("file", file);
  toast("Pushing Fleet OTA to all online TetraNodes...");
  try {
    const res = await api("/api/controllers/ota-all", { method: "POST", body: fd });
    toast(`Fleet OTA complete: ${res.succeeded}/${res.total} updated`);
    setTimeout(loadControllers, 4500);
  } catch (err) {
    toast("Fleet OTA failed: " + err.message);
  }
  e.target.value = "";
});

document.getElementById("importXmlInput").addEventListener("change", async (e) => {
  const file = e.target.files[0];
  if (!file) return;
  const fd = new FormData();
  fd.append("file", file);
  try {
    const res = await api("/api/import/xlights-networks", { method: "POST", body: fd });
    toast(`Imported ${res.imported} nodes from xLights`);
    await loadControllers();
  } catch (err) {
    toast("Import failed: " + err.message);
  }
  e.target.value = "";
});

// ---------------- Shows & Files ----------------
function renderShows() {
  const shows = (appConfig && appConfig.shows) || [];

  // Home tab quick-play shows (only visible if shows exist)
  const homeSec = document.getElementById("homeShowsSection");
  const homeList = document.getElementById("homeShowsList");
  if (shows.length) {
    homeSec.classList.remove("hidden");
    homeList.innerHTML = shows
      .map(
        (s) => `
        <div class="quick-show-card">
          <strong>${esc(s.name)}</strong>
          <div class="btn-row">
            <button class="btn btn-primary btn-sm" onclick="playShow('${s.id}', false)">&#9654;</button>
            <button class="btn btn-sm" onclick="playShow('${s.id}', true)">&#128257;</button>
          </div>
        </div>`
      )
      .join("");
  } else {
    homeSec.classList.add("hidden");
  }

  // Shows & Media tab full list
  const list = document.getElementById("showsList");
  if (!shows.length) {
    list.innerHTML = `<div class="muted">No shows yet. Upload an xLights .fseq below, then click <strong>+ New Show</strong>.</div>`;
    return;
  }
  list.innerHTML = shows
    .map((s) => {
      const mBadge = s.media_file
        ? `<span class="badge ${s.media_type === "video" ? "badge-video" : "badge-ok"}">${s.media_type === "video" ? "HDMI Video" : "Audio"}: ${esc(s.media_file)}</span>`
        : `<span class="badge">Lights Only</span>`;
      const avMs = Math.round(Number(s.av_offset_ms) || 0);
      return `
        <div class="list-item">
          <div style="flex:1; min-width:220px;">
            <strong>${esc(s.name)}</strong>
            <div class="muted" style="margin-top:3px;">${esc(s.fseq_file)} ${mBadge}</div>
            <div class="show-av-inline">
              <span>A/V Delay:</span>
              <input id="showAvSlider-${esc(s.id)}" type="range" min="-1000" max="1000" step="5" value="${Math.max(-1000, Math.min(1000, avMs))}" oninput="onShowListAvInput('${esc(s.id)}', this.value)" />
              <strong id="showAvVal-${esc(s.id)}">${fmtSignedMs(avMs)}</strong>
              <button type="button" class="btn btn-sm btn-subtle" onclick="onShowListAvInput('${esc(s.id)}', 0)">0</button>
            </div>
          </div>
          <div class="btn-row">
            <button class="btn btn-primary btn-sm" onclick="playShow('${esc(s.id)}', false)">&#9654; Play</button>
            <button class="btn btn-sm" onclick="playShow('${esc(s.id)}', true)">&#128257; Loop</button>
            <button class="btn btn-sm" onclick="editShow('${esc(s.id)}')">Edit</button>
            <button class="btn btn-danger btn-sm" onclick="deleteShow('${esc(s.id)}')">Delete</button>
          </div>
        </div>`;
    })
    .join("");
}

function populateShowFseqSelect(selectedName = "") {
  const fSel = document.getElementById("showFseqSelect");
  const list = filesCache.fseq || [];
  if (list.length) {
    fSel.innerHTML = list
      .map(
        (f) =>
          `<option value="${esc(f.filename)}" ${f.filename === selectedName ? "selected" : ""}>${esc(f.filename)} (${f.duration_sec || "?"}s @ ${f.fps || "?"}fps)</option>`
      )
      .join("");
    if (selectedName && !list.some((f) => f.filename === selectedName)) {
      fSel.innerHTML = `<option value="${esc(selectedName)}" selected>${esc(selectedName)}</option>` + fSel.innerHTML;
    }
  } else if (selectedName) {
    fSel.innerHTML = `<option value="${esc(selectedName)}" selected>${esc(selectedName)}</option>`;
  } else {
    fSel.innerHTML = `<option value="">-- Upload a .fseq file first --</option>`;
  }
}

window.editShow = async function (showId) {
  const show = ((appConfig && appConfig.shows) || []).find((s) => s.id === showId);
  if (!show) return;
  await loadFiles();
  document.querySelector("#showModal h2").textContent = "Edit Show";
  document.getElementById("showId").value = show.id;
  document.getElementById("showName").value = show.name;
  document.getElementById("showAvOffset").value = Math.round(Number(show.av_offset_ms) || 0);

  populateShowFseqSelect(show.fseq_file);

  const mSel = document.getElementById("showMediaSelect");
  mSel.innerHTML =
    `<option value="">None (Lights only)</option>` +
    filesCache.media.map((m) => `<option value="${esc(m.filename)}" ${m.filename === show.media_file ? "selected" : ""}>[${m.media_type.toUpperCase()}] ${esc(m.filename)}</option>`).join("");

  document.getElementById("showModal").classList.remove("hidden");
};

window.playShow = async function (showId, loop) {
  try {
    await api("/api/playback/start", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ show_id: showId, loop }),
    });
    toast(loop ? "Show looping" : "Show started");
    pollStatus();
  } catch (e) {
    toast("Start failed: " + e.message);
  }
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
  document.getElementById("showAvOffset").value = "0";

  populateShowFseqSelect("");

  const mSel = document.getElementById("showMediaSelect");
  mSel.innerHTML =
    `<option value="">None (Lights only)</option>` +
    filesCache.media.map((m) => `<option value="${esc(m.filename)}">[${m.media_type.toUpperCase()}] ${esc(m.filename)}</option>`).join("");

  document.getElementById("showModal").classList.remove("hidden");
});

document.getElementById("showForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const fseq = document.getElementById("showFseqSelect").value;
  if (!fseq) return toast("Upload a .fseq file first");
  const media = document.getElementById("showMediaSelect").value || null;
  const mediaMeta = filesCache.media.find((m) => m.filename === media);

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

  const ml = document.getElementById("mediaList");
  ml.innerHTML = filesCache.media.length
    ? filesCache.media
        .map(
          (m, idx) => `
          <div class="list-item">
            <div style="flex:1; min-width:0; word-break:break-word;">
              <strong>${esc(m.filename)}</strong>
              <div class="muted"><span class="badge ${m.media_type === "video" ? "badge-video" : "badge-ok"}">${m.media_type.toUpperCase()}</span> ${fmtBytes(m.size_bytes)}</div>
            </div>
            <div class="btn-row">
              <button class="btn btn-sm" onclick="openEditFile('media', ${idx})">Edit</button>
              <button class="btn btn-danger btn-sm" onclick="deleteFileByIndex('media', ${idx})">Delete</button>
            </div>
          </div>`
        )
        .join("")
    : `<div class="muted">No audio or video files uploaded yet.</div>`;
}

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

// ---------------- PHILIPS HUE ENTERTAINMENT API ----------------
async function loadHueStatus() {
  try {
    hueState = await api("/api/hue/status");
    renderHueCard();
    renderHomeStrips();
  } catch {
    // Ignore transient errors
  }
}

function renderHueCard() {
  if (!hueState) return;
  const c = hueState.config || {};
  const st = hueState.status || {};
  const dot = document.getElementById("hueStatusDot");
  const badge = document.getElementById("hueStatusBadge");
  const sub = document.getElementById("hueStatusSub");
  const toggle = document.getElementById("hueEnabledToggle");
  const ipEl = document.getElementById("hueBridgeIp");
  const panel = document.getElementById("huePairedPanel");

  toggle.checked = !!c.enabled;
  if (!ipEl.matches(":focus") && c.bridge_ip) ipEl.value = c.bridge_ip;

  if (st.connected && st.mode === "native_idle") {
    dot.className = "status-dot on";
    badge.className = "badge badge-ok";
    badge.textContent = "NATIVE IDLE · Full Brightness";
    sub.textContent = `${c.area_name || c.area_id} · Native Hue CLIP v2 (0 Zigbee stream traffic · ${(st.native_updates_sent || 0).toLocaleString()} syncs) · Auto-switches to ${c.max_fps || 50} Hz DTLS for shows/effects`;
  } else if (st.connected) {
    dot.className = "status-dot on";
    badge.className = "badge badge-ok";
    badge.textContent = `STREAMING · ${c.max_fps || 50} Hz`;
    sub.textContent = `${c.area_name || c.area_id} · ${st.packets_sent.toLocaleString()} DTLS packets · Pre-fire ${c.latency_offset_ms} ms`;
  } else if (c.paired) {
    dot.className = "status-dot off";
    badge.className = c.enabled ? "badge badge-warn" : "badge";
    badge.textContent = c.enabled ? "CONNECTING" : "PAIRED";
    sub.textContent = st.last_error
      ? `Error: ${st.last_error}`
      : `Paired with ${c.bridge_ip}. Select an Entertainment Area and toggle streaming ON.`;
  } else {
    dot.className = "status-dot off";
    badge.className = "badge";
    badge.textContent = "NOT PAIRED";
    sub.textContent = "Discover or enter your Hue Bridge IP, press its physical link button, then click Pair.";
  }

  panel.classList.toggle("hidden", !c.paired);
  if (c.paired) {
    if (!document.getElementById("hueStartCh").matches(":focus")) {
      document.getElementById("hueStartCh").value = c.fseq_start_channel || 2601;
    }
    if (!document.getElementById("hueFseqMode").matches(":focus")) {
      document.getElementById("hueFseqMode").value = c.fseq_mode || "rgb_auto_white";
    }
    if (!document.getElementById("hueLatencyMs").matches(":focus")) {
      document.getElementById("hueLatencyMs").value = c.latency_offset_ms ?? 40;
    }
    if (!document.getElementById("hueMaxFps").matches(":focus")) {
      document.getElementById("hueMaxFps").value = c.max_fps || 50;
    }
    if (!document.getElementById("hueSmoothingMs").matches(":focus")) {
      document.getElementById("hueSmoothingMs").value = c.smoothing_ms ?? 35;
    }
    const nativeCb = document.getElementById("hueNativeStaticIdle");
    if (nativeCb && !nativeCb.matches(":focus")) {
      nativeCb.checked = c.native_static_idle !== false;
    }

    const sel = document.getElementById("hueAreaSelect");
    if (!hueAreasCache.length && c.area_id) {
      sel.innerHTML = `<option value="${esc(c.area_id)}">${esc(c.area_name || c.area_id)}</option>`;
    } else if (hueAreasCache.length) {
      sel.innerHTML =
        `<option value="">-- Select Entertainment Area --</option>` +
        hueAreasCache
          .map((a) => `<option value="${esc(a.id)}" ${a.id === c.area_id ? "selected" : ""}>${esc(a.name)} (${a.channels.length} bulbs)</option>`)
          .join("");
    }

    const startBase = c.fseq_start_channel || 2601;
    const chPerBulb = c.fseq_mode === "native" ? 5 : 3;
    const chList = document.getElementById("hueChannelsList");
    const chs = c.channels || [];
    chList.innerHTML = chs.length
      ? chs
          .map((ch, idx) => {
            const sCh = ch.fseq_start_channel > 0 ? ch.fseq_start_channel : startBase + idx * chPerBulb;
            return `<span class="strip-leaf ${!ch.power ? "leaf-off" : ""}"><span>${esc(ch.name)}</span><span class="strip-leaf-range">Ch ${sCh}–${sCh + chPerBulb - 1}</span></span>`;
          })
          .join("")
      : `<span class="muted">Select an Entertainment Area and click Save Hue Config to load bulbs.</span>`;
  }
}

document.getElementById("btnHueDiscover").addEventListener("click", async () => {
  toast("Searching for Hue Bridge...");
  try {
    const res = await api("/api/hue/discover", { method: "POST" });
    if (res.bridges && res.bridges.length) {
      document.getElementById("hueBridgeIp").value = res.bridges[0].ip;
      toast(`Found Hue Bridge at ${res.bridges[0].ip}`);
    } else {
      toast("No Hue Bridge found via cloud discovery — enter its LAN IP directly");
    }
  } catch (e) {
    toast("Discovery error: " + e.message);
  }
});

document.getElementById("btnHuePair").addEventListener("click", async () => {
  const bridge_ip = document.getElementById("hueBridgeIp").value.trim();
  if (!bridge_ip) return toast("Enter your Hue Bridge IP first");
  try {
    const res = await api("/api/hue/pair", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ bridge_ip }),
    });
    hueAreasCache = res.areas || [];
    toast("Paired with Hue Bridge!");
    await loadHueStatus();
  } catch (e) {
    toast("Pair failed: " + e.message);
  }
});

document.getElementById("btnHueRefreshAreas").addEventListener("click", async () => {
  try {
    const res = await api("/api/hue/areas");
    hueAreasCache = res.areas || [];
    renderHueCard();
    toast(`Loaded ${hueAreasCache.length} Entertainment Area(s)`);
  } catch (e) {
    toast("Refresh failed: " + e.message);
  }
});

document.getElementById("btnHueSave").addEventListener("click", saveHueConfig);
document.getElementById("hueEnabledToggle").addEventListener("change", saveHueConfig);
document.getElementById("hueNativeStaticIdle").addEventListener("change", saveHueConfig);

async function saveHueConfig() {
  const areaId = document.getElementById("hueAreaSelect").value || (hueState?.config?.area_id || "");
  const areaObj = hueAreasCache.find((a) => a.id === areaId);
  const existingChs = hueState?.config?.channels || [];

  let channels = existingChs;
  let areaName = hueState?.config?.area_name || "";
  if (areaObj) {
    areaName = areaObj.name;
    // Preserve power/brightness for matching channel_ids
    channels = areaObj.channels.map((ch) => {
      const prev = existingChs.find((x) => x.channel_id === ch.channel_id);
      return {
        channel_id: ch.channel_id,
        name: ch.name,
        power: prev ? prev.power : true,
        brightness: prev ? prev.brightness : 255,
        fseq_start_channel: prev ? prev.fseq_start_channel : 0,
      };
    });
  }

  try {
    await api("/api/hue/config", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        enabled: document.getElementById("hueEnabledToggle").checked,
        bridge_ip: document.getElementById("hueBridgeIp").value.trim() || undefined,
        area_id: areaId,
        area_name: areaName,
        fseq_start_channel: +document.getElementById("hueStartCh").value || 2601,
        fseq_mode: document.getElementById("hueFseqMode").value || "rgb_auto_white",
        latency_offset_ms: +document.getElementById("hueLatencyMs").value || 0,
        max_fps: Math.min(50, +document.getElementById("hueMaxFps").value || 50),
        smoothing_ms: Math.max(0, +document.getElementById("hueSmoothingMs").value || 0),
        native_static_idle: document.getElementById("hueNativeStaticIdle").checked,
        channels,
      }),
    });
    toast("Hue Entertainment config saved");
    await loadHueStatus();
  } catch (e) {
    toast("Hue save failed: " + e.message);
  }
}

// ---------------- Boot ----------------
(async function init() {
  await loadConfig();
  await loadControllers();
  await loadHueStatus();
  await loadFiles();
  await pollStatus();
  setInterval(pollStatus, 1000);
  setInterval(() => {
    if (document.getElementById("tab-nodes").classList.contains("active")) {
      loadControllers();
      loadHueStatus();
    }
  }, 3000);
})();
