"""Philips Hue Bridge Entertainment API v2 (DTLS 1.2 PSK over UDP 2100).

Features:
- Local Hue Bridge discovery, link-button pairing (generates application key + DTLS clientkey),
  and Entertainment Area / bulb listing via CLIP v2 HTTPS API.
- Zero-dependency native OpenSSL 3 DTLS 1.2 PSK client using ctypes -> libssl.so.3.
- Lookahead pre-fire playout queue: fires Hue Entertainment UDP frames `latency_offset_ms`
  BEFORE TetraNode ESP32s latch so Hue bulbs stay dead-locked in sync with ESP32 LED strips!
"""

from __future__ import annotations

import collections
import concurrent.futures
import ctypes
import ctypes.util
import logging
import math
import select
import socket
import struct
import sys
import threading
import time
from typing import Any, Deque, Dict, List, Optional, Tuple

import httpx

from .models import HueChannelConfig, HueConfig
from ...time_sync import master_clock_us

logger = logging.getLogger(__name__)


class _SuppressHueKeepaliveFilter(logging.Filter):
    """Hide silent Hue TLS keepalive pings (`GET .../resource/bridge 200 OK`) from httpx INFO logs."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:
            return True
        if "/clip/v2/resource/bridge " in msg and "200 OK" in msg and "GET " in msg:
            return False
        return True


_httpx_logger = logging.getLogger("httpx")
if not any(isinstance(f, _SuppressHueKeepaliveFilter) for f in _httpx_logger.filters):
    _httpx_logger.addFilter(_SuppressHueKeepaliveFilter())

HUE_DTLS_PORT = 2100
HUESTREAM_MAGIC = b"HueStream"
# Managed companion Entertainment Area holding only the currently-animated subset of bulbs
# so static Entertainment bulbs remain in true native CLIP v2 full-brightness idle mode.
MANAGED_ACTIVE_AREA_NAME = "TetraLED: Active"
_SUBSET_SWITCH_DEBOUNCE_S = 0.40
_SUBSET_RETRY_BACKOFF_S = 30.0
BIO_NOCLOSE = 0
BIO_CTRL_DGRAM_SET_CONNECTED = 32
SSL_ERROR_WANT_READ = 2
SSL_ERROR_WANT_WRITE = 3

# OpenSSL PSK client callback signature:
# unsigned int (*cb)(SSL *ssl, const char *hint, char *identity, unsigned int max_identity_len,
#                    unsigned char *psk, unsigned int max_psk_len)
PSK_CLIENT_CB = ctypes.CFUNCTYPE(
    ctypes.c_uint,
    ctypes.c_void_p,
    ctypes.c_void_p,
    ctypes.c_void_p,
    ctypes.c_uint,
    ctypes.c_void_p,
    ctypes.c_uint,
)


def rgbcct_to_hue_xy_bri(
    r: float, g: float, b: float, ww: float = 0.0, cw: float = 0.0
) -> Tuple[float, float, float]:
    """Interpolate 5-channel RGBCCT (R, G, B, WW, CW) into Hue CIE 1931 xy + Brightness.

    Accepts either 8-bit ints or floating-point 0..255 interpolated values for full
    16-bit Hue output precision. Maps Warm White (WW) to ~2700K (x=0.4596, y=0.4105)
    and Cool White (CW) to ~6500K (x=0.3127, y=0.3290).
    """
    rf = max(0.0, min(1.0, r / 255.0))
    gf = max(0.0, min(1.0, g / 255.0))
    bf = max(0.0, min(1.0, b / 255.0))
    wwf = max(0.0, min(1.0, ww / 255.0))
    cwf = max(0.0, min(1.0, cw / 255.0))

    # Additive optical brightness (RGB + dedicated WW/CW diodes combine on RGBCCT)
    bri = min(1.0, max(rf, gf, bf) + wwf + cwf)
    if bri <= 1e-6:
        return (0.3127, 0.3290, 0.0)

    # sRGB D65 -> CIE 1931 XYZ
    X = rf * 0.4124564 + gf * 0.3575761 + bf * 0.1804375
    Y = rf * 0.2126729 + gf * 0.7151522 + bf * 0.0721750
    Z = rf * 0.0193339 + gf * 0.1191920 + bf * 0.9503041

    # Dedicated Warm White (~2700K) and Cool White (~6500K) CIE XYZ (unit luminance Y=1)
    X += wwf * 1.1196 + cwf * 0.9505
    Y += wwf * 1.0000 + cwf * 1.0000
    Z += wwf * 0.3164 + cwf * 1.0891

    total = X + Y + Z
    if total <= 1e-6:
        return (0.3127, 0.3290, 0.0)
    x = max(0.0, min(1.0, X / total))
    y = max(0.0, min(1.0, Y / total))
    return (x, y, bri)


def build_huestream_v2_xy_raw_packet(
    area_id: str,
    channels_xyb: List[Tuple[int, float, float, float]],
    seq: int = 0,
) -> bytes:
    """Pack a Hue Entertainment API v2 frame directly from float (ch_id, x, y, bri)."""
    area_bytes = area_id.encode("ascii")
    if len(area_bytes) != 36:
        raise ValueError(f"Hue entertainment area_id must be 36 ASCII chars, got {len(area_bytes)}")

    # 16-byte header: "HueStream"(9) + ver 2.0(2) + seq(1) + reserved(2) + xy_bri_mode 0x01(1) + reserved(1)
    header = struct.pack(
        "!9sBBBBBBB",
        HUESTREAM_MAGIC,
        2,
        0,
        seq & 0xFF,
        0,
        0,
        1,  # Color space 0x01 = CIE xy + Brightness
        0,
    )
    parts = [header, area_bytes]
    pack_ch = struct.Struct("!BHHH").pack
    for ch_id, x, y, bri in channels_xyb[:20]:
        parts.append(
            pack_ch(
                ch_id & 0xFF,
                int(round(max(0.0, min(1.0, x)) * 65535.0)),
                int(round(max(0.0, min(1.0, y)) * 65535.0)),
                int(round(max(0.0, min(1.0, bri)) * 65535.0)),
            )
        )
    return b"".join(parts)


def build_huestream_v2_xy_packet(
    area_id: str,
    channels: List[Tuple[int, float, float, float, float, float]],
    seq: int = 0,
) -> bytes:
    """Pack a Hue Entertainment API v2 HueStream binary frame in CIE xy + Brightness mode (0x01)."""
    xyb = [(ch_id, *rgbcct_to_hue_xy_bri(r, g, b, ww, cw)) for ch_id, r, g, b, ww, cw in channels[:20]]
    return build_huestream_v2_xy_raw_packet(area_id, xyb, seq=seq)


def build_huestream_v2_packet(
    area_id: str,
    channels: List[Tuple[int, int, int, int]],
    seq: int = 0,
) -> bytes:
    """Pack a Hue Entertainment API v2 HueStream binary frame (RGB 16-bit mode).

    Args:
        area_id: 36-char ASCII entertainment_configuration UUID.
        channels: list of (channel_id, r_8bit, g_8bit, b_8bit).
        seq: 0..255 rolling sequence number.
    """
    area_bytes = area_id.encode("ascii")
    if len(area_bytes) != 36:
        raise ValueError(f"Hue entertainment area_id must be 36 ASCII chars, got {len(area_bytes)}")

    # 16-byte header: "HueStream"(9) + ver 2.0(2) + seq(1) + reserved(2) + rgb_mode 0x00(1) + reserved(1)
    header = struct.pack(
        "!9sBBBBBBB",
        HUESTREAM_MAGIC,
        2,
        0,
        seq & 0xFF,
        0,
        0,
        0,  # Color space 0x00 = RGB
        0,
    )
    parts = [header, area_bytes]
    pack_ch = struct.Struct("!BHHH").pack
    for ch_id, r, g, b in channels[:20]:
        # Scale 0..255 -> 0x0000..0xFFFF cleanly (v * 257)
        parts.append(pack_ch(ch_id & 0xFF, (r & 0xFF) * 257, (g & 0xFF) * 257, (b & 0xFF) * 257))
    return b"".join(parts)


class OpenSslDtlsClient:
    """Minimal native OpenSSL 3 DTLS 1.2 PSK client over a connected UDP socket."""

    _lib: Optional[ctypes.CDLL] = None
    _lib_loaded: bool = False

    @classmethod
    def _load_lib(cls) -> ctypes.CDLL:
        if cls._lib_loaded:
            if cls._lib is None:
                raise RuntimeError("OpenSSL libssl library not available on this host")
            return cls._lib

        cls._lib_loaded = True
        candidates = [
            ctypes.util.find_library("ssl"),
            "libssl.so.3",
            "libssl.so.1.1",
            "libssl.so",
            "libssl-3-x64.dll",
        ]
        lib = None
        for name in candidates:
            if not name:
                continue
            try:
                lib = ctypes.CDLL(name)
                break
            except OSError:
                continue

        if lib is None:
            raise RuntimeError("Could not load OpenSSL libssl for Hue DTLS")

        lib.DTLS_client_method.restype = ctypes.c_void_p
        lib.SSL_CTX_new.argtypes = [ctypes.c_void_p]
        lib.SSL_CTX_new.restype = ctypes.c_void_p
        lib.SSL_CTX_free.argtypes = [ctypes.c_void_p]
        lib.SSL_CTX_set_cipher_list.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
        lib.SSL_CTX_set_cipher_list.restype = ctypes.c_int
        lib.SSL_CTX_set_psk_client_callback.argtypes = [ctypes.c_void_p, PSK_CLIENT_CB]
        lib.SSL_new.argtypes = [ctypes.c_void_p]
        lib.SSL_new.restype = ctypes.c_void_p
        lib.SSL_free.argtypes = [ctypes.c_void_p]
        lib.BIO_new_dgram.argtypes = [ctypes.c_int, ctypes.c_int]
        lib.BIO_new_dgram.restype = ctypes.c_void_p
        lib.BIO_ctrl.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_long, ctypes.c_void_p]
        lib.BIO_ctrl.restype = ctypes.c_long
        lib.SSL_set_bio.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
        lib.SSL_connect.argtypes = [ctypes.c_void_p]
        lib.SSL_connect.restype = ctypes.c_int
        lib.SSL_write.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
        lib.SSL_write.restype = ctypes.c_int
        lib.SSL_get_error.argtypes = [ctypes.c_void_p, ctypes.c_int]
        lib.SSL_get_error.restype = ctypes.c_int
        lib.SSL_shutdown.argtypes = [ctypes.c_void_p]
        lib.SSL_shutdown.restype = ctypes.c_int

        cls._lib = lib
        return lib

    def __init__(self, host: str, port: int, psk_identity: str, psk_hex: str) -> None:
        self.host = host
        self.port = port
        self.psk_identity = psk_identity.encode("ascii")
        self.psk_bytes = bytes.fromhex(psk_hex.strip())
        self._sock: Optional[socket.socket] = None
        self._ctx: Optional[int] = None
        self._ssl: Optional[int] = None
        self._cb_ref: Any = None  # Keep ctypes callback alive while SSL_CTX exists

    @staticmethod
    def _set_kernel_timeouts(sock: socket.socket, timeout: float) -> None:
        """Set OS-level SO_RCVTIMEO / SO_SNDTIMEO while keeping the socket blocking.

        Python's sock.settimeout() puts the underlying fd into O_NONBLOCK, which causes
        OpenSSL's C BIO_new_dgram SSL_connect() to fail immediately with SSL_ERROR_WANT_READ.
        """
        sock.setblocking(True)
        if sys.platform == "win32":
            tv = struct.pack("I", max(1, int(timeout * 1000)))
        else:
            sec = int(timeout)
            usec = int((timeout - sec) * 1_000_000)
            tv = struct.pack("ll", sec, usec)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVTIMEO, tv)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDTIMEO, tv)

    def connect(self, timeout: float = 3.0) -> None:
        self.close()
        lib = self._load_lib()

        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._set_kernel_timeouts(sock, timeout)
        sock.connect((self.host, self.port))
        self._sock = sock

        method = lib.DTLS_client_method()
        ctx = lib.SSL_CTX_new(method)
        if not ctx:
            self.close()
            raise RuntimeError("SSL_CTX_new failed")
        self._ctx = ctx

        # Hue Bridge requires TLS_PSK_WITH_AES_128_GCM_SHA256 (OpenSSL name: PSK-AES128-GCM-SHA256)
        if lib.SSL_CTX_set_cipher_list(ctx, b"PSK-AES128-GCM-SHA256") != 1:
            self.close()
            raise RuntimeError("SSL_CTX_set_cipher_list(PSK-AES128-GCM-SHA256) failed")

        identity_bytes = self.psk_identity
        psk_bytes = self.psk_bytes

        def _psk_cb(_ssl, _hint, id_buf, max_id_len, psk_buf, max_psk_len):
            if len(identity_bytes) + 1 > max_id_len or len(psk_bytes) > max_psk_len:
                return 0
            ctypes.memmove(id_buf, identity_bytes + b"\x00", len(identity_bytes) + 1)
            ctypes.memmove(psk_buf, psk_bytes, len(psk_bytes))
            return len(psk_bytes)

        self._cb_ref = PSK_CLIENT_CB(_psk_cb)
        lib.SSL_CTX_set_psk_client_callback(ctx, self._cb_ref)

        ssl_obj = lib.SSL_new(ctx)
        if not ssl_obj:
            self.close()
            raise RuntimeError("SSL_new failed")
        self._ssl = ssl_obj

        bio = lib.BIO_new_dgram(sock.fileno(), BIO_NOCLOSE)
        if not bio:
            self.close()
            raise RuntimeError("BIO_new_dgram failed")

        # Tell OpenSSL's dgram BIO the connected IPv4 peer sockaddr_in
        peer_addr = ctypes.create_string_buffer(
            struct.pack(
                "=HH4s8s",
                socket.AF_INET,
                socket.htons(self.port),
                socket.inet_aton(self.host),
                b"\x00" * 8,
            ),
            16,
        )
        lib.BIO_ctrl(bio, BIO_CTRL_DGRAM_SET_CONNECTED, 0, peer_addr)
        lib.SSL_set_bio(ssl_obj, bio, bio)

        deadline = time.monotonic() + timeout
        while True:
            ret = lib.SSL_connect(ssl_obj)
            if ret == 1:
                break
            err = lib.SSL_get_error(ssl_obj, ret)
            remaining = deadline - time.monotonic()
            if err in (SSL_ERROR_WANT_READ, SSL_ERROR_WANT_WRITE) and remaining > 0.05:
                rlist = [sock] if err == SSL_ERROR_WANT_READ else []
                wlist = [sock] if err == SSL_ERROR_WANT_WRITE else []
                select.select(rlist, wlist, [], min(remaining, 0.5))
                continue
            self.close()
            raise RuntimeError(f"DTLS handshake failed (ret={ret}, ssl_err={err})")

        # Short kernel write/read timeout during streaming (still blocking mode)
        self._set_kernel_timeouts(sock, 0.5)

    def send(self, payload: bytes) -> None:
        if not self._ssl:
            raise RuntimeError("DTLS session is not connected")
        lib = self._load_lib()
        n = lib.SSL_write(self._ssl, payload, len(payload))
        if n <= 0:
            err = lib.SSL_get_error(self._ssl, n)
            raise RuntimeError(f"DTLS write failed (ret={n}, ssl_err={err})")

    def close(self) -> None:
        if self._ssl and self._lib:
            try:
                self._lib.SSL_shutdown(self._ssl)
            except Exception:
                pass
            try:
                self._lib.SSL_free(self._ssl)
            except Exception:
                pass
            self._ssl = None
        if self._ctx and self._lib:
            try:
                self._lib.SSL_CTX_free(self._ctx)
            except Exception:
                pass
            self._ctx = None
        self._cb_ref = None
        if self._sock:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None


# ------------------------------------------------------------------
# Hue Bridge CLIP v2 REST Helpers (Discovery, Pairing, Areas)
# ------------------------------------------------------------------
async def discover_hue_bridges() -> List[Dict[str, str]]:
    """Discover local Philips Hue Bridges via Philips cloud discovery."""
    bridges: List[Dict[str, str]] = []
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get("https://discovery.meethue.com/")
            if resp.status_code == 200:
                for item in resp.json():
                    ip = item.get("internalipaddress")
                    bid = item.get("id", "")
                    if ip:
                        bridges.append({"id": bid, "ip": ip})
    except Exception as exc:
        logger.warning("Hue cloud discovery failed: %s", exc)
    return bridges


async def pair_hue_bridge(bridge_ip: str) -> Dict[str, str]:
    """Pair with a Hue Bridge (link button must have been pressed within 30 seconds)."""
    base = f"https://{bridge_ip}"
    async with httpx.AsyncClient(verify=False, timeout=6.0) as client:
        resp = await client.post(
            f"{base}/api",
            json={"devicetype": "tetramanager#pi", "generateclientkey": True},
        )
        resp.raise_for_status()
        data = resp.json()
        if not isinstance(data, list) or not data:
            raise RuntimeError("Unexpected response from Hue Bridge")
        first = data[0]
        if "error" in first:
            desc = first["error"].get("description", "Pairing failed")
            raise RuntimeError(desc)
        succ = first.get("success") or {}
        username = succ.get("username", "")
        client_key = succ.get("clientkey", "")
        if not username or not client_key:
            raise RuntimeError("Bridge did not return username and clientkey")

        # Fetch hue-application-id UUID required by Entertainment API v2 DTLS PSK
        app_id = ""
        try:
            auth_resp = await client.get(
                f"{base}/auth/v1", headers={"hue-application-key": username}
            )
            app_id = auth_resp.headers.get("hue-application-id", "")
        except Exception as exc:
            logger.warning("Could not fetch hue-application-id: %s", exc)

        return {
            "bridge_ip": bridge_ip,
            "username": username,
            "client_key": client_key,
            "application_id": app_id or username,
        }


async def sync_hue_bridge_zones(
    bridge_ip: str,
    username: str,
    groups: List[Tuple[str, List[str]]],
) -> Dict[str, Any]:
    """Create or update `TetraLED: <Group>` Hue Zones so multi-bulb groups use 1 Zigbee multicast.

    Reuses existing Rooms, Zones, or the full-home set when their light IDs already match,
    and never deletes user-created Hue Rooms or Zones.
    """
    if not bridge_ip or not username:
        raise ValueError("Hue Bridge is not paired")
    base = f"https://{bridge_ip}"
    headers = {"hue-application-key": username}
    created: List[str] = []
    updated: List[str] = []
    reused: List[str] = []
    unchanged: List[str] = []
    errors: List[str] = []

    async with httpx.AsyncClient(verify=False, timeout=6.0) as client:
        lr = await client.get(f"{base}/clip/v2/resource/light", headers=headers)
        lr.raise_for_status()
        lights_data = lr.json().get("data") or []
        all_light_ids: set[str] = set()
        owner_to_lights: Dict[str, List[str]] = {}
        for item in lights_data:
            lid = item.get("id")
            if not lid:
                continue
            all_light_ids.add(lid)
            owner = (item.get("owner") or {}).get("rid")
            if owner:
                owner_to_lights.setdefault(owner, []).append(lid)

        existing_sets: Dict[frozenset[str], str] = {}
        if len(all_light_ids) >= 2:
            existing_sets[frozenset(all_light_ids)] = "Home"

        rr = await client.get(f"{base}/clip/v2/resource/room", headers=headers)
        rr.raise_for_status()
        for room in rr.json().get("data") or []:
            rname = str((room.get("metadata") or {}).get("name") or "Room")
            r_lids: set[str] = set()
            for ch in room.get("children") or []:
                rid = ch.get("rid")
                rtype = ch.get("rtype")
                if rtype == "light" and rid in all_light_ids:
                    r_lids.add(rid)
                elif rtype == "device" and rid in owner_to_lights:
                    r_lids.update(owner_to_lights[rid])
            if len(r_lids) >= 2:
                existing_sets.setdefault(frozenset(r_lids), f"Room:{rname}")

        zr = await client.get(f"{base}/clip/v2/resource/zone", headers=headers)
        zr.raise_for_status()
        managed_zones: Dict[str, Tuple[str, frozenset[str]]] = {}  # lower_name -> (zone_id, lids)
        for zone in zr.json().get("data") or []:
            zid = zone.get("id")
            zname = str((zone.get("metadata") or {}).get("name") or "Zone")
            z_lids = frozenset(
                ch.get("rid")
                for ch in (zone.get("children") or [])
                if ch.get("rtype") == "light" and ch.get("rid") in all_light_ids
            )
            if len(z_lids) >= 2:
                existing_sets.setdefault(z_lids, f"Zone:{zname}")
            if zid and zname.startswith("TetraLED:"):
                managed_zones[zname.lower()] = (zid, z_lids)

        for gname, raw_lids in groups:
            lids = frozenset(lid for lid in raw_lids if lid in all_light_ids)
            if len(lids) < 2:
                continue
            zone_name = f"TetraLED: {gname.strip()}"[:32].strip()
            existing_label = existing_sets.get(lids)
            if existing_label is not None:
                if existing_label.lower() == f"zone:{zone_name.lower()}":
                    unchanged.append(zone_name)
                else:
                    reused.append(f"{gname} -> {existing_label}")
                continue
            children_payload = [{"rid": lid, "rtype": "light"} for lid in sorted(lids)]
            prev_managed = managed_zones.get(zone_name.lower())
            try:
                if prev_managed is not None:
                    zid, old_lids = prev_managed
                    resp = await client.put(
                        f"{base}/clip/v2/resource/zone/{zid}",
                        headers=headers,
                        json={"metadata": {"name": zone_name, "archetype": "other"}, "children": children_payload},
                    )
                    resp.raise_for_status()
                    existing_sets.pop(old_lids, None)
                    existing_sets[lids] = f"Zone:{zone_name}"
                    managed_zones[zone_name.lower()] = (zid, lids)
                    updated.append(zone_name)
                else:
                    resp = await client.post(
                        f"{base}/clip/v2/resource/zone",
                        headers=headers,
                        json={"metadata": {"name": zone_name, "archetype": "other"}, "children": children_payload},
                    )
                    resp.raise_for_status()
                    data = resp.json().get("data") or []
                    new_zid = data[0].get("id", "") if data else ""
                    existing_sets[lids] = f"Zone:{zone_name}"
                    if new_zid:
                        managed_zones[zone_name.lower()] = (new_zid, lids)
                    created.append(zone_name)
            except Exception as exc:
                errors.append(f"{gname}: {exc}")

    return {
        "created": created,
        "updated": updated,
        "reused": reused,
        "unchanged": unchanged,
        "errors": errors,
    }


async def list_hue_areas_and_lights(
    bridge_ip: str, username: str
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Fetch all Entertainment Areas AND every CLIP v2 light on the Hue Bridge."""
    base = f"https://{bridge_ip}"
    headers = {"hue-application-key": username}
    async with httpx.AsyncClient(verify=False, timeout=6.0) as client:
        cfg_resp = await client.get(f"{base}/clip/v2/resource/entertainment_configuration", headers=headers)
        cfg_resp.raise_for_status()
        configs = cfg_resp.json().get("data") or []

        # Resolve entertainment service rid -> owner device rid
        ent_to_owner: Dict[str, str] = {}
        try:
            ent_resp = await client.get(f"{base}/clip/v2/resource/entertainment", headers=headers)
            if ent_resp.status_code == 200:
                for ent in ent_resp.json().get("data") or []:
                    owner = (ent.get("owner") or {}).get("rid")
                    if ent.get("id") and owner:
                        ent_to_owner[ent["id"]] = owner
        except Exception:
            pass

        dev_names: Dict[str, str] = {}
        try:
            dev_resp = await client.get(f"{base}/clip/v2/resource/device", headers=headers)
            if dev_resp.status_code == 200:
                for dev in dev_resp.json().get("data") or []:
                    name = (dev.get("metadata") or {}).get("name")
                    if dev.get("id") and name:
                        dev_names[dev["id"]] = name
        except Exception:
            pass

        dev_rooms: Dict[str, str] = {}
        try:
            room_resp = await client.get(f"{base}/clip/v2/resource/room", headers=headers)
            if room_resp.status_code == 200:
                for room in room_resp.json().get("data") or []:
                    rname = (room.get("metadata") or {}).get("name") or ""
                    for child in room.get("children") or []:
                        if child.get("rtype") == "device" and child.get("rid"):
                            dev_rooms[child["rid"]] = rname
        except Exception:
            pass

        all_lights: List[Dict[str, Any]] = []
        owner_to_lights: Dict[str, List[Dict[str, Any]]] = {}
        try:
            light_resp = await client.get(f"{base}/clip/v2/resource/light", headers=headers)
            if light_resp.status_code == 200:
                for light in light_resp.json().get("data") or []:
                    lid = light.get("id")
                    if not lid:
                        continue
                    owner = (light.get("owner") or {}).get("rid") or ""
                    lname = (light.get("metadata") or {}).get("name") or dev_names.get(owner) or "Hue Light"
                    rname = dev_rooms.get(owner, "")
                    ct_obj = light.get("color_temperature")
                    schema = (ct_obj or {}).get("mirek_schema") or {}
                    dim_obj = light.get("dimming")
                    on_obj = light.get("on") or {}
                    cur_bri = float((dim_obj or {}).get("brightness", 100.0))
                    info = {
                        "light_id": lid,
                        "owner_id": owner,
                        "name": lname,
                        "room_name": rname,
                        "supports_color": "color" in light,
                        "supports_ct": ct_obj is not None,
                        "supports_dimming": dim_obj is not None,
                        "min_mirek": int(schema.get("mirek_minimum", 153)),
                        "max_mirek": int(schema.get("mirek_maximum", 500)),
                        "on": bool(on_obj.get("on", False)),
                        "brightness": max(1, min(255, int(round(cur_bri * 2.55)))),
                    }
                    all_lights.append(info)
                    if owner:
                        owner_to_lights.setdefault(owner, []).append(info)
        except Exception as exc:
            logger.warning("Could not fetch Hue CLIP v2 lights list: %s", exc)

        all_lights.sort(key=lambda x: ((x.get("room_name") or "").lower(), (x.get("name") or "").lower()))

        areas: List[Dict[str, Any]] = []
        for area in configs:
            area_id = area.get("id", "")
            area_name = (area.get("metadata") or {}).get("name") or area.get("name") or "Entertainment Area"
            if area_name.strip().lower() == MANAGED_ACTIVE_AREA_NAME.lower():
                continue
            channels_out = []
            for ch in area.get("channels") or []:
                ch_id = int(ch.get("channel_id", 0))
                ch_name = f"Hue Bulb {ch_id + 1}"
                ch_room = ""
                member_lids: List[str] = []
                member_lights: List[Dict[str, Any]] = []
                for member in ch.get("members") or []:
                    svc_rid = (member.get("service") or {}).get("rid")
                    owner_rid = ent_to_owner.get(svc_rid or "", "")
                    if owner_rid in dev_names and ch_name.startswith("Hue Bulb "):
                        ch_name = dev_names[owner_rid]
                    if owner_rid in dev_rooms and not ch_room:
                        ch_room = dev_rooms[owner_rid]
                    for li in owner_to_lights.get(owner_rid, []):
                        if li["light_id"] not in member_lids:
                            member_lids.append(li["light_id"])
                            member_lights.append(li)
                primary = member_lights[0] if member_lights else {}
                channels_out.append(
                    {
                        "channel_id": ch_id,
                        "name": ch_name,
                        "light_id": primary.get("light_id", ""),
                        "light_ids": member_lids,
                        "room_name": ch_room or primary.get("room_name", ""),
                        "supports_color": bool(primary.get("supports_color", True)),
                        "supports_ct": bool(primary.get("supports_ct", True)),
                        "supports_dimming": bool(primary.get("supports_dimming", True)),
                    }
                )
            channels_out.sort(key=lambda x: x["channel_id"])
            areas.append(
                {
                    "id": area_id,
                    "name": area_name,
                    "status": area.get("status", "inactive"),
                    "channels": channels_out,
                }
            )
        return areas, all_lights


