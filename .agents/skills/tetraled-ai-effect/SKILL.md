---
name: tetraled-ai-effect
description: >-
  Fulfill pending TetraLED AI Shader, Nested Multi-Effect Timeline, and Effect Studio jobs
  queued on the Raspberry Pi (192.168.0.53). Activate whenever the user pastes a trigger like
  "Fulfill TetraLED AI job job_xxxxxxxx" or asks to fulfill pending TetraLED AI jobs.
---

# TetraLED AI Effect & Shader Fulfillment Skill

This workspace skill connects an active Antigravity chat (or a `CreateConversation` session spawned by `tools/antigravity_relay.py`) directly to the Raspberry Pi TetraManager AI Job Queue.

## Workflow

1. **Fetch the pending job JSON** from the Pi (`192.168.0.53`) using `tools/tetraled_ai_job.py`:
   ```powershell
   python tools/tetraled_ai_job.py get <job_id>
   ```
   (Or run `python tools/tetraled_ai_job.py list --status pending` if no `job_id` was specified.)

2. **Inspect the complete job context**:
   - `prompt`: User's creative lighting description.
   - `mode`: `"single_shader"` | `"multi_effect"` | `"studio_effect"`.
   - `context`: Full song BPM, beats, onsets, stem cues, 16×9 video storyboard (`video_summary`), calibrated 3D room model bounding boxes (`room_models`), overlapping timeline clips, active palette, existing shader/children, and `preserved_user_tweaks`!
   - **IMPORTANT:** If `preserved_user_tweaks` is present, respect user-edited slider values and child `start_ms`/`end_ms` boundaries for matching `ai_child_key`s.

3. **Author high-FPS (60–120 Hz) vectorized AST-safe Python/NumPy shaders**:
   - Prioritize continuous floating-point motion (`smoothstep`, `smootherstep`, `exp(-d**2)`), never choppy integer stepping unless hard strobes are explicitly requested.
   - Sandbox rules: NO imports, NO `while` loops, NO dunder attributes, NO file/network/eval calls, `range()` <= 64, array allocations <= 4096.
   - Define `def shade(ctx):` returning `(N, 3)` float32 NumPy array or `(r, g, b)` tuple in `[0.0, 1.0]`.
   - Available total-context keys in `ctx`:
     - Geometry & Models: `x, y, z, u, v, r, theta, phi, idx, count, is_hue, led_model_idx, models`
     - Timing: `t, local_t, dt, progress, duration, frame, fps`
     - Audio & Stems: `has_audio, bpm, beat, beat_phase, beat_pulse, bar_phase, bass, mid, high, rms, onset, centroid, fft_bands, stem(name)`
     - Video: `has_video, video_sample(u, v), video_luma, video_dom_rgb, video_motion, video_edge_rgb(side)`
     - Layers & State: `palette(v, cyclic=True), colors, prev_rgb, last_rgb, state` (bounded <=64 KB persistent dict), `p` (user sliders dict).

4. **Output JSON matching the job's `mode`**:
   - **`single_shader`**: `{"summary": "...", "sliders": [...], "code": "def shade(ctx):\\n..."}`
   - **`multi_effect`**: `{"summary": "...", "sliders": [], "code": "", "children": [{"ai_child_key": "...", "label": "...", "start_ms": ..., "end_ms": ..., "layer": 0, "blend_mode": "normal", "effect_type": "ai_shader"|"aurora"|..., "params": {}, "ai_code": "...", "ai_sliders": [...], "palette": ["#..."]}]}`
   - **`studio_effect`**: `{"name": "...", "description": "...", "accent_color": "#...", "sliders": [...], "layers": [{"name": "...", "source_kind": "shader"|"builtin", "effect_type": "...", "shader_code": "...", "blend_mode": "normal", "opacity": 1.0, "palette": ["#..."], "segment": {"mirror": false, "reverse": false}}]}`

5. **Submit & live-apply back to the Pi** (the Pi automatically AST-validates & dry-run tests every shader and broadcasts `ai_job_completed` over WebSocket to update the browser & room live!):
   ```powershell
   python tools/tetraled_ai_job.py complete <job_id> <path_to_result.json> --provider antigravity_chat
   ```
   If the Pi returns a validation error, fix the shader and resubmit once cleanly.
