"""In-process, zero-overhead Plugin Host for TetraManager.

Architecture goals (in priority order):
1. Real-time streaming efficiency & full functional parity:
   - Active plugin collections (`active_plugins`, `show_plugins`, `feature_plugins`,
     `layout_plugins`, `playback_modes`, `custom_effect_provider`) are immutable
     snapshots swapped atomically ONLY on enable/disable -> zero lock acquisition
     and zero overhead in the 140Hz+ ESP32 idle loop and 50Hz Hue Entertainment loop.
   - `active_plugins` contains ONLY `LightProviderPlugin` instances so hardware
     render loops never iterate feature plugins.
   - Disabled plugins run zero threads, open zero sockets, expose zero active
     lights/features, and gate all REST endpoints to HTTP 404 immediately.
2. Clean layered plugin contracts:
   - `BasePlugin`: minimal lifecycle, metadata, config, REST router, UI assets, guest RBAC.
   - `LightProviderPlugin(BasePlugin)`: hardware light providers (Hue, Kasa).
   - `FeaturePlugin(BasePlugin)` + opt-in mixins (`WsRpcPluginMixin`,
     `PlaybackModePluginMixin`, `LayoutAwarePluginMixin`, `CustomEffectRuntimeMixin`)
     for non-hardware workspace features (Effect Studio & AI, Sequencer & 3D Map).
"""

from __future__ import annotations

import ipaddress
import logging
import os
import re
import threading
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Tuple

from fastapi import APIRouter, Depends, FastAPI, HTTPException

from .models import AppConfig, CustomEffectDef, EffectOverride, SceneLightState

if TYPE_CHECKING:
    from .engine import ShowEngine

logger = logging.getLogger(__name__)


_PLUGIN_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,32}$")
_ASSET_NAME_RE = re.compile(r"^[a-zA-Z0-9_.-]{1,64}$")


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


