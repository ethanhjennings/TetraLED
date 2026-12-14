"""Accurate Phone-Video 3D LED Photogrammetry & Structured-Light Mapper.

Workflow:
1. Live Calibration Driver (`SpatialCalibrationSession`):
   Drives physical ESP32 LEDs + Philips Hue directly from ShowEngine using
   ambient-light-immune complementary Gray-code structured light (~7-8 seconds for
   up to 2,046 LEDs per camera angle) with distinctive double-flash sync beacons.
   Supports both separate multi-angle phone videos AND a single continuous
   walk-around video with repeating bursts!
2. Video Frame Extractor & Sub-Pixel Gray-Code Decoder (`decode_graycode_video`):
   Uses ffmpeg (respecting phone rotation metadata) -> NumPy differential decoding
   (`pos - neg` bit planes) to localize every LED's sub-pixel (u, v) centroid and
   detection confidence per view.
3. Multi-View 3D Photogrammetry (`reconstruct_3d_from_views`):
   Normalized 8-point RANSAC Essential Matrix -> SVD pose recovery + cheirality ->
   multi-view PnP registration -> weighted DLT triangulation -> Gauss-Newton
   non-linear reprojection refinement -> physical strip continuity outlier filter &
   3D interpolation -> upright camera-up alignment into normalized [-1, 1] room space.
"""

from __future__ import annotations

import logging
import math
import os
import subprocess
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

import numpy as np

from .models import AppConfig, SpatialCameraPose, SpatialMapConfig, SpatialPoint3D
from .sequencer_engine import RoomLayout, build_room_layout, pack_rgb_to_fseq_frame

logger = logging.getLogger(__name__)


# ----------------------------------------------------------------------
# Gray Code Math
# ----------------------------------------------------------------------
def bin_to_gray(n: np.ndarray) -> np.ndarray:
    return n ^ (n >> 1)


def gray_to_bin(g: np.ndarray) -> np.ndarray:
    b = g.copy()
    shift = 1
    while shift < 16:
        b ^= (b >> shift)
        shift <<= 1
    return b


def bits_needed_for_leds(total_leds: int) -> int:
    # Reserve code 0 (dark) and all-ones; encode LED i as (i + 1)
    return max(4, int(math.ceil(math.log2(max(2, total_leds + 2)))))


