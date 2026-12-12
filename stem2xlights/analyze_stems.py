#!/usr/bin/env python3
"""Analyze Demucs-separated stems into a compact, LLM-friendly musical score JSON + text summary.

Extracts:
- Exact tempo (BPM), beat grid, and 4/4 bar grid (with optional bar anchor timestamp)
- Drum sub-bands: kick (<140 Hz), snare/tom/PVC mid (160-2400 Hz), cymbal/hihat (>4500 Hz)
- Per-stem onset hits (timestamp_ms + strength 0..1) and active phrase spans
- Bar-by-bar energy & dominant-instrument timeline
- Automatic section segmentation (intro / groove / buildup / drop / breakdown / outro)

Usage:
    python analyze_stems.py ./stems/my_song --out ./stems/my_song/analysis.json --anchor-bar-ms 26160
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import librosa
import numpy as np
import soundfile as sf
from scipy.signal import butter, sosfiltfilt


def load_mono(path: Path, target_sr: int = 22050) -> Tuple[np.ndarray, int]:
    data, sr = sf.read(str(path), dtype="float32", always_2d=True)
    mono = data.mean(axis=1)
    if sr != target_sr:
        mono = librosa.resample(mono, orig_sr=sr, target_sr=target_sr)
        sr = target_sr
    return mono, sr


def bandpass(y: np.ndarray, sr: int, low: Optional[float], high: Optional[float], order: int = 4) -> np.ndarray:
    nyq = sr * 0.5
    if low is not None and high is not None:
        sos = butter(order, [low / nyq, min(0.99, high / nyq)], btype="bandpass", output="sos")
    elif low is not None:
        sos = butter(order, low / nyq, btype="highpass", output="sos")
    elif high is not None:
        sos = butter(order, min(0.99, high / nyq), btype="lowpass", output="sos")
    else:
        return y
    return sosfiltfilt(sos, y).astype(np.float32)


def detect_hits(
    y: np.ndarray,
    sr: int,
    hop_length: int = 256,
    min_sep_ms: int = 90,
    delta: float = 0.12,
    rel_rms_floor: float = 0.08,
) -> List[Dict[str, Any]]:
    """Detect musical onset hits with normalized strength [0..1]."""
    rms_all = float(np.sqrt(np.mean(y ** 2)))
    if rms_all < 1e-5:
        return []

    onset_env = librosa.onset.onset_strength(y=y, sr=sr, hop_length=hop_length)
    peak = float(np.max(onset_env))
    if peak <= 1e-6:
        return []
    env_norm = onset_env / peak

    wait_frames = max(1, int((min_sep_ms / 1000.0) * sr / hop_length))
    frames = librosa.util.peak_pick(
        env_norm,
        pre_max=max(2, wait_frames // 2),
        post_max=max(2, wait_frames // 2),
        pre_avg=max(4, wait_frames),
        post_avg=max(4, wait_frames),
        delta=delta,
        wait=wait_frames,
    )

    rms_curve = librosa.feature.rms(y=y, frame_length=1024, hop_length=hop_length)[0]
    rms_peak = float(np.max(rms_curve)) or 1.0

    hits: List[Dict[str, Any]] = []
    for f in frames:
        local_rms = float(rms_curve[min(f, len(rms_curve) - 1)]) / rms_peak
        if local_rms < rel_rms_floor:
            continue
        t_ms = int(round((f * hop_length / sr) * 1000.0))
        strength = round(float(0.6 * env_norm[f] + 0.4 * local_rms), 3)
        hits.append({"ms": t_ms, "strength": min(1.0, strength)})
    return hits


def detect_phrase_spans(
    y: np.ndarray,
    sr: int,
    hop_length: int = 512,
    thresh_ratio: float = 0.16,
    min_dur_ms: int = 450,
    merge_gap_ms: int = 400,
) -> List[Dict[str, Any]]:
    """Find contiguous active phrase spans (e.g. vocal lines, guitar riffs, synth pads)."""
    rms = librosa.feature.rms(y=y, frame_length=2048, hop_length=hop_length)[0]
    peak = float(np.percentile(rms, 99)) if len(rms) else 0.0
    if peak < 1e-4:
        return []

    norm = rms / peak
    active = norm >= thresh_ratio
    raw_spans: List[Tuple[int, int]] = []
    in_span = False
    start_f = 0
    for i, flag in enumerate(active):
        if flag and not in_span:
            start_f = i
            in_span = True
        elif not flag and in_span:
            raw_spans.append((start_f, i))
            in_span = False
    if in_span:
        raw_spans.append((start_f, len(active) - 1))

    # Convert to ms and merge small gaps
    ms_per_frame = (hop_length / sr) * 1000.0
    merged: List[List[int]] = []
    for sf_i, ef_i in raw_spans:
        s_ms = int(round(sf_i * ms_per_frame))
        e_ms = int(round(ef_i * ms_per_frame))
        if merged and (s_ms - merged[-1][1]) <= merge_gap_ms:
            merged[-1][1] = e_ms
        else:
            merged.append([s_ms, e_ms])

    out: List[Dict[str, Any]] = []
    for s_ms, e_ms in merged:
        if e_ms - s_ms < min_dur_ms:
            continue
        sf_i = max(0, int(s_ms / ms_per_frame))
        ef_i = min(len(norm), max(sf_i + 1, int(e_ms / ms_per_frame)))
        seg = norm[sf_i:ef_i]
        out.append(
            {
                "start_ms": s_ms,
                "end_ms": e_ms,
                "avg_energy": round(float(np.mean(seg)), 3),
                "peak_energy": round(float(np.max(seg)), 3),
            }
        )
    return out


def frame_rms_curve(y: np.ndarray, sr: int, hop_length: int = 512) -> Tuple[np.ndarray, float]:
    rms = librosa.feature.rms(y=y, frame_length=2048, hop_length=hop_length)[0]
    p98 = float(np.percentile(rms, 98)) if len(rms) else 0.0
    norm = np.clip(rms / p98, 0.0, 1.0) if p98 > 1e-5 else np.zeros_like(rms)
    ms_per_frame = (hop_length / sr) * 1000.0
    return norm, ms_per_frame


def mean_in_window(curve: np.ndarray, ms_per_frame: float, s_ms: int, e_ms: int) -> float:
    i0 = max(0, int(s_ms / ms_per_frame))
    i1 = min(len(curve), max(i0 + 1, int(e_ms / ms_per_frame)))
    if i0 >= len(curve):
        return 0.0
    return float(np.mean(curve[i0:i1]))


def analyze_stems(
    stems_dir: Path,
    out_json: Path,
    anchor_bar_ms: Optional[int] = None,
    beats_per_bar: int = 4,
) -> Dict[str, Any]:
    sr = 22050
    mix_path = stems_dir / "mix.wav"
    if not mix_path.exists():
        raise FileNotFoundError(f"Expected mix.wav inside {stems_dir}")

    print(f"[analyze_stems] Loading stems from {stems_dir}...")
    mix_y, sr = load_mono(mix_path, sr)
    duration_ms = int(round((len(mix_y) / sr) * 1000.0))

    stem_names = ["drums", "bass", "vocals", "guitar", "piano", "other"]
    stems_audio: Dict[str, np.ndarray] = {}
    for name in stem_names:
        p = stems_dir / f"{name}.wav"
        if p.exists():
            stems_audio[name], _ = load_mono(p, sr)

    # Beat tracking on drums + mix for tighter lock
    beat_src = stems_audio.get("drums", mix_y)
    if float(np.sqrt(np.mean(beat_src ** 2))) < 0.005:
        beat_src = mix_y
    tempo_arr, beat_frames = librosa.beat.beat_track(y=beat_src, sr=sr, hop_length=256)
    bpm = float(np.atleast_1d(tempo_arr)[0])
    beats_ms = [int(round(t * 1000.0)) for t in librosa.frames_to_time(beat_frames, sr=sr, hop_length=256)]

    # Build regular bar grid anchored to existing sequence downbeat (if provided) or first strong beat
    beat_period_ms = 60000.0 / bpm if bpm > 30 else 500.0
    bar_period_ms = beat_period_ms * beats_per_bar

    if anchor_bar_ms is not None:
        # Step backwards from anchor_bar_ms to start of song, snapping to nearest tracked beat when close
        first_bar = anchor_bar_ms
        while first_bar - bar_period_ms >= 0:
            first_bar -= bar_period_ms
        bars_ms: List[int] = []
        t = first_bar
        while t < duration_ms:
            # Snap softly to nearest tracked beat within 55ms so live rock tempo drift stays dead-locked!
            if beats_ms:
                nearest = min(beats_ms, key=lambda b: abs(b - t))
                if abs(nearest - t) <= 55:
                    t = nearest
            bars_ms.append(int(round(t)))
            t += bar_period_ms
    else:
        bars_ms = beats_ms[::beats_per_bar] if beats_ms else list(range(0, duration_ms, int(bar_period_ms)))

    # Drum sub-band analysis (Kick / Snare+PVC Mid / Hi-hat+Cymbal)
    drum_subbands: Dict[str, List[Dict[str, Any]]] = {"kick": [], "snare_mid": [], "cymbal_hi": []}
    sub_curves: Dict[str, Tuple[np.ndarray, float]] = {}
    if "drums" in stems_audio:
        d = stems_audio["drums"]
        kick_y = bandpass(d, sr, None, 140.0)
        snare_y = bandpass(d, sr, 170.0, 2600.0)
        hihat_y = bandpass(d, sr, 4800.0, 10500.0)
        drum_subbands["kick"] = detect_hits(kick_y, sr, min_sep_ms=110, delta=0.10, rel_rms_floor=0.10)
        drum_subbands["snare_mid"] = detect_hits(snare_y, sr, min_sep_ms=95, delta=0.11, rel_rms_floor=0.10)
        drum_subbands["cymbal_hi"] = detect_hits(hihat_y, sr, min_sep_ms=110, delta=0.14, rel_rms_floor=0.12)
        sub_curves["kick"] = frame_rms_curve(kick_y, sr)
        sub_curves["snare_mid"] = frame_rms_curve(snare_y, sr)
        sub_curves["cymbal_hi"] = frame_rms_curve(hihat_y, sr)

    # Per-stem curves, hits, and phrase spans
    mix_curve, mix_mpf = frame_rms_curve(mix_y, sr)
    stem_data: Dict[str, Any] = {}
    stem_curves: Dict[str, Tuple[np.ndarray, float]] = {}
    for name, y in stems_audio.items():
        curve, mpf = frame_rms_curve(y, sr)
        stem_curves[name] = (curve, mpf)
        hits = detect_hits(y, sr, min_sep_ms=120, delta=0.13, rel_rms_floor=0.12)
        spans = detect_phrase_spans(y, sr)
        stem_data[name] = {
            "rms_overall": round(float(np.sqrt(np.mean(y ** 2))), 4),
            "hit_count": len(hits),
            "hits": hits,
            "phrase_spans": spans,
        }

    # Bar-by-bar musical score
    bars_info: List[Dict[str, Any]] = []
    for idx, b_start in enumerate(bars_ms):
        b_end = bars_ms[idx + 1] if idx + 1 < len(bars_ms) else duration_ms
        mix_e = round(mean_in_window(mix_curve, mix_mpf, b_start, b_end), 3)
        energies: Dict[str, float] = {}
        for sname, (crv, mpf) in stem_curves.items():
            energies[sname] = round(mean_in_window(crv, mpf, b_start, b_end), 3)
        for sb_name, (crv, mpf) in sub_curves.items():
            energies[sb_name] = round(mean_in_window(crv, mpf, b_start, b_end), 3)

        k_hits = [h for h in drum_subbands["kick"] if b_start <= h["ms"] < b_end]
        s_hits = [h for h in drum_subbands["snare_mid"] if b_start <= h["ms"] < b_end]
        o_hits = [h for h in stem_data.get("other", {}).get("hits", []) if b_start <= h["ms"] < b_end]
        g_hits = [h for h in stem_data.get("guitar", {}).get("hits", []) if b_start <= h["ms"] < b_end]

        dominant = sorted(
            [k for k in ("drums", "bass", "vocals", "guitar", "piano", "other") if energies.get(k, 0) >= 0.25],
            key=lambda k: energies[k],
            reverse=True,
        )

        # Classify bar character
        if mix_e < 0.14:
            mood = "quiet"
        elif mix_e >= 0.68 and energies.get("drums", 0) >= 0.45 and (energies.get("guitar", 0) >= 0.45 or energies.get("bass", 0) >= 0.55):
            mood = "chorus_drop"
        elif energies.get("drums", 0) >= 0.45 and energies.get("guitar", 0) < 0.35:
            mood = "drum_groove"
        elif mix_e >= 0.45:
            mood = "energetic"
        else:
            mood = "verse_mid"

        bars_info.append(
            {
                "bar": idx + 1,
                "start_ms": b_start,
                "end_ms": b_end,
                "energy": mix_e,
                "mood": mood,
                "stem_energy": energies,
                "dominant": dominant,
                "kick_count": len(k_hits),
                "snare_count": len(s_hits),
                "other_hits": len(o_hits),
                "guitar_hits": len(g_hits),
            }
        )

    # Merge adjacent bars with same mood into high-level sections (smoothing 1-bar blips)
    sections: List[Dict[str, Any]] = []
    for b in bars_info:
        if sections and sections[-1]["mood"] == b["mood"]:
            sec = sections[-1]
            sec["end_ms"] = b["end_ms"]
            sec["bar_end"] = b["bar"]
            sec["_energies"].append(b["energy"])
            for d_name in b["dominant"]:
                sec["_dom"][d_name] = sec["_dom"].get(d_name, 0) + 1
        else:
            dom_map = {d_name: 1 for d_name in b["dominant"]}
            sections.append(
                {
                    "mood": b["mood"],
                    "bar_start": b["bar"],
                    "bar_end": b["bar"],
                    "start_ms": b["start_ms"],
                    "end_ms": b["end_ms"],
                    "_energies": [b["energy"]],
                    "_dom": dom_map,
                }
            )
    for sec in sections:
        sec["avg_energy"] = round(float(np.mean(sec.pop("_energies"))), 3)
        dom_counts = sec.pop("_dom")
        sec["dominant"] = sorted(dom_counts.keys(), key=lambda k: dom_counts[k], reverse=True)[:4]

    result = {
        "duration_ms": duration_ms,
        "bpm": round(bpm, 2),
        "beats_per_bar": beats_per_bar,
        "beats_ms": beats_ms,
        "bars_ms": bars_ms,
        "sections": sections,
        "bars": bars_info,
        "drum_subbands": drum_subbands,
        "stems": stem_data,
    }

    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(json.dumps(result, indent=2), encoding="utf-8")

    # Also write compact human/LLM readable text summary right alongside JSON
    summary_path = out_json.with_suffix(".summary.txt")
    lines = [
        f"SONG ANALYSIS SUMMARY — Duration: {duration_ms/1000:.2f}s | BPM: {bpm:.2f} | Bars: {len(bars_info)}",
        "",
        "=== HIGH-LEVEL SECTIONS ===",
    ]
    for s in sections:
        lines.append(
            f"  Bars {s['bar_start']:3d}-{s['bar_end']:3d} ({s['start_ms']/1000:6.2f}s - {s['end_ms']/1000:6.2f}s) "
            f"[{s['mood']:11s}] E={s['avg_energy']:.2f} dom={','.join(s['dominant'])}"
        )
    lines.append("")
    lines.append("=== BAR-BY-BAR TIMELINE ===")
    lines.append("Bar | Time (s)        | Mood        | Mix  | Drm  Kck Snr | Bas  Gtr  Voc  Oth  Pno | Hits(K/S/O)")
    for b in bars_info:
        se = b["stem_energy"]
        lines.append(
            f"{b['bar']:3d} | {b['start_ms']/1000:6.2f}-{b['end_ms']/1000:6.2f}s | {b['mood']:11s} | "
            f"{b['energy']:.2f} | {se.get('drums',0):.2f} {se.get('kick',0):.2f} {se.get('snare_mid',0):.2f} | "
            f"{se.get('bass',0):.2f} {se.get('guitar',0):.2f} {se.get('vocals',0):.2f} {se.get('other',0):.2f} {se.get('piano',0):.2f} | "
            f"{b['kick_count']:2d}/{b['snare_count']:2d}/{b['other_hits']:2d}"
        )

    summary_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"[analyze_stems] Wrote {out_json} and {summary_path}")
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description="Analyze extracted stems for LLM xLights sequencing")
    parser.add_argument("stems_dir", type=Path, help="Folder containing mix.wav, drums.wav, bass.wav, etc.")
    parser.add_argument("--out", "-o", type=Path, required=True, help="Output analysis JSON path")
    parser.add_argument(
        "--anchor-bar-ms",
        type=int,
        default=None,
        help="Optional known downbeat timestamp (ms) to align the bar grid to an existing sequence",
    )
    parser.add_argument("--beats-per-bar", type=int, default=4)
    args = parser.parse_args()
    analyze_stems(args.stems_dir, args.out, anchor_bar_ms=args.anchor_bar_ms, beats_per_bar=args.beats_per_bar)


if __name__ == "__main__":
    main()
