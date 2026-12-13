"""Validate frame delivery, packet/fragment loss, and multi-FPS sweep benchmarks."""

from __future__ import annotations

import time
from typing import Any, Dict, List, Tuple

from .telemetry import TetraLabClient, WindowSummary, collect_window


def evaluate_frame_delivery(summary: WindowSummary, max_loss_pct: float = 0.5) -> Dict[str, Any]:
    failures: List[str] = []
    warnings: List[str] = []

    if not summary.nodes:
        return {"name": "frame_delivery", "passed": False, "failures": ["No TetraNodes responded"], "warnings": []}

    for n in summary.nodes.values():
        if n.rx_frames_delta == 0 and summary.pi_frames_delta > 10:
            failures.append(f"{n.name}: received 0 frames while Pi sent {summary.pi_frames_delta}")
            continue
        if n.net_loss_pct > max_loss_pct:
            failures.append(
                f"{n.name}: network loss {n.net_loss_pct:.2f}% > {max_loss_pct:.2f}% "
                f"(late={n.dropped_late_delta}, full={n.dropped_full_delta}, incomplete={n.frames_incomplete_delta})"
            )
        elif n.dropped_late_delta > 0 or n.frames_incomplete_delta > 0:
            warnings.append(
                f"{n.name}: minor drops (late={n.dropped_late_delta}, incomplete={n.frames_incomplete_delta}, loss={n.net_loss_pct:.3f}%)"
            )
        if n.frames_superseded_delta > 0:
            if n.max_wire_fps > 0 and summary.target_fps > n.max_wire_fps:
                warnings.append(
                    f"{n.name}: {n.frames_superseded_delta} frames superseded (expected: target {summary.target_fps:.0f} Hz "
                    f"> physical RMT wire limit {n.max_wire_fps:.1f} Hz)"
                )
            else:
                warnings.append(f"{n.name}: {n.frames_superseded_delta} frames superseded")

    return {
        "name": "frame_delivery",
        "passed": len(failures) == 0,
        "target_fps": summary.target_fps,
        "pi_effective_fps": summary.pi_effective_fps,
        "failures": failures,
        "warnings": warnings,
    }


def run_fps_sweep(
    client: TetraLabClient,
    fps_list: List[int],
    duration_per_step_sec: float = 12.0,
    settle_sec: float = 2.5,
    sample_interval: float = 1.0,
) -> List[Tuple[int, WindowSummary, Dict[str, Any]]]:
    """Sweep target ambient FPS safely, always restoring Ethan's exact original settings afterward."""
    orig_cfg = client.get_config()
    orig_idle_mode = orig_cfg.get("idle_mode", "warm_white_shimmer")
    orig_ww = dict(orig_cfg.get("warm_white", {}))
    orig_lookahead = int(orig_cfg.get("lookahead_ms", 250))

    results: List[Tuple[int, WindowSummary, Dict[str, Any]]] = []
    try:
        for fps in fps_list:
            # Ensure lookahead fits comfortably inside every ESP32's 64-slot buffer even at 200 Hz
            # (e.g. at 200 Hz, 220 ms = 44 slots < 64; at <= 150 Hz keep original lookahead)
            safe_lookahead = min(orig_lookahead, 220) if fps > 150 else orig_lookahead
            patch: Dict[str, Any] = {
                "warm_white": {"fps": int(fps)},
                "lookahead_ms": safe_lookahead,
            }
            # Ensure Pi is actively streaming frames (if idle_mode was "off", temporarily keep it streaming)
            if orig_idle_mode == "off":
                patch["idle_mode"] = "off"  # Even "off" streams blackout frames at warm_white.fps!
            client.patch_settings(patch)
            time.sleep(settle_sec)

            summary = collect_window(client, duration_sec=duration_per_step_sec, sample_interval=sample_interval)
            eval_res = evaluate_frame_delivery(summary)
            results.append((fps, summary, eval_res))
    finally:
        # Strictly restore original user settings regardless of test outcome or interruption
        restore_patch = {
            "idle_mode": orig_idle_mode,
            "warm_white": orig_ww,
            "lookahead_ms": orig_lookahead,
        }
        try:
            client.patch_settings(restore_patch)
        except Exception:
            pass

    return results
