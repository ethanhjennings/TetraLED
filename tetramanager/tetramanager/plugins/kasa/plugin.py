"""TP-Link Kasa / Tapo LAN Light Provider Plugin for TetraManager."""

from __future__ import annotations

import logging
import os
import re
import threading
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

from fastapi import APIRouter

from ...ddp_streamer import build_brightness_gamma_lut
from ...effects import (
    render_chase_strobe_controller,
    render_color_fx_controller,
    render_fast_chase_controller,
    render_rainbow_controller,
    render_solid_controller,
    render_sync_strobe_controller,
)
from ...effects import resolve_warm_white_kelvin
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
from ...plugin_host import LightProviderPlugin, PluginMetadata
from .manager import KASA_AVAILABLE, KasaManager, rgb_to_kasa_hsv, warmth_to_kelvin
from .models import KasaConfig, KasaDeviceConfig

if TYPE_CHECKING:
    from ...engine import ShowEngine


class KasaPlugin(LightProviderPlugin):
    meta = PluginMetadata(
        id="kasa",
        name="TP-Link Kasa Lights & Plugs",
        description=(
            "Local LAN control for TP-Link Kasa dimmers, smart plugs, switches & bulbs "
            "(XOR + KLAP). Home, Groups, Scenes & gentle ambient only — strictly excluded from shows."
        ),
        version="1.0.0",
        member_prefix="kasa",
        capabilities=("LAN Discovery", "Home & Groups", "Ambient", "Non-Show"),
        supports_realtime_show=False,
        ui_script_path=os.path.join(os.path.dirname(__file__), "ui.js"),
        ws_scopes=("kasa",),
    )

    def __init__(self, engine: "ShowEngine") -> None:
        super().__init__(engine)
        self.config: KasaConfig = KasaConfig()
        self._last_idle_us: int = 0
        self._active_devs: Tuple[KasaDeviceConfig, ...] = ()
        self._ws_hub: Any = None
        self._resync_lock = threading.Lock()
        self._pending_force_all: bool = False
        self._pending_force_ids: set[str] = set()
        self._pending_poll_before_apply: bool = False
        self.manager = KasaManager(
            get_kasa_config=self.get_config_snapshot,
            get_credentials=self.get_credentials,
            on_external_state=self._handle_external_state_changes,
        )

    def _queue_force_resync(
        self,
        device_ids: Optional[set[str]] = None,
        *,
        poll_before_apply: bool = False,
    ) -> None:
        with self._resync_lock:
            if device_ids is None:
                self._pending_force_all = True
                self._pending_force_ids.clear()
            elif not self._pending_force_all:
                self._pending_force_ids.update(str(d) for d in device_ids)
            if poll_before_apply:
                self._pending_poll_before_apply = True

    def _consume_pending_resync(self) -> Tuple[bool, set[str], bool]:
        with self._resync_lock:
            fall = self._pending_force_all
            fids = set(self._pending_force_ids)
            pba = self._pending_poll_before_apply
            self._pending_force_all = False
            self._pending_force_ids.clear()
            self._pending_poll_before_apply = False
        return (fall, fids, pba)

    def poll_now_sync(self, wait_timeout: float = 2.5) -> int:
        return self.manager.request_poll_now(wait_timeout=wait_timeout)

    def _broadcast_kasa_changed(self, *, admin_only: bool = False) -> None:
        hub = self._ws_hub
        if hub is not None and hasattr(hub, "push_event_from_thread"):
            hub.push_event_from_thread("state_changed", {"scope": "kasa"}, admin_only=admin_only)

    def _refresh_hot_cache(self) -> None:
        self._active_devs = tuple(
            d for d in self.config.devices if d.ip and not d.unsupported_reason
        )

    def check_available(self) -> Tuple[bool, str]:
        if KASA_AVAILABLE:
            return (True, "")
        return (False, "python-kasa is not installed in the TetraManager Python environment")

    def get_credentials(self) -> Tuple[str, str]:
        sec = self.engine.security.get_plugin_secrets("kasa")
        return sec.get("username", "").strip(), sec.get("password", "")

    def get_credentials_public_status(self) -> Dict[str, Any]:
        u, p = self.get_credentials()
        return {
            "username": u,
            "has_password": bool(p),
            "has_credentials": bool(u and p),
        }

    def set_credentials(
        self,
        username: Optional[str] = None,
        password: Optional[str] = None,
        clear: bool = False,
    ) -> Dict[str, Any]:
        if clear:
            self.engine.security.clear_plugin_secrets("kasa")
        else:
            upd: Dict[str, Optional[str]] = {}
            if username is not None:
                upd["username"] = str(username).strip()
            if password is not None and str(password) != "":
                upd["password"] = str(password)
            if upd:
                self.engine.security.set_plugin_secrets("kasa", upd)
        self.manager.notify_config_changed()
        return self.get_credentials_public_status()

    def load_config(self, raw: Optional[Dict[str, Any]]) -> None:
        if isinstance(raw, dict) and raw:
            try:
                self.config = KasaConfig(**raw)
            except Exception:
                self.config = KasaConfig()
        else:
            self.config = KasaConfig()
        self._refresh_hot_cache()

    def dump_config(self) -> Dict[str, Any]:
        return self.config.model_dump()

    def reset_config(self) -> None:
        self.config = KasaConfig()
        self._last_idle_us = 0
        self._refresh_hot_cache()

    def has_saved_config(self) -> bool:
        u, p = self.get_credentials()
        return bool(self.config.devices or u or p)

    def start(self) -> None:
        self._last_idle_us = 0
        self.manager.start()

    def stop(self) -> None:
        self.manager.stop()

    def get_status(self) -> Dict[str, Any]:
        return self.manager.get_status()

    def get_config_snapshot(self) -> KasaConfig:
        with self.engine._cfg_lock:
            return self.config.model_copy(deep=True)

    def _device_dict_with_playback_overlay(self, dev: KasaDeviceConfig, strip_ip: bool = False) -> Dict[str, Any]:
        d = dev.model_dump()
        if strip_ip:
            d["ip"] = ""
        if dev.disabled:
            d["power"] = False
            d["playback_status"] = ""
            return d
        eff_power, eff_bri, eff_eff, pstat = self.engine.resolve_static_light_playback_state(
            f"kasa:{dev.id}",
            bool(dev.power),
            int(dev.brightness),
            dev.effect,
            private=bool(dev.private),
            supports_dimming=bool(dev.supports_dimming),
            show_behavior=str(dev.show_behavior),
        )
        d["power"] = eff_power
        d["brightness"] = eff_bri
        d["effect"] = eff_eff.model_dump() if eff_eff is not None else None
        d["playback_status"] = pstat
        return d

    def redact_config_for_admin(self, raw: Dict[str, Any]) -> Dict[str, Any]:
        k = self.get_config_snapshot()
        out = k.model_dump()
        out["devices"] = [self._device_dict_with_playback_overlay(d, strip_ip=False) for d in k.devices]
        return out

    def redact_config_for_guest(self, raw: Dict[str, Any]) -> Dict[str, Any]:
        k = self.get_config_snapshot()
        out = k.model_dump()
        out["devices"] = [
            self._device_dict_with_playback_overlay(d, strip_ip=True)
            for d in k.devices
            if d.visibility != "invisible"
        ]
        return out

    # ------------------------------------------------------------------
    # Config & Device Mutators (persist into engine.config.plugin_configs)
    # ------------------------------------------------------------------
    def update_config(self, updates: dict) -> KasaConfig:
        with self.engine._cfg_lock:
            prev_by_id = {d.id: d for d in self.config.devices}
            merged = self.config.model_dump()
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
                if dev.show_behavior == "global" and prev is not None and prev.show_behavior != "global":
                    dev.show_behavior = prev.show_behavior
                if dev.animate_behavior == "global" and prev is not None and prev.animate_behavior != "global":
                    dev.animate_behavior = prev.animate_behavior
                if self.engine._playback_static_active and prev is not None:
                    dev.power = prev.power
                    dev.brightness = prev.brightness
                    dev.effect = prev.effect.model_copy(deep=True) if prev.effect is not None else None
            self.config = new_kasa
            self._refresh_hot_cache()
            self.on_config_persisted()
            self.engine._sync_auto_groups_unlocked(self.engine.config)
            self.engine._save_config_obj(self.engine.config)
            saved = self.config.model_copy(deep=True)
        self.manager.notify_config_changed()
        self.sync_static_snapshot()
        return saved

    def update_device(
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
        visibility: Optional[str] = None,
        disabled: Optional[bool] = None,
        show_behavior: Optional[str] = None,
        animate_behavior: Optional[str] = None,
        defer_save: bool = False,
    ) -> KasaConfig:
        needs_persist = False
        rev = 0
        payload = None
        with self.engine._cfg_lock:
            dev = next((d for d in self.config.devices if d.id == device_id), None)
            if dev is None:
                raise KeyError(f"Kasa device '{device_id}' not found")

            if name is not None:
                dev.name = str(name).strip() or dev.name
                needs_persist = True
            if clear_transition or transition is not None:
                dev.transition = self.engine._normalize_transition(transition, clear_transition)
                needs_persist = True
            if apply_visibility_update(dev, visibility, private):
                needs_persist = True
            if disabled is not None:
                dev.disabled = bool(disabled)
                if dev.disabled:
                    dev.power = False
                    if self.engine._playback_static_active:
                        with self.engine._state_lock:
                            self.engine._playback_static_overrides.pop(f"kasa:{device_id}", None)
                            self.engine._playback_static_rev += 1
                needs_persist = True
            if dev.disabled and (power is True or brightness is not None):
                raise ValueError("This light is disabled")
            if show_behavior is not None and show_behavior in ("global", "turn_off", "dim", "keep"):
                dev.show_behavior = show_behavior  # type: ignore[assignment]
                needs_persist = True
                if self.engine._playback_static_active:
                    with self.engine._state_lock:
                        self.engine._playback_static_overrides.pop(f"kasa:{device_id}", None)
                        self.engine._playback_static_rev += 1
            if animate_behavior is not None and animate_behavior in ("global", "static", "animate"):
                dev.animate_behavior = animate_behavior  # type: ignore[assignment]
                needs_persist = True

            managed_static = self.engine.is_static_light_managed_by_playback(
                private=bool(dev.private),
                show_behavior=str(dev.show_behavior),
            )
            has_live_edit = (power is not None) or (brightness is not None) or clear_effect or (effect is not None)
            if managed_static and has_live_edit:
                norm_eff = self.engine._normalize_effect(effect, clear_effect) if (clear_effect or effect is not None) else None
                self.engine.set_playback_static_override(
                    f"kasa:{device_id}",
                    power=power,
                    brightness=brightness if dev.supports_dimming else None,
                    effect=norm_eff,
                    clear_effect=clear_effect or (effect is not None and norm_eff is None),
                )
            else:
                if power is not None:
                    dev.power = bool(power)
                    needs_persist = True
                if brightness is not None:
                    dev.brightness = max(0, min(255, int(brightness)))
                    needs_persist = True
                if clear_effect or effect is not None:
                    dev.effect = self.engine._normalize_effect(effect, clear_effect)
                    needs_persist = True

            if needs_persist:
                self.on_config_persisted()
                rev, payload = self.engine._next_config_payload_unlocked(self.engine.config, defer_save=defer_save)
            saved = self.config.model_copy(deep=True)
        if power is not None or disabled is True:
            self._queue_force_resync({device_id})
        self.sync_static_snapshot()
        if needs_persist:
            self.engine._persist_config_payload(rev, payload, defer_save=defer_save)
        return saved

    def delete_device(self, device_id: str) -> bool:
        with self.engine._cfg_lock:
            before = len(self.config.devices)
            self.config.devices = [d for d in self.config.devices if d.id != device_id]
            changed = len(self.config.devices) != before
            if changed:
                self._refresh_hot_cache()
                self.on_config_persisted()
                self.engine._sync_auto_groups_unlocked(self.engine.config)
                self.engine._save_config_obj(self.engine.config)
        if changed:
            self.manager.notify_config_changed()
        return changed

    # ------------------------------------------------------------------
    # Cross-Cutting Room Inventory, Groups, Privacy, Scenes & Master Power
    # ------------------------------------------------------------------
    def get_private_member_ids(self) -> set[str]:
        return {f"kasa:{d.id}" for d in self.config.devices if d.private}

    def get_invisible_member_ids(self) -> set[str]:
        return {f"kasa:{d.id}" for d in self.config.devices if d.visibility == "invisible"}

    def get_auto_group_specs(self) -> List[Tuple[str, str, str, List[str]]]:
        if not self.config.enabled or not self.config.devices:
            return []
        active_kasa = [d for d in self.config.devices if not d.unsupported_reason]
        if not active_kasa:
            return []
        kasa_all = [f"kasa:{d.id}" for d in active_kasa]
        return [("kasa_all", "auto_kasa_all", "Kasa Lights", kasa_all)]

    def count_custom_effects(self, exclude_private: bool = False) -> int:
        n = 0
        for kd in self.config.devices:
            if exclude_private and kd.private:
                continue
            if kd.effect is not None and kd.effect.mode and kd.effect.mode != "global":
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
        if len(parts) != 2 or parts[0] != "kasa":
            return False
        did = parts[1]
        kd = next((d for d in self.config.devices if d.id == did), None)
        if kd is None:
            return False
        if kd.disabled:
            kd.power = False
            if clear_effect:
                kd.effect = None
            if clear_transition:
                kd.transition = None
            if persist and (clear_effect or clear_transition):
                self.on_config_persisted()
            return False
        if self.engine.is_static_light_managed_by_playback(
            private=bool(kd.private), show_behavior=str(kd.show_behavior)
        ):
            if power is not None or (brightness is not None and kd.supports_dimming) or clear_effect:
                self.engine.set_playback_static_override(
                    member_id,
                    power=power,
                    brightness=brightness if kd.supports_dimming else None,
                    clear_effect=clear_effect,
                )
            if power is not None:
                self._queue_force_resync({did})
            if clear_transition:
                kd.transition = None
                if persist:
                    self.on_config_persisted()
            return True
        if power is not None:
            kd.power = bool(power)
            self._queue_force_resync({did})
        if brightness is not None and kd.supports_dimming:
            kd.brightness = max(0, min(255, int(brightness)))
        if clear_effect:
            kd.effect = None
        if clear_transition:
            kd.transition = None
        if persist:
            self.on_config_persisted()
        return True

    def reset_effect_overrides(self, guest_mode: bool = False) -> None:
        for kd in self.config.devices:
            if guest_mode and kd.private:
                continue
            kd.effect = None
        self.on_config_persisted()

    def get_member_power_states(self, guest_mode: bool = False) -> Dict[str, bool]:
        if not self.config.enabled or not self.config.devices:
            return {}
        return {
            f"kasa:{kd.id}": bool(kd.power)
            for kd in self.config.devices
            if not kd.unsupported_reason and not (guest_mode and kd.private) and not kd.disabled
        }

    def set_master_power(self, power: bool, guest_mode: bool = False) -> None:
        target_on = bool(power)
        for kd in self.config.devices:
            if kd.unsupported_reason:
                continue
            if (guest_mode and kd.private) or kd.disabled:
                if kd.disabled:
                    kd.power = False
                continue
            if target_on and self.engine.is_static_light_managed_by_playback(
                private=bool(kd.private), show_behavior=str(kd.show_behavior)
            ):
                self.engine.set_playback_static_override(f"kasa:{kd.id}", power=True)
                continue
            kd.power = target_on
        self.on_config_persisted()
        self._queue_force_resync()

    def restore_power_states(self, memory: Dict[str, bool], guest_mode: bool = False) -> int:
        lit = 0
        for kd in self.config.devices:
            if kd.unsupported_reason:
                continue
            if (guest_mode and kd.private) or kd.disabled:
                if kd.disabled:
                    kd.power = False
                continue
            want = bool(memory.get(f"kasa:{kd.id}", False))
            kd.power = want
            if want:
                lit += 1
        self.on_config_persisted()
        self._queue_force_resync()
        return lit

    def capture_scene_lights(self) -> Dict[str, SceneLightState]:
        out: Dict[str, SceneLightState] = {}
        for kd in self.config.devices:
            out[f"kasa:{kd.id}"] = SceneLightState(
                power=bool(kd.power),
                brightness=int(kd.brightness),
                effect=kd.effect.model_copy(deep=True) if kd.effect else None,
            )
        return out

    def activate_scene_lights(
        self,
        lights: Dict[str, SceneLightState],
        guest_mode: bool = False,
    ) -> None:
        for kd in self.config.devices:
            if (guest_mode and kd.private) or kd.disabled:
                if kd.disabled:
                    kd.power = False
                continue
            ls = lights.get(f"kasa:{kd.id}")
            if ls is not None:
                kd.power = bool(ls.power)
                if kd.supports_dimming:
                    kd.brightness = max(0, min(255, int(ls.brightness)))
                kd.effect = ls.effect.model_copy(deep=True) if ls.effect else None
            else:
                kd.effect = None
        self.on_config_persisted()
        self._queue_force_resync()

    def on_playback_static_state_changed(self, active: bool) -> None:
        """Force-resync Kasa devices on playback enter/exit; pre-poll on enter when polling is enabled."""
        if not self.config.enabled or not self.config.devices:
            return
        self._queue_force_resync(poll_before_apply=bool(active and self.config.poll_enabled))
        self.sync_static_snapshot()

    def _handle_external_state_changes(
        self,
        changes: Dict[str, Dict[str, Any]],
        is_pre_playback_snapshot: bool,
    ) -> None:
        """Reconcile physically toggled Kasa devices (wall paddle / Kasa app) with TetraManager & UI."""
        if not changes:
            return
        eng = self.engine
        needs_persist = False
        needs_snapshot = False
        any_ui_change = False
        changed_private_flags: List[bool] = []
        enforce_ids: set[str] = set()
        rev = 0
        payload = None

        with eng._cfg_lock:
            cfg = eng.config
            global_eff = eng._global_effect_from_cfg(cfg)
            group_map = eng._build_group_effect_map(cfg.groups)
            native_gb = int(cfg.global_brightness)
            policy = str(self.config.show_manual_switch_policy or "override")
            dev_by_id = {d.id: d for d in self.config.devices}

            for did, obs in changes.items():
                dev = dev_by_id.get(did)
                if dev is None or dev.unsupported_reason:
                    continue
                obs_on = bool(obs.get("on", False))
                obs_bri_pct = obs.get("brightness")

                new_dev_bri: Optional[int] = None
                if obs_on and dev.supports_dimming and obs_bri_pct is not None:
                    pct_clamped = max(1, min(100, int(obs_bri_pct)))
                    eff = eng._resolve_effect(dev.effect, f"kasa:{dev.id}", group_map, global_eff)
                    scale_f = native_gb / 255.0
                    if eff.mode == "warm_white_shimmer":
                        scale_f *= eff.warm_white.brightness / 255.0
                    elif eff.mode == "solid":
                        sc = eff.solid_color or [255, 190, 100]
                        _, _, v = rgb_to_kasa_hsv(
                            sc[0] if len(sc) > 0 else 255,
                            sc[1] if len(sc) > 1 else 190,
                            sc[2] if len(sc) > 2 else 100,
                        )
                        scale_f *= v / 100.0
                    if scale_f > 0.05 and eff.mode != "off":
                        new_dev_bri = max(1, min(255, int(round((pct_clamped / 100.0) / scale_f * 255.0))))
                    else:
                        new_dev_bri = max(1, min(255, int(round(pct_clamped * 2.55))))

                observed_target: Dict[str, Any] = {"on": obs_on}
                if obs_on and dev.supports_dimming and obs_bri_pct is not None:
                    observed_target["brightness"] = max(1, min(100, int(obs_bri_pct)))

                managed = eng.is_static_light_managed_by_playback(
                    private=bool(dev.private),
                    show_behavior=str(dev.show_behavior),
                )

                if dev.disabled:
                    dev.power = False
                    self.manager.record_observed_state(did, observed_target)
                    if obs_on:
                        enforce_ids.add(did)
                        logger.info("Kasa disabled device '%s' was turned on physically; enforcing OFF", dev.name)
                    continue

                if is_pre_playback_snapshot:
                    # Capture pre-show physical baseline BEFORE forced playback turn_off/dim!
                    dev.power = obs_on
                    if new_dev_bri is not None:
                        dev.brightness = new_dev_bri
                    self.manager.record_observed_state(did, observed_target)
                    needs_persist = True
                    needs_snapshot = True
                    any_ui_change = True
                    changed_private_flags.append(dev.visibility == "invisible")
                    logger.info(
                        "Kasa pre-show poll captured physical state for '%s' (on=%s%s)",
                        dev.name,
                        obs_on,
                        f", bri={obs_bri_pct}%" if (obs_on and obs_bri_pct is not None) else "",
                    )
                elif managed:
                    if policy == "override":
                        eng.set_playback_static_override(
                            f"kasa:{dev.id}",
                            power=obs_on,
                            brightness=new_dev_bri if (obs_on and dev.supports_dimming) else None,
                        )
                        self.manager.record_observed_state(did, observed_target)
                        needs_snapshot = True
                        any_ui_change = True
                        changed_private_flags.append(dev.visibility == "invisible")
                        logger.info(
                            "Kasa mid-show physical switch override for '%s' (on=%s)",
                            dev.name,
                            obs_on,
                        )
                    else:
                        # Enforce playback rule: record physical state and force re-apply turn_off/dim
                        self.manager.record_observed_state(did, observed_target)
                        enforce_ids.add(did)
                        logger.info(
                            "Kasa mid-show physical switch detected on '%s' (on=%s); enforcing playback rule",
                            dev.name,
                            obs_on,
                        )
                else:
                    dev.power = obs_on
                    if new_dev_bri is not None:
                        dev.brightness = new_dev_bri
                    self.manager.record_observed_state(did, observed_target)
                    needs_persist = True
                    needs_snapshot = True
                    any_ui_change = True
                    changed_private_flags.append(dev.visibility == "invisible")
                    logger.info(
                        "Kasa physical state synced for '%s' (on=%s%s)",
                        dev.name,
                        obs_on,
                        f", bri={obs_bri_pct}%" if (obs_on and obs_bri_pct is not None) else "",
                    )

            if needs_persist:
                self._refresh_hot_cache()
                self.on_config_persisted()
                rev, payload = eng._next_config_payload_unlocked(eng.config, defer_save=True)

        if enforce_ids:
            self._queue_force_resync(enforce_ids)
            needs_snapshot = True
        if needs_snapshot:
            self.sync_static_snapshot()
        if needs_persist:
            eng._persist_config_payload(rev, payload, defer_save=True)
        if any_ui_change:
            all_private = bool(changed_private_flags) and all(changed_private_flags)
            self._broadcast_kasa_changed(admin_only=all_private)

    # ------------------------------------------------------------------
    # Static Snapshot & Ambient Idle Rendering (Strictly Non-Show)
    # ------------------------------------------------------------------
    @staticmethod
    def _compute_static_target(
        dev: KasaDeviceConfig,
        eff: EffectOverride,
        native_gb: int,
    ) -> Dict[str, Any]:
        is_on = bool((not dev.disabled) and dev.power and native_gb > 0 and eff.mode != "off")
        if not is_on:
            return {"on": False}
        if not dev.supports_dimming:
            return {"on": True}
        if dev.brightness <= 0:
            return {"on": False}

        if eff.mode == "warm_white_shimmer":
            eff_bri = (eff.warm_white.brightness / 255.0) * (native_gb / 255.0) * (dev.brightness / 255.0)
            if eff_bri <= 0.005:
                return {"on": False}
            out: Dict[str, Any] = {"on": True, "brightness": max(1, min(100, int(round(eff_bri * 100.0))))}
            if dev.supports_ct:
                kelvin = resolve_warm_white_kelvin(eff.warm_white)
                out["kelvin"] = max(dev.min_kelvin, min(dev.max_kelvin, int(kelvin)))
            return out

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
            out["kelvin"] = (
                dev.max_kelvin
                if (r0 == g0 == b0)
                else warmth_to_kelvin(0.55, dev.min_kelvin, dev.max_kelvin)
            )
        return out

    @staticmethod
    def _can_animate_device(kasa_cfg: KasaConfig, dev: KasaDeviceConfig) -> bool:
        """Return whether a Kasa device may animate during animated idle modes/scenes.

        Plain relay plugs (`supports_dimming=False`) never animate to avoid relay chatter.
        Dimmers and bulbs stay static by default (`allow_animations=False`) even inside
        animated scenes unless opted in globally or via `animate_behavior="animate"`.
        """
        if not dev.supports_dimming:
            return False
        beh = str(getattr(dev, "animate_behavior", "global") or "global")
        if beh == "animate":
            return True
        if beh == "static":
            return False
        return bool(kasa_cfg.allow_animations)

    @classmethod
    def _compute_steady_target(
        cls,
        dev: KasaDeviceConfig,
        eff: EffectOverride,
        native_gb: int,
    ) -> Dict[str, Any]:
        """Compute the steady (non-animated) LAN target for a Kasa device."""
        if (
            (not dev.supports_dimming)
            or eff.mode in ("off", "solid", "warm_white_shimmer")
            or (not dev.power)
            or native_gb <= 0
        ):
            return cls._compute_static_target(dev, eff, native_gb)
        eff_bri_f = (native_gb / 255.0) * (dev.brightness / 255.0)
        if eff_bri_f <= 0.005:
            return {"on": False}
        t_item: Dict[str, Any] = {
            "on": True,
            "brightness": max(1, min(100, int(round(eff_bri_f * 100.0)))),
        }
        if dev.supports_ct:
            t_item["kelvin"] = warmth_to_kelvin(eff.warm_white.warmth, dev.min_kelvin, dev.max_kelvin)
        return t_item

    def sync_static_snapshot(self, urgent: bool = False) -> None:
        eng = self.engine
        with eng._cfg_lock:
            cfg = eng.config
            kasa_cfg = self.config
            active_devs = [d for d in kasa_cfg.devices if d.ip and not d.unsupported_reason]
            if not kasa_cfg.enabled or not active_devs:
                return
            global_eff = eng._global_effect_from_cfg(cfg)
            group_map = eng._build_group_effect_map(cfg.groups)
            group_tr_map = eng._build_group_transition_map(cfg.groups)
            global_on_ms = int(cfg.power_on_ms)
            global_off_ms = int(cfg.power_off_ms)
            native_gb = cfg.global_brightness

        targets: Dict[str, Dict[str, Any]] = {}
        transitions: Dict[str, Tuple[int, int]] = {}
        for dev in active_devs:
            tid = f"kasa:{dev.id}"
            transitions[dev.id] = eng._resolve_transition(
                dev.transition, tid, group_tr_map, global_on_ms, global_off_ms
            )
            if dev.disabled:
                targets[dev.id] = {"on": False}
                continue
            eff_power, eff_bri, eff_override, _ = eng.resolve_static_light_playback_state(
                tid,
                bool(dev.power),
                int(dev.brightness),
                dev.effect,
                private=bool(dev.private),
                supports_dimming=bool(dev.supports_dimming),
                show_behavior=str(dev.show_behavior),
            )
            eff_dev = (
                dev.model_copy(update={"power": eff_power, "brightness": eff_bri})
                if (eff_power != dev.power or eff_bri != dev.brightness)
                else dev
            )
            eff = eng._resolve_effect(eff_override, tid, group_map, global_eff)
            targets[dev.id] = self._compute_steady_target(eff_dev, eff, native_gb)
        force_all, force_ids, poll_before_apply = self._consume_pending_resync()
        self.manager.submit_targets(
            targets,
            transitions=transitions,
            force_all=force_all,
            force_ids=force_ids or None,
            poll_before_apply=poll_before_apply,
        )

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
        kasa_cfg = self.config
        if not kasa_cfg.enabled or not kasa_cfg.devices:
            return
        if (target_us - self._last_idle_us) < 95_000:
            return
        self._last_idle_us = target_us

        active_devs = self._active_devs
        if not active_devs:
            return
        eng = self.engine
        with eng._state_lock:
            if eng._mode != "idle":
                return
        native_gb = raw_global_brightness
        targets: Dict[str, Dict[str, Any]] = {}
        animated_items: List[Tuple[int, KasaDeviceConfig, EffectOverride]] = []

        for idx, dev in enumerate(active_devs):
            if dev.disabled:
                targets[dev.id] = {"on": False}
                continue
            tid = f"kasa:{dev.id}"
            eff_power, eff_bri, eff_override, _ = eng.resolve_static_light_playback_state(
                tid,
                bool(dev.power),
                int(dev.brightness),
                dev.effect,
                private=bool(dev.private),
                supports_dimming=bool(dev.supports_dimming),
                show_behavior=str(dev.show_behavior),
            )
            eff_dev = (
                dev.model_copy(update={"power": eff_power, "brightness": eff_bri})
                if (eff_power != dev.power or eff_bri != dev.brightness)
                else dev
            )
            eff = eng._resolve_effect(eff_override, tid, group_map, global_eff)
            is_on = bool((not eff_dev.disabled) and eff_dev.power and native_gb > 0 and eff.mode != "off")
            is_static_eff = (
                (not eff.has_stack())
                and (
                    eff.mode in ("off", "warm_white_shimmer")
                    or (eff.mode == "solid" and not bool(eff.solid_blink.enabled))
                )
            )
            if (
                (not is_on)
                or (not self._can_animate_device(kasa_cfg, eff_dev))
                or is_static_eff
            ):
                targets[dev.id] = self._compute_steady_target(eff_dev, eff, native_gb)
            else:
                animated_items.append((idx, eff_dev, eff))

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
            unique_effs: Dict[int, EffectOverride] = {}
            eff_state_owner: Dict[int, str] = {}
            for _, d_item, e_item in animated_items:
                eid_k = id(e_item)
                if eid_k not in unique_effs:
                    unique_effs[eid_k] = e_item
                    eff_state_owner[eid_k] = d_item.id

            for eid, eff in unique_effs.items():
                kasa_skey = f"kasa:{eff_state_owner.get(eid, 'anim')}"
                if eff.has_stack():
                    rgb_f = eng._render_effect_stack_rgb(
                        eff,
                        n_anim,
                        t_sec,
                        fps=20,
                        target_ids=[f"kasa:{d.id}" for d in anim_devs],
                        state_key=kasa_skey,
                    )
                    bri_g = float(global_brightness)
                    rendered[eid] = [
                        (
                            float(rgb_f[i, 0]) * bri_g * (d.brightness / 255.0),
                            float(rgb_f[i, 1]) * bri_g * (d.brightness / 255.0),
                            float(rgb_f[i, 2]) * bri_g * (d.brightness / 255.0),
                            0.0,
                            0.0,
                        )
                        for i, d in enumerate(anim_devs)
                    ]
                    continue

                if eff.mode == "shimmer":
                    fake_chs = [
                        SimpleNamespace(channel_id=i, name=d.name, power=True, brightness=255)
                        for i, d in enumerate(anim_devs)
                    ]
                    raw_f = eng.rich_shimmer_effect.render_hue_channels(
                        fake_chs, 5001, t_sec, eff.shimmer, global_brightness=global_brightness
                    )
                    rendered[eid] = [
                        (
                            row[1] * (d.brightness / 255.0),
                            row[2] * (d.brightness / 255.0),
                            row[3] * (d.brightness / 255.0),
                            row[4] * (d.brightness / 255.0),
                            row[5] * (d.brightness / 255.0),
                        )
                        for row, d in zip(raw_f, anim_devs)
                    ]
                    continue

                if eff.mode == "custom_effect":
                    rgb_m = eng._render_custom_effect_rgb_samples(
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
                elif eff.mode in COLOR_FX_MODES:
                    raw = render_color_fx_controller(
                        vctrl,
                        eff.mode,
                        t_sec,
                        eff.color_fx,
                        custom_palettes=cfg.custom_palettes,
                        state_key=kasa_skey,
                    )
                elif eff.mode == "fast_chase":
                    chase_fps = float(eff.test_fps if eff.test_fps >= 10 else cfg.warm_white.fps)
                    raw = render_fast_chase_controller(vctrl, t_sec, eff.test_speed, gamma, target_fps=chase_fps)
                elif eff.mode == "sync_strobe":
                    raw = render_sync_strobe_controller(vctrl, t_sec, eff.test_speed)
                elif eff.mode == "chase_strobe":
                    chase_fps = float(eff.test_fps if eff.test_fps >= 10 else cfg.warm_white.fps)
                    raw = render_chase_strobe_controller(vctrl, t_sec, eff.test_speed, gamma, target_fps=chase_fps)
                else:
                    raw = render_solid_controller(
                        vctrl,
                        eff.solid_color,
                        t_sec=t_sec,
                        blink=eff.solid_blink,
                        state_key=kasa_skey,
                    )

                scaled = raw.translate(anim_lut)
                rows: List[Tuple[float, float, float, float, float]] = []
                for a_idx, d in enumerate(anim_devs):
                    cb = d.brightness / 255.0
                    off = a_idx * 5
                    rows.append((
                        scaled[off] * cb,
                        scaled[off + 1] * cb,
                        scaled[off + 2] * cb,
                        scaled[off + 3] * cb,
                        scaled[off + 4] * cb,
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
                    t_item = {"on": True, "brightness": max(1, min(100, v))}
                    if dev.supports_color:
                        t_item["hsv"] = (h, s)
                    targets[dev.id] = t_item

        virt_ov = getattr(eng, "_virtual_light_overrides", None) or {}
        if virt_ov:
            bri_v = float(global_brightness)
            for dev in active_devs:
                if dev.disabled or not self._can_animate_device(kasa_cfg, dev):
                    continue
                v_pix = virt_ov.get(f"kasa:{dev.id}")
                if v_pix is None:
                    continue
                vr, vg, vb, vs_sc, _va = v_pix
                sc_v = bri_v * vs_sc
                rt = min(255.0, vr * sc_v)
                gt = min(255.0, vg * sc_v)
                bt = min(255.0, vb * sc_v)
                animated_ids.add(dev.id)
                if dev.supports_dimming:
                    h, s, v = rgb_to_kasa_hsv(rt, gt, bt)
                    if v <= 1:
                        targets[dev.id] = {"on": False}
                    else:
                        t_item = {"on": True, "brightness": max(1, min(100, v))}
                        if dev.supports_color:
                            t_item["hsv"] = (h, s)
                        targets[dev.id] = t_item
                else:
                    targets[dev.id] = {"on": max(rt, gt, bt) > 12.0}

        transitions = {
            dev.id: eng._resolve_transition(
                dev.transition, f"kasa:{dev.id}", group_tr_map, global_on_ms, global_off_ms
            )
            for dev in active_devs
        }
        with eng._state_lock:
            if eng._mode != "idle":
                return
        self.manager.submit_targets(targets, animated_ids=animated_ids, transitions=transitions)

    # ------------------------------------------------------------------
    # REST API & Guest Mode RBAC
    # ------------------------------------------------------------------
    def build_router(self, ws_hub: Any) -> Optional[APIRouter]:
        from .routes import create_kasa_router

        self._ws_hub = ws_hub
        return create_kasa_router(self, ws_hub)

    def guest_get_paths(self) -> Tuple[str, ...]:
        return ("/api/kasa/status",)

    def guest_patch_patterns(self) -> Tuple[re.Pattern[str], ...]:
        return (re.compile(r"^/api/kasa/devices/[^/]+$"),)

    async def handle_ws_patch(
        self,
        payload: Dict[str, Any],
        is_guest: bool,
        ws_hub: Any,
        sender: Any,
    ) -> Dict[str, Any]:
        import asyncio
        from .routes import KasaDevicePatch

        did = str(payload.get("device_id", ""))
        req = KasaDevicePatch(**{k: v for k, v in payload.items() if k != "device_id"})
        if is_guest:
            if (
                req.name is not None
                or req.private is not None
                or req.visibility is not None
                or req.disabled is not None
                or req.transition is not None
                or req.clear_transition
                or req.show_behavior is not None
                or req.animate_behavior is not None
            ):
                raise PermissionError("Guest Mode cannot rename Kasa devices, change privacy, or edit fade/show/animation settings")
            k_cur = self.get_config_snapshot()
            d_cur = next((d for d in k_cur.devices if d.id == did), None)
            if d_cur is not None and d_cur.private:
                raise PermissionError("This light is private")
        kw = dict(
            device_id=did,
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
            animate_behavior=req.animate_behavior,
            defer_save=req.live,
        )
        saved = self.update_device(**kw) if req.live else await asyncio.to_thread(self.update_device, **kw)
        await ws_hub.broadcast_event("state_changed", {"scope": "kasa"}, exclude=sender if req.live else None)
        d_list = [
            self._device_dict_with_playback_overlay(d, strip_ip=is_guest)
            for d in saved.devices
            if (not is_guest) or (d.visibility != "invisible")
        ]
        return {"ok": True, "devices": d_list}
