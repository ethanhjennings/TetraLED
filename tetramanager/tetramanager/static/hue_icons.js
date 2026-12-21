/* Self-contained SVG icon library, allowlist lookup, picker, and Hue-style card color helpers.
 * Zero external dependencies; all markup comes strictly from the static allowlist below.
 */
(function () {
  "use strict";

  const ICONS = {
    home: {
      label: "Home",
      svg: '<path d="M3 10.5 12 3l9 7.5"/><path d="M5 9.5V20h14V9.5"/><path d="M9.5 20v-6h5v6"/>',
    },
    sofa: {
      label: "Living Room",
      svg: '<path d="M4 11V8a2 2 0 0 1 2-2h12a2 2 0 0 1 2 2v3"/><path d="M2 11h2a2 2 0 0 1 2 2v1h12v-1a2 2 0 0 1 2-2h2v6a1 1 0 0 1-1 1H3a1 1 0 0 1-1-1v-6Z"/><path d="M5 18v2"/><path d="M19 18v2"/>',
    },
    bed: {
      label: "Bedroom",
      svg: '<path d="M2 18v-8a2 2 0 0 1 2-2h16a2 2 0 0 1 2 2v8"/><path d="M2 14h20"/><path d="M6 14v-3h4v3"/><path d="M4 18v2"/><path d="M20 18v2"/>',
    },
    tv: {
      label: "TV / Media",
      svg: '<rect x="2" y="5" width="20" height="13" rx="2"/><path d="M8 21h8"/><path d="M12 18v3"/>',
    },
    utensils: {
      label: "Kitchen / Dining",
      svg: '<path d="M4 3v7a2 2 0 0 0 2 2h1a2 2 0 0 0 2-2V3"/><path d="M6.5 3v18"/><path d="M17 3v18"/><path d="M17 3a3 3 0 0 1 3 3v5a2 2 0 0 1-2 2h-1"/>',
    },
    desk: {
      label: "Desk / Office",
      svg: '<path d="M3 9h18"/><path d="M5 9v10"/><path d="M19 9v10"/><rect x="13" y="9" width="6" height="5"/><path d="M15.5 11.5h1"/>',
    },
    bath: {
      label: "Bathroom",
      svg: '<path d="M4 12h16v3a4 4 0 0 1-4 4H8a4 4 0 0 1-4-4v-3Z"/><path d="M6 12V6a2 2 0 0 1 3.4-1.4L11 6"/><path d="M7 19l-1 2"/><path d="M17 19l1 2"/>',
    },
    door: {
      label: "Hall / Entry",
      svg: '<path d="M5 20V5a2 2 0 0 1 2-2h10a2 2 0 0 1 2 2v15"/><path d="M3 20h18"/><circle cx="15" cy="12" r="1"/>',
    },
    stairs: {
      label: "Stairs",
      svg: '<path d="M4 20h4v-4h4v-4h4V8h4"/>',
    },
    garage: {
      label: "Garage",
      svg: '<path d="M3 10 12 4l9 6v10H3V10Z"/><path d="M7 20v-7h10v7"/><path d="M7 16h10"/>',
    },
    trees: {
      label: "Outdoor",
      svg: '<path d="M8 19v2"/><path d="M8 4 3 13h3l-2 6h8l-2-6h3L8 4Z"/><path d="M17 19v2"/><path d="M17 9l-3 5h2l-1.5 5h5L18 14h2l-3-5Z"/>',
    },
    layers: {
      label: "Group",
      svg: '<path d="m12 3 9 4.5-9 4.5-9-4.5L12 3Z"/><path d="m3 12 9 4.5 9-4.5"/><path d="m3 16.5 9 4.5 9-4.5"/>',
    },
    bulb: {
      label: "Bulb",
      svg: '<path d="M9 18h6"/><path d="M10 21h4"/><path d="M12 3a6 6 0 0 0-3.8 10.6c.7.6 1.2 1.4 1.3 2.4h5c.1-1 .6-1.8 1.3-2.4A6 6 0 0 0 12 3Z"/>',
    },
    strip: {
      label: "LED Strip",
      svg: '<path d="M3 15c2.5-6 5.5-6 8 0s5.5 6 8 0l2-5"/><circle cx="6.5" cy="10.5" r="0.9" fill="currentColor" stroke="none"/><circle cx="12" cy="17.2" r="0.9" fill="currentColor" stroke="none"/><circle cx="17.5" cy="17.2" r="0.9" fill="currentColor" stroke="none"/>',
    },
    ceiling: {
      label: "Ceiling Light",
      svg: '<path d="M12 3v3"/><path d="M4 13a8 8 0 0 1 16 0H4Z"/><path d="M9 13a3 3 0 0 0 6 0"/>',
    },
    fan: {
      label: "Ceiling Fan",
      svg: '<circle cx="12" cy="12" r="2"/><path d="M12 10c0-3.5 2.5-6 5-5s2 4-3 5"/><path d="M12 14c0 3.5-2.5 6-5 5s-2-4 3-5"/><path d="M10 12c-3.5 0-6-2.5-5-5s4-2 5 3"/><path d="M14 12c3.5 0 6 2.5 5 5s-4 2-5-3"/>',
    },
    lamp: {
      label: "Table Lamp",
      svg: '<path d="M7 4h10l3 8H4l3-8Z"/><path d="M12 12v8"/><path d="M8 20h8"/>',
    },
    square_lamp: {
      label: "Square Lamp",
      svg: '<rect x="5" y="4" width="14" height="12" rx="1.5"/><path d="M12 16v4"/><path d="M8 20h8"/>',
    },
    tesseract: {
      label: "Tesseract / Cube",
      svg: '<rect x="3.5" y="3.5" width="17" height="17" rx="1.5"/><rect x="8" y="8" width="8" height="8" rx="0.8"/><path d="M3.5 3.5 8 8"/><path d="M20.5 3.5 16 8"/><path d="M3.5 20.5 8 16"/><path d="M20.5 20.5 16 16"/>',
    },
    lantern: {
      label: "Lantern",
      svg: '<path d="M9 6a3 3 0 0 1 6 0"/><path d="M6 7h12"/><rect x="7" y="7" width="10" height="11" rx="2"/><path d="M6 18h12"/><path d="M8 21h8"/><path d="M12 10.5c1 1.2 1 2.8 0 3.5-1-.7-1-2.3 0-3.5Z"/>',
    },
    globe: {
      label: "Globe / Orb",
      svg: '<circle cx="12" cy="11" r="6.5"/><path d="M8.5 17.5h7"/><path d="M9.5 20.5h5"/>',
    },
    bar_light: {
      label: "Light Bar",
      svg: '<rect x="2.5" y="9" width="19" height="6" rx="3"/><path d="M6 12h12"/>',
    },
    candle: {
      label: "Candle",
      svg: '<path d="M12 3c1.5 2 1.5 4 0 5-1.5-1-1.5-3 0-5Z"/><rect x="8.5" y="10" width="7" height="10" rx="1"/><path d="M6.5 20h11"/>',
    },
    floor_lamp: {
      label: "Floor Lamp",
      svg: '<path d="M8 3h8l2 5H6l2-5Z"/><path d="M12 8v13"/><path d="M9 21h6"/>',
    },
    pendant: {
      label: "Pendant",
      svg: '<path d="M12 2v6"/><path d="M6 15a6 6 0 0 1 12 0H6Z"/><path d="M10 15a2 2 0 0 0 4 0"/>',
    },
    sconce: {
      label: "Wall Sconce",
      svg: '<path d="M5 10v6"/><path d="M5 13h4"/><path d="M9 9h9l1.5 6h-12L9 9Z"/><path d="M12 6l-.5-1.5"/><path d="M15.5 6l.5-1.5"/>',
    },
    spotlight: {
      label: "Spotlight / Column",
      svg: '<rect x="8" y="3" width="8" height="10" rx="2"/><path d="M10 13 6 21"/><path d="M14 13l4 8"/><path d="M12 13v8"/>',
    },
    lava: {
      label: "Lava Lamp",
      svg: '<path d="M10 3h4l3 10-2 5H9l-2-5 3-10Z"/><path d="M9 18l-1 3h8l-1-3"/><circle cx="12" cy="11" r="1.4"/>',
    },
    tree: {
      label: "Christmas Tree",
      svg: '<path d="M12 3 6.5 11H10l-4.5 7H18.5L14 11h3.5L12 3Z"/><path d="M12 18v3"/><path d="M9.5 21h5"/>',
    },
    string_lights: {
      label: "Christmas String Lights",
      svg: '<path d="M2 7c3.5 5 6.5 5 10 0 3.5 5 6.5 5 10 0"/><path d="M7 9.8v1.7"/><path d="M7 11.5c1.5 1.3 1.5 3.3 0 4.5-1.5-1.2-1.5-3.2 0-4.5Z"/><path d="M12 7v2"/><path d="M12 9c1.5 1.3 1.5 3.3 0 4.5-1.5-1.2-1.5-3.2 0-4.5Z"/><path d="M17 9.8v1.7"/><path d="M17 11.5c1.5 1.3 1.5 3.3 0 4.5-1.5-1.2-1.5-3.2 0-4.5Z"/>',
    },
    wreath: {
      label: "Wreath",
      svg: '<circle cx="12" cy="12" r="7.5"/><circle cx="12" cy="12" r="3.5"/><path d="M9.5 18.5 12 16l2.5 2.5"/><path d="M12 16v5"/>',
    },
    sparkles: {
      label: "Accent / Decor",
      svg: '<path d="m12 3 1.7 4.8L18.5 9.5l-4.8 1.7L12 16l-1.7-4.8L5.5 9.5l4.8-1.7L12 3Z"/><path d="m19 15 .8 2.2L22 18l-2.2.8L19 21l-.8-2.2L16 18l2.2-.8L19 15Z"/>',
    },
    plug: {
      label: "Smart Plug",
      svg: '<path d="M9 3v5"/><path d="M15 3v5"/><path d="M6 8h12v4a6 6 0 0 1-12 0V8Z"/><path d="M12 18v3"/>',
    },
    switch: {
      label: "Switch",
      svg: '<rect x="5" y="3" width="14" height="18" rx="2.5"/><rect x="9.5" y="7.5" width="5" height="9" rx="1"/><path d="M9.5 12h5"/>',
    },
    sun: {
      label: "Sun / Warm",
      svg: '<circle cx="12" cy="12" r="4"/><path d="M12 2v2"/><path d="M12 20v2"/><path d="m4.9 4.9 1.4 1.4"/><path d="m17.7 17.7 1.4 1.4"/><path d="M2 12h2"/><path d="M20 12h2"/><path d="m4.9 19.1 1.4-1.4"/><path d="m17.7 6.3 1.4-1.4"/>',
    },
    star: {
      label: "Star / Sign",
      svg: '<path d="m12 3 2.8 5.7 6.2.9-4.5 4.4 1.1 6.2L12 17.2 6.4 20.2l1.1-6.2L3 9.6l6.2-.9L12 3Z"/>',
    },
    music: {
      label: "Music / Show",
      svg: '<path d="M9 18V6l11-2v12"/><circle cx="6.5" cy="18" r="2.5"/><circle cx="17.5" cy="16" r="2.5"/>',
    },
  };

  const ICON_IDS = Object.keys(ICONS);
  const STATIC_MODES = new Set(["off", "solid", "warm_white_shimmer"]);

  const KEYWORD_RULES = [
    [/tesseract/, "tesseract"],
    [/square\s*lamp|cube|periodic/, "square_lamp"],
    [/lantern/, "lantern"],
    [/candle/, "candle"],
    [/globe|orb/, "globe"],
    [/light\s*bar|bar\s*light/, "bar_light"],
    [/string|fairy|garland|christmas\s*light|xmas\s*light|icicle/, "string_lights"],
    [/wreath/, "wreath"],
    [/lava/, "lava"],
    [/floor\s*lamp|torchiere/, "floor_lamp"],
    [/\bfan\b/, "fan"],
    [/pendant|chandelier/, "pendant"],
    [/sconce/, "sconce"],
    [/tree|christmas|xmas/, "tree"],
    [/sign|star|neon/, "star"],
    [/switch/, "switch"],
    [/plug|outlet|kasa/, "plug"],
    [/living|lounge|family|couch|sofa/, "sofa"],
    [/bed|dresser|nightstand|master/, "bed"],
    [/kitchen|dining|bar|counter|pantry/, "utensils"],
    [/desk|office|study|work/, "desk"],
    [/\btv\b|media|theater|cinema|screen/, "tv"],
    [/bath|shower|vanity/, "bath"],
    [/stair/, "stairs"],
    [/garage/, "garage"],
    [/porch|patio|yard|deck|outdoor|garden/, "trees"],
    [/mud|door|hall|entry|foyer/, "door"],
    [/ceiling/, "ceiling"],
    [/column|spot|pillar/, "spotlight"],
    [/mason|prop|decor/, "sparkles"],
    [/lamp/, "lamp"],
    [/edison|bulb|\bhue\b/, "bulb"],
    [/wall|strip|shelf|trim|cove|under/, "strip"],
    [/music|show|party|stage/, "music"],
    [/home|house|all/, "home"],
  ];

  function resolveDefaultIcon(spec) {
    const s = spec || {};
    const name = String(s.name || "").toLowerCase();
    const kind = String(s.kind || "").toLowerCase();
    const autoType = String(s.autoType || "").toLowerCase();
    if (name) {
      for (const [re, id] of KEYWORD_RULES) {
        if (re.test(name)) return id;
      }
    }
    if (autoType === "hue" || kind === "hue") return "bulb";
    if (autoType === "kasa" || kind === "kasa") {
      return s.supportsDimming === false ? "switch" : "plug";
    }
    if (autoType === "strip" || autoType === "led" || kind === "strip" || kind === "zone") {
      return "strip";
    }
    return kind === "group" ? "layers" : "bulb";
  }

  function renderIconSvg(iconId, fallbackSpec, cls) {
    const key = typeof iconId === "string" && Object.prototype.hasOwnProperty.call(ICONS, iconId)
      ? iconId
      : resolveDefaultIcon(fallbackSpec);
    const entry = ICONS[key] || ICONS.layers;
    const classAttr = cls ? ` class="${cls}"` : "";
    return `<svg${classAttr} viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${entry.svg}</svg>`;
  }

  function chevronSvg() {
    return '<svg class="hue-chevron" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M6 9l6 6 6-6"/></svg>';
  }

  function pencilSvg() {
    return '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 20h9"/><path d="M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4Z"/></svg>';
  }

  function renderIconPicker(container, selectedId, onSelect, fallbackSpec) {
    if (!container) return;
    const current = typeof selectedId === "string" && Object.prototype.hasOwnProperty.call(ICONS, selectedId)
      ? selectedId
      : "";
    const autoId = resolveDefaultIcon(fallbackSpec);
    const autoLabel = (ICONS[autoId] && ICONS[autoId].label) || "Auto";
    const parts = [
      `<button type="button" class="icon-picker-btn icon-picker-auto ${current === "" ? "is-selected" : ""}" data-icon-id="" title="Auto (${autoLabel})">Auto</button>`,
    ];
    for (const id of ICON_IDS) {
      const meta = ICONS[id];
      const safeLabel = meta.label.replace(/"/g, "&quot;");
      parts.push(
        `<button type="button" class="icon-picker-btn ${current === id ? "is-selected" : ""}" data-icon-id="${id}" title="${safeLabel}" aria-label="${safeLabel}">${renderIconSvg(id)}</button>`
      );
    }
    container.innerHTML = parts.join("");
    container.onclick = (ev) => {
      const btn = ev.target && ev.target.closest ? ev.target.closest(".icon-picker-btn") : null;
      if (!btn || !container.contains(btn)) return;
      const chosen = btn.dataset.iconId || "";
      if (chosen !== "" && !Object.prototype.hasOwnProperty.call(ICONS, chosen)) return;
      container.querySelectorAll(".icon-picker-btn.is-selected").forEach((el) => el.classList.remove("is-selected"));
      btn.classList.add("is-selected");
      if (typeof onSelect === "function") onSelect(chosen);
    };
  }

  function clamp(v, lo, hi) {
    const n = Number(v);
    if (!Number.isFinite(n)) return lo;
    return n < lo ? lo : n > hi ? hi : n;
  }

  function hexToRgb(hex) {
    if (Array.isArray(hex) && hex.length >= 3) {
      return [clamp(Math.round(hex[0]), 0, 255), clamp(Math.round(hex[1]), 0, 255), clamp(Math.round(hex[2]), 0, 255)];
    }
    if (typeof hex !== "string") return null;
    const h = hex.trim().replace(/^#/, "");
    if (h.length === 3 && /^[0-9a-fA-F]{3}$/.test(h)) {
      return [parseInt(h[0] + h[0], 16), parseInt(h[1] + h[1], 16), parseInt(h[2] + h[2], 16)];
    }
    if (h.length === 6 && /^[0-9a-fA-F]{6}$/.test(h)) {
      return [parseInt(h.slice(0, 2), 16), parseInt(h.slice(2, 4), 16), parseInt(h.slice(4, 6), 16)];
    }
    return null;
  }

  function normRgb(c, fallback) {
    if (Array.isArray(c) && c.length >= 3) {
      return [clamp(Math.round(c[0]), 0, 255), clamp(Math.round(c[1]), 0, 255), clamp(Math.round(c[2]), 0, 255)];
    }
    const parsed = hexToRgb(c);
    return parsed || fallback || [255, 210, 145];
  }

  function fallbackKelvinToRgb(kelvin) {
    if (typeof window !== "undefined" && window.TetraColor && typeof window.TetraColor.kelvinToRgb === "function") {
      return window.TetraColor.kelvinToRgb(kelvin);
    }
    const k = clamp(kelvin || 2950, 1500, 10000) / 100;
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

  const RAINBOW_STOPS = [
    [255, 58, 92],
    [255, 176, 32],
    [61, 220, 132],
    [56, 228, 255],
    [155, 107, 255],
  ];

  function effectToCardStops(eff, customEffectsCache) {
    if (eff && Array.isArray(eff.layers) && eff.layers.length > 0) {
      const enabled = eff.layers.filter((l) => l && l.enabled !== false && (l.opacity == null || Number(l.opacity) > 0.01));
      if (!enabled.length) return { stops: [], isAnimated: false };
      if (enabled.length === 1 && eff.layers.length === 1) {
        return effectToCardStops({ ...enabled[0], layers: [] }, customEffectsCache);
      }
      const picked = [];
      let isAnim = false;
      for (const ly of enabled) {
        const res = effectToCardStops({ ...ly, layers: [] }, customEffectsCache);
        if (res.isAnimated) isAnim = true;
        if (res.stops && res.stops.length) {
          picked.push(res.stops[0]);
          if (enabled.length <= 2 && res.stops.length > 1) {
            picked.push(res.stops[res.stops.length - 1]);
          }
        }
        if (picked.length >= 4) break;
      }
      return { stops: picked.slice(0, 4), isAnimated: isAnim };
    }
    if (!eff || !eff.mode || eff.mode === "off") {
      return { stops: [], isAnimated: false };
    }
    switch (eff.mode) {
      case "solid":
        return {
          stops: [normRgb(eff.solid_color, [255, 190, 100])],
          isAnimated: !!(eff.solid_blink && eff.solid_blink.enabled),
        };
      case "warm_white_shimmer": {
        const ww = eff.warm_white || {};
        let kelvin = ww.kelvin;
        if (kelvin == null && typeof ww.warmth === "number") {
          kelvin = 6500 - clamp(ww.warmth, 0, 1) * 4300;
        }
        return { stops: [fallbackKelvinToRgb(kelvin || 2950)], isAnimated: false };
      }
      case "pattern": {
        const cfx = eff.color_fx || {};
        let stops = null;
        if (typeof window !== "undefined" && window.TetraPattern && typeof window.TetraPattern.getPatternCardStops === "function") {
          const ps = window.TetraPattern.getPatternCardStops(cfx);
          if (Array.isArray(ps) && ps.length) stops = ps.map((c) => normRgb(c));
        }
        if (!stops && typeof window !== "undefined" && window.TetraColor && typeof window.TetraColor.resolveStopsForConfig === "function") {
          const resolved = window.TetraColor.resolveStopsForConfig(cfx);
          if (Array.isArray(resolved) && resolved.length) stops = resolved.slice(0, 4).map((s) => normRgb(s.color));
        }
        if (!stops) stops = [[255, 90, 54], [255, 196, 86]];
        const layers = Array.isArray(cfx.layers) && cfx.layers.length ? cfx.layers : null;
        const isAnimated = layers
          ? layers.some((l) => l && l.enabled !== false && (
              l.anim === "blink" ||
              !!(l.blink && l.blink.enabled) ||
              (l.anim && l.anim !== "static" && Number(l.speed ?? 0.6) > 0.01)
            ))
          : (!!(cfx.blink && cfx.blink.enabled) || Number(cfx.speed ?? 0.8) > 0.01);
        return { stops, isAnimated };
      }
      case "gradient":
      case "palette":
      case "breathe":
      case "twinkle":
      case "meteor":
      case "fire":
      case "marquee": {
        let stops = [[255, 90, 54], [255, 196, 86]];
        if (typeof window !== "undefined" && window.TetraColor && typeof window.TetraColor.resolveStopsForConfig === "function") {
          const resolved = window.TetraColor.resolveStopsForConfig(eff.color_fx);
          if (Array.isArray(resolved) && resolved.length) {
            if (resolved.length <= 4) {
              stops = resolved.map((s) => normRgb(s.color));
            } else if (typeof window.TetraColor.sampleStops === "function") {
              stops = [0, 0.33, 0.67, 1].map((u) => normRgb(window.TetraColor.sampleStops(resolved, u)));
            } else {
              stops = resolved.slice(0, 4).map((s) => normRgb(s.color));
            }
          }
        }
        const spd = eff.color_fx && eff.color_fx.speed != null ? Number(eff.color_fx.speed) : 0.8;
        const hasBlink = !!(eff.color_fx && eff.color_fx.blink && eff.color_fx.blink.enabled);
        const isAnimated = hasBlink || (eff.mode === "gradient" ? spd > 0.01 : spd > 0);
        return { stops, isAnimated };
      }
      case "rainbow":
        return { stops: RAINBOW_STOPS, isAnimated: true };
      case "shimmer": {
        const pal = (eff.shimmer && eff.shimmer.palette) || "warm_gold";
        if (pal === "prism_rainbow") return { stops: RAINBOW_STOPS, isAnimated: true };
        if (pal === "cool_ice") return { stops: [[56, 196, 255], [160, 232, 255], [88, 140, 255]], isAnimated: true };
        if (pal === "aurora") return { stops: [[0, 240, 130], [56, 210, 255], [138, 86, 255]], isAnimated: true };
        if (pal === "sunset_fire") return { stops: [[255, 68, 42], [255, 152, 48], [255, 214, 102]], isAnimated: true };
        if (pal === "custom") {
          const base = normRgb(eff.shimmer && eff.shimmer.base_color, [245, 185, 91]);
          return { stops: [base], isAnimated: true };
        }
        return { stops: [[245, 180, 76], [255, 224, 148]], isAnimated: true };
      }
      case "custom_effect": {
        const cache = Array.isArray(customEffectsCache) ? customEffectsCache : [];
        const hit = cache.find((e) => e && e.id === eff.custom_effect_id);
        const col = hexToRgb(hit && hit.accent_color) || [56, 228, 255];
        return { stops: [col], isAnimated: true };
      }
      case "fast_chase":
      case "sync_strobe":
      case "chase_strobe":
        return { stops: [[56, 228, 255], [255, 196, 112]], isAnimated: true };
      default:
        return { stops: [[245, 185, 91]], isAnimated: !STATIC_MODES.has(eff.mode) };
    }
  }

  function liftForAccent(rgb) {
    const [r, g, b] = rgb;
    const peak = Math.max(r, g, b);
    if (peak < 10) return [186, 198, 218];
    const scale = peak < 190 ? 190 / peak : 1;
    return [
      clamp(Math.round(r * scale + (255 - r * scale) * 0.14), 0, 255),
      clamp(Math.round(g * scale + (255 - g * scale) * 0.14), 0, 255),
      clamp(Math.round(b * scale + (255 - b * scale) * 0.14), 0, 255),
    ];
  }

  function stopsToCardVars(rawStops, briFrac) {
    const list = Array.isArray(rawStops)
      ? rawStops.map((s) => hexToRgb(s)).filter(Boolean)
      : [];
    if (!list.length) return null;
    const bf = clamp(briFrac == null ? 1 : briFrac, 0, 1);
    // Slightly lower alpha replaces a separate composited scrim pseudo-element for smooth mobile rendering.
    const alpha = +(0.17 + 0.27 * bf).toFixed(2);
    const borderAlpha = +(0.26 + 0.34 * bf).toFixed(2);
    let glow;
    if (list.length === 1) {
      const [r, g, b] = list[0];
      const alphaTail = +(alpha * 0.52).toFixed(2);
      glow = `linear-gradient(110deg,rgba(${r},${g},${b},${alpha}) 0%,rgba(${r},${g},${b},${alphaTail}) 100%)`;
    } else {
      const n = list.length;
      const parts = list.map((c, i) => {
        const pos = Math.round((i / (n - 1)) * 100);
        return `rgba(${c[0]},${c[1]},${c[2]},${alpha}) ${pos}%`;
      });
      glow = `linear-gradient(105deg,${parts.join(",")})`;
    }
    const accent = liftForAccent(list[0]);
    const accentRgb = `${accent[0]},${accent[1]},${accent[2]}`;
    return {
      glow,
      border: `rgba(${accentRgb},${borderAlpha})`,
      accent: `rgb(${accentRgb})`,
      accentRgb,
    };
  }

  function hashString32(str) {
    let h = 0x811c9dc5;
    const s = String(str ?? "");
    for (let i = 0; i < s.length; i++) {
      h ^= s.charCodeAt(i);
      h = Math.imul(h, 0x01000193);
    }
    return h >>> 0;
  }

  function rgbDist(a, b) {
    const dr = a[0] - b[0];
    const dg = a[1] - b[1];
    const db = a[2] - b[2];
    return Math.sqrt(dr * dr + dg * dg + db * db);
  }

  /**
   * Build a seamless, GPU-composited horizontal drift gradient from deterministic
   * timestamped FSEQ snapshots of the leaf lights recursively inside `spaceKey`.
   */
  function buildShowCardAnim(leafIds, palette, spaceKey, briFrac) {
    if (!palette || !palette.leaves || !Array.isArray(palette.timestamps_ms) || !palette.timestamps_ms.length) {
      return null;
    }
    const ids = Array.from(new Set((Array.isArray(leafIds) ? leafIds : []).filter(Boolean))).sort();
    if (!ids.length) return null;
    const leaves = palette.leaves;
    const totalTs = palette.timestamps_ms.length;
    const showId = String(palette.show_id || "");

    const snapshots = [];
    for (let k = 0; k < totalTs; k++) {
      const colors = [];
      for (const lid of ids) {
        const series = leaves[lid];
        if (!Array.isArray(series)) continue;
        const rgb = hexToRgb(series[k]);
        if (rgb && Math.max(rgb[0], rgb[1], rgb[2]) >= 20) {
          colors.push(rgb);
        }
      }
      if (colors.length) snapshots.push({ k, colors });
    }
    if (!snapshots.length) return null;

    // Select up to 6 snapshots evenly across all lit timestamps in the show
    const maxSnaps = 6;
    const chosen = [];
    if (snapshots.length <= maxSnaps) {
      for (const sn of snapshots) chosen.push(sn);
    } else {
      for (let i = 0; i < maxSnaps; i++) {
        chosen.push(snapshots[Math.floor((i * (snapshots.length - 1)) / (maxSnaps - 1))]);
      }
    }

    // From each snapshot, pick up to 2 real distinct colors deterministically
    const picked = [];
    for (const sn of chosen) {
      const cols = sn.colors;
      const startIdx = hashString32(`${showId}|${spaceKey}|${sn.k}`) % cols.length;
      const primary = cols[startIdx];
      picked.push(primary);
      if (cols.length > 1) {
        let best = null;
        let bestD = 55;
        for (let i = 0; i < cols.length; i++) {
          if (i === startIdx) continue;
          const d = rgbDist(primary, cols[i]);
          if (d > bestD) {
            bestD = d;
            best = cols[i];
          }
        }
        if (best) picked.push(best);
      }
    }

    // Deduplicate near-identical consecutive stops
    const dedup = [];
    for (const c of picked) {
      if (!dedup.length || rgbDist(dedup[dedup.length - 1], c) >= 30) {
        dedup.push(c);
      }
    }
    if (dedup.length > 1 && rgbDist(dedup[dedup.length - 1], dedup[0]) < 30) {
      dedup.pop();
    }
    if (!dedup.length) return null;

    // Cap at 8 stops (evenly sampled)
    let stops = dedup;
    if (stops.length > 8) {
      const sub = [];
      for (let i = 0; i < 8; i++) {
        sub.push(stops[Math.floor((i * stops.length) / 8)]);
      }
      stops = sub;
    }

    const bf = Math.max(0.45, clamp(briFrac == null ? 1 : briFrac, 0, 1));
    if (stops.length === 1) {
      return { isAnimated: false, vars: stopsToCardVars(stops, bf), anim: null };
    }

    // Ensure even stop count (2, 4, 6, 8) so a 300%-wide gradient wrapping -66.6667% aligns cleanly at 100%
    if (stops.length % 2 === 1) {
      const a = stops[stops.length - 1];
      const b = stops[0];
      stops = [...stops, [Math.round((a[0] + b[0]) / 2), Math.round((a[1] + b[1]) / 2), Math.round((a[2] + b[2]) / 2)]];
    }

    const alpha = +(0.20 + 0.28 * bf).toFixed(2);
    const borderAlpha = +(0.34 + 0.30 * bf).toFixed(2);
    const borderAlphaB = +(0.40 + 0.30 * bf).toFixed(2);
    const n = stops.length;
    const total = n + n / 2;
    const step = 100 / total;
    const parts = [];
    for (let i = 0; i <= total; i++) {
      const c = stops[i % n];
      const pos = (i * step).toFixed(3).replace(/\.?0+$/, "");
      parts.push(`rgba(${c[0]},${c[1]},${c[2]},${alpha}) ${pos}%`);
    }
    const gradient = `linear-gradient(90deg,${parts.join(",")})`;

    const h = hashString32(`${showId}|${spaceKey}`);
    const durationSec = +(14 + (h % 9)).toFixed(1); // 14s..22s smooth ambient drift
    const delaySec = -(((h >>> 8) % 1000) / 1000 * durationSec).toFixed(2);

    const aRgb = liftForAccent(stops[0]);
    let bBase = stops[1];
    let bDist = -1;
    for (let i = 1; i < stops.length; i++) {
      const d = rgbDist(stops[0], stops[i]);
      if (d > bDist) {
        bDist = d;
        bBase = stops[i];
      }
    }
    const bRgb = liftForAccent(bBase);
    const accentRgb = `${aRgb[0]},${aRgb[1]},${aRgb[2]}`;
    const borderA = `rgba(${accentRgb},${borderAlpha})`;
    const borderB = `rgba(${bRgb[0]},${bRgb[1]},${bRgb[2]},${borderAlphaB})`;

    return {
      isAnimated: true,
      vars: {
        glow: "",
        border: borderA,
        accent: `rgb(${accentRgb})`,
        accentRgb,
      },
      anim: {
        gradient,
        durationSec,
        delaySec,
        borderA,
        borderB,
      },
    };
  }

  window.TetraIcons = {
    ICONS,
    ICON_IDS,
    STATIC_MODES,
    resolveDefaultIcon,
    renderIconSvg,
    chevronSvg,
    pencilSvg,
    renderIconPicker,
    hexToRgb,
    hashString32,
    effectToCardStops,
    stopsToCardVars,
    buildShowCardAnim,
  };
})();
