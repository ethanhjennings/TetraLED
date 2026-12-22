"""Built-in ambient and test LED frame generators.

Supports 3-channel RGB, 4-channel RGBW (SK6812/TM1814), 5-channel RGBCCT
(FW1906/WS2811 RGBCCT & WS2805), and 3-channel WWA strips natively.
"""

from __future__ import annotations

import colorsys
import math
from functools import lru_cache
from typing import Any, Dict, List, Optional, Tuple

from .dither import (
    DITHER_MIN_FPS,
    MIN_LIT_PWM,
    get_dither_threshold,
    get_wash_dither_thresholds,
    quantize_pixel_u8,
    round_pwm_u8,
)
from .models import (
    COLOR_FX_MODES,
    BlinkConfig,
    ColorFxConfig,
    ControllerConfig,
    ShimmerConfig,
    WarmWhiteConfig,
)
from .patterns import BUILTIN_DISCRETE_PALETTES, STATEFUL_BLINK, render_pattern_samples, resolve_color_source

KELVIN_MIN: int = 1500
KELVIN_MAX: int = 10000
DEFAULT_KELVIN: int = 2940


def _wb_factors_5(strip) -> Tuple[float, float, float, float, float]:
    """Return a length-5 `(r, g, b, ww, cw)` white-balance tuple padded with 1.0."""
    wb = strip.white_balance_factors()
    n = len(wb)
    if n >= 5:
        return (wb[0], wb[1], wb[2], wb[3], wb[4])
    if n == 4:
        return (wb[0], wb[1], wb[2], wb[3], 1.0)
    if n == 3:
        return (wb[0], wb[1], wb[2], 1.0, 1.0)
    return (
        wb[0] if n > 0 else 1.0,
        wb[1] if n > 1 else 1.0,
        wb[2] if n > 2 else 1.0,
        wb[3] if n > 3 else 1.0,
        wb[4] if n > 4 else 1.0,
    )


def legacy_warmth_to_kelvin(warmth: float) -> int:
    """Convert legacy WarmWhiteConfig `warmth` (0..1) to Kelvin (4000K..2200K)."""
    w = max(0.0, min(1.0, float(warmth)))
    if w <= 0.733:
        ww = min(1.0, 0.45 + 0.75 * w)
        cw = max(0.0, 0.55 - 0.75 * w)
        tot = max(1e-6, ww + cw)
        mirek = (ww * 370.0 + cw * 153.0) / tot
    else:
        extra = (w - 0.733) / 0.267
        mirek = 370.0 + extra * 84.0
    return max(KELVIN_MIN, min(KELVIN_MAX, int(round(1_000_000.0 / mirek))))


def kelvin_to_warmth(kelvin: float) -> float:
    """Normalized warmth factor in [0, 1] (0 = 10000K arctic cool, 1 = 1500K deep ember)."""
    k = max(float(KELVIN_MIN), min(float(KELVIN_MAX), float(kelvin)))
    return max(0.0, min(1.0, (float(KELVIN_MAX) - k) / float(KELVIN_MAX - KELVIN_MIN)))


def resolve_warm_white_kelvin(cfg: WarmWhiteConfig) -> int:
    """Resolve exact Kelvin temperature (1500..10000 K) from WarmWhiteConfig."""
    if cfg.kelvin is not None:
        return max(KELVIN_MIN, min(KELVIN_MAX, int(cfg.kelvin)))
    return legacy_warmth_to_kelvin(cfg.warmth)


def kelvin_to_rgb_linear(kelvin: float) -> Tuple[float, float, float]:
    """Convert Kelvin (1500..10000 K) to optical linear-light RGB PWM ratios in [0, 1].

    Uses Tanner Helland's continuous Planckian locus approximation with linear LED
    optical gamma so RGB strips visually match dedicated WW/CW LEDs across 1500K-10000K.
    """
    k = max(float(KELVIN_MIN), min(float(KELVIN_MAX), float(kelvin)))
    t = k / 100.0
    if t <= 66.0:
        r_s = 1.0
        g_s = max(0.0, min(1.0, (99.4708025861 * math.log(t) - 161.1195681661) / 255.0))
        if t <= 19.0:
            b_s = 0.0
        else:
            b_s = max(0.0, min(1.0, (138.5177312231 * math.log(t - 10.0) - 305.0447927307) / 255.0))
    else:
        r_s = max(0.0, min(1.0, (329.698727446 * ((t - 60.0) ** -0.1332047592)) / 255.0))
        g_s = max(0.0, min(1.0, (288.1221695283 * ((t - 60.0) ** -0.0755148492)) / 255.0))
        b_s = 1.0

    r_l = r_s ** 1.85
    g_l = g_s ** 1.85
    b_l = b_s ** 1.85
    mx = max(r_l, g_l, b_l, 1e-6)
    return (r_l / mx, g_l / mx, b_l / mx)


def kelvin_to_rgbcct_channels(kelvin: float) -> Tuple[float, float, float, float, float]:
    """Map Kelvin (1500..10000 K) to 5-channel RGBCCT (R, G, B, WW, CW) linear ratios.

    - 2700K..6500K: pure high-CRI mired-uniform blend of dedicated WW (2700K) & CW (6500K) dies.
    - 1500K..2699K: seamlessly blends deep amber/red RGB past the native 2700K WW limit.
    - 6501K..10000K: seamlessly blends sky-blue/ice-cyan RGB past the native 6500K CW limit.
    """
    k = max(float(KELVIN_MIN), min(float(KELVIN_MAX), float(kelvin)))
    if k < 2700.0:
        ext = (2700.0 - k) / 1200.0  # 0 at 2700K -> 1 at 1500K
        ww = max(0.08, 1.0 - 0.88 * (ext ** 1.25))
        r = min(1.0, 0.96 * (ext ** 0.88))
        g = min(0.28, 0.25 * (ext ** 1.05) * (1.0 - 0.55 * ext))
        return (r, g, 0.0, ww, 0.0)
    if k <= 6500.0:
        m = 1_000_000.0 / k
        m_cw = 1_000_000.0 / 6500.0
        m_ww = 1_000_000.0 / 2700.0
        t_warm = max(0.0, min(1.0, (m - m_cw) / (m_ww - m_cw)))
        return (0.0, 0.0, 0.0, t_warm, 1.0 - t_warm)
    ext = (k - 6500.0) / 3500.0  # 0 at 6500K -> 1 at 10000K
    cw = max(0.35, 1.0 - 0.55 * (ext ** 1.10))
    g = 0.14 * (ext ** 1.15)
    b = min(1.0, 0.94 * (ext ** 0.90))
    return (0.0, g, b, 0.0, cw)


def kelvin_to_rgbw_channels(kelvin: float) -> Tuple[float, float, float, float]:
    """Map Kelvin (1500..10000 K) to 4-channel RGBW (R, G, B, W) linear ratios."""
    k = max(float(KELVIN_MIN), min(float(KELVIN_MAX), float(kelvin)))
    r_l, g_l, b_l = kelvin_to_rgb_linear(k)
    if k < 3000.0:
        ext = (3000.0 - k) / 1500.0
        w_ch = max(0.15, 1.0 - 0.82 * (ext ** 1.2))
        rgb_mix = 0.15 + 0.85 * ext
    elif k <= 4500.0:
        w_ch = 1.0
        rgb_mix = 0.15
    else:
        ext = (k - 4500.0) / 5500.0
        w_ch = max(0.35, 1.0 - 0.60 * (ext ** 1.1))
        rgb_mix = 0.15 + 0.85 * ext
    return (min(1.0, r_l * rgb_mix), min(1.0, g_l * rgb_mix), min(1.0, b_l * rgb_mix), w_ch)


def kelvin_to_wwa_channels(kelvin: float) -> Tuple[float, float, float]:
    """Map Kelvin (1500..10000 K) to 3-channel WWA (CW, WW, Amber) linear ratios."""
    k = max(float(KELVIN_MIN), min(float(KELVIN_MAX), float(kelvin)))
    if k < 2700.0:
        ext = (2700.0 - k) / 1200.0
        return (0.0, max(0.10, 1.0 - 0.80 * ext), min(1.0, ext ** 0.85))
    if k <= 6500.0:
        m = 1_000_000.0 / k
        t_warm = max(0.0, min(1.0, (m - (1_000_000.0 / 6500.0)) / ((1_000_000.0 / 2700.0) - (1_000_000.0 / 6500.0))))
        return (1.0 - t_warm, t_warm, 0.0)
    return (1.0, 0.0, 0.0)


def _quant_wash_ch(val: float, thresh: float, no_zero_one_dither: bool) -> int:
    """Quantize a float PWM value in [0, 255]; suppresses visible 0<->1 twinkle on dedicated WW/CW dies."""
    if val <= 0.0:
        return 0
    if val >= 255.0:
        return 255
    if no_zero_one_dither and val < 1.0:
        return 1 if val >= 0.5 else 0
    v = int(val + thresh)
    return 255 if v > 255 else v


