"""Main Show Orchestration Engine for TetraManager (TetraLED).

Handles:
- Persistent JSON config loading/saving
- Seamless switching between xLights .fseq shows (with synced audio/HDMI video)
  and default ambient Warm White + Light Shimmer mode
- Lookahead timestamped DDP streaming with PLL media-clock locking
"""

from __future__ import annotations

import gc
import json
import logging
import math
import os
import threading
import time
import uuid
from collections import deque
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple

import numpy as np

from .acme_tls import TlsCertificateRouter
from .controller_mgr import ControllerManager
from .ddp_bridge import DdpBridgeReceiver
from .ddp_streamer import DdpStreamer, build_brightness_gamma_lut
from .effects import (
    ShimmerEffect,
    WarmWhiteShimmerEffect,
    render_chase_strobe_controller,
    render_fast_chase_controller,
    render_rainbow_controller,
    render_solid_controller,
    render_strip_preview_controller,
    render_sync_strobe_controller,
)
from .fseq import FseqReader
from .hue_streamer import HueEntertainmentStreamer, rgbcct_to_hue_xy_bri, warmth_to_mirek
from .kasa_manager import KasaManager, rgb_to_kasa_hsv, warmth_to_kelvin
from .media_player import MpvMediaPlayer, detect_media_type
from .models import (
    AUTO_STRIP_TYPE_GROUP_NAMES,
    AppConfig,
    ControllerConfig,
    CustomEffectDef,
    EffectOverride,
    HueChannelConfig,
    HueConfig,
    KasaConfig,
    KasaDeviceConfig,
    LightGroup,
    SceneGroupState,
    SceneItem,
    SceneLightState,
    ShowItem,
    SHOW_PROGRESS_STAGES,
    StripConfig,
    TransitionConfig,
)
from .custom_effects import render_custom_effect
from .security import SecurityManager, VALID_SEC_MODES
from .sequencer_effects import ShaderStateBox
from .sequencer_engine import SequencerManager
from .time_sync import TimeSyncServer, master_clock_ms, master_clock_us

logger = logging.getLogger(__name__)


class IncandescentFader:
    """Physically inspired incandescent dimmer envelope for On/Off buttons and brightness sliders.

    - Power OFF: ~550 ms filament cool-down (perceptual ramp mapped via level^2.2 to linear optical PWM)
    - Power ON:  ~280 ms filament warm-up (perceptual ramp mapped via level^2.2 to linear optical PWM)
    - Brightness sliders: snappy exponential smoothing (tau ~38 ms; ~95% settled in ~115 ms)
    """

    POWER_OFF_SEC: float = 0.55
    POWER_ON_SEC: float = 0.28
    SLIDER_TAU_SEC: float = 0.010
    OPTICAL_GAMMA: float = 2.2

    def __init__(self) -> None:
        self._power: Dict[str, float] = {}
        self._slider: Dict[str, float] = {}

    def step_power(
        self,
        key: str,
        is_on: bool,
        dt_sec: float,
        on_sec: Optional[float] = None,
        off_sec: Optional[float] = None,
    ) -> float:
        """Advance power state for `key` and return linear optical gain in [0.0, 1.0]."""
        target = 1.0 if is_on else 0.0
        cur = self._power.get(key)
        if cur is None:
            self._power[key] = target
            return target
        dt = max(0.0, min(0.15, float(dt_sec)))
        eff_on = self.POWER_ON_SEC if on_sec is None else max(0.0, float(on_sec))
        eff_off = self.POWER_OFF_SEC if off_sec is None else max(0.0, float(off_sec))
        if target > cur:
            cur = 1.0 if eff_on <= 0.001 else min(1.0, cur + dt / eff_on)
        elif target < cur:
            cur = 0.0 if eff_off <= 0.001 else max(0.0, cur - dt / eff_off)
        self._power[key] = cur
        if cur <= 0.0:
            return 0.0
        if cur >= 1.0:
            return 1.0
        return cur ** self.OPTICAL_GAMMA

    def sync_power(self, key: str, is_on: bool) -> None:
        """Snap power tracker (used when native Hue hardware handles the transition directly)."""
        self._power[key] = 1.0 if is_on else 0.0

    def step_slider(
        self,
        key: str,
        target_val: float,
        dt_sec: float,
        min_val: float = 0.0,
        max_val: float = 255.0,
    ) -> float:
        """Advance brightness slider state with snappy exponential smoothing."""
        target = max(min_val, min(max_val, float(target_val)))
        cur = self._slider.get(key)
        if cur is None:
            self._slider[key] = target
            return target
        diff = target - cur
        if abs(diff) <= 0.25:
            cur = target
        else:
            dt = max(0.0, min(0.15, float(dt_sec)))
            alpha = 1.0 - math.exp(-dt / self.SLIDER_TAU_SEC)
            cur = cur + diff * alpha
            if abs(target - cur) <= 0.25:
                cur = target
        cur = max(min_val, min(max_val, cur))
        self._slider[key] = cur
        return cur

    def sync_slider(self, key: str, val: float) -> None:
        self._slider[key] = float(val)

    def has_active_power_fade(self, key: str, is_on: bool) -> bool:
        cur = self._power.get(key)
        if cur is None:
            return False
        target = 1.0 if is_on else 0.0
        return abs(cur - target) > 1e-4

    def has_active_slider_fade(self, key: str, target_val: float) -> bool:
        cur = self._slider.get(key)
        if cur is None:
            return False
        return abs(cur - float(target_val)) > 0.25


