"""Authenticated Real-Time WebSocket Hub for TetraManager (TetraLED).

Provides ultra-low-latency bidirectional RPC for instant UI controls, live multi-client
state sync, progress streaming (3D mapping & .fseq baking), and binary RGB frame
streaming to the browser's 3D room visualizer.
"""

from __future__ import annotations

import asyncio
import collections
import json
import logging
import struct
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Deque, Dict, List, Optional, Set, Tuple

from fastapi import WebSocket

logger = logging.getLogger(__name__)

# Binary preview packet header: magic(4)='TLP1', version(1)=1, flags(1), time_ms(4 uint32), led_count(4 uint32)
PREVIEW_MAGIC = b"TLP1"
PREVIEW_HDR_FMT = "<4sBBII"


@dataclass(eq=False)
class WsClient:
    ws: WebSocket
    role: str = "admin"  # "admin" | "guest"
    subscribed_preview: bool = False
    subscribed_tile_colors: bool = False
    connected_at: float = field(default_factory=time.monotonic)
    _send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    _control_queue: Deque[Tuple[str, asyncio.Future]] = field(default_factory=collections.deque)
    _pending_preview: Optional[bytes] = None
    _pending_preview_futs: List[asyncio.Future] = field(default_factory=list)
    _wake: Optional[asyncio.Event] = None
    _writer_task: Optional[asyncio.Task] = None
    _closed: bool = False
    _on_dead: Optional[Callable[["WsClient"], None]] = None

    def _ensure_writer(self) -> asyncio.AbstractEventLoop:
        loop = asyncio.get_running_loop()
        if self._wake is None:
            self._wake = asyncio.Event()
        if self._writer_task is None or self._writer_task.done():
            self._writer_task = loop.create_task(self._writer_loop())
        return loop

    def close_writer(self) -> None:
        self._closed = True
        while self._control_queue:
            _, fut = self._control_queue.popleft()
            if not fut.done():
                fut.set_result(False)
        self._pending_preview = None
        for fut in self._pending_preview_futs:
            if not fut.done():
                fut.set_result(False)
        self._pending_preview_futs.clear()
        if self._wake is not None:
            self._wake.set()
        task = self._writer_task
        self._writer_task = None
        if task is not None and not task.done():
            try:
                cur = asyncio.current_task()
            except RuntimeError:
                cur = None
            if task is not cur:
                task.cancel()
        cb = self._on_dead
        if cb is not None:
            try:
                cb(self)
            except Exception:
                pass

    async def _writer_loop(self) -> None:
        try:
            while not self._closed:
                # Always drain all pending JSON control messages before sending the next preview frame.
                if self._control_queue:
                    txt, fut = self._control_queue.popleft()
                    try:
                        await asyncio.wait_for(self.ws.send_text(txt), timeout=1.5)
                        if not fut.done():
                            fut.set_result(True)
                    except Exception:
                        if not fut.done():
                            fut.set_result(False)
                        self.close_writer()
                        return
                    continue
                if self._pending_preview is not None:
                    pkt = self._pending_preview
                    futs = self._pending_preview_futs
                    self._pending_preview = None
                    self._pending_preview_futs = []
                    try:
                        await asyncio.wait_for(self.ws.send_bytes(pkt), timeout=0.6)
                        for fut in futs:
                            if not fut.done():
                                fut.set_result(True)
                    except Exception:
                        for fut in futs:
                            if not fut.done():
                                fut.set_result(False)
                        self.close_writer()
                        return
                    continue
                assert self._wake is not None
                self._wake.clear()
                await self._wake.wait()
        except asyncio.CancelledError:
            pass

    async def send_json_safe(self, data: Dict[str, Any]) -> bool:
        if self._closed:
            return False
        try:
            txt = json.dumps(data, separators=(",", ":"))
            loop = self._ensure_writer()
            fut: asyncio.Future = loop.create_future()
            self._control_queue.append((txt, fut))
            assert self._wake is not None
            self._wake.set()
            return bool(await fut)
        except Exception:
            return False

    def enqueue_preview(self, payload: bytes) -> bool:
        """Replace the single pending binary preview frame for this client without spawning a task."""
        if self._closed:
            return False
        try:
            self._ensure_writer()
            # Superseded previews resolve as True (cleanly dropped as stale, not a socket error).
            for old_fut in self._pending_preview_futs:
                if not old_fut.done():
                    old_fut.set_result(True)
            self._pending_preview_futs = []
            self._pending_preview = payload
            assert self._wake is not None
            self._wake.set()
            return True
        except Exception:
            return False

    async def send_bytes_safe(self, payload: bytes) -> bool:
        if self._closed:
            return False
        try:
            loop = self._ensure_writer()
            for old_fut in self._pending_preview_futs:
                if not old_fut.done():
                    old_fut.set_result(True)
            fut: asyncio.Future = loop.create_future()
            self._pending_preview = payload
            self._pending_preview_futs = [fut]
            assert self._wake is not None
            self._wake.set()
            return bool(await fut)
        except Exception:
            return False


