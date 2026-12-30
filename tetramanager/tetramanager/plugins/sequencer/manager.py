"""Browser Sequencer Project Manager, Multi-Layer Renderer & FSEQ v2 Baker."""

from __future__ import annotations

import json
import logging
import math
import os
import re
import threading
import time
import uuid
from typing import Any, Callable, Dict, List, Optional, Tuple

import numpy as np

from ...dither import MIN_LIT_PWM, dither_float_to_u8, quantize_rgb_float_to_u8
from ...media_player import detect_media_type
from ...models import (
    AppConfig,
    SequenceProject,
    TimelineClip,
    TimelineTrack,
)
from ...plugin_host import (
    CustomEffectRuntimeMixin,
    ShowLayoutLight,
    WsRpcError,
    extract_show_layout_lights_from_config,
)
from ...room_layout import (
    RoomLayout,
    SpatialMapStore,
    build_slice_extra_ctx,
    compute_fseq_step_ms,
    pack_rgb_to_fseq_frame,
    write_fseq_v2_zlib,
)
from ...shader_engine import ShaderStateBox, blend_layers, render_clip_on_leds
from .audio_analyzer import AudioTrackSampler, analyze_media_audio
from .video_analyzer import VideoTrackSampler, analyze_media_video
from .xlights_importer import XlightsRulesStore

logger = logging.getLogger(__name__)


class ProjectRevisionConflictError(WsRpcError):
    """Raised when saving a SequenceProject with a stale optimistic revision."""

    def __init__(self, expected_revision: int, current_revision: int) -> None:
        self.expected_revision = int(expected_revision)
        self.current_revision = int(current_revision)
        super().__init__(
            "revision_conflict",
            status=409,
            extra={
                "expected_revision": self.expected_revision,
                "current_revision": self.current_revision,
            },
        )


