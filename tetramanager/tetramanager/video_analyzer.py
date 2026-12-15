"""Cached 16x9 @ 20 fps Video Pre-Analyzer & Vectorized Bilinear Sampler for TetraLED Shaders.

Decodes video media files once via `ffmpeg` into a compact compressed `.npz` cache
(~0.9 MB for a 4.5-minute video), exposing:
- `video_sample(u, v)` -> (N, 3) float32 RGB in [0, 1] via vectorized bilinear interpolation (~0.16 ms/frame on Pi 5)
- `video_luma` -> scalar overall luminance in [0, 1]
- `video_dom_rgb` -> (3,) float32 saturation-weighted dominant color
- `video_motion` -> scalar frame-to-frame motion intensity in [0, 1]
- `video_edge_rgb(side)` -> (3,) float32 edge average for "top" / "bottom" / "left" / "right" Ambilight
- `describe_window_for_llm(start_ms, end_ms)` -> compact visual storyboard summary for LLM prompts
"""

from __future__ import annotations

import hashlib
import logging
import os
import subprocess
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

from .media_player import detect_media_type

logger = logging.getLogger(__name__)

VIDEO_GRID_W = 16
VIDEO_GRID_H = 9
VIDEO_FPS = 20.0


def _rgb01_to_hex(rgb: np.ndarray) -> str:
    r = max(0, min(255, int(round(float(rgb[0]) * 255.0))))
    g = max(0, min(255, int(round(float(rgb[1]) * 255.0))))
    b = max(0, min(255, int(round(float(rgb[2]) * 255.0))))
    return f"#{r:02x}{g:02x}{b:02x}"


def analyze_media_video(
    media_path: str,
    cache_dir: str,
    fps: float = VIDEO_FPS,
    width: int = VIDEO_GRID_W,
    height: int = VIDEO_GRID_H,
) -> Dict[str, Any]:
    """Decode video stream to 16x9 @ 20 fps RGB cache (.npz) and return metadata + arrays."""
    empty: Dict[str, Any] = {
        "has_video": False,
        "media_file": os.path.basename(media_path) if media_path else "",
        "fps": fps,
        "width": width,
        "height": height,
        "frame_count": 0,
        "duration_ms": 0,
    }
    if not media_path or not os.path.isfile(media_path):
        return empty
    if detect_media_type(media_path) != "video":
        return empty

    os.makedirs(cache_dir, exist_ok=True)
    st = os.stat(media_path)
    key = hashlib.sha1(
        f"v1:{os.path.basename(media_path)}:{st.st_size}:{int(st.st_mtime)}:{width}x{height}@{fps}".encode()
    ).hexdigest()[:16]
    cache_path = os.path.join(cache_dir, f"video_{key}.npz")

    if os.path.isfile(cache_path):
        try:
            with np.load(cache_path, allow_pickle=False) as z:
                frames = np.asarray(z["frames"], dtype=np.uint8)
                luma = np.asarray(z["luma"], dtype=np.float32)
                dom_rgb = np.asarray(z["dom_rgb"], dtype=np.float32)
                motion = np.asarray(z["motion"], dtype=np.float32)
                edge_rgb = np.asarray(z["edge_rgb"], dtype=np.float32)
            fc = int(frames.shape[0])
            return {
                "has_video": fc > 0,
                "media_file": os.path.basename(media_path),
                "fps": float(fps),
                "width": int(width),
                "height": int(height),
                "frame_count": fc,
                "duration_ms": int(round((fc / max(1.0, fps)) * 1000.0)),
                "frames_u8": frames,
                "luma": luma,
                "dom_rgb": dom_rgb,
                "motion": motion,
                "edge_rgb": edge_rgb,
            }
        except Exception as exc:
            logger.warning("Corrupt video cache %s, rebuilding: %s", cache_path, exc)

    cmd = [
        "ffmpeg", "-v", "error", "-i", media_path,
        "-an", "-sn", "-dn",
        "-vf", f"fps={fps},scale={width}:{height}:flags=area",
        "-pix_fmt", "rgb24",
        "-f", "rawvideo", "pipe:1",
    ]
    try:
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=180, check=False)
        raw = proc.stdout
    except Exception as exc:
        logger.warning("ffmpeg video decode failed for %s: %s", media_path, exc)
        return empty

    frame_bytes = width * height * 3
    if not raw or len(raw) < frame_bytes:
        return empty

    n_frames = len(raw) // frame_bytes
    frames = np.frombuffer(raw[: n_frames * frame_bytes], dtype=np.uint8).reshape(n_frames, height, width, 3).copy()
    f32 = frames.astype(np.float32) / 255.0

    # Per-frame overall luma (Rec.709)
    luma = (f32[:, :, :, 0] * 0.2126 + f32[:, :, :, 1] * 0.7152 + f32[:, :, :, 2] * 0.0722).mean(axis=(1, 2)).astype(np.float32)

    # Saturation-weighted dominant color (highlights vivid scene colors over dark letterboxes)
    cmax = f32.max(axis=3)
    cmin = f32.min(axis=3)
    sat = np.where(cmax > 1e-4, (cmax - cmin) / np.maximum(cmax, 1e-4), 0.0)
    weights = (0.15 + sat * 1.85) * (0.1 + cmax)
    w_sum = np.maximum(weights.sum(axis=(1, 2), keepdims=True), 1e-5)
    dom_rgb = ((f32 * weights[:, :, :, None]).sum(axis=(1, 2)) / w_sum[:, 0, :]).astype(np.float32)
    dom_rgb = np.clip(dom_rgb, 0.0, 1.0)

    # Frame-to-frame normalized motion delta
    if n_frames > 1:
        diffs = np.abs(np.diff(f32, axis=0)).mean(axis=(1, 2, 3))
        p98 = float(np.percentile(diffs, 98.0)) if diffs.size else 0.1
        mot = np.clip(diffs / max(0.05, p98), 0.0, 1.0).astype(np.float32)
        motion = np.concatenate([np.array([0.0], dtype=np.float32), mot])
    else:
        motion = np.zeros(n_frames, dtype=np.float32)

    # 4-edge Ambilight averages: [top, bottom, left, right]
    edge_top = f32[:, :2, :, :].mean(axis=(1, 2))
    edge_bot = f32[:, -2:, :, :].mean(axis=(1, 2))
    edge_left = f32[:, :, :2, :].mean(axis=(1, 2))
    edge_right = f32[:, :, -2:, :].mean(axis=(1, 2))
    edge_rgb = np.stack([edge_top, edge_bot, edge_left, edge_right], axis=1).astype(np.float32)

    try:
        tmp = cache_path + ".tmp.npz"
        np.savez_compressed(
            tmp,
            frames=frames,
            luma=luma,
            dom_rgb=dom_rgb,
            motion=motion,
            edge_rgb=edge_rgb,
        )
        os.replace(tmp, cache_path)
    except Exception as exc:
        logger.warning("Failed saving video cache %s: %s", cache_path, exc)

    return {
        "has_video": True,
        "media_file": os.path.basename(media_path),
        "fps": float(fps),
        "width": int(width),
        "height": int(height),
        "frame_count": n_frames,
        "duration_ms": int(round((n_frames / max(1.0, fps)) * 1000.0)),
        "frames_u8": frames,
        "luma": luma,
        "dom_rgb": dom_rgb,
        "motion": motion,
        "edge_rgb": edge_rgb,
    }