# ----------------------------------------------------------------------
# Live Calibration Pattern Driver (Plugs directly into ShowEngine)
# ----------------------------------------------------------------------
class SpatialCalibrationSession:
    """Generates live structured-light Gray-code or single-LED ping frames on ShowEngine."""

    def __init__(
        self,
        layout: RoomLayout,
        mode: str = "graycode",  # "graycode" | "ping"
        slot_ms: int = 110,
        repeat: bool = True,
        pause_between_ms: int = 800,
        brightness: int = 235,
        ping_led_idx: int = -1,
        ping_duration_sec: float = 6.0,
    ) -> None:
        self.layout = layout
        self.mode = mode
        self.slot_ms = max(60, min(600, int(slot_ms)))
        self.repeat = bool(repeat)
        self.pause_between_ms = max(200, min(8000, int(pause_between_ms)))
        self.brightness = max(40, min(255, int(brightness)))
        self.ping_led_idx = int(ping_led_idx)
        self.ping_duration_sec = float(ping_duration_sec)

        self.total_leds = max(1, layout.total_leds)
        self.num_bits = bits_needed_for_leds(self.total_leds)
        self.start_mono = time.monotonic()
        self.stopped = False

        # Precompute Gray codes for LED indices 0..total_leds-1 (1-based codes)
        codes = bin_to_gray(np.arange(1, self.total_leds + 1, dtype=np.uint32))
        self._bit_masks: List[np.ndarray] = [((codes >> b) & 1).astype(bool) for b in range(self.num_bits)]

        # Sequence schedule: list of (state_name, duration_slots)
        # Preamble (7 slots): Dark(2), White(2), Dark(1), White(1), Dark(1) -> distinctive double flash!
        # Ref (2 slots):      All-OFF(1), All-ON(1)
        # Payload (2*B):      for b in 0..B-1: Pos_b(1), Neg_b(1)
        # Epilogue (2 slots): Dark(2)
        self._schedule: List[Tuple[str, int]] = [
            ("lead_dark", 2),
            ("sync_1", 2),
            ("sync_gap", 1),
            ("sync_2", 1),
            ("ref_off", 1),
            ("ref_on", 1),
        ]
        for b in range(self.num_bits):
            self._schedule.append((f"pos_{b}", 1))
            self._schedule.append((f"neg_{b}", 1))
        self._schedule.append(("tail_dark", 1))

        self.burst_slots = sum(d for _, d in self._schedule)
        self.burst_ms = self.burst_slots * self.slot_ms
        self._slot_lookup: List[str] = []
        for name, cnt in self._schedule:
            self._slot_lookup.extend([name] * cnt)

        # Cache packed FSEQ frames per state for zero-CPU overhead during live broadcast
        self._frame_cache: Dict[str, bytes] = {}
        self._last_state_name: str = "idle"
        self._cycle_count: int = 0

    def get_status(self) -> Dict[str, Any]:
        elapsed_ms = (time.monotonic() - self.start_mono) * 1000.0
        return {
            "active": not self.stopped,
            "mode": self.mode,
            "total_leds": self.total_leds,
            "num_bits": self.num_bits,
            "slot_ms": self.slot_ms,
            "pause_between_ms": self.pause_between_ms,
            "burst_sec": round(self.burst_ms / 1000.0, 2),
            "cycle_sec": round((self.burst_ms + (self.pause_between_ms if self.repeat else 0)) / 1000.0, 2),
            "repeat": self.repeat,
            "state": self._last_state_name,
            "cycle": self._cycle_count,
            "elapsed_sec": round(elapsed_ms / 1000.0, 1),
        }

    def stop(self) -> None:
        self.stopped = True

    def _build_state_frame(self, state_name: str) -> bytes:
        cached = self._frame_cache.get(state_name)
        if cached is not None:
            return cached
        rgb = np.zeros((self.total_leds, 3), dtype=np.uint8)
        v = self.brightness
        if state_name in ("sync_1", "sync_2", "ref_on"):
            rgb[:, :] = v
        elif state_name.startswith("pos_"):
            b = int(state_name.split("_")[1])
            rgb[self._bit_masks[b], :] = v
        elif state_name.startswith("neg_"):
            b = int(state_name.split("_")[1])
            rgb[~self._bit_masks[b], :] = v
        packed = pack_rgb_to_fseq_frame(rgb, self.layout)
        self._frame_cache[state_name] = packed
        return packed

    def render(self, t_now: float, _cfg: AppConfig) -> Optional[bytes]:
        if self.stopped:
            return None
        elapsed = t_now - self.start_mono

        if self.mode == "ping":
            if elapsed >= self.ping_duration_sec:
                self.stopped = True
                return None
            rgb = np.zeros((self.total_leds, 3), dtype=np.uint8)
            pulse = int(round(145 + 110 * math.sin(elapsed * 9.0)))
            if 0 <= self.ping_led_idx < self.total_leds:
                # Neighbor halo dim amber + exact target bright cyan-white
                for off in (-2, -1, 1, 2):
                    ni = self.ping_led_idx + off
                    if 0 <= ni < self.total_leds:
                        rgb[ni] = [55, 28, 0]
                rgb[self.ping_led_idx] = [min(255, pulse), 255, 255]
            return pack_rgb_to_fseq_frame(rgb, self.layout)

        # Gray-code structured-light pattern
        cycle_period_ms = self.burst_ms + (self.pause_between_ms if self.repeat else 0)
        elapsed_ms = elapsed * 1000.0
        if not self.repeat and elapsed_ms >= self.burst_ms:
            self.stopped = True
            return None
        self._cycle_count = int(elapsed_ms // max(1, cycle_period_ms)) + 1
        in_cycle_ms = elapsed_ms % max(1, cycle_period_ms)
        if in_cycle_ms >= self.burst_ms:
            self._last_state_name = "move_camera_pause"
            return self._build_state_frame("lead_dark")
        slot_idx = min(len(self._slot_lookup) - 1, int(in_cycle_ms // self.slot_ms))
        st_name = self._slot_lookup[slot_idx]
        self._last_state_name = st_name
        return self._build_state_frame(st_name)


# ----------------------------------------------------------------------
# Phone Video Decoding & Ambient-Immune Sub-Pixel Gray-Code Localization
# ----------------------------------------------------------------------
@dataclass
class ViewDetection:
    name: str
    width: int
    height: int
    fov_deg: float
    # LED index -> (u_px, v_px, confidence)
    points_2d: Dict[int, Tuple[float, float, float]] = field(default_factory=dict)


def _probe_video_dims(video_path: str) -> Tuple[int, int, float]:
    """Return (display_width, display_height, fps) respecting phone rotation metadata."""
    cmd = [
        "ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream=width,height,r_frame_rate:stream_side_data=rotation",
        "-of", "json", video_path,
    ]
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15, check=False)
    import json as _json
    info = _json.loads(proc.stdout.decode("utf-8", errors="ignore") or "{}")
    streams = info.get("streams") or []
    if not streams:
        raise ValueError(f"No video stream found in {os.path.basename(video_path)}")
    st = streams[0]
    w = int(st.get("width") or 640)
    h = int(st.get("height") or 480)
    rot = 0
    for sd in st.get("side_data_list") or []:
        if "rotation" in sd:
            rot = abs(int(sd["rotation"]))
    if rot in (90, 270):
        w, h = h, w
    r_fps = str(st.get("r_frame_rate") or "30/1")
    try:
        num, den = r_fps.split("/")
        fps = float(num) / max(1.0, float(den))
    except Exception:
        fps = 30.0
    fps = max(10.0, min(120.0, fps))
    return w, h, fps


def extract_video_gray_frames(
    video_path: str,
    target_max_dim: int = 640,
    sample_fps: float = 20.0,
) -> Tuple[np.ndarray, int, int, float]:
    """Decode phone video to float32 luma stack (T, H, W) in [0, 1] via ffmpeg."""
    src_w, src_h, src_fps = _probe_video_dims(video_path)
    eff_fps = min(sample_fps, src_fps)
    scale = min(1.0, float(target_max_dim) / max(src_w, src_h))
    out_w = max(64, int(round(src_w * scale)) & ~1)
    out_h = max(64, int(round(src_h * scale)) & ~1)

    cmd = [
        "ffmpeg", "-v", "error", "-i", video_path,
        "-vf", f"fps={eff_fps:.4f},scale={out_w}:{out_h}:flags=area",
        "-pix_fmt", "gray",
        "-f", "rawvideo", "pipe:1",
    ]
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120, check=False)
    raw = proc.stdout
    frame_bytes = out_w * out_h
    n_frames = len(raw) // frame_bytes
    if n_frames < 20:
        raise ValueError(f"Video {os.path.basename(video_path)} is too short ({n_frames} decoded frames)")
    arr = np.frombuffer(raw[: n_frames * frame_bytes], dtype=np.uint8).reshape(n_frames, out_h, out_w)
    return arr.astype(np.float32) / 255.0, out_w, out_h, eff_fps


def find_sync_beacons(
    luma_trace: np.ndarray,
    fps: float,
    slot_ms: int,
    num_bits: int,
) -> List[float]:
    """Locate start time (in frames) of every Gray-code sync beacon in a video.

    Matches the signature preamble: Dark(2) -> White(2) -> Dark(1) -> White(1) -> Dark(1) -> White(1).
    Returns a sorted list of burst start frame offsets (`t_ref_off`, i.e., start of slot 0).
    """
    slot_f = (slot_ms / 1000.0) * fps
    if slot_f < 1.2:
        slot_f = 1.2
    # Build ideal matched-filter template over the 8 preamble slots (slots 0..7)
    tpl_len = int(round(8.0 * slot_f))
    if tpl_len >= luma_trace.shape[0]:
        return []
    tpl_slots = [-1.0, -1.0, 1.0, 1.0, -1.0, 1.0, -1.0, 1.0]
    tpl = np.zeros(tpl_len, dtype=np.float32)
    for fi in range(tpl_len):
        si = min(7, int(fi / slot_f))
        tpl[fi] = tpl_slots[si]
    tpl -= float(np.mean(tpl))
    tpl_norm = float(np.linalg.norm(tpl)) + 1e-6

    # Slide template with normalized cross-correlation
    n_t = luma_trace.shape[0]
    burst_total_f = (8 + 2 * num_bits + 1) * slot_f
    max_start = int(n_t - burst_total_f + slot_f * 2.0)
    if max_start <= 1:
        max_start = n_t - tpl_len
    if max_start <= 0:
        return []

    scores = np.zeros(max_start, dtype=np.float32)
    for i in range(max_start):
        seg = luma_trace[i : i + tpl_len]
        s0 = seg - float(np.mean(seg))
        denom = float(np.linalg.norm(s0)) * tpl_norm + 1e-6
        scores[i] = float(np.dot(s0, tpl)) / denom

    # Pick local maxima > 0.58 separated by at least 78% of one full burst length
    min_sep = max(8, int(round(burst_total_f * 0.78)))
    peaks: List[float] = []
    order = np.argsort(scores)[::-1]
    for idx in order:
        sc = float(scores[idx])
        if sc < 0.58:
            break
        if any(abs(idx - p) < min_sep for p in peaks):
            continue
        # Parabolic sub-frame refinement
        refined = float(idx)
        if 0 < idx < scores.shape[0] - 1:
            y0, y1, y2 = float(scores[idx - 1]), float(scores[idx]), float(scores[idx + 1])
            d = (y0 - 2.0 * y1 + y2)
            if abs(d) > 1e-6:
                refined += 0.5 * (y0 - y2) / d
        peaks.append(refined)
    peaks.sort()
    return peaks


def decode_burst_2d(
    frames: np.ndarray,
    burst_start_f: float,
    fps: float,
    slot_ms: int,
    total_leds: int,
    num_bits: int,
    fov_deg: float,
    view_name: str,
) -> ViewDetection:
    """Decode one Gray-code burst inside `frames` -> sub-pixel 2D LED centroids."""
    t_len, h, w = frames.shape
    slot_f = (slot_ms / 1000.0) * fps

    def _sample_slot(slot_idx: int) -> np.ndarray:
        # Average the middle 50% of the slot to eliminate transition & rolling-shutter blur
        s0 = burst_start_f + (slot_idx + 0.25) * slot_f
        s1 = burst_start_f + (slot_idx + 0.75) * slot_f
        i0 = max(0, min(t_len - 1, int(math.floor(s0))))
        i1 = max(i0 + 1, min(t_len, int(math.ceil(s1))))
        return np.mean(frames[i0:i1], axis=0)

    ref_off = _sample_slot(6)
    ref_on = _sample_slot(7)
    signal = np.maximum(0.0, ref_on - ref_off)

    # Adaptive foreground LED threshold (handles both bright close strips & distant Hue bulbs)
    sig_max = float(np.max(signal)) if signal.size else 0.0
    if sig_max < 0.04:
        return ViewDetection(name=view_name, width=w, height=h, fov_deg=fov_deg)
    thresh = max(0.035, min(0.14, sig_max * 0.14))
    fg_mask = signal >= thresh
    ys_fg, xs_fg = np.nonzero(fg_mask)
    if ys_fg.size == 0:
        return ViewDetection(name=view_name, width=w, height=h, fov_deg=fov_deg)

    fg_sig = signal[ys_fg, xs_fg]
    gray_code = np.zeros(ys_fg.size, dtype=np.uint32)
    min_margin = np.full(ys_fg.size, 1e9, dtype=np.float32)

    for b in range(num_bits):
        pos_img = _sample_slot(8 + 2 * b)
        neg_img = _sample_slot(8 + 2 * b + 1)
        diff = pos_img[ys_fg, xs_fg] - neg_img[ys_fg, xs_fg]
        bit_is_1 = diff > 0.0
        gray_code |= (bit_is_1.astype(np.uint32) << np.uint32(b))
        min_margin = np.minimum(min_margin, np.abs(diff))

    led_idx_1b = gray_to_bin(gray_code)
    valid = (led_idx_1b >= 1) & (led_idx_1b <= total_leds) & (min_margin >= thresh * 0.22)

    v_ids = (led_idx_1b[valid] - 1).astype(np.int32)
    v_xs = xs_fg[valid].astype(np.float32)
    v_ys = ys_fg[valid].astype(np.float32)
    v_w = (fg_sig[valid] * np.clip(min_margin[valid] / np.maximum(fg_sig[valid], 1e-4), 0.1, 1.0)).astype(np.float32)

    det = ViewDetection(name=view_name, width=w, height=h, fov_deg=fov_deg)
    if v_ids.size == 0:
        return det

    # Group by LED index and reject wall-reflection outliers by keeping pixels near brightest core
    order = np.argsort(v_ids)
    s_ids = v_ids[order]
    s_xs = v_xs[order]
    s_ys = v_ys[order]
    s_w = v_w[order]

    uniq_ids, starts, counts = np.unique(s_ids, return_index=True, return_counts=True)
    max_radius_px = max(6.0, min(w, h) * 0.045)

    for uid, st_i, cnt in zip(uniq_ids, starts, counts):
        ex = s_xs[st_i : st_i + cnt]
        ey = s_ys[st_i : st_i + cnt]
        ew = s_w[st_i : st_i + cnt]
        pk = int(np.argmax(ew))
        cx0, cy0 = float(ex[pk]), float(ey[pk])
        near = ((ex - cx0) ** 2 + (ey - cy0) ** 2) <= (max_radius_px ** 2)
        ex, ey, ew = ex[near], ey[near], ew[near]
        wsum = float(np.sum(ew))
        if wsum <= 1e-6:
            continue
        u_px = float(np.sum(ex * ew) / wsum)
        v_px = float(np.sum(ey * ew) / wsum)
        conf = float(min(1.0, (float(np.max(ew)) / max(sig_max, 1e-4)) * 1.4 + min(0.35, cnt * 0.05)))
        det.points_2d[int(uid)] = (u_px, v_px, round(conf, 3))

    return det


def decode_graycode_video(
    video_path: str,
    total_leds: int,
    slot_ms: int = 110,
    fov_deg: float = 68.0,
    base_name: str = "Video",
    progress_cb: Optional[Callable[[str, float], None]] = None,
) -> List[ViewDetection]:
    """Extract all camera-view Gray-code bursts from one phone video file."""
    num_bits = bits_needed_for_leds(total_leds)
    if progress_cb:
        progress_cb(f"Decoding frames from {base_name}...", 0.1)
    # Dynamically scale decode FPS so fast 60-110ms slots keep ~3.5-4.5 clean frames per slot
    target_fps = max(20.0, min(60.0, 4500.0 / max(50, int(slot_ms))))
    frames, w, h, fps = extract_video_gray_frames(video_path, target_max_dim=640, sample_fps=target_fps)
    if progress_cb:
        progress_cb(f"Detecting calibration beacons in {base_name}...", 0.45)

    # Spatial max/top-percentile luma trace highlights LEDs cleanly even in lit rooms
    # Sample a fast stride of pixels to compute high-quantile brightness trace
    sub = frames[:, ::4, ::4].reshape(frames.shape[0], -1)
    luma_trace = np.percentile(sub, 98.5, axis=1).astype(np.float32)
    beacons = find_sync_beacons(luma_trace, fps=fps, slot_ms=slot_ms, num_bits=num_bits)
    if not beacons:
        # Retry with mean trace (in case LEDs cover a large fraction of the frame)
        luma_mean = np.mean(sub, axis=1).astype(np.float32)
        beacons = find_sync_beacons(luma_mean, fps=fps, slot_ms=slot_ms, num_bits=num_bits)

    views: List[ViewDetection] = []
    for bi, b_start in enumerate(beacons):
        vname = f"{base_name}" if len(beacons) == 1 else f"{base_name} · Angle {bi + 1}"
        if progress_cb:
            progress_cb(f"Decoding Gray-code bits for {vname}...", 0.55 + 0.4 * ((bi + 1) / max(1, len(beacons))))
        det = decode_burst_2d(
            frames=frames,
            burst_start_f=b_start,
            fps=fps,
            slot_ms=slot_ms,
            total_leds=total_leds,
            num_bits=num_bits,
            fov_deg=fov_deg,
            view_name=vname,
        )
        if len(det.points_2d) >= 3:
            views.append(det)
    return views


# ----------------------------------------------------------------------
# Pure-NumPy Multi-View 3D Photogrammetry (RANSAC Essential Matrix + DLT + GN)
# ----------------------------------------------------------------------
def _camera_matrix(width: int, height: int, fov_deg: float) -> np.ndarray:
    fx = (width * 0.5) / math.tan(math.radians(max(25.0, min(120.0, fov_deg)) * 0.5))
    return np.array([[fx, 0.0, width * 0.5], [0.0, fx, height * 0.5], [0.0, 0.0, 1.0]], dtype=np.float64)


def _normalize_2d_pts(pts: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
    mean = np.mean(pts, axis=0)
    shifted = pts - mean
    rms = float(np.sqrt(np.mean(np.sum(shifted ** 2, axis=1)))) + 1e-9
    sc = math.sqrt(2.0) / rms
    T = np.array([[sc, 0.0, -sc * mean[0]], [0.0, sc, -sc * mean[1]], [0.0, 0.0, 1.0]], dtype=np.float64)
    hom = np.concatenate([pts, np.ones((pts.shape[0], 1))], axis=1)
    return (T @ hom.T).T, T


def _eight_point_essential(x1_n: np.ndarray, x2_n: np.ndarray) -> np.ndarray:
    """Estimate Essential Matrix E from normalized camera rays x1_n, x2_n (N, 2)."""
    p1, T1 = _normalize_2d_pts(x1_n)
    p2, T2 = _normalize_2d_pts(x2_n)
    A = np.column_stack([
        p2[:, 0] * p1[:, 0], p2[:, 0] * p1[:, 1], p2[:, 0],
        p2[:, 1] * p1[:, 0], p2[:, 1] * p1[:, 1], p2[:, 1],
        p1[:, 0], p1[:, 1], np.ones(p1.shape[0]),
    ])
    _, _, Vt = np.linalg.svd(A)
    F_norm = Vt[-1].reshape(3, 3)
    E_raw = T2.T @ F_norm @ T1
    # Project onto Essential manifold: singular values (1, 1, 0)
    U, S, Vt2 = np.linalg.svd(E_raw)
    if np.linalg.det(U) < 0:
        U[:, -1] *= -1
    if np.linalg.det(Vt2) < 0:
        Vt2[-1, :] *= -1
    return U @ np.diag([1.0, 1.0, 0.0]) @ Vt2


def _sampson_error_sq(E: np.ndarray, x1_h: np.ndarray, x2_h: np.ndarray) -> np.ndarray:
    Ex1 = (E @ x1_h.T).T
    Etx2 = (E.T @ x2_h.T).T
    num = np.sum(x2_h * Ex1, axis=1) ** 2
    den = Ex1[:, 0] ** 2 + Ex1[:, 1] ** 2 + Etx2[:, 0] ** 2 + Etx2[:, 1] ** 2 + 1e-12
    return num / den


def _triangulate_two_view(P1: np.ndarray, P2: np.ndarray, u1: np.ndarray, u2: np.ndarray) -> np.ndarray:
    """Fast DLT triangulation of N correspondences -> (N, 3)."""
    n = u1.shape[0]
    out = np.zeros((n, 3), dtype=np.float64)
    for i in range(n):
        A = np.array([
            u1[i, 0] * P1[2] - P1[0],
            u1[i, 1] * P1[2] - P1[1],
            u2[i, 0] * P2[2] - P2[0],
            u2[i, 1] * P2[2] - P2[1],
        ], dtype=np.float64)
        _, _, Vt = np.linalg.svd(A)
        X = Vt[-1]
        out[i] = X[:3] / (X[3] if abs(X[3]) > 1e-9 else 1e-9)
    return out


def _estimate_relative_pose(
    u1_px: np.ndarray,
    u2_px: np.ndarray,
    K1: np.ndarray,
    K2: np.ndarray,
) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Estimate relative pose (R, t) of camera 2 wrt camera 1 + inlier mask."""
    n = u1_px.shape[0]
    K1_inv = np.linalg.inv(K1)
    K2_inv = np.linalg.inv(K2)
    h1 = np.concatenate([u1_px, np.ones((n, 1))], axis=1)
    h2 = np.concatenate([u2_px, np.ones((n, 1))], axis=1)
    x1_h = (K1_inv @ h1.T).T
    x2_h = (K2_inv @ h2.T).T
    x1_n = x1_h[:, :2]
    x2_n = x2_h[:, :2]

    # Pixel threshold in normalized ray units (~2.5 px)
    f_avg = 0.5 * (K1[0, 0] + K2[0, 0])
    thresh_sq = (2.8 / max(100.0, f_avg)) ** 2

    rng = np.random.default_rng(42)
    best_inliers = np.ones(n, dtype=bool)
    best_E = _eight_point_essential(x1_n, x2_n)
    best_cnt = int(np.sum(_sampson_error_sq(best_E, x1_h, x2_h) < thresh_sq))

    iters = 320 if n >= 10 else 40
    if n >= 8:
        for _ in range(iters):
            idx = rng.choice(n, size=8, replace=False)
            try:
                E_cand = _eight_point_essential(x1_n[idx], x2_n[idx])
                inliers = _sampson_error_sq(E_cand, x1_h, x2_h) < thresh_sq
                cnt = int(np.sum(inliers))
                if cnt > best_cnt:
                    best_cnt = cnt
                    best_inliers = inliers
                    best_E = E_cand
            except Exception:
                continue

    if best_cnt >= 8:
        best_E = _eight_point_essential(x1_n[best_inliers], x2_n[best_inliers])

    # Decompose Essential Matrix into 4 (R, t) candidates & pick unique cheirality winner
    U, _, Vt = np.linalg.svd(best_E)
    if np.linalg.det(U) < 0:
        U *= -1
    if np.linalg.det(Vt) < 0:
        Vt *= -1
    W = np.array([[0, -1, 0], [1, 0, 0], [0, 0, 1]], dtype=np.float64)
    t_vec = U[:, 2]
    R1 = U @ W @ Vt
    R2 = U @ W.T @ Vt
    if np.linalg.det(R1) < 0:
        R1 = -R1
    if np.linalg.det(R2) < 0:
        R2 = -R2

    P1_n = np.hstack([np.eye(3), np.zeros((3, 1))])
    sub_idx = np.nonzero(best_inliers)[0]
    if sub_idx.size > 60:
        sub_idx = sub_idx[:: max(1, sub_idx.size // 60)]
    if sub_idx.size < 4:
        sub_idx = np.arange(min(n, 40))

    best_pose = (R1, t_vec)
    best_pos_depth = -1
    for Rc in (R1, R2):
        for tc in (t_vec, -t_vec):
            P2_n = np.hstack([Rc, tc.reshape(3, 1)])
            X3 = _triangulate_two_view(P1_n, P2_n, x1_n[sub_idx], x2_n[sub_idx])
            z1 = X3[:, 2]
            X_c2 = (Rc @ X3.T + tc.reshape(3, 1)).T
            z2 = X_c2[:, 2]
            good = int(np.sum((z1 > 0.01) & (z2 > 0.01) & (z1 < 200.0) & (z2 < 200.0)))
            if good > best_pos_depth:
                best_pos_depth = good
                best_pose = (Rc, tc)

    return best_pose[0], best_pose[1], best_inliers


def _resect_camera_dlt(X3d: np.ndarray, u_px: np.ndarray, K: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
    """Estimate (R, t) for an additional camera view from known 3D points via DLT + Procrustes."""
    n = X3d.shape[0]
    K_inv = np.linalg.inv(K)
    uh = np.concatenate([u_px, np.ones((n, 1))], axis=1)
    xn = (K_inv @ uh.T).T[:, :2]

    rows = []
    for i in range(n):
        X, Y, Z = X3d[i]
        u, v = xn[i]
        rows.append([X, Y, Z, 1, 0, 0, 0, 0, -u * X, -u * Y, -u * Z, -u])
        rows.append([0, 0, 0, 0, X, Y, Z, 1, -v * X, -v * Y, -v * Z, -v])
    _, _, Vt = np.linalg.svd(np.array(rows, dtype=np.float64))
    M = Vt[-1].reshape(3, 4)
    R_raw = M[:, :3]
    t_raw = M[:, 3]
    # Orthogonalize R via SVD and scale t consistently
    U, S, Vt_r = np.linalg.svd(R_raw)
    scale = float(np.mean(S))
    R = U @ Vt_r
    if np.linalg.det(R) < 0:
        R = -R
        t_raw = -t_raw
    t = t_raw / max(scale, 1e-9)
    # Ensure positive mean depth
    if float(np.mean((R @ X3d.T + t.reshape(3, 1))[2])) < 0:
        # Flip sign of M
        R = U @ np.diag([1.0, 1.0, -1.0]) @ Vt_r
        if np.linalg.det(R) < 0:
            R = -R
        t = -t
    return R, t


def _triangulate_multiview_refined(
    Ps: List[np.ndarray],
    obs: List[Tuple[int, float, float, float]],  # (cam_idx, u, v, weight)
) -> Tuple[np.ndarray, float]:
    """Weighted multi-view DLT + 5-step Gauss-Newton reprojection refinement -> (X3, rms_err_px)."""
    rows = []
    for ci, u, v, w in obs:
        P = Ps[ci]
        sw = math.sqrt(max(0.05, w))
        rows.append(sw * (u * P[2] - P[0]))
        rows.append(sw * (v * P[2] - P[1]))
    _, _, Vt = np.linalg.svd(np.array(rows, dtype=np.float64))
    Xh = Vt[-1]
    X = Xh[:3] / (Xh[3] if abs(Xh[3]) > 1e-9 else 1e-9)

    # 5 iterations of damped Gauss-Newton minimizing exact 2D reprojection error
    for _ in range(5):
        J_rows = []
        r_rows = []
        for ci, u_obs, v_obs, w in obs:
            P = Ps[ci]
            px = P[0, 0] * X[0] + P[0, 1] * X[1] + P[0, 2] * X[2] + P[0, 3]
            py = P[1, 0] * X[0] + P[1, 1] * X[1] + P[1, 2] * X[2] + P[1, 3]
            pz = P[2, 0] * X[0] + P[2, 1] * X[1] + P[2, 2] * X[2] + P[2, 3]
            if abs(pz) < 1e-6:
                continue
            inv_z = 1.0 / pz
            u_pr = px * inv_z
            v_pr = py * inv_z
            sw = math.sqrt(max(0.05, w))
            r_rows.append(sw * (u_obs - u_pr))
            r_rows.append(sw * (v_obs - v_pr))
            J_rows.append(sw * (P[0, :3] - u_pr * P[2, :3]) * inv_z)
            J_rows.append(sw * (P[1, :3] - v_pr * P[2, :3]) * inv_z)
        if len(r_rows) < 4:
            break
        J = np.array(J_rows, dtype=np.float64)
        r = np.array(r_rows, dtype=np.float64)
        H = J.T @ J + np.eye(3) * 1e-4
        try:
            dx = np.linalg.solve(H, J.T @ r)
        except np.linalg.LinAlgError:
            break
        X = X + dx
        if float(np.linalg.norm(dx)) < 1e-6:
            break

    # Compute pixel RMS reprojection error
    errs = []
    for ci, u_obs, v_obs, _ in obs:
        P = Ps[ci]
        proj = P @ np.append(X, 1.0)
        if proj[2] <= 1e-6:
            errs.append(999.0)
        else:
            du = proj[0] / proj[2] - u_obs
            dv = proj[1] / proj[2] - v_obs
            errs.append(math.hypot(du, dv))
    rms_err = float(math.sqrt(sum(e * e for e in errs) / max(1, len(errs))))
    return X, rms_err


def _interpolate_strip_outliers_3d(
    pts: np.ndarray,
    valid: np.ndarray,
    confs: np.ndarray,
) -> Tuple[np.ndarray, np.ndarray]:
    """Filter isolated 3D outlier spikes along a physical LED strip & smoothly fill occluded gaps."""
    n = pts.shape[0]
    out = pts.copy()
    interp_flags = ~valid.copy()
    v_idx = np.nonzero(valid)[0]
    if v_idx.size < 2:
        if v_idx.size == 1:
            out[:] = pts[v_idx[0]]
        return out, interp_flags

    # Estimate typical inter-LED spacing along this strip
    step_dists = []
    for k in range(v_idx.size - 1):
        i0, i1 = int(v_idx[k]), int(v_idx[k + 1])
        gap = max(1, i1 - i0)
        if gap <= 4:
            step_dists.append(float(np.linalg.norm(pts[i1] - pts[i0])) / gap)
    med_step = float(np.median(step_dists)) if step_dists else 0.05
    max_jump = max(0.18, med_step * 4.5)

    # Reject single isolated spikes wildly inconsistent with both neighbors
    clean_valid = valid.copy()
    for k in range(1, v_idx.size - 1):
        im, ic, ip = int(v_idx[k - 1]), int(v_idx[k]), int(v_idx[k + 1])
        span = max(1, ip - im)
        if span <= 8:
            t_f = (ic - im) / span
            expected = pts[im] * (1.0 - t_f) + pts[ip] * t_f
            dev = float(np.linalg.norm(pts[ic] - expected))
            if dev > max_jump * max(1.0, span * 0.4):
                clean_valid[ic] = False
                interp_flags[ic] = True

    cv_idx = np.nonzero(clean_valid)[0]
    if cv_idx.size < 2:
        return out, interp_flags

    # Interpolate interior missing LEDs & gently extrapolate occluded endpoints
    for i in range(n):
        if clean_valid[i]:
            continue
        interp_flags[i] = True
        pos = int(np.searchsorted(cv_idx, i))
        if pos == 0:
            i0, i1 = int(cv_idx[0]), int(cv_idx[1])
            step_v = (out[i1] - out[i0]) / max(1, i1 - i0)
            out[i] = out[i0] - step_v * (i0 - i)
        elif pos >= cv_idx.size:
            i0, i1 = int(cv_idx[-2]), int(cv_idx[-1])
            step_v = (out[i1] - out[i0]) / max(1, i1 - i0)
            out[i] = out[i1] + step_v * (i - i1)
        else:
            i0, i1 = int(cv_idx[pos - 1]), int(cv_idx[pos])
            f = (i - i0) / max(1, i1 - i0)
            out[i] = out[i0] * (1.0 - f) + out[i1] * f
    return out, interp_flags


def reconstruct_3d_from_views(
    views: List[ViewDetection],
    layout: RoomLayout,
) -> SpatialMapConfig:
    """Reconstruct normalized 3D SpatialMapConfig from 1 or more decoded phone camera views."""
    total_leds = layout.total_leds
    if not views or total_leds <= 0:
        raise ValueError("No calibration LED detections found in uploaded video(s)")

    raw_xyz = np.zeros((total_leds, 3), dtype=np.float64)
    valid = np.zeros(total_leds, dtype=bool)
    confs = np.zeros(total_leds, dtype=np.float64)
    cam_poses_out: List[SpatialCameraPose] = []
    med_err_px = 0.0
    source = "video_2d"

    if len(views) == 1:
        # Single stationary phone video -> accurate 2D (x, y) normalized, z = 0
        vw = views[0]
        aspect = vw.width / max(1.0, float(vw.height))
        for lid, (u, v, cf) in vw.points_2d.items():
            if 0 <= lid < total_leds:
                raw_xyz[lid, 0] = ((u / max(1.0, vw.width)) * 2.0 - 1.0) * aspect
                raw_xyz[lid, 1] = 1.0 - (v / max(1.0, vw.height)) * 2.0
                raw_xyz[lid, 2] = 0.0
                valid[lid] = True
                confs[lid] = cf
        cam_poses_out.append(SpatialCameraPose(name=vw.name, position=[0.0, 0.0, 2.5], look_at=[0.0, 0.0, 0.0], fov_deg=vw.fov_deg, detected_leds=len(vw.points_2d), reproj_err_px=0.0))
    else:
        source = "video_3d"
        Ks = [_camera_matrix(v.width, v.height, v.fov_deg) for v in views]

        # Pick anchor view pair with largest LED overlap
        best_pair = (0, 1)
        best_overlap = -1
        for i in range(len(views)):
            ki = set(views[i].points_2d.keys())
            for j in range(i + 1, len(views)):
                ov = len(ki & set(views[j].points_2d.keys()))
                if ov > best_overlap:
                    best_overlap = ov
                    best_pair = (i, j)
        if best_overlap < 6:
            raise ValueError(
                f"Too few shared LEDs ({best_overlap}) between camera views — ensure both angles see at least 8 of the same LEDs."
            )

        a0, a1 = best_pair
        shared_ids = sorted(set(views[a0].points_2d.keys()) & set(views[a1].points_2d.keys()))
        u0 = np.array([[views[a0].points_2d[i][0], views[a0].points_2d[i][1]] for i in shared_ids], dtype=np.float64)
        u1 = np.array([[views[a1].points_2d[i][0], views[a1].points_2d[i][1]] for i in shared_ids], dtype=np.float64)

        R_a1, t_a1, _ = _estimate_relative_pose(u0, u1, Ks[a0], Ks[a1])
        Rs: Dict[int, np.ndarray] = {a0: np.eye(3), a1: R_a1}
        ts: Dict[int, np.ndarray] = {a0: np.zeros(3), a1: t_a1}
        Ps: Dict[int, np.ndarray] = {
            a0: Ks[a0] @ np.hstack([Rs[a0], ts[a0].reshape(3, 1)]),
            a1: Ks[a1] @ np.hstack([Rs[a1], ts[a1].reshape(3, 1)]),
        }

        # Initial 3D anchor points for resecting any 3rd, 4th... camera views
        anchor_3d: Dict[int, np.ndarray] = {}
        for lid in shared_ids:
            p0, p1 = views[a0].points_2d[lid], views[a1].points_2d[lid]
            X, err = _triangulate_multiview_refined(
                [Ps[a0], Ps[a1]], [(0, p0[0], p0[1], p0[2]), (1, p1[0], p1[1], p1[2])]
            )
            if err < 12.0 and np.isfinite(X).all():
                anchor_3d[lid] = X

        for vi in range(len(views)):
            if vi in Ps:
                continue
            common = sorted(set(anchor_3d.keys()) & set(views[vi].points_2d.keys()))
            if len(common) >= 6:
                X_c = np.array([anchor_3d[i] for i in common], dtype=np.float64)
                u_c = np.array([[views[vi].points_2d[i][0], views[vi].points_2d[i][1]] for i in common], dtype=np.float64)
                Rv, tv = _resect_camera_dlt(X_c, u_c, Ks[vi])
                Rs[vi] = Rv
                ts[vi] = tv
                Ps[vi] = Ks[vi] @ np.hstack([Rv, tv.reshape(3, 1)])

        cam_order = sorted(Ps.keys())
        P_list = [Ps[ci] for ci in cam_order]
        cam_idx_map = {ci: idx for idx, ci in enumerate(cam_order)}

        # Triangulate every LED seen by >= 2 registered cameras
        reproj_errs: List[float] = []
        cam_err_lists: Dict[int, List[float]] = {ci: [] for ci in cam_order}
        for lid in range(total_leds):
            obs: List[Tuple[int, float, float, float]] = []
            for ci in cam_order:
                pt = views[ci].points_2d.get(lid)
                if pt is not None:
                    obs.append((cam_idx_map[ci], pt[0], pt[1], pt[2]))
            if len(obs) >= 2:
                X, err_px = _triangulate_multiview_refined(P_list, obs)
                if np.isfinite(X).all() and err_px <= 14.0:
                    raw_xyz[lid] = X
                    valid[lid] = True
                    confs[lid] = float(min(1.0, sum(o[3] for o in obs) / len(obs) * max(0.25, 1.0 - err_px / 16.0)))
                    reproj_errs.append(err_px)
                    for idx_c, _, _, _ in obs:
                        cam_err_lists[cam_order[idx_c]].append(err_px)

        if int(np.sum(valid)) < 3:
            raise ValueError("3D triangulation found fewer than 3 consistent LEDs across views — check camera stability & lighting.")

        med_err_px = round(float(np.median(reproj_errs)), 2) if reproj_errs else 0.0

        # Align world coordinates so average camera "up" (-Y in image coords) points to +Y
        # and camera 0 looks along -Z (natural right-handed room frame!)
        up_vecs = []
        for ci in cam_order:
            # Image -Y axis in world space = R^T @ [0, -1, 0]
            up_vecs.append(Rs[ci].T @ np.array([0.0, -1.0, 0.0]))
        world_up = np.mean(up_vecs, axis=0)
        world_up /= (np.linalg.norm(world_up) + 1e-9)
        cam0_fwd = Rs[a0].T @ np.array([0.0, 0.0, 1.0])
        world_right = np.cross(cam0_fwd, world_up)
        world_right /= (np.linalg.norm(world_right) + 1e-9)
        world_back = np.cross(world_right, world_up)
        world_back /= (np.linalg.norm(world_back) + 1e-9)
        R_align = np.vstack([world_right, world_up, world_back])

        raw_xyz[valid] = (R_align @ raw_xyz[valid].T).T

        # Record aligned camera poses
        v_pts = raw_xyz[valid]
        center_pre = np.median(v_pts, axis=0)
        span_pre = max(1e-6, float(np.percentile(np.abs(v_pts - center_pre), 96)))
        for ci in cam_order:
            c_world = -Rs[ci].T @ ts[ci]
            c_al = (R_align @ c_world - center_pre) / span_pre
            ce = cam_err_lists.get(ci) or []
            cam_poses_out.append(
                SpatialCameraPose(
                    name=views[ci].name,
                    position=[round(float(x), 3) for x in c_al],
                    look_at=[0.0, 0.0, 0.0],
                    fov_deg=views[ci].fov_deg,
                    detected_leds=len(views[ci].points_2d),
                    reproj_err_px=round(float(np.median(ce)), 2) if ce else 0.0,
                )
            )

    # Center & scale valid 3D points cleanly into [-1, 1] room cube
    v_pts = raw_xyz[valid]
    center = np.median(v_pts, axis=0)
    centered = raw_xyz - center
    scale = max(1e-6, float(np.percentile(np.abs(centered[valid]), 97)))
    norm_xyz = np.clip(centered / scale, -1.5, 1.5)

    # Per-strip continuity outlier rejection & 3D gap interpolation!
    final_points: Dict[str, List[SpatialPoint3D]] = {}
    mapped_count = 0
    for key, (st_i, en_i) in layout.strip_ranges.items():
        seg_xyz = norm_xyz[st_i:en_i]
        seg_val = valid[st_i:en_i]
        seg_cf = confs[st_i:en_i]
        if key.startswith("strip:") and (en_i - st_i) >= 2:
            fixed_xyz, interp_f = _interpolate_strip_outliers_3d(seg_xyz, seg_val, seg_cf)
        else:
            fixed_xyz, interp_f = seg_xyz, ~seg_val
        pts_list: List[SpatialPoint3D] = []
        for k in range(en_i - st_i):
            is_interp = bool(interp_f[k])
            if not is_interp:
                mapped_count += 1
            pts_list.append(
                SpatialPoint3D(
                    x=round(float(fixed_xyz[k, 0]), 4),
                    y=round(float(fixed_xyz[k, 1]), 4),
                    z=round(float(fixed_xyz[k, 2]), 4),
                    confidence=round(float(seg_cf[k] if not is_interp else 0.35), 3),
                    interpolated=is_interp,
                )
            )
        final_points[key] = pts_list

    all_final = np.array([[p.x, p.y, p.z] for lst in final_points.values() for p in lst], dtype=np.float64)
    bmin = [round(float(x), 3) for x in all_final.min(axis=0)] if all_final.size else [-1.0, -1.0, -1.0]
    bmax = [round(float(x), 3) for x in all_final.max(axis=0)] if all_final.size else [1.0, 1.0, 1.0]

    return SpatialMapConfig(
        version=1,
        updated_at=time.time(),
        source=source,
        bounds_min=bmin,
        bounds_max=bmax,
        median_reproj_err_px=med_err_px,
        mapped_leds=mapped_count,
        total_leds=total_leds,
        cameras=cam_poses_out,
        points=final_points,
    )


def transform_spatial_map(
    smap: SpatialMapConfig,
    rot_x_deg: float = 0.0,
    rot_y_deg: float = 0.0,
    rot_z_deg: float = 0.0,
    flip_x: bool = False,
    flip_y: bool = False,
    flip_z: bool = False,
    recenter: bool = False,
) -> SpatialMapConfig:
    """Apply interactive 3D alignment rotation / axis flip / recentering to a SpatialMapConfig."""
    rx, ry, rz = math.radians(rot_x_deg), math.radians(rot_y_deg), math.radians(rot_z_deg)
    Rx = np.array([[1, 0, 0], [0, math.cos(rx), -math.sin(rx)], [0, math.sin(rx), math.cos(rx)]])
    Ry = np.array([[math.cos(ry), 0, math.sin(ry)], [0, 1, 0], [-math.sin(ry), 0, math.cos(ry)]])
    Rz = np.array([[math.cos(rz), -math.sin(rz), 0], [math.sin(rz), math.cos(rz), 0], [0, 0, 1]])
    R = Rz @ Ry @ Rx
    fl = np.array([-1.0 if flip_x else 1.0, -1.0 if flip_y else 1.0, -1.0 if flip_z else 1.0])

    out = smap.model_copy(deep=True)
    all_pts = []
    for lst in out.points.values():
        for p in lst:
            v = (R @ np.array([p.x, p.y, p.z])) * fl
            p.x, p.y, p.z = float(v[0]), float(v[1]), float(v[2])
            all_pts.append([p.x, p.y, p.z])
    if all_pts:
        arr = np.array(all_pts, dtype=np.float64)
        if recenter:
            c = np.mean(arr, axis=0)
            sc = max(1e-6, float(np.max(np.abs(arr - c))))
            for lst in out.points.values():
                for p in lst:
                    p.x = round((p.x - float(c[0])) / sc, 4)
                    p.y = round((p.y - float(c[1])) / sc, 4)
                    p.z = round((p.z - float(c[2])) / sc, 4)
            arr = (arr - c) / sc
        else:
            for lst in out.points.values():
                for p in lst:
                    p.x, p.y, p.z = round(p.x, 4), round(p.y, 4), round(p.z, 4)
        out.bounds_min = [round(float(x), 3) for x in arr.min(axis=0)]
        out.bounds_max = [round(float(x), 3) for x in arr.max(axis=0)]
    for cam in out.cameras:
        v = (R @ np.array(cam.position)) * fl
        cam.position = [round(float(x), 3) for x in v]
    out.updated_at = time.time()
    return out
