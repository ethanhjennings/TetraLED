"""Discrete palettes, default pattern presets, and multi-layer Pattern renderer (200+ Hz ready)."""

from __future__ import annotations

import math
import threading
from functools import lru_cache
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import numpy as np

from .models import (
    BlinkConfig,
    ColorFxConfig,
    GradientMapStop,
    PatternLayer,
    _coerce_rgb_triplet,
    _sanitize_pattern_token,
)

RgbTuple = Tuple[int, int, int]
StopTuple = Tuple[float, RgbTuple]
MapStopTuple = Tuple[float, float, float]  # (pos, val, alpha)

# ---------------------------------------------------------------------------
# Built-in Discrete Palettes (distinct from continuous gradients in effects.py)
# ---------------------------------------------------------------------------
BUILTIN_DISCRETE_PALETTES: Dict[str, Tuple[str, List[RgbTuple]]] = {
    "pal_christmas": ("Holiday Classic", [(217, 4, 41), (0, 148, 50), (255, 209, 102), (255, 245, 224)]),
    "pal_jills": ("Jill's Palette", [(255, 25, 135), (0, 225, 95), (255, 110, 185), (80, 245, 140)]),
    "pal_90s_mini": ("90s Mini Lights", [(255, 92, 78), (255, 186, 66), (82, 245, 162), (86, 198, 255), (255, 102, 178)]),
    "pal_candy_cane": ("Candy Cane", [(230, 12, 32), (255, 250, 245)]),
    "pal_winter": ("Winter Frost", [(255, 255, 255), (140, 220, 255), (24, 96, 220)]),
    "pal_halloween": ("Halloween", [(255, 102, 0), (132, 24, 212), (48, 204, 16)]),
    "pal_autumn": ("Autumn Harvest", [(196, 24, 24), (235, 92, 16), (250, 164, 24), (255, 218, 92)]),
    "pal_warm_whites": ("Cozy Whites", [(255, 126, 41), (255, 193, 120), (255, 222, 178), (255, 248, 238)]),
    "pal_rainbow": ("Primary Rainbow", [(255, 0, 0), (255, 140, 0), (255, 230, 0), (0, 210, 72), (0, 130, 255), (140, 48, 255)]),
    "pal_neon": ("Neon Arcade", [(255, 20, 147), (0, 245, 255), (255, 238, 0), (155, 48, 255)]),
    "pal_pastel": ("Pastel Dots", [(255, 173, 198), (255, 214, 165), (253, 255, 182), (186, 255, 201), (168, 228, 255), (212, 186, 255)]),
    "pal_patriot": ("Red White Blue", [(220, 16, 40), (255, 255, 255), (12, 72, 200)]),
    "pal_ocean": ("Reef & Tide", [(6, 40, 128), (0, 150, 178), (0, 230, 210), (168, 248, 236)]),
    "pal_fire": ("Ember Sparks", [(160, 8, 8), (255, 88, 0), (255, 204, 0), (255, 248, 210)]),
    "pal_traffic": ("Signal", [(255, 20, 20), (255, 180, 0), (0, 220, 64)]),
    "pal_monochrome": ("Noir & Ice", [(255, 255, 255), (148, 172, 204), (48, 64, 96)]),
}

# ---------------------------------------------------------------------------
# Default Pattern Presets (Discrete Palette & Gradient-of-Gradient)
# ---------------------------------------------------------------------------
PALETTE_PATTERN_PRESETS: Dict[str, Dict[str, Any]] = {
    "alt": {"name": "Alternate", "tokens": ["0", "1"], "block_size": 1},
    "cycle": {"name": "Cycle All", "tokens": ["0", "1", "2", "3"], "block_size": 1},
    "pairs": {"name": "Pairs", "tokens": ["0", "1"], "block_size": 2},
    "blocks": {"name": "Color Blocks", "tokens": ["0", "1", "2", "3"], "block_size": 6},
    "dash": {"name": "Dash & Gap", "tokens": ["0", "0", "_", "1", "1", "_"], "block_size": 1},
    "candy": {"name": "Candy Stripe", "tokens": ["0", "0", "0", "1", "1", "_"], "block_size": 1},
    "dots": {"name": "Sparse Dots", "tokens": ["0", "_", "_", "_", "1", "_", "_", "_"], "block_size": 1},
    "accent": {"name": "Accent Pop", "tokens": ["0", "0", "0", "0", "1"], "block_size": 1},
    "confetti": {"name": "Random Confetti", "tokens": ["?", "?", "?", "?"], "block_size": 1, "random_hold": 0.8},
    "rand_mix": {"name": "Anchored Random", "tokens": ["0", "?", "1", "?"], "block_size": 1, "random_hold": 1.2},
    "spark_overlay": {"name": "Random Sparks", "tokens": ["?", "_", "_", "_", "_", "_"], "block_size": 1, "random_hold": 0.5},
    "boomerang": {"name": "Ping-Pong", "tokens": ["0", "1", "2", "1"], "block_size": 2},
}

