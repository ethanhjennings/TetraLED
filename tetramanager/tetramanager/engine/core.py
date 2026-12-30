"""Main ShowEngine coordinator composing configuration, transitions, scheduling, and playback."""

from __future__ import annotations

import asyncio
import logging
import os
import re
import threading
import time
import uuid
from collections import deque
from typing import Any, Callable, Deque, Dict, List, Literal, Optional, Tuple

import numpy as np

from ..acme_tls import TlsCertificateRouter
from ..audio_output import AudioOutputManager
from ..controller_mgr import ControllerManager
from ..ddp_bridge import DdpBridgeReceiver
from ..ddp_streamer import DdpStreamer
from ..dither import MIN_LIT_PWM
from ..effects import ShimmerEffect, WarmWhiteShimmerEffect
from ..media_player import MpvMediaPlayer, detect_media_type
from ..models import (
    AUTO_STRIP_FAMILY_BY_TYPE,
    AUTO_STRIP_TYPE_GROUP_NAMES,
    MAX_EFFECT_PRESETS,
    MAX_GROUP_NESTING_DEPTH,
    MAX_VIRTUAL_STRIPS,
    AppConfig,
    ControllerConfig,
    CustomEffectDef,
    EffectOverride,
    EffectPreset,
    LightGroup,
    SceneGroupState,
    SceneItem,
    SceneLightState,
    ShowItem,
    SHOW_PROGRESS_STAGES,
    StripConfig,
    TransitionConfig,
    VirtualStrip,
    WhiteBalanceConfig,
    apply_visibility_update,
)
from ..plugin_host import PluginHost, ShowLayoutLight, validate_lan_ip
from ..room_layout import SpatialMapStore
from ..security import SecurityManager, VALID_SEC_MODES, normalize_mac
from ..time_sync import TimeSyncServer, master_clock_ms, master_clock_us
from .ambient_renderer import AmbientRendererMixin
from .channel_mapper import (
    ChannelMapper,
    _STRIP_LUT_CACHE,
    apply_strip_postprocess,
    extract_controller_fseq_frame,
    get_strip_bri_lut,
    pack_rgb_u8_for_strip,
)
from .configuration_store import ConfigurationStore
from .frame_scheduler import FrameScheduler, estimate_controller_buf_cap
from .show_player import ShowPlayerMixin
from .transition_engine import IncandescentFader, TransitionEngineMixin, compute_group_depths

logger = logging.getLogger(__name__)


