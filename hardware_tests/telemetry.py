"""Live telemetry collector for TetraManager, ESP32 TetraNodes, and Philips Hue."""

from __future__ import annotations

import http.cookiejar
import json
import ssl
import statistics
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple


def _build_opener(verify_tls: bool = False) -> urllib.request.OpenerDirector:
    cj = http.cookiejar.CookieJar()
    handlers: List[Any] = [urllib.request.HTTPCookieProcessor(cj)]
    if not verify_tls:
        ctx = ssl._create_unverified_context()
        handlers.append(urllib.request.HTTPSHandler(context=ctx))
    return urllib.request.build_opener(*handlers)


def _http_json(
    url: str,
    method: str = "GET",
    body: Optional[dict] = None,
    timeout: float = 3.0,
    opener: Optional[urllib.request.OpenerDirector] = None,
) -> Any:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    open_fn = opener.open if opener is not None else urllib.request.urlopen
    with open_fn(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


class TetraLabClient:
    """HTTP/HTTPS client talking to TetraManager (Pi) and directly to each ESP32 TetraNode."""

    def __init__(
        self,
        pi_url: str = "http://192.168.0.53:8080",
        timeout: float = 3.0,
        password: Optional[str] = None,
        verify_tls: bool = False,
    ) -> None:
        self.pi_url = pi_url.rstrip("/")
        self.timeout = timeout
        self._opener = _build_opener(verify_tls=verify_tls)
        if password:
            self.login(password)

    def login(self, password: str) -> Dict[str, Any]:
        return _http_json(
            f"{self.pi_url}/api/auth/login",
            method="POST",
            body={"password": password},
            timeout=self.timeout,
            opener=self._opener,
        )

    def get_status(self) -> Dict[str, Any]:
        return _http_json(f"{self.pi_url}/api/status", timeout=self.timeout, opener=self._opener)

    def get_config(self) -> Dict[str, Any]:
        return _http_json(f"{self.pi_url}/api/config", timeout=self.timeout, opener=self._opener)

    def patch_settings(self, updates: Dict[str, Any]) -> Dict[str, Any]:
        return _http_json(
            f"{self.pi_url}/api/settings",
            method="PATCH",
            body=updates,
            timeout=self.timeout,
            opener=self._opener,
        )

    def get_controllers(self) -> List[Dict[str, Any]]:
        res = _http_json(f"{self.pi_url}/api/controllers", timeout=self.timeout, opener=self._opener)
        return res.get("controllers", [])

    def get_hue_status(self) -> Dict[str, Any]:
        try:
            return _http_json(f"{self.pi_url}/api/hue/status", timeout=self.timeout, opener=self._opener)
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                # Fresh install or Hue plugin disabled -> cleanly report disabled instead of aborting!
                return {
                    "config": {"enabled": False},
                    "status": {"connected": False, "mode": "disabled", "packets_sent": 0, "native_updates_sent": 0},
                }
            raise

    def poll_node_direct_detailed(self, ip: str) -> Tuple[Optional[Dict[str, Any]], str, str]:
        if not ip:
            return None, "unreachable", "missing IP"
        if (
            type(self).poll_node_direct is not TetraLabClient.poll_node_direct
            and type(self).poll_node_direct_detailed is TetraLabClient.poll_node_direct_detailed
        ):
            data = self.poll_node_direct(ip)
            if data is not None:
                return data, "", ""
            return None, "unreachable", "direct poll returned no data"
        try:
            data = _http_json(f"http://{ip}/api/status", timeout=min(2.0, self.timeout), opener=self._opener)
            return data, "", ""
        except urllib.error.HTTPError as exc:
            kind = "auth" if exc.code in (401, 403) else "http"
            return None, kind, f"HTTP {exc.code}"
        except TimeoutError as exc:
            return None, "timeout", str(exc)
        except urllib.error.URLError as exc:
            reason = str(exc.reason)
            kind = "timeout" if "timed out" in reason.lower() else "unreachable"
            return None, kind, reason
        except Exception as exc:
            msg = str(exc)
            kind = "timeout" if "timed out" in msg.lower() else "unreachable"
            return None, kind, msg

    def poll_node_direct(self, ip: str) -> Optional[Dict[str, Any]]:
        data, _, _ = self.poll_node_direct_detailed(ip)
        return data

    def poll_nodes_via_manager(self) -> Optional[Dict[str, Any]]:
        """Fetch fresh authenticated node status snapshots through TetraManager."""
        try:
            res = _http_json(
                f"{self.pi_url}/api/controllers/live-status",
                timeout=max(3.5, self.timeout),
                opener=self._opener,
            )
            if isinstance(res, dict) and isinstance(res.get("nodes"), dict):
                return res
            return None
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return None
            raise

    def poll_fleet_snapshot(self, controllers: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
        """Capture a near-simultaneous snapshot of Pi status, Hue status, and all enabled ESP32s."""
        ts = time.time()
        if controllers is None:
            controllers = self.get_controllers()

        nodes_by_id: Dict[str, Dict[str, Any]] = {}
        node_errors: Dict[str, Dict[str, str]] = {}
        enabled_nodes = [
            c["config"] for c in controllers if c.get("config", {}).get("enabled") and c.get("config", {}).get("ip")
        ]

        with ThreadPoolExecutor(max_workers=max(4, len(enabled_nodes) + 3)) as pool:
            fut_pi = pool.submit(self.get_status)
            fut_hue = pool.submit(self.get_hue_status)
            fut_mgr_nodes = pool.submit(self.poll_nodes_via_manager)

            pi_st = fut_pi.result()
            hue_st = fut_hue.result()
            mgr_nodes = None
            try:
                mgr_nodes = fut_mgr_nodes.result()
            except Exception:
                mgr_nodes = None

            if mgr_nodes is not None:
                raw_nodes = mgr_nodes.get("nodes") or {}
                raw_errs = mgr_nodes.get("errors") or {}
                for cfg in enabled_nodes:
                    nid = cfg["id"]
                    if isinstance(raw_nodes.get(nid), dict):
                        nodes_by_id[nid] = raw_nodes[nid]
                    elif isinstance(raw_errs.get(nid), dict):
                        node_errors[nid] = {
                            "kind": str(raw_errs[nid].get("kind") or "unreachable"),
                            "error": str(raw_errs[nid].get("error") or ""),
                        }
                    else:
                        node_errors[nid] = {"kind": "stale", "error": "missing from live-status response"}
            else:
                fut_nodes = {
                    cfg["id"]: pool.submit(self.poll_node_direct_detailed, cfg["ip"])
                    for cfg in enabled_nodes
                }
                for nid, fut in fut_nodes.items():
                    st, err_kind, err_msg = fut.result()
                    if st is not None:
                        nodes_by_id[nid] = st
                    else:
                        node_errors[nid] = {"kind": err_kind or "unreachable", "error": err_msg}

        return {
            "ts": ts,
            "pi": pi_st,
            "hue": hue_st,
            "nodes": nodes_by_id,
            "node_errors": node_errors,
        }


@dataclass
class NodeWindowSummary:
    id: str
    name: str
    ip: str
    fw: str
    samples: int
    total_leds: int
    total_channels: int
    wire_time_us: int
    max_wire_fps: float
    rmt_duration_us_avg: float
    rmt_errors_delta: int
    rssi_avg: float
    rtt_us_avg: float
    min_rtt_us: int
    skew_ppm_avg: float
    skew_ppm_span: float
    synced_all: bool
    buf_cap: int
    buf_depth_avg: float
    buf_depth_max: int
    lead_ms_avg: float
    rx_frames_delta: int
    tx_frames_delta: int
    effective_tx_fps: float
    dropped_late_delta: int
    dropped_full_delta: int
    frames_incomplete_delta: int
    frames_superseded_delta: int
    net_loss_pct: float
    playout_error_p99_us_max: int
    playout_error_us_last: int
    free_heap_min: int
    min_free_heap_hw: int
    wifi_reconnects_delta: int
    reset_reason: str
    boot_partition: str
    ota_state: str
    reboots_detected: int
    uptime_s_last: int
    pi_tx_frames_delta: Optional[int] = None
    missing_frames_delta: int = 0
    total_loss_pct: float = 0.0


@dataclass
class WindowSummary:
    duration_sec: float
    sample_count: int
    target_fps: float
    lookahead_ms: int
    pi_frames_delta: int
    pi_effective_fps: float
    hue_enabled: bool
    hue_connected_all: bool
    hue_mode: str
    hue_packets_delta: int
    hue_effective_fps: float
    hue_native_updates_delta: int
    hue_last_error: str
    mpv_available: bool
    media_backend: str
    inter_node_frame_ts_spread_ms_max: int
    nodes: Dict[str, NodeWindowSummary] = field(default_factory=dict)
    expected_node_ids: List[str] = field(default_factory=list)
    missing_nodes: List[str] = field(default_factory=list)
    node_errors: Dict[str, Dict[str, str]] = field(default_factory=dict)


def collect_window(
    client: TetraLabClient,
    duration_sec: float = 10.0,
    sample_interval: float = 1.0,
) -> WindowSummary:
    """Poll the live fleet over `duration_sec` and aggregate delta & jitter metrics."""
    controllers = client.get_controllers()
    cfg_by_id = {c["config"]["id"]: c["config"] for c in controllers}
    expected_enabled = [
        c["config"] for c in controllers if c.get("config", {}).get("enabled") and c.get("config", {}).get("ip")
    ]
    expected_node_ids = [str(c["id"]) for c in expected_enabled]

    snapshots: List[Dict[str, Any]] = []
    t_start = time.monotonic()
    while True:
        snap = client.poll_fleet_snapshot(controllers)
        snapshots.append(snap)
        elapsed = time.monotonic() - t_start
        if elapsed >= duration_sec and len(snapshots) >= 2:
            break
        remaining = duration_sec - elapsed
        time.sleep(max(0.05, min(sample_interval, remaining)))

    actual_dur = max(0.001, snapshots[-1]["ts"] - snapshots[0]["ts"])
    first_pi = snapshots[0]["pi"]
    last_pi = snapshots[-1]["pi"]
    pi_frames_delta = max(0, int(last_pi.get("frames_sent", 0)) - int(first_pi.get("frames_sent", 0)))

    hue_cfg = snapshots[-1]["hue"].get("config", {})
    hue_first = snapshots[0]["hue"].get("status", {})
    hue_last = snapshots[-1]["hue"].get("status", {})
    hue_connected_all = all(bool(s["hue"].get("status", {}).get("connected")) for s in snapshots)
    hue_mode = str(hue_last.get("mode") or ("entertainment" if hue_last.get("connected") else "disconnected"))
    hue_packets_delta = max(0, int(hue_last.get("packets_sent", 0)) - int(hue_first.get("packets_sent", 0)))
    hue_native_updates_delta = max(
        0, int(hue_last.get("native_updates_sent", 0)) - int(hue_first.get("native_updates_sent", 0))
    )

    # Measure max inter-node last_frame_ts spread within simultaneous snapshots
    max_ts_spread = 0
    for snap in snapshots:
        frame_ts_vals = [
            int(ns["last_frame_ts"])
            for ns in snap["nodes"].values()
            if ns.get("synced") and int(ns.get("last_frame_ts", 0)) > 0
        ]
        if len(frame_ts_vals) >= 2:
            # Handle 32-bit ms differences safely around median
            ref = frame_ts_vals[0]
            diffs = [((v - ref + 0x80000000) & 0xFFFFFFFF) - 0x80000000 for v in frame_ts_vals]
            spread = max(diffs) - min(diffs)
            if spread > max_ts_spread:
                max_ts_spread = spread

    node_summaries: Dict[str, NodeWindowSummary] = {}
    all_node_ids = sorted(set().union(*(s["nodes"].keys() for s in snapshots)))
    for nid in all_node_ids:
        series = [s["nodes"][nid] for s in snapshots if nid in s["nodes"]]
        if len(series) < 2:
            continue
        s0, s1 = series[0], series[-1]
        cfg = cfg_by_id.get(nid, {})

        def delta(key: str) -> int:
            return max(0, int(s1.get(key, 0)) - int(s0.get(key, 0)))

        rx_d = delta("rx_frames")
        tx_d = delta("tx_frames")
        drop_late = delta("dropped_late")
        drop_full = delta("dropped_full")
        incomp = delta("frames_incomplete")
        sup = delta("frames_superseded")
        playout_drops = drop_late + drop_full
        net_drops = playout_drops + incomp
        first_ctrl_tx = first_pi.get("controller_frames_sent")
        last_ctrl_tx = last_pi.get("controller_frames_sent")
        pi_tx_ctrl_d: Optional[int] = None
        if isinstance(first_ctrl_tx, dict) and isinstance(last_ctrl_tx, dict) and nid in last_ctrl_tx:
            pi_tx_ctrl_d = max(0, int(last_ctrl_tx.get(nid, 0)) - int(first_ctrl_tx.get(nid, 0)))
        expected_tx = pi_tx_ctrl_d if pi_tx_ctrl_d is not None else pi_frames_delta
        # Node rx_frames increments on assembly BEFORE queue-full or late discards, so those
        # playout drops are a subset of rx_d and must NOT be subtracted from missing_d.
        missing_d = max(0, expected_tx - rx_d) if expected_tx > 0 else 0
        denom = max(1, expected_tx if expected_tx > 0 else (rx_d + incomp))
        net_loss_pct = (net_drops / max(1, rx_d + incomp)) * 100.0
        total_loss_pct = ((max(missing_d, incomp) + playout_drops) / denom) * 100.0

        skews = [float(x.get("skew_ppm", 0.0)) for x in series]
        uptimes = [int(x.get("uptime_s", 0)) for x in series]
        reboots = sum(1 for i in range(1, len(uptimes)) if uptimes[i] + 2 < uptimes[i - 1])

        wire_us = int(s1.get("wire_time_us", 0))
        max_wire_fps = (1_000_000.0 / wire_us) if wire_us > 0 else 0.0

        node_summaries[nid] = NodeWindowSummary(
            id=nid,
            name=str(s1.get("name") or cfg.get("name") or nid),
            ip=str(s1.get("ip") or cfg.get("ip") or ""),
            fw=str(s1.get("fw", "")),
            samples=len(series),
            total_leds=int(s1.get("total_leds", 0)),
            total_channels=int(s1.get("total_channels", 0)),
            wire_time_us=wire_us,
            max_wire_fps=round(max_wire_fps, 1),
            rmt_duration_us_avg=round(statistics.mean(int(x.get("rmt_duration_us", 0)) for x in series), 1),
            rmt_errors_delta=delta("rmt_errors"),
            rssi_avg=round(statistics.mean(int(x.get("rssi", 0)) for x in series), 1),
            rtt_us_avg=round(statistics.mean(int(x.get("rtt_us", 0)) for x in series), 1),
            min_rtt_us=min(int(x.get("min_rtt_us", 0)) for x in series),
            skew_ppm_avg=round(statistics.mean(skews), 2),
            skew_ppm_span=round(max(skews) - min(skews), 2),
            synced_all=all(bool(x.get("synced")) for x in series),
            buf_cap=int(s1.get("buf_cap", 0)),
            buf_depth_avg=round(statistics.mean(int(x.get("buf_depth", 0)) for x in series), 1),
            buf_depth_max=max(int(x.get("buf_depth", 0)) for x in series),
            lead_ms_avg=round(statistics.mean(int(x.get("lead_ms", 0)) for x in series), 1),
            rx_frames_delta=rx_d,
            tx_frames_delta=tx_d,
            effective_tx_fps=round(tx_d / actual_dur, 1),
            dropped_late_delta=drop_late,
            dropped_full_delta=drop_full,
            frames_incomplete_delta=incomp,
            frames_superseded_delta=sup,
            net_loss_pct=round(net_loss_pct, 3),
            playout_error_p99_us_max=max(int(x.get("playout_error_p99_us", 0)) for x in series),
            playout_error_us_last=int(s1.get("playout_error_us", 0)),
            free_heap_min=min(int(x.get("free_heap", 0)) for x in series),
            min_free_heap_hw=int(s1.get("min_free_heap", 0)),
            wifi_reconnects_delta=delta("wifi_reconnects"),
            reset_reason=str(s1.get("reset_reason", "")),
            boot_partition=str(s1.get("boot_partition", "")),
            ota_state=str(s1.get("ota_state", "")),
            reboots_detected=reboots,
            uptime_s_last=uptimes[-1],
            pi_tx_frames_delta=pi_tx_ctrl_d,
            missing_frames_delta=missing_d,
            total_loss_pct=round(total_loss_pct, 3),
        )

    missing_nodes: List[str] = []
    node_errors: Dict[str, Dict[str, str]] = {}
    for s in snapshots:
        for nid, err_info in (s.get("node_errors") or {}).items():
            if isinstance(err_info, dict):
                node_errors[nid] = {
                    "kind": str(err_info.get("kind") or "unreachable"),
                    "error": str(err_info.get("error") or ""),
                }
    for nid in expected_node_ids:
        if nid not in node_summaries:
            cfg = cfg_by_id.get(nid, {})
            lbl = str(cfg.get("name") or nid)
            ip = str(cfg.get("ip") or "")
            err = node_errors.get(nid)
            kind_suffix = f" [{err['kind']}]" if (err and err.get("kind")) else ""
            missing_nodes.append((f"{lbl} ({ip})" if ip else lbl) + kind_suffix)
        else:
            # Clear transient poll error if we still collected >= 2 valid samples for this node
            node_errors.pop(nid, None)

    return WindowSummary(
        duration_sec=round(actual_dur, 2),
        sample_count=len(snapshots),
        target_fps=float(last_pi.get("fps", 0.0)),
        lookahead_ms=int(last_pi.get("lookahead_ms", 0)),
        pi_frames_delta=pi_frames_delta,
        pi_effective_fps=round(pi_frames_delta / actual_dur, 1),
        hue_enabled=bool(hue_cfg.get("enabled")),
        hue_connected_all=hue_connected_all,
        hue_mode=hue_mode,
        hue_packets_delta=hue_packets_delta,
        hue_effective_fps=round(hue_packets_delta / actual_dur, 1),
        hue_native_updates_delta=hue_native_updates_delta,
        hue_last_error=str(hue_last.get("last_error", "")),
        mpv_available=bool(last_pi.get("mpv_available")),
        media_backend=str(last_pi.get("media_backend", "none")),
        inter_node_frame_ts_spread_ms_max=max_ts_spread,
        nodes=node_summaries,
        expected_node_ids=expected_node_ids,
        missing_nodes=missing_nodes,
        node_errors=node_errors,
    )
