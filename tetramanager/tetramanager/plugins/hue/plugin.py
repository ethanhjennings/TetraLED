"""Philips Hue Entertainment API v2 + Native CLIP v2 Plugin for TetraManager.

Zero-overhead hot-path design:
- `on_idle_tick` and `on_fseq_frame` execute in-process directly on ShowEngine's
  clock (`master_clock_us`) with identical 50 Hz DTLS pre-fire, 16-bit float
  shimmer fast path, native CLIP v2 grouped multicast batching, and turn-on
  fade sync lead (`hue_turn_on_lead_ms`).
"""

from __future__ import annotations

import colorsys
import os
import re
import threading
import time
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple

from fastapi import APIRouter

from ...ddp_streamer import build_brightness_gamma_lut
from ...effects import (
    kelvin_to_rgb_linear,
    render_chase_strobe_controller,
    render_color_fx_samples,
    render_fast_chase_controller,
    render_solid_controller,
    render_sync_strobe_controller,
    resolve_warm_white_kelvin,
)
from ...models import (
    COLOR_FX_MODES,
    AppConfig,
    ControllerConfig,
    EffectOverride,
    SceneLightState,
    StripConfig,
    TransitionConfig,
    apply_visibility_update,
)
from ...patterns import STATEFUL_BLINK
from ...plugin_host import LightProviderPlugin, PluginMetadata, ShowLayoutLight
from .models import HueChannelConfig, HueConfig
from .streamer import HueEntertainmentStreamer, rgbcct_to_hue_xy_bri, warmth_to_mirek

if TYPE_CHECKING:
    from ...engine import ShowEngine


