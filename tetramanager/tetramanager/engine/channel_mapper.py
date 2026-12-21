"""Wire-format channel mapping, FSEQ extraction, strip/zone post-processing, and geometry caching."""

from __future__ import annotations

import functools
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

from ..dither import (
    DITHER_MIN_FPS,
    MIN_LIT_PWM,
    dither_float_to_u8,
    get_dither_threshold,
    quantize_dithered_u8,
    quantize_rgb_float_to_u8,
    round_pwm_u8,
)
from ..models import ControllerConfig, StripConfig

_STRIP_LUT_CACHE: Dict[Tuple[int, int], bytes] = {}
_IDENTITY_LUT: bytes = bytes(range(256))
_ZERO_LUT: bytes = bytes(256)


@functools.lru_cache(maxsize=1024)
def _float_scale_lut_cached(scale_q: int, min_lit_q: int = 50) -> bytes:
    if scale_q <= 0:
        return _ZERO_LUT
    if scale_q >= 65536:
        return _IDENTITY_LUT
    sc = scale_q / 65536.0
    ml = min_lit_q / 100.0
    return bytes(0 if v == 0 else round_pwm_u8(v * sc, min_lit=ml) for v in range(256))


@functools.lru_cache(maxsize=2048)
def _gamma_float_scale_lut_cached(scale_q: int, gam_q: int = 100, min_lit_q: int = 50) -> bytes:
    if scale_q <= 0:
        return _ZERO_LUT
    if scale_q >= 65536 and gam_q <= 100:
        return _IDENTITY_LUT
    sc = scale_q / 65536.0
    gam = gam_q / 100.0
    ml = min_lit_q / 100.0
    if gam <= 1.005:
        return bytes(0 if v == 0 else round_pwm_u8(v * sc, min_lit=ml) for v in range(256))
    return bytes(
        0 if v == 0 else round_pwm_u8(((v / 255.0) ** gam) * sc * 255.0, min_lit=ml)
        for v in range(256)
    )


def get_gamma_float_scale_lut(
    scale_f: float,
    gamma: float = 1.0,
    min_lit: float = MIN_LIT_PWM,
) -> bytes:
    """Return a cached 256-byte single-stage LUT applying gamma FIRST, then linear `scale_f`.

    Matches Ambient Solid and Custom Effects identically so FSEQ / Sequencer / Bridge playback
    never raises strip/zone brightness to the power of `gamma`.
    """
    if scale_f <= 0.0:
        return _ZERO_LUT
    gam_q = max(100, min(300, int(round(float(gamma) * 100.0))))
    if scale_f >= 0.99999 and gam_q <= 100:
        return _IDENTITY_LUT
    q = int(round(max(0.0, min(1.0, float(scale_f))) * 65536.0))
    if q <= 0:
        return _ZERO_LUT
    ml_q = max(0, min(100, int(round(float(min_lit) * 100.0))))
    return _gamma_float_scale_lut_cached(min(65536, q), gam_q, ml_q)


def get_float_scale_lut(scale_f: float, min_lit: float = MIN_LIT_PWM) -> bytes:
    """Return a cached 256-byte floating-point linear scaling LUT for `scale_f` in [0.0, 1.0].

    Uses 16-bit scale precision and half-up float rounding with adjustable `min_lit` black cutoff
    (default 0.5 -> values < 0.5 round down to black).
    """
    if scale_f <= 0.0:
        return _ZERO_LUT
    if scale_f >= 0.99999:
        return _IDENTITY_LUT
    q = int(round(scale_f * 65536.0))
    if q <= 0:
        return _ZERO_LUT
    ml_q = max(0, min(100, int(round(float(min_lit) * 100.0))))
    return _float_scale_lut_cached(min(65536, q), ml_q)


