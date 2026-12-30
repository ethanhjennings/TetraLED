"""FSEQ show playback session, DDP bridge forwarding, and direct frame output."""

from __future__ import annotations

import gc
import hashlib
import logging
import os
import random
import threading
import time
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple

from ..ddp_streamer import build_brightness_gamma_lut
from ..fseq import FseqReader
from ..media_player import detect_media_type
from ..models import ControllerConfig, ShowItem
from ..time_sync import master_clock_us
from .channel_mapper import apply_strip_postprocess, extract_controller_fseq_frame
from .frame_scheduler import estimate_controller_wire_time_us
from .playback_clock import ShowPlaybackClock
from .transition_engine import IncandescentFader

if TYPE_CHECKING:
    from .core import ShowEngine

logger = logging.getLogger(__name__)

_SHOW_PALETTE_CACHE_MAX = 16


def _raw_pixel_rgb(buf: bytes, base_off: int, bpp: int, stype: str) -> Tuple[int, int, int]:
    """Decode one un-gamma'd sRGB-like pixel from raw mapped channel bytes."""
    if base_off < 0 or base_off + max(1, bpp) > len(buf):
        return (0, 0, 0)
    if stype == "ws2812_wwa" and bpp == 3:
        cw, ww, amb = buf[base_off], buf[base_off + 1], buf[base_off + 2]
        return (
            min(255, int(ww + cw * 0.84 + amb)),
            min(255, int(ww * 0.78 + cw * 0.91 + amb * 0.52)),
            min(255, int(ww * 0.43 + cw + amb * 0.05)),
        )
    r0 = buf[base_off]
    g0 = buf[base_off + 1] if bpp >= 2 else 0
    b0 = buf[base_off + 2] if bpp >= 3 else 0
    if bpp >= 5:
        ww, cw = buf[base_off + 3], buf[base_off + 4]
        return (
            min(255, int(r0 + ww + cw * 0.84)),
            min(255, int(g0 + ww * 0.78 + cw * 0.91)),
            min(255, int(b0 + ww * 0.43 + cw)),
        )
    if bpp == 4:
        w = buf[base_off + 3]
        return (
            min(255, int(r0 + w)),
            min(255, int(g0 + w * 0.88)),
            min(255, int(b0 + w * 0.68)),
        )
    return (r0, g0, b0)


