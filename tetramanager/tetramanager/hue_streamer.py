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
    r: int, g: int, b: int, ww: int = 0, cw: int = 0
) -> Tuple[float, float, float]:
    """Interpolate 5-channel RGBCCT (R, G, B, WW, CW) into Hue CIE 1931 xy + Brightness.

    Maps Warm White (WW) to the ~2700K Planckian locus (x=0.4596, y=0.4105) and
    Cool White (CW) to ~6500K (x=0.3127, y=0.3290) so Philips Hue Gamut C & White
    Ambiance bulbs fire their dedicated warm/cool white LEDs cleanly, matching
    FW1906/WS2811 RGBCCT strips across Warm White, Solid, and xLights playback.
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


def build_huestream_v2_xy_packet(
    area_id: str,
    channels: List[Tuple[int, int, int, int, int, int]],
    seq: int = 0,
) -> bytes:
    """Pack a Hue Entertainment API v2 HueStream binary frame in CIE xy + Brightness mode (0x01).

    Args:
        area_id: 36-char ASCII entertainment_configuration UUID.
        channels: list of (channel_id, r, g, b, ww, cw) 8-bit values.
        seq: 0..255 rolling sequence number.
    """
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
    for ch_id, r, g, b, ww, cw in channels[:20]:
        x, y, bri = rgbcct_to_hue_xy_bri(r, g, b, ww, cw)
        parts.append(
            pack_ch(
                ch_id & 0xFF,
                int(round(x * 65535.0)),
                int(round(y * 65535.0)),
                int(round(bri * 65535.0)),
            )
        )
    return b"".join(parts)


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


# ------------------------------------------------------------------
# Lookahead Pre-Fire Hue Entertainment Streamer Thread
# ------------------------------------------------------------------
class HueEntertainmentStreamer:
    """Streams lookahead-scheduled frames over DTLS 1.2 PSK to a Philips Hue Bridge."""

    def __init__(self, get_hue_config) -> None:
        self._get_hue_config = get_hue_config
        self._lock = threading.Lock()
        self._queue: Deque[Tuple[int, List[Tuple[int, int, int, int, int, int]]]] = collections.deque(maxlen=64)
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: Optional[threading.Thread] = None

        self._dtls: Optional[OpenSslDtlsClient] = None
        self._active_key: Tuple[str, str, str] = ("", "", "")
        self._seq: int = 0
        self._last_enqueue_us: int = 0
        self._last_frame_channels: List[Tuple[int, int, int, int, int, int]] = []
        self._last_send_us: int = 0

        # Live telemetry
        self.connected: bool = False
        self.packets_sent: int = 0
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

    def submit_frame(self, target_us: int, channels: List[Tuple[int, ...]]) -> None:
        """Queue a timestamped Hue RGBCCT frame (downsampled cleanly to hue.max_fps).

        Accepts either 6-tuples (channel_id, r, g, b, ww, cw) or 4-tuples (channel_id, r, g, b).
        """
        cfg: HueConfig = self._get_hue_config()
        if not cfg.enabled or not cfg.bridge_ip or not cfg.area_id or not cfg.client_key:
            return
        if not channels:
            return

        min_gap_us = 1_000_000 // max(5, min(60, cfg.max_fps))
        if target_us - self._last_enqueue_us < min_gap_us:
            return
        self._last_enqueue_us = target_us

        norm: List[Tuple[int, int, int, int, int, int]] = [
            (c[0], c[1], c[2], c[3], c[4], c[5]) if len(c) >= 6 else (c[0], c[1], c[2], c[3], 0, 0)
            for c in channels
        ]

        with self._lock:
            self._queue.append((target_us, norm))
        self._wake.set()

    def get_status(self) -> Dict[str, Any]:
        return {
            "connected": self.connected,
            "packets_sent": self.packets_sent,
            "last_error": self.last_error,
        }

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
                self.connected = True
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
        self.connected = False
        self._active_key = ("", "", "")
        if was_connected:
            cfg = prev_cfg or self._get_hue_config()
            if cfg.bridge_ip and cfg.area_id and cfg.username:
                try:
                    self._set_bridge_stream_state(cfg, "stop")
                except Exception:
                    pass

    def _run_loop(self) -> None:
        retry_after = 0.0

        while not self._stop.is_set():
            cfg: HueConfig = self._get_hue_config()
            ready = bool(cfg.enabled and cfg.bridge_ip and cfg.area_id and cfg.username and cfg.client_key)

            if not ready:
                if self._dtls is not None:
                    self._disconnect(cfg)
                with self._lock:
                    self._queue.clear()
                self._wake.wait(timeout=0.5)
                self._wake.clear()
                continue

            desired_key = (cfg.bridge_ip, cfg.area_id, cfg.client_key)
            if self._dtls is None or self._active_key != desired_key:
                if time.monotonic() < retry_after:
                    self._stop.wait(timeout=0.25)
                    continue
                if not self._connect(cfg):
                    retry_after = time.monotonic() + 5.0
                    continue

            now_us = master_clock_us()
            lead_us = max(0, min(500, cfg.latency_offset_ms)) * 1000

            due_channels: Optional[List[Tuple[int, int, int, int, int, int]]] = None
            wait_sec = 0.05

            with self._lock:
                # Pop latest frame whose pre-fire time (target_us - lead_us) has arrived
                while self._queue:
                    t_us, chs = self._queue[0]
                    fire_us = t_us - lead_us
                    if fire_us <= now_us:
                        self._queue.popleft()
                        due_channels = chs
                    else:
                        wait_sec = min(0.05, (fire_us - now_us) / 1_000_000.0)
                        break

            if due_channels is not None:
                self._send_channels(cfg.area_id, due_channels)
                self._last_frame_channels = due_channels
                self._last_send_us = now_us
            elif self._last_frame_channels and (now_us - self._last_send_us) >= 2_000_000:
                # Keepalive every 2s so Bridge does not auto-close the 10s Entertainment session
                self._send_channels(cfg.area_id, self._last_frame_channels)
                self._last_send_us = now_us
            else:
                self._wake.wait(timeout=max(0.002, wait_sec))
                self._wake.clear()

    def _send_channels(
        self, area_id: str, channels: List[Tuple[int, int, int, int, int, int]]
    ) -> None:
        if not self._dtls:
            return
        try:
            self._seq = (self._seq + 1) & 0xFF
            pkt = build_huestream_v2_xy_packet(area_id, channels, seq=self._seq)
            self._dtls.send(pkt)
            self.packets_sent += 1
        except Exception as exc:
            self.last_error = str(exc)
            logger.warning("Hue DTLS send error (will reconnect): %s", exc)
            self._disconnect()