GRADIENT_PATTERN_PRESETS: Dict[str, Dict[str, Any]] = {
    "sweep": {"name": "Linear Sweep", "map_blend": "smooth", "grad_map": [(0.0, 0.0, 1.0), (1.0, 1.0, 1.0)]},
    "pingpong": {"name": "Mirror Wave", "map_blend": "smooth", "grad_map": [(0.0, 0.0, 1.0), (0.5, 1.0, 1.0), (1.0, 0.0, 1.0)]},
    "double": {"name": "Double Wave", "map_blend": "smooth", "grad_map": [(0.0, 0.0, 1.0), (0.25, 1.0, 1.0), (0.5, 0.0, 1.0), (0.75, 1.0, 1.0), (1.0, 0.0, 1.0)]},
    "split": {"name": "Two-Tone Split", "map_blend": "smooth", "grad_map": [(0.0, 0.0, 1.0), (0.45, 0.0, 1.0), (0.55, 1.0, 1.0), (1.0, 1.0, 1.0)]},
    "tri": {"name": "Tri-Cycle", "map_blend": "smooth", "grad_map": [(0.0, 0.0, 1.0), (0.33, 0.5, 1.0), (0.67, 1.0, 1.0), (1.0, 0.0, 1.0)]},
    "zigzag": {"name": "Alt Contrast", "map_blend": "smooth", "grad_map": [(0.0, 0.08, 1.0), (0.2, 0.95, 1.0), (0.4, 0.12, 1.0), (0.6, 0.88, 1.0), (0.8, 0.18, 1.0), (1.0, 0.08, 1.0)]},
    "ribbon": {"name": "Glow Ribbon", "map_blend": "smooth", "grad_map": [(0.0, 0.0, 0.0), (0.25, 0.2, 1.0), (0.5, 1.0, 1.0), (0.75, 0.2, 1.0), (1.0, 0.0, 0.0)]},
    "comet": {"name": "Soft Pulse Band", "map_blend": "smooth", "grad_map": [(0.0, 0.5, 0.0), (0.35, 0.0, 1.0), (0.65, 1.0, 1.0), (1.0, 0.5, 0.0)]},
    "dual_ribbon": {"name": "Dual Ribbons", "map_blend": "smooth", "grad_map": [(0.0, 0.0, 0.0), (0.2, 0.1, 1.0), (0.4, 0.0, 0.0), (0.5, 0.0, 0.0), (0.7, 0.95, 1.0), (0.9, 0.0, 0.0), (1.0, 0.0, 0.0)]},
    "stepped": {"name": "Stepped Bands", "map_blend": "hard", "grad_map": [(0.0, 0.0, 1.0), (0.33, 0.33, 1.0), (0.67, 0.67, 1.0), (1.0, 1.0, 1.0)]},
}

# Single-entry identity cache for AppConfig.custom_palettes (pointer-checked, zero per-frame scan)
_cp_cache_ref: Any = None
_cp_cache_len: int = -1
_cp_cache_map: Dict[str, Tuple[str, Tuple[StopTuple, ...], Tuple[RgbTuple, ...]]] = {}


def _stops_from_colors(colors: Sequence[RgbTuple]) -> Tuple[StopTuple, ...]:
    n = len(colors)
    if n <= 0:
        return ((0.0, (255, 190, 100)),)
    if n == 1:
        return ((0.0, colors[0]),)
    return tuple((round(i / (n - 1), 4), colors[i]) for i in range(n))


def _colors_from_stops(stops: Sequence[StopTuple]) -> Tuple[RgbTuple, ...]:
    if not stops:
        return ((255, 190, 100),)
    return tuple(c for _, c in stops)


def _parse_raw_stops(raw_stops: Any) -> Tuple[StopTuple, ...]:
    if not isinstance(raw_stops, list):
        return ()
    items: List[StopTuple] = []
    for s in raw_stops[:16]:
        if isinstance(s, dict):
            try:
                pos = round(max(0.0, min(1.0, float(s.get("pos", 0.0)))), 4)
            except Exception:
                pos = 0.0
            rgb = tuple(_coerce_rgb_triplet(s.get("color")))
            items.append((pos, (rgb[0], rgb[1], rgb[2])))
    items.sort(key=lambda x: x[0])
    return tuple(items)


def _parse_raw_colors(raw_colors: Any) -> Tuple[RgbTuple, ...]:
    if not isinstance(raw_colors, list):
        return ()
    out: List[RgbTuple] = []
    for c in raw_colors[:16]:
        rgb = _coerce_rgb_triplet(c)
        out.append((rgb[0], rgb[1], rgb[2]))
    return tuple(out)