def get_strip_bri_lut(
    brightness: int,
    dither_frame_idx: Optional[int] = None,
    min_lit: float = MIN_LIT_PWM,
) -> bytes:
    """Return a cached 256-byte linear scaling lookup table for `brightness` (0..255).

    Uses non-integer floating-point half-up rounding with adjustable `min_lit` black cutoff
    (never double-dithers already-quantized frames).
    """
    b = max(0, min(255, int(brightness)))
    ml_q = max(0, min(100, int(round(float(min_lit) * 100.0))))
    key = (b, ml_q)
    lut = _STRIP_LUT_CACHE.get(key)
    if lut is None:
        if b <= 0:
            lut = _ZERO_LUT
        elif b >= 255:
            lut = _IDENTITY_LUT
        else:
            sc = b / 255.0
            ml = ml_q / 100.0
            lut = bytes(0 if v == 0 else round_pwm_u8(v * sc, min_lit=ml) for v in range(256))
        _STRIP_LUT_CACHE[key] = lut
    return lut


def apply_white_balance_to_strip_bytes(
    buf: bytearray,
    start: int,
    end: int,
    bpp: int,
    factors: Tuple[float, ...],
    min_lit: float = MIN_LIT_PWM,
) -> None:
    """Apply per-channel white-balance trim LUTs in-place over `buf[start:end]` at C speed."""
    if start >= end or bpp <= 0:
        return
    if all(f >= 0.999 for f in factors[:bpp]):
        return
    for ch in range(min(bpp, len(factors))):
        f = factors[ch]
        if f >= 0.999:
            continue
        if f <= 0.0002:
            sl = buf[start + ch : end : bpp]
            buf[start + ch : end : bpp] = bytes(len(sl))
        else:
            lut = get_float_scale_lut(f, min_lit=min_lit)
            buf[start + ch : end : bpp] = bytes(buf[start + ch : end : bpp]).translate(lut)


def resolve_strip_scale_factors(
    ctrl: ControllerConfig,
    strip_idx: int,
    scale_map: Optional[Dict[str, float]] = None,
    shared_pins: Optional[set] = None,
) -> Tuple[Optional[float], Optional[List[float]]]:
    """Resolve per-strip or per-pixel linear brightness scale (0.0..1.0) for single-stage float rendering.

    Returns `(uniform_scale, None)` when every pixel on the strip shares one scale factor
    (zero per-pixel overhead), or `(None, per_pixel_scales)` when zones have differing
    brightnesses or uncovered black regions.
    """
    s = ctrl.strips[strip_idx]
    n = max(0, int(s.count))
    if not s.enabled or n <= 0:
        return (0.0, None)
    if not s.zones:
        if scale_map is not None:
            eff_bri = float(scale_map.get(f"strip:{ctrl.id}:{strip_idx}", 0)) / 255.0
        else:
            eff_bri = (
                (float(s.brightness) * float(ctrl.brightness)) / (255.0 * 255.0)
                if s.power
                else 0.0
            )
        return (max(0.0, min(1.0, eff_bri)), None)

    px_scales = [0.0] * n
    for zi, zone in enumerate(s.zones):
        if scale_map is not None:
            z_eff = float(scale_map.get(f"zone:{ctrl.id}:{strip_idx}:{zi}", 0)) / 255.0
        else:
            z_eff = (
                (float(zone.brightness) * float(s.brightness) * float(ctrl.brightness))
                / (255.0 * 255.0 * 255.0)
                if (s.power and zone.power)
                else 0.0
            )
        if z_eff <= 0.0:
            continue
        z_eff = min(1.0, z_eff)
        z_start = max(0, min(n, int(zone.start_led)))
        z_stop = max(z_start, min(n, int(zone.stop_led)))
        for px in range(z_start, z_stop):
            if z_eff > px_scales[px]:
                px_scales[px] = z_eff

    first = px_scales[0]
    if all(v == first for v in px_scales):
        return (first, None)
    shared = shared_pins if shared_pins is not None else ctrl.shared_pins()
    if s.reversed and s.pin in shared:
        px_scales.reverse()
    return (None, px_scales)


