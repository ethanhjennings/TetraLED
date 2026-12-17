#!/usr/bin/env python3
"""TetraLED Hardware-in-the-Loop (HIL) Validation Runner.

Examples:
    # Safe read-only health & sync validation against live fleet (default):
    python -m hardware_tests.runner --pi http://192.168.0.53:8080 --duration 10

    # Controlled multi-FPS sweep (automatically restores original Pi settings afterward):
    python -m hardware_tests.runner --pi http://192.168.0.53:8080 --sweep 40,60,100,140,200 --duration 10
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import json
import os
from pathlib import Path
from typing import Any, Dict, List

from .telemetry import TetraLabClient, WindowSummary, collect_window
from .test_buffer_capacity import evaluate_buffer_and_health
from .test_clock_sync import evaluate_clock_sync
from .test_frame_delivery import evaluate_frame_delivery, run_fps_sweep
from .test_hue_and_media import evaluate_hue_and_media


def _format_node_table(summary: WindowSummary) -> List[str]:
    lines = [
        "| Node | FW | RSSI | RTT (ms) | Skew (ppm) | Wire / RMT (ms) | Max Wire FPS | Buf Depth | Playout p99 | TX FPS | Net Loss | Superseded | Heap Min (KB) | Reconn | Reset |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|",
    ]
    for n in sorted(summary.nodes.values(), key=lambda x: x.name):
        wire_ms = f"{n.wire_time_us / 1000.0:.2f} / {n.rmt_duration_us_avg / 1000.0:.2f}"
        max_w = f"{n.max_wire_fps:.0f}" if n.max_wire_fps > 0 else "-"
        p99 = f"{n.playout_error_p99_us_max / 1000.0:.2f} ms"
        heap_kb = f"{(n.min_free_heap_hw or n.free_heap_min) / 1024.0:.1f}"
        lines.append(
            f"| {n.name} | {n.fw} | {n.rssi_avg:.0f} dBm | {n.rtt_us_avg / 1000.0:.2f} | "
            f"{n.skew_ppm_avg:+.2f} | {wire_ms} | {max_w} | {n.buf_depth_avg:.1f}/{n.buf_cap} | "
            f"{p99} | {n.effective_tx_fps:.1f} | {n.net_loss_pct:.3f}% | {n.frames_superseded_delta} | "
            f"{heap_kb} | {n.wifi_reconnects_delta} | {n.reset_reason or '-'} |"
        )
    return lines


def render_markdown_report(
    pi_url: str,
    baseline: WindowSummary,
    checks: List[Dict[str, Any]],
    sweep_rows: List[Dict[str, Any]],
) -> str:
    now_str = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    overall_pass = all(c["passed"] for c in checks) and all(r["delivery"]["passed"] for r in sweep_rows)

    expected_cnt = len(baseline.expected_node_ids) or len(baseline.nodes)
    node_count_str = f"{len(baseline.nodes)}/{expected_cnt}"
    lines: List[str] = [
        f"# TetraLED Hardware Validation Report ({now_str})",
        "",
        f"- **Coordinator:** `{pi_url}`",
        f"- **Overall Result:** **{'PASS' if overall_pass else 'FAIL'}**",
        f"- **Active Nodes:** `{node_count_str}` | **Baseline FPS:** `{baseline.target_fps:.0f} Hz` (Pi actual `{baseline.pi_effective_fps:.1f} Hz`) | **Lookahead:** `{baseline.lookahead_ms} ms`",
        f"- **Inter-Node Frame Alignment Spread (max):** `{baseline.inter_node_frame_ts_spread_ms_max} ms`",
        f"- **Philips Hue:** `{'CONNECTED' if baseline.hue_connected_all else ('DISABLED' if not baseline.hue_enabled else 'DISCONNECTED')}` (`mode={baseline.hue_mode}`, `{baseline.hue_effective_fps:.1f} Hz` DTLS)",
        f"- **HDMI / Audio Backend:** `{baseline.media_backend}` (`ready={baseline.mpv_available}`)",
    ]
    if baseline.missing_nodes:
        lines.append(f"- **Missing / Unresponsive Enabled Nodes:** `{', '.join(baseline.missing_nodes)}`")
    lines.extend([
        "",
        "## Check Summary",
        "",
        "| Suite | Result | Details |",
        "|---|---|---|",
    ])

    for c in checks:
        status = "PASS" if c["passed"] else "FAIL"
        notes = c["failures"] + [f"WARN: {w}" for w in c["warnings"]]
        detail = "; ".join(notes) if notes else "All thresholds met"
        lines.append(f"| `{c['name']}` | **{status}** | {detail} |")

    lines.extend(["", f"## Baseline Fleet Telemetry ({baseline.duration_sec:.1f}s @ {baseline.target_fps:.0f} Hz)", ""])
    lines.extend(_format_node_table(baseline))

    if sweep_rows:
        lines.extend(["", "## Multi-FPS Sweep Benchmark", ""])
        lines.append("| Target FPS | Pi TX FPS | Lookahead | Hue FPS | Fleet Max Net Loss | Worst Playout p99 | Total Superseded | Result |")
        lines.append("|---:|---:|---:|---:|---:|---:|---:|---|")
        max_zero_loss = 0
        for row in sweep_rows:
            s: WindowSummary = row["summary"]
            ev: Dict[str, Any] = row["delivery"]
            ev_nodes = ev.get("nodes") or {}
            max_loss = max(
                (float(nm.get("effective_loss_pct", 0.0)) for nm in ev_nodes.values()),
                default=max((n.total_loss_pct for n in s.nodes.values()), default=0.0),
            )
            worst_p99 = max((n.playout_error_p99_us_max for n in s.nodes.values()), default=0)
            tot_sup = sum(n.frames_superseded_delta for n in s.nodes.values())
            if ev["passed"] and max_loss <= 0.1:
                max_zero_loss = max(max_zero_loss, row["fps"])
            lines.append(
                f"| {row['fps']} Hz | {s.pi_effective_fps:.1f} Hz | {s.lookahead_ms} ms | "
                f"{s.hue_effective_fps:.1f} Hz | {max_loss:.3f}% | {worst_p99 / 1000.0:.2f} ms | "
                f"{tot_sup} | **{'PASS' if ev['passed'] else 'FAIL'}** |"
            )
        lines.append("")
        lines.append(f"- **Highest Near-Zero-Loss Network FPS (<= 0.1% loss across all nodes):** **{max_zero_loss} Hz**")
        for row in sweep_rows:
            lines.extend(["", f"### Sweep Detail — {row['fps']} Hz ({row['summary'].duration_sec:.1f}s)", ""])
            lines.extend(_format_node_table(row["summary"]))

    lines.append("")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="TetraLED hardware-in-the-loop validation suite")
    parser.add_argument("--pi", default="https://192.168.0.53", help="TetraManager base URL")
    parser.add_argument(
        "--password",
        default=os.environ.get("TETRALED_PASSWORD", ""),
        help="Optional TetraManager UI admin password (or set TETRALED_PASSWORD)",
    )
    parser.add_argument("--duration", type=float, default=10.0, help="Measurement window in seconds")
    parser.add_argument("--interval", type=float, default=1.0, help="Telemetry polling interval in seconds")
    parser.add_argument(
        "--sweep",
        default="",
        help="Optional comma-separated FPS sweep (e.g. 40,60,100,140,200). Restores original settings afterward.",
    )
    parser.add_argument("--out-dir", type=Path, default=Path(__file__).resolve().parent / "reports")
    args = parser.parse_args()

    client = TetraLabClient(args.pi, password=args.password or None)
    print(f"[HIL] Running baseline read-only validation on {args.pi} for {args.duration:.1f}s...")
    baseline = collect_window(client, duration_sec=args.duration, sample_interval=args.interval)

    checks = [
        evaluate_clock_sync(baseline),
        evaluate_buffer_and_health(baseline),
        evaluate_frame_delivery(baseline),
        evaluate_hue_and_media(baseline),
    ]

    sweep_rows: List[Dict[str, Any]] = []
    if args.sweep.strip():
        fps_list = [int(x.strip()) for x in args.sweep.split(",") if x.strip()]
        print(f"[HIL] Running controlled FPS sweep {fps_list} ({args.duration:.1f}s/step; settings auto-restored)...")
        for fps, summary, ev in run_fps_sweep(
            client,
            fps_list=fps_list,
            duration_per_step_sec=args.duration,
            sample_interval=args.interval,
        ):
            print(
                f"  -> {fps:3d} Hz: Pi={summary.pi_effective_fps:5.1f} Hz | Hue={summary.hue_effective_fps:4.1f} Hz | "
                f"max_loss={max((n.net_loss_pct for n in summary.nodes.values()), default=0.0):.3f}% | "
                f"worst_p99={max((n.playout_error_p99_us_max for n in summary.nodes.values()), default=0)/1000.0:.2f}ms | "
                f"{'PASS' if ev['passed'] else 'FAIL'}"
            )
            sweep_rows.append({"fps": fps, "summary": summary, "delivery": ev})

    md = render_markdown_report(args.pi, baseline, checks, sweep_rows)
    args.out_dir.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    md_path = args.out_dir / f"report_{stamp}.md"
    json_path = args.out_dir / f"report_{stamp}.json"
    md_path.write_text(md, encoding="utf-8")

    payload: Dict[str, Any] = {
        "timestamp": stamp,
        "pi_url": args.pi,
        "baseline": dataclasses.asdict(baseline),
        "checks": checks,
        "sweep": [
            {"fps": r["fps"], "summary": dataclasses.asdict(r["summary"]), "delivery": r["delivery"]}
            for r in sweep_rows
        ],
    }
    json_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    print("")
    print(md)
    print(f"[HIL] Saved report -> {md_path}")
    print(f"[HIL] Saved raw JSON -> {json_path}")

    overall_pass = all(c["passed"] for c in checks) and all(r["delivery"]["passed"] for r in sweep_rows)
    return 0 if overall_pass else 1


if __name__ == "__main__":
    raise SystemExit(main())
