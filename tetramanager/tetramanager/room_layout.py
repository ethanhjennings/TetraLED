"""Unified 3D Room Layout Resolver, Spatial Map Store & FSEQ v2 Writer.

Shared core subsystem used independently by:
- Ambient Home / Effect Studio 3D shaders (`engine/ambient_renderer.py`, `plugins/effect_studio/`)
- Browser Sequencer, 3D Spatial Mapper & FSEQ Baker (`plugins/sequencer/`)
"""

from __future__ import annotations

import json
import logging
import math
import os
import shutil
import struct
import threading
import time
import uuid
import zlib
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

import numpy as np

from .models import AppConfig, SpatialMapConfig
from .plugin_host import ShowLayoutLight, extract_show_layout_lights_from_config

logger = logging.getLogger(__name__)


@dataclass
class TargetLedSlice:
    """Resolved LED indices and local 1D u-coordinates for a track/room target."""

    target_id: str
    name: str
    kind: str  # "all" | "group" | "strip" | "zone" | "hue"
    indices: np.ndarray  # int32 array into unified RoomLayout (0..total_leds-1)
    u_1d: np.ndarray     # float32 normalized 0..1 along target


@dataclass
class RoomLayout:
    """Flattened high-FPS vector layout of every physical LED + show-eligible bulb in the room."""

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
    has_cal = bool(
        spatial_map
        and spatial_map.source in ("video_2d", "video_3d", "manual")
        and spatial_map.mapped_leds > 0
    )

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

            cal_list = smap_pts.get(s_key)
            if cal_list and len(cal_list) == cnt:
                pts = np.array([[p.x, p.y, p.z] for p in cal_list], dtype=np.float32)
            else:
                xs = np.linspace(-0.88, 0.88, cnt, dtype=np.float32)
                ys = np.full(cnt, row_y - si * 0.08, dtype=np.float32)
                zs = np.full(cnt, -0.35 + (c_i % 3) * 0.35, dtype=np.float32)
                pts = np.stack([xs, ys, zs], axis=-1)
            xyz_chunks.append(pts)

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

            s_label = s.name or (
                ctrl.name
                if len([x for x in ctrl.strips if x.enabled and x.count > 0]) == 1
                else f"{ctrl.name} · GPIO {s.pin}"
            )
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

            u_full = (
                np.linspace(0.0, 1.0, cnt, dtype=np.float32)
                if cnt > 1
                else np.array([0.5], dtype=np.float32)
            )
            if s.reversed:
                u_full = 1.0 - u_full
            targets[s_key] = TargetLedSlice(
                target_id=s_key, name=s_label, kind="strip", indices=led_ids, u_1d=u_full
            )

            for zi, z in enumerate(s.zones):
                zs_i = max(0, min(cnt, int(z.start_led)))
                ze_i = max(zs_i, min(cnt, int(z.stop_led)))
                z_cnt = ze_i - zs_i
                if z_cnt <= 0:
                    continue
                z_key = f"zone:{ctrl.id}:{si}:{zi}"
                z_ids = np.arange(start_led + zs_i, start_led + ze_i, dtype=np.int32)
                z_u = (
                    np.linspace(0.0, 1.0, z_cnt, dtype=np.float32)
                    if z_cnt > 1
                    else np.array([0.5], dtype=np.float32)
                )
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

    all_ids = np.arange(total_leds, dtype=np.int32)
    all_u = (
        np.linspace(0.0, 1.0, total_leds, dtype=np.float32)
        if total_leds > 1
        else np.zeros(total_leds, dtype=np.float32)
    )
    targets["all"] = TargetLedSlice(target_id="all", name="All Lights", kind="all", indices=all_ids, u_1d=all_u)

    for g in cfg.groups:
        g_idx_parts: List[np.ndarray] = []
        for m in g.members:
            sl = targets.get(m)
            if sl is not None and sl.indices.size > 0:
                g_idx_parts.append(sl.indices)
        if g_idx_parts:
            g_ids = np.unique(np.concatenate(g_idx_parts)).astype(np.int32)
            g_u = (
                np.linspace(0.0, 1.0, g_ids.size, dtype=np.float32)
                if g_ids.size > 1
                else np.array([0.5], dtype=np.float32)
            )
            targets[f"group:{g.id}"] = TargetLedSlice(
                target_id=f"group:{g.id}", name=g.name, kind="group", indices=g_ids, u_1d=g_u
            )

    fseq_ch = ((max(3, max_fseq_ch) + 3) // 4) * 4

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
    min_bf_for_cap = (est_frames + 253) // 254
    block_frames = max(1, min(128, max(10, int(fps)) * 2), min_bf_for_cap)

    block_meta: List[Tuple[int, int]] = []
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

        data_offset = 32 + num_blocks * 8
        header = struct.pack(
            "<4sHBBHIIBBBBBBQ",
            b"PSEQ",
            data_offset,
            0,                  # minor
            2,                  # major v2
            32,                 # variable header offset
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


class SpatialMapStore:
    """Core owner of `config/spatial_map.json` and cached `RoomLayout` geometry."""

    def __init__(
        self,
        base_dir: str,
        get_show_lights: Optional[Callable[[], List[ShowLayoutLight]]] = None,
    ) -> None:
        self.base_dir = base_dir
        self._get_show_lights = get_show_lights
        self.spatial_path = os.path.join(base_dir, "config", "spatial_map.json")
        os.makedirs(os.path.dirname(self.spatial_path), exist_ok=True)
        self._lock = threading.RLock()
        self._spatial_map: SpatialMapConfig = self._load_spatial_map()
        self._cached_layout_sig: str = ""
        self._cached_layout: Optional[RoomLayout] = None

    def _load_spatial_map(self) -> SpatialMapConfig:
        if os.path.isfile(self.spatial_path):
            try:
                with open(self.spatial_path, "r", encoding="utf-8") as f:
                    return SpatialMapConfig.model_validate(json.load(f))
            except Exception as exc:
                logger.warning("Failed loading spatial_map.json: %s", exc)
        return SpatialMapConfig()

    @property
    def spatial_map(self) -> SpatialMapConfig:
        return self._spatial_map

    def has_calibrated_map(self) -> bool:
        smap = self._spatial_map
        return bool(
            os.path.isfile(self.spatial_path)
            and smap.source in ("video_2d", "video_3d", "manual")
            and smap.mapped_leds > 0
        )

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

    def remap_spatial_map(self, remap_ref: Callable[[str], Optional[str]]) -> int:
        """Remap saved 3D spatial-map keys when controllers/strips/zones change. Returns count changed."""
        smap = self.get_spatial_map()
        if not smap.points:
            return 0
        new_pts = {}
        changed = 0
        for k, v in smap.points.items():
            nk = remap_ref(k)
            if nk != k:
                changed += 1
            if nk is not None:
                new_pts[nk] = v
        if changed:
            smap.points = new_pts
            self.save_spatial_map(smap)
        return changed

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

    def serialize_room_layout(self, cfg: AppConfig) -> Dict[str, Any]:
        """Serialize RoomLayout + models metadata for browser 3D viewport & AI prompts."""
        layout = self.get_room_layout(cfg)
        return {
            "total_leds": layout.total_leds,
            "fseq_channel_count": layout.fseq_channel_count,
            "has_calibrated_3d": layout.has_calibrated_3d,
            "xyz": [round(float(v), 4) for v in layout.xyz.reshape(-1)] if layout.total_leds > 0 else [],
            "led_meta": layout.led_meta,
            "models": self.describe_room_models(cfg),
        }


def build_slice_extra_ctx(
    layout: RoomLayout,
    indices: np.ndarray,
    fps: float,
    state_store: Dict[str, Any],
    dt_sec: Optional[float] = None,
    frame_index: Optional[int] = None,
) -> Dict[str, Any]:
    """Build standard per-slice shader `extra_ctx` dict from `RoomLayout`."""
    ctx: Dict[str, Any] = {
        "dt": float(dt_sec) if dt_sec is not None else (1.0 / max(10.0, float(fps))),
        "is_hue": (
            layout.is_hue[indices]
            if layout.is_hue.size == layout.total_leds
            else np.zeros(indices.size, dtype=np.float32)
        ),
        "led_model_idx": (
            layout.led_model_idx[indices]
            if layout.led_model_idx.size == layout.total_leds
            else np.zeros(indices.size, dtype=np.float32)
        ),
        "models": layout.models_info,
        "state_store": state_store,
    }
    if frame_index is not None:
        ctx["frame_idx_override"] = int(frame_index)
    return ctx