def pack_rgb_float_dithered(
    rgb_f: np.ndarray,
    strip: StripConfig,
    frame_idx: int = 0,
    brightness: int = 255,
    gamma: float = 1.0,
    enable_dither: bool = True,
    eff_fps: float = 200.0,
    pixel_scales: Optional[List[float]] = None,
    uniform_scale: float = 1.0,
    min_lit: float = MIN_LIT_PWM,
    rgb_only: bool = False,
) -> bytes:
    """Convert float32 `[0, 1]` RGB directly to standardized logical DDP bytes with float gamma,
    float global + strip/zone brightness, float white-extraction, and single-stage chroma-locked
    2-phase temporal dithering.

    Eliminates dark-end gamma crush, double-quantization, and chromatic dither artifacts for ALL
    Custom Effects & AI Shaders.
    """
    cnt = strip.count
    arr_f = np.asarray(rgb_f, dtype=np.float32)
    if arr_f.shape[0] != cnt:
        out = np.zeros((cnt, 3), dtype=np.float32)
        k = min(cnt, arr_f.shape[0])
        if k > 0:
            out[:k] = arr_f[:k]
        arr_f = out
    arr_f = np.clip(arr_f, 0.0, 1.0)
    if gamma > 1.01:
        arr_f = np.power(arr_f, float(gamma), dtype=np.float32)
    bri_scale = max(0.0, min(255.0, float(brightness))) * max(0.0, min(1.0, float(uniform_scale)))
    if bri_scale <= 0.0:
        return bytes(cnt * strip.ddp_channels_per_led())
    if pixel_scales is not None and len(pixel_scales) == cnt:
        sc = np.asarray(pixel_scales, dtype=np.float32)[:, None] * np.float32(bri_scale)
        pwm = arr_f * sc
    else:
        pwm = arr_f * np.float32(bri_scale)

    bpp = strip.ddp_channels_per_led()
    wb = strip.white_balance_factors()
    has_wb = not strip.is_white_balance_identity()
    use_dither = bool(enable_dither and float(eff_fps) >= DITHER_MIN_FPS)
    if bpp == 3:
        if has_wb:
            pwm = pwm * np.asarray(wb[:3], dtype=np.float32)[None, :]
        u8 = (
            dither_float_to_u8(pwm, frame_idx, eff_fps=eff_fps)
            if use_dither
            else quantize_rgb_float_to_u8(pwm, min_lit=min_lit)
        )
        return np.ascontiguousarray(u8, dtype=np.uint8).tobytes()

    r = pwm[:, 0]
    g = pwm[:, 1]
    b = pwm[:, 2]
    use_rgb_only = bool(rgb_only and bpp >= 5)
    if use_rgb_only:
        out_f = np.zeros((cnt, bpp), dtype=np.float32)
        out_f[:, 0] = r
        out_f[:, 1] = g
        out_f[:, 2] = b
        if has_wb:
            out_f[:, :3] *= np.asarray(wb[:3], dtype=np.float32)[None, :]
        u8 = (
            dither_float_to_u8(out_f, frame_idx, eff_fps=eff_fps)
            if use_dither
            else quantize_rgb_float_to_u8(out_f, min_lit=min_lit)
        )
        u8[:, 3:] = 0
        return u8.tobytes()

    w = np.minimum(np.minimum(r, g), b)
    if bpp >= 5:
        out_f = np.empty((cnt, 5), dtype=np.float32)
        out_f[:, 0] = r - w
        out_f[:, 1] = g - w
        out_f[:, 2] = b - w
        out_f[:, 3] = w
        out_f[:, 4] = w * (165.0 / 255.0)
        if has_wb:
            out_f *= np.asarray(wb[:5], dtype=np.float32)[None, :]
    else:
        out_f = np.empty((cnt, 4), dtype=np.float32)
        out_f[:, 0] = r - w
        out_f[:, 1] = g - w
        out_f[:, 2] = b - w
        out_f[:, 3] = w
        if has_wb:
            out_f *= np.asarray(wb[:4], dtype=np.float32)[None, :]
    if use_dither:
        u8 = dither_float_to_u8(out_f, frame_idx, eff_fps=eff_fps)
        # Suppress visible 0<->1 twinkle on high-output dedicated WW/CW white channels (<1.0 PWM)
        w_part = out_f[:, 3:]
        sub1 = w_part < 1.0
        w_cut = np.float32(max(0.5, min_lit))
        if np.any(sub1):
            u8[:, 3:] = np.where(sub1, (w_part >= w_cut).astype(np.uint8), u8[:, 3:])
        # Keep pure-white pixels lit down to min_lit when lowered below 0.5 without 0<->1 twinkle
        if min_lit < 0.5:
            floor_v = np.float32(max(1e-6, min_lit))
            rgb_dark = out_f[:, :3].max(axis=1) < floor_v
            w_max = w_part.max(axis=1)
            need_w_floor = rgb_dark & (u8.max(axis=1) == 0) & (w_max >= floor_v)
            if np.any(need_w_floor):
                sub_w = w_part[need_w_floor]
                sub_half = w_max[need_w_floor, None] * np.float32(0.5)
                u8[need_w_floor, 3:] = ((sub_w >= sub_half) & (sub_w >= floor_v)).astype(np.uint8)
    else:
        u8 = quantize_rgb_float_to_u8(out_f, min_lit=min_lit)
    return u8.tobytes()


