"""Validate frame delivery, packet/fragment loss, and multi-FPS sweep benchmarks."""

from __future__ import annotations

import time
from typing import Any, Dict, List, Optional, Tuple

from .telemetry import TetraLabClient, WindowSummary, collect_window
from .test_buffer_capacity import evaluate_buffer_and_health
from .test_clock_sync import evaluate_clock_sync

# Must match TetraManager's SettingsUpdate.lookahead_ms minimum (50 ms)
API_MIN_LOOKAHEAD_MS = 50


def _controller_hw_caps(item: Dict[str, Any]) -> Tuple[int, int]:
    """Return `(buf_cap, wire_time_us)` for a controller dict from `/api/controllers`."""
    cfg = item.get("config") or {}
    telem = item.get("telemetry") or {}
    total_ch = 0
    max_pin_us = 0
    pin_us: Dict[int, int] = {}
    for s in cfg.get("strips") or []:
        if not s.get("enabled", True):
            continue
        cnt = max(0, int(s.get("count") or 0))
        st = str(s.get("strip_type") or "ws281x").lower()
        bpp = 5 if st in ("fw1906", "ws2805") else (4 if st in ("sk6812_rgbw", "tm1814") else 3)
        total_ch += cnt * bpp
        pin = int(s.get("pin") or 0)
        us_per_led = 30 if bpp == 3 else (40 if bpp == 4 else 50)
        pin_us[pin] = pin_us.get(pin, 0) + cnt * us_per_led
    if pin_us:
        max_pin_us = max(pin_us.values()) + 300

    buf_cap = int(telem.get("buf_cap") or 0)
    if buf_cap < 8:
        ch = max(64, min(6144, total_ch or 64))
        buf_cap = max(8, min(64, 73728 // ch))

    wire_us = max(int(telem.get("rmt_duration_us") or 0), int(telem.get("wire_time_us") or 0), max_pin_us, 300)
    return buf_cap, wire_us


def _estimate_safe_sweep_lookahead(
    controllers: List[Dict[str, Any]],
    fps: int,
    orig_lookahead: int,
) -> int:
    """Compute a buffer-safe lookahead for `fps` clamped to API bounds (`>= 50 ms`)."""
    step_ms = 1000.0 / max(1, int(fps))
    cap_ms = max(API_MIN_LOOKAHEAD_MS, int(orig_lookahead))
    for item in controllers:
        cfg = item.get("config") or {}
        if not cfg.get("enabled") or not cfg.get("ip"):
            continue
        buf_cap, _ = _controller_hw_caps(item)
        safe_slots = max(3, int((buf_cap - 2) * 0.85))
        cap_ms = min(cap_ms, int(safe_slots * step_ms))
    return max(API_MIN_LOOKAHEAD_MS, cap_ms)


def _compute_sweep_node_limits(
    controllers: List[Dict[str, Any]],
    fps: int,
    lookahead_ms: int,
) -> List[Dict[str, Any]]:
    """Identify any enabled controller whose wire time or buffer slots cap its effective FPS below `fps`."""
    limited: List[Dict[str, Any]] = []
    req_fps = max(1.0, float(fps))
    la_ms = max(API_MIN_LOOKAHEAD_MS, int(lookahead_ms))
    for item in controllers:
        cfg = item.get("config") or {}
        if not cfg.get("enabled") or not cfg.get("ip"):
            continue
        buf_cap, wire_us = _controller_hw_caps(item)
        safe_slots = max(3, int((buf_cap - 2) * 0.85))
        wire_fps_cap = 1_000_000.0 / float(wire_us + 400)
        buf_fps_cap = (safe_slots * 1000.0) / float(la_ms)
        eff_fps = min(req_fps, wire_fps_cap, buf_fps_cap)
        if eff_fps < req_fps * 0.98:
            limited.append(
                {
                    "id": str(cfg.get("id") or ""),
                    "name": str(cfg.get("name") or cfg.get("id") or ""),
                    "target_fps": round(req_fps, 1),
                    "effective_fps": round(eff_fps, 1),
                    "wire_fps_cap": round(wire_fps_cap, 1),
                    "buf_fps_cap": round(buf_fps_cap, 1),
                    "limiting_factor": "wire_time" if wire_fps_cap <= buf_fps_cap else "buf_cap",
                }
            )
    return limited


def evaluate_frame_delivery(
    summary: WindowSummary,
    max_loss_pct: float = 0.5,
    expected_fps: Optional[float] = None,
) -> Dict[str, Any]:
    failures: List[str] = []
    warnings: List[str] = []

    if summary.missing_nodes:
        failures.append(
            f"Unresponsive enabled TetraNode(s): {', '.join(summary.missing_nodes)}"
        )

    if not summary.nodes:
        failures.append("No TetraNodes responded")
        return {
            "name": "frame_delivery",
            "passed": False,
            "target_fps": summary.target_fps,
            "pi_effective_fps": summary.pi_effective_fps,
            "failures": failures,
            "warnings": warnings,
        }

    # Verify the Pi actually targeted and delivered the expected FPS during sweep/benchmark runs.
    # If every enabled node is hardware-capped below `expected_fps` (e.g. one long strip alone),
    # compare `pi_effective_fps` against the fastest node's sustainable cap rather than raw target.
    if expected_fps is not None and expected_fps > 0:
        tol_target = max(2.0, expected_fps * 0.05)
        if abs(summary.target_fps - expected_fps) > tol_target:
            failures.append(
                f"Pi targeted {summary.target_fps:.1f} Hz instead of requested {expected_fps:.1f} Hz"
            )
        elif summary.duration_sec >= 2.0:
            node_caps: List[float] = []
            for n in summary.nodes.values():
                nc = float(expected_fps)
                if n.max_wire_fps > 0:
                    nc = min(nc, n.max_wire_fps)
                if n.buf_cap >= 8 and summary.lookahead_ms > 0:
                    safe_slots = max(3, int((n.buf_cap - 2) * 0.85))
                    nc = min(nc, (safe_slots * 1000.0) / float(max(20, summary.lookahead_ms)))
                node_caps.append(nc)
            fleet_expected_tx_fps = max(node_caps) if node_caps else float(expected_fps)
            if (
                summary.pi_effective_fps < fleet_expected_tx_fps * 0.85
                or summary.pi_effective_fps > fleet_expected_tx_fps * 1.15
            ):
                failures.append(
                    f"Pi effective TX rate {summary.pi_effective_fps:.1f} Hz outside ±15% of "
                    f"expected {fleet_expected_tx_fps:.1f} Hz (requested {expected_fps:.1f} Hz)"
                )

    node_metrics: Dict[str, Dict[str, Any]] = {}
    for n in summary.nodes.values():
        # Compute this node's sustainable effective FPS (bounded by RMT wire time and buf_cap)
        node_cap_fps = summary.target_fps if summary.target_fps > 0 else 0.0
        if n.max_wire_fps > 0 and node_cap_fps > 0:
            node_cap_fps = min(node_cap_fps, n.max_wire_fps)
        if n.buf_cap >= 8 and summary.lookahead_ms > 0 and node_cap_fps > 0:
            safe_slots = max(3, int((n.buf_cap - 2) * 0.85))
            node_cap_fps = min(node_cap_fps, (safe_slots * 1000.0) / float(max(20, summary.lookahead_ms)))

        node_eff_ratio = (
            min(1.0, node_cap_fps / summary.target_fps)
            if (summary.target_fps > 0 and node_cap_fps > 0)
            else 1.0
        )
        # Prefer exact per-controller Pi TX count when reported; otherwise scale fleet delta by
        # this controller's intentional scheduler rate-limit ratio.
        expected_rx = (
            float(n.pi_tx_frames_delta)
            if n.pi_tx_frames_delta is not None
            else (float(summary.pi_frames_delta) * node_eff_ratio)
        )
        playout_drops = n.dropped_late_delta + n.dropped_full_delta
        explicit_drops = playout_drops + n.frames_incomplete_delta
        # rx_frames_delta counts all assembled frames (including later late/full drops).
        missing_frames = max(0.0, expected_rx - float(n.rx_frames_delta)) if expected_rx > 0.0 else 0.0
        denom_total = max(expected_rx, float(n.rx_frames_delta + n.frames_incomplete_delta), 1.0)
        missing_loss_pct = (missing_frames / denom_total) * 100.0
        total_lost = max(missing_frames, float(n.frames_incomplete_delta)) + float(playout_drops)
        effective_loss_pct = max(
            float(n.net_loss_pct),
            (total_lost / denom_total) * 100.0,
        )
        rx_pct = (float(n.rx_frames_delta) / expected_rx * 100.0) if expected_rx > 0.0 else 100.0
        tx_pct = (float(n.tx_frames_delta) / float(max(1, n.rx_frames_delta)) * 100.0) if n.rx_frames_delta > 0 else 0.0
        node_metrics[n.id] = {
            "name": n.name,
            "expected_tx": int(round(expected_rx)),
            "rx_frames": n.rx_frames_delta,
            "tx_frames": n.tx_frames_delta,
            "missing_frames": int(round(missing_frames)),
            "explicit_drops": explicit_drops,
            "incomplete_frames": n.frames_incomplete_delta,
            "late_frames": n.dropped_late_delta,
            "full_drops": n.dropped_full_delta,
            "superseded_frames": n.frames_superseded_delta,
            "reception_pct": round(rx_pct, 2),
            "display_pct": round(tx_pct, 2),
            "effective_loss_pct": round(effective_loss_pct, 3),
        }

        if n.rx_frames_delta == 0 and expected_rx > 10.0:
            failures.append(f"{n.name}: received 0 frames while Pi sent {int(round(expected_rx))}")
            continue

        # 1. Verify actual node reception rate & unaccounted missing-frame loss vs Pi transmitted frames!
        #    Catches silent Wi-Fi drops (e.g. 270/300 received = 10% missing) that never increment drop counters.
        if expected_rx > 10.0:
            rx_ratio = float(n.rx_frames_delta) / expected_rx
            if rx_ratio < 0.85:
                failures.append(
                    f"{n.name}: received only {n.rx_frames_delta}/{int(round(expected_rx))} expected frames "
                    f"({rx_ratio * 100.0:.1f}% reception)"
                )
            elif effective_loss_pct > max_loss_pct:
                failures.append(
                    f"{n.name}: effective frame loss {effective_loss_pct:.2f}% > {max_loss_pct:.2f}% "
                    f"(rx={n.rx_frames_delta}/{int(round(expected_rx))}, missing={int(round(missing_frames))} "
                    f"[{missing_loss_pct:.2f}%], late={n.dropped_late_delta}, full={n.dropped_full_delta}, "
                    f"incomplete={n.frames_incomplete_delta})"
                )

        # 2. Verify actual physical RMT display count (catches stalled RMT / 0 displayed frames!)
        if n.rx_frames_delta > 10:
            if n.tx_frames_delta == 0:
                failures.append(
                    f"{n.name}: displayed 0 physical frames despite receiving {n.rx_frames_delta}"
                )
            else:
                unexplained = n.rx_frames_delta - n.tx_frames_delta - n.frames_superseded_delta
                if n.tx_frames_delta < n.rx_frames_delta * 0.80 and unexplained > max(3, int(n.rx_frames_delta * 0.15)):
                    failures.append(
                        f"{n.name}: displayed only {n.tx_frames_delta}/{n.rx_frames_delta} received frames "
                        f"(superseded={n.frames_superseded_delta}, unexplained={unexplained})"
                    )

        # 3. Verify zero RMT hardware errors during delivery
        if n.rmt_errors_delta > 0:
            failures.append(f"{n.name}: {n.rmt_errors_delta} RMT hardware transmit error(s)")

        if expected_rx <= 10.0 and n.net_loss_pct > max_loss_pct:
            failures.append(
                f"{n.name}: network loss {n.net_loss_pct:.2f}% > {max_loss_pct:.2f}% "
                f"(late={n.dropped_late_delta}, full={n.dropped_full_delta}, incomplete={n.frames_incomplete_delta})"
            )
        elif (n.dropped_late_delta > 0 or n.frames_incomplete_delta > 0) and effective_loss_pct <= max_loss_pct:
            warnings.append(
                f"{n.name}: minor drops (late={n.dropped_late_delta}, incomplete={n.frames_incomplete_delta}, loss={effective_loss_pct:.3f}%)"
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
        "nodes": node_metrics,
        "failures": failures,
        "warnings": warnings,
    }


def run_fps_sweep(
    client: TetraLabClient,
    fps_list: List[int],
    duration_per_step_sec: float = 12.0,
    settle_sec: float = 2.5,
    sample_interval: float = 1.0,
    restore_retries: int = 3,
) -> List[Tuple[int, WindowSummary, Dict[str, Any]]]:
    """Sweep target ambient FPS safely, strictly verifying & restoring original settings afterward."""
    orig_cfg = client.get_config()
    orig_idle_mode = orig_cfg.get("idle_mode", "warm_white_shimmer")
    orig_ww = dict(orig_cfg.get("warm_white", {}))
    orig_shimmer = dict(orig_cfg.get("shimmer", {}))
    orig_lookahead = int(orig_cfg.get("lookahead_ms", 250))
    controllers = client.get_controllers()

    results: List[Tuple[int, WindowSummary, Dict[str, Any]]] = []
    sweep_exc: Optional[BaseException] = None
    try:
        for fps in fps_list:
            safe_lookahead = _estimate_safe_sweep_lookahead(controllers, int(fps), orig_lookahead)
            # Patch BOTH warm_white.fps and shimmer.fps, and force a deterministic ambient mode
            # when an unrelated effect (like custom_effect) could override the swept FPS!
            sweep_mode = orig_idle_mode if orig_idle_mode in ("warm_white_shimmer", "shimmer", "off") else "warm_white_shimmer"
            patch: Dict[str, Any] = {
                "idle_mode": sweep_mode,
                "warm_white": {"fps": int(fps)},
                "shimmer": {"fps": int(fps)},
                "lookahead_ms": safe_lookahead,
            }
            client.patch_settings(patch)
            time.sleep(settle_sec)

            summary = collect_window(client, duration_sec=duration_per_step_sec, sample_interval=sample_interval)
            delivery_res = evaluate_frame_delivery(summary, expected_fps=float(fps))
            health_res = evaluate_buffer_and_health(summary)
            sync_res = evaluate_clock_sync(summary)
            hw_limits = _compute_sweep_node_limits(controllers, int(fps), safe_lookahead)

            combined_failures = list(delivery_res["failures"]) + list(health_res["failures"]) + list(sync_res["failures"])
            combined_warnings = list(delivery_res["warnings"]) + list(health_res["warnings"]) + list(sync_res["warnings"])
            for lim in hw_limits:
                combined_warnings.append(
                    f"{lim['name']}: hardware-capped to {lim['effective_fps']} Hz at {fps} Hz / {safe_lookahead} ms "
                    f"({lim['limiting_factor']})"
                )
            eval_res = {
                "name": "fps_sweep_step",
                "passed": len(combined_failures) == 0,
                "target_fps": summary.target_fps,
                "pi_effective_fps": summary.pi_effective_fps,
                "lookahead_ms": safe_lookahead,
                "hardware_limited_nodes": hw_limits,
                "failures": combined_failures,
                "warnings": combined_warnings,
                "checks": {
                    "frame_delivery": delivery_res,
                    "buffer_and_health": health_res,
                    "clock_sync": sync_res,
                },
            }
            results.append((fps, summary, eval_res))
    except BaseException as exc:
        sweep_exc = exc
        raise
    finally:
        # Strictly restore original user settings with retries; NEVER silently swallow restore failures!
        restore_patch: Dict[str, Any] = {
            "idle_mode": orig_idle_mode,
            "warm_white": orig_ww,
            "lookahead_ms": orig_lookahead,
        }
        if orig_shimmer:
            restore_patch["shimmer"] = orig_shimmer

        last_restore_exc: Optional[Exception] = None
        restored = False
        attempts = max(1, int(restore_retries))
        for attempt in range(attempts):
            try:
                client.patch_settings(restore_patch)
                restored = True
                break
            except Exception as exc:
                last_restore_exc = exc
                if attempt + 1 < attempts:
                    time.sleep(0.5 * (attempt + 1))

        if not restored:
            msg = f"Failed to restore original Pi settings after {attempts} attempts: {last_restore_exc}"
            if sweep_exc is None:
                raise RuntimeError(msg) from last_restore_exc
            raise RuntimeError(f"{msg} (while handling {sweep_exc})") from last_restore_exc

    return results