def merge_hue_channels_with_bridge(
    existing_channels: List[HueChannelConfig],
    area_obj: Optional[Dict[str, Any]],
    all_lights: List[Dict[str, Any]],
    include_extra_lights: bool = True,
) -> List[HueChannelConfig]:
    """Merge selected Entertainment Area channels + optional extra Bridge lights.

    - Entertainment Area channels (`in_entertainment=True`) keep Bridge IDs `0..19`.
    - Extra Bridge lights outside the Entertainment Area (`in_entertainment=False`) are
      assigned stable channel IDs `>= 100` (matched by `light_id`), preserving existing
      power/brightness/effect/privacy state; brand-new extra lights initialize their
      power/brightness from the live Hue Bridge state so off rooms are never unexpectedly
      turned on during discovery.
    """
    existing_by_lid: Dict[str, HueChannelConfig] = {
        c.light_id: c for c in existing_channels if c.light_id
    }
    existing_ent_by_ch: Dict[int, HueChannelConfig] = {
        c.channel_id: c for c in existing_channels if c.in_entertainment
    }
    existing_extra_by_name: Dict[str, HueChannelConfig] = {
        c.name.strip().lower(): c for c in existing_channels if not c.in_entertainment
    }

    ent_out: List[HueChannelConfig] = []
    used_lids: set[str] = set()
    used_ch_ids: set[int] = set()

    if area_obj is not None:
        for ch in area_obj.get("channels") or []:
            ch_id = int(ch.get("channel_id", 0))
            lid = str(ch.get("light_id") or "")
            for mlid in ch.get("light_ids") or ([lid] if lid else []):
                if mlid:
                    used_lids.add(str(mlid))
            prev = existing_by_lid.get(lid) if lid else None
            if prev is None:
                prev = existing_ent_by_ch.get(ch_id)
            used_ch_ids.add(ch_id)
            ent_out.append(
                HueChannelConfig(
                    channel_id=ch_id,
                    name=str(ch.get("name") or f"Hue Bulb {ch_id + 1}"),
                    power=prev.power if prev is not None else True,
                    brightness=prev.brightness if prev is not None else 255,
                    fseq_start_channel=prev.fseq_start_channel if (prev is not None and prev.in_entertainment) else 0,
                    effect=prev.effect.model_copy(deep=True) if (prev is not None and prev.effect is not None) else None,
                    transition=prev.transition.model_copy(deep=True) if (prev is not None and prev.transition is not None) else None,
                    private=bool(prev.private) if prev is not None else False,
                    show_behavior=prev.show_behavior if prev is not None else "global",
                    in_entertainment=True,
                    light_id=lid,
                    room_name=str(ch.get("room_name") or (prev.room_name if prev is not None else "")),
                    supports_color=bool(ch.get("supports_color", True)),
                    supports_ct=bool(ch.get("supports_ct", True)),
                    supports_dimming=bool(ch.get("supports_dimming", True)),
                )
            )
        ent_out.sort(key=lambda c: c.channel_id)

    extra_out: List[HueChannelConfig] = []
    if include_extra_lights:
        extra_candidates = [
            li for li in all_lights
            if li.get("light_id") and str(li["light_id"]) not in used_lids
        ]
        # Reserve existing stable >= 100 channel IDs first so IDs never shift when lights are added/removed
        matched_pairs: List[Tuple[Dict[str, Any], Optional[HueChannelConfig], Optional[int]]] = []
        for li in extra_candidates:
            lid = str(li["light_id"])
            prev = existing_by_lid.get(lid)
            if prev is None:
                prev = existing_extra_by_name.get(str(li.get("name") or "").strip().lower())
            assigned_id: Optional[int] = None
            if prev is not None and (not prev.in_entertainment) and 100 <= prev.channel_id <= 255 and prev.channel_id not in used_ch_ids:
                assigned_id = prev.channel_id
                used_ch_ids.add(assigned_id)
            matched_pairs.append((li, prev, assigned_id))

        next_id = 100
        for li, prev, assigned_id in matched_pairs:
            if assigned_id is None:
                while next_id in used_ch_ids and next_id <= 255:
                    next_id += 1
                if next_id > 255:
                    logger.warning("Reached max 255 Hue channels; skipping extra light '%s'", li.get("name"))
                    continue
                assigned_id = next_id
                used_ch_ids.add(assigned_id)
                next_id += 1

            extra_out.append(
                HueChannelConfig(
                    channel_id=assigned_id,
                    name=str(li.get("name") or f"Hue Light {assigned_id}"),
                    power=prev.power if prev is not None else bool(li.get("on", False)),
                    brightness=prev.brightness if prev is not None else max(1, min(255, int(li.get("brightness", 255)))),
                    fseq_start_channel=0,
                    effect=prev.effect.model_copy(deep=True) if (prev is not None and prev.effect is not None) else None,
                    transition=prev.transition.model_copy(deep=True) if (prev is not None and prev.transition is not None) else None,
                    private=bool(prev.private) if prev is not None else False,
                    show_behavior=prev.show_behavior if prev is not None else "global",
                    in_entertainment=False,
                    light_id=str(li["light_id"]),
                    room_name=str(li.get("room_name") or ""),
                    supports_color=bool(li.get("supports_color", True)),
                    supports_ct=bool(li.get("supports_ct", True)),
                    supports_dimming=bool(li.get("supports_dimming", True)),
                )
            )
        extra_out.sort(key=lambda c: ((c.room_name or "").lower(), c.name.lower(), c.channel_id))

    return ent_out + extra_out


def _xyb_changed(
    a: List[Tuple[int, float, float, float]],
    b: List[Tuple[int, float, float, float]],
) -> bool:
    """Return True if any channel's CIE xy or brightness changed by >=1 Hue 16-bit step."""
    if len(a) != len(b):
        return True
    for (id1, x1, y1, b1), (id2, x2, y2, b2) in zip(a, b):
        if (
            id1 != id2
            or abs(x1 - x2) > 0.00003
            or abs(y1 - y2) > 0.00003
            or abs(b1 - b2) > 0.000015
        ):
            return True
    return False


def _quantize_native_target(target: Dict[str, Any]) -> Dict[str, Any]:
    """Quantize a native CLIP v2 light target to eliminate spurious bridge PUTs."""
    if not target.get("on", False):
        return {"on": False}
    bri = round(max(1.0, min(100.0, float(target.get("brightness", 100.0)))) * 2.0) / 2.0
    if "mirek" in target and target["mirek"] is not None:
        return {"on": True, "brightness": bri, "mirek": int(round(float(target["mirek"])))}
    xy = target.get("xy") or (0.3127, 0.3290)
    return {
        "on": True,
        "brightness": bri,
        "xy": (round(max(0.0, min(1.0, float(xy[0]))), 3), round(max(0.0, min(1.0, float(xy[1]))), 3)),
    }


def warmth_to_mirek(warmth: float) -> int:
    """Convert TetraManager WarmWhiteConfig warmth (0..1) to Hue CLIP v2 mirek (153..500).

    Tracks the same color temperature curve as FW1906 RGBCCT strips:
    0.0 -> ~4000K (251 mirek), 0.55 -> ~2940K (340), 0.733 -> 2700K (370), 1.0 -> 2200K (454).
    """
    w = max(0.0, min(1.0, float(warmth)))
    if w <= 0.733:
        ww = min(1.0, 0.45 + 0.75 * w)
        cw = max(0.0, 0.55 - 0.75 * w)
        tot = max(1e-6, ww + cw)
        return int(round((ww * 370.0 + cw * 153.0) / tot))
    extra = (w - 0.733) / 0.267
    return int(round(370.0 + extra * 84.0))


def xy_to_mirek(x: float, y: float, min_m: int = 153, max_m: int = 500) -> int:
    """Approximate Hue mirek color temperature from CIE 1931 xy (McCamy's cubic formula).

    Used gracefully when sending a color target to a White Ambiance bulb (`supports_color=False`)
    so it shifts warm/cool instead of returning HTTP 400 from the Hue Bridge.
    """
    denom = 0.1858 - float(y)
    if abs(denom) < 1e-4:
        return max(min_m, min(max_m, 340))
    n = (float(x) - 0.3320) / denom
    cct = 449.0 * (n ** 3) + 3525.0 * (n ** 2) + 6823.3 * n + 5520.33
    cct = max(2000.0, min(6535.0, cct))
    mirek = int(round(1_000_000.0 / cct))
    return max(min_m, min(max_m, mirek))


def build_clip_v2_light_payload(
    target: Dict[str, Any],
    duration_ms: int,
    min_m: int = 153,
    max_m: int = 500,
    supports_color: bool = True,
    supports_ct: bool = True,
    supports_dimming: bool = True,
    send_off_dynamics: bool = False,
    prev_target: Optional[Dict[str, Any]] = None,
    omit_on: bool = False,
    include_dimming: Optional[bool] = None,
    include_color: Optional[bool] = None,
) -> Dict[str, Any]:
    """Build a capability-safe Hue CLIP v2 PUT /resource/light/{id} JSON payload.

    When `prev_target` is provided and already ON (or `omit_on=True`), emits a delta-only
    payload omitting `"on"` and unchanged Zigbee clusters (e.g. `dimming` only during
    brightness drags, or `color`/`ct` only during color drags) — cutting Hue Bridge Zigbee
    air traffic up to 3x and allowing safe `grouped_light` multicasts over mixed ON/OFF rooms!
    """
    if not target.get("on", False):
        # Plain `on: false` uses Hue's native smooth ~400 ms fade-out while 100% preserving
        # hardware brightness. Only include `dynamics` when the user explicitly customized a
        # non-native turn-off duration (caller clears `_last_lit_by_lid` so next ON sends full dimming).
        if send_off_dynamics:
            return {"on": {"on": False}, "dynamics": {"duration": max(0, int(duration_ms))}}
        return {"on": {"on": False}}

    has_prev_on = bool(prev_target is not None and prev_target.get("on", False))
    is_delta = bool(omit_on or has_prev_on)
    if include_dimming is None and include_color is None:
        bri_changed = (not has_prev_on) or (target.get("brightness") != prev_target.get("brightness"))  # type: ignore[union-attr]
        col_changed = (not has_prev_on) or (not _same_chromaticity(target, prev_target))  # type: ignore[arg-type]
        want_bri = bri_changed or (not col_changed)
        want_col = col_changed
    else:
        want_bri = (
            bool(include_dimming)
            if include_dimming is not None
            else ((not has_prev_on) or (target.get("brightness") != prev_target.get("brightness")))  # type: ignore[union-attr]
        )
        want_col = (
            bool(include_color)
            if include_color is not None
            else ((not has_prev_on) or (not _same_chromaticity(target, prev_target)))  # type: ignore[arg-type]
        )
        if not want_bri and not want_col:
            want_bri = supports_dimming
            want_col = not want_bri

    payload: Dict[str, Any] = {} if is_delta else {"on": {"on": True}}
    if supports_dimming and want_bri:
        payload["dimming"] = {"brightness": max(1.0, min(100.0, float(target.get("brightness", 100.0))))}

    if want_col:
        if "mirek" in target and target["mirek"] is not None:
            if supports_ct:
                m = max(min_m, min(max_m, int(target["mirek"])))
                payload["color_temperature"] = {"mirek": m}
        elif "xy" in target and target["xy"] is not None:
            x, y = target["xy"]
            if supports_color:
                payload["color"] = {"xy": {"x": float(x), "y": float(y)}}
            elif supports_ct:
                payload["color_temperature"] = {
                    "mirek": xy_to_mirek(float(x), float(y), min_m=min_m, max_m=max_m)
                }

    if ("dimming" in payload) or ("color_temperature" in payload) or ("color" in payload):
        payload["dynamics"] = {"duration": max(0, int(duration_ms))}
    elif not payload:
        if omit_on and supports_dimming:
            # Never emit `on: true` when `omit_on=True` (would wake OFF bulbs in mixed groups!)
            payload["dimming"] = {"brightness": max(1.0, min(100.0, float(target.get("brightness", 100.0))))}
            payload["dynamics"] = {"duration": max(0, int(duration_ms))}
        elif not omit_on:
            payload["on"] = {"on": True}
    return payload


def _lit_appearance(target: Dict[str, Any]) -> Dict[str, Any]:
    """Return the brightness + color/temperature portion of a quantized native target."""
    return {k: v for k, v in target.items() if k != "on"}


def _same_chromaticity(a: Dict[str, Any], b: Dict[str, Any]) -> bool:
    """Return True when two lit quantized targets share the exact same color/mirek mode & value."""
    if ("mirek" in a) != ("mirek" in b):
        return False
    if "mirek" in a:
        return a["mirek"] == b["mirek"]
    return a.get("xy") == b.get("xy")


def build_clip_v2_grouped_light_payload(
    target: Optional[Dict[str, Any]],
    duration_ms: int,
    supports_color: bool = True,
    supports_ct: bool = True,
    supports_dimming: bool = True,
    power_only_on: bool = False,
    send_on_dynamics: bool = False,
    send_off_dynamics: bool = False,
    prev_target: Optional[Dict[str, Any]] = None,
    omit_on: bool = False,
    include_dimming: Optional[bool] = None,
    include_color: Optional[bool] = None,
) -> Dict[str, Any]:
    """Build a Hue CLIP v2 PUT /resource/grouped_light/{id} multicast JSON payload."""
    if power_only_on:
        if send_on_dynamics:
            return {"on": {"on": True}, "dynamics": {"duration": max(0, int(duration_ms))}}
        # Omit `dynamics` when not overridden so Hue uses its native smooth fade-in
        # directly to each bulb's preserved Zigbee hardware brightness & color.
        return {"on": {"on": True}}
    assert target is not None
    return build_clip_v2_light_payload(
        target,
        duration_ms=duration_ms,
        supports_color=supports_color,
        supports_ct=supports_ct,
        supports_dimming=supports_dimming,
        send_off_dynamics=send_off_dynamics,
        prev_target=prev_target,
        omit_on=omit_on,
        include_dimming=include_dimming,
        include_color=include_color,
    )


