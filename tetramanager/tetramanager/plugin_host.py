"""In-process, zero-overhead Light Provider Plugin Host for TetraManager.

Architecture goals (in priority order):
1. Real-time streaming efficiency & full functional parity:
   - Active plugin lists (`active_plugins`, `show_plugins`) are immutable tuples
     swapped atomically ONLY on enable/disable -> zero lock acquisition and zero
     overhead in the 140Hz+ ESP32 idle loop and 50Hz Hue Entertainment loop.
   - Disabled plugins run zero threads, open zero sockets, expose zero active
     lights, and gate all REST endpoints to HTTP 404 immediately.
2. Clean modularity & post-setup enable/disable:
   - Plugins live in `tetramanager/plugins/<id>/` with their own models,
     hardware protocol driver, FastAPI APIRouter, and dynamic browser `ui.js`.
   - Saved plugin configs are preserved when disabled so re-enabling restores
     paired bridges/devices immediately without re-pairing.
"""

from __future__ import annotations

import ipaddress
import logging
import os
import re
import threading
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Depends, FastAPI, HTTPException

from .models import AppConfig, EffectOverride, SceneLightState

if TYPE_CHECKING:
    from .engine import ShowEngine

logger = logging.getLogger(__name__)


_PLUGIN_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,32}$")


def validate_lan_ip(ip_str: str, label: str = "Device IP") -> str:
    """Validate that `ip_str` is a bare private/link-local/loopback IP literal (anti-SSRF)."""
    cleaned = (ip_str or "").strip()
    if not cleaned:
        raise ValueError(f"{label} is required")
    try:
        addr = ipaddress.ip_address(cleaned)
    except ValueError:
        raise ValueError(f"{label} must be a valid IPv4 or IPv6 address (no ports, paths, or hostnames)")
    if not (addr.is_private or addr.is_loopback or addr.is_link_local):
        raise ValueError(f"{label} must be a local LAN IP address")
    return str(addr)


@dataclass(frozen=True)
class PluginMetadata:
    id: str
    name: str
    description: str
    version: str = "1.0.0"
    member_prefix: str = ""
    capabilities: Tuple[str, ...] = ()
    supports_realtime_show: bool = False
    ui_script_path: Optional[str] = None
    ws_scopes: Tuple[str, ...] = ()


_PLUGIN_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,32}$")


def validate_lan_ip(ip_str: str, label: str = "Device IP") -> str:
    """Validate that `ip_str` is a bare private/link-local/loopback IP literal (anti-SSRF)."""
    cleaned = (ip_str or "").strip()
    if not cleaned:
        raise ValueError(f"{label} is required")
    try:
        addr = ipaddress.ip_address(cleaned)
    except ValueError:
        raise ValueError(f"{label} must be a valid IPv4 or IPv6 address (no ports, paths, or hostnames)")
    if not (addr.is_private or addr.is_loopback or addr.is_link_local):
        raise ValueError(f"{label} must be a local LAN IP address")
    return str(addr)


@dataclass(frozen=True)
class ShowLayoutLight:
    """One show-eligible light contributed by a realtime-capable plugin."""
    id: str
    name: str
    kind: str  # e.g. "hue" or "bulb"
    channel_id: int
    fseq_start_channel: int
    fseq_bpp: int = 3
    private: bool = False
    is_point_light: bool = True


