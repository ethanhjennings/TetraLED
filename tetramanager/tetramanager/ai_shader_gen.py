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

from .models import SequenceProject, ShaderParamSpec, TimelineClip
from .sequencer_effects import ShaderSecurityError, active_palette_array, eval_ai_shader, validate_shader_ast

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
    prev_mag = None
    chunk = 2048
    for i0 in range(0, n_frames, chunk):
        i1 = min(n_frames, i0 + chunk)
        spec = np.abs(np.fft.rfft(frames[i0:i1] * hann[None, :], axis=1)).astype(np.float32)
        bass_arr[i0:i1] = np.mean(spec[:, bass_mask], axis=1)
        mid_arr[i0:i1] = np.mean(spec[:, mid_mask], axis=1)
        high_arr[i0:i1] = np.mean(spec[:, high_mask], axis=1)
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

        beat_period = 60000.0 / max(40.0, self.bpm)
        beat_f = ((t_ms - self.beat_offset_ms) / beat_period)
        beat_phase = beat_f - math.floor(beat_f)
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
            "beat_phase": beat_phase,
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
   - `np` (safe math subset: `sin, cos, tan, arctan2, exp, log, sqrt, abs, power, mod, floor, ceil, clip, where, minimum, maximum, zeros, ones, zeros_like, ones_like, stack, interp, pi`)
   - Helpers: `sin, cos, tan, atan2, exp, sqrt, abs, clip, clamp, where, floor, ceil, mod, fract, lerp, mix, smoothstep, smootherstep, noise3d(x, y, z), dist3d(x, y, z, cx, cy, cz), hsv(h, s, v), hex_rgb('#rrggbb'), pi, tau`
5. `ctx` dictionary keys available every frame:
   - Spatial 3D & 1D arrays (shape `(N,)` float32): `ctx['x']`, `ctx['y']`, `ctx['z']` (calibrated 3D room coordinates in `[-1, 1]`), `ctx['u']` (0..1 along strip), `ctx['v']` (0..1 vertical/secondary), `ctx['idx']` (`0..N-1`), `ctx['count']` (`int N`)
   - Exact timing: `ctx['t']` (show time in sec), `ctx['local_t']` (clip local sec), `ctx['progress']` (0..1 across clip), `ctx['duration']` (clip sec), `ctx['frame']` (exact integer frame), `ctx['fps']` (e.g. 60 or 100)
   - Music & Stems: `ctx['bpm']`, `ctx['beat']` (0..1 beat phase), `ctx['beat_pulse']` (0..1 sharp beat decay), `ctx['bass']`, `ctx['mid']`, `ctx['high']`, `ctx['rms']`, `ctx['onset']`, `ctx['stem'](name)` (e.g. `'kick'`, `'snare'`, `'hihat'`, `'vocals'`, `'bass'`, `'synth'`), `ctx['audio']`
   - Colors: `ctx['palette'](v, cyclic=True)` -> `(N, 3)` float32 sampled from the clip's active 8-color palette; `ctx['colors']` -> `(K, 3)` active swatches
   - Dynamic user sliders: `ctx['p']` (dict of slider values keyed by your generated slider `id`s! Always read with `.get('id', default)`).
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