def _index_custom_palettes(
    custom_palettes: Optional[Sequence[Dict[str, Any]]],
) -> Dict[str, Tuple[str, Tuple[StopTuple, ...], Tuple[RgbTuple, ...]]]:
    global _cp_cache_ref, _cp_cache_len, _cp_cache_map
    if not custom_palettes:
        return {}
    if custom_palettes is _cp_cache_ref and len(custom_palettes) == _cp_cache_len:
        return _cp_cache_map
    idx: Dict[str, Tuple[str, Tuple[StopTuple, ...], Tuple[RgbTuple, ...]]] = {}
    for entry in custom_palettes:
        if not isinstance(entry, dict):
            continue
        pid = str(entry.get("id") or "").strip()
        if not pid:
            continue
        kind = "palette" if entry.get("kind") == "palette" else "gradient"
        if kind == "palette":
            cols = _parse_raw_colors(entry.get("colors"))
            if not cols:
                st = _parse_raw_stops(entry.get("stops"))
                cols = _colors_from_stops(st) if st else ()
            if cols:
                idx[pid] = ("palette", _stops_from_colors(cols), cols)
        else:
            st = _parse_raw_stops(entry.get("stops"))
            if not st:
                cols = _parse_raw_colors(entry.get("colors"))
                if cols:
                    st = _stops_from_colors(cols)
            if st:
                idx[pid] = ("gradient", st, _colors_from_stops(st))
    _cp_cache_ref = custom_palettes
    _cp_cache_len = len(custom_palettes)
    _cp_cache_map = idx
    return idx


def resolve_color_source(
    palette_id: str,
    source_kind: str,
    stops: Sequence[Any],
    colors: Sequence[Any],
    linked: bool,
    builtin_gradients: Dict[str, Tuple[str, List[StopTuple]]],
    custom_palettes: Optional[Sequence[Dict[str, Any]]] = None,
) -> Tuple[str, Tuple[StopTuple, ...], Tuple[RgbTuple, ...]]:
    """Resolve a linked or inline gradient/palette to `(kind, stops_tuple, colors_tuple)`."""
    want_kind = "palette" if source_kind == "palette" else "gradient"
    pid = str(palette_id or "").strip()
    if linked and pid and pid != "custom":
        cmap = _index_custom_palettes(custom_palettes)
        hit = cmap.get(pid)
        if hit is not None:
            return (want_kind, hit[1], hit[2])
        if pid in BUILTIN_DISCRETE_PALETTES:
            cols = tuple(BUILTIN_DISCRETE_PALETTES[pid][1])
            return (want_kind, _stops_from_colors(cols), cols)
        if pid in builtin_gradients:
            st = tuple(builtin_gradients[pid][1])
            return (want_kind, st, _colors_from_stops(st))

    if want_kind == "palette":
        inline_cols = tuple(
            (int(c[0]), int(c[1]), int(c[2]))
            for c in colors[:16]
            if isinstance(c, (list, tuple)) and len(c) >= 3
        )
        if inline_cols:
            return ("palette", _stops_from_colors(inline_cols), inline_cols)
        if stops:
            st = tuple(
                sorted(
                    (
                        (round(max(0.0, min(1.0, float(s.pos))), 4), (int(s.color[0]), int(s.color[1]), int(s.color[2])))
                        for s in stops[:16]
                    ),
                    key=lambda x: x[0],
                )
            )
            return ("palette", st, _colors_from_stops(st))
        cols = tuple(BUILTIN_DISCRETE_PALETTES["pal_christmas"][1])
        return ("palette", _stops_from_colors(cols), cols)

    if stops:
        st = tuple(
            sorted(
                (
                    (round(max(0.0, min(1.0, float(s.pos))), 4), (int(s.color[0]), int(s.color[1]), int(s.color[2])))
                    for s in stops[:16]
                ),
                key=lambda x: x[0],
            )
        )
        return ("gradient", st, _colors_from_stops(st))
    _, preset = builtin_gradients.get(pid, builtin_gradients["sunset"])
    st = tuple(preset)
    return ("gradient", st, _colors_from_stops(st))


@lru_cache(maxsize=256)
def _build_grad_map_lut_256(
    map_stops: Tuple[MapStopTuple, ...],
    blend: str,
) -> Tuple[Tuple[float, float], ...]:
    if not map_stops:
        return tuple((i / 255.0, 1.0) for i in range(256))
    if len(map_stops) == 1:
        _, v, a = map_stops[0]
        return ((v, a),) * 256
    n = len(map_stops)
    out: List[Tuple[float, float]] = []
    for i in range(256):
        u = i / 255.0
        if u <= map_stops[0][0]:
            out.append((map_stops[0][1], map_stops[0][2]))
            continue
        if u >= map_stops[-1][0]:
            out.append((map_stops[-1][1], map_stops[-1][2]))
            continue
        seg = 0
        while seg + 1 < n and map_stops[seg + 1][0] < u:
            seg += 1
        p0, v0, a0 = map_stops[seg]
        p1, v1, a1 = map_stops[seg + 1]
        span = p1 - p0
        f = 0.0 if span <= 1e-6 else (u - p0) / span
        if blend == "hard":
            f = 0.0 if f < 0.5 else 1.0
        elif blend == "smooth":
            f = 0.5 - 0.5 * math.cos(f * math.pi)
        out.append((v0 + (v1 - v0) * f, a0 + (a1 - a0) * f))
    return tuple(out)


