"""Incandescent dimming envelopes, transition resolution, and multi-plugin power sync.

Provides:
- `IncandescentFader`: physically inspired tungsten warm-up / cool-down ramps,
  snappy exponential brightness slider smoothing, and atomic onset holdoff barriers
  for aligning instant LED strips with slower lighting plugins (e.g. Zigbee/Hue).
- `TransitionEngineMixin`: mixin methods mixed into `ShowEngine` for resolving
  per-light/per-group transition times, stepping controller fades, and arming
  cross-plugin power sync plans.
"""

from __future__ import annotations

import math
import threading
import time
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple

from ..models import (
    AppConfig,
    ControllerConfig,
    EffectOverride,
    LightGroup,
    TransitionConfig,
)

if TYPE_CHECKING:
    from .core import ShowEngine


class IncandescentFader:
    """Physically inspired incandescent dimmer envelope for On/Off buttons and brightness sliders.

    - Power OFF: ~550 ms filament cool-down (perceptual ramp mapped via level^2.2 to linear optical PWM)
    - Power ON:  ~280 ms filament warm-up (perceptual ramp mapped via level^1.5 to linear optical PWM)
    - Brightness sliders: snappy exponential smoothing (tau ~10 ms)
    """

    POWER_OFF_SEC: float = 0.55
    POWER_ON_SEC: float = 0.28
    SLIDER_TAU_SEC: float = 0.010
    OPTICAL_GAMMA: float = 2.2
    OPTICAL_GAMMA_ON: float = 2.05

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._power: Dict[str, float] = {}
        self._power_dir: Dict[str, int] = {}
        # key -> (target_is_on, release_mono)
        self._power_hold: Dict[str, Tuple[bool, float]] = {}
        self._slider: Dict[str, float] = {}

    def arm_power_holdoff(
        self,
        key: str,
        target_is_on: bool,
        delay_sec: float,
        now_mono: Optional[float] = None,
        preserve_longer: bool = False,
    ) -> bool:
        """Hold `key`'s power transition onset until `now_mono + delay_sec` (aligns fast LEDs with Hue/relay boot)."""
        d = max(0.0, float(delay_sec))
        if d <= 0.001:
            return False
        t_now = time.monotonic() if now_mono is None else float(now_mono)
        want_on = bool(target_is_on)
        with self._lock:
            cur = self._power.get(key)
            if cur is None:
                # Seed pre-toggle level deterministically if light hasn't stepped yet
                cur = 0.0 if want_on else 1.0
                self._power[key] = cur
                self._power_dir[key] = -1 if want_on else 1
            if (want_on and cur >= 0.999) or ((not want_on) and cur <= 0.001):
                self._power_hold.pop(key, None)
                return False
            new_rel = t_now + d
            if preserve_longer:
                prev = self._power_hold.get(key)
                if prev is not None and prev[0] == want_on and prev[1] > new_rel:
                    return True
            self._power_hold[key] = (want_on, new_rel)
            return True

    def has_nonzero_power(self, key: str) -> bool:
        with self._lock:
            return float(self._power.get(key, 0.0)) > 1e-4

    def next_hold_release_mono(self) -> float:
        """Return earliest pending holdoff release monotonic timestamp (0.0 if none)."""
        with self._lock:
            if not self._power_hold:
                return 0.0
            return min(rel for _, rel in self._power_hold.values())

    def step_power(
        self,
        key: str,
        is_on: bool,
        dt_sec: float,
        on_sec: Optional[float] = None,
        off_sec: Optional[float] = None,
        now_mono: Optional[float] = None,
    ) -> float:
        """Advance power state for `key` and return linear optical gain in [0.0, 1.0].

        Uses `OPTICAL_GAMMA_ON` (2.05) when warming up so LED strips rise along the same
        perceptual curve as Philips Hue's CIE-L* hardware ramp instead of surging ahead, and
        `OPTICAL_GAMMA` (2.2) when cooling down for a natural incandescent decay tail, remapping
        `cur` continuously on mid-fade reversals so there is zero jump.
        """
        target = 1.0 if is_on else 0.0
        dt = max(0.0, min(0.15, float(dt_sec)))
        eff_on = self.POWER_ON_SEC if on_sec is None else max(0.0, float(on_sec))
        eff_off = self.POWER_OFF_SEC if off_sec is None else max(0.0, float(off_sec))

        with self._lock:
            cur = self._power.get(key)
            if cur is None:
                self._power[key] = target
                self._power_dir[key] = 1 if is_on else -1
                return target

            hold = self._power_hold.get(key)
            if hold is not None:
                hold_on, release_mono = hold
                if hold_on != bool(is_on):
                    # User reversed toggle mid-holdoff: cancel stale hold immediately
                    self._power_hold.pop(key, None)
                else:
                    t_now = time.monotonic() if now_mono is None else float(now_mono)
                    if t_now < release_mono:
                        if cur <= 0.0:
                            return 0.0
                        if cur >= 1.0:
                            return 1.0
                        prev_d = self._power_dir.get(key, 1 if is_on else -1)
                        gam_h = self.OPTICAL_GAMMA_ON if prev_d > 0 else self.OPTICAL_GAMMA
                        return cur ** gam_h
                    # Holdoff expired: advance by exact overshoot past `release_mono` (<1 ms phase accuracy)
                    self._power_hold.pop(key, None)
                    dt = min(dt, max(0.0, t_now - release_mono))

            prev_dir = self._power_dir.get(key, 1 if is_on else -1)
            want_dir = 1 if target > cur else (-1 if target < cur else prev_dir)
            if want_dir != prev_dir and 0.0 < cur < 1.0:
                old_g = self.OPTICAL_GAMMA_ON if prev_dir > 0 else self.OPTICAL_GAMMA
                new_g = self.OPTICAL_GAMMA_ON if want_dir > 0 else self.OPTICAL_GAMMA
                cur = (cur ** old_g) ** (1.0 / new_g)
            self._power_dir[key] = want_dir
            if target > cur:
                cur = 1.0 if eff_on <= 0.001 else min(1.0, cur + dt / eff_on)
            elif target < cur:
                cur = 0.0 if eff_off <= 0.001 else max(0.0, cur - dt / eff_off)
            self._power[key] = cur
            if cur <= 0.0:
                return 0.0
            if cur >= 1.0:
                return 1.0
            gam = self.OPTICAL_GAMMA_ON if want_dir > 0 else self.OPTICAL_GAMMA
            return cur ** gam

    def sync_power(self, key: str, is_on: bool) -> None:
        """Snap power tracker (used when native Hue hardware handles the transition directly)."""
        with self._lock:
            self._power[key] = 1.0 if is_on else 0.0
            self._power_dir[key] = 1 if is_on else -1
            self._power_hold.pop(key, None)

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
        with self._lock:
            if key in self._power_hold:
                return True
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