def pack_rgb_u8_for_strip(rgb_u8: np.ndarray, strip: StripConfig, rgb_only: bool = False) -> bytes:
    """Pack (count, 3) uint8 RGB into one StripConfig's standardized logical DDP layout.

    DDP wire payloads are always logical RGB (3-ch), RGBW (4-ch), or RGBCCT (5-ch)
    so TetraNode firmware (`led_driver.h::writePixel`) applies physical `color_order`
    (GRB/RGB/GRBW/etc.) exactly once — matching Solid, Show, and Sequencer output.
    """
    cnt = strip.count
    if rgb_u8.shape[0] != cnt:
        out = np.zeros((cnt, 3), dtype=np.uint8)
        k = min(cnt, rgb_u8.shape[0])
        out[:k] = rgb_u8[:k]
        rgb_u8 = out
    bpp = strip.ddp_channels_per_led()
    if bpp == 3:
        return np.ascontiguousarray(rgb_u8, dtype=np.uint8).tobytes()
    r = rgb_u8[:, 0]
    g = rgb_u8[:, 1]
    b = rgb_u8[:, 2]
    w = np.minimum(np.minimum(r, g), b)
    if bpp >= 5 and rgb_only:
        arr = np.zeros((cnt, bpp), dtype=np.uint8)
        arr[:, 0] = r
        arr[:, 1] = g
        arr[:, 2] = b
        return arr.tobytes()
    if bpp >= 5:
        # Native logical RGBCCT (FW1906 / 5-channel)
        arr = np.empty((cnt, 5), dtype=np.uint8)
        arr[:, 0] = r - w
        arr[:, 1] = g - w
        arr[:, 2] = b - w
        arr[:, 3] = w
        arr[:, 4] = np.clip(np.floor(w.astype(np.float32) * np.float32(165.0 / 255.0) + np.float32(0.5)), 0, 255).astype(np.uint8)
        return arr.tobytes()
    # Standardized logical RGBW (4-channel); ESP32 firmware maps to physical GRBW/RGBW/etc.
    arr = np.empty((cnt, 4), dtype=np.uint8)
    arr[:, 0] = r - w
    arr[:, 1] = g - w
    arr[:, 2] = b - w
    arr[:, 3] = w
    return arr.tobytes()


