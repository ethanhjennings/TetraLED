/* TetraLED Unified Pattern & Layer Editor (Discrete Palettes, Gradient-of-Gradient, Stacking) */
(function () {
  "use strict";

  const ANIM_MODES = [
    { id: "static", label: "Static" },
    { id: "blink", label: "Blink" },
    { id: "scroll", label: "Scroll" },
    { id: "bounce", label: "Bounce" },
    { id: "wave", label: "Wave" },
    { id: "breathe", label: "Breathe" },
    { id: "pulse", label: "Pulse" },
    { id: "twinkle", label: "Twinkle" },
    { id: "cycle", label: "Cycle Colors" },
    { id: "strobe", label: "Strobe" },
  ];

  const BLEND_MODES = [
    { id: "normal", label: "Normal" },
    { id: "add", label: "Add (Glow)" },
    { id: "screen", label: "Screen" },
    { id: "multiply", label: "Multiply" },
    { id: "max", label: "Max (Lighten)" },
    { id: "mask", label: "Mask" },
    { id: "subtract", label: "Subtract" },
  ];

  const PALETTE_PATTERN_PRESETS = [
    { id: "alt", name: "Alternate", tokens: ["0", "1"], block_size: 1 },
    { id: "cycle", name: "Cycle All", tokens: ["0", "1", "2", "3"], block_size: 1, matchLen: true },
    { id: "pairs", name: "Pairs", tokens: ["0", "1"], block_size: 2 },
    { id: "blocks", name: "Blocks", tokens: ["0", "1", "2", "3"], block_size: 6, matchLen: true },
    { id: "dash", name: "Dash & Gap", tokens: ["0", "0", "_", "1", "1", "_"], block_size: 1 },
    { id: "candy", name: "Candy Stripe", tokens: ["0", "0", "0", "1", "1", "_"], block_size: 1 },
    { id: "dots", name: "Sparse Dots", tokens: ["0", "_", "_", "_", "1", "_", "_", "_"], block_size: 1 },
    { id: "accent", name: "Accent Pop", tokens: ["0", "0", "0", "0", "1"], block_size: 1 },
    { id: "confetti", name: "Confetti (?)", tokens: ["?", "?", "?", "?"], block_size: 1, random_hold: 0.8 },
    { id: "rand_mix", name: "Anchored (?)", tokens: ["0", "?", "1", "?"], block_size: 1, random_hold: 1.2 },
    { id: "spark_overlay", name: "Sparks (?)", tokens: ["?", "_", "_", "_", "_", "_"], block_size: 1, random_hold: 0.5 },
    { id: "boomerang", name: "Ping-Pong", tokens: ["0", "1", "2", "1"], block_size: 2 },
  ];

  const GRADIENT_PATTERN_PRESETS = [
    { id: "sweep", name: "Linear Sweep", map_blend: "smooth", grad_map: [[0, 0, 1], [1, 1, 1]] },
    { id: "pingpong", name: "Mirror Wave", map_blend: "smooth", grad_map: [[0, 0, 1], [0.5, 1, 1], [1, 0, 1]] },
    { id: "double", name: "Double Wave", map_blend: "smooth", grad_map: [[0, 0, 1], [0.25, 1, 1], [0.5, 0, 1], [0.75, 1, 1], [1, 0, 1]] },
    { id: "split", name: "Two-Tone Split", map_blend: "smooth", grad_map: [[0, 0, 1], [0.45, 0, 1], [0.55, 1, 1], [1, 1, 1]] },
    { id: "tri", name: "Tri-Cycle", map_blend: "smooth", grad_map: [[0, 0, 1], [0.33, 0.5, 1], [0.67, 1, 1], [1, 0, 1]] },
    { id: "zigzag", name: "Alt Contrast", map_blend: "smooth", grad_map: [[0, 0.08, 1], [0.2, 0.95, 1], [0.4, 0.12, 1], [0.6, 0.88, 1], [0.8, 0.18, 1], [1, 0.08, 1]] },
    { id: "ribbon", name: "Glow Ribbon", map_blend: "smooth", grad_map: [[0, 0, 0], [0.25, 0.2, 1], [0.5, 1, 1], [0.75, 0.2, 1], [1, 0, 0]] },
    { id: "comet", name: "Pulse Band", map_blend: "smooth", grad_map: [[0, 0.5, 0], [0.35, 0, 1], [0.65, 1, 1], [1, 0.5, 0]] },
    { id: "dual_ribbon", name: "Dual Ribbons", map_blend: "smooth", grad_map: [[0, 0, 0], [0.2, 0.1, 1], [0.4, 0, 0], [0.5, 0, 0], [0.7, 0.95, 1], [0.9, 0, 0], [1, 0, 0]] },
    { id: "stepped", name: "Stepped Bands", map_blend: "hard", grad_map: [[0, 0, 1], [0.33, 0.33, 1], [0.67, 0.67, 1], [1, 1, 1]] },
  ];

  const ANIM_IDS = new Set(ANIM_MODES.map((a) => a.id));
  const BLEND_IDS = new Set(BLEND_MODES.map((b) => b.id));
  const MAX_LAYERS = 6;

  function tc() { return window.TetraColor; }
  function clamp(v, lo, hi) { return v < lo ? lo : v > hi ? hi : v; }
  function esc(s) {
    return String(s ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function sanitizeToken(raw) {
    const s = String(raw ?? "0").trim();
    if (s === "_" || s === "-" || s === "off" || s === "") return "_";
    if (s === "?") return "?";
    if (s.startsWith("?")) {
      const nums = [];
      for (const part of s.slice(1).split(",")) {
        const p = part.trim();
        if (/^\d+$/.test(p)) {
          const n = clamp(parseInt(p, 10), 0, 15);
          if (!nums.includes(n)) nums.push(n);
        }
      }
      nums.sort((a, b) => a - b);
      return nums.length ? `?${nums.join(",")}` : "?";
    }
    const n = parseInt(s, 10);
    return Number.isFinite(n) ? String(clamp(n, 0, 15)) : "0";
  }

  function mapPresetStops(presetId) {
    const hit = GRADIENT_PATTERN_PRESETS.find((p) => p.id === presetId) || GRADIENT_PATTERN_PRESETS[0];
    return hit.grad_map.map(([pos, val, alpha]) => ({ pos, val, alpha }));
  }

  function normGradMap(raw, fallbackPreset) {
    if (!Array.isArray(raw) || !raw.length) return mapPresetStops(fallbackPreset || "sweep");
    const out = raw.slice(0, 16).map((s) => ({
      pos: clamp(Number(s?.pos ?? 0) || 0, 0, 1),
      val: clamp(Number(s?.val ?? 0) || 0, 0, 1),
      alpha: clamp(s?.alpha != null ? Number(s.alpha) : 1, 0, 1),
    }));
    out.sort((a, b) => a.pos - b.pos);
    return out;
  }

  function defaultLayer(idx = 0, overrides = {}) {
    const c = tc();
    const isPal = overrides.source_kind === "palette";
    const id = "ly_" + Math.random().toString(16).slice(2, 8);
    return normalizeLayer(
      {
        id,
        name: idx === 0 ? "Base" : `Overlay ${idx + 1}`,
        enabled: true,
        source_kind: isPal ? "palette" : "gradient",
        palette_id: isPal ? "pal_christmas" : (idx === 0 ? "sunset" : "aurora"),
        linked: true,
        stops: [],
        colors: [],
        blend: "smooth",
        color_space: "rgb",
        preset: isPal ? (idx === 0 ? "alt" : "dots") : (idx === 0 ? "sweep" : "ribbon"),
        tokens: isPal ? (idx === 0 ? ["0", "1"] : ["0", "_", "_", "_", "1", "_", "_", "_"]) : ["0", "1"],
        grad_map: isPal ? [] : mapPresetStops(idx === 0 ? "sweep" : "ribbon"),
        map_blend: "smooth",
        block_size: 1,
        softness: 0,
        random_hold: 0,
        random_seed: 1 + idx * 17,
        anim: idx === 0 ? "scroll" : "scroll",
        speed: idx === 0 ? 0.6 : 1.0,
        scale: 1.0,
        offset: 0.0,
        intensity: 0.75,
        reverse: idx % 2 === 1,
        mirror: false,
        blink: c ? c.normalizeBlink() : { enabled: false, off_chance: 3, on_chance: 15, on_speed: 1, off_speed: 1 },
        opacity: idx === 0 ? 1.0 : 0.85,
        blend_mode: idx === 0 ? "normal" : (isPal ? "normal" : "add"),
        ...overrides,
      },
      idx
    );
  }

  function normalizeLayer(raw, idx = 0) {
    const c = tc();
    const r = raw && typeof raw === "object" ? raw : {};
    const source_kind = r.source_kind === "palette" ? "palette" : "gradient";
    const palette_id = String(r.palette_id || (source_kind === "palette" ? "pal_christmas" : "sunset"));
    const linked = r.linked !== undefined
      ? !!r.linked
      : (palette_id !== "custom" && !(Array.isArray(r.stops) && r.stops.length) && !(Array.isArray(r.colors) && r.colors.length));
    const stops = !linked && Array.isArray(r.stops) && r.stops.length && c ? c.normStops(r.stops) : (Array.isArray(r.stops) && r.stops.length && c ? c.normStops(r.stops) : []);
    const colors = Array.isArray(r.colors) && r.colors.length && c ? c.normColors(r.colors) : [];
    const tokens = Array.isArray(r.tokens) && r.tokens.length
      ? r.tokens.slice(0, 32).map(sanitizeToken)
      : ["0", "1"];
    const preset = String(r.preset || (source_kind === "palette" ? "alt" : "sweep"));
    const grad_map = source_kind === "gradient"
      ? normGradMap(r.grad_map, preset)
      : (Array.isArray(r.grad_map) && r.grad_map.length ? normGradMap(r.grad_map, "sweep") : []);
    return {
      id: String(r.id || `ly_${idx + 1}`),
      name: String(r.name || (idx === 0 ? "Base" : `Overlay ${idx + 1}`)).slice(0, 32),
      enabled: r.enabled !== false,
      source_kind,
      palette_id,
      linked,
      stops,
      colors,
      blend: ["smooth", "linear", "hard"].includes(r.blend) ? r.blend : "smooth",
      color_space: ["rgb", "hsv", "oklab"].includes(r.color_space) ? r.color_space : "rgb",
      preset,
      tokens,
      grad_map,
      map_blend: ["smooth", "linear", "hard"].includes(r.map_blend) ? r.map_blend : "smooth",
      block_size: clamp(Math.round(Number(r.block_size ?? 1) || 1), 1, 64),
      softness: clamp(Number(r.softness ?? 0) || 0, 0, 1),
      random_hold: clamp(Number(r.random_hold ?? 0) || 0, 0, 10),
      random_seed: clamp(Math.round(Number(r.random_seed ?? 1) || 0), 0, 999999),
      anim: ANIM_IDS.has(r.anim) ? r.anim : "static",
      speed: clamp(r.speed != null ? Number(r.speed) : 0.8, 0, 8),
      scale: clamp(r.scale != null ? Number(r.scale) : 1.0, 0.1, 8),
      offset: clamp(r.offset != null ? Number(r.offset) : 0, 0, 1),
      intensity: clamp(r.intensity != null ? Number(r.intensity) : 0.75, 0.05, 1),
      reverse: !!r.reverse,
      mirror: !!r.mirror,
      blink: c
        ? c.normalizeBlink(r.blink)
        : {
            enabled: !!(r.blink && r.blink.enabled),
            off_chance: Number(r.blink?.off_chance ?? 3),
            on_chance: Number(r.blink?.on_chance ?? 15),
            on_speed: Number(r.blink?.on_speed ?? 1),
            off_speed: Number(r.blink?.off_speed ?? 1),
          },
      opacity: clamp(r.opacity != null ? Number(r.opacity) : 1, 0, 1),
      blend_mode: BLEND_IDS.has(r.blend_mode) ? r.blend_mode : "normal",
    };
  }

  function cloneLayer(ly) {
    return {
      ...ly,
      stops: (ly.stops || []).map((s) => ({ pos: s.pos, color: [...s.color] })),
      colors: (ly.colors || []).map((c) => [...c]),
      tokens: [...(ly.tokens || ["0", "1"])],
      grad_map: (ly.grad_map || []).map((s) => ({ pos: s.pos, val: s.val, alpha: s.alpha })),
      blink: ly.blink ? { ...ly.blink } : { enabled: false, off_chance: 3, on_chance: 15, on_speed: 1, off_speed: 1 },
    };
  }

  function ensureLayers(cfg) {
    if (cfg && Array.isArray(cfg.layers) && cfg.layers.length > 0) {
      return cfg.layers.slice(0, MAX_LAYERS).map((ly, i) => normalizeLayer(ly, i));
    }
    const r = cfg || {};
    const sk = r.source_kind === "palette" ? "palette" : "gradient";
    const pid = String(r.palette_id || (sk === "palette" ? "pal_christmas" : "sunset"));
    const linked = pid !== "custom" && !(Array.isArray(r.stops) && r.stops.length) && !(Array.isArray(r.colors) && r.colors.length);
    return [
      normalizeLayer(
        {
          id: "ly_1",
          name: "Base",
          enabled: true,
          source_kind: sk,
          palette_id: pid,
          linked,
          stops: linked ? [] : (r.stops || []),
          colors: linked ? [] : (r.colors || []),
          blend: r.blend || "smooth",
          color_space: r.color_space || "rgb",
          preset: sk === "palette" ? "cycle" : "sweep",
          tokens: ["0", "1", "2", "3"],
          grad_map: mapPresetStops("sweep"),
          anim: (r.blink && r.blink.enabled && Number(r.speed ?? 0.8) <= 0.005)
            ? "blink"
            : (Number(r.speed ?? 0.8) <= 0.005 ? "static" : "scroll"),
          speed: r.speed != null ? Number(r.speed) : 0.6,
          scale: r.scale != null ? Number(r.scale) : 1.0,
          offset: r.offset != null ? Number(r.offset) : 0,
          intensity: r.intensity != null ? Number(r.intensity) : 0.75,
          reverse: !!r.reverse,
          mirror: !!r.mirror,
          blink: r.blink,
          opacity: 1.0,
          blend_mode: "normal",
        },
        0
      ),
    ];
  }

  // ---- Fast JS Pattern Renderer (for live preview canvas & Home card stops) ----
  function hashU32(a, b, c, d) {
    let x = Math.imul(a | 0, 0x9e3779b1) >>> 0;
    x = (x ^ Math.imul(b | 0, 0x85ebca77)) >>> 0;
    x = Math.imul((x >>> 13) ^ x, 0xc2b2ae3d) >>> 0;
    x = (x ^ Math.imul(c | 0, 0x27d4eb2f) ^ (d >>> 0)) >>> 0;
    x = Math.imul((x >>> 16) ^ x, 0x45d9f3b) >>> 0;
    return ((x >>> 16) ^ x) >>> 0;
  }

  function srgbToLin(c) {
    return c <= 0.04045 ? c / 12.92 : Math.pow((c + 0.055) / 1.055, 2.4);
  }

  function linToSrgb(c) {
    if (c <= 0) return 0;
    if (c >= 1) return 1;
    return c <= 0.0031308 ? 12.92 * c : 1.055 * Math.pow(c, 1 / 2.4) - 0.055;
  }

  function srgbToOklab(r, g, b) {
    const rl = srgbToLin(r), gl = srgbToLin(g), bl = srgbToLin(b);
    const l_ = Math.cbrt(0.4122214708 * rl + 0.5363325363 * gl + 0.0514459929 * bl);
    const m_ = Math.cbrt(0.2119034982 * rl + 0.6806995451 * gl + 0.1073969566 * bl);
    const s_ = Math.cbrt(0.0883024619 * rl + 0.2817188376 * gl + 0.6299787005 * bl);
    return [
      0.2104542553 * l_ + 0.7936177850 * m_ - 0.0040720468 * s_,
      1.9779984951 * l_ - 2.4285922050 * m_ + 0.4505937099 * s_,
      0.0259040371 * l_ + 0.7827717662 * m_ - 0.8086757660 * s_,
    ];
  }

  function oklabToSrgb(L, a, b) {
    const l_ = L + 0.3963377774 * a + 0.2158037573 * b;
    const m_ = L - 0.1055613458 * a - 0.0638541728 * b;
    const s_ = L - 0.0894841775 * a - 1.2914855480 * b;
    const l3 = l_ * l_ * l_, m3 = m_ * m_ * m_, s3 = s_ * s_ * s_;
    return [
      linToSrgb(4.0767416621 * l3 - 3.3077115913 * m3 + 0.2309699292 * s3),
      linToSrgb(-1.2684380046 * l3 + 2.6097574011 * m3 - 0.3413193965 * s3),
      linToSrgb(-0.0041960863 * l3 - 0.7034186147 * m3 + 1.7076147010 * s3),
    ];
  }

  function rgb01ToHsv(r, g, b) {
    const mx = Math.max(r, g, b), mn = Math.min(r, g, b), d = mx - mn;
    let h = 0;
    if (d > 0) {
      if (mx === r) h = ((g - b) / d) % 6;
      else if (mx === g) h = (b - r) / d + 2;
      else h = (r - g) / d + 4;
      h = ((h / 6) % 1 + 1) % 1;
    }
    return [h, mx <= 0 ? 0 : d / mx, mx];
  }

  function hsvToRgb01(h, s, v) {
    const h6 = (((h % 1) + 1) % 1) * 6;
    const i = Math.floor(h6) % 6;
    const f = h6 - Math.floor(h6);
    const p = v * (1 - s), q = v * (1 - s * f), t = v * (1 - s * (1 - f));
    if (i === 0) return [v, t, p];
    if (i === 1) return [q, v, p];
    if (i === 2) return [p, v, t];
    if (i === 3) return [p, q, v];
    if (i === 4) return [t, p, v];
    return [v, p, q];
  }

  function lerpColorRgb(c0, c1, f, space) {
    if (f <= 0) return c0;
    if (f >= 1) return c1;
    if (space === "oklab") {
      const o0 = srgbToOklab(c0[0] / 255, c0[1] / 255, c0[2] / 255);
      const o1 = srgbToOklab(c1[0] / 255, c1[1] / 255, c1[2] / 255);
      const rgb = oklabToSrgb(o0[0] + (o1[0] - o0[0]) * f, o0[1] + (o1[1] - o0[1]) * f, o0[2] + (o1[2] - o0[2]) * f);
      return [rgb[0] * 255, rgb[1] * 255, rgb[2] * 255];
    }
    if (space === "hsv") {
      const [h0, s0, v0] = rgb01ToHsv(c0[0] / 255, c0[1] / 255, c0[2] / 255);
      const [h1, s1, v1] = rgb01ToHsv(c1[0] / 255, c1[1] / 255, c1[2] / 255);
      let h;
      if (s0 < 1e-4) h = h1;
      else if (s1 < 1e-4) h = h0;
      else {
        const dh = ((((h1 - h0 + 0.5) % 1) + 1) % 1) - 0.5;
        h = (((h0 + dh * f) % 1) + 1) % 1;
      }
      const rgb = hsvToRgb01(h, s0 + (s1 - s0) * f, v0 + (v1 - v0) * f);
      return [rgb[0] * 255, rgb[1] * 255, rgb[2] * 255];
    }
    return [
      c0[0] + (c1[0] - c0[0]) * f,
      c0[1] + (c1[1] - c0[1]) * f,
      c0[2] + (c1[2] - c0[2]) * f,
    ];
  }

  function sampleSourceRgb(stops, u, blend, colorSpace = "rgb") {
    if (!stops.length) return [255, 190, 100];
    if (stops.length === 1) return stops[0].color;
    const x = clamp(u, 0, 1);
    if (x <= stops[0].pos) return stops[0].color;
    if (x >= stops[stops.length - 1].pos) return stops[stops.length - 1].color;
    let i = 0;
    while (i + 1 < stops.length && stops[i + 1].pos < x) i++;
    const a = stops[i], b = stops[i + 1];
    const span = b.pos - a.pos;
    let f = span <= 1e-6 ? 0 : (x - a.pos) / span;
    if (blend === "hard") f = f < 0.5 ? 0 : 1;
    else if (blend === "smooth") f = 0.5 - 0.5 * Math.cos(f * Math.PI);
    return lerpColorRgb(a.color, b.color, f, colorSpace);
  }

  function sampleGradMap(gm, u, blend) {
    if (!gm.length) return [clamp(u, 0, 1), 1];
    if (gm.length === 1) return [gm[0].val, gm[0].alpha];
    const x = clamp(u, 0, 1);
    if (x <= gm[0].pos) return [gm[0].val, gm[0].alpha];
    if (x >= gm[gm.length - 1].pos) return [gm[gm.length - 1].val, gm[gm.length - 1].alpha];
    let i = 0;
    while (i + 1 < gm.length && gm[i + 1].pos < x) i++;
    const a = gm[i], b = gm[i + 1];
    const span = b.pos - a.pos;
    let f = span <= 1e-6 ? 0 : (x - a.pos) / span;
    if (blend === "hard") f = f < 0.5 ? 0 : 1;
    else if (blend === "smooth") f = 0.5 - 0.5 * Math.cos(f * Math.PI);
    return [a.val + (b.val - a.val) * f, a.alpha + (b.alpha - a.alpha) * f];
  }

  function gradMapToCss(layer) {
    const c = tc();
    const src = c.resolveSourceForConfig(layer);
    const gm = normGradMap(layer.grad_map, layer.preset);
    const parts = [];
    const steps = 28;
    for (let i = 0; i <= steps; i++) {
      const u = i / steps;
      const [sv, sa] = sampleGradMap(gm, u, layer.map_blend);
      const rgb = sampleSourceRgb(src.stops, sv, layer.blend, layer.color_space);
      parts.push(`rgba(${Math.round(rgb[0])},${Math.round(rgb[1])},${Math.round(rgb[2])},${sa.toFixed(2)}) ${((u * 100)).toFixed(1)}%`);
    }
    return `linear-gradient(90deg,${parts.join(",")})`;
  }

  function evalTokenRgba(tokIdx, tokens, cols, idxShiftI, idxShiftF, epoch, seed) {
    const nTok = tokens.length || 1;
    const raw = tokens[((tokIdx % nTok) + nTok) % nTok] || "0";
    if (raw === "_") return [0, 0, 0, 0];
    const nCol = cols.length || 1;
    let baseI = 0;
    if (raw === "?") {
      baseI = hashU32(tokIdx, epoch, seed, 0x51f15e) % nCol;
    } else if (raw.startsWith("?")) {
      const opts = raw.slice(1).split(",").map((x) => parseInt(x, 10)).filter(Number.isFinite);
      baseI = opts.length ? opts[hashU32(tokIdx, epoch, seed, 0xa34131) % opts.length] : 0;
    } else {
      baseI = parseInt(raw, 10) || 0;
    }
    const c0 = cols[(((baseI + idxShiftI) % nCol) + nCol) % nCol];
    if (idxShiftF <= 1e-4) return [c0[0], c0[1], c0[2], 1];
    const c1 = cols[(((baseI + idxShiftI + 1) % nCol) + nCol) % nCol];
    return [
      c0[0] + (c1[0] - c0[0]) * idxShiftF,
      c0[1] + (c1[1] - c0[1]) * idxShiftF,
      c0[2] + (c1[2] - c0[2]) * idxShiftF,
      1,
    ];
  }

  function animBri(anim, ub, tSec, speed, depth, dirSign, p) {
    if (speed <= 1e-6 || anim === "static" || anim === "scroll" || anim === "bounce" || anim === "wave" || anim === "cycle") return 1;
    const floorV = Math.max(0, 1 - depth);
    const span = 1 - floorV;
    const tau = Math.PI * 2;
    if (anim === "breathe") {
      let w = 0.5 - 0.5 * Math.cos(tSec * speed * 0.35 * tau);
      return floorV + span * (w * w * (3 - 2 * w));
    }
    if (anim === "pulse") {
      let w = 0.5 - 0.5 * Math.cos((tSec * speed * 0.45 * dirSign - ub * 1.4) * tau);
      return floorV + span * (w * w * (3 - 2 * w));
    }
    if (anim === "twinkle") {
      const h1 = (hashU32(p, 1, 7, 13) & 0xffff) / 65535;
      const h2 = (hashU32(p, 11, 29, 41) & 0xffff) / 65535;
      const s = 0.5 + 0.5 * Math.sin(tSec * speed * (1.2 + 2.2 * h2) + h1 * tau);
      return floorV + span * s * s;
    }
    if (anim === "strobe") {
      const ph = ((tSec * speed * 1.8) % 1 + 1) % 1;
      const duty = 0.25 + 0.35 * (1 - depth);
      return ph < duty ? 1 : floorV;
    }
    return 1;
  }

  function composite(acc, off, sr, sg, sb, sa, mode) {
    const dr = acc[off], dg = acc[off + 1], db = acc[off + 2];
    if (sa <= 1e-5) {
      if (mode === "mask") { acc[off] = 0; acc[off + 1] = 0; acc[off + 2] = 0; }
      return;
    }
    if (mode === "add") {
      acc[off] = Math.min(255, dr + sr * sa);
      acc[off + 1] = Math.min(255, dg + sg * sa);
      acc[off + 2] = Math.min(255, db + sb * sa);
    } else if (mode === "screen") {
      acc[off] = 255 * (1 - (1 - dr / 255) * (1 - (sr / 255) * sa));
      acc[off + 1] = 255 * (1 - (1 - dg / 255) * (1 - (sg / 255) * sa));
      acc[off + 2] = 255 * (1 - (1 - db / 255) * (1 - (sb / 255) * sa));
    } else if (mode === "multiply") {
      const inv = 1 - sa;
      acc[off] = dr * (inv + (sr / 255) * sa);
      acc[off + 1] = dg * (inv + (sg / 255) * sa);
      acc[off + 2] = db * (inv + (sb / 255) * sa);
    } else if (mode === "max") {
      acc[off] = Math.max(dr, sr * sa);
      acc[off + 1] = Math.max(dg, sg * sa);
      acc[off + 2] = Math.max(db, sb * sa);
    } else if (mode === "subtract") {
      acc[off] = Math.max(0, dr - sr * sa);
      acc[off + 1] = Math.max(0, dg - sg * sa);
      acc[off + 2] = Math.max(0, db - sb * sa);
    } else if (mode === "mask") {
      const lum = ((0.299 * sr + 0.587 * sg + 0.114 * sb) / 255) * sa;
      acc[off] = dr * lum;
      acc[off + 1] = dg * lum;
      acc[off + 2] = db * lum;
    } else {
      const inv = 1 - sa;
      acc[off] = dr * inv + sr * sa;
      acc[off + 1] = dg * inv + sg * sa;
      acc[off + 2] = db * inv + sb * sa;
    }
  }

  function evalPatternFrame(layers, count, tSec, blinkStore = null) {
    const c = tc();
    const acc = new Float32Array(count * 3);
    if (!c || count <= 0) return acc;
    const denom = count > 1 ? count - 1 : 1;
    const tau = Math.PI * 2;
    for (let li = 0; li < layers.length; li++) {
      const ly = layers[li];
      if (!ly || !ly.enabled) continue;
      const opacity = clamp(ly.opacity ?? 1, 0, 1);
      if (opacity <= 1e-4 && ly.blend_mode !== "mask") continue;
      const anim = ly.anim || "static";
      const blinkActive = anim === "blink" || !!(ly.blink && ly.blink.enabled);
      const blinkLum = (blinkActive && blinkStore && typeof c.stepBlinkState === "function")
        ? c.stepBlinkState(blinkStore, `${ly.id || li}`, count, tSec, ly.blink)
        : null;
      const speed = (anim === "static" || anim === "blink") ? 0 : Math.max(0, Number(ly.speed ?? 0));
      const depth = clamp(Number(ly.intensity ?? 0.75), 0.05, 1);
      const dir = ly.reverse ? -1 : 1;
      const mirror = !!ly.mirror;
      const offset = ((Number(ly.offset ?? 0) % 1) + 1) % 1;
      const src = c.resolveSourceForConfig(ly);

      if (src.kind === "palette") {
        const cols = src.colors;
        const toks = ly.tokens && ly.tokens.length ? ly.tokens : ["0", "1"];
        const nTok = toks.length;
        const block = Math.max(1, Number(ly.block_size ?? 1));
        const halfEdge = 0.5 * clamp(Number(ly.softness ?? 0), 0, 1);
        const rHold = Number(ly.random_hold ?? 0);
        const epoch = rHold > 0 ? Math.floor(tSec / rHold) : 0;
        const seed = Number(ly.random_seed ?? 1);
        let idxI = 0, idxF = 0;
        if (anim === "cycle" && speed > 1e-6) {
          const sv = tSec * speed * 1.15 * dir;
          idxI = Math.floor(sv);
          idxF = sv - idxI;
        }
        let shift = offset * nTok;
        if (anim === "scroll" && speed > 1e-6) shift += tSec * speed * 2.2 * dir;
        else if (anim === "bounce" && speed > 1e-6) {
          const amp = Math.max(1, (count / block) * 0.45 * depth + nTok * 0.5);
          shift += Math.sin(tSec * speed * 0.25 * tau * dir) * amp;
        }
        const waveOn = anim === "wave" && speed > 1e-6;
        const waveAmp = (0.6 + 2.4 * depth) * (nTok * 0.35 + 0.5);
        const wavePh = tSec * speed * 0.5 * tau * dir;
        const halfPx = (count - 1) * 0.5;
        for (let p = 0; p < count; p++) {
          const px = mirror && count > 1 ? halfPx - Math.abs(p - halfPx) : p;
          const ub = count > 1 ? px / denom : 0.5;
          let pos = px / block - shift;
          if (waveOn) pos += Math.sin(ub * tau * 1.5 - wavePh) * waveAmp;
          const ti = Math.floor(pos);
          const frac = pos - ti;
          let [sr, sg, sb, sa] = evalTokenRgba(ti, toks, cols, idxI, idxF, epoch, seed);
          if (halfEdge > 1e-4) {
            if (frac < halfEdge) {
              const f = 0.5 + 0.5 * (frac / halfEdge);
              const pr = evalTokenRgba(ti - 1, toks, cols, idxI, idxF, epoch, seed);
              sr = pr[0] + (sr - pr[0]) * f;
              sg = pr[1] + (sg - pr[1]) * f;
              sb = pr[2] + (sb - pr[2]) * f;
              sa = pr[3] + (sa - pr[3]) * f;
            } else if (frac > 1 - halfEdge) {
              const f = 0.5 + 0.5 * ((1 - frac) / halfEdge);
              const nr = evalTokenRgba(ti + 1, toks, cols, idxI, idxF, epoch, seed);
              sr = nr[0] + (sr - nr[0]) * f;
              sg = nr[1] + (sg - nr[1]) * f;
              sb = nr[2] + (sb - nr[2]) * f;
              sa = nr[3] + (sa - nr[3]) * f;
            }
          }
          const bm = animBri(anim, ub, tSec, speed, depth, dir, p) * (blinkLum ? blinkLum[p] : 1);
          composite(acc, p * 3, sr * bm, sg * bm, sb * bm, sa * opacity, ly.blend_mode);
        }
      } else {
        const stops = src.stops;
        const gm = normGradMap(ly.grad_map, ly.preset);
        const endsMatch = Math.abs(stops[0].color[0] - stops[stops.length - 1].color[0]) +
          Math.abs(stops[0].color[1] - stops[stops.length - 1].color[1]) +
          Math.abs(stops[0].color[2] - stops[stops.length - 1].color[2]) <= 12;
        const srcFold = ly.blend !== "hard" && !endsMatch && stops.length > 1;
        const gmEndsMatch = Math.abs(gm[0].val - gm[gm.length - 1].val) <= 0.04 && Math.abs(gm[0].alpha - gm[gm.length - 1].alpha) <= 0.04;
        const gmFold = ly.map_blend !== "hard" && !gmEndsMatch && gm.length > 1;
        const scale = Math.max(0.1, Number(ly.scale ?? 1));
        let phase = offset;
        if (anim === "scroll" && speed > 1e-6) phase += tSec * speed * 0.25 * dir;
        else if (anim === "bounce" && speed > 1e-6) phase += Math.sin(tSec * speed * 0.22 * tau * dir) * (0.45 * depth);
        const cycShift = anim === "cycle" && speed > 1e-6 ? tSec * speed * 0.22 * dir : 0;
        const waveOn = anim === "wave" && speed > 1e-6;
        const wavePh = tSec * speed * 0.55 * dir;
        const isStaticSpan = (["static", "blink", "breathe", "pulse", "twinkle", "cycle", "strobe"].includes(anim) || speed <= 1e-6) && scale <= 1 && offset <= 1e-6;
        for (let p = 0; p < count; p++) {
          let ub = count > 1 ? p / denom : 0.5;
          if (mirror) ub = 1 - Math.abs(2 * ub - 1);
          let u;
          if (isStaticSpan) {
            u = clamp(ub * scale, 0, 1);
          } else {
            let ur = ub * scale - phase;
            if (waveOn) ur += (0.22 * Math.sin(ub * scale * tau + wavePh) + 0.14 * Math.sin(ub * scale * 1.73 * tau - wavePh * 1.31 + 1.1)) * depth;
            const w = ((ur % 1) + 1) % 1;
            u = gmFold ? 1 - Math.abs(2 * w - 1) : w;
          }
          let [sv, sa] = sampleGradMap(gm, u, ly.map_blend);
          if (cycShift !== 0) {
            const cw = (((sv + cycShift) % 1) + 1) % 1;
            sv = srcFold ? 1 - Math.abs(2 * cw - 1) : cw;
          }
          const rgb = sampleSourceRgb(stops, sv, ly.blend, ly.color_space);
          const bm = animBri(anim, ub, tSec, speed, depth, dir, p) * (blinkLum ? blinkLum[p] : 1);
          composite(acc, p * 3, rgb[0] * bm, rgb[1] * bm, rgb[2] * bm, sa * opacity, ly.blend_mode);
        }
      }
    }
    return acc;
  }

  function getPatternCardStops(cfg) {
    const layers = ensureLayers(cfg);
    const buf = evalPatternFrame(layers, 12, 0.35);
    const stops = [];
    for (let i = 0; i < 4; i++) {
      const idx = Math.round((i / 3) * 11) * 3;
      stops.push([Math.round(buf[idx]), Math.round(buf[idx + 1]), Math.round(buf[idx + 2])]);
    }
    return stops;
  }

  function layerMiniCss(ly) {
    const c = tc();
    const src = c.resolveSourceForConfig(ly);
    if (src.kind === "palette") return c.colorsToCssSwatches(src.colors);
    return gradMapToCss(ly);
  }

  // ---- Interactive Pattern & Layer Editor ----
  function mountPatternEditor(containerEl, options = {}) {
    if (!containerEl || !tc()) return null;
    const onChange = typeof options.onChange === "function" ? options.onChange : () => {};

    let cfg = tc().normalizeColorFx(options.config);
    let layers = ensureLayers(cfg);
    cfg.layers = layers;
    let selectedLayerIdx = 0;
    let selectedTokenIdx = 0;
    let selectedMapIdx = 0;
    let selectedSrcIdx = 0;
    let srcEditorOpen = false;
    let draggingSlider = false;
    let draggingPin = false;
    let previewPaused = false;
    let previewRaf = 0;
    let previewT0 = performance.now();
    const blinkStore = new Map();

    const root = document.createElement("div");
    root.className = "tpat-root";
    root.innerHTML = `
      <div class="tpat-preview-wrap">
        <canvas class="tpat-preview-canvas" width="360" height="26"></canvas>
        <div class="tpat-preview-meta">
          <span class="muted tpat-preview-label">Preview</span>
          <button type="button" class="btn btn-sm btn-subtle tpat-btn-preview-toggle" style="padding:1px 7px; font-size:0.68rem;">Pause</button>
        </div>
      </div>

      <div class="tpat-layers-box">
        <div class="tpat-section-head">
          <strong class="tpat-layers-title">Layers</strong>
          <button type="button" class="btn btn-sm btn-subtle tpat-btn-add-layer">+ Add Layer</button>
        </div>
        <div class="tpat-layers-list"></div>
      </div>

      <div class="tpat-inspector">
        <div class="tpat-insp-top">
          <input type="text" class="tpat-inp-name" maxlength="32" placeholder="Layer name" />
          <div class="mode-pills tpat-kind-pills" style="margin:0;">
            <button type="button" class="pill active" data-skind="gradient">Gradient</button>
            <button type="button" class="pill" data-skind="palette">Palette</button>
          </div>
          <span class="badge tpat-link-badge" title="Color source link status"></span>
        </div>

        <div class="tgfx-pal-strip tpat-src-strip" title="Link to an existing gradient or palette (right-click saved to delete)"></div>

        <!-- Discrete Palette Source Editor -->
        <div class="tpat-pal-src hidden">
          <div class="tpat-swatch-list"></div>
          <div class="btn-row" style="gap:5px; margin-top:6px; flex-wrap:wrap;">
            <button type="button" class="btn btn-sm btn-subtle tpat-btn-add-color">+ Color</button>
            <button type="button" class="btn btn-sm btn-subtle tpat-btn-rand-colors">Random</button>
            <button type="button" class="btn btn-sm btn-subtle tpat-btn-update-pal hidden" style="margin-left:auto;">Update Linked</button>
            <button type="button" class="btn btn-sm btn-subtle tpat-btn-save-pal">+ Save Palette</button>
          </div>
        </div>

        <!-- Gradient Source Editor (compact preview + expandable pins) -->
        <div class="tpat-grad-src">
          <div class="tpat-grad-src-row">
            <div class="tpat-grad-src-bar"></div>
            <button type="button" class="btn btn-sm btn-subtle tpat-btn-toggle-src">Edit Gradient</button>
          </div>
          <div class="tpat-grad-src-edit hidden">
            <div class="tgfx-bar-outer" style="padding:4px 6px;">
              <div class="tgfx-bar tpat-src-bar" title="Click to add stop · Drag to move · Click pin to edit color"></div>
            </div>
            <div class="btn-row" style="gap:5px; flex-wrap:wrap;">
              <button type="button" class="btn btn-sm tpat-btn-edit-src-pin">Edit Color</button>
              <button type="button" class="btn btn-sm btn-subtle tpat-btn-del-src-pin">Remove</button>
              <button type="button" class="btn btn-sm btn-subtle tpat-btn-even-src">Even</button>
              <button type="button" class="btn btn-sm btn-subtle tpat-btn-flip-src">Flip</button>
              <button type="button" class="btn btn-sm btn-subtle tpat-btn-rand-src">Random</button>
              <button type="button" class="btn btn-sm btn-subtle tpat-btn-update-grad hidden" style="margin-left:auto;">Update Linked</button>
              <button type="button" class="btn btn-sm btn-subtle tpat-btn-save-grad">+ Save Gradient</button>
            </div>
          </div>
        </div>

        <!-- Discrete Palette Pattern Editor -->
        <div class="tpat-pal-pattern hidden">
          <div class="tpat-section-head">
            <span class="muted" style="font-size:0.74rem; font-weight:600;">Palette Pattern</span>
            <span class="muted tpat-tok-count" style="font-size:0.7rem;"></span>
          </div>
          <div class="tpat-preset-row tpat-pal-presets"></div>
          <div class="tpat-token-strip"></div>
          <div class="tpat-token-add-row"></div>
          <div class="tpat-token-tools btn-row" style="gap:4px; margin-top:5px; flex-wrap:wrap;">
            <button type="button" class="btn btn-sm btn-subtle tpat-tok-left" title="Move selected slot left">&larr;</button>
            <button type="button" class="btn btn-sm btn-subtle tpat-tok-right" title="Move selected slot right">&rarr;</button>
            <button type="button" class="btn btn-sm btn-subtle tpat-tok-del" title="Remove selected slot">Remove</button>
            <button type="button" class="btn btn-sm btn-subtle tpat-tok-dup" title="Double pattern length">&times;2</button>
            <button type="button" class="btn btn-sm btn-subtle tpat-tok-clear" title="Reset to [1]">Clear</button>
          </div>
          <div class="tpat-rand-subset hidden">
            <span class="muted" style="font-size:0.72rem; margin-right:4px;">Random picks from:</span>
            <div class="tpat-rand-subset-pills"></div>
          </div>
          <div class="inline-sliders tpat-sliders-compact">
            <label>
              <span>Block Size <strong class="tpat-val-block">1 LED</strong></span>
              <input type="range" class="tpat-sl-block" min="1" max="32" step="1" value="1" />
            </label>
            <label>
              <span>Edge Softness <strong class="tpat-val-soft">0%</strong></span>
              <input type="range" class="tpat-sl-soft" min="0" max="100" step="1" value="0" />
            </label>
            <label class="tpat-wrap-rhold hidden">
              <span style="display:flex; justify-content:space-between; align-items:center; gap:6px;">
                <span>Random Hold <strong class="tpat-val-rhold">Static</strong></span>
                <button type="button" class="btn btn-sm btn-subtle tpat-btn-reroll" style="padding:1px 6px; font-size:0.66rem;">Re-roll</button>
              </span>
              <input type="range" class="tpat-sl-rhold" min="0" max="100" step="2" value="0" />
            </label>
          </div>
        </div>

        <!-- Gradient Pattern Editor (Gradient of Gradient) -->
        <div class="tpat-grad-pattern">
          <div class="tpat-section-head">
            <span class="muted" style="font-size:0.74rem; font-weight:600;">Gradient Pattern (maps positions in source gradient)</span>
            <span class="muted tpat-map-info" style="font-size:0.7rem;"></span>
          </div>
          <div class="tpat-preset-row tpat-grad-presets"></div>
          <div class="tgfx-bar-outer tpat-map-outer">
            <div class="tgfx-bar tpat-map-bar" title="Click to add stop · Drag pins to reposition along strip"></div>
          </div>
          <div class="inline-sliders tpat-sliders-compact" style="margin-top:4px; padding-top:4px; border-top:none;">
            <label>
              <span>Source Pos <strong class="tpat-val-mval">0%</strong></span>
              <input type="range" class="tpat-sl-mval tpat-grad-slider" min="0" max="100" step="1" value="0" />
            </label>
            <label>
              <span>Pin Opacity <strong class="tpat-val-malpha">100%</strong></span>
              <input type="range" class="tpat-sl-malpha" min="0" max="100" step="1" value="100" />
            </label>
            <label>
              <span>Pattern Blend</span>
              <select class="tpat-sel-mblend" style="padding:4px 7px;">
                <option value="smooth">Smooth</option>
                <option value="linear">Linear</option>
                <option value="hard">Stepped</option>
              </select>
            </label>
            <div style="display:flex; align-items:flex-end;">
              <button type="button" class="btn btn-sm btn-subtle tpat-btn-del-map">Remove Stop</button>
            </div>
          </div>
          <div class="inline-sliders tpat-sliders-compact">
            <label>
              <span>Repeats <strong class="tpat-val-scale">1.00x</strong></span>
              <input type="range" class="tpat-sl-scale" min="10" max="800" step="5" value="100" />
            </label>
            <label>
              <span>Source Blend</span>
              <select class="tpat-sel-sblend" style="padding:4px 7px;">
                <option value="smooth">Smooth</option>
                <option value="linear">Linear</option>
                <option value="hard">Hard</option>
              </select>
            </label>
            <label>
              <span>Color Space</span>
              <select class="tpat-sel-cspace" style="padding:4px 7px;">
                <option value="rgb">RGB</option>
                <option value="oklab">OKLab</option>
                <option value="hsv">HSV</option>
              </select>
            </label>
          </div>
        </div>

        <!-- Motion & Layering -->
        <div class="inline-sliders tpat-sliders-compact tpat-motion-box">
          <label>
            <span>Animation</span>
            <select class="tpat-sel-anim" style="padding:4px 7px;">
              ${ANIM_MODES.map((a) => `<option value="${a.id}">${a.label}</option>`).join("")}
            </select>
          </label>
          <label>
            <span style="display:flex; justify-content:space-between; align-items:center; gap:4px;">
              <span>Speed <strong class="tpat-val-speed">0.60x</strong></span>
              <span style="display:inline-flex; gap:4px;">
                <button type="button" class="btn btn-sm btn-subtle tpat-btn-static" style="padding:1px 6px; font-size:0.66rem;">Static</button>
                <button type="button" class="btn btn-sm btn-subtle tpat-btn-blink" style="padding:1px 6px; font-size:0.66rem;" title="Static colors with stateful random fade-off / fade-on">Blink</button>
              </span>
            </span>
            <input type="range" class="tpat-sl-speed" min="0" max="800" step="5" value="60" />
          </label>
          <label>
            <span>Offset <strong class="tpat-val-offset">0%</strong></span>
            <input type="range" class="tpat-sl-offset" min="0" max="100" step="1" value="0" />
          </label>
          <label class="tpat-wrap-depth">
            <span>Depth <strong class="tpat-val-depth">75%</strong></span>
            <input type="range" class="tpat-sl-depth" min="5" max="100" step="1" value="75" />
          </label>
          <label>
            <span>Layer Opacity <strong class="tpat-val-opacity">100%</strong></span>
            <input type="range" class="tpat-sl-opacity" min="0" max="100" step="1" value="100" />
          </label>
          <label>
            <span>Blend Mode</span>
            <select class="tpat-sel-bmode" style="padding:4px 7px;">
              ${BLEND_MODES.map((b) => `<option value="${b.id}">${b.label}</option>`).join("")}
            </select>
          </label>
          <div class="btn-row" style="align-items:center; gap:12px; padding-top:10px; flex-wrap:wrap;">
            <label class="checkbox-row" style="margin:0;"><input type="checkbox" class="tpat-cb-rev" /><span>Reverse</span></label>
            <label class="checkbox-row" style="margin:0;"><input type="checkbox" class="tpat-cb-mir" /><span>Mirror</span></label>
            <label class="checkbox-row" style="margin:0;" title="LEDs stay steady and randomly fade off &amp; back on"><input type="checkbox" class="tpat-cb-blink" /><span>Blink</span></label>
          </div>
        </div>

        <!-- Stateful Blink Settings -->
        <div class="tpat-blink-box hidden">
          <div class="tpat-subhead">
            <strong>Stateful Blink</strong>
            <span class="muted" style="font-size:0.72rem;">Steady LEDs randomly fade off &amp; stay off, then fade back on</span>
          </div>
          <div class="inline-sliders tpat-sliders-compact" style="margin-top:4px; padding-top:6px;">
            <label>
              <span>Fade-Off Chance <strong class="tpat-val-boff-ch">3.0%/s</strong></span>
              <input type="range" class="tpat-sl-boff-ch" min="0" max="100" step="1" value="50" />
            </label>
            <label>
              <span>Fade-On Chance <strong class="tpat-val-bon-ch">15%/s</strong></span>
              <input type="range" class="tpat-sl-bon-ch" min="0" max="100" step="1" value="73" />
            </label>
            <label>
              <span>Fade-On Speed <strong class="tpat-val-bon-spd">1.00x</strong></span>
              <input type="range" class="tpat-sl-bon-spd" min="0" max="100" step="1" value="50" />
            </label>
            <label>
              <span>Fade-Off Speed <strong class="tpat-val-boff-spd">1.00x</strong></span>
              <input type="range" class="tpat-sl-boff-spd" min="0" max="100" step="1" value="50" />
            </label>
          </div>
        </div>
      </div>
    `;

    containerEl.innerHTML = "";
    containerEl.appendChild(root);

    const q = (sel) => root.querySelector(sel);
    const canvas = q(".tpat-preview-canvas");
    const ctx2d = canvas.getContext("2d");
    const btnPreviewToggle = q(".tpat-btn-preview-toggle");
    const layersTitle = q(".tpat-layers-title");
    const btnAddLayer = q(".tpat-btn-add-layer");
    const layersList = q(".tpat-layers-list");
    const inpName = q(".tpat-inp-name");
    const kindPills = q(".tpat-kind-pills");
    const linkBadge = q(".tpat-link-badge");
    const srcStrip = q(".tpat-src-strip");
    const palSrc = q(".tpat-pal-src");
    const swatchList = q(".tpat-swatch-list");
    const btnUpdatePal = q(".tpat-btn-update-pal");
    const gradSrc = q(".tpat-grad-src");
    const gradSrcBar = q(".tpat-grad-src-bar");
    const btnToggleSrc = q(".tpat-btn-toggle-src");
    const gradSrcEdit = q(".tpat-grad-src-edit");
    const srcBar = q(".tpat-src-bar");
    const btnDelSrcPin = q(".tpat-btn-del-src-pin");
    const btnUpdateGrad = q(".tpat-btn-update-grad");
    const palPattern = q(".tpat-pal-pattern");
    const tokCount = q(".tpat-tok-count");
    const palPresetsEl = q(".tpat-pal-presets");
    const tokenStrip = q(".tpat-token-strip");
    const tokenAddRow = q(".tpat-token-add-row");
    const randSubsetWrap = q(".tpat-rand-subset");
    const randSubsetPills = q(".tpat-rand-subset-pills");
    const slBlock = q(".tpat-sl-block");
    const valBlock = q(".tpat-val-block");
    const slSoft = q(".tpat-sl-soft");
    const valSoft = q(".tpat-val-soft");
    const wrapRhold = q(".tpat-wrap-rhold");
    const slRhold = q(".tpat-sl-rhold");
    const valRhold = q(".tpat-val-rhold");
    const gradPattern = q(".tpat-grad-pattern");
    const mapInfo = q(".tpat-map-info");
    const gradPresetsEl = q(".tpat-grad-presets");
    const mapBar = q(".tpat-map-bar");
    const slMval = q(".tpat-sl-mval");
    const valMval = q(".tpat-val-mval");
    const slMalpha = q(".tpat-sl-malpha");
    const valMalpha = q(".tpat-val-malpha");
    const selMblend = q(".tpat-sel-mblend");
    const btnDelMap = q(".tpat-btn-del-map");
    const slScale = q(".tpat-sl-scale");
    const valScale = q(".tpat-val-scale");
    const selSblend = q(".tpat-sel-sblend");
    const selCspace = q(".tpat-sel-cspace");
    const selAnim = q(".tpat-sel-anim");
    const slSpeed = q(".tpat-sl-speed");
    const valSpeed = q(".tpat-val-speed");
    const slOffset = q(".tpat-sl-offset");
    const valOffset = q(".tpat-val-offset");
    const wrapDepth = q(".tpat-wrap-depth");
    const slDepth = q(".tpat-sl-depth");
    const valDepth = q(".tpat-val-depth");
    const slOpacity = q(".tpat-sl-opacity");
    const valOpacity = q(".tpat-val-opacity");
    const selBmode = q(".tpat-sel-bmode");
    const cbRev = q(".tpat-cb-rev");
    const cbMir = q(".tpat-cb-mir");
    const cbBlink = q(".tpat-cb-blink");
    const btnBlink = q(".tpat-btn-blink");
    const blinkBox = q(".tpat-blink-box");
    const slBoffCh = q(".tpat-sl-boff-ch");
    const valBoffCh = q(".tpat-val-boff-ch");
    const slBonCh = q(".tpat-sl-bon-ch");
    const valBonCh = q(".tpat-val-bon-ch");
    const slBonSpd = q(".tpat-sl-bon-spd");
    const valBonSpd = q(".tpat-val-bon-spd");
    const slBoffSpd = q(".tpat-sl-boff-spd");
    const valBoffSpd = q(".tpat-val-boff-spd");

    let customEditBaseId = ""; // tracks original custom saved palette/gradient id when editing inline so "Update Linked" can overwrite it

    function curLayer() {
      if (selectedLayerIdx >= layers.length) selectedLayerIdx = Math.max(0, layers.length - 1);
      return layers[selectedLayerIdx];
    }

    function syncTopLevelFromBase() {
      const base = layers.find((l) => l.enabled) || layers[0];
      if (!base) return;
      cfg.source_kind = base.source_kind;
      cfg.palette_id = base.palette_id;
      cfg.stops = base.linked ? [] : (base.stops || []).map((s) => ({ pos: s.pos, color: [...s.color] }));
      cfg.colors = base.linked ? [] : (base.colors || []).map((c) => [...c]);
      cfg.blend = base.blend;
      cfg.color_space = base.color_space;
      cfg.speed = base.anim === "blink" ? 0 : base.speed;
      cfg.blink = tc().normalizeBlink(base.blink);
      cfg.layers = layers.map(cloneLayer);
    }

    function applyEntryToLayer(ly, entry, c) {
      if (!entry) return;
      if (c.isServerSyncedSource(entry)) {
        ly.palette_id = entry.id;
        ly.linked = true;
        ly.stops = [];
        ly.colors = [];
      } else {
        ly.palette_id = "custom";
        ly.linked = false;
        if (ly.source_kind === "palette") {
          ly.colors = c.normColors(entry.colors || c.colorsFromStops(entry.stops));
          ly.stops = [];
        } else {
          ly.stops = c.normStops(entry.stops || c.stopsFromColors(entry.colors));
          ly.colors = [];
        }
      }
    }

    function emit(isFinal) {
      syncTopLevelFromBase();
      if (previewPaused) startPreview();
      const c = tc();
      const raw = { ...cfg, layers: layers.map(cloneLayer) };
      const out = c && typeof c.inlineLocalSourcesForSend === "function" ? c.inlineLocalSourcesForSend(raw) : raw;
      onChange(out, isFinal);
    }

    function detachLayerSourceForEdit(ly) {
      const src = tc().resolveSourceForConfig(ly);
      if (ly.linked && src.custom && ly.palette_id !== "custom") {
        customEditBaseId = ly.palette_id;
      } else if (ly.linked) {
        customEditBaseId = "";
      }
      if (ly.source_kind === "palette") {
        if (!ly.colors || !ly.colors.length) ly.colors = src.colors.map((c) => [...c]);
      } else {
        if (!ly.stops || !ly.stops.length) ly.stops = src.stops.map((s) => ({ pos: s.pos, color: [...s.color] }));
      }
      ly.linked = false;
      ly.palette_id = "custom";
    }

    function drawPreview(now) {
      previewRaf = 0;
      if (!canvas.isConnected || canvas.offsetParent === null || document.visibilityState !== "visible") return;
      const tSec = (now - previewT0) / 1000;
      const n = 72;
      const buf = evalPatternFrame(layers, n, tSec, blinkStore);
      const w = canvas.width;
      const h = canvas.height;
      ctx2d.fillStyle = "#080b12";
      ctx2d.fillRect(0, 0, w, h);
      const cell = w / n;
      for (let i = 0; i < n; i++) {
        const r = Math.round(buf[i * 3]);
        const g = Math.round(buf[i * 3 + 1]);
        const b = Math.round(buf[i * 3 + 2]);
        ctx2d.fillStyle = `rgb(${r},${g},${b})`;
        ctx2d.fillRect(Math.floor(i * cell), 2, Math.max(1, Math.ceil(cell) - 1), h - 4);
      }
      if (!previewPaused) {
        previewRaf = requestAnimationFrame(drawPreview);
      }
    }

    function startPreview() {
      if (previewRaf) return;
      previewRaf = requestAnimationFrame(drawPreview);
    }

    function pausePreview() {
      if (previewRaf) {
        cancelAnimationFrame(previewRaf);
        previewRaf = 0;
      }
    }

    function renderLayersList() {
      layersTitle.textContent = `Layers (${layers.length}/${MAX_LAYERS})`;
      btnAddLayer.disabled = layers.length >= MAX_LAYERS;
      layersList.innerHTML = layers
        .map((ly, idx) => {
          const src = tc().resolveSourceForConfig(ly);
          const baseAnimLbl = (ANIM_MODES.find((a) => a.id === ly.anim) || ANIM_MODES[0]).label;
          const animLbl = (ly.blink && ly.blink.enabled && ly.anim !== "blink") ? `${baseAnimLbl} + Blink` : baseAnimLbl;
          const bLbl = idx === 0 ? "Base" : (BLEND_MODES.find((b) => b.id === ly.blend_mode)?.label || ly.blend_mode);
          const meta = `${ly.source_kind === "palette" ? "Palette" : "Gradient"} · ${src.name} · ${animLbl} · ${bLbl}`;
          return `
            <div class="tpat-layer-row ${idx === selectedLayerIdx ? "active" : ""} ${ly.enabled ? "" : "is-muted"}" data-lidx="${idx}">
              <button type="button" class="tpat-layer-eye" data-lidx="${idx}" title="${ly.enabled ? "Hide layer" : "Show layer"}">${ly.enabled ? "&#9673;" : "&#9675;"}</button>
              <span class="tpat-layer-swatch" style="--sw:${layerMiniCss(ly)};"></span>
              <span class="tpat-layer-info">
                <strong class="tpat-layer-name">${esc(ly.name)}</strong>
                <span class="muted tpat-layer-meta">${esc(meta)}</span>
              </span>
              <span class="tpat-layer-acts">
                <button type="button" class="tpat-mini-btn tpat-ly-up" data-lidx="${idx}" ${idx === 0 ? "disabled" : ""} title="Move down (towards base)">&uarr;</button>
                <button type="button" class="tpat-mini-btn tpat-ly-dn" data-lidx="${idx}" ${idx === layers.length - 1 ? "disabled" : ""} title="Move up (towards top)">&darr;</button>
                <button type="button" class="tpat-mini-btn tpat-ly-dup" data-lidx="${idx}" ${layers.length >= MAX_LAYERS ? "disabled" : ""} title="Duplicate layer">&#10697;</button>
                <button type="button" class="tpat-mini-btn tpat-ly-del" data-lidx="${idx}" ${layers.length <= 1 ? "disabled" : ""} title="Delete layer">&times;</button>
              </span>
            </div>`;
        })
        .join("");

      layersList.querySelectorAll(".tpat-layer-row").forEach((row) => {
        row.addEventListener("click", (ev) => {
          if (ev.target.closest("button")) return;
          selectedLayerIdx = +row.dataset.lidx;
          selectedTokenIdx = 0;
          selectedMapIdx = 0;
          selectedSrcIdx = 0;
          customEditBaseId = "";
          renderAll();
        });
      });
      layersList.querySelectorAll(".tpat-layer-eye").forEach((btn) => {
        btn.addEventListener("click", () => {
          const i = +btn.dataset.lidx;
          layers[i].enabled = !layers[i].enabled;
          renderLayersList();
          emit(true);
        });
      });
      layersList.querySelectorAll(".tpat-ly-up").forEach((btn) => {
        btn.addEventListener("click", () => {
          const i = +btn.dataset.lidx;
          if (i <= 0) return;
          [layers[i - 1], layers[i]] = [layers[i], layers[i - 1]];
          if (selectedLayerIdx === i) selectedLayerIdx = i - 1;
          else if (selectedLayerIdx === i - 1) selectedLayerIdx = i;
          renderAll();
          emit(true);
        });
      });
      layersList.querySelectorAll(".tpat-ly-dn").forEach((btn) => {
        btn.addEventListener("click", () => {
          const i = +btn.dataset.lidx;
          if (i >= layers.length - 1) return;
          [layers[i + 1], layers[i]] = [layers[i], layers[i + 1]];
          if (selectedLayerIdx === i) selectedLayerIdx = i + 1;
          else if (selectedLayerIdx === i + 1) selectedLayerIdx = i;
          renderAll();
          emit(true);
        });
      });
      layersList.querySelectorAll(".tpat-ly-dup").forEach((btn) => {
        btn.addEventListener("click", () => {
          if (layers.length >= MAX_LAYERS) return;
          const i = +btn.dataset.lidx;
          const copy = cloneLayer(layers[i]);
          copy.id = "ly_" + Math.random().toString(16).slice(2, 8);
          copy.name = `${copy.name} Copy`.slice(0, 32);
          copy.random_seed = (copy.random_seed + 31) % 999999;
          layers.splice(i + 1, 0, copy);
          selectedLayerIdx = i + 1;
          renderAll();
          emit(true);
        });
      });
      layersList.querySelectorAll(".tpat-ly-del").forEach((btn) => {
        btn.addEventListener("click", () => {
          if (layers.length <= 1) return;
          const i = +btn.dataset.lidx;
          layers.splice(i, 1);
          if (selectedLayerIdx >= layers.length) selectedLayerIdx = layers.length - 1;
          customEditBaseId = "";
          renderAll();
          emit(true);
        });
      });
    }

    function renderSourceStrip() {
      const ly = curLayer();
      const c = tc();
      const list = c.getAllSources(ly.source_kind);
      const src = c.resolveSourceForConfig(ly);
      linkBadge.textContent = ly.linked && src.linked ? `Linked · ${src.name}` : "Custom";
      linkBadge.classList.toggle("badge-ok", !!(ly.linked && src.linked));
      srcStrip.innerHTML = list
        .map((p) => {
          const bg = p.kind === "palette" ? c.colorsToCssSwatches(p.colors) : c.stopsToCssGradient(p.stops);
          const active = ly.linked && ly.palette_id === p.id;
          const hint = p.serverOnly
            ? " (shared)"
            : (p.localOnly ? " (saved in this browser · right-click to delete)" : (p.custom ? " (saved · right-click to delete)" : ""));
          return `
            <button type="button" class="tgfx-pal-chip ${active ? "active" : ""}" data-pid="${esc(p.id)}" title="${esc(p.name)}${hint}">
              <span class="tgfx-pal-bar" style="background:${bg};"></span>
              <span class="tgfx-pal-name">${esc(p.name)}</span>
            </button>`;
        })
        .join("");
      srcStrip.querySelectorAll(".tgfx-pal-chip").forEach((btn) => {
        btn.addEventListener("click", () => {
          const hit = list.find((x) => x.id === btn.dataset.pid);
          if (!hit) return;
          applyEntryToLayer(ly, hit, c);
          customEditBaseId = "";
          if (ly.source_kind === "palette") {
            const pDef = PALETTE_PATTERN_PRESETS.find((x) => x.id === ly.preset && x.matchLen);
            if (pDef) ly.tokens = hit.colors.map((_, i) => String(i));
          }
          renderAll();
          emit(true);
        });
        btn.addEventListener("contextmenu", (ev) => {
          const saved = c.getSavedPalettes().find((x) => x.id === btn.dataset.pid);
          if (!saved) return;
          ev.preventDefault();
          if (typeof c.canModifySavedPalette === "function" && !c.canModifySavedPalette(saved.id)) {
            c.toast(`Shared ${saved.kind === "palette" ? "palette" : "gradient"} cannot be deleted in Guest Mode`);
            return;
          }
          c.removeSavedPalette(saved.id);
          for (const item of layers) {
            if (item.palette_id === saved.id) {
              item.linked = false;
              item.palette_id = "custom";
              if (item.source_kind === "palette") item.colors = saved.colors.map((x) => [...x]);
              else item.stops = saved.stops.map((s) => ({ pos: s.pos, color: [...s.color] }));
            }
          }
          renderAll();
          emit(true);
          c.toast(`Removed ${saved.kind === "palette" ? "palette" : "gradient"} "${saved.name}"`);
        });
      });
    }

    function renderPaletteSourceEditor() {
      const ly = curLayer();
      const c = tc();
      const src = c.resolveSourceForConfig(ly);
      const cols = src.colors;
      const canUpdate = !!customEditBaseId && c.getSavedPalettes().some((p) => p.id === customEditBaseId) && (typeof c.canModifySavedPalette !== "function" || c.canModifySavedPalette(customEditBaseId));
      btnUpdatePal.classList.toggle("hidden", !canUpdate);
      swatchList.innerHTML = cols
        .map((col, idx) => {
          const hex = c.rgbToHex(col);
          return `<div class="tpat-swatch-chip" style="--sw:${hex};">
            <button type="button" class="tpat-swatch-btn" data-idx="${idx}" title="Position ${idx + 1} (${hex.toUpperCase()}) · Click to edit"><span>${idx + 1}</span></button>
            ${cols.length > 1 ? `<button type="button" class="tpat-swatch-del" data-idx="${idx}" title="Remove color ${idx + 1}">&times;</button>` : ""}
          </div>`;
        })
        .join("");
      swatchList.querySelectorAll(".tpat-swatch-btn").forEach((btn) => {
        btn.addEventListener("click", () => {
          const idx = +btn.dataset.idx;
          const cur = c.resolveSourceForConfig(ly).colors;
          c.openPopoverPicker(btn, cur[idx], (rgb, isFinal) => {
            detachLayerSourceForEdit(ly);
            ly.colors[idx] = [...rgb];
            renderSourceStrip();
            renderPaletteSourceEditor();
            renderPalettePatternEditor();
            renderLayersList();
            emit(isFinal);
          });
        });
      });
      swatchList.querySelectorAll(".tpat-swatch-del").forEach((btn) => {
        btn.addEventListener("click", (ev) => {
          ev.stopPropagation();
          const idx = +btn.dataset.idx;
          detachLayerSourceForEdit(ly);
          if (ly.colors.length <= 1) return;
          ly.colors.splice(idx, 1);
          renderAll();
          emit(true);
        });
      });
    }

    function renderGradientSourceEditor() {
      const ly = curLayer();
      const c = tc();
      const src = c.resolveSourceForConfig(ly);
      const stops = src.stops;
      const css = c.stopsToCssGradient(stops, ly.blend);
      gradSrcBar.style.background = css;
      btnToggleSrc.textContent = srcEditorOpen ? "Hide Editor" : "Edit Gradient";
      gradSrcEdit.classList.toggle("hidden", !srcEditorOpen);
      const canUpdate = !!customEditBaseId && c.getSavedPalettes().some((p) => p.id === customEditBaseId) && (typeof c.canModifySavedPalette !== "function" || c.canModifySavedPalette(customEditBaseId));
      btnUpdateGrad.classList.toggle("hidden", !canUpdate);
      if (!srcEditorOpen) return;
      if (selectedSrcIdx >= stops.length) selectedSrcIdx = Math.max(0, stops.length - 1);
      srcBar.style.background = css;
      srcBar.innerHTML = stops
        .map((st, idx) => {
          const hex = c.rgbToHex(st.color);
          return `<button type="button" class="tgfx-pin ${idx === selectedSrcIdx ? "selected" : ""}" data-idx="${idx}" style="left:${(st.pos * 100).toFixed(2)}%; background:${hex};" title="Stop ${idx + 1}: ${Math.round(st.pos * 100)}%"></button>`;
        })
        .join("");
      btnDelSrcPin.disabled = stops.length <= 2;
      srcBar.querySelectorAll(".tgfx-pin").forEach((pin) => {
        let moved = false;
        let active = false;
        pin.addEventListener("pointerdown", (ev) => {
          ev.stopPropagation();
          ev.preventDefault();
          selectedSrcIdx = +pin.dataset.idx;
          moved = false;
          active = true;
          draggingPin = true;
          try { pin.setPointerCapture(ev.pointerId); } catch (_) {}
          srcBar.querySelectorAll(".tgfx-pin").forEach((p, i) => p.classList.toggle("selected", i === selectedSrcIdx));
        });
        pin.addEventListener("pointermove", (ev) => {
          if (!active) return;
          const rect = srcBar.getBoundingClientRect();
          if (rect.width <= 0) return;
          const np = clamp((ev.clientX - rect.left) / rect.width, 0, 1);
          if (!moved) {
            const curStops = c.resolveSourceForConfig(ly).stops;
            const curTarget = curStops[selectedSrcIdx];
            if (!curTarget || Math.abs(np - curTarget.pos) <= 0.002) return;
            moved = true;
            detachLayerSourceForEdit(ly);
          }
          const target = ly.stops[selectedSrcIdx];
          if (!target) return;
          target.pos = np;
          ly.stops.sort((a, b) => a.pos - b.pos);
          selectedSrcIdx = ly.stops.indexOf(target);
          pin.style.left = `${(np * 100).toFixed(2)}%`;
          const ncss = c.stopsToCssGradient(ly.stops, ly.blend);
          srcBar.style.background = ncss;
          gradSrcBar.style.background = ncss;
          mapBar.style.background = gradMapToCss(ly);
          slMval.style.setProperty("--src-grad", ncss);
          emit(false);
        });
        const end = (ev) => {
          if (!active) return;
          active = false;
          draggingPin = false;
          try { pin.releasePointerCapture(ev.pointerId); } catch (_) {}
          if (!moved) {
            const cur = c.resolveSourceForConfig(ly).stops[selectedSrcIdx];
            if (cur) {
              c.openPopoverPicker(pin, cur.color, (rgb, isFinal) => {
                detachLayerSourceForEdit(ly);
                if (ly.stops[selectedSrcIdx]) ly.stops[selectedSrcIdx].color = [...rgb];
                renderSourceStrip();
                renderGradientSourceEditor();
                renderGradientPatternEditor();
                renderLayersList();
                emit(isFinal);
              });
            }
          } else {
            renderAll();
            emit(true);
          }
        };
        pin.addEventListener("pointerup", end);
        pin.addEventListener("pointercancel", end);
      });
    }

    function renderPalettePatternEditor() {
      const ly = curLayer();
      const c = tc();
      const cols = c.resolveSourceForConfig(ly).colors;
      const nCol = cols.length || 1;
      const toks = ly.tokens && ly.tokens.length ? ly.tokens : ["0"];
      if (selectedTokenIdx >= toks.length) selectedTokenIdx = Math.max(0, toks.length - 1);
      tokCount.textContent = `${toks.length} slot${toks.length === 1 ? "" : "s"}`;

      palPresetsEl.innerHTML = PALETTE_PATTERN_PRESETS.map(
        (p) => `<button type="button" class="tpat-preset-btn ${ly.preset === p.id ? "active" : ""}" data-pr="${p.id}">${esc(p.name)}</button>`
      ).join("");
      palPresetsEl.querySelectorAll(".tpat-preset-btn").forEach((btn) => {
        btn.addEventListener("click", () => {
          const p = PALETTE_PATTERN_PRESETS.find((x) => x.id === btn.dataset.pr);
          if (!p) return;
          ly.preset = p.id;
          ly.tokens = p.matchLen ? cols.map((_, i) => String(i)) : [...p.tokens];
          if (p.block_size != null) ly.block_size = p.block_size;
          if (p.random_hold != null) ly.random_hold = p.random_hold;
          selectedTokenIdx = 0;
          renderAll();
          emit(true);
        });
      });

      tokenStrip.innerHTML = toks
        .map((t, idx) => {
          const sel = idx === selectedTokenIdx ? "selected" : "";
          if (t === "_") {
            return `<button type="button" class="tpat-tok is-gap ${sel}" data-ti="${idx}" title="Slot ${idx + 1}: Gap / Off">&ndash;</button>`;
          }
          if (t === "?" || t.startsWith("?")) {
            const sub = t.length > 1 ? t.slice(1).split(",").map((x) => Number(x) + 1).join(",") : "";
            const label = sub ? `?${sub}` : "?";
            return `<button type="button" class="tpat-tok is-rand ${sel}" data-ti="${idx}" title="Slot ${idx + 1}: Random (${sub ? `colors ${sub}` : "any palette color"})">${esc(label)}</button>`;
          }
          const ci = ((parseInt(t, 10) || 0) % nCol + nCol) % nCol;
          const hex = c.rgbToHex(cols[ci]);
          return `<button type="button" class="tpat-tok ${sel}" data-ti="${idx}" style="background:${hex};" title="Slot ${idx + 1}: Palette #${ci + 1}">${ci + 1}</button>`;
        })
        .join("");
      tokenStrip.querySelectorAll(".tpat-tok").forEach((btn) => {
        btn.addEventListener("click", () => {
          selectedTokenIdx = +btn.dataset.ti;
          renderPalettePatternEditor();
        });
      });

      // Quick-add buttons for each palette color + random + gap
      tokenAddRow.innerHTML =
        `<span class="muted" style="font-size:0.7rem; margin-right:2px;">Add:</span>` +
        cols
          .map((col, idx) => {
            const hex = c.rgbToHex(col);
            return `<button type="button" class="tpat-add-tok" data-add="${idx}" style="background:${hex};" title="Append palette #${idx + 1}">${idx + 1}</button>`;
          })
          .join("") +
        `<button type="button" class="tpat-add-tok is-rand" data-add="?" title="Append random palette slot">?</button>` +
        `<button type="button" class="tpat-add-tok is-gap" data-add="_" title="Append off / transparent gap">&ndash;</button>`;
      tokenAddRow.querySelectorAll(".tpat-add-tok").forEach((btn) => {
        btn.addEventListener("click", () => {
          if (ly.tokens.length >= 32) {
            c.toast("Maximum 32 pattern slots");
            return;
          }
          ly.tokens.push(btn.dataset.add);
          ly.preset = "custom";
          selectedTokenIdx = ly.tokens.length - 1;
          renderPalettePatternEditor();
          renderLayersList();
          emit(true);
        });
      });

      // Random subset selector when selected slot is "?" or "?..."
      const curTok = toks[selectedTokenIdx] || "0";
      const isRandSel = curTok === "?" || curTok.startsWith("?");
      randSubsetWrap.classList.toggle("hidden", !isRandSel);
      if (isRandSel) {
        const activeSet = new Set(curTok.length > 1 ? curTok.slice(1).split(",").map((x) => parseInt(x, 10)).filter(Number.isFinite) : []);
        const isAny = activeSet.size === 0;
        randSubsetPills.innerHTML =
          `<button type="button" class="tpat-sub-btn ${isAny ? "active" : ""}" data-sub="any">Any</button>` +
          cols
            .map((col, idx) => {
              const hex = c.rgbToHex(col);
              const on = activeSet.has(idx);
              return `<button type="button" class="tpat-sub-btn ${on ? "active" : ""}" data-sub="${idx}" style="--sw:${hex};"><span class="tpat-sub-dot"></span>${idx + 1}</button>`;
            })
            .join("");
        randSubsetPills.querySelectorAll(".tpat-sub-btn").forEach((btn) => {
          btn.addEventListener("click", () => {
            const v = btn.dataset.sub;
            if (v === "any") {
              ly.tokens[selectedTokenIdx] = "?";
            } else {
              const n = +v;
              if (activeSet.has(n)) activeSet.delete(n);
              else activeSet.add(n);
              const arr = Array.from(activeSet).filter((x) => x < nCol).sort((a, b) => a - b);
              ly.tokens[selectedTokenIdx] = arr.length && arr.length < nCol ? `?${arr.join(",")}` : "?";
            }
            ly.preset = "custom";
            renderPalettePatternEditor();
            emit(true);
          });
        });
      }

      const hasAnyRand = toks.some((t) => t === "?" || t.startsWith("?"));
      wrapRhold.classList.toggle("hidden", !hasAnyRand);
      if (!draggingSlider) {
        slBlock.value = ly.block_size;
        slSoft.value = Math.round(ly.softness * 100);
        slRhold.value = Math.round(ly.random_hold * 10);
      }
      valBlock.textContent = `${ly.block_size} LED${ly.block_size === 1 ? "" : "s"}`;
      valSoft.textContent = `${Math.round(ly.softness * 100)}%`;
      valRhold.textContent = ly.random_hold <= 0.05 ? "Static" : `${ly.random_hold.toFixed(1)}s`;
    }

    function renderGradientPatternEditor() {
      const ly = curLayer();
      const c = tc();
      const src = c.resolveSourceForConfig(ly);
      const gm = normGradMap(ly.grad_map, ly.preset);
      ly.grad_map = gm;
      if (selectedMapIdx >= gm.length) selectedMapIdx = Math.max(0, gm.length - 1);

      gradPresetsEl.innerHTML = GRADIENT_PATTERN_PRESETS.map(
        (p) => `<button type="button" class="tpat-preset-btn ${ly.preset === p.id ? "active" : ""}" data-pr="${p.id}">${esc(p.name)}</button>`
      ).join("");
      gradPresetsEl.querySelectorAll(".tpat-preset-btn").forEach((btn) => {
        btn.addEventListener("click", () => {
          const p = GRADIENT_PATTERN_PRESETS.find((x) => x.id === btn.dataset.pr);
          if (!p) return;
          ly.preset = p.id;
          ly.map_blend = p.map_blend || "smooth";
          ly.grad_map = p.grad_map.map(([pos, val, alpha]) => ({ pos, val, alpha }));
          selectedMapIdx = 0;
          renderGradientPatternEditor();
          renderLayersList();
          emit(true);
        });
      });

      const css = gradMapToCss(ly);
      mapBar.style.background = css;
      mapBar.innerHTML = gm
        .map((st, idx) => {
          const rgb = sampleSourceRgb(src.stops, st.val, ly.blend, ly.color_space);
          const bg = `rgba(${Math.round(rgb[0])},${Math.round(rgb[1])},${Math.round(rgb[2])},${st.alpha.toFixed(2)})`;
          return `<button type="button" class="tgfx-pin ${idx === selectedMapIdx ? "selected" : ""}" data-mi="${idx}" style="left:${(st.pos * 100).toFixed(2)}%; background:${bg};" title="Stop ${idx + 1}: at ${Math.round(st.pos * 100)}% -> source ${Math.round(st.val * 100)}% (opacity ${Math.round(st.alpha * 100)}%)"></button>`;
        })
        .join("");

      const cur = gm[selectedMapIdx];
      if (cur) {
        mapInfo.textContent = `Stop ${selectedMapIdx + 1}/${gm.length} · pos ${Math.round(cur.pos * 100)}% → src ${Math.round(cur.val * 100)}%`;
        if (!draggingSlider) {
          slMval.value = Math.round(cur.val * 100);
          slMalpha.value = Math.round(cur.alpha * 100);
        }
        valMval.textContent = `${Math.round(cur.val * 100)}%`;
        valMalpha.textContent = `${Math.round(cur.alpha * 100)}%`;
      }
      slMval.style.setProperty("--src-grad", c.stopsToCssGradient(src.stops, ly.blend));
      selMblend.value = ly.map_blend;
      btnDelMap.disabled = gm.length <= 2;

      if (!draggingSlider) slScale.value = Math.round(ly.scale * 100);
      valScale.textContent = `${ly.scale.toFixed(2)}x`;
      selSblend.value = ly.blend;
      selCspace.value = ly.color_space;

      mapBar.querySelectorAll(".tgfx-pin").forEach((pin) => {
        let active = false;
        let moved = false;
        pin.addEventListener("pointerdown", (ev) => {
          ev.stopPropagation();
          ev.preventDefault();
          selectedMapIdx = +pin.dataset.mi;
          active = true;
          moved = false;
          draggingPin = true;
          try { pin.setPointerCapture(ev.pointerId); } catch (_) {}
          mapBar.querySelectorAll(".tgfx-pin").forEach((p, i) => p.classList.toggle("selected", i === selectedMapIdx));
          const curSt = ly.grad_map[selectedMapIdx];
          if (curSt) {
            mapInfo.textContent = `Stop ${selectedMapIdx + 1}/${ly.grad_map.length} · pos ${Math.round(curSt.pos * 100)}% → src ${Math.round(curSt.val * 100)}%`;
            slMval.value = Math.round(curSt.val * 100);
            slMalpha.value = Math.round(curSt.alpha * 100);
            valMval.textContent = `${Math.round(curSt.val * 100)}%`;
            valMalpha.textContent = `${Math.round(curSt.alpha * 100)}%`;
          }
          btnDelMap.disabled = ly.grad_map.length <= 2;
        });
        pin.addEventListener("pointermove", (ev) => {
          if (!active) return;
          const rect = mapBar.getBoundingClientRect();
          if (rect.width <= 0) return;
          const np = clamp((ev.clientX - rect.left) / rect.width, 0, 1);
          const target = ly.grad_map[selectedMapIdx];
          if (!target) return;
          if (!moved) {
            if (Math.abs(np - target.pos) <= 0.002) return;
            moved = true;
          }
          target.pos = np;
          ly.preset = "custom";
          ly.grad_map.sort((a, b) => a.pos - b.pos);
          selectedMapIdx = ly.grad_map.indexOf(target);
          pin.style.left = `${(np * 100).toFixed(2)}%`;
          mapBar.style.background = gradMapToCss(ly);
          mapInfo.textContent = `Stop ${selectedMapIdx + 1}/${ly.grad_map.length} · pos ${Math.round(np * 100)}% → src ${Math.round(target.val * 100)}%`;
          emit(false);
        });
        const end = (ev) => {
          if (!active) return;
          active = false;
          draggingPin = false;
          try { pin.releasePointerCapture(ev.pointerId); } catch (_) {}
          renderGradientPatternEditor();
          if (moved) {
            renderLayersList();
            emit(true);
          }
        };
        pin.addEventListener("pointerup", end);
        pin.addEventListener("pointercancel", end);
      });
    }

    function renderMotionControls() {
      const ly = curLayer();
      const c = tc();
      if (!ly.blink) ly.blink = c.normalizeBlink();
      const blinkOn = ly.anim === "blink" || !!ly.blink.enabled;
      if (document.activeElement !== inpName) inpName.value = ly.name;
      kindPills.querySelectorAll(".pill").forEach((b) => b.classList.toggle("active", b.dataset.skind === ly.source_kind));
      selAnim.value = ly.anim;
      const showDepth = ["bounce", "wave", "breathe", "pulse", "twinkle", "strobe"].includes(ly.anim);
      wrapDepth.classList.toggle("hidden", !showDepth);
      if (!draggingSlider) {
        slSpeed.value = Math.round(ly.speed * 100);
        slOffset.value = Math.round(ly.offset * 100);
        slDepth.value = Math.round(ly.intensity * 100);
        slOpacity.value = Math.round(ly.opacity * 100);
        slBoffCh.value = c.blinkChanceToSlider(ly.blink.off_chance);
        slBonCh.value = c.blinkChanceToSlider(ly.blink.on_chance);
        slBonSpd.value = c.twinkleSpeedToSlider(ly.blink.on_speed);
        slBoffSpd.value = c.twinkleSpeedToSlider(ly.blink.off_speed);
      }
      valSpeed.textContent = (ly.anim === "static" || ly.anim === "blink" || ly.speed <= 0.005) ? "Static" : `${ly.speed.toFixed(2)}x`;
      valOffset.textContent = `${Math.round(ly.offset * 100)}%`;
      valDepth.textContent = `${Math.round(ly.intensity * 100)}%`;
      valOpacity.textContent = `${Math.round(ly.opacity * 100)}%`;
      valBoffCh.textContent = c.fmtBlinkChance(ly.blink.off_chance);
      valBonCh.textContent = c.fmtBlinkChance(ly.blink.on_chance);
      valBonSpd.textContent = c.fmtTwinkleSpeed(ly.blink.on_speed);
      valBoffSpd.textContent = c.fmtTwinkleSpeed(ly.blink.off_speed);
      selBmode.value = ly.blend_mode;
      cbRev.checked = !!ly.reverse;
      cbMir.checked = !!ly.mirror;
      cbBlink.checked = blinkOn;
      btnBlink.classList.toggle("active", ly.anim === "blink");
      blinkBox.classList.toggle("hidden", !blinkOn);
    }

    function renderAll() {
      const ly = curLayer();
      const isPal = ly.source_kind === "palette";
      renderLayersList();
      renderSourceStrip();
      palSrc.classList.toggle("hidden", !isPal);
      gradSrc.classList.toggle("hidden", isPal);
      palPattern.classList.toggle("hidden", !isPal);
      gradPattern.classList.toggle("hidden", isPal);
      if (isPal) {
        renderPaletteSourceEditor();
        renderPalettePatternEditor();
      } else {
        renderGradientSourceEditor();
        renderGradientPatternEditor();
      }
      renderMotionControls();
      startPreview();
    }

    // ---- Event wiring ----
    btnPreviewToggle.addEventListener("click", () => {
      previewPaused = !previewPaused;
      btnPreviewToggle.textContent = previewPaused ? "Play" : "Pause";
      if (!previewPaused) startPreview();
      else pausePreview();
    });

    btnAddLayer.addEventListener("click", () => {
      if (layers.length >= MAX_LAYERS) return;
      const nextIdx = layers.length;
      const makePal = nextIdx % 2 === 1;
      layers.push(defaultLayer(nextIdx, { source_kind: makePal ? "palette" : "gradient" }));
      selectedLayerIdx = nextIdx;
      selectedTokenIdx = 0;
      selectedMapIdx = 0;
      customEditBaseId = "";
      renderAll();
      emit(true);
    });

    inpName.addEventListener("input", () => {
      curLayer().name = inpName.value.slice(0, 32) || `Layer ${selectedLayerIdx + 1}`;
      renderLayersList();
      emit(false);
    });
    inpName.addEventListener("change", () => emit(true));

    kindPills.querySelectorAll(".pill").forEach((btn) => {
      btn.addEventListener("click", () => {
        const ly = curLayer();
        const nk = btn.dataset.skind === "palette" ? "palette" : "gradient";
        if (ly.source_kind === nk) return;
        ly.source_kind = nk;
        const c = tc();
        const list = c.getAllSources(nk);
        const first = list.find((x) => c.isServerSyncedSource(x)) || list[0];
        if (first) {
          applyEntryToLayer(ly, first, c);
        } else {
          ly.palette_id = nk === "palette" ? "pal_christmas" : "sunset";
          ly.linked = true;
          ly.stops = [];
          ly.colors = [];
        }
        customEditBaseId = "";
        if (nk === "palette") {
          ly.preset = "alt";
          ly.tokens = ["0", "1"];
        } else {
          ly.preset = "sweep";
          ly.grad_map = mapPresetStops("sweep");
          ly.map_blend = "smooth";
        }
        selectedTokenIdx = 0;
        selectedMapIdx = 0;
        srcEditorOpen = false;
        renderAll();
        emit(true);
      });
    });

    // Palette source buttons
    q(".tpat-btn-add-color").addEventListener("click", () => {
      const ly = curLayer();
      detachLayerSourceForEdit(ly);
      if (ly.colors.length >= 16) { tc().toast("Maximum 16 palette colors"); return; }
      ly.colors.push(tc().randomVividRgb());
      renderAll();
      emit(true);
    });
    q(".tpat-btn-rand-colors").addEventListener("click", () => {
      const ly = curLayer();
      detachLayerSourceForEdit(ly);
      ly.colors = tc().randomHarmonyStops().map((s) => s.color);
      renderAll();
      emit(true);
    });
    btnUpdatePal.addEventListener("click", () => {
      const ly = curLayer();
      if (!customEditBaseId) return;
      const c = tc();
      const upd = c.updateSavedPalette(customEditBaseId, c.resolveSourceForConfig(ly).colors, "palette");
      if (!upd) return;
      applyEntryToLayer(ly, upd, c);
      customEditBaseId = "";
      renderAll();
      emit(true);
      c.toast(upd.localOnly ? `Updated palette "${upd.name}" (this browser)` : `Updated linked palette "${upd.name}"`);
    });
    q(".tpat-btn-save-pal").addEventListener("click", () => {
      const ly = curLayer();
      const name = prompt("Name this discrete palette:", "My Palette");
      if (!name) return;
      const c = tc();
      const entry = c.savePalette(name, c.resolveSourceForConfig(ly).colors, "palette");
      applyEntryToLayer(ly, entry, c);
      customEditBaseId = "";
      renderAll();
      emit(true);
      c.toast(entry.localOnly ? `Saved palette "${entry.name}" (this browser)` : `Saved palette "${entry.name}"`);
    });

    // Gradient source buttons
    btnToggleSrc.addEventListener("click", () => {
      srcEditorOpen = !srcEditorOpen;
      renderGradientSourceEditor();
    });
    srcBar.addEventListener("click", (ev) => {
      if (ev.target.classList.contains("tgfx-pin")) return;
      const ly = curLayer();
      detachLayerSourceForEdit(ly);
      if (ly.stops.length >= 16) { tc().toast("Maximum 16 gradient stops"); return; }
      const rect = srcBar.getBoundingClientRect();
      if (rect.width <= 0) return;
      const pos = clamp((ev.clientX - rect.left) / rect.width, 0, 1);
      const added = { pos, color: tc().sampleStops(ly.stops, pos) };
      ly.stops.push(added);
      ly.stops.sort((a, b) => a.pos - b.pos);
      selectedSrcIdx = ly.stops.indexOf(added);
      renderAll();
      emit(true);
    });
    q(".tpat-btn-edit-src-pin").addEventListener("click", (ev) => {
      const ly = curLayer();
      const cur = tc().resolveSourceForConfig(ly).stops[selectedSrcIdx];
      if (!cur) return;
      tc().openPopoverPicker(ev.currentTarget, cur.color, (rgb, isFinal) => {
        detachLayerSourceForEdit(ly);
        if (ly.stops[selectedSrcIdx]) ly.stops[selectedSrcIdx].color = [...rgb];
        renderSourceStrip();
        renderGradientSourceEditor();
        renderGradientPatternEditor();
        renderLayersList();
        emit(isFinal);
      });
    });
    btnDelSrcPin.addEventListener("click", () => {
      const ly = curLayer();
      detachLayerSourceForEdit(ly);
      if (ly.stops.length <= 2) return;
      ly.stops.splice(selectedSrcIdx, 1);
      selectedSrcIdx = Math.max(0, selectedSrcIdx - 1);
      renderAll();
      emit(true);
    });
    q(".tpat-btn-even-src").addEventListener("click", () => {
      const ly = curLayer();
      detachLayerSourceForEdit(ly);
      const n = ly.stops.length;
      if (n < 2) return;
      ly.stops.forEach((s, i) => { s.pos = i / (n - 1); });
      renderAll();
      emit(true);
    });
    q(".tpat-btn-flip-src").addEventListener("click", () => {
      const ly = curLayer();
      detachLayerSourceForEdit(ly);
      ly.stops = ly.stops.map((s) => ({ pos: 1 - s.pos, color: [...s.color] })).sort((a, b) => a.pos - b.pos);
      renderAll();
      emit(true);
    });
    q(".tpat-btn-rand-src").addEventListener("click", () => {
      const ly = curLayer();
      detachLayerSourceForEdit(ly);
      ly.stops = tc().randomHarmonyStops();
      selectedSrcIdx = 0;
      renderAll();
      emit(true);
    });
    btnUpdateGrad.addEventListener("click", () => {
      const ly = curLayer();
      if (!customEditBaseId) return;
      const c = tc();
      const upd = c.updateSavedPalette(customEditBaseId, c.resolveSourceForConfig(ly).stops, "gradient");
      if (!upd) return;
      applyEntryToLayer(ly, upd, c);
      customEditBaseId = "";
      renderAll();
      emit(true);
      c.toast(upd.localOnly ? `Updated gradient "${upd.name}" (this browser)` : `Updated linked gradient "${upd.name}"`);
    });
    q(".tpat-btn-save-grad").addEventListener("click", () => {
      const ly = curLayer();
      const name = prompt("Name this gradient:", "My Gradient");
      if (!name) return;
      const c = tc();
      const entry = c.savePalette(name, c.resolveSourceForConfig(ly).stops, "gradient");
      applyEntryToLayer(ly, entry, c);
      customEditBaseId = "";
      renderAll();
      emit(true);
      c.toast(entry.localOnly ? `Saved gradient "${entry.name}" (this browser)` : `Saved gradient "${entry.name}"`);
    });

    // Token toolbar
    q(".tpat-tok-left").addEventListener("click", () => {
      const ly = curLayer();
      if (selectedTokenIdx <= 0) return;
      [ly.tokens[selectedTokenIdx - 1], ly.tokens[selectedTokenIdx]] = [ly.tokens[selectedTokenIdx], ly.tokens[selectedTokenIdx - 1]];
      selectedTokenIdx--;
      ly.preset = "custom";
      renderPalettePatternEditor();
      emit(true);
    });
    q(".tpat-tok-right").addEventListener("click", () => {
      const ly = curLayer();
      if (selectedTokenIdx >= ly.tokens.length - 1) return;
      [ly.tokens[selectedTokenIdx + 1], ly.tokens[selectedTokenIdx]] = [ly.tokens[selectedTokenIdx], ly.tokens[selectedTokenIdx + 1]];
      selectedTokenIdx++;
      ly.preset = "custom";
      renderPalettePatternEditor();
      emit(true);
    });
    q(".tpat-tok-del").addEventListener("click", () => {
      const ly = curLayer();
      if (ly.tokens.length <= 1) return;
      ly.tokens.splice(selectedTokenIdx, 1);
      selectedTokenIdx = Math.max(0, selectedTokenIdx - 1);
      ly.preset = "custom";
      renderPalettePatternEditor();
      emit(true);
    });
    q(".tpat-tok-dup").addEventListener("click", () => {
      const ly = curLayer();
      if (ly.tokens.length * 2 > 32) { tc().toast("Maximum 32 pattern slots"); return; }
      ly.tokens = [...ly.tokens, ...ly.tokens];
      ly.preset = "custom";
      renderPalettePatternEditor();
      emit(true);
    });
    q(".tpat-tok-clear").addEventListener("click", () => {
      const ly = curLayer();
      ly.tokens = ["0"];
      ly.preset = "custom";
      selectedTokenIdx = 0;
      renderPalettePatternEditor();
      emit(true);
    });
    q(".tpat-btn-reroll").addEventListener("click", () => {
      curLayer().random_seed = (curLayer().random_seed + 137 + Math.floor(Math.random() * 997)) % 999999;
      emit(true);
    });

    // Gradient pattern map bar add/delete
    mapBar.addEventListener("click", (ev) => {
      if (ev.target.classList.contains("tgfx-pin")) return;
      const ly = curLayer();
      if (ly.grad_map.length >= 16) { tc().toast("Maximum 16 pattern stops"); return; }
      const rect = mapBar.getBoundingClientRect();
      if (rect.width <= 0) return;
      const pos = clamp((ev.clientX - rect.left) / rect.width, 0, 1);
      const [val, alpha] = sampleGradMap(ly.grad_map, pos, ly.map_blend);
      const added = { pos, val, alpha };
      ly.grad_map.push(added);
      ly.grad_map.sort((a, b) => a.pos - b.pos);
      selectedMapIdx = ly.grad_map.indexOf(added);
      ly.preset = "custom";
      renderGradientPatternEditor();
      renderLayersList();
      emit(true);
    });
    btnDelMap.addEventListener("click", () => {
      const ly = curLayer();
      if (ly.grad_map.length <= 2) return;
      ly.grad_map.splice(selectedMapIdx, 1);
      selectedMapIdx = Math.max(0, selectedMapIdx - 1);
      ly.preset = "custom";
      renderGradientPatternEditor();
      renderLayersList();
      emit(true);
    });

    const bindRange = (el, setter, onTick) => {
      el.addEventListener("pointerdown", () => { draggingSlider = true; });
      el.addEventListener("pointerup", () => { draggingSlider = false; });
      el.addEventListener("pointercancel", () => { draggingSlider = false; });
      el.addEventListener("input", () => { setter(+el.value); if (onTick) onTick(false); emit(false); });
      el.addEventListener("change", () => { draggingSlider = false; setter(+el.value); if (onTick) onTick(true); emit(true); });
    };

    bindRange(slBlock, (v) => { curLayer().block_size = v; valBlock.textContent = `${v} LED${v === 1 ? "" : "s"}`; });
    bindRange(slSoft, (v) => { curLayer().softness = v / 100; valSoft.textContent = `${v}%`; });
    bindRange(slRhold, (v) => { curLayer().random_hold = v / 10; valRhold.textContent = v <= 0 ? "Static" : `${(v / 10).toFixed(1)}s`; });
    const syncMapBarLive = (fin) => {
      if (fin) {
        renderGradientPatternEditor();
        renderLayersList();
        return;
      }
      const ly = curLayer();
      const cur = ly.grad_map[selectedMapIdx];
      mapBar.style.background = gradMapToCss(ly);
      if (cur) {
        const src = tc().resolveSourceForConfig(ly);
        const rgb = sampleSourceRgb(src.stops, cur.val, ly.blend, ly.color_space);
        const pin = mapBar.querySelector(`.tgfx-pin[data-mi="${selectedMapIdx}"]`);
        if (pin) pin.style.background = `rgba(${Math.round(rgb[0])},${Math.round(rgb[1])},${Math.round(rgb[2])},${cur.alpha.toFixed(2)})`;
        mapInfo.textContent = `Stop ${selectedMapIdx + 1}/${ly.grad_map.length} · pos ${Math.round(cur.pos * 100)}% → src ${Math.round(cur.val * 100)}%`;
      }
    };
    bindRange(
      slMval,
      (v) => {
        const ly = curLayer();
        if (ly.grad_map[selectedMapIdx]) {
          ly.grad_map[selectedMapIdx].val = v / 100;
          ly.preset = "custom";
        }
        valMval.textContent = `${v}%`;
      },
      syncMapBarLive
    );
    bindRange(
      slMalpha,
      (v) => {
        const ly = curLayer();
        if (ly.grad_map[selectedMapIdx]) {
          ly.grad_map[selectedMapIdx].alpha = v / 100;
          ly.preset = "custom";
        }
        valMalpha.textContent = `${v}%`;
      },
      syncMapBarLive
    );
    bindRange(slScale, (v) => { curLayer().scale = v / 100; valScale.textContent = `${(v / 100).toFixed(2)}x`; });
    bindRange(slSpeed, (v) => {
      const ly = curLayer();
      ly.speed = v / 100;
      if (v > 0 && (ly.anim === "static" || ly.anim === "blink")) {
        ly.anim = "scroll";
        selAnim.value = "scroll";
        renderLayersList();
      }
      valSpeed.textContent = (ly.anim === "static" || ly.anim === "blink" || ly.speed <= 0.005) ? "Static" : `${ly.speed.toFixed(2)}x`;
    });
    bindRange(slOffset, (v) => { curLayer().offset = v / 100; valOffset.textContent = `${v}%`; });
    bindRange(slDepth, (v) => { curLayer().intensity = v / 100; valDepth.textContent = `${v}%`; });
    bindRange(slOpacity, (v) => { curLayer().opacity = v / 100; valOpacity.textContent = `${v}%`; });
    bindRange(slBoffCh, (v) => {
      const ly = curLayer();
      if (!ly.blink) ly.blink = tc().normalizeBlink({ enabled: true });
      ly.blink.off_chance = tc().blinkChanceFromSlider(v);
      valBoffCh.textContent = tc().fmtBlinkChance(ly.blink.off_chance);
    });
    bindRange(slBonCh, (v) => {
      const ly = curLayer();
      if (!ly.blink) ly.blink = tc().normalizeBlink({ enabled: true });
      ly.blink.on_chance = tc().blinkChanceFromSlider(v);
      valBonCh.textContent = tc().fmtBlinkChance(ly.blink.on_chance);
    });
    bindRange(slBonSpd, (v) => {
      const ly = curLayer();
      if (!ly.blink) ly.blink = tc().normalizeBlink({ enabled: true });
      ly.blink.on_speed = tc().twinkleSpeedFromSlider(v);
      valBonSpd.textContent = tc().fmtTwinkleSpeed(ly.blink.on_speed);
    });
    bindRange(slBoffSpd, (v) => {
      const ly = curLayer();
      if (!ly.blink) ly.blink = tc().normalizeBlink({ enabled: true });
      ly.blink.off_speed = tc().twinkleSpeedFromSlider(v);
      valBoffSpd.textContent = tc().fmtTwinkleSpeed(ly.blink.off_speed);
    });

    q(".tpat-btn-static").addEventListener("click", () => {
      const ly = curLayer();
      ly.speed = 0;
      ly.anim = "static";
      if (!ly.blink) ly.blink = tc().normalizeBlink();
      ly.blink.enabled = false;
      renderMotionControls();
      renderLayersList();
      emit(true);
    });

    btnBlink.addEventListener("click", () => {
      const ly = curLayer();
      if (!ly.blink) ly.blink = tc().normalizeBlink();
      if (ly.anim === "blink") {
        ly.anim = "static";
        ly.blink.enabled = false;
      } else {
        ly.speed = 0;
        ly.anim = "blink";
        ly.blink.enabled = true;
      }
      renderMotionControls();
      renderLayersList();
      emit(true);
    });

    selMblend.addEventListener("change", () => { curLayer().map_blend = selMblend.value; renderGradientPatternEditor(); renderLayersList(); emit(true); });
    selSblend.addEventListener("change", () => { curLayer().blend = selSblend.value; renderGradientSourceEditor(); renderGradientPatternEditor(); renderLayersList(); emit(true); });
    selCspace.addEventListener("change", () => { curLayer().color_space = selCspace.value; renderGradientSourceEditor(); renderGradientPatternEditor(); renderLayersList(); emit(true); });
    selAnim.addEventListener("change", () => {
      const ly = curLayer();
      if (!ly.blink) ly.blink = tc().normalizeBlink();
      const prevAnim = ly.anim;
      ly.anim = selAnim.value;
      if (ly.anim === "blink") {
        ly.speed = 0;
        ly.blink.enabled = true;
      } else {
        if (prevAnim === "blink") ly.blink.enabled = false;
        if (ly.anim !== "static" && ly.speed <= 0.005) ly.speed = 0.6;
      }
      renderMotionControls();
      renderLayersList();
      emit(true);
    });
    selBmode.addEventListener("change", () => { curLayer().blend_mode = selBmode.value; renderLayersList(); emit(true); });
    cbRev.addEventListener("change", () => { curLayer().reverse = cbRev.checked; emit(true); });
    cbMir.addEventListener("change", () => { curLayer().mirror = cbMir.checked; emit(true); });
    cbBlink.addEventListener("change", () => {
      const ly = curLayer();
      if (!ly.blink) ly.blink = tc().normalizeBlink();
      ly.blink.enabled = cbBlink.checked;
      if (cbBlink.checked && ly.anim === "static") {
        ly.anim = "blink";
        ly.speed = 0;
      } else if (!cbBlink.checked && ly.anim === "blink") {
        ly.anim = "static";
      }
      renderMotionControls();
      renderLayersList();
      emit(true);
    });

    renderAll();

    return {
      isBusy() { return draggingSlider || draggingPin; },
      pausePreview,
      setConfig(nextCfg) {
        if (this.isBusy()) return;
        const incoming = tc().normalizeColorFx(nextCfg);
        const nextLayers = ensureLayers(incoming);
        const same = JSON.stringify(nextLayers) === JSON.stringify(layers);
        cfg = incoming;
        if (!same) {
          layers = nextLayers;
          cfg.layers = layers;
          if (selectedLayerIdx >= layers.length) selectedLayerIdx = Math.max(0, layers.length - 1);
          renderAll();
        } else {
          startPreview();
        }
      },
      refreshSaved() {
        renderAll();
      },
    };
  }

  window.TetraPattern = {
    ANIM_MODES,
    BLEND_MODES,
    PALETTE_PATTERN_PRESETS,
    GRADIENT_PATTERN_PRESETS,
    sanitizeToken,
    defaultLayer,
    normalizeLayer,
    cloneLayer,
    ensureLayers,
    evalPatternFrame,
    getPatternCardStops,
    mountPatternEditor,
  };
})();
