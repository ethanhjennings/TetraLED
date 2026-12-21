"""FastAPI routes for the Philips Hue Bridge plugin (/api/hue/*)."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any, Dict, List, Literal, Optional

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from ...models import EffectOverride, TransitionConfig
from ...plugin_host import validate_lan_ip
from .diagnostics import run_hue_network_probe
from .models import HueChannelConfig
from .streamer import (
    discover_hue_bridges,
    list_hue_areas_and_lights,
    merge_hue_channels_with_bridge,
    pair_hue_bridge,
    sync_hue_bridge_zones,
)

if TYPE_CHECKING:
    from .plugin import HuePlugin

logger = logging.getLogger(__name__)


class HuePairRequest(BaseModel):
    bridge_ip: str


class HueConfigUpdate(BaseModel):
    enabled: Optional[bool] = None
    bridge_ip: Optional[str] = None
    area_id: Optional[str] = None
    area_name: Optional[str] = None
    stream_proxy_id: Optional[str] = None
    fseq_start_channel: Optional[int] = None
    fseq_mode: Optional[str] = None
    latency_offset_ms: Optional[int] = None
    max_fps: Optional[int] = None
    smoothing_ms: Optional[int] = None
    native_static_idle: Optional[bool] = None
    include_extra_lights: Optional[bool] = None
    slider_group_interval_ms: Optional[int] = None
    channels: Optional[List[HueChannelConfig]] = None


class HueChannelPatch(BaseModel):
    power: Optional[bool] = None
    brightness: Optional[int] = None
    name: Optional[str] = None
    effect: Optional[EffectOverride] = None
    clear_effect: bool = False
    transition: Optional[TransitionConfig] = None
    clear_transition: bool = False
    private: Optional[bool] = None
    visibility: Optional[Literal["public", "private", "invisible"]] = None
    disabled: Optional[bool] = None
    show_behavior: Optional[Literal["global", "turn_off", "dim", "keep"]] = None
    live: bool = False


def create_hue_router(plugin: "HuePlugin", ws_hub: Any) -> APIRouter:
    router = APIRouter()

    def _safe_cfg(h, is_guest: bool = False) -> Dict[str, Any]:
        cfg_safe = h.model_dump()
        cfg_safe["paired"] = bool(h.username and h.client_key)
        cfg_safe["client_key"] = "***" if h.client_key else ""
        cfg_safe["username"] = "***" if h.username else ""
        if is_guest:
            priv_cids = plugin.engine._private_custom_effect_ids()
            cfg_safe["bridge_ip"] = ""
            chs = []
            for ch in h.channels:
                if ch.visibility == "invisible":
                    continue
                cd = plugin._channel_dict_with_playback_overlay(ch)
                if cd.get("effect"):
                    cd["effect"] = plugin.engine.redact_effect_dict_for_guest(cd["effect"], priv_cids)
                chs.append(cd)
            cfg_safe["channels"] = chs
        else:
            cfg_safe["channels"] = [
                plugin._channel_dict_with_playback_overlay(ch) for ch in h.channels
            ]
        return cfg_safe

    @router.get("/api/hue/status")
    async def get_hue_status(request: Request):
        is_guest = getattr(request.state, "auth_role", "admin") == "guest"
        h = plugin.get_config_snapshot()
        return {"config": _safe_cfg(h, is_guest=is_guest), "status": plugin.get_status()}

    @router.post("/api/hue/network-probe")
    async def api_hue_network_probe(request: Request):
        if getattr(request.state, "auth_role", "admin") == "guest":
            raise HTTPException(status_code=403, detail="Admin access required for network diagnostics")
        return await run_hue_network_probe(plugin)

    @router.post("/api/hue/dtls-stats/reset")
    async def api_hue_reset_dtls_stats(request: Request):
        if getattr(request.state, "auth_role", "admin") == "guest":
            raise HTTPException(status_code=403, detail="Admin access required")
        plugin.streamer.reset_dtls_stats()
        return {"ok": True, "status": plugin.get_status()}

    @router.post("/api/hue/discover")
    async def api_discover_hue():
        bridges = await discover_hue_bridges()
        return {"bridges": bridges}

    @router.post("/api/hue/pair")
    async def api_pair_hue(req: HuePairRequest):
        try:
            ip = validate_lan_ip(req.bridge_ip, "Hue Bridge IP")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        try:
            creds = await pair_hue_bridge(ip)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc))

        saved = plugin.update_config(creds)
        areas = []
        lights = []
        try:
            areas, lights = await list_hue_areas_and_lights(saved.bridge_ip, saved.username)
        except Exception as exc:
            logger.warning("Paired Hue Bridge, but failed to list areas/lights: %s", exc)
        await ws_hub.broadcast_event("state_changed", {"scope": "hue"})
        return {"ok": True, "bridge_ip": saved.bridge_ip, "areas": areas, "lights": lights}

    @router.get("/api/hue/areas")
    async def api_hue_areas():
        h = plugin.get_config_snapshot()
        if not h.bridge_ip or not h.username:
            raise HTTPException(status_code=400, detail="Pair a Hue Bridge first")
        try:
            areas, lights = await list_hue_areas_and_lights(h.bridge_ip, h.username)
            return {"areas": areas, "lights": lights}
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Failed to query Hue Bridge: {exc}")

    @router.post("/api/hue/sync-lights")
    async def api_hue_sync_lights():
        h = plugin.get_config_snapshot()
        if not h.bridge_ip or not h.username:
            raise HTTPException(status_code=400, detail="Pair a Hue Bridge first")
        try:
            areas, lights = await list_hue_areas_and_lights(h.bridge_ip, h.username)
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Failed to query Hue Bridge: {exc}")

        area_obj = next((a for a in areas if a.get("id") == h.area_id), None) if h.area_id else None
        merged = merge_hue_channels_with_bridge(
            existing_channels=h.channels,
            area_obj=area_obj,
            all_lights=lights,
            include_extra_lights=bool(h.include_extra_lights),
        )
        updates: Dict[str, Any] = {"channels": [c.model_dump() for c in merged]}
        if area_obj is not None:
            updates["area_name"] = area_obj.get("name") or h.area_name
        saved = plugin.update_config(updates)
        await ws_hub.broadcast_event("state_changed", {"scope": "hue"})
        return {
            "ok": True,
            "areas": areas,
            "lights": lights,
            "ent_count": len(saved.entertainment_channels()),
            "extra_count": len(saved.extra_channels()),
            "config": _safe_cfg(saved, is_guest=False),
            "status": plugin.get_status(),
        }

    @router.post("/api/hue/sync-zones")
    async def api_sync_hue_zones(request: Request):
        if getattr(request.state, "auth_role", "admin") == "guest":
            raise HTTPException(status_code=403, detail="Admin access required")
        h = plugin.get_config_snapshot()
        if not h.bridge_ip or not h.username:
            raise HTTPException(status_code=400, detail="Hue Bridge is not paired")
        ch_to_lid = {ch.channel_id: ch.light_id for ch in h.channels if ch.light_id}
        cfg = plugin.engine.get_config()
        group_pairs: List[tuple[str, List[str]]] = []
        for g in cfg.groups:
            lids: List[str] = []
            for m in g.members or []:
                if isinstance(m, str) and m.startswith("hue:"):
                    try:
                        cid = int(m.split(":", 1)[1])
                    except ValueError:
                        continue
                    lid = ch_to_lid.get(cid)
                    if lid:
                        lids.append(lid)
            if len(set(lids)) >= 2:
                group_pairs.append((g.name, lids))
        try:
            result = await sync_hue_bridge_zones(h.bridge_ip, h.username, group_pairs)
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Hue zone sync failed: {exc}")
        plugin.streamer.notify_config_changed()
        return {"ok": True, **result}

    @router.post("/api/hue/config")
    async def api_update_hue_config(req: HueConfigUpdate):
        updates = req.model_dump(exclude_none=True)
        if "bridge_ip" in updates and updates["bridge_ip"].strip():
            try:
                updates["bridge_ip"] = validate_lan_ip(updates["bridge_ip"], "Hue Bridge IP")
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc))
        saved = plugin.update_config(updates)
        await ws_hub.broadcast_event("state_changed", {"scope": "hue"})
        return {"ok": True, "config": _safe_cfg(saved, is_guest=False), "status": plugin.get_status()}

    @router.patch("/api/hue/channels/{channel_id}")
    async def api_patch_hue_channel(channel_id: int, req: HueChannelPatch, request: Request):
        is_guest = getattr(request.state, "auth_role", "admin") == "guest"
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
                raise HTTPException(
                    status_code=403,
                    detail="Guest Mode cannot rename Hue lights, change privacy, or edit fade/show settings",
                )
            h_cur = plugin.get_config_snapshot()
            ch_cur = next((c for c in h_cur.channels if c.channel_id == channel_id), None)
            if ch_cur is not None and ch_cur.private:
                raise HTTPException(status_code=403, detail="This light is private")
            if req.effect is not None and not req.clear_effect:
                try:
                    req.effect = plugin.engine._sanitize_guest_effect_override(req.effect)
                except PermissionError as exc:
                    raise HTTPException(status_code=403, detail=str(exc))
        try:
            kwargs = dict(
                channel_id=channel_id,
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
            saved = (
                plugin.update_channel(**kwargs)
                if req.live
                else await asyncio.to_thread(plugin.update_channel, **kwargs)
            )
            await ws_hub.broadcast_event("state_changed", {"scope": "hue"})
            ch_list = [
                plugin._channel_dict_with_playback_overlay(c)
                for c in saved.channels
                if (not is_guest) or (c.visibility != "invisible")
            ]
            return {"ok": True, "channels": ch_list}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    return router
