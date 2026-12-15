"""Live xLights-Replica Sequencer Engine, Spatial Layout Resolver & FSEQ v2 Baker.

Single source of truth for:
- Project persistence (`data/projects/<id>.json`)
- Unified Room Layout mapping every physical LED (ESP32 strips/zones + Hue bulbs)
  to 3D coordinates (calibrated SpatialMapConfig or clean auto-layout), preview RGB
  buffer indices, and exact xLights FSEQ channel offsets.
- High-FPS (60-120 Hz) vectorized frame rendering across multi-layer tracks & groups.
- Direct real-time playback/scrubbing on the Raspberry Pi + 60 FPS WS 3D preview frames.
- Standard FSEQ v2 (zlib-compressed) baking directly into `data/fseq/` & Show linking.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import struct
import threading
import time
import uuid
import zlib
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

import numpy as np

from .ai_shader_gen import AudioTrackSampler, analyze_media_audio
from .media_player import detect_media_type
from .models import (
    AppConfig,
    ControllerConfig,
    SequenceProject,
    SpatialMapConfig,
    SpatialPoint3D,
    TimelineClip,
    TimelineTrack,
)
from .sequencer_effects import blend_layers, render_clip_on_leds
from .xlights_importer import XlightsRulesStore

logger = logging.getLogger(__name__)


@dataclass
class TargetLedSlice:
    """Resolved LED indices and local 1D u-coordinates for a track target."""
    target_id: str
    name: str
    kind: str  # "all" | "group" | "strip" | "zone" | "hue"
    indices: np.ndarray  # int32 array into unified RoomLayout (0..total_leds-1)
    u_1d: np.ndarray     # float32 normalized 0..1 along target


@dataclass
class RoomLayout:
    """Flattened high-FPS vector layout of every physical LED + Hue bulb in the room."""
    total_leds: int
    fseq_channel_count: int
    xyz: np.ndarray                 # (total_leds, 3) float32 in [-1, 1]
    led_meta: List[Dict[str, Any]]  # Compact per-segment metadata for browser 3D viewport
    targets: Dict[str, TargetLedSlice]
    # Fast vectorized scatter maps for FSEQ channel packing
    fseq_rgb_led_idx: np.ndarray    # int32 LED indices mapped to 3-ch RGB FSEQ offsets
    fseq_rgb_ch_off: np.ndarray     # int32 0-based channel byte offsets (R channel)
    fseq_5ch_led_idx: np.ndarray    # int32 LED indices mapped to 5-ch native RGBCCT offsets
    fseq_5ch_ch_off: np.ndarray     # int32 0-based channel byte offsets
    # Calibration flags
    has_calibrated_3d: bool = False
    strip_ranges: Dict[str, Tuple[int, int]] = field(default_factory=dict)  # canonical_id -> (start, end)


def build_room_layout(cfg: AppConfig, spatial_map: Optional[SpatialMapConfig] = None) -> RoomLayout:
    """Build flattened vectorized RoomLayout from live AppConfig + optional 3D SpatialMap."""
    smap_pts = spatial_map.points if spatial_map else {}
    has_cal = bool(spatial_map and spatial_map.source in ("video_2d", "video_3d", "manual") and spatial_map.mapped_leds > 0)

    xyz_chunks: List[np.ndarray] = []
    led_meta: List[Dict[str, Any]] = []
    strip_ranges: Dict[str, Tuple[int, int]] = {}
    targets: Dict[str, TargetLedSlice] = {}

    rgb_led_idx_list: List[np.ndarray] = []
    rgb_ch_off_list: List[np.ndarray] = []
    ch5_led_idx_list: List[np.ndarray] = []
    ch5_ch_off_list: List[np.ndarray] = []

    cursor_led = 0
    max_fseq_ch = 0

    # Collect enabled controllers and auto-layout positions if not calibrated
    ent_hue_channels = cfg.hue.entertainment_channels() if cfg.hue.enabled else []
    active_ctrls = [c for c in cfg.controllers if any(s.enabled and s.count > 0 for s in c.strips)]
    n_rows = max(1, len(active_ctrls) + (1 if ent_hue_channels else 0))

    for c_i, ctrl in enumerate(cfg.controllers):
        fseq_cursor = max(0, int(ctrl.fseq_start_channel) - 1)
        row_y = 0.72 - (c_i / max(1, n_rows - 1)) * 1.44 if n_rows > 1 else 0.0
        for si, s in enumerate(ctrl.strips):
            if not s.enabled or s.count <= 0:
                continue
            cnt = int(s.count)
            s_key = f"strip:{ctrl.id}:{si}"
            start_led = cursor_led
            end_led = cursor_led + cnt
            strip_ranges[s_key] = (start_led, end_led)

            # Resolve 3D coordinates: calibrated spatial map -> clean architectural default layout
            cal_list = smap_pts.get(s_key)
            if cal_list and len(cal_list) == cnt:
                pts = np.array([[p.x, p.y, p.z] for p in cal_list], dtype=np.float32)
            else:
                xs = np.linspace(-0.88, 0.88, cnt, dtype=np.float32)
                ys = np.full(cnt, row_y - si * 0.08, dtype=np.float32)
                zs = np.full(cnt, -0.35 + (c_i % 3) * 0.35, dtype=np.float32)
                pts = np.stack([xs, ys, zs], axis=-1)
            xyz_chunks.append(pts)

            # Channel scatter indices for FSEQ
            fseq_bpp = s.fseq_channels_per_led()
            led_ids = np.arange(start_led, end_led, dtype=np.int32)
            ch_offs = fseq_cursor + np.arange(cnt, dtype=np.int32) * fseq_bpp
            if fseq_bpp >= 5:
                ch5_led_idx_list.append(led_ids)
                ch5_ch_off_list.append(ch_offs)
            else:
                rgb_led_idx_list.append(led_ids)
                rgb_ch_off_list.append(ch_offs)
            fseq_cursor += cnt * fseq_bpp
            if fseq_cursor > max_fseq_ch:
                max_fseq_ch = fseq_cursor

            s_label = s.name or (ctrl.name if len([x for x in ctrl.strips if x.enabled and x.count > 0]) == 1 else f"{ctrl.name} · GPIO {s.pin}")
            led_meta.append(
                {
                    "id": s_key,
                    "kind": "strip",
                    "ctrl_id": ctrl.id,
                    "strip_idx": si,
                    "name": s_label,
                    "start": start_led,
                    "count": cnt,
                    "private": bool(ctrl.private or s.private),
                }
            )

            u_full = np.linspace(0.0, 1.0, cnt, dtype=np.float32) if cnt > 1 else np.array([0.5], dtype=np.float32)
            if s.reversed:
                u_full = 1.0 - u_full
            targets[s_key] = TargetLedSlice(
                target_id=s_key, name=s_label, kind="strip", indices=led_ids, u_1d=u_full
            )

            # Sub-zones within this GPIO strip
            for zi, z in enumerate(s.zones):
                zs_i = max(0, min(cnt, int(z.start_led)))
                ze_i = max(zs_i, min(cnt, int(z.stop_led)))
                z_cnt = ze_i - zs_i
                if z_cnt <= 0:
                    continue
                z_key = f"zone:{ctrl.id}:{si}:{zi}"
                z_ids = np.arange(start_led + zs_i, start_led + ze_i, dtype=np.int32)
                z_u = np.linspace(0.0, 1.0, z_cnt, dtype=np.float32) if z_cnt > 1 else np.array([0.5], dtype=np.float32)
                if z.reversed:
                    z_u = 1.0 - z_u
                z_label = z.name or f"{ctrl.name} · Zone {zi + 1}"
                targets[z_key] = TargetLedSlice(
                    target_id=z_key, name=z_label, kind="zone", indices=z_ids, u_1d=z_u
                )
                led_meta.append(
                    {
                        "id": z_key,
                        "kind": "zone",
                        "ctrl_id": ctrl.id,
                        "strip_idx": si,
                        "zone_idx": zi,
                        "name": z_label,
                        "start": start_led + zs_i,
                        "count": z_cnt,
                        "private": bool(ctrl.private or s.private or z.private),
                    }
                )

            cursor_led = end_led

    # Philips Hue bulbs (STRICTLY Entertainment Area bulbs ONLY; extra lights cannot be sequenced)
    if ent_hue_channels:
        hue_bpp = cfg.hue.fseq_channels_per_bulb()
        n_hue = len(ent_hue_channels)
        for h_i, ch in enumerate(ent_hue_channels):
            h_key = f"hue:{ch.channel_id}"
            idx_led = cursor_led
            strip_ranges[h_key] = (idx_led, idx_led + 1)
            cal_pt = smap_pts.get(h_key)
            if cal_pt and len(cal_pt) >= 1:
                pt = np.array([[cal_pt[0].x, cal_pt[0].y, cal_pt[0].z]], dtype=np.float32)
            else:
                ang = (h_i / max(1, n_hue)) * math.tau
                pt = np.array([[0.72 * math.cos(ang), 0.78, 0.72 * math.sin(ang)]], dtype=np.float32)
            xyz_chunks.append(pt)

            start_1b = ch.fseq_start_channel if ch.fseq_start_channel > 0 else (cfg.hue.fseq_start_channel + h_i * hue_bpp)
            ch_off = max(0, int(start_1b) - 1)
            arr_id = np.array([idx_led], dtype=np.int32)
            arr_off = np.array([ch_off], dtype=np.int32)
            if hue_bpp >= 5:
                ch5_led_idx_list.append(arr_id)
                ch5_ch_off_list.append(arr_off)
            else:
                rgb_led_idx_list.append(arr_id)
                rgb_ch_off_list.append(arr_off)
            if ch_off + hue_bpp > max_fseq_ch:
                max_fseq_ch = ch_off + hue_bpp

            targets[h_key] = TargetLedSlice(
                target_id=h_key,
                name=ch.name,
                kind="hue",
                indices=arr_id,
                u_1d=np.array([0.5], dtype=np.float32),
            )
            led_meta.append(
                {
                    "id": h_key,
                    "kind": "hue",
                    "channel_id": ch.channel_id,
                    "name": ch.name,
                    "start": idx_led,
                    "count": 1,
                    "private": bool(ch.private),
                }
            )
            cursor_led += 1

    total_leds = cursor_led
    xyz = np.concatenate(xyz_chunks, axis=0) if xyz_chunks else np.zeros((0, 3), dtype=np.float32)

    # All Lights master target
    all_ids = np.arange(total_leds, dtype=np.int32)
    all_u = np.linspace(0.0, 1.0, total_leds, dtype=np.float32) if total_leds > 1 else np.zeros(total_leds, dtype=np.float32)
    targets["all"] = TargetLedSlice(target_id="all", name="All Lights", kind="all", indices=all_ids, u_1d=all_u)

    # User-defined Groups as first-class Sequencer targets
    for g in cfg.groups:
        g_idx_parts: List[np.ndarray] = []
        for m in g.members:
            sl = targets.get(m)
            if sl is not None and sl.indices.size > 0:
                g_idx_parts.append(sl.indices)
        if g_idx_parts:
            g_ids = np.unique(np.concatenate(g_idx_parts)).astype(np.int32)
            g_u = np.linspace(0.0, 1.0, g_ids.size, dtype=np.float32) if g_ids.size > 1 else np.array([0.5], dtype=np.float32)
            targets[f"group:{g.id}"] = TargetLedSlice(
                target_id=f"group:{g.id}", name=g.name, kind="group", indices=g_ids, u_1d=g_u
            )

    # Pad FSEQ channel count to multiple of 4 (xLights standard)
    fseq_ch = ((max(3, max_fseq_ch) + 3) // 4) * 4

    return RoomLayout(
        total_leds=total_leds,
        fseq_channel_count=fseq_ch,
        xyz=xyz,
        led_meta=led_meta,
        targets=targets,
        fseq_rgb_led_idx=np.concatenate(rgb_led_idx_list) if rgb_led_idx_list else np.zeros(0, dtype=np.int32),
        fseq_rgb_ch_off=np.concatenate(rgb_ch_off_list) if rgb_ch_off_list else np.zeros(0, dtype=np.int32),
        fseq_5ch_led_idx=np.concatenate(ch5_led_idx_list) if ch5_led_idx_list else np.zeros(0, dtype=np.int32),
        fseq_5ch_ch_off=np.concatenate(ch5_ch_off_list) if ch5_ch_off_list else np.zeros(0, dtype=np.int32),
        has_calibrated_3d=has_cal,
        strip_ranges=strip_ranges,
    )


def pack_rgb_to_fseq_frame(rgb_u8: np.ndarray, layout: RoomLayout) -> bytes:
    """Pack (total_leds, 3) uint8 RGB into xLights channel buffer bytes (vectorized)."""
    buf = np.zeros(layout.fseq_channel_count, dtype=np.uint8)
    if layout.fseq_rgb_led_idx.size > 0:
        cols = rgb_u8[layout.fseq_rgb_led_idx]
        offs = layout.fseq_rgb_ch_off
        buf[offs] = cols[:, 0]
        buf[offs + 1] = cols[:, 1]
        buf[offs + 2] = cols[:, 2]
    if layout.fseq_5ch_led_idx.size > 0:
        cols = rgb_u8[layout.fseq_5ch_led_idx]
        offs = layout.fseq_5ch_ch_off
        w = np.minimum(np.minimum(cols[:, 0], cols[:, 1]), cols[:, 2])
        buf[offs] = cols[:, 0] - w
        buf[offs + 1] = cols[:, 1] - w
        buf[offs + 2] = cols[:, 2] - w
        buf[offs + 3] = w
        buf[offs + 4] = (w.astype(np.uint16) * 165 // 255).astype(np.uint8)
    return buf.tobytes()


def write_fseq_v2_zlib(
    dest_path: str,
    channel_count: int,
    fps: int,
    frames_bytes_iter: Callable[[], Any],
    frame_count: int,
) -> Dict[str, Any]:
    """Write a standard xLights FSEQ v2.0 zlib-compressed sequence file atomically."""
    step_ms = max(5, min(250, int(round(1000.0 / max(10, fps)))))
    block_frames = max(1, min(128, fps * 2))  # ~2 sec per zlib block for fast seeking
    compressed_blocks: List[Tuple[int, bytes]] = []

    buf = bytearray()
    block_start = 0
    written_frames = 0
    for frame_bytes in frames_bytes_iter():
        buf.extend(frame_bytes)
        written_frames += 1
        if (written_frames - block_start) >= block_frames:
            comp = zlib.compress(bytes(buf), level=6)
            compressed_blocks.append((block_start, comp))
            buf.clear()
            block_start = written_frames
    if buf:
        comp = zlib.compress(bytes(buf), level=6)
        compressed_blocks.append((block_start, comp))

    num_blocks = len(compressed_blocks)
    # 32-byte fixed header + 8 bytes per compression block entry
    data_offset = 32 + num_blocks * 8
    header = struct.pack(
        "<4sHBBHIIBBBBBBQ",
        b"PSEQ",
        data_offset,
        0,                  # minor
        2,                  # major v2
        32,                 # variable header offset (no var headers)
        channel_count,
        written_frames,
        step_ms,
        0,                  # flags
        2,                  # compression = zlib
        min(255, num_blocks) if num_blocks <= 255 else 0,
        0,                  # sparse ranges
        0,                  # flags2
        int(time.time() * 1000) & 0xFFFFFFFFFFFFFFFF,
    )
    # Note: FSEQ v2 stores num_blocks in uint8 (max 255 blocks); if >255 blocks, coalesce into larger blocks
    if num_blocks > 255:
        all_raw = b"".join(zlib.decompress(c) for _, c in compressed_blocks)
        new_bf = (written_frames + 253) // 254
        compressed_blocks = []
        for s_f in range(0, written_frames, new_bf):
            e_f = min(written_frames, s_f + new_bf)
            sl = all_raw[s_f * channel_count : e_f * channel_count]
            compressed_blocks.append((s_f, zlib.compress(sl, level=6)))
        num_blocks = len(compressed_blocks)
        data_offset = 32 + num_blocks * 8
        header = struct.pack(
            "<4sHBBHIIBBBBBBQ",
            b"PSEQ", data_offset, 0, 2, 32, channel_count, written_frames, step_ms,
            0, 2, num_blocks, 0, 0, int(time.time() * 1000) & 0xFFFFFFFFFFFFFFFF,
        )

    tmp = f"{dest_path}.tmp.{uuid.uuid4().hex[:8]}"
    try:
        with open(tmp, "wb") as f:
            f.write(header)
            for first_f, comp in compressed_blocks:
                f.write(struct.pack("<II", first_f, len(comp)))
            for _, comp in compressed_blocks:
                f.write(comp)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, dest_path)
    except Exception:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise

    return {
        "filename": os.path.basename(dest_path),
        "channels": channel_count,
        "frames": written_frames,
        "fps": round(1000.0 / step_ms, 2),
        "duration_sec": round((written_frames * step_ms) / 1000.0, 2),
        "size_bytes": os.path.getsize(dest_path),
    }


class SequencerManager:
    """Manages SequenceProjects, cached audio analysis, live rendering, and FSEQ baking."""

    def __init__(self, base_dir: str) -> None:
        self.base_dir = base_dir
        self.projects_dir = os.path.join(base_dir, "data", "projects")
        self.analysis_dir = os.path.join(base_dir, "data", "analysis")
        self.spatial_path = os.path.join(base_dir, "config", "spatial_map.json")
        self.media_dir = os.path.join(base_dir, "data", "media")
        self.fseq_dir = os.path.join(base_dir, "data", "fseq")
        os.makedirs(self.projects_dir, exist_ok=True)
        os.makedirs(self.analysis_dir, exist_ok=True)
        os.makedirs(os.path.dirname(self.spatial_path), exist_ok=True)

        self._lock = threading.RLock()
        self._spatial_map: SpatialMapConfig = self._load_spatial_map()
        self.xlights_rules: XlightsRulesStore = XlightsRulesStore(base_dir)
        self._active_project: Optional[SequenceProject] = None
        self._active_sampler: Optional[AudioTrackSampler] = None
        self._active_analysis: Dict[str, Any] = {}
        self._cached_layout_sig: str = ""
        self._cached_layout: Optional[RoomLayout] = None

    # ------------------------------------------------------------------
    # Spatial 3D Map Persistence
    # ------------------------------------------------------------------
    def _load_spatial_map(self) -> SpatialMapConfig:
        if os.path.isfile(self.spatial_path):
            try:
                with open(self.spatial_path, "r", encoding="utf-8") as f:
                    return SpatialMapConfig.model_validate(json.load(f))
            except Exception as exc:
                logger.warning("Failed loading spatial_map.json: %s", exc)
        return SpatialMapConfig()

    def get_spatial_map(self) -> SpatialMapConfig:
        with self._lock:
            return self._spatial_map.model_copy(deep=True)

    def save_spatial_map(self, smap: SpatialMapConfig) -> SpatialMapConfig:
        smap.updated_at = time.time()
        with self._lock:
            self._spatial_map = smap.model_copy(deep=True)
            self._cached_layout = None
            tmp = self.spatial_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(smap.model_dump_json(indent=2))
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.spatial_path)
            return self._spatial_map.model_copy(deep=True)

    def get_room_layout(self, cfg: AppConfig) -> RoomLayout:
        sig_parts = [
            f"{c.id}:{c.fseq_start_channel}:{[(s.enabled, s.count, s.strip_type, s.fseq_mode, s.reversed, [(z.start_led, z.stop_led, z.reversed) for z in s.zones]) for s in c.strips]}"
            for c in cfg.controllers
        ]
        ent_hue_sig = [(h.channel_id, h.fseq_start_channel) for h in cfg.hue.channels if h.in_entertainment]
        sig_parts.append(f"hue:{cfg.hue.enabled}:{cfg.hue.fseq_start_channel}:{cfg.hue.fseq_mode}:{ent_hue_sig}")
        sig_parts.append(f"grp:{[(g.id, tuple(g.members)) for g in cfg.groups]}")
        sig_parts.append(f"smap:{self._spatial_map.updated_at}:{self._spatial_map.mapped_leds}")
        sig = "|".join(sig_parts)
        with self._lock:
            if self._cached_layout is not None and self._cached_layout_sig == sig:
                return self._cached_layout
            layout = build_room_layout(cfg, self._spatial_map)
            self._cached_layout = layout
            self._cached_layout_sig = sig
            return layout

    def describe_room_models(self, cfg: AppConfig) -> List[Dict[str, Any]]:
        """Compact summary of every model/strip/zone/Hue/group with 3D bounds for UI & AI."""
        layout = self.get_room_layout(cfg)
        out: List[Dict[str, Any]] = []
        for tid, sl in layout.targets.items():
            pts = layout.xyz[sl.indices] if sl.indices.size > 0 else np.zeros((0, 3), dtype=np.float32)
            bmin = [round(float(x), 3) for x in pts.min(axis=0)] if pts.size else [0.0, 0.0, 0.0]
            bmax = [round(float(x), 3) for x in pts.max(axis=0)] if pts.size else [0.0, 0.0, 0.0]
            out.append(
                {
                    "id": tid,
                    "name": sl.name,
                    "kind": sl.kind,
                    "led_count": int(sl.indices.size),
                    "bounds_min": bmin,
                    "bounds_max": bmax,
                }
            )
        return out

    # ------------------------------------------------------------------
    # Sequence Project CRUD
    # ------------------------------------------------------------------
    def _project_path(self, project_id: str) -> str:
        safe = re.sub(r"[^a-zA-Z0-9_-]", "", project_id or "")
        if not safe:
            raise ValueError("Invalid project id")
        return os.path.join(self.projects_dir, f"{safe}.json")

    def list_projects(self) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for fn in sorted(os.listdir(self.projects_dir)):
            if not fn.endswith(".json"):
                continue
            full = os.path.join(self.projects_dir, fn)
            try:
                with open(full, "r", encoding="utf-8") as f:
                    d = json.load(f)
                out.append(
                    {
                        "id": d.get("id", fn[:-5]),
                        "name": d.get("name", "Untitled"),
                        "fps": d.get("fps", 60),
                        "duration_ms": d.get("duration_ms", 60000),
                        "media_file": d.get("media_file"),
                        "bpm": d.get("bpm", 120.0),
                        "clip_count": len(d.get("clips") or []),
                        "track_count": len(d.get("tracks") or []),
                        "linked_show_id": d.get("linked_show_id", ""),
                        "updated_at": d.get("updated_at", 0.0),
                    }
                )
            except Exception:
                continue
        out.sort(key=lambda x: x.get("updated_at", 0.0), reverse=True)
        return out

    def load_project(self, project_id: str) -> SequenceProject:
        path = self._project_path(project_id)
        if not os.path.isfile(path):
            raise KeyError(f"Sequence project '{project_id}' not found")
        with open(path, "r", encoding="utf-8") as f:
            return SequenceProject.model_validate(json.load(f))

    def create_default_tracks(self, cfg: AppConfig) -> List[TimelineTrack]:
        palette_cols = ["#38e4ff", "#f5b95b", "#2ee6a6", "#ff5cc8", "#b983ff", "#ff7b54", "#64b5ff"]
        tracks: List[TimelineTrack] = [
            TimelineTrack(id="trk_all", target_id="all", target_kind="all", name="All Lights (Master)", color="#38e4ff", layers_count=2)
        ]
        layout = self.get_room_layout(cfg)
        ci = 1
        for g in cfg.groups:
            # Skip groups that only contain non-sequenceable lights (e.g. extra Hue rooms)
            if f"group:{g.id}" not in layout.targets:
                continue
            tracks.append(
                TimelineTrack(
                    id=f"trk_grp_{g.id}",
                    target_id=f"group:{g.id}",
                    target_kind="group",
                    name=f"Group · {g.name}",
                    color=palette_cols[ci % len(palette_cols)],
                    layers_count=2,
                )
            )
            ci += 1
        for c in cfg.controllers:
            for si, s in enumerate(c.strips):
                if not s.enabled or s.count <= 0:
                    continue
                if s.zones:
                    for zi, z in enumerate(s.zones):
                        tracks.append(
                            TimelineTrack(
                                id=f"trk_z_{c.id}_{si}_{zi}",
                                target_id=f"zone:{c.id}:{si}:{zi}",
                                target_kind="zone",
                                name=z.name or f"{c.name} · Strip {zi + 1}",
                                color=palette_cols[ci % len(palette_cols)],
                                layers_count=2,
                            )
                        )
                        ci += 1
                else:
                    lbl = s.name or c.name
                    tracks.append(
                        TimelineTrack(
                            id=f"trk_s_{c.id}_{si}",
                            target_id=f"strip:{c.id}:{si}",
                            target_kind="strip",
                            name=lbl,
                            color=palette_cols[ci % len(palette_cols)],
                            layers_count=2,
                        )
                    )
                    ci += 1
        ent_hue = cfg.hue.entertainment_channels() if cfg.hue.enabled else []
        for ch in ent_hue:
            tracks.append(
                TimelineTrack(
                    id=f"trk_hue_{ch.channel_id}",
                    target_id=f"hue:{ch.channel_id}",
                    target_kind="hue",
                    name=f"Hue · {ch.name}",
                    color=palette_cols[ci % len(palette_cols)],
                    layers_count=1,
                )
            )
            ci += 1
        return tracks

    def save_project(self, proj: SequenceProject, cfg: Optional[AppConfig] = None) -> SequenceProject:
        if not proj.id:
            proj.id = f"seq_{uuid.uuid4().hex[:10]}"
        if not proj.tracks and cfg is not None:
            proj.tracks = self.create_default_tracks(cfg)
        if proj.media_file:
            proj.media_type = detect_media_type(proj.media_file)
        else:
            proj.media_type = "none"
        proj.updated_at = time.time()
        path = self._project_path(proj.id)
        tmp = path + ".tmp"
        with self._lock:
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(proj.model_dump_json(indent=2))
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
            if self._active_project is not None and self._active_project.id == proj.id:
                media_changed = self._active_project.media_file != proj.media_file
                self._active_project = proj.model_copy(deep=True)
                if media_changed:
                    self._refresh_active_audio_locked()
                elif self._active_sampler is not None:
                    self._active_sampler.bpm = proj.bpm
                    self._active_sampler.beat_offset_ms = float(proj.beat_offset_ms)
                    self._active_sampler._parse_stem_cues(proj.stem_cues)
            return proj.model_copy(deep=True)

    def delete_project(self, project_id: str) -> bool:
        path = self._project_path(project_id)
        with self._lock:
            if self._active_project is not None and self._active_project.id == project_id:
                self._active_project = None
            if os.path.isfile(path):
                os.remove(path)
                return True
            return False

    def set_active_project(self, proj: SequenceProject) -> Dict[str, Any]:
        with self._lock:
            self._active_project = proj.model_copy(deep=True)
            self._refresh_active_audio_locked()
            return dict(self._active_analysis)

    def get_active_project(self) -> Optional[SequenceProject]:
        with self._lock:
            return self._active_project.model_copy(deep=True) if self._active_project else None

    def get_active_analysis(self) -> Dict[str, Any]:
        with self._lock:
            return dict(self._active_analysis)

    def _refresh_active_audio_locked(self) -> None:
        proj = self._active_project
        if proj is None:
            self._active_analysis = {}
            self._active_sampler = None
            return
        if proj.media_file:
            mpath = os.path.join(self.media_dir, os.path.basename(proj.media_file))
            self._active_analysis = analyze_media_audio(mpath, self.analysis_dir)
            if self._active_analysis.get("has_audio") and self._active_analysis.get("duration_ms", 0) > 1000:
                if proj.duration_ms == 60000:
                    proj.duration_ms = int(self._active_analysis["duration_ms"])
        else:
            self._active_analysis = {"has_audio": False, "bpm": proj.bpm, "waveform": [], "beats_ms": [], "onsets_ms": []}
        self._active_sampler = AudioTrackSampler(
            analysis=self._active_analysis,
            stem_cues=proj.stem_cues,
            bpm=proj.bpm,
            beat_offset_ms=proj.beat_offset_ms,
        )

    def analyze_project_media(self, media_file: str) -> Dict[str, Any]:
        mpath = os.path.join(self.media_dir, os.path.basename(media_file))
        return analyze_media_audio(mpath, self.analysis_dir)

    # ------------------------------------------------------------------
    # Real-Time High-FPS Multi-Layer Frame Compositor
    # ------------------------------------------------------------------
    def render_frame(
        self,
        proj: SequenceProject,
        t_ms: float,
        cfg: AppConfig,
        sampler: Optional[AudioTrackSampler] = None,
        frame_step_ms: Optional[float] = None,
    ) -> Tuple[np.ndarray, bytes, RoomLayout]:
        """Render complete room RGB frame at `t_ms` -> (rgb_u8 (N,3), fseq_bytes, layout).

        Supports arbitrarily small resolution-independent sub-millisecond clip timings:
        normal clips are evaluated at exact `t_ms`; ultra-short micro-clips falling inside
        the current frame's shutter window `[t_ms - 0.5*step, t_ms + 0.5*step]` are never
        skipped (they render at their midpoint with smooth temporal coverage).
        """
        layout = self.get_room_layout(cfg)
        n = layout.total_leds
        if n <= 0:
            return np.zeros((0, 3), dtype=np.uint8), bytes(layout.fseq_channel_count), layout

        if sampler is None:
            with self._lock:
                if self._active_project is not None and self._active_project.id == proj.id and self._active_sampler is not None:
                    sampler = self._active_sampler
                else:
                    sampler = AudioTrackSampler(None, proj.stem_cues, proj.bpm, proj.beat_offset_ms)

        audio = sampler.sample(t_ms)
        canvas = np.zeros((n, 3), dtype=np.float32)

        any_solo = any(tr.solo for tr in proj.tracks)
        track_order = {tr.id: idx for idx, tr in enumerate(proj.tracks)}
        track_map = {tr.id: tr for tr in proj.tracks}

        step_ms = float(frame_step_ms) if frame_step_ms is not None else (1000.0 / max(10, proj.fps))
        win_lo = t_ms - 0.5 * step_ms
        win_hi = t_ms + 0.5 * step_ms

        # Filter clips active at `t_ms` (or micro-clips overlapping this frame's shutter window)
        active_clips: List[Tuple[int, int, int, TimelineClip, TimelineTrack, float, float]] = []
        for c_idx, clip in enumerate(proj.clips):
            if clip.muted:
                continue
            tr = track_map.get(clip.track_id)
            if tr is None or tr.muted:
                continue
            if any_solo and not tr.solo:
                continue
            if clip.start_ms <= t_ms <= clip.end_ms:
                eval_t = t_ms
                cov = 1.0
            else:
                # Sub-frame micro-clip capture: never drop short hits placed between frame ticks!
                clip_dur = max(0.0, float(clip.end_ms) - float(clip.start_ms))
                if clip_dur > 0.0 and clip_dur < step_ms and clip.end_ms > win_lo and clip.start_ms < win_hi:
                    overlap = min(win_hi, float(clip.end_ms)) - max(win_lo, float(clip.start_ms))
                    if overlap <= 0.0:
                        continue
                    eval_t = 0.5 * (float(clip.start_ms) + float(clip.end_ms))
                    # Perceptual energy-preserving temporal coverage (keeps micro-flashes crisp!)
                    cov = min(1.0, math.sqrt(overlap / max(1e-4, step_ms)))
                else:
                    continue
            active_clips.append((track_order.get(tr.id, 999), int(clip.layer), c_idx, clip, tr, eval_t, cov))

        active_clips.sort(key=lambda item: (item[0], item[1], item[2]))

        for _, _, _, clip, tr, eval_t, cov in active_clips:
            sl = layout.targets.get(tr.target_id)
            if sl is None or sl.indices.size == 0:
                continue
            pts = layout.xyz[sl.indices]
            rgb, alpha = render_clip_on_leds(
                clip=clip,
                u_1d=sl.u_1d,
                xyz=pts,
                t_ms=eval_t,
                fps=proj.fps,
                audio=audio,
                model_name=tr.name,
            )
            if cov < 0.999:
                alpha = alpha * cov
            base_slice = canvas[sl.indices]
            blended = blend_layers(base_slice, rgb, alpha, clip.layer_settings.blend_mode)
            canvas[sl.indices] = blended

        rgb_u8 = np.clip(np.round(canvas * 255.0), 0, 255).astype(np.uint8)
        fseq_bytes = pack_rgb_to_fseq_frame(rgb_u8, layout)
        return rgb_u8, fseq_bytes, layout

    def bake_project_to_fseq(
        self,
        proj: SequenceProject,
        cfg: AppConfig,
        output_filename: Optional[str] = None,
        progress_cb: Optional[Callable[[int, int], None]] = None,
        target_fps: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Bake full SequenceProject to standard xLights .fseq v2 zlib file at `target_fps` (or project.fps)."""
        layout = self.get_room_layout(cfg)
        fps = max(10, min(250, int(target_fps or proj.fps)))
        step_ms = 1000.0 / fps
        total_frames = max(1, int(math.ceil(proj.duration_ms / step_ms)))

        analysis = self.analyze_project_media(proj.media_file) if proj.media_file else {"has_audio": False, "bpm": proj.bpm}
        sampler = AudioTrackSampler(analysis, proj.stem_cues, proj.bpm, proj.beat_offset_ms)

        safe_base = re.sub(r'[/\\:*?"<>|\x00-\x1f]', "_", (output_filename or proj.name or "sequence").strip()) or "sequence"
        if not safe_base.lower().endswith(".fseq"):
            safe_base += ".fseq"
        dest = os.path.join(self.fseq_dir, safe_base)
        os.makedirs(self.fseq_dir, exist_ok=True)

        def _gen():
            last_report = 0.0
            for f_idx in range(total_frames):
                t_ms = f_idx * step_ms
                _, fseq_bytes, _ = self.render_frame(proj, t_ms, cfg, sampler=sampler, frame_step_ms=step_ms)
                yield fseq_bytes
                if progress_cb is not None:
                    now = time.monotonic()
                    if f_idx == total_frames - 1 or (now - last_report) >= 0.12:
                        last_report = now
                        progress_cb(f_idx + 1, total_frames)

        return write_fseq_v2_zlib(dest, layout.fseq_channel_count, fps, _gen, total_frames)
