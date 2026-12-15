"""TP-Link Kasa / Tapo LAN Discovery & Async Device Manager.

Supports:
- Legacy XOR port 9999 devices (zero cloud login required: KP405 dimmers, HS103 plugs, KL130/KL135 bulbs, etc.)
- Modern KLAP v1/v2 devices over HTTP port 80 (uses optional TP-Link credentials stored in 0600 secrets)
- Multi-outlet power strips (KP303, HS300)
- Detection & clear user guidance for TPAP-only firmware devices (e.g., HS200 v5/v6 fw 1.4.0+)

NOTE: Kasa devices communicate via discrete LAN request/response JSON commands (~2-5 Hz ceiling)
and mechanical relays/TRIAC dimmers, so they are intentionally kept strictly OUT of xLights/Sequencer
shows (non-show Home, Groups, Scenes, and gentle ambient control only).
"""

from __future__ import annotations

import asyncio
import colorsys
import json
import logging
import re
import socket
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from .models import KasaConfig, KasaDeviceConfig

logger = logging.getLogger(__name__)

try:
    import kasa  # type: ignore
    from kasa import Credentials, Discover, LightState, Module  # type: ignore

    KASA_AVAILABLE = True
except Exception:  # pragma: no cover - optional fallback if not installed
    kasa = None  # type: ignore
    Credentials = None  # type: ignore
    Discover = None  # type: ignore
    LightState = None  # type: ignore
    Module = None  # type: ignore
    KASA_AVAILABLE = False

# Raw TP-Link UDP 20002 discovery packet (detects KLAP + TPAP devices even if unsupported by python-kasa)
_TPLINK_UDP20002_PROBE = bytes.fromhex("020000010000000000000000463cb5d3")


def normalize_kasa_id(raw: str) -> str:
    """Normalize a Kasa MAC or device_id into a compact lowercase identifier."""
    cleaned = re.sub(r"[^a-zA-Z0-9_]", "", (raw or "").strip().lower())
    return cleaned[:40]


def warmth_to_kelvin(warmth: float, min_k: int = 2500, max_k: int = 6500) -> int:
    """Convert TetraLED warmth (0..1) to Kelvin color temperature matching Hue/FW1906 curves."""
    w = max(0.0, min(1.0, float(warmth)))
    if w <= 0.733:
        ww = min(1.0, 0.45 + 0.75 * w)
        cw = max(0.0, 0.55 - 0.75 * w)
        tot = max(1e-6, ww + cw)
        mirek = (ww * 370.0 + cw * 153.0) / tot
    else:
        extra = (w - 0.733) / 0.267
        mirek = 370.0 + extra * 84.0
    kelvin = int(round(1_000_000.0 / max(150.0, mirek)))
    lo = min(min_k, max_k)
    hi = max(min_k, max_k)
    return max(lo, min(hi, kelvin))


def rgb_to_kasa_hsv(r: float, g: float, b: float) -> Tuple[int, int, int]:
    """Convert 0..255 RGB floats to Kasa HSV: hue (0..360), saturation (0..100), value (0..100)."""
    rf = max(0.0, min(1.0, float(r) / 255.0))
    gf = max(0.0, min(1.0, float(g) / 255.0))
    bf = max(0.0, min(1.0, float(b) / 255.0))
    h, s, v = colorsys.rgb_to_hsv(rf, gf, bf)
    return (
        int(round(h * 360.0)) % 360,
        max(0, min(100, int(round(s * 100.0)))),
        max(0, min(100, int(round(v * 100.0)))),
    )


def quantize_kasa_target(target: Dict[str, Any]) -> Dict[str, Any]:
    """Quantize a desired Kasa target dict to eliminate redundant LAN writes."""
    if not target.get("on", False):
        return {"on": False}
    bri = max(1, min(100, int(round(float(target.get("brightness", 100))))))
    if "kelvin" in target and target["kelvin"] is not None:
        k = int(round(float(target["kelvin"]) / 25.0) * 25)
        return {"on": True, "brightness": bri, "kelvin": k}
    if "hsv" in target and target["hsv"] is not None:
        h, s = target["hsv"]
        return {
            "on": True,
            "brightness": bri,
            "hsv": (int(round(float(h))) % 360, max(0, min(100, int(round(float(s)))))),
        }
    return {"on": True, "brightness": bri}


