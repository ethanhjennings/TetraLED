const STRIP_TYPES = [
  { id: "ws281x",      label: "WS281x (WS2812B/WS2811/WS2815)", short: "WS281x",         ch: 3 },
  { id: "fw1906",      label: "FW1906/WS2811 RGBCCT (6-ch)",     short: "FW1906 RGBCCT",  ch: 5 },
  { id: "ws2805",      label: "WS2805 RGBCCT (5-ch)",            short: "WS2805 RGBCCT",  ch: 5 },
  { id: "sk6812_rgbw", label: "SK6812/WS2814 RGBW (4-ch)",       short: "SK6812 RGBW",    ch: 4 },
  { id: "tm1814",      label: "TM1814 RGBW (4-ch)",              short: "TM1814 RGBW",    ch: 4 },
  { id: "ws2811_400k", label: "WS2811 400kHz (Legacy)",          short: "WS2811 400k",    ch: 3 },
  { id: "ws2812_wwa",  label: "WS2812 WWA (CW/WW/Amber)",        short: "WWA",            ch: 3 },
];

function stripTypeMeta(id) {
  return STRIP_TYPES.find((t) => t.id === id) || STRIP_TYPES[0];
}

let appConfig = null;
let filesCache = { fseq: [], media: [] };
let controllersCache = [];
let editingStrips = [];
let settingsTimer = null;
const stripBriTimers = {};

function toast(msg) {
  const el = document.getElementById("toast");
  el.textContent = msg;
  el.classList.remove("hidden");
  clearTimeout(el._t);
  el._t = setTimeout(() => el.classList.add("hidden"), 3000);
}

async function api(url, opts = {}) {
  const res = await fetch(url, opts);
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
  return data;
}

function fmtTime(sec) {
  sec = Math.max(0, Math.floor(sec || 0));
  const m = Math.floor(sec / 60);
  const s = sec % 60;
  return `${m}:${s.toString().padStart(2, "0")}`;
}