def _pick_span_hex(
    buf: bytes,
    s_base: int,
    a: int,
    b: int,
    bpp: int,
    stype: str,
    min_peak: int = 20,
) -> Optional[str]:
    """Sample up to 7 evenly spaced pixels across [a, b) and return the brightest non-dark color."""
    span = b - a
    if span <= 0:
        return None
    if span <= 7:
        idxs = range(a, b)
    else:
        idxs = (a + (i * (span - 1)) // 6 for i in range(7))
    best_rgb = (0, 0, 0)
    best_score = -1
    best_peak = 0
    for idx in idxs:
        r, g, bl = _raw_pixel_rgb(buf, s_base + idx * bpp, bpp, stype)
        peak = max(r, g, bl)
        if peak < min_peak:
            continue
        chroma = peak - min(r, g, bl)
        score = peak * 2 + chroma
        if score > best_score:
            best_score = score
            best_peak = peak
            best_rgb = (r, g, bl)
    if best_peak < min_peak:
        return None
    return f"#{best_rgb[0]:02x}{best_rgb[1]:02x}{best_rgb[2]:02x}"


def sample_show_palette(
    fseq_path: str,
    show_id: str,
    controllers: List[ControllerConfig],
    plugin_lights: List[Any],
    sample_count: int = 24,
) -> Dict[str, Any]:
    """Sample real leaf-light colors across deterministic, stratified random timestamps of an `.fseq` file."""
    fname = os.path.basename(fseq_path)
    with FseqReader(fseq_path) as reader:
        frame_count = max(0, int(reader.header.frame_count))
        step_ms = max(1, int(reader.header.step_time_ms))
        duration_ms = frame_count * step_ms
        if frame_count == 0:
            return {
                "show_id": show_id,
                "fseq_file": fname,
                "duration_ms": 0,
                "timestamps_ms": [],
                "leaves": {},
            }

        def _stratified_frames(k: int, tag: str) -> List[int]:
            if frame_count <= k:
                return list(range(frame_count))
            digest = hashlib.sha256(
                f"{show_id}:{fname}:{frame_count}:{step_ms}:{tag}".encode("utf-8")
            ).digest()
            rng = random.Random(int.from_bytes(digest[:8], "big"))
            picked = set()
            for i in range(k):
                lo = (i * frame_count) // k
                hi = max(lo, ((i + 1) * frame_count) // k - 1)
                picked.add(rng.randint(lo, hi))
            return sorted(picked)

        # Precompute controller strip/zone geometry once
        ctrl_specs: List[Tuple[ControllerConfig, List[Tuple[str, int, int, int, int, str]]]] = []
        for ctrl in controllers:
            interleaved = ctrl.has_interleaved_shared_pins()
            wire_offsets = ctrl.strip_wire_offsets() if interleaved else None
            cursor = 0
            spans: List[Tuple[str, int, int, int, int, str]] = []
            for si, s in enumerate(ctrl.strips):
                if not s.enabled or s.count <= 0:
                    continue
                bpp = s.ddp_channels_per_led()
                stype = str(s.strip_type or "ws281x")
                s_base = (
                    int(wire_offsets[si])
                    if wire_offsets is not None
                    else (int(s.start_channel) if int(s.start_channel) >= 0 else cursor)
                )
                if s.zones:
                    for zi, z in enumerate(s.zones):
                        a = max(0, min(s.count - 1, int(z.start_led)))
                        b = max(a + 1, min(s.count, int(z.stop_led)))
                        spans.append((f"zone:{ctrl.id}:{si}:{zi}", s_base, a, b, bpp, stype))
                else:
                    spans.append((f"strip:{ctrl.id}:{si}", s_base, 0, s.count, bpp, stype))
                cursor = s_base + s.count * bpp
            if spans:
                ctrl_specs.append((ctrl, spans))

        def _sample_frame(frame_idx: int) -> Dict[str, str]:
            raw = reader.read_frame(frame_idx)
            if not raw:
                return {}
            snap: Dict[str, str] = {}
            for ctrl, spans in ctrl_specs:
                mapped = extract_controller_fseq_frame(ctrl, raw)
                if not mapped:
                    continue
                for leaf_id, s_base, a, b, bpp, stype in spans:
                    hx = _pick_span_hex(mapped, s_base, a, b, bpp, stype)
                    if hx is not None:
                        snap[leaf_id] = hx
            raw_len = len(raw)
            for pl in plugin_lights:
                bpp = max(1, int(getattr(pl, "fseq_bpp", 3) or 3))
                off = max(0, int(getattr(pl, "fseq_start_channel", 1) or 1) - 1)
                if off + bpp > raw_len:
                    continue
                r, g, bl = _raw_pixel_rgb(raw, off, bpp, "ws281x")
                if max(r, g, bl) >= 20:
                    snap[str(pl.id)] = f"#{r:02x}{g:02x}{bl:02x}"
            return snap

        frame_indices = _stratified_frames(sample_count, "v1")
        frame_snaps: Dict[int, Dict[str, str]] = {fi: _sample_frame(fi) for fi in frame_indices}
        lit_count = sum(1 for sn in frame_snaps.values() if sn)
        if lit_count < 4 and frame_count > sample_count:
            extra_indices = _stratified_frames(sample_count * 2, "v1_extra")
            for fi in extra_indices:
                if fi not in frame_snaps:
                    frame_snaps[fi] = _sample_frame(fi)
            frame_indices = sorted(frame_snaps.keys())

    timestamps_ms = [int(fi * step_ms) for fi in frame_indices]
    all_leaf_ids = sorted({lid for sn in frame_snaps.values() for lid in sn.keys()})
    leaves: Dict[str, List[Optional[str]]] = {
        lid: [frame_snaps[fi].get(lid) for fi in frame_indices] for lid in all_leaf_ids
    }
    return {
        "show_id": show_id,
        "fseq_file": fname,
        "duration_ms": duration_ms,
        "timestamps_ms": timestamps_ms,
        "leaves": leaves,
    }


class ShowPlayerMixin:
    """Mixin for `ShowEngine` driving synced `.fseq` shows and live xLights DDP Bridge."""

    def get_show_palette(self: ShowEngine, show_id: str, guest_mode: bool = False) -> Dict[str, Any]:
        """Return cached deterministic timestamped real leaf-light colors for a show."""
        with self._cfg_lock:
            cfg = self.config
            target = next((s for s in cfg.shows if s.id == show_id), None)
            controllers = list(cfg.controllers)
        if target is None or (guest_mode and target.private):
            raise KeyError(f"Show '{show_id}' not found")

        fseq_file = str(target.fseq_file or "")
        if not fseq_file:
            return {"show_id": target.id, "fseq_file": "", "duration_ms": 0, "timestamps_ms": [], "leaves": {}}
        fseq_path = os.path.join(self.fseq_dir, fseq_file)
        try:
            st = os.stat(fseq_path)
            if not os.path.isfile(fseq_path):
                raise FileNotFoundError(fseq_path)
        except OSError:
            return {
                "show_id": target.id,
                "fseq_file": fseq_file,
                "duration_ms": 0,
                "timestamps_ms": [],
                "leaves": {},
            }

        plugin_lights = self.get_plugin_show_layout_lights()
        layout_sig = tuple(
            (
                c.id,
                c.fseq_start_channel,
                tuple(
                    (
                        si,
                        s.enabled,
                        s.count,
                        s.strip_type,
                        s.start_channel,
                        s.fseq_start_channel,
                        s.fseq_mode,
                        s.pin,
                        tuple((z.start_led, z.stop_led) for z in s.zones),
                    )
                    for si, s in enumerate(c.strips)
                ),
            )
            for c in controllers
        )
        plugin_sig = tuple((pl.id, pl.fseq_start_channel, pl.fseq_bpp) for pl in plugin_lights)
        cache_key = (target.id, fseq_file, st.st_mtime_ns, st.st_size, layout_sig, plugin_sig)

        with self._show_palette_lock:
            cached = self._show_palette_cache.get(cache_key)
        if cached is None:
            try:
                cached = sample_show_palette(fseq_path, target.id, controllers, plugin_lights)
            except Exception as exc:
                logger.warning("Failed to sample palette for show '%s' (%s): %s", target.id, fseq_file, exc)
                cached = {
                    "show_id": target.id,
                    "fseq_file": fseq_file,
                    "duration_ms": 0,
                    "timestamps_ms": [],
                    "leaves": {},
                }
            else:
                with self._show_palette_lock:
                    # Drop older entries for the same show_id so cache stays compact
                    stale_keys = [k for k in self._show_palette_cache if k[0] == target.id]
                    for k in stale_keys:
                        self._show_palette_cache.pop(k, None)
                    while len(self._show_palette_cache) >= _SHOW_PALETTE_CACHE_MAX:
                        self._show_palette_cache.pop(next(iter(self._show_palette_cache)))
                    self._show_palette_cache[cache_key] = cached

        if guest_mode:
            inv_ids = self.get_invisible_member_ids(cfg)
            if inv_ids:
                return {
                    **cached,
                    "leaves": {k: v for k, v in cached["leaves"].items() if k not in inv_ids},
                }
        return cached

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
            prev_mode = self._mode

        max_led_off_ms, max_hue_off_ms, hue_native_fade, lit_led_tids = (
            self._compute_show_fade_out_plan()
            if prev_mode == "idle"
            else (0, 0, False, [])
        )
        need_pre_fade = (prev_mode == "idle") and (max_led_off_ms > 0 or max_hue_off_ms > 0)

        with self._state_lock:
            self._active_show = target.model_copy(deep=True)
            self._active_media = None
            self._active_media_token = 0
            self._loop_show = loop
            self._paused = False
            self._pending_seek = None
            self._mode = "show"
            self._calib_driver = None
            self._audio_calib_active = False
            self._audio_calib_driver_fn = None
            self._show_fade_out_active = need_pre_fade
            self._pending_show_fade_out = need_pre_fade
            self._show_stop_fade_active = False
            self._command_seq += 1
        start_media_token = self._claim_media_owner()
        if not target.media_file:
            self._stop_media_if_owner(start_media_token)
        self._wake_sleeping_relays_for_show()
        if need_pre_fade:
            # Arm Hue onset holdoff on lit LEDs so LEDs and Hue fade off in lockstep!
            if hue_native_fade and lit_led_tids:
                hold_off_ms = 0
                for plugin in self.plugins.active_plugins:
                    hold_off_ms = max(hold_off_ms, int(plugin.get_power_sync_holdoff_ms(False)))
                if hold_off_ms > 0:
                    self._arm_led_sync_plan(([], lit_led_tids, 0, hold_off_ms))
        else:
            for plugin in self.plugins.show_plugins:
                plugin.prepare_show()
        # Activate playback static-light policy and submit OFF targets BEFORE waking ShowEngine
        # so pre-show fade/show threads cannot race ahead with stale `_playback_static_active=False`.
        self._reconcile_playback_static_mode(restore=True)
        self._playback_wake.set()
        return target

    def stop_show(self: ShowEngine, restore_static_lights: bool = True) -> None:
        with self._state_lock:
            in_live_session = bool(self._show_session_active and self._mode == "show")
            self._mode = "idle"
            self._active_show = None
            self._active_media = None
            self._active_media_token = 0
            self._calib_driver = None
            self._audio_calib_active = False
            self._audio_calib_driver_fn = None
            self._paused = False
            self._show_pos_sec = 0.0
            self._show_duration_sec = 0.0
            self._media_synced = False
            self._show_fade_out_active = False
            self._pending_show_fade_out = False
            # If a live show session is running, defer static-light restore until the show fade-out finishes
            self._show_stop_fade_active = bool(in_live_session and restore_static_lights)
            self._command_seq += 1
        self._claim_media_owner()
        self._playback_wake.set()
        self.media.stop()
        self._reconcile_playback_static_mode(restore=restore_static_lights)

    def set_paused(self: ShowEngine, paused: bool) -> None:
        with self._state_lock:
            if self._mode == "show":
                self._paused = paused
                wake = True
            elif self._active_media is not None:
                self._active_media["paused"] = bool(paused)
                wake = False
            else:
                return
        if wake:
            self._playback_wake.set()
        self.media.pause(paused)

    def seek_show(self: ShowEngine, seconds: float) -> None:
        sec = max(0.0, float(seconds))
        standalone_seek: Optional[float] = None
        with self._state_lock:
            if self._mode == "show":
                self._pending_seek = sec
                self._playback_wake.set()
                return
            if self._active_media is not None:
                dur = float(self._active_media.get("duration_sec") or 0.0)
                clamped = min(dur, sec) if dur > 0 else sec
                self._active_media["position_sec"] = clamped
                standalone_seek = clamped
        if standalone_seek is not None:
            self.media.seek(standalone_seek)

    def _run_pre_show_idle_fade_out(self: ShowEngine, start_cmd_seq: int) -> bool:
        """Smoothly fade lit idle room lights to black using exact toggle `off_ms` before FSEQ frame 0.

        Returns True when fade-out completed (or was skipped by pause/seek) and show should start;
        returns False if the show was cancelled/stopped before starting.
        """
        max_led_off_ms, max_hue_off_ms, hue_native_fade, lit_led_tids = self._compute_show_fade_out_plan()
        if max_led_off_ms <= 0 and max_hue_off_ms <= 0:
            return True

        with self._cfg_lock:
            cfg = self.config
            all_controllers = [c for c in cfg.controllers if c.enabled and c.ip]
            global_eff = self._global_effect_from_cfg(cfg)
            group_map = self._build_group_effect_map(cfg.groups)
            group_tr_map = self._build_group_transition_map(cfg.groups)
            global_on_ms = int(cfg.power_on_ms)
            global_off_ms = int(cfg.power_off_ms)
            global_brightness = int(cfg.global_brightness)
            gamma = float(cfg.gamma)
            black_floor = float(cfg.black_floor)
            fps = self._compute_idle_fps(cfg, group_map=group_map, global_eff=global_eff)

        if global_brightness <= 0:
            return True

        # Ensure every lit strip/zone starts from its live level (1.0 if never stepped yet)
        for tid in lit_led_tids:
            with self._fader._lock:
                if f"pwr:{tid}" not in self._fader._power:
                    self._fader._power[f"pwr:{tid}"] = 1.0
                    self._fader._power_dir[f"pwr:{tid}"] = 1

        telem_map = getattr(self.controllers, "_telemetry", None) or {}
        max_wire_us = max(
            (estimate_controller_wire_time_us(c, telem_map.get(c.id)) for c in all_controllers),
            default=2000,
        )
        safe_hz = max(60, min(115, int(1_000_000 / (max_wire_us + 2500))))
        frame_gap_s = 1.0 / float(safe_hz)

        wire_lut = (
            build_brightness_gamma_lut(global_brightness, gamma, min_lit=black_floor)
            if (global_brightness < 255 or gamma > 1.01)
            else None
        )
        hue_p = self.plugins.get_active("hue")
        hue_dtls_fade = (
            (not hue_native_fade)
            and max_hue_off_ms > 0
            and hue_p is not None
            and getattr(hue_p.streamer, "mode", "") == "entertainment"
        )

        start_mono = time.monotonic()
        last_mono = start_mono
        hue_deadline_mono = start_mono + (max_hue_off_ms / 1000.0) if max_hue_off_ms > 0 else start_mono
        hard_deadline = start_mono + min(10.5, max(max_led_off_ms, max_hue_off_ms) / 1000.0 + 0.45)

        while not self._stop.is_set():
            with self._state_lock:
                if self._command_seq != start_cmd_seq or self._mode != "show":
                    return False
                if self._paused or self._pending_seek is not None:
                    break

            now_mono = time.monotonic()
            dt_sec = min(0.15, max(0.001, now_mono - last_mono))
            last_mono = now_mono

            any_fading = False
            any_lit = False
            frames: List[Tuple[ControllerConfig, bytes]] = []
            now_us = master_clock_us()
            t_sec = now_us / 1_000_000.0
            target_ms = (now_us // 1000) & 0xFFFFFFFF
            f_idx = self._idle_shimmer_frame
            self._idle_shimmer_frame = (f_idx + 1) & 0xFFFF
            current_tick = int(t_sec * fps)

            for ctrl in all_controllers:
                scale_map: Dict[str, float] = {}
                render_eff_map: Dict[str, Any] = {}
                for si, s in enumerate(ctrl.strips):
                    if not s.enabled or s.count <= 0:
                        continue
                    if s.zones:
                        for zi, z in enumerate(s.zones):
                            tid = f"zone:{ctrl.id}:{si}:{zi}"
                            target_bri = (z.brightness * s.brightness * ctrl.brightness) / (255.0 * 255.0)
                            lit, fading = self._step_single_target_fade(
                                tid=tid,
                                raw_power=False,
                                target_bri=target_bri,
                                own_effect=z.effect,
                                own_transition=z.transition,
                                dt_sec=dt_sec,
                                group_map=group_map,
                                global_eff=global_eff,
                                group_tr_map=group_tr_map,
                                global_on_ms=global_on_ms,
                                global_off_ms=global_off_ms,
                                now_mono=now_mono,
                                scale_map=scale_map,
                                render_eff_map=render_eff_map,
                            )
                            any_lit = any_lit or lit
                            any_fading = any_fading or fading
                    else:
                        tid = f"strip:{ctrl.id}:{si}"
                        target_bri = (s.brightness * ctrl.brightness) / 255.0
                        lit, fading = self._step_single_target_fade(
                            tid=tid,
                            raw_power=False,
                            target_bri=target_bri,
                            own_effect=s.effect,
                            own_transition=s.transition,
                            dt_sec=dt_sec,
                            group_map=group_map,
                            global_eff=global_eff,
                            group_tr_map=group_tr_map,
                            global_on_ms=global_on_ms,
                            global_off_ms=global_off_ms,
                            now_mono=now_mono,
                            scale_map=scale_map,
                            render_eff_map=render_eff_map,
                        )
                        any_lit = any_lit or lit
                        any_fading = any_fading or fading

                ctrl_render = self._apply_wb_preview_to_ctrl(ctrl)
                data = self._render_controller_idle_frame(
                    ctrl=ctrl_render,
                    t_sec=t_sec,
                    global_brightness=global_brightness,
                    gamma=gamma,
                    wire_lut=wire_lut,
                    shimmer_frame=f_idx,
                    current_tick=current_tick,
                    fps=fps,
                    group_map=group_map,
                    global_eff=global_eff,
                    scale_map=scale_map,
                    render_eff_map=render_eff_map,
                    ctrl_eff_fps=float(safe_hz),
                )
                if data:
                    frames.append((ctrl, data))

            if frames:
                with self._tx_lock:
                    if hasattr(self.streamer, "min_lit"):
                        self.streamer.min_lit = black_floor
                    self.streamer.send_paced_frames(
                        frames,
                        target_ms=target_ms,
                        brightness=255,
                        gamma=1.0,
                        pace_window_sec=0.0,
                        immediate=True,
                    )

            if hue_dtls_fade and hue_p is not None:
                frac = max(0.0, 1.0 - (now_mono - start_mono) / max(0.001, max_hue_off_ms / 1000.0))
                faded_gb = int(round(global_brightness * (frac ** IncandescentFader.OPTICAL_GAMMA)))
                hue_p.on_idle_tick(
                    cfg=cfg,
                    t_sec=t_sec,
                    target_us=now_us,
                    fps=fps,
                    interactive=True,
                    global_eff=global_eff,
                    group_map=group_map,
                    group_tr_map=group_tr_map,
                    global_brightness=faded_gb,
                    raw_global_brightness=faded_gb,
                    gamma=gamma,
                    is_fading=True,
                    global_on_ms=global_on_ms,
                    global_off_ms=global_off_ms,
                )

            if ((not any_fading and not any_lit) and now_mono >= hue_deadline_mono) or now_mono >= hard_deadline:
                break

            rem = frame_gap_s - (time.monotonic() - now_mono)
            if rem > 0.0005:
                self._playback_wake.wait(timeout=rem)
                self._playback_wake.clear()

        # Send 2 clean zero frames so ESP32 nodes latch pure black before FSEQ frame 0
        if all_controllers:
            zero_frames = [(c, bytes(c.total_channels())) for c in all_controllers if c.total_channels() > 0]
            if zero_frames:
                now_ms = (master_clock_us() // 1000) & 0xFFFFFFFF
                with self._tx_lock:
                    for _ in range(2):
                        self.streamer.send_paced_frames(
                            zero_frames,
                            target_ms=now_ms,
                            brightness=255,
                            gamma=1.0,
                            pace_window_sec=0.0,
                            immediate=True,
                        )

        # Restore fader power tracker to configured power state so FSEQ frame 0 plays at exact authored gain
        for ctrl in all_controllers:
            for si, s in enumerate(ctrl.strips):
                if not s.enabled or s.count <= 0:
                    continue
                if s.zones:
                    for zi, z in enumerate(s.zones):
                        self._fader.sync_power(
                            f"pwr:zone:{ctrl.id}:{si}:{zi}",
                            bool(ctrl.enabled and (not s.disabled) and (not z.disabled) and s.power and z.power),
                        )
                else:
                    self._fader.sync_power(
                        f"pwr:strip:{ctrl.id}:{si}",
                        bool(ctrl.enabled and (not s.disabled) and s.power),
                    )
        return True

    def _run_show_stop_fade_out(
        self: ShowEngine,
        last_raw_frame: bytes,
        base_gb: int,
        gamma: float,
    ) -> None:
        """Smoothly fade the last active show frame to black on manual Stop using exact toggle `off_ms`."""
        with self._cfg_lock:
            cfg = self.config
            controllers = [c for c in cfg.controllers if c.enabled and c.ip]
            group_tr_map = self._build_group_transition_map(cfg.groups)
            global_on_ms = int(cfg.power_on_ms)
            global_off_ms = int(cfg.power_off_ms)
            black_floor = float(cfg.black_floor)

        # Pre-extract per-controller raw bytes and per-strip/zone off_ms + target_bri
        ctrl_plans: List[Tuple[ControllerConfig, bytes, List[Tuple[str, float, float]]]] = []
        max_off_ms = 0
        for ctrl in controllers:
            mapped = extract_controller_fseq_frame(ctrl, last_raw_frame)
            if not mapped:
                continue
            entries: List[Tuple[str, float, float]] = []
            for si, s in enumerate(ctrl.strips):
                if not s.enabled or s.count <= 0:
                    continue
                if s.zones:
                    for zi, z in enumerate(s.zones):
                        tid = f"zone:{ctrl.id}:{si}:{zi}"
                        if not (ctrl.enabled and (not s.disabled) and (not z.disabled) and s.power and z.power):
                            entries.append((tid, 0.0, 0.0))
                            continue
                        _, off_ms = self._resolve_transition(
                            z.transition, tid, group_tr_map, global_on_ms, global_off_ms
                        )
                        tbri = (z.brightness * s.brightness * ctrl.brightness) / (255.0 * 255.0)
                        entries.append((tid, tbri, off_ms / 1000.0))
                        if off_ms > max_off_ms:
                            max_off_ms = off_ms
                else:
                    tid = f"strip:{ctrl.id}:{si}"
                    if not (ctrl.enabled and (not s.disabled) and s.power):
                        entries.append((tid, 0.0, 0.0))
                        continue
                    _, off_ms = self._resolve_transition(
                        s.transition, tid, group_tr_map, global_on_ms, global_off_ms
                    )
                    tbri = (s.brightness * ctrl.brightness) / 255.0
                    entries.append((tid, tbri, off_ms / 1000.0))
                    if off_ms > max_off_ms:
                        max_off_ms = off_ms
            ctrl_plans.append((ctrl, mapped, entries))

        hue_off_ms = global_off_ms
        hue_p = self.plugins.get_active("hue")
        if hue_p is not None and getattr(hue_p.config, "enabled", False):
            ent_chs = hue_p.config.entertainment_channels()
            if ent_chs:
                hue_off_ms = max(
                    self._resolve_transition(
                        ch.transition, f"hue:{ch.channel_id}", group_tr_map, global_on_ms, global_off_ms
                    )[1]
                    for ch in ent_chs
                )
                if hue_off_ms > max_off_ms:
                    max_off_ms = hue_off_ms

        if max_off_ms <= 0 or (not ctrl_plans and not self.plugins.show_plugins):
            self._invalidate_show_queue(
                bytes(len(last_raw_frame)),
                master_clock_us(),
                flush_hue=True,
                clear_targets=True,
            )
            return

        # Immediately flush queued future lookahead slots by latching `last_raw_frame`
        self._invalidate_show_queue(
            last_raw_frame,
            master_clock_us(),
            flush_hue=True,
            clear_targets=True,
        )

        telem_map = getattr(self.controllers, "_telemetry", None) or {}
        max_wire_us = max(
            (estimate_controller_wire_time_us(c, telem_map.get(c.id)) for c, _, _ in ctrl_plans),
            default=2000,
        )
        safe_hz = max(60, min(115, int(1_000_000 / (max_wire_us + 2500))))
        frame_gap_s = 1.0 / float(safe_hz)
        max_off_sec = max_off_ms / 1000.0
        hue_off_sec = max(0.001, hue_off_ms / 1000.0)
        start_mono = time.monotonic()

        while not self._stop.is_set():
            with self._state_lock:
                # Abort immediately if user starts another show or enters sequencer!
                if self._mode != "idle":
                    return
            now_mono = time.monotonic()
            elapsed = now_mono - start_mono
            now_us = master_clock_us()
            now_ms = (now_us // 1000) & 0xFFFFFFFF

            ctrl_frames: List[Tuple[ControllerConfig, bytes]] = []
            for ctrl, mapped, entries in ctrl_plans:
                s_map: Dict[str, float] = {}
                for tid, tbri, off_s in entries:
                    if tbri <= 0.0 or off_s <= 0.001 or elapsed >= off_s:
                        s_map[tid] = 0.0
                    else:
                        frac = max(0.0, 1.0 - elapsed / off_s)
                        s_map[tid] = tbri * (frac ** IncandescentFader.OPTICAL_GAMMA)
                ctrl_frames.append(
                    (
                        ctrl,
                        apply_strip_postprocess(
                            ctrl,
                            mapped,
                            scale_map=s_map,
                            min_lit=black_floor,
                            global_brightness=base_gb,
                            gamma=gamma,
                        ),
                    )
                )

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

            hue_frac = max(0.0, 1.0 - elapsed / hue_off_sec) if hue_off_ms > 0 else 0.0
            hue_gb = int(round(base_gb * (hue_frac ** IncandescentFader.OPTICAL_GAMMA)))
            for plugin in self.plugins.show_plugins:
                plugin.on_fseq_frame(
                    raw_frame=last_raw_frame,
                    target_us=int(now_us),
                    global_brightness=hue_gb,
                    gamma=gamma,
                    flush_immediate=True,
                )

            if elapsed >= max_off_sec:
                break

            rem = frame_gap_s - (time.monotonic() - now_mono)
            if rem > 0.0005:
                self._playback_wake.wait(timeout=rem)
                self._playback_wake.clear()

        # Latch clean final black frame on ESP32 & Hue
        self._invalidate_show_queue(
            bytes(len(last_raw_frame)),
            master_clock_us(),
            flush_hue=True,
            clear_targets=True,
        )

    def _run_show_session(self: ShowEngine, show: ShowItem, start_cmd_seq: int) -> None:
        fseq_path = os.path.join(self.fseq_dir, show.fseq_file)
        logger.info("Starting show '%s' (%s)", show.name, show.fseq_file)
        with self._state_lock:
            self._show_session_active = True
            do_pre_fade = bool(self._pending_show_fade_out)
            self._pending_show_fade_out = False

        if do_pre_fade:
            ok_to_start = self._run_pre_show_idle_fade_out(start_cmd_seq)
            with self._state_lock:
                self._show_fade_out_active = False
            if not ok_to_start:
                with self._state_lock:
                    was_deferred_stop = bool(self._show_stop_fade_active)
                    self._show_session_active = False
                    self._show_stop_fade_active = False
                    returning_idle = (self._mode == "idle") and (not self._stop.is_set())
                if returning_idle:
                    self._prepare_idle_fade_in()
                    if was_deferred_stop:
                        for plugin in self.plugins.active_plugins:
                            plugin.on_playback_static_state_changed(active=False)
                    self._reconcile_playback_static_mode(restore=True, force_notify=True)
                    self.sync_plugin_static_snapshots()
                return

        for plugin in self.plugins.show_plugins:
            plugin.prepare_show()

        try:
            reader = FseqReader(fseq_path)
        except Exception as exc:
            logger.error("Failed to open FSEQ '%s': %s", fseq_path, exc)
            with self._state_lock:
                self._show_session_active = False
                self._show_fade_out_active = False
                self._show_stop_fade_active = False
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
            self._show_sent_targets.clear()

        # Defer media launch by `init_lookahead_us` so frames 0..N prefill ESP32 jitter buffers
        # BEFORE t=0 and frame 0 latches in lockstep with media t=0.000s (zero skipped intro frames!).
        media_path: Optional[str] = None
        media_is_video = False
        if show.media_file:
            media_path = os.path.join(self.media_dir, show.media_file)
            media_is_video = (show.media_type == "video") or (
                show.media_type == "none" and detect_media_type(show.media_file) == "video"
            )
        media_lock = threading.Lock()
        media_active = False
        media_launched = False
        media_launch_gen = 0
        session_media_token = self._claim_media_owner()
        if not media_path:
            self._stop_media_if_owner(session_media_token)
        else:
            # Refresh PipeWire sink state once before playback and pre-wake suspended A2DP speakers
            self.audio.refresh_sinks(force=False)
            self.audio.wake_bluetooth_sink_if_needed()
        media_pending_seek: Optional[float] = None
        was_paused = False
        exited_naturally = False
        last_sent_raw_frame: Optional[bytes] = None
        last_sent_gb: int = 255
        last_sent_gamma: float = 1.0

        # Disable cyclic GC during active playback to eliminate pause spikes
        gc.collect()
        gc_was_enabled = gc.isenabled()
        gc.disable()

        try:
            with self._cfg_lock:
                init_global_av_ms = self.config.av_offset_ms
                init_lookahead_req = self.config.lookahead_ms
                init_ctrls = [c for c in self.config.controllers if c.enabled and c.ip]
                init_sink_led_ms, _ = (
                    self.audio.get_sync_offsets(self.config, is_video=media_is_video)
                    if media_path
                    else (0, 0)
                )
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
                init_total_av_offset_us=(init_global_av_ms + init_sink_led_ms + init_show_av_ms) * 1000,
            )
            last_media_poll = 0.0

            def _launch_media_if_needed(
                vol: int,
                audio_delay_ms: int,
                start_seek_sec: Optional[float] = None,
                start_paused: bool = False,
            ) -> None:
                """Launch HDMI/audio media asynchronously so slow player init never skips LED frames."""
                nonlocal media_active, media_launched, last_media_poll, media_pending_seek
                if not media_path:
                    return
                with media_lock:
                    if media_launched:
                        return
                    media_launched = True
                    launch_gen = media_launch_gen
                    launch_owner = session_media_token

                def _worker() -> None:
                    nonlocal media_active, last_media_poll, media_pending_seek
                    if not self._is_media_owner(launch_owner):
                        return
                    try:
                        ok = self._play_media_if_owner(
                            launch_owner,
                            media_path,
                            is_video=media_is_video,
                            volume=vol,
                            audio_delay_ms=audio_delay_ms,
                        )
                    except Exception as exc:
                        logger.warning("Async media launch failed: %s", exc)
                        ok = False
                    if not ok:
                        return

                    with self._state_lock:
                        still_valid = (
                            (not self._stop.is_set())
                            and self._command_seq == start_cmd_seq
                            and self._mode == "show"
                        )
                        cur_paused = self._paused
                    with media_lock:
                        same_gen = launch_gen == media_launch_gen
                        queued_seek = media_pending_seek
                        media_pending_seek = None

                    if not still_valid or not same_gen:
                        # ONLY stop media if this launch worker still owns `self.media`!
                        # If a newer show started while we were launching, NEVER stop the new show's media!
                        self._stop_media_if_owner(launch_owner)
                        return

                    if queued_seek is not None:
                        self._seek_media_if_owner(launch_owner, queued_seek)
                    elif start_seek_sec is not None and start_seek_sec > 0.05:
                        self._seek_media_if_owner(launch_owner, start_seek_sec)
                    elif not (cur_paused or start_paused):
                        # If HDMI/VLC took >150 ms to initialize while LEDs kept streaming smoothly,
                        # seek media directly to the live MEDIA timeline position (not shifted LED time!).
                        elapsed_pos = clock.current_media_position_sec(master_clock_us())
                        if elapsed_pos > 0.15:
                            self._seek_media_if_owner(launch_owner, elapsed_pos)
                    if cur_paused or start_paused:
                        self._pause_media_if_owner(launch_owner, True)

                    with media_lock:
                        if launch_gen == media_launch_gen and self._is_media_owner(launch_owner):
                            media_active = True
                            last_media_poll = 0.0

                threading.Thread(
                    target=_worker, name="TetraMediaLaunch", daemon=True
                ).start()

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
                    black_floor = float(cfg.black_floor)
                    req_lookahead_ms = cfg.lookahead_ms
                    global_av_offset_ms = cfg.av_offset_ms
                    media_audio_delay_ms = cfg.media_audio_delay_ms
                    volume = cfg.volume
                    sink_led_ms, sink_vlc_ms = (
                        self.audio.get_sync_offsets(cfg, is_video=media_is_video)
                        if media_path
                        else (0, 0)
                    )

                enabled_ctrls = [c for c in controllers if c.enabled]
                telem_map = getattr(self.controllers, "_telemetry", None) or {}
                lookahead_ms = self.scheduler.compute_show_lookahead_ms(
                    enabled_ctrls,
                    fps=reader.header.fps,
                    requested_lookahead_ms=req_lookahead_ms,
                    telemetry_map=telem_map,
                )
                total_av_offset_us = (global_av_offset_ms + sink_led_ms + active_show_av_ms) * 1000
                effective_vlc_audio_delay_ms = media_audio_delay_ms + sink_vlc_ms
                lookahead_us = lookahead_ms * 1000

                # Apply live global or per-show A/V offset slider adjustments immediately
                had_sent_before = clock.last_sent_frame >= 0
                prev_origin_us = clock.show_origin_us
                av_changed = clock.apply_av_offset(total_av_offset_us, now_us=now_us)
                if av_changed and had_sent_before and (not paused) and pending_seek is None and frame_count > 0:
                    # Flush any already-queued future frames so old and shifted timestamps never interleave.
                    cur_show_us = clock.current_show_us(now_us)
                    if cur_show_us < 0:
                        re_idx = 0
                        clock.last_sent_frame = -1
                        clock._prefilling = True
                        flush_raw = bytes(reader.header.channel_count)
                    else:
                        re_idx = min(frame_count - 1, max(0, int(cur_show_us // clock.frame_step_us)))
                        if clock.show_origin_us < prev_origin_us:
                            next_idx = min(
                                frame_count - 1,
                                max(0, int((cur_show_us + clock.frame_step_us - 1) // clock.frame_step_us)),
                            )
                            clock.last_sent_frame = next_idx - 1
                            clock._prefilling = True
                        try:
                            flush_raw = reader.read_frame(re_idx)
                        except Exception:
                            flush_raw = last_sent_raw_frame or bytes(reader.header.channel_count)
                    try:
                        last_sent_raw_frame = flush_raw
                        last_sent_gb = global_brightness
                        last_sent_gamma = gamma
                        self._invalidate_show_queue(
                            flush_raw,
                            now_us,
                            flush_hue=True,
                            clear_targets=True,
                            is_live_seek=True,
                            reader=reader,
                            seek_idx=re_idx,
                            frame_step_us=clock.frame_step_us,
                            frame_count=frame_count,
                        )
                    except Exception:
                        pass

                # Process manual seek BEFORE the pause branch so seeking while paused is NEVER discarded!
                if pending_seek is not None:
                    seek_sec, seek_idx = clock.apply_seek(
                        pending_seek, now_us=now_us, total_av_offset_us=total_av_offset_us, paused=paused
                    )
                    with media_lock:
                        last_media_poll = time.monotonic()
                        is_launched = media_launched
                        if media_launched and not media_active:
                            media_pending_seek = seek_sec
                    with self._state_lock:
                        self._show_pos_sec = seek_sec
                    if media_path and not is_launched:
                        _launch_media_if_needed(
                            volume, effective_vlc_audio_delay_ms, start_seek_sec=seek_sec, start_paused=paused
                        )
                    # Immediately latch seek frame. Firmware >= 1.6.1 flushes its jitter buffer
                    # natively on immediate DDP; only legacy < 1.6.1 nodes receive queued-slot
                    # compatibility overwrites (using advancing future frames during live seeks!).
                    try:
                        preview_raw = reader.read_frame(seek_idx)
                        last_sent_raw_frame = preview_raw
                        last_sent_gb = global_brightness
                        last_sent_gamma = gamma
                        self._invalidate_show_queue(
                            preview_raw,
                            now_us,
                            flush_hue=True,
                            is_live_seek=(not paused),
                            reader=reader,
                            seek_idx=seek_idx,
                            frame_step_us=clock.frame_step_us,
                            frame_count=frame_count,
                        )
                    except Exception:
                        pass

                # Handle pause cleanly without losing position (or pending seeks!)
                if paused:
                    if not was_paused and pending_seek is None and frame_count > 0:
                        cur_idx = min(
                            frame_count - 1,
                            max(0, int(max(0, clock.current_show_us(now_us)) // clock.frame_step_us)),
                        )
                        try:
                            freeze_raw = reader.read_frame(cur_idx)
                            last_sent_raw_frame = freeze_raw
                            last_sent_gb = global_brightness
                            last_sent_gamma = gamma
                            self._invalidate_show_queue(freeze_raw, now_us, flush_hue=True)
                        except Exception:
                            pass
                    was_paused = True
                    clock.on_pause(now_us)
                    self._playback_wake.wait(timeout=0.025)
                    self._playback_wake.clear()
                    continue
                else:
                    if was_paused:
                        was_paused = False
                        with self._state_lock:
                            self._show_sent_targets.clear()
                    clock.on_resume(now_us)

                # Launch deferred media right when frame 0's preroll reaches physical LED latch time
                with media_lock:
                    has_unlaunched_media = bool(media_path and not media_launched)
                if has_unlaunched_media and clock.should_launch_media(now_us):
                    _launch_media_if_needed(volume, effective_vlc_audio_delay_ms)
                    has_unlaunched_media = False

                with self._state_lock:
                    self._show_pos_sec = clock.current_position_sec(now_us)

                decision = clock.next_frame_decision(
                    now_us=now_us,
                    lookahead_us=lookahead_us,
                    has_unlaunched_media=has_unlaunched_media,
                )

                if decision.action == "complete":
                    if loop_enabled:
                        clock.reset_for_start(master_clock_us(), lookahead_us, total_av_offset_us)
                        with media_lock:
                            media_launch_gen += 1
                            media_launched = False
                            media_active = False
                            media_pending_seek = None
                        with self._state_lock:
                            self._show_sent_targets.clear()
                        if media_path:
                            self._stop_media_if_owner(session_media_token)
                            session_media_token = self._claim_media_owner()
                        continue
                    # Show completed cleanly after all frames physically played
                    exited_naturally = True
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
                is_boundary_frame = (send_idx == 0) or (send_idx >= frame_count - 1)
                with self._cfg_lock:
                    cfg = self.config
                    group_tr_map = self._build_group_transition_map(cfg.groups)
                    global_on_ms = int(cfg.power_on_ms)
                    global_off_ms = int(cfg.power_off_ms)
                for ctrl in controllers:
                    s_map, _, should_send, _ = self._step_controller_fades(
                        ctrl,
                        step_sec,
                        group_tr_map=group_tr_map,
                        global_on_ms=global_on_ms,
                        global_off_ms=global_off_ms,
                    )
                    if not should_send:
                        continue
                    if (
                        ctrl.enabled
                        and (not is_boundary_frame)
                        and not self.scheduler.should_emit_controller_frame(
                            ctrl, reader.header.fps, lookahead_ms, telemetry=telem_map.get(ctrl.id)
                        )
                    ):
                        continue
                    mapped = extract_controller_fseq_frame(ctrl, raw_frame)
                    if mapped:
                        ctrl_frames.append(
                            (
                                ctrl,
                                apply_strip_postprocess(
                                    ctrl,
                                    mapped,
                                    scale_map=s_map,
                                    min_lit=black_floor,
                                    global_brightness=smooth_show_bri,
                                    gamma=gamma,
                                ),
                            )
                        )

                pace_win = self.scheduler.compute_pace_window_sec(step_sec)
                with self._tx_lock:
                    if hasattr(self.streamer, "min_lit"):
                        self.streamer.min_lit = black_floor
                    self.streamer.send_paced_frames(
                        ctrl_frames,
                        target_ms=frame_target_ms,
                        brightness=255,
                        gamma=1.0,
                        pace_window_sec=pace_win,
                    )
                with self._state_lock:
                    self._show_sent_targets.append(frame_target_ms)
                for plugin in self.plugins.show_plugins:
                    plugin.on_fseq_frame(
                        raw_frame=raw_frame,
                        target_us=frame_target_pi_us,
                        global_brightness=smooth_show_bri,
                        gamma=gamma,
                    )
                clock.mark_frame_sent(send_idx)
                last_sent_raw_frame = raw_frame
                last_sent_gb = smooth_show_bri
                last_sent_gamma = gamma

                # Smooth, rate-limited media clock PLL (polled right AFTER sending a frame).
                poll_interval = clock.poll_interval_sec()
                with media_lock:
                    poll_due = media_active and (time.monotonic() - last_media_poll >= poll_interval)
                if poll_due:
                    with media_lock:
                        last_media_poll = time.monotonic()
                    mpos = self.media.get_position_sec()
                    if mpos is not None:
                        pll_now_us = master_clock_us()
                        pll_delta_us = clock.apply_media_pll(mpos, pll_now_us, total_av_offset_us)
                        if abs(pll_delta_us) >= max(50_000, clock.frame_step_us * 2) and frame_count > 0:
                            try:
                                cur_show_us = clock.current_show_us(pll_now_us)
                                if cur_show_us >= 0:
                                    re_idx = min(frame_count - 1, max(0, int(cur_show_us // clock.frame_step_us)))
                                    if pll_delta_us < 0:
                                        next_idx = min(
                                            frame_count - 1,
                                            max(0, int((cur_show_us + clock.frame_step_us - 1) // clock.frame_step_us)),
                                        )
                                        clock.last_sent_frame = next_idx - 1
                                        clock._prefilling = True
                                    flush_raw = reader.read_frame(re_idx)
                                    self._invalidate_show_queue(
                                        flush_raw,
                                        pll_now_us,
                                        flush_hue=True,
                                        clear_targets=True,
                                        is_live_seek=True,
                                        reader=reader,
                                        seek_idx=re_idx,
                                        frame_step_us=clock.frame_step_us,
                                        frame_count=frame_count,
                                    )
                            except Exception:
                                pass
                        with self._state_lock:
                            self._media_synced = True
                    elif not self.media.is_running():
                        with media_lock:
                            media_active = False

        finally:
            with media_lock:
                media_launch_gen += 1
                media_active = False
            self._stop_media_if_owner(session_media_token)
            if not exited_naturally:
                try:
                    with self._state_lock:
                        has_queued = bool(self._show_sent_targets)
                        returning_to_idle = (self._mode == "idle") and (not self._stop.is_set())
                    fade_raw = last_sent_raw_frame
                    if returning_to_idle and (not was_paused) and frame_count > 0:
                        try:
                            vis_show_us = clock.current_show_us(master_clock_us())
                            if vis_show_us < 0:
                                fade_raw = None
                            else:
                                vis_idx = min(frame_count - 1, max(0, int(vis_show_us // clock.frame_step_us)))
                                fade_raw = reader.read_frame(vis_idx)
                        except Exception:
                            pass
                    if returning_to_idle and fade_raw is not None and any(fade_raw):
                        self._run_show_stop_fade_out(fade_raw, last_sent_gb, last_sent_gamma)
                    elif has_queued:
                        self._invalidate_show_queue(
                            bytes(reader.header.channel_count),
                            master_clock_us(),
                            flush_hue=True,
                            clear_targets=True,
                        )
                except Exception:
                    pass
            with self._state_lock:
                was_deferred_stop = bool(self._show_stop_fade_active)
                self._show_sent_targets.clear()
                self._show_fade_out_active = False
                self._show_stop_fade_active = False
                self._show_session_active = False
            reader.close()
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
                returning_idle = (self._mode == "idle") and (not self._stop.is_set())
            if returning_idle:
                self._prepare_idle_fade_in()
                if was_deferred_stop:
                    for plugin in self.plugins.active_plugins:
                        plugin.on_playback_static_state_changed(active=False)
                self._reconcile_playback_static_mode(restore=True, force_notify=True)
                self.sync_plugin_static_snapshots()
            else:
                self._reconcile_playback_static_mode(restore=True)
            logger.info("Show '%s' finished; returning to idle mode (%s)", show.name, self.config.idle_mode)

    def _invalidate_show_queue(
        self: ShowEngine,
        raw_frame: bytes,
        now_us: int,
        flush_hue: bool = True,
        clear_targets: bool = False,
        is_live_seek: bool = False,
        reader: Optional[FseqReader] = None,
        seek_idx: int = 0,
        frame_step_us: int = 0,
        frame_count: int = 0,
    ) -> None:
        """Immediately latch `raw_frame` and flush queued ESP32 lookahead frames cleanly.

        - TetraNode firmware >= 1.6.1 automatically flushes all queued jitter-buffer slots on
          immediate DDP, so NO compatibility retransmits are sent (eliminating live-seek oscillation!).
        - Legacy firmware < 1.6.1 receives in-place overwrites for still-future queued timestamps,
          using advancing future frames during live seeks and the frozen frame during pause/stop.
        """
        now_ms = (int(now_us) // 1000) & 0xFFFFFFFF
        with self._state_lock:
            sent_targets = list(self._show_sent_targets)
            future_ts = self.scheduler.collect_live_future_targets(sent_targets, now_ms)
            self._show_sent_targets.clear()
            if not clear_targets and future_ts:
                self._show_sent_targets.extend(future_ts)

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
        legacy_ctrls: List[Tuple[ControllerConfig, bytes]] = []
        for ctrl in controllers:
            mapped = extract_controller_fseq_frame(ctrl, raw_frame)
            if mapped:
                processed = apply_strip_postprocess(
                    ctrl,
                    mapped,
                    min_lit=black_floor,
                    global_brightness=global_brightness,
                    gamma=gamma,
                )
                ctrl_frames.append((ctrl, processed))
                if not self._ctrl_supports_imm_flush(ctrl, telem_map):
                    legacy_ctrls.append((ctrl, processed))

        # 1. Immediate DDP frame (latches instantly AND flushes firmware jitter buffer on v1.6.1+)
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
                target_us=int(now_us),
                global_brightness=global_brightness,
                gamma=gamma,
                flush_immediate=flush_hue,
            )

        # 2. Legacy v1.6.0-only fallback: overwrite still-future queued timestamps in-place.
        #    During a live seek, send each timestamp's actual future frame (not frame `seek_idx`!)
        #    so legacy nodes advance smoothly without backward oscillation.
        if legacy_ctrls and future_ts:
            with self._tx_lock:
                for ts in future_ts:
                    if is_live_seek and reader is not None and frame_step_us > 0 and frame_count > 0:
                        delta_ms = ((int(ts) - int(now_ms) + 0x80000000) & 0xFFFFFFFF) - 0x80000000
                        offset_frames = max(0, int(round((delta_ms * 1000.0) / float(frame_step_us))))
                        fut_idx = min(frame_count - 1, max(0, int(seek_idx) + offset_frames))
                        try:
                            fut_raw = reader.read_frame(fut_idx)
                        except Exception:
                            fut_raw = raw_frame
                        ts_frames: List[Tuple[ControllerConfig, bytes]] = []
                        for ctrl, _ in legacy_ctrls:
                            m_f = extract_controller_fseq_frame(ctrl, fut_raw)
                            if m_f:
                                ts_frames.append(
                                    (
                                        ctrl,
                                        apply_strip_postprocess(
                                            ctrl,
                                            m_f,
                                            min_lit=black_floor,
                                            global_brightness=global_brightness,
                                            gamma=gamma,
                                        ),
                                    )
                                )
                    else:
                        ts_frames = legacy_ctrls
                    if ts_frames:
                        self.streamer.send_paced_frames(
                            ts_frames,
                            target_ms=ts,
                            brightness=255,
                            gamma=1.0,
                            pace_window_sec=0.0,
                            immediate=False,
                        )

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
            black_floor = float(cfg.black_floor)

        for plugin in self.plugins.show_plugins:
            plugin.prepare_show()

        target_ms = (target_us // 1000) & 0xFFFFFFFF
        ctrl_frames: List[Tuple[ControllerConfig, bytes]] = []
        for ctrl in controllers:
            mapped = extract_controller_fseq_frame(ctrl, raw_frame)
            if mapped:
                ctrl_frames.append(
                    (
                        ctrl,
                        apply_strip_postprocess(
                            ctrl,
                            mapped,
                            min_lit=black_floor,
                            global_brightness=global_brightness,
                            gamma=gamma,
                        ),
                    )
                )

        if ctrl_frames:
            with self._tx_lock:
                if hasattr(self.streamer, "min_lit"):
                    self.streamer.min_lit = black_floor
                self.streamer.send_paced_frames(
                    ctrl_frames,
                    target_ms=target_ms,
                    brightness=255,
                    gamma=1.0,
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
            pm = self.plugins.playback_modes.get(self._mode)
            if pm is not None and pm.is_live_output_active():
                return

        with self._cfg_lock:
            cfg = self.config
            controllers = [c for c in cfg.controllers if c.enabled and c.ip]
            global_brightness = cfg.global_brightness
            gamma = cfg.gamma
            black_floor = float(cfg.black_floor)
            lookahead_ms = cfg.lookahead_ms

        for plugin in self.plugins.show_plugins:
            if plugin.has_active_show_lights():
                plugin.prepare_show()
        if cfg.show_static_lights_apply_bridge and not self._playback_static_active:
            self._enter_playback_static_mode(source="bridge")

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
                ctrl_frames.append(
                    (
                        ctrl,
                        apply_strip_postprocess(
                            ctrl,
                            mapped,
                            min_lit=black_floor,
                            global_brightness=global_brightness,
                            gamma=gamma,
                        ),
                    )
                )

        if ctrl_frames:
            with self._tx_lock:
                if hasattr(self.streamer, "min_lit"):
                    self.streamer.min_lit = black_floor
                self.streamer.send_paced_frames(
                    ctrl_frames,
                    target_ms=target_ms,
                    brightness=255,
                    gamma=1.0,
                    pace_window_sec=0.004,
                )

        for plugin in self.plugins.show_plugins:
            plugin.on_fseq_frame(
                raw_frame=raw_frame,
                target_us=target_us,
                global_brightness=global_brightness,
                gamma=gamma,
            )