def auto_group_specificity(group: LightGroup) -> int:
    """Priority for effect/transition resolution: broad auto (0) < subtype auto (1) < manual (2)."""
    at = (group.auto_type or "").strip()
    if not at:
        return 2
    if at in ("led_all", "hue_all", "kasa_all"):
        return 0
    return 1


def compute_group_depths(groups: List[LightGroup]) -> Dict[str, int]:
    """Return cycle-safe nesting depth for every group (top-level root = 0)."""
    by_id = {g.id: g for g in groups if g.id}
    depths: Dict[str, int] = {}
    for g in groups:
        if not g.id:
            continue
        depth = 0
        seen = {g.id}
        cur_pid = (getattr(g, "parent_id", "") or "").strip()
        while cur_pid and cur_pid in by_id and cur_pid not in seen:
            seen.add(cur_pid)
            depth += 1
            cur_pid = (getattr(by_id[cur_pid], "parent_id", "") or "").strip()
        depths[g.id] = depth
    return depths


def group_specificity_key(
    group: LightGroup, depths: Optional[Dict[str, int]] = None
) -> Tuple[int, int]:
    """Sort key so auto < subtype auto < manual root < deeper manual sub-groups."""
    base = auto_group_specificity(group)
    depth = int((depths or {}).get(group.id, 0)) if base >= 2 else 0
    return (base, depth)


def normalize_transition(
    transition: Optional[TransitionConfig], clear_transition: bool = False
) -> Optional[TransitionConfig]:
    if clear_transition or transition is None:
        return None
    if transition.on_ms is None and transition.off_ms is None:
        return None
    return transition


def build_group_transition_map(
    groups: List[LightGroup],
) -> Dict[str, Tuple[Optional[int], Optional[int]]]:
    tmap: Dict[str, Tuple[Optional[int], Optional[int]]] = {}
    depths = compute_group_depths(groups)
    for g in sorted(groups, key=lambda grp: group_specificity_key(grp, depths)):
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