function fmtBytes(n) {
  if (!n) return "0 B";
  if (n < 1024) return `${n} B`;
  if (n < 1048576) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / 1048576).toFixed(1)} MB`;
}

function closeModal(id) {
  document.getElementById(id).classList.add("hidden");
}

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
  }, 120);
}

// ---------------- Tabs ----------------
document.querySelectorAll(".tab").forEach((btn) => {
  btn.addEventListener("click", () => {
    document.querySelectorAll(".tab").forEach((b) => b.classList.remove("active"));
    document.querySelectorAll(".tab-panel").forEach((p) => p.classList.remove("active"));
    btn.classList.add("active");
    document.getElementById("tab-" + btn.dataset.tab).classList.add("active");
    if (btn.dataset.tab === "controllers") loadControllers();
    if (btn.dataset.tab === "files") loadFiles();
  });
});

// ---------------- Config & Controls ----------------
async function loadConfig() {
  appConfig = await api("/api/config");
  syncControlsFromConfig();
  renderShows();
}

function syncControlsFromConfig() {
  if (!appConfig) return;
  document.getElementById("globalBriSlider").value = appConfig.global_brightness;
  document.getElementById("globalBriVal").textContent = appConfig.global_brightness;
  document.getElementById("lookaheadSlider").value = appConfig.lookahead_ms;
  document.getElementById("lookaheadVal").textContent = appConfig.lookahead_ms;
  document.getElementById("avOffsetSlider").value = appConfig.av_offset_ms;
  document.getElementById("avOffsetVal").textContent = appConfig.av_offset_ms;
  document.getElementById("volumeSlider").value = appConfig.volume;
  document.getElementById("volumeVal").textContent = appConfig.volume;
  document.getElementById("gammaSlider").value = appConfig.gamma;
  document.getElementById("gammaVal").textContent = Number(appConfig.gamma).toFixed(1);
  document.getElementById("hdmiVoSelect").value = appConfig.hdmi_video_output || "auto";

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
  document.getElementById("ambientFpsSlider").value = ww.fps || 40;
  document.getElementById("ambientFpsVal").textContent = ww.fps || 40;

  const [r, g, b] = appConfig.solid_color || [255, 190, 100];
  document.getElementById("solidColorPicker").value =
    "#" + [r, g, b].map((v) => v.toString(16).padStart(2, "0")).join("");

  updateIdleModeUi(appConfig.idle_mode);
}

function updateIdleModeUi(mode) {
  document.querySelectorAll("#idleModePills .pill").forEach((p) => {
    p.classList.toggle("active", p.dataset.mode === mode);
  });
  document.getElementById("warmWhiteControls").style.display =
    mode === "warm_white_shimmer" ? "grid" : "none";
  document.getElementById("testEffectControls").style.display =
    ["fast_chase", "sync_strobe", "chase_strobe"].includes(mode) ? "grid" : "none";
  document.getElementById("solidControls").style.display =
    mode === "solid" ? "grid" : "none";
}

function bindSlider(id, valId, formatter, buildPatch) {
  const el = document.getElementById(id);
  el.addEventListener("input", () => {
    document.getElementById(valId).textContent = formatter(el.value);
    scheduleSettingsPatch(buildPatch(el.value));
  });
}

bindSlider("globalBriSlider", "globalBriVal", (v) => v, (v) => ({ global_brightness: +v }));
bindSlider("lookaheadSlider", "lookaheadVal", (v) => v, (v) => ({ lookahead_ms: +v }));
bindSlider("avOffsetSlider", "avOffsetVal", (v) => v, (v) => ({ av_offset_ms: +v }));
bindSlider("volumeSlider", "volumeVal", (v) => v, (v) => ({ volume: +v }));
bindSlider("gammaSlider", "gammaVal", (v) => (+v).toFixed(1), (v) => ({ gamma: +v }));

bindSlider("wwBriSlider", "wwBriVal", (v) => v, (v) => ({ warm_white: { brightness: +v } }));
bindSlider("wwWarmthSlider", "wwWarmthVal", (v) => v + "%", (v) => ({ warm_white: { warmth: +v / 100 } }));
bindSlider("wwShimmerSlider", "wwShimmerVal", (v) => v + "%", (v) => ({ warm_white: { shimmer_amount: +v / 100 } }));
bindSlider("wwSpeedSlider", "wwSpeedVal", (v) => (+v / 100).toFixed(2) + "x", (v) => ({ warm_white: { shimmer_speed: +v / 100 } }));
bindSlider("testSpeedSlider", "testSpeedVal", (v) => (+v / 100).toFixed(2) + "x", (v) => ({ test_speed: +v / 100 }));
bindSlider("ambientFpsSlider", "ambientFpsVal", (v) => v, (v) => ({ warm_white: { fps: +v } }));

document.getElementById("hdmiVoSelect").addEventListener("change", (e) => {
  scheduleSettingsPatch({ hdmi_video_output: e.target.value });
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

// ---------------- Live Status Polling ----------------
async function pollStatus() {
  try {
    const st = await api("/api/status");
    const badge = document.getElementById("statusBadge");
    const mpvBadge = document.getElementById("mpvBadge");
    mpvBadge.textContent = st.mpv_available ? "mpv: ready (Audio + HDMI)" : "mpv: not installed";
    mpvBadge.className = "badge " + (st.mpv_available ? "badge-ok" : "badge-warn");

    const seek = document.getElementById("seekBar");
    const btnPause = document.getElementById("btnPause");
    const btnStop = document.getElementById("btnStop");

    if (st.mode === "show" && st.active_show) {
      badge.textContent = `PLAYING · ${st.active_show.name}`;
      document.getElementById("npTitle").textContent = st.active_show.name;
      const mediaTag = st.active_show.media_file
        ? `${st.active_show.media_type.toUpperCase()}: ${st.active_show.media_file}${st.media_synced ? " (PLL locked)" : ""}`
        : "Lights only";
      document.getElementById("npSub").textContent = `${st.active_show.fseq_file} · ${st.fps} FPS · ${mediaTag}`;
      seek.disabled = false;
      seek.max = Math.max(1, st.duration_sec);
      if (!seek.matches(":active")) seek.value = st.position_sec;
      document.getElementById("timeCur").textContent = fmtTime(st.position_sec);
      document.getElementById("timeDur").textContent = fmtTime(st.duration_sec);
      btnPause.disabled = false;
      btnPause.textContent = st.paused ? "Resume" : "Pause";
      btnPause.dataset.paused = st.paused ? "1" : "0";
      btnStop.disabled = false;
    } else {
      const label = (st.idle_mode || "warm_white_shimmer").replace(/_/g, " ");
      badge.textContent = `IDLE · ${label}`;
      document.getElementById("npTitle").textContent = `Idle · ${label}`;
      document.getElementById("npSub").textContent = `Lookahead ${st.lookahead_ms} ms · Sync replies: ${st.sync_requests}`;
      seek.disabled = true;
      seek.value = 0;
      document.getElementById("timeCur").textContent = "0:00";
      document.getElementById("timeDur").textContent = "0:00";
      btnPause.disabled = true;
      btnStop.disabled = true;
    }

    document.getElementById("statsInline").textContent =
      `${st.frames_sent.toLocaleString()} frames · ${st.packets_sent.toLocaleString()} DDP pkts`;
  } catch {
    document.getElementById("statusBadge").textContent = "Offline";
  }
}

document.getElementById("btnStop").addEventListener("click", stopShow);
document.getElementById("btnQuickStop").addEventListener("click", stopShow);
async function stopShow() {
  await api("/api/playback/stop", { method: "POST" });
  toast("Stopped show · Returned to ambient mode");
  pollStatus();
}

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

// ---------------- Shows ----------------
function renderShows() {
  const list = document.getElementById("showsList");
  const shows = (appConfig && appConfig.shows) || [];
  if (!shows.length) {
    list.innerHTML = `<div class="muted">No shows configured yet. Upload an xLights .fseq (and optional audio/video) in Files &amp; Media, then click <strong>+ New Show</strong>.</div>`;
    return;
  }
  list.innerHTML = shows
    .map((s) => {
      const mBadge =
        s.media_file
          ? `<span class="badge ${s.media_type === "video" ? "badge-video" : "badge-ok"}">${s.media_type === "video" ? "HDMI Video" : "Audio"}: ${s.media_file}</span>`
          : `<span class="badge">Lights Only</span>`;
      return `
        <div class="list-item">
          <div>
            <strong>${s.name}</strong>
            <div class="muted" style="margin-top:4px;">${s.fseq_file} ${mBadge}</div>
          </div>
          <div class="btn-row">
            <button class="btn btn-primary btn-sm" onclick="playShow('${s.id}', false)">&#9654; Play</button>
            <button class="btn btn-sm" onclick="playShow('${s.id}', true)">&#128257; Loop</button>
            <button class="btn btn-danger btn-sm" onclick="deleteShow('${s.id}')">Delete</button>
          </div>
        </div>
      `;
    })
    .join("");
}

window.playShow = async function (showId, loop) {
  try {
    await api("/api/playback/start", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ show_id: showId, loop }),
    });
    toast(loop ? "Show started (looping)" : "Show started");
    pollStatus();
  } catch (e) {
    toast("Start failed: " + e.message);
  }
};

window.deleteShow = async function (showId) {
  await api(`/api/shows/${showId}`, { method: "DELETE" });
  await loadConfig();
  toast("Show removed");
};

document.getElementById("btnNewShow").addEventListener("click", async () => {
  await loadFiles();
  document.getElementById("showId").value = "";
  document.getElementById("showName").value = "";
  document.getElementById("showAvOffset").value = "0";

  const fSel = document.getElementById("showFseqSelect");
  fSel.innerHTML = filesCache.fseq.length
    ? filesCache.fseq.map((f) => `<option value="${f.filename}">${f.filename} (${f.duration_sec || "?"}s @ ${f.fps || "?"}fps)</option>`).join("")
    : `<option value="">-- Upload a .fseq file first --</option>`;

  const mSel = document.getElementById("showMediaSelect");
  mSel.innerHTML =
    `<option value="">None (Lights only)</option>` +
    filesCache.media.map((m) => `<option value="${m.filename}">[${m.media_type.toUpperCase()}] ${m.filename}</option>`).join("");

  document.getElementById("showModal").classList.remove("hidden");
});

document.getElementById("showForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const fseq = document.getElementById("showFseqSelect").value;
  if (!fseq) return toast("Upload an .fseq file first");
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

// ---------------- Controllers & WLED-Style Multi-Strip Editor ----------------
async function loadControllers() {
  const data = await api("/api/controllers");
  controllersCache = data.controllers || [];
  renderControllers();
  renderMainStrips();
}

function renderMainStrips() {
  const wrap = document.getElementById("mainStripsPanel");
  if (!wrap) return;
  if (!controllersCache.length) {
    wrap.innerHTML = `<div class="muted">No TetraNodes connected yet.</div>`;
    return;
  }

  wrap.innerHTML = controllersCache
    .map((item) => {
      const c = item.config;
      const t = item.telemetry;
      const online = t && t.online;
      const totalLeds = item.total_leds || 0;
      const strips = c.strips || [];

      let totalCovered = 0;
      let totalZones = 0;
      const rows = [];

      strips.forEach((s, sIdx) => {
        if (!s.enabled || !s.count) return;
        const zones = s.zones || [];
        const gpioLabel = `GPIO ${s.pin}`;

        if (zones.length === 0) {
          totalCovered += s.count;
          totalZones += 1;
          const endIdx = Math.max(0, s.count - 1);
          const sPower = s.power !== false;
          const sBri = s.brightness ?? 255;
          const sName = s.name || (strips.length > 1 ? `DATA${sIdx + 1} (${gpioLabel})` : c.name);
          const isOff = !c.enabled || !sPower;
          rows.push(`
            <div class="zone-row ${isOff ? "zone-off" : ""}">
              <div class="zone-row-top">
                <div>
                  <div class="zone-row-title">${sName} <span class="badge">${gpioLabel}</span></div>
                  <div class="zone-row-meta">LEDs 0–${endIdx} (${s.count} LEDs · full output)</div>
                </div>
                <label class="power-switch sm" title="Toggle ${sName}">
                  <input type="checkbox" ${sPower ? "checked" : ""} onchange="toggleHwStripPower('${c.id}', ${sIdx}, '${sName}', this.checked)" />
                  <span class="power-slider"></span>
                </label>
              </div>
              <div class="zone-bri-row">
                <span>Bri <strong id="sbri-${c.id}-${sIdx}">${sBri}</strong></span>
                <input type="range" min="0" max="255" value="${sBri}" oninput="scheduleHwStripBri('${c.id}', ${sIdx}, +this.value)" />
              </div>
            </div>`);
        } else {
          const covered = new Set();
          zones.forEach((z, zIdx) => {
            const st = Math.max(0, Math.min(s.count, z.start_led));
            const en = Math.max(st, Math.min(s.count, z.stop_led));
            for (let p = st; p < en; p++) covered.add(p);
            const len = Math.max(0, z.stop_led - z.start_led);
            const endIdx = Math.max(z.start_led, z.stop_led - 1);
            const isOff = !c.enabled || s.power === false || !z.power;
            const zName = z.name || `Strip ${zIdx + 1}`;
            totalZones += 1;
            rows.push(`
              <div class="zone-row ${isOff ? "zone-off" : ""}">
                <div class="zone-row-top">
                  <div>
                    <div class="zone-row-title">${zName}${z.reversed ? " ↺" : ""} <span class="badge">${gpioLabel}</span></div>
                    <div class="zone-row-meta">LEDs ${z.start_led}–${endIdx} (${len} LEDs)</div>
                  </div>
                  <label class="power-switch sm" title="Toggle ${zName}">
                    <input type="checkbox" ${z.power ? "checked" : ""} onchange="toggleZonePower('${c.id}', ${sIdx}, ${zIdx}, '${zName}', this.checked)" />
                    <span class="power-slider"></span>
                  </label>
                </div>
                <div class="zone-bri-row">
                  <span>Bri <strong id="zbri-${c.id}-${sIdx}-${zIdx}">${z.brightness}</strong></span>
                  <input type="range" min="0" max="255" value="${z.brightness}" oninput="scheduleZoneBri('${c.id}', ${sIdx}, ${zIdx}, +this.value)" />
                </div>
              </div>`);
          });
          totalCovered += covered.size;
        }
      });

      const darkCount = Math.max(0, totalLeds - totalCovered);
      const coverageNote = darkCount > 0
        ? `${totalCovered}/${totalLeds} LEDs · ${darkCount} black`
        : `${totalLeds} LEDs · ${totalZones} ${totalZones === 1 ? "strip" : "strips"}`;

      return `
        <div class="node-strips-card ${!c.enabled ? "node-off" : ""}">
          <div class="node-strips-head">
            <div>
              <div class="ctrl-title">
                <span class="status-dot ${online ? "on" : "off"}"></span>
                ${c.name}
              </div>
              <div class="muted">${coverageNote}</div>
            </div>
            <div class="btn-row">
              <button class="btn btn-sm" onclick="openControllerEditor('${c.id}')">Edit Strips</button>
              <label class="power-switch sm" title="Node master power">
                <input type="checkbox" ${c.enabled ? "checked" : ""} onchange="toggleControllerPower('${c.id}', '${c.name}', this.checked)" />
                <span class="power-slider"></span>
              </label>
            </div>
          </div>
          <div class="node-strips-list">${rows.join("") || '<div class="muted">No strips configured</div>'}</div>
        </div>`;
    })
    .join("");
}

window.toggleHwStripPower = async function (ctrlId, stripIdx, name, power) {
  try {
    await api(`/api/controllers/${ctrlId}/strips/${stripIdx}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ power }),
    });
    toast(`${name} turned ${power ? "ON" : "OFF"}`);
    await loadControllers();
  } catch (e) {
    toast("Strip toggle failed: " + e.message);
    await loadControllers();
  }
};

