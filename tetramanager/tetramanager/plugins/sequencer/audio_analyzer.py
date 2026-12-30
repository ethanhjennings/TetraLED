"""Fast Audio & Stem Analyzer (ffmpeg -> NumPy, Cached JSON) for TetraLED Sequencer."""

from __future__ import annotations

import bisect
import hashlib
import json
import logging
import math
import os
import subprocess
from typing import Any, Dict, List, Optional

import numpy as np

logger = logging.getLogger(__name__)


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


