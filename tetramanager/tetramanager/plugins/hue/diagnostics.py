"""Network & Philips Hue DTLS/Zigbee congestion diagnostics.

Runs fast, concurrent LAN probes (default gateway, Hue Bridge, enabled ESP32 TetraNodes),
reads Linux NIC drop/error counters and host load, queries Hue Bridge CLIP v2 RF/proxy
status, and combines everything with live `HueEntertainmentStreamer` DTLS timing telemetry
to isolate Pi-side stalls vs. LAN congestion vs. Hue Bridge / Zigbee RF jitter.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import os
import re
import socket
import struct
import sys
import time
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple

import httpx

if TYPE_CHECKING:
    from .plugin import HuePlugin

logger = logging.getLogger(__name__)

_RE_LOSS_POSIX = re.compile(
    r"(\d+)\s+packets?\s+transmitted,\s+(\d+)\s+(?:packets?\s+)?received.*?(\d+(?:\.\d+)?)%\s+packet\s+loss",
    re.IGNORECASE | re.DOTALL,
)
_RE_RTT_POSIX = re.compile(
    r"(?:rtt|round-trip)\s+min/avg/max/(?:mdev|stddev)\s*=\s*"
    r"(\d+(?:\.\d+)?)/(\d+(?:\.\d+)?)/(\d+(?:\.\d+)?)/(\d+(?:\.\d+)?)\s*ms",
    re.IGNORECASE,
)
_RE_LOSS_WIN = re.compile(
    r"Sent\s*=\s*(\d+),\s*Received\s*=\s*(\d+),\s*Lost\s*=\s*(\d+)\s*\((\d+)%\s+loss\)",
    re.IGNORECASE,
)
_RE_RTT_WIN = re.compile(
    r"Minimum\s*=\s*(\d+)ms,\s*Maximum\s*=\s*(\d+)ms,\s*Average\s*=\s*(\d+)ms",
    re.IGNORECASE,
)


def parse_ping_output(stdout: str, sent_expected: int = 20) -> Dict[str, Any]:
    """Parse Linux iputils, macOS/BSD, or Windows `ping` stdout into structured stats."""
    text = stdout or ""
    sent = 0
    received = 0
    loss_pct = 100.0
    min_ms: Optional[float] = None
    avg_ms: Optional[float] = None
    max_ms: Optional[float] = None
    jitter_ms: Optional[float] = None

    m_loss = _RE_LOSS_POSIX.search(text)
    if m_loss:
        sent = int(m_loss.group(1))
        received = int(m_loss.group(2))
        loss_pct = float(m_loss.group(3))
        m_rtt = _RE_RTT_POSIX.search(text)
        if m_rtt:
            min_ms = round(float(m_rtt.group(1)), 2)
            avg_ms = round(float(m_rtt.group(2)), 2)
            max_ms = round(float(m_rtt.group(3)), 2)
            jitter_ms = round(float(m_rtt.group(4)), 2)
    else:
        m_wloss = _RE_LOSS_WIN.search(text)
        if m_wloss:
            sent = int(m_wloss.group(1))
            received = int(m_wloss.group(2))
            loss_pct = float(m_wloss.group(4))
            m_wrtt = _RE_RTT_WIN.search(text)
            if m_wrtt:
                min_ms = round(float(m_wrtt.group(1)), 2)
                max_ms = round(float(m_wrtt.group(2)), 2)
                avg_ms = round(float(m_wrtt.group(3)), 2)
                jitter_ms = round(max(0.0, (max_ms - min_ms) / 2.0), 2)
        else:
            sent = sent_expected
            received = 0
            loss_pct = 100.0

    return {
        "ok": received > 0,
        "sent": sent,
        "received": received,
        "loss_pct": round(loss_pct, 1),
        "min_ms": min_ms,
        "avg_ms": avg_ms,
        "max_ms": max_ms,
        "jitter_ms": jitter_ms,
    }


def detect_default_gateway_ip() -> Optional[str]:
    """Read the Linux default IPv4 gateway directly from `/proc/net/route` (zero subprocesses)."""
    route_path = "/proc/net/route"
    if not os.path.isfile(route_path):
        return None
    try:
        with open(route_path, "r", encoding="ascii", errors="ignore") as f:
            lines = f.read().splitlines()
        for line in lines[1:]:
            parts = line.split()
            if len(parts) < 4:
                continue
            dest_hex, gw_hex, flags_hex = parts[1], parts[2], parts[3]
            if dest_hex != "00000000":
                continue
            if not (int(flags_hex, 16) & 0x2):  # RTF_GATEWAY
                continue
            gw_int = int(gw_hex, 16)
            if gw_int == 0:
                continue
            return socket.inet_ntoa(struct.pack("<L", gw_int))
    except Exception:
        return None
    return None


def read_host_net_stats() -> Dict[str, Any]:
    """Read active Linux NIC TX/RX drop & error counters plus host 1-min CPU load."""
    interfaces: List[Dict[str, Any]] = []
    net_root = "/sys/class/net"
    if os.path.isdir(net_root):
        try:
            for name in sorted(os.listdir(net_root)):
                if name == "lo":
                    continue
                base = os.path.join(net_root, name)
                state_path = os.path.join(base, "operstate")
                state = ""
                try:
                    with open(state_path, "r", encoding="ascii") as sf:
                        state = sf.read().strip().lower()
                except Exception:
                    continue
                if state != "up":
                    continue
                stats_dir = os.path.join(base, "statistics")

                def _stat(field: str) -> int:
                    try:
                        with open(os.path.join(stats_dir, field), "r", encoding="ascii") as ff:
                            return int(ff.read().strip())
                    except Exception:
                        return 0

                interfaces.append(
                    {
                        "name": name,
                        "state": state,
                        "tx_packets": _stat("tx_packets"),
                        "tx_dropped": _stat("tx_dropped"),
                        "tx_errors": _stat("tx_errors"),
                        "rx_packets": _stat("rx_packets"),
                        "rx_dropped": _stat("rx_dropped"),
                        "rx_errors": _stat("rx_errors"),
                    }
                )
        except Exception:
            pass

    load_1m: Optional[float] = None
    try:
        if hasattr(os, "getloadavg"):
            load_1m = round(float(os.getloadavg()[0]), 2)
    except Exception:
        load_1m = None

    return {
        "interfaces": interfaces,
        "load_1m": load_1m,
        "cpu_count": os.cpu_count() or 1,
    }


async def ping_host(ip: str, count: int = 20, interval_sec: float = 0.05) -> Dict[str, Any]:
    """Ping a strictly validated IPv4 LAN host using `create_subprocess_exec` (never shell)."""
    try:
        ip_clean = str(ipaddress.IPv4Address(str(ip or "").strip()))
    except ValueError:
        return {
            "ip": str(ip or ""),
            "ok": False,
            "sent": 0,
            "received": 0,
            "loss_pct": 100.0,
            "min_ms": None,
            "avg_ms": None,
            "max_ms": None,
            "jitter_ms": None,
            "error": "Invalid IPv4 address",
        }

    cnt = max(4, min(40, int(count)))
    iv = max(0.02, min(0.5, float(interval_sec)))
    if sys.platform == "win32":
        cmd = ["ping", "-n", str(min(cnt, 8)), "-w", "1000", ip_clean]
        timeout_s = max(5.0, min(cnt, 8) * 1.1 + 2.0)
    else:
        cmd = ["ping", "-n", "-c", str(cnt), "-i", f"{iv:.2f}", "-W", "1", ip_clean]
        timeout_s = max(4.0, cnt * iv + 3.0)

    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.communicate()
            return {
                "ip": ip_clean,
                "ok": False,
                "sent": cnt,
                "received": 0,
                "loss_pct": 100.0,
                "min_ms": None,
                "avg_ms": None,
                "max_ms": None,
                "jitter_ms": None,
                "error": "Ping timed out",
            }
        parsed = parse_ping_output(out_b.decode("utf-8", errors="replace"), sent_expected=cnt)
        parsed["ip"] = ip_clean
        if not parsed["ok"] and err_b:
            parsed["error"] = err_b.decode("utf-8", errors="replace").strip()[:160]
        return parsed
    except FileNotFoundError:
        return {
            "ip": ip_clean,
            "ok": False,
            "sent": 0,
            "received": 0,
            "loss_pct": 100.0,
            "min_ms": None,
            "avg_ms": None,
            "max_ms": None,
            "jitter_ms": None,
            "error": "`ping` binary not available",
        }
    except Exception as exc:
        return {
            "ip": ip_clean,
            "ok": False,
            "sent": 0,
            "received": 0,
            "loss_pct": 100.0,
            "min_ms": None,
            "avg_ms": None,
            "max_ms": None,
            "jitter_ms": None,
            "error": str(exc)[:160],
        }


async def query_hue_bridge_rf_info(
    bridge_ip: str,
    username: str,
    area_id: str = "",
) -> Dict[str, Any]:
    """Query Hue Bridge CLIP v2 for Zigbee channel, Entertainment proxy, and bulb connectivity."""
    if not bridge_ip or not username:
        return {"ok": False, "error": "Hue Bridge not paired"}

    base = f"https://{bridge_ip}"
    headers = {"hue-application-key": username}
    t0 = time.perf_counter()
    try:
        async with httpx.AsyncClient(verify=False, timeout=4.0) as client:
            req_urls = [
                f"{base}/clip/v2/resource/zigbee_connectivity",
                f"{base}/clip/v2/resource/device",
                f"{base}/clip/v2/resource/entertainment",
            ]
            if area_id:
                req_urls.append(f"{base}/clip/v2/resource/entertainment_configuration/{area_id}")
            resps = await asyncio.gather(*(client.get(u, headers=headers) for u in req_urls))
            clip_rtt_ms = round((time.perf_counter() - t0) * 1000.0, 1)
    except Exception as exc:
        return {"ok": False, "error": f"Bridge CLIP v2 query failed: {exc}"}

    def _data(idx: int) -> List[Dict[str, Any]]:
        if idx >= len(resps):
            return []
        try:
            resps[idx].raise_for_status()
            return list(resps[idx].json().get("data") or [])
        except Exception:
            return []

    z_rows = _data(0)
    dev_rows = _data(1)
    ent_rows = _data(2)
    area_rows = _data(3) if area_id else []

    dev_names: Dict[str, str] = {}
    bridge_dev_id: str = ""
    bridge_model: str = ""
    bridge_sw: str = ""
    for d in dev_rows:
        did = str(d.get("id") or "")
        if not did:
            continue
        meta = d.get("metadata") or {}
        pdata = d.get("product_data") or {}
        dev_names[did] = str(meta.get("name") or pdata.get("product_name") or did[:8])
        if meta.get("archetype") == "bridge_v2" or str(pdata.get("model_id") or "").startswith("BSB"):
            bridge_dev_id = did
            bridge_model = str(pdata.get("model_id") or "")
            bridge_sw = str(pdata.get("software_version") or "")

    ent_to_owner: Dict[str, str] = {}
    for e in ent_rows:
        eid = str(e.get("id") or "")
        owner = str((e.get("owner") or {}).get("rid") or "")
        if eid and owner:
            ent_to_owner[eid] = owner

    zigbee_channel = ""
    zigbee_channel_status = ""
    owner_status: Dict[str, str] = {}
    for z in z_rows:
        owner = str((z.get("owner") or {}).get("rid") or "")
        st = str(z.get("status") or "")
        if owner:
            owner_status[owner] = st
        ch = z.get("channel") or {}
        if ch.get("value"):
            zigbee_channel = str(ch.get("value"))
            zigbee_channel_status = str(ch.get("status") or "")

    stream_proxy_mode = ""
    stream_proxy_node = ""
    stream_proxy_is_bridge = False
    area_status = ""
    ent_owner_ids: List[str] = []
    if area_rows:
        area = area_rows[0]
        area_status = str(area.get("status") or "")
        sp = area.get("stream_proxy") or {}
        stream_proxy_mode = str(sp.get("mode") or "")
        node_ref = sp.get("node") or {}
        node_rid = str(node_ref.get("rid") or "")
        if node_rid:
            proxy_owner_rid = ent_to_owner.get(node_rid, node_rid)
            stream_proxy_node = dev_names.get(proxy_owner_rid) or dev_names.get(node_rid) or node_rid[:8]
            stream_proxy_is_bridge = bool(bridge_dev_id and proxy_owner_rid == bridge_dev_id) or (
                "bridge" in stream_proxy_node.lower()
            )
        seen_owners: set[str] = set()
        for ch in area.get("channels") or []:
            for m in ch.get("members") or []:
                srid = str((m.get("service") or {}).get("rid") or "")
                oid = ent_to_owner.get(srid, "")
                if oid and oid not in seen_owners:
                    seen_owners.add(oid)
                    ent_owner_ids.append(oid)

    ent_connected = 0
    ent_disconnected: List[str] = []
    for oid in ent_owner_ids:
        if owner_status.get(oid) == "connected":
            ent_connected += 1
        else:
            ent_disconnected.append(dev_names.get(oid, oid[:8]))

    unreachable_all: List[str] = []
    for oid, st in owner_status.items():
        if oid == bridge_dev_id:
            continue
        if st and st != "connected":
            unreachable_all.append(dev_names.get(oid, oid[:8]))

    return {
        "ok": True,
        "clip_rtt_ms": clip_rtt_ms,
        "bridge_model": bridge_model,
        "bridge_sw": bridge_sw,
        "zigbee_channel": zigbee_channel,
        "zigbee_channel_status": zigbee_channel_status,
        "area_status": area_status,
        "stream_proxy_mode": stream_proxy_mode,
        "stream_proxy_node": stream_proxy_node,
        "stream_proxy_is_bridge": stream_proxy_is_bridge,
        "ent_bulbs_total": len(ent_owner_ids),
        "ent_bulbs_connected": ent_connected,
        "ent_bulbs_disconnected": ent_disconnected,
        "unreachable_bulbs": sorted(unreachable_all),
    }


def build_congestion_verdict(
    *,
    hue_mode: str,
    dtls_stats: Dict[str, Any],
    bridge_ping: Optional[Dict[str, Any]],
    router_ping: Optional[Dict[str, Any]],
    esp_pings: List[Dict[str, Any]],
    bridge_rf: Optional[Dict[str, Any]],
    host_net: Dict[str, Any],
) -> Dict[str, Any]:
    """Synthesize an actionable verdict pinpointing Pi vs. LAN vs. Wi-Fi vs. Zigbee RF."""
    findings: List[str] = []
    recs: List[str] = []
    level = "ok"

    def _raise(new_lvl: str) -> None:
        nonlocal level
        order = {"ok": 0, "warn": 1, "error": 2}
        if order[new_lvl] > order[level]:
            level = new_lvl

    # 1. Pi DTLS stream health
    is_streaming = hue_mode == "entertainment"
    underruns = int(dtls_stats.get("queue_underruns") or 0)
    min_margin = dtls_stats.get("queue_min_margin_ms")
    gap_max = dtls_stats.get("gap_max_ms")
    target_period = float(dtls_stats.get("target_period_ms") or 20.0)
    target_fps = int(dtls_stats.get("target_fps") or 40)
    smoothing_ms = int(dtls_stats.get("smoothing_ms") or 0)

    if is_streaming:
        if underruns > 0:
            _raise("warn")
            findings.append(
                f"Pi DTLS queue ran dry {underruns} time(s) (min margin {min_margin} ms) — producer hiccup on Pi."
            )
            recs.append("Keep Pi CPU load low or reduce effect target FPS if DTLS underruns keep climbing.")
        elif min_margin is not None and float(min_margin) < 5.0:
            _raise("warn")
            findings.append(f"Hue DTLS queue margin dipped to {min_margin} ms (tight headroom).")
        if gap_max is not None and float(gap_max) > max(38.0, target_period * 1.75):
            _raise("warn")
            findings.append(
                f"Pi DTLS inter-packet gap peaked at {gap_max} ms (target {target_period} ms)."
            )
        if smoothing_ms == 0:
            recs.append(
                "Hue Smoothing is currently 0 ms — try 20–30 ms so minor Zigbee timing variance is smoothed out."
            )
        if target_fps >= 45:
            recs.append(
                f"Streaming at {target_fps} Hz DTLS while Zigbee broadcasts ~25 Hz can create beat-frequency hitches — test 25 Hz vs {target_fps} Hz."
            )

    # 2. Wired LAN & Hue Bridge ping
    if bridge_ping:
        if not bridge_ping.get("ok") or float(bridge_ping.get("loss_pct") or 0.0) > 0.0:
            _raise("error")
            findings.append(
                f"Hue Bridge LAN packet loss: {bridge_ping.get('loss_pct')}% ({bridge_ping.get('received')}/{bridge_ping.get('sent')})."
            )
            recs.append("Check Ethernet cable / switch port between Pi, router, and Hue Bridge.")
        elif (bridge_ping.get("max_ms") or 0.0) > 10.0 or (bridge_ping.get("jitter_ms") or 0.0) > 3.0:
            _raise("warn")
            findings.append(
                f"Elevated Hue Bridge LAN latency/jitter: avg {bridge_ping.get('avg_ms')} ms, max {bridge_ping.get('max_ms')} ms, jitter {bridge_ping.get('jitter_ms')} ms."
            )

    if router_ping and float(router_ping.get("loss_pct") or 0.0) > 0.0:
        _raise("error")
        findings.append(f"Router ping loss: {router_ping.get('loss_pct')}%.")

    # 3. Host NIC drops / CPU load
    for iface in host_net.get("interfaces") or []:
        if int(iface.get("tx_dropped") or 0) > 0 or int(iface.get("tx_errors") or 0) > 0:
            _raise("warn")
            findings.append(
                f"Pi interface {iface['name']} has TX drops={iface['tx_dropped']}, errors={iface['tx_errors']}."
            )
    load_1m = host_net.get("load_1m")
    cpus = max(1, int(host_net.get("cpu_count") or 1))
    if load_1m is not None and load_1m > cpus * 0.85:
        _raise("warn")
        findings.append(f"High Pi CPU load ({load_1m} across {cpus} cores).")

    # 4. ESP32 Wi-Fi nodes
    bad_esp = [
        e for e in esp_pings
        if float(e.get("loss_pct") or 0.0) > 0.0 or float(e.get("max_ms") or 0.0) > 45.0
    ]
    if bad_esp:
        _raise("warn")
        names = ", ".join(
            f"{e['name']} ({e.get('loss_pct')}% loss, max {e.get('max_ms')} ms)"
            for e in bad_esp[:4]
        )
        findings.append(f"Wi-Fi congestion/latency on ESP32 node(s): {names}.")

    # 5. Hue Bridge RF / Zigbee info
    if bridge_rf and bridge_rf.get("ok"):
        disc = bridge_rf.get("ent_bulbs_disconnected") or []
        if disc:
            _raise("error")
            findings.append(f"Entertainment bulb(s) reporting Zigbee connectivity issue: {', '.join(disc)}.")
        zch = str(bridge_rf.get("zigbee_channel") or "")
        if zch in ("channel_11", "channel_15", "channel_20"):
            recs.append(
                f"Bridge is on Zigbee {zch.replace('_', ' ')} which overlaps 2.4 GHz Wi-Fi channels 1/6/11 — Channel 25 is usually cleanest."
            )
        elif zch == "channel_25":
            recs.append(
                "Zigbee Ch 25 (2475 MHz) is clear of Wi-Fi Ch 1 & 6, though strong neighboring Wi-Fi Ch 11 APs can still skirt it."
            )
        if bridge_rf.get("stream_proxy_is_bridge"):
            recs.append(
                "Stream proxy is currently the Hue Bridge itself — if the Bridge isn't physically inside the room with your Entertainment bulbs, try assigning a central bulb as Proxy in the Hue app."
            )

    if not findings:
        if is_streaming:
            b_avg = bridge_ping.get("avg_ms") if bridge_ping else None
            b_str = f", Bridge RTT {b_avg} ms / 0% loss" if b_avg is not None else ""
            headline = (
                f"Pi & LAN are spotless (0 DTLS underruns{b_str}) — "
                "any remaining Hue choppiness is inside the Hue Bridge or Zigbee RF."
            )
        else:
            headline = "Pi, LAN, and Wi-Fi links are clean (0% loss). Start an animated effect (e.g. Breathing Test) to inspect live DTLS streaming jitter."
    else:
        headline = findings[0]

    return {
        "level": level,
        "headline": headline,
        "findings": findings,
        "recommendations": recs,
    }


async def run_hue_network_probe(plugin: "HuePlugin") -> Dict[str, Any]:
    """Run a ~1 second concurrent LAN + Hue Bridge + ESP32 + DTLS diagnostics probe."""
    h = plugin.get_config_snapshot()
    status = plugin.get_status()
    dtls_stats = dict(status.get("dtls_stats") or {})
    eng = plugin.engine

    router_ip = detect_default_gateway_ip()
    bridge_ip = (h.bridge_ip or "").strip()

    enabled_ctrls = [c for c in eng.config.controllers if c.enabled and (c.ip or "").strip()]
    telem_map = getattr(eng.controllers, "_telemetry", None) or {}

    coros: List[Any] = []
    tags: List[Tuple[str, Any]] = []

    if router_ip:
        coros.append(ping_host(router_ip, count=20, interval_sec=0.05))
        tags.append(("router", router_ip))
    if bridge_ip:
        coros.append(ping_host(bridge_ip, count=20, interval_sec=0.05))
        tags.append(("bridge", bridge_ip))
    for ctrl in enabled_ctrls:
        coros.append(ping_host(ctrl.ip, count=20, interval_sec=0.05))
        tags.append(("esp", ctrl))
    if bridge_ip and h.username:
        coros.append(query_hue_bridge_rf_info(bridge_ip, h.username, h.area_id or ""))
        tags.append(("bridge_rf", None))

    results = await asyncio.gather(*coros, return_exceptions=True) if coros else []

    router_ping: Optional[Dict[str, Any]] = None
    bridge_ping: Optional[Dict[str, Any]] = None
    bridge_rf: Optional[Dict[str, Any]] = None
    esp_pings: List[Dict[str, Any]] = []

    for (kind, meta), res in zip(tags, results):
        if isinstance(res, Exception):
            res = {"ok": False, "error": str(res)}
        if kind == "router":
            router_ping = res
        elif kind == "bridge":
            bridge_ping = res
        elif kind == "bridge_rf":
            bridge_rf = res
        elif kind == "esp":
            ctrl = meta
            t = telem_map.get(ctrl.id)
            entry = dict(res)
            entry["id"] = ctrl.id
            entry["name"] = ctrl.name
            if t is not None:
                entry["online"] = bool(getattr(t, "online", False))
                entry["rssi"] = getattr(t, "rssi", None)
                entry["fps"] = round(float(getattr(t, "fps", 0.0)), 1)
                entry["drops"] = (
                    int(getattr(t, "drop_late", 0))
                    + int(getattr(t, "drop_ovf", 0))
                    + int(getattr(t, "drop_inc", 0))
                )
                entry["p99_us"] = int(getattr(t, "p99_us", 0))
            esp_pings.append(entry)

    host_net = read_host_net_stats()
    verdict = build_congestion_verdict(
        hue_mode=str(status.get("mode") or "disconnected"),
        dtls_stats=dtls_stats,
        bridge_ping=bridge_ping,
        router_ping=router_ping,
        esp_pings=esp_pings,
        bridge_rf=bridge_rf,
        host_net=host_net,
    )

    return {
        "ok": True,
        "timestamp": time.time(),
        "hue_mode": status.get("mode"),
        "dtls_stats": dtls_stats,
        "router_ping": router_ping,
        "bridge_ping": bridge_ping,
        "esp_pings": esp_pings,
        "bridge_rf": bridge_rf,
        "host_net": host_net,
        "verdict": verdict,
    }
