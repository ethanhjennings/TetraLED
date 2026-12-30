"""Direct real-time browser Sequencer playback, scrubbing, and instant <10 ms pause-freeze."""

from __future__ import annotations

import logging
import os
import threading
import time
from collections import deque
from typing import TYPE_CHECKING, Any, Callable, Deque, Dict, List, Optional, Tuple

from ...engine.channel_mapper import apply_strip_postprocess, extract_controller_fseq_frame
from ...media_player import detect_media_type
from ...models import ControllerConfig
from ...time_sync import master_clock_us

if TYPE_CHECKING:
    from ...engine.core import ShowEngine
    from .manager import SequencerManager

logger = logging.getLogger(__name__)


class SequencerPlayer:
    """Drives direct real-time Sequencer playback, scrubbing, and live freeze on ShowEngine."""

    def __init__(self, engine: "ShowEngine", get_manager: Callable[[], "SequencerManager"]) -> None:
        self.engine = engine
        self._get_manager = get_manager
        self._preview_callback: Optional[Callable[[int, bytes, int, bool], None]] = None
        self.live_output: bool = True
        self.pos_ms: float = 0.0
        self.base_mono: float = 0.0
        self.loop: bool = False
        self.loop_start_ms: int = 0
        self.loop_end_ms: int = 0
        self.seek_ms: Optional[float] = None
        self.session_project_id: str = ""
        self.session_media_file: Optional[str] = None
        self._frame_lock = threading.Lock()
        self._sent_targets: Deque[int] = deque(maxlen=24)

    def set_preview_callback(self, cb: Optional[Callable[[int, bytes, int, bool], None]]) -> None:
        self._preview_callback = cb

    def play(
        self,
        project_id: Optional[str] = None,
        start_ms: Optional[float] = None,
        loop: bool = False,
        loop_start_ms: int = 0,
        loop_end_ms: int = 0,
        live_output: Optional[bool] = None,
    ) -> Dict[str, Any]:
        eng = self.engine
        mgr = self._get_manager()
        proj = mgr.get_active_project()
        if project_id and (proj is None or proj.id != project_id):
            proj = mgr.load_project(project_id)
            mgr.set_active_project(proj)
        if proj is None:
            raise ValueError("No active sequence project loaded")
        with eng._state_lock:
            eng._calib_driver = None
            eng._active_show = None
            eng._mode = "sequencer"
            eng._paused = False
            self.session_project_id = proj.id
            self.loop = bool(loop)
            self.loop_start_ms = max(0, int(loop_start_ms or 0))
            self.loop_end_ms = max(0, int(loop_end_ms or 0))
            if live_output is not None:
                self.live_output = bool(live_output)
            if start_ms is not None:
                self.pos_ms = max(0.0, min(float(proj.duration_ms), float(start_ms)))
            self.base_mono = time.monotonic() - (self.pos_ms / 1000.0)
            self.seek_ms = None
            self._sent_targets.clear()
            eng._show_pos_sec = self.pos_ms / 1000.0
            eng._show_duration_sec = proj.duration_ms / 1000.0
            eng._show_fps = float(proj.fps)
            eng._command_seq += 1
            pos_out = self.pos_ms
            live_out = self.live_output
        eng._claim_media_owner()
        eng._playback_wake.set()
        if live_out:
            for plugin in eng.plugins.show_plugins:
                plugin.prepare_show()
        eng._reconcile_playback_static_mode(restore=True)
        return {
            "ok": True,
            "project_id": proj.id,
            "pos_ms": round(pos_out, 2),
            "paused": False,
            "active": True,
            "live_output": live_out,
        }

    def pause(
        self,
        paused: bool = True,
        pos_ms: Optional[float] = None,
    ) -> Dict[str, Any]:
        eng = self.engine
        mgr = self._get_manager()
        proj = mgr.get_active_project()

        if paused:
            with eng._state_lock:
                in_seq = eng._mode == "sequencer"
                in_show = eng._mode == "show"
                was_playing = in_seq and not eng._paused
                if was_playing and self.base_mono > 0.0:
                    frozen_ms = (time.monotonic() - self.base_mono) * 1000.0
                elif pos_ms is not None:
                    frozen_ms = float(pos_ms)
                else:
                    frozen_ms = float(self.pos_ms)

                if proj is not None:
                    frozen_ms = max(0.0, min(float(proj.duration_ms), frozen_ms))
                else:
                    frozen_ms = max(0.0, frozen_ms)

                self.pos_ms = frozen_ms
                if not in_seq:
                    return {
                        "ok": True,
                        "paused": True,
                        "active": False,
                        "pos_ms": round(frozen_ms, 2),
                    }

                eng._paused = True
                self.base_mono = time.monotonic() - (frozen_ms / 1000.0)
                eng._show_pos_sec = frozen_ms / 1000.0
                do_live = self.live_output and not in_show
            eng._playback_wake.set()

            if eng.media.is_running():
                eng.media.pause(True)

            if proj is not None:
                cfg = eng.get_config()
                rgb_u8, fseq_bytes, _ = mgr.render_frame(proj, frozen_ms, cfg)
                with self._frame_lock:
                    with eng._state_lock:
                        still_paused_seq = (eng._mode == "sequencer") and eng._paused
                        emit_live = still_paused_seq and do_live and eng._calib_driver is None
                    if still_paused_seq:
                        if emit_live:
                            self._freeze_frame(fseq_bytes)
                        if self._preview_callback is not None:
                            self._preview_callback(int(round(frozen_ms)), rgb_u8.tobytes(), 0, True)

            return {
                "ok": True,
                "paused": True,
                "active": True,
                "pos_ms": round(frozen_ms, 2),
            }

        if proj is None:
            raise ValueError("No active sequence project loaded")

        pending_seek: Optional[float] = None
        with eng._state_lock:
            if eng._mode == "show":
                return {
                    "ok": False,
                    "paused": False,
                    "active": False,
                    "error": "Cannot resume sequencer while an FSEQ show is playing",
                }
            can_resume = (
                eng._mode == "sequencer"
                and proj.id == self.session_project_id
                and (proj.media_file or None) == self.session_media_file
            )
            if can_resume:
                if pos_ms is not None:
                    clamped = max(0.0, min(float(proj.duration_ms), float(pos_ms)))
                    if abs(clamped - self.pos_ms) > 35.0:
                        self.pos_ms = clamped
                        self.seek_ms = clamped
                resume_ms = self.pos_ms
                self.base_mono = time.monotonic() - (resume_ms / 1000.0)
                eng._show_pos_sec = resume_ms / 1000.0
                eng._paused = False
                pending_seek = self.seek_ms
                self.seek_ms = None

        if can_resume:
            if pending_seek is not None and eng.media.is_running():
                eng.media.seek(pending_seek / 1000.0)
            if eng.media.is_running():
                eng.media.pause(False)
            eng._playback_wake.set()
            return {
                "ok": True,
                "paused": False,
                "active": True,
                "pos_ms": round(resume_ms, 2),
            }

        return self.play(start_ms=pos_ms)

    def stop(
        self,
        keep_pos: bool = True,
        restore_static_lights: bool = True,
    ) -> None:
        eng = self.engine
        with eng._state_lock:
            was_seq = eng._mode == "sequencer"
            was_live = bool(self.live_output)
            if not keep_pos:
                self.pos_ms = 0.0
            if not was_seq:
                return
            eng._mode = "idle"
            eng._paused = False
            self.session_project_id = ""
            self._sent_targets.clear()
            eng._command_seq += 1
        eng._claim_media_owner()
        eng._playback_wake.set()
        eng.media.stop()
        if was_live:
            eng._flush_idle_queue_once = True
            eng._idle_wake.set()
        eng._reconcile_playback_static_mode(restore=restore_static_lights)

    def set_live_output(self, enabled: bool) -> bool:
        eng = self.engine
        with eng._state_lock:
            self.live_output = bool(enabled)
            in_seq = eng._mode == "sequencer"
            val = self.live_output
        if in_seq:
            if val:
                for plugin in eng.plugins.show_plugins:
                    plugin.prepare_show()
            eng._reconcile_playback_static_mode(restore=True)
        return val

    def scrub(
        self,
        t_ms: float,
        live_output: Optional[bool] = None,
        push_preview: bool = True,
    ) -> Dict[str, Any]:
        eng = self.engine
        mgr = self._get_manager()
        proj = mgr.get_active_project()
        if proj is None:
            return {"ok": False, "error": "No active sequence project"}
        clamped_ms = max(0.0, min(float(proj.duration_ms), float(t_ms)))
        with eng._state_lock:
            self.pos_ms = clamped_ms
            in_seq = eng._mode == "sequencer"
            in_show = eng._mode == "show"
            if in_seq:
                self.seek_ms = clamped_ms
                self.base_mono = time.monotonic() - (clamped_ms / 1000.0)
                eng._show_pos_sec = clamped_ms / 1000.0
            if live_output is not None and not in_show:
                self.live_output = bool(live_output)
            req_live = bool(live_output) if live_output is not None else self.live_output
            do_live = req_live and (not in_show) and (eng._calib_driver is None)
            is_playing = in_seq and not eng._paused
        if in_seq:
            eng._playback_wake.set()

        cfg = eng.get_config()
        rgb_u8, fseq_bytes, layout = mgr.render_frame(proj, clamped_ms, cfg)
        if not is_playing:
            with self._frame_lock:
                with eng._state_lock:
                    can_emit_live = (
                        do_live
                        and eng._mode != "show"
                        and eng._calib_driver is None
                        and (eng._mode != "sequencer" or eng._paused)
                    )
                if push_preview and self._preview_callback is not None:
                    self._preview_callback(int(round(clamped_ms)), rgb_u8.tobytes(), 0, True)
                if can_emit_live:
                    self._freeze_frame(fseq_bytes)
        elif push_preview and self._preview_callback is not None:
            self._preview_callback(int(round(clamped_ms)), rgb_u8.tobytes(), 1, True)
        return {"ok": True, "t_ms": clamped_ms, "total_leds": layout.total_leds}

    def run_session(self, cmd_seq: int) -> None:
        eng = self.engine
        mgr = self._get_manager()
        with eng._state_lock:
            pinned_id = self.session_project_id
        proj0 = mgr.get_active_project()
        if pinned_id and (proj0 is None or proj0.id != pinned_id):
            try:
                proj0 = mgr.load_project(pinned_id)
            except KeyError:
                proj0 = None
        if proj0 is None:
            with eng._state_lock:
                if eng._command_seq == cmd_seq:
                    eng._mode = "idle"
                    self.session_project_id = ""
            eng._reconcile_playback_static_mode(restore=True)
            return
        session_proj_id = proj0.id
        pinned_proj = proj0

        session_media_token = eng._claim_media_owner()
        cfg0 = eng.get_config()
        with eng._state_lock:
            start_ms = float(self.pos_ms)
            init_live = bool(self.live_output)
            self.session_project_id = proj0.id
            self.session_media_file = proj0.media_file or None
            self._sent_targets.clear()

        init_fps = max(10, min(120, int(proj0.fps)))
        init_seq_ctrls = [c for c in cfg0.controllers if c.enabled and c.ip]
        init_telem_map = getattr(eng.controllers, "_telemetry", None) or {}
        init_la_ms = (
            eng.scheduler.compute_sequencer_lookahead_ms(
                init_seq_ctrls,
                fps=init_fps,
                requested_lookahead_ms=cfg0.lookahead_ms,
                show_plugins=eng.plugins.show_plugins,
                telemetry_map=init_telem_map,
            )
            if init_live
            else 0
        )

        media_path = (
            os.path.join(eng.media_dir, os.path.basename(proj0.media_file))
            if proj0.media_file
            else None
        )
        has_media = bool(media_path and os.path.isfile(media_path) and eng.media.available)
        media_launched = False
        if not has_media:
            eng._stop_media_if_owner(session_media_token)

        def _launch_seq_media(launch_pos_ms: float) -> bool:
            nonlocal has_media, media_launched
            if media_launched or not (has_media and media_path):
                return media_launched
            media_launched = True
            try:
                is_video = (proj0.media_type == "video") or (detect_media_type(media_path) == "video")
                _, extra_vlc_ms = eng.get_active_audio_sync_offsets(is_video=is_video)
                ok_media = eng._play_media_if_owner(
                    session_media_token,
                    media_path,
                    is_video=is_video,
                    volume=cfg0.volume,
                    audio_delay_ms=cfg0.media_audio_delay_ms + extra_vlc_ms,
                )
                if ok_media and eng._is_media_owner(session_media_token):
                    if launch_pos_ms > 50.0:
                        eng._seek_media_if_owner(session_media_token, launch_pos_ms / 1000.0)
                    with eng._state_lock:
                        eng._media_synced = True
                        if eng._paused:
                            eng._pause_media_if_owner(session_media_token, True)
                    return True
                has_media = False
                eng._stop_media_if_owner(session_media_token)
                return False
            except Exception as exc:
                logger.warning("Sequencer media start failed: %s", exc)
                has_media = False
                eng._stop_media_if_owner(session_media_token)
                return False

        if has_media:
            eng.audio.wake_bluetooth_sink_if_needed()
        now_start_mono = time.monotonic()
        base_mono = now_start_mono + (init_la_ms / 1000.0) - (start_ms / 1000.0)
        media_launch_mono = now_start_mono + (init_la_ms / 1000.0)
        if has_media and init_la_ms <= 0:
            _launch_seq_media(start_ms)
        with eng._state_lock:
            self.base_mono = base_mono
        next_frame_mono = now_start_mono
        last_media_poll = now_start_mono
        was_paused = False
        prev_live_out = init_live
        try:
            while not eng._stop.is_set():
                with eng._state_lock:
                    if eng._command_seq != cmd_seq or eng._mode != "sequencer" or eng._calib_driver is not None:
                        break
                    paused = eng._paused
                    live_out = self.live_output
                    loop_flag = self.loop
                    loop_s = self.loop_start_ms
                    loop_e = self.loop_end_ms
                    pending_seek = self.seek_ms
                    if pending_seek is not None:
                        self.seek_ms = None

                active_proj = mgr.get_active_project_readonly()
                if active_proj is not None and active_proj.id == session_proj_id:
                    pinned_proj = active_proj
                proj = pinned_proj
                fps = max(10, min(120, int(proj.fps)))
                period_s = 1.0 / fps

                cfg = eng.get_config()
                seq_ctrls = [c for c in cfg.controllers if c.enabled and c.ip]
                telem_map = getattr(eng.controllers, "_telemetry", None) or {}
                la_ms = (
                    eng.scheduler.compute_sequencer_lookahead_ms(
                        seq_ctrls,
                        fps=fps,
                        requested_lookahead_ms=cfg.lookahead_ms,
                        show_plugins=eng.plugins.show_plugins,
                        telemetry_map=telem_map,
                    )
                    if live_out
                    else 0
                )

                if pending_seek is not None:
                    seek_now = time.monotonic()
                    base_mono = seek_now + (la_ms / 1000.0) - (pending_seek / 1000.0)
                    media_launch_mono = seek_now + (la_ms / 1000.0)
                    with eng._state_lock:
                        self.base_mono = base_mono
                    if has_media and media_launched and eng.media.is_running():
                        eng._seek_media_if_owner(session_media_token, pending_seek / 1000.0)
                        last_media_poll = seek_now + 0.12
                    next_frame_mono = seek_now

                if paused:
                    was_paused = True
                    eng._playback_wake.wait(timeout=0.05)
                    eng._playback_wake.clear()
                    now_p = time.monotonic()
                    with eng._state_lock:
                        base_mono = now_p + (la_ms / 1000.0) - (self.pos_ms / 1000.0)
                        self.base_mono = base_mono
                    media_launch_mono = now_p + (la_ms / 1000.0)
                    next_frame_mono = now_p
                    continue

                if was_paused:
                    was_paused = False
                    now_r = time.monotonic()
                    last_media_poll = now_r + 0.12
                    with eng._state_lock:
                        base_mono = now_r + (la_ms / 1000.0) - (self.pos_ms / 1000.0)
                        self.base_mono = base_mono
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
                    m_pos = eng.media.get_position_sec()
                    if m_pos is not None and m_pos >= 0.0:
                        seq_is_video = (proj.media_type == "video") or (
                            bool(media_path) and detect_media_type(media_path) == "video"
                        )
                        extra_led_ms, _ = eng.get_active_audio_sync_offsets(is_video=seq_is_video)
                        av_ms = cfg.av_offset_ms + extra_led_ms + proj.av_offset_ms
                        target_ms_from_media = m_pos * 1000.0 - av_ms
                        drift = target_ms_from_media - pres_ms
                        if abs(drift) > 350.0:
                            base_mono = now_mono - (max(0.0, target_ms_from_media) / 1000.0)
                            pres_ms = max(0.0, target_ms_from_media)
                        elif abs(drift) > 12.0:
                            base_mono -= (drift * 0.08) / 1000.0
                            pres_ms = (now_mono - base_mono) * 1000.0
                        with eng._state_lock:
                            self.base_mono = base_mono

                end_bound = float(loop_e) if (loop_flag and loop_e > loop_s + 200) else float(proj.duration_ms)
                start_bound = float(loop_s) if (loop_flag and loop_e > loop_s + 200) else 0.0
                loop_span = max(1.0, end_bound - start_bound)

                if pres_ms >= end_bound:
                    if loop_flag:
                        pres_ms = start_bound + ((pres_ms - start_bound) % loop_span)
                        base_mono = now_mono - (pres_ms / 1000.0)
                        with eng._state_lock:
                            self.base_mono = base_mono
                        if has_media and media_launched and eng.media.is_running():
                            eng._seek_media_if_owner(session_media_token, pres_ms / 1000.0)
                            last_media_poll = now_mono + 0.12
                    else:
                        with eng._state_lock:
                            self.pos_ms = float(proj.duration_ms)
                            eng._show_pos_sec = proj.duration_ms / 1000.0
                            if eng._command_seq == cmd_seq:
                                eng._mode = "idle"
                                eng._paused = False
                        if self._preview_callback is not None:
                            cfg_end = eng.get_config()
                            rgb_end, _, _ = mgr.render_frame(proj, float(proj.duration_ms), cfg_end)
                            self._preview_callback(int(round(proj.duration_ms)), rgb_end.tobytes(), 0, True)
                        break

                display_ms = max(0.0, min(float(proj.duration_ms), pres_ms))
                with eng._state_lock:
                    if eng._paused or eng._command_seq != cmd_seq or eng._mode != "sequencer":
                        continue
                    self.pos_ms = display_ms
                    eng._show_pos_sec = display_ms / 1000.0
                    eng._show_duration_sec = proj.duration_ms / 1000.0
                    eng._show_fps = float(fps)

                future_ms = pres_ms + float(la_ms)
                emit_live_frame = live_out
                if future_ms >= end_bound:
                    if loop_flag:
                        render_ms = start_bound + ((future_ms - start_bound) % loop_span)
                    else:
                        render_ms = min(float(proj.duration_ms), display_ms)
                        emit_live_frame = False
                else:
                    render_ms = max(0.0, min(float(proj.duration_ms), future_ms))

                seq_dither_idx = int(round((render_ms / 1000.0) * fps)) if cfg.enable_dithering else None
                rgb_u8, fseq_bytes, _ = mgr.render_frame(
                    proj, render_ms, cfg, dither_frame_idx=seq_dither_idx
                )
                with self._frame_lock:
                    with eng._state_lock:
                        if eng._paused or eng._command_seq != cmd_seq or eng._mode != "sequencer" or eng._calib_driver is not None:
                            continue
                    if self._preview_callback is not None:
                        self._preview_callback(int(round(render_ms)), rgb_u8.tobytes(), 1, False)
                    if emit_live_frame:
                        target_us = master_clock_us() + la_ms * 1000
                        target_ms = (target_us // 1000) & 0xFFFFFFFF
                        eng._send_fseq_frame(fseq_bytes, target_us)
                        with eng._state_lock:
                            self._sent_targets.append(target_ms)

                next_frame_mono += period_s
                sleep_s = next_frame_mono - time.monotonic()
                if sleep_s > 0.001:
                    eng._playback_wake.wait(timeout=sleep_s)
                    eng._playback_wake.clear()
                elif sleep_s < -0.15:
                    next_frame_mono = time.monotonic()
        finally:
            eng._stop_media_if_owner(session_media_token)
            with eng._state_lock:
                eng._media_synced = False
                self.session_project_id = ""
                self.session_media_file = None
                self._sent_targets.clear()
                if eng._command_seq == cmd_seq and eng._mode == "sequencer":
                    eng._mode = "idle"
                    eng._paused = False
            eng._reconcile_playback_static_mode(restore=True)

    def _freeze_frame(self, raw_frame: bytes) -> None:
        eng = self.engine
        now_us = master_clock_us()
        now_ms = (now_us // 1000) & 0xFFFFFFFF
        with eng._state_lock:
            sent_targets = list(self._sent_targets)
            self._sent_targets.clear()
        future_ts = eng.scheduler.collect_live_future_targets(sent_targets, now_ms) if sent_targets else []

        with eng._cfg_lock:
            cfg = eng.config
            controllers = [c for c in cfg.controllers if c.enabled and c.ip]
            global_brightness = cfg.global_brightness
            gamma = cfg.gamma
            black_floor = float(cfg.black_floor)

        for plugin in eng.plugins.show_plugins:
            plugin.prepare_show()

        telem_map = getattr(eng.controllers, "_telemetry", None) or {}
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
                if not eng._ctrl_supports_imm_flush(ctrl, telem_map):
                    legacy_frames.append((ctrl, proc))

        if ctrl_frames:
            with eng._tx_lock:
                if hasattr(eng.streamer, "min_lit"):
                    eng.streamer.min_lit = black_floor
                eng.streamer.send_paced_frames(
                    ctrl_frames,
                    target_ms=now_ms,
                    brightness=255,
                    gamma=1.0,
                    pace_window_sec=0.0,
                    immediate=True,
                )

        for plugin in eng.plugins.show_plugins:
            plugin.on_fseq_frame(
                raw_frame=raw_frame,
                target_us=now_us,
                global_brightness=global_brightness,
                gamma=gamma,
                flush_immediate=True,
            )

        if legacy_frames and future_ts:
            with eng._tx_lock:
                for ts in future_ts:
                    eng.streamer.send_paced_frames(
                        legacy_frames,
                        target_ms=ts,
                        brightness=255,
                        gamma=1.0,
                        pace_window_sec=0.0,
                        immediate=False,
                    )
