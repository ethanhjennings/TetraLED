"""Built-in ambient and test LED frame generators.

Includes the default Warm White + Light Shimmer ambient effect so the show
controllers glow smoothly in sync whenever no xLights sequence is running.
"""

from __future__ import annotations

import colorsys
import math
from typing import Dict, List

from .models import ControllerConfig, WarmWhiteConfig


class WarmWhiteShimmerEffect:
    """Smooth organic warm white with gentle per-pixel shimmer."""

    def __init__(self) -> None:
        self._phase_cache: Dict[int, List[tuple[float, float, float]]] = {}

    def _get_pixel_phases(self, count: int) -> List[tuple[float, float, float]]:
        cached = self._phase_cache.get(count)
        if cached is not None:
            return cached
        # Deterministic pseudo-random phases per pixel (no harsh clustering)
        phases: List[tuple[float, float, float]] = []
        for i in range(count):
            h1 = ((i * 2654435761) & 0xFFFF) / 65535.0 * math.tau
            h2 = ((i * 2246822519 + 1337) & 0xFFFF) / 65535.0 * math.tau
            # Slight per-pixel speed variance around 1.0 so shimmer feels organic
            spd = 0.78 + (((i * 3266489917) & 0xFF) / 255.0) * 0.44
            phases.append((h1, h2, spd))
        self._phase_cache[count] = phases
        return phases

    def render_controller(
        self, controller: ControllerConfig, t_sec: float, cfg: WarmWhiteConfig
    ) -> bytes:
        total_ch = controller.total_channels()
        if total_ch <= 0:
            return b""

        buf = bytearray(total_ch)
        # Blend between warm incandescent (~2700K) and soft candlelight (~2200K)
        w = max(0.0, min(1.0, cfg.warmth))
        base_r = 255.0
        base_g = 196.0 - 44.0 * w   # 196 -> 152
        base_b = 112.0 - 58.0 * w   # 112 -> 54
        bri = cfg.brightness / 255.0
        shimmer = max(0.0, min(0.8, cfg.shimmer_amount))
        speed = max(0.1, cfg.shimmer_speed)

        sin = math.sin
        global_pixel_offset = (controller.fseq_start_channel - 1) // 3

        cursor = 0
        for strip in controller.strips:
            if not strip.enabled or strip.count <= 0:
                continue
            bpp = 4 if strip.rgbw else 3
            start = strip.start_channel if strip.start_channel >= 0 else cursor
            phases = self._get_pixel_phases(strip.count + global_pixel_offset)

            for p in range(strip.count):
                p1, p2, spd = phases[p + global_pixel_offset]
                # Two slow incommensurate sine waves + subtle sparkle crest
                w1 = sin(t_sec * 1.45 * speed * spd + p1)
                w2 = sin(t_sec * 2.65 * speed * (1.2 - 0.2 * spd) + p2)
                combined = 0.5 * (w1 + w2)  # -1.0 .. +1.0
                # Soft gentle modulation centered near top so base glow stays steady
                level = bri * (1.0 - shimmer * 0.5 * (1.0 - combined))
                if level < 0.0:
                    level = 0.0
                elif level > 1.0:
                    level = 1.0

                off = start + p * bpp
                if off + bpp > total_ch:
                    break

                if strip.rgbw:
                    # Use dedicated warm white LED channel + gentle amber RGB tint
                    buf[off] = int(base_r * 0.35 * level)
                    buf[off + 1] = int(base_g * 0.25 * level)
                    buf[off + 2] = int(base_b * 0.08 * level)
                    buf[off + 3] = int(255.0 * level)
                else:
                    buf[off] = int(base_r * level)
                    buf[off + 1] = int(base_g * level)
                    buf[off + 2] = int(base_b * level)

            cursor = start + strip.count * bpp

        return bytes(buf)


def render_solid_controller(controller: ControllerConfig, rgb: List[int]) -> bytes:
    total_ch = controller.total_channels()
    if total_ch <= 0:
        return b""
    r = max(0, min(255, rgb[0] if len(rgb) > 0 else 255))
    g = max(0, min(255, rgb[1] if len(rgb) > 1 else 190))
    b = max(0, min(255, rgb[2] if len(rgb) > 2 else 100))

    buf = bytearray(total_ch)
    cursor = 0
    for strip in controller.strips:
        if not strip.enabled or strip.count <= 0:
            continue
        bpp = 4 if strip.rgbw else 3
        start = strip.start_channel if strip.start_channel >= 0 else cursor
        for p in range(strip.count):
            off = start + p * bpp
            if off + bpp > total_ch:
                break
            buf[off] = r
            buf[off + 1] = g
            buf[off + 2] = b
            if strip.rgbw:
                buf[off + 3] = min(r, g, b)
        cursor = start + strip.count * bpp
    return bytes(buf)


def render_rainbow_controller(controller: ControllerConfig, t_sec: float) -> bytes:
    """Useful test pattern for verifying strip direction, pin mapping, and color order."""
    total_ch = controller.total_channels()
    if total_ch <= 0:
        return b""

    buf = bytearray(total_ch)
    cursor = 0
    for strip in controller.strips:
        if not strip.enabled or strip.count <= 0:
            continue
        bpp = 4 if strip.rgbw else 3
        start = strip.start_channel if strip.start_channel >= 0 else cursor
        denom = max(1, strip.count)
        for p in range(strip.count):
            hue = (p / denom + t_sec * 0.18) % 1.0
            rf, gf, bf = colorsys.hsv_to_rgb(hue, 1.0, 1.0)
            off = start + p * bpp
            if off + bpp > total_ch:
                break
            buf[off] = int(rf * 255)
            buf[off + 1] = int(gf * 255)
            buf[off + 2] = int(bf * 255)
            if strip.rgbw:
                buf[off + 3] = 0
        cursor = start + strip.count * bpp
    return bytes(buf)
