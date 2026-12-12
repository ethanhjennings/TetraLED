#!/usr/bin/env python3
"""Extract isolated musical stems (drums, bass, vocals, guitar, piano, other) using Demucs.

Uses Demucs directly via PyTorch + soundfile (avoiding torchaudio/torchcodec backend
breakages) and automatically accelerates on NVIDIA CUDA GPUs when available.

Usage:
    python extract_stems.py song.mp3 --out ./stems/my_song --model htdemucs_6s
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Dict

import numpy as np
import soundfile as sf
import torch
from demucs.apply import apply_model
from demucs.pretrained import get_model


def find_ffmpeg() -> str:
    for cand in (
        shutil.which("ffmpeg"),
        "/mnt/c/ffmpeg/bin/ffmpeg.exe",
        r"C:\ffmpeg\bin\ffmpeg.exe",
    ):
        if cand and os.path.exists(cand):
            return cand
    raise FileNotFoundError("ffmpeg not found in PATH or C:\\ffmpeg\\bin\\ffmpeg.exe")


def load_audio_stereo(audio_path: Path, target_sr: int) -> np.ndarray:
    """Load any audio/video file as float32 stereo [2, N] at target_sr."""
    try:
        data, sr = sf.read(str(audio_path), dtype="float32", always_2d=True)
        if sr == target_sr:
            if data.shape[1] == 1:
                data = np.repeat(data, 2, axis=1)
            elif data.shape[1] > 2:
                data = data[:, :2]
            return data.T.copy()
    except Exception:
        pass

    ffmpeg = find_ffmpeg()
    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
        tmp_wav = tmp.name

    try:
        # Handle WSL path when invoking Windows ffmpeg.exe
        in_arg = str(audio_path)
        out_arg = tmp_wav
        if ffmpeg.lower().endswith(".exe"):
            in_arg = subprocess.check_output(["wslpath", "-w", str(audio_path)], text=True).strip()
            out_arg = subprocess.check_output(["wslpath", "-w", tmp_wav], text=True).strip()
        cmd = [
            ffmpeg,
            "-nostdin",
            "-y",
            "-i",
            in_arg,
            "-vn",
            "-ac",
            "2",
            "-ar",
            str(target_sr),
            "-c:a",
            "pcm_f32le",
            out_arg,
        ]
        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        data, _ = sf.read(tmp_wav, dtype="float32", always_2d=True)
        return data.T.copy()
    finally:
        if os.path.exists(tmp_wav):
            os.remove(tmp_wav)


def extract_stems(
    audio_path: Path,
    out_dir: Path,
    model_name: str = "htdemucs_6s",
    device: str = "auto",
    shifts: int = 1,
) -> Dict[str, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    dev = ("cuda" if torch.cuda.is_available() else "cpu") if device == "auto" else device
    print(f"[stem2xlights] Loading Demucs model '{model_name}' on {dev}...")
    t0 = time.time()
    model = get_model(model_name)
    model.to(dev)
    model.eval()

    sr = int(model.samplerate)
    print(f"[stem2xlights] Decoding '{audio_path.name}' at {sr} Hz stereo...")
    wav_np = load_audio_stereo(audio_path, sr)
    dur_sec = wav_np.shape[1] / sr

    # Save canonical mix.wav alongside stems for sample-exact analysis
    mix_path = out_dir / "mix.wav"
    sf.write(str(mix_path), wav_np.T, sr, subtype="PCM_16")

    wav = torch.from_numpy(wav_np).unsqueeze(0).to(dev)
    ref = wav.mean(dim=1, keepdim=True)
    wav_norm = (wav - ref.mean()) / (ref.std() + 1e-8)

    print(f"[stem2xlights] Separating {dur_sec:.1f}s audio into {list(model.sources)}...")
    with torch.no_grad():
        sources = apply_model(
            model,
            wav_norm,
            device=dev,
            shifts=shifts,
            split=True,
            overlap=0.25,
            progress=True,
        )[0]
    sources = sources * (ref.std() + 1e-8) + ref.mean()
    sources_np = sources.cpu().numpy()

    written: Dict[str, Path] = {"mix": mix_path}
    for idx, name in enumerate(model.sources):
        stem_path = out_dir / f"{name}.wav"
        audio = np.clip(sources_np[idx].T, -1.0, 1.0)
        sf.write(str(stem_path), audio, sr, subtype="PCM_16")
        written[name] = stem_path
        rms = float(np.sqrt(np.mean(audio ** 2)))
        print(f"  -> {stem_path.name:12s} (RMS={rms:.4f})")

    print(f"[stem2xlights] Done in {time.time() - t0:.1f}s -> {out_dir}")
    return written


def main() -> None:
    parser = argparse.ArgumentParser(description="Extract isolated stems for xLights sequencing")
    parser.add_argument("audio", type=Path, help="Input audio/video file (.mp3, .wav, .mp4, etc.)")
    parser.add_argument("--out", "-o", type=Path, required=True, help="Output directory for stem WAVs")
    parser.add_argument(
        "--model",
        default="htdemucs_6s",
        help="Demucs model name (default: htdemucs_6s for drums/bass/vocals/guitar/piano/other)",
    )
    parser.add_argument("--device", default="auto", help="cuda, cpu, or auto")
    parser.add_argument("--shifts", type=int, default=1, help="Random shifts for quality (1=fast, 2=higher)")
    args = parser.parse_args()
    extract_stems(args.audio, args.out, model_name=args.model, device=args.device, shifts=args.shifts)


if __name__ == "__main__":
    main()