def build_kasa_light_action(
    target: Dict[str, Any],
    dev_cfg: KasaDeviceConfig,
    duration_ms: int = 120,
) -> Dict[str, Any]:
    """Build a capability-safe control action for a Kasa switch, dimmer, or color/CT bulb."""
    dur = max(0, int(duration_ms))
    if not target.get("on", False):
        return {"kind": "off", "transition": dur if dev_cfg.supports_dimming else None}

    if not dev_cfg.supports_dimming:
        # Plain relay plug or wall switch (HS103, HS200, KP303 outlet)
        return {"kind": "on"}

    bri = max(1, min(100, int(round(float(target.get("brightness", 100))))))
    if "kelvin" in target and target["kelvin"] is not None and dev_cfg.supports_ct:
        k = max(dev_cfg.min_kelvin, min(dev_cfg.max_kelvin, int(target["kelvin"])))
        return {
            "kind": "light_state",
            "light_on": True,
            "brightness": bri,
            "color_temp": k,
            "transition": dur,
        }
    if "hsv" in target and target["hsv"] is not None and dev_cfg.supports_color:
        h, s = target["hsv"]
        return {
            "kind": "light_state",
            "light_on": True,
            "brightness": bri,
            "hue": int(h) % 360,
            "saturation": max(0, min(100, int(s))),
            "transition": dur,
        }
    # Dimmer plug/switch (KP405, HS220) or dimmable-only bulb
    return {
        "kind": "light_state",
        "light_on": True,
        "brightness": bri,
        "transition": dur,
    }


def _scan_udp_20002_sync(timeout: float = 1.6) -> Dict[str, Dict[str, Any]]:
    """Lightweight UDP 20002 LAN scan to catch TPAP / KLAP devices python-kasa may skip."""
    found: Dict[str, Dict[str, Any]] = {}
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.settimeout(0.4)
        for bcast in ("255.255.255.255", "192.168.0.255", "192.168.1.255"):
            try:
                sock.sendto(_TPLINK_UDP20002_PROBE, (bcast, 20002))
            except OSError:
                pass
        deadline = time.monotonic() + max(0.5, timeout)
        while time.monotonic() < deadline:
            try:
                data, addr = sock.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            ip = addr[0]
            if ip in found or len(data) <= 16:
                continue
            try:
                body = json.loads(data[16:].decode("utf-8", errors="ignore"))
                res = body.get("result") or {}
                if res:
                    found[ip] = res
            except Exception:
                continue
    finally:
        sock.close()
    return found


def _extract_kasa_device_entries(dev: Any, ip: str, protocol: str) -> List[Dict[str, Any]]:
    """Convert a connected python-kasa Device into one or more normalized discovery dicts."""
    base_mac = normalize_kasa_id(getattr(dev, "mac", "") or getattr(dev, "device_id", "") or ip)
    model = str(getattr(dev, "model", "") or "").split("(")[0].strip()
    children = list(getattr(dev, "children", None) or [])

    if children:
        entries: List[Dict[str, Any]] = []
        for idx, child in enumerate(children):
            cid = f"{base_mac}_{idx}"
            cname = str(getattr(child, "alias", "") or f"{getattr(dev, 'alias', model) or 'Kasa Strip'} · Outlet {idx + 1}").strip()
            entries.append(
                {
                    "id": cid,
                    "name": cname,
                    "ip": ip,
                    "model": model,
                    "device_type": "strip",
                    "protocol": protocol,
                    "child_index": idx,
                    "power": bool(getattr(child, "is_on", False)),
                    "brightness": 255,
                    "supports_dimming": False,
                    "supports_color": False,
                    "supports_ct": False,
                    "min_kelvin": 2500,
                    "max_kelvin": 6500,
                    "requires_auth": protocol != "xor",
                    "unsupported_reason": "",
                }
            )
        return entries

    light_mod = None
    if Module is not None and getattr(dev, "modules", None):
        light_mod = dev.modules.get(Module.Light)
    feats = getattr(dev, "features", None) or {}
    has_dim = bool(light_mod is not None and ("brightness" in feats or getattr(light_mod, "brightness", None) is not None))
    has_col = bool(light_mod is not None and "hsv" in feats)
    has_ct = bool(light_mod is not None and "color_temp" in feats)

    min_k, max_k = 2500, 6500
    if has_ct and "color_temp" in feats:
        try:
            f_ct = feats["color_temp"]
            if getattr(f_ct, "minimum_value", None):
                min_k = int(f_ct.minimum_value)
            if getattr(f_ct, "maximum_value", None):
                max_k = int(f_ct.maximum_value)
        except Exception:
            pass

    if has_col or has_ct:
        dtype = "bulb"
    elif has_dim:
        dtype = "dimmer"
    else:
        dtype = "plug"

    cur_bri_pct = getattr(light_mod, "brightness", None) if light_mod is not None else None
    bri_255 = max(1, min(255, int(round(float(cur_bri_pct) * 2.55)))) if cur_bri_pct is not None else 255

    return [
        {
            "id": base_mac,
            "name": str(getattr(dev, "alias", "") or f"Kasa {model or ip}").strip(),
            "ip": ip,
            "model": model,
            "device_type": dtype,
            "protocol": protocol,
            "child_index": -1,
            "power": bool(getattr(dev, "is_on", False)),
            "brightness": bri_255,
            "supports_dimming": has_dim,
            "supports_color": has_col,
            "supports_ct": has_ct,
            "min_kelvin": min_k,
            "max_kelvin": max_k,
            "requires_auth": protocol != "xor",
            "unsupported_reason": "",
        }
    ]