def apply_strip_postprocess(
    ctrl: ControllerConfig,
    frame_data: bytes,
    scale_map: Optional[Dict[str, float]] = None,
    dither_frame_idx: Optional[int] = None,
    skip_brightness: bool = False,
    skip_white_balance: bool = False,
    min_lit: float = MIN_LIT_PWM,
    global_brightness: int = 255,
    gamma: float = 1.0,
) -> bytes:
    """Apply per-GPIO-output power/brightness, white balance, shared-GPIO reversal, and per-output
    logical strips (zones). When `scale_map` is provided, uses the smoothed incandescent
    fade scales (0..255) per strip/zone instead of raw binary power/brightness.
    When `global_brightness < 255` or `gamma > 1.01`, applies gamma FIRST then linear
    `global_brightness × strip/zone brightness × white_balance` in a single C-speed LUT pass
    so Show, Sequencer, Bridge, Solid, and Custom Effect outputs match identically.
    When `skip_brightness=True`, brightness/masking was already applied in float before
    single-stage quantization; when `skip_white_balance=True`, per-GPIO white balance was
    already applied in float."""
    if not frame_data:
        return frame_data

    gb_f = max(0.0, min(1.0, float(global_brightness) / 255.0))
    gam_f = max(1.0, min(3.0, float(gamma)))
    has_global_color = (not skip_brightness) and (gb_f < 0.9999 or gam_f > 1.01)
    if (not skip_brightness) and gb_f <= 0.0:
        return bytes(len(frame_data))

    shared = ctrl.shared_pins()
    any_wb = (not skip_white_balance) and any(
        s.enabled and s.count > 0 and (not s.is_white_balance_identity())
        for s in ctrl.strips
    )
    if skip_brightness:
        needs_work = any_wb or any(
            s.enabled
            and s.count > 0
            and ((s.reversed and s.pin in shared) or any(z.reversed for z in s.zones))
            for s in ctrl.strips
        )
    elif scale_map is not None:
        needs_work = has_global_color or any_wb or any(v < 255 for v in scale_map.values()) or any(
            s.enabled and s.count > 0 and (bool(s.zones) or (s.reversed and s.pin in shared))
            for s in ctrl.strips
        )
    else:
        needs_work = has_global_color or any_wb or ctrl.brightness < 255 or any(
            s.enabled
            and s.count > 0
            and ((not s.power) or s.brightness < 255 or bool(s.zones) or (s.reversed and s.pin in shared))
            for s in ctrl.strips
        )
    if not needs_work:
        return frame_data

    out = bytearray(frame_data)
    total_len = len(out)
    wire_offsets = ctrl.strip_wire_offsets() if ctrl.has_interleaved_shared_pins() else None
    cursor = 0

    for si, s in enumerate(ctrl.strips):
        if not s.enabled or s.count <= 0:
            continue
        bpp = s.ddp_channels_per_led()
        start = wire_offsets[si] if wire_offsets is not None else (s.start_channel if s.start_channel >= 0 else cursor)
        span = s.count * bpp
        end = min(start + span, total_len)

        if start < total_len:
            if (not skip_brightness) and scale_map is None and (not s.power or s.brightness <= 0 or ctrl.brightness <= 0):
                out[start:end] = bytes(end - start)
            else:
                # 1. Apply software reversal if multiple outputs share one GPIO pin
                if s.reversed and s.pin in shared and end - start == span:
                    seg = out[start:end]
                    rev = bytearray(span)
                    for p in range(s.count):
                        src_o = (s.count - 1 - p) * bpp
                        dst_o = p * bpp
                        rev[dst_o : dst_o + bpp] = seg[src_o : src_o + bpp]
                    out[start:end] = rev

                if skip_brightness:
                    # Only zone pixel reversals (and optional byte-level white balance) remain
                    if any(z.reversed for z in s.zones):
                        seg = bytearray(out[start:end])
                        for zone in s.zones:
                            if not zone.reversed:
                                continue
                            z_start = max(0, min(s.count, zone.start_led))
                            z_stop = max(z_start, min(s.count, zone.stop_led))
                            z_len = z_stop - z_start
                            for k in range(z_len):
                                dst_off = (z_start + k) * bpp
                                src_off = start + (z_stop - 1 - k) * bpp
                                if src_off + bpp <= end and dst_off + bpp <= len(seg):
                                    seg[dst_off : dst_off + bpp] = out[src_off : src_off + bpp]
                        out[start:end] = seg
                    if (not skip_white_balance) and (not s.is_white_balance_identity()):
                        apply_white_balance_to_strip_bytes(
                            out, start, end, bpp, s.white_balance_factors(), min_lit=min_lit
                        )
                    cursor = start + span
                    continue

                # 2. Apply logical strips (zones) on this GPIO output if any are defined
                #    Combine gamma + global × zone × strip × controller brightness × white-balance in ONE LUT!
                apply_wb = (not skip_white_balance) and (not s.is_white_balance_identity())
                wb_factors = s.white_balance_factors() if apply_wb else None
                if s.zones:
                    masked = bytearray(end - start)  # Uncovered pixels stay strictly black (0)
                    parent_scale_f = (
                        1.0
                        if scale_map is not None
                        else ((float(s.brightness) * float(ctrl.brightness)) / (255.0 * 255.0))
                    )
                    for zi, zone in enumerate(s.zones):
                        if scale_map is not None:
                            z_scale_f = max(0.0, min(1.0, float(scale_map.get(f"zone:{ctrl.id}:{si}:{zi}", 0.0)) / 255.0))
                        else:
                            z_scale_f = (float(zone.brightness) / 255.0) * parent_scale_f if zone.power else 0.0
                        z_tot_f = z_scale_f * gb_f
                        if z_tot_f <= 0.0:
                            continue
                        z_start = max(0, min(s.count, zone.start_led))
                        z_stop = max(z_start, min(s.count, zone.stop_led))
                        if z_stop <= z_start:
                            continue
                        if wb_factors is not None:
                            ch_luts = [
                                None
                                if ((z_tot_f * wb_factors[ch]) >= 0.9999 and gam_f <= 1.01)
                                else get_gamma_float_scale_lut(z_tot_f * wb_factors[ch], gamma=gam_f, min_lit=min_lit)
                                for ch in range(bpp)
                            ]
                        else:
                            z_lut = (
                                get_gamma_float_scale_lut(z_tot_f, gamma=gam_f, min_lit=min_lit)
                                if (z_tot_f < 0.9999 or gam_f > 1.01)
                                else None
                            )
                            ch_luts = [z_lut] * bpp
                        z_len = z_stop - z_start
                        for k in range(z_len):
                            dst_px = z_start + k
                            src_px = (z_stop - 1 - k) if zone.reversed else dst_px
                            src_off = start + src_px * bpp
                            dst_off = dst_px * bpp
                            if src_off + bpp > end or dst_off + bpp > len(masked):
                                continue
                            for ch in range(bpp):
                                val = out[src_off + ch]
                                lut_c = ch_luts[ch]
                                if lut_c is not None:
                                    val = lut_c[val]
                                if val > masked[dst_off + ch]:
                                    masked[dst_off + ch] = val
                    out[start:end] = masked
                else:
                    # 3. Apply gamma + global × output × node brightness × white balance in ONE C-speed LUT pass
                    if scale_map is not None:
                        eff_scale_f = max(0.0, min(1.0, float(scale_map.get(f"strip:{ctrl.id}:{si}", 0.0)) / 255.0))
                    else:
                        eff_scale_f = (float(s.brightness) * float(ctrl.brightness)) / (255.0 * 255.0)
                    tot_scale_f = eff_scale_f * gb_f
                    if tot_scale_f <= 0.0:
                        out[start:end] = bytes(end - start)
                    elif wb_factors is not None:
                        for ch in range(bpp):
                            ch_f = tot_scale_f * wb_factors[ch]
                            if ch_f <= 0.0:
                                sl = out[start + ch : end : bpp]
                                out[start + ch : end : bpp] = bytes(len(sl))
                            elif ch_f < 0.9999 or gam_f > 1.01:
                                lut_c = get_gamma_float_scale_lut(ch_f, gamma=gam_f, min_lit=min_lit)
                                out[start + ch : end : bpp] = bytes(out[start + ch : end : bpp]).translate(lut_c)
                    elif tot_scale_f < 0.9999 or gam_f > 1.01:
                        lut = get_gamma_float_scale_lut(tot_scale_f, gamma=gam_f, min_lit=min_lit)
                        out[start:end] = bytes(out[start:end]).translate(lut)

        cursor = start + span

    return bytes(out)


