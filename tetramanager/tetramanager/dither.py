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
# Minimum non-zero floating-point PWM result (0..255 scale) that stays lit (>= 1)
# rather than rounding down to black when brightness multiplies a color.
MIN_LIT_PWM: float = 0.1
# Kept as alias for backwards compatibility with any external import
DITHER8_THRESH: Tuple[float, ...] = DITHER2_THRESH


def round_pwm_u8(val_0_to_255: float, min_lit: float = MIN_LIT_PWM) -> int:
    """Round a floating-point PWM value in [0, 255] to uint8 (half-up) with a non-black floor.

    - Values strictly below `min_lit` (default 0.1) map cleanly to 0 (black).
    - Values in `[min_lit, 0.5)` lift to 1 so dimmed strips stay lit unless truly near zero.
    - Values `>= 0.5` round half-up (`int(val + 0.5)`), avoiding integer truncation & banker's bias.
    """
    if val_0_to_255 < min_lit:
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
    """Quantize one pixel's float PWM channels in [0, 255] with hue-preserving 0.1 non-black floor.

    - Uses exact half-up float rounding when `dither_on` is False, or `thresh` when `dither_on` is True
      (with `0 <-> 1` dither suppression on dedicated white channels `>= white_ch_start`).
    - When non-dithered (or on white-only channels) and every channel would otherwise round to 0
      while `max(vals) >= min_lit` (0.1), lifts the dominant hue-matched channel(s) (`v >= 0.5 * max_v`)
      to 1 so strips never black out unless the true float result is `< 0.1`.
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
            q = 1 if val >= 0.5 else 0
        else:
            q = int(val + thresh)
            if q > 255:
                q = 255
        if q > max_q:
            max_q = q
        out.append(q)

    if max_q == 0 and max_v >= min_lit:
        # Lift dominant channel(s) to 1 when non-dithered, or when white-only channels suppressed dither
        if (not dither_on) or all(vals[i] < min_lit for i in range(min(white_ch_start, len(vals)))):
            half_max = max_v * 0.5
            for c_i, val in enumerate(vals):
                if val >= half_max and val >= min_lit:
                    out[c_i] = 1
    return tuple(out)


def quantize_rgb_float_to_u8(
    arr_0_to_255: np.ndarray,
    min_lit: float = MIN_LIT_PWM,
) -> np.ndarray:
    """Vectorized half-up float rounding for `(N, C)` float32 PWM arrays with hue-preserving 0.1 floor."""
    if arr_0_to_255.size == 0:
        return np.empty(arr_0_to_255.shape, dtype=np.uint8)
    u8 = np.clip(np.floor(arr_0_to_255 + np.float32(0.5)), 0.0, 255.0).astype(np.uint8)
    if arr_0_to_255.ndim == 2 and arr_0_to_255.shape[1] > 0:
        row_max = arr_0_to_255.max(axis=1)
        need_floor = (u8.max(axis=1) == 0) & (row_max >= np.float32(min_lit))
        if np.any(need_floor):
            sub = arr_0_to_255[need_floor]
            sub_half = row_max[need_floor, None] * np.float32(0.5)
            u8[need_floor] = ((sub >= sub_half) & (sub >= np.float32(min_lit))).astype(np.uint8)
    else:
        need_floor = (u8 == 0) & (arr_0_to_255 >= np.float32(min_lit))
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
