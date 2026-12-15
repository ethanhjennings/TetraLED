"""Chroma-locked high-FPS temporal dithering for smooth, artifact-free LED PWM output.

Design principles (verified against physical WS2811/WS2812/SK6812/FW1906 LED strips):
  1. Strictly 2-phase temporal alternation (0.25 / 0.75) ONLY when delivery FPS >= 100 Hz:
     - Runs at eff_fps / 2 = 68-100 Hz on live 136-200 Hz TetraNodes (well above human CFF,
       eliminating the visible 17-35 Hz strobing caused by 4-phase or 8-phase dithering).
     - Below 100 Hz (e.g. 40-60 Hz Studio/Sequencer modes), automatically uses clean
       nearest-integer rounding (0.5) so low-FPS modes never introduce 20-30 Hz flicker.
  2. Identical threshold across all color channels (R, G, B, WW, CW) of a pixel:
     - Mathematically guarantees hue preservation: if R >= G >= B, then qR >= qG >= qB on
       every single frame, and neutral white (R == G == B) NEVER flashes green/magenta/yellow!
  3. Identical threshold across pixels on a given frame (zero spatial scrambling):
     - Preserves strictly monotonic gradients along comet tails and smooth fades with ZERO
       random dark holes or crawling spatial sparkle.
  4. Exact endpoints & integers:
     - 0.0 -> 0 ALWAYS (zero dark sparkle on black LEDs)
     - 255.0 -> 255 ALWAYS (no highlight droop)
     - Exact integer k.0 -> k ALWAYS (bit-exact for solid colors & strobes)
"""

from __future__ import annotations

from typing import Sequence, Tuple

import numpy as np

DITHER2_THRESH: Tuple[float, float] = (0.25, 0.75)
DITHER_WASH_EVEN: Tuple[float, float, float, float] = (0.125, 0.625, 0.375, 0.875)
DITHER_WASH_ODD: Tuple[float, float, float, float] = (0.625, 0.125, 0.875, 0.375)
DITHER_MIN_FPS: float = 100.0
# Default bottom black-level cutoff (0..1 on the 0..255 PWM scale).
# At 0.5 (default), values < 0.5 round cleanly down to black (0) via standard half-up rounding;
# lowering (e.g. 0.1) keeps dimmed strips lit down to that threshold instead of blacking out.
MIN_LIT_PWM: float = 0.5
# Kept as alias for backwards compatibility with any external import
DITHER8_THRESH: Tuple[float, ...] = DITHER2_THRESH


def round_pwm_u8(val_0_to_255: float, min_lit: float = MIN_LIT_PWM) -> int:
    """Round a floating-point PWM value in [0, 255] to uint8 (half-up) with adjustable black cutoff.

    - Values strictly below `min_lit` (default 0.5) round down to 0 (black).
    - When `min_lit < 0.5`, values in `[min_lit, 0.5)` (or `> 1e-6` if `min_lit == 0`) lift to 1.
    - Values `>= max(0.5, min_lit)` round half-up (`int(val + 0.5)`), avoiding integer truncation.
    """
    if val_0_to_255 <= 1e-6:
        return 0
    if min_lit > 0.0 and val_0_to_255 < min_lit:
        return 0
    if val_0_to_255 >= 254.5:
        return 255
    q = int(val_0_to_255 + 0.5)
    return 1 if q == 0 else q


def quantize_pixel_u8(
    vals: Sequence[float],
    thresh: float = 0.5,
    white_ch_start: int = 99,
    dither_on: bool = False,
    min_lit: float = MIN_LIT_PWM,
) -> Tuple[int, ...]:
    """Quantize one pixel's float PWM channels in [0, 255] with adjustable bottom black cutoff.

    - Uses exact half-up float rounding when `dither_on` is False, or `thresh` when `dither_on` is True
      (with `0 <-> 1` dither suppression on dedicated white channels `>= white_ch_start`).
    - When `min_lit == 0.5` (default), values `< 0.5` naturally round down to 0 (black).
    - When `min_lit < 0.5` and every channel rounded to 0 while `max(vals) >= min_lit` (and `> 1e-6`),
      lifts dominant hue-matched channel(s) (`v >= 0.5 * max_v`) to 1.
    - When `min_lit > 0.5` and `not dither_on`, pixels with `max(vals) < min_lit` snap cleanly to 0.
    """
    out = []
    max_v = 0.0
    max_q = 0
    for c_i, val in enumerate(vals):
        if val > max_v:
            max_v = val
        if val <= 0.0:
            q = 0
        elif val >= 255.0:
            q = 255
        elif dither_on and c_i >= white_ch_start and val < 1.0:
            q = 1 if val >= max(0.5, min_lit) else 0
        else:
            q = int(val + thresh)
            if q > 255:
                q = 255
        if q > max_q:
            max_q = q
        out.append(q)

    if (not dither_on) and min_lit > 0.5 and max_v < min_lit:
        return tuple(0 for _ in vals)

    if max_q == 0 and min_lit < 0.5 and max_v > 1e-6 and (min_lit <= 0.0 or max_v >= min_lit):
        # Lift dominant channel(s) to 1 when non-dithered, or when white-only channels suppressed dither
        floor_v = max(1e-6, min_lit)
        if (not dither_on) or all(vals[i] < floor_v for i in range(min(white_ch_start, len(vals)))):
            half_max = max_v * 0.5
            for c_i, val in enumerate(vals):
                if val >= half_max and val > 1e-6:
                    out[c_i] = 1
    return tuple(out)