def extract_controller_fseq_frame(ctrl: ControllerConfig, raw_frame: bytes) -> bytes:
    """Map xLights .fseq channels into this TetraNode's DDP buffer.

    Fast-paths direct byte slicing when all strips are 3-ch or native mode,
    and converts 3-ch xLights RGB into 4-ch RGBW or 5-ch RGBCCT (FW1906/WS2805)
    with optional accurate white extraction when configured.
    """
    interleaved = ctrl.has_interleaved_shared_pins()
    total_ddp = ctrl.hardware_total_channels() if interleaved else ctrl.total_channels()
    if total_ddp <= 0:
        return b""

    ch_start = max(0, ctrl.fseq_start_channel - 1)
    needs_convert = any(
        s.enabled and s.count > 0 and s.ddp_channels_per_led() > 3 and s.fseq_mode != "native"
        for s in ctrl.strips
    )
    if (not needs_convert) and (not ctrl.has_custom_channel_layout()) and (not interleaved):
        chunk = raw_frame[ch_start : ch_start + total_ddp]
        if len(chunk) < total_ddp:
            chunk = chunk + bytes(total_ddp - len(chunk))
        return chunk

    out = bytearray(total_ddp)
    wire_offsets = ctrl.strip_wire_offsets() if interleaved else None
    src_cursor = ch_start
    dst_cursor = 0
    raw_len = len(raw_frame)

    for si, s in enumerate(ctrl.strips):
        if not s.enabled or s.count <= 0:
            continue
        ddp_bpp = s.ddp_channels_per_led()
        fseq_bpp = s.fseq_channels_per_led()
        src_base = (
            max(0, int(s.fseq_start_channel) - 1)
            if (s.fseq_start_channel is not None and int(s.fseq_start_channel) >= 1)
            else src_cursor
        )
        dst_base = wire_offsets[si] if wire_offsets is not None else (s.start_channel if s.start_channel >= 0 else dst_cursor)

        if ddp_bpp == fseq_bpp:
            span = s.count * ddp_bpp
            chunk = raw_frame[src_base : src_base + span]
            if chunk:
                write_len = min(len(chunk), max(0, total_ddp - dst_base))
                if write_len > 0:
                    out[dst_base : dst_base + write_len] = chunk[:write_len]
        else:
            # 3-ch xLights RGB -> 4-ch RGBW or 5-ch RGBCCT (FW1906 / WS2805)
            auto_w = s.fseq_mode == "rgb_auto_white"
            for p in range(s.count):
                so = src_base + p * 3
                do = dst_base + p * ddp_bpp
                if so + 2 >= raw_len or do + ddp_bpp > total_ddp:
                    break
                r = raw_frame[so]
                g = raw_frame[so + 1]
                b = raw_frame[so + 2]
                if auto_w:
                    w = r if r < g else g
                    if b < w:
                        w = b
                    out[do] = r - w
                    out[do + 1] = g - w
                    out[do + 2] = b - w
                    out[do + 3] = w
                    if ddp_bpp >= 5:
                        out[do + 4] = round_pwm_u8(w * 0.65)
                else:
                    out[do] = r
                    out[do + 1] = g
                    out[do + 2] = b

        src_cursor = src_base + s.count * fseq_bpp
        dst_cursor = dst_base + s.count * ddp_bpp

    return bytes(out)


