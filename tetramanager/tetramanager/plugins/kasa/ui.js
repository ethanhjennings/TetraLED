/* TP-Link Kasa / Tapo LAN Plugin UI (loaded dynamically when Kasa plugin is enabled) */
(function () {
  const host = window.TetraPlugins;
  if (!host) return;

  let kasaState = null;
  let settingsCardRoot = null;
  let nodesGroupRoot = null;
  let wired = false;

  function ensureSettingsPaneDom(mountEl) {
    if (!mountEl) return null;
    let el = mountEl.querySelector('[data-plugin-card="kasa"]');
    if (!el) {
      el = document.createElement("div");
      el.className = "card";
      el.dataset.pluginCard = "kasa";
      el.innerHTML = `
        <div class="node-head">
          <div>
            <div class="node-title-row">
              <span id="kasaStatusDot" class="status-dot off"></span>
              <span>TP-Link Kasa Lights &amp; Plugs</span>
              <span id="kasaStatusBadge" class="badge">NOT SCANNED</span>
              <span class="badge" style="font-size:0.65rem; opacity:0.8;">Plugin</span>
            </div>
            <div id="kasaStatusSub" class="muted" style="margin-top:2px;">
              Controls Kasa dimmers, smart plugs, switches &amp; bulbs over LAN (static by default in animated scenes, and excluded from shows &amp; Sequencer since Kasa Wi-Fi polling is ~2–5 Hz vs Hue's 50 Hz stream).
            </div>
          </div>
          <label class="power-switch" title="Enable TP-Link Kasa LAN control">
            <input id="kasaEnabledToggle" type="checkbox" checked />
            <span class="power-slider"></span>
          </label>
        </div>

        <div class="form-grid-3" style="margin-top:14px;">
          <label>
            <span>TP-Link Email <small class="muted">(optional · KLAP/newer switches)</small></span>
            <input id="kasaUsername" type="email" placeholder="Only needed for KLAP/HS220+" autocomplete="off" />
          </label>
          <label>
            <span>TP-Link Password <small id="kasaCredStatus" class="muted"></small></span>
            <input id="kasaPassword" type="password" placeholder="Stored in 0600 secrets only" autocomplete="new-password" />
          </label>
          <div class="btn-row" style="align-items:flex-end; padding-bottom:1px;">
            <button type="button" id="btnKasaSaveCreds" class="btn btn-sm">Save Login</button>
            <button type="button" id="btnKasaClearCreds" class="btn btn-sm btn-danger">Clear</button>
          </div>
        </div>

        <div class="form-grid-3" style="margin-top:10px;">
          <label>
            <span>Add Kasa Device by IP <small class="muted">(optional)</small></span>
            <input id="kasaAddIp" type="text" placeholder="192.168.0.x" />
          </label>
          <div class="btn-row" style="align-items:flex-end; padding-bottom:1px;">
            <button type="button" id="btnKasaAddIp" class="btn btn-sm">+ Add IP</button>
            <button type="button" id="btnKasaDiscover" class="btn btn-primary btn-sm">Discover &amp; Sync Kasa</button>
            <button type="button" id="btnKasaPollNow" class="btn btn-sm" title="Poll all Kasa devices over LAN right now to sync physical switch states">Sync State Now</button>
          </div>
        </div>

        <div style="margin-top:12px; padding-top:12px; border-top:1px solid var(--border);">
          <div style="margin-bottom:8px;">
            <strong style="font-size:0.86rem;">Behavior, Physical Switch Sync &amp; Show Recovery</strong>
            <span class="muted" style="font-size:0.75rem; margin-left:6px;">Animation default, wall paddle / Kasa app sync &amp; show/master resync</span>
          </div>
          <label class="checkbox-row" style="margin-bottom:10px;" title="Off by default: Kasa dimmers and bulbs stay at a steady brightness/white during animated modes and scenes (power, brightness, solid colors, and warm white still apply). Plain relay plugs never animate.">
            <input id="kasaAllowAnimationsToggle" type="checkbox" />
            <span>Allow Kasa dimmers &amp; bulbs to animate in animated modes &amp; scenes <small class="muted">(off by default; relay plugs never animate)</small></span>
          </label>
          <div class="form-grid-3">
            <label class="checkbox-row" style="align-self:center;" title="Periodically poll Kasa devices over LAN so manual wall-switch and Kasa app toggles update the UI and pre-show restore state">
              <input id="kasaPollEnabledToggle" type="checkbox" checked />
              <span>Sync manual switch changes (LAN polling)</span>
            </label>
            <label title="How often to poll Kasa devices over LAN for physical switch changes (1–60 seconds)">
              <span>Poll Interval <small class="muted">(seconds)</small></span>
              <input id="kasaPollIntervalInput" type="number" min="1" max="60" step="0.5" value="4" />
            </label>
            <label title="How to handle a managed Kasa light physically turned on during active show/sequencer/bridge playback">
              <span>Manual Switch During Show</span>
              <select id="kasaShowManualPolicySelect">
                <option value="override">Keep On as Temporary Override</option>
                <option value="enforce">Force Back Off / Dimmed</option>
              </select>
            </label>
          </div>
        </div>

        <div style="margin-top:12px; display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:8px;">
          <span class="muted" style="font-size:0.78rem;">Active Kasa devices also appear as Nodes under <strong>Settings &rarr; Node</strong>.</span>
          <button type="button" class="btn btn-sm btn-subtle" onclick="window.openSettingsSubtab && window.openSettingsSubtab('nodes')">Open Node &rarr;</button>
        </div>

        <div id="kasaDevicesList" class="strip-leaf-list" style="margin-top:10px;"></div>
      `;
      mountEl.appendChild(el);
      wired = false;
    }
    settingsCardRoot = el;
    if (!wired) wireEvents();
    return el;
  }

  function wireEvents() {
    if (!settingsCardRoot) return;
    wired = true;
    settingsCardRoot.querySelector("#kasaEnabledToggle")?.addEventListener("change", async () => {
      try {
        kasaState = await host.api("/api/kasa/config", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ enabled: settingsCardRoot.querySelector("#kasaEnabledToggle").checked }),
        });
        renderCard();
        renderNodesList();
        host.refreshHomeViews();
        host.toast(kasaState.config.enabled ? "Kasa LAN control enabled" : "Kasa LAN control disabled");
      } catch (e) {
        host.toast("Kasa update failed: " + e.message);
      }
    });

    const spin = (btn, lbl, fn) =>
      host.withButtonSpinner ? host.withButtonSpinner(btn, lbl, fn) : fn(() => {});

    settingsCardRoot.querySelector("#btnKasaSaveCreds")?.addEventListener("click", (ev) =>
      spin(ev.currentTarget, "Saving…", async () => {
        const username = settingsCardRoot.querySelector("#kasaUsername").value.trim();
        const password = settingsCardRoot.querySelector("#kasaPassword").value;
        try {
          kasaState = await host.api("/api/kasa/config", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ username, password: password || undefined }),
          });
          settingsCardRoot.querySelector("#kasaPassword").value = "";
          renderCard();
          host.toast("Saved TP-Link credentials (0600 secrets) — re-scanning LAN...");
          settingsCardRoot.querySelector("#btnKasaDiscover")?.click();
        } catch (e) {
          host.toast("Save Kasa login failed: " + e.message);
        }
      })
    );

    settingsCardRoot.querySelector("#btnKasaClearCreds")?.addEventListener("click", (ev) =>
      spin(ev.currentTarget, "Clearing…", async () => {
        try {
          kasaState = await host.api("/api/kasa/config", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ clear_credentials: true }),
          });
          settingsCardRoot.querySelector("#kasaUsername").value = "";
          settingsCardRoot.querySelector("#kasaPassword").value = "";
          renderCard();
          host.toast("Cleared TP-Link credentials");
        } catch (e) {
          host.toast("Clear failed: " + e.message);
        }
      })
    );

    settingsCardRoot.querySelector("#btnKasaDiscover")?.addEventListener("click", (ev) =>
      spin(ev.currentTarget, "Discovering…", () => discoverKasa())
    );

    settingsCardRoot.querySelector("#btnKasaPollNow")?.addEventListener("click", (ev) =>
      spin(ev.currentTarget, "Syncing…", async () => {
        try {
          const res = await host.api("/api/kasa/poll-now", { method: "POST" });
          kasaState = res;
          renderCard();
          renderNodesList();
          host.refreshHomeViews();
          const n = res.updated_count || 0;
          host.toast(n ? `Synced ${n} Kasa state change(s) from LAN` : "All Kasa devices already in sync");
        } catch (e) {
          host.toast("Kasa state sync failed: " + e.message);
        }
      })
    );

    async function saveSyncSettings(patch, toastMsg) {
      try {
        kasaState = await host.api("/api/kasa/config", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(patch),
        });
        renderCard();
        renderNodesList();
        if (toastMsg) host.toast(toastMsg);
      } catch (e) {
        host.toast("Kasa sync settings failed: " + e.message);
        renderCard();
      }
    }

    settingsCardRoot.querySelector("#kasaAllowAnimationsToggle")?.addEventListener("change", async (ev) => {
      const allow = !!ev.target.checked;
      await saveSyncSettings(
        { allow_animations: allow },
        allow
          ? "Kasa dimmers & bulbs can now animate in animated modes/scenes"
          : "Kasa lights set to stay static during animated modes & scenes"
      );
    });

    settingsCardRoot.querySelector("#kasaPollEnabledToggle")?.addEventListener("change", async (ev) => {
      const enabled = !!ev.target.checked;
      await saveSyncSettings(
        { poll_enabled: enabled },
        enabled ? "Kasa manual switch polling enabled" : "Kasa manual switch polling disabled (show force-resync stays active)"
      );
    });

    settingsCardRoot.querySelector("#kasaPollIntervalInput")?.addEventListener("change", async (ev) => {
      const raw = parseFloat(ev.target.value);
      const clamped = Number.isFinite(raw) ? Math.max(1, Math.min(60, raw)) : 4;
      ev.target.value = String(clamped);
      await saveSyncSettings({ poll_interval_sec: clamped }, `Kasa poll interval set to ${clamped}s`);
    });

    settingsCardRoot.querySelector("#kasaShowManualPolicySelect")?.addEventListener("change", async (ev) => {
      const pol = ev.target.value === "enforce" ? "enforce" : "override";
      await saveSyncSettings(
        { show_manual_switch_policy: pol },
        pol === "enforce"
          ? "Mid-show manual Kasa switches will be forced back off/dimmed"
          : "Mid-show manual Kasa switches allowed as temporary override"
      );
    });

    settingsCardRoot.querySelector("#btnKasaAddIp")?.addEventListener("click", async (ev) => {
      const ipEl = settingsCardRoot.querySelector("#kasaAddIp");
      const ip = ipEl.value.trim();
      if (!ip) return host.toast("Enter a Kasa device IP first");
      await spin(ev.currentTarget, "Adding…", async () => {
        try {
          const res = await host.api("/api/kasa/add-ip", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ ip }),
          });
          kasaState = res;
          ipEl.value = "";
          renderCard();
          renderNodesList();
          host.refreshHomeViews();
          host.toast(`Added Kasa device at ${ip}`);
        } catch (e) {
          host.toast("Add Kasa IP failed: " + e.message);
        }
      });
    });
  }

  async function discoverKasa() {
    host.toast("Scanning LAN for TP-Link Kasa devices...");
    try {
      const res = await host.api("/api/kasa/discover", { method: "POST" });
      kasaState = res;
      renderCard();
      renderNodesList();
      host.refreshHomeViews();
      host.toast(`Found ${res.discovered_count || 0} Kasa device(s) on LAN`);
    } catch (e) {
      host.toast("Kasa discovery failed: " + e.message);
    }
  }

  function renderCard() {
    if (!settingsCardRoot || !kasaState) return;
    const esc = host.esc;
    const c = kasaState.config || {};
    const st = kasaState.status || {};
    const creds = kasaState.credentials || {};
    const dot = settingsCardRoot.querySelector("#kasaStatusDot");
    const badge = settingsCardRoot.querySelector("#kasaStatusBadge");
    const sub = settingsCardRoot.querySelector("#kasaStatusSub");
    const toggle = settingsCardRoot.querySelector("#kasaEnabledToggle");
    const allowAnimToggle = settingsCardRoot.querySelector("#kasaAllowAnimationsToggle");
    const pollToggle = settingsCardRoot.querySelector("#kasaPollEnabledToggle");
    const pollIntervalEl = settingsCardRoot.querySelector("#kasaPollIntervalInput");
    const manualPolEl = settingsCardRoot.querySelector("#kasaShowManualPolicySelect");
    const userEl = settingsCardRoot.querySelector("#kasaUsername");
    const credStatus = settingsCardRoot.querySelector("#kasaCredStatus");
    const listEl = settingsCardRoot.querySelector("#kasaDevicesList");
    if (!dot || !badge || !listEl) return;

    if (toggle) toggle.checked = c.enabled !== false;
    if (allowAnimToggle) allowAnimToggle.checked = !!c.allow_animations;
    if (pollToggle) pollToggle.checked = c.poll_enabled !== false;
    if (pollIntervalEl) {
      if (!pollIntervalEl.matches(":focus")) pollIntervalEl.value = String(c.poll_interval_sec ?? 4);
      pollIntervalEl.disabled = c.poll_enabled === false;
    }
    if (manualPolEl && !manualPolEl.matches(":focus")) {
      manualPolEl.value = c.show_manual_switch_policy === "enforce" ? "enforce" : "override";
    }
    if (userEl && !userEl.matches(":focus") && creds.username) userEl.value = creds.username;
    if (credStatus) credStatus.textContent = creds.has_credentials ? "(saved)" : "(optional)";

    const devs = c.devices || [];
    const activeDevs = devs.filter((d) => !d.unsupported_reason);
    const blockedDevs = devs.filter((d) => !!d.unsupported_reason);
    const devSt = st.devices || {};

    if (!st.available) {
      dot.className = "status-dot off";
      badge.className = "badge badge-warn";
      badge.textContent = "LIBRARY MISSING";
      sub.textContent = "Install python-kasa in the TetraManager Python venv to enable Kasa control.";
    } else if (c.enabled !== false && activeDevs.length) {
      const online = activeDevs.filter((d) => devSt[d.id]?.online !== false).length;
      dot.className = "status-dot on";
      badge.className = "badge badge-ok";
      badge.textContent = `CONNECTED · ${online}/${activeDevs.length}`;
      const blockedNote = blockedDevs.length ? ` · ${blockedDevs.length} need login/compatibility` : "";
      const pollNote =
        c.poll_enabled !== false
          ? ` · Polling ${c.poll_interval_sec ?? 4}s (${st.external_syncs || 0} manual syncs)`
          : " · Polling off";
      sub.textContent = `${activeDevs.length} active Kasa LAN device(s)${blockedNote} · ${(st.updates_sent || 0).toLocaleString()} LAN writes${pollNote}`;
    } else if (devs.length) {
      dot.className = "status-dot off";
      badge.className = "badge badge-warn";
      badge.textContent = c.enabled === false ? "DISABLED" : "NEEDS SETUP";
      sub.textContent = `${devs.length} Kasa device(s) found (${blockedDevs.length} require TP-Link login or Third-Party Compatibility).`;
    } else {
      dot.className = "status-dot off";
      badge.className = "badge";
      badge.textContent = "NO DEVICES";
      sub.textContent = "Click Discover & Sync Kasa to scan your LAN for Kasa plugs, dimmers, switches & bulbs.";
    }

    if (!devs.length) {
      listEl.innerHTML = `<span class="muted">No Kasa devices loaded yet. Click <strong>Discover &amp; Sync Kasa</strong> above.</span>`;
      return;
    }

    const parts = [];
    if (activeDevs.length) {
      parts.push(`<div class="hue-ch-group-label">Active Kasa LAN Devices · Home / Groups / Scenes Only (${activeDevs.length})</div>`);
      for (const d of activeDevs) {
        const cap = d.supports_color ? "Color" : d.supports_dimming ? "Dimmer" : "Switch";
        const proto = (d.protocol || "xor").toUpperCase();
        parts.push(
          `<span class="strip-leaf ${!d.power ? "leaf-off" : ""}" title="${esc(d.ip || "")}"><span>${esc(d.name)}</span>${(d.visibility === "invisible" || (d.private && !d.visibility)) ? `<span class="badge badge-invisible">Invisible</span>` : d.visibility === "private" ? `<span class="badge badge-private">Private</span>` : ""}<span class="badge badge-nonshow">Non-Show</span><span class="strip-leaf-range">${esc(d.model || cap)} · ${cap} · ${proto}</span><button type="button" class="effect-clear-btn" title="Remove Kasa device" data-kasa-del="${esc(d.id)}" onclick="window._kasaPluginDelete(this.dataset.kasaDel)">&times;</button></span>`
        );
      }
    }
    if (blockedDevs.length) {
      parts.push(`<div class="hue-ch-group-label">Detected · Needs Login or App Setting (${blockedDevs.length})</div>`);
      for (const d of blockedDevs) {
        const proto = (d.protocol || "klap").toUpperCase();
        parts.push(
          `<span class="strip-leaf leaf-off" title="${esc(d.unsupported_reason)}"><span>${esc(d.name)}</span><span class="badge badge-warn">${proto}</span><span class="strip-leaf-range">${esc(d.ip)} · ${esc(d.unsupported_reason)}</span><button type="button" class="effect-clear-btn" title="Remove Kasa device" data-kasa-del="${esc(d.id)}" onclick="window._kasaPluginDelete(this.dataset.kasaDel)">&times;</button></span>`
        );
      }
    }
    listEl.innerHTML = parts.join("");
  }

  let _kasaLoadSeq = 0;
  let _lastKasaNodesHtml = "";

  /* Render individual active Kasa devices as Node cards inside Settings -> Node Settings */
  function renderNodesList(mountEl) {
    if (mountEl) {
      let wrap = mountEl.querySelector('[data-plugin-nodes="kasa"]');
      if (!wrap) {
        wrap = document.createElement("div");
        wrap.dataset.pluginNodes = "kasa";
        wrap.style.marginTop = "18px";
        mountEl.appendChild(wrap);
      }
      nodesGroupRoot = wrap;
    }
    if (!nodesGroupRoot) return;
    const esc = host.esc;
    const c = kasaState?.config || {};
    const st = kasaState?.status || {};
    const devSt = st.devices || {};
    const activeDevs = (c.devices || [])
      .filter((d) => !d.unsupported_reason)
      .sort((a, b) => {
        const cmp = String(a.name || "").toLowerCase().localeCompare(String(b.name || "").toLowerCase());
        return cmp !== 0 ? cmp : String(a.id || "").localeCompare(String(b.id || ""));
      });

    const cardsHtml = activeDevs.length
      ? activeDevs
          .map((d) => {
            const online = devSt[d.id] ? !!devSt[d.id].online : true;
            const cap = d.supports_color ? "Color Bulb" : d.supports_dimming ? "Dimmer" : "Plug/Switch";
            const proto = (d.protocol || "xor").toUpperCase();
            const curVis = d.visibility || (d.private ? "invisible" : "public");
            const privBadge = curVis === "invisible"
              ? `<span class="badge badge-invisible">Invisible</span>`
              : curVis === "private"
              ? `<span class="badge badge-private">Private</span>`
              : "";
            const isDis = !!d.disabled;
            const disBadge = isDis ? `<span class="badge badge-disabled" title="Disabled — locked off">Disabled</span>` : "";
            const lid = `kasa:${d.id}`;
            const curBeh = d.show_behavior || "global";
            const curAnim = d.animate_behavior || "global";
            const animSelectHtml = d.supports_dimming
              ? `<select class="btn btn-sm" style="width:auto; padding:3px 7px; font-size:0.74rem;" title="Whether this Kasa dimmer/bulb animates during animated effects and scenes" data-kid="${esc(d.id)}" onchange="window._kasaNodeSetAnimateBehavior(this.dataset.kid, this.value)">
                      <option value="global" ${curAnim === "global" ? "selected" : ""}>Anim: Default (${c.allow_animations ? "On" : "Off"})</option>
                      <option value="static" ${curAnim === "static" ? "selected" : ""}>Anim: Static</option>
                      <option value="animate" ${curAnim === "animate" ? "selected" : ""}>Anim: Allow</option>
                    </select>`
              : "";
            return `
              <div class="card node-card ${d.private ? "is-private-node" : ""}" style="padding:14px 16px;">
                <div class="node-head">
                  <div style="min-width:0;">
                    <div class="node-title-row">
                      <span class="status-dot ${online ? "on" : "off"}"></span>
                      <span>${esc(d.name)}</span>
                      <span class="badge" style="font-size:0.68rem;">TP-Link Kasa</span>
                      <span class="badge badge-nonshow">Non-Show</span>
                      ${disBadge}
                      ${privBadge}
                    </div>
                    <div class="muted" style="font-size:0.78rem; margin-top:3px;">${esc(d.model || cap)} &middot; ${cap} &middot; ${proto}${d.ip ? " &middot; " + esc(d.ip) : ""}${d.supports_dimming ? " &middot; Brightness " + host.pct(d.brightness ?? 255) : ""}</div>
                  </div>
                  <div class="btn-row" style="align-items:center;">
                    ${animSelectHtml}
                    <select class="btn btn-sm" style="width:auto; padding:3px 7px; font-size:0.74rem;" title="How this static Kasa light behaves during show playback" data-kid="${esc(d.id)}" onchange="window._kasaNodeSetShowBehavior(this.dataset.kid, this.value)">
                      <option value="global" ${curBeh === "global" ? "selected" : ""}>Show: Global</option>
                      <option value="turn_off" ${curBeh === "turn_off" ? "selected" : ""}>Show: Turn Off</option>
                      <option value="dim" ${curBeh === "dim" ? "selected" : ""}>Show: Dim</option>
                      <option value="keep" ${curBeh === "keep" ? "selected" : ""}>Show: Keep</option>
                    </select>
                    <select class="btn btn-sm" style="width:auto; padding:3px 7px; font-size:0.74rem;" title="Guest Mode visibility" data-kid="${esc(d.id)}" onchange="window._kasaNodeSetVisibility(this.dataset.kid, this.value)">
                      <option value="public" ${curVis === "public" ? "selected" : ""}>Public</option>
                      <option value="private" ${curVis === "private" ? "selected" : ""}>Private</option>
                      <option value="invisible" ${curVis === "invisible" ? "selected" : ""}>Invisible</option>
                    </select>
                    <button type="button" class="btn btn-sm" data-kid="${esc(d.id)}" data-cur="${esc(d.name)}" onclick="window._kasaNodeRename(this.dataset.kid, this.dataset.cur)">Rename</button>
                    <button type="button" class="btn btn-sm" data-lid="${esc(lid)}" onclick="openLightEffectEditor(this.dataset.lid)">Effect &amp; Fade</button>
                    <button type="button" class="btn btn-sm btn-danger" data-kid="${esc(d.id)}" onclick="window._kasaPluginDelete(this.dataset.kid)">Remove</button>
                    <label class="power-switch" title="${isDis ? "Disabled — re-enable in Effect &amp; Fade → Settings" : "Power on/off"}">
                      <input type="checkbox" ${!isDis && d.power ? "checked" : ""} ${isDis ? "disabled" : ""} data-kid="${esc(d.id)}" onchange="window._kasaNodeToggle(this.dataset.kid, this.checked)" />
                      <span class="power-slider"></span>
                    </label>
                  </div>
                </div>
              </div>`;
          })
          .join("")
      : `<div class="card"><div class="muted">No active TP-Link Kasa devices yet. Open <strong>Settings &rarr; TP-Link Kasa</strong> to discover LAN devices.</div></div>`;

    const nextHtml = `
      <div class="section-head" style="margin-bottom:10px;">
        <div>
          <h3 style="margin:0; font-size:0.98rem;">TP-Link Kasa Nodes <span class="badge" style="margin-left:6px;">${activeDevs.length}</span></h3>
          <div class="muted" style="font-size:0.78rem;">Local LAN plugs, dimmers &amp; bulbs (Non-Show).</div>
        </div>
        <div class="btn-row">
          <button type="button" class="btn btn-sm" onclick="window._kasaNodeDiscover()">Scan Kasa LAN</button>
          <button type="button" class="btn btn-sm btn-subtle" onclick="window.openSettingsSubtab && window.openSettingsSubtab('plugin:kasa')">Kasa Settings &rarr;</button>
        </div>
      </div>
      <div class="nodes-tree">${cardsHtml}</div>
    `;
    if (nextHtml !== _lastKasaNodesHtml) {
      _lastKasaNodesHtml = nextHtml;
      nodesGroupRoot.innerHTML = nextHtml;
    }
  }

  window._kasaNodeDiscover = () => discoverKasa();
  window._kasaNodeToggle = async (deviceId, desired) => {
    try {
      await host.api(`/api/kasa/devices/${encodeURIComponent(deviceId)}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ power: !!desired }),
      });
      await loadState();
      host.refreshHomeViews();
    } catch (e) {
      host.toast("Kasa toggle failed: " + e.message);
    }
  };
  window._kasaNodeSetVisibility = async (deviceId, vis) => {
    try {
      await host.api(`/api/kasa/devices/${encodeURIComponent(deviceId)}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ visibility: vis, private: vis !== "public" }),
      });
      await loadState();
      host.refreshHomeViews();
      const lbl = vis === "invisible" ? "Invisible (admin only)" : vis === "private" ? "Private (read-only for guests)" : "Public";
      host.toast(`Kasa device set to ${lbl}`);
    } catch (e) {
      host.toast("Update visibility failed: " + e.message);
    }
  };
  window._kasaNodeSetPrivate = (deviceId, priv) => window._kasaNodeSetVisibility(deviceId, priv ? "invisible" : "public");
  window._kasaNodeSetAnimateBehavior = async (deviceId, behavior) => {
    try {
      await host.api(`/api/kasa/devices/${encodeURIComponent(deviceId)}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ animate_behavior: behavior }),
      });
      await loadState();
      host.refreshHomeViews();
      host.toast(
        behavior === "animate"
          ? "Kasa device allowed to animate"
          : behavior === "static"
            ? "Kasa device locked to static"
            : "Kasa device animation set to plugin default"
      );
    } catch (e) {
      host.toast("Update animation setting failed: " + e.message);
    }
  };
  window._kasaNodeSetShowBehavior = async (deviceId, behavior) => {
    try {
      await host.api(`/api/kasa/devices/${encodeURIComponent(deviceId)}`, {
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
  window._kasaNodeRename = async (deviceId, currentName) => {
    const next = window.prompt("Rename Kasa device:", currentName || "");
    if (!next || !next.trim() || next.trim() === currentName) return;
    try {
      await host.api(`/api/kasa/devices/${encodeURIComponent(deviceId)}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name: next.trim() }),
      });
      await loadState();
      host.refreshHomeViews();
      host.toast(`Renamed Kasa device to "${next.trim()}"`);
    } catch (e) {
      host.toast("Rename failed: " + e.message);
    }
  };

  window._kasaPluginDelete = async function (deviceId) {
    try {
      const res = await host.api(`/api/kasa/devices/${encodeURIComponent(deviceId)}`, { method: "DELETE" });
      kasaState = res;
      renderCard();
      renderNodesList();
      host.refreshHomeViews();
      host.toast("Removed Kasa device");
    } catch (e) {
      host.toast("Remove Kasa failed: " + e.message);
    }
  };

  async function loadState() {
    const seq = ++_kasaLoadSeq;
    try {
      const next = await host.api("/api/kasa/status");
      if (seq !== _kasaLoadSeq) return;
      kasaState = next;
      renderCard();
      renderNodesList();
    } catch (_) {}
  }

  host.register({
    id: "kasa",
    name: "TP-Link Kasa",
    kind: "kasa",
    pickerTitle: "TP-Link Kasa Lights & Plugs",
    quickSelectLabel: "All Kasa",
    wsScopes: ["kasa"],
    loadState,
    renderSettingsPane(mountEl) {
      ensureSettingsPaneDom(mountEl);
      renderCard();
    },
    renderNodeCards(mountEl) {
      renderNodesList(mountEl);
    },
    setAllPowerLocal(desired, powerMap = null) {
      const isGuest = host.getAuthRole && host.getAuthRole() === "guest";
      if (kasaState?.config?.devices) {
        for (const kd of kasaState.config.devices) {
          if (kd.disabled) {
            kd.power = false;
            continue;
          }
          if (isGuest && kd.private) continue;
          kd.power = powerMap ? !!powerMap[`kasa:${kd.id}`] : !!desired;
        }
      }
    },
    getHomeLights() {
      const out = [];
      if (!kasaState || !kasaState.config || !kasaState.config.enabled) return out;
      const devStatusMap = (kasaState.status && kasaState.status.devices) || {};
      for (const kd of kasaState.config.devices || []) {
        if (kd.unsupported_reason) continue;
        const ownVisibility = kd.visibility || (kd.private ? "invisible" : "public");
        const ownPrivate = ownVisibility !== "public";
        const ownDisabled = !!kd.disabled;
        const st = devStatusMap[kd.id];
        const online = st ? !!st.online : true;
        const capLbl = kd.supports_color ? "Color Bulb" : kd.supports_dimming ? "Dimmer" : "Plug/Switch";
        const parentLabel = `Kasa · ${kd.model || capLbl} · Non-Show`;
        out.push({
          id: `kasa:${kd.id}`,
          kind: "kasa",
          pluginId: "kasa",
          name: kd.name,
          parent: parentLabel,
          parentHint: parentLabel,
          online,
          isSingle: false,
          power: ownDisabled ? false : !!kd.power,
          brightness: kd.brightness ?? 255,
          effect: kd.effect || null,
          transition: kd.transition || null,
          ownPrivate,
          parentPrivate: false,
          isPrivate: ownPrivate,
          ownVisibility,
          parentVisibility: "public",
          visibility: ownVisibility,
          ownDisabled,
          parentDisabled: false,
          disabled: ownDisabled,
          kasaId: kd.id,
          supportsDimming: !!kd.supports_dimming,
          playbackStatus: kd.playback_status || "",
          showBehavior: kd.show_behavior || "global",
          animateBehavior: kd.animate_behavior || "global",
          canAnimate: !!kd.supports_dimming && (
            (kd.animate_behavior || "global") === "animate" ||
            ((kd.animate_behavior || "global") === "global" && !!kasaState.config.allow_animations)
          ),
        });
      }
      return out;
    },
    async toggleLight(light, desired) {
      if (light.disabled) return;
      const deviceId = light.kasaId;
      if (kasaState?.config?.devices) {
        const kd = kasaState.config.devices.find((x) => x.id === deviceId);
        if (kd) kd.power = !!desired;
      }
      host.markLightTilePowerUi(light.id, !!desired);
      host.renderHomeGroups();
      host.syncMasterPowerToggle(true);
      try {
        await host.api(`/api/kasa/devices/${encodeURIComponent(deviceId)}`, {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ power: !!desired }),
        });
        await loadState();
        host.refreshHomeViews();
      } catch (e) {
        host.toast("Kasa toggle failed: " + e.message);
        await loadState();
        host.refreshHomeViews();
      }
    },
    setLightBrightness(light, brightness, isFinal) {
      if (light.disabled) return;
      const deviceId = light.kasaId;
      const lblId = `pbri-${light.id}`;
      const kd = kasaState?.config?.devices?.find((x) => x.id === deviceId);
      const wasOff = kd ? !kd.power : !light.power;
      if (brightness === 0 && wasOff) {
        const lbl0 = document.getElementById(lblId);
        if (lbl0) lbl0.textContent = host.pct(0);
        return;
      }
      const turnOn = brightness > 0 && wasOff;
      const lbl = document.getElementById(lblId);
      if (lbl) lbl.textContent = host.pct(brightness);
      if (kd) {
        kd.brightness = brightness;
        if (turnOn) kd.power = true;
      }
      if (turnOn) {
        host.markLightTilePowerUi(light.id, true);
        host.renderHomeGroups();
        host.syncMasterPowerToggle(true);
      }
      host.liveDispatch(
        lblId,
        { brightness, power: turnOn },
        async (payload, isLive) => {
          try {
            const body = { brightness: payload.brightness };
            if (payload.power) body.power = true;
            if (isLive) body.live = true;
            await host.api(`/api/kasa/devices/${encodeURIComponent(deviceId)}`, {
              method: "PATCH",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify(body),
            });
            if (!isLive) {
              await loadState();
              host.refreshHomeViews();
            }
          } catch (e) {
            host.toast("Kasa brightness failed: " + e.message);
          }
        },
        {
          final: !!isFinal,
          intervalMs: 80,
          merge: (a, b) => ({ brightness: b.brightness, power: !!(a.power || b.power) }),
        }
      );
    },
    async patchLight(light, body, isLive) {
      await host.api(`/api/kasa/devices/${encodeURIComponent(light.kasaId)}`, {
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
      settingsCardRoot = null;
      nodesGroupRoot = null;
      _lastKasaNodesHtml = "";
      wired = false;
      kasaState = null;
    },
  });
})();