class WarmWhiteShimmerEffect:
    """Steady, optically balanced warm-to-cool white generator across RGB, RGBW, RGBCCT, and WWA strips."""

    def render_controller(
        self,
        controller: ControllerConfig,
        t_sec: float,
        cfg: WarmWhiteConfig,
        gamma: float = 2.2,
        brightness: Optional[int] = None,
        frame_idx: Optional[int] = None,
        eff_fps: float = 200.0,
        strip_scales: Optional[List[Tuple[Optional[float], Optional[List[float]]]]] = None,
        min_lit: float = MIN_LIT_PWM,
    ) -> bytes:
        total_ch = controller.total_channels()
        if total_ch <= 0:
            return b""

        buf = bytearray(total_ch)
        kelvin = resolve_warm_white_kelvin(cfg)
        level = max(0.0, min(1.0, cfg.brightness / 255.0))
        if brightness is not None:
            level *= max(0.0, min(1.0, int(brightness) / 255.0))

        # Full-range 1500K..10000K optical channel mixes across RGB, RGBW, RGBCCT, and WWA
        ch_rgb = kelvin_to_rgb_linear(kelvin)
        ch_5 = kelvin_to_rgbcct_channels(kelvin)
        ch_4 = kelvin_to_rgbw_channels(kelvin)
        ch_wwa = kelvin_to_wwa_channels(kelvin)

        if frame_idx is not None:
            # Single-stage float brightness + per-GPIO white balance + optional dithering
            base_scale255 = level * 255.0
            fidx = int(frame_idx)
            dither_on = float(eff_fps) >= DITHER_MIN_FPS
            thresh_1 = get_dither_threshold(fidx, eff_fps)
            thresh_4 = get_wash_dither_thresholds(fidx, eff_fps)
            cursor = 0
            for si, strip in enumerate(controller.strips):
                if not strip.enabled or strip.count <= 0:
                    continue
                bpp = strip.ddp_channels_per_led()
                start = strip.start_channel if strip.start_channel >= 0 else cursor
                if start < total_ch:
                    n_pix = min(strip.count, (total_ch - start) // bpp)
                    use_rgb_only = strip.use_rgb_only()
                    if bpp >= 5:
                        ch_base = (ch_rgb[0], ch_rgb[1], ch_rgb[2], 0.0, 0.0) if use_rgb_only else ch_5
                    elif bpp == 4:
                        ch_base = ch_4
                    elif strip.strip_type == "ws2812_wwa":
                        ch_base = ch_wwa
                    else:
                        ch_base = ch_rgb
                    if not strip.is_white_balance_identity():
                        wb = strip.white_balance_factors()
                        ch_base = tuple(c * f for c, f in zip(ch_base, wb))
                    uni_s, px_s = (
                        strip_scales[si]
                        if (strip_scales is not None and si < len(strip_scales))
                        else (1.0, None)
                    )
                    use_wash4 = dither_on and n_pix >= 8
                    white_ch_start = (
                        0 if strip.strip_type == "ws2812_wwa"
                        else (99 if use_rgb_only else (3 if bpp >= 4 else 99))
                    )
                    if px_s is None:
                        sc = base_scale255 * (1.0 if uni_s is None else uni_s)
                        if sc > 0.0:
                            if use_wash4:
                                tile = bytearray(4 * bpp)
                                scaled_vals = tuple(c * sc for c in ch_base)
                                for p_i in range(4):
                                    poff = p_i * bpp
                                    qpix = quantize_pixel_u8(
                                        scaled_vals,
                                        thresh_4[p_i],
                                        white_ch_start=white_ch_start,
                                        dither_on=True,
                                        min_lit=min_lit,
                                    )
                                    tile[poff : poff + len(qpix)] = bytes(qpix)
                                tile_b = bytes(tile)
                                full_reps = n_pix // 4
                                rem_pix = n_pix & 3
                                span_full = full_reps * 4 * bpp
                                buf[start : start + span_full] = tile_b * full_reps
                                if rem_pix > 0:
                                    buf[start + span_full : start + n_pix * bpp] = tile_b[: rem_pix * bpp]
                            else:
                                pix = bytes(
                                    quantize_pixel_u8(
                                        tuple(c * sc for c in ch_base),
                                        thresh_1,
                                        white_ch_start=white_ch_start,
                                        dither_on=dither_on,
                                        min_lit=min_lit,
                                    )
                                )
                                buf[start : start + n_pix * bpp] = pix * n_pix
                    else:
                        for p in range(n_pix):
                            sc = base_scale255 * px_s[p]
                            if sc <= 0.0:
                                continue
                            t_p = thresh_4[p & 3] if use_wash4 else thresh_1
                            poff = start + p * bpp
                            qpix = quantize_pixel_u8(
                                tuple(c * sc for c in ch_base),
                                t_p,
                                white_ch_start=white_ch_start,
                                dither_on=dither_on,
                                min_lit=min_lit,
                            )
                            buf[poff : poff + len(qpix)] = bytes(qpix)
                cursor = start + strip.count * bpp
            return bytes(buf)

        # Legacy un-dithered path (backwards compatible for direct callers without frame_idx)
        lut = _get_inv_gamma_lut(gamma)

        cursor = 0
        for strip in controller.strips:
            if not strip.enabled or strip.count <= 0:
                continue
            bpp = strip.ddp_channels_per_led()
            start = strip.start_channel if strip.start_channel >= 0 else cursor
            if start < total_ch:
                n_pix = min(strip.count, (total_ch - start) // bpp)
                if n_pix > 0:
                    if bpp >= 5:
                        raw_ch = (ch_rgb[0], ch_rgb[1], ch_rgb[2], 0.0, 0.0) if strip.use_rgb_only() else ch_5
                    elif bpp == 4:
                        raw_ch = ch_4
                    elif strip.strip_type == "ws2812_wwa":
                        raw_ch = ch_wwa
                    else:
                        raw_ch = ch_rgb
                    if not strip.is_white_balance_identity():
                        wb = strip.white_balance_factors()
                        raw_ch = tuple(c * f for c, f in zip(raw_ch, wb))
                    pix = bytes(_encode_linear(c * level, lut) for c in raw_ch)
                    if len(pix) < bpp:
                        pix = pix + bytes(bpp - len(pix))
                    buf[start : start + n_pix * bpp] = pix * n_pix

            cursor = start + strip.count * bpp

        return bytes(buf)


# Cyclic color palettes for ShimmerEffect (linear RGB stops in [0, 1])
_SHIMMER_PALETTES: Dict[str, List[tuple[float, float, float]]] = {
    "warm_gold": [
        (1.00, 0.56, 0.14),  # Candlelight warm gold
        (1.00, 0.78, 0.42),  # Champagne warm white
        (1.00, 0.42, 0.06),  # Deep honey amber
        (1.00, 0.88, 0.65),  # Soft ivory gleam
    ],
    "cool_ice": [
        (0.76, 0.94, 1.00),  # Crisp glacier white
        (0.18, 0.78, 1.00),  # Electric ice cyan
        (0.55, 0.72, 1.00),  # Arctic frost blue
        (0.95, 0.99, 1.00),  # Pure diamond starlight
    ],
    "prism_rainbow": [
        (1.00, 0.04, 0.12),  # Ruby red
        (1.00, 0.46, 0.00),  # Tangerine
        (1.00, 0.92, 0.00),  # Gold
        (0.02, 0.94, 0.30),  # Emerald
        (0.00, 0.86, 1.00),  # Cyan
        (0.18, 0.24, 1.00),  # Royal blue
        (0.68, 0.04, 1.00),  # Violet
        (1.00, 0.06, 0.62),  # Hot magenta
    ],
    "aurora": [
        (0.00, 0.96, 0.48),  # Aurora emerald
        (0.00, 0.84, 0.95),  # Glacial teal
        (0.32, 0.16, 1.00),  # Polar indigo
        (0.82, 0.08, 0.96),  # Ultraviolet orchid
        (0.08, 0.98, 0.72),  # Seafoam shimmer
    ],
    "sunset_fire": [
        (1.00, 0.08, 0.02),  # Ember crimson
        (1.00, 0.38, 0.00),  # Molten orange
        (1.00, 0.78, 0.08),  # Solar gold
        (0.96, 0.06, 0.48),  # Sunset magenta
        (0.58, 0.04, 0.86),  # Dusk violet
    ],
}


def _sample_shimmer_palette(stops: List[tuple[float, float, float]], u: float) -> tuple[float, float, float]:
    n = len(stops)
    pos = (u % 1.0) * n
    i0 = int(pos) % n
    i1 = (i0 + 1) % n
    f = pos - int(pos)
    c0 = stops[i0]
    c1 = stops[i1]
    return (
        c0[0] + (c1[0] - c0[0]) * f,
        c0[1] + (c1[1] - c0[1]) * f,
        c0[2] + (c1[2] - c0[2]) * f,
    )


# Strictly 2-phase (fps/2 = 70 Hz @ 140 FPS) temporal phase inversion combined with
# 1D spatial error diffusion along each strip: gives sub-LSB smoothness at 140 FPS
# with ZERO sub-70 Hz (17.5/35 Hz) temporal flicker artifacts on slow shimmers!
def _quantize_errdiff(val: float, scale255: float, err: float) -> tuple[int, float]:
    if val <= 0.0:
        return 0, 0.0
    f = val * scale255 + err
    if f <= 0.0:
        return 0, 0.0
    if f >= 255.0:
        return 255, 0.0
    q = int(f + 0.5)
    if q > 255:
        q = 255
    return q, f - q


class ShimmerEffect:
    """Highly configurable Shimmer mode from subtle starlight to extreme chaotic crystal storms."""

    def __init__(self) -> None:
        self._hash_cache: Dict[int, List[tuple[float, float, float, float, float]]] = {}
        self._frame_counter: int = 0

    def _get_pixel_hashes(self, count: int) -> List[tuple[float, float, float, float, float]]:
        cached = self._hash_cache.get(count)
        if cached is not None:
            return cached
        hashes: List[tuple[float, float, float, float, float]] = []
        for i in range(count):
            p1 = ((i * 2654435761) & 0xFFFF) / 65535.0 * math.tau
            p2 = ((i * 2246822519 + 1337) & 0xFFFF) / 65535.0 * math.tau
            p3 = ((i * 3266489917 + 7919) & 0xFFFF) / 65535.0 * math.tau
            spd = 0.65 + (((i * 668265263) & 0xFF) / 255.0) * 0.75
            col_off = ((i * 374761393 + 97) & 0xFFFF) / 65535.0
            hashes.append((p1, p2, p3, spd, col_off))
        self._hash_cache[count] = hashes
        return hashes

    @staticmethod
    def _resolve_palette(cfg: ShimmerConfig) -> tuple[str, List[tuple[float, float, float]], bool, bool]:
        pal_name = (cfg.palette or "warm_gold").lower()
        if pal_name == "custom":
            rgb = cfg.base_color or [255, 185, 110]
            cr = max(0.0, min(1.0, (rgb[0] if len(rgb) > 0 else 255) / 255.0))
            cg = max(0.0, min(1.0, (rgb[1] if len(rgb) > 1 else 185) / 255.0))
            cb = max(0.0, min(1.0, (rgb[2] if len(rgb) > 2 else 110) / 255.0))
            h, s, v = colorsys.rgb_to_hsv(cr, cg, cb)
            c_shift1 = colorsys.hsv_to_rgb((h + 0.09) % 1.0, min(1.0, s * 1.08), v)
            c_shift2 = colorsys.hsv_to_rgb((h - 0.09) % 1.0, min(1.0, s * 1.08), v)
            c_bright = (min(1.0, cr * 0.6 + 0.4), min(1.0, cg * 0.6 + 0.4), min(1.0, cb * 0.6 + 0.4))
            stops = [(cr, cg, cb), c_shift1, c_bright, c_shift2]
        else:
            stops = _SHIMMER_PALETTES.get(pal_name, _SHIMMER_PALETTES["warm_gold"])
        is_white_family = pal_name in ("warm_gold", "cool_ice")
        is_cool_ice = pal_name == "cool_ice"
        return pal_name, stops, is_white_family, is_cool_ice

    def render_controller(
        self,
        controller: ControllerConfig,
        t_sec: float,
        cfg: ShimmerConfig,
        gamma: float = 2.2,
        brightness: int = 255,
        frame_idx: Optional[int] = None,
        enable_dither: bool = True,
        strip_scales: Optional[List[Tuple[Optional[float], Optional[List[float]]]]] = None,
        min_lit: float = MIN_LIT_PWM,
    ) -> bytes:
        total_ch = controller.total_channels()
        if total_ch <= 0:
            return b""

        buf = bytearray(total_ch)
        if frame_idx is None:
            f_idx = self._frame_counter
            self._frame_counter = (self._frame_counter + 1) & 0xFFFF
        else:
            f_idx = frame_idx & 0xFFFF

        scale255 = max(0, min(255, int(brightness)))
        if scale255 <= 0:
            return bytes(buf)
        scale255_f = float(scale255)

        intensity = max(0.05, min(1.0, float(cfg.intensity)))
        speed = max(0.1, min(12.0, float(cfg.speed)))
        sparkle = max(0.0, min(1.0, float(cfg.sparkle_density)))
        sharpness = max(0.5, min(10.0, float(cfg.sharpness)))
        spread = max(0.0, min(1.0, float(cfg.color_spread)))
        flow = max(0.0, min(1.0, float(cfg.wave_flow)))
        burst = max(0.0, min(1.0, float(cfg.strobe_burst)))

        _pal_name, stops, is_white_family, is_cool_ice = self._resolve_palette(cfg)

        cname = (controller.name or "").lower()
        if "front" in cname:
            room_off = 0.0
        elif "window" in cname:
            room_off = 0.25
        elif "back" in cname or "periodic" in cname:
            room_off = 0.50
        else:
            room_off = 0.15

        # High-rate continuous burst/glitch surge envelope (smooth bell-curve fade-in & fade-out at full FPS)
        burst_rate = min(120.0, 12.0 + 10.0 * speed)
        burst_pos = t_sec * burst_rate
        burst_tick = int(burst_pos)
        burst_frac = burst_pos - burst_tick
        # Smooth bell curve (0 -> 1 -> 0) so bursts fade in and out at full 140 Hz instead of hard-blinking!
        burst_env = math.sin(burst_frac * math.pi) ** 1.4
        burst_hash = (((burst_tick * 1103515245 + 12345) >> 16) & 0xFF) / 255.0
        global_surge = burst_env if (burst > 0.05 and burst_hash < burst * 0.36) else 0.0
        burst_drop_amt = burst_env if ((burst > 0.45) and (burst_hash > 0.92 - 0.20 * burst)) else 0.0

        sin = math.sin
        tau = math.tau
        qe = _quantize_errdiff
        # Flip initial spatial error polarity (+0.25 / -0.25) every single frame -> 70 Hz @ 140 FPS!
        init_err = (0.25 if ((f_idx & 1) == 0) else -0.25) if enable_dither else 0.0
        global_pixel_offset = (controller.fseq_start_channel - 1) // 3
        t_drift = t_sec * (0.04 + 0.24 * speed * (0.25 + 0.75 * spread))
        # Scale twinkle clock proportionally with speed (no fast hardcoded floor at low speed!)
        t_tw = t_sec * (1.85 * speed)

        cursor = 0
        for strip_idx, strip in enumerate(controller.strips):
            if not strip.enabled or strip.count <= 0:
                continue
            bpp = strip.ddp_channels_per_led()
            start = strip.start_channel if strip.start_channel >= 0 else cursor
            n = strip.count
            uni_s, px_s = (
                strip_scales[strip_idx]
                if (strip_scales is not None and strip_idx < len(strip_scales))
                else (1.0, None)
            )
            uni_scale = scale255_f * (1.0 if uni_s is None else uni_s)
            if px_s is None and uni_scale <= 0.0:
                cursor = start + n * bpp
                continue
            has_wb = not strip.is_white_balance_identity()
            wb_r, wb_g, wb_b, wb_ww, wb_cw = _wb_factors_5(strip) if has_wb else (1.0, 1.0, 1.0, 1.0, 1.0)
            inv_n = 1.0 / max(1, n - 1)
            hashes = self._get_pixel_hashes(n + global_pixel_offset)
            # Spatial error accumulators (reset per strip, alternating 70 Hz phase per frame)
            er = eg = eb = eww = ecw = init_err if ((strip_idx & 1) == 0) else -init_err
            # Use spatial error diffusion on dense strips (n >= 16) when dithering is enabled
            diff_gain = (0.85 if n >= 16 else 0.0) if enable_dither else 0.0

            for p in range(n):
                off = start + p * bpp
                if off + bpp > total_ch:
                    break
                p_scale = (scale255_f * px_s[p]) if px_s is not None else uni_scale
                if p_scale <= 0.0:
                    er = eg = eb = eww = ecw = 0.0
                    continue

                p1, p2, p3, pspd, col_off = hashes[p + global_pixel_offset]
                u = p * inv_n

                w_ind = 0.5 + 0.28 * sin(t_sec * 1.65 * speed * pspd + p1) + 0.22 * sin(t_sec * 3.10 * speed * (1.3 - 0.3 * pspd) + p2)
                w_flow = 0.5 + 0.5 * sin((u * 2.2 + room_off + strip_idx * 0.18) * tau - t_sec * 1.9 * speed)
                wave01 = w_ind * (1.0 - flow) + (w_ind * 0.45 + w_flow * 0.55) * flow
                if wave01 < 0.0:
                    wave01 = 0.0
                elif wave01 > 1.0:
                    wave01 = 1.0

                shaped = wave01 ** sharpness
                base_lvl = (1.0 - intensity) * 0.88 + intensity * shaped

                # 3. Silky diamond sparkle bursts with C2 quintic smoothstep fade-in & fade-out at full FPS!
                spark_val = 0.0
                if sparkle > 0.01:
                    tw_s = 0.5 + 0.5 * sin(t_tw * (0.85 + 0.55 * pspd) + p3)
                    tw_s2 = 0.5 + 0.5 * sin(t_tw * 1.73 * pspd + p1 * 1.7)
                    tw_peak = (tw_s * tw_s2) ** (1.6 + 0.65 * sharpness)
                    thresh = 0.58 - 0.52 * sparkle
                    if tw_peak > thresh:
                        su = (tw_peak - thresh) / max(0.08, 1.0 - thresh)
                        if su > 1.0:
                            su = 1.0
                        # Quintic smoothstep (zero slope & curvature at both 0 and 1 -> velvety bloom!)
                        s_env = su * su * su * (su * (su * 6.0 - 15.0) + 10.0)
                        spark_val = min(1.0, s_env * (0.55 + 0.55 * sparkle))

                # 4. Extreme burst / chaos overlay (smooth high-rate cluster flashes & shutter contrast!)
                burst_white = 0.0
                if burst > 0.01:
                    if burst_drop_amt > 0.0 and (((p + burst_tick) & 3) != 0):
                        base_lvl *= (1.0 - 0.82 * burst * burst_drop_amt)
                    elif global_surge > 0.0:
                        cluster_hit = (((p >> 1) + burst_tick) & 3) == (burst_tick & 3)
                        if cluster_hit:
                            burst_white = 0.85 * burst * global_surge
                            base_lvl = min(1.0, base_lvl + 0.75 * burst * global_surge)

                lvl = min(1.0, base_lvl + spark_val * 0.95)
                if lvl <= 0.001:
                    er = eg = eb = eww = ecw = 0.0
                    continue

                pal_u = t_drift + spread * (col_off * 0.65 + u * 0.85 + room_off + (0.25 * spark_val if spread > 0.5 else 0.0))
                rf, gf, bf = _sample_shimmer_palette(stops, pal_u)

                white_kiss = min(1.0, spark_val * (0.45 + 0.35 * (1.0 - spread * 0.5)) + burst_white)
                if diff_gain == 0.0:
                    er = eg = eb = eww = ecw = init_err if ((p & 1) == 0) else -init_err

                if bpp >= 5 and not strip.use_rgb_only():
                    if is_white_family:
                        if is_cool_ice:
                            ww_v = lvl * (0.35 + 0.30 * white_kiss)
                            cw_v = lvl * min(1.0, 0.85 + 0.35 * white_kiss)
                            r_v = rf * lvl * 0.15
                            g_v = gf * lvl * (0.35 * spread + 0.20)
                            b_v = bf * lvl * (0.55 * spread + 0.25)
                        else:
                            ww_v = lvl * min(1.0, 0.92 + 0.20 * white_kiss)
                            cw_v = lvl * (0.18 + 0.72 * white_kiss)
                            r_v = rf * lvl * (0.28 * spread + 0.14)
                            g_v = gf * lvl * (0.12 * spread + 0.05)
                            b_v = 0.0
                    else:
                        sat_scale = 1.0 - 0.55 * white_kiss
                        r_v = rf * lvl * sat_scale
                        g_v = gf * lvl * sat_scale
                        b_v = bf * lvl * sat_scale
                        ww_v = lvl * white_kiss * 0.85
                        cw_v = lvl * white_kiss * 1.00
                    if has_wb:
                        r_v *= wb_r
                        g_v *= wb_g
                        b_v *= wb_b
                        ww_v *= wb_ww
                        cw_v *= wb_cw
                    if enable_dither:
                        qr, er = qe(r_v, p_scale, er * diff_gain if diff_gain else er)
                        qg, eg = qe(g_v, p_scale, eg * diff_gain if diff_gain else eg)
                        qb, eb = qe(b_v, p_scale, eb * diff_gain if diff_gain else eb)
                        qww, eww = qe(ww_v, p_scale, eww * diff_gain if diff_gain else eww)
                        qcw, ecw = qe(cw_v, p_scale, ecw * diff_gain if diff_gain else ecw)
                    else:
                        fr = r_v * p_scale
                        fg = g_v * p_scale
                        fb = b_v * p_scale
                        fww = ww_v * p_scale
                        fcw = cw_v * p_scale
                        qr = 0 if fr <= 0.0 else (255 if fr >= 254.5 else int(fr + 0.5))
                        qg = 0 if fg <= 0.0 else (255 if fg >= 254.5 else int(fg + 0.5))
                        qb = 0 if fb <= 0.0 else (255 if fb >= 254.5 else int(fb + 0.5))
                        qww = 0 if fww <= 0.0 else (255 if fww >= 254.5 else int(fww + 0.5))
                        qcw = 0 if fcw <= 0.0 else (255 if fcw >= 254.5 else int(fcw + 0.5))
                        if min_lit > 0.5:
                            if max(fr, fg, fb, fww, fcw) < min_lit:
                                qr = qg = qb = qww = qcw = 0
                        elif min_lit < 0.5 and (qr | qg | qb | qww | qcw) == 0:
                            mx = max(fr, fg, fb, fww, fcw)
                            if mx > 1e-6 and (min_lit <= 0.0 or mx >= min_lit):
                                hm = mx * 0.5
                                if fr >= hm and fr > 1e-6:
                                    qr = 1
                                if fg >= hm and fg > 1e-6:
                                    qg = 1
                                if fb >= hm and fb > 1e-6:
                                    qb = 1
                                if fww >= hm and fww > 1e-6:
                                    qww = 1
                                if fcw >= hm and fcw > 1e-6:
                                    qcw = 1
                    _set_pixel(buf, off, bpp, qr, qg, qb, qww, qcw)
                elif bpp == 4:
                    sat_scale = 1.0 - 0.55 * white_kiss
                    r_v = rf * lvl * (0.35 if is_white_family else sat_scale)
                    g_v = gf * lvl * (0.25 if is_white_family else sat_scale)
                    b_v = bf * lvl * (0.20 if is_white_family else sat_scale)
                    w_out = lvl * (0.90 if is_white_family else white_kiss)
                    if has_wb:
                        r_v *= wb_r
                        g_v *= wb_g
                        b_v *= wb_b
                        w_out *= wb_ww
                    if enable_dither:
                        qr, er = qe(r_v, p_scale, er * diff_gain if diff_gain else er)
                        qg, eg = qe(g_v, p_scale, eg * diff_gain if diff_gain else eg)
                        qb, eb = qe(b_v, p_scale, eb * diff_gain if diff_gain else eb)
                        qw, eww = qe(w_out, p_scale, eww * diff_gain if diff_gain else eww)
                    else:
                        fr = r_v * p_scale
                        fg = g_v * p_scale
                        fb = b_v * p_scale
                        fw = w_out * p_scale
                        qr = 0 if fr <= 0.0 else (255 if fr >= 254.5 else int(fr + 0.5))
                        qg = 0 if fg <= 0.0 else (255 if fg >= 254.5 else int(fg + 0.5))
                        qb = 0 if fb <= 0.0 else (255 if fb >= 254.5 else int(fb + 0.5))
                        qw = 0 if fw <= 0.0 else (255 if fw >= 254.5 else int(fw + 0.5))
                        if min_lit > 0.5:
                            if max(fr, fg, fb, fw) < min_lit:
                                qr = qg = qb = qw = 0
                        elif min_lit < 0.5 and (qr | qg | qb | qw) == 0:
                            mx = max(fr, fg, fb, fw)
                            if mx > 1e-6 and (min_lit <= 0.0 or mx >= min_lit):
                                hm = mx * 0.5
                                if fr >= hm and fr > 1e-6:
                                    qr = 1
                                if fg >= hm and fg > 1e-6:
                                    qg = 1
                                if fb >= hm and fb > 1e-6:
                                    qb = 1
                                if fw >= hm and fw > 1e-6:
                                    qw = 1
                    _set_pixel(buf, off, bpp, qr, qg, qb, qw)
                else:
                    r_v = (rf * (1.0 - white_kiss) + white_kiss) * lvl
                    g_v = (gf * (1.0 - white_kiss) + white_kiss) * lvl
                    b_v = (bf * (1.0 - white_kiss) + white_kiss) * lvl
                    if has_wb:
                        r_v *= wb_r
                        g_v *= wb_g
                        b_v *= wb_b
                    if enable_dither:
                        qr, er = qe(r_v, p_scale, er * diff_gain if diff_gain else er)
                        qg, eg = qe(g_v, p_scale, eg * diff_gain if diff_gain else eg)
                        qb, eb = qe(b_v, p_scale, eb * diff_gain if diff_gain else eb)
                    else:
                        fr = r_v * p_scale
                        fg = g_v * p_scale
                        fb = b_v * p_scale
                        qr = 0 if fr <= 0.0 else (255 if fr >= 254.5 else int(fr + 0.5))
                        qg = 0 if fg <= 0.0 else (255 if fg >= 254.5 else int(fg + 0.5))
                        qb = 0 if fb <= 0.0 else (255 if fb >= 254.5 else int(fb + 0.5))
                        if min_lit > 0.5:
                            if max(fr, fg, fb) < min_lit:
                                qr = qg = qb = 0
                        elif min_lit < 0.5 and (qr | qg | qb) == 0:
                            mx = max(fr, fg, fb)
                            if mx > 1e-6 and (min_lit <= 0.0 or mx >= min_lit):
                                hm = mx * 0.5
                                if fr >= hm and fr > 1e-6:
                                    qr = 1
                                if fg >= hm and fg > 1e-6:
                                    qg = 1
                                if fb >= hm and fb > 1e-6:
                                    qb = 1
                    _set_pixel(buf, off, bpp, qr, qg, qb)

            cursor = start + n * bpp

        return bytes(buf)

    def render_hue_channels(
        self,
        hue_channels: List,
        fseq_start_channel: int,
        t_sec: float,
        cfg: ShimmerConfig,
        global_brightness: int = 255,
    ) -> List[tuple[int, float, float, float, float, float]]:
        """Render Philips Hue bulbs in full floating-point RGBCCT (0..255 float) for 16-bit precision."""
        n = len(hue_channels)
        if n <= 0:
            return []

        gb = max(0, min(255, int(global_brightness))) / 255.0
        intensity = max(0.05, min(1.0, float(cfg.intensity)))
        speed = max(0.1, min(12.0, float(cfg.speed)))
        sparkle = max(0.0, min(1.0, float(cfg.sparkle_density)))
        sharpness = max(0.5, min(10.0, float(cfg.sharpness)))
        spread = max(0.0, min(1.0, float(cfg.color_spread)))
        flow = max(0.0, min(1.0, float(cfg.wave_flow)))
        burst = max(0.0, min(1.0, float(cfg.strobe_burst)))

        _pal_name, stops, is_white_family, is_cool_ice = self._resolve_palette(cfg)

        burst_rate = min(120.0, 12.0 + 10.0 * speed)
        burst_pos = t_sec * burst_rate
        burst_tick = int(burst_pos)
        burst_env = math.sin((burst_pos - burst_tick) * math.pi) ** 1.4
        burst_hash = (((burst_tick * 1103515245 + 12345) >> 16) & 0xFF) / 255.0
        global_surge = burst_env if (burst > 0.05 and burst_hash < burst * 0.36) else 0.0
        burst_drop_amt = burst_env if ((burst > 0.45) and (burst_hash > 0.92 - 0.20 * burst)) else 0.0

        sin = math.sin
        tau = math.tau
        global_pixel_offset = max(0, (fseq_start_channel - 1) // 3)
        hashes = self._get_pixel_hashes(n + global_pixel_offset)
        t_drift = t_sec * (0.04 + 0.24 * speed * (0.25 + 0.75 * spread))
        t_tw = t_sec * (1.85 * speed)
        inv_n = 1.0 / max(1, n - 1)
        room_off = 0.15

        out: List[tuple[int, float, float, float, float, float]] = []
        for p, ch in enumerate(hue_channels):
            if not ch.power or ch.brightness <= 0 or gb <= 0.0:
                out.append((ch.channel_id, 0.0, 0.0, 0.0, 0.0, 0.0))
                continue

            p1, p2, p3, pspd, col_off = hashes[p + global_pixel_offset]
            u = p * inv_n

            w_ind = 0.5 + 0.28 * sin(t_sec * 1.65 * speed * pspd + p1) + 0.22 * sin(t_sec * 3.10 * speed * (1.3 - 0.3 * pspd) + p2)
            w_flow = 0.5 + 0.5 * sin((u * 2.2 + room_off) * tau - t_sec * 1.9 * speed)
            wave01 = max(0.0, min(1.0, w_ind * (1.0 - flow) + (w_ind * 0.45 + w_flow * 0.55) * flow))
            shaped = wave01 ** sharpness
            base_lvl = (1.0 - intensity) * 0.88 + intensity * shaped

            spark_val = 0.0
            if sparkle > 0.01:
                tw_s = 0.5 + 0.5 * sin(t_tw * (0.85 + 0.55 * pspd) + p3)
                tw_s2 = 0.5 + 0.5 * sin(t_tw * 1.73 * pspd + p1 * 1.7)
                tw_peak = (tw_s * tw_s2) ** (1.6 + 0.65 * sharpness)
                thresh = 0.58 - 0.52 * sparkle
                if tw_peak > thresh:
                    su = min(1.0, (tw_peak - thresh) / max(0.08, 1.0 - thresh))
                    s_env = su * su * su * (su * (su * 6.0 - 15.0) + 10.0)
                    spark_val = min(1.0, s_env * (0.55 + 0.55 * sparkle))

            burst_white = 0.0
            if burst > 0.01:
                if burst_drop_amt > 0.0 and (((p + burst_tick) & 3) != 0):
                    base_lvl *= (1.0 - 0.82 * burst * burst_drop_amt)
                elif global_surge > 0.0 and ((((p >> 1) + burst_tick) & 3) == (burst_tick & 3)):
                    burst_white = 0.85 * burst * global_surge
                    base_lvl = min(1.0, base_lvl + 0.75 * burst * global_surge)

            lvl = min(1.0, base_lvl + spark_val * 0.95)
            if lvl <= 0.0005:
                out.append((ch.channel_id, 0.0, 0.0, 0.0, 0.0, 0.0))
                continue

            pal_u = t_drift + spread * (col_off * 0.65 + u * 0.85 + room_off + (0.25 * spark_val if spread > 0.5 else 0.0))
            rf, gf, bf = _sample_shimmer_palette(stops, pal_u)
            white_kiss = min(1.0, spark_val * (0.45 + 0.35 * (1.0 - spread * 0.5)) + burst_white)

            if is_white_family:
                if is_cool_ice:
                    ww_v = lvl * (0.35 + 0.30 * white_kiss)
                    cw_v = lvl * min(1.0, 0.85 + 0.35 * white_kiss)
                    r_v = rf * lvl * 0.15
                    g_v = gf * lvl * (0.35 * spread + 0.20)
                    b_v = bf * lvl * (0.55 * spread + 0.25)
                else:
                    ww_v = lvl * min(1.0, 0.92 + 0.20 * white_kiss)
                    cw_v = lvl * (0.18 + 0.72 * white_kiss)
                    r_v = rf * lvl * (0.28 * spread + 0.14)
                    g_v = gf * lvl * (0.12 * spread + 0.05)
                    b_v = 0.0
            else:
                sat_scale = 1.0 - 0.55 * white_kiss
                r_v = rf * lvl * sat_scale
                g_v = gf * lvl * sat_scale
                b_v = bf * lvl * sat_scale
                ww_v = lvl * white_kiss * 0.85
                cw_v = lvl * white_kiss * 1.00

            # Normalize additive optical channels (max(R,G,B) + WW + CW) to <= lvl so
            # rgbcct_to_hue_xy_bri() never clips gentle shimmers flat at brightness=1.0!
            add_sum = max(r_v, g_v, b_v) + ww_v + cw_v
            if add_sum > lvl and add_sum > 1e-6:
                norm = lvl / add_sum
                r_v *= norm
                g_v *= norm
                b_v *= norm
                ww_v *= norm
                cw_v *= norm

            scale = gb * (ch.brightness / 255.0) * 255.0
            out.append((ch.channel_id, r_v * scale, g_v * scale, b_v * scale, ww_v * scale, cw_v * scale))

        return out


def render_solid_controller(
    controller: ControllerConfig,
    rgb: List[int],
    brightness: Optional[int] = None,
    gamma: float = 1.0,
    frame_idx: Optional[int] = None,
    eff_fps: float = 200.0,
    strip_scales: Optional[List[Tuple[Optional[float], Optional[List[float]]]]] = None,
    min_lit: float = MIN_LIT_PWM,
    t_sec: float = 0.0,
    blink: Optional[BlinkConfig] = None,
    state_key: str = "",
) -> bytes:
    total_ch = controller.total_channels()
    if total_ch <= 0:
        return b""
    r = max(0, min(255, rgb[0] if len(rgb) > 0 else 255))
    g = max(0, min(255, rgb[1] if len(rgb) > 1 else 190))
    b = max(0, min(255, rgb[2] if len(rgb) > 2 else 100))
    w_auto = min(r, g, b)
    blink_on = bool(blink is not None and blink.enabled)
    skey_base = state_key or controller.id

    buf = bytearray(total_ch)
    if frame_idx is not None:
        # Single-stage float gamma + global/strip/zone scaling + chroma-locked 2-phase temporal dither
        bri_f = max(0.0, min(255.0, float(255 if brightness is None else brightness))) / 255.0
        gam = float(gamma)
        rf = (r / 255.0) ** gam if gam > 1.01 else (r / 255.0)
        gf = (g / 255.0) ** gam if gam > 1.01 else (g / 255.0)
        bf = (b / 255.0) ** gam if gam > 1.01 else (b / 255.0)
        wf = min(rf, gf, bf)
        base_scale = bri_f * 255.0
        fidx = int(frame_idx)
        dither_on = float(eff_fps) >= DITHER_MIN_FPS
        thresh_1 = get_dither_threshold(fidx, eff_fps)
        thresh_4 = get_wash_dither_thresholds(fidx, eff_fps)
        cursor = 0
        for si, strip in enumerate(controller.strips):
            if not strip.enabled or strip.count <= 0:
                continue
            bpp = strip.ddp_channels_per_led()
            start = strip.start_channel if strip.start_channel >= 0 else cursor
            if start < total_ch:
                n_pix = min(strip.count, (total_ch - start) // bpp)
                use_rgb_only = strip.use_rgb_only()
                if bpp >= 5:
                    ch_base = (rf, gf, bf, 0.0, 0.0) if use_rgb_only else (rf - wf, gf - wf, bf - wf, wf, wf * 0.65)
                elif bpp == 4:
                    ch_base = (rf - wf, gf - wf, bf - wf, wf)
                else:
                    ch_base = (rf, gf, bf)
                if not strip.is_white_balance_identity():
                    wb = strip.white_balance_factors()
                    ch_base = tuple(c * f for c, f in zip(ch_base, wb))
                uni_s, px_s = (
                    strip_scales[si]
                    if (strip_scales is not None and si < len(strip_scales))
                    else (1.0, None)
                )
                use_wash4 = dither_on and n_pix >= 8
                white_ch_start = 99 if use_rgb_only else (3 if bpp >= 4 else 99)
                blink_lum = (
                    STATEFUL_BLINK.step(
                        f"{skey_base}:solid:s{si}",
                        n_pix,
                        t_sec,
                        off_chance=blink.off_chance,
                        on_chance=blink.on_chance,
                        on_speed=blink.on_speed,
                        off_speed=blink.off_speed,
                    )
                    if blink_on and blink is not None
                    else None
                )
                if px_s is None and blink_lum is None:
                    sc = base_scale * (1.0 if uni_s is None else uni_s)
                    if sc > 0.0:
                        if use_wash4:
                            tile = bytearray(4 * bpp)
                            scaled_vals = tuple(c * sc for c in ch_base)
                            for p_i in range(4):
                                poff = p_i * bpp
                                qpix = quantize_pixel_u8(
                                    scaled_vals,
                                    thresh_4[p_i],
                                    white_ch_start=white_ch_start,
                                    dither_on=True,
                                    min_lit=min_lit,
                                )
                                tile[poff : poff + len(qpix)] = bytes(qpix)
                            tile_b = bytes(tile)
                            full_reps = n_pix // 4
                            rem_pix = n_pix & 3
                            span_full = full_reps * 4 * bpp
                            buf[start : start + span_full] = tile_b * full_reps
                            if rem_pix > 0:
                                buf[start + span_full : start + n_pix * bpp] = tile_b[: rem_pix * bpp]
                        else:
                            pix = bytes(
                                quantize_pixel_u8(
                                    tuple(c * sc for c in ch_base),
                                    thresh_1,
                                    white_ch_start=white_ch_start,
                                    dither_on=dither_on,
                                    min_lit=min_lit,
                                )
                            )
                            buf[start : start + n_pix * bpp] = pix * n_pix
                else:
                    uni_f = 1.0 if uni_s is None else uni_s
                    for p in range(n_pix):
                        ps = px_s[p] if px_s is not None else uni_f
                        if blink_lum is not None:
                            bl = float(blink_lum[p])
                            if bl <= 1e-6:
                                continue
                            if gam > 1.01:
                                bl = bl ** gam
                            ps *= bl
                        sc = base_scale * ps
                        if sc <= 0.0:
                            continue
                        t_p = thresh_4[p & 3] if use_wash4 else thresh_1
                        poff = start + p * bpp
                        qpix = quantize_pixel_u8(
                            tuple(c * sc for c in ch_base),
                            t_p,
                            white_ch_start=white_ch_start,
                            dither_on=dither_on,
                            min_lit=min_lit,
                        )
                        buf[poff : poff + len(qpix)] = bytes(qpix)
            cursor = start + strip.count * bpp
        return bytes(buf)

    cursor = 0
    for si, strip in enumerate(controller.strips):
        if not strip.enabled or strip.count <= 0:
            continue
        bpp = strip.ddp_channels_per_led()
        start = strip.start_channel if strip.start_channel >= 0 else cursor
        n_pix = min(strip.count, max(0, (total_ch - start) // bpp))
        blink_lum = (
            STATEFUL_BLINK.step(
                f"{skey_base}:solid:s{si}",
                n_pix,
                t_sec,
                off_chance=blink.off_chance,
                on_chance=blink.on_chance,
                on_speed=blink.on_speed,
                off_speed=blink.off_speed,
            )
            if blink_on and blink is not None and n_pix > 0
            else None
        )
        for p in range(n_pix):
            off = start + p * bpp
            if off + bpp > total_ch:
                break
            bl = float(blink_lum[p]) if blink_lum is not None else 1.0
            if bl <= 1e-6:
                continue
            rp = int(round(r * bl)) if blink_lum is not None else r
            gp = int(round(g * bl)) if blink_lum is not None else g
            bp = int(round(b * bl)) if blink_lum is not None else b
            wp = min(rp, gp, bp) if blink_lum is not None else w_auto
            if bpp >= 5 and not strip.use_rgb_only():
                # Extract neutral white into WW/CW on RGBCCT strips
                buf[off]     = rp - wp
                buf[off + 1] = gp - wp
                buf[off + 2] = bp - wp
                buf[off + 3] = wp
                buf[off + 4] = round_pwm_u8(wp * 0.65, min_lit=min_lit)
            elif bpp >= 5:
                buf[off]     = rp
                buf[off + 1] = gp
                buf[off + 2] = bp
                buf[off + 3] = 0
                buf[off + 4] = 0
            elif bpp == 4:
                buf[off]     = rp - wp
                buf[off + 1] = gp - wp
                buf[off + 2] = bp - wp
                buf[off + 3] = wp
            else:
                buf[off]     = rp
                buf[off + 1] = gp
                buf[off + 2] = bp
        cursor = start + strip.count * bpp
    return bytes(buf)


def render_rainbow_controller(
    controller: ControllerConfig,
    t_sec: float,
    brightness: int = 255,
    gamma: float = 1.0,
    frame_idx: Optional[int] = None,
    eff_fps: float = 200.0,
    strip_scales: Optional[List[Tuple[Optional[float], Optional[List[float]]]]] = None,
    min_lit: float = MIN_LIT_PWM,
) -> bytes:
    """Smooth high-FPS rainbow pattern with float gamma & chroma-locked temporal dithering."""
    total_ch = controller.total_channels()
    if total_ch <= 0:
        return b""

    buf = bytearray(total_ch)
    bri = max(0.0, min(255.0, float(brightness)))
    gam = float(gamma)
    dither_on = bool(frame_idx is not None and float(eff_fps) >= DITHER_MIN_FPS)
    thresh = get_dither_threshold(int(frame_idx), eff_fps) if dither_on else 0.5
    cursor = 0
    for si, strip in enumerate(controller.strips):
        if not strip.enabled or strip.count <= 0:
            continue
        bpp = strip.ddp_channels_per_led()
        start = strip.start_channel if strip.start_channel >= 0 else cursor
        denom = max(1, strip.count)
        uni_s, px_s = (
            strip_scales[si]
            if (strip_scales is not None and si < len(strip_scales))
            else (1.0, None)
        )
        uni_bri = bri * (1.0 if uni_s is None else uni_s)
        has_wb = not strip.is_white_balance_identity()
        wb_r, wb_g, wb_b, _, _ = _wb_factors_5(strip) if has_wb else (1.0, 1.0, 1.0, 1.0, 1.0)
        for p in range(strip.count):
            off = start + p * bpp
            if off + bpp > total_ch:
                break
            p_bri = (bri * px_s[p]) if px_s is not None else uni_bri
            if p_bri <= 0.0:
                continue
            hue = (p / denom + t_sec * 0.18) % 1.0
            rf, gf, bf = colorsys.hsv_to_rgb(hue, 1.0, 1.0)
            if gam > 1.01:
                rf = rf ** gam
                gf = gf ** gam
                bf = bf ** gam
            fr = rf * p_bri * wb_r
            fg = gf * p_bri * wb_g
            fb = bf * p_bri * wb_b
            qr = 0 if fr <= 0.0 else (255 if fr >= 255.0 else min(255, int(fr + thresh)))
            qg = 0 if fg <= 0.0 else (255 if fg >= 255.0 else min(255, int(fg + thresh)))
            qb = 0 if fb <= 0.0 else (255 if fb >= 255.0 else min(255, int(fb + thresh)))
            if not dither_on:
                if min_lit > 0.5:
                    if max(fr, fg, fb) < min_lit:
                        qr = qg = qb = 0
                elif min_lit < 0.5 and (qr | qg | qb) == 0:
                    mx = max(fr, fg, fb)
                    if mx > 1e-6 and (min_lit <= 0.0 or mx >= min_lit):
                        hm = mx * 0.5
                        if fr >= hm and fr > 1e-6:
                            qr = 1
                        if fg >= hm and fg > 1e-6:
                            qg = 1
                        if fb >= hm and fb > 1e-6:
                            qb = 1
            buf[off] = qr
            buf[off + 1] = qg
            buf[off + 2] = qb
            if bpp >= 4:
                buf[off + 3] = 0
            if bpp >= 5:
                buf[off + 4] = 0
        cursor = start + strip.count * bpp
    return bytes(buf)


def _set_pixel(
    buf: bytearray, off: int, bpp: int, r: int, g: int, b: int, ww: int = 0, cw: int = 0
) -> None:
    buf[off] = r
    buf[off + 1] = g
    buf[off + 2] = b
    if bpp >= 4:
        buf[off + 3] = ww
    if bpp >= 5:
        buf[off + 4] = cw


_INV_GAMMA_CACHE: Dict[float, List[int]] = {}


def _get_inv_gamma_lut(gamma: float) -> List[int]:
    """1024-step linear-light -> gamma-encoded byte LUT so ddp_streamer's gamma^2.2
    produces constant-energy linear brightness across sub-pixel transitions."""
    g = round(max(1.0, min(3.0, float(gamma))), 2)
    lut = _INV_GAMMA_CACHE.get(g)
    if lut is not None:
        return lut
    inv_g = 1.0 / g
    lut = [min(255, int(round(((i / 1023.0) ** inv_g) * 255.0))) for i in range(1024)]
    _INV_GAMMA_CACHE[g] = lut
    return lut


def _encode_linear(val: float, lut: List[int]) -> int:
    if val <= 0.0:
        return 0
    if val >= 1.0:
        return 255
    return lut[int(val * 1023.0 + 0.5)]


def render_fast_chase_controller(
    controller: ControllerConfig,
    t_sec: float,
    speed: float = 1.0,
    gamma: float = 2.2,
    target_fps: float = 0.0,
    brightness: int = 255,
    frame_idx: int = 0,
    wire_ready: bool = False,
    eff_fps: float = 200.0,
    strip_scales: Optional[List[Tuple[Optional[float], Optional[List[float]]]]] = None,
    min_lit: float = MIN_LIT_PWM,
) -> bytes:
    """Silky zero-cliff linear-light Gaussian sub-pixel comet chase synchronized across controllers.

    - Eliminates hard leading-edge (`0 -> 7`) and tail (`4 -> 0`) truncation cliffs by tapering
      smoothly to exact `0.000` across a wide 4.5-px leading Gaussian and 26-px exponential tail.
    - When `wire_ready=True` (ambient live engine), applies global + strip/zone brightness in
      linear float space and quantizes ONCE with chroma-locked 2-phase temporal dithering (68-100 Hz,
      zero chromatic speckle, zero spatial gaps, zero double-quantization).
    - When `target_fps > 0`, quantizes the chase clock strictly to `target_fps` Hz.
    """
    total_ch = controller.total_channels()
    if total_ch <= 0:
        return b""

    if target_fps > 0.0:
        # +1e-3 frame guard avoids +-0.5 us grid rounding from straddling a bucket edge
        t_sec = math.floor(t_sec * target_fps + 1e-3) / target_fps

    buf = bytearray(total_ch)
    spd = max(0.25, min(3.0, float(speed)))
    pixels_per_sec = 72.0 * spd
    exp = math.exp
    base_scale255 = max(0.0, min(255.0, float(brightness)))
    dither_on = float(eff_fps) >= DITHER_MIN_FPS
    thresh = get_dither_threshold(int(frame_idx), eff_fps)
    lut = None if wire_ready else _get_inv_gamma_lut(gamma)

    cursor = 0
    for si, strip in enumerate(controller.strips):
        if not strip.enabled or strip.count <= 0:
            continue
        bpp = strip.ddp_channels_per_led()
        start = strip.start_channel if strip.start_channel >= 0 else cursor
        n = strip.count
        uni_s, px_s = (
            strip_scales[si]
            if (strip_scales is not None and si < len(strip_scales))
            else (1.0, None)
        )
        uni_scale255 = base_scale255 * (1.0 if uni_s is None else uni_s)
        if wire_ready and px_s is None and uni_scale255 <= 0.0:
            cursor = start + n * bpp
            continue
        has_wb = wire_ready and (not strip.is_white_balance_identity())
        wb_r, wb_g, wb_b, wb_ww, wb_cw = _wb_factors_5(strip) if has_wb else (1.0, 1.0, 1.0, 1.0, 1.0)

        # Wide zero-cliff windows (capped cleanly for very short strips like 10-LED Periodic Table)
        front_width = min(4.5, max(2.2, n * 0.30))
        front_floor = exp(-0.5 * (front_width / 0.95) ** 2)
        front_norm = 1.0 / max(1e-6, 1.0 - front_floor)

        tail_len = min(26.0, max(5.0, n - front_width - 0.5))
        tail_floor = exp(-tail_len / 3.4)
        tail_norm = 1.0 / max(1e-6, 1.0 - tail_floor)

        comet_count = 2 if n >= 100 else 1
        head_base = (t_sec * pixels_per_sec) % n

        for px in range(n):
            off = start + px * bpp
            if off + bpp > total_ch:
                break

            scale255 = (base_scale255 * px_s[px]) if px_s is not None else uni_scale255
            if wire_ready and scale255 <= 0.0:
                continue

            r_lin = 0.0
            g_lin = 0.0
            b_lin = 0.0
            ww_lin = 0.0
            cw_lin = 0.0

            for c in range(comet_count):
                head = (head_base + (c * n / comet_count)) % n
                # Signed wrapped distance behind comet peak:
                # dist in (-front_width, 0]: zero-cliff Gaussian leading edge ahead of peak
                # dist in (0, tail_len): zero-cliff smooth exponential tail behind peak
                dist = (head - px) % n
                if dist > n - front_width:
                    dist -= n

                if -front_width < dist <= 0.0:
                    alpha = (exp(-0.5 * (dist / 0.95) ** 2) - front_floor) * front_norm
                    if alpha > 0.0:
                        if bpp >= 5 and not strip.use_rgb_only():
                            r_lin += 0.25 * alpha
                            g_lin += 0.65 * alpha
                            b_lin += 1.00 * alpha
                            ww_lin += 0.55 * alpha
                            cw_lin += 1.00 * alpha
                        elif bpp == 4:
                            r_lin += 0.25 * alpha
                            g_lin += 0.65 * alpha
                            b_lin += 1.00 * alpha
                            ww_lin += 1.00 * alpha
                        else:
                            r_lin += 1.00 * alpha
                            g_lin += 1.00 * alpha
                            b_lin += 1.00 * alpha
                elif 0.0 < dist < tail_len:
                    env = (exp(-dist / 3.4) - tail_floor) * tail_norm
                    if env > 0.0:
                        core = exp(-dist / 1.1)
                        red_mix = min(1.0, max(0.0, (dist - 2.2) / 4.2))
                        cyan_mix = max(0.0, (1.0 - core) * (1.0 - red_mix))

                        if bpp >= 5 and not strip.use_rgb_only():
                            r_lin += env * (0.25 * core + 1.00 * red_mix)
                            g_lin += env * (0.65 * core + 0.85 * cyan_mix)
                            b_lin += env * (1.00 * core + 1.00 * cyan_mix)
                            ww_lin += env * 0.55 * core
                            cw_lin += env * 1.00 * core
                        elif bpp == 4:
                            r_lin += env * (0.25 * core + 1.00 * red_mix)
                            g_lin += env * (0.65 * core + 0.85 * cyan_mix)
                            b_lin += env * (1.00 * core + 1.00 * cyan_mix)
                            ww_lin += env * 1.00 * core
                        else:
                            r_lin += env * (1.00 * core + 1.00 * red_mix)
                            g_lin += env * (1.00 * core + 0.85 * cyan_mix)
                            b_lin += env * (1.00 * core + 1.00 * cyan_mix)

            if r_lin > 1e-6 or g_lin > 1e-6 or b_lin > 1e-6 or ww_lin > 1e-6 or cw_lin > 1e-6:
                if wire_ready:
                    # Single chroma-locked threshold across ALL channels of this pixel
                    fr = r_lin * scale255 * wb_r
                    fg = g_lin * scale255 * wb_g
                    fb = b_lin * scale255 * wb_b
                    qr = 0 if fr <= 0.0 else (255 if fr >= 255.0 else min(255, int(fr + thresh)))
                    qg = 0 if fg <= 0.0 else (255 if fg >= 255.0 else min(255, int(fg + thresh)))
                    qb = 0 if fb <= 0.0 else (255 if fb >= 255.0 else min(255, int(fb + thresh)))
                    if bpp >= 5 and not strip.use_rgb_only():
                        fww = ww_lin * scale255 * wb_ww
                        fcw = cw_lin * scale255 * wb_cw
                        qww = 0 if fww <= 0.0 else (255 if fww >= 255.0 else min(255, int(fww + thresh)))
                        qcw = 0 if fcw <= 0.0 else (255 if fcw >= 255.0 else min(255, int(fcw + thresh)))
                        if not dither_on:
                            if min_lit > 0.5:
                                if max(fr, fg, fb, fww, fcw) < min_lit:
                                    qr = qg = qb = qww = qcw = 0
                            elif min_lit < 0.5 and (qr | qg | qb | qww | qcw) == 0:
                                mx = max(fr, fg, fb, fww, fcw)
                                if mx > 1e-6 and (min_lit <= 0.0 or mx >= min_lit):
                                    hm = mx * 0.5
                                    if fr >= hm and fr > 1e-6:
                                        qr = 1
                                    if fg >= hm and fg > 1e-6:
                                        qg = 1
                                    if fb >= hm and fb > 1e-6:
                                        qb = 1
                                    if fww >= hm and fww > 1e-6:
                                        qww = 1
                                    if fcw >= hm and fcw > 1e-6:
                                        qcw = 1
                        _set_pixel(buf, off, bpp, qr, qg, qb, qww, qcw)
                    elif bpp == 4:
                        fww = ww_lin * scale255 * wb_ww
                        qww = 0 if fww <= 0.0 else (255 if fww >= 255.0 else min(255, int(fww + thresh)))
                        if not dither_on:
                            if min_lit > 0.5:
                                if max(fr, fg, fb, fww) < min_lit:
                                    qr = qg = qb = qww = 0
                            elif min_lit < 0.5 and (qr | qg | qb | qww) == 0:
                                mx = max(fr, fg, fb, fww)
                                if mx > 1e-6 and (min_lit <= 0.0 or mx >= min_lit):
                                    hm = mx * 0.5
                                    if fr >= hm and fr > 1e-6:
                                        qr = 1
                                    if fg >= hm and fg > 1e-6:
                                        qg = 1
                                    if fb >= hm and fb > 1e-6:
                                        qb = 1
                                    if fww >= hm and fww > 1e-6:
                                        qww = 1
                        _set_pixel(buf, off, bpp, qr, qg, qb, qww)
                    else:
                        if not dither_on:
                            if min_lit > 0.5:
                                if max(fr, fg, fb) < min_lit:
                                    qr = qg = qb = 0
                            elif min_lit < 0.5 and (qr | qg | qb) == 0:
                                mx = max(fr, fg, fb)
                                if mx > 1e-6 and (min_lit <= 0.0 or mx >= min_lit):
                                    hm = mx * 0.5
                                    if fr >= hm and fr > 1e-6:
                                        qr = 1
                                    if fg >= hm and fg > 1e-6:
                                        qg = 1
                                    if fb >= hm and fb > 1e-6:
                                        qb = 1
                        _set_pixel(buf, off, bpp, qr, qg, qb)
                else:
                    assert lut is not None
                    _set_pixel(
                        buf,
                        off,
                        bpp,
                        _encode_linear(r_lin, lut),
                        _encode_linear(g_lin, lut),
                        _encode_linear(b_lin, lut),
                        _encode_linear(ww_lin, lut),
                        _encode_linear(cw_lin, lut),
                    )

        cursor = start + n * bpp
    return bytes(buf)


def render_sync_strobe_controller(
    controller: ControllerConfig, t_sec: float, speed: float = 1.0
) -> bytes:
    """High-contrast synchronized strobe across all controllers for latency inspection.

    Fires crisp 50 ms pulses at 4 Hz (scaled by speed), cycling White -> Cyan -> Red
    so inter-controller sync alignment is crystal clear even in slow-motion video.
    """
    total_ch = controller.total_channels()
    if total_ch <= 0:
        return b""

    buf = bytearray(total_ch)
    spd = max(0.25, min(3.0, float(speed)))
    hz = 4.0 * spd
    period = 1.0 / hz
    cycle_idx = int(t_sec / period)
    phase_sec = t_sec - (cycle_idx * period)

    # Sharp 45 ms flash pulse (1-2 frames at 40 FPS)
    pulse_sec = min(0.045, period * 0.25)
    if phase_sec > pulse_sec:
        return bytes(buf)  # Crisp black between strobes

    color_slot = cycle_idx % 4
    cursor = 0
    for strip in controller.strips:
        if not strip.enabled or strip.count <= 0:
            continue
        bpp = strip.ddp_channels_per_led()
        start = strip.start_channel if strip.start_channel >= 0 else cursor
        for p in range(strip.count):
            off = start + p * bpp
            if off + bpp > total_ch:
                break
            if color_slot in (0, 2):
                # Crisp full white flash
                if bpp >= 5 and not strip.use_rgb_only():
                    _set_pixel(buf, off, bpp, 0, 0, 0, 220, 255)
                elif bpp == 4:
                    _set_pixel(buf, off, bpp, 0, 0, 0, 255)
                else:
                    _set_pixel(buf, off, bpp, 255, 255, 255)
            elif color_slot == 1:
                _set_pixel(buf, off, bpp, 0, 220, 255)  # Electric cyan
            else:
                _set_pixel(buf, off, bpp, 255, 35, 45)  # Neon coral-red
        cursor = start + strip.count * bpp
    return bytes(buf)


def render_chase_strobe_controller(
    controller: ControllerConfig,
    t_sec: float,
    speed: float = 1.0,
    gamma: float = 2.2,
    target_fps: float = 0.0,
    brightness: int = 255,
    frame_idx: int = 0,
    wire_ready: bool = False,
    eff_fps: float = 200.0,
    strip_scales: Optional[List[Tuple[Optional[float], Optional[List[float]]]]] = None,
    min_lit: float = MIN_LIT_PWM,
) -> bytes:
    """Combined latency test: silky zero-cliff comet chase + crisp 1-frame sync flash on every beat."""
    spd = max(0.25, min(3.0, float(speed)))
    if target_fps > 0.0:
        t_sec = math.floor(t_sec * target_fps + 1e-3) / target_fps
    beat_period = 1.0 / spd
    beat_phase = (t_sec + 1e-6) % beat_period
    if target_fps > 0.0 and (1.0 / target_fps) >= 0.028:
        # Low FPS (<= 35 Hz): fire for exactly 1 quantized frame on every beat
        is_flash = math.floor(t_sec * spd + 1e-6) != math.floor((t_sec - 1.0 / target_fps) * spd + 1e-6)
    else:
        is_flash = beat_phase < 0.028
    if is_flash:
        # Crisp 1-frame synchronized full-strip white flash on exact beat boundary
        total_ch = controller.total_channels()
        if total_ch <= 0:
            return b""
        buf = bytearray(total_ch)
        base_bri = max(0.0, min(255.0, float(brightness))) if wire_ready else 255.0
        cursor = 0
        for si, strip in enumerate(controller.strips):
            if not strip.enabled or strip.count <= 0:
                continue
            bpp = strip.ddp_channels_per_led()
            start = strip.start_channel if strip.start_channel >= 0 else cursor
            uni_s, px_s = (
                strip_scales[si]
                if (strip_scales is not None and si < len(strip_scales))
                else (1.0, None)
            )
            uni_bri = base_bri * (1.0 if uni_s is None else uni_s)
            has_wb = wire_ready and (not strip.is_white_balance_identity())
            wb = _wb_factors_5(strip) if has_wb else (1.0, 1.0, 1.0, 1.0, 1.0)
            for p in range(strip.count):
                off = start + p * bpp
                if off + bpp > total_ch:
                    break
                bri_f = (base_bri * px_s[p]) if px_s is not None else uni_bri
                if bri_f <= 1e-6 or (min_lit > 0.0 and bri_f < min_lit):
                    continue
                if bpp >= 5 and not strip.use_rgb_only():
                    qww = round_pwm_u8(bri_f * (200.0 / 255.0) * wb[3], min_lit=min_lit)
                    qcw = round_pwm_u8(bri_f * wb[4], min_lit=min_lit)
                    _set_pixel(buf, off, bpp, 0, 0, 0, qww, qcw)
                elif bpp == 4:
                    _set_pixel(buf, off, bpp, 0, 0, 0, round_pwm_u8(bri_f * wb[3], min_lit=min_lit))
                else:
                    _set_pixel(
                        buf,
                        off,
                        bpp,
                        round_pwm_u8(bri_f * wb[0], min_lit=min_lit),
                        round_pwm_u8(bri_f * wb[1], min_lit=min_lit),
                        round_pwm_u8(bri_f * wb[2], min_lit=min_lit),
                    )
            cursor = start + strip.count * bpp
        return bytes(buf)

    return render_fast_chase_controller(
        controller,
        t_sec,
        speed=spd,
        gamma=gamma,
        target_fps=target_fps,
        brightness=brightness,
        frame_idx=frame_idx,
        wire_ready=wire_ready,
        eff_fps=eff_fps,
        strip_scales=strip_scales,
        min_lit=min_lit,
    )


# High-contrast zone palette matching the UI coverage bar colors
PREVIEW_ZONE_PALETTE = [
    (0, 220, 255),    # Cyan
    (255, 64, 200),   # Magenta
    (255, 190, 30),   # Amber
    (80, 255, 90),    # Lime
    (90, 130, 255),   # Blue
    (255, 95, 70),    # Coral
    (185, 100, 255),  # Violet
    (40, 245, 195),   # Teal
]


def render_strip_preview_controller(
    controller: ControllerConfig,
    strips_override: Optional[List] = None,
    highlight_strip: int = -1,
    highlight_zone: int = -1,
    t_sec: float = 0.0,
) -> bytes:
    """Render a live visual calibration frame for editing GPIOs and logical strips.

    - When ``highlight_strip >= 0``: lights ONLY that GPIO (or ``highlight_zone`` inside it)
      with a pulsing bright GREEN start pixel, CYAN body, and bright RED end pixel, leaving
      everything else on the node black so exact boundaries are effortless to dial in.
    - When ``highlight_strip < 0``: color-codes every strip/zone simultaneously using
      ``PREVIEW_ZONE_PALETTE`` with white end-caps and black uncovered pixels.
    """
    total_ch = controller.total_channels()
    if total_ch <= 0:
        return b""

    buf = bytearray(total_ch)
    # Gentle pulse for start/end marker pixels so boundaries stand out clearly
    marker_scale = 0.72 + 0.28 * (0.5 + 0.5 * math.sin(t_sec * 8.0))
    m_hi = int(round(255 * marker_scale))

    draft_strips = strips_override if strips_override is not None else controller.strips
    shared = controller.shared_pins()
    cursor = 0
    color_idx = 0

    for si, phys_strip in enumerate(controller.strips):
        if not phys_strip.enabled or phys_strip.count <= 0:
            continue
        bpp = phys_strip.ddp_channels_per_led()
        start = phys_strip.start_channel if phys_strip.start_channel >= 0 else cursor
        n = phys_strip.count
        draft_s = draft_strips[si] if si < len(draft_strips) else phys_strip
        zones = getattr(draft_s, "zones", None) or []
        strip_rev = bool(getattr(draft_s, "reversed", False)) and (phys_strip.pin in shared)

        use_w_ww = bpp >= 4 and not phys_strip.use_rgb_only()
        use_w_cw = bpp >= 5 and not phys_strip.use_rgb_only()

        def write_px(px_idx: int, r: int, g: int, b: int, ww: int = 0, cw: int = 0) -> None:
            if px_idx < 0 or px_idx >= n:
                return
            real_px = (n - 1 - px_idx) if strip_rev else px_idx
            off = start + real_px * bpp
            if off + bpp <= total_ch:
                _set_pixel(buf, off, bpp, r, g, b, ww if use_w_ww else 0, cw if use_w_cw else 0)

        def paint_focused_range(z_start: int, z_stop: int, reversed_flag: bool) -> None:
            zs = max(0, min(n, z_start))
            ze = max(zs, min(n, z_stop))
            if ze <= zs:
                return
            if ze - zs == 1:
                write_px(zs, m_hi, m_hi, m_hi, m_hi if bpp >= 4 else 0, m_hi if bpp >= 5 else 0)
                return
            first_px = (ze - 1) if reversed_flag else zs
            last_px = zs if reversed_flag else (ze - 1)
            for px in range(zs, ze):
                if px == first_px:
                    write_px(px, 0, m_hi, 0)         # Start pixel = bright GREEN
                elif px == last_px:
                    write_px(px, m_hi, 0, 0)         # Stop pixel = bright RED
                else:
                    # Bright cyan-white body (uses subtle white diode on RGBW/RGBCCT too)
                    write_px(px, 40, 215, 255, 35 if bpp >= 4 else 0, 50 if bpp >= 5 else 0)

        if highlight_strip >= 0:
            if si == highlight_strip:
                if highlight_zone >= 0 and highlight_zone < len(zones):
                    z = zones[highlight_zone]
                    paint_focused_range(z.start_led, z.stop_led, bool(z.reversed))
                else:
                    paint_focused_range(0, n, bool(getattr(draft_s, "reversed", False)))
        else:
            # Color-code every strip/zone simultaneously
            if not zones:
                cr, cg, cb = PREVIEW_ZONE_PALETTE[color_idx % len(PREVIEW_ZONE_PALETTE)]
                color_idx += 1
                for px in range(n):
                    if px == 0 or px == n - 1:
                        write_px(px, m_hi, m_hi, m_hi, 80 if bpp >= 4 else 0, 80 if bpp >= 5 else 0)
                    else:
                        write_px(px, cr, cg, cb)
            else:
                for z in zones:
                    cr, cg, cb = PREVIEW_ZONE_PALETTE[color_idx % len(PREVIEW_ZONE_PALETTE)]
                    color_idx += 1
                    zs = max(0, min(n, z.start_led))
                    ze = max(zs, min(n, z.stop_led))
                    for px in range(zs, ze):
                        if px == zs or px == ze - 1:
                            write_px(px, m_hi, m_hi, m_hi, 80 if bpp >= 4 else 0, 80 if bpp >= 5 else 0)
                        else:
                            write_px(px, cr, cg, cb)

        cursor = start + n * bpp

    return bytes(buf)


# ---------------------------------------------------------------------------
# Built-in Palettes, Gradients & Color FX (Gradient / Palette / Breathe /
# Twinkle / Meteor / Fire / Marquee) — native float-precision, 200+ Hz ready
# ---------------------------------------------------------------------------

BUILTIN_PALETTES: Dict[str, Tuple[str, List[Tuple[float, Tuple[int, int, int]]]]] = {
    "sunset": ("Sunset Glow", [(0.0, (255, 59, 31)), (0.5, (255, 140, 43)), (1.0, (255, 209, 102))]),
    "vintage_90s_mini": ("90s Mini Lights", [(0.0, (255, 68, 51)), (0.2, (255, 155, 38)), (0.4, (42, 232, 120)), (0.6, (41, 182, 255)), (0.8, (255, 45, 139)), (1.0, (255, 68, 51))]),
    "aurora": ("Northern Aurora", [(0.0, (0, 245, 160)), (0.35, (0, 217, 245)), (0.72, (123, 44, 191)), (1.0, (36, 0, 70))]),
    "ocean": ("Deep Ocean", [(0.0, (3, 4, 94)), (0.35, (0, 119, 182)), (0.7, (0, 180, 216)), (1.0, (144, 224, 239))]),
    "cyberpunk": ("Cyberpunk", [(0.0, (255, 0, 127)), (0.5, (123, 44, 191)), (1.0, (0, 245, 255))]),
    "synthwave": ("Synthwave", [(0.0, (255, 42, 109)), (0.38, (209, 247, 255)), (0.7, (5, 217, 232)), (1.0, (255, 158, 0))]),
    "fire": ("Ember & Fire", [(0.0, (26, 0, 0)), (0.28, (157, 2, 8)), (0.6, (244, 140, 6)), (0.85, (255, 234, 0)), (1.0, (255, 248, 214))]),
    "lava": ("Molten Lava", [(0.0, (16, 0, 0)), (0.38, (208, 0, 0)), (0.72, (255, 84, 0)), (1.0, (255, 189, 0))]),
    "forest": ("Enchanted Forest", [(0.0, (8, 28, 21)), (0.35, (45, 106, 79)), (0.7, (82, 183, 136)), (1.0, (183, 228, 199))]),
    "tropical": ("Tropical Lagoon", [(0.0, (6, 214, 160)), (0.33, (17, 138, 178)), (0.66, (255, 209, 102)), (1.0, (239, 71, 111))]),
    "berry": ("Velvet Berry", [(0.0, (60, 9, 108)), (0.35, (157, 78, 221)), (0.7, (255, 77, 109)), (1.0, (255, 179, 193))]),
    "peach": ("Warm Peach", [(0.0, (255, 93, 143)), (0.35, (255, 151, 183)), (0.7, (255, 202, 212)), (1.0, (255, 229, 180))]),
    "cotton_candy": ("Cotton Candy", [(0.0, (255, 153, 200)), (0.33, (252, 246, 189)), (0.66, (169, 222, 249)), (1.0, (228, 193, 249))]),
    "arctic": ("Arctic Ice", [(0.0, (2, 62, 138)), (0.4, (72, 202, 228)), (0.78, (202, 240, 248)), (1.0, (255, 255, 255))]),
    "pastel_rainbow": ("Pastel Prism", [(0.0, (255, 173, 173)), (0.17, (255, 214, 165)), (0.33, (253, 255, 182)), (0.5, (202, 255, 191)), (0.67, (155, 246, 255)), (0.83, (189, 178, 255)), (1.0, (255, 198, 255))]),
    "rainbow": ("Vivid Spectrum", [(0.0, (255, 0, 0)), (0.17, (255, 153, 0)), (0.33, (255, 238, 0)), (0.5, (0, 230, 118)), (0.67, (0, 176, 255)), (0.83, (124, 77, 255)), (1.0, (255, 0, 0))]),
    "gold": ("Champagne Gold", [(0.0, (74, 44, 0)), (0.35, (184, 115, 0)), (0.7, (245, 185, 91)), (1.0, (255, 240, 194))]),
    "candlelight": ("Cozy Hearth", [(0.0, (51, 16, 0)), (0.35, (166, 54, 0)), (0.7, (255, 123, 28)), (1.0, (255, 208, 138))]),
    "christmas": ("Holiday Classic", [(0.0, (217, 4, 41)), (0.35, (0, 148, 50)), (0.7, (255, 209, 102)), (1.0, (217, 4, 41))]),
    "halloween": ("Haunted Glow", [(0.0, (60, 9, 108)), (0.35, (255, 109, 0)), (0.7, (56, 176, 0)), (1.0, (123, 44, 191))]),
    "patriot": ("Starlight", [(0.0, (217, 4, 41)), (0.5, (255, 255, 255)), (1.0, (0, 53, 102))]),
    "monochrome": ("Silver Mist", [(0.0, (27, 38, 59)), (0.38, (119, 141, 169)), (0.72, (224, 225, 221)), (1.0, (255, 255, 255))]),
    "vapor": ("Vapor Haze", [(0.0, (255, 113, 206)), (0.25, (1, 205, 254)), (0.5, (5, 255, 161)), (0.75, (185, 103, 255)), (1.0, (255, 251, 150))]),
}


def _srgb_to_lin(c: float) -> float:
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def _lin_to_srgb(c: float) -> float:
    if c <= 0.0:
        return 0.0
    if c >= 1.0:
        return 1.0
    return 12.92 * c if c <= 0.0031308 else 1.055 * (c ** (1.0 / 2.4)) - 0.055


def _cbrt(x: float) -> float:
    return math.copysign(abs(x) ** (1.0 / 3.0), x)


def _srgb_to_oklab(r: float, g: float, b: float) -> Tuple[float, float, float]:
    rl, gl, bl = _srgb_to_lin(r), _srgb_to_lin(g), _srgb_to_lin(b)
    l_ = _cbrt(0.4122214708 * rl + 0.5363325363 * gl + 0.0514459929 * bl)
    m_ = _cbrt(0.2119034982 * rl + 0.6806995451 * gl + 0.1073969566 * bl)
    s_ = _cbrt(0.0883024619 * rl + 0.2817188376 * gl + 0.6299787005 * bl)
    return (
        0.2104542553 * l_ + 0.7936177850 * m_ - 0.0040720468 * s_,
        1.9779984951 * l_ - 2.4285922050 * m_ + 0.4505937099 * s_,
        0.0259040371 * l_ + 0.7827717662 * m_ - 0.8086757660 * s_,
    )


def _oklab_to_srgb(L: float, a: float, b: float) -> Tuple[float, float, float]:
    l_ = L + 0.3963377774 * a + 0.2158037573 * b
    m_ = L - 0.1055613458 * a - 0.0638541728 * b
    s_ = L - 0.0894841775 * a - 1.2914855480 * b
    l3, m3, s3 = l_ * l_ * l_, m_ * m_ * m_, s_ * s_ * s_
    rl = +4.0767416621 * l3 - 3.3077115913 * m3 + 0.2309699292 * s3
    gl = -1.2684380046 * l3 + 2.6097574011 * m3 - 0.3413193965 * s3
    bl = -0.0041960863 * l3 - 0.7034186147 * m3 + 1.7076147010 * s3
    return (_lin_to_srgb(rl), _lin_to_srgb(gl), _lin_to_srgb(bl))


def _lerp_color(
    c0: Tuple[float, float, float],
    c1: Tuple[float, float, float],
    f: float,
    space: str,
) -> Tuple[float, float, float]:
    if f <= 0.0:
        return c0
    if f >= 1.0:
        return c1
    if space == "oklab":
        L0, a0, b0 = _srgb_to_oklab(*c0)
        L1, a1, b1 = _srgb_to_oklab(*c1)
        return _oklab_to_srgb(L0 + (L1 - L0) * f, a0 + (a1 - a0) * f, b0 + (b1 - b0) * f)
    if space == "hsv":
        h0, s0, v0 = colorsys.rgb_to_hsv(*c0)
        h1, s1, v1 = colorsys.rgb_to_hsv(*c1)
        if s0 < 1e-4:
            h = h1
        elif s1 < 1e-4:
            h = h0
        else:
            dh = (h1 - h0 + 0.5) % 1.0 - 0.5
            h = (h0 + dh * f) % 1.0
        s = s0 + (s1 - s0) * f
        v = v0 + (v1 - v0) * f
        return colorsys.hsv_to_rgb(h, s, v)
    return (c0[0] + (c1[0] - c0[0]) * f, c0[1] + (c1[1] - c0[1]) * f, c0[2] + (c1[2] - c0[2]) * f)


def resolve_color_fx_stops(
    cfg: ColorFxConfig,
    custom_palettes: Optional[List[Dict[str, Any]]] = None,
) -> Tuple[Tuple[float, Tuple[int, int, int]], ...]:
    linked = (cfg.palette_id != "custom" and not cfg.stops and not getattr(cfg, "colors", None))
    _, stops, _ = resolve_color_source(
        cfg.palette_id,
        getattr(cfg, "source_kind", "gradient"),
        cfg.stops,
        getattr(cfg, "colors", ()),
        linked,
        BUILTIN_PALETTES,
        custom_palettes,
    )
    return stops


@lru_cache(maxsize=256)
def _build_palette_lut_256(
    stops: Tuple[Tuple[float, Tuple[int, int, int]], ...],
    blend: str,
    color_space: str,
) -> Tuple[Tuple[float, float, float], ...]:
    if not stops:
        return ((1.0, 0.745, 0.392),) * 256
    if len(stops) == 1:
        r, g, b = stops[0][1]
        return ((r / 255.0, g / 255.0, b / 255.0),) * 256
    norm = [(p, (c[0] / 255.0, c[1] / 255.0, c[2] / 255.0)) for p, c in stops]
    out: List[Tuple[float, float, float]] = []
    n = len(norm)
    for i in range(256):
        u = i / 255.0
        if u <= norm[0][0]:
            out.append(norm[0][1])
            continue
        if u >= norm[-1][0]:
            out.append(norm[-1][1])
            continue
        seg = 0
        while seg + 1 < n and norm[seg + 1][0] < u:
            seg += 1
        p0, c0 = norm[seg]
        p1, c1 = norm[seg + 1]
        span = p1 - p0
        f = 0.0 if span <= 1e-6 else (u - p0) / span
        if blend == "hard":
            f = 0.0 if f < 0.5 else 1.0
        elif blend == "smooth":
            f = 0.5 - 0.5 * math.cos(f * math.pi)
        out.append(_lerp_color(c0, c1, f, color_space))
    return tuple(out)


@lru_cache(maxsize=64)
def _color_fx_pixel_hashes(count: int) -> Tuple[Tuple[float, float, float], ...]:
    rows: List[Tuple[float, float, float]] = []
    for i in range(count):
        x = ((i + 1) * 0x45D9F3B) & 0xFFFFFFFF
        x = (((x >> 16) ^ x) * 0x45D9F3B) & 0xFFFFFFFF
        h1 = ((x >> 16) ^ x) / 4294967295.0
        y = ((i + 101) * 0x27D4EB2D) & 0xFFFFFFFF
        y = (((y >> 15) ^ y) * 0x165667B1) & 0xFFFFFFFF
        h2 = ((y >> 16) ^ y) / 4294967295.0
        z = ((i + 997) * 0x9E3779B1) & 0xFFFFFFFF
        h3 = (((z >> 16) ^ z) & 0xFFFFFFFF) / 4294967295.0
        rows.append((h1, h2, h3))
    return tuple(rows)


def _sample_lut_clamped(lut: Tuple[Tuple[float, float, float], ...], u: float) -> Tuple[float, float, float]:
    if u <= 0.0:
        return lut[0]
    if u >= 1.0:
        return lut[255]
    x = u * 255.0
    i0 = int(x)
    f = x - i0
    if i0 >= 255 or f <= 0.0:
        return lut[i0]
    c0 = lut[i0]
    c1 = lut[i0 + 1]
    return (c0[0] + (c1[0] - c0[0]) * f, c0[1] + (c1[1] - c0[1]) * f, c0[2] + (c1[2] - c0[2]) * f)


def _fold_or_wrap(u: float, fold: bool) -> float:
    w = u % 1.0
    return (1.0 - abs(2.0 * w - 1.0)) if fold else w


def render_color_fx_samples(
    count: int,
    mode: str,
    t_sec: float,
    cfg: ColorFxConfig,
    custom_palettes: Optional[List[Dict[str, Any]]] = None,
    state_key: str = "",
) -> List[Tuple[float, float, float]]:
    """Return `count` normalized linear-ready sRGB `(r, g, b)` floats in `[0.0, 1.0]`."""
    if count <= 0:
        return []
    if mode == "pattern":
        return render_pattern_samples(
            count,
            t_sec,
            cfg,
            builtin_gradients=BUILTIN_PALETTES,
            build_lut_fn=_build_palette_lut_256,
            sample_lut_fn=_sample_lut_clamped,
            pixel_hashes_fn=_color_fx_pixel_hashes,
            custom_palettes=custom_palettes,
            state_key=state_key,
        )
    stops = resolve_color_fx_stops(cfg, custom_palettes=custom_palettes)
    blend = cfg.blend if cfg.blend in ("smooth", "linear", "hard") else "smooth"
    if getattr(cfg, "source_kind", "gradient") == "palette":
        blend = "hard"
    cspace = cfg.color_space if cfg.color_space in ("rgb", "hsv", "oklab") else "rgb"
    lut = _build_palette_lut_256(stops, blend, cspace)
    c_first = stops[0][1]
    c_last = stops[-1][1]
    ends_match = (abs(c_first[0] - c_last[0]) + abs(c_first[1] - c_last[1]) + abs(c_first[2] - c_last[2])) <= 12
    seamless_fold = (blend != "hard") and (not ends_match) and (len(stops) > 1)

    speed = max(0.0, float(cfg.speed))
    scale = max(0.1, float(cfg.scale))
    raw_intensity = max(0.01, min(1.0, float(cfg.intensity)))
    intensity = max(0.05, raw_intensity)
    offset = float(cfg.offset) % 1.0
    mirror = bool(cfg.mirror)
    dir_sign = -1.0 if cfg.reverse else 1.0
    denom = float(count - 1) if count > 1 else 1.0
    tau = math.tau

    out: List[Tuple[float, float, float]] = [(0.0, 0.0, 0.0)] * count

    if mode == "gradient":
        is_static_span = (speed <= 1e-6 and scale <= 1.0 and offset <= 1e-6)
        phase = t_sec * speed * 0.22 * dir_sign - offset
        blink_cfg = getattr(cfg, "blink", None)
        blink_lum = (
            STATEFUL_BLINK.step(
                f"{state_key or 'cfx'}:gradient",
                count,
                t_sec,
                off_chance=blink_cfg.off_chance,
                on_chance=blink_cfg.on_chance,
                on_speed=blink_cfg.on_speed,
                off_speed=blink_cfg.off_speed,
            )
            if blink_cfg is not None and blink_cfg.enabled
            else None
        )
        for p in range(count):
            ub = (p / denom) if count > 1 else 0.5
            if mirror:
                ub = 1.0 - abs(2.0 * ub - 1.0)
            if is_static_span:
                u = max(0.0, min(1.0, ub * scale))
            else:
                u = _fold_or_wrap(ub * scale - phase, seamless_fold)
            r, g, b = _sample_lut_clamped(lut, u)
            if blink_lum is not None:
                bl = float(blink_lum[p])
                out[p] = (r * bl, g * bl, b * bl)
            else:
                out[p] = (r, g, b)
        return out

    if mode == "palette":
        ph = t_sec * speed * 0.55 * dir_sign
        depth = 0.55 * intensity
        base_lum = 1.0 - depth
        k1 = scale * tau
        k2 = scale * 1.73 * tau
        k3 = scale * 0.61 * tau
        kl = scale * 1.15 * tau
        blink_cfg = getattr(cfg, "blink", None)
        blink_lum = (
            STATEFUL_BLINK.step(
                f"{state_key or 'cfx'}:palette",
                count,
                t_sec,
                off_chance=blink_cfg.off_chance,
                on_chance=blink_cfg.on_chance,
                on_speed=blink_cfg.on_speed,
                off_speed=blink_cfg.off_speed,
            )
            if blink_cfg is not None and blink_cfg.enabled
            else None
        )
        for p in range(count):
            ub = (p / denom) if count > 1 else 0.5
            if mirror:
                ub = 1.0 - abs(2.0 * ub - 1.0)
            u_raw = 0.5 + 0.24 * math.sin(ub * k1 + ph) + 0.16 * math.sin(ub * k2 - ph * 1.31 + 1.1) + 0.10 * math.cos(ub * k3 + ph * 0.77) + offset
            u = _fold_or_wrap(u_raw, seamless_fold)
            lum = base_lum + depth * (0.5 + 0.5 * math.sin(ub * kl - ph * 0.9))
            if blink_lum is not None:
                lum *= float(blink_lum[p])
            r, g, b = _sample_lut_clamped(lut, u)
            out[p] = (r * lum, g * lum, b * lum)
        return out

    if mode == "breathe":
        spread = max(0.0, (scale - 0.1) * 0.35)
        floor_v = max(0.0, 1.0 - intensity)
        span_v = 1.0 - floor_v
        t_cy = t_sec * speed * 0.28 + offset
        for p in range(count):
            ub = (p / denom) if count > 1 else 0.5
            if mirror:
                ub = 1.0 - abs(2.0 * ub - 1.0)
            cy = t_cy - ub * spread * dir_sign
            w = 0.5 - 0.5 * math.cos(cy * tau)
            w = w * w * (3.0 - 2.0 * w)
            lum = floor_v + span_v * w
            u = _fold_or_wrap(cy * 0.25, seamless_fold)
            r, g, b = _sample_lut_clamped(lut, u)
            out[p] = (r * lum, g * lum, b * lum)
        return out

    if mode == "twinkle":
        hashes = _color_fx_pixel_hashes(count)
        on_speed = max(0.1, min(20.0, float(getattr(cfg, "on_speed", 1.0))))
        off_speed = max(0.1, min(20.0, float(getattr(cfg, "off_speed", 1.0))))
        t_on = 0.75 / on_speed
        t_off = 0.75 / off_speed
        t_active = t_on + t_off
        t_slot = t_active + 0.50
        inv_slot = 1.0 / t_slot
        inv_on = 1.0 / t_on
        inv_off = 1.0 / t_off
        # Per-cycle activation probability with perceptual low-end curve:
        # 1% -> ~0.16% of slots, 5% -> ~1.5%, 50% -> ~38%, 100% -> 100%.
        prob = raw_intensity ** 1.4
        h_spread = 0.35 + 0.65 / max(0.5, scale)
        t_scaled = t_sec * speed
        t_drift = t_scaled * 0.05 * dir_sign + offset
        for p in range(count):
            h1, h2, h3 = hashes[p]
            ph = (t_scaled * (0.65 + 0.70 * h2)) * inv_slot + h1 * 17.0
            slot = math.floor(ph)
            if prob < 1.0:
                sv = (((slot & 0xFFFFFFFF) * 2654435761) ^ ((p + 1) * 374761393)) & 0xFFFFFFFF
                sv = (((sv >> 16) ^ sv) * 0x45D9F3B) & 0xFFFFFFFF
                if ((sv >> 16) ^ sv) / 4294967295.0 >= prob:
                    continue
            local_t = (ph - slot) * t_slot
            if local_t >= t_active:
                continue
            if local_t < t_on:
                x = local_t * inv_on
            else:
                x = 1.0 - (local_t - t_on) * inv_off
            # C2 quintic smootherstep for smooth, zero-jerk high-FPS transitions
            lum = x * x * x * (x * (x * 6.0 - 15.0) + 10.0)
            if lum <= 1e-4:
                continue
            ub = (p / denom) if count > 1 else 0.5
            if mirror:
                ub = 1.0 - abs(2.0 * ub - 1.0)
            u = _fold_or_wrap(h3 * h_spread + ub * 0.25 * scale + t_drift, seamless_fold)
            r, g, b = _sample_lut_clamped(lut, u)
            out[p] = (r * lum, g * lum, b * lum)
        return out

    if mode == "meteor":
        num = max(1, min(12, int(round(scale * 1.5))))
        tail_len = max(0.05, 0.08 + 0.62 * intensity)
        inv_tail = 1.0 / tail_len
        head_base = (t_sec * speed * 0.36 + offset) % 1.0
        hashes = _color_fx_pixel_hashes(count)
        for p in range(count):
            ub = (p / denom) if count > 1 else 0.5
            if mirror:
                ub = 1.0 - abs(2.0 * ub - 1.0)
            best_lum = 0.0
            best_u = 0.0
            for m in range(num):
                hp = (head_base + m / num) % 1.0
                d = ((hp - ub) if dir_sign > 0 else (ub - hp)) % 1.0
                if d < tail_len:
                    tn = d * inv_tail
                    lum = math.exp(-tn * 4.2)
                    if tn > 0.25:
                        h1, _, _ = hashes[p]
                        flick = 0.72 + 0.28 * math.sin(t_sec * 18.0 + h1 * tau)
                        lum *= flick
                    if lum > best_lum:
                        best_lum = lum
                        best_u = tn
            if best_lum > 1e-4:
                r, g, b = _sample_lut_clamped(lut, best_u)
                out[p] = (r * best_lum, g * best_lum, b * best_lum)
        return out

    if mode == "fire":
        ph = t_sec * speed * 2.1 * dir_sign
        k_pos = 1.2 + scale * 1.4
        sub = (1.0 - intensity) * 0.45
        gain = 0.85 + 0.55 * intensity
        for p in range(count):
            ub = (p / denom) if count > 1 else 0.5
            if mirror:
                ub = 1.0 - abs(2.0 * ub - 1.0)
            pos = ub * k_pos + offset * 4.0
            n1 = 0.5 + 0.5 * math.sin(pos * 5.2 - ph * 1.9 + math.sin(pos * 2.1 + ph * 0.8))
            n2 = 0.5 + 0.5 * math.sin(pos * 11.7 - ph * 3.4 + 2.3)
            n3 = 0.5 + 0.5 * math.sin(pos * 23.1 - ph * 5.7 + 0.7)
            heat = max(0.0, min(1.0, (0.52 * n1 + 0.31 * n2 + 0.17 * n3 - sub) * gain))
            lum = heat ** 0.75
            r, g, b = _sample_lut_clamped(lut, heat)
            out[p] = (r * lum, g * lum, b * lum)
        return out

    # "marquee" (spaced-dot palette chase)
    period = max(2.0, 14.0 / max(0.25, scale))
    duty = 0.16 + 0.64 * intensity
    edge = min(0.18, duty * 0.35, (1.0 - duty) * 0.35)
    shift = t_sec * speed * 6.0 - offset * period
    n_cols = float(max(2, len(stops)))
    for p in range(count):
        px = p
        if mirror and count > 1:
            half = (count - 1) * 0.5
            px = int(round(half - abs(p - half)))
        pos = (px * dir_sign - shift) / period
        frac = pos % 1.0
        if blend == "hard" or edge <= 1e-4:
            lum = 1.0 if frac < duty else 0.0
        else:
            if frac < edge:
                e = frac / edge
                lum = e * e * (3.0 - 2.0 * e)
            elif frac < duty - edge:
                lum = 1.0
            elif frac < duty:
                e = (duty - frac) / edge
                lum = e * e * (3.0 - 2.0 * e)
            else:
                lum = 0.0
        if lum > 1e-4:
            slot = math.floor(pos)
            u = _fold_or_wrap(slot / n_cols, seamless_fold)
            r, g, b = _sample_lut_clamped(lut, u)
            out[p] = (r * lum, g * lum, b * lum)
    return out


def render_color_fx_controller(
    controller: ControllerConfig,
    mode: str,
    t_sec: float,
    cfg: ColorFxConfig,
    brightness: int = 255,
    gamma: float = 1.0,
    frame_idx: Optional[int] = None,
    eff_fps: float = 200.0,
    strip_scales: Optional[List[Tuple[Optional[float], Optional[List[float]]]]] = None,
    min_lit: float = MIN_LIT_PWM,
    custom_palettes: Optional[List[Dict[str, Any]]] = None,
    state_key: str = "",
) -> bytes:
    """Render any built-in `COLOR_FX_MODES` effect with float gamma, white balance & optional dithering."""
    total_ch = controller.total_channels()
    if total_ch <= 0:
        return b""
    if mode not in COLOR_FX_MODES:
        return bytes(total_ch)

    buf = bytearray(total_ch)
    bri = max(0.0, min(255.0, float(brightness)))
    gam = float(gamma)
    dither_on = bool(frame_idx is not None and float(eff_fps) >= DITHER_MIN_FPS)
    thresh = get_dither_threshold(int(frame_idx), eff_fps) if dither_on else 0.5
    cursor = 0
    for si, strip in enumerate(controller.strips):
        if not strip.enabled or strip.count <= 0:
            continue
        bpp = strip.ddp_channels_per_led()
        start = strip.start_channel if strip.start_channel >= 0 else cursor
        uni_s, px_s = (
            strip_scales[si]
            if (strip_scales is not None and si < len(strip_scales))
            else (1.0, None)
        )
        uni_bri = bri * (1.0 if uni_s is None else uni_s)
        if px_s is None and uni_bri <= 0.0:
            cursor = start + strip.count * bpp
            continue
        has_wb = not strip.is_white_balance_identity()
        wb_r, wb_g, wb_b, _, _ = _wb_factors_5(strip) if has_wb else (1.0, 1.0, 1.0, 1.0, 1.0)
        samples = render_color_fx_samples(
            strip.count,
            mode,
            t_sec,
            cfg,
            custom_palettes=custom_palettes,
            state_key=f"{state_key or controller.id}:s{si}",
        )
        for p, (rf, gf, bf) in enumerate(samples):
            off = start + p * bpp
            if off + bpp > total_ch:
                break
            p_bri = (bri * px_s[p]) if px_s is not None else uni_bri
            if p_bri <= 0.0:
                continue
            if gam > 1.01:
                rf = rf ** gam if rf > 0.0 else 0.0
                gf = gf ** gam if gf > 0.0 else 0.0
                bf = bf ** gam if bf > 0.0 else 0.0
            fr = rf * p_bri * wb_r
            fg = gf * p_bri * wb_g
            fb = bf * p_bri * wb_b
            qr = 0 if fr <= 0.0 else (255 if fr >= 255.0 else min(255, int(fr + thresh)))
            qg = 0 if fg <= 0.0 else (255 if fg >= 255.0 else min(255, int(fg + thresh)))
            qb = 0 if fb <= 0.0 else (255 if fb >= 255.0 else min(255, int(fb + thresh)))
            if not dither_on:
                if min_lit > 0.5:
                    if max(fr, fg, fb) < min_lit:
                        qr = qg = qb = 0
                elif min_lit < 0.5 and (qr | qg | qb) == 0:
                    mx = max(fr, fg, fb)
                    if mx > 1e-6 and (min_lit <= 0.0 or mx >= min_lit):
                        hm = mx * 0.5
                        if fr >= hm and fr > 1e-6:
                            qr = 1
                        if fg >= hm and fg > 1e-6:
                            qg = 1
                        if fb >= hm and fb > 1e-6:
                            qb = 1
            buf[off] = qr
            buf[off + 1] = qg
            buf[off + 2] = qb
            if bpp >= 4:
                buf[off + 3] = 0
            if bpp >= 5:
                buf[off + 4] = 0
        cursor = start + strip.count * bpp
    return bytes(buf)