class ChannelMapper:
    """Stateful geometry cache + fast channel mapping helpers for TetraManager."""

    def __init__(self) -> None:
        self._strip_geom_cache: Dict[Tuple[int, str, int], Tuple[Any, ...]] = {}

    @staticmethod
    def get_strip_bri_lut(brightness: int, min_lit: float = MIN_LIT_PWM) -> bytes:
        return get_strip_bri_lut(brightness, min_lit=min_lit)

    @staticmethod
    def pack_rgb_u8_for_strip(rgb_u8: np.ndarray, strip: StripConfig, rgb_only: bool = False) -> bytes:
        return pack_rgb_u8_for_strip(rgb_u8, strip, rgb_only=rgb_only)

    @staticmethod
    def pack_rgb_float_dithered(
        rgb_f: np.ndarray,
        strip: StripConfig,
        frame_idx: int = 0,
        brightness: int = 255,
        gamma: float = 1.0,
        enable_dither: bool = True,
        min_lit: float = MIN_LIT_PWM,
        rgb_only: bool = False,
    ) -> bytes:
        return pack_rgb_float_dithered(
            rgb_f,
            strip,
            frame_idx=frame_idx,
            brightness=brightness,
            gamma=gamma,
            enable_dither=enable_dither,
            min_lit=min_lit,
            rgb_only=rgb_only,
        )

    @staticmethod
    def apply_strip_postprocess(
        ctrl: ControllerConfig,
        frame_data: bytes,
        scale_map: Optional[Dict[str, int]] = None,
        dither_frame_idx: Optional[int] = None,
        min_lit: float = MIN_LIT_PWM,
    ) -> bytes:
        return apply_strip_postprocess(
            ctrl, frame_data, scale_map=scale_map, dither_frame_idx=dither_frame_idx, min_lit=min_lit
        )

    @staticmethod
    def extract_controller_fseq_frame(ctrl: ControllerConfig, raw_frame: bytes) -> bytes:
        return extract_controller_fseq_frame(ctrl, raw_frame)

    def get_cached_strip_geom(self, layout: Any, s_key: str, count: int) -> Tuple[Any, ...]:
        cache_key = (id(layout), s_key, count)
        hit = self._strip_geom_cache.get(cache_key)
        if hit is not None:
            return hit
        if len(self._strip_geom_cache) > 128:
            self._strip_geom_cache.clear()
        sl = layout.targets.get(s_key)
        if sl is not None and sl.indices.size == count:
            u_1d = sl.u_1d
            pts = layout.xyz[sl.indices]
            sl_indices = sl.indices
        else:
            u_1d = np.linspace(0.0, 1.0, count, dtype=np.float32) if count > 1 else np.array([0.5], dtype=np.float32)
            pts = np.stack(
                [u_1d * 2.0 - 1.0, np.zeros(count, dtype=np.float32), np.zeros(count, dtype=np.float32)],
                axis=-1,
            )
            sl_indices = None
        x, y, z = pts[:, 0], pts[:, 1], pts[:, 2]
        r_sph = np.sqrt(x * x + y * y + z * z).astype(np.float32)
        theta_sph = np.arctan2(z, x).astype(np.float32)
        phi_sph = np.arctan2(y, np.sqrt(x * x + z * z) + 1e-6).astype(np.float32)
        idx_arr = np.arange(count, dtype=np.float32)
        is_hue_arr = (
            layout.is_hue[sl_indices] if sl_indices is not None else np.zeros(count, dtype=np.float32)
        )
        led_model_idx = (
            layout.led_model_idx[sl_indices] if sl_indices is not None else np.zeros(count, dtype=np.float32)
        )
        entry = (u_1d, pts, r_sph, theta_sph, phi_sph, idx_arr, is_hue_arr, led_model_idx)
        self._strip_geom_cache[cache_key] = entry
        return entry
