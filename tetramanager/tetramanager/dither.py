"""High-FPS ordered spatio-temporal dithering for 11-bit effective LED PWM resolution.

Uses the optimal bit-reversed 8-phase temporal Bayer threshold sequence in [0.0625, 0.9375]
with spatial golden-step phase staggering across pixels and color channels:
  - Exact 0.0 -> 0 ALWAYS (zero dark sparkle on black LEDs)
  - Exact 255.0 -> 255 ALWAYS (no highlight droop)
  - Exact integer PWM levels k.0 -> k ALWAYS (bit-exact for binary strobes & exact colors)
  - Fractional levels (e.g. 0.5 -> 1,0,1,0 at 100 Hz @ 200 FPS; 0.25 -> 1,0,0,0 at 50 Hz)
    deliver smooth, flicker-free sub-bit transitions across all effects and custom shaders.
"""

from __future__ import annotations

from typing import Dict, Tuple

import numpy as np

DITHER8_THRESH: Tuple[float, ...] = (
    0.0625,
    0.5625,
    0.3125,
    0.8125,
    0.1875,
    0.6875,
    0.4375,
    0.9375,
)
_DITHER8_NP = np.array(DITHER8_THRESH, dtype=np.float32)
_DITHER_IDX_CACHE: Dict[Tuple[int, int], np.ndarray] = {}


def quantize_dithered_u8(val_0_to_255: float, px: int, ch: int, frame_idx: int) -> int:
    """Quantize a float PWM value in [0, 255] to uint8 using 8-phase ordered spatio-temporal dithering."""
    if val_0_to_255 <= 0.0:
        return 0
    if val_0_to_255 >= 255.0:
        return 255
    v = int(val_0_to_255 + DITHER8_THRESH[(frame_idx + px * 3 + ch * 5) & 7])
    return 255 if v > 255 else v


def dither_float_to_u8(arr_0_to_255: np.ndarray, frame_idx: int) -> np.ndarray:
    """Vectorized 8-phase ordered spatio-temporal dithering for (N, C) float32 arrays in [0, 255]."""
    if arr_0_to_255.size == 0:
        return np.empty(arr_0_to_255.shape, dtype=np.uint8)
    n = arr_0_to_255.shape[0]
    c = arr_0_to_255.shape[1] if arr_0_to_255.ndim >= 2 else 1
    key = (n, c)
    idx_base = _DITHER_IDX_CACHE.get(key)
    if idx_base is None:
        if len(_DITHER_IDX_CACHE) > 64:
            _DITHER_IDX_CACHE.clear()
        if arr_0_to_255.ndim >= 2:
            idx_base = ((np.arange(n, dtype=np.int32)[:, None] * 3) + (np.arange(c, dtype=np.int32)[None, :] * 5)) & 7
        else:
            idx_base = (np.arange(n, dtype=np.int32) * 3) & 7
        _DITHER_IDX_CACHE[key] = idx_base
    thresh = _DITHER8_NP[(idx_base + (int(frame_idx) & 7)) & 7]
    return np.clip(np.floor(arr_0_to_255 + thresh), 0.0, 255.0).astype(np.uint8)
