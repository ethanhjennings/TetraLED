"""FSEQ show playback session, DDP bridge forwarding, and direct frame output."""

from __future__ import annotations

import gc
import logging
import os
import time
from typing import TYPE_CHECKING, List, Optional, Tuple

from ..fseq import FseqReader
from ..media_player import detect_media_type
from ..models import ControllerConfig, ShowItem
from ..time_sync import master_clock_us
from .channel_mapper import apply_strip_postprocess, extract_controller_fseq_frame
from .playback_clock import ShowPlaybackClock

if TYPE_CHECKING:
    from .core import ShowEngine

logger = logging.getLogger(__name__)


class ShowPlayerMixin:
    """Mixin for `ShowEngine` driving synced `.fseq` shows and live xLights DDP Bridge."""

    def start_show(self: ShowEngine, show_id: str, loop: bool = False) -> ShowItem:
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
        for plugin in self.plugins.show_plugins:
            plugin.prepare_show()
        return target

    def stop_show(self: ShowEngine) -> None:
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

    def set_paused(self: ShowEngine, paused: bool) -> None:
        with self._state_lock:
            if self._mode != "show":
                return
            self._paused = paused
        self.media.pause(paused)

    def seek_show(self: ShowEngine, seconds: float) -> None:
        with self._state_lock:
            if self._mode != "show":
                return
            self._pending_seek = max(0.0, float(seconds))
        self.media.seek(seconds)

    def _run_show_session(self: ShowEngine, show: ShowItem, start_cmd_seq: int) -> None:
        fseq_path = os.path.join(self.fseq_dir, show.fseq_file)
        logger.info("Starting show '%s' (%s)", show.name, show.fseq_file)
        for plugin in self.plugins.show_plugins:
            plugin.prepare_show()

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

        # Defer media launch by `init_lookahead_us` so frames 0..N prefill ESP32 jitter buffers
        # BEFORE t=0 and frame 0 latches in lockstep with media t=0.000s (zero skipped intro frames!).
        media_path: Optional[str] = None
        media_is_video = False
        if show.media_file:
            media_path = os.path.join(self.media_dir, show.media_file)
            media_is_video = (show.media_type == "video") or (
                show.media_type == "none" and detect_media_type(show.media_file) == "video"
            )
        media_active = False
        media_launched = False

        # Disable cyclic GC during active playback to eliminate pause spikes
        gc.collect()
        gc_was_enabled = gc.isenabled()
        gc.disable()

        try:
            with self._cfg_lock:
                init_global_av_ms = self.config.av_offset_ms
                init_lookahead_req = self.config.lookahead_ms
                init_ctrls = [c for c in self.config.controllers if c.enabled and c.ip]
            with self._state_lock:
                init_show_av_ms = (
                    self._active_show.av_offset_ms
                    if self._active_show is not None
                    else show.av_offset_ms
                )

            telem_map = getattr(self.controllers, "_telemetry", None) or {}
            init_safe_la_ms = self.scheduler.compute_show_lookahead_ms(
                init_ctrls,
                fps=reader.header.fps,
                requested_lookahead_ms=init_lookahead_req,
                telemetry_map=telem_map,
            )
            clock = ShowPlaybackClock(
                step_time_ms=step_ms,
                frame_count=frame_count,
                duration_sec=duration_sec,
                t0_us=master_clock_us(),
                init_lookahead_us=init_safe_la_ms * 1000,
                init_total_av_offset_us=(init_global_av_ms + init_show_av_ms) * 1000,
            )
            last_media_poll = 0.0

            def _launch_media_if_needed(
                vol: int,
                audio_delay_ms: int,
                start_seek_sec: Optional[float] = None,
                start_paused: bool = False,
            ) -> None:
                nonlocal media_active, media_launched, last_media_poll
                if not media_path or media_launched:
                    return
                media_launched = True
                media_active = self.media.play(
                    media_path,
                    is_video=media_is_video,
                    volume=vol,
                    audio_delay_ms=audio_delay_ms,
                )
                if media_active:
                    if start_seek_sec is not None and start_seek_sec > 0.05:
                        self.media.seek(start_seek_sec)
                    if start_paused:
                        self.media.pause(True)
                    last_media_poll = time.monotonic()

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

                # Lightweight reference snapshot under lock (avoids deep-copying AppConfig at 100+ Hz)
                with self._cfg_lock:
                    cfg = self.config
                    controllers = [c for c in cfg.controllers if c.ip]
                    global_brightness = cfg.global_brightness
                    gamma = cfg.gamma
                    req_lookahead_ms = cfg.lookahead_ms
                    global_av_offset_ms = cfg.av_offset_ms
                    media_audio_delay_ms = cfg.media_audio_delay_ms
                    volume = cfg.volume

                enabled_ctrls = [c for c in controllers if c.enabled]
                telem_map = getattr(self.controllers, "_telemetry", None) or {}
                lookahead_ms = self.scheduler.compute_show_lookahead_ms(
                    enabled_ctrls,
                    fps=reader.header.fps,
                    requested_lookahead_ms=req_lookahead_ms,
                    telemetry_map=telem_map,
                )
                total_av_offset_us = (global_av_offset_ms + active_show_av_ms) * 1000
                lookahead_us = lookahead_ms * 1000

                # Apply live global or per-show A/V offset slider adjustments immediately
                clock.apply_av_offset(total_av_offset_us)

                # Process manual seek BEFORE the pause branch so seeking while paused is NEVER discarded!
                if pending_seek is not None:
                    seek_sec, seek_idx = clock.apply_seek(
                        pending_seek, now_us=now_us, total_av_offset_us=total_av_offset_us, paused=paused
                    )
                    last_media_poll = time.monotonic()
                    with self._state_lock:
                        self._show_pos_sec = seek_sec
                    if media_path and not media_launched:
                        _launch_media_if_needed(
                            volume, media_audio_delay_ms, start_seek_sec=seek_sec, start_paused=paused
                        )
                    if paused:
                        try:
                            preview_raw = reader.read_frame(seek_idx)
                            self._send_fseq_frame(preview_raw, now_us, immediate=True, flush_hue=True)
                        except Exception:
                            pass

                # Handle pause cleanly without losing position (or pending seeks!)
                if paused:
                    clock.on_pause(now_us)
                    time.sleep(0.05)
                    continue
                else:
                    clock.on_resume(now_us)

                # Launch deferred media right when frame 0's preroll reaches physical LED latch time
                if media_path and not media_launched and clock.should_launch_media(now_us):
                    _launch_media_if_needed(volume, media_audio_delay_ms)

                with self._state_lock:
                    self._show_pos_sec = clock.current_position_sec(now_us)

                decision = clock.next_frame_decision(
                    now_us=now_us,
                    lookahead_us=lookahead_us,
                    has_unlaunched_media=bool(media_path and not media_launched),
                )

                if decision.action == "complete":
                    if loop_enabled:
                        clock.reset_for_start(master_clock_us(), lookahead_us, total_av_offset_us)
                        media_launched = False
                        media_active = False
                        if media_path:
                            self.media.stop()
                        continue
                    # Show completed cleanly after all frames physically played
                    break

                if decision.action == "wait_drain":
                    time.sleep(0.01)
                    continue

                if decision.action in ("wait_preroll", "wait_next"):
                    if decision.wait_us > 1500:
                        self._stop.wait(timeout=min(0.02, (decision.wait_us - 1000) / 1_000_000.0))
                    else:
                        time.sleep(0.0002)
                    continue

                send_idx = decision.frame_idx
                raw_frame = reader.read_frame(send_idx)
                frame_target_pi_us = decision.target_pi_us
                frame_target_ms = (frame_target_pi_us // 1000) & 0xFFFFFFFF

                smooth_show_bri = int(
                    round(self._fader.step_slider("global_bri", float(global_brightness), step_sec))
                )
                ctrl_frames: List[Tuple[ControllerConfig, bytes]] = []
                for ctrl in controllers:
                    s_map, _, should_send, _ = self._step_controller_fades(ctrl, step_sec)
                    if not should_send:
                        continue
                    mapped = extract_controller_fseq_frame(ctrl, raw_frame)
                    if mapped:
                        ctrl_frames.append(
                            (ctrl, apply_strip_postprocess(ctrl, mapped, scale_map=s_map))
                        )

                pace_win = self.scheduler.compute_pace_window_sec(step_sec)
                with self._tx_lock:
                    self.streamer.send_paced_frames(
                        ctrl_frames,
                        target_ms=frame_target_ms,
                        brightness=smooth_show_bri,
                        gamma=gamma,
                        pace_window_sec=pace_win,
                    )
                for plugin in self.plugins.show_plugins:
                    plugin.on_fseq_frame(
                        raw_frame=raw_frame,
                        target_us=frame_target_pi_us,
                        global_brightness=smooth_show_bri,
                        gamma=gamma,
                    )
                clock.mark_frame_sent(send_idx)

                # Smooth, rate-limited media clock PLL (polled right AFTER sending a frame).
                poll_interval = clock.poll_interval_sec()
                if media_active and (time.monotonic() - last_media_poll >= poll_interval):
                    last_media_poll = time.monotonic()
                    mpos = self.media.get_position_sec()
                    if mpos is not None:
                        clock.apply_media_pll(mpos, master_clock_us(), total_av_offset_us)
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
        self: ShowEngine,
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
            global_brightness = cfg.global_brightness
            gamma = cfg.gamma

        for plugin in self.plugins.show_plugins:
            plugin.prepare_show()

        target_ms = (target_us // 1000) & 0xFFFFFFFF
        ctrl_frames: List[Tuple[ControllerConfig, bytes]] = []
        for ctrl in controllers:
            mapped = extract_controller_fseq_frame(ctrl, raw_frame)
            if mapped:
                ctrl_frames.append((ctrl, apply_strip_postprocess(ctrl, mapped)))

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

        for plugin in self.plugins.show_plugins:
            plugin.on_fseq_frame(
                raw_frame=raw_frame,
                target_us=target_us,
                global_brightness=global_brightness,
                gamma=gamma,
                flush_immediate=flush_hue,
            )

    def _on_bridge_frame(self: ShowEngine, raw_frame: bytes, _source_ip: str) -> None:
        """Forward a live xLights DDP frame to all ESP32 TetraNodes and show-capable plugins."""
        with self._state_lock:
            if self._mode == "show":
                return

        with self._cfg_lock:
            cfg = self.config
            controllers = [c for c in cfg.controllers if c.enabled and c.ip]
            global_brightness = cfg.global_brightness
            gamma = cfg.gamma
            lookahead_ms = cfg.lookahead_ms

        for plugin in self.plugins.show_plugins:
            if plugin.has_active_show_lights():
                plugin.prepare_show()

        telem_map = getattr(self.controllers, "_telemetry", None) or {}
        bridge_lead_ms = self.scheduler.compute_bridge_lookahead_ms(
            controllers,
            requested_lookahead_ms=lookahead_ms,
            show_plugins=self.plugins.show_plugins,
            telemetry_map=telem_map,
        )
        target_us = master_clock_us() + bridge_lead_ms * 1000
        target_ms = (target_us // 1000) & 0xFFFFFFFF

        ctrl_frames: List[Tuple[ControllerConfig, bytes]] = []
        for ctrl in controllers:
            mapped = extract_controller_fseq_frame(ctrl, raw_frame)
            if mapped:
                ctrl_frames.append((ctrl, apply_strip_postprocess(ctrl, mapped)))

        if ctrl_frames:
            with self._tx_lock:
                self.streamer.send_paced_frames(
                    ctrl_frames,
                    target_ms=target_ms,
                    brightness=global_brightness,
                    gamma=gamma,
                    pace_window_sec=0.004,
                )

        for plugin in self.plugins.show_plugins:
            plugin.on_fseq_frame(
                raw_frame=raw_frame,
                target_us=target_us,
                global_brightness=global_brightness,
                gamma=gamma,
            )
