"""TetraNode ESP32 discovery, telemetry aggregation, and authenticated HTTP config/OTA push."""

from __future__ import annotations

import hashlib
import json
import logging
import socket
import threading
import time
from typing import Any, Callable, Dict, List, Optional

import httpx

from .models import ControllerConfig, ControllerTelemetry, StripConfig
from .security import (
    NodeKeyBundle,
    SecurityManager,
    VALID_SEC_MODES,
    build_http_auth_headers,
    build_ota_upload,
    decrypt_discovery_envelope,
    decrypt_http_response_envelope,
    encrypt_discovery_envelope,
    encrypt_http_json_envelope,
    normalize_mac,
    sign_pi_hello,
    verify_node_hello,
)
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
        security: Optional[SecurityManager] = None,
    ) -> None:
        self._get_controllers = get_controllers
        self._on_discovered = on_discovered
        self._epoch_id = epoch_id
        self._http_port = http_port
        self._security = security

        self._lock = threading.Lock()
        self._telemetry: Dict[str, ControllerTelemetry] = {}
        self._pi_hello_ts: int = int(time.time() * 1000)
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._sock: Optional[socket.socket] = None
        self.rejected_discovery_packets: int = 0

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

    def _next_hello_ts(self) -> int:
        with self._lock:
            now_ms = int(time.time() * 1000)
            self._pi_hello_ts = max(self._pi_hello_ts + 1, now_ms)
            return self._pi_hello_ts

    def _send_unicast_pi_hello(
        self,
        ip: str,
        node_id: str,
        key_fp: str = "",
        sec_mode: str = "open",
    ) -> None:
        if not self._sock or not ip:
            return
        ts = self._next_hello_ts()
        msg_obj: Dict[str, Any] = {
            "type": "pi_hello",
            "sync_port": SYNC_PORT,
            "http_port": self._http_port,
            "epoch_id": str(self._epoch_id),
            "target_id": normalize_mac(node_id),
            "ts": ts,
        }
        wire_obj: Dict[str, Any] = msg_obj
        if self._security is not None and node_id:
            bundle = self._security.get_bundle_for_fingerprint(node_id, key_fp)
            if bundle is not None:
                if sec_mode == "encrypted":
                    wire_obj = encrypt_discovery_envelope(bundle, "pi_hello", node_id, msg_obj)
                else:
                    msg_obj["disc_auth"] = sign_pi_hello(
                        bundle, node_id, SYNC_PORT, str(self._epoch_id), ts
                    )
        try:
            self._sock.sendto(json.dumps(wire_obj).encode("utf-8"), (ip, DISCOVERY_PORT))
        except OSError:
            pass

    def _send_pi_beacon(self) -> None:
        if not self._sock:
            return
        # Broadcast unsigned discovery beacon for legacy / unpaired nodes
        bcast_msg = json.dumps(
            {
                "type": "pi_hello",
                "sync_port": SYNC_PORT,
                "http_port": self._http_port,
                "epoch_id": str(self._epoch_id),
            }
        ).encode("utf-8")
        try:
            self._sock.sendto(bcast_msg, ("255.255.255.255", DISCOVERY_PORT))
        except OSError:
            pass

        # Send per-node signed or AES-256-GCM encrypted unicast pi_hello to every configured controller
        telem_map = self.get_telemetry_map()
        for ctrl in self._get_controllers():
            if ctrl.ip:
                t = telem_map.get(ctrl.id)
                fp = t.key_fp if t else ""
                mode = (t.sec_mode if t and t.sec_paired else ctrl.security_mode) or "open"
                self._send_unicast_pi_hello(ctrl.ip, ctrl.id, key_fp=fp, sec_mode=mode)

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
                try:
                    payload = json.loads(data.decode("utf-8", errors="ignore"))
                except json.JSONDecodeError:
                    continue

                if not isinstance(payload, dict):
                    continue

                decrypted_disc = False
                if payload.get("type") == "enc_hello":
                    if self._security is None or not self._security.has_fleet_key():
                        continue
                    enc_id = normalize_mac(str(payload.get("id", "")))
                    enc_fp = str(payload.get("key_fp", "")).strip().lower()
                    if not enc_id:
                        continue
                    bundle = self._security.get_bundle_for_fingerprint(enc_id, enc_fp)
                    if bundle is None:
                        continue
                    try:
                        payload = decrypt_discovery_envelope(bundle, "node_hello", enc_id, payload)
                        decrypted_disc = True
                    except Exception:
                        continue

                if payload.get("type") != "node_hello":
                    continue

                node_id = normalize_mac(str(payload.get("id", "")))
                if not node_id:
                    continue

                node_ip = str(payload.get("ip") or addr[0])
                sec_mode = str(payload.get("sec_mode", "open")).lower()
                if sec_mode not in VALID_SEC_MODES:
                    sec_mode = "open"
                sec_paired = bool(payload.get("sec_paired", False))
                key_fp = str(payload.get("key_fp", "")).strip().lower()
                disc_auth = str(payload.get("disc_auth", "")).strip().lower()
                disc_ts = int(payload.get("disc_ts", 0))
                hw_sec = payload.get("hw_sec") if isinstance(payload.get("hw_sec"), dict) else {}

                key_match: Optional[bool] = None
                disc_verified = decrypted_disc
                if self._security is not None and self._security.has_fleet_key():
                    cur_bundle = self._security.get_node_bundle(node_id)
                    if sec_paired and key_fp:
                        key_match = bool(cur_bundle and cur_bundle.key_fp == key_fp)
                        if not disc_verified:
                            match_bundle = self._security.get_bundle_for_fingerprint(node_id, key_fp)
                            if match_bundle is not None and disc_auth:
                                disc_verified = verify_node_hello(
                                    match_bundle,
                                    node_id,
                                    node_ip,
                                    disc_ts,
                                    sec_mode,
                                    key_fp,
                                    disc_auth,
                                )
                    elif not sec_paired:
                        key_match = None

                existing = {c.id: c for c in self._get_controllers()}
                if (
                    self._security is not None
                    and self._security.strict_discovery()
                    and self._security.has_fleet_key()
                    and node_id not in existing
                    and not disc_verified
                ):
                    # Strict discovery blocks unknown unauthenticated devices from auto-registering
                    continue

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
                    frame_interp=bool(payload.get("frame_interp", True)),
                    temporal_dither=bool(payload.get("temporal_dither", False)),
                    white_dither=bool(payload.get("white_dither", False)),
                    interp_frames=int(payload.get("interp_frames", 0)),
                    interp_fps=int(payload.get("interp_fps", 0)),
                    max_interp_fps=int(payload.get("max_interp_fps", 0)),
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
                    sec_mode=sec_mode,
                    sec_paired=sec_paired,
                    key_fp=key_fp,
                    key_match=key_match,
                    disc_verified=disc_verified,
                    sec_http_err=int(payload.get("sec_http_err", 0)),
                    sec_ddp_err=int(payload.get("sec_ddp_err", 0)),
                    sec_replay_drop=int(payload.get("sec_replay_drop", 0)),
                    sec_sync_err=int(payload.get("sec_sync_err", 0)),
                    sec_disc_err=int(payload.get("sec_disc_err", 0)),
                    hw_sec=hw_sec,
                    relay_enabled=bool(payload.get("relay_enabled", False)),
                    relay_pin=int(payload.get("relay_pin", 18)),
                    relay_invert=bool(payload.get("relay_invert", True)),
                    relay_power_save=bool(payload.get("relay_power_save", False)),
                    relay_idle_off_s=max(5, min(86400, int(payload.get("relay_idle_off_s", 300) or 300))),
                    relay_boot_delay_ms=max(0, min(5000, int(payload.get("relay_boot_delay_ms", 250) or 0))),
                    relay_on=bool(payload.get("relay_on", False)),
                    relay_state=str(payload.get("relay_state", "disabled") or "disabled"),
                    eth_off_pin=(
                        max(-1, min(48, int(payload["eth_off_pin"])))
                        if payload.get("eth_off_pin") is not None
                        else -1
                    ),
                    strips=[
                        {
                            "enabled": bool(s.get("enabled", True)),
                            "pin": int(s.get("pin", 16)),
                            "count": int(s.get("count", 0)),
                            "strip_type": str(s.get("strip_type", "ws281x")),
                            "color_order": str(s.get("color_order", "GRB")),
                            "swap_white": str(s.get("swap_white", "none")),
                            "reversed": bool(s.get("reversed", False)),
                            "start_channel": int(s.get("start_channel", 0)),
                        }
                        for s in (payload.get("strips") or [])
                        if isinstance(s, dict)
                    ],
                )

                with self._lock:
                    self._telemetry[node_id] = telem

                # If a USB-paired secured node is unsynced / just appeared, immediately reply with
                # a signed or encrypted unicast pi_hello so it discovers Pi IP & locks Clock Sync v2 in <100ms!
                if sec_paired and disc_verified and not telem.synced:
                    self._send_unicast_pi_hello(node_ip, node_id, key_fp=key_fp, sec_mode=sec_mode)

                # Auto-register newly discovered controllers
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

                    next_start = 1
                    for c in existing.values():
                        end = max(c.fseq_start_channel + c.total_channels(), c.fseq_end_channel() + 1)
                        if end > next_start:
                            next_start = end

                    effective_sec_mode = sec_mode if (sec_paired and key_match) else "open"
                    new_ctrl = ControllerConfig(
                        id=node_id,
                        name=telem.name,
                        ip=node_ip,
                        enabled=True,
                        fseq_start_channel=next_start,
                        max_brightness=int(payload.get("max_brightness", 255)),
                        frame_interp=bool(payload.get("frame_interp", True)),
                        temporal_dither=bool(payload.get("temporal_dither", False)),
                        white_dither=bool(payload.get("white_dither", False)),
                        sync_interval_s=int(payload.get("sync_interval_s", 60)),
                        relay_enabled=bool(payload.get("relay_enabled", False)),
                        relay_pin=max(0, min(48, int(payload.get("relay_pin", 18)))),
                        relay_invert=bool(payload.get("relay_invert", True)),
                        relay_power_save=bool(payload.get("relay_power_save", False)),
                        relay_idle_off_s=max(5, min(86400, int(payload.get("relay_idle_off_s", 300) or 300))),
                        relay_boot_delay_ms=max(0, min(5000, int(payload.get("relay_boot_delay_ms", 250) or 0))),
                        eth_off_pin=telem.eth_off_pin,
                        security_mode=effective_sec_mode,
                        strips=strips,
                    )
                    logger.info(
                        "Auto-discovered TetraNode '%s' (%s) at %s, start_ch=%d, sec=%s",
                        new_ctrl.name,
                        new_ctrl.id,
                        new_ctrl.ip,
                        new_ctrl.fseq_start_channel,
                        effective_sec_mode,
                    )
                    self._on_discovered(new_ctrl)
                    if sec_paired and disc_verified:
                        self._send_unicast_pi_hello(node_ip, node_id, key_fp=key_fp, sec_mode=sec_mode)
                else:
                    changed = False
                    ctrl = existing[node_id]
                    is_protected = ctrl.security_mode in ("auth", "encrypted")
                    if ctrl.ip != node_ip and (not is_protected or disc_verified):
                        ctrl.ip = node_ip
                        changed = True
                    if (
                        ctrl.name.startswith("LIGHTNODE-")
                        and telem.name.startswith("TetraNode-")
                        and (not is_protected or disc_verified)
                    ):
                        ctrl.name = telem.name
                        changed = True
                    # Keep persisted security_mode synced ONLY on verified discovery reports; an
                    # unverified packet claiming open mode is visible in telemetry but must not
                    # silently downgrade a paired controller's configured protection.
                    if sec_paired and key_match and disc_verified and ctrl.security_mode != sec_mode:
                        ctrl.security_mode = sec_mode
                        changed = True
                    if changed:
                        self._on_discovered(ctrl)
            except Exception as exc:
                self.rejected_discovery_packets += 1
                logger.debug("Ignored malformed discovery packet from %s: %s", addr[0] if addr else "?", exc)

    # ------------------------------------------------------------------
    # Authenticated & Hardware-Encrypted HTTP Control / OTA Client
    # ------------------------------------------------------------------
    async def _fetch_challenge(self, client: httpx.AsyncClient, ip: str) -> Optional[dict]:
        """Fetch a single-use 128-bit HW TRNG challenge from a v1.5.0+ node (None on legacy v1.4.1)."""
        resp = await client.get(f"http://{ip}/api/auth/challenge")
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        return resp.json()

    def _resolve_bundle(
        self,
        node_mac: str,
        key_fp: str = "",
        override_bundle: Optional[NodeKeyBundle] = None,
    ) -> Optional[NodeKeyBundle]:
        if override_bundle is not None:
            return override_bundle
        if self._security is None:
            return None
        return self._security.get_bundle_for_fingerprint(node_mac, key_fp)

    def _maybe_decrypt_response(
        self,
        raw_obj: Dict[str, Any],
        method: str,
        path: str,
        nonce: str,
        bundles: List[Optional[NodeKeyBundle]],
    ) -> Dict[str, Any]:
        if raw_obj.get("enc") != 1:
            return raw_obj
        last_err: Optional[Exception] = None
        for b in bundles:
            if b is None:
                continue
            try:
                return decrypt_http_response_envelope(b, method, path, nonce, raw_obj)
            except Exception as exc:
                last_err = exc
        raise RuntimeError(f"Failed to decrypt ESP32 response for {method} {path}: {last_err}")

    async def _signed_get(
        self,
        ip: str,
        path: str,
        node_id: str = "",
        override_bundle: Optional[NodeKeyBundle] = None,
        timeout: float = 4.0,
    ) -> dict:
        url = f"http://{ip}{path}"
        async with httpx.AsyncClient(timeout=timeout) as client:
            ch = await self._fetch_challenge(client, ip)
            if ch is None:
                resp = await client.get(url)
                resp.raise_for_status()
                return resp.json()

            sec_paired = bool(ch.get("sec_paired", False))
            key_fp = str(ch.get("key_fp", "")).lower()
            nonce = str(ch.get("nonce", ""))
            node_mac = normalize_mac(str(ch.get("id") or node_id))
            headers: Dict[str, str] = {}
            bundle: Optional[NodeKeyBundle] = None
            if sec_paired:
                bundle = self._resolve_bundle(node_mac, key_fp, override_bundle)
                if bundle is None:
                    raise RuntimeError(
                        f"Node {node_mac} is paired (fp={key_fp}) but no matching Fleet Password is configured"
                    )
                headers.update(build_http_auth_headers(bundle, "GET", path, nonce, b""))

            resp = await client.get(url, headers=headers)
            resp.raise_for_status()
            return self._maybe_decrypt_response(resp.json(), "GET", path, nonce, [bundle])

    async def _signed_post(
        self,
        ip: str,
        path: str,
        json_body: Optional[dict] = None,
        node_id: str = "",
        override_bundle: Optional[NodeKeyBundle] = None,
        response_bundle: Optional[NodeKeyBundle] = None,
        timeout: float = 4.0,
    ) -> dict:
        url = f"http://{ip}{path}"
        async with httpx.AsyncClient(timeout=timeout) as client:
            ch = await self._fetch_challenge(client, ip)
            if ch is None:
                if node_id:
                    cfg_ctrl = next((c for c in self._get_controllers() if c.id == node_id), None)
                    if cfg_ctrl is not None and cfg_ctrl.security_mode in ("auth", "encrypted"):
                        raise RuntimeError(
                            f"Refusing unsigned HTTP fallback for protected controller '{cfg_ctrl.name}'"
                        )
                # Legacy v1.4.1 node (no challenge endpoint)
                resp = await client.post(url, json=json_body) if json_body is not None else await client.post(url)
                resp.raise_for_status()
                return resp.json()

            sec_paired = bool(ch.get("sec_paired", False))
            sec_mode = str(ch.get("sec_mode", "open")).lower()
            key_fp = str(ch.get("key_fp", "")).lower()
            nonce = str(ch.get("nonce", ""))
            node_mac = normalize_mac(str(ch.get("id") or node_id))

            plain_str = json.dumps(json_body, separators=(",", ":")) if json_body is not None else ""
            raw_bytes = plain_str.encode("utf-8")
            headers: Dict[str, str] = {}
            if json_body is not None:
                headers["Content-Type"] = "application/json"

            auth_bundle: Optional[NodeKeyBundle] = None
            if sec_paired:
                auth_bundle = self._resolve_bundle(node_mac, key_fp, override_bundle)
                if auth_bundle is None:
                    raise RuntimeError(
                        f"Node {node_mac} is paired (fp={key_fp}) but no matching Fleet Password is configured"
                    )
                if json_body is not None and sec_mode == "encrypted":
                    raw_bytes = encrypt_http_json_envelope(
                        auth_bundle, "POST", path, nonce, plain_str
                    ).encode("utf-8")
                headers.update(build_http_auth_headers(auth_bundle, "POST", path, nonce, raw_bytes))

            resp = await client.post(url, content=raw_bytes, headers=headers)
            resp.raise_for_status()
            return self._maybe_decrypt_response(
                resp.json(), "POST", path, nonce, [response_bundle, auth_bundle]
            )

    @staticmethod
    def _normalize_hw_strip_layout(strips: List[dict]) -> List[Tuple[int, int, str, str, str]]:
        out: List[Tuple[int, int, str, str, str]] = []
        for s in strips or []:
            if not isinstance(s, dict):
                continue
            if not bool(s.get("enabled", True)) or int(s.get("count", 0) or 0) <= 0:
                continue
            out.append(
                (
                    int(s.get("pin", 16)),
                    int(s.get("count", 0)),
                    str(s.get("strip_type", "ws281x")).strip().lower(),
                    str(s.get("color_order", "GRB")).strip().upper(),
                    str(s.get("swap_white") or "none").strip().lower(),
                )
            )
        return out

    async def push_config(self, ctrl: ControllerConfig) -> dict:
        from .engine.core import ShowEngine
        from .models import MAX_NODE_DDP_CHANNELS

        ShowEngine.validate_shared_pins(ctrl)
        req_ch = max(ctrl.total_channels(), ctrl.hardware_total_channels())
        if req_ch > MAX_NODE_DDP_CHANNELS:
            raise ValueError(
                f"Controller requires {req_ch} DDP channels, exceeding node maximum of {MAX_NODE_DDP_CHANNELS}"
            )
        hw_strips = ctrl.hardware_strips()
        with self._lock:
            telem = self._telemetry.get(ctrl.id)
            known_max_strips = int(getattr(telem, "max_strips", 0) or 0) if telem is not None else 0
        if known_max_strips > 0 and len(hw_strips) > known_max_strips:
            raise ValueError(
                f"Controller '{ctrl.name}' requires {len(hw_strips)} physical GPIO outputs, "
                f"exceeding this board's hardware max_strips ({known_max_strips})"
            )
        body = {
            "name": ctrl.name,
            "sync_interval_s": ctrl.sync_interval_s,
            "max_brightness": ctrl.max_brightness,
            "frame_interp": bool(ctrl.frame_interp),
            "temporal_dither": bool(ctrl.temporal_dither),
            "white_dither": bool(ctrl.white_dither),
            "relay_enabled": bool(ctrl.relay_enabled),
            "relay_pin": int(ctrl.relay_pin),
            "relay_invert": bool(ctrl.relay_invert),
            "relay_power_save": bool(ctrl.relay_power_save),
            "relay_idle_off_s": int(ctrl.relay_idle_off_s),
            "relay_boot_delay_ms": int(ctrl.relay_boot_delay_ms),
            "eth_off_pin": int(ctrl.eth_off_pin),
            "strips": hw_strips,
        }
        resp = await self._signed_post(ctrl.ip, "/api/config", body, node_id=ctrl.id, timeout=4.0)
        if isinstance(resp, dict) and ("strips" in resp or "relay_enabled" in resp or "max_strips" in resp):
            # Reflect the node's ACTUAL confirmed hardware state in telemetry (never the unapplied request!)
            self._apply_pushed_config_to_telemetry(ctrl.id, resp)
        elif isinstance(resp, dict) and not resp.get("error"):
            self._apply_pushed_config_to_telemetry(ctrl.id, body)

        if isinstance(resp, dict):
            if resp.get("error"):
                raise RuntimeError(f"TetraNode rejected config: {resp.get('error')}")
            if resp.get("rmt_init_ok") is False:
                raise RuntimeError(
                    f"TetraNode '{ctrl.name}' failed RMT initialization for requested outputs"
                )
            rep_max = int(resp.get("max_strips") or 0)
            if rep_max > 0 and len(hw_strips) > rep_max:
                raise RuntimeError(
                    f"TetraNode '{ctrl.name}' supports at most {rep_max} physical outputs (requested {len(hw_strips)})"
                )
            if isinstance(resp.get("strips"), list):
                req_norm = self._normalize_hw_strip_layout(hw_strips)
                app_norm = self._normalize_hw_strip_layout(resp["strips"])
                if app_norm != req_norm:
                    raise RuntimeError(
                        f"TetraNode '{ctrl.name}' applied {len(app_norm)} physical output(s) "
                        f"that do not match the {len(req_norm)} requested output(s)"
                    )
            if "active_strips" in resp and resp.get("active_strips") is not None:
                act = int(resp.get("active_strips") or 0)
                want_en = len(self._normalize_hw_strip_layout(hw_strips))
                if act < want_en:
                    raise RuntimeError(
                        f"TetraNode '{ctrl.name}' initialized only {act}/{want_en} RMT strip outputs"
                    )
        return resp

    def _apply_pushed_config_to_telemetry(self, node_id: str, data: dict) -> None:
        """Immediately reflect a confirmed /api/config push in cached telemetry so drift clears."""
        if not node_id or not isinstance(data, dict):
            return
        with self._lock:
            t = self._telemetry.get(node_id)
            if t is None:
                return
            if "relay_enabled" in data:
                t.relay_enabled = bool(data.get("relay_enabled"))
            if "relay_pin" in data:
                t.relay_pin = max(0, min(48, int(data.get("relay_pin", t.relay_pin))))
            if "relay_invert" in data:
                t.relay_invert = bool(data.get("relay_invert"))
            if "relay_power_save" in data:
                t.relay_power_save = bool(data.get("relay_power_save"))
            if "relay_idle_off_s" in data:
                t.relay_idle_off_s = max(5, min(86400, int(data.get("relay_idle_off_s") or 300)))
            if "relay_boot_delay_ms" in data:
                t.relay_boot_delay_ms = max(0, min(5000, int(data.get("relay_boot_delay_ms") or 0)))
            if "relay_state" in data and data.get("relay_state"):
                t.relay_state = str(data.get("relay_state"))
                t.relay_on = t.relay_state in ("on", "warming")
            if "eth_off_pin" in data and data.get("eth_off_pin") is not None:
                t.eth_off_pin = max(-1, min(48, int(data.get("eth_off_pin"))))
            if isinstance(data.get("strips"), list):
                t.strips = [
                    {
                        "enabled": bool(s.get("enabled", True)),
                        "pin": int(s.get("pin", 16)),
                        "count": int(s.get("count", 0)),
                        "strip_type": str(s.get("strip_type", "ws281x")),
                        "color_order": str(s.get("color_order", "GRB")),
                        "swap_white": str(s.get("swap_white", "none")),
                        "reversed": bool(s.get("reversed", False)),
                        "start_channel": int(s.get("start_channel", 0)),
                    }
                    for s in data["strips"]
                    if isinstance(s, dict)
                ]
            if "max_strips" in data and data.get("max_strips"):
                t.max_strips = max(1, min(16, int(data.get("max_strips") or t.max_strips)))
            if "frame_interp" in data:
                t.frame_interp = bool(data.get("frame_interp"))
            if "temporal_dither" in data:
                t.temporal_dither = bool(data.get("temporal_dither"))
            if "white_dither" in data:
                t.white_dither = bool(data.get("white_dither"))

    async def push_frame_interp(self, ctrl: ControllerConfig, enabled: bool) -> dict:
        """Glitch-free toggle of on-node frame interpolation (omits strips so RMT does not reset)."""
        return await self.push_render_options(ctrl, frame_interp=bool(enabled))

    async def push_render_options(
        self,
        ctrl: ControllerConfig,
        *,
        frame_interp: Optional[bool] = None,
        temporal_dither: Optional[bool] = None,
        white_dither: Optional[bool] = None,
    ) -> dict:
        """Glitch-free live update of node interpolation & dithering flags (no RMT reset)."""
        body: Dict[str, Any] = {}
        if frame_interp is not None:
            body["frame_interp"] = bool(frame_interp)
        if temporal_dither is not None:
            body["temporal_dither"] = bool(temporal_dither)
        if white_dither is not None:
            body["white_dither"] = bool(white_dither)
        if not body:
            return {"ok": True}
        return await self._signed_post(
            ctrl.ip,
            "/api/config",
            body,
            node_id=ctrl.id,
            timeout=3.5,
        )

    async def push_relay_config(self, ctrl: ControllerConfig) -> dict:
        """Glitch-free live update of node power-relay settings (omits strips so RMT does not reset)."""
        body = {
            "relay_enabled": bool(ctrl.relay_enabled),
            "relay_pin": int(ctrl.relay_pin),
            "relay_invert": bool(ctrl.relay_invert),
            "relay_power_save": bool(ctrl.relay_power_save),
            "relay_idle_off_s": int(ctrl.relay_idle_off_s),
            "relay_boot_delay_ms": int(ctrl.relay_boot_delay_ms),
            "eth_off_pin": int(ctrl.eth_off_pin),
        }
        resp = await self._signed_post(ctrl.ip, "/api/config", body, node_id=ctrl.id, timeout=3.5)
        applied = resp if (isinstance(resp, dict) and ("strips" in resp or "relay_enabled" in resp)) else body
        self._apply_pushed_config_to_telemetry(ctrl.id, applied)
        return resp

    async def push_wake(self, ctrl: ControllerConfig) -> dict:
        """Energize a sleeping power-relay node immediately so its strip begins booting."""
        return await self._signed_post(ctrl.ip, "/api/wake", None, node_id=ctrl.id, timeout=1.5)

    async def send_action(self, ip: str, action: str, node_id: str = "") -> dict:
        """Send /api/identify, /api/resync, /api/reboot, /api/rollback, /api/reset-stats, or /api/wake."""
        return await self._signed_post(ip, f"/api/{action}", None, node_id=node_id, timeout=3.5)

    async def push_ota(
        self,
        ip: str,
        firmware_bytes: bytes,
        filename: str = "tetranode.ino.bin",
        node_id: str = "",
    ) -> dict:
        """Stream a compiled .bin firmware image to an ESP32 via HTTP /api/ota.

        Automatically authenticates with Challenge-Response HMAC-SHA256, verifies
        hardware SHA-256 on the ESP32 before committing flash, and encrypts the
        firmware stream with hardware AES-256-CTR when the node is in 'encrypted' mode.
        """
        url = f"http://{ip}/api/ota"
        async with httpx.AsyncClient(timeout=60.0) as client:
            ch = await self._fetch_challenge(client, ip)
            if ch is None:
                # Legacy v1.4.1 node
                files = {"firmware": (filename, firmware_bytes, "application/octet-stream")}
                resp = await client.post(url, files=files)
                resp.raise_for_status()
                return resp.json()

            sec_paired = bool(ch.get("sec_paired", False))
            sec_mode = str(ch.get("sec_mode", "open")).lower()
            key_fp = str(ch.get("key_fp", "")).lower()
            nonce = str(ch.get("nonce", ""))
            node_mac = normalize_mac(str(ch.get("id") or node_id))

            headers: Dict[str, str] = {}
            upload_bytes = firmware_bytes

            if sec_paired:
                bundle = self._resolve_bundle(node_mac, key_fp)
                if bundle is None:
                    raise RuntimeError(
                        f"Node {node_mac} is paired (fp={key_fp}) but no matching Fleet Password is configured"
                    )
                headers, upload_bytes = build_ota_upload(
                    bundle, nonce, firmware_bytes, encrypt=(sec_mode == "encrypted")
                )
            else:
                # Even on unpaired v1.5.0 nodes, send SHA-256 so the ESP32 verifies download integrity
                headers["X-Tetra-OTA-SHA256"] = hashlib.sha256(firmware_bytes).hexdigest()

            files = {"firmware": (filename, upload_bytes, "application/octet-stream")}
            resp = await client.post(url, files=files, headers=headers)
            resp.raise_for_status()
            return resp.json()

    async def configure_node_security(
        self,
        ctrl: ControllerConfig,
        target_mode: str,
        reset: bool = False,
        override_old_bundle: Optional[NodeKeyBundle] = None,
    ) -> dict:
        """Pair, update mode, rotate key, or reset security on a TetraNode over the LAN."""
        if not ctrl.ip:
            raise RuntimeError("Controller has no IP address")
        if not reset and (self._security is None or not self._security.has_fleet_key()):
            raise RuntimeError("Configure a Fleet Security Password first")
        if target_mode not in VALID_SEC_MODES:
            raise ValueError(f"Invalid security mode: {target_mode}")

        async with httpx.AsyncClient(timeout=5.0) as client:
            ch = await self._fetch_challenge(client, ctrl.ip)
            if ch is None:
                raise RuntimeError(
                    f"Node '{ctrl.name}' is running legacy firmware without security support — upgrade to v1.5.0+ via OTA first"
                )
            node_mac = normalize_mac(str(ch.get("id") or ctrl.id))

        if reset:
            res = await self._signed_post(
                ctrl.ip,
                "/api/security",
                {"reset": True},
                node_id=node_mac,
                override_bundle=override_old_bundle,
                timeout=5.0,
            )
            return res

        assert self._security is not None
        new_bundle = self._security.get_node_bundle(node_mac)
        if new_bundle is None:
            raise RuntimeError("Failed to derive node key")

        payload = {
            "node_key": new_bundle.node_key.hex(),
            "sec_mode": target_mode,
        }
        res = await self._signed_post(
            ctrl.ip,
            "/api/security",
            payload,
            node_id=node_mac,
            override_bundle=override_old_bundle,
            response_bundle=new_bundle,
            timeout=5.0,
        )
        if str(res.get("key_fp", "")).lower() != new_bundle.key_fp:
            raise RuntimeError("Node reported unexpected key fingerprint after pairing")

        # Immediately send a signed or encrypted unicast pi_hello + authenticated resync to verify end-to-end auth
        self._send_unicast_pi_hello(ctrl.ip, node_mac, key_fp=new_bundle.key_fp, sec_mode=target_mode)
        try:
            await self._signed_post(
                ctrl.ip,
                "/api/resync",
                None,
                node_id=node_mac,
                override_bundle=new_bundle,
                timeout=3.5,
            )
        except Exception as exc:
            logger.warning("Post-pair resync verify warning on %s: %s", ctrl.name, exc)

        return res
