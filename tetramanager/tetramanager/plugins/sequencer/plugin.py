"""Browser Sequencer & 3D Spatial Mapper Feature Plugin for TetraManager."""

from __future__ import annotations

import asyncio
import logging
import os
import threading
from typing import TYPE_CHECKING, Any, Callable, Dict, Optional

from fastapi import APIRouter

from ...models import AppConfig, SequenceProject
from ...plugin_host import (
    FeaturePlugin,
    LayoutAwarePluginMixin,
    PlaybackModePluginMixin,
    PluginMetadata,
    WsRpcPluginMixin,
)
from .manager import SequencerManager
from .player import SequencerPlayer
from .routes import create_sequencer_router

if TYPE_CHECKING:
    from ...engine import ShowEngine
    from .spatial_mapper import SpatialCalibrationSession

logger = logging.getLogger(__name__)

_PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))


class SequencerPlugin(
    FeaturePlugin,
    WsRpcPluginMixin,
    PlaybackModePluginMixin,
    LayoutAwarePluginMixin,
):
    """Browser xLights-replica Sequencer, xLights Importer & 3D Spatial Mapper plugin."""

    meta = PluginMetadata(
        id="sequencer",
        name="Sequencer & 3D Map",
        description=(
            "Browser xLights-style multi-track timeline sequencer, real-time Pi playback & scrubbing, "
            "FSEQ v2 baking, xLights .xsq/.xmodel importer, and phone-video 3D LED spatial calibration."
        ),
        version="1.0.0",
        category="feature",
        capabilities=("Timeline Sequencer", "FSEQ v2 Baker", "xLights Importer", "3D LED Mapper"),
        supports_realtime_show=False,
        ui_script_path=os.path.join(_PLUGIN_DIR, "ui.js"),
        ui_assets_dir=_PLUGIN_DIR,
        ui_assets=("mapper3d_ui.js", "sequencer_ui.js"),
        has_settings_pane=False,
        ws_scopes=("spatial",),
    )

    ws_prefixes = ("seq.",)
    playback_mode = "sequencer"

    def __init__(self, engine: "ShowEngine") -> None:
        super().__init__(engine)
        self._projects_dir = os.path.join(engine.base_dir, "data", "projects")
        self._mgr_lock = threading.RLock()
        self._manager: Optional[SequencerManager] = None
        self.player: SequencerPlayer = SequencerPlayer(engine, lambda: self.manager)
        self.active_calib_session: Optional["SpatialCalibrationSession"] = None

    @property
    def manager(self) -> SequencerManager:
        with self._mgr_lock:
            if self._manager is None:
                self._manager = SequencerManager(
                    base_dir=self.engine.base_dir,
                    room_layout=self.engine.room_layout,
                    get_show_lights=self.engine.get_plugin_show_layout_lights,
                    get_custom_effect_provider=lambda: self.engine.plugins.custom_effect_provider,
                )
            return self._manager

    def should_auto_enable(self, cfg: AppConfig) -> bool:
        """Auto-enable on existing installs that already have saved projects or a calibrated 3D map."""
        if os.path.isdir(self._projects_dir):
            try:
                if any(fn.endswith(".json") for fn in os.listdir(self._projects_dir)):
                    return True
            except OSError:
                pass
        if self.engine.room_layout.has_calibrated_map():
            return True
        return False

    def start(self) -> None:
        _ = self.manager

    def stop(self) -> None:
        self.stop_playback(keep_pos=True, restore_static_lights=True)
        self.stop_calibration()

    def stop_calibration(self) -> None:
        sess = self.active_calib_session
        if sess is not None:
            try:
                sess.stop()
            except Exception:
                pass
            self.active_calib_session = None
            self.engine.set_calibration_driver(None)

    def get_status(self) -> Dict[str, Any]:
        with self._mgr_lock:
            proj_count = len(self._manager.list_projects()) if self._manager is not None else 0
            active_id = self._manager.get_active_project_id() if self._manager is not None else ""
        return {
            "enabled": True,
            "projects_count": proj_count,
            "active_project_id": active_id,
            "live_output": self.player.live_output,
            "calibration_active": bool(self.active_calib_session and not self.active_calib_session.stopped),
        }

    # ------------------------------------------------------------------
    # PlaybackModePluginMixin
    # ------------------------------------------------------------------
    def run_playback_session(self, cmd_seq: int) -> None:
        self.player.run_session(cmd_seq)

    def stop_playback(self, keep_pos: bool = True, restore_static_lights: bool = True) -> None:
        self.player.stop(keep_pos=keep_pos, restore_static_lights=restore_static_lights)

    def is_live_output_active(self) -> bool:
        return bool(self.player.live_output)

    def wants_playback_static_lights(self, cfg: AppConfig) -> bool:
        return bool(self.player.live_output and cfg.show_static_lights_apply_sequencer)

    def get_playback_status(self) -> Dict[str, Any]:
        with self.engine._state_lock:
            active = self.engine._mode == "sequencer"
            paused = bool(active and self.engine._paused)
            pos_ms = round(self.player.pos_ms, 1)
            live_output = self.player.live_output
            loop = self.player.loop
        active_id = self._manager.get_active_project_id() if self._manager is not None else ""
        return {
            "active": active,
            "paused": paused,
            "project_id": active_id,
            "pos_ms": pos_ms,
            "live_output": live_output,
            "loop": loop,
        }

    # ------------------------------------------------------------------
    # LayoutAwarePluginMixin & Media Rename Hook
    # ------------------------------------------------------------------
    def on_layout_mutated(
        self,
        remap_ref: Callable[[str], Optional[str]],
        stats: Optional[Dict[str, int]] = None,
    ) -> None:
        try:
            mgr = self.manager
            active_id = mgr.get_active_project_id()
            for meta in mgr.list_projects():
                pid = str(meta.get("id") or "")
                if not pid:
                    continue
                try:
                    proj = mgr.load_project(pid)
                except Exception:
                    continue
                p_changed = False
                for tr in proj.tracks:
                    nt = remap_ref(tr.target_id)
                    if nt is None:
                        if tr.target_id != "" or not tr.muted:
                            tr.target_id = ""
                            tr.muted = True
                            p_changed = True
                            if stats is not None and "tracks" in stats:
                                stats["tracks"] += 1
                    elif nt != tr.target_id:
                        tr.target_id = nt
                        p_changed = True
                        if stats is not None and "tracks" in stats:
                            stats["tracks"] += 1
                if p_changed:
                    saved_p = mgr.save_project(proj, force=True)
                    if stats is not None and "projects" in stats:
                        stats["projects"] += 1
                    if pid == active_id:
                        mgr.set_active_project(saved_p)
        except Exception as exc:
            logger.warning("Sequencer project remap skipped during layout update: %s", exc)

        try:
            rules_store = getattr(self.manager, "xlights_rules", None)
            if rules_store is not None:
                reg = rules_store.get_registry()
                x_changed = False
                for m in reg.models:
                    if m.mapped_target_id:
                        nt = remap_ref(m.mapped_target_id)
                        if nt is None:
                            m.mapped_target_id = ""
                            x_changed = True
                            if stats is not None and "xlights_models" in stats:
                                stats["xlights_models"] += 1
                        elif nt != m.mapped_target_id:
                            m.mapped_target_id = nt
                            x_changed = True
                            if stats is not None and "xlights_models" in stats:
                                stats["xlights_models"] += 1
                if x_changed:
                    rules_store.upsert_registry(reg.models, reg.groups)
        except Exception as exc:
            logger.warning("xLights model registry remap skipped during layout update: %s", exc)

    def on_media_renamed(self, old_name: str, new_name: str) -> None:
        with self.engine._state_lock:
            if self.player.session_media_file == old_name:
                self.player.session_media_file = new_name
        try:
            self.manager.rename_media_references(old_name, new_name)
        except Exception as exc:
            logger.warning(
                "Failed to update sequence project media references (%s -> %s): %s",
                old_name,
                new_name,
                exc,
            )

    # ------------------------------------------------------------------
    # WsRpcPluginMixin
    # ------------------------------------------------------------------
    async def handle_ws_action(
        self,
        msg_type: str,
        payload: Dict[str, Any],
        is_guest: bool,
        ws_hub: Any,
        sender: Any,
    ) -> Dict[str, Any]:
        if is_guest:
            raise PermissionError("Sequencer requires Admin access")
        if msg_type == "seq.scrub":
            t_ms = float(payload.get("t_ms", 0.0))
            live_out = payload.get("live_output")
            return await asyncio.to_thread(self.player.scrub, t_ms, live_out, True)
        if msg_type == "seq.play":
            res = await asyncio.to_thread(
                self.player.play,
                project_id=payload.get("project_id"),
                start_ms=payload.get("start_ms"),
                loop=bool(payload.get("loop", False)),
                loop_start_ms=int(payload.get("loop_start_ms") or 0),
                loop_end_ms=int(payload.get("loop_end_ms") or 0),
                live_output=payload.get("live_output"),
            )
            await ws_hub.broadcast_event("state_changed", {"scope": "all"})
            return res
        if msg_type == "seq.pause":
            return await asyncio.to_thread(
                self.player.pause,
                bool(payload.get("paused", True)),
                payload.get("pos_ms"),
            )
        if msg_type == "seq.stop":
            await asyncio.to_thread(
                self.player.stop,
                keep_pos=bool(payload.get("keep_pos", True)),
            )
            await ws_hub.broadcast_event("state_changed", {"scope": "all"})
            return {"ok": True}
        if msg_type == "seq.live_output":
            val = self.player.set_live_output(bool(payload.get("enabled", True)))
            await ws_hub.broadcast_event("state_changed", {"scope": "all"})
            return {"ok": True, "live_output": val}
        if msg_type == "seq.patch_project":
            raw_proj = payload.get("project")
            if not isinstance(raw_proj, dict):
                raise ValueError("Missing project payload")
            proj_obj = SequenceProject.model_validate(raw_proj)
            saved_rev = None
            if bool(payload.get("persist", False)):
                exp_raw = payload.get("expected_revision")
                exp_rev = int(exp_raw) if exp_raw is not None else None
                force_save = bool(payload.get("force", False))
                saved_proj = await asyncio.to_thread(
                    self.manager.save_project,
                    proj_obj,
                    self.engine.get_config(),
                    exp_rev,
                    force_save,
                )
                saved_rev = saved_proj.revision
            else:
                with self.engine._state_lock:
                    can_hot_swap = (
                        self.engine._mode != "sequencer"
                        or not self.player.session_project_id
                        or self.player.session_project_id == proj_obj.id
                    )
                if can_hot_swap:
                    with self.manager._lock:
                        self.manager._active_project = proj_obj
            if "t_ms" in payload:
                await asyncio.to_thread(self.player.scrub, float(payload["t_ms"]), None, True)
            return {"ok": True, "revision": saved_rev}
        raise KeyError(f"Unhandled WebSocket action '{msg_type}'")

    # ------------------------------------------------------------------
    # Router
    # ------------------------------------------------------------------
    def build_router(self, ws_hub: Any) -> Optional[APIRouter]:
        return create_sequencer_router(self, ws_hub)