def build_shader_llm_context(
    project: SequenceProject,
    clip: TimelineClip,
    room_models: List[Dict[str, Any]],
    audio_analysis: Optional[Dict[str, Any]] = None,
    has_3d_map: bool = False,
) -> Dict[str, Any]:
    """Assemble full timeline, model, song, beat, stem & spatial context for the LLM."""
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
    beats_in_clip: List[int] = []
    onsets_in_clip: List[int] = []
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

    return {
        "song": {
            "project_name": project.name,
            "media_file": project.media_file or "none",
            "bpm": float((audio_analysis or {}).get("bpm") or project.bpm),
            "duration_ms": project.duration_ms,
            "fps": project.fps,
            "has_audio_analysis": bool(audio_analysis and audio_analysis.get("has_audio")),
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
        "existing_code": clip.ai_code if clip.ai_code else None,
        "existing_sliders": [s.model_dump() for s in clip.ai_sliders] if clip.ai_sliders else None,
    }


def _dry_run_validate_shader(code: str, sliders: List[ShaderParamSpec]) -> None:
    """AST-check + execute shader on synthetic 64-LED 3D geometry at multiple timestamps."""
    validate_shader_ast(code)
    n = 64
    u = np.linspace(0.0, 1.0, n, dtype=np.float32)
    ang = u * 8.0
    xyz = np.stack([np.cos(ang), u * 2.0 - 1.0, np.sin(ang)], axis=-1).astype(np.float32)
    pal = np.array([[1.0, 0.2, 0.4], [0.0, 0.85, 1.0], [1.0, 0.85, 0.2]], dtype=np.float32)
    vals = {s.id: s.default for s in sliders}
    audio = {"has_audio": True, "bpm": 128.0, "bass": 0.7, "mid": 0.5, "high": 0.6, "rms": 0.65, "beat_phase": 0.15, "beat_pulse": 0.8, "onset": 0.5, "stems": {"kick": 0.8, "snare": 0.4, "vocals": 0.6}}
    for prog, lt in ((0.0, 0.0), (0.5, 2.0), (1.0, 4.0)):
        out = eval_ai_shader(
            code=code, x=xyz[:, 0], y=xyz[:, 1], z=xyz[:, 2], u=u, v=u,
            t_sec=lt + 10.0, local_t=lt, progress=prog, duration_sec=4.0,
            frame_idx=int(lt * 60), fps=60, pal_arr=pal, slider_values=vals,
            audio_state=audio, model_name="DryRun",
        )
        if out.shape != (n, 3) or not np.isfinite(out).all():
            raise ShaderSecurityError("Shader output contained NaN/Inf or wrong shape")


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


async def _call_gemini(api_key: str, model: str, user_msg: str) -> str:
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    body = {
        "systemInstruction": {"parts": [{"text": SHADER_SYSTEM_PROMPT}]},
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


async def _call_openai_compat(api_key: str, model: str, base_url: str, user_msg: str) -> str:
    root = (base_url or "https://api.openai.com/v1").rstrip("/")
    url = f"{root}/chat/completions"
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    body = {
        "model": model or "gpt-4o-mini",
        "temperature": 0.65,
        "messages": [
            {"role": "system", "content": SHADER_SYSTEM_PROMPT},
            {"role": "user", "content": user_msg},
        ],
    }
    async with httpx.AsyncClient(timeout=45.0) as client:
        resp = await client.post(url, headers=headers, json=body)
        resp.raise_for_status()
        data = resp.json()
    choices = data.get("choices") or []
    return str(((choices[0].get("message") or {}).get("content", "")) if choices else "")


async def generate_ai_shader(
    prompt: str,
    context: Dict[str, Any],
    ai_cfg: Dict[str, Any],
) -> Dict[str, Any]:
    """Generate, AST-validate, and dry-run test a custom high-FPS AI Shader."""
    provider = str(ai_cfg.get("provider") or "builtin").lower()
    model = str(ai_cfg.get("model") or "gemini-2.5-flash")
    base_url = str(ai_cfg.get("base_url") or "")
    api_key = str(ai_cfg.get("api_key") or "")

    use_remote = (provider == "gemini" and bool(api_key)) or (
        provider == "openai_compat" and (bool(api_key) or bool(base_url))
    )

    user_msg = (
        f"USER SHADER PROMPT:\n{prompt.strip()}\n\n"
        f"FULL TIMELINE, MODEL, AUDIO & STEM CONTEXT (JSON):\n"
        f"{json.dumps(context, indent=2)[:12000]}\n\n"
        f"Return ONLY valid JSON with `summary`, `sliders`, and `code`."
    )

    used_provider = "builtin"
    last_err = ""

    if use_remote:
        for attempt in range(2):
            try:
                msg = user_msg if attempt == 0 else (
                    f"{user_msg}\n\nYour previous attempt failed validation with error:\n{last_err}\n"
                    f"Fix the shader code so it passes AST sandbox validation and returns finite (N,3) float32 RGB in [0,1]."
                )
                if provider == "gemini":
                    raw_txt = await _call_gemini(api_key, model, msg)
                    used_provider = f"gemini:{model}"
                else:
                    raw_txt = await _call_openai_compat(api_key, model, base_url, msg)
                    used_provider = f"openai_compat:{model}"
                parsed = _extract_json_block(raw_txt)
                code = str(parsed.get("code") or "")
                sliders = _normalize_sliders(parsed.get("sliders"))
                _dry_run_validate_shader(code, sliders)
                return {
                    "ok": True,
                    "provider": used_provider,
                    "summary": str(parsed.get("summary") or "Custom AI Shader"),
                    "code": code,
                    "sliders": [s.model_dump() for s in sliders],
                    "slider_values": {s.id: s.default for s in sliders},
                }
            except Exception as exc:
                last_err = str(exc)
                logger.warning("Remote AI shader attempt %d failed (%s): %s", attempt + 1, provider, exc)

    # Fallback / Built-in Procedural Synthesizer (guaranteed valid & silky high-FPS)
    syn = _synthesize_builtin_shader(prompt, context)
    sliders = _normalize_sliders(syn.get("sliders"))
    code = str(syn["code"])
    _dry_run_validate_shader(code, sliders)
    return {
        "ok": True,
        "provider": "builtin" + (f" (fallback: {last_err[:80]})" if last_err else ""),
        "summary": str(syn.get("summary") or "Procedural AI Shader"),
        "code": code,
        "sliders": [s.model_dump() for s in sliders],
        "slider_values": {s.id: s.default for s in sliders},
    }
