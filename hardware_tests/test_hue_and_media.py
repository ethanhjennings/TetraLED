"""Validate Philips Hue Entertainment v2 DTLS health and HDMI media backend readiness."""

from __future__ import annotations

from typing import Any, Dict, List

from .telemetry import WindowSummary


def evaluate_hue_and_media(summary: WindowSummary) -> Dict[str, Any]:
    failures: List[str] = []
    warnings: List[str] = []

    if summary.hue_enabled:
        if not summary.hue_connected_all:
            failures.append(
                f"Philips Hue was not connected for entire window "
                f"(mode={summary.hue_mode}, last_error={summary.hue_last_error!r})"
            )
        if summary.hue_last_error:
            warnings.append(f"Philips Hue reported last_error: {summary.hue_last_error}")
        if summary.hue_mode == "native_idle":
            # Native CLIP v2 full-brightness idle intentionally sends 0 DTLS packets!
            pass
        elif summary.pi_frames_delta > 10 and summary.hue_packets_delta == 0:
            failures.append("Philips Hue sent 0 DTLS packets while streaming in Entertainment mode")
    else:
        warnings.append("Philips Hue Entertainment is disabled in config")

    if not summary.mpv_available:
        warnings.append("HDMI/Audio media backend is unavailable (neither libvlc nor mpv detected)")

    return {
        "name": "hue_and_media",
        "passed": len(failures) == 0,
        "hue_enabled": summary.hue_enabled,
        "hue_connected_all": summary.hue_connected_all,
        "hue_mode": summary.hue_mode,
        "hue_effective_fps": summary.hue_effective_fps,
        "hue_native_updates_delta": summary.hue_native_updates_delta,
        "media_backend": summary.media_backend,
        "mpv_available": summary.mpv_available,
        "failures": failures,
        "warnings": warnings,
    }