class HuePlugin(LightProviderPlugin):
    meta = PluginMetadata(
        id="hue",
        name="Philips Hue Bridge",
        description=(
            "50 Hz Entertainment API v2 (DTLS-UDP 2100) show-synced streaming + native "
            "CLIP v2 full-brightness idle and extra non-show Bridge lights."
        ),
        version="1.0.0",
        member_prefix="hue",
        capabilities=("50Hz Show Sync", "DTLS UDP 2100", "CLIP v2 Native", "Sequencer & 3D"),
        supports_realtime_show=True,
        ui_script_path=os.path.join(os.path.dirname(__file__), "ui.js"),
        ws_scopes=("hue",),
    )

    def __init__(self, engine: "ShowEngine") -> None:
        super().__init__(engine)
        self.config: HueConfig = HueConfig()
        self._last_idle_us: int = 0
        self._last_fade_mono: float = 0.0
        # Lock-free precomputed hot-path tuples (refreshed only on config mutation)
        self._ent_channels: Tuple[HueChannelConfig, ...] = ()
        self._full_ent_channels: Tuple[HueChannelConfig, ...] = ()
        self._ent_target_ids: List[str] = []
        self._extra_channels: Tuple[HueChannelConfig, ...] = ()
        self._has_ent_channels: bool = False
        self._show_lead_ms: int = 0
        self._last_static_idle_sig: Optional[Tuple[Any, ...]] = None
        self._pending_resync_lock = threading.Lock()
        self._pending_force_all: bool = False
        self._pending_force_chs: set[int] = set()
        self.streamer = HueEntertainmentStreamer(get_hue_config=self.get_config_snapshot)

    def _queue_force_resync(self, channel_ids: Optional[set[int]] = None) -> None:
        """Buffer a power resync so it is committed atomically inside `sync_static_snapshot()`
        alongside updated target maps (prevents waking the Hue worker on stale/partial targets)."""
        with self._pending_resync_lock:
            if channel_ids is None:
                self._pending_force_all = True
                self._pending_force_chs.clear()
            elif not self._pending_force_all:
                self._pending_force_chs.update(int(c) for c in channel_ids)

    def _consume_pending_resync(self) -> Tuple[bool, set[int]]:
        with self._pending_resync_lock:
            fa = self._pending_force_all
            fc = set(self._pending_force_chs)
            self._pending_force_all = False
            self._pending_force_chs.clear()
        return fa, fc

    def _refresh_hot_cache(self) -> None:
        c = self.config
        ent = tuple(ch for ch in c.channels if ch.in_entertainment)
        extra = tuple(ch for ch in c.channels if not ch.in_entertainment)
        self._ent_channels = ent
        self._full_ent_channels = tuple(
            ch.model_copy(update={"power": True, "brightness": 255}) for ch in ent
        )
        self._ent_target_ids = [f"hue:{ch.channel_id}" for ch in ent]
        self._extra_channels = extra
        self._has_ent_channels = bool(c.enabled and ent)
        self._show_lead_ms = int(c.latency_offset_ms) if self._has_ent_channels else 0
        self._last_static_idle_sig = None

    def load_config(self, raw: Optional[Dict[str, Any]]) -> None:
        if isinstance(raw, dict) and raw:
            try:
                cfg = HueConfig(**raw)
            except Exception:
                cfg = HueConfig()
        else:
            cfg = HueConfig()

        # Migrate any legacy plaintext Hue Bridge credentials into 0600 security_secrets.json
        sec = self.engine.security.get_plugin_secrets("hue")
        to_store: Dict[str, Optional[str]] = {}
        if cfg.username and cfg.username != "***":
            if sec.get("username") != cfg.username:
                to_store["username"] = cfg.username
        elif sec.get("username"):
            cfg.username = sec["username"]
        if cfg.client_key and cfg.client_key != "***":
            if sec.get("client_key") != cfg.client_key:
                to_store["client_key"] = cfg.client_key
        elif sec.get("client_key"):
            cfg.client_key = sec["client_key"]
        if to_store:
            self.engine.security.set_plugin_secrets("hue", to_store)

        self.config = cfg
        self._refresh_hot_cache()

    def dump_config(self) -> Dict[str, Any]:
        # Strip Bridge username & 128-bit DTLS-PSK client_key from settings.json (kept in 0600 secrets vault)
        out = self.config.model_dump()
        out["username"] = ""
        out["client_key"] = ""
        return out

    def reset_config(self) -> None:
        self.config = HueConfig()
        self._last_idle_us = 0
        self._last_fade_mono = 0.0
        self.engine.security.clear_plugin_secrets("hue")
        self._refresh_hot_cache()

    def has_saved_config(self) -> bool:
        c = self.config
        return bool(c.bridge_ip or c.username or c.client_key or c.area_id or c.channels)

    def start(self) -> None:
        self._last_idle_us = 0
        self._last_fade_mono = 0.0
        self._last_static_idle_sig = None
        self.streamer.start()

    def stop(self) -> None:
        self._last_static_idle_sig = None
        self.streamer.stop()

    def get_status(self) -> Dict[str, Any]:
        return self.streamer.get_status()

    def get_config_snapshot(self) -> HueConfig:
        with self.engine._cfg_lock:
            return self.config.model_copy(deep=True)

    def _channel_dict_with_playback_overlay(self, ch: HueChannelConfig) -> Dict[str, Any]:
        d = ch.model_dump()
        if ch.disabled:
            d["power"] = False
            d["playback_status"] = ""
            return d
        if not ch.in_entertainment:
            eff_power, eff_bri, eff_eff, pstat = self.engine.resolve_static_light_playback_state(
                f"hue:{ch.channel_id}",
                bool(ch.power),
                int(ch.brightness),
                ch.effect,
                private=bool(ch.private),
                supports_dimming=bool(ch.supports_dimming),
                show_behavior=str(ch.show_behavior),
            )
            d["power"] = eff_power
            d["brightness"] = eff_bri
            d["effect"] = eff_eff.model_dump() if eff_eff is not None else None
            d["playback_status"] = pstat
        else:
            d["playback_status"] = ""
        return d

    def redact_config_for_admin(self, raw: Dict[str, Any]) -> Dict[str, Any]:
        h = self.get_config_snapshot()
        out = h.model_dump()
        out["paired"] = bool(h.username and h.client_key)
        out["username"] = "***" if h.username else ""
        out["client_key"] = "***" if h.client_key else ""
        out["channels"] = [self._channel_dict_with_playback_overlay(ch) for ch in h.channels]
        return out

    def redact_config_for_guest(self, raw: Dict[str, Any]) -> Dict[str, Any]:
        h = self.get_config_snapshot()
        out = h.model_dump()
        out["paired"] = bool(h.username and h.client_key)
        out["username"] = ""
        out["client_key"] = ""
        out["bridge_ip"] = ""
        out["channels"] = [
            self._channel_dict_with_playback_overlay(ch)
            for ch in h.channels
            if ch.visibility != "invisible"
        ]
        return out

    # ------------------------------------------------------------------
    # Config & Channel Mutators
    # ------------------------------------------------------------------
    def update_config(self, updates: dict) -> HueConfig:
        with self.engine._cfg_lock:
            prev_by_lid = {c.light_id: c for c in self.config.channels if c.light_id}
            prev_by_ch = {c.channel_id: c for c in self.config.channels}
            merged = self.config.model_dump()
            for k, v in updates.items():
                if k in ("username", "client_key") and v == "***":
                    continue
                if k in merged and v is not None:
                    merged[k] = v
            raw_channels = updates.get("channels") if isinstance(updates.get("channels"), list) else None
            new_hue = HueConfig(**merged)
            for idx, ch in enumerate(new_hue.channels):
                prev = prev_by_lid.get(ch.light_id) if ch.light_id else None
                if prev is None:
                    cand = prev_by_ch.get(ch.channel_id)
                    if cand is not None and cand.in_entertainment == ch.in_entertainment:
                        prev = cand
                raw_ch = raw_channels[idx] if (raw_channels is not None and idx < len(raw_channels) and isinstance(raw_channels[idx], dict)) else None
                if prev is not None and (raw_ch is None or "disabled" not in raw_ch):
                    ch.disabled = bool(prev.disabled)
                if ch.effect is None and prev is not None and prev.effect is not None:
                    ch.effect = prev.effect.model_copy(deep=True)
                if ch.transition is None and prev is not None and prev.transition is not None:
                    ch.transition = prev.transition.model_copy(deep=True)
                if ch.show_behavior == "global" and prev is not None and prev.show_behavior != "global":
                    ch.show_behavior = prev.show_behavior
                if (
                    self.engine._playback_static_active
                    and (not ch.in_entertainment)
                    and prev is not None
                ):
                    # Never let a Bridge settings save during playback overwrite pre-show light states
                    ch.power = prev.power
                    ch.brightness = prev.brightness
                    ch.effect = prev.effect.model_copy(deep=True) if prev.effect is not None else None
                if ch.disabled:
                    ch.power = False
            self.config = new_hue
            self._refresh_hot_cache()
            sec_upd: Dict[str, Optional[str]] = {}
            if "username" in updates and updates["username"] and updates["username"] != "***":
                sec_upd["username"] = str(updates["username"])
            if "client_key" in updates and updates["client_key"] and updates["client_key"] != "***":
                sec_upd["client_key"] = str(updates["client_key"])
            if sec_upd:
                self.engine.security.set_plugin_secrets("hue", sec_upd)
            self.on_config_persisted()
            self.engine._sync_auto_groups_unlocked(self.engine.config)
            self.engine._save_config_obj(self.engine.config)
            saved = self.config.model_copy(deep=True)
        self.streamer.notify_config_changed()
        self.sync_static_snapshot()
        return saved

    def update_channel(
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
        visibility: Optional[str] = None,
        disabled: Optional[bool] = None,
        show_behavior: Optional[str] = None,
        defer_save: bool = False,
    ) -> HueConfig:
        needs_persist = False
        rev = 0
        payload = None
        is_temp_override = False
        with self.engine._cfg_lock:
            ch = next((c for c in self.config.channels if c.channel_id == channel_id), None)
            if ch is None:
                raise KeyError(f"Hue channel {channel_id} not found")

            # Permanent metadata updates always apply to saved config
            if name is not None:
                ch.name = str(name).strip() or ch.name
                needs_persist = True
            if clear_transition or transition is not None:
                ch.transition = self.engine._normalize_transition(transition, clear_transition)
                needs_persist = True
            if apply_visibility_update(ch, visibility, private):
                needs_persist = True
            if disabled is not None:
                ch.disabled = bool(disabled)
                if ch.disabled:
                    ch.power = False
                    if self.engine._playback_static_active and not ch.in_entertainment:
                        with self.engine._state_lock:
                            self.engine._playback_static_overrides.pop(f"hue:{channel_id}", None)
                            self.engine._playback_static_rev += 1
                needs_persist = True
            if ch.disabled and (power is True or brightness is not None):
                raise ValueError("This light is disabled")
            if show_behavior is not None and show_behavior in ("global", "turn_off", "dim", "keep"):
                ch.show_behavior = show_behavior  # type: ignore[assignment]
                needs_persist = True
                if self.engine._playback_static_active and not ch.in_entertainment:
                    with self.engine._state_lock:
                        self.engine._playback_static_overrides.pop(f"hue:{channel_id}", None)
                        self.engine._playback_static_rev += 1

            # During active playback, live edits to managed static (non-Entertainment) bulbs
            # are recorded as temporary realtime overrides so pre-show state restores on stop!
            managed_static = (not ch.in_entertainment) and self.engine.is_static_light_managed_by_playback(
                private=bool(ch.private),
                show_behavior=str(ch.show_behavior),
            )
            has_live_edit = (power is not None) or (brightness is not None) or clear_effect or (effect is not None)
            if managed_static and has_live_edit:
                norm_eff = self.engine._normalize_effect(effect, clear_effect) if (clear_effect or effect is not None) else None
                self.engine.set_playback_static_override(
                    f"hue:{channel_id}",
                    power=power,
                    brightness=brightness,
                    effect=norm_eff,
                    clear_effect=clear_effect or (effect is not None and norm_eff is None),
                )
                is_temp_override = True
            else:
                if power is not None:
                    ch.power = bool(power)
                    needs_persist = True
                if brightness is not None:
                    ch.brightness = max(0, min(255, int(brightness)))
                    needs_persist = True
                if clear_effect or effect is not None:
                    ch.effect = self.engine._normalize_effect(effect, clear_effect)
                    needs_persist = True

            self._last_static_idle_sig = None
            if needs_persist:
                self.on_config_persisted()
                rev, payload = self.engine._next_config_payload_unlocked(self.engine.config, defer_save=defer_save)
            saved = self.config.model_copy(deep=True)
        if not is_temp_override:
            if defer_save or brightness is not None or clear_effect or effect is not None:
                self.engine._notify_interactive_control()
            elif power is not None or disabled is True:
                self.engine._idle_wake.set()
        if power is not None or disabled is True or show_behavior is not None:
            self._queue_force_resync({channel_id})
        urgent_commit = (not defer_save) and (brightness is not None or clear_effect or effect is not None)
        self.sync_static_snapshot(urgent=urgent_commit)
        if needs_persist:
            self.engine._persist_config_payload(rev, payload, defer_save=defer_save)
        return saved

    # ------------------------------------------------------------------
    # Cross-Cutting Room Inventory, Groups, Privacy, Scenes & Master Power
    # ------------------------------------------------------------------
    def get_private_member_ids(self) -> set[str]:
        return {f"hue:{ch.channel_id}" for ch in self.config.channels if ch.private}

    def get_invisible_member_ids(self) -> set[str]:
        return {f"hue:{ch.channel_id}" for ch in self.config.channels if ch.visibility == "invisible"}

    def get_power_sync_holdoff_ms(self, turning_on: bool) -> int:
        if not self.config.enabled or not self.config.bridge_ip or not self.config.channels:
            return 0
        lead = max(0, int(self.engine.config.hue_turn_on_lead_ms))
        if lead <= 0:
            return 0
        # Hue Bridge HTTP + Zigbee radio flight applies on both ON and OFF (slightly shorter on OFF)
        return lead if turning_on else int(round(lead * 0.85))

    def get_member_power_states(self, guest_mode: bool = False) -> Dict[str, bool]:
        if not self.config.enabled or not self.config.channels:
            return {}
        return {
            f"hue:{ch.channel_id}": bool(ch.power)
            for ch in self.config.channels
            if (not (guest_mode and ch.private)) and (not ch.disabled)
        }

    def get_auto_group_specs(self) -> List[Tuple[str, str, str, List[str]]]:
        if not self.config.enabled or not self.config.channels:
            return []
        hue_all = [f"hue:{ch.channel_id}" for ch in self.config.channels]
        return [("hue_all", "auto_hue_all", "Hue Bulbs", hue_all)]

    def count_custom_effects(self, exclude_private: bool = False) -> int:
        n = 0
        for ch in self.config.channels:
            if exclude_private and ch.private:
                continue
            if ch.effect is not None and ch.effect.mode and ch.effect.mode != "global":
                n += 1
        return n

    def apply_member_state(
        self,
        member_id: str,
        power: Optional[bool],
        brightness: Optional[int],
        clear_effect: bool,
        clear_transition: bool = False,
        persist: bool = True,
    ) -> bool:
        parts = member_id.split(":", 1)
        if len(parts) != 2 or parts[0] != "hue":
            return False
        try:
            ch_id = int(parts[1])
        except ValueError:
            return False
        ch = next((c for c in self.config.channels if c.channel_id == ch_id), None)
        if ch is None:
            return False
        if ch.disabled:
            ch.power = False
            if clear_effect:
                ch.effect = None
            if clear_transition:
                ch.transition = None
            if persist and (clear_effect or clear_transition):
                self.on_config_persisted()
            return False
        if (not ch.in_entertainment) and self.engine.is_static_light_managed_by_playback(
            private=bool(ch.private), show_behavior=str(ch.show_behavior)
        ):
            if power is not None or brightness is not None or clear_effect:
                self.engine.set_playback_static_override(
                    member_id,
                    power=power,
                    brightness=brightness,
                    clear_effect=clear_effect,
                )
            if power is not None:
                self._queue_force_resync({ch_id})
            if clear_transition:
                ch.transition = None
                if persist:
                    self.on_config_persisted()
            self._last_static_idle_sig = None
            return True
        if power is not None:
            ch.power = bool(power)
            self._queue_force_resync({ch_id})
        if brightness is not None:
            ch.brightness = max(0, min(255, int(brightness)))
        if clear_effect:
            ch.effect = None
        if clear_transition:
            ch.transition = None
        self._last_static_idle_sig = None
        if persist:
            self.on_config_persisted()
        return True

    def reset_effect_overrides(self, guest_mode: bool = False) -> None:
        for ch in self.config.channels:
            if guest_mode and ch.private:
                continue
            ch.effect = None
        self._last_static_idle_sig = None
        self.on_config_persisted()

    def set_master_power(self, power: bool, guest_mode: bool = False) -> None:
        target_on = bool(power)
        for ch in self.config.channels:
            if (guest_mode and ch.private) or ch.disabled:
                if ch.disabled:
                    ch.power = False
                continue
            if (
                target_on
                and (not ch.in_entertainment)
                and self.engine.is_static_light_managed_by_playback(
                    private=bool(ch.private), show_behavior=str(ch.show_behavior)
                )
            ):
                self.engine.set_playback_static_override(f"hue:{ch.channel_id}", power=True)
                continue
            ch.power = target_on
        self._last_static_idle_sig = None
        self._queue_force_resync()
        self.on_config_persisted()

    def restore_power_states(self, memory: Dict[str, bool], guest_mode: bool = False) -> int:
        lit = 0
        for ch in self.config.channels:
            if (guest_mode and ch.private) or ch.disabled:
                if ch.disabled:
                    ch.power = False
                continue
            want = bool(memory.get(f"hue:{ch.channel_id}", False))
            ch.power = want
            if want:
                lit += 1
        self._last_static_idle_sig = None
        self._queue_force_resync()
        self.on_config_persisted()
        return lit

    def capture_scene_lights(self) -> Dict[str, SceneLightState]:
        out: Dict[str, SceneLightState] = {}
        for ch in self.config.channels:
            out[f"hue:{ch.channel_id}"] = SceneLightState(
                power=bool(ch.power),
                brightness=int(ch.brightness),
                effect=ch.effect.model_copy(deep=True) if ch.effect else None,
            )
        return out

    def activate_scene_lights(
        self,
        lights: Dict[str, SceneLightState],
        guest_mode: bool = False,
    ) -> None:
        for ch in self.config.channels:
            if (guest_mode and ch.private) or ch.disabled:
                if ch.disabled:
                    ch.power = False
                continue
            ls = lights.get(f"hue:{ch.channel_id}")
            if ls is not None:
                ch.power = bool(ls.power)
                ch.brightness = max(0, min(255, int(ls.brightness)))
                ch.effect = ls.effect.model_copy(deep=True) if ls.effect else None
            else:
                ch.effect = None
        self._queue_force_resync()
        self.on_config_persisted()

    # ------------------------------------------------------------------
    # Static Native CLIP v2 Snapshot (Grouped Multicast Batching)
    # ------------------------------------------------------------------
    @staticmethod
    def _compute_static_native_target(
        ch: HueChannelConfig,
        eff: EffectOverride,
        native_gb: int,
        lut: bytes,
    ) -> Dict[str, Any]:
        is_on = bool((not ch.disabled) and ch.power and ch.brightness > 0 and native_gb > 0 and eff.mode != "off")
        if not is_on:
            return {"on": False}
        if eff.mode == "warm_white_shimmer":
            kelvin = resolve_warm_white_kelvin(eff.warm_white)
            eff_bri = (eff.warm_white.brightness / 255.0) * (native_gb / 255.0) * (ch.brightness / 255.0)
            if eff_bri <= 0.002:
                return {"on": False}
            bri_pct = max(1.0, min(100.0, eff_bri * 100.0))
            if (kelvin < 2000 or kelvin > 6535) and ch.supports_color:
                rl, gl, bl = kelvin_to_rgb_linear(kelvin)
                x, y, _ = rgbcct_to_hue_xy_bri(rl * 255.0, gl * 255.0, bl * 255.0, 0.0, 0.0)
                return {"on": True, "brightness": bri_pct, "xy": (x, y)}
            mirek = max(153, min(500, int(round(1_000_000.0 / kelvin))))
            return {
                "on": True,
                "brightness": bri_pct,
                "mirek": mirek,
            }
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

    def on_playback_static_state_changed(self, active: bool) -> None:
        self._last_static_idle_sig = None
        if self._extra_channels:
            self._queue_force_resync({ch.channel_id for ch in self._extra_channels})

    def sync_static_snapshot(self, urgent: bool = False) -> None:
        eng = self.engine
        with eng._state_lock:
            in_show = eng._mode in ("show", "sequencer")
            show_fade_out = bool(getattr(eng, "_show_fade_out_active", False))
            is_idle_fading = (not in_show) and (eng._idle_fade_start_mono > 0.0)
        with eng._cfg_lock:
            cfg = eng.config
            hue_cfg = self.config
            if not hue_cfg.enabled:
                self._consume_pending_resync()
                return
            ent_channels = hue_cfg.entertainment_channels()
            extra_channels = hue_cfg.extra_channels()
            if not ent_channels and not extra_channels:
                return
            global_eff = eng._global_effect_from_cfg(cfg)
            group_map = eng._build_group_effect_map(cfg.groups)
            group_tr_map = eng._build_group_transition_map(cfg.groups)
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
                extra_transitions[ch.channel_id] = eng._resolve_transition(
                    ch.transition, tid, group_tr_map, global_on_ms, global_off_ms
                )
                if ch.disabled:
                    extra_targets[ch.channel_id] = {"on": False}
                    continue
                eff_power, eff_bri, eff_override, _ = eng.resolve_static_light_playback_state(
                    tid,
                    bool(ch.power),
                    int(ch.brightness),
                    ch.effect,
                    private=bool(ch.private),
                    supports_dimming=bool(ch.supports_dimming),
                    show_behavior=str(ch.show_behavior),
                )
                eff_ch = (
                    ch.model_copy(update={"power": eff_power, "brightness": eff_bri})
                    if (eff_power != ch.power or eff_bri != ch.brightness)
                    else ch
                )
                eff = eng._resolve_effect(eff_override, tid, group_map, global_eff)
                extra_targets[ch.channel_id] = self._compute_extra_static_target(eff_ch, eff, native_gb, lut)

        ent_targets: Optional[Dict[int, Dict[str, Any]]] = None
        ent_transitions: Dict[int, Tuple[int, int]] = {}
        if show_fade_out and hue_cfg.area_id and ent_channels and self.streamer.mode != "entertainment":
            # Pre-show idle fade-out: fade Entertainment + Extra Hue bulbs off together via unified
            # grouped_light multicast using each bulb's exact toggle `off_ms` before DTLS starts!
            ent_targets = {ch.channel_id: {"on": False} for ch in ent_channels}
            for ch in ent_channels:
                ent_transitions[ch.channel_id] = eng._resolve_transition(
                    ch.transition, f"hue:{ch.channel_id}", group_tr_map, global_on_ms, global_off_ms
                )
        elif (not in_show) and (not is_idle_fading) and hue_cfg.native_static_idle and hue_cfg.area_id and ent_channels:
            ent_effs = [
                eng._resolve_effect(ch.effect, f"hue:{ch.channel_id}", group_map, global_eff)
                for ch in ent_channels
            ]
            virt_ov_sync = getattr(eng, "_virtual_light_overrides", None) or {}
            has_virt_sync = bool(virt_ov_sync) and any(f"hue:{ch.channel_id}" in virt_ov_sync for ch in ent_channels)
            if (not has_virt_sync) and all(
                self._is_static_ent_channel(ch, eff) for ch, eff in zip(ent_channels, ent_effs)
            ):
                ent_targets = {}
                for ch, eff in zip(ent_channels, ent_effs):
                    ent_targets[ch.channel_id] = self._compute_static_native_target(ch, eff, native_gb, lut)
                    ent_transitions[ch.channel_id] = eng._resolve_transition(
                        ch.transition, f"hue:{ch.channel_id}", group_tr_map, global_on_ms, global_off_ms
                    )
            elif (not has_virt_sync) and len(ent_channels) > 1:
                static_pairs = [
                    (ch, eff)
                    for ch, eff in zip(ent_channels, ent_effs)
                    if self._is_static_ent_channel(ch, eff) and ch.light_id
                ]
                if static_pairs and len(static_pairs) < len(ent_channels):
                    if extra_targets is None:
                        extra_targets = {}
                    for ch, eff in static_pairs:
                        extra_targets[ch.channel_id] = self._compute_static_native_target(ch, eff, native_gb, lut)
                        extra_transitions[ch.channel_id] = eng._resolve_transition(
                            ch.transition, f"hue:{ch.channel_id}", group_tr_map, global_on_ms, global_off_ms
                        )

        force_all, force_chs = self._consume_pending_resync()
        if ent_targets is not None or extra_targets is not None:
            self.streamer.submit_native_batch(
                ent_targets=ent_targets,
                extra_targets=extra_targets,
                ent_transitions=ent_transitions if ent_targets is not None else None,
                extra_transitions=extra_transitions if extra_targets is not None else None,
                turn_on_lead_ms=hue_on_lead_ms,
                force_all=force_all,
                force_ch_ids=force_chs or None,
                urgent_commit=urgent,
            )
        elif force_all or force_chs:
            self.streamer.force_power_resync(None if force_all else force_chs)
        elif urgent and not in_show:
            self.streamer.flush_urgent_commit()

    # ------------------------------------------------------------------
    # Zero-Overhead 50 Hz Idle & Extra-Light Rendering
    # ------------------------------------------------------------------
    @staticmethod
    def _is_static_ent_channel(ch: HueChannelConfig, eff: EffectOverride) -> bool:
        """Return True when an Entertainment bulb can run in static native CLIP v2 idle mode."""
        if ch.disabled or (not ch.power):
            return True
        if eff.has_stack():
            return False
        if eff.mode in ("off", "warm_white_shimmer"):
            return True
        if eff.mode == "solid":
            return not bool(eff.solid_blink.enabled)
        return False

    @staticmethod
    def _compute_extra_static_target(
        ch: HueChannelConfig, eff: EffectOverride, global_bri: int, lut: bytes
    ) -> Dict[str, Any]:
        """Always resolve non-Entertainment extra Hue lights to a constant static color/temp (never animated)."""
        if ch.disabled or not ch.power or ch.brightness <= 0 or global_bri <= 0 or eff.mode == "off":
            return {"on": False}
        if eff.mode in ("solid", "warm_white_shimmer"):
            return HuePlugin._compute_static_native_target(ch, eff, global_bri, lut)
        eff_bri = (global_bri / 255.0) * (ch.brightness / 255.0)
        bri_pct = max(1.0, min(100.0, eff_bri * 100.0))
        if eff.mode == "shimmer":
            pal = (eff.shimmer.palette or "warm_gold").lower()
            if pal == "cool_ice":
                return {"on": True, "brightness": bri_pct, "mirek": 200}
            if pal == "custom" and eff.shimmer.base_color:
                rgb = eff.shimmer.base_color
                r0 = max(0, min(255, int(rgb[0]) if len(rgb) > 0 else 255))
                g0 = max(0, min(255, int(rgb[1]) if len(rgb) > 1 else 185))
                b0 = max(0, min(255, int(rgb[2]) if len(rgb) > 2 else 110))
                x, y, _ = rgbcct_to_hue_xy_bri(r0, g0, b0, 0.0, 0.0)
                return {"on": True, "brightness": bri_pct, "xy": (x, y)}
        # Default constant color temp for any animated room effect (Rainbow, Chase, Shimmer, Custom)
        kelvin = resolve_warm_white_kelvin(eff.warm_white)
        if (kelvin < 2000 or kelvin > 6535) and ch.supports_color:
            rl, gl, bl = kelvin_to_rgb_linear(kelvin)
            x, y, _ = rgbcct_to_hue_xy_bri(rl * 255.0, gl * 255.0, bl * 255.0, 0.0, 0.0)
            return {"on": True, "brightness": bri_pct, "xy": (x, y)}
        return {
            "on": True,
            "brightness": bri_pct,
            "mirek": max(153, min(500, int(round(1_000_000.0 / kelvin)))),
        }

    def _compute_extra_idle_targets(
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
        """Resolve all extra (non-Entertainment) Hue lights to constant static color/temp.

        Extra lights outside the Entertainment Area are NEVER animated over Zigbee CLIP v2,
        keeping their color/temp rock-steady and leaving 100% of Zigbee airtime for shows.
        """
        if not extra_channels:
            return ({}, set())
        eng = self.engine
        native_gb = raw_global_brightness
        static_lut = build_brightness_gamma_lut(native_gb, gamma)
        targets: Dict[int, Dict[str, Any]] = {}
        for ch in extra_channels:
            if ch.disabled:
                targets[ch.channel_id] = {"on": False}
                continue
            tid = f"hue:{ch.channel_id}"
            eff_power, eff_bri, eff_override, _ = eng.resolve_static_light_playback_state(
                tid,
                bool(ch.power),
                int(ch.brightness),
                ch.effect,
                private=bool(ch.private),
                supports_dimming=bool(ch.supports_dimming),
                show_behavior=str(ch.show_behavior),
            )
            eff_ch = (
                ch.model_copy(update={"power": eff_power, "brightness": eff_bri})
                if (eff_power != ch.power or eff_bri != ch.brightness)
                else ch
            )
            eff = eng._resolve_effect(eff_override, tid, group_map, global_eff)
            targets[ch.channel_id] = self._compute_extra_static_target(eff_ch, eff, native_gb, static_lut)
        return (targets, set())

    def on_idle_tick(
        self,
        cfg: AppConfig,
        t_sec: float,
        target_us: int,
        fps: int,
        interactive: bool,
        global_eff: EffectOverride,
        group_map: Dict[str, EffectOverride],
        group_tr_map: Dict[str, Tuple[Optional[int], Optional[int]]],
        global_brightness: int,
        raw_global_brightness: int,
        gamma: float,
        is_fading: bool,
        global_on_ms: int,
        global_off_ms: int,
    ) -> None:
        hue_cfg = self.config
        if not hue_cfg.enabled or not hue_cfg.channels:
            return
        if not is_fading:
            with self.engine._state_lock:
                if self.engine._mode != "idle":
                    return
        hue_due = (
            (self.streamer.mode == "native_idle" or (target_us - self._last_idle_us) >= 19_500)
            if interactive
            else (fps <= 190 or (target_us - self._last_idle_us) >= 5_000)
        )
        if not hue_due:
            return
        self._last_idle_us = target_us

        eng = self.engine
        native_gb = raw_global_brightness
        hue_on_lead_ms = int(cfg.hue_turn_on_lead_ms)
        flush_immediate = interactive

        virt_ov = getattr(eng, "_virtual_light_overrides", None) or {}
        has_virt_ent = bool(virt_ov) and any(f"hue:{ch.channel_id}" in virt_ov for ch in self._ent_channels)
        if has_virt_ent:
            self._last_static_idle_sig = None

        # Fast-skip when room is completely static in native CLIP v2 idle and config is unchanged
        # (including subsequent interactive ticks of an LED incandescent fade after tick 1 submitted Hue!).
        static_sig = (eng._cfg_rev, native_gb, round(gamma, 2), hue_on_lead_ms, global_on_ms, global_off_ms)
        if (
            not is_fading
            and not has_virt_ent
            and global_brightness == native_gb
            and self.streamer.mode in ("native_idle", "native_only")
            and self._last_static_idle_sig == static_sig
        ):
            return

        # 1. Extra Hue lights outside Entertainment Area (always native CLIP v2)
        extra_channels = self._extra_channels
        extra_targets: Optional[Dict[int, Dict[str, Any]]] = None
        extra_animated: set[int] = set()
        extra_transitions: Dict[int, Tuple[int, int]] = {}
        if extra_channels:
            extra_targets, extra_animated = self._compute_extra_idle_targets(
                hue_cfg=hue_cfg,
                extra_channels=list(extra_channels),
                t_sec=t_sec,
                global_eff=global_eff,
                group_map=group_map,
                global_brightness=global_brightness,
                raw_global_brightness=native_gb,
                gamma=gamma,
            )
            for ch in extra_channels:
                extra_transitions[ch.channel_id] = eng._resolve_transition(
                    ch.transition, f"hue:{ch.channel_id}", group_tr_map, global_on_ms, global_off_ms
                )

        # 2. Entertainment Area bulbs: native CLIP v2 during static idle, 50 Hz DTLS for effects
        channels = self._ent_channels
        n = len(channels)
        if n <= 0:
            if extra_targets is not None:
                if not is_fading:
                    with eng._state_lock:
                        if eng._mode != "idle":
                            return
                self.streamer.submit_extra_native(
                    extra_targets,
                    animated_channels=extra_animated,
                    transitions=extra_transitions,
                    turn_on_lead_ms=hue_on_lead_ms,
                )
                if not extra_animated and not is_fading and global_brightness == native_gb:
                    self._last_static_idle_sig = static_sig
                else:
                    self._last_static_idle_sig = None
            return

        now_mono = time.monotonic()
        hue_dt = (
            min(0.15, max(0.0, now_mono - self._last_fade_mono))
            if self._last_fade_mono > 0.0
            else 0.025
        )
        self._last_fade_mono = now_mono

        bulb_effs: List[EffectOverride] = [
            eng._resolve_effect(ch.effect, f"hue:{ch.channel_id}", group_map, global_eff)
            for ch in channels
        ]
        ent_transitions: Dict[int, Tuple[int, int]] = {
            ch.channel_id: eng._resolve_transition(
                ch.transition, f"hue:{ch.channel_id}", group_tr_map, global_on_ms, global_off_ms
            )
            for ch in channels
        }

        if hue_cfg.native_static_idle and (not is_fading) and (not has_virt_ent) and all(
            self._is_static_ent_channel(ch, eff) for ch, eff in zip(channels, bulb_effs)
        ):
            lut = build_brightness_gamma_lut(native_gb, gamma)
            targets: Dict[int, Dict[str, Any]] = {}
            for ch, eff in zip(channels, bulb_effs):
                tid = f"hue:{ch.channel_id}"
                is_on = bool((not ch.disabled) and ch.power and ch.brightness > 0 and native_gb > 0 and eff.mode != "off")
                eng._fader.sync_power(f"pwr:{tid}", is_on)
                eng._fader.sync_slider(f"bri:{tid}", float(ch.brightness))
                if eff.mode != "off":
                    eng._last_active_eff[tid] = eff
                targets[ch.channel_id] = self._compute_static_native_target(ch, eff, native_gb, lut)
            with eng._state_lock:
                if eng._mode != "idle":
                    return
            self.streamer.submit_native_batch(
                ent_targets=targets,
                extra_targets=extra_targets,
                extra_animated=extra_animated if extra_targets is not None else None,
                ent_transitions=ent_transitions,
                extra_transitions=extra_transitions if extra_targets is not None else None,
                turn_on_lead_ms=hue_on_lead_ms,
            )
            if not extra_animated and global_brightness == native_gb:
                self._last_static_idle_sig = static_sig
            else:
                self._last_static_idle_sig = None
            return

        self._last_static_idle_sig = None

        # Mixed animated + static idle: stream only the animated subset in a managed companion
        # Entertainment Area so static bulbs stay in true native CLIP v2 full-brightness idle.
        active_stream_subset: Optional[frozenset[int]] = None
        if hue_cfg.native_static_idle and (not is_fading) and (not has_virt_ent) and n > 1:
            static_ent_idx = [
                i for i, (ch, eff) in enumerate(zip(channels, bulb_effs))
                if self._is_static_ent_channel(ch, eff) and ch.light_id
            ]
            if static_ent_idx and len(static_ent_idx) < n:
                static_idx_set = set(static_ent_idx)
                active_stream_subset = frozenset(
                    channels[i].channel_id for i in range(n) if i not in static_idx_set
                )
                lut_s = build_brightness_gamma_lut(native_gb, gamma)
                if extra_targets is None:
                    extra_targets = {}
                for i in static_ent_idx:
                    ch_s = channels[i]
                    eff_s = bulb_effs[i]
                    extra_targets[ch_s.channel_id] = self._compute_static_native_target(ch_s, eff_s, native_gb, lut_s)
                    extra_transitions[ch_s.channel_id] = ent_transitions[ch_s.channel_id]

        if extra_targets is not None:
            if not is_fading:
                with eng._state_lock:
                    if eng._mode != "idle":
                        return
            self.streamer.submit_extra_native(
                extra_targets,
                animated_channels=extra_animated,
                transitions=extra_transitions,
                turn_on_lead_ms=hue_on_lead_ms,
            )

        # Entertainment DTLS path
        bulb_scales: List[float] = []
        render_effs: List[EffectOverride] = []
        unique_effs: Dict[int, EffectOverride] = {}
        eff_canon_id: Dict[int, int] = {}
        eff_state_owner: Dict[int, int] = {}
        for ch, eff in zip(channels, bulb_effs):
            tid = f"hue:{ch.channel_id}"
            is_on = bool((not ch.disabled) and ch.power and eff.mode != "off")
            if eff.mode != "off":
                eng._last_active_eff[tid] = eff
            on_ms, off_ms = ent_transitions[ch.channel_id]
            pwr_gain = eng._fader.step_power(
                f"pwr:{tid}", is_on, hue_dt, on_sec=on_ms / 1000.0, off_sec=off_ms / 1000.0
            )
            smooth_bri = eng._fader.step_slider(f"bri:{tid}", float(ch.brightness), hue_dt)
            scale_f = max(0.0, min(1.0, pwr_gain * (smooth_bri / 255.0)))
            bulb_scales.append(scale_f)
            r_eff = (
                eng._last_active_eff[tid]
                if (eff.mode == "off" and scale_f > 0.001 and tid in eng._last_active_eff)
                else eff
            )
            render_effs.append(r_eff)
            if scale_f > 0.001:
                rid = id(r_eff)
                if rid not in eff_canon_id:
                    canon = rid
                    for cid, existing in unique_effs.items():
                        if existing.mode == r_eff.mode and existing == r_eff:
                            canon = cid
                            break
                    eff_canon_id[rid] = canon
                    if canon == rid:
                        unique_effs[rid] = r_eff
                        eff_state_owner[rid] = ch.channel_id

        if not unique_effs and not has_virt_ent:
            zeros = [(ch.channel_id, 0.0, 0.0, 0.0, 0.0, 0.0) for ch in channels]
            if flush_immediate:
                self.streamer.flush_and_hold(zeros, active_channels=active_stream_subset)
            else:
                self.streamer.submit_frame(target_us, zeros, active_channels=active_stream_subset)
            return

        full_channels = self._full_ent_channels or [
            ch.model_copy(update={"power": True, "brightness": 255}) for ch in channels
        ]

        if len(unique_effs) == 1 and not has_virt_ent:
            sole_eff = next(iter(unique_effs.values()))
            if sole_eff.mode == "shimmer" and not sole_eff.has_stack():
                raw_f = eng.rich_shimmer_effect.render_hue_channels(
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
                    self.streamer.flush_and_hold(out_f, active_channels=active_stream_subset)
                else:
                    self.streamer.submit_frame(target_us, out_f, active_channels=active_stream_subset)
                return

        vctrl: Optional[ControllerConfig] = None
        lut: Optional[bytes] = None
        rendered_tables: Dict[int, List[Tuple[int, float, float, float, float, float]]] = {}

        for eid, eff in unique_effs.items():
            hue_skey = f"hue:ent:ch{eff_state_owner.get(eid, 0)}"
            if eff.has_stack():
                rgb_f = eng._render_effect_stack_rgb(
                    eff,
                    n,
                    t_sec,
                    fps=50,
                    target_ids=self._ent_target_ids or [f"hue:{ch.channel_id}" for ch in channels],
                    state_key=hue_skey,
                )
                bri_g = float(global_brightness)
                gam = float(gamma)
                rows_stk: List[Tuple[int, float, float, float, float, float]] = []
                for i, (ch, s) in enumerate(zip(channels, bulb_scales)):
                    if s <= 0.001 or bri_g <= 0.0:
                        rows_stk.append((ch.channel_id, 0.0, 0.0, 0.0, 0.0, 0.0))
                        continue
                    rf = float(rgb_f[i, 0])
                    gf = float(rgb_f[i, 1])
                    bf = float(rgb_f[i, 2])
                    if gam > 1.01:
                        rf = rf ** gam if rf > 0.0 else 0.0
                        gf = gf ** gam if gf > 0.0 else 0.0
                        bf = bf ** gam if bf > 0.0 else 0.0
                    sc = bri_g * s
                    rows_stk.append((ch.channel_id, rf * sc, gf * sc, bf * sc, 0.0, 0.0))
                rendered_tables[eid] = rows_stk
                continue

            if eff.mode == "shimmer":
                raw_f = eng.rich_shimmer_effect.render_hue_channels(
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
                rgb_m = eng._render_custom_effect_rgb_samples(
                    eff, self._ent_target_ids or [f"hue:{ch.channel_id}" for ch in channels], t_sec, fps=50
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

            if eff.mode in COLOR_FX_MODES:
                bri_g = float(global_brightness)
                gam = float(gamma)
                samples = render_color_fx_samples(
                    n,
                    eff.mode,
                    t_sec,
                    eff.color_fx,
                    custom_palettes=cfg.custom_palettes,
                    state_key=hue_skey,
                )
                rows_cfx: List[Tuple[int, float, float, float, float, float]] = []
                for idx, (ch, s) in enumerate(zip(channels, bulb_scales)):
                    if s <= 0.001 or bri_g <= 0.0:
                        rows_cfx.append((ch.channel_id, 0.0, 0.0, 0.0, 0.0, 0.0))
                        continue
                    rf, gf, bf = samples[idx]
                    if gam > 1.01:
                        rf = rf ** gam if rf > 0.0 else 0.0
                        gf = gf ** gam if gf > 0.0 else 0.0
                        bf = bf ** gam if bf > 0.0 else 0.0
                    sc = bri_g * s
                    rows_cfx.append((ch.channel_id, rf * sc, gf * sc, bf * sc, 0.0, 0.0))
                rendered_tables[eid] = rows_cfx
                continue

            if eff.mode == "rainbow":
                # Direct float HSV -> 16-bit CIE xy+bri (eliminates 8-bit rainbow color stepping!)
                bri_g = float(global_brightness)
                gam = float(gamma)
                denom = max(1, n)
                rows_rb: List[Tuple[int, float, float, float, float, float]] = []
                for idx, (ch, s) in enumerate(zip(channels, bulb_scales)):
                    if s <= 0.001 or bri_g <= 0.0:
                        rows_rb.append((ch.channel_id, 0.0, 0.0, 0.0, 0.0, 0.0))
                        continue
                    hue = (idx / denom + t_sec * 0.18) % 1.0
                    rf, gf, bf = colorsys.hsv_to_rgb(hue, 1.0, 1.0)
                    if gam > 1.01:
                        rf = rf ** gam
                        gf = gf ** gam
                        bf = bf ** gam
                    sc = bri_g * s
                    rows_rb.append((ch.channel_id, rf * sc, gf * sc, bf * sc, 0.0, 0.0))
                rendered_tables[eid] = rows_rb
                continue

            if eff.mode == "solid" and eff.solid_blink.enabled:
                bri_g = float(global_brightness)
                gam = float(gamma)
                sc_rgb = eff.solid_color
                r0 = max(0, min(255, sc_rgb[0] if len(sc_rgb) > 0 else 255)) / 255.0
                g0 = max(0, min(255, sc_rgb[1] if len(sc_rgb) > 1 else 190)) / 255.0
                b0 = max(0, min(255, sc_rgb[2] if len(sc_rgb) > 2 else 100)) / 255.0
                sb = eff.solid_blink
                blink_lum = STATEFUL_BLINK.step(
                    f"{hue_skey}:solid",
                    n,
                    t_sec,
                    off_chance=sb.off_chance,
                    on_chance=sb.on_chance,
                    on_speed=sb.on_speed,
                    off_speed=sb.off_speed,
                )
                rows_sb: List[Tuple[int, float, float, float, float, float]] = []
                for idx, (ch, s) in enumerate(zip(channels, bulb_scales)):
                    if s <= 0.001 or bri_g <= 0.0:
                        rows_sb.append((ch.channel_id, 0.0, 0.0, 0.0, 0.0, 0.0))
                        continue
                    bl = float(blink_lum[idx])
                    rf = r0 * bl
                    gf = g0 * bl
                    bf = b0 * bl
                    if gam > 1.01:
                        rf = rf ** gam if rf > 0.0 else 0.0
                        gf = gf ** gam if gf > 0.0 else 0.0
                        bf = bf ** gam if bf > 0.0 else 0.0
                    sc = bri_g * s
                    rows_sb.append((ch.channel_id, rf * sc, gf * sc, bf * sc, 0.0, 0.0))
                rendered_tables[eid] = rows_sb
                continue

            if vctrl is None:
                vctrl = ControllerConfig(
                    id="hue-virtual",
                    name="Hue",
                    ip="127.0.0.1",
                    fseq_start_channel=hue_cfg.fseq_start_channel,
                    strips=[StripConfig(pin=16, count=n, strip_type="fw1906", color_order="RGB", start_channel=0)],
                )
                lut = build_brightness_gamma_lut(global_brightness, gamma)

            if eff.mode == "warm_white_shimmer":
                raw = eng.shimmer_effect.render_controller(vctrl, t_sec, eff.warm_white, gamma)
            elif eff.mode == "fast_chase":
                chase_fps = float(eff.test_fps if eff.test_fps >= 10 else cfg.warm_white.fps)
                raw = render_fast_chase_controller(vctrl, t_sec, eff.test_speed, gamma, target_fps=chase_fps)
            elif eff.mode == "sync_strobe":
                raw = render_sync_strobe_controller(vctrl, t_sec, eff.test_speed)
            elif eff.mode == "chase_strobe":
                chase_fps = float(eff.test_fps if eff.test_fps >= 10 else cfg.warm_white.fps)
                raw = render_chase_strobe_controller(vctrl, t_sec, eff.test_speed, gamma, target_fps=chase_fps)
            elif eff.mode == "solid":
                raw = render_solid_controller(
                    vctrl,
                    eff.solid_color,
                    t_sec=t_sec,
                    blink=eff.solid_blink,
                    state_key=hue_skey,
                )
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
        gam_v = float(gamma)
        bri_v = float(global_brightness)
        for idx, (ch, eff) in enumerate(zip(channels, render_effs)):
            if bulb_scales[idx] <= 0.001:
                row = (ch.channel_id, 0.0, 0.0, 0.0, 0.0, 0.0)
            else:
                table = rendered_tables.get(eff_canon_id.get(id(eff), id(eff)))
                row = table[idx] if table is not None else (ch.channel_id, 0.0, 0.0, 0.0, 0.0, 0.0)
            if has_virt_ent and not ch.disabled:
                v_pix = virt_ov.get(f"hue:{ch.channel_id}")
                if v_pix is not None:
                    vr, vg, vb, vs_sc, va = v_pix
                    if gam_v > 1.01:
                        vr = vr ** gam_v if vr > 0.0 else 0.0
                        vg = vg ** gam_v if vg > 0.0 else 0.0
                        vb = vb ** gam_v if vb > 0.0 else 0.0
                    sc_v = bri_v * vs_sc
                    vr *= sc_v
                    vg *= sc_v
                    vb *= sc_v
                    if va >= 0.999:
                        row = (ch.channel_id, vr, vg, vb, 0.0, 0.0)
                    else:
                        inv = 1.0 - va
                        row = (
                            ch.channel_id,
                            row[1] * inv + vr,
                            row[2] * inv + vg,
                            row[3] * inv + vb,
                            row[4] * inv,
                            row[5] * inv,
                        )
            out.append(row)
        if flush_immediate:
            self.streamer.flush_and_hold(out, active_channels=active_stream_subset)
        else:
            self.streamer.submit_frame(target_us, out, active_channels=active_stream_subset)

    # ------------------------------------------------------------------
    # Real-Time Show, FSEQ, Sequencer & xLights Hooks
    # ------------------------------------------------------------------
    def has_active_show_lights(self) -> bool:
        return self._has_ent_channels

    def prepare_show(self) -> None:
        c = self.config
        if self._has_ent_channels and c.area_id:
            self.streamer.prepare_entertainment()

    def get_show_lead_ms(self) -> int:
        return self._show_lead_ms

    def on_fseq_frame(
        self,
        raw_frame: bytes,
        target_us: int,
        global_brightness: int,
        gamma: float,
        flush_immediate: bool = False,
    ) -> None:
        if not self._has_ent_channels:
            return
        hue_cfg = self.config
        ent_channels = self._ent_channels
        lut = build_brightness_gamma_lut(global_brightness, gamma)
        raw_len = len(raw_frame)
        fseq_bpp = hue_cfg.fseq_channels_per_bulb()
        auto_w = hue_cfg.fseq_mode == "rgb_auto_white"
        native_cct = hue_cfg.fseq_mode == "native"
        out: List[Tuple[int, float, float, float, float, float]] = []
        for idx, ch in enumerate(ent_channels):
            if ch.disabled or not ch.power or ch.brightness <= 0:
                out.append((ch.channel_id, 0.0, 0.0, 0.0, 0.0, 0.0))
                continue
            cb = ch.brightness / 255.0
            start_1b = (
                ch.fseq_start_channel
                if ch.fseq_start_channel > 0
                else (hue_cfg.fseq_start_channel + idx * fseq_bpp)
            )
            off = max(0, start_1b - 1)
            if native_cct and off + 4 < raw_len:
                r = lut[raw_frame[off]] * cb
                g = lut[raw_frame[off + 1]] * cb
                b = lut[raw_frame[off + 2]] * cb
                ww = lut[raw_frame[off + 3]] * cb
                cw = lut[raw_frame[off + 4]] * cb
                out.append((ch.channel_id, r, g, b, ww, cw))
            elif (not native_cct) and off + 2 < raw_len:
                r0 = raw_frame[off]
                g0 = raw_frame[off + 1]
                b0 = raw_frame[off + 2]
                if auto_w:
                    w0 = r0 if r0 < g0 else g0
                    if b0 < w0:
                        w0 = b0
                    r = lut[r0 - w0] * cb
                    g = lut[g0 - w0] * cb
                    b = lut[b0 - w0] * cb
                    ww = lut[w0] * cb
                    cw = lut[int(w0 * 0.65)] * cb
                else:
                    r = lut[r0] * cb
                    g = lut[g0] * cb
                    b = lut[b0] * cb
                    ww = 0.0
                    cw = 0.0
                out.append((ch.channel_id, r, g, b, ww, cw))
            else:
                out.append((ch.channel_id, 0.0, 0.0, 0.0, 0.0, 0.0))
        if flush_immediate:
            self.streamer.flush_and_hold(out)
        else:
            self.streamer.submit_frame(target_us, out)

    def get_show_layout_lights(self) -> List[ShowLayoutLight]:
        hue_cfg = self.config
        if not hue_cfg.enabled:
            return []
        ent = hue_cfg.entertainment_channels()
        if not ent:
            return []
        bpp = hue_cfg.fseq_channels_per_bulb()
        out: List[ShowLayoutLight] = []
        for idx, ch in enumerate(ent):
            start_1b = (
                ch.fseq_start_channel
                if ch.fseq_start_channel > 0
                else (hue_cfg.fseq_start_channel + idx * bpp)
            )
            out.append(
                ShowLayoutLight(
                    id=f"hue:{ch.channel_id}",
                    name=ch.name,
                    kind="hue",
                    channel_id=ch.channel_id,
                    fseq_start_channel=start_1b,
                    fseq_bpp=bpp,
                    private=bool(ch.private),
                    is_point_light=True,
                )
            )
        return out

    def match_xlights_start_channel(
        self,
        start_channel: int,
        layout_targets: Dict[str, Any],
    ) -> Optional[Tuple[str, str]]:
        hue_cfg = self.config
        if not hue_cfg.enabled:
            return None
        bpp = hue_cfg.fseq_channels_per_bulb()
        for hi, ch in enumerate(hue_cfg.entertainment_channels()):
            ch_sc = (
                ch.fseq_start_channel
                if ch.fseq_start_channel > 0
                else (hue_cfg.fseq_start_channel + hi * bpp)
            )
            key = f"hue:{ch.channel_id}"
            if ch_sc == start_channel and key in layout_targets:
                return (key, "start_channel")
        return None

    # ------------------------------------------------------------------
    # REST API & Guest Mode RBAC
    # ------------------------------------------------------------------
    def build_router(self, ws_hub: Any) -> Optional[APIRouter]:
        from .routes import create_hue_router

        return create_hue_router(self, ws_hub)

    def guest_get_paths(self) -> Tuple[str, ...]:
        return ("/api/hue/status",)

    def guest_patch_patterns(self) -> Tuple[re.Pattern[str], ...]:
        return (re.compile(r"^/api/hue/channels/\d+$"),)

    async def handle_ws_patch(
        self,
        payload: Dict[str, Any],
        is_guest: bool,
        ws_hub: Any,
        sender: Any,
    ) -> Dict[str, Any]:
        import asyncio
        from .routes import HueChannelPatch

        ch_id = int(payload.get("channel_id", 0))
        req = HueChannelPatch(**{k: v for k, v in payload.items() if k != "channel_id"})
        if is_guest:
            if (
                req.name is not None
                or req.private is not None
                or req.visibility is not None
                or req.disabled is not None
                or req.transition is not None
                or req.clear_transition
                or req.show_behavior is not None
            ):
                raise PermissionError("Guest Mode cannot rename Hue lights, change privacy, or edit fade/show settings")
            h_cur = self.get_config_snapshot()
            ch_cur = next((c for c in h_cur.channels if c.channel_id == ch_id), None)
            if ch_cur is not None and ch_cur.private:
                raise PermissionError("This light is private")
        kw = dict(
            channel_id=ch_id,
            power=req.power,
            brightness=req.brightness,
            name=req.name,
            effect=req.effect,
            clear_effect=req.clear_effect,
            transition=req.transition,
            clear_transition=req.clear_transition,
            private=req.private,
            visibility=req.visibility,
            disabled=req.disabled,
            show_behavior=req.show_behavior,
            defer_save=req.live,
        )
        saved = self.update_channel(**kw) if req.live else await asyncio.to_thread(self.update_channel, **kw)
        await ws_hub.broadcast_event("state_changed", {"scope": "hue"}, exclude=sender if req.live else None)
        ch_list = [
            self._channel_dict_with_playback_overlay(c)
            for c in saved.channels
            if (not is_guest) or (c.visibility != "invisible")
        ]
        return {"ok": True, "channels": ch_list}
