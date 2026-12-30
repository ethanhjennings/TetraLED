"""Effect Studio & AI Feature Plugin for TetraManager."""

from __future__ import annotations

import logging
import os
import threading
import time
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Tuple

import numpy as np
from fastapi import APIRouter

from ...dither import MIN_LIT_PWM, dither_float_to_u8, quantize_rgb_float_to_u8
from ...models import AppConfig, CustomEffectDef
from ...plugin_host import (
    CustomEffectRuntimeMixin,
    FeaturePlugin,
    PluginMetadata,
    WsRpcPluginMixin,
)
from ...room_layout import RoomLayout, build_slice_extra_ctx, pack_rgb_to_fseq_frame
from ...shader_engine import ShaderStateBox, blend_layers
from ...time_sync import master_clock_us
from .ai_jobs import AiJobQueue, dispatch_antigravity_relay
from .ai_shader_gen import (
    _dry_run_validate_shader,
    _normalize_sliders,
    build_shader_llm_context,
    generate_ai_shader,
)
from .ollama_manager import OllamaManager
from .routes import create_effect_studio_router
from .store import CustomEffectStore, render_custom_effect

if TYPE_CHECKING:
    from ...engine import ShowEngine

logger = logging.getLogger(__name__)

_PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))


class EffectStudioPlugin(FeaturePlugin, CustomEffectRuntimeMixin, WsRpcPluginMixin):
    """Full-runtime Effect Studio, Custom Effects & AI Models feature plugin."""

    meta = PluginMetadata(
        id="effect_studio",
        name="Effect Studio & AI",
        description=(
            "Multi-layer Python/NumPy Shader Studio, reusable Custom Effects across Home/Hue/Kasa/Sequencer, "
            "Local Pi Ollama, Antigravity Chat/Relay & Sandboxed Guest AI."
        ),
        version="1.0.0",
        category="feature",
        capabilities=("Custom Effects", "Python Shaders", "Local Ollama", "Antigravity AI"),
        supports_realtime_show=False,
        ui_script_path=os.path.join(_PLUGIN_DIR, "ui.js"),
        ui_assets_dir=_PLUGIN_DIR,
        ui_assets=("effect_studio_ui.js",),
        has_settings_pane=True,
        ws_scopes=("custom_effects",),
    )

    ws_actions = ("studio.preview",)

    def __init__(self, engine: "ShowEngine") -> None:
        super().__init__(engine)
        self._custom_effects_path = os.path.join(engine.base_dir, "data", "custom_effects.json")
        self._store_lock = threading.RLock()
        self._store: Optional[CustomEffectStore] = None
        self._ai_jobs: Optional[AiJobQueue] = None
        self.ollama: OllamaManager = OllamaManager()

        # Live Effect Studio room preview state
        self._preview_lock = threading.Lock()
        self._preview_active: bool = False
        self._preview_effect: Optional[CustomEffectDef] = None
        self._preview_target: str = "all"
        self._preview_start_mono: float = 0.0
        self._preview_last_ws_mono: float = 0.0
        self._preview_cb: Optional[Callable[[bytes], None]] = None
        self._preview_states: Dict[str, ShaderStateBox] = {}

    @property
    def store(self) -> CustomEffectStore:
        with self._store_lock:
            if self._store is None:
                self._store = CustomEffectStore(self.engine.base_dir)
            return self._store

    @property
    def ai_jobs(self) -> AiJobQueue:
        with self._store_lock:
            if self._ai_jobs is None:
                self._ai_jobs = AiJobQueue(self.engine.base_dir)
            return self._ai_jobs

    def should_auto_enable(self, cfg: AppConfig) -> bool:
        """Auto-enable on existing installs that already have custom effects on disk or in config."""
        if os.path.isfile(self._custom_effects_path):
            return True
        if cfg.idle_mode == "custom_effect":
            return True
        for c in cfg.controllers:
            for s in c.strips:
                if s.effect and s.effect.mode == "custom_effect":
                    return True
                for z in s.zones:
                    if z.effect and z.effect.mode == "custom_effect":
                        return True
        for vs in cfg.virtual_strips or []:
            if vs.effect and vs.effect.mode == "custom_effect":
                return True
        for g in cfg.groups:
            if g.effect and g.effect.mode == "custom_effect":
                return True
        for sc in cfg.scenes:
            if sc.idle_mode == "custom_effect":
                return True
        return False

    def start(self) -> None:
        _ = self.store
        _ = self.ai_jobs

    def stop(self) -> None:
        self.stop_live_preview()
        self._preview_states.clear()

    def get_status(self) -> Dict[str, Any]:
        with self._store_lock:
            cnt = len(self._store.list_effects(include_private=True)) if self._store is not None else 0
        with self._preview_lock:
            prev_active = self._preview_active
        return {
            "enabled": True,
            "effects_count": cnt,
            "live_preview_active": prev_active,
        }

    # ------------------------------------------------------------------
    # CustomEffectRuntimeMixin
    # ------------------------------------------------------------------
    def get_effect_readonly(self, effect_id: str) -> Optional[CustomEffectDef]:
        return self.store.get_effect_readonly(effect_id)

    def get_effect(self, effect_id: str) -> Optional[CustomEffectDef]:
        return self.store.get_effect(effect_id)

    def list_effects(self, include_private: bool = True) -> List[CustomEffectDef]:
        return self.store.list_effects(include_private=include_private)

    def get_revision(self) -> int:
        return self.store._rev

    def render_effect(self, **kwargs: Any) -> Tuple[np.ndarray, np.ndarray]:
        return render_custom_effect(**kwargs)

    def set_preview_callback(self, cb: Optional[Callable[[bytes], None]]) -> None:
        with self._preview_lock:
            self._preview_cb = cb

    def set_studio_preview(
        self,
        active: bool,
        effect_def: Optional[CustomEffectDef] = None,
        target_id: str = "all",
    ) -> Dict[str, Any]:
        with self._preview_lock:
            self._preview_active = bool(active and effect_def is not None)
            self._preview_effect = effect_def.model_copy(deep=True) if effect_def is not None else None
            self._preview_target = str(target_id or "all")
            if self._preview_active and self._preview_start_mono <= 0.0:
                self._preview_start_mono = time.monotonic()
            elif not self._preview_active:
                self._preview_start_mono = 0.0
        self.engine._idle_wake.set()
        return {"active": self._preview_active, "target_id": self._preview_target}

    def stop_live_preview(self) -> None:
        with self._preview_lock:
            was = self._preview_active
            self._preview_active = False
            self._preview_effect = None
            self._preview_start_mono = 0.0
        if was:
            self.engine._idle_wake.set()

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
        """Render a live Effect Studio draft onto `target_id` for real-time room & 3D preview."""
        layout = self.engine.room_layout.get_room_layout(cfg)
        n = layout.total_leds
        if n <= 0:
            return np.zeros((0, 3), dtype=np.uint8), bytes(layout.fseq_channel_count), layout
        sl = layout.targets.get(target_id or "all") or layout.targets.get("all")
        canvas = np.zeros((n, 3), dtype=np.float32)
        if sl is not None and sl.indices.size > 0:
            pts = layout.xyz[sl.indices]
            extra_ctx = build_slice_extra_ctx(layout, sl.indices, fps, self._preview_states)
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
                state_store=self._preview_states,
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

    def run_live_preview_step(self) -> bool:
        with self._preview_lock:
            if not self._preview_active or self._preview_effect is None:
                return False
            eff_def = self._preview_effect
            target_id = self._preview_target
            now_m = time.monotonic()
            t0 = self._preview_start_mono or now_m
            self._preview_start_mono = t0
            cb = self._preview_cb
            last_ws = self._preview_last_ws_mono

        cfg = self.engine.get_config()
        t_sec = max(0.0, now_m - t0)
        audio = self.engine._get_live_home_audio(t_sec, cfg.home_bpm)
        self.engine._idle_shimmer_frame = (self.engine._idle_shimmer_frame + 1) & 0xFFFF
        rgb_u8, fseq_bytes, _ = self.render_studio_preview(
            effect_def=eff_def,
            target_id=target_id,
            t_ms=t_sec * 1000.0,
            fps=60,
            cfg=cfg,
            audio=audio,
            dither_frame_idx=self.engine._idle_shimmer_frame if cfg.enable_dithering else None,
        )
        target_us = master_clock_us() + 45_000
        self.engine._send_fseq_frame(fseq_bytes, target_us)
        if cb is not None and (now_m - last_ws) >= 0.032:
            with self._preview_lock:
                self._preview_last_ws_mono = now_m
            try:
                cb(rgb_u8.tobytes())
            except Exception:
                pass
        self.engine._idle_wake.wait(timeout=1.0 / 60.0)
        self.engine._idle_wake.clear()
        return True

    # ------------------------------------------------------------------
    # Optional AI Helpers exposed for peer plugins (e.g. Sequencer AI Clips)
    # ------------------------------------------------------------------
    def build_clip_ai_context(self, **kwargs: Any) -> Dict[str, Any]:
        return build_shader_llm_context(**kwargs)

    async def generate_shader_async(
        self,
        prompt: str,
        context: Dict[str, Any],
        ai_cfg: Dict[str, Any],
        mode: str = "single_shader",
        **kwargs: Any,
    ) -> Dict[str, Any]:
        return await generate_ai_shader(prompt, context, ai_cfg, mode=mode, **kwargs)

    def validate_shader_code(self, code: str, raw_sliders: List[Dict[str, Any]]) -> List[Any]:
        sliders = _normalize_sliders(raw_sliders)
        _dry_run_validate_shader(code, sliders)
        return sliders

    async def enqueue_antigravity_job(
        self,
        kind: str,
        mode: str,
        prompt: str,
        context: Dict[str, Any],
        target_ref: Dict[str, Any],
        model_tier: str,
        dispatch_mode: str,
        preserve_tweaks: bool,
        ai_cfg: Dict[str, Any],
        pi_base_url: str,
        ws_hub: Any,
    ) -> Dict[str, Any]:
        job = self.ai_jobs.create_job(
            kind=kind,
            mode=mode,
            prompt=prompt,
            context=context,
            target_ref=target_ref,
            model_tier=model_tier,
            dispatch_mode=dispatch_mode,
            preserve_tweaks=preserve_tweaks,
        )
        dispatched = False
        relay_msg = "Job queued — paste trigger into Antigravity Chat"
        conv_id = ""
        if dispatch_mode == "antigravity_relay":
            dispatched, relay_msg, conv_id = await dispatch_antigravity_relay(
                relay_url=str(ai_cfg.get("antigravity_relay_url") or ""),
                relay_secret=str(ai_cfg.get("antigravity_relay_secret") or ""),
                job=job,
                pi_base_url=pi_base_url,
            )
            if dispatched:
                job = self.ai_jobs.mark_dispatched(job["id"], relay_msg, conv_id)
        await ws_hub.broadcast_event(
            "ai_job_created",
            {"job_id": job["id"], "kind": kind, "mode": mode},
            admin_only=True,
        )
        return {
            "ok": True,
            "queued": True,
            "dispatched": dispatched,
            "relay_status": relay_msg,
            "conversation_id": conv_id,
            "job_id": job["id"],
            "trigger_text": job["trigger_text"],
        }

    # ------------------------------------------------------------------
    # WsRpcPluginMixin
    # ------------------------------------------------------------------
    async def handle_ws_action(
        self,
        msg_type: str,
        payload: Dict[str, Any],
        is_guest: bool,
        ws_hub: Any,
        sender: Any,
    ) -> Dict[str, Any]:
        if msg_type == "studio.preview":
            if is_guest:
                raise PermissionError("Effect Studio preview requires Admin login")
            active_flag = bool(payload.get("active", False))
            tgt_id = str(payload.get("target_id") or "all")
            eff_raw = payload.get("effect")
            eff_obj = (
                CustomEffectDef.model_validate(eff_raw)
                if (active_flag and isinstance(eff_raw, dict))
                else None
            )
            st = self.set_studio_preview(active=active_flag, effect_def=eff_obj, target_id=tgt_id)
            return {"ok": True, **st}
        raise KeyError(f"Unhandled WebSocket action '{msg_type}'")

    # ------------------------------------------------------------------
    # Router & Guest RBAC
    # ------------------------------------------------------------------
    def build_router(self, ws_hub: Any) -> Optional[APIRouter]:
        return create_effect_studio_router(self, ws_hub)

    def guest_get_paths(self) -> Tuple[str, ...]:
        return ("/api/effects/custom", "/api/guest/ai/status")

    def guest_post_paths(self) -> Tuple[str, ...]:
        return ("/api/guest/ai/generate",)