@lru_cache(maxsize=256)
def _compile_tokens(tokens: Tuple[str, ...]) -> Tuple[Tuple[int, Tuple[int, ...]], ...]:
    """Compile token strings into fast integer-tagged tuples: 0=gap, 1=idx, 2=any, 3=subset."""
    out: List[Tuple[int, Tuple[int, ...]]] = []
    for raw in tokens:
        t = _sanitize_pattern_token(raw)
        if t == "_":
            out.append((0, ()))
        elif t == "?":
            out.append((2, ()))
        elif t.startswith("?"):
            opts = tuple(int(x) for x in t[1:].split(",") if x.isdigit())
            out.append((3, opts) if opts else (2, ()))
        else:
            out.append((1, (int(t),)))
    return tuple(out) if out else ((1, (0,)), (1, (1,)))


def _hash_u32(a: int, b: int, c: int, d: int) -> int:
    x = ((a & 0xFFFFFFFF) * 0x9E3779B1) & 0xFFFFFFFF
    x ^= ((b & 0xFFFFFFFF) * 0x85EBCA77) & 0xFFFFFFFF
    x = (((x >> 13) ^ x) * 0xC2B2AE3D) & 0xFFFFFFFF
    x ^= ((c & 0xFFFFFFFF) * 0x27D4EB2F) & 0xFFFFFFFF
    x ^= (d & 0xFFFFFFFF)
    x = (((x >> 16) ^ x) * 0x45D9F3B) & 0xFFFFFFFF
    return ((x >> 16) ^ x) & 0xFFFFFFFF


def _default_layer_from_cfx(cfg: ColorFxConfig) -> PatternLayer:
    blink_cfg = cfg.blink.model_copy(deep=True) if getattr(cfg, "blink", None) is not None else BlinkConfig()
    if blink_cfg.enabled and cfg.speed <= 1e-6:
        anim = "blink"
    elif cfg.speed <= 1e-6:
        anim = "static"
    else:
        anim = "scroll"
    return PatternLayer(
        id="ly_default",
        name="Base",
        enabled=True,
        source_kind=cfg.source_kind,
        palette_id=cfg.palette_id,
        linked=(cfg.palette_id != "custom" and not cfg.stops and not cfg.colors),
        stops=list(cfg.stops),
        colors=[list(c) for c in cfg.colors],
        blend=cfg.blend,
        color_space=cfg.color_space,
        preset="cycle" if cfg.source_kind == "palette" else "sweep",
        tokens=["0", "1", "2", "3"],
        grad_map=[GradientMapStop(pos=0.0, val=0.0, alpha=1.0), GradientMapStop(pos=1.0, val=1.0, alpha=1.0)],
        anim=anim,
        speed=cfg.speed,
        scale=cfg.scale,
        offset=cfg.offset,
        intensity=max(0.05, min(1.0, cfg.intensity)),
        reverse=cfg.reverse,
        mirror=cfg.mirror,
        blink=blink_cfg,
        opacity=1.0,
        blend_mode="normal",
    )


