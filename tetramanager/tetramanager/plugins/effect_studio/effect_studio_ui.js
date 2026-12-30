/* TetraLED Effect Studio, Shader Editor, Live 3D Preview & Browser Mic Audio Stream */
(function () {
  "use strict";

  const BLEND_MODES = [
    "normal", "add", "screen", "multiply", "max", "min",
    "average", "mask", "unmask", "difference", "override",
  ];
  const BUFFER_STYLES = [
    ["default_1d", "1D Strip"],
    ["per_preview_3d", "3D Room"],
    ["proj_xy", "2D Front (XY)"],
    ["proj_xz", "2D Top (XZ)"],
    ["proj_yz", "2D Side (YZ)"],
    ["radial_3d", "3D Radial"],
    ["reverse_1d", "Reverse 1D"],
  ];

  let catalogEffects = [];
  let customEffects = [];
  let activeEffect = null;
  let selectedLayerIdx = 0;
  let studioViewport = null;
  let livePreviewOn = false;
  let activeStudioJobId = "";
  let studioLoaded = false;

  // Browser WebAudio Live Mic 30 Hz spectral streamer (shared with Home tab!)
  let micCtx = null;
  let micStream = null;
  let micAnalyser = null;
  let micTimer = null;
  let micPrevEnergy = 0;
  let micActive = false;

  const esc = (s) =>
    String(s ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");

  function defaultPalette() {
    return {
      colors: ["#ff2e55", "#ff9500", "#ffe600", "#22e584", "#00d4ff", "#6e56ff", "#ff4dff", "#ffffff"],
      active: [0, 4, 5],
      brightness: 1.0,
      contrast: 0.0,
      hue_shift: 0.0,
      saturation: 1.0,
      sparkle: 0.0,
      music_sparkle: false,
    };
  }

  function defaultSegment() {
    return {
      start_pct: 0.0,
      end_pct: 1.0,
      mirror: false,
      reverse: false,
      grouping: 1,
      spacing: 0,
      offset: 0.0,
    };
  }

  function makeNewLayer(kind = "builtin", idx = 0) {
    const id = "lay_" + Math.random().toString(36).slice(2, 8);
    if (kind === "shader") {
      return {
        id,
        name: `Shader Layer ${idx + 1}`,
        enabled: true,
        source_kind: "shader",
        effect_type: "ai_shader",
        params: {},
        shader_code:
          "def shade(ctx):\n" +
          "    p = ctx['p']\n" +
          "    spd = float(p.get('speed', 1.4))\n" +
          "    tt = ctx['local_t'] * spd\n" +
          "    w = 0.5 + 0.5 * sin(ctx['u'] * tau * 2.0 - tt * 2.2 + ctx['theta'])\n" +
          "    col = ctx['palette'](ctx['u'] * 0.8 + tt * 0.1)\n" +
          "    beat = 0.75 + 0.45 * max(ctx['beat_pulse'], ctx['bass'])\n" +
          "    return clip(col * (w * beat)[:, None], 0.0, 1.0)\n",
        palette: defaultPalette(),
        blend_mode: idx === 0 ? "normal" : "screen",
        buffer_style: "per_preview_3d",
        opacity: 1.0,
        speed: 1.0,
        blur: 0.0,
        segment: defaultSegment(),
      };
    }
    return {
      id,
      name: `Layer ${idx + 1}`,
      enabled: true,
      source_kind: "builtin",
      effect_type: idx === 0 ? "pacifica" : "aurora",
      params: {},
      shader_code: "",
      palette: defaultPalette(),
      blend_mode: idx === 0 ? "normal" : "screen",
      buffer_style: "default_1d",
      opacity: idx === 0 ? 1.0 : 0.75,
      speed: 1.0,
      blur: 0.0,
      segment: defaultSegment(),
    };
  }

  function ensureLayerDefaults(lay, idx) {
    if (!lay.id) lay.id = "lay_" + idx + "_" + Math.random().toString(36).slice(2, 6);
    if (!lay.palette) lay.palette = defaultPalette();
    if (!lay.segment) lay.segment = defaultSegment();
    if (lay.params == null) lay.params = {};
    if (lay.enabled == null) lay.enabled = true;
    if (lay.opacity == null) lay.opacity = 1.0;
    if (lay.speed == null) lay.speed = 1.0;
    if (lay.blur == null) lay.blur = 0.0;
    if (!lay.blend_mode) lay.blend_mode = "normal";
    if (!lay.buffer_style) lay.buffer_style = "default_1d";
    if (!lay.source_kind) lay.source_kind = lay.shader_code ? "shader" : "builtin";
  }

  function pushLivePreviewIfOn(isFinal = false) {
    if (!livePreviewOn || !activeEffect) return;
    const tgt = document.getElementById("studioTargetSelect")?.value || "all";
    const effCopy = JSON.parse(JSON.stringify(activeEffect));
    if (typeof window.liveDispatch === "function") {
      window.liveDispatch(
        "studioPreview",
        { active: true, effect: effCopy, target_id: tgt },
        async (payload) => {
          if (window.TetraWS && window.TetraWS.connected) {
            window.TetraWS.sendRaw({ type: "studio.preview", payload });
          } else {
            await window.api("/api/effects/custom/preview", {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify(payload),
            });
          }
        },
        { final: !!isFinal }
      );
    }
  }

  async function setLivePreview(on) {
    livePreviewOn = !!on;
    const btn = document.getElementById("btnStudioLivePreview");
    const hint = document.getElementById("studioPreviewHint");
    if (btn) {
      btn.textContent = livePreviewOn ? "■ Stop Live Preview" : "▶ Live Room Preview";
      btn.classList.toggle("btn-danger", livePreviewOn);
    }
    if (hint) {
      hint.textContent = livePreviewOn
        ? "Streaming live at 60 Hz to room + 30 Hz 3D preview"
        : 'Click "Live Room Preview" to stream at 60 Hz';
    }
    const tgt = document.getElementById("studioTargetSelect")?.value || "all";
    try {
      await window.api("/api/effects/custom/preview", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          active: livePreviewOn,
          effect: livePreviewOn ? activeEffect : null,
          target_id: tgt,
        }),
      });
    } catch (err) {
      livePreviewOn = false;
      if (btn) {
        btn.textContent = "▶ Live Room Preview";
        btn.classList.remove("btn-danger");
      }
      window.toast?.("Live preview failed: " + err.message);
    }
  }

  function renderEffectsLibrary() {
    const wrap = document.getElementById("studioEffectsList");
    const cnt = document.getElementById("studioLibCount");
    if (!wrap) return;
    if (cnt) cnt.textContent = `${customEffects.length} effect${customEffects.length === 1 ? "" : "s"}`;
    if (!customEffects.length) {
      wrap.innerHTML = `<div class="muted" style="font-size:0.8rem;">No Studio effects yet. Click "+ New Effect" or generate one with AI.</div>`;
      return;
    }
    wrap.innerHTML = customEffects
      .map((e) => {
        const isAct = activeEffect && activeEffect.id === e.id;
        const priv = e.private ? `<span class="badge badge-private" style="font-size:0.64rem; padding:1px 5px;">Priv</span>` : "";
        const lCount = (e.layers || []).length;
        return `
          <div class="studio-lib-item ${isAct ? "active" : ""}" data-eff-id="${esc(e.id)}">
            <span style="width:10px; height:10px; border-radius:50%; background:${esc(e.accent_color || "#38e4ff")}; flex-shrink:0;"></span>
            <div style="min-width:0; flex:1;">
              <div style="font-weight:600; font-size:0.82rem; white-space:nowrap; overflow:hidden; text-overflow:ellipsis;">${esc(e.name)}</div>
              <div class="muted" style="font-size:0.7rem;">${esc(e.category || "Custom")} · ${lCount} layer${lCount === 1 ? "" : "s"}</div>
            </div>
            ${priv}
          </div>`;
      })
      .join("");
    wrap.querySelectorAll(".studio-lib-item").forEach((el) => {
      el.addEventListener("click", () => {
        const hit = customEffects.find((x) => x.id === el.dataset.effId);
        if (hit) selectEffectForEdit(hit);
      });
    });
  }

  function selectEffectForEdit(eff) {
    activeEffect = JSON.parse(JSON.stringify(eff));
    activeEffect.layers = (activeEffect.layers || []).length ? activeEffect.layers : [makeNewLayer("builtin", 0)];
    activeEffect.layers.forEach(ensureLayerDefaults);
    activeEffect.sliders = activeEffect.sliders || [];
    activeEffect.slider_values = activeEffect.slider_values || {};
    selectedLayerIdx = Math.min(selectedLayerIdx, Math.max(0, activeEffect.layers.length - 1));

    const nameEl = document.getElementById("studioEffName");
    const colEl = document.getElementById("studioEffColor");
    const fpsEl = document.getElementById("studioEffFps");
    const privEl = document.getElementById("studioEffPrivate");
    const promptEl = document.getElementById("studioAiPrompt");
    if (nameEl) nameEl.value = activeEffect.name || "";
    if (colEl) colEl.value = activeEffect.accent_color || "#38e4ff";
    if (fpsEl) fpsEl.value = String(activeEffect.target_fps || 0);
    if (privEl) privEl.checked = !!activeEffect.private;
    if (promptEl && activeEffect.ai_prompt) promptEl.value = activeEffect.ai_prompt;

    renderEffectsLibrary();
    renderLayersStack();
    renderExposedSliders();
    renderLayerInspector();
    pushLivePreviewIfOn(true);
  }

  function renderLayersStack() {
    const wrap = document.getElementById("studioLayersList");
    if (!wrap || !activeEffect) return;
    wrap.innerHTML = activeEffect.layers
      .map((lay, i) => {
        const isSel = i === selectedLayerIdx;
        const kindTag = lay.source_kind === "shader"
          ? `<span class="badge" style="font-size:0.65rem; background:rgba(214,107,255,0.16); color:#e29cff;">SHADER</span>`
          : `<span class="badge" style="font-size:0.65rem;">${esc(lay.effect_type)}</span>`;
        return `
          <div class="studio-layer-row ${isSel ? "active" : ""} ${lay.enabled ? "" : "is-muted"}" data-lidx="${i}">
            <input type="checkbox" class="st-lay-en" data-lidx="${i}" ${lay.enabled ? "checked" : ""} title="Enable/Disable Layer" />
            <div style="flex:1; min-width:0;">
              <div style="font-weight:600; white-space:nowrap; overflow:hidden; text-overflow:ellipsis;">${esc(lay.name || `Layer ${i + 1}`)}</div>
              <div class="muted" style="font-size:0.7rem;">${esc(lay.blend_mode)} · ${Math.round((lay.opacity ?? 1) * 100)}%${lay.segment?.mirror ? " · Mirror" : ""}${lay.segment?.reverse ? " · Rev" : ""}</div>
            </div>
            ${kindTag}
            <button type="button" class="btn btn-sm st-lay-up" data-lidx="${i}" title="Move Up" style="padding:2px 6px;">↑</button>
            <button type="button" class="btn btn-sm st-lay-dn" data-lidx="${i}" title="Move Down" style="padding:2px 6px;">↓</button>
            <button type="button" class="btn btn-sm btn-danger st-lay-del" data-lidx="${i}" title="Delete Layer" style="padding:2px 6px;">&times;</button>
          </div>`;
      })
      .join("");

    wrap.querySelectorAll(".studio-layer-row").forEach((row) => {
      row.addEventListener("click", (ev) => {
        if (ev.target.closest("input,button")) return;
        selectedLayerIdx = Number(row.dataset.lidx);
        renderLayersStack();
        renderLayerInspector();
      });
    });
    wrap.querySelectorAll(".st-lay-en").forEach((cb) => {
      cb.addEventListener("change", () => {
        const idx = Number(cb.dataset.lidx);
        activeEffect.layers[idx].enabled = cb.checked;
        renderLayersStack();
        pushLivePreviewIfOn(true);
      });
    });
    wrap.querySelectorAll(".st-lay-up").forEach((b) => {
      b.addEventListener("click", () => {
        const idx = Number(b.dataset.lidx);
        if (idx <= 0) return;
        const arr = activeEffect.layers;
        [arr[idx - 1], arr[idx]] = [arr[idx], arr[idx - 1]];
        selectedLayerIdx = idx - 1;
        renderLayersStack();
        renderLayerInspector();
        pushLivePreviewIfOn(true);
      });
    });
    wrap.querySelectorAll(".st-lay-dn").forEach((b) => {
      b.addEventListener("click", () => {
        const idx = Number(b.dataset.lidx);
        const arr = activeEffect.layers;
        if (idx >= arr.length - 1) return;
        [arr[idx + 1], arr[idx]] = [arr[idx], arr[idx + 1]];
        selectedLayerIdx = idx + 1;
        renderLayersStack();
        renderLayerInspector();
        pushLivePreviewIfOn(true);
      });
    });
    wrap.querySelectorAll(".st-lay-del").forEach((b) => {
      b.addEventListener("click", () => {
        const idx = Number(b.dataset.lidx);
        if (activeEffect.layers.length <= 1) {
          window.toast?.("An effect must keep at least 1 layer");
          return;
        }
        activeEffect.layers.splice(idx, 1);
        selectedLayerIdx = Math.max(0, Math.min(selectedLayerIdx, activeEffect.layers.length - 1));
        renderLayersStack();
        renderLayerInspector();
        pushLivePreviewIfOn(true);
      });
    });
  }

  function renderExposedSliders() {
    const wrap = document.getElementById("studioSlidersList");
    if (!wrap || !activeEffect) return;
    const sliders = activeEffect.sliders || [];
    if (!sliders.length) {
      wrap.innerHTML = `<div class="muted" style="font-size:0.78rem;">No exposed sliders yet. Add sliders (or generate with AI) to tweak this effect live on the Home tab &amp; Sequencer.</div>`;
      return;
    }
    wrap.innerHTML = sliders
      .map((sp, idx) => {
        const val = activeEffect.slider_values[sp.id] ?? sp.default;
        let ctrlHtml = "";
        if (sp.type === "color") {
          ctrlHtml = `<input type="color" class="st-sl-val" data-sid="${esc(sp.id)}" value="${esc(val || "#00f5ff")}" />`;
        } else if (sp.type === "toggle") {
          ctrlHtml = `<input type="checkbox" class="st-sl-val" data-sid="${esc(sp.id)}" ${val ? "checked" : ""} />`;
        } else {
          ctrlHtml = `<input type="range" class="st-sl-val" data-sid="${esc(sp.id)}" min="${sp.min}" max="${sp.max}" step="${sp.step || 0.05}" value="${val}" style="flex:1;" />
                      <strong id="stSlRead-${esc(sp.id)}" style="min-width:44px; text-align:right; font-size:0.78rem;">${Number(val).toFixed(2)}${esc(sp.unit || "")}</strong>`;
        }
        return `
          <div style="display:flex; align-items:center; gap:8px; padding:6px 8px; border-radius:8px; background:var(--panel-deep); border:1px solid var(--border);">
            <div style="min-width:110px;">
              <div style="font-size:0.78rem; font-weight:600;">${esc(sp.label || sp.id)}</div>
              <div class="muted" style="font-size:0.68rem;">ctx['p']['${esc(sp.id)}']</div>
            </div>
            ${ctrlHtml}
            <button type="button" class="btn btn-sm btn-danger st-sl-del" data-idx="${idx}" style="padding:2px 6px;">&times;</button>
          </div>`;
      })
      .join("");

    wrap.querySelectorAll(".st-sl-val").forEach((inp) => {
      const sid = inp.dataset.sid;
      const sp = sliders.find((s) => s.id === sid);
      const apply = (isFinal) => {
        if (inp.type === "checkbox") activeEffect.slider_values[sid] = inp.checked;
        else if (inp.type === "color") activeEffect.slider_values[sid] = inp.value;
        else {
          const v = parseFloat(inp.value);
          activeEffect.slider_values[sid] = v;
          const rd = document.getElementById(`stSlRead-${sid}`);
          if (rd) rd.textContent = v.toFixed(2) + (sp?.unit || "");
        }
        pushLivePreviewIfOn(isFinal);
      };
      inp.addEventListener("input", () => apply(false));
      inp.addEventListener("change", () => apply(true));
    });
    wrap.querySelectorAll(".st-sl-del").forEach((btn) => {
      btn.addEventListener("click", () => {
        const i = Number(btn.dataset.idx);
        const removed = activeEffect.sliders.splice(i, 1)[0];
        if (removed) delete activeEffect.slider_values[removed.id];
        renderExposedSliders();
        pushLivePreviewIfOn(true);
      });
    });
  }

  function renderLayerInspector() {
    const body = document.getElementById("studioLayerInspectorBody");
    const title = document.getElementById("studioLayerInspectorTitle");
    const convBtn = document.getElementById("btnStudioConvertShader");
    if (!body || !activeEffect) return;
    const lay = activeEffect.layers[selectedLayerIdx];
    if (!lay) return;
    ensureLayerDefaults(lay, selectedLayerIdx);
    if (title) title.textContent = `Layer ${selectedLayerIdx + 1} · ${lay.name || "Settings"}`;
    if (convBtn) convBtn.classList.toggle("hidden", lay.source_kind === "shader");

    const builtinOpts = catalogEffects
      .filter((e) => e.id !== "ai_shader" && e.id !== "custom_effect")
      .map((e) => `<option value="${esc(e.id)}" ${lay.effect_type === e.id ? "selected" : ""}>[${esc(e.category)}] ${esc(e.name)}</option>`)
      .join("");

    const blendOpts = BLEND_MODES.map((m) => `<option value="${m}" ${lay.blend_mode === m ? "selected" : ""}>${m}</option>`).join("");
    const bufOpts = BUFFER_STYLES.map(([k, lbl]) => `<option value="${k}" ${lay.buffer_style === k ? "selected" : ""}>${lbl}</option>`).join("");

    // Palette swatches (click to toggle active, double-click/color-input to edit color)
    const pal = lay.palette;
    const swatchesHtml = (pal.colors || [])
      .map((hex, ci) => {
        const act = (pal.active || []).includes(ci);
        return `
          <label style="display:inline-flex; flex-direction:column; align-items:center; gap:2px; cursor:pointer;">
            <input type="color" class="st-pal-col" data-ci="${ci}" value="${esc(hex)}" style="width:28px; height:24px; padding:1px; border:2px solid ${act ? "var(--cyan)" : "var(--border)"}; border-radius:6px;" />
            <input type="checkbox" class="st-pal-act" data-ci="${ci}" ${act ? "checked" : ""} title="Include swatch" />
          </label>`;
      })
      .join("");

    // Built-in effect params OR Shader code editor
    let sourceBody = "";
    if (lay.source_kind === "shader") {
      sourceBody = `
        <div style="margin-top:10px;">
          <div style="display:flex; align-items:center; justify-content:space-between; margin-bottom:4px;">
            <span style="font-size:0.78rem; font-weight:600; color:#e29cff;">Python / NumPy Shader Code (<code>def shade(ctx):</code>)</span>
            <button type="button" id="btnStudioValidateShader" class="btn btn-sm">Validate</button>
          </div>
          <textarea id="stShaderCodeArea" rows="12" spellcheck="false" style="width:100%; font-family:ui-monospace,Consolas,monospace; font-size:0.75rem; line-height:1.38; background:#090d16; color:#dbe8ff;">${esc(lay.shader_code || "")}</textarea>
          <div id="stShaderValMsg" class="muted" style="font-size:0.74rem; margin-top:4px;">Full context: x,y,z,u,v,r,theta,phi, is_hue, models, t,local_t,dt, bpm,beat_pulse,bass,mid,high,fft_bands,stem(), has_video,video_sample(),video_edge_rgb(), prev_rgb,last_rgb,state, p</div>
        </div>`;
    } else {
      const meta = catalogEffects.find((e) => e.id === lay.effect_type);
      const paramControls = (meta?.params || [])
        .map((pm) => {
          const cur = lay.params[pm.id] ?? pm.default;
          if (pm.type === "toggle") {
            return `<label class="checkbox-row"><input type="checkbox" class="st-p-inp" data-pid="${esc(pm.id)}" ${cur ? "checked" : ""} /><span>${esc(pm.label)}</span></label>`;
          }
          if (pm.type === "select") {
            const o = (pm.options || []).map((v) => `<option value="${esc(v)}" ${cur === v ? "selected" : ""}>${esc(v)}</option>`).join("");
            return `<label><span>${esc(pm.label)}</span><select class="st-p-inp" data-pid="${esc(pm.id)}">${o}</select></label>`;
          }
          return `<label><span>${esc(pm.label)} <strong id="stPVal-${esc(pm.id)}">${Number(cur).toFixed(2)}</strong></span>
                  <input type="range" class="st-p-inp" data-pid="${esc(pm.id)}" min="${pm.min}" max="${pm.max}" step="${pm.step || 0.05}" value="${cur}" /></label>`;
        })
        .join("");
      sourceBody = `
        <label style="display:block; margin-top:8px;">
          <span>Built-in Effect (50 Effects + Video FX)</span>
          <select id="stBuiltinSelect" style="width:100%; margin-top:3px;">${builtinOpts}</select>
        </label>
        <div class="form-grid" style="margin-top:8px;">${paramControls}</div>`;
    }

    const seg = lay.segment;
    body.innerHTML = `
      <div class="form-grid">
        <label>
          <span>Layer Name</span>
          <input id="stLayName" type="text" value="${esc(lay.name || "")}" />
        </label>
        <div style="display:grid; grid-template-columns:1fr 1fr; gap:8px;">
          <label><span>Blend Mode</span><select id="stLayBlend">${blendOpts}</select></label>
          <label><span>Spatial Mapping</span><select id="stLayBuf">${bufOpts}</select></label>
        </div>
        <div style="display:grid; grid-template-columns:1fr 1fr 1fr; gap:8px;">
          <label><span>Opacity <strong id="stLayOpVal">${Math.round(lay.opacity * 100)}%</strong></span><input id="stLayOp" type="range" min="0" max="100" value="${Math.round(lay.opacity * 100)}" /></label>
          <label><span>Speed <strong id="stLaySpdVal">${Number(lay.speed).toFixed(2)}x</strong></span><input id="stLaySpd" type="range" min="10" max="500" step="5" value="${Math.round(lay.speed * 100)}" /></label>
          <label><span>Blur <strong id="stLayBlurVal">${Math.round(lay.blur * 100)}%</strong></span><input id="stLayBlur" type="range" min="0" max="100" value="${Math.round(lay.blur * 100)}" /></label>
        </div>
      </div>

      ${sourceBody}

      <!-- Palette Swatches -->
      <div style="margin-top:10px; padding-top:8px; border-top:1px solid var(--border);">
        <span style="font-size:0.78rem; font-weight:600; display:block; margin-bottom:6px;">Layer Palette (Check active colors)</span>
        <div style="display:flex; gap:6px; flex-wrap:wrap;">${swatchesHtml}</div>
      </div>

      <!-- Segment Modifiers -->
      <div style="margin-top:10px; padding-top:8px; border-top:1px solid var(--border);">
        <span style="font-size:0.78rem; font-weight:600; display:block; margin-bottom:6px;">Segment Modifiers</span>
        <div style="display:grid; grid-template-columns:1fr 1fr; gap:8px;">
          <label><span>Start <strong id="stSegStartVal">${Math.round(seg.start_pct * 100)}%</strong></span><input id="stSegStart" type="range" min="0" max="95" value="${Math.round(seg.start_pct * 100)}" /></label>
          <label><span>End <strong id="stSegEndVal">${Math.round(seg.end_pct * 100)}%</strong></span><input id="stSegEnd" type="range" min="5" max="100" value="${Math.round(seg.end_pct * 100)}" /></label>
          <label><span>Grouping <strong id="stSegGrpVal">${seg.grouping}</strong></span><input id="stSegGrp" type="range" min="1" max="16" value="${seg.grouping}" /></label>
          <label><span>Spacing <strong id="stSegSpcVal">${seg.spacing}</strong></span><input id="stSegSpc" type="range" min="0" max="8" value="${seg.spacing}" /></label>
          <label style="grid-column:span 2;"><span>Offset <strong id="stSegOffVal">${Math.round(seg.offset * 100)}%</strong></span><input id="stSegOff" type="range" min="-100" max="100" value="${Math.round(seg.offset * 100)}" /></label>
        </div>
        <div class="btn-row" style="margin-top:6px; gap:14px;">
          <label class="checkbox-row"><input id="stSegMirror" type="checkbox" ${seg.mirror ? "checked" : ""} /><span>Mirror</span></label>
          <label class="checkbox-row"><input id="stSegReverse" type="checkbox" ${seg.reverse ? "checked" : ""} /><span>Reverse</span></label>
        </div>
      </div>`;

    // Bind layer controls cleanly
    document.getElementById("stLayName")?.addEventListener("input", (e) => {
      lay.name = e.target.value;
      renderLayersStack();
    });
    document.getElementById("stLayBlend")?.addEventListener("change", (e) => {
      lay.blend_mode = e.target.value;
      renderLayersStack();
      pushLivePreviewIfOn(true);
    });
    document.getElementById("stLayBuf")?.addEventListener("change", (e) => {
      lay.buffer_style = e.target.value;
      pushLivePreviewIfOn(true);
    });
    const bindRng = (id, valId, fn, fmt) => {
      const el = document.getElementById(id);
      if (!el) return;
      const run = (fin) => {
        const v = +el.value;
        fn(v);
        const ve = document.getElementById(valId);
        if (ve) ve.textContent = fmt(v);
        pushLivePreviewIfOn(fin);
      };
      el.addEventListener("input", () => run(false));
      el.addEventListener("change", () => run(true));
    };
    bindRng("stLayOp", "stLayOpVal", (v) => { lay.opacity = v / 100; }, (v) => v + "%");
    bindRng("stLaySpd", "stLaySpdVal", (v) => { lay.speed = v / 100; }, (v) => (v / 100).toFixed(2) + "x");
    bindRng("stLayBlur", "stLayBlurVal", (v) => { lay.blur = v / 100; }, (v) => v + "%");
    bindRng("stSegStart", "stSegStartVal", (v) => { lay.segment.start_pct = Math.min(lay.segment.end_pct - 0.02, v / 100); }, (v) => v + "%");
    bindRng("stSegEnd", "stSegEndVal", (v) => { lay.segment.end_pct = Math.max(lay.segment.start_pct + 0.02, v / 100); }, (v) => v + "%");
    bindRng("stSegGrp", "stSegGrpVal", (v) => { lay.segment.grouping = v; }, (v) => String(v));
    bindRng("stSegSpc", "stSegSpcVal", (v) => { lay.segment.spacing = v; }, (v) => String(v));
    bindRng("stSegOff", "stSegOffVal", (v) => { lay.segment.offset = v / 100; }, (v) => v + "%");
    document.getElementById("stSegMirror")?.addEventListener("change", (e) => {
      lay.segment.mirror = e.target.checked;
      renderLayersStack();
      pushLivePreviewIfOn(true);
    });
    document.getElementById("stSegReverse")?.addEventListener("change", (e) => {
      lay.segment.reverse = e.target.checked;
      renderLayersStack();
      pushLivePreviewIfOn(true);
    });

    document.getElementById("stBuiltinSelect")?.addEventListener("change", (e) => {
      lay.effect_type = e.target.value;
      lay.params = {};
      renderLayersStack();
      renderLayerInspector();
      pushLivePreviewIfOn(true);
    });
    body.querySelectorAll(".st-p-inp").forEach((inp) => {
      const pid = inp.dataset.pid;
      const run = (fin) => {
        if (inp.type === "checkbox") lay.params[pid] = inp.checked;
        else if (inp.tagName === "SELECT") lay.params[pid] = inp.value;
        else {
          lay.params[pid] = parseFloat(inp.value);
          const ve = document.getElementById(`stPVal-${pid}`);
          if (ve) ve.textContent = lay.params[pid].toFixed(2);
        }
        pushLivePreviewIfOn(fin);
      };
      inp.addEventListener("input", () => run(false));
      inp.addEventListener("change", () => run(true));
    });

    body.querySelectorAll(".st-pal-col").forEach((inp) => {
      const ci = Number(inp.dataset.ci);
      inp.addEventListener("input", () => {
        lay.palette.colors[ci] = inp.value;
        pushLivePreviewIfOn(false);
      });
      inp.addEventListener("change", () => {
        lay.palette.colors[ci] = inp.value;
        pushLivePreviewIfOn(true);
      });
    });
    body.querySelectorAll(".st-pal-act").forEach((cb) => {
      const ci = Number(cb.dataset.ci);
      cb.addEventListener("change", () => {
        const s = new Set(lay.palette.active || []);
        if (cb.checked) s.add(ci);
        else if (s.size > 1) s.delete(ci);
        else cb.checked = true;
        lay.palette.active = Array.from(s).sort((a, b) => a - b);
        renderLayerInspector();
        pushLivePreviewIfOn(true);
      });
    });

    const codeArea = document.getElementById("stShaderCodeArea");
    if (codeArea) {
      codeArea.addEventListener("input", () => {
        lay.shader_code = codeArea.value;
      });
      codeArea.addEventListener("change", () => {
        lay.shader_code = codeArea.value;
        pushLivePreviewIfOn(true);
      });
    }
    document.getElementById("btnStudioValidateShader")?.addEventListener("click", async () => {
      const msgEl = document.getElementById("stShaderValMsg");
      try {
        const res = await window.api("/api/effects/studio/validate-shader", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ code: lay.shader_code || "", sliders: activeEffect.sliders || [] }),
        });
        if (res.ok) {
          if (msgEl) { msgEl.textContent = "Shader AST & dry-run valid!"; msgEl.style.color = "var(--green)"; }
          pushLivePreviewIfOn(true);
        } else if (msgEl) {
          msgEl.textContent = "Error: " + (res.error || "Invalid shader");
          msgEl.style.color = "var(--danger)";
        }
      } catch (err) {
        if (msgEl) { msgEl.textContent = "Validation failed: " + err.message; msgEl.style.color = "var(--danger)"; }
      }
    });
  }

  async function initStudioData(force = false) {
    if (studioLoaded && !force) return;
    try {
      const cat = await window.api("/api/effects/studio/catalog");
      catalogEffects = cat.effects || [];
      customEffects = cat.custom_effects || [];
      // Populate target selector
      const tgtSel = document.getElementById("studioTargetSelect");
      if (tgtSel && cat.layout && cat.layout.models) {
        const prev = tgtSel.value || "all";
        tgtSel.innerHTML = cat.layout.models
          .map((m) => `<option value="${esc(m.id)}">${esc(m.name)} (${m.led_count} LEDs)</option>`)
          .join("");
        tgtSel.value = prev;
      }
      // Setup 3D room preview canvas
      const cv = document.getElementById("studioPreviewCanvas");
      if (cv && typeof window.RoomViewport3D === "function") {
        if (!studioViewport) studioViewport = new window.RoomViewport3D(cv);
        if (cat.layout) studioViewport.setLayout(cat.layout);
      }
      studioLoaded = true;
      renderEffectsLibrary();
      if (!activeEffect && customEffects.length) {
        selectEffectForEdit(customEffects[0]);
      } else if (!activeEffect) {
        createNewStudioEffect();
      }
    } catch (err) {
      console.warn("Studio init skipped:", err);
    }
  }

  function createNewStudioEffect() {
    selectEffectForEdit({
      id: "",
      name: "New Studio Effect",
      description: "",
      category: "Custom",
      accent_color: "#38e4ff",
      layers: [makeNewLayer("builtin", 0)],
      sliders: [],
      slider_values: {},
      ai_prompt: "",
      target_fps: 0,
      private: false,
    });
  }

  async function saveActiveStudioEffect() {
    if (!activeEffect) return null;
    activeEffect.name = (document.getElementById("studioEffName")?.value || "").trim() || "Untitled Effect";
    activeEffect.accent_color = document.getElementById("studioEffColor")?.value || "#38e4ff";
    activeEffect.target_fps = parseInt(document.getElementById("studioEffFps")?.value || "0", 10) || 0;
    activeEffect.private = !!document.getElementById("studioEffPrivate")?.checked;
    try {
      const res = await window.api("/api/effects/custom", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(activeEffect),
      });
      if (res.effect) {
        activeEffect = res.effect;
        const idx = customEffects.findIndex((e) => e.id === res.effect.id);
        if (idx >= 0) customEffects[idx] = res.effect;
        else customEffects.push(res.effect);
        renderEffectsLibrary();
        window.loadCustomEffectsCatalog?.();
        window.toast?.(`Saved "${res.effect.name}"`);
        return res.effect;
      }
    } catch (err) {
      window.toast?.("Save failed: " + err.message);
    }
    return null;
  }

  // ---------------- LIVE BROWSER MICROPHONE 30 HZ SPECTRAL STREAM ----------------
  function syncMicButtons() {
    ["btnHomeLiveMic", "btnStudioMic"].forEach((id) => {
      const b = document.getElementById(id);
      if (!b) return;
      b.textContent = micActive ? "Mic Live ●" : "Mic Off";
      b.classList.toggle("btn-primary", micActive);
    });
  }

  async function toggleMicStream() {
    if (micActive) {
      clearInterval(micTimer);
      micTimer = null;
      if (micStream) micStream.getTracks().forEach((t) => t.stop());
      if (micCtx) micCtx.close().catch(() => {});
      micStream = null;
      micCtx = null;
      micAnalyser = null;
      micActive = false;
      syncMicButtons();
      window.toast?.("Live Mic audio stopped");
      return;
    }
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      window.toast?.("Browser microphone access requires HTTPS");
      return;
    }
    try {
      micStream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: false, noiseSuppression: false, autoGainControl: false } });
      micCtx = new (window.AudioContext || window.webkitAudioContext)();
      const src = micCtx.createMediaStreamSource(micStream);
      micAnalyser = micCtx.createAnalyser();
      micAnalyser.fftSize = 512;
      micAnalyser.smoothingTimeConstant = 0.65;
      src.connect(micAnalyser);
      const bins = new Uint8Array(micAnalyser.frequencyBinCount);
      micActive = true;
      syncMicButtons();
      window.toast?.("Live Mic streaming 30 Hz audio to shaders!");
      micTimer = setInterval(() => {
        if (!micAnalyser || !window.TetraWS || !window.TetraWS.connected) return;
        micAnalyser.getByteFrequencyData(bins);
        const n = bins.length;
        const avg = (a, b) => {
          let s = 0;
          const lo = Math.max(0, Math.min(n - 1, a));
          const hi = Math.max(lo + 1, Math.min(n, b));
          for (let i = lo; i < hi; i++) s += bins[i];
          return s / ((hi - lo) * 255);
        };
        const bass = Math.min(1, avg(1, 8) * 1.45);
        const mid = Math.min(1, avg(8, 48) * 1.55);
        const high = Math.min(1, avg(48, 160) * 1.8);
        const rms = Math.min(1, (bass * 0.4 + mid * 0.4 + high * 0.2) * 1.25);
        const onset = Math.max(0, Math.min(1, (rms - micPrevEnergy) * 4.5));
        micPrevEnergy = micPrevEnergy * 0.72 + rms * 0.28;
        const bands = [
          avg(1, 4), avg(4, 8), avg(8, 16), avg(16, 30),
          avg(30, 52), avg(52, 85), avg(85, 130), avg(130, 200),
        ].map((v) => Math.min(1, +(v * 1.5).toFixed(3)));
        window.TetraWS.sendRaw({
          type: "audio.mic_frame",
          payload: {
            bass: +bass.toFixed(3),
            mid: +mid.toFixed(3),
            high: +high.toFixed(3),
            rms: +rms.toFixed(3),
            onset: +onset.toFixed(3),
            centroid: +(0.25 + high * 0.75).toFixed(3),
            fft_bands: bands,
          },
        });
      }, 33);
    } catch (err) {
      window.toast?.("Mic permission failed: " + err.message);
    }
  }

  function applyStudioAiResult(res, promptTxt) {
    if (!activeEffect) createNewStudioEffect();
    if (res.name) activeEffect.name = res.name;
    if (res.description) activeEffect.description = res.description;
    if (res.accent_color) activeEffect.accent_color = res.accent_color;
    if (Array.isArray(res.layers) && res.layers.length) {
      activeEffect.layers = res.layers;
      activeEffect.layers.forEach(ensureLayerDefaults);
    }
    if (Array.isArray(res.sliders)) activeEffect.sliders = res.sliders;
    if (res.slider_values && typeof res.slider_values === "object") activeEffect.slider_values = res.slider_values;
    activeEffect.ai_prompt = promptTxt || activeEffect.ai_prompt || "";
    activeEffect.ai_provider = res.provider || "";
    selectedLayerIdx = 0;
    selectEffectForEdit(activeEffect);
    window.toast?.(`AI Studio Effect ready (${res.provider || "AI"})`);
  }

  function bindUiEvents() {
    document.getElementById("btnStudioNew")?.addEventListener("click", createNewStudioEffect);
    document.getElementById("btnStudioSave")?.addEventListener("click", saveActiveStudioEffect);
    document.getElementById("btnStudioDup")?.addEventListener("click", () => {
      if (!activeEffect) return;
      const copy = JSON.parse(JSON.stringify(activeEffect));
      copy.id = "";
      copy.name = (copy.name || "Effect") + " Copy";
      selectEffectForEdit(copy);
    });
    document.getElementById("btnStudioDelete")?.addEventListener("click", async () => {
      if (!activeEffect || !activeEffect.id) return;
      if (!confirm(`Delete "${activeEffect.name}"?`)) return;
      try {
        await window.api(`/api/effects/custom/${encodeURIComponent(activeEffect.id)}`, { method: "DELETE" });
        customEffects = customEffects.filter((e) => e.id !== activeEffect.id);
        activeEffect = null;
        window.loadCustomEffectsCatalog?.();
        if (customEffects.length) selectEffectForEdit(customEffects[0]);
        else createNewStudioEffect();
        window.toast?.("Deleted custom effect");
      } catch (err) {
        window.toast?.("Delete failed: " + err.message);
      }
    });
    document.getElementById("btnStudioApplyHome")?.addEventListener("click", async () => {
      const saved = await saveActiveStudioEffect();
      if (!saved) return;
      if (livePreviewOn) await setLivePreview(false);
      await window.api("/api/settings", {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          idle_mode: "custom_effect",
          custom_effect_id: saved.id,
          custom_effect_params: saved.slider_values || {},
        }),
      });
      window.loadConfig?.();
      window.toast?.(`Active on Home: "${saved.name}"`);
    });
    document.getElementById("btnStudioLivePreview")?.addEventListener("click", () => setLivePreview(!livePreviewOn));
    document.getElementById("studioTargetSelect")?.addEventListener("change", () => pushLivePreviewIfOn(true));
    document.getElementById("btnStudioMic")?.addEventListener("click", toggleMicStream);
    document.getElementById("btnHomeLiveMic")?.addEventListener("click", toggleMicStream);

    document.getElementById("btnStudioAddBuiltin")?.addEventListener("click", () => {
      if (!activeEffect) return;
      activeEffect.layers.push(makeNewLayer("builtin", activeEffect.layers.length));
      selectedLayerIdx = activeEffect.layers.length - 1;
      renderLayersStack();
      renderLayerInspector();
      pushLivePreviewIfOn(true);
    });
    document.getElementById("btnStudioAddShader")?.addEventListener("click", () => {
      if (!activeEffect) return;
      activeEffect.layers.push(makeNewLayer("shader", activeEffect.layers.length));
      selectedLayerIdx = activeEffect.layers.length - 1;
      renderLayersStack();
      renderLayerInspector();
      pushLivePreviewIfOn(true);
    });
    document.getElementById("btnStudioConvertShader")?.addEventListener("click", async () => {
      if (!activeEffect) return;
      const lay = activeEffect.layers[selectedLayerIdx];
      if (!lay || lay.source_kind === "shader") return;
      try {
        const res = await window.api(`/api/effects/shader-template/${encodeURIComponent(lay.effect_type || "plasma")}`);
        lay.source_kind = "shader";
        lay.shader_code = res.code || "";
        for (const sp of res.sliders || []) {
          if (!activeEffect.sliders.some((s) => s.id === sp.id)) {
            activeEffect.sliders.push(sp);
            activeEffect.slider_values[sp.id] = sp.default;
          }
        }
        renderLayersStack();
        renderExposedSliders();
        renderLayerInspector();
        pushLivePreviewIfOn(true);
        window.toast?.("Converted layer to editable pure Python shader!");
      } catch (err) {
        window.toast?.("Convert failed: " + err.message);
      }
    });
    document.getElementById("btnStudioAddSlider")?.addEventListener("click", () => {
      if (!activeEffect) return;
      const idx = activeEffect.sliders.length + 1;
      const sid = `param_${idx}`;
      activeEffect.sliders.push({
        id: sid,
        label: `Control ${idx}`,
        type: "slider",
        min: 0.0,
        max: 2.0,
        step: 0.05,
        default: 1.0,
        unit: "",
      });
      activeEffect.slider_values[sid] = 1.0;
      renderExposedSliders();
    });

    // AI Studio Effect Author
    document.getElementById("btnStudioAiGen")?.addEventListener("click", async () => {
      const promptTxt = (document.getElementById("studioAiPrompt")?.value || "").trim();
      if (!promptTxt) {
        window.toast?.("Enter a description of the effect you want");
        return;
      }
      const btn = document.getElementById("btnStudioAiGen");
      const banner = document.getElementById("studioAiJobBanner");
      const prov = document.getElementById("studioAiProviderSelect")?.value || "";
      const tier = document.getElementById("studioAiTierSelect")?.value || "flash";
      if (btn) { btn.disabled = true; btn.textContent = "Generating..."; }
      try {
        const res = await window.api("/api/effects/studio/ai-generate", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            prompt: promptTxt,
            effect_id: activeEffect?.id || "",
            provider_override: prov || null,
            model_tier: tier,
          }),
        });
        if (res.queued) {
          activeStudioJobId = res.job_id;
          if (navigator.clipboard && res.trigger_text) {
            navigator.clipboard.writeText(res.trigger_text).catch(() => {});
          }
          if (banner) {
            banner.classList.remove("hidden");
            banner.innerHTML = `
              <div><strong>${res.dispatched ? "Dispatched to Antigravity!" : "Queued for Antigravity Chat (Copied!)"}</strong></div>
              <div class="muted" style="margin-top:2px;">${esc(res.relay_status || "")}</div>
              <div style="display:flex; gap:6px; align-items:center; margin-top:6px;">
                <code style="flex:1; font-size:0.74rem; padding:3px 6px; background:rgba(0,0,0,0.3); border-radius:4px;">${esc(res.trigger_text)}</code>
                <button type="button" class="btn btn-sm" onclick="navigator.clipboard?.writeText('${esc(res.trigger_text)}'); toast('Copied trigger!');">Copy</button>
              </div>`;
          }
          window.toast?.(res.dispatched ? "Triggered Antigravity via PC Relay!" : "Copied trigger — paste in Antigravity Chat!");
        } else if (res.ok) {
          banner?.classList.add("hidden");
          applyStudioAiResult(res, promptTxt);
        }
      } catch (err) {
        window.toast?.("AI generation failed: " + err.message);
      } finally {
        if (btn) { btn.disabled = false; btn.textContent = "Generate / Regenerate"; }
      }
    });

    // Live WebSocket hooks: 3D preview frames + Antigravity job completion auto-apply!
    if (window.TetraWS) {
      window.TetraWS.on("studio_preview_frame", (data) => {
        if (!studioViewport || !data || !data.rgb_b64) return;
        const bin = atob(data.rgb_b64);
        const arr = new Uint8Array(bin.length);
        for (let i = 0; i < bin.length; i++) arr[i] = bin.charCodeAt(i);
        studioViewport.setLiveRgb(arr);
      });
      window.TetraWS.on("ai_job_completed", (ev) => {
        if (!ev || ev.kind !== "studio_effect" || !ev.result) return;
        if (activeStudioJobId && ev.job_id === activeStudioJobId) {
          activeStudioJobId = "";
          document.getElementById("studioAiJobBanner")?.classList.add("hidden");
          applyStudioAiResult(ev.result, document.getElementById("studioAiPrompt")?.value || "");
        }
      });
    }
  }

  window.EffectStudio = {
    init: initStudioData,
    onTabChange(active) {
      if (active) {
        initStudioData(false);
      } else if (livePreviewOn) {
        setLivePreview(false);
      }
    },
    stopLivePreview() {
      if (livePreviewOn) setLivePreview(false);
      if (micActive) toggleMicStream();
    },
    openEffectById(id) {
      if (typeof window.switchMainTab === "function") {
        window.switchMainTab("effects");
      } else {
        document.querySelector('nav.tabs .tab[data-tab="effects"]')?.click();
      }
      initStudioData(true).then(() => {
        const hit = customEffects.find((e) => e.id === id);
        if (hit) selectEffectForEdit(hit);
      });
    },
    openFromShaderClip(clip) {
      if (typeof window.switchMainTab === "function") {
        window.switchMainTab("effects");
      } else {
        document.querySelector('nav.tabs .tab[data-tab="effects"]')?.click();
      }
      initStudioData(true).then(() => {
        selectEffectForEdit({
          id: clip.ai_effect_id || "",
          name: clip.label || "AI Shader Effect",
          description: clip.ai_summary || "",
          category: "AI Shader",
          accent_color: "#d66bff",
          layers: [
            {
              id: "lay_clip_0",
              name: clip.label || "AI Shader",
              enabled: true,
              source_kind: clip.ai_code ? "shader" : "builtin",
              effect_type: clip.effect_type === "ai_shader" ? "plasma" : clip.effect_type,
              params: clip.params || {},
              shader_code: clip.ai_code || "",
              palette: clip.palette || defaultPalette(),
              blend_mode: clip.layer_settings?.blend_mode || "normal",
              buffer_style: clip.layer_settings?.buffer_style || "per_preview_3d",
              opacity: clip.layer_settings?.opacity ?? 1.0,
              speed: 1.0,
              blur: clip.layer_settings?.blur ?? 0.0,
              segment: defaultSegment(),
            },
          ],
          sliders: clip.ai_sliders || [],
          slider_values: clip.ai_slider_values || {},
          ai_prompt: clip.ai_prompt || "",
          ai_provider: clip.ai_provider || "",
          private: false,
        });
      });
    },
    toggleMic: toggleMicStream,
    isMicActive: () => micActive,
  };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", bindUiEvents);
  } else {
    bindUiEvents();
  }
})();
