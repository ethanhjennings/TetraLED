"""FastAPI routes for the TP-Link Kasa plugin (/api/kasa/*)."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any, Dict, List, Literal, Optional

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from ...models import EffectOverride, TransitionConfig
from ...plugin_host import validate_lan_ip
from .manager import discover_kasa_devices, merge_kasa_devices, probe_single_kasa_device
from .models import KasaDeviceConfig

if TYPE_CHECKING:
    from .plugin import KasaPlugin


class KasaConfigUpdate(BaseModel):
    enabled: Optional[bool] = None
    poll_enabled: Optional[bool] = None
    poll_interval_sec: Optional[float] = None
    show_manual_switch_policy: Optional[Literal["override", "enforce"]] = None
    allow_animations: Optional[bool] = None
    username: Optional[str] = None
    password: Optional[str] = None
    clear_credentials: bool = False
    devices: Optional[List[KasaDeviceConfig]] = None


class KasaAddIpRequest(BaseModel):
    ip: str


class KasaDevicePatch(BaseModel):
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
    animate_behavior: Optional[Literal["global", "static", "animate"]] = None
    live: bool = False


def create_kasa_router(plugin: "KasaPlugin", ws_hub: Any) -> APIRouter:
    router = APIRouter()

    def _kasa_payload(is_guest: bool = False) -> Dict[str, Any]:
        k = plugin.get_config_snapshot()
        st = plugin.get_status()
        creds = plugin.get_credentials_public_status()
        cfg_safe = k.model_dump()
        if is_guest:
            priv_cids = plugin.engine._private_custom_effect_ids()
            devs = []
            for d in k.devices:
                if d.visibility == "invisible":
                    continue
                dd = plugin._device_dict_with_playback_overlay(d, strip_ip=True)
                if dd.get("effect"):
                    dd["effect"] = plugin.engine.redact_effect_dict_for_guest(dd["effect"], priv_cids)
                devs.append(dd)
            cfg_safe["devices"] = devs
            creds = {"username": "", "has_password": False, "has_credentials": False}
            inv_ids = {d.id for d in k.devices if d.visibility == "invisible"}
            st = dict(st)
            st["devices"] = {
                did: v for did, v in (st.get("devices") or {}).items() if did not in inv_ids
            }
        else:
            cfg_safe["devices"] = [
                plugin._device_dict_with_playback_overlay(d, strip_ip=False)
                for d in k.devices
            ]
        return {"config": cfg_safe, "status": st, "credentials": creds}

    @router.get("/api/kasa/status")
    async def get_kasa_status(request: Request):
        is_guest = getattr(request.state, "auth_role", "admin") == "guest"
        return _kasa_payload(is_guest=is_guest)

    @router.post("/api/kasa/discover")
    async def api_kasa_discover():
        user, pwd = plugin.get_credentials()
        try:
            found = await discover_kasa_devices(username=user, password=pwd, timeout=3.5)
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Kasa discovery failed: {exc}")
        cur = plugin.get_config_snapshot()
        merged = merge_kasa_devices(cur.devices, found)
        plugin.update_config({"devices": [d.model_dump() for d in merged]})
        await ws_hub.broadcast_event("state_changed", {"scope": "kasa"})
        payload = _kasa_payload(is_guest=False)
        payload["ok"] = True
        payload["discovered_count"] = len(found)
        return payload

    @router.post("/api/kasa/add-ip")
    async def api_kasa_add_ip(req: KasaAddIpRequest):
        try:
            ip = validate_lan_ip(req.ip, "Kasa device IP")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        user, pwd = plugin.get_credentials()
        try:
            entries = await probe_single_kasa_device(ip, username=user, password=pwd)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Could not connect to Kasa device at {ip}: {exc}")
        cur = plugin.get_config_snapshot()
        merged = merge_kasa_devices(cur.devices, entries)
        plugin.update_config({"devices": [d.model_dump() for d in merged]})
        await ws_hub.broadcast_event("state_changed", {"scope": "kasa"})
        payload = _kasa_payload(is_guest=False)
        payload["ok"] = True
        payload["added_count"] = len(entries)
        return payload

    @router.post("/api/kasa/config")
    async def api_update_kasa_config(req: KasaConfigUpdate):
        if req.clear_credentials or req.username is not None or req.password is not None:
            plugin.set_credentials(
                username=req.username,
                password=req.password,
                clear=bool(req.clear_credentials),
            )
        updates: Dict[str, Any] = {}
        if req.enabled is not None:
            updates["enabled"] = bool(req.enabled)
        if req.poll_enabled is not None:
            updates["poll_enabled"] = bool(req.poll_enabled)
        if req.poll_interval_sec is not None:
            updates["poll_interval_sec"] = max(1.0, min(60.0, float(req.poll_interval_sec)))
        if req.show_manual_switch_policy is not None:
            updates["show_manual_switch_policy"] = req.show_manual_switch_policy
        if req.allow_animations is not None:
            updates["allow_animations"] = bool(req.allow_animations)
        if req.devices is not None:
            clean_devs = []
            for d in req.devices:
                dd = d.model_dump()
                if dd.get("ip") and str(dd["ip"]).strip():
                    try:
                        dd["ip"] = validate_lan_ip(str(dd["ip"]), f"Kasa device '{dd.get('name') or dd.get('id')}' IP")
                    except ValueError as exc:
                        raise HTTPException(status_code=400, detail=str(exc))
                clean_devs.append(dd)
            updates["devices"] = clean_devs
        if updates:
            plugin.update_config(updates)
        await ws_hub.broadcast_event("state_changed", {"scope": "kasa"})
        payload = _kasa_payload(is_guest=False)
        payload["ok"] = True
        return payload

    @router.patch("/api/kasa/devices/{device_id}")
    async def api_patch_kasa_device(device_id: str, req: KasaDevicePatch, request: Request):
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
                or req.animate_behavior is not None
            ):
                raise HTTPException(
                    status_code=403,
                    detail="Guest Mode cannot rename Kasa devices, change privacy, or edit fade/show/animation settings",
                )
            k_cur = plugin.get_config_snapshot()
            d_cur = next((d for d in k_cur.devices if d.id == device_id), None)
            if d_cur is not None and d_cur.private:
                raise HTTPException(status_code=403, detail="This light is private")
            if req.effect is not None and not req.clear_effect:
                try:
                    req.effect = plugin.engine._sanitize_guest_effect_override(req.effect)
                except PermissionError as exc:
                    raise HTTPException(status_code=403, detail=str(exc))
        try:
            kwargs = dict(
                device_id=device_id,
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
            saved = (
                plugin.update_device(**kwargs)
                if req.live
                else await asyncio.to_thread(plugin.update_device, **kwargs)
            )
            await ws_hub.broadcast_event("state_changed", {"scope": "kasa"})
            d_list = [
                plugin._device_dict_with_playback_overlay(d, strip_ip=is_guest)
                for d in saved.devices
                if (not is_guest) or (d.visibility != "invisible")
            ]
            return {"ok": True, "devices": d_list}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    @router.post("/api/kasa/poll-now")
    async def api_kasa_poll_now():
        updated = await asyncio.to_thread(plugin.poll_now_sync, 2.5)
        if updated:
            await ws_hub.broadcast_event("state_changed", {"scope": "kasa"})
        payload = _kasa_payload(is_guest=False)
        payload["ok"] = True
        payload["updated_count"] = int(updated)
        return payload

    @router.delete("/api/kasa/devices/{device_id}")
    async def api_delete_kasa_device(device_id: str):
        removed = plugin.delete_device(device_id)
        if not removed:
            raise HTTPException(status_code=404, detail=f"Kasa device '{device_id}' not found")
        await ws_hub.broadcast_event("state_changed", {"scope": "kasa"})
        payload = _kasa_payload(is_guest=False)
        payload["ok"] = True
        return payload

    return router
