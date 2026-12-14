/* ==========================================================================
   TetraLED Phone-Video 3D LED Mapper Studio UI (mapper3d_ui.js)
   Guided 3-step Gray-code calibration trigger, multi-angle / walk-around
   phone video upload with live WS progress, interactive 3D point-cloud
   inspector, orientation alignment, and click-to-blink physical LED check.
   ========================================================================== */
(function () {
  let mapActive = false;
  let mapBooted = false;
  let mapVp = null;
  let selectedFiles = [];
  let calibPollTimer = null;
  let currentMap = null;
  let currentLayout = null;

  function renderMapMeta(smap, layout, calib) {
    currentMap = smap;
    currentLayout = layout;
    if (mapVp && layout) {
      mapVp.setLayout(layout, smap);
    }

    const badge = document.getElementById("mapperSummaryBadge");
    if (badge) {
      if (smap && smap.source === "video_3d") {
        badge.textContent = `3D MAPPED · ${smap.mapped_leds}/${smap.total_leds} LEDs`;
        badge.className = "badge badge-ok";
      } else if (smap && smap.source === "video_2d") {
        badge.textContent = `2D MAPPED · ${smap.mapped_leds}/${smap.total_leds} LEDs`;
        badge.className = "badge badge-warn";
      } else {
        badge.textContent = "AUTO LAYOUT (UNMAPPED)";
        badge.className = "badge";
      }
    }

    const stats = document.getElementById("mapperStatsBox");
    if (stats) {
      const total = layout ? layout.total_leds : (smap?.total_leds || 0);
      const mapped = smap?.mapped_leds || 0;
      const pct = total > 0 ? Math.round((mapped / total) * 100) : 0;
      const err = smap?.median_reproj_err_px ? `${smap.median_reproj_err_px} px` : "—";
      const cams = (smap?.cameras || []).length;
      stats.innerHTML = `
        <div class="sec-kv"><span class="sec-kv-lbl">Mode</span><span class="sec-kv-val">${esc((smap?.source || "default").toUpperCase())}</span></div>
        <div class="sec-kv"><span class="sec-kv-lbl">Mapped LEDs</span><span class="sec-kv-val">${mapped} / ${total} (${pct}%)</span></div>
        <div class="sec-kv"><span class="sec-kv-lbl">Reproj Error</span><span class="sec-kv-val">${err}</span></div>
        <div class="sec-kv"><span class="sec-kv-lbl">Camera Views</span><span class="sec-kv-val">${cams}</span></div>`;
    }

    updateCalibUi(calib || { active: false });
  }

  function updateCalibUi(calib) {
    const active = !!(calib && calib.active);
    document.getElementById("btnMapperStartCalib")?.classList.toggle("hidden", active);
    document.getElementById("btnMapperStopCalib")?.classList.toggle("hidden", !active);
    const stEl = document.getElementById("mapperCalibLiveStatus");
    if (stEl) {
      if (active) {
        const phase = calib.state === "move_camera_pause"
          ? "DARK PAUSE — walk to your next camera angle now!"
          : `Streaming ${calib.num_bits}-bit Gray code (${calib.state || "active"} · ${calib.burst_sec}s/burst · Cycle #${calib.cycle || 1})`;
        stEl.innerHTML = `<strong style="color:var(--cyan);">LIVE:</strong> ${esc(phase)}`;
      } else {
        stEl.textContent = "";
      }
    }
  }

  async function refreshSpatialMap() {
    if (authRole === "guest") return;
    try {
      const res = await api("/api/spatial/map");
      renderMapMeta(res.spatial_map, res.layout, res.calibration);
    } catch (err) {
      toast("Load 3D map failed: " + err.message);
    }
  }

  function updateSelectedFilesUi() {
    const listEl = document.getElementById("mapperFilesList");
    const btn = document.getElementById("btnMapperReconstruct");
    if (btn) btn.disabled = selectedFiles.length === 0;
    if (!listEl) return;
    if (!selectedFiles.length) {
      listEl.textContent = "No video selected yet.";
      return;
    }
    listEl.innerHTML = selectedFiles
      .map((f, i) => `<div><strong>Angle/File ${i + 1}:</strong> ${esc(f.name)} (${fmtBytes(f.size)})</div>`)
      .join("");
  }

  async function pingSingleLed(ledIdx, info) {
    const hud = document.getElementById("mapperSelectedLedHud");
    if (hud) {
      hud.textContent = `Blinking live: ${info.name} · LED #${info.localIdx}`;
    }
    try {
      await api("/api/spatial/calibration/start", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ mode: "ping", ping_led_idx: ledIdx, ping_duration_sec: 6.0 }),
      });
      toast(`Pulsing ${info.name} #${info.localIdx} bright cyan in room (6s)`);
    } catch (err) {
      toast("Ping failed: " + err.message);
    }
  }

  function bindMapperControls() {
    document.getElementById("btnMapperStartCalib")?.addEventListener("click", async () => {
      const slot_ms = Math.max(60, Math.min(500, +document.getElementById("mapperSlotMs").value || 110));
      const pause_between_ms = Math.max(200, Math.min(5000, +document.getElementById("mapperPauseMs")?.value || 800));
      const repeat = !!document.getElementById("mapperAutoRepeat")?.checked;
      try {
        const res = await api("/api/spatial/calibration/start", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ mode: "graycode", slot_ms, repeat, pause_between_ms, brightness: 235 }),
        });
        updateCalibUi(res.calibration);
        toast(`Gray-code calibration live (${res.calibration.burst_sec}s/burst, repeats every ${res.calibration.cycle_sec}s)`);
        clearInterval(calibPollTimer);
        calibPollTimer = setInterval(async () => {
          if (!mapActive) return;
          const r = await api("/api/spatial/map").catch(() => null);
          if (r) {
            updateCalibUi(r.calibration);
            if (!r.calibration?.active) clearInterval(calibPollTimer);
          }
        }, 600);
      } catch (err) {
        toast("Calibration start failed: " + err.message);
      }
    });

    document.getElementById("btnMapperStopCalib")?.addEventListener("click", async () => {
      clearInterval(calibPollTimer);
      await api("/api/spatial/calibration/stop", { method: "POST" }).catch(() => {});
      updateCalibUi({ active: false });
      toast("Calibration stopped — room returned to ambient mode");
    });

    const dz = document.getElementById("mapperDropzone");
    const fileIn = document.getElementById("mapperVideoInput");
    fileIn?.addEventListener("change", (e) => {
      selectedFiles = Array.from(e.target.files || []);
      updateSelectedFilesUi();
    });
    if (dz) {
      dz.addEventListener("dragover", (e) => { e.preventDefault(); dz.classList.add("drag-over"); });
      dz.addEventListener("dragleave", () => dz.classList.remove("drag-over"));
      dz.addEventListener("drop", (e) => {
        e.preventDefault();
        dz.classList.remove("drag-over");
        selectedFiles = Array.from(e.dataTransfer.files || []).filter((f) => f.type.startsWith("video/") || /\.(mp4|mov|mkv|webm)$/i.test(f.name));
        updateSelectedFilesUi();
      });
    }

    document.getElementById("btnMapperReconstruct")?.addEventListener("click", async () => {
      if (!selectedFiles.length) return;
      const slot_ms = Math.max(60, Math.min(500, +document.getElementById("mapperSlotMs").value || 110));
      const fov_deg = Math.max(35, Math.min(115, +document.getElementById("mapperFovDeg").value || 68));
      const btn = document.getElementById("btnMapperReconstruct");
      const wrap = document.getElementById("mapperProgressWrap");
      const msg = document.getElementById("mapperProgressMsg");
      const pctEl = document.getElementById("mapperProgressPct");
      const fill = document.getElementById("mapperProgressFill");

      btn.disabled = true;
      wrap?.classList.remove("hidden");
      if (msg) msg.textContent = `Uploading ${selectedFiles.length} phone video(s)...`;
      if (pctEl) pctEl.textContent = "5%";
      if (fill) fill.style.width = "5%";

      const fd = new FormData();
      for (const f of selectedFiles) fd.append("files", f, f.name);
      try {
        const res = await api(`/api/spatial/reconstruct-videos?slot_ms=${slot_ms}&fov_deg=${fov_deg}`, {
          method: "POST",
          body: fd,
        });
        renderMapMeta(res.spatial_map, res.layout, { active: false });
        toast(`Mapped ${res.spatial_map.mapped_leds}/${res.spatial_map.total_leds} LEDs (${res.spatial_map.source.toUpperCase()})!`);
        selectedFiles = [];
        if (fileIn) fileIn.value = "";
        updateSelectedFilesUi();
      } catch (err) {
        toast("3D mapping failed: " + err.message);
      } finally {
        btn.disabled = selectedFiles.length === 0;
        setTimeout(() => wrap?.classList.add("hidden"), 2500);
      }
    });

    document.getElementById("btnMapperReset")?.addEventListener("click", async () => {
      if (!confirm("Reset calibrated 3D LED coordinates back to default auto-layout?")) return;
      const res = await api("/api/spatial/map", { method: "DELETE" });
      renderMapMeta(res.spatial_map, res.layout, { active: false });
      toast("3D Spatial Map reset");
    });

    window.TetraWS?.on("mapper_progress", ({ stage, pct }) => {
      const wrap = document.getElementById("mapperProgressWrap");
      const msg = document.getElementById("mapperProgressMsg");
      const pctEl = document.getElementById("mapperProgressPct");
      const fill = document.getElementById("mapperProgressFill");
      wrap?.classList.remove("hidden");
      if (msg && stage) msg.textContent = stage;
      if (pctEl && pct !== undefined) pctEl.textContent = `${pct}%`;
      if (fill && pct !== undefined) fill.style.width = `${pct}%`;
    });
  }

  window.mapperTransform = async function (opts) {
    try {
      const res = await api("/api/spatial/transform", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(opts),
      });
      renderMapMeta(res.spatial_map, res.layout, { active: false });
      toast("3D map orientation updated");
    } catch (err) {
      toast("Transform failed: " + err.message);
    }
  };

  window.mapperColorMode = function (mode) {
    mapVp?.setColorMode(mode);
    document.getElementById("btnMapColStrip")?.classList.toggle("active", mode === "strip");
    document.getElementById("btnMapColConf")?.classList.toggle("active", mode === "confidence");
  };

  window.mapperVpPreset = function (preset) {
    mapVp?.setViewPreset(preset);
  };

  window.onMapperTabChange = function (active) {
    mapActive = !!active;
    if (mapActive) {
      if (!mapVp) {
        const c = document.getElementById("mapperViewportCanvas");
        if (c && window.RoomViewport3D) {
          mapVp = new window.RoomViewport3D(c, {
            colorMode: "strip",
            onLedClick: (idx, info) => pingSingleLed(idx, info),
          });
        }
      }
      if (!mapBooted) {
        mapBooted = true;
        bindMapperControls();
      }
      refreshSpatialMap().then(() => mapVp?.start());
    } else {
      clearInterval(calibPollTimer);
      mapVp?.stop();
    }
  };
})();
