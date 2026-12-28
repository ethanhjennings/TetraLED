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
import shutil
import struct
import threading
import time
import uuid
import zlib
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

import numpy as np

from .ai_jobs import AiJobQueue
from .ai_shader_gen import AudioTrackSampler, analyze_media_audio
from .custom_effects import CustomEffectStore, render_custom_effect
from .dither import MIN_LIT_PWM, dither_float_to_u8, quantize_rgb_float_to_u8
from .media_player import detect_media_type
from .models import (
    AppConfig,
    CustomEffectDef,
    SequenceProject,
    SpatialMapConfig,
    TimelineClip,
    TimelineTrack,
)
from .ollama_manager import OllamaManager
from .plugin_host import ShowLayoutLight, extract_show_layout_lights_from_config
from .sequencer_effects import ShaderStateBox, blend_layers, render_clip_on_leds
from .video_analyzer import VideoTrackSampler, analyze_media_video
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
    fseq_5ch_led_idx: np.ndarray    # int32 LED indices mapped to 5-ch native RGBCCT offsets (auto WW/CW)
    fseq_5ch_ch_off: np.ndarray     # int32 0-based channel byte offsets
    fseq_5ch_rgb_only_led_idx: np.ndarray = field(default_factory=lambda: np.zeros(0, dtype=np.int32))
    fseq_5ch_rgb_only_ch_off: np.ndarray = field(default_factory=lambda: np.zeros(0, dtype=np.int32))
    # Calibration flags
    has_calibrated_3d: bool = False
    strip_ranges: Dict[str, Tuple[int, int]] = field(default_factory=dict)  # canonical_id -> (start, end)
    # Per-LED model metadata for total-context shaders
    is_hue: np.ndarray = field(default_factory=lambda: np.zeros(0, dtype=np.float32))
    led_model_idx: np.ndarray = field(default_factory=lambda: np.zeros(0, dtype=np.float32))
    models_info: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    fseq_has_overlap: bool = False