async def discover_kasa_devices(
    username: str = "",
    password: str = "",
    timeout: float = 3.5,
) -> List[Dict[str, Any]]:
    """Discover all TP-Link Kasa/Tapo devices on the LAN (XOR 9999 + KLAP + TPAP detection)."""
    if not KASA_AVAILABLE or Discover is None:
        raise RuntimeError("python-kasa is not installed in the TetraManager Python environment")

    creds = Credentials(username, password) if (username and password and Credentials is not None) else None
    found_map = await Discover.discover(credentials=creds, discovery_timeout=max(1, int(round(timeout))))
    udp20002_raw = await asyncio.to_thread(_scan_udp_20002_sync, 1.5)

    out: List[Dict[str, Any]] = []
    seen_ips: set[str] = set()

    for ip, dev in sorted(found_map.items()):
        seen_ips.add(ip)
        ct = getattr(getattr(dev, "config", None), "connection_type", None)
        enc_raw = getattr(getattr(ct, "encryption_type", None), "value", "XOR")
        proto = str(enc_raw or "xor").lower()
        model = str(getattr(dev, "model", "") or "").split("(")[0].strip()

        try:
            await dev.update()
            out.extend(_extract_kasa_device_entries(dev, ip, proto))
        except Exception as exc:
            err_txt = str(exc)
            raw_info = udp20002_raw.get(ip) or {}
            mac_id = normalize_kasa_id(raw_info.get("mac") or raw_info.get("device_id") or getattr(dev, "device_id", "") or ip)
            is_dim_model = model.upper().startswith(("HS220", "KS220", "KS230", "KP405", "ES20M"))
            is_bulb_model = model.upper().startswith(("KL", "L5", "L6", "L9"))
            reason = (
                "Enter TP-Link account email & password above to authenticate"
                if (not creds and proto != "xor")
                else f"Auth/connect failed: {err_txt[:120]}"
            )
            out.append(
                {
                    "id": mac_id,
                    "name": f"Kasa {model or ip}",
                    "ip": ip,
                    "model": model or str(raw_info.get("device_model", "")).split("(")[0],
                    "device_type": "bulb" if is_bulb_model else ("dimmer" if is_dim_model else "plug"),
                    "protocol": proto,
                    "child_index": -1,
                    "power": False,
                    "brightness": 255,
                    "supports_dimming": is_dim_model or is_bulb_model,
                    "supports_color": is_bulb_model,
                    "supports_ct": is_bulb_model,
                    "min_kelvin": 2500,
                    "max_kelvin": 6500,
                    "requires_auth": True,
                    "unsupported_reason": reason,
                }
            )
        finally:
            try:
                await dev.disconnect()
            except Exception:
                pass

    # Include any UDP 20002 devices skipped by python-kasa (such as TPAP-only HS200 firmware 1.4.0+)
    for ip, res in sorted(udp20002_raw.items()):
        if ip in seen_ips:
            continue
        enc = str((res.get("mgt_encrypt_schm") or {}).get("encrypt_type") or "tpap").lower()
        model = str(res.get("device_model") or "").split("(")[0].strip()
        mac_id = normalize_kasa_id(res.get("mac") or res.get("device_id") or ip)
        is_dim_model = model.upper().startswith(("HS220", "KS220", "KS230", "KP405", "ES20M"))
        reason = (
            "TPAP firmware — enable Third-Party Compatibility in Kasa/Tapo app (Me → Third-Party Services) for local control"
            if enc == "tpap"
            else f"Unsupported protocol ({enc.upper()})"
        )
        out.append(
            {
                "id": mac_id,
                "name": f"Kasa {model or ip}",
                "ip": ip,
                "model": model,
                "device_type": "dimmer" if is_dim_model else "plug",
                "protocol": enc,
                "child_index": -1,
                "power": False,
                "brightness": 255,
                "supports_dimming": is_dim_model,
                "supports_color": False,
                "supports_ct": False,
                "min_kelvin": 2500,
                "max_kelvin": 6500,
                "requires_auth": True,
                "unsupported_reason": reason,
            }
        )

    out.sort(key=lambda d: (bool(d.get("unsupported_reason")), (d.get("name") or "").lower(), d.get("ip") or ""))
    return out