class WebSocketHub:
    """Manages active WebSocket sessions with Admin/Guest RBAC & thread-safe push."""

    def __init__(self) -> None:
        self._clients: Set[WsClient] = set()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._last_preview_push: float = 0.0
        self._preview_min_interval: float = 1.0 / 60.0  # Smooth 60 FPS 3D viewport streaming
        self._last_tile_colors_push: float = 0.0
        self._tile_colors_min_interval: float = 0.25  # 4 Hz live Hue-style card color accents

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def client_count(self) -> int:
        return len(self._clients)

    def has_preview_subscribers(self) -> bool:
        return any(c.subscribed_preview for c in self._clients)

    def has_tile_color_subscribers(self) -> bool:
        return any(c.subscribed_tile_colors for c in self._clients)

    async def register(self, ws: WebSocket, role: str) -> WsClient:
        if self._loop is None:
            self._loop = asyncio.get_running_loop()
        client = WsClient(ws=ws, role=role, _on_dead=self._clients.discard)
        self._clients.add(client)
        return client

    def unregister(self, client: WsClient) -> None:
        self._clients.discard(client)
        client.close_writer()

    async def disconnect_guests(self, code: int = 4401, reason: str = "Guest Mode disabled") -> None:
        guests = [c for c in list(self._clients) if c.role == "guest"]
        for c in guests:
            self._clients.discard(c)
            c.close_writer()
            try:
                await c.ws.close(code=code, reason=reason)
            except Exception:
                pass

    async def broadcast_event(
        self,
        event: str,
        admin_data: Any,
        guest_data: Any = None,
        admin_only: bool = False,
        exclude: Optional[WsClient] = None,
    ) -> None:
        if not self._clients:
            return
        targets: list[tuple[WsClient, Any]] = []
        for c in list(self._clients):
            if c is exclude:
                continue
            if c.role == "guest":
                if admin_only:
                    continue
                payload = guest_data if guest_data is not None else admin_data
            else:
                payload = admin_data
            targets.append((c, payload))
        if not targets:
            return
        results = await asyncio.gather(
            *(c.send_json_safe({"event": event, "data": payload}) for c, payload in targets),
            return_exceptions=True,
        )
        for (c, _), ok in zip(targets, results):
            if ok is not True:
                self._clients.discard(c)

    def _enqueue_preview_on_loop(self, time_ms: int, rgb_bytes: bytes, flags: int = 0) -> None:
        subs = [c for c in list(self._clients) if c.subscribed_preview and c.role == "admin"]
        if not subs:
            return
        led_count = len(rgb_bytes) // 3
        pkt = struct.pack(PREVIEW_HDR_FMT, PREVIEW_MAGIC, 1, flags, max(0, int(time_ms)) & 0xFFFFFFFF, led_count) + rgb_bytes
        dead: list[WsClient] = []
        for c in subs:
            if not c.enqueue_preview(pkt):
                dead.append(c)
        for c in dead:
            self._clients.discard(c)

    async def broadcast_preview_rgb(self, time_ms: int, rgb_bytes: bytes, flags: int = 0) -> None:
        self._enqueue_preview_on_loop(time_ms, rgb_bytes, flags)
        await asyncio.sleep(0)

    def push_preview_from_thread(self, time_ms: int, rgb_bytes: bytes, flags: int = 0, force: bool = False) -> None:
        """Non-blocking bridge called by ShowEngine's high-frequency render thread."""
        if not self._loop or not self._clients:
            return
        if not self.has_preview_subscribers():
            return
        now = time.monotonic()
        if not force and (now - self._last_preview_push) < self._preview_min_interval:
            return
        self._last_preview_push = now
        try:
            self._loop.call_soon_threadsafe(
                self._enqueue_preview_on_loop,
                time_ms,
                rgb_bytes,
                flags,
            )
        except Exception:
            pass

    async def broadcast_tile_colors(self, admin_data: Any, guest_data: Any) -> None:
        if not self._clients:
            return
        targets: list[tuple[WsClient, Any]] = []
        for c in list(self._clients):
            if not c.subscribed_tile_colors:
                continue
            targets.append((c, guest_data if c.role == "guest" else admin_data))
        if not targets:
            return
        results = await asyncio.gather(
            *(c.send_json_safe({"event": "tile_colors", "data": payload}) for c, payload in targets),
            return_exceptions=True,
        )
        for (c, _), ok in zip(targets, results):
            if ok is not True:
                self._clients.discard(c)

    def push_tile_colors_from_thread(self, admin_data: Any, guest_data: Any) -> None:
        if not self._loop or not self._clients or not self.has_tile_color_subscribers():
            return
        now = time.monotonic()
        if (now - self._last_tile_colors_push) < self._tile_colors_min_interval:
            return
        self._last_tile_colors_push = now
        try:
            self._loop.call_soon_threadsafe(
                asyncio.ensure_future,
                self.broadcast_tile_colors(admin_data, guest_data),
            )
        except Exception:
            pass

    def push_event_from_thread(
        self,
        event: str,
        admin_data: Any,
        guest_data: Any = None,
        admin_only: bool = False,
    ) -> None:
        if not self._loop or not self._clients:
            return
        try:
            self._loop.call_soon_threadsafe(
                asyncio.ensure_future,
                self.broadcast_event(event, admin_data, guest_data, admin_only=admin_only),
            )
        except Exception:
            pass
