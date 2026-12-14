"""Dedicated-thread 4-timestamp UDP clock sync server (SNTP/PTP-lite).

Runs on its own OS thread outside the asyncio web event loop so HTTP requests
or disk reads never add latency jitter to clock synchronization responses.
"""

from __future__ import annotations

import logging
import secrets
import socket
import struct
import threading
import time
from typing import Optional

from .security import SecurityManager, compute_sync_tag, verify_sync_tag

logger = logging.getLogger(__name__)

SYNC_PORT = 4049
SYNC_MAGIC_REQ = 0x53594E43   # "SYNC"
SYNC_MAGIC_RESP = 0x53594E52  # "SYNR"

# SyncRequest:  magic(u32), version(u8), flags(u8), seq(u16), t1_us(i64), node_id(u64)
REQ_FMT = "<IBBHqQ"
REQ_SIZE = struct.calcsize(REQ_FMT)  # 24 bytes
REQ_V2_SIZE = REQ_SIZE + 16          # 40 bytes (+ 16B HMAC-SHA256 tag)

# SyncResponse: magic(u32), version(u8), flags(u8), seq(u16), t1(i64), t2(i64), t3(i64), epoch_id(u64)
RESP_FMT = "<IBBHqqqQ"
RESP_SIZE = struct.calcsize(RESP_FMT)  # 40 bytes
RESP_V2_SIZE = RESP_SIZE + 16          # 56 bytes (+ 16B HMAC-SHA256 tag)


def master_clock_us() -> int:
    """Authoritative monotonic Raspberry Pi clock in microseconds."""
    return time.monotonic_ns() // 1000


def master_clock_ms() -> int:
    """Authoritative monotonic Raspberry Pi clock in milliseconds (wraps mod 2^32 for DDP)."""
    return (time.monotonic_ns() // 1_000_000) & 0xFFFFFFFF


class TimeSyncServer:
    def __init__(
        self,
        host: str = "0.0.0.0",
        port: int = SYNC_PORT,
        security: Optional[SecurityManager] = None,
    ) -> None:
        self.host = host
        self.port = port
        self._security = security
        self.epoch_id: int = secrets.randbits(63) | 1
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._sock: socket.socket | None = None
        self.requests_handled: int = 0
        self.auth_requests_handled: int = 0
        self.auth_errors: int = 0

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind((self.host, self.port))
        self._sock.settimeout(0.5)

        self._thread = threading.Thread(
            target=self._run_loop, name="TimeSyncServer", daemon=True
        )
        self._thread.start()
        logger.info(
            "TimeSyncServer listening on UDP %s:%d (epoch=%d)",
            self.host,
            self.port,
            self.epoch_id,
        )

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

    def _run_loop(self) -> None:
        assert self._sock is not None
        sock = self._sock
        epoch_id = self.epoch_id
        pack_resp = struct.Struct(RESP_FMT).pack
        unpack_req = struct.Struct(REQ_FMT).unpack_from

        while not self._stop.is_set():
            try:
                data, addr = sock.recvfrom(96)
            except socket.timeout:
                continue
            except OSError:
                break

            t2_us = time.monotonic_ns() // 1000
            if len(data) < REQ_SIZE:
                continue

            magic, version, _flags, seq, t1_us, node_id = unpack_req(data)
            if magic != SYNC_MAGIC_REQ:
                continue

            if version == 2:
                if len(data) < REQ_V2_SIZE or self._security is None:
                    self.auth_errors += 1
                    continue
                mac_hex = f"{node_id:012x}"
                tag = data[REQ_SIZE:REQ_V2_SIZE]
                bundle = self._security.get_node_bundle(mac_hex)
                if bundle is None or not verify_sync_tag(bundle, data[:REQ_SIZE], tag):
                    # Try previous fleet key seamlessly during rotation
                    prev_bundle = self._security.get_prev_node_bundle(mac_hex)
                    if prev_bundle is not None and verify_sync_tag(prev_bundle, data[:REQ_SIZE], tag):
                        bundle = prev_bundle
                    else:
                        self.auth_errors += 1
                        continue
                t3_us = time.monotonic_ns() // 1000
                resp_base = pack_resp(
                    SYNC_MAGIC_RESP, 2, 0, seq, t1_us, t2_us, t3_us, epoch_id
                )
                resp = resp_base + compute_sync_tag(bundle, resp_base)
                try:
                    sock.sendto(resp, addr)
                    self.requests_handled += 1
                    self.auth_requests_handled += 1
                except OSError:
                    pass
                continue

            if version != 1:
                continue

            t3_us = time.monotonic_ns() // 1000
            resp = pack_resp(
                SYNC_MAGIC_RESP, 1, 0, seq, t1_us, t2_us, t3_us, epoch_id
            )
            try:
                sock.sendto(resp, addr)
                self.requests_handled += 1
            except OSError:
                pass
