"""Validate clock synchronization lock, RTT, crystal skew stability, and inter-node alignment."""

from __future__ import annotations

from typing import Any, Dict, List

from .telemetry import WindowSummary


def evaluate_clock_sync(summary: WindowSummary) -> Dict[str, Any]:
    failures: List[str] = []
    warnings: List[str] = []

    if summary.missing_nodes:
        failures.append(f"Unresponsive enabled TetraNode(s): {', '.join(summary.missing_nodes)}")

    if not summary.nodes:
        failures.append("No TetraNodes responded")
        return {"name": "clock_sync", "passed": False, "failures": failures, "warnings": warnings}

    for n in summary.nodes.values():
        if not n.synced_all:
            failures.append(f"{n.name}: lost clock sync during test window")
        if n.rtt_us_avg > 25_000:
            failures.append(f"{n.name}: high average RTT ({n.rtt_us_avg:.0f} us > 25000 us)")
        elif n.rtt_us_avg > 12_000:
            warnings.append(f"{n.name}: elevated average RTT ({n.rtt_us_avg:.0f} us)")
        if abs(n.skew_ppm_avg) > 100.0:
            failures.append(f"{n.name}: extreme crystal skew ({n.skew_ppm_avg:+.2f} ppm)")
        if n.skew_ppm_span > 15.0:
            warnings.append(f"{n.name}: skew shifted by {n.skew_ppm_span:.2f} ppm during window")
        if n.playout_error_p99_us_max > 2500:
            warnings.append(f"{n.name}: playout p99 jitter {n.playout_error_p99_us_max} us (> 2.5 ms)")

    # Parallel HTTP polling across 7 nodes adds ~10-25ms read skew, so >60ms indicates real drift
    if summary.inter_node_frame_ts_spread_ms_max > 60:
        failures.append(
            f"Inter-node last_frame_ts spread too wide ({summary.inter_node_frame_ts_spread_ms_max} ms > 60 ms)"
        )

    return {
        "name": "clock_sync",
        "passed": len(failures) == 0,
        "inter_node_spread_ms_max": summary.inter_node_frame_ts_spread_ms_max,
        "failures": failures,
        "warnings": warnings,
    }