class VideoTrackSampler:
    """Fast O(1) vectorized bilinear video sampler for 60-120 Hz shaders."""

    _EDGE_INDEX = {"top": 0, "bottom": 1, "left": 2, "right": 3}

    def __init__(self, analysis: Optional[Dict[str, Any]] = None) -> None:
        a = analysis or {}
        self.has_video = bool(a.get("has_video", False) and a.get("frame_count", 0) > 0)
        self.fps = float(a.get("fps", VIDEO_FPS) or VIDEO_FPS)
        self.width = int(a.get("width", VIDEO_GRID_W) or VIDEO_GRID_W)
        self.height = int(a.get("height", VIDEO_GRID_H) or VIDEO_GRID_H)
        self.frames_u8: Optional[np.ndarray] = a.get("frames_u8") if self.has_video else None
        self.luma: np.ndarray = a.get("luma") if self.has_video else np.zeros(0, dtype=np.float32)
        self.dom_rgb: np.ndarray = a.get("dom_rgb") if self.has_video else np.zeros((0, 3), dtype=np.float32)
        self.motion: np.ndarray = a.get("motion") if self.has_video else np.zeros(0, dtype=np.float32)
        self.edge_rgb: np.ndarray = a.get("edge_rgb") if self.has_video else np.zeros((0, 4, 3), dtype=np.float32)
        self.frame_count = int(self.frames_u8.shape[0]) if self.frames_u8 is not None else 0

    def sample(self, t_ms: float) -> Dict[str, Any]:
        """Return per-frame video context dict + bound vectorized `sample_uv(u, v)` & `edge_rgb(side)`."""
        if not self.has_video or self.frames_u8 is None or self.frame_count <= 0:
            zero3 = np.zeros(3, dtype=np.float32)

            def _empty_uv(u: Any, v: Any) -> np.ndarray:
                ua = np.asarray(u, dtype=np.float32)
                return np.zeros((ua.size, 3), dtype=np.float32)

            def _empty_edge(side: str = "top") -> np.ndarray:
                return zero3

            return {
                "has_video": False,
                "video_luma": 0.0,
                "video_dom_rgb": zero3,
                "video_motion": 0.0,
                "video_sample": _empty_uv,
                "video_edge_rgb": _empty_edge,
            }

        pos = max(0.0, (float(t_ms) / 1000.0) * self.fps)
        i0 = min(self.frame_count - 1, int(pos))
        i1 = min(self.frame_count - 1, i0 + 1)
        frac = float(pos - i0) if i1 > i0 else 0.0

        if frac <= 1e-4 or i0 == i1:
            frame_f = self.frames_u8[i0].astype(np.float32) * (1.0 / 255.0)
            luma = float(self.luma[i0])
            dom = self.dom_rgb[i0]
            mot = float(self.motion[i0])
            edges = self.edge_rgb[i0]
        else:
            inv = 1.0 - frac
            frame_f = (self.frames_u8[i0].astype(np.float32) * inv + self.frames_u8[i1].astype(np.float32) * frac) * (1.0 / 255.0)
            luma = float(self.luma[i0] * inv + self.luma[i1] * frac)
            dom = (self.dom_rgb[i0] * inv + self.dom_rgb[i1] * frac).astype(np.float32)
            mot = float(self.motion[i0] * inv + self.motion[i1] * frac)
            edges = (self.edge_rgb[i0] * inv + self.edge_rgb[i1] * frac).astype(np.float32)

        w_max = float(self.width - 1)
        h_max = float(self.height - 1)

        def _sample_uv(u: Any, v: Any) -> np.ndarray:
            ua = np.clip(np.asarray(u, dtype=np.float32).reshape(-1), 0.0, 1.0)
            va = np.clip(np.asarray(v, dtype=np.float32).reshape(-1), 0.0, 1.0)
            if ua.size == 1 and va.size > 1:
                ua = np.broadcast_to(ua, va.shape)
            elif va.size == 1 and ua.size > 1:
                va = np.broadcast_to(va, ua.shape)
            fx = ua * w_max
            # v=0 is bottom in room coords -> flip to top-down image row
            fy = (1.0 - va) * h_max
            x0 = np.floor(fx).astype(np.int32)
            y0 = np.floor(fy).astype(np.int32)
            x1 = np.minimum(x0 + 1, self.width - 1)
            y1 = np.minimum(y0 + 1, self.height - 1)
            tx = (fx - x0)[:, None]
            ty = (fy - y0)[:, None]
            c00 = frame_f[y0, x0]
            c10 = frame_f[y0, x1]
            c01 = frame_f[y1, x0]
            c11 = frame_f[y1, x1]
            top = c00 * (1.0 - tx) + c10 * tx
            bot = c01 * (1.0 - tx) + c11 * tx
            return np.clip(top * (1.0 - ty) + bot * ty, 0.0, 1.0).astype(np.float32)

        def _edge_rgb(side: str = "top") -> np.ndarray:
            idx = self._EDGE_INDEX.get(str(side).strip().lower(), 0)
            return edges[idx]

        return {
            "has_video": True,
            "video_luma": luma,
            "video_dom_rgb": dom,
            "video_motion": mot,
            "video_sample": _sample_uv,
            "video_edge_rgb": _edge_rgb,
        }

    def describe_window_for_llm(self, start_ms: float, end_ms: float, segments: int = 8) -> Dict[str, Any]:
        """Build compact visual color/brightness/motion timeline summary for LLM prompts."""
        if not self.has_video or self.frame_count <= 0:
            return {"has_video": False}
        s_idx = max(0, min(self.frame_count - 1, int((start_ms / 1000.0) * self.fps)))
        e_idx = max(s_idx + 1, min(self.frame_count, int((end_ms / 1000.0) * self.fps) + 1))
        total = e_idx - s_idx
        segs = max(1, min(segments, total))
        step = total / segs
        timeline: List[Dict[str, Any]] = []
        for i in range(segs):
            a = s_idx + int(round(i * step))
            b = max(a + 1, s_idx + int(round((i + 1) * step)))
            b = min(e_idx, b)
            seg_luma = float(self.luma[a:b].mean())
            seg_mot = float(self.motion[a:b].max())
            seg_col = self.dom_rgb[a:b].mean(axis=0)
            timeline.append(
                {
                    "t_ms": int(round((a / self.fps) * 1000.0)),
                    "end_ms": int(round((b / self.fps) * 1000.0)),
                    "dom_color": _rgb01_to_hex(seg_col),
                    "luma": round(seg_luma, 2),
                    "peak_motion": round(seg_mot, 2),
                }
            )
        # Find sharp visual cuts/flashes (top motion peaks)
        mot_slice = self.motion[s_idx:e_idx]
        cut_ms: List[int] = []
        if mot_slice.size > 3:
            last_c = -10
            for idx_rel in range(1, mot_slice.size - 1):
                if mot_slice[idx_rel] > 0.55 and mot_slice[idx_rel] >= mot_slice[idx_rel - 1] and mot_slice[idx_rel] >= mot_slice[idx_rel + 1]:
                    if idx_rel - last_c >= 4:
                        cut_ms.append(int(round(((s_idx + idx_rel) / self.fps) * 1000.0)))
                        last_c = idx_rel
        return {
            "has_video": True,
            "avg_luma": round(float(self.luma[s_idx:e_idx].mean()), 2),
            "peak_motion": round(float(mot_slice.max()) if mot_slice.size else 0.0, 2),
            "scene_cuts_ms": cut_ms[:24],
            "segments": timeline,
        }
