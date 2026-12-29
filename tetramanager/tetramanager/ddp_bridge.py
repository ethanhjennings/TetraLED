"""Live xLights DDP Bridge Receiver (UDP port 4048).

Allows xLights "Output to Lights" to stream standard DDP directly to TetraManager
on the Raspberry Pi (192.168.0.53:4048). TetraManager automatically takes over from
idle mode, converts 3-ch RGB -> 5-ch FW1906 RGBCCT (and applies per-strip/zone
controls), forwards timestamped synchronized DDP to all ESP32 TetraNodes, and
drives Philips Hue Entertainment bulbs over DTLS in real time.

When xLights stops sending for 2 seconds, TetraManager seamlessly returns to its
configured idle mode.
"""

from __future__ import annotations

import logging
import socket
import struct
import threading
import time
from typing import Any, Callable, Dict, Optional, Tuple

logger = logging.getLogger(__name__)

DDP_BRIDGE_PORT = 4048
DDP_FLAG1_VER_MASK = 0xC0
DDP_FLAG1_VER1 = 0x40
DDP_FLAG1_TIMECODE = 0x10
DDP_FLAG1_QUERY = 0x04
DDP_FLAG1_REPLY = 0x02
DDP_FLAG1_PUSH = 0x01
DDP_MAX_CHANNELS = 65536


def parse_ddp_packet(pkt: bytes) -> Optional[Tuple[int, bytes, bool]]:
    """Parse a standard DDP v1 data packet.

    Returns ``(offset, payload, is_push)`` or ``None`` if the packet is invalid
    or is a DDP query/reply/control packet rather than pixel data.
    """
    n = len(pkt)
    if n < 10:
        return None
    flags1 = pkt[0]
    if (flags1 & DDP_FLAG1_VER_MASK) != DDP_FLAG1_VER1:
        return None
    # Ignore DDP discovery queries/replies and control IDs (>= 246)
    if flags1 & (DDP_FLAG1_QUERY | DDP_FLAG1_REPLY):
        return None
    pkt_id = pkt[3]
    if pkt_id >= 246:
        return None

    has_timecode = bool(flags1 & DDP_FLAG1_TIMECODE)
    is_push = bool(flags1 & DDP_FLAG1_PUSH)
    hdr_len = 14 if has_timecode else 10
    if n < hdr_len:
        return None

    offset, data_len = struct.unpack_from("!IH", pkt, 4)
    avail = n - hdr_len
    if data_len > avail:
        data_len = avail
    if offset >= DDP_MAX_CHANNELS or offset + data_len > DDP_MAX_CHANNELS:
        return None

    payload = pkt[hdr_len : hdr_len + data_len]
    return (offset, payload, is_push)


class DdpFrameAssembler:
    """Reassembles multi-packet DDP frames into a contiguous channel buffer."""

    def __init__(self) -> None:
        self._buf = bytearray()

    @property
    def channel_count(self) -> int:
        return len(self._buf)

    def reset(self) -> None:
        self._buf.clear()

    def feed(self, pkt: bytes) -> Optional[bytes]:
        parsed = parse_ddp_packet(pkt)
        if parsed is None:
            return None
        offset, payload, is_push = parsed
        end = offset + len(payload)
        if end > len(self._buf):
            self._buf.extend(bytes(end - len(self._buf)))
        if payload:
            self._buf[offset:end] = payload
        if is_push and len(self._buf) > 0:
            return bytes(self._buf)
        return None