class ShowEngine(
    TransitionEngineMixin,
    AmbientRendererMixin,
    ShowPlayerMixin,
):
    """Top-level real-time lighting orchestration engine for TetraManager."""

    _STRIP_LUT_CACHE = _STRIP_LUT_CACHE

    def __init__(self, base_dir: str, http_port: int = 8080) -> None:
        self.base_dir = base_dir
        self.config_path = os.path.join(base_dir, "config", "settings.json")
        self.fseq_dir = os.path.join(base_dir, "data", "fseq")
        self.media_dir = os.path.join(base_dir, "data", "media")

        os.makedirs(os.path.dirname(self.config_path), exist_ok=True)
        os.makedirs(self.fseq_dir, exist_ok=True)
        os.makedirs(self.media_dir, exist_ok=True)

        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

        self._config_store = ConfigurationStore(
            config_path=self.config_path,
            get_current_config=lambda: self.config,
            stop_event=self._stop,
        )
        self._cfg_lock = self._config_store.cfg_lock

        # Shared timing & channel subsystems
        self.scheduler = FrameScheduler()
        self.channel_mapper = ChannelMapper()
        self._strip_geom_cache = self.channel_mapper._strip_geom_cache

        # Hot-path cache for _run_idle_step() (invalidated automatically when _cfg_rev or custom effects advance)
        self._idle_cfg_cache_rev: Tuple[int, int] = (-1, -1)
        self._idle_cfg_cache: Optional[Tuple[Any, ...]] = None
        self._home_room_layout_key: Tuple[Any, ...] = ()
        self._home_room_layout: Any = None

        self.security = SecurityManager(base_dir=base_dir)
        self.room_layout = SpatialMapStore(
            base_dir=base_dir,
            get_show_lights=self.get_plugin_show_layout_lights,
        )
        self.plugins = PluginHost(self)
        self.plugins.discover_builtin_plugins()
        self.config: AppConfig = self._load_config()
        plug_changed = self.plugins.boot_from_config(self.config)
        auto_res = self._sync_auto_groups_unlocked(self.config)
        scene_id_changed = self._backfill_scene_identities_unlocked(self.config)
        if plug_changed or auto_res["changed"] or scene_id_changed:
            self._save_config_obj(self.config)
        self.tls_router = TlsCertificateRouter(
            base_dir=base_dir,
            get_domain_config=self.security.get_domain_config,
        )

        self.time_sync = TimeSyncServer(security=self.security)
        self.streamer = DdpStreamer(
            security=self.security,
            epoch_id=self.time_sync.epoch_id,
        )
        self.streamer.min_lit = float(self.config.black_floor)
        self._tx_lock = threading.Lock()
        self.shimmer_effect = WarmWhiteShimmerEffect()
        self.rich_shimmer_effect = ShimmerEffect()
        self.media = MpvMediaPlayer(
            video_output=self.config.hdmi_video_output,
            black_screen=self.config.hdmi_black_screen,
            audio_delay_ms=self.config.media_audio_delay_ms,
        )
        self.audio = AudioOutputManager(self)
        self.ddp_bridge = DdpBridgeReceiver(
            on_frame=self._on_bridge_frame,
            idle_timeout_sec=float(self.config.bridge_idle_timeout_sec),
            is_ip_allowed=self.security.is_ddp_bridge_ip_allowed,
            get_block_reason=self.security.ddp_bridge_block_reason,
        )
        self.controllers = ControllerManager(
            get_controllers=self.get_controllers_snapshot,
            on_discovered=lambda c: self.upsert_controller(c, allow_security_change=True),
            epoch_id=self.time_sync.epoch_id,
            http_port=http_port,
            security=self.security,
        )

        # Playback state
        self._state_lock = threading.Lock()
        self._mode: str = "idle"  # "idle" | "show" | "sequencer"
        self._active_show: Optional[ShowItem] = None
        self._loop_show: bool = False
        self._paused: bool = False
        self._show_pos_sec: float = 0.0
        self._show_duration_sec: float = 0.0
        self._show_fps: float = 40.0
        self._media_synced: bool = False
        self._command_seq: int = 0
        self._pending_seek: Optional[float] = None
        self._idle_shimmer_frame: int = 0
        self._ctrl_dither_frame: Dict[str, int] = {}
        self._active_scene_id: str = ""
        self._was_bridge_active: bool = False
        self._idle_fade_start_mono: float = 0.0
        self._show_fade_out_active: bool = False
        self._pending_show_fade_out: bool = False
        self._show_stop_fade_active: bool = False
        self._show_session_active: bool = False
        self._fader = IncandescentFader()
        self._last_idle_fade_mono: float = 0.0
        self._last_active_eff: Dict[str, EffectOverride] = {}
        self._ctrl_blackout_tail: Dict[str, int] = {}
        self._ctrl_prev_enabled: Dict[str, bool] = {c.id: bool(c.enabled) for c in self.config.controllers}
        self._relay_wake_lock = threading.Lock()
        self._ctrl_last_lit_mono: Dict[str, float] = {}
        self._ctrl_relay_wake_sent_mono: Dict[str, float] = {}
        self._show_sent_targets: Deque[int] = deque(maxlen=64)

        # Live strip/zone visual preview overrides (keyed by controller_id)
        self._preview_lock = threading.Lock()
        self._preview_overrides: Dict[str, Dict[str, Any]] = {}
        # Non-destructive temporary white-balance calibration previews: ctrl_id -> {strip_id: WhiteBalanceConfig}
        self._wb_preview_overrides: Dict[str, Dict[str, WhiteBalanceConfig]] = {}
        # Media playback session ownership token (prevents stale workers from stopping a newer show!)
        self._media_owner_lock = threading.Lock()
        self._media_owner_token: int = 0

        # Playback wakeup + room shader state + Browser Mic / Synthetic BPM audio bridge
        self._playback_wake = threading.Event()
        self._show_palette_lock = threading.Lock()
        self._show_palette_cache: Dict[Any, Dict[str, Any]] = {}
        self._home_shader_states: Dict[str, Any] = {}
        self._mic_lock = threading.Lock()
        self._mic_audio: Dict[str, Any] = {}
        self._mic_updated_mono: float = 0.0
        self._idle_wake = threading.Event()
        self._interactive_until_mono: float = 0.0
        self._interactive_fade_max_mono: float = 0.0
        self._interactive_next_mono: float = 0.0
        self._flush_idle_queue_once: bool = False
        self._idle_sent_targets: Deque[int] = deque(maxlen=32)
        self._calib_driver: Optional[Callable[[float, AppConfig], Optional[bytes]]] = None
        self._audio_calib_active: bool = False
        self._audio_calib_token: int = 0
        self._audio_calib_driver_fn: Optional[Callable[[float, AppConfig], Optional[bytes]]] = None
        # Standalone direct media playback (audio/video from Shows & Media tab without an .fseq show;
        # keeps room lights running in idle mode so lights stay live and controllable!)
        self._active_media: Optional[Dict[str, Any]] = None
        self._active_media_token: int = 0

        # Runtime static (non-show) light management during active playback (never mutates saved pre-show config!)
        self._playback_static_active: bool = False
        self._playback_static_source: str = ""  # "" | "show" | "sequencer" | "bridge"
        self._playback_static_overrides: Dict[str, Dict[str, Any]] = {}
        self._playback_static_rev: int = 0

    @property
    def _cfg_rev(self) -> int:
        return self._config_store.rev

    @_cfg_rev.setter
    def _cfg_rev(self, value: int) -> None:
        self._config_store.rev = int(value)

    @property
    def _disk_rev_written(self) -> int:
        return self._config_store.disk_rev_written

    @property
    def _idle_next_target_us(self) -> int:
        return self.scheduler._idle_next_target_us

    @_idle_next_target_us.setter
    def _idle_next_target_us(self, value: int) -> None:
        self.scheduler._idle_next_target_us = int(value)

    @property
    def _idle_tick_256(self) -> int:
        return self.scheduler._idle_tick_256

    @_idle_tick_256.setter
    def _idle_tick_256(self, value: int) -> None:
        self.scheduler._idle_tick_256 = int(value)

    def set_preview_callback(self, cb: Optional[Callable[[int, bytes, int, bool], None]]) -> None:
        seq_plugin: Any = self.plugins.get("sequencer")
        if seq_plugin is not None and hasattr(seq_plugin, "player"):
            seq_plugin.player.set_preview_callback(cb)

    def set_studio_preview_callback(self, cb: Optional[Callable[[bytes], None]]) -> None:
        studio_plugin: Any = self.plugins.get("effect_studio")
        if studio_plugin is not None and hasattr(studio_plugin, "set_preview_callback"):
            studio_plugin.set_preview_callback(cb)

    def set_calibration_driver(self, fn: Optional[Callable[[float, AppConfig], Optional[bytes]]]) -> None:
        """Install/clear a live 3D mapping calibration frame generator on the real-time loop."""
        with self._state_lock:
            self._calib_driver = fn
            if fn is not self._audio_calib_driver_fn:
                self._audio_calib_active = False
                self._audio_calib_driver_fn = None
            if fn is not None:
                self._active_media = None
                self._active_media_token = 0
            if fn is not None and self._mode != "idle":
                self._mode = "idle"
                self._active_show = None
                self._paused = False
                self._command_seq += 1
        if fn is not None:
            self._exit_playback_static_mode(restore=True)
            self._playback_wake.set()
            self.media.stop()

    def get_active_audio_sync_offsets(self, is_video: bool = False) -> Tuple[int, int]:
        """Return `(extra_led_av_offset_ms, extra_vlc_audio_delay_ms)` for the active audio output."""
        cfg = self.get_config()
        return self.audio.get_sync_offsets(cfg, is_video=is_video)

    def start_audio_sync_calibration(self) -> Dict[str, Any]:
        """Start the 1 Hz click + bright white LED flash live speaker sync calibrator."""
        if not self.media.available:
            raise RuntimeError("No media backend (libvlc/mpv) available for audio sync calibration")

        self.audio.refresh_sinks(force=True)
        click_wav = self.audio.ensure_sync_click_wav()
        cfg0 = self.get_config()
        layout = self.room_layout.get_room_layout(cfg0)
        total_ch = max(3, int(layout.fseq_channel_count))
        flash_frame = bytes([255] * total_ch)
        dark_frame = bytes(total_ch)
        self._wake_sleeping_relays_for_show()

        state: Dict[str, Any] = {
            "started_mono": time.monotonic(),
            "last_poll_mono": 0.0,
            "media_pos": None,
            "media_poll_mono": 0.0,
            "loop_seek_mono": 0.0,
        }
        # `_run_calibration_step` stamps every frame for `master_clock_us() + 45_000` (+45 ms).
        calib_lookahead_sec = 0.045

        def _calib_fn(t_now: float, cfg: AppConfig) -> Optional[bytes]:
            if not self._audio_calib_active:
                return None
            # Safety auto-stop after 120 s so lights never flash indefinitely if forgotten
            if (t_now - state["started_mono"]) >= 120.0:
                self.stop_audio_sync_calibration()
                return None

            if (t_now - state["last_poll_mono"]) >= 0.08:
                state["last_poll_mono"] = t_now
                mpos = self.media.get_position_sec()
                if mpos is not None and mpos >= 0.0:
                    state["media_pos"] = float(mpos)
                    state["media_poll_mono"] = t_now
                    if mpos >= 58.2 and (t_now - state["loop_seek_mono"]) > 2.0:
                        state["loop_seek_mono"] = t_now
                        self._seek_media_if_owner(self._audio_calib_token, 0.0)

            base_pos = state["media_pos"]
            if base_pos is None:
                return dark_frame

            est_pos_at_latch = base_pos + max(0.0, t_now - state["media_poll_mono"]) + calib_lookahead_sec
            extra_led_ms, _ = self.audio.get_sync_offsets(cfg, is_video=False)
            total_offset_sec = (cfg.av_offset_ms + extra_led_ms) / 1000.0
            phase = (est_pos_at_latch - total_offset_sec + 0.002) % 1.0
            return flash_frame if phase < 0.038 else dark_frame

        with self._state_lock:
            self._audio_calib_active = True
            self._audio_calib_driver_fn = _calib_fn

        self.set_calibration_driver(_calib_fn)
        token = self._claim_media_owner()
        self._audio_calib_token = token
        self.audio.wake_bluetooth_sink_if_needed()
        ok = self._play_media_if_owner(
            token,
            click_wav,
            is_video=False,
            volume=cfg0.volume,
            audio_delay_ms=0,
        )
        if not ok:
            self.stop_audio_sync_calibration()
            raise RuntimeError("Failed to launch audio sync calibration click track")
        return {"ok": True, "calibration_active": True}

    def start_media(self, filename: str, loop: bool = False) -> Dict[str, Any]:
        """Play a standalone audio or HDMI video file directly from `media_dir` while keeping room lights active."""
        raw_name = str(filename or "").strip()
        if not raw_name or os.path.basename(raw_name) != raw_name or raw_name in (".", ".."):
            raise ValueError("Invalid media filename")
        root = os.path.abspath(self.media_dir)
        full_path = os.path.abspath(os.path.join(root, raw_name))
        if os.path.dirname(full_path) != root or not os.path.isfile(full_path):
            raise FileNotFoundError(f"Media file not found: {raw_name}")
        if not self.media.available:
            raise RuntimeError("No media backend (libvlc/mpv) available")

        # Stop any active .fseq show, sequencer session, or calibration while leaving idle lights running
        with self._state_lock:
            need_stop = (self._mode != "idle") or (self._calib_driver is not None) or self._audio_calib_active
        if need_stop:
            self.stop_show(restore_static_lights=True)

        media_type = detect_media_type(raw_name)
        is_video = media_type == "video"
        cfg = self.get_config()
        self.audio.refresh_sinks(force=False)
        self.audio.wake_bluetooth_sink_if_needed()
        _, extra_vlc_ms = self.audio.get_sync_offsets(cfg, is_video=is_video)
        audio_delay_ms = (cfg.media_audio_delay_ms + extra_vlc_ms) if is_video else 0

        token = self._claim_media_owner()
        ok = self._play_media_if_owner(
            token,
            full_path,
            is_video=is_video,
            volume=cfg.volume,
            audio_delay_ms=audio_delay_ms,
        )
        if not ok:
            with self._state_lock:
                self._active_media = None
                self._active_media_token = 0
            raise RuntimeError(f"Failed to start playback for '{raw_name}'")

        media_state: Dict[str, Any] = {
            "filename": raw_name,
            "media_type": media_type,
            "loop": bool(loop),
            "paused": False,
            "position_sec": 0.0,
            "duration_sec": 0.0,
        }
        with self._state_lock:
            self._active_media = media_state
            self._active_media_token = token

        def _watch_standalone() -> None:
            started_mono = time.monotonic()
            seen_playing = False
            while not self._stop.is_set():
                time.sleep(0.25)
                with self._state_lock:
                    cur = self._active_media
                    cur_tok = self._active_media_token
                    if cur is None or cur_tok != token or self._mode != "idle":
                        return
                    cur_paused = bool(cur.get("paused"))
                    cur_loop = bool(cur.get("loop"))
                if not self._is_media_owner(token):
                    with self._state_lock:
                        if self._active_media_token == token:
                            self._active_media = None
                            self._active_media_token = 0
                    self._stop_media_if_owner(token)
                    return
                try:
                    info = self.media.get_playback_info()
                except Exception:
                    continue
                pos = info.get("position_sec")
                dur = info.get("duration_sec")
                ended = bool(info.get("ended"))
                if pos is not None:
                    seen_playing = True
                with self._state_lock:
                    if self._active_media is None or self._active_media_token != token:
                        return
                    if isinstance(pos, (int, float)):
                        self._active_media["position_sec"] = max(0.0, float(pos))
                    if isinstance(dur, (int, float)) and dur > 0:
                        self._active_media["duration_sec"] = float(dur)
                if ended and (not cur_paused) and (seen_playing or (time.monotonic() - started_mono) >= 1.5):
                    if cur_loop and os.path.isfile(full_path):
                        cfg_l = self.get_config()
                        _, ex_l = self.audio.get_sync_offsets(cfg_l, is_video=is_video)
                        ok_l = self._play_media_if_owner(
                            token,
                            full_path,
                            is_video=is_video,
                            volume=cfg_l.volume,
                            audio_delay_ms=(cfg_l.media_audio_delay_ms + ex_l) if is_video else 0,
                        )
                        if ok_l:
                            started_mono = time.monotonic()
                            seen_playing = False
                            with self._state_lock:
                                if self._active_media is not None and self._active_media_token == token:
                                    self._active_media["position_sec"] = 0.0
                            continue
                    with self._state_lock:
                        if self._active_media_token == token:
                            self._active_media = None
                            self._active_media_token = 0
                    self._stop_media_if_owner(token)
                    return

        threading.Thread(
            target=_watch_standalone,
            name="StandaloneMediaWatch",
            daemon=True,
        ).start()
        return dict(media_state)

    def stop_media(self) -> None:
        """Stop standalone media playback if active (without interrupting a running .fseq show)."""
        with self._state_lock:
            tok = self._active_media_token
            was = self._active_media is not None
            self._active_media = None
            self._active_media_token = 0
        if was and tok:
            self._stop_media_if_owner(tok)

    def stop_audio_sync_calibration(self) -> Dict[str, Any]:
        """Stop the live audio sync calibrator and return smoothly to idle lighting."""
        with self._state_lock:
            was = self._audio_calib_active
            fn = self._audio_calib_driver_fn
            self._audio_calib_active = False
            self._audio_calib_driver_fn = None
            token = self._audio_calib_token
            if fn is not None and self._calib_driver is fn:
                self._calib_driver = None
        if was and token:
            self._stop_media_if_owner(token)
            self._playback_wake.set()
            self._idle_wake.set()
        return {"ok": True, "calibration_active": False}

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    def start(self) -> None:
        self.time_sync.start()
        self.controllers.start()
        self.plugins.start_enabled()
        self.tls_router.start_auto_renew()
        self.ddp_bridge.start()
        self.media.start()
        threading.Thread(
            target=self.audio.apply_preferred_sink_on_boot,
            name="AudioSinkBootInit",
            daemon=True,
        ).start()
        self._stop.clear()
        self._config_store.start_writer()
        self._thread = threading.Thread(
            target=self._run_loop, name="ShowEngine", daemon=True
        )
        self._thread.start()
        logger.info("ShowEngine started (idle_mode=%s)", self.config.idle_mode)

    def stop(self) -> None:
        self._stop.set()
        self._playback_wake.set()
        self._idle_wake.set()
        self.audio.stop_bluetooth_scan()
        self.media.shutdown()
        self.ddp_bridge.stop()
        if self._thread:
            self._thread.join(timeout=3.0)
            self._thread = None
        self._config_store.stop_writer()
        self.plugins.stop_all()
        self.tls_router.stop_auto_renew()
        self.controllers.stop()
        self.time_sync.stop()
        self.streamer.close()

    def _notify_interactive_control(self, window_sec: float = 0.45) -> None:
        """Temporarily switch idle LED streaming to ultra-low-latency immediate mode during slider drags & On/Off fades."""
        now_m = time.monotonic()
        deadline = now_m + max(0.15, float(window_sec))
        if deadline > self._interactive_until_mono:
            self._interactive_until_mono = deadline
        # Allow active incandescent On/Off fades (e.g. 650-2000 ms) to finish cleanly in
        # immediate mode without snapping back to 300 ms lookahead mid-fade!
        fade_cap = now_m + max(2.5, float(window_sec) + 2.5)
        if fade_cap > self._interactive_fade_max_mono:
            self._interactive_fade_max_mono = fade_cap
        self._idle_wake.set()

    def _notify_fade_transition(self) -> None:
        """Start an autonomous On/Off or scene fade with a 1-shot immediate buffer flush
        followed by hardware-timed ~40 ms jitter-buffered frames (eliminating Wi-Fi jitter
        and RMT collisions on long 6.5-6.9 ms RGBCCT strips!)."""
        self._flush_idle_queue_once = True
        self._interactive_until_mono = 0.0
        self._interactive_fade_max_mono = 0.0
        self._interactive_next_mono = 0.0
        self._idle_wake.set()

    # ------------------------------------------------------------------
    # Config persistence delegates (backed by ConfigurationStore)
    # ------------------------------------------------------------------
    def _load_config(self) -> AppConfig:
        return self._config_store.load()

    def _next_config_payload_unlocked(
        self, cfg: AppConfig, defer_save: bool = False
    ) -> Tuple[int, Optional[str]]:
        return self._config_store.next_payload_unlocked(cfg, defer_save=defer_save)

    def _write_config_payload(self, rev: int, payload: str) -> None:
        self._config_store.write_payload(rev, payload)

    def _persist_config_payload(
        self, rev: int, payload: Optional[str], defer_save: bool = False
    ) -> None:
        self._config_store.persist_payload(rev, payload, defer_save=defer_save)

    def flush_pending_config_save(self) -> None:
        self._config_store.flush_pending()

    def _save_config_obj(self, cfg: AppConfig, defer_save: bool = False) -> None:
        self._config_store.save_obj(cfg, defer_save=defer_save)

    def get_config(self) -> AppConfig:
        with self._cfg_lock:
            return self.config.model_copy(deep=True)

    def get_controllers_snapshot(self) -> List[ControllerConfig]:
        with self._cfg_lock:
            return [c.model_copy(deep=True) for c in self.config.controllers]

    # ------------------------------------------------------------------
    # Backwards-compatible ChannelMapper & FrameScheduler delegates
    # ------------------------------------------------------------------
    @staticmethod
    def estimate_controller_buf_cap(ctrl: ControllerConfig) -> int:
        return estimate_controller_buf_cap(ctrl)

    def _compute_safe_lookahead_ms(
        self,
        controllers: List[ControllerConfig],
        fps: float,
        requested_lookahead_ms: int,
    ) -> int:
        telem_map = getattr(self.controllers, "_telemetry", None) or {}
        return self.scheduler.compute_safe_lookahead_ms(
            controllers,
            fps=fps,
            requested_lookahead_ms=requested_lookahead_ms,
            telemetry_map=telem_map,
        )

    @classmethod
    def _get_strip_bri_lut(cls, brightness: int, min_lit: float = MIN_LIT_PWM) -> bytes:
        return get_strip_bri_lut(brightness, min_lit=min_lit)

    @staticmethod
    def _pack_rgb_u8_for_strip(rgb_u8: np.ndarray, strip: StripConfig) -> bytes:
        return pack_rgb_u8_for_strip(rgb_u8, strip)

    def _get_cached_strip_geom(self, layout: Any, s_key: str, count: int) -> Tuple[Any, ...]:
        return self.channel_mapper.get_cached_strip_geom(layout, s_key, count)

    @classmethod
    def _apply_strip_postprocess(
        cls,
        ctrl: ControllerConfig,
        frame_data: bytes,
        scale_map: Optional[Dict[str, int]] = None,
        min_lit: float = MIN_LIT_PWM,
    ) -> bytes:
        return apply_strip_postprocess(ctrl, frame_data, scale_map=scale_map, min_lit=min_lit)

    @staticmethod
    def _extract_controller_fseq_frame(ctrl: ControllerConfig, raw_frame: bytes) -> bytes:
        return extract_controller_fseq_frame(ctrl, raw_frame)

    # ------------------------------------------------------------------
    # Plugin Management & Zero-Overhead Plugin Dispatch Helpers
    # ------------------------------------------------------------------
    def enable_plugin(self, plugin_id: str) -> Dict[str, Any]:
        return self.plugins.enable(plugin_id)

    def disable_plugin(self, plugin_id: str) -> Dict[str, Any]:
        return self.plugins.disable(plugin_id)

    def clear_plugin_data(self, plugin_id: str) -> Dict[str, Any]:
        return self.plugins.clear_data(plugin_id)

    def sync_plugin_static_snapshots(self, urgent: bool = False) -> None:
        for plugin in self.plugins.active_plugins:
            plugin.sync_static_snapshot(urgent=urgent)

    # ------------------------------------------------------------------
    # Static (Non-Show) Lights Playback Management & Realtime Overrides
    # ------------------------------------------------------------------
    @staticmethod
    def _resolve_static_light_rule(
        cfg: AppConfig,
        *,
        private: bool = False,
        show_behavior: str = "global",
    ) -> str:
        beh = str(show_behavior or "global")
        if beh in ("turn_off", "dim", "keep"):
            return beh
        if cfg.show_static_lights_exclude_private and private:
            return "keep"
        mode = str(cfg.show_static_lights_mode or "turn_off")
        return mode if mode in ("turn_off", "dim", "keep") else "turn_off"

    def is_static_light_managed_by_playback(
        self,
        *,
        private: bool = False,
        show_behavior: str = "global",
    ) -> bool:
        """Return True when active playback is currently managing this static light (turn_off/dim)."""
        if not self._playback_static_active:
            return False
        rule = self._resolve_static_light_rule(
            self.config,
            private=private,
            show_behavior=show_behavior,
        )
        return rule in ("turn_off", "dim")

    def resolve_static_light_playback_state(
        self,
        member_id: str,
        base_power: bool,
        base_brightness: int,
        base_effect: Optional[EffectOverride],
        *,
        private: bool = False,
        supports_dimming: bool = True,
        show_behavior: str = "global",
    ) -> Tuple[bool, int, Optional[EffectOverride], str]:
        """Resolve effective `(power, brightness, effect, status_tag)` for one static light.

        `status_tag`:
          - `""`: idle or rule is `"keep"` (not managed by playback)
          - `"turned_off"`: turned off automatically for playback
          - `"dimmed"`: dimmed automatically for playback
          - `"override"`: temporarily adjusted by user in real time during playback
        """
        with self._state_lock:
            active = self._playback_static_active
            ov = (
                dict(self._playback_static_overrides[member_id])
                if (active and member_id in self._playback_static_overrides)
                else None
            )
        if not active:
            return (base_power, base_brightness, base_effect, "")
        cfg = self.config
        rule = self._resolve_static_light_rule(cfg, private=private, show_behavior=show_behavior)
        if rule == "keep":
            return (base_power, base_brightness, base_effect, "")

        if rule == "turn_off":
            rule_power = False
            rule_bri = base_brightness
        else:  # "dim"
            if not base_power or not supports_dimming:
                rule_power = False
                rule_bri = base_brightness
            else:
                dim_bri = max(1, min(255, int(round(cfg.show_static_lights_dim_pct * 255.0 / 100.0))))
                rule_power = True
                rule_bri = min(base_brightness, dim_bri)

        if ov is not None:
            eff_power = bool(ov["power"]) if "power" in ov else rule_power
            if "brightness" in ov:
                eff_bri = max(0, min(255, int(ov["brightness"])))
            elif "power" in ov and ov["power"]:
                eff_bri = base_brightness
            else:
                eff_bri = rule_bri
            if ov.get("clear_effect"):
                eff_effect = None
            elif "effect" in ov:
                eff_effect = ov["effect"]
            else:
                eff_effect = base_effect
            return (eff_power, eff_bri, eff_effect, "override")

        tag = "dimmed" if (rule == "dim" and rule_power) else "turned_off"
        return (rule_power, rule_bri, base_effect, tag)

    def set_playback_static_override(
        self,
        member_id: str,
        *,
        power: Optional[bool] = None,
        brightness: Optional[int] = None,
        effect: Optional[EffectOverride] = None,
        clear_effect: bool = False,
    ) -> bool:
        """Record a temporary realtime static-light change during playback (reverted when playback stops)."""
        with self._state_lock:
            if not self._playback_static_active:
                return False
            cur = dict(self._playback_static_overrides.get(member_id) or {})
            if power is not None:
                cur["power"] = bool(power)
            if brightness is not None:
                cur["brightness"] = max(0, min(255, int(brightness)))
            if clear_effect:
                cur["clear_effect"] = True
                cur.pop("effect", None)
            elif effect is not None:
                cur["effect"] = effect.model_copy(deep=True)
                cur.pop("clear_effect", None)
            self._playback_static_overrides[member_id] = cur
            self._playback_static_rev += 1
        return True

    def clear_playback_static_overrides(
        self,
        member_ids: Optional[set[str]] = None,
        guest_mode: bool = False,
    ) -> int:
        """Clear temporary realtime static-light overrides back to the active playback rule."""
        priv_ids = self.get_private_member_ids(self.config) if guest_mode else set()
        removed = 0
        with self._state_lock:
            if not self._playback_static_overrides:
                return 0
            for mid in list(self._playback_static_overrides.keys()):
                if member_ids is not None and mid not in member_ids:
                    continue
                if guest_mode and mid in priv_ids:
                    continue
                self._playback_static_overrides.pop(mid, None)
                removed += 1
            if removed:
                self._playback_static_rev += 1
        if removed:
            for plugin in self.plugins.active_plugins:
                plugin.on_playback_static_state_changed(active=self._playback_static_active)
            self.sync_plugin_static_snapshots()
        return removed

    def _claim_media_owner(self) -> int:
        """Atomically claim ownership of `self.media` for a new show/sequencer playback session."""
        media_tok: Optional[int] = None
        if hasattr(self.media, "claim_session"):
            try:
                media_tok = int(self.media.claim_session())
            except Exception:
                media_tok = None
        with self._media_owner_lock:
            self._media_owner_token = media_tok if media_tok is not None else (self._media_owner_token + 1)
            return self._media_owner_token

    def _is_media_owner(self, token: int) -> bool:
        with self._media_owner_lock:
            return int(token) == self._media_owner_token

    def _play_media_if_owner(
        self,
        token: int,
        filepath: str,
        *,
        is_video: bool,
        volume: Optional[int] = None,
        audio_delay_ms: Optional[int] = None,
    ) -> bool:
        if not self._is_media_owner(token):
            return False
        try:
            return bool(
                self.media.play(
                    filepath,
                    is_video=is_video,
                    volume=volume,
                    audio_delay_ms=audio_delay_ms,
                    session_id=token,
                )
            )
        except TypeError:
            if not self._is_media_owner(token):
                return False
            return bool(
                self.media.play(
                    filepath,
                    is_video=is_video,
                    volume=volume,
                    audio_delay_ms=audio_delay_ms,
                )
            )

    def _stop_media_if_owner(self, token: int) -> bool:
        """Stop `self.media` ONLY if `token` still owns playback (never kills a newer show!)."""
        if not self._is_media_owner(token):
            return False
        try:
            try:
                self.media.stop(session_id=token)
            except TypeError:
                if self._is_media_owner(token):
                    self.media.stop()
        except Exception:
            pass
        return True

    def _seek_media_if_owner(self, token: int, seconds: float) -> bool:
        if not self._is_media_owner(token):
            return False
        try:
            try:
                self.media.seek(seconds, session_id=token)
            except TypeError:
                if self._is_media_owner(token):
                    self.media.seek(seconds)
        except Exception:
            pass
        return True

    def _pause_media_if_owner(self, token: int, paused: bool) -> bool:
        if not self._is_media_owner(token):
            return False
        try:
            try:
                self.media.pause(paused, session_id=token)
            except TypeError:
                if self._is_media_owner(token):
                    self.media.pause(paused)
        except Exception:
            pass
        return True

    def set_strip_wb_preview(
        self,
        controller_id: str,
        strip_id: str,
        white_balance: WhiteBalanceConfig,
    ) -> ControllerConfig:
        """Apply a non-destructive live white-balance preview for one strip addressed by persistent `strip_id`."""
        with self._cfg_lock:
            target = next((c for c in self.config.controllers if c.id == controller_id), None)
            if target is None:
                raise KeyError(f"Controller '{controller_id}' not found")
            if not any(s.id == strip_id for s in target.strips):
                raise KeyError(f"Strip '{strip_id}' not found on controller '{controller_id}'")
            saved = target.model_copy(deep=True)
        with self._preview_lock:
            self._wb_preview_overrides.setdefault(controller_id, {})[strip_id] = white_balance.model_copy(deep=True)
        self._notify_interactive_control()
        return saved

    def clear_strip_wb_preview(self, controller_id: str) -> None:
        """Discard temporary white-balance calibration previews for `controller_id` and restore live output."""
        removed = False
        with self._preview_lock:
            if controller_id in self._wb_preview_overrides:
                self._wb_preview_overrides.pop(controller_id, None)
                removed = True
        if removed:
            self._notify_interactive_control()

    def _apply_wb_preview_to_ctrl(self, ctrl: ControllerConfig) -> ControllerConfig:
        with self._preview_lock:
            ov_map = self._wb_preview_overrides.get(ctrl.id)
            if not ov_map:
                return ctrl
            snap = dict(ov_map)
        changed = False
        new_strips: List[StripConfig] = []
        for s in ctrl.strips:
            wb_ov = snap.get(s.id)
            if wb_ov is not None:
                new_strips.append(s.model_copy(update={"white_balance": wb_ov}))
                changed = True
            else:
                new_strips.append(s)
        return ctrl.model_copy(update={"strips": new_strips}) if changed else ctrl

    def _reconcile_playback_static_mode(
        self,
        *,
        restore: bool = True,
        force_notify: bool = False,
    ) -> bool:
        """Single authoritative state machine synchronizing static-light playback policy with engine mode.

        Guarantees static lights enter/transfer/restore cleanly across EVERY mode transition:
        Show -> Sequencer preview -> Idle, Show -> Live sequencer -> Idle, Bridge -> Show -> Idle,
        Live sequencer -> Preview-only sequencer, or playback aborted by a rendering exception.
        """
        cfg = self.config
        with self._state_lock:
            mode = self._mode
            was_active = self._playback_static_active
            prev_source = self._playback_static_source
            had_overrides = bool(self._playback_static_overrides)

        bridge_active = (mode == "idle") and self.ddp_bridge.is_active()
        want_source = ""
        if mode == "show":
            want_source = "show"
        elif mode in self.plugins.playback_modes:
            if self.plugins.playback_modes[mode].wants_playback_static_lights(cfg):
                want_source = mode
        elif bridge_active and cfg.show_static_lights_apply_bridge:
            want_source = "bridge"

        if want_source:
            entered = False
            source_changed = False
            with self._state_lock:
                if not self._playback_static_active:
                    self._playback_static_active = True
                    self._playback_static_overrides.clear()
                    entered = True
                if self._playback_static_source != want_source:
                    self._playback_static_source = want_source
                    source_changed = True
                if entered or source_changed or force_notify:
                    self._playback_static_rev += 1
            if entered or force_notify:
                for plugin in self.plugins.active_plugins:
                    plugin.on_playback_static_state_changed(active=True)
                self.sync_plugin_static_snapshots()
            return True

        if was_active or had_overrides or prev_source:
            with self._state_lock:
                self._playback_static_active = False
                self._playback_static_source = ""
                self._playback_static_overrides.clear()
                self._playback_static_rev += 1
                defer_restore = bool(self._show_stop_fade_active)
            if not defer_restore:
                for plugin in self.plugins.active_plugins:
                    plugin.on_playback_static_state_changed(active=False)
                if restore:
                    self.sync_plugin_static_snapshots()
                    self._idle_wake.set()
        return False

    def _enter_playback_static_mode(self, source: str = "show") -> None:
        """Apply playback static-light policy without mutating saved pre-show light states."""
        cfg = self.config
        if source == "sequencer" and not cfg.show_static_lights_apply_sequencer:
            self._reconcile_playback_static_mode(restore=True)
            return
        if source == "bridge" and not cfg.show_static_lights_apply_bridge:
            self._reconcile_playback_static_mode(restore=True)
            return
        changed = False
        with self._state_lock:
            if not self._playback_static_active:
                self._playback_static_active = True
                self._playback_static_overrides.clear()
                changed = True
            self._playback_static_source = source
            if changed:
                self._playback_static_rev += 1
        if changed:
            for plugin in self.plugins.active_plugins:
                plugin.on_playback_static_state_changed(active=True)
            self.sync_plugin_static_snapshots()

    def _exit_playback_static_mode(
        self,
        restore: bool = True,
        expected_source: Optional[str] = None,
    ) -> None:
        """Exit playback static-light policy and restore every static light to its pre-show state."""
        was_active = False
        with self._state_lock:
            if expected_source is not None and self._playback_static_source != expected_source:
                return
            was_active = self._playback_static_active or bool(self._playback_static_overrides)
            self._playback_static_active = False
            self._playback_static_source = ""
            self._playback_static_overrides.clear()
            if was_active:
                self._playback_static_rev += 1
        if was_active:
            for plugin in self.plugins.active_plugins:
                plugin.on_playback_static_state_changed(active=False)
            if restore:
                self.sync_plugin_static_snapshots()
                self._idle_wake.set()

    def _sync_playback_static_policy_live(self) -> None:
        """Re-evaluate static-light playback state live when settings change mid-playback."""
        self._reconcile_playback_static_mode(restore=True, force_notify=True)

    def get_public_playback_override_count(self, guest_mode: bool = False) -> int:
        priv_ids = self.get_private_member_ids(self.config) if guest_mode else set()
        with self._state_lock:
            if not self._playback_static_active:
                return 0
            if not guest_mode:
                return len(self._playback_static_overrides)
            return sum(1 for mid in self._playback_static_overrides if mid not in priv_ids)

    def get_plugin_show_layout_lights(self) -> List[ShowLayoutLight]:
        out: List[ShowLayoutLight] = []
        for plugin in self.plugins.show_plugins:
            out.extend(plugin.get_show_layout_lights())
        return out

    @staticmethod
    def _normalize_effect(effect: Optional[EffectOverride], clear_effect: bool = False) -> Optional[EffectOverride]:
        if clear_effect or effect is None or not effect.mode or effect.mode == "global":
            return None
        return effect

    def _is_private_custom_effect_id(self, cid: str) -> bool:
        c = str(cid or "").strip()
        if not c:
            return False
        ce_prov = self.plugins.custom_effect_provider
        if ce_prov is None:
            return False
        ceff = ce_prov.get_effect_readonly(c)
        return bool(ceff is not None and ceff.private)

    def _private_custom_effect_ids(self) -> set[str]:
        ce_prov = self.plugins.custom_effect_provider
        if ce_prov is None:
            return set()
        return {
            e.id
            for e in ce_prov.list_effects(include_private=True)
            if e.private and e.id
        }

    def redact_effect_dict_for_guest(
        self, eff_dict: Optional[Dict[str, Any]], priv_cids: Optional[set[str]] = None
    ) -> Optional[Dict[str, Any]]:
        if not isinstance(eff_dict, dict):
            return eff_dict
        pcids = self._private_custom_effect_ids() if priv_cids is None else priv_cids
        if not pcids:
            return eff_dict
        out_e = dict(eff_dict)
        if str(out_e.get("custom_effect_id") or "").strip() in pcids:
            out_e["custom_effect_id"] = ""
            out_e["custom_effect_params"] = {}
        return out_e

    def _ensure_guest_effect_allowed(self, effect: Optional[EffectOverride]) -> None:
        """Raise PermissionError if a guest attempts to actively use a private custom effect."""
        if effect is None:
            return
        if effect.mode == "custom_effect" and self._is_private_custom_effect_id(effect.custom_effect_id):
            raise PermissionError("This custom effect is private")

    def _sanitize_guest_effect_override(self, effect: Optional[EffectOverride]) -> Optional[EffectOverride]:
        """Validate guest access and scrub any inert/stale private custom_effect_id on non-custom modes."""
        if effect is None:
            return None
        self._ensure_guest_effect_allowed(effect)
        top_stale = effect.mode != "custom_effect" and self._is_private_custom_effect_id(effect.custom_effect_id)
        if not top_stale:
            return effect
        clean = effect.model_copy(deep=True)
        clean.custom_effect_id = ""
        clean.custom_effect_params = {}
        return clean

    # ------------------------------------------------------------------
    # Global Settings, Controllers, Strips, & Zones CRUD
    # ------------------------------------------------------------------
    def update_settings(self, updates: dict, defer_save: bool = False) -> AppConfig:
        with self._cfg_lock:
            merged = self.config.model_dump()
            for key, val in updates.items():
                if key in merged and key not in (
                    "controllers",
                    "shows",
                    "groups",
                    "scenes",
                    "effect_presets",
                    "virtual_strips",
                    "auto_groups_initialized",
                    "dismissed_auto_groups",
                    "home_lights",
                    "home_lights_initialized",
                    "home_order",
                    "enabled_plugins",
                    "plugins_initialized",
                    "plugin_configs",
                    "master_power_memory",
                    "light_icons",
                    "default_open_lights",
                ):
                    if key in ("warm_white", "shimmer", "color_fx", "solid_blink") and isinstance(val, dict):
                        merged[key].update(val)
                    else:
                        merged[key] = val
            if "slider_match_power_fade" in updates and "slider_fade_mode" not in updates:
                merged["slider_fade_mode"] = "match" if updates["slider_match_power_fade"] else "instant"
            self.config = AppConfig(**merged)
            if "node_frame_interp" in updates:
                for c in self.config.controllers:
                    c.frame_interp = bool(self.config.node_frame_interp)
            if "enable_dithering" in updates:
                for c in self.config.controllers:
                    c.temporal_dither = bool(self.config.enable_dithering)
            if "enable_white_dithering" in updates:
                for c in self.config.controllers:
                    c.white_dither = bool(self.config.enable_white_dithering)
            if "hdmi_video_output" in updates:
                self.media.video_output = self.config.hdmi_video_output
            if "hdmi_black_screen" in updates:
                self.media.set_black_screen(self.config.hdmi_black_screen)
            if "volume" in updates:
                self.media.set_volume(self.config.volume)
            if "media_audio_delay_ms" in updates:
                _, extra_vlc = self.audio.get_sync_offsets(self.config, is_video=True)
                self.media.set_audio_delay_ms(self.config.media_audio_delay_ms + extra_vlc)
            if "bridge_idle_timeout_sec" in updates:
                self.ddp_bridge.idle_timeout_sec = float(self.config.bridge_idle_timeout_sec)
            if "custom_colors" in updates and isinstance(self.config.custom_colors, list):
                self.config.custom_colors = [str(c).strip() for c in self.config.custom_colors if c][:32]
            if "custom_palettes" in updates and isinstance(self.config.custom_palettes, list):
                self.config.custom_palettes = [p for p in self.config.custom_palettes if isinstance(p, dict)][:64]
            if "black_floor" in updates:
                self.streamer.min_lit = float(self.config.black_floor)
            if "idle_mode" in updates:
                self.ddp_bridge.clear_active()
                self._was_bridge_active = False
                self._idle_fade_start_mono = 0.0
                self._active_scene_id = ""
            rev, payload = self._next_config_payload_unlocked(self.config, defer_save=defer_save)
            saved = self.config.model_copy(deep=True)
        if "idle_mode" in updates:
            self._exit_playback_static_mode(restore=True, expected_source="bridge")
        if any(
            k in updates
            for k in (
                "show_static_lights_mode",
                "show_static_lights_dim_pct",
                "show_static_lights_exclude_private",
                "show_static_lights_apply_sequencer",
                "show_static_lights_apply_bridge",
            )
        ):
            self._sync_playback_static_policy_live()
        visual_changed = any(
            k in updates
            for k in (
                "global_brightness",
                "gamma",
                "black_floor",
                "idle_mode",
                "solid_color",
                "solid_blink",
                "warm_white",
                "shimmer",
                "color_fx",
            )
        )
        if defer_save or visual_changed or "test_speed" in updates:
            self._notify_interactive_control()
        self.sync_plugin_static_snapshots(urgent=(not defer_save) and visual_changed)
        self._persist_config_payload(rev, payload, defer_save=defer_save)
        return saved

    @staticmethod
    def validate_shared_pins(ctrl: ControllerConfig) -> None:
        """Reject enabled logical strips sharing a GPIO pin with mismatched wire formats."""
        by_pin: Dict[int, Tuple[int, StripConfig]] = {}
        for si, s in enumerate(ctrl.strips):
            if not s.enabled or s.count <= 0:
                continue
            pin = int(s.pin)
            prev = by_pin.get(pin)
            if prev is None:
                by_pin[pin] = (si, s)
                continue
            p_idx, p_strip = prev
            p_swap = str(p_strip.swap_white or "none").strip().lower()
            s_swap = str(s.swap_white or "none").strip().lower()
            if (
                s.strip_type != p_strip.strip_type
                or s.color_order != p_strip.color_order
                or s_swap != p_swap
            ):
                raise ValueError(
                    f"Strips {p_idx} and {si} share GPIO {pin} with incompatible wire settings "
                    f"({p_strip.strip_type}/{p_strip.color_order}/swap_white={p_swap} vs "
                    f"{s.strip_type}/{s.color_order}/swap_white={s_swap})"
                )

    @staticmethod
    def validate_controller_channels(ctrl: ControllerConfig, max_channels: Optional[int] = None) -> None:
        from ..models import MAX_NODE_DDP_CHANNELS

        ShowEngine.validate_shared_pins(ctrl)
        limit = int(max_channels) if (max_channels and int(max_channels) > 0) else MAX_NODE_DDP_CHANNELS
        logical_end = ctrl.total_channels()
        hw_end = ctrl.hardware_total_channels()
        required = max(logical_end, hw_end)
        if required > limit:
            raise ValueError(
                f"Controller requires {required} DDP channels, exceeding the node maximum of {limit}"
            )

    @staticmethod
    def validate_controller_relay(ctrl: ControllerConfig) -> None:
        eth_off = int(getattr(ctrl, "eth_off_pin", -1))
        if eth_off >= 0:
            if 6 <= eth_off <= 11:
                raise ValueError(f"Ethernet PHY power-off GPIO {eth_off} uses reserved flash pins (6–11)")
            if ctrl.relay_enabled and eth_off == int(ctrl.relay_pin):
                raise ValueError(f"Ethernet PHY power-off GPIO {eth_off} conflicts with Relay GPIO {ctrl.relay_pin}")
            for s in ctrl.strips:
                if s.enabled and int(s.pin) == eth_off:
                    raise ValueError(
                        f"Ethernet PHY power-off GPIO {eth_off} conflicts with an enabled LED strip on GPIO {s.pin}"
                    )
        if not ctrl.relay_enabled:
            return
        for s in ctrl.strips:
            if s.enabled and int(s.pin) == int(ctrl.relay_pin):
                raise ValueError(
                    f"Relay GPIO {ctrl.relay_pin} conflicts with an enabled LED strip on GPIO {s.pin}"
                )

    def _is_ctrl_relay_sleeping(self, ctrl: ControllerConfig, now_mono: float) -> bool:
        if not ctrl.relay_enabled or not ctrl.relay_power_save:
            return False
        telem_map = getattr(self.controllers, "_telemetry", None) or {}
        telem = telem_map.get(ctrl.id)
        if telem is not None and bool(getattr(telem, "relay_enabled", False)):
            rstate = str(getattr(telem, "relay_state", "") or "").lower()
            if rstate == "off":
                return True
            if rstate == "warming":
                return False
            if rstate != "on":
                return False
        with self._relay_wake_lock:
            last_lit = float(self._ctrl_last_lit_mono.get(ctrl.id, 0.0))
        return last_lit > 0.0 and (now_mono - last_lit) >= float(ctrl.relay_idle_off_s)

    def _note_ctrl_lit(self, controller_id: str, now_mono: float) -> None:
        with self._relay_wake_lock:
            self._ctrl_last_lit_mono[controller_id] = now_mono

    def _dispatch_relay_wake(self, ctrl: ControllerConfig) -> None:
        if not ctrl.ip or self._stop.is_set():
            return
        ctrl_snap = ctrl.model_copy(deep=True)

        def _worker() -> None:
            try:
                asyncio.run(self.controllers.push_wake(ctrl_snap))
            except Exception as exc:
                logger.debug("Relay wake HTTP hint failed for %s (%s): %s", ctrl_snap.name, ctrl_snap.ip, exc)

        threading.Thread(target=_worker, name=f"relay-wake-{ctrl_snap.id[:8]}", daemon=True).start()

    def _maybe_arm_relay_wake_holdoff(
        self,
        ctrl: ControllerConfig,
        group_map: Optional[Dict[str, EffectOverride]] = None,
        global_eff: Optional[EffectOverride] = None,
        now_mono: Optional[float] = None,
    ) -> bool:
        """If a power-saving relay node is sleeping and needs light, send `/api/wake` immediately
        and delay fade onset by `relay_boot_delay_ms` so the smooth turn-on ramp isn't clipped."""
        t_now = time.monotonic() if now_mono is None else float(now_mono)
        if not self._is_ctrl_relay_sleeping(ctrl, t_now):
            return False

        want_tids: List[str] = []
        for si, s in enumerate(ctrl.strips):
            if not s.enabled or s.count <= 0:
                continue
            if s.zones:
                for zi, z in enumerate(s.zones):
                    tid = f"zone:{ctrl.id}:{si}:{zi}"
                    if self._fader.has_nonzero_power(f"pwr:{tid}"):
                        return False
                    if not (s.power and z.power and s.brightness > 0 and z.brightness > 0):
                        continue
                    if group_map is not None and global_eff is not None:
                        if self._resolve_effect(z.effect, tid, group_map, global_eff).mode == "off":
                            continue
                    want_tids.append(tid)
            else:
                tid = f"strip:{ctrl.id}:{si}"
                if self._fader.has_nonzero_power(f"pwr:{tid}"):
                    return False
                if not (s.power and s.brightness > 0):
                    continue
                if group_map is not None and global_eff is not None:
                    if self._resolve_effect(s.effect, tid, group_map, global_eff).mode == "off":
                        continue
                want_tids.append(tid)

        if not want_tids:
            return False

        cooldown_s = max(2.0, float(ctrl.relay_boot_delay_ms) / 1000.0 + 1.0)
        with self._relay_wake_lock:
            prev_wake = float(self._ctrl_relay_wake_sent_mono.get(ctrl.id, 0.0))
            if prev_wake > 0.0 and (t_now - prev_wake) < cooldown_s:
                return False
            self._ctrl_relay_wake_sent_mono[ctrl.id] = t_now

        delay_s = float(ctrl.relay_boot_delay_ms) / 1000.0
        for tid in want_tids:
            self._fader.arm_power_holdoff(f"pwr:{tid}", True, delay_s, now_mono=t_now, preserve_longer=True)
        self._dispatch_relay_wake(ctrl)
        return True

    def _wake_sleeping_relays_for_show(self) -> None:
        t_now = time.monotonic()
        with self._cfg_lock:
            targets = [c for c in self.config.controllers if c.enabled and c.ip and c.relay_enabled and c.relay_power_save]
        for ctrl in targets:
            if not self._is_ctrl_relay_sleeping(ctrl, t_now):
                continue
            cooldown_s = max(2.0, float(ctrl.relay_boot_delay_ms) / 1000.0 + 1.0)
            with self._relay_wake_lock:
                prev_wake = float(self._ctrl_relay_wake_sent_mono.get(ctrl.id, 0.0))
                if prev_wake > 0.0 and (t_now - prev_wake) < cooldown_s:
                    continue
                self._ctrl_relay_wake_sent_mono[ctrl.id] = t_now
            self._dispatch_relay_wake(ctrl)

    def update_controller_relay(
        self,
        controller_id: str,
        *,
        relay_enabled: Optional[bool] = None,
        relay_pin: Optional[int] = None,
        relay_invert: Optional[bool] = None,
        relay_power_save: Optional[bool] = None,
        relay_idle_off_s: Optional[int] = None,
        relay_boot_delay_ms: Optional[int] = None,
    ) -> ControllerConfig:
        with self._cfg_lock:
            idx = next((i for i, c in enumerate(self.config.controllers) if c.id == controller_id), None)
            if idx is None:
                raise KeyError(f"Controller '{controller_id}' not found")
            candidate = self.config.controllers[idx].model_copy(deep=True)
            if relay_enabled is not None:
                candidate.relay_enabled = bool(relay_enabled)
            if relay_pin is not None:
                candidate.relay_pin = max(0, min(48, int(relay_pin)))
            if relay_invert is not None:
                candidate.relay_invert = bool(relay_invert)
            if relay_power_save is not None:
                candidate.relay_power_save = bool(relay_power_save)
            if relay_idle_off_s is not None:
                candidate.relay_idle_off_s = max(5, min(86400, int(relay_idle_off_s)))
            if relay_boot_delay_ms is not None:
                candidate.relay_boot_delay_ms = max(0, min(5000, int(relay_boot_delay_ms)))
            self.validate_controller_relay(candidate)
            self.config.controllers[idx] = candidate
            self._save_config_obj(self.config)
            saved = candidate.model_copy(deep=True)
        with self._relay_wake_lock:
            self._ctrl_relay_wake_sent_mono.pop(controller_id, None)
        return saved

    @staticmethod
    def _backfill_scene_identities_unlocked(cfg: AppConfig) -> bool:
        """Populate persistent `strip_id`/`zone_id` on legacy scene entries against the current layout."""
        ctrl_by_id = {c.id: c for c in cfg.controllers}
        changed = False
        for sc in cfg.scenes:
            for key, ls in sc.lights.items():
                if key.startswith("zone:"):
                    parts = key.split(":")
                    if len(parts) == 4:
                        c = ctrl_by_id.get(parts[1])
                        try:
                            si, zi = int(parts[2]), int(parts[3])
                        except ValueError:
                            continue
                        if c is not None and 0 <= si < len(c.strips) and 0 <= zi < len(c.strips[si].zones):
                            s = c.strips[si]
                            z = s.zones[zi]
                            if not ls.strip_id and s.id:
                                ls.strip_id = s.id
                                changed = True
                            if not ls.zone_id and z.id:
                                ls.zone_id = z.id
                                changed = True
                elif key.startswith("strip:"):
                    parts = key.split(":")
                    if len(parts) == 3:
                        c = ctrl_by_id.get(parts[1])
                        try:
                            si = int(parts[2])
                        except ValueError:
                            continue
                        if c is not None and 0 <= si < len(c.strips):
                            s = c.strips[si]
                            if not ls.strip_id and s.id:
                                ls.strip_id = s.id
                                changed = True
        return changed

    @staticmethod
    def _build_controller_strip_ref_map(
        old_ctrl: ControllerConfig, new_ctrl: ControllerConfig
    ) -> Dict[str, str]:
        """Compute exact old -> new target-ref mappings when strips or zones are deleted/reordered."""
        cid = new_ctrl.id
        new_strip_pos_by_id: Dict[str, int] = {
            s.id: i for i, s in enumerate(new_ctrl.strips) if s.id
        }
        new_zone_pos_by_id: Dict[Tuple[str, str], Tuple[int, int]] = {}
        for nsi, ns in enumerate(new_ctrl.strips):
            if not ns.id:
                continue
            for nzi, nz in enumerate(ns.zones):
                if nz.id:
                    new_zone_pos_by_id[(ns.id, nz.id)] = (nsi, nzi)

        ref_map: Dict[str, str] = {}
        for osi, os_obj in enumerate(old_ctrl.strips):
            old_s_key = f"strip:{cid}:{osi}"
            nsi = new_strip_pos_by_id.get(os_obj.id) if os_obj.id else None
            if nsi is None:
                ref_map[old_s_key] = ""
            elif nsi != osi:
                ref_map[old_s_key] = f"strip:{cid}:{nsi}"
            for ozi, oz_obj in enumerate(os_obj.zones):
                old_z_key = f"zone:{cid}:{osi}:{ozi}"
                nz_pos = (
                    new_zone_pos_by_id.get((os_obj.id, oz_obj.id))
                    if (os_obj.id and oz_obj.id)
                    else None
                )
                if nz_pos is None:
                    ref_map[old_z_key] = ""
                elif nz_pos != (osi, ozi):
                    ref_map[old_z_key] = f"zone:{cid}:{nz_pos[0]}:{nz_pos[1]}"
        return ref_map

    @staticmethod
    def _remap_exact_ref(raw_id: str, exact_map: Dict[str, str]) -> Optional[str]:
        if not raw_id or not exact_map:
            return raw_id
        prefix = ""
        body = raw_id
        if body.startswith(("pwr:", "bri:")):
            prefix = body[:4]
            body = body[4:]
        if body in exact_map:
            mapped = exact_map[body]
            if mapped == "":
                return None
            return prefix + mapped
        return raw_id

    def _apply_exact_ref_map_unlocked(self, exact_map: Dict[str, str]) -> None:
        """Atomically migrate scenes, groups, virtual strips, and UI prefs after strip/zone delete or reorder."""
        if not exact_map:
            return
        for grp in self.config.groups:
            if grp.auto_type:
                continue
            new_members: List[str] = []
            for mid in grp.members:
                nm = self._remap_exact_ref(mid, exact_map)
                if nm is not None and nm not in new_members:
                    new_members.append(nm)
            grp.members = new_members

        for sc in self.config.scenes:
            new_lights: Dict[str, SceneLightState] = {}
            missing = list(sc.unresolved_refs)
            for k, v in sc.lights.items():
                nk = self._remap_exact_ref(k, exact_map)
                if nk is None:
                    tag = f"{k} (strip_id={v.strip_id}" + (f", zone_id={v.zone_id}" if v.zone_id else "") + ")" if v.strip_id else k
                    if tag not in missing:
                        missing.append(tag)
                else:
                    new_lights[nk] = v
            sc.lights = new_lights
            sc.unresolved_refs = missing

        if self.config.master_power_memory:
            new_mem: Dict[str, bool] = {}
            for k, v in self.config.master_power_memory.items():
                nk = self._remap_exact_ref(k, exact_map)
                if nk is not None:
                    new_mem[nk] = v
            self.config.master_power_memory = new_mem

        if self.config.light_icons:
            new_icons: Dict[str, str] = {}
            for k, v in self.config.light_icons.items():
                nk = self._remap_exact_ref(k, exact_map)
                if nk is not None:
                    new_icons[nk] = v
            self.config.light_icons = new_icons

        for attr in ("default_open_lights", "home_lights", "home_order"):
            vals = getattr(self.config, attr, None)
            if vals:
                remapped_list: List[str] = []
                for k in vals:
                    nk = self._remap_exact_ref(k, exact_map)
                    if nk is not None and nk not in remapped_list:
                        remapped_list.append(nk)
                setattr(self.config, attr, remapped_list)

        if self.config.virtual_strips:
            for vs in self.config.virtual_strips:
                new_segs: List[VirtualStripSegment] = []
                for seg in vs.segments:
                    nt = self._remap_exact_ref(seg.target_id, exact_map)
                    if nt is not None:
                        new_segs.append(seg.model_copy(update={"target_id": nt}))
                vs.segments = new_segs

        new_last_eff: Dict[str, EffectOverride] = {}
        for k, v in self._last_active_eff.items():
            nk = self._remap_exact_ref(k, exact_map)
            if nk is not None:
                new_last_eff[nk] = v
        self._last_active_eff = new_last_eff

    def _remap_external_exact_refs(self, exact_map: Dict[str, str]) -> None:
        """Remap fader state, 3D spatial map, sequencer tracks, and xLights rules outside `_cfg_lock`."""
        if not exact_map:
            return
        with self._fader._lock:
            for d in (self._fader._power, self._fader._power_dir, self._fader._power_hold, self._fader._slider):
                new_d: Dict[str, Any] = {}
                for k, v in d.items():
                    nk = self._remap_exact_ref(k, exact_map)
                    if nk is not None:
                        new_d[nk] = v
                d.clear()
                d.update(new_d)

        try:
            self.room_layout.remap_spatial_map(lambda k: self._remap_exact_ref(k, exact_map))
        except Exception as exc:
            logger.warning("Spatial map remap skipped during strip/zone update: %s", exc)

        for plugin in self.plugins.layout_plugins:
            try:
                plugin.on_layout_mutated(lambda k: self._remap_exact_ref(k, exact_map))
            except Exception as exc:
                logger.warning("Plugin '%s' layout remap skipped during strip/zone update: %s", getattr(plugin, "meta", None), exc)

    def upsert_controller(
        self, ctrl: ControllerConfig, allow_security_change: bool = False
    ) -> ControllerConfig:
        exact_ref_map: Dict[str, str] = {}
        with self._cfg_lock:
            found = False
            for idx, existing in enumerate(self.config.controllers):
                if existing.id == ctrl.id:
                    if not allow_security_change:
                        ctrl.security_mode = existing.security_mode
                    # Preserve per-strip and per-zone effect/transition overrides strictly by persistent ID
                    old_by_id = {s.id: s for s in existing.strips if s.id}
                    claimed_old_strip_ids = {s.id for s in ctrl.strips if s.id in old_by_id}
                    for si, s_new in enumerate(ctrl.strips):
                        s_old = old_by_id.get(s_new.id)
                        if (
                            s_old is None
                            and si < len(existing.strips)
                            and existing.strips[si].pin == s_new.pin
                            and existing.strips[si].id not in claimed_old_strip_ids
                        ):
                            s_old = existing.strips[si]
                            if s_old.id:
                                s_new.id = s_old.id
                                claimed_old_strip_ids.add(s_old.id)
                        if s_old is not None:
                            if s_new.effect is None and s_old.effect is not None:
                                s_new.effect = s_old.effect
                            if s_new.transition is None and s_old.transition is not None:
                                s_new.transition = s_old.transition
                            # Match zones strictly by persistent StripZone.id so deleting zone 0 NEVER donates its effect to zone 1!
                            old_zones_by_id = {z.id: z for z in s_old.zones if z.id}
                            for z_new in s_new.zones:
                                z_old = old_zones_by_id.get(z_new.id) if z_new.id else None
                                if z_old is not None:
                                    if z_new.effect is None and z_old.effect is not None:
                                        z_new.effect = z_old.effect
                                    if z_new.transition is None and z_old.transition is not None:
                                        z_new.transition = z_old.transition
                    # Resolve legacy scene IDs against old layout BEFORE replacing it, then atomically migrate refs
                    self._backfill_scene_identities_unlocked(self.config)
                    exact_ref_map = self._build_controller_strip_ref_map(existing, ctrl)
                    self.config.controllers[idx] = ctrl
                    if exact_ref_map:
                        self._apply_exact_ref_map_unlocked(exact_ref_map)
                    found = True
                    break
            if not found:
                self.config.controllers.append(ctrl)
            if ctrl.enabled:
                self._ctrl_prev_enabled[ctrl.id] = True
            self._sync_auto_groups_unlocked(self.config)
            self._save_config_obj(self.config)
            saved = ctrl.model_copy(deep=True)
        if exact_ref_map:
            self._remap_external_exact_refs(exact_ref_map)
        with self._preview_lock:
            self._wb_preview_overrides.pop(ctrl.id, None)
        with self._relay_wake_lock:
            self._ctrl_relay_wake_sent_mono.pop(ctrl.id, None)
        self._notify_interactive_control()
        return saved

    def set_controller_security_mode(self, controller_id: str, mode: str) -> ControllerConfig:
        sec_mode = mode if mode in VALID_SEC_MODES else "open"
        with self._cfg_lock:
            target = next((c for c in self.config.controllers if c.id == controller_id), None)
            if target is None:
                raise KeyError(f"Controller '{controller_id}' not found")
            target.security_mode = sec_mode
            self._save_config_obj(self.config)
            return target.model_copy(deep=True)

    @staticmethod
    def _virtual_strip_touches_flagged_zone(
        cfg: AppConfig, vs: VirtualStrip, flagged: set[str]
    ) -> bool:
        ctrl_by_id = {c.id: c for c in cfg.controllers}
        for seg in vs.segments:
            tid = seg.target_id
            if tid in flagged:
                return True
            if tid.startswith("strip:"):
                parts = tid.split(":")
                if len(parts) != 3:
                    continue
                ctrl = ctrl_by_id.get(parts[1])
                if ctrl is None:
                    continue
                try:
                    si = int(parts[2])
                except ValueError:
                    continue
                if si < 0 or si >= len(ctrl.strips):
                    continue
                strip = ctrl.strips[si]
                if not strip.zones:
                    continue
                base_len = int(strip.count)
                sub_s = max(0, min(base_len, int(seg.start_led))) if seg.start_led is not None else 0
                sub_e = max(sub_s, min(base_len, int(seg.stop_led))) if seg.stop_led is not None else base_len
                for zi, z in enumerate(strip.zones):
                    if f"zone:{ctrl.id}:{si}:{zi}" not in flagged:
                        continue
                    zs = max(sub_s, max(0, min(base_len, int(z.start_led))))
                    ze = min(sub_e, max(0, min(base_len, int(z.stop_led))))
                    if ze > zs:
                        return True
        return False

    def get_private_member_ids(self, cfg: AppConfig) -> set[str]:
        """Return canonical IDs of every light (strip/zone/plugin) marked private directly or via parent."""
        priv: set[str] = set()
        for ctrl in cfg.controllers:
            for si, s in enumerate(ctrl.strips):
                if s.zones:
                    for zi, z in enumerate(s.zones):
                        if ctrl.private or s.private or z.private:
                            priv.add(f"zone:{ctrl.id}:{si}:{zi}")
                    if ctrl.private or s.private or all(z.private for z in s.zones):
                        priv.add(f"strip:{ctrl.id}:{si}")
                else:
                    if ctrl.private or s.private:
                        priv.add(f"strip:{ctrl.id}:{si}")
        for plugin in self.plugins.active_plugins:
            priv.update(plugin.get_private_member_ids())
        for vs in (cfg.virtual_strips or []):
            if vs.private or self._virtual_strip_touches_flagged_zone(cfg, vs, priv):
                priv.add(f"virtual:{vs.id}")
        return priv

    def get_invisible_member_ids(self, cfg: AppConfig) -> set[str]:
        """Return canonical IDs of every light hidden completely from Guest Mode (`visibility == 'invisible'`)."""
        inv: set[str] = set()
        for ctrl in cfg.controllers:
            c_inv = ctrl.visibility == "invisible"
            for si, s in enumerate(ctrl.strips):
                s_inv = c_inv or s.visibility == "invisible"
                if s.zones:
                    for zi, z in enumerate(s.zones):
                        if s_inv or z.visibility == "invisible":
                            inv.add(f"zone:{ctrl.id}:{si}:{zi}")
                    if s_inv or all(z.visibility == "invisible" for z in s.zones):
                        inv.add(f"strip:{ctrl.id}:{si}")
                elif s_inv:
                    inv.add(f"strip:{ctrl.id}:{si}")
        for plugin in self.plugins.active_plugins:
            inv.update(plugin.get_invisible_member_ids())
        for vs in (cfg.virtual_strips or []):
            if vs.visibility == "invisible" or self._virtual_strip_touches_flagged_zone(cfg, vs, inv):
                inv.add(f"virtual:{vs.id}")
        return inv

    @staticmethod
    def is_controller_fully_private(ctrl: ControllerConfig) -> bool:
        if ctrl.private:
            return True
        active_strips = [s for s in ctrl.strips if s.enabled and s.count > 0]
        if not active_strips:
            return False
        for s in active_strips:
            if s.private:
                continue
            if s.zones:
                if any(not z.private for z in s.zones):
                    return False
            else:
                return False
        return True

    @staticmethod
    def controller_has_any_private(ctrl: ControllerConfig) -> bool:
        if ctrl.private:
            return True
        for s in ctrl.strips:
            if s.private:
                return True
            if any(z.private for z in s.zones):
                return True
        return False

    def set_controller_enabled(
        self, controller_id: str, enabled: bool, guest_mode: bool = False
    ) -> ControllerConfig:
        with self._cfg_lock:
            target = next((c for c in self.config.controllers if c.id == controller_id), None)
            if target is None:
                raise KeyError(f"Controller '{controller_id}' not found")
            if guest_mode:
                if self.is_controller_fully_private(target):
                    raise PermissionError("This light is private")
                if self.controller_has_any_private(target):
                    # Mixed public + private lights on one node: only toggle public strips/zones!
                    was_disabled = not target.enabled
                    any_on = False
                    for s in target.strips:
                        if not s.enabled or s.count <= 0:
                            continue
                        if s.private:
                            if was_disabled and enabled:
                                s.power = False
                            elif s.power:
                                any_on = True
                            continue
                        if s.zones:
                            strip_any_on = False
                            for z in s.zones:
                                if z.private:
                                    if was_disabled and enabled:
                                        z.power = False
                                else:
                                    z.power = False if (s.disabled or z.disabled) else bool(enabled)
                                if z.power:
                                    strip_any_on = True
                            s.power = strip_any_on
                            if s.power:
                                any_on = True
                        else:
                            s.power = False if s.disabled else bool(enabled)
                            if s.power:
                                any_on = True
                    target.enabled = (target.enabled and any_on) or bool(enabled)
                    rev, payload = self._next_config_payload_unlocked(self.config)
                    saved = target.model_copy(deep=True)
                    self._notify_fade_transition()
                    self._write_config_payload(rev, payload)
                    return saved
            if enabled:
                active_strips = [s for s in target.strips if s.enabled and s.count > 0]
                if active_strips and all(
                    s.disabled or (s.zones and all(z.disabled for z in s.zones))
                    for s in active_strips
                ):
                    raise ValueError("This light is disabled")
                for s in active_strips:
                    if s.disabled:
                        s.power = False
                    for z in s.zones:
                        if z.disabled:
                            z.power = False
            target.enabled = bool(enabled)
            rev, payload = self._next_config_payload_unlocked(self.config)
            saved = target.model_copy(deep=True)
        self._notify_fade_transition()
        self._write_config_payload(rev, payload)
        return saved

    def set_controller_brightness(
        self,
        controller_id: str,
        brightness: int,
        guest_mode: bool = False,
        defer_save: bool = False,
    ) -> ControllerConfig:
        bri = max(0, min(255, int(brightness)))
        with self._cfg_lock:
            target = next((c for c in self.config.controllers if c.id == controller_id), None)
            if target is None:
                raise KeyError(f"Controller '{controller_id}' not found")
            if guest_mode:
                if self.is_controller_fully_private(target):
                    raise PermissionError("This light is private")
                if self.controller_has_any_private(target):
                    for s in target.strips:
                        if not s.enabled or s.count <= 0 or s.private or s.disabled:
                            continue
                        if s.zones:
                            for z in s.zones:
                                if not z.private and not z.disabled:
                                    z.brightness = bri
                        else:
                            s.brightness = bri
                    rev, payload = self._next_config_payload_unlocked(self.config, defer_save=defer_save)
                    saved = target.model_copy(deep=True)
                    self._notify_interactive_control()
                    self._persist_config_payload(rev, payload, defer_save=defer_save)
                    return saved
            active_strips = [s for s in target.strips if s.enabled and s.count > 0]
            if active_strips and all(
                s.disabled or (s.zones and all(z.disabled for z in s.zones))
                for s in active_strips
            ):
                raise ValueError("This light is disabled")
            target.brightness = bri
            rev, payload = self._next_config_payload_unlocked(self.config, defer_save=defer_save)
            saved = target.model_copy(deep=True)
        self._notify_interactive_control()
        self._persist_config_payload(rev, payload, defer_save=defer_save)
        return saved

    def update_zone_state(
        self,
        controller_id: str,
        strip_index: int,
        zone_index: int,
        power: Optional[bool] = None,
        brightness: Optional[int] = None,
        name: Optional[str] = None,
        effect: Optional[EffectOverride] = None,
        clear_effect: bool = False,
        transition: Optional[TransitionConfig] = None,
        clear_transition: bool = False,
        private: Optional[bool] = None,
        visibility: Optional[str] = None,
        disabled: Optional[bool] = None,
        guest_mode: bool = False,
        defer_save: bool = False,
    ) -> ControllerConfig:
        with self._cfg_lock:
            target = next((c for c in self.config.controllers if c.id == controller_id), None)
            if target is None:
                raise KeyError(f"Controller '{controller_id}' not found")
            if strip_index < 0 or strip_index >= len(target.strips):
                raise IndexError(f"Strip index {strip_index} out of range")
            strip = target.strips[strip_index]
            if zone_index < 0 or zone_index >= len(strip.zones):
                raise IndexError(f"Zone index {zone_index} out of range")
            zone = strip.zones[zone_index]
            next_disabled = bool(disabled) if disabled is not None else bool(zone.disabled)
            is_locked_off = bool(strip.disabled or next_disabled)
            if is_locked_off and (power is True or brightness is not None):
                raise ValueError("This light is disabled")
            norm_eff = None
            if clear_effect or effect is not None:
                if guest_mode and not clear_effect:
                    effect = self._sanitize_guest_effect_override(effect)
                norm_eff = self._normalize_effect(effect, clear_effect)
            norm_tr = None
            if clear_transition or transition is not None:
                norm_tr = self._normalize_transition(transition, clear_transition)
            if visibility is not None or private is not None:
                apply_visibility_update(zone.model_copy(), visibility, private)

            if strip.brightness < 255:
                strip.brightness = 255
            if disabled is not None:
                zone.disabled = next_disabled
                if zone.disabled:
                    zone.power = False
            if power is not None:
                zone.power = False if is_locked_off else bool(power)
            if brightness is not None:
                zone.brightness = max(0, min(255, int(brightness)))
            if name is not None:
                zone.name = str(name).strip() or zone.name
            if clear_effect or effect is not None:
                zone.effect = norm_eff
            if clear_transition or transition is not None:
                zone.transition = norm_tr
            apply_visibility_update(zone, visibility, private)
            rev, payload = self._next_config_payload_unlocked(self.config, defer_save=defer_save)
            saved = target.model_copy(deep=True)
        if defer_save or brightness is not None or clear_effect or effect is not None:
            self._notify_interactive_control()
        elif power is not None or disabled is True:
            self._notify_fade_transition()
        self._persist_config_payload(rev, payload, defer_save=defer_save)
        return saved

    def update_strip_state(
        self,
        controller_id: str,
        strip_index: int,
        power: Optional[bool] = None,
        brightness: Optional[int] = None,
        name: Optional[str] = None,
        effect: Optional[EffectOverride] = None,
        clear_effect: bool = False,
        transition: Optional[TransitionConfig] = None,
        clear_transition: bool = False,
        private: Optional[bool] = None,
        visibility: Optional[str] = None,
        disabled: Optional[bool] = None,
        white_balance: Optional[WhiteBalanceConfig] = None,
        strip_id: Optional[str] = None,
        guest_mode: bool = False,
        defer_save: bool = False,
    ) -> ControllerConfig:
        with self._cfg_lock:
            target = next((c for c in self.config.controllers if c.id == controller_id), None)
            if target is None:
                raise KeyError(f"Controller '{controller_id}' not found")
            if strip_id:
                strip = next((s for s in target.strips if s.id == strip_id), None)
                if strip is None:
                    raise KeyError(f"Strip '{strip_id}' not found on controller '{controller_id}'")
            else:
                if strip_index < 0 or strip_index >= len(target.strips):
                    raise IndexError(f"Strip index {strip_index} out of range")
                strip = target.strips[strip_index]
            if guest_mode:
                if target.private or strip.private or (strip.zones and all(z.private for z in strip.zones)):
                    raise PermissionError("This light is private")
                if strip.zones and any(z.private for z in strip.zones):
                    # Mixed private + public zones on this GPIO: never let guest affect private or disabled zones
                    if strip.disabled and (power is True or brightness is not None):
                        raise ValueError("This light is disabled")
                    pub_zones = [z for z in strip.zones if not z.private]
                    if (power is True or brightness is not None) and pub_zones and all(z.disabled for z in pub_zones):
                        raise ValueError("This light is disabled")
                    norm_eff = None
                    if clear_effect or effect is not None:
                        if not clear_effect:
                            effect = self._sanitize_guest_effect_override(effect)
                        norm_eff = self._normalize_effect(effect, clear_effect)
                    if power is not None:
                        if power:
                            if not strip.power:
                                for z in strip.zones:
                                    if z.private or z.disabled:
                                        z.power = False
                            else:
                                for z in strip.zones:
                                    if z.disabled:
                                        z.power = False
                            strip.power = True
                        else:
                            for z in strip.zones:
                                if not z.private or z.disabled:
                                    z.power = False
                            strip.power = any(z.power and not z.disabled for z in strip.zones)
                    if brightness is not None:
                        bri = max(0, min(255, int(brightness)))
                        for z in strip.zones:
                            if not z.private and not z.disabled:
                                z.brightness = bri
                    if clear_effect or effect is not None:
                        for z in strip.zones:
                            if not z.private:
                                z.effect = norm_eff.model_copy(deep=True) if norm_eff else None
                    rev, payload = self._next_config_payload_unlocked(self.config, defer_save=defer_save)
                    saved = target.model_copy(deep=True)
                    if defer_save or brightness is not None or clear_effect or effect is not None:
                        self._notify_interactive_control()
                    elif power is not None:
                        self._idle_wake.set()
                    self._persist_config_payload(rev, payload, defer_save=defer_save)
                    return saved
            next_disabled = bool(disabled) if (disabled is not None and not guest_mode) else bool(strip.disabled)
            if next_disabled and (power is True or brightness is not None):
                raise ValueError("This light is disabled")
            norm_eff = None
            if clear_effect or effect is not None:
                if guest_mode and not clear_effect:
                    effect = self._sanitize_guest_effect_override(effect)
                norm_eff = self._normalize_effect(effect, clear_effect)
            norm_tr = None
            if clear_transition or transition is not None:
                norm_tr = self._normalize_transition(transition, clear_transition)
            if visibility is not None or private is not None:
                apply_visibility_update(strip.model_copy(), visibility, private)

            if disabled is not None and not guest_mode:
                strip.disabled = next_disabled
                if strip.disabled:
                    strip.power = False
                    for z in strip.zones:
                        z.power = False
            if power is not None:
                strip.power = False if strip.disabled else bool(power)
            if brightness is not None:
                bri = max(0, min(255, int(brightness)))
                if strip.zones:
                    strip.brightness = 255
                    for z in strip.zones:
                        if not z.disabled:
                            z.brightness = bri
                else:
                    strip.brightness = bri
            if name is not None:
                strip.name = str(name).strip()
            if clear_effect or effect is not None:
                strip.effect = norm_eff
            if clear_transition or transition is not None:
                strip.transition = norm_tr
            apply_visibility_update(strip, visibility, private)
            if white_balance is not None and not guest_mode:
                strip.white_balance = white_balance.model_copy(deep=True)
            rev, payload = self._next_config_payload_unlocked(self.config, defer_save=defer_save)
            saved = target.model_copy(deep=True)
        if defer_save or brightness is not None or clear_effect or effect is not None or white_balance is not None:
            self._notify_interactive_control()
        elif power is not None or disabled is True:
            self._notify_fade_transition()
        self._persist_config_payload(rev, payload, defer_save=defer_save)
        return saved

    # ------------------------------------------------------------------
    # Light Groups, Automatic Light-Type Groups & Per-Light Overrides
    # ------------------------------------------------------------------
    def _compute_desired_auto_groups(self, cfg: AppConfig) -> List[Tuple[str, str, str, List[str]]]:
        """Return streamlined, non-overlapping human-readable automatic light-type groups:
        [(auto_type, stable_id, default_name, members)]."""
        desired: List[Tuple[str, str, str, List[str]]] = []

        led_all: List[str] = []
        by_family: Dict[str, Tuple[str, List[str]]] = {}
        for ctrl in cfg.controllers:
            for si, s in enumerate(ctrl.strips):
                if not s.enabled or s.count <= 0:
                    continue
                stype = (s.strip_type or "ws281x").strip() or "ws281x"
                fam_key, fam_label = AUTO_STRIP_FAMILY_BY_TYPE.get(
                    stype, ("rgb", AUTO_STRIP_TYPE_GROUP_NAMES.get(stype, "RGB Strips"))
                )
                if s.zones:
                    mids = [f"zone:{ctrl.id}:{si}:{zi}" for zi in range(len(s.zones))]
                else:
                    mids = [f"strip:{ctrl.id}:{si}"]
                led_all.extend(mids)
                if fam_key not in by_family:
                    by_family[fam_key] = (fam_label, [])
                by_family[fam_key][1].extend(mids)

        if led_all:
            if len(by_family) == 1:
                desired.append(("led_all", "auto_led_all", "LED Strips", led_all))
            else:
                fam_order = ("rgbw", "rgb", "white")
                ordered_keys = [k for k in fam_order if k in by_family] + [
                    k for k in by_family if k not in fam_order
                ]
                for fam_key in ordered_keys:
                    fam_label, fam_members = by_family[fam_key]
                    desired.append(
                        (f"strip_family:{fam_key}", f"auto_strip_{fam_key}", fam_label, fam_members)
                    )

        for plugin in self.plugins.active_plugins:
            desired.extend(plugin.get_auto_group_specs())

        return desired

    def _sync_auto_groups_unlocked(
        self,
        cfg: AppConfig,
        restore_dismissed: bool = False,
        restore_types: Optional[List[str]] = None,
        reset_names: bool = False,
    ) -> Dict[str, Any]:
        """Synchronize automatic light-type groups in-place on `cfg` (caller holds _cfg_lock)."""
        changed = False
        if not cfg.auto_groups_initialized:
            cfg.auto_groups_initialized = True
            changed = True

        if restore_dismissed:
            if restore_types is None:
                if cfg.dismissed_auto_groups:
                    cfg.dismissed_auto_groups = []
                    changed = True
            else:
                rset = {str(t).strip() for t in restore_types if str(t).strip()}
                new_dis = [t for t in cfg.dismissed_auto_groups if t not in rset]
                if len(new_dis) != len(cfg.dismissed_auto_groups):
                    cfg.dismissed_auto_groups = new_dis
                    changed = True

        dismissed = set(cfg.dismissed_auto_groups)
        desired = self._compute_desired_auto_groups(cfg)
        desired_types = {at for at, _, _, _ in desired}

        manual_groups: List[LightGroup] = []
        existing_auto: Dict[str, LightGroup] = {}
        for g in cfg.groups:
            if not g.auto_type:
                manual_groups.append(g)
            elif g.auto_type not in existing_auto:
                existing_auto[g.auto_type] = g
            else:
                changed = True

        used_ids = {g.id for g in manual_groups}
        created: List[str] = []
        updated: List[str] = []
        removed: List[str] = []

        for at in list(existing_auto.keys()):
            if at not in desired_types or at in dismissed:
                removed.append(at)
                changed = True

        next_auto: List[LightGroup] = []
        for at, stable_id, default_name, members in desired:
            if at in dismissed:
                continue
            existing = existing_auto.get(at)
            if existing is not None:
                g_changed = False
                if existing.members != members:
                    existing.members = list(members)
                    g_changed = True
                if reset_names and existing.name != default_name:
                    existing.name = default_name
                    g_changed = True
                elif at == "kasa_all" and existing.name == "Kasa Lights & Plugs":
                    existing.name = default_name
                    g_changed = True
                if g_changed:
                    updated.append(at)
                    changed = True
                used_ids.add(existing.id)
                next_auto.append(existing)
            else:
                gid = stable_id if stable_id not in used_ids else f"{stable_id}_{uuid.uuid4().hex[:4]}"
                used_ids.add(gid)
                next_auto.append(
                    LightGroup(
                        id=gid,
                        name=default_name,
                        members=list(members),
                        power=True,
                        brightness=255,
                        auto_type=at,
                    )
                )
                created.append(at)
                changed = True

        new_groups = manual_groups + next_auto
        if [g.id for g in new_groups] != [g.id for g in cfg.groups]:
            changed = True
        cfg.groups = new_groups
        if self._normalize_group_hierarchy_unlocked(cfg):
            changed = True
        if not cfg.home_lights_initialized:
            all_light_ids = self._collect_all_light_ids_unlocked(cfg)
            if all_light_ids:
                has_manual = any(not g.auto_type for g in cfg.groups)
                if not has_manual and not cfg.home_lights:
                    cfg.home_lights = list(all_light_ids)
                cfg.home_lights_initialized = True
                changed = True
        if cfg.home_order:
            prev_ho = list(cfg.home_order)
            self._normalize_home_order_unlocked(cfg)
            if cfg.home_order != prev_ho:
                changed = True
        return {
            "changed": changed,
            "created": created,
            "updated": updated,
            "removed": removed,
        }

    def _build_auto_groups_summary_unlocked(self, cfg: AppConfig) -> Dict[str, Any]:
        desired = self._compute_desired_auto_groups(cfg)
        dismissed_set = set(cfg.dismissed_auto_groups)
        active_by_type = {g.auto_type: g for g in cfg.groups if g.auto_type}

        active: List[Dict[str, Any]] = []
        dismissed: List[Dict[str, Any]] = []
        for at, _sid, default_name, members in desired:
            if at in active_by_type:
                g = active_by_type[at]
                active.append(
                    {
                        "id": g.id,
                        "auto_type": at,
                        "name": g.name,
                        "default_name": default_name,
                        "member_count": len(g.members),
                        "private": bool(g.private),
                    }
                )
            elif at in dismissed_set:
                dismissed.append(
                    {
                        "auto_type": at,
                        "name": default_name,
                        "member_count": len(members),
                    }
                )

        return {
            "active": active,
            "dismissed": dismissed,
            "total_available": len(desired),
            "active_count": len(active),
            "dismissed_count": len(dismissed),
        }

    def get_auto_groups_summary(self) -> Dict[str, Any]:
        with self._cfg_lock:
            return self._build_auto_groups_summary_unlocked(self.config)

    def regenerate_auto_groups(
        self,
        restore_deleted: bool = True,
        auto_types: Optional[List[str]] = None,
        reset_names: bool = False,
    ) -> Dict[str, Any]:
        with self._cfg_lock:
            res = self._sync_auto_groups_unlocked(
                self.config,
                restore_dismissed=restore_deleted,
                restore_types=auto_types,
                reset_names=reset_names,
            )
            if res["changed"]:
                self._save_config_obj(self.config)
            summary = self._build_auto_groups_summary_unlocked(self.config)
            groups_dump = [g.model_dump() for g in self.config.groups]
        return {
            "ok": True,
            **res,
            **summary,
            "groups": groups_dump,
        }

    def delete_all_auto_groups(self) -> Dict[str, Any]:
        with self._cfg_lock:
            desired = self._compute_desired_auto_groups(self.config)
            deleted = 0
            dismissed = list(self.config.dismissed_auto_groups)
            dismissed_set = set(dismissed)
            kept: List[LightGroup] = []
            for g in self.config.groups:
                if g.auto_type:
                    deleted += 1
                    if g.auto_type not in dismissed_set:
                        dismissed.append(g.auto_type)
                        dismissed_set.add(g.auto_type)
                else:
                    kept.append(g)
            for at, _, _, _ in desired:
                if at not in dismissed_set:
                    dismissed.append(at)
                    dismissed_set.add(at)
            changed = deleted > 0 or len(dismissed) != len(self.config.dismissed_auto_groups)
            deleted_ids = {g.id for g in self.config.groups if g.auto_type}
            if deleted_ids:
                for g in kept:
                    if (g.parent_id or "") in deleted_ids:
                        g.parent_id = ""
                        changed = True
            self.config.groups = kept
            self.config.dismissed_auto_groups = dismissed
            if changed:
                self._save_config_obj(self.config)
            summary = self._build_auto_groups_summary_unlocked(self.config)
            groups_dump = [g.model_dump() for g in self.config.groups]
        return {
            "ok": True,
            "deleted_count": deleted,
            **summary,
            "groups": groups_dump,
        }

    @staticmethod
    def _group_descendant_ids_unlocked(groups: List[LightGroup], root_id: str) -> List[str]:
        children_by_parent: Dict[str, List[str]] = {}
        for g in groups:
            pid = (g.parent_id or "").strip()
            if pid:
                children_by_parent.setdefault(pid, []).append(g.id)
        out: List[str] = []
        seen = {root_id}
        queue = list(children_by_parent.get(root_id, ()))
        while queue:
            cid = queue.pop(0)
            if cid in seen:
                continue
            seen.add(cid)
            out.append(cid)
            queue.extend(children_by_parent.get(cid, ()))
        return out

    @staticmethod
    def _group_subtree_height_unlocked(groups: List[LightGroup], root_id: str) -> int:
        children_by_parent: Dict[str, List[str]] = {}
        for g in groups:
            pid = (g.parent_id or "").strip()
            if pid:
                children_by_parent.setdefault(pid, []).append(g.id)
        best = 0
        seen = {root_id}
        stack = [(root_id, 0)]
        while stack:
            nid, h = stack.pop()
            if h > best:
                best = h
            for cid in children_by_parent.get(nid, ()):
                if cid not in seen:
                    seen.add(cid)
                    stack.append((cid, h + 1))
        return best

    @staticmethod
    def _prune_descendant_members_unlocked(groups: List[LightGroup], root_id: str) -> List[Dict[str, Any]]:
        by_id = {g.id: g for g in groups}
        children_by_parent: Dict[str, List[str]] = {}
        for g in groups:
            pid = (g.parent_id or "").strip()
            if pid:
                children_by_parent.setdefault(pid, []).append(g.id)
        pruned: List[Dict[str, Any]] = []
        seen = {root_id}
        queue = [root_id]
        while queue:
            pid = queue.pop(0)
            parent = by_id.get(pid)
            if parent is None:
                continue
            allowed = set(parent.members)
            for cid in children_by_parent.get(pid, ()):
                if cid in seen:
                    continue
                seen.add(cid)
                child = by_id.get(cid)
                if child is None:
                    continue
                removed = [m for m in child.members if m not in allowed]
                if removed:
                    child.members = [m for m in child.members if m in allowed]
                    pruned.append({"id": child.id, "name": child.name, "removed": removed})
                queue.append(cid)
        return pruned

    @classmethod
    def _normalize_group_hierarchy_unlocked(cls, cfg: AppConfig) -> bool:
        """Ensure parent_id links are acyclic, within MAX_GROUP_NESTING_DEPTH, and subsets of parents."""
        changed = False
        by_id = {g.id: g for g in cfg.groups if g.id}
        for g in cfg.groups:
            pid = (g.parent_id or "").strip()
            if pid != g.parent_id:
                g.parent_id = pid
                changed = True
            if not pid:
                continue
            if pid == g.id or pid not in by_id:
                g.parent_id = ""
                changed = True
                continue
            # Cycle & depth check
            seen = {g.id}
            cur = pid
            depth = 0
            bad = False
            while cur and cur in by_id:
                if cur in seen:
                    bad = True
                    break
                seen.add(cur)
                depth += 1
                if depth >= MAX_GROUP_NESTING_DEPTH:
                    bad = True
                    break
                cur = (by_id[cur].parent_id or "").strip()
            if bad:
                g.parent_id = ""
                changed = True
        depths = compute_group_depths(cfg.groups)
        for g in sorted(cfg.groups, key=lambda grp: depths.get(grp.id, 0)):
            if g.parent_id and g.parent_id in by_id:
                allowed = set(by_id[g.parent_id].members)
                filtered = [m for m in g.members if m in allowed]
                if len(filtered) != len(g.members):
                    g.members = filtered
                    changed = True
        return changed

    def get_private_group_ids(
        self, cfg: AppConfig, priv_member_ids: Optional[set[str]] = None
    ) -> set[str]:
        """Return group IDs hidden from Guest Mode (private flag, all-private members, or hidden ancestor)."""
        priv_ids = self.get_private_member_ids(cfg) if priv_member_ids is None else priv_member_ids
        by_id = {g.id: g for g in cfg.groups if g.id}
        base_hidden = {
            g.id
            for g in cfg.groups
            if g.private or (g.members and all(m in priv_ids for m in g.members))
        }
        hidden = set(base_hidden)
        for g in cfg.groups:
            if g.id in hidden:
                continue
            seen = {g.id}
            cur = (g.parent_id or "").strip()
            while cur and cur in by_id and cur not in seen:
                if cur in base_hidden:
                    hidden.add(g.id)
                    break
                seen.add(cur)
                cur = (by_id[cur].parent_id or "").strip()
        return hidden

    def get_invisible_group_ids(
        self, cfg: AppConfig, inv_member_ids: Optional[set[str]] = None
    ) -> set[str]:
        """Return group IDs completely hidden from Guest Mode (invisible flag, all-invisible members, or invisible ancestor)."""
        inv_ids = self.get_invisible_member_ids(cfg) if inv_member_ids is None else inv_member_ids
        by_id = {g.id: g for g in cfg.groups if g.id}
        base_hidden = {
            g.id
            for g in cfg.groups
            if g.visibility == "invisible" or (g.members and all(m in inv_ids for m in g.members))
        }
        hidden = set(base_hidden)
        for g in cfg.groups:
            if g.id in hidden:
                continue
            seen = {g.id}
            cur = (g.parent_id or "").strip()
            while cur and cur in by_id and cur not in seen:
                if cur in base_hidden:
                    hidden.add(g.id)
                    break
                seen.add(cur)
                cur = (by_id[cur].parent_id or "").strip()
        return hidden

    def _expand_group_ancestors_unlocked(
        self,
        by_id: Dict[str, LightGroup],
        start_parent_id: str,
        group_id: str,
        outside: List[str],
    ) -> List[str]:
        """Add `outside` member IDs to `start_parent_id` and its ancestors so subset invariant holds."""
        expanded: List[str] = []
        anc_cur = start_parent_id
        anc_seen = {group_id}
        while anc_cur and anc_cur in by_id and anc_cur not in anc_seen:
            anc_seen.add(anc_cur)
            anc = by_id[anc_cur]
            anc_set = set(anc.members)
            added_any = False
            for m in outside:
                if m not in anc_set:
                    anc.members.append(m)
                    anc_set.add(m)
                    added_any = True
            if added_any:
                expanded.append(anc.id)
                if anc.auto_type:
                    if anc.auto_type not in self.config.dismissed_auto_groups:
                        self.config.dismissed_auto_groups.append(anc.auto_type)
                    anc.auto_type = ""
            anc_cur = (anc.parent_id or "").strip()
        return expanded

    @staticmethod
    def _flatten_groups_preorder(groups: List[LightGroup]) -> List[LightGroup]:
        """Return `groups` in DFS pre-order while preserving exact sibling order at every level."""
        by_id = {g.id: g for g in groups if g.id}
        kids: Dict[str, List[LightGroup]] = {}
        roots: List[LightGroup] = []
        for g in groups:
            pid = (g.parent_id or "").strip()
            if pid and pid in by_id and pid != g.id:
                kids.setdefault(pid, []).append(g)
            else:
                roots.append(g)
        out: List[LightGroup] = []
        seen: set[str] = set()

        def _walk(node: LightGroup) -> None:
            if node.id in seen:
                return
            seen.add(node.id)
            out.append(node)
            for ch in kids.get(node.id, ()):
                _walk(ch)

        for r in roots:
            _walk(r)
        for g in groups:
            if g.id not in seen:
                out.append(g)
        return out

    def upsert_group_detailed(
        self, group: LightGroup, expand_ancestors: bool = False
    ) -> Tuple[LightGroup, List[Dict[str, Any]]]:
        group.name = (group.name or "").strip() or "Group"
        group.description = (group.description or "").strip()[:280]
        group.icon = re.sub(r"[^a-z0-9_]", "", (group.icon or "").strip().lower())[:32]
        group.parent_id = (group.parent_id or "").strip()
        seen = set()
        deduped: List[str] = []
        for m in group.members:
            if m and m not in seen:
                seen.add(m)
                deduped.append(m)
        group.members = deduped
        group.effect = self._normalize_effect(group.effect)
        group.transition = self._normalize_transition(group.transition)
        with self._cfg_lock:
            by_id = {g.id: g for g in self.config.groups}
            existing_idx = next((i for i, g in enumerate(self.config.groups) if g.id == group.id), None)
            existing = self.config.groups[existing_idx] if existing_idx is not None else None

            if group.parent_id:
                if group.parent_id == group.id:
                    raise ValueError("A group cannot be its own parent")
                parent = by_id.get(group.parent_id)
                if parent is None:
                    raise ValueError("Selected parent group does not exist")
                if existing is not None:
                    desc_set = set(self._group_descendant_ids_unlocked(self.config.groups, group.id))
                    if group.parent_id in desc_set:
                        raise ValueError("Cannot move a group inside one of its own sub-groups")
                depths = compute_group_depths(self.config.groups)
                parent_depth = depths.get(parent.id, 0)
                sub_h = self._group_subtree_height_unlocked(self.config.groups, group.id) if existing is not None else 0
                if parent_depth + 1 + sub_h >= MAX_GROUP_NESTING_DEPTH:
                    raise ValueError(f"Maximum group nesting depth is {MAX_GROUP_NESTING_DEPTH} levels")
                parent_set = set(parent.members)
                outside = [m for m in group.members if m not in parent_set]
                if outside:
                    if expand_ancestors:
                        self._expand_group_ancestors_unlocked(by_id, group.parent_id, group.id, outside)
                    else:
                        raise ValueError(
                            f"Sub-group lights must be a subset of '{parent.name}' ({len(outside)} light(s) not in parent)"
                        )

            pruned: List[Dict[str, Any]] = []
            if existing is not None and existing_idx is not None:
                if existing.auto_type:
                    if set(group.members) == set(existing.members) and group.parent_id == (existing.parent_id or ""):
                        group.auto_type = existing.auto_type
                    else:
                        group.auto_type = ""
                        if existing.auto_type not in self.config.dismissed_auto_groups:
                            self.config.dismissed_auto_groups.append(existing.auto_type)
                else:
                    group.auto_type = ""
                self.config.groups[existing_idx] = group
                pruned = self._prune_descendant_members_unlocked(self.config.groups, group.id)
                if self.config.home_order:
                    self._normalize_home_order_unlocked(self.config)
                self._save_config_obj(self.config)
                return group.model_copy(deep=True), pruned

            group.auto_type = ""
            insert_idx = next(
                (i for i, g in enumerate(self.config.groups) if g.auto_type),
                len(self.config.groups),
            )
            self.config.groups.insert(insert_idx, group)
            if self.config.home_order:
                self._normalize_home_order_unlocked(self.config)
            self._save_config_obj(self.config)
            return group.model_copy(deep=True), pruned

    def upsert_group(self, group: LightGroup) -> LightGroup:
        saved, _ = self.upsert_group_detailed(group)
        return saved

    def _collect_all_light_ids_unlocked(self, cfg: AppConfig) -> List[str]:
        """Return canonical ordered light IDs across all enabled LED strips/zones and active plugins."""
        out: List[str] = []
        seen = set()
        for ctrl in cfg.controllers:
            for si, s in enumerate(ctrl.strips):
                if not s.enabled or s.count <= 0:
                    continue
                if s.zones:
                    for zi in range(len(s.zones)):
                        mid = f"zone:{ctrl.id}:{si}:{zi}"
                        if mid not in seen:
                            seen.add(mid)
                            out.append(mid)
                else:
                    mid = f"strip:{ctrl.id}:{si}"
                    if mid not in seen:
                        seen.add(mid)
                        out.append(mid)
        for plugin in self.plugins.active_plugins:
            for _, _, _, members in plugin.get_auto_group_specs():
                for mid in members:
                    if mid and mid not in seen:
                        seen.add(mid)
                        out.append(mid)
        for vs in (cfg.virtual_strips or []):
            mid = f"virtual:{vs.id}"
            if vs.id and mid not in seen:
                seen.add(mid)
                out.append(mid)
        return out

    @staticmethod
    def _normalize_home_order_unlocked(cfg: AppConfig, persist_if_empty: bool = False) -> List[str]:
        """Normalize top-level Home order across root groups ('group:<id>') and `home_lights`."""
        root_gids = [g.id for g in cfg.groups if g.id and not (g.parent_id or "").strip()]
        root_keys = [f"group:{gid}" for gid in root_gids]
        hl_dedup: List[str] = []
        hl_seen = set()
        for lid in cfg.home_lights or []:
            s = str(lid or "").strip()
            if s and s not in hl_seen:
                hl_seen.add(s)
                hl_dedup.append(s)
        if hl_dedup != list(cfg.home_lights or []):
            cfg.home_lights = hl_dedup
        valid = set(root_keys) | hl_seen
        out: List[str] = []
        seen = set()
        for k in cfg.home_order or []:
            if k in valid and k not in seen:
                seen.add(k)
                out.append(k)
        for k in root_keys:
            if k not in seen:
                seen.add(k)
                out.append(k)
        for k in hl_dedup:
            if k not in seen:
                seen.add(k)
                out.append(k)
        if persist_if_empty or cfg.home_order:
            cfg.home_order = out
        return out

    @staticmethod
    def _group_direct_members(grp: LightGroup, children_by_parent: Dict[str, List[LightGroup]]) -> List[str]:
        child_members = {m for c in children_by_parent.get(grp.id, []) for m in c.members}
        return [m for m in grp.members if m not in child_members]

    @staticmethod
    def _insert_direct_member_unlocked(
        grp: LightGroup,
        children_by_parent: Dict[str, List[LightGroup]],
        light_id: str,
        target_index: int,
    ) -> None:
        child_members = {m for c in children_by_parent.get(grp.id, []) for m in c.members}
        members = [m for m in grp.members if m != light_id]
        direct_pos = [i for i, m in enumerate(members) if m not in child_members]
        if target_index < 0 or target_index >= len(direct_pos):
            ins = (direct_pos[-1] + 1) if direct_pos else len(members)
        else:
            ins = direct_pos[int(target_index)]
        members.insert(ins, light_id)
        grp.members = members

    def _convert_auto_group_to_manual_unlocked(self, grp: LightGroup) -> None:
        if grp.auto_type:
            if grp.auto_type not in self.config.dismissed_auto_groups:
                self.config.dismissed_auto_groups.append(grp.auto_type)
            grp.auto_type = ""

    def move_group(
        self,
        group_id: str,
        parent_id: str = "",
        target_index: int = -1,
        expand_ancestors: bool = False,
        target_home_index: Optional[int] = None,
    ) -> Tuple[List[LightGroup], List[str]]:
        """Atomically reorder and/or reparent a group (and its nested subtree)."""
        gid = (group_id or "").strip()
        pid = (parent_id or "").strip()
        if not gid:
            raise ValueError("Group ID is required")
        with self._cfg_lock:
            by_id = {g.id: g for g in self.config.groups if g.id}
            grp = by_id.get(gid)
            if grp is None:
                raise ValueError("Group not found")
            old_parent_id = (grp.parent_id or "").strip()
            old_order = [g.id for g in self.config.groups]
            old_home_order = list(self.config.home_order)
            expanded: List[str] = []

            if pid:
                if pid == gid:
                    raise ValueError("A group cannot be its own parent")
                parent = by_id.get(pid)
                if parent is None:
                    raise ValueError("Selected parent group does not exist")
                desc_set = set(self._group_descendant_ids_unlocked(self.config.groups, gid))
                if pid in desc_set:
                    raise ValueError("Cannot move a group inside one of its own sub-groups")
                depths = compute_group_depths(self.config.groups)
                parent_depth = depths.get(parent.id, 0)
                sub_h = self._group_subtree_height_unlocked(self.config.groups, gid)
                if parent_depth + 1 + sub_h >= MAX_GROUP_NESTING_DEPTH:
                    raise ValueError(f"Maximum group nesting depth is {MAX_GROUP_NESTING_DEPTH} levels")
                parent_set = set(parent.members)
                outside = [m for m in grp.members if m not in parent_set]
                if outside:
                    if expand_ancestors:
                        expanded = self._expand_group_ancestors_unlocked(by_id, pid, gid, outside)
                    else:
                        raise ValueError(
                            f"Sub-group lights must be a subset of '{parent.name}' ({len(outside)} light(s) not in parent)"
                        )

            grp.parent_id = pid
            if grp.auto_type and pid != old_parent_id:
                self._convert_auto_group_to_manual_unlocked(grp)

            remaining = [g for g in self.config.groups if g.id != gid]
            sib_positions = [i for i, g in enumerate(remaining) if (g.parent_id or "").strip() == pid]
            if target_index < 0 or target_index >= len(sib_positions):
                ins = (sib_positions[-1] + 1) if sib_positions else len(remaining)
            else:
                ins = sib_positions[int(target_index)]
            remaining.insert(ins, grp)
            reordered = self._flatten_groups_preorder(remaining)
            self.config.groups = reordered

            gkey = f"group:{gid}"
            if pid == "" and target_home_index is not None:
                ho = self._normalize_home_order_unlocked(self.config, persist_if_empty=True)
                ho = [k for k in ho if k != gkey]
                h_idx = len(ho) if (target_home_index < 0 or target_home_index >= len(ho)) else max(0, int(target_home_index))
                ho.insert(h_idx, gkey)
                self.config.home_order = ho
                # Keep root order in `config.groups` consistent with `home_order`
                root_rank = {k[6:]: i for i, k in enumerate(ho) if k.startswith("group:")}
                roots_sorted = sorted(
                    [g for g in self.config.groups if not (g.parent_id or "").strip()],
                    key=lambda g: root_rank.get(g.id, 999999),
                )
                non_roots = [g for g in self.config.groups if (g.parent_id or "").strip()]
                self.config.groups = self._flatten_groups_preorder(roots_sorted + non_roots)
            elif self.config.home_order or (pid == "" and self.config.home_lights):
                if pid == "":
                    ho = self._normalize_home_order_unlocked(self.config, persist_if_empty=bool(self.config.home_order))
                    if self.config.home_order:
                        ho_wo = [k for k in ho if k != gkey]
                        root_pos = [i for i, k in enumerate(ho_wo) if k.startswith("group:")]
                        if target_index < 0 or target_index >= len(root_pos):
                            h_ins = (root_pos[-1] + 1) if root_pos else len(ho_wo)
                        else:
                            h_ins = root_pos[int(target_index)]
                        ho_wo.insert(h_ins, gkey)
                        self.config.home_order = ho_wo
                elif self.config.home_order:
                    self._normalize_home_order_unlocked(self.config)

            new_order = [g.id for g in self.config.groups]
            if pid != old_parent_id or new_order != old_order or self.config.home_order != old_home_order or expanded:
                self._save_config_obj(self.config)
            return [g.model_copy(deep=True) for g in self.config.groups], expanded

    def move_light(
        self,
        light_id: str,
        source_group_id: str = "",
        target_group_id: str = "",
        target_index: int = -1,
        copy: bool = False,
    ) -> Tuple[List[LightGroup], List[str], List[str], List[str]]:
        """Atomically reorder or move an individual light between groups and/or the top-level Home list."""
        lid = (light_id or "").strip()
        if not lid or len(lid) > 128 or not lid.startswith(("strip:", "zone:", "hue:", "kasa:")):
            raise ValueError("Invalid light_id")
        src_id = (source_group_id or "").strip()
        dst_id = (target_group_id or "").strip()
        with self._cfg_lock:
            by_id = {g.id: g for g in self.config.groups if g.id}
            src = by_id.get(src_id) if src_id else None
            dst = by_id.get(dst_id) if dst_id else None
            if src_id and src is None:
                raise ValueError("Source group not found")
            if dst_id and dst is None:
                raise ValueError("Target group not found")

            children_by_parent: Dict[str, List[LightGroup]] = {}
            for g in self.config.groups:
                p = (g.parent_id or "").strip()
                if p and p in by_id:
                    children_by_parent.setdefault(p, []).append(g)

            def _ancestors_of(gid: str) -> List[str]:
                res: List[str] = []
                cur = (by_id[gid].parent_id or "").strip() if gid in by_id else ""
                seen = {gid}
                while cur and cur in by_id and cur not in seen:
                    seen.add(cur)
                    res.append(cur)
                    cur = (by_id[cur].parent_id or "").strip()
                return res

            expanded: List[str] = []

            # Case 1: Reorder within top-level Home list
            if not src_id and not dst_id:
                hl = list(self.config.home_lights or [])
                if lid not in hl:
                    hl.append(lid)
                    self.config.home_lights = hl
                ho = self._normalize_home_order_unlocked(self.config, persist_if_empty=True)
                ho = [k for k in ho if k != lid]
                ins = len(ho) if (target_index < 0 or target_index >= len(ho)) else max(0, int(target_index))
                ho.insert(ins, lid)
                self.config.home_order = ho
                self.config.home_lights = [k for k in ho if not k.startswith("group:")]
                self.config.home_lights_initialized = True
                self._save_config_obj(self.config)
                return (
                    [g.model_copy(deep=True) for g in self.config.groups],
                    list(self.config.home_lights),
                    list(self.config.home_order),
                    expanded,
                )

            # Case 2: Reorder within the same group
            if src is not None and dst is not None and src.id == dst.id:
                if lid in src.members:
                    self._insert_direct_member_unlocked(src, children_by_parent, lid, target_index)
                    self._save_config_obj(self.config)
                return (
                    [g.model_copy(deep=True) for g in self.config.groups],
                    list(self.config.home_lights),
                    list(self.config.home_order),
                    expanded,
                )

            # Case 3/4/5: Moving across containers
            dst_anc_set = ({dst.id} | set(_ancestors_of(dst.id))) if dst is not None else set()
            src_anc_list = _ancestors_of(src.id) if src is not None else []
            dst_is_desc_of_src = src is not None and dst is not None and src.id in set(_ancestors_of(dst.id))

            # Remove from source unless copying or moving down into a descendant of source
            if not copy:
                if src is None:
                    if lid in (self.config.home_lights or []):
                        self.config.home_lights = [x for x in self.config.home_lights if x != lid]
                        self.config.home_lights_initialized = True
                elif not dst_is_desc_of_src:
                    if lid in src.members:
                        self._convert_auto_group_to_manual_unlocked(src)
                        src.members = [m for m in src.members if m != lid]
                        self._prune_descendant_members_unlocked(self.config.groups, src.id)
                    # Clean up ancestors of src that are not required by dst or any other child branch
                    for anc_id in src_anc_list:
                        if anc_id in dst_anc_set:
                            break
                        anc = by_id[anc_id]
                        if lid not in anc.members:
                            continue
                        still_needed = any(
                            lid in c.members for c in children_by_parent.get(anc_id, [])
                        )
                        if not still_needed:
                            self._convert_auto_group_to_manual_unlocked(anc)
                            anc.members = [m for m in anc.members if m != lid]

            # Add to target container
            if dst is None:
                hl = list(self.config.home_lights or [])
                if lid not in hl:
                    hl.append(lid)
                    self.config.home_lights = hl
                self.config.home_lights_initialized = True
                ho = self._normalize_home_order_unlocked(self.config, persist_if_empty=True)
                ho = [k for k in ho if k != lid]
                ins = len(ho) if (target_index < 0 or target_index >= len(ho)) else max(0, int(target_index))
                ho.insert(ins, lid)
                self.config.home_order = ho
                self.config.home_lights = [k for k in ho if not k.startswith("group:")]
            else:
                was_member = lid in dst.members
                self._insert_direct_member_unlocked(dst, children_by_parent, lid, target_index)
                if not was_member:
                    self._convert_auto_group_to_manual_unlocked(dst)
                # Ensure all ancestors of dst include lid (subset invariant)
                if (dst.parent_id or "").strip():
                    expanded = self._expand_group_ancestors_unlocked(by_id, (dst.parent_id or "").strip(), dst.id, [lid])
                if self.config.home_order:
                    self._normalize_home_order_unlocked(self.config)

            self._save_config_obj(self.config)
            return (
                [g.model_copy(deep=True) for g in self.config.groups],
                list(self.config.home_lights),
                list(self.config.home_order),
                expanded,
            )

    def update_home_lights(
        self, action: str = "set", light_ids: Optional[List[str]] = None
    ) -> Tuple[List[str], List[str], bool]:
        """Manage standalone top-level lights displayed in the Home Groups grid."""
        act = (action or "set").strip().lower()
        clean_ids: List[str] = []
        seen = set()
        for raw in light_ids or []:
            lid = str(raw or "").strip()
            if lid and len(lid) <= 128 and lid.startswith(("strip:", "zone:", "hue:", "kasa:")) and lid not in seen:
                seen.add(lid)
                clean_ids.append(lid)
        with self._cfg_lock:
            cur = list(self.config.home_lights or [])
            if act == "set":
                self.config.home_lights = clean_ids
                self.config.home_lights_initialized = True
            elif act == "add":
                cur_set = set(cur)
                for lid in clean_ids:
                    if lid not in cur_set:
                        cur.append(lid)
                        cur_set.add(lid)
                self.config.home_lights = cur
                self.config.home_lights_initialized = True
            elif act == "remove":
                rem = set(clean_ids)
                self.config.home_lights = [x for x in cur if x not in rem]
                self.config.home_lights_initialized = True
            elif act == "populate_all":
                self.config.home_lights = self._collect_all_light_ids_unlocked(self.config)
                self.config.home_lights_initialized = True
            elif act == "populate_ungrouped":
                grouped = {m for g in self.config.groups for m in g.members}
                cur_set = set(cur)
                for lid in self._collect_all_light_ids_unlocked(self.config):
                    if lid not in grouped and lid not in cur_set:
                        cur.append(lid)
                        cur_set.add(lid)
                self.config.home_lights = cur
                self.config.home_lights_initialized = True
            elif act == "clear":
                self.config.home_lights = []
                self.config.home_lights_initialized = True
            elif act == "reset":
                all_ids = self._collect_all_light_ids_unlocked(self.config)
                self.config.home_lights = list(all_ids)
                self.config.home_order = []
                self.config.home_lights_initialized = bool(all_ids)
            else:
                raise ValueError(f"Unsupported action '{action}'")
            if self.config.home_order:
                self._normalize_home_order_unlocked(self.config)
            self._save_config_obj(self.config)
            return list(self.config.home_lights), list(self.config.home_order), bool(self.config.home_lights_initialized)

    def update_light_icon(self, light_id: str, icon: str) -> Dict[str, str]:
        """Set or clear a custom icon identifier for an individual light (admin-only)."""
        lid = (light_id or "").strip()
        if not lid or len(lid) > 128 or not lid.startswith(("strip:", "zone:", "hue:", "kasa:")):
            raise ValueError("Invalid light_id")
        clean_icon = re.sub(r"[^a-z0-9_]", "", (icon or "").strip().lower())[:32]
        with self._cfg_lock:
            icons = dict(self.config.light_icons or {})
            if not clean_icon:
                icons.pop(lid, None)
            else:
                if lid not in icons and len(icons) >= 512:
                    raise ValueError("Maximum custom light icons reached")
                icons[lid] = clean_icon
            self.config.light_icons = icons
            self._save_config_obj(self.config)
            return dict(icons)

    def update_light_default_open(self, light_id: str, default_open: bool) -> List[str]:
        """Set or clear whether an individual light forces its parent groups open on UI load (admin-only)."""
        lid = (light_id or "").strip()
        if not lid or len(lid) > 128 or not lid.startswith(("strip:", "zone:", "hue:", "kasa:")):
            raise ValueError("Invalid light_id")
        with self._cfg_lock:
            items = [x for x in (self.config.default_open_lights or []) if isinstance(x, str) and x]
            if default_open:
                if lid not in items:
                    if len(items) >= 512:
                        raise ValueError("Maximum default-open lights reached")
                    items.append(lid)
            else:
                items = [x for x in items if x != lid]
            self.config.default_open_lights = items
            self._save_config_obj(self.config)
            return list(items)

    def delete_group(self, group_id: str, cascade: bool = False) -> bool:
        with self._cfg_lock:
            target = next((g for g in self.config.groups if g.id == group_id), None)
            if target is None:
                return False
            if cascade:
                remove_ids = {group_id} | set(self._group_descendant_ids_unlocked(self.config.groups, group_id))
                for g in self.config.groups:
                    if g.id in remove_ids and g.auto_type and g.auto_type not in self.config.dismissed_auto_groups:
                        self.config.dismissed_auto_groups.append(g.auto_type)
                self.config.groups = [g for g in self.config.groups if g.id not in remove_ids]
            else:
                new_parent = (target.parent_id or "").strip()
                if new_parent == group_id:
                    new_parent = ""
                for g in self.config.groups:
                    if (g.parent_id or "").strip() == group_id:
                        g.parent_id = new_parent
                if target.auto_type and target.auto_type not in self.config.dismissed_auto_groups:
                    self.config.dismissed_auto_groups.append(target.auto_type)
                self.config.groups = [g for g in self.config.groups if g.id != group_id]
            if self.config.home_order:
                self._normalize_home_order_unlocked(self.config)
            self._save_config_obj(self.config)
            return True

    def _apply_member_state(
        self,
        member_id: str,
        power: Optional[bool],
        brightness: Optional[int],
        clear_member_effect: bool,
        blackout_targets: List[ControllerConfig],
        clear_member_transition: bool = False,
        touched_plugins: Optional[set] = None,
    ) -> None:
        parts = member_id.split(":")
        prefix = parts[0] if parts else ""
        plugin = self.plugins.get_by_prefix(prefix)
        if plugin is not None:
            applied = plugin.apply_member_state(
                member_id=member_id,
                power=power,
                brightness=brightness,
                clear_effect=clear_member_effect,
                clear_transition=clear_member_transition,
                persist=(touched_plugins is None),
            )
            if applied and touched_plugins is not None:
                touched_plugins.add(plugin)
            return
        if prefix == "virtual":
            if len(parts) != 2:
                return
            vs = next((v for v in (self.config.virtual_strips or []) if v.id == parts[1]), None)
            if vs is None:
                return
            if vs.disabled:
                vs.power = False
                return
            if power is not None:
                vs.power = bool(power)
            if brightness is not None:
                vs.brightness = max(0, min(255, int(brightness)))
            if clear_member_effect:
                vs.effect = None
            if clear_member_transition:
                vs.transition = None
            return
        if parts[0] not in ("strip", "zone"):
            return
        want_zone = parts[0] == "zone"
        if len(parts) != (4 if want_zone else 3):
            return
        cid = parts[1]
        try:
            si = int(parts[2])
            zi = int(parts[3]) if want_zone else -1
        except ValueError:
            return
        ctrl = next((c for c in self.config.controllers if c.id == cid), None)
        if ctrl is None or si < 0 or si >= len(ctrl.strips):
            return
        strip = ctrl.strips[si]
        if want_zone:
            if zi < 0 or zi >= len(strip.zones):
                return
            if strip.brightness < 255:
                strip.brightness = 255
            target_obj: Any = strip.zones[zi]
        else:
            target_obj = strip

        is_locked_off = bool(strip.disabled or target_obj.disabled)
        if is_locked_off:
            target_obj.power = False
        elif power is not None:
            single_logical = sum(
                len(s.zones) if s.zones else 1 for s in ctrl.strips if s.enabled and s.count > 0
            ) == 1
            if power:
                ctrl.enabled = True
                strip.power = True
                target_obj.power = True
            elif single_logical:
                ctrl.enabled = False
                blackout_targets.append(ctrl.model_copy(deep=True))
            else:
                target_obj.power = False
        if (not is_locked_off) and brightness is not None:
            bri = max(0, min(255, int(brightness)))
            if not want_zone and strip.zones:
                strip.brightness = 255
                for z in strip.zones:
                    if not z.disabled:
                        z.brightness = bri
            else:
                target_obj.brightness = bri
        if clear_member_effect:
            target_obj.effect = None
        if clear_member_transition:
            target_obj.transition = None

    def update_group_state(
        self,
        group_id: str,
        power: Optional[bool] = None,
        brightness: Optional[int] = None,
        effect: Optional[EffectOverride] = None,
        clear_effect: bool = False,
        transition: Optional[TransitionConfig] = None,
        clear_transition: bool = False,
        apply_to_members: bool = False,
        guest_mode: bool = False,
        defer_save: bool = False,
    ) -> LightGroup:
        blackout_targets: List[ControllerConfig] = []
        sync_plan: Tuple[List[str], List[str], int, int] = ([], [], 0, 0)
        with self._cfg_lock:
            grp = next((g for g in self.config.groups if g.id == group_id), None)
            if grp is None:
                raise KeyError(f"Group '{group_id}' not found")
            priv_ids = self.get_private_member_ids(self.config) if guest_mode else set()
            priv_gids = self.get_private_group_ids(self.config, priv_ids) if guest_mode else set()
            if guest_mode and group_id in priv_gids:
                raise PermissionError("This group is private")
            before_led = self._snapshot_led_power_states(self.config) if power is not None else {}
            before_plugins = self._snapshot_sync_plugins_unlocked(guest_mode=guest_mode) if power is not None else []
            if power is not None:
                grp.power = bool(power)
            if brightness is not None:
                grp.brightness = max(0, min(255, int(brightness)))
            if clear_effect or effect is not None:
                if guest_mode and not clear_effect:
                    effect = self._sanitize_guest_effect_override(effect)
                grp.effect = self._normalize_effect(effect, clear_effect)
            if clear_transition or transition is not None:
                grp.transition = self._normalize_transition(transition, clear_transition)
            if power is not None or brightness is not None or apply_to_members:
                clear_tr_mem = bool(apply_to_members and (clear_transition or transition is not None))
                clear_eff_mem = bool(apply_to_members and (clear_effect or effect is not None))
                desc_ids = self._group_descendant_ids_unlocked(self.config.groups, group_id)
                if desc_ids:
                    by_id = {g.id: g for g in self.config.groups}
                    for did in desc_ids:
                        if guest_mode and did in priv_gids:
                            continue
                        dg = by_id.get(did)
                        if dg is None:
                            continue
                        if power is not None:
                            dg.power = bool(power)
                        if brightness is not None:
                            dg.brightness = grp.brightness
                        if clear_eff_mem:
                            dg.effect = None
                        if clear_tr_mem:
                            dg.transition = None
                touched_plugins: set = set()
                for member_id in grp.members:
                    if guest_mode and member_id in priv_ids:
                        continue
                    self._apply_member_state(
                        member_id=member_id,
                        power=power,
                        brightness=brightness,
                        clear_member_effect=clear_eff_mem,
                        blackout_targets=blackout_targets,
                        clear_member_transition=clear_tr_mem,
                        touched_plugins=touched_plugins,
                    )
                for p in touched_plugins:
                    p.on_config_persisted()
            if power is not None and before_plugins:
                sync_plan = self._compute_led_sync_plan_unlocked(
                    before_led,
                    self._snapshot_led_power_states(self.config),
                    before_plugins,
                    guest_mode=guest_mode,
                )
            # Arm LED onset barrier atomically INSIDE _cfg_lock so the 140 Hz idle loop
            # can never observe flipped LED power states before the Hue sync holdoff is armed!
            max_hold_s = self._arm_led_sync_plan(sync_plan)
            rev, payload = self._next_config_payload_unlocked(self.config, defer_save=defer_save)
            saved = grp.model_copy(deep=True)
        visual_changed = brightness is not None or clear_effect or effect is not None
        self.sync_plugin_static_snapshots(urgent=(not defer_save) and visual_changed)
        if defer_save or visual_changed:
            self._notify_interactive_control(max(0.25, 0.65 + max_hold_s) if max_hold_s > 0 else 0.25)
        elif power is not None:
            self._notify_fade_transition()
        self._persist_config_payload(rev, payload, defer_save=defer_save)
        return saved

    def reset_all_effect_overrides(self, guest_mode: bool = False) -> AppConfig:
        """Clear individual light and group effect overrides back to Global (preserves private items for guests)."""
        with self._cfg_lock:
            for ctrl in self.config.controllers:
                if guest_mode and ctrl.private:
                    continue
                for s in ctrl.strips:
                    if guest_mode and s.private:
                        continue
                    if not s.zones:
                        s.effect = None
                    else:
                        if not guest_mode:
                            s.effect = None
                        for z in s.zones:
                            if guest_mode and z.private:
                                continue
                            z.effect = None
            for plugin in self.plugins.active_plugins:
                plugin.reset_effect_overrides(guest_mode=guest_mode)
            priv_gids = self.get_private_group_ids(self.config) if guest_mode else set()
            for g in self.config.groups:
                if guest_mode and (g.private or g.id in priv_gids):
                    continue
                g.effect = None
            priv_vs = self.get_private_member_ids(self.config) if guest_mode else set()
            for vs in (self.config.virtual_strips or []):
                if guest_mode and f"virtual:{vs.id}" in priv_vs:
                    continue
                vs.effect = None
            rev, payload = self._next_config_payload_unlocked(self.config)
            saved = self.config.model_copy(deep=True)
        self._idle_wake.set()
        self.sync_plugin_static_snapshots()
        self._write_config_payload(rev, payload)
        return saved

    def _snapshot_visible_power_states_unlocked(
        self, cfg: AppConfig, guest_mode: bool = False
    ) -> Tuple[Dict[str, bool], Dict[str, bool]]:
        """Return `(light_states, group_states)` for all lights/groups visible to the current role."""
        lights: Dict[str, bool] = {}
        for ctrl in cfg.controllers:
            if guest_mode and self.is_controller_fully_private(ctrl):
                continue
            for si, s in enumerate(ctrl.strips):
                if not s.enabled or s.count <= 0:
                    continue
                if guest_mode and (ctrl.private or s.private):
                    continue
                if s.disabled:
                    continue
                if s.zones:
                    for zi, z in enumerate(s.zones):
                        if guest_mode and z.private:
                            continue
                        if z.disabled:
                            continue
                        lights[f"zone:{ctrl.id}:{si}:{zi}"] = bool(ctrl.enabled and s.power and z.power)
                else:
                    lights[f"strip:{ctrl.id}:{si}"] = bool(ctrl.enabled and s.power)
        for plugin in self.plugins.active_plugins:
            lights.update(plugin.get_member_power_states(guest_mode=guest_mode))

        priv_ids = self.get_private_member_ids(cfg) if guest_mode else set()
        for vs in (cfg.virtual_strips or []):
            vid = f"virtual:{vs.id}"
            if guest_mode and vid in priv_ids:
                continue
            if vs.disabled:
                continue
            lights[vid] = bool(vs.power)
        groups: Dict[str, bool] = {}
        for g in cfg.groups:
            if guest_mode and (
                g.private or (g.members and all(m in priv_ids for m in g.members))
            ):
                continue
            groups[f"group:{g.id}"] = bool(g.power)
        return lights, groups

    def set_master_power(
        self, power: bool, guest_mode: bool = False, restore_last: bool = False
    ) -> AppConfig:
        """Atomically toggle all visible lights ON or OFF (strictly public-only in Guest Mode).

        - Turning OFF snapshots the pre-OFF light/group power states into `cfg.master_power_memory`
          (whenever at least one visible light was ON, preserving private entries in Guest Mode).
        - Turning ON with `restore_last=True` (the header Master Toggle) restores the remembered
          per-light/group states if any remembered visible light is ON, otherwise falls back to
          turning all visible lights ON.
        - Turning ON with `restore_last=False` (the "All On" button) always turns every visible
          light ON.
        """
        target_on = bool(power)
        if not target_on:
            should_stop_show = False
            with self._state_lock:
                if self._mode == "show":
                    if not guest_mode or self._active_show is None or not self._active_show.private:
                        should_stop_show = True
            if should_stop_show:
                self.stop_show(restore_static_lights=False)

        sync_plan: Tuple[List[str], List[str], int, int] = ([], [], 0, 0)
        with self._cfg_lock:
            cfg = self.config
            before_led = self._snapshot_led_power_states(cfg)
            before_plugins = self._snapshot_sync_plugins_unlocked(guest_mode=guest_mode)
            vis_lights, vis_groups = self._snapshot_visible_power_states_unlocked(cfg, guest_mode=guest_mode)

            if not target_on and any(vis_lights.values()):
                if guest_mode:
                    # Only update public light/group entries so Guest Mode never wipes Admin's private memory
                    mem = dict(cfg.master_power_memory or {})
                    mem.update(vis_lights)
                    mem.update(vis_groups)
                    cfg.master_power_memory = mem
                else:
                    cfg.master_power_memory = {**vis_lights, **vis_groups}

            mem_snapshot = dict(cfg.master_power_memory or {})
            do_restore = bool(
                target_on
                and restore_last
                and any(mem_snapshot.get(mid, False) for mid in vis_lights)
            )

            if target_on and cfg.idle_mode == "off":
                cfg.idle_mode = "warm_white_shimmer"

            if do_restore:
                for ctrl in cfg.controllers:
                    if guest_mode and self.is_controller_fully_private(ctrl):
                        continue
                    active_strips = [
                        (si, s) for si, s in enumerate(ctrl.strips) if s.enabled and s.count > 0
                    ]
                    if not active_strips:
                        continue
                    was_disabled = not ctrl.enabled
                    any_on = False
                    for si, s in active_strips:
                        if guest_mode and s.private:
                            if was_disabled:
                                s.power = False
                            elif s.power:
                                any_on = True
                            continue
                        if s.zones:
                            strip_was_off = was_disabled or (not s.power)
                            strip_any_on = False
                            for zi, z in enumerate(s.zones):
                                if guest_mode and z.private:
                                    if strip_was_off:
                                        z.power = False
                                elif s.disabled or z.disabled:
                                    z.power = False
                                else:
                                    z.power = bool(mem_snapshot.get(f"zone:{ctrl.id}:{si}:{zi}", False))
                                if z.power:
                                    strip_any_on = True
                            s.power = strip_any_on
                            if s.power:
                                any_on = True
                        else:
                            s.power = False if s.disabled else bool(mem_snapshot.get(f"strip:{ctrl.id}:{si}", False))
                            if s.power:
                                any_on = True
                    single_logical = (
                        sum(len(s.zones) if s.zones else 1 for _, s in active_strips) == 1
                    )
                    if any_on:
                        ctrl.enabled = True
                    elif single_logical and not (guest_mode and self.controller_has_any_private(ctrl)):
                        ctrl.enabled = False
                    else:
                        ctrl.enabled = any_on

                for plugin in self.plugins.active_plugins:
                    plugin.restore_power_states(mem_snapshot, guest_mode=guest_mode)

                priv_ids = self.get_private_member_ids(cfg) if guest_mode else set()
                for vs in (cfg.virtual_strips or []):
                    vid = f"virtual:{vs.id}"
                    if guest_mode and vid in priv_ids:
                        continue
                    vs.power = False if vs.disabled else bool(mem_snapshot.get(vid, False))
                for g in cfg.groups:
                    if guest_mode and (
                        g.private or (g.members and all(m in priv_ids for m in g.members))
                    ):
                        continue
                    pub_members = [m for m in g.members if not (guest_mode and m in priv_ids)]
                    if pub_members:
                        g.power = any(mem_snapshot.get(m, False) for m in pub_members)
                    else:
                        g.power = bool(mem_snapshot.get(f"group:{g.id}", False))
            else:
                for ctrl in cfg.controllers:
                    if guest_mode and self.is_controller_fully_private(ctrl):
                        continue
                    active_strips = [s for s in ctrl.strips if s.enabled and s.count > 0]
                    single_logical = (
                        sum(len(s.zones) if s.zones else 1 for s in active_strips) == 1
                    )

                    if guest_mode and self.controller_has_any_private(ctrl):
                        was_disabled = not ctrl.enabled
                        any_on = False
                        for s in active_strips:
                            if s.private:
                                if was_disabled and target_on:
                                    s.power = False
                                elif s.power:
                                    any_on = True
                                continue
                            if s.zones:
                                strip_was_off = was_disabled or (not s.power)
                                strip_any_on = False
                                for z in s.zones:
                                    if z.private:
                                        if strip_was_off and target_on:
                                            z.power = False
                                    elif s.disabled or z.disabled:
                                        z.power = False
                                    else:
                                        z.power = target_on
                                    if z.power:
                                        strip_any_on = True
                                s.power = strip_any_on
                                if s.power:
                                    any_on = True
                            else:
                                s.power = False if s.disabled else target_on
                                if s.power:
                                    any_on = True
                        ctrl.enabled = any_on
                    else:
                        if target_on:
                            any_enabled_on = False
                            for s in active_strips:
                                if s.disabled:
                                    s.power = False
                                    for z in s.zones:
                                        z.power = False
                                    continue
                                if s.zones:
                                    s_any = False
                                    for z in s.zones:
                                        z.power = not z.disabled
                                        if z.power:
                                            s_any = True
                                    s.power = s_any
                                    if s_any:
                                        any_enabled_on = True
                                else:
                                    s.power = True
                                    any_enabled_on = True
                            ctrl.enabled = any_enabled_on
                        elif single_logical:
                            ctrl.enabled = False
                        else:
                            ctrl.enabled = True
                            for s in active_strips:
                                if s.zones:
                                    for z in s.zones:
                                        z.power = False
                                else:
                                    s.power = False

                for plugin in self.plugins.active_plugins:
                    plugin.set_master_power(target_on, guest_mode=guest_mode)

                priv_ids = self.get_private_member_ids(cfg) if guest_mode else set()
                if not target_on:
                    for vs in (cfg.virtual_strips or []):
                        if guest_mode and f"virtual:{vs.id}" in priv_ids:
                            continue
                        vs.power = False
                for g in cfg.groups:
                    if guest_mode and (
                        g.private or (g.members and all(m in priv_ids for m in g.members))
                    ):
                        continue
                    g.power = target_on

            self._active_scene_id = ""
            if before_plugins:
                sync_plan = self._compute_led_sync_plan_unlocked(
                    before_led,
                    self._snapshot_led_power_states(cfg),
                    before_plugins,
                    guest_mode=guest_mode,
                )
            max_hold_s = self._arm_led_sync_plan(sync_plan)
            rev, payload = self._next_config_payload_unlocked(cfg)
            saved = cfg.model_copy(deep=True)

        self.sync_plugin_static_snapshots()
        self._notify_fade_transition()
        self._write_config_payload(rev, payload)
        return saved

    # ------------------------------------------------------------------
    # Virtual / Combo Strips (ordered merged strips & lights)
    # ------------------------------------------------------------------
    def upsert_virtual_strip(
        self,
        vs: VirtualStrip,
        add_to_home: bool = True,
    ) -> Tuple[VirtualStrip, AppConfig]:
        with self._cfg_lock:
            cfg = self.config
            vid = (vs.id or "").strip() or f"vs_{uuid.uuid4().hex[:8]}"
            vid = re.sub(r"[^a-zA-Z0-9_-]", "", vid)[:32] or f"vs_{uuid.uuid4().hex[:8]}"
            existing = next((v for v in cfg.virtual_strips if v.id == vid), None)
            if existing is None and len(cfg.virtual_strips) >= MAX_VIRTUAL_STRIPS:
                raise ValueError(f"Maximum {MAX_VIRTUAL_STRIPS} combo strips reached")
            segs = [s.model_copy(deep=True) for s in vs.segments if s.target_id and not s.target_id.startswith("virtual:")]
            if not segs:
                raise ValueError("Select at least one strip or light to merge")
            clean = VirtualStrip(
                id=vid,
                name=(vs.name or "").strip()[:80] or "Combo Strip",
                segments=segs,
                power=existing.power if existing is not None else bool(vs.power),
                brightness=existing.brightness if existing is not None else int(vs.brightness),
                effect=existing.effect.model_copy(deep=True) if existing is not None and existing.effect else (vs.effect.model_copy(deep=True) if vs.effect else None),
                transition=existing.transition.model_copy(deep=True) if existing is not None and existing.transition else (vs.transition.model_copy(deep=True) if vs.transition else None),
                private=existing.private if existing is not None else bool(vs.private),
                visibility=existing.visibility if existing is not None else vs.visibility,
                disabled=existing.disabled if existing is not None else bool(vs.disabled),
            )
            if existing is not None:
                for i, cur in enumerate(cfg.virtual_strips):
                    if cur.id == vid:
                        cfg.virtual_strips[i] = clean
                        break
            else:
                cfg.virtual_strips.append(clean)
                if add_to_home:
                    lid = f"virtual:{vid}"
                    if lid not in cfg.home_lights:
                        cfg.home_lights.append(lid)
                    if lid not in cfg.home_order:
                        cfg.home_order.append(lid)
            rev, payload = self._next_config_payload_unlocked(cfg)
            saved_vs = clean.model_copy(deep=True)
            saved_cfg = cfg.model_copy(deep=True)
        self._idle_wake.set()
        self.sync_plugin_static_snapshots()
        self._write_config_payload(rev, payload)
        return saved_vs, saved_cfg

    def update_virtual_strip_state(
        self,
        virtual_id: str,
        *,
        power: Optional[bool] = None,
        brightness: Optional[int] = None,
        name: Optional[str] = None,
        effect: Optional[EffectOverride] = None,
        clear_effect: bool = False,
        transition: Optional[TransitionConfig] = None,
        clear_transition: bool = False,
        private: Optional[bool] = None,
        visibility: Optional[str] = None,
        disabled: Optional[bool] = None,
        guest_mode: bool = False,
        defer_save: bool = False,
    ) -> VirtualStrip:
        with self._cfg_lock:
            cfg = self.config
            vs = next((v for v in cfg.virtual_strips if v.id == virtual_id), None)
            if vs is None:
                raise KeyError(f"Combo strip '{virtual_id}' not found")
            if guest_mode:
                priv_ids = self.get_private_member_ids(cfg)
                if f"virtual:{vs.id}" in priv_ids:
                    raise PermissionError("This combo strip is private")
            next_disabled = bool(disabled) if (disabled is not None and not guest_mode) else bool(vs.disabled)
            if next_disabled and (power is True or brightness is not None):
                raise ValueError("This combo strip is disabled")
            norm_eff = None
            if clear_effect or effect is not None:
                if guest_mode and not clear_effect:
                    effect = self._sanitize_guest_effect_override(effect)
                norm_eff = self._normalize_effect(effect, clear_effect)
            norm_tr = None
            if (clear_transition or transition is not None) and not guest_mode:
                norm_tr = self._normalize_transition(transition, clear_transition)
            if not guest_mode and (visibility is not None or private is not None):
                apply_visibility_update(vs.model_copy(), visibility, private)

            if disabled is not None and not guest_mode:
                vs.disabled = next_disabled
                if vs.disabled:
                    vs.power = False
            if power is not None:
                vs.power = False if vs.disabled else bool(power)
            if brightness is not None:
                vs.brightness = max(0, min(255, int(brightness)))
            if name is not None and not guest_mode:
                vs.name = str(name).strip()[:80] or vs.name
            if clear_effect or effect is not None:
                vs.effect = norm_eff
            if (clear_transition or transition is not None) and not guest_mode:
                vs.transition = norm_tr
            if not guest_mode:
                apply_visibility_update(vs, visibility, private)
            rev, payload = self._next_config_payload_unlocked(cfg, defer_save=defer_save)
            saved = vs.model_copy(deep=True)
        visual_changed = brightness is not None or clear_effect or effect is not None
        self.sync_plugin_static_snapshots(urgent=(not defer_save) and visual_changed)
        if defer_save or visual_changed:
            self._notify_interactive_control(0.25)
        elif power is not None or disabled is not None:
            self._notify_fade_transition()
        else:
            self._idle_wake.set()
        self._persist_config_payload(rev, payload, defer_save=defer_save)
        return saved

    def delete_virtual_strip(self, virtual_id: str) -> Tuple[bool, AppConfig]:
        with self._cfg_lock:
            cfg = self.config
            before = len(cfg.virtual_strips)
            cfg.virtual_strips = [v for v in cfg.virtual_strips if v.id != virtual_id]
            changed = len(cfg.virtual_strips) != before
            if changed:
                lid = f"virtual:{virtual_id}"
                cfg.home_lights = [x for x in cfg.home_lights if x != lid]
                cfg.home_order = [x for x in cfg.home_order if x != lid]
                cfg.default_open_lights = [x for x in cfg.default_open_lights if x != lid]
                cfg.light_icons.pop(lid, None)
                for g in cfg.groups:
                    g.members = [m for m in g.members if m != lid]
                rev, payload = self._next_config_payload_unlocked(cfg)
            else:
                rev, payload = 0, ""
            saved_cfg = cfg.model_copy(deep=True)
        if changed:
            self._idle_wake.set()
            self.sync_plugin_static_snapshots()
            self._write_config_payload(rev, payload)
        return changed, saved_cfg

    # ------------------------------------------------------------------
    # Scenes (capture, edit, activate, delete)
    # ------------------------------------------------------------------
    def capture_scene(
        self,
        name: str,
        accent_color: str = "#f5b95b",
        scene_id: str = "",
        include_global_brightness: bool = True,
        private: Optional[bool] = None,
    ) -> SceneItem:
        """Snapshot the current room state (global mode + every light & group) into a Scene."""
        clean_name = (name or "").strip() or "Scene"
        clean_color = (accent_color or "#f5b95b").strip()
        if not (clean_color.startswith("#") and len(clean_color) in (4, 7)):
            clean_color = "#f5b95b"

        with self._cfg_lock:
            cfg = self.config
            lights: Dict[str, SceneLightState] = {}
            for ctrl in cfg.controllers:
                for si, s in enumerate(ctrl.strips):
                    if not s.enabled or s.count <= 0:
                        continue
                    if s.zones:
                        for zi, z in enumerate(s.zones):
                            lights[f"zone:{ctrl.id}:{si}:{zi}"] = SceneLightState(
                                power=bool(ctrl.enabled and s.power and z.power),
                                brightness=int(z.brightness),
                                effect=z.effect.model_copy(deep=True) if z.effect else None,
                                strip_id=s.id,
                                zone_id=z.id,
                            )
                    else:
                        lights[f"strip:{ctrl.id}:{si}"] = SceneLightState(
                            power=bool(ctrl.enabled and s.power),
                            brightness=int(s.brightness),
                            effect=s.effect.model_copy(deep=True) if s.effect else None,
                            strip_id=s.id,
                        )
            for plugin in self.plugins.active_plugins:
                lights.update(plugin.capture_scene_lights())
            for vs in (cfg.virtual_strips or []):
                lights[f"virtual:{vs.id}"] = SceneLightState(
                    power=bool(vs.power and not vs.disabled),
                    brightness=int(vs.brightness),
                    effect=vs.effect.model_copy(deep=True) if vs.effect else None,
                )

            groups: Dict[str, SceneGroupState] = {}
            for g in cfg.groups:
                groups[g.id] = SceneGroupState(
                    power=bool(g.power),
                    brightness=int(g.brightness),
                    effect=g.effect.model_copy(deep=True) if g.effect else None,
                )

            sid = (scene_id or "").strip() or uuid.uuid4().hex[:10]
            existing_sc = next((s for s in cfg.scenes if s.id == sid), None)
            is_private = (
                bool(private)
                if private is not None
                else (bool(existing_sc.private) if existing_sc is not None else False)
            )
            scene = SceneItem(
                id=sid,
                name=clean_name,
                accent_color=clean_color,
                global_brightness=int(cfg.global_brightness) if include_global_brightness else None,
                idle_mode=cfg.idle_mode,
                solid_color=list(cfg.solid_color),
                solid_blink=cfg.solid_blink.model_copy(deep=True),
                test_speed=float(cfg.test_speed),
                warm_white=cfg.warm_white.model_copy(deep=True),
                shimmer=cfg.shimmer.model_copy(deep=True),
                color_fx=cfg.color_fx.model_copy(deep=True),
                custom_effect_id=str(cfg.custom_effect_id or ""),
                custom_effect_params=dict(cfg.custom_effect_params or {}),
                lights=lights,
                groups=groups,
                private=is_private,
            )

            replaced = False
            for idx, existing in enumerate(cfg.scenes):
                if existing.id == sid:
                    cfg.scenes[idx] = scene
                    replaced = True
                    break
            if not replaced:
                cfg.scenes.append(scene)
            self._active_scene_id = sid
            self._save_config_obj(cfg)
            return scene.model_copy(deep=True)

    def update_scene_meta(
        self,
        scene_id: str,
        name: Optional[str] = None,
        accent_color: Optional[str] = None,
        private: Optional[bool] = None,
    ) -> SceneItem:
        with self._cfg_lock:
            sc = next((s for s in self.config.scenes if s.id == scene_id), None)
            if sc is None:
                raise KeyError(f"Scene '{scene_id}' not found")
            if name is not None and name.strip():
                sc.name = name.strip()
            if accent_color is not None:
                cc = accent_color.strip()
                if cc.startswith("#") and len(cc) in (4, 7):
                    sc.accent_color = cc
            if private is not None:
                sc.private = bool(private)
            self._save_config_obj(self.config)
            return sc.model_copy(deep=True)

    def save_effect_preset(
        self,
        name: str,
        effect: EffectOverride,
        *,
        preset_id: str = "",
        accent_color: str = "",
        private: bool = False,
    ) -> EffectPreset:
        clean_name = (name or "").strip()[:48] or "Preset"
        clean_color = (accent_color or "").strip()
        if clean_color and not (clean_color.startswith("#") and len(clean_color) in (4, 7)):
            clean_color = ""
        eff_copy = effect.model_copy(deep=True)
        if not eff_copy.mode or eff_copy.mode == "global":
            eff_copy.mode = "warm_white_shimmer"
        with self._cfg_lock:
            cfg = self.config
            raw_pid = (preset_id or "").strip()
            pid = raw_pid or f"ep_{uuid.uuid4().hex[:10]}"
            existing = next((p for p in cfg.effect_presets if p.id == pid), None)
            norm_name = clean_name.lower()
            clash = next(
                (
                    p
                    for p in cfg.effect_presets
                    if (p.name or "").strip().lower() == norm_name
                    and (not raw_pid or p.id != pid)
                ),
                None,
            )
            if clash is not None:
                raise FileExistsError(
                    f"A preset named '{clash.name}' already exists; confirm overwrite with its ID"
                )
            preset = EffectPreset(
                id=pid,
                name=clean_name,
                accent_color=clean_color,
                effect=eff_copy,
                private=bool(private),
                created_at=existing.created_at if existing and existing.created_at else time.time(),
            )
            replaced = False
            for idx, cur in enumerate(cfg.effect_presets):
                if cur.id == pid:
                    cfg.effect_presets[idx] = preset
                    replaced = True
                    break
            if not replaced:
                if len(cfg.effect_presets) >= MAX_EFFECT_PRESETS:
                    raise ValueError(f"Maximum {MAX_EFFECT_PRESETS} effect presets reached")
                cfg.effect_presets.append(preset)
            self._save_config_obj(cfg)
            return preset.model_copy(deep=True)

    def delete_effect_preset(self, preset_id: str) -> bool:
        with self._cfg_lock:
            before = len(self.config.effect_presets)
            self.config.effect_presets = [p for p in self.config.effect_presets if p.id != preset_id]
            changed = len(self.config.effect_presets) != before
            if changed:
                self._save_config_obj(self.config)
            return changed

    def delete_scene(self, scene_id: str) -> bool:
        with self._cfg_lock:
            before = len(self.config.scenes)
            self.config.scenes = [s for s in self.config.scenes if s.id != scene_id]
            changed = len(self.config.scenes) != before
            if changed:
                if self._active_scene_id == scene_id:
                    self._active_scene_id = ""
                self._save_config_obj(self.config)
            return changed

    def activate_scene(self, scene_id: str, guest_mode: bool = False) -> AppConfig:
        """Apply a saved Scene atomically across global settings, groups, strips, zones, and plugins."""
        with self._cfg_lock:
            sc_check = next((s for s in self.config.scenes if s.id == scene_id), None)
            if sc_check is None:
                raise KeyError(f"Scene '{scene_id}' not found")
            if guest_mode and sc_check.private:
                raise PermissionError("This scene is private")

        with self._state_lock:
            cur_mode = self._mode
            was_show = cur_mode == "show"
            active_show_private = bool(self._active_show and self._active_show.private)
        if was_show:
            if guest_mode and active_show_private:
                raise PermissionError("Cannot interrupt a private show in Guest Mode")
            self.stop_show(restore_static_lights=False)
        elif cur_mode in self.plugins.playback_modes:
            self.plugins.playback_modes[cur_mode].stop_playback(keep_pos=True, restore_static_lights=False)
        else:
            self._exit_playback_static_mode(restore=False, expected_source="bridge")

        blackout_targets: List[ControllerConfig] = []
        sync_plan: Tuple[List[str], List[str], int, int] = ([], [], 0, 0)
        with self._cfg_lock:
            sc = next((s for s in self.config.scenes if s.id == scene_id), None)
            if sc is None:
                raise KeyError(f"Scene '{scene_id}' not found")
            if guest_mode and sc.private:
                raise PermissionError("This scene is private")

            cfg = self.config
            before_led = self._snapshot_led_power_states(cfg)
            before_plugins = self._snapshot_sync_plugins_unlocked(guest_mode=guest_mode)
            cfg.idle_mode = sc.idle_mode
            cfg.solid_color = list(sc.solid_color)
            cfg.solid_blink = sc.solid_blink.model_copy(deep=True)
            cfg.test_speed = float(sc.test_speed)
            cfg.warm_white = sc.warm_white.model_copy(deep=True)
            cfg.shimmer = sc.shimmer.model_copy(deep=True)
            cfg.color_fx = sc.color_fx.model_copy(deep=True)
            cfg.custom_effect_id = str(sc.custom_effect_id or "")
            cfg.custom_effect_params = dict(sc.custom_effect_params or {})
            if sc.global_brightness is not None:
                cfg.global_brightness = max(0, min(255, int(sc.global_brightness)))

            for g in cfg.groups:
                if guest_mode and g.private:
                    continue
                gs = sc.groups.get(g.id)
                if gs is not None:
                    g.power = bool(gs.power)
                    g.brightness = max(0, min(255, int(gs.brightness)))
                    g.effect = gs.effect.model_copy(deep=True) if gs.effect else None
                else:
                    g.effect = None

            # Pre-index scene light states by persistent (ctrl_id, strip_id) and (ctrl_id, strip_id, zone_id)
            # so deleting/reordering a strip or zone NEVER silently retargets a neighbor!
            sc_by_strip_id: Dict[Tuple[str, str], SceneLightState] = {}
            sc_by_zone_id: Dict[Tuple[str, str, str], SceneLightState] = {}
            for skey, sls in sc.lights.items():
                if skey.startswith("zone:") and sls.strip_id and sls.zone_id:
                    sp = skey.split(":")
                    if len(sp) >= 2:
                        sc_by_zone_id[(sp[1], sls.strip_id, sls.zone_id)] = sls
                elif skey.startswith("strip:") and sls.strip_id:
                    sp = skey.split(":")
                    if len(sp) >= 2:
                        sc_by_strip_id[(sp[1], sls.strip_id)] = sls

            for ctrl in cfg.controllers:
                if guest_mode and ctrl.private:
                    continue
                was_enabled = ctrl.enabled
                any_member_found = False
                any_member_on = False
                for si, s in enumerate(ctrl.strips):
                    if not s.enabled or s.count <= 0:
                        continue
                    if guest_mode and s.private:
                        if s.power:
                            any_member_on = True
                        continue
                    if s.zones:
                        if not guest_mode:
                            s.effect = None
                        strip_has_on = False
                        for zi, z in enumerate(s.zones):
                            if guest_mode and z.private:
                                if z.power:
                                    strip_has_on = True
                                    any_member_on = True
                                continue
                            if s.disabled or z.disabled:
                                z.power = False
                                continue
                            ls = sc_by_zone_id.get((ctrl.id, s.id, z.id)) if (s.id and z.id) else None
                            if ls is None:
                                cand = sc.lights.get(f"zone:{ctrl.id}:{si}:{zi}")
                                if cand is not None and (not cand.zone_id or cand.zone_id == z.id) and (not cand.strip_id or cand.strip_id == s.id):
                                    ls = cand
                            if ls is not None:
                                any_member_found = True
                                z.power = bool(ls.power)
                                z.brightness = max(0, min(255, int(ls.brightness)))
                                z.effect = ls.effect.model_copy(deep=True) if ls.effect else None
                                if z.power:
                                    strip_has_on = True
                                    any_member_on = True
                            else:
                                z.effect = None
                                if z.power:
                                    strip_has_on = True
                                    any_member_on = True
                        if any_member_found:
                            s.power = strip_has_on
                            if s.brightness < 255:
                                s.brightness = 255
                    elif s.disabled:
                        s.power = False
                    else:
                        ls = sc_by_strip_id.get((ctrl.id, s.id)) if s.id else None
                        if ls is None:
                            cand = sc.lights.get(f"strip:{ctrl.id}:{si}")
                            if cand is not None and (not cand.strip_id or cand.strip_id == s.id):
                                ls = cand
                        if ls is not None:
                            any_member_found = True
                            s.power = bool(ls.power)
                            s.brightness = max(0, min(255, int(ls.brightness)))
                            s.effect = ls.effect.model_copy(deep=True) if ls.effect else None
                            if s.power:
                                any_member_on = True
                        else:
                            s.effect = None
                            if s.power:
                                any_member_on = True
                if any_member_found:
                    ctrl.enabled = any_member_on
                    if was_enabled and not ctrl.enabled:
                        blackout_targets.append(ctrl.model_copy(deep=True))

            for plugin in self.plugins.active_plugins:
                plugin.activate_scene_lights(sc.lights, guest_mode=guest_mode)
            priv_vs = self.get_private_member_ids(cfg) if guest_mode else set()
            for vs in (cfg.virtual_strips or []):
                vid = f"virtual:{vs.id}"
                if guest_mode and vid in priv_vs:
                    continue
                if vs.disabled:
                    vs.power = False
                    continue
                ls = sc.lights.get(vid)
                if ls is not None:
                    vs.power = bool(ls.power)
                    vs.brightness = max(0, min(255, int(ls.brightness)))
                    vs.effect = ls.effect.model_copy(deep=True) if ls.effect else None
                else:
                    vs.power = False
                    vs.effect = None

            self.ddp_bridge.clear_active()
            self._was_bridge_active = False
            self._idle_fade_start_mono = 0.0
            self._active_scene_id = sc.id
            if before_plugins:
                sync_plan = self._compute_led_sync_plan_unlocked(
                    before_led,
                    self._snapshot_led_power_states(cfg),
                    before_plugins,
                    guest_mode=guest_mode,
                )
            max_hold_s = self._arm_led_sync_plan(sync_plan)
            rev, payload = self._next_config_payload_unlocked(cfg)
            saved = cfg.model_copy(deep=True)

        self.sync_plugin_static_snapshots()
        self._notify_fade_transition()
        self._write_config_payload(rev, payload)
        return saved

    # ------------------------------------------------------------------
    # Blackout, Strip Previews, Controllers & Shows CRUD
    # ------------------------------------------------------------------
    def blackout_controller(self, ctrl: ControllerConfig) -> None:
        """Immediately send blackout frames to one TetraNode so its LEDs turn off cleanly."""
        ch_len = ctrl.total_channels()
        if not ctrl.ip or ch_len <= 0:
            return
        zeros = bytes(ch_len)
        lookahead_ms = self.get_config().lookahead_ms
        base_ms = (master_clock_us() // 1000) + lookahead_ms
        self.streamer.send_controller_frame(
            ctrl.ip,
            zeros,
            target_ms=base_ms + 25,
            brightness=255,
            gamma=1.0,
            controller_id=ctrl.id,
            security_mode=ctrl.security_mode,
        )
        self.streamer.send_controller_frame(
            ctrl.ip,
            zeros,
            target_ms=base_ms + 75,
            brightness=255,
            gamma=1.0,
            controller_id=ctrl.id,
            security_mode=ctrl.security_mode,
        )

    def set_strip_preview(
        self,
        controller_id: str,
        active: bool,
        strips: Optional[List[StripConfig]] = None,
        highlight_strip: int = -1,
        highlight_zone: int = -1,
        duration_sec: float = 30.0,
    ) -> None:
        """Enable or clear a temporary visual highlight preview for one TetraNode."""
        with self._preview_lock:
            if not active:
                removed = self._preview_overrides.pop(controller_id, None) is not None
            else:
                self._preview_overrides[controller_id] = {
                    "strips": strips,
                    "highlight_strip": int(highlight_strip),
                    "highlight_zone": int(highlight_zone),
                    "expires_at": time.monotonic() + max(1.0, min(120.0, float(duration_sec))),
                }
                removed = False

        if removed:
            cfg = self.get_config()
            ctrl = next((c for c in cfg.controllers if c.id == controller_id), None)
            if ctrl and (not ctrl.enabled or cfg.idle_mode == "off"):
                self.blackout_controller(ctrl)

    def clear_strip_preview(self, controller_id: Optional[str] = None) -> None:
        if controller_id:
            self.set_strip_preview(controller_id, active=False)
            return
        with self._preview_lock:
            ids = list(self._preview_overrides.keys())
            self._preview_overrides.clear()
        if ids:
            cfg = self.get_config()
            for cid in ids:
                ctrl = next((c for c in cfg.controllers if c.id == cid), None)
                if ctrl and (not ctrl.enabled or cfg.idle_mode == "off"):
                    self.blackout_controller(ctrl)

    def _get_active_previews(self) -> Dict[str, Dict[str, Any]]:
        now = time.monotonic()
        expired_ids: List[str] = []
        active: Dict[str, Dict[str, Any]] = {}
        with self._preview_lock:
            for cid, entry in list(self._preview_overrides.items()):
                if now >= entry["expires_at"]:
                    self._preview_overrides.pop(cid, None)
                    expired_ids.append(cid)
                else:
                    active[cid] = entry
        if expired_ids:
            cfg = self.get_config()
            for cid in expired_ids:
                ctrl = next((c for c in cfg.controllers if c.id == cid), None)
                if ctrl and (not ctrl.enabled or cfg.idle_mode == "off"):
                    self.blackout_controller(ctrl)
        return active

    def delete_controller(self, controller_id: str) -> bool:
        with self._cfg_lock:
            before = len(self.config.controllers)
            self.config.controllers = [
                c for c in self.config.controllers if c.id != controller_id
            ]
            changed = len(self.config.controllers) != before
            if changed:
                self._sync_auto_groups_unlocked(self.config)
                self._save_config_obj(self.config)
            return changed

    @staticmethod
    def _normalize_controller_id(raw: str) -> str:
        cleaned = (raw or "").strip()
        if not cleaned:
            return ""
        if re.fullmatch(r"[0-9a-fA-F:\-]{12,17}", cleaned):
            mac = normalize_mac(cleaned)
            if len(mac) == 12:
                return mac
        if re.fullmatch(r"[a-zA-Z0-9_-]{1,48}", cleaned):
            return cleaned
        raise ValueError("Node ID must be a 12-char MAC hex or alphanumeric/dash/underscore (max 48 chars)")

    @staticmethod
    def _remap_target_ref(raw_id: str, id_map: Dict[str, str]) -> Optional[str]:
        """Rewrite `strip:<cid>:*` / `zone:<cid>:*` (and optional `pwr:`/`bri:` prefix) via simultaneous `id_map`.

        Returns the updated ID string (or unchanged `raw_id`), or `None` if mapped to `""` (dropped).
        """
        if not raw_id:
            return raw_id
        prefix = ""
        body = raw_id
        if body.startswith(("pwr:", "bri:")):
            prefix = body[:4]
            body = body[4:]
        if body.startswith(("strip:", "zone:")):
            parts = body.split(":")
            if len(parts) >= 3 and parts[1] in id_map:
                mapped = id_map[parts[1]]
                if mapped == "":
                    return None
                parts[1] = mapped
                return prefix + ":".join(parts)
        return raw_id

    def _remap_external_controller_refs(self, id_map: Dict[str, str], affected_ids: set[str]) -> Dict[str, int]:
        """Remap runtime caches, 3D spatial map, sequencer projects & xLights registry outside `_cfg_lock`."""
        stats = {"spatial": 0, "projects": 0, "tracks": 0, "xlights_models": 0}
        with self._preview_lock:
            for cid in affected_ids:
                self._wb_preview_overrides.pop(cid, None)
                self._preview_overrides.pop(cid, None)

        if id_map:
            with self._fader._lock:
                for d in (self._fader._power, self._fader._power_dir, self._fader._power_hold, self._fader._slider):
                    new_d: Dict[str, Any] = {}
                    for k, v in d.items():
                        nk = self._remap_target_ref(k, id_map)
                        if nk is not None:
                            new_d[nk] = v
                    d.clear()
                    d.update(new_d)

            try:
                stats["spatial"] += self.room_layout.remap_spatial_map(
                    lambda k: self._remap_target_ref(k, id_map)
                )
            except Exception as exc:
                logger.warning("Spatial map remap skipped during controller swap: %s", exc)

            for plugin in self.plugins.layout_plugins:
                try:
                    plugin.on_layout_mutated(lambda k: self._remap_target_ref(k, id_map), stats=stats)
                except Exception as exc:
                    logger.warning("Plugin layout remap skipped during controller swap: %s", exc)

        self._idle_wake.set()
        return stats

    def duplicate_controller(
        self,
        source_id: str,
        *,
        new_ip: str = "",
        new_name: str = "",
        new_id: str = "",
        copy_memberships: bool = False,
    ) -> ControllerConfig:
        """Duplicate a controller preserving channel numbers and all strip/zone settings except IP/ID."""
        clean_ip = validate_lan_ip(new_ip, "IP Address") if (new_ip or "").strip() else ""
        norm_new_id = self._normalize_controller_id(new_id) if (new_id or "").strip() else ""

        with self._cfg_lock:
            src_idx = next((i for i, c in enumerate(self.config.controllers) if c.id == source_id), None)
            if src_idx is None:
                raise KeyError(f"Controller '{source_id}' not found")
            src = self.config.controllers[src_idx]

            existing_ids = {c.id for c in self.config.controllers}
            if norm_new_id:
                if norm_new_id in existing_ids:
                    raise ValueError(f"A controller with ID '{norm_new_id}' already exists")
                clone_id = norm_new_id
            else:
                clone_id = uuid.uuid4().hex[:12]
                while clone_id in existing_ids:
                    clone_id = uuid.uuid4().hex[:12]

            clone = src.model_copy(deep=True)
            clone.id = clone_id
            clone.name = (new_name or "").strip() or f"{src.name} (Copy)"
            clone.ip = clean_ip
            clone.security_mode = "open"
            for s in clone.strips:
                s.id = uuid.uuid4().hex[:10]

            self.config.controllers.insert(src_idx + 1, clone)
            if clone.enabled:
                self._ctrl_prev_enabled[clone.id] = True

            if copy_memberships:
                src_map = {src.id: clone.id}
                for grp in self.config.groups:
                    if grp.auto_type:
                        continue
                    additions: List[str] = []
                    for mid in grp.members:
                        mapped = self._remap_target_ref(mid, src_map)
                        if mapped and mapped != mid and mapped not in grp.members and mapped not in additions:
                            additions.append(mapped)
                    if additions:
                        grp.members.extend(additions)
                for sc in self.config.scenes:
                    new_entries: Dict[str, SceneLightState] = {}
                    for k, v in sc.lights.items():
                        mapped = self._remap_target_ref(k, src_map)
                        if mapped and mapped != k and mapped not in sc.lights:
                            new_entries[mapped] = v.model_copy(deep=True)
                    if new_entries:
                        sc.lights.update(new_entries)

            self._sync_auto_groups_unlocked(self.config)
            self._save_config_obj(self.config)
            saved = clone.model_copy(deep=True)

        self._idle_wake.set()
        return saved

    def swap_or_replace_controller(
        self,
        source_id: str,
        *,
        mode: Literal["replace", "swap", "update_ip"] = "update_ip",
        target_id: str = "",
        new_ip: str = "",
        new_id: str = "",
        swap_ids: bool = True,
    ) -> Dict[str, Any]:
        """Swap hardware IP/ID or replace a node with another while preserving channels and all references.

        - `replace`: Move `source`'s full config (name, channels, strips, zones, groups, scenes, 3D map,
          sequencer tracks) onto existing `target`'s hardware `(id, ip, security_mode)` and remove `target`'s
          old entry. Ideal when replacing a broken ESP32 with a newly discovered board.
        - `swap`: Exchange hardware `(ip, id, security_mode)` (or IP only when `swap_ids=False`) between
          `source` and `target`, keeping both nodes' configs, channels, and references intact.
        - `update_ip`: Update `source.ip` (and optionally remap `source.id` to a new MAC/ID) directly.
        """
        if mode not in ("replace", "swap", "update_ip"):
            raise ValueError(f"Unsupported swap mode '{mode}'")

        id_map: Dict[str, str] = {}
        affected_ids: set[str] = {source_id}
        cfg_stats = {"groups": 0, "scenes": 0, "power_memory": 0}
        removed_id: Optional[str] = None
        saved_secondary: Optional[ControllerConfig] = None

        with self._cfg_lock:
            src_idx = next((i for i, c in enumerate(self.config.controllers) if c.id == source_id), None)
            if src_idx is None:
                raise KeyError(f"Controller '{source_id}' not found")
            src = self.config.controllers[src_idx]

            if mode == "update_ip":
                clean_ip = validate_lan_ip(new_ip, "IP Address")
                for c in self.config.controllers:
                    if c.id != source_id and c.ip == clean_ip:
                        raise ValueError(
                            f"IP {clean_ip} is already assigned to '{c.name}'. "
                            "Use Replace or Swap mode and select that node instead."
                        )
                norm_new_id = self._normalize_controller_id(new_id) if (new_id or "").strip() else ""
                if norm_new_id and norm_new_id != source_id:
                    if any(c.id == norm_new_id for c in self.config.controllers):
                        raise ValueError(
                            f"Node ID '{norm_new_id}' is already assigned to another node. "
                            "Use Replace or Swap mode and select that node instead."
                        )
                    id_map = {source_id: norm_new_id}
                    affected_ids.add(norm_new_id)
                    src.id = norm_new_id
                    src.security_mode = "open"
                src.ip = clean_ip
                primary = src

            else:
                if not target_id or target_id == source_id:
                    raise ValueError("Select a different target node to swap or replace with")
                dst_idx = next((i for i, c in enumerate(self.config.controllers) if c.id == target_id), None)
                if dst_idx is None:
                    raise KeyError(f"Target controller '{target_id}' not found")
                dst = self.config.controllers[dst_idx]
                affected_ids.add(target_id)

                if mode == "replace":
                    dst_id, dst_ip, dst_sec = dst.id, dst.ip, dst.security_mode
                    # Remove target's old entry, then transfer its hardware identity onto source
                    self.config.controllers.pop(dst_idx)
                    src.id = dst_id
                    src.ip = dst_ip
                    src.security_mode = dst_sec
                    # Drop stale references to target's discarded config, remap source -> target's MAC
                    id_map = {dst_id: "", source_id: dst_id}
                    removed_id = source_id
                    primary = src
                else:  # "swap"
                    if swap_ids:
                        src.id, dst.id = dst.id, src.id
                        src.ip, dst.ip = dst.ip, src.ip
                        src.security_mode, dst.security_mode = dst.security_mode, src.security_mode
                        id_map = {source_id: target_id, target_id: source_id}
                    else:
                        src.ip, dst.ip = dst.ip, src.ip
                    primary = src
                    saved_secondary = dst.model_copy(deep=True)

            if id_map:
                for grp in self.config.groups:
                    if grp.auto_type:
                        continue
                    new_members: List[str] = []
                    g_changed = False
                    for mid in grp.members:
                        nm = self._remap_target_ref(mid, id_map)
                        if nm != mid:
                            g_changed = True
                        if nm is not None and nm not in new_members:
                            new_members.append(nm)
                    if g_changed or len(new_members) != len(grp.members):
                        grp.members = new_members
                        cfg_stats["groups"] += 1

                for sc in self.config.scenes:
                    new_lights: Dict[str, SceneLightState] = {}
                    s_changed = False
                    # Insert remapped entries after non-remapped? Drop-mapped (`""`) return None,
                    # and simultaneous map guarantees no collision between remapped IDs.
                    for k, v in sc.lights.items():
                        nk = self._remap_target_ref(k, id_map)
                        if nk != k:
                            s_changed = True
                        if nk is not None:
                            new_lights[nk] = v
                    if s_changed:
                        sc.lights = new_lights
                        cfg_stats["scenes"] += 1

                if self.config.master_power_memory:
                    new_mem: Dict[str, bool] = {}
                    m_changed = False
                    for k, v in self.config.master_power_memory.items():
                        nk = self._remap_target_ref(k, id_map)
                        if nk != k:
                            m_changed = True
                        if nk is not None:
                            new_mem[nk] = v
                    if m_changed:
                        self.config.master_power_memory = new_mem
                        cfg_stats["power_memory"] += 1

                if self.config.light_icons:
                    new_icons: Dict[str, str] = {}
                    i_changed = False
                    for k, v in self.config.light_icons.items():
                        nk = self._remap_target_ref(k, id_map)
                        if nk != k:
                            i_changed = True
                        if nk is not None:
                            new_icons[nk] = v
                    if i_changed:
                        self.config.light_icons = new_icons
                        cfg_stats["light_icons"] = 1

                if self.config.default_open_lights:
                    new_open: List[str] = []
                    o_changed = False
                    for k in self.config.default_open_lights:
                        nk = self._remap_target_ref(k, id_map)
                        if nk != k:
                            o_changed = True
                        if nk is not None and nk not in new_open:
                            new_open.append(nk)
                    if o_changed or len(new_open) != len(self.config.default_open_lights):
                        self.config.default_open_lights = new_open
                        cfg_stats["default_open_lights"] = 1

                if self.config.home_lights:
                    new_hl: List[str] = []
                    hl_changed = False
                    for k in self.config.home_lights:
                        nk = self._remap_target_ref(k, id_map)
                        if nk != k:
                            hl_changed = True
                        if nk is not None and nk not in new_hl:
                            new_hl.append(nk)
                    if hl_changed or len(new_hl) != len(self.config.home_lights):
                        self.config.home_lights = new_hl
                        cfg_stats["home_lights"] = 1

                if self.config.home_order:
                    new_ho: List[str] = []
                    ho_changed = False
                    for k in self.config.home_order:
                        nk = self._remap_target_ref(k, id_map)
                        if nk != k:
                            ho_changed = True
                        if nk is not None and nk not in new_ho:
                            new_ho.append(nk)
                    if ho_changed or len(new_ho) != len(self.config.home_order):
                        self.config.home_order = new_ho
                        cfg_stats["home_order"] = 1

                if self.config.virtual_strips:
                    vs_remapped = 0
                    for vs in self.config.virtual_strips:
                        new_segs: List[VirtualStripSegment] = []
                        v_changed = False
                        for seg in vs.segments:
                            nt = self._remap_target_ref(seg.target_id, id_map)
                            if nt != seg.target_id:
                                v_changed = True
                            if nt is not None:
                                new_segs.append(seg.model_copy(update={"target_id": nt}))
                        if v_changed or len(new_segs) != len(vs.segments):
                            vs.segments = new_segs
                            vs_remapped += 1
                    if vs_remapped:
                        cfg_stats["virtual_strips"] = vs_remapped

                new_last_eff: Dict[str, EffectOverride] = {}
                for k, v in self._last_active_eff.items():
                    nk = self._remap_target_ref(k, id_map)
                    if nk is not None:
                        new_last_eff[nk] = v
                self._last_active_eff = new_last_eff

                for cid in affected_ids:
                    self._ctrl_blackout_tail.pop(cid, None)
                    self._ctrl_prev_enabled.pop(cid, None)
                for c in self.config.controllers:
                    if c.id in affected_ids and c.enabled:
                        self._ctrl_prev_enabled[c.id] = True

            self._sync_auto_groups_unlocked(self.config)
            self._save_config_obj(self.config)
            saved_primary = primary.model_copy(deep=True)
            if saved_secondary is not None:
                saved_secondary = dst.model_copy(deep=True)

        ext_stats = self._remap_external_controller_refs(id_map, affected_ids)
        return {
            "mode": mode,
            "primary": saved_primary,
            "secondary": saved_secondary,
            "removed_id": removed_id,
            "remapped": {**cfg_stats, **ext_stats},
        }

    def upsert_show(self, show: ShowItem) -> ShowItem:
        if show.media_file and show.media_type == "none":
            show.media_type = detect_media_type(show.media_file)
        with self._cfg_lock:
            saved = None
            for idx, existing in enumerate(self.config.shows):
                if existing.id == show.id:
                    self.config.shows[idx] = show
                    self._save_config_obj(self.config)
                    saved = show.model_copy(deep=True)
                    break
            if saved is None:
                self.config.shows.append(show)
                self._save_config_obj(self.config)
                saved = show.model_copy(deep=True)
        with self._state_lock:
            if self._active_show is not None and self._active_show.id == saved.id:
                self._active_show.av_offset_ms = saved.av_offset_ms
                self._active_show.name = saved.name
                self._active_show.private = saved.private
        return saved

    def set_show_av_offset(self, show_id: str, av_offset_ms: int) -> ShowItem:
        """Update and persist a show's A/V offset (ms), taking effect immediately if playing."""
        val = max(-2000, min(2000, int(av_offset_ms)))
        with self._cfg_lock:
            target = next((s for s in self.config.shows if s.id == show_id), None)
            if target is None:
                raise KeyError(f"Show '{show_id}' not found")
            target.av_offset_ms = val
            self._save_config_obj(self.config)
            saved = target.model_copy(deep=True)
        with self._state_lock:
            if self._active_show is not None and self._active_show.id == show_id:
                self._active_show.av_offset_ms = val
        return saved

    def set_show_progress(self, show_id: str, progress: str) -> ShowItem:
        """Update and persist a show's development progress category."""
        val = (progress or "").strip().lower()
        if val not in SHOW_PROGRESS_STAGES:
            raise ValueError(f"Invalid show progress category: {progress}")
        with self._cfg_lock:
            target = next((s for s in self.config.shows if s.id == show_id), None)
            if target is None:
                raise KeyError(f"Show '{show_id}' not found")
            target.progress = val  # type: ignore[assignment]
            self._save_config_obj(self.config)
            return target.model_copy(deep=True)

    def set_show_fseq(self, show_id: str, fseq_file: str) -> ShowItem:
        """Update and persist the .fseq sequence file used by an existing show."""
        fseq_path = os.path.join(self.fseq_dir, fseq_file)
        if not os.path.isfile(fseq_path):
            raise FileNotFoundError(f"FSEQ file not found: {fseq_file}")
        with self._cfg_lock:
            target = next((s for s in self.config.shows if s.id == show_id), None)
            if target is None:
                raise KeyError(f"Show '{show_id}' not found")
            target.fseq_file = fseq_file
            self._save_config_obj(self.config)
            return target.model_copy(deep=True)

    def rename_fseq(self, old_name: str, new_name: str) -> int:
        """Rename a .fseq file on disk and update any shows that reference it."""
        old_path = os.path.join(self.fseq_dir, old_name)
        new_path = os.path.join(self.fseq_dir, new_name)
        if not os.path.isfile(old_path):
            raise FileNotFoundError(f"FSEQ file not found: {old_name}")
        if old_name == new_name:
            return 0
        if os.path.exists(new_path):
            raise FileExistsError(f"A sequence named '{new_name}' already exists")
        os.rename(old_path, new_path)
        updated = 0
        with self._cfg_lock:
            for s in self.config.shows:
                if s.fseq_file == old_name:
                    s.fseq_file = new_name
                    updated += 1
            if updated:
                self._save_config_obj(self.config)
        with self._state_lock:
            if self._active_show is not None and self._active_show.fseq_file == old_name:
                self._active_show.fseq_file = new_name
        return updated

    def rename_media(self, old_name: str, new_name: str) -> int:
        """Rename a media file on disk and update any shows that reference it."""
        old_path = os.path.join(self.media_dir, old_name)
        new_path = os.path.join(self.media_dir, new_name)
        if not os.path.isfile(old_path):
            raise FileNotFoundError(f"Media file not found: {old_name}")
        if old_name == new_name:
            return 0
        if os.path.exists(new_path):
            raise FileExistsError(f"A media file named '{new_name}' already exists")
        os.rename(old_path, new_path)
        new_type = detect_media_type(new_name)
        updated = 0
        with self._cfg_lock:
            for s in self.config.shows:
                if s.media_file == old_name:
                    s.media_file = new_name
                    s.media_type = new_type
                    updated += 1
            if updated:
                self._save_config_obj(self.config)
        with self._state_lock:
            if self._active_show is not None and self._active_show.media_file == old_name:
                self._active_show.media_file = new_name
                self._active_show.media_type = new_type
            if self._active_media is not None and self._active_media.get("filename") == old_name:
                self._active_media["filename"] = new_name
                self._active_media["media_type"] = new_type
        for plugin in self.plugins.all_active_plugins:
            try:
                plugin.on_media_renamed(old_name, new_name)
            except Exception as exc:
                logger.warning("Plugin '%s' failed updating media refs (%s -> %s): %s", plugin.meta.id, old_name, new_name, exc)
        return updated

    def delete_show(self, show_id: str) -> bool:
        with self._cfg_lock:
            before = len(self.config.shows)
            self.config.shows = [s for s in self.config.shows if s.id != show_id]
            changed = len(self.config.shows) != before
            if changed:
                self._save_config_obj(self.config)
            return changed

    # ------------------------------------------------------------------
    # Status & Real-Time Coordinator Loop
    # ------------------------------------------------------------------
    def get_status(self) -> Dict[str, object]:
        cfg = self.get_config()
        with self._state_lock:
            mode = self._mode
            active = self._active_show.model_dump() if self._active_show else None
            active_media = dict(self._active_media) if self._active_media else None
            pos = round(self._show_pos_sec, 2)
            dur = round(self._show_duration_sec, 2)
            paused = self._paused
            loop = self._loop_show
            if mode == "idle" and active_media is not None:
                pos = round(float(active_media.get("position_sec") or 0.0), 2)
                dur = round(float(active_media.get("duration_sec") or 0.0), 2)
                paused = bool(active_media.get("paused", False))
                loop = bool(active_media.get("loop", False))
            fps = round(self._show_fps, 1)
            media_synced = self._media_synced
            sp_active = self._playback_static_active
            sp_source = self._playback_static_source
            sp_overrides = len(self._playback_static_overrides)
            sp_rev = self._playback_static_rev

        bridge_st = self.ddp_bridge.get_status()
        bridge_st["enabled"] = self.security.is_ddp_bridge_enabled()
        eff_mode = "bridge" if (mode == "idle" and bridge_st["active"]) else mode
        idle_eff_fps = float(self._compute_idle_fps(cfg))
        eff_fps = (
            fps
            if (mode == "show" or mode in self.plugins.playback_modes)
            else (bridge_st["rx_fps"] if eff_mode == "bridge" else idle_eff_fps)
        )
        seq_pm = self.plugins.playback_modes.get("sequencer")
        seq_status = (
            seq_pm.get_playback_status()
            if seq_pm is not None
            else {
                "active": False,
                "paused": False,
                "project_id": "",
                "pos_ms": 0.0,
                "live_output": False,
                "loop": False,
            }
        )

        return {
            "mode": eff_mode,
            "idle_mode": cfg.idle_mode,
            "active_scene_id": self._active_scene_id,
            "custom_effects_count": self._count_custom_effects(cfg),
            "active_show": active,
            "active_media": active_media,
            "static_playback": {
                "active": sp_active,
                "source": sp_source,
                "mode": cfg.show_static_lights_mode,
                "dim_pct": cfg.show_static_lights_dim_pct,
                "exclude_private": cfg.show_static_lights_exclude_private,
                "overrides_count": sp_overrides,
                "rev": sp_rev,
            },
            "sequencer": seq_status,
            "calibration_active": self._calib_driver is not None,
            "audio_calibration_active": self._audio_calib_active,
            "active_audio_sink": self.audio.get_active_sink_cached(),
            "position_sec": pos,
            "duration_sec": dur,
            "paused": paused,
            "loop": loop,
            "fps": eff_fps,
            "bridge": bridge_st,
            "media_synced": media_synced,
            "mpv_available": self.media.available,
            "media_backend": self.media.backend_name,
            "global_brightness": cfg.global_brightness,
            "gamma": cfg.gamma,
            "lookahead_ms": cfg.lookahead_ms,
            "av_offset_ms": cfg.av_offset_ms,
            "media_audio_delay_ms": cfg.media_audio_delay_ms,
            "volume": cfg.volume,
            "packets_sent": self.streamer.packets_sent,
            "frames_sent": self.streamer.frames_sent,
            "controller_frames_sent": dict(getattr(self.streamer, "controller_frames_sent", {})),
            "sync_requests": self.time_sync.requests_handled,
            "sync_auth_requests": self.time_sync.auth_requests_handled,
            "sync_auth_errors": self.time_sync.auth_errors,
            "security": self.security.get_public_status(),
            "rate_limited_controllers": self.scheduler.get_rate_limited_controllers(),
            "master_clock_ms": master_clock_ms(),
        }

    def _run_loop(self) -> None:
        while not self._stop.is_set():
            try:
                with self._state_lock:
                    mode = self._mode
                    show = self._active_show.model_copy(deep=True) if self._active_show else None
                    cmd_seq = self._command_seq
                    calib_fn = self._calib_driver

                if calib_fn is not None:
                    self._run_calibration_step(calib_fn)
                elif mode in self.plugins.playback_modes:
                    self.plugins.playback_modes[mode].run_playback_session(cmd_seq)
                elif mode == "show" and show is not None:
                    self._run_show_session(show, cmd_seq)
                else:
                    ce_prov = self.plugins.custom_effect_provider
                    if ce_prov is not None and ce_prov.run_live_preview_step():
                        pass
                    else:
                        self._run_idle_step()
            except Exception:
                logger.exception("Unhandled error in ShowEngine loop; recovering")
                with self._state_lock:
                    if self._mode != "idle":
                        self._mode = "idle"
                        self._active_show = None
                        self._paused = False
                        self._media_synced = False
                self._reconcile_playback_static_mode(restore=True)
                self._stop.wait(timeout=0.05)