def resolve_transition(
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


def snapshot_led_power_states(cfg: AppConfig) -> Dict[str, bool]:
    """Snapshot effective power state `{tid: bool}` for every enabled LED strip & zone."""
    out: Dict[str, bool] = {}
    for ctrl in cfg.controllers:
        for si, s in enumerate(ctrl.strips):
            if not s.enabled or s.count <= 0:
                continue
            if s.zones:
                for zi, z in enumerate(s.zones):
                    out[f"zone:{ctrl.id}:{si}:{zi}"] = bool(ctrl.enabled and s.power and z.power)
            else:
                out[f"strip:{ctrl.id}:{si}"] = bool(ctrl.enabled and s.power)
    return out


class TransitionEngineMixin:
    """Mixin for `ShowEngine` handling transition resolution, fade stepping, and sync holdoffs."""

    @staticmethod
    def _auto_group_specificity(group: LightGroup) -> int:
        return auto_group_specificity(group)

    @staticmethod
    def _normalize_transition(
        transition: Optional[TransitionConfig], clear_transition: bool = False
    ) -> Optional[TransitionConfig]:
        return normalize_transition(transition, clear_transition=clear_transition)

    @staticmethod
    def _build_group_transition_map(
        groups: List[LightGroup],
    ) -> Dict[str, Tuple[Optional[int], Optional[int]]]:
        return build_group_transition_map(groups)

    @staticmethod
    def _resolve_transition(
        own: Optional[TransitionConfig],
        target_id: str,
        group_tr_map: Optional[Dict[str, Tuple[Optional[int], Optional[int]]]],
        global_on_ms: int,
        global_off_ms: int,
    ) -> Tuple[int, int]:
        return resolve_transition(own, target_id, group_tr_map, global_on_ms, global_off_ms)

    @staticmethod
    def _snapshot_led_power_states(cfg: AppConfig) -> Dict[str, bool]:
        return snapshot_led_power_states(cfg)

    def _snapshot_sync_plugins_unlocked(
        self: ShowEngine, guest_mode: bool = False
    ) -> List[Tuple[Any, Dict[str, bool]]]:
        """Snapshot power states for active plugins requesting LED trigger-onset synchronization."""
        snaps: List[Tuple[Any, Dict[str, bool]]] = []
        for plugin in self.plugins.active_plugins:
            if plugin.get_power_sync_holdoff_ms(True) > 0 or plugin.get_power_sync_holdoff_ms(False) > 0:
                snaps.append((plugin, plugin.get_member_power_states(guest_mode=guest_mode)))
        return snaps

    def _compute_led_sync_plan_unlocked(
        self: ShowEngine,
        before_led: Dict[str, bool],
        after_led: Dict[str, bool],
        before_plugins: List[Tuple[Any, Dict[str, bool]]],
        guest_mode: bool = False,
    ) -> Tuple[List[str], List[str], int, int]:
        """Determine LED targets needing onset holdoff so they trigger in lockstep with slower plugins."""
        if not before_plugins:
            return ([], [], 0, 0)
        hold_on_ms = 0
        hold_off_ms = 0
        for plugin, prev_map in before_plugins:
            after_map = plugin.get_member_power_states(guest_mode=guest_mode)
            changed_on = any((not prev_map.get(k, False)) and v for k, v in after_map.items())
            changed_off = any(prev_map.get(k, False) and (not v) for k, v in after_map.items())
            if changed_on:
                hold_on_ms = max(hold_on_ms, int(plugin.get_power_sync_holdoff_ms(True)))
            if changed_off:
                hold_off_ms = max(hold_off_ms, int(plugin.get_power_sync_holdoff_ms(False)))
        if hold_on_ms <= 0 and hold_off_ms <= 0:
            return ([], [], 0, 0)
        turning_on = [tid for tid, now_on in after_led.items() if now_on and not before_led.get(tid, False)]
        turning_off = [tid for tid, now_on in after_led.items() if (not now_on) and before_led.get(tid, False)]
        return (turning_on, turning_off, hold_on_ms, hold_off_ms)

    def _arm_led_sync_plan(
        self: ShowEngine,
        plan: Tuple[List[str], List[str], int, int],
    ) -> float:
        """Arm per-LED onset holdoffs from `_compute_led_sync_plan_unlocked`; return max holdoff seconds."""
        turning_on, turning_off, hold_on_ms, hold_off_ms = plan
        max_hold_s = 0.0
        now_m = time.monotonic()
        if hold_on_ms > 0 and turning_on:
            d_on = hold_on_ms / 1000.0
            for tid in turning_on:
                if self._fader.arm_power_holdoff(f"pwr:{tid}", True, d_on, now_mono=now_m):
                    max_hold_s = max(max_hold_s, d_on)
        if hold_off_ms > 0 and turning_off:
            d_off = hold_off_ms / 1000.0
            for tid in turning_off:
                if self._fader.arm_power_holdoff(f"pwr:{tid}", False, d_off, now_mono=now_m):
                    max_hold_s = max(max_hold_s, d_off)
        return max_hold_s

    def _compute_show_fade_out_plan(
        self: ShowEngine,
    ) -> Tuple[int, int, bool, List[str]]:
        """Compute pre-show idle fade-out timings using each light's exact toggle `off_ms`.

        Returns `(max_led_off_ms, max_hue_off_ms, hue_native_fade, lit_led_tids)`.
        """
        with self._cfg_lock:
            cfg = self.config
            if cfg.global_brightness <= 0:
                return (0, 0, False, [])
            global_eff = self._global_effect_from_cfg(cfg)
            group_map = self._build_group_effect_map(cfg.groups)
            group_tr_map = self._build_group_transition_map(cfg.groups)
            global_on_ms = int(cfg.power_on_ms)
            global_off_ms = int(cfg.power_off_ms)
            controllers = [c for c in cfg.controllers if c.enabled and c.ip]

        max_led_off_ms = 0
        lit_led_tids: List[str] = []
        for ctrl in controllers:
            for si, s in enumerate(ctrl.strips):
                if not s.enabled or s.count <= 0 or not s.power:
                    continue
                if s.zones:
                    for zi, z in enumerate(s.zones):
                        if not z.power or z.brightness <= 0 or s.brightness <= 0 or ctrl.brightness <= 0:
                            continue
                        tid = f"zone:{ctrl.id}:{si}:{zi}"
                        eff = self._resolve_effect(z.effect, tid, group_map, global_eff)
                        if eff.mode == "off":
                            continue
                        _, off_ms = self._resolve_transition(
                            z.transition, tid, group_tr_map, global_on_ms, global_off_ms
                        )
                        lit_led_tids.append(tid)
                        if off_ms > max_led_off_ms:
                            max_led_off_ms = off_ms
                else:
                    if s.brightness <= 0 or ctrl.brightness <= 0:
                        continue
                    tid = f"strip:{ctrl.id}:{si}"
                    eff = self._resolve_effect(s.effect, tid, group_map, global_eff)
                    if eff.mode == "off":
                        continue
                    _, off_ms = self._resolve_transition(
                        s.transition, tid, group_tr_map, global_on_ms, global_off_ms
                    )
                    lit_led_tids.append(tid)
                    if off_ms > max_led_off_ms:
                        max_led_off_ms = off_ms

        max_hue_off_ms = 0
        hue_native_fade = False
        hue_p = self.plugins.get_active("hue")
        if hue_p is not None and getattr(hue_p.config, "enabled", False):
            ent_chs = hue_p.config.entertainment_channels()
            for ch in ent_chs:
                if not ch.power or ch.brightness <= 0:
                    continue
                tid = f"hue:{ch.channel_id}"
                eff = self._resolve_effect(ch.effect, tid, group_map, global_eff)
                if eff.mode == "off":
                    continue
                _, off_ms = self._resolve_transition(
                    ch.transition, tid, group_tr_map, global_on_ms, global_off_ms
                )
                if off_ms > max_hue_off_ms:
                    max_hue_off_ms = off_ms
            if max_hue_off_ms > 0 and getattr(hue_p.streamer, "mode", "") != "entertainment":
                hue_native_fade = True

        return (max_led_off_ms, max_hue_off_ms, hue_native_fade, lit_led_tids)

    def _prepare_idle_fade_in(self: ShowEngine) -> None:
        """Seed `IncandescentFader` at 0.0 so idle return uses exact toggle `on_ms` & Hue sync holdoff."""
        with self._cfg_lock:
            cfg = self.config
            global_eff = self._global_effect_from_cfg(cfg)
            group_map = self._build_group_effect_map(cfg.groups)
            group_tr_map = self._build_group_transition_map(cfg.groups)
            global_on_ms = int(cfg.power_on_ms)
            global_off_ms = int(cfg.power_off_ms)
            controllers = [c for c in cfg.controllers if c.ip]

        turning_on_tids: List[str] = []
        any_on_ms = False
        for ctrl in controllers:
            for si, s in enumerate(ctrl.strips):
                if not s.enabled or s.count <= 0:
                    continue
                if s.zones:
                    for zi, z in enumerate(s.zones):
                        tid = f"zone:{ctrl.id}:{si}:{zi}"
                        self._fader.sync_power(f"pwr:{tid}", False)
                        eff = self._resolve_effect(z.effect, tid, group_map, global_eff)
                        if ctrl.enabled and s.power and z.power and eff.mode != "off" and cfg.global_brightness > 0:
                            on_ms, _ = self._resolve_transition(
                                z.transition, tid, group_tr_map, global_on_ms, global_off_ms
                            )
                            if on_ms > 0:
                                any_on_ms = True
                                turning_on_tids.append(tid)
                else:
                    tid = f"strip:{ctrl.id}:{si}"
                    self._fader.sync_power(f"pwr:{tid}", False)
                    eff = self._resolve_effect(s.effect, tid, group_map, global_eff)
                    if ctrl.enabled and s.power and eff.mode != "off" and cfg.global_brightness > 0:
                        on_ms, _ = self._resolve_transition(
                            s.transition, tid, group_tr_map, global_on_ms, global_off_ms
                        )
                        if on_ms > 0:
                            any_on_ms = True
                            turning_on_tids.append(tid)

        if any_on_ms and turning_on_tids:
            hold_on_ms = 0
            for plugin in self.plugins.active_plugins:
                h_ms = int(plugin.get_power_sync_holdoff_ms(True))
                if h_ms > 0 and any(plugin.get_member_power_states(guest_mode=False).values()):
                    hold_on_ms = max(hold_on_ms, h_ms)
            if hold_on_ms > 0:
                self._arm_led_sync_plan((turning_on_tids, [], hold_on_ms, 0))

        self._idle_fade_start_mono = 0.0
        self._last_idle_fade_mono = 0.0
        self._flush_idle_queue_once = True
        self._idle_wake.set()

    def _step_single_target_fade(
        self: ShowEngine,
        tid: str,
        raw_power: bool,
        target_bri: float,
        own_effect: Optional[EffectOverride],
        own_transition: Optional[TransitionConfig],
        dt_sec: float,
        group_map: Optional[Dict[str, EffectOverride]],
        global_eff: Optional[EffectOverride],
        group_tr_map: Optional[Dict[str, Tuple[Optional[int], Optional[int]]]],
        global_on_ms: int,
        global_off_ms: int,
        now_mono: Optional[float],
        scale_map: Dict[str, float],
        render_eff_map: Dict[str, EffectOverride],
    ) -> Tuple[bool, bool]:
        """Step power + slider fade for one strip or zone target; returns `(is_lit, is_fading)`."""
        if group_map is not None and global_eff is not None:
            eff = self._resolve_effect(own_effect, tid, group_map, global_eff)
            is_on = bool(raw_power and eff.mode != "off")
            if eff.mode != "off":
                self._last_active_eff[tid] = eff
        else:
            eff = None
            is_on = bool(raw_power)
        on_ms, off_ms = self._resolve_transition(
            own_transition, tid, group_tr_map, global_on_ms, global_off_ms
        )
        pwr_key = f"pwr:{tid}"
        bri_key = f"bri:{tid}"
        pwr_gain = self._fader.step_power(
            pwr_key,
            is_on,
            dt_sec,
            on_sec=on_ms / 1000.0,
            off_sec=off_ms / 1000.0,
            now_mono=now_mono,
        )
        smooth_bri = self._fader.step_slider(bri_key, target_bri, dt_sec)
        is_fading = (
            self._fader.has_active_power_fade(pwr_key, is_on)
            or self._fader.has_active_slider_fade(bri_key, target_bri)
        )
        # Preserve full float precision (0.0..255.0) so dimmed wall strips (e.g. bri=65)
        # glide smoothly down through 5.0 -> 4.5 -> ... -> 0.5 -> 0.0 instead of stair-stepping!
        eff_scale = max(0.0, min(255.0, float(pwr_gain * smooth_bri)))
        if eff_scale < 1e-4:
            eff_scale = 0.0
        scale_map[tid] = eff_scale
        if eff is not None:
            if eff.mode == "off" and eff_scale > 0.0 and tid in self._last_active_eff:
                render_eff_map[tid] = self._last_active_eff[tid]
            else:
                render_eff_map[tid] = eff
        return (eff_scale > 0.0, is_fading)

    def _step_controller_fades(
        self: ShowEngine,
        ctrl: ControllerConfig,
        dt_sec: float,
        group_map: Optional[Dict[str, EffectOverride]] = None,
        global_eff: Optional[EffectOverride] = None,
        group_tr_map: Optional[Dict[str, Tuple[Optional[int], Optional[int]]]] = None,
        global_on_ms: int = 400,
        global_off_ms: int = 550,
        now_mono: Optional[float] = None,
        global_brightness: int = 255,
    ) -> Tuple[Dict[str, float], Dict[str, EffectOverride], bool, bool]:
        """Advance incandescent power & snappy slider envelopes for all lights on `ctrl`.

        Returns (scale_map, render_eff_map, should_send, any_fading).
        """
        if (
            ctrl.enabled
            and ctrl.relay_enabled
            and ctrl.relay_power_save
            and ctrl.relay_boot_delay_ms > 0
            and int(global_brightness) > 0
            and int(ctrl.brightness) > 0
        ):
            self._maybe_arm_relay_wake_holdoff(
                ctrl,
                group_map=group_map,
                global_eff=global_eff,
                now_mono=now_mono,
            )

        scale_map: Dict[str, float] = {}
        render_eff_map: Dict[str, EffectOverride] = {}
        any_lit = False
        any_fading = False

        for si, s in enumerate(ctrl.strips):
            if not s.enabled or s.count <= 0:
                continue
            if s.zones:
                for zi, z in enumerate(s.zones):
                    lit, fading = self._step_single_target_fade(
                        tid=f"zone:{ctrl.id}:{si}:{zi}",
                        raw_power=bool(ctrl.enabled and s.power and z.power and (not s.disabled) and (not z.disabled)),
                        target_bri=(z.brightness * s.brightness * ctrl.brightness) / (255.0 * 255.0),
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
                lit, fading = self._step_single_target_fade(
                    tid=f"strip:{ctrl.id}:{si}",
                    raw_power=bool(ctrl.enabled and s.power and (not s.disabled)),
                    target_bri=(s.brightness * ctrl.brightness) / 255.0,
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

        prev_enabled = self._ctrl_prev_enabled.get(ctrl.id, False)
        self._ctrl_prev_enabled[ctrl.id] = bool(ctrl.enabled)
        flush_map = getattr(self, "_ctrl_blackout_needs_flush", None)
        if flush_map is None:
            flush_map = {}
            self._ctrl_blackout_needs_flush = flush_map

        if ctrl.enabled:
            self._ctrl_blackout_tail.pop(ctrl.id, None)
            flush_map.pop(ctrl.id, None)
            should_send = True
        elif any_lit:
            # Keep streaming smooth incandescent cool-down frames after controller is switched OFF;
            # arm 3 clean blackout frames (first forced via immediate flush once fade hits 0).
            self._ctrl_blackout_tail[ctrl.id] = 3
            flush_map[ctrl.id] = True
            should_send = True
        elif prev_enabled:
            # Controller switched OFF with 0 ms Instant Off (fade already reached 0 on this tick):
            # arm 3 clean blackout frames (first forced via immediate flush, decremented ONLY on actual TX).
            self._ctrl_blackout_tail[ctrl.id] = max(self._ctrl_blackout_tail.get(ctrl.id, 0), 3)
            flush_map[ctrl.id] = True
            should_send = True
        elif self._ctrl_blackout_tail.get(ctrl.id, 0) > 0:
            # Keep blackout pending until actual complete zero frames are transmitted by the sender!
            should_send = True
        else:
            flush_map.pop(ctrl.id, None)
            should_send = False

        return scale_map, render_eff_map, should_send, any_fading

    def _ack_blackout_frame_sent(
        self: ShowEngine, ctrl_id: str, *, flushed_immediate: bool = False
    ) -> None:
        """Decrement pending blackout tail ONLY after a complete all-zero frame actually transmitted."""
        flush_map = getattr(self, "_ctrl_blackout_needs_flush", None)
        if flushed_immediate and flush_map is not None:
            flush_map.pop(ctrl_id, None)
        rem = self._ctrl_blackout_tail.get(ctrl_id, 0)
        if rem > 1:
            self._ctrl_blackout_tail[ctrl_id] = rem - 1
        elif rem <= 1:
            self._ctrl_blackout_tail.pop(ctrl_id, None)
            if flush_map is not None:
                flush_map.pop(ctrl_id, None)
