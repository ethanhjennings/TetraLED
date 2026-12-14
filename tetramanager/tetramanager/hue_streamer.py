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

from .models import HueConfig
from .time_sync import master_clock_us

logger = logging.getLogger(__name__)

HUE_DTLS_PORT = 2100
HUESTREAM_MAGIC = b"HueStream"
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


async def list_hue_entertainment_areas(bridge_ip: str, username: str) -> List[Dict[str, Any]]:
    """Fetch Entertainment Areas and resolve human-friendly light names for each channel."""
    base = f"https://{bridge_ip}"
    headers = {"hue-application-key": username}
    async with httpx.AsyncClient(verify=False, timeout=6.0) as client:
        cfg_resp = await client.get(f"{base}/clip/v2/resource/entertainment_configuration", headers=headers)
        cfg_resp.raise_for_status()
        configs = cfg_resp.json().get("data") or []

        # Resolve entertainment service rid -> device/light name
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

        areas: List[Dict[str, Any]] = []
        for area in configs:
            area_id = area.get("id", "")
            area_name = (area.get("metadata") or {}).get("name") or area.get("name") or "Entertainment Area"
            channels_out = []
            for ch in area.get("channels") or []:
                ch_id = int(ch.get("channel_id", 0))
                # Pick first member's device name
                ch_name = f"Hue Bulb {ch_id + 1}"
                for member in ch.get("members") or []:
                    svc_rid = (member.get("service") or {}).get("rid")
                    owner_rid = ent_to_owner.get(svc_rid, "")
                    if owner_rid in dev_names:
                        ch_name = dev_names[owner_rid]
                        break
                channels_out.append({"channel_id": ch_id, "name": ch_name})
            channels_out.sort(key=lambda x: x["channel_id"])
            areas.append(
                {
                    "id": area_id,
                    "name": area_name,
                    "status": area.get("status", "inactive"),
                    "channels": channels_out,
                }
            )
        return areas


