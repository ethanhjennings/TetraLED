/* ==========================================================================
   TetraLED Interactive 3D Room & LED Visualizer (viewport3d.js)
   High-FPS (60-120fps rAF) perspective 3D orbit/pan/zoom renderer with
   additive LED glow bloom, Hue halos, camera frustums, & click-to-identify
   ========================================================================== */
(function () {
  const STRIP_PALETTE = [
    "#38e4ff", "#f5b95b", "#2ee6a6", "#ff5cc8", "#b983ff", "#ff7b54", "#64b5ff", "#ffe270",
  ];

  class RoomViewport3D {
    constructor(canvas, opts = {}) {
      this.canvas = canvas;
      this.ctx = canvas.getContext("2d");
      this.opts = opts;
      this.onLedClick = opts.onLedClick || null;
      this.colorMode = opts.colorMode || "live"; // "live" | "strip" | "confidence"

      // Camera spherical orbit coordinates (smooth damped interpolation)
      this.yaw = 0.45;
      this.pitch = 0.28;
      this.dist = 3.1;
      this.targetYaw = 0.45;
      this.targetPitch = 0.28;
      this.targetDist = 3.1;
      this.panX = 0.0;
      this.panY = 0.0;
      this.autoOrbit = false;

      // Geometry & live RGB buffers
      this.totalLeds = 0;
      this.xyz = new Float32Array(0);
      this.rgb = new Uint8Array(0);
      this.ledMeta = [];
      this.ledStripColor = [];
      this.ledConfidence = new Float32Array(0);
      this.ledInterpolated = new Uint8Array(0);
      this.ledIsHue = new Uint8Array(0);
      this.cameras = [];
      this.selectedLed = -1;
      this.hoveredLed = -1;
      this.lastProjected = []; // { i, sx, sy, sz, size }

      this._dragging = false;
      this._dragMoved = false;
      this._rightDrag = false;
      this._lastX = 0;
      this._lastY = 0;
      this._rafId = 0;
      this._running = false;
      this._lastFrameTs = performance.now();

      this._bindEvents();
    }

    setLayout(layout, spatialMap = null) {
      if (!layout) return;
      const n = layout.total_leds || 0;
      this.totalLeds = n;
      const arr = layout.xyz || [];
      this.xyz = new Float32Array(n * 3);
      for (let i = 0; i < Math.min(arr.length, n * 3); i++) {
        this.xyz[i] = arr[i];
      }
      if (this.rgb.length !== n * 3) {
        this.rgb = new Uint8Array(n * 3);
      }
      this.ledMeta = layout.led_meta || [];
      this.ledStripColor = new Array(n).fill("#38e4ff");
      this.ledIsHue = new Uint8Array(n);
      this.ledConfidence = new Float32Array(n).fill(1.0);
      this.ledInterpolated = new Uint8Array(n);

      let ci = 0;
      for (const m of this.ledMeta) {
        if (m.kind === "zone") continue;
        const col = STRIP_PALETTE[ci % STRIP_PALETTE.length];
        ci++;
        const st = m.start || 0;
        const cnt = m.count || 0;
        const isHue = (m.is_point_light || m.kind === "hue") ? 1 : 0;
        const sPts = spatialMap && spatialMap.points ? spatialMap.points[m.id] : null;
        for (let k = 0; k < cnt && st + k < n; k++) {
          this.ledStripColor[st + k] = col;
          this.ledIsHue[st + k] = isHue;
          if (sPts && sPts[k]) {
            this.ledConfidence[st + k] = sPts[k].confidence ?? 0.5;
            this.ledInterpolated[st + k] = sPts[k].interpolated ? 1 : 0;
          }
        }
      }
      this.cameras = (spatialMap && spatialMap.cameras) || [];
    }

    setLiveRgb(rgbUint8) {
      if (!rgbUint8) return;
      if (this.rgb.length !== rgbUint8.length) {
        this.rgb = new Uint8Array(rgbUint8.length);
      }
      this.rgb.set(rgbUint8);
    }

    setColorMode(mode) {
      this.colorMode = mode;
    }

    setViewPreset(preset) {
      this.panX = 0;
      this.panY = 0;
      this.autoOrbit = false;
      if (preset === "front") {
        this.targetYaw = 0.0;
        this.targetPitch = 0.06;
        this.targetDist = 2.9;
      } else if (preset === "top") {
        this.targetYaw = 0.0;
        this.targetPitch = 1.48;
        this.targetDist = 3.2;
      } else if (preset === "side") {
        this.targetYaw = Math.PI * 0.5;
        this.targetPitch = 0.1;
        this.targetDist = 3.0;
      } else if (preset === "orbit") {
        this.autoOrbit = true;
      } else {
        this.targetYaw = 0.52;
        this.targetPitch = 0.30;
        this.targetDist = 3.1;
      }
    }

    start() {
      if (this._running) return;
      this._running = true;
      this._lastFrameTs = performance.now();
      const tick = (now) => {
        if (!this._running) return;
        const dt = Math.min(0.05, Math.max(0.001, (now - this._lastFrameTs) / 1000.0));
        this._lastFrameTs = now;
        this._render(dt);
        this._rafId = requestAnimationFrame(tick);
      };
      this._rafId = requestAnimationFrame(tick);
    }

    stop() {
      this._running = false;
      if (this._rafId) cancelAnimationFrame(this._rafId);
      this._rafId = 0;
    }

    _bindEvents() {
      const c = this.canvas;
      c.addEventListener("contextmenu", (e) => e.preventDefault());
      c.addEventListener("pointerdown", (e) => {
        this._dragging = true;
        this._dragMoved = false;
        this._rightDrag = e.button === 2 || e.shiftKey;
        this._lastX = e.clientX;
        this._lastY = e.clientY;
        this.autoOrbit = false;
        c.setPointerCapture?.(e.pointerId);
      });
      c.addEventListener("pointermove", (e) => {
        const rect = c.getBoundingClientRect();
        const mx = e.clientX - rect.left;
        const my = e.clientY - rect.top;
        if (this._dragging) {
          const dx = e.clientX - this._lastX;
          const dy = e.clientY - this._lastY;
          if (Math.abs(dx) + Math.abs(dy) > 3) this._dragMoved = true;
          this._lastX = e.clientX;
          this._lastY = e.clientY;
          if (this._rightDrag) {
            this.panX += dx * 0.003 * this.dist;
            this.panY -= dy * 0.003 * this.dist;
          } else {
            this.targetYaw -= dx * 0.008;
            this.targetPitch = Math.max(-1.52, Math.min(1.52, this.targetPitch + dy * 0.008));
          }
        } else {
          this.hoveredLed = this._pickLed(mx, my);
          c.style.cursor = this.hoveredLed >= 0 && this.onLedClick ? "pointer" : "grab";
        }
      });
      c.addEventListener("pointerup", (e) => {
        if (this._dragging && !this._dragMoved && this.onLedClick) {
          const rect = c.getBoundingClientRect();
          const hit = this._pickLed(e.clientX - rect.left, e.clientY - rect.top);
          if (hit >= 0) {
            this.selectedLed = hit;
            this.onLedClick(hit, this._describeLed(hit));
          }
        }
        this._dragging = false;
      });
      c.addEventListener(
        "wheel",
        (e) => {
          e.preventDefault();
          this.targetDist = Math.max(1.2, Math.min(8.0, this.targetDist * (1 + Math.sign(e.deltaY) * 0.1)));
        },
        { passive: false }
      );
    }

    _pickLed(mx, my) {
      let best = -1;
      let bestD2 = 169; // 13px pick radius
      for (let k = this.lastProjected.length - 1; k >= 0; k--) {
        const p = this.lastProjected[k];
        const dx = p.sx - mx;
        const dy = p.sy - my;
        const d2 = dx * dx + dy * dy;
        if (d2 < bestD2) {
          bestD2 = d2;
          best = p.i;
        }
      }
      return best;
    }

    _describeLed(idx) {
      for (const m of this.ledMeta) {
        if (m.kind === "zone") continue;
        if (idx >= m.start && idx < m.start + m.count) {
          return {
            idx,
            name: m.name,
            localIdx: idx - m.start,
            kind: m.kind,
            confidence: this.ledConfidence[idx] ?? 1.0,
            interpolated: !!this.ledInterpolated[idx],
          };
        }
      }
      return { idx, name: `LED #${idx}`, localIdx: idx, kind: "strip", confidence: 1.0, interpolated: false };
    }

    _projectPoint(px, py, pz, cx, cy, f, cyaw, syaw, cp, sp) {
      // Orbit rotation around origin
      const rx = px * cyaw - pz * syaw;
      const rz1 = px * syaw + pz * cyaw;
      const ry = py * cp - rz1 * sp;
      const rz = py * sp + rz1 * cp;
      const camZ = this.dist - rz;
      if (camZ < 0.12) return null;
      const sc = f / camZ;
      return {
        sx: cx + (rx + this.panX) * sc,
        sy: cy - (ry + this.panY) * sc,
        camZ,
        sc,
      };
    }

    _render(dt) {
      const c = this.canvas;
      const dpr = Math.min(2, window.devicePixelRatio || 1);
      const cw = c.clientWidth || 400;
      const ch = c.clientHeight || 260;
      if (cw <= 0 || ch <= 0) return;
      if (c.width !== Math.round(cw * dpr) || c.height !== Math.round(ch * dpr)) {
        c.width = Math.round(cw * dpr);
        c.height = Math.round(ch * dpr);
      }

      if (this.autoOrbit) this.targetYaw += dt * 0.42;
      const damp = 1.0 - Math.exp(-dt * 14.0);
      this.yaw += (this.targetYaw - this.yaw) * damp;
      this.pitch += (this.targetPitch - this.pitch) * damp;
      this.dist += (this.targetDist - this.dist) * damp;

      const ctx = this.ctx;
      ctx.save();
      ctx.scale(dpr, dpr);

      // Sleek studio radial backdrop
      const grad = ctx.createRadialGradient(cw * 0.5, ch * 0.45, 10, cw * 0.5, ch * 0.5, Math.max(cw, ch) * 0.72);
      grad.addColorStop(0, "#101726");
      grad.addColorStop(1, "#06080f");
      ctx.fillStyle = grad;
      ctx.fillRect(0, 0, cw, ch);

      const cx = cw * 0.5;
      const cy = ch * 0.52;
      const f = Math.min(cw, ch) * 0.92;
      const cyaw = Math.cos(this.yaw);
      const syaw = Math.sin(this.yaw);
      const cp = Math.cos(this.pitch);
      const sp = Math.sin(this.pitch);
      const proj = (x, y, z) => this._projectPoint(x, y, z, cx, cy, f, cyaw, syaw, cp, sp);

      // Perspective floor grid at y = -1.0
      ctx.lineWidth = 1;
      for (let g = -5; g <= 5; g++) {
        const v = g * 0.25;
        ctx.strokeStyle = g === 0 ? "rgba(56, 228, 255, 0.16)" : "rgba(130, 155, 200, 0.08)";
        const a1 = proj(v, -1.0, -1.25);
        const a2 = proj(v, -1.0, 1.25);
        if (a1 && a2) {
          ctx.beginPath(); ctx.moveTo(a1.sx, a1.sy); ctx.lineTo(a2.sx, a2.sy); ctx.stroke();
        }
        const b1 = proj(-1.25, -1.0, v);
        const b2 = proj(1.25, -1.0, v);
        if (b1 && b2) {
          ctx.beginPath(); ctx.moveTo(b1.sx, b1.sy); ctx.lineTo(b2.sx, b2.sy); ctx.stroke();
        }
      }

      // Subtle origin axis triad
      const o = proj(0, -1.0, 0);
      if (o) {
        const axes = [
          [0.32, -1.0, 0, "#ff5c6c", "X"],
          [0, -0.68, 0, "#3ddc84", "Y"],
          [0, -1.0, 0.32, "#38e4ff", "Z"],
        ];
        ctx.font = "600 10px ui-monospace, monospace";
        for (const [ax, ay, az, col, lbl] of axes) {
          const ep = proj(ax, ay, az);
          if (!ep) continue;
          ctx.strokeStyle = col;
          ctx.lineWidth = 1.4;
          ctx.beginPath(); ctx.moveTo(o.sx, o.sy); ctx.lineTo(ep.sx, ep.sy); ctx.stroke();
          ctx.fillStyle = col;
          ctx.fillText(lbl, ep.sx + 3, ep.sy + 3);
        }
      }

      // Draw camera pose markers (if 3D map cameras exist)
      for (const cam of this.cameras) {
        const cp0 = cam.position || [0, 0, 2];
        const pCam = proj(cp0[0], cp0[1], cp0[2]);
        const pLook = proj(0, 0, 0);
        if (pCam && pLook) {
          ctx.strokeStyle = "rgba(185, 131, 255, 0.32)";
          ctx.setLineDash([4, 4]);
          ctx.beginPath(); ctx.moveTo(pCam.sx, pCam.sy); ctx.lineTo(pLook.sx, pLook.sy); ctx.stroke();
          ctx.setLineDash([]);
          ctx.fillStyle = "#cfa8ff";
          ctx.beginPath(); ctx.arc(pCam.sx, pCam.sy, 4.5, 0, Math.PI * 2); ctx.fill();
          ctx.font = "600 10px system-ui, sans-serif";
          ctx.fillText(cam.name || "Cam", pCam.sx + 7, pCam.sy + 3);
        }
      }

      // Draw strip topology wirelines subtly connecting consecutive LEDs in each strip
      ctx.lineWidth = 0.85;
      ctx.strokeStyle = "rgba(120, 145, 195, 0.16)";
      for (const m of this.ledMeta) {
        if (m.kind !== "strip" || (m.count || 0) < 2) continue;
        const st = m.start || 0;
        const cnt = m.count || 0;
        const step = cnt > 400 ? 2 : 1;
        ctx.beginPath();
        let started = false;
        for (let k = 0; k < cnt && st + k < this.totalLeds; k += step) {
          const idx3 = (st + k) * 3;
          const pt = proj(this.xyz[idx3], this.xyz[idx3 + 1], this.xyz[idx3 + 2]);
          if (!pt) { started = false; continue; }
          if (!started) { ctx.moveTo(pt.sx, pt.sy); started = true; }
          else ctx.lineTo(pt.sx, pt.sy);
        }
        ctx.stroke();
      }

      // Project & depth-sort all LEDs (back -> front)
      const projected = [];
      for (let i = 0; i < this.totalLeds; i++) {
        const i3 = i * 3;
        const pt = proj(this.xyz[i3], this.xyz[i3 + 1], this.xyz[i3 + 2]);
        if (!pt) continue;
        projected.push({ i, sx: pt.sx, sy: pt.sy, camZ: pt.camZ, sc: pt.sc });
      }
      projected.sort((a, b) => b.camZ - a.camZ);
      this.lastProjected = projected;

      // Render glowing LEDs with crisp bloom!
      const isLive = this.colorMode === "live";
      for (let k = 0; k < projected.length; k++) {
        const p = projected[k];
        const i = p.i;
        const isHue = this.ledIsHue[i] === 1;
        const baseR = Math.max(1.8, Math.min(isHue ? 9.5 : 5.2, p.sc * (isHue ? 0.045 : 0.017)));

        let r = 40, g = 48, b = 65;
        let lum = 0.0;
        if (isLive && this.rgb.length >= (i + 1) * 3) {
          r = this.rgb[i * 3];
          g = this.rgb[i * 3 + 1];
          b = this.rgb[i * 3 + 2];
          lum = Math.max(r, g, b) / 255.0;
        } else if (this.colorMode === "confidence") {
          const cf = this.ledConfidence[i] ?? 0.5;
          const interp = this.ledInterpolated[i] === 1;
          if (interp) { r = 245; g = 185; b = 91; lum = 0.7; }
          else { r = Math.round((1 - cf) * 255); g = Math.round(cf * 235 + 20); b = 120; lum = 0.85; }
        } else {
          // Strip color mode
          const hex = this.ledStripColor[i] || "#38e4ff";
          r = parseInt(hex.slice(1, 3), 16);
          g = parseInt(hex.slice(3, 5), 16);
          b = parseInt(hex.slice(5, 7), 16);
          lum = 0.85;
        }

        if (lum > 0.04) {
          // Additive radial glow halo for lit LEDs
          const haloR = baseR * (isHue ? 3.2 : 2.6 + lum * 1.6);
          ctx.globalCompositeOperation = "lighter";
          const rg = ctx.createRadialGradient(p.sx, p.sy, 0, p.sx, p.sy, haloR);
          rg.addColorStop(0, `rgba(${r},${g},${b},${(0.45 + lum * 0.45).toFixed(2)})`);
          rg.addColorStop(0.45, `rgba(${r},${g},${b},${(0.16 * lum).toFixed(2)})`);
          rg.addColorStop(1, "rgba(0,0,0,0)");
          ctx.fillStyle = rg;
          ctx.beginPath();
          ctx.arc(p.sx, p.sy, haloR, 0, Math.PI * 2);
          ctx.fill();
          ctx.globalCompositeOperation = "source-over";
        }

        // Crisp LED diode core
        ctx.fillStyle = lum > 0.03 ? `rgb(${Math.min(255, r + 35)},${Math.min(255, g + 35)},${Math.min(255, b + 35)})` : "rgba(95, 112, 145, 0.35)";
        ctx.beginPath();
        ctx.arc(p.sx, p.sy, baseR, 0, Math.PI * 2);
        ctx.fill();

        if (i === this.selectedLed || i === this.hoveredLed) {
          ctx.strokeStyle = i === this.selectedLed ? "#ffffff" : "#38e4ff";
          ctx.lineWidth = 2;
          ctx.beginPath();
          ctx.arc(p.sx, p.sy, baseR + 4.5, 0, Math.PI * 2);
          ctx.stroke();
        }
      }

      // Hover HUD chip
      if (this.hoveredLed >= 0) {
        const info = this._describeLed(this.hoveredLed);
        const label = `${info.name} · LED #${info.localIdx}` + (this.colorMode === "confidence" ? ` (${info.interpolated ? "interpolated" : Math.round(info.confidence * 100) + "% conf"})` : "");
        ctx.font = "600 11px system-ui, sans-serif";
        const tw = ctx.measureText(label).width;
        ctx.fillStyle = "rgba(10, 14, 24, 0.86)";
        ctx.strokeStyle = "rgba(56, 228, 255, 0.45)";
        ctx.lineWidth = 1;
        ctx.beginPath();
        if (ctx.roundRect) ctx.roundRect(10, ch - 30, tw + 16, 22, 6);
        else ctx.rect(10, ch - 30, tw + 16, 22);
        ctx.fill();
        ctx.stroke();
        ctx.fillStyle = "#eef2fb";
        ctx.fillText(label, 18, ch - 15);
      }

      ctx.restore();
    }
  }

  window.RoomViewport3D = RoomViewport3D;
})();
