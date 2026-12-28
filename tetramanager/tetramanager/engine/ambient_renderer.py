"""Ambient idle rendering, custom shaders, live audio bridge, Studio preview, and calibration."""

from __future__ import annotations

import logging
import math
import time
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Tuple

import numpy as np

from ..custom_effects import render_custom_effect
from ..ddp_streamer import build_brightness_gamma_lut
from ..effects import (
    kelvin_to_rgb_linear,
    render_chase_strobe_controller,
    render_color_fx_controller,
    render_color_fx_samples,
    render_fast_chase_controller,
    render_rainbow_controller,
    render_solid_controller,
    render_strip_preview_controller,
    render_sync_strobe_controller,
    resolve_warm_white_kelvin,
)
from ..models import (
    COLOR_FX_MODES,
    AppConfig,
    ControllerConfig,
    CustomEffectDef,
    EffectOverride,
    EffectStackLayer,
    LightGroup,
    StripConfig,
    VirtualStrip,
)
from ..patterns import STATEFUL_BLINK
from ..time_sync import master_clock_us
from .channel_mapper import (
    apply_strip_postprocess,
    apply_white_balance_to_strip_bytes,
    get_float_scale_lut,
    get_strip_bri_lut,
    pack_rgb_float_dithered,
    pack_rgb_u8_for_strip,
    resolve_strip_scale_factors,
)
from .frame_scheduler import estimate_controller_wire_time_us
from .transition_engine import auto_group_specificity, compute_group_depths, group_specificity_key

if TYPE_CHECKING:
    from .core import ShowEngine

logger = logging.getLogger(__name__)
MAX_VIRTUAL_CANVAS_LEDS = 16384