class StatefulBlinkEngine:
    """Frame-rate-independent per-pixel stateful fade-off / stay-off / fade-on blink engine.

    Every LED starts fully ON (`target_on=1, level=1.0`). Settled ON LEDs (`level >= 0.999`)
    have an `off_chance` %/sec probability of beginning to fade OFF and staying OFF; settled
    OFF LEDs (`level <= 0.001`) have an `on_chance` %/sec probability of fading back ON.
    Fade transitions ramp linearly at `0.75 / speed` seconds and output C2 quintic smootherstep.
    """

    def __init__(self, *, max_keys: int = 256, stale_sec: float = 10.0, seed: Optional[int] = None) -> None:
        self._lock = threading.Lock()
        self._max_keys = max(16, int(max_keys))
        self._stale_sec = float(stale_sec)
        self._rng = np.random.default_rng(seed)
        # state_key -> (target_on: uint8[N], level: float32[N], lum: float32[N], last_t: float)
        self._states: Dict[str, Tuple[np.ndarray, np.ndarray, np.ndarray, float]] = {}

    def reset(self, state_key: Optional[str] = None, *, seed: Optional[int] = None) -> None:
        with self._lock:
            if state_key is None:
                self._states.clear()
            else:
                self._states.pop(state_key, None)
            if seed is not None:
                self._rng = np.random.default_rng(seed)

    @staticmethod
    def _step_prob(chance_pct: float, dt: float) -> float:
        c = max(0.0, min(100.0, float(chance_pct)))
        if c <= 0.0 or dt <= 0.0:
            return 0.0
        if c >= 99.99:
            return 1.0
        return 1.0 - ((1.0 - c * 0.01) ** dt)

    @staticmethod
    def _quintic(lvl: np.ndarray) -> np.ndarray:
        return (lvl * lvl * lvl * (lvl * (lvl * np.float32(6.0) - np.float32(15.0)) + np.float32(10.0))).astype(
            np.float32, copy=False
        )

    def step(
        self,
        state_key: str,
        count: int,
        t_sec: float,
        off_chance: float = 3.0,
        on_chance: float = 15.0,
        on_speed: float = 1.0,
        off_speed: float = 1.0,
    ) -> np.ndarray:
        if count <= 0:
            return np.zeros(0, dtype=np.float32)
        key = str(state_key or "default")
        t_now = float(t_sec)

        with self._lock:
            entry = self._states.get(key)
            if entry is None or len(entry[0]) != count or (t_now - entry[3]) > self._stale_sec:
                if len(self._states) >= self._max_keys and key not in self._states:
                    stale_keys = [k for k, v in self._states.items() if (t_now - v[3]) > 60.0]
                    for sk in stale_keys:
                        self._states.pop(sk, None)
                    while len(self._states) >= self._max_keys:
                        oldest = min(self._states.items(), key=lambda kv: kv[1][3])[0]
                        self._states.pop(oldest, None)
                target_on = np.ones(count, dtype=np.uint8)
                level = np.ones(count, dtype=np.float32)
                lum = np.ones(count, dtype=np.float32)
                self._states[key] = (target_on, level, lum, t_now)
                return lum

            target_on, level, lum, last_t = entry
            dt = t_now - last_t
            if dt <= 1e-9:
                if dt < -0.5:
                    self._states[key] = (target_on, level, lum, t_now)
                return lum

            dt_step = min(dt, 0.25)
            p_off = self._step_prob(off_chance, dt_step)
            p_on = self._step_prob(on_chance, dt_step)

            if p_off > 0.0 or p_on > 0.0:
                settled_on = (target_on == 1) & (level >= np.float32(0.999))
                settled_off = (target_on == 0) & (level <= np.float32(0.001))
                if p_off > 0.0 and bool(np.any(settled_on)):
                    if p_off >= 1.0:
                        target_on[settled_on] = 0
                    else:
                        idx_on = np.flatnonzero(settled_on)
                        flips = self._rng.random(len(idx_on)) < p_off
                        if bool(np.any(flips)):
                            target_on[idx_on[flips]] = 0
                if p_on > 0.0 and bool(np.any(settled_off)):
                    if p_on >= 1.0:
                        target_on[settled_off] = 1
                    else:
                        idx_off = np.flatnonzero(settled_off)
                        flips = self._rng.random(len(idx_off)) < p_on
                        if bool(np.any(flips)):
                            target_on[idx_off[flips]] = 1

            t_on = 0.75 / max(0.1, min(20.0, float(on_speed)))
            t_off = 0.75 / max(0.1, min(20.0, float(off_speed)))
            step_up = np.float32(dt_step / t_on)
            step_dn = np.float32(dt_step / t_off)

            rising = (target_on == 1) & (level < np.float32(1.0))
            if bool(np.any(rising)):
                level[rising] = np.minimum(np.float32(1.0), level[rising] + step_up)
            falling = (target_on == 0) & (level > np.float32(0.0))
            if bool(np.any(falling)):
                level[falling] = np.maximum(np.float32(0.0), level[falling] - step_dn)

            lum = self._quintic(level)
            self._states[key] = (target_on, level, lum, t_now)
            return lum


STATEFUL_BLINK = StatefulBlinkEngine()


def _eval_token_rgba(
    tok_idx: int,
    compiled: Tuple[Tuple[int, Tuple[int, ...]], ...],
    n_tok: int,
    cols_f: Tuple[Tuple[float, float, float], ...],
    n_col: int,
    idx_shift_i: int,
    idx_shift_f: float,
    epoch: int,
    seed: int,
) -> Tuple[float, float, float, float]:
    tag, arg = compiled[tok_idx % n_tok]
    if tag == 0:
        return (0.0, 0.0, 0.0, 0.0)
    if tag == 1:
        base_i = arg[0]
    elif tag == 2:
        base_i = _hash_u32(tok_idx, epoch, seed, 0x51F15E) % n_col
    else:
        base_i = arg[_hash_u32(tok_idx, epoch, seed, 0xA34131) % len(arg)]
    if idx_shift_f <= 1e-4:
        r, g, b = cols_f[(base_i + idx_shift_i) % n_col]
        return (r, g, b, 1.0)
    r0, g0, b0 = cols_f[(base_i + idx_shift_i) % n_col]
    r1, g1, b1 = cols_f[(base_i + idx_shift_i + 1) % n_col]
    return (r0 + (r1 - r0) * idx_shift_f, g0 + (g1 - g0) * idx_shift_f, b0 + (b1 - b0) * idx_shift_f, 1.0)