async def probe_single_kasa_device(
    ip: str,
    username: str = "",
    password: str = "",
) -> List[Dict[str, Any]]:
    """Directly query one Kasa device by LAN IP."""
    if not KASA_AVAILABLE or Discover is None:
        raise RuntimeError("python-kasa is not installed")
    creds = Credentials(username, password) if (username and password and Credentials is not None) else None
    dev = await Discover.discover_single(ip.strip(), credentials=creds)
    try:
        ct = getattr(getattr(dev, "config", None), "connection_type", None)
        proto = str(getattr(getattr(ct, "encryption_type", None), "value", "XOR") or "xor").lower()
        await dev.update()
        return _extract_kasa_device_entries(dev, ip.strip(), proto)
    finally:
        try:
            await dev.disconnect()
        except Exception:
            pass


def merge_kasa_devices(
    existing: List[KasaDeviceConfig],
    discovered: List[Dict[str, Any]],
) -> List[KasaDeviceConfig]:
    """Merge discovered LAN Kasa devices with saved config cleanly.

    - Preserves power, brightness, effect, privacy, and custom names for existing devices.
    - Initializes brand-new devices from their live physical LAN state so currently-off
      devices stay off and currently-on dimmers keep their current level.
    - Retains any previously saved devices that didn't respond to this broadcast scan.
    """
    by_id: Dict[str, KasaDeviceConfig] = {d.id: d for d in existing}
    by_ip: Dict[str, KasaDeviceConfig] = {d.ip: d for d in existing if d.ip and d.child_index < 0}

    merged: List[KasaDeviceConfig] = []
    seen_ids: set[str] = set()

    for raw in discovered:
        did = normalize_kasa_id(str(raw.get("id") or ""))
        if not did or did in seen_ids:
            continue
        seen_ids.add(did)
        ip = str(raw.get("ip") or "")
        prev = by_id.get(did) or (by_ip.get(ip) if int(raw.get("child_index", -1)) < 0 else None)

        raw_name = str(raw.get("name") or f"Kasa {ip}").strip()
        if prev is not None:
            # Upgrade placeholder "Kasa HS220" name once real alias is fetched after auth; keep custom names
            prev_is_placeholder = (not prev.name) or prev.name.startswith("Kasa ")
            raw_is_placeholder = raw_name.startswith("Kasa ")
            name = raw_name if (prev_is_placeholder and not raw_is_placeholder) else (prev.name or raw_name)
            merged.append(
                KasaDeviceConfig(
                    id=did,
                    name=name,
                    ip=ip or prev.ip,
                    model=str(raw.get("model") or prev.model),
                    device_type=str(raw.get("device_type") or prev.device_type),
                    protocol=str(raw.get("protocol") or prev.protocol),
                    child_index=int(raw.get("child_index", prev.child_index)),
                    power=prev.power,
                    brightness=prev.brightness,
                    effect=prev.effect.model_copy(deep=True) if prev.effect is not None else None,
                    transition=prev.transition.model_copy(deep=True) if prev.transition is not None else None,
                    private=bool(prev.private),
                    show_behavior=prev.show_behavior,
                    supports_dimming=bool(raw.get("supports_dimming", prev.supports_dimming)),
                    supports_color=bool(raw.get("supports_color", prev.supports_color)),
                    supports_ct=bool(raw.get("supports_ct", prev.supports_ct)),
                    min_kelvin=int(raw.get("min_kelvin", prev.min_kelvin)),
                    max_kelvin=int(raw.get("max_kelvin", prev.max_kelvin)),
                    requires_auth=bool(raw.get("requires_auth", prev.requires_auth)),
                    unsupported_reason=str(raw.get("unsupported_reason", "")),
                )
            )
        else:
            merged.append(
                KasaDeviceConfig(
                    id=did,
                    name=raw_name,
                    ip=ip,
                    model=str(raw.get("model") or ""),
                    device_type=str(raw.get("device_type") or "plug"),
                    protocol=str(raw.get("protocol") or "xor"),
                    child_index=int(raw.get("child_index", -1)),
                    power=bool(raw.get("power", False)),
                    brightness=max(1, min(255, int(raw.get("brightness", 255)))),
                    effect=None,
                    private=False,
                    supports_dimming=bool(raw.get("supports_dimming", False)),
                    supports_color=bool(raw.get("supports_color", False)),
                    supports_ct=bool(raw.get("supports_ct", False)),
                    min_kelvin=int(raw.get("min_kelvin", 2500)),
                    max_kelvin=int(raw.get("max_kelvin", 6500)),
                    requires_auth=bool(raw.get("requires_auth", False)),
                    unsupported_reason=str(raw.get("unsupported_reason", "")),
                )
            )

    for prev in existing:
        if prev.id not in seen_ids:
            merged.append(prev.model_copy(deep=True))

    merged.sort(key=lambda d: (bool(d.unsupported_reason), d.name.lower(), d.id))
    return merged


