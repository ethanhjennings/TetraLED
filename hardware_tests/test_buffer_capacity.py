"""Validate jitter-buffer capacity, headroom, RMT driver health, and heap stability."""

from __future__ import annotations

from typing import Any, Dict, List

from .telemetry import WindowSummary


def evaluate_buffer_and_health(summary: WindowSummary) -> Dict[str, Any]:
    failures: List[str] = []
    warnings: List[str] = []

    if summary.missing_nodes:
        failures.append(f"Unresponsive enabled TetraNode(s): {', '.join(summary.missing_nodes)}")

    if not summary.nodes:
        failures.append("No TetraNodes responded")
        return {"name": "buffer_and_health", "passed": False, "failures": failures, "warnings": warnings}

    expected_depth = (summary.lookahead_ms * summary.target_fps) / 1000.0

    for n in summary.nodes.values():
        if n.reboots_detected > 0:
            failures.append(f"{n.name}: rebooted {n.reboots_detected}x during window (reason={n.reset_reason})")
        if n.wifi_reconnects_delta > 0:
            warnings.append(f"{n.name}: {n.wifi_reconnects_delta} Wi-Fi reconnect(s) during window")
        if n.rmt_errors_delta > 0:
            failures.append(f"{n.name}: {n.rmt_errors_delta} RMT hardware transmit error(s)")
        if n.dropped_full_delta > 0:
            failures.append(
                f"{n.name}: buffer overflow ({n.dropped_full_delta} dropped_full; max_depth={n.buf_depth_max}/{n.buf_cap})"
            )
        if n.buf_cap > 0 and expected_depth >= n.buf_cap * 0.92:
            warnings.append(
                f"{n.name}: lookahead ({summary.lookahead_ms}ms @ {summary.target_fps:.0f}Hz ≈ {expected_depth:.1f} frames) "
                f"is close to buf_cap={n.buf_cap}"
            )
        if n.free_heap_min > 0 and n.free_heap_min < 40_000:
            failures.append(f"{n.name}: low free heap ({n.free_heap_min} bytes < 40000)")
        if n.rssi_avg < -78:
            warnings.append(f"{n.name}: weak Wi-Fi signal ({n.rssi_avg:.1f} dBm)")
        if n.ota_state and n.ota_state != "valid":
            warnings.append(f"{n.name}: OTA state is '{n.ota_state}' on {n.boot_partition} (not yet confirmed valid)")

    return {
        "name": "buffer_and_health",
        "passed": len(failures) == 0,
        "expected_buf_depth": round(expected_depth, 1),
        "failures": failures,
        "warnings": warnings,
    }
