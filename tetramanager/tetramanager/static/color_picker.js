/* TetraLED Advanced Color Picker & Multi-Stop Gradient / Palette Studio (zero-dependency) */
(function () {
  "use strict";

  const COLOR_FX_MODES = ["pattern", "breathe", "twinkle", "meteor", "fire", "marquee"];
  const LEGACY_COLOR_FX_MODES = ["gradient", "palette"];

  function isColorFxMode(m) {
    return COLOR_FX_MODES.includes(m) || LEGACY_COLOR_FX_MODES.includes(m);
  }

  function canonicalColorFxMode(m) {
    if (m === "gradient" || m === "palette") return "pattern";
    return m;
  }

  const COLOR_FX_META = {
    pattern: {
      label: "Pattern",
      scaleLabel: "Repeats",
      intensityLabel: "Depth",
      showOffset: true,
      showStaticBtn: true,
      defaultSpeed: 0.8,
    },
    gradient: {
      label: "Pattern",
      scaleLabel: "Repeats",
      intensityLabel: null,
      showOffset: true,
      showStaticBtn: true,
      defaultSpeed: 0.4,
    },
    palette: {
      label: "Pattern",
      scaleLabel: "Wave Scale",
      intensityLabel: "Contrast",
      showOffset: true,
      showStaticBtn: false,
      defaultSpeed: 0.8,
    },
    breathe: {
      label: "Breathe",
      scaleLabel: "Wave Spread",
      intensityLabel: "Depth",
      showOffset: true,
      showStaticBtn: false,
      defaultSpeed: 0.7,
    },
    twinkle: {
      label: "Twinkle",
      scaleLabel: "Cluster",
      intensityLabel: "Density",
      intensityMin: 1,
      showOffset: false,
      showStaticBtn: false,
      showOnOffSpeed: true,
      defaultSpeed: 1.0,
    },
    meteor: {
      label: "Meteor",
      scaleLabel: "Comet Count",
      intensityLabel: "Tail Length",
      showOffset: false,
      showStaticBtn: false,
      defaultSpeed: 1.1,
    },
    fire: {
      label: "Fire",
      scaleLabel: "Flame Scale",
      intensityLabel: "Intensity",
      showOffset: false,
      showStaticBtn: false,
      defaultSpeed: 1.2,
    },
    marquee: {
      label: "Marquee",
      scaleLabel: "Dot Density",
      intensityLabel: "Dot Width",
      showOffset: true,
      showStaticBtn: false,
      defaultSpeed: 0.9,
    },
  };

  const BUILTIN_PALETTES = [
    { id: "sunset", name: "Sunset Glow", stops: [{ pos: 0, color: [255, 59, 31] }, { pos: 0.5, color: [255, 140, 43] }, { pos: 1, color: [255, 209, 102] }] },
    { id: "vintage_90s_mini", name: "90s Mini Lights", stops: [{ pos: 0, color: [255, 92, 78] }, { pos: 0.2, color: [255, 186, 66] }, { pos: 0.4, color: [82, 245, 162] }, { pos: 0.6, color: [86, 198, 255] }, { pos: 0.8, color: [255, 102, 178] }, { pos: 1, color: [255, 92, 78] }] },
    { id: "aurora", name: "Northern Aurora", stops: [{ pos: 0, color: [0, 245, 160] }, { pos: 0.35, color: [0, 217, 245] }, { pos: 0.72, color: [123, 44, 191] }, { pos: 1, color: [36, 0, 70] }] },
    { id: "ocean", name: "Deep Ocean", stops: [{ pos: 0, color: [3, 4, 94] }, { pos: 0.35, color: [0, 119, 182] }, { pos: 0.7, color: [0, 180, 216] }, { pos: 1, color: [144, 224, 239] }] },
    { id: "cyberpunk", name: "Cyberpunk", stops: [{ pos: 0, color: [255, 0, 127] }, { pos: 0.5, color: [123, 44, 191] }, { pos: 1, color: [0, 245, 255] }] },
    { id: "synthwave", name: "Synthwave", stops: [{ pos: 0, color: [255, 42, 109] }, { pos: 0.38, color: [209, 247, 255] }, { pos: 0.7, color: [5, 217, 232] }, { pos: 1, color: [255, 158, 0] }] },
    { id: "fire", name: "Ember & Fire", stops: [{ pos: 0, color: [26, 0, 0] }, { pos: 0.28, color: [157, 2, 8] }, { pos: 0.6, color: [244, 140, 6] }, { pos: 0.85, color: [255, 234, 0] }, { pos: 1, color: [255, 248, 214] }] },
    { id: "lava", name: "Molten Lava", stops: [{ pos: 0, color: [16, 0, 0] }, { pos: 0.38, color: [208, 0, 0] }, { pos: 0.72, color: [255, 84, 0] }, { pos: 1, color: [255, 189, 0] }] },
    { id: "forest", name: "Enchanted Forest", stops: [{ pos: 0, color: [8, 28, 21] }, { pos: 0.35, color: [45, 106, 79] }, { pos: 0.7, color: [82, 183, 136] }, { pos: 1, color: [183, 228, 199] }] },
    { id: "tropical", name: "Tropical Lagoon", stops: [{ pos: 0, color: [6, 214, 160] }, { pos: 0.33, color: [17, 138, 178] }, { pos: 0.66, color: [255, 209, 102] }, { pos: 1, color: [239, 71, 111] }] },
    { id: "berry", name: "Velvet Berry", stops: [{ pos: 0, color: [60, 9, 108] }, { pos: 0.35, color: [157, 78, 221] }, { pos: 0.7, color: [255, 77, 109] }, { pos: 1, color: [255, 179, 193] }] },
    { id: "peach", name: "Warm Peach", stops: [{ pos: 0, color: [255, 93, 143] }, { pos: 0.35, color: [255, 151, 183] }, { pos: 0.7, color: [255, 202, 212] }, { pos: 1, color: [255, 229, 180] }] },
    { id: "cotton_candy", name: "Cotton Candy", stops: [{ pos: 0, color: [255, 153, 200] }, { pos: 0.33, color: [252, 246, 189] }, { pos: 0.66, color: [169, 222, 249] }, { pos: 1, color: [228, 193, 249] }] },
    { id: "arctic", name: "Arctic Ice", stops: [{ pos: 0, color: [2, 62, 138] }, { pos: 0.4, color: [72, 202, 228] }, { pos: 0.78, color: [202, 240, 248] }, { pos: 1, color: [255, 255, 255] }] },
    { id: "pastel_rainbow", name: "Pastel Prism", stops: [{ pos: 0, color: [255, 173, 173] }, { pos: 0.17, color: [255, 214, 165] }, { pos: 0.33, color: [253, 255, 182] }, { pos: 0.5, color: [202, 255, 191] }, { pos: 0.67, color: [155, 246, 255] }, { pos: 0.83, color: [189, 178, 255] }, { pos: 1, color: [255, 198, 255] }] },
    { id: "rainbow", name: "Vivid Spectrum", stops: [{ pos: 0, color: [255, 0, 0] }, { pos: 0.17, color: [255, 153, 0] }, { pos: 0.33, color: [255, 238, 0] }, { pos: 0.5, color: [0, 230, 118] }, { pos: 0.67, color: [0, 176, 255] }, { pos: 0.83, color: [124, 77, 255] }, { pos: 1, color: [255, 0, 0] }] },
    { id: "gold", name: "Champagne Gold", stops: [{ pos: 0, color: [74, 44, 0] }, { pos: 0.35, color: [184, 115, 0] }, { pos: 0.7, color: [245, 185, 91] }, { pos: 1, color: [255, 240, 194] }] },
    { id: "candlelight", name: "Cozy Hearth", stops: [{ pos: 0, color: [51, 16, 0] }, { pos: 0.35, color: [166, 54, 0] }, { pos: 0.7, color: [255, 123, 28] }, { pos: 1, color: [255, 208, 138] }] },
    { id: "christmas", name: "Holiday Classic", stops: [{ pos: 0, color: [217, 4, 41] }, { pos: 0.35, color: [0, 148, 50] }, { pos: 0.7, color: [255, 209, 102] }, { pos: 1, color: [217, 4, 41] }] },
    { id: "halloween", name: "Haunted Glow", stops: [{ pos: 0, color: [60, 9, 108] }, { pos: 0.35, color: [255, 109, 0] }, { pos: 0.7, color: [56, 176, 0] }, { pos: 1, color: [123, 44, 191] }] },
    { id: "patriot", name: "Starlight", stops: [{ pos: 0, color: [217, 4, 41] }, { pos: 0.5, color: [255, 255, 255] }, { pos: 1, color: [0, 53, 102] }] },
    { id: "monochrome", name: "Silver Mist", stops: [{ pos: 0, color: [27, 38, 59] }, { pos: 0.38, color: [119, 141, 169] }, { pos: 0.72, color: [224, 225, 221] }, { pos: 1, color: [255, 255, 255] }] },
    { id: "vapor", name: "Vapor Haze", stops: [{ pos: 0, color: [255, 113, 206] }, { pos: 0.25, color: [1, 205, 254] }, { pos: 0.5, color: [5, 255, 161] }, { pos: 0.75, color: [185, 103, 255] }, { pos: 1, color: [255, 251, 150] }] },
  ].map((g) => ({ ...g, kind: "gradient" }));

  const BUILTIN_DISCRETE_PALETTES = [
    { id: "pal_christmas", name: "Holiday Classic", colors: [[217, 4, 41], [0, 148, 50], [255, 209, 102], [255, 245, 224]] },
    { id: "pal_jills", name: "Jill's Palette", colors: [[255, 25, 135], [0, 225, 95], [255, 110, 185], [80, 245, 140]] },
    { id: "pal_90s_mini", name: "90s Mini Lights", colors: [[255, 92, 78], [255, 186, 66], [82, 245, 162], [86, 198, 255], [255, 102, 178]] },
    { id: "pal_candy_cane", name: "Candy Cane", colors: [[230, 12, 32], [255, 250, 245]] },
    { id: "pal_winter", name: "Winter Frost", colors: [[255, 255, 255], [140, 220, 255], [24, 96, 220]] },
    { id: "pal_halloween", name: "Halloween", colors: [[255, 102, 0], [132, 24, 212], [48, 204, 16]] },
    { id: "pal_autumn", name: "Autumn Harvest", colors: [[196, 24, 24], [235, 92, 16], [250, 164, 24], [255, 218, 92]] },
    { id: "pal_warm_whites", name: "Cozy Whites", colors: [[255, 126, 41], [255, 193, 120], [255, 222, 178], [255, 248, 238]] },
    { id: "pal_rainbow", name: "Primary Rainbow", colors: [[255, 0, 0], [255, 140, 0], [255, 230, 0], [0, 210, 72], [0, 130, 255], [140, 48, 255]] },
    { id: "pal_neon", name: "Neon Arcade", colors: [[255, 20, 147], [0, 245, 255], [255, 238, 0], [155, 48, 255]] },
    { id: "pal_pastel", name: "Pastel Dots", colors: [[255, 173, 198], [255, 214, 165], [253, 255, 182], [186, 255, 201], [168, 228, 255], [212, 186, 255]] },
    { id: "pal_patriot", name: "Red White Blue", colors: [[220, 16, 40], [255, 255, 255], [12, 72, 200]] },
    { id: "pal_ocean", name: "Reef & Tide", colors: [[6, 40, 128], [0, 150, 178], [0, 230, 210], [168, 248, 236]] },
    { id: "pal_fire", name: "Ember Sparks", colors: [[160, 8, 8], [255, 88, 0], [255, 204, 0], [255, 248, 210]] },
    { id: "pal_traffic", name: "Signal", colors: [[255, 20, 20], [255, 180, 0], [0, 220, 64]] },
    { id: "pal_monochrome", name: "Noir & Ice", colors: [[255, 255, 255], [148, 172, 204], [48, 64, 96]] },
  ].map((p) => ({ ...p, kind: "palette" }));

  const DEFAULT_SWATCHES = [
    // Whites & Warm Temps
    { name: "Candle 1800K", hex: "#ff7e29" },
    { name: "Ember 2200K", hex: "#ff9b47" },
    { name: "Warm White 2700K", hex: "#ffc178" },
    { name: "Soft White 3200K", hex: "#ffd6a3" },
    { name: "Neutral 4000K", hex: "#ffebd2" },
    { name: "Daylight 6500K", hex: "#fff9f2" },
    // Reds, Corals, Oranges, Yellows
    { name: "Crimson", hex: "#ff1744" },
    { name: "Scarlet", hex: "#ff3b1f" },
    { name: "Coral", hex: "#ff6b6b" },
    { name: "Tangerine", hex: "#ff8c2b" },
    { name: "Amber Gold", hex: "#f5b95b" },
    { name: "Sunbeam", hex: "#ffe600" },
    // Greens & Teals
    { name: "Lime", hex: "#aeea00" },
    { name: "Neon Green", hex: "#00e676" },
    { name: "Emerald", hex: "#10b981" },
    { name: "Mint", hex: "#5eead4" },
    { name: "Teal", hex: "#00bfa5" },
    { name: "Aqua", hex: "#00f5ff" },
    // Blues & Indigos
    { name: "Sky Blue", hex: "#38bdf8" },
    { name: "Electric Blue", hex: "#0091ff" },
    { name: "Cobalt", hex: "#2563eb" },
    { name: "Deep Indigo", hex: "#3b28cc" },
    // Purples, Pinks, Pastels
    { name: "Violet", hex: "#7c4dff" },
    { name: "Orchid", hex: "#c084fc" },
    { name: "Magenta", hex: "#ff00cc" },
    { name: "Hot Pink", hex: "#ff2a85" },
    { name: "Rose Blush", hex: "#ff99c8" },
    { name: "Lavender", hex: "#d8b4fe" },
    { name: "Ice Blue", hex: "#bae6fd" },
    { name: "Peach Cream", hex: "#fde2b8" },
  ];

  const LS_RECENT = "tetra_recent_colors";
  const LS_SAVED_COLORS = "tetra_saved_colors";
  const LS_SAVED_PALETTES = "tetra_saved_palettes";

  let persist = {
    getServerColors: null,
    getServerPalettes: null,
    onSaveColors: null,
    onSavePalettes: null,
    onUseAsGradient: null,
    canSyncServer: () => false,
    toast: (msg) => { if (typeof window.toast === "function") window.toast(msg); },
  };

  function setPersistenceCallbacks(opts) {
    persist = { ...persist, ...(opts || {}) };
  }

  function clamp(v, lo, hi) { return v < lo ? lo : v > hi ? hi : v; }

  function escHtml(s) {
    return String(s ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function normRgb(rgb, fallback = [255, 190, 100]) {
    if (!Array.isArray(rgb) || rgb.length < 3) return [...fallback];
    return [
      clamp(Math.round(Number(rgb[0]) || 0), 0, 255),
      clamp(Math.round(Number(rgb[1]) || 0), 0, 255),
      clamp(Math.round(Number(rgb[2]) || 0), 0, 255),
    ];
  }

  function rgbToHex(rgb, fallback = "#ffbe64") {
    if (!Array.isArray(rgb) || rgb.length < 3) return fallback;
    const [r, g, b] = normRgb(rgb);
    return "#" + [r, g, b].map((v) => v.toString(16).padStart(2, "0")).join("");
  }

  function parseHex(str) {
    if (typeof str !== "string") return null;
    let h = str.trim().replace(/^#/, "");
    if (h.length === 3 && /^[0-9a-fA-F]{3}$/.test(h)) {
      h = h[0] + h[0] + h[1] + h[1] + h[2] + h[2];
    }
    if (!/^[0-9a-fA-F]{6}$/.test(h)) return null;
    return [parseInt(h.slice(0, 2), 16), parseInt(h.slice(2, 4), 16), parseInt(h.slice(4, 6), 16)];
  }

  function hexToRgb(str, fallback = [255, 190, 100]) {
    return parseHex(str) || [...fallback];
  }

  // h in [0, 360), s in [0, 100], v in [0, 100]
  function rgbToHsv(r, g, b) {
    const rn = r / 255, gn = g / 255, bn = b / 255;
    const max = Math.max(rn, gn, bn), min = Math.min(rn, gn, bn);
    const d = max - min;
    let h = 0;
    if (d > 1e-6) {
      if (max === rn) h = ((gn - bn) / d) % 6;
      else if (max === gn) h = (bn - rn) / d + 2;
      else h = (rn - gn) / d + 4;
      h *= 60;
      if (h < 0) h += 360;
    }
    const s = max <= 1e-6 ? 0 : (d / max) * 100;
    const v = max * 100;
    return [h, s, v];
  }

  function hsvToRgb(h, s, v) {
    const hn = ((h % 360) + 360) % 360;
    const sn = clamp(s, 0, 100) / 100;
    const vn = clamp(v, 0, 100) / 100;
    const c = vn * sn;
    const x = c * (1 - Math.abs(((hn / 60) % 2) - 1));
    const m = vn - c;
    let r = 0, g = 0, b = 0;
    if (hn < 60) [r, g, b] = [c, x, 0];
    else if (hn < 120) [r, g, b] = [x, c, 0];
    else if (hn < 180) [r, g, b] = [0, c, x];
    else if (hn < 240) [r, g, b] = [0, x, c];
    else if (hn < 300) [r, g, b] = [x, 0, c];
    else [r, g, b] = [c, 0, x];
    return [Math.round((r + m) * 255), Math.round((g + m) * 255), Math.round((b + m) * 255)];
  }

  function rgbToHsl(r, g, b) {
    const rn = r / 255, gn = g / 255, bn = b / 255;
    const max = Math.max(rn, gn, bn), min = Math.min(rn, gn, bn);
    const l = (max + min) / 2;
    let h = 0, s = 0;
    const d = max - min;
    if (d > 1e-6) {
      s = l > 0.5 ? d / (2 - max - min) : d / (max + min);
      if (max === rn) h = ((gn - bn) / d) % 6;
      else if (max === gn) h = (bn - rn) / d + 2;
      else h = (rn - gn) / d + 4;
      h *= 60;
      if (h < 0) h += 360;
    }
    return [h, s * 100, l * 100];
  }

  function hslToRgb(h, s, l) {
    const hn = ((h % 360) + 360) % 360;
    const sn = clamp(s, 0, 100) / 100;
    const ln = clamp(l, 0, 100) / 100;
    const c = (1 - Math.abs(2 * ln - 1)) * sn;
    const x = c * (1 - Math.abs(((hn / 60) % 2) - 1));
    const m = ln - c / 2;
    let r = 0, g = 0, b = 0;
    if (hn < 60) [r, g, b] = [c, x, 0];
    else if (hn < 120) [r, g, b] = [x, c, 0];
    else if (hn < 180) [r, g, b] = [0, c, x];
    else if (hn < 240) [r, g, b] = [0, x, c];
    else if (hn < 300) [r, g, b] = [x, 0, c];
    else [r, g, b] = [c, 0, x];
    return [Math.round((r + m) * 255), Math.round((g + m) * 255), Math.round((b + m) * 255)];
  }

  // Tanner Helland blackbody approximation (1500K..10000K)
  function kelvinToRgb(kelvin) {
    const k = clamp(Number(kelvin) || 2950, 1500, 10000) / 100;
    let r, g, b;
    if (k <= 66) {
      r = 255;
      g = 99.4708025861 * Math.log(k) - 161.1195681661;
      b = k <= 19 ? 0 : 138.5177312231 * Math.log(k - 10) - 305.0447927307;
    } else {
      r = 329.698727446 * Math.pow(k - 60, -0.1332047592);
      g = 288.1221695283 * Math.pow(k - 60, -0.0755148492);
      b = 255;
    }
    return [clamp(Math.round(r), 0, 255), clamp(Math.round(g), 0, 255), clamp(Math.round(b), 0, 255)];
  }

  function normStops(stops) {
    if (!Array.isArray(stops) || !stops.length) {
      return BUILTIN_PALETTES[0].stops.map((s) => ({ pos: s.pos, color: [...s.color] }));
    }
    return stops
      .slice(0, 16)
      .map((s) => ({
        pos: clamp(Number(s.pos) || 0, 0, 1),
        color: typeof s.color === "string" ? hexToRgb(s.color) : normRgb(s.color),
      }))
      .sort((a, b) => a.pos - b.pos);
  }

  function normColors(colors) {
    if (!Array.isArray(colors) || !colors.length) {
      return BUILTIN_DISCRETE_PALETTES[0].colors.map((c) => [...c]);
    }
    return colors.slice(0, 16).map((c) => (typeof c === "string" ? hexToRgb(c) : normRgb(c)));
  }

  function stopsFromColors(colors) {
    const nc = normColors(colors);
    if (nc.length === 1) return [{ pos: 0, color: [...nc[0]] }];
    return nc.map((c, i) => ({ pos: +(i / (nc.length - 1)).toFixed(4), color: [...c] }));
  }

  function colorsFromStops(stops) {
    const ns = normStops(stops);
    return ns.map((s) => [...s.color]);
  }

  function colorsToCssSwatches(colors) {
    const nc = normColors(colors);
    if (nc.length === 1) return rgbToHex(nc[0]);
    const step = 100 / nc.length;
    const parts = [];
    nc.forEach((c, i) => {
      const hex = rgbToHex(c);
      parts.push(`${hex} ${(i * step).toFixed(2)}%`, `${hex} ${((i + 1) * step).toFixed(2)}%`);
    });
    return `linear-gradient(90deg, ${parts.join(", ")})`;
  }

  function resolveSourceForConfig(cfg) {
    const r = cfg || {};
    const wantKind = r.source_kind === "palette" ? "palette" : "gradient";
    const pid = String(r.palette_id || "");
    const linked = r.linked !== undefined ? !!r.linked : (pid !== "custom" && !(Array.isArray(r.stops) && r.stops.length) && !(Array.isArray(r.colors) && r.colors.length));
    if (linked && pid && pid !== "custom") {
      const hit = getAllPalettes().find((p) => p.id === pid);
      if (hit) {
        const stops = hit.kind === "palette" ? stopsFromColors(hit.colors) : normStops(hit.stops);
        const colors = hit.kind === "palette" ? normColors(hit.colors) : colorsFromStops(hit.stops);
        return { kind: wantKind, palette_id: hit.id, linked: true, custom: !!hit.custom, name: hit.name, stops, colors };
      }
    }
    if (wantKind === "palette") {
      const colors = Array.isArray(r.colors) && r.colors.length
        ? normColors(r.colors)
        : (Array.isArray(r.stops) && r.stops.length ? colorsFromStops(r.stops) : normColors(BUILTIN_DISCRETE_PALETTES[0].colors));
      return { kind: "palette", palette_id: "custom", linked: false, custom: true, name: "Custom", stops: stopsFromColors(colors), colors };
    }
    const stops = Array.isArray(r.stops) && r.stops.length
      ? normStops(r.stops)
      : normStops((BUILTIN_PALETTES.find((p) => p.id === pid) || BUILTIN_PALETTES[0]).stops);
    return { kind: "gradient", palette_id: "custom", linked: false, custom: true, name: "Custom", stops, colors: colorsFromStops(stops) };
  }

  function resolveStopsForConfig(cfg) {
    return resolveSourceForConfig(cfg).stops;
  }

  function sampleStops(stops, pos) {
    const ns = normStops(stops);
    const u = clamp(Number(pos) || 0, 0, 1);
    if (u <= ns[0].pos) return [...ns[0].color];
    if (u >= ns[ns.length - 1].pos) return [...ns[ns.length - 1].color];
    let i = 0;
    while (i + 1 < ns.length && ns[i + 1].pos < u) i++;
    const a = ns[i], b = ns[i + 1];
    const span = b.pos - a.pos;
    const f = span <= 1e-6 ? 0 : (u - a.pos) / span;
    return [
      Math.round(a.color[0] + (b.color[0] - a.color[0]) * f),
      Math.round(a.color[1] + (b.color[1] - a.color[1]) * f),
      Math.round(a.color[2] + (b.color[2] - a.color[2]) * f),
    ];
  }

  function stopsToCssGradient(stops, blend = "smooth") {
    const ns = normStops(stops);
    if (ns.length === 1) return rgbToHex(ns[0].color);
    if (blend === "hard") {
      const parts = [];
      for (let i = 0; i < ns.length; i++) {
        const start = i === 0 ? 0 : ((ns[i - 1].pos + ns[i].pos) * 50);
        const end = i === ns.length - 1 ? 100 : ((ns[i].pos + ns[i + 1].pos) * 50);
        const hex = rgbToHex(ns[i].color);
        parts.push(`${hex} ${start.toFixed(1)}%`, `${hex} ${end.toFixed(1)}%`);
      }
      return `linear-gradient(90deg, ${parts.join(", ")})`;
    }
    const parts = ns.map((s) => `${rgbToHex(s.color)} ${(s.pos * 100).toFixed(1)}%`);
    return `linear-gradient(90deg, ${parts.join(", ")})`;
  }

  function computeHarmonies(rgb) {
    const [r, g, b] = normRgb(rgb);
    const [h, s, v] = rgbToHsv(r, g, b);
    const effS = Math.max(s, 35);
    const effV = Math.max(v, 45);
    const at = (deg) => hsvToRgb(h + deg, effS, effV);
    return {
      comp: [[r, g, b], at(180)],
      analog: [at(-30), [r, g, b], at(30)],
      triad: [[r, g, b], at(120), at(240)],
      split: [[r, g, b], at(150), at(210)],
    };
  }

  function randomVividRgb() {
    return hsvToRgb(Math.random() * 360, 75 + Math.random() * 25, 85 + Math.random() * 15);
  }

  function randomHarmonyStops() {
    const base = randomVividRgb();
    const h = computeHarmonies(base);
    const keys = ["comp", "analog", "triad", "split"];
    const cols = h[keys[Math.floor(Math.random() * keys.length)]];
    const n = cols.length;
    return cols.map((c, i) => ({ pos: n === 1 ? 0 : i / (n - 1), color: c }));
  }

  // Persistence helpers
  function readLs(key, fallback) {
    try {
      const raw = localStorage.getItem(key);
      return raw ? JSON.parse(raw) : fallback;
    } catch (_) {
      return fallback;
    }
  }
  function writeLs(key, val) {
    try { localStorage.setItem(key, JSON.stringify(val)); } catch (_) {}
  }

  function getRecentColors() {
    const arr = readLs(LS_RECENT, []);
    return Array.isArray(arr) ? arr.filter((x) => typeof x === "string" && parseHex(x)).slice(0, 10) : [];
  }

  function pushRecentColor(rgb) {
    const hex = rgbToHex(rgb).toLowerCase();
    const next = [hex, ...getRecentColors().filter((x) => x.toLowerCase() !== hex)].slice(0, 10);
    writeLs(LS_RECENT, next);
  }

  function isBuiltinSourceId(id) {
    const pid = String(id || "");
    if (!pid || pid === "custom") return false;
    return BUILTIN_PALETTES.some((p) => p.id === pid) || BUILTIN_DISCRETE_PALETTES.some((p) => p.id === pid);
  }

  function _getServerColorList() {
    const srv = typeof persist.getServerColors === "function" ? persist.getServerColors() : null;
    return Array.isArray(srv) ? srv.filter((x) => typeof x === "string" && parseHex(x)).slice(0, 32) : [];
  }

  function _getServerPaletteRaw() {
    const srv = typeof persist.getServerPalettes === "function" ? persist.getServerPalettes() : null;
    return Array.isArray(srv) ? srv : [];
  }

  function _getServerPaletteIds() {
    return new Set(_getServerPaletteRaw().map((p) => (p && typeof p.id === "string" ? p.id : "")).filter(Boolean));
  }

  function isServerSyncedSource(idOrEntry) {
    const id = typeof idOrEntry === "string" ? idOrEntry : String(idOrEntry?.id || idOrEntry?.palette_id || "");
    if (!id || id === "custom") return false;
    if (isBuiltinSourceId(id)) return true;
    if (typeof idOrEntry === "object" && idOrEntry && idOrEntry.custom === false) return true;
    if (persist.canSyncServer()) return true;
    return _getServerPaletteIds().has(id);
  }

  function canModifySavedPalette(id) {
    const pid = String(id || "");
    if (!pid) return false;
    if (persist.canSyncServer()) return true;
    if (_getServerPaletteIds().has(pid)) return false;
    const loc = readLs(LS_SAVED_PALETTES, []);
    return Array.isArray(loc) && loc.some((p) => p && p.id === pid);
  }

  function canModifySavedColor(hex) {
    const target = String(hex || "").toLowerCase();
    if (!target) return false;
    if (persist.canSyncServer()) return true;
    if (_getServerColorList().some((x) => x.toLowerCase() === target)) return false;
    const loc = readLs(LS_SAVED_COLORS, []);
    return Array.isArray(loc) && loc.some((x) => String(x || "").toLowerCase() === target);
  }

  function getSavedColors() {
    const srv = _getServerColorList();
    const locRaw = readLs(LS_SAVED_COLORS, []);
    const loc = Array.isArray(locRaw) ? locRaw.filter((x) => typeof x === "string" && parseHex(x)).slice(0, 32) : [];
    if (persist.canSyncServer()) {
      return srv.length > 0 ? srv : loc;
    }
    const seen = new Set();
    const out = [];
    for (const hex of [...loc, ...srv]) {
      const k = hex.toLowerCase();
      if (seen.has(k)) continue;
      seen.add(k);
      out.push(hex);
      if (out.length >= 32) break;
    }
    return out;
  }

  function saveColor(rgb) {
    const hex = rgbToHex(rgb).toLowerCase();
    if (!persist.canSyncServer()) {
      const locRaw = readLs(LS_SAVED_COLORS, []);
      const loc = Array.isArray(locRaw) ? locRaw.filter((x) => typeof x === "string" && parseHex(x)) : [];
      if (!_getServerColorList().some((x) => x.toLowerCase() === hex) && !loc.some((x) => x.toLowerCase() === hex)) {
        writeLs(LS_SAVED_COLORS, [hex, ...loc].slice(0, 32));
      }
      return getSavedColors();
    }
    const cur = getSavedColors();
    if (cur.some((x) => x.toLowerCase() === hex)) return cur;
    const next = [hex, ...cur].slice(0, 32);
    writeLs(LS_SAVED_COLORS, next);
    if (typeof persist.onSaveColors === "function") {
      persist.onSaveColors(next);
    }
    return next;
  }

  function removeSavedColor(hex) {
    const target = String(hex || "").toLowerCase();
    if (!persist.canSyncServer()) {
      if (!canModifySavedColor(target)) {
        persist.toast("Shared color cannot be removed in Guest Mode");
        return getSavedColors();
      }
      const locRaw = readLs(LS_SAVED_COLORS, []);
      const loc = Array.isArray(locRaw) ? locRaw.filter((x) => typeof x === "string" && x.toLowerCase() !== target) : [];
      writeLs(LS_SAVED_COLORS, loc);
      return getSavedColors();
    }
    const next = getSavedColors().filter((x) => x.toLowerCase() !== target);
    writeLs(LS_SAVED_COLORS, next);
    if (typeof persist.onSaveColors === "function") {
      persist.onSaveColors(next);
    }
    return next;
  }

  function _serializeSavedEntry(p) {
    const kind = p.kind === "palette" ? "palette" : "gradient";
    if (kind === "palette") {
      return { id: p.id, name: p.name, kind: "palette", colors: normColors(p.colors || colorsFromStops(p.stops)) };
    }
    return { id: p.id, name: p.name, kind: "gradient", stops: normStops(p.stops) };
  }

  function _parseSavedPaletteEntry(p, flags = {}) {
    if (!p || typeof p.id !== "string") return null;
    const kind = p.kind === "palette" ? "palette" : "gradient";
    const meta = {
      id: p.id,
      name: String(p.name || "Custom"),
      kind,
      custom: true,
      localOnly: !!flags.localOnly,
      serverOnly: !!flags.serverOnly,
    };
    if (kind === "palette") {
      const cols = Array.isArray(p.colors) && p.colors.length
        ? normColors(p.colors)
        : (Array.isArray(p.stops) && p.stops.length ? colorsFromStops(p.stops) : null);
      if (!cols) return null;
      return { ...meta, colors: cols, stops: stopsFromColors(cols) };
    }
    if (!Array.isArray(p.stops) || !p.stops.length) return null;
    const st = normStops(p.stops);
    return { ...meta, stops: st, colors: colorsFromStops(st) };
  }

  function _readLocalOnlyPalettesRaw() {
    const loc = readLs(LS_SAVED_PALETTES, []);
    return Array.isArray(loc) ? loc.filter((p) => p && typeof p.id === "string") : [];
  }

  function getSavedPalettes() {
    const srv = _getServerPaletteRaw();
    const loc = _readLocalOnlyPalettesRaw();
    const out = [];
    if (persist.canSyncServer()) {
      const raw = srv.length > 0 ? srv : loc;
      for (const p of raw) {
        const parsed = _parseSavedPaletteEntry(p, { localOnly: false, serverOnly: false });
        if (parsed) out.push(parsed);
        if (out.length >= 64) break;
      }
      return out;
    }
    const srvIds = new Set();
    const srvParsed = [];
    for (const p of srv) {
      const parsed = _parseSavedPaletteEntry(p, { localOnly: false, serverOnly: true });
      if (parsed && !srvIds.has(parsed.id)) {
        srvIds.add(parsed.id);
        srvParsed.push(parsed);
      }
    }
    const seen = new Set(srvIds);
    for (const p of loc) {
      if (seen.has(p.id)) continue;
      const parsed = _parseSavedPaletteEntry(p, { localOnly: true, serverOnly: false });
      if (parsed) {
        seen.add(parsed.id);
        out.push(parsed);
      }
      if (out.length >= 64) break;
    }
    for (const p of srvParsed) {
      if (out.length >= 64) break;
      out.push(p);
    }
    return out;
  }

  function getAllGradients() {
    return [...getSavedPalettes().filter((p) => p.kind === "gradient"), ...BUILTIN_PALETTES];
  }

  function getAllDiscretePalettes() {
    return [...getSavedPalettes().filter((p) => p.kind === "palette"), ...BUILTIN_DISCRETE_PALETTES];
  }

  function getAllSources(kind) {
    if (kind === "palette") return getAllDiscretePalettes();
    if (kind === "gradient") return getAllGradients();
    return [...getSavedPalettes(), ...BUILTIN_DISCRETE_PALETTES, ...BUILTIN_PALETTES];
  }

  function getAllPalettes() {
    return getAllSources();
  }

  function savePalette(name, data, kind = "gradient") {
    const k = kind === "palette" ? "palette" : "gradient";
    const cleanName = String(name || "").trim() || (k === "palette" ? "My Palette" : "My Gradient");
    const prefix = k === "palette" ? "pal_c_" : "cp_";
    const id = prefix + Math.random().toString(16).slice(2, 10);
    const entry = k === "palette"
      ? { id, name: cleanName, kind: "palette", colors: normColors(data) }
      : { id, name: cleanName, kind: "gradient", stops: normStops(data) };
    if (!persist.canSyncServer()) {
      const srvIds = _getServerPaletteIds();
      const loc = _readLocalOnlyPalettesRaw().filter((p) => !srvIds.has(p.id) && p.id !== id);
      writeLs(LS_SAVED_PALETTES, [entry, ...loc.map(_serializeSavedEntry)].slice(0, 64));
      return { ...entry, custom: true, localOnly: true, serverOnly: false };
    }
    const next = [entry, ...getSavedPalettes().map(_serializeSavedEntry)].slice(0, 64);
    writeLs(LS_SAVED_PALETTES, next);
    if (typeof persist.onSavePalettes === "function") {
      persist.onSavePalettes(next);
    }
    return { ...entry, custom: true, localOnly: false, serverOnly: false };
  }

  function updateSavedPalette(id, data, kind) {
    if (!canModifySavedPalette(id)) return null;
    if (!persist.canSyncServer()) {
      const loc = _readLocalOnlyPalettesRaw();
      const hit = loc.find((p) => p.id === id);
      if (!hit) return null;
      const k = kind === "palette" ? "palette" : (kind === "gradient" ? "gradient" : (hit.kind === "palette" ? "palette" : "gradient"));
      const updated = k === "palette"
        ? { id: hit.id, name: hit.name, kind: "palette", colors: normColors(data) }
        : { id: hit.id, name: hit.name, kind: "gradient", stops: normStops(data) };
      writeLs(LS_SAVED_PALETTES, loc.map((p) => (p.id === id ? updated : _serializeSavedEntry(p))).slice(0, 64));
      return { ...updated, custom: true, localOnly: true, serverOnly: false };
    }
    const cur = getSavedPalettes();
    const hit = cur.find((p) => p.id === id);
    if (!hit) return null;
    const k = kind === "palette" ? "palette" : (kind === "gradient" ? "gradient" : hit.kind);
    const updated = k === "palette"
      ? { id: hit.id, name: hit.name, kind: "palette", colors: normColors(data) }
      : { id: hit.id, name: hit.name, kind: "gradient", stops: normStops(data) };
    const next = cur.map((p) => (p.id === id ? updated : _serializeSavedEntry(p))).slice(0, 64);
    writeLs(LS_SAVED_PALETTES, next);
    if (typeof persist.onSavePalettes === "function") {
      persist.onSavePalettes(next);
    }
    return { ...updated, custom: true, localOnly: false, serverOnly: false };
  }

  function removeSavedPalette(id) {
    if (!persist.canSyncServer()) {
      if (!canModifySavedPalette(id)) return getSavedPalettes().map(_serializeSavedEntry);
      const loc = _readLocalOnlyPalettesRaw().filter((p) => p.id !== id).map(_serializeSavedEntry);
      writeLs(LS_SAVED_PALETTES, loc);
      return loc;
    }
    const next = getSavedPalettes()
      .filter((p) => p.id !== id)
      .map(_serializeSavedEntry);
    writeLs(LS_SAVED_PALETTES, next);
    if (typeof persist.onSavePalettes === "function") {
      persist.onSavePalettes(next);
    }
    return next;
  }

  function _inlineSingleSourceForSend(obj) {
    if (!obj || typeof obj !== "object") return obj;
    const pid = String(obj.palette_id || "");
    if (!pid || pid === "custom" || isServerSyncedSource(pid)) return obj;
    const src = resolveSourceForConfig(obj);
    const out = { ...obj, palette_id: "custom" };
    if ("linked" in obj) out.linked = false;
    if (src.kind === "palette" || obj.source_kind === "palette") {
      out.source_kind = "palette";
      out.colors = src.colors.map((c) => [...c]);
      out.stops = [];
    } else {
      out.source_kind = "gradient";
      out.stops = src.stops.map((s) => ({ pos: s.pos, color: [...s.color] }));
      out.colors = [];
    }
    return out;
  }

  function inlineLocalSourcesForSend(cfx) {
    if (!cfx || typeof cfx !== "object") return cfx;
    const out = _inlineSingleSourceForSend(cfx);
    if (Array.isArray(out.layers)) {
      out.layers = out.layers.map((ly) => _inlineSingleSourceForSend(ly));
    }
    return out;
  }

  function getPaletteName(id) {
    const hit = getAllPalettes().find((p) => p.id === id);
    return hit ? hit.name : id === "custom" ? "Custom" : id || "Custom";
  }

  // ---- Reusable Single-Color Picker ----
  function mountColorPicker(containerEl, options = {}) {
    if (!containerEl) return null;
    const compact = !!options.compact;
    const showHarmonies = options.showHarmonies !== false;
    const showPalettes = !!options.showPalettes;
    const onChange = typeof options.onChange === "function" ? options.onChange : () => {};
    const onUseAsGradient = typeof options.onUseAsGradient === "function" ? options.onUseAsGradient : null;

    let [h, s, v] = rgbToHsv(...normRgb(options.rgb));
    let modelTab = "hsv"; // "hsv" | "rgb" | "hsl"
    let harmonyTab = "analog"; // "analog" | "comp" | "triad" | "split"
    let dragging = false;
    let lastKelvin = 2950;
    const hasEyeDropper = typeof window.EyeDropper === "function";

    const root = document.createElement("div");
    root.className = `tcp-root ${compact ? "is-compact" : ""}`;
    root.innerHTML = `
      <div class="tcp-top-row">
        <div class="tcp-preview" title="Current color"></div>
        <div class="tcp-hex-wrap">
          <span class="tcp-hex-hash">#</span>
          <input type="text" class="tcp-hex-input" maxlength="7" spellcheck="false" autocomplete="off" aria-label="Hex color" />
        </div>
        <div class="tcp-top-actions">
          <button type="button" class="btn btn-sm btn-subtle tcp-btn-copy" title="Copy hex code">Copy</button>
          ${hasEyeDropper ? `<button type="button" class="btn btn-sm btn-subtle tcp-btn-eye" title="Pick color from screen">Dropper</button>` : ""}
          <button type="button" class="btn btn-sm btn-subtle tcp-btn-rand" title="Random vivid color">Rand</button>
          <button type="button" class="btn btn-sm btn-subtle tcp-btn-save" title="Save to favorites">+ Save</button>
        </div>
      </div>

      <div class="tcp-main ${compact ? "is-compact" : ""}">
        <div class="tcp-sv-col">
          <div class="tcp-sv-box" tabindex="0" aria-label="Saturation and brightness">
            <div class="tcp-sv-white"></div>
            <div class="tcp-sv-black"></div>
            <div class="tcp-sv-cursor"></div>
          </div>
          <div class="tcp-bar-wrap">
            <div class="tcp-hue-bar" title="Hue (0–360°)"><div class="tcp-bar-thumb tcp-hue-thumb"></div></div>
          </div>
          <div class="tcp-bar-wrap">
            <div class="tcp-kelvin-bar" title="Color temperature (1500K–10000K)"><div class="tcp-bar-thumb tcp-kelvin-thumb"></div></div>
            <span class="tcp-kelvin-lbl muted">K</span>
          </div>
        </div>

        <div class="tcp-ctrl-col">
          <div class="tcp-tabs">
            <button type="button" class="tcp-tab active" data-tab="hsv">HSV</button>
            <button type="button" class="tcp-tab" data-tab="rgb">RGB</button>
            <button type="button" class="tcp-tab" data-tab="hsl">HSL</button>
          </div>
          <div class="tcp-sliders"></div>

          ${showHarmonies ? `
            <div class="tcp-section">
              <div class="tcp-sec-head">
                <span class="tcp-sec-title">Harmonies</span>
                <div class="tcp-mini-tabs">
                  <button type="button" class="tcp-mini-tab active" data-h="analog">Analog</button>
                  <button type="button" class="tcp-mini-tab" data-h="comp">Comp</button>
                  <button type="button" class="tcp-mini-tab" data-h="triad">Triad</button>
                  <button type="button" class="tcp-mini-tab" data-h="split">Split</button>
                </div>
                ${onUseAsGradient ? `<button type="button" class="btn btn-sm btn-subtle tcp-btn-grad-harm" title="Switch to Gradient using this harmony" style="padding:1px 6px; font-size:0.68rem;">&rarr; Grad</button>` : ""}
              </div>
              <div class="tcp-harmony-row"></div>
            </div>` : ""}

          <div class="tcp-section">
            <div class="tcp-sec-head"><span class="tcp-sec-title">Swatches</span></div>
            <div class="tcp-swatches-grid"></div>
          </div>

          <div class="tcp-section tcp-saved-sec hidden">
            <div class="tcp-sec-head"><span class="tcp-sec-title">Saved Favorites</span><span class="muted" style="font-size:0.66rem;">right-click to remove</span></div>
            <div class="tcp-saved-row"></div>
          </div>

          <div class="tcp-section tcp-recent-sec hidden">
            <div class="tcp-sec-head"><span class="tcp-sec-title">Recent</span></div>
            <div class="tcp-recent-row"></div>
          </div>

          ${showPalettes && onUseAsGradient ? `
            <div class="tcp-section">
              <div class="tcp-sec-head"><span class="tcp-sec-title">Quick Gradients</span></div>
              <div class="tcp-quick-pals"></div>
            </div>` : ""}
        </div>
      </div>
    `;

    containerEl.innerHTML = "";
    containerEl.appendChild(root);

    const previewEl = root.querySelector(".tcp-preview");
    const hexInput = root.querySelector(".tcp-hex-input");
    const svBox = root.querySelector(".tcp-sv-box");
    const svCursor = root.querySelector(".tcp-sv-cursor");
    const hueBar = root.querySelector(".tcp-hue-bar");
    const hueThumb = root.querySelector(".tcp-hue-thumb");
    const kelvinBar = root.querySelector(".tcp-kelvin-bar");
    const kelvinThumb = root.querySelector(".tcp-kelvin-thumb");
    const kelvinLbl = root.querySelector(".tcp-kelvin-lbl");
    const slidersEl = root.querySelector(".tcp-sliders");
    const harmonyRow = root.querySelector(".tcp-harmony-row");
    const swatchesGrid = root.querySelector(".tcp-swatches-grid");
    const savedSec = root.querySelector(".tcp-saved-sec");
    const savedRow = root.querySelector(".tcp-saved-row");
    const recentSec = root.querySelector(".tcp-recent-sec");
    const recentRow = root.querySelector(".tcp-recent-row");
    const quickPals = root.querySelector(".tcp-quick-pals");

    const curRgb = () => hsvToRgb(h, s, v);

    function emit(isFinal) {
      const rgb = curRgb();
      if (isFinal) {
        pushRecentColor(rgb);
        renderRecent();
      }
      onChange(rgb, isFinal);
    }

    function renderSwatches() {
      swatchesGrid.innerHTML = DEFAULT_SWATCHES.map(
        (sw) => `<button type="button" class="tcp-swatch" data-hex="${sw.hex}" title="${escHtml(sw.name)} (${sw.hex.toUpperCase()})" style="background:${sw.hex};"></button>`
      ).join("");
      swatchesGrid.querySelectorAll(".tcp-swatch").forEach((btn) => {
        btn.addEventListener("click", () => {
          const rgb = hexToRgb(btn.dataset.hex);
          [h, s, v] = rgbToHsv(...rgb);
          updateVisuals();
          emit(true);
        });
      });
    }

    function renderSaved() {
      const cols = getSavedColors();
      savedSec.classList.toggle("hidden", !cols.length);
      savedRow.innerHTML = cols.map((hex) => {
        const hint = canModifySavedColor(hex) ? " (right-click to remove)" : " (shared)";
        return `<button type="button" class="tcp-swatch" data-hex="${escHtml(hex)}" title="${escHtml(hex.toUpperCase())}${hint}" style="background:${escHtml(hex)};"></button>`;
      }).join("");
      savedRow.querySelectorAll(".tcp-swatch").forEach((btn) => {
        btn.addEventListener("click", () => {
          [h, s, v] = rgbToHsv(...hexToRgb(btn.dataset.hex));
          updateVisuals();
          emit(true);
        });
        btn.addEventListener("contextmenu", (ev) => {
          ev.preventDefault();
          removeSavedColor(btn.dataset.hex);
          renderSaved();
        });
      });
    }

    function renderRecent() {
      const cols = getRecentColors();
      recentSec.classList.toggle("hidden", !cols.length);
      recentRow.innerHTML = cols.map(
        (hex) => `<button type="button" class="tcp-swatch" data-hex="${escHtml(hex)}" title="${escHtml(hex.toUpperCase())}" style="background:${escHtml(hex)};"></button>`
      ).join("");
      recentRow.querySelectorAll(".tcp-swatch").forEach((btn) => {
        btn.addEventListener("click", () => {
          [h, s, v] = rgbToHsv(...hexToRgb(btn.dataset.hex));
          updateVisuals();
          emit(true);
        });
      });
    }

    function renderQuickPals() {
      if (!quickPals || !onUseAsGradient) return;
      quickPals.innerHTML = BUILTIN_PALETTES.slice(0, 8)
        .map(
          (p) => `<button type="button" class="tcp-qpal" data-pid="${escHtml(p.id)}" title="Switch to ${escHtml(p.name)} gradient" style="background:${stopsToCssGradient(p.stops)};"><span>${escHtml(p.name.split(" ")[0])}</span></button>`
        )
        .join("");
      quickPals.querySelectorAll(".tcp-qpal").forEach((btn) => {
        btn.addEventListener("click", () => {
          const p = BUILTIN_PALETTES.find((x) => x.id === btn.dataset.pid);
          if (p) onUseAsGradient(normStops(p.stops), p.id);
        });
      });
    }

    function renderHarmonies() {
      if (!harmonyRow) return;
      const harms = computeHarmonies(curRgb());
      const cols = harms[harmonyTab] || harms.analog;
      harmonyRow.innerHTML = cols
        .map((c) => {
          const hex = rgbToHex(c);
          return `<button type="button" class="tcp-harm-chip" data-hex="${hex}" title="${hex.toUpperCase()}" style="background:${hex};"></button>`;
        })
        .join("");
      harmonyRow.querySelectorAll(".tcp-harm-chip").forEach((btn) => {
        btn.addEventListener("click", () => {
          [h, s, v] = rgbToHsv(...hexToRgb(btn.dataset.hex));
          updateVisuals();
          emit(true);
        });
      });
    }

    function buildSliders() {
      const defs =
        modelTab === "hsv"
          ? [
              { k: "h", lbl: "H", max: 360, unit: "°" },
              { k: "s", lbl: "S", max: 100, unit: "%" },
              { k: "v", lbl: "V", max: 100, unit: "%" },
            ]
          : modelTab === "rgb"
          ? [
              { k: "r", lbl: "R", max: 255, unit: "" },
              { k: "g", lbl: "G", max: 255, unit: "" },
              { k: "b", lbl: "B", max: 255, unit: "" },
            ]
          : [
              { k: "h", lbl: "H", max: 360, unit: "°" },
              { k: "s", lbl: "S", max: 100, unit: "%" },
              { k: "l", lbl: "L", max: 100, unit: "%" },
            ];
      slidersEl.innerHTML = defs
        .map(
          (d) => `
            <div class="tcp-sl-row" data-k="${d.k}">
              <span class="tcp-sl-lbl">${d.lbl}</span>
              <input type="range" class="tcp-sl-range" min="0" max="${d.max}" step="1" data-k="${d.k}" />
              <input type="number" class="tcp-sl-num" min="0" max="${d.max}" step="1" data-k="${d.k}" />
            </div>`
        )
        .join("");

      const applyChannel = (k, val, isFinal) => {
        const num = Number(val);
        if (!Number.isFinite(num)) return;
        if (modelTab === "hsv") {
          if (k === "h") h = clamp(num, 0, 360) % 360;
          if (k === "s") s = clamp(num, 0, 100);
          if (k === "v") v = clamp(num, 0, 100);
        } else if (modelTab === "rgb") {
          const rgb = curRgb();
          if (k === "r") rgb[0] = clamp(Math.round(num), 0, 255);
          if (k === "g") rgb[1] = clamp(Math.round(num), 0, 255);
          if (k === "b") rgb[2] = clamp(Math.round(num), 0, 255);
          const [nh, ns, nv] = rgbToHsv(...rgb);
          if (ns > 0.1 && nv > 0.1) h = nh;
          s = ns;
          v = nv;
        } else {
          const [ch, cs, cl] = rgbToHsl(...curRgb());
          let nh = ch, ns = cs, nl = cl;
          if (k === "h") nh = clamp(num, 0, 360) % 360;
          if (k === "s") ns = clamp(num, 0, 100);
          if (k === "l") nl = clamp(num, 0, 100);
          const [rh, rs, rv] = rgbToHsv(...hslToRgb(nh, ns, nl));
          h = k === "h" ? nh : (rs > 0.1 ? rh : h);
          s = rs;
          v = rv;
        }
        updateVisuals(k);
        emit(isFinal);
      };

      slidersEl.querySelectorAll(".tcp-sl-range").forEach((rng) => {
        rng.addEventListener("pointerdown", () => { dragging = true; });
        rng.addEventListener("pointerup", () => { dragging = false; });
        rng.addEventListener("pointercancel", () => { dragging = false; });
        rng.addEventListener("input", () => applyChannel(rng.dataset.k, rng.value, false));
        rng.addEventListener("change", () => { dragging = false; applyChannel(rng.dataset.k, rng.value, true); });
      });
      slidersEl.querySelectorAll(".tcp-sl-num").forEach((inp) => {
        inp.addEventListener("input", () => applyChannel(inp.dataset.k, inp.value, false));
        inp.addEventListener("change", () => applyChannel(inp.dataset.k, inp.value, true));
      });
    }

    function updateVisuals(skipNumKey = null) {
      const rgb = curRgb();
      const hex = rgbToHex(rgb);
      const pureHueHex = rgbToHex(hsvToRgb(h, 100, 100));
      previewEl.style.background = hex;
      if (document.activeElement !== hexInput) {
        hexInput.value = hex.slice(1).toUpperCase();
      }
      svBox.style.background = pureHueHex;
      svCursor.style.left = `${clamp(s, 0, 100)}%`;
      svCursor.style.top = `${100 - clamp(v, 0, 100)}%`;
      svCursor.style.background = hex;
      hueThumb.style.left = `${clamp((h / 360) * 100, 0, 100)}%`;
      hueThumb.style.background = pureHueHex;
      const kPct = clamp(((lastKelvin - 1500) / (10000 - 1500)) * 100, 0, 100);
      kelvinThumb.style.left = `${kPct}%`;

      // Update channel sliders & dynamic track gradients
      const vals =
        modelTab === "hsv"
          ? { h: Math.round(h), s: Math.round(s), v: Math.round(v) }
          : modelTab === "rgb"
          ? { r: rgb[0], g: rgb[1], b: rgb[2] }
          : (() => { const [lh, ls, ll] = rgbToHsl(...rgb); return { h: Math.round(lh), s: Math.round(ls), l: Math.round(ll) }; })();

      slidersEl.querySelectorAll(".tcp-sl-row").forEach((row) => {
        const k = row.dataset.k;
        const rng = row.querySelector(".tcp-sl-range");
        const num = row.querySelector(".tcp-sl-num");
        if (rng && document.activeElement !== rng) rng.value = vals[k];
        if (num && k !== skipNumKey && document.activeElement !== num) num.value = vals[k];
        if (rng) {
          if (modelTab === "hsv") {
            if (k === "h") rng.style.background = "linear-gradient(90deg,#f00,#ff0,#0f0,#0ff,#00f,#f0f,#f00)";
            if (k === "s") rng.style.background = `linear-gradient(90deg,${rgbToHex(hsvToRgb(h, 0, v))},${rgbToHex(hsvToRgb(h, 100, v))})`;
            if (k === "v") rng.style.background = `linear-gradient(90deg,#000,${rgbToHex(hsvToRgb(h, s, 100))})`;
          } else if (modelTab === "rgb") {
            if (k === "r") rng.style.background = `linear-gradient(90deg,rgb(0,${rgb[1]},${rgb[2]}),rgb(255,${rgb[1]},${rgb[2]}))`;
            if (k === "g") rng.style.background = `linear-gradient(90deg,rgb(${rgb[0]},0,${rgb[2]}),rgb(${rgb[0]},255,${rgb[2]}))`;
            if (k === "b") rng.style.background = `linear-gradient(90deg,rgb(${rgb[0]},${rgb[1]},0),rgb(${rgb[0]},${rgb[1]},255))`;
          } else {
            const [lh, ls, ll] = rgbToHsl(...rgb);
            if (k === "h") rng.style.background = "linear-gradient(90deg,#f00,#ff0,#0f0,#0ff,#00f,#f0f,#f00)";
            if (k === "s") rng.style.background = `linear-gradient(90deg,${rgbToHex(hslToRgb(lh, 0, ll))},${rgbToHex(hslToRgb(lh, 100, ll))})`;
            if (k === "l") rng.style.background = `linear-gradient(90deg,#000,${rgbToHex(hslToRgb(lh, ls, 50))},#fff)`;
          }
        }
      });
      renderHarmonies();
    }

    // Pointer-capture drag helper
    function bindDrag(el, onMove) {
      el.addEventListener("pointerdown", (ev) => {
        ev.preventDefault();
        dragging = true;
        try { el.setPointerCapture(ev.pointerId); } catch (_) {}
        onMove(ev, false);
      });
      el.addEventListener("pointermove", (ev) => {
        if (!dragging) return;
        onMove(ev, false);
      });
      const finish = (ev) => {
        if (!dragging) return;
        dragging = false;
        try { el.releasePointerCapture(ev.pointerId); } catch (_) {}
        onMove(ev, true);
      };
      el.addEventListener("pointerup", finish);
      el.addEventListener("pointercancel", finish);
    }

    bindDrag(svBox, (ev, isFinal) => {
      const rect = svBox.getBoundingClientRect();
      if (rect.width <= 0 || rect.height <= 0) return;
      s = clamp(((ev.clientX - rect.left) / rect.width) * 100, 0, 100);
      v = clamp((1 - (ev.clientY - rect.top) / rect.height) * 100, 0, 100);
      updateVisuals();
      emit(isFinal);
    });

    bindDrag(hueBar, (ev, isFinal) => {
      const rect = hueBar.getBoundingClientRect();
      if (rect.width <= 0) return;
      h = clamp(((ev.clientX - rect.left) / rect.width) * 360, 0, 359.9);
      updateVisuals();
      emit(isFinal);
    });

    bindDrag(kelvinBar, (ev, isFinal) => {
      const rect = kelvinBar.getBoundingClientRect();
      if (rect.width <= 0) return;
      const frac = clamp((ev.clientX - rect.left) / rect.width, 0, 1);
      lastKelvin = Math.round((1500 + frac * (10000 - 1500)) / 50) * 50;
      kelvinLbl.textContent = `${lastKelvin}K`;
      [h, s, v] = rgbToHsv(...kelvinToRgb(lastKelvin));
      updateVisuals();
      emit(isFinal);
    });

    hexInput.addEventListener("input", () => {
      const parsed = parseHex(hexInput.value);
      if (!parsed) return;
      [h, s, v] = rgbToHsv(...parsed);
      updateVisuals();
      emit(false);
    });
    hexInput.addEventListener("change", () => {
      const parsed = parseHex(hexInput.value);
      if (parsed) {
        [h, s, v] = rgbToHsv(...parsed);
        updateVisuals();
        emit(true);
      } else {
        hexInput.value = rgbToHex(curRgb()).slice(1).toUpperCase();
      }
    });

    root.querySelectorAll(".tcp-tab").forEach((btn) => {
      btn.addEventListener("click", () => {
        modelTab = btn.dataset.tab;
        root.querySelectorAll(".tcp-tab").forEach((b) => b.classList.toggle("active", b === btn));
        buildSliders();
        updateVisuals();
      });
    });

    root.querySelectorAll(".tcp-mini-tab").forEach((btn) => {
      btn.addEventListener("click", () => {
        harmonyTab = btn.dataset.h;
        root.querySelectorAll(".tcp-mini-tab").forEach((b) => b.classList.toggle("active", b === btn));
        renderHarmonies();
      });
    });

    root.querySelector(".tcp-btn-copy")?.addEventListener("click", async () => {
      const hex = rgbToHex(curRgb()).toUpperCase();
      try {
        await navigator.clipboard.writeText(hex);
        persist.toast(`Copied ${hex}`);
      } catch (_) {
        persist.toast(hex);
      }
    });

    root.querySelector(".tcp-btn-eye")?.addEventListener("click", async () => {
      if (!hasEyeDropper) return;
      try {
        const res = await new window.EyeDropper().open();
        const parsed = parseHex(res.sRGBHex);
        if (parsed) {
          [h, s, v] = rgbToHsv(...parsed);
          updateVisuals();
          emit(true);
        }
      } catch (_) {}
    });

    root.querySelector(".tcp-btn-rand")?.addEventListener("click", () => {
      [h, s, v] = rgbToHsv(...randomVividRgb());
      updateVisuals();
      emit(true);
    });

    root.querySelector(".tcp-btn-save")?.addEventListener("click", () => {
      const rgb = curRgb();
      saveColor(rgb);
      renderSaved();
      persist.toast(`Saved ${rgbToHex(rgb).toUpperCase()}`);
    });

    root.querySelector(".tcp-btn-grad-harm")?.addEventListener("click", () => {
      if (!onUseAsGradient) return;
      const harms = computeHarmonies(curRgb());
      const cols = harms[harmonyTab] || harms.analog;
      const stops = cols.map((c, i) => ({ pos: cols.length === 1 ? 0 : i / (cols.length - 1), color: c }));
      onUseAsGradient(stops, "custom");
    });

    renderSwatches();
    renderSaved();
    renderRecent();
    renderQuickPals();
    buildSliders();
    updateVisuals();

    return {
      isBusy() {
        return dragging || (document.activeElement && root.contains(document.activeElement) && document.activeElement.tagName === "INPUT");
      },
      setRgb(rgb) {
        if (this.isBusy()) return;
        const [nr, ng, nb] = normRgb(rgb);
        const [cr, cg, cb] = curRgb();
        if (nr === cr && ng === cg && nb === cb) return;
        const [nh, ns, nv] = rgbToHsv(nr, ng, nb);
        if (ns > 0.1 && nv > 0.1) h = nh;
        s = ns;
        v = nv;
        updateVisuals();
      },
      getRgb: curRgb,
      refreshSaved() {
        renderSaved();
        renderRecent();
      },
      destroy() {
        containerEl.innerHTML = "";
      },
    };
  }

  // ---- Reusable Gradient, Palette & Pattern Editor ----
  function mountGradientEditor(containerEl, options = {}) {
    if (!containerEl) return null;
    const onChange = typeof options.onChange === "function" ? options.onChange : () => {};

    let mode = isColorFxMode(options.mode) ? canonicalColorFxMode(options.mode) : "pattern";
    let cfg = normalizeColorFx(options.config);
    let selectedIdx = 0;
    let stopEditorOpen = false;
    let draggingPin = -1;
    let subPicker = null;
    let patternEditor = null;
    let draggingSlider = false;

    const root = document.createElement("div");
    root.className = "tgfx-root";
    root.innerHTML = `
      <div class="tgfx-pattern-shell hidden"></div>
      <div class="tgfx-fx-shell">
      <div class="tgfx-kind-row" style="display:flex; align-items:center; justify-content:space-between; gap:8px; margin-bottom:6px; flex-wrap:wrap;">
        <div class="mode-pills tgfx-kind-pills" style="margin:0;">
          <button type="button" class="pill active" data-skind="gradient" style="padding:3px 10px; font-size:0.74rem;">Gradient</button>
          <button type="button" class="pill" data-skind="palette" style="padding:3px 10px; font-size:0.74rem;">Palette</button>
        </div>
        <span class="muted tgfx-link-hint" style="font-size:0.72rem;"></span>
      </div>
      <div class="tgfx-pal-strip" title="Choose a built-in or saved gradient/palette"></div>

      <div class="tgfx-swatch-editor hidden" style="margin:6px 0;">
        <div class="tgfx-swatch-list" style="display:flex; flex-wrap:wrap; gap:6px; align-items:center;"></div>
        <div class="btn-row" style="margin-top:6px; gap:6px; flex-wrap:wrap;">
          <button type="button" class="btn btn-sm btn-subtle tgfx-btn-add-swatch">+ Color</button>
          <button type="button" class="btn btn-sm btn-subtle tgfx-btn-rand-swatch">Random</button>
          <button type="button" class="btn btn-sm btn-subtle tgfx-btn-save-swatch" style="margin-left:auto;">+ Save Palette</button>
        </div>
      </div>

      <div class="tgfx-bar-outer">
        <div class="tgfx-bar" title="Click to add a stop · Drag pins to reposition · Click a pin to edit its color"></div>
      </div>

      <div class="tgfx-stop-toolbar">
        <span class="tgfx-stop-info muted">Stop 1 (0%)</span>
        <button type="button" class="btn btn-sm tgfx-btn-edit-stop">Edit Stop Color</button>
        <button type="button" class="btn btn-sm btn-subtle tgfx-btn-del-stop" title="Remove selected stop">Remove</button>
        <div class="btn-row" style="margin-left:auto; gap:5px; flex-wrap:wrap;">
          <button type="button" class="btn btn-sm btn-subtle tgfx-btn-even" title="Evenly distribute stops">Even</button>
          <button type="button" class="btn btn-sm btn-subtle tgfx-btn-rev-stops" title="Reverse stop colors">Flip</button>
          <button type="button" class="btn btn-sm btn-subtle tgfx-btn-rand-pal" title="Generate random harmonious palette">Random</button>
          <button type="button" class="btn btn-sm btn-subtle tgfx-btn-save-pal" title="Save this gradient">+ Save Gradient</button>
        </div>
      </div>

      <div class="tgfx-stop-picker-wrap hidden"></div>

      <div class="inline-sliders tgfx-sliders" style="margin-top:10px; padding-top:10px;">
        <label>
          <span style="display:flex; justify-content:space-between; align-items:center; gap:6px;">
            <span>Speed <strong class="tgfx-val-speed">0.80x</strong></span>
            <button type="button" class="btn btn-sm btn-subtle tgfx-btn-static" style="padding:1px 6px; font-size:0.68rem;">Static</button>
          </span>
          <input type="range" class="tgfx-sl-speed" min="0" max="800" step="5" value="80" />
        </label>
        <label>
          <span><span class="tgfx-lbl-scale">Repeats</span> <strong class="tgfx-val-scale">1.00x</strong></span>
          <input type="range" class="tgfx-sl-scale" min="10" max="800" step="5" value="100" />
        </label>
        <label class="tgfx-wrap-intensity">
          <span><span class="tgfx-lbl-intensity">Intensity</span> <strong class="tgfx-val-intensity">75%</strong></span>
          <input type="range" class="tgfx-sl-intensity" min="5" max="100" step="1" value="75" />
        </label>
        <label class="tgfx-wrap-on-speed hidden" title="How fast each twinkling light fades in (left = slow, right = fast)">
          <span>On Speed <strong class="tgfx-val-on-speed">1.00x</strong></span>
          <input type="range" class="tgfx-sl-on-speed" min="0" max="100" step="1" value="50" />
        </label>
        <label class="tgfx-wrap-off-speed hidden" title="How fast each twinkling light fades out (left = slow, right = fast)">
          <span>Off Speed <strong class="tgfx-val-off-speed">1.00x</strong></span>
          <input type="range" class="tgfx-sl-off-speed" min="0" max="100" step="1" value="50" />
        </label>
        <label class="tgfx-wrap-offset">
          <span>Offset <strong class="tgfx-val-offset">0%</strong></span>
          <input type="range" class="tgfx-sl-offset" min="0" max="100" step="1" value="0" />
        </label>
        <label>
          <span>Blend</span>
          <select class="tgfx-sel-blend" style="padding:5px 8px;">
            <option value="smooth">Smooth</option>
            <option value="linear">Linear</option>
            <option value="hard">Hard Bands</option>
          </select>
        </label>
        <label>
          <span>Color Space</span>
          <select class="tgfx-sel-space" style="padding:5px 8px;">
            <option value="rgb">RGB</option>
            <option value="oklab">OKLab (Vivid)</option>
            <option value="hsv">HSV (Rainbow)</option>
          </select>
        </label>
        <div class="btn-row" style="align-items:center; gap:14px; padding-top:12px;">
          <label class="checkbox-row" style="margin:0;"><input type="checkbox" class="tgfx-cb-reverse" /><span>Reverse</span></label>
          <label class="checkbox-row" style="margin:0;"><input type="checkbox" class="tgfx-cb-mirror" /><span>Mirror</span></label>
        </div>
      </div>
      </div>
    `;

    containerEl.innerHTML = "";
    containerEl.appendChild(root);

    const patternShell = root.querySelector(".tgfx-pattern-shell");
    const fxShell = root.querySelector(".tgfx-fx-shell");
    const kindPills = root.querySelector(".tgfx-kind-pills");
    const linkHint = root.querySelector(".tgfx-link-hint");
    const swatchEditor = root.querySelector(".tgfx-swatch-editor");
    const swatchList = root.querySelector(".tgfx-swatch-list");
    const barOuter = root.querySelector(".tgfx-bar-outer");
    const stopToolbar = root.querySelector(".tgfx-stop-toolbar");
    const palStrip = root.querySelector(".tgfx-pal-strip");
    const barEl = root.querySelector(".tgfx-bar");
    const stopInfo = root.querySelector(".tgfx-stop-info");
    const btnEditStop = root.querySelector(".tgfx-btn-edit-stop");
    const btnDelStop = root.querySelector(".tgfx-btn-del-stop");
    const stopPickerWrap = root.querySelector(".tgfx-stop-picker-wrap");

    const slSpeed = root.querySelector(".tgfx-sl-speed");
    const valSpeed = root.querySelector(".tgfx-val-speed");
    const btnStatic = root.querySelector(".tgfx-btn-static");
    const slScale = root.querySelector(".tgfx-sl-scale");
    const lblScale = root.querySelector(".tgfx-lbl-scale");
    const valScale = root.querySelector(".tgfx-val-scale");
    const wrapInt = root.querySelector(".tgfx-wrap-intensity");
    const slInt = root.querySelector(".tgfx-sl-intensity");
    const lblInt = root.querySelector(".tgfx-lbl-intensity");
    const valInt = root.querySelector(".tgfx-val-intensity");
    const wrapOnSpeed = root.querySelector(".tgfx-wrap-on-speed");
    const slOnSpeed = root.querySelector(".tgfx-sl-on-speed");
    const valOnSpeed = root.querySelector(".tgfx-val-on-speed");
    const wrapOffSpeed = root.querySelector(".tgfx-wrap-off-speed");
    const slOffSpeed = root.querySelector(".tgfx-sl-off-speed");
    const valOffSpeed = root.querySelector(".tgfx-val-off-speed");
    const wrapOff = root.querySelector(".tgfx-wrap-offset");
    const slOff = root.querySelector(".tgfx-sl-offset");
    const valOff = root.querySelector(".tgfx-val-offset");
    const selBlend = root.querySelector(".tgfx-sel-blend");
    const selSpace = root.querySelector(".tgfx-sel-space");
    const cbRev = root.querySelector(".tgfx-cb-reverse");
    const cbMir = root.querySelector(".tgfx-cb-mirror");

    function cloneCfgOut() {
      const out = {
        ...cfg,
        stops: Array.isArray(cfg.stops) ? cfg.stops.map((s) => ({ pos: s.pos, color: [...s.color] })) : [],
        colors: Array.isArray(cfg.colors) ? cfg.colors.map((c) => [...c]) : [],
        layers: Array.isArray(cfg.layers)
          ? cfg.layers.map((ly) =>
              window.TetraPattern && typeof window.TetraPattern.cloneLayer === "function"
                ? window.TetraPattern.cloneLayer(ly)
                : JSON.parse(JSON.stringify(ly))
            )
          : [],
      };
      return out;
    }

    function emit(isFinal) {
      onChange(inlineLocalSourcesForSend(cloneCfgOut()), isFinal);
    }

    function getActiveColors() {
      if (Array.isArray(cfg.colors) && cfg.colors.length) return normColors(cfg.colors);
      return resolveSourceForConfig(cfg).colors;
    }

    function getActiveStops() {
      if (Array.isArray(cfg.stops) && cfg.stops.length) return normStops(cfg.stops);
      return resolveSourceForConfig(cfg).stops;
    }

    function ensurePatternEditor() {
      if (!patternEditor && window.TetraPattern && typeof window.TetraPattern.mountPatternEditor === "function") {
        patternEditor = window.TetraPattern.mountPatternEditor(patternShell, {
          config: cfg,
          onChange(nextCfg, isFinal) {
            cfg = normalizeColorFx(nextCfg);
            emit(isFinal);
          },
        });
      }
      return patternEditor;
    }

    function syncShell() {
      const isPat = canonicalColorFxMode(mode) === "pattern";
      patternShell.classList.toggle("hidden", !isPat);
      fxShell.classList.toggle("hidden", isPat);
      if (isPat) {
        const pe = ensurePatternEditor();
        if (pe) pe.setConfig(cfg);
        return;
      }
      if (patternEditor && typeof patternEditor.pausePreview === "function") {
        patternEditor.pausePreview();
      }
      const isPal = cfg.source_kind === "palette";
      kindPills.querySelectorAll(".pill").forEach((b) => b.classList.toggle("active", b.dataset.skind === (isPal ? "palette" : "gradient")));
      swatchEditor.classList.toggle("hidden", !isPal);
      barOuter.classList.toggle("hidden", isPal);
      stopToolbar.classList.toggle("hidden", isPal);
      if (isPal) stopPickerWrap.classList.add("hidden");
      else syncSubPicker();
      if (linkHint) {
        const src = resolveSourceForConfig(cfg);
        linkHint.textContent = src.linked ? `Linked: ${src.name}` : "Custom";
      }
    }

    function renderSwatches() {
      if (cfg.source_kind !== "palette") return;
      const cols = getActiveColors();
      swatchList.innerHTML = cols
        .map((c, idx) => {
          const hex = rgbToHex(c);
          return `<div class="tpat-swatch-chip" style="--sw:${hex};" data-idx="${idx}">
            <button type="button" class="tpat-swatch-btn" data-idx="${idx}" title="Color ${idx + 1} (${hex.toUpperCase()}) · Click to edit"><span>${idx + 1}</span></button>
            ${cols.length > 1 ? `<button type="button" class="tpat-swatch-del" data-idx="${idx}" title="Remove color ${idx + 1}">&times;</button>` : ""}
          </div>`;
        })
        .join("");
      swatchList.querySelectorAll(".tpat-swatch-btn").forEach((btn) => {
        btn.addEventListener("click", () => {
          const idx = +btn.dataset.idx;
          const cur = getActiveColors();
          openPopoverPicker(btn, cur[idx], (rgb, isFinal) => {
            const next = getActiveColors();
            next[idx] = [...rgb];
            cfg.palette_id = "custom";
            cfg.colors = next;
            cfg.stops = stopsFromColors(next);
            renderSwatches();
            renderPalettes();
            if (linkHint) linkHint.textContent = "Custom";
            emit(isFinal);
          });
        });
      });
      swatchList.querySelectorAll(".tpat-swatch-del").forEach((btn) => {
        btn.addEventListener("click", (ev) => {
          ev.stopPropagation();
          const idx = +btn.dataset.idx;
          const next = getActiveColors();
          if (next.length <= 1) return;
          next.splice(idx, 1);
          cfg.palette_id = "custom";
          cfg.colors = next;
          cfg.stops = stopsFromColors(next);
          renderSwatches();
          renderPalettes();
          if (linkHint) linkHint.textContent = "Custom";
          emit(true);
        });
      });
    }

    function renderPalettes() {
      const isPal = cfg.source_kind === "palette";
      const pals = getAllSources(isPal ? "palette" : "gradient");
      palStrip.innerHTML = pals
        .map((p) => {
          const bg = p.kind === "palette" ? colorsToCssSwatches(p.colors) : stopsToCssGradient(p.stops);
          const hint = p.serverOnly
            ? " (shared)"
            : (p.localOnly ? " (saved in this browser · right-click to delete)" : (p.custom ? " (right-click to delete)" : ""));
          return `
            <button type="button" class="tgfx-pal-chip ${cfg.palette_id === p.id ? "active" : ""}" data-pid="${escHtml(p.id)}" title="${escHtml(p.name)}${hint}">
              <span class="tgfx-pal-bar" style="background:${bg};"></span>
              <span class="tgfx-pal-name">${escHtml(p.name)}</span>
            </button>`;
        })
        .join("");
      palStrip.querySelectorAll(".tgfx-pal-chip").forEach((btn) => {
        btn.addEventListener("click", () => {
          const p = getAllPalettes().find((x) => x.id === btn.dataset.pid);
          if (!p) return;
          cfg.source_kind = p.kind === "palette" ? "palette" : "gradient";
          if (isServerSyncedSource(p)) {
            cfg.palette_id = p.id;
            cfg.colors = [];
            cfg.stops = [];
          } else {
            cfg.palette_id = "custom";
            if (cfg.source_kind === "palette") {
              cfg.colors = normColors(p.colors || colorsFromStops(p.stops));
              cfg.stops = [];
            } else {
              cfg.stops = normStops(p.stops);
              cfg.colors = [];
            }
          }
          selectedIdx = 0;
          syncShell();
          renderBar();
          renderSwatches();
          renderPalettes();
          emit(true);
        });
        btn.addEventListener("contextmenu", (ev) => {
          const p = getSavedPalettes().find((x) => x.id === btn.dataset.pid);
          if (!p) return;
          ev.preventDefault();
          if (!canModifySavedPalette(p.id)) {
            persist.toast(`Shared ${p.kind === "palette" ? "palette" : "gradient"} cannot be deleted in Guest Mode`);
            return;
          }
          removeSavedPalette(p.id);
          if (cfg.palette_id === p.id) cfg.palette_id = "custom";
          renderPalettes();
          if (patternEditor) patternEditor.refreshSaved();
          persist.toast(`Removed ${p.kind === "palette" ? "palette" : "gradient"} "${p.name}"`);
        });
      });
    }

    function renderBar() {
      if (cfg.source_kind === "palette") return;
      const curStops = getActiveStops();
      if (selectedIdx >= curStops.length) selectedIdx = Math.max(0, curStops.length - 1);
      barEl.style.background = stopsToCssGradient(curStops, cfg.blend);
      barEl.innerHTML = curStops
        .map((st, idx) => {
          const hex = rgbToHex(st.color);
          return `<button type="button" class="tgfx-pin ${idx === selectedIdx ? "selected" : ""}" data-idx="${idx}" style="left:${(st.pos * 100).toFixed(2)}%; background:${hex};" title="Stop ${idx + 1}: ${Math.round(st.pos * 100)}% (${hex.toUpperCase()})"></button>`;
        })
        .join("");
      const cur = curStops[selectedIdx];
      if (cur) {
        stopInfo.textContent = `Stop ${selectedIdx + 1}/${curStops.length} · ${Math.round(cur.pos * 100)}% · ${rgbToHex(cur.color).toUpperCase()}`;
      }
      btnDelStop.disabled = curStops.length <= 2;

      barEl.querySelectorAll(".tgfx-pin").forEach((pin) => {
        let moved = false;
        pin.addEventListener("pointerdown", (ev) => {
          ev.stopPropagation();
          ev.preventDefault();
          selectedIdx = +pin.dataset.idx;
          draggingPin = selectedIdx;
          moved = false;
          try { pin.setPointerCapture(ev.pointerId); } catch (_) {}
          barEl.querySelectorAll(".tgfx-pin").forEach((p, i) => p.classList.toggle("selected", i === selectedIdx));
          syncSubPicker();
        });
        pin.addEventListener("pointermove", (ev) => {
          if (draggingPin < 0) return;
          if (!cfg.stops || !cfg.stops.length) cfg.stops = getActiveStops();
          const rect = barEl.getBoundingClientRect();
          if (rect.width <= 0) return;
          const np = clamp((ev.clientX - rect.left) / rect.width, 0, 1);
          if (Math.abs(np - cfg.stops[draggingPin].pos) > 0.002) moved = true;
          const targetObj = cfg.stops[draggingPin];
          targetObj.pos = np;
          cfg.palette_id = "custom";
          cfg.stops.sort((a, b) => a.pos - b.pos);
          draggingPin = cfg.stops.indexOf(targetObj);
          selectedIdx = draggingPin;
          barEl.style.background = stopsToCssGradient(cfg.stops, cfg.blend);
          pin.style.left = `${(np * 100).toFixed(2)}%`;
          stopInfo.textContent = `Stop ${selectedIdx + 1}/${cfg.stops.length} · ${Math.round(np * 100)}% · ${rgbToHex(targetObj.color).toUpperCase()}`;
          emit(false);
        });
        const endDrag = (ev) => {
          if (draggingPin < 0) return;
          try { pin.releasePointerCapture(ev.pointerId); } catch (_) {}
          draggingPin = -1;
          if (!moved) {
            stopEditorOpen = true;
            syncSubPicker();
          } else {
            renderBar();
            renderPalettes();
            emit(true);
          }
        };
        pin.addEventListener("pointerup", endDrag);
        pin.addEventListener("pointercancel", endDrag);
      });
    }

    function syncSubPicker() {
      stopPickerWrap.classList.toggle("hidden", !stopEditorOpen || cfg.source_kind === "palette");
      btnEditStop.textContent = stopEditorOpen ? "Hide Color Picker" : "Edit Stop Color";
      if (!stopEditorOpen || cfg.source_kind === "palette") return;
      const curStops = getActiveStops();
      const cur = curStops[selectedIdx] || curStops[0];
      if (!cur) return;
      if (!subPicker) {
        subPicker = mountColorPicker(stopPickerWrap, {
          rgb: cur.color,
          compact: true,
          showHarmonies: false,
          showPalettes: false,
          onChange(rgb, isFinal) {
            const nextStops = getActiveStops();
            if (!nextStops[selectedIdx]) return;
            nextStops[selectedIdx].color = [...rgb];
            cfg.stops = nextStops;
            cfg.palette_id = "custom";
            renderBar();
            renderPalettes();
            if (linkHint) linkHint.textContent = "Custom";
            emit(isFinal);
          },
        });
      } else {
        subPicker.setRgb(cur.color);
      }
    }

    function syncControls() {
      const meta = COLOR_FX_META[mode] || COLOR_FX_META.gradient;
      const intMin = meta.intensityMin != null ? meta.intensityMin : 5;
      lblScale.textContent = meta.scaleLabel || "Scale";
      wrapInt.classList.toggle("hidden", !meta.intensityLabel);
      if (meta.intensityLabel) lblInt.textContent = meta.intensityLabel;
      slInt.min = String(intMin);
      wrapOnSpeed.classList.toggle("hidden", !meta.showOnOffSpeed);
      wrapOffSpeed.classList.toggle("hidden", !meta.showOnOffSpeed);
      wrapOff.classList.toggle("hidden", !meta.showOffset);
      btnStatic.classList.toggle("hidden", !meta.showStaticBtn);

      const effInt = Math.max(intMin / 100, cfg.intensity);
      if (!draggingSlider) {
        slSpeed.value = Math.round(cfg.speed * 100);
        slScale.value = Math.round(cfg.scale * 100);
        slInt.value = Math.round(effInt * 100);
        slOnSpeed.value = twinkleSpeedToSlider(cfg.on_speed);
        slOffSpeed.value = twinkleSpeedToSlider(cfg.off_speed);
        slOff.value = Math.round(cfg.offset * 100);
      }
      valSpeed.textContent = cfg.speed <= 0.005 ? "Static" : `${cfg.speed.toFixed(2)}x`;
      valScale.textContent = `${cfg.scale.toFixed(2)}x`;
      valInt.textContent = `${Math.round(effInt * 100)}%`;
      valOnSpeed.textContent = fmtTwinkleSpeed(cfg.on_speed);
      valOffSpeed.textContent = fmtTwinkleSpeed(cfg.off_speed);
      valOff.textContent = `${Math.round(cfg.offset * 100)}%`;
      selBlend.value = cfg.blend || "smooth";
      selSpace.value = cfg.color_space || "rgb";
      cbRev.checked = !!cfg.reverse;
      cbMir.checked = !!cfg.mirror;
    }

    barEl.addEventListener("click", (ev) => {
      if (ev.target.classList.contains("tgfx-pin")) return;
      const nextStops = getActiveStops();
      if (nextStops.length >= 16) {
        persist.toast("Maximum 16 gradient stops");
        return;
      }
      const rect = barEl.getBoundingClientRect();
      if (rect.width <= 0) return;
      const pos = clamp((ev.clientX - rect.left) / rect.width, 0, 1);
      const color = sampleStops(nextStops, pos);
      const added = { pos, color };
      nextStops.push(added);
      nextStops.sort((a, b) => a.pos - b.pos);
      cfg.stops = nextStops;
      selectedIdx = cfg.stops.indexOf(added);
      cfg.palette_id = "custom";
      stopEditorOpen = true;
      renderBar();
      renderPalettes();
      syncSubPicker();
      if (linkHint) linkHint.textContent = "Custom";
      emit(true);
    });

    btnEditStop.addEventListener("click", () => {
      stopEditorOpen = !stopEditorOpen;
      syncSubPicker();
    });

    btnDelStop.addEventListener("click", () => {
      const nextStops = getActiveStops();
      if (nextStops.length <= 2) return;
      nextStops.splice(selectedIdx, 1);
      cfg.stops = nextStops;
      selectedIdx = Math.max(0, Math.min(selectedIdx, cfg.stops.length - 1));
      cfg.palette_id = "custom";
      renderBar();
      renderPalettes();
      syncSubPicker();
      if (linkHint) linkHint.textContent = "Custom";
      emit(true);
    });

    root.querySelector(".tgfx-btn-even")?.addEventListener("click", () => {
      const nextStops = getActiveStops();
      const n = nextStops.length;
      if (n < 2) return;
      nextStops.forEach((s, i) => { s.pos = i / (n - 1); });
      cfg.stops = nextStops;
      cfg.palette_id = "custom";
      renderBar();
      renderPalettes();
      if (linkHint) linkHint.textContent = "Custom";
      emit(true);
    });

    root.querySelector(".tgfx-btn-rev-stops")?.addEventListener("click", () => {
      cfg.stops = getActiveStops().map((s) => ({ pos: 1 - s.pos, color: [...s.color] })).sort((a, b) => a.pos - b.pos);
      cfg.palette_id = "custom";
      renderBar();
      renderPalettes();
      syncSubPicker();
      if (linkHint) linkHint.textContent = "Custom";
      emit(true);
    });

    root.querySelector(".tgfx-btn-rand-pal")?.addEventListener("click", () => {
      cfg.stops = randomHarmonyStops();
      cfg.palette_id = "custom";
      selectedIdx = 0;
      renderBar();
      renderPalettes();
      syncSubPicker();
      if (linkHint) linkHint.textContent = "Custom";
      emit(true);
    });

    root.querySelector(".tgfx-btn-save-pal")?.addEventListener("click", () => {
      const name = prompt("Name this custom gradient:", "My Gradient");
      if (!name) return;
      const entry = savePalette(name, getActiveStops(), "gradient");
      if (isServerSyncedSource(entry)) {
        cfg.palette_id = entry.id;
        cfg.stops = [];
        if (linkHint) linkHint.textContent = `Linked: ${entry.name}`;
      } else {
        cfg.palette_id = "custom";
        cfg.stops = normStops(entry.stops);
        if (linkHint) linkHint.textContent = `Saved locally: ${entry.name}`;
      }
      renderPalettes();
      emit(true);
      persist.toast(entry.localOnly ? `Saved gradient "${entry.name}" (this browser)` : `Saved gradient "${entry.name}"`);
    });

    kindPills.querySelectorAll(".pill").forEach((btn) => {
      btn.addEventListener("click", () => {
        const nextKind = btn.dataset.skind === "palette" ? "palette" : "gradient";
        if (cfg.source_kind === nextKind) return;
        cfg.source_kind = nextKind;
        const list = getAllSources(nextKind);
        if (list.length) {
          const first = list.find((x) => isServerSyncedSource(x)) || list[0];
          if (isServerSyncedSource(first)) {
            cfg.palette_id = first.id;
            cfg.stops = [];
            cfg.colors = [];
          } else {
            cfg.palette_id = "custom";
            cfg.colors = nextKind === "palette" ? normColors(first.colors) : [];
            cfg.stops = nextKind === "gradient" ? normStops(first.stops) : [];
          }
        }
        syncShell();
        renderPalettes();
        renderBar();
        renderSwatches();
        emit(true);
      });
    });

    root.querySelector(".tgfx-btn-add-swatch")?.addEventListener("click", () => {
      const next = getActiveColors();
      if (next.length >= 16) {
        persist.toast("Maximum 16 palette colors");
        return;
      }
      next.push(randomVividRgb());
      cfg.palette_id = "custom";
      cfg.colors = next;
      cfg.stops = stopsFromColors(next);
      renderSwatches();
      renderPalettes();
      if (linkHint) linkHint.textContent = "Custom";
      emit(true);
    });

    root.querySelector(".tgfx-btn-rand-swatch")?.addEventListener("click", () => {
      const next = randomHarmonyStops().map((s) => s.color);
      cfg.palette_id = "custom";
      cfg.colors = next;
      cfg.stops = stopsFromColors(next);
      renderSwatches();
      renderPalettes();
      if (linkHint) linkHint.textContent = "Custom";
      emit(true);
    });

    root.querySelector(".tgfx-btn-save-swatch")?.addEventListener("click", () => {
      const name = prompt("Name this custom palette:", "My Palette");
      if (!name) return;
      const entry = savePalette(name, getActiveColors(), "palette");
      if (isServerSyncedSource(entry)) {
        cfg.palette_id = entry.id;
        cfg.colors = [];
        cfg.stops = [];
        if (linkHint) linkHint.textContent = `Linked: ${entry.name}`;
      } else {
        cfg.palette_id = "custom";
        cfg.colors = normColors(entry.colors);
        cfg.stops = [];
        if (linkHint) linkHint.textContent = `Saved locally: ${entry.name}`;
      }
      renderPalettes();
      emit(true);
      persist.toast(entry.localOnly ? `Saved palette "${entry.name}" (this browser)` : `Saved palette "${entry.name}"`);
    });

    const bindRange = (el, setter) => {
      el.addEventListener("pointerdown", () => { draggingSlider = true; });
      el.addEventListener("pointerup", () => { draggingSlider = false; });
      el.addEventListener("pointercancel", () => { draggingSlider = false; });
      el.addEventListener("input", () => { setter(+el.value); syncControls(); emit(false); });
      el.addEventListener("change", () => { draggingSlider = false; setter(+el.value); syncControls(); emit(true); });
    };
    bindRange(slSpeed, (v) => { cfg.speed = v / 100; });
    bindRange(slScale, (v) => { cfg.scale = v / 100; });
    bindRange(slInt, (v) => { cfg.intensity = v / 100; });
    bindRange(slOnSpeed, (v) => { cfg.on_speed = twinkleSpeedFromSlider(v); });
    bindRange(slOffSpeed, (v) => { cfg.off_speed = twinkleSpeedFromSlider(v); });
    bindRange(slOff, (v) => { cfg.offset = v / 100; });

    btnStatic.addEventListener("click", () => {
      cfg.speed = 0;
      syncControls();
      emit(true);
    });
    selBlend.addEventListener("change", () => { cfg.blend = selBlend.value; renderBar(); emit(true); });
    selSpace.addEventListener("change", () => { cfg.color_space = selSpace.value; emit(true); });
    cbRev.addEventListener("change", () => { cfg.reverse = cbRev.checked; emit(true); });
    cbMir.addEventListener("change", () => { cfg.mirror = cbMir.checked; emit(true); });

    syncShell();
    renderPalettes();
    renderBar();
    renderSwatches();
    syncControls();

    return {
      isBusy() {
        return (
          draggingPin >= 0 ||
          draggingSlider ||
          (subPicker && subPicker.isBusy()) ||
          (patternEditor && typeof patternEditor.isBusy === "function" && patternEditor.isBusy())
        );
      },
      setState(nextMode, nextCfg) {
        if (isColorFxMode(nextMode)) mode = canonicalColorFxMode(nextMode);
        if (this.isBusy()) {
          syncShell();
          syncControls();
          return;
        }
        const incoming = normalizeColorFx(nextCfg);
        cfg = incoming;
        syncShell();
        if (canonicalColorFxMode(mode) !== "pattern") {
          renderBar();
          renderSwatches();
          renderPalettes();
          if (subPicker && cfg.source_kind !== "palette") {
            const st = getActiveStops();
            if (st[selectedIdx]) subPicker.setRgb(st[selectedIdx].color);
          }
          syncControls();
        }
      },
      refreshSaved() {
        renderPalettes();
        renderBar();
        renderSwatches();
        if (subPicker) subPicker.refreshSaved();
        if (patternEditor && typeof patternEditor.refreshSaved === "function") {
          patternEditor.refreshSaved();
        }
      },
    };
  }

  function twinkleSpeedFromSlider(v) {
    const t = clamp(Number(v) || 0, 0, 100);
    const raw = t <= 50 ? 0.1 * Math.pow(10, t / 50) : Math.pow(20, (t - 50) / 50);
    if (raw < 1) return Math.round(raw * 100) / 100;
    if (raw < 10) return Math.round(raw * 20) / 20;
    return Math.round(raw * 2) / 2;
  }

  function twinkleSpeedToSlider(spd) {
    const s = clamp(Number(spd) || 1.0, 0.1, 20.0);
    return Math.round(s <= 1 ? Math.log10(s / 0.1) * 50 : 50 + (Math.log(s) / Math.log(20)) * 50);
  }

  function fmtTwinkleSpeed(spd) {
    const s = clamp(Number(spd) || 1.0, 0.1, 20.0);
    return s >= 10 ? `${s.toFixed(1)}x` : `${s.toFixed(2)}x`;
  }

  function normalizeBlink(raw) {
    const r = raw && typeof raw === "object" ? raw : {};
    return {
      enabled: !!r.enabled,
      off_chance: clamp(r.off_chance != null ? Number(r.off_chance) : 3.0, 0, 100),
      on_chance: clamp(r.on_chance != null ? Number(r.on_chance) : 15.0, 0, 100),
      on_speed: clamp(r.on_speed != null ? Number(r.on_speed) : 1.0, 0.1, 20.0),
      off_speed: clamp(r.off_speed != null ? Number(r.off_speed) : 1.0, 0.1, 20.0),
    };
  }

  function blinkChanceFromSlider(v) {
    const t = clamp(Number(v) || 0, 0, 100);
    if (t <= 0) return 0;
    if (t >= 100) return 100;
    const raw = 0.1 * Math.pow(1000, (t - 1) / 99);
    if (raw < 10) return Math.round(raw * 10) / 10;
    if (raw < 20) return Math.round(raw * 2) / 2;
    return Math.round(raw);
  }

  function blinkChanceToSlider(pct) {
    const p = clamp(Number(pct) || 0, 0, 100);
    if (p <= 0) return 0;
    if (p >= 100) return 100;
    return Math.round(1 + (Math.log(Math.max(0.1, p) / 0.1) / Math.log(1000)) * 99);
  }

  function fmtBlinkChance(pct) {
    const p = clamp(Number(pct) || 0, 0, 100);
    if (p <= 0) return "0%/s";
    if (p < 10) return `${p.toFixed(1)}%/s`;
    return Number.isInteger(p) ? `${p}%/s` : `${p.toFixed(1)}%/s`;
  }

  function stepBlinkState(stateMap, key, count, tSec, blinkCfg) {
    if (!stateMap || count <= 0) return null;
    const bc = normalizeBlink(blinkCfg);
    const k = String(key || "default");
    let st = stateMap.get(k);
    if (!st || st.count !== count || (tSec - st.lastT) > 10.0) {
      const targetOn = new Uint8Array(count);
      const level = new Float32Array(count);
      const lum = new Float32Array(count);
      targetOn.fill(1);
      level.fill(1);
      lum.fill(1);
      st = { count, targetOn, level, lum, lastT: tSec };
      stateMap.set(k, st);
      return lum;
    }
    const dt = tSec - st.lastT;
    if (dt <= 1e-6) {
      if (dt < -0.5) st.lastT = tSec;
      return st.lum;
    }
    const dtStep = Math.min(dt, 0.25);
    const pOff = bc.off_chance <= 0 ? 0 : (bc.off_chance >= 99.99 ? 1 : 1 - Math.pow(1 - bc.off_chance * 0.01, dtStep));
    const pOn = bc.on_chance <= 0 ? 0 : (bc.on_chance >= 99.99 ? 1 : 1 - Math.pow(1 - bc.on_chance * 0.01, dtStep));
    const stepUp = dtStep / (0.75 / bc.on_speed);
    const stepDn = dtStep / (0.75 / bc.off_speed);
    const { targetOn, level, lum } = st;
    for (let i = 0; i < count; i++) {
      let tgt = targetOn[i];
      let lv = level[i];
      if (tgt === 1 && lv >= 0.999) {
        if (pOff > 0 && (pOff >= 1 || Math.random() < pOff)) {
          tgt = 0;
          targetOn[i] = 0;
        }
      } else if (tgt === 0 && lv <= 0.001) {
        if (pOn > 0 && (pOn >= 1 || Math.random() < pOn)) {
          tgt = 1;
          targetOn[i] = 1;
        }
      }
      if (tgt === 1 && lv < 1) {
        lv = Math.min(1, lv + stepUp);
        level[i] = lv;
      } else if (tgt === 0 && lv > 0) {
        lv = Math.max(0, lv - stepDn);
        level[i] = lv;
      }
      lum[i] = lv * lv * lv * (lv * (lv * 6 - 15) + 10);
    }
    st.lastT = tSec;
    return lum;
  }

  function normalizeColorFx(raw) {
    const r = raw || {};
    const source_kind = r.source_kind === "palette" ? "palette" : "gradient";
    const palette_id = String(r.palette_id || (source_kind === "palette" ? "pal_christmas" : "sunset"));
    const hasInlineStops = Array.isArray(r.stops) && r.stops.length > 0;
    const hasInlineColors = Array.isArray(r.colors) && r.colors.length > 0;
    const stops = hasInlineStops ? normStops(r.stops) : [];
    const colors = hasInlineColors ? normColors(r.colors) : [];
    const rawLayers = Array.isArray(r.layers) ? r.layers.slice(0, 6) : [];
    const layers = rawLayers.map((ly, idx) =>
      window.TetraPattern && typeof window.TetraPattern.normalizeLayer === "function"
        ? window.TetraPattern.normalizeLayer(ly, idx)
        : ly
    );
    return {
      source_kind,
      palette_id,
      stops,
      colors,
      speed: clamp(r.speed != null ? Number(r.speed) : 0.8, 0, 8),
      scale: clamp(r.scale != null ? Number(r.scale) : 1.0, 0.1, 8),
      intensity: clamp(r.intensity != null ? Number(r.intensity) : 0.75, 0.01, 1.0),
      on_speed: clamp(r.on_speed != null ? Number(r.on_speed) : 1.0, 0.1, 20.0),
      off_speed: clamp(r.off_speed != null ? Number(r.off_speed) : 1.0, 0.1, 20.0),
      reverse: !!r.reverse,
      mirror: !!r.mirror,
      blend: ["smooth", "linear", "hard"].includes(r.blend) ? r.blend : "smooth",
      offset: clamp(r.offset != null ? Number(r.offset) : 0, 0, 1),
      color_space: ["rgb", "hsv", "oklab"].includes(r.color_space) ? r.color_space : "rgb",
      blink: normalizeBlink(r.blink),
      layers,
    };
  }

  // ---- Floating Popover Color Picker for compact `<input type="color">` controls ----
  let activePopover = null;
  let activePopoverAnchor = null;

  function closePopover() {
    if (activePopover) {
      activePopover.remove();
      activePopover = null;
      activePopoverAnchor = null;
    }
  }

  document.addEventListener("pointerdown", (ev) => {
    if (!activePopover) return;
    if (activePopover.contains(ev.target)) return;
    if (activePopoverAnchor && activePopoverAnchor.contains(ev.target)) return;
    closePopover();
  });
  document.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape" && activePopover) closePopover();
  });

  function openPopoverPicker(anchorEl, initialRgb, onChange) {
    if (activePopover && activePopoverAnchor === anchorEl) {
      closePopover();
      return;
    }
    closePopover();
    const pop = document.createElement("div");
    pop.className = "tcp-popover";
    document.body.appendChild(pop);
    mountColorPicker(pop, {
      rgb: initialRgb,
      compact: true,
      showHarmonies: true,
      showPalettes: false,
      onChange,
    });
    const rect = anchorEl.getBoundingClientRect();
    const pw = Math.min(360, window.innerWidth - 20);
    pop.style.width = `${pw}px`;
    const ph = pop.offsetHeight || 380;
    let left = rect.left;
    if (left + pw > window.innerWidth - 10) left = window.innerWidth - pw - 10;
    if (left < 10) left = 10;
    let top = rect.bottom + 8;
    if (top + ph > window.innerHeight - 10) top = Math.max(10, rect.top - ph - 8);
    pop.style.left = `${left}px`;
    pop.style.top = `${top}px`;
    activePopover = pop;
    activePopoverAnchor = anchorEl;
  }

  function enhanceColorInput(inputEl) {
    if (!inputEl || inputEl.dataset.tcpEnhanced === "1") return;
    inputEl.dataset.tcpEnhanced = "1";
    inputEl.addEventListener("click", (ev) => {
      ev.preventDefault();
      openPopoverPicker(inputEl, hexToRgb(inputEl.value), (rgb, isFinal) => {
        inputEl.value = rgbToHex(rgb);
        inputEl.dispatchEvent(new Event(isFinal ? "change" : "input", { bubbles: true }));
      });
    });
  }

  window.TetraColor = {
    COLOR_FX_MODES,
    LEGACY_COLOR_FX_MODES,
    COLOR_FX_META,
    isColorFxMode,
    canonicalColorFxMode,
    BUILTIN_PALETTES,
    BUILTIN_DISCRETE_PALETTES,
    DEFAULT_SWATCHES,
    rgbToHex,
    hexToRgb,
    parseHex,
    rgbToHsv,
    hsvToRgb,
    rgbToHsl,
    hslToRgb,
    kelvinToRgb,
    normRgb,
    normStops,
    normColors,
    stopsFromColors,
    colorsFromStops,
    resolveSourceForConfig,
    resolveStopsForConfig,
    sampleStops,
    stopsToCssGradient,
    colorsToCssSwatches,
    randomVividRgb,
    randomHarmonyStops,
    normalizeBlink,
    blinkChanceFromSlider,
    blinkChanceToSlider,
    fmtBlinkChance,
    twinkleSpeedFromSlider,
    twinkleSpeedToSlider,
    fmtTwinkleSpeed,
    stepBlinkState,
    normalizeColorFx,
    computeHarmonies,
    getAllPalettes,
    getAllGradients,
    getAllDiscretePalettes,
    getAllSources,
    getSavedPalettes,
    savePalette,
    updateSavedPalette,
    removeSavedPalette,
    canModifySavedPalette,
    canModifySavedColor,
    isServerSyncedSource,
    inlineLocalSourcesForSend,
    getSavedColors,
    getPaletteName,
    setPersistenceCallbacks,
    canSyncServer: () => !!(persist && persist.canSyncServer && persist.canSyncServer()),
    toast: (msg) => { if (persist && persist.toast) persist.toast(msg); },
    mountColorPicker,
    mountGradientEditor,
    openPopoverPicker,
    closePopover,
    enhanceColorInput,
  };
})();