class DdpBridgeReceiver:
    """Background UDP listener that bridges live xLights DDP to TetraManager."""

    def __init__(
        self,
        on_frame: Callable[[bytes, str], None],
        port: int = DDP_BRIDGE_PORT,
        idle_timeout_sec: float = 30.0,
        is_ip_allowed: Optional[Callable[[str], bool]] = None,
        get_block_reason: Optional[Callable[[str], str]] = None,
        blocked_log_interval_sec: float = 30.0,
        blocked_active_sec: float = 15.0,
    ) -> None:
        self._on_frame = on_frame
        self.port = port
        self.idle_timeout_sec = idle_timeout_sec
        self._is_ip_allowed = is_ip_allowed
        self._get_block_reason = get_block_reason
        self._blocked_log_interval_sec = max(1.0, float(blocked_log_interval_sec))
        self._blocked_active_sec = max(1.0, float(blocked_active_sec))

        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._sock: Optional[socket.socket] = None
        self._assembler = DdpFrameAssembler()
        self._last_pkt_mono: float = 0.0
        self._assembly_start_mono: float = 0.0
        self._assembler_source_ip: str = ""
        self._reset_assembler_flag: bool = False

        self._lock = threading.Lock()
        self._listening: bool = False
        self._bind_error: str = ""
        self._last_rx_mono: float = 0.0
        self._source_ip: str = ""
        self._rx_packets: int = 0
        self._rx_frames: int = 0
        self._blocked_packets: int = 0
        self._last_blocked_mono: float = 0.0
        self._last_blocked_ip: str = ""
        self._last_blocked_reason: str = ""
        self._last_blocked_log_mono: float = 0.0
        self._last_blocked_log_key: Tuple[str, str] = ("", "")
        self._blocked_since_log: int = 0
        self._fps_window_start: float = 0.0
        self._fps_window_frames: int = 0
        self._rx_fps: float = 0.0
        self._channels: int = 0

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run_loop, name="DdpBridgeReceiver", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._sock:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        if self._thread:
            self._thread.join(timeout=2.0)
            self._thread = None
        with self._lock:
            self._listening = False

    def clear_active(self) -> None:
        """Immediately release bridge hold so TetraManager returns to idle mode."""
        with self._lock:
            self._last_rx_mono = 0.0
            self._rx_fps = 0.0
            self._reset_assembler_flag = True

    def clear_blocked(self) -> None:
        """Clear active blocked-packet warning state (e.g., after Security Settings update)."""
        with self._lock:
            self._last_blocked_mono = 0.0
            self._last_blocked_ip = ""
            self._last_blocked_reason = ""
            self._last_blocked_log_mono = 0.0
            self._last_blocked_log_key = ("", "")
            self._blocked_since_log = 0

    def is_active(self, timeout_sec: Optional[float] = None) -> bool:
        t = self.idle_timeout_sec if timeout_sec is None else timeout_sec
        with self._lock:
            if self._last_rx_mono <= 0.0:
                return False
            return (time.monotonic() - self._last_rx_mono) < t

    def get_status(self) -> Dict[str, Any]:
        now = time.monotonic()
        with self._lock:
            age = (now - self._last_rx_mono) if self._last_rx_mono > 0.0 else 9999.0
            active = self._last_rx_mono > 0.0 and age < self.idle_timeout_sec
            streaming = active and age < 1.5
            remaining = max(0.0, self.idle_timeout_sec - age) if active else 0.0
            blocked_age = (now - self._last_blocked_mono) if self._last_blocked_mono > 0.0 else None
            blocked_active = blocked_age is not None and blocked_age < self._blocked_active_sec
            return {
                "listening": self._listening,
                "port": self.port,
                "active": active,
                "streaming": streaming,
                "hold_remaining_sec": round(remaining, 1),
                "idle_timeout_sec": self.idle_timeout_sec,
                "source_ip": self._source_ip if active else "",
                "rx_fps": round(self._rx_fps, 1) if streaming else 0.0,
                "rx_frames": self._rx_frames,
                "rx_packets": self._rx_packets,
                "blocked_packets": self._blocked_packets,
                "blocked_active": blocked_active,
                "blocked_source_ip": self._last_blocked_ip if blocked_active else "",
                "blocked_reason": self._last_blocked_reason if blocked_active else "",
                "blocked_age_sec": round(blocked_age, 1) if blocked_age is not None else None,
                "channels": self._channels,
                "error": self._bind_error,
            }

    def _run_loop(self) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 524288)
            except OSError:
                pass
            sock.bind(("0.0.0.0", self.port))
            sock.settimeout(0.25)
            self._sock = sock
            with self._lock:
                self._listening = True
                self._bind_error = ""
            logger.info("Live xLights DDP Bridge listening on UDP 0.0.0.0:%d", self.port)
        except OSError as exc:
            with self._lock:
                self._listening = False
                self._bind_error = str(exc)
            logger.error("Failed to bind DDP Bridge UDP port %d: %s", self.port, exc)
            sock.close()
            return

        while not self._stop.is_set():
            try:
                pkt, addr = sock.recvfrom(2048)
            except socket.timeout:
                continue
            except OSError:
                if self._stop.is_set():
                    break
                continue

            if self._is_ip_allowed is not None and not self._is_ip_allowed(addr[0]):
                src_ip = addr[0]
                now_blk = time.monotonic()
                reason = ""
                if self._get_block_reason is not None:
                    try:
                        reason = str(self._get_block_reason(src_ip) or "")
                    except Exception:
                        reason = ""
                reason = reason or "blocked"
                should_log = False
                batch_cnt = 0
                total_blk = 0
                with self._lock:
                    self._blocked_packets += 1
                    self._last_blocked_mono = now_blk
                    self._last_blocked_ip = src_ip
                    self._last_blocked_reason = reason
                    self._blocked_since_log += 1
                    key = (src_ip, reason)
                    if (
                        self._last_blocked_log_mono <= 0.0
                        or self._last_blocked_log_key != key
                        or (now_blk - self._last_blocked_log_mono) >= self._blocked_log_interval_sec
                    ):
                        should_log = True
                        batch_cnt = self._blocked_since_log
                        total_blk = self._blocked_packets
                        self._blocked_since_log = 0
                        self._last_blocked_log_mono = now_blk
                        self._last_blocked_log_key = key
                if should_log:
                    if reason == "disabled":
                        hint = "DDP Bridge is disabled in Settings -> Security"
                    elif reason == "ip_not_allowed":
                        hint = "sender IP is not in Allowed xLights Sender IP(s) in Settings -> Security"
                    else:
                        hint = "blocked by DDP Bridge security policy in Settings -> Security"
                    logger.warning(
                        "Live xLights DDP Bridge blocked %d UDP %d packet(s) from %s (%d total) — %s",
                        batch_cnt,
                        self.port,
                        src_ip,
                        total_blk,
                        hint,
                    )
                continue

            src_ip = addr[0]
            now = time.monotonic()
            with self._lock:
                force_reset = self._reset_assembler_flag
                self._reset_assembler_flag = False
            pkt_expired = (self._last_pkt_mono > 0.0) and ((now - self._last_pkt_mono) >= self.idle_timeout_sec)
            assembly_expired = (
                self._assembly_start_mono > 0.0
                and ((now - self._assembly_start_mono) >= self.idle_timeout_sec)
            )
            source_changed = bool(self._assembler_source_ip) and (self._assembler_source_ip != src_ip)
            if force_reset or pkt_expired or assembly_expired or source_changed:
                self._assembler.reset()
                self._assembly_start_mono = 0.0
            if self._assembly_start_mono <= 0.0:
                self._assembly_start_mono = now
            self._last_pkt_mono = now
            self._assembler_source_ip = src_ip
            frame = self._assembler.feed(pkt)
            if frame is not None:
                self._assembly_start_mono = 0.0

            with self._lock:
                self._rx_packets += 1
                self._channels = self._assembler.channel_count

            if frame is not None:
                with self._lock:
                    was_active = (
                        self._last_rx_mono > 0.0
                        and (now - self._last_rx_mono) < self.idle_timeout_sec
                    )
                    self._last_rx_mono = now
                    self._source_ip = addr[0]
                    self._rx_frames += 1
                    if self._last_blocked_ip == addr[0]:
                        self._last_blocked_mono = 0.0
                        self._last_blocked_ip = ""
                        self._last_blocked_reason = ""
                        self._blocked_since_log = 0
                    if self._fps_window_start <= 0.0:
                        self._fps_window_start = now
                        self._fps_window_frames = 1
                    else:
                        self._fps_window_frames += 1
                        dt = now - self._fps_window_start
                        if dt >= 0.5:
                            self._rx_fps = self._fps_window_frames / dt
                            self._fps_window_start = now
                            self._fps_window_frames = 0
                if not was_active:
                    logger.info(
                        "Live xLights DDP Bridge active from %s (%d channels)",
                        addr[0],
                        len(frame),
                    )
                try:
                    self._on_frame(frame, addr[0])
                except Exception as exc:
                    logger.warning("DDP Bridge frame dispatch error: %s", exc)

        try:
            sock.close()
        except OSError:
            pass
        self._sock = None
        with self._lock:
            self._listening = False
