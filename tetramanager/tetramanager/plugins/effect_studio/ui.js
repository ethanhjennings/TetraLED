/* Effect Studio & AI Plugin UI (loaded dynamically when effect_studio plugin is enabled) */
(function () {
  const host = window.TetraPlugins;
  if (!host) return;

  const { api, esc, toast, withButtonSpinner } = host;

  let studioSection = null;
  let parkedFragment = null;
  let settingsCardRoot = null;
  let wiredSettings = false;
  let wsBound = false;
  let assetsLoaded = false;

  const STUDIO_PANEL_HTML = `
    <div class="section-head" style="margin-bottom:12px;">
      <div>
        <h2>Effect Studio <span class="badge" style="margin-left:6px; background:rgba(56,228,255,0.14); color:var(--cyan);">Layers + Total-Context Shaders + AI</span></h2>
        <p class="muted" style="margin-top:2px;">Compose multi-layer effects &amp; pure Python/NumPy shaders with full 3D room, audio, video &amp; stateful context. Effects saved here work on both the <strong>Home tab</strong> and <strong>Sequencer</strong>.</p>
      </div>
      <div class="btn-row">
        <button type="button" id="btnStudioNew" class="btn btn-primary btn-sm">+ New Effect</button>
        <button type="button" id="btnStudioDup" class="btn btn-sm">Duplicate</button>
        <button type="button" id="btnStudioApplyHome" class="btn btn-sm" style="border-color:rgba(46,230,166,0.5); color:var(--green);">Apply to Home</button>
        <button type="button" id="btnStudioSave" class="btn btn-primary btn-sm">Save Effect</button>
      </div>
    </div>

    <div style="display:grid; grid-template-columns:250px minmax(300px,1fr) 390px; gap:12px; align-items:start;" class="studio-layout-grid">
      <!-- Left: Saved Studio Effects Library -->
      <div class="card" style="padding:12px;">
        <div style="display:flex; align-items:center; justify-content:space-between; margin-bottom:8px;">
          <strong style="font-size:0.86rem;">Effect Library</strong>
          <span id="studioLibCount" class="muted" style="font-size:0.75rem;">0 effects</span>
        </div>
        <div id="studioEffectsList" style="display:flex; flex-direction:column; gap:6px; max-height:640px; overflow-y:auto;"></div>
      </div>

      <!-- Center: Live 3D Room Preview + Layer Stack -->
      <div style="display:flex; flex-direction:column; gap:12px;">
        <div class="card" style="padding:12px;">
          <div style="display:flex; align-items:center; justify-content:space-between; flex-wrap:wrap; gap:8px; margin-bottom:8px;">
            <div style="display:flex; align-items:center; gap:8px; flex:1; min-width:180px;">
              <input id="studioEffName" type="text" placeholder="Effect Name" style="font-weight:600; flex:1;" />
              <input id="studioEffColor" type="color" value="#38e4ff" style="width:34px; height:32px; padding:2px;" title="Accent Color" />
            </div>
            <select id="studioEffFps" title="Target streaming framerate for this shader" style="width:auto; padding:4px 7px; font-size:0.78rem;">
              <option value="0">Auto FPS</option>
              <option value="60">60 Hz</option>
              <option value="120">120 Hz</option>
              <option value="140">140 Hz</option>
              <option value="200">200 Hz</option>
              <option value="256">256 Hz</option>
            </select>
            <label class="checkbox-row" style="font-size:0.8rem;">
              <input id="studioEffPrivate" type="checkbox" />
              <span>Private</span>
            </label>
          </div>
          <div style="display:flex; align-items:center; flex-wrap:wrap; gap:8px; margin-bottom:8px;">
            <button type="button" id="btnStudioLivePreview" class="btn btn-sm" style="border-color:rgba(56,228,255,0.5);">&#9654; Live Room Preview</button>
            <select id="studioTargetSelect" style="width:auto; min-width:140px; padding:4px 8px; font-size:0.8rem;">
              <option value="all">All Lights</option>
            </select>
            <button type="button" id="btnStudioMic" class="btn btn-sm">Mic Off</button>
            <button type="button" id="btnStudioDelete" class="btn btn-danger btn-sm" style="margin-left:auto;">Delete</button>
          </div>
          <div style="position:relative; width:100%; height:220px; border-radius:10px; overflow:hidden; background:#090d16; border:1px solid var(--border);">
            <canvas id="studioPreviewCanvas" style="width:100%; height:100%; display:block;"></canvas>
            <div id="studioPreviewHint" class="muted" style="position:absolute; bottom:8px; left:10px; font-size:0.72rem; pointer-events:none;">Click "Live Room Preview" to stream at 60 Hz</div>
          </div>
        </div>

        <!-- Multi-Layer Stack -->
        <div class="card" style="padding:12px;">
          <div style="display:flex; align-items:center; justify-content:space-between; flex-wrap:wrap; gap:6px; margin-bottom:8px;">
            <strong style="font-size:0.88rem;">Layers</strong>
            <div class="btn-row" style="gap:5px;">
              <button type="button" id="btnStudioAddBuiltin" class="btn btn-sm">+ Built-in Layer</button>
              <button type="button" id="btnStudioAddShader" class="btn btn-sm" style="border-color:rgba(214,107,255,0.5); color:#e29cff;">+ Shader Layer</button>
            </div>
          </div>
          <div id="studioLayersList" style="display:flex; flex-direction:column; gap:6px;"></div>
        </div>

        <!-- Exposed Top-Level Sliders (shared on Home & Sequencer) -->
        <div class="card" style="padding:12px;">
          <div style="display:flex; align-items:center; justify-content:space-between; margin-bottom:8px;">
            <strong style="font-size:0.88rem;">Exposed Sliders &amp; Controls (Live in Home + Sequencer)</strong>
            <button type="button" id="btnStudioAddSlider" class="btn btn-sm">+ Add Slider</button>
          </div>
          <div id="studioSlidersList" style="display:flex; flex-direction:column; gap:8px;"></div>
        </div>
      </div>

      <!-- Right: Selected Layer Inspector + Shader Code Editor + AI Effect Author -->
      <div style="display:flex; flex-direction:column; gap:12px;">
        <div class="card" style="padding:12px; border-color:rgba(214,107,255,0.35);">
          <div style="display:flex; align-items:center; justify-content:space-between; margin-bottom:6px;">
            <strong style="font-size:0.88rem; color:#e29cff;">&#10024; AI Effect Author</strong>
            <select id="studioAiProviderSelect" style="width:auto; padding:3px 7px; font-size:0.76rem;">
              <option value="">Default Provider</option>
              <option value="antigravity_chat">Antigravity Chat (This Chat)</option>
              <option value="antigravity_relay">Antigravity Auto-Relay (CreateConversation)</option>
              <option value="ollama_local">Local Pi 5 Ollama ($0)</option>
              <option value="gemini">Google Gemini</option>
              <option value="openai_compat">OpenAI-Compat</option>
              <option value="builtin">Built-in Offline</option>
            </select>
          </div>
          <textarea id="studioAiPrompt" rows="3" placeholder="Describe any custom multi-layer or 3D shader effect (uses full room 3D coords, audio spectrum, video &amp; state)..." style="width:100%; font-size:0.82rem;"></textarea>
          <div style="display:flex; align-items:center; gap:6px; margin-top:6px; flex-wrap:wrap;">
            <select id="studioAiTierSelect" style="width:auto; padding:4px 7px; font-size:0.76rem;" title="Antigravity model tier">
              <option value="flash_lite">Tier: Flash Lite</option>
              <option value="flash" selected>Tier: Flash</option>
              <option value="pro">Tier: Pro</option>
            </select>
            <button type="button" id="btnStudioAiGen" class="btn btn-primary btn-sm" style="flex:1;">Generate / Regenerate</button>
          </div>
          <div id="studioAiJobBanner" class="hidden" style="margin-top:8px; padding:8px; border-radius:8px; background:rgba(56,228,255,0.1); border:1px solid rgba(56,228,255,0.35); font-size:0.77rem;"></div>
        </div>

        <div class="card" style="padding:12px;">
          <div style="display:flex; align-items:center; justify-content:space-between; margin-bottom:8px;">
            <strong id="studioLayerInspectorTitle" style="font-size:0.88rem;">Layer Settings</strong>
            <button type="button" id="btnStudioConvertShader" class="btn btn-sm" title="Convert this built-in layer into editable pure Python shader code">Convert to Shader</button>
          </div>
          <div id="studioLayerInspectorBody"></div>
        </div>
      </div>
    </div>
  `;

  const AI_SETTINGS_CARD_HTML = `
    <div class="card-head">
      <div>
        <h2>AI Effect Engine &middot; Local Pi 5 Models &amp; Antigravity</h2>
        <div class="muted" style="margin-top:2px;">Best Cost &amp; Safety Split: Admin can use Antigravity Chat / PC Auto-Relay (<code>CreateConversation</code>), Local Pi 5 Ollama ($0), or Cloud APIs. Guest Mode is strictly isolated to Local Pi Ollama / Gemini Flash-Lite and never sees Antigravity.</div>
      </div>
      <span id="aiConfigBadge" class="badge">BUILTIN</span>
    </div>

    <div class="form-grid-3">
      <label>
        <span>Admin Default AI Provider</span>
        <select id="aiProviderSelect">
          <option value="antigravity_chat">Antigravity Chat (Existing Chat Skill &middot; Subscription)</option>
          <option value="antigravity_relay">Antigravity Auto-Relay (PC CreateConversation &middot; Subscription)</option>
          <option value="ollama_local">Local Pi 5 Ollama ($0 &middot; On-Device)</option>
          <option value="gemini">Google Gemini API</option>
          <option value="openai_compat">OpenAI-Compatible / LAN Ollama / OpenRouter</option>
          <option value="builtin">Built-in Procedural Synthesizer (Instant Offline)</option>
        </select>
      </label>
      <label>
        <span>Cloud Model Name</span>
        <input id="aiModelInput" type="text" placeholder="gemini-2.5-flash" />
      </label>
      <label id="aiBaseUrlWrap">
        <span>OpenAI-Compat Base URL</span>
        <input id="aiBaseUrlInput" type="text" placeholder="http://192.168.0.x:11434/v1" />
      </label>
      <label>
        <span>Cloud API Key <small id="aiKeyStatus" class="muted"></small></span>
        <input id="aiApiKeyInput" type="password" placeholder="Leave blank to keep existing key" autocomplete="new-password" />
      </label>
      <label>
        <span>Local Pi Ollama URL</span>
        <input id="aiOllamaUrlInput" type="text" placeholder="http://127.0.0.1:11434" />
      </label>
      <label>
        <span>Local Pi Ollama Active Model</span>
        <input id="aiOllamaModelInput" type="text" placeholder="qwen2.5-coder:1.5b" />
      </label>
    </div>

    <div style="margin-top:14px; padding-top:12px; border-top:1px solid var(--border);">
      <div style="display:flex; align-items:center; justify-content:space-between; flex-wrap:wrap; gap:8px; margin-bottom:8px;">
        <strong style="font-size:0.9rem;">Antigravity PC Auto-Relay (<code>CreateConversation</code> &middot; Admin Only)</strong>
        <button type="button" id="btnTestAiRelay" class="btn btn-sm">Test PC Relay</button>
      </div>
      <div class="form-grid-3">
        <label>
          <span>Windows PC Relay URL</span>
          <input id="aiRelayUrlInput" type="text" placeholder="http://192.168.0.84:8765" />
        </label>
        <label>
          <span>Relay Shared Secret <small id="aiRelaySecretStatus" class="muted"></small></span>
          <input id="aiRelaySecretInput" type="password" placeholder="Leave blank to keep existing secret" autocomplete="new-password" />
        </label>
        <label>
          <span>Antigravity Model Tier</span>
          <select id="aiAntigravityTierSelect">
            <option value="flash_lite">Flash Lite (Fastest / Lowest Quota)</option>
            <option value="flash">Flash (Balanced Default)</option>
            <option value="pro">Pro (Deepest Multi-Effect Shaders)</option>
          </select>
        </label>
      </div>
      <div class="muted" style="font-size:0.75rem; margin-top:4px;">
        Run <code>tools/start_antigravity_relay.ps1</code> on your PC for zero-click <code>CreateConversation</code> dispatch, or use <strong>Antigravity Chat</strong> mode with zero PC daemon to paste into your existing chat.
      </div>
    </div>

    <div style="margin-top:14px; padding-top:12px; border-top:1px solid var(--border);">
      <strong style="font-size:0.9rem; display:block; margin-bottom:8px;">Guest Mode AI Split (Sandboxed &middot; Never Offers Antigravity)</strong>
      <div class="form-grid-3">
        <label class="checkbox-row" style="align-self:center;">
          <input id="guestAiEnabledToggle" type="checkbox" checked />
          <span>Allow Guests to generate room vibes</span>
        </label>
        <label>
          <span>Guest AI Provider</span>
          <select id="guestAiProviderSelect">
            <option value="ollama_local">Local Pi 5 Ollama ($0 &middot; Safest)</option>
            <option value="gemini_flash_lite">Gemini 2.5 Flash-Lite (Ultra-Cheap)</option>
            <option value="builtin">Built-in Offline Procedural ($0)</option>
          </select>
        </label>
        <div style="display:flex; gap:8px;">
          <label style="flex:1;">
            <span>Max / Min</span>
            <input id="guestAiPerMinInput" type="number" min="1" max="30" value="3" />
          </label>
          <label style="flex:1;">
            <span>Max / Hour</span>
            <input id="guestAiPerHourInput" type="number" min="1" max="200" value="15" />
          </label>
        </div>
      </div>
    </div>

    <div class="btn-row" style="margin-top:12px;">
      <button type="button" id="btnSaveAiConfig" class="btn btn-primary btn-sm">Save AI Settings</button>
      <button type="button" id="btnClearAiKey" class="btn btn-danger btn-sm">Clear Cloud Key</button>
      <button type="button" id="btnClearAiRelaySecret" class="btn btn-subtle btn-sm">Clear Relay Secret</button>
    </div>

    <div style="margin-top:16px; padding-top:12px; border-top:1px solid var(--border);">
      <div style="display:flex; align-items:center; justify-content:space-between; flex-wrap:wrap; gap:8px; margin-bottom:8px;">
        <div>
          <strong style="font-size:0.92rem;">Built-In Local Raspberry Pi 5 Models (Ollama &middot; Nice=15 &middot; 3-Core Cap)</strong>
          <div id="ollamaStatusText" class="muted" style="font-size:0.78rem;">Checking local Ollama daemon...</div>
        </div>
        <button type="button" id="btnRefreshOllama" class="btn btn-sm">Refresh</button>
      </div>
      <div id="ollamaPullProgressWrap" class="hidden" style="margin-bottom:10px;">
        <div style="display:flex; justify-content:space-between; font-size:0.78rem; margin-bottom:4px;">
          <span id="ollamaPullMsg">Downloading model...</span>
          <strong id="ollamaPullPct">0%</strong>
        </div>
        <div class="prog-bar-track"><div id="ollamaPullBar" class="prog-bar-fill" style="width:0%;"></div></div>
      </div>
      <div id="ollamaPresetsGrid" class="grid-2" style="gap:8px;"></div>
    </div>
  `;

  function syncAiProviderFields() {
    const prov = document.getElementById("aiProviderSelect")?.value || "builtin";
    document.getElementById("aiBaseUrlWrap")?.classList.toggle("hidden", prov !== "openai_compat");
    const modEl = document.getElementById("aiModelInput");
    if (modEl) {
      modEl.placeholder =
        prov === "gemini"
          ? "gemini-2.5-flash"
          : prov === "openai_compat"
          ? "gpt-4o-mini or qwen2.5-coder"
          : "builtin";
    }
  }

  function updateOllamaPullProgressUi(ev) {
    const wrap = document.getElementById("ollamaPullProgressWrap");
    const msg = document.getElementById("ollamaPullMsg");
    const pctEl = document.getElementById("ollamaPullPct");
    const bar = document.getElementById("ollamaPullBar");
    if (!wrap) return;
    if (ev.active) {
      wrap.classList.remove("hidden");
      if (msg) msg.textContent = `${ev.model}: ${ev.status || "downloading"}`;
      if (pctEl) pctEl.textContent = `${Number(ev.pct || 0).toFixed(1)}%`;
      if (bar) bar.style.width = `${Math.max(2, Math.min(100, Number(ev.pct || 0)))}%`;
    } else if (ev.status === "complete") {
      if (msg) msg.textContent = `${ev.model}: Download complete!`;
      if (pctEl) pctEl.textContent = "100%";
      if (bar) bar.style.width = "100%";
      setTimeout(() => {
        wrap.classList.add("hidden");
        loadOllamaStatus();
      }, 1800);
    } else if (ev.status === "error") {
      if (msg) msg.textContent = `Download error: ${ev.error || "failed"}`;
      setTimeout(() => wrap.classList.add("hidden"), 4000);
    } else {
      wrap.classList.add("hidden");
    }
  }

  async function loadOllamaStatus() {
    if (host.getAuthRole() === "guest") return;
    const txt = document.getElementById("ollamaStatusText");
    const grid = document.getElementById("ollamaPresetsGrid");
    if (!grid) return;
    try {
      const res = await api("/api/ai/ollama/status");
      const activeModel = document.getElementById("aiOllamaModelInput")?.value.trim() || "qwen2.5-coder:1.5b";
      if (txt) {
        txt.textContent = res.running
          ? `Ollama running at ${res.base_url} · ${(res.models || []).length} model(s) installed`
          : `Ollama not detected at ${res.base_url} (${res.error || "offline"})`;
        txt.style.color = res.running ? "var(--green)" : "var(--warn)";
      }
      if (res.pull && res.pull.active) updateOllamaPullProgressUi(res.pull);
      const presets = res.presets || [];
      grid.innerHTML = presets
        .map((p) => {
          const isSel = activeModel === p.id;
          return `
            <div class="ollama-preset-card ${isSel ? "is-selected" : ""}">
              <div style="display:flex; align-items:center; justify-content:space-between; gap:6px;">
                <strong style="font-size:0.84rem;">${esc(p.name)}</strong>
                <span class="badge ${p.installed ? "badge-ok" : ""}" style="font-size:0.66rem;">${p.installed ? "INSTALLED" : esc(p.badge)}</span>
              </div>
              <div class="muted" style="font-size:0.73rem;"><code>${esc(p.id)}</code> · ${p.size_gb} GB disk · ${esc(p.speed_hint)}</div>
              <div class="muted" style="font-size:0.72rem;">${esc(p.desc)}</div>
              <div class="btn-row" style="margin-top:4px; gap:6px;">
                ${
                  p.installed
                    ? `<button type="button" class="btn btn-sm ${isSel ? "btn-primary" : ""}" onclick="selectOllamaModel('${esc(p.id)}')">${isSel ? "Active Model" : "Use Model"}</button>
                       <button type="button" class="btn btn-sm btn-danger" onclick="deleteOllamaModel('${esc(p.id)}')">Remove</button>`
                    : `<button type="button" class="btn btn-primary btn-sm" ${res.running ? "" : "disabled"} onclick="pullOllamaModel('${esc(p.id)}')">Download (${p.size_gb} GB)</button>`
                }
              </div>
            </div>`;
        })
        .join("");
    } catch (err) {
      if (txt) txt.textContent = "Ollama check failed: " + err.message;
    }
  }

  window.pullOllamaModel = async function (modelId) {
    try {
      await api("/api/ai/ollama/pull", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ model: modelId }),
      });
      toast(`Downloading ${modelId} on Pi 5...`);
      updateOllamaPullProgressUi({ active: true, model: modelId, status: "starting", pct: 0 });
    } catch (err) {
      toast("Pull failed: " + err.message);
    }
  };

  window.selectOllamaModel = async function (modelId) {
    const el = document.getElementById("aiOllamaModelInput");
    if (el) el.value = modelId;
    try {
      await api("/api/ai/config", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ ollama_model: modelId }),
      });
      await loadAiConfig();
      toast(`Active Pi Ollama model: ${modelId}`);
    } catch (err) {
      toast("Select model failed: " + err.message);
    }
  };

  window.deleteOllamaModel = async function (modelId) {
    if (!confirm(`Remove local model "${modelId}" from Pi 5 storage?`)) return;
    try {
      await api(`/api/ai/ollama/models/${encodeURIComponent(modelId)}`, { method: "DELETE" });
      await loadOllamaStatus();
      toast(`Removed ${modelId}`);
    } catch (err) {
      toast("Delete failed: " + err.message);
    }
  };

  async function loadAiConfig() {
    if (host.getAuthRole() === "guest") return;
    if (!document.getElementById("aiProviderSelect")) return;
    try {
      const res = await api("/api/ai/config");
      const ai = res.ai || {};
      const setVal = (id, v) => {
        const el = document.getElementById(id);
        if (el) el.value = v;
      };
      setVal("aiProviderSelect", ai.provider || "builtin");
      setVal("aiModelInput", ai.model || "gemini-2.5-flash");
      setVal("aiBaseUrlInput", ai.base_url || "");
      setVal("aiOllamaUrlInput", ai.ollama_url || "http://127.0.0.1:11434");
      setVal("aiOllamaModelInput", ai.ollama_model || "qwen2.5-coder:1.5b");
      setVal("aiRelayUrlInput", ai.antigravity_relay_url || "");
      setVal("aiAntigravityTierSelect", ai.antigravity_model_tier || "flash");
      setVal("guestAiProviderSelect", ai.guest_ai_provider || "ollama_local");
      setVal("guestAiPerMinInput", ai.guest_ai_per_min ?? 3);
      setVal("guestAiPerHourInput", ai.guest_ai_per_hour ?? 15);
      const gEn = document.getElementById("guestAiEnabledToggle");
      if (gEn) gEn.checked = ai.guest_ai_enabled !== false;

      syncAiProviderFields();
      const badge = document.getElementById("aiConfigBadge");
      if (badge) {
        const pMap = {
          antigravity_chat: "ANTIGRAVITY CHAT",
          antigravity_relay: "ANTIGRAVITY RELAY",
          ollama_local: `PI OLLAMA (${ai.ollama_model || "1.5b"})`,
          gemini: ai.has_api_key ? "GEMINI READY" : "GEMINI (NO KEY)",
          openai_compat: "OPENAI / COMPAT",
          builtin: "BUILTIN OFFLINE",
        };
        badge.textContent = pMap[ai.provider] || "BUILTIN";
        badge.className = "badge " + (ai.provider === "gemini" && !ai.has_api_key ? "badge-warn" : "badge-ok");
      }
      const keySt = document.getElementById("aiKeyStatus");
      if (keySt) {
        keySt.textContent = ai.has_api_key
          ? ai.using_env_key
            ? "· using environment variable"
            : "· saved in 0600 secrets"
          : "· none set";
      }
      const relSt = document.getElementById("aiRelaySecretStatus");
      if (relSt) relSt.textContent = ai.has_relay_secret ? "· saved in 0600 secrets" : "· none set";
      loadOllamaStatus();
    } catch (_) {}
  }

  function wireSettingsEvents() {
    if (wiredSettings || !settingsCardRoot) return;
    wiredSettings = true;

    settingsCardRoot.querySelector("#aiProviderSelect")?.addEventListener("change", syncAiProviderFields);
    settingsCardRoot.querySelector("#btnRefreshOllama")?.addEventListener("click", (ev) =>
      withButtonSpinner(ev.currentTarget, "Checking…", () => loadOllamaStatus())
    );
    settingsCardRoot.querySelector("#btnSaveAiConfig")?.addEventListener("click", (ev) =>
      withButtonSpinner(ev.currentTarget, "Saving…", async () => {
        try {
          const body = {
            provider: document.getElementById("aiProviderSelect")?.value || "builtin",
            model: document.getElementById("aiModelInput")?.value.trim() || "gemini-2.5-flash",
            base_url: document.getElementById("aiBaseUrlInput")?.value.trim() || "",
            api_key: document.getElementById("aiApiKeyInput")?.value.trim() || undefined,
            ollama_url: document.getElementById("aiOllamaUrlInput")?.value.trim() || "http://127.0.0.1:11434",
            ollama_model: document.getElementById("aiOllamaModelInput")?.value.trim() || "qwen2.5-coder:1.5b",
            antigravity_relay_url: document.getElementById("aiRelayUrlInput")?.value.trim() || "",
            antigravity_relay_secret: document.getElementById("aiRelaySecretInput")?.value.trim() || undefined,
            antigravity_model_tier: document.getElementById("aiAntigravityTierSelect")?.value || "flash",
            guest_ai_enabled: !!document.getElementById("guestAiEnabledToggle")?.checked,
            guest_ai_provider: document.getElementById("guestAiProviderSelect")?.value || "ollama_local",
            guest_ai_per_min: Math.max(1, parseInt(document.getElementById("guestAiPerMinInput")?.value || "3", 10)),
            guest_ai_per_hour: Math.max(1, parseInt(document.getElementById("guestAiPerHourInput")?.value || "15", 10)),
          };
          await api("/api/ai/config", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(body),
          });
          const keyIn = document.getElementById("aiApiKeyInput");
          if (keyIn) keyIn.value = "";
          const secIn = document.getElementById("aiRelaySecretInput");
          if (secIn) secIn.value = "";
          await loadAiConfig();
          toast("AI Engine settings saved", 3200);
        } catch (e) {
          toast("Save AI config failed: " + e.message, 4500);
        }
      })
    );
    settingsCardRoot.querySelector("#btnClearAiKey")?.addEventListener("click", (ev) =>
      withButtonSpinner(ev.currentTarget, "Clearing…", async () => {
        try {
          await api("/api/ai/config", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ clear_api_key: true }),
          });
          await loadAiConfig();
          toast("Cleared stored Cloud AI API key");
        } catch (e) {
          toast("Clear failed: " + e.message);
        }
      })
    );
    settingsCardRoot.querySelector("#btnClearAiRelaySecret")?.addEventListener("click", (ev) =>
      withButtonSpinner(ev.currentTarget, "Clearing…", async () => {
        try {
          await api("/api/ai/config", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ clear_relay_secret: true }),
          });
          await loadAiConfig();
          toast("Cleared PC Relay secret");
        } catch (e) {
          toast("Clear failed: " + e.message);
        }
      })
    );
    settingsCardRoot.querySelector("#btnTestAiRelay")?.addEventListener("click", (ev) =>
      withButtonSpinner(ev.currentTarget, "Testing…", async () => {
        try {
          const res = await api("/api/ai/relay/test", { method: "POST" });
          toast("PC Relay connected: " + (res.relay?.status || "OK"), 3600);
        } catch (e) {
          toast("PC Relay test failed: " + e.message, 4500);
        }
      })
    );
  }

  host.register({
    id: "effect_studio",
    wsScopes: ["custom_effects"],
    topTabs: [{ id: "effects", label: "Effect Studio", wide: false, adminOnly: true }],

    async mount() {
      if (host.getAuthRole() !== "guest") {
        const slot = document.getElementById("pluginTabPanelsSlot");
        if (slot) {
          if (!studioSection) {
            studioSection = document.createElement("section");
            studioSection.id = "tab-effects";
            studioSection.className = "tab-panel";
            studioSection.innerHTML = STUDIO_PANEL_HTML;
          }
          if (!studioSection.parentElement || studioSection.parentElement !== slot) {
            slot.appendChild(studioSection);
          }
        }
        if (!assetsLoaded) {
          await host.loadAssetScriptOnce("/api/plugins/effect_studio/assets/effect_studio_ui.js");
          assetsLoaded = true;
        }
        if (!wsBound && window.TetraWS) {
          wsBound = true;
          window.TetraWS.on("ollama_pull_progress", (ev) => {
            if (ev) updateOllamaPullProgressUi(ev);
          });
        }
      }
    },

    unmount() {
      window.EffectStudio?.stopLivePreview?.();
      if (studioSection && studioSection.parentElement) {
        if (!parkedFragment) parkedFragment = document.createDocumentFragment();
        studioSection.classList.remove("active");
        parkedFragment.appendChild(studioSection);
      }
      settingsCardRoot = null;
      wiredSettings = false;
    },

    onTabChange(tabId) {
      window.EffectStudio?.onTabChange?.(tabId === "effects");
    },

    renderSettingsPane(paneEl) {
      if (!paneEl) return;
      let card = paneEl.querySelector('[data-plugin-card="effect_studio"]');
      if (!card) {
        card = document.createElement("div");
        card.className = "card";
        card.dataset.pluginCard = "effect_studio";
        card.innerHTML = AI_SETTINGS_CARD_HTML;
        paneEl.appendChild(card);
        wiredSettings = false;
      }
      settingsCardRoot = card;
      wireSettingsEvents();
    },

    async loadState() {
      if (host.getAuthRole() !== "guest") {
        await loadAiConfig();
      }
      await window.loadCustomEffectsCatalog?.();
    },
  });
})();
