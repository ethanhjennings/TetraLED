/* Philips Hue Bridge Entertainment API v2 Plugin UI (loaded dynamically when Hue plugin is enabled) */
(function () {
  const host = window.TetraPlugins;
  if (!host) return;

  let hueState = null;
  let hueAreasCache = [];
  let hueLightsCache = [];
  let settingsCardRoot = null;
  let nodesGroupRoot = null;
  let fadeSlotRoot = null;
  let wiredCard = false;
  let wiredFade = false;
  let diagPollTimer = null;
  let intervalSaveTimer = null;
  let hueSaveInFlight = false;
  let lastProbeReport = null;
  let probeBusy = false;

  const DIRTY_FIELD_IDS = [
    "hueBridgeIp",
    "hueAreaSelect",
    "hueStartCh",
    "hueFseqMode",
    "hueLatencyMs",
    "hueMaxFps",
    "hueSmoothingMs",
    "hueSliderGroupIntervalMs",
  ];

  function setInputIfClean(el, val) {
    if (!el || el.matches(":focus") || el.dataset.dirty === "1") return;
    el.value = val;
  }

  function readSliderGroupIntervalMs() {
    const rawStr = settingsCardRoot?.querySelector("#hueSliderGroupIntervalMs")?.value;
    const raw = rawStr === "" || rawStr == null ? NaN : Number(rawStr);
    const fallback = Number(hueState?.config?.slider_group_interval_ms ?? 1100);
    const base = Number.isFinite(raw) && raw > 0 ? raw : (Number.isFinite(fallback) ? fallback : 1100);
    return Math.max(250, Math.min(3000, Math.round(base)));
  }

  function clearDirtyIfUnchanged(snapshot) {
    if (!settingsCardRoot) return;
    for (const [id, expected] of Object.entries(snapshot)) {
      const el = settingsCardRoot.querySelector(`#${id}`);
      if (!el) continue;
      if (String(el.value) === String(expected)) {
        delete el.dataset.dirty;
      }
    }
  }

  function ensureSettingsPaneDom(mountEl) {
    if (!mountEl) return null;
    let el = mountEl.querySelector('[data-plugin-card="hue"]');
    if (!el) {
      el = document.createElement("div");
      el.className = "card";
      el.dataset.pluginCard = "hue";
      el.innerHTML = `
        <div class="node-head">
          <div>
            <div class="node-title-row">
              <span id="hueStatusDot" class="status-dot off"></span>
              <span>Philips Hue Bridge</span>
              <span id="hueStatusBadge" class="badge">NOT PAIRED</span>
              <span class="badge" style="font-size:0.65rem; opacity:0.8;">Plugin</span>
            </div>
            <div id="hueStatusSub" class="muted" style="margin-top:2px;">
              Entertainment Area bulbs stream via DTLS-UDP 2100 in shows &amp; effects; extra Hue lights outside the Entertainment Area are controlled via native CLIP v2 (Home, Groups &amp; Scenes only — never sequenced in shows).
            </div>
          </div>
          <label class="power-switch" title="Enable Philips Hue Bridge control">
            <input id="hueEnabledToggle" type="checkbox" />
            <span class="power-slider"></span>
          </label>
        </div>

        <div class="form-grid-3" style="margin-top:14px;">
          <label>
            <span>Hue Bridge IP</span>
            <input id="hueBridgeIp" type="text" placeholder="192.168.0.x" />
          </label>
          <div class="btn-row" style="align-items:flex-end; padding-bottom:1px;">
            <button type="button" id="btnHueDiscover" class="btn btn-sm">Discover</button>
            <button type="button" id="btnHuePair" class="btn btn-primary btn-sm">Press Link Button &amp; Pair</button>
          </div>
        </div>

        <div id="huePairedPanel" class="hidden" style="margin-top:14px; padding-top:14px; border-top:1px solid var(--border);">
          <div class="form-grid-3">
            <label>
              <span>Entertainment Area (Shows &amp; Sequencer)</span>
              <select id="hueAreaSelect"></select>
            </label>
            <label>
              <span>xLights Start Channel</span>
              <input id="hueStartCh" type="number" min="1" value="2601" />
            </label>
            <label>
              <span>xLights Channel Mode (WW/CW)</span>
              <select id="hueFseqMode">
                <option value="rgb_auto_white">3-ch RGB &rarr; Auto White (WW+CW)</option>
                <option value="rgb_only">3-ch RGB Only</option>
                <option value="native">5-ch RGBCCT Native (R,G,B,WW,CW)</option>
              </select>
            </label>
            <label>
              <span>Pre-Fire Sync Lead (ms)</span>
              <input id="hueLatencyMs" type="number" min="0" max="300" value="40" />
            </label>
            <label>
              <span>Max Hue Stream Rate (Hz)</span>
              <input id="hueMaxFps" type="number" min="5" max="50" value="50" />
            </label>
            <label>
              <span>Smoothing (ms &middot; 0=off, snaps on strobes)</span>
              <input id="hueSmoothingMs" type="number" min="0" max="200" value="35" />
            </label>
            <label title="Minimum interval between Zigbee groupcast updates while dragging a multi-Hue slider. 1000–1200 ms stays safely under the Hue Bridge's ~1/s broadcast limit for tighter lockstep; releasing always snaps immediately.">
              <span>Group Slider Interval (ms &middot; 1100=lockstep)</span>
              <input id="hueSliderGroupIntervalMs" type="number" min="250" max="3000" step="50" value="1100" />
            </label>
            <label style="display:flex; align-items:center; gap:8px; margin-top:6px;">
              <input id="hueNativeStaticIdle" type="checkbox" checked style="width:auto;" />
              <span>Native full-brightness mode during static idle</span>
            </label>
            <label style="display:flex; align-items:center; gap:8px; margin-top:6px;">
              <input id="hueIncludeExtraLights" type="checkbox" checked style="width:auto;" />
              <span>Include extra Hue lights outside Entertainment Area <span class="muted">(non-show)</span></span>
            </label>
            <div class="btn-row" style="align-items:flex-end; padding-bottom:1px;">
              <button type="button" id="btnHueRefreshAreas" class="btn btn-sm">Sync All Hue Lights</button>
              <button type="button" id="btnHueSyncZones" class="btn btn-sm btn-subtle" title="Create matching Hue Zones on the Bridge for multi-bulb TetraLED groups so sliders move all bulbs in one Zigbee packet">Sync Hue Zones</button>
              <button type="button" id="btnHueSave" class="btn btn-primary btn-sm">Save Hue Config</button>
            </div>
          </div>
          <div style="margin-top:12px; display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:8px;">
            <span class="muted" style="font-size:0.78rem;">Individual Hue bulbs are managed as Nodes under <strong>Settings &rarr; Node</strong>.</span>
            <button type="button" class="btn btn-sm btn-subtle" onclick="window.openSettingsSubtab && window.openSettingsSubtab('nodes')">Open Node &rarr;</button>
          </div>
          <div id="hueChannelsList" class="strip-leaf-list" style="margin-top:10px;"></div>

          <div id="hueDiagSection" style="margin-top:16px; padding-top:14px; border-top:1px solid var(--border);">
            <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:8px; margin-bottom:10px;">
              <div>
                <div style="font-weight:600; font-size:0.9rem;">Stream &amp; Network Congestion Diagnostics</div>
                <div class="muted" style="font-size:0.76rem;">
                  Isolates Pi DTLS timing &amp; queue underruns vs. LAN/Wi-Fi jitter vs. Hue Bridge / Zigbee RF.
                </div>
              </div>
              <div class="btn-row">
                <button type="button" id="btnHueResetDtls" class="btn btn-sm btn-subtle">Reset Counters</button>
                <button type="button" id="btnHueRunProbe" class="btn btn-primary btn-sm">Run Network &amp; Hue Probe</button>
              </div>
            </div>
            <div id="hueDtlsLiveGrid" style="display:grid; grid-template-columns:repeat(auto-fit, minmax(150px, 1fr)); gap:8px;"></div>
            <div id="hueProbeOutput" style="margin-top:10px;"></div>
          </div>
        </div>
      `;
      mountEl.appendChild(el);
      wiredCard = false;
    }
    settingsCardRoot = el;
    if (!wiredCard) wireCardEvents();
    return el;
  }

  function ensureFadeSettingDom(slotEl) {
    if (!slotEl) return;
    let el = slotEl.querySelector('[data-plugin-fade="hue"]');
    if (!el) {
      el = document.createElement("label");
      el.dataset.pluginFade = "hue";
      el.title = "Head-start given to Philips Hue before ESP32 LED strips begin on joint On/Off toggles (+ delays LEDs so Hue and LEDs trigger together; 0 = instant LEDs; - slows Hue).";
      el.innerHTML = `
        <span>Hue Trigger Head-Start (<strong id="hueTurnOnLeadVal">+120 ms</strong>)</span>
        <input id="hueTurnOnLeadSlider" type="range" min="-150" max="250" step="5" value="120" />
      `;
      slotEl.appendChild(el);
      wiredFade = false;
    }
    fadeSlotRoot = el;
    if (!wiredFade) {
      wiredFade = true;
      const sl = el.querySelector("#hueTurnOnLeadSlider");
      const valEl = el.querySelector("#hueTurnOnLeadVal");
      if (sl) {
        const fmtLead = (v) => (v > 0 ? `+${v} ms` : `${v} ms`);
        sl.addEventListener("input", (e) => {
          const v = Math.max(-150, Math.min(250, +e.target.value));
          if (valEl) valEl.textContent = fmtLead(v);
          host.scheduleSettingsPatch({ hue_turn_on_lead_ms: v }, true);
        });
        sl.addEventListener("change", (e) => {
          const v = Math.max(-150, Math.min(250, +e.target.value));
          host.scheduleSettingsPatch({ hue_turn_on_lead_ms: v }, false);
        });
      }
    }
    syncFadeSettingUi();
  }

  function syncFadeSettingUi() {
    if (!fadeSlotRoot) return;
    const cfg = host.getAppConfig();
    if (!cfg) return;
    const lead = Math.max(-150, Math.min(250, Math.round(Number(cfg.hue_turn_on_lead_ms ?? 120))));
    host.setSliderIfIdle(
      fadeSlotRoot.querySelector("#hueTurnOnLeadSlider"),
      lead,
      fadeSlotRoot.querySelector("#hueTurnOnLeadVal"),
      lead > 0 ? `+${lead} ms` : `${lead} ms`
    );
  }

  function wireCardEvents() {
    if (!settingsCardRoot) return;
    wiredCard = true;
    const spin = (btn, lbl, fn) =>
      host.withButtonSpinner ? host.withButtonSpinner(btn, lbl, fn) : fn(() => {});

    settingsCardRoot.querySelector("#btnHueDiscover")?.addEventListener("click", (ev) =>
      spin(ev.currentTarget, "Discovering…", async () => {
        try {
          const res = await host.api("/api/hue/discover", { method: "POST" });
          if (res.bridges && res.bridges.length) {
            settingsCardRoot.querySelector("#hueBridgeIp").value = res.bridges[0].ip;
            host.toast(`Found Hue Bridge at ${res.bridges[0].ip}`);
          } else {
            host.toast("No Hue Bridge found via cloud discovery — enter its LAN IP directly");
          }
        } catch (e) {
          host.toast("Discovery error: " + e.message);
        }
      })
    );

    settingsCardRoot.querySelector("#btnHuePair")?.addEventListener("click", async (ev) => {
      const bridge_ip = settingsCardRoot.querySelector("#hueBridgeIp").value.trim();
      if (!bridge_ip) return host.toast("Enter your Hue Bridge IP first");
      await spin(ev.currentTarget, "Pairing…", async () => {
        try {
          const res = await host.api("/api/hue/pair", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ bridge_ip }),
          });
          hueAreasCache = res.areas || [];
          hueLightsCache = res.lights || [];
          host.toast(`Paired with Hue Bridge! (${hueAreasCache.length} area(s), ${hueLightsCache.length} light(s))`);
          await loadState();
          host.refreshHomeViews();
        } catch (e) {
          host.toast("Pair failed: " + e.message);
        }
      });
    });

    for (const id of DIRTY_FIELD_IDS) {
      const el = settingsCardRoot.querySelector(`#${id}`);
      if (!el) continue;
      const markDirty = () => { el.dataset.dirty = "1"; };
      el.addEventListener("input", markDirty);
      el.addEventListener("change", markDirty);
    }

    const sgEl = settingsCardRoot.querySelector("#hueSliderGroupIntervalMs");
    if (sgEl) {
      sgEl.addEventListener("change", () => {
        if (intervalSaveTimer) window.clearTimeout(intervalSaveTimer);
        intervalSaveTimer = window.setTimeout(() => {
          intervalSaveTimer = null;
          saveHueIntervalOnly();
        }, 250);
      });
      sgEl.addEventListener("keydown", (e) => {
        if (e.key === "Enter") {
          e.preventDefault();
          if (intervalSaveTimer) {
            window.clearTimeout(intervalSaveTimer);
            intervalSaveTimer = null;
          }
          saveHueIntervalOnly();
        }
      });
    }

    settingsCardRoot.querySelector("#btnHueRefreshAreas")?.addEventListener("click", (ev) =>
      spin(ev.currentTarget, "Syncing lights…", () => syncAllHueLights(false))
    );
    settingsCardRoot.querySelector("#btnHueSyncZones")?.addEventListener("click", (ev) =>
      spin(ev.currentTarget, "Syncing zones…", () => syncHueZones())
    );
    settingsCardRoot.querySelector("#btnHueSave")?.addEventListener("click", (ev) =>
      spin(ev.currentTarget, "Saving…", () => saveHueConfig())
    );
    settingsCardRoot.querySelector("#hueEnabledToggle")?.addEventListener("change", saveHueConfig);
    settingsCardRoot.querySelector("#hueNativeStaticIdle")?.addEventListener("change", saveHueConfig);
    settingsCardRoot.querySelector("#hueIncludeExtraLights")?.addEventListener("change", async () => {
      const checked = settingsCardRoot.querySelector("#hueIncludeExtraLights").checked;
      await saveHueConfig();
      if (checked) await syncAllHueLights(false);
    });
    settingsCardRoot.querySelector("#btnHueRunProbe")?.addEventListener("click", runNetworkProbe);
    settingsCardRoot.querySelector("#btnHueResetDtls")?.addEventListener("click", (ev) =>
      spin(ev.currentTarget, "Resetting…", async () => {
        try {
          const res = await host.api("/api/hue/dtls-stats/reset", { method: "POST" });
          if (hueState && res?.status) hueState.status = res.status;
          renderDtlsDiagnostics();
          host.toast("Hue DTLS diagnostic counters reset");
        } catch (e) {
          host.toast("Reset failed: " + e.message);
        }
      })
    );
    ensureDiagPollTimer();
  }

  function ensureDiagPollTimer() {
    if (diagPollTimer) return;
    diagPollTimer = window.setInterval(() => {
      if (!settingsCardRoot || !settingsCardRoot.isConnected || settingsCardRoot.offsetParent === null) return;
      if (!hueState?.config?.enabled) return;
      if (hueState?.status?.mode !== "entertainment") return;
      loadState();
    }, 2000);
  }

  async function runNetworkProbe() {
    if (probeBusy || !settingsCardRoot) return;
    probeBusy = true;
    const btn = settingsCardRoot.querySelector("#btnHueRunProbe");
    const outEl = settingsCardRoot.querySelector("#hueProbeOutput");
    if (btn) {
      if (host.setButtonBusy) host.setButtonBusy(btn, true, "Probing (~1s)…");
      else {
        btn.disabled = true;
        btn.textContent = "Probing LAN & Hue (~1s)...";
      }
    }
    if (outEl) {
      outEl.innerHTML = `<div class="muted" style="font-size:0.8rem;">Running 20-packet concurrent latency probes to Router, Hue Bridge, and ESP32 nodes + reading Bridge Zigbee status...</div>`;
    }
    try {
      lastProbeReport = await host.api("/api/hue/network-probe", { method: "POST" });
      if (hueState && lastProbeReport?.dtls_stats && hueState.status) {
        hueState.status.dtls_stats = lastProbeReport.dtls_stats;
      }
      renderDtlsDiagnostics();
      renderProbeReport();
      host.toast("Network probe complete");
    } catch (e) {
      if (outEl) {
        outEl.innerHTML = `<div style="color:#ff8c9d; font-size:0.82rem;">Probe failed: ${host.esc(e.message || String(e))}</div>`;
      }
      host.toast("Network probe failed: " + e.message);
    } finally {
      probeBusy = false;
      if (btn) {
        if (host.setButtonBusy) host.setButtonBusy(btn, false);
        else {
          btn.disabled = false;
          btn.textContent = "Run Network & Hue Probe";
        }
      }
    }
  }

  function renderDtlsDiagnostics() {
    if (!settingsCardRoot || !hueState) return;
    const grid = settingsCardRoot.querySelector("#hueDtlsLiveGrid");
    if (!grid) return;
    const esc = host.esc;
    const st = hueState.status || {};
    const d = st.dtls_stats || {};
    const streaming = st.mode === "entertainment";

    const fmtMs = (v) => (v === null || v === undefined ? "—" : `${Number(v).toFixed(1)} ms`);
    const fmtSubMs = (v) => (v === null || v === undefined ? "—" : `${Number(v).toFixed(2)} ms`);
    const underruns = Number(d.queue_underruns || 0);
    const minMargin = d.queue_min_margin_ms;
    const marginWarn = streaming && minMargin !== null && minMargin !== undefined && Number(minMargin) < 8;
    const gapWarn = streaming && d.gap_max_ms !== null && d.gap_max_ms !== undefined && Number(d.gap_max_ms) > Math.max(38, (d.target_period_ms || 20) * 1.7);

    const tile = (label, val, sub, tone = "") => {
      const border = tone === "bad"
        ? "rgba(255,92,114,0.5)"
        : tone === "warn"
        ? "rgba(255,193,7,0.45)"
        : tone === "ok"
        ? "rgba(62,224,143,0.35)"
        : "var(--border)";
      const valColor = tone === "bad" ? "#ff8c9d" : tone === "warn" ? "#ffd166" : tone === "ok" ? "#6ff2b2" : "inherit";
      return `
        <div style="padding:8px 10px; border-radius:8px; background:rgba(255,255,255,0.03); border:1px solid ${border};">
          <div class="muted" style="font-size:0.7rem; text-transform:uppercase; letter-spacing:0.04em;">${esc(label)}</div>
          <div style="font-size:0.96rem; font-weight:600; margin-top:2px; color:${valColor};">${val}</div>
          <div class="muted" style="font-size:0.72rem; margin-top:2px;">${sub}</div>
        </div>
      `;
    };

    const rateVal = streaming ? `${Number(d.dtls_fps || 0).toFixed(1)} / ${d.target_fps || 40} Hz` : "Idle (CLIP v2)";
    const rateSub = streaming
      ? `Target ${d.target_period_ms || 20} ms · Smooth ${d.smoothing_ms ?? 0} ms`
      : "Start Breathing Test or a Show to stream DTLS";
    const gapVal = streaming && d.gap_avg_ms != null ? `${Number(d.gap_avg_ms).toFixed(1)} ms` : "—";
    const gapSub = streaming && d.gap_p99_ms != null
      ? `p99 ${fmtMs(d.gap_p99_ms)} · max ${fmtMs(d.gap_max_ms)}`
      : "Inter-packet TX cadence";
    const marginVal = streaming && d.queue_margin_ms != null ? `${Number(d.queue_margin_ms).toFixed(1)} ms` : "—";
    const marginSub = streaming
      ? `min ${fmtMs(minMargin)} · queued ${d.queue_depth ?? 0} frames`
      : `Lead offset ${d.latency_offset_ms ?? 60} ms`;
    const underVal = `${underruns}`;
    const underSub = `Dedup skips ${d.dedup_skips ?? 0} · Reconnects ${d.dtls_reconnects ?? 0}`;
    const sslVal = d.ssl_write_avg_ms != null ? fmtSubMs(d.ssl_write_avg_ms) : "—";
    const sslSub = d.ssl_write_max_ms != null ? `max ${fmtSubMs(d.ssl_write_max_ms)} (OpenSSL UDP)` : "DTLS syscall time";

    grid.innerHTML = [
      tile("DTLS TX Rate", esc(rateVal), esc(rateSub), streaming ? "ok" : ""),
      tile("TX Gap (Avg)", esc(gapVal), esc(gapSub), gapWarn ? "warn" : streaming && d.gap_avg_ms != null ? "ok" : ""),
      tile("Queue Headroom", esc(marginVal), esc(marginSub), marginWarn ? "warn" : streaming && d.queue_margin_ms != null ? "ok" : ""),
      tile("Queue Underruns", esc(underVal), esc(underSub), underruns > 0 ? "bad" : streaming ? "ok" : ""),
      tile("DTLS Send Time", esc(sslVal), esc(sslSub), ""),
    ].join("");
  }

  function renderProbeReport() {
    if (!settingsCardRoot || !lastProbeReport) return;
    const outEl = settingsCardRoot.querySelector("#hueProbeOutput");
    if (!outEl) return;
    const esc = host.esc;
    const r = lastProbeReport;
    const v = r.verdict || {};
    const bannerStyle = v.level === "error"
      ? "background:rgba(255,92,114,0.12); border:1px solid rgba(255,92,114,0.45); color:#ffb3be;"
      : v.level === "warn"
      ? "background:rgba(255,193,7,0.11); border:1px solid rgba(255,193,7,0.42); color:#ffe08a;"
      : "background:rgba(62,224,143,0.10); border:1px solid rgba(62,224,143,0.38); color:#8ff5c4;";

    const fmtPingRow = (label, p, extra = "") => {
      if (!p) return "";
      const loss = Number(p.loss_pct ?? 100);
      const lossColor = loss > 0 ? "#ff8c9d" : "#6ff2b2";
      const avg = p.avg_ms != null ? `${Number(p.avg_ms).toFixed(2)} ms` : "—";
      const mx = p.max_ms != null ? `${Number(p.max_ms).toFixed(2)} ms` : "—";
      const jit = p.jitter_ms != null ? `${Number(p.jitter_ms).toFixed(2)} ms` : "—";
      return `
        <tr style="border-top:1px solid var(--border);">
          <td style="padding:5px 8px; font-weight:500;">${esc(label)} <span class="muted" style="font-size:0.72rem;">${esc(p.ip || "")}</span></td>
          <td style="padding:5px 8px; color:${lossColor}; font-weight:600;">${loss.toFixed(1)}% <span class="muted" style="font-weight:400;">(${p.received ?? 0}/${p.sent ?? 0})</span></td>
          <td style="padding:5px 8px;">${esc(avg)}</td>
          <td style="padding:5px 8px;">${esc(mx)}</td>
          <td style="padding:5px 8px;">${esc(jit)}</td>
          <td style="padding:5px 8px; font-size:0.74rem;" class="muted">${extra}</td>
        </tr>
      `;
    };

    const rows = [];
    if (r.router_ping) rows.push(fmtPingRow("Router (Gateway)", r.router_ping, "Wired LAN"));
    if (r.bridge_ping) rows.push(fmtPingRow("Philips Hue Bridge", r.bridge_ping, r.bridge_rf?.clip_rtt_ms != null ? `CLIP v2 ${r.bridge_rf.clip_rtt_ms} ms` : "Wired LAN"));
    for (const ep of r.esp_pings || []) {
      const bits = [];
      if (ep.rssi != null) bits.push(`${ep.rssi} dBm`);
      if (ep.fps != null) bits.push(`${ep.fps} Hz`);
      if (ep.drops != null) bits.push(`${ep.drops} drops`);
      rows.push(fmtPingRow(ep.name || ep.id, ep, esc(bits.join(" · "))));
    }

    const rf = r.bridge_rf || {};
    const hostNet = r.host_net || {};
    const ifaceSummary = (hostNet.interfaces || [])
      .map((i) => `${i.name}: ${i.tx_dropped} TX drops / ${i.tx_errors} err`)
      .join(" · ") || "n/a";
    const zigbeeBits = rf.ok
      ? `Zigbee <strong>${esc((rf.zigbee_channel || "unknown").replace("channel_", "Ch "))}</strong> · Proxy: <strong>${esc(rf.stream_proxy_node || "Auto")}</strong> (${esc(rf.stream_proxy_mode || "auto")}) · Ent Bulbs Connected: <strong>${rf.ent_bulbs_connected}/${rf.ent_bulbs_total}</strong>${rf.unreachable_bulbs?.length ? ` · Offline Extra: ${esc(rf.unreachable_bulbs.join(", "))}` : ""}`
      : esc(rf.error || "Hue Bridge Zigbee status unavailable");

    const notes = [...(v.findings || []), ...(v.recommendations || [])];
    const notesHtml = notes.length
      ? `<ul style="margin:6px 0 0 18px; padding:0; font-size:0.78rem; line-height:1.45;">${notes.map((n) => `<li>${esc(n)}</li>`).join("")}</ul>`
      : "";

    outEl.innerHTML = `
      <div style="padding:10px 12px; border-radius:8px; ${bannerStyle} font-size:0.82rem;">
        <div style="font-weight:600;">${esc(v.headline || "Probe complete")}</div>
        ${notesHtml}
      </div>
      <div style="margin-top:8px; font-size:0.76rem; color:var(--muted); display:flex; flex-wrap:wrap; gap:10px;">
        <span>${zigbeeBits}</span>
        <span>Pi Load: <strong>${hostNet.load_1m ?? "—"}</strong> · NIC: <strong>${esc(ifaceSummary)}</strong></span>
      </div>
      ${rows.length ? `
        <div style="margin-top:8px; overflow-x:auto; border:1px solid var(--border); border-radius:8px;">
          <table style="width:100%; border-collapse:collapse; font-size:0.78rem; text-align:left;">
            <thead>
              <tr style="background:rgba(255,255,255,0.03); color:var(--muted);">
                <th style="padding:6px 8px;">Target</th>
                <th style="padding:6px 8px;">Loss</th>
                <th style="padding:6px 8px;">Avg</th>
                <th style="padding:6px 8px;">Max</th>
                <th style="padding:6px 8px;">Jitter</th>
                <th style="padding:6px 8px;">Notes</th>
              </tr>
            </thead>
            <tbody>${rows.join("")}</tbody>
          </table>
        </div>
      ` : ""}
    `;
  }

  async function syncAllHueLights(silent = false) {
    try {
      const res = await host.api("/api/hue/sync-lights", { method: "POST" });
      hueAreasCache = res.areas || [];
      hueLightsCache = res.lights || [];
      hueState = { config: res.config, status: res.status };
      renderCard();
      renderNodesList();
      host.refreshHomeViews();
      if (!silent) {
        host.toast(`Synced ${res.ent_count} Entertainment + ${res.extra_count} extra Hue light(s)`);
      }
    } catch (e) {
      host.toast("Hue sync failed: " + e.message);
    }
  }

  async function syncHueZones() {
    try {
      const res = await host.api("/api/hue/sync-zones", { method: "POST" });
      const parts = [];
      if (res.created?.length) parts.push(`created ${res.created.length}`);
      if (res.updated?.length) parts.push(`updated ${res.updated.length}`);
      if (res.reused?.length) parts.push(`reused ${res.reused.length}`);
      if (res.unchanged?.length) parts.push(`${res.unchanged.length} unchanged`);
      const summary = parts.length ? parts.join(", ") : "no multi-bulb groups needed";
      if (res.errors?.length) {
        host.toast(`Hue zones: ${summary} (${res.errors.length} error)`);
      } else {
        host.toast(`Hue zones synced: ${summary}`);
      }
    } catch (e) {
      host.toast("Hue zone sync failed: " + e.message);
    }
  }

  async function saveHueIntervalOnly() {
    if (!settingsCardRoot || hueSaveInFlight) return;
    const sgEl = settingsCardRoot.querySelector("#hueSliderGroupIntervalMs");
    if (!sgEl) return;
    const rawBefore = String(sgEl.value);
    const val = readSliderGroupIntervalMs();
    const curServer = Number(hueState?.config?.slider_group_interval_ms ?? 1100);
    if (val === curServer) {
      sgEl.value = val;
      delete sgEl.dataset.dirty;
      return;
    }
    hueSaveInFlight = true;
    try {
      const res = await host.api("/api/hue/config", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ slider_group_interval_ms: val }),
      });
      if (res && res.config) {
        _hueLoadSeq++;
        hueState = { config: res.config, status: res.status || hueState?.status || {} };
      }
      const savedVal = Number(res?.config?.slider_group_interval_ms ?? val);
      if (String(sgEl.value) === rawBefore || Number(sgEl.value) === val) {
        sgEl.value = savedVal;
        delete sgEl.dataset.dirty;
      }
      renderCard();
      host.toast(`Group slider interval saved (${savedVal} ms)`);
    } catch (e) {
      host.toast("Hue save failed: " + e.message);
    } finally {
      hueSaveInFlight = false;
    }
  }

  async function saveHueConfig() {
    if (!settingsCardRoot) return;
    if (intervalSaveTimer) {
      window.clearTimeout(intervalSaveTimer);
      intervalSaveTimer = null;
    }
    const selEl = settingsCardRoot.querySelector("#hueAreaSelect");
    const areaId = selEl ? selEl.value : (hueState?.config?.area_id || "");
    const areaObj = hueAreasCache.find((a) => a.id === areaId);
    const existingChs = hueState?.config?.channels || [];
    const includeExtra = settingsCardRoot.querySelector("#hueIncludeExtraLights")?.checked !== false;

    const existingEnt = existingChs.filter((x) => x.in_entertainment !== false);
    const existingExtra = existingChs.filter((x) => x.in_entertainment === false);

    let entChannels = areaId ? existingEnt : [];
    let areaName = areaId ? (hueState?.config?.area_name || "") : "";
    const usedLids = new Set();

    if (areaObj) {
      areaName = areaObj.name;
      entChannels = (areaObj.channels || []).map((ch) => {
        const lids = ch.light_ids || (ch.light_id ? [ch.light_id] : []);
        lids.forEach((l) => { if (l) usedLids.add(l); });
        const prev = (ch.light_id && existingChs.find((x) => x.light_id === ch.light_id))
          || existingEnt.find((x) => x.channel_id === ch.channel_id);
        return {
          channel_id: ch.channel_id,
          name: ch.name,
          power: prev ? prev.power : true,
          brightness: prev ? prev.brightness : 255,
          fseq_start_channel: prev && prev.in_entertainment !== false ? prev.fseq_start_channel : 0,
          effect: prev ? prev.effect || null : null,
          transition: prev ? prev.transition || null : null,
          private: prev ? !!prev.private : false,
          visibility: prev ? (prev.visibility || (prev.private ? "invisible" : "public")) : "public",
          disabled: prev ? !!prev.disabled : false,
          in_entertainment: true,
          light_id: ch.light_id || (prev?.light_id || ""),
          room_name: ch.room_name || (prev?.room_name || ""),
          supports_color: ch.supports_color !== false,
          supports_ct: ch.supports_ct !== false,
          supports_dimming: ch.supports_dimming !== false,
        };
      });
    } else {
      entChannels.forEach((c) => { if (c.light_id) usedLids.add(c.light_id); });
    }

    let extraChannels = [];
    if (includeExtra) {
      if (hueLightsCache.length) {
        const usedChIds = new Set(entChannels.map((c) => c.channel_id));
        const candidates = hueLightsCache.filter((li) => li.light_id && !usedLids.has(li.light_id));
        const matched = candidates.map((li) => {
          const prev = existingChs.find((x) => x.light_id && x.light_id === li.light_id)
            || existingExtra.find((x) => (x.name || "").trim().toLowerCase() === (li.name || "").trim().toLowerCase());
          let assignedId = null;
          if (prev && prev.in_entertainment === false && prev.channel_id >= 100 && prev.channel_id <= 255 && !usedChIds.has(prev.channel_id)) {
            assignedId = prev.channel_id;
            usedChIds.add(assignedId);
          }
          return { li, prev, assignedId };
        });
        let nextId = 100;
        for (const item of matched) {
          let cid = item.assignedId;
          if (cid === null) {
            while (usedChIds.has(nextId) && nextId <= 255) nextId++;
            if (nextId > 255) continue;
            cid = nextId++;
            usedChIds.add(cid);
          }
          const { li, prev } = item;
          extraChannels.push({
            channel_id: cid,
            name: li.name || `Hue Light ${cid}`,
            power: prev ? prev.power : !!li.on,
            brightness: prev ? prev.brightness : Math.max(1, Math.min(255, Number(li.brightness) || 255)),
            fseq_start_channel: 0,
            effect: prev ? prev.effect || null : null,
            transition: prev ? prev.transition || null : null,
            private: prev ? !!prev.private : false,
            visibility: prev ? (prev.visibility || (prev.private ? "invisible" : "public")) : "public",
            disabled: prev ? !!prev.disabled : false,
            show_behavior: prev ? prev.show_behavior || "global" : "global",
            in_entertainment: false,
            light_id: li.light_id,
            room_name: li.room_name || "",
            supports_color: li.supports_color !== false,
            supports_ct: li.supports_ct !== false,
            supports_dimming: li.supports_dimming !== false,
          });
        }
      } else {
        extraChannels = existingExtra.filter((c) => !c.light_id || !usedLids.has(c.light_id));
      }
    }

    const channels = sortHueChannels([...entChannels, ...extraChannels]);

    const snapshot = {};
    for (const id of DIRTY_FIELD_IDS) {
      const el = settingsCardRoot.querySelector(`#${id}`);
      if (el) snapshot[id] = String(el.value);
    }
    const sliderGroupIntervalMs = readSliderGroupIntervalMs();
    const startChRaw = +settingsCardRoot.querySelector("#hueStartCh").value || 2601;
    const fseqModeRaw = settingsCardRoot.querySelector("#hueFseqMode").value || "rgb_auto_white";
    const latencyRaw = +settingsCardRoot.querySelector("#hueLatencyMs").value || 0;
    const maxFpsRaw = Math.min(50, +settingsCardRoot.querySelector("#hueMaxFps").value || 40);
    const smoothingRaw = Math.max(0, +settingsCardRoot.querySelector("#hueSmoothingMs").value || 0);

    hueSaveInFlight = true;
    try {
      const res = await host.api("/api/hue/config", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          enabled: settingsCardRoot.querySelector("#hueEnabledToggle").checked,
          bridge_ip: settingsCardRoot.querySelector("#hueBridgeIp").value.trim() || undefined,
          area_id: areaId,
          area_name: areaName,
          fseq_start_channel: startChRaw,
          fseq_mode: fseqModeRaw,
          latency_offset_ms: latencyRaw,
          max_fps: maxFpsRaw,
          smoothing_ms: smoothingRaw,
          slider_group_interval_ms: sliderGroupIntervalMs,
          native_static_idle: settingsCardRoot.querySelector("#hueNativeStaticIdle").checked,
          include_extra_lights: includeExtra,
          channels,
        }),
      });
      if (res && res.config) {
        _hueLoadSeq++;
        hueState = { config: res.config, status: res.status || hueState?.status || {} };
        clearDirtyIfUnchanged(snapshot);
        renderCard();
        renderNodesList();
      } else {
        clearDirtyIfUnchanged(snapshot);
        await loadState();
      }
      host.toast("Hue config saved");
      host.refreshHomeViews();
    } catch (e) {
      host.toast("Hue save failed: " + e.message);
    } finally {
      hueSaveInFlight = false;
    }
  }

  function renderCard() {
    if (!settingsCardRoot || !hueState) return;
    const esc = host.esc;
    const c = hueState.config || {};
    const st = hueState.status || {};
    const dot = settingsCardRoot.querySelector("#hueStatusDot");
    const badge = settingsCardRoot.querySelector("#hueStatusBadge");
    const sub = settingsCardRoot.querySelector("#hueStatusSub");
    const toggle = settingsCardRoot.querySelector("#hueEnabledToggle");
    const ipEl = settingsCardRoot.querySelector("#hueBridgeIp");
    const panel = settingsCardRoot.querySelector("#huePairedPanel");
    if (!dot || !badge) return;

    toggle.checked = !!c.enabled;
    if (c.bridge_ip) setInputIfClean(ipEl, c.bridge_ip);

    const chsAll = c.channels || [];
    const entChs = chsAll.filter((ch) => ch.in_entertainment !== false);
    const extraChs = chsAll.filter((ch) => ch.in_entertainment === false);
    const extraSummary = extraChs.length ? ` + ${extraChs.length} extra CLIP v2 light(s)` : "";

    if (st.connected && st.mode === "native_only") {
      dot.className = "status-dot on";
      badge.className = "badge badge-ok";
      badge.textContent = "NATIVE CLIP v2 · Extra Only";
      sub.textContent = `${extraChs.length} extra Hue light(s) via native CLIP v2 (${(st.native_updates_sent || 0).toLocaleString()} syncs) · Excluded from shows & Sequencer`;
    } else if (st.connected && st.mode === "native_idle") {
      dot.className = "status-dot on";
      badge.className = "badge badge-ok";
      badge.textContent = "NATIVE IDLE · Full Brightness";
      sub.textContent = `${c.area_name || c.area_id} (${entChs.length} show bulbs${extraSummary}) · Native Hue CLIP v2 (${(st.native_updates_sent || 0).toLocaleString()} syncs) · Auto-switches show bulbs to ${c.max_fps || 40} Hz DTLS`;
    } else if (st.connected) {
      dot.className = "status-dot on";
      badge.className = "badge badge-ok";
      badge.textContent = `STREAMING · ${c.max_fps || 40} Hz`;
      sub.textContent = `${c.area_name || c.area_id} (${entChs.length} show bulbs${extraSummary}) · ${(st.packets_sent || 0).toLocaleString()} DTLS packets · Pre-fire ${c.latency_offset_ms} ms`;
    } else if (c.paired) {
      dot.className = "status-dot off";
      badge.className = c.enabled ? "badge badge-warn" : "badge";
      badge.textContent = c.enabled ? "CONNECTING" : "PAIRED";
      sub.textContent = st.last_error
        ? `Error: ${st.last_error}`
        : `Paired with ${c.bridge_ip}. Click Sync All Hue Lights and toggle Hue ON.`;
    } else {
      dot.className = "status-dot off";
      badge.className = "badge";
      badge.textContent = "NOT PAIRED";
      sub.textContent = "Discover or enter your Hue Bridge IP, press its physical link button, then click Pair.";
    }

    panel.classList.toggle("hidden", !c.paired);
    if (c.paired) {
      const startChEl = settingsCardRoot.querySelector("#hueStartCh");
      const modeEl = settingsCardRoot.querySelector("#hueFseqMode");
      const latEl = settingsCardRoot.querySelector("#hueLatencyMs");
      const fpsEl = settingsCardRoot.querySelector("#hueMaxFps");
      const smEl = settingsCardRoot.querySelector("#hueSmoothingMs");
      const sgEl = settingsCardRoot.querySelector("#hueSliderGroupIntervalMs");
      const nativeCb = settingsCardRoot.querySelector("#hueNativeStaticIdle");
      const extraCb = settingsCardRoot.querySelector("#hueIncludeExtraLights");

      setInputIfClean(startChEl, c.fseq_start_channel || 2601);
      setInputIfClean(modeEl, c.fseq_mode || "rgb_auto_white");
      setInputIfClean(latEl, c.latency_offset_ms ?? 40);
      setInputIfClean(fpsEl, c.max_fps || 40);
      setInputIfClean(smEl, c.smoothing_ms ?? 35);
      setInputIfClean(sgEl, c.slider_group_interval_ms ?? 1100);
      if (nativeCb && !nativeCb.matches(":focus")) nativeCb.checked = c.native_static_idle !== false;
      if (extraCb && !extraCb.matches(":focus")) extraCb.checked = c.include_extra_lights !== false;

      const sel = settingsCardRoot.querySelector("#hueAreaSelect");
      if (sel && !sel.matches(":focus") && sel.dataset.dirty !== "1") {
        if (!hueAreasCache.length && c.area_id) {
          sel.innerHTML = `<option value="${esc(c.area_id)}">${esc(c.area_name || c.area_id)}</option><option value="">-- None (Extra Lights Only) --</option>`;
        } else if (hueAreasCache.length) {
          sel.innerHTML =
            `<option value="">-- None (Extra Lights Only · No Shows) --</option>` +
            hueAreasCache
              .map((a) => `<option value="${esc(a.id)}" ${a.id === c.area_id ? "selected" : ""}>${esc(a.name)} (${a.channels.length} bulbs)</option>`)
              .join("");
        } else {
          sel.innerHTML = `<option value="">-- Click Sync All Hue Lights --</option>`;
        }
      }

      const startBase = c.fseq_start_channel || 2601;
      const chPerBulb = c.fseq_mode === "native" ? 5 : 3;
      const chList = settingsCardRoot.querySelector("#hueChannelsList");
      if (!chsAll.length) {
        chList.innerHTML = `<span class="muted">Click Sync All Hue Lights to load your Entertainment Area and extra Bridge lights.</span>`;
      } else {
        const htmlParts = [];
        if (entChs.length) {
          htmlParts.push(`<div class="hue-ch-group-label">Entertainment Area · Sequenceable in Shows (${entChs.length})</div>`);
          entChs.forEach((ch, idx) => {
            const sCh = ch.fseq_start_channel > 0 ? ch.fseq_start_channel : startBase + idx * chPerBulb;
            htmlParts.push(
              `<span class="strip-leaf ${!ch.power ? "leaf-off" : ""}"><span>${esc(ch.name)}</span>${(ch.visibility === "invisible" || (ch.private && !ch.visibility)) ? `<span class="badge badge-invisible">Invisible</span>` : ch.visibility === "private" ? `<span class="badge badge-private">Private</span>` : ""}<span class="strip-leaf-range">Ch ${sCh}–${sCh + chPerBulb - 1}</span></span>`
            );
          });
        }
        if (extraChs.length) {
          htmlParts.push(`<div class="hue-ch-group-label">Extra Bridge Lights · Home / Groups / Scenes Only · Not Sequenced (${extraChs.length})</div>`);
          extraChs.forEach((ch) => {
            const roomBit = ch.room_name ? `${esc(ch.room_name)} · ` : "";
            const capBit = ch.supports_color === false ? (ch.supports_ct === false ? "Dim" : "White") : "Color";
            htmlParts.push(
              `<span class="strip-leaf ${!ch.power ? "leaf-off" : ""}"><span>${esc(ch.name)}</span>${(ch.visibility === "invisible" || (ch.private && !ch.visibility)) ? `<span class="badge badge-invisible">Invisible</span>` : ch.visibility === "private" ? `<span class="badge badge-private">Private</span>` : ""}<span class="badge badge-nonshow">Non-Show</span><span class="strip-leaf-range">${roomBit}${capBit} · CLIP v2</span></span>`
            );
          });
        }
        chList.innerHTML = htmlParts.join("");
      }
      renderDtlsDiagnostics();
      if (lastProbeReport) renderProbeReport();
    }
  }

  function sortHueChannels(list) {
    return [...(list || [])].sort((a, b) => {
      const aEnt = a.in_entertainment !== false;
      const bEnt = b.in_entertainment !== false;
      if (aEnt !== bEnt) return aEnt ? -1 : 1;
      if (aEnt) return (Number(a.channel_id) || 0) - (Number(b.channel_id) || 0);
      const roomCmp = String(a.room_name || "").toLowerCase().localeCompare(String(b.room_name || "").toLowerCase());
      if (roomCmp !== 0) return roomCmp;
      const nameCmp = String(a.name || "").toLowerCase().localeCompare(String(b.name || "").toLowerCase());
      if (nameCmp !== 0) return nameCmp;
      return (Number(a.channel_id) || 0) - (Number(b.channel_id) || 0);
    });
  }

  let _hueLoadSeq = 0;
  let _lastHueNodesHtml = "";

  /* Render individual Hue bulbs as first-class Node cards inside Settings -> Node Settings */
  function renderNodesList(mountEl) {
    if (mountEl) {
      let wrap = mountEl.querySelector('[data-plugin-nodes="hue"]');
      if (!wrap) {
        wrap = document.createElement("div");
        wrap.dataset.pluginNodes = "hue";
        wrap.style.marginTop = "18px";
        mountEl.appendChild(wrap);
      }
      nodesGroupRoot = wrap;
    }
    if (!nodesGroupRoot) return;
    const esc = host.esc;
    const c = hueState?.config || {};
    const st = hueState?.status || {};
    const chs = sortHueChannels(c.channels || []);
    const entOnline = !!st.connected;
    const extraOnline = !!(st.extra_connected || st.connected);
    const startBase = c.fseq_start_channel || 2601;
    const chPerBulb = c.fseq_mode === "native" ? 5 : 3;

    let entSeqIdx = 0;
    const cardsHtml = chs.length
      ? chs
          .map((ch) => {
            const isEnt = ch.in_entertainment !== false;
            const online = isEnt ? entOnline : extraOnline;
            const sCh = isEnt
              ? (ch.fseq_start_channel > 0 ? ch.fseq_start_channel : startBase + entSeqIdx * chPerBulb)
              : 0;
            if (isEnt) entSeqIdx++;
            const capBit = ch.supports_color === false ? (ch.supports_ct === false ? "Dim" : "White") : "Color";
            const metaLine = isEnt
              ? `Entertainment Area · ${esc(c.area_name || "Show-Synced")} · xLights Ch ${sCh}–${sCh + chPerBulb - 1} · ${capBit}`
              : `${ch.room_name ? esc(ch.room_name) + " · " : ""}Extra Bridge Light · CLIP v2 · ${capBit}`;
            const modeBadge = isEnt
              ? `<span class="badge badge-ok" style="font-size:0.68rem;">50Hz Show</span>`
              : `<span class="badge badge-nonshow">Non-Show</span>`;
            const curVis = ch.visibility || (ch.private ? "invisible" : "public");
            const privBadge = curVis === "invisible"
              ? `<span class="badge badge-invisible">Invisible</span>`
              : curVis === "private"
              ? `<span class="badge badge-private">Private</span>`
              : "";
            const isDis = !!ch.disabled;
            const disBadge = isDis ? `<span class="badge badge-disabled" title="Disabled — locked off">Disabled</span>` : "";
            const lid = `hue:${ch.channel_id}`;
            const curBeh = ch.show_behavior || "global";
            const showBehSelect = !isEnt
              ? `<select class="btn btn-sm" style="width:auto; padding:3px 7px; font-size:0.74rem;" title="How this static Hue light behaves during show playback" onchange="window._hueNodeSetShowBehavior(${ch.channel_id}, this.value)">
                  <option value="global" ${curBeh === "global" ? "selected" : ""}>Show: Global</option>
                  <option value="turn_off" ${curBeh === "turn_off" ? "selected" : ""}>Show: Turn Off</option>
                  <option value="dim" ${curBeh === "dim" ? "selected" : ""}>Show: Dim</option>
                  <option value="keep" ${curBeh === "keep" ? "selected" : ""}>Show: Keep</option>
                </select>`
              : "";
            return `
              <div class="card node-card ${ch.private ? "is-private-node" : ""}" style="padding:14px 16px;">
                <div class="node-head">
                  <div style="min-width:0;">
                    <div class="node-title-row">
                      <span class="status-dot ${online ? "on" : "off"}"></span>
                      <span>${esc(ch.name)}</span>
                      <span class="badge" style="font-size:0.68rem; background:rgba(56,228,255,0.12); color:var(--cyan);">Philips Hue</span>
                      ${modeBadge}
                      ${disBadge}
                      ${privBadge}
                    </div>
                    <div class="muted" style="font-size:0.78rem; margin-top:3px;">${metaLine} &middot; Brightness ${host.pct(ch.brightness ?? 255)}</div>
                  </div>
                  <div class="btn-row" style="align-items:center;">
                    ${showBehSelect}
                    <select class="btn btn-sm" style="width:auto; padding:3px 7px; font-size:0.74rem;" title="Guest Mode visibility" onchange="window._hueNodeSetVisibility(${ch.channel_id}, this.value)">
                      <option value="public" ${curVis === "public" ? "selected" : ""}>Public</option>
                      <option value="private" ${curVis === "private" ? "selected" : ""}>Private</option>
                      <option value="invisible" ${curVis === "invisible" ? "selected" : ""}>Invisible</option>
                    </select>
                    <button type="button" class="btn btn-sm" onclick="window._hueNodeRename(${ch.channel_id}, this.dataset.cur)" data-cur="${esc(ch.name)}">Rename</button>
                    <button type="button" class="btn btn-sm" data-lid="${esc(lid)}" onclick="openLightEffectEditor(this.dataset.lid)">Effect &amp; Fade</button>
                    <label class="power-switch" title="${isDis ? "Disabled — re-enable in Effect &amp; Fade → Settings" : "Power on/off"}">
                      <input type="checkbox" ${!isDis && ch.power !== false ? "checked" : ""} ${isDis ? "disabled" : ""} onchange="window._hueNodeToggle(${ch.channel_id}, this.checked)" />
                      <span class="power-slider"></span>
                    </label>
                  </div>
                </div>
              </div>`;
          })
          .join("")
      : `<div class="card"><div class="muted">No Philips Hue bulbs synced yet. Open <strong>Settings &rarr; Philips Hue</strong> to pair your bridge and sync lights.</div></div>`;

    const nextHtml = `
      <div class="section-head" style="margin-bottom:10px;">
        <div>
          <h3 style="margin:0; font-size:0.98rem;">Philips Hue Nodes <span class="badge" style="margin-left:6px;">${chs.length}</span></h3>
          <div class="muted" style="font-size:0.78rem;">Individual Hue bulbs managed as Nodes (Bridge: ${esc(c.bridge_ip || "Not paired")}${c.enabled ? "" : " · Bridge paused"}).</div>
        </div>
        <div class="btn-row">
          <button type="button" class="btn btn-sm" onclick="window._hueNodeSync()">Sync Hue Lights</button>
          <button type="button" class="btn btn-sm btn-subtle" onclick="window.openSettingsSubtab && window.openSettingsSubtab('plugin:hue')">Hue Bridge Settings &rarr;</button>
        </div>
      </div>
      <div class="nodes-tree">${cardsHtml}</div>
    `;
    if (nextHtml !== _lastHueNodesHtml) {
      _lastHueNodesHtml = nextHtml;
      nodesGroupRoot.innerHTML = nextHtml;
    }
  }

  window._hueNodeSync = () => syncAllHueLights(false);
  window._hueNodeToggle = async (channelId, desired) => {
    try {
      await host.api(`/api/hue/channels/${channelId}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ power: !!desired }),
      });
      await loadState();
      host.refreshHomeViews();
    } catch (e) {
      host.toast("Hue toggle failed: " + e.message);
    }
  };
  window._hueNodeSetVisibility = async (channelId, vis) => {
    try {
      await host.api(`/api/hue/channels/${channelId}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ visibility: vis, private: vis !== "public" }),
      });
      await loadState();
      host.refreshHomeViews();
      const lbl = vis === "invisible" ? "Invisible (admin only)" : vis === "private" ? "Private (read-only for guests)" : "Public";
      host.toast(`Hue bulb set to ${lbl}`);
    } catch (e) {
      host.toast("Update visibility failed: " + e.message);
    }
  };
  window._hueNodeSetPrivate = (channelId, priv) => window._hueNodeSetVisibility(channelId, priv ? "invisible" : "public");
  window._hueNodeSetShowBehavior = async (channelId, behavior) => {
    try {
      await host.api(`/api/hue/channels/${channelId}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ show_behavior: behavior }),
      });
      await loadState();
      host.refreshHomeViews();
      host.toast(`Updated playback behavior (${behavior.replace("_", " ")})`);
    } catch (e) {
      host.toast("Update playback behavior failed: " + e.message);
    }
  };
  window._hueNodeRename = async (channelId, currentName) => {
    const next = window.prompt("Rename Philips Hue bulb:", currentName || "");
    if (!next || !next.trim() || next.trim() === currentName) return;
    try {
      await host.api(`/api/hue/channels/${channelId}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name: next.trim() }),
      });
      await loadState();
      host.refreshHomeViews();
      host.toast(`Renamed Hue bulb to "${next.trim()}"`);
    } catch (e) {
      host.toast("Rename failed: " + e.message);
    }
  };

  async function loadState() {
    const seq = ++_hueLoadSeq;
    try {
      const next = await host.api("/api/hue/status");
      if (seq !== _hueLoadSeq) return;
      hueState = next;
      renderCard();
      renderNodesList();
    } catch (_) {}
  }

  host.register({
    id: "hue",
    name: "Philips Hue",
    kind: "hue",
    pickerTitle: "Philips Hue Bulbs",
    quickSelectLabel: "All Hue",
    wsScopes: ["hue"],
    loadState,
    renderSettingsPane(mountEl) {
      ensureSettingsPaneDom(mountEl);
      renderCard();
    },
    renderNodeCards(mountEl) {
      renderNodesList(mountEl);
    },
    renderFadeSettings(slotEl) {
      ensureFadeSettingDom(slotEl);
      syncFadeSettingUi();
    },
    onConfigSynced() {
      syncFadeSettingUi();
    },
    setAllPowerLocal(desired, powerMap = null) {
      const isGuest = host.getAuthRole && host.getAuthRole() === "guest";
      if (hueState?.config?.channels) {
        for (const ch of hueState.config.channels) {
          if (ch.disabled) {
            ch.power = false;
            continue;
          }
          if (isGuest && ch.private) continue;
          ch.power = powerMap ? !!powerMap[`hue:${ch.channel_id}`] : !!desired;
        }
      }
    },
    getHomeLights() {
      const out = [];
      if (!hueState || !hueState.config || !hueState.config.enabled) return out;
      const chs = hueState.config.channels || [];
      if (!chs.length) return out;
      const entOnline = !!(hueState.status && hueState.status.connected);
      const extraOnline = !!(hueState.status && (hueState.status.extra_connected || hueState.status.connected));
      const areaLabel = hueState.config.area_name || "Hue";
      for (const ch of chs) {
        const isEnt = ch.in_entertainment !== false;
        const ownVisibility = ch.visibility || (ch.private ? "invisible" : "public");
        const ownPrivate = ownVisibility !== "public";
        const ownDisabled = !!ch.disabled;
        const roomLabel = ch.room_name ? `Hue · ${ch.room_name}` : "Hue · Extra";
        const parentLabel = isEnt ? `Hue · ${areaLabel}` : `${roomLabel} · Non-Show`;
        out.push({
          id: `hue:${ch.channel_id}`,
          kind: "hue",
          pluginId: "hue",
          name: ch.name,
          parent: parentLabel,
          parentHint: parentLabel,
          online: isEnt ? entOnline : extraOnline,
          isSingle: false,
          power: ownDisabled ? false : ch.power !== false,
          brightness: ch.brightness ?? 255,
          effect: ch.effect || null,
          transition: ch.transition || null,
          ownPrivate,
          parentPrivate: false,
          isPrivate: ownPrivate,
          ownVisibility,
          parentVisibility: "public",
          visibility: ownVisibility,
          ownDisabled,
          parentDisabled: false,
          disabled: ownDisabled,
          channelId: ch.channel_id,
          inEntertainment: isEnt,
          supportsDimming: ch.supports_dimming !== false,
          playbackStatus: ch.playback_status || "",
          showBehavior: ch.show_behavior || "global",
        });
      }
      return out;
    },
    async toggleLight(light, desired) {
      if (light.disabled) return;
      const channelId = light.channelId;
      if (hueState?.config?.channels) {
        const ch = hueState.config.channels.find((x) => x.channel_id === channelId);
        if (ch) ch.power = !!desired;
      }
      host.markLightTilePowerUi(light.id, !!desired);
      host.renderHomeGroups();
      host.syncMasterPowerToggle(true);
      try {
        await host.api(`/api/hue/channels/${channelId}`, {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ power: !!desired }),
        });
        await loadState();
        host.refreshHomeViews();
      } catch (e) {
        host.toast("Hue toggle failed: " + e.message);
        await loadState();
        host.refreshHomeViews();
      }
    },
    setLightBrightness(light, brightness, isFinal) {
      if (light.disabled) return;
      const channelId = light.channelId;
      const lblId = `pbri-${light.id}`;
      const ch = hueState?.config?.channels?.find((x) => x.channel_id === channelId);
      const wasOff = ch ? !ch.power : !light.power;
      if (brightness === 0 && wasOff) {
        const lbl0 = document.getElementById(lblId);
        if (lbl0) lbl0.textContent = host.pct(0);
        return;
      }
      const turnOn = brightness > 0 && wasOff;
      const lbl = document.getElementById(lblId);
      if (lbl) lbl.textContent = host.pct(brightness);
      if (ch) {
        ch.brightness = brightness;
        if (turnOn) ch.power = true;
      }
      if (turnOn) {
        host.markLightTilePowerUi(light.id, true);
        host.renderHomeGroups();
        host.syncMasterPowerToggle(true);
      }
      const inDtls = hueState?.status?.mode === "entertainment";
      const intervalMs = window.TetraWS && window.TetraWS.connected ? (inDtls ? 18 : 25) : 55;
      host.liveDispatch(
        lblId,
        { brightness, power: turnOn },
        async (payload, isLive) => {
          try {
            const body = { brightness: payload.brightness };
            if (payload.power) body.power = true;
            if (isLive) body.live = true;
            await host.api(`/api/hue/channels/${channelId}`, {
              method: "PATCH",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify(body),
            });
            if (!isLive) {
              await loadState();
              host.refreshHomeViews();
            }
          } catch (e) {
            host.toast("Hue brightness failed: " + e.message);
          }
        },
        {
          final: !!isFinal,
          intervalMs,
          merge: (a, b) => ({ brightness: b.brightness, power: !!(a.power || b.power) }),
        }
      );
    },
    async patchLight(light, body, isLive) {
      await host.api(`/api/hue/channels/${light.channelId}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      if (!isLive) {
        await loadState();
        host.refreshHomeViews();
      }
    },
    unmount() {
      if (diagPollTimer) {
        window.clearInterval(diagPollTimer);
        diagPollTimer = null;
      }
      if (settingsCardRoot && settingsCardRoot.parentNode) settingsCardRoot.parentNode.removeChild(settingsCardRoot);
      if (nodesGroupRoot && nodesGroupRoot.parentNode) nodesGroupRoot.parentNode.removeChild(nodesGroupRoot);
      if (fadeSlotRoot && fadeSlotRoot.parentNode) fadeSlotRoot.parentNode.removeChild(fadeSlotRoot);
      settingsCardRoot = null;
      nodesGroupRoot = null;
      _lastHueNodesHtml = "";
      fadeSlotRoot = null;
      wiredCard = false;
      wiredFade = false;
      hueState = null;
      hueAreasCache = [];
      hueLightsCache = [];
    },
  });
})();
