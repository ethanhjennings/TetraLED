"""Paced Timestamped DDP v1 packetizer & UDP transmitter.

Features:
- Standard DDP v1 with TIMECODE flag (0x10, 14-byte header) for jitter-buffered playback
- Fast C-speed global brightness + gamma correction via bytes.translate()
- Automatic multi-packet fragmentation (<= 1440 bytes/packet) with PUSH on the final packet
- Smooth transmit pacing across controllers to avoid Wi-Fi AP burst collisions
"""

from __future__ import annotations

import functools
import logging
import socket
import struct
import time
from typing import Dict, List, Optional, Tuple

from .dither import MIN_LIT_PWM, round_pwm_u8
from .models import ControllerConfig
from .security import SecurityManager, wrap_secure_ddp

logger = logging.getLogger(__name__)

DDP_PORT = 4048
DDP_MAX_PAYLOAD = 1440         # 480 RGB LEDs per plaintext packet (safely below 1500 MTU)
DDP_MAX_PAYLOAD_SECURE = 1400  # Leaves room for 16B TSDP hdr + 14B DDP hdr + 16B tag = 1446B <= MTU
DDP_FLAGS_IMM = 0x40                          # Ver 1 (Immediate, 10-byte header)
DDP_FLAGS_IMM_PUSH = 0x40 | 0x01              # Ver 1 + Push (Immediate latch on ESP32)
DDP_FLAGS_TIMECODE = 0x40 | 0x10              # Ver 1 + Timecode
DDP_FLAGS_TIMECODE_PUSH = 0x40 | 0x10 | 0x01  # Ver 1 + Timecode + Push
DDP_HEADER_IMM_STRUCT = struct.Struct("!BBBBIH")
DDP_HEADER_TC_STRUCT = struct.Struct("!BBBBIHI")


@functools.lru_cache(maxsize=512)
def _build_brightness_gamma_lut_cached(bri_int: int, gam_hundredths: int, min_lit_q: int = 50) -> bytes:
    if bri_int <= 0:
        return bytes(256)
    if bri_int >= 255 and gam_hundredths <= 100:
        return bytes(range(256))
    bri = bri_int / 255.0
    gam = gam_hundredths / 100.0
    min_lit = min_lit_q / 100.0
    table = bytearray(256)
    for v in range(1, 256):
        scaled = ((v / 255.0) ** gam) * bri
        table[v] = round_pwm_u8(scaled * 255.0, min_lit=min_lit)
    return bytes(table)


def build_brightness_gamma_lut(brightness: int, gamma: float, min_lit: float = MIN_LIT_PWM) -> bytes:
    """Precompute (and cache) a 256-byte lookup table applied in C via bytes.translate()."""
    bri_int = max(0, min(255, int(brightness)))
    gam_hundredths = max(100, min(300, int(round(float(gamma) * 100.0))))
    min_lit_q = max(0, min(100, int(round(float(min_lit) * 100.0))))
    return _build_brightness_gamma_lut_cached(bri_int, gam_hundredths, min_lit_q)