def _xyb_changed(
    a: List[Tuple[int, float, float, float]],
    b: List[Tuple[int, float, float, float]],
) -> bool:
    """Return True if any channel's CIE xy or brightness changed meaningfully."""
    if len(a) != len(b):
        return True
    for (id1, x1, y1, b1), (id2, x2, y2, b2) in zip(a, b):
        if (
            id1 != id2
            or abs(x1 - x2) > 0.00008
            or abs(y1 - y2) > 0.00008
            or abs(b1 - b2) > 0.00010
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


# ------------------------------------------------------------------
# Lookahead Pre-Fire Hue Entertainment Streamer Thread
# ------------------------------------------------------------------
class HueEntertainmentStreamer:
    """Streams lookahead-scheduled frames over DTLS 1.2 PSK to a Philips Hue Bridge,
    with automatic static-frame deduplication and native CLIP v2 full-brightness idle mode."""

    def __init__(self, get_hue_config) -> None:
        self._get_hue_config = get_hue_config
        self._lock = threading.Lock()
        self._queue: Deque[Tuple[int, List[Tuple[int, int, int, int, int, int]]]] = collections.deque(maxlen=160)
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: Optional[threading.Thread] = None

        self._dtls: Optional[OpenSslDtlsClient] = None
        self._http: Optional[httpx.Client] = None
        self._active_key: Tuple[str, str, str] = ("", "", "")
        self._seq: int = 0
        self._prev_frame: Optional[Tuple[int, List[Tuple[int, int, int, int, int, int]]]] = None
        self._smooth_state: Dict[int, Tuple[float, float, float]] = {}
        self._last_xyb_out: List[Tuple[int, float, float, float]] = []
        self._last_send_us: int = 0
        self._last_sample_us: int = 0
        self._next_tick_us: int = 0
        self._last_fps: int = 0

        # Native CLIP v2 static idle state
        self._desired_mode: str = ""  # "" (boot wait) | "entertainment" | "native_idle"
        self._native_targets: Dict[int, Dict[str, Any]] = {}
        self._last_applied_native: Dict[int, Dict[str, Any]] = {}
        self._last_native_sync_mono: float = 0.0
        self._boot_mono: float = time.monotonic()
        # After a power cut, Zigbee Hue bulbs may rejoin 15-80s after the Pi boots;
        # schedule idempotent state re-sync checkpoints during the first 90s of uptime.
        self._boot_resync_offsets: List[float] = [15.0, 40.0, 80.0]
        self._channel_lights_key: Tuple[str, str] = ("", "")
        self._channel_lights: Dict[int, List[Tuple[str, int, int]]] = {}

        # Live telemetry
        self.connected: bool = False
        self.mode: str = "disconnected"  # "disconnected" | "entertainment" | "native_idle"
        self.packets_sent: int = 0
        self.native_updates_sent: int = 0
        self.last_error: str = ""

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run_loop, name="HueEntertainmentStreamer", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread:
            self._thread.join(timeout=3.0)
            self._thread = None
        self._disconnect()
        self._close_http()

    def notify_config_changed(self) -> None:
        """Wake worker thread immediately after Hue configuration changes."""
        self._wake.set()

    def prepare_entertainment(self) -> None:
        """Request immediate transition into Entertainment DTLS mode (e.g. before a show starts)."""
        with self._lock:
            changed = self._desired_mode != "entertainment"
            self._desired_mode = "entertainment"
        if changed or self.mode != "entertainment":
            self._wake.set()

    def submit_native_idle(self, targets: Dict[int, Dict[str, Any]]) -> None:
        """Request static full-brightness control via native Hue CLIP v2 light endpoints.

        Safe to call at high idle frame rates: compares quantized targets under lock and
        only wakes the worker thread when switching modes or when a bulb's target changed.
        """
        cfg: HueConfig = self._get_hue_config()
        if not cfg.enabled or not cfg.bridge_ip or not cfg.area_id or not cfg.username:
            return
        quantized = {int(ch_id): _quantize_native_target(t) for ch_id, t in targets.items()}
        with self._lock:
            mode_changed = self._desired_mode != "native_idle"
            data_changed = quantized != self._native_targets
            self._desired_mode = "native_idle"
            if data_changed:
                self._native_targets = quantized
            if mode_changed:
                self._queue.clear()
                self._prev_frame = None
        if mode_changed or data_changed:
            self._wake.set()

    def submit_frame(self, target_us: int, channels: List[Tuple[int, ...]]) -> None:
        """Queue a timestamped Hue RGBCCT frame for fixed-cadence 16-bit resampling.

        Never drops incoming frames due to arrival jitter; the playout loop resamples
        at an exact steady cadence (cfg.max_fps) with floating-point linear interpolation.
        """
        cfg: HueConfig = self._get_hue_config()
        if not cfg.enabled or not cfg.bridge_ip or not cfg.area_id or not cfg.client_key:
            return
        if not channels:
            return

        norm: List[Tuple[int, int, int, int, int, int]] = [
            (c[0], c[1], c[2], c[3], c[4], c[5]) if len(c) >= 6 else (c[0], c[1], c[2], c[3], 0, 0)
            for c in channels
        ]

        with self._lock:
            mode_changed = self._desired_mode != "entertainment"
            self._desired_mode = "entertainment"
            # Keep timestamps monotonic in case mode/bridge switches
            if self._queue and target_us < self._queue[-1][0]:
                self._queue.clear()
                self._prev_frame = None
            self._queue.append((target_us, norm))
        if mode_changed or not self.connected:
            self._wake.set()

    def get_status(self) -> Dict[str, Any]:
        return {
            "connected": self.connected,
            "mode": self.mode,
            "packets_sent": self.packets_sent,
            "native_updates_sent": self.native_updates_sent,
            "last_error": self.last_error,
        }

    def _get_http(self) -> httpx.Client:
        if self._http is None:
            self._http = httpx.Client(verify=False, timeout=4.0)
        return self._http

    def _close_http(self) -> None:
        if self._http is not None:
            try:
                self._http.close()
            except Exception:
                pass
            self._http = None

    def _resolve_channel_lights(
        self, cfg: HueConfig
    ) -> Dict[int, List[Tuple[str, int, int]]]:
        """Resolve Entertainment channel_id -> list of (light_rid, min_mirek, max_mirek)."""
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
        owner_to_lights: Dict[str, List[Tuple[str, int, int]]] = {}
        for light in light_resp.json().get("data") or []:
            lid = light.get("id")
            owner = (light.get("owner") or {}).get("rid")
            if not lid or not owner:
                continue
            schema = (light.get("color_temperature") or {}).get("mirek_schema") or {}
            min_m = int(schema.get("mirek_minimum", 153))
            max_m = int(schema.get("mirek_maximum", 500))
            owner_to_lights.setdefault(owner, []).append((lid, min_m, max_m))

        mapping: Dict[int, List[Tuple[str, int, int]]] = {}
        for ch in area.get("channels") or []:
            ch_id = int(ch.get("channel_id", 0))
            seen: set[str] = set()
            entries: List[Tuple[str, int, int]] = []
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

    def _sync_native_idle(
        self,
        cfg: HueConfig,
        targets: Dict[int, Dict[str, Any]],
        duration_ms: int = 100,
        came_from_dtls: bool = False,
    ) -> bool:
        """Push only changed native light states to Hue Bridge via CLIP v2 REST.

        Uses incandescent-style transition durations:
        - Power OFF: ~550 ms filament cool-down
        - Power ON:  ~280 ms filament warm-up
        - Brightness / color slider moves: ~100 ms snappy smooth glide
        """
        try:
            mapping = self._resolve_channel_lights(cfg)
            base = f"https://{cfg.bridge_ip}"
            headers = {"hue-application-key": cfg.username}
            client = self._get_http()

            for ch_id, target in sorted(targets.items()):
                if self._stop.is_set():
                    return False
                with self._lock:
                    if self._desired_mode != "entertainment":
                        pass
                    else:
                        # Abort mid-sync immediately if a show or effect started!
                        return False
                prev = self._last_applied_native.get(ch_id)
                if prev == target:
                    continue
                lights = mapping.get(ch_id)
                if not lights:
                    continue

                prev_on = bool(prev.get("on", False)) if prev is not None else None
                new_on = bool(target.get("on", False))
                if not new_on:
                    # Turning OFF (including from DTLS or already on): incandescent 550 ms cool-down
                    ch_dur_ms = 550 if (came_from_dtls or prev_on is True) else duration_ms
                elif prev_on is False:
                    # Turning ON from off: smooth 280 ms filament warm-up
                    ch_dur_ms = 280
                elif came_from_dtls:
                    ch_dur_ms = 350
                else:
                    # Brightness / warmth / color slider move while already ON: much snappier
                    ch_dur_ms = duration_ms

                for lid, min_m, max_m in lights:
                    if not new_on:
                        payload: Dict[str, Any] = {
                            "on": {"on": False},
                            "dynamics": {"duration": ch_dur_ms},
                        }
                    else:
                        payload = {
                            "on": {"on": True},
                            "dimming": {"brightness": float(target["brightness"])},
                            "dynamics": {"duration": ch_dur_ms},
                        }
                        if "mirek" in target:
                            m = max(min_m, min(max_m, int(target["mirek"])))
                            payload["color_temperature"] = {"mirek": m}
                        elif "xy" in target:
                            x, y = target["xy"]
                            payload["color"] = {"xy": {"x": float(x), "y": float(y)}}

                    resp = client.put(
                        f"{base}/clip/v2/resource/light/{lid}",
                        headers=headers,
                        json=payload,
                    )
                    resp.raise_for_status()
                    self.native_updates_sent += 1

                self._last_applied_native[ch_id] = dict(target)

            self.connected = True
            self.mode = "native_idle"
            self.last_error = ""
            self._last_native_sync_mono = time.monotonic()
            return True
        except Exception as exc:
            self.last_error = f"Native CLIP v2 sync failed: {exc}"
            logger.warning("Hue native idle sync failed: %s", exc)
            self._close_http()
            self._channel_lights_key = ("", "")
            self._channel_lights = {}
            return False

    def _set_bridge_stream_state(self, cfg: HueConfig, action: str) -> None:
        url = f"https://{cfg.bridge_ip}/clip/v2/resource/entertainment_configuration/{cfg.area_id}"
        with httpx.Client(verify=False, timeout=4.0) as client:
            resp = client.put(
                url,
                headers={"hue-application-key": cfg.username},
                json={"action": action},
            )
            resp.raise_for_status()

    def _connect(self, cfg: HueConfig) -> bool:
        self._disconnect()
        try:
            self._set_bridge_stream_state(cfg, "start")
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
                self._active_key = (cfg.bridge_ip, cfg.area_id, cfg.client_key)
                self._last_xyb_out = []
                self._last_send_us = 0
                self._last_sample_us = 0
                self.connected = True
                self.mode = "entertainment"
                self.last_error = ""
                logger.info("Hue Entertainment DTLS connected to %s (area=%s)", cfg.bridge_ip, cfg.area_id)
                return True
            except Exception as exc:
                last_exc = exc
                client.close()

        self.last_error = f"DTLS connect failed: {last_exc}"
        logger.warning("Hue DTLS connect failed: %s", last_exc)
        return False

    def _disconnect(self, prev_cfg: Optional[HueConfig] = None) -> None:
        was_connected = self._dtls is not None
        if self._dtls:
            self._dtls.close()
            self._dtls = None
        if self.mode == "entertainment":
            self.connected = False
            self.mode = "disconnected"
        self._active_key = ("", "", "")
        self._last_xyb_out = []
        if was_connected:
            cfg = prev_cfg or self._get_hue_config()
            if cfg.bridge_ip and cfg.area_id and cfg.username:
                try:
                    self._set_bridge_stream_state(cfg, "stop")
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

        while not self._stop.is_set():
            cfg: HueConfig = self._get_hue_config()
            ready = bool(cfg.enabled and cfg.bridge_ip and cfg.area_id and cfg.username and cfg.client_key)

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
                self._wake.wait(timeout=0.5)
                self._wake.clear()
                continue

            with self._lock:
                desired_mode = self._desired_mode
                native_targets = dict(self._native_targets) if desired_mode == "native_idle" else {}

            # Wait briefly on boot for ShowEngine to tell us whether we're starting in static idle or streaming
            if not desired_mode:
                self._wake.wait(timeout=0.5)
                self._wake.clear()
                continue

            # Native CLIP v2 full-brightness static idle mode (zero Zigbee streaming traffic)
            if desired_mode == "native_idle" and cfg.native_static_idle:
                came_from_dtls = self._dtls is not None
                if came_from_dtls:
                    self._disconnect(cfg)
                    self._smooth_state.clear()
                    self._last_applied_native.clear()
                    self._next_tick_us = 0
                    # Brief settle so Bridge finishes releasing Entertainment lock before light PUTs
                    self._stop.wait(timeout=0.08)

                if native_targets:
                    now_mono = time.monotonic()
                    boot_elapsed = now_mono - self._boot_mono
                    boot_resync_due = bool(
                        self.mode == "native_idle"
                        and self._boot_resync_offsets
                        and boot_elapsed >= self._boot_resync_offsets[0]
                    )
                    needs_sync = (
                        self.mode != "native_idle"
                        or boot_resync_due
                        or any(self._last_applied_native.get(k) != v for k, v in native_targets.items())
                    )
                    if needs_sync:
                        if now_mono < retry_after:
                            self._wake.wait(timeout=0.25)
                            self._wake.clear()
                            continue
                        # Fire power On/Off immediately so Hue starts its incandescent fade in lockstep
                        # with ESP32 LED strips; coalesce rapid brightness slider drags to ~120 ms.
                        power_changed = any(
                            bool((self._last_applied_native.get(k) or {}).get("on", False)) != bool(v.get("on", False))
                            for k, v in native_targets.items()
                            if k in self._last_applied_native
                        )
                        if (
                            not came_from_dtls
                            and not boot_resync_due
                            and not power_changed
                            and (now_mono - self._last_native_sync_mono) < 0.12
                        ):
                            self._wake.wait(timeout=0.12 - (now_mono - self._last_native_sync_mono))
                            self._wake.clear()
                            continue
                        if boot_resync_due:
                            # Force full re-apply of every bulb so any Zigbee bulb that booted late restores its saved state
                            self._last_applied_native.clear()
                        if not self._sync_native_idle(
                            cfg,
                            native_targets,
                            duration_ms=100,
                            came_from_dtls=came_from_dtls,
                        ):
                            retry_after = time.monotonic() + 3.0
                            continue
                        if boot_resync_due:
                            while self._boot_resync_offsets and boot_elapsed >= self._boot_resync_offsets[0]:
                                self._boot_resync_offsets.pop(0)

                self._wake.wait(timeout=0.5)
                self._wake.clear()
                continue

            # Entertainment API v2 (DTLS 1.2 PSK) streaming mode
            if self.mode == "native_idle":
                self._last_applied_native.clear()
                self._close_http()
                self.connected = False
                self.mode = "disconnected"

            desired_key = (cfg.bridge_ip, cfg.area_id, cfg.client_key)
            if self._dtls is None or self._active_key != desired_key:
                if time.monotonic() < retry_after:
                    self._stop.wait(timeout=0.25)
                    continue
                if not self._connect(cfg):
                    retry_after = time.monotonic() + 5.0
                    continue
                self._next_tick_us = 0

            fps = max(5, min(50, cfg.max_fps))
            period_us = 1_000_000 // fps
            now_us = master_clock_us()

            # Drift-free fixed-cadence playout clock (eliminates beat/arrival jitter)
            if self._next_tick_us == 0 or self._last_fps != fps or abs(now_us - self._next_tick_us) > 100_000:
                self._next_tick_us = now_us
                self._last_fps = fps

            lead_us = max(0, min(500, cfg.latency_offset_ms)) * 1000
            play_target_us = now_us + lead_us
            sampled = self._sample_interpolated_frame(play_target_us)

            if sampled is not None:
                dt_ms = (
                    (now_us - self._last_sample_us) / 1000.0
                    if self._last_sample_us > 0 and (now_us - self._last_sample_us) < 250_000
                    else (period_us / 1000.0)
                )
                self._last_sample_us = now_us
                xyb = self._apply_smoothing(sampled, dt_ms=dt_ms, smoothing_ms=float(cfg.smoothing_ms))
                # Static-frame deduplication: only transmit when changed, or 1 Hz keepalive
                if _xyb_changed(xyb, self._last_xyb_out) or (now_us - self._last_send_us) >= 1_000_000:
                    self._send_xyb(cfg.area_id, xyb)
                    self._last_xyb_out = xyb
                    self._last_send_us = now_us
            elif self._last_xyb_out and (now_us - self._last_send_us) >= 1_000_000:
                # 1 Hz keepalive so Bridge does not auto-close the 10s Entertainment session
                self._send_xyb(cfg.area_id, self._last_xyb_out)
                self._last_send_us = now_us

            # Sleep precisely until next fixed-cadence tick (or wake immediately on mode/config change)
            self._next_tick_us += period_us
            while not self._stop.is_set():
                wait_us = self._next_tick_us - master_clock_us()
                if wait_us <= 1500:
                    break
                if self._wake.wait(timeout=(wait_us - 1000) / 1_000_000.0):
                    self._wake.clear()
                    with self._lock:
                        if self._desired_mode == "native_idle":
                            break
                    if not self._get_hue_config().enabled:
                        break
            with self._lock:
                switching_native = self._desired_mode == "native_idle" and cfg.native_static_idle
            if switching_native:
                continue
            while not self._stop.is_set() and master_clock_us() < self._next_tick_us:
                time.sleep(0.0002)

    def _send_xyb(
        self, area_id: str, channels_xyb: List[Tuple[int, float, float, float]]
    ) -> None:
        if not self._dtls:
            return
        try:
            self._seq = (self._seq + 1) & 0xFF
            pkt = build_huestream_v2_xy_raw_packet(area_id, channels_xyb, seq=self._seq)
            self._dtls.send(pkt)
            self.packets_sent += 1
        except Exception as exc:
            self.last_error = str(exc)
            logger.warning("Hue DTLS send error (will reconnect): %s", exc)
            self._disconnect()
