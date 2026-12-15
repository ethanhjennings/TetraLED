"""Audio/Stem Analyzer and Context-Aware LLM Shader Generator for TetraLED Sequencer.

Capabilities:
- Fast ffmpeg + NumPy audio analysis: waveform peaks, 50 Hz bass/mid/high/rms/onset
  envelopes, BPM estimation, beat/downbeat grids, and stem2xlights cue sampling.
- Full-context LLM prompt engineering (song, stem timings, beats, exact frame timing,
  3D model coordinates, active palette, overlapping clips, existing shader refinement).
- Supports Gemini API, OpenAI-compatible APIs (OpenAI / OpenRouter / Ollama / LM Studio),
  and an intelligent built-in procedural shader synthesizer (works offline with zero API key).
- AST-validates and dry-run executes every generated shader before returning, with 1-shot
  automatic LLM self-repair if a generated shader fails validation.
"""

from __future__ import annotations

import bisect
import hashlib
import json
import logging
import math
import os
import re
import subprocess
from typing import Any, Dict, List, Optional, Tuple

import httpx
import numpy as np

from .models import (
    CustomEffectDef,
    EffectLayerDef,
    EffectSegmentConfig,
    SequenceProject,
    ShaderParamSpec,
    TimelineClip,
    TimelineLayerSettings,
    TimelinePalette,
)
from .ollama_manager import OllamaManager
from .sequencer_effects import EFFECT_CATALOG, ShaderSecurityError, active_palette_array, eval_ai_shader, validate_shader_ast

logger = logging.getLogger(__name__)