class SequencerManager:
    """Manages SequenceProjects, cached audio/video analysis, live rendering, and FSEQ baking."""

    def __init__(
        self,
        base_dir: str,
        room_layout: SpatialMapStore,
        get_show_lights: Optional[Callable[[], List[ShowLayoutLight]]] = None,
        get_custom_effect_provider: Optional[Callable[[], Optional[CustomEffectRuntimeMixin]]] = None,
    ) -> None:
        self.base_dir = base_dir
        self.room_layout = room_layout
        self._get_show_lights = get_show_lights
        self._get_custom_effect_provider = get_custom_effect_provider
        self.projects_dir = os.path.join(base_dir, "data", "projects")
        self.analysis_dir = os.path.join(base_dir, "data", "analysis")
        self.media_dir = os.path.join(base_dir, "data", "media")
        self.fseq_dir = os.path.join(base_dir, "data", "fseq")
        os.makedirs(self.projects_dir, exist_ok=True)
        os.makedirs(self.analysis_dir, exist_ok=True)

        self._lock = threading.RLock()
        self._bake_lock = threading.Lock()
        self._active_bake_files: Dict[str, Tuple[str, str]] = {}
        self._active_bake_running: set[str] = set()
        self.xlights_rules: XlightsRulesStore = XlightsRulesStore(base_dir)
        self._active_project: Optional[SequenceProject] = None
        self._active_sampler: Optional[AudioTrackSampler] = None
        self._active_video_sampler: Optional[VideoTrackSampler] = None
        self._active_analysis: Dict[str, Any] = {}
        self._active_video_analysis: Dict[str, Any] = {}
        self._shader_states: Dict[str, ShaderStateBox] = {}
        self._last_clip_rgb: Dict[str, np.ndarray] = {}

    def get_room_layout(self, cfg: AppConfig) -> RoomLayout:
        return self.room_layout.get_room_layout(cfg)

    def describe_room_models(self, cfg: AppConfig) -> List[Dict[str, Any]]:
        return self.room_layout.describe_room_models(cfg)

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
        if not os.path.isdir(self.projects_dir):
            return out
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
            TimelineTrack(
                id="trk_all",
                target_id="all",
                target_kind="all",
                name="All Lights (Master)",
                color="#38e4ff",
                layers_count=2,
            )
        ]
        layout = self.get_room_layout(cfg)
        ci = 1
        for g in cfg.groups:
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
        with self._lock:
            latest = self.load_project(project_id)
            latest.stem_cues = stem_cues
            return self.save_project(latest)

    def rename_media_references(self, old_name: str, new_name: str) -> int:
        new_type = detect_media_type(new_name)
        updated = 0
        with self._lock:
            if os.path.isdir(self.projects_dir):
                for fn in sorted(os.listdir(self.projects_dir)):
                    if not fn.endswith(".json"):
                        continue
                    pid = fn[:-5]
                    try:
                        proj = self.load_project(pid)
                    except Exception:
                        continue
                    if proj.media_file and (
                        proj.media_file == old_name or os.path.basename(proj.media_file) == old_name
                    ):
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
        with self._lock:
            return self._active_project

    def get_active_project_id(self) -> str:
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
            self._active_analysis = {
                "has_audio": False,
                "bpm": proj.bpm,
                "waveform": [],
                "beats_ms": [],
                "onsets_ms": [],
            }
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
        out = proj.model_copy(deep=True)
        idx = next((i for i, c in enumerate(out.clips) if c.id == clip_id), -1)
        if idx < 0:
            raise KeyError(f"Clip '{clip_id}' not found")
        parent = out.clips[idx]
        if not parent.ai_children:
            raise ValueError("This clip has no nested AI child effects to unwrap")
        promoted: List[TimelineClip] = []
        for ch in parent.ai_children:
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
        layout = layout if layout is not None else self.get_room_layout(cfg)
        n = layout.total_leds
        if n <= 0:
            return np.zeros((0, 3), dtype=np.uint8), bytes(layout.fseq_channel_count), layout

        if sampler is None:
            with self._lock:
                if (
                    self._active_project is not None
                    and self._active_project.id == proj.id
                    and self._active_sampler is not None
                ):
                    sampler = self._active_sampler
                else:
                    sampler = AudioTrackSampler(None, proj.stem_cues, proj.bpm, proj.beat_offset_ms)

        if video_sampler is None:
            with self._lock:
                if (
                    self._active_project is not None
                    and self._active_project.id == proj.id
                    and self._active_video_sampler is not None
                ):
                    video_sampler = self._active_video_sampler
                else:
                    video_sampler = VideoTrackSampler(None)

        s_store = state_store if state_store is not None else self._shader_states
        lrgb_store = last_rgb_store if last_rgb_store is not None else self._last_clip_rgb
        audio = sampler.sample(t_ms)
        video = video_sampler.sample(t_ms)
        canvas = np.zeros((n, 3), dtype=np.float32)

        ce_prov = (
            self._get_custom_effect_provider()
            if self._get_custom_effect_provider is not None
            else None
        )
        ce_resolver = ce_prov.get_effect if ce_prov is not None else None
        ce_renderer = ce_prov.render_effect if ce_prov is not None else None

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
                    return (
                        0.5 * (float(c.start_ms) + float(c.end_ms)),
                        min(1.0, math.sqrt(overlap / max(1e-4, step_ms))),
                    )
            return None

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
            extra_ctx = build_slice_extra_ctx(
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
                custom_effect_resolver=ce_resolver,
                custom_effect_renderer=ce_renderer,
            )
            lrgb_store[state_key] = rgb
            eff_mult = cov * alpha_mult
            if eff_mult < 0.999:
                alpha = alpha * eff_mult
            canvas[sl.indices] = blend_layers(base_slice, rgb, alpha, c_obj.layer_settings.blend_mode)

        for _, _, _, clip, tr, eval_t, cov in active_clips:
            if clip.ai_children:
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
        frozen_layout = self.get_room_layout(cfg)
        fps = max(10, min(250, int(target_fps or proj.fps)))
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
            own_key = (
                self._sanitize_bake_filename(output_filename).lower()
                if (output_filename and output_filename.strip())
                else ""
            )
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