class WsRpcError(Exception):
    """Structured error raised by plugin WebSocket RPC handlers."""

    def __init__(self, message: str, status: int = 400, extra: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(message)
        self.status = int(status)
        self.extra = dict(extra or {})


@dataclass(frozen=True)
class PluginMetadata:
    id: str
    name: str
    description: str
    version: str = "1.0.0"
    category: str = "light_provider"  # "light_provider" | "feature"
    member_prefix: str = ""
    capabilities: Tuple[str, ...] = ()
    supports_realtime_show: bool = False
    ui_script_path: Optional[str] = None
    ui_assets_dir: Optional[str] = None
    ui_assets: Tuple[str, ...] = ()
    has_settings_pane: bool = True
    ws_scopes: Tuple[str, ...] = ()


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


class BasePlugin(ABC):
    """Minimal base contract shared by all TetraManager plugins."""

    meta: PluginMetadata

    def __init__(self, engine: "ShowEngine") -> None:
        self.engine = engine

    def check_available(self) -> Tuple[bool, str]:
        """Return (is_available, unavailable_reason)."""
        return (True, "")

    def should_auto_enable(self, cfg: AppConfig) -> bool:
        """One-time upgrade migration hook: return True if existing on-disk data warrants auto-enabling."""
        return False

    def load_config(self, raw: Optional[Dict[str, Any]]) -> None:
        """Load persisted plugin configuration dict (may be None/empty)."""
        pass

    def dump_config(self) -> Dict[str, Any]:
        """Serialize current plugin configuration dict for settings.json."""
        return {}

    def reset_config(self) -> None:
        """Clear saved plugin configuration back to defaults."""
        self.load_config({})

    def has_saved_config(self) -> bool:
        """Whether this plugin holds non-default paired/discovered device config."""
        return False

    def start(self) -> None:
        """Start background workers/sockets when plugin is enabled and engine is running."""
        pass

    def stop(self) -> None:
        """Stop all background workers/sockets cleanly when plugin is disabled or shutting down."""
        pass

    def on_enable_complete(self) -> None:
        """Optional hook called after `start()` when toggled on at runtime."""
        pass

    def get_status(self) -> Dict[str, Any]:
        """Return live runtime status dict for diagnostics & UI cards."""
        return {"enabled": True}

    def redact_config_for_admin(self, raw: Dict[str, Any]) -> Dict[str, Any]:
        """Return an admin-safe copy of this plugin's config (strip secret keys/tokens from API JSON)."""
        return dict(raw) if isinstance(raw, dict) else {}

    def redact_config_for_guest(self, raw: Dict[str, Any]) -> Dict[str, Any]:
        """Return a guest-safe copy of this plugin's config (strip secrets/IPs/private devices)."""
        return {}

    def on_config_persisted(self) -> None:
        """Persist current plugin config into engine.config.plugin_configs (caller holds _cfg_lock)."""
        self.engine.config.plugin_configs[self.meta.id] = self.dump_config()

    def on_media_renamed(self, old_name: str, new_name: str) -> None:
        """Optional hook invoked when a media file is renamed."""
        pass

    def build_router(self, ws_hub: Any) -> Optional[APIRouter]:
        return None

    def guest_get_paths(self) -> Tuple[str, ...]:
        return ()

    def guest_post_paths(self) -> Tuple[str, ...]:
        return ()

    def guest_patch_patterns(self) -> Tuple[re.Pattern[str], ...]:
        return ()


class LightProviderPlugin(BasePlugin):
    """Contract for hardware light provider plugins (Philips Hue, TP-Link Kasa, etc.)."""

    @abstractmethod
    def load_config(self, raw: Optional[Dict[str, Any]]) -> None:
        """Load persisted plugin configuration dict (may be None/empty)."""

    @abstractmethod
    def dump_config(self) -> Dict[str, Any]:
        """Serialize current plugin configuration dict for settings.json."""

    @abstractmethod
    def start(self) -> None:
        """Start background workers/sockets when plugin is enabled and engine is running."""

    @abstractmethod
    def stop(self) -> None:
        """Stop all background workers/sockets cleanly when plugin is disabled or shutting down."""

    @abstractmethod
    def get_status(self) -> Dict[str, Any]:
        """Return live runtime status dict for diagnostics & UI cards."""

    def on_enable_complete(self) -> None:
        self.sync_static_snapshot()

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

    async def handle_ws_patch(
        self,
        payload: Dict[str, Any],
        is_guest: bool,
        ws_hub: Any,
        sender: Any,
    ) -> Dict[str, Any]:
        raise KeyError(f"Plugin '{self.meta.id}' does not support WebSocket patch RPC")


class FeaturePlugin(BasePlugin):
    """Lightweight base class for non-hardware feature plugins (Sequencer, Effect Studio, etc.)."""

    pass


# ----------------------------------------------------------------------
# Opt-in Capability Mixins for FeaturePlugins
# ----------------------------------------------------------------------
class WsRpcPluginMixin:
    """Opt-in mixin allowing a plugin to handle custom WebSocket RPC actions/prefixes."""

    ws_actions: Tuple[str, ...] = ()
    ws_prefixes: Tuple[str, ...] = ()

    async def handle_ws_action(
        self,
        msg_type: str,
        payload: Dict[str, Any],
        is_guest: bool,
        ws_hub: Any,
        sender: Any,
    ) -> Dict[str, Any]:
        raise KeyError(f"Unhandled WebSocket action '{msg_type}'")


class PlaybackModePluginMixin:
    """Opt-in mixin allowing a plugin to own a ShowEngine playback mode (e.g. 'sequencer')."""

    playback_mode: str = ""

    def run_playback_session(self, cmd_seq: int) -> None:
        raise NotImplementedError

    def stop_playback(self, keep_pos: bool = True, restore_static_lights: bool = True) -> None:
        pass

    def is_live_output_active(self) -> bool:
        return False

    def wants_playback_static_lights(self, cfg: AppConfig) -> bool:
        return False

    def get_playback_status(self) -> Dict[str, Any]:
        return {"active": False}


class LayoutAwarePluginMixin:
    """Opt-in mixin invoked whenever controllers, strips, or zones are renumbered/swapped."""

    def on_layout_mutated(
        self,
        remap_ref: Callable[[str], Optional[str]],
        stats: Optional[Dict[str, int]] = None,
    ) -> None:
        pass


class CustomEffectRuntimeMixin:
    """Opt-in mixin providing the runtime `custom_effect` store, renderer, and live studio preview."""

    def get_effect_readonly(self, effect_id: str) -> Optional[CustomEffectDef]:
        return None

    def get_effect(self, effect_id: str) -> Optional[CustomEffectDef]:
        return None

    def list_effects(self, include_private: bool = True) -> List[CustomEffectDef]:
        return []

    def get_revision(self) -> int:
        return 0

    def render_effect(self, **kwargs: Any) -> Tuple[Any, Any]:
        raise NotImplementedError

    def set_preview_callback(self, cb: Optional[Callable[[bytes], None]]) -> None:
        pass

    def set_studio_preview(
        self,
        active: bool,
        effect_def: Optional[CustomEffectDef] = None,
        target_id: str = "all",
    ) -> Dict[str, Any]:
        return {"active": False, "target_id": str(target_id or "all")}

    def run_live_preview_step(self) -> bool:
        """Render one live studio preview frame if active; return True if preview consumed this tick."""
        return False

    def stop_live_preview(self) -> None:
        pass


class PluginHost:
    """Manages discovery, lifecycle, hot-path dispatch, and API gating for plugins."""

    def __init__(self, engine: "ShowEngine") -> None:
        self.engine = engine
        self._lock = threading.RLock()
        self._running: bool = False
        self._plugins: Dict[str, BasePlugin] = {}
        self._order: List[str] = []
        self._enabled_ids: set[str] = set()

        # Lock-free immutable hot-path snapshots (rebuilt ONLY on enable/disable)
        self.all_active_plugins: Tuple[BasePlugin, ...] = ()
        # `active_plugins` intentionally contains ONLY LightProviderPlugin instances
        # so 140-200Hz LED and 50Hz Hue loops incur zero overhead from FeaturePlugins.
        self.active_plugins: Tuple[LightProviderPlugin, ...] = ()
        self.show_plugins: Tuple[LightProviderPlugin, ...] = ()
        self.feature_plugins: Tuple[FeaturePlugin, ...] = ()
        self.layout_plugins: Tuple[LayoutAwarePluginMixin, ...] = ()
        self.playback_modes: Dict[str, PlaybackModePluginMixin] = {}
        self.ws_action_handlers: Dict[str, WsRpcPluginMixin] = {}
        self.ws_prefix_handlers: Tuple[Tuple[str, WsRpcPluginMixin], ...] = ()
        self.custom_effect_provider: Optional[CustomEffectRuntimeMixin] = None

        self._by_prefix: Dict[str, LightProviderPlugin] = {}
        self._guest_get_paths: frozenset[str] = frozenset()
        self._guest_post_paths: frozenset[str] = frozenset()
        self._guest_patch_patterns: Tuple[re.Pattern[str], ...] = ()

    def register(self, plugin: BasePlugin) -> None:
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
        all_active = tuple(
            self._plugins[pid]
            for pid in self._order
            if pid in self._enabled_ids and pid in self._plugins
        )
        lights = tuple(p for p in all_active if isinstance(p, LightProviderPlugin))
        show = tuple(p for p in lights if p.meta.supports_realtime_show)
        features = tuple(p for p in all_active if isinstance(p, FeaturePlugin))
        layout_aware = tuple(p for p in all_active if isinstance(p, LayoutAwarePluginMixin))
        by_prefix = {
            p.meta.member_prefix: p for p in lights if p.meta.member_prefix
        }

        pb_modes: Dict[str, PlaybackModePluginMixin] = {}
        ws_actions: Dict[str, WsRpcPluginMixin] = {}
        ws_prefixes: List[Tuple[str, WsRpcPluginMixin]] = []
        ce_provider: Optional[CustomEffectRuntimeMixin] = None
        g_gets: set[str] = set()
        g_posts: set[str] = set()
        g_patches: List[re.Pattern[str]] = []

        for p in all_active:
            if isinstance(p, PlaybackModePluginMixin) and p.playback_mode:
                pb_modes[p.playback_mode] = p
            if isinstance(p, WsRpcPluginMixin):
                for act in p.ws_actions:
                    ws_actions[act] = p
                for pref in p.ws_prefixes:
                    ws_prefixes.append((pref, p))
            if ce_provider is None and isinstance(p, CustomEffectRuntimeMixin):
                ce_provider = p
            g_gets.update(p.guest_get_paths())
            g_posts.update(p.guest_post_paths())
            g_patches.extend(p.guest_patch_patterns())

        self.all_active_plugins = all_active
        self.active_plugins = lights
        self.show_plugins = show
        self.feature_plugins = features
        self.layout_plugins = layout_aware
        self.playback_modes = pb_modes
        self.ws_action_handlers = ws_actions
        self.ws_prefix_handlers = tuple(ws_prefixes)
        self.custom_effect_provider = ce_provider
        self._by_prefix = by_prefix
        self._guest_get_paths = frozenset(g_gets)
        self._guest_post_paths = frozenset(g_posts)
        self._guest_patch_patterns = tuple(g_patches)

    def boot_from_config(self, cfg: AppConfig) -> bool:
        """Load persisted configs for every plugin and mark configured/migrated plugins enabled.

        Returns True if `cfg` was updated (e.g. first-time plugin initialization or migration).
        """
        changed = False
        with self._lock:
            migrated = list(cfg.migrated_plugins or [])
            enabled_list = list(cfg.enabled_plugins or [])

            for pid in self._order:
                plugin = self._plugins[pid]
                raw = cfg.plugin_configs.get(pid)
                plugin.load_config(raw if isinstance(raw, dict) else {})
                if isinstance(raw, dict):
                    cleaned = plugin.dump_config()
                    if cleaned != raw:
                        cfg.plugin_configs[pid] = cleaned
                        changed = True

                if pid not in migrated:
                    migrated.append(pid)
                    changed = True
                    if pid not in enabled_list:
                        try:
                            if plugin.should_auto_enable(cfg):
                                enabled_list.append(pid)
                                logger.info(
                                    "Auto-enabled plugin '%s' based on existing on-disk data",
                                    pid,
                                )
                        except Exception as exc:
                            logger.warning("Auto-enable check failed for '%s': %s", pid, exc)

            if migrated != list(cfg.migrated_plugins or []):
                cfg.migrated_plugins = migrated
                changed = True

            if not cfg.plugins_initialized:
                cfg.plugins_initialized = True
                changed = True

            valid_enabled: List[str] = []
            for pid in enabled_list:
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
            active = self.all_active_plugins
        for plugin in active:
            try:
                plugin.start()
            except Exception as exc:
                logger.warning("Failed starting plugin '%s': %s", plugin.meta.id, exc)

    def stop_all(self) -> None:
        with self._lock:
            self._running = False
            active = self.all_active_plugins
        for plugin in active:
            try:
                plugin.stop()
            except Exception as exc:
                logger.warning("Failed stopping plugin '%s': %s", plugin.meta.id, exc)

    def get(self, plugin_id: str) -> Optional[BasePlugin]:
        return self._plugins.get(plugin_id)

    def get_active(self, plugin_id: str) -> Optional[BasePlugin]:
        if plugin_id not in self._enabled_ids:
            return None
        return self._plugins.get(plugin_id)

    def get_by_prefix(self, prefix: str) -> Optional[LightProviderPlugin]:
        return self._by_prefix.get(prefix)

    def is_enabled(self, plugin_id: str) -> bool:
        return plugin_id in self._enabled_ids

    def resolve_ws_handler(self, msg_type: str) -> Optional[WsRpcPluginMixin]:
        hit = self.ws_action_handlers.get(msg_type)
        if hit is not None:
            return hit
        for pref, handler in self.ws_prefix_handlers:
            if msg_type.startswith(pref):
                return handler
        return None

    def find_disabled_ws_plugin(self, msg_type: str) -> Optional[str]:
        """Return plugin ID if `msg_type` belongs to a registered-but-disabled WsRpcPluginMixin."""
        for pid in self._order:
            if pid in self._enabled_ids:
                continue
            plugin = self._plugins.get(pid)
            if not isinstance(plugin, WsRpcPluginMixin):
                continue
            if msg_type in plugin.ws_actions or any(msg_type.startswith(p) for p in plugin.ws_prefixes):
                return pid
        return None

    def is_guest_route_allowed(self, method: str, path: str) -> bool:
        m = method.upper()
        if m == "GET":
            return path in self._guest_get_paths
        if m == "POST":
            return path in self._guest_post_paths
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
                if plugin_id not in self.engine.config.migrated_plugins:
                    self.engine.config.migrated_plugins.append(plugin_id)
                dumped = plugin.dump_config()
                if dumped or plugin_id in self.engine.config.plugin_configs:
                    self.engine.config.plugin_configs[plugin_id] = dumped
                self.engine._sync_auto_groups_unlocked(self.engine.config)
                self.engine._save_config_obj(self.engine.config)
            if should_start:
                plugin.start()
            plugin.on_enable_complete()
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
                if plugin_id not in self.engine.config.migrated_plugins:
                    self.engine.config.migrated_plugins.append(plugin_id)
                # Preserve saved plugin config so re-enabling restores paired devices!
                dumped = plugin.dump_config()
                if dumped or plugin_id in self.engine.config.plugin_configs:
                    self.engine.config.plugin_configs[plugin_id] = dumped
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
        asset_urls = (
            [f"/api/plugins/{plugin_id}/assets/{fn}" for fn in plugin.meta.ui_assets]
            if (enabled and plugin.meta.ui_assets_dir and plugin.meta.ui_assets)
            else []
        )
        if is_guest:
            return {
                "id": plugin.meta.id,
                "name": plugin.meta.name,
                "category": plugin.meta.category,
                "enabled": enabled,
                "member_prefix": plugin.meta.member_prefix,
                "capabilities": list(plugin.meta.capabilities),
                "supports_realtime_show": plugin.meta.supports_realtime_show,
                "has_settings_pane": plugin.meta.has_settings_pane,
                "ws_scopes": list(plugin.meta.ws_scopes),
                "ui_url": ui_url if enabled else "",
                "ui_assets": asset_urls,
            }
        avail, reason = plugin.check_available()
        return {
            "id": plugin.meta.id,
            "name": plugin.meta.name,
            "description": plugin.meta.description,
            "version": plugin.meta.version,
            "category": plugin.meta.category,
            "enabled": enabled,
            "available": avail,
            "unavailable_reason": reason,
            "member_prefix": plugin.meta.member_prefix,
            "capabilities": list(plugin.meta.capabilities),
            "supports_realtime_show": plugin.meta.supports_realtime_show,
            "has_settings_pane": plugin.meta.has_settings_pane,
            "ws_scopes": list(plugin.meta.ws_scopes),
            "has_saved_config": plugin.has_saved_config(),
            "ui_url": ui_url if enabled else "",
            "ui_assets": asset_urls,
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

    def get_ui_asset_path(self, plugin_id: str, filename: str) -> Optional[str]:
        if not _PLUGIN_ID_RE.match(plugin_id or "") or not _ASSET_NAME_RE.match(filename or ""):
            return None
        if plugin_id not in self._enabled_ids:
            return None
        plugin = self._plugins.get(plugin_id)
        if plugin is None or not plugin.meta.ui_assets_dir:
            return None
        if filename not in plugin.meta.ui_assets:
            return None
        base_real = os.path.realpath(plugin.meta.ui_assets_dir)
        cand_real = os.path.realpath(os.path.join(base_real, filename))
        if not cand_real.startswith(base_real + os.sep):
            return None
        if os.path.isfile(cand_real):
            return cand_real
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
        for plugin in self.all_active_plugins:
            pid = plugin.meta.id
            raw = cfg.plugin_configs.get(pid)
            if not isinstance(raw, dict):
                raw = plugin.dump_config()
            red = plugin.redact_config_for_guest(raw)
            if red or isinstance(plugin, LightProviderPlugin):
                out[pid] = red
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