# ----------------------------------------------------------------------
# Fast Audio & Stem Analyzer (ffmpeg -> NumPy, Cached JSON)
# ----------------------------------------------------------------------
def analyze_media_audio(media_path: str, cache_dir: str) -> Dict[str, Any]:
    """Decode audio via ffmpeg and extract waveform, spectral bands, BPM & beat grid."""
    if not media_path or not os.path.isfile(media_path):
        return {"has_audio": False, "duration_ms": 0, "bpm": 120.0, "waveform": [], "beats_ms": [], "onsets_ms": []}

    os.makedirs(cache_dir, exist_ok=True)
    st = os.stat(media_path)
    key = hashlib.sha1(f"{os.path.basename(media_path)}:{st.st_size}:{int(st.st_mtime)}".encode()).hexdigest()[:16]
    cache_path = os.path.join(cache_dir, f"audio_{key}.json")
    if os.path.isfile(cache_path):
        try:
            with open(cache_path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass

    sr = 22050
    cmd = [
        "ffmpeg", "-v", "error", "-i", media_path,
        "-vn", "-ac", "1", "-ar", str(sr),
        "-f", "f32le", "pipe:1",
    ]
    try:
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=45, check=False)
        raw = proc.stdout
    except Exception as exc:
        logger.warning("ffmpeg audio decode failed for %s: %s", media_path, exc)
        return {"has_audio": False, "duration_ms": 0, "bpm": 120.0, "waveform": [], "beats_ms": [], "onsets_ms": []}

    if not raw or len(raw) < 4096:
        return {"has_audio": False, "duration_ms": 0, "bpm": 120.0, "waveform": [], "beats_ms": [], "onsets_ms": []}

    samples = np.frombuffer(raw, dtype=np.float32)
    n_samples = samples.shape[0]
    duration_ms = int(round((n_samples / sr) * 1000.0))

    # 1. Crisp downsampled timeline waveform (~1600 points, max-abs envelope)
    wf_bins = min(1600, max(120, duration_ms // 40))
    step = max(1, n_samples // wf_bins)
    trim_n = (n_samples // step) * step
    blocks = np.abs(samples[:trim_n].reshape(-1, step))
    wf_peaks = np.max(blocks, axis=1)
    wf_max = float(np.max(wf_peaks)) if wf_peaks.size else 1.0
    if wf_max > 1e-6:
        wf_peaks = wf_peaks / wf_max
    waveform = [round(float(v), 3) for v in wf_peaks]

    # 2. 50 Hz (20 ms hop) spectral band envelopes (bass / mid / high / rms / onset)
    env_hz = 50
    hop = sr // env_hz  # 441 samples = 20 ms
    win = 1024
    n_frames = max(1, (n_samples - win) // hop + 1)
    hann = np.hanning(win).astype(np.float32)
    freqs = np.fft.rfftfreq(win, d=1.0 / sr)
    bass_mask = (freqs >= 25.0) & (freqs < 170.0)
    mid_mask = (freqs >= 170.0) & (freqs < 2200.0)
    high_mask = (freqs >= 2200.0) & (freqs <= 10500.0)
    # 8 log-spaced FFT bands (30 Hz -> 10.5 kHz) for rich spectrum shaders
    band_edges = np.geomspace(30.0, 10500.0, 9)
    band_masks = [(freqs >= band_edges[b]) & (freqs < band_edges[b + 1]) for b in range(8)]
    freq_norm = (freqs / max(1.0, float(freqs[-1]))).astype(np.float32)

    # Strided framing for blazing-fast batched FFT
    stride = samples.strides[0]
    frames = np.lib.stride_tricks.as_strided(
        samples, shape=(n_frames, win), strides=(hop * stride, stride)
    )
    rms_arr = np.sqrt(np.mean(frames * frames, axis=1) + 1e-12)
    # Process FFT in chunks to keep RAM tiny on Pi
    bass_arr = np.zeros(n_frames, dtype=np.float32)
    mid_arr = np.zeros(n_frames, dtype=np.float32)
    high_arr = np.zeros(n_frames, dtype=np.float32)
    flux_arr = np.zeros(n_frames, dtype=np.float32)
    cent_arr = np.zeros(n_frames, dtype=np.float32)
    bands8_arr = np.zeros((n_frames, 8), dtype=np.float32)
    prev_mag = None
    chunk = 2048
    for i0 in range(0, n_frames, chunk):
        i1 = min(n_frames, i0 + chunk)
        spec = np.abs(np.fft.rfft(frames[i0:i1] * hann[None, :], axis=1)).astype(np.float32)
        bass_arr[i0:i1] = np.mean(spec[:, bass_mask], axis=1)
        mid_arr[i0:i1] = np.mean(spec[:, mid_mask], axis=1)
        high_arr[i0:i1] = np.mean(spec[:, high_mask], axis=1)
        for bi, bmask in enumerate(band_masks):
            if np.any(bmask):
                bands8_arr[i0:i1, bi] = np.mean(spec[:, bmask], axis=1)
        spec_sum = np.maximum(np.sum(spec, axis=1), 1e-6)
        cent_arr[i0:i1] = np.sum(spec * freq_norm[None, :], axis=1) / spec_sum
        if prev_mag is None:
            diff = np.diff(spec, axis=0, prepend=spec[:1])
        else:
            diff = np.diff(spec, axis=0, prepend=prev_mag[None, :])
        flux_arr[i0:i1] = np.mean(np.maximum(0.0, diff), axis=1)
        prev_mag = spec[-1]

    def _norm98(arr: np.ndarray) -> np.ndarray:
        p98 = float(np.percentile(arr, 98.5)) if arr.size else 1.0
        return np.clip(arr / max(p98, 1e-6), 0.0, 1.0)

    rms_n = _norm98(rms_arr)
    bass_n = _norm98(bass_arr)
    mid_n = _norm98(mid_arr)
    high_n = _norm98(high_arr)
    onset_n = _norm98(flux_arr)
    cent_n = np.clip(cent_arr * 2.2, 0.0, 1.0)
    for bi in range(8):
        bands8_arr[:, bi] = _norm98(bands8_arr[:, bi])

    # 3. BPM estimation via autocorrelation of onset flux in 68..185 BPM range
    bpm = 120.0
    if n_frames > 120:
        odf = onset_n - float(np.mean(onset_n))
        ac = np.correlate(odf, odf, mode="full")[n_frames - 1:]
        min_lag = max(1, int(round(env_hz * 60.0 / 185.0)))
        max_lag = min(ac.size - 1, int(round(env_hz * 60.0 / 68.0)))
        if max_lag > min_lag:
            best_lag = min_lag + int(np.argmax(ac[min_lag:max_lag + 1]))
            bpm = round(60.0 * env_hz / best_lag, 1)

    # 4. Beat grid phase alignment + strong onset timestamps
    beat_period_ms = 60000.0 / max(40.0, bpm)
    # Find phase offset (0..beat_period) that maximizes onset alignment
    best_offset_ms = 0.0
    best_score = -1.0
    hop_ms = 1000.0 / env_hz
    for phase_step in range(24):
        off = (phase_step / 24.0) * beat_period_ms
        idxs = (np.arange(off, duration_ms, beat_period_ms) / hop_ms).astype(np.int32)
        idxs = idxs[(idxs >= 0) & (idxs < n_frames)]
        if idxs.size:
            sc = float(np.mean(onset_n[idxs] + bass_n[idxs] * 0.5))
            if sc > best_score:
                best_score = sc
                best_offset_ms = off

    beats_ms = [round(float(t), 2) for t in np.arange(best_offset_ms, duration_ms, beat_period_ms)]
    downbeats_ms = beats_ms[::4]

    # Pick prominent onset peaks (local max > 0.35, min 110 ms apart)
    onsets_ms: List[float] = []
    min_gap_frames = max(1, int(round(0.11 * env_hz)))
    last_f = -min_gap_frames
    for i in range(1, n_frames - 1):
        if onset_n[i] > 0.35 and onset_n[i] >= onset_n[i - 1] and onset_n[i] >= onset_n[i + 1]:
            if i - last_f >= min_gap_frames:
                onsets_ms.append(round(float(i * hop_ms), 2))
                last_f = i

    def _quant_u8(arr: np.ndarray) -> List[int]:
        return [int(round(float(x) * 255.0)) for x in arr]

    result: Dict[str, Any] = {
        "has_audio": True,
        "media_file": os.path.basename(media_path),
        "duration_ms": duration_ms,
        "bpm": bpm,
        "beat_offset_ms": round(float(best_offset_ms), 2),
        "env_hz": env_hz,
        "waveform": waveform,
        "beats_ms": beats_ms,
        "downbeats_ms": downbeats_ms,
        "onsets_ms": onsets_ms[:2000],
        "rms_u8": _quant_u8(rms_n),
        "bass_u8": _quant_u8(bass_n),
        "mid_u8": _quant_u8(mid_n),
        "high_u8": _quant_u8(high_n),
        "onset_u8": _quant_u8(onset_n),
        "centroid_u8": _quant_u8(cent_n),
        "bands8_u8": [[int(round(float(x) * 255.0)) for x in row] for row in bands8_arr],
    }
    try:
        tmp = cache_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(result, f, separators=(",", ":"))
        os.replace(tmp, cache_path)
    except Exception:
        pass
    return result


class AudioTrackSampler:
    """Fast O(1) interpolated audio & stem cue sampler for 60-120 Hz rendering."""

    def __init__(self, analysis: Optional[Dict[str, Any]] = None, stem_cues: Optional[Dict[str, Any]] = None, bpm: float = 120.0, beat_offset_ms: int = 0) -> None:
        self.analysis = analysis or {}
        self.has_audio = bool(self.analysis.get("has_audio", False))
        self.bpm = float(self.analysis.get("bpm") or bpm or 120.0)
        self.beat_offset_ms = float(self.analysis.get("beat_offset_ms", beat_offset_ms) or 0.0)
        self.env_hz = float(self.analysis.get("env_hz", 50.0) or 50.0)
        self.rms = np.array(self.analysis.get("rms_u8") or [], dtype=np.float32) / 255.0
        self.bass = np.array(self.analysis.get("bass_u8") or [], dtype=np.float32) / 255.0
        self.mid = np.array(self.analysis.get("mid_u8") or [], dtype=np.float32) / 255.0
        self.high = np.array(self.analysis.get("high_u8") or [], dtype=np.float32) / 255.0
        self.onset = np.array(self.analysis.get("onset_u8") or [], dtype=np.float32) / 255.0
        self.centroid = np.array(self.analysis.get("centroid_u8") or [], dtype=np.float32) / 255.0
        raw_b8 = self.analysis.get("bands8_u8")
        if isinstance(raw_b8, list) and raw_b8:
            self.bands8 = np.array(raw_b8, dtype=np.float32) / 255.0
        else:
            self.bands8 = np.zeros((0, 8), dtype=np.float32)
        self.beats_ms: List[int] = list(self.analysis.get("beats_ms") or [])
        self.onsets_ms: List[int] = list(self.analysis.get("onsets_ms") or [])
        # Stem cues: { "kick": [ms, ...], "snare": [ms, ...], "vocals": [...], ... }
        self.stem_events_ms: Dict[str, List[float]] = {}
        self._parse_stem_cues(stem_cues or {})

    def _parse_stem_cues(self, raw: Dict[str, Any]) -> None:
        if not isinstance(raw, dict):
            return
        for k, v in raw.items():
            name = str(k).strip().lower()
            if isinstance(v, list) and v:
                times: List[float] = []
                for item in v:
                    if isinstance(item, (int, float)):
                        # Heuristic: if max <= 600 assume seconds -> ms
                        times.append(float(item))
                    elif isinstance(item, dict):
                        if "time_ms" in item:
                            times.append(float(item["time_ms"]))
                        elif "t" in item:
                            times.append(float(item["t"]) * 1000.0)
                        elif "start" in item:
                            times.append(float(item["start"]) * 1000.0)
                if times:
                    if max(times) <= 900.0 and not any(isinstance(x, dict) and "time_ms" in x for x in v):
                        times = [t * 1000.0 for t in times]
                    times.sort()
                    self.stem_events_ms[name] = times

    @staticmethod
    def _lerp_arr(arr: np.ndarray, pos: float) -> float:
        n = arr.shape[0]
        if n == 0:
            return 0.0
        if pos <= 0.0:
            return float(arr[0])
        if pos >= n - 1:
            return float(arr[-1])
        i0 = int(pos)
        f = pos - i0
        return float(arr[i0] * (1.0 - f) + arr[i0 + 1] * f)

    def sample(self, t_ms: float) -> Dict[str, Any]:
        pos = (t_ms / 1000.0) * self.env_hz
        rms = self._lerp_arr(self.rms, pos)
        bass = self._lerp_arr(self.bass, pos)
        mid = self._lerp_arr(self.mid, pos)
        high = self._lerp_arr(self.high, pos)
        onset = self._lerp_arr(self.onset, pos)
        centroid = self._lerp_arr(self.centroid, pos) if self.centroid.size else 0.5
        if self.bands8.shape[0] > 0:
            bi0 = max(0, min(self.bands8.shape[0] - 1, int(pos)))
            bi1 = min(self.bands8.shape[0] - 1, bi0 + 1)
            bf = max(0.0, min(1.0, pos - bi0)) if bi1 > bi0 else 0.0
            fft_bands = (self.bands8[bi0] * (1.0 - bf) + self.bands8[bi1] * bf).tolist()
        else:
            fft_bands = [bass, bass * 0.85 + mid * 0.15, bass * 0.5 + mid * 0.5, mid, mid * 0.8 + high * 0.2, mid * 0.5 + high * 0.5, high * 0.85, high]

        beat_period = 60000.0 / max(40.0, self.bpm)
        beat_f = ((t_ms - self.beat_offset_ms) / beat_period)
        beat_phase = beat_f - math.floor(beat_f)
        bar_phase = (beat_f / 4.0) - math.floor(beat_f / 4.0)
        # Smooth exponential beat pulse (1.0 right on beat, silky 160ms decay)
        beat_pulse = math.exp(-beat_phase * 4.5)

        stems: Dict[str, float] = {
            "kick": bass,
            "bass": bass,
            "snare": min(1.0, mid * 0.7 + onset * 0.7),
            "hihat": high,
            "vocals": mid,
            "synth": min(1.0, mid * 0.6 + high * 0.5),
        }
        for sname, evs in self.stem_events_ms.items():
            idx = bisect.bisect_right(evs, t_ms) - 1
            if idx >= 0:
                dt = t_ms - evs[idx]
                if 0.0 <= dt < 350.0:
                    stems[sname] = max(stems.get(sname, 0.0), math.exp(-dt / 95.0))

        return {
            "has_audio": self.has_audio,
            "bpm": self.bpm,
            "rms": rms,
            "bass": bass,
            "mid": mid,
            "high": high,
            "onset": onset,
            "centroid": centroid,
            "fft_bands": fft_bands,
            "beat_phase": beat_phase,
            "bar_phase": bar_phase,
            "beat_pulse": beat_pulse,
            "stems": stems,
        }


# ----------------------------------------------------------------------
# Full-Context LLM Shader Generator + Built-in Procedural Synthesizer
# ----------------------------------------------------------------------
SHADER_SYSTEM_PROMPT = """You are an expert lighting designer and real-time GPU/LED shader engineer writing high-FPS (60-120 Hz) vectorized Python+NumPy LED shaders for TetraLED (a room-scale 3D addressable LED + Philips Hue show system).

CRITICAL REQUIREMENTS:
1. Prioritize SILKY SMOOTH, HIGH-FPS MOTION (60-120 Hz):
   - Always use continuous floating-point phase `ctx['t']`, `ctx['local_t']`, `ctx['progress']`, Gaussian envelopes (`exp(-d**2)`), `smoothstep(...)`, `smootherstep(...)`, and continuous waves.
   - NEVER step positions with `int()` or make choppy quantized jumps unless the user specifically asks for hard strobes.
2. You MUST define `def shade(ctx):` returning an `(N, 3)` float32 NumPy array or `(r, g, b)` tuple in `[0.0, 1.0]`.
3. NO imports, NO `while` loops, NO dunder attributes, NO file/network/eval calls.
4. Available globals inside the sandbox:
   - `np` (safe math subset: `sin, cos, tan, arctan2, exp, log, sqrt, abs, power, mod, floor, ceil, clip, where, minimum, maximum, mean, sum, roll, convolve, zeros, ones, full, zeros_like, ones_like, stack, concatenate, interp, linspace, arange, pi`)
   - Helpers: `sin, cos, tan, atan2, exp, sqrt, abs, clip, clamp, where, floor, ceil, mod, fract, lerp, mix, smoothstep, smootherstep, noise3d(x, y, z), dist3d(x, y, z, cx, cy, cz), hsv(h, s, v), hex_rgb('#rrggbb'), pi, tau`
5. `ctx` dictionary keys available every frame (TOTAL CONTEXT):
   - Spatial 3D, Spherical & Model arrays (shape `(N,)` float32): `ctx['x']`, `ctx['y']`, `ctx['z']` (3D room coords in `[-1, 1]`), `ctx['u']` (0..1 along strip), `ctx['v']` (0..1 secondary), `ctx['r']`, `ctx['theta']`, `ctx['phi']` (spherical room coords), `ctx['idx']`, `ctx['count']`, `ctx['is_hue']` (1.0 for Hue bulbs), `ctx['led_model_idx']`, `ctx['models']` (dict of model bounds/centers)
   - Exact timing: `ctx['t']` (show time sec), `ctx['local_t']` (clip local sec), `ctx['dt']`, `ctx['progress']` (0..1), `ctx['duration']`, `ctx['frame']`, `ctx['fps']`
   - Music, Spectrum & Stems: `ctx['has_audio']`, `ctx['bpm']`, `ctx['beat']` / `ctx['beat_phase']` (0..1), `ctx['beat_pulse']` (0..1 sharp decay), `ctx['bar_phase']` (0..1), `ctx['bass']`, `ctx['mid']`, `ctx['high']`, `ctx['rms']`, `ctx['onset']`, `ctx['centroid']`, `ctx['fft_bands']` (8-band float32 array), `ctx['stem'](name)` (`'kick'`, `'snare'`, `'hihat'`, `'vocals'`, `'bass'`, `'synth'`), `ctx['audio']`
   - Video Context (pre-analyzed 16x9 @ 20 fps): `ctx['has_video']`, `ctx['video_sample'](u, v)` -> `(N, 3)` float32 RGB, `ctx['video_luma']`, `ctx['video_dom_rgb']` (3,), `ctx['video_motion']`, `ctx['video_edge_rgb'](side)` (`'top'|'bottom'|'left'|'right'`)
   - Layer & Stateful Context: `ctx['palette'](v, cyclic=True)` -> `(N, 3)`, `ctx['colors']`, `ctx['prev_rgb']` (layers beneath), `ctx['last_rgb']` (previous frame), `ctx['state']` (bounded <=64 KB persistent dict for stateful effects like Fire/Ripples/trails)
   - Dynamic user sliders: `ctx['p']` (always read with `.get('id', default)`).
   - Model name: `ctx['model']`
6. Generate 3 to 6 creative, meaningful user-tweakable controls in `sliders` (sliders, toggles, or color pickers) that meaningfully shape the look in real time!

OUTPUT STRICT JSON ONLY with this exact schema:
{
  "summary": "Short 1-sentence description of the shader",
  "sliders": [
    {"id": "speed", "label": "Wave Speed", "type": "slider", "min": 0.2, "max": 8.0, "step": 0.1, "default": 2.0, "unit": "x"},
    {"id": "accent", "label": "Spark Color", "type": "color", "default": "#00f5ff"}
  ],
  "code": "def shade(ctx):\\n    ..."
}
"""

_BUILTIN_EFFECT_IDS = [e["id"] for e in EFFECT_CATALOG if e["id"] not in ("ai_shader", "custom_effect")]

MULTI_EFFECT_SYSTEM_PROMPT = SHADER_SYSTEM_PROMPT + f"""

COMPOUND MULTI-EFFECT MODE:
You are authoring a choreographed AI Compound Timeline Clip spanning `[clip_timing.start_ms, clip_timing.end_ms]` that contains 2 to 6 nested editable child clips in `children`.
- Each child has a stable semantic `ai_child_key` (e.g. `"intro_wash"`, `"build_spirals"`, `"drop_laser"`), `label`, `start_ms`, `end_ms` (within the parent clip window!), `layer` (0..3), `blend_mode` (`"normal"|"add"|"screen"|"max"|"mask"`), `palette` (list of 2-5 hex colors), AND either:
  * `effect_type`: `"ai_shader"` with its own AST-valid `ai_code`, `ai_sliders`, and `ai_slider_values`, OR
  * `effect_type`: one of the built-in catalog IDs ({", ".join(_BUILTIN_EFFECT_IDS[:28])}, ...) with `params`.
- If `preserved_user_tweaks` is present in the JSON context, RESPECT those user-tuned slider values and manually dragged child `start_ms`/`end_ms` boundaries for matching `ai_child_key`s!

OUTPUT STRICT JSON ONLY:
{{
  "summary": "1-sentence description of the multi-effect sequence",
  "sliders": [],
  "code": "",
  "children": [
    {{
      "ai_child_key": "intro_glow",
      "label": "Intro Aurora Wash",
      "start_ms": 0,
      "end_ms": 4000,
      "layer": 0,
      "blend_mode": "normal",
      "effect_type": "aurora",
      "params": {{"speed": 1.0, "intensity": 1.8}},
      "palette": ["#00ff87", "#00d4ff", "#6e56ff"],
      "ai_code": "",
      "ai_sliders": []
    }}
  ]
}}
"""

STUDIO_EFFECT_SYSTEM_PROMPT = SHADER_SYSTEM_PROMPT + """

EFFECT STUDIO MULTI-LAYER MODE:
You are authoring a reusable WLED-style multi-layer `CustomEffectDef` for BOTH Home ambient lighting and Sequencer shows.
- Return `name`, `description`, `accent_color`, top-level `sliders` (3-6 sliders), and `layers` (1-3 composited layers).
- Each layer has: `name`, `source_kind` (`"shader"` or `"builtin"`), `effect_type` (if builtin), `shader_code` (if shader, defining `def shade(ctx):`), `params`, `blend_mode` (`"normal"|"add"|"screen"|"max"`), `opacity` (0..1), `palette` (list of 2-5 hex colors), and optional `segment` (`mirror`, `reverse`, `start_pct`, `end_pct`).

OUTPUT STRICT JSON ONLY:
{
  "name": "Creative Effect Name",
  "description": "Short 1-sentence description",
  "accent_color": "#00f5ff",
  "sliders": [...],
  "layers": [
    {
      "name": "Primary Shader",
      "source_kind": "shader",
      "shader_code": "def shade(ctx):\\n    ...",
      "blend_mode": "normal",
      "opacity": 1.0,
      "palette": ["#00f5ff", "#6e56ff", "#ff0088"]
    }
  ]
}
"""


def snapshot_clip_user_tweaks(clip: Optional[TimelineClip]) -> Dict[str, Any]:
    """Capture user-tweaked slider values and child timing bounds so Regenerate preserves them."""
    if clip is None:
        return {}
    tweaks: Dict[str, Any] = {}
    if clip.ai_user_modified_params:
        outer_vals = {
            k: clip.ai_slider_values[k]
            for k in clip.ai_user_modified_params.keys()
            if k in clip.ai_slider_values
        }
        if outer_vals:
            tweaks["outer_sliders"] = outer_vals
    child_tweaks: Dict[str, Any] = {}
    for ch in clip.ai_children or []:
        ckey = ch.ai_child_key or ch.id
        entry: Dict[str, Any] = {}
        if ch.ai_user_modified_params:
            vals = {}
            for k in ch.ai_user_modified_params.keys():
                if k in ch.ai_slider_values:
                    vals[k] = ch.ai_slider_values[k]
                elif k in ch.params:
                    vals[k] = ch.params[k]
            if vals:
                entry["params"] = vals
        if ch.ai_user_modified_timing:
            entry["start_ms"] = ch.start_ms
            entry["end_ms"] = ch.end_ms
        if entry:
            child_tweaks[ckey] = entry
    if child_tweaks:
        tweaks["children"] = child_tweaks
    return tweaks


def build_shader_llm_context(
    project: SequenceProject,
    clip: TimelineClip,
    room_models: List[Dict[str, Any]],
    audio_analysis: Optional[Dict[str, Any]] = None,
    has_3d_map: bool = False,
    video_summary: Optional[Dict[str, Any]] = None,
    preserve_tweaks: bool = True,
) -> Dict[str, Any]:
    """Assemble full timeline, model, song, beat, stem, video & preserved-tweak context for the LLM."""
    track = next((t for t in project.tracks if t.id == clip.track_id), None)
    target_model = next((m for m in room_models if m.get("id") == (track.target_id if track else "")), None)

    # Find overlapping / nearby clips on the timeline for artistic coordination
    overlapping: List[Dict[str, Any]] = []
    for other in project.clips:
        if other.id == clip.id or other.muted:
            continue
        if other.end_ms >= clip.start_ms - 2000 and other.start_ms <= clip.end_ms + 2000:
            o_track = next((t for t in project.tracks if t.id == other.track_id), None)
            overlapping.append(
                {
                    "track": o_track.name if o_track else other.track_id,
                    "layer": other.layer,
                    "effect": other.effect_type,
                    "label": other.label or other.effect_type,
                    "start_ms": other.start_ms,
                    "end_ms": other.end_ms,
                    "blend": other.layer_settings.blend_mode,
                    "colors": [other.palette.colors[i] for i in other.palette.active if 0 <= i < len(other.palette.colors)],
                }
            )

    # Extract beats, onsets, markers & stem events specifically inside this clip window
    beats_in_clip: List[float] = []
    onsets_in_clip: List[float] = []
    if audio_analysis and audio_analysis.get("has_audio"):
        beats_in_clip = [b for b in (audio_analysis.get("beats_ms") or []) if clip.start_ms <= b <= clip.end_ms][:64]
        onsets_in_clip = [o for o in (audio_analysis.get("onsets_ms") or []) if clip.start_ms <= o <= clip.end_ms][:64]

    markers_in_clip = [
        {"time_ms": m.time_ms, "label": m.label, "kind": m.kind}
        for m in project.markers
        if clip.start_ms - 1000 <= m.time_ms <= clip.end_ms + 1000
    ]

    stem_summary: Dict[str, List[int]] = {}
    for k, v in (project.stem_cues or {}).items():
        if isinstance(v, list):
            evs: List[int] = []
            for it in v:
                tms = int(round(float(it["time_ms"]))) if isinstance(it, dict) and "time_ms" in it else (
                    int(round(float(it["t"]) * 1000.0)) if isinstance(it, dict) and "t" in it else (
                        int(round(float(it) * (1000.0 if float(it) < 900 else 1.0))) if isinstance(it, (int, float)) else -1
                    )
                )
                if clip.start_ms <= tms <= clip.end_ms:
                    evs.append(tms)
            if evs:
                stem_summary[str(k)] = evs[:40]

    start_frame = int(round((clip.start_ms / 1000.0) * project.fps))
    end_frame = int(round((clip.end_ms / 1000.0) * project.fps))
    tweaks = snapshot_clip_user_tweaks(clip) if preserve_tweaks else {}

    existing_children_summary = [
        {
            "ai_child_key": ch.ai_child_key or ch.id,
            "label": ch.label,
            "start_ms": ch.start_ms,
            "end_ms": ch.end_ms,
            "layer": ch.layer,
            "effect_type": ch.effect_type,
            "blend_mode": ch.layer_settings.blend_mode,
        }
        for ch in (clip.ai_children or [])
    ]

    return {
        "song": {
            "project_name": project.name,
            "media_file": project.media_file or "none",
            "bpm": float((audio_analysis or {}).get("bpm") or project.bpm),
            "duration_ms": project.duration_ms,
            "fps": project.fps,
            "has_audio_analysis": bool(audio_analysis and audio_analysis.get("has_audio")),
            "has_video_analysis": bool(video_summary and video_summary.get("has_video")),
        },
        "clip_timing": {
            "start_ms": clip.start_ms,
            "end_ms": clip.end_ms,
            "duration_ms": max(20, clip.end_ms - clip.start_ms),
            "start_frame": start_frame,
            "end_frame": end_frame,
            "total_frames": max(1, end_frame - start_frame),
            "layer": clip.layer,
            "blend_mode": clip.layer_settings.blend_mode,
            "buffer_style": clip.layer_settings.buffer_style,
        },
        "target_model": target_model or {
            "id": track.target_id if track else "all",
            "name": track.name if track else "All Lights",
            "led_count": sum(m.get("led_count", 0) for m in room_models),
        },
        "has_calibrated_3d_map": has_3d_map,
        "room_models": room_models[:24],
        "active_palette_hex": [
            clip.palette.colors[i] for i in clip.palette.active if 0 <= i < len(clip.palette.colors)
        ],
        "nearby_timeline_clips": overlapping[:12],
        "markers_in_window": markers_in_clip[:16],
        "beats_in_clip_ms": beats_in_clip,
        "onsets_in_clip_ms": onsets_in_clip,
        "stem_timings_in_clip_ms": stem_summary,
        "video_summary": video_summary or {"has_video": False},
        "existing_code": clip.ai_code if clip.ai_code else None,
        "existing_sliders": [s.model_dump() for s in clip.ai_sliders] if clip.ai_sliders else None,
        "existing_children": existing_children_summary if existing_children_summary else None,
        "preserved_user_tweaks": tweaks if tweaks else None,
    }


def _dry_run_validate_shader(code: str, sliders: List[ShaderParamSpec]) -> None:
    """AST-check + execute shader on synthetic 64-LED 3D geometry with full audio/video/state context."""
    from .sequencer_effects import ShaderStateBox
    validate_shader_ast(code)
    n = 64
    u = np.linspace(0.0, 1.0, n, dtype=np.float32)
    ang = u * 8.0
    xyz = np.stack([np.cos(ang), u * 2.0 - 1.0, np.sin(ang)], axis=-1).astype(np.float32)
    pal = np.array([[1.0, 0.2, 0.4], [0.0, 0.85, 1.0], [1.0, 0.85, 0.2]], dtype=np.float32)
    vals = {s.id: s.default for s in sliders}
    audio = {
        "has_audio": True, "bpm": 128.0, "bass": 0.7, "mid": 0.5, "high": 0.6, "rms": 0.65,
        "centroid": 0.55, "fft_bands": [0.8, 0.7, 0.6, 0.5, 0.45, 0.5, 0.6, 0.4],
        "beat_phase": 0.15, "bar_phase": 0.28, "beat_pulse": 0.8, "onset": 0.5,
        "stems": {"kick": 0.8, "snare": 0.4, "vocals": 0.6},
    }
    video = {
        "has_video": True,
        "video_luma": 0.62,
        "video_dom_rgb": np.array([0.2, 0.7, 0.9], dtype=np.float32),
        "video_motion": 0.4,
        "video_sample": lambda su, sv: np.broadcast_to(np.array([0.2, 0.7, 0.9], dtype=np.float32), (np.asarray(su).size, 3)).copy(),
        "video_edge_rgb": lambda side="top": np.array([0.2, 0.7, 0.9], dtype=np.float32),
    }
    sbox = ShaderStateBox()
    prev = np.zeros((n, 3), dtype=np.float32)
    for prog, lt in ((0.0, 0.0), (0.5, 2.0), (1.0, 4.0)):
        out = eval_ai_shader(
            code=code, x=xyz[:, 0], y=xyz[:, 1], z=xyz[:, 2], u=u, v=u,
            t_sec=lt + 10.0, local_t=lt, progress=prog, duration_sec=4.0,
            frame_idx=int(lt * 60), fps=60, pal_arr=pal, slider_values=vals,
            audio_state=audio, model_name="DryRun",
            video_state=video, prev_rgb=prev, last_rgb=prev, state_box=sbox,
        )
        if out.shape != (n, 3) or not np.isfinite(out).all():
            raise ShaderSecurityError("Shader output contained NaN/Inf or wrong shape")
        prev = out


def _extract_json_block(text: str) -> Dict[str, Any]:
    s = (text or "").strip()
    if s.startswith("```"):
        s = re.sub(r"^```(?:json)?\s*", "", s)
        s = re.sub(r"\s*```$", "", s)
    start = s.find("{")
    end = s.rfind("}")
    if start >= 0 and end > start:
        s = s[start:end + 1]
    return json.loads(s)


def _normalize_sliders(raw_sliders: Any) -> List[ShaderParamSpec]:
    out: List[ShaderParamSpec] = []
    seen = set()
    if not isinstance(raw_sliders, list):
        return out
    for item in raw_sliders[:10]:
        if not isinstance(item, dict):
            continue
        sid = re.sub(r"[^a-zA-Z0-9_]", "_", str(item.get("id", "")).strip())
        if not sid or sid in seen:
            continue
        seen.add(sid)
        stype = str(item.get("type", "slider")).lower()
        if stype not in ("slider", "color", "toggle", "select"):
            stype = "slider"
        mn = float(item.get("min", 0.0)) if stype == "slider" else 0.0
        mx = float(item.get("max", 1.0)) if stype == "slider" else 1.0
        if mx <= mn:
            mx = mn + 1.0
        step = float(item.get("step", (mx - mn) / 50.0)) if stype == "slider" else 0.01
        if step <= 0:
            step = 0.01
        default = item.get("default")
        if stype == "slider":
            default = float(default) if isinstance(default, (int, float)) else (mn + mx) * 0.5
        elif stype == "toggle":
            default = bool(default)
        elif stype == "color":
            default = str(default or "#00e5ff")
        elif stype == "select":
            opts = [str(o) for o in (item.get("options") or [])] or ["default"]
            default = str(default) if str(default) in opts else opts[0]
            item["options"] = opts
        out.append(
            ShaderParamSpec(
                id=sid,
                label=str(item.get("label") or sid.replace("_", " ").title()),
                type=stype,  # type: ignore[arg-type]
                min=mn,
                max=mx,
                step=step,
                default=default,
                options=[str(o) for o in (item.get("options") or [])],
                unit=str(item.get("unit") or ""),
            )
        )
    return out


def _synthesize_builtin_shader(prompt: str, context: Dict[str, Any]) -> Dict[str, Any]:
    """Offline high-FPS procedural shader synthesizer when no external LLM API key is set."""
    low = (prompt or "").lower()
    bpm = float(context.get("song", {}).get("bpm", 120.0))

    if any(k in low for k in ("laser", "beam", "sweep", "slice", "cyber", "plane")):
        return {
            "summary": "High-FPS 3D volumetric laser plane sweep with beat-reactive flash and smooth Gaussian edge.",
            "sliders": [
                {"id": "speed", "label": "Sweep Speed", "type": "slider", "min": 0.2, "max": 8.0, "step": 0.1, "default": 2.4, "unit": "x"},
                {"id": "beam_width", "label": "Beam Width", "type": "slider", "min": 0.04, "max": 0.6, "step": 0.01, "default": 0.16},
                {"id": "angle_deg", "label": "Plane Angle", "type": "slider", "min": -180, "max": 180, "step": 2, "default": 35, "unit": "°"},
                {"id": "beat_boost", "label": "Beat Boost", "type": "slider", "min": 0.0, "max": 1.5, "step": 0.05, "default": 0.75},
                {"id": "beam_color", "label": "Core Tint", "type": "color", "default": "#00f5ff"},
            ],
            "code": (
                "def shade(ctx):\n"
                "    p = ctx['p']\n"
                "    spd = float(p.get('speed', 2.4))\n"
                "    bw = max(0.03, float(p.get('beam_width', 0.16)))\n"
                "    ang = float(p.get('angle_deg', 35.0)) * pi / 180.0\n"
                "    boost = float(p.get('beat_boost', 0.75))\n"
                "    core = hex_rgb(str(p.get('beam_color', '#00f5ff')))\n"
                "    proj = ctx['x'] * cos(ang) + ctx['y'] * sin(ang) + ctx['z'] * 0.45\n"
                "    sweep = sin(ctx['local_t'] * spd * 1.6) * 1.15\n"
                "    d = abs(proj - sweep)\n"
                "    beam = exp(-((d / bw) ** 2))\n"
                "    pulse = 1.0 + boost * max(ctx['beat_pulse'], ctx['stem']('snare'))\n"
                "    pal = ctx['palette'](ctx['u'] * 0.6 + ctx['local_t'] * 0.15)\n"
                "    r = clip((pal[:, 0] * 0.65 + core[0] * 0.55) * beam * pulse, 0.0, 1.0)\n"
                "    g = clip((pal[:, 1] * 0.65 + core[1] * 0.55) * beam * pulse, 0.0, 1.0)\n"
                "    b = clip((pal[:, 2] * 0.65 + core[2] * 0.55) * beam * pulse, 0.0, 1.0)\n"
                "    return (r, g, b)\n"
            ),
        }

    if any(k in low for k in ("shock", "ripple", "explod", "burst", "drop", "kick", "bass", "pulse", "heart")):
        return {
            "summary": "3D radial shockwave & bass-driven harmonic energy pulse expanding smoothly from room center.",
            "sliders": [
                {"id": "wave_speed", "label": "Expansion Speed", "type": "slider", "min": 0.3, "max": 6.0, "step": 0.1, "default": 2.0, "unit": "x"},
                {"id": "ring_width", "label": "Ring Thickness", "type": "slider", "min": 0.05, "max": 0.8, "step": 0.02, "default": 0.24},
                {"id": "bass_react", "label": "Bass / Kick Gain", "type": "slider", "min": 0.0, "max": 2.0, "step": 0.05, "default": 1.1},
                {"id": "sparkle_amt", "label": "High-Freq Glints", "type": "slider", "min": 0.0, "max": 1.0, "step": 0.02, "default": 0.35},
                {"id": "center_y", "label": "Origin Height Y", "type": "slider", "min": -1.0, "max": 1.0, "step": 0.05, "default": 0.0},
            ],
            "code": (
                "def shade(ctx):\n"
                "    p = ctx['p']\n"
                "    spd = float(p.get('wave_speed', 2.0))\n"
                "    rw = max(0.04, float(p.get('ring_width', 0.24)))\n"
                "    bg = float(p.get('bass_react', 1.1))\n"
                "    sp = float(p.get('sparkle_amt', 0.35))\n"
                "    cy = float(p.get('center_y', 0.0))\n"
                "    r3 = dist3d(ctx['x'], ctx['y'], ctx['z'], 0.0, cy, 0.0)\n"
                "    kick = max(ctx['bass'], ctx['stem']('kick'), ctx['beat_pulse'] * 0.85)\n"
                "    wave_p = fract(r3 * 0.75 - ctx['local_t'] * spd * 0.55)\n"
                "    ring = exp(-(((wave_p - 0.5) / (rw * 0.55)) ** 2))\n"
                "    core = exp(-((r3 / (0.35 + kick * 0.55)) ** 2)) * (0.4 + kick * bg)\n"
                "    glint = (0.5 + 0.5 * sin(ctx['idx'] * 17.3 + ctx['t'] * 12.0)) ** 6 * sp * (0.4 + ctx['high'])\n"
                "    lvl = clip(ring * (0.45 + kick * bg * 0.75) + core * 0.7 + glint, 0.0, 1.0)\n"
                "    col = ctx['palette'](r3 * 0.45 - ctx['local_t'] * 0.22 + kick * 0.15)\n"
                "    return clip(col * lvl[:, None] + glint[:, None] * 0.45, 0.0, 1.0)\n"
            ),
        }

    if any(k in low for k in ("aurora", "nebula", "galaxy", "ocean", "dream", "fluid", "silk", "lava", "fire", "flame")):
        return {
            "summary": "Silky 3D volumetric aurora/nebula flow with continuous smooth noise and iridescent shimmer.",
            "sliders": [
                {"id": "flow_speed", "label": "Flow Speed", "type": "slider", "min": 0.1, "max": 5.0, "step": 0.05, "default": 1.1, "unit": "x"},
                {"id": "scale", "label": "3D Scale", "type": "slider", "min": 0.5, "max": 6.0, "step": 0.1, "default": 2.2},
                {"id": "shimmer", "label": "Silk Shimmer", "type": "slider", "min": 0.0, "max": 1.0, "step": 0.02, "default": 0.35},
                {"id": "audio_glow", "label": "Vocal/Mid Lift", "type": "slider", "min": 0.0, "max": 1.5, "step": 0.05, "default": 0.5},
            ],
            "code": (
                "def shade(ctx):\n"
                "    p = ctx['p']\n"
                "    spd = float(p.get('flow_speed', 1.1))\n"
                "    sc = float(p.get('scale', 2.2))\n"
                "    sh = float(p.get('shimmer', 0.35))\n"
                "    ag = float(p.get('audio_glow', 0.5))\n"
                "    tt = ctx['local_t'] * spd\n"
                "    n1 = noise3d(ctx['x'] * sc + tt * 0.45, ctx['y'] * sc * 0.8 - tt * 0.35, ctx['z'] * sc + tt * 0.25)\n"
                "    n2 = noise3d(ctx['x'] * sc * 1.9 - tt * 0.7, ctx['y'] * sc * 1.5 + tt * 0.5, ctx['z'] * sc * 1.7)\n"
                "    field = 0.5 + 0.35 * n1 + 0.2 * n2\n"
                "    tw = 1.0 - sh * 0.45 * (0.5 + 0.5 * sin(ctx['idx'] * 3.7 + tt * 4.5))\n"
                "    lift = 0.72 + ag * max(ctx['mid'], ctx['stem']('vocals'), ctx['rms']) * 0.55\n"
                "    col = ctx['palette'](field + tt * 0.08)\n"
                "    return clip(col * (smootherstep(field) * 0.85 + 0.15)[:, None] * tw[:, None] * lift, 0.0, 1.0)\n"
            ),
        }

    # General expressive 3D helix + beat-reactive harmonic wave tailored to song BPM
    return {
        "summary": f"BPM-synced ({bpm:.0f} BPM) 3D harmonic ribbon with smooth audio-reactive crest and palette flow.",
        "sliders": [
            {"id": "speed", "label": "Motion Speed", "type": "slider", "min": 0.2, "max": 6.0, "step": 0.1, "default": 1.6, "unit": "x"},
            {"id": "twist", "label": "3D Helix Twist", "type": "slider", "min": -6.0, "max": 6.0, "step": 0.1, "default": 2.4},
            {"id": "width", "label": "Ribbon Softness", "type": "slider", "min": 0.1, "max": 1.0, "step": 0.02, "default": 0.48},
            {"id": "audio_punch", "label": "Audio Punch", "type": "slider", "min": 0.0, "max": 1.5, "step": 0.05, "default": 0.65},
            {"id": "sparkle", "label": "Diamond Glints", "type": "slider", "min": 0.0, "max": 1.0, "step": 0.02, "default": 0.25},
        ],
        "code": (
            "def shade(ctx):\n"
            "    p = ctx['p']\n"
            "    spd = float(p.get('speed', 1.6))\n"
            "    tw = float(p.get('twist', 2.4))\n"
            "    wd = max(0.08, float(p.get('width', 0.48)))\n"
            "    punch = float(p.get('audio_punch', 0.65))\n"
            "    sp = float(p.get('sparkle', 0.25))\n"
            "    ang = atan2(ctx['z'], ctx['x']) / tau\n"
            "    phase = fract(ang * 2.0 + ctx['y'] * tw * 0.35 + ctx['u'] * 1.4 - ctx['local_t'] * spd * 0.45)\n"
            "    ribbon = exp(-(((phase - 0.5) / (wd * 0.45)) ** 2))\n"
            "    energy = 0.65 + punch * max(ctx['beat_pulse'], ctx['rms'], ctx['stem']('kick'))\n"
            "    glint = (0.5 + 0.5 * sin(ctx['idx'] * 9.13 + ctx['t'] * 8.5)) ** 7 * sp\n"
            "    col = ctx['palette'](ctx['u'] * 0.8 + ctx['y'] * 0.25 + ctx['local_t'] * 0.14)\n"
            "    return clip(col * (ribbon * energy)[:, None] + glint[:, None] * 0.8, 0.0, 1.0)\n"
        ),
    }


async def _call_gemini(api_key: str, model: str, user_msg: str, system_prompt: str = SHADER_SYSTEM_PROMPT) -> str:
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    body = {
        "systemInstruction": {"parts": [{"text": system_prompt}]},
        "contents": [{"role": "user", "parts": [{"text": user_msg}]}],
        "generationConfig": {
            "temperature": 0.65,
            "responseMimeType": "application/json",
        },
    }
    async with httpx.AsyncClient(timeout=45.0) as client:
        resp = await client.post(url, params={"key": api_key}, json=body)
        resp.raise_for_status()
        data = resp.json()
    cands = data.get("candidates") or []
    parts = ((cands[0].get("content") or {}).get("parts") or []) if cands else []
    return "".join(str(pt.get("text", "")) for pt in parts)


async def _call_openai_compat(api_key: str, model: str, base_url: str, user_msg: str, system_prompt: str = SHADER_SYSTEM_PROMPT) -> str:
    root = (base_url or "https://api.openai.com/v1").rstrip("/")
    url = f"{root}/chat/completions"
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    body = {
        "model": model or "gpt-4o-mini",
        "temperature": 0.65,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_msg},
        ],
    }
    async with httpx.AsyncClient(timeout=60.0) as client:
        resp = await client.post(url, headers=headers, json=body)
        resp.raise_for_status()
        data = resp.json()
    choices = data.get("choices") or []
    return str(((choices[0].get("message") or {}).get("content", "")) if choices else "")


def _palette_from_hex_list(hex_list: Any, fallback: Optional[TimelinePalette] = None) -> TimelinePalette:
    base = fallback.model_copy(deep=True) if fallback is not None else TimelinePalette()
    if isinstance(hex_list, list) and hex_list:
        clean = [str(h).strip() for h in hex_list if isinstance(h, str) and str(h).strip().startswith("#")][:8]
        if clean:
            padded = list(clean)
            for c in base.colors:
                if len(padded) >= 8:
                    break
                if c not in padded:
                    padded.append(c)
            base.colors = padded[:8]
            base.active = list(range(len(clean)))
    return base


def _normalize_ai_children(
    raw_children: Any,
    parent_track_id: str,
    parent_start_ms: float,
    parent_end_ms: float,
    parent_palette: Optional[TimelinePalette] = None,
    preserved_tweaks: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """Validate & normalize nested AI child clips (1-level nesting) and re-apply preserved tweaks."""
    if not isinstance(raw_children, list):
        return []
    valid_effects = {e["id"] for e in EFFECT_CATALOG if e["id"] != "custom_effect"}
    valid_blends = {"normal", "add", "screen", "multiply", "max", "min", "average", "mask", "unmask", "difference", "override"}
    child_tweaks = (preserved_tweaks or {}).get("children") or {}
    out: List[Dict[str, Any]] = []
    seen_keys: set[str] = set()

    for idx, item in enumerate(raw_children[:8]):
        if not isinstance(item, dict):
            continue
        raw_key = re.sub(r"[^a-zA-Z0-9_-]", "_", str(item.get("ai_child_key") or item.get("key") or f"part_{idx + 1}").strip())
        if not raw_key:
            raw_key = f"part_{idx + 1}"
        ckey = raw_key
        suffix = 2
        while ckey in seen_keys:
            ckey = f"{raw_key}_{suffix}"
            suffix += 1
        seen_keys.add(ckey)

        s_ms = float(item.get("start_ms", parent_start_ms))
        e_ms = float(item.get("end_ms", parent_end_ms))
        s_ms = max(parent_start_ms, min(parent_end_ms - 20.0, s_ms))
        e_ms = max(s_ms + 20.0, min(parent_end_ms, e_ms))

        eff_type = str(item.get("effect_type") or "ai_shader").strip().lower()
        code = str(item.get("ai_code") or item.get("code") or "").strip()
        sliders = _normalize_sliders(item.get("ai_sliders") or item.get("sliders"))
        if code:
            eff_type = "ai_shader"
            _dry_run_validate_shader(code, sliders)
        elif eff_type not in valid_effects or eff_type == "ai_shader":
            eff_type = "aurora"

        blend = str(item.get("blend_mode") or "normal").strip().lower()
        if blend not in valid_blends:
            blend = "normal"

        params = dict(item.get("params") or {}) if isinstance(item.get("params"), dict) else {}
        slider_vals = {s.id: s.default for s in sliders}
        if isinstance(item.get("ai_slider_values"), dict):
            slider_vals.update(item["ai_slider_values"])

        # Deterministically re-apply user-preserved tweaks for matching child key!
        user_mod_params: Dict[str, Any] = {}
        user_mod_timing = False
        tw = child_tweaks.get(ckey)
        if isinstance(tw, dict):
            if "start_ms" in tw and "end_ms" in tw:
                ts = max(parent_start_ms, min(parent_end_ms - 20.0, float(tw["start_ms"])))
                te = max(ts + 20.0, min(parent_end_ms, float(tw["end_ms"])))
                s_ms, e_ms = ts, te
                user_mod_timing = True
            for pk, pv in (tw.get("params") or {}).items():
                if eff_type == "ai_shader" and pk in slider_vals:
                    slider_vals[pk] = pv
                    user_mod_params[pk] = True
                elif eff_type != "ai_shader":
                    params[pk] = pv
                    user_mod_params[pk] = True

        pal = _palette_from_hex_list(item.get("palette"), parent_palette)
        child_clip = TimelineClip(
            id=f"ch_{ckey}_{idx}",
            track_id=str(item.get("track_id") or parent_track_id),
            layer=max(0, min(7, int(item.get("layer", idx % 2)))),
            start_ms=round(s_ms, 2),
            end_ms=round(e_ms, 2),
            effect_type=eff_type,
            label=str(item.get("label") or ckey.replace("_", " ").title()),
            params=params,
            palette=pal,
            layer_settings=TimelineLayerSettings(
                blend_mode=blend,  # type: ignore[arg-type]
                opacity=max(0.05, min(1.0, float(item.get("opacity", 1.0)))),
                fade_in_ms=max(0.0, float(item.get("fade_in_ms", 250.0))),
                fade_out_ms=max(0.0, float(item.get("fade_out_ms", 250.0))),
            ),
            ai_code=code,
            ai_sliders=sliders,
            ai_slider_values=slider_vals,
            ai_child_key=ckey,
            ai_user_modified_params=user_mod_params,
            ai_user_modified_timing=user_mod_timing,
        )
        out.append(child_clip.model_dump())
    return out


def _synthesize_builtin_multi_effect(prompt: str, context: Dict[str, Any], parent_track_id: str) -> Dict[str, Any]:
    """Offline 3-act choreographed nested AI multi-effect synthesizer (zero API key needed)."""
    timing = context.get("clip_timing") or {}
    s0 = float(timing.get("start_ms", 0.0))
    e0 = float(timing.get("end_ms", 12000.0))
    dur = max(600.0, e0 - s0)
    t1 = s0 + dur * 0.35
    t2 = s0 + dur * 0.68
    syn_drop = _synthesize_builtin_shader(prompt + " drop shockwave", context)
    return {
        "summary": f"3-stage choreographed AI sequence for '{(prompt or 'Light Show')[:48]}' (Intro -> Build -> Drop).",
        "code": "",
        "sliders": [],
        "children": [
            {
                "ai_child_key": "intro_atmosphere",
                "label": "Intro · Aurora Atmosphere",
                "track_id": parent_track_id,
                "start_ms": s0,
                "end_ms": t1 + dur * 0.08,
                "layer": 0,
                "blend_mode": "normal",
                "effect_type": "aurora",
                "params": {"speed": 0.9, "intensity": 1.6, "shimmer": 0.35},
                "palette": ["#00e1ff", "#6e44ff", "#00ff87"],
                "fade_in_ms": min(600.0, dur * 0.1),
                "fade_out_ms": min(500.0, dur * 0.08),
            },
            {
                "ai_child_key": "build_spirals",
                "label": "Build · Rising Spirals",
                "track_id": parent_track_id,
                "start_ms": t1,
                "end_ms": t2 + dur * 0.05,
                "layer": 1,
                "blend_mode": "screen",
                "effect_type": "spirals",
                "params": {"count": 4, "twist": 3.2, "thickness": 0.42, "speed": 3.4, "blend": True},
                "palette": ["#ff2e63", "#ff9500", "#ffe600"],
                "fade_in_ms": min(400.0, dur * 0.06),
                "fade_out_ms": min(300.0, dur * 0.05),
            },
            {
                "ai_child_key": "climax_shader",
                "label": "Climax · AI 3D Pulse Shader",
                "track_id": parent_track_id,
                "start_ms": t2,
                "end_ms": e0,
                "layer": 0,
                "blend_mode": "normal",
                "effect_type": "ai_shader",
                "ai_code": syn_drop["code"],
                "ai_sliders": syn_drop["sliders"],
                "palette": ["#00f5ff", "#ff0088", "#ffffff"],
                "fade_in_ms": min(250.0, dur * 0.04),
                "fade_out_ms": min(450.0, dur * 0.08),
            },
        ],
    }


def _apply_outer_preserved_tweaks(
    sliders: List[ShaderParamSpec],
    slider_values: Dict[str, Any],
    preserved_tweaks: Optional[Dict[str, Any]],
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Re-apply user-tweaked outer slider values onto regenerated sliders."""
    out_vals = dict(slider_values)
    out_mod: Dict[str, Any] = {}
    outer_tw = (preserved_tweaks or {}).get("outer_sliders") or {}
    valid_ids = {s.id for s in sliders}
    for k, v in outer_tw.items():
        if k in valid_ids:
            out_vals[k] = v
            out_mod[k] = True
    return out_vals, out_mod


def validate_and_normalize_ai_result(
    raw: Dict[str, Any],
    mode: str = "single_shader",
    parent_track_id: str = "trk_all",
    parent_start_ms: float = 0.0,
    parent_end_ms: float = 10000.0,
    parent_palette: Optional[TimelinePalette] = None,
    preserved_tweaks: Optional[Dict[str, Any]] = None,
    provider_label: str = "antigravity_chat",
) -> Dict[str, Any]:
    """AST-validate & dry-run test ANY AI output (from LLM, Ollama, or Antigravity skill)."""
    if mode == "studio_effect":
        raw_layers = raw.get("layers")
        sliders = _normalize_sliders(raw.get("sliders"))
        layers_out: List[Dict[str, Any]] = []
        valid_blends = {"normal", "add", "screen", "multiply", "max", "min", "average", "mask", "unmask", "difference", "override"}
        if isinstance(raw_layers, list) and raw_layers:
            for li, item in enumerate(raw_layers[:6]):
                if not isinstance(item, dict):
                    continue
                sk = str(item.get("source_kind") or ("shader" if item.get("shader_code") or item.get("code") else "builtin")).lower()
                code = str(item.get("shader_code") or item.get("code") or "").strip()
                if sk == "shader" or code:
                    _dry_run_validate_shader(code, sliders)
                    sk = "shader"
                bl = str(item.get("blend_mode") or "normal").lower()
                if bl not in valid_blends:
                    bl = "normal"
                seg_raw = item.get("segment") if isinstance(item.get("segment"), dict) else {}
                seg = EffectSegmentConfig(**{k: v for k, v in seg_raw.items() if k in EffectSegmentConfig.model_fields})
                lay = EffectLayerDef(
                    id=f"lay_ai_{li}",
                    name=str(item.get("name") or f"Layer {li + 1}"),
                    source_kind=sk,  # type: ignore[arg-type]
                    effect_type=str(item.get("effect_type") or "aurora"),
                    params=dict(item.get("params") or {}) if isinstance(item.get("params"), dict) else {},
                    shader_code=code,
                    palette=_palette_from_hex_list(item.get("palette"), parent_palette),
                    blend_mode=bl,  # type: ignore[arg-type]
                    opacity=max(0.05, min(1.0, float(item.get("opacity", 1.0)))),
                    speed=max(0.1, min(6.0, float(item.get("speed", 1.0)))),
                    segment=seg,
                )
                layers_out.append(lay.model_dump())
        elif raw.get("code"):
            code = str(raw["code"])
            _dry_run_validate_shader(code, sliders)
            layers_out.append(
                EffectLayerDef(
                    id="lay_ai_0",
                    name="AI Shader Layer",
                    source_kind="shader",
                    shader_code=code,
                    palette=_palette_from_hex_list(raw.get("palette"), parent_palette),
                ).model_dump()
            )
        if not layers_out:
            raise ShaderSecurityError("Studio AI result produced no valid layers or shader code")
        return {
            "ok": True,
            "mode": "studio_effect",
            "provider": provider_label,
            "name": str(raw.get("name") or "AI Studio Effect")[:64],
            "description": str(raw.get("description") or raw.get("summary") or "AI-authored multi-layer effect"),
            "accent_color": str(raw.get("accent_color") or "#d66bff"),
            "sliders": [s.model_dump() for s in sliders],
            "slider_values": {s.id: s.default for s in sliders},
            "layers": layers_out,
        }

    # Sequencer clip (single_shader or multi_effect)
    code = str(raw.get("code") or "").strip()
    sliders = _normalize_sliders(raw.get("sliders"))
    if code:
        _dry_run_validate_shader(code, sliders)
    children = _normalize_ai_children(
        raw.get("children"),
        parent_track_id=parent_track_id,
        parent_start_ms=parent_start_ms,
        parent_end_ms=parent_end_ms,
        parent_palette=parent_palette,
        preserved_tweaks=preserved_tweaks,
    )
    if not code and not children:
        raise ShaderSecurityError("AI response must provide either valid `code` or at least one valid child in `children`")

    base_vals = {s.id: s.default for s in sliders}
    merged_vals, user_mod = _apply_outer_preserved_tweaks(sliders, base_vals, preserved_tweaks)
    return {
        "ok": True,
        "mode": "multi_effect" if children else "single_shader",
        "provider": provider_label,
        "summary": str(raw.get("summary") or "Custom AI Shader"),
        "code": code,
        "sliders": [s.model_dump() for s in sliders],
        "slider_values": merged_vals,
        "user_modified_params": user_mod,
        "children": children,
    }


async def generate_ai_shader(
    prompt: str,
    context: Dict[str, Any],
    ai_cfg: Dict[str, Any],
    mode: str = "single_shader",
    parent_track_id: str = "trk_all",
    parent_palette: Optional[TimelinePalette] = None,
) -> Dict[str, Any]:
    """Generate, AST-validate, and dry-run test a shader, nested multi-effect clip, or Studio effect."""
    provider = str(ai_cfg.get("provider") or "builtin").lower()
    model = str(ai_cfg.get("model") or "gemini-2.5-flash")
    base_url = str(ai_cfg.get("base_url") or "")
    api_key = str(ai_cfg.get("api_key") or "")
    ollama_url = str(ai_cfg.get("ollama_url") or "http://127.0.0.1:11434")
    ollama_model = str(ai_cfg.get("ollama_model") or "qwen2.5-coder:1.5b")

    if provider == "gemini_flash_lite":
        provider = "gemini"
        model = "gemini-2.5-flash-lite"
        api_key = str(ai_cfg.get("gemini_api_key") or api_key)

    timing = context.get("clip_timing") or {}
    p_start = float(timing.get("start_ms", 0.0))
    p_end = float(timing.get("end_ms", 12000.0))
    preserved = context.get("preserved_user_tweaks")

    if mode == "multi_effect":
        sys_prompt = MULTI_EFFECT_SYSTEM_PROMPT
        schema_hint = "Return ONLY valid JSON with `summary`, `sliders`, `code`, and `children`."
        if provider == "ollama_local":
            schema_hint += " For fast reliable local output, compose `children` primarily from built-in `effect_type` catalog IDs (e.g. aurora, pacifica, spirals, shockwave, fire2012, strobe, video_ambilight) with rich palettes & params."
    elif mode == "studio_effect":
        sys_prompt = STUDIO_EFFECT_SYSTEM_PROMPT
        schema_hint = "Return ONLY valid JSON with `name`, `description`, `accent_color`, `sliders`, and `layers`."
    else:
        sys_prompt = SHADER_SYSTEM_PROMPT
        schema_hint = "Return ONLY valid JSON with `summary`, `sliders`, and `code`."

    ctx_limit = 5500 if provider == "ollama_local" else 14000
    user_msg = (
        f"USER PROMPT:\n{prompt.strip()}\n\n"
        f"FULL ROOM, TIMELINE, MODEL, AUDIO, VIDEO & STEM CONTEXT (JSON):\n"
        f"{json.dumps(context, indent=2)[:ctx_limit]}\n\n"
        f"{schema_hint}"
    )

    use_remote = (
        (provider == "gemini" and bool(api_key))
        or (provider == "openai_compat" and (bool(api_key) or bool(base_url)))
        or (provider == "ollama_local")
    )

    used_provider = "builtin"
    last_err = ""

    if use_remote:
        for attempt in range(2):
            try:
                msg = user_msg if attempt == 0 else (
                    f"{user_msg}\n\nYour previous attempt failed validation with error:\n{last_err}\n"
                    f"Fix the JSON / shader code so it passes AST sandbox validation and returns finite (N,3) float32 RGB in [0,1]."
                )
                if provider == "ollama_local":
                    raw_txt = await OllamaManager.generate_json(
                        model=ollama_model,
                        system_prompt=sys_prompt,
                        user_msg=msg,
                        base_url=ollama_url,
                        num_thread=3,
                        keep_alive="5m",
                    )
                    used_provider = f"ollama_local:{ollama_model}"
                elif provider == "gemini":
                    raw_txt = await _call_gemini(api_key, model, msg, system_prompt=sys_prompt)
                    used_provider = f"gemini:{model}"
                else:
                    raw_txt = await _call_openai_compat(api_key, model, base_url, msg, system_prompt=sys_prompt)
                    used_provider = f"openai_compat:{model}"
                parsed = _extract_json_block(raw_txt)
                return validate_and_normalize_ai_result(
                    raw=parsed,
                    mode=mode,
                    parent_track_id=parent_track_id,
                    parent_start_ms=p_start,
                    parent_end_ms=p_end,
                    parent_palette=parent_palette,
                    preserved_tweaks=preserved,
                    provider_label=used_provider,
                )
            except Exception as exc:
                last_err = str(exc)
                logger.warning("AI generation attempt %d failed (%s): %s", attempt + 1, provider, exc)

    # Fallback / Built-in Procedural Synthesizer (guaranteed valid & silky high-FPS)
    fb_label = "builtin" + (f" (fallback: {last_err[:80]})" if last_err else "")
    if mode == "multi_effect":
        syn = _synthesize_builtin_multi_effect(prompt, context, parent_track_id)
    elif mode == "studio_effect":
        sh = _synthesize_builtin_shader(prompt, context)
        syn = {
            "name": (prompt.strip()[:36] or "AI Studio Effect").title(),
            "description": sh.get("summary", "Procedural AI Studio Effect"),
            "accent_color": "#00f5ff",
            "sliders": sh.get("sliders", []),
            "layers": [
                {
                    "name": "AI Shader Layer",
                    "source_kind": "shader",
                    "shader_code": sh["code"],
                    "blend_mode": "normal",
                    "opacity": 1.0,
                    "palette": context.get("active_palette_hex") or ["#00f5ff", "#6e56ff", "#ff0088"],
                }
            ],
        }
    else:
        syn = _synthesize_builtin_shader(prompt, context)

    return validate_and_normalize_ai_result(
        raw=syn,
        mode=mode,
        parent_track_id=parent_track_id,
        parent_start_ms=p_start,
        parent_end_ms=p_end,
        parent_palette=parent_palette,
        preserved_tweaks=preserved,
        provider_label=fb_label,
    )
