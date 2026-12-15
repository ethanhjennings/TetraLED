"""Validate frame delivery, packet/fragment loss, and multi-FPS sweep benchmarks."""

from __future__ import annotations

import time
from typing import Any, Dict, List, Optional, Tuple

from .telemetry import TetraLabClient, WindowSummary, collect_window


def _estimate_safe_sweep_lookahead(
    controllers: List[Dict[str, Any]],
    fps: int,
    orig_lookahead: int,
) -> int:
    """Compute a buffer-safe lookahead for `fps` from every enabled controller's real capacity."""
    step_ms = 1000.0 / max(1, int(fps))
    cap_ms = max(20, int(orig_lookahead))
    for item in controllers:
        cfg = item.get("config") or {}
        if not cfg.get("enabled") or not cfg.get("ip"):
            continue
        telem = item.get("telemetry") or {}
        buf_cap = int(telem.get("buf_cap") or 0)
        if buf_cap < 8:
            # Mirror ESP32 DdpReceiver::reconfigure(total_channels)
            total_ch = 0
            for s in cfg.get("strips") or []:
                if not s.get("enabled", True):
                    continue
                cnt = int(s.get("count") or 0)
                st = str(s.get("strip_type") or "ws281x").lower()
                bpp = 5 if st in ("fw1906", "ws2805") else (4 if st in ("sk6812_rgbw", "tm1814") else 3)
                total_ch += max(0, cnt) * bpp
            ch = max(64, min(6144, total_ch or 64))
            buf_cap = max(8, min(64, 73728 // ch))
        safe_slots = max(3, int((buf_cap - 2) * 0.85))
        cap_ms = min(cap_ms, int(safe_slots * step_ms))
    return max(20, cap_ms)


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

    # Verify the Pi actually targeted and delivered the expected FPS during sweep/benchmark runs
    if expected_fps is not None and expected_fps > 0:
        tol_target = max(2.0, expected_fps * 0.05)
        if abs(summary.target_fps - expected_fps) > tol_target:
            failures.append(
                f"Pi targeted {summary.target_fps:.1f} Hz instead of requested {expected_fps:.1f} Hz"
            )
        elif summary.duration_sec >= 2.0:
            if summary.pi_effective_fps < expected_fps * 0.85 or summary.pi_effective_fps > expected_fps * 1.15:
                failures.append(
                    f"Pi effective TX rate {summary.pi_effective_fps:.1f} Hz outside ±15% of requested {expected_fps:.1f} Hz"
                )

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
            eval_res = evaluate_frame_delivery(summary, expected_fps=float(fps))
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