class ShowEngine:
    def __init__(self, base_dir: str, http_port: int = 8080) -> None:
        self.base_dir = base_dir
        self.config_path = os.path.join(base_dir, "config", "settings.json")
        self.fseq_dir = os.path.join(base_dir, "data", "fseq")
        self.media_dir = os.path.join(base_dir, "data", "media")

        os.makedirs(os.path.dirname(self.config_path), exist_ok=True)
        os.makedirs(self.fseq_dir, exist_ok=True)
        os.makedirs(self.media_dir, exist_ok=True)

        self._cfg_lock = threading.RLock()
        self._disk_save_lock = threading.Lock()
        self._disk_pending_lock = threading.Lock()
        self._disk_wake = threading.Event()
        self._pending_disk_rev: int = 0
        self._pending_disk_payload: Optional[str] = None
        self._pending_disk_due_mono: float = 0.0
        self._disk_thread: Optional[threading.Thread] = None
        self._cfg_rev: int = 0
        self._disk_rev_written: int = 0
        self.config: AppConfig = self._load_config()
        self.security = SecurityManager(base_dir=base_dir)
        self.tls_router = TlsCertificateRouter(
            base_dir=base_dir,
            get_domain_config=self.security.get_domain_config,
        )

        self.time_sync = TimeSyncServer(security=self.security)
        self.streamer = DdpStreamer(
            security=self.security,
            epoch_id=self.time_sync.epoch_id,
        )
        self._tx_lock = threading.Lock()
        self.shimmer_effect = WarmWhiteShimmerEffect()
        self.rich_shimmer_effect = ShimmerEffect()
        self.media = MpvMediaPlayer(
            video_output=self.config.hdmi_video_output,
            black_screen=self.config.hdmi_black_screen,
            audio_delay_ms=self.config.media_audio_delay_ms,
        )
        self.hue = HueEntertainmentStreamer(get_hue_config=self.get_hue_config_snapshot)
        self.kasa = KasaManager(
            get_kasa_config=self.get_kasa_config_snapshot,
            get_credentials=self.security.get_kasa_credentials,
        )
        self.ddp_bridge = DdpBridgeReceiver(
            on_frame=self._on_bridge_frame,
            idle_timeout_sec=float(self.config.bridge_idle_timeout_sec),
            is_ip_allowed=self.security.is_ddp_bridge_ip_allowed,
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
        self._mode: str = "idle"  # "idle" | "show"
        self._active_show: Optional[ShowItem] = None
        self._loop_show: bool = False
        self._paused: bool = False
        self._show_pos_sec: float = 0.0
        self._show_duration_sec: float = 0.0
        self._show_fps: float = 40.0
        self._media_synced: bool = False
        self._command_seq: int = 0
        self._pending_seek: Optional[float] = None
        self._idle_next_target_us: int = 0
        self._idle_last_fps: int = 0
        self._idle_tick: int = 0
        self._idle_last_hue_us: int = 0
        self._idle_last_kasa_us: int = 0
        self._idle_shimmer_frame: int = 0
        self._active_scene_id: str = ""
        self._was_bridge_active: bool = False
        self._idle_fade_start_mono: float = 0.0
        self._fader = IncandescentFader()
        self._last_idle_fade_mono: float = 0.0
        self._last_hue_fade_mono: float = 0.0
        self._last_active_eff: Dict[str, EffectOverride] = {}
        self._ctrl_blackout_tail: Dict[str, int] = {}

        # Live strip/zone visual preview overrides (keyed by controller_id)
        self._preview_lock = threading.Lock()
        self._preview_overrides: Dict[str, Dict[str, Any]] = {}

        # Browser xLights-replica Sequencer & 3D Spatial Mapper hooks
        self.sequencer = SequencerManager(base_dir=base_dir)
        self._preview_callback: Optional[Callable[[int, bytes, int, bool], None]] = None
        self._seq_live_output: bool = True
        self._seq_pos_ms: float = 0.0
        self._seq_base_mono: float = 0.0
        self._seq_loop: bool = False
        self._seq_loop_start_ms: int = 0
        self._seq_loop_end_ms: int = 0
        self._seq_seek_ms: Optional[float] = None
        self._seq_session_project_id: str = ""
        self._seq_session_media_file: Optional[str] = None
        self._seq_wake = threading.Event()
        # Effect Studio live room preview + optional Browser Mic / Synthetic BPM audio bridge
        self._studio_preview_lock = threading.Lock()
        self._studio_preview_active: bool = False
        self._studio_preview_effect: Optional[CustomEffectDef] = None
        self._studio_preview_target: str = "all"
        self._studio_preview_start_mono: float = 0.0
        self._studio_preview_last_ws_mono: float = 0.0
        self._studio_preview_cb: Optional[Callable[[bytes], None]] = None
        self._home_shader_states: Dict[str, ShaderStateBox] = {}
        self._mic_lock = threading.Lock()
        self._mic_audio: Dict[str, Any] = {}
        self._mic_updated_mono: float = 0.0
        self._idle_wake = threading.Event()
        self._interactive_until_mono: float = 0.0
        self._idle_sent_targets: Deque[int] = deque(maxlen=32)
        self._seq_frame_lock = threading.Lock()
        self._seq_sent_targets: Deque[int] = deque(maxlen=24)
        self._calib_driver: Optional[Callable[[float, AppConfig], Optional[bytes]]] = None

        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def set_preview_callback(self, cb: Optional[Callable[[int, bytes, int, bool], None]]) -> None:
        self._preview_callback = cb

    def set_calibration_driver(self, fn: Optional[Callable[[float, AppConfig], Optional[bytes]]]) -> None:
        """Install/clear a live 3D mapping calibration frame generator on the real-time loop."""
        with self._state_lock:
            self._calib_driver = fn
            if fn is not None and self._mode in ("show", "sequencer"):
                self._mode = "idle"
                self._active_show = None
                self._paused = False
                self._command_seq += 1
        if fn is not None:
            self._seq_wake.set()
            self.media.stop()

    def sequencer_play(
        self,
        project_id: Optional[str] = None,
        start_ms: Optional[float] = None,
        loop: bool = False,
        loop_start_ms: int = 0,
        loop_end_ms: int = 0,
        live_output: Optional[bool] = None,
    ) -> Dict[str, Any]:
        proj = self.sequencer.get_active_project()
        if project_id and (proj is None or proj.id != project_id):
            proj = self.sequencer.load_project(project_id)
            self.sequencer.set_active_project(proj)
        if proj is None:
            raise ValueError("No active sequence project loaded")
        with self._state_lock:
            self._calib_driver = None
            self._active_show = None
            self._mode = "sequencer"
            self._paused = False
            self._seq_loop = bool(loop)
            self._seq_loop_start_ms = max(0, int(loop_start_ms or 0))
            self._seq_loop_end_ms = max(0, int(loop_end_ms or 0))
            if live_output is not None:
                self._seq_live_output = bool(live_output)
            if start_ms is not None:
                self._seq_pos_ms = max(0.0, min(float(proj.duration_ms), float(start_ms)))
            self._seq_base_mono = time.monotonic() - (self._seq_pos_ms / 1000.0)
            self._seq_seek_ms = None
            self._seq_sent_targets.clear()
            self._show_pos_sec = self._seq_pos_ms / 1000.0
            self._show_duration_sec = proj.duration_ms / 1000.0
            self._show_fps = float(proj.fps)
            self._command_seq += 1
            pos_out = self._seq_pos_ms
            live_out = self._seq_live_output
        self._seq_wake.set()
        return {
            "ok": True,
            "project_id": proj.id,
            "pos_ms": round(pos_out, 2),
            "paused": False,
            "active": True,
            "live_output": live_out,
        }

    def sequencer_pause(
        self,
        paused: bool = True,
        pos_ms: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Real-time (<10 ms) pause/resume of the active Sequencer session.

        - Pausing keeps `_mode == 'sequencer'` (freezing room LEDs & Hue on the exact paused
          frame instead of dumping back to ambient idle), immediately pauses VLC/mpv, fires an
          immediate non-timestamped DDP latch + overwrites any still-future ESP32 jitter-buffer
          slots, flushes Hue's DTLS queue, and pushes a `flags=0` frozen preview frame.
        - Resuming unpauses VLC/mpv in-place and wakes the render loop in <1 ms (falling back
          to `sequencer_play` if no session is active or the project/media changed).
        """
        proj = self.sequencer.get_active_project()

        if paused:
            with self._state_lock:
                in_seq = self._mode == "sequencer"
                was_playing = in_seq and not self._paused
                if was_playing and self._seq_base_mono > 0.0:
                    frozen_ms = (time.monotonic() - self._seq_base_mono) * 1000.0
                elif pos_ms is not None:
                    frozen_ms = float(pos_ms)
                else:
                    frozen_ms = float(self._seq_pos_ms)

                if proj is not None:
                    frozen_ms = max(0.0, min(float(proj.duration_ms), frozen_ms))
                else:
                    frozen_ms = max(0.0, frozen_ms)

                self._paused = True
                self._seq_pos_ms = frozen_ms
                self._seq_base_mono = time.monotonic() - (frozen_ms / 1000.0)
                self._show_pos_sec = frozen_ms / 1000.0
                do_live = self._seq_live_output
            self._seq_wake.set()

            if in_seq and self.media.is_running():
                self.media.pause(True)

            if proj is not None:
                cfg = self.get_config()
                rgb_u8, fseq_bytes, _ = self.sequencer.render_frame(proj, frozen_ms, cfg)
                with self._seq_frame_lock:
                    with self._state_lock:
                        still_paused = self._paused or self._mode != "sequencer"
                    if still_paused:
                        if do_live:
                            self._freeze_sequencer_frame(fseq_bytes)
                        if self._preview_callback is not None:
                            self._preview_callback(int(round(frozen_ms)), rgb_u8.tobytes(), 0, True)

            return {
                "ok": True,
                "paused": True,
                "active": in_seq,
                "pos_ms": round(frozen_ms, 2),
            }

        # Resume path (`paused=False`)
        if proj is None:
            raise ValueError("No active sequence project loaded")

        pending_seek: Optional[float] = None
        with self._state_lock:
            can_resume = (
                self._mode == "sequencer"
                and proj.id == self._seq_session_project_id
                and (proj.media_file or None) == self._seq_session_media_file
            )
            if can_resume:
                if pos_ms is not None:
                    clamped = max(0.0, min(float(proj.duration_ms), float(pos_ms)))
                    if abs(clamped - self._seq_pos_ms) > 35.0:
                        self._seq_pos_ms = clamped
                        self._seq_seek_ms = clamped
                resume_ms = self._seq_pos_ms
                self._seq_base_mono = time.monotonic() - (resume_ms / 1000.0)
                self._show_pos_sec = resume_ms / 1000.0
                self._paused = False
                pending_seek = self._seq_seek_ms
                self._seq_seek_ms = None

        if can_resume:
            if pending_seek is not None and self.media.is_running():
                self.media.seek(pending_seek / 1000.0)
            if self.media.is_running():
                self.media.pause(False)
            self._seq_wake.set()
            return {
                "ok": True,
                "paused": False,
                "active": True,
                "pos_ms": round(resume_ms, 2),
            }

        return self.sequencer_play(start_ms=pos_ms)

    def sequencer_stop(self, keep_pos: bool = True) -> None:
        with self._state_lock:
            if self._mode == "sequencer":
                self._mode = "idle"
                self._paused = False
                if not keep_pos:
                    self._seq_pos_ms = 0.0
                self._seq_sent_targets.clear()
                self._command_seq += 1
        self._seq_wake.set()
        self.media.stop()

    def sequencer_set_live_output(self, enabled: bool) -> bool:
        with self._state_lock:
            self._seq_live_output = bool(enabled)
            return self._seq_live_output

    def sequencer_scrub(
        self,
        t_ms: float,
        live_output: Optional[bool] = None,
        push_preview: bool = True,
    ) -> Dict[str, Any]:
        """Render an exact timestamp immediately for silky scrubbing & live parameter editing."""
        proj = self.sequencer.get_active_project()
        if proj is None:
            return {"ok": False, "error": "No active sequence project"}
        clamped_ms = max(0.0, min(float(proj.duration_ms), float(t_ms)))
        with self._state_lock:
            self._seq_pos_ms = clamped_ms
            in_seq = self._mode == "sequencer"
            if in_seq:
                self._seq_seek_ms = clamped_ms
                self._seq_base_mono = time.monotonic() - (clamped_ms / 1000.0)
                self._show_pos_sec = clamped_ms / 1000.0
            if live_output is not None:
                self._seq_live_output = bool(live_output)
            do_live = self._seq_live_output
            is_playing = in_seq and not self._paused
        if in_seq:
            self._seq_wake.set()

        cfg = self.get_config()
        rgb_u8, fseq_bytes, layout = self.sequencer.render_frame(proj, clamped_ms, cfg)
        if not is_playing:
            with self._seq_frame_lock:
                if push_preview and self._preview_callback is not None:
                    self._preview_callback(int(round(clamped_ms)), rgb_u8.tobytes(), 0, True)
                if do_live:
                    self._freeze_sequencer_frame(fseq_bytes)
        elif push_preview and self._preview_callback is not None:
            self._preview_callback(int(round(clamped_ms)), rgb_u8.tobytes(), 1, True)
        return {"ok": True, "t_ms": clamped_ms, "total_leds": layout.total_leds}

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    def start(self) -> None:
        self.time_sync.start()
        self.controllers.start()
        self.hue.start()
        self.kasa.start()
        self.tls_router.start_auto_renew()
        self.ddp_bridge.start()
        self.media.start()
        self._stop.clear()
        self._disk_thread = threading.Thread(
            target=self._disk_writer_loop, name="ConfigDiskWriter", daemon=True
        )
        self._disk_thread.start()
        self._thread = threading.Thread(
            target=self._run_loop, name="ShowEngine", daemon=True
        )
        self._thread.start()
        logger.info("ShowEngine started (idle_mode=%s)", self.config.idle_mode)

    def stop(self) -> None:
        self._stop.set()
        self._seq_wake.set()
        self._idle_wake.set()
        self._disk_wake.set()
        self.media.shutdown()
        self.ddp_bridge.stop()
        if self._thread:
            self._thread.join(timeout=3.0)
            self._thread = None
        if self._disk_thread:
            self._disk_thread.join(timeout=3.0)
            self._disk_thread = None
        self.flush_pending_config_save()
        self.hue.stop()
        self.kasa.stop()
        self.tls_router.stop_auto_renew()
        self.controllers.stop()
        self.time_sync.stop()
        self.streamer.close()

    def _notify_interactive_control(self, window_sec: float = 0.45) -> None:
        """Temporarily switch idle LED streaming to ultra-low-latency immediate mode during slider drags."""
        deadline = time.monotonic() + max(0.15, float(window_sec))
        if deadline > self._interactive_until_mono:
            self._interactive_until_mono = deadline
        self._idle_wake.set()

    # ------------------------------------------------------------------
    # Config persistence (power-cut safe atomic write + fsync + backup)
    # ------------------------------------------------------------------
    def _load_config(self) -> AppConfig:
        bak_path = self.config_path + ".bak"
        for cand in (self.config_path, bak_path):
            if os.path.isfile(cand):
                try:
                    with open(cand, "r", encoding="utf-8") as f:
                        raw = json.load(f)
                    cfg = AppConfig(**raw)
                    auto_res = self._sync_auto_groups_unlocked(cfg)
                    if cand == bak_path:
                        logger.warning(
                            "Primary %s was unreadable after power loss; restored from %s",
                            self.config_path,
                            bak_path,
                        )
                        self._save_config_obj(cfg)
                    elif auto_res["changed"]:
                        self._save_config_obj(cfg)
                    return cfg
                except Exception as exc:
                    logger.warning("Failed to load %s (%s)", cand, exc)
        logger.warning("No valid settings file found; initializing defaults")
        cfg = AppConfig(auto_groups_initialized=True)
        self._save_config_obj(cfg)
        return cfg

    def _next_config_payload_unlocked(self, cfg: AppConfig) -> Tuple[int, str]:
        self._cfg_rev += 1
        return self._cfg_rev, cfg.model_dump_json(indent=2)

    def _write_config_payload(self, rev: int, payload: str) -> None:
        with self._disk_save_lock:
            if rev <= self._disk_rev_written:
                return
            tmp = self.config_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(payload)
                f.flush()
                os.fsync(f.fileno())
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, self.config_path)
            try:
                os.chmod(self.config_path, 0o600)
            except OSError:
                pass
            # Keep a fsynced backup copy so a mid-write power cut can never wipe saved light states
            bak_tmp = self.config_path + ".bak.tmp"
            try:
                with open(bak_tmp, "w", encoding="utf-8") as bf:
                    bf.write(payload)
                    bf.flush()
                    os.fsync(bf.fileno())
                try:
                    os.chmod(bak_tmp, 0o600)
                except OSError:
                    pass
                os.replace(bak_tmp, self.config_path + ".bak")
                try:
                    os.chmod(self.config_path + ".bak", 0o600)
                except OSError:
                    pass
            except OSError:
                pass
            # Fsync directory entry so the atomic rename is durable across sudden power cuts
            try:
                dir_fd = os.open(os.path.dirname(self.config_path) or ".", os.O_RDONLY)
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
            except OSError:
                pass
            self._disk_rev_written = rev

    def _persist_config_payload(self, rev: int, payload: str, defer_save: bool = False) -> None:
        if not defer_save:
            self._write_config_payload(rev, payload)
            return
        with self._disk_pending_lock:
            if rev >= self._pending_disk_rev:
                self._pending_disk_rev = rev
                self._pending_disk_payload = payload
                self._pending_disk_due_mono = time.monotonic() + 0.35
        if self._disk_thread is not None and self._disk_thread.is_alive():
            self._disk_wake.set()
        else:
            # Engine loop not started (e.g., direct unit tests): persist synchronously
            self._write_config_payload(rev, payload)

    def flush_pending_config_save(self) -> None:
        with self._disk_pending_lock:
            rev = self._pending_disk_rev
            payload = self._pending_disk_payload
            self._pending_disk_payload = None
            self._pending_disk_due_mono = 0.0
        if payload is not None and rev > 0:
            self._write_config_payload(rev, payload)

    def _disk_writer_loop(self) -> None:
        """Coalesces rapid live slider updates into durable power-cut-safe disk writes."""
        while not self._stop.is_set():
            with self._disk_pending_lock:
                has_pending = self._pending_disk_payload is not None
                due = self._pending_disk_due_mono
            if not has_pending:
                self._disk_wake.wait(timeout=1.0)
                self._disk_wake.clear()
                continue
            rem = due - time.monotonic()
            if rem > 0.005:
                self._disk_wake.wait(timeout=min(rem, 0.5))
                self._disk_wake.clear()
                continue
            self.flush_pending_config_save()
        self.flush_pending_config_save()

    def _save_config_obj(self, cfg: AppConfig, defer_save: bool = False) -> None:
        rev, payload = self._next_config_payload_unlocked(cfg)
        self._persist_config_payload(rev, payload, defer_save=defer_save)

    def save_config(self) -> None:
        with self._cfg_lock:
            self._save_config_obj(self.config)

    def get_config(self) -> AppConfig:
        with self._cfg_lock:
            return self.config.model_copy(deep=True)

    def get_controllers_snapshot(self) -> List[ControllerConfig]:
        with self._cfg_lock:
            return [c.model_copy(deep=True) for c in self.config.controllers]

    def get_hue_config_snapshot(self) -> HueConfig:
        with self._cfg_lock:
            return self.config.hue.model_copy(deep=True)

    def update_hue_config(self, updates: dict) -> HueConfig:
        with self._cfg_lock:
            prev_by_lid = {c.light_id: c for c in self.config.hue.channels if c.light_id}
            prev_by_ch = {c.channel_id: c for c in self.config.hue.channels}
            merged = self.config.hue.model_dump()
            for k, v in updates.items():
                if k in merged and v is not None:
                    merged[k] = v
            new_hue = HueConfig(**merged)
            # Preserve per-bulb effect overrides when areas/lights are refreshed without effect fields
            for ch in new_hue.channels:
                prev = prev_by_lid.get(ch.light_id) if ch.light_id else None
                if prev is None:
                    cand = prev_by_ch.get(ch.channel_id)
                    if cand is not None and cand.in_entertainment == ch.in_entertainment:
                        prev = cand
                if ch.effect is None and prev is not None and prev.effect is not None:
                    ch.effect = prev.effect.model_copy(deep=True)
                if ch.transition is None and prev is not None and prev.transition is not None:
                    ch.transition = prev.transition.model_copy(deep=True)
            self.config.hue = new_hue
            self._sync_auto_groups_unlocked(self.config)
            self._save_config_obj(self.config)
            saved = self.config.hue.model_copy(deep=True)
        self.hue.notify_config_changed()
        self._sync_extra_hue_static_snapshot()
        return saved

    @staticmethod
    def _normalize_effect(effect: Optional[EffectOverride], clear_effect: bool = False) -> Optional[EffectOverride]:
        if clear_effect or effect is None or not effect.mode or effect.mode == "global":
            return None
        return effect

    @staticmethod
    def _normalize_transition(
        transition: Optional[TransitionConfig], clear_transition: bool = False
    ) -> Optional[TransitionConfig]:
        if clear_transition or transition is None:
            return None
        if transition.on_ms is None and transition.off_ms is None:
            return None
        return transition

    def update_hue_channel(
        self,
        channel_id: int,
        power: Optional[bool] = None,
        brightness: Optional[int] = None,
        name: Optional[str] = None,
        effect: Optional[EffectOverride] = None,
        clear_effect: bool = False,
        transition: Optional[TransitionConfig] = None,
        clear_transition: bool = False,
        private: Optional[bool] = None,
        defer_save: bool = False,
    ) -> HueConfig:
        with self._cfg_lock:
            ch = next((c for c in self.config.hue.channels if c.channel_id == channel_id), None)
            if ch is None:
                raise KeyError(f"Hue channel {channel_id} not found")
            if power is not None:
                ch.power = bool(power)
            if brightness is not None:
                ch.brightness = max(0, min(255, int(brightness)))
            if name is not None:
                ch.name = str(name).strip() or ch.name
            if clear_effect or effect is not None:
                ch.effect = self._normalize_effect(effect, clear_effect)
            if clear_transition or transition is not None:
                ch.transition = self._normalize_transition(transition, clear_transition)
            if private is not None:
                ch.private = bool(private)
            rev, payload = self._next_config_payload_unlocked(self.config)
            saved = self.config.hue.model_copy(deep=True)
        if defer_save or brightness is not None or clear_effect or effect is not None:
            self._notify_interactive_control()
        elif power is not None:
            self._idle_wake.set()
        self._sync_extra_hue_static_snapshot()
        self._persist_config_payload(rev, payload, defer_save=defer_save)
        return saved

    def get_kasa_config_snapshot(self) -> KasaConfig:
        with self._cfg_lock:
            return self.config.kasa.model_copy(deep=True)

    def update_kasa_config(self, updates: dict) -> KasaConfig:
        with self._cfg_lock:
            prev_by_id = {d.id: d for d in self.config.kasa.devices}
            merged = self.config.kasa.model_dump()
            for k, v in updates.items():
                if k in merged and v is not None:
                    merged[k] = v
            new_kasa = KasaConfig(**merged)
            for dev in new_kasa.devices:
                prev = prev_by_id.get(dev.id)
                if dev.effect is None and prev is not None and prev.effect is not None:
                    dev.effect = prev.effect.model_copy(deep=True)
                if dev.transition is None and prev is not None and prev.transition is not None:
                    dev.transition = prev.transition.model_copy(deep=True)
            self.config.kasa = new_kasa
            self._sync_auto_groups_unlocked(self.config)
            self._save_config_obj(self.config)
            saved = self.config.kasa.model_copy(deep=True)
        self.kasa.notify_config_changed()
        self._sync_kasa_static_snapshot()
        return saved

    def update_kasa_device(
        self,
        device_id: str,
        power: Optional[bool] = None,
        brightness: Optional[int] = None,
        name: Optional[str] = None,
        effect: Optional[EffectOverride] = None,
        clear_effect: bool = False,
        transition: Optional[TransitionConfig] = None,
        clear_transition: bool = False,
        private: Optional[bool] = None,
        defer_save: bool = False,
    ) -> KasaConfig:
        with self._cfg_lock:
            dev = next((d for d in self.config.kasa.devices if d.id == device_id), None)
            if dev is None:
                raise KeyError(f"Kasa device '{device_id}' not found")
            if power is not None:
                dev.power = bool(power)
            if brightness is not None:
                dev.brightness = max(0, min(255, int(brightness)))
            if name is not None:
                dev.name = str(name).strip() or dev.name
            if clear_effect or effect is not None:
                dev.effect = self._normalize_effect(effect, clear_effect)
            if clear_transition or transition is not None:
                dev.transition = self._normalize_transition(transition, clear_transition)
            if private is not None:
                dev.private = bool(private)
            rev, payload = self._next_config_payload_unlocked(self.config)
            saved = self.config.kasa.model_copy(deep=True)
        self._sync_kasa_static_snapshot()
        self._persist_config_payload(rev, payload, defer_save=defer_save)
        return saved

    def delete_kasa_device(self, device_id: str) -> bool:
        with self._cfg_lock:
            before = len(self.config.kasa.devices)
            self.config.kasa.devices = [d for d in self.config.kasa.devices if d.id != device_id]
            changed = len(self.config.kasa.devices) != before
            if changed:
                self._sync_auto_groups_unlocked(self.config)
                self._save_config_obj(self.config)
        if changed:
            self.kasa.notify_config_changed()
        return changed

    def update_settings(self, updates: dict, defer_save: bool = False) -> AppConfig:
        with self._cfg_lock:
            merged = self.config.model_dump()
            for key, val in updates.items():
                if key in merged and key not in (
                    "controllers",
                    "shows",
                    "groups",
                    "scenes",
                    "auto_groups_initialized",
                    "dismissed_auto_groups",
                ):
                    if key in ("warm_white", "shimmer") and isinstance(val, dict):
                        merged[key].update(val)
                    else:
                        merged[key] = val
            self.config = AppConfig(**merged)
            if "node_frame_interp" in updates:
                for c in self.config.controllers:
                    c.frame_interp = bool(self.config.node_frame_interp)
            self.media.video_output = self.config.hdmi_video_output
            self.media.set_black_screen(self.config.hdmi_black_screen)
            self.media.set_volume(self.config.volume)
            self.media.set_audio_delay_ms(self.config.media_audio_delay_ms)
            self.ddp_bridge.idle_timeout_sec = float(self.config.bridge_idle_timeout_sec)
            if "idle_mode" in updates:
                self.ddp_bridge.clear_active()
                self._was_bridge_active = False
                self._idle_fade_start_mono = 0.0
                self._active_scene_id = ""
            rev, payload = self._next_config_payload_unlocked(self.config)
            saved = self.config.model_copy(deep=True)
        if defer_save or any(
            k in updates
            for k in ("global_brightness", "gamma", "idle_mode", "solid_color", "warm_white", "shimmer", "test_speed")
        ):
            self._notify_interactive_control()
        self._sync_extra_hue_static_snapshot()
        self._sync_kasa_static_snapshot()
        self._persist_config_payload(rev, payload, defer_save=defer_save)
        return saved

    def upsert_controller(
        self, ctrl: ControllerConfig, allow_security_change: bool = False
    ) -> ControllerConfig:
        send_off = False
        with self._cfg_lock:
            found = False
            for idx, existing in enumerate(self.config.controllers):
                if existing.id == ctrl.id:
                    if existing.enabled and not ctrl.enabled:
                        send_off = True
                    if not allow_security_change:
                        ctrl.security_mode = existing.security_mode
                    # Preserve per-strip and per-zone effect overrides when hardware config is saved
                    for si, s_new in enumerate(ctrl.strips):
                        if si < len(existing.strips):
                            s_old = existing.strips[si]
                            if s_new.effect is None and s_old.effect is not None:
                                s_new.effect = s_old.effect
                            if s_new.transition is None and s_old.transition is not None:
                                s_new.transition = s_old.transition
                            for zi, z_new in enumerate(s_new.zones):
                                if zi < len(s_old.zones):
                                    z_old = s_old.zones[zi]
                                    if z_new.effect is None and z_old.effect is not None:
                                        z_new.effect = z_old.effect
                                    if z_new.transition is None and z_old.transition is not None:
                                        z_new.transition = z_old.transition
                    self.config.controllers[idx] = ctrl
                    found = True
                    break
            if not found:
                self.config.controllers.append(ctrl)
                if not ctrl.enabled:
                    send_off = True
            self._sync_auto_groups_unlocked(self.config)
            self._save_config_obj(self.config)
            saved = ctrl.model_copy(deep=True)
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
    def get_private_member_ids(cfg: AppConfig) -> set[str]:
        """Return canonical IDs of every light (strip/zone/Hue) marked private directly or via parent."""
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
        for ch in cfg.hue.channels:
            if ch.private:
                priv.add(f"hue:{ch.channel_id}")
        for kd in cfg.kasa.devices:
            if kd.private:
                priv.add(f"kasa:{kd.id}")
        return priv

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
                                    z.power = bool(enabled)
                                if z.power:
                                    strip_any_on = True
                            s.power = strip_any_on
                            if s.power:
                                any_on = True
                        else:
                            s.power = bool(enabled)
                            if s.power:
                                any_on = True
                    target.enabled = (target.enabled and any_on) or bool(enabled)
                    self._save_config_obj(self.config)
                    return target.model_copy(deep=True)
            target.enabled = bool(enabled)
            self._save_config_obj(self.config)
            saved = target.model_copy(deep=True)
        self._idle_wake.set()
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
                        if not s.enabled or s.count <= 0 or s.private:
                            continue
                        if s.zones:
                            for z in s.zones:
                                if not z.private:
                                    z.brightness = bri
                        else:
                            s.brightness = bri
                    rev, payload = self._next_config_payload_unlocked(self.config)
                    saved = target.model_copy(deep=True)
                    self._notify_interactive_control()
                    self._persist_config_payload(rev, payload, defer_save=defer_save)
                    return saved
            target.brightness = bri
            rev, payload = self._next_config_payload_unlocked(self.config)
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
            if power is not None:
                zone.power = bool(power)
            if brightness is not None:
                zone.brightness = max(0, min(255, int(brightness)))
            if name is not None:
                zone.name = str(name).strip() or zone.name
            if clear_effect or effect is not None:
                zone.effect = self._normalize_effect(effect, clear_effect)
            if clear_transition or transition is not None:
                zone.transition = self._normalize_transition(transition, clear_transition)
            if private is not None:
                zone.private = bool(private)
            rev, payload = self._next_config_payload_unlocked(self.config)
            saved = target.model_copy(deep=True)
        if defer_save or brightness is not None or clear_effect or effect is not None:
            self._notify_interactive_control()
        elif power is not None:
            self._idle_wake.set()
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
            if guest_mode:
                if target.private or strip.private or (strip.zones and all(z.private for z in strip.zones)):
                    raise PermissionError("This light is private")
                if strip.zones and any(z.private for z in strip.zones):
                    # Mixed private + public zones on this GPIO: never let guest affect private zones
                    if power is not None:
                        if power:
                            if not strip.power:
                                for z in strip.zones:
                                    if z.private:
                                        z.power = False
                            strip.power = True
                        else:
                            for z in strip.zones:
                                if not z.private:
                                    z.power = False
                            strip.power = any(z.power for z in strip.zones)
                    if brightness is not None:
                        bri = max(0, min(255, int(brightness)))
                        for z in strip.zones:
                            if not z.private:
                                z.brightness = bri
                    if clear_effect or effect is not None:
                        norm_eff = self._normalize_effect(effect, clear_effect)
                        for z in strip.zones:
                            if not z.private:
                                z.effect = norm_eff.model_copy(deep=True) if norm_eff else None
                    rev, payload = self._next_config_payload_unlocked(self.config)
                    saved = target.model_copy(deep=True)
                    if defer_save or brightness is not None or clear_effect or effect is not None:
                        self._notify_interactive_control()
                    elif power is not None:
                        self._idle_wake.set()
                    self._persist_config_payload(rev, payload, defer_save=defer_save)
                    return saved
            if power is not None:
                strip.power = bool(power)
            if brightness is not None:
                strip.brightness = max(0, min(255, int(brightness)))
            if name is not None:
                strip.name = str(name).strip()
            if clear_effect or effect is not None:
                strip.effect = self._normalize_effect(effect, clear_effect)
            if clear_transition or transition is not None:
                strip.transition = self._normalize_transition(transition, clear_transition)
            if private is not None:
                strip.private = bool(private)
            rev, payload = self._next_config_payload_unlocked(self.config)
            saved = target.model_copy(deep=True)
        if defer_save or brightness is not None or clear_effect or effect is not None:
            self._notify_interactive_control()
        elif power is not None:
            self._idle_wake.set()
        self._persist_config_payload(rev, payload, defer_save=defer_save)
        return saved

    # ------------------------------------------------------------------
    # Light Groups, Automatic Light-Type Groups & Per-Light Overrides
    # ------------------------------------------------------------------
    @staticmethod
    def _auto_group_specificity(group: LightGroup) -> int:
        """Priority for effect/transition resolution: broad auto (0) < subtype auto (1) < manual (2)."""
        at = (group.auto_type or "").strip()
        if not at:
            return 2
        if at in ("led_all", "hue_all", "kasa_all"):
            return 0
        return 1

    @staticmethod
    def _compute_desired_auto_groups(cfg: AppConfig) -> List[Tuple[str, str, str, List[str]]]:
        """Return canonical automatic light-type groups: [(auto_type, stable_id, default_name, members)].

        Subtypes (e.g. per-strip-type, Hue Entertainment vs Extra, Kasa Dimmers vs Switches)
        are only emitted when 2+ distinct subtypes exist within that light family so we never
        clutter the UI with a redundant duplicate of the parent group.
        """
        desired: List[Tuple[str, str, str, List[str]]] = []

        # 1. ESP32 LED Strips & Zones (plus per strip hardware type when 2+ strip types exist)
        led_all: List[str] = []
        by_strip_type: Dict[str, List[str]] = {}
        for ctrl in cfg.controllers:
            for si, s in enumerate(ctrl.strips):
                if not s.enabled or s.count <= 0:
                    continue
                stype = (s.strip_type or "ws281x").strip() or "ws281x"
                if s.zones:
                    mids = [f"zone:{ctrl.id}:{si}:{zi}" for zi in range(len(s.zones))]
                else:
                    mids = [f"strip:{ctrl.id}:{si}"]
                led_all.extend(mids)
                by_strip_type.setdefault(stype, []).extend(mids)

        if led_all:
            desired.append(("led_all", "auto_led_all", "LED Strips", led_all))
            if len(by_strip_type) > 1:
                for stype, st_members in by_strip_type.items():
                    label = AUTO_STRIP_TYPE_GROUP_NAMES.get(
                        stype, f"{stype.replace('_', ' ').upper()} Strips"
                    )
                    safe_slug = "".join(ch if ch.isalnum() or ch == "_" else "_" for ch in stype.lower())
                    desired.append((f"strip_type:{stype}", f"auto_strip_{safe_slug}", label, st_members))

        # 2. Philips Hue Bulbs (plus Entertainment vs Extra Non-Show subtypes when both exist)
        if cfg.hue.enabled and cfg.hue.channels:
            hue_all = [f"hue:{ch.channel_id}" for ch in cfg.hue.channels]
            hue_ent = [f"hue:{ch.channel_id}" for ch in cfg.hue.channels if ch.in_entertainment]
            hue_extra = [f"hue:{ch.channel_id}" for ch in cfg.hue.channels if not ch.in_entertainment]
            desired.append(("hue_all", "auto_hue_all", "Hue Bulbs", hue_all))
            if hue_ent and hue_extra:
                desired.append(("hue_entertainment", "auto_hue_entertainment", "Hue Entertainment", hue_ent))
                desired.append(("hue_extra", "auto_hue_extra", "Hue Extra Lights", hue_extra))

        # 3. TP-Link Kasa Lights & Plugs (plus Color / Dimmer / Switch subtypes when 2+ exist)
        if cfg.kasa.enabled and cfg.kasa.devices:
            active_kasa = [d for d in cfg.kasa.devices if not d.unsupported_reason]
            if active_kasa:
                kasa_all = [f"kasa:{d.id}" for d in active_kasa]
                kasa_color: List[str] = []
                kasa_dimmer: List[str] = []
                kasa_switch: List[str] = []
                for d in active_kasa:
                    mid = f"kasa:{d.id}"
                    if d.supports_color:
                        kasa_color.append(mid)
                    elif d.supports_dimming or d.device_type in ("dimmer", "bulb"):
                        kasa_dimmer.append(mid)
                    else:
                        kasa_switch.append(mid)
                desired.append(("kasa_all", "auto_kasa_all", "Kasa Lights & Plugs", kasa_all))
                subtypes = [
                    item
                    for item in (
                        ("kasa_color", "auto_kasa_color", "Kasa Color Bulbs", kasa_color),
                        ("kasa_dimmer", "auto_kasa_dimmer", "Kasa Dimmers", kasa_dimmer),
                        ("kasa_switch", "auto_kasa_switch", "Kasa Switches & Plugs", kasa_switch),
                    )
                    if item[3]
                ]
                if len(subtypes) > 1:
                    desired.extend(subtypes)

        return desired

    @classmethod
    def _sync_auto_groups_unlocked(
        cls,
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
        desired = cls._compute_desired_auto_groups(cfg)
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
        return {
            "changed": changed,
            "created": created,
            "updated": updated,
            "removed": removed,
        }

    def _build_auto_groups_summary_unlocked(self, cfg: AppConfig) -> Dict[str, Any]:
        desired = self._compute_desired_auto_groups(cfg)
        desired_map = {at: (sid, name, members) for at, sid, name, members in desired}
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

    def upsert_group(self, group: LightGroup) -> LightGroup:
        group.name = (group.name or "").strip() or "Group"
        # Deduplicate members while preserving order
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
            for idx, existing in enumerate(self.config.groups):
                if existing.id == group.id:
                    if existing.auto_type:
                        # Keep auto-sync if only name/privacy/effect/transition changed;
                        # if the user hand-edited members, convert cleanly to a manual group
                        # and dismiss the auto_type so future syncs never overwrite their selection.
                        if set(group.members) == set(existing.members):
                            group.auto_type = existing.auto_type
                        else:
                            group.auto_type = ""
                            if existing.auto_type not in self.config.dismissed_auto_groups:
                                self.config.dismissed_auto_groups.append(existing.auto_type)
                    else:
                        group.auto_type = ""
                    self.config.groups[idx] = group
                    self._save_config_obj(self.config)
                    return group.model_copy(deep=True)
            # New manual groups always stay ahead of automatic groups
            group.auto_type = ""
            insert_idx = next(
                (i for i, g in enumerate(self.config.groups) if g.auto_type),
                len(self.config.groups),
            )
            self.config.groups.insert(insert_idx, group)
            self._save_config_obj(self.config)
            return group.model_copy(deep=True)

    def delete_group(self, group_id: str) -> bool:
        with self._cfg_lock:
            target = next((g for g in self.config.groups if g.id == group_id), None)
            if target is None:
                return False
            if target.auto_type and target.auto_type not in self.config.dismissed_auto_groups:
                self.config.dismissed_auto_groups.append(target.auto_type)
            self.config.groups = [g for g in self.config.groups if g.id != group_id]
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
    ) -> None:
        parts = member_id.split(":")
        if len(parts) == 2 and parts[0] == "hue":
            try:
                ch_id = int(parts[1])
            except ValueError:
                return
            ch = next((c for c in self.config.hue.channels if c.channel_id == ch_id), None)
            if ch is not None:
                if power is not None:
                    ch.power = bool(power)
                if brightness is not None:
                    ch.brightness = max(0, min(255, int(brightness)))
                if clear_member_effect:
                    ch.effect = None
                if clear_member_transition:
                    ch.transition = None
        elif len(parts) == 2 and parts[0] == "kasa":
            did = parts[1]
            kd = next((d for d in self.config.kasa.devices if d.id == did), None)
            if kd is not None:
                if power is not None:
                    kd.power = bool(power)
                if brightness is not None and kd.supports_dimming:
                    kd.brightness = max(0, min(255, int(brightness)))
                if clear_member_effect:
                    kd.effect = None
                if clear_member_transition:
                    kd.transition = None
        elif len(parts) == 3 and parts[0] == "strip":
            cid = parts[1]
            try:
                si = int(parts[2])
            except ValueError:
                return
            ctrl = next((c for c in self.config.controllers if c.id == cid), None)
            if ctrl is None or si < 0 or si >= len(ctrl.strips):
                return
            strip = ctrl.strips[si]
            if power is not None:
                single_logical = sum(
                    len(s.zones) if s.zones else 1 for s in ctrl.strips if s.enabled and s.count > 0
                ) == 1
                if power:
                    ctrl.enabled = True
                    strip.power = True
                elif single_logical:
                    ctrl.enabled = False
                    blackout_targets.append(ctrl.model_copy(deep=True))
                else:
                    strip.power = False
            if brightness is not None:
                strip.brightness = max(0, min(255, int(brightness)))
            if clear_member_effect:
                strip.effect = None
            if clear_member_transition:
                strip.transition = None
        elif len(parts) == 4 and parts[0] == "zone":
            cid = parts[1]
            try:
                si, zi = int(parts[2]), int(parts[3])
            except ValueError:
                return
            ctrl = next((c for c in self.config.controllers if c.id == cid), None)
            if ctrl is None or si < 0 or si >= len(ctrl.strips):
                return
            strip = ctrl.strips[si]
            if zi < 0 or zi >= len(strip.zones):
                return
            zone = strip.zones[zi]
            if power is not None:
                single_logical = sum(
                    len(s.zones) if s.zones else 1 for s in ctrl.strips if s.enabled and s.count > 0
                ) == 1
                if power:
                    ctrl.enabled = True
                    strip.power = True
                    zone.power = True
                elif single_logical:
                    ctrl.enabled = False
                    blackout_targets.append(ctrl.model_copy(deep=True))
                else:
                    zone.power = False
            if brightness is not None:
                zone.brightness = max(0, min(255, int(brightness)))
            if clear_member_effect:
                zone.effect = None
            if clear_member_transition:
                zone.transition = None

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
        with self._cfg_lock:
            grp = next((g for g in self.config.groups if g.id == group_id), None)
            if grp is None:
                raise KeyError(f"Group '{group_id}' not found")
            priv_ids = self.get_private_member_ids(self.config) if guest_mode else set()
            if guest_mode:
                if grp.private or (grp.members and all(m in priv_ids for m in grp.members)):
                    raise PermissionError("This group is private")
            if power is not None:
                grp.power = bool(power)
            if brightness is not None:
                grp.brightness = max(0, min(255, int(brightness)))
            if clear_effect or effect is not None:
                grp.effect = self._normalize_effect(effect, clear_effect)
            if clear_transition or transition is not None:
                grp.transition = self._normalize_transition(transition, clear_transition)
            if power is not None or brightness is not None or apply_to_members:
                clear_tr_mem = bool(apply_to_members and (clear_transition or transition is not None))
                clear_eff_mem = bool(apply_to_members and (clear_effect or effect is not None))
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
                    )
            rev, payload = self._next_config_payload_unlocked(self.config)
            saved = grp.model_copy(deep=True)
        if defer_save or brightness is not None or clear_effect or effect is not None:
            self._notify_interactive_control()
        elif power is not None:
            self._idle_wake.set()
        self._sync_extra_hue_static_snapshot()
        self._sync_kasa_static_snapshot()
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
            for ch in self.config.hue.channels:
                if guest_mode and ch.private:
                    continue
                ch.effect = None
            for kd in self.config.kasa.devices:
                if guest_mode and kd.private:
                    continue
                kd.effect = None
            for g in self.config.groups:
                if guest_mode and g.private:
                    continue
                g.effect = None
            rev, payload = self._next_config_payload_unlocked(self.config)
            saved = self.config.model_copy(deep=True)
        self._idle_wake.set()
        self._sync_extra_hue_static_snapshot()
        self._sync_kasa_static_snapshot()
        self._write_config_payload(rev, payload)
        return saved

    def set_master_power(self, power: bool, guest_mode: bool = False) -> AppConfig:
        """Atomically toggle all visible lights ON or OFF (strictly public-only in Guest Mode).

        - Preserves `idle_mode` when turning OFF so toggling any single light back ON later
          immediately illuminates it; recovers from `idle_mode == "off"` when turning ON.
        - Stops an active show when turning OFF (unless Guest Mode and the active show is private).
        - Submits all Entertainment + Extra Hue targets in one atomic batch so the Hue Bridge
          executes a single `grouped_light` Zigbee multicast across all matching bulbs in sync!
        """
        target_on = bool(power)
        if not target_on:
            should_stop_show = False
            with self._state_lock:
                if self._mode == "show":
                    if not guest_mode or self._active_show is None or not self._active_show.private:
                        should_stop_show = True
            if should_stop_show:
                self.stop_show()

        with self._cfg_lock:
            cfg = self.config
            if target_on and cfg.idle_mode == "off":
                cfg.idle_mode = "warm_white_shimmer"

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
                                else:
                                    z.power = target_on
                                if z.power:
                                    strip_any_on = True
                            s.power = strip_any_on
                            if s.power:
                                any_on = True
                        else:
                            s.power = target_on
                            if s.power:
                                any_on = True
                    ctrl.enabled = any_on
                else:
                    if target_on:
                        ctrl.enabled = True
                        for s in active_strips:
                            s.power = True
                            for z in s.zones:
                                z.power = True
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

            for ch in cfg.hue.channels:
                if guest_mode and ch.private:
                    continue
                ch.power = target_on

            for kd in cfg.kasa.devices:
                if kd.unsupported_reason:
                    continue
                if guest_mode and kd.private:
                    continue
                kd.power = target_on

            priv_ids = self.get_private_member_ids(cfg) if guest_mode else set()
            for g in cfg.groups:
                if guest_mode and (
                    g.private or (g.members and all(m in priv_ids for m in g.members))
                ):
                    continue
                g.power = target_on

            self._active_scene_id = ""
            rev, payload = self._next_config_payload_unlocked(cfg)
            saved = cfg.model_copy(deep=True)

        self._idle_wake.set()
        self._sync_extra_hue_static_snapshot()
        self._sync_kasa_static_snapshot()
        self._write_config_payload(rev, payload)
        return saved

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
                            )
                    else:
                        lights[f"strip:{ctrl.id}:{si}"] = SceneLightState(
                            power=bool(ctrl.enabled and s.power),
                            brightness=int(s.brightness),
                            effect=s.effect.model_copy(deep=True) if s.effect else None,
                        )
            for ch in cfg.hue.channels:
                lights[f"hue:{ch.channel_id}"] = SceneLightState(
                    power=bool(ch.power),
                    brightness=int(ch.brightness),
                    effect=ch.effect.model_copy(deep=True) if ch.effect else None,
                )
            for kd in cfg.kasa.devices:
                lights[f"kasa:{kd.id}"] = SceneLightState(
                    power=bool(kd.power),
                    brightness=int(kd.brightness),
                    effect=kd.effect.model_copy(deep=True) if kd.effect else None,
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
                test_speed=float(cfg.test_speed),
                warm_white=cfg.warm_white.model_copy(deep=True),
                shimmer=cfg.shimmer.model_copy(deep=True),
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
        """Apply a saved Scene atomically across global settings, groups, strips, zones, and Hue."""
        with self._cfg_lock:
            sc_check = next((s for s in self.config.scenes if s.id == scene_id), None)
            if sc_check is None:
                raise KeyError(f"Scene '{scene_id}' not found")
            if guest_mode and sc_check.private:
                raise PermissionError("This scene is private")

        # If a show is playing, stop it cleanly so the scene takes over immediately
        with self._state_lock:
            was_show = self._mode == "show"
            active_show_private = bool(self._active_show and self._active_show.private)
        if was_show:
            if guest_mode and active_show_private:
                raise PermissionError("Cannot interrupt a private show in Guest Mode")
            self.stop_show()

        blackout_targets: List[ControllerConfig] = []
        with self._cfg_lock:
            sc = next((s for s in self.config.scenes if s.id == scene_id), None)
            if sc is None:
                raise KeyError(f"Scene '{scene_id}' not found")
            if guest_mode and sc.private:
                raise PermissionError("This scene is private")

            cfg = self.config
            cfg.idle_mode = sc.idle_mode
            cfg.solid_color = list(sc.solid_color)
            cfg.test_speed = float(sc.test_speed)
            cfg.warm_white = sc.warm_white.model_copy(deep=True)
            cfg.shimmer = sc.shimmer.model_copy(deep=True)
            cfg.custom_effect_id = str(sc.custom_effect_id or "")
            cfg.custom_effect_params = dict(sc.custom_effect_params or {})
            if sc.global_brightness is not None:
                cfg.global_brightness = max(0, min(255, int(sc.global_brightness)))

            # Restore saved group states/effects (preserve private groups when activated by Guest)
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

            # Restore saved per-light power/brightness/effect across all strips & zones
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
                            ls = sc.lights.get(f"zone:{ctrl.id}:{si}:{zi}")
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
                    else:
                        ls = sc.lights.get(f"strip:{ctrl.id}:{si}")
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

            # Restore Hue bulbs (preserve private bulbs when activated by Guest)
            for ch in cfg.hue.channels:
                if guest_mode and ch.private:
                    continue
                ls = sc.lights.get(f"hue:{ch.channel_id}")
                if ls is not None:
                    ch.power = bool(ls.power)
                    ch.brightness = max(0, min(255, int(ls.brightness)))
                    ch.effect = ls.effect.model_copy(deep=True) if ls.effect else None
                else:
                    ch.effect = None

            # Restore Kasa devices (preserve private devices when activated by Guest)
            for kd in cfg.kasa.devices:
                if guest_mode and kd.private:
                    continue
                ls = sc.lights.get(f"kasa:{kd.id}")
                if ls is not None:
                    kd.power = bool(ls.power)
                    if kd.supports_dimming:
                        kd.brightness = max(0, min(255, int(ls.brightness)))
                    kd.effect = ls.effect.model_copy(deep=True) if ls.effect else None
                else:
                    kd.effect = None

            self.ddp_bridge.clear_active()
            self._was_bridge_active = False
            self._idle_fade_start_mono = 0.0
            self._active_scene_id = sc.id
            rev, payload = self._next_config_payload_unlocked(cfg)
            saved = cfg.model_copy(deep=True)

        self._idle_wake.set()
        self._sync_extra_hue_static_snapshot()
        self._sync_kasa_static_snapshot()
        self._write_config_payload(rev, payload)
        return saved

    def blackout_controller(self, ctrl: ControllerConfig) -> None:
        """Immediately send blackout frames to one TetraNode so its LEDs turn off cleanly."""
        ch_len = ctrl.total_channels()
        if not ctrl.ip or ch_len <= 0:
            return
        zeros = bytes(ch_len)
        lookahead_ms = self.get_config().lookahead_ms
        # Send two blackout frames (at lookahead + slightly after) so queued frames are cleanly followed by OFF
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
    # Playback controls
    # ------------------------------------------------------------------
    def start_show(self, show_id: str, loop: bool = False) -> ShowItem:
        with self._cfg_lock:
            target = next((s for s in self.config.shows if s.id == show_id), None)
        if target is None:
            raise KeyError(f"Show '{show_id}' not found")

        if not target.fseq_file:
            raise FileNotFoundError(f"Show '{target.name}' has no .fseq sequence attached yet")
        fseq_path = os.path.join(self.fseq_dir, target.fseq_file)
        if not os.path.isfile(fseq_path):
            raise FileNotFoundError(f"FSEQ file not found: {target.fseq_file}")

        with self._state_lock:
            self._active_show = target.model_copy(deep=True)
            self._loop_show = loop
            self._paused = False
            self._pending_seek = None
            self._mode = "show"
            self._command_seq += 1
        self._seq_wake.set()
        hue_snap = self.get_hue_config_snapshot()
        if hue_snap.enabled and hue_snap.area_id and hue_snap.entertainment_channels():
            self.hue.prepare_entertainment()
        return target

    def stop_show(self) -> None:
        with self._state_lock:
            self._mode = "idle"
            self._active_show = None
            self._calib_driver = None
            self._paused = False
            self._show_pos_sec = 0.0
            self._show_duration_sec = 0.0
            self._media_synced = False
            self._command_seq += 1
        self._seq_wake.set()
        self.media.stop()

    def set_paused(self, paused: bool) -> None:
        with self._state_lock:
            if self._mode != "show":
                return
            self._paused = paused
        self.media.pause(paused)

    def seek_show(self, seconds: float) -> None:
        with self._state_lock:
            if self._mode != "show":
                return
            self._pending_seek = max(0.0, float(seconds))
        self.media.seek(seconds)

    @staticmethod
    def _global_effect_from_cfg(cfg: AppConfig) -> EffectOverride:
        return EffectOverride(
            mode=cfg.idle_mode,
            solid_color=cfg.solid_color,
            test_speed=cfg.test_speed,
            test_fps=cfg.warm_white.fps,
            warm_white=cfg.warm_white,
            shimmer=cfg.shimmer,
            custom_effect_id=cfg.custom_effect_id,
            custom_effect_params=dict(cfg.custom_effect_params or {}),
        )

    @staticmethod
    def _build_group_effect_map(groups: List[LightGroup]) -> Dict[str, EffectOverride]:
        gmap: Dict[str, EffectOverride] = {}
        for g in sorted(groups, key=ShowEngine._auto_group_specificity):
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

    @staticmethod
    def _build_group_transition_map(groups: List[LightGroup]) -> Dict[str, Tuple[Optional[int], Optional[int]]]:
        tmap: Dict[str, Tuple[Optional[int], Optional[int]]] = {}
        for g in sorted(groups, key=ShowEngine._auto_group_specificity):
            tr = g.transition
            if tr is None or (tr.on_ms is None and tr.off_ms is None):
                continue
            for m in g.members:
                prev_on, prev_off = tmap.get(m, (None, None))
                tmap[m] = (
                    tr.on_ms if tr.on_ms is not None else prev_on,
                    tr.off_ms if tr.off_ms is not None else prev_off,
                )
        return tmap

    @staticmethod
    def _resolve_transition(
        own: Optional[TransitionConfig],
        target_id: str,
        group_tr_map: Optional[Dict[str, Tuple[Optional[int], Optional[int]]]],
        global_on_ms: int,
        global_off_ms: int,
    ) -> Tuple[int, int]:
        g_on, g_off = group_tr_map.get(target_id, (None, None)) if group_tr_map else (None, None)
        on_ms = (
            own.on_ms
            if (own is not None and own.on_ms is not None)
            else (g_on if g_on is not None else global_on_ms)
        )
        off_ms = (
            own.off_ms
            if (own is not None and own.off_ms is not None)
            else (g_off if g_off is not None else global_off_ms)
        )
        return (max(0, min(10000, int(on_ms))), max(0, min(10000, int(off_ms))))

    @classmethod
    def _effect_required_fps(cls, eff: EffectOverride, base_fps: int) -> int:
        if eff.mode == "shimmer":
            return max(140, min(200, base_fps))
        if eff.mode == "custom_effect":
            return max(60, min(120, base_fps))
        if eff.mode in ("fast_chase", "chase_strobe", "sync_strobe"):
            target = eff.test_fps if eff.test_fps >= 10 else base_fps
            return max(10, min(200, int(target)))
        return max(10, min(200, base_fps))

    @classmethod
    def _compute_idle_fps(
        cls,
        cfg: AppConfig,
        group_map: Optional[Dict[str, EffectOverride]] = None,
        global_eff: Optional[EffectOverride] = None,
    ) -> int:
        base_fps = max(10, min(200, int(cfg.warm_white.fps)))
        gmap = group_map if group_map is not None else cls._build_group_effect_map(cfg.groups)
        geff = global_eff if global_eff is not None else cls._global_effect_from_cfg(cfg)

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
                        eff = cls._resolve_effect(z.effect, f"zone:{ctrl.id}:{si}:{zi}", gmap, geff)
                        req = cls._effect_required_fps(eff, base_fps)
                        if req > best_fps:
                            best_fps = req
                else:
                    eff = cls._resolve_effect(s.effect, f"strip:{ctrl.id}:{si}", gmap, geff)
                    req = cls._effect_required_fps(eff, base_fps)
                    if req > best_fps:
                        best_fps = req
        if best_fps == 0:
            best_fps = cls._effect_required_fps(geff, base_fps)
        return best_fps

    @staticmethod
    def _count_custom_effects(cfg: AppConfig, exclude_private: bool = False) -> int:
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
        for ch in cfg.hue.channels:
            if exclude_private and ch.private:
                continue
            if ch.effect is not None and ch.effect.mode and ch.effect.mode != "global":
                n += 1
        for kd in cfg.kasa.devices:
            if exclude_private and kd.private:
                continue
            if kd.effect is not None and kd.effect.mode and kd.effect.mode != "global":
                n += 1
        for g in cfg.groups:
            if exclude_private and g.private:
                continue
            if g.effect is not None and g.effect.mode and g.effect.mode != "global":
                n += 1
        return n

    # ------------------------------------------------------------------
    # Live Browser Mic / Synthetic BPM Audio Bridge + Studio Preview
    # ------------------------------------------------------------------
    def submit_live_audio_frame(self, payload: Dict[str, Any]) -> None:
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
            bands = [b, b * 0.85 + m * 0.15, b * 0.5 + m * 0.5, m, m * 0.8 + h * 0.2, m * 0.5 + h * 0.5, h * 0.85, h]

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

    def _get_live_home_audio(self, t_sec: float, bpm: float = 120.0) -> Dict[str, Any]:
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
            "fft_bands": [syn_bass, syn_bass * 0.9, syn_mid, syn_mid, syn_mid * 0.9, syn_high, syn_high, syn_high * 0.8],
            "stems": {
                "kick": syn_bass,
                "bass": syn_bass,
                "snare": syn_mid,
                "hihat": syn_high,
                "vocals": syn_mid,
                "synth": syn_high,
            },
        }

    def set_studio_preview_callback(self, cb: Optional[Callable[[bytes], None]]) -> None:
        with self._studio_preview_lock:
            self._studio_preview_cb = cb

    def set_studio_preview(
        self,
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

    @staticmethod
    def _pack_rgb_u8_for_strip(rgb_u8: np.ndarray, strip: StripConfig) -> bytes:
        """Pack (count, 3) uint8 RGB into one StripConfig's exact wire channel order (RGB/GRB/RGBW/5ch)."""
        cnt = strip.count
        if rgb_u8.shape[0] != cnt:
            out = np.zeros((cnt, 3), dtype=np.uint8)
            k = min(cnt, rgb_u8.shape[0])
            out[:k] = rgb_u8[:k]
            rgb_u8 = out
        bpp = strip.ddp_channels_per_led()
        r = rgb_u8[:, 0]
        g = rgb_u8[:, 1]
        b = rgb_u8[:, 2]
        if bpp >= 5:
            # Native RGBCCT (FW1906 / 5-channel)
            w = np.minimum(np.minimum(r, g), b)
            arr = np.empty((cnt, 5), dtype=np.uint8)
            arr[:, 0] = r - w
            arr[:, 1] = g - w
            arr[:, 2] = b - w
            arr[:, 3] = w
            arr[:, 4] = (w.astype(np.uint16) * 165 // 255).astype(np.uint8)
            return arr.tobytes()
        order = (strip.color_order or "GRB").upper()
        cmap = {"R": r, "G": g, "B": b}
        if bpp == 4:
            w = np.minimum(np.minimum(r, g), b)
            cmap = {"R": r - w, "G": g - w, "B": b - w, "W": w}
            if len(order) < 4:
                order = (order + "W")[:4]
            arr = np.stack([cmap.get(ch, r) for ch in order[:4]], axis=-1).astype(np.uint8)
            return arr.tobytes()
        if len(order) < 3:
            order = "GRB"
        arr = np.stack([cmap.get(ch, r) for ch in order[:3]], axis=-1).astype(np.uint8)
        return arr.tobytes()

    def _render_custom_effect_wire_buffer(
        self,
        ctrl: ControllerConfig,
        eff: EffectOverride,
        t_sec: float,
        fps: int,
    ) -> bytes:
        """Render a `CustomEffectDef` onto `ctrl` using its exact 3D RoomLayout positions."""
        total_ch = ctrl.total_channels()
        if total_ch <= 0:
            return b""
        eff_def = self.sequencer.custom_effects.get_effect(eff.custom_effect_id)
        if eff_def is None:
            return bytes(total_ch)

        cfg = self.config
        layout = self.sequencer.get_room_layout(cfg)
        audio = self._get_live_home_audio(t_sec, cfg.home_bpm)
        out = bytearray(total_ch)
        cursor = 0

        for si, s in enumerate(ctrl.strips):
            if not s.enabled or s.count <= 0:
                continue
            bpp = s.ddp_channels_per_led()
            start = s.start_channel if s.start_channel >= 0 else cursor
            span = s.count * bpp
            end = min(start + span, total_ch)
            s_key = f"strip:{ctrl.id}:{si}"
            sl = layout.targets.get(s_key)
            if sl is not None and sl.indices.size == s.count:
                u_1d = sl.u_1d
                pts = layout.xyz[sl.indices]
                extra_ctx = self.sequencer._build_slice_extra_ctx(layout, sl.indices, fps, self._home_shader_states)
            else:
                u_1d = np.linspace(0.0, 1.0, s.count, dtype=np.float32) if s.count > 1 else np.array([0.5], dtype=np.float32)
                pts = np.stack([u_1d * 2.0 - 1.0, np.zeros(s.count, dtype=np.float32), np.zeros(s.count, dtype=np.float32)], axis=-1)
                extra_ctx = {"dt": 1.0 / max(10, fps), "models": layout.models_info, "state_store": self._home_shader_states}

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
            rgb_u8 = np.clip(np.round(rgb_f * 255.0), 0, 255).astype(np.uint8)
            packed = self._pack_rgb_u8_for_strip(rgb_u8, s)
            if start < total_ch:
                copy_len = min(len(packed), end - start)
                out[start : start + copy_len] = packed[:copy_len]
            cursor = max(cursor, start + span)

        return bytes(out)

    def _render_custom_effect_rgb_samples(
        self,
        eff: EffectOverride,
        target_ids: List[str],
        t_sec: float,
        fps: int = 50,
    ) -> np.ndarray:
        """Render `CustomEffectDef` for a list of 1-pixel targets (Hue bulbs or Kasa devices) -> (M, 3) float32 [0..255]."""
        m = len(target_ids)
        if m <= 0:
            return np.zeros((0, 3), dtype=np.float32)
        eff_def = self.sequencer.custom_effects.get_effect(eff.custom_effect_id)
        if eff_def is None:
            return np.zeros((m, 3), dtype=np.float32)
        cfg = self.config
        layout = self.sequencer.get_room_layout(cfg)
        audio = self._get_live_home_audio(t_sec, cfg.home_bpm)
        u_1d = np.linspace(0.0, 1.0, m, dtype=np.float32) if m > 1 else np.array([0.5], dtype=np.float32)
        pts = np.zeros((m, 3), dtype=np.float32)
        for i, tid in enumerate(target_ids):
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
            extra_ctx={"dt": 1.0 / max(10, fps), "models": layout.models_info, "state_store": self._home_shader_states},
            param_overrides=eff.custom_effect_params,
            model_name=eff_def.name,
        )
        return np.clip(rgb_f * 255.0, 0.0, 255.0).astype(np.float32)

    def _render_effect_wire_buffer(
        self,
        ctrl: ControllerConfig,
        eff: EffectOverride,
        t_sec: float,
        global_brightness: int,
        gamma: float,
        wire_lut: Optional[bytes],
        shimmer_frame: int,
        current_tick: int,
        fps: int,
    ) -> bytes:
        """Render `ctrl` under a single EffectOverride and return wire-ready (brightness+gamma applied) bytes."""
        mode = eff.mode
        if mode == "shimmer":
            return self.rich_shimmer_effect.render_controller(
                ctrl,
                t_sec,
                eff.shimmer,
                gamma=1.0,
                brightness=global_brightness,
                frame_idx=shimmer_frame,
            )
        if mode == "off":
            return bytes(ctrl.total_channels())

        if mode == "custom_effect":
            raw = self._render_custom_effect_wire_buffer(ctrl, eff, t_sec, fps)
        elif mode == "warm_white_shimmer":
            raw = self.shimmer_effect.render_controller(ctrl, t_sec, eff.warm_white, gamma)
        elif mode == "fast_chase":
            chase_fps = float(eff.test_fps if eff.test_fps >= 10 else self.config.warm_white.fps)
            raw = render_fast_chase_controller(
                ctrl, t_sec, eff.test_speed, gamma, target_fps=chase_fps
            )
        elif mode == "sync_strobe":
            raw = render_sync_strobe_controller(ctrl, t_sec, eff.test_speed)
        elif mode == "chase_strobe":
            chase_fps = float(eff.test_fps if eff.test_fps >= 10 else self.config.warm_white.fps)
            raw = render_chase_strobe_controller(
                ctrl, t_sec, eff.test_speed, gamma, target_fps=chase_fps
            )
        elif mode == "solid":
            raw = render_solid_controller(ctrl, eff.solid_color)
        elif mode == "rainbow":
            raw = render_rainbow_controller(ctrl, t_sec)
        else:
            raw = bytes(ctrl.total_channels())

        if wire_lut is not None:
            return raw.translate(wire_lut)
        return raw

    def _step_controller_fades(
        self,
        ctrl: ControllerConfig,
        dt_sec: float,
        group_map: Optional[Dict[str, EffectOverride]] = None,
        global_eff: Optional[EffectOverride] = None,
        group_tr_map: Optional[Dict[str, Tuple[Optional[int], Optional[int]]]] = None,
        global_on_ms: int = 420,
        global_off_ms: int = 550,
    ) -> Tuple[Dict[str, int], Dict[str, EffectOverride], bool, bool]:
        """Advance incandescent power & snappy slider envelopes for all lights on `ctrl`.

        Returns (scale_map, render_eff_map, should_send, any_fading).
        """
        scale_map: Dict[str, int] = {}
        render_eff_map: Dict[str, EffectOverride] = {}
        any_lit = False
        any_fading = False

        for si, s in enumerate(ctrl.strips):
            if not s.enabled or s.count <= 0:
                continue
            if s.zones:
                for zi, z in enumerate(s.zones):
                    tid = f"zone:{ctrl.id}:{si}:{zi}"
                    if group_map is not None and global_eff is not None:
                        eff = self._resolve_effect(z.effect, tid, group_map, global_eff)
                        is_on = bool(ctrl.enabled and s.power and z.power and eff.mode != "off")
                        if eff.mode != "off":
                            self._last_active_eff[tid] = eff
                    else:
                        eff = None
                        is_on = bool(ctrl.enabled and s.power and z.power)
                    on_ms, off_ms = self._resolve_transition(
                        z.transition, tid, group_tr_map, global_on_ms, global_off_ms
                    )
                    pwr_gain = self._fader.step_power(
                        f"pwr:{tid}", is_on, dt_sec, on_sec=on_ms / 1000.0, off_sec=off_ms / 1000.0
                    )
                    target_bri = (z.brightness * s.brightness * ctrl.brightness) / (255.0 * 255.0)
                    smooth_bri = self._fader.step_slider(f"bri:{tid}", target_bri, dt_sec)
                    if (
                        self._fader.has_active_power_fade(f"pwr:{tid}", is_on)
                        or self._fader.has_active_slider_fade(f"bri:{tid}", target_bri)
                    ):
                        any_fading = True
                    eff_scale = max(0, min(255, int(round(pwr_gain * smooth_bri))))
                    scale_map[tid] = eff_scale
                    if eff is not None:
                        if eff.mode == "off" and eff_scale > 0 and tid in self._last_active_eff:
                            render_eff_map[tid] = self._last_active_eff[tid]
                        else:
                            render_eff_map[tid] = eff
                    if eff_scale > 0:
                        any_lit = True
            else:
                tid = f"strip:{ctrl.id}:{si}"
                if group_map is not None and global_eff is not None:
                    eff = self._resolve_effect(s.effect, tid, group_map, global_eff)
                    is_on = bool(ctrl.enabled and s.power and eff.mode != "off")
                    if eff.mode != "off":
                        self._last_active_eff[tid] = eff
                else:
                    eff = None
                    is_on = bool(ctrl.enabled and s.power)
                on_ms, off_ms = self._resolve_transition(
                    s.transition, tid, group_tr_map, global_on_ms, global_off_ms
                )
                pwr_gain = self._fader.step_power(
                    f"pwr:{tid}", is_on, dt_sec, on_sec=on_ms / 1000.0, off_sec=off_ms / 1000.0
                )
                target_bri = (s.brightness * ctrl.brightness) / 255.0
                smooth_bri = self._fader.step_slider(f"bri:{tid}", target_bri, dt_sec)
                if (
                    self._fader.has_active_power_fade(f"pwr:{tid}", is_on)
                    or self._fader.has_active_slider_fade(f"bri:{tid}", target_bri)
                ):
                    any_fading = True
                eff_scale = max(0, min(255, int(round(pwr_gain * smooth_bri))))
                scale_map[tid] = eff_scale
                if eff is not None:
                    if eff.mode == "off" and eff_scale > 0 and tid in self._last_active_eff:
                        render_eff_map[tid] = self._last_active_eff[tid]
                    else:
                        render_eff_map[tid] = eff
                if eff_scale > 0:
                    any_lit = True

        if ctrl.enabled:
            self._ctrl_blackout_tail.pop(ctrl.id, None)
            should_send = True
        elif any_lit:
            # Keep streaming smooth incandescent cool-down frames after controller is switched OFF
            self._ctrl_blackout_tail[ctrl.id] = 3
            should_send = True
        elif self._ctrl_blackout_tail.get(ctrl.id, 0) > 0:
            # Send 3 final clean zero frames once fade reaches 0 so ESP32 reliably latches blackout
            self._ctrl_blackout_tail[ctrl.id] -= 1
            if self._ctrl_blackout_tail[ctrl.id] <= 0:
                self._ctrl_blackout_tail.pop(ctrl.id, None)
            should_send = True
        else:
            should_send = False

        return scale_map, render_eff_map, should_send, any_fading

    def _render_controller_idle_frame(
        self,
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
        scale_map: Optional[Dict[str, int]] = None,
        render_eff_map: Optional[Dict[str, EffectOverride]] = None,
    ) -> bytes:
        """Render a controller supporting per-strip and per-zone mixed effects cleanly."""
        total_ch = ctrl.total_channels()
        if total_ch <= 0:
            return b""

        # Collect resolved effect per active/fading strip / zone
        unique_effs: Dict[int, EffectOverride] = {}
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
                        unique_effs[id(eff)] = eff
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
                    unique_effs[id(eff)] = eff

        if not unique_effs:
            return bytes(total_ch)

        # Fast path: all active strips & zones on this controller share one effect!
        if len(unique_effs) == 1:
            sole_eff = next(iter(unique_effs.values()))
            wire = self._render_effect_wire_buffer(
                ctrl, sole_eff, t_sec, global_brightness, gamma, wire_lut, shimmer_frame, current_tick, fps
            )
            return self._apply_strip_postprocess(ctrl, wire, scale_map=scale_map)

        # Mixed-effect path: render each distinct effect once for this controller, then composite per strip/zone
        rendered_by_id: Dict[int, bytes] = {
            eid: self._render_effect_wire_buffer(
                ctrl, eff, t_sec, global_brightness, gamma, wire_lut, shimmer_frame, current_tick, fps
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
                if not s.zones:
                    tid = f"strip:{ctrl.id}:{si}"
                    eff_bri = (
                        scale_map.get(tid, 0)
                        if scale_map is not None
                        else ((s.brightness * ctrl.brightness) // 255 if s.power else 0)
                    )
                    if eff_bri > 0:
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
                            if eff_bri < 255:
                                seg = bytearray(bytes(seg).translate(self._get_strip_bri_lut(eff_bri)))
                            out[start:end] = seg
                else:
                    masked = bytearray(end - start)
                    zlist = zone_effs_by_strip.get(si, [])
                    rev_shared = s.reversed and s.pin in shared and (end - start == span)
                    for zi, zone in enumerate(s.zones):
                        if zi >= len(zlist):
                            continue
                        tid = f"zone:{ctrl.id}:{si}:{zi}"
                        if scale_map is not None:
                            z_eff_bri = scale_map.get(tid, 0)
                        else:
                            z_eff_bri = (
                                (zone.brightness * s.brightness * ctrl.brightness) // (255 * 255)
                                if (s.power and zone.power)
                                else 0
                            )
                        if z_eff_bri <= 0:
                            continue
                        src_full = rendered_by_id.get(id(zlist[zi]))
                        if src_full is None:
                            continue
                        z_start = max(0, min(s.count, zone.start_led))
                        z_stop = max(z_start, min(s.count, zone.stop_led))
                        if z_stop <= z_start:
                            continue
                        z_lut = self._get_strip_bri_lut(z_eff_bri) if z_eff_bri < 255 else None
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
                                if z_lut is not None:
                                    val = z_lut[val]
                                if val > masked[dst_off + ch]:
                                    masked[dst_off + ch] = val
                    out[start:end] = masked

            cursor = start + span

        return bytes(out)

    def get_status(self) -> Dict[str, object]:
        cfg = self.get_config()
        with self._state_lock:
            mode = self._mode
            active = self._active_show.model_dump() if self._active_show else None
            pos = round(self._show_pos_sec, 2)
            dur = round(self._show_duration_sec, 2)
            paused = self._paused
            loop = self._loop_show
            fps = round(self._show_fps, 1)
            media_synced = self._media_synced

        bridge_st = self.ddp_bridge.get_status()
        eff_mode = "bridge" if (mode == "idle" and bridge_st["active"]) else mode
        idle_eff_fps = float(self._compute_idle_fps(cfg))
        eff_fps = (
            fps
            if mode in ("show", "sequencer")
            else (bridge_st["rx_fps"] if eff_mode == "bridge" else idle_eff_fps)
        )

        return {
            "mode": eff_mode,
            "idle_mode": cfg.idle_mode,
            "active_scene_id": self._active_scene_id,
            "custom_effects_count": self._count_custom_effects(cfg),
            "active_show": active,
            "sequencer": {
                "active": mode == "sequencer",
                "paused": bool(mode == "sequencer" and paused),
                "project_id": (self.sequencer.get_active_project().id if self.sequencer.get_active_project() else ""),
                "pos_ms": round(self._seq_pos_ms, 1),
                "live_output": self._seq_live_output,
                "loop": self._seq_loop,
            },
            "calibration_active": self._calib_driver is not None,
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
            "sync_requests": self.time_sync.requests_handled,
            "sync_auth_requests": self.time_sync.auth_requests_handled,
            "sync_auth_errors": self.time_sync.auth_errors,
            "security": self.security.get_public_status(),
            "master_clock_ms": master_clock_ms(),
        }

    # ------------------------------------------------------------------
    # Main streaming loop (dedicated real-time thread)
    # ------------------------------------------------------------------
    def _run_loop(self) -> None:
        while not self._stop.is_set():
            with self._state_lock:
                mode = self._mode
                show = self._active_show.model_copy(deep=True) if self._active_show else None
                cmd_seq = self._command_seq
                calib_fn = self._calib_driver

            if calib_fn is not None:
                self._run_calibration_step(calib_fn)
            elif mode == "sequencer":
                self._run_sequencer_session(cmd_seq)
            elif mode == "show" and show is not None:
                self._run_show_session(show, cmd_seq)
            else:
                with self._studio_preview_lock:
                    sp_active = self._studio_preview_active
                    sp_eff = self._studio_preview_effect
                    sp_tgt = self._studio_preview_target
                if sp_active and sp_eff is not None:
                    self._run_studio_preview_step(sp_eff, sp_tgt)
                else:
                    self._run_idle_step()

    def _run_studio_preview_step(self, eff_def: CustomEffectDef, target_id: str) -> None:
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
        rgb_u8, fseq_bytes, _ = self.sequencer.render_studio_preview(
            effect_def=eff_def,
            target_id=target_id,
            t_ms=t_sec * 1000.0,
            fps=60,
            cfg=cfg,
            audio=audio,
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

    def _run_calibration_step(self, calib_fn: Callable[[float, AppConfig], Optional[bytes]]) -> None:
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

    def _run_sequencer_session(self, cmd_seq: int) -> None:
        """Direct real-time high-FPS playback of the active Sequencer project on the Pi."""
        proj0 = self.sequencer.get_active_project()
        if proj0 is None:
            with self._state_lock:
                if self._command_seq == cmd_seq:
                    self._mode = "idle"
            return

        cfg0 = self.get_config()
        with self._state_lock:
            start_ms = float(self._seq_pos_ms)
            self._seq_session_project_id = proj0.id
            self._seq_session_media_file = proj0.media_file or None
            self._seq_sent_targets.clear()

        media_path = (
            os.path.join(self.media_dir, os.path.basename(proj0.media_file))
            if proj0.media_file
            else None
        )
        has_media = bool(media_path and os.path.isfile(media_path) and self.media.available)
        if has_media and media_path:
            try:
                is_video = (proj0.media_type == "video") or (detect_media_type(media_path) == "video")
                ok_media = self.media.play(
                    media_path,
                    is_video=is_video,
                    volume=cfg0.volume,
                    audio_delay_ms=cfg0.media_audio_delay_ms,
                )
                if ok_media:
                    if start_ms > 50.0:
                        self.media.seek(start_ms / 1000.0)
                    with self._state_lock:
                        self._media_synced = True
                        if self._paused:
                            # User hit Pause while media was still launching!
                            self.media.pause(True)
                else:
                    has_media = False
            except Exception as exc:
                logger.warning("Sequencer media start failed: %s", exc)
                has_media = False

        base_mono = time.monotonic() - (start_ms / 1000.0)
        with self._state_lock:
            self._seq_base_mono = base_mono
        next_frame_mono = time.monotonic()
        last_media_poll = time.monotonic()
        was_paused = False
        try:
            while not self._stop.is_set():
                with self._state_lock:
                    if self._command_seq != cmd_seq or self._mode != "sequencer" or self._calib_driver is not None:
                        break
                    paused = self._paused
                    live_out = self._seq_live_output
                    loop_flag = self._seq_loop
                    loop_s = self._seq_loop_start_ms
                    loop_e = self._seq_loop_end_ms
                    pending_seek = self._seq_seek_ms
                    if pending_seek is not None:
                        self._seq_seek_ms = None

                proj = self.sequencer.get_active_project()
                if proj is None:
                    break
                fps = max(10, min(120, int(proj.fps)))
                period_s = 1.0 / fps

                if pending_seek is not None:
                    base_mono = time.monotonic() - (pending_seek / 1000.0)
                    with self._state_lock:
                        self._seq_base_mono = base_mono
                    if has_media and self.media.is_running():
                        self.media.seek(pending_seek / 1000.0)
                        last_media_poll = time.monotonic() + 0.12
                    next_frame_mono = time.monotonic()

                if paused:
                    was_paused = True
                    self._seq_wake.wait(timeout=0.05)
                    self._seq_wake.clear()
                    with self._state_lock:
                        base_mono = time.monotonic() - (self._seq_pos_ms / 1000.0)
                        self._seq_base_mono = base_mono
                    next_frame_mono = time.monotonic()
                    continue

                if was_paused:
                    was_paused = False
                    last_media_poll = time.monotonic() + 0.12
                    with self._state_lock:
                        base_mono = time.monotonic() - (self._seq_pos_ms / 1000.0)
                        self._seq_base_mono = base_mono
                    next_frame_mono = time.monotonic()

                now_mono = time.monotonic()
                cur_ms = (now_mono - base_mono) * 1000.0

                if has_media and (now_mono - last_media_poll) >= 0.08:
                    last_media_poll = now_mono
                    m_pos = self.media.get_position_sec()
                    if m_pos is not None and m_pos >= 0.0:
                        cfg_now = self.get_config()
                        av_ms = cfg_now.av_offset_ms + proj.av_offset_ms
                        target_ms_from_media = m_pos * 1000.0 - av_ms
                        drift = target_ms_from_media - cur_ms
                        if abs(drift) > 350.0:
                            base_mono = now_mono - (max(0.0, target_ms_from_media) / 1000.0)
                            cur_ms = max(0.0, target_ms_from_media)
                        elif abs(drift) > 12.0:
                            base_mono -= (drift * 0.08) / 1000.0
                            cur_ms = (now_mono - base_mono) * 1000.0
                        with self._state_lock:
                            self._seq_base_mono = base_mono

                end_bound = float(loop_e) if (loop_flag and loop_e > loop_s + 200) else float(proj.duration_ms)
                start_bound = float(loop_s) if (loop_flag and loop_e > loop_s + 200) else 0.0

                if cur_ms >= end_bound:
                    if loop_flag:
                        cur_ms = start_bound
                        base_mono = time.monotonic() - (cur_ms / 1000.0)
                        with self._state_lock:
                            self._seq_base_mono = base_mono
                        if has_media and self.media.is_running():
                            self.media.seek(cur_ms / 1000.0)
                            last_media_poll = time.monotonic() + 0.12
                    else:
                        with self._state_lock:
                            self._seq_pos_ms = float(proj.duration_ms)
                            self._show_pos_sec = proj.duration_ms / 1000.0
                            if self._command_seq == cmd_seq:
                                self._mode = "idle"
                                self._paused = False
                        if self._preview_callback is not None:
                            cfg_end = self.get_config()
                            rgb_end, _, _ = self.sequencer.render_frame(proj, float(proj.duration_ms), cfg_end)
                            self._preview_callback(int(round(proj.duration_ms)), rgb_end.tobytes(), 0, True)
                        break

                with self._state_lock:
                    if self._paused or self._command_seq != cmd_seq or self._mode != "sequencer":
                        continue
                    self._seq_pos_ms = cur_ms
                    self._show_pos_sec = cur_ms / 1000.0
                    self._show_duration_sec = proj.duration_ms / 1000.0
                    self._show_fps = float(fps)

                cfg = self.get_config()
                max_safe_la = max(45, 46_000 // max(1, fps))
                # Keep interactive Sequencer lookahead ultra-tight (<=65 ms, or Hue lead + 15 ms up to 90 ms)
                # so pressing Pause freezes ESP32 + Hue with zero perceptible overshoot.
                hue_needs = (
                    max(65, min(90, int(cfg.hue.latency_offset_ms) + 15))
                    if (cfg.hue.enabled and cfg.hue.entertainment_channels())
                    else 65
                )
                la_ms = min(cfg.lookahead_ms, max_safe_la, hue_needs)
                render_ms = min(float(proj.duration_ms), cur_ms + (la_ms if live_out else 0.0))

                rgb_u8, fseq_bytes, _ = self.sequencer.render_frame(proj, render_ms, cfg)
                with self._seq_frame_lock:
                    with self._state_lock:
                        if self._paused or self._command_seq != cmd_seq or self._mode != "sequencer" or self._calib_driver is not None:
                            continue
                    if self._preview_callback is not None:
                        self._preview_callback(int(round(cur_ms)), rgb_u8.tobytes(), 1, False)
                    if live_out:
                        target_us = master_clock_us() + la_ms * 1000
                        target_ms = (target_us // 1000) & 0xFFFFFFFF
                        self._send_fseq_frame(fseq_bytes, target_us)
                        with self._state_lock:
                            self._seq_sent_targets.append(target_ms)

                next_frame_mono += period_s
                sleep_s = next_frame_mono - time.monotonic()
                if sleep_s > 0.001:
                    self._seq_wake.wait(timeout=sleep_s)
                    self._seq_wake.clear()
                elif sleep_s < -0.15:
                    next_frame_mono = time.monotonic()
        finally:
            self.media.stop()
            with self._state_lock:
                self._media_synced = False
                self._seq_session_project_id = ""
                self._seq_session_media_file = None
                self._seq_sent_targets.clear()

    def _run_idle_step(self) -> None:
        # Yield control immediately when live xLights DDP Bridge is active / holding
        if self.ddp_bridge.is_active():
            self._was_bridge_active = True
            self._idle_next_target_us = 0
            self._stop.wait(timeout=0.05)
            return

        if self._was_bridge_active:
            self._was_bridge_active = False
            self._idle_fade_start_mono = time.monotonic()

        active_previews = self._get_active_previews()

        with self._cfg_lock:
            cfg = self.config
            all_controllers = [c for c in cfg.controllers if c.ip]
            global_eff = self._global_effect_from_cfg(cfg)
            group_map = self._build_group_effect_map(cfg.groups)
            group_tr_map = self._build_group_transition_map(cfg.groups)
            global_on_ms = int(cfg.power_on_ms)
            global_off_ms = int(cfg.power_off_ms)
            hue_on_lead_ms = int(cfg.hue_turn_on_lead_ms)
            fps = self._compute_idle_fps(cfg, group_map=group_map, global_eff=global_eff)
            raw_global_brightness = cfg.global_brightness
            raw_ww_brightness = cfg.warm_white.brightness
            idle_mode_snap = cfg.idle_mode
            cfg_lookahead_ms = cfg.lookahead_ms
            gamma = cfg.gamma
            hue_cfg = cfg.hue
            kasa_cfg = cfg.kasa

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
        ctrl_fade_data: Dict[str, Tuple[Dict[str, int], Dict[str, EffectOverride]]] = {}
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
            )
            if c_fading:
                any_fade_active = True
            if should_send:
                normal_controllers.append(ctrl)
                ctrl_fade_data[ctrl.id] = (s_map, e_map)

        is_sync_test = idle_mode_snap in ("fast_chase", "chase_strobe", "sync_strobe")
        interactive = (now_mono < self._interactive_until_mono) and (not is_sync_test) and (not active_previews)

        # Keep fades and interactive slider drags locked at >= 60 Hz for silky motion
        if (interactive or any_fade_active) and fps < 60 and not is_sync_test:
            fps = 60

        # Keep <= 46 frames in flight so 64-slot ESP32 ring buffers never drop at 160-256 Hz.
        # In normal ambient modes, cap idle lookahead tight (~55-90 ms) so cold slider taps & toggles
        # never wait behind 250 ms of queued frames (while precision sync tests keep full lookahead).
        max_safe_lookahead_ms = max(80, 46_000 // max(1, fps))
        if not is_sync_test:
            hue_lead = (
                int(hue_cfg.latency_offset_ms)
                if (hue_cfg.enabled and hue_cfg.entertainment_channels())
                else 0
            )
            ambient_la_cap = max(55, min(90, hue_lead + 15))
            lookahead_ms = min(cfg_lookahead_ms, max_safe_lookahead_ms, ambient_la_cap)
        else:
            lookahead_ms = min(cfg_lookahead_ms, max_safe_lookahead_ms)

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

        if interactive:
            # Zero-lookahead immediate mode during active slider dragging:
            # ESP32 latches immediate frames in ~2-4 ms; force resnap once drag finishes.
            self._idle_next_target_us = 0
            target_us = now_us
        else:
            # Maintain an exact fixed-cadence target timestamp grid (zero drift/jitter, exact rational grid)
            resnap_threshold_us = max(80_000, frame_period_us * 2)
            if (
                self._idle_next_target_us == 0
                or self._idle_last_fps != fps
                or abs((self._idle_next_target_us - now_us) - lookahead_us) > resnap_threshold_us
            ):
                # Epoch-aligned rational grid rounded to nearest us so t_sec * fps stays within +-0.0001 of an integer
                base_us = now_us + lookahead_us
                self._idle_tick = (base_us * fps + 500_000) // 1_000_000
                self._idle_next_target_us = (self._idle_tick * 1_000_000 + (fps // 2)) // fps
                self._idle_last_fps = fps

            target_us = self._idle_next_target_us
            self._idle_tick += 1
            self._idle_next_target_us = (self._idle_tick * 1_000_000 + (fps // 2)) // fps

        target_ms = (target_us // 1000) & 0xFFFFFFFF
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
            build_brightness_gamma_lut(global_brightness, gamma)
            if (global_brightness < 255 or gamma > 1.01)
            else None
        )

        if normal_controllers:
            frames: List[Tuple[ControllerConfig, bytes]] = []
            for ctrl in normal_controllers:
                s_map, e_map = ctrl_fade_data.get(ctrl.id, (None, None))
                data = self._render_controller_idle_frame(
                    ctrl=ctrl,
                    t_sec=t_sec,
                    global_brightness=global_brightness,
                    gamma=gamma,
                    wire_lut=wire_lut,
                    shimmer_frame=f_idx,
                    current_tick=0,
                    fps=fps,
                    group_map=group_map,
                    global_eff=global_eff,
                    scale_map=s_map,
                    render_eff_map=e_map,
                )
                if data:
                    frames.append((ctrl, data))

            if frames:
                if interactive:
                    # 1. Instant latch on ESP32s via 10-byte immediate DDP (~2-4 ms glass-to-LEDs)
                    with self._tx_lock:
                        self.streamer.send_paced_frames(
                            frames,
                            target_ms=target_ms,
                            brightness=255,
                            gamma=1.0,
                            pace_window_sec=0.0,
                            immediate=True,
                        )
                    # 2. Overwrite any <=2 still-future buffered lookahead slots in-place so zero old
                    #    frames pop & flicker backwards during the first ~55 ms of a drag.
                    if self._idle_sent_targets:
                        now_ms_u32 = target_ms
                        live_future: List[int] = []
                        seen_ts: set[int] = set()
                        for ts in list(self._idle_sent_targets):
                            u32 = ts & 0xFFFFFFFF
                            if u32 in seen_ts:
                                continue
                            delta = ((u32 - now_ms_u32 + 0x80000000) & 0xFFFFFFFF) - 0x80000000
                            if -15 <= delta <= 400:
                                seen_ts.add(u32)
                                live_future.append(u32)
                        self._idle_sent_targets.clear()
                        for ts in live_future:
                            self._idle_sent_targets.append(ts)
                        if live_future:
                            with self._tx_lock:
                                for ts in live_future:
                                    self.streamer.send_paced_frames(
                                        frames,
                                        target_ms=ts,
                                        brightness=255,
                                        gamma=1.0,
                                        pace_window_sec=0.0,
                                        immediate=False,
                                    )
                else:
                    with self._tx_lock:
                        self.streamer.send_paced_frames(
                            frames,
                            target_ms=target_ms,
                            brightness=255,
                            gamma=1.0,
                            pace_window_sec=(frame_period_us / 1_000_000.0) * 0.45,
                        )
                    self._idle_sent_targets.append(target_ms)

        if preview_frames:
            with self._tx_lock:
                self.streamer.send_paced_frames(
                    preview_frames,
                    target_ms=target_ms,
                    brightness=max(200, global_brightness),
                    gamma=1.0,
                    pace_window_sec=0.002,
                )

        # Stream synchronized Hue Entertainment frame (or native CLIP v2 static idle) if enabled.
        # In interactive drag mode, immediately flush DTLS at up to 50 Hz (19.5 ms min gap) and
        # always push native static target updates without delay.
        hue_due = (
            (self.hue.mode == "native_idle" or (target_us - self._idle_last_hue_us) >= 19_500)
            if interactive
            else (fps <= 100 or (target_us - self._idle_last_hue_us) >= 9_500)
        )
        if hue_cfg.enabled and hue_cfg.channels and hue_due:
            self._idle_last_hue_us = target_us
            self._submit_hue_idle_frame(
                hue_cfg=hue_cfg,
                t_sec=t_sec,
                target_us=target_us,
                global_eff=global_eff,
                group_map=group_map,
                global_brightness=global_brightness,
                raw_global_brightness=raw_global_brightness,
                gamma=gamma,
                is_fading=(self._idle_fade_start_mono > 0.0),
                flush_immediate=interactive,
                group_tr_map=group_tr_map,
                global_on_ms=global_on_ms,
                global_off_ms=global_off_ms,
                hue_on_lead_ms=hue_on_lead_ms,
            )

        # Gentle LAN control for TP-Link Kasa devices (throttled to <= 10 Hz here; worker enforces safe <= 1.25 Hz for animations)
        if kasa_cfg.enabled and kasa_cfg.devices and (target_us - self._idle_last_kasa_us) >= 95_000:
            self._idle_last_kasa_us = target_us
            self._submit_kasa_idle_frame(
                kasa_cfg=kasa_cfg,
                t_sec=t_sec,
                global_eff=global_eff,
                group_map=group_map,
                global_brightness=global_brightness,
                raw_global_brightness=raw_global_brightness,
                gamma=gamma,
                group_tr_map=group_tr_map,
                global_on_ms=global_on_ms,
                global_off_ms=global_off_ms,
            )

        if interactive:
            # Minimum 10 ms pacing (<= 100 Hz UDP ceiling), then wake immediately on next slider event
            # or render at 60 Hz continuously while dragging.
            min_gap_s = 0.010
            frame_gap_s = 1.0 / max(60, fps)
            rem_min = min_gap_s - (time.monotonic() - now_mono)
            if rem_min > 0.001:
                self._stop.wait(timeout=rem_min)
            if not self._stop.is_set():
                rem_frame = frame_gap_s - (time.monotonic() - now_mono)
                if rem_frame > 0.001:
                    self._idle_wake.wait(timeout=rem_frame)
                    self._idle_wake.clear()
        else:
            # Sleep precisely until the next fixed-grid send time, waking immediately on interactive control!
            next_send_us = self._idle_next_target_us - lookahead_us
            wait_us = next_send_us - master_clock_us()
            if wait_us > 1500:
                if self._idle_wake.wait(timeout=(wait_us - 1000) / 1_000_000.0):
                    self._idle_wake.clear()
                    return
            while not self._stop.is_set() and master_clock_us() < next_send_us:
                if self._idle_wake.is_set():
                    self._idle_wake.clear()
                    break
                time.sleep(0.0001)

    def _run_show_session(self, show: ShowItem, start_cmd_seq: int) -> None:
        fseq_path = os.path.join(self.fseq_dir, show.fseq_file)
        logger.info("Starting show '%s' (%s)", show.name, show.fseq_file)
        hue_snap = self.get_hue_config_snapshot()
        if hue_snap.enabled and hue_snap.area_id and hue_snap.entertainment_channels():
            self.hue.prepare_entertainment()

        try:
            reader = FseqReader(fseq_path)
        except Exception as exc:
            logger.error("Failed to open FSEQ '%s': %s", fseq_path, exc)
            self.stop_show()
            return

        step_ms = reader.header.step_time_ms
        step_sec = step_ms / 1000.0
        frame_count = reader.header.frame_count
        duration_sec = reader.header.duration_sec

        with self._state_lock:
            self._show_duration_sec = duration_sec
            self._show_fps = reader.header.fps
            self._show_pos_sec = 0.0

        # Launch audio or HDMI video via mpv if attached
        media_active = False
        if show.media_file:
            media_path = os.path.join(self.media_dir, show.media_file)
            is_video = (show.media_type == "video") or (
                show.media_type == "none" and detect_media_type(show.media_file) == "video"
            )
            cfg = self.get_config()
            media_active = self.media.play(
                media_path,
                is_video=is_video,
                volume=cfg.volume,
                audio_delay_ms=cfg.media_audio_delay_ms,
            )

        # Disable cyclic GC during active playback to eliminate pause spikes
        gc.collect()
        gc_was_enabled = gc.isenabled()
        gc.disable()

        try:
            with self._cfg_lock:
                init_global_av_ms = self.config.av_offset_ms
            with self._state_lock:
                init_show_av_ms = (
                    self._active_show.av_offset_ms
                    if self._active_show is not None
                    else show.av_offset_ms
                )
            prev_total_av_offset_us = (init_global_av_ms + init_show_av_ms) * 1000
            # Show origin on master clock (microseconds when show t=0 occurred)
            show_origin_us = master_clock_us() + prev_total_av_offset_us
            last_media_poll = 0.0
            pll_lock_snaps = 0  # Allow 2 quick initial snaps (~0.5s & ~1.0s) as VLC settles
            pll_err_ema_us = 0.0
            pll_big_err_streak = 0
            # Cap per-poll PLL slew to <= 8% of one frame (max 1.0 ms) so VLC's ~250 ms
            # timestamp quantization can never compress frame spacing into RMT wire time.
            max_pll_slew_us = min(1_000, max(250, int(step_ms * 1000 * 0.08)))
            last_sent_frame = -1
            pause_started_us: Optional[int] = None

            while not self._stop.is_set():
                with self._state_lock:
                    if self._command_seq != start_cmd_seq or self._mode != "show":
                        break
                    paused = self._paused
                    loop_enabled = self._loop_show
                    pending_seek = self._pending_seek
                    self._pending_seek = None
                    active_show_av_ms = (
                        self._active_show.av_offset_ms
                        if self._active_show is not None
                        else show.av_offset_ms
                    )

                now_us = master_clock_us()

                # Handle pause cleanly without losing position
                if paused:
                    if pause_started_us is None:
                        pause_started_us = now_us
                    time.sleep(0.05)
                    continue
                elif pause_started_us is not None:
                    show_origin_us += now_us - pause_started_us
                    pause_started_us = None
                    pll_err_ema_us = 0.0
                    pll_big_err_streak = 0

                # Lightweight reference snapshot under lock (avoids deep-copying AppConfig at 100+ Hz)
                with self._cfg_lock:
                    cfg = self.config
                    controllers = [c for c in cfg.controllers if c.ip]
                    hue_cfg = cfg.hue
                    global_brightness = cfg.global_brightness
                    gamma = cfg.gamma
                    lookahead_ms = cfg.lookahead_ms
                    global_av_offset_ms = cfg.av_offset_ms
                    media_audio_delay_ms = cfg.media_audio_delay_ms
                    volume = cfg.volume

                total_av_offset_us = (global_av_offset_ms + active_show_av_ms) * 1000
                lookahead_us = lookahead_ms * 1000

                # Apply live global or per-show A/V offset slider adjustments immediately
                if total_av_offset_us != prev_total_av_offset_us:
                    delta_us = total_av_offset_us - prev_total_av_offset_us
                    show_origin_us += delta_us
                    prev_total_av_offset_us = total_av_offset_us
                    pll_err_ema_us = 0.0
                    pll_big_err_streak = 0
                    if delta_us > 0:
                        last_sent_frame = -1

                # Handle manual seek (preserving current A/V offset)
                if pending_seek is not None:
                    show_origin_us = now_us - int(pending_seek * 1_000_000) + total_av_offset_us
                    last_sent_frame = -1
                    pll_lock_snaps = 0
                    pll_err_ema_us = 0.0
                    pll_big_err_streak = 0
                    last_media_poll = time.monotonic()

                current_show_us = now_us - show_origin_us
                with self._state_lock:
                    self._show_pos_sec = max(0.0, min(duration_sec, current_show_us / 1_000_000.0))

                # Determine the lookahead frame to transmit right now
                future_show_us = current_show_us + lookahead_us
                target_frame_idx = int(future_show_us // (step_ms * 1000))

                if target_frame_idx >= frame_count:
                    if current_show_us >= int(duration_sec * 1_000_000):
                        if loop_enabled:
                            show_origin_us = master_clock_us() + total_av_offset_us
                            last_sent_frame = -1
                            pll_lock_snaps = 0
                            pll_err_ema_us = 0.0
                            pll_big_err_streak = 0
                            if show.media_file:
                                media_path = os.path.join(self.media_dir, show.media_file)
                                is_video = (show.media_type == "video") or (
                                    detect_media_type(show.media_file) == "video"
                                )
                                media_active = self.media.play(
                                    media_path,
                                    is_video=is_video,
                                    volume=volume,
                                    audio_delay_ms=media_audio_delay_ms,
                                )
                            continue
                        # Show completed cleanly
                        break
                    time.sleep(0.01)
                    continue

                if target_frame_idx <= last_sent_frame:
                    # Wait until next frame boundary enters our lookahead window
                    next_frame_show_us = (last_sent_frame + 1) * step_ms * 1000
                    wait_us = (next_frame_show_us - lookahead_us) - current_show_us
                    if wait_us > 1500:
                        self._stop.wait(timeout=min(0.02, (wait_us - 1000) / 1_000_000.0))
                    else:
                        time.sleep(0.0002)
                    continue

                # Avoid sending burst of skipped frames after a seek
                if target_frame_idx > last_sent_frame + 1 and last_sent_frame >= 0:
                    send_idx = target_frame_idx
                else:
                    send_idx = max(0, target_frame_idx)

                raw_frame = reader.read_frame(send_idx)
                frame_target_pi_us = show_origin_us + send_idx * step_ms * 1000
                frame_target_ms = (frame_target_pi_us // 1000) & 0xFFFFFFFF

                smooth_show_bri = int(
                    round(self._fader.step_slider("global_bri", float(global_brightness), step_sec))
                )
                ctrl_frames: List[Tuple[ControllerConfig, bytes]] = []
                for ctrl in controllers:
                    s_map, _, should_send, _ = self._step_controller_fades(ctrl, step_sec)
                    if not should_send:
                        continue
                    mapped = self._extract_controller_fseq_frame(ctrl, raw_frame)
                    if mapped:
                        ctrl_frames.append(
                            (ctrl, self._apply_strip_postprocess(ctrl, mapped, scale_map=s_map))
                        )

                with self._tx_lock:
                    self.streamer.send_paced_frames(
                        ctrl_frames,
                        target_ms=frame_target_ms,
                        brightness=smooth_show_bri,
                        gamma=gamma,
                        pace_window_sec=step_sec * 0.45,
                    )
                if hue_cfg.enabled and hue_cfg.entertainment_channels():
                    self._submit_hue_fseq_frame(
                        hue_cfg=hue_cfg,
                        raw_frame=raw_frame,
                        target_us=frame_target_pi_us,
                        global_brightness=smooth_show_bri,
                        gamma=gamma,
                    )
                last_sent_frame = send_idx

                # Smooth, rate-limited media clock PLL (polled right AFTER sending a frame).
                # media.get_position_sec() returns edge-interpolated libvlc time (accurate to ~3 ms).
                # Allow 2 initial locks (~0.5s and ~1.0s) as VLC settles, then gentle rate-limited slew.
                poll_interval = 0.5 if pll_lock_snaps >= 2 else (0.55 if pll_lock_snaps == 1 else 0.10)
                if media_active and (time.monotonic() - last_media_poll >= poll_interval):
                    last_media_poll = time.monotonic()
                    mpos = self.media.get_position_sec()
                    if mpos is not None:
                        poll_now_us = master_clock_us()
                        observed_origin_us = poll_now_us - int(mpos * 1_000_000) + total_av_offset_us
                        err_us = observed_origin_us - show_origin_us
                        if pll_lock_snaps < 2:
                            if err_us > 0:
                                last_sent_frame = -1
                            show_origin_us = observed_origin_us
                            pll_lock_snaps += 1
                            pll_err_ema_us = 0.0
                            pll_big_err_streak = 0
                        elif abs(err_us) > 350_000:
                            # Require 2 consecutive large-error reads before snapping mid-show
                            pll_big_err_streak += 1
                            if pll_big_err_streak >= 2:
                                if err_us > 0:
                                    last_sent_frame = -1
                                show_origin_us = observed_origin_us
                                pll_err_ema_us = 0.0
                                pll_big_err_streak = 0
                        else:
                            pll_big_err_streak = 0
                            pll_err_ema_us = 0.70 * pll_err_ema_us + 0.30 * err_us
                            if abs(pll_err_ema_us) > 5_000:
                                step_us = int(pll_err_ema_us * 0.35)
                                if step_us > max_pll_slew_us:
                                    step_us = max_pll_slew_us
                                elif step_us < -max_pll_slew_us:
                                    step_us = -max_pll_slew_us
                                show_origin_us += step_us
                                pll_err_ema_us -= step_us
                        with self._state_lock:
                            self._media_synced = True
                    elif not self.media.is_running():
                        media_active = False

        finally:
            reader.close()
            self.media.stop()
            if gc_was_enabled:
                gc.enable()
                gc.collect()

            with self._state_lock:
                if self._command_seq == start_cmd_seq and self._mode == "show":
                    self._mode = "idle"
                    self._active_show = None
                    self._paused = False
                    self._show_pos_sec = 0.0
                    self._media_synced = False
                    self._idle_fade_start_mono = time.monotonic()
            logger.info("Show '%s' finished; returning to idle mode (%s)", show.name, self.config.idle_mode)

    def _send_fseq_frame(
        self,
        raw_frame: bytes,
        target_us: int,
        immediate: bool = False,
        flush_hue: bool = False,
        pace_window_sec: float = 0.004,
    ) -> None:
        """Send one raw xLights/Sequencer `.fseq` frame to enabled ESP32 nodes & Entertainment Hue bulbs.

        Extra Hue lights outside the Entertainment Area (`in_entertainment=False`) are strictly excluded.
        """
        with self._cfg_lock:
            cfg = self.config
            controllers = [c for c in cfg.controllers if c.enabled and c.ip]
            hue_cfg = cfg.hue
            global_brightness = cfg.global_brightness
            gamma = cfg.gamma

        ent_hue = hue_cfg.entertainment_channels() if hue_cfg.enabled else []
        if ent_hue and hue_cfg.area_id:
            self.hue.prepare_entertainment()

        target_ms = (target_us // 1000) & 0xFFFFFFFF
        ctrl_frames: List[Tuple[ControllerConfig, bytes]] = []
        for ctrl in controllers:
            mapped = self._extract_controller_fseq_frame(ctrl, raw_frame)
            if mapped:
                ctrl_frames.append((ctrl, self._apply_strip_postprocess(ctrl, mapped)))

        if ctrl_frames:
            with self._tx_lock:
                self.streamer.send_paced_frames(
                    ctrl_frames,
                    target_ms=target_ms,
                    brightness=global_brightness,
                    gamma=gamma,
                    pace_window_sec=0.0 if immediate else pace_window_sec,
                    immediate=immediate,
                )

        if ent_hue:
            self._submit_hue_fseq_frame(
                hue_cfg=hue_cfg,
                raw_frame=raw_frame,
                target_us=target_us,
                global_brightness=global_brightness,
                gamma=gamma,
                flush_immediate=flush_hue,
            )

    def _freeze_sequencer_frame(self, raw_frame: bytes) -> None:
        """Freeze ESP32 TetraNodes and Hue Entertainment bulbs onto `raw_frame` in <5 ms.

        1. Fires an immediate non-timestamped DDP frame (ESP32 #1 priority latch; also stops
           node-side frame interpolation) and flushes Hue's DTLS queue with zero smoothing.
        2. Overwrites any still-future timestamped slots previously queued in ESP32 jitter
           buffers with the exact same frozen frame (in-place targetMs match in ddp_receiver.h)
           so zero previously buffered frames animate past the pause point!
        """
        with self._state_lock:
            sent_targets = list(self._seq_sent_targets)
            self._seq_sent_targets.clear()

        with self._cfg_lock:
            cfg = self.config
            controllers = [c for c in cfg.controllers if c.enabled and c.ip]
            hue_cfg = cfg.hue
            global_brightness = cfg.global_brightness
            gamma = cfg.gamma

        ent_hue = hue_cfg.entertainment_channels() if hue_cfg.enabled else []
        if ent_hue and hue_cfg.area_id:
            self.hue.prepare_entertainment()

        ctrl_frames: List[Tuple[ControllerConfig, bytes]] = []
        for ctrl in controllers:
            mapped = self._extract_controller_fseq_frame(ctrl, raw_frame)
            if mapped:
                ctrl_frames.append((ctrl, self._apply_strip_postprocess(ctrl, mapped)))

        now_us = master_clock_us()
        now_ms = (now_us // 1000) & 0xFFFFFFFF

        # 1. Instant latch on ESP32s (immediate DDP) + instant flush on Hue DTLS
        if ctrl_frames:
            with self._tx_lock:
                self.streamer.send_paced_frames(
                    ctrl_frames,
                    target_ms=now_ms,
                    brightness=global_brightness,
                    gamma=gamma,
                    pace_window_sec=0.0,
                    immediate=True,
                )

        if ent_hue:
            self._submit_hue_fseq_frame(
                hue_cfg=hue_cfg,
                raw_frame=raw_frame,
                target_us=now_us,
                global_brightness=global_brightness,
                gamma=gamma,
                flush_immediate=True,
            )

        # 2. Overwrite any still-future queued ESP32 timestamps in-place with the frozen frame
        if ctrl_frames and sent_targets:
            future_ts: List[int] = []
            seen: set[int] = set()
            for ts in sent_targets:
                u32 = ts & 0xFFFFFFFF
                if u32 in seen:
                    continue
                delta = ((u32 - now_ms + 0x80000000) & 0xFFFFFFFF) - 0x80000000
                if -15 <= delta <= 400:
                    seen.add(u32)
                    future_ts.append(u32)
            if future_ts:
                with self._tx_lock:
                    for ts in future_ts:
                        self.streamer.send_paced_frames(
                            ctrl_frames,
                            target_ms=ts,
                            brightness=global_brightness,
                            gamma=gamma,
                            pace_window_sec=0.0,
                            immediate=False,
                        )

    def _on_bridge_frame(self, raw_frame: bytes, _source_ip: str) -> None:
        """Forward a live xLights DDP frame to all ESP32 TetraNodes and Entertainment Hue bulbs."""
        with self._state_lock:
            if self._mode == "show":
                return

        with self._cfg_lock:
            cfg = self.config
            controllers = [c for c in cfg.controllers if c.enabled and c.ip]
            hue_cfg = cfg.hue
            global_brightness = cfg.global_brightness
            gamma = cfg.gamma
            lookahead_ms = cfg.lookahead_ms

        ent_hue = hue_cfg.entertainment_channels() if hue_cfg.enabled else []

        # Keep live preview snappy (~80-100ms) while still leaving enough headroom
        # for synchronized ESP32 jitter buffering + Hue pre-fire sync lead!
        if ent_hue and hue_cfg.area_id:
            self.hue.prepare_entertainment()
        hue_lead = hue_cfg.latency_offset_ms if ent_hue else 0
        bridge_lead_ms = min(lookahead_ms, max(80, hue_lead + 20))
        target_us = master_clock_us() + bridge_lead_ms * 1000
        target_ms = (target_us // 1000) & 0xFFFFFFFF

        ctrl_frames: List[Tuple[ControllerConfig, bytes]] = []
        for ctrl in controllers:
            mapped = self._extract_controller_fseq_frame(ctrl, raw_frame)
            if mapped:
                ctrl_frames.append((ctrl, self._apply_strip_postprocess(ctrl, mapped)))

        if ctrl_frames:
            with self._tx_lock:
                self.streamer.send_paced_frames(
                    ctrl_frames,
                    target_ms=target_ms,
                    brightness=global_brightness,
                    gamma=gamma,
                    pace_window_sec=0.004,
                )

        if ent_hue:
            self._submit_hue_fseq_frame(
                hue_cfg=hue_cfg,
                raw_frame=raw_frame,
                target_us=target_us,
                global_brightness=global_brightness,
                gamma=gamma,
            )

    @staticmethod
    def _compute_hue_static_native_target(
        ch: HueChannelConfig,
        eff: EffectOverride,
        native_gb: int,
        lut: bytes,
    ) -> Dict[str, Any]:
        """Compute native CLIP v2 target dict for one Hue light in a static mode (off/solid/white)."""
        is_on = bool(ch.power and ch.brightness > 0 and native_gb > 0 and eff.mode != "off")
        if not is_on:
            return {"on": False}
        if eff.mode == "warm_white_shimmer":
            mirek = warmth_to_mirek(eff.warm_white.warmth)
            eff_bri = (eff.warm_white.brightness / 255.0) * (native_gb / 255.0) * (ch.brightness / 255.0)
            if eff_bri <= 0.002:
                return {"on": False}
            return {
                "on": True,
                "brightness": max(1.0, min(100.0, eff_bri * 100.0)),
                "mirek": mirek,
            }
        # Default / solid color
        sc = eff.solid_color or [255, 190, 100]
        r0 = max(0, min(255, sc[0] if len(sc) > 0 else 255))
        g0 = max(0, min(255, sc[1] if len(sc) > 1 else 190))
        b0 = max(0, min(255, sc[2] if len(sc) > 2 else 100))
        x, y, bri = rgbcct_to_hue_xy_bri(lut[r0], lut[g0], lut[b0], 0.0, 0.0)
        pure_white = (r0 == g0 == b0 and r0 > 0)
        eff_bri = bri * (ch.brightness / 255.0)
        if eff_bri <= 0.002:
            return {"on": False}
        if pure_white:
            return {
                "on": True,
                "brightness": max(1.0, min(100.0, eff_bri * 100.0)),
                "mirek": 153,
            }
        return {
            "on": True,
            "brightness": max(1.0, min(100.0, eff_bri * 100.0)),
            "xy": (x, y),
        }

    def _sync_extra_hue_static_snapshot(self) -> None:
        """Push an immediate CLIP v2 snapshot for Hue lights (batched Entertainment + Extra when idle).

        - When idle and all active Entertainment bulbs are static, submits Entertainment + Extra
          targets together via `submit_native_batch` so the Hue Bridge fires ONE synchronized
          `grouped_light` Zigbee multicast across all matching bulbs immediately!
        - While a `.fseq` / Sequencer show or animated DTLS effect is running on Entertainment
          bulbs, pushes only Extra lights so they stay responsive without touching DTLS streaming.
        """
        with self._state_lock:
            in_show = self._mode in ("show", "sequencer")
        with self._cfg_lock:
            cfg = self.config
            hue_cfg = cfg.hue
            if not hue_cfg.enabled:
                return
            ent_channels = hue_cfg.entertainment_channels()
            extra_channels = hue_cfg.extra_channels()
            if not ent_channels and not extra_channels:
                return
            global_eff = self._global_effect_from_cfg(cfg)
            group_map = self._build_group_effect_map(cfg.groups)
            group_tr_map = self._build_group_transition_map(cfg.groups)
            global_on_ms = int(cfg.power_on_ms)
            global_off_ms = int(cfg.power_off_ms)
            hue_on_lead_ms = int(cfg.hue_turn_on_lead_ms)
            native_gb = cfg.global_brightness
            gamma = cfg.gamma

        lut = build_brightness_gamma_lut(native_gb, gamma)

        extra_targets: Optional[Dict[int, Dict[str, Any]]] = None
        extra_transitions: Dict[int, Tuple[int, int]] = {}
        if extra_channels:
            extra_targets = {}
            for ch in extra_channels:
                tid = f"hue:{ch.channel_id}"
                extra_transitions[ch.channel_id] = self._resolve_transition(
                    ch.transition, tid, group_tr_map, global_on_ms, global_off_ms
                )
                eff = self._resolve_effect(ch.effect, tid, group_map, global_eff)
                if eff.mode in ("off", "solid", "warm_white_shimmer") or not ch.power or ch.brightness <= 0 or native_gb <= 0:
                    extra_targets[ch.channel_id] = self._compute_hue_static_native_target(ch, eff, native_gb, lut)
                else:
                    eff_bri = (native_gb / 255.0) * (ch.brightness / 255.0)
                    extra_targets[ch.channel_id] = {
                        "on": True,
                        "brightness": max(1.0, min(100.0, eff_bri * 100.0)),
                        "mirek": warmth_to_mirek(eff.warm_white.warmth),
                    }

        ent_targets: Optional[Dict[int, Dict[str, Any]]] = None
        ent_transitions: Dict[int, Tuple[int, int]] = {}
        if (not in_show) and hue_cfg.native_static_idle and hue_cfg.area_id and ent_channels:
            ent_effs = [
                self._resolve_effect(ch.effect, f"hue:{ch.channel_id}", group_map, global_eff)
                for ch in ent_channels
            ]
            if all(
                (not ch.power) or eff.mode in ("off", "solid", "warm_white_shimmer")
                for ch, eff in zip(ent_channels, ent_effs)
            ):
                ent_targets = {}
                for ch, eff in zip(ent_channels, ent_effs):
                    ent_targets[ch.channel_id] = self._compute_hue_static_native_target(ch, eff, native_gb, lut)
                    ent_transitions[ch.channel_id] = self._resolve_transition(
                        ch.transition, f"hue:{ch.channel_id}", group_tr_map, global_on_ms, global_off_ms
                    )

        if ent_targets is not None or extra_targets is not None:
            self.hue.submit_native_batch(
                ent_targets=ent_targets,
                extra_targets=extra_targets,
                ent_transitions=ent_transitions if ent_targets is not None else None,
                extra_transitions=extra_transitions if extra_targets is not None else None,
                turn_on_lead_ms=hue_on_lead_ms,
            )

    @staticmethod
    def _compute_kasa_static_target(
        dev: KasaDeviceConfig,
        eff: EffectOverride,
        native_gb: int,
    ) -> Dict[str, Any]:
        """Compute static LAN target for one Kasa plug, dimmer, or color/CT bulb."""
        is_on = bool(dev.power and native_gb > 0 and eff.mode != "off")
        if not is_on:
            return {"on": False}
        if not dev.supports_dimming:
            # Plain relay plug or wall switch (HS103, HS200): cleanly ON, never dimmed/chattered
            return {"on": True}
        if dev.brightness <= 0:
            return {"on": False}

        if eff.mode == "warm_white_shimmer":
            eff_bri = (eff.warm_white.brightness / 255.0) * (native_gb / 255.0) * (dev.brightness / 255.0)
            if eff_bri <= 0.005:
                return {"on": False}
            out: Dict[str, Any] = {"on": True, "brightness": max(1, min(100, int(round(eff_bri * 100.0))))}
            if dev.supports_ct:
                out["kelvin"] = warmth_to_kelvin(eff.warm_white.warmth, dev.min_kelvin, dev.max_kelvin)
            return out

        # Solid color or static fallback
        sc = eff.solid_color or [255, 190, 100]
        r0 = max(0, min(255, sc[0] if len(sc) > 0 else 255))
        g0 = max(0, min(255, sc[1] if len(sc) > 1 else 190))
        b0 = max(0, min(255, sc[2] if len(sc) > 2 else 100))
        h, s, v = rgb_to_kasa_hsv(r0, g0, b0)
        eff_bri = (v / 100.0) * (native_gb / 255.0) * (dev.brightness / 255.0)
        if eff_bri <= 0.005:
            return {"on": False}
        out = {"on": True, "brightness": max(1, min(100, int(round(eff_bri * 100.0))))}
        if dev.supports_color and not (r0 == g0 == b0 and r0 > 0):
            out["hsv"] = (h, s)
        elif dev.supports_ct:
            out["kelvin"] = dev.max_kelvin if (r0 == g0 == b0) else warmth_to_kelvin(0.55, dev.min_kelvin, dev.max_kelvin)
        return out

    def _sync_kasa_static_snapshot(self) -> None:
        """Push an immediate LAN snapshot for Kasa devices (responsive even while a show plays)."""
        with self._cfg_lock:
            cfg = self.config
            kasa_cfg = cfg.kasa
            active_devs = [d for d in kasa_cfg.devices if d.ip and not d.unsupported_reason]
            if not kasa_cfg.enabled or not active_devs:
                return
            global_eff = self._global_effect_from_cfg(cfg)
            group_map = self._build_group_effect_map(cfg.groups)
            group_tr_map = self._build_group_transition_map(cfg.groups)
            global_on_ms = int(cfg.power_on_ms)
            global_off_ms = int(cfg.power_off_ms)
            native_gb = cfg.global_brightness

        targets: Dict[str, Dict[str, Any]] = {}
        transitions: Dict[str, Tuple[int, int]] = {}
        for dev in active_devs:
            tid = f"kasa:{dev.id}"
            transitions[dev.id] = self._resolve_transition(
                dev.transition, tid, group_tr_map, global_on_ms, global_off_ms
            )
            eff = self._resolve_effect(dev.effect, tid, group_map, global_eff)
            if (not dev.supports_dimming) or eff.mode in ("off", "solid", "warm_white_shimmer") or not dev.power or native_gb <= 0:
                targets[dev.id] = self._compute_kasa_static_target(dev, eff, native_gb)
            else:
                eff_bri = (native_gb / 255.0) * (dev.brightness / 255.0)
                if eff_bri <= 0.005:
                    targets[dev.id] = {"on": False}
                else:
                    t: Dict[str, Any] = {"on": True, "brightness": max(1, min(100, int(round(eff_bri * 100.0))))}
                    if dev.supports_ct:
                        t["kelvin"] = warmth_to_kelvin(eff.warm_white.warmth, dev.min_kelvin, dev.max_kelvin)
                    targets[dev.id] = t
        self.kasa.submit_targets(targets, transitions=transitions)

    def _submit_kasa_idle_frame(
        self,
        kasa_cfg: KasaConfig,
        t_sec: float,
        global_eff: EffectOverride,
        group_map: Dict[str, EffectOverride],
        global_brightness: int,
        raw_global_brightness: int,
        gamma: float,
        group_tr_map: Optional[Dict[str, Tuple[Optional[int], Optional[int]]]] = None,
        global_on_ms: int = 420,
        global_off_ms: int = 550,
    ) -> None:
        """Drive Kasa LAN plugs, dimmers & bulbs (strictly non-show; relays never chatter)."""
        active_devs = [d for d in kasa_cfg.devices if d.ip and not d.unsupported_reason]
        if not active_devs:
            return
        native_gb = raw_global_brightness
        targets: Dict[str, Dict[str, Any]] = {}
        animated_items: List[Tuple[int, KasaDeviceConfig, EffectOverride]] = []

        for idx, dev in enumerate(active_devs):
            eff = self._resolve_effect(dev.effect, f"kasa:{dev.id}", group_map, global_eff)
            is_on = bool(dev.power and native_gb > 0 and eff.mode != "off")
            # Plain relay switches/plugs NEVER animate (prevents mechanical relay chatter!)
            if (not is_on) or (not dev.supports_dimming) or eff.mode in ("off", "solid", "warm_white_shimmer"):
                targets[dev.id] = self._compute_kasa_static_target(dev, eff, native_gb)
            else:
                animated_items.append((idx, dev, eff))

        animated_ids: set[str] = set()
        if animated_items:
            n_anim = len(animated_items)
            anim_devs = [item[1] for item in animated_items]
            vctrl = ControllerConfig(
                id="kasa-virtual",
                name="Kasa",
                ip="127.0.0.1",
                fseq_start_channel=5001,
                strips=[StripConfig(pin=16, count=n_anim, strip_type="fw1906", color_order="RGB", start_channel=0)],
            )
            anim_lut = build_brightness_gamma_lut(global_brightness, gamma)
            rendered: Dict[int, List[Tuple[float, float, float, float, float]]] = {}
            unique_effs = {id(item[2]): item[2] for item in animated_items}

            for eid, eff in unique_effs.items():
                if eff.mode == "shimmer":
                    fake_hue = [
                        HueChannelConfig(channel_id=i, name=d.name, power=True, brightness=255)
                        for i, d in enumerate(anim_devs)
                    ]
                    raw_f = self.rich_shimmer_effect.render_hue_channels(
                        fake_hue, 5001, t_sec, eff.shimmer, global_brightness=global_brightness
                    )
                    rendered[eid] = [
                        (row[1] * (d.brightness / 255.0), row[2] * (d.brightness / 255.0),
                         row[3] * (d.brightness / 255.0), row[4] * (d.brightness / 255.0), row[5] * (d.brightness / 255.0))
                        for row, d in zip(raw_f, anim_devs)
                    ]
                    continue

                if eff.mode == "custom_effect":
                    rgb_m = self._render_custom_effect_rgb_samples(
                        eff, [f"kasa:{d.id}" for d in anim_devs], t_sec, fps=20
                    )
                    scale_g = global_brightness / 255.0
                    rendered[eid] = [
                        (
                            float(rgb_m[i, 0]) * scale_g * (d.brightness / 255.0),
                            float(rgb_m[i, 1]) * scale_g * (d.brightness / 255.0),
                            float(rgb_m[i, 2]) * scale_g * (d.brightness / 255.0),
                            0.0,
                            0.0,
                        )
                        for i, d in enumerate(anim_devs)
                    ]
                    continue

                if eff.mode == "rainbow":
                    raw = render_rainbow_controller(vctrl, t_sec)
                elif eff.mode == "fast_chase":
                    chase_fps = float(eff.test_fps if eff.test_fps >= 10 else self.config.warm_white.fps)
                    raw = render_fast_chase_controller(vctrl, t_sec, eff.test_speed, gamma, target_fps=chase_fps)
                elif eff.mode == "sync_strobe":
                    raw = render_sync_strobe_controller(vctrl, t_sec, eff.test_speed)
                elif eff.mode == "chase_strobe":
                    chase_fps = float(eff.test_fps if eff.test_fps >= 10 else self.config.warm_white.fps)
                    raw = render_chase_strobe_controller(vctrl, t_sec, eff.test_speed, gamma, target_fps=chase_fps)
                else:
                    raw = render_solid_controller(vctrl, eff.solid_color)

                scaled = raw.translate(anim_lut)
                rows: List[Tuple[float, float, float, float, float]] = []
                for a_idx, d in enumerate(anim_devs):
                    cb = d.brightness / 255.0
                    off = a_idx * 5
                    rows.append((
                        scaled[off] * cb, scaled[off + 1] * cb, scaled[off + 2] * cb,
                        scaled[off + 3] * cb, scaled[off + 4] * cb,
                    ))
                rendered[eid] = rows

            for a_idx, (_, dev, eff) in enumerate(animated_items):
                animated_ids.add(dev.id)
                table = rendered.get(id(eff))
                if table is None:
                    targets[dev.id] = {"on": False}
                    continue
                r, g, b, ww, cw = table[a_idx]
                r_tot = min(255.0, r + ww * 1.0 + cw * 0.85)
                g_tot = min(255.0, g + ww * 0.78 + cw * 0.92)
                b_tot = min(255.0, b + ww * 0.42 + cw * 1.0)
                h, s, v = rgb_to_kasa_hsv(r_tot, g_tot, b_tot)
                if v <= 1:
                    targets[dev.id] = {"on": False}
                else:
                    t_item: Dict[str, Any] = {"on": True, "brightness": max(1, min(100, v))}
                    if dev.supports_color:
                        t_item["hsv"] = (h, s)
                    targets[dev.id] = t_item

        transitions = {
            dev.id: self._resolve_transition(
                dev.transition, f"kasa:{dev.id}", group_tr_map, global_on_ms, global_off_ms
            )
            for dev in active_devs
        }
        self.kasa.submit_targets(targets, animated_ids=animated_ids, transitions=transitions)

    def _compute_extra_hue_idle_targets(
        self,
        hue_cfg: HueConfig,
        extra_channels: List[HueChannelConfig],
        t_sec: float,
        global_eff: EffectOverride,
        group_map: Dict[str, EffectOverride],
        global_brightness: int,
        raw_global_brightness: int,
        gamma: float,
    ) -> Tuple[Dict[int, Dict[str, Any]], set[int]]:
        """Compute native CLIP v2 targets for extra Hue lights outside the Entertainment Area."""
        if not extra_channels:
            return ({}, set())
        native_gb = raw_global_brightness
        static_lut = build_brightness_gamma_lut(native_gb, gamma)

        bulb_effs: List[EffectOverride] = [
            self._resolve_effect(ch.effect, f"hue:{ch.channel_id}", group_map, global_eff)
            for ch in extra_channels
        ]
        targets: Dict[int, Dict[str, Any]] = {}
        animated_items: List[Tuple[int, HueChannelConfig, EffectOverride]] = []

        for idx, (ch, eff) in enumerate(zip(extra_channels, bulb_effs)):
            is_on = bool(ch.power and ch.brightness > 0 and native_gb > 0 and eff.mode != "off")
            if (not is_on) or eff.mode in ("off", "solid", "warm_white_shimmer"):
                targets[ch.channel_id] = self._compute_hue_static_native_target(ch, eff, native_gb, static_lut)
            else:
                animated_items.append((idx, ch, eff))

        animated_ids: set[int] = set()
        if animated_items:
            n_anim = len(animated_items)
            anim_chs = [item[1] for item in animated_items]
            full_anim = [c.model_copy(update={"power": True, "brightness": 255}) for c in anim_chs]
            vctrl = ControllerConfig(
                id="hue-extra-virtual",
                name="Hue Extra",
                ip="127.0.0.1",
                fseq_start_channel=hue_cfg.fseq_start_channel + 100,
                strips=[StripConfig(pin=16, count=n_anim, strip_type="fw1906", color_order="RGB", start_channel=0)],
            )
            anim_lut = build_brightness_gamma_lut(global_brightness, gamma)
            rendered: Dict[int, List[Tuple[int, float, float, float, float, float]]] = {}
            unique_anim_effs = {id(item[2]): item[2] for item in animated_items}

            for eid, eff in unique_anim_effs.items():
                if eff.mode == "shimmer":
                    raw_f = self.rich_shimmer_effect.render_hue_channels(
                        full_anim,
                        hue_cfg.fseq_start_channel + 100,
                        t_sec,
                        eff.shimmer,
                        global_brightness=global_brightness,
                    )
                    rendered[eid] = [
                        (row[0], row[1] * (c.brightness / 255.0), row[2] * (c.brightness / 255.0),
                         row[3] * (c.brightness / 255.0), row[4] * (c.brightness / 255.0), row[5] * (c.brightness / 255.0))
                        for row, c in zip(raw_f, anim_chs)
                    ]
                    continue

                if eff.mode == "custom_effect":
                    rgb_m = self._render_custom_effect_rgb_samples(
                        eff, [f"hue:{c.channel_id}" for c in anim_chs], t_sec, fps=20
                    )
                    scale_g = global_brightness / 255.0
                    rendered[eid] = [
                        (
                            c.channel_id,
                            float(rgb_m[i, 0]) * scale_g * (c.brightness / 255.0),
                            float(rgb_m[i, 1]) * scale_g * (c.brightness / 255.0),
                            float(rgb_m[i, 2]) * scale_g * (c.brightness / 255.0),
                            0.0,
                            0.0,
                        )
                        for i, c in enumerate(anim_chs)
                    ]
                    continue

                if eff.mode == "fast_chase":
                    chase_fps = float(eff.test_fps if eff.test_fps >= 10 else self.config.warm_white.fps)
                    raw = render_fast_chase_controller(vctrl, t_sec, eff.test_speed, gamma, target_fps=chase_fps)
                elif eff.mode == "sync_strobe":
                    raw = render_sync_strobe_controller(vctrl, t_sec, eff.test_speed)
                elif eff.mode == "chase_strobe":
                    chase_fps = float(eff.test_fps if eff.test_fps >= 10 else self.config.warm_white.fps)
                    raw = render_chase_strobe_controller(vctrl, t_sec, eff.test_speed, gamma, target_fps=chase_fps)
                elif eff.mode == "rainbow":
                    raw = render_rainbow_controller(vctrl, t_sec)
                else:
                    raw = render_solid_controller(vctrl, eff.solid_color)

                scaled = raw.translate(anim_lut)
                rows: List[Tuple[int, float, float, float, float, float]] = []
                for a_idx, c in enumerate(anim_chs):
                    cb = c.brightness / 255.0
                    off = a_idx * 5
                    rows.append((
                        c.channel_id,
                        scaled[off] * cb,
                        scaled[off + 1] * cb,
                        scaled[off + 2] * cb,
                        scaled[off + 3] * cb,
                        scaled[off + 4] * cb,
                    ))
                rendered[eid] = rows

            for a_idx, (_, ch, eff) in enumerate(animated_items):
                animated_ids.add(ch.channel_id)
                table = rendered.get(id(eff))
                if table is None:
                    targets[ch.channel_id] = {"on": False}
                    continue
                _, r, g, b, ww, cw = table[a_idx]
                x, y, bri = rgbcct_to_hue_xy_bri(r, g, b, ww, cw)
                if bri <= 0.002:
                    targets[ch.channel_id] = {"on": False}
                else:
                    targets[ch.channel_id] = {
                        "on": True,
                        "brightness": max(1.0, min(100.0, bri * 100.0)),
                        "xy": (x, y),
                    }

        return (targets, animated_ids)

    def _submit_hue_idle_frame(
        self,
        hue_cfg: HueConfig,
        t_sec: float,
        target_us: int,
        global_eff: EffectOverride,
        group_map: Dict[str, EffectOverride],
        global_brightness: int,
        gamma: float,
        is_fading: bool = False,
        raw_global_brightness: Optional[int] = None,
        flush_immediate: bool = False,
        group_tr_map: Optional[Dict[str, Tuple[Optional[int], Optional[int]]]] = None,
        global_on_ms: int = 420,
        global_off_ms: int = 550,
        hue_on_lead_ms: int = 80,
    ) -> None:
        native_gb = raw_global_brightness if raw_global_brightness is not None else global_brightness

        # 1. Compute extra Hue light targets (outside Entertainment Area: ALWAYS native CLIP v2)
        extra_channels = hue_cfg.extra_channels()
        extra_targets: Optional[Dict[int, Dict[str, Any]]] = None
        extra_animated: set[int] = set()
        extra_transitions: Dict[int, Tuple[int, int]] = {}
        if extra_channels:
            extra_targets, extra_animated = self._compute_extra_hue_idle_targets(
                hue_cfg=hue_cfg,
                extra_channels=extra_channels,
                t_sec=t_sec,
                global_eff=global_eff,
                group_map=group_map,
                global_brightness=global_brightness,
                raw_global_brightness=native_gb,
                gamma=gamma,
            )
            for ch in extra_channels:
                extra_transitions[ch.channel_id] = self._resolve_transition(
                    ch.transition, f"hue:{ch.channel_id}", group_tr_map, global_on_ms, global_off_ms
                )

        # 2. Entertainment Area bulbs: native CLIP v2 during static idle, 50 Hz DTLS for effects
        channels = hue_cfg.entertainment_channels()
        n = len(channels)
        if n <= 0:
            if extra_targets is not None:
                self.hue.submit_extra_native(
                    extra_targets,
                    animated_channels=extra_animated,
                    transitions=extra_transitions,
                    turn_on_lead_ms=hue_on_lead_ms,
                )
            return

        now_mono = time.monotonic()
        hue_dt = (
            min(0.15, max(0.0, now_mono - self._last_hue_fade_mono))
            if self._last_hue_fade_mono > 0.0
            else 0.025
        )
        self._last_hue_fade_mono = now_mono

        # Resolve per-bulb effect & transition (individual override -> group override -> global)
        bulb_effs: List[EffectOverride] = [
            self._resolve_effect(ch.effect, f"hue:{ch.channel_id}", group_map, global_eff)
            for ch in channels
        ]
        ent_transitions: Dict[int, Tuple[int, int]] = {
            ch.channel_id: self._resolve_transition(
                ch.transition, f"hue:{ch.channel_id}", group_tr_map, global_on_ms, global_off_ms
            )
            for ch in channels
        }

        def _is_static_eff(eff: EffectOverride) -> bool:
            return eff.mode in ("off", "solid", "warm_white_shimmer")

        # Unified native CLIP v2 full-brightness mode whenever EVERY active Entertainment Hue bulb is static!
        # Submits Entertainment + Extra targets atomically so Bridge multicasts all bulbs in lockstep!
        if hue_cfg.native_static_idle and (not is_fading) and all(
            (not ch.power) or _is_static_eff(eff) for ch, eff in zip(channels, bulb_effs)
        ):
            lut = build_brightness_gamma_lut(native_gb, gamma)
            targets: Dict[int, Dict[str, Any]] = {}
            for ch, eff in zip(channels, bulb_effs):
                tid = f"hue:{ch.channel_id}"
                is_on = bool(ch.power and ch.brightness > 0 and native_gb > 0 and eff.mode != "off")
                self._fader.sync_power(f"pwr:{tid}", is_on)
                self._fader.sync_slider(f"bri:{tid}", float(ch.brightness))
                if eff.mode != "off":
                    self._last_active_eff[tid] = eff
                targets[ch.channel_id] = self._compute_hue_static_native_target(ch, eff, native_gb, lut)
            self.hue.submit_native_batch(
                ent_targets=targets,
                extra_targets=extra_targets,
                extra_animated=extra_animated if extra_targets is not None else None,
                ent_transitions=ent_transitions,
                extra_transitions=extra_transitions if extra_targets is not None else None,
                turn_on_lead_ms=hue_on_lead_ms,
            )
            return

        # Entertainment is entering/running DTLS -> hand extra lights to the independent extra worker
        if extra_targets is not None:
            self.hue.submit_extra_native(
                extra_targets,
                animated_channels=extra_animated,
                transitions=extra_transitions,
                turn_on_lead_ms=hue_on_lead_ms,
            )

        # Entertainment DTLS path: apply matching per-bulb incandescent On/Off & snappy slider envelopes!
        bulb_scales: List[float] = []
        render_effs: List[EffectOverride] = []
        unique_effs: Dict[int, EffectOverride] = {}
        for ch, eff in zip(channels, bulb_effs):
            tid = f"hue:{ch.channel_id}"
            is_on = bool(ch.power and eff.mode != "off")
            if eff.mode != "off":
                self._last_active_eff[tid] = eff
            on_ms, off_ms = ent_transitions[ch.channel_id]
            pwr_gain = self._fader.step_power(
                f"pwr:{tid}", is_on, hue_dt, on_sec=on_ms / 1000.0, off_sec=off_ms / 1000.0
            )
            smooth_bri = self._fader.step_slider(f"bri:{tid}", float(ch.brightness), hue_dt)
            scale_f = max(0.0, min(1.0, pwr_gain * (smooth_bri / 255.0)))
            bulb_scales.append(scale_f)
            r_eff = (
                self._last_active_eff[tid]
                if (eff.mode == "off" and scale_f > 0.001 and tid in self._last_active_eff)
                else eff
            )
            render_effs.append(r_eff)
            if scale_f > 0.001:
                unique_effs[id(r_eff)] = r_eff

        if not unique_effs:
            zeros = [(ch.channel_id, 0.0, 0.0, 0.0, 0.0, 0.0) for ch in channels]
            if flush_immediate:
                self.hue.flush_and_hold(zeros)
            else:
                self.hue.submit_frame(target_us, zeros)
            return

        full_channels = [ch.model_copy(update={"power": True, "brightness": 255}) for ch in channels]

        # Fast path: every active/fading bulb shares the same Shimmer effect -> pure 16-bit float output
        if len(unique_effs) == 1:
            sole_eff = next(iter(unique_effs.values()))
            if sole_eff.mode == "shimmer":
                raw_f = self.rich_shimmer_effect.render_hue_channels(
                    full_channels,
                    hue_cfg.fseq_start_channel,
                    t_sec,
                    sole_eff.shimmer,
                    global_brightness=global_brightness,
                )
                out_f = [
                    (row[0], row[1] * s, row[2] * s, row[3] * s, row[4] * s, row[5] * s)
                    for row, s in zip(raw_f, bulb_scales)
                ]
                if flush_immediate:
                    self.hue.flush_and_hold(out_f)
                else:
                    self.hue.submit_frame(target_us, out_f)
                return

        vctrl = ControllerConfig(
            id="hue-virtual",
            name="Hue",
            ip="127.0.0.1",
            fseq_start_channel=hue_cfg.fseq_start_channel,
            strips=[StripConfig(pin=16, count=n, strip_type="fw1906", color_order="RGB", start_channel=0)],
        )
        lut = build_brightness_gamma_lut(global_brightness, gamma)
        rendered_tables: Dict[int, List[Tuple[int, float, float, float, float, float]]] = {}

        for eid, eff in unique_effs.items():
            if eff.mode == "shimmer":
                raw_f = self.rich_shimmer_effect.render_hue_channels(
                    full_channels,
                    hue_cfg.fseq_start_channel,
                    t_sec,
                    eff.shimmer,
                    global_brightness=global_brightness,
                )
                rendered_tables[eid] = [
                    (row[0], row[1] * s, row[2] * s, row[3] * s, row[4] * s, row[5] * s)
                    for row, s in zip(raw_f, bulb_scales)
                ]
                continue

            if eff.mode == "custom_effect":
                rgb_m = self._render_custom_effect_rgb_samples(
                    eff, [f"hue:{ch.channel_id}" for ch in channels], t_sec, fps=50
                )
                scale_g = global_brightness / 255.0
                rendered_tables[eid] = [
                    (
                        ch.channel_id,
                        float(rgb_m[i, 0]) * scale_g * s,
                        float(rgb_m[i, 1]) * scale_g * s,
                        float(rgb_m[i, 2]) * scale_g * s,
                        0.0,
                        0.0,
                    )
                    for i, (ch, s) in enumerate(zip(channels, bulb_scales))
                ]
                continue

            if eff.mode == "warm_white_shimmer":
                raw = self.shimmer_effect.render_controller(vctrl, t_sec, eff.warm_white, gamma)
            elif eff.mode == "fast_chase":
                chase_fps = float(eff.test_fps if eff.test_fps >= 10 else self.config.warm_white.fps)
                raw = render_fast_chase_controller(
                    vctrl, t_sec, eff.test_speed, gamma, target_fps=chase_fps
                )
            elif eff.mode == "sync_strobe":
                raw = render_sync_strobe_controller(vctrl, t_sec, eff.test_speed)
            elif eff.mode == "chase_strobe":
                chase_fps = float(eff.test_fps if eff.test_fps >= 10 else self.config.warm_white.fps)
                raw = render_chase_strobe_controller(
                    vctrl, t_sec, eff.test_speed, gamma, target_fps=chase_fps
                )
            elif eff.mode == "solid":
                raw = render_solid_controller(vctrl, eff.solid_color)
            elif eff.mode == "rainbow":
                raw = render_rainbow_controller(vctrl, t_sec)
            else:
                raw = bytes(n * 5)

            scaled = raw.translate(lut)
            rows: List[Tuple[int, float, float, float, float, float]] = []
            for idx, ch in enumerate(channels):
                cb = bulb_scales[idx]
                if cb <= 0.001:
                    rows.append((ch.channel_id, 0.0, 0.0, 0.0, 0.0, 0.0))
                else:
                    off = idx * 5
                    rows.append((
                        ch.channel_id,
                        scaled[off] * cb,
                        scaled[off + 1] * cb,
                        scaled[off + 2] * cb,
                        scaled[off + 3] * cb,
                        scaled[off + 4] * cb,
                    ))
            rendered_tables[eid] = rows

        out: List[Tuple[int, float, float, float, float, float]] = []
        for idx, (ch, eff) in enumerate(zip(channels, render_effs)):
            if bulb_scales[idx] <= 0.001:
                out.append((ch.channel_id, 0.0, 0.0, 0.0, 0.0, 0.0))
            else:
                table = rendered_tables.get(id(eff))
                out.append(table[idx] if table is not None else (ch.channel_id, 0.0, 0.0, 0.0, 0.0, 0.0))
        if flush_immediate:
            self.hue.flush_and_hold(out)
        else:
            self.hue.submit_frame(target_us, out)

    def _submit_hue_fseq_frame(
        self,
        hue_cfg: HueConfig,
        raw_frame: bytes,
        target_us: int,
        global_brightness: int,
        gamma: float,
        flush_immediate: bool = False,
    ) -> None:
        # Strictly sequence Entertainment Area bulbs ONLY; extra Bridge lights are never sequenced.
        ent_channels = hue_cfg.entertainment_channels()
        if not ent_channels:
            return
        lut = build_brightness_gamma_lut(global_brightness, gamma)
        raw_len = len(raw_frame)
        fseq_bpp = hue_cfg.fseq_channels_per_bulb()
        auto_w = hue_cfg.fseq_mode == "rgb_auto_white"
        native_cct = hue_cfg.fseq_mode == "native"
        out: List[Tuple[int, int, int, int, int, int]] = []
        for idx, ch in enumerate(ent_channels):
            if not ch.power or ch.brightness <= 0:
                out.append((ch.channel_id, 0, 0, 0, 0, 0))
                continue
            start_1b = (
                ch.fseq_start_channel
                if ch.fseq_start_channel > 0
                else (hue_cfg.fseq_start_channel + idx * fseq_bpp)
            )
            off = max(0, start_1b - 1)
            if native_cct and off + 4 < raw_len:
                r  = (lut[raw_frame[off]]     * ch.brightness) // 255
                g  = (lut[raw_frame[off + 1]] * ch.brightness) // 255
                b  = (lut[raw_frame[off + 2]] * ch.brightness) // 255
                ww = (lut[raw_frame[off + 3]] * ch.brightness) // 255
                cw = (lut[raw_frame[off + 4]] * ch.brightness) // 255
                out.append((ch.channel_id, r, g, b, ww, cw))
            elif (not native_cct) and off + 2 < raw_len:
                r0 = raw_frame[off]
                g0 = raw_frame[off + 1]
                b0 = raw_frame[off + 2]
                if auto_w:
                    # Same white extraction interpolation as FW1906 RGBCCT strips
                    w0 = r0 if r0 < g0 else g0
                    if b0 < w0:
                        w0 = b0
                    r  = (lut[r0 - w0]          * ch.brightness) // 255
                    g  = (lut[g0 - w0]          * ch.brightness) // 255
                    b  = (lut[b0 - w0]          * ch.brightness) // 255
                    ww = (lut[w0]               * ch.brightness) // 255
                    cw = (lut[int(w0 * 0.65)]   * ch.brightness) // 255
                else:
                    r  = (lut[r0] * ch.brightness) // 255
                    g  = (lut[g0] * ch.brightness) // 255
                    b  = (lut[b0] * ch.brightness) // 255
                    ww = 0
                    cw = 0
                out.append((ch.channel_id, r, g, b, ww, cw))
            else:
                out.append((ch.channel_id, 0, 0, 0, 0, 0))
        if flush_immediate:
            self.hue.flush_and_hold(out)
        else:
            self.hue.submit_frame(target_us, out)

    _STRIP_LUT_CACHE: Dict[int, bytes] = {}

    @classmethod
    def _get_strip_bri_lut(cls, brightness: int) -> bytes:
        b = max(0, min(255, int(brightness)))
        lut = cls._STRIP_LUT_CACHE.get(b)
        if lut is None:
            lut = bytes((v * b) // 255 for v in range(256))
            cls._STRIP_LUT_CACHE[b] = lut
        return lut

    @classmethod
    def _apply_strip_postprocess(
        cls,
        ctrl: ControllerConfig,
        frame_data: bytes,
        scale_map: Optional[Dict[str, int]] = None,
    ) -> bytes:
        """Apply per-GPIO-output power/brightness, shared-GPIO reversal, and per-output
        logical strips (zones). When `scale_map` is provided, uses the smoothed incandescent
        fade scales (0..255) per strip/zone instead of raw binary power/brightness."""
        if not frame_data:
            return frame_data

        shared = ctrl.shared_pins()
        if scale_map is not None:
            needs_work = any(v < 255 for v in scale_map.values()) or any(
                s.enabled and s.count > 0 and (bool(s.zones) or (s.reversed and s.pin in shared))
                for s in ctrl.strips
            )
        else:
            needs_work = ctrl.brightness < 255 or any(
                s.enabled
                and s.count > 0
                and ((not s.power) or s.brightness < 255 or bool(s.zones) or (s.reversed and s.pin in shared))
                for s in ctrl.strips
            )
        if not needs_work:
            return frame_data

        out = bytearray(frame_data)
        total_len = len(out)
        cursor = 0

        for si, s in enumerate(ctrl.strips):
            if not s.enabled or s.count <= 0:
                continue
            bpp = s.ddp_channels_per_led()
            start = s.start_channel if s.start_channel >= 0 else cursor
            span = s.count * bpp
            end = min(start + span, total_len)

            if start < total_len:
                if scale_map is None and (not s.power or s.brightness <= 0 or ctrl.brightness <= 0):
                    out[start:end] = bytes(end - start)
                else:
                    # 1. Apply software reversal if multiple outputs share one GPIO pin
                    if s.reversed and s.pin in shared and end - start == span:
                        seg = out[start:end]
                        rev = bytearray(span)
                        for p in range(s.count):
                            src_o = (s.count - 1 - p) * bpp
                            dst_o = p * bpp
                            rev[dst_o : dst_o + bpp] = seg[src_o : src_o + bpp]
                        out[start:end] = rev

                    # 2. Apply logical strips (zones) on this GPIO output if any are defined
                    if s.zones:
                        masked = bytearray(end - start)  # Uncovered pixels stay strictly black (0)
                        for zi, zone in enumerate(s.zones):
                            if scale_map is not None:
                                z_scale = scale_map.get(f"zone:{ctrl.id}:{si}:{zi}", 0)
                            else:
                                z_scale = zone.brightness if zone.power else 0
                            if z_scale <= 0:
                                continue
                            z_start = max(0, min(s.count, zone.start_led))
                            z_stop = max(z_start, min(s.count, zone.stop_led))
                            if z_stop <= z_start:
                                continue
                            z_lut = cls._get_strip_bri_lut(z_scale) if z_scale < 255 else None
                            z_len = z_stop - z_start
                            for k in range(z_len):
                                dst_px = z_start + k
                                src_px = (z_stop - 1 - k) if zone.reversed else dst_px
                                src_off = start + src_px * bpp
                                dst_off = dst_px * bpp
                                if src_off + bpp > end or dst_off + bpp > len(masked):
                                    continue
                                for ch in range(bpp):
                                    val = out[src_off + ch]
                                    if z_lut is not None:
                                        val = z_lut[val]
                                    if val > masked[dst_off + ch]:
                                        masked[dst_off + ch] = val
                        out[start:end] = masked
                        if scale_map is None:
                            eff_bri = (s.brightness * ctrl.brightness) // 255
                            if eff_bri < 255:
                                lut = cls._get_strip_bri_lut(eff_bri)
                                out[start:end] = bytes(out[start:end]).translate(lut)
                    else:
                        # 3. Apply output-level and node-level brightness / incandescent fade scaling
                        if scale_map is not None:
                            eff_bri = scale_map.get(f"strip:{ctrl.id}:{si}", 0)
                        else:
                            eff_bri = (s.brightness * ctrl.brightness) // 255
                        if eff_bri <= 0:
                            out[start:end] = bytes(end - start)
                        elif eff_bri < 255:
                            lut = cls._get_strip_bri_lut(eff_bri)
                            out[start:end] = bytes(out[start:end]).translate(lut)

            cursor = start + span

        return bytes(out)

    @staticmethod
    def _extract_controller_fseq_frame(ctrl: ControllerConfig, raw_frame: bytes) -> bytes:
        """Map xLights .fseq channels into this TetraNode's DDP buffer.

        Fast-paths direct byte slicing when all strips are 3-ch or native mode,
        and converts 3-ch xLights RGB into 4-ch RGBW or 5-ch RGBCCT (FW1906/WS2805)
        with optional accurate white extraction when configured.
        """
        total_ddp = ctrl.total_channels()
        if total_ddp <= 0:
            return b""

        ch_start = max(0, ctrl.fseq_start_channel - 1)
        needs_convert = any(
            s.enabled and s.count > 0 and s.ddp_channels_per_led() > 3 and s.fseq_mode != "native"
            for s in ctrl.strips
        )
        if not needs_convert:
            chunk = raw_frame[ch_start : ch_start + total_ddp]
            if len(chunk) < total_ddp:
                chunk = chunk + bytes(total_ddp - len(chunk))
            return chunk

        out = bytearray(total_ddp)
        src_cursor = ch_start
        dst_cursor = 0
        raw_len = len(raw_frame)

        for s in ctrl.strips:
            if not s.enabled or s.count <= 0:
                continue
            ddp_bpp = s.ddp_channels_per_led()
            fseq_bpp = s.fseq_channels_per_led()
            dst_base = s.start_channel if s.start_channel >= 0 else dst_cursor

            if ddp_bpp == fseq_bpp:
                span = s.count * ddp_bpp
                chunk = raw_frame[src_cursor : src_cursor + span]
                out[dst_base : dst_base + len(chunk)] = chunk
            else:
                # 3-ch xLights RGB -> 4-ch RGBW or 5-ch RGBCCT (FW1906 / WS2805)
                auto_w = s.fseq_mode == "rgb_auto_white"
                for p in range(s.count):
                    so = src_cursor + p * 3
                    do = dst_base + p * ddp_bpp
                    if so + 2 >= raw_len or do + ddp_bpp > total_ddp:
                        break
                    r = raw_frame[so]
                    g = raw_frame[so + 1]
                    b = raw_frame[so + 2]
                    if auto_w:
                        w = r if r < g else g
                        if b < w:
                            w = b
                        out[do]     = r - w
                        out[do + 1] = g - w
                        out[do + 2] = b - w
                        out[do + 3] = w
                        if ddp_bpp >= 5:
                            out[do + 4] = int(w * 0.65)
                    else:
                        out[do]     = r
                        out[do + 1] = g
                        out[do + 2] = b

            src_cursor += s.count * fseq_bpp
            dst_cursor = dst_base + s.count * ddp_bpp

        return bytes(out)