window.scheduleHwStripBri = function (ctrlId, stripIdx, brightness) {
  const lbl = document.getElementById(`sbri-${ctrlId}-${stripIdx}`);
  if (lbl) lbl.textContent = brightness;
  const key = `s-${ctrlId}-${stripIdx}`;
  clearTimeout(stripBriTimers[key]);
  stripBriTimers[key] = setTimeout(async () => {
    try {
      await api(`/api/controllers/${ctrlId}/strips/${stripIdx}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ brightness }),
      });
    } catch (e) {
      toast("Brightness update failed: " + e.message);
    }
  }, 80);
};

window.toggleZonePower = async function (ctrlId, stripIdx, zoneIdx, name, power) {
  try {
    await api(`/api/controllers/${ctrlId}/strips/${stripIdx}/zones/${zoneIdx}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ power }),
    });
    toast(`${name} turned ${power ? "ON" : "OFF"}`);
    await loadControllers();
  } catch (e) {
    toast("Strip toggle failed: " + e.message);
    await loadControllers();
  }
};

window.scheduleZoneBri = function (ctrlId, stripIdx, zoneIdx, brightness) {
  const lbl = document.getElementById(`zbri-${ctrlId}-${stripIdx}-${zoneIdx}`);
  if (lbl) lbl.textContent = brightness;
  const key = `z-${ctrlId}-${stripIdx}-${zoneIdx}`;
  clearTimeout(stripBriTimers[key]);
  stripBriTimers[key] = setTimeout(async () => {
    try {
      await api(`/api/controllers/${ctrlId}/strips/${stripIdx}/zones/${zoneIdx}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ brightness }),
      });
    } catch (e) {
      toast("Brightness update failed: " + e.message);
    }
  }, 80);
};

function renderControllers() {
  const grid = document.getElementById("controllersGrid");
  if (!controllersCache.length) {
    grid.innerHTML = `<div class="muted">No TetraNode controllers found yet. Power on a TetraNode on the same Wi-Fi, or click <strong>+ Add Controller</strong>.</div>`;
    return;
  }

  grid.innerHTML = controllersCache
    .map((item) => {
      const c = item.config;
      const t = item.telemetry;
      const online = t && t.online;
      const rttMs = t ? (t.rtt_us / 1000).toFixed(2) + " ms" : "—";
      const skew = t ? t.skew_ppm.toFixed(1) + " ppm" : "—";
      const buf = t ? `${t.buf_depth}/${t.buf_cap} (${t.lead_ms}ms)` : "—";
      const drops = t ? `${t.dropped_late}/${t.dropped_full}` : "—";
      const rssi = t ? `${t.rssi} dBm` : "—";
      const syncBadge =
        online && t.synced
          ? `<span class="badge badge-ok">SYNC LOCKED</span>`
          : online
          ? `<span class="badge badge-warn">SYNCING</span>`
          : `<span class="badge">OFFLINE</span>`;

      const stripTags = (c.strips || [])
        .filter((s) => s.enabled)
        .map((s, idx) => {
          const meta = stripTypeMeta(s.strip_type || (s.rgbw ? "sk6812_rgbw" : "ws281x"));
          const swapTxt = s.swap_white === "ww_cw" ? " WW↔CW" : s.swap_white === "w_first" ? " W-first" : "";
          return `<span class="strip-tag">DATA${idx + 1}: GPIO ${s.pin} · ${s.count} ${meta.short} (${s.color_order}${swapTxt})${s.reversed ? " ↺" : ""}</span>`;
        })
        .join("");

      const zoneTags = (c.strips || [])
        .flatMap((s) => (s.zones || []).map((z) => ({ pin: s.pin, ...z })))
        .map((z) => `<span class="strip-tag" style="background:rgba(245,185,91,0.14);border-color:rgba(245,185,91,0.38);color:#ffd285;">${z.name} (GPIO ${z.pin} #${z.start_led}–${Math.max(z.start_led, z.stop_led - 1)})${!z.power ? " OFF" : ""}</span>`)
        .join("");

      const fwText = t && t.fw ? ` · FW v${t.fw}` : "";
      const isOff = !c.enabled;
      return `
        <div class="ctrl-card ${isOff ? "ctrl-off" : ""}">
          <div class="ctrl-head">
            <div>
              <div class="ctrl-title">
                <span class="status-dot ${online ? "on" : "off"}"></span>
                ${c.name}
                ${isOff ? '<span class="badge badge-err">OFF</span>' : ""}
              </div>
              <div class="muted">${c.ip}${fwText} · FSEQ Ch ${c.fseq_start_channel}–${c.fseq_start_channel + Math.max(0, item.total_channels - 1)} (${item.total_leds} LEDs)</div>
            </div>
            <div class="ctrl-head-right">
              <label class="power-switch" title="${isOff ? "Turn TetraNode ON" : "Turn TetraNode OFF"}">
                <input type="checkbox" ${c.enabled ? "checked" : ""} onchange="toggleControllerPower('${c.id}', '${c.name}', this.checked)" />
                <span class="power-slider"></span>
              </label>
              ${syncBadge}
            </div>
          </div>

          <div class="strip-tags">${stripTags || '<span class="muted">No strips enabled</span>'}${zoneTags}</div>

          <div class="telemetry-grid">
            <div><span>Clock RTT</span>${rttMs}</div>
            <div><span>Crystal Skew</span>${skew}</div>
            <div><span>Buffer / Lead</span>${buf}</div>
            <div><span>Wi-Fi RSSI</span>${rssi}</div>
            <div><span>Sync Interval</span>${c.sync_interval_s}s</div>
            <div><span>Drop Late/Full</span>${drops}</div>
          </div>

          <div class="btn-row">
            <button class="btn btn-sm" onclick="openControllerEditor('${c.id}')">Edit Strips</button>
            <button class="btn btn-sm" onclick="ctrlAction('${c.id}', 'identify')">Identify</button>
            <button class="btn btn-sm" onclick="startSingleOta('${c.id}', '${c.name}')">OTA</button>
            <button class="btn btn-sm" onclick="ctrlAction('${c.id}', 'resync')">Resync</button>
            <button class="btn btn-sm" onclick="ctrlAction('${c.id}', 'reboot')">Reboot</button>
            <span class="spacer"></span>
            <button class="btn btn-danger btn-sm" onclick="removeController('${c.id}')">Remove</button>
          </div>
        </div>
      `;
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
    toast(`Sent '${action}' to controller`);
  } catch (e) {
    toast(`Action failed: ${e.message}`);
  }
};

window.removeController = async function (id) {
  await api(`/api/controllers/${id}`, { method: "DELETE" });
  await loadControllers();
  toast("Controller removed");
};

document.getElementById("btnAddController").addEventListener("click", () => {
  openControllerEditor(null);
});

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
        strips: [{ name: "", enabled: true, power: true, brightness: 255, pin: 16, count: 300, strip_type: "ws281x", color_order: "GRB", swap_white: "none", fseq_mode: "rgb_auto_white", reversed: false, start_channel: 0, zones: [] }],
      };

  document.getElementById("ctrlModalTitle").textContent = found
    ? `Edit ${c.name} · LED Strips`
    : "Add Controller & LED Strips";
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
    count: s.count ?? 300,
    strip_type: s.strip_type || (s.rgbw ? "sk6812_rgbw" : "ws281x"),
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
    editingStrips.push({ name: "", enabled: true, power: true, brightness: 255, pin: 16, count: 300, strip_type: "ws281x", color_order: "GRB", swap_white: "none", fseq_mode: "rgb_auto_white", reversed: false, start_channel: 0, zones: [] });
  }
  renderStripsEditor();
  document.getElementById("controllerModal").classList.remove("hidden");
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
  renderStripsEditor();
};

window.updateStripZone = function (stripIdx, zoneIdx, field, val, rerender = false) {
  editingStrips[stripIdx].zones[zoneIdx][field] = val;
  if (rerender) renderStripsEditor();
};

window.removeStripZone = function (stripIdx, zoneIdx) {
  editingStrips[stripIdx].zones.splice(zoneIdx, 1);
  renderStripsEditor();
};

function recalcStripOffsets() {
  let cursor = 0;
  for (const s of editingStrips) {
    s.start_channel = cursor;
    if (s.enabled && s.count > 0) {
      cursor += s.count * stripTypeMeta(s.strip_type).ch;
    }
  }
}

function renderStripsEditor() {
  const wrap = document.getElementById("stripsEditor");
  const orders = ["GRB", "RGB", "BRG", "RBG", "GBR", "BGR"];
  wrap.innerHTML = editingStrips
    .map((s, i) => {
      const meta = stripTypeMeta(s.strip_type);
      const hasWhite = meta.ch > 3 || s.strip_type === "ws2812_wwa";
      const zones = s.zones || [];
      const maxEnd = Math.max(0, (s.count || 0) - 1);

      const zonesHtml = zones.length
        ? zones
            .map((z, zi) => {
              const len = Math.max(0, z.stop_led - z.start_led);
              const zEnd = Math.max(z.start_led, z.stop_led - 1);
              return `
              <div class="subzone-card">
                <div class="strip-subzones-head">
                  <strong style="color:var(--text);">Strip ${zi + 1}: LEDs ${z.start_led}–${zEnd} (${len} LEDs)</strong>
                  <button type="button" class="btn btn-danger btn-sm" onclick="removeStripZone(${i}, ${zi})">Remove</button>
                </div>
                <div class="strip-grid">
                  <label>
                    <span>Strip Name</span>
                    <input type="text" value="${z.name}" placeholder="Top Section" onchange="updateStripZone(${i}, ${zi}, 'name', this.value)" />
                  </label>
                  <label>
                    <span>Start LED (0-based)</span>
                    <input type="number" min="0" max="${maxEnd}" value="${z.start_led}" onchange="updateStripZone(${i}, ${zi}, 'start_led', +this.value, true)" />
                  </label>
                  <label>
                    <span>Stop LED (exclusive)</span>
                    <input type="number" min="1" max="${Math.max(1, s.count || 1)}" value="${z.stop_led}" onchange="updateStripZone(${i}, ${zi}, 'stop_led', +this.value, true)" />
                  </label>
                  <label>
                    <span>Brightness (0–255)</span>
                    <input type="number" min="0" max="255" value="${z.brightness}" onchange="updateStripZone(${i}, ${zi}, 'brightness', +this.value)" />
                  </label>
                  <label class="checkbox-label" style="padding-top:18px;">
                    <input type="checkbox" ${z.power ? "checked" : ""} onchange="updateStripZone(${i}, ${zi}, 'power', this.checked)" />
                    <span>Power On</span>
                  </label>
                  <label class="checkbox-label" style="padding-top:18px;">
                    <input type="checkbox" ${z.reversed ? "checked" : ""} onchange="updateStripZone(${i}, ${zi}, 'reversed', this.checked)" />
                    <span>Reversed</span>
                  </label>
                </div>
              </div>`;
            })
            .join("")
        : `<div class="muted" style="font-size:0.78rem;">Defaulting to 1 strip covering all ${s.count} LEDs (0–${maxEnd}) on GPIO ${s.pin}. Add strips below to split this output (uncovered pixels stay black).</div>`;

      return `
      <div class="strip-card" data-idx="${i}">
        <div class="strip-card-head">
          <strong>DATA${i + 1} · GPIO ${s.pin} · Local Ch ${s.start_channel}–${s.start_channel + Math.max(0, s.count * meta.ch - 1)} (${meta.ch} DDP ch/LED)</strong>
          <button type="button" class="btn btn-danger btn-sm" onclick="removeStrip(${i})" ${editingStrips.length <= 1 ? "disabled" : ""}>Remove Output</button>
        </div>
        <div class="strip-grid">
          <label>
            <span>Output Label (optional)</span>
            <input type="text" value="${s.name || ""}" placeholder="Tree Main / Star" onchange="updateStrip(${i}, 'name', this.value)" />
          </label>
          <label>
            <span>Strip Type</span>
            <select onchange="updateStrip(${i}, 'strip_type', this.value, true)">
              ${STRIP_TYPES.map((t) => `<option value="${t.id}" ${s.strip_type === t.id ? "selected" : ""}>${t.label}</option>`).join("")}
            </select>
          </label>
          <label>
            <span>GPIO Pin</span>
            <input type="number" min="0" max="48" value="${s.pin}" onchange="updateStrip(${i}, 'pin', +this.value, true)" />
          </label>
          <label>
            <span>LED / IC Count</span>
            <input type="number" min="0" max="2048" value="${s.count}" onchange="updateStrip(${i}, 'count', +this.value, true)" />
          </label>
          <label>
            <span>Color Order</span>
            <select onchange="updateStrip(${i}, 'color_order', this.value)">
              ${orders.map((o) => `<option value="${o}" ${s.color_order === o ? "selected" : ""}>${o}</option>`).join("")}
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
            <span>xLights .fseq Input</span>
            <select onchange="updateStrip(${i}, 'fseq_mode', this.value)">
              <option value="rgb_auto_white" ${s.fseq_mode === "rgb_auto_white" ? "selected" : ""}>3ch RGB + Auto White</option>
              <option value="rgb_only" ${s.fseq_mode === "rgb_only" ? "selected" : ""}>3ch RGB Only</option>
              <option value="native" ${s.fseq_mode === "native" ? "selected" : ""}>Native (${meta.ch}ch Direct)</option>
            </select>
          </label>` : ""}
          <label class="checkbox-label" style="padding-top:18px;">
            <input type="checkbox" ${s.reversed ? "checked" : ""} onchange="updateStrip(${i}, 'reversed', this.checked)" />
            <span>Reversed</span>
          </label>
        </div>

        <div class="strip-subzones">
          <div class="strip-subzones-head">
            <span>Strips on GPIO ${s.pin} (0–${maxEnd})</span>
            <button type="button" class="btn btn-sm" onclick="addStripZone(${i})">+ Add Strip</button>
          </div>
          ${zonesHtml}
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

document.getElementById("btnAddStrip").addEventListener("click", () => {
  if (editingStrips.length >= 8) return toast("Max 8 strips per TetraNode");
  const defaultPins = [16, 17, 18, 19, 21, 22, 23, 25];
  const used = new Set(editingStrips.map((s) => s.pin));
  const nextPin = defaultPins.find((p) => !used.has(p)) ?? 17;
  editingStrips.push({
    name: "",
    enabled: true,
    power: true,
    brightness: 255,
    pin: nextPin,
    count: 150,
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
  const existingCtrl = controllersCache.find((x) => x.config.id === document.getElementById("ctrlId").value);
  const payload = {
    id: document.getElementById("ctrlId").value || "",
    name: document.getElementById("ctrlName").value.trim(),
    ip: document.getElementById("ctrlIp").value.trim(),
    enabled: document.getElementById("ctrlEnabled").checked,
    brightness: existingCtrl ? (existingCtrl.config.brightness ?? 255) : 255,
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
    if (res.pushed) toast("Saved & pushed strip config to TetraNode!");
    else toast("Saved in TetraManager (TetraNode unreachable: " + (res.push_error || "offline") + ")");
  } catch (err) {
    toast("Save error: " + err.message);
  }
});

let pendingOtaTarget = null;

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
  toast(`Pushing OTA firmware to ${name}...`);
  try {
    await api(`/api/controllers/${id}/ota`, { method: "POST", body: fd });
    toast(`OTA succeeded for ${name}! Controller is rebooting...`);
    setTimeout(loadControllers, 4000);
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
  toast("Pushing OTA firmware to all online controllers...");
  try {
    const res = await api("/api/controllers/ota-all", { method: "POST", body: fd });
    toast(`Fleet OTA complete: ${res.succeeded}/${res.total} updated and rebooting`);
    setTimeout(loadControllers, 4000);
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
    toast(`Imported ${res.imported} controllers from xLights`);
    await loadControllers();
  } catch (err) {
    toast("Import failed: " + err.message);
  }
  e.target.value = "";
});

// ---------------- Files & Uploads ----------------
async function loadFiles() {
  filesCache = await api("/api/files");
  const fl = document.getElementById("fseqList");
  fl.innerHTML = filesCache.fseq.length
    ? filesCache.fseq
        .map(
          (f) => `
          <div class="list-item">
            <div>
              <strong>${f.filename}</strong>
              <div class="muted">${f.error ? f.error : `v${f.version} · ${f.duration_sec}s @ ${f.fps} FPS · ${f.channels} ch · ${f.compression} · ${fmtBytes(f.size_bytes)}`}</div>
            </div>
            <button class="btn btn-danger btn-sm" onclick="deleteFile('fseq', '${f.filename}')">Delete</button>
          </div>`
        )
        .join("")
    : `<div class="muted">No .fseq files uploaded yet.</div>`;

  const ml = document.getElementById("mediaList");
  ml.innerHTML = filesCache.media.length
    ? filesCache.media
        .map(
          (m) => `
          <div class="list-item">
            <div>
              <strong>${m.filename}</strong>
              <div class="muted"><span class="badge ${m.media_type === "video" ? "badge-video" : "badge-ok"}">${m.media_type.toUpperCase()}</span> ${fmtBytes(m.size_bytes)}</div>
            </div>
            <button class="btn btn-danger btn-sm" onclick="deleteFile('media', '${m.filename}')">Delete</button>
          </div>`
        )
        .join("")
    : `<div class="muted">No audio or video files uploaded yet.</div>`;
}

window.deleteFile = async function (kind, filename) {
  await api(`/api/files/${kind}/${encodeURIComponent(filename)}`, { method: "DELETE" });
  await loadFiles();
  toast("Deleted " + filename);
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

// ---------------- Boot ----------------
(async function init() {
  await loadConfig();
  await loadControllers();
  await loadFiles();
  await pollStatus();
  setInterval(pollStatus, 1000);
  setInterval(() => {
    if (document.getElementById("tab-controllers").classList.contains("active")) {
      loadControllers();
    }
  }, 3000);
})();
