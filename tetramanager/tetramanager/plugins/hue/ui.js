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
              <button type="button" id="btnHueSave" class="btn btn-primary btn-sm">Save Hue Config</button>
            </div>
          </div>
          <div style="margin-top:12px; display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:8px;">
            <span class="muted" style="font-size:0.78rem;">Individual Hue bulbs are managed as Nodes under <strong>Settings &rarr; Node Settings</strong>.</span>
            <button type="button" class="btn btn-sm btn-subtle" onclick="window.openSettingsSubtab && window.openSettingsSubtab('nodes')">Open Node Settings &rarr;</button>
          </div>
          <div id="hueChannelsList" class="strip-leaf-list" style="margin-top:10px;"></div>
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
    settingsCardRoot.querySelector("#btnHueDiscover")?.addEventListener("click", async () => {
      host.toast("Searching for Hue Bridge...");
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
    });

    settingsCardRoot.querySelector("#btnHuePair")?.addEventListener("click", async () => {
      const bridge_ip = settingsCardRoot.querySelector("#hueBridgeIp").value.trim();
      if (!bridge_ip) return host.toast("Enter your Hue Bridge IP first");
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

    settingsCardRoot.querySelector("#btnHueRefreshAreas")?.addEventListener("click", () => syncAllHueLights(false));
    settingsCardRoot.querySelector("#btnHueSave")?.addEventListener("click", saveHueConfig);
    settingsCardRoot.querySelector("#hueEnabledToggle")?.addEventListener("change", saveHueConfig);
    settingsCardRoot.querySelector("#hueNativeStaticIdle")?.addEventListener("change", saveHueConfig);
    settingsCardRoot.querySelector("#hueIncludeExtraLights")?.addEventListener("change", async () => {
      const checked = settingsCardRoot.querySelector("#hueIncludeExtraLights").checked;
      await saveHueConfig();
      if (checked) await syncAllHueLights(false);
    });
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

  async function saveHueConfig() {
    if (!settingsCardRoot) return;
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

    const channels = [...entChannels, ...extraChannels];

    try {
      await host.api("/api/hue/config", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          enabled: settingsCardRoot.querySelector("#hueEnabledToggle").checked,
          bridge_ip: settingsCardRoot.querySelector("#hueBridgeIp").value.trim() || undefined,
          area_id: areaId,
          area_name: areaName,
          fseq_start_channel: +settingsCardRoot.querySelector("#hueStartCh").value || 2601,
          fseq_mode: settingsCardRoot.querySelector("#hueFseqMode").value || "rgb_auto_white",
          latency_offset_ms: +settingsCardRoot.querySelector("#hueLatencyMs").value || 0,
          max_fps: Math.min(50, +settingsCardRoot.querySelector("#hueMaxFps").value || 40),
          smoothing_ms: Math.max(0, +settingsCardRoot.querySelector("#hueSmoothingMs").value || 0),
          native_static_idle: settingsCardRoot.querySelector("#hueNativeStaticIdle").checked,
          include_extra_lights: includeExtra,
          channels,
        }),
      });
      host.toast("Hue config saved");
      await loadState();
      host.refreshHomeViews();
    } catch (e) {
      host.toast("Hue save failed: " + e.message);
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
    if (!ipEl.matches(":focus") && c.bridge_ip) ipEl.value = c.bridge_ip;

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
      const nativeCb = settingsCardRoot.querySelector("#hueNativeStaticIdle");
      const extraCb = settingsCardRoot.querySelector("#hueIncludeExtraLights");

      if (startChEl && !startChEl.matches(":focus")) startChEl.value = c.fseq_start_channel || 2601;
      if (modeEl && !modeEl.matches(":focus")) modeEl.value = c.fseq_mode || "rgb_auto_white";
      if (latEl && !latEl.matches(":focus")) latEl.value = c.latency_offset_ms ?? 40;
      if (fpsEl && !fpsEl.matches(":focus")) fpsEl.value = c.max_fps || 40;
      if (smEl && !smEl.matches(":focus")) smEl.value = c.smoothing_ms ?? 35;
      if (nativeCb && !nativeCb.matches(":focus")) nativeCb.checked = c.native_static_idle !== false;
      if (extraCb && !extraCb.matches(":focus")) extraCb.checked = c.include_extra_lights !== false;

      const sel = settingsCardRoot.querySelector("#hueAreaSelect");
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
              `<span class="strip-leaf ${!ch.power ? "leaf-off" : ""}"><span>${esc(ch.name)}</span>${ch.private ? `<span class="badge badge-private">Private</span>` : ""}<span class="strip-leaf-range">Ch ${sCh}–${sCh + chPerBulb - 1}</span></span>`
            );
          });
        }
        if (extraChs.length) {
          htmlParts.push(`<div class="hue-ch-group-label">Extra Bridge Lights · Home / Groups / Scenes Only · Not Sequenced (${extraChs.length})</div>`);
          extraChs.forEach((ch) => {
            const roomBit = ch.room_name ? `${esc(ch.room_name)} · ` : "";
            const capBit = ch.supports_color === false ? (ch.supports_ct === false ? "Dim" : "White") : "Color";
            htmlParts.push(
              `<span class="strip-leaf ${!ch.power ? "leaf-off" : ""}"><span>${esc(ch.name)}</span>${ch.private ? `<span class="badge badge-private">Private</span>` : ""}<span class="badge badge-nonshow">Non-Show</span><span class="strip-leaf-range">${roomBit}${capBit} · CLIP v2</span></span>`
            );
          });
        }
        chList.innerHTML = htmlParts.join("");
      }
    }
  }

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
    const chs = c.channels || [];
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
            const privBadge = ch.private ? `<span class="badge badge-private">Private</span>` : "";
            const lid = `hue:${ch.channel_id}`;
            return `
              <div class="card node-card ${ch.private ? "is-private-node" : ""}" style="padding:14px 16px;">
                <div class="node-head">
                  <div style="min-width:0;">
                    <div class="node-title-row">
                      <span class="status-dot ${online ? "on" : "off"}"></span>
                      <span>${esc(ch.name)}</span>
                      <span class="badge" style="font-size:0.68rem; background:rgba(56,228,255,0.12); color:var(--cyan);">Philips Hue</span>
                      ${modeBadge}
                      ${privBadge}
                    </div>
                    <div class="muted" style="font-size:0.78rem; margin-top:3px;">${metaLine} &middot; Brightness ${host.pct(ch.brightness ?? 255)}</div>
                  </div>
                  <div class="btn-row" style="align-items:center;">
                    <label class="checkbox-row" style="font-size:0.76rem; margin-right:4px;" title="Hide this Hue bulb from Guest Mode">
                      <input type="checkbox" ${ch.private ? "checked" : ""} onchange="window._hueNodeSetPrivate(${ch.channel_id}, this.checked)" />
                      <span>Private</span>
                    </label>
                    <button type="button" class="btn btn-sm" onclick="window._hueNodeRename(${ch.channel_id}, this.dataset.cur)" data-cur="${esc(ch.name)}">Rename</button>
                    <button type="button" class="btn btn-sm" data-lid="${esc(lid)}" onclick="openLightEffectEditor(this.dataset.lid)">Effect &amp; Fade</button>
                    <label class="power-switch" title="Power on/off">
                      <input type="checkbox" ${ch.power !== false ? "checked" : ""} onchange="window._hueNodeToggle(${ch.channel_id}, this.checked)" />
                      <span class="power-slider"></span>
                    </label>
                  </div>
                </div>
              </div>`;
          })
          .join("")
      : `<div class="card"><div class="muted">No Philips Hue bulbs synced yet. Open <strong>Settings &rarr; Philips Hue</strong> to pair your bridge and sync lights.</div></div>`;

    nodesGroupRoot.innerHTML = `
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
  window._hueNodeSetPrivate = async (channelId, priv) => {
    try {
      await host.api(`/api/hue/channels/${channelId}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ private: !!priv }),
      });
      await loadState();
      host.refreshHomeViews();
      host.toast(priv ? "Hue bulb marked Private" : "Hue bulb visible to Guests");
    } catch (e) {
      host.toast("Update privacy failed: " + e.message);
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
    try {
      hueState = await host.api("/api/hue/status");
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
      if (hueState?.config?.channels) {
        for (const ch of hueState.config.channels) {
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
        const ownPrivate = !!ch.private;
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
          power: ch.power !== false,
          brightness: ch.brightness ?? 255,
          effect: ch.effect || null,
          transition: ch.transition || null,
          ownPrivate,
          parentPrivate: false,
          isPrivate: ownPrivate,
          channelId: ch.channel_id,
          inEntertainment: isEnt,
          supportsDimming: ch.supports_dimming !== false,
        });
      }
      return out;
    },
    async toggleLight(light, desired) {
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
      const channelId = light.channelId;
      const lblId = `pbri-${light.id}`;
      const lbl = document.getElementById(lblId);
      if (lbl) lbl.textContent = host.pct(brightness);
      if (hueState?.config?.channels) {
        const ch = hueState.config.channels.find((x) => x.channel_id === channelId);
        if (ch) ch.brightness = brightness;
      }
      const inDtls = hueState?.status?.mode === "entertainment";
      const intervalMs = window.TetraWS && window.TetraWS.connected ? (inDtls ? 18 : 45) : 70;
      host.liveDispatch(
        lblId,
        brightness,
        async (bri, isLive) => {
          try {
            await host.api(`/api/hue/channels/${channelId}`, {
              method: "PATCH",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify(isLive ? { brightness: bri, live: true } : { brightness: bri }),
            });
          } catch (e) {
            host.toast("Hue brightness failed: " + e.message);
          }
        },
        { final: !!isFinal, intervalMs }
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
      if (settingsCardRoot && settingsCardRoot.parentNode) settingsCardRoot.parentNode.removeChild(settingsCardRoot);
      if (nodesGroupRoot && nodesGroupRoot.parentNode) nodesGroupRoot.parentNode.removeChild(nodesGroupRoot);
      if (fadeSlotRoot && fadeSlotRoot.parentNode) fadeSlotRoot.parentNode.removeChild(fadeSlotRoot);
      settingsCardRoot = null;
      nodesGroupRoot = null;
      fadeSlotRoot = null;
      wiredCard = false;
      wiredFade = false;
      hueState = null;
      hueAreasCache = [];
      hueLightsCache = [];
    },
  });
})();
