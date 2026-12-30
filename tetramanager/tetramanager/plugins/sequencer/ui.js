/* Browser Sequencer & 3D Spatial Mapper Plugin UI (loaded dynamically when sequencer plugin is enabled) */
(function () {
  const host = window.TetraPlugins;
  if (!host) return;

  let seqSection = null;
  let mapSection = null;
  let modalNodes = [];
  let parkedFragment = null;
  let assetsLoaded = false;

  const SEQUENCER_PANEL_HTML = `
      <!-- Top Studio Transport & Project Toolbar -->
      <div class="seq-toolbar">
        <div class="seq-toolbar-group">
          <select id="seqProjectSelect" style="width:200px; padding:5px 9px;"></select>
          <button type="button" id="btnSeqNew" class="btn btn-primary btn-sm">+ New</button>
          <button type="button" id="btnSeqImportXlights" class="btn btn-sm" style="border-color:rgba(56,228,255,0.45); color:var(--cyan);" title="Import xLights .xsq/.zip sequences, rgbeffects/.xmodel models &amp; edit mapping rules">Import xLights</button>
          <button type="button" id="btnSeqSettings" class="btn btn-sm">Project</button>
          <button type="button" id="btnSeqSave" class="btn btn-sm">Save</button>
          <button type="button" id="btnSeqBake" class="btn btn-sm" style="border-color:rgba(245,185,91,0.45); color:var(--accent);">Bake .fseq</button>
          <label class="btn btn-sm" title="Upload stem2xlights JSON cues for stem-reactive AI shaders & timeline markers">
            + Stems JSON
            <input id="seqStemsInput" type="file" accept=".json" hidden />
          </label>
        </div>

        <div class="seq-toolbar-group">
          <button type="button" id="btnSeqRewind" class="btn btn-sm" title="Jump to start (Home)">&#9198;</button>
          <button type="button" id="btnSeqPlay" class="btn btn-primary btn-sm" title="Play / Pause on Pi (Space)">&#9654; Play</button>
          <button type="button" id="btnSeqStop" class="btn btn-sm" title="Stop">&#9632;</button>
          <button type="button" id="btnSeqLoop" class="btn btn-sm" title="Toggle Loop">&#128257;</button>
          <div id="seqTimecode" class="seq-timecode">00:00.000</div>
          <span id="seqBpmBadge" class="badge">120 BPM &middot; 60 Hz</span>
        </div>

        <div class="seq-toolbar-group">
          <button type="button" id="btnSeqLiveOut" class="seq-live-pill on" title="Stream edits & playback directly to live ESP32s & Hue on the Pi">
            <span class="dot"></span><span>Live Room Output</span>
          </button>
          <button type="button" id="btnSeqUndo" class="btn btn-sm" title="Undo (Ctrl+Z)">&#8630;</button>
          <button type="button" id="btnSeqRedo" class="btn btn-sm" title="Redo (Ctrl+Y)">&#8631;</button>
        </div>
      </div>

      <!-- Bake progress bar (hidden unless baking) -->
      <div id="seqBakeProgressWrap" class="card hidden" style="margin-bottom:10px; padding:10px 14px;">
        <div class="section-head" style="margin-bottom:6px;">
          <strong id="seqBakeProgressLabel" style="font-size:0.84rem;">Baking .fseq...</strong>
          <span id="seqBakeProgressPct" class="mono-code">0%</span>
        </div>
        <div class="prog-bar-track"><div id="seqBakeProgressFill" class="prog-bar-fill"></div></div>
      </div>

      <!-- 3-Pane Studio Top: Effect Library | Live 3D Room Viewport | Multi-Tab Inspector -->
      <div class="seq-studio-top">
        <div class="seq-pane">
          <div class="seq-pane-head">
            <span>Effects Library</span>
            <span class="muted" style="font-size:0.7rem;">Drag or Click</span>
          </div>
          <div class="seq-pane-body">
            <div id="seqEffCategories" class="eff-cat-tabs"></div>
            <div id="seqEffLibrary" class="eff-lib-grid"></div>
          </div>
        </div>

        <div class="seq-pane">
          <div class="seq-pane-head">
            <span>3D Room Preview <span id="seqMapStatusBadge" class="badge" style="margin-left:5px;">AUTO</span></span>
            <div class="btn-row" style="gap:4px;">
              <button type="button" class="vp-chip" onclick="seqVpPreset('iso')">Iso</button>
              <button type="button" class="vp-chip" onclick="seqVpPreset('front')">Front</button>
              <button type="button" class="vp-chip" onclick="seqVpPreset('top')">Top</button>
              <button type="button" class="vp-chip" onclick="seqVpPreset('side')">Side</button>
              <button type="button" class="vp-chip" onclick="seqVpPreset('orbit')">Orbit</button>
            </div>
          </div>
          <div class="viewport-wrap">
            <canvas id="seqViewportCanvas"></canvas>
            <div class="viewport-hud">
              <span id="seqVpStats" class="vp-chip" style="pointer-events:none;">0 LEDs</span>
            </div>
          </div>
        </div>

        <div class="seq-pane seq-inspector-pane">
          <div class="seq-pane-head">
            <span id="seqInspTitle">Clip Inspector</span>
            <div class="btn-row" style="gap:4px;">
              <button type="button" id="btnSeqDupModal" class="btn btn-sm" title="Modern Duplication Studio (Ctrl+D)">Duplicate</button>
              <button type="button" id="btnSeqDeleteClip" class="btn btn-danger btn-sm" title="Delete selected clips (Del)">Del</button>
            </div>
          </div>
          <div class="insp-tabs" id="seqInspTabs">
            <button type="button" class="insp-tab active" data-itab="effect">Effect</button>
            <button type="button" class="insp-tab" data-itab="palette">Palette</button>
            <button type="button" class="insp-tab" data-itab="layer">Layer</button>
            <button type="button" class="insp-tab ai-tab" data-itab="ai">AI Shader</button>
          </div>
          <div id="seqInspBody" class="seq-pane-body">
            <div class="muted">Select a clip on the timeline — or drag an effect from the left library onto any track layer.</div>
          </div>
        </div>
      </div>

      <!-- Bottom Full-Width Modern Multi-Track / Multi-Layer Timeline -->
      <div class="seq-timeline-shell">
        <div class="seq-tl-bar">
          <div class="seq-toolbar-group">
            <button type="button" id="btnSeqAddTrack" class="btn btn-sm">+ Track</button>
            <button type="button" id="btnSeqAddMarker" class="btn btn-sm" title="Add timing/section marker at playhead (M)">+ Marker</button>
            <button type="button" id="btnSeqSplit" class="btn btn-sm" title="Split selected clips at playhead (S)">Split</button>
            <button type="button" id="btnSeqQuickDup" class="btn btn-sm" title="Duplicate selected clip(s) cleanly (Ctrl+D)">+ Dup (Ctrl+D)</button>
            <label style="flex-direction:row; align-items:center; gap:5px; font-size:0.76rem;">
              <span>Snap</span>
              <select id="seqSnapSelect" style="width:auto; padding:3px 7px; font-size:0.75rem;">
                <option value="beat">Beat</option>
                <option value="half_beat">1/2 Beat</option>
                <option value="quarter_beat">1/4 Beat</option>
                <option value="eighth_beat">1/8 Beat</option>
                <option value="sixteenth_beat">1/16 Beat</option>
                <option value="bar">Bar (4 Beats)</option>
                <option value="100ms">100 ms</option>
                <option value="10ms">10 ms</option>
                <option value="1ms">1 ms</option>
                <option value="frame">Exact Frame</option>
                <option value="off">Free (Sub-ms)</option>
              </select>
            </label>
          </div>
          <div class="seq-toolbar-group">
            <span class="muted" style="font-size:0.73rem;">Alt+Drag = Copy &middot; Wheel = Zoom &middot; Shift+Wheel = Scroll &middot; Space = Play</span>
            <button type="button" id="btnSeqZoomOut" class="btn btn-sm">&minus;</button>
            <button type="button" id="btnSeqZoomFit" class="btn btn-sm">Fit</button>
            <button type="button" id="btnSeqZoomIn" class="btn btn-sm">+</button>
          </div>
        </div>
        <div class="seq-tl-canvas-wrap">
          <canvas id="seqTimelineCanvas"></canvas>
        </div>
      </div>
  `;

  const MAPPER_PANEL_HTML = `
      <div class="section-head">
        <div>
          <h2>3D Room LED Mapper (Phone Video Photogrammetry)</h2>
          <p class="muted">Map the exact 3D <code>(X, Y, Z)</code> coordinate of every individual LED &amp; Hue bulb using a ~8-second Gray-code video from your phone.</p>
        </div>
        <div class="btn-row">
          <span id="mapperSummaryBadge" class="badge">NOT CALIBRATED</span>
          <button type="button" id="btnMapperReset" class="btn btn-danger btn-sm">Reset Map</button>
        </div>
      </div>

      <div class="mapper-grid">
        <div style="display:flex; flex-direction:column; gap:12px;">
          <div class="mapper-step-card">
            <div class="btn-row">
              <span class="step-num-badge">1</span>
              <strong style="font-size:0.9rem;">Run Live Gray-Code Pattern &amp; Film with Phone</strong>
            </div>
            <p class="muted">Hold your phone steady at Angle 1 (e.g. Front), hit Record, and start the calibration pattern (~3s per burst). With <strong>Auto-Repeat</strong> ON, bursts repeat rapidly so you can capture 2&ndash;4 angles (~60&deg; apart) in <strong>one continuous video</strong>!</p>
            <div class="form-grid-3">
              <label>
                <span>Bit Hold Speed (ms)</span>
                <input id="mapperSlotMs" type="number" min="60" max="500" step="10" value="110" />
              </label>
              <label>
                <span>Repeat Pause (ms)</span>
                <input id="mapperPauseMs" type="number" min="200" max="5000" step="100" value="800" />
              </label>
              <label>
                <span>Phone Lens HFOV (deg)</span>
                <input id="mapperFovDeg" type="number" min="35" max="115" step="1" value="68" />
              </label>
            </div>
            <label class="checkbox-row">
              <input id="mapperAutoRepeat" type="checkbox" checked />
              <span>Auto-repeat bursts continuously (brief dark gap between angles)</span>
            </label>
            <div class="btn-row">
              <button type="button" id="btnMapperStartCalib" class="btn btn-primary btn-sm">&#9654; Start Calibration Pattern</button>
              <button type="button" id="btnMapperStopCalib" class="btn btn-danger btn-sm hidden">&#9632; Stop Pattern</button>
            </div>
            <div id="mapperCalibLiveStatus" class="muted" style="font-size:0.76rem;"></div>
          </div>

          <div class="mapper-step-card">
            <div class="btn-row">
              <span class="step-num-badge">2</span>
              <strong style="font-size:0.9rem;">Upload Phone Video(s) &amp; Reconstruct 3D</strong>
            </div>
            <label id="mapperDropzone" class="video-dropzone">
              <div style="font-weight:600; font-size:0.86rem; color:var(--cyan);">Drop MP4 / MOV phone video(s) here or click to pick</div>
              <div class="muted" style="margin-top:3px;">1 walk-around video with multiple bursts, OR 2&ndash;4 separate angle videos for true 3D triangulation</div>
              <input id="mapperVideoInput" type="file" accept="video/*,.mp4,.mov,.mkv,.webm" multiple hidden />
            </label>
            <div id="mapperFilesList" class="muted" style="font-size:0.78rem;">No video selected yet.</div>
            <div class="btn-row">
              <button type="button" id="btnMapperReconstruct" class="btn btn-primary btn-sm" disabled>Reconstruct 3D LED Map</button>
            </div>
            <div id="mapperProgressWrap" class="hidden">
              <div class="section-head" style="margin-bottom:5px;">
                <span id="mapperProgressMsg" class="muted">Processing...</span>
                <strong id="mapperProgressPct" class="mono-code">0%</strong>
              </div>
              <div class="prog-bar-track"><div id="mapperProgressFill" class="prog-bar-fill"></div></div>
            </div>
          </div>

          <div class="mapper-step-card">
            <div class="btn-row">
              <span class="step-num-badge">3</span>
              <strong style="font-size:0.9rem;">Align &amp; Physically Verify LEDs</strong>
            </div>
            <p class="muted">Click any dot in the 3D viewer on the right to physically pulse that exact LED bright cyan in your room! Use quick alignment buttons if the room axis is tilted or mirrored.</p>
            <div class="btn-row">
              <button type="button" class="btn btn-sm" onclick="mapperTransform({rot_y_deg:90})">Rot Y +90&deg;</button>
              <button type="button" class="btn btn-sm" onclick="mapperTransform({rot_x_deg:90})">Tilt X +90&deg;</button>
              <button type="button" class="btn btn-sm" onclick="mapperTransform({rot_z_deg:90})">Roll Z +90&deg;</button>
              <button type="button" class="btn btn-sm" onclick="mapperTransform({flip_x:true})">Flip X</button>
              <button type="button" class="btn btn-sm" onclick="mapperTransform({flip_y:true})">Flip Y</button>
              <button type="button" class="btn btn-sm" onclick="mapperTransform({recenter:true})">Recenter</button>
            </div>
            <div id="mapperStatsBox" class="sec-kv-grid"></div>
          </div>
        </div>

        <div class="seq-pane" style="min-height:540px; max-height:760px;">
          <div class="seq-pane-head">
            <span>3D Calibrated Point Cloud</span>
            <div class="btn-row" style="gap:4px;">
              <button type="button" id="btnMapColStrip" class="vp-chip active" onclick="mapperColorMode('strip')">By Strip</button>
              <button type="button" id="btnMapColConf" class="vp-chip" onclick="mapperColorMode('confidence')">Confidence</button>
              <button type="button" class="vp-chip" onclick="mapperVpPreset('iso')">Iso</button>
              <button type="button" class="vp-chip" onclick="mapperVpPreset('front')">Front</button>
              <button type="button" class="vp-chip" onclick="mapperVpPreset('top')">Top</button>
              <button type="button" class="vp-chip" onclick="mapperVpPreset('orbit')">Orbit</button>
            </div>
          </div>
          <div class="viewport-wrap" style="min-height:480px;">
            <canvas id="mapperViewportCanvas"></canvas>
            <div class="viewport-hud">
              <span id="mapperSelectedLedHud" class="vp-chip" style="pointer-events:none;">Click any LED to blink it live in room</span>
            </div>
          </div>
        </div>
      </div>
  `;

  const SEQUENCER_MODALS_HTML = `
  <div id="seqProjectModal" class="modal hidden">
    <div class="modal-card">
      <div class="card-head">
        <h2 id="seqProjModalTitle">Sequence Project</h2>
        <button class="btn-icon" onclick="closeModal('seqProjectModal')">&times;</button>
      </div>
      <form id="seqProjectForm">
        <input type="hidden" id="seqProjId" />
        <div class="form-grid">
          <label>
            <span>Sequence Name</span>
            <input id="seqProjName" required placeholder="Midnight Laser Show" />
          </label>
          <div class="form-grid-2">
            <label>
              <span>Playback / Default Bake FPS</span>
              <select id="seqProjFps">
                <option value="200">200 Hz (5 ms &middot; Future Ultra-High)</option>
                <option value="125">125 Hz (8 ms)</option>
                <option value="100">100 Hz (10 ms &middot; xLights Pro)</option>
                <option value="60" selected>60 Hz (Silky Smooth &middot; Recommended)</option>
                <option value="50">50 Hz (Hue Sync Match)</option>
                <option value="40">40 Hz (Standard)</option>
              </select>
            </label>
            <label>
              <span>Duration (seconds)</span>
              <input id="seqProjDurSec" type="number" min="5" max="1800" step="1" value="60" />
            </label>
          </div>
          <label>
            <span>Synced Audio / HDMI Video (auto-analyzes waveform &amp; BPM!)</span>
            <select id="seqProjMedia"></select>
          </label>
          <div class="form-grid-2">
            <label>
              <span>BPM (auto-detected if media selected)</span>
              <input id="seqProjBpm" type="number" min="40" max="260" step="0.5" value="120" />
            </label>
            <label>
              <span>A/V Offset (ms)</span>
              <input id="seqProjAvOffset" type="number" min="-2000" max="2000" step="5" value="0" />
            </label>
          </div>
        </div>
        <div class="modal-footer">
          <button type="button" id="btnSeqDeleteProj" class="btn btn-danger hidden" style="margin-right:auto;">Delete Project</button>
          <button type="button" class="btn" onclick="closeModal('seqProjectModal')">Cancel</button>
          <button type="submit" class="btn btn-primary">Save Project</button>
        </div>
      </form>
    </div>
  </div>

  <div id="seqDuplicateModal" class="modal hidden">
    <div class="modal-card">
      <div class="card-head">
        <h2>Duplicate &amp; Array Studio</h2>
        <button class="btn-icon" onclick="closeModal('seqDuplicateModal')">&times;</button>
      </div>
      <form id="seqDuplicateForm">
        <div class="form-grid">
          <div class="form-grid-2">
            <label>
              <span>Copies to Create</span>
              <input id="dupCount" type="number" min="1" max="64" value="4" />
            </label>
            <label>
              <span>Spacing Mode</span>
              <select id="dupSpacingMode">
                <option value="contiguous">Back-to-Back (Contiguous)</option>
                <option value="beats">Every N Beats (BPM Synced)</option>
                <option value="ms">Fixed Step (ms)</option>
                <option value="fill">Fill Until End of Sequence</option>
              </select>
            </label>
          </div>
          <div class="form-grid-2">
            <label>
              <span>Beat / ms Interval</span>
              <input id="dupInterval" type="number" min="0.25" max="60000" step="0.25" value="4" />
            </label>
            <label>
              <span>Track Distribution</span>
              <select id="dupTrackMode">
                <option value="same">Same Track &amp; Layer</option>
                <option value="cascade_tracks">Stagger / Cascade Across Tracks</option>
                <option value="all_tracks">Mirror to All Tracks Simultaneously</option>
                <option value="alt_layer">Alternate Layers (0 &harr; 1)</option>
              </select>
            </label>
          </div>
          <label class="checkbox-row">
            <input id="dupShiftPalette" type="checkbox" />
            <span>Rotate active palette colors on each copy</span>
          </label>
          <label class="checkbox-row">
            <input id="dupAlternateReverse" type="checkbox" />
            <span>Alternate reverse spatial direction (ping-pong mirror)</span>
          </label>
        </div>
        <div class="modal-footer">
          <button type="button" class="btn" onclick="closeModal('seqDuplicateModal')">Cancel</button>
          <button type="submit" class="btn btn-primary">Create Copies</button>
        </div>
      </form>
    </div>
  </div>

  <div id="seqBakeModal" class="modal hidden">
    <div class="modal-card">
      <div class="card-head">
        <h2>Bake Sequence to .fseq Show</h2>
        <button class="btn-icon" onclick="closeModal('seqBakeModal')">&times;</button>
      </div>
      <form id="seqBakeForm">
        <div class="form-grid">
          <label>
            <span>Output .fseq Filename</span>
            <input id="bakeFilename" required placeholder="MyShow.fseq" />
          </label>
          <label>
            <span>Render Framerate (Sequence preserves exact sub-ms timings!)</span>
            <select id="bakeTargetFps">
              <option value="200">200 Hz (5 ms step)</option>
              <option value="125">125 Hz (8 ms step)</option>
              <option value="100">100 Hz (10 ms step)</option>
              <option value="60" selected>60 Hz (16.7 ms step)</option>
              <option value="50">50 Hz (20 ms step)</option>
              <option value="40">40 Hz (25 ms step)</option>
            </select>
          </label>
          <label class="checkbox-row">
            <input id="bakeCreateShow" type="checkbox" checked />
            <span>Create / Update playable Show in Shows &amp; Media tab</span>
          </label>
          <label>
            <span>Show Title</span>
            <input id="bakeShowName" placeholder="My Show" />
          </label>
        </div>
        <div class="modal-footer">
          <button type="button" class="btn" onclick="closeModal('seqBakeModal')">Cancel</button>
          <button type="submit" class="btn btn-primary">Bake &amp; Export</button>
        </div>
      </form>
    </div>
  </div>

  <div id="xlightsImportModal" class="modal hidden">
    <div class="modal-card modal-lg" style="max-width:920px;">
      <div class="card-head">
        <div>
          <h2>xLights Import Studio</h2>
          <div class="muted" style="margin-top:2px;">Import xLights sequences (<code>.xsq</code> / <code>.zip</code>), models &amp; groups (<code>xlights_rgbeffects.xml</code> / <code>.xmodel</code>), and customize effect mapping rules.</div>
        </div>
        <button type="button" class="btn-icon" onclick="closeModal('xlightsImportModal')">&times;</button>
      </div>

      <div class="mode-pills" id="xlImportTabs" style="margin-bottom:14px;">
        <button type="button" class="pill active" data-xl-tab="sequence">Sequence (.xsq / .zip)</button>
        <button type="button" class="pill" data-xl-tab="models">Models &amp; Groups (rgbeffects / .xmodel)</button>
        <button type="button" class="pill" data-xl-tab="rules">Effect Mapping Rules</button>
      </div>

      <div id="xlPaneSequence" class="xl-pane">
        <div class="xl-upload-bar">
          <label style="flex:1.4;">
            <span>xLights Sequence File (<code>.xsq</code>, <code>.xml</code>, or packaged <code>.zip</code>/<code>.xsqz</code>)</span>
            <input id="xlSeqFileInput" type="file" accept=".xsq,.xml,.zip,.xsqz" />
          </label>
          <label style="flex:1;">
            <span>Optional Companion <code>xlights_rgbeffects.xml</code></span>
            <input id="xlSeqModelsFileInput" type="file" accept=".xml,.xmodel" />
          </label>
          <button type="button" id="btnXlSeqPreview" class="btn btn-primary btn-sm" style="align-self:flex-end; height:34px;">Analyze &amp; Preview</button>
        </div>

        <div id="xlSeqPreviewArea" class="hidden" style="margin-top:12px;">
          <div id="xlSeqSummaryBar" class="xl-summary-bar"></div>
          <div class="form-grid-3" style="margin-top:10px;">
            <label>
              <span>Project Name</span>
              <input id="xlSeqProjName" type="text" placeholder="Imported Sequence" />
            </label>
            <label>
              <span>Target Sequencer FPS</span>
              <select id="xlSeqTargetFps">
                <option value="20">20 Hz (50 ms)</option>
                <option value="40">40 Hz (25 ms)</option>
                <option value="60" selected>60 Hz (Smooth High-FPS)</option>
                <option value="100">100 Hz (Ultra-Smooth)</option>
              </select>
            </label>
            <label>
              <span>Audio / Video Media Track</span>
              <select id="xlSeqMediaSelect"></select>
            </label>
          </div>

          <div id="xlSeqBundleOpts" class="btn-row" style="margin-top:8px; gap:16px;">
            <label id="xlSeqImportMediaWrap" class="checkbox-row hidden">
              <input id="xlSeqImportBundledMedia" type="checkbox" checked />
              <span id="xlSeqImportBundledMediaLbl">Import bundled audio/video from archive</span>
            </label>
            <label id="xlSeqImportModelsWrap" class="checkbox-row hidden">
              <input id="xlSeqImportBundledModels" type="checkbox" checked />
              <span id="xlSeqImportBundledModelsLbl">Import bundled xLights models &amp; groups first</span>
            </label>
          </div>

          <div class="xl-split-grid" style="margin-top:12px;">
            <div>
              <div class="xl-subhead">
                <strong>Model &amp; Track Mapping</strong>
                <span class="muted" style="font-size:0.74rem;">Map each xLights model to a TetraManager light or group</span>
              </div>
              <div id="xlSeqModelsTable" class="xl-table-scroll"></div>
            </div>
            <div>
              <div class="xl-subhead">
                <strong>Effect Mapping Preview</strong>
                <label class="checkbox-row" style="font-size:0.74rem;">
                  <input id="xlSeqSaveOverrides" type="checkbox" />
                  <span>Save overrides to Rules</span>
                </label>
              </div>
              <div id="xlSeqEffectsTable" class="xl-table-scroll"></div>
            </div>
          </div>

          <div id="xlSeqTimingsWrap" class="hidden" style="margin-top:10px;">
            <div class="xl-subhead">
              <strong>Timing Tracks &rarr; Timeline Markers</strong>
            </div>
            <div id="xlSeqTimingsList" class="btn-row" style="gap:10px; flex-wrap:wrap;"></div>
          </div>

          <div class="modal-footer" style="margin-top:14px;">
            <button type="button" class="btn" onclick="closeModal('xlightsImportModal')">Cancel</button>
            <button type="button" id="btnXlSeqCommit" class="btn btn-primary">Import Sequence into Studio</button>
          </div>
        </div>
      </div>

      <div id="xlPaneModels" class="xl-pane hidden">
        <div class="xl-upload-bar">
          <label style="flex:1;">
            <span>xLights Models File (<code>xlights_rgbeffects.xml</code>, <code>.xmodel</code>, or <code>.zip</code>/<code>.xsqz</code>)</span>
            <input id="xlModelsFileInput" type="file" accept=".xml,.xmodel,.zip,.xsqz" />
          </label>
          <button type="button" id="btnXlModelsPreview" class="btn btn-primary btn-sm" style="align-self:flex-end; height:34px;">Inspect Models</button>
        </div>

        <div id="xlModelsPreviewArea" class="hidden" style="margin-top:12px;">
          <div id="xlModelsSummaryBar" class="xl-summary-bar"></div>
          <div class="btn-row" style="margin:10px 0; gap:14px; flex-wrap:wrap;">
            <label class="checkbox-row">
              <input id="xlModCreateGroups" type="checkbox" checked />
              <span>Create/update Light Groups from <code>&lt;modelGroups&gt;</code></span>
            </label>
            <label class="checkbox-row">
              <input id="xlModSubZones" type="checkbox" checked />
              <span>Import <code>&lt;subModel&gt;</code> ranges as Strip Zones</span>
            </label>
            <label class="checkbox-row">
              <input id="xlModImport3D" type="checkbox" />
              <span>Import 3D layout positions into 3D Spatial Map</span>
            </label>
            <label class="checkbox-row">
              <input id="xlModCreateVirtual" type="checkbox" />
              <span>Create virtual controllers for unmatched models</span>
            </label>
          </div>

          <div id="xlModelsTable" class="xl-table-scroll" style="max-height:270px;"></div>
          <div id="xlGroupsPreviewBox" style="margin-top:10px;"></div>

          <div class="modal-footer" style="margin-top:12px;">
            <button type="button" class="btn" onclick="closeModal('xlightsImportModal')">Cancel</button>
            <button type="button" id="btnXlModelsCommit" class="btn btn-primary">Import Models &amp; Groups</button>
          </div>
        </div>

        <div id="xlSavedRegistryBox" style="margin-top:14px;"></div>
      </div>

      <div id="xlPaneRules" class="xl-pane hidden">
        <div class="btn-row" style="margin-bottom:10px; justify-content:space-between;">
          <input id="xlRulesSearch" type="text" placeholder="Filter xLights or TetraManager effect..." style="max-width:280px;" />
          <div class="btn-row">
            <button type="button" id="btnXlAddRule" class="btn btn-sm">+ Add Custom Rule</button>
            <button type="button" id="btnXlResetRules" class="btn btn-danger btn-sm">Reset Defaults</button>
            <button type="button" id="btnXlSaveRules" class="btn btn-primary btn-sm">Save Rules</button>
          </div>
        </div>
        <div id="xlRulesList" class="xl-table-scroll" style="max-height:420px;"></div>
        <div class="modal-footer" style="margin-top:12px;">
          <span class="muted" style="margin-right:auto; font-size:0.75rem;">Rules map xLights effects &amp; parameters onto TetraManager's 38 built-in high-FPS effects (wildcard <code>*</code> catches unknown effects).</span>
          <button type="button" class="btn" onclick="closeModal('xlightsImportModal')">Close</button>
        </div>
      </div>
    </div>
  </div>
  `;

  host.register({
    id: "sequencer",
    wsScopes: ["spatial"],
    topTabs: [
      { id: "sequencer", label: "Sequencer", wide: true, adminOnly: true },
      { id: "mapper", label: "3D Map", wide: true, adminOnly: true },
    ],

    async mount() {
      if (host.getAuthRole() === "guest") return;
      const panelSlot = document.getElementById("pluginTabPanelsSlot");
      const modalSlot = document.getElementById("pluginModalsSlot");

      if (panelSlot) {
        if (!seqSection) {
          seqSection = document.createElement("section");
          seqSection.id = "tab-sequencer";
          seqSection.className = "tab-panel";
          seqSection.innerHTML = SEQUENCER_PANEL_HTML;
        }
        if (!mapSection) {
          mapSection = document.createElement("section");
          mapSection.id = "tab-mapper";
          mapSection.className = "tab-panel";
          mapSection.innerHTML = MAPPER_PANEL_HTML;
        }
        if (seqSection.parentElement !== panelSlot) panelSlot.appendChild(seqSection);
        if (mapSection.parentElement !== panelSlot) panelSlot.appendChild(mapSection);
      }

      if (modalSlot) {
        if (!modalNodes.length) {
          const tmp = document.createElement("div");
          tmp.innerHTML = SEQUENCER_MODALS_HTML;
          modalNodes = Array.from(tmp.children);
        }
        for (const node of modalNodes) {
          if (node.parentElement !== modalSlot) modalSlot.appendChild(node);
        }
      }

      if (!assetsLoaded) {
        await host.loadAssetScriptOnce("/api/plugins/sequencer/assets/mapper3d_ui.js");
        await host.loadAssetScriptOnce("/api/plugins/sequencer/assets/sequencer_ui.js");
        assetsLoaded = true;
      }
    },

    unmount() {
      if (typeof window.onSequencerTabChange === "function") window.onSequencerTabChange(false);
      if (typeof window.onMapperTabChange === "function") window.onMapperTabChange(false);
      if (!parkedFragment) parkedFragment = document.createDocumentFragment();
      if (seqSection && seqSection.parentElement) {
        seqSection.classList.remove("active");
        parkedFragment.appendChild(seqSection);
      }
      if (mapSection && mapSection.parentElement) {
        mapSection.classList.remove("active");
        parkedFragment.appendChild(mapSection);
      }
      for (const node of modalNodes) {
        node.classList.add("hidden");
        if (node.parentElement) parkedFragment.appendChild(node);
      }
    },

    onTabChange(tabId) {
      if (typeof window.onSequencerTabChange === "function") window.onSequencerTabChange(tabId === "sequencer");
      if (typeof window.onMapperTabChange === "function") window.onMapperTabChange(tabId === "mapper");
    },

    onPluginsChanged() {
      window.refreshSequencerCatalog?.();
    },
  });
})();