# ------------------------------------------------------------------
# Background Non-Blocking Async Kasa Control Worker
# ------------------------------------------------------------------
class KasaManager:
    """Dedicated background asyncio thread controlling Kasa LAN devices cleanly.

    - Immediate power toggles (with incandescent-style transitions on dimmers/bulbs).
    - Coalesced static brightness/color slider writes (~150 ms).
    - Safe gentle rate-limiting (~0.75 s) for animated ambient effects on dimmers/color bulbs.
    - Never chatters mechanical relay switches/plugs during animated modes.
    """

    def __init__(
        self,
        get_kasa_config: Callable[[], KasaConfig],
        get_credentials: Callable[[], Tuple[str, str]],
    ) -> None:
        self._get_kasa_config = get_kasa_config
        self._get_credentials = get_credentials
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: Optional[threading.Thread] = None

        self._targets: Dict[str, Dict[str, Any]] = {}
        self._animated_ids: set[str] = set()
        self._transitions: Dict[str, Tuple[int, int]] = {}
        self._last_applied: Dict[str, Dict[str, Any]] = {}
        self._last_static_sync_mono: float = 0.0
        self._last_anim_sync_mono: float = 0.0
        self._boot_mono: float = time.monotonic()
        self._boot_resync_offsets: List[float] = [15.0, 40.0, 80.0]

        # Live telemetry per device_id
        self._device_status: Dict[str, Dict[str, Any]] = {}
        self.updates_sent: int = 0
        self.last_error: str = ""

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run_thread, name="KasaWorker", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread:
            self._thread.join(timeout=3.0)
            self._thread = None

    def notify_config_changed(self) -> None:
        self._wake.set()

    def submit_targets(
        self,
        targets: Dict[str, Dict[str, Any]],
        animated_ids: Optional[set[str]] = None,
        transitions: Optional[Dict[str, Tuple[int, int]]] = None,
    ) -> None:
        cfg = self._get_kasa_config()
        if not cfg.enabled or not cfg.devices:
            return
        quantized = {str(did): quantize_kasa_target(t) for did, t in targets.items()}
        anim_set = set(animated_ids) if animated_ids else set()
        with self._lock:
            if transitions is not None:
                self._transitions = dict(transitions)
            changed = (quantized != self._targets) or (anim_set != self._animated_ids)
            if changed:
                self._targets = quantized
                self._animated_ids = anim_set
        if changed:
            self._wake.set()

    def get_status(self) -> Dict[str, Any]:
        cfg = self._get_kasa_config()
        with self._lock:
            dev_st = {k: dict(v) for k, v in self._device_status.items()}
        controllable = [d for d in cfg.devices if d.ip and not d.unsupported_reason]
        online_count = sum(1 for d in controllable if dev_st.get(d.id, {}).get("online", False))
        return {
            "available": KASA_AVAILABLE,
            "enabled": bool(cfg.enabled),
            "device_count": len(cfg.devices),
            "controllable_count": len(controllable),
            "online_count": online_count,
            "updates_sent": self.updates_sent,
            "last_error": self.last_error,
            "devices": dev_st,
        }

    def _run_thread(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(self._async_loop())
        finally:
            try:
                loop.close()
            except Exception:
                pass

    async def _async_loop(self) -> None:
        # Persistent connection pool keyed by (ip, cred_sig) -> kasa.Device
        handles: Dict[Tuple[str, str], Any] = {}
        retry_after: Dict[str, float] = {}

        async def _close_all() -> None:
            for dev in list(handles.values()):
                try:
                    await dev.disconnect()
                except Exception:
                    pass
            handles.clear()

        try:
            while not self._stop.is_set():
                cfg = self._get_kasa_config()
                active_devs = [d for d in cfg.devices if d.ip and not d.unsupported_reason]

                if not (KASA_AVAILABLE and cfg.enabled and active_devs):
                    if handles:
                        await _close_all()
                    self._last_applied.clear()
                    with self._lock:
                        self._device_status.clear()
                    await asyncio.to_thread(self._wake.wait, 0.5)
                    self._wake.clear()
                    continue

                with self._lock:
                    targets = dict(self._targets)
                    anim_ids = set(self._animated_ids)
                    tr_map = dict(self._transitions)

                if not targets:
                    await asyncio.to_thread(self._wake.wait, 0.5)
                    self._wake.clear()
                    continue

                now_mono = time.monotonic()
                boot_elapsed = now_mono - self._boot_mono
                boot_resync_due = bool(
                    self._last_applied
                    and self._boot_resync_offsets
                    and boot_elapsed >= self._boot_resync_offsets[0]
                )
                if boot_resync_due:
                    self._last_applied.clear()

                dev_by_id = {d.id: d for d in active_devs}
                changed_ids = {
                    did
                    for did, tgt in targets.items()
                    if did in dev_by_id
                    and self._last_applied.get(did) != tgt
                    and now_mono >= retry_after.get(did, 0.0)
                }

                if not changed_ids:
                    await asyncio.to_thread(self._wake.wait, 0.4)
                    self._wake.clear()
                    continue

                # Prioritize immediate power On/Off, coalesced static sliders, and safe gentle animated updates
                power_ids = {
                    did
                    for did in changed_ids
                    if (did not in self._last_applied)
                    or (bool((self._last_applied.get(did) or {}).get("on", False)) != bool(targets[did].get("on", False)))
                }
                static_ids = {did for did in changed_ids if did not in anim_ids} - power_ids
                anim_changed = {did for did in changed_ids if did in anim_ids} - power_ids

                to_send: set[str] = set(power_ids)
                send_dur = 60

                if static_ids and (power_ids or (now_mono - self._last_static_sync_mono) >= 0.10):
                    to_send |= static_ids

                if anim_changed:
                    # Safe ~1.25 Hz ceiling so Kasa Wi-Fi firmware never stalls or overheats
                    anim_interval = max(0.75, 0.25 * max(1, len(anim_ids)))
                    if (now_mono - self._last_anim_sync_mono) >= anim_interval:
                        to_send |= anim_changed
                        if not power_ids and not static_ids:
                            send_dur = int(min(1500, anim_interval * 920))
                        self._last_anim_sync_mono = now_mono

                if not to_send:
                    wait_s = max(0.015, 0.10 - (now_mono - self._last_static_sync_mono)) if static_ids else 0.15
                    await asyncio.to_thread(self._wake.wait, wait_s)
                    self._wake.clear()
                    continue

                user, pwd = self._get_credentials()
                cred_sig = f"{user}:{len(pwd)}"
                creds = Credentials(user, pwd) if (user and pwd and Credentials is not None) else None

                # Drop stale handles if IP or credentials changed
                active_keys = {(d.ip, cred_sig) for d in active_devs}
                for key in list(handles.keys()):
                    if key not in active_keys:
                        try:
                            await handles.pop(key).disconnect()
                        except Exception:
                            pass

                for did in sorted(to_send):
                    if self._stop.is_set():
                        break
                    dev_cfg = dev_by_id.get(did)
                    if dev_cfg is None:
                        continue
                    tgt = targets[did]
                    prev = self._last_applied.get(did)
                    prev_on = bool(prev.get("on", False)) if prev is not None else None
                    new_on = bool(tgt.get("on", False))

                    on_ms, off_ms = tr_map.get(did, (420, 550))
                    if not new_on:
                        ch_dur = off_ms if prev_on is True else send_dur
                    elif prev_on is False:
                        ch_dur = on_ms
                    else:
                        ch_dur = send_dur

                    action = build_kasa_light_action(tgt, dev_cfg, duration_ms=ch_dur)
                    hkey = (dev_cfg.ip, cred_sig)
                    try:
                        dev = handles.get(hkey)
                        if dev is None:
                            dev = await Discover.discover_single(dev_cfg.ip, credentials=creds)
                            await dev.update()
                            handles[hkey] = dev

                        target_dev = dev
                        if dev_cfg.child_index >= 0:
                            children = list(getattr(dev, "children", None) or [])
                            if dev_cfg.child_index < len(children):
                                target_dev = children[dev_cfg.child_index]

                        await self._execute_action(target_dev, action)
                        self._last_applied[did] = dict(tgt)
                        self.updates_sent += 1
                        retry_after.pop(did, None)
                        with self._lock:
                            self._device_status[did] = {
                                "online": True,
                                "last_error": "",
                                "last_sync": time.time(),
                            }
                    except Exception as exc:
                        err_msg = str(exc)[:140]
                        logger.warning("Kasa command failed for '%s' (%s): %s", dev_cfg.name, dev_cfg.ip, err_msg)
                        self.last_error = f"{dev_cfg.name}: {err_msg}"
                        retry_after[did] = time.monotonic() + 5.0
                        bad = handles.pop(hkey, None)
                        if bad is not None:
                            try:
                                await bad.disconnect()
                            except Exception:
                                pass
                        with self._lock:
                            self._device_status[did] = {
                                "online": False,
                                "last_error": err_msg,
                                "last_sync": time.time(),
                            }

                self._last_static_sync_mono = time.monotonic()
                if boot_resync_due:
                    while self._boot_resync_offsets and boot_elapsed >= self._boot_resync_offsets[0]:
                        self._boot_resync_offsets.pop(0)

                await asyncio.to_thread(self._wake.wait, 0.15 if anim_ids else 0.4)
                self._wake.clear()
        finally:
            await _close_all()

    @staticmethod
    async def _execute_action(dev: Any, action: Dict[str, Any]) -> None:
        kind = action.get("kind")
        lm = dev.modules.get(Module.Light) if (Module is not None and getattr(dev, "modules", None)) else None

        if kind == "off":
            trans = action.get("transition")
            if lm is not None and LightState is not None:
                await lm.set_state(LightState(light_on=False, transition=trans))
            else:
                await dev.turn_off()
        elif kind == "on":
            await dev.turn_on()
        elif kind == "light_state":
            if lm is not None and LightState is not None:
                kwargs: Dict[str, Any] = {
                    "light_on": True,
                    "brightness": int(action.get("brightness", 100)),
                    "transition": action.get("transition"),
                }
                if "color_temp" in action:
                    kwargs["color_temp"] = int(action["color_temp"])
                elif "hue" in action and "saturation" in action:
                    kwargs["hue"] = int(action["hue"])
                    kwargs["saturation"] = int(action["saturation"])
                await lm.set_state(LightState(**kwargs))
            else:
                await dev.turn_on()
