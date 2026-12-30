/* ==========================================================================
   TetraLED Browser xLights-Replica Sequencer Studio (sequencer_ui.js)
   High-FPS 60-120fps timeline, multi-layer blending, 8-swatch palettes,
   modern duplication studio, AI Shader Studio with dynamic sliders, and
   real-time WebSocket live Pi playback & 3D preview streaming.
   ========================================================================== */
(function () {
  const HEADER_W = 192;
  const RULER_H = 30;
  const WAVE_H = 34;
  const LAYER_H = 30;
  const CHILD_H = 24;
  const TRACK_GAP = 4;

  const BLEND_MODES = [
    ["normal", "Normal (Alpha)"],
    ["add", "Additive (Glow)"],
    ["screen", "Screen"],
    ["multiply", "Multiply"],
    ["max", "Max (Lighten)"],
    ["min", "Min (Darken)"],
    ["average", "Average"],
    ["mask", "Mask (Fill Dark)"],
    ["unmask", "Unmask (1 Reveals 2)"],
    ["difference", "Difference"],
    ["override", "Override"],
  ];

  const BUFFER_STYLES = [
    ["default_1d", "Default 1D (Strip)"],
    ["per_preview_3d", "Per-Preview 3D (X,Y,Z)"],
    ["proj_xy", "Front View 2D (X,Y)"],
    ["proj_xz", "Top-Down 2D (X,Z)"],
    ["proj_yz", "Side View 2D (Z,Y)"],
    ["radial_3d", "Radial 3D (Center Out)"],
    ["reverse_1d", "Reverse 1D"],
  ];

  const TRANSITIONS = [
    ["fade", "Smooth Fade"],
    ["wipe_lr", "Wipe Left → Right"],
    ["wipe_rl", "Wipe Right → Left"],
    ["center_out", "Center Out"],
    ["dissolve", "Sparkle Dissolve"],
    ["clock_3d", "3D Clock Sweep"],
  ];

  const EASINGS = [
    ["ease_in_out", "C2 Smooth Ease"],
    ["linear", "Linear"],
    ["ease_in", "Ease In"],
    ["ease_out", "Ease Out"],
    ["bounce", "Bounce"],
  ];

  let seqActive = false;
  let seqBooted = false;
  let catalog = { effects: [], custom_effects: [], palettes: [], layout: null, ai: {} };
  let projectsList = [];
  let project = null;
  let analysis = { has_audio: false, waveform: [], beats_ms: [], downbeats_ms: [], onsets_ms: [], bpm: 120 };
  let viewport = null;
  let selectedChildRef = null; // { parentId, childIdx } when editing a nested AI child clip
  let pendingSeqAiJobs = new Map(); // job_id -> { clipId, prompt, mode }

  // Timeline view & interaction state
  let pxPerSec = 55;
  let scrollXMs = 0;
  let scrollY = 0;
  let playheadMs = 0;
  let isPlaying = false;
  let isPausedInSession = false;
  let _pauseGuardUntil = 0;
  let _statusGuardUntil = 0;
  let _transportSeq = 0;
  let _projectDirty = false;
  let playAnchorPerf = 0;
  let playAnchorMs = 0;
  let loopEnabled = false;
  let liveOutput = true;
  let activeEffCat = "All";
  let activeInspTab = "effect";
  let selectedClipIds = new Set();
  let clipboardClips = [];
  let undoStack = [];
  let redoStack = [];
  let dragState = null; // { mode, ... }
  let tlRafId = 0;
  let hotPatchTimer = null;
  let scrubThrottleTs = 0;
  let pendingScrubTimer = null;
  let aiGenerating = false;

  const tlCanvas = () => document.getElementById("seqTimelineCanvas");

  function drawRoundRectPath(ctx, x, y, w, h, r) {
    ctx.beginPath();
    if (ctx.roundRect) ctx.roundRect(x, y, w, h, r);
    else ctx.rect(x, y, w, h);
  }

  function uid(prefix = "c") {
    return `${prefix}_${Math.random().toString(36).slice(2, 9)}${Date.now().toString(36).slice(-3)}`;
  }

  function roundMs(ms) {
    return Math.round(Math.max(0, Number(ms) || 0) * 100) / 100; // 0.01 ms (10 us) precision!
  }

  function fmtTc(ms) {
    ms = Math.max(0, Number(ms) || 0);
    const m = Math.floor(ms / 60000);
    const s = Math.floor((ms % 60000) / 1000);
    const rem = ms % 1000;
    const remStr = pxPerSec > 4000 ? rem.toFixed(1).padStart(5, "0") : String(Math.floor(rem)).padStart(3, "0");
    return `${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}.${remStr}`;
  }

  function effMeta(id) {
    return (catalog.effects || []).find((e) => e.id === id) || { id, name: id, color: "#38e4ff", params: [] };
  }

  function defaultPalette() {
    const p0 = (catalog.palettes || [])[0];
    return {
      colors: p0 ? [...p0.colors] : ["#ff2e55", "#ff9500", "#ffe600", "#22e584", "#00d4ff", "#6e56ff", "#ff4dff", "#ffffff"],
      active: p0 ? [...p0.active] : [0, 4, 5],
      brightness: 1.0,
      contrast: 0.0,
      hue_shift: 0.0,
      saturation: 1.0,
      sparkle: 0.0,
      music_sparkle: false,
    };
  }

  function defaultLayerSettings() {
    return {
      blend_mode: "normal",
      buffer_style: catalog.layout && catalog.layout.has_calibrated_3d ? "per_preview_3d" : "default_1d",
      opacity: 1.0,
      transition_in: "fade",
      transition_out: "fade",
      fade_in_ms: 150,
      fade_out_ms: 150,
      easing: "ease_in_out",
      blur: 0.0,
      strobe_hz: 0.0,
    };
  }

  function defaultParamsForEffect(effId) {
    const meta = effMeta(effId);
    const out = {};
    for (const p of meta.params || []) out[p.id] = p.default;
    return out;
  }

  function pushUndo() {
    if (!project) return;
    undoStack.push(JSON.stringify({ tracks: project.tracks, clips: project.clips, markers: project.markers }));
    if (undoStack.length > 50) undoStack.shift();
    redoStack = [];
  }

  function doUndo() {
    if (!project || !undoStack.length) return;
    redoStack.push(JSON.stringify({ tracks: project.tracks, clips: project.clips, markers: project.markers }));
    const prev = JSON.parse(undoStack.pop());
    project.tracks = prev.tracks;
    project.clips = prev.clips;
    project.markers = prev.markers;
    syncHotProject(true);
    renderInspector();
    toast("Undo");
  }

  function doRedo() {
    if (!project || !redoStack.length) return;
    undoStack.push(JSON.stringify({ tracks: project.tracks, clips: project.clips, markers: project.markers }));
    const next = JSON.parse(redoStack.pop());
    project.tracks = next.tracks;
    project.clips = next.clips;
    project.markers = next.markers;
    syncHotProject(true);
    renderInspector();
    toast("Redo");
  }

  // ---------------- WebSocket Real-Time Sync & Scrubbing ----------------
  // Per-project autosave queue so switching projects mid-save never drops edits or mixes revisions
  const _hotPatchQueues = new Map();
  let _conflictPromptOpen = false;

  function _isRevisionConflict(err) {
    return !!(
      err &&
      (err.status === 409 ||
        err.code === "revision_conflict" ||
        err.message === "revision_conflict" ||
        (err.detail && err.detail.error === "revision_conflict"))
    );
  }

  function _promptRevisionConflictChoice(projSnapshot, curRev, expRev) {
    // Dedicated 4-option non-destructive conflict modal (Cancel / Escape NEVER force-overwrites!)
    return new Promise((resolve) => {
      if (typeof document === "undefined" || !document.body || typeof document.createElement !== "function") {
        // Headless fallback if DOM is absent: never force-overwrite on dismiss!
        resolve("cancel");
        return;
      }
      let overlay = document.getElementById("seqConflictModal");
      if (overlay) overlay.remove();
      overlay = document.createElement("div");
      overlay.id = "seqConflictModal";
      overlay.className = "modal";
      overlay.setAttribute("role", "dialog");
      overlay.setAttribute("aria-modal", "true");
      const safeName = String(projSnapshot.name || projSnapshot.id || "Project")
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;");
      overlay.innerHTML = `
        <div class="modal-card" style="max-width:460px;">
          <div class="modal-head">
            <h3>Save Conflict Detected</h3>
            <button type="button" class="icon-btn" data-choice="cancel" aria-label="Cancel">&times;</button>
          </div>
          <p class="muted" style="margin:0 0 14px;line-height:1.45;">
            <strong>${safeName}</strong> was modified on another tab or device
            (server rev <strong>${curRev}</strong> vs your rev <strong>${expRev}</strong>).
            Choose how to resolve this conflict:
          </p>
          <div style="display:flex;flex-direction:column;gap:8px;">
            <button type="button" class="btn btn-primary" data-choice="reload">Reload Server Version (Recommended)</button>
            <button type="button" class="btn" data-choice="copy">Save Local Version as a Copy</button>
            <button type="button" class="btn btn-danger" data-choice="overwrite">Overwrite Server Version</button>
            <button type="button" class="btn" data-choice="cancel">Cancel &amp; Keep Editing</button>
          </div>
        </div>`;

      const finish = (choice) => {
        document.removeEventListener("keydown", onKey, true);
        if (overlay && overlay.parentNode) overlay.parentNode.removeChild(overlay);
        resolve(choice);
      };
      const onKey = (ev) => {
        if (ev.key === "Escape") {
          ev.preventDefault();
          finish("cancel");
        }
      };
      overlay.addEventListener("click", (ev) => {
        if (ev.target === overlay) {
          finish("cancel");
          return;
        }
        const btn = ev.target && ev.target.closest ? ev.target.closest("[data-choice]") : null;
        if (btn) finish(btn.getAttribute("data-choice") || "cancel");
      });
      document.addEventListener("keydown", onKey, true);
      document.body.appendChild(overlay);
    });
  }

  async function _handleRevisionConflict(projSnapshot, err) {
    if (_conflictPromptOpen || !projSnapshot) {
      return { status: "canceled" };
    }
    _conflictPromptOpen = true;
    try {
      const targetId = projSnapshot.id;
      const curRev = err?.detail?.current_revision ?? "?";
      const expRev = err?.detail?.expected_revision ?? projSnapshot.revision ?? "?";
      const choice = await _promptRevisionConflictChoice(projSnapshot, curRev, expRev);
      if (choice === "reload") {
        toast("Reloaded latest project revision from server");
        return { status: "reloaded", targetId };
      } else if (choice === "copy") {
        const copyProj = JSON.parse(JSON.stringify(projSnapshot));
        copyProj.id = "seq_" + Math.random().toString(16).slice(2, 12);
        copyProj.name = `${projSnapshot.name || targetId} (Local Copy)`;
        copyProj.linked_show_id = "";
        copyProj.revision = 1;
        const res = await api("/api/sequencer/projects", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(copyProj),
        });
        const savedCopy = res && res.project ? res.project : copyProj;
        try {
          const listRes = await api("/api/sequencer/projects");
          projectsList = listRes.projects || [];
          renderProjectSelect();
        } catch (_) {}
        toast(`Saved local edits as "${savedCopy.name}"`);
        return { status: "copied", targetId: savedCopy.id, copyName: savedCopy.name };
      } else if (choice === "overwrite") {
        const res = await api("/api/sequencer/projects?force=true", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(projSnapshot),
        });
        const newRev = res && res.project && res.project.revision ? Number(res.project.revision) : projSnapshot.revision;
        if (newRev && project && project.id === targetId) {
          project.revision = newRev;
          _projectDirty = false;
        }
        toast("Overwrote server project with local edits");
        return { status: "saved", revision: newRev };
      } else {
        // Explicit Cancel / Escape: keep editing locally without touching server!
        toast("Conflict canceled — local edits kept in editor (not saved)");
        return { status: "canceled" };
      }
    } catch (e2) {
      toast("Conflict resolution failed: " + (e2?.message || e2));
      return { status: "failed", error: e2 };
    } finally {
      _conflictPromptOpen = false;
    }
  }

  async function persistProjectHttp(projSnapshot, { force = false } = {}) {
    const targetId = projSnapshot.id;
    const headers = { "Content-Type": "application/json" };
    if (!force && projSnapshot.revision) {
      headers["X-Project-Revision"] = String(projSnapshot.revision);
    }
    const url = force ? "/api/sequencer/projects?force=true" : "/api/sequencer/projects";
    const r = await api(url, {
      method: "POST",
      headers,
      body: JSON.stringify(projSnapshot),
    });
    if (r && r.project && r.project.revision && project && project.id === targetId) {
      project.revision = r.project.revision;
    }
    return r;
  }

  function _cloneProjectSnapshot(p) {
    if (!p) return null;
    try {
      if (typeof structuredClone === "function") return structuredClone(p);
    } catch (_) {}
    return JSON.parse(JSON.stringify(p));
  }

  function _getHotPatchQueue(projId) {
    let q = _hotPatchQueues.get(projId);
    if (!q) {
      q = {
        inFlight: false,
        pending: false,
        pendingPersist: false,
        pendingSnap: null,
        pendingPlayheadMs: 0,
        lastTs: 0,
        lastKnownRev: 1,
        timer: null,
        gen: 0,
        waiters: [], // { targetGen, persist, resolve }
      };
      _hotPatchQueues.set(projId, q);
    }
    return q;
  }

  function _resolveHotPatchWaiters(q, completedGen, outcome, didPersistAttempt) {
    if (!q.waiters.length) return false;
    let navHandled = false;
    const keep = [];
    for (const w of q.waiters) {
      const genReady = completedGen >= w.targetGen;
      const persistSatisfied = !w.persist || didPersistAttempt;
      if (genReady && persistSatisfied) {
        if (w.handlesNavigation) navHandled = true;
        try { w.resolve(outcome); } catch (_) {}
      } else {
        keep.push(w);
      }
    }
    q.waiters = keep;
    return navHandled;
  }

  async function _runHotPatchFlush(projId) {
    const q = _hotPatchQueues.get(projId);
    if (!q) return;
    q.timer = null;
    if (q.inFlight || !q.pending || !q.pendingSnap) return;
    const doPersist = q.pendingPersist;
    const snapProj = q.pendingSnap;
    const snapGen = q.gen;
    const snapPlayhead = q.pendingPlayheadMs;
    q.pending = false;
    q.pendingPersist = false;
    q.pendingSnap = null;
    q.inFlight = true;
    q.lastTs = performance.now();
    // Always send the highest acknowledged revision for this project ID
    const snapRev = Math.max(1, q.lastKnownRev || snapProj.revision || 1);
    snapProj.revision = snapRev;
    let outcome = { status: doPersist ? "failed" : "previewed" };
    let deferredOpenId = null;
    try {
      const isCurrent = !!(project && project.id === projId);
      if (window.TetraWS && window.TetraWS.connected) {
        try {
          const wsPayload = {
            project: snapProj,
            persist: doPersist,
            expected_revision: doPersist ? snapRev : undefined,
          };
          if (isCurrent && !isPlaying) wsPayload.t_ms = snapPlayhead;
          const wsRes = await window.TetraWS.call("seq.patch_project", wsPayload);
          if (wsRes && wsRes.revision) {
            q.lastKnownRev = Math.max(q.lastKnownRev || 1, Number(wsRes.revision) || snapRev);
            if (project && project.id === projId) project.revision = q.lastKnownRev;
          }
          if (doPersist) {
            outcome = { status: "saved", revision: q.lastKnownRev };
            // Clear dirty ONLY after disk persistence succeeds (never on preview-only ack!)
            if (!q.pending && project && project.id === projId) _projectDirty = false;
          } else {
            outcome = { status: "previewed", revision: q.lastKnownRev };
          }
          return;
        } catch (wsErr) {
          if (_isRevisionConflict(wsErr)) {
            outcome = await _handleRevisionConflict(snapProj, wsErr);
            if (outcome.status === "saved" && project && project.id === projId && project.revision) {
              q.lastKnownRev = Math.max(q.lastKnownRev || 1, Number(project.revision) || snapRev);
            } else if ((outcome.status === "copied" || outcome.status === "reloaded") && outcome.targetId) {
              deferredOpenId = outcome.targetId;
            }
            return;
          }
          if (!doPersist) {
            outcome = { status: "preview_failed", error: wsErr };
            return;
          }
        }
      }
      if (doPersist) {
        try {
          const r = await persistProjectHttp(snapProj);
          if (r && r.project && r.project.revision) {
            q.lastKnownRev = Math.max(q.lastKnownRev || 1, Number(r.project.revision) || snapRev);
          }
          outcome = { status: "saved", revision: q.lastKnownRev };
          if (!q.pending && project && project.id === projId) _projectDirty = false;
        } catch (httpErr) {
          if (_isRevisionConflict(httpErr)) {
            outcome = await _handleRevisionConflict(snapProj, httpErr);
            if (outcome.status === "saved" && project && project.id === projId && project.revision) {
              q.lastKnownRev = Math.max(q.lastKnownRev || 1, Number(project.revision) || snapRev);
            } else if ((outcome.status === "copied" || outcome.status === "reloaded") && outcome.targetId) {
              deferredOpenId = outcome.targetId;
            }
          } else {
            outcome = { status: "failed", error: httpErr };
            const errMsg = httpErr?.message || (httpErr?.status ? `HTTP ${httpErr.status}` : "server error");
            toast("Save failed — local edits kept: " + errMsg);
          }
        }
      }
    } finally {
      q.inFlight = false;
      q.lastOutcome = outcome;
      if (deferredOpenId) {
        // Navigating to a copy or reloading from server supersedes queued edits on this old revision
        q.pending = false;
        q.pendingPersist = false;
        q.pendingSnap = null;
      }
      const navHandled = _resolveHotPatchWaiters(q, snapGen, outcome, doPersist);
      if (q.pending) {
        const wait = q.pendingPersist ? 0 : Math.max(0, 16 - (performance.now() - q.lastTs));
        if (wait <= 1) {
          _runHotPatchFlush(projId);
        } else if (!q.timer) {
          q.timer = setTimeout(() => _runHotPatchFlush(projId), wait);
        }
      } else if (!q.waiters.length && (!project || project.id !== projId)) {
        _hotPatchQueues.delete(projId);
      }
      if (deferredOpenId && !navHandled) {
        // Standalone conflict resolution (outside openProject): open AFTER q.inFlight is released!
        openProject(deferredOpenId, { skipFlush: true }).catch((e) => {
          toast("Failed to open project: " + (e?.message || e));
        });
      }
    }
  }

  function syncHotProject(persist = false, immediate = false, { handlesNavigation = false } = {}) {
    if (!project) return Promise.resolve({ status: "clean" });
    const projId = project.id;
    const q = _getHotPatchQueue(projId);
    _projectDirty = true;
    q.pending = true;
    if (persist) q.pendingPersist = true;
    q.pendingSnap = _cloneProjectSnapshot(project);
    q.pendingPlayheadMs = playheadMs;
    if (project.revision && project.revision > (q.lastKnownRev || 1)) {
      q.lastKnownRev = project.revision;
    }
    q.gen += 1;
    const targetGen = q.gen;

    const donePromise = persist
      ? new Promise((resolve) => {
          q.waiters.push({ targetGen, persist: true, handlesNavigation, resolve });
        })
      : Promise.resolve({ status: "queued" });

    if (q.inFlight) return donePromise;
    const elapsed = performance.now() - q.lastTs;
    if (immediate || persist || elapsed >= 16) {
      if (q.timer) {
        clearTimeout(q.timer);
        q.timer = null;
      }
      _runHotPatchFlush(projId);
    } else if (!q.timer) {
      q.timer = setTimeout(() => _runHotPatchFlush(projId), Math.max(1, 16 - elapsed));
    }
    return donePromise;
  }

  async function flushOutgoingProject(projId, forcePersist = false) {
    if (!projId) return { status: "clean" };
    const q = _hotPatchQueues.get(projId);
    if (forcePersist && project && project.id === projId && (_projectDirty || (q && q.pending))) {
      return await syncHotProject(true, true, { handlesNavigation: true });
    }
    if (!q) return { status: "clean" };
    if (q.pending && !q.pendingPersist) q.pendingPersist = true;
    if (q.timer) {
      clearTimeout(q.timer);
      q.timer = null;
    }
    if (!q.inFlight && q.pending) {
      const targetGen = q.gen;
      const p = new Promise((resolve) => q.waiters.push({ targetGen, persist: true, handlesNavigation: true, resolve }));
      _runHotPatchFlush(projId);
      return await p;
    }
    if (q.inFlight || q.pending) {
      const targetGen = q.gen;
      return await new Promise((resolve) => q.waiters.push({ targetGen, persist: true, handlesNavigation: true, resolve }));
    }
    return { status: "clean" };
  }

  function sendScrub(tMs, immediate = false) {
    if (!project) return;
    playheadMs = Math.max(0, Math.min(project.duration_ms || 60000, tMs));
    if (isPlaying) {
      playAnchorMs = playheadMs;
      playAnchorPerf = performance.now();
    }
    updateTimecodeUi();
    const now = performance.now();
    const fire = () => {
      scrubThrottleTs = performance.now();
      if (window.TetraWS && window.TetraWS.connected) {
        window.TetraWS.call("seq.scrub", { t_ms: playheadMs, live_output: liveOutput }).catch(() => {});
      }
    };
    if (immediate || now - scrubThrottleTs >= 18) {
      clearTimeout(pendingScrubTimer);
      fire();
    } else {
      clearTimeout(pendingScrubTimer);
      pendingScrubTimer = setTimeout(fire, 18);
    }
  }

  function updateTimecodeUi() {
    const el = document.getElementById("seqTimecode");
    if (el) el.textContent = fmtTc(playheadMs);
  }

  function updateProjectBadges() {
    const bpmEl = document.getElementById("seqBpmBadge");
    if (bpmEl && project) {
      bpmEl.textContent = `${Number(project.bpm || 120).toFixed(0)} BPM · ${project.fps || 60} Hz`;
    }
    const mapBadge = document.getElementById("seqMapStatusBadge");
    if (mapBadge && catalog.layout) {
      mapBadge.textContent = catalog.layout.has_calibrated_3d ? "3D MAPPED" : "AUTO 3D";
      mapBadge.className = "badge " + (catalog.layout.has_calibrated_3d ? "badge-ok" : "");
    }
    const stats = document.getElementById("seqVpStats");
    if (stats && catalog.layout) {
      stats.textContent = `${catalog.layout.total_leds} LEDs · ${catalog.layout.fseq_channel_count} ch`;
    }
  }

  // ---------------- Boot & Project Lifecycle ----------------
  async function bootSequencer() {
    if (authRole === "guest") return;
    try {
      const [catRes, listRes] = await Promise.all([
        api("/api/sequencer/catalog"),
        api("/api/sequencer/projects"),
      ]);
      catalog = catRes;
      projectsList = listRes.projects || [];

      if (!viewport) {
        const vpCanvas = document.getElementById("seqViewportCanvas");
        if (vpCanvas && window.RoomViewport3D) {
          viewport = new window.RoomViewport3D(vpCanvas, { colorMode: "live" });
        }
      }
      if (viewport && catalog.layout) {
        viewport.setLayout(catalog.layout);
      }

      renderEffectLibrary();
      renderProjectSelect();
      updateProjectBadges();

      if (!project) {
        if (projectsList.length > 0) {
          await openProject(projectsList[0].id);
        } else {
          await createStarterProject();
        }
      } else {
        // Refresh layout in case 3D map or nodes changed
        viewport?.setLayout(catalog.layout);
        sendScrub(playheadMs, true);
      }

      if (!seqBooted) {
        seqBooted = true;
        bindSequencerControls();
        bindTimelineCanvas();
        bindGlobalShortcuts();
        if (window.TetraWS) {
          window.TetraWS.on("preview_frame", ({ timeMs, flags, rgb }) => {
            if (!seqActive) return;
            const playingFrame = !!(flags & 1);
            if (playingFrame) {
              // Suppress stale in-flight playing frames that were queued right before Pause/Stop!
              if (!isPlaying && performance.now() < _pauseGuardUntil) return;
              viewport?.setLiveRgb(rgb);
              if (!isPlaying) {
                isPlaying = true;
                isPausedInSession = false;
                syncPlayBtn();
              }
              playAnchorMs = timeMs;
              playAnchorPerf = performance.now();
            } else {
              viewport?.setLiveRgb(rgb);
            }
          });
          window.TetraWS.on("bake_progress", ({ done, total, pct }) => {
            const w = document.getElementById("seqBakeProgressWrap");
            const f = document.getElementById("seqBakeProgressFill");
            const p = document.getElementById("seqBakeProgressPct");
            const l = document.getElementById("seqBakeProgressLabel");
            if (w) w.classList.remove("hidden");
            if (f) f.style.width = `${pct}%`;
            if (p) p.textContent = `${pct}%`;
            if (l) l.textContent = `Baking .fseq (${done} / ${total} frames)...`;
          });
        }
      }
    } catch (err) {
      toast("Sequencer load failed: " + err.message);
    }
  }

  async function createStarterProject() {
    const baseProj = {
      id: "",
      name: "New 60fps Sequence",
      fps: 60,
      duration_ms: 60000,
      bpm: 120.0,
      tracks: [],
      clips: [],
      markers: [{ id: uid("m"), time_ms: 0, label: "Intro", color: "#38e4ff", kind: "section" }],
    };
    const res = await api("/api/sequencer/projects", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(baseProj),
    });
    const p = res.project;
    // Seed a sleek starter Bars + 3D Volumetric clip on All Lights so immediate scrubbing lights up the 3D room!
    if (p.tracks && p.tracks.length && !p.clips.length) {
      p.clips.push({
        id: uid("clip"),
        track_id: p.tracks[0].id,
        layer: 0,
        start_ms: 0,
        end_ms: 8000,
        effect_type: "plasma",
        label: "Liquid Plasma",
        params: defaultParamsForEffect("plasma"),
        palette: defaultPalette(),
        layer_settings: defaultLayerSettings(),
      });
      p.clips.push({
        id: uid("clip"),
        track_id: p.tracks[0].id,
        layer: 1,
        start_ms: 2000,
        end_ms: 10000,
        effect_type: "plane_3d",
        label: "3D Laser Plane",
        params: defaultParamsForEffect("plane_3d"),
        palette: defaultPalette(),
        layer_settings: { ...defaultLayerSettings(), blend_mode: "add", opacity: 0.85 },
      });
      await persistProjectHttp(p);
    }
    const listRes = await api("/api/sequencer/projects");
    projectsList = listRes.projects || [];
    renderProjectSelect();
    await openProject(p.id);
  }

  async function openProject(projectId, { skipFlush = false } = {}) {
    if (!skipFlush && project && project.id && project.id !== projectId) {
      const flushOutcome = await flushOutgoingProject(project.id, _projectDirty);
      const st = flushOutcome && flushOutcome.status ? flushOutcome.status : "clean";
      if (st === "copied" && flushOutcome.targetId) {
        return await openProject(flushOutcome.targetId, { skipFlush: true });
      }
      if (st === "reloaded" && flushOutcome.targetId) {
        return await openProject(flushOutcome.targetId, { skipFlush: true });
      }
      if (st !== "saved" && st !== "clean") {
        // Save failed or user clicked "Cancel & Keep Editing": preserve current project, dirty flag & undo stack!
        renderProjectSelect();
        return;
      }
    }
    if (isPlaying || isPausedInSession) {
      ++_transportSeq;
      isPlaying = false;
      isPausedInSession = false;
      const now = performance.now();
      _pauseGuardUntil = now + 500;
      _statusGuardUntil = now + 700;
      syncPlayBtn();
      if (window.TetraWS?.connected) {
        await window.TetraWS.call("seq.stop", { keep_pos: false }).catch(() => {});
      }
    }
    const res = await api(`/api/sequencer/projects/${encodeURIComponent(projectId)}`);
    project = res.project;
    _projectDirty = false;
    analysis = res.analysis || { has_audio: false, waveform: [], beats_ms: [], downbeats_ms: [], onsets_ms: [], bpm: project.bpm || 120 };
    if (res.layout) {
      catalog.layout = res.layout;
      viewport?.setLayout(catalog.layout);
    }
    selectedClipIds.clear();
    undoStack = [];
    redoStack = [];
    playheadMs = 0;
    scrollXMs = 0;
    scrollY = 0;
    renderProjectSelect();
    updateProjectBadges();
    fitTimelineZoom();
    renderInspector();
    sendScrub(0, true);
  }

  function renderProjectSelect() {
    const sel = document.getElementById("seqProjectSelect");
    if (!sel) return;
    sel.innerHTML = projectsList
      .map((p) => `<option value="${esc(p.id)}" ${project && p.id === project.id ? "selected" : ""}>${esc(p.name)} (${p.fps || 60}Hz)</option>`)
      .join("");
  }

  function fitTimelineZoom() {
    const c = tlCanvas();
    if (!c || !project) return;
    const availW = Math.max(300, (c.clientWidth || 800) - HEADER_W - 24);
    pxPerSec = Math.max(8, Math.min(260, availW / Math.max(5, (project.duration_ms || 60000) / 1000)));
    scrollXMs = 0;
  }

  function isStudioAiEnabled() {
    if (catalog && catalog.ai_enabled === false) return false;
    return !window.TetraPlugins || window.TetraPlugins.isEnabled("effect_studio");
  }

  function isStudioCustomEnabled() {
    if (catalog && catalog.custom_effects_enabled === false) return false;
    return !window.TetraPlugins || window.TetraPlugins.isEnabled("effect_studio");
  }

  // ---------------- Effect Library Panel ----------------
  function renderEffectLibrary() {
    const catsWrap = document.getElementById("seqEffCategories");
    const grid = document.getElementById("seqEffLibrary");
    if (!catsWrap || !grid) return;
    const aiOn = isStudioAiEnabled();
    const studioOn = isStudioCustomEnabled();
    const cats = [
      "All",
      ...(aiOn ? ["AI"] : []),
      ...(studioOn ? ["Studio"] : []),
      "Core",
      "Motion",
      "Organic",
      "3D Volumetric",
      "Audio Reactive",
      "Video Reactive",
    ];
    if (!cats.includes(activeEffCat)) activeEffCat = "All";
    catsWrap.innerHTML = cats
      .map((c) => `<button type="button" class="eff-cat-btn ${activeEffCat === c ? "active" : ""}" onclick="seqFilterEffCat('${esc(c)}')">${esc(c)}</button>`)
      .join("");

    const list = (catalog.effects || []).filter(
      (e) =>
        e.id !== "custom_effect" &&
        (aiOn || e.id !== "ai_shader") &&
        (activeEffCat === "All" || e.category === activeEffCat)
    );
    // Always float AI Shader at top when visible!
    list.sort((a, b) => (a.id === "ai_shader" ? -1 : b.id === "ai_shader" ? 1 : 0));

    const studioCards =
      studioOn && (activeEffCat === "All" || activeEffCat === "Studio")
        ? (catalog.custom_effects || []).map(
            (ce) => `
      <div class="eff-card" style="--eff-c:${esc(ce.accent_color || "#38e4ff")}; border-color:rgba(56,228,255,0.28);"
           draggable="true" data-eff-id="custom:${esc(ce.id)}" title="Studio Effect: ${esc(ce.description || ce.name)}"
           onclick="seqQuickInsertEffect('custom:${esc(ce.id)}')">
        <span class="eff-card-dot"></span>
        <span class="nm">★ ${esc(ce.name)}</span>
      </div>`
          )
        : [];

    grid.innerHTML =
      list
        .map(
          (e) => `
      <div class="eff-card ${e.id === "ai_shader" ? "is-ai" : ""}" style="--eff-c:${esc(e.color || "#38e4ff")};"
           draggable="true" data-eff-id="${esc(e.id)}" title="${esc(e.desc || e.name)}"
           onclick="seqQuickInsertEffect('${esc(e.id)}')">
        <span class="eff-card-dot"></span>
        <span class="nm">${e.id === "ai_shader" ? "✦ AI Shader / Compound" : esc(e.name)}</span>
      </div>`
        )
        .join("") + studioCards.join("");

    grid.querySelectorAll(".eff-card").forEach((el) => {
      el.addEventListener("dragstart", (ev) => {
        ev.dataTransfer.setData("text/tetra-effect", el.dataset.effId);
        ev.dataTransfer.effectAllowed = "copy";
      });
    });
  }

  window.seqFilterEffCat = function (cat) {
    activeEffCat = cat;
    renderEffectLibrary();
  };

  window.seqQuickInsertEffect = function (effId) {
    if (!project || !project.tracks.length) return;
    let trackId = project.tracks[0].id;
    let layer = 0;
    const sel = getPrimarySelectedClip();
    if (sel) {
      trackId = sel.track_id;
      layer = sel.layer;
    }
    insertEffectAt(effId, trackId, layer, snapMs(playheadMs));
  };

  function insertEffectAt(effId, trackId, layer, startMs) {
    if (!project) return;
    pushUndo();
    const isCustomStudio = String(effId).startsWith("custom:");
    const customId = isCustomStudio ? String(effId).slice(7) : "";
    const customObj = isCustomStudio ? (catalog.custom_effects || []).find((x) => x.id === customId) : null;
    const realEffType = isCustomStudio ? "custom_effect" : effId;
    const meta = effMeta(realEffType);
    const beatMs = 60000 / Math.max(40, project.bpm || 120);
    const dur = roundMs(Math.max(50, beatMs * 8));
    const st = roundMs(Math.max(0, Math.min(project.duration_ms - 1, startMs)));
    const en = roundMs(Math.min(project.duration_ms, st + dur));
    const clip = {
      id: uid("clip"),
      track_id: trackId,
      layer: Math.max(0, layer),
      start_ms: st,
      end_ms: Math.max(st + 0.5, en),
      effect_type: realEffType,
      custom_effect_id: customId,
      label: isCustomStudio ? (customObj?.name || "Studio FX") : (realEffType === "ai_shader" ? "AI Shader" : meta.name),
      params: isCustomStudio ? { ...(customObj?.slider_values || {}) } : defaultParamsForEffect(realEffType),
      palette: defaultPalette(),
      layer_settings: defaultLayerSettings(),
      ai_prompt: "",
      ai_code: "",
      ai_sliders: [],
      ai_slider_values: {},
      ai_summary: "",
      ai_provider: "",
      ai_children: [],
      ai_expanded: false,
      ai_child_key: "",
      ai_user_modified_params: {},
      ai_user_modified_timing: false,
      muted: false,
      locked: false,
    };
    project.clips.push(clip);
    selectedChildRef = null;
    selectedClipIds = new Set([clip.id]);
    if (realEffType === "ai_shader") activeInspTab = "ai";
    else activeInspTab = "effect";
    syncHotProject(true, true);
    renderInspector();
    sendScrub(st + Math.min(250, (clip.end_ms - st) * 0.5), true);
  }

  // ---------------- Clip Inspector (Effect | Palette | Layer | AI Shader) ----------------
  function getSelectedNestedChild() {
    if (!project || !selectedChildRef) return null;
    const parent = (project.clips || []).find((c) => c.id === selectedChildRef.parentId);
    if (!parent || !Array.isArray(parent.ai_children)) return null;
    const child = parent.ai_children[selectedChildRef.childIdx];
    if (!child) return null;
    return { parent, child, idx: selectedChildRef.childIdx };
  }

  function getPrimarySelectedClip() {
    if (!project) return null;
    const nested = getSelectedNestedChild();
    if (nested) return nested.child;
    if (!selectedClipIds.size) return null;
    const firstId = Array.from(selectedClipIds)[0];
    return project.clips.find((c) => c.id === firstId) || null;
  }

  window.seqSelectNestedChild = function (parentId, childIdx) {
    selectedChildRef = { parentId, childIdx };
    selectedClipIds = new Set([parentId]);
    const nested = getSelectedNestedChild();
    if (nested) {
      activeInspTab = nested.child.effect_type === "ai_shader" ? "ai" : "effect";
    }
    renderInspector();
  };

  window.seqSelectParentOfChild = function () {
    if (!selectedChildRef) return;
    const pid = selectedChildRef.parentId;
    selectedChildRef = null;
    selectedClipIds = new Set([pid]);
    activeInspTab = "ai";
    renderInspector();
  };

  function renderInspector() {
    const body = document.getElementById("seqInspBody");
    const titleEl = document.getElementById("seqInspTitle");
    if (!body) return;

    const aiOn = isStudioAiEnabled();
    if (!aiOn && activeInspTab === "ai") activeInspTab = "effect";
    document.querySelectorAll("#seqInspTabs .insp-tab").forEach((b) => {
      if (b.dataset.itab === "ai") b.classList.toggle("hidden", !aiOn);
      b.classList.toggle("active", b.dataset.itab === activeInspTab);
    });

    const nested = getSelectedNestedChild();
    const clip = getPrimarySelectedClip();
    if (!clip) {
      if (titleEl) titleEl.textContent = "Clip Inspector";
      body.innerHTML = `<div class="muted" style="padding:8px 2px;">Select a clip on the timeline — or drag/click any effect from the left library to place it on a track layer.</div>`;
      return;
    }

    const meta = effMeta(clip.effect_type);
    const multiNote = !nested && selectedClipIds.size > 1 ? ` (+${selectedClipIds.size - 1} more)` : "";
    if (titleEl) {
      titleEl.textContent = nested
        ? `↳ Child: ${clip.label || meta.name}`
        : `${clip.label || meta.name}${multiNote}`;
    }

    if (activeInspTab === "effect") {
      renderInspectorEffectTab(body, clip, meta);
    } else if (activeInspTab === "palette") {
      renderInspectorPaletteTab(body, clip);
    } else if (activeInspTab === "layer") {
      renderInspectorLayerTab(body, clip);
    } else {
      renderInspectorAiTab(body, clip);
    }

    if (nested) {
      const banner = document.createElement("div");
      banner.style.cssText =
        "display:flex; align-items:center; justify-content:space-between; gap:6px; padding:6px 8px; margin-bottom:8px; border-radius:7px; background:rgba(185,131,255,0.16); border:1px solid rgba(185,131,255,0.4); font-size:0.74rem;";
      banner.innerHTML = `<span>Nested inside <strong>${esc(nested.parent.label || "AI Clip")}</strong>${nested.child.ai_user_modified_timing ? " · <span style='color:var(--cyan)'>Custom Timing</span>" : ""}</span>
        <button type="button" class="btn btn-sm" style="padding:2px 7px;" onclick="seqSelectParentOfChild()">↑ Outer Prompt</button>`;
      body.prepend(banner);
    }
  }

  function renderInspectorEffectTab(body, clip, meta) {
    const params = meta.params || [];
    const controls = params.map((spec) => {
      const val = clip.params?.[spec.id] ?? spec.default;
      if (spec.type === "toggle") {
        return `
          <label class="checkbox-row">
            <input type="checkbox" ${val ? "checked" : ""} onchange="seqSetClipParam('${esc(spec.id)}', this.checked, true)" />
            <span>${esc(spec.label)}</span>
          </label>`;
      }
      if (spec.type === "select") {
        return `
          <label>
            <span>${esc(spec.label)}</span>
            <select onchange="seqSetClipParam('${esc(spec.id)}', this.value, true)">
              ${(spec.options || []).map((o) => `<option value="${esc(o)}" ${String(val) === o ? "selected" : ""}>${esc(o)}</option>`).join("")}
            </select>
          </label>`;
      }
      return `
        <label>
          <span>${esc(spec.label)} <strong id="seqp-${esc(spec.id)}">${Number(val).toFixed(spec.step >= 1 ? 0 : 2)}</strong></span>
          <input type="range" min="${spec.min}" max="${spec.max}" step="${spec.step}" value="${val}"
                 oninput="seqSetClipParam('${esc(spec.id)}', +this.value, false)"
                 onchange="seqSetClipParam('${esc(spec.id)}', +this.value, true)" />
        </label>`;
    }).join("");

    body.innerHTML = `
      <div class="form-grid" style="gap:9px;">
        <div class="form-grid-2">
          <label>
            <span>Label</span>
            <input type="text" value="${esc(clip.label || meta.name)}" onchange="seqSetClipField('label', this.value)" />
          </label>
          <label>
            <span>Effect Type</span>
            <select onchange="seqChangeClipEffect(this.value)">
              ${(catalog.effects || []).map((e) => `<option value="${esc(e.id)}" ${e.id === clip.effect_type ? "selected" : ""}>${esc(e.name)}</option>`).join("")}
            </select>
          </label>
        </div>
        <div class="form-grid-2">
          <label>
            <span>Start (ms · sub-ms ok)</span>
            <input type="number" min="0" step="any" value="${clip.start_ms}" onchange="seqSetClipTiming(+this.value, null)" />
          </label>
          <label>
            <span>End (ms · sub-ms ok)</span>
            <input type="number" min="0.5" step="any" value="${clip.end_ms}" onchange="seqSetClipTiming(null, +this.value)" />
          </label>
        </div>
        ${clip.effect_type === "custom_effect"
          ? (() => {
              const ce = (catalog.custom_effects || []).find((x) => x.id === clip.custom_effect_id);
              const cOpts = (catalog.custom_effects || [])
                .map((x) => `<option value="${esc(x.id)}" ${x.id === clip.custom_effect_id ? "selected" : ""}>[${esc(x.category || "Custom")}] ${esc(x.name)}</option>`)
                .join("");
              const cSliders = (ce?.sliders || [])
                .map((sp) => {
                  const val = clip.params?.[sp.id] ?? ce.slider_values?.[sp.id] ?? sp.default;
                  if (sp.type === "color") return `<label class="color-inline"><span>${esc(sp.label)}</span><input type="color" value="${esc(String(val || "#00f5ff"))}" oninput="seqSetClipParam('${esc(sp.id)}', this.value, false)" onchange="seqSetClipParam('${esc(sp.id)}', this.value, true)" /></label>`;
                  if (sp.type === "toggle") return `<label class="checkbox-row"><input type="checkbox" ${val ? "checked" : ""} onchange="seqSetClipParam('${esc(sp.id)}', this.checked, true)" /><span>${esc(sp.label)}</span></label>`;
                  return `<label><span>${esc(sp.label)} <strong id="seqp-${esc(sp.id)}">${Number(val).toFixed(2)}${esc(sp.unit || "")}</strong></span><input type="range" min="${sp.min}" max="${sp.max}" step="${sp.step || 0.05}" value="${val}" oninput="seqSetClipParam('${esc(sp.id)}', +this.value, false)" onchange="seqSetClipParam('${esc(sp.id)}', +this.value, true)" /></label>`;
                })
                .join("");
              return `
                <label>
                  <span>Studio Effect Preset</span>
                  <select onchange="seqSetClipField('custom_effect_id', this.value)">${cOpts}</select>
                </label>
                ${cSliders}
                <div class="btn-row">
                  <button type="button" class="btn btn-sm" onclick="window.EffectStudio?.openEffectById('${esc(clip.custom_effect_id || "")}')">Edit in Effect Studio</button>
                </div>`;
            })()
          : (controls || (clip.effect_type === "ai_shader"
              ? `<div class="sec-hw-note">This is an <strong>AI Shader</strong> clip. Switch to the <strong>AI Shader</strong> tab above to edit its prompt, sliders, nested effects, and code!</div>`
              : `<div class="muted">No additional parameters.</div>`))}
      </div>`;
  }

  function renderInspectorPaletteTab(body, clip) {
    const pal = clip.palette || defaultPalette();
    const activeSet = new Set(pal.active || [0]);
    const slotsHtml = (pal.colors || []).slice(0, 8).map((hex, i) => `
      <div class="pal-slot ${activeSet.has(i) ? "active" : ""}">
        <input type="color" value="${esc(hex)}" oninput="seqSetPalColor(${i}, this.value, false)" onchange="seqSetPalColor(${i}, this.value, true)" />
        <input type="checkbox" ${activeSet.has(i) ? "checked" : ""} title="Use swatch #${i + 1}" onchange="seqTogglePalActive(${i}, this.checked)" />
      </div>`).join("");

    const presetsHtml = (catalog.palettes || []).map((pr, idx) => `
      <button type="button" class="pal-preset-chip" onclick="seqApplyPalPreset(${idx})">
        <span class="pal-mini-dots">${(pr.active || [0, 1, 2]).slice(0, 4).map((ai) => `<span style="background:${esc(pr.colors[ai])};"></span>`).join("")}</span>
        <span>${esc(pr.name)}</span>
      </button>`).join("");

    body.innerHTML = `
      <div class="form-grid" style="gap:9px;">
        <div>
          <div class="muted" style="font-size:0.74rem; margin-bottom:5px;">8-Swatch Palette (check active colors)</div>
          <div class="palette-8-bar">${slotsHtml}</div>
          <div class="pal-presets-row">${presetsHtml}</div>
        </div>
        <label>
          <span>Brightness <strong id="seqpal-brightness">${Math.round((pal.brightness ?? 1) * 100)}%</strong></span>
          <input type="range" min="0" max="200" step="2" value="${Math.round((pal.brightness ?? 1) * 100)}"
                 oninput="seqSetPalNum('brightness', +this.value / 100, false)" onchange="seqSetPalNum('brightness', +this.value / 100, true)" />
        </label>
        <label>
          <span>Hue Shift <strong id="seqpal-hue_shift">${Math.round((pal.hue_shift ?? 0) * 360)}°</strong></span>
          <input type="range" min="-180" max="180" step="2" value="${Math.round((pal.hue_shift ?? 0) * 360)}"
                 oninput="seqSetPalNum('hue_shift', +this.value / 360, false)" onchange="seqSetPalNum('hue_shift', +this.value / 360, true)" />
        </label>
        <label>
          <span>Saturation <strong id="seqpal-saturation">${Math.round((pal.saturation ?? 1) * 100)}%</strong></span>
          <input type="range" min="0" max="200" step="2" value="${Math.round((pal.saturation ?? 1) * 100)}"
                 oninput="seqSetPalNum('saturation', +this.value / 100, false)" onchange="seqSetPalNum('saturation', +this.value / 100, true)" />
        </label>
        <label>
          <span>Sparkle Overlay <strong id="seqpal-sparkle">${Math.round((pal.sparkle ?? 0) * 100)}%</strong></span>
          <input type="range" min="0" max="100" step="2" value="${Math.round((pal.sparkle ?? 0) * 100)}"
                 oninput="seqSetPalNum('sparkle', +this.value / 100, false)" onchange="seqSetPalNum('sparkle', +this.value / 100, true)" />
        </label>
        <label class="checkbox-row">
          <input type="checkbox" ${pal.music_sparkle ? "checked" : ""} onchange="seqSetPalNum('music_sparkle', this.checked, true)" />
          <span>Music-Reactive High-Freq Sparkles</span>
        </label>
      </div>`;
  }

  function renderInspectorLayerTab(body, clip) {
    const ls = clip.layer_settings || defaultLayerSettings();
    body.innerHTML = `
      <div class="form-grid" style="gap:9px;">
        <div class="form-grid-2">
          <label>
            <span>Layer Blend Mode</span>
            <select onchange="seqSetLayerField('blend_mode', this.value, true)">
              ${BLEND_MODES.map(([id, lbl]) => `<option value="${id}" ${ls.blend_mode === id ? "selected" : ""}>${esc(lbl)}</option>`).join("")}
            </select>
          </label>
          <label>
            <span>3D / Buffer Render Style</span>
            <select onchange="seqSetLayerField('buffer_style', this.value, true)">
              ${BUFFER_STYLES.map(([id, lbl]) => `<option value="${id}" ${ls.buffer_style === id ? "selected" : ""}>${esc(lbl)}</option>`).join("")}
            </select>
          </label>
        </div>
        <label>
          <span>Layer Opacity <strong id="seqls-opacity">${Math.round((ls.opacity ?? 1) * 100)}%</strong></span>
          <input type="range" min="0" max="100" step="1" value="${Math.round((ls.opacity ?? 1) * 100)}"
                 oninput="seqSetLayerField('opacity', +this.value / 100, false)" onchange="seqSetLayerField('opacity', +this.value / 100, true)" />
        </label>
        <div class="form-grid-2">
          <label>
            <span>Transition In</span>
            <select onchange="seqSetLayerField('transition_in', this.value, true)">
              ${TRANSITIONS.map(([id, lbl]) => `<option value="${id}" ${ls.transition_in === id ? "selected" : ""}>${esc(lbl)}</option>`).join("")}
            </select>
          </label>
          <label>
            <span>In Duration (ms)</span>
            <input type="number" min="0" max="60000" step="any" value="${ls.fade_in_ms || 0}" onchange="seqSetLayerField('fade_in_ms', +this.value, true)" />
          </label>
        </div>
        <div class="form-grid-2">
          <label>
            <span>Transition Out</span>
            <select onchange="seqSetLayerField('transition_out', this.value, true)">
              ${TRANSITIONS.map(([id, lbl]) => `<option value="${id}" ${ls.transition_out === id ? "selected" : ""}>${esc(lbl)}</option>`).join("")}
            </select>
          </label>
          <label>
            <span>Out Duration (ms)</span>
            <input type="number" min="0" max="60000" step="any" value="${ls.fade_out_ms || 0}" onchange="seqSetLayerField('fade_out_ms', +this.value, true)" />
          </label>
        </div>
        <div class="form-grid-2">
          <label>
            <span>Easing Curve</span>
            <select onchange="seqSetLayerField('easing', this.value, true)">
              ${EASINGS.map(([id, lbl]) => `<option value="${id}" ${ls.easing === id ? "selected" : ""}>${esc(lbl)}</option>`).join("")}
            </select>
          </label>
          <label>
            <span>Strobe Gate (Hz · 0=off)</span>
            <input type="number" min="0" max="60" step="0.5" value="${ls.strobe_hz || 0}" onchange="seqSetLayerField('strobe_hz', +this.value, true)" />
          </label>
        </div>
        <label>
          <span>Spatial Blur / Smooth <strong id="seqls-blur">${Math.round((ls.blur ?? 0) * 100)}%</strong></span>
          <input type="range" min="0" max="100" step="2" value="${Math.round((ls.blur ?? 0) * 100)}"
                 oninput="seqSetLayerField('blur', +this.value / 100, false)" onchange="seqSetLayerField('blur', +this.value / 100, true)" />
        </label>
      </div>`;
  }

  function renderInspectorAiTab(body, clip) {
    const nested = getSelectedNestedChild();
    const tr = (project.tracks || []).find((t) => t.id === clip.track_id);
    const stemKeys = Object.keys(project.stem_cues || {});
    const ctxPills = [
      project.media_file ? `Media: ${project.media_file}` : `BPM: ${Math.round(project.bpm || 120)}`,
      `${project.fps || 60} Hz (${Math.round(((clip.end_ms - clip.start_ms) / 1000) * (project.fps || 60))} frames)`,
      tr ? tr.name : "All Lights",
      catalog.layout?.has_calibrated_3d ? "Calibrated 3D Map" : "3D Auto-Layout",
      stemKeys.length ? `Stems: ${stemKeys.slice(0, 4).join(",")}` : "8-Band FFT/Video/3D",
    ];

    const sliders = clip.ai_sliders || [];
    const sliderHtml = sliders.length
      ? `<div class="ai-sliders-box">
          <div style="font-size:0.75rem; font-weight:700; color:#d8b4ff; text-transform:uppercase; letter-spacing:0.04em;">Editable Shader Sliders (${sliders.length})</div>
          ${sliders.map((sp) => {
            const cur = clip.ai_slider_values?.[sp.id] ?? sp.default;
            const isTweak = !!(clip.ai_user_modified_params && clip.ai_user_modified_params[sp.id]);
            const modDot = isTweak ? `<span title="Tweaked — preserved on Regenerate" style="color:var(--cyan); margin-left:4px;">●</span>` : "";
            if (sp.type === "color") {
              return `<label class="color-inline"><span>${esc(sp.label)}${modDot}</span><input type="color" value="${esc(String(cur || "#00f5ff"))}" oninput="seqSetAiSlider('${esc(sp.id)}', this.value, false)" onchange="seqSetAiSlider('${esc(sp.id)}', this.value, true)" /></label>`;
            }
            if (sp.type === "toggle") {
              return `<label class="checkbox-row"><input type="checkbox" ${cur ? "checked" : ""} onchange="seqSetAiSlider('${esc(sp.id)}', this.checked, true)" /><span>${esc(sp.label)}${modDot}</span></label>`;
            }
            if (sp.type === "select") {
              return `<label><span>${esc(sp.label)}${modDot}</span><select onchange="seqSetAiSlider('${esc(sp.id)}', this.value, true)">${(sp.options || []).map((o) => `<option value="${esc(o)}" ${String(cur) === o ? "selected" : ""}>${esc(o)}</option>`).join("")}</select></label>`;
            }
            return `
              <label>
                <span>${esc(sp.label)}${modDot} <strong id="seqai-${esc(sp.id)}">${Number(cur).toFixed(sp.step >= 1 ? 0 : 2)}${esc(sp.unit || "")}</strong></span>
                <input type="range" min="${sp.min}" max="${sp.max}" step="${sp.step}" value="${cur}"
                       oninput="seqSetAiSlider('${esc(sp.id)}', +this.value, false)"
                       onchange="seqSetAiSlider('${esc(sp.id)}', +this.value, true)" />
              </label>`;
          }).join("")}
        </div>`
      : "";

    const children = (!nested && Array.isArray(clip.ai_children)) ? clip.ai_children : [];
    const childrenHtml = !nested && children.length
      ? `<div style="padding:8px; border-radius:8px; background:rgba(185,131,255,0.08); border:1px solid rgba(185,131,255,0.28);">
          <div style="display:flex; align-items:center; justify-content:space-between; gap:6px; margin-bottom:6px;">
            <strong style="font-size:0.78rem; color:#e29cff;">Nested Effects (${children.length})</strong>
            <div class="btn-row" style="gap:4px;">
              <button type="button" class="btn btn-sm" style="padding:2px 7px;" onclick="seqToggleAiExpand('${esc(clip.id)}')">${clip.ai_expanded ? "Collapse Lanes" : "Expand Lanes"}</button>
              <button type="button" class="btn btn-sm" style="padding:2px 7px; border-color:rgba(245,185,91,0.5); color:var(--accent);" title="Delete outer AI prompt and leave inner effects as standalone clips" onclick="seqUnwrapAiClip('${esc(clip.id)}')">Unwrap (Delete Outer)</button>
            </div>
          </div>
          <div style="display:flex; flex-direction:column; gap:4px;">
            ${children.map((ch, idx) => `
              <div style="display:flex; align-items:center; gap:6px; padding:4px 7px; border-radius:6px; background:rgba(0,0,0,0.25); font-size:0.74rem; cursor:pointer;" onclick="seqSelectNestedChild('${esc(clip.id)}', ${idx})">
                <span style="flex:1; font-weight:600; overflow:hidden; text-overflow:ellipsis; white-space:nowrap;">${esc(ch.label || ch.effect_type)}</span>
                <span class="muted">${(ch.start_ms / 1000).toFixed(1)}s–${(ch.end_ms / 1000).toFixed(1)}s</span>
                <span class="badge" style="font-size:0.65rem;">${esc(ch.effect_type)}</span>
              </div>`).join("")}
          </div>
        </div>`
      : "";

    const defaultMode = children.length ? "multi_effect" : "single_shader";
    const pendingEntry = Array.from(pendingSeqAiJobs.entries()).find(([, v]) => v.clipId === clip.id);
    const pendingBanner = pendingEntry
      ? `<div style="padding:8px; border-radius:8px; background:rgba(56,228,255,0.1); border:1px solid rgba(56,228,255,0.35); font-size:0.75rem;">
          <div><strong>Waiting for Antigravity (${esc(pendingEntry[0])})</strong></div>
          <div class="muted" style="margin-top:2px;">${esc(pendingEntry[1].relayStatus || "Paste trigger in Antigravity Chat — applies live on completion!")}</div>
          <div style="display:flex; gap:6px; margin-top:5px;">
            <code style="flex:1; padding:2px 5px; background:rgba(0,0,0,0.3); border-radius:4px;">${esc(pendingEntry[1].triggerText || "")}</code>
            <button type="button" class="btn btn-sm" onclick="navigator.clipboard?.writeText('${esc(pendingEntry[1].triggerText || "")}'); toast('Copied trigger!');">Copy</button>
          </div>
        </div>`
      : "";

    const genBlock = !nested
      ? `<div>
          <span class="muted" style="font-size:0.74rem;">Describe motion, mood, beat/stem/video reaction &amp; 3D geometry:</span>
          <textarea id="seqAiPromptInput" class="ai-prompt-box" placeholder="e.g. Start with calm cyan aurora, ramp into spinning spirals on the build, then explode with a custom 3D bass shockwave shader on the drop...">${esc(clip.ai_prompt || "")}</textarea>
          <div class="ai-ctx-pills">${ctxPills.map((c) => `<span class="ai-ctx-pill">${esc(c)}</span>`).join("")}</div>
          <div style="display:grid; grid-template-columns:1fr 1fr; gap:6px; margin-top:6px;">
            <select id="seqAiGenMode" style="padding:4px 6px; font-size:0.76rem;">
              <option value="single_shader" ${defaultMode === "single_shader" ? "selected" : ""}>Mode: Single Shader</option>
              <option value="multi_effect" ${defaultMode === "multi_effect" ? "selected" : ""}>Mode: Nested Multi-Effect</option>
            </select>
            <select id="seqAiProviderOverride" style="padding:4px 6px; font-size:0.76rem;">
              <option value="">Provider: Default</option>
              <option value="antigravity_chat">Antigravity Chat (This Chat)</option>
              <option value="antigravity_relay">Antigravity Auto-Relay (CreateConv)</option>
              <option value="ollama_local">Local Pi 5 Ollama ($0)</option>
              <option value="gemini">Google Gemini</option>
              <option value="openai_compat">OpenAI-Compat</option>
              <option value="builtin">Built-in Offline</option>
            </select>
          </div>
          <div style="display:flex; align-items:center; justify-content:space-between; gap:6px; margin-top:6px; flex-wrap:wrap;">
            <label class="checkbox-row" style="font-size:0.74rem;">
              <input id="seqAiPreserveTweaks" type="checkbox" checked />
              <span>Preserve edited sliders &amp; timings</span>
            </label>
            <select id="seqAiTierOverride" style="width:auto; padding:3px 6px; font-size:0.74rem;" title="Antigravity model tier">
              <option value="flash_lite">Tier: Flash Lite</option>
              <option value="flash" selected>Tier: Flash</option>
              <option value="pro">Tier: Pro</option>
            </select>
          </div>
          <div class="btn-row" style="margin-top:6px; flex-wrap:wrap;">
            <button type="button" id="btnSeqGenAiShader" class="btn btn-primary btn-sm" ${aiGenerating ? "disabled" : ""} onclick="seqGenerateAiShader()">
              ${aiGenerating ? "Generating..." : ((clip.ai_code || children.length) ? "✦ Regenerate (Preserve Tweaks)" : "✦ Generate with AI")}
            </button>
            ${clip.ai_code ? `<button type="button" class="btn btn-sm" onclick="seqOpenClipInStudio()">Edit in Studio</button>` : ""}
            ${clip.ai_provider ? `<span class="badge badge-private">${esc(clip.ai_provider)}</span>` : ""}
          </div>
          ${clip.ai_summary ? `<div class="muted" style="margin-top:6px; font-size:0.77rem;">${esc(clip.ai_summary)}</div>` : ""}
          ${pendingBanner}
        </div>`
      : `<div class="btn-row" style="margin-bottom:4px;">
          ${clip.ai_code ? `<button type="button" class="btn btn-sm" onclick="seqOpenClipInStudio()">Open Child Shader in Effect Studio</button>` : ""}
        </div>`;

    body.innerHTML = `
      <div class="form-grid" style="gap:8px;">
        ${!nested && clip.effect_type !== "ai_shader"
          ? `<div class="sec-hw-note">Clicking <strong>Generate with AI</strong> converts this clip into an editable <strong>AI Shader</strong> or <strong>Nested Multi-Effect</strong> clip.</div>`
          : ""}
        ${genBlock}
        ${childrenHtml}
        ${sliderHtml}
        ${clip.ai_code ? `
          <details open>
            <summary class="muted" style="cursor:pointer; font-size:0.76rem; margin-top:4px;">View / Edit Shader Code (Total-Context NumPy Sandbox)</summary>
            <textarea id="seqAiCodeEditor" class="ai-code-editor" style="margin-top:6px;">${esc(clip.ai_code)}</textarea>
            <div class="btn-row" style="margin-top:6px;">
              <button type="button" class="btn btn-sm" onclick="seqApplyManualShaderCode()">Validate &amp; Apply Code</button>
            </div>
          </details>` : ""}
      </div>`;
  }

  // ---------------- Inspector Live Mutators (Instant WS Push!) ----------------
  function forEachSelectedClip(fn) {
    if (!project) return;
    const nested = getSelectedNestedChild();
    if (nested) {
      fn(nested.child);
      return;
    }
    for (const c of project.clips) {
      if (selectedClipIds.has(c.id)) fn(c);
    }
  }

  window.seqSetClipField = function (field, val) {
    pushUndo();
    forEachSelectedClip((c) => { c[field] = val; });
    syncHotProject(true, true);
    renderInspector();
  };

  window.seqChangeClipEffect = function (newEffId) {
    pushUndo();
    const meta = effMeta(newEffId);
    forEachSelectedClip((c) => {
      c.effect_type = newEffId;
      c.label = newEffId === "ai_shader" ? "AI Shader" : meta.name;
      c.params = defaultParamsForEffect(newEffId);
    });
    if (newEffId === "ai_shader") activeInspTab = "ai";
    syncHotProject(true, true);
    renderInspector();
  };

  window.seqSetClipTiming = function (st, en) {
    pushUndo();
    const nested = getSelectedNestedChild();
    forEachSelectedClip((c) => {
      if (st !== null && Number.isFinite(st)) c.start_ms = roundMs(Math.max(0, Math.min(c.end_ms - 0.5, st)));
      if (en !== null && Number.isFinite(en)) c.end_ms = roundMs(Math.max(c.start_ms + 0.5, Math.min(project.duration_ms, en)));
      if (nested) c.ai_user_modified_timing = true;
    });
    syncHotProject(true, true);
  };

  window.seqSetClipParam = function (pid, val, persist) {
    const lbl = document.getElementById(`seqp-${pid}`);
    if (lbl && typeof val === "number") lbl.textContent = Number(val).toFixed(val % 1 === 0 ? 0 : 2);
    forEachSelectedClip((c) => {
      c.params = c.params || {};
      c.params[pid] = val;
      c.ai_user_modified_params = c.ai_user_modified_params || {};
      c.ai_user_modified_params[pid] = true;
    });
    syncHotProject(persist, persist);
  };

  window.seqSetPalColor = function (idx, hex, persist) {
    forEachSelectedClip((c) => {
      c.palette = c.palette || defaultPalette();
      c.palette.colors[idx] = hex;
    });
    syncHotProject(persist, persist);
  };

  window.seqTogglePalActive = function (idx, on) {
    pushUndo();
    forEachSelectedClip((c) => {
      c.palette = c.palette || defaultPalette();
      const s = new Set(c.palette.active || [0]);
      if (on) s.add(idx);
      else if (s.size > 1) s.delete(idx);
      c.palette.active = Array.from(s).sort((a, b) => a - b);
    });
    syncHotProject(true, true);
    renderInspector();
  };

  window.seqApplyPalPreset = function (presetIdx) {
    const pr = (catalog.palettes || [])[presetIdx];
    if (!pr) return;
    pushUndo();
    forEachSelectedClip((c) => {
      c.palette = c.palette || defaultPalette();
      c.palette.colors = [...pr.colors];
      c.palette.active = [...pr.active];
    });
    syncHotProject(true, true);
    renderInspector();
    toast(`Applied palette "${pr.name}"`);
  };

  window.seqSetPalNum = function (field, val, persist) {
    const el = document.getElementById(`seqpal-${field}`);
    if (el && typeof val === "number") {
      el.textContent = field === "hue_shift" ? `${Math.round(val * 360)}°` : `${Math.round(val * 100)}%`;
    }
    forEachSelectedClip((c) => {
      c.palette = c.palette || defaultPalette();
      c.palette[field] = val;
    });
    syncHotProject(persist, persist);
  };

  window.seqSetLayerField = function (field, val, persist) {
    const el = document.getElementById(`seqls-${field}`);
    if (el && typeof val === "number") el.textContent = `${Math.round(val * 100)}%`;
    forEachSelectedClip((c) => {
      c.layer_settings = c.layer_settings || defaultLayerSettings();
      c.layer_settings[field] = val;
    });
    syncHotProject(persist, persist);
  };

  window.seqSetAiSlider = function (sid, val, persist) {
    const clip = getPrimarySelectedClip();
    const spec = (clip?.ai_sliders || []).find((s) => s.id === sid);
    const el = document.getElementById(`seqai-${sid}`);
    if (el && typeof val === "number") {
      el.textContent = `${Number(val).toFixed(spec && spec.step >= 1 ? 0 : 2)}${spec?.unit || ""}`;
    }
    forEachSelectedClip((c) => {
      c.ai_slider_values = c.ai_slider_values || {};
      c.ai_slider_values[sid] = val;
      c.ai_user_modified_params = c.ai_user_modified_params || {};
      c.ai_user_modified_params[sid] = true;
    });
    syncHotProject(persist, persist);
  };

  function applyAiGenerationResultToClip(clip, res, prompt) {
    pushUndo();
    clip.effect_type = "ai_shader";
    clip.label = clip.label && clip.label !== "AI Shader" ? clip.label : (prompt || "AI Effect").slice(0, 26);
    clip.ai_prompt = prompt || clip.ai_prompt || "";
    clip.ai_code = res.code || "";
    clip.ai_sliders = res.sliders || [];
    clip.ai_slider_values = { ...(res.slider_values || {}) };
    for (const s of clip.ai_sliders) {
      if (!(s.id in clip.ai_slider_values)) clip.ai_slider_values[s.id] = s.default;
    }
    if (res.user_modified_params && typeof res.user_modified_params === "object") {
      clip.ai_user_modified_params = { ...res.user_modified_params };
    }
    if (Array.isArray(res.children) && res.children.length) {
      clip.ai_children = res.children;
      clip.ai_expanded = true;
    } else if (res.mode === "single_shader") {
      clip.ai_children = [];
      clip.ai_expanded = false;
    }
    clip.ai_summary = res.summary || "";
    clip.ai_provider = res.provider || "builtin";
    selectedChildRef = null;
    syncHotProject(true, true);
    renderInspector();
    const nCh = (clip.ai_children || []).length;
    toast(nCh ? `Generated ${nCh} editable nested AI effects (${clip.ai_provider})!` : `Generated AI Shader with ${clip.ai_sliders.length} sliders (${clip.ai_provider})!`);
  }

  window.seqToggleAiExpand = function (clipId) {
    const c = (project?.clips || []).find((x) => x.id === clipId);
    if (!c) return;
    c.ai_expanded = !c.ai_expanded;
    if (!c.ai_expanded && selectedChildRef && selectedChildRef.parentId === clipId) {
      selectedChildRef = null;
    }
    renderInspector();
  };

  window.seqUnwrapAiClip = function (clipId) {
    if (!project) return;
    const idx = (project.clips || []).findIndex((c) => c.id === clipId);
    if (idx < 0) return;
    const parent = project.clips[idx];
    const children = parent.ai_children || [];
    if (!children.length) return toast("No nested effects to unwrap");
    pushUndo();
    const promoted = children.map((ch) => {
      const cp = JSON.parse(JSON.stringify(ch));
      cp.id = uid("clip");
      if (!cp.track_id) cp.track_id = parent.track_id;
      cp.ai_children = [];
      cp.ai_expanded = false;
      return cp;
    });
    project.clips.splice(idx, 1, ...promoted);
    selectedChildRef = null;
    selectedClipIds = new Set(promoted.map((p) => p.id));
    syncHotProject(true, true);
    renderInspector();
    toast(`Unwrapped ${promoted.length} standalone effects (outer AI prompt removed — Undo supported!)`);
  };

  window.seqOpenClipInStudio = function () {
    const clip = getPrimarySelectedClip();
    if (!clip) return;
    window.EffectStudio?.openFromShaderClip(clip);
  };

  window.seqGenerateAiShader = async function () {
    const clip = getPrimarySelectedClip();
    if (!clip || !project) return;
    const prompt = document.getElementById("seqAiPromptInput")?.value.trim() || "";
    if (!prompt) return toast("Describe what you want the AI to create first!");
    const mode = document.getElementById("seqAiGenMode")?.value || "single_shader";
    const provider_override = document.getElementById("seqAiProviderOverride")?.value || null;
    const model_tier = document.getElementById("seqAiTierOverride")?.value || "flash";
    const preserve_tweaks = document.getElementById("seqAiPreserveTweaks")?.checked ?? true;

    aiGenerating = true;
    clip.ai_prompt = prompt;
    renderInspector();
    try {
      const res = await api("/api/sequencer/ai-shader/generate", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          project,
          clip_id: clip.id,
          prompt,
          mode,
          provider_override,
          model_tier,
          preserve_tweaks,
        }),
      });
      if (res.queued) {
        pendingSeqAiJobs.set(res.job_id, {
          clipId: clip.id,
          projectId: project?.id || "",
          prompt,
          mode,
          triggerText: res.trigger_text,
          relayStatus: res.relay_status,
        });
        if (navigator.clipboard && res.trigger_text) {
          navigator.clipboard.writeText(res.trigger_text).catch(() => {});
        }
        toast(res.dispatched ? `Triggered Antigravity (${model_tier}) via PC Relay!` : "Copied trigger — paste in Antigravity Chat!");
      } else {
        applyAiGenerationResultToClip(clip, res, prompt);
      }
    } catch (err) {
      toast("AI generation failed: " + err.message);
    } finally {
      aiGenerating = false;
      renderInspector();
    }
  };

  window.seqApplyManualShaderCode = async function () {
    const clip = getPrimarySelectedClip();
    const code = document.getElementById("seqAiCodeEditor")?.value || "";
    if (!clip || !code.trim()) return;
    try {
      const res = await api("/api/sequencer/ai-shader/validate", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ code, sliders: clip.ai_sliders || [] }),
      });
      if (!res.ok) return toast("Shader error: " + res.error);
      pushUndo();
      clip.ai_code = code;
      syncHotProject(true, true);
      toast("Shader code validated & applied live!");
    } catch (err) {
      toast("Validate failed: " + err.message);
    }
  };

  // ---------------- Modern Timeline Snapping, Splitting & Duplication ----------------
  function snapMs(rawMs) {
    if (!project) return roundMs(rawMs);
    const mode = document.getElementById("seqSnapSelect")?.value || "beat";
    if (mode === "off") return roundMs(Math.max(0, Math.min(project.duration_ms, rawMs)));
    const beatMs = 60000 / Math.max(40, project.bpm || 120);
    const off = project.beat_offset_ms || 0;
    let step = beatMs;
    if (mode === "half_beat") step = beatMs * 0.5;
    else if (mode === "quarter_beat") step = beatMs * 0.25;
    else if (mode === "eighth_beat") step = beatMs * 0.125;
    else if (mode === "sixteenth_beat") step = beatMs * 0.0625;
    else if (mode === "bar") step = beatMs * 4.0;
    else if (mode === "100ms") step = 100;
    else if (mode === "10ms") step = 10;
    else if (mode === "1ms") step = 1;
    else if (mode === "frame") step = 1000 / Math.max(10, project.fps || 60);
    const snapped = Math.round((rawMs - off) / step) * step + off;
    return roundMs(Math.max(0, Math.min(project.duration_ms, snapped)));
  }

  function quickDuplicateSelected() {
    if (!project || !selectedClipIds.size) return toast("Select clip(s) to duplicate");
    pushUndo();
    const sel = project.clips.filter((c) => selectedClipIds.has(c.id));
    const minStart = Math.min(...sel.map((c) => c.start_ms));
    const maxEnd = Math.max(...sel.map((c) => c.end_ms));
    const span = Math.max(0.5, maxEnd - minStart);
    const newIds = [];
    for (const c of sel) {
      const copy = JSON.parse(JSON.stringify(c));
      copy.id = uid("clip");
      copy.start_ms = roundMs(Math.min(project.duration_ms - 0.5, c.start_ms + span));
      copy.end_ms = roundMs(Math.min(project.duration_ms, c.end_ms + span));
      if (copy.end_ms > copy.start_ms + 0.2) {
        project.clips.push(copy);
        newIds.push(copy.id);
      }
    }
    if (newIds.length) {
      selectedClipIds = new Set(newIds);
      syncHotProject(true, true);
      renderInspector();
      toast(`Duplicated ${newIds.length} clip(s)`);
    }
  }

  function splitSelectedAtPlayhead() {
    if (!project || !selectedClipIds.size) return toast("Select clip(s) to split at playhead");
    const t = roundMs(playheadMs);
    let splits = 0;
    pushUndo();
    const additions = [];
    for (const c of project.clips) {
      if (!selectedClipIds.has(c.id)) continue;
      if (t > c.start_ms + 0.5 && t < c.end_ms - 0.5) {
        const right = JSON.parse(JSON.stringify(c));
        right.id = uid("clip");
        right.start_ms = t;
        c.end_ms = t;
        additions.push(right);
        splits++;
      }
    }
    if (splits) {
      project.clips.push(...additions);
      syncHotProject(true, true);
      toast(`Split ${splits} clip(s) at ${fmtTc(t)}`);
    } else {
      undoStack.pop();
      toast("Move playhead inside a selected clip to split");
    }
  }

  function deleteSelectedClips() {
    if (!project || !selectedClipIds.size) return;
    pushUndo();
    const before = project.clips.length;
    project.clips = project.clips.filter((c) => !selectedClipIds.has(c.id));
    selectedClipIds.clear();
    if (project.clips.length !== before) {
      syncHotProject(true, true);
      renderInspector();
      toast("Deleted selected clip(s)");
    }
  }

  // ---------------- High-FPS Canvas Timeline Renderer & Mouse Engine ----------------
  function getTrackRows() {
    if (!project) return [];
    const rows = [];
    let y = RULER_H + WAVE_H;
    for (let ti = 0; ti < (project.tracks || []).length; ti++) {
      const tr = project.tracks[ti];
      const layers = tr.collapsed ? 1 : Math.max(1, tr.layers_count || 2);
      const baseH = layers * LAYER_H;
      const childRows = [];
      let cy = y + baseH;
      for (const cl of project.clips || []) {
        if (cl.track_id === tr.id && cl.ai_expanded && Array.isArray(cl.ai_children) && cl.ai_children.length) {
          cl.ai_children.forEach((ch, cIdx) => {
            childRows.push({ parent: cl, child: ch, childIdx: cIdx, y: cy, h: CHILD_H });
            cy += CHILD_H;
          });
        }
      }
      const h = baseH + childRows.length * CHILD_H;
      rows.push({ ti, tr, y, h, baseH, layers, childRows });
      y += h + TRACK_GAP;
    }
    return rows;
  }

  function msToX(ms) {
    return HEADER_W + ((ms - scrollXMs) / 1000.0) * pxPerSec;
  }

  function xToMs(x) {
    return scrollXMs + ((x - HEADER_W) / Math.max(1, pxPerSec)) * 1000.0;
  }

  function hitTestTimeline(mx, my) {
    if (!project) return null;
    if (my < RULER_H + WAVE_H && mx >= HEADER_W) {
      return { kind: "ruler", ms: Math.max(0, xToMs(mx)) };
    }
    const rows = getTrackRows();
    const cy = my + scrollY;
    for (const r of rows) {
      if (cy >= r.y && cy <= r.y + r.h) {
        if (mx < HEADER_W) {
          // Track header buttons: Mute / Solo / +Layer
          if (mx >= HEADER_W - 22 && cy < r.y + 22) return { kind: "track_add_layer", row: r };
          if (mx >= HEADER_W - 44 && mx < HEADER_W - 24 && cy < r.y + 22) return { kind: "track_solo", row: r };
          if (mx >= HEADER_W - 66 && mx < HEADER_W - 46 && cy < r.y + 22) return { kind: "track_mute", row: r };
          return { kind: "track_header", row: r };
        }
        // Check expanded nested AI child sub-lanes first if cursor is below regular layers
        if (cy >= r.y + r.baseH && r.childRows.length) {
          for (const cr of r.childRows) {
            if (cy >= cr.y && cy < cr.y + cr.h) {
              const x0 = msToX(cr.child.start_ms);
              const x1 = msToX(cr.child.end_ms);
              if (mx >= x0 - 5 && mx <= x1 + 5) {
                if (mx <= x0 + 7) return { kind: "child_left", parent: cr.parent, child: cr.child, childIdx: cr.childIdx, row: r };
                if (mx >= x1 - 7) return { kind: "child_right", parent: cr.parent, child: cr.child, childIdx: cr.childIdx, row: r };
                return { kind: "child_body", parent: cr.parent, child: cr.child, childIdx: cr.childIdx, row: r };
              }
              return { kind: "lane_empty", row: r, layer: 0, ms: Math.max(0, xToMs(mx)) };
            }
          }
        }
        const layer = Math.max(0, Math.min(r.layers - 1, Math.floor((cy - r.y) / LAYER_H)));
        // Check clips on this track+layer (topmost first)
        for (let i = project.clips.length - 1; i >= 0; i--) {
          const c = project.clips[i];
          if (c.track_id !== r.tr.id || (c.layer || 0) !== layer) continue;
          const x0 = msToX(c.start_ms);
          const x1 = msToX(c.end_ms);
          if (mx >= x0 - 5 && mx <= x1 + 5) {
            const hasKids = Array.isArray(c.ai_children) && c.ai_children.length > 0;
            if (hasKids && mx >= x0 + 4 && mx <= x0 + 24 && x1 - x0 >= 32) {
              return { kind: "clip_expand", clip: c, row: r, layer };
            }
            if (mx <= x0 + 7) return { kind: "clip_left", clip: c, row: r, layer };
            if (mx >= x1 - 7) return { kind: "clip_right", clip: c, row: r, layer };
            return { kind: "clip_body", clip: c, row: r, layer };
          }
        }
        return { kind: "lane_empty", row: r, layer, ms: Math.max(0, xToMs(mx)) };
      }
    }
    return { kind: "empty", ms: Math.max(0, xToMs(mx)) };
  }

  function drawTimeline() {
    const c = tlCanvas();
    if (!c || !seqActive) return;
    const dpr = Math.min(2, window.devicePixelRatio || 1);
    const cw = c.clientWidth || 800;
    const ch = c.clientHeight || 340;
    if (cw <= 0 || ch <= 0) return;
    if (c.width !== Math.round(cw * dpr) || c.height !== Math.round(ch * dpr)) {
      c.width = Math.round(cw * dpr);
      c.height = Math.round(ch * dpr);
    }

    // Smooth 60-120fps client playhead interpolation while playing!
    if (isPlaying && project) {
      const est = playAnchorMs + (performance.now() - playAnchorPerf);
      playheadMs = Math.min(project.duration_ms || 60000, Math.max(0, est));
      updateTimecodeUi();
    }

    const ctx = c.getContext("2d");
    ctx.save();
    ctx.scale(dpr, dpr);
    ctx.fillStyle = "#080b13";
    ctx.fillRect(0, 0, cw, ch);

    if (!project) {
      ctx.restore();
      return;
    }

    const durMs = project.duration_ms || 60000;
    const bpm = Math.max(40, project.bpm || 120);
    const beatMs = 60000 / bpm;
    const beatOff = project.beat_offset_ms || 0;
    const rows = getTrackRows();

    // 1. Track lanes & beat grid
    ctx.save();
    ctx.beginPath();
    ctx.rect(HEADER_W, RULER_H + WAVE_H, cw - HEADER_W, ch - RULER_H - WAVE_H);
    ctx.clip();

    // Vertical beat & bar grid lines
    const visStartMs = Math.max(0, scrollXMs);
    const visEndMs = Math.min(durMs, xToMs(cw));
    const firstBeatIdx = Math.max(0, Math.floor((visStartMs - beatOff) / beatMs));
    const lastBeatIdx = Math.ceil((visEndMs - beatOff) / beatMs);
    for (let bi = firstBeatIdx; bi <= lastBeatIdx; bi++) {
      const tms = beatOff + bi * beatMs;
      const gx = msToX(tms);
      const isBar = bi % 4 === 0;
      ctx.strokeStyle = isBar ? "rgba(56, 228, 255, 0.14)" : "rgba(148, 174, 220, 0.05)";
      ctx.lineWidth = 1;
      ctx.beginPath(); ctx.moveTo(gx, RULER_H + WAVE_H); ctx.lineTo(gx, ch); ctx.stroke();
    }

    // Track lane backgrounds
    for (const r of rows) {
      const ry = r.y - scrollY;
      if (ry + r.h < RULER_H + WAVE_H || ry > ch) continue;
      for (let li = 0; li < r.layers; li++) {
        const ly = ry + li * LAYER_H;
        ctx.fillStyle = li % 2 === 0 ? "rgba(255,255,255,0.018)" : "rgba(255,255,255,0.006)";
        ctx.fillRect(HEADER_W, ly, cw - HEADER_W, LAYER_H - 1);
        ctx.strokeStyle = "rgba(255,255,255,0.04)";
        ctx.beginPath(); ctx.moveTo(HEADER_W, ly + LAYER_H); ctx.lineTo(cw, ly + LAYER_H); ctx.stroke();
      }
    }

    // Clips rendering (palette gradient bar + smooth fade ramps + badges)
    const rowByTrack = new Map(rows.map((r) => [r.tr.id, r]));
    for (const clip of project.clips || []) {
      const r = rowByTrack.get(clip.track_id);
      if (!r) continue;
      const layer = Math.min(r.layers - 1, clip.layer || 0);
      const ry = r.y - scrollY + layer * LAYER_H + 2;
      const rh = LAYER_H - 4;
      if (ry + rh < RULER_H + WAVE_H || ry > ch) continue;
      const x0 = msToX(clip.start_ms);
      const x1 = msToX(clip.end_ms);
      if (x1 < HEADER_W || x0 > cw) continue;
      const w = Math.max(8, x1 - x0);
      const meta = effMeta(clip.effect_type);
      const isSel = selectedClipIds.has(clip.id);
      const isAi = clip.effect_type === "ai_shader";

      // Clip card fill
      ctx.fillStyle = isAi
        ? (isSel ? "rgba(185, 131, 255, 0.34)" : "rgba(185, 131, 255, 0.22)")
        : (isSel ? "rgba(56, 228, 255, 0.24)" : "rgba(26, 36, 58, 0.92)");
      drawRoundRectPath(ctx, x0, ry, w, rh, 5);
      ctx.fill();

      // Active color palette gradient bar along bottom edge of clip!
      const pal = clip.palette || defaultPalette();
      const actCols = (pal.active || [0]).map((i) => pal.colors?.[i] || meta.color || "#38e4ff");
      const g = ctx.createLinearGradient(x0, 0, x0 + w, 0);
      actCols.forEach((col, ci) => g.addColorStop(ci / Math.max(1, actCols.length - 1), col));
      ctx.fillStyle = g;
      ctx.fillRect(x0 + 2, ry + rh - 4, Math.max(4, w - 4), 3);

      // Visual fade-in / fade-out slopes
      const ls = clip.layer_settings || {};
      if (ls.fade_in_ms > 0) {
        const fw = Math.min(w * 0.45, (ls.fade_in_ms / 1000) * pxPerSec);
        ctx.fillStyle = "rgba(8, 11, 19, 0.45)";
        ctx.beginPath(); ctx.moveTo(x0, ry); ctx.lineTo(x0 + fw, ry); ctx.lineTo(x0, ry + rh); ctx.closePath(); ctx.fill();
      }
      if (ls.fade_out_ms > 0) {
        const fw = Math.min(w * 0.45, (ls.fade_out_ms / 1000) * pxPerSec);
        ctx.fillStyle = "rgba(8, 11, 19, 0.45)";
        ctx.beginPath(); ctx.moveTo(x0 + w, ry); ctx.lineTo(x0 + w - fw, ry); ctx.lineTo(x0 + w, ry + rh); ctx.closePath(); ctx.fill();
      }

      // Clip border
      ctx.strokeStyle = isSel ? "#ffffff" : (isAi ? "#b983ff" : (meta.color || "rgba(148,174,220,0.35)"));
      ctx.lineWidth = isSel ? 1.8 : 1;
      drawRoundRectPath(ctx, x0, ry, w, rh, 5);
      ctx.stroke();

      // Label + blend/3D badge
      if (w > 26) {
        ctx.save();
        ctx.beginPath(); ctx.rect(x0 + 4, ry, w - 8, rh - 3); ctx.clip();
        ctx.font = "600 11px system-ui, sans-serif";
        ctx.fillStyle = "#f1f5fc";
        const kids = Array.isArray(clip.ai_children) ? clip.ai_children : [];
        const chev = kids.length ? (clip.ai_expanded ? "▾ " : "▸ ") : "";
        const tag = isAi ? "✦ " : (clip.effect_type === "custom_effect" ? "★ " : "");
        const kidTag = kids.length ? ` (${kids.length} fx)` : "";
        const bmTag = ls.blend_mode && ls.blend_mode !== "normal" ? ` [${ls.blend_mode.toUpperCase()}]` : "";
        ctx.fillText(`${chev}${tag}${clip.label || meta.name}${kidTag}${bmTag}`, x0 + 6, ry + 15);
        ctx.restore();
      }
    }

    // Expanded nested AI child sub-lanes (draggable boundaries & individual selection!)
    for (const r of rows) {
      for (const cr of r.childRows || []) {
        const cy = cr.y - scrollY;
        if (cy + cr.h < RULER_H + WAVE_H || cy > ch) continue;
        ctx.fillStyle = "rgba(185, 131, 255, 0.05)";
        ctx.fillRect(HEADER_W, cy, cw - HEADER_W, cr.h - 1);
        const chClip = cr.child;
        const x0 = msToX(chClip.start_ms);
        const x1 = msToX(chClip.end_ms);
        if (x1 < HEADER_W || x0 > cw) continue;
        const w = Math.max(8, x1 - x0);
        const cSel = !!(selectedChildRef && selectedChildRef.parentId === cr.parent.id && selectedChildRef.childIdx === cr.childIdx);
        const cMeta = effMeta(chClip.effect_type);
        ctx.fillStyle = cSel ? "rgba(56, 228, 255, 0.30)" : "rgba(110, 86, 255, 0.24)";
        drawRoundRectPath(ctx, x0, cy + 2, w, cr.h - 4, 4);
        ctx.fill();
        const pal = chClip.palette || defaultPalette();
        const actCols = (pal.active || [0]).map((i) => pal.colors?.[i] || cMeta.color || "#b983ff");
        const cg = ctx.createLinearGradient(x0, 0, x0 + w, 0);
        actCols.forEach((col, ci) => cg.addColorStop(ci / Math.max(1, actCols.length - 1), col));
        ctx.fillStyle = cg;
        ctx.fillRect(x0 + 2, cy + cr.h - 5, Math.max(4, w - 4), 2.5);
        ctx.strokeStyle = cSel ? "#ffffff" : "rgba(185, 131, 255, 0.7)";
        ctx.lineWidth = cSel ? 1.6 : 1;
        drawRoundRectPath(ctx, x0, cy + 2, w, cr.h - 4, 4);
        ctx.stroke();
        if (w > 22) {
          ctx.save();
          ctx.beginPath(); ctx.rect(x0 + 4, cy + 2, w - 8, cr.h - 4); ctx.clip();
          ctx.font = "500 10px system-ui, sans-serif";
          ctx.fillStyle = "#eef4ff";
          ctx.fillText(`↳ ${chClip.label || cMeta.name}`, x0 + 6, cy + 14);
          ctx.restore();
        }
      }
    }

    // Marquee selection box
    if (dragState && dragState.mode === "marquee") {
      const mx0 = Math.min(dragState.x0, dragState.x1);
      const my0 = Math.min(dragState.y0, dragState.y1);
      ctx.fillStyle = "rgba(56, 228, 255, 0.14)";
      ctx.strokeStyle = "#38e4ff";
      ctx.lineWidth = 1;
      ctx.fillRect(mx0, my0, Math.abs(dragState.x1 - dragState.x0), Math.abs(dragState.y1 - dragState.y0));
      ctx.strokeRect(mx0, my0, Math.abs(dragState.x1 - dragState.x0), Math.abs(dragState.y1 - dragState.y0));
    }
    ctx.restore();

    // 2. Left Track Headers Column
    ctx.save();
    ctx.beginPath();
    ctx.rect(0, RULER_H + WAVE_H, HEADER_W, ch - RULER_H - WAVE_H);
    ctx.clip();
    ctx.fillStyle = "#0e1320";
    ctx.fillRect(0, RULER_H + WAVE_H, HEADER_W, ch - RULER_H - WAVE_H);

    for (const r of rows) {
      const ry = r.y - scrollY;
      if (ry + r.h < RULER_H + WAVE_H || ry > ch) continue;
      ctx.fillStyle = "#131a2b";
      ctx.fillRect(0, ry, HEADER_W - 1, r.h);
      // Colored model accent stripe
      ctx.fillStyle = r.tr.color || "#38e4ff";
      ctx.fillRect(0, ry, 4, r.h);

      ctx.font = "600 11.5px system-ui, sans-serif";
      ctx.fillStyle = r.tr.muted ? "#616d88" : "#eef2fc";
      ctx.fillText((r.tr.name || "Track").slice(0, 17), 10, ry + 15);

      // Layer labels (L0, L1...)
      ctx.font = "500 9.5px ui-monospace, monospace";
      ctx.fillStyle = "#6e7c9b";
      for (let li = 0; li < r.layers; li++) {
        ctx.fillText(`L${li}`, 10, ry + li * LAYER_H + 26);
      }

      // Tiny Mute / Solo / +Layer pills
      const drawMini = (bx, txt, active, col) => {
        ctx.fillStyle = active ? col : "rgba(255,255,255,0.06)";
        ctx.fillRect(bx, ry + 4, 18, 15);
        ctx.fillStyle = active ? "#080b13" : "#9aa8c4";
        ctx.font = "700 9.5px ui-monospace, monospace";
        ctx.fillText(txt, bx + (txt.length > 1 ? 3 : 5), ry + 15);
      };
      drawMini(HEADER_W - 65, "M", !!r.tr.muted, "#ff5c6c");
      drawMini(HEADER_W - 44, "S", !!r.tr.solo, "#f5b95b");
      drawMini(HEADER_W - 23, "+L", false, "#38e4ff");

      ctx.strokeStyle = "rgba(148,174,220,0.14)";
      ctx.beginPath(); ctx.moveTo(0, ry + r.h); ctx.lineTo(HEADER_W, ry + r.h); ctx.stroke();
    }
    ctx.restore();

    // 3. Top Ruler + Audio Waveform Strip
    ctx.fillStyle = "#0e1422";
    ctx.fillRect(0, 0, cw, RULER_H + WAVE_H);
    ctx.fillStyle = "#12192b";
    ctx.fillRect(0, 0, HEADER_W, RULER_H + WAVE_H);
    ctx.font = "600 10.5px ui-monospace, monospace";
    ctx.fillStyle = "#8b98b4";
    ctx.fillText(project.media_file ? `♫ ${project.media_file.slice(0, 21)}` : "AUDIO / BEATS", 10, RULER_H + 21);

    // Adaptive Ruler Ticks (scales smoothly from 10s down to 1 ms & sub-ms!)
    ctx.save();
    ctx.beginPath(); ctx.rect(HEADER_W, 0, cw - HEADER_W, RULER_H + WAVE_H); ctx.clip();
    const tickCandidatesMs = [1, 2, 5, 10, 25, 50, 100, 250, 500, 1000, 2000, 5000, 10000, 30000];
    const minPxGap = 62;
    const stepMs = tickCandidatesMs.find((ms) => (ms / 1000) * pxPerSec >= minPxGap) || 30000;
    const firstTick = Math.max(0, Math.floor(scrollXMs / stepMs) * stepMs);
    const lastTick = Math.min(durMs, Math.ceil(visEndMs / stepMs) * stepMs);
    ctx.font = "600 10px ui-monospace, monospace";
    for (let tms = firstTick; tms <= lastTick; tms += stepMs) {
      const tx = msToX(tms);
      ctx.strokeStyle = "rgba(148,174,220,0.34)";
      ctx.beginPath(); ctx.moveTo(tx, RULER_H - 9); ctx.lineTo(tx, RULER_H); ctx.stroke();
      ctx.fillStyle = "#9aa8c4";
      let lbl;
      if (stepMs < 1000) {
        lbl = `${(tms / 1000).toFixed(stepMs < 10 ? 3 : 2)}s`;
      } else {
        const s = Math.floor(tms / 1000);
        lbl = `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
      }
      ctx.fillText(lbl, tx + 3, 14);
    }

    // Waveform mirror peaks
    const wf = analysis.waveform || [];
    if (wf.length > 1) {
      const midY = RULER_H + WAVE_H * 0.5;
      ctx.fillStyle = "rgba(56, 228, 255, 0.34)";
      const totalDur = analysis.duration_ms || durMs;
      for (let i = 0; i < wf.length; i++) {
        const tms = (i / wf.length) * totalDur;
        const wx = msToX(tms);
        if (wx < HEADER_W - 2 || wx > cw + 2) continue;
        const amp = Math.max(1, wf[i] * (WAVE_H * 0.44));
        ctx.fillRect(wx, midY - amp, Math.max(1.2, (totalDur / wf.length / 1000) * pxPerSec), amp * 2);
      }
    } else {
      // Subtle beat pulses on waveform lane if no audio loaded
      ctx.fillStyle = "rgba(148, 174, 220, 0.14)";
      for (let bi = firstBeatIdx; bi <= lastBeatIdx; bi++) {
        const bx = msToX(beatOff + bi * beatMs);
        ctx.fillRect(bx, RULER_H + (bi % 4 === 0 ? 8 : 16), 2, bi % 4 === 0 ? 18 : 10);
      }
    }

    // Timeline Section/Cue Markers
    for (const mk of project.markers || []) {
      const mx = msToX(mk.time_ms);
      if (mx < HEADER_W - 20 || mx > cw + 20) continue;
      ctx.strokeStyle = mk.color || "#f5b95b";
      ctx.lineWidth = 1.2;
      ctx.beginPath(); ctx.moveTo(mx, RULER_H); ctx.lineTo(mx, RULER_H + WAVE_H); ctx.stroke();
      ctx.fillStyle = mk.color || "#f5b95b";
      ctx.fillRect(mx, RULER_H - 12, Math.min(72, (mk.label || "M").length * 6.5 + 8), 12);
      ctx.fillStyle = "#080b13";
      ctx.font = "700 9px system-ui, sans-serif";
      ctx.fillText((mk.label || "M").slice(0, 10), mx + 3, RULER_H - 3);
    }

    // Glowing Playhead Needle
    const phX = msToX(playheadMs);
    if (phX >= HEADER_W && phX <= cw) {
      ctx.strokeStyle = "#38e4ff";
      ctx.lineWidth = 2;
      ctx.beginPath(); ctx.moveTo(phX, 0); ctx.lineTo(phX, ch); ctx.stroke();
      ctx.fillStyle = "#38e4ff";
      ctx.beginPath();
      ctx.moveTo(phX - 6, 0); ctx.lineTo(phX + 6, 0); ctx.lineTo(phX, 10);
      ctx.closePath(); ctx.fill();
    }
    ctx.restore();

    // Divider lines
    ctx.strokeStyle = "rgba(148,174,220,0.22)";
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(HEADER_W, 0); ctx.lineTo(HEADER_W, ch);
    ctx.moveTo(0, RULER_H + WAVE_H); ctx.lineTo(cw, RULER_H + WAVE_H);
    ctx.stroke();

    ctx.restore();
  }

  function startTimelineLoop() {
    if (tlRafId) return;
    const step = () => {
      if (!seqActive) { tlRafId = 0; return; }
      drawTimeline();
      tlRafId = requestAnimationFrame(step);
    };
    tlRafId = requestAnimationFrame(step);
  }

  function bindTimelineCanvas() {
    const c = tlCanvas();
    if (!c) return;

    // HTML5 drag-and-drop from Effects Library straight onto any track/layer!
    c.addEventListener("dragover", (e) => {
      e.preventDefault();
      e.dataTransfer.dropEffect = "copy";
    });
    c.addEventListener("drop", (e) => {
      e.preventDefault();
      const effId = e.dataTransfer.getData("text/tetra-effect");
      if (!effId || !project) return;
      const rect = c.getBoundingClientRect();
      const hit = hitTestTimeline(e.clientX - rect.left, e.clientY - rect.top);
      const trackId = hit && hit.row ? hit.row.tr.id : (project.tracks[0]?.id || "");
      const layer = hit && hit.layer !== undefined ? hit.layer : 0;
      const st = snapMs(xToMs(e.clientX - rect.left));
      if (trackId) insertEffectAt(effId, trackId, layer, st);
    });

    c.addEventListener("pointerdown", (e) => {
      if (!project) return;
      const rect = c.getBoundingClientRect();
      const mx = e.clientX - rect.left;
      const my = e.clientY - rect.top;
      const hit = hitTestTimeline(mx, my);
      if (!hit) return;

      if (hit.kind === "track_mute") {
        pushUndo();
        hit.row.tr.muted = !hit.row.tr.muted;
        syncHotProject(true, true);
        return;
      }
      if (hit.kind === "track_solo") {
        pushUndo();
        hit.row.tr.solo = !hit.row.tr.solo;
        syncHotProject(true, true);
        return;
      }
      if (hit.kind === "track_add_layer") {
        pushUndo();
        hit.row.tr.layers_count = Math.min(8, (hit.row.tr.layers_count || 2) + 1);
        syncHotProject(true, true);
        return;
      }
      if (hit.kind === "ruler") {
        dragState = { mode: "scrub" };
        sendScrub(hit.ms, true);
        c.setPointerCapture?.(e.pointerId);
        return;
      }
      if (hit.kind === "clip_expand") {
        hit.clip.ai_expanded = !hit.clip.ai_expanded;
        if (!hit.clip.ai_expanded && selectedChildRef && selectedChildRef.parentId === hit.clip.id) {
          selectedChildRef = null;
        }
        selectedClipIds = new Set([hit.clip.id]);
        renderInspector();
        return;
      }
      if (hit.kind === "child_left" || hit.kind === "child_right" || hit.kind === "child_body") {
        pushUndo();
        selectedChildRef = { parentId: hit.parent.id, childIdx: hit.childIdx };
        selectedClipIds = new Set([hit.parent.id]);
        renderInspector();
        dragState = {
          mode: hit.kind,
          parent: hit.parent,
          child: hit.child,
          startMouseMs: xToMs(mx),
          origStart: hit.child.start_ms,
          origEnd: hit.child.end_ms,
        };
        c.setPointerCapture?.(e.pointerId);
        return;
      }
      if (hit.kind === "clip_left" || hit.kind === "clip_right") {
        pushUndo();
        selectedChildRef = null;
        selectedClipIds = new Set([hit.clip.id]);
        renderInspector();
        dragState = {
          mode: hit.kind,
          clip: hit.clip,
          origStart: hit.clip.start_ms,
          origEnd: hit.clip.end_ms,
          origKids: (hit.clip.ai_children || []).map((k) => ({ k, start_ms: k.start_ms, end_ms: k.end_ms })),
        };
        c.setPointerCapture?.(e.pointerId);
        return;
      }
      if (hit.kind === "clip_body") {
        selectedChildRef = null;
        if (e.shiftKey || e.ctrlKey || e.metaKey) {
          if (selectedClipIds.has(hit.clip.id)) selectedClipIds.delete(hit.clip.id);
          else selectedClipIds.add(hit.clip.id);
        } else if (!selectedClipIds.has(hit.clip.id)) {
          selectedClipIds = new Set([hit.clip.id]);
        }
        renderInspector();
        pushUndo();
        // Alt+Drag creates live copies!
        let movingClips = project.clips.filter((cl) => selectedClipIds.has(cl.id));
        if (e.altKey) {
          const copies = movingClips.map((cl) => {
            const cp = JSON.parse(JSON.stringify(cl));
            cp.id = uid("clip");
            project.clips.push(cp);
            return cp;
          });
          selectedClipIds = new Set(copies.map((cp) => cp.id));
          movingClips = copies;
        }
        dragState = {
          mode: "move",
          startMouseMs: xToMs(mx),
          orig: movingClips.map((cl) => ({
            clip: cl,
            start_ms: cl.start_ms,
            end_ms: cl.end_ms,
            track_id: cl.track_id,
            layer: cl.layer || 0,
            kids: (cl.ai_children || []).map((k) => ({ k, start_ms: k.start_ms, end_ms: k.end_ms })),
          })),
        };
        c.setPointerCapture?.(e.pointerId);
        return;
      }
      if (hit.kind === "lane_empty" || hit.kind === "empty") {
        selectedChildRef = null;
        if (!e.shiftKey) selectedClipIds.clear();
        renderInspector();
        dragState = { mode: "marquee", x0: mx, y0: my, x1: mx, y1: my };
        c.setPointerCapture?.(e.pointerId);
      }
    });

    c.addEventListener("pointermove", (e) => {
      if (!project) return;
      const rect = c.getBoundingClientRect();
      const mx = e.clientX - rect.left;
      const my = e.clientY - rect.top;

      if (!dragState) {
        const h = hitTestTimeline(mx, my);
        if (h && (h.kind === "clip_left" || h.kind === "clip_right" || h.kind === "child_left" || h.kind === "child_right")) c.style.cursor = "ew-resize";
        else if (h && h.kind === "clip_expand") c.style.cursor = "pointer";
        else if (h && (h.kind === "clip_body" || h.kind === "child_body")) c.style.cursor = "grab";
        else if (h && h.kind === "ruler") c.style.cursor = "col-resize";
        else c.style.cursor = "default";
        return;
      }

      if (dragState.mode === "scrub") {
        sendScrub(Math.max(0, xToMs(mx)), false);
      } else if (dragState.mode === "child_left") {
        const ns = snapMs(xToMs(mx));
        dragState.child.start_ms = roundMs(Math.max(dragState.parent.start_ms, Math.min(dragState.child.end_ms - 10, ns)));
        dragState.child.ai_user_modified_timing = true;
        syncHotProject(false, false);
      } else if (dragState.mode === "child_right") {
        const ne = snapMs(xToMs(mx));
        dragState.child.end_ms = roundMs(Math.max(dragState.child.start_ms + 10, Math.min(dragState.parent.end_ms, ne)));
        dragState.child.ai_user_modified_timing = true;
        syncHotProject(false, false);
      } else if (dragState.mode === "child_body") {
        const deltaMs = xToMs(mx) - dragState.startMouseMs;
        const dur = dragState.origEnd - dragState.origStart;
        const ns = snapMs(dragState.origStart + deltaMs);
        dragState.child.start_ms = roundMs(Math.max(dragState.parent.start_ms, Math.min(dragState.parent.end_ms - dur, ns)));
        dragState.child.end_ms = roundMs(dragState.child.start_ms + dur);
        dragState.child.ai_user_modified_timing = true;
        syncHotProject(false, false);
      } else if (dragState.mode === "clip_left") {
        const ns = snapMs(xToMs(mx));
        dragState.clip.start_ms = roundMs(Math.max(0, Math.min(dragState.clip.end_ms - 0.5, ns)));
        if (dragState.origKids && dragState.origKids.length) {
          const oldSpan = Math.max(1, dragState.origEnd - dragState.origStart);
          const newSpan = Math.max(1, dragState.clip.end_ms - dragState.clip.start_ms);
          for (const ok of dragState.origKids) {
            ok.k.start_ms = roundMs(dragState.clip.start_ms + ((ok.start_ms - dragState.origStart) / oldSpan) * newSpan);
            ok.k.end_ms = roundMs(dragState.clip.start_ms + ((ok.end_ms - dragState.origStart) / oldSpan) * newSpan);
          }
        }
        syncHotProject(false, false);
      } else if (dragState.mode === "clip_right") {
        const ne = snapMs(xToMs(mx));
        dragState.clip.end_ms = roundMs(Math.max(dragState.clip.start_ms + 0.5, Math.min(project.duration_ms, ne)));
        if (dragState.origKids && dragState.origKids.length) {
          const oldSpan = Math.max(1, dragState.origEnd - dragState.origStart);
          const newSpan = Math.max(1, dragState.clip.end_ms - dragState.clip.start_ms);
          for (const ok of dragState.origKids) {
            ok.k.start_ms = roundMs(dragState.clip.start_ms + ((ok.start_ms - dragState.origStart) / oldSpan) * newSpan);
            ok.k.end_ms = roundMs(dragState.clip.start_ms + ((ok.end_ms - dragState.origStart) / oldSpan) * newSpan);
          }
        }
        syncHotProject(false, false);
      } else if (dragState.mode === "move") {
        const deltaMs = xToMs(mx) - dragState.startMouseMs;
        const rows = getTrackRows();
        const cy = my + scrollY;
        let hoverRow = null, hoverLayer = null;
        for (const r of rows) {
          if (cy >= r.y && cy <= r.y + r.baseH) {
            hoverRow = r;
            hoverLayer = Math.max(0, Math.min(r.layers - 1, Math.floor((cy - r.y) / LAYER_H)));
            break;
          }
        }
        for (const item of dragState.orig) {
          const dur = item.end_ms - item.start_ms;
          const ns = snapMs(item.start_ms + deltaMs);
          const clampedStart = roundMs(Math.max(0, Math.min(project.duration_ms - dur, ns)));
          const shift = clampedStart - item.start_ms;
          item.clip.start_ms = clampedStart;
          item.clip.end_ms = roundMs(clampedStart + dur);
          for (const ok of item.kids || []) {
            ok.k.start_ms = roundMs(ok.start_ms + shift);
            ok.k.end_ms = roundMs(ok.end_ms + shift);
          }
          if (dragState.orig.length === 1 && hoverRow) {
            item.clip.track_id = hoverRow.tr.id;
            item.clip.layer = hoverLayer;
          }
        }
        syncHotProject(false, false);
      } else if (dragState.mode === "marquee") {
        dragState.x1 = mx;
        dragState.y1 = my;
        const xMin = Math.min(dragState.x0, dragState.x1);
        const xMax = Math.max(dragState.x0, dragState.x1);
        const yMin = Math.min(dragState.y0, dragState.y1);
        const yMax = Math.max(dragState.y0, dragState.y1);
        const rows = getTrackRows();
        const rowMap = new Map(rows.map((r) => [r.tr.id, r]));
        selectedClipIds.clear();
        for (const cl of project.clips) {
          const r = rowMap.get(cl.track_id);
          if (!r) continue;
          const cx0 = msToX(cl.start_ms), cx1 = msToX(cl.end_ms);
          const cy0 = r.y - scrollY + (cl.layer || 0) * LAYER_H;
          const cy1 = cy0 + LAYER_H;
          if (cx1 >= xMin && cx0 <= xMax && cy1 >= yMin && cy0 <= yMax) {
            selectedClipIds.add(cl.id);
          }
        }
      }
    });

    c.addEventListener("pointerup", () => {
      if (!dragState) return;
      const m = dragState.mode;
      dragState = null;
      if (m === "move" || m === "clip_left" || m === "clip_right") {
        syncHotProject(true, true);
        renderInspector();
      } else if (m === "marquee") {
        renderInspector();
      }
    });

    c.addEventListener(
      "wheel",
      (e) => {
        if (!project) return;
        e.preventDefault();
        const rect = c.getBoundingClientRect();
        const mx = e.clientX - rect.left;
        if (mx < HEADER_W) {
          scrollY = Math.max(0, scrollY + e.deltaY * 0.6);
          return;
        }
        if (e.shiftKey || Math.abs(e.deltaX) > Math.abs(e.deltaY)) {
          const dx = Math.abs(e.deltaX) > Math.abs(e.deltaY) ? e.deltaX : e.deltaY;
          scrollXMs = Math.max(0, Math.min(project.duration_ms, scrollXMs + (dx / pxPerSec) * 1000));
        } else {
          // Cursor-anchored ultra-deep zoom (all the way down to sub-millisecond precision!)
          const anchorMs = xToMs(mx);
          const factor = e.deltaY < 0 ? 1.24 : 1 / 1.24;
          pxPerSec = Math.max(6, Math.min(40000, pxPerSec * factor));
          scrollXMs = Math.max(0, anchorMs - ((mx - HEADER_W) / pxPerSec) * 1000);
        }
      },
      { passive: false }
    );
  }

  // ---------------- Transport, Modals & Keyboard Controls ----------------
  function syncPlayBtn() {
    const b = document.getElementById("btnSeqPlay");
    if (b) b.innerHTML = isPlaying ? "&#10074;&#10074; Pause" : "&#9654; Play";
  }

  async function togglePlay() {
    if (!project) return;
    const mySeq = ++_transportSeq;
    const now = performance.now();

    if (isPlaying) {
      // Freeze local playhead & UI immediately (0 ms) and suppress stale in-flight WS frames
      const est = playAnchorMs + (now - playAnchorPerf);
      playheadMs = Math.min(project.duration_ms || 60000, Math.max(0, est));
      isPlaying = false;
      isPausedInSession = true;
      _pauseGuardUntil = now + 500;
      _statusGuardUntil = now + 700;
      syncPlayBtn();
      updateTimecodeUi();
      if (window.TetraWS && window.TetraWS.connected) {
        window.TetraWS.call("seq.pause", { paused: true, pos_ms: playheadMs })
          .then((res) => {
            if (mySeq !== _transportSeq || isPlaying) return;
            if (res && typeof res.pos_ms === "number") {
              playheadMs = Math.min(project.duration_ms || 60000, Math.max(0, res.pos_ms));
              updateTimecodeUi();
            }
            if (res && res.active === false) {
              isPausedInSession = false;
            }
          })
          .catch(() => {});
      }
    } else {
      if (!window.TetraWS || !window.TetraWS.connected) {
        toast("WebSocket connecting — retry in a moment");
        return;
      }
      const resumeSession = isPausedInSession;
      _pauseGuardUntil = 0;
      _statusGuardUntil = now + 700;
      isPlaying = true;
      isPausedInSession = false;
      playAnchorMs = playheadMs;
      playAnchorPerf = now;
      syncPlayBtn();

      // Only flush in-memory hot patch if there are unsynced edits (never block Play on disk fsync!)
      if (_projectDirty) {
        await syncHotProject(false, true);
        if (mySeq !== _transportSeq || !isPlaying) return;
      }

      const rpc = resumeSession
        ? window.TetraWS.call("seq.pause", { paused: false, pos_ms: playheadMs })
        : window.TetraWS.call("seq.play", {
            project_id: project.id,
            start_ms: playheadMs,
            loop: loopEnabled,
            live_output: liveOutput,
          });

      rpc
        .then((res) => {
          if (mySeq !== _transportSeq || !isPlaying) return;
          if (res && typeof res.pos_ms === "number") {
            playAnchorMs = res.pos_ms;
            playAnchorPerf = performance.now();
          }
        })
        .catch((e) => {
          if (mySeq !== _transportSeq) return;
          isPlaying = false;
          isPausedInSession = false;
          syncPlayBtn();
          toast("Play failed: " + e.message);
        });
    }
  }

  async function openProjectModal(isNew) {
    if (typeof loadFiles === "function") {
      try { await loadFiles(); } catch {}
    }
    const mediaSel = document.getElementById("seqProjMedia");
    const mediaList = (typeof filesCache !== "undefined" && filesCache.media) || [];
    mediaSel.innerHTML =
      `<option value="">None (Lights Only)</option>` +
      mediaList.map((m) => `<option value="${esc(m.filename)}">[${m.media_type.toUpperCase()}] ${esc(m.filename)}</option>`).join("");

    if (isNew || !project) {
      document.getElementById("seqProjModalTitle").textContent = "New Sequence Project";
      document.getElementById("seqProjId").value = "";
      document.getElementById("seqProjName").value = "";
      document.getElementById("seqProjFps").value = "60";
      document.getElementById("seqProjDurSec").value = "60";
      document.getElementById("seqProjBpm").value = "120";
      document.getElementById("seqProjAvOffset").value = "0";
      mediaSel.value = "";
      document.getElementById("btnSeqDeleteProj").classList.add("hidden");
    } else {
      document.getElementById("seqProjModalTitle").textContent = `Project Settings · ${project.name}`;
      document.getElementById("seqProjId").value = project.id;
      document.getElementById("seqProjName").value = project.name;
      document.getElementById("seqProjFps").value = String(project.fps || 60);
      document.getElementById("seqProjDurSec").value = String(Math.round((project.duration_ms || 60000) / 1000));
      document.getElementById("seqProjBpm").value = String(project.bpm || 120);
      document.getElementById("seqProjAvOffset").value = String(project.av_offset_ms || 0);
      mediaSel.value = project.media_file || "";
      document.getElementById("btnSeqDeleteProj").classList.remove("hidden");
    }
    document.getElementById("seqProjectModal").classList.remove("hidden");
  }

  function bindSequencerControls() {
    document.getElementById("seqProjectSelect")?.addEventListener("change", (e) => {
      if (e.target.value) openProject(e.target.value);
    });
    document.getElementById("btnSeqNew")?.addEventListener("click", () => openProjectModal(true));
    document.getElementById("btnSeqSettings")?.addEventListener("click", () => openProjectModal(false));
    document.getElementById("btnSeqSave")?.addEventListener("click", async () => {
      if (!project) return;
      const snap = project;
      try {
        await persistProjectHttp(snap);
        toast(`Saved "${snap.name}"`);
      } catch (err) {
        if (_isRevisionConflict(err)) {
          await _handleRevisionConflict(snap, err);
        } else {
          toast("Save failed: " + err.message);
        }
      }
    });
    document.getElementById("btnSeqPlay")?.addEventListener("click", togglePlay);
    document.getElementById("btnSeqStop")?.addEventListener("click", async () => {
      const mySeq = ++_transportSeq;
      const now = performance.now();
      isPlaying = false;
      isPausedInSession = false;
      _pauseGuardUntil = now + 500;
      _statusGuardUntil = now + 700;
      syncPlayBtn();
      if (window.TetraWS?.connected) await window.TetraWS.call("seq.stop", { keep_pos: false }).catch(() => {});
      if (mySeq === _transportSeq) sendScrub(0, true);
    });
    document.getElementById("btnSeqRewind")?.addEventListener("click", () => sendScrub(0, true));
    document.getElementById("btnSeqLoop")?.addEventListener("click", (e) => {
      loopEnabled = !loopEnabled;
      e.currentTarget.classList.toggle("btn-primary", loopEnabled);
      toast(loopEnabled ? "Loop ON" : "Loop OFF");
    });
    document.getElementById("btnSeqLiveOut")?.addEventListener("click", async (e) => {
      liveOutput = !liveOutput;
      e.currentTarget.classList.toggle("on", liveOutput);
      if (window.TetraWS?.connected) {
        await window.TetraWS.call("seq.live_output", { enabled: liveOutput }).catch(() => {});
      }
      if (liveOutput && !isPlaying) sendScrub(playheadMs, true);
      toast(liveOutput ? "Live Room Output ON (driving physical LEDs)" : "Preview-Only Mode (physical LEDs unaffected)");
    });
    document.getElementById("btnSeqUndo")?.addEventListener("click", doUndo);
    document.getElementById("btnSeqRedo")?.addEventListener("click", doRedo);
    document.getElementById("btnSeqSplit")?.addEventListener("click", splitSelectedAtPlayhead);
    document.getElementById("btnSeqQuickDup")?.addEventListener("click", quickDuplicateSelected);
    document.getElementById("btnSeqDeleteClip")?.addEventListener("click", deleteSelectedClips);
    document.getElementById("btnSeqDupModal")?.addEventListener("click", () => {
      if (!selectedClipIds.size) return toast("Select at least one clip first");
      document.getElementById("seqDuplicateModal").classList.remove("hidden");
    });
    document.getElementById("btnSeqZoomIn")?.addEventListener("click", () => { pxPerSec = Math.min(40000, pxPerSec * 1.5); });
    document.getElementById("btnSeqZoomOut")?.addEventListener("click", () => { pxPerSec = Math.max(6, pxPerSec / 1.5); });
    document.getElementById("btnSeqZoomFit")?.addEventListener("click", fitTimelineZoom);

    document.querySelectorAll("#seqInspTabs .insp-tab").forEach((b) => {
      b.addEventListener("click", () => {
        activeInspTab = b.dataset.itab;
        renderInspector();
      });
    });

    document.getElementById("btnSeqAddMarker")?.addEventListener("click", () => {
      if (!project) return;
      const lbl = prompt("Marker label (e.g. Chorus, Drop, Laser Solo):", "Drop");
      if (!lbl) return;
      pushUndo();
      project.markers = project.markers || [];
      project.markers.push({ id: uid("m"), time_ms: snapMs(playheadMs), label: lbl.trim(), color: "#f5b95b", kind: "section" });
      syncHotProject(true, true);
    });

    document.getElementById("btnSeqAddTrack")?.addEventListener("click", () => {
      if (!project) return;
      const models = (catalog.layout && catalog.layout.models) || [];
      const existingTargets = new Set(project.tracks.map((t) => t.target_id));
      const next = models.find((m) => !existingTargets.has(m.id)) || models[0];
      if (!next) return toast("No models available");
      pushUndo();
      project.tracks.push({
        id: uid("trk"),
        target_id: next.id,
        target_kind: next.kind,
        name: next.name,
        color: "#38e4ff",
        layers_count: 2,
        muted: false,
        solo: false,
        collapsed: false,
      });
      syncHotProject(true, true);
      toast(`Added track "${next.name}"`);
    });

    // Stems JSON upload (from stem2xlights!)
    document.getElementById("seqStemsInput")?.addEventListener("change", async (e) => {
      const f = e.target.files[0];
      if (!f || !project) return;
      const fd = new FormData();
      fd.append("file", f);
      try {
        const res = await api(`/api/sequencer/projects/${encodeURIComponent(project.id)}/stems`, { method: "POST", body: fd });
        project = res.project;
        toast(`Loaded ${(res.stems || []).length} stem cue tracks into AI & timeline context!`);
        renderInspector();
      } catch (err) {
        toast("Stem JSON load failed: " + err.message);
      }
      e.target.value = "";
    });

    // Project Save / New Form
    document.getElementById("seqProjectForm")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      const pid = document.getElementById("seqProjId").value.trim();
      const name = document.getElementById("seqProjName").value.trim() || "Sequence";
      const fps = +document.getElementById("seqProjFps").value || 60;
      const durMs = Math.max(2000, Math.round((+document.getElementById("seqProjDurSec").value || 60) * 1000));
      const mediaFile = document.getElementById("seqProjMedia").value || null;
      let bpm = +document.getElementById("seqProjBpm").value || 120;
      const avOffset = +document.getElementById("seqProjAvOffset").value || 0;

      const payload = pid && project && project.id === pid
        ? { ...project, name, fps, duration_ms: durMs, media_file: mediaFile, bpm, av_offset_ms: avOffset }
        : { id: "", name, fps, duration_ms: durMs, media_file: mediaFile, bpm, av_offset_ms: avOffset, tracks: [], clips: [], markers: [] };

      try {
        const res = await persistProjectHttp(payload);
        closeModal("seqProjectModal");
        const listRes = await api("/api/sequencer/projects");
        projectsList = listRes.projects || [];
        await openProject(res.project.id);
        if (analysis.has_audio && analysis.bpm && (!pid || bpm === 120)) {
          project.bpm = analysis.bpm;
          if (analysis.duration_ms > 2000) project.duration_ms = analysis.duration_ms;
          updateProjectBadges();
          fitTimelineZoom();
          syncHotProject(true, true);
        }
        toast(`Saved project "${name}"`);
      } catch (err) {
        if (_isRevisionConflict(err)) {
          await _handleRevisionConflict(payload, err);
        } else {
          toast("Save project failed: " + err.message);
        }
      }
    });

    document.getElementById("btnSeqDeleteProj")?.addEventListener("click", async () => {
      const pid = document.getElementById("seqProjId").value.trim();
      if (!pid || !confirm("Delete this sequence project permanently?")) return;
      await api(`/api/sequencer/projects/${encodeURIComponent(pid)}`, { method: "DELETE" });
      closeModal("seqProjectModal");
      project = null;
      const listRes = await api("/api/sequencer/projects");
      projectsList = listRes.projects || [];
      if (projectsList.length) await openProject(projectsList[0].id);
      else await createStarterProject();
      toast("Project deleted");
    });

    // Modern Duplication Studio Form
    document.getElementById("seqDuplicateForm")?.addEventListener("submit", (e) => {
      e.preventDefault();
      if (!project || !selectedClipIds.size) return;
      const count = Math.max(1, Math.min(64, +document.getElementById("dupCount").value || 4));
      const spMode = document.getElementById("dupSpacingMode").value;
      const interval = Math.max(0.25, +document.getElementById("dupInterval").value || 4);
      const trMode = document.getElementById("dupTrackMode").value;
      const shiftPal = document.getElementById("dupShiftPalette").checked;
      const altRev = document.getElementById("dupAlternateReverse").checked;

      const sel = project.clips.filter((c) => selectedClipIds.has(c.id));
      const minStart = Math.min(...sel.map((c) => c.start_ms));
      const maxEnd = Math.max(...sel.map((c) => c.end_ms));
      const spanMs = Math.max(0.5, maxEnd - minStart);
      const beatMs = 60000 / Math.max(40, project.bpm || 120);
      const stepMs = spMode === "beats" ? roundMs(interval * beatMs) : (spMode === "ms" ? roundMs(interval) : spanMs);
      const maxIter = spMode === "fill" ? Math.min(200, Math.ceil((project.duration_ms - minStart) / Math.max(1, stepMs))) : count;

      pushUndo();
      const createdIds = [];
      const trOrder = project.tracks.map((t) => t.id);

      for (let k = 1; k <= maxIter; k++) {
        for (const src of sel) {
          const targetTracks = trMode === "all_tracks"
            ? trOrder.filter((tid) => tid !== src.track_id)
            : [
                trMode === "cascade_tracks"
                  ? trOrder[(Math.max(0, trOrder.indexOf(src.track_id)) + k) % trOrder.length]
                  : src.track_id,
              ];

          for (const tid of targetTracks) {
            const copy = JSON.parse(JSON.stringify(src));
            copy.id = uid("clip");
            copy.track_id = tid;
            if (trMode === "alt_layer") copy.layer = ((src.layer || 0) + k) % 2;
            const offset = trMode === "all_tracks" ? 0 : k * stepMs;
            copy.start_ms = roundMs(src.start_ms + offset);
            copy.end_ms = roundMs(Math.min(project.duration_ms, src.end_ms + offset));
            if (copy.start_ms >= project.duration_ms - 0.5 || copy.end_ms <= copy.start_ms + 0.2) continue;
            if (shiftPal && copy.palette && copy.palette.active && copy.palette.colors) {
              const nCol = copy.palette.colors.length || 8;
              copy.palette.active = copy.palette.active.map((idx) => (idx + k) % nCol);
            }
            if (altRev && k % 2 === 1 && copy.layer_settings) {
              copy.layer_settings.buffer_style = copy.layer_settings.buffer_style === "reverse_1d" ? "default_1d" : "reverse_1d";
            }
            project.clips.push(copy);
            createdIds.push(copy.id);
          }
        }
        if (trMode === "all_tracks") break;
      }
      selectedClipIds = new Set(createdIds);
      closeModal("seqDuplicateModal");
      syncHotProject(true, true);
      renderInspector();
      toast(`Created ${createdIds.length} duplicated clip(s)`);
    });

    // Bake to .fseq Modal
    document.getElementById("btnSeqBake")?.addEventListener("click", () => {
      if (!project) return;
      const shows = (typeof appConfig !== "undefined" && appConfig && Array.isArray(appConfig.shows)) ? appConfig.shows : [];
      const ownerShowId = project.linked_show_id || `show_${project.id}`;
      const ownShow = shows.find((s) => s.id === ownerShowId && s.fseq_file);
      let defaultFile = ownShow ? ownShow.fseq_file : `${project.name.replace(/[^a-zA-Z0-9 _-]/g, "_")}.fseq`;
      if (!ownShow && shows.some((s) => s.id !== ownerShowId && (s.fseq_file || "").toLowerCase() === defaultFile.toLowerCase())) {
        const shortId = String(project.id || "proj").replace(/[^a-zA-Z0-9_-]/g, "").slice(-8) || "proj";
        defaultFile = `${defaultFile.replace(/\.fseq$/i, "")}_${shortId}.fseq`;
      }
      document.getElementById("bakeFilename").value = defaultFile;
      document.getElementById("bakeShowName").value = project.name;
      const fpsSel = document.getElementById("bakeTargetFps");
      if (fpsSel) fpsSel.value = String(project.fps || 60);
      document.getElementById("seqBakeModal").classList.remove("hidden");
    });

    document.getElementById("seqBakeForm")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      if (!project) return;
      // Capture originating project ID & snapshot BEFORE awaiting network calls so switching
      // to another project mid-export can NEVER overwrite the newly opened project's linked_show_id/revision!
      const bakingProject = project;
      const bakingProjectId = bakingProject.id;
      closeModal("seqBakeModal");
      const filename = document.getElementById("bakeFilename").value.trim();
      const create_show = document.getElementById("bakeCreateShow").checked;
      const show_name = document.getElementById("bakeShowName").value.trim() || bakingProject.name;
      const target_fps = +(document.getElementById("bakeTargetFps")?.value || bakingProject.fps || 60);
      document.getElementById("seqBakeProgressWrap")?.classList.remove("hidden");
      try {
        await persistProjectHttp(bakingProject);
        const bakeStartRev = bakingProject.revision;
        const runBake = (overwrite = false) =>
          api(`/api/sequencer/projects/${encodeURIComponent(bakingProjectId)}/bake`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ filename, create_show, show_name, target_fps, overwrite }),
          });
        let res;
        try {
          res = await runBake(false);
        } catch (bakeErr) {
          const msg = String(bakeErr?.message || bakeErr || "");
          if ((bakeErr?.status === 409 || /already (used|exists)|belongs to another show/i.test(msg)) &&
              typeof confirm === "function" &&
              confirm(`${msg}\n\nReplace the existing .fseq file?`)) {
            res = await runBake(true);
          } else {
            throw bakeErr;
          }
        }
        const concurrentChanged = !!(
          res &&
          (res.concurrent_edit_detected ||
            (res.source_revision != null && res.source_revision !== bakeStartRev))
        );
        if (project && project.id === bakingProjectId) {
          if (res && res.show && res.show.id) {
            project.linked_show_id = res.show.id;
          }
          // ONLY fast-forward local revision if NO other editor modified the project mid-export!
          // Otherwise keep our local revision stale so a subsequent save triggers conflict resolution
          // instead of silently overwriting the other editor's changes.
          if (!concurrentChanged && res && res.project_revision && project.revision === bakeStartRev) {
            project.revision = res.project_revision;
          }
        }
        if (concurrentChanged) {
          toast(`Baked ${res.file.filename}, but another editor updated this project during export — reload before saving!`);
        } else {
          toast(`Baked ${res.file.filename} (${res.file.frames} frames @ ${res.file.fps} Hz, ${res.file.step_ms} ms/frame)!`);
        }
        if (typeof loadConfig === "function") loadConfig();
        if (typeof loadFiles === "function") loadFiles();
      } catch (err) {
        if (_isRevisionConflict(err)) {
          await _handleRevisionConflict(bakingProject, err);
        } else {
          toast("Bake failed: " + err.message);
        }
      } finally {
        setTimeout(() => document.getElementById("seqBakeProgressWrap")?.classList.add("hidden"), 1800);
      }
    });
  }

  function bindGlobalShortcuts() {
    document.addEventListener("keydown", (e) => {
      if (!seqActive || !project) return;
      const tag = (document.activeElement?.tagName || "").toLowerCase();
      if (tag === "input" || tag === "textarea" || tag === "select") return;
      if (e.code === "Space") { e.preventDefault(); togglePlay(); }
      else if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "z") { e.preventDefault(); e.shiftKey ? doRedo() : doUndo(); }
      else if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "y") { e.preventDefault(); doRedo(); }
      else if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "d") { e.preventDefault(); quickDuplicateSelected(); }
      else if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "c") {
        clipboardClips = project.clips.filter((c) => selectedClipIds.has(c.id)).map((c) => JSON.parse(JSON.stringify(c)));
        if (clipboardClips.length) toast(`Copied ${clipboardClips.length} clip(s)`);
      } else if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "v" && clipboardClips.length) {
        e.preventDefault();
        pushUndo();
        const baseT = Math.min(...clipboardClips.map((c) => c.start_ms));
        const ids = [];
        for (const src of clipboardClips) {
          const cp = JSON.parse(JSON.stringify(src));
          cp.id = uid("clip");
          const off = snapMs(playheadMs) - baseT;
          cp.start_ms = Math.max(0, src.start_ms + off);
          cp.end_ms = Math.min(project.duration_ms, src.end_ms + off);
          if (cp.end_ms > cp.start_ms + 30) { project.clips.push(cp); ids.push(cp.id); }
        }
        selectedClipIds = new Set(ids);
        syncHotProject(true, true);
        renderInspector();
      } else if (e.key === "Delete" || e.key === "Backspace") { e.preventDefault(); deleteSelectedClips(); }
      else if (e.key.toLowerCase() === "s" && !e.ctrlKey && !e.metaKey) { e.preventDefault(); splitSelectedAtPlayhead(); }
      else if (e.key.toLowerCase() === "m") { e.preventDefault(); document.getElementById("btnSeqAddMarker")?.click(); }
      else if (e.key === "Home") { e.preventDefault(); sendScrub(0, true); }
    });
  }

  window.seqVpPreset = function (preset) {
    viewport?.setViewPreset(preset);
  };

  window.onSequencerStatusTick = function (st) {
    if (!st || !st.sequencer) return;
    if (performance.now() < _statusGuardUntil) return;
    const srvActive = !!st.sequencer.active;
    const srvPaused = !!(srvActive && st.sequencer.paused);
    const srvPlaying = !!(srvActive && !srvPaused);

    isPausedInSession = srvPaused;
    if (isPlaying && !srvPlaying) {
      isPlaying = false;
      playheadMs = st.sequencer.pos_ms ?? playheadMs;
      syncPlayBtn();
      updateTimecodeUi();
    } else if (!isPlaying && srvPlaying) {
      isPlaying = true;
      playAnchorMs = st.sequencer.pos_ms || 0;
      playAnchorPerf = performance.now();
      syncPlayBtn();
    } else if (isPlaying && srvPlaying && Math.abs((st.sequencer.pos_ms || 0) - playheadMs) > 250) {
      playAnchorMs = st.sequencer.pos_ms || 0;
      playAnchorPerf = performance.now();
    }
  };

  window.onSequencerTabChange = function (active) {
    seqActive = !!active;
    if (seqActive) {
      bootSequencer().then(() => {
        viewport?.start();
        startTimelineLoop();
        window.TetraWS?.setPreviewSubscribed(true);
      });
    } else {
      viewport?.stop();
      window.TetraWS?.setPreviewSubscribed(false);
      // If user leaves Sequencer while paused, cleanly exit paused hold so ambient lights resume
      if (!isPlaying && isPausedInSession && window.TetraWS?.connected) {
        isPausedInSession = false;
        window.TetraWS.call("seq.stop", { keep_pos: true }).catch(() => {});
      }
    }
  };

  // =========================================================================
  // xLights Import Studio (Sequences · Models & Groups · Effect Mapping Rules)
  // =========================================================================
  let xlBound = false;
  let xlRulesDraft = [];
  let xlEffectsCatalog = [];
  let xlSeqSession = null;    // { upload_id, preview, targets, media_files, modelMappings, effectOverrides }
  let xlModelsSession = null; // { upload_id, preview, targets, modelMappings }

  function _xlTargetOptionsHtml(targets, selectedId, includeVirtual = false) {
    const opts = [
      `<option value="skip" ${!selectedId || selectedId === "skip" ? "selected" : ""}>— Skip —</option>`,
    ];
    if (includeVirtual) {
      opts.push(
        `<option value="create_virtual" ${selectedId === "create_virtual" ? "selected" : ""}>+ Create Virtual Controller</option>`
      );
    }
    for (const t of targets || []) {
      const kindTag = t.kind === "all" ? "Master" : t.kind === "group" ? "Group" : t.kind === "hue" ? "Hue" : t.kind === "zone" ? "Zone" : "Strip";
      const sel = selectedId === t.id ? "selected" : "";
      opts.push(`<option value="${esc(t.id)}" ${sel}>[${kindTag}] ${esc(t.name)} (${t.led_count})</option>`);
    }
    return opts.join("");
  }

  function _xlEffectOptionsHtml(selectedId) {
    const list = xlEffectsCatalog.length ? xlEffectsCatalog : (catalog.effects || []);
    const opts = [
      `<option value="skip" ${selectedId === "skip" ? "selected" : ""}>— Skip Effect —</option>`,
    ];
    for (const e of list) {
      const sel = selectedId === e.id ? "selected" : "";
      opts.push(`<option value="${esc(e.id)}" ${sel}>${esc(e.name)} (${esc(e.category || "Core")})</option>`);
    }
    return opts.join("");
  }

  function setXlImportTab(tabName) {
    document.querySelectorAll("#xlImportTabs .pill").forEach((b) => {
      b.classList.toggle("active", b.dataset.xlTab === tabName);
    });
    document.getElementById("xlPaneSequence")?.classList.toggle("hidden", tabName !== "sequence");
    document.getElementById("xlPaneModels")?.classList.toggle("hidden", tabName !== "models");
    document.getElementById("xlPaneRules")?.classList.toggle("hidden", tabName !== "rules");
    if (tabName === "rules") loadXlRules();
    if (tabName === "models") loadXlSavedRegistry();
  }

  async function loadXlRules() {
    try {
      const res = await api("/api/sequencer/xlights/rules");
      xlRulesDraft = (res.rules || []).map((r) => ({ ...r }));
      if (res.effects && res.effects.length) xlEffectsCatalog = res.effects;
      renderXlRulesList();
    } catch (err) {
      toast("Failed to load import rules: " + err.message);
    }
  }

  function renderXlRulesList() {
    const wrap = document.getElementById("xlRulesList");
    if (!wrap) return;
    const q = (document.getElementById("xlRulesSearch")?.value || "").trim().toLowerCase();
    const rows = xlRulesDraft
      .map((r, idx) => ({ r, idx }))
      .filter(({ r }) => {
        if (!q) return true;
        return (
          (r.xlights_effect || "").toLowerCase().includes(q) ||
          (r.target_effect || "").toLowerCase().includes(q) ||
          (r.notes || "").toLowerCase().includes(q)
        );
      });

    if (!rows.length) {
      wrap.innerHTML = `<div class="muted" style="padding:12px;">No rules match "${esc(q)}". Click <strong>+ Add Custom Rule</strong> to create one.</div>`;
      return;
    }

    wrap.innerHTML = rows
      .map(({ r, idx }) => {
        const isWild = r.xlights_effect === "*";
        const pmCount = (r.param_mappings || []).length;
        const nameCtrl = r.builtin
          ? `<span class="xl-row-title" title="${esc(r.notes || "")}">${isWild ? "* (Fallback)" : esc(r.xlights_effect)}${pmCount ? ` <span class="badge" style="font-size:0.65rem; padding:0 5px;">${pmCount}p</span>` : ""}</span>`
          : `<input type="text" value="${esc(r.xlights_effect)}" placeholder="xLights Effect" onchange="xlUpdateRuleField(${idx}, 'xlights_effect', this.value)" />`;
        const delBtn = isWild
          ? `<span></span>`
          : `<button type="button" class="effect-clear-btn" title="Remove rule" onclick="xlRemoveRule(${idx})">&times;</button>`;
        return `
          <div class="xl-rule-row" style="${r.enabled === false ? "opacity:0.5;" : ""}">
            <input type="checkbox" ${r.enabled !== false ? "checked" : ""} onchange="xlUpdateRuleField(${idx}, 'enabled', this.checked)" title="Enable rule" />
            <div style="min-width:0;">${nameCtrl}</div>
            <span class="muted" style="text-align:center;">&rarr;</span>
            <select onchange="xlUpdateRuleField(${idx}, 'target_effect', this.value)">
              ${_xlEffectOptionsHtml(r.target_effect)}
            </select>
            <input type="text" class="xl-rule-notes" value="${esc(r.notes || "")}" placeholder="Notes" onchange="xlUpdateRuleField(${idx}, 'notes', this.value)" />
            ${delBtn}
          </div>`;
      })
      .join("");
  }

  window.xlUpdateRuleField = function (idx, field, val) {
    if (!xlRulesDraft[idx]) return;
    xlRulesDraft[idx][field] = val;
    if (field === "enabled") renderXlRulesList();
  };

  window.xlRemoveRule = function (idx) {
    xlRulesDraft.splice(idx, 1);
    renderXlRulesList();
  };

  async function loadXlSavedRegistry() {
    const box = document.getElementById("xlSavedRegistryBox");
    if (!box) return;
    try {
      const res = await api("/api/sequencer/xlights/models");
      const reg = res.registry || { models: [], groups: [] };
      const mCnt = (reg.models || []).length;
      const gCnt = (reg.groups || []).length;
      if (!mCnt && !gCnt) {
        box.innerHTML = `<div class="muted" style="font-size:0.78rem;">No xLights models imported yet. Upload <code>xlights_rgbeffects.xml</code> or <code>.xmodel</code> above to auto-map models, groups, submodels, and 3D coordinates.</div>`;
        return;
      }
      const preview = (reg.models || []).slice(0, 12).map((m) =>
        `<span class="badge ${m.mapped_target_id ? "badge-ok" : ""}">${esc(m.name)} (${m.node_count})</span>`
      ).join(" ");
      box.innerHTML = `
        <div class="sec-hw-note">
          <strong>Saved xLights Model Registry:</strong> ${mCnt} model(s), ${gCnt} group(s) remembered for automatic <code>.xsq</code> track matching.
          <div style="margin-top:6px; display:flex; flex-wrap:wrap; gap:5px;">${preview}${mCnt > 12 ? `<span class="badge">+${mCnt - 12} more</span>` : ""}</div>
        </div>`;
    } catch {
      // ignore
    }
  }

  function renderXlSeqPreview() {
    const area = document.getElementById("xlSeqPreviewArea");
    if (!area || !xlSeqSession) return;
    const p = xlSeqSession.preview;
    area.classList.remove("hidden");

    const durSec = ((p.duration_ms || 0) / 1000).toFixed(1);
    document.getElementById("xlSeqSummaryBar").innerHTML = `
      <span class="badge badge-ok">${p.total_clips} clips</span>
      <span class="badge">${(p.model_tracks || []).length} model tracks</span>
      <span class="badge">${(p.effects || []).length} effect types</span>
      <span class="badge">${p.palette_count} palettes</span>
      <span class="badge">${durSec}s · ${esc(p.timing_raw || `${p.fps} Hz`)}</span>
      ${p.media_basename ? `<span class="muted">Media: <code>${esc(p.media_basename)}</code></span>` : ""}
    `;

    document.getElementById("xlSeqProjName").value = p.name || "Imported xLights Sequence";
    const fpsSel = document.getElementById("xlSeqTargetFps");
    if (fpsSel) {
      fpsSel.value = p.fps >= 80 ? "100" : p.fps >= 50 ? "60" : p.fps >= 30 ? "40" : "20";
    }

    const mediaSel = document.getElementById("xlSeqMediaSelect");
    if (mediaSel) {
      const mFiles = xlSeqSession.media_files || [];
      mediaSel.innerHTML =
        `<option value="">— None (or bundled) —</option>` +
        mFiles.map((fn) => `<option value="${esc(fn)}" ${fn === p.matched_media_file ? "selected" : ""}>${esc(fn)}</option>`).join("");
    }

    const bMedia = p.bundled_media_files || [];
    document.getElementById("xlSeqImportMediaWrap")?.classList.toggle("hidden", !bMedia.length);
    if (bMedia.length) {
      const lbl = document.getElementById("xlSeqImportBundledMediaLbl");
      if (lbl) lbl.textContent = `Import bundled media (${bMedia[0]}) into TetraManager`;
    }
    document.getElementById("xlSeqImportModelsWrap")?.classList.toggle("hidden", !p.has_bundled_models);
    if (p.has_bundled_models) {
      const lbl = document.getElementById("xlSeqImportBundledModelsLbl");
      if (lbl) lbl.textContent = `Import bundled models (${p.bundled_models_count}) & groups (${p.bundled_groups_count}) first`;
    }

    // Model & Track mapping table
    const mWrap = document.getElementById("xlSeqModelsTable");
    if (mWrap) {
      mWrap.innerHTML = (p.model_tracks || []).length
        ? p.model_tracks.map((mt) => {
            const cur = xlSeqSession.modelMappings[mt.model_name] ?? mt.suggested_target_id ?? "";
            const badgeCls = cur && cur !== "skip" ? "badge-ok" : "badge-warn";
            const reasonLbl = mt.match_reason === "unmatched" ? "Unmatched" : mt.match_reason;
            return `
              <div class="xl-row">
                <div class="xl-row-main">
                  <span class="xl-row-title">${esc(mt.model_name)}</span>
                  <span class="xl-row-sub">${mt.clip_count} clips · ${mt.layer_count} layer(s) · <span class="badge ${badgeCls}" style="font-size:0.64rem; padding:0 5px;">${esc(reasonLbl)}</span></span>
                </div>
                <select data-xl-model="${esc(mt.model_name)}" onchange="xlSetSeqModelMap(this.dataset.xlModel, this.value)">
                  ${_xlTargetOptionsHtml(xlSeqSession.targets, cur, false)}
                </select>
              </div>`;
          }).join("")
        : `<div class="muted" style="padding:10px;">No model effect tracks found in this sequence.</div>`;
    }

    // Effect mapping preview table with live per-effect overrides
    const eWrap = document.getElementById("xlSeqEffectsTable");
    if (eWrap) {
      eWrap.innerHTML = (p.effects || []).length
        ? p.effects.map((ef) => {
            const cur = xlSeqSession.effectOverrides[ef.xlights_effect] || ef.target_effect;
            const ruleTag = ef.is_wildcard ? `<span class="badge badge-warn" style="font-size:0.64rem; padding:0 5px;">wildcard *</span>` : `<span class="badge badge-ok" style="font-size:0.64rem; padding:0 5px;">rule</span>`;
            return `
              <div class="xl-row">
                <div class="xl-row-main">
                  <span class="xl-row-title">${esc(ef.xlights_effect)} <span class="muted" style="font-weight:400;">(${ef.clip_count})</span></span>
                  <span class="xl-row-sub">${ruleTag} ${esc(ef.notes || "")}</span>
                </div>
                <select data-xl-fx="${esc(ef.xlights_effect)}" onchange="xlSetSeqEffectOverride(this.dataset.xlFx, this.value)">
                  ${_xlEffectOptionsHtml(cur)}
                </select>
              </div>`;
          }).join("")
        : `<div class="muted" style="padding:10px;">No effects found in this sequence.</div>`;
    }

    // Timing tracks checkboxes
    const tWrap = document.getElementById("xlSeqTimingsWrap");
    const tList = document.getElementById("xlSeqTimingsList");
    const timings = p.timing_tracks || [];
    if (tWrap && tList) {
      tWrap.classList.toggle("hidden", !timings.length);
      tList.innerHTML = timings.map((tt) => `
        <label class="checkbox-row" style="background:var(--panel-deep); border:1px solid var(--border); padding:4px 9px; border-radius:7px;">
          <input type="checkbox" class="xl-timing-chk" value="${esc(tt.name)}" ${tt.count <= 300 ? "checked" : ""} />
          <span>${esc(tt.name)} <span class="muted">(${tt.count})</span></span>
        </label>
      `).join("");
    }
  }

  window.xlSetSeqModelMap = function (modelName, targetId) {
    if (xlSeqSession) xlSeqSession.modelMappings[modelName] = targetId;
  };

  window.xlSetSeqEffectOverride = function (fxName, targetEffect) {
    if (xlSeqSession) xlSeqSession.effectOverrides[fxName] = targetEffect;
  };

  function renderXlModelsPreview() {
    const area = document.getElementById("xlModelsPreviewArea");
    if (!area || !xlModelsSession) return;
    const p = xlModelsSession.preview;
    area.classList.remove("hidden");
    const subCnt = (p.models || []).reduce((acc, m) => acc + (m.submodels ? m.submodels.length : 0), 0);
    document.getElementById("xlModelsSummaryBar").innerHTML = `
      <span class="badge badge-ok">${p.model_count} models</span>
      <span class="badge">${p.group_count} model groups</span>
      <span class="badge">${subCnt} submodels</span>
    `;

    const mWrap = document.getElementById("xlModelsTable");
    if (mWrap) {
      mWrap.innerHTML = (p.models || []).map((m) => {
        const cur = xlModelsSession.modelMappings[m.name] ?? m.suggested_target_id ?? "";
        const chStr = m.start_channel > 0 ? `ch ${m.start_channel}` : (m.start_channel_raw || "auto");
        const smStr = m.submodels && m.submodels.length ? ` · ${m.submodels.length} submodels` : "";
        return `
          <div class="xl-row">
            <div class="xl-row-main">
              <span class="xl-row-title">${esc(m.name)}</span>
              <span class="xl-row-sub">${esc(m.display_as)} · ${m.node_count} LEDs · ${esc(chStr)}${smStr}</span>
            </div>
            <select data-xl-model="${esc(m.name)}" onchange="xlSetModelImportMap(this.dataset.xlModel, this.value)">
              ${_xlTargetOptionsHtml(xlModelsSession.targets, cur, true)}
            </select>
          </div>`;
      }).join("") || `<div class="muted" style="padding:10px;">No models parsed.</div>`;
    }

    const gBox = document.getElementById("xlGroupsPreviewBox");
    if (gBox) {
      gBox.innerHTML = (p.groups || []).length
        ? `<div class="sec-hw-note"><strong>Model Groups (${p.groups.length}):</strong> ${p.groups.map((g) => `<span class="badge" style="margin:2px;">${esc(g.name)} (${(g.models || []).length})</span>`).join(" ")}</div>`
        : "";
    }
  }

  window.xlSetModelImportMap = function (modelName, targetId) {
    if (xlModelsSession) xlModelsSession.modelMappings[modelName] = targetId;
  };

  function bindXlightsImportModalOnce() {
    if (xlBound) return;
    xlBound = true;

    document.getElementById("btnSeqImportXlights")?.addEventListener("click", () => {
      window.openXlightsImportModal("sequence");
    });

    document.querySelectorAll("#xlImportTabs .pill").forEach((btn) => {
      btn.addEventListener("click", () => setXlImportTab(btn.dataset.xlTab));
    });

    document.getElementById("xlRulesSearch")?.addEventListener("input", () => renderXlRulesList());

    document.getElementById("btnXlAddRule")?.addEventListener("click", () => {
      const insertAt = Math.max(0, xlRulesDraft.findIndex((r) => r.xlights_effect === "*"));
      const newRule = {
        xlights_effect: "",
        target_effect: "bars",
        enabled: true,
        notes: "Custom mapping rule",
        default_params: {},
        param_mappings: [],
        blend_mode_override: "",
        builtin: false,
      };
      if (insertAt >= 0) xlRulesDraft.splice(insertAt, 0, newRule);
      else xlRulesDraft.push(newRule);
      const searchEl = document.getElementById("xlRulesSearch");
      if (searchEl) searchEl.value = "";
      renderXlRulesList();
      const wrap = document.getElementById("xlRulesList");
      if (wrap) wrap.scrollTop = wrap.scrollHeight;
    });

    document.getElementById("btnXlSaveRules")?.addEventListener("click", async () => {
      try {
        const res = await api("/api/sequencer/xlights/rules", {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ rules: xlRulesDraft }),
        });
        xlRulesDraft = res.rules || xlRulesDraft;
        renderXlRulesList();
        toast(`Saved ${xlRulesDraft.length} xLights import mapping rules!`);
      } catch (err) {
        toast("Save rules failed: " + err.message);
      }
    });

    document.getElementById("btnXlResetRules")?.addEventListener("click", async () => {
      if (!confirm("Reset all xLights import mapping rules back to built-in defaults?")) return;
      try {
        const res = await api("/api/sequencer/xlights/rules/reset", { method: "POST" });
        xlRulesDraft = res.rules || [];
        renderXlRulesList();
        toast(`Reset to ${xlRulesDraft.length} default xLights rules`);
      } catch (err) {
        toast("Reset rules failed: " + err.message);
      }
    });

    // Step 1: Analyze & Preview Sequence (.xsq / .zip)
    document.getElementById("btnXlSeqPreview")?.addEventListener("click", async () => {
      const f = document.getElementById("xlSeqFileInput")?.files?.[0];
      if (!f) return toast("Select an xLights .xsq, .xml, or .zip/.xsqz file first");
      const mf = document.getElementById("xlSeqModelsFileInput")?.files?.[0];
      const fd = new FormData();
      fd.append("file", f);
      if (mf) fd.append("models_file", mf);
      const btn = document.getElementById("btnXlSeqPreview");
      if (btn) btn.disabled = true;
      try {
        const res = await api("/api/sequencer/xlights/sequence/preview", { method: "POST", body: fd });
        if (res.effects && res.effects.length) xlEffectsCatalog = res.effects;
        const modelMappings = {};
        for (const mt of res.preview.model_tracks || []) {
          modelMappings[mt.model_name] = mt.suggested_target_id || "skip";
        }
        xlSeqSession = {
          upload_id: res.upload_id,
          preview: res.preview,
          targets: res.targets || [],
          media_files: res.media_files || [],
          modelMappings,
          effectOverrides: {},
        };
        renderXlSeqPreview();
        toast(`Analyzed "${res.preview.name}" (${res.preview.total_clips} clips)`);
      } catch (err) {
        toast("Preview failed: " + err.message);
      } finally {
        if (btn) btn.disabled = false;
      }
    });

    // Step 2: Commit Sequence Import
    document.getElementById("btnXlSeqCommit")?.addEventListener("click", async () => {
      if (!xlSeqSession) return;
      const btn = document.getElementById("btnXlSeqCommit");
      if (btn) btn.disabled = true;
      const timingTracks = Array.from(document.querySelectorAll(".xl-timing-chk:checked")).map((el) => el.value);
      try {
        const res = await api("/api/sequencer/xlights/sequence/import", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            upload_id: xlSeqSession.upload_id,
            project_name: document.getElementById("xlSeqProjName")?.value?.trim() || xlSeqSession.preview.name,
            target_fps: +(document.getElementById("xlSeqTargetFps")?.value || 60),
            media_file: document.getElementById("xlSeqMediaSelect")?.value || null,
            import_bundled_media: !!document.getElementById("xlSeqImportBundledMedia")?.checked,
            import_bundled_models: !!document.getElementById("xlSeqImportBundledModels")?.checked,
            model_mappings: xlSeqSession.modelMappings,
            effect_overrides: xlSeqSession.effectOverrides,
            save_overrides_to_rules: !!document.getElementById("xlSeqSaveOverrides")?.checked,
            import_timing_tracks: timingTracks,
          }),
        });
        closeModal("xlightsImportModal");
        if (typeof loadConfig === "function") loadConfig();
        if (typeof loadControllers === "function") loadControllers();
        if (typeof loadFiles === "function") loadFiles();

        const listRes = await api("/api/sequencer/projects");
        projectsList = listRes.projects || [];
        if (res.project && res.project.id) {
          // Ensure Sequencer tab is visible and open the imported project right away!
          const seqTabBtn = document.querySelector('.tab[data-tab="sequencer"]');
          if (seqTabBtn && !seqTabBtn.classList.contains("active")) {
            seqTabBtn.click();
          }
          await openProject(res.project.id);
        }
        const st = res.stats || {};
        toast(`Imported "${res.project?.name || "Sequence"}" — ${st.imported_clips || 0} clips across ${st.imported_tracks || 0} tracks!`);
      } catch (err) {
        toast("Import failed: " + err.message);
      } finally {
        if (btn) btn.disabled = false;
      }
    });

    // Step 1: Inspect Models (xlights_rgbeffects.xml / .xmodel / .zip)
    document.getElementById("btnXlModelsPreview")?.addEventListener("click", async () => {
      const f = document.getElementById("xlModelsFileInput")?.files?.[0];
      if (!f) return toast("Select xlights_rgbeffects.xml, .xmodel, or a .zip/.xsqz file first");
      const fd = new FormData();
      fd.append("file", f);
      const btn = document.getElementById("btnXlModelsPreview");
      if (btn) btn.disabled = true;
      try {
        const res = await api("/api/sequencer/xlights/models/preview", { method: "POST", body: fd });
        const modelMappings = {};
        for (const m of res.preview.models || []) {
          modelMappings[m.name] = m.suggested_target_id || "";
        }
        xlModelsSession = {
          upload_id: res.upload_id,
          preview: res.preview,
          targets: res.targets || [],
          modelMappings,
        };
        renderXlModelsPreview();
        toast(`Found ${res.preview.model_count} models and ${res.preview.group_count} groups`);
      } catch (err) {
        toast("Inspect models failed: " + err.message);
      } finally {
        if (btn) btn.disabled = false;
      }
    });

    // Step 2: Commit Models & Groups Import
    document.getElementById("btnXlModelsCommit")?.addEventListener("click", async () => {
      if (!xlModelsSession) return;
      const btn = document.getElementById("btnXlModelsCommit");
      if (btn) btn.disabled = true;
      try {
        const res = await api("/api/sequencer/xlights/models/import", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            upload_id: xlModelsSession.upload_id,
            model_mappings: xlModelsSession.modelMappings,
            create_groups: !!document.getElementById("xlModCreateGroups")?.checked,
            import_submodels_as_zones: !!document.getElementById("xlModSubZones")?.checked,
            import_3d_positions: !!document.getElementById("xlModImport3D")?.checked,
            create_virtual_for_unmatched: !!document.getElementById("xlModCreateVirtual")?.checked,
          }),
        });
        if (res.layout) {
          catalog.layout = res.layout;
          viewport?.setLayout(res.layout);
          updateProjectBadges();
        }
        if (typeof loadConfig === "function") loadConfig();
        if (typeof loadControllers === "function") loadControllers();
        await loadXlSavedRegistry();
        toast(
          `Imported ${res.models_imported || 0} models (${res.groups_created || 0} groups, ${res.zones_created || 0} zones, ${res.spatial_3d_models_updated || 0} 3D maps)!`
        );
      } catch (err) {
        toast("Model import failed: " + err.message);
      } finally {
        if (btn) btn.disabled = false;
      }
    });
  }

  window.openXlightsImportModal = async function (initialTab = "sequence") {
    bindXlightsImportModalOnce();
    if (!xlEffectsCatalog.length) {
      try {
        const r = await api("/api/sequencer/xlights/rules");
        xlRulesDraft = (r.rules || []).map((x) => ({ ...x }));
        xlEffectsCatalog = r.effects || [];
      } catch {}
    }
    setXlImportTab(initialTab || "sequence");
    document.getElementById("xlightsImportModal")?.classList.remove("hidden");
  };

  // Bind toolbar button eagerly as soon as DOM is ready
  function bindAiJobLiveListener() {
    if (!window.TetraWS) return;
    window.TetraWS.on("ai_job_completed", (ev) => {
      if (!ev || ev.kind !== "sequencer_clip" || !ev.result || !project) return;
      const pend = pendingSeqAiJobs.get(ev.job_id);
      if (!pend) return;
      const expectedPid = pend.projectId || ev.target_ref?.project_id || "";
      if (expectedPid && project.id && expectedPid !== project.id) return;
      const targetClipId = pend.clipId || ev.target_ref?.clip_id;
      if (!targetClipId) return;
      const clip = (project.clips || []).find((c) => c.id === targetClipId);
      pendingSeqAiJobs.delete(ev.job_id);
      if (!clip) return;
      applyAiGenerationResultToClip(clip, ev.result, pend.prompt || clip.ai_prompt || "");
    });
    window.TetraWS.on("state_changed", async ({ scope } = {}) => {
      if (scope === "custom_effects" && seqBooted) {
        await window.refreshSequencerCatalog?.();
      }
    });
  }

  window.refreshSequencerCatalog = async function () {
    if (!seqBooted) return;
    try {
      const cat = await api("/api/sequencer/catalog");
      catalog = cat;
      renderEffectLibrary();
      renderInspector();
    } catch {}
  };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", () => {
      bindXlightsImportModalOnce();
      bindAiJobLiveListener();
    });
  } else {
    bindXlightsImportModalOnce();
    bindAiJobLiveListener();
  }
})();
