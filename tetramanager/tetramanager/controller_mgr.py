"""TetraNode ESP32 discovery, telemetry aggregation, and remote HTTP config/OTA push."""

from __future__ import annotations

import json
import logging
import socket
import threading
import time
from typing import Callable, Dict, List, Optional

import httpx

from .models import ControllerConfig, ControllerTelemetry, StripConfig
from .time_sync import SYNC_PORT

logger = logging.getLogger(__name__)

DISCOVERY_PORT = 4050
NODE_OFFLINE_SEC = 12.0


class ControllerManager:
    def __init__(
        self,
        get_controllers: Callable[[], List[ControllerConfig]],
        on_discovered: Callable[[ControllerConfig], None],
        epoch_id: int,
        http_port: int = 8080,
    ) -> None:
        self._get_controllers = get_controllers
        self._on_discovered = on_discovered
        self._epoch_id = epoch_id
        self._http_port = http_port

        self._lock = threading.Lock()
        self._telemetry: Dict[str, ControllerTelemetry] = {}
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._sock: Optional[socket.socket] = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        except OSError:
            pass
        self._sock.bind(("0.0.0.0", DISCOVERY_PORT))
        self._sock.settimeout(0.5)

        self._thread = threading.Thread(
            target=self._run_loop, name="ControllerDiscovery", daemon=True
        )
        self._thread.start()
        logger.info("ControllerManager listening on UDP %d", DISCOVERY_PORT)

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

    def get_telemetry_map(self) -> Dict[str, ControllerTelemetry]:
        now = time.time()
        with self._lock:
            out: Dict[str, ControllerTelemetry] = {}
            for cid, t in self._telemetry.items():
                copy = t.model_copy()
                copy.online = (now - t.last_seen) <= NODE_OFFLINE_SEC
                out[cid] = copy
            return out

    def _send_pi_beacon(self) -> None:
        if not self._sock:
            return
        msg = json.dumps(
            {
                "type": "pi_hello",
                "sync_port": SYNC_PORT,
                "http_port": self._http_port,
                "epoch_id": str(self._epoch_id),
            }
        ).encode("utf-8")
        try:
            self._sock.sendto(msg, ("255.255.255.255", DISCOVERY_PORT))
        except OSError:
            pass
        # Also send directly to any configured controller IPs (in case broadcast is filtered)
        for ctrl in self._get_controllers():
            if ctrl.ip:
                try:
                    self._sock.sendto(msg, (ctrl.ip, DISCOVERY_PORT))
                except OSError:
                    pass

    def _run_loop(self) -> None:
        assert self._sock is not None
        last_beacon = 0.0

        while not self._stop.is_set():
            now = time.monotonic()
            if now - last_beacon >= 4.0:
                last_beacon = now
                self._send_pi_beacon()

            try:
                data, addr = self._sock.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                break

            try:
                payload = json.loads(data.decode("utf-8", errors="ignore"))
            except json.JSONDecodeError:
                continue

            if not isinstance(payload, dict) or payload.get("type") != "node_hello":
                continue

            node_id = str(payload.get("id", "")).strip().lower()
            if not node_id:
                continue

            node_ip = str(payload.get("ip") or addr[0])
            telem = ControllerTelemetry(
                id=node_id,
                online=True,
                last_seen=time.time(),
                ip=node_ip,
                name=str(payload.get("name", f"TetraNode-{node_id[-4:].upper()}")),
                fw=str(payload.get("fw", "")),
                rssi=int(payload.get("rssi", 0)),
                uptime_s=int(payload.get("uptime_s", 0)),
                free_heap=int(payload.get("free_heap", 0)),
                min_free_heap=int(payload.get("min_free_heap", 0)),
                wifi_reconnects=int(payload.get("wifi_reconnects", 0)),
                reset_reason=str(payload.get("reset_reason", "")),
                boot_partition=str(payload.get("boot_partition", "")),
                ota_state=str(payload.get("ota_state", "")),
                can_rollback=bool(payload.get("can_rollback", False)),
                total_leds=int(payload.get("total_leds", 0)),
                total_channels=int(payload.get("total_channels", 0)),
                max_strips=int(payload.get("max_strips", 8)),
                synced=bool(payload.get("synced", False)),
                rtt_us=int(payload.get("rtt_us", 0)),
                min_rtt_us=int(payload.get("min_rtt_us", 0)),
                offset_us=int(payload.get("offset_us", 0)),
                skew_ppm=float(payload.get("skew_ppm", 0.0)),
                sync_count=int(payload.get("sync_count", 0)),
                last_sync_age_ms=int(payload.get("last_sync_age_ms", -1)),
                buf_depth=int(payload.get("buf_depth", 0)),
                buf_cap=int(payload.get("buf_cap", 0)),
                lead_ms=int(payload.get("lead_ms", 0)),
                rx_frames=int(payload.get("rx_frames", 0)),
                tx_frames=int(payload.get("tx_frames", 0)),
                dropped_late=int(payload.get("dropped_late", 0)),
                dropped_full=int(payload.get("dropped_full", 0)),
                frames_incomplete=int(payload.get("frames_incomplete", 0)),
                frames_superseded=int(payload.get("frames_superseded", 0)),
                playout_error_us=int(payload.get("playout_error_us", 0)),
                playout_error_p99_us=int(payload.get("playout_error_p99_us", 0)),
                wire_time_us=int(payload.get("wire_time_us", 0)),
                rmt_duration_us=int(payload.get("rmt_duration_us", 0)),
                rmt_errors=int(payload.get("rmt_errors", 0)),
                last_frame_ts=int(payload.get("last_frame_ts", 0)),
            )

            with self._lock:
                self._telemetry[node_id] = telem

            # Auto-register newly discovered controllers
            existing = {c.id: c for c in self._get_controllers()}
            if node_id not in existing:
                strips_raw = payload.get("strips") or []
                strips: List[StripConfig] = []
                for s in strips_raw:
                    try:
                        strips.append(StripConfig(**s))
                    except Exception:
                        pass
                if not strips:
                    strips = [StripConfig(pin=16, count=300, color_order="GRB")]

                # Calculate next contiguous 1-based FSEQ start channel
                next_start = 1
                for c in existing.values():
                    end = c.fseq_start_channel + c.total_channels()
                    if end > next_start:
                        next_start = end

                new_ctrl = ControllerConfig(
                    id=node_id,
                    name=telem.name,
                    ip=node_ip,
                    enabled=True,
                    fseq_start_channel=next_start,
                    max_brightness=int(payload.get("max_brightness", 255)),
                    sync_interval_s=int(payload.get("sync_interval_s", 60)),
                    strips=strips,
                )
                logger.info(
                    "Auto-discovered TetraNode '%s' (%s) at %s, start_ch=%d",
                    new_ctrl.name,
                    new_ctrl.id,
                    new_ctrl.ip,
                    new_ctrl.fseq_start_channel,
                )
                self._on_discovered(new_ctrl)
            else:
                changed = False
                if existing[node_id].ip != node_ip:
                    existing[node_id].ip = node_ip
                    changed = True
                # Automatically adopt TetraNode name if node migrated from legacy LIGHTNODE-*
                if existing[node_id].name.startswith("LIGHTNODE-") and telem.name.startswith("TetraNode-"):
                    existing[node_id].name = telem.name
                    changed = True
                if changed:
                    self._on_discovered(existing[node_id])

    async def push_config(self, ctrl: ControllerConfig) -> dict:
        url = f"http://{ctrl.ip}/api/config"
        body = {
            "name": ctrl.name,
            "sync_interval_s": ctrl.sync_interval_s,
            "max_brightness": ctrl.max_brightness,
            "strips": ctrl.hardware_strips(),
        }
        async with httpx.AsyncClient(timeout=4.0) as client:
            resp = await client.post(url, json=body)
            resp.raise_for_status()
            return resp.json()

    async def send_action(self, ip: str, action: str) -> dict:
        """Send /api/identify, /api/resync, or /api/reboot to an ESP32."""
        url = f"http://{ip}/api/{action}"
        async with httpx.AsyncClient(timeout=3.0) as client:
            resp = await client.post(url)
            resp.raise_for_status()
            return resp.json()

    async def push_ota(self, ip: str, firmware_bytes: bytes, filename: str = "tetranode.ino.bin") -> dict:
        """Stream a compiled .bin firmware image to an ESP32 via HTTP /api/ota."""
        url = f"http://{ip}/api/ota"
        files = {"firmware": (filename, firmware_bytes, "application/octet-stream")}
        async with httpx.AsyncClient(timeout=60.0) as client:
            resp = await client.post(url, files=files)
            resp.raise_for_status()
            return resp.json()
