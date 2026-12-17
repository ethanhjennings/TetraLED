"""Shared hardware-capacity-aware frame scheduler for Idle, Show, Sequencer, and DDP Bridge modes.

Unifies:
- ESP32 jitter-buffer capacity estimation (`73728 // channels`, clamped 8..64) & live telemetry override
- Fleet-safe lookahead bounding across buffer capacity, target FPS, wire transmission time, & plugin lead
- Zero-drift rational timestamp grids (epoch-aligned integer FPS and exact 128/256 Hz grids)
- Live future-target collection for glitch-free interactive drag / pause-freeze overwrites
- Sub-millisecond wakeup-aware frame pacing
"""

from __future__ import annotations

import math
import threading
import time
from typing import Any, Deque, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from ..models import ControllerConfig
from ..time_sync import master_clock_us


def estimate_controller_buf_cap(ctrl: ControllerConfig) -> int:
    """Match TetraNode ESP32 `DdpReceiver::reconfigure` slot allocation (`73728 / ch`, clamped 8..64)."""
    ch = max(64, min(6144, int(ctrl.total_channels() or 64)))
    return max(8, min(64, 73728 // ch))


def estimate_controller_wire_time_us(ctrl: ControllerConfig, telemetry: Optional[Any] = None) -> int:
    """Return controller RMT LED wire transmission time (us) using live telemetry when available."""
    if telemetry is not None:
        live_rmt = int(getattr(telemetry, "rmt_duration_us", 0) or 0)
        live_wire = int(getattr(telemetry, "wire_time_us", 0) or 0)
        measured = max(live_rmt, live_wire)
        if measured > 0:
            return measured
    return int(ctrl.estimated_wire_time_us())


def max_controller_fps(ctrl: ControllerConfig, telemetry: Optional[Any] = None) -> float:
    """Return maximum sustainable hardware refresh rate (Hz) bounded by RMT wire time + latch."""
    wire_us = max(250, estimate_controller_wire_time_us(ctrl, telemetry=telemetry))
    return 1_000_000.0 / float(wire_us + 400)


def compute_controller_schedule_limits(
    ctrl: ControllerConfig,
    target_fps: float,
    lookahead_ms: int,
    telemetry: Optional[Any] = None,
) -> Dict[str, Any]:
    """Evaluate buffer capacity, physical RMT wire time, and jitter lookahead together for `ctrl`.

    Returns effective sustainable FPS and the exact limiting factor (`none`, `wire_time`, or `buf_cap`).
    """
    req_fps = max(1.0, float(target_fps))
    la_ms = max(20, int(lookahead_ms))
    wire_us = max(250, estimate_controller_wire_time_us(ctrl, telemetry=telemetry))
    wire_fps_cap = 1_000_000.0 / float(wire_us + 400)

    est_cap = estimate_controller_buf_cap(ctrl)
    if telemetry is not None and int(getattr(telemetry, "buf_cap", 0) or 0) >= 8:
        buf_cap = min(int(telemetry.buf_cap), 64)
    else:
        buf_cap = est_cap
    safe_slots = max(3, int((buf_cap - 2) * 0.85))
    buf_fps_cap = (safe_slots * 1000.0) / float(la_ms)

    cap_fps = min(wire_fps_cap, buf_fps_cap)
    effective_fps = min(req_fps, cap_fps)
    limited = effective_fps < req_fps * 0.98
    limiting_factor = "none"
    if limited:
        limiting_factor = "wire_time" if wire_fps_cap <= buf_fps_cap else "buf_cap"

    return {
        "controller_id": ctrl.id,
        "name": ctrl.name,
        "target_fps": round(req_fps, 2),
        "effective_fps": round(effective_fps, 2),
        "wire_fps_cap": round(wire_fps_cap, 2),
        "buf_fps_cap": round(buf_fps_cap, 2),
        "buf_cap": buf_cap,
        "safe_slots": safe_slots,
        "wire_time_us": wire_us,
        "lookahead_ms": la_ms,
        "limited": limited,
        "limiting_factor": limiting_factor,
    }


def compute_controller_effective_fps(
    ctrl: ControllerConfig,
    target_fps: float,
    lookahead_ms: int,
    telemetry: Optional[Any] = None,
) -> float:
    """Return sustainable per-controller FPS bounded by both RMT wire duration and jitter buffer slots."""
    return float(
        compute_controller_schedule_limits(
            ctrl, target_fps=target_fps, lookahead_ms=lookahead_ms, telemetry=telemetry
        )["effective_fps"]
    )


class FrameScheduler:
    """Common capacity-aware timing & pacing engine shared by all TetraManager playback modes."""

    def __init__(self) -> None:
        self._idle_next_target_us: int = 0
        self._idle_last_fps: int = 0
        self._idle_tick_256: int = 0
        self._idle_256_origin_us: int = 0
        self._ctrl_rate_accum: Dict[str, float] = {}
        self._ctrl_rate_limits: Dict[str, Dict[str, Any]] = {}
        self._ctrl_next_target_us: Dict[str, int] = {}
        self._ctrl_last_period_us: Dict[str, int] = {}

    def next_controller_ambient_target(
        self,
        ctrl: ControllerConfig,
        target_fps: float,
        lookahead_ms: int,
        global_target_us: int,
        telemetry: Optional[Any] = None,
    ) -> Optional[Tuple[int, int, float]]:
        """Return `(ctrl_target_us, ctrl_target_ms_u32, ctrl_effective_fps)` or `None` if not due yet.

        - Uncapped controllers emit directly on `global_target_us` with zero overhead.
        - Wire- or buffer-limited controllers (e.g., 6.9 ms wall strips during a 200 Hz stream)
          run on their own rock-steady evenly-spaced timestamp grid phase-locked to the Pi master
          clock — completely eliminating 3:2 pulldown motion judder and RMT wire collisions while
          staying spatially synchronized with faster strips!
        """
        lim = compute_controller_schedule_limits(
            ctrl, target_fps=target_fps, lookahead_ms=lookahead_ms, telemetry=telemetry
        )
        if not lim["limited"]:
            self._ctrl_rate_limits.pop(ctrl.id, None)
            self._ctrl_rate_accum.pop(ctrl.id, None)
            self._ctrl_next_target_us.pop(ctrl.id, None)
            self._ctrl_last_period_us.pop(ctrl.id, None)
            return (
                int(global_target_us),
                (int(global_target_us) // 1000) & 0xFFFFFFFF,
                float(target_fps),
            )

        self._ctrl_rate_limits[ctrl.id] = lim
        eff_fps = max(1.0, float(lim["effective_fps"]))
        period_us = max(1_000, int(round(1_000_000.0 / eff_fps)))
        nxt = self._ctrl_next_target_us.get(ctrl.id, 0)
        prev_period = self._ctrl_last_period_us.get(ctrl.id, 0)
        resnap_us = max(80_000, period_us * 3)

        if (
            nxt <= 0
            or abs(prev_period - period_us) > max(200, period_us // 40)
            or abs(nxt - int(global_target_us)) > resnap_us
        ):
            nxt = int(global_target_us)
            self._ctrl_last_period_us[ctrl.id] = period_us

        if nxt > int(global_target_us):
            self._ctrl_next_target_us[ctrl.id] = nxt
            return None

        emit_us = nxt
        nxt += period_us
        while nxt < int(global_target_us) - period_us:
            nxt += period_us
        self._ctrl_next_target_us[ctrl.id] = nxt
        return (emit_us, (emit_us // 1000) & 0xFFFFFFFF, eff_fps)

    def should_emit_controller_frame(
        self,
        ctrl: ControllerConfig,
        target_fps: float,
        lookahead_ms: int,
        telemetry: Optional[Any] = None,
    ) -> bool:
        """Return True if `ctrl` should receive this tick without exceeding its wire or buffer limit.

        Uncapped controllers return True immediately; hardware-capped controllers are smoothly
        decimated via a phase accumulator and recorded in `get_rate_limited_controllers()`.
        """
        lim = compute_controller_schedule_limits(
            ctrl, target_fps=target_fps, lookahead_ms=lookahead_ms, telemetry=telemetry
        )
        if not lim["limited"]:
            self._ctrl_rate_limits.pop(ctrl.id, None)
            self._ctrl_rate_accum.pop(ctrl.id, None)
            return True

        self._ctrl_rate_limits[ctrl.id] = lim
        ratio = max(0.05, min(1.0, float(lim["effective_fps"]) / max(1.0, float(target_fps))))
        # Start accumulator at 1.0 - ratio so the very first frame for this node always emits
        acc = self._ctrl_rate_accum.get(ctrl.id, 1.0 - ratio) + ratio
        if acc >= 1.0 - 1e-9:
            self._ctrl_rate_accum[ctrl.id] = acc - 1.0
            return True
        self._ctrl_rate_accum[ctrl.id] = acc
        return False

    def get_rate_limited_controllers(self) -> Dict[str, Dict[str, Any]]:
        """Return active per-controller hardware FPS limitation diagnostics."""
        return {cid: dict(info) for cid, info in self._ctrl_rate_limits.items()}

    @property
    def next_idle_target_us(self) -> int:
        return self._idle_next_target_us

    @property
    def idle_tick(self) -> int:
        return self._idle_tick_256

    def reset_idle_grid(self) -> None:
        self._idle_next_target_us = 0
        self._ctrl_next_target_us.clear()
        self._ctrl_last_period_us.clear()

    @staticmethod
    def estimate_controller_buf_cap(ctrl: ControllerConfig) -> int:
        return estimate_controller_buf_cap(ctrl)

    @staticmethod
    def compute_wire_floor_ms(
        controllers: Sequence[ControllerConfig],
        telemetry_map: Optional[Mapping[str, Any]] = None,
    ) -> int:
        """Minimum lead time (ms) needed so frames arrive before RMT transmission + Wi-Fi jitter."""
        max_wire_us = 0
        tmap = telemetry_map or {}
        for ctrl in controllers:
            if not ctrl.enabled:
                continue
            w_us = estimate_controller_wire_time_us(ctrl, telemetry=tmap.get(ctrl.id))
            if w_us > max_wire_us:
                max_wire_us = w_us
        return max(20, int(math.ceil(max_wire_us / 1000.0)) + 10)

    def compute_safe_lookahead_ms(
        self,
        controllers: Sequence[ControllerConfig],
        fps: float,
        requested_lookahead_ms: int,
        telemetry_map: Optional[Mapping[str, Any]] = None,
        decimate_to_wire: bool = False,
    ) -> int:
        """Compute fleet-safe lookahead (ms) bounded by every controller's real `buf_cap`, FPS & wire time."""
        eff_fps = max(1.0, float(fps))
        step_ms = 1000.0 / eff_fps
        req = max(20, int(requested_lookahead_ms))
        if not controllers:
            return min(req, max(45, int(46.0 * step_ms)))

        tmap = telemetry_map or {}
        fleet_max_ms = req
        for ctrl in controllers:
            if not ctrl.enabled:
                continue
            est_cap = estimate_controller_buf_cap(ctrl)
            t = tmap.get(ctrl.id)
            if t is not None and int(getattr(t, "buf_cap", 0)) >= 8:
                cap = min(int(t.buf_cap), 64)
            else:
                cap = est_cap
            # Reserve 2 slots + 15% jitter headroom so ESP32 ring buffers NEVER overflow
            safe_slots = max(3, int((cap - 2) * 0.85))
            if decimate_to_wire:
                emit_fps = min(eff_fps, max_controller_fps(ctrl, telemetry=t))
                ctrl_step_ms = 1000.0 / max(1.0, emit_fps)
            else:
                ctrl_step_ms = step_ms
            ctrl_max_ms = int(safe_slots * ctrl_step_ms)
            if ctrl_max_ms < fleet_max_ms:
                fleet_max_ms = ctrl_max_ms

        return max(20, min(req, fleet_max_ms))

    def compute_ambient_lookahead_ms(
        self,
        controllers: Sequence[ControllerConfig],
        fps: float,
        requested_lookahead_ms: int,
        is_sync_test: bool,
        show_plugins: Sequence[Any],
        telemetry_map: Optional[Mapping[str, Any]] = None,
    ) -> int:
        max_safe = self.compute_safe_lookahead_ms(
            controllers, fps=fps, requested_lookahead_ms=requested_lookahead_ms, telemetry_map=telemetry_map
        )
        if is_sync_test:
            return max_safe
        plugin_lead = 0
        for sp in show_plugins:
            pl = int(sp.get_show_lead_ms())
            if pl > plugin_lead:
                plugin_lead = pl
        # Keep >=35 ms producer buffer margin above the plugin pre-fire lead (e.g. Hue latency_offset_ms)
        # so HueEntertainmentStreamer._queue never runs dry between ShowEngine ticks.
        ambient_cap = max(55, min(125, plugin_lead + 35)) if plugin_lead > 0 else 55
        return min(max_safe, ambient_cap)

    def compute_sequencer_lookahead_ms(
        self,
        controllers: Sequence[ControllerConfig],
        fps: float,
        requested_lookahead_ms: int,
        show_plugins: Sequence[Any],
        telemetry_map: Optional[Mapping[str, Any]] = None,
    ) -> int:
        max_safe = self.compute_safe_lookahead_ms(
            controllers, fps=fps, requested_lookahead_ms=requested_lookahead_ms, telemetry_map=telemetry_map
        )
        plugin_lead = max(
            (int(p.get_show_lead_ms()) for p in show_plugins if p.has_active_show_lights()),
            default=0,
        )
        plugin_needs = max(65, min(125, plugin_lead + 35)) if plugin_lead > 0 else 65
        return min(max_safe, plugin_needs)

    def compute_show_lookahead_ms(
        self,
        controllers: Sequence[ControllerConfig],
        fps: float,
        requested_lookahead_ms: int,
        telemetry_map: Optional[Mapping[str, Any]] = None,
    ) -> int:
        req = max(20, int(requested_lookahead_ms))
        safe = self.compute_safe_lookahead_ms(
            controllers,
            fps=fps,
            requested_lookahead_ms=req,
            telemetry_map=telemetry_map,
            decimate_to_wire=True,
        )
        wire_floor = self.compute_wire_floor_ms(controllers, telemetry_map=telemetry_map)
        return max(safe, min(req, wire_floor))

    def compute_bridge_lookahead_ms(
        self,
        controllers: Sequence[ControllerConfig],
        requested_lookahead_ms: int,
        show_plugins: Sequence[Any],
        fps: float = 40.0,
        telemetry_map: Optional[Mapping[str, Any]] = None,
    ) -> int:
        max_safe = self.compute_safe_lookahead_ms(
            controllers, fps=fps, requested_lookahead_ms=requested_lookahead_ms, telemetry_map=telemetry_map
        )
        max_plugin_lead = 0
        for plugin in show_plugins:
            if plugin.has_active_show_lights():
                lead = int(plugin.get_show_lead_ms())
                if lead > max_plugin_lead:
                    max_plugin_lead = lead
        return min(max_safe, max(80, max_plugin_lead + 35))

    def advance_idle_grid(
        self,
        now_us: int,
        fps: int,
        lookahead_us: int,
        interactive: bool,
    ) -> Tuple[int, int, int]:
        """Advance the idle timestamp grid and return `(target_us, target_ms_u32, current_tick)`."""
        frame_period_us = 1_000_000 // max(1, int(fps))
        if interactive:
            # Zero-lookahead immediate mode during active slider dragging:
            # ESP32 latches immediate frames in ~2-4 ms; force resnap once drag finishes.
            self._idle_next_target_us = 0
            target_us = now_us
            current_tick = self._idle_tick_256
            self._idle_tick_256 += 1
        else:
            # Maintain an exact fixed-cadence target timestamp grid (zero drift/jitter, exact rational grid)
            resnap_threshold_us = max(80_000, frame_period_us * 2)
            if (
                self._idle_next_target_us == 0
                or self._idle_last_fps != fps
                or abs((self._idle_next_target_us - now_us) - lookahead_us) > resnap_threshold_us
            ):
                if fps in (128, 256):
                    self._idle_256_origin_us = now_us + lookahead_us
                    self._idle_tick_256 = 0
                    self._idle_next_target_us = self._idle_256_origin_us
                else:
                    # Epoch-aligned rational grid rounded to nearest us so t_sec * fps stays within +-0.0001
                    base_us = now_us + lookahead_us
                    self._idle_256_origin_us = 0
                    self._idle_tick_256 = (base_us * fps + 500_000) // 1_000_000
                    self._idle_next_target_us = (self._idle_tick_256 * 1_000_000 + (fps // 2)) // fps
                self._idle_last_fps = fps

            target_us = self._idle_next_target_us
            current_tick = self._idle_tick_256
            if fps == 256:
                self._idle_tick_256 += 1
                self._idle_next_target_us = self._idle_256_origin_us + (self._idle_tick_256 * 1_000_000) // 256
            elif fps == 128:
                self._idle_tick_256 += 2
                self._idle_next_target_us = self._idle_256_origin_us + (self._idle_tick_256 * 1_000_000) // 256
            else:
                self._idle_tick_256 += 1
                self._idle_next_target_us = (self._idle_tick_256 * 1_000_000 + (fps // 2)) // fps

        target_ms = (target_us // 1000) & 0xFFFFFFFF
        return target_us, target_ms, current_tick

    @staticmethod
    def compute_pace_window_sec(step_sec: float, immediate: bool = False) -> float:
        if immediate:
            return 0.0
        s = max(0.0, float(step_sec))
        # At >= 150 Hz (step <= 6.7 ms), keep packet pacing compact so the Pi finishes all
        # encrypted controller sends comfortably inside each 5 ms frame budget!
        return min(s * 0.30, 0.0012) if s <= 0.007 else min(s * 0.45, 0.005)

    @staticmethod
    def collect_live_future_targets(
        sent_targets: Iterable[int],
        now_ms_u32: int,
        min_delta_ms: int = -15,
        max_delta_ms: int = 400,
    ) -> List[int]:
        """Filter wrap-safe uint32 timestamps still queued in ESP32 jitter buffers."""
        live: List[int] = []
        seen: set[int] = set()
        now_u32 = int(now_ms_u32) & 0xFFFFFFFF
        for ts in sent_targets:
            u32 = int(ts) & 0xFFFFFFFF
            if u32 in seen:
                continue
            delta = ((u32 - now_u32 + 0x80000000) & 0xFFFFFFFF) - 0x80000000
            if min_delta_ms <= delta <= max_delta_ms:
                seen.add(u32)
                live.append(u32)
        return live

    @staticmethod
    def wait_until_us(
        target_send_us: int,
        stop_event: threading.Event,
        wake_event: Optional[threading.Event] = None,
    ) -> bool:
        """Sleep precisely until `target_send_us` on `master_clock_us()`.

        Returns True if woken early by `wake_event`, False if target time reached or stopped.
        """
        wait_us = target_send_us - master_clock_us()
        if wait_us > 1500:
            sleep_s = (wait_us - 1000) / 1_000_000.0
            if wake_event is not None:
                if wake_event.wait(timeout=sleep_s):
                    wake_event.clear()
                    return True
            else:
                stop_event.wait(timeout=sleep_s)
        while not stop_event.is_set() and master_clock_us() < target_send_us:
            if wake_event is not None and wake_event.is_set():
                wake_event.clear()
                return True
            time.sleep(0.0001)
        return False