def _anim_brightness(
    anim: str,
    ub: float,
    t_sec: float,
    speed: float,
    depth: float,
    dir_sign: float,
    hashes: Sequence[Tuple[float, float, float]],
    p: int,
) -> float:
    if speed <= 1e-6 or anim in ("static", "blink", "scroll", "bounce", "wave", "cycle"):
        return 1.0
    floor_v = max(0.0, 1.0 - depth)
    span = 1.0 - floor_v
    if anim == "breathe":
        w = 0.5 - 0.5 * math.cos(t_sec * speed * 0.35 * math.tau)
        w = w * w * (3.0 - 2.0 * w)
        return floor_v + span * w
    if anim == "pulse":
        w = 0.5 - 0.5 * math.cos((t_sec * speed * 0.45 * dir_sign - ub * 1.4) * math.tau)
        w = w * w * (3.0 - 2.0 * w)
        return floor_v + span * w
    if anim == "twinkle":
        h1, h2, _ = hashes[p]
        s = 0.5 + 0.5 * math.sin(t_sec * speed * (1.2 + 2.2 * h2) + h1 * math.tau)
        return floor_v + span * (s * s)
    if anim == "strobe":
        ph = (t_sec * speed * 1.8) % 1.0
        duty = 0.25 + 0.35 * (1.0 - depth)
        return 1.0 if ph < duty else floor_v
    return 1.0


def _composite_pixel(
    dr: float, dg: float, db: float,
    sr: float, sg: float, sb: float,
    sa: float,
    blend_mode: str,
) -> Tuple[float, float, float]:
    if sa <= 1e-5:
        if blend_mode == "mask":
            return (0.0, 0.0, 0.0)
        return (dr, dg, db)
    if blend_mode == "normal":
        inv = 1.0 - sa
        return (dr * inv + sr * sa, dg * inv + sg * sa, db * inv + sb * sa)
    if blend_mode == "add":
        return (min(1.0, dr + sr * sa), min(1.0, dg + sg * sa), min(1.0, db + sb * sa))
    if blend_mode == "screen":
        return (1.0 - (1.0 - dr) * (1.0 - sr * sa), 1.0 - (1.0 - dg) * (1.0 - sg * sa), 1.0 - (1.0 - db) * (1.0 - sb * sa))
    if blend_mode == "multiply":
        inv = 1.0 - sa
        return (dr * (inv + sr * sa), dg * (inv + sg * sa), db * (inv + sb * sa))
    if blend_mode == "max":
        return (max(dr, sr * sa), max(dg, sg * sa), max(db, sb * sa))
    if blend_mode == "subtract":
        return (max(0.0, dr - sr * sa), max(0.0, dg - sg * sa), max(0.0, db - sb * sa))
    if blend_mode == "mask":
        lum = (0.299 * sr + 0.587 * sg + 0.114 * sb) * sa
        return (dr * lum, dg * lum, db * lum)
    inv = 1.0 - sa
    return (dr * inv + sr * sa, dg * inv + sg * sa, db * inv + sb * sa)