class LightProviderPlugin(ABC):
    """Base contract for in-process TetraLED light provider plugins."""

    meta: PluginMetadata

    def __init__(self, engine: "ShowEngine") -> None:
        self.engine = engine

    def check_available(self) -> Tuple[bool, str]:
        """Return (is_available, unavailable_reason)."""
        return (True, "")

    @abstractmethod
    def load_config(self, raw: Optional[Dict[str, Any]]) -> None:
        """Load persisted plugin configuration dict (may be None/empty)."""

    @abstractmethod
    def dump_config(self) -> Dict[str, Any]:
        """Serialize current plugin configuration dict for settings.json."""

    def reset_config(self) -> None:
        """Clear saved plugin configuration back to defaults."""
        self.load_config({})

    def has_saved_config(self) -> bool:
        """Whether this plugin holds non-default paired/discovered device config."""
        return False

    @abstractmethod
    def start(self) -> None:
        """Start background workers/sockets when plugin is enabled and engine is running."""

    @abstractmethod
    def stop(self) -> None:
        """Stop all background workers/sockets cleanly when plugin is disabled or shutting down."""

    @abstractmethod
    def get_status(self) -> Dict[str, Any]:
        """Return live runtime status dict for diagnostics & UI cards."""

    def redact_config_for_admin(self, raw: Dict[str, Any]) -> Dict[str, Any]:
        """Return an admin-safe copy of this plugin's config (strip secret keys/tokens from API JSON)."""
        return dict(raw) if isinstance(raw, dict) else {}

    def redact_config_for_guest(self, raw: Dict[str, Any]) -> Dict[str, Any]:
        """Return a guest-safe copy of this plugin's config (strip secrets/IPs/private devices)."""
        return {}

    def on_config_persisted(self) -> None:
        """Persist current plugin config into engine.config.plugin_configs (caller holds _cfg_lock)."""
        self.engine.config.plugin_configs[self.meta.id] = self.dump_config()

    # ------------------------------------------------------------------
    # Cross-cutting room inventory, groups, privacy, scenes, master power
    # ------------------------------------------------------------------
    def get_private_member_ids(self) -> set[str]:
        return set()

    def get_invisible_member_ids(self) -> set[str]:
        return set()

    def get_auto_group_specs(self) -> List[Tuple[str, str, str, List[str]]]:
        """Return [(auto_type, stable_id, default_name, member_ids), ...]."""
        return []

    def count_custom_effects(self, exclude_private: bool = False) -> int:
        return 0

    def apply_member_state(
        self,
        member_id: str,
        power: Optional[bool],
        brightness: Optional[int],
        clear_effect: bool,
        clear_transition: bool = False,
        persist: bool = True,
    ) -> bool:
        return False

    def reset_effect_overrides(self, guest_mode: bool = False) -> None:
        pass

    def set_master_power(self, power: bool, guest_mode: bool = False) -> None:
        pass

    def restore_power_states(self, memory: Dict[str, bool], guest_mode: bool = False) -> int:
        """Restore per-light power states from `memory`; returns count of lights turned ON."""
        return 0

    def capture_scene_lights(self) -> Dict[str, SceneLightState]:
        return {}

    def activate_scene_lights(
        self,
        lights: Dict[str, SceneLightState],
        guest_mode: bool = False,
    ) -> None:
        pass

    def sync_static_snapshot(self, urgent: bool = False) -> None:
        """Immediately push static state after interactive API mutations (toggle/scene/group)."""
        pass

    def on_playback_static_state_changed(self, active: bool) -> None:
        """Hook invoked when playback static-light management enters, exits, or updates rules."""
        pass

    def get_power_sync_holdoff_ms(self, turning_on: bool) -> int:
        """Optional LED fade-onset holdoff (ms) to align fast ESP32 strips with slower external lights."""
        return 0

    def get_member_power_states(self, guest_mode: bool = False) -> Dict[str, bool]:
        """Return `{member_id: power_bool}` snapshot for joint power-toggle synchronization."""
        return {}

    # ------------------------------------------------------------------
    # Real-Time Hot-Path Hooks (called directly with ZERO extra locks/copies)
    # ------------------------------------------------------------------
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
        pass

    # Optional real-time show / FSEQ / Sequencer / xLights hooks
    def has_active_show_lights(self) -> bool:
        return False

    def prepare_show(self) -> None:
        pass

    def get_show_lead_ms(self) -> int:
        return 0

    def on_fseq_frame(
        self,
        raw_frame: bytes,
        target_us: int,
        global_brightness: int,
        gamma: float,
        flush_immediate: bool = False,
    ) -> None:
        pass

    def get_show_layout_lights(self) -> List[ShowLayoutLight]:
        return []

    def match_xlights_start_channel(
        self,
        start_channel: int,
        layout_targets: Dict[str, Any],
    ) -> Optional[Tuple[str, str]]:
        return None

    # ------------------------------------------------------------------
    # REST Router & Guest Mode RBAC
    # ------------------------------------------------------------------
    def build_router(self, ws_hub: Any) -> Optional[APIRouter]:
        return None

    def guest_get_paths(self) -> Tuple[str, ...]:
        return ()

    def guest_patch_patterns(self) -> Tuple[re.Pattern[str], ...]:
        return ()

    async def handle_ws_patch(
        self,
        payload: Dict[str, Any],
        is_guest: bool,
        ws_hub: Any,
        sender: Any,
    ) -> Dict[str, Any]:
        raise KeyError(f"Plugin '{self.meta.id}' does not support WebSocket patch RPC")