class DdpStreamer:
    def __init__(
        self,
        security: Optional[SecurityManager] = None,
        epoch_id: int = 1,
    ) -> None:
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 262144)
        except OSError:
            pass
        self._security = security
        self._epoch_id = int(epoch_id) & 0xFFFFFFFF
        self._ctrl_counters: Dict[str, int] = {}
        self._seq: int = 1
        self.min_lit: float = MIN_LIT_PWM
        self._lut_key: Tuple[int, float, float] = (-1, -1.0, -1.0)
        self._lut: bytes = bytes(range(256))
        self.packets_sent: int = 0
        self.frames_sent: int = 0
        self.controller_frames_sent: Dict[str, int] = {}

    def _next_ctrl_counter(self, controller_id: str) -> int:
        c = self._ctrl_counters.get(controller_id, 0) + 1
        self._ctrl_counters[controller_id] = c
        return c

    def close(self) -> None:
        try:
            self._sock.close()
        except OSError:
            pass

    def _get_lut(self, brightness: int, gamma: float, min_lit: Optional[float] = None) -> bytes:
        ml = round(max(0.0, min(1.0, float(self.min_lit if min_lit is None else min_lit))), 2)
        key = (brightness, round(gamma, 2), ml)
        if key != self._lut_key:
            self._lut = build_brightness_gamma_lut(brightness, gamma, min_lit=ml)
            self._lut_key = key
        return self._lut

    def _next_seq(self) -> int:
        s = self._seq
        self._seq = 1 if s >= 15 else s + 1
        return s

    def send_controller_frame(
        self,
        ip: str,
        channel_data: bytes,
        target_ms: int,
        brightness: int = 255,
        gamma: float = 1.0,
        controller_id: str = "",
        security_mode: str = "open",
        immediate: bool = False,
    ) -> int:
        """Fragment and send a single timestamped or immediate DDP (or TetraSecure DDP) frame to one ESP32."""
        if not ip or not channel_data:
            return 0

        if brightness < 255 or gamma > 1.01:
            lut = self._get_lut(brightness, gamma)
            data = channel_data.translate(lut)
        else:
            data = channel_data

        bundle = None
        use_encrypt = False
        if security_mode in ("auth", "encrypted"):
            if self._security is None or not controller_id:
                return 0
            bundle = self._security.get_node_bundle(controller_id)
            if bundle is None:
                # Fail closed: never downgrade a protected controller to plaintext DDP
                return 0
            use_encrypt = security_mode == "encrypted"

        max_payload = DDP_MAX_PAYLOAD_SECURE if bundle is not None else DDP_MAX_PAYLOAD
        total_len = len(data)
        target_u32 = target_ms & 0xFFFFFFFF
        pack_imm = DDP_HEADER_IMM_STRUCT.pack
        pack_tc = DDP_HEADER_TC_STRUCT.pack
        sock = self._sock
        dest = (ip, DDP_PORT)

        sent = 0
        offset = 0
        complete = True
        while offset < total_len:
            end = min(offset + max_payload, total_len)
            chunk = data[offset:end]
            is_last = end >= total_len
            if immediate:
                flags = DDP_FLAGS_IMM_PUSH if is_last else DDP_FLAGS_IMM
                header = pack_imm(
                    flags,
                    self._next_seq(),
                    0x01,  # RGB raw channel bytes
                    0x01,  # Default display output
                    offset,
                    len(chunk),
                )
            else:
                flags = DDP_FLAGS_TIMECODE_PUSH if is_last else DDP_FLAGS_TIMECODE
                header = pack_tc(
                    flags,
                    self._next_seq(),
                    0x01,  # RGB raw channel bytes
                    0x01,  # Default display output
                    offset,
                    len(chunk),
                    target_u32,
                )
            pkt = header + chunk
            if bundle is not None:
                pkt = wrap_secure_ddp(
                    bundle,
                    pkt,
                    epoch_id=self._epoch_id,
                    counter=self._next_ctrl_counter(controller_id),
                    encrypted=use_encrypt,
                )
            try:
                sock.sendto(pkt, dest)
                sent += 1
            except OSError:
                complete = False
                break
            offset = end

        self.packets_sent += sent
        if complete and sent > 0 and controller_id:
            self.controller_frames_sent[controller_id] = self.controller_frames_sent.get(controller_id, 0) + 1
        return sent if complete else -sent

    def send_paced_frames(
        self,
        controller_frames: List[Tuple[ControllerConfig, bytes]],
        target_ms: int,
        brightness: int,
        gamma: float,
        pace_window_sec: float = 0.012,
        immediate: bool = False,
        count_frame: bool = True,
    ) -> set[str]:
        """Send frames to all provided controllers, evenly paced to prevent Wi-Fi bursts.

        Returns the set of `controller_id`s whose complete frame transmitted without socket error.
        """
        active = [(c, d) for c, d in controller_frames if c.ip and d]
        count = len(active)
        delivered: set[str] = set()
        if count == 0:
            return delivered

        # Only pace when sending to multiple controllers (immediate freezes fire with zero delay)
        eff_window = 0.0 if immediate else max(0.0, float(pace_window_sec))
        gap_sec = (eff_window / count) if (eff_window > 0.0 and count > 1) else 0.0
        # 100 us sleep floor avoids busy syscall churn; accumulating `next_send` naturally
        # staggers into micro-batches when controller count is high or the window is tight.
        min_sleep_sec = 0.0001
        next_send = time.monotonic()

        for idx, (ctrl, data) in enumerate(active):
            sent_res = self.send_controller_frame(
                ip=ctrl.ip,
                channel_data=data,
                target_ms=target_ms,
                brightness=brightness,
                gamma=gamma,
                controller_id=ctrl.id,
                security_mode=ctrl.security_mode,
                immediate=immediate,
            )
            if sent_res > 0 and ctrl.id:
                delivered.add(ctrl.id)
            if gap_sec > 0.0 and idx < count - 1:
                next_send += gap_sec
                sleep_time = next_send - time.monotonic()
                if sleep_time >= min_sleep_sec:
                    time.sleep(sleep_time)

        if count_frame:
            self.frames_sent += 1
        return delivered
