"""Direct real-time browser Sequencer playback, scrubbing, and instant <10 ms pause-freeze."""

from __future__ import annotations

import logging
import os
import time
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple

from ..media_player import detect_media_type
from ..models import ControllerConfig
from ..time_sync import master_clock_us
from .channel_mapper import apply_strip_postprocess, extract_controller_fseq_frame

if TYPE_CHECKING:
    from .core import ShowEngine

logger = logging.getLogger(__name__)


class SequencerPlayerMixin:
    """Mixin for `ShowEngine` driving direct real-time Sequencer playback & scrubbing."""

    def sequencer_play(
        self: ShowEngine,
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
            self._seq_session_project_id = proj.id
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
        self._claim_media_owner()
        self._seq_wake.set()
        if live_out:
            for plugin in self.plugins.show_plugins:
                plugin.prepare_show()
        # Always reconcile static playback mode (restores immediately when transitioning Show -> Sequencer preview!)
        self._reconcile_playback_static_mode(restore=True)
        return {
            "ok": True,
            "project_id": proj.id,
            "pos_ms": round(pos_out, 2),
            "paused": False,
            "active": True,
            "live_output": live_out,
        }

    def sequencer_pause(
        self: ShowEngine,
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
                in_show = self._mode == "show"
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

                self._seq_pos_ms = frozen_ms
                if not in_seq:
                    # Never alter a running FSEQ show's shared pause flag, position, media, or LEDs!
                    return {
                        "ok": True,
                        "paused": True,
                        "active": False,
                        "pos_ms": round(frozen_ms, 2),
                    }

                self._paused = True
                self._seq_base_mono = time.monotonic() - (frozen_ms / 1000.0)
                self._show_pos_sec = frozen_ms / 1000.0
                do_live = self._seq_live_output and not in_show
            self._seq_wake.set()

            if self.media.is_running():
                self.media.pause(True)

            if proj is not None:
                cfg = self.get_config()
                rgb_u8, fseq_bytes, _ = self.sequencer.render_frame(proj, frozen_ms, cfg)
                with self._seq_frame_lock:
                    with self._state_lock:
                        still_paused_seq = (self._mode == "sequencer") and self._paused
                        emit_live = still_paused_seq and do_live and self._calib_driver is None
                    if still_paused_seq:
                        if emit_live:
                            self._freeze_sequencer_frame(fseq_bytes)
                        if self._preview_callback is not None:
                            self._preview_callback(int(round(frozen_ms)), rgb_u8.tobytes(), 0, True)

            return {
                "ok": True,
                "paused": True,
                "active": True,
                "pos_ms": round(frozen_ms, 2),
            }

        # Resume path (`paused=False`)
        if proj is None:
            raise ValueError("No active sequence project loaded")

        pending_seek: Optional[float] = None
        with self._state_lock:
            if self._mode == "show":
                return {
                    "ok": False,
                    "paused": False,
                    "active": False,
                    "error": "Cannot resume sequencer while an FSEQ show is playing",
                }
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

    def sequencer_stop(
        self: ShowEngine,
        keep_pos: bool = True,
        restore_static_lights: bool = True,
    ) -> None:
        with self._state_lock:
            was_seq = self._mode == "sequencer"
            was_live = bool(self._seq_live_output)
            if not keep_pos:
                self._seq_pos_ms = 0.0
            if not was_seq:
                # Never stop an independent FSEQ show's media player or static-light state!
                return
            self._mode = "idle"
            self._paused = False
            self._seq_session_project_id = ""
            self._seq_sent_targets.clear()
            self._command_seq += 1
        self._claim_media_owner()
        self._seq_wake.set()
        self.media.stop()
        if was_live:
            # Flush any queued future sequencer frames on the first idle/scene frame
            self._flush_idle_queue_once = True
            self._idle_wake.set()
        self._reconcile_playback_static_mode(restore=restore_static_lights)

    def sequencer_set_live_output(self: ShowEngine, enabled: bool) -> bool:
        with self._state_lock:
            self._seq_live_output = bool(enabled)
            in_seq = self._mode == "sequencer"
            val = self._seq_live_output
        if in_seq:
            if val:
                for plugin in self.plugins.show_plugins:
                    plugin.prepare_show()
            self._reconcile_playback_static_mode(restore=True)
        return val

    def sequencer_scrub(
        self: ShowEngine,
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
            in_show = self._mode == "show"
            if in_seq:
                self._seq_seek_ms = clamped_ms
                self._seq_base_mono = time.monotonic() - (clamped_ms / 1000.0)
                self._show_pos_sec = clamped_ms / 1000.0
            if live_output is not None and not in_show:
                self._seq_live_output = bool(live_output)
            req_live = bool(live_output) if live_output is not None else self._seq_live_output
            do_live = req_live and (not in_show) and (self._calib_driver is None)
            is_playing = in_seq and not self._paused
        if in_seq:
            self._seq_wake.set()

        cfg = self.get_config()
        rgb_u8, fseq_bytes, layout = self.sequencer.render_frame(proj, clamped_ms, cfg)
        if not is_playing:
            with self._seq_frame_lock:
                with self._state_lock:
                    can_emit_live = (
                        do_live
                        and self._mode != "show"
                        and self._calib_driver is None
                        and (self._mode != "sequencer" or self._paused)
                    )
                if push_preview and self._preview_callback is not None:
                    self._preview_callback(int(round(clamped_ms)), rgb_u8.tobytes(), 0, True)
                if can_emit_live:
                    self._freeze_sequencer_frame(fseq_bytes)
        elif push_preview and self._preview_callback is not None:
            self._preview_callback(int(round(clamped_ms)), rgb_u8.tobytes(), 1, True)
        return {"ok": True, "t_ms": clamped_ms, "total_leds": layout.total_leds}

    def _run_sequencer_session(self: ShowEngine, cmd_seq: int) -> None:
        """Direct real-time high-FPS playback of the active Sequencer project on the Pi."""
        with self._state_lock:
            pinned_id = self._seq_session_project_id
        proj0 = self.sequencer.get_active_project()
        if pinned_id and (proj0 is None or proj0.id != pinned_id):
            try:
                proj0 = self.sequencer.load_project(pinned_id)
            except KeyError:
                proj0 = None
        if proj0 is None:
            with self._state_lock:
                if self._command_seq == cmd_seq:
                    self._mode = "idle"
                    self._seq_session_project_id = ""
            self._reconcile_playback_static_mode(restore=True)
            return
        session_proj_id = proj0.id
        pinned_proj = proj0

        session_media_token = self._claim_media_owner()
        cfg0 = self.get_config()
        with self._state_lock:
            start_ms = float(self._seq_pos_ms)
            init_live = bool(self._seq_live_output)
            self._seq_session_project_id = proj0.id
            self._seq_session_media_file = proj0.media_file or None
            self._seq_sent_targets.clear()

        init_fps = max(10, min(120, int(proj0.fps)))
        init_seq_ctrls = [c for c in cfg0.controllers if c.enabled and c.ip]
        init_telem_map = getattr(self.controllers, "_telemetry", None) or {}
        init_la_ms = (
            self.scheduler.compute_sequencer_lookahead_ms(
                init_seq_ctrls,
                fps=init_fps,
                requested_lookahead_ms=cfg0.lookahead_ms,
                show_plugins=self.plugins.show_plugins,
                telemetry_map=init_telem_map,
            )
            if init_live
            else 0
        )

        media_path = (
            os.path.join(self.media_dir, os.path.basename(proj0.media_file))
            if proj0.media_file
            else None
        )
        has_media = bool(media_path and os.path.isfile(media_path) and self.media.available)
        media_launched = False
        if not has_media:
            # Lights-only / missing-media sequence: explicitly stop any previous show's audio
            # BEFORE emitting our first frame so prior media never bleeds into a silent sequence!
            self._stop_media_if_owner(session_media_token)

        def _launch_seq_media(launch_pos_ms: float) -> bool:
            nonlocal has_media, media_launched
            if media_launched or not (has_media and media_path):
                return media_launched
            media_launched = True
            try:
                is_video = (proj0.media_type == "video") or (detect_media_type(media_path) == "video")
                ok_media = self._play_media_if_owner(
                    session_media_token,
                    media_path,
                    is_video=is_video,
                    volume=cfg0.volume,
                    audio_delay_ms=cfg0.media_audio_delay_ms,
                )
                if ok_media and self._is_media_owner(session_media_token):
                    if launch_pos_ms > 50.0:
                        self._seek_media_if_owner(session_media_token, launch_pos_ms / 1000.0)
                    with self._state_lock:
                        self._media_synced = True
                        if self._paused:
                            # User hit Pause while media was still launching!
                            self._pause_media_if_owner(session_media_token, True)
                    return True
                has_media = False
                self._stop_media_if_owner(session_media_token)
                return False
            except Exception as exc:
                logger.warning("Sequencer media start failed: %s", exc)
                has_media = False
                self._stop_media_if_owner(session_media_token)
                return False

        # Anchor presentation clock behind by `init_la_ms` during live output so frame 0 starts
        # at `start_ms` (preroll queues opening cues `[0, la_ms]` instead of skipping them!).
        now_start_mono = time.monotonic()
        base_mono = now_start_mono + (init_la_ms / 1000.0) - (start_ms / 1000.0)
        media_launch_mono = now_start_mono + (init_la_ms / 1000.0)
        if has_media and init_la_ms <= 0:
            _launch_seq_media(start_ms)
        with self._state_lock:
            self._seq_base_mono = base_mono
        next_frame_mono = now_start_mono
        last_media_poll = now_start_mono
        was_paused = False
        prev_live_out = init_live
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

                active_proj = self.sequencer.get_active_project_readonly()
                if active_proj is not None and active_proj.id == session_proj_id:
                    pinned_proj = active_proj
                proj = pinned_proj
                fps = max(10, min(120, int(proj.fps)))
                period_s = 1.0 / fps

                cfg = self.get_config()
                seq_ctrls = [c for c in cfg.controllers if c.enabled and c.ip]
                telem_map = getattr(self.controllers, "_telemetry", None) or {}
                la_ms = (
                    self.scheduler.compute_sequencer_lookahead_ms(
                        seq_ctrls,
                        fps=fps,
                        requested_lookahead_ms=cfg.lookahead_ms,
                        show_plugins=self.plugins.show_plugins,
                        telemetry_map=telem_map,
                    )
                    if live_out
                    else 0
                )

                if pending_seek is not None:
                    seek_now = time.monotonic()
                    base_mono = seek_now + (la_ms / 1000.0) - (pending_seek / 1000.0)
                    media_launch_mono = seek_now + (la_ms / 1000.0)
                    with self._state_lock:
                        self._seq_base_mono = base_mono
                    if has_media and media_launched and self.media.is_running():
                        self._seek_media_if_owner(session_media_token, pending_seek / 1000.0)
                        last_media_poll = seek_now + 0.12
                    next_frame_mono = seek_now

                if paused:
                    was_paused = True
                    self._seq_wake.wait(timeout=0.05)
                    self._seq_wake.clear()
                    now_p = time.monotonic()
                    with self._state_lock:
                        base_mono = now_p + (la_ms / 1000.0) - (self._seq_pos_ms / 1000.0)
                        self._seq_base_mono = base_mono
                    media_launch_mono = now_p + (la_ms / 1000.0)
                    next_frame_mono = now_p
                    continue

                if was_paused:
                    was_paused = False
                    now_r = time.monotonic()
                    last_media_poll = now_r + 0.12
                    with self._state_lock:
                        base_mono = now_r + (la_ms / 1000.0) - (self._seq_pos_ms / 1000.0)
                        self._seq_base_mono = base_mono
                    media_launch_mono = now_r + (la_ms / 1000.0)
                    next_frame_mono = now_r

                now_mono = time.monotonic()
                if has_media and not media_launched and now_mono >= media_launch_mono:
                    _launch_seq_media(start_ms)

                if live_out != prev_live_out:
                    prev_live_out = live_out

                pres_ms = (now_mono - base_mono) * 1000.0

                if has_media and media_launched and (now_mono - last_media_poll) >= 0.08:
                    last_media_poll = now_mono
                    m_pos = self.media.get_position_sec()
                    if m_pos is not None and m_pos >= 0.0:
                        av_ms = cfg.av_offset_ms + proj.av_offset_ms
                        target_ms_from_media = m_pos * 1000.0 - av_ms
                        drift = target_ms_from_media - pres_ms
                        if abs(drift) > 350.0:
                            base_mono = now_mono - (max(0.0, target_ms_from_media) / 1000.0)
                            pres_ms = max(0.0, target_ms_from_media)
                        elif abs(drift) > 12.0:
                            base_mono -= (drift * 0.08) / 1000.0
                            pres_ms = (now_mono - base_mono) * 1000.0
                        with self._state_lock:
                            self._seq_base_mono = base_mono

                end_bound = float(loop_e) if (loop_flag and loop_e > loop_s + 200) else float(proj.duration_ms)
                start_bound = float(loop_s) if (loop_flag and loop_e > loop_s + 200) else 0.0
                loop_span = max(1.0, end_bound - start_bound)

                if pres_ms >= end_bound:
                    if loop_flag:
                        pres_ms = start_bound + ((pres_ms - start_bound) % loop_span)
                        base_mono = now_mono - (pres_ms / 1000.0)
                        with self._state_lock:
                            self._seq_base_mono = base_mono
                        if has_media and media_launched and self.media.is_running():
                            self._seek_media_if_owner(session_media_token, pres_ms / 1000.0)
                            last_media_poll = now_mono + 0.12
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

                display_ms = max(0.0, min(float(proj.duration_ms), pres_ms))
                with self._state_lock:
                    if self._paused or self._command_seq != cmd_seq or self._mode != "sequencer":
                        continue
                    self._seq_pos_ms = display_ms
                    self._show_pos_sec = display_ms / 1000.0
                    self._show_duration_sec = proj.duration_ms / 1000.0
                    self._show_fps = float(fps)

                future_ms = pres_ms + float(la_ms)
                emit_live_frame = live_out
                if future_ms >= end_bound:
                    if loop_flag:
                        render_ms = start_bound + ((future_ms - start_bound) % loop_span)
                    else:
                        # All live frames up to end_bound are already scheduled; let hardware drain cleanly!
                        render_ms = min(float(proj.duration_ms), display_ms)
                        emit_live_frame = False
                else:
                    render_ms = max(0.0, min(float(proj.duration_ms), future_ms))

                seq_dither_idx = int(round((render_ms / 1000.0) * fps)) if cfg.enable_dithering else None
                rgb_u8, fseq_bytes, _ = self.sequencer.render_frame(
                    proj, render_ms, cfg, dither_frame_idx=seq_dither_idx
                )
                with self._seq_frame_lock:
                    with self._state_lock:
                        if self._paused or self._command_seq != cmd_seq or self._mode != "sequencer" or self._calib_driver is not None:
                            continue
                    if self._preview_callback is not None:
                        # Stamp preview with the actual rendered timeline timestamp (never label future sample as past!)
                        self._preview_callback(int(round(render_ms)), rgb_u8.tobytes(), 1, False)
                    if emit_live_frame:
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
            self._stop_media_if_owner(session_media_token)
            with self._state_lock:
                self._media_synced = False
                self._seq_session_project_id = ""
                self._seq_session_media_file = None
                self._seq_sent_targets.clear()
                if self._command_seq == cmd_seq and self._mode == "sequencer":
                    self._mode = "idle"
                    self._paused = False
            self._reconcile_playback_static_mode(restore=True)

    def _freeze_sequencer_frame(self: ShowEngine, raw_frame: bytes) -> None:
        """Freeze ESP32 TetraNodes and real-time show plugins onto `raw_frame` in <5 ms."""
        now_us = master_clock_us()
        now_ms = (now_us // 1000) & 0xFFFFFFFF
        with self._state_lock:
            sent_targets = list(self._seq_sent_targets)
            self._seq_sent_targets.clear()
        future_ts = self.scheduler.collect_live_future_targets(sent_targets, now_ms) if sent_targets else []

        with self._cfg_lock:
            cfg = self.config
            controllers = [c for c in cfg.controllers if c.enabled and c.ip]
            global_brightness = cfg.global_brightness
            gamma = cfg.gamma
            black_floor = float(cfg.black_floor)

        for plugin in self.plugins.show_plugins:
            plugin.prepare_show()

        telem_map = getattr(self.controllers, "_telemetry", None) or {}
        ctrl_frames: List[Tuple[ControllerConfig, bytes]] = []
        legacy_frames: List[Tuple[ControllerConfig, bytes]] = []
        for ctrl in controllers:
            mapped = extract_controller_fseq_frame(ctrl, raw_frame)
            if mapped:
                proc = apply_strip_postprocess(
                    ctrl,
                    mapped,
                    min_lit=black_floor,
                    global_brightness=global_brightness,
                    gamma=gamma,
                )
                ctrl_frames.append((ctrl, proc))
                if not self._ctrl_supports_imm_flush(ctrl, telem_map):
                    legacy_frames.append((ctrl, proc))

        # 1. Instant latch on ESP32s (immediate DDP; flushes queue on v1.6.1+) + instant flush on show plugins
        if ctrl_frames:
            with self._tx_lock:
                if hasattr(self.streamer, "min_lit"):
                    self.streamer.min_lit = black_floor
                self.streamer.send_paced_frames(
                    ctrl_frames,
                    target_ms=now_ms,
                    brightness=255,
                    gamma=1.0,
                    pace_window_sec=0.0,
                    immediate=True,
                )

        for plugin in self.plugins.show_plugins:
            plugin.on_fseq_frame(
                raw_frame=raw_frame,
                target_us=now_us,
                global_brightness=global_brightness,
                gamma=gamma,
                flush_immediate=True,
            )

        # 2. Legacy v1.6.0-only fallback: overwrite any still-future queued ESP32 timestamps in-place
        if legacy_frames and future_ts:
            with self._tx_lock:
                for ts in future_ts:
                    self.streamer.send_paced_frames(
                        legacy_frames,
                        target_ms=ts,
                        brightness=255,
                        gamma=1.0,
                        pace_window_sec=0.0,
                        immediate=False,
                    )