class PluginHost:
    """Manages discovery, lifecycle, hot-path dispatch, and API gating for plugins."""

    def __init__(self, engine: "ShowEngine") -> None:
        self.engine = engine
        self._lock = threading.RLock()
        self._running: bool = False
        self._plugins: Dict[str, LightProviderPlugin] = {}
        self._order: List[str] = []
        self._enabled_ids: set[str] = set()

        # Lock-free immutable hot-path snapshots (rebuilt ONLY on enable/disable)
        self.active_plugins: Tuple[LightProviderPlugin, ...] = ()
        self.show_plugins: Tuple[LightProviderPlugin, ...] = ()
        self._by_prefix: Dict[str, LightProviderPlugin] = {}
        self._guest_get_paths: frozenset[str] = frozenset()
        self._guest_patch_patterns: Tuple[re.Pattern[str], ...] = ()

    def register(self, plugin: LightProviderPlugin) -> None:
        pid = plugin.meta.id
        with self._lock:
            self._plugins[pid] = plugin
            if pid not in self._order:
                self._order.append(pid)

    def discover_builtin_plugins(self) -> None:
        """Instantiate all same-repo plugins (without starting any background threads)."""
        from .plugins import create_builtin_plugins

        for plugin in create_builtin_plugins(self.engine):
            self.register(plugin)

    def _rebuild_fast_paths_unlocked(self) -> None:
        active = tuple(
            self._plugins[pid]
            for pid in self._order
            if pid in self._enabled_ids and pid in self._plugins
        )
        show = tuple(p for p in active if p.meta.supports_realtime_show)
        by_prefix = {
            p.meta.member_prefix: p for p in active if p.meta.member_prefix
        }
        g_gets: set[str] = set()
        g_patches: List[re.Pattern[str]] = []
        for p in active:
            g_gets.update(p.guest_get_paths())
            g_patches.extend(p.guest_patch_patterns())

        self.active_plugins = active
        self.show_plugins = show
        self._by_prefix = by_prefix
        self._guest_get_paths = frozenset(g_gets)
        self._guest_patch_patterns = tuple(g_patches)

    def boot_from_config(self, cfg: AppConfig) -> bool:
        """Load persisted configs for every plugin and mark configured plugins enabled.

        Returns True if `cfg` was updated (e.g. first-time plugin initialization).
        """
        changed = False
        with self._lock:
            for pid in self._order:
                plugin = self._plugins[pid]
                raw = cfg.plugin_configs.get(pid)
                plugin.load_config(raw if isinstance(raw, dict) else {})
                if isinstance(raw, dict):
                    cleaned = plugin.dump_config()
                    if cleaned != raw:
                        cfg.plugin_configs[pid] = cleaned
                        changed = True

            if not cfg.plugins_initialized:
                cfg.plugins_initialized = True
                changed = True

            valid_enabled: List[str] = []
            for pid in cfg.enabled_plugins:
                if pid in self._plugins and pid not in valid_enabled:
                    ok, reason = self._plugins[pid].check_available()
                    if ok:
                        valid_enabled.append(pid)
                    else:
                        logger.warning(
                            "Plugin '%s' is enabled in config but unavailable (%s); leaving disabled",
                            pid,
                            reason,
                        )
            if valid_enabled != list(cfg.enabled_plugins):
                cfg.enabled_plugins = valid_enabled
                changed = True

            self._enabled_ids = set(valid_enabled)
            self._rebuild_fast_paths_unlocked()
        return changed

    def start_enabled(self) -> None:
        with self._lock:
            self._running = True
            active = self.active_plugins
        for plugin in active:
            try:
                plugin.start()
            except Exception as exc:
                logger.warning("Failed starting plugin '%s': %s", plugin.meta.id, exc)

    def stop_all(self) -> None:
        with self._lock:
            self._running = False
            active = self.active_plugins
        for plugin in active:
            try:
                plugin.stop()
            except Exception as exc:
                logger.warning("Failed stopping plugin '%s': %s", plugin.meta.id, exc)

    def get(self, plugin_id: str) -> Optional[LightProviderPlugin]:
        return self._plugins.get(plugin_id)

    def get_active(self, plugin_id: str) -> Optional[LightProviderPlugin]:
        if plugin_id not in self._enabled_ids:
            return None
        return self._plugins.get(plugin_id)

    def get_by_prefix(self, prefix: str) -> Optional[LightProviderPlugin]:
        return self._by_prefix.get(prefix)

    def is_enabled(self, plugin_id: str) -> bool:
        return plugin_id in self._enabled_ids

    def is_guest_route_allowed(self, method: str, path: str) -> bool:
        m = method.upper()
        if m == "GET":
            return path in self._guest_get_paths
        if m == "PATCH":
            return any(pat.match(path) for pat in self._guest_patch_patterns)
        return False

    def enable(self, plugin_id: str) -> Dict[str, Any]:
        with self._lock:
            plugin = self._plugins.get(plugin_id)
            if plugin is None:
                raise KeyError(f"Unknown plugin '{plugin_id}'")
            ok, reason = plugin.check_available()
            if not ok:
                raise RuntimeError(reason or f"Plugin '{plugin_id}' is unavailable")
            already = plugin_id in self._enabled_ids
            if not already:
                self._enabled_ids.add(plugin_id)
                self._rebuild_fast_paths_unlocked()
                should_start = self._running
            else:
                should_start = False

        if not already:
            with self.engine._cfg_lock:
                if plugin_id not in self.engine.config.enabled_plugins:
                    self.engine.config.enabled_plugins.append(plugin_id)
                self.engine.config.plugin_configs[plugin_id] = plugin.dump_config()
                self.engine._sync_auto_groups_unlocked(self.engine.config)
                self.engine._save_config_obj(self.engine.config)
            if should_start:
                plugin.start()
            plugin.sync_static_snapshot()
            self.engine._idle_wake.set()
        return self.get_manifest(plugin_id, is_guest=False)

    def disable(self, plugin_id: str) -> Dict[str, Any]:
        with self._lock:
            plugin = self._plugins.get(plugin_id)
            if plugin is None:
                raise KeyError(f"Unknown plugin '{plugin_id}'")
            was_enabled = plugin_id in self._enabled_ids
            if was_enabled:
                self._enabled_ids.discard(plugin_id)
                self._rebuild_fast_paths_unlocked()

        if was_enabled:
            try:
                plugin.stop()
            except Exception as exc:
                logger.warning("Error stopping plugin '%s': %s", plugin_id, exc)
            with self.engine._cfg_lock:
                self.engine.config.enabled_plugins = [
                    p for p in self.engine.config.enabled_plugins if p != plugin_id
                ]
                # Preserve saved plugin config so re-enabling restores paired devices!
                self.engine.config.plugin_configs[plugin_id] = plugin.dump_config()
                self.engine._sync_auto_groups_unlocked(self.engine.config)
                self.engine._save_config_obj(self.engine.config)
            self.engine._idle_wake.set()
        return self.get_manifest(plugin_id, is_guest=False)

    def clear_data(self, plugin_id: str) -> Dict[str, Any]:
        """Reset saved plugin config & 0600 secrets (disables first if currently active)."""
        if self.is_enabled(plugin_id):
            self.disable(plugin_id)
        with self._lock:
            plugin = self._plugins.get(plugin_id)
            if plugin is None:
                raise KeyError(f"Unknown plugin '{plugin_id}'")
        with self.engine._cfg_lock:
            plugin.reset_config()
            self.engine.config.plugin_configs.pop(plugin_id, None)
            self.engine._sync_auto_groups_unlocked(self.engine.config)
            self.engine._save_config_obj(self.engine.config)
        self.engine.security.clear_plugin_secrets(plugin_id)
        return self.get_manifest(plugin_id, is_guest=False)

    def get_manifest(self, plugin_id: str, is_guest: bool = False) -> Dict[str, Any]:
        plugin = self._plugins.get(plugin_id)
        if plugin is None:
            raise KeyError(f"Unknown plugin '{plugin_id}'")
        enabled = plugin_id in self._enabled_ids
        ui_url = f"/api/plugins/{plugin_id}/ui.js" if plugin.meta.ui_script_path else ""
        if is_guest:
            return {
                "id": plugin.meta.id,
                "name": plugin.meta.name,
                "enabled": enabled,
                "member_prefix": plugin.meta.member_prefix,
                "capabilities": list(plugin.meta.capabilities),
                "supports_realtime_show": plugin.meta.supports_realtime_show,
                "ws_scopes": list(plugin.meta.ws_scopes),
                "ui_url": ui_url if enabled else "",
            }
        avail, reason = plugin.check_available()
        return {
            "id": plugin.meta.id,
            "name": plugin.meta.name,
            "description": plugin.meta.description,
            "version": plugin.meta.version,
            "enabled": enabled,
            "available": avail,
            "unavailable_reason": reason,
            "member_prefix": plugin.meta.member_prefix,
            "capabilities": list(plugin.meta.capabilities),
            "supports_realtime_show": plugin.meta.supports_realtime_show,
            "ws_scopes": list(plugin.meta.ws_scopes),
            "has_saved_config": plugin.has_saved_config(),
            "ui_url": ui_url if enabled else "",
            "status": plugin.get_status() if enabled else {"enabled": False},
        }

    def list_manifests(self, is_guest: bool = False) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for pid in self._order:
            if is_guest and pid not in self._enabled_ids:
                continue
            out.append(self.get_manifest(pid, is_guest=is_guest))
        return out

    def get_ui_script_path(self, plugin_id: str) -> Optional[str]:
        if not _PLUGIN_ID_RE.match(plugin_id or ""):
            return None
        if plugin_id not in self._enabled_ids:
            return None
        plugin = self._plugins.get(plugin_id)
        if plugin is None or not plugin.meta.ui_script_path:
            return None
        if os.path.isfile(plugin.meta.ui_script_path):
            return plugin.meta.ui_script_path
        return None

    def redact_plugin_configs_for_admin(self, cfg: AppConfig) -> Dict[str, Dict[str, Any]]:
        out: Dict[str, Dict[str, Any]] = {}
        for pid, raw in (cfg.plugin_configs or {}).items():
            plugin = self._plugins.get(pid)
            if plugin is not None:
                out[pid] = plugin.redact_config_for_admin(raw if isinstance(raw, dict) else {})
            elif isinstance(raw, dict):
                out[pid] = dict(raw)
        return out

    def redact_plugin_configs_for_guest(self, cfg: AppConfig) -> Dict[str, Dict[str, Any]]:
        out: Dict[str, Dict[str, Any]] = {}
        for plugin in self.active_plugins:
            pid = plugin.meta.id
            raw = cfg.plugin_configs.get(pid)
            if not isinstance(raw, dict):
                raw = plugin.dump_config()
            out[pid] = plugin.redact_config_for_guest(raw)
        return out

    def mount_routers(self, app: FastAPI, ws_hub: Any) -> None:
        """Mount each plugin's APIRouter gated by a live enable check (HTTP 404 when disabled)."""
        for pid in self._order:
            plugin = self._plugins[pid]
            router = plugin.build_router(ws_hub)
            if router is None:
                continue

            def _make_gate(target_pid: str):
                async def _require_plugin_enabled():
                    if not self.is_enabled(target_pid):
                        raise HTTPException(
                            status_code=404,
                            detail=f"Plugin '{target_pid}' is not enabled",
                        )

                return _require_plugin_enabled

            app.include_router(router, dependencies=[Depends(_make_gate(pid))])


def extract_show_layout_lights_from_config(cfg: AppConfig) -> List[ShowLayoutLight]:
    """Resolve show-eligible plugin lights purely from persisted AppConfig (for standalone callers)."""
    out: List[ShowLayoutLight] = []
    if "hue" in (cfg.enabled_plugins or []):
        raw_hue = cfg.plugin_configs.get("hue")
        if isinstance(raw_hue, dict) and raw_hue.get("enabled"):
            from .plugins.hue.models import HueConfig

            try:
                hcfg = HueConfig(**raw_hue)
            except Exception:
                hcfg = None
            if hcfg is not None:
                ent = hcfg.entertainment_channels()
                bpp = hcfg.fseq_channels_per_bulb()
                for idx, ch in enumerate(ent):
                    start_1b = (
                        ch.fseq_start_channel
                        if ch.fseq_start_channel > 0
                        else (hcfg.fseq_start_channel + idx * bpp)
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
