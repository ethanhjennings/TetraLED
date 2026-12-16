"""Effect Studio Store, Segment Modifiers & Multi-Layer Shader Compositor.

Powers reusable `CustomEffectDef` presets shared identically across:
- Standalone **Effect Studio** tab (layers, segment bounds/mirror/grouping, live shader editor, sliders)
- **Home tab** (Global room mode, Groups, Individual Lights, and Scenes)
- **Sequencer** timeline (`effect_type == "custom_effect"` or "Edit in Effect Studio" from AI clips)
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import threading
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

from .models import (
    CustomEffectDef,
    EffectLayerDef,
    EffectSegmentConfig,
    ShaderParamSpec,
    TimelinePalette,
)
from .sequencer_effects import (
    ShaderStateBox,
    _apply_palette_grading,
    _apply_spatial_blur,
    _render_effect_core,
    active_palette_array,
    blend_layers,
    eval_ai_shader,
    project_coords,
)

logger = logging.getLogger(__name__)


def apply_segment_modifiers(
    u_1d: np.ndarray,
    seg: EffectSegmentConfig,
) -> Tuple[np.ndarray, np.ndarray]:
    """Apply segment bounds, reverse, mirror, offset, grouping, and spacing.

    Returns:
        (u_mod (N,) float32 in [0, 1], seg_mask (N,) float32 in [0, 1])
    """
    n = u_1d.shape[0]
    if n <= 0:
        return u_1d, np.zeros(0, dtype=np.float32)

    s_lo = max(0.0, min(1.0, float(seg.start_pct)))
    s_hi = max(s_lo, min(1.0, float(seg.end_pct)))
    span = s_hi - s_lo

    if span <= 1e-4:
        return np.zeros(n, dtype=np.float32), np.zeros(n, dtype=np.float32)

    mask = ((u_1d >= s_lo - 1e-5) & (u_1d <= s_hi + 1e-5)).astype(np.float32)
    u_loc = np.clip((u_1d - s_lo) / span, 0.0, 1.0).astype(np.float32)

    if seg.reverse:
        u_loc = 1.0 - u_loc
    if seg.mirror:
        u_loc = 1.0 - np.abs(u_loc * 2.0 - 1.0)
    if abs(float(seg.offset)) > 1e-4:
        u_loc = np.mod(u_loc + float(seg.offset), 1.0).astype(np.float32)

    grp = max(1, int(seg.grouping))
    spc = max(0, int(seg.spacing))
    if grp > 1 or spc > 0:
        idx = np.arange(n, dtype=np.int32)
        stride = grp + spc
        pos_in_stride = idx % stride
        if spc > 0:
            mask *= (pos_in_stride < grp).astype(np.float32)
        if grp > 1:
            # Quantize u cleanly per pixel group while keeping smooth continuous center sampling
            group_id = idx // stride
            total_groups = max(1, (n + stride - 1) // stride)
            u_loc = np.clip((group_id.astype(np.float32) + 0.5) / float(total_groups), 0.0, 1.0)
            if seg.reverse:
                u_loc = 1.0 - u_loc
            if seg.mirror:
                u_loc = 1.0 - np.abs(u_loc * 2.0 - 1.0)
            if abs(float(seg.offset)) > 1e-4:
                u_loc = np.mod(u_loc + float(seg.offset), 1.0).astype(np.float32)

    return u_loc, mask


def render_custom_effect(
    effect_def: CustomEffectDef,
    u_1d: np.ndarray,
    xyz: np.ndarray,
    t_ms: float,
    local_t: float,
    progress: float,
    duration_sec: float,
    fps: int,
    audio: Dict[str, Any],
    video: Optional[Dict[str, Any]] = None,
    prev_rgb: Optional[np.ndarray] = None,
    state_store: Optional[Dict[str, ShaderStateBox]] = None,
    state_prefix: str = "studio",
    extra_ctx: Optional[Dict[str, Any]] = None,
    param_overrides: Optional[Dict[str, Any]] = None,
    model_name: str = "",
) -> Tuple[np.ndarray, np.ndarray]:
    """Composite all enabled layers of a `CustomEffectDef` -> (rgb (N,3), alpha (N,1)) in float32 [0,1]."""
    n = u_1d.shape[0]
    if n <= 0:
        return np.zeros((0, 3), dtype=np.float32), np.zeros((0, 1), dtype=np.float32)

    t_sec = float(t_ms) / 1000.0
    if extra_ctx is not None and "frame_idx_override" in extra_ctx:
        frame_idx = int(extra_ctx["frame_idx_override"])
    else:
        frame_idx = int(round(t_sec * float(fps)))

    # Resolve top-level exposed slider values: defaults -> effect saved values -> caller overrides
    slider_vals: Dict[str, Any] = {}
    for sp in effect_def.sliders:
        slider_vals[sp.id] = sp.default
    if effect_def.slider_values:
        slider_vals.update(effect_def.slider_values)
    if param_overrides:
        for k, v in param_overrides.items():
            if k != "custom_effect_id":
                slider_vals[k] = v

    canvas = np.zeros((n, 3), dtype=np.float32)
    any_enabled = False

    for li, layer in enumerate(effect_def.layers):
        if not layer.enabled:
            continue
        any_enabled = True
        lid = layer.id or f"L{li}"
        seg = layer.segment
        is_default_seg = (
            seg.start_pct <= 1e-4
            and seg.end_pct >= 1.0 - 1e-4
            and not seg.mirror
            and not seg.reverse
            and seg.grouping <= 1
            and seg.spacing <= 0
            and abs(float(seg.offset)) <= 1e-4
        )
        if is_default_seg:
            u_seg = u_1d
            seg_mask = None
        else:
            u_seg, seg_mask = apply_segment_modifiers(u_1d, seg)
        if layer.buffer_style == "default_1d":
            u = u_seg
            v = xyz[:, 1]
            x, y, z = xyz[:, 0], xyz[:, 1], xyz[:, 2]
        else:
            u, v, x, y, z = project_coords(u_seg, xyz, layer.buffer_style)
        pal_arr = active_palette_array(layer.palette)

        layer_t = local_t * max(0.05, float(layer.speed))
        s_key = f"{state_prefix}:{effect_def.id}:{lid}"
        sbox: Optional[ShaderStateBox] = None
        last_arr: Optional[np.ndarray] = None
        if state_store is not None:
            sbox = state_store.get(s_key)
            if sbox is None:
                sbox = ShaderStateBox()
                state_store[s_key] = sbox
            prev_stored = sbox.get("__last_rgb")
            if isinstance(prev_stored, np.ndarray) and prev_stored.shape == (n, 3):
                last_arr = prev_stored

        layer_prev = canvas if li > 0 else (prev_rgb if prev_rgb is not None else canvas)

        if layer.source_kind == "shader" and layer.shader_code.strip():
            # Merge layer params + exposed top-level sliders so shaders see both cleanly
            merged_p = dict(layer.params or {})
            merged_p.update(slider_vals)
            try:
                rgb = eval_ai_shader(
                    code=layer.shader_code,
                    x=x, y=y, z=z, u=u, v=v,
                    t_sec=t_sec * max(0.05, float(layer.speed)),
                    local_t=layer_t,
                    progress=progress,
                    duration_sec=duration_sec,
                    frame_idx=frame_idx,
                    fps=fps,
                    pal_arr=pal_arr,
                    slider_values=merged_p,
                    audio_state=audio,
                    model_name=model_name or effect_def.name,
                    video_state=video,
                    prev_rgb=layer_prev,
                    last_rgb=last_arr,
                    state_box=sbox,
                    extra_ctx=extra_ctx,
                )
            except Exception:
                pulse = 0.25 + 0.15 * float(np.sin(t_sec * 6.0))
                rgb = np.broadcast_to(np.array([pulse, pulse * 0.35, 0.0], dtype=np.float32), (n, 3)).copy()
        else:
            merged_p = dict(layer.params or {})
            # Allow top-level sliders with matching parameter IDs to control built-in layers too!
            for k, v_ov in slider_vals.items():
                if k in merged_p or k in ("speed", "intensity", "scale", "depth", "density", "sparkle"):
                    merged_p[k] = v_ov
            rgb = _render_effect_core(
                effect_type=layer.effect_type or "plasma",
                params=merged_p,
                u=u, v=v, x=x, y=y, z=z,
                t_sec=t_sec * max(0.05, float(layer.speed)),
                local_t=layer_t,
                progress=progress,
                duration_sec=duration_sec,
                frame_idx=frame_idx,
                fps=fps,
                pal_arr=pal_arr,
                audio=audio,
                clip=None,
                model_name=model_name or effect_def.name,
                video=video,
                prev_rgb=layer_prev,
                last_rgb=last_arr,
                state_box=sbox,
                extra_ctx=extra_ctx,
            )

        if sbox is not None and rgb.nbytes <= 32768:
            try:
                sbox["__last_rgb"] = rgb
            except Exception:
                pass

        pal = layer.palette
        if (
            abs(pal.brightness - 1.0) > 1e-3
            or abs(pal.contrast) > 1e-3
            or abs(pal.hue_shift) > 1e-3
            or abs(pal.saturation - 1.0) > 1e-3
            or pal.sparkle > 1e-4
            or pal.music_sparkle
        ):
            rgb = _apply_palette_grading(rgb, pal, t_sec, audio)
        if layer.blur > 0.01:
            rgb = _apply_spatial_blur(rgb, layer.blur)

        op = max(0.0, min(1.0, float(layer.opacity)))
        if seg_mask is None and op >= 0.999 and li == 0 and layer.blend_mode in ("normal", "override"):
            canvas = rgb
        else:
            layer_alpha = (
                np.full((n, 1), op, dtype=np.float32)
                if seg_mask is None
                else (seg_mask * op)[:, None]
            )
            if li == 0 and layer.blend_mode in ("normal", "override"):
                canvas = rgb * layer_alpha
            else:
                canvas = blend_layers(canvas, rgb, layer_alpha, layer.blend_mode)

    if not any_enabled:
        return np.zeros((n, 3), dtype=np.float32), np.zeros((n, 1), dtype=np.float32)

    return np.clip(canvas, 0.0, 1.0).astype(np.float32), np.ones((n, 1), dtype=np.float32)


def build_starter_custom_effects() -> List[CustomEffectDef]:
    """Curated Effect & Shader Studio starter presets seeded on first launch."""
    now = time.time()
    return [
        CustomEffectDef(
            id="studio_aurora_ocean",
            name="Aurora Ocean Stack",
            description="Pacifica deep ocean base layered with volumetric 3D Aurora curtains and diamond twinkles.",
            category="Multi-Layer",
            accent_color="#2effb8",
            layers=[
                EffectLayerDef(
                    id="l_ocean",
                    name="Pacifica Base",
                    source_kind="builtin",
                    effect_type="pacifica",
                    params={"speed": 1.0, "whitecaps": 0.35, "depth": 0.7, "use_palette": False},
                    palette=TimelinePalette(
                        colors=["#001a4d", "#0066cc", "#00d4ff", "#00ffaa", "#ffffff", "#6e44ff", "#00b894", "#a0f0ff"],
                        active=[0, 1, 2, 3],
                    ),
                    blend_mode="normal",
                    opacity=1.0,
                ),
                EffectLayerDef(
                    id="l_aurora",
                    name="3D Aurora Curtains",
                    source_kind="builtin",
                    effect_type="aurora",
                    params={"speed": 0.85, "intensity": 1.6, "shimmer": 0.4},
                    palette=TimelinePalette(
                        colors=["#00ff87", "#00e1ff", "#6e44ff", "#c44dff", "#00b894", "#0984e3", "#e0ffff", "#ff66cc"],
                        active=[0, 1, 2, 3],
                    ),
                    blend_mode="screen",
                    buffer_style="per_preview_3d",
                    opacity=0.72,
                ),
                EffectLayerDef(
                    id="l_stars",
                    name="Diamond Sparkles",
                    source_kind="builtin",
                    effect_type="colortwinkles",
                    params={"speed": 1.3, "density": 0.28, "sharpness": 3.2},
                    palette=TimelinePalette(
                        colors=["#ffffff", "#c7f2ff", "#80ffdb", "#e0c3fc", "#ffffff", "#ffffff", "#ffffff", "#ffffff"],
                        active=[0, 1, 2],
                    ),
                    blend_mode="add",
                    opacity=0.55,
                ),
            ],
            sliders=[
                ShaderParamSpec(id="speed", label="Flow Speed", type="slider", min=0.2, max=4.0, step=0.05, default=1.0, unit="x"),
            ],
            slider_values={"speed": 1.0},
            created_at=now,
            updated_at=now,
        ),
        CustomEffectDef(
            id="studio_cyber_pulse",
            name="Cyber Pulse 3D Shader",
            description="Pure Python/NumPy 3D shader reacting to beats, bass & spherical room coordinates with live sliders.",
            category="Shader",
            accent_color="#00f5ff",
            layers=[
                EffectLayerDef(
                    id="l_shader",
                    name="3D Harmonic Pulse",
                    source_kind="shader",
                    shader_code=(
                        "def shade(ctx):\n"
                        "    p = ctx['p']\n"
                        "    spd = float(p.get('speed', 1.5))\n"
                        "    twist = float(p.get('twist', 2.4))\n"
                        "    punch = float(p.get('beat_punch', 0.8))\n"
                        "    tint = hex_rgb(str(p.get('accent', '#00f5ff')))\n"
                        "    tt = ctx['local_t'] * spd\n"
                        "    phase = fract(ctx['theta'] / tau * 2.0 + ctx['y'] * twist * 0.35 - tt * 0.45)\n"
                        "    ribbon = exp(-(((phase - 0.5) / 0.22) ** 2))\n"
                        "    ring = exp(-(((fract(ctx['r'] * 0.8 - tt * 0.5) - 0.5) / 0.16) ** 2))\n"
                        "    beat = max(ctx['beat_pulse'], ctx['bass'])\n"
                        "    col = ctx['palette'](ctx['u'] * 0.75 + tt * 0.12)\n"
                        "    r = clip(col[:, 0] * ribbon * (0.7 + beat * punch) + tint[0] * ring * (0.35 + beat * 0.65), 0.0, 1.0)\n"
                        "    g = clip(col[:, 1] * ribbon * (0.7 + beat * punch) + tint[1] * ring * (0.35 + beat * 0.65), 0.0, 1.0)\n"
                        "    b = clip(col[:, 2] * ribbon * (0.7 + beat * punch) + tint[2] * ring * (0.35 + beat * 0.65), 0.0, 1.0)\n"
                        "    return (r, g, b)\n"
                    ),
                    palette=TimelinePalette(
                        colors=["#00f5ff", "#6e56ff", "#ff0088", "#22e584", "#ffe600", "#ffffff", "#1e1b4b", "#ff7b54"],
                        active=[0, 1, 2],
                    ),
                    blend_mode="normal",
                    buffer_style="per_preview_3d",
                    opacity=1.0,
                ),
            ],
            sliders=[
                ShaderParamSpec(id="speed", label="Motion Speed", type="slider", min=0.2, max=5.0, step=0.05, default=1.5, unit="x"),
                ShaderParamSpec(id="twist", label="3D Helix Twist", type="slider", min=-6.0, max=6.0, step=0.1, default=2.4),
                ShaderParamSpec(id="beat_punch", label="Beat / Bass Punch", type="slider", min=0.0, max=1.5, step=0.05, default=0.8),
                ShaderParamSpec(id="accent", label="Pulse Ring Color", type="color", default="#00f5ff"),
            ],
            slider_values={"speed": 1.5, "twist": 2.4, "beat_punch": 0.8, "accent": "#00f5ff"},
            created_at=now,
            updated_at=now,
        ),
        CustomEffectDef(
            id="studio_ember_hearth",
            name="Ember Fireplace (Stateful)",
            description="Stateful Fire 2012 convection flame mirrored from the edges with warm golden embers.",
            category="Multi-Layer",
            accent_color="#ff6a00",
            layers=[
                EffectLayerDef(
                    id="l_fire",
                    name="Fire 2012 Simulation",
                    source_kind="builtin",
                    effect_type="fire2012",
                    params={"cooling": 0.50, "sparking": 0.48, "speed": 1.15, "use_palette": False},
                    blend_mode="normal",
                    opacity=1.0,
                    segment=EffectSegmentConfig(mirror=True),
                ),
                EffectLayerDef(
                    id="l_glow",
                    name="Warm Hearth Glow",
                    source_kind="builtin",
                    effect_type="candle",
                    params={"agility": 1.6, "flicker": 0.35, "warmth": 0.85},
                    blend_mode="add",
                    opacity=0.28,
                ),
            ],
            sliders=[
                ShaderParamSpec(id="speed", label="Flame Speed", type="slider", min=0.2, max=3.5, step=0.05, default=1.15, unit="x"),
            ],
            slider_values={"speed": 1.15},
            created_at=now,
            updated_at=now,
        ),
        CustomEffectDef(
            id="studio_video_ambilight",
            name="Cinema Video Ambilight 3D",
            description="Maps live pre-analyzed video frames onto 3D room positions with subtle motion flash and beat lift.",
            category="Video Reactive",
            accent_color="#ff884d",
            layers=[
                EffectLayerDef(
                    id="l_vid",
                    name="Spatial Video Map",
                    source_kind="builtin",
                    effect_type="video_ambilight",
                    params={"mode": "spatial_xy", "saturation": 1.3, "motion_boost": 0.4, "mirror_x": False},
                    blend_mode="normal",
                    buffer_style="per_preview_3d",
                    opacity=1.0,
                ),
            ],
            sliders=[],
            slider_values={},
            created_at=now,
            updated_at=now,
        ),
        CustomEffectDef(
            id="studio_breathing_test",
            name="Breathing Test",
            description="Synchronized perceptual cosine breathing test across all LED strips and Hue bulbs for comparing fade smoothness.",
            category="Test & Calibration",
            accent_color="#ffb86c",
            target_fps=185,
            layers=[
                EffectLayerDef(
                    id="l_breath",
                    name="Cosine Breath Shader",
                    source_kind="shader",
                    shader_code=(
                        "def shade(ctx):\n"
                        "    p = ctx['params']\n"
                        "    period = max(0.3, float(p.get('period', 4.0)))\n"
                        "    min_b = max(0.0, min(1.0, float(p.get('min_bri', 0.0)) / 100.0))\n"
                        "    max_b = max(min_b, min(1.0, float(p.get('max_bri', 100.0)) / 100.0))\n"
                        "    curve = max(0.5, min(3.5, float(p.get('curve', 2.2))))\n"
                        "    drift = max(0.0, min(1.0, float(p.get('color_drift', 0.0))))\n"
                        "    phase = 0.5 - 0.5 * cos(ctx['local_t'] * (tau / period))\n"
                        "    env = min_b + (max_b - min_b) * (phase ** curve)\n"
                        "    n = len(ctx['u'])\n"
                        "    if drift > 0.01:\n"
                        "        h = np.full(n, fract(ctx['local_t'] * 0.08 * drift), dtype=np.float32)\n"
                        "        s = np.ones(n, dtype=np.float32)\n"
                        "        v = np.full(n, float(env), dtype=np.float32)\n"
                        "        rgb = hsv(h, s, v)\n"
                        "        return (rgb[:, 0], rgb[:, 1], rgb[:, 2])\n"
                        "    c = hex_rgb(str(p.get('color', '#ffb86c')))\n"
                        "    e = float(env)\n"
                        "    return (\n"
                        "        np.full(n, c[0] * e, dtype=np.float32),\n"
                        "        np.full(n, c[1] * e, dtype=np.float32),\n"
                        "        np.full(n, c[2] * e, dtype=np.float32),\n"
                        "    )\n"
                    ),
                    blend_mode="normal",
                    opacity=1.0,
                ),
            ],
            sliders=[
                ShaderParamSpec(id="period", label="Breath Cycle", type="slider", min=0.5, max=12.0, step=0.1, default=4.0, unit="s"),
                ShaderParamSpec(id="min_bri", label="Min Brightness", type="slider", min=0.0, max=50.0, step=1.0, default=0.0, unit="%"),
                ShaderParamSpec(id="max_bri", label="Max Brightness", type="slider", min=10.0, max=100.0, step=1.0, default=100.0, unit="%"),
                ShaderParamSpec(id="curve", label="Curve Gamma", type="slider", min=1.0, max=3.5, step=0.05, default=2.2),
                ShaderParamSpec(id="color", label="Color", type="color", default="#ffb86c"),
                ShaderParamSpec(id="color_drift", label="Hue Drift", type="slider", min=0.0, max=1.0, step=0.05, default=0.0),
            ],
            slider_values={
                "period": 4.0,
                "min_bri": 0.0,
                "max_bri": 100.0,
                "curve": 2.2,
                "color": "#ffb86c",
                "color_drift": 0.0,
            },
            created_at=now,
            updated_at=now,
        ),
        CustomEffectDef(
            id="studio_rgb_bit_glitch",
            name="RGB Bit Glitch",
            description=(
                "Full-framerate per-LED digital glitch where each light's R, G, and B channels "
                "flicker independently between 0 and 1 across all 8 pure RGB colors "
                "(black, red, green, blue, yellow, cyan, magenta, white)."
            ),
            category="High-Energy",
            accent_color="#00ffff",
            target_fps=200,
            layers=[
                EffectLayerDef(
                    id="l_rgb_bit_glitch",
                    name="Binary RGB Channel Flicker",
                    source_kind="shader",
                    shader_code=(
                        "def shade(ctx):\n"
                        "    p = ctx['params']\n"
                        "    n = int(ctx['count'])\n"
                        "    if n <= 0:\n"
                        "        return (0.0, 0.0, 0.0)\n"
                        "\n"
                        "    duty = max(0.05, min(0.95, float(p.get('duty', 50.0)) / 100.0))\n"
                        "    hold = max(0.0, min(0.95, float(p.get('hold', 35.0)) / 100.0))\n"
                        "    active_p = max(0.05, min(1.0, float(p.get('active_pct', 100.0)) / 100.0))\n"
                        "    burst = max(0.0, min(1.0, float(p.get('burst', 0.0)) / 100.0))\n"
                        "\n"
                        "    is_hue_arr = ctx['is_hue']\n"
                        "    if float(is_hue_arr.max()) > 0.5:\n"
                        "        hold = hold * 0.4\n"
                        "\n"
                        "    step = float(int(ctx.get('tick', ctx['frame'])) % 4096)\n"
                        "    s_off = float(int(ctx.get('strip_index', 0)) * 73.13 + len(str(ctx.get('controller_name', ''))) * 17.31)\n"
                        "    base = mod(ctx['idx'] * 1.1731 + ctx['x'] * 19.37 + ctx['y'] * 31.73 + ctx['z'] * 47.11 + s_off, 1024.0)\n"
                        "\n"
                        "    # Three decorrelated independent [0, 1) hashes per LED for R, G, and B channels\n"
                        "    hr = fract(sin((base + step * 1.6180339) * 12.9898 + 1.234) * 43758.5453)\n"
                        "    hg = fract(sin((base + step * 2.7182818) * 78.2331 + 5.678) * 29781.3179)\n"
                        "    hb = fract(sin((base + step * 3.1415926) * 39.4257 + 9.012) * 51827.7131)\n"
                        "\n"
                        "    nr = where(hr < duty, 1.0, 0.0)\n"
                        "    ng = where(hg < duty, 1.0, 0.0)\n"
                        "    nb = where(hb < duty, 1.0, 0.0)\n"
                        "\n"
                        "    st = ctx['state']\n"
                        "    if hold > 0.005:\n"
                        "        pr = st.get('r')\n"
                        "        pg = st.get('g')\n"
                        "        pb = st.get('b')\n"
                        "        if pr is not None and pg is not None and pb is not None and len(pr) == n:\n"
                        "            flip_p = 1.0 - hold\n"
                        "            gr = fract(sin((base + step * 4.6692016) * 27.1828 + 3.11) * 37159.173)\n"
                        "            gg = fract(sin((base + step * 5.2360679) * 53.7191 + 7.22) * 41923.817)\n"
                        "            gb = fract(sin((base + step * 6.2831853) * 91.1373 + 2.33) * 47291.419)\n"
                        "            r = where(gr < flip_p, nr, pr)\n"
                        "            g = where(gg < flip_p, ng, pg)\n"
                        "            b = where(gb < flip_p, nb, pb)\n"
                        "        else:\n"
                        "            r, g, b = nr, ng, nb\n"
                        "    else:\n"
                        "        r, g, b = nr, ng, nb\n"
                        "\n"
                        "    # Optional digital bus-tear burst (strictly pure 0.0 / 1.0 RGB bits)\n"
                        "    if burst > 0.01:\n"
                        "        fb = float(fract(sin(step * 91.731 + s_off * 0.37) * 43758.5453))\n"
                        "        if fb < burst * 0.28:\n"
                        "            u = ctx['u']\n"
                        "            b_pos = float(fract(sin(step * 17.31 + s_off) * 19381.7))\n"
                        "            b_len = 0.08 + 0.28 * burst\n"
                        "            in_tear = abs(u - b_pos) < (b_len * 0.5)\n"
                        "            mr = 1.0 if float(fract(sin(step * 13.7 + 1.1) * 15731.3)) < 0.5 else 0.0\n"
                        "            mg = 1.0 if float(fract(sin(step * 29.3 + 2.2) * 21911.7)) < 0.5 else 0.0\n"
                        "            mb = 1.0 if float(fract(sin(step * 47.9 + 3.3) * 31337.9)) < 0.5 else 0.0\n"
                        "            r = where(in_tear, mr, r)\n"
                        "            g = where(in_tear, mg, g)\n"
                        "            b = where(in_tear, mb, b)\n"
                        "\n"
                        "    if active_p < 0.995:\n"
                        "        ha = fract(sin((base + step * 1.4142135) * 63.1729 + 4.56) * 31991.531)\n"
                        "        act = ha < active_p\n"
                        "        r = where(act, r, 0.0)\n"
                        "        g = where(act, g, 0.0)\n"
                        "        b = where(act, b, 0.0)\n"
                        "\n"
                        "    st['r'] = r\n"
                        "    st['g'] = g\n"
                        "    st['b'] = b\n"
                        "    return (r, g, b)\n"
                    ),
                    palette=TimelinePalette(
                        colors=["#000000", "#ff0000", "#00ff00", "#0000ff", "#ffff00", "#00ffff", "#ff00ff", "#ffffff"],
                        active=[0, 1, 2, 3, 4, 5, 6, 7],
                    ),
                    blend_mode="normal",
                    opacity=1.0,
                ),
            ],
            sliders=[
                ShaderParamSpec(id="duty", label="Channel On Density", type="slider", min=5.0, max=95.0, step=5.0, default=50.0, unit="%"),
                ShaderParamSpec(id="hold", label="Flicker Hold", type="slider", min=0.0, max=95.0, step=5.0, default=35.0, unit="%"),
                ShaderParamSpec(id="active_pct", label="Active LEDs", type="slider", min=5.0, max=100.0, step=5.0, default=100.0, unit="%"),
                ShaderParamSpec(id="burst", label="Glitch Tear", type="slider", min=0.0, max=100.0, step=5.0, default=0.0, unit="%"),
            ],
            slider_values={
                "duty": 50.0,
                "hold": 35.0,
                "active_pct": 100.0,
                "burst": 0.0,
            },
            created_at=now,
            updated_at=now,
        ),
    ]


CUSTOM_EFFECTS_SCHEMA_VERSION = 2

# Starter presets that shipped in legacy v1 libraries (before `seeded_starters` existed).
# Upgrading a legacy v1 file without `seeded_starters` treats absent v1 starters as
# user-deleted so they are never revived, while still installing newly added v2 starters.
LEGACY_V1_STARTER_IDS = frozenset(
    {
        "studio_aurora_ocean",
        "studio_cyber_pulse",
        "studio_ember_hearth",
        "studio_video_ambilight",
        "studio_breathing_test",
    }
)


class CustomEffectStore:
    """Thread-safe atomic JSON store for Effect Studio `CustomEffectDef` presets."""

    def __init__(self, base_dir: str) -> None:
        self.path = os.path.join(base_dir, "data", "custom_effects.json")
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        self._lock = threading.RLock()
        self._effects: Dict[str, CustomEffectDef] = {}
        self._seeded_starters: set[str] = set()
        self._deleted_starters: set[str] = set()
        self._recovered_effects: List[Dict[str, Any]] = []
        self.damaged_backup_path: Optional[str] = None
        self.migration_backup_path: Optional[str] = None
        self._rev: int = 0
        self._load()

    def _backup_file(self, suffix: str) -> Optional[str]:
        if not os.path.isfile(self.path):
            return None
        dst = f"{self.path}{suffix}"
        try:
            shutil.copy2(self.path, dst)
            return dst
        except Exception as exc:
            logger.warning("Failed backing up %s -> %s: %s", self.path, dst, exc)
            return None

    def _load(self) -> None:
        file_exists = os.path.isfile(self.path)
        loaded = False
        damaged = False
        file_version = 0
        has_seeded_field = False
        had_invalid_entries = False

        if file_exists:
            try:
                with open(self.path, "r", encoding="utf-8") as f:
                    raw = json.load(f)
                if isinstance(raw, dict):
                    file_version = int(raw.get("version") or 1)
                    items = raw.get("effects")
                    if items is None:
                        raise ValueError("Missing 'effects' list in custom_effects.json")
                    if isinstance(raw.get("seeded_starters"), list):
                        self._seeded_starters = {str(x) for x in raw["seeded_starters"] if x}
                        has_seeded_field = True
                    if isinstance(raw.get("deleted_starters"), list):
                        self._deleted_starters = {str(x) for x in raw["deleted_starters"] if x}
                    if isinstance(raw.get("recovered_effects"), list):
                        self._recovered_effects = [
                            dict(r) for r in raw["recovered_effects"] if isinstance(r, dict)
                        ]
                elif isinstance(raw, list):
                    file_version = 1
                    items = raw
                else:
                    raise ValueError("Unsupported top-level JSON structure in custom_effects.json")

                if not isinstance(items, list):
                    raise ValueError("'effects' field is not a list")

                for item in items:
                    try:
                        eff = CustomEffectDef.model_validate(item)
                        if eff.id:
                            self._effects[eff.id] = eff
                        else:
                            raise ValueError("Custom effect missing id")
                    except Exception as exc:
                        had_invalid_entries = True
                        logger.warning("Preserving incompatible custom effect entry in recovered_effects: %s", exc)
                        self._recovered_effects.append(
                            {
                                "recovered_at": time.time(),
                                "error": str(exc),
                                "raw": item if isinstance(item, (dict, list, str, int, float, bool)) else repr(item),
                            }
                        )
                loaded = True
            except Exception as exc:
                damaged = True
                logger.warning("Damaged custom_effects.json detected (%s); preserving backup", exc)
                self.damaged_backup_path = self._backup_file(f".corrupt.{int(time.time())}.bak")

        dirty = False
        starters = build_starter_custom_effects()
        starter_ids = {e.id for e in starters}

        if not file_exists:
            # Fresh installation: seed all curated starter presets
            for eff in starters:
                self._effects[eff.id] = eff
                self._seeded_starters.add(eff.id)
            dirty = True
        elif damaged:
            # Damaged library: load starters in memory for usability, NEVER overwrite damaged file automatically!
            for eff in starters:
                self._effects[eff.id] = eff
                self._seeded_starters.add(eff.id)
            dirty = False
        elif loaded:
            needs_migration = file_version < CUSTOM_EFFECTS_SCHEMA_VERSION or (not has_seeded_field)
            if needs_migration:
                self.migration_backup_path = self._backup_file(".bak")
                dirty = True
            if not has_seeded_field:
                # Legacy v1 file without `seeded_starters`: treat already-absent v1 starters as
                # previously deleted so upgrades never revive them, while still allowing new v2 starters.
                self._seeded_starters.update(self._effects.keys())
                self._seeded_starters.update(LEGACY_V1_STARTER_IDS)
                for old_id in LEGACY_V1_STARTER_IDS:
                    if old_id not in self._effects:
                        self._deleted_starters.add(old_id)
                dirty = True
            if had_invalid_entries:
                if self.migration_backup_path is None:
                    self.migration_backup_path = self._backup_file(".bak")
                dirty = True
            # Auto-seed newly added built-in starters once on upgrades without reviving user-deleted ones
            for eff in starters:
                if (
                    eff.id not in self._effects
                    and eff.id not in self._seeded_starters
                    and eff.id not in self._deleted_starters
                ):
                    self._effects[eff.id] = eff
                    self._seeded_starters.add(eff.id)
                    dirty = True
            self._seeded_starters.update(self._deleted_starters & starter_ids)

        if dirty:
            self._save_locked()

    def _save_locked(self) -> None:
        tmp = self.path + ".tmp"
        payload: Dict[str, Any] = {
            "version": CUSTOM_EFFECTS_SCHEMA_VERSION,
            "seeded_starters": sorted(self._seeded_starters),
            "deleted_starters": sorted(self._deleted_starters),
            "effects": [e.model_dump() for e in self._effects.values()],
        }
        if self._recovered_effects:
            payload["recovered_effects"] = list(self._recovered_effects)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path)

    def list_recovered_effects(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self._recovered_effects]

    def list_effects(self, include_private: bool = True) -> List[CustomEffectDef]:
        with self._lock:
            out = [
                e.model_copy(deep=True)
                for e in self._effects.values()
                if include_private or not e.private
            ]
        out.sort(key=lambda e: (e.category.lower(), e.name.lower()))
        return out

    def get_effect(self, effect_id: str) -> Optional[CustomEffectDef]:
        if not effect_id:
            return None
        with self._lock:
            eff = self._effects.get(effect_id)
            return eff.model_copy(deep=True) if eff is not None else None

    def get_effect_readonly(self, effect_id: str) -> Optional[CustomEffectDef]:
        """Zero-copy fast lookup for real-time 140-256 Hz rendering (caller MUST NOT mutate)."""
        if not effect_id:
            return None
        return self._effects.get(effect_id)

    def upsert_effect(self, eff: CustomEffectDef) -> CustomEffectDef:
        now = time.time()
        with self._lock:
            if not eff.id:
                eff.id = f"fx_{uuid.uuid4().hex[:10]}"
            existing = self._effects.get(eff.id)
            eff.created_at = existing.created_at if (existing and existing.created_at > 0) else (eff.created_at or now)
            eff.updated_at = now
            for idx, lay in enumerate(eff.layers):
                if not lay.id:
                    lay.id = f"lay_{uuid.uuid4().hex[:6]}_{idx}"
            if not eff.layers:
                eff.layers = [EffectLayerDef(id=f"lay_{uuid.uuid4().hex[:6]}_0", name="Layer 1")]
            saved = eff.model_copy(deep=True)
            self._effects[saved.id] = saved
            self._deleted_starters.discard(saved.id)
            self._rev += 1
            self._save_locked()
            return saved.model_copy(deep=True)

    def delete_effect(self, effect_id: str) -> bool:
        with self._lock:
            if effect_id in self._effects:
                del self._effects[effect_id]
                starter_ids = {e.id for e in build_starter_custom_effects()}
                if effect_id in starter_ids:
                    self._deleted_starters.add(effect_id)
                    self._seeded_starters.add(effect_id)
                self._rev += 1
                self._save_locked()
                return True
            return False