class AmbientRendererMixin:
    """Mixin for `ShowEngine` driving ambient idle effects, Studio preview, and 3D calibration."""

    @staticmethod
    def _ctrl_supports_imm_flush(ctrl: ControllerConfig, telem_map: Dict[str, Any]) -> bool:
        """Return True if controller telemetry reports firmware >= 1.6.1 (immediate DDP flushes jitter buffer)."""
        t = telem_map.get(ctrl.id)
        fw = str(getattr(t, "fw", "") or "").strip() if t is not None else ""
        if not fw:
            return False
        try:
            parts = tuple(int(p) for p in fw.split(".")[:3])
            return parts >= (1, 6, 1)
        except Exception:
            return False

    @staticmethod
    def _global_effect_from_cfg(cfg: AppConfig) -> EffectOverride:
        return EffectOverride(
            mode=cfg.idle_mode,
            solid_color=cfg.solid_color,
            solid_blink=cfg.solid_blink,
            test_speed=cfg.test_speed,
            test_fps=cfg.warm_white.fps,
            warm_white=cfg.warm_white,
            shimmer=cfg.shimmer,
            color_fx=cfg.color_fx,
            custom_effect_id=cfg.custom_effect_id,
            custom_effect_params=dict(cfg.custom_effect_params or {}),
            layers=list(cfg.effect_layers or []),
        )

    @staticmethod
    def _build_group_effect_map(groups: List[LightGroup]) -> Dict[str, EffectOverride]:
        gmap: Dict[str, EffectOverride] = {}
        depths = compute_group_depths(groups)
        for g in sorted(groups, key=lambda grp: group_specificity_key(grp, depths)):
            if g.effect is not None and g.effect.mode and g.effect.mode != "global":
                for m in g.members:
                    gmap[m] = g.effect
        return gmap

    @staticmethod
    def _resolve_effect(
        own: Optional[EffectOverride],
        target_id: str,
        group_map: Dict[str, EffectOverride],
        global_eff: EffectOverride,
    ) -> EffectOverride:
        if own is not None and own.mode and own.mode != "global":
            return own
        g_eff = group_map.get(target_id)
        if g_eff is not None and g_eff.mode and g_eff.mode != "global":
            return g_eff
        return global_eff

    def _effect_required_fps(self: ShowEngine, eff: EffectOverride, base_fps: int) -> int:
        if eff.has_stack():
            best = 0
            for ly in eff.layers:
                if not ly.enabled:
                    continue
                req = self._effect_required_fps(ly.as_effect_override(), base_fps)
                if req > best:
                    best = req
            return best if best > 0 else max(10, min(200, base_fps))
        if eff.mode == "shimmer":
            return max(140, min(200, base_fps))
        if eff.mode == "custom_effect":
            eff_def = self.sequencer.custom_effects.get_effect_readonly(eff.custom_effect_id)
            if eff_def is not None and eff_def.target_fps > 0:
                return max(10, min(256, int(eff_def.target_fps)))
            return max(60, min(120, base_fps))
        if eff.mode in ("fast_chase", "chase_strobe", "sync_strobe"):
            target = eff.test_fps if eff.test_fps >= 10 else base_fps
            return max(10, min(200, int(target)))
        return max(10, min(200, base_fps))

    def _compute_idle_fps(
        self: ShowEngine,
        cfg: AppConfig,
        group_map: Optional[Dict[str, EffectOverride]] = None,
        global_eff: Optional[EffectOverride] = None,
    ) -> int:
        base_fps = max(10, min(200, int(cfg.warm_white.fps)))
        gmap = group_map if group_map is not None else self._build_group_effect_map(cfg.groups)
        geff = global_eff if global_eff is not None else self._global_effect_from_cfg(cfg)

        best_fps = 0
        for ctrl in cfg.controllers:
            if not ctrl.ip or not ctrl.enabled:
                continue
            for si, s in enumerate(ctrl.strips):
                if not s.enabled or s.count <= 0 or not s.power:
                    continue
                if s.zones:
                    for zi, z in enumerate(s.zones):
                        if not z.power:
                            continue
                        eff = self._resolve_effect(z.effect, f"zone:{ctrl.id}:{si}:{zi}", gmap, geff)
                        req = self._effect_required_fps(eff, base_fps)
                        if req > best_fps:
                            best_fps = req
                else:
                    eff = self._resolve_effect(s.effect, f"strip:{ctrl.id}:{si}", gmap, geff)
                    req = self._effect_required_fps(eff, base_fps)
                    if req > best_fps:
                        best_fps = req
        for vs in (cfg.virtual_strips or []):
            if not vs.power or vs.disabled or not vs.segments:
                continue
            eff = self._resolve_effect(vs.effect, f"virtual:{vs.id}", gmap, geff)
            req = self._effect_required_fps(eff, base_fps)
            if req > best_fps:
                best_fps = req
        if best_fps == 0:
            best_fps = self._effect_required_fps(geff, base_fps)
        return best_fps

    def _count_custom_effects(self: ShowEngine, cfg: AppConfig, exclude_private: bool = False) -> int:
        n = 0
        for ctrl in cfg.controllers:
            if exclude_private and ctrl.private:
                continue
            for s in ctrl.strips:
                if not s.enabled or s.count <= 0:
                    continue
                if exclude_private and s.private:
                    continue
                if s.zones:
                    for z in s.zones:
                        if exclude_private and z.private:
                            continue
                        if z.effect is not None and z.effect.mode and z.effect.mode != "global":
                            n += 1
                else:
                    if s.effect is not None and s.effect.mode and s.effect.mode != "global":
                        n += 1
        for plugin in self.plugins.active_plugins:
            n += plugin.count_custom_effects(exclude_private=exclude_private)
        priv_gids = self.get_private_group_ids(cfg) if exclude_private else set()
        for g in cfg.groups:
            if exclude_private and (g.private or g.id in priv_gids):
                continue
            if g.effect is not None and g.effect.mode and g.effect.mode != "global":
                n += 1
        return n

    # ------------------------------------------------------------------
    # Live Browser Mic / Synthetic BPM Audio Bridge + Studio Preview
    # ------------------------------------------------------------------
    def submit_live_audio_frame(self: ShowEngine, payload: Dict[str, Any]) -> None:
        """Accept 30 Hz spectral frames from browser WebAudio API for Home/Studio shaders."""
        def _f(k: str, d: float = 0.0) -> float:
            try:
                return max(0.0, min(1.0, float(payload.get(k, d))))
            except Exception:
                return d

        raw_bands = payload.get("fft_bands") or payload.get("bands")
        if isinstance(raw_bands, list) and len(raw_bands) >= 8:
            bands = [max(0.0, min(1.0, float(raw_bands[i]))) for i in range(8)]
        else:
            b, m, h = _f("bass"), _f("mid"), _f("high")
            bands = [
                b,
                b * 0.85 + m * 0.15,
                b * 0.5 + m * 0.5,
                m,
                m * 0.8 + h * 0.2,
                m * 0.5 + h * 0.5,
                h * 0.85,
                h,
            ]

        with self._mic_lock:
            self._mic_audio = {
                "bass": _f("bass"),
                "mid": _f("mid"),
                "high": _f("high"),
                "rms": _f("rms"),
                "onset": _f("onset"),
                "centroid": _f("centroid", 0.5),
                "fft_bands": bands,
            }
            self._mic_updated_mono = time.monotonic()

    def _get_live_home_audio(self: ShowEngine, t_sec: float, bpm: float = 120.0) -> Dict[str, Any]:
        """Return live browser mic audio (if active within 1.5s) or smooth synthetic BPM clock."""
        bpm_c = max(30.0, min(300.0, float(bpm or 120.0)))
        beat_f = t_sec * (bpm_c / 60.0)
        beat_phase = beat_f - math.floor(beat_f)
        bar_phase = (beat_f / 4.0) - math.floor(beat_f / 4.0)
        beat_pulse = math.exp(-beat_phase * 4.5)

        with self._mic_lock:
            mic_fresh = (time.monotonic() - self._mic_updated_mono) <= 1.5 and bool(self._mic_audio)
            mic = dict(self._mic_audio) if mic_fresh else None

        if mic is not None:
            bass = mic["bass"]
            mid = mic["mid"]
            high = mic["high"]
            rms = mic["rms"]
            onset = mic["onset"]
            return {
                "has_audio": True,
                "bpm": bpm_c,
                "beat_phase": beat_phase,
                "bar_phase": bar_phase,
                "beat_pulse": max(beat_pulse * 0.4, onset),
                "bass": bass,
                "mid": mid,
                "high": high,
                "rms": rms,
                "onset": onset,
                "centroid": mic["centroid"],
                "fft_bands": mic["fft_bands"],
                "stems": {
                    "kick": bass,
                    "bass": bass,
                    "snare": min(1.0, mid * 0.7 + onset * 0.7),
                    "hihat": high,
                    "vocals": mid,
                    "synth": min(1.0, mid * 0.6 + high * 0.5),
                },
            }

        # Synthetic musical clock so audio-reactive shaders stay alive on Home without mic hardware
        syn_bass = 0.15 + 0.55 * beat_pulse
        syn_mid = 0.20 + 0.35 * (0.5 + 0.5 * math.sin(beat_f * math.pi))
        syn_high = 0.15 + 0.30 * (0.5 + 0.5 * math.sin(beat_f * math.pi * 2.0 + 0.7))
        syn_rms = (syn_bass + syn_mid + syn_high) / 3.0
        return {
            "has_audio": False,
            "bpm": bpm_c,
            "beat_phase": beat_phase,
            "bar_phase": bar_phase,
            "beat_pulse": beat_pulse,
            "bass": syn_bass,
            "mid": syn_mid,
            "high": syn_high,
            "rms": syn_rms,
            "onset": beat_pulse * 0.6,
            "centroid": 0.45,
            "fft_bands": [
                syn_bass,
                syn_bass * 0.9,
                syn_mid,
                syn_mid,
                syn_mid * 0.9,
                syn_high,
                syn_high,
                syn_high * 0.8,
            ],
            "stems": {
                "kick": syn_bass,
                "bass": syn_bass,
                "snare": syn_mid,
                "hihat": syn_high,
                "vocals": syn_mid,
                "synth": syn_high,
            },
        }

    def set_studio_preview_callback(self: ShowEngine, cb: Optional[Callable[[bytes], None]]) -> None:
        with self._studio_preview_lock:
            self._studio_preview_cb = cb

    def set_studio_preview(
        self: ShowEngine,
        active: bool,
        effect_def: Optional[CustomEffectDef] = None,
        target_id: str = "all",
    ) -> Dict[str, Any]:
        with self._studio_preview_lock:
            self._studio_preview_active = bool(active and effect_def is not None)
            self._studio_preview_effect = effect_def.model_copy(deep=True) if effect_def is not None else None
            self._studio_preview_target = str(target_id or "all")
            if self._studio_preview_active and self._studio_preview_start_mono <= 0.0:
                self._studio_preview_start_mono = time.monotonic()
            elif not self._studio_preview_active:
                self._studio_preview_start_mono = 0.0
        self._idle_wake.set()
        return {"active": self._studio_preview_active, "target_id": self._studio_preview_target}

    def _get_cached_home_room_layout(self: ShowEngine, cfg: AppConfig):
        """O(1) cached RoomLayout for the 185 Hz custom-effect hot loop (zero per-tick string churn)."""
        smap = self.sequencer._spatial_map
        key = (
            id(cfg),
            self._cfg_rev,
            smap.updated_at,
            smap.mapped_leds,
            len(self.plugins.show_plugins),
        )
        cached = getattr(self, "_home_room_layout", None)
        if cached is not None and getattr(self, "_home_room_layout_key", ()) == key:
            return cached
        layout = self.sequencer.get_room_layout(cfg)
        self._home_room_layout = layout
        self._home_room_layout_key = key
        return layout

    def _render_custom_effect_wire_buffer(
        self: ShowEngine,
        ctrl: ControllerConfig,
        eff: EffectOverride,
        t_sec: float,
        fps: int,
        current_tick: int = 0,
        global_brightness: int = 255,
        gamma: float = 1.0,
        frame_idx: int = 0,
        eff_fps: float = 200.0,
        strip_scales: Optional[List[Tuple[Optional[float], Optional[List[float]]]]] = None,
        enable_dither: bool = True,
        min_lit: Optional[float] = None,
    ) -> bytes:
        """Render a `CustomEffectDef` onto `ctrl` using its exact 3D RoomLayout positions."""
        total_ch = ctrl.total_channels()
        if total_ch <= 0:
            return b""
        eff_def = self.sequencer.custom_effects.get_effect_readonly(eff.custom_effect_id)
        if eff_def is None:
            return bytes(total_ch)

        cfg = self.config
        ml = float(getattr(cfg, "black_floor", 0.5)) if min_lit is None else float(min_lit)
        layout = self._get_cached_home_room_layout(cfg)
        audio = self._get_live_home_audio(t_sec, cfg.home_bpm)
        allow_128hz = ctrl.estimated_wire_time_us() < 3400
        dt_val = 1.0 / max(10, fps)
        out = bytearray(total_ch)
        cursor = 0

        for si, s in enumerate(ctrl.strips):
            if not s.enabled or s.count <= 0:
                continue
            bpp = s.ddp_channels_per_led()
            start = s.start_channel if s.start_channel >= 0 else cursor
            span = s.count * bpp
            end = min(start + span, total_ch)
            uni_s, px_s = (
                strip_scales[si]
                if (strip_scales is not None and si < len(strip_scales))
                else (1.0, None)
            )
            if px_s is None and uni_s is not None and uni_s <= 0.0:
                cursor = max(cursor, start + span)
                continue
            s_key = f"strip:{ctrl.id}:{si}"
            u_1d, pts, r_sph, theta_sph, phi_sph, idx_arr, is_hue_arr, led_model_idx = (
                self.channel_mapper.get_cached_strip_geom(layout, s_key, s.count)
            )
            extra_ctx = {
                "dt": dt_val,
                "tick": current_tick,
                "allow_128hz": allow_128hz,
                "controller_name": ctrl.name,
                "strip_index": si,
                "is_hue": is_hue_arr,
                "led_model_idx": led_model_idx,
                "models": layout.models_info,
                "state_store": self._home_shader_states,
                "_r_sph": r_sph,
                "_theta_sph": theta_sph,
                "_phi_sph": phi_sph,
                "_idx_arr": idx_arr,
            }

            rgb_f, _ = render_custom_effect(
                effect_def=eff_def,
                u_1d=u_1d,
                xyz=pts,
                t_ms=t_sec * 1000.0,
                local_t=t_sec,
                progress=(t_sec % 10.0) / 10.0,
                duration_sec=10.0,
                fps=fps,
                audio=audio,
                state_store=self._home_shader_states,
                state_prefix=f"home:{s_key}",
                extra_ctx=extra_ctx,
                param_overrides=eff.custom_effect_params,
                model_name=s.name or ctrl.name,
            )
            packed = pack_rgb_float_dithered(
                rgb_f,
                s,
                frame_idx=frame_idx,
                brightness=global_brightness,
                gamma=gamma,
                enable_dither=enable_dither,
                eff_fps=eff_fps,
                pixel_scales=px_s,
                uniform_scale=1.0 if uni_s is None else uni_s,
                min_lit=ml,
            )
            if start < total_ch:
                copy_len = min(len(packed), end - start)
                out[start : start + copy_len] = packed[:copy_len]
            cursor = max(cursor, start + span)

        return bytes(out)

    def _render_custom_effect_rgb_samples(
        self: ShowEngine,
        eff: EffectOverride,
        target_ids: List[str],
        t_sec: float,
        fps: int = 50,
    ) -> np.ndarray:
        """Render `CustomEffectDef` for a list of 1-pixel targets (Hue bulbs or Kasa devices) -> (M, 3) float32 [0..255]."""
        m = len(target_ids)
        if m <= 0:
            return np.zeros((0, 3), dtype=np.float32)
        eff_def = self.sequencer.custom_effects.get_effect_readonly(eff.custom_effect_id)
        if eff_def is None:
            return np.zeros((m, 3), dtype=np.float32)
        cfg = self.config
        layout = self._get_cached_home_room_layout(cfg)
        audio = self._get_live_home_audio(t_sec, cfg.home_bpm)
        u_1d = np.linspace(0.0, 1.0, m, dtype=np.float32) if m > 1 else np.array([0.5], dtype=np.float32)
        pts = np.zeros((m, 3), dtype=np.float32)
        is_hue_arr = np.zeros(m, dtype=np.float32)
        for i, tid in enumerate(target_ids):
            if tid.startswith("hue:"):
                is_hue_arr[i] = 1.0
            sl = layout.targets.get(tid)
            if sl is not None and sl.indices.size > 0:
                pts[i] = layout.xyz[sl.indices[0]]
            else:
                ang = (i / max(1, m)) * math.tau
                pts[i] = (0.7 * math.cos(ang), 0.7, 0.7 * math.sin(ang))
        rgb_f, _ = render_custom_effect(
            effect_def=eff_def,
            u_1d=u_1d,
            xyz=pts,
            t_ms=t_sec * 1000.0,
            local_t=t_sec,
            progress=(t_sec % 10.0) / 10.0,
            duration_sec=10.0,
            fps=fps,
            audio=audio,
            state_store=self._home_shader_states,
            state_prefix=f"home_pts:{eff_def.id}:{m}",
            extra_ctx={
                "dt": 1.0 / max(10, fps),
                "tick": self.scheduler.idle_tick,
                "allow_128hz": False,
                "is_hue": is_hue_arr,
                "models": layout.models_info,
                "state_store": self._home_shader_states,
            },
            param_overrides=eff.custom_effect_params,
            model_name=eff_def.name,
        )
        return np.clip(rgb_f * 255.0, 0.0, 255.0).astype(np.float32)

    @staticmethod
    def _composite_effect_layer_rgb(
        acc: np.ndarray,
        src: np.ndarray,
        opacity: float,
        blend_mode: str,
    ) -> np.ndarray:
        """Composite `src` `(N, 3)` float32 `[0, 1]` onto `acc` using `blend_mode` and `opacity`."""
        op = np.float32(max(0.0, min(1.0, float(opacity))))
        if op <= 1e-5:
            return acc
        inv = np.float32(1.0) - op
        if blend_mode == "normal":
            return acc * inv + src * op
        if blend_mode == "add":
            return np.minimum(np.float32(1.0), acc + src * op)
        if blend_mode == "subtract":
            return np.maximum(np.float32(0.0), acc - src * op)
        if blend_mode == "screen":
            return np.float32(1.0) - (np.float32(1.0) - acc) * (np.float32(1.0) - src * op)
        if blend_mode == "multiply":
            return acc * (inv + src * op)
        if blend_mode == "max":
            return np.maximum(acc, src * op)
        if blend_mode == "min":
            return np.minimum(acc, acc * inv + src * op)
        if blend_mode == "mask":
            lum = (
                np.float32(0.299) * src[:, 0]
                + np.float32(0.587) * src[:, 1]
                + np.float32(0.114) * src[:, 2]
            )[:, None]
            return acc * (inv + lum * op)
        if blend_mode == "difference":
            return np.abs(acc - src * op)
        return acc * inv + src * op

    def _get_virtual_rgb_ctrl(self: ShowEngine, key: str, count: int) -> ControllerConfig:
        cache = getattr(self, "_virtual_rgb_ctrl_cache", None)
        if cache is None:
            cache = {}
            self._virtual_rgb_ctrl_cache = cache
        ck = (key, count)
        hit = cache.get(ck)
        if hit is not None:
            return hit
        if count > MAX_VIRTUAL_CANVAS_LEDS:
            raise ValueError(
                f"Virtual strip canvas ({count} LEDs) exceeds maximum of {MAX_VIRTUAL_CANVAS_LEDS}"
            )
        if len(cache) > 64:
            cache.clear()
        if count <= 2048:
            vc = ControllerConfig(
                id=f"v_{key}"[:24],
                name="Virtual",
                ip="127.0.0.1",
                strips=[StripConfig(pin=16, count=count, strip_type="ws281x", color_order="RGB", start_channel=0)],
            )
        else:
            # Physical StripConfig caps at 2048 LEDs; bypass only the physical count validator
            # via model_copy so multi-strip virtual canvases stay renderable without relaxing
            # real controller validation.
            base_strip = StripConfig(pin=16, count=1, strip_type="ws281x", color_order="RGB", start_channel=0)
            v_strip = base_strip.model_copy(update={"count": int(count)})
            base_ctrl = ControllerConfig(
                id=f"v_{key}"[:24],
                name="Virtual",
                ip="127.0.0.1",
                strips=[base_strip],
            )
            vc = base_ctrl.model_copy(update={"strips": [v_strip]})
        cache[ck] = vc
        return vc

    def _render_single_layer_rgb(
        self: ShowEngine,
        layer: EffectStackLayer,
        count: int,
        t_sec: float,
        fps: int,
        *,
        cfg: AppConfig,
        layer_idx: int = 0,
        ctrl: Optional[ControllerConfig] = None,
        strip_idx: int = 0,
        target_ids: Optional[List[str]] = None,
        current_tick: int = 0,
        shimmer_frame: int = 0,
        node_fps: float = 200.0,
        state_key: str = "",
    ) -> np.ndarray:
        """Render one `EffectStackLayer` into normalized `(count, 3)` float32 sRGB `[0, 1]`."""
        mode = layer.mode
        if count <= 0 or mode == "off":
            return np.zeros((max(0, count), 3), dtype=np.float32)
        sk_base = state_key or (f"strip:{ctrl.id}:{strip_idx}" if ctrl is not None else "pts")
        if mode == "solid":
            sc = layer.solid_color
            c0 = (sc[0] if len(sc) > 0 else 255) / 255.0
            c1 = (sc[1] if len(sc) > 1 else 190) / 255.0
            c2 = (sc[2] if len(sc) > 2 else 100) / 255.0
            arr = np.broadcast_to(np.array([c0, c1, c2], dtype=np.float32), (count, 3)).copy()
            sb = getattr(layer, "solid_blink", None)
            if sb is not None and sb.enabled:
                lum = STATEFUL_BLINK.step(
                    f"{sk_base}:ly{layer_idx}:solid",
                    count,
                    t_sec,
                    off_chance=sb.off_chance,
                    on_chance=sb.on_chance,
                    on_speed=sb.on_speed,
                    off_speed=sb.off_speed,
                )
                arr *= lum[:, None]
            return arr
        if mode == "warm_white_shimmer":
            rl, gl, bl = kelvin_to_rgb_linear(resolve_warm_white_kelvin(layer.warm_white))
            inv_g = 1.0 / 1.85
            bri = max(0.0, min(1.0, float(layer.warm_white.brightness) / 255.0))
            col = np.array([(rl ** inv_g) * bri, (gl ** inv_g) * bri, (bl ** inv_g) * bri], dtype=np.float32)
            return np.broadcast_to(col, (count, 3)).copy()
        if mode in COLOR_FX_MODES:
            samples = render_color_fx_samples(
                count,
                mode,
                t_sec,
                layer.color_fx,
                custom_palettes=cfg.custom_palettes,
                state_key=f"{sk_base}:ly{layer_idx}",
            )
            return np.asarray(samples, dtype=np.float32)
        if mode == "rainbow":
            h = (np.arange(count, dtype=np.float32) / np.float32(max(1, count)) + np.float32((t_sec * 0.18) % 1.0)) % np.float32(1.0)
            h6 = h * np.float32(6.0)
            r = np.clip(np.abs(h6 - np.float32(3.0)) - np.float32(1.0), 0.0, 1.0)
            g = np.clip(np.float32(2.0) - np.abs(h6 - np.float32(2.0)), 0.0, 1.0)
            b = np.clip(np.float32(2.0) - np.abs(h6 - np.float32(4.0)), 0.0, 1.0)
            return np.stack((r, g, b), axis=-1).astype(np.float32, copy=False)
        if mode == "custom_effect":
            eff_def = self.sequencer.custom_effects.get_effect_readonly(layer.custom_effect_id)
            if eff_def is None:
                return np.zeros((count, 3), dtype=np.float32)
            if target_ids is not None:
                return self._render_custom_effect_rgb_samples(
                    layer.as_effect_override(), target_ids, t_sec, fps=fps
                ) * np.float32(1.0 / 255.0)
            layout = self._get_cached_home_room_layout(cfg)
            audio = self._get_live_home_audio(t_sec, cfg.home_bpm)
            s_key = f"strip:{ctrl.id}:{strip_idx}" if ctrl is not None else f"pts:{layer_idx}"
            strip_obj = ctrl.strips[strip_idx] if (ctrl is not None and strip_idx < len(ctrl.strips)) else None
            allow_128hz = bool(ctrl is not None and ctrl.estimated_wire_time_us() < 3400)
            u_1d, pts, r_sph, theta_sph, phi_sph, idx_arr, is_hue_arr, led_model_idx = (
                self.channel_mapper.get_cached_strip_geom(layout, s_key, count)
            )
            extra_ctx = {
                "dt": 1.0 / max(10, fps),
                "tick": current_tick,
                "allow_128hz": allow_128hz,
                "controller_name": ctrl.name if ctrl is not None else "Virtual",
                "strip_index": strip_idx,
                "is_hue": is_hue_arr,
                "led_model_idx": led_model_idx,
                "models": layout.models_info,
                "state_store": self._home_shader_states,
                "_r_sph": r_sph,
                "_theta_sph": theta_sph,
                "_phi_sph": phi_sph,
                "_idx_arr": idx_arr,
            }
            rgb_f, _ = render_custom_effect(
                effect_def=eff_def,
                u_1d=u_1d,
                xyz=pts,
                t_ms=t_sec * 1000.0,
                local_t=t_sec,
                progress=(t_sec % 10.0) / 10.0,
                duration_sec=10.0,
                fps=fps,
                audio=audio,
                state_store=self._home_shader_states,
                state_prefix=f"home:{s_key}:ly{layer_idx}",
                extra_ctx=extra_ctx,
                param_overrides=layer.custom_effect_params,
                model_name=(strip_obj.name if strip_obj else "") or (ctrl.name if ctrl else eff_def.name),
            )
            return np.clip(rgb_f, 0.0, 1.0).astype(np.float32, copy=False)

        vkey = f"{ctrl.id}_{strip_idx}" if ctrl is not None else "pts"
        vc = self._get_virtual_rgb_ctrl(vkey, count)
        if mode == "shimmer":
            raw = self.rich_shimmer_effect.render_controller(
                vc, t_sec, layer.shimmer, gamma=1.0, brightness=255, frame_idx=shimmer_frame, enable_dither=False
            )
        elif mode == "fast_chase":
            chase_fps = float(layer.test_fps if layer.test_fps >= 10 else cfg.warm_white.fps)
            quant_fps = chase_fps if chase_fps < node_fps - 0.5 else 0.0
            raw = render_fast_chase_controller(
                vc, t_sec, layer.test_speed, gamma=1.0, target_fps=quant_fps, brightness=255,
                frame_idx=shimmer_frame, wire_ready=True, eff_fps=0.0,
            )
        elif mode == "chase_strobe":
            chase_fps = float(layer.test_fps if layer.test_fps >= 10 else cfg.warm_white.fps)
            quant_fps = chase_fps if chase_fps < node_fps - 0.5 else 0.0
            raw = render_chase_strobe_controller(
                vc, t_sec, layer.test_speed, gamma=1.0, target_fps=quant_fps, brightness=255,
                frame_idx=shimmer_frame, wire_ready=True, eff_fps=0.0,
            )
        elif mode == "sync_strobe":
            raw = render_sync_strobe_controller(vc, t_sec, layer.test_speed)
        else:
            return np.zeros((count, 3), dtype=np.float32)
        if len(raw) < count * 3:
            return np.zeros((count, 3), dtype=np.float32)
        return np.frombuffer(raw, dtype=np.uint8, count=count * 3).reshape(count, 3).astype(np.float32) * np.float32(1.0 / 255.0)

    def _render_effect_stack_rgb(
        self: ShowEngine,
        eff: EffectOverride,
        count: int,
        t_sec: float,
        fps: int = 50,
        *,
        ctrl: Optional[ControllerConfig] = None,
        strip_idx: int = 0,
        target_ids: Optional[List[str]] = None,
        current_tick: int = 0,
        shimmer_frame: int = 0,
        node_fps: float = 200.0,
        state_key: str = "",
    ) -> np.ndarray:
        """Composite all enabled layers of `eff.layers` into `(count, 3)` float32 `[0, 1]`."""
        if count <= 0:
            return np.zeros((0, 3), dtype=np.float32)
        cfg = self.config
        acc = np.zeros((count, 3), dtype=np.float32)
        for li, ly in enumerate(eff.layers):
            if not ly.enabled:
                continue
            op = max(0.0, min(1.0, float(ly.opacity)))
            if op <= 1e-5:
                continue
            src = self._render_single_layer_rgb(
                ly,
                count,
                t_sec,
                fps,
                cfg=cfg,
                layer_idx=li,
                ctrl=ctrl,
                strip_idx=strip_idx,
                target_ids=target_ids,
                current_tick=current_tick,
                shimmer_frame=shimmer_frame,
                node_fps=node_fps,
                state_key=state_key,
            )
            acc = self._composite_effect_layer_rgb(acc, src, op, ly.blend_mode)
        return np.clip(acc, 0.0, 1.0)

    def _render_stacked_effect_wire_buffer(
        self: ShowEngine,
        ctrl: ControllerConfig,
        eff: EffectOverride,
        t_sec: float,
        fps: int,
        *,
        node_fps: float = 200.0,
        current_tick: int = 0,
        global_brightness: int = 255,
        gamma: float = 1.0,
        frame_idx: int = 0,
        eff_fps: float = 200.0,
        strip_scales: Optional[List[Tuple[Optional[float], Optional[List[float]]]]] = None,
        enable_dither: bool = False,
        min_lit: Optional[float] = None,
        state_key: str = "",
    ) -> bytes:
        total_ch = ctrl.total_channels()
        if total_ch <= 0:
            return b""
        ml = float(getattr(self.config, "black_floor", 0.5)) if min_lit is None else float(min_lit)
        out = bytearray(total_ch)
        cursor = 0
        for si, s in enumerate(ctrl.strips):
            if not s.enabled or s.count <= 0:
                continue
            bpp = s.ddp_channels_per_led()
            start = s.start_channel if s.start_channel >= 0 else cursor
            span = s.count * bpp
            end = min(start + span, total_ch)
            uni_s, px_s = (
                strip_scales[si]
                if (strip_scales is not None and si < len(strip_scales))
                else (1.0, None)
            )
            if px_s is None and uni_s is not None and uni_s <= 0.0:
                cursor = max(cursor, start + span)
                continue
            rgb_f = self._render_effect_stack_rgb(
                eff,
                s.count,
                t_sec,
                fps=fps,
                ctrl=ctrl,
                strip_idx=si,
                current_tick=current_tick,
                shimmer_frame=frame_idx,
                node_fps=node_fps,
                state_key=f"{state_key or ctrl.id}:s{si}",
            )
            packed = pack_rgb_float_dithered(
                rgb_f,
                s,
                frame_idx=frame_idx,
                brightness=global_brightness,
                gamma=gamma,
                enable_dither=enable_dither,
                eff_fps=eff_fps,
                pixel_scales=px_s,
                uniform_scale=1.0 if uni_s is None else uni_s,
                min_lit=ml,
            )
            if start < total_ch:
                copy_len = min(len(packed), end - start)
                out[start : start + copy_len] = packed[:copy_len]
            cursor = max(cursor, start + span)
        return bytes(out)

    @staticmethod
    def _resolve_virtual_strip_plan(
        cfg: AppConfig,
        vs: VirtualStrip,
    ) -> Tuple[int, List[Tuple[Any, ...]]]:
        """Resolve a `VirtualStrip` into `(total_leds, entries)` of ordered output slices."""
        ctrl_by_id = {c.id: c for c in cfg.controllers}
        entries: List[Tuple[Any, ...]] = []
        cursor = 0
        for seg in vs.segments:
            tid = seg.target_id
            if not tid or tid.startswith("virtual:"):
                continue
            parts = tid.split(":")
            prefix = parts[0]
            if prefix in ("strip", "zone"):
                want_zone = prefix == "zone"
                if len(parts) != (4 if want_zone else 3):
                    continue
                ctrl = ctrl_by_id.get(parts[1])
                if ctrl is None:
                    continue
                try:
                    si = int(parts[2])
                    zi = int(parts[3]) if want_zone else -1
                except ValueError:
                    continue
                if si < 0 or si >= len(ctrl.strips):
                    continue
                strip = ctrl.strips[si]
                if not strip.enabled or strip.count <= 0:
                    continue
                if want_zone:
                    if zi < 0 or zi >= len(strip.zones):
                        continue
                    zone = strip.zones[zi]
                    base_start = max(0, min(strip.count, int(zone.start_led)))
                    base_stop = max(base_start, min(strip.count, int(zone.stop_led)))
                    base_len = base_stop - base_start
                    if base_len <= 0:
                        continue
                    sub_s = max(0, min(base_len, int(seg.start_led))) if seg.start_led is not None else 0
                    sub_e = max(sub_s, min(base_len, int(seg.stop_led))) if seg.stop_led is not None else base_len
                    seg_len = sub_e - sub_s
                    if seg_len <= 0:
                        continue
                    p_start = base_start + sub_s
                    p_stop = base_start + sub_e
                    phys_rev = bool(seg.reversed) ^ bool(zone.reversed)
                    disabled = bool(strip.disabled or zone.disabled)
                else:
                    base_len = int(strip.count)
                    sub_s = max(0, min(base_len, int(seg.start_led))) if seg.start_led is not None else 0
                    sub_e = max(sub_s, min(base_len, int(seg.stop_led))) if seg.stop_led is not None else base_len
                    seg_len = sub_e - sub_s
                    if seg_len <= 0:
                        continue
                    if strip.zones:
                        # Compile saved whole-strip bindings into defined zone slices so zoning a
                        # strip later never bypasses disabled zones or lights unmapped pixels.
                        for zone in strip.zones:
                            zs = max(sub_s, max(0, min(base_len, int(zone.start_led))))
                            ze = min(sub_e, max(0, min(base_len, int(zone.stop_led))))
                            if ze <= zs:
                                continue
                            z_disabled = bool(strip.disabled or zone.disabled)
                            if seg.reversed:
                                v_s = cursor + (sub_e - ze)
                                v_e = cursor + (sub_e - zs)
                                z_rev = True
                            else:
                                v_s = cursor + (zs - sub_s)
                                v_e = cursor + (ze - sub_s)
                                z_rev = False
                            entries.append(("led", ctrl.id, si, zs, ze, z_rev, z_disabled, v_s, v_e))
                        cursor += seg_len + int(seg.gap_after or 0)
                        continue
                    p_start = sub_s
                    p_stop = sub_e
                    phys_rev = bool(seg.reversed)
                    disabled = bool(strip.disabled)
                entries.append(("led", ctrl.id, si, p_start, p_stop, phys_rev, disabled, cursor, cursor + seg_len))
                cursor += seg_len + int(seg.gap_after or 0)
            elif ":" in tid:
                entries.append(("plugin", tid, cursor, cursor + 1))
                cursor += 1 + int(seg.gap_after or 0)
        return cursor, entries

    def _get_cached_virtual_strip_plan(
        self: ShowEngine, cfg: AppConfig, vs: VirtualStrip
    ) -> Tuple[int, List[Tuple[Any, ...]]]:
        rev = getattr(self, "_cfg_rev", 0)
        cache = getattr(self, "_vs_plan_cache", None)
        if cache is None or getattr(self, "_vs_plan_cache_rev", -1) != rev:
            cache = {}
            self._vs_plan_cache = cache
            self._vs_plan_cache_rev = rev
        hit = cache.get(vs.id)
        if hit is not None:
            return hit
        plan = self._resolve_virtual_strip_plan(cfg, vs)
        cache[vs.id] = plan
        return plan

    def _render_effect_to_rgb(
        self: ShowEngine,
        eff: EffectOverride,
        count: int,
        t_sec: float,
        fps: int,
        *,
        current_tick: int = 0,
        shimmer_frame: int = 0,
        node_fps: float = 200.0,
        state_key: str = "",
    ) -> np.ndarray:
        """Render any single or stacked `EffectOverride` into `(count, 3)` float32 sRGB `[0, 1]`."""
        if count <= 0:
            return np.zeros((0, 3), dtype=np.float32)
        if eff.layers:
            return self._render_effect_stack_rgb(
                eff, count, t_sec, fps=fps, current_tick=current_tick,
                shimmer_frame=shimmer_frame, node_fps=node_fps, state_key=state_key,
            )
        ly = EffectStackLayer(
            mode=eff.mode,
            solid_color=eff.solid_color,
            solid_blink=eff.solid_blink,
            test_speed=eff.test_speed,
            test_fps=eff.test_fps,
            warm_white=eff.warm_white,
            shimmer=eff.shimmer,
            color_fx=eff.color_fx,
            custom_effect_id=eff.custom_effect_id,
            custom_effect_params=eff.custom_effect_params,
        )
        return self._render_single_layer_rgb(
            ly, count, t_sec, fps, cfg=self.config, layer_idx=0,
            current_tick=current_tick, shimmer_frame=shimmer_frame, node_fps=node_fps,
            state_key=state_key,
        )

    def _step_virtual_strip_fades(
        self: ShowEngine,
        cfg: AppConfig,
        dt_sec: float,
        group_map: Dict[str, EffectOverride],
        global_eff: EffectOverride,
        group_tr_map: Dict[str, Tuple[Optional[int], Optional[int]]],
        global_on_ms: int,
        global_off_ms: int,
        now_mono: float,
    ) -> Tuple[List[Tuple[VirtualStrip, float, float, EffectOverride]], bool, set[str], set[str]]:
        """Advance power & brightness fades for all virtual strips.

        Returns `(active_vs, any_fading, active_ctrl_ids, stopped_ctrl_ids)`.
        """
        vstrips = cfg.virtual_strips or []
        prev_map: Dict[str, set[str]] = getattr(self, "_vs_prev_ctrls", None) or {}
        if not vstrips and not prev_map:
            return [], False, set(), set()

        active_vs: List[Tuple[VirtualStrip, float, float, EffectOverride]] = []
        any_fading = False
        active_ctrls: set[str] = set()
        next_prev_map: Dict[str, set[str]] = {}
        seen_ids: set[str] = set()

        for vs in vstrips:
            seen_ids.add(vs.id)
            tid = f"virtual:{vs.id}"
            eff = self._resolve_effect(vs.effect, tid, group_map, global_eff)
            is_on = bool(vs.power and (not vs.disabled) and eff.mode != "off" and vs.segments)
            if eff.mode != "off":
                self._last_active_eff[tid] = eff
            on_ms, off_ms = self._resolve_transition(
                vs.transition, tid, group_tr_map, global_on_ms, global_off_ms
            )
            pwr_key = f"pwr:{tid}"
            bri_key = f"bri:{tid}"
            pwr_gain = float(
                self._fader.step_power(
                    pwr_key, is_on, dt_sec,
                    on_sec=on_ms / 1000.0, off_sec=off_ms / 1000.0, now_mono=now_mono,
                )
            )
            target_bri = float(vs.brightness)
            smooth_bri = float(self._fader.step_slider(bri_key, target_bri, dt_sec))
            if (
                self._fader.has_active_power_fade(pwr_key, is_on)
                or self._fader.has_active_slider_fade(bri_key, target_bri)
            ):
                any_fading = True
            if pwr_gain > 1e-4:
                render_eff = (
                    self._last_active_eff[tid]
                    if (eff.mode == "off" and tid in self._last_active_eff)
                    else eff
                )
                active_vs.append((vs, pwr_gain, smooth_bri, render_eff))
                _, entries = self._get_cached_virtual_strip_plan(cfg, vs)
                cset = {e[1] for e in entries if e[0] == "led" and not e[6]}
                if cset:
                    next_prev_map[vs.id] = cset
                    active_ctrls.update(cset)

        stopped_ctrls: set[str] = set()
        for vid, old_cset in prev_map.items():
            for cid in old_cset:
                if cid not in active_ctrls:
                    stopped_ctrls.add(cid)
        self._vs_prev_ctrls = next_prev_map
        return active_vs, any_fading, active_ctrls, stopped_ctrls

    def _compute_virtual_strip_overlays(
        self: ShowEngine,
        cfg: AppConfig,
        active_vs: List[Tuple[VirtualStrip, float, float, EffectOverride]],
        t_sec: float,
        fps: int,
        current_tick: int,
        shimmer_frame: int,
        node_fps: float,
    ) -> Tuple[Dict[str, List[Tuple[Any, ...]]], Dict[str, Tuple[float, float, float, float]]]:
        """Render each active virtual strip once and split into per-controller and per-plugin slices."""
        ctrl_overlays: Dict[str, List[Tuple[Any, ...]]] = {}
        plugin_overrides: Dict[str, Tuple[float, float, float, float]] = {}
        cfg_rev = getattr(self, "_cfg_rev", 0)
        err_seen: Dict[str, int] = getattr(self, "_vs_err_logged_rev", None)
        if err_seen is None:
            err_seen = {}
            self._vs_err_logged_rev = err_seen
        for vs, pwr_gain, smooth_bri, eff in active_vs:
            try:
                total_leds, entries = self._get_cached_virtual_strip_plan(cfg, vs)
                if total_leds <= 0:
                    continue
                vs_alpha = max(0.0, min(1.0, float(pwr_gain)))
                vs_scale = max(0.0, min(1.0, (pwr_gain * smooth_bri) / 255.0))
                rgb_all = self._render_effect_to_rgb(
                    eff, total_leds, t_sec, fps,
                    current_tick=current_tick, shimmer_frame=shimmer_frame, node_fps=node_fps,
                    state_key=f"vs:{vs.id}",
                )
            except Exception as exc:
                if err_seen.get(vs.id) != cfg_rev:
                    err_seen[vs.id] = cfg_rev
                    logger.warning("Skipping virtual strip '%s' due to render error: %s", vs.id, exc)
                continue
            for ent in entries:
                if ent[0] == "led":
                    _, cid, si, p_start, p_stop, phys_rev, disabled, v_s, v_e = ent
                    if disabled:
                        continue
                    ctrl_overlays.setdefault(cid, []).append(
                        (si, p_start, p_stop, phys_rev, rgb_all[v_s:v_e], vs_scale, vs_alpha)
                    )
                else:
                    _, tid, v_s, _ = ent
                    sr = max(0.0, min(1.0, float(rgb_all[v_s, 0])))
                    sg = max(0.0, min(1.0, float(rgb_all[v_s, 1])))
                    sb = max(0.0, min(1.0, float(rgb_all[v_s, 2])))
                    prev = plugin_overrides.get(tid)
                    if prev is not None and vs_alpha < 0.999:
                        inv = 1.0 - vs_alpha
                        ps = prev[3]
                        pr, pg, pb = prev[0] * ps * inv, prev[1] * ps * inv, prev[2] * ps * inv
                        nr, ng, nb = pr + sr * vs_scale, pg + sg * vs_scale, pb + sb * vs_scale
                        mx = max(nr, ng, nb, 1e-6)
                        if mx > 1.0:
                            nr, ng, nb = nr / mx, ng / mx, nb / mx
                        plugin_overrides[tid] = (nr, ng, nb, 1.0, min(1.0, prev[4] * inv + vs_alpha))
                    else:
                        plugin_overrides[tid] = (sr, sg, sb, vs_scale, vs_alpha)
        return ctrl_overlays, plugin_overrides

    @staticmethod
    def _apply_virtual_overlays_to_frame(
        ctrl: ControllerConfig,
        base_data: bytes,
        overlays: List[Tuple[Any, ...]],
        *,
        global_brightness: int,
        gamma: float,
        frame_idx: int,
        eff_fps: float,
        enable_dither: bool,
        min_lit: float,
    ) -> bytes:
        """Overlay virtual strip RGB slices onto a post-processed hardware frame for `ctrl`."""
        if not overlays:
            return base_data
        interleaved = ctrl.has_interleaved_shared_pins()
        total_len = ctrl.hardware_total_channels() if interleaved else ctrl.total_channels()
        if total_len <= 0:
            return base_data
        if base_data and len(base_data) >= total_len:
            buf = bytearray(base_data[:total_len])
        else:
            buf = bytearray(total_len)
            if base_data:
                buf[: len(base_data)] = base_data

        wire_offsets = ctrl.strip_wire_offsets() if interleaved else None
        shared = ctrl.shared_pins()
        log_offsets: List[int] = []
        if not interleaved:
            cur = 0
            for s in ctrl.strips:
                if not s.enabled or s.count <= 0:
                    log_offsets.append(-1)
                    continue
                st = s.start_channel if s.start_channel >= 0 else cur
                log_offsets.append(st)
                cur = max(cur, st + s.count * s.ddp_channels_per_led())

        for si, p_start, p_stop, phys_rev, seg_rgb, vs_scale, vs_alpha in overlays:
            if si < 0 or si >= len(ctrl.strips):
                continue
            strip = ctrl.strips[si]
            bpp = strip.ddp_channels_per_led()
            strip_base = wire_offsets[si] if wire_offsets is not None else log_offsets[si]
            if strip_base < 0:
                continue
            seg_len = p_stop - p_start
            if seg_len <= 0:
                continue
            flip = bool(phys_rev) ^ (bool(strip.reversed) and strip.pin in shared)
            slice_rgb = seg_rgb[::-1] if flip else seg_rgb
            pack_strip = strip if seg_len == strip.count else strip.model_copy(update={"count": seg_len})
            packed = pack_rgb_float_dithered(
                slice_rgb,
                pack_strip,
                frame_idx=frame_idx,
                brightness=global_brightness,
                gamma=gamma,
                enable_dither=enable_dither,
                eff_fps=eff_fps,
                uniform_scale=vs_scale,
                min_lit=min_lit,
            )
            dst_off = strip_base + p_start * bpp
            nbytes = min(len(packed), total_len - dst_off)
            if nbytes <= 0 or dst_off < 0:
                continue
            if vs_alpha >= 0.999:
                buf[dst_off : dst_off + nbytes] = packed[:nbytes]
            else:
                inv = np.float32(1.0 - vs_alpha)
                dst_arr = np.frombuffer(buf, dtype=np.uint8, count=nbytes, offset=dst_off).astype(np.float32)
                src_arr = np.frombuffer(packed, dtype=np.uint8, count=nbytes).astype(np.float32)
                blended = np.clip(np.rint(dst_arr * inv + src_arr), 0.0, 255.0).astype(np.uint8)
                buf[dst_off : dst_off + nbytes] = blended.tobytes()
        return bytes(buf)

    def _render_effect_wire_buffer(
        self: ShowEngine,
        ctrl: ControllerConfig,
        eff: EffectOverride,
        t_sec: float,
        global_brightness: int,
        gamma: float,
        wire_lut: Optional[bytes],
        shimmer_frame: int,
        current_tick: int,
        fps: int,
        ctrl_eff_fps: Optional[float] = None,
        strip_scales: Optional[List[Tuple[Optional[float], Optional[List[float]]]]] = None,
        state_key: str = "",
    ) -> bytes:
        """Render `ctrl` under a single EffectOverride and return wire-ready (dithered + brightness+gamma) bytes."""
        mode = eff.mode
        skey = state_key or f"ctrl:{ctrl.id}"
        node_fps = float(ctrl_eff_fps if ctrl_eff_fps is not None else fps)
        dither_on = bool(getattr(self.config, "enable_dithering", False))
        dither_fps = node_fps if dither_on else 0.0
        min_lit = float(getattr(self.config, "black_floor", 0.5))
        if eff.layers:
            enabled_layers = [ly for ly in eff.layers if ly.enabled and float(ly.opacity) > 1e-4]
            if not enabled_layers:
                return bytes(ctrl.total_channels())
            if len(enabled_layers) == 1:
                only = enabled_layers[0]
                if float(only.opacity) >= 0.999 and only.blend_mode in ("normal", ""):
                    return self._render_effect_wire_buffer(
                        ctrl,
                        only.as_effect_override(),
                        t_sec,
                        global_brightness,
                        gamma,
                        wire_lut,
                        shimmer_frame,
                        current_tick,
                        fps,
                        ctrl_eff_fps=ctrl_eff_fps,
                        strip_scales=strip_scales,
                        state_key=skey,
                    )
            return self._render_stacked_effect_wire_buffer(
                ctrl,
                eff,
                t_sec,
                fps,
                node_fps=node_fps,
                current_tick=current_tick,
                global_brightness=global_brightness,
                gamma=gamma,
                frame_idx=shimmer_frame,
                eff_fps=dither_fps,
                strip_scales=strip_scales,
                enable_dither=dither_on,
                min_lit=min_lit,
                state_key=skey,
            )
        if mode == "shimmer":
            return self.rich_shimmer_effect.render_controller(
                ctrl,
                t_sec,
                eff.shimmer,
                gamma=1.0,
                brightness=global_brightness,
                frame_idx=shimmer_frame,
                enable_dither=dither_on,
                strip_scales=strip_scales,
                min_lit=min_lit,
            )
        if mode == "off":
            return bytes(ctrl.total_channels())

        if mode == "custom_effect":
            # Float gamma + global/strip brightness + optional chroma-locked 2-phase temporal dither
            return self._render_custom_effect_wire_buffer(
                ctrl,
                eff,
                t_sec,
                fps,
                current_tick=current_tick,
                global_brightness=global_brightness,
                gamma=gamma,
                frame_idx=shimmer_frame,
                eff_fps=dither_fps,
                strip_scales=strip_scales,
                enable_dither=dither_on,
                min_lit=min_lit,
            )
        if mode == "warm_white_shimmer":
            return self.shimmer_effect.render_controller(
                ctrl,
                t_sec,
                eff.warm_white,
                gamma=1.0,
                brightness=global_brightness,
                frame_idx=shimmer_frame,
                eff_fps=dither_fps,
                strip_scales=strip_scales,
                min_lit=min_lit,
            )
        if mode == "fast_chase":
            chase_fps = float(eff.test_fps if eff.test_fps >= 10 else self.config.warm_white.fps)
            # Only quantize t_sec when requested chase_fps is strictly below this node's actual
            # delivery rate (preserves exact lower-FPS tests without causing 3:2 pulldown judder!)
            quant_fps = chase_fps if chase_fps < node_fps - 0.5 else 0.0
            return render_fast_chase_controller(
                ctrl,
                t_sec,
                eff.test_speed,
                gamma=gamma,
                target_fps=quant_fps,
                brightness=global_brightness,
                frame_idx=shimmer_frame,
                wire_ready=True,
                eff_fps=dither_fps,
                strip_scales=strip_scales,
                min_lit=min_lit,
            )
        if mode == "chase_strobe":
            chase_fps = float(eff.test_fps if eff.test_fps >= 10 else self.config.warm_white.fps)
            quant_fps = chase_fps if chase_fps < node_fps - 0.5 else 0.0
            return render_chase_strobe_controller(
                ctrl,
                t_sec,
                eff.test_speed,
                gamma=gamma,
                target_fps=quant_fps,
                brightness=global_brightness,
                frame_idx=shimmer_frame,
                wire_ready=True,
                eff_fps=dither_fps,
                strip_scales=strip_scales,
                min_lit=min_lit,
            )
        if mode in COLOR_FX_MODES:
            return render_color_fx_controller(
                ctrl,
                mode,
                t_sec,
                eff.color_fx,
                brightness=global_brightness,
                gamma=gamma,
                frame_idx=shimmer_frame,
                eff_fps=dither_fps,
                strip_scales=strip_scales,
                min_lit=min_lit,
                custom_palettes=self.config.custom_palettes,
                state_key=skey,
            )
        if mode == "rainbow":
            return render_rainbow_controller(
                ctrl,
                t_sec,
                brightness=global_brightness,
                gamma=gamma,
                frame_idx=shimmer_frame,
                eff_fps=dither_fps,
                strip_scales=strip_scales,
                min_lit=min_lit,
            )
        if mode == "sync_strobe":
            raw = render_sync_strobe_controller(ctrl, t_sec, eff.test_speed)
        elif mode == "solid":
            return render_solid_controller(
                ctrl,
                eff.solid_color,
                brightness=global_brightness,
                gamma=gamma,
                frame_idx=shimmer_frame,
                eff_fps=dither_fps,
                strip_scales=strip_scales,
                min_lit=min_lit,
                t_sec=t_sec,
                blink=eff.solid_blink,
                state_key=skey,
            )
        else:
            raw = bytes(ctrl.total_channels())

        if wire_lut is not None:
            return raw.translate(wire_lut)
        return raw

    def _render_controller_idle_frame(
        self: ShowEngine,
        ctrl: ControllerConfig,
        t_sec: float,
        global_brightness: int,
        gamma: float,
        wire_lut: Optional[bytes],
        shimmer_frame: int,
        current_tick: int,
        fps: int,
        group_map: Dict[str, EffectOverride],
        global_eff: EffectOverride,
        scale_map: Optional[Dict[str, float]] = None,
        render_eff_map: Optional[Dict[str, EffectOverride]] = None,
        ctrl_eff_fps: Optional[float] = None,
    ) -> bytes:
        """Render a controller supporting per-strip and per-zone mixed effects cleanly."""
        total_ch = ctrl.total_channels()
        if total_ch <= 0:
            return b""

        # Collect resolved effect per active/fading strip / zone
        unique_effs: Dict[int, EffectOverride] = {}
        eff_state_owner: Dict[int, str] = {}
        strip_effs: List[Optional[EffectOverride]] = []
        zone_effs_by_strip: Dict[int, List[EffectOverride]] = {}

        for si, s in enumerate(ctrl.strips):
            if not s.enabled or s.count <= 0:
                strip_effs.append(None)
                continue
            if s.zones:
                strip_effs.append(None)
                zlist: List[EffectOverride] = []
                for zi, z in enumerate(s.zones):
                    tid = f"zone:{ctrl.id}:{si}:{zi}"
                    eff = (
                        render_eff_map[tid]
                        if (render_eff_map is not None and tid in render_eff_map)
                        else self._resolve_effect(z.effect, tid, group_map, global_eff)
                    )
                    zlist.append(eff)
                    active = (
                        scale_map.get(tid, 0) > 0
                        if scale_map is not None
                        else (z.power and s.power and ctrl.brightness > 0)
                    )
                    if active:
                        eid_k = id(eff)
                        unique_effs[eid_k] = eff
                        eff_state_owner.setdefault(eid_k, tid)
                zone_effs_by_strip[si] = zlist
            else:
                tid = f"strip:{ctrl.id}:{si}"
                eff = (
                    render_eff_map[tid]
                    if (render_eff_map is not None and tid in render_eff_map)
                    else self._resolve_effect(s.effect, tid, group_map, global_eff)
                )
                strip_effs.append(eff)
                active = (
                    scale_map.get(tid, 0) > 0
                    if scale_map is not None
                    else (s.power and ctrl.brightness > 0)
                )
                if active:
                    eid_k = id(eff)
                    unique_effs[eid_k] = eff
                    eff_state_owner.setdefault(eid_k, tid)

        if not unique_effs:
            return bytes(total_ch)

        min_lit = float(getattr(self.config, "black_floor", 0.5))

        # Fast path: all active strips & zones on this controller share one effect!
        if len(unique_effs) == 1:
            sole_eff = next(iter(unique_effs.values()))
            float_scaled = False
            strip_scales = None
            if sole_eff.has_stack() or sole_eff.mode in (
                "shimmer",
                "fast_chase",
                "chase_strobe",
                "custom_effect",
                "warm_white_shimmer",
                "rainbow",
                "solid",
                *COLOR_FX_MODES,
            ):
                # Check for overlapping zones (rare); when non-overlapping, apply strip/zone
                # brightness in float BEFORE single-stage quantization to avoid double-quantization!
                has_overlap = False
                for s in ctrl.strips:
                    if len(s.zones) > 1 and s.count > 0:
                        seen = bytearray(s.count)
                        for z in s.zones:
                            zs = max(0, min(s.count, z.start_led))
                            ze = max(zs, min(s.count, z.stop_led))
                            for px in range(zs, ze):
                                if seen[px]:
                                    has_overlap = True
                                    break
                                seen[px] = 1
                            if has_overlap:
                                break
                    if has_overlap:
                        break
                if not has_overlap:
                    shared = ctrl.shared_pins()
                    strip_scales = [
                        resolve_strip_scale_factors(ctrl, si, scale_map, shared)
                        for si in range(len(ctrl.strips))
                    ]
                    float_scaled = True
            wire = self._render_effect_wire_buffer(
                ctrl,
                sole_eff,
                t_sec,
                global_brightness,
                gamma,
                wire_lut,
                shimmer_frame,
                current_tick,
                fps,
                ctrl_eff_fps=ctrl_eff_fps,
                strip_scales=strip_scales,
            )
            _FLOAT_WB_MODES = (
                "warm_white_shimmer",
                "solid",
                "custom_effect",
                "shimmer",
                "rainbow",
                "fast_chase",
                "chase_strobe",
                *COLOR_FX_MODES,
            )
            wb_applied_in_float = sole_eff.has_stack() or (sole_eff.mode in _FLOAT_WB_MODES)
            return apply_strip_postprocess(
                ctrl,
                ctrl.repack_frame_for_hardware(wire),
                scale_map=scale_map,
                skip_brightness=float_scaled,
                skip_white_balance=wb_applied_in_float,
                min_lit=min_lit,
            )

        # Mixed-effect path: render each distinct effect once for this controller, then composite per strip/zone
        _FLOAT_WB_MODES = (
            "warm_white_shimmer",
            "solid",
            "custom_effect",
            "shimmer",
            "rainbow",
            "fast_chase",
            "chase_strobe",
            *COLOR_FX_MODES,
        )
        rendered_by_id: Dict[int, bytes] = {
            eid: self._render_effect_wire_buffer(
                ctrl,
                eff,
                t_sec,
                global_brightness,
                gamma,
                wire_lut,
                shimmer_frame,
                current_tick,
                fps,
                ctrl_eff_fps=ctrl_eff_fps,
                state_key=f"ctrl:{ctrl.id}:{eff_state_owner.get(eid, 'mix')}",
            )
            for eid, eff in unique_effs.items()
        }

        shared = ctrl.shared_pins()
        out = bytearray(total_ch)
        cursor = 0

        for si, s in enumerate(ctrl.strips):
            if not s.enabled or s.count <= 0:
                continue
            bpp = s.ddp_channels_per_led()
            start = s.start_channel if s.start_channel >= 0 else cursor
            span = s.count * bpp
            end = min(start + span, total_ch)

            if start < total_ch:
                has_wb = not s.is_white_balance_identity()
                wb_factors = s.white_balance_factors() if has_wb else None
                if not s.zones:
                    tid = f"strip:{ctrl.id}:{si}"
                    eff_scale_f = (
                        max(0.0, min(1.0, float(scale_map.get(tid, 0.0)) / 255.0))
                        if scale_map is not None
                        else ((float(s.brightness) * float(ctrl.brightness)) / (255.0 * 255.0) if s.power else 0.0)
                    )
                    if eff_scale_f > 0.0:
                        eff = strip_effs[si]
                        src_full = rendered_by_id.get(id(eff)) if eff is not None else None
                        if src_full is not None:
                            seg = bytearray(src_full[start:end])
                            if s.reversed and s.pin in shared and len(seg) == span:
                                rev = bytearray(span)
                                for p in range(s.count):
                                    so = (s.count - 1 - p) * bpp
                                    do = p * bpp
                                    rev[do : do + bpp] = seg[so : so + bpp]
                                seg = rev
                            apply_wb = wb_factors is not None and eff is not None and (not eff.has_stack()) and eff.mode not in _FLOAT_WB_MODES
                            if apply_wb and wb_factors is not None:
                                for ch in range(bpp):
                                    ch_f = eff_scale_f * wb_factors[ch]
                                    if ch_f <= 0.0:
                                        sl = seg[ch::bpp]
                                        seg[ch::bpp] = bytes(len(sl))
                                    elif ch_f < 0.9999:
                                        seg[ch::bpp] = bytes(seg[ch::bpp]).translate(
                                            get_float_scale_lut(ch_f, min_lit=min_lit)
                                        )
                            elif eff_scale_f < 0.9999:
                                seg = bytearray(
                                    bytes(seg).translate(get_float_scale_lut(eff_scale_f, min_lit=min_lit))
                                )
                            out[start:end] = seg
                else:
                    masked = bytearray(end - start)
                    zlist = zone_effs_by_strip.get(si, [])
                    rev_shared = s.reversed and s.pin in shared and (end - start == span)
                    parent_scale_f = (float(s.brightness) * float(ctrl.brightness)) / (255.0 * 255.0)
                    for zi, zone in enumerate(s.zones):
                        if zi >= len(zlist):
                            continue
                        tid = f"zone:{ctrl.id}:{si}:{zi}"
                        if scale_map is not None:
                            z_scale_f = max(0.0, min(1.0, float(scale_map.get(tid, 0.0)) / 255.0))
                        else:
                            z_scale_f = (
                                (float(zone.brightness) / 255.0) * parent_scale_f
                                if (s.power and zone.power)
                                else 0.0
                            )
                        if z_scale_f <= 0.0:
                            continue
                        z_eff = zlist[zi]
                        src_full = rendered_by_id.get(id(z_eff))
                        if src_full is None:
                            continue
                        z_start = max(0, min(s.count, zone.start_led))
                        z_stop = max(z_start, min(s.count, zone.stop_led))
                        if z_stop <= z_start:
                            continue
                        apply_z_wb = wb_factors is not None and (not z_eff.has_stack()) and z_eff.mode not in _FLOAT_WB_MODES
                        if apply_z_wb and wb_factors is not None:
                            ch_luts = [
                                None
                                if (z_scale_f * wb_factors[ch]) >= 0.9999
                                else get_float_scale_lut(z_scale_f * wb_factors[ch], min_lit=min_lit)
                                for ch in range(bpp)
                            ]
                        else:
                            z_lut = get_float_scale_lut(z_scale_f, min_lit=min_lit) if z_scale_f < 0.9999 else None
                            ch_luts = [z_lut] * bpp
                        z_len = z_stop - z_start
                        for k in range(z_len):
                            dst_px = z_start + k
                            src_px = (z_stop - 1 - k) if zone.reversed else dst_px
                            if rev_shared:
                                src_px = s.count - 1 - src_px
                            src_off = start + src_px * bpp
                            dst_off = dst_px * bpp
                            if src_off + bpp > end or dst_off + bpp > len(masked):
                                continue
                            for ch in range(bpp):
                                val = src_full[src_off + ch]
                                lut_c = ch_luts[ch]
                                if lut_c is not None:
                                    val = lut_c[val]
                                if val > masked[dst_off + ch]:
                                    masked[dst_off + ch] = val
                    out[start:end] = masked

            cursor = start + span

        return ctrl.repack_frame_for_hardware(bytes(out))

    def _run_studio_preview_step(self: ShowEngine, eff_def: CustomEffectDef, target_id: str) -> None:
        """Stream live 60 Hz Effect Studio draft directly to room LEDs + 30 Hz 3D browser preview."""
        cfg = self.get_config()
        now_m = time.monotonic()
        with self._studio_preview_lock:
            t0 = self._studio_preview_start_mono or now_m
            self._studio_preview_start_mono = t0
            cb = self._studio_preview_cb
            last_ws = self._studio_preview_last_ws_mono
        t_sec = max(0.0, now_m - t0)
        audio = self._get_live_home_audio(t_sec, cfg.home_bpm)
        self._idle_shimmer_frame = (self._idle_shimmer_frame + 1) & 0xFFFF
        rgb_u8, fseq_bytes, _ = self.sequencer.render_studio_preview(
            effect_def=eff_def,
            target_id=target_id,
            t_ms=t_sec * 1000.0,
            fps=60,
            cfg=cfg,
            audio=audio,
            dither_frame_idx=self._idle_shimmer_frame if cfg.enable_dithering else None,
        )
        target_us = master_clock_us() + 45_000
        self._send_fseq_frame(fseq_bytes, target_us)
        if cb is not None and (now_m - last_ws) >= 0.032:
            with self._studio_preview_lock:
                self._studio_preview_last_ws_mono = now_m
            try:
                cb(rgb_u8.tobytes())
            except Exception:
                pass
        self._idle_wake.wait(timeout=1.0 / 60.0)
        self._idle_wake.clear()

    def _run_calibration_step(
        self: ShowEngine, calib_fn: Callable[[float, AppConfig], Optional[bytes]]
    ) -> None:
        cfg = self.get_config()
        t_now = time.monotonic()
        raw_frame = calib_fn(t_now, cfg)
        if raw_frame is None:
            with self._state_lock:
                if self._calib_driver is calib_fn:
                    self._calib_driver = None
            self._stop.wait(timeout=0.02)
            return
        target_us = master_clock_us() + 45_000
        self._send_fseq_frame(raw_frame, target_us)
        self._stop.wait(timeout=0.010)

    def _run_idle_step(self: ShowEngine) -> None:
        # Yield control immediately when live xLights DDP Bridge is active / holding
        if self.ddp_bridge.is_active():
            self._was_bridge_active = True
            self.scheduler.reset_idle_grid()
            self._stop.wait(timeout=0.05)
            return

        if self._was_bridge_active:
            self._was_bridge_active = False
            self._prepare_idle_fade_in()
            self._reconcile_playback_static_mode(restore=True)
        elif self._playback_static_active:
            self._reconcile_playback_static_mode(restore=True)

        active_previews = self._get_active_previews()

        with self._cfg_lock:
            cfg = self.config
            cache_rev = (self._config_store.rev, self.sequencer.custom_effects._rev)
            if self._idle_cfg_cache_rev != cache_rev or self._idle_cfg_cache is None:
                all_controllers = tuple(c for c in cfg.controllers if c.ip)
                global_eff = self._global_effect_from_cfg(cfg)
                group_map = self._build_group_effect_map(cfg.groups)
                group_tr_map = self._build_group_transition_map(cfg.groups)
                global_on_ms = int(cfg.power_on_ms)
                global_off_ms = int(cfg.power_off_ms)
                fps = self._compute_idle_fps(cfg, group_map=group_map, global_eff=global_eff)
                raw_global_brightness = cfg.global_brightness
                raw_ww_brightness = cfg.warm_white.brightness
                idle_mode_snap = cfg.idle_mode
                cfg_lookahead_ms = cfg.lookahead_ms
                gamma = cfg.gamma
                black_floor = float(cfg.black_floor)
                self._idle_cfg_cache = (
                    all_controllers,
                    global_eff,
                    group_map,
                    group_tr_map,
                    global_on_ms,
                    global_off_ms,
                    fps,
                    raw_global_brightness,
                    raw_ww_brightness,
                    idle_mode_snap,
                    cfg_lookahead_ms,
                    gamma,
                    black_floor,
                )
                self._idle_cfg_cache_rev = cache_rev
            else:
                (
                    all_controllers,
                    global_eff,
                    group_map,
                    group_tr_map,
                    global_on_ms,
                    global_off_ms,
                    fps,
                    raw_global_brightness,
                    raw_ww_brightness,
                    idle_mode_snap,
                    cfg_lookahead_ms,
                    gamma,
                    black_floor,
                ) = self._idle_cfg_cache

        now_mono = time.monotonic()
        dt_sec = (
            min(0.15, max(0.0, now_mono - self._last_idle_fade_mono))
            if self._last_idle_fade_mono > 0.0
            else (1.0 / max(1, fps))
        )
        self._last_idle_fade_mono = now_mono

        # Fast-track brightness sliders (much less delay than On/Off incandescent bulb fades)
        smooth_global_bri = int(round(self._fader.step_slider("global_bri", float(raw_global_brightness), dt_sec)))
        smooth_ww_bri = int(round(self._fader.step_slider("ww_bri", float(raw_ww_brightness), dt_sec)))
        if smooth_ww_bri != raw_ww_brightness:
            global_eff = global_eff.model_copy(
                update={"warm_white": global_eff.warm_white.model_copy(update={"brightness": smooth_ww_bri})}
            )

        any_fade_active = (
            self._fader.has_active_slider_fade("global_bri", float(raw_global_brightness))
            or self._fader.has_active_slider_fade("ww_bri", float(raw_ww_brightness))
        )

        # Advance per-light incandescent On/Off & snappy slider fades for all non-previewed controllers
        ctrl_fade_data: Dict[str, Tuple[Dict[str, float], Dict[str, EffectOverride]]] = {}
        normal_controllers: List[ControllerConfig] = []
        for ctrl in all_controllers:
            if ctrl.id in active_previews:
                continue
            s_map, e_map, should_send, c_fading = self._step_controller_fades(
                ctrl,
                dt_sec,
                group_map=group_map,
                global_eff=global_eff,
                group_tr_map=group_tr_map,
                global_on_ms=global_on_ms,
                global_off_ms=global_off_ms,
                now_mono=now_mono,
                global_brightness=smooth_global_bri,
            )
            if c_fading:
                any_fade_active = True
            if should_send:
                normal_controllers.append(ctrl)
                ctrl_fade_data[ctrl.id] = (s_map, e_map)

        active_vs, vs_fading, vs_ctrl_ids, vs_stopped_ctrl_ids = self._step_virtual_strip_fades(
            cfg,
            dt_sec,
            group_map=group_map,
            global_eff=global_eff,
            group_tr_map=group_tr_map,
            global_on_ms=global_on_ms,
            global_off_ms=global_off_ms,
            now_mono=now_mono,
        )
        if vs_fading:
            any_fade_active = True
        if vs_ctrl_ids or vs_stopped_ctrl_ids:
            normal_id_set = {c.id for c in normal_controllers}
            for ctrl in all_controllers:
                if ctrl.id in active_previews:
                    continue
                if ctrl.id in vs_stopped_ctrl_ids and not ctrl.enabled:
                    self._ctrl_blackout_tail[ctrl.id] = max(self._ctrl_blackout_tail.get(ctrl.id, 0), 3)
                    flush_map = getattr(self, "_ctrl_blackout_needs_flush", None)
                    if flush_map is None:
                        flush_map = {}
                        self._ctrl_blackout_needs_flush = flush_map
                    flush_map[ctrl.id] = True
                if (ctrl.id in vs_ctrl_ids or ctrl.id in vs_stopped_ctrl_ids) and ctrl.id not in normal_id_set:
                    normal_controllers.append(ctrl)
                    ctrl_fade_data.setdefault(ctrl.id, ({}, {}))
                    normal_id_set.add(ctrl.id)

        is_sync_test = idle_mode_snap in ("fast_chase", "chase_strobe", "sync_strobe") or fps >= 240
        has_blackout_tail = any(v > 0 for v in self._ctrl_blackout_tail.values())
        flush_once = bool(getattr(self, "_flush_idle_queue_once", False)) and (not is_sync_test) and (not active_previews)
        if flush_once:
            self._flush_idle_queue_once = False
        fade_hold_active = (
            self._interactive_until_mono > 0.0
            and (any_fade_active or has_blackout_tail)
            and now_mono < getattr(self, "_interactive_fade_max_mono", 0.0)
        )
        interactive = (
            (now_mono < self._interactive_until_mono or fade_hold_active)
            and (not is_sync_test)
            and (not active_previews)
        )
        send_immediate = interactive or flush_once
        if not interactive and not any_fade_active and not has_blackout_tail:
            self._interactive_fade_max_mono = 0.0
            self._interactive_next_mono = 0.0

        # Shared capacity-aware lookahead from FrameScheduler
        telem_map = getattr(self.controllers, "_telemetry", None) or {}
        if any_fade_active and fps < 120 and not is_sync_test:
            fps = 120

        # Live slider drags (interactive=True) respect the slowest active strip's wire time +
        # 2.5 ms Wi-Fi jitter margin so immediate packets never collide with 6.5-6.9 ms RMT walls!
        if interactive:
            max_wire_us = max(
                (estimate_controller_wire_time_us(c, telem_map.get(c.id)) for c in normal_controllers),
                default=2000,
            )
            safe_imm_hz = max(60, min(115, int(1_000_000 / (max_wire_us + 2500))))
            interactive_hz = min(max(60, fps), safe_imm_hz)
        else:
            interactive_hz = fps

        lookahead_ms = self.scheduler.compute_ambient_lookahead_ms(
            all_controllers,
            fps=fps,
            requested_lookahead_ms=cfg_lookahead_ms,
            is_sync_test=is_sync_test,
            show_plugins=self.plugins.show_plugins,
            telemetry_map=telem_map,
        )
        # Autonomous On/Off fades use a crisp ~40 ms hardware jitter buffer (absorbs 100% of
        # Wi-Fi jitter with 50 us RMT precision while staying ~100 ms faster than Hue Zigbee!).
        if (any_fade_active or has_blackout_tail) and (not interactive) and (not is_sync_test):
            wire_floor_ms = self.scheduler.compute_wire_floor_ms(all_controllers, telemetry_map=telem_map)
            lookahead_ms = max(wire_floor_ms, min(lookahead_ms, 40))

        global_brightness = smooth_global_bri
        # Smooth 2-second fade-in when idle resumes after xLights Bridge hold or show end
        if self._idle_fade_start_mono > 0.0:
            elapsed = now_mono - self._idle_fade_start_mono
            if elapsed < 2.0:
                global_brightness = int(round(global_brightness * max(0.0, elapsed / 2.0)))
            else:
                self._idle_fade_start_mono = 0.0

        frame_period_us = 1_000_000 // fps
        lookahead_us = lookahead_ms * 1000
        now_us = master_clock_us()

        target_us, target_ms, current_tick = self.scheduler.advance_idle_grid(
            now_us=now_us,
            fps=fps,
            lookahead_us=lookahead_us,
            interactive=send_immediate,
        )
        t_sec = target_us / 1_000_000.0
        self._idle_shimmer_frame = (self._idle_shimmer_frame + 1) & 0xFFFF
        f_idx = self._idle_shimmer_frame

        # Separate previewed controllers (rendered with bright boundary markers, even if node is off)
        preview_frames: List[Tuple[ControllerConfig, bytes]] = []
        for ctrl in all_controllers:
            pv = active_previews.get(ctrl.id)
            if pv is not None:
                pv_data = render_strip_preview_controller(
                    ctrl,
                    strips_override=pv["strips"],
                    highlight_strip=pv["highlight_strip"],
                    highlight_zone=pv["highlight_zone"],
                    t_sec=t_sec,
                )
                if pv_data:
                    preview_frames.append((ctrl, pv_data))

        wire_lut = (
            build_brightness_gamma_lut(global_brightness, gamma, min_lit=black_floor)
            if (global_brightness < 255 or gamma > 1.01)
            else None
        )

        if active_vs:
            vs_ctrl_overlays, vs_plugin_overrides = self._compute_virtual_strip_overlays(
                cfg,
                active_vs,
                t_sec=t_sec,
                fps=fps,
                current_tick=current_tick,
                shimmer_frame=f_idx,
                node_fps=float(interactive_hz if interactive else fps),
            )
            self._virtual_light_overrides = vs_plugin_overrides
        else:
            vs_ctrl_overlays = {}
            if getattr(self, "_virtual_light_overrides", None):
                self._virtual_light_overrides = {}

        if normal_controllers:
            frames: List[Tuple[ControllerConfig, bytes]] = []
            custom_ts_frames: List[Tuple[ControllerConfig, bytes, int]] = []
            imm_blackout_frames: List[Tuple[ControllerConfig, bytes]] = []
            flush_map = getattr(self, "_ctrl_blackout_needs_flush", None) or {}
            for ctrl in normal_controllers:
                ctrl_render = self._apply_wb_preview_to_ctrl(ctrl)
                ctrl_t_sec = t_sec
                ctrl_t_ms = target_ms
                ctrl_eff_fps = float(interactive_hz if interactive else fps)
                s_map, e_map = ctrl_fade_data.get(ctrl.id, (None, None))
                c_overlays = vs_ctrl_overlays.get(ctrl.id)
                fade_at_zero = (not ctrl.enabled) and (not c_overlays) and (
                    not s_map or all(v <= 1e-4 for v in s_map.values())
                )
                needs_blackout_imm = (
                    fade_at_zero
                    and self._ctrl_blackout_tail.get(ctrl.id, 0) > 0
                    and bool(flush_map.get(ctrl.id, False))
                )
                # Respect per-controller wire time + buffer capacity + lookahead limits across ALL
                # frame rates (including 256 Hz!) using an evenly-spaced per-controller timestamp grid.
                # Never let a slower scheduler cadence skip the controller's first zero blackout flush!
                if not send_immediate and not needs_blackout_imm:
                    sched_tgt = self.scheduler.next_controller_ambient_target(
                        ctrl_render,
                        target_fps=fps,
                        lookahead_ms=lookahead_ms,
                        global_target_us=target_us,
                        telemetry=telem_map.get(ctrl.id),
                    )
                    if sched_tgt is None:
                        continue
                    c_us, ctrl_t_ms, ctrl_eff_fps = sched_tgt
                    ctrl_t_sec = c_us / 1_000_000.0
                # Strictly monotonic per-controller emitted frame counter so 2-phase temporal
                # dithering NEVER skips phases or aliases on wire-limited controllers (136-169 Hz)!
                ctrl_dmap = getattr(self, "_ctrl_dither_frame", None)
                if ctrl_dmap is not None:
                    ctrl_fidx = ctrl_dmap.get(ctrl.id, 0)
                    ctrl_dmap[ctrl.id] = (ctrl_fidx + 1) & 0xFFFF
                else:
                    ctrl_fidx = f_idx
                data = self._render_controller_idle_frame(
                    ctrl=ctrl_render,
                    t_sec=ctrl_t_sec,
                    global_brightness=global_brightness,
                    gamma=gamma,
                    wire_lut=wire_lut,
                    shimmer_frame=ctrl_fidx,
                    current_tick=current_tick,
                    fps=fps,
                    group_map=group_map,
                    global_eff=global_eff,
                    scale_map=s_map,
                    render_eff_map=e_map,
                    ctrl_eff_fps=ctrl_eff_fps,
                )
                if c_overlays:
                    dither_on = bool(getattr(cfg, "enable_dithering", False))
                    try:
                        data = self._apply_virtual_overlays_to_frame(
                            ctrl_render,
                            data,
                            c_overlays,
                            global_brightness=global_brightness,
                            gamma=gamma,
                            frame_idx=ctrl_fidx,
                            eff_fps=ctrl_eff_fps if dither_on else 0.0,
                            enable_dither=dither_on,
                            min_lit=black_floor,
                        )
                    except Exception as exc:
                        err_seen = getattr(self, "_vs_overlay_err_rev", None)
                        if err_seen is None:
                            err_seen = {}
                            self._vs_overlay_err_rev = err_seen
                        cfg_rev = getattr(self, "_cfg_rev", 0)
                        if err_seen.get(ctrl.id) != cfg_rev:
                            err_seen[ctrl.id] = cfg_rev
                            logger.warning(
                                "Skipping virtual overlay on controller '%s' due to error: %s",
                                ctrl.id,
                                exc,
                            )
                if data:
                    if ctrl.relay_enabled and ctrl.relay_power_save and any(data):
                        self._note_ctrl_lit(ctrl.id, now_mono)
                    if needs_blackout_imm and not any(data):
                        imm_blackout_frames.append((ctrl, data))
                    elif (not send_immediate) and ctrl_t_ms != target_ms:
                        custom_ts_frames.append((ctrl, data, ctrl_t_ms))
                    else:
                        frames.append((ctrl, data))

            if frames or custom_ts_frames or imm_blackout_frames:
                counted_tick = False

                def _call_send_paced(batch, *, t_ms, pace_win, imm):
                    nonlocal counted_tick
                    want_count = not counted_tick
                    counted_tick = True
                    try:
                        return self.streamer.send_paced_frames(
                            batch,
                            target_ms=t_ms,
                            brightness=255,
                            gamma=1.0,
                            pace_window_sec=pace_win,
                            immediate=imm,
                            count_frame=want_count,
                        )
                    except TypeError:
                        # Compatibility with monkeypatched test doubles that don't accept `count_frame`
                        return self.streamer.send_paced_frames(
                            batch,
                            target_ms=t_ms,
                            brightness=255,
                            gamma=1.0,
                            pace_window_sec=pace_win,
                            immediate=imm,
                        )

                def _ack_delivered_blackouts(batch, delivered_ids, *, flushed_imm: bool):
                    for c_obj, c_data in batch:
                        if (
                            (not c_obj.enabled)
                            and self._ctrl_blackout_tail.get(c_obj.id, 0) > 0
                            and (not any(c_data))
                            and (delivered_ids is None or c_obj.id in delivered_ids)
                        ):
                            self._ack_blackout_frame_sent(c_obj.id, flushed_immediate=flushed_imm)

                if send_immediate:
                    all_imm = imm_blackout_frames + frames + [(c, d) for c, d, _ in custom_ts_frames]
                    # 1. Instant latch on ESP32s via 10-byte immediate DDP (~2-4 ms glass-to-LEDs).
                    #    TetraNode FW >= 1.6.1 automatically flushes all queued lookahead slots on
                    #    immediate DDP, so zero redundant lookahead overwrite packets are needed!
                    with self._tx_lock:
                        deliv_imm = _call_send_paced(all_imm, t_ms=target_ms, pace_win=0.0, imm=True)
                    _ack_delivered_blackouts(all_imm, deliv_imm, flushed_imm=True)
                    # 2. One-shot legacy (<1.6.1) queue overwrite ONLY — never storm v1.6.1+ nodes
                    #    or repeatedly re-inject 32 stale lookahead frames on every fade tick!
                    if self._idle_sent_targets:
                        live_future = self.scheduler.collect_live_future_targets(
                            list(self._idle_sent_targets), target_ms
                        )
                        self._idle_sent_targets.clear()
                        if live_future:
                            legacy_imm = [
                                (c, d)
                                for c, d in all_imm
                                if not self._ctrl_supports_imm_flush(c, telem_map)
                            ]
                            if legacy_imm:
                                with self._tx_lock:
                                    for ts in live_future[:8]:
                                        _call_send_paced(legacy_imm, t_ms=ts, pace_win=0.0, imm=False)
                else:
                    # 1. Flush any controllers that just reached blackout via immediate DDP so older
                    #    queued lit frames in their jitter buffer are invalidated immediately!
                    if imm_blackout_frames:
                        with self._tx_lock:
                            deliv_blk = _call_send_paced(
                                imm_blackout_frames, t_ms=target_ms, pace_win=0.0, imm=True
                            )
                        _ack_delivered_blackouts(imm_blackout_frames, deliv_blk, flushed_imm=True)
                        if self._idle_sent_targets:
                            live_future = self.scheduler.collect_live_future_targets(
                                list(self._idle_sent_targets), target_ms
                            )
                            if live_future:
                                legacy_blk = [
                                    (c, d)
                                    for c, d in imm_blackout_frames
                                    if not self._ctrl_supports_imm_flush(c, telem_map)
                                ]
                                if legacy_blk:
                                    with self._tx_lock:
                                        for ts in live_future[:8]:
                                            _call_send_paced(legacy_blk, t_ms=ts, pace_win=0.0, imm=False)
                    # 2. Scheduled timestamped frames (incrementing frames_sent at most once per tick)
                    pace_win = self.scheduler.compute_pace_window_sec(frame_period_us / 1_000_000.0)
                    with self._tx_lock:
                        if frames:
                            deliv_f = _call_send_paced(frames, t_ms=target_ms, pace_win=pace_win, imm=False)
                            _ack_delivered_blackouts(frames, deliv_f, flushed_imm=False)
                        for c_obj, c_data, c_ms in custom_ts_frames:
                            deliv_c = _call_send_paced(
                                [(c_obj, c_data)], t_ms=c_ms, pace_win=0.0, imm=False
                            )
                            _ack_delivered_blackouts([(c_obj, c_data)], deliv_c, flushed_imm=False)
                    if frames:
                        self._idle_sent_targets.append(target_ms)
                    for _, _, c_ms in custom_ts_frames:
                        self._idle_sent_targets.append(c_ms)

        if preview_frames:
            with self._tx_lock:
                self.streamer.send_paced_frames(
                    preview_frames,
                    target_ms=target_ms,
                    brightness=max(200, global_brightness),
                    gamma=1.0,
                    pace_window_sec=0.002,
                )

        # Zero-overhead dispatch to enabled light provider plugins (empty tuple when none enabled)
        for plugin in self.plugins.active_plugins:
            plugin.on_idle_tick(
                cfg=cfg,
                t_sec=t_sec,
                target_us=target_us,
                fps=fps,
                interactive=send_immediate,
                global_eff=global_eff,
                group_map=group_map,
                group_tr_map=group_tr_map,
                global_brightness=global_brightness,
                raw_global_brightness=raw_global_brightness,
                gamma=gamma,
                is_fading=(self._idle_fade_start_mono > 0.0),
                global_on_ms=global_on_ms,
                global_off_ms=global_off_ms,
            )

        if interactive:
            # Rock-steady monotonic deadline pacing at 125-135 Hz (~7.4-8.0 ms spacing),
            # waking immediately on any sync holdoff release (<1 ms accuracy) or slider drag!
            frame_gap_s = 1.0 / float(max(60, interactive_hz))
            t_after = time.monotonic()
            next_dl = getattr(self, "_interactive_next_mono", 0.0)
            if next_dl <= now_mono - 0.05 or next_dl <= 0.0:
                next_dl = now_mono + frame_gap_s
            else:
                next_dl += frame_gap_s
                if next_dl < t_after:
                    next_dl = t_after + frame_gap_s
            self._interactive_next_mono = next_dl

            next_hold = self._fader.next_hold_release_mono()
            if next_hold > 0.0 and next_hold < next_dl:
                next_dl = next_hold

            # Short 2.5 ms floor prevents slider-spam bursts while letting autonomous fades
            # glide at rock-steady 125-135 Hz with zero timing jitter.
            min_dl = now_mono + 0.0025
            if next_hold > 0.0 and next_hold < min_dl:
                min_dl = next_hold
            rem_min = min_dl - time.monotonic()
            if rem_min > 0.0005:
                self._stop.wait(timeout=rem_min)
            if not self._stop.is_set():
                rem_frame = next_dl - time.monotonic()
                if rem_frame > 0.0005:
                    self._idle_wake.wait(timeout=rem_frame)
                    self._idle_wake.clear()
        else:
            # Sleep precisely until the next fixed-grid send time, waking immediately on interactive control!
            next_send_us = self.scheduler.next_idle_target_us - lookahead_us
            self.scheduler.wait_until_us(next_send_us, self._stop, wake_event=self._idle_wake)