def plan_hue_grouped_sync(
    all_targets: Dict[str, Dict[str, Any]],
    changed_lids: set[str],
    durations_by_lid: Dict[str, int],
    bridge_groups: List[Tuple[str, frozenset[str], str]],
    last_lit_by_lid: Optional[Dict[str, Dict[str, Any]]] = None,
    unreachable_lids: Optional[frozenset[str]] = None,
    off_dynamics_lids: Optional[set[str]] = None,
    prev_targets_by_lid: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Tuple[
    List[Tuple[str, frozenset[str], Optional[Dict[str, Any]], int, bool, str]],
    List[str],
]:
    """Plan synchronized Hue CLIP v2 updates using disjoint largest-first Bridge multicasts.

    Selects strictly non-overlapping Hue `grouped_light` resources (`bridge_home` -> `room` ->
    `zone`) so bulbs turn on/off/change in ONE single Zigbee groupcast frame instead of
    overlapping group collisions or sequential unicast "popcorn" delays.

    Safety & synchronization invariants:
    - Never fires a `grouped_light` unless EVERY light belonging to that Bridge group is
      present in `all_targets` (never touches unmanaged/unknown Hue bulbs).
    - Never emits overlapping `grouped_light` ops on the same bulb (avoids Hue Bridge's
      1 Hz `grouped_light` Zigbee rate limit and colliding groupcasts).
    - Never merges bulbs with incompatible custom fade durations (>120 ms apart) or mixed
      native-vs-custom OFF dynamics into one groupcast, preserving per-group/light ramps.
    - Largest-first unified selection checks each group in order:
      1A) Exact full-target match (all members identical, e.g. all OFF or all ON same bri+color).
      1D) Delta-only ON-subset multicast across mixed ON/OFF groups when `prev_targets_by_lid`
          confirms ZERO power transitions in the group (all connected ON bulbs already ON, all
          OFF bulbs staying OFF): omits `"on"` so OFF bulbs remain strictly OFF while all ON
          bulbs track brightness/CT/color drags in ONE single Zigbee multicast!
      1B) Preserved-appearance power-ON (all members ON and matching `last_lit_by_lid` -> ONE
          `{"on": {"on": true}}` multicast across the whole home/room, checked BEFORE chopping
          into smaller sub-groups!).
      1B-CT) Color/CT-only delta multicast when all members are already ON with unchanged
          brightnesses -> omits `"on"` and `"dimming"` so differing per-bulb brightnesses are
          100% preserved with zero flash!
      1C) Same-color majority-target ON (cold/post-DTLS/brightness-edit fallback when 100% of
          group members are ON, >=60% share one modal target, and only <=4 connected outliers
          differ slightly in brightness with the same chromaticity -> fires ONE simultaneous
          multicast for the whole group, leaving only the minority outliers for individual trims).

    Returns:
        (group_ops, individual_lids) where each `group_op` is:
        `(grouped_light_id, covered_changed_lids, target_or_none, duration_ms, power_only_on, label)`.
    """
    remaining = {lid for lid in changed_lids if lid in all_targets}
    if len(remaining) < 2 or not bridge_groups:
        return ([], sorted(remaining))

    # Prefer the group covering the MOST changed lights; break ties by SMALLEST enclosing
    # group so dragging a Room (e.g. Living Room) stays sticky on that Room instead of
    # flipping to Home whenever it happens to cross another room's brightness/color.
    sorted_groups = sorted(
        bridge_groups,
        key=lambda item: (-len(item[1] & remaining), len(item[1])),
    )
    managed_keys = all_targets.keys()
    unreach = unreachable_lids or frozenset()
    off_dyn = off_dynamics_lids or set()
    touched_lids: set[str] = set()
    group_ops: List[Tuple[str, frozenset[str], Optional[Dict[str, Any]], int, bool, str]] = []

    def _durs_compatible(lids: frozenset[str], default_dur: int = 100) -> bool:
        # Ignore known-unreachable/unplugged bulbs so a stale deferred power-ON duration
        # (e.g. 500 ms) never vetoes a snappy 55 ms room/home multicast across connected bulbs!
        eval_lids = (lids - unreach) or lids
        durs = [durations_by_lid.get(m, default_dur) for m in eval_lids]
        if not durs:
            return True
        if (max(durs) - min(durs)) > 120:
            return False
        if off_dyn:
            dyn_flags = {m in off_dyn for m in eval_lids}
            if len(dyn_flags) > 1:
                return False
        return True

    def _group_dur(lids: frozenset[str], default_dur: int) -> int:
        eval_lids = (lids - unreach) or lids
        return max((durations_by_lid.get(m, default_dur) for m in eval_lids), default=default_dur)

    # Unified largest-first disjoint selection: exact -> delta ON-subset -> preserved-ON -> CT-only -> majority-ON
    for gid, members, label in sorted_groups:
        if len(members) < 2 or len(remaining) < 2:
            continue
        if members & touched_lids:
            continue
        hit = members & remaining
        if len(hit) < 2:
            continue
        if not members.issubset(managed_keys):
            continue

        # 1A. Exact full-target match across all members of this Bridge group
        it = iter(members)
        first_target = all_targets[next(it)]
        if all(all_targets[m] == first_target for m in it):
            if not _durs_compatible(frozenset(hit), 100):
                continue
            dur = _group_dur(frozenset(hit), 100)
            group_ops.append((gid, frozenset(hit), first_target, dur, False, label))
            remaining -= hit
            touched_lids |= members
            continue

        # 1D. Delta-only ON-subset multicast across mixed ON/OFF groups (e.g. Living Room with 9 ON
        # and 3 OFF, or Whole Home with Bedroom OFF). Hue CLIP v2 `grouped_light` PUTs without an
        # `"on"` key strictly update ONLY currently-ON bulbs without waking any OFF bulbs!
        on_members = frozenset(m for m in members if bool(all_targets[m].get("on", False)))
        off_members = members - on_members
        if off_members:
            if not prev_targets_by_lid or len(on_members) < 2:
                continue
            on_hit = on_members & remaining
            conn_on = on_members - unreach
            conn_off = off_members - unreach
            if (
                len(on_hit) < 2
                or len(conn_on & remaining) < 2
                or not conn_off.isdisjoint(changed_lids)
                or any(bool(prev_targets_by_lid.get(m, {}).get("on", False)) for m in conn_off)
                or not all(
                    m in prev_targets_by_lid and bool(prev_targets_by_lid[m].get("on", False))
                    for m in conn_on
                )
                or not _durs_compatible(frozenset(on_hit), 60)
            ):
                continue

            on_it = iter(on_members)
            first_on = all_targets[next(on_it)]
            # 1D-A: All ON members share the exact same target (e.g. Global/Room brightness or color drag)
            if all(all_targets[m] == first_on for m in on_it):
                dur = _group_dur(frozenset(on_hit), 60)
                group_ops.append((gid, frozenset(on_hit), first_on, dur, False, label))
                remaining -= on_hit
                touched_lids |= members
                continue

            # 1D-B: Color/CT-only drag across ON bulbs with differing per-bulb brightnesses
            if (
                all(
                    all_targets[m].get("brightness") == prev_targets_by_lid[m].get("brightness")
                    for m in conn_on
                )
                and all(_same_chromaticity(all_targets[m], first_on) for m in on_members)
                and any(not _same_chromaticity(all_targets[m], prev_targets_by_lid[m]) for m in conn_on)
            ):
                dur = _group_dur(frozenset(on_hit), 60)
                group_ops.append((gid, frozenset(on_hit), first_on, dur, False, label))
                remaining -= on_hit
                touched_lids |= members
                continue

            # 1D-C: Same-color majority ON-subset drag (e.g. 6 ON bulbs at 45% + 1 ON outlier at 60%)
            eval_on = conn_on if conn_on else on_members
            on_counts: Dict[Tuple[Any, ...], List[str]] = {}
            on_target_by_key: Dict[Tuple[Any, ...], Dict[str, Any]] = {}
            for m in eval_on:
                tm = all_targets[m]
                tkey = (tm.get("brightness"), tm.get("mirek"), tm.get("xy"))
                on_counts.setdefault(tkey, []).append(m)
                on_target_by_key[tkey] = tm
            best_on_key = max(
                on_counts.keys(),
                key=lambda k: (len(on_counts[k]), sum(1 for m in on_counts[k] if m in remaining)),
            )
            mode_conn_on = frozenset(on_counts[best_on_key])
            mode_on_target = on_target_by_key[best_on_key]
            mode_on_members = frozenset(
                m for m in on_members
                if (all_targets[m].get("brightness"), all_targets[m].get("mirek"), all_targets[m].get("xy"))
                == best_on_key
            )
            outliers_on = on_members - mode_on_members
            mode_on_hit = mode_on_members & remaining
            if (
                len(mode_conn_on) * 5 >= len(eval_on) * 3
                and len(mode_on_hit & conn_on) >= 2
                and outliers_on.issubset(remaining)
                and _durs_compatible(frozenset(mode_on_hit), 60)
            ):
                conn_outliers_on = outliers_on - unreach
                mode_on_bri = float(mode_on_target.get("brightness", 100.0))
                if len(conn_outliers_on) <= 4 and all(
                    _same_chromaticity(all_targets[m], mode_on_target)
                    and abs(float(all_targets[m].get("brightness", 100.0)) - mode_on_bri) <= 45.0
                    for m in conn_outliers_on
                ):
                    dur = _group_dur(frozenset(mode_on_hit), 60)
                    covered_set = frozenset(mode_on_hit | (outliers_on & unreach & remaining))
                    group_ops.append((gid, covered_set, mode_on_target, dur, False, label))
                    remaining -= covered_set
                    touched_lids |= members
                    continue
            continue

        # 1B. Preserved-appearance simultaneous power-ON (all connected members already hold their target in hardware;
        # ignore unreachable/unplugged bulbs so an offline desk lamp never breaks single-frame room/home multicast!)
        conn_members = members - unreach
        if last_lit_by_lid and conn_members and all(
            last_lit_by_lid.get(m) == _lit_appearance(all_targets[m])
            for m in conn_members
        ):
            if not _durs_compatible(frozenset(hit), 340):
                continue
            dur = _group_dur(frozenset(hit), 340)
            group_ops.append((gid, frozenset(hit), None, dur, True, label))
            remaining -= hit
            touched_lids |= members
            continue

        # 1B-CT. Color/CT-only delta multicast when all connected members are already ON with
        # unchanged brightnesses (preserves per-bulb brightness levels with zero flash!)
        if (
            prev_targets_by_lid
            and conn_members
            and all(
                m in prev_targets_by_lid
                and bool(prev_targets_by_lid[m].get("on", False))
                and all_targets[m].get("brightness") == prev_targets_by_lid[m].get("brightness")
                for m in conn_members
            )
            and all(_same_chromaticity(all_targets[m], first_target) for m in members)
            and any(not _same_chromaticity(all_targets[m], prev_targets_by_lid[m]) for m in conn_members)
            and _durs_compatible(frozenset(hit), 60)
        ):
            dur = _group_dur(frozenset(hit), 60)
            group_ops.append((gid, frozenset(hit), first_target, dur, False, label))
            remaining -= hit
            touched_lids |= members
            continue

        # 1C. Same-color majority-target simultaneous ON (cold boot / post-DTLS / post-Instant-OFF)
        # Compute modal target over connected members so offline bulbs never dilute a room/home majority!
        eval_members = conn_members if conn_members else members
        counts: Dict[Tuple[Any, ...], List[str]] = {}
        target_by_key: Dict[Tuple[Any, ...], Dict[str, Any]] = {}
        for m in eval_members:
            tm = all_targets[m]
            tkey = (tm.get("brightness"), tm.get("mirek"), tm.get("xy"))
            counts.setdefault(tkey, []).append(m)
            target_by_key[tkey] = tm
        best_key = max(
            counts.keys(),
            key=lambda k: (len(counts[k]), sum(1 for m in counts[k] if m in remaining)),
        )
        mode_conn = frozenset(counts[best_key])
        mode_target = target_by_key[best_key]
        mode_members = frozenset(
            m for m in members
            if (all_targets[m].get("brightness"), all_targets[m].get("mirek"), all_targets[m].get("xy")) == best_key
        )
        outliers = members - mode_members
        mode_hit = mode_members & remaining

        if (
            len(mode_conn) * 5 >= len(eval_members) * 3  # >= 60% connected majority
            and len(mode_hit) >= 3
            and outliers.issubset(remaining)  # Never disturb an already-lit undisturbed bulb
            and _durs_compatible(frozenset(mode_hit), 340)
        ):
            conn_outliers = outliers - unreach
            mode_bri = float(mode_target.get("brightness", 100.0))
            if len(conn_outliers) <= 4 and all(
                _same_chromaticity(all_targets[m], mode_target)
                and abs(float(all_targets[m].get("brightness", 100.0)) - mode_bri) <= 45.0
                for m in conn_outliers
            ):
                dur = _group_dur(frozenset(mode_hit), 340)
                # Offline outliers in this room/home already received the groupcast broadcast — don't
                # stall the Hue worker thread with redundant individual 207 PUTs to unplugged bulbs!
                covered_set = frozenset(mode_hit | (outliers & unreach & remaining))
                group_ops.append((gid, covered_set, mode_target, dur, False, label))
                remaining -= covered_set
                touched_lids |= members
                continue

    return (group_ops, sorted(remaining))


def _system_uptime_sec() -> float:
    """Return host uptime in seconds (Linux `/proc/uptime`), or a large value on non-Linux."""
    try:
        with open("/proc/uptime", "r", encoding="ascii") as f:
            return float(f.read().split()[0])
    except Exception:
        return 9999.0


# ------------------------------------------------------------------
# Lookahead Pre-Fire Hue Entertainment Streamer Thread
# ------------------------------------------------------------------
def _clip_v2_payload_clusters(payload: Dict[str, Any]) -> int:
    """Count distinct Zigbee ZCL clusters touched by a CLIP v2 PUT payload (min 1)."""
    n = 0
    if "on" in payload:
        n += 1
    if "dimming" in payload:
        n += 1
    if "color" in payload or "color_temperature" in payload:
        n += 1
    return max(1, n)


class _HueZigbeePacer:
    """Thread-safe dual token-bucket + RTT-adaptive pacer for Hue Bridge CLIP v2 slider writes.

    Signify's Hue Bridge BSB002 acknowledges HTTP PUTs with 200 OK as soon as they enter its
    internal Zigbee TX FIFO (without returning HTTP 429 until saturated), draining Zigbee
    `grouped_light` broadcasts at ~1/s and `light` unicasts at ~10/s. Pushing faster than the
    Zigbee drain rate builds a multi-second trailing backlog inside the Bridge. Because
    `HueEntertainmentStreamer` already coalesces pending slider updates to latest-only in
    memory, holding on the Pi until the Bridge has headroom keeps bulbs locked to the live
    slider with zero trailing backlog — while still allowing a short instant burst from idle
    and smooth `dynamics.duration` interpolation between updates.
    """

    def __init__(
        self,
        group_rate: float = 1000.0 / 1100.0,
        group_cap: float = 1.0,
        min_group_gap: float = 0.99,
        light_rate: float = 6.0,
        light_cap: float = 3.0,
        min_light_gap: float = 0.10,
        rtt_thresh_s: float = 0.16,
    ) -> None:
        self._lock = threading.Lock()
        self.group_rate = group_rate
        self.group_cap = group_cap
        self.min_group_gap = min_group_gap
        self.light_rate = light_rate
        self.light_cap = light_cap
        self.min_light_gap = min_light_gap
        self.rtt_thresh_s = rtt_thresh_s
        self._group_tokens = group_cap
        self._light_tokens = light_cap
        self._last_refill_mono: Optional[float] = None
        self._last_group_end: float = 0.0
        self._last_light_end: float = 0.0
        self._congestion_until: float = 0.0

    def configure(self, group_interval_ms: Optional[int] = None) -> None:
        """Update sustained `grouped_light` slider pacing from a user-configured interval (ms)."""
        if group_interval_ms is None:
            return
        iv_ms = max(250, min(3000, int(group_interval_ms)))
        iv_s = iv_ms / 1000.0
        with self._lock:
            self.group_rate = 1.0 / iv_s
            self.group_cap = 1.0
            self.min_group_gap = max(0.25, iv_s * 0.9)
            self._group_tokens = min(self._group_tokens, self.group_cap)

    def _refill_unlocked(self, now_m: float) -> None:
        if self._last_refill_mono is None:
            self._last_refill_mono = now_m
            return
        dt = now_m - self._last_refill_mono
        if dt <= 0.0:
            return
        self._last_refill_mono = now_m
        self._group_tokens = min(self.group_cap, self._group_tokens + dt * self.group_rate)
        self._light_tokens = min(self.light_cap, self._light_tokens + dt * self.light_rate)

    def wait_for_slider(self, now_m: float, expect_group: bool = False) -> float:
        """Seconds to wait before dispatching the next non-power slider sync (0.0 = ready now)."""
        with self._lock:
            self._refill_unlocked(now_m)
            wait = max(0.0, self._congestion_until - now_m)
            if expect_group:
                if self._group_tokens < 1.0:
                    wait = max(wait, (1.0 - self._group_tokens) / self.group_rate)
                if self._last_group_end > 0.0:
                    wait = max(wait, (self._last_group_end + self.min_group_gap) - now_m)
            if self._light_tokens < 1.0:
                wait = max(wait, (1.0 - self._light_tokens) / self.light_rate)
            if self._last_light_end > 0.0 and not expect_group:
                wait = max(wait, (self._last_light_end + self.min_light_gap) - now_m)
            return wait

    def slider_duration_ms(
        self, now_m: float, expect_group: bool = False, batch_lights: int = 1
    ) -> int:
        """Choose smooth `dynamics.duration` matching instant start vs sustained drag cadence."""
        with self._lock:
            self._refill_unlocked(now_m)
            if expect_group:
                iv_s = 1.0 / max(0.2, self.group_rate)
                iv_ms = int(round(iv_s * 1000.0))
                is_fresh = self._group_tokens >= (self.group_cap * 0.95) and (
                    self._last_group_end <= 0.0 or (now_m - self._last_group_end) >= (iv_s * 1.8)
                )
                if is_fresh:
                    return min(220, max(120, int(round(iv_ms * 0.2))))
                return max(200, min(2500, int(round(iv_ms * 0.9))))
            n = max(1, int(batch_lights))
            if n <= 1:
                return 90 if self._light_tokens >= 2.0 else 140
            if self._light_tokens >= min(self.light_cap, float(n)):
                return 140
            cadence_ms = int(round((float(n) / max(0.5, self.light_rate)) * 900.0))
            return max(160, min(2000, cadence_ms))

    def record_batch(
        self,
        now_m: float,
        group_clusters: int = 0,
        light_clusters: int = 0,
        max_put_rtt_s: float = 0.0,
        had_retry: bool = False,
    ) -> None:
        """Debit Zigbee clusters sent in a batch (stamped at completion time) and react to stalls."""
        gc = max(0, int(group_clusters))
        lc = max(0, int(light_clusters))
        with self._lock:
            self._refill_unlocked(now_m)
            if gc > 0:
                self._group_tokens -= float(gc)
                self._light_tokens -= float(gc) * 0.5
                self._last_group_end = now_m
            if lc > 0:
                self._light_tokens -= float(lc)
                self._last_light_end = now_m
            if had_retry or max_put_rtt_s > self.rtt_thresh_s:
                rtt_pen = max(0.0, (max_put_rtt_s - 0.10) * 1.8) if max_put_rtt_s > self.rtt_thresh_s else 0.0
                retry_pen = 0.65 if had_retry else 0.0
                extra = min(2.2, rtt_pen + retry_pen)
                self._congestion_until = max(self._congestion_until, now_m + extra)
                self._group_tokens = min(self._group_tokens, 0.0)
                self._light_tokens = min(self._light_tokens, 0.0)


class HueEntertainmentStreamer:
    """Streams lookahead-scheduled frames over DTLS 1.2 PSK to a Philips Hue Bridge,
    with automatic static-frame deduplication, native CLIP v2 full-brightness idle mode,
    and an independent CLIP v2 worker for non-Entertainment Hue lights."""

    def __init__(self, get_hue_config) -> None:
        self._get_hue_config = get_hue_config
        self._lock = threading.Lock()
        self._queue: Deque[Tuple[int, List[Tuple[int, int, int, int, int, int]]]] = collections.deque(maxlen=160)
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: Optional[threading.Thread] = None

        self._dtls: Optional[OpenSslDtlsClient] = None
        self._http: Optional[httpx.Client] = None
        self._active_key: Tuple[str, str, str, Optional[frozenset[int]], str] = ("", "", "", None, "")
        self._active_stream_area_id: str = ""
        self._active_stream_channels: Optional[frozenset[int]] = None
        self._stream_channel_remap: Dict[int, int] = {}
        self._desired_stream_channels: Optional[frozenset[int]] = None
        self._desired_stream_since_mono: float = 0.0
        # Cached source Entertainment Area channel -> service_location map and managed companion area
        self._source_area_cache: Optional[
            Tuple[Tuple[str, str], str, Dict[int, List[Tuple[str, int]]], Dict[str, Dict[str, Any]], List[str]]
        ] = None
        self._managed_subset_cache: Optional[Tuple[Tuple[str, str, str], str, frozenset[int], Dict[int, int]]] = None
        self._subset_retry_after_mono: float = 0.0
        self._seq: int = 0
        self._prev_frame: Optional[Tuple[int, List[Tuple[int, int, int, int, int, int]]]] = None
        self._smooth_state: Dict[int, Tuple[float, float, float]] = {}
        self._last_xyb_out: List[Tuple[int, float, float, float]] = []
        self._last_send_us: int = 0
        self._last_sample_us: int = 0
        self._next_tick_us: int = 0
        self._last_fps: int = 0
        self._force_instant_send: bool = False

        # Native CLIP v2 static idle state (Entertainment Area bulbs)
        self._desired_mode: str = ""  # "" (boot wait) | "entertainment" | "native_idle"
        self._native_targets: Dict[int, Dict[str, Any]] = {}
        self._last_applied_native: Dict[int, Dict[str, Any]] = {}
        self._last_native_sync_mono: float = 0.0
        self._last_http_keepalive_mono: float = 0.0
        self._pacer = _HueZigbeePacer()
        try:
            init_cfg = get_hue_config()
            if init_cfg is not None:
                self._pacer.configure(getattr(init_cfg, "slider_group_interval_ms", None))
        except Exception:
            pass
        self._boot_mono: float = time.monotonic()
        # Only run power-cut Zigbee rejoin resync checkpoints if the host actually just booted
        # (<180s uptime); never fire resync storms after normal service restarts!
        is_fresh_boot = _system_uptime_sec() < 180.0
        self._boot_resync_offsets: List[float] = [15.0, 40.0, 80.0] if is_fresh_boot else []
        self._channel_lights_key: Tuple[str, str] = ("", "")
        # channel_id -> [(light_rid, min_mirek, max_mirek, supports_color, supports_ct, supports_dimming)]
        self._channel_lights: Dict[int, List[Tuple[str, int, int, bool, bool, bool]]] = {}

        # Shared Bridge topology cache: light capabilities + grouped_light multicast groups
        self._topo_lock = threading.Lock()
        self._bridge_topo_key: Tuple[str, str] = ("", "")
        # light_id -> (min_mirek, max_mirek, supports_color, supports_ct, supports_dimming)
        self._bridge_caps: Dict[str, Tuple[int, int, bool, bool, bool]] = {}
        # [(grouped_light_id, frozenset[light_id], label)] sorted largest-first
        self._bridge_groups: List[Tuple[str, frozenset[str], str]] = []
        # Light IDs currently reporting Zigbee connectivity_issue (deprioritized so they never stall live bulbs)
        self._bridge_unreachable: frozenset[str] = frozenset()
        # light_id -> owner device rid (for zero-Zigbee connectivity reconciliation)
        self._lid_to_owner: Dict[str, str] = {}
        # Bulbs that recently returned HTTP 207 Multi-Status (unreachable over Zigbee -> skip during active slider drags!)
        self._runtime_unreachable: Dict[str, float] = {}
        # Per-offline-bulb retry throttle so unplugged bulbs never stall live toggles (max 1 check / 60s)
        self._last_unreach_retry_mono: Dict[str, float] = {}
        # Previously unreachable/207 bulbs whose desired state has NOT yet been confirmed applied (lid -> next_retry_mono)
        self._unconfirmed_unreachable: Dict[str, float] = {}
        # Last known lit appearance per light_id (persists across OFF so preserved-ON multicast works)
        self._last_lit_by_lid: Dict[str, Dict[str, Any]] = {}
        # Per-channel On/Off transition overrides (ms) + trigger sync head-start lead (ms)
        self._ent_transitions: Dict[int, Tuple[int, int]] = {}
        self._extra_transitions: Dict[int, Tuple[int, int]] = {}
        self._turn_on_lead_ms: int = 90
        self._last_target_submit_mono: float = 0.0
        # Explicit power-toggle resync queue (ensures repeated OFF/ON clicks ALWAYS transmit!)
        self._force_resync_all: bool = False
        self._force_resync_chs: set[int] = set()
        # Slider-release urgent commit flags: abort stale in-flight mid-drag batches, wake immediately,
        # bypass Pi-side pacer backoff, and transmit the final target with 0 ms snap dynamics.
        self._urgent_commit: bool = False
        self._extra_urgent_commit: bool = False
        self._urgent_commit_seq: int = 0
        # Automatic Zigbee groupcast confirmation re-assert & closed-loop Bridge state verification
        # _pending_group_confirm: (due_mono, [(gid, payload, covered_lids, label)], ent_snap, extra_snap)
        self._pending_group_confirm: Optional[
            Tuple[float, List[Tuple[str, Dict[str, Any], frozenset[str], str]], Dict[int, Dict[str, Any]], Dict[int, Dict[str, Any]]]
        ] = None
        # _pending_state_verify: (due_mono, attempts_left, ent_snap, extra_snap)
        self._pending_state_verify: Optional[
            Tuple[float, int, Dict[int, Dict[str, Any]], Dict[int, Dict[str, Any]]]
        ] = None
        self._native_fail_streak: int = 0

        # Independent CLIP v2 worker state for extra non-Entertainment Hue lights
        # Runs completely off the 50 Hz DTLS thread so extra lights stay responsive even during shows!
        self._extra_wake = threading.Event()
        self._extra_thread: Optional[threading.Thread] = None
        self._extra_http: Optional[httpx.Client] = None
        self._extra_targets: Dict[int, Dict[str, Any]] = {}
        self._extra_animated_channels: set[int] = set()
        self._last_applied_extra: Dict[int, Dict[str, Any]] = {}
        self._last_extra_sync_mono: float = 0.0
        self._last_extra_anim_mono: float = 0.0
        self._extra_boot_resync_offsets: List[float] = [15.0, 40.0, 80.0] if is_fresh_boot else []
        # Pending groupcast re-assert & closed-loop verify for extra bulbs (guarded by self._lock
        # so `_run_loop` can hand them off safely when transitioning native_idle -> entertainment).
        # _pending_extra_group_confirm: (due_mono, ops_or_None_to_replan_extra_only, extra_snap)
        self._pending_extra_group_confirm: Optional[
            Tuple[float, Optional[List[Tuple[str, Dict[str, Any], frozenset[str], str]]], Dict[int, Dict[str, Any]]]
        ] = None
        # _pending_extra_state_verify: (due_mono, attempts_left, extra_snap)
        self._pending_extra_state_verify: Optional[
            Tuple[float, int, Dict[int, Dict[str, Any]]]
        ] = None

        # Live telemetry
        self.connected: bool = False
        self.mode: str = "disconnected"  # "disconnected" | "entertainment" | "native_idle"
        self.extra_connected: bool = False
        self.packets_sent: int = 0
        self.native_updates_sent: int = 0
        self.grouped_updates_sent: int = 0
        self.power_confirms_sent: int = 0
        self.retries_sent: int = 0
        self.bridge_groups_count: int = 0
        self.last_error: str = ""
        self.extra_last_error: str = ""

        # Live DTLS streaming diagnostics (rolling ~2.5s window at 50 Hz, zero hot-path syscalls)
        self._dtls_send_ts_us: Deque[int] = collections.deque(maxlen=150)
        self._dtls_gap_ms: Deque[float] = collections.deque(maxlen=150)
        self._dtls_ssl_write_ms: Deque[float] = collections.deque(maxlen=150)
        self._dtls_margin_ms: Deque[float] = collections.deque(maxlen=150)
        self._last_submit_mono: float = 0.0
        self._dtls_queue_underruns: int = 0
        self._dtls_dedup_skips: int = 0
        self._dtls_reconnects: int = 0
        self._dtls_last_margin_ms: Optional[float] = None
        self._dtls_last_queue_depth: int = 0

    def start(self) -> None:
        self._stop.clear()
        if not (self._thread and self._thread.is_alive()):
            self._thread = threading.Thread(
                target=self._run_loop, name="HueEntertainmentStreamer", daemon=True
            )
            self._thread.start()
        if not (self._extra_thread and self._extra_thread.is_alive()):
            self._extra_thread = threading.Thread(
                target=self._extra_run_loop, name="HueExtraNativeWorker", daemon=True
            )
            self._extra_thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        self._extra_wake.set()
        if self._thread:
            self._thread.join(timeout=3.0)
            self._thread = None
        if self._extra_thread:
            self._extra_thread.join(timeout=3.0)
            self._extra_thread = None
        self._disconnect()
        self._close_http()
        self._close_extra_http()

    def notify_config_changed(self) -> None:
        """Wake both Entertainment and Extra-Light workers and refresh Bridge group topology."""
        try:
            cfg = self._get_hue_config()
            if cfg is not None:
                self._pacer.configure(getattr(cfg, "slider_group_interval_ms", None))
        except Exception:
            pass
        self._invalidate_bridge_topology_cache()
        self._channel_lights_key = ("", "")
        self._channel_lights = {}
        self._source_area_cache = None
        self._managed_subset_cache = None
        self._subset_retry_after_mono = 0.0
        self._wake.set()
        self._extra_wake.set()

    def _is_unified_native_active(self, cfg: HueConfig) -> bool:
        """Return True when `_run_loop` owns unified native CLIP v2 sync for Ent + Extra bulbs."""
        ent_ready = bool(
            cfg.enabled
            and cfg.bridge_ip
            and cfg.area_id
            and cfg.username
            and cfg.client_key
            and cfg.native_static_idle
            and (not cfg.channels or cfg.entertainment_channels())
        )
        if not ent_ready:
            return False
        with self._lock:
            return self._desired_mode == "native_idle" and bool(self._native_targets)

    def _set_desired_stream_channels_locked(
        self, active_channels: Optional[frozenset[int]], immediate: bool = False
    ) -> bool:
        """Update desired DTLS channel subset under `self._lock`. Returns True if immediate wakeup needed."""
        norm_sub: Optional[frozenset[int]] = None
        if active_channels is not None:
            cleaned = frozenset(int(c) for c in active_channels if 0 <= int(c) < 20)
            if cleaned:
                norm_sub = cleaned
        if norm_sub == self._desired_stream_channels:
            if immediate and self._desired_stream_since_mono > 0.0:
                self._desired_stream_since_mono = 0.0
                return True
            return False
        self._desired_stream_channels = norm_sub
        if norm_sub is None or immediate or self._dtls is None:
            self._desired_stream_since_mono = 0.0
            return True
        self._desired_stream_since_mono = time.monotonic()
        return False

    def prepare_entertainment(self) -> None:
        """Request immediate transition into full Entertainment DTLS mode (e.g. before a show starts)."""
        cfg: HueConfig = self._get_hue_config()
        if not cfg.enabled or not cfg.area_id or (cfg.channels and not cfg.entertainment_channels()):
            return
        with self._lock:
            changed = self._desired_mode != "entertainment"
            self._desired_mode = "entertainment"
            sub_wake = self._set_desired_stream_channels_locked(None, immediate=True)
            was_subset = self._active_stream_channels is not None
        if changed or sub_wake or was_subset or self.mode != "entertainment":
            self._wake.set()
            self._extra_wake.set()

    def submit_native_batch(
        self,
        ent_targets: Optional[Dict[int, Dict[str, Any]]] = None,
        extra_targets: Optional[Dict[int, Dict[str, Any]]] = None,
        extra_animated: Optional[set[int]] = None,
        ent_transitions: Optional[Dict[int, Tuple[int, int]]] = None,
        extra_transitions: Optional[Dict[int, Tuple[int, int]]] = None,
        turn_on_lead_ms: Optional[int] = None,
        force_all: bool = False,
        force_ch_ids: Optional[set[int]] = None,
        urgent_commit: bool = False,
    ) -> None:
        """Atomically submit Entertainment + Extra native CLIP v2 targets together.

        Updating both target maps under a single lock lets `_run_loop` coalesce all
        matching bulbs (e.g. whole-home or whole-room toggles) into ONE single Zigbee
        `grouped_light` multicast packet with zero popcorn delay.
        """
        cfg: HueConfig = self._get_hue_config()
        if not cfg.enabled or not cfg.bridge_ip or not cfg.username:
            return

        q_ent: Optional[Dict[int, Dict[str, Any]]] = None
        if ent_targets is not None and cfg.area_id:
            q_ent = {
                int(ch_id): _quantize_native_target(t)
                for ch_id, t in ent_targets.items()
                if 0 <= int(ch_id) < 20
            }

        q_extra: Optional[Dict[int, Dict[str, Any]]] = None
        anim_set: Optional[set[int]] = None
        if extra_targets is not None:
            q_extra = {int(ch_id): _quantize_native_target(t) for ch_id, t in extra_targets.items()}
            anim_set = set(extra_animated) if extra_animated else set()

        wake_main = False
        wake_extra = False
        now_m = time.monotonic()
        with self._lock:
            if turn_on_lead_ms is not None:
                self._turn_on_lead_ms = max(-200, min(300, int(turn_on_lead_ms)))
            if ent_transitions is not None:
                self._ent_transitions = dict(ent_transitions)
            if extra_transitions is not None:
                self._extra_transitions = dict(extra_transitions)
            if q_ent is not None:
                mode_changed = self._desired_mode != "native_idle"
                ent_changed = q_ent != self._native_targets
                self._desired_mode = "native_idle"
                self._desired_stream_channels = None
                self._desired_stream_since_mono = 0.0
                if ent_changed:
                    self._native_targets = q_ent
                    self._last_target_submit_mono = now_m
                if mode_changed:
                    self._queue.clear()
                    self._prev_frame = None
                    self._force_instant_send = False
                if mode_changed or ent_changed:
                    wake_main = True

            if q_extra is not None:
                assert anim_set is not None
                extra_changed = (
                    q_extra != self._extra_targets
                    or anim_set != self._extra_animated_channels
                )
                if extra_changed:
                    self._extra_targets = q_extra
                    self._extra_animated_channels = anim_set
                    self._last_target_submit_mono = now_m
                    if self._desired_mode == "native_idle" and cfg.native_static_idle and cfg.area_id:
                        wake_main = True
                    else:
                        wake_extra = True

            if force_all:
                self._force_resync_all = True
                self._force_resync_chs.clear()
                wake_main = True
                wake_extra = True
            elif force_ch_ids:
                if not self._force_resync_all:
                    self._force_resync_chs.update(int(c) for c in force_ch_ids)
                wake_main = True
                wake_extra = True

            if urgent_commit:
                if ent_targets is not None or extra_targets is not None:
                    self._urgent_commit_seq += 1
                if ent_targets is not None:
                    self._urgent_commit = True
                    wake_main = True
                if extra_targets is not None:
                    self._extra_urgent_commit = True
                    if self._desired_mode == "native_idle" and cfg.native_static_idle and cfg.area_id:
                        self._urgent_commit = True
                        wake_main = True
                    else:
                        wake_extra = True

        if wake_main:
            self._wake.set()
        if wake_extra:
            self._extra_wake.set()

    def flush_urgent_commit(self) -> None:
        """Purge queued Pi-side slider state and wake Hue workers immediately on slider release."""
        with self._lock:
            self._urgent_commit = True
            self._extra_urgent_commit = True
            self._urgent_commit_seq += 1
            if self._desired_mode == "entertainment":
                self._queue.clear()
                self._force_instant_send = True
        self._wake.set()
        self._extra_wake.set()

    def force_power_resync(self, channel_ids: Optional[set[int]] = None, wake: bool = True) -> None:
        """Force the next native sync pass to re-transmit power states even if cached as applied."""
        with self._lock:
            if channel_ids is None:
                self._force_resync_all = True
                self._force_resync_chs.clear()
            elif not self._force_resync_all:
                self._force_resync_chs.update(int(c) for c in channel_ids)
        if wake:
            self._wake.set()
            self._extra_wake.set()

    def submit_native_idle(self, targets: Dict[int, Dict[str, Any]]) -> None:
        """Request static full-brightness control for Entertainment Area bulbs via native CLIP v2."""
        self.submit_native_batch(ent_targets=targets)

    def submit_extra_native(
        self,
        targets: Dict[int, Dict[str, Any]],
        animated_channels: Optional[set[int]] = None,
        transitions: Optional[Dict[int, Tuple[int, int]]] = None,
        turn_on_lead_ms: Optional[int] = None,
    ) -> None:
        """Submit native CLIP v2 targets for extra Hue lights outside the Entertainment Area."""
        self.submit_native_batch(
            extra_targets=targets,
            extra_animated=animated_channels,
            extra_transitions=transitions,
            turn_on_lead_ms=turn_on_lead_ms,
        )

    def submit_frame(
        self,
        target_us: int,
        channels: List[Tuple[int, ...]],
        active_channels: Optional[frozenset[int]] = None,
    ) -> None:
        """Queue a timestamped Hue RGBCCT frame for Entertainment Area DTLS resampling.

        Strictly filters to Entertainment Area channel IDs (`0..19`) so extra non-Entertainment
        Hue lights are NEVER sent inside HueStream DTLS packets.

        When `active_channels` is a strict non-empty subset of the Entertainment Area (idle
        mixed animated + static lights), the streamer uses a managed companion area so static
        bulbs remain in true native CLIP v2 full-brightness idle. Pass `None` (default) for
        the full Entertainment Area (shows, fades, or all-animated idle).
        """
        cfg: HueConfig = self._get_hue_config()
        if not cfg.enabled or not cfg.bridge_ip or not cfg.area_id or not cfg.client_key:
            return
        if not channels:
            return

        norm: List[Tuple[int, int, int, int, int, int]] = [
            (c[0], c[1], c[2], c[3], c[4], c[5]) if len(c) >= 6 else (c[0], c[1], c[2], c[3], 0, 0)
            for c in channels
            if 0 <= int(c[0]) < 20
        ]
        if not norm:
            return

        with self._lock:
            mode_changed = self._desired_mode != "entertainment"
            self._desired_mode = "entertainment"
            sub_wake = self._set_desired_stream_channels_locked(active_channels, immediate=mode_changed)
            # Keep timestamps monotonic on seek/PLL re-anchor without discarding `_prev_frame`
            # (prevents a blanked DTLS tick during small media-clock PLL adjustments!)
            if self._queue and target_us <= self._queue[-1][0]:
                while self._queue and self._queue[-1][0] >= target_us:
                    self._queue.pop()
                if self._prev_frame is not None and self._prev_frame[0] > target_us:
                    self._prev_frame = None
            self._queue.append((target_us, norm))
            self._last_submit_mono = time.monotonic()
        if mode_changed or sub_wake or not self.connected:
            self._wake.set()
        if mode_changed:
            self._extra_wake.set()

    def flush_and_hold(
        self,
        channels: List[Tuple[int, ...]],
        active_channels: Optional[frozenset[int]] = None,
    ) -> None:
        """Immediately discard queued future DTLS frames and snap Hue bulbs to `channels`.

        Used by realtime Sequencer pause & paused scrubbing so Hue bulbs freeze in <5 ms
        without playing out previously buffered future frames or low-pass smoothing lag.
        """
        cfg: HueConfig = self._get_hue_config()
        if not cfg.enabled or not cfg.bridge_ip or not cfg.area_id or not cfg.client_key:
            return
        if not channels:
            return

        norm: List[Tuple[int, int, int, int, int, int]] = [
            (c[0], c[1], c[2], c[3], c[4], c[5]) if len(c) >= 6 else (c[0], c[1], c[2], c[3], 0, 0)
            for c in channels
            if 0 <= int(c[0]) < 20
        ]
        if not norm:
            return

        now_us = master_clock_us()
        with self._lock:
            mode_changed = self._desired_mode != "entertainment"
            self._desired_mode = "entertainment"
            self._set_desired_stream_channels_locked(active_channels, immediate=mode_changed)
            self._queue.clear()
            self._prev_frame = (now_us, norm)
            self._last_submit_mono = 0.0
            self._force_instant_send = True
        self._wake.set()
        if mode_changed:
            self._extra_wake.set()

    def reset_dtls_stats(self) -> None:
        """Reset rolling DTLS jitter/margin windows and underrun/dedup counters."""
        with self._lock:
            self._dtls_send_ts_us.clear()
            self._dtls_gap_ms.clear()
            self._dtls_ssl_write_ms.clear()
            self._dtls_margin_ms.clear()
            self._dtls_queue_underruns = 0
            self._dtls_dedup_skips = 0
            self._dtls_reconnects = 0
            self._dtls_last_margin_ms = None
            self._dtls_last_queue_depth = len(self._queue)

    def get_dtls_stats(self, cfg: Optional[HueConfig] = None) -> Dict[str, Any]:
        """Return live Hue Entertainment DTLS cadence, queue headroom, and underrun metrics."""
        if cfg is None:
            cfg = self._get_hue_config()
        target_fps = max(5, min(50, int(cfg.max_fps)))
        now_us = master_clock_us()
        with self._lock:
            ts_list = list(self._dtls_send_ts_us)
            gaps = list(self._dtls_gap_ms)
            writes = list(self._dtls_ssl_write_ms)
            margins = list(self._dtls_margin_ms)
            underruns = self._dtls_queue_underruns
            dedup_skips = self._dtls_dedup_skips
            reconnects = self._dtls_reconnects
            last_margin = self._dtls_last_margin_ms
            q_depth = self._dtls_last_queue_depth

        recent_ts = [t for t in ts_list if (now_us - t) <= 2_000_000]
        dtls_fps = 0.0
        if len(recent_ts) >= 2:
            span_s = (recent_ts[-1] - recent_ts[0]) / 1_000_000.0
            if span_s > 0.05:
                dtls_fps = round((len(recent_ts) - 1) / span_s, 1)

        gap_avg_ms: Optional[float] = None
        gap_p99_ms: Optional[float] = None
        gap_max_ms: Optional[float] = None
        if gaps:
            s_gaps = sorted(gaps)
            gap_avg_ms = round(sum(s_gaps) / len(s_gaps), 2)
            p99_idx = min(len(s_gaps) - 1, int(math.ceil(0.99 * len(s_gaps))) - 1)
            gap_p99_ms = round(s_gaps[max(0, p99_idx)], 2)
            gap_max_ms = round(s_gaps[-1], 2)

        ssl_avg_ms = round(sum(writes) / len(writes), 3) if writes else None
        ssl_max_ms = round(max(writes), 3) if writes else None
        q_min_margin = round(min(margins), 2) if margins else None
        q_avg_margin = round(sum(margins) / len(margins), 2) if margins else None

        return {
            "dtls_fps": dtls_fps,
            "target_fps": target_fps,
            "target_period_ms": round(1000.0 / target_fps, 2),
            "gap_avg_ms": gap_avg_ms,
            "gap_p99_ms": gap_p99_ms,
            "gap_max_ms": gap_max_ms,
            "ssl_write_avg_ms": ssl_avg_ms,
            "ssl_write_max_ms": ssl_max_ms,
            "queue_depth": q_depth,
            "queue_margin_ms": round(last_margin, 2) if last_margin is not None else None,
            "queue_avg_margin_ms": q_avg_margin,
            "queue_min_margin_ms": q_min_margin,
            "queue_underruns": underruns,
            "dedup_skips": dedup_skips,
            "dtls_reconnects": reconnects,
            "smoothing_ms": int(cfg.smoothing_ms),
            "latency_offset_ms": int(cfg.latency_offset_ms),
            "samples": len(gaps),
        }

    def get_status(self) -> Dict[str, Any]:
        cfg: HueConfig = self._get_hue_config()
        ent_count = sum(1 for c in cfg.channels if c.in_entertainment)
        extra_count = sum(1 for c in cfg.channels if not c.in_entertainment)
        has_ent = bool(cfg.area_id and ent_count > 0)
        eff_connected = self.connected or ((not has_ent) and self.extra_connected)
        if has_ent or self.connected:
            eff_mode = self.mode
        elif self.extra_connected:
            eff_mode = "native_only"
        else:
            eff_mode = "disconnected"
        with self._lock:
            active_sub = self._active_stream_channels
        subset_active = bool(self.mode == "entertainment" and active_sub is not None)
        return {
            "connected": eff_connected,
            "mode": eff_mode,
            "stream_subset_active": subset_active,
            "active_stream_channels": sorted(active_sub) if subset_active and active_sub is not None else None,
            "extra_connected": self.extra_connected,
            "ent_count": ent_count,
            "extra_count": extra_count,
            "packets_sent": self.packets_sent,
            "native_updates_sent": self.native_updates_sent,
            "grouped_updates_sent": self.grouped_updates_sent,
            "power_confirms_sent": self.power_confirms_sent,
            "retries_sent": self.retries_sent,
            "bridge_groups_count": self.bridge_groups_count,
            "dtls_stats": self.get_dtls_stats(cfg),
            "last_error": self.last_error or self.extra_last_error,
        }

    def _get_http(self) -> httpx.Client:
        if self._http is None:
            self._http = httpx.Client(
                verify=False,
                timeout=4.0,
                limits=httpx.Limits(
                    max_connections=4,
                    max_keepalive_connections=4,
                    keepalive_expiry=None,
                ),
            )
        return self._http

    def _close_http(self) -> None:
        if self._http is not None:
            try:
                self._http.close()
            except Exception:
                pass
            self._http = None

    def _get_extra_http(self) -> httpx.Client:
        if self._extra_http is None:
            self._extra_http = httpx.Client(
                verify=False,
                timeout=4.0,
                limits=httpx.Limits(
                    max_connections=4,
                    max_keepalive_connections=4,
                    keepalive_expiry=None,
                ),
            )
        return self._extra_http

    def _close_extra_http(self) -> None:
        if self._extra_http is not None:
            try:
                self._extra_http.close()
            except Exception:
                pass
            self._extra_http = None

    def _resolve_channel_lights(
        self, cfg: HueConfig
    ) -> Dict[int, List[Tuple[str, int, int, bool, bool, bool]]]:
        """Resolve Entertainment channel_id -> list of (light_rid, min_m, max_m, has_color, has_ct, has_dim)."""
        key = (cfg.bridge_ip, cfg.area_id)
        if self._channel_lights_key == key and self._channel_lights:
            return self._channel_lights

        base = f"https://{cfg.bridge_ip}"
        headers = {"hue-application-key": cfg.username}
        client = self._get_http()

        area_resp = client.get(
            f"{base}/clip/v2/resource/entertainment_configuration/{cfg.area_id}",
            headers=headers,
        )
        area_resp.raise_for_status()
        area_list = area_resp.json().get("data") or []
        if not area_list:
            raise RuntimeError(f"Entertainment area {cfg.area_id} not found on Hue Bridge")
        area = area_list[0]

        ent_resp = client.get(f"{base}/clip/v2/resource/entertainment", headers=headers)
        ent_resp.raise_for_status()
        ent_to_owner: Dict[str, str] = {}
        for ent in ent_resp.json().get("data") or []:
            eid = ent.get("id")
            owner = (ent.get("owner") or {}).get("rid")
            if eid and owner:
                ent_to_owner[eid] = owner

        light_resp = client.get(f"{base}/clip/v2/resource/light", headers=headers)
        light_resp.raise_for_status()
        owner_to_lights: Dict[str, List[Tuple[str, int, int, bool, bool, bool]]] = {}
        for light in light_resp.json().get("data") or []:
            lid = light.get("id")
            owner = (light.get("owner") or {}).get("rid")
            if not lid or not owner:
                continue
            ct_obj = light.get("color_temperature")
            schema = (ct_obj or {}).get("mirek_schema") or {}
            min_m = int(schema.get("mirek_minimum", 153))
            max_m = int(schema.get("mirek_maximum", 500))
            has_col = "color" in light
            has_ct = ct_obj is not None
            has_dim = "dimming" in light
            owner_to_lights.setdefault(owner, []).append((lid, min_m, max_m, has_col, has_ct, has_dim))

        mapping: Dict[int, List[Tuple[str, int, int, bool, bool, bool]]] = {}
        for ch in area.get("channels") or []:
            ch_id = int(ch.get("channel_id", 0))
            seen: set[str] = set()
            entries: List[Tuple[str, int, int, bool, bool, bool]] = []
            for member in ch.get("members") or []:
                svc_rid = (member.get("service") or {}).get("rid")
                owner_rid = ent_to_owner.get(svc_rid or "", "")
                for item in owner_to_lights.get(owner_rid, []):
                    if item[0] not in seen:
                        seen.add(item[0])
                        entries.append(item)
            if entries:
                mapping[ch_id] = entries

        self._channel_lights_key = key
        self._channel_lights = mapping
        logger.info("Resolved %d Hue Entertainment channels to native CLIP v2 lights", len(mapping))
        return mapping

    def _resolve_bridge_topology(
        self, cfg: HueConfig, client: httpx.Client
    ) -> Tuple[Dict[str, Tuple[int, int, bool, bool, bool]], List[Tuple[str, frozenset[str], str]]]:
        """Fetch & cache CLIP v2 light capabilities and grouped_light multicast sets.

        Returns:
            (caps_map, bridge_groups) where:
            - caps_map: light_id -> (min_m, max_m, supports_color, supports_ct, supports_dimming)
            - bridge_groups: [(grouped_light_id, frozenset[light_id], label)] sorted largest-first
              (`bridge_home` -> `room` -> `zone`) so greedy set-cover prefers single-frame multicasts.
        """
        key = (cfg.bridge_ip, cfg.username)
        with self._topo_lock:
            if self._bridge_topo_key == key and self._bridge_caps:
                return self._bridge_caps, self._bridge_groups

        base = f"https://{cfg.bridge_ip}"
        headers = {"hue-application-key": cfg.username}

        light_resp = client.get(f"{base}/clip/v2/resource/light", headers=headers)
        light_resp.raise_for_status()
        caps: Dict[str, Tuple[int, int, bool, bool, bool]] = {}
        owner_to_lights: Dict[str, List[str]] = {}
        lid_to_owner: Dict[str, str] = {}
        for light in light_resp.json().get("data") or []:
            lid = light.get("id")
            if not lid:
                continue
            owner = (light.get("owner") or {}).get("rid") or ""
            ct_obj = light.get("color_temperature")
            schema = (ct_obj or {}).get("mirek_schema") or {}
            min_m = int(schema.get("mirek_minimum", 153))
            max_m = int(schema.get("mirek_maximum", 500))
            caps[lid] = (min_m, max_m, "color" in light, ct_obj is not None, "dimming" in light)
            if owner:
                owner_to_lights.setdefault(owner, []).append(lid)
                lid_to_owner[lid] = owner

        all_bridge_lids = frozenset(caps.keys())
        groups_by_gid: Dict[str, Tuple[frozenset[str], str]] = {}

        def _extract_grouped_light_rid(res: Dict[str, Any]) -> str:
            for svc in res.get("services") or []:
                if svc.get("rtype") == "grouped_light" and svc.get("rid"):
                    return str(svc["rid"])
            return ""

        def _resolve_children_lids(res: Dict[str, Any]) -> frozenset[str]:
            lids: set[str] = set()
            for child in res.get("children") or []:
                rtype = child.get("rtype")
                rid = child.get("rid")
                if not rid:
                    continue
                if rtype == "light":
                    if rid in caps:
                        lids.add(str(rid))
                elif rtype == "device":
                    for mlid in owner_to_lights.get(str(rid), []):
                        lids.add(mlid)
            return frozenset(lids)

        # 1. bridge_home -> ALL lights on the Bridge in 1 Zigbee multicast
        try:
            bh_resp = client.get(f"{base}/clip/v2/resource/bridge_home", headers=headers)
            if bh_resp.status_code == 200:
                for bh in bh_resp.json().get("data") or []:
                    gid = _extract_grouped_light_rid(bh)
                    if gid and len(all_bridge_lids) >= 2:
                        groups_by_gid[gid] = (all_bridge_lids, "Home")
        except Exception as exc:
            logger.debug("Hue bridge_home discovery skipped: %s", exc)

        # 2. Rooms (Living Room, Bedroom, etc.)
        try:
            rm_resp = client.get(f"{base}/clip/v2/resource/room", headers=headers)
            if rm_resp.status_code == 200:
                for room in rm_resp.json().get("data") or []:
                    gid = _extract_grouped_light_rid(room)
                    if not gid:
                        continue
                    members = _resolve_children_lids(room)
                    if len(members) >= 2:
                        rname = (room.get("metadata") or {}).get("name") or "Room"
                        groups_by_gid[gid] = (members, f"Room:{rname}")
        except Exception as exc:
            logger.debug("Hue room discovery skipped: %s", exc)

        # 3. Zones (Lounge, Ceiling Fan, Dresser, etc.)
        try:
            zn_resp = client.get(f"{base}/clip/v2/resource/zone", headers=headers)
            if zn_resp.status_code == 200:
                for zone in zn_resp.json().get("data") or []:
                    gid = _extract_grouped_light_rid(zone)
                    if not gid:
                        continue
                    members = _resolve_children_lids(zone)
                    if len(members) >= 2:
                        zname = (zone.get("metadata") or {}).get("name") or "Zone"
                        groups_by_gid[gid] = (members, f"Zone:{zname}")
        except Exception as exc:
            logger.debug("Hue zone discovery skipped: %s", exc)

        # 4. Zigbee connectivity status (deprioritize offline bulbs so they never stall live lights)
        unreachable_set: set[str] = set()
        try:
            zc_resp = client.get(f"{base}/clip/v2/resource/zigbee_connectivity", headers=headers)
            if zc_resp.status_code == 200:
                for zc in zc_resp.json().get("data") or []:
                    st = str(zc.get("status") or "")
                    owner_rid = (zc.get("owner") or {}).get("rid") or ""
                    if st and st != "connected" and owner_rid:
                        for mlid in owner_to_lights.get(str(owner_rid), []):
                            unreachable_set.add(mlid)
        except Exception as exc:
            logger.debug("Hue zigbee_connectivity discovery skipped: %s", exc)

        bridge_groups = sorted(
            [(gid, members, label) for gid, (members, label) in groups_by_gid.items()],
            key=lambda item: len(item[1]),
            reverse=True,
        )
        unreach_frozen = frozenset(unreachable_set)

        with self._topo_lock:
            self._bridge_topo_key = key
            self._bridge_caps = caps
            self._bridge_groups = bridge_groups
            self._bridge_unreachable = unreach_frozen
            self._lid_to_owner = lid_to_owner
        self.bridge_groups_count = len(bridge_groups)
        logger.info(
            "Resolved %d Hue CLIP v2 lights (%d unreachable) and %d grouped_light multicast groups (%s)",
            len(caps),
            len(unreach_frozen),
            len(bridge_groups),
            ", ".join(f"{lbl}[{len(m)}]" for _, m, lbl in bridge_groups[:8]),
        )
        return caps, bridge_groups

    @staticmethod
    def _clip_v2_fatal_error(resp: Any) -> str:
        """Inspect a Hue CLIP v2 HTTP 200/207 JSON body for fatal errors (ignoring soft offline warnings)."""
        json_fn = getattr(resp, "json", None)
        if not callable(json_fn):
            return ""
        try:
            body = json_fn()
        except Exception:
            return ""
        if not isinstance(body, dict):
            return ""
        errs = body.get("errors") or []
        if not errs:
            return ""
        fatal: List[str] = []
        for item in errs:
            desc = str((item or {}).get("description", "") if isinstance(item, dict) else item).strip()
            low = desc.lower()
            if not desc:
                continue
            # Ignore soft unreachable/offline notices (e.g. unplugged desk lamps on HTTP 207)
            if any(tok in low for tok in ("soft", "unreachable", "communication issues", "might not be")):
                continue
            fatal.append(desc)
        return "; ".join(fatal)

    def _sleep_abortable(self, seconds: float, abort_check=None) -> bool:
        """Sleep up to `seconds` in small steps; return True if aborted or stopped early."""
        deadline = time.monotonic() + max(0.0, float(seconds))
        while not self._stop.is_set():
            if abort_check and abort_check():
                return True
            rem = deadline - time.monotonic()
            if rem <= 0.0:
                return False
            self._stop.wait(timeout=min(0.04, rem))
        return True

    def _execute_grouped_clip_v2_batch(
        self,
        client: httpx.Client,
        base: str,
        headers: Dict[str, str],
        all_targets: Dict[str, Dict[str, Any]],
        changed_lids: set[str],
        durations_by_lid: Dict[str, int],
        caps_map: Dict[str, Tuple[int, int, bool, bool, bool]],
        bridge_groups: List[Tuple[str, frozenset[str], str]],
        abort_check=None,
        off_dynamics_lids: Optional[set[str]] = None,
        defer_unreachable: bool = False,
        group_applied_out: Optional[Dict[str, Dict[str, Any]]] = None,
        group_confirm_out: Optional[List[Tuple[str, Dict[str, Any], frozenset[str], str, int]]] = None,
        reconnect_fn=None,
        prev_targets_by_lid: Optional[Dict[str, Dict[str, Any]]] = None,
        hard_abort_check=None,
        allow_first_op: bool = False,
        complete_committed_batch: bool = False,
        metrics_out: Optional[Dict[str, float]] = None,
        force_lids: Optional[set[str]] = None,
    ) -> Tuple[set[str], str]:
        """Dispatch changed Hue lights via `grouped_light` Zigbee multicasts + retry & unicast fallback."""
        if not changed_lids:
            return (set(), "")

        off_dyn = off_dynamics_lids or set()
        forced_lid_set = force_lids or set()
        prev_map = prev_targets_by_lid or {}
        effective_prev: Dict[str, Dict[str, Any]] = dict(prev_map)
        now_m = time.monotonic()
        with self._lock:
            last_lit_snapshot = dict(self._last_lit_by_lid)
        with self._topo_lock:
            runtime_unreach = {lid for lid, exp in self._runtime_unreachable.items() if now_m < exp}
            unreachable_lids = self._bridge_unreachable | runtime_unreach

        group_ops, individual_lids = plan_hue_grouped_sync(
            all_targets=all_targets,
            changed_lids=changed_lids,
            durations_by_lid=durations_by_lid,
            bridge_groups=bridge_groups,
            last_lit_by_lid=last_lit_snapshot,
            unreachable_lids=unreachable_lids,
            off_dynamics_lids=off_dyn,
            prev_targets_by_lid=prev_map or None,
        )

        group_members_by_gid = {gid: members for gid, members, _ in bridge_groups}
        batch_lock = threading.Lock()
        succeeded: set[str] = set()
        fallback_lids: set[str] = set()
        recovered_lids: set[str] = set()
        cleared_lit_lids: set[str] = set()
        any_err = ""
        native_calls = 0
        group_calls = 0
        group_clusters = 0
        light_clusters = 0
        max_put_rtt_s = 0.0
        cur_client = client

        def _should_abort(attempt: int) -> bool:
            if hard_abort_check and hard_abort_check():
                return True
            if attempt == 0:
                if complete_committed_batch and (allow_first_op or native_calls > 0):
                    return False
                if allow_first_op and native_calls == 0:
                    return False
            return bool(abort_check and abort_check())

        def _do_group_put(
            op: Tuple[str, frozenset[str], Optional[Dict[str, Any]], int, bool, str],
            allow_reconnect: bool = True,
        ) -> Tuple[bool, frozenset[str], str]:
            nonlocal cur_client, group_clusters, max_put_rtt_s
            gid, covered_lids, target, dur_ms, power_only_on, label = op
            members = group_members_by_gid.get(gid, covered_lids)
            any_col = any(caps_map.get(m, (153, 500, True, True, True))[2] for m in members)
            any_ct = any(caps_map.get(m, (153, 500, True, True, True))[3] for m in members)
            any_dim = any(caps_map.get(m, (153, 500, True, True, True))[4] for m in members)
            use_off_dyn = bool(target is not None and (not target.get("on", False)) and (covered_lids & off_dyn))

            # Delta-only ON-subset groupcast: omit `"on"` (and unchanged clusters!) whenever zero
            # power transitions exist in this group and all connected ON bulbs are confirmed ON.
            # Safe even across mixed ON/OFF rooms/homes (OFF bulbs stay strictly OFF!).
            on_m = frozenset(m for m in members if bool(all_targets.get(m, {}).get("on", False)))
            off_m = members - on_m
            conn_on = on_m - unreachable_lids
            is_delta_on_only = bool(
                (not power_only_on)
                and target is not None
                and target.get("on", False)
                and conn_on
                and prev_map
                and off_m.isdisjoint(changed_lids)
                and not any(bool(prev_map.get(m, {}).get("on", False)) for m in off_m)
                and all(m in prev_map and bool(prev_map[m].get("on", False)) for m in conn_on)
            )
            if is_delta_on_only:
                any_bri_changed = any(
                    all_targets[m].get("brightness") != prev_map[m].get("brightness")
                    for m in conn_on
                )
                any_col_changed = any(
                    not _same_chromaticity(all_targets[m], prev_map[m])
                    for m in conn_on
                )
                if not any_bri_changed and not any_col_changed:
                    any_bri_changed = True
                payload = build_clip_v2_grouped_light_payload(
                    target,
                    duration_ms=dur_ms,
                    supports_color=any_col,
                    supports_ct=any_ct,
                    supports_dimming=any_dim,
                    power_only_on=False,
                    send_on_dynamics=False,
                    send_off_dynamics=False,
                    omit_on=True,
                    include_dimming=any_bri_changed,
                    include_color=any_col_changed,
                )
            else:
                payload = build_clip_v2_grouped_light_payload(
                    target,
                    duration_ms=dur_ms,
                    supports_color=any_col,
                    supports_ct=any_ct,
                    supports_dimming=any_dim,
                    power_only_on=power_only_on,
                    send_on_dynamics=power_only_on,
                    send_off_dynamics=use_off_dyn,
                )
            last_err = ""
            for attempt in range(3):
                if _should_abort(attempt):
                    return (False, covered_lids, "")
                try:
                    t_put0 = time.monotonic()
                    resp = cur_client.put(
                        f"{base}/clip/v2/resource/grouped_light/{gid}",
                        headers=headers,
                        json=payload,
                    )
                    put_rtt = time.monotonic() - t_put0
                    with batch_lock:
                        group_clusters += _clip_v2_payload_clusters(payload)
                        if put_rtt > max_put_rtt_s:
                            max_put_rtt_s = put_rtt
                    resp.raise_for_status()
                    fatal_json = self._clip_v2_fatal_error(resp)
                    if fatal_json:
                        last_err = f"Group {label} Bridge error: {fatal_json}"
                        if attempt < 1:
                            self.retries_sent += 1
                            logger.warning("Hue grouped_light %s returned CLIP error (%s); retrying", label, fatal_json)
                            if self._sleep_abortable(0.25, abort_check):
                                return (False, covered_lids, "")
                            continue
                        return (False, covered_lids, last_err)
                    with batch_lock:
                        if target is not None:
                            affected = on_m if is_delta_on_only else members
                            for m in affected:
                                if m in covered_lids:
                                    continue
                                if is_delta_on_only:
                                    applied_t = dict(effective_prev.get(m) or {"on": True})
                                    applied_t["on"] = True
                                    if "dimming" in payload and "brightness" in target:
                                        applied_t["brightness"] = target["brightness"]
                                    if "color_temperature" in payload and "mirek" in target:
                                        applied_t["mirek"] = target["mirek"]
                                        applied_t.pop("xy", None)
                                    elif "color" in payload and "xy" in target:
                                        applied_t["xy"] = target["xy"]
                                        applied_t.pop("mirek", None)
                                    effective_prev[m] = applied_t
                                    if group_applied_out is not None:
                                        group_applied_out[m] = applied_t
                                else:
                                    effective_prev[m] = target
                                    if group_applied_out is not None:
                                        group_applied_out[m] = target
                        if use_off_dyn:
                            cleared_lit_lids.update(covered_lids)
                        if group_confirm_out is not None and not is_delta_on_only:
                            # Build a safe, idempotent confirmation payload (no-op on bulbs already in target state)
                            if power_only_on:
                                confirm_payload: Dict[str, Any] = {"on": {"on": True}}
                            elif target is not None and not target.get("on", False):
                                confirm_payload = (
                                    {"on": {"on": False}, "dynamics": {"duration": 0}}
                                    if (use_off_dyn and dur_ms == 0)
                                    else {"on": {"on": False}}
                                )
                            elif target is not None:
                                confirm_payload = build_clip_v2_grouped_light_payload(
                                    target,
                                    duration_ms=min(200, max(0, dur_ms)),
                                    supports_color=any_col,
                                    supports_ct=any_ct,
                                    supports_dimming=any_dim,
                                    power_only_on=False,
                                    send_on_dynamics=False,
                                    send_off_dynamics=False,
                                )
                            else:
                                confirm_payload = dict(payload)
                            group_confirm_out.append((gid, confirm_payload, covered_lids, label, dur_ms))
                    return (True, covered_lids, "")
                except httpx.HTTPStatusError as exc:
                    code = exc.response.status_code
                    last_err = f"Group {label} HTTP {code}"
                    if code in (429, 500, 502, 503, 504) and attempt < 2:
                        self.retries_sent += 1
                        backoff = 0.35 * (attempt + 1)
                        logger.warning(
                            "Hue grouped_light PUT %s HTTP %d (attempt %d/3); retrying in %.2fs",
                            label,
                            code,
                            attempt + 1,
                            backoff,
                        )
                        if self._sleep_abortable(backoff, abort_check):
                            return (False, covered_lids, "")
                        continue
                    logger.warning(
                        "Hue grouped_light PUT failed for %s (%s) HTTP %d; falling back to per-light unicast",
                        label,
                        gid,
                        code,
                    )
                    return (False, covered_lids, last_err)
                except httpx.TransportError as exc:
                    last_err = f"Group {label} network error: {exc}"
                    if attempt < 2:
                        self.retries_sent += 1
                        logger.warning(
                            "Hue grouped_light PUT %s transport error (%s); reconnecting & retrying",
                            label,
                            exc,
                        )
                        if allow_reconnect and reconnect_fn is not None:
                            cur_client = reconnect_fn()
                        if attempt > 0 and self._sleep_abortable(0.20, abort_check):
                            return (False, covered_lids, "")
                        continue
                    return (False, covered_lids, last_err)
            return (False, covered_lids, last_err)

        def _do_light_put(lid: str, allow_reconnect: bool = True) -> Tuple[bool, str, str]:
            nonlocal cur_client, light_clusters, max_put_rtt_s
            if _should_abort(0):
                return (False, lid, "")
            target = all_targets[lid]
            min_m, max_m, has_col, has_ct, has_dim = caps_map.get(
                lid, (153, 500, True, True, True)
            )
            use_off_dyn = bool((not target.get("on", False)) and (lid in off_dyn))
            with batch_lock:
                prev_for_lid = effective_prev.get(lid)
            payload = build_clip_v2_light_payload(
                target,
                duration_ms=durations_by_lid.get(lid, 100),
                min_m=min_m,
                max_m=max_m,
                supports_color=has_col,
                supports_ct=has_ct,
                supports_dimming=has_dim,
                send_off_dynamics=use_off_dyn,
                prev_target=prev_for_lid,
            )
            last_err = ""
            for attempt in range(3):
                if _should_abort(attempt):
                    return (False, lid, "")
                try:
                    t_put0 = time.monotonic()
                    resp = cur_client.put(
                        f"{base}/clip/v2/resource/light/{lid}",
                        headers=headers,
                        json=payload,
                    )
                    put_rtt = time.monotonic() - t_put0
                    with batch_lock:
                        light_clusters += _clip_v2_payload_clusters(payload)
                        if put_rtt > max_put_rtt_s:
                            max_put_rtt_s = put_rtt
                    resp.raise_for_status()
                    if resp.status_code == 200:
                        fatal_json = self._clip_v2_fatal_error(resp)
                        if fatal_json and attempt < 1:
                            self.retries_sent += 1
                            if self._sleep_abortable(0.20, abort_check):
                                return (False, lid, "")
                            continue
                        with self._topo_lock:
                            self._runtime_unreachable.pop(lid, None)
                            self._last_unreach_retry_mono.pop(lid, None)
                            self._unconfirmed_unreachable.pop(lid, None)
                            if lid in self._bridge_unreachable:
                                self._bridge_unreachable = self._bridge_unreachable - {lid}
                        if lid in unreachable_lids:
                            with batch_lock:
                                recovered_lids.add(lid)
                    elif resp.status_code == 207:
                        # Log the Bridge's 207 notice and only enter the 60s cooldown when it
                        # actually indicates a Zigbee connectivity/reachability issue.
                        desc_parts: List[str] = []
                        is_unreach_207 = False
                        try:
                            b207 = resp.json()
                            if isinstance(b207, dict):
                                for item in b207.get("errors") or []:
                                    d_txt = str((item or {}).get("description", "") if isinstance(item, dict) else item).strip()
                                    if d_txt:
                                        desc_parts.append(d_txt)
                                        low = d_txt.lower()
                                        if any(tok in low for tok in ("unreachable", "communication issues", "might not be", "may not have")):
                                            is_unreach_207 = True
                        except Exception:
                            is_unreach_207 = True
                        if not desc_parts:
                            is_unreach_207 = True
                        logger.warning(
                            "Hue light %s returned HTTP 207 (%s)%s",
                            lid[:8],
                            "; ".join(desc_parts) if desc_parts else "no details",
                            "; throttling background retries for 60s" if is_unreach_207 else "",
                        )
                        if is_unreach_207:
                            now_207 = time.monotonic()
                            with self._topo_lock:
                                self._runtime_unreachable[lid] = now_207 + 60.0
                                self._last_unreach_retry_mono[lid] = now_207
                                self._unconfirmed_unreachable[lid] = now_207 + 60.0
                    if use_off_dyn:
                        with batch_lock:
                            cleared_lit_lids.add(lid)
                    return (True, lid, "")
                except httpx.HTTPStatusError as exc:
                    code = exc.response.status_code
                    last_err = f"Light {lid[:8]} HTTP {code}"
                    if code in (429, 500, 502, 503, 504) and attempt < 2:
                        self.retries_sent += 1
                        if self._sleep_abortable(0.25 * (attempt + 1), abort_check):
                            return (False, lid, "")
                        continue
                    logger.warning("Hue native PUT failed for light %s: %s", lid, exc)
                    return (False, lid, last_err)
                except httpx.TransportError as exc:
                    last_err = f"Light {lid[:8]} network error: {exc}"
                    if attempt < 2:
                        self.retries_sent += 1
                        if allow_reconnect and reconnect_fn is not None:
                            cur_client = reconnect_fn()
                        if attempt > 0 and self._sleep_abortable(0.20, abort_check):
                            return (False, lid, "")
                        continue
                    return (False, lid, last_err)
            return (False, lid, last_err)

        def _record_group_result(ok: bool, covered: frozenset[str], err: str) -> None:
            nonlocal native_calls, group_calls, any_err
            if ok:
                succeeded.update(covered)
                native_calls += 1
                group_calls += 1
                unreach_in_group = covered & unreachable_lids
                if unreach_in_group:
                    now_g = time.monotonic()
                    with self._topo_lock:
                        for ulid in unreach_in_group:
                            self._unconfirmed_unreachable[ulid] = max(
                                self._unconfirmed_unreachable.get(ulid, 0.0), now_g + 60.0
                            )
            else:
                # Always fall back to acknowledged per-light unicast on persistent group failure
                # (including persistent 429) so an OFF/ON toggle is NEVER silently dropped!
                if not (abort_check and abort_check()):
                    fallback_lids.update(covered)
                if err:
                    any_err = err

        # 1. Fire disjoint grouped_light multicasts AND strictly non-overlapping connected
        # individual lights concurrently (capped at 3 workers over the persistent keep-alive
        # TLS pool, within Hue Bridge BSB002's TLS limit) so partial-room group toggles fire
        # together instead of daisy-chaining ~120 ms per bulb! Minority-outlier trims inside
        # a grouped_light's member set remain in Step 2 so they apply strictly AFTER the groupcast.
        all_group_members = (
            set().union(*(group_members_by_gid.get(op[0], op[1]) for op in group_ops))
            if group_ops
            else set()
        )
        indep_conn = sorted(
            lid for lid in individual_lids
            if lid not in unreachable_lids and lid not in all_group_members
        )
        attempted_indep: set[str] = set()
        initial_tasks: List[Tuple[str, Any]] = (
            [("group", op) for op in group_ops] + [("light", lid) for lid in indep_conn]
        )
        if len(initial_tasks) == 1 and not _should_abort(0):
            kind, item = initial_tasks[0]
            if kind == "group":
                _record_group_result(*_do_group_put(item, allow_reconnect=True))
            else:
                attempted_indep.add(item)
                ok, lid, err = _do_light_put(item, allow_reconnect=True)
                if ok:
                    succeeded.add(lid)
                    native_calls += 1
                elif err:
                    any_err = err
        elif len(initial_tasks) >= 2 and not _should_abort(0):
            def _run_initial(task: Tuple[str, Any]) -> Tuple[str, bool, Any, str]:
                kind, item = task
                if kind == "group":
                    ok, covered, err = _do_group_put(item, allow_reconnect=False)
                    return ("group", ok, covered, err)
                ok, lid, err = _do_light_put(item, allow_reconnect=False)
                return ("light", ok, lid, err)

            with concurrent.futures.ThreadPoolExecutor(max_workers=min(3, len(initial_tasks))) as pool:
                futures = [pool.submit(_run_initial, t) for t in initial_tasks]
                for fut in concurrent.futures.as_completed(futures):
                    kind, ok, res_id, err = fut.result()
                    if kind == "group":
                        _record_group_result(ok, res_id, err)
                    else:
                        attempted_indep.add(res_id)
                        if ok:
                            succeeded.add(res_id)
                            native_calls += 1
                        elif err:
                            any_err = err

        # 2. Dispatch remaining / outlier-trim / fallback individual lights (connected bulbs FIRST;
        # skip known-unreachable/207 offline bulbs during rapid drags or within 60s cooldown so
        # unplugged desk lamps NEVER stall live Hue toggles or clog the Bridge Zigbee queue!)
        indiv_list = sorted(
            (set(individual_lids) | fallback_lids) - succeeded - attempted_indep,
            key=lambda lid: (lid in unreachable_lids, lid),
        )
        if indiv_list and not _should_abort(0):
            conn_indiv = [lid for lid in indiv_list if lid not in unreachable_lids]
            unreach_indiv: List[str] = []
            if not defer_unreachable:
                for lid in indiv_list:
                    if lid not in unreachable_lids:
                        continue
                    # Explicit targeted toggles (e.g. clicking a single bulb or small group)
                    # always bypass the 60s cooldown so a transient HTTP 207 never locks the user out.
                    if lid in forced_lid_set:
                        with self._topo_lock:
                            self._last_unreach_retry_mono[lid] = now_m
                        unreach_indiv.append(lid)
                        continue
                    with self._topo_lock:
                        last_try = self._last_unreach_retry_mono.get(lid, 0.0)
                    if (now_m - last_try) < 60.0:
                        with self._topo_lock:
                            self._unconfirmed_unreachable[lid] = max(
                                self._unconfirmed_unreachable.get(lid, 0.0), last_try + 60.0
                            )
                        succeeded.add(lid)
                    else:
                        with self._topo_lock:
                            self._last_unreach_retry_mono[lid] = now_m
                        unreach_indiv.append(lid)

            for batch in (conn_indiv, unreach_indiv):
                if not batch or _should_abort(0):
                    continue
                if len(batch) == 1:
                    ok, lid, err = _do_light_put(batch[0], allow_reconnect=True)
                    if ok:
                        succeeded.add(lid)
                        native_calls += 1
                    elif err:
                        any_err = err
                else:
                    # Cap concurrency at 3 to stay comfortably within Hue Bridge BSB002's TLS limits
                    with concurrent.futures.ThreadPoolExecutor(max_workers=min(3, len(batch))) as pool:
                        futures = [pool.submit(_do_light_put, lid, False) for lid in batch]
                        for fut in concurrent.futures.as_completed(futures):
                            ok, lid, err = fut.result()
                            if ok:
                                succeeded.add(lid)
                                native_calls += 1
                            elif err:
                                any_err = err

        if native_calls:
            self.native_updates_sent += native_calls
        if group_calls:
            self.grouped_updates_sent += group_calls
        if metrics_out is not None:
            metrics_out["group_clusters"] = float(group_clusters)
            metrics_out["light_clusters"] = float(light_clusters)
            metrics_out["max_put_rtt_s"] = float(max_put_rtt_s)

        if succeeded or cleared_lit_lids:
            with self._lock:
                for lid in cleared_lit_lids:
                    self._last_lit_by_lid.pop(lid, None)
                for lid in succeeded:
                    if lid in unreachable_lids and lid not in recovered_lids:
                        continue
                    t = all_targets.get(lid)
                    if t and t.get("on", False):
                        self._last_lit_by_lid[lid] = _lit_appearance(t)

        return (succeeded, any_err)

    @staticmethod
    def _calc_power_transition_ms(
        prev_on: Optional[bool],
        new_on: bool,
        on_ms: int,
        off_ms: int,
        turn_on_lead_ms: int,
        fallback_dur_ms: int,
        came_from_dtls: bool = False,
    ) -> Tuple[int, bool]:
        """Compute Hue CLIP v2 dynamics duration (ms) and whether OFF should send custom dynamics.

        Philips Hue Zigbee bulbs add ~150 ms of cold-start ignition / logarithmic ramp overhead
        beyond the nominal `dynamics.duration`, so subtracting that overhead lets Hue match the
        LED strips' actual optical ramp completion time across Instant, Snappy, Match, and Cinema.
        """
        if not new_on:
            if came_from_dtls or prev_on is True:
                # Native Hue plain `on: false` (~700-800ms visual fade-out) preserves each bulb's
                # hardware brightness so the next ON stays a single Home/Room multicast. Use it
                # across the 250..900ms Snappy/Match band; outside that band send explicit dynamics.
                if off_ms < 250 or off_ms > 900:
                    return (max(0, off_ms - 140) if off_ms > 0 else 0, True)
                return (off_ms, False)
            return (fallback_dur_ms, False)
        if prev_on is False or came_from_dtls:
            # Subtract ~150 ms Hue hardware wake/easing overhead so Hue finishes brightening
            # right alongside the LED strips; negative `turn_on_lead_ms` stretches Hue slower.
            base_on = max(0, on_ms - 150) if on_ms > 0 else 0
            if turn_on_lead_ms < 0:
                return (max(0, base_on - turn_on_lead_ms), False)
            return (base_on, False)
        return (fallback_dur_ms, False)

    def _invalidate_bridge_topology_cache(self) -> None:
        with self._topo_lock:
            self._bridge_topo_key = ("", "")
            self._bridge_caps = {}
            self._bridge_groups = []
            self._bridge_unreachable = frozenset()
            self._lid_to_owner = {}
            self._runtime_unreachable.clear()

    def _collect_extra_native_changes(
        self,
        extra_channels: List[HueChannelConfig],
        extra_targets: Dict[int, Dict[str, Any]],
        extra_tr_map: Dict[int, Tuple[int, int]],
        lead_ms: int,
        fallback_duration_ms: int,
        caps_map: Dict[str, Tuple[int, int, bool, bool, bool]],
        all_targets: Dict[str, Dict[str, Any]],
        changed_lids: set[str],
        durations_by_lid: Dict[str, int],
        off_dynamics_lids: set[str],
        only_ch_ids: Optional[set[int]] = None,
        claimed_lids: Optional[set[str]] = None,
        force_ch_ids: Optional[set[int]] = None,
        force_all: bool = False,
    ) -> Dict[int, str]:
        """Merge extra non-Entertainment Hue targets & transition durations into a CLIP v2 batch."""
        ch_by_id = {c.channel_id: c for c in extra_channels if c.light_id}
        extra_ch_lid: Dict[int, str] = {}
        skip_lids = claimed_lids or set()
        forced_set = force_ch_ids or set()
        for ch_id, target in sorted(extra_targets.items()):
            ch = ch_by_id.get(ch_id)
            if ch is None or not ch.light_id or ch.light_id in skip_lids:
                continue
            lid = ch.light_id
            if lid not in caps_map:
                caps_map[lid] = (
                    153,
                    500,
                    bool(ch.supports_color),
                    bool(ch.supports_ct),
                    bool(ch.supports_dimming),
                )
            all_targets[lid] = target
            extra_ch_lid[ch_id] = lid
            is_forced = force_all or (ch_id in forced_set)
            if not is_forced and only_ch_ids is not None and ch_id not in only_ch_ids:
                continue
            prev = self._last_applied_extra.get(ch_id)
            if not is_forced and prev == target:
                continue
            new_on = bool(target.get("on", False))
            if prev is None:
                prev_on: Optional[bool] = None
            elif is_forced and prev == target:
                prev_on = not new_on
            else:
                prev_on = bool(prev.get("on", False))
            on_ms, off_ms = extra_tr_map.get(ch_id, (650, 800))
            ch_dur_ms, use_off_dyn = self._calc_power_transition_ms(
                prev_on, new_on, on_ms, off_ms, lead_ms, fallback_duration_ms, came_from_dtls=False
            )
            changed_lids.add(lid)
            durations_by_lid[lid] = ch_dur_ms
            if use_off_dyn:
                off_dynamics_lids.add(lid)
        return extra_ch_lid

    def _sync_unified_native(
        self,
        cfg: HueConfig,
        ent_targets: Dict[int, Dict[str, Any]],
        extra_channels: List[HueChannelConfig],
        extra_targets: Dict[int, Dict[str, Any]],
        extra_only_ch_ids: Optional[set[int]] = None,
        duration_ms: int = 100,
        extra_duration_ms: int = 100,
        came_from_dtls: bool = False,
        defer_unreachable: bool = False,
        force_all: bool = False,
        force_ch_ids: Optional[set[int]] = None,
        any_power_changed: bool = False,
        allow_first_op: bool = False,
        urgent_seq: Optional[int] = None,
    ) -> bool:
        """Push Entertainment + Extra static Hue states together via unified `grouped_light` multicast.

        Merging all managed Hue lights into a single target map allows whole-home (`bridge_home`)
        and whole-room (`room`) toggles to fire ONE Zigbee broadcast frame across all bulbs!
        """
        try:
            client = self._get_http()
            mapping = self._resolve_channel_lights(cfg)
            try:
                caps_map, bridge_groups = self._resolve_bridge_topology(cfg, client)
            except Exception as exc:
                logger.warning("Hue topology lookup fallback: %s", exc)
                caps_map, bridge_groups = {}, []

            with self._lock:
                ent_tr_map = dict(self._ent_transitions)
                extra_tr_map = dict(self._extra_transitions)
                lead_ms = int(self._turn_on_lead_ms)

            all_targets: Dict[str, Dict[str, Any]] = {}
            changed_lids: set[str] = set()
            durations_by_lid: Dict[str, int] = {}
            off_dynamics_lids: set[str] = set()
            ent_ch_lids: Dict[int, List[str]] = {}
            extra_ch_lid: Dict[int, str] = {}
            claimed_lids: set[str] = set()
            forced_set = force_ch_ids or set()
            power_changed_in_batch = bool(any_power_changed or force_all or forced_set)

            # 1. Entertainment Area bulbs
            for ch_id, target in sorted(ent_targets.items()):
                lights = mapping.get(ch_id)
                if not lights:
                    continue
                prev = self._last_applied_native.get(ch_id)
                is_forced = force_all or (ch_id in forced_set)
                changed = is_forced or (prev != target)
                new_on = bool(target.get("on", False))
                if prev is None:
                    prev_on: Optional[bool] = None
                elif is_forced and prev == target:
                    prev_on = not new_on
                else:
                    prev_on = bool(prev.get("on", False))
                if prev_on is not None and prev_on != new_on:
                    power_changed_in_batch = True
                on_ms, off_ms = ent_tr_map.get(ch_id, (650, 800))
                ch_dur_ms, use_off_dyn = self._calc_power_transition_ms(
                    prev_on, new_on, on_ms, off_ms, lead_ms, duration_ms, came_from_dtls=came_from_dtls
                )

                lids_for_ch: List[str] = []
                for lid, min_m, max_m, has_col, has_ct, has_dim in lights:
                    if lid not in caps_map:
                        caps_map[lid] = (min_m, max_m, has_col, has_ct, has_dim)
                    all_targets[lid] = target
                    claimed_lids.add(lid)
                    lids_for_ch.append(lid)
                    if changed:
                        changed_lids.add(lid)
                        durations_by_lid[lid] = ch_dur_ms
                        if use_off_dyn:
                            off_dynamics_lids.add(lid)
                if lids_for_ch:
                    ent_ch_lids[ch_id] = lids_for_ch

            # If returning from DTLS streaming, Bridge bulbs may hold arbitrary show colors/brightnesses,
            # so clear cached lit appearances for Entertainment bulbs (Pass 1 full-target still fires!).
            if came_from_dtls and claimed_lids:
                with self._lock:
                    for lid in claimed_lids:
                        self._last_lit_by_lid.pop(lid, None)

            # 2. Extra non-Entertainment Hue bulbs (merged into the same multicast batch!)
            extra_ch_lid = self._collect_extra_native_changes(
                extra_channels=extra_channels,
                extra_targets=extra_targets,
                extra_tr_map=extra_tr_map,
                lead_ms=lead_ms,
                fallback_duration_ms=extra_duration_ms,
                caps_map=caps_map,
                all_targets=all_targets,
                changed_lids=changed_lids,
                durations_by_lid=durations_by_lid,
                off_dynamics_lids=off_dynamics_lids,
                only_ch_ids=extra_only_ch_ids,
                claimed_lids=claimed_lids,
                force_ch_ids=forced_set,
                force_all=force_all,
            )

            now_sync = time.monotonic()
            with self._topo_lock:
                sync_unreach = self._bridge_unreachable | {
                    ulid for ulid, exp in self._runtime_unreachable.items() if now_sync < exp
                }
            for ch_id, lid in extra_ch_lid.items():
                if lid not in changed_lids:
                    continue
                if lid in sync_unreach and not force_all and ch_id not in forced_set:
                    continue
                prev_ext = self._last_applied_extra.get(ch_id)
                if prev_ext is None or bool(prev_ext.get("on", False)) != bool(extra_targets[ch_id].get("on", False)):
                    power_changed_in_batch = True

            def _abort_to_ent() -> bool:
                if self._stop.is_set():
                    return True
                with self._lock:
                    return self._desired_mode == "entertainment"

            if urgent_seq is None:
                with self._lock:
                    start_urgent_seq = self._urgent_commit_seq
            else:
                start_urgent_seq = int(urgent_seq)

            def _abort_hard() -> bool:
                if self._stop.is_set():
                    return True
                with self._lock:
                    if (
                        self._desired_mode == "entertainment"
                        or self._force_resync_all
                        or bool(self._force_resync_chs)
                        or self._urgent_commit_seq != start_urgent_seq
                    ):
                        return True
                    if self._native_targets != ent_targets:
                        cur_ent = self._native_targets
                        if cur_ent.keys() != ent_targets.keys():
                            return True
                        for k, v in ent_targets.items():
                            if bool(cur_ent[k].get("on", False)) != bool(v.get("on", False)):
                                return True
                    if self._extra_targets != extra_targets:
                        cur_ext = self._extra_targets
                        if cur_ext.keys() != extra_targets.keys():
                            return True
                        for k, v in extra_targets.items():
                            if bool(cur_ext[k].get("on", False)) != bool(v.get("on", False)):
                                return True
                    return False

            def _abort_batch() -> bool:
                if self._stop.is_set():
                    return True
                with self._lock:
                    return (
                        self._desired_mode == "entertainment"
                        or self._urgent_commit_seq != start_urgent_seq
                        or self._native_targets != ent_targets
                        or self._extra_targets != extra_targets
                    )

            def _reconnect_http() -> httpx.Client:
                self._close_http()
                return self._get_http()

            base = f"https://{cfg.bridge_ip}"
            headers = {"hue-application-key": cfg.username}
            # Build prior confirmed-ON state map per light_id so live slider drags emit single-cluster
            # delta payloads (e.g. `dimming` only or `color_temperature` only) instead of 3 Zigbee frames!
            prev_targets_by_lid: Dict[str, Dict[str, Any]] = {}
            if not came_from_dtls and not force_all:
                for ch_id, lids in ent_ch_lids.items():
                    if ch_id in forced_set:
                        continue
                    prev_t = self._last_applied_native.get(ch_id)
                    if prev_t is not None and prev_t.get("on", False):
                        for lid in lids:
                            prev_targets_by_lid[lid] = prev_t
                for ch_id, lid in extra_ch_lid.items():
                    if ch_id in forced_set or lid in prev_targets_by_lid:
                        continue
                    prev_t = self._last_applied_extra.get(ch_id)
                    if prev_t is not None and prev_t.get("on", False):
                        prev_targets_by_lid[lid] = prev_t

            group_applied: Dict[str, Dict[str, Any]] = {}
            group_confirm_raw: List[Tuple[str, Dict[str, Any], frozenset[str], str, int]] = []
            sent_before = self.native_updates_sent
            retries_before = self.retries_sent
            sync_start_mono = time.monotonic()
            batch_metrics: Dict[str, float] = {}
            explicit_force_lids: set[str] = set()
            if not force_all and forced_set:
                for ch_id in forced_set:
                    if ch_id in ent_ch_lids:
                        explicit_force_lids.update(ent_ch_lids[ch_id])
                    if ch_id in extra_ch_lid:
                        explicit_force_lids.add(extra_ch_lid[ch_id])
                if len(explicit_force_lids) > 4:
                    explicit_force_lids.clear()

            succeeded, any_err = self._execute_grouped_clip_v2_batch(
                client=client,
                base=base,
                headers=headers,
                all_targets=all_targets,
                changed_lids=changed_lids,
                durations_by_lid=durations_by_lid,
                caps_map=caps_map,
                bridge_groups=bridge_groups,
                abort_check=_abort_batch,
                off_dynamics_lids=off_dynamics_lids,
                defer_unreachable=defer_unreachable,
                group_applied_out=group_applied,
                group_confirm_out=group_confirm_raw,
                reconnect_fn=_reconnect_http,
                prev_targets_by_lid=prev_targets_by_lid,
                hard_abort_check=_abort_hard,
                allow_first_op=allow_first_op,
                complete_committed_batch=(not power_changed_in_batch),
                metrics_out=batch_metrics,
                force_lids=explicit_force_lids or None,
            )
            sent_now = self.native_updates_sent - sent_before

            if _abort_to_ent():
                return False

            for ch_id, lids in ent_ch_lids.items():
                if all((lid in succeeded) or (lid not in changed_lids) for lid in lids):
                    self._last_applied_native[ch_id] = dict(ent_targets[ch_id])
                elif lids and all(lid in group_applied for lid in lids if lid in changed_lids and lid not in succeeded):
                    first_ga = next((group_applied[lid] for lid in lids if lid in group_applied), None)
                    if first_ga is not None:
                        self._last_applied_native[ch_id] = dict(first_ga)

            for ch_id, lid in extra_ch_lid.items():
                if (lid in succeeded) or (lid not in changed_lids):
                    if force_all or (ch_id in forced_set) or extra_only_ch_ids is None or ch_id in extra_only_ch_ids:
                        self._last_applied_extra[ch_id] = dict(extra_targets[ch_id])
                elif lid in group_applied:
                    # Outlier bulb was turned ON by the Home/Room groupcast before its brightness
                    # trim was aborted by a superseding toggle: record true Bridge state!
                    self._last_applied_extra[ch_id] = dict(group_applied[lid])

            now_m = time.monotonic()
            self.connected = True
            self.mode = "native_idle"
            self.last_error = any_err
            # Charge the Zigbee pacer using completion time (`now_m`) and actual transmitted
            # ZCL cluster counts + peak PUT RTT so stalled Bridge responses never erase cooldown!
            if sent_now > 0 or batch_metrics.get("group_clusters", 0.0) > 0 or batch_metrics.get("light_clusters", 0.0) > 0 or not changed_lids:
                if batch_metrics:
                    self._pacer.record_batch(
                        now_m,
                        group_clusters=int(batch_metrics.get("group_clusters", 0)),
                        light_clusters=int(batch_metrics.get("light_clusters", 0)),
                        max_put_rtt_s=float(batch_metrics.get("max_put_rtt_s", 0.0)),
                        had_retry=(self.retries_sent > retries_before),
                    )
                self._last_native_sync_mono = now_m
                self._last_http_keepalive_mono = now_m
                if extra_channels:
                    self.extra_connected = True
                    self.extra_last_error = any_err
                    self._last_extra_sync_mono = now_m
            elif extra_channels:
                self.extra_connected = True
                self.extra_last_error = any_err

            # Schedule automatic post-power-toggle Zigbee confirmation re-assert + closed-loop verify
            # (catches unacknowledged Zigbee groupcast RF drops & <1s Bridge groupcast rate-limit drops!)
            if power_changed_in_batch and changed_lids and not _abort_batch():
                max_fade_ms = max((durations_by_lid.get(lid, 0) for lid in changed_lids), default=0)
                if group_confirm_raw:
                    # Strictly > 1.0 Hz Bridge groupcast limiter AND after any active fade completes
                    confirm_delay = max(1.15, (max_fade_ms / 1000.0) + 0.35)
                    confirm_ops = [
                        (gid, payload, covered, label)
                        for gid, payload, covered, label, _dur in group_confirm_raw
                    ]
                    self._pending_group_confirm = (
                        now_m + confirm_delay,
                        confirm_ops,
                        dict(ent_targets),
                        dict(extra_targets),
                    )
                    self._pending_state_verify = (
                        now_m + confirm_delay + 1.25,
                        2,
                        dict(ent_targets),
                        dict(extra_targets),
                    )
                else:
                    self._pending_group_confirm = None
                    self._pending_state_verify = (
                        now_m + max(1.40, (max_fade_ms / 1000.0) + 0.45),
                        2,
                        dict(ent_targets),
                        dict(extra_targets),
                    )
            return True
        except Exception as exc:
            self.last_error = f"Native CLIP v2 sync failed: {exc}"
            logger.warning("Hue native idle sync failed: %s", exc)
            self._close_http()
            self._channel_lights_key = ("", "")
            self._channel_lights = {}
            self._invalidate_bridge_topology_cache()
            return False

    def _handoff_pending_extra_verify(self) -> None:
        """Transfer pending extra-light confirm/verify from unified native_idle to `_extra_run_loop`.

        When a show starts with a short pre-show fade (e.g. 800 ms), `_run_loop` switches into
        DTLS Entertainment *before* the 1.15 s groupcast confirm and 2.40 s verify timers fire.
        Passing `ops=None` forces `_extra_run_loop` to re-plan strictly extra-only Bridge groups
        (never `Home`/`Living Room`, which contain Entertainment bulbs) so any extra bulb that
        dropped the unacknowledged show-start OFF groupcast is still re-asserted and repaired.
        """
        pgc = self._pending_group_confirm
        psv = self._pending_state_verify
        if pgc is None and psv is None:
            return
        handed = False
        with self._lock:
            if pgc is not None and pgc[3]:
                self._pending_extra_group_confirm = (pgc[0], None, dict(pgc[3]))
                handed = True
            if psv is not None and psv[3]:
                self._pending_extra_state_verify = (psv[0], max(2, int(psv[1])), dict(psv[3]))
                handed = True
        if handed:
            self._extra_wake.set()

    def _build_extra_confirm_plan(
        self,
        cfg: HueConfig,
        extra_chs: List[HueChannelConfig],
        extra_snap: Dict[int, Dict[str, Any]],
        client: httpx.Client,
    ) -> Tuple[
        List[Tuple[str, Dict[str, Any], frozenset[str], str]],
        List[Tuple[str, Dict[str, Any]]],
    ]:
        """Plan strictly extra-only idempotent groupcast + ungrouped unicast confirm payloads."""
        try:
            _, bridge_groups = self._resolve_bridge_topology(cfg, client)
        except Exception:
            bridge_groups = []
        all_targets: Dict[str, Dict[str, Any]] = {}
        for ch in extra_chs:
            if ch.light_id and ch.channel_id in extra_snap:
                all_targets[ch.light_id] = extra_snap[ch.channel_id]
        if not all_targets:
            return ([], [])
        now_m = time.monotonic()
        with self._topo_lock:
            unreach = self._bridge_unreachable | {
                lid for lid, exp in self._runtime_unreachable.items() if now_m < exp
            }
        # Only extra light IDs are in `all_targets`, so `plan_hue_grouped_sync` automatically
        # rejects `Home` and any Room/Zone containing Entertainment bulbs.
        group_ops, indiv_lids = plan_hue_grouped_sync(
            all_targets=all_targets,
            changed_lids=set(all_targets.keys()),
            durations_by_lid={lid: 0 for lid in all_targets},
            bridge_groups=bridge_groups,
            unreachable_lids=unreach,
        )
        confirm_ops: List[Tuple[str, Dict[str, Any], frozenset[str], str]] = []
        for gid, covered, target, _dur, power_only_on, label in group_ops:
            if power_only_on:
                confirm_ops.append((gid, {"on": {"on": True}}, covered, label))
            elif target is not None:
                confirm_ops.append((gid, {"on": {"on": bool(target.get("on", False))}}, covered, label))
        indiv_ops: List[Tuple[str, Dict[str, Any]]] = [
            (lid, {"on": {"on": bool(all_targets[lid].get("on", False))}})
            for lid in indiv_lids
            if lid not in unreach
        ]
        return (confirm_ops, indiv_ops)

    def _run_group_confirm_reassert(
        self,
        cfg: HueConfig,
        confirm_ops: List[Tuple[str, Dict[str, Any], frozenset[str], str]],
        abort_check=None,
        client: Optional[httpx.Client] = None,
        reconnect_fn=None,
        indiv_ops: Optional[List[Tuple[str, Dict[str, Any]]]] = None,
        inter_group_gap_s: float = 0.0,
    ) -> None:
        """Re-send idempotent `grouped_light` power command outside the 1 Hz Bridge cooldown.

        Completely invisible on bulbs that already transitioned; cleanly turns off/on any
        bulb whose first unacknowledged Zigbee groupcast was dropped or RF-collided!
        """
        if (not confirm_ops and not indiv_ops) or (abort_check and abort_check()):
            return
        try:
            owns_main_client = client is None
            if client is None:
                client = self._get_http()
            if reconnect_fn is None:
                def reconnect_fn() -> httpx.Client:
                    self._close_http()
                    return self._get_http()
            base = f"https://{cfg.bridge_ip}"
            headers = {"hue-application-key": cfg.username}
            for idx, (gid, payload, _covered, label) in enumerate(confirm_ops):
                if abort_check and abort_check():
                    return
                if idx > 0 and inter_group_gap_s > 0.0:
                    if self._sleep_abortable(inter_group_gap_s, abort_check):
                        return
                try:
                    resp = client.put(
                        f"{base}/clip/v2/resource/grouped_light/{gid}",
                        headers=headers,
                        json=payload,
                    )
                    resp.raise_for_status()
                    self.power_confirms_sent += 1
                    if owns_main_client:
                        self._last_http_keepalive_mono = time.monotonic()
                except httpx.TransportError:
                    client = reconnect_fn()
                    if abort_check and abort_check():
                        return
                    resp = client.put(
                        f"{base}/clip/v2/resource/grouped_light/{gid}",
                        headers=headers,
                        json=payload,
                    )
                    resp.raise_for_status()
                    self.power_confirms_sent += 1
                    if owns_main_client:
                        self._last_http_keepalive_mono = time.monotonic()
                except Exception as exc:
                    logger.debug("Hue group confirm re-assert failed for %s: %s", label, exc)
            for lid, payload in (indiv_ops or ()):
                if abort_check and abort_check():
                    return
                try:
                    resp = client.put(
                        f"{base}/clip/v2/resource/light/{lid}",
                        headers=headers,
                        json=payload,
                    )
                    resp.raise_for_status()
                    self.power_confirms_sent += 1
                    if owns_main_client:
                        self._last_http_keepalive_mono = time.monotonic()
                except Exception as exc:
                    logger.debug("Hue light confirm re-assert failed for %s: %s", lid, exc)
        except Exception as exc:
            logger.debug("Hue group confirm re-assert aborted: %s", exc)

    def _verify_and_repair_power_states(
        self,
        cfg: HueConfig,
        ent_targets: Dict[int, Dict[str, Any]],
        extra_channels: List[HueChannelConfig],
        extra_targets: Dict[int, Dict[str, Any]],
        abort_check=None,
        client: Optional[httpx.Client] = None,
    ) -> int:
        """Poll Bridge light states (zero Zigbee traffic) and unicast-repair any connected mismatch.

        Returns the number of mismatched connected bulbs repaired via acknowledged unicast PUT.
        """
        if abort_check and abort_check():
            return 0
        try:
            owns_main_client = client is None
            if client is None:
                client = self._get_http()
            mapping = self._resolve_channel_lights(cfg) if ent_targets else {}
            try:
                caps_map, _ = self._resolve_bridge_topology(cfg, client)
            except Exception:
                caps_map = {}

            base = f"https://{cfg.bridge_ip}"
            headers = {"hue-application-key": cfg.username}
            resp = client.get(f"{base}/clip/v2/resource/light", headers=headers)
            resp.raise_for_status()
            if owns_main_client:
                self._last_http_keepalive_mono = time.monotonic()
            bridge_on_by_lid: Dict[str, bool] = {}
            for item in resp.json().get("data") or []:
                lid = item.get("id")
                if lid:
                    bridge_on_by_lid[lid] = bool((item.get("on") or {}).get("on", False))

            now_m = time.monotonic()
            with self._topo_lock:
                runtime_unreach = {lid for lid, exp in self._runtime_unreachable.items() if now_m < exp}
                unreachable_lids = self._bridge_unreachable | runtime_unreach

            # Build desired light_id -> target map for all managed bulbs
            desired_by_lid: Dict[str, Dict[str, Any]] = {}
            for ch_id, target in ent_targets.items():
                for lid, min_m, max_m, has_col, has_ct, has_dim in mapping.get(ch_id, []):
                    if lid not in caps_map:
                        caps_map[lid] = (min_m, max_m, has_col, has_ct, has_dim)
                    desired_by_lid[lid] = target
            extra_by_id = {c.channel_id: c for c in extra_channels if c.light_id}
            for ch_id, target in extra_targets.items():
                ch = extra_by_id.get(ch_id)
                if ch is not None and ch.light_id and ch.light_id not in desired_by_lid:
                    desired_by_lid[ch.light_id] = target

            mismatched = [
                lid
                for lid, target in desired_by_lid.items()
                if lid in bridge_on_by_lid
                and lid not in unreachable_lids
                and bridge_on_by_lid[lid] != bool(target.get("on", False))
            ]
            if not mismatched:
                return 0

            logger.warning(
                "Hue closed-loop verify detected %d connected bulb(s) out of sync; sending acknowledged unicast retry",
                len(mismatched),
            )
            repaired = 0
            for lid in mismatched:
                if abort_check and abort_check():
                    break
                target = desired_by_lid[lid]
                min_m, max_m, has_col, has_ct, has_dim = caps_map.get(lid, (153, 500, True, True, True))
                payload = build_clip_v2_light_payload(
                    target,
                    duration_ms=200 if target.get("on", False) else 0,
                    min_m=min_m,
                    max_m=max_m,
                    supports_color=has_col,
                    supports_ct=has_ct,
                    supports_dimming=has_dim,
                    send_off_dynamics=False,
                )
                try:
                    r_put = client.put(
                        f"{base}/clip/v2/resource/light/{lid}",
                        headers=headers,
                        json=payload,
                    )
                    r_put.raise_for_status()
                    if r_put.status_code == 207:
                        now_207 = time.monotonic()
                        with self._topo_lock:
                            self._runtime_unreachable[lid] = now_207 + 60.0
                            self._last_unreach_retry_mono[lid] = now_207
                            self._unconfirmed_unreachable[lid] = now_207 + 60.0
                    else:
                        repaired += 1
                        self.retries_sent += 1
                        self.native_updates_sent += 1
                except Exception as exc:
                    logger.warning("Hue unicast repair failed for light %s: %s", lid, exc)
            return repaired
        except Exception as exc:
            logger.debug("Hue closed-loop verify skipped: %s", exc)
            return 0

    def _has_due_unconfirmed_unreachable(self, candidate_lids: Optional[set[str]] = None) -> bool:
        now_m = time.monotonic()
        with self._topo_lock:
            for lid, due_m in self._unconfirmed_unreachable.items():
                if candidate_lids is not None and lid not in candidate_lids:
                    continue
                if now_m >= due_m:
                    return True
        return False

    def _reconcile_recovered_unreachable(
        self,
        cfg: HueConfig,
        client: httpx.Client,
        ent_targets: Dict[int, Dict[str, Any]],
        extra_channels: List[HueChannelConfig],
        extra_targets: Dict[int, Dict[str, Any]],
        abort_check=None,
    ) -> int:
        """Periodically reconcile previously unreachable/207 bulbs after their 60s cooldown expires.

        Uses a single zero-Zigbee `zigbee_connectivity` check when available to skip still-offline
        bulbs without Zigbee traffic, and immediately syncs any bulb that has come back online.
        """
        if abort_check and abort_check():
            return 0
        now_m = time.monotonic()
        with self._topo_lock:
            due_lids = [lid for lid, due_m in self._unconfirmed_unreachable.items() if now_m >= due_m]
            caps_map = dict(self._bridge_caps)
            lid_to_owner = dict(self._lid_to_owner)
        if not due_lids:
            return 0

        # Map desired targets & channel IDs for all managed bulbs
        desired_by_lid: Dict[str, Tuple[str, int, Dict[str, Any]]] = {}
        if ent_targets:
            try:
                mapping = self._resolve_channel_lights(cfg)
            except Exception:
                mapping = {}
            for ch_id, target in ent_targets.items():
                for lid, min_m, max_m, has_col, has_ct, has_dim in mapping.get(ch_id, []):
                    if lid not in caps_map:
                        caps_map[lid] = (min_m, max_m, has_col, has_ct, has_dim)
                    desired_by_lid[lid] = ("ent", ch_id, target)

        extra_by_id = {c.channel_id: c for c in extra_channels if c.light_id}
        for ch_id, target in extra_targets.items():
            ch = extra_by_id.get(ch_id)
            if ch is not None and ch.light_id and ch.light_id not in desired_by_lid:
                desired_by_lid[ch.light_id] = ("extra", ch_id, target)

        active_due = [lid for lid in due_lids if lid in desired_by_lid]
        if not active_due:
            return 0

        base = f"https://{cfg.bridge_ip}"
        headers = {"hue-application-key": cfg.username}

        # Zero-Zigbee connectivity pre-check: skip bulbs the Bridge still reports offline
        owner_status: Dict[str, str] = {}
        try:
            zc_resp = client.get(f"{base}/clip/v2/resource/zigbee_connectivity", headers=headers)
            if getattr(zc_resp, "status_code", 0) == 200 and callable(getattr(zc_resp, "json", None)):
                for zc in (zc_resp.json() or {}).get("data") or []:
                    st = str(zc.get("status") or "")
                    owner_rid = (zc.get("owner") or {}).get("rid") or ""
                    if owner_rid and st:
                        owner_status[str(owner_rid)] = st
        except Exception:
            pass

        repaired = 0
        for lid in active_due:
            if abort_check and abort_check():
                break
            owner_rid = lid_to_owner.get(lid, "")
            if owner_rid and owner_rid in owner_status and owner_status[owner_rid] != "connected":
                # Still offline per Bridge Zigbee status -> extend 60s cooldown with ZERO Zigbee traffic
                next_m = time.monotonic() + 60.0
                with self._topo_lock:
                    self._unconfirmed_unreachable[lid] = next_m
                    self._runtime_unreachable[lid] = next_m
                continue

            kind, ch_id, target = desired_by_lid[lid]
            min_m, max_m, has_col, has_ct, has_dim = caps_map.get(lid, (153, 500, True, True, True))
            payload = build_clip_v2_light_payload(
                target,
                duration_ms=200 if target.get("on", False) else 0,
                min_m=min_m,
                max_m=max_m,
                supports_color=has_col,
                supports_ct=has_ct,
                supports_dimming=has_dim,
                send_off_dynamics=False,
            )
            try:
                r_put = client.put(
                    f"{base}/clip/v2/resource/light/{lid}",
                    headers=headers,
                    json=payload,
                )
                r_put.raise_for_status()
                if getattr(r_put, "status_code", 200) == 207:
                    now_207 = time.monotonic()
                    with self._topo_lock:
                        self._runtime_unreachable[lid] = now_207 + 60.0
                        self._last_unreach_retry_mono[lid] = now_207
                        self._unconfirmed_unreachable[lid] = now_207 + 60.0
                else:
                    with self._topo_lock:
                        self._unconfirmed_unreachable.pop(lid, None)
                        self._runtime_unreachable.pop(lid, None)
                        self._last_unreach_retry_mono.pop(lid, None)
                        if lid in self._bridge_unreachable:
                            self._bridge_unreachable = self._bridge_unreachable - {lid}
                    if kind == "ent":
                        self._last_applied_native[ch_id] = dict(target)
                    else:
                        self._last_applied_extra[ch_id] = dict(target)
                    if target.get("on", False):
                        with self._lock:
                            self._last_lit_by_lid[lid] = _lit_appearance(target)
                    repaired += 1
                    self.retries_sent += 1
                    self.native_updates_sent += 1
                    logger.info("Hue recovered offline bulb %s synced to desired state (on=%s)", lid[:8], bool(target.get("on", False)))
            except Exception as exc:
                next_m = time.monotonic() + 60.0
                with self._topo_lock:
                    self._unconfirmed_unreachable[lid] = next_m
                    self._runtime_unreachable[lid] = next_m
                logger.debug("Hue offline bulb reconciliation retry failed for %s: %s", lid[:8], exc)
        return repaired

    def _sync_extra_native(
        self,
        cfg: HueConfig,
        extra_channels: List[HueChannelConfig],
        targets: Dict[int, Dict[str, Any]],
        only_ch_ids: Optional[set[int]] = None,
        duration_ms: int = 100,
        defer_unreachable: bool = False,
        urgent_seq: Optional[int] = None,
        force_all: bool = False,
        force_ch_ids: Optional[set[int]] = None,
        managed_ch_ids: Optional[set[int]] = None,
        expected_stream_subset: Optional[frozenset[int]] = None,
    ) -> bool:
        """Push changed native CLIP v2 states to extra Hue lights via grouped multicast + parallel fallback."""
        try:
            client = self._get_extra_http()
            try:
                caps_map, bridge_groups = self._resolve_bridge_topology(cfg, client)
            except Exception:
                caps_map, bridge_groups = {}, []

            base = f"https://{cfg.bridge_ip}"
            headers = {"hue-application-key": cfg.username}

            with self._lock:
                extra_tr_map = dict(self._extra_transitions)
                lead_ms = int(self._turn_on_lead_ms)

            all_targets: Dict[str, Dict[str, Any]] = {}
            changed_lids: set[str] = set()
            durations_by_lid: Dict[str, int] = {}
            off_dynamics_lids: set[str] = set()
            ch_lid_map = self._collect_extra_native_changes(
                extra_channels=extra_channels,
                extra_targets=targets,
                extra_tr_map=extra_tr_map,
                lead_ms=lead_ms,
                fallback_duration_ms=duration_ms,
                caps_map=caps_map,
                all_targets=all_targets,
                changed_lids=changed_lids,
                durations_by_lid=durations_by_lid,
                off_dynamics_lids=off_dynamics_lids,
                only_ch_ids=only_ch_ids,
                force_ch_ids=force_ch_ids,
                force_all=force_all,
            )

            forced_set = force_ch_ids or set()
            power_changed_in_batch = bool(force_all or forced_set)
            now_sync = time.monotonic()
            with self._topo_lock:
                sync_unreach = self._bridge_unreachable | {
                    ulid for ulid, exp in self._runtime_unreachable.items() if now_sync < exp
                }
            for ch_id, lid in ch_lid_map.items():
                if lid not in changed_lids:
                    continue
                if lid in sync_unreach and not force_all and ch_id not in forced_set:
                    continue
                prev_ext = self._last_applied_extra.get(ch_id)
                if prev_ext is None or bool(prev_ext.get("on", False)) != bool(targets[ch_id].get("on", False)):
                    power_changed_in_batch = True

            prev_extra_by_lid: Dict[str, Dict[str, Any]] = {}
            for ch_id, lid in ch_lid_map.items():
                prev_t = self._last_applied_extra.get(ch_id)
                if prev_t is not None and prev_t.get("on", False):
                    prev_extra_by_lid[lid] = prev_t

            sent_before = self.native_updates_sent
            retries_before = self.retries_sent
            sync_start_mono = time.monotonic()
            extra_metrics: Dict[str, float] = {}
            from_loop = urgent_seq is not None
            if urgent_seq is None:
                with self._lock:
                    start_urgent_seq = self._urgent_commit_seq
            else:
                start_urgent_seq = int(urgent_seq)

            has_released_ent = any(c.in_entertainment for c in extra_channels)

            def _subset_changed_locked() -> bool:
                if not has_released_ent:
                    return False
                return (
                    self._desired_mode != "entertainment"
                    or self._active_stream_channels != expected_stream_subset
                )

            def _abort_extra_hard() -> bool:
                if self._stop.is_set():
                    return True
                with self._lock:
                    return (
                        self._urgent_commit_seq != start_urgent_seq
                        or self._force_resync_all
                        or bool(self._force_resync_chs)
                        or _subset_changed_locked()
                    )

            def _abort_extra() -> bool:
                if self._stop.is_set():
                    return True
                with self._lock:
                    if self._urgent_commit_seq != start_urgent_seq or _subset_changed_locked():
                        return True
                    if not from_loop:
                        return False
                    if managed_ch_ids is not None:
                        return {k: v for k, v in self._extra_targets.items() if k in managed_ch_ids} != targets
                    return self._extra_targets != targets

            explicit_force_lids: set[str] = set()
            if not force_all and force_ch_ids:
                for ch_id in force_ch_ids:
                    if ch_id in ch_lid_map:
                        explicit_force_lids.add(ch_lid_map[ch_id])
                if len(explicit_force_lids) > 4:
                    explicit_force_lids.clear()

            group_confirm_raw: List[Tuple[str, Dict[str, Any], frozenset[str], str, int]] = []
            succeeded, any_err = self._execute_grouped_clip_v2_batch(
                client=client,
                base=base,
                headers=headers,
                all_targets=all_targets,
                changed_lids=changed_lids,
                durations_by_lid=durations_by_lid,
                caps_map=caps_map,
                bridge_groups=bridge_groups,
                abort_check=_abort_extra,
                hard_abort_check=_abort_extra_hard,
                off_dynamics_lids=off_dynamics_lids,
                defer_unreachable=defer_unreachable,
                group_confirm_out=group_confirm_raw,
                prev_targets_by_lid=prev_extra_by_lid,
                metrics_out=extra_metrics,
                force_lids=explicit_force_lids or None,
            )

            for ch_id, lid in ch_lid_map.items():
                if (lid in succeeded) or (lid not in changed_lids):
                    if force_all or (ch_id in forced_set) or only_ch_ids is None or ch_id in only_ch_ids:
                        self._last_applied_extra[ch_id] = dict(targets[ch_id])

            now_ext = time.monotonic()
            self.extra_connected = True
            self.extra_last_error = any_err
            if (self.native_updates_sent - sent_before) > 0 or extra_metrics.get("group_clusters", 0.0) > 0 or extra_metrics.get("light_clusters", 0.0) > 0 or not changed_lids:
                if extra_metrics:
                    self._pacer.record_batch(
                        now_ext,
                        group_clusters=int(extra_metrics.get("group_clusters", 0)),
                        light_clusters=int(extra_metrics.get("light_clusters", 0)),
                        max_put_rtt_s=float(extra_metrics.get("max_put_rtt_s", 0.0)),
                        had_retry=(self.retries_sent > retries_before),
                    )
                self._last_extra_sync_mono = now_ext

            if power_changed_in_batch and changed_lids and not _abort_extra():
                max_fade_ms = max((durations_by_lid.get(lid, 0) for lid in changed_lids), default=0)
                snap = dict(targets)
                with self._lock:
                    if group_confirm_raw:
                        confirm_delay = max(1.15, (max_fade_ms / 1000.0) + 0.35)
                        confirm_ops = [
                            (gid, payload, covered, label)
                            for gid, payload, covered, label, _dur in group_confirm_raw
                        ]
                        self._pending_extra_group_confirm = (now_ext + confirm_delay, confirm_ops, snap)
                        self._pending_extra_state_verify = (now_ext + confirm_delay + 1.25, 2, snap)
                    else:
                        self._pending_extra_group_confirm = None
                        self._pending_extra_state_verify = (
                            now_ext + max(1.40, (max_fade_ms / 1000.0) + 0.45),
                            2,
                            snap,
                        )
            return True
        except Exception as exc:
            self.extra_last_error = f"Extra Hue CLIP v2 sync failed: {exc}"
            logger.warning("Hue extra lights sync failed: %s", exc)
            self._close_extra_http()
            self._invalidate_bridge_topology_cache()
            self.extra_connected = False
            return False

    def _extra_run_loop(self) -> None:
        """Dedicated CLIP v2 sync thread for extra non-Entertainment Hue Bridge lights.

        Yields to `_run_loop` whenever Entertainment is in `native_idle` so all managed Hue
        bulbs coalesce into single Zigbee `grouped_light` multicasts; runs independently
        during DTLS shows/effects or when no Entertainment Area is configured.
        """
        retry_after = 0.0
        while not self._stop.is_set():
            # Clear _extra_wake BEFORE reading config & shared state so wakeups are never lost or spun
            self._extra_wake.clear()
            cfg: HueConfig = self._get_hue_config()
            with self._lock:
                cur_desired_mode = self._desired_mode
                active_stream_sub = self._active_stream_channels
            subset_released = bool(
                cfg.native_static_idle
                and cur_desired_mode == "entertainment"
                and self.mode == "entertainment"
                and active_stream_sub is not None
            )
            extra_chs = [c for c in cfg.channels if (not c.in_entertainment) and c.light_id]
            if subset_released and active_stream_sub is not None:
                for c in cfg.channels:
                    if c.in_entertainment and c.channel_id not in active_stream_sub and c.light_id:
                        extra_chs.append(c)
            ready = bool(cfg.enabled and cfg.bridge_ip and cfg.username and extra_chs)

            if not ready:
                self._close_extra_http()
                self.extra_connected = False
                self.extra_last_error = ""
                self._last_applied_extra.clear()
                self._extra_wake.wait(timeout=0.5)
                continue

            # When Entertainment is in static native_idle, `_run_loop` owns unified native sync!
            if self._is_unified_native_active(cfg):
                with self._lock:
                    self._pending_extra_group_confirm = None
                    self._pending_extra_state_verify = None
                self._extra_wake.wait(timeout=0.4)
                continue

            extra_ids_set = {c.channel_id for c in extra_chs}
            # Drop cached applied state for any channel no longer owned by this worker
            # (e.g. an Entertainment bulb returning from static subset back into DTLS).
            for stale_cid in [k for k in self._last_applied_extra if k not in extra_ids_set]:
                self._last_applied_extra.pop(stale_cid, None)
            with self._lock:
                targets = {k: v for k, v in self._extra_targets.items() if k in extra_ids_set}
                anim_chs = {k for k in self._extra_animated_channels if k in extra_ids_set}
                force_extra_all = self._force_resync_all
                force_extra_chs = {cid for cid in self._force_resync_chs if cid in extra_ids_set}
                urgent_extra = self._extra_urgent_commit
                urgent_seq = self._urgent_commit_seq
                self._extra_urgent_commit = False
                if force_extra_chs:
                    self._force_resync_chs.difference_update(force_extra_chs)
                if force_extra_all and not (cfg.area_id and cfg.entertainment_channels()):
                    self._force_resync_all = False

            if not targets:
                self._extra_wake.wait(timeout=0.5)
                continue

            now_mono = time.monotonic()
            if now_mono < retry_after:
                if force_extra_chs or urgent_extra:
                    with self._lock:
                        if force_extra_chs:
                            self._force_resync_chs.update(force_extra_chs)
                        if urgent_extra:
                            self._extra_urgent_commit = True
                self._extra_wake.wait(timeout=0.25)
                continue

            boot_elapsed = now_mono - self._boot_mono
            boot_resync_due = bool(
                self.extra_connected
                and self._extra_boot_resync_offsets
                and boot_elapsed >= self._extra_boot_resync_offsets[0]
            )
            if boot_resync_due:
                self._last_applied_extra.clear()
                with self._lock:
                    for ch in extra_chs:
                        if ch.light_id:
                            self._last_lit_by_lid.pop(ch.light_id, None)

            if force_extra_all:
                for cid in extra_ids_set:
                    self._last_applied_extra.pop(cid, None)
            elif force_extra_chs:
                for cid in force_extra_chs:
                    self._last_applied_extra.pop(cid, None)

            changed_ids = {k for k, v in targets.items() if self._last_applied_extra.get(k) != v}
            if not changed_ids and self.extra_connected:
                # 1. Fire scheduled (or handed-off from show-start) extra-only Zigbee confirm re-assert
                due_confirm = None
                with self._lock:
                    pgc = self._pending_extra_group_confirm
                    if pgc is not None:
                        if pgc[2] != targets:
                            self._pending_extra_group_confirm = None
                        elif now_mono >= pgc[0]:
                            self._pending_extra_group_confirm = None
                            due_confirm = pgc
                if due_confirm is not None:
                    _c_due, c_ops, c_ext = due_confirm
                    def _abort_ext_confirm() -> bool:
                        if self._stop.is_set() or self._is_unified_native_active(cfg):
                            return True
                        with self._lock:
                            if subset_released and (
                                self._desired_mode != "entertainment"
                                or self._active_stream_channels != active_stream_sub
                            ):
                                return True
                            return (
                                {k: v for k, v in self._extra_targets.items() if k in extra_ids_set} != c_ext
                                or self._force_resync_all
                                or bool(self._force_resync_chs & extra_ids_set)
                            )
                    def _reconnect_ext_http() -> httpx.Client:
                        self._close_extra_http()
                        return self._get_extra_http()
                    ext_client = self._get_extra_http()
                    indiv_ops = None
                    if c_ops is None:
                        c_ops, indiv_ops = self._build_extra_confirm_plan(cfg, extra_chs, c_ext, ext_client)
                    self._run_group_confirm_reassert(
                        cfg,
                        c_ops,
                        abort_check=_abort_ext_confirm,
                        client=ext_client,
                        reconnect_fn=_reconnect_ext_http,
                        indiv_ops=indiv_ops,
                        inter_group_gap_s=1.05 if len(c_ops) >= 2 else 0.0,
                    )
                    # Ensure closed-loop verify runs strictly after paced confirm re-asserts settle
                    after_c = time.monotonic()
                    with self._lock:
                        psv = self._pending_extra_state_verify
                        if psv is not None and psv[2] == c_ext and psv[0] < after_c + 1.20:
                            self._pending_extra_state_verify = (after_c + 1.20, psv[1], psv[2])

                # 2. Closed-loop Bridge state verify + acknowledged unicast repair for extra stragglers
                due_verify = None
                with self._lock:
                    if self._pending_extra_group_confirm is None and self._pending_extra_state_verify is not None:
                        psv = self._pending_extra_state_verify
                        if psv[2] != targets:
                            self._pending_extra_state_verify = None
                        elif time.monotonic() >= psv[0]:
                            self._pending_extra_state_verify = None
                            due_verify = psv
                if due_verify is not None:
                    _v_due, v_left, v_ext = due_verify
                    def _abort_ext_verify() -> bool:
                        if self._stop.is_set() or self._is_unified_native_active(cfg):
                            return True
                        with self._lock:
                            if subset_released and (
                                self._desired_mode != "entertainment"
                                or self._active_stream_channels != active_stream_sub
                            ):
                                return True
                            return (
                                {k: v for k, v in self._extra_targets.items() if k in extra_ids_set} != v_ext
                                or self._force_resync_all
                                or bool(self._force_resync_chs & extra_ids_set)
                            )
                    repaired = self._verify_and_repair_power_states(
                        cfg,
                        {},
                        extra_chs,
                        v_ext,
                        abort_check=_abort_ext_verify,
                        client=self._get_extra_http(),
                    )
                    if repaired > 0 and v_left > 1 and not _abort_ext_verify():
                        with self._lock:
                            self._pending_extra_state_verify = (time.monotonic() + 1.50, v_left - 1, v_ext)

                extra_lids = {c.light_id for c in extra_chs if c.light_id}
                with self._lock:
                    has_pending_confirm = self._pending_extra_group_confirm is not None
                if (not has_pending_confirm) and self._has_due_unconfirmed_unreachable(extra_lids):
                    try:
                        self._reconcile_recovered_unreachable(
                            cfg,
                            self._get_extra_http(),
                            {},
                            extra_chs,
                            targets,
                            abort_check=self._stop.is_set,
                        )
                    except Exception:
                        pass
                wait_s = 0.5
                now_w = time.monotonic()
                with self._lock:
                    if self._pending_extra_group_confirm is not None:
                        wait_s = min(wait_s, max(0.01, self._pending_extra_group_confirm[0] - now_w))
                    elif self._pending_extra_state_verify is not None:
                        wait_s = min(wait_s, max(0.01, self._pending_extra_state_verify[0] - now_w))
                self._extra_wake.wait(timeout=wait_s)
                continue

            # Split changed channels into immediate power/static updates vs rate-limited animated updates
            power_ids = {
                k for k in changed_ids
                if (k not in self._last_applied_extra)
                or (bool((self._last_applied_extra.get(k) or {}).get("on", False)) != bool(targets[k].get("on", False)))
            }
            static_ids = {k for k in changed_ids if k not in anim_chs} - power_ids
            anim_ids = {k for k in changed_ids if k in anim_chs} - power_ids

            to_send: set[int] = set(power_ids)
            expect_group_ext = len(static_ids) >= 2
            slider_wait_ext = self._pacer.wait_for_slider(now_mono, expect_group=expect_group_ext)
            send_dur = (
                0
                if urgent_extra
                else self._pacer.slider_duration_ms(
                    now_mono, expect_group=expect_group_ext, batch_lights=max(1, len(static_ids))
                )
            )
            with self._lock:
                recent_submit_age = now_mono - self._last_target_submit_mono
            defer_unreach = bool(
                (not boot_resync_due)
                and (
                    bool(anim_ids)
                    or ((not power_ids) and len(static_ids) >= 2 and recent_submit_age < 0.35)
                )
            )

            if boot_resync_due or not self.extra_connected:
                to_send = set(targets.keys())
            else:
                if static_ids:
                    if power_ids or urgent_extra or slider_wait_ext <= 0.0:
                        to_send |= static_ids
                if anim_ids:
                    # Keep Zigbee healthy when extra lights participate in animated effects (Shimmer/Rainbow)
                    anim_interval = max(0.45, 0.14 * max(1, len(anim_chs)))
                    if (now_mono - self._last_extra_anim_mono) >= anim_interval:
                        to_send |= anim_ids
                        if not power_ids and not static_ids:
                            send_dur = int(min(1200, anim_interval * 900))
                        self._last_extra_anim_mono = now_mono

            if not to_send:
                wait_s = max(0.005, slider_wait_ext) if static_ids else 0.18
                self._extra_wake.wait(timeout=wait_s)
                continue

            with self._lock:
                self._pending_extra_group_confirm = None
                self._pending_extra_state_verify = None

            if not self._sync_extra_native(
                cfg,
                extra_chs,
                targets,
                only_ch_ids=to_send,
                duration_ms=send_dur,
                defer_unreachable=defer_unreach,
                urgent_seq=urgent_seq,
                force_all=force_extra_all,
                force_ch_ids=force_extra_chs or None,
                managed_ch_ids=extra_ids_set,
                expected_stream_subset=active_stream_sub if subset_released else None,
            ):
                if urgent_extra:
                    with self._lock:
                        self._extra_urgent_commit = True
                retry_after = time.monotonic() + 3.0
                continue

            if boot_resync_due:
                while self._extra_boot_resync_offsets and boot_elapsed >= self._extra_boot_resync_offsets[0]:
                    self._extra_boot_resync_offsets.pop(0)

            with self._lock:
                newer_arrived = (
                    {k: v for k, v in self._extra_targets.items() if k in extra_ids_set} != targets
                    or self._extra_urgent_commit
                    or self._urgent_commit_seq != urgent_seq
                    or (subset_released and self._active_stream_channels != active_stream_sub)
                )
            if newer_arrived:
                continue

            self._extra_wake.wait(timeout=0.20 if defer_unreach else (0.15 if anim_chs else 0.5))

    @staticmethod
    def _sanitize_service_location(sl: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        svc = sl.get("service") or {}
        rid = str(svc.get("rid") or "").strip()
        if not rid:
            return None
        raw_positions = sl.get("positions")
        if not isinstance(raw_positions, list) or not raw_positions:
            single_pos = sl.get("position")
            raw_positions = [single_pos] if isinstance(single_pos, dict) else [{"x": 0.0, "y": 0.5, "z": 0.0}]
        positions = []
        for pos in raw_positions:
            if isinstance(pos, dict):
                positions.append(
                    {
                        "x": max(-1.0, min(1.0, float(pos.get("x", 0.0)))),
                        "y": max(-1.0, min(1.0, float(pos.get("y", 0.0)))),
                        "z": max(-1.0, min(1.0, float(pos.get("z", 0.0)))),
                    }
                )
        if not positions:
            positions = [{"x": 0.0, "y": 0.5, "z": 0.0}]
        eq = sl.get("equalization_factor", 1.0)
        try:
            eq_f = max(0.0, min(1.0, float(eq)))
        except Exception:
            eq_f = 1.0
        return {
            "service": {"rtype": "entertainment", "rid": rid},
            "positions": positions,
            "equalization_factor": eq_f,
        }

    def _load_source_area_layout(
        self, cfg: HueConfig, client: httpx.Client
    ) -> Optional[Tuple[str, Dict[int, List[Tuple[str, int]]], Dict[str, Dict[str, Any]], List[str]]]:
        """Fetch & cache channel -> entertainment service_location mapping for `cfg.area_id`."""
        key = (cfg.bridge_ip, cfg.area_id)
        cached = self._source_area_cache
        if cached is not None and cached[0] == key:
            return (cached[1], cached[2], cached[3], cached[4])

        base = f"https://{cfg.bridge_ip}"
        headers = {"hue-application-key": cfg.username}
        resp = client.get(f"{base}/clip/v2/resource/entertainment_configuration/{cfg.area_id}", headers=headers)
        resp.raise_for_status()
        rows = resp.json().get("data") or []
        if not rows:
            return None
        area = rows[0]
        cfg_type = str(area.get("configuration_type") or "other")
        if cfg_type not in ("screen", "monitor", "music", "3dspace", "other"):
            cfg_type = "other"

        svc_to_loc: Dict[str, Dict[str, Any]] = {}
        svc_order: List[str] = []
        for sl in (area.get("locations") or {}).get("service_locations") or []:
            clean = self._sanitize_service_location(sl)
            if clean is None:
                continue
            rid = clean["service"]["rid"]
            if rid not in svc_to_loc:
                svc_to_loc[rid] = clean
                svc_order.append(rid)

        ch_to_members: Dict[int, List[Tuple[str, int]]] = {}
        for ch in area.get("channels") or []:
            cid = int(ch.get("channel_id", -1))
            if cid < 0:
                continue
            members: List[Tuple[str, int]] = []
            for m in ch.get("members") or []:
                rid = str((m.get("service") or {}).get("rid") or "").strip()
                if rid:
                    members.append((rid, int(m.get("index", 0))))
            if members:
                ch_to_members[cid] = members

        if not ch_to_members or not svc_to_loc:
            return None
        self._source_area_cache = (key, cfg_type, ch_to_members, svc_to_loc, svc_order)
        return (cfg_type, ch_to_members, svc_to_loc, svc_order)

    @staticmethod
    def _build_subset_channel_remap(
        sub_area: Dict[str, Any],
        subset: frozenset[int],
        ch_to_members: Dict[int, List[Tuple[str, int]]],
    ) -> Optional[Dict[int, int]]:
        """Map logical `cfg.area_id` channel IDs -> companion area's re-indexed channel IDs."""
        member_to_logical: Dict[Tuple[str, int], int] = {}
        rid_to_logical: Dict[str, int] = {}
        for lcid in subset:
            members = ch_to_members.get(lcid) or []
            for rid, idx in members:
                member_to_logical[(rid, idx)] = lcid
            if len(members) == 1:
                rid_to_logical[members[0][0]] = lcid

        remap: Dict[int, int] = {}
        for ch in sub_area.get("channels") or []:
            sub_cid = int(ch.get("channel_id", -1))
            if sub_cid < 0:
                continue
            members = ch.get("members") or []
            matched: Optional[int] = None
            for m in members:
                rid = str((m.get("service") or {}).get("rid") or "").strip()
                idx = int(m.get("index", 0))
                if (rid, idx) in member_to_logical:
                    matched = member_to_logical[(rid, idx)]
                    break
            if matched is None and len(members) == 1:
                rid = str((members[0].get("service") or {}).get("rid") or "").strip()
                matched = rid_to_logical.get(rid)
            if matched is not None and matched in subset:
                remap[matched] = sub_cid
        if set(remap.keys()) != set(subset):
            return None
        return remap

    def _ensure_subset_area(
        self, cfg: HueConfig, subset: frozenset[int]
    ) -> Optional[Tuple[str, Dict[int, int]]]:
        """Create or update the managed companion Entertainment Area for `subset`.

        Never modifies the user's primary `cfg.area_id`. Returns `(area_id, logical_to_sub_remap)`
        or `None` to fall back cleanly to streaming the full `cfg.area_id`.
        """
        proxy_id = str(getattr(cfg, "stream_proxy_id", "") or "").strip()
        key = (cfg.bridge_ip, cfg.area_id, proxy_id)
        cached = self._managed_subset_cache
        if cached is not None and cached[0] == key and cached[2] == subset:
            return (cached[1], dict(cached[3]))

        base = f"https://{cfg.bridge_ip}"
        headers = {"hue-application-key": cfg.username}
        try:
            with httpx.Client(verify=False, timeout=5.0) as client:
                layout = self._load_source_area_layout(cfg, client)
                if layout is None:
                    self._subset_retry_after_mono = time.monotonic() + _SUBSET_RETRY_BACKOFF_S
                    return None
                cfg_type, ch_to_members, svc_to_loc, svc_order = layout

                wanted_rids: set[str] = set()
                for cid in subset:
                    members = ch_to_members.get(cid)
                    if not members:
                        self._subset_retry_after_mono = time.monotonic() + _SUBSET_RETRY_BACKOFF_S
                        return None
                    for rid, _idx in members:
                        if rid not in svc_to_loc:
                            self._subset_retry_after_mono = time.monotonic() + _SUBSET_RETRY_BACKOFF_S
                            return None
                        wanted_rids.add(rid)

                # Guard against multi-segment strips (e.g. Play Gradient) sharing one entertainment
                # service across both an animated channel and a static channel.
                excluded_rids = {
                    rid
                    for cid, members in ch_to_members.items()
                    if cid not in subset
                    for rid, _idx in members
                }
                if wanted_rids & excluded_rids:
                    self._subset_retry_after_mono = time.monotonic() + _SUBSET_RETRY_BACKOFF_S
                    return None

                ordered_rids = [rid for rid in svc_order if rid in wanted_rids]
                subset_locs = [svc_to_loc[rid] for rid in ordered_rids]

                list_resp = client.get(f"{base}/clip/v2/resource/entertainment_configuration", headers=headers)
                list_resp.raise_for_status()
                existing: Optional[Dict[str, Any]] = None
                for area in list_resp.json().get("data") or []:
                    if area.get("id") == cfg.area_id:
                        continue
                    aname = str((area.get("metadata") or {}).get("name") or "").strip()
                    if aname.lower() == MANAGED_ACTIVE_AREA_NAME.lower():
                        existing = area
                        break

                desired_proxy: Dict[str, Any] = (
                    {"mode": "manual", "node": {"rtype": "entertainment", "rid": proxy_id}}
                    if proxy_id
                    else {"mode": "auto"}
                )
                area_payload: Dict[str, Any] = {
                    "metadata": {"name": MANAGED_ACTIVE_AREA_NAME},
                    "configuration_type": cfg_type,
                    "locations": {"service_locations": subset_locs},
                    "stream_proxy": desired_proxy,
                }

                sub_id = ""
                if existing is not None and existing.get("id"):
                    sub_id = str(existing["id"])
                    existing_rids = {
                        str((sl.get("service") or {}).get("rid") or "").strip()
                        for sl in (existing.get("locations") or {}).get("service_locations") or []
                        if (sl.get("service") or {}).get("rid")
                    }
                    ex_proxy = existing.get("stream_proxy") or {}
                    ex_mode = str(ex_proxy.get("mode") or "auto")
                    ex_rid = str((ex_proxy.get("node") or {}).get("rid") or "").strip()
                    proxy_matches = (ex_mode == "manual" and ex_rid == proxy_id) if proxy_id else (ex_mode == "auto")
                    if existing_rids == wanted_rids and proxy_matches:
                        remap = self._build_subset_channel_remap(existing, subset, ch_to_members)
                        if remap is not None:
                            self._managed_subset_cache = (key, sub_id, subset, dict(remap))
                            return (sub_id, remap)
                    # Hue Bridge rejects location/proxy edits on an active Entertainment Area.
                    if self._active_stream_area_id == sub_id and self._dtls is not None:
                        self._disconnect(cfg)
                    elif str(existing.get("status") or "") == "active":
                        stop_r = client.put(
                            f"{base}/clip/v2/resource/entertainment_configuration/{sub_id}",
                            headers=headers,
                            json={"action": "stop"},
                        )
                        if stop_r.status_code >= 400:
                            logger.warning(
                                "Hue subset area stop returned HTTP %s: %s",
                                stop_r.status_code,
                                stop_r.text[:240],
                            )
                    put_r = client.put(
                        f"{base}/clip/v2/resource/entertainment_configuration/{sub_id}",
                        headers=headers,
                        json=area_payload,
                    )
                    if put_r.status_code >= 400 and proxy_id:
                        logger.warning(
                            "Hue subset area update with manual stream_proxy=%s failed (HTTP %s): %s; retrying with auto",
                            proxy_id[:8],
                            put_r.status_code,
                            put_r.text[:240],
                        )
                        area_payload["stream_proxy"] = {"mode": "auto"}
                        put_r = client.put(
                            f"{base}/clip/v2/resource/entertainment_configuration/{sub_id}",
                            headers=headers,
                            json=area_payload,
                        )
                    if put_r.status_code >= 400:
                        logger.warning(
                            "Hue subset area update failed (HTTP %s): %s",
                            put_r.status_code,
                            put_r.text[:240],
                        )
                        put_r.raise_for_status()
                else:
                    post_r = client.post(
                        f"{base}/clip/v2/resource/entertainment_configuration",
                        headers=headers,
                        json=area_payload,
                    )
                    if post_r.status_code >= 400 and proxy_id:
                        logger.warning(
                            "Hue subset area create with manual stream_proxy=%s failed (HTTP %s): %s; retrying with auto",
                            proxy_id[:8],
                            post_r.status_code,
                            post_r.text[:240],
                        )
                        area_payload["stream_proxy"] = {"mode": "auto"}
                        post_r = client.post(
                            f"{base}/clip/v2/resource/entertainment_configuration",
                            headers=headers,
                            json=area_payload,
                        )
                    if post_r.status_code >= 400:
                        logger.warning(
                            "Hue subset area create failed (HTTP %s): %s",
                            post_r.status_code,
                            post_r.text[:240],
                        )
                        post_r.raise_for_status()
                    pdata = post_r.json().get("data") or []
                    if not pdata:
                        raise RuntimeError("Empty response creating managed Hue subset area")
                    sub_id = str(pdata[0].get("rid") or pdata[0].get("id") or "").strip()
                    if not sub_id:
                        raise RuntimeError("Missing area ID creating managed Hue subset area")

                get_r = client.get(f"{base}/clip/v2/resource/entertainment_configuration/{sub_id}", headers=headers)
                get_r.raise_for_status()
                gdata = get_r.json().get("data") or []
                if not gdata:
                    raise RuntimeError("Managed Hue subset area missing after save")
                remap = self._build_subset_channel_remap(gdata[0], subset, ch_to_members)
                if remap is None:
                    raise RuntimeError("Could not map managed Hue subset channels back to source area")
                self._managed_subset_cache = (key, sub_id, subset, dict(remap))
                logger.info(
                    "Prepared managed Hue subset area '%s' (%s) for channels %s (remap=%s, proxy=%s)",
                    MANAGED_ACTIVE_AREA_NAME,
                    sub_id[:8],
                    sorted(subset),
                    remap,
                    (gdata[0].get("stream_proxy") or {}).get("mode", "auto"),
                )
                return (sub_id, remap)
        except Exception as exc:
            logger.warning("Hue subset area unavailable, falling back to full area: %s", exc)
            self._managed_subset_cache = None
            self._subset_retry_after_mono = time.monotonic() + _SUBSET_RETRY_BACKOFF_S
            return None

    def _set_bridge_stream_state(
        self, cfg: HueConfig, action: str, area_id: Optional[str] = None
    ) -> None:
        target_id = area_id or cfg.area_id
        url = f"https://{cfg.bridge_ip}/clip/v2/resource/entertainment_configuration/{target_id}"
        with httpx.Client(verify=False, timeout=4.0) as client:
            resp = client.put(
                url,
                headers={"hue-application-key": cfg.username},
                json={"action": action},
            )
            resp.raise_for_status()

    def _connect(
        self,
        cfg: HueConfig,
        target_area_id: Optional[str] = None,
        channel_remap: Optional[Dict[int, int]] = None,
        active_channels: Optional[frozenset[int]] = None,
    ) -> bool:
        stream_area_id = target_area_id or cfg.area_id
        remap = dict(channel_remap) if channel_remap else {}
        self._disconnect()
        try:
            self._set_bridge_stream_state(cfg, "start", area_id=stream_area_id)
        except Exception as exc:
            self.last_error = f"Bridge start failed: {exc}"
            logger.warning("Hue Entertainment start failed: %s", exc)
            return False

        # Hue Entertainment API v2 uses hue-application-id as PSK identity; fallback to username
        identities = []
        if cfg.application_id:
            identities.append(cfg.application_id)
        if cfg.username and cfg.username not in identities:
            identities.append(cfg.username)

        last_exc: Optional[Exception] = None
        for identity in identities:
            client = OpenSslDtlsClient(cfg.bridge_ip, HUE_DTLS_PORT, identity, cfg.client_key)
            try:
                client.connect(timeout=3.0)
                self._dtls = client
                proxy_key = str(getattr(cfg, "stream_proxy_id", "") or "").strip() if active_channels is not None else ""
                self._active_key = (cfg.bridge_ip, cfg.area_id, cfg.client_key, active_channels, proxy_key)
                self._active_stream_area_id = stream_area_id
                self._stream_channel_remap = remap
                self._last_xyb_out = []
                self._last_send_us = 0
                self._last_sample_us = 0
                with self._lock:
                    self._active_stream_channels = active_channels
                    self._dtls_send_ts_us.clear()
                    self._dtls_gap_ms.clear()
                    self._dtls_ssl_write_ms.clear()
                    self._dtls_margin_ms.clear()
                    self._dtls_last_margin_ms = None
                    self._dtls_last_queue_depth = len(self._queue)
                self.connected = True
                self.mode = "entertainment"
                self.last_error = ""
                if active_channels is not None:
                    self._extra_wake.set()
                    logger.info(
                        "Hue Entertainment DTLS connected to %s (subset area=%s, channels=%s)",
                        cfg.bridge_ip,
                        stream_area_id,
                        sorted(active_channels),
                    )
                else:
                    logger.info("Hue Entertainment DTLS connected to %s (area=%s)", cfg.bridge_ip, stream_area_id)
                return True
            except Exception as exc:
                last_exc = exc
                client.close()

        # Release the started Entertainment Area on the Bridge if DTLS handshake failed
        try:
            self._set_bridge_stream_state(cfg, "stop", area_id=stream_area_id)
        except Exception:
            pass
        self.last_error = f"DTLS connect failed: {last_exc}"
        logger.warning("Hue DTLS connect failed: %s", last_exc)
        return False

    def _disconnect(self, prev_cfg: Optional[HueConfig] = None) -> None:
        was_connected = self._dtls is not None
        stop_area_id = self._active_stream_area_id
        with self._lock:
            was_subset = self._active_stream_channels is not None
            self._active_stream_channels = None
            if was_subset:
                self._pending_extra_group_confirm = None
                self._pending_extra_state_verify = None
        if self._dtls:
            self._dtls.close()
            self._dtls = None
        if self.mode == "entertainment":
            self.connected = False
            self.mode = "disconnected"
        self._active_key = ("", "", "", None, "")
        self._active_stream_area_id = ""
        self._stream_channel_remap = {}
        self._last_xyb_out = []
        if was_subset:
            self._extra_wake.set()
        if was_connected:
            cfg = prev_cfg or self._get_hue_config()
            target_stop = stop_area_id or cfg.area_id
            if cfg.bridge_ip and target_stop and cfg.username:
                try:
                    self._set_bridge_stream_state(cfg, "stop", area_id=target_stop)
                except Exception:
                    pass

    def _apply_smoothing(
        self,
        target_channels: List[Tuple[int, float, float, float, float, float]],
        dt_ms: float,
        smoothing_ms: float,
    ) -> List[Tuple[int, float, float, float]]:
        """Convert interpolated RGBCCT floats to 16-bit Hue CIE xy+bri with adaptive smoothing.

        - Preserves last chromaticity when dimming to 0 (prevents white-flash on fade-ins).
        - Uses an exponential low-pass filter (smoothing_ms) for silky fades/chases/shimmers.
        - Automatically snaps through big sudden jumps (>35% bri) so strobes stay razor-sharp.
        """
        out: List[Tuple[int, float, float, float]] = []
        k = (
            1.0 - math.exp(-max(1.0, dt_ms) / max(1.0, smoothing_ms))
            if smoothing_ms > 0.5
            else 1.0
        )

        for ch_id, r, g, b, ww, cw in target_channels:
            tx, ty, tbri = rgbcct_to_hue_xy_bri(r, g, b, ww, cw)
            prev = self._smooth_state.get(ch_id)
            if prev is None:
                nx, ny, nbri = tx, ty, tbri
            else:
                sx, sy, sbri = prev
                # Preserve last color xy when off so fade-in never flashes white
                if tbri <= 1e-6:
                    tx, ty = sx, sy
                elif sbri <= 1e-6:
                    sx, sy = tx, ty

                # Snap immediately on hard strobe hits or instant cuts; smooth gentle transitions
                hard_hit = (
                    k >= 0.999
                    or abs(tbri - sbri) > 0.35
                    or (sbri < 0.03 and tbri > 0.20)
                    or (tbri <= 1e-6 and sbri > 0.25)
                )
                if hard_hit:
                    nx, ny, nbri = tx, ty, tbri
                else:
                    nx = sx + (tx - sx) * k
                    ny = sy + (ty - sy) * k
                    nbri = sbri + (tbri - sbri) * k
                    if tbri <= 1e-6 and nbri < 0.002:
                        nbri = 0.0

            self._smooth_state[ch_id] = (nx, ny, nbri)
            out.append((ch_id, nx, ny, nbri))
        return out

    def _sample_interpolated_frame(
        self, play_target_us: int
    ) -> Optional[List[Tuple[int, float, float, float, float, float]]]:
        """Pop due frames and linearly interpolate between bracketing timestamps."""
        with self._lock:
            while self._queue and self._queue[0][0] <= play_target_us:
                self._prev_frame = self._queue.popleft()
            prev_f = self._prev_frame
            next_f = self._queue[0] if self._queue else None
            q_len = len(self._queue)
            self._dtls_last_queue_depth = q_len
            if q_len > 0:
                margin_ms = (self._queue[-1][0] - play_target_us) / 1000.0
                self._dtls_last_margin_ms = margin_ms
                self._dtls_margin_ms.append(margin_ms)
            elif prev_f is not None:
                margin_ms = (prev_f[0] - play_target_us) / 1000.0
                self._dtls_last_margin_ms = margin_ms
                # Count as a true producer underrun only while frames are actively streaming
                # (submitted within 250 ms) and play_target_us overran the newest frame.
                if self._last_submit_mono > 0.0 and (time.monotonic() - self._last_submit_mono) < 0.25:
                    self._dtls_margin_ms.append(margin_ms)
                    if play_target_us > prev_f[0]:
                        self._dtls_queue_underruns += 1

        if prev_f is None:
            return None

        t0, f0 = prev_f
        if next_f is not None:
            t1, f1 = next_f
            span = t1 - t0
            if 0 < span <= 250_000 and len(f0) == len(f1):
                alpha = max(0.0, min(1.0, (play_target_us - t0) / span))
                return [
                    (
                        c0[0],
                        c0[1] + (c1[1] - c0[1]) * alpha,
                        c0[2] + (c1[2] - c0[2]) * alpha,
                        c0[3] + (c1[3] - c0[3]) * alpha,
                        c0[4] + (c1[4] - c0[4]) * alpha,
                        c0[5] + (c1[5] - c0[5]) * alpha,
                    )
                    for c0, c1 in zip(f0, f1)
                ]

        return [(c[0], float(c[1]), float(c[2]), float(c[3]), float(c[4]), float(c[5])) for c in f0]

    def _run_loop(self) -> None:
        retry_after = 0.0
        abort_streak = 0

        while not self._stop.is_set():
            # Clear _wake BEFORE reading config & shared state so a concurrent submit_native_batch
            # or notify_config_changed wakeup can NEVER be swallowed or cause a busy spin!
            self._wake.clear()
            cfg: HueConfig = self._get_hue_config()
            ready = bool(
                cfg.enabled
                and cfg.bridge_ip
                and cfg.area_id
                and cfg.username
                and cfg.client_key
                and (not cfg.channels or cfg.entertainment_channels())
            )

            if not ready:
                if self._dtls is not None:
                    self._disconnect(cfg)
                self._close_http()
                self.connected = False
                self.mode = "disconnected"
                with self._lock:
                    self._queue.clear()
                    self._prev_frame = None
                self._smooth_state.clear()
                self._last_applied_native.clear()
                self._next_tick_us = 0
                self._extra_wake.set()
                self._wake.wait(timeout=0.5)
                continue

            non_ent_extra_ids = {c.channel_id for c in cfg.channels if (not c.in_entertainment) and c.light_id}
            with self._lock:
                desired_mode = self._desired_mode
                native_targets = dict(self._native_targets) if desired_mode == "native_idle" else {}
                extra_targets = (
                    {k: v for k, v in self._extra_targets.items() if k in non_ent_extra_ids}
                    if desired_mode == "native_idle"
                    else {}
                )
                extra_anim_chs = (
                    {k for k in self._extra_animated_channels if k in non_ent_extra_ids}
                    if desired_mode == "native_idle"
                    else set()
                )
                force_all = self._force_resync_all if desired_mode == "native_idle" else False
                force_chs = set(self._force_resync_chs) if desired_mode == "native_idle" else set()
                urgent_commit = self._urgent_commit if desired_mode == "native_idle" else False
                urgent_seq = self._urgent_commit_seq
                if desired_mode == "native_idle":
                    self._force_resync_all = False
                    self._force_resync_chs.clear()
                    self._urgent_commit = False
                    if cfg.native_static_idle and cfg.area_id:
                        self._extra_urgent_commit = False

            # Wait briefly on boot for ShowEngine to tell us whether we're starting in static idle or streaming
            if not desired_mode:
                self._wake.wait(timeout=0.5)
                continue

            # Unified native CLIP v2 static idle mode (Entertainment + Extra coalesced into Zigbee multicasts!)
            if desired_mode == "native_idle" and cfg.native_static_idle:
                if urgent_commit:
                    self._pending_group_confirm = None
                    self._pending_state_verify = None
                came_from_dtls = self._dtls is not None
                if came_from_dtls:
                    with self._lock:
                        self._pending_extra_group_confirm = None
                        self._pending_extra_state_verify = None
                    self._disconnect(cfg)
                    self._smooth_state.clear()
                    self._last_applied_native.clear()
                    self._next_tick_us = 0
                    # Brief settle so Bridge finishes releasing Entertainment lock before light PUTs
                    self._stop.wait(timeout=0.08)

                extra_changed: set[int] = set()
                extra_static_ids: set[int] = set()
                defer_unreach: bool = False
                total_static_changed: int = 0
                if native_targets:
                    extra_chs = [c for c in cfg.channels if (not c.in_entertainment) and c.light_id]
                    now_mono = time.monotonic()
                    boot_elapsed = now_mono - self._boot_mono
                    boot_resync_due = bool(
                        self.mode == "native_idle"
                        and self._boot_resync_offsets
                        and boot_elapsed >= self._boot_resync_offsets[0]
                    )

                    ent_changed = {k for k, v in native_targets.items() if self._last_applied_native.get(k) != v}
                    extra_changed = (
                        {k for k, v in extra_targets.items() if self._last_applied_extra.get(k) != v}
                        if extra_chs
                        else set()
                    )
                    extra_power_ids = {
                        k for k in extra_changed
                        if (k not in self._last_applied_extra)
                        or (bool((self._last_applied_extra.get(k) or {}).get("on", False)) != bool(extra_targets[k].get("on", False)))
                    }
                    extra_static_ids = {k for k in extra_changed if k not in extra_anim_chs} - extra_power_ids
                    extra_anim_ids = {k for k in extra_changed if k in extra_anim_chs} - extra_power_ids

                    with self._topo_lock:
                        cur_unreach_lids = self._bridge_unreachable | {
                            ulid for ulid, exp in self._runtime_unreachable.items() if now_mono < exp
                        }
                    extra_unreach_chs = {
                        ch.channel_id for ch in extra_chs if ch.light_id and ch.light_id in cur_unreach_lids
                    }
                    conn_extra_power_ids = extra_power_ids - extra_unreach_chs
                    stale_unreach_power_ids = extra_power_ids & extra_unreach_chs

                    ent_power_changed = any(
                        bool((self._last_applied_native.get(k) or {}).get("on", False)) != bool(native_targets[k].get("on", False))
                        for k in ent_changed
                        if k in self._last_applied_native
                    )
                    any_power_changed = ent_power_changed or bool(conn_extra_power_ids) or force_all or bool(force_chs)

                    total_static_changed = len(ent_changed) + len(extra_static_ids)
                    expect_group = total_static_changed >= 2
                    slider_wait = self._pacer.wait_for_slider(now_mono, expect_group=expect_group)
                    slider_dur = (
                        0
                        if urgent_commit
                        else self._pacer.slider_duration_ms(
                            now_mono, expect_group=expect_group, batch_lights=max(1, total_static_changed)
                        )
                    )
                    with self._lock:
                        recent_submit_age = now_mono - self._last_target_submit_mono
                    # During active slider drags (targets updated within 0.35s), skip unreachable/207
                    # offline bulbs so they never stall live Hue updates by 500 ms/tick; flush them once settled!
                    defer_unreach = bool(
                        (not any_power_changed)
                        and (not boot_resync_due)
                        and (not came_from_dtls)
                        and total_static_changed >= 2
                        and recent_submit_age < 0.35
                    )

                    extra_to_send: set[int] = set(conn_extra_power_ids)
                    extra_dur = slider_dur
                    if boot_resync_due or force_all or (extra_chs and not self.extra_connected and extra_targets):
                        extra_to_send = set(extra_targets.keys())
                    else:
                        if force_chs:
                            extra_to_send |= {cid for cid in force_chs if cid in extra_targets}
                        if (extra_static_ids or stale_unreach_power_ids) and (
                            any_power_changed
                            or urgent_commit
                            or came_from_dtls
                            or slider_wait <= 0.0
                        ):
                            extra_to_send |= extra_static_ids | stale_unreach_power_ids
                        if extra_anim_ids:
                            anim_interval = max(0.45, 0.14 * max(1, len(extra_anim_chs)))
                            if (now_mono - self._last_extra_anim_mono) >= anim_interval:
                                extra_to_send |= extra_anim_ids
                                if not any_power_changed and not extra_static_ids:
                                    extra_dur = int(min(1200, anim_interval * 900))
                                self._last_extra_anim_mono = now_mono

                    needs_sync = (
                        self.mode != "native_idle"
                        or boot_resync_due
                        or force_all
                        or bool(force_chs)
                        or bool(ent_changed)
                        or bool(extra_to_send)
                    )
                    if needs_sync:
                        # Cancel any stale confirmation/verify before applying newer targets
                        self._pending_group_confirm = None
                        self._pending_state_verify = None
                        if now_mono < retry_after:
                            if force_all or force_chs or urgent_commit:
                                # Re-queue forced power resync / slider release so backoff never drops it!
                                with self._lock:
                                    if force_all:
                                        self._force_resync_all = True
                                    elif not self._force_resync_all:
                                        self._force_resync_chs.update(force_chs)
                                    if urgent_commit:
                                        self._urgent_commit = True
                            self._wake.wait(timeout=min(0.25, max(0.02, retry_after - now_mono)))
                            continue
                        # Fire power On/Off immediately so Hue starts in lockstep with ESP32 strips;
                        # coalesce rapid slider drags smoothly to Bridge-safe cadence.
                        if (
                            not came_from_dtls
                            and not boot_resync_due
                            and not any_power_changed
                            and not urgent_commit
                            and not extra_to_send
                            and slider_wait > 0.0
                        ):
                            self._wake.wait(timeout=max(0.005, slider_wait))
                            continue
                        if boot_resync_due:
                            # Force full re-apply after a real host power cut (preserve `_last_lit_by_lid`!)
                            self._last_applied_native.clear()
                            self._last_applied_extra.clear()
                            extra_to_send = set(extra_targets.keys())
                        sent_before_sync = self.native_updates_sent
                        if not self._sync_unified_native(
                            cfg,
                            ent_targets=native_targets,
                            extra_channels=extra_chs,
                            extra_targets=extra_targets,
                            extra_only_ch_ids=extra_to_send,
                            duration_ms=slider_dur,
                            extra_duration_ms=extra_dur,
                            came_from_dtls=came_from_dtls,
                            defer_unreachable=defer_unreach,
                            force_all=force_all,
                            force_ch_ids=force_chs,
                            any_power_changed=any_power_changed,
                            allow_first_op=(abort_streak >= 1 or urgent_commit),
                            urgent_seq=urgent_seq,
                        ):
                            abort_streak = 0
                            self._native_fail_streak = min(6, self._native_fail_streak + 1)
                            backoff_s = min(3.0, 0.35 * (2 ** min(3, self._native_fail_streak - 1)))
                            retry_after = time.monotonic() + backoff_s
                            if force_all or force_chs or urgent_commit:
                                with self._lock:
                                    if force_all:
                                        self._force_resync_all = True
                                    elif not self._force_resync_all:
                                        self._force_resync_chs.update(force_chs)
                                    if urgent_commit:
                                        self._urgent_commit = True
                            continue
                        if self.native_updates_sent > sent_before_sync:
                            abort_streak = 0
                        else:
                            abort_streak += 1
                        self._native_fail_streak = 0
                        if boot_resync_due:
                            while self._boot_resync_offsets and boot_elapsed >= self._boot_resync_offsets[0]:
                                self._boot_resync_offsets.pop(0)
                            while self._extra_boot_resync_offsets and boot_elapsed >= self._extra_boot_resync_offsets[0]:
                                self._extra_boot_resync_offsets.pop(0)
                        # If newer slider targets arrived while the HTTP PUT was in-flight,
                        # loop immediately so the final slider value NEVER waits behind a 0.5s sleep!
                        with self._lock:
                            newer_arrived = (
                                self._native_targets != native_targets
                                or {k: v for k, v in self._extra_targets.items() if k in non_ent_extra_ids} != extra_targets
                                or self._force_resync_all
                                or bool(self._force_resync_chs)
                                or self._urgent_commit
                                or self._urgent_commit_seq != urgent_seq
                            )
                        if newer_arrived:
                            continue
                    else:
                        # 1. Fire scheduled idempotent Zigbee groupcast confirmation re-assert
                        if self._pending_group_confirm is not None:
                            c_due, c_ops, c_ent, c_ext = self._pending_group_confirm
                            if c_ent != native_targets or c_ext != extra_targets:
                                self._pending_group_confirm = None
                            elif now_mono >= c_due:
                                self._pending_group_confirm = None
                                def _abort_confirm() -> bool:
                                    if self._stop.is_set():
                                        return True
                                    with self._lock:
                                        return (
                                            self._desired_mode != "native_idle"
                                            or self._native_targets != c_ent
                                            or {k: v for k, v in self._extra_targets.items() if k in non_ent_extra_ids} != c_ext
                                            or self._force_resync_all
                                            or bool(self._force_resync_chs)
                                        )
                                self._run_group_confirm_reassert(cfg, c_ops, abort_check=_abort_confirm)

                        # 2. Closed-loop Bridge state verify + acknowledged unicast repair for stragglers
                        if self._pending_group_confirm is None and self._pending_state_verify is not None:
                            v_due, v_left, v_ent, v_ext = self._pending_state_verify
                            if v_ent != native_targets or v_ext != extra_targets:
                                self._pending_state_verify = None
                            elif time.monotonic() >= v_due:
                                self._pending_state_verify = None
                                def _abort_verify() -> bool:
                                    if self._stop.is_set():
                                        return True
                                    with self._lock:
                                        return (
                                            self._desired_mode != "native_idle"
                                            or self._native_targets != v_ent
                                            or {k: v for k, v in self._extra_targets.items() if k in non_ent_extra_ids} != v_ext
                                            or self._force_resync_all
                                            or bool(self._force_resync_chs)
                                        )
                                repaired = self._verify_and_repair_power_states(
                                    cfg, v_ent, extra_chs, v_ext, abort_check=_abort_verify
                                )
                                if repaired > 0 and v_left > 1 and not _abort_verify():
                                    self._pending_state_verify = (
                                        time.monotonic() + 1.50,
                                        v_left - 1,
                                        v_ent,
                                        v_ext,
                                    )

                        # 3. Periodic reconciliation for previously unreachable/207 bulbs after 60s cooldown
                        if (
                            self.mode == "native_idle"
                            and self._pending_group_confirm is None
                            and self._has_due_unconfirmed_unreachable()
                        ):
                            try:
                                self._reconcile_recovered_unreachable(
                                    cfg,
                                    self._get_http(),
                                    native_targets,
                                    extra_chs,
                                    extra_targets,
                                    abort_check=lambda: self._stop.is_set() or self._desired_mode != "native_idle",
                                )
                            except Exception:
                                pass

                        if (
                            self.mode == "native_idle"
                            and self._http is not None
                            and (time.monotonic() - self._last_http_keepalive_mono) >= 15.0
                        ):
                            # Keep the Bridge's persistent TLS socket permanently warm (~10 ms vs ~130 ms cold)
                            # using a zero-Zigbee local Bridge GET every 15s while idle.
                            try:
                                self._http.get(
                                    f"https://{cfg.bridge_ip}/clip/v2/resource/bridge",
                                    headers={"hue-application-key": cfg.username},
                                )
                                self._last_http_keepalive_mono = time.monotonic()
                            except Exception:
                                self._close_http()
                                self._last_http_keepalive_mono = time.monotonic()

                # Wake right on slider cooldown, pending groupcast confirmation, or state verify deadline!
                if extra_static_ids:
                    wait_s = max(0.005, self._pacer.wait_for_slider(time.monotonic(), expect_group=(total_static_changed >= 2)))
                elif extra_changed and defer_unreach:
                    wait_s = 0.20
                else:
                    wait_s = 0.15 if (extra_anim_chs or extra_changed) else 0.5
                now_w = time.monotonic()
                if self._pending_group_confirm is not None:
                    wait_s = min(wait_s, max(0.01, self._pending_group_confirm[0] - now_w))
                elif self._pending_state_verify is not None:
                    wait_s = min(wait_s, max(0.01, self._pending_state_verify[0] - now_w))
                self._wake.wait(timeout=wait_s)
                continue

            # Entertainment API v2 (DTLS 1.2 PSK) streaming mode
            # Hand off any pending extra-light confirm/verify before clearing main-loop timers
            # so show-start OFF groupcasts still get re-asserted and verified on extra bulbs!
            self._handoff_pending_extra_verify()
            self._pending_group_confirm = None
            self._pending_state_verify = None
            if self.mode == "native_idle":
                self._last_applied_native.clear()
                self._close_http()
                self.connected = False
                self.mode = "disconnected"
                self._extra_wake.set()

            with self._lock:
                des_sub = self._desired_stream_channels
                des_since = self._desired_stream_since_mono
                cur_active_sub = self._active_stream_channels
            now_sub_m = time.monotonic()
            all_ent_ids = frozenset(c.channel_id for c in cfg.channels if c.in_entertainment)
            if (
                des_sub is not None
                and (not all_ent_ids or len(all_ent_ids) <= 1 or des_sub >= all_ent_ids)
            ):
                des_sub = None
            if (not cfg.native_static_idle) or (not cfg.username) or now_sub_m < self._subset_retry_after_mono:
                want_subset: Optional[frozenset[int]] = None
            elif des_sub is None:
                want_subset = None
            elif des_sub == cur_active_sub:
                want_subset = des_sub
            elif des_since <= 0.0 or (now_sub_m - des_since) >= _SUBSET_SWITCH_DEBOUNCE_S:
                want_subset = des_sub
            else:
                want_subset = cur_active_sub

            want_proxy_key = str(getattr(cfg, "stream_proxy_id", "") or "").strip() if want_subset is not None else ""
            desired_key = (cfg.bridge_ip, cfg.area_id, cfg.client_key, want_subset, want_proxy_key)
            if self._dtls is None or self._active_key != desired_key:
                if time.monotonic() < retry_after:
                    self._stop.wait(timeout=0.25)
                    continue
                target_area_id = cfg.area_id
                target_remap: Dict[int, int] = {}
                effective_subset: Optional[frozenset[int]] = None
                if want_subset is not None:
                    resolved = self._ensure_subset_area(cfg, want_subset)
                    if resolved is not None:
                        target_area_id, target_remap = resolved
                        effective_subset = want_subset
                    else:
                        fallback_key = (cfg.bridge_ip, cfg.area_id, cfg.client_key, None, "")
                        if self._dtls is not None and self._active_key == fallback_key:
                            target_area_id = ""
                if target_area_id:
                    if not self._connect(
                        cfg,
                        target_area_id=target_area_id,
                        channel_remap=target_remap,
                        active_channels=effective_subset,
                    ):
                        if effective_subset is not None:
                            self._managed_subset_cache = None
                            self._subset_retry_after_mono = time.monotonic() + _SUBSET_RETRY_BACKOFF_S
                            if not self._connect(cfg):
                                retry_after = time.monotonic() + 5.0
                                continue
                        else:
                            retry_after = time.monotonic() + 5.0
                            continue
                    self._next_tick_us = 0

            with self._lock:
                force_instant = self._force_instant_send
                if force_instant:
                    self._force_instant_send = False

            fps = max(5, min(50, cfg.max_fps))
            period_us = 1_000_000 // fps
            now_us = master_clock_us()

            # Drift-free fixed-cadence playout clock (or immediate snap on pause/scrub flush)
            if force_instant:
                self._smooth_state.clear()
                self._next_tick_us = now_us
                self._last_fps = fps
            elif self._next_tick_us == 0 or self._last_fps != fps or abs(now_us - self._next_tick_us) > 100_000:
                self._next_tick_us = now_us
                self._last_fps = fps

            lead_us = 0 if force_instant else max(0, min(500, cfg.latency_offset_ms)) * 1000
            play_target_us = now_us + lead_us
            sampled = self._sample_interpolated_frame(play_target_us)

            stream_area_id = self._active_stream_area_id or cfg.area_id
            if sampled is not None:
                dt_ms = (
                    (now_us - self._last_sample_us) / 1000.0
                    if self._last_sample_us > 0 and (now_us - self._last_sample_us) < 250_000
                    else (period_us / 1000.0)
                )
                self._last_sample_us = now_us
                eff_smooth = 0.0 if force_instant else float(cfg.smoothing_ms)
                xyb = self._apply_smoothing(sampled, dt_ms=dt_ms, smoothing_ms=eff_smooth)
                remap = self._stream_channel_remap
                out_xyb = [(remap[cid], x, y, b) for cid, x, y, b in xyb if cid in remap] if remap else xyb
                # Whole-frame deduplication (HueStream v2 expects a complete stateless snapshot of
                # all active-area channels whenever transmitting, plus 1 Hz keepalive).
                if out_xyb and (
                    force_instant
                    or _xyb_changed(out_xyb, self._last_xyb_out)
                    or (now_us - self._last_send_us) >= 1_000_000
                ):
                    self._send_xyb(stream_area_id, out_xyb, now_us=now_us)
                    self._last_xyb_out = out_xyb
                    self._last_send_us = now_us
                else:
                    with self._lock:
                        self._dtls_dedup_skips += 1
            elif self._last_xyb_out and (now_us - self._last_send_us) >= 1_000_000:
                # 1 Hz keepalive so Bridge does not auto-close the 10s Entertainment session
                self._send_xyb(stream_area_id, self._last_xyb_out, now_us=now_us)
                self._last_send_us = now_us

            # Sleep precisely until next fixed-cadence tick (or wake immediately on mode/config/flush)
            self._next_tick_us += period_us
            woke_instant = False
            while not self._stop.is_set():
                with self._lock:
                    if self._force_instant_send:
                        woke_instant = True
                        break
                    if self._desired_mode == "native_idle":
                        break
                    if self._desired_stream_channels is None and self._active_stream_channels is not None:
                        break
                wait_us = self._next_tick_us - master_clock_us()
                if wait_us <= 1500:
                    break
                if self._wake.wait(timeout=(wait_us - 1000) / 1_000_000.0):
                    self._wake.clear()
                    with self._lock:
                        if self._force_instant_send:
                            woke_instant = True
                            break
                        if self._desired_mode == "native_idle":
                            break
                        if self._desired_stream_channels is None and self._active_stream_channels is not None:
                            break
                    if not self._get_hue_config().enabled:
                        break
            if woke_instant:
                continue
            with self._lock:
                switching_native = self._desired_mode == "native_idle" and cfg.native_static_idle
            if switching_native:
                continue
            while not self._stop.is_set() and master_clock_us() < self._next_tick_us:
                if self._force_instant_send:
                    break
                time.sleep(0.0002)

    def _send_xyb(
        self,
        area_id: str,
        channels_xyb: List[Tuple[int, float, float, float]],
        now_us: Optional[int] = None,
    ) -> None:
        if not self._dtls:
            return
        try:
            self._seq = (self._seq + 1) & 0xFF
            pkt = build_huestream_v2_xy_raw_packet(area_id, channels_xyb, seq=self._seq)
            t0 = time.perf_counter()
            self._dtls.send(pkt)
            write_ms = (time.perf_counter() - t0) * 1000.0
            ts_us = now_us if now_us is not None else master_clock_us()
            with self._lock:
                if self._dtls_send_ts_us:
                    gap_ms = (ts_us - self._dtls_send_ts_us[-1]) / 1000.0
                    # Record active streaming gaps (ignore 1 Hz static keepalive intervals)
                    if 0.0 < gap_ms < 500.0:
                        self._dtls_gap_ms.append(gap_ms)
                self._dtls_send_ts_us.append(ts_us)
                self._dtls_ssl_write_ms.append(write_ms)
            self.packets_sent += 1
        except Exception as exc:
            self.last_error = str(exc)
            with self._lock:
                self._dtls_reconnects += 1
            logger.warning("Hue DTLS send error (will reconnect): %s", exc)
            self._disconnect()