def quantize_rgb_float_to_u8(
    arr_0_to_255: np.ndarray,
    min_lit: float = MIN_LIT_PWM,
) -> np.ndarray:
    """Vectorized half-up float rounding for `(N, C)` float32 PWM arrays with adjustable black cutoff."""
    if arr_0_to_255.size == 0:
        return np.empty(arr_0_to_255.shape, dtype=np.uint8)
    u8 = np.clip(np.floor(arr_0_to_255 + np.float32(0.5)), 0.0, 255.0).astype(np.uint8)
    if arr_0_to_255.ndim == 2 and arr_0_to_255.shape[1] > 0:
        if min_lit > 0.5:
            row_max = arr_0_to_255.max(axis=1)
            below = row_max < np.float32(min_lit)
            if np.any(below):
                u8[below] = 0
        elif min_lit < 0.5:
            row_max = arr_0_to_255.max(axis=1)
            floor_v = np.float32(max(1e-6, min_lit))
            need_floor = (u8.max(axis=1) == 0) & (row_max >= floor_v)
            if np.any(need_floor):
                sub = arr_0_to_255[need_floor]
                sub_half = row_max[need_floor, None] * np.float32(0.5)
                u8[need_floor] = ((sub >= sub_half) & (sub > np.float32(1e-6))).astype(np.uint8)
    else:
        if min_lit > 0.5:
            u8[arr_0_to_255 < np.float32(min_lit)] = 0
        elif min_lit < 0.5:
            floor_v = np.float32(max(1e-6, min_lit))
            need_floor = (u8 == 0) & (arr_0_to_255 >= floor_v)
            if np.any(need_floor):
                u8[need_floor] = 1
    return u8


def get_dither_threshold(frame_idx: int, eff_fps: float = 200.0) -> float:
    """Return the chroma-locked temporal dither threshold for this emitted controller frame.

    Uses 2-phase (0.25 / 0.75 -> eff_fps / 2) when `eff_fps >= 100 Hz`, or clean
    nearest-integer rounding (`0.5`) at lower framerates to prevent visible flicker.
    """
    if float(eff_fps) < DITHER_MIN_FPS:
        return 0.5
    return DITHER2_THRESH[int(frame_idx) & 1]


def get_wash_dither_thresholds(
    frame_idx: int, eff_fps: float = 200.0
) -> Tuple[float, float, float, float]:
    """Return a 4-pixel balanced chroma-locked 2-phase spatial-temporal threshold tuple for area washes.

    Properties (for White / Solid strips with >= 8 LEDs at >= 100 Hz):
      - Strictly 2-phase temporal (every pixel only ever toggles at eff_fps / 2 = 68-100 Hz;
        ZERO 17/34 Hz sub-harmonics!).
      - Adjacent pixel pairs (0,1) and (2,3) toggle 180 deg out of phase -> 0% wall macro-ripple!
      - Every channel (R, G, B, WW, CW) of pixel p uses the exact same threshold -> 100% locked hue!
      - Delivers 4x finer effective PWM resolution (0.25-step increments -> 70-85+ smooth steps
        even on dimmed RGBCCT strips running at WW=17 / CW=21).
    """
    if float(eff_fps) < DITHER_MIN_FPS:
        return (0.5, 0.5, 0.5, 0.5)
    return DITHER_WASH_EVEN if ((int(frame_idx) & 1) == 0) else DITHER_WASH_ODD


def quantize_dithered_u8(
    val_0_to_255: float,
    px: int = 0,
    ch: int = 0,
    frame_idx: int = 0,
    eff_fps: float = 200.0,
) -> int:
    """Quantize a float PWM value in [0, 255] to uint8 with chroma-locked 2-phase temporal dither."""
    if val_0_to_255 <= 0.0:
        return 0
    if val_0_to_255 >= 255.0:
        return 255
    v = int(val_0_to_255 + get_dither_threshold(frame_idx, eff_fps))
    return 255 if v > 255 else v


def dither_float_to_u8(
    arr_0_to_255: np.ndarray,
    frame_idx: int,
    eff_fps: float = 200.0,
) -> np.ndarray:
    """Vectorized chroma-locked 2-phase temporal dithering for (N, C) float32 arrays in [0, 255]."""
    if arr_0_to_255.size == 0:
        return np.empty(arr_0_to_255.shape, dtype=np.uint8)
    thresh = np.float32(get_dither_threshold(frame_idx, eff_fps))
    return np.clip(np.floor(arr_0_to_255 + thresh), 0.0, 255.0).astype(np.uint8)