def render_pattern_samples(
    count: int,
    t_sec: float,
    cfg: ColorFxConfig,
    *,
    builtin_gradients: Dict[str, Tuple[str, List[StopTuple]]],
    build_lut_fn: Callable[[Tuple[StopTuple, ...], str, str], Tuple[Tuple[float, float, float], ...]],
    sample_lut_fn: Callable[[Tuple[Tuple[float, float, float], ...], float], Tuple[float, float, float]],
    pixel_hashes_fn: Callable[[int], Tuple[Tuple[float, float, float], ...]],
    custom_palettes: Optional[Sequence[Dict[str, Any]]] = None,
    state_key: str = "",
) -> List[Tuple[float, float, float]]:
    """Render the stacked multi-layer `pattern` effect into normalized `[0, 1]` sRGB floats."""
    if count <= 0:
        return []
    layers = cfg.layers if cfg.layers else [_default_layer_from_cfx(cfg)]
    acc: List[List[float]] = [[0.0, 0.0, 0.0] for _ in range(count)]
    denom = float(count - 1) if count > 1 else 1.0
    tau = math.tau
    hashes: Optional[Tuple[Tuple[float, float, float], ...]] = None

    for li, layer in enumerate(layers):
        if not layer.enabled:
            continue
        opacity = max(0.0, min(1.0, float(layer.opacity)))
        bmode = layer.blend_mode
        if opacity <= 1e-4 and bmode != "mask":
            continue

        anim = layer.anim
        blink_cfg = getattr(layer, "blink", None)
        blink_active = (anim == "blink") or bool(blink_cfg is not None and blink_cfg.enabled)
        blink_lum: Optional[np.ndarray] = None
        if blink_active:
            bc = blink_cfg if blink_cfg is not None else BlinkConfig(enabled=True)
            b_key = f"{state_key or 'pat'}:ly{li}:{layer.id or li}"
            blink_lum = STATEFUL_BLINK.step(
                b_key,
                count,
                t_sec,
                off_chance=bc.off_chance,
                on_chance=bc.on_chance,
                on_speed=bc.on_speed,
                off_speed=bc.off_speed,
            )

        speed = 0.0 if anim in ("static", "blink") else max(0.0, float(layer.speed))
        depth = max(0.05, min(1.0, float(layer.intensity)))
        dir_sign = -1.0 if layer.reverse else 1.0
        mirror = bool(layer.mirror)
        offset = float(layer.offset) % 1.0
        need_bri = anim in ("breathe", "pulse", "twinkle", "strobe") and speed > 1e-6
        if anim == "twinkle" and hashes is None:
            hashes = pixel_hashes_fn(count)

        kind, stops, colors = resolve_color_source(
            layer.palette_id,
            layer.source_kind,
            layer.stops,
            layer.colors,
            bool(layer.linked),
            builtin_gradients,
            custom_palettes,
        )

        if kind == "palette":
            cols_f = tuple((c[0] / 255.0, c[1] / 255.0, c[2] / 255.0) for c in colors)
            n_col = len(cols_f)
            compiled = _compile_tokens(tuple(layer.tokens))
            n_tok = len(compiled)
            block = max(1.0, float(layer.block_size))
            soft = max(0.0, min(1.0, float(layer.softness)))
            half_edge = 0.5 * soft
            r_hold = float(layer.random_hold)
            epoch = math.floor(t_sec / r_hold) if r_hold > 0.0 else 0
            seed = int(layer.random_seed)

            if anim == "cycle" and speed > 1e-6:
                sh_val = t_sec * speed * 1.15 * dir_sign
                idx_shift_i = math.floor(sh_val)
                idx_shift_f = sh_val - idx_shift_i
            else:
                idx_shift_i = 0
                idx_shift_f = 0.0

            tok_shift = offset * n_tok
            if anim == "scroll" and speed > 1e-6:
                tok_shift += t_sec * speed * 2.2 * dir_sign
            elif anim == "bounce" and speed > 1e-6:
                amp = max(1.0, (count / block) * 0.45 * depth + n_tok * 0.5)
                tok_shift += math.sin(t_sec * speed * 0.25 * tau * dir_sign) * amp

            wave_on = anim == "wave" and speed > 1e-6
            wave_amp = (0.6 + 2.4 * depth) * (n_tok * 0.35 + 0.5)
            wave_ph = t_sec * speed * 0.5 * tau * dir_sign
            half_px = (count - 1) * 0.5

            for p in range(count):
                px = (half_px - abs(p - half_px)) if (mirror and count > 1) else float(p)
                ub = (px / denom) if count > 1 else 0.5
                pos = px / block - tok_shift
                if wave_on:
                    pos += math.sin(ub * tau * 1.5 - wave_ph) * wave_amp
                ti = math.floor(pos)
                frac = pos - ti
                sr, sg, sb, sa = _eval_token_rgba(
                    ti, compiled, n_tok, cols_f, n_col, idx_shift_i, idx_shift_f, epoch, seed
                )
                if half_edge > 1e-4:
                    if frac < half_edge:
                        f = 0.5 + 0.5 * (frac / half_edge)
                        pr, pg, pb, pa = _eval_token_rgba(
                            ti - 1, compiled, n_tok, cols_f, n_col, idx_shift_i, idx_shift_f, epoch, seed
                        )
                        sr = pr + (sr - pr) * f
                        sg = pg + (sg - pg) * f
                        sb = pb + (sb - pb) * f
                        sa = pa + (sa - pa) * f
                    elif frac > 1.0 - half_edge:
                        f = 0.5 + 0.5 * ((1.0 - frac) / half_edge)
                        nr, ng, nb, na = _eval_token_rgba(
                            ti + 1, compiled, n_tok, cols_f, n_col, idx_shift_i, idx_shift_f, epoch, seed
                        )
                        sr = nr + (sr - nr) * f
                        sg = ng + (sg - ng) * f
                        sb = nb + (sb - nb) * f
                        sa = na + (sa - na) * f
                if need_bri and sa > 1e-5:
                    bm = _anim_brightness(anim, ub, t_sec, speed, depth, dir_sign, hashes or (), p)
                    sr *= bm
                    sg *= bm
                    sb *= bm
                if blink_lum is not None and sa > 1e-5:
                    bl = float(blink_lum[p])
                    sr *= bl
                    sg *= bl
                    sb *= bl
                dr, dg, db = acc[p]
                nr, ng, nb = _composite_pixel(dr, dg, db, sr, sg, sb, sa * opacity, bmode)
                acc[p][0], acc[p][1], acc[p][2] = nr, ng, nb
        else:
            src_blend = layer.blend if layer.blend in ("smooth", "linear", "hard") else "smooth"
            cspace = layer.color_space if layer.color_space in ("rgb", "hsv", "oklab") else "rgb"
            src_lut = build_lut_fn(stops, src_blend, cspace)
            c_first = stops[0][1]
            c_last = stops[-1][1]
            ends_match = (abs(c_first[0] - c_last[0]) + abs(c_first[1] - c_last[1]) + abs(c_first[2] - c_last[2])) <= 12
            seamless_fold = (src_blend != "hard") and (not ends_match) and (len(stops) > 1)

            if layer.grad_map:
                gm_tuple: Tuple[MapStopTuple, ...] = tuple(
                    (round(float(s.pos), 4), round(float(s.val), 4), round(float(s.alpha), 4))
                    for s in layer.grad_map
                )
            else:
                preset_def = GRADIENT_PATTERN_PRESETS.get(layer.preset, GRADIENT_PATTERN_PRESETS["sweep"])
                gm_tuple = tuple(preset_def["grad_map"])
            m_blend = layer.map_blend if layer.map_blend in ("smooth", "linear", "hard") else "smooth"
            gm_lut = _build_grad_map_lut_256(gm_tuple, m_blend)
            gm_ends_match = (
                abs(gm_tuple[0][1] - gm_tuple[-1][1]) <= 0.04 and abs(gm_tuple[0][2] - gm_tuple[-1][2]) <= 0.04
            ) if gm_tuple else True
            gm_fold = (m_blend != "hard") and (not gm_ends_match) and (len(gm_tuple) > 1)

            scale = max(0.1, float(layer.scale))
            phase = offset
            if anim == "scroll" and speed > 1e-6:
                phase += t_sec * speed * 0.25 * dir_sign
            elif anim == "bounce" and speed > 1e-6:
                phase += math.sin(t_sec * speed * 0.22 * tau * dir_sign) * (0.45 * depth)
            cycle_shift = (t_sec * speed * 0.22 * dir_sign) if (anim == "cycle" and speed > 1e-6) else 0.0
            wave_on = anim == "wave" and speed > 1e-6
            wave_ph = t_sec * speed * 0.55 * dir_sign
            is_static_span = (
                anim in ("static", "blink", "breathe", "pulse", "twinkle", "cycle", "strobe") or speed <= 1e-6
            ) and scale <= 1.0 and offset <= 1e-6

            for p in range(count):
                ub = (p / denom) if count > 1 else 0.5
                if mirror:
                    ub = 1.0 - abs(2.0 * ub - 1.0)
                if is_static_span:
                    u = max(0.0, min(1.0, ub * scale))
                else:
                    u_raw = ub * scale - phase
                    if wave_on:
                        u_raw += (
                            0.22 * math.sin(ub * scale * tau + wave_ph)
                            + 0.14 * math.sin(ub * scale * 1.73 * tau - wave_ph * 1.31 + 1.1)
                        ) * depth
                    w = u_raw % 1.0
                    u = (1.0 - abs(2.0 * w - 1.0)) if gm_fold else w
                gx = u * 255.0
                gi = int(gx)
                gf = gx - gi
                if gi >= 255 or gf <= 0.0:
                    sv, sa = gm_lut[255 if gi >= 255 else gi]
                else:
                    v0, a0 = gm_lut[gi]
                    v1, a1 = gm_lut[gi + 1]
                    sv = v0 + (v1 - v0) * gf
                    sa = a0 + (a1 - a0) * gf
                if cycle_shift != 0.0:
                    cw = (sv + cycle_shift) % 1.0
                    sv = (1.0 - abs(2.0 * cw - 1.0)) if seamless_fold else cw
                sr, sg, sb = sample_lut_fn(src_lut, sv)
                if need_bri and sa > 1e-5:
                    bm = _anim_brightness(anim, ub, t_sec, speed, depth, dir_sign, hashes or (), p)
                    sr *= bm
                    sg *= bm
                    sb *= bm
                if blink_lum is not None and sa > 1e-5:
                    bl = float(blink_lum[p])
                    sr *= bl
                    sg *= bl
                    sb *= bl
                dr, dg, db = acc[p]
                nr, ng, nb = _composite_pixel(dr, dg, db, sr, sg, sb, sa * opacity, bmode)
                acc[p][0], acc[p][1], acc[p][2] = nr, ng, nb

    return [(row[0], row[1], row[2]) for row in acc]
