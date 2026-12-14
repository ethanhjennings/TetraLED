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
import os
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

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
from .media_player import MpvMediaPlayer, detect_media_type
from .models import AppConfig, ControllerConfig, HueConfig, ShowItem, StripConfig
from .time_sync import TimeSyncServer, master_clock_ms, master_clock_us

logger = logging.getLogger(__name__)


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
        self.config: AppConfig = self._load_config()

        self.time_sync = TimeSyncServer()
        self.streamer = DdpStreamer()
        self._tx_lock = threading.Lock()
        self.shimmer_effect = WarmWhiteShimmerEffect()
        self.rich_shimmer_effect = ShimmerEffect()
        self.media = MpvMediaPlayer(
            video_output=self.config.hdmi_video_output,
            black_screen=self.config.hdmi_black_screen,
            audio_delay_ms=self.config.media_audio_delay_ms,
        )
        self.hue = HueEntertainmentStreamer(get_hue_config=self.get_hue_config_snapshot)
        self.ddp_bridge = DdpBridgeReceiver(
            on_frame=self._on_bridge_frame,
            idle_timeout_sec=float(self.config.bridge_idle_timeout_sec),
        )
        self.controllers = ControllerManager(
            get_controllers=self.get_controllers_snapshot,
            on_discovered=self.upsert_controller,
            epoch_id=self.time_sync.epoch_id,
            http_port=http_port,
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
        self._idle_last_hue_us: int = 0
        self._idle_shimmer_frame: int = 0
        self._was_bridge_active: bool = False
        self._idle_fade_start_mono: float = 0.0

        # Live strip/zone visual preview overrides (keyed by controller_id)
        self._preview_lock = threading.Lock()
        self._preview_overrides: Dict[str, Dict[str, Any]] = {}

        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    def start(self) -> None:
        self.time_sync.start()
        self.controllers.start()
        self.hue.start()
        self.ddp_bridge.start()
        self.media.start()
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run_loop, name="ShowEngine", daemon=True
        )
        self._thread.start()
        logger.info("ShowEngine started (idle_mode=%s)", self.config.idle_mode)

    def stop(self) -> None:
        self._stop.set()
        self.media.shutdown()
        self.ddp_bridge.stop()
        if self._thread:
            self._thread.join(timeout=3.0)
            self._thread = None
        self.hue.stop()
        self.controllers.stop()
        self.time_sync.stop()
        self.streamer.close()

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
                    if cand == bak_path:
                        logger.warning(
                            "Primary %s was unreadable after power loss; restored from %s",
                            self.config_path,
                            bak_path,
                        )
                        self._save_config_obj(cfg)
                    return cfg
                except Exception as exc:
                    logger.warning("Failed to load %s (%s)", cand, exc)
        logger.warning("No valid settings file found; initializing defaults")
        cfg = AppConfig()
        self._save_config_obj(cfg)
        return cfg

    def _save_config_obj(self, cfg: AppConfig) -> None:
        payload = cfg.model_dump_json(indent=2)
        tmp = self.config_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.config_path)
        # Keep a fsynced backup copy so a mid-write power cut can never wipe saved light states
        bak_tmp = self.config_path + ".bak.tmp"
        try:
            with open(bak_tmp, "w", encoding="utf-8") as bf:
                bf.write(payload)
                bf.flush()
                os.fsync(bf.fileno())
            os.replace(bak_tmp, self.config_path + ".bak")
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
            merged = self.config.hue.model_dump()
            for k, v in updates.items():
                if k in merged and v is not None:
                    merged[k] = v
            self.config.hue = HueConfig(**merged)
            self._save_config_obj(self.config)
            saved = self.config.hue.model_copy(deep=True)
        self.hue.notify_config_changed()
        return saved

    def update_hue_channel(
        self,
        channel_id: int,
        power: Optional[bool] = None,
        brightness: Optional[int] = None,
        name: Optional[str] = None,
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
            self._save_config_obj(self.config)
            return self.config.hue.model_copy(deep=True)

    def update_settings(self, updates: dict) -> AppConfig:
        with self._cfg_lock:
            merged = self.config.model_dump()
            for key, val in updates.items():
                if key in merged and key not in ("controllers", "shows"):
                    if key in ("warm_white", "shimmer") and isinstance(val, dict):
                        merged[key].update(val)
                    else:
                        merged[key] = val
            self.config = AppConfig(**merged)
            self.media.video_output = self.config.hdmi_video_output
            self.media.set_black_screen(self.config.hdmi_black_screen)
            self.media.set_volume(self.config.volume)
            self.media.set_audio_delay_ms(self.config.media_audio_delay_ms)
            self.ddp_bridge.idle_timeout_sec = float(self.config.bridge_idle_timeout_sec)
            if "idle_mode" in updates:
                self.ddp_bridge.clear_active()
                self._was_bridge_active = False
                self._idle_fade_start_mono = 0.0
            self._save_config_obj(self.config)
            return self.config.model_copy(deep=True)

    def upsert_controller(self, ctrl: ControllerConfig) -> ControllerConfig:
        send_off = False
        with self._cfg_lock:
            found = False
            for idx, existing in enumerate(self.config.controllers):
                if existing.id == ctrl.id:
                    if existing.enabled and not ctrl.enabled:
                        send_off = True
                    self.config.controllers[idx] = ctrl
                    found = True
                    break
            if not found:
                self.config.controllers.append(ctrl)
                if not ctrl.enabled:
                    send_off = True
            self._save_config_obj(self.config)
            saved = ctrl.model_copy(deep=True)
        if send_off:
            self.blackout_controller(saved)
        return saved

    def set_controller_enabled(self, controller_id: str, enabled: bool) -> ControllerConfig:
        with self._cfg_lock:
            target = next((c for c in self.config.controllers if c.id == controller_id), None)
            if target is None:
                raise KeyError(f"Controller '{controller_id}' not found")
            target.enabled = bool(enabled)
            self._save_config_obj(self.config)
            saved = target.model_copy(deep=True)
        if not saved.enabled:
            self.blackout_controller(saved)
        return saved

    def set_controller_brightness(self, controller_id: str, brightness: int) -> ControllerConfig:
        with self._cfg_lock:
            target = next((c for c in self.config.controllers if c.id == controller_id), None)
            if target is None:
                raise KeyError(f"Controller '{controller_id}' not found")
            target.brightness = max(0, min(255, int(brightness)))
            self._save_config_obj(self.config)
            return target.model_copy(deep=True)

    def update_zone_state(
        self,
        controller_id: str,
        strip_index: int,
        zone_index: int,
        power: Optional[bool] = None,
        brightness: Optional[int] = None,
        name: Optional[str] = None,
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
            self._save_config_obj(self.config)
            return target.model_copy(deep=True)

    def update_strip_state(
        self,
        controller_id: str,
        strip_index: int,
        power: Optional[bool] = None,
        brightness: Optional[int] = None,
        name: Optional[str] = None,
    ) -> ControllerConfig:
        with self._cfg_lock:
            target = next((c for c in self.config.controllers if c.id == controller_id), None)
            if target is None:
                raise KeyError(f"Controller '{controller_id}' not found")
            if strip_index < 0 or strip_index >= len(target.strips):
                raise IndexError(f"Strip index {strip_index} out of range")
            strip = target.strips[strip_index]
            if power is not None:
                strip.power = bool(power)
            if brightness is not None:
                strip.brightness = max(0, min(255, int(brightness)))
            if name is not None:
                strip.name = str(name).strip()
            self._save_config_obj(self.config)
            return target.model_copy(deep=True)

    def blackout_controller(self, ctrl: ControllerConfig) -> None:
        """Immediately send blackout frames to one TetraNode so its LEDs turn off cleanly."""
        ch_len = ctrl.total_channels()
        if not ctrl.ip or ch_len <= 0:
            return
        zeros = bytes(ch_len)
        lookahead_ms = self.get_config().lookahead_ms
        # Send two blackout frames (at lookahead + slightly after) so queued frames are cleanly followed by OFF
        base_ms = (master_clock_us() // 1000) + lookahead_ms
        self.streamer.send_controller_frame(ctrl.ip, zeros, target_ms=base_ms + 25, brightness=255, gamma=1.0)
        self.streamer.send_controller_frame(ctrl.ip, zeros, target_ms=base_ms + 75, brightness=255, gamma=1.0)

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
        if self.get_hue_config_snapshot().enabled:
            self.hue.prepare_entertainment()
        return target

    def stop_show(self) -> None:
        with self._state_lock:
            self._mode = "idle"
            self._active_show = None
            self._paused = False
            self._show_pos_sec = 0.0
            self._show_duration_sec = 0.0
            self._media_synced = False
            self._command_seq += 1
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
        if cfg.idle_mode == "shimmer":
            idle_eff_fps = float(max(140, cfg.warm_white.fps))
        else:
            idle_eff_fps = float(cfg.warm_white.fps)
        eff_fps = (
            fps
            if mode == "show"
            else (bridge_st["rx_fps"] if eff_mode == "bridge" else idle_eff_fps)
        )

        return {
            "mode": eff_mode,
            "idle_mode": cfg.idle_mode,
            "active_show": active,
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

            if mode == "show" and show is not None:
                self._run_show_session(show, cmd_seq)
            else:
                self._run_idle_step()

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
            controllers = [c for c in all_controllers if c.enabled]
            idle_mode = cfg.idle_mode
            shimmer_cfg = cfg.shimmer
            if idle_mode == "shimmer":
                fps = max(140, min(200, cfg.warm_white.fps))
            else:
                fps = max(10, min(200, cfg.warm_white.fps))
            lookahead_ms = cfg.lookahead_ms
            test_speed = cfg.test_speed
            global_brightness = cfg.global_brightness
            gamma = cfg.gamma
            warm_white = cfg.warm_white
            solid_color = cfg.solid_color

        # Smooth 2-second fade-in when idle resumes after xLights Bridge hold or show end
        if self._idle_fade_start_mono > 0.0:
            elapsed = time.monotonic() - self._idle_fade_start_mono
            if elapsed < 2.0:
                global_brightness = int(round(global_brightness * max(0.0, elapsed / 2.0)))
            else:
                self._idle_fade_start_mono = 0.0

        frame_period_us = 1_000_000 // fps
        lookahead_us = lookahead_ms * 1000
        now_us = master_clock_us()

        # Maintain an exact fixed-cadence target timestamp grid (zero drift/jitter)
        if (
            self._idle_next_target_us == 0
            or self._idle_last_fps != fps
            or abs((self._idle_next_target_us - now_us) - lookahead_us) > 80_000
        ):
            self._idle_next_target_us = now_us + lookahead_us
            self._idle_last_fps = fps

        target_us = self._idle_next_target_us
        self._idle_next_target_us += frame_period_us

        target_ms = (target_us // 1000) & 0xFFFFFFFF
        t_sec = target_us / 1_000_000.0

        # Separate previewed controllers (rendered with bright boundary markers, even if node is off)
        preview_frames: List[Tuple[ControllerConfig, bytes]] = []
        normal_controllers: List[ControllerConfig] = []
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
            elif ctrl.enabled:
                normal_controllers.append(ctrl)

        if normal_controllers:
            frames: List[Tuple[ControllerConfig, bytes]] = []
            if idle_mode == "warm_white_shimmer":
                for ctrl in normal_controllers:
                    frames.append(
                        (ctrl, self.shimmer_effect.render_controller(ctrl, t_sec, warm_white, gamma))
                    )
            elif idle_mode == "shimmer":
                self._idle_shimmer_frame = (self._idle_shimmer_frame + 1) & 0xFFFF
                f_idx = self._idle_shimmer_frame
                for ctrl in normal_controllers:
                    frames.append(
                        (
                            ctrl,
                            self.rich_shimmer_effect.render_controller(
                                ctrl,
                                t_sec,
                                shimmer_cfg,
                                gamma=1.0,
                                brightness=global_brightness,
                                frame_idx=f_idx,
                            ),
                        )
                    )
            elif idle_mode == "fast_chase":
                for ctrl in normal_controllers:
                    frames.append((ctrl, render_fast_chase_controller(ctrl, t_sec, test_speed, gamma)))
            elif idle_mode == "sync_strobe":
                for ctrl in normal_controllers:
                    frames.append((ctrl, render_sync_strobe_controller(ctrl, t_sec, test_speed)))
            elif idle_mode == "chase_strobe":
                for ctrl in normal_controllers:
                    frames.append((ctrl, render_chase_strobe_controller(ctrl, t_sec, test_speed, gamma)))
            elif idle_mode == "solid":
                for ctrl in normal_controllers:
                    frames.append((ctrl, render_solid_controller(ctrl, solid_color)))
            elif idle_mode == "rainbow":
                for ctrl in normal_controllers:
                    frames.append((ctrl, render_rainbow_controller(ctrl, t_sec)))
            elif idle_mode == "off":
                for ctrl in normal_controllers:
                    frames.append((ctrl, bytes(ctrl.total_channels())))

            if frames:
                frames = [
                    (ctrl, self._apply_strip_postprocess(ctrl, data))
                    for ctrl, data in frames
                ]
                with self._tx_lock:
                    self.streamer.send_paced_frames(
                        frames,
                        target_ms=target_ms,
                        brightness=255 if idle_mode == "shimmer" else global_brightness,
                        gamma=1.0 if idle_mode == "shimmer" else gamma,
                        pace_window_sec=(frame_period_us / 1_000_000.0) * 0.45,
                    )

        if preview_frames:
            with self._tx_lock:
                self.streamer.send_paced_frames(
                    preview_frames,
                    target_ms=target_ms,
                    brightness=max(200, global_brightness),
                    gamma=1.0,
                    pace_window_sec=0.002,
                )

        # Stream synchronized Hue Entertainment frame (or native CLIP v2 static idle) if enabled
        with self._cfg_lock:
            hue_cfg = self.config.hue
        if hue_cfg.enabled and hue_cfg.channels:
            self._submit_hue_idle_frame(
                hue_cfg=hue_cfg,
                idle_mode=idle_mode,
                t_sec=t_sec,
                target_us=target_us,
                warm_white=warm_white,
                shimmer_cfg=shimmer_cfg,
                test_speed=test_speed,
                solid_color=solid_color,
                global_brightness=global_brightness,
                gamma=gamma,
                is_fading=(self._idle_fade_start_mono > 0.0),
            )

        # Sleep precisely until the next fixed-grid send time (sub-ms accuracy at up to 200 Hz)
        next_send_us = self._idle_next_target_us - lookahead_us
        wait_us = next_send_us - master_clock_us()
        if wait_us > 1500:
            self._stop.wait(timeout=(wait_us - 1000) / 1_000_000.0)
        while not self._stop.is_set() and master_clock_us() < next_send_us:
            time.sleep(0.0001)

    def _run_show_session(self, show: ShowItem, start_cmd_seq: int) -> None:
        fseq_path = os.path.join(self.fseq_dir, show.fseq_file)
        logger.info("Starting show '%s' (%s)", show.name, show.fseq_file)
        if self.get_hue_config_snapshot().enabled:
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
                    controllers = [c for c in cfg.controllers if c.enabled and c.ip]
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

                ctrl_frames: List[Tuple[ControllerConfig, bytes]] = []
                for ctrl in controllers:
                    mapped = self._extract_controller_fseq_frame(ctrl, raw_frame)
                    if mapped:
                        ctrl_frames.append((ctrl, self._apply_strip_postprocess(ctrl, mapped)))

                with self._tx_lock:
                    self.streamer.send_paced_frames(
                        ctrl_frames,
                        target_ms=frame_target_ms,
                        brightness=global_brightness,
                        gamma=gamma,
                        pace_window_sec=step_sec * 0.45,
                    )
                if hue_cfg.enabled and hue_cfg.channels:
                    self._submit_hue_fseq_frame(
                        hue_cfg=hue_cfg,
                        raw_frame=raw_frame,
                        target_us=frame_target_pi_us,
                        global_brightness=global_brightness,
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

    def _on_bridge_frame(self, raw_frame: bytes, _source_ip: str) -> None:
        """Forward a live xLights DDP frame to all ESP32 TetraNodes and Philips Hue bulbs."""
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

        # Keep live preview snappy (~80-100ms) while still leaving enough headroom
        # for synchronized ESP32 jitter buffering + Hue pre-fire sync lead!
        if hue_cfg.enabled and hue_cfg.channels:
            self.hue.prepare_entertainment()
        hue_lead = hue_cfg.latency_offset_ms if (hue_cfg.enabled and hue_cfg.channels) else 0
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

        if hue_cfg.enabled and hue_cfg.channels:
            self._submit_hue_fseq_frame(
                hue_cfg=hue_cfg,
                raw_frame=raw_frame,
                target_us=target_us,
                global_brightness=global_brightness,
                gamma=gamma,
            )

    def _submit_hue_idle_frame(
        self,
        hue_cfg: HueConfig,
        idle_mode: str,
        t_sec: float,
        target_us: int,
        warm_white,
        shimmer_cfg,
        test_speed: float,
        solid_color: List[int],
        global_brightness: int,
        gamma: float,
        is_fading: bool = False,
    ) -> None:
        # Native CLIP v2 full-brightness mode during steady static idle
        is_static_idle = (not is_fading) and (
            idle_mode in ("off", "solid")
            or (idle_mode == "warm_white_shimmer" and warm_white.shimmer_amount <= 0.001)
        )
        if hue_cfg.native_static_idle and is_static_idle:
            targets: Dict[int, Dict[str, Any]] = {}
            if idle_mode == "off" or global_brightness <= 0:
                for ch in hue_cfg.channels:
                    targets[ch.channel_id] = {"on": False}
            elif idle_mode == "warm_white_shimmer":
                mirek = warmth_to_mirek(warm_white.warmth)
                base_bri = (warm_white.brightness / 255.0) * (global_brightness / 255.0)
                for ch in hue_cfg.channels:
                    eff = base_bri * (ch.brightness / 255.0)
                    if not ch.power or eff <= 0.002:
                        targets[ch.channel_id] = {"on": False}
                    else:
                        targets[ch.channel_id] = {
                            "on": True,
                            "brightness": max(1.0, min(100.0, eff * 100.0)),
                            "mirek": mirek,
                        }
            else:  # idle_mode == "solid"
                lut = build_brightness_gamma_lut(global_brightness, gamma)
                r0 = max(0, min(255, solid_color[0] if len(solid_color) > 0 else 255))
                g0 = max(0, min(255, solid_color[1] if len(solid_color) > 1 else 190))
                b0 = max(0, min(255, solid_color[2] if len(solid_color) > 2 else 100))
                x, y, bri = rgbcct_to_hue_xy_bri(lut[r0], lut[g0], lut[b0], 0.0, 0.0)
                pure_white = (r0 == g0 == b0 and r0 > 0)
                for ch in hue_cfg.channels:
                    eff = bri * (ch.brightness / 255.0)
                    if not ch.power or eff <= 0.002:
                        targets[ch.channel_id] = {"on": False}
                    elif pure_white:
                        targets[ch.channel_id] = {
                            "on": True,
                            "brightness": max(1.0, min(100.0, eff * 100.0)),
                            "mirek": 153,
                        }
                    else:
                        targets[ch.channel_id] = {
                            "on": True,
                            "brightness": max(1.0, min(100.0, eff * 100.0)),
                            "xy": (x, y),
                        }
            self.hue.submit_native_idle(targets)
            return

        if idle_mode == "shimmer":
            # Full floating-point RGBCCT -> 16-bit Hue CIE xy + Brightness (zero 8-bit stepping!)
            out = self.rich_shimmer_effect.render_hue_channels(
                hue_cfg.channels,
                hue_cfg.fseq_start_channel,
                t_sec,
                shimmer_cfg,
                global_brightness=global_brightness,
            )
            self.hue.submit_frame(target_us, out)
            return

        n = len(hue_cfg.channels)
        # Render Hue bulbs as a virtual 5-channel FW1906 RGBCCT strip so Warm White,
        # Solid, and Chase effects use the exact same WW/CW interpolation as FW1906 strips!
        vctrl = ControllerConfig(
            id="hue-virtual",
            name="Hue",
            ip="127.0.0.1",
            fseq_start_channel=hue_cfg.fseq_start_channel,
            strips=[StripConfig(pin=16, count=n, strip_type="fw1906", color_order="RGB", start_channel=0)],
        )
        if idle_mode == "warm_white_shimmer":
            raw = self.shimmer_effect.render_controller(vctrl, t_sec, warm_white, gamma)
        elif idle_mode == "shimmer":
            raw = self.rich_shimmer_effect.render_controller(vctrl, t_sec, shimmer_cfg, gamma)
        elif idle_mode == "fast_chase":
            raw = render_fast_chase_controller(vctrl, t_sec, test_speed, gamma)
        elif idle_mode == "sync_strobe":
            raw = render_sync_strobe_controller(vctrl, t_sec, test_speed)
        elif idle_mode == "chase_strobe":
            raw = render_chase_strobe_controller(vctrl, t_sec, test_speed, gamma)
        elif idle_mode == "solid":
            raw = render_solid_controller(vctrl, solid_color)
        elif idle_mode == "rainbow":
            raw = render_rainbow_controller(vctrl, t_sec)
        else:
            raw = bytes(n * 5)

        lut = build_brightness_gamma_lut(global_brightness, gamma)
        scaled = raw.translate(lut)
        out: List[Tuple[int, int, int, int, int, int]] = []
        for idx, ch in enumerate(hue_cfg.channels):
            if not ch.power or ch.brightness <= 0:
                out.append((ch.channel_id, 0, 0, 0, 0, 0))
            else:
                off = idx * 5
                r  = (scaled[off]     * ch.brightness) // 255
                g  = (scaled[off + 1] * ch.brightness) // 255
                b  = (scaled[off + 2] * ch.brightness) // 255
                ww = (scaled[off + 3] * ch.brightness) // 255
                cw = (scaled[off + 4] * ch.brightness) // 255
                out.append((ch.channel_id, r, g, b, ww, cw))
        self.hue.submit_frame(target_us, out)

    def _submit_hue_fseq_frame(
        self,
        hue_cfg: HueConfig,
        raw_frame: bytes,
        target_us: int,
        global_brightness: int,
        gamma: float,
    ) -> None:
        lut = build_brightness_gamma_lut(global_brightness, gamma)
        raw_len = len(raw_frame)
        fseq_bpp = hue_cfg.fseq_channels_per_bulb()
        auto_w = hue_cfg.fseq_mode == "rgb_auto_white"
        native_cct = hue_cfg.fseq_mode == "native"
        out: List[Tuple[int, int, int, int, int, int]] = []
        for idx, ch in enumerate(hue_cfg.channels):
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
    def _apply_strip_postprocess(cls, ctrl: ControllerConfig, frame_data: bytes) -> bytes:
        """Apply per-GPIO-output power/brightness, shared-GPIO reversal, and per-output
        logical strips (zones). When a GPIO output defines zones, any pixels on that
        output not covered by an active zone stay strictly black."""
        if not frame_data:
            return frame_data

        shared = ctrl.shared_pins()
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

        for s in ctrl.strips:
            if not s.enabled or s.count <= 0:
                continue
            bpp = s.ddp_channels_per_led()
            start = s.start_channel if s.start_channel >= 0 else cursor
            span = s.count * bpp
            end = min(start + span, total_len)

            if start < total_len:
                if not s.power or s.brightness <= 0 or ctrl.brightness <= 0:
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
                        for zone in s.zones:
                            if not zone.power or zone.brightness <= 0:
                                continue
                            z_start = max(0, min(s.count, zone.start_led))
                            z_stop = max(z_start, min(s.count, zone.stop_led))
                            if z_stop <= z_start:
                                continue
                            z_lut = cls._get_strip_bri_lut(zone.brightness) if zone.brightness < 255 else None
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

                    # 3. Apply output-level and node-level brightness scaling
                    eff_bri = (s.brightness * ctrl.brightness) // 255
                    if eff_bri < 255:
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