def build_room_layout(
    cfg: AppConfig,
    spatial_map: Optional[SpatialMapConfig] = None,
    show_lights: Optional[List[ShowLayoutLight]] = None,
) -> RoomLayout:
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
    ch5_rgb_only_led_idx_list: List[np.ndarray] = []
    ch5_rgb_only_ch_off_list: List[np.ndarray] = []

    cursor_led = 0
    max_fseq_ch = 0

    # Collect enabled controllers and real-time show-eligible plugin lights
    plugin_lights = (
        show_lights if show_lights is not None else extract_show_layout_lights_from_config(cfg)
    )
    active_ctrls = [c for c in cfg.controllers if any(s.enabled and s.count > 0 for s in c.strips)]
    n_rows = max(1, len(active_ctrls) + (1 if plugin_lights else 0))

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
            fseq_base = (
                max(0, int(s.fseq_start_channel) - 1)
                if (s.fseq_start_channel is not None and int(s.fseq_start_channel) >= 1)
                else fseq_cursor
            )
            led_ids = np.arange(start_led, end_led, dtype=np.int32)
            ch_offs = fseq_base + np.arange(cnt, dtype=np.int32) * fseq_bpp
            if fseq_bpp >= 5:
                if s.use_rgb_only():
                    ch5_rgb_only_led_idx_list.append(led_ids)
                    ch5_rgb_only_ch_off_list.append(ch_offs)
                else:
                    ch5_led_idx_list.append(led_ids)
                    ch5_ch_off_list.append(ch_offs)
            else:
                rgb_led_idx_list.append(led_ids)
                rgb_ch_off_list.append(ch_offs)
            fseq_cursor = fseq_base + cnt * fseq_bpp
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

    # Show-eligible plugin lights (e.g. Philips Hue Entertainment Area bulbs)
    if plugin_lights:
        n_pl = len(plugin_lights)
        for h_i, pl in enumerate(plugin_lights):
            h_key = pl.id
            idx_led = cursor_led
            strip_ranges[h_key] = (idx_led, idx_led + 1)
            cal_pt = smap_pts.get(h_key)
            if cal_pt and len(cal_pt) >= 1:
                pt = np.array([[cal_pt[0].x, cal_pt[0].y, cal_pt[0].z]], dtype=np.float32)
            else:
                ang = (h_i / max(1, n_pl)) * math.tau
                pt = np.array([[0.72 * math.cos(ang), 0.78, 0.72 * math.sin(ang)]], dtype=np.float32)
            xyz_chunks.append(pt)

            ch_off = max(0, int(pl.fseq_start_channel) - 1)
            arr_id = np.array([idx_led], dtype=np.int32)
            arr_off = np.array([ch_off], dtype=np.int32)
            if pl.fseq_bpp >= 5:
                ch5_led_idx_list.append(arr_id)
                ch5_ch_off_list.append(arr_off)
            else:
                rgb_led_idx_list.append(arr_id)
                rgb_ch_off_list.append(arr_off)
            if ch_off + pl.fseq_bpp > max_fseq_ch:
                max_fseq_ch = ch_off + pl.fseq_bpp

            targets[h_key] = TargetLedSlice(
                target_id=h_key,
                name=pl.name,
                kind=pl.kind,
                indices=arr_id,
                u_1d=np.array([0.5], dtype=np.float32),
            )
            led_meta.append(
                {
                    "id": h_key,
                    "kind": pl.kind,
                    "is_point_light": bool(pl.is_point_light),
                    "channel_id": pl.channel_id,
                    "name": pl.name,
                    "start": idx_led,
                    "count": 1,
                    "private": bool(pl.private),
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

    # Precompute per-LED model index, Hue indicator, and model bounding-box/center dict for shaders
    is_hue_arr = np.zeros(total_leds, dtype=np.float32)
    led_model_idx_arr = np.zeros(total_leds, dtype=np.float32)
    models_info: Dict[str, Dict[str, Any]] = {}
    m_i = 0
    for meta in led_meta:
        mid = str(meta.get("id") or "")
        st_i = int(meta.get("start", 0))
        cnt_i = int(meta.get("count", 0))
        en_i = min(total_leds, st_i + cnt_i)
        if (meta.get("is_point_light") or meta.get("kind") == "hue") and 0 <= st_i < total_leds:
            is_hue_arr[st_i:en_i] = 1.0
        if (meta.get("kind") in ("strip", "hue") or meta.get("is_point_light")) and en_i > st_i:
            led_model_idx_arr[st_i:en_i] = float(m_i)
            m_i += 1
        if en_i > st_i:
            pts_m = xyz[st_i:en_i]
            models_info[mid] = {
                "name": meta.get("name", mid),
                "kind": meta.get("kind", "strip"),
                "start": st_i,
                "end": en_i,
                "count": en_i - st_i,
                "center": [round(float(v), 3) for v in pts_m.mean(axis=0)],
                "bounds_min": [round(float(v), 3) for v in pts_m.min(axis=0)],
                "bounds_max": [round(float(v), 3) for v in pts_m.max(axis=0)],
            }

    rgb_led_idx_arr = np.concatenate(rgb_led_idx_list) if rgb_led_idx_list else np.zeros(0, dtype=np.int32)
    rgb_ch_off_arr = np.concatenate(rgb_ch_off_list) if rgb_ch_off_list else np.zeros(0, dtype=np.int32)
    ch5_led_idx_arr = np.concatenate(ch5_led_idx_list) if ch5_led_idx_list else np.zeros(0, dtype=np.int32)
    ch5_ch_off_arr = np.concatenate(ch5_ch_off_list) if ch5_ch_off_list else np.zeros(0, dtype=np.int32)
    ch5_ro_led_idx_arr = (
        np.concatenate(ch5_rgb_only_led_idx_list) if ch5_rgb_only_led_idx_list else np.zeros(0, dtype=np.int32)
    )
    ch5_ro_ch_off_arr = (
        np.concatenate(ch5_rgb_only_ch_off_list) if ch5_rgb_only_ch_off_list else np.zeros(0, dtype=np.int32)
    )
    fseq_has_overlap = False
    byte_parts = []
    if rgb_ch_off_arr.size > 0:
        byte_parts.append((rgb_ch_off_arr[:, None] + np.arange(3, dtype=np.int32)).ravel())
    if ch5_ch_off_arr.size > 0:
        byte_parts.append((ch5_ch_off_arr[:, None] + np.arange(5, dtype=np.int32)).ravel())
    if ch5_ro_ch_off_arr.size > 0:
        byte_parts.append((ch5_ro_ch_off_arr[:, None] + np.arange(5, dtype=np.int32)).ravel())
    if byte_parts:
        all_bytes = np.concatenate(byte_parts) if len(byte_parts) > 1 else byte_parts[0]
        fseq_has_overlap = bool(np.unique(all_bytes).size != all_bytes.size)

    return RoomLayout(
        total_leds=total_leds,
        fseq_channel_count=fseq_ch,
        xyz=xyz,
        led_meta=led_meta,
        targets=targets,
        fseq_rgb_led_idx=rgb_led_idx_arr,
        fseq_rgb_ch_off=rgb_ch_off_arr,
        fseq_5ch_led_idx=ch5_led_idx_arr,
        fseq_5ch_ch_off=ch5_ch_off_arr,
        fseq_5ch_rgb_only_led_idx=ch5_ro_led_idx_arr,
        fseq_5ch_rgb_only_ch_off=ch5_ro_ch_off_arr,
        has_calibrated_3d=has_cal,
        strip_ranges=strip_ranges,
        is_hue=is_hue_arr,
        led_model_idx=led_model_idx_arr,
        models_info=models_info,
        fseq_has_overlap=fseq_has_overlap,
    )


def pack_rgb_to_fseq_frame(rgb_u8: np.ndarray, layout: RoomLayout) -> bytes:
    """Pack (total_leds, 3) uint8 RGB into xLights channel buffer bytes (vectorized, HTP on shared channels)."""
    buf = np.zeros(layout.fseq_channel_count, dtype=np.uint8)
    htp = bool(getattr(layout, "fseq_has_overlap", False))
    if layout.fseq_rgb_led_idx.size > 0:
        cols = rgb_u8[layout.fseq_rgb_led_idx]
        offs = layout.fseq_rgb_ch_off
        if htp:
            np.maximum.at(buf, offs, cols[:, 0])
            np.maximum.at(buf, offs + 1, cols[:, 1])
            np.maximum.at(buf, offs + 2, cols[:, 2])
        else:
            buf[offs] = cols[:, 0]
            buf[offs + 1] = cols[:, 1]
            buf[offs + 2] = cols[:, 2]
    if layout.fseq_5ch_led_idx.size > 0:
        cols = rgb_u8[layout.fseq_5ch_led_idx]
        offs = layout.fseq_5ch_ch_off
        w = np.minimum(np.minimum(cols[:, 0], cols[:, 1]), cols[:, 2])
        cw = (w.astype(np.uint16) * 165 // 255).astype(np.uint8)
        if htp:
            np.maximum.at(buf, offs, cols[:, 0] - w)
            np.maximum.at(buf, offs + 1, cols[:, 1] - w)
            np.maximum.at(buf, offs + 2, cols[:, 2] - w)
            np.maximum.at(buf, offs + 3, w)
            np.maximum.at(buf, offs + 4, cw)
        else:
            buf[offs] = cols[:, 0] - w
            buf[offs + 1] = cols[:, 1] - w
            buf[offs + 2] = cols[:, 2] - w
            buf[offs + 3] = w
            buf[offs + 4] = cw
    if layout.fseq_5ch_rgb_only_led_idx.size > 0:
        cols = rgb_u8[layout.fseq_5ch_rgb_only_led_idx]
        offs = layout.fseq_5ch_rgb_only_ch_off
        if htp:
            np.maximum.at(buf, offs, cols[:, 0])
            np.maximum.at(buf, offs + 1, cols[:, 1])
            np.maximum.at(buf, offs + 2, cols[:, 2])
        else:
            buf[offs] = cols[:, 0]
            buf[offs + 1] = cols[:, 1]
            buf[offs + 2] = cols[:, 2]
            buf[offs + 3] = 0
            buf[offs + 4] = 0
    return buf.tobytes()


def compute_fseq_step_ms(fps: int) -> int:
    """Return the exact integer millisecond step representable in an FSEQ v2 header (5..250 ms)."""
    return max(5, min(250, int(round(1000.0 / max(10, min(250, int(fps)))))))


class ProjectRevisionConflictError(RuntimeError):
    """Raised when saving a SequenceProject with a stale optimistic revision."""

    def __init__(self, expected_revision: int, current_revision: int) -> None:
        self.expected_revision = int(expected_revision)
        self.current_revision = int(current_revision)
        super().__init__(
            f"Project revision conflict (expected {self.expected_revision}, current {self.current_revision})"
        )


def write_fseq_v2_zlib(
    dest_path: str,
    channel_count: int,
    fps: int,
    frames_bytes_iter: Callable[[], Any],
    frame_count: int,
    step_ms: Optional[int] = None,
) -> Dict[str, Any]:
    """Write a standard xLights FSEQ v2.0 zlib-compressed sequence file atomically in O(1 block) RAM."""
    actual_step_ms = (
        max(5, min(250, int(step_ms)))
        if step_ms is not None
        else compute_fseq_step_ms(fps)
    )
    est_frames = max(1, int(frame_count))
    # Guarantee <= 254 compression blocks upfront (FSEQ v2 stores num_blocks as uint8 <= 255)
    # so even huge multi-hour high-FPS exports never need to decompress back into RAM!
    min_bf_for_cap = (est_frames + 253) // 254
    block_frames = max(1, min(128, max(10, int(fps)) * 2), min_bf_for_cap)

    block_meta: List[Tuple[int, int]] = []  # (first_frame_idx, compressed_byte_len)
    tmp_blocks = f"{dest_path}.blk.{uuid.uuid4().hex[:8]}"
    tmp_repack = ""
    tmp_out = f"{dest_path}.tmp.{uuid.uuid4().hex[:8]}"

    try:
        buf = bytearray()
        block_start = 0
        written_frames = 0
        with open(tmp_blocks, "wb") as bf:
            for frame_bytes in frames_bytes_iter():
                if len(frame_bytes) != channel_count:
                    raise ValueError(
                        f"FSEQ frame {written_frames} length ({len(frame_bytes)}) != channel_count ({channel_count})"
                    )
                buf.extend(frame_bytes)
                written_frames += 1
                if (written_frames - block_start) >= block_frames:
                    comp = zlib.compress(bytes(buf), level=6)
                    bf.write(comp)
                    block_meta.append((block_start, len(comp)))
                    buf.clear()
                    block_start = written_frames
            if buf:
                comp = zlib.compress(bytes(buf), level=6)
                bf.write(comp)
                block_meta.append((block_start, len(comp)))
                buf.clear()

        data_src_path = tmp_blocks
        num_blocks = len(block_meta)

        # Streaming safety fallback if an iterator yielded unexpectedly more frames than `frame_count`
        # predicted and exceeded 255 blocks: stream-repack block-by-block with O(1 block) RAM!
        if num_blocks > 255 and channel_count > 0:
            new_bf = (written_frames + 253) // 254
            new_chunk_bytes = new_bf * channel_count
            tmp_repack = f"{dest_path}.rpk.{uuid.uuid4().hex[:8]}"
            new_meta: List[Tuple[int, int]] = []
            pending = bytearray()
            out_frame_cursor = 0
            with open(tmp_blocks, "rb") as src_f, open(tmp_repack, "wb") as dst_f:
                for _, comp_len in block_meta:
                    raw_part = zlib.decompress(src_f.read(comp_len))
                    pending.extend(raw_part)
                    while len(pending) >= new_chunk_bytes:
                        comp = zlib.compress(bytes(pending[:new_chunk_bytes]), level=6)
                        dst_f.write(comp)
                        new_meta.append((out_frame_cursor, len(comp)))
                        del pending[:new_chunk_bytes]
                        out_frame_cursor += new_bf
                if pending:
                    comp = zlib.compress(bytes(pending), level=6)
                    dst_f.write(comp)
                    new_meta.append((out_frame_cursor, len(comp)))
                    pending.clear()
            block_meta = new_meta
            num_blocks = len(block_meta)
            data_src_path = tmp_repack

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
            actual_step_ms,
            0,                  # flags
            2,                  # compression = zlib
            num_blocks,
            0,                  # sparse ranges
            0,                  # flags2
            int(time.time() * 1000) & 0xFFFFFFFFFFFFFFFF,
        )

        with open(tmp_out, "wb") as out_f:
            out_f.write(header)
            for first_f, comp_len in block_meta:
                out_f.write(struct.pack("<II", first_f, comp_len))
            with open(data_src_path, "rb") as data_f:
                shutil.copyfileobj(data_f, out_f, 256 * 1024)
            out_f.flush()
            os.fsync(out_f.fileno())
        os.replace(tmp_out, dest_path)
    finally:
        for p in (tmp_blocks, tmp_repack, tmp_out):
            if p and os.path.exists(p):
                try:
                    os.remove(p)
                except OSError:
                    pass

    return {
        "filename": os.path.basename(dest_path),
        "channels": channel_count,
        "frames": written_frames,
        "fps": round(1000.0 / actual_step_ms, 2),
        "step_ms": actual_step_ms,
        "blocks": num_blocks,
        "duration_sec": round((written_frames * actual_step_ms) / 1000.0, 2),
        "size_bytes": os.path.getsize(dest_path),
    }


class SequencerManager:
    """Manages SequenceProjects, cached audio analysis, live rendering, and FSEQ baking."""

    def __init__(
        self,
        base_dir: str,
        get_show_lights: Optional[Callable[[], List[ShowLayoutLight]]] = None,
    ) -> None:
        self.base_dir = base_dir
        self._get_show_lights = get_show_lights
        self.projects_dir = os.path.join(base_dir, "data", "projects")
        self.analysis_dir = os.path.join(base_dir, "data", "analysis")
        self.spatial_path = os.path.join(base_dir, "config", "spatial_map.json")
        self.media_dir = os.path.join(base_dir, "data", "media")
        self.fseq_dir = os.path.join(base_dir, "data", "fseq")
        os.makedirs(self.projects_dir, exist_ok=True)
        os.makedirs(self.analysis_dir, exist_ok=True)
        os.makedirs(os.path.dirname(self.spatial_path), exist_ok=True)

        self._lock = threading.RLock()
        self._bake_lock = threading.Lock()
        self._active_bake_files: Dict[str, Tuple[str, str]] = {}
        self._active_bake_running: set[str] = set()
        self._spatial_map: SpatialMapConfig = self._load_spatial_map()
        self.xlights_rules: XlightsRulesStore = XlightsRulesStore(base_dir)
        self.custom_effects: CustomEffectStore = CustomEffectStore(base_dir)
        self.ai_jobs: AiJobQueue = AiJobQueue(base_dir)
        self.ollama: OllamaManager = OllamaManager()
        self._active_project: Optional[SequenceProject] = None
        self._active_sampler: Optional[AudioTrackSampler] = None
        self._active_video_sampler: Optional[VideoTrackSampler] = None
        self._active_analysis: Dict[str, Any] = {}
        self._active_video_analysis: Dict[str, Any] = {}
        self._shader_states: Dict[str, ShaderStateBox] = {}
        self._last_clip_rgb: Dict[str, np.ndarray] = {}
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
        show_lights = (
            self._get_show_lights()
            if self._get_show_lights is not None
            else extract_show_layout_lights_from_config(cfg)
        )
        sig_parts = [
            f"{c.id}:{c.fseq_start_channel}:{[(s.enabled, s.count, s.strip_type, s.fseq_mode, s.rgb_only, s.fseq_start_channel, s.reversed, [(z.start_led, z.stop_led, z.reversed) for z in s.zones]) for s in c.strips]}"
            for c in cfg.controllers
        ]
        pl_sig = [(pl.id, pl.fseq_start_channel, pl.fseq_bpp, pl.private) for pl in show_lights]
        sig_parts.append(f"plugins:{tuple(cfg.enabled_plugins)}:{pl_sig}")
        sig_parts.append(f"grp:{[(g.id, tuple(g.members)) for g in cfg.groups]}")
        sig_parts.append(f"smap:{self._spatial_map.updated_at}:{self._spatial_map.mapped_leds}")
        sig = "|".join(sig_parts)
        with self._lock:
            if self._cached_layout is not None and self._cached_layout_sig == sig:
                return self._cached_layout
            layout = build_room_layout(cfg, self._spatial_map, show_lights=show_lights)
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
        show_lights = (
            self._get_show_lights()
            if self._get_show_lights is not None
            else extract_show_layout_lights_from_config(cfg)
        )
        for pl in show_lights:
            tracks.append(
                TimelineTrack(
                    id=f"trk_{pl.kind}_{pl.channel_id}",
                    target_id=pl.id,
                    target_kind=pl.kind,
                    name=f"{pl.kind.title()} · {pl.name}",
                    color=palette_cols[ci % len(palette_cols)],
                    layers_count=1,
                )
            )
            ci += 1
        return tracks

    def save_project(
        self,
        proj: SequenceProject,
        cfg: Optional[AppConfig] = None,
        expected_revision: Optional[int] = None,
        force: bool = False,
    ) -> SequenceProject:
        if not proj.id:
            proj.id = f"seq_{uuid.uuid4().hex[:10]}"
        if not proj.tracks and cfg is not None:
            proj.tracks = self.create_default_tracks(cfg)
        if proj.media_file:
            proj.media_type = detect_media_type(proj.media_file)
        else:
            proj.media_type = "none"
        path = self._project_path(proj.id)
        tmp = f"{path}.tmp.{uuid.uuid4().hex[:8]}"
        with self._lock:
            if os.path.isfile(path):
                cur_rev = 1
                try:
                    with open(path, "r", encoding="utf-8") as rf:
                        cur_rev = max(1, int(json.load(rf).get("revision", 1)))
                except Exception:
                    cur_rev = 1
                if not force:
                    # Always enforce optimistic concurrency against disk revision on persisted updates
                    # (using explicit `expected_revision` when provided, or the submitted project's own revision).
                    exp_rev = (
                        int(expected_revision)
                        if expected_revision is not None
                        else int(proj.revision or 0)
                    )
                    if exp_rev != cur_rev:
                        raise ProjectRevisionConflictError(exp_rev, cur_rev)
                proj.revision = cur_rev + 1
            else:
                if not force and expected_revision is not None and int(expected_revision) not in (0, 1):
                    raise ProjectRevisionConflictError(int(expected_revision), 0)
                proj.revision = max(1, int(proj.revision or 1))
            proj.updated_at = time.time()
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

    def set_project_linked_show(self, project_id: str, show_id: str) -> Optional[SequenceProject]:
        """Atomically update ONLY `linked_show_id` on the latest persisted project (never clobbers concurrent edits)."""
        with self._lock:
            try:
                latest = self.load_project(project_id)
            except KeyError:
                return None
            if latest.linked_show_id == show_id:
                return latest
            latest.linked_show_id = show_id
            return self.save_project(latest)

    def set_project_stem_cues(self, project_id: str, stem_cues: Dict[str, Any]) -> SequenceProject:
        """Atomically update ONLY `stem_cues` on the latest persisted project."""
        with self._lock:
            latest = self.load_project(project_id)
            latest.stem_cues = stem_cues
            return self.save_project(latest)

    def rename_media_references(self, old_name: str, new_name: str) -> int:
        """Update `media_file` / `media_type` on all saved projects (and active in-memory project)."""
        new_type = detect_media_type(new_name)
        updated = 0
        with self._lock:
            for fn in sorted(os.listdir(self.projects_dir)):
                if not fn.endswith(".json"):
                    continue
                pid = fn[:-5]
                try:
                    proj = self.load_project(pid)
                except Exception:
                    continue
                if proj.media_file and (proj.media_file == old_name or os.path.basename(proj.media_file) == old_name):
                    proj.media_file = new_name
                    proj.media_type = new_type
                    self.save_project(proj)
                    updated += 1
            if self._active_project is not None and self._active_project.media_file and (
                self._active_project.media_file == old_name
                or os.path.basename(self._active_project.media_file) == old_name
            ):
                self._active_project = self._active_project.model_copy(
                    update={"media_file": new_name, "media_type": new_type}
                )
                self._refresh_active_audio_locked()
        return updated

    def get_project_analysis(self, proj: SequenceProject) -> Dict[str, Any]:
        """Return audio analysis for `proj` without mutating `_active_project`."""
        with self._lock:
            if self._active_project is not None and self._active_project.id == proj.id:
                return dict(self._active_analysis)
        if proj.media_file:
            return self.analyze_project_media(proj.media_file)
        return {}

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

    def get_active_project_readonly(self) -> Optional[SequenceProject]:
        """Return a shared read-only snapshot reference without deep-copying clips on hot paths."""
        with self._lock:
            return self._active_project

    def get_active_project_id(self) -> str:
        """Return the active project's ID without copying the project graph."""
        with self._lock:
            return self._active_project.id if self._active_project else ""

    def get_active_analysis(self) -> Dict[str, Any]:
        with self._lock:
            return dict(self._active_analysis)

    def _refresh_active_audio_locked(self) -> None:
        proj = self._active_project
        if proj is None:
            self._active_analysis = {}
            self._active_video_analysis = {}
            self._active_sampler = None
            self._active_video_sampler = None
            return
        if proj.media_file:
            mpath = os.path.join(self.media_dir, os.path.basename(proj.media_file))
            self._active_analysis = analyze_media_audio(mpath, self.analysis_dir)
            if self._active_analysis.get("has_audio") and self._active_analysis.get("duration_ms", 0) > 1000:
                if proj.duration_ms == 60000:
                    proj.duration_ms = int(self._active_analysis["duration_ms"])
            if detect_media_type(mpath) == "video":
                self._active_video_analysis = analyze_media_video(mpath, self.analysis_dir)
            else:
                self._active_video_analysis = {"has_video": False}
        else:
            self._active_analysis = {"has_audio": False, "bpm": proj.bpm, "waveform": [], "beats_ms": [], "onsets_ms": []}
            self._active_video_analysis = {"has_video": False}
        self._active_sampler = AudioTrackSampler(
            analysis=self._active_analysis,
            stem_cues=proj.stem_cues,
            bpm=proj.bpm,
            beat_offset_ms=proj.beat_offset_ms,
        )
        self._active_video_sampler = VideoTrackSampler(self._active_video_analysis)

    def analyze_project_media(self, media_file: str) -> Dict[str, Any]:
        mpath = os.path.join(self.media_dir, os.path.basename(media_file))
        return analyze_media_audio(mpath, self.analysis_dir)

    def analyze_project_video(self, media_file: str) -> Dict[str, Any]:
        if not media_file:
            return {"has_video": False}
        mpath = os.path.join(self.media_dir, os.path.basename(media_file))
        return analyze_media_video(mpath, self.analysis_dir)

    def get_active_video_sampler(self, media_file: Optional[str] = None) -> VideoTrackSampler:
        with self._lock:
            if (
                self._active_video_sampler is not None
                and (not media_file or (self._active_project and self._active_project.media_file == media_file))
            ):
                return self._active_video_sampler
        if media_file:
            return VideoTrackSampler(self.analyze_project_video(media_file))
        return VideoTrackSampler(None)

    @staticmethod
    def unwrap_ai_clip(proj: SequenceProject, clip_id: str) -> SequenceProject:
        """Delete outer AI prompt clip and promote its `ai_children` to standalone timeline clips."""
        out = proj.model_copy(deep=True)
        idx = next((i for i, c in enumerate(out.clips) if c.id == clip_id), -1)
        if idx < 0:
            raise KeyError(f"Clip '{clip_id}' not found")
        parent = out.clips[idx]
        if not parent.ai_children:
            raise ValueError("This clip has no nested AI child effects to unwrap")
        promoted: List[TimelineClip] = []
        for ci, ch in enumerate(parent.ai_children):
            c_copy = ch.model_copy(deep=True)
            c_copy.id = f"clip_{uuid.uuid4().hex[:8]}"
            if not c_copy.track_id:
                c_copy.track_id = parent.track_id
            c_copy.ai_children = []
            c_copy.ai_expanded = False
            promoted.append(c_copy)
        out.clips = out.clips[:idx] + promoted + out.clips[idx + 1 :]
        return out

    # ------------------------------------------------------------------
    # Real-Time High-FPS Multi-Layer Frame Compositor
    # ------------------------------------------------------------------
    def _build_slice_extra_ctx(
        self,
        layout: RoomLayout,
        indices: np.ndarray,
        fps: float,
        state_store: Dict[str, ShaderStateBox],
        dt_sec: Optional[float] = None,
        frame_index: Optional[int] = None,
    ) -> Dict[str, Any]:
        ctx: Dict[str, Any] = {
            "dt": float(dt_sec) if dt_sec is not None else (1.0 / max(10.0, float(fps))),
            "is_hue": layout.is_hue[indices] if layout.is_hue.size == layout.total_leds else np.zeros(indices.size, dtype=np.float32),
            "led_model_idx": layout.led_model_idx[indices] if layout.led_model_idx.size == layout.total_leds else np.zeros(indices.size, dtype=np.float32),
            "models": layout.models_info,
            "state_store": state_store,
        }
        if frame_index is not None:
            ctx["frame_idx_override"] = int(frame_index)
        return ctx

    def render_studio_preview(
        self,
        effect_def: CustomEffectDef,
        target_id: str,
        t_ms: float,
        fps: int,
        cfg: AppConfig,
        audio: Dict[str, Any],
        video: Optional[Dict[str, Any]] = None,
        param_overrides: Optional[Dict[str, Any]] = None,
        dither_frame_idx: Optional[int] = None,
    ) -> Tuple[np.ndarray, bytes, RoomLayout]:
        """Render a live Effect Studio draft onto `target_id` (default 'all') for real-time room & 3D preview."""
        layout = self.get_room_layout(cfg)
        n = layout.total_leds
        if n <= 0:
            return np.zeros((0, 3), dtype=np.uint8), bytes(layout.fseq_channel_count), layout
        sl = layout.targets.get(target_id or "all") or layout.targets.get("all")
        canvas = np.zeros((n, 3), dtype=np.float32)
        if sl is not None and sl.indices.size > 0:
            pts = layout.xyz[sl.indices]
            extra_ctx = self._build_slice_extra_ctx(layout, sl.indices, fps, self._shader_states)
            rgb, alpha = render_custom_effect(
                effect_def=effect_def,
                u_1d=sl.u_1d,
                xyz=pts,
                t_ms=t_ms,
                local_t=t_ms / 1000.0,
                progress=((t_ms / 1000.0) % 10.0) / 10.0,
                duration_sec=10.0,
                fps=fps,
                audio=audio,
                video=video,
                prev_rgb=canvas[sl.indices],
                state_store=self._shader_states,
                state_prefix=f"studio_prev:{target_id}",
                extra_ctx=extra_ctx,
                param_overrides=param_overrides,
                model_name=sl.name,
            )
            canvas[sl.indices] = blend_layers(canvas[sl.indices], rgb, alpha, "normal")
        if dither_frame_idx is not None:
            rgb_u8 = dither_float_to_u8(np.clip(canvas, 0.0, 1.0) * 255.0, dither_frame_idx, eff_fps=float(fps))
        else:
            rgb_u8 = quantize_rgb_float_to_u8(
                np.clip(canvas, 0.0, 1.0) * 255.0,
                min_lit=float(getattr(cfg, "black_floor", MIN_LIT_PWM)),
            )
        fseq_bytes = pack_rgb_to_fseq_frame(rgb_u8, layout)
        return rgb_u8, fseq_bytes, layout

    def render_frame(
        self,
        proj: SequenceProject,
        t_ms: float,
        cfg: AppConfig,
        sampler: Optional[AudioTrackSampler] = None,
        frame_step_ms: Optional[float] = None,
        video_sampler: Optional[VideoTrackSampler] = None,
        state_store: Optional[Dict[str, ShaderStateBox]] = None,
        layout: Optional[RoomLayout] = None,
        last_rgb_store: Optional[Dict[str, np.ndarray]] = None,
        render_fps: Optional[float] = None,
        frame_index: Optional[int] = None,
        dither_frame_idx: Optional[int] = None,
    ) -> Tuple[np.ndarray, bytes, RoomLayout]:
        """Render complete room RGB frame at `t_ms` -> (rgb_u8 (N,3), fseq_bytes, layout).

        Supports:
        - Arbitrarily small resolution-independent sub-millisecond clip timings
        - Total shader context (3D/spherical/model coords, 50 Hz audio + 8-band FFT, 16x9 video, prev_rgb, stateful ctx['state'])
        - Reusable Effect Studio `custom_effect` clips
        - 1-level nested editable AI child clips (`clip.ai_children`)
        - Isolated per-export layout, shader state, previous-frame RGB history, and exact encoded `dt`
        """
        layout = layout if layout is not None else self.get_room_layout(cfg)
        n = layout.total_leds
        if n <= 0:
            return np.zeros((0, 3), dtype=np.uint8), bytes(layout.fseq_channel_count), layout

        if sampler is None:
            with self._lock:
                if self._active_project is not None and self._active_project.id == proj.id and self._active_sampler is not None:
                    sampler = self._active_sampler
                else:
                    sampler = AudioTrackSampler(None, proj.stem_cues, proj.bpm, proj.beat_offset_ms)

        if video_sampler is None:
            with self._lock:
                if self._active_project is not None and self._active_project.id == proj.id and self._active_video_sampler is not None:
                    video_sampler = self._active_video_sampler
                else:
                    video_sampler = VideoTrackSampler(None)

        s_store = state_store if state_store is not None else self._shader_states
        lrgb_store = last_rgb_store if last_rgb_store is not None else self._last_clip_rgb
        audio = sampler.sample(t_ms)
        video = video_sampler.sample(t_ms)
        canvas = np.zeros((n, 3), dtype=np.float32)

        any_solo = any(tr.solo for tr in proj.tracks)
        track_order = {tr.id: idx for idx, tr in enumerate(proj.tracks)}
        track_map = {tr.id: tr for tr in proj.tracks}

        step_ms = (
            float(frame_step_ms)
            if frame_step_ms is not None
            else (1000.0 / max(10.0, float(render_fps or proj.fps)))
        )
        eff_dt_sec = step_ms / 1000.0
        eff_fps = float(render_fps) if render_fps is not None else (1000.0 / max(1.0, step_ms))
        eff_fps_int = max(1, int(round(eff_fps)))
        win_lo = t_ms - 0.5 * step_ms
        win_hi = t_ms + 0.5 * step_ms

        def _clip_active_window(c: TimelineClip) -> Optional[Tuple[float, float]]:
            if c.start_ms <= t_ms <= c.end_ms:
                return (t_ms, 1.0)
            clip_dur = max(0.0, float(c.end_ms) - float(c.start_ms))
            if clip_dur > 0.0 and clip_dur < step_ms and c.end_ms > win_lo and c.start_ms < win_hi:
                overlap = min(win_hi, float(c.end_ms)) - max(win_lo, float(c.start_ms))
                if overlap > 0.0:
                    return (0.5 * (float(c.start_ms) + float(c.end_ms)), min(1.0, math.sqrt(overlap / max(1e-4, step_ms))))
            return None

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
            hit = _clip_active_window(clip)
            if hit is None:
                continue
            active_clips.append((track_order.get(tr.id, 999), int(clip.layer), c_idx, clip, tr, hit[0], hit[1]))

        active_clips.sort(key=lambda item: (item[0], item[1], item[2]))

        def _render_single_into_canvas(
            c_obj: TimelineClip,
            tr_obj: TimelineTrack,
            eval_t: float,
            cov: float,
            state_key: str,
            alpha_mult: float = 1.0,
        ) -> None:
            sl = layout.targets.get(tr_obj.target_id)
            if sl is None or sl.indices.size == 0:
                return
            pts = layout.xyz[sl.indices]
            base_slice = canvas[sl.indices]
            sbox = s_store.get(state_key)
            if sbox is None:
                sbox = ShaderStateBox()
                s_store[state_key] = sbox
            last_rgb = lrgb_store.get(state_key)
            if last_rgb is not None and last_rgb.shape != (sl.indices.size, 3):
                last_rgb = None
            extra_ctx = self._build_slice_extra_ctx(
                layout,
                sl.indices,
                eff_fps,
                s_store,
                dt_sec=eff_dt_sec,
                frame_index=frame_index,
            )
            rgb, alpha = render_clip_on_leds(
                clip=c_obj,
                u_1d=sl.u_1d,
                xyz=pts,
                t_ms=eval_t,
                fps=eff_fps_int,
                audio=audio,
                model_name=tr_obj.name,
                video=video,
                prev_rgb=base_slice,
                last_rgb=last_rgb,
                state_box=sbox,
                extra_ctx=extra_ctx,
                custom_effect_resolver=self.custom_effects.get_effect,
            )
            lrgb_store[state_key] = rgb
            eff_mult = cov * alpha_mult
            if eff_mult < 0.999:
                alpha = alpha * eff_mult
            canvas[sl.indices] = blend_layers(base_slice, rgb, alpha, c_obj.layer_settings.blend_mode)

        for _, _, _, clip, tr, eval_t, cov in active_clips:
            if clip.ai_children:
                # Outer AI container: render outer code first if present, then composite active nested children!
                if clip.ai_code.strip():
                    _render_single_into_canvas(clip, tr, eval_t, cov, f"p:{proj.id}:{clip.id}")
                parent_opacity = float(clip.layer_settings.opacity)
                sorted_children = sorted(
                    enumerate(clip.ai_children),
                    key=lambda pair: (int(pair[1].layer), pair[0]),
                )
                for ci, child in sorted_children:
                    if child.muted:
                        continue
                    c_hit = _clip_active_window(child)
                    if c_hit is None:
                        continue
                    c_tr = track_map.get(child.track_id) or tr
                    if c_tr.muted or (any_solo and not c_tr.solo):
                        continue
                    _render_single_into_canvas(
                        child,
                        c_tr,
                        c_hit[0],
                        c_hit[1] * cov,
                        f"p:{proj.id}:{clip.id}:c:{child.id or ci}",
                        alpha_mult=parent_opacity,
                    )
            else:
                _render_single_into_canvas(clip, tr, eval_t, cov, f"p:{proj.id}:{clip.id}")

        if dither_frame_idx is not None:
            eff_fps_val = float(render_fps if render_fps is not None else proj.fps)
            rgb_u8 = dither_float_to_u8(np.clip(canvas, 0.0, 1.0) * 255.0, dither_frame_idx, eff_fps=eff_fps_val)
        else:
            rgb_u8 = quantize_rgb_float_to_u8(
                np.clip(canvas, 0.0, 1.0) * 255.0,
                min_lit=float(getattr(cfg, "black_floor", MIN_LIT_PWM)),
            )
        fseq_bytes = pack_rgb_to_fseq_frame(rgb_u8, layout)
        return rgb_u8, fseq_bytes, layout

    @staticmethod
    def _sanitize_bake_filename(raw_name: str) -> str:
        safe = re.sub(r'[/\\:*?"<>|\x00-\x1f]', "_", (raw_name or "sequence").strip()).lstrip(".") or "sequence"
        if not safe.lower().endswith(".fseq"):
            safe += ".fseq"
        return safe

    def reserve_bake_filename(
        self,
        proj: SequenceProject,
        cfg: AppConfig,
        requested_filename: Optional[str] = None,
        overwrite: bool = False,
        token: Optional[str] = None,
    ) -> str:
        """Reserve a unique `.fseq` destination for `proj`, preventing same- and cross-project races."""
        owner_show_id = proj.linked_show_id or f"show_{proj.id}"
        explicit = bool(requested_filename and requested_filename.strip())
        if explicit:
            candidate = self._sanitize_bake_filename(requested_filename or "")
        else:
            existing_own = next((s for s in cfg.shows if s.id == owner_show_id and s.fseq_file), None)
            if existing_own is not None:
                candidate = self._sanitize_bake_filename(existing_own.fseq_file)
            else:
                candidate = self._sanitize_bake_filename(proj.name or "sequence")

        short_id = re.sub(r"[^a-zA-Z0-9_-]", "", proj.id or "")[-8:] or "proj"
        tok = token or uuid.uuid4().hex[:12]
        with self._bake_lock:
            for active_key, (h_pid, h_tok) in self._active_bake_files.items():
                if h_pid == proj.id and h_tok != tok:
                    raise FileExistsError(
                        f"A bake for project '{proj.name or proj.id}' is already in progress "
                        f"({active_key}); wait for it to finish"
                    )

            def _conflict_reason(name: str) -> Optional[str]:
                key = name.lower()
                holder = self._active_bake_files.get(key)
                if holder is not None and holder != (proj.id, tok):
                    return f"'{name}' is currently being baked ({holder[0]})"
                other_show = next((s for s in cfg.shows if s.fseq_file.lower() == key and s.id != owner_show_id), None)
                if other_show is not None:
                    return f"'{name}' belongs to another show ('{other_show.name}')"
                own_show = next((s for s in cfg.shows if s.id == owner_show_id and s.fseq_file.lower() == key), None)
                dest_path = os.path.join(self.fseq_dir, name)
                if os.path.exists(dest_path) and own_show is None and holder != (proj.id, tok):
                    return f"'{name}' already exists on disk and is not linked to this project"
                return None

            reason = _conflict_reason(candidate)
            if reason is not None:
                if explicit:
                    if not overwrite:
                        raise FileExistsError(f"{reason}; choose another filename or set overwrite=true")
                    holder = self._active_bake_files.get(candidate.lower())
                    if holder is not None and holder != (proj.id, tok):
                        raise FileExistsError(f"{reason}; wait for it to finish")
                else:
                    stem = candidate[:-5]
                    candidate = f"{stem}_{short_id}.fseq"
                    suffix = 2
                    while _conflict_reason(candidate) is not None:
                        candidate = f"{stem}_{short_id}_{suffix}.fseq"
                        suffix += 1

            self._active_bake_files[candidate.lower()] = (proj.id, tok)
            return candidate

    def release_bake_filename(self, filename: str, project_id: str, token: Optional[str] = None) -> None:
        key = (filename or "").lower()
        with self._bake_lock:
            holder = self._active_bake_files.get(key)
            if holder is not None and holder[0] == project_id and (token is None or holder[1] == token):
                self._active_bake_files.pop(key, None)

    def bake_project_to_fseq(
        self,
        proj: SequenceProject,
        cfg: AppConfig,
        output_filename: Optional[str] = None,
        progress_cb: Optional[Callable[[int, int], None]] = None,
        target_fps: Optional[int] = None,
        overwrite: bool = False,
        reservation_token: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Bake full SequenceProject to standard xLights .fseq v2 zlib file at `target_fps` (or project.fps)."""
        # Freeze complete room layout & isolated per-export render state upfront so live config edits
        # or prior exports can NEVER corrupt channel alignment or leak stateful shader history!
        frozen_layout = self.get_room_layout(cfg)
        fps = max(10, min(250, int(target_fps or proj.fps)))
        # FSEQ v2 stores `step_ms` as an integer uint8 (5..250 ms): compute the exact representable
        # integer step BEFORE rendering so exported cues never drift against music!
        actual_step_ms = compute_fseq_step_ms(fps)
        step_ms = float(actual_step_ms)
        actual_fps = 1000.0 / step_ms
        total_frames = max(1, int(math.ceil(proj.duration_ms / step_ms)))

        analysis = self.analyze_project_media(proj.media_file) if proj.media_file else {"has_audio": False, "bpm": proj.bpm}
        sampler = AudioTrackSampler(analysis, proj.stem_cues, proj.bpm, proj.beat_offset_ms)
        video_ana = self.analyze_project_video(proj.media_file) if proj.media_file else {"has_video": False}
        video_sampler = VideoTrackSampler(video_ana)
        bake_states: Dict[str, ShaderStateBox] = {}
        bake_last_rgb: Dict[str, np.ndarray] = {}

        already_reserved = False
        active_tok = reservation_token or uuid.uuid4().hex[:12]
        with self._bake_lock:
            own_key = self._sanitize_bake_filename(output_filename).lower() if (output_filename and output_filename.strip()) else ""
            holder = self._active_bake_files.get(own_key) if own_key else None
            if (
                holder is not None
                and holder[0] == proj.id
                and own_key not in self._active_bake_running
                and (reservation_token is None or holder[1] == reservation_token)
            ):
                already_reserved = True
                active_tok = holder[1]
                self._active_bake_running.add(own_key)
        if already_reserved:
            safe_base = self._sanitize_bake_filename(output_filename or "")
        else:
            safe_base = self.reserve_bake_filename(
                proj, cfg, output_filename, overwrite=overwrite, token=active_tok
            )
            with self._bake_lock:
                self._active_bake_running.add(safe_base.lower())
        dest = os.path.join(self.fseq_dir, safe_base)
        os.makedirs(self.fseq_dir, exist_ok=True)

        def _gen():
            last_report = 0.0
            for f_idx in range(total_frames):
                t_ms = f_idx * step_ms
                _, fseq_bytes, _ = self.render_frame(
                    proj,
                    t_ms,
                    cfg,
                    sampler=sampler,
                    frame_step_ms=step_ms,
                    video_sampler=video_sampler,
                    state_store=bake_states,
                    layout=frozen_layout,
                    last_rgb_store=bake_last_rgb,
                    render_fps=actual_fps,
                    frame_index=f_idx,
                )
                yield fseq_bytes
                if progress_cb is not None:
                    now = time.monotonic()
                    if f_idx == total_frames - 1 or (now - last_report) >= 0.12:
                        last_report = now
                        progress_cb(f_idx + 1, total_frames)

        try:
            return write_fseq_v2_zlib(
                dest, frozen_layout.fseq_channel_count, fps, _gen, total_frames, step_ms=actual_step_ms
            )
        finally:
            with self._bake_lock:
                self._active_bake_running.discard(safe_base.lower())
            if not already_reserved:
                self.release_bake_filename(safe_base, proj.id, token=active_tok)
