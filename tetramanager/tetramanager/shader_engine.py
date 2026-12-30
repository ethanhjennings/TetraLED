"""High-FPS Vectorized 3D/2D/1D Sequencer Effect Engine, Layer Compositor & AI Shader VM.

Designed from the ground up for silky-smooth 60-120 FPS motion:
- Continuous floating-point phase (never integer-quantized stepping)
- Sub-pixel anti-aliased edge sampling (Gaussian / raised-cosine / smoothstep)
- Full float32 linear-ish RGB compositing pipeline across unlimited stacked layers
- Native 3D room coordinates (x, y, z in [-1, 1]) + 7 spatial projection modes
- 38 built-in xLights-grade effects + 11 layer blend modes + 6 transitions
- Strict AST-validated sandboxed NumPy VM for LLM-generated AI Shaders
"""

from __future__ import annotations

import ast
import functools
import hashlib
import math
from typing import Any, Callable, Dict, List, Optional, Tuple

import numpy as np

# Pre-warm NumPy 2.x lazy `_core._methods` imports under normal __builtins__ so
# sandboxed AI/Effect Studio shaders calling `.max()/.min()/.mean()/.sum()/.std()`
# on fresh boot never fail with `KeyError: '__import__'`.
_NP_WARM = np.zeros(2, dtype=np.float32)
_ = (
    _NP_WARM.max(),
    _NP_WARM.min(),
    _NP_WARM.mean(),
    _NP_WARM.sum(),
    _NP_WARM.std(),
    _NP_WARM.var(),
    _NP_WARM.any(),
    _NP_WARM.all(),
    _NP_WARM.clip(0.0, 1.0),
)
del _NP_WARM

from .models import TimelineClip, TimelineLayerSettings, TimelinePalette

TAU = math.tau

# ----------------------------------------------------------------------
# Built-in Effect Catalog (Served to Browser Sequencer UI)
# ----------------------------------------------------------------------
EFFECT_CATALOG: List[Dict[str, Any]] = [
    {
        "id": "on",
        "name": "On / Solid",
        "category": "Core",
        "color": "#f5b95b",
        "desc": "Solid color, intensity ramp, or silky smooth breathing pulse.",
        "params": [
            {"id": "start_level", "label": "Start Intensity", "type": "slider", "min": 0, "max": 1, "step": 0.01, "default": 1.0},
            {"id": "end_level", "label": "End Intensity", "type": "slider", "min": 0, "max": 1, "step": 0.01, "default": 1.0},
            {"id": "pulse_hz", "label": "Breath Pulse (Hz)", "type": "slider", "min": 0, "max": 12, "step": 0.1, "default": 0.0},
            {"id": "cycle_colors", "label": "Cycle Palette", "type": "toggle", "default": False},
        ],
    },
    {
        "id": "off",
        "name": "Off / Blackout",
        "category": "Core",
        "color": "#546078",
        "desc": "Explicit blackout/cutout layer for xLights layer masking and clean dark gaps.",
        "params": [
            {"id": "level", "label": "Floor Glow", "type": "slider", "min": 0, "max": 0.2, "step": 0.01, "default": 0.0},
        ],
    },
    {
        "id": "color_wash",
        "name": "Color Wash",
        "category": "Core",
        "color": "#ff7b54",
        "desc": "Silky crossfading palette wash across time or 3D space.",
        "params": [
            {"id": "cycles", "label": "Color Cycles", "type": "slider", "min": 0.2, "max": 12, "step": 0.1, "default": 1.5},
            {"id": "spatial_grad", "label": "Spatial Gradient", "type": "slider", "min": 0, "max": 2, "step": 0.05, "default": 0.35},
            {"id": "direction", "label": "Axis", "type": "select", "options": ["time", "horizontal", "vertical", "depth", "radial"], "default": "horizontal"},
            {"id": "shimmer", "label": "Silk Shimmer", "type": "slider", "min": 0, "max": 1, "step": 0.02, "default": 0.0},
        ],
    },
    {
        "id": "bars",
        "name": "Bars",
        "category": "Motion",
        "color": "#38e4ff",
        "desc": "Smooth anti-aliased multi-color bars with 3D cylindrical shading.",
        "params": [
            {"id": "cycles", "label": "Speed / Cycles", "type": "slider", "min": 0.1, "max": 16, "step": 0.1, "default": 2.0},
            {"id": "repeat", "label": "Bar Repeat", "type": "slider", "min": 1, "max": 12, "step": 0.25, "default": 2.0},
            {"id": "direction", "label": "Direction", "type": "select", "options": ["up", "down", "left", "right", "expand", "compress", "depth"], "default": "right"},
            {"id": "shading_3d", "label": "3D Shading", "type": "toggle", "default": True},
            {"id": "highlight", "label": "White Highlight", "type": "toggle", "default": False},
            {"id": "softness", "label": "Edge Softness", "type": "slider", "min": 0.02, "max": 0.5, "step": 0.01, "default": 0.14},
        ],
    },
    {
        "id": "spirals",
        "name": "Spirals",
        "category": "Motion",
        "color": "#b983ff",
        "desc": "Helical 3D & ribbon spirals rotating cleanly at high FPS.",
        "params": [
            {"id": "count", "label": "Spiral Arms", "type": "slider", "min": 1, "max": 10, "step": 1, "default": 3},
            {"id": "twist", "label": "Helix Twist", "type": "slider", "min": -8, "max": 8, "step": 0.1, "default": 2.2},
            {"id": "thickness", "label": "Ribbon Width", "type": "slider", "min": 0.08, "max": 0.95, "step": 0.02, "default": 0.45},
            {"id": "speed", "label": "Rotation Speed", "type": "slider", "min": -10, "max": 10, "step": 0.1, "default": 2.0},
            {"id": "blend", "label": "Soft 3D Blend", "type": "toggle", "default": True},
        ],
    },
    {
        "id": "chase",
        "name": "Chase / Strand",
        "category": "Motion",
        "color": "#2ee6a6",
        "desc": "Sub-pixel anti-aliased multi-arch chases with smooth comet tails.",
        "params": [
            {"id": "arches", "label": "Chase Count", "type": "slider", "min": 1, "max": 16, "step": 1, "default": 3},
            {"id": "speed", "label": "Speed", "type": "slider", "min": 0.1, "max": 15, "step": 0.1, "default": 2.5},
            {"id": "width", "label": "Head Width", "type": "slider", "min": 0.02, "max": 0.6, "step": 0.01, "default": 0.16},
            {"id": "tail", "label": "Tail Fade", "type": "slider", "min": 0.05, "max": 1.0, "step": 0.02, "default": 0.55},
            {"id": "style", "label": "Style", "type": "select", "options": ["forward", "reverse", "bounce", "dual", "center_out"], "default": "forward"},
        ],
    },
    {
        "id": "butterflies",
        "name": "Butterflies",
        "category": "Organic",
        "color": "#ff5cc8",
        "desc": "Classic xLights harmonic butterfly interference patterns in 2D/3D.",
        "params": [
            {"id": "style", "label": "Formula", "type": "select", "options": ["classic", "prism", "helix", "ripple", "kaleido"], "default": "classic"},
            {"id": "speed", "label": "Flow Speed", "type": "slider", "min": 0.1, "max": 8, "step": 0.1, "default": 1.5},
            {"id": "chunks", "label": "Density", "type": "slider", "min": 1, "max": 10, "step": 0.2, "default": 3.0},
            {"id": "use_palette", "label": "Use Palette", "type": "toggle", "default": True},
        ],
    },
    {
        "id": "fire",
        "name": "Fire",
        "category": "Organic",
        "color": "#ff5a1f",
        "desc": "Smooth rising multi-octave volumetric convection flame.",
        "params": [
            {"id": "height", "label": "Flame Height", "type": "slider", "min": 0.15, "max": 1.5, "step": 0.05, "default": 0.85},
            {"id": "speed", "label": "Rise Speed", "type": "slider", "min": 0.2, "max": 8, "step": 0.1, "default": 2.4},
            {"id": "turbulence", "label": "Turbulence", "type": "slider", "min": 0.1, "max": 3, "step": 0.05, "default": 1.0},
            {"id": "hue_shift", "label": "Flame Hue", "type": "slider", "min": 0, "max": 1, "step": 0.01, "default": 0.0},
            {"id": "use_palette", "label": "Use Palette", "type": "toggle", "default": False},
        ],
    },
    {
        "id": "plasma",
        "name": "Plasma",
        "category": "Organic",
        "color": "#7b61ff",
        "desc": "Liquid multi-octave 3D interference plasma.",
        "params": [
            {"id": "speed", "label": "Flow Speed", "type": "slider", "min": 0.1, "max": 8, "step": 0.1, "default": 1.6},
            {"id": "scale", "label": "Wave Scale", "type": "slider", "min": 0.5, "max": 10, "step": 0.1, "default": 2.8},
            {"id": "style", "label": "Style", "type": "select", "options": ["aurora", "liquid", "electric", "nebula"], "default": "liquid"},
        ],
    },
    {
        "id": "wave",
        "name": "Wave",
        "category": "Motion",
        "color": "#00d4ff",
        "desc": "Smooth anti-aliased sine, triangle, square, or decaying waves.",
        "params": [
            {"id": "waveform", "label": "Shape", "type": "select", "options": ["sine", "triangle", "square", "sawtooth", "decay"], "default": "sine"},
            {"id": "frequency", "label": "Waves", "type": "slider", "min": 0.5, "max": 12, "step": 0.1, "default": 2.5},
            {"id": "speed", "label": "Speed", "type": "slider", "min": -10, "max": 10, "step": 0.1, "default": 2.2},
            {"id": "thickness", "label": "Thickness", "type": "slider", "min": 0.08, "max": 1.0, "step": 0.02, "default": 0.45},
            {"id": "fill", "label": "Fill Under Wave", "type": "toggle", "default": False},
        ],
    },
    {
        "id": "pinwheel",
        "name": "Pinwheel",
        "category": "3D Volumetric",
        "color": "#ffaa00",
        "desc": "Spinning 2D/3D radial arms with twist and soft anti-aliased edges.",
        "params": [
            {"id": "arms", "label": "Arms", "type": "slider", "min": 1, "max": 12, "step": 1, "default": 4},
            {"id": "twist", "label": "Spiral Twist", "type": "slider", "min": -6, "max": 6, "step": 0.1, "default": 1.5},
            {"id": "speed", "label": "Spin Speed", "type": "slider", "min": -10, "max": 10, "step": 0.1, "default": 1.8},
            {"id": "thickness", "label": "Arm Width", "type": "slider", "min": 0.1, "max": 1.0, "step": 0.02, "default": 0.55},
            {"id": "center_x", "label": "Center X", "type": "slider", "min": -1, "max": 1, "step": 0.05, "default": 0.0},
            {"id": "center_y", "label": "Center Y", "type": "slider", "min": -1, "max": 1, "step": 0.05, "default": 0.0},
        ],
    },
    {
        "id": "shockwave",
        "name": "Shockwave",
        "category": "3D Volumetric",
        "color": "#ff2e63",
        "desc": "Expanding 3D spherical or radial energy ring burst.",
        "params": [
            {"id": "start_radius", "label": "Start Radius", "type": "slider", "min": 0, "max": 2, "step": 0.02, "default": 0.0},
            {"id": "end_radius", "label": "End Radius", "type": "slider", "min": 0.1, "max": 2.5, "step": 0.02, "default": 1.65},
            {"id": "width", "label": "Ring Width", "type": "slider", "min": 0.04, "max": 1.0, "step": 0.02, "default": 0.25},
            {"id": "repeats", "label": "Pulses", "type": "slider", "min": 1, "max": 16, "step": 1, "default": 2},
            {"id": "accel", "label": "Acceleration", "type": "slider", "min": -2, "max": 2, "step": 0.1, "default": 0.4},
            {"id": "center_x", "label": "Center X", "type": "slider", "min": -1, "max": 1, "step": 0.05, "default": 0.0},
            {"id": "center_y", "label": "Center Y", "type": "slider", "min": -1, "max": 1, "step": 0.05, "default": 0.0},
            {"id": "center_z", "label": "Center Z", "type": "slider", "min": -1, "max": 1, "step": 0.05, "default": 0.0},
        ],
    },
    {
        "id": "strobe",
        "name": "Strobe",
        "category": "Motion",
        "color": "#ffffff",
        "desc": "Precision high-FPS full-room, pixel-spark, or color-cycling strobe.",
        "params": [
            {"id": "hz", "label": "Strobe Rate (Hz)", "type": "slider", "min": 1, "max": 50, "step": 0.5, "default": 12.0},
            {"id": "duty", "label": "Flash Duty", "type": "slider", "min": 0.05, "max": 0.85, "step": 0.02, "default": 0.25},
            {"id": "mode", "label": "Strobe Mode", "type": "select", "options": ["full", "pixel_sparks", "alternate", "beat_burst"], "default": "full"},
            {"id": "density", "label": "Spark Density", "type": "slider", "min": 0.05, "max": 1.0, "step": 0.02, "default": 0.35},
            {"id": "smooth", "label": "Soft Decay", "type": "slider", "min": 0.0, "max": 1.0, "step": 0.05, "default": 0.15},
        ],
    },
    {
        "id": "twinkle",
        "name": "Twinkle",
        "category": "Organic",
        "color": "#ffe270",
        "desc": "C2 quintic smooth fairy-light twinkling stars with zero chop.",
        "params": [
            {"id": "density", "label": "Density", "type": "slider", "min": 0.05, "max": 1.0, "step": 0.02, "default": 0.45},
            {"id": "speed", "label": "Twinkle Speed", "type": "slider", "min": 0.2, "max": 8.0, "step": 0.1, "default": 1.8},
            {"id": "sharpness", "label": "Peak Sharpness", "type": "slider", "min": 0.5, "max": 8.0, "step": 0.1, "default": 2.4},
            {"id": "base_glow", "label": "Base Glow", "type": "slider", "min": 0.0, "max": 0.6, "step": 0.02, "default": 0.08},
        ],
    },
    {
        "id": "shimmer",
        "name": "Shimmer",
        "category": "Organic",
        "color": "#ffc46b",
        "desc": "High-FPS iridescent crystalline shimmer & traveling wave flow.",
        "params": [
            {"id": "speed", "label": "Speed", "type": "slider", "min": 0.2, "max": 12.0, "step": 0.1, "default": 2.2},
            {"id": "depth", "label": "Depth", "type": "slider", "min": 0.1, "max": 1.0, "step": 0.02, "default": 0.65},
            {"id": "sparkle", "label": "Sparkles", "type": "slider", "min": 0.0, "max": 1.0, "step": 0.02, "default": 0.4},
            {"id": "wave_flow", "label": "Wave Flow", "type": "slider", "min": 0.0, "max": 1.0, "step": 0.02, "default": 0.45},
        ],
    },
    {
        "id": "garlands",
        "name": "Garlands",
        "category": "Motion",
        "color": "#58e878",
        "desc": "Stacking liquid color ribbons cascading into place.",
        "params": [
            {"id": "bands", "label": "Ribbon Bands", "type": "slider", "min": 2, "max": 16, "step": 1, "default": 6},
            {"id": "speed", "label": "Cascade Speed", "type": "slider", "min": 0.2, "max": 6, "step": 0.1, "default": 1.5},
            {"id": "direction", "label": "Direction", "type": "select", "options": ["down", "up", "left", "right"], "default": "down"},
        ],
    },
    {
        "id": "meteors",
        "name": "Meteors",
        "category": "3D Volumetric",
        "color": "#64b5ff",
        "desc": "High-FPS 3D falling rain or exploding comet streaks with smooth tails.",
        "params": [
            {"id": "count", "label": "Meteor Count", "type": "slider", "min": 2, "max": 32, "step": 1, "default": 10},
            {"id": "speed", "label": "Speed", "type": "slider", "min": 0.2, "max": 8, "step": 0.1, "default": 2.2},
            {"id": "tail", "label": "Tail Length", "type": "slider", "min": 0.05, "max": 0.8, "step": 0.02, "default": 0.28},
            {"id": "direction", "label": "Direction", "type": "select", "options": ["down", "up", "left", "right", "explode_3d", "implode_3d"], "default": "down"},
        ],
    },
    {
        "id": "snowflakes",
        "name": "Snowflakes",
        "category": "Organic",
        "color": "#a8ecff",
        "desc": "Drifting 3D crystal glints with gentle swirl.",
        "params": [
            {"id": "count", "label": "Flake Density", "type": "slider", "min": 2, "max": 40, "step": 1, "default": 14},
            {"id": "speed", "label": "Fall Speed", "type": "slider", "min": 0.1, "max": 5, "step": 0.1, "default": 1.0},
            {"id": "size", "label": "Flake Size", "type": "slider", "min": 0.03, "max": 0.25, "step": 0.01, "default": 0.08},
            {"id": "swirl", "label": "Wind Swirl", "type": "slider", "min": 0.0, "max": 2.0, "step": 0.05, "default": 0.5},
        ],
    },
    {
        "id": "vu_meter",
        "name": "VU Meter / Audio",
        "category": "Audio Reactive",
        "color": "#3ddc84",
        "desc": "Audio-reactive level bars, bass/mid/high split, beat flash, and onset ripples.",
        "params": [
            {"id": "mode", "label": "VU Mode", "type": "select", "options": ["level_bar", "center_bar", "band_split", "beat_pulse", "onset_ripple"], "default": "center_bar"},
            {"id": "band", "label": "Audio Source", "type": "select", "options": ["rms", "bass", "mid", "high"], "default": "bass"},
            {"id": "sensitivity", "label": "Sensitivity", "type": "slider", "min": 0.3, "max": 3.0, "step": 0.05, "default": 1.3},
            {"id": "floor_glow", "label": "Floor Glow", "type": "slider", "min": 0.0, "max": 0.4, "step": 0.02, "default": 0.04},
        ],
    },
    {
        "id": "curtain",
        "name": "Curtain",
        "category": "Motion",
        "color": "#ff6b9d",
        "desc": "Smooth theatrical open/close/edge-wipe reveal with luminous edge.",
        "params": [
            {"id": "action", "label": "Action", "type": "select", "options": ["open", "close", "open_close", "close_open"], "default": "open"},
            {"id": "edge", "label": "Origin", "type": "select", "options": ["center", "left", "right", "top", "bottom"], "default": "center"},
            {"id": "softness", "label": "Edge Glow", "type": "slider", "min": 0.02, "max": 0.4, "step": 0.01, "default": 0.1},
            {"id": "repeats", "label": "Cycles", "type": "slider", "min": 1, "max": 8, "step": 1, "default": 1},
        ],
    },
    {
        "id": "morph",
        "name": "Morph / Sweep",
        "category": "Motion",
        "color": "#ff9e43",
        "desc": "Sweeping bright head + smooth fading trail from start to end.",
        "params": [
            {"id": "start_pos", "label": "Start Pos", "type": "slider", "min": 0, "max": 1, "step": 0.01, "default": 0.0},
            {"id": "end_pos", "label": "End Pos", "type": "slider", "min": 0, "max": 1, "step": 0.01, "default": 1.0},
            {"id": "head_width", "label": "Head Width", "type": "slider", "min": 0.02, "max": 0.4, "step": 0.01, "default": 0.08},
            {"id": "tail_len", "label": "Tail Length", "type": "slider", "min": 0.05, "max": 1.0, "step": 0.02, "default": 0.45},
            {"id": "repeats", "label": "Sweeps", "type": "slider", "min": 1, "max": 12, "step": 1, "default": 1},
        ],
    },
    {
        "id": "plane_3d",
        "name": "3D Volumetric",
        "category": "3D Volumetric",
        "color": "#00f5d4",
        "desc": "True 3D plane, sphere, helix, or laser beams sweeping through mapped (X,Y,Z) room space.",
        "params": [
            {"id": "shape", "label": "3D Shape", "type": "select", "options": ["plane", "sphere", "helix", "torus", "cross_beams"], "default": "plane"},
            {"id": "yaw_deg", "label": "Yaw (deg)", "type": "slider", "min": -180, "max": 180, "step": 1, "default": 25},
            {"id": "pitch_deg", "label": "Pitch (deg)", "type": "slider", "min": -90, "max": 90, "step": 1, "default": 15},
            {"id": "speed", "label": "Sweep Speed", "type": "slider", "min": -8, "max": 8, "step": 0.1, "default": 1.6},
            {"id": "thickness", "label": "Slice Width", "type": "slider", "min": 0.05, "max": 1.0, "step": 0.02, "default": 0.28},
            {"id": "repeat", "label": "Wave Density", "type": "slider", "min": 0.5, "max": 6, "step": 0.1, "default": 1.5},
        ],
    },
    {
        "id": "single_strand",
        "name": "SingleStrand",
        "category": "Motion",
        "color": "#19e6c4",
        "desc": "Authentic xLights SingleStrand chases (bounce, dual, center) and marching skips.",
        "params": [
            {"id": "mode", "label": "Mode", "type": "select", "options": ["chase", "skips"], "default": "chase"},
            {"id": "chases", "label": "Chases", "type": "slider", "min": 1, "max": 16, "step": 1, "default": 2},
            {"id": "rotations", "label": "Rotations", "type": "slider", "min": 0.2, "max": 16, "step": 0.1, "default": 2.0},
            {"id": "chase_size", "label": "Chase Size", "type": "slider", "min": 0.04, "max": 0.95, "step": 0.02, "default": 0.22},
            {"id": "style", "label": "Chase Style", "type": "select", "options": ["left_right", "right_left", "bounce_lr", "bounce_rl", "dual_bounce", "from_middle", "middle_out"], "default": "left_right"},
            {"id": "fade_3d", "label": "3D Tail Fade", "type": "toggle", "default": True},
            {"id": "band_size", "label": "Skip Band", "type": "slider", "min": 1, "max": 20, "step": 1, "default": 3},
            {"id": "skip_size", "label": "Skip Gap", "type": "slider", "min": 1, "max": 20, "step": 1, "default": 3},
            {"id": "advance", "label": "Skip Speed", "type": "slider", "min": 0.1, "max": 10, "step": 0.1, "default": 2.0},
        ],
    },
    {
        "id": "marquee",
        "name": "Marquee",
        "category": "Motion",
        "color": "#ffcf4d",
        "desc": "Classic xLights chasing marquee border bands with smooth anti-aliased motion.",
        "params": [
            {"id": "band_size", "label": "Band Size", "type": "slider", "min": 1, "max": 24, "step": 1, "default": 4},
            {"id": "skip_size", "label": "Skip Size", "type": "slider", "min": 0, "max": 24, "step": 1, "default": 2},
            {"id": "speed", "label": "Speed", "type": "slider", "min": -12, "max": 12, "step": 0.2, "default": 3.0},
            {"id": "stagger", "label": "Stagger", "type": "slider", "min": 0, "max": 1, "step": 0.05, "default": 0.0},
            {"id": "softness", "label": "Softness", "type": "slider", "min": 0.02, "max": 0.5, "step": 0.02, "default": 0.12},
            {"id": "reverse", "label": "Reverse", "type": "toggle", "default": False},
        ],
    },
    {
        "id": "fan",
        "name": "Fan",
        "category": "3D Volumetric",
        "color": "#ff8c42",
        "desc": "xLights radial Fan with customizable blades, inner/outer radius, twist, and acceleration.",
        "params": [
            {"id": "blades", "label": "Blades", "type": "slider", "min": 1, "max": 16, "step": 1, "default": 5},
            {"id": "blade_width", "label": "Blade Width", "type": "slider", "min": 0.08, "max": 0.95, "step": 0.02, "default": 0.45},
            {"id": "revolutions", "label": "Revolutions", "type": "slider", "min": -10, "max": 10, "step": 0.1, "default": 2.0},
            {"id": "twist", "label": "Twist", "type": "slider", "min": -6, "max": 6, "step": 0.1, "default": 0.8},
            {"id": "start_radius", "label": "Inner Radius", "type": "slider", "min": 0, "max": 1.5, "step": 0.02, "default": 0.0},
            {"id": "end_radius", "label": "Outer Radius", "type": "slider", "min": 0.1, "max": 2.2, "step": 0.02, "default": 1.5},
            {"id": "accel", "label": "Accel", "type": "slider", "min": -2, "max": 2, "step": 0.1, "default": 0.0},
            {"id": "center_x", "label": "Center X", "type": "slider", "min": -1, "max": 1, "step": 0.05, "default": 0.0},
            {"id": "center_y", "label": "Center Y", "type": "slider", "min": -1, "max": 1, "step": 0.05, "default": 0.0},
            {"id": "reverse", "label": "Reverse", "type": "toggle", "default": False},
        ],
    },
    {
        "id": "fireworks",
        "name": "Fireworks",
        "category": "Organic",
        "color": "#ff5470",
        "desc": "Expanding 3D/2D firework bursts with parabolic gravity arcs and sparkle decay.",
        "params": [
            {"id": "bursts", "label": "Explosions", "type": "slider", "min": 1, "max": 16, "step": 1, "default": 5},
            {"id": "particles", "label": "Particles", "type": "slider", "min": 4, "max": 32, "step": 1, "default": 14},
            {"id": "velocity", "label": "Velocity", "type": "slider", "min": 0.2, "max": 4.0, "step": 0.1, "default": 1.4},
            {"id": "fade", "label": "Fade Speed", "type": "slider", "min": 0.2, "max": 2.5, "step": 0.05, "default": 1.0},
            {"id": "gravity", "label": "Gravity", "type": "slider", "min": 0.0, "max": 2.0, "step": 0.05, "default": 0.55},
        ],
    },
    {
        "id": "lightning",
        "name": "Lightning",
        "category": "Organic",
        "color": "#b8e6ff",
        "desc": "Forked electric lightning strikes with double-flash storm flicker.",
        "params": [
            {"id": "bolts", "label": "Bolts", "type": "slider", "min": 1, "max": 10, "step": 1, "default": 3},
            {"id": "width", "label": "Bolt Width", "type": "slider", "min": 0.02, "max": 0.4, "step": 0.01, "default": 0.09},
            {"id": "frequency", "label": "Strike Rate", "type": "slider", "min": 0.5, "max": 12, "step": 0.2, "default": 3.5},
            {"id": "forked", "label": "Forked Bolts", "type": "toggle", "default": True},
            {"id": "storm_flash", "label": "Storm Glow", "type": "slider", "min": 0.0, "max": 1.0, "step": 0.05, "default": 0.35},
        ],
    },
    {
        "id": "ripple",
        "name": "Ripple",
        "category": "3D Volumetric",
        "color": "#33d6ff",
        "desc": "Expanding or imploding geometric shapes (circle, square, triangle, star, diamond).",
        "params": [
            {"id": "shape", "label": "Shape", "type": "select", "options": ["circle", "square", "triangle", "star", "diamond"], "default": "circle"},
            {"id": "movement", "label": "Movement", "type": "select", "options": ["explode", "implode"], "default": "explode"},
            {"id": "cycles", "label": "Cycles", "type": "slider", "min": 0.2, "max": 16, "step": 0.1, "default": 3.0},
            {"id": "thickness", "label": "Thickness", "type": "slider", "min": 0.05, "max": 0.95, "step": 0.02, "default": 0.30},
            {"id": "rotation", "label": "Rotation", "type": "slider", "min": -4, "max": 4, "step": 0.1, "default": 0.5},
            {"id": "shading_3d", "label": "3D Shading", "type": "toggle", "default": True},
        ],
    },
    {
        "id": "spirograph",
        "name": "Spirograph",
        "category": "3D Volumetric",
        "color": "#e066ff",
        "desc": "Parametric hypotrochoid mathematical ribbon curves tracing through space.",
        "params": [
            {"id": "outer_r", "label": "Outer R", "type": "slider", "min": 0.15, "max": 1.0, "step": 0.02, "default": 0.72},
            {"id": "inner_r", "label": "Inner r", "type": "slider", "min": 0.05, "max": 0.8, "step": 0.02, "default": 0.28},
            {"id": "pen_d", "label": "Pen Offset d", "type": "slider", "min": 0.05, "max": 1.0, "step": 0.02, "default": 0.45},
            {"id": "speed", "label": "Draw Speed", "type": "slider", "min": 0.2, "max": 8.0, "step": 0.1, "default": 2.0},
            {"id": "thickness", "label": "Ribbon Width", "type": "slider", "min": 0.04, "max": 0.45, "step": 0.01, "default": 0.14},
        ],
    },
    {
        "id": "galaxy",
        "name": "Galaxy",
        "category": "3D Volumetric",
        "color": "#9b72ff",
        "desc": "Sweeping xLights Galaxy spiral arc beam with luminous head and fading nebula trail.",
        "params": [
            {"id": "start_radius", "label": "Start Radius", "type": "slider", "min": 0.0, "max": 1.5, "step": 0.02, "default": 0.05},
            {"id": "end_radius", "label": "End Radius", "type": "slider", "min": 0.1, "max": 2.0, "step": 0.02, "default": 1.35},
            {"id": "width", "label": "Beam Width", "type": "slider", "min": 0.05, "max": 0.8, "step": 0.02, "default": 0.25},
            {"id": "revolutions", "label": "Revolutions", "type": "slider", "min": 0.2, "max": 8.0, "step": 0.1, "default": 2.2},
            {"id": "start_angle", "label": "Start Angle", "type": "slider", "min": -360, "max": 360, "step": 5, "default": 0},
            {"id": "head_glow", "label": "Core Glow", "type": "slider", "min": 0.0, "max": 1.0, "step": 0.05, "default": 0.75},
            {"id": "reverse", "label": "Reverse", "type": "toggle", "default": False},
        ],
    },
    {
        "id": "candle",
        "name": "Candle",
        "category": "Organic",
        "color": "#ffaa44",
        "desc": "Organic multi-harmonic flickering candlelight with warm tungsten glow.",
        "params": [
            {"id": "agility", "label": "Flame Agility", "type": "slider", "min": 0.2, "max": 6.0, "step": 0.1, "default": 2.2},
            {"id": "flicker", "label": "Flicker Depth", "type": "slider", "min": 0.05, "max": 0.95, "step": 0.02, "default": 0.45},
            {"id": "warmth", "label": "Warmth", "type": "slider", "min": 0.0, "max": 1.0, "step": 0.02, "default": 0.75},
            {"id": "use_palette", "label": "Use Palette", "type": "toggle", "default": False},
        ],
    },
    {
        "id": "circles",
        "name": "Circles",
        "category": "3D Volumetric",
        "color": "#4dc3ff",
        "desc": "Bouncing, bubbling, or radial colliding glowing orbs with 3D spherical shading.",
        "params": [
            {"id": "count", "label": "Orb Count", "type": "slider", "min": 1, "max": 16, "step": 1, "default": 5},
            {"id": "size", "label": "Orb Size", "type": "slider", "min": 0.06, "max": 0.75, "step": 0.02, "default": 0.24},
            {"id": "speed", "label": "Speed", "type": "slider", "min": 0.1, "max": 6.0, "step": 0.1, "default": 1.6},
            {"id": "mode", "label": "Style", "type": "select", "options": ["bounce", "radial", "radial_3d", "bubbles"], "default": "bounce"},
            {"id": "shading_3d", "label": "3D Shading", "type": "toggle", "default": True},
        ],
    },
    {
        "id": "warp",
        "name": "Warp",
        "category": "3D Volumetric",
        "color": "#5ef2d6",
        "desc": "Water-drop ripples, swirling vortexes, and mirror-twist distortion waves.",
        "params": [
            {"id": "warp_type", "label": "Warp Type", "type": "select", "options": ["water_drops", "vortex", "swirl", "mirror_wave", "band_twist"], "default": "water_drops"},
            {"id": "speed", "label": "Speed", "type": "slider", "min": 0.1, "max": 8.0, "step": 0.1, "default": 2.0},
            {"id": "frequency", "label": "Frequency", "type": "slider", "min": 0.5, "max": 10.0, "step": 0.1, "default": 3.0},
            {"id": "strength", "label": "Strength", "type": "slider", "min": 0.1, "max": 2.5, "step": 0.05, "default": 1.0},
        ],
    },
    {
        "id": "liquid",
        "name": "Liquid",
        "category": "Organic",
        "color": "#28a9ff",
        "desc": "Fluid emitter streams spraying luminous droplets with smooth parabolic flow.",
        "params": [
            {"id": "sources", "label": "Emitters", "type": "slider", "min": 1, "max": 6, "step": 1, "default": 2},
            {"id": "velocity", "label": "Velocity", "type": "slider", "min": 0.2, "max": 6.0, "step": 0.1, "default": 2.0},
            {"id": "flow", "label": "Flow Rate", "type": "slider", "min": 0.2, "max": 2.5, "step": 0.05, "default": 1.0},
            {"id": "size", "label": "Droplet Size", "type": "slider", "min": 0.04, "max": 0.4, "step": 0.01, "default": 0.14},
            {"id": "gravity", "label": "Gravity", "type": "slider", "min": 0.0, "max": 2.0, "step": 0.05, "default": 0.65},
        ],
    },
    {
        "id": "tendril",
        "name": "Tendril",
        "category": "Organic",
        "color": "#ff66e5",
        "desc": "Organic spring-flowing energy tendrils weaving gracefully across 3D/1D space.",
        "params": [
            {"id": "trails", "label": "Tendrils", "type": "slider", "min": 1, "max": 10, "step": 1, "default": 4},
            {"id": "speed", "label": "Flow Speed", "type": "slider", "min": 0.2, "max": 6.0, "step": 0.1, "default": 1.8},
            {"id": "thickness", "label": "Width", "type": "slider", "min": 0.04, "max": 0.45, "step": 0.01, "default": 0.15},
            {"id": "swirl", "label": "Harmonic Swirl", "type": "slider", "min": 0.2, "max": 4.0, "step": 0.1, "default": 1.6},
        ],
    },
    {
        "id": "tree",
        "name": "Tree",
        "category": "Motion",
        "color": "#34d96f",
        "desc": "xLights Tree wrapping branch bands with rising illumination and fairy sparkle.",
        "params": [
            {"id": "branches", "label": "Branches", "type": "slider", "min": 2, "max": 16, "step": 1, "default": 6},
            {"id": "speed", "label": "Speed", "type": "slider", "min": 0.2, "max": 8.0, "step": 0.1, "default": 1.8},
            {"id": "sparkle", "label": "Sparkle", "type": "slider", "min": 0.0, "max": 1.0, "step": 0.02, "default": 0.35},
            {"id": "direction", "label": "Style", "type": "select", "options": ["spiral", "up", "down"], "default": "spiral"},
        ],
    },
    {
        "id": "music_bars",
        "name": "Music / Spectrum",
        "category": "Audio Reactive",
        "color": "#64ff8f",
        "desc": "Multi-band xLights Music spectrum analyzer bars, collide, and harmonic audio waves.",
        "params": [
            {"id": "mode", "label": "Style", "type": "select", "options": ["bars", "collide", "on", "morph"], "default": "bars"},
            {"id": "bars", "label": "Freq Bands", "type": "slider", "min": 3, "max": 16, "step": 1, "default": 8},
            {"id": "sensitivity", "label": "Sensitivity", "type": "slider", "min": 0.3, "max": 3.0, "step": 0.05, "default": 1.35},
            {"id": "decay", "label": "Smoothness", "type": "slider", "min": 0.1, "max": 1.0, "step": 0.05, "default": 0.5},
        ],
    },
    # ---- Classic Generative & Video-Reactive Shader Effects ----
    {
        "id": "pacifica",
        "name": "Pacifica",
        "category": "Organic",
        "color": "#00d2ff",
        "desc": "4 overlapping deep-ocean harmonic wave layers with shimmering whitecaps.",
        "params": [
            {"id": "speed", "label": "Wave Speed", "type": "slider", "min": 0.1, "max": 5.0, "step": 0.05, "default": 1.1},
            {"id": "whitecaps", "label": "Whitecaps", "type": "slider", "min": 0.0, "max": 1.0, "step": 0.02, "default": 0.45},
            {"id": "depth", "label": "Ocean Depth", "type": "slider", "min": 0.1, "max": 1.0, "step": 0.02, "default": 0.65},
            {"id": "use_palette", "label": "Use Palette", "type": "toggle", "default": False},
        ],
    },
    {
        "id": "sinelon",
        "name": "Sinelon",
        "category": "Motion",
        "color": "#ff5599",
        "desc": "Smooth sinusoidal sweeping comet(s) with silky phosphor decay tails.",
        "params": [
            {"id": "speed", "label": "Sweep Speed", "type": "slider", "min": 0.2, "max": 8.0, "step": 0.1, "default": 1.8},
            {"id": "comets", "label": "Comets", "type": "slider", "min": 1, "max": 4, "step": 1, "default": 2},
            {"id": "trail", "label": "Trail Length", "type": "slider", "min": 0.05, "max": 0.9, "step": 0.02, "default": 0.35},
            {"id": "width", "label": "Head Width", "type": "slider", "min": 0.02, "max": 0.25, "step": 0.01, "default": 0.06},
        ],
    },
    {
        "id": "juggle",
        "name": "Juggle",
        "category": "Motion",
        "color": "#ffae34",
        "desc": "8 out-of-sync colored dots weaving smoothly in and out of harmonic phase.",
        "params": [
            {"id": "dots", "label": "Dots", "type": "slider", "min": 2, "max": 10, "step": 1, "default": 8},
            {"id": "speed", "label": "Speed", "type": "slider", "min": 0.2, "max": 6.0, "step": 0.1, "default": 1.5},
            {"id": "width", "label": "Dot Size", "type": "slider", "min": 0.02, "max": 0.25, "step": 0.01, "default": 0.07},
        ],
    },
    {
        "id": "pride_2015",
        "name": "Pride 2015",
        "category": "Organic",
        "color": "#ff59e8",
        "desc": "Mark Kriegsman's classic continuously shifting, saturating, breathing multi-frequency rainbow.",
        "params": [
            {"id": "speed", "label": "Flow Speed", "type": "slider", "min": 0.1, "max": 6.0, "step": 0.05, "default": 1.2},
            {"id": "saturation", "label": "Saturation", "type": "slider", "min": 0.2, "max": 1.0, "step": 0.02, "default": 0.92},
            {"id": "scale", "label": "Wave Scale", "type": "slider", "min": 0.3, "max": 4.0, "step": 0.05, "default": 1.4},
        ],
    },
    {
        "id": "aurora",
        "name": "Aurora 3D",
        "category": "3D Volumetric",
        "color": "#2effb8",
        "desc": "Volumetric Northern Lights curtains rippling smoothly across 3D room coordinates.",
        "params": [
            {"id": "speed", "label": "Drift Speed", "type": "slider", "min": 0.1, "max": 5.0, "step": 0.05, "default": 1.0},
            {"id": "intensity", "label": "Curtain Density", "type": "slider", "min": 0.3, "max": 4.0, "step": 0.05, "default": 1.8},
            {"id": "shimmer", "label": "Ion Shimmer", "type": "slider", "min": 0.0, "max": 1.0, "step": 0.02, "default": 0.35},
        ],
    },
    {
        "id": "fire2012",
        "name": "Fire 2012",
        "category": "Organic",
        "color": "#ff6a00",
        "desc": "Stateful physical heat-diffusion and sparking flame simulation (uses persistent per-layer state).",
        "params": [
            {"id": "cooling", "label": "Cooling", "type": "slider", "min": 0.1, "max": 1.0, "step": 0.02, "default": 0.52},
            {"id": "sparking", "label": "Sparking", "type": "slider", "min": 0.05, "max": 1.0, "step": 0.02, "default": 0.45},
            {"id": "speed", "label": "Flame Speed", "type": "slider", "min": 0.2, "max": 4.0, "step": 0.05, "default": 1.2},
            {"id": "use_palette", "label": "Use Palette", "type": "toggle", "default": False},
        ],
    },
    {
        "id": "lake",
        "name": "Lake",
        "category": "Organic",
        "color": "#45b6fe",
        "desc": "Tranquil shimmering reflections over gentle multi-harmonic water ripples.",
        "params": [
            {"id": "speed", "label": "Ripple Speed", "type": "slider", "min": 0.1, "max": 5.0, "step": 0.05, "default": 1.0},
            {"id": "depth", "label": "Wave Contrast", "type": "slider", "min": 0.1, "max": 1.0, "step": 0.02, "default": 0.65},
            {"id": "scale", "label": "Ripple Scale", "type": "slider", "min": 0.5, "max": 6.0, "step": 0.1, "default": 2.2},
        ],
    },
    {
        "id": "bouncing_balls",
        "name": "Bouncing Balls",
        "category": "Motion",
        "color": "#ffdc42",
        "desc": "Realistic gravity physics balls bouncing smoothly with anti-aliased energy trails.",
        "params": [
            {"id": "balls", "label": "Balls", "type": "slider", "min": 1, "max": 8, "step": 1, "default": 4},
            {"id": "gravity", "label": "Gravity", "type": "slider", "min": 0.3, "max": 3.0, "step": 0.05, "default": 1.1},
            {"id": "size", "label": "Ball Size", "type": "slider", "min": 0.03, "max": 0.25, "step": 0.01, "default": 0.08},
        ],
    },
    {
        "id": "colortwinkles",
        "name": "Colortwinkles",
        "category": "Organic",
        "color": "#ffd280",
        "desc": "Continuous smooth fade-in and fade-out twinkling palette jewels with zero stepping.",
        "params": [
            {"id": "speed", "label": "Twinkle Speed", "type": "slider", "min": 0.2, "max": 6.0, "step": 0.1, "default": 1.4},
            {"id": "density", "label": "Density", "type": "slider", "min": 0.1, "max": 1.0, "step": 0.02, "default": 0.55},
            {"id": "sharpness", "label": "Spark Crispness", "type": "slider", "min": 0.8, "max": 6.0, "step": 0.1, "default": 2.2},
        ],
    },
    {
        "id": "plasma_ripples",
        "name": "3D Ripples",
        "category": "3D Volumetric",
        "color": "#7c7cff",
        "desc": "Audio- & time-triggered expanding spherical water ripples across your 3D room.",
        "params": [
            {"id": "speed", "label": "Ripple Speed", "type": "slider", "min": 0.2, "max": 5.0, "step": 0.1, "default": 1.5},
            {"id": "rate", "label": "Drop Rate", "type": "slider", "min": 0.2, "max": 6.0, "step": 0.1, "default": 1.8},
            {"id": "width", "label": "Ring Width", "type": "slider", "min": 0.04, "max": 0.45, "step": 0.01, "default": 0.14},
            {"id": "audio_trigger", "label": "Audio Boost", "type": "toggle", "default": True},
        ],
    },
    {
        "id": "lighthouse",
        "name": "Lighthouse 3D",
        "category": "3D Volumetric",
        "color": "#fff0a8",
        "desc": "Rotating 3D volumetric spotlight beam sweeping smoothly around the room.",
        "params": [
            {"id": "speed", "label": "Spin Speed", "type": "slider", "min": -6.0, "max": 6.0, "step": 0.1, "default": 1.2},
            {"id": "beam_width", "label": "Beam Width", "type": "slider", "min": 0.05, "max": 0.8, "step": 0.02, "default": 0.22},
            {"id": "dual", "label": "Dual Opposite Beam", "type": "toggle", "default": False},
            {"id": "ambient", "label": "Ambient Glow", "type": "slider", "min": 0.0, "max": 0.4, "step": 0.01, "default": 0.06},
        ],
    },
    {
        "id": "video_ambilight",
        "name": "Video Ambilight 3D",
        "category": "Video Reactive",
        "color": "#ff884d",
        "desc": "Samples live pre-analyzed video frames onto your 3D room coordinates with motion & edge boost.",
        "params": [
            {"id": "mode", "label": "Mapping", "type": "select", "options": ["spatial_xy", "edges_3d", "dominant_wash", "strip_uv"], "default": "spatial_xy"},
            {"id": "saturation", "label": "Vividness", "type": "slider", "min": 0.5, "max": 2.0, "step": 0.05, "default": 1.25},
            {"id": "motion_boost", "label": "Motion Flash", "type": "slider", "min": 0.0, "max": 1.5, "step": 0.05, "default": 0.35},
            {"id": "mirror_x", "label": "Mirror Left/Right", "type": "toggle", "default": False},
        ],
    },
    {
        "id": "custom_effect",
        "name": "Studio Effect",
        "category": "Studio",
        "color": "#38e4ff",
        "desc": "Multi-layer & Shader effect created in Effect Studio (shared with Home tab).",
        "params": [],
    },
    {
        "id": "ai_shader",
        "name": "AI Shader",
        "category": "AI",
        "color": "#d66bff",
        "desc": "LLM-authored custom high-FPS 3D shader or nested multi-effect timeline clip with full audio, video & 3D context.",
        "params": [],
    },
]

DEFAULT_PALETTE_PRESETS: List[Dict[str, Any]] = [
    {"name": "Tetra Neon", "colors": ["#ff2e55", "#ff9500", "#ffe600", "#22e584", "#00d4ff", "#6e56ff", "#ff4dff", "#ffffff"], "active": [0, 4, 5]},
    {"name": "Cyber Laser", "colors": ["#00f5ff", "#0066ff", "#a200ff", "#ff0088", "#ffffff", "#00ffb3", "#1e1b4b", "#ffd500"], "active": [0, 2, 3]},
    {"name": "Warm Tungsten", "colors": ["#ff9b3d", "#ffd080", "#fff0cf", "#ff621f", "#ffb347", "#ffe4b5", "#d95b26", "#ffffff"], "active": [0, 1, 2]},
    {"name": "Aurora Borealis", "colors": ["#00ff87", "#00e1ff", "#6e44ff", "#c44dff", "#00b894", "#0984e3", "#e0ffff", "#ff66cc"], "active": [0, 1, 2, 3]},
    {"name": "Sunset Fire", "colors": ["#ff1e00", "#ff5e00", "#ffae00", "#ffe866", "#d9006c", "#7300ff", "#ffffff", "#ff3b5c"], "active": [0, 1, 2, 4]},
    {"name": "Pride Prism", "colors": ["#ff1e42", "#ff8800", "#ffe600", "#1ee86b", "#00b8ff", "#8a3cff", "#ff4dd2", "#ffffff"], "active": [0, 1, 2, 3, 4, 5]},
    {"name": "Ice Crystal", "colors": ["#ffffff", "#c7f2ff", "#5cd6ff", "#1f8cff", "#3d5afe", "#a6b8ff", "#00e5ff", "#e8fbff"], "active": [0, 1, 2, 3]},
    {"name": "Christmas Classic", "colors": ["#ff1820", "#00d647", "#ffd23f", "#ffffff", "#00a8ff", "#ff6b35", "#2ecc71", "#e63946"], "active": [0, 1, 2, 3]},
]


# ----------------------------------------------------------------------
# Color & Math Helpers (All Vectorized Float32)
# ----------------------------------------------------------------------
def hex_to_rgb01(h: str) -> Tuple[float, float, float]:
    s = (h or "#ffffff").strip().lstrip("#")
    if len(s) == 3:
        s = "".join(c * 2 for c in s)
    if len(s) != 6:
        return (1.0, 1.0, 1.0)
    try:
        return (int(s[0:2], 16) / 255.0, int(s[2:4], 16) / 255.0, int(s[4:6], 16) / 255.0)
    except ValueError:
        return (1.0, 1.0, 1.0)


def active_palette_array(pal: TimelinePalette) -> np.ndarray:
    """Return (K, 3) float32 array of active swatch RGB colors in [0, 1]."""
    cols = pal.colors or ["#ffffff"]
    idxs = [i for i in (pal.active or [0]) if 0 <= i < len(cols)]
    if not idxs:
        idxs = [0]
    return np.array([hex_to_rgb01(cols[i]) for i in idxs], dtype=np.float32)


def sample_palette(pal_arr: np.ndarray, v: np.ndarray, cyclic: bool = True) -> np.ndarray:
    """Smoothly interpolate continuous phase `v` across (K, 3) palette array -> (N, 3) float32."""
    k = pal_arr.shape[0]
    v_arr = np.asarray(v, dtype=np.float32)
    if k == 1:
        return np.broadcast_to(pal_arr[0], v_arr.shape + (3,)).copy()
    if cyclic:
        pos = np.mod(v_arr, 1.0) * k
        i0 = np.floor(pos).astype(np.int32) % k
        i1 = (i0 + 1) % k
        f = (pos - np.floor(pos))[..., None]
    else:
        pos = np.clip(v_arr, 0.0, 1.0) * (k - 1)
        i0 = np.floor(pos).astype(np.int32)
        i1 = np.minimum(i0 + 1, k - 1)
        f = (pos - i0)[..., None]
    return pal_arr[i0] * (1.0 - f) + pal_arr[i1] * f


def hsv_to_rgb_vec(h: np.ndarray, s: np.ndarray, v: np.ndarray) -> np.ndarray:
    """Vectorized float32 HSV -> RGB in [0, 1], returning shape (..., 3)."""
    h = np.mod(np.asarray(h, dtype=np.float32), 1.0)
    s = np.clip(np.asarray(s, dtype=np.float32), 0.0, 1.0)
    v = np.clip(np.asarray(v, dtype=np.float32), 0.0, 1.0)
    h6 = h * 6.0
    i = np.floor(h6).astype(np.int32) % 6
    f = h6 - np.floor(h6)
    p = v * (1.0 - s)
    q = v * (1.0 - f * s)
    t = v * (1.0 - (1.0 - f) * s)

    r = np.choose(i, [v, q, p, p, t, v])
    g = np.choose(i, [t, v, v, q, p, p])
    b = np.choose(i, [p, p, t, v, v, q])
    return np.stack([r, g, b], axis=-1).astype(np.float32)


def rgb_to_hsv_vec(rgb: np.ndarray) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    r, g, b = rgb[..., 0], rgb[..., 1], rgb[..., 2]
    maxc = np.maximum(np.maximum(r, g), b)
    minc = np.minimum(np.minimum(r, g), b)
    delta = maxc - minc
    v = maxc
    s = np.where(maxc > 1e-6, delta / np.maximum(maxc, 1e-6), 0.0)
    h = np.zeros_like(maxc)
    nz = delta > 1e-6
    d_safe = np.where(nz, delta, 1.0)
    h = np.where(nz & (maxc == r), ((g - b) / d_safe) % 6.0, h)
    h = np.where(nz & (maxc == g), ((b - r) / d_safe) + 2.0, h)
    h = np.where(nz & (maxc == b), ((r - g) / d_safe) + 4.0, h)
    h = (h / 6.0) % 1.0
    return h.astype(np.float32), s.astype(np.float32), v.astype(np.float32)


def smoothstep(edge0: Any, edge1: Any, x: np.ndarray) -> np.ndarray:
    e0 = np.asarray(edge0, dtype=np.float32)
    e1 = np.asarray(edge1, dtype=np.float32)
    denom = e1 - e0
    safe_denom = np.where(np.abs(denom) < 1e-7, 1.0, denom)
    t = np.clip((x - e0) / safe_denom, 0.0, 1.0)
    res = t * t * (3.0 - 2.0 * t)
    return np.where(np.abs(denom) < 1e-7, (x >= e0).astype(np.float32), res).astype(np.float32)


def smootherstep(x: np.ndarray) -> np.ndarray:
    """C2 quintic smoothstep for zero-jerk high-FPS twinkle/fade curves."""
    t = np.clip(x, 0.0, 1.0)
    return (t * t * t * (t * (t * 6.0 - 15.0) + 10.0)).astype(np.float32)


def apply_easing(x: float, easing: str) -> float:
    t = max(0.0, min(1.0, float(x)))
    if easing == "linear":
        return t
    if easing == "ease_in":
        return t * t * t
    if easing == "ease_out":
        u = 1.0 - t
        return 1.0 - u * u * u
    if easing == "bounce":
        if t < 1.0 / 2.75:
            return 7.5625 * t * t
        if t < 2.0 / 2.75:
            t -= 1.5 / 2.75
            return 7.5625 * t * t + 0.75
        if t < 2.5 / 2.75:
            t -= 2.25 / 2.75
            return 7.5625 * t * t + 0.9375
        t -= 2.625 / 2.75
        return 7.5625 * t * t + 0.984375
    # ease_in_out (C2 quintic)
    return t * t * t * (t * (t * 6.0 - 15.0) + 10.0)


def noise3d_vec(x: np.ndarray, y: np.ndarray, z: np.ndarray) -> np.ndarray:
    """Fast, C-continuous smooth 3D trigonometric pseudo-noise in [-1, 1] (high-FPS friendly)."""
    n1 = np.sin(x * 1.7 + y * 2.3 + z * 1.3) * np.cos(x * 1.1 - y * 1.9 + z * 2.1)
    n2 = np.sin(x * 3.7 - y * 2.9 + z * 3.1 + 1.4) * np.cos(y * 3.3 + z * 2.7 - x * 1.8)
    n3 = np.sin(x * 7.1 + y * 5.9 - z * 6.3 + 2.7) * 0.5
    return np.clip((n1 * 0.55 + n2 * 0.30 + n3 * 0.15) * 1.35, -1.0, 1.0).astype(np.float32)


def _pixel_hashes(count: int, seed: int = 0) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    idx = np.arange(count, dtype=np.uint32) + np.uint32(seed * 7919)
    h1 = ((idx * np.uint32(2654435761)) & np.uint32(0xFFFF)).astype(np.float32) / 65535.0
    h2 = (((idx * np.uint32(2246822519)) + np.uint32(1337)) & np.uint32(0xFFFF)).astype(np.float32) / 65535.0
    h3 = (((idx * np.uint32(3266489917)) + np.uint32(9973)) & np.uint32(0xFFFF)).astype(np.float32) / 65535.0
    return h1, h2, h3


# ----------------------------------------------------------------------
# Spatial Coordinate Projection (7 Buffer / Projection Styles)
# ----------------------------------------------------------------------
def project_coords(
    u_1d: np.ndarray,
    xyz: np.ndarray,
    buffer_style: str,
) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Return (u, v, x, y, z) according to selected layer buffer/spatial style."""
    x = xyz[:, 0]
    y = xyz[:, 1]
    z = xyz[:, 2]
    if buffer_style == "reverse_1d":
        u = 1.0 - u_1d
        v = np.clip((y + 1.0) * 0.5, 0.0, 1.0)
        return u, v, -x, y, z
    if buffer_style == "per_preview_3d":
        u = np.clip((x + 1.0) * 0.5, 0.0, 1.0)
        v = np.clip((y + 1.0) * 0.5, 0.0, 1.0)
        return u, v, x, y, z
    if buffer_style == "proj_xy":
        u = np.clip((x + 1.0) * 0.5, 0.0, 1.0)
        v = np.clip((y + 1.0) * 0.5, 0.0, 1.0)
        return u, v, x, y, np.zeros_like(z)
    if buffer_style == "proj_xz":
        u = np.clip((x + 1.0) * 0.5, 0.0, 1.0)
        v = np.clip((z + 1.0) * 0.5, 0.0, 1.0)
        return u, v, x, z, np.zeros_like(y)
    if buffer_style == "proj_yz":
        u = np.clip((z + 1.0) * 0.5, 0.0, 1.0)
        v = np.clip((y + 1.0) * 0.5, 0.0, 1.0)
        return u, v, z, y, np.zeros_like(x)
    if buffer_style == "radial_3d":
        r = np.sqrt(x * x + y * y + z * z)
        u = np.clip(r / 1.73205, 0.0, 1.0)
        ang = (np.arctan2(z, x) / TAU) % 1.0
        return u, ang, x, y, z
    # default_1d
    v = np.clip((y + 1.0) * 0.5, 0.0, 1.0)
    return u_1d, v, x, y, z


# ----------------------------------------------------------------------
# AST-Validated Sandboxed AI Shader Compiler & VM
# ----------------------------------------------------------------------
_FORBIDDEN_AST_NODES = (
    ast.Import,
    ast.ImportFrom,
    ast.Global,
    ast.Nonlocal,
    ast.Delete,
    ast.With,
    ast.AsyncWith,
    ast.Try,
    ast.Raise,
    ast.ClassDef,
    ast.Yield,
    ast.YieldFrom,
    ast.Await,
    ast.AsyncFunctionDef,
    ast.AsyncFor,
)

_ALLOWED_ATTRS = frozenset(
    {
        # Safe ndarray attributes/methods
        "shape", "size", "dtype", "astype", "clip", "copy", "min", "max", "mean", "sum", "reshape",
        "argmax", "argmin",
        # Safe dict/list/state helpers
        "get", "keys", "values", "items", "setdefault", "clear", "append",
        # Safe numpy module math functions
        "sin", "cos", "tan", "arcsin", "arccos", "arctan", "arctan2", "sinh", "cosh", "tanh",
        "exp", "log", "log2", "log10", "sqrt", "abs", "power", "mod", "fmod", "floor", "ceil",
        "round", "sign", "clip", "where", "minimum", "maximum", "linspace", "arange", "zeros", "ones",
        "full", "zeros_like", "ones_like", "full_like", "stack", "concatenate", "tile", "repeat",
        "roll", "convolve", "interp", "mean", "sum", "min", "max", "pi", "e", "float32",
    }
)


class ShaderSecurityError(ValueError):
    """Raised when an AI shader contains unsafe syntax or disallowed operations."""


class ShaderStateBox:
    """Bounded per-layer state container (<= 64 KB total) for stateful shaders (Fire2012, Ripples, trails)."""

    MAX_BYTES = 65536
    MAX_KEYS = 32

    def __init__(self) -> None:
        self._data: Dict[str, Any] = {}
        self._sizes: Dict[str, int] = {}
        self._total_bytes: int = 0

    @staticmethod
    def _estimate_size(val: Any) -> int:
        if isinstance(val, np.ndarray):
            return int(val.nbytes)
        if isinstance(val, (int, float, bool)):
            return 16
        if isinstance(val, (list, tuple)):
            return min(65537, len(val) * 16 + 32)
        if isinstance(val, str):
            return len(val.encode("utf-8", errors="ignore")) + 32
        return 64

    def get(self, key: str, default: Any = None) -> Any:
        return self._data.get(str(key), default)

    def setdefault(self, key: str, default: Any = None) -> Any:
        k = str(key)
        if k in self._data:
            return self._data[k]
        self[k] = default
        return self._data[k]

    def __getitem__(self, key: str) -> Any:
        return self._data[str(key)]

    def __setitem__(self, key: str, value: Any) -> None:
        k = str(key)
        if isinstance(value, np.ndarray):
            if value.dtype != np.float32 and value.dtype != np.int32 and value.dtype != np.bool_:
                value = value.astype(np.float32)
            value = value.copy()
        sz = self._estimate_size(value)
        old_sz = self._sizes.get(k, 0)
        if (k not in self._data) and len(self._data) >= self.MAX_KEYS:
            raise ShaderSecurityError(f"Shader ctx['state'] exceeded {self.MAX_KEYS} keys limit")
        if (self._total_bytes - old_sz + sz) > self.MAX_BYTES:
            raise ShaderSecurityError(f"Shader ctx['state'] exceeded {self.MAX_BYTES} byte memory budget")
        self._data[k] = value
        self._sizes[k] = sz
        self._total_bytes = self._total_bytes - old_sz + sz

    def __contains__(self, key: object) -> bool:
        return str(key) in self._data

    def clear(self) -> None:
        self._data.clear()
        self._sizes.clear()
        self._total_bytes = 0

    def keys(self):
        return self._data.keys()


def validate_shader_ast(code: str) -> ast.Module:
    if not code or not code.strip():
        raise ShaderSecurityError("Shader code is empty")
    if len(code) > 20000:
        raise ShaderSecurityError("Shader code exceeds 20 KB limit")
    try:
        tree = ast.parse(code, mode="exec")
    except SyntaxError as exc:
        raise ShaderSecurityError(f"Shader syntax error on line {exc.lineno}: {exc.msg}") from exc

    has_shade_fn = False
    for node in ast.walk(tree):
        if isinstance(node, _FORBIDDEN_AST_NODES):
            raise ShaderSecurityError(f"Disallowed construct in shader: {type(node).__name__}")
        if isinstance(node, ast.FunctionDef) and node.name == "shade":
            has_shade_fn = True
        if isinstance(node, ast.Name):
            if node.id.startswith("_"):
                raise ShaderSecurityError(f"Private/dunder identifier '{node.id}' not allowed")
            if node.id in ("eval", "exec", "compile", "open", "input", "breakpoint", "getattr", "setattr", "delattr", "globals", "locals", "vars", "dir", "type", "object", "super", "memoryview", "bytearray", "bytes"):
                raise ShaderSecurityError(f"Disallowed builtin '{node.id}'")
        if isinstance(node, ast.Attribute):
            if node.attr.startswith("_"):
                raise ShaderSecurityError(f"Dunder attribute '.{node.attr}' not allowed")
            if node.attr not in _ALLOWED_ATTRS:
                raise ShaderSecurityError(f"Attribute '.{node.attr}' is not in shader allowlist")
        if isinstance(node, ast.While):
            raise ShaderSecurityError("`while` loops are not allowed in shaders (use vectorized NumPy math)")

    if not has_shade_fn:
        raise ShaderSecurityError("Shader must define `def shade(ctx):` returning `(r, g, b)` or RGB array")
    return tree


def _bounded_shape(shape: Any) -> Any:
    if isinstance(shape, int):
        if shape < 0 or shape > 4096:
            raise ShaderSecurityError("Shader array allocation capped at 4096 elements")
        return shape
    if isinstance(shape, (tuple, list)):
        tot = 1
        for d in shape:
            di = int(d)
            if di < 0 or di > 4096:
                raise ShaderSecurityError("Shader array dimension out of bounds")
            tot *= di
        if tot > 16384:
            raise ShaderSecurityError("Shader array allocation capped at 16384 elements")
        return tuple(int(d) for d in shape)
    raise ShaderSecurityError("Invalid array shape in shader")


class _SafeNpProxy:
    """Expose ONLY safe bounded pure-math NumPy operations to AI shaders."""
    pi = math.pi
    e = math.e
    float32 = np.float32
    sin = staticmethod(np.sin)
    cos = staticmethod(np.cos)
    tan = staticmethod(np.tan)
    arcsin = staticmethod(np.arcsin)
    arccos = staticmethod(np.arccos)
    arctan = staticmethod(np.arctan)
    arctan2 = staticmethod(np.arctan2)
    sinh = staticmethod(np.sinh)
    cosh = staticmethod(np.cosh)
    tanh = staticmethod(np.tanh)
    exp = staticmethod(np.exp)
    log = staticmethod(np.log)
    log2 = staticmethod(np.log2)
    log10 = staticmethod(np.log10)
    sqrt = staticmethod(np.sqrt)
    abs = staticmethod(np.abs)
    power = staticmethod(np.power)
    mod = staticmethod(np.mod)
    fmod = staticmethod(np.fmod)
    floor = staticmethod(np.floor)
    ceil = staticmethod(np.ceil)
    round = staticmethod(np.round)
    sign = staticmethod(np.sign)
    clip = staticmethod(np.clip)
    where = staticmethod(np.where)
    minimum = staticmethod(np.minimum)
    maximum = staticmethod(np.maximum)
    mean = staticmethod(np.mean)
    sum = staticmethod(np.sum)
    min = staticmethod(np.min)
    max = staticmethod(np.max)
    roll = staticmethod(np.roll)
    convolve = staticmethod(np.convolve)
    concatenate = staticmethod(np.concatenate)
    stack = staticmethod(np.stack)
    interp = staticmethod(np.interp)
    zeros_like = staticmethod(np.zeros_like)
    ones_like = staticmethod(np.ones_like)
    full_like = staticmethod(np.full_like)

    @staticmethod
    def linspace(start: float, stop: float, num: int = 50, **kw: Any) -> np.ndarray:
        n = int(num)
        if n < 0 or n > 4096:
            raise ShaderSecurityError("linspace capped at 4096 elements")
        return np.linspace(start, stop, n, dtype=np.float32)

    @staticmethod
    def arange(*args: Any, **kw: Any) -> np.ndarray:
        arr = np.arange(*args, dtype=np.float32)
        if arr.size > 4096:
            raise ShaderSecurityError("arange capped at 4096 elements")
        return arr

    @staticmethod
    def zeros(shape: Any, dtype: Any = np.float32) -> np.ndarray:
        return np.zeros(_bounded_shape(shape), dtype=np.float32)

    @staticmethod
    def ones(shape: Any, dtype: Any = np.float32) -> np.ndarray:
        return np.ones(_bounded_shape(shape), dtype=np.float32)

    @staticmethod
    def full(shape: Any, fill_value: float, dtype: Any = np.float32) -> np.ndarray:
        return np.full(_bounded_shape(shape), fill_value, dtype=np.float32)

    @staticmethod
    def tile(a: Any, reps: Any) -> np.ndarray:
        out = np.tile(np.asarray(a, dtype=np.float32), reps)
        if out.size > 16384:
            raise ShaderSecurityError("tile capped at 16384 elements")
        return out

    @staticmethod
    def repeat(a: Any, repeats: Any, axis: Optional[int] = None) -> np.ndarray:
        out = np.repeat(np.asarray(a, dtype=np.float32), repeats, axis=axis)
        if out.size > 16384:
            raise ShaderSecurityError("repeat capped at 16384 elements")
        return out


_SAFE_NP = _SafeNpProxy()


def _safe_range(*args: Any) -> range:
    r = range(*args)
    if len(r) > 64:
        raise ShaderSecurityError("Shader `range()` capped at 64 iterations (use vectorized arrays instead)")
    return r


@functools.lru_cache(maxsize=128)
def _compile_shader_cached(code_hash: str, code: str) -> Callable[[Dict[str, Any]], Any]:
    tree = validate_shader_ast(code)
    compiled = compile(tree, f"<ai_shader:{code_hash[:8]}>", "exec")

    def _fract(v: Any) -> Any:
        arr = np.asarray(v, dtype=np.float32)
        return arr - np.floor(arr)

    def _lerp(a: Any, b: Any, f: Any) -> Any:
        return a * (1.0 - f) + b * f

    def _clamp(v: Any, lo: float = 0.0, hi: float = 1.0) -> Any:
        return np.clip(v, lo, hi)

    def _dist3d(x: Any, y: Any, z: Any, cx: float = 0.0, cy: float = 0.0, cz: float = 0.0) -> np.ndarray:
        return np.sqrt((x - cx) ** 2 + (y - cy) ** 2 + (z - cz) ** 2).astype(np.float32)

    safe_builtins = {
        "abs": abs,
        "min": min,
        "max": max,
        "int": int,
        "float": float,
        "bool": bool,
        "str": str,
        "list": list,
        "tuple": tuple,
        "dict": dict,
        "len": len,
        "range": _safe_range,
        "enumerate": enumerate,
        "zip": zip,
        "sum": sum,
        "round": round,
        "True": True,
        "False": False,
        "None": None,
    }
    env: Dict[str, Any] = {
        "__builtins__": safe_builtins,
        "np": _SAFE_NP,
        "pi": math.pi,
        "tau": TAU,
        "sin": np.sin,
        "cos": np.cos,
        "tan": np.tan,
        "atan2": np.arctan2,
        "exp": np.exp,
        "sqrt": np.sqrt,
        "abs": np.abs,
        "clip": np.clip,
        "clamp": _clamp,
        "where": np.where,
        "minimum": np.minimum,
        "maximum": np.maximum,
        "floor": np.floor,
        "ceil": np.ceil,
        "mod": np.mod,
        "fract": _fract,
        "lerp": _lerp,
        "mix": _lerp,
        "smoothstep": smoothstep,
        "smootherstep": smootherstep,
        "noise3d": noise3d_vec,
        "dist3d": _dist3d,
        "hsv": hsv_to_rgb_vec,
        "hex_rgb": hex_to_rgb01,
    }
    exec(compiled, env, env)
    fn = env.get("shade")
    if not callable(fn):
        raise ShaderSecurityError("Shader `shade` is not callable")
    return fn


def compile_ai_shader(code: str) -> Callable[[Dict[str, Any]], Any]:
    h = hashlib.sha256(code.encode("utf-8")).hexdigest()
    return _compile_shader_cached(h, code)


def eval_ai_shader(
    code: str,
    x: np.ndarray,
    y: np.ndarray,
    z: np.ndarray,
    u: np.ndarray,
    v: np.ndarray,
    t_sec: float,
    local_t: float,
    progress: float,
    duration_sec: float,
    frame_idx: int,
    fps: int,
    pal_arr: np.ndarray,
    slider_values: Dict[str, Any],
    audio_state: Dict[str, Any],
    model_name: str = "",
    video_state: Optional[Dict[str, Any]] = None,
    prev_rgb: Optional[np.ndarray] = None,
    last_rgb: Optional[np.ndarray] = None,
    state_box: Optional[ShaderStateBox] = None,
    extra_ctx: Optional[Dict[str, Any]] = None,
) -> np.ndarray:
    """Execute a compiled AI Shader safely with total room/audio/video/layer/state context."""
    n = u.shape[0]
    fn = compile_ai_shader(code)

    def _palette_fn(val: Any, cyclic: bool = True) -> np.ndarray:
        return sample_palette(pal_arr, np.asarray(val, dtype=np.float32), cyclic=cyclic)

    def _stem_fn(name: str, default: float = 0.0) -> float:
        stems = audio_state.get("stems") or {}
        return float(stems.get(str(name).lower(), default))

    ex = extra_ctx or {}
    r_sph = ex.get("_r_sph")
    theta_sph = ex.get("_theta_sph")
    phi_sph = ex.get("_phi_sph")
    idx_arr = ex.get("_idx_arr")
    if r_sph is None or getattr(r_sph, "shape", None) != (n,):
        r_sph = np.sqrt(x * x + y * y + z * z).astype(np.float32)
        theta_sph = np.arctan2(z, x).astype(np.float32)
        phi_sph = np.arctan2(y, np.sqrt(x * x + z * z) + 1e-6).astype(np.float32)
    if idx_arr is None or getattr(idx_arr, "shape", None) != (n,):
        idx_arr = np.arange(n, dtype=np.float32)

    vs = video_state or {}
    if not vs:
        zero3 = np.zeros(3, dtype=np.float32)

        def _no_vid_sample(su: Any, sv: Any) -> np.ndarray:
            arr = np.asarray(su, dtype=np.float32)
            return np.zeros((arr.size, 3), dtype=np.float32)

        def _no_vid_edge(side: str = "top") -> np.ndarray:
            return zero3

        vs = {
            "has_video": False,
            "video_luma": 0.0,
            "video_dom_rgb": zero3,
            "video_motion": 0.0,
            "video_sample": _no_vid_sample,
            "video_edge_rgb": _no_vid_edge,
        }

    dt_val = float(ex.get("dt", 1.0 / max(10, fps)))
    fft_bands = np.asarray(audio_state.get("fft_bands") or [0.0] * 8, dtype=np.float32)
    if fft_bands.size != 8:
        fft_bands = np.zeros(8, dtype=np.float32)
    bpm_val = float(audio_state.get("bpm", 120.0))
    beat_p = float(audio_state.get("beat_phase", 0.0))
    bar_p = float(audio_state.get("bar_phase", ((t_sec * bpm_val / 60.0) / 4.0) % 1.0))

    prev_arr = prev_rgb if (prev_rgb is not None and prev_rgb.shape == (n, 3)) else np.zeros((n, 3), dtype=np.float32)
    last_arr = last_rgb if (last_rgb is not None and last_rgb.shape == (n, 3)) else np.zeros((n, 3), dtype=np.float32)
    sbox = state_box if state_box is not None else ShaderStateBox()

    ctx: Dict[str, Any] = {
        "x": x,
        "y": y,
        "z": z,
        "u": u,
        "v": v,
        "r": r_sph,
        "theta": theta_sph,
        "phi": phi_sph,
        "idx": idx_arr,
        "count": n,
        "is_hue": ex.get("is_hue") if ex.get("is_hue") is not None else np.zeros(n, dtype=np.float32),
        "led_model_idx": ex.get("led_model_idx") if ex.get("led_model_idx") is not None else np.zeros(n, dtype=np.float32),
        "models": ex.get("models") or {},
        "t": float(t_sec),
        "local_t": float(local_t),
        "dt": dt_val,
        "progress": float(progress),
        "duration": float(duration_sec),
        "frame": int(frame_idx),
        "tick": int(ex.get("tick", frame_idx)),
        "allow_128hz": bool(ex.get("allow_128hz", True)),
        "controller_name": str(ex.get("controller_name", "")),
        "strip_index": int(ex.get("strip_index", 0)),
        "fps": int(fps),
        "bpm": bpm_val,
        "beat": beat_p,
        "beat_phase": beat_p,
        "beat_pulse": float(audio_state.get("beat_pulse", 0.0)),
        "bar_phase": bar_p,
        "has_audio": bool(audio_state.get("has_audio", False)),
        "bass": float(audio_state.get("bass", 0.0)),
        "mid": float(audio_state.get("mid", 0.0)),
        "high": float(audio_state.get("high", 0.0)),
        "rms": float(audio_state.get("rms", 0.0)),
        "onset": float(audio_state.get("onset", 0.0)),
        "centroid": float(audio_state.get("centroid", 0.5)),
        "fft_bands": fft_bands,
        "audio": audio_state,
        "stem": _stem_fn,
        "has_video": bool(vs.get("has_video", False)),
        "video_luma": float(vs.get("video_luma", 0.0)),
        "video_dom_rgb": vs.get("video_dom_rgb"),
        "video_motion": float(vs.get("video_motion", 0.0)),
        "video_sample": vs.get("video_sample"),
        "video_edge_rgb": vs.get("video_edge_rgb"),
        "palette": _palette_fn,
        "colors": pal_arr,
        "prev_rgb": prev_arr,
        "last_rgb": last_arr,
        "state": sbox,
        "p": slider_values,
        "params": slider_values,
        "model": model_name,
    }
    res = fn(ctx)
    if isinstance(res, np.ndarray):
        if res.ndim == 2 and res.shape == (n, 3):
            return np.clip(res, 0.0, 1.0).astype(np.float32)
        if res.ndim == 1 and res.shape[0] == 3:
            return np.broadcast_to(np.clip(res, 0.0, 1.0).astype(np.float32), (n, 3)).copy()
    if isinstance(res, (tuple, list)) and len(res) == 3:
        r = np.broadcast_to(np.asarray(res[0], dtype=np.float32), (n,))
        g = np.broadcast_to(np.asarray(res[1], dtype=np.float32), (n,))
        b = np.broadcast_to(np.asarray(res[2], dtype=np.float32), (n,))
        return np.clip(np.stack([r, g, b], axis=-1), 0.0, 1.0).astype(np.float32)
    raise ShaderSecurityError("AI Shader `shade(ctx)` must return `(r, g, b)` or an `(N, 3)` RGB array")


# ----------------------------------------------------------------------
# 38 Built-In Vectorized High-FPS Effect Renderers
# ----------------------------------------------------------------------
class _FxCtx:
    """Zero-dict-overhead render context shared across O(1)-dispatched effect renderers."""
    __slots__ = (
        "p", "u", "v", "x", "y", "z", "t_sec", "local_t", "progress",
        "duration_sec", "frame_idx", "fps", "pal_arr", "audio", "n",
        "clip", "model_name", "video", "prev_rgb", "last_rgb", "state_box", "extra_ctx",
    )

    def __init__(
        self,
        p: Dict[str, Any],
        u: np.ndarray,
        v: np.ndarray,
        x: np.ndarray,
        y: np.ndarray,
        z: np.ndarray,
        t_sec: float,
        local_t: float,
        progress: float,
        duration_sec: float,
        frame_idx: int,
        fps: int,
        pal_arr: np.ndarray,
        audio: Dict[str, Any],
        clip: Optional[TimelineClip],
        model_name: str,
        video: Optional[Dict[str, Any]],
        prev_rgb: Optional[np.ndarray],
        last_rgb: Optional[np.ndarray],
        state_box: Optional[ShaderStateBox],
        extra_ctx: Optional[Dict[str, Any]],
    ) -> None:
        self.p = p
        self.u = u
        self.v = v
        self.x = x
        self.y = y
        self.z = z
        self.t_sec = t_sec
        self.local_t = local_t
        self.progress = progress
        self.duration_sec = duration_sec
        self.frame_idx = frame_idx
        self.fps = fps
        self.pal_arr = pal_arr
        self.audio = audio
        self.n = u.shape[0]
        self.clip = clip
        self.model_name = model_name
        self.video = video
        self.prev_rgb = prev_rgb
        self.last_rgb = last_rgb
        self.state_box = state_box
        self.extra_ctx = extra_ctx

    def pf(self, key: str, default: float) -> float:
        try:
            return float(self.p.get(key, default))
        except Exception:
            return float(default)

    def pb(self, key: str, default: bool) -> bool:
        return bool(self.p.get(key, default))

    def ps(self, key: str, default: str) -> str:
        val = self.p.get(key, default)
        return str(val) if val is not None else default


_EFFECT_RENDERERS: Dict[str, Callable[[_FxCtx], np.ndarray]] = {}


def _register_effect(name: str) -> Callable[[Callable[[_FxCtx], np.ndarray]], Callable[[_FxCtx], np.ndarray]]:
    def _wrap(fn: Callable[[_FxCtx], np.ndarray]) -> Callable[[_FxCtx], np.ndarray]:
        _EFFECT_RENDERERS[name] = fn
        return fn
    return _wrap

@_register_effect("on")
def _fx_on(c: _FxCtx) -> np.ndarray:
    pf = c.pf
    pb = c.pb
    local_t, progress, pal_arr, n = c.local_t, c.progress, c.pal_arr, c.n
    s_lvl = pf("start_level", 1.0)
    e_lvl = pf("end_level", 1.0)
    lvl = s_lvl + (e_lvl - s_lvl) * progress
    pulse_hz = pf("pulse_hz", 0.0)
    if pulse_hz > 0.01:
        lvl *= 0.55 + 0.45 * math.sin(local_t * pulse_hz * TAU)
    if pb("cycle_colors", False):
        col = sample_palette(pal_arr, np.full(n, progress, dtype=np.float32), cyclic=True)
    else:
        col = np.broadcast_to(pal_arr[0], (n, 3)).copy()
    return np.clip(col * lvl, 0.0, 1.0)

@_register_effect("off")
def _fx_off(c: _FxCtx) -> np.ndarray:
    pf = c.pf
    pal_arr, n = c.pal_arr, c.n
    lvl = max(0.0, min(0.25, pf("level", 0.0)))
    if lvl <= 1e-4:
        return np.zeros((n, 3), dtype=np.float32)
    return np.clip(np.broadcast_to(pal_arr[0], (n, 3)).copy() * lvl, 0.0, 1.0)

@_register_effect("color_wash")
def _fx_color_wash(c: _FxCtx) -> np.ndarray:
    pf = c.pf
    ps = c.ps
    u, v, x, y, z, local_t, progress, pal_arr, n = c.u, c.v, c.x, c.y, c.z, c.local_t, c.progress, c.pal_arr, c.n
    cycles = pf("cycles", 1.5)
    grad = pf("spatial_grad", 0.35)
    direction = ps("direction", "horizontal")
    if direction == "time":
        coord = np.zeros(n, dtype=np.float32)
    elif direction == "vertical":
        coord = v
    elif direction == "depth":
        coord = (z + 1.0) * 0.5
    elif direction == "radial":
        coord = np.sqrt(x * x + y * y + z * z) * 0.6
    else:
        coord = u
    phase = progress * cycles + coord * grad
    rgb = sample_palette(pal_arr, phase, cyclic=True)
    shim = pf("shimmer", 0.0)
    if shim > 0.01:
        h1, _, h3 = _pixel_hashes(n, 7)
        mod = 1.0 - shim * (0.5 + 0.5 * np.sin(local_t * (5.0 + h3 * 6.0) + h1 * TAU))
        rgb = rgb * mod[:, None]
    return np.clip(rgb, 0.0, 1.0)

@_register_effect("bars")
def _fx_bars(c: _FxCtx) -> np.ndarray:
    pf = c.pf
    pb = c.pb
    ps = c.ps
    u, v, z, progress, pal_arr = c.u, c.v, c.z, c.progress, c.pal_arr
    cycles = pf("cycles", 2.0)
    repeat = max(0.25, pf("repeat", 2.0))
    direction = ps("direction", "right")
    soft = max(0.01, pf("softness", 0.14))
    if direction == "up":
        axis = v - progress * cycles
    elif direction == "down":
        axis = v + progress * cycles
    elif direction == "left":
        axis = u + progress * cycles
    elif direction == "expand":
        axis = np.abs(u - 0.5) * 2.0 - progress * cycles
    elif direction == "compress":
        axis = np.abs(u - 0.5) * 2.0 + progress * cycles
    elif direction == "depth":
        axis = (z + 1.0) * 0.5 - progress * cycles
    else:
        axis = u - progress * cycles

    k = pal_arr.shape[0]
    bar_pos = np.mod(axis * repeat, 1.0) * k
    bar_i = np.floor(bar_pos).astype(np.int32) % k
    bar_f = bar_pos - np.floor(bar_pos)
    next_i = (bar_i + 1) % k
    # Sub-pixel anti-aliased bar boundary transition
    blend_edge = smoothstep(1.0 - soft, 1.0, bar_f)[:, None]
    rgb = pal_arr[bar_i] * (1.0 - blend_edge) + pal_arr[next_i] * blend_edge
    if pb("shading_3d", True):
        shade = 0.25 + 0.75 * np.sin(bar_f * math.pi)
        rgb = rgb * shade[:, None]
    if pb("highlight", False):
        hi = np.exp(-((bar_f - 0.08) / 0.06) ** 2)[:, None] * 0.85
        rgb = np.clip(rgb + hi, 0.0, 1.0)
    return np.clip(rgb, 0.0, 1.0)

@_register_effect("spirals")
def _fx_spirals(c: _FxCtx) -> np.ndarray:
    pf = c.pf
    pb = c.pb
    u, x, y, z, local_t, pal_arr = c.u, c.x, c.y, c.z, c.local_t, c.pal_arr
    arms = max(1.0, round(pf("count", 3.0)))
    twist = pf("twist", 2.2)
    thickness = max(0.05, min(0.98, pf("thickness", 0.45)))
    speed = pf("speed", 2.0)
    ang = np.arctan2(z, x) / TAU
    phase = ang * arms + y * twist + u * 1.5 - local_t * speed * 0.4
    frac = np.mod(phase, 1.0)
    dist_center = np.abs(frac - 0.5) * 2.0
    if pb("blend", True):
        mask = np.clip(1.0 - smoothstep(thickness * 0.35, thickness, dist_center), 0.0, 1.0)
    else:
        mask = np.clip(1.0 - smoothstep(thickness - 0.06, thickness, dist_center), 0.0, 1.0)
    col = sample_palette(pal_arr, np.floor(phase) / max(1.0, arms) + local_t * 0.08, cyclic=True)
    return np.clip(col * mask[:, None], 0.0, 1.0)

@_register_effect("chase")
def _fx_chase(c: _FxCtx) -> np.ndarray:
    pf = c.pf
    ps = c.ps
    u, local_t, pal_arr = c.u, c.local_t, c.pal_arr
    arches = max(1.0, round(pf("arches", 3.0)))
    speed = pf("speed", 2.5)
    width = max(0.015, pf("width", 0.16))
    tail = max(0.05, pf("tail", 0.55))
    style = ps("style", "forward")
    ph = local_t * speed * 0.35

    def _arch_intensity(coord: np.ndarray, offset: float) -> np.ndarray:
        d = np.mod(offset - coord * arches, 1.0)
        head = np.exp(-((np.minimum(d, 1.0 - d)) / (width * 0.45)) ** 2)
        trail = np.where(d < tail, np.power(np.clip(1.0 - d / tail, 0.0, 1.0), 1.8), 0.0)
        return np.maximum(head, trail).astype(np.float32)

    if style == "reverse":
        inten = _arch_intensity(1.0 - u, ph)
    elif style == "bounce":
        bpos = 0.5 - 0.5 * math.cos(ph * TAU)
        dist = np.abs(u - bpos)
        inten = np.exp(-((dist / (width * 0.65)) ** 2)).astype(np.float32)
    elif style == "dual":
        inten = np.maximum(_arch_intensity(u, ph), _arch_intensity(1.0 - u, ph))
    elif style == "center_out":
        inten = _arch_intensity(np.abs(u - 0.5) * 2.0, ph)
    else:
        inten = _arch_intensity(u, ph)
    col = sample_palette(pal_arr, u * 0.7 + ph * 0.25, cyclic=True)
    return np.clip(col * inten[:, None], 0.0, 1.0)

@_register_effect("butterflies")
def _fx_butterflies(c: _FxCtx) -> np.ndarray:
    pf = c.pf
    pb = c.pb
    ps = c.ps
    u, v, x, y, z, local_t, pal_arr = c.u, c.v, c.x, c.y, c.z, c.local_t, c.pal_arr
    style = ps("style", "classic")
    speed = pf("speed", 1.5)
    chunks = pf("chunks", 3.0)
    tt = local_t * speed
    ux = (u - 0.5) * chunks * 2.0
    vy = (v - 0.5) * chunks * 2.0
    if style == "prism":
        val = np.sin(ux * 2.2 + tt) * np.cos(vy * 2.2 - tt * 0.8) + np.sin((x + z) * chunks + tt * 1.3)
    elif style == "helix":
        val = np.sin(ux * 3.0 + np.sin(vy * 2.0 + tt) + tt)
    elif style == "ripple":
        r = np.sqrt(ux * ux + vy * vy + z * z * chunks)
        val = np.sin(r * 3.0 - tt * 2.5) * np.cos(np.arctan2(y, x) * 3.0 + tt)
    elif style == "kaleido":
        val = np.cos(np.abs(ux) * 2.5 - tt) + np.sin(np.abs(vy) * 2.5 + tt)
    else:
        num = ux * ux - vy * vy
        den = ux * ux + vy * vy + 0.15
        val = np.sin((num / den) * math.pi + tt * 1.7) + 0.4 * np.cos(u * chunks * math.pi - tt)
    hue = np.mod(val * 0.35 + tt * 0.09, 1.0)
    if pb("use_palette", True):
        return sample_palette(pal_arr, hue, cyclic=True)
    return hsv_to_rgb_vec(hue, np.ones_like(hue), np.full_like(hue, 0.95))

@_register_effect("fire")
def _fx_fire(c: _FxCtx) -> np.ndarray:
    pf = c.pf
    pb = c.pb
    u, x, y, z, local_t, pal_arr = c.u, c.x, c.y, c.z, c.local_t, c.pal_arr
    height = max(0.1, pf("height", 0.85))
    speed = pf("speed", 2.4)
    turb = pf("turbulence", 1.0)
    h_shift = pf("hue_shift", 0.0)
    axis = np.clip((y + 1.0) * 0.5 if np.ptp(y) > 0.15 else u, 0.0, 1.0)
    flicker = noise3d_vec(x * 2.4 * turb, axis * 3.6 * turb - local_t * speed * 1.9, z * 2.4 * turb + local_t * 0.6)
    flicker2 = noise3d_vec(x * 5.2 * turb + 1.7, axis * 7.5 * turb - local_t * speed * 3.3, z * 4.8 * turb)
    heat = np.clip(1.0 - (axis / height) + (flicker * 0.28 + flicker2 * 0.14), 0.0, 1.0)
    heat = np.power(heat, 1.35)
    if pb("use_palette", False):
        rgb = sample_palette(pal_arr, heat, cyclic=False) * smoothstep(0.03, 0.25, heat)[:, None]
    else:
        r = np.clip(heat * 2.5, 0.0, 1.0)
        g = np.clip((heat - 0.30) * 2.2, 0.0, 1.0)
        b = np.clip((heat - 0.72) * 3.2, 0.0, 1.0)
        rgb = np.stack([r, g, b], axis=-1).astype(np.float32)
        if abs(h_shift) > 0.005:
            hh, ss, vv = rgb_to_hsv_vec(rgb)
            rgb = hsv_to_rgb_vec(hh + h_shift, ss, vv)
    return np.clip(rgb, 0.0, 1.0)

@_register_effect("plasma")
def _fx_plasma(c: _FxCtx) -> np.ndarray:
    pf = c.pf
    ps = c.ps
    x, y, z, local_t, pal_arr = c.x, c.y, c.z, c.local_t, c.pal_arr
    speed = pf("speed", 1.6)
    scale = pf("scale", 2.8)
    style = ps("style", "liquid")
    tt = local_t * speed
    px, py, pz = x * scale, y * scale, z * scale
    if style == "aurora":
        val = np.sin(px * 1.1 + tt) * 0.5 + np.cos(py * 1.8 - tt * 0.7 + np.sin(px + tt * 0.5)) * 0.5 + noise3d_vec(px * 0.6, py * 0.6 - tt * 0.4, pz * 0.6) * 0.4
    elif style == "electric":
        d = np.sin(px * 2.2 + tt * 2.0) * np.sin(py * 2.2 - tt * 1.6) + np.cos(pz * 2.0 + tt * 1.3)
        val = np.power(np.abs(d * 0.5), 0.6)
    elif style == "nebula":
        r = np.sqrt(px * px + py * py + pz * pz)
        val = np.sin(r * 1.6 - tt) * 0.5 + noise3d_vec(px * 0.8 + tt * 0.25, py * 0.8, pz * 0.8 - tt * 0.2) * 0.6
    else:
        val = (
            np.sin(px + tt)
            + np.sin(py * 1.3 - tt * 0.8)
            + np.sin((px + py + pz) * 0.7 + tt * 1.1)
            + np.sin(np.sqrt(px * px + py * py + pz * pz + 0.1) * 1.4 - tt * 1.3)
        ) * 0.25
    phase = val * 0.5 + 0.5 + tt * 0.06
    return sample_palette(pal_arr, phase, cyclic=True)

@_register_effect("wave")
def _fx_wave(c: _FxCtx) -> np.ndarray:
    pf = c.pf
    pb = c.pb
    ps = c.ps
    u, v, local_t, pal_arr = c.u, c.v, c.local_t, c.pal_arr
    wf = ps("waveform", "sine")
    freq = pf("frequency", 2.5)
    speed = pf("speed", 2.2)
    thick = max(0.05, pf("thickness", 0.45))
    fill = pb("fill", False)
    ph = u * freq - local_t * speed * 0.5
    if wf == "triangle":
        wv = 1.0 - 4.0 * np.abs(np.mod(ph, 1.0) - 0.5)
    elif wf == "square":
        wv = np.tanh(np.sin(ph * TAU) * 6.0)  # Smooth anti-aliased square wave!
    elif wf == "sawtooth":
        wv = 2.0 * np.mod(ph, 1.0) - 1.0
    elif wf == "decay":
        wv = np.sin(ph * TAU) * np.exp(-u * 2.2)
    else:
        wv = np.sin(ph * TAU)
    target_v = 0.5 + 0.45 * wv
    if fill:
        mask = smoothstep(v - 0.08, v + 0.08, target_v)
    else:
        dist = np.abs(v - target_v) if np.ptp(v) > 0.1 else np.abs(0.5 - (0.5 + 0.5 * wv))
        mask = np.clip(1.0 - smoothstep(thick * 0.3, thick, dist), 0.0, 1.0)
    col = sample_palette(pal_arr, u + local_t * 0.15, cyclic=True)
    return np.clip(col * mask[:, None], 0.0, 1.0)

@_register_effect("pinwheel")
def _fx_pinwheel(c: _FxCtx) -> np.ndarray:
    pf = c.pf
    x, y, z, local_t, pal_arr = c.x, c.y, c.z, c.local_t, c.pal_arr
    arms = max(1.0, round(pf("arms", 4.0)))
    twist = pf("twist", 1.5)
    speed = pf("speed", 1.8)
    thick = max(0.08, pf("thickness", 0.55))
    cx = pf("center_x", 0.0)
    cy = pf("center_y", 0.0)
    dx = x - cx
    dy = y - cy
    r = np.sqrt(dx * dx + dy * dy + z * z * 0.25)
    ang = np.arctan2(dy, dx) / TAU
    phase = ang * arms + r * twist - local_t * speed * 0.35
    frac = np.mod(phase, 1.0)
    dist = np.abs(frac - 0.5) * 2.0
    mask = np.clip(1.0 - smoothstep(thick * 0.4, thick, dist), 0.0, 1.0)
    col = sample_palette(pal_arr, np.floor(phase) / max(1.0, arms) + r * 0.2, cyclic=True)
    return np.clip(col * mask[:, None], 0.0, 1.0)

@_register_effect("shockwave")
def _fx_shockwave(c: _FxCtx) -> np.ndarray:
    pf = c.pf
    x, y, z, progress, pal_arr = c.x, c.y, c.z, c.progress, c.pal_arr
    r0 = pf("start_radius", 0.0)
    r1 = pf("end_radius", 1.65)
    width = max(0.03, pf("width", 0.25))
    reps = max(1.0, round(pf("repeats", 2.0)))
    accel = pf("accel", 0.4)
    cx, cy, cz = pf("center_x", 0.0), pf("center_y", 0.0), pf("center_z", 0.0)
    sub_p = (progress * reps) % 1.0
    if abs(accel) > 0.05:
        exp_p = math.pow(2.0, accel)
        sub_p = sub_p ** exp_p
    cur_r = r0 + (r1 - r0) * sub_p
    dist3 = np.sqrt((x - cx) ** 2 + (y - cy) ** 2 + (z - cz) ** 2)
    ring = np.exp(-(((dist3 - cur_r) / (width * 0.55)) ** 2)).astype(np.float32)
    col = sample_palette(pal_arr, sub_p + (dist3 - cur_r) * 0.4, cyclic=False)
    return np.clip(col * ring[:, None], 0.0, 1.0)

@_register_effect("strobe")
def _fx_strobe(c: _FxCtx) -> np.ndarray:
    pf = c.pf
    ps = c.ps
    local_t, pal_arr, audio, n = c.local_t, c.pal_arr, c.audio, c.n
    hz = max(0.5, pf("hz", 12.0))
    duty = max(0.04, min(0.9, pf("duty", 0.25)))
    mode = ps("mode", "full")
    density = max(0.05, min(1.0, pf("density", 0.35)))
    sm = max(0.0, min(1.0, pf("smooth", 0.15)))
    cyc = local_t * hz
    frac = cyc - math.floor(cyc)
    if sm > 0.02:
        gate = 1.0 if frac < duty else math.exp(-((frac - duty) / (sm * 0.35 + 0.01)) ** 2)
    else:
        gate = 1.0 if frac < duty else 0.0
    if mode == "beat_burst":
        gate *= float(audio.get("beat_pulse", 1.0))
        col = sample_palette(pal_arr, np.full(n, math.floor(cyc) * 0.25, dtype=np.float32), cyclic=True)
        return np.clip(col * gate, 0.0, 1.0)
    if mode == "alternate":
        step = int(math.floor(cyc)) % 2
        even = (np.arange(n) % 2) == step
        col = sample_palette(pal_arr, np.full(n, math.floor(cyc) * 0.2, dtype=np.float32), cyclic=True)
        return np.clip(col * (gate * even.astype(np.float32))[:, None], 0.0, 1.0)
    if mode == "pixel_sparks":
        slot = int(math.floor(cyc))
        h1, h2, _ = _pixel_hashes(n, slot % 997)
        lit = (h1 < density).astype(np.float32) * gate
        col = sample_palette(pal_arr, h2, cyclic=True)
        return np.clip(col * lit[:, None], 0.0, 1.0)
    col = sample_palette(pal_arr, np.full(n, math.floor(cyc) * 0.25, dtype=np.float32), cyclic=True)
    return np.clip(col * gate, 0.0, 1.0)

@_register_effect("twinkle")
def _fx_twinkle(c: _FxCtx) -> np.ndarray:
    pf = c.pf
    local_t, pal_arr, n = c.local_t, c.pal_arr, c.n
    density = max(0.05, min(1.0, pf("density", 0.45)))
    speed = max(0.1, pf("speed", 1.8))
    sharp = max(0.5, pf("sharpness", 2.4))
    base = max(0.0, min(0.8, pf("base_glow", 0.08)))
    h1, h2, h3 = _pixel_hashes(n, 31)
    ph = local_t * speed * (0.55 + 0.9 * h3) + h1 * 10.0
    # Smooth C2 raised-cosine sparkle envelope (zero low-FPS stepping!)
    cyc = np.mod(ph, 1.0)
    slot = np.floor(ph).astype(np.uint32)
    h_act = (slot * np.uint32(2654435761) + np.arange(n, dtype=np.uint32) * np.uint32(374761393)) & np.uint32(0xFFFF)
    active = (h_act.astype(np.float32) / 65535.0) < density
    env = smootherstep(1.0 - np.abs(cyc * 2.0 - 1.0))
    tw = np.where(active, np.power(env, sharp), 0.0).astype(np.float32)
    lvl = np.clip(base + (1.0 - base) * tw, 0.0, 1.0)
    col = sample_palette(pal_arr, h2 + local_t * 0.04, cyclic=True)
    return np.clip(col * lvl[:, None], 0.0, 1.0)

@_register_effect("shimmer")
def _fx_shimmer(c: _FxCtx) -> np.ndarray:
    pf = c.pf
    u, y, local_t, pal_arr, n = c.u, c.y, c.local_t, c.pal_arr, c.n
    speed = max(0.1, pf("speed", 2.2))
    depth = max(0.05, min(1.0, pf("depth", 0.65)))
    sparkle = max(0.0, min(1.0, pf("sparkle", 0.4)))
    flow = max(0.0, min(1.0, pf("wave_flow", 0.45)))
    h1, h2, h3 = _pixel_hashes(n, 53)
    wave = 0.5 + 0.5 * np.sin(u * 8.0 - local_t * speed * 2.4 + y * 2.5)
    indep = 0.5 + 0.5 * np.sin(local_t * speed * (1.8 + h3 * 2.4) + h1 * TAU)
    mod = (1.0 - flow) * indep + flow * wave
    lvl = (1.0 - depth) + depth * smootherstep(mod)
    if sparkle > 0.02:
        sp_cyc = np.mod(local_t * speed * (0.8 + h2 * 1.4) + h1 * 7.0, 1.0)
        glint = np.power(np.clip(1.0 - np.abs(sp_cyc * 2.0 - 1.0), 0.0, 1.0), 6.0) * sparkle
        lvl = np.clip(lvl + glint * 0.7, 0.0, 1.0)
    col = sample_palette(pal_arr, u * 0.6 + h2 * 0.25 + local_t * 0.12, cyclic=True)
    return np.clip(col * lvl[:, None], 0.0, 1.0)

@_register_effect("garlands")
def _fx_garlands(c: _FxCtx) -> np.ndarray:
    pf = c.pf
    ps = c.ps
    u, v, local_t, pal_arr = c.u, c.v, c.local_t, c.pal_arr
    bands = max(2.0, round(pf("bands", 6.0)))
    speed = pf("speed", 1.5)
    direction = ps("direction", "down")
    axis = (1.0 - v) if direction == "down" else (v if direction == "up" else (u if direction == "right" else 1.0 - u))
    cyc = (local_t * speed * 0.35) % 1.0
    pos = axis * bands
    band_idx = np.floor(pos).astype(np.int32)
    in_band = pos - np.floor(pos)
    # Smooth stacking wave across bands
    fill_front = cyc * (bands + 1.0)
    dist = fill_front - pos
    glow = smoothstep(-0.35, 0.25, dist) * (0.4 + 0.6 * np.sin(in_band * math.pi))
    col = sample_palette(pal_arr, band_idx / bands + math.floor(local_t * speed * 0.35) * 0.2, cyclic=True)
    return np.clip(col * glow[:, None], 0.0, 1.0)

@_register_effect("meteors")
def _fx_meteors(c: _FxCtx) -> np.ndarray:
    pf = c.pf
    ps = c.ps
    u, v, x, y, z, local_t, pal_arr, n = c.u, c.v, c.x, c.y, c.z, c.local_t, c.pal_arr, c.n
    mcount = max(1, min(40, int(round(pf("count", 10.0)))))
    speed = max(0.1, pf("speed", 2.2))
    tail = max(0.04, pf("tail", 0.28))
    direction = ps("direction", "down")
    acc = np.zeros((n, 3), dtype=np.float32)
    mh1, mh2, mh3 = _pixel_hashes(mcount, 97)
    for m in range(mcount):
        m_spd = speed * (0.65 + 0.7 * float(mh3[m]))
        head = (local_t * m_spd * 0.45 + float(mh1[m]) * 3.7) % 1.35 - 0.15
        if direction == "explode_3d":
            r = np.sqrt(x * x + y * y + z * z) / 1.732
            d = head - r
            ang_match = np.exp(-(((np.arctan2(y, x) / TAU % 1.0 - float(mh2[m])) ** 2) / 0.015))
            inten = np.where((d >= 0.0) & (d < tail), np.exp(-d / (tail * 0.35)), 0.0) * ang_match
        elif direction == "implode_3d":
            r = 1.0 - np.sqrt(x * x + y * y + z * z) / 1.732
            d = head - r
            ang_match = np.exp(-(((np.arctan2(y, x) / TAU % 1.0 - float(mh2[m])) ** 2) / 0.015))
            inten = np.where((d >= 0.0) & (d < tail), np.exp(-d / (tail * 0.35)), 0.0) * ang_match
        else:
            if direction == "up":
                coord, perp = v, x
            elif direction == "left":
                coord, perp = 1.0 - u, y
            elif direction == "right":
                coord, perp = u, y
            else:
                coord, perp = 1.0 - v if np.ptp(v) > 0.15 else u, x
            d = head - coord
            lane = (float(mh2[m]) * 2.0 - 1.0)
            perp_w = np.exp(-(((perp - lane) / 0.45) ** 2)) if np.ptp(perp) > 0.15 else 1.0
            inten = np.where((d >= -0.025) & (d < tail), np.exp(-np.maximum(0.0, d) / (tail * 0.32)), 0.0) * perp_w
        col = sample_palette(pal_arr, np.array([float(mh2[m])], dtype=np.float32), cyclic=True)[0]
        acc += inten[:, None].astype(np.float32) * col[None, :]
    return np.clip(acc, 0.0, 1.0)

@_register_effect("snowflakes")
def _fx_snowflakes(c: _FxCtx) -> np.ndarray:
    pf = c.pf
    u, x, y, z, local_t, pal_arr, n = c.u, c.x, c.y, c.z, c.local_t, c.pal_arr, c.n
    fcount = max(2, min(48, int(round(pf("count", 14.0)))))
    speed = max(0.05, pf("speed", 1.0))
    size = max(0.02, pf("size", 0.08))
    swirl = pf("swirl", 0.5)
    fh1, fh2, fh3 = _pixel_hashes(fcount, 131)
    acc = np.zeros((n, 3), dtype=np.float32)
    for i in range(fcount):
        fy = 1.15 - ((local_t * speed * (0.25 + 0.35 * float(fh3[i])) + float(fh1[i])) % 1.3) * 1.8
        fx = (float(fh2[i]) * 2.0 - 1.0) + math.sin(local_t * 1.3 + i) * 0.25 * swirl
        fz = (float(fh3[i]) * 2.0 - 1.0) + math.cos(local_t * 1.1 + i * 1.7) * 0.25 * swirl
        if np.ptp(y) > 0.15:
            d2 = (x - fx) ** 2 + (y - fy) ** 2 + (z - fz) ** 2 * 0.4
        else:
            fu = (fx * 0.5 + 0.5 + local_t * speed * 0.15) % 1.0
            d2 = (u - fu) ** 2
        g = np.exp(-d2 / (size * size + 1e-5)).astype(np.float32)
        col = sample_palette(pal_arr, np.array([float(fh1[i])], dtype=np.float32), cyclic=True)[0]
        acc += g[:, None] * col[None, :]
    return np.clip(acc, 0.0, 1.0)

@_register_effect("vu_meter")
def _fx_vu_meter(c: _FxCtx) -> np.ndarray:
    pf = c.pf
    ps = c.ps
    u, x, y, z, local_t, pal_arr, audio = c.u, c.x, c.y, c.z, c.local_t, c.pal_arr, c.audio
    mode = ps("mode", "center_bar")
    band = ps("band", "bass")
    sens = max(0.1, pf("sensitivity", 1.3))
    floor_glow = max(0.0, min(0.5, pf("floor_glow", 0.04)))
    val = float(audio.get(band, audio.get("rms", 0.0))) * sens
    # Synthetic rhythmic fallback when no audio track is attached so preview still dances!
    if not audio.get("has_audio", False):
        bpm = float(audio.get("bpm", 120.0))
        val = (0.3 + 0.7 * max(0.0, math.sin(local_t * (bpm / 60.0) * math.pi)) ** 2) * sens
    lvl = max(0.0, min(1.0, val))
    if mode == "beat_pulse":
        bp = float(audio.get("beat_pulse", lvl))
        col = sample_palette(pal_arr, u * 0.5 + local_t * 0.1, cyclic=True)
        return np.clip(col * max(floor_glow, min(1.0, bp * sens)), 0.0, 1.0)
    if mode == "band_split":
        b_v = min(1.0, float(audio.get("bass", lvl)) * sens)
        m_v = min(1.0, float(audio.get("mid", lvl * 0.8)) * sens)
        h_v = min(1.0, float(audio.get("high", lvl * 0.6)) * sens)
        w_b = np.exp(-((u - 0.16) / 0.22) ** 2) * b_v
        w_m = np.exp(-((u - 0.50) / 0.22) ** 2) * m_v
        w_h = np.exp(-((u - 0.84) / 0.22) ** 2) * h_v
        c0 = pal_arr[0]
        c1 = pal_arr[min(1, pal_arr.shape[0] - 1)]
        c2 = pal_arr[min(2, pal_arr.shape[0] - 1)]
        rgb = w_b[:, None] * c0 + w_m[:, None] * c1 + w_h[:, None] * c2
        return np.clip(rgb + floor_glow * pal_arr[0], 0.0, 1.0)
    if mode == "onset_ripple":
        ons = float(audio.get("onset", lvl))
        r = np.sqrt(x * x + y * y + z * z) / 1.732
        ring = np.exp(-(((r - (local_t * 1.4 % 1.0)) / 0.18) ** 2)) * min(1.0, max(lvl, ons) * 1.2)
        col = sample_palette(pal_arr, r + local_t * 0.2, cyclic=True)
        return np.clip(col * np.maximum(floor_glow, ring)[:, None], 0.0, 1.0)
    if mode == "level_bar":
        mask = smoothstep(lvl + 0.04, lvl - 0.04, u)
        col = sample_palette(pal_arr, u, cyclic=False)
        return np.clip(col * np.maximum(floor_glow, mask)[:, None], 0.0, 1.0)
    # center_bar
    dist = np.abs(u - 0.5) * 2.0
    mask = smoothstep(lvl + 0.05, lvl - 0.05, dist)
    col = sample_palette(pal_arr, dist, cyclic=False)
    return np.clip(col * np.maximum(floor_glow, mask)[:, None], 0.0, 1.0)

@_register_effect("curtain")
def _fx_curtain(c: _FxCtx) -> np.ndarray:
    pf = c.pf
    ps = c.ps
    u, v, progress, pal_arr = c.u, c.v, c.progress, c.pal_arr
    action = ps("action", "open")
    edge = ps("edge", "center")
    soft = max(0.015, pf("softness", 0.1))
    reps = max(1.0, round(pf("repeats", 1.0)))
    sub_p = (progress * reps) % 1.0
    if action == "open":
        frac = 1.0 - sub_p
    elif action == "close":
        frac = sub_p
    elif action == "open_close":
        frac = abs(sub_p * 2.0 - 1.0)
    else:
        frac = 1.0 - abs(sub_p * 2.0 - 1.0)
    if edge == "left":
        coord = u
    elif edge == "right":
        coord = 1.0 - u
    elif edge == "top":
        coord = 1.0 - v
    elif edge == "bottom":
        coord = v
    else:
        coord = np.abs(u - 0.5) * 2.0
    mask = smoothstep(1.0 - frac - soft, 1.0 - frac + soft, coord)
    edge_hi = np.exp(-(((coord - (1.0 - frac)) / (soft * 0.65)) ** 2)) * 0.6
    col = sample_palette(pal_arr, coord * 0.8 + progress * 0.2, cyclic=False)
    return np.clip(col * mask[:, None] + edge_hi[:, None] * 0.8, 0.0, 1.0)

@_register_effect("morph")
def _fx_morph(c: _FxCtx) -> np.ndarray:
    pf = c.pf
    u, progress, pal_arr = c.u, c.progress, c.pal_arr
    s_pos = pf("start_pos", 0.0)
    e_pos = pf("end_pos", 1.0)
    h_w = max(0.015, pf("head_width", 0.08))
    t_len = max(0.04, pf("tail_len", 0.45))
    reps = max(1.0, round(pf("repeats", 1.0)))
    sub_p = (progress * reps) % 1.0
    head = s_pos + (e_pos - s_pos) * sub_p
    sign = 1.0 if e_pos >= s_pos else -1.0
    d = (head - u) * sign
    head_glow = np.exp(-((d / (h_w * 0.55)) ** 2)).astype(np.float32)
    tail_glow = np.where((d >= 0.0) & (d <= t_len), np.power(np.clip(1.0 - d / t_len, 0.0, 1.0), 1.7), 0.0).astype(np.float32)
    c_head = pal_arr[0]
    c_tail = pal_arr[min(1, pal_arr.shape[0] - 1)]
    rgb = head_glow[:, None] * c_head + tail_glow[:, None] * c_tail * (1.0 - head_glow[:, None] * 0.5)
    return np.clip(rgb, 0.0, 1.0)

@_register_effect("plane_3d")
def _fx_plane_3d(c: _FxCtx) -> np.ndarray:
    pf = c.pf
    ps = c.ps
    x, y, z, local_t, pal_arr = c.x, c.y, c.z, c.local_t, c.pal_arr
    shape = ps("shape", "plane")
    yaw = math.radians(pf("yaw_deg", 25.0))
    pitch = math.radians(pf("pitch_deg", 15.0))
    speed = pf("speed", 1.6)
    thick = max(0.04, pf("thickness", 0.28))
    rep = max(0.25, pf("repeat", 1.5))
    nx = math.cos(pitch) * math.cos(yaw)
    ny = math.sin(pitch)
    nz = math.cos(pitch) * math.sin(yaw)
    proj = x * nx + y * ny + z * nz
    tt = local_t * speed
    if shape == "sphere":
        r = np.sqrt(x * x + y * y + z * z)
        w = np.mod(r * rep - tt * 0.45, 1.0)
        dist = np.abs(w - 0.5) * 2.0
        mask = np.clip(1.0 - smoothstep(thick * 0.3, thick, dist), 0.0, 1.0)
        col = sample_palette(pal_arr, r * 0.5 + tt * 0.1, cyclic=True)
    elif shape == "helix":
        ang = np.arctan2(z, x) / TAU
        w = np.mod(ang * 2.0 + y * rep - tt * 0.5, 1.0)
        dist = np.abs(w - 0.5) * 2.0
        mask = np.clip(1.0 - smoothstep(thick * 0.3, thick, dist), 0.0, 1.0)
        col = sample_palette(pal_arr, (y + 1.0) * 0.5 + tt * 0.12, cyclic=True)
    elif shape == "torus":
        r_xz = np.sqrt(x * x + z * z)
        td = np.sqrt((r_xz - 0.65) ** 2 + y * y)
        w = np.mod(td * rep - tt * 0.4, 1.0)
        dist = np.abs(w - 0.5) * 2.0
        mask = np.clip(1.0 - smoothstep(thick * 0.3, thick, dist), 0.0, 1.0)
        col = sample_palette(pal_arr, np.arctan2(z, x) / TAU + tt * 0.1, cyclic=True)
    elif shape == "cross_beams":
        p1 = np.mod((x * math.cos(tt * 0.7) + z * math.sin(tt * 0.7)) * rep, 1.0)
        p2 = np.mod((y * math.cos(tt * 0.5) - x * math.sin(tt * 0.5)) * rep, 1.0)
        m1 = 1.0 - smoothstep(thick * 0.25, thick, np.abs(p1 - 0.5) * 2.0)
        m2 = 1.0 - smoothstep(thick * 0.25, thick, np.abs(p2 - 0.5) * 2.0)
        mask = np.clip(np.maximum(m1, m2), 0.0, 1.0)
        col = sample_palette(pal_arr, np.where(m1 >= m2, 0.0, 0.5) + tt * 0.08, cyclic=True)
    else:
        w = np.mod(proj * rep * 0.5 - tt * 0.45, 1.0)
        dist = np.abs(w - 0.5) * 2.0
        mask = np.clip(1.0 - smoothstep(thick * 0.3, thick, dist), 0.0, 1.0)
        col = sample_palette(pal_arr, proj * 0.35 + tt * 0.12, cyclic=True)
    return np.clip(col * mask[:, None], 0.0, 1.0)

@_register_effect("single_strand")
def _fx_single_strand(c: _FxCtx) -> np.ndarray:
    pf = c.pf
    pb = c.pb
    ps = c.ps
    u, local_t, progress, pal_arr, n = c.u, c.local_t, c.progress, c.pal_arr, c.n
    mode = ps("mode", "chase")
    if mode == "skips":
        band = max(1.0, pf("band_size", 3.0))
        skip = max(0.0, pf("skip_size", 3.0))
        adv = pf("advance", 2.0)
        period = max(1.0, band + skip)
        # Continuous LED-space coordinate so skips glide smoothly at high FPS
        pos = u * max(4.0, float(n) * 0.25) - local_t * adv * 2.5
        cyc = np.mod(pos, period)
        soft = max(0.15, period * 0.08)
        mask = smoothstep(-soft, soft, cyc) * (1.0 - smoothstep(band - soft, band + soft, cyc))
        seg_idx = np.floor(pos / period)
        col = sample_palette(pal_arr, seg_idx / max(1.0, float(pal_arr.shape[0])), cyclic=True)
        return np.clip(col * mask[:, None], 0.0, 1.0)

    chases = max(1.0, round(pf("chases", 2.0)))
    rots = pf("rotations", 2.0)
    csize = max(0.03, min(0.95, pf("chase_size", 0.22)))
    style = ps("style", "left_right")
    fade3d = pb("fade_3d", True)
    ph = progress * rots

    def _ss_wave(coord: np.ndarray, phase_v: float) -> np.ndarray:
        d = np.mod(phase_v - coord * chases, 1.0)
        if fade3d:
            return np.where(d < csize, np.power(np.clip(1.0 - d / csize, 0.0, 1.0), 1.45), 0.0).astype(np.float32)
        soft = max(0.015, csize * 0.14)
        return (smoothstep(-soft, soft, d) * (1.0 - smoothstep(csize - soft, csize + soft, d))).astype(np.float32)

    if style == "right_left":
        inten = _ss_wave(1.0 - u, ph)
    elif style == "bounce_lr":
        b = 0.5 - 0.5 * math.cos(ph * TAU)
        inten = np.exp(-(((u - b) / (csize * 0.5)) ** 2)).astype(np.float32)
    elif style == "bounce_rl":
        b = 0.5 + 0.5 * math.cos(ph * TAU)
        inten = np.exp(-(((u - b) / (csize * 0.5)) ** 2)).astype(np.float32)
    elif style == "dual_bounce":
        b1 = 0.5 - 0.5 * math.cos(ph * TAU)
        b2 = 1.0 - b1
        inten = np.maximum(
            np.exp(-(((u - b1) / (csize * 0.45)) ** 2)),
            np.exp(-(((u - b2) / (csize * 0.45)) ** 2)),
        ).astype(np.float32)
    elif style == "from_middle":
        inten = _ss_wave(np.abs(u - 0.5) * 2.0, ph)
    elif style == "middle_out":
        inten = _ss_wave(1.0 - np.abs(u - 0.5) * 2.0, ph)
    else:
        inten = _ss_wave(u, ph)
    col = sample_palette(pal_arr, u * 0.65 + ph * 0.25, cyclic=True)
    return np.clip(col * inten[:, None], 0.0, 1.0)

@_register_effect("marquee")
def _fx_marquee(c: _FxCtx) -> np.ndarray:
    pf = c.pf
    pb = c.pb
    u, v, local_t, pal_arr, n = c.u, c.v, c.local_t, c.pal_arr, c.n
    band = max(1.0, pf("band_size", 4.0))
    skip = max(0.0, pf("skip_size", 2.0))
    speed = pf("speed", 3.0)
    if pb("reverse", False):
        speed = -speed
    stagger = pf("stagger", 0.0)
    soft = max(0.015, pf("softness", 0.12))
    period = max(1.0, band + skip)
    scale = max(6.0, float(n) * 0.35)
    pos = u * scale + v * stagger * period - local_t * speed * 3.0
    cyc = np.mod(pos, period)
    edge = soft * period
    mask = smoothstep(0.0, edge, cyc) * (1.0 - smoothstep(band - edge, band + edge, cyc))
    seg_i = np.floor(pos / period)
    col = sample_palette(pal_arr, seg_i / max(1.0, float(pal_arr.shape[0])), cyclic=True)
    return np.clip(col * mask[:, None], 0.0, 1.0)

@_register_effect("fan")
def _fx_fan(c: _FxCtx) -> np.ndarray:
    pf = c.pf
    pb = c.pb
    x, y, z, progress, pal_arr = c.x, c.y, c.z, c.progress, c.pal_arr
    blades = max(1.0, round(pf("blades", 5.0)))
    bwidth = max(0.06, min(0.96, pf("blade_width", 0.45)))
    revs = pf("revolutions", 2.0)
    if pb("reverse", False):
        revs = -revs
    twist = pf("twist", 0.8)
    r0 = pf("start_radius", 0.0)
    r1 = max(r0 + 0.05, pf("end_radius", 1.5))
    accel = pf("accel", 0.0)
    cx, cy = pf("center_x", 0.0), pf("center_y", 0.0)
    p_eff = progress ** math.pow(2.0, accel) if abs(accel) > 0.05 else progress
    dx, dy = x - cx, y - cy
    r = np.sqrt(dx * dx + dy * dy + z * z * 0.25)
    ang = np.arctan2(dy, dx) / TAU
    # Radial ring envelope between start_radius and end_radius
    rmask = smoothstep(r0 - 0.06, r0 + 0.06, r) * (1.0 - smoothstep(r1 - 0.08, r1 + 0.08, r))
    phase = ang * blades + r * twist - p_eff * revs
    frac = np.mod(phase, 1.0)
    dist = np.abs(frac - 0.5) * 2.0
    bmask = np.clip(1.0 - smoothstep(bwidth * 0.4, bwidth, dist), 0.0, 1.0) * rmask
    col = sample_palette(pal_arr, np.floor(phase) / max(1.0, blades) + r * 0.25, cyclic=True)
    return np.clip(col * bmask[:, None], 0.0, 1.0)

@_register_effect("fireworks")
def _fx_fireworks(c: _FxCtx) -> np.ndarray:
    pf = c.pf
    u, x, y, z, local_t, pal_arr, n = c.u, c.x, c.y, c.z, c.local_t, c.pal_arr, c.n
    bursts = max(1, min(16, int(round(pf("bursts", 5.0)))))
    parts = max(4, min(32, int(round(pf("particles", 14.0)))))
    vel = max(0.2, pf("velocity", 1.4))
    fade_s = max(0.2, pf("fade", 1.0))
    grav = max(0.0, pf("gravity", 0.55))
    bh1, bh2, bh3 = _pixel_hashes(bursts, 173)
    ph1, ph2, ph3 = _pixel_hashes(parts, 229)
    acc = np.zeros((n, 3), dtype=np.float32)
    has_2d = np.ptp(y) > 0.15
    for b_i in range(bursts):
        age = (local_t * (0.55 + 0.45 * float(bh3[b_i])) * fade_s + float(bh1[b_i]) * 2.7) % 1.35
        if age > 1.05:
            continue
        env = math.pow(max(0.0, 1.0 - age / 1.05), 1.35)
        bx = (float(bh1[b_i]) * 2.0 - 1.0) * 0.72
        by = (float(bh2[b_i]) * 1.4 - 0.55)
        bz = (float(bh3[b_i]) * 2.0 - 1.0) * 0.45
        col = sample_palette(pal_arr, np.array([float(bh2[b_i]) + age * 0.2], dtype=np.float32), cyclic=True)[0]
        if has_2d:
            # Expanding radial shell with sparkling particle knots
            dx = x - bx
            dy = y - (by - 0.35 * grav * age * age)
            dz = z - bz
            dist = np.sqrt(dx * dx + dy * dy + dz * dz * 0.4)
            shell_r = age * vel * 0.72
            shell = np.exp(-(((dist - shell_r) / 0.11) ** 2))
            ang = np.arctan2(dy, dx) / TAU
            spokes = 0.45 + 0.55 * np.power(0.5 + 0.5 * np.cos(ang * parts * TAU + float(bh1[b_i]) * 6.0), 2.5)
            glint = shell * spokes * env
        else:
            bu = float(bh1[b_i]) * 0.8 + 0.1
            shell_r = age * vel * 0.42
            d_u = np.abs(u - bu)
            glint = (np.exp(-(((d_u - shell_r) / 0.055) ** 2)) + 0.35 * np.exp(-((d_u / (shell_r + 0.04)) ** 2))) * env
        # Subtle white-hot core right at ignition
        core = math.exp(-((age / 0.12) ** 2)) * 0.7
        acc += (glint[:, None].astype(np.float32) * (col[None, :] * (1.0 - core * 0.4) + core * 0.6))
    return np.clip(acc, 0.0, 1.0)

@_register_effect("lightning")
def _fx_lightning(c: _FxCtx) -> np.ndarray:
    pf = c.pf
    pb = c.pb
    u, v, x, y, local_t, pal_arr, n = c.u, c.v, c.x, c.y, c.local_t, c.pal_arr, c.n
    bolts = max(1, min(10, int(round(pf("bolts", 3.0)))))
    bwidth = max(0.015, pf("width", 0.09))
    freq = max(0.3, pf("frequency", 3.5))
    forked = pb("forked", True)
    storm = max(0.0, min(1.0, pf("storm_flash", 0.35)))
    cyc = local_t * freq
    slot = int(math.floor(cyc))
    frac = cyc - slot
    # Realistic double-strike lightning envelope
    flash = math.exp(-((frac / 0.11) ** 2)) + 0.75 * math.exp(-(((frac - 0.22) / 0.09) ** 2))
    if flash < 0.01:
        return np.zeros((n, 3), dtype=np.float32)
    bh1, bh2, bh3 = _pixel_hashes(bolts, (slot * 37) % 997)
    bolt_mask = np.zeros(n, dtype=np.float32)
    has_2d = np.ptp(y) > 0.15
    for bi in range(bolts):
        bx = float(bh1[bi]) * 1.6 - 0.8
        jag = (
            0.18 * np.sin(v * 14.0 + float(bh2[bi]) * 19.0)
            + 0.09 * np.sin(v * 31.0 + float(bh3[bi]) * 29.0)
        )
        if has_2d:
            dist = np.abs(x - (bx + jag))
            m = np.exp(-((dist / bwidth) ** 2))
            if forked:
                branch_x = bx + jag + (v - 0.45) * (0.75 if bi % 2 == 0 else -0.75)
                bm = np.where(v < 0.65, np.exp(-(((x - branch_x) / (bwidth * 0.75)) ** 2)) * 0.72, 0.0)
                m = np.maximum(m, bm)
        else:
            center_u = float(bh1[bi])
            m = np.exp(-(((u - center_u) / (bwidth * 1.4)) ** 2))
        bolt_mask = np.maximum(bolt_mask, m.astype(np.float32))
    col = sample_palette(pal_arr, np.full(n, (slot % 8) * 0.125, dtype=np.float32), cyclic=True)
    # White-hot electric core + colored storm halo
    halo = bolt_mask * flash
    core = np.power(bolt_mask, 3.0) * flash
    ambient = storm * flash * 0.28
    rgb = col * (halo + ambient)[:, None] + core[:, None] * 0.75
    return np.clip(rgb, 0.0, 1.0)

@_register_effect("ripple")
def _fx_ripple(c: _FxCtx) -> np.ndarray:
    pf = c.pf
    pb = c.pb
    ps = c.ps
    x, y, z, local_t, progress, pal_arr = c.x, c.y, c.z, c.local_t, c.progress, c.pal_arr
    shape = ps("shape", "circle")
    move = ps("movement", "explode")
    cycles = max(0.1, pf("cycles", 3.0))
    thick = max(0.04, min(0.95, pf("thickness", 0.30)))
    rot = pf("rotation", 0.5)
    ang_r = local_t * rot
    ca, sa = math.cos(ang_r), math.sin(ang_r)
    rx = x * ca - y * sa
    ry = x * sa + y * ca
    if shape == "square":
        dist = np.maximum(np.abs(rx), np.abs(ry))
    elif shape == "diamond":
        dist = (np.abs(rx) + np.abs(ry)) * 0.72
    elif shape == "triangle":
        dist = np.maximum(np.abs(rx) * 0.866 + ry * 0.5, -ry) * 1.15
    elif shape == "star":
        r0 = np.sqrt(rx * rx + ry * ry)
        a0 = np.arctan2(ry, rx)
        dist = r0 / (0.72 + 0.28 * np.cos(a0 * 5.0))
    else:
        dist = np.sqrt(rx * rx + ry * ry + z * z * 0.25)
    shift = progress * cycles
    w = np.mod(dist - shift, 1.0) if move == "explode" else np.mod(dist + shift, 1.0)
    edge = np.abs(w - 0.5) * 2.0
    mask = np.clip(1.0 - smoothstep(thick * 0.3, thick, edge), 0.0, 1.0)
    if pb("shading_3d", True):
        mask = mask * (0.35 + 0.65 * np.sin(np.clip(1.0 - edge / max(0.05, thick), 0.0, 1.0) * math.pi * 0.5))
    col = sample_palette(pal_arr, dist * 0.55 - shift * 0.35, cyclic=True)
    return np.clip(col * mask[:, None], 0.0, 1.0)

@_register_effect("spirograph")
def _fx_spirograph(c: _FxCtx) -> np.ndarray:
    pf = c.pf
    u, x, y, z, local_t, pal_arr, n = c.u, c.x, c.y, c.z, c.local_t, c.pal_arr, c.n
    R = max(0.1, pf("outer_r", 0.72))
    r_in = max(0.04, pf("inner_r", 0.28))
    d_pen = max(0.04, pf("pen_d", 0.45))
    spd = max(0.1, pf("speed", 2.0))
    thick = max(0.03, pf("thickness", 0.14))
    acc = np.zeros((n, 3), dtype=np.float32)
    has_2d = np.ptp(y) > 0.15
    ratio = (R - r_in) / max(0.02, r_in)
    samples = 22
    for si in range(samples):
        theta = local_t * spd * 1.8 - si * 0.24
        sx = (R - r_in) * math.cos(theta) + d_pen * math.cos(ratio * theta)
        sy = (R - r_in) * math.sin(theta) - d_pen * math.sin(ratio * theta)
        fade_w = math.pow(1.0 - si / samples, 1.2)
        if has_2d:
            d2 = (x - sx) ** 2 + (y - sy) ** 2 + z * z * 0.15
        else:
            su = (sx * 0.5 + 0.5) % 1.0
            d2 = (u - su) ** 2
        g = np.exp(-d2 / (thick * thick + 1e-4)).astype(np.float32) * fade_w
        col = sample_palette(pal_arr, np.array([si / samples + local_t * 0.08], dtype=np.float32), cyclic=True)[0]
        acc += g[:, None] * col[None, :]
    return np.clip(acc, 0.0, 1.0)

@_register_effect("galaxy")
def _fx_galaxy(c: _FxCtx) -> np.ndarray:
    pf = c.pf
    pb = c.pb
    x, y, z, progress, pal_arr = c.x, c.y, c.z, c.progress, c.pal_arr
    r0 = pf("start_radius", 0.05)
    r1 = max(r0 + 0.05, pf("end_radius", 1.35))
    bw = max(0.04, pf("width", 0.25))
    revs = max(0.1, pf("revolutions", 2.2))
    s_ang = math.radians(pf("start_angle", 0.0))
    hglow = max(0.0, min(1.0, pf("head_glow", 0.75)))
    rev_sign = -1.0 if pb("reverse", False) else 1.0
    r = np.sqrt(x * x + y * y + z * z * 0.25)
    ang = np.arctan2(y, x)
    head_ang = s_ang + rev_sign * progress * revs * TAU
    head_r = r0 + (r1 - r0) * progress
    # Spiral arm curve trailing behind head_ang
    ang_diff = np.mod((head_ang - ang) * rev_sign, TAU) / TAU  # 0 at head, increasing along tail
    expected_r = np.maximum(0.0, head_r - ang_diff * (r1 - r0) * 0.45)
    radial_m = np.exp(-(((r - expected_r) / (bw * 0.6)) ** 2))
    tail_m = np.power(np.clip(1.0 - ang_diff * 1.4, 0.0, 1.0), 1.6)
    head_m = np.exp(-((ang_diff / 0.08) ** 2)) * radial_m * hglow
    mask = np.clip(radial_m * tail_m + head_m, 0.0, 1.0).astype(np.float32)
    col = sample_palette(pal_arr, ang_diff * 0.8 + progress * 0.35, cyclic=False)
    rgb = col * mask[:, None] + head_m[:, None] * 0.45
    return np.clip(rgb, 0.0, 1.0)

@_register_effect("candle")
def _fx_candle(c: _FxCtx) -> np.ndarray:
    pf = c.pf
    pb = c.pb
    local_t, pal_arr, n = c.local_t, c.pal_arr, c.n
    agil = max(0.1, pf("agility", 2.2))
    flk = max(0.02, min(0.95, pf("flicker", 0.45)))
    warm = max(0.0, min(1.0, pf("warmth", 0.75)))
    h1, h2, h3 = _pixel_hashes(n, 311)
    tt = local_t * agil
    sway = 0.5 * np.sin(tt * 1.9 + h1 * TAU) + 0.3 * np.sin(tt * 4.7 + h2 * TAU) + 0.2 * np.sin(tt * 9.3 + h3 * TAU)
    gust = 0.5 + 0.5 * math.sin(tt * 0.85) * math.cos(tt * 1.43)
    lvl = np.clip(1.0 - flk * (0.45 + 0.55 * (0.5 - 0.5 * sway)) * (0.65 + 0.35 * gust), 0.08, 1.0).astype(np.float32)
    if pb("use_palette", False):
        col = sample_palette(pal_arr, np.clip(lvl, 0.0, 1.0), cyclic=False)
    else:
        r_c = np.ones(n, dtype=np.float32)
        g_c = np.clip(0.50 + 0.35 * lvl - 0.18 * warm, 0.15, 0.92).astype(np.float32)
        b_c = np.clip(0.06 + 0.24 * lvl * (1.0 - warm * 0.75), 0.0, 0.55).astype(np.float32)
        col = np.stack([r_c, g_c, b_c], axis=-1)
    return np.clip(col * lvl[:, None], 0.0, 1.0)

@_register_effect("circles")
def _fx_circles(c: _FxCtx) -> np.ndarray:
    pf = c.pf
    pb = c.pb
    ps = c.ps
    u, x, y, z, local_t, pal_arr, n = c.u, c.x, c.y, c.z, c.local_t, c.pal_arr, c.n
    cnt = max(1, min(16, int(round(pf("count", 5.0)))))
    size = max(0.04, pf("size", 0.24))
    spd = max(0.1, pf("speed", 1.6))
    mode = ps("mode", "bounce")
    sh3d = pb("shading_3d", True)
    ch1, ch2, ch3 = _pixel_hashes(cnt, 349)
    acc = np.zeros((n, 3), dtype=np.float32)
    if mode in ("radial", "radial_3d"):
        r = np.sqrt(x * x + y * y + (z * z if mode == "radial_3d" else 0.0))
        w = np.mod(r * max(1.0, cnt * 0.5) - local_t * spd * 0.55, 1.0)
        ring = 1.0 - smoothstep(size * 0.4, min(0.98, size * 1.6), np.abs(w - 0.5) * 2.0)
        if sh3d:
            ring = ring * (0.35 + 0.65 * np.sin(w * math.pi))
        col = sample_palette(pal_arr, r * 0.6 + local_t * 0.1, cyclic=True)
        return np.clip(col * ring[:, None], 0.0, 1.0)
    has_2d = np.ptp(y) > 0.15
    for ci in range(cnt):
        vx = (0.4 + 0.8 * float(ch3[ci])) * spd
        vy = (0.35 + 0.75 * float(ch2[ci])) * spd
        if mode == "bubbles":
            ox = (float(ch1[ci]) * 2.0 - 1.0) * 0.8 + 0.18 * math.sin(local_t * 1.6 + ci)
            oy = ((local_t * vy * 0.35 + float(ch2[ci])) % 1.35) * 1.8 - 1.15
        else:
            ox = math.sin(local_t * vx + float(ch1[ci]) * TAU) * 0.82
            oy = math.cos(local_t * vy + float(ch2[ci]) * TAU) * 0.82
        if has_2d:
            d = np.sqrt((x - ox) ** 2 + (y - oy) ** 2 + z * z * 0.15)
        else:
            d = np.abs(u - (ox * 0.5 + 0.5))
        if sh3d:
            m = np.clip(1.0 - (d / size) ** 2, 0.0, 1.0)
            m = np.power(m, 0.75)
        else:
            m = 1.0 - smoothstep(size * 0.75, size, d)
        col = sample_palette(pal_arr, np.array([ci / max(1, cnt)], dtype=np.float32), cyclic=True)[0]
        acc += m[:, None].astype(np.float32) * col[None, :]
    return np.clip(acc, 0.0, 1.0)

@_register_effect("warp")
def _fx_warp(c: _FxCtx) -> np.ndarray:
    pf = c.pf
    ps = c.ps
    u, v, x, y, z, local_t, pal_arr = c.u, c.v, c.x, c.y, c.z, c.local_t, c.pal_arr
    wtype = ps("warp_type", "water_drops")
    spd = max(0.1, pf("speed", 2.0))
    freq = max(0.3, pf("frequency", 3.0))
    strength = max(0.05, pf("strength", 1.0))
    tt = local_t * spd
    r = np.sqrt(x * x + y * y + z * z * 0.25)
    ang = np.arctan2(y, x)
    if wtype == "vortex":
        sw = ang / TAU + r * freq * 0.35 * strength - tt * 0.45
        val = 0.5 + 0.5 * np.sin(sw * TAU * 2.0)
    elif wtype == "swirl":
        wx = x * np.cos(r * strength * 2.5 - tt) - y * np.sin(r * strength * 2.5 - tt)
        wy = x * np.sin(r * strength * 2.5 - tt) + y * np.cos(r * strength * 2.5 - tt)
        val = 0.5 + 0.5 * np.sin((wx + wy) * freq * 2.2)
    elif wtype == "mirror_wave":
        val = 0.5 + 0.5 * np.cos(np.abs(x) * freq * 3.0 - tt * 2.2) * np.cos(np.abs(y) * freq * 3.0 + tt * 1.5)
    elif wtype == "band_twist":
        val = 0.5 + 0.5 * np.sin(u * freq * TAU + np.sin(v * 4.0 + tt) * strength * 2.0 - tt * 2.0)
    else:  # water_drops
        r1 = np.sqrt((x - 0.35 * math.sin(tt * 0.5)) ** 2 + (y - 0.35 * math.cos(tt * 0.4)) ** 2)
        r2 = np.sqrt((x + 0.35 * math.cos(tt * 0.45)) ** 2 + (y + 0.35 * math.sin(tt * 0.55)) ** 2)
        val = 0.5 + 0.25 * np.sin(r1 * freq * 4.5 - tt * 3.2) + 0.25 * np.sin(r2 * freq * 4.5 - tt * 2.8)
    col = sample_palette(pal_arr, val * strength * 0.8 + tt * 0.08, cyclic=True)
    return np.clip(col * (0.25 + 0.75 * val)[:, None], 0.0, 1.0)

@_register_effect("liquid")
def _fx_liquid(c: _FxCtx) -> np.ndarray:
    pf = c.pf
    u, x, y, z, local_t, pal_arr, n = c.u, c.x, c.y, c.z, c.local_t, c.pal_arr, c.n
    srcs = max(1, min(6, int(round(pf("sources", 2.0)))))
    vel = max(0.2, pf("velocity", 2.0))
    flow = max(0.2, pf("flow", 1.0))
    dsize = max(0.03, pf("size", 0.14))
    grav = max(0.0, pf("gravity", 0.65))
    acc = np.zeros((n, 3), dtype=np.float32)
    has_2d = np.ptp(y) > 0.15
    drops_per_src = max(3, min(8, int(round(4 * flow))))
    for si in range(srcs):
        sx = -0.65 + (si / max(1, srcs - 1)) * 1.3 if srcs > 1 else 0.0
        dir_x = (0.7 if si % 2 == 0 else -0.7) * vel * 0.45
        col = sample_palette(pal_arr, np.array([si / max(1, srcs)], dtype=np.float32), cyclic=True)[0]
        for di in range(drops_per_src):
            age = (local_t * vel * 0.45 + di / drops_per_src + si * 0.19) % 1.0
            px = sx + dir_x * age + 0.15 * math.sin(age * 6.0 + si)
            py = 0.55 * vel * 0.5 * age - 0.85 * grav * age * age - 0.15
            if has_2d:
                d2 = (x - px) ** 2 + (y - py) ** 2 + z * z * 0.2
            else:
                d2 = (u - ((px * 0.5 + 0.5) % 1.0)) ** 2
            g = np.exp(-d2 / (dsize * dsize + 1e-4)).astype(np.float32) * (1.0 - age * 0.55)
            acc += g[:, None] * col[None, :]
    return np.clip(acc, 0.0, 1.0)

@_register_effect("tendril")
def _fx_tendril(c: _FxCtx) -> np.ndarray:
    pf = c.pf
    u, x, y, z, local_t, pal_arr, n = c.u, c.x, c.y, c.z, c.local_t, c.pal_arr, c.n
    trails = max(1, min(10, int(round(pf("trails", 4.0)))))
    spd = max(0.1, pf("speed", 1.8))
    thick = max(0.03, pf("thickness", 0.15))
    swirl = max(0.2, pf("swirl", 1.6))
    acc = np.zeros((n, 3), dtype=np.float32)
    has_2d = np.ptp(y) > 0.15
    for ti in range(trails):
        ph = local_t * spd + ti * 1.37
        col = sample_palette(pal_arr, np.array([ti / max(1, trails) + local_t * 0.06], dtype=np.float32), cyclic=True)[0]
        for seg in range(10):
            st = ph - seg * 0.14
            tx = 0.72 * math.sin(st * 1.15) * math.cos(st * 0.52 * swirl)
            ty = 0.72 * math.cos(st * 0.88 + ti) * math.sin(st * 0.63 * swirl)
            w_seg = math.pow(1.0 - seg / 10.0, 1.3)
            if has_2d:
                d2 = (x - tx) ** 2 + (y - ty) ** 2 + z * z * 0.18
            else:
                d2 = (u - (tx * 0.5 + 0.5)) ** 2
            g = np.exp(-d2 / (thick * thick + 1e-4)).astype(np.float32) * w_seg
            acc += g[:, None] * col[None, :]
    return np.clip(acc, 0.0, 1.0)

@_register_effect("tree")
def _fx_tree(c: _FxCtx) -> np.ndarray:
    pf = c.pf
    ps = c.ps
    u, v, x, z, local_t, pal_arr, n = c.u, c.v, c.x, c.z, c.local_t, c.pal_arr, c.n
    branches = max(2.0, round(pf("branches", 6.0)))
    spd = max(0.1, pf("speed", 1.8))
    spark = max(0.0, min(1.0, pf("sparkle", 0.35)))
    direction = ps("direction", "spiral")
    axis = v if np.ptp(v) > 0.12 else u
    if direction == "down":
        axis = 1.0 - axis
    ang = np.arctan2(z, x) / TAU if direction == "spiral" else np.zeros(n, dtype=np.float32)
    phase = axis * branches + ang - local_t * spd * 0.45
    in_b = np.mod(phase, 1.0)
    b_glow = 0.22 + 0.78 * np.power(np.sin(in_b * math.pi), 1.4)
    if spark > 0.02:
        h1, h2, _ = _pixel_hashes(n, 419)
        sc = np.mod(local_t * spd * (0.9 + h2) + h1 * 9.0, 1.0)
        b_glow = np.clip(b_glow + np.power(np.clip(1.0 - np.abs(sc * 2.0 - 1.0), 0.0, 1.0), 5.0) * spark, 0.0, 1.0)
    col = sample_palette(pal_arr, np.floor(phase) / branches + local_t * 0.05, cyclic=True)
    return np.clip(col * b_glow[:, None], 0.0, 1.0)

@_register_effect("music_bars")
def _fx_music_bars(c: _FxCtx) -> np.ndarray:
    pf = c.pf
    ps = c.ps
    u, v, local_t, pal_arr, audio = c.u, c.v, c.local_t, c.pal_arr, c.audio
    mode = ps("mode", "bars")
    nbars = max(3, min(16, int(round(pf("bars", 8.0)))))
    sens = max(0.2, pf("sensitivity", 1.35))
    bass = float(audio.get("bass", 0.0))
    mid = float(audio.get("mid", 0.0))
    high = float(audio.get("high", 0.0))
    rms = float(audio.get("rms", 0.0))
    if not audio.get("has_audio", False):
        bpm = float(audio.get("bpm", 120.0))
        bt = local_t * (bpm / 60.0)
        bass = 0.25 + 0.75 * max(0.0, math.sin(bt * math.pi)) ** 2
        mid = 0.20 + 0.65 * max(0.0, math.sin(bt * math.pi * 2.0 + 0.8)) ** 2
        high = 0.15 + 0.55 * max(0.0, math.sin(bt * math.pi * 4.0 + 1.6)) ** 2
        rms = (bass + mid + high) / 3.0
    # Interpolate smooth multi-band spectrum heights across `nbars`
    bar_idx = np.clip(np.floor(u * nbars), 0, nbars - 1).astype(np.int32)
    bar_f = (bar_idx.astype(np.float32) + 0.5) / float(nbars)
    spec = np.where(
        bar_f < 0.5,
        bass * (1.0 - bar_f * 2.0) + mid * (bar_f * 2.0),
        mid * (1.0 - (bar_f - 0.5) * 2.0) + high * ((bar_f - 0.5) * 2.0),
    )
    # Subtle per-band harmonic shimmer so adjacent bands feel alive
    spec = np.clip((spec + 0.12 * np.sin(local_t * 6.0 + bar_idx * 1.1) * rms) * sens, 0.0, 1.0).astype(np.float32)
    if mode == "on":
        col = sample_palette(pal_arr, bar_f, cyclic=False)
        return np.clip(col * spec[:, None], 0.0, 1.0)
    if mode == "collide":
        d_mid = np.abs(u - 0.5) * 2.0
        lvl = min(1.0, max(bass, rms) * sens)
        mask = smoothstep(lvl + 0.06, lvl - 0.06, 1.0 - d_mid)
        col = sample_palette(pal_arr, d_mid + local_t * 0.15, cyclic=True)
        return np.clip(col * mask[:, None], 0.0, 1.0)
    if mode == "morph":
        col = sample_palette(pal_arr, u * 0.6 + local_t * 0.15, cyclic=True)
        lvl = np.clip(0.2 + 0.8 * spec, 0.0, 1.0)
        return np.clip(col * lvl[:, None], 0.0, 1.0)
    # bars: vertical fill on 2D/3D models, band intensity on 1D strips
    if np.ptp(v) > 0.15:
        mask = smoothstep(spec + 0.06, spec - 0.06, v)
    else:
        mask = spec
    col = sample_palette(pal_arr, bar_f, cyclic=False)
    return np.clip(col * mask[:, None], 0.0, 1.0)

@_register_effect("pacifica")
def _fx_pacifica(c: _FxCtx) -> np.ndarray:
    pf = c.pf
    pb = c.pb
    u, x, y, z, local_t, pal_arr = c.u, c.x, c.y, c.z, c.local_t, c.pal_arr
    spd = max(0.05, pf("speed", 1.1))
    wcap = max(0.0, min(1.0, pf("whitecaps", 0.45)))
    depth = max(0.1, min(1.0, pf("depth", 0.65)))
    tt = local_t * spd
    w1 = 0.5 + 0.5 * np.sin(u * TAU * 1.4 - tt * 0.85 + x * 1.2)
    w2 = 0.5 + 0.5 * np.sin(u * TAU * 2.6 + tt * 1.15 - y * 1.4)
    w3 = 0.5 + 0.5 * np.sin(u * TAU * 4.2 - tt * 1.65 + z * 1.5)
    w4 = 0.5 + 0.5 * np.sin(u * TAU * 6.8 + tt * 0.62)
    wave = np.clip((w1 * 0.38 + w2 * 0.28 + w3 * 0.20 + w4 * 0.14), 0.0, 1.0).astype(np.float32)
    if pb("use_palette", False):
        col = sample_palette(pal_arr, wave * 0.85 + tt * 0.04, cyclic=True)
    else:
        deep = np.array([0.00, 0.05, 0.22], dtype=np.float32)
        mid_c = np.array([0.00, 0.38, 0.72], dtype=np.float32)
        crest = np.array([0.06, 0.86, 0.94], dtype=np.float32)
        m1 = np.clip(wave * 2.0, 0.0, 1.0)[:, None]
        m2 = np.clip((wave - 0.5) * 2.0, 0.0, 1.0)[:, None]
        col = (deep * (1.0 - m1) + mid_c * m1) * (1.0 - m2) + crest * m2
    caps = np.power(np.clip((wave - 0.64) / 0.36, 0.0, 1.0), 2.2) * wcap
    lvl = (1.0 - depth * 0.65) + depth * 0.65 * wave
    return np.clip(col * lvl[:, None] + caps[:, None] * np.array([0.85, 0.96, 1.0], dtype=np.float32), 0.0, 1.0)

@_register_effect("sinelon")
def _fx_sinelon(c: _FxCtx) -> np.ndarray:
    pf = c.pf
    u, local_t, pal_arr, n = c.u, c.local_t, c.pal_arr, c.n
    spd = max(0.1, pf("speed", 1.8))
    comets = max(1, min(4, int(round(pf("comets", 2.0)))))
    trail = max(0.04, min(0.95, pf("trail", 0.35)))
    width = max(0.015, pf("width", 0.06))
    acc = np.zeros((n, 3), dtype=np.float32)
    samples = 14
    for ci in range(comets):
        ph0 = ci * (TAU / comets)
        col = sample_palette(pal_arr, np.array([ci / max(1, comets) + local_t * 0.08], dtype=np.float32), cyclic=True)[0]
        for si in range(samples):
            dt_s = si * (trail * 0.055)
            pos = 0.5 + 0.47 * math.sin((local_t - dt_s) * spd * 1.9 + ph0)
            decay = math.pow(1.0 - si / samples, 1.7)
            w = np.exp(-(((u - pos) / width) ** 2)).astype(np.float32) * decay
            acc += w[:, None] * col[None, :]
    return np.clip(acc, 0.0, 1.0)

@_register_effect("juggle")
def _fx_juggle(c: _FxCtx) -> np.ndarray:
    pf = c.pf
    u, local_t, pal_arr, n = c.u, c.local_t, c.pal_arr, c.n
    dots = max(2, min(10, int(round(pf("dots", 8.0)))))
    spd = max(0.1, pf("speed", 1.5))
    width = max(0.015, pf("width", 0.07))
    acc = np.zeros((n, 3), dtype=np.float32)
    for di in range(dots):
        freq = (di + 1) * 0.42 * spd
        pos = 0.5 + 0.48 * math.sin(local_t * freq * 2.1 + di * 0.35)
        d2 = ((u - pos) / width) ** 2
        glow = np.exp(-d2).astype(np.float32)
        col = sample_palette(pal_arr, np.array([di / max(1, dots) + local_t * 0.05], dtype=np.float32), cyclic=True)[0]
        acc += glow[:, None] * col[None, :]
    return np.clip(acc, 0.0, 1.0)

@_register_effect("pride_2015")
def _fx_pride_2015(c: _FxCtx) -> np.ndarray:
    pf = c.pf
    u, local_t, n = c.u, c.local_t, c.n
    spd = max(0.05, pf("speed", 1.2))
    sat_max = max(0.2, min(1.0, pf("saturation", 0.92)))
    scale = max(0.2, pf("scale", 1.4))
    tt = local_t * spd
    sat_wave = 0.78 + 0.22 * math.sin(tt * 0.31)
    hue_inc = 0.55 + 0.35 * math.sin(tt * 0.19)
    bri_wave = 0.55 + 0.45 * np.sin(u * TAU * scale * 1.6 + tt * 1.15)
    h = (u * scale * hue_inc + tt * 0.14 + 0.18 * np.sin(u * TAU * 0.9 - tt * 0.47)) % 1.0
    s = np.full(n, sat_max * sat_wave, dtype=np.float32)
    val = np.clip(0.32 + 0.68 * np.power(bri_wave, 1.35), 0.0, 1.0).astype(np.float32)
    return np.clip(hsv_to_rgb_vec(h, s, val), 0.0, 1.0)

@_register_effect("aurora")
def _fx_aurora(c: _FxCtx) -> np.ndarray:
    pf = c.pf
    u, x, y, z, local_t, pal_arr = c.u, c.x, c.y, c.z, c.local_t, c.pal_arr
    spd = max(0.05, pf("speed", 1.0))
    dens = max(0.2, pf("intensity", 1.8))
    sh = max(0.0, min(1.0, pf("shimmer", 0.35)))
    tt = local_t * spd
    n1 = noise3d_vec(x * dens + tt * 0.28, y * dens * 0.55 - tt * 0.16, z * dens + tt * 0.22)
    n2 = noise3d_vec(x * dens * 2.1 - tt * 0.44, y * dens * 1.2 + tt * 0.31, z * dens * 1.8)
    curtain = np.clip(0.5 + 0.48 * n1 + 0.25 * n2, 0.0, 1.0).astype(np.float32)
    ribbon = np.power(np.maximum(0.0, np.sin(curtain * math.pi)), 1.4)
    ion = 1.0 - sh * 0.4 * (0.5 + 0.5 * np.sin(u * 31.0 + tt * 5.2 + y * 6.0))
    col = sample_palette(pal_arr, curtain * 0.85 + tt * 0.05, cyclic=True)
    return np.clip(col * (0.18 + 0.82 * ribbon * ion)[:, None], 0.0, 1.0)

@_register_effect("fire2012")
def _fx_fire2012(c: _FxCtx) -> np.ndarray:
    pf = c.pf
    pb = c.pb
    u, x, y, z, local_t, frame_idx, fps, pal_arr, n, state_box = c.u, c.x, c.y, c.z, c.local_t, c.frame_idx, c.fps, c.pal_arr, c.n, c.state_box
    cool = max(0.05, min(1.0, pf("cooling", 0.52)))
    spark = max(0.05, min(1.0, pf("sparking", 0.45)))
    spd = max(0.1, pf("speed", 1.2))
    sbox = state_box
    if sbox is not None and n > 0:
        heat = sbox.get("fire_heat")
        if not isinstance(heat, np.ndarray) or heat.shape != (n,):
            heat = np.clip(1.0 - u, 0.0, 1.0).astype(np.float32) * 0.55
        else:
            heat = heat.copy()
        # Deterministic smooth PRNG driven by frame_idx so baking & live play stay silky
        h1, h2, h3 = _pixel_hashes(n, 701 + (frame_idx % 97))
        dt_scale = min(1.0, max(0.15, spd * (30.0 / max(10, fps))))
        # 1. Cool every cell gently
        heat = np.maximum(0.0, heat - (cool * 0.14 * dt_scale) * (0.35 + 0.65 * h1))
        # 2. Advect & diffuse upward along strip u
        if n >= 3:
            up = np.empty_like(heat)
            up[0] = heat[0]
            up[1] = heat[0] * 0.65 + heat[1] * 0.35
            up[2:] = (heat[1:-1] * 0.55 + heat[:-2] * 0.35 + heat[2:] * 0.10)
            heat = heat * (1.0 - 0.55 * dt_scale) + up * (0.55 * dt_scale)
        # 3. Ignite sparks near bottom base (first 12% of strip)
        base_k = max(1, min(n, int(round(n * 0.12)) + 1))
        ign = (h2[:base_k] < spark * 0.48 * dt_scale).astype(np.float32)
        heat[:base_k] = np.clip(heat[:base_k] + ign * (0.55 + 0.45 * h3[:base_k]), 0.0, 1.0)
        sbox["fire_heat"] = heat
    else:
        # Stateless fallback if no state_box supplied
        n1 = noise3d_vec(x * 2.5, y * 2.5 - local_t * spd * 2.8, z * 2.5 + local_t * 0.5)
        heat = np.clip((1.0 - u * (0.7 + cool * 0.6)) + 0.38 * n1 * spark, 0.0, 1.0).astype(np.float32)
    if pb("use_palette", False):
        return np.clip(sample_palette(pal_arr, heat, cyclic=False) * np.power(heat, 0.7)[:, None], 0.0, 1.0)
    # Classic blackbody fire ramp (black -> deep red -> orange -> gold -> white)
    r_c = np.clip(heat * 2.6, 0.0, 1.0)
    g_c = np.clip((heat - 0.32) * 2.1, 0.0, 1.0)
    b_c = np.clip((heat - 0.72) * 3.2, 0.0, 1.0)
    return np.stack([r_c, g_c, b_c], axis=-1).astype(np.float32)

@_register_effect("lake")
def _fx_lake(c: _FxCtx) -> np.ndarray:
    pf = c.pf
    u, v, x, z, local_t, pal_arr = c.u, c.v, c.x, c.z, c.local_t, c.pal_arr
    spd = max(0.05, pf("speed", 1.0))
    depth = max(0.1, min(1.0, pf("depth", 0.65)))
    sc = max(0.4, pf("scale", 2.2))
    tt = local_t * spd
    w = (
        0.45 * np.sin(u * TAU * sc + tt * 0.9)
        + 0.30 * np.sin(u * TAU * sc * 1.73 - tt * 1.25 + x * 1.4)
        + 0.25 * np.cos(v * TAU * sc * 0.8 + tt * 0.7 + z * 1.2)
    )
    val = np.clip(0.5 + 0.5 * w, 0.0, 1.0).astype(np.float32)
    col = sample_palette(pal_arr, val * 0.9 + tt * 0.04, cyclic=True)
    lvl = (1.0 - depth * 0.65) + depth * 0.65 * val
    return np.clip(col * lvl[:, None], 0.0, 1.0)

@_register_effect("bouncing_balls")
def _fx_bouncing_balls(c: _FxCtx) -> np.ndarray:
    pf = c.pf
    u, local_t, pal_arr, n = c.u, c.local_t, c.pal_arr, c.n
    nb = max(1, min(8, int(round(pf("balls", 4.0)))))
    grav = max(0.2, pf("gravity", 1.1))
    sz = max(0.02, pf("size", 0.08))
    acc = np.zeros((n, 3), dtype=np.float32)
    for bi in range(nb):
        period = (1.15 + bi * 0.23) / math.sqrt(grav)
        ph = ((local_t + bi * 0.37) % period) / period
        # Parabolic gravity arc h(ph) = 4 * ph * (1 - ph)
        h_pos = 4.0 * ph * (1.0 - ph)
        d = np.abs(u - h_pos)
        glow = np.exp(-((d / sz) ** 2)).astype(np.float32)
        col = sample_palette(pal_arr, np.array([bi / max(1, nb)], dtype=np.float32), cyclic=True)[0]
        acc += glow[:, None] * col[None, :]
    return np.clip(acc, 0.0, 1.0)

@_register_effect("colortwinkles")
def _fx_colortwinkles(c: _FxCtx) -> np.ndarray:
    pf = c.pf
    local_t, pal_arr, n = c.local_t, c.pal_arr, c.n
    spd = max(0.1, pf("speed", 1.4))
    dens = max(0.05, min(1.0, pf("density", 0.55)))
    sharp = max(0.6, pf("sharpness", 2.2))
    h1, h2, h3 = _pixel_hashes(n, 607)
    ph = local_t * spd * (0.45 + 0.95 * h2) + h1 * 17.0
    cyc = np.mod(ph, 1.0)
    slot = np.floor(ph).astype(np.uint32)
    gate_h = ((slot * np.uint32(2654435761) + np.arange(n, dtype=np.uint32) * np.uint32(1597334677)) & np.uint32(0xFFFF)).astype(np.float32) / 65535.0
    active = (gate_h < dens).astype(np.float32)
    env = np.power(np.maximum(0.0, np.sin(cyc * math.pi)), sharp) * active
    col_pos = ((slot.astype(np.float32) * 0.37 + h3) % 1.0)
    col = sample_palette(pal_arr, col_pos, cyclic=True)
    return np.clip(col * env[:, None], 0.0, 1.0)

@_register_effect("plasma_ripples")
def _fx_plasma_ripples(c: _FxCtx) -> np.ndarray:
    pf = c.pf
    pb = c.pb
    x, y, z, local_t, pal_arr, audio, n = c.x, c.y, c.z, c.local_t, c.pal_arr, c.audio, c.n
    spd = max(0.1, pf("speed", 1.5))
    rate = max(0.2, pf("rate", 1.8))
    rw = max(0.03, pf("width", 0.14))
    aud_trig = pb("audio_trigger", True)
    acc = np.zeros((n, 3), dtype=np.float32)
    n_drops = 5
    boost = 1.0 + (float(audio.get("onset", 0.0)) * 0.7 + float(audio.get("beat_pulse", 0.0)) * 0.45 if aud_trig else 0.0)
    for di in range(n_drops):
        slot_t = local_t * rate * 0.45 + di / n_drops
        slot = int(math.floor(slot_t))
        age = slot_t - slot
        # Deterministic 3D origin per ripple slot
        ox = math.sin(slot * 12.9898 + di * 4.1) * 0.75
        oy = math.cos(slot * 78.233 + di * 2.7) * 0.65
        oz = math.sin(slot * 39.425 + di * 5.3) * 0.55
        dist = np.sqrt((x - ox) ** 2 + (y - oy) ** 2 + (z - oz) ** 2)
        rad = age * spd * 1.45
        ring = np.exp(-(((dist - rad) / rw) ** 2)).astype(np.float32) * math.pow(1.0 - age, 1.35) * boost
        col = sample_palette(pal_arr, np.array([(slot * 0.27 + di * 0.19) % 1.0], dtype=np.float32), cyclic=True)[0]
        acc += ring[:, None] * col[None, :]
    return np.clip(acc, 0.0, 1.0)

@_register_effect("lighthouse")
def _fx_lighthouse(c: _FxCtx) -> np.ndarray:
    pf = c.pf
    pb = c.pb
    u, x, z, local_t, pal_arr = c.u, c.x, c.z, c.local_t, c.pal_arr
    spd = pf("speed", 1.2)
    bw = max(0.04, pf("beam_width", 0.22))
    dual = pb("dual", False)
    amb = max(0.0, min(0.5, pf("ambient", 0.06)))
    ang = np.arctan2(z, x)
    if np.ptp(x) < 0.05 and np.ptp(z) < 0.05:
        ang = u * TAU - math.pi
    beam_ang = local_t * spd * 1.8
    d1 = np.abs(np.arctan2(np.sin(ang - beam_ang), np.cos(ang - beam_ang))) / math.pi
    glow = np.exp(-((d1 / bw) ** 2)).astype(np.float32)
    if dual:
        d2 = np.abs(np.arctan2(np.sin(ang - beam_ang - math.pi), np.cos(ang - beam_ang - math.pi))) / math.pi
        glow = np.maximum(glow, np.exp(-((d2 / bw) ** 2)).astype(np.float32))
    col = sample_palette(pal_arr, np.clip(1.0 - d1, 0.0, 1.0) * 0.6 + local_t * 0.05, cyclic=True)
    return np.clip(col * (amb + (1.0 - amb) * glow)[:, None], 0.0, 1.0)

@_register_effect("video_ambilight")
def _fx_video_ambilight(c: _FxCtx) -> np.ndarray:
    pf = c.pf
    pb = c.pb
    ps = c.ps
    u, x, y, local_t, pal_arr, n, video = c.u, c.x, c.y, c.local_t, c.pal_arr, c.n, c.video
    vmode = ps("mode", "spatial_xy")
    sat = max(0.4, min(2.2, pf("saturation", 1.25)))
    mboost = max(0.0, pf("motion_boost", 0.35))
    mir = pb("mirror_x", False)
    vs = video or {}
    if vs.get("has_video", False) and callable(vs.get("video_sample")):
        sx = np.clip((x + 1.0) * 0.5, 0.0, 1.0)
        sy = np.clip((y + 1.0) * 0.5, 0.0, 1.0)
        if mir:
            sx = 1.0 - sx
        if vmode == "dominant_wash":
            dom = np.asarray(vs.get("video_dom_rgb", [0.0, 0.0, 0.0]), dtype=np.float32)
            rgb = np.broadcast_to(dom, (n, 3)).copy()
        elif vmode == "edges_3d":
            e_fn = vs.get("video_edge_rgb")
            c_top = np.asarray(e_fn("top"), dtype=np.float32) if callable(e_fn) else np.zeros(3, dtype=np.float32)
            c_bot = np.asarray(e_fn("bottom"), dtype=np.float32) if callable(e_fn) else np.zeros(3, dtype=np.float32)
            c_left = np.asarray(e_fn("left"), dtype=np.float32) if callable(e_fn) else np.zeros(3, dtype=np.float32)
            c_right = np.asarray(e_fn("right"), dtype=np.float32) if callable(e_fn) else np.zeros(3, dtype=np.float32)
            horiz = c_left[None, :] * (1.0 - sx[:, None]) + c_right[None, :] * sx[:, None]
            vert = c_bot[None, :] * (1.0 - sy[:, None]) + c_top[None, :] * sy[:, None]
            rgb = 0.5 * (horiz + vert)
        elif vmode == "strip_uv":
            su = (1.0 - u) if mir else u
            rgb = vs["video_sample"](su, np.full(n, 0.5, dtype=np.float32))
        else:  # spatial_xy
            rgb = vs["video_sample"](sx, sy)
        if abs(sat - 1.0) > 0.02:
            hh, ss, vv = rgb_to_hsv_vec(rgb)
            rgb = hsv_to_rgb_vec(hh, np.clip(ss * sat, 0.0, 1.0), vv)
        mot = float(vs.get("video_motion", 0.0))
        if mboost > 0.01 and mot > 0.01:
            rgb = np.clip(rgb * (1.0 + mot * mboost), 0.0, 1.0)
        return np.clip(rgb, 0.0, 1.0).astype(np.float32)
    # Graceful ambient glow fallback when no video track is loaded
    wave = 0.45 + 0.55 * np.sin(x * 2.2 + y * 1.4 - local_t * 1.1)
    return np.clip(sample_palette(pal_arr, u * 0.6 + local_t * 0.08, cyclic=True) * wave[:, None], 0.0, 1.0)

@_register_effect("ai_shader")
def _fx_ai_shader(c: _FxCtx) -> np.ndarray:
    p, u, v, x, y, z, t_sec, local_t, progress, duration_sec, frame_idx, fps, pal_arr, audio, n, clip, model_name, video, prev_rgb, last_rgb, state_box, extra_ctx = c.p, c.u, c.v, c.x, c.y, c.z, c.t_sec, c.local_t, c.progress, c.duration_sec, c.frame_idx, c.fps, c.pal_arr, c.audio, c.n, c.clip, c.model_name, c.video, c.prev_rgb, c.last_rgb, c.state_box, c.extra_ctx
    code = (clip.ai_code if clip else "") or str(p.get("ai_code", ""))
    sliders = dict(clip.ai_slider_values) if clip else dict(p)
    if clip and clip.ai_sliders:
        for spec in clip.ai_sliders:
            sliders.setdefault(spec.id, spec.default)
    if code.strip():
        try:
            return eval_ai_shader(
                code=code,
                x=x, y=y, z=z, u=u, v=v,
                t_sec=t_sec, local_t=local_t, progress=progress,
                duration_sec=duration_sec, frame_idx=frame_idx, fps=fps,
                pal_arr=pal_arr, slider_values=sliders, audio_state=audio,
                model_name=model_name, video_state=video,
                prev_rgb=prev_rgb, last_rgb=last_rgb,
                state_box=state_box, extra_ctx=extra_ctx,
            )
        except Exception:
            # Visual amber diagnostic pulse if user manually introduces a syntax error while typing
            pulse = 0.25 + 0.15 * math.sin(t_sec * 6.0)
            return np.broadcast_to(np.array([pulse, pulse * 0.35, 0.0], dtype=np.float32), (n, 3)).copy()
    # Default placeholder wave before first prompt generation
    wave = 0.5 + 0.5 * np.sin(u * TAU * 2.0 - local_t * 3.0)
    return sample_palette(pal_arr, u + local_t * 0.15, cyclic=True) * wave[:, None]

def _render_effect_core(
    effect_type: str,
    params: Dict[str, Any],
    u: np.ndarray,
    v: np.ndarray,
    x: np.ndarray,
    y: np.ndarray,
    z: np.ndarray,
    t_sec: float,
    local_t: float,
    progress: float,
    duration_sec: float,
    frame_idx: int,
    fps: int,
    pal_arr: np.ndarray,
    audio: Dict[str, Any],
    clip: Optional[TimelineClip] = None,
    model_name: str = "",
    video: Optional[Dict[str, Any]] = None,
    prev_rgb: Optional[np.ndarray] = None,
    last_rgb: Optional[np.ndarray] = None,
    state_box: Optional[ShaderStateBox] = None,
    extra_ctx: Optional[Dict[str, Any]] = None,
) -> np.ndarray:
    """O(1)-dispatched built-in effect renderer."""
    fn = _EFFECT_RENDERERS.get(effect_type)
    if fn is None:
        return np.broadcast_to(pal_arr[0], (u.shape[0], 3)).copy()
    ctx = _FxCtx(
        p=params or {},
        u=u, v=v, x=x, y=y, z=z,
        t_sec=t_sec, local_t=local_t, progress=progress,
        duration_sec=duration_sec, frame_idx=frame_idx, fps=fps,
        pal_arr=pal_arr, audio=audio, clip=clip, model_name=model_name,
        video=video, prev_rgb=prev_rgb, last_rgb=last_rgb,
        state_box=state_box, extra_ctx=extra_ctx,
    )
    return fn(ctx)


# ----------------------------------------------------------------------
# Post-Processing: Palette Grading, Sparkles, Blur, Strobe & Transitions
# ----------------------------------------------------------------------
def _apply_palette_grading(
    rgb: np.ndarray,
    pal: TimelinePalette,
    t_sec: float,
    audio: Dict[str, Any],
) -> np.ndarray:
    out = rgb
    if abs(pal.hue_shift) > 0.004 or abs(pal.saturation - 1.0) > 0.004:
        h, s, v = rgb_to_hsv_vec(out)
        h = (h + pal.hue_shift) % 1.0
        s = np.clip(s * pal.saturation, 0.0, 1.0)
        out = hsv_to_rgb_vec(h, s, v)
    if abs(pal.contrast) > 0.004:
        factor = math.pow(2.0, pal.contrast * 1.5)
        out = np.clip((out - 0.5) * factor + 0.5, 0.0, 1.0)
    if abs(pal.brightness - 1.0) > 0.004:
        out = np.clip(out * pal.brightness, 0.0, 1.0)
    sp = float(pal.sparkle)
    if pal.music_sparkle:
        sp = min(1.0, sp + float(audio.get("high", 0.0)) * 0.7)
    if sp > 0.01:
        n = out.shape[0]
        h1, _, h3 = _pixel_hashes(n, 211)
        ph = t_sec * (2.5 + h3 * 3.5) + h1 * 11.0
        cyc = np.mod(ph, 1.0)
        slot = np.floor(ph).astype(np.uint32)
        h_sp = (slot * np.uint32(2654435761) + np.arange(n, dtype=np.uint32) * np.uint32(1597334677)) & np.uint32(0xFFFF)
        active = (h_sp.astype(np.float32) / 65535.0) < (sp * 0.45)
        glint = np.where(active, np.power(np.clip(1.0 - np.abs(cyc * 2.0 - 1.0), 0.0, 1.0), 4.0), 0.0).astype(np.float32)
        out = np.clip(out + glint[:, None] * 0.95, 0.0, 1.0)
    return out


def _transition_mask(
    kind: str,
    frac: float,
    u: np.ndarray,
    xyz: np.ndarray,
    easing: str,
) -> np.ndarray:
    """Return smooth per-LED alpha mask in [0, 1] for an in/out transition."""
    f = apply_easing(frac, easing)
    if kind == "fade":
        return np.full(u.shape[0], f, dtype=np.float32)
    if kind == "wipe_lr":
        return smoothstep(u - 0.06, u + 0.06, np.full_like(u, f * 1.12 - 0.06))
    if kind == "wipe_rl":
        return smoothstep((1.0 - u) - 0.06, (1.0 - u) + 0.06, np.full_like(u, f * 1.12 - 0.06))
    if kind == "center_out":
        d = np.abs(u - 0.5) * 2.0
        return smoothstep(d - 0.08, d + 0.08, np.full_like(u, f * 1.16 - 0.08))
    if kind == "dissolve":
        h1, _, _ = _pixel_hashes(u.shape[0], 401)
        return smoothstep(h1 - 0.08, h1 + 0.08, np.full_like(u, f * 1.16 - 0.08))
    if kind == "clock_3d":
        ang = (np.arctan2(xyz[:, 1], xyz[:, 0]) / TAU) % 1.0
        return smoothstep(ang - 0.06, ang + 0.06, np.full_like(u, f * 1.12 - 0.06))
    return np.full(u.shape[0], f, dtype=np.float32)


def _apply_spatial_blur(rgb: np.ndarray, blur: float) -> np.ndarray:
    if blur <= 0.01 or rgb.shape[0] < 3:
        return rgb
    rad = max(1, min(8, int(round(blur * 6.0))))
    xs = np.arange(-rad, rad + 1, dtype=np.float32)
    sigma = max(0.6, blur * 2.6)
    k = np.exp(-0.5 * (xs / sigma) ** 2)
    k /= np.sum(k)
    out = np.empty_like(rgb)
    for c in range(3):
        out[:, c] = np.convolve(np.pad(rgb[:, c], rad, mode="edge"), k, mode="valid")
    return out


# ----------------------------------------------------------------------
# 11 Layer Blend Modes
# ----------------------------------------------------------------------
def blend_layers(
    base: np.ndarray,
    top: np.ndarray,
    alpha: np.ndarray,
    blend_mode: str,
) -> np.ndarray:
    """Composite `top` (N,3) over `base` (N,3) with per-pixel `alpha` (N,1)."""
    a = np.clip(alpha, 0.0, 1.0)
    if blend_mode == "add":
        return np.clip(base + top * a, 0.0, 1.0)
    if blend_mode == "screen":
        scr = 1.0 - (1.0 - base) * (1.0 - top)
        return base * (1.0 - a) + scr * a
    if blend_mode == "multiply":
        mul = base * top
        return base * (1.0 - a) + mul * a
    if blend_mode == "max":
        mx = np.maximum(base, top)
        return base * (1.0 - a) + mx * a
    if blend_mode == "min":
        mn = np.minimum(base, top)
        return base * (1.0 - a) + mn * a
    if blend_mode == "average":
        avg = (base + top) * 0.5
        return base * (1.0 - a) + avg * a
    if blend_mode == "mask":
        # Mask top by luminance of base (top only shines where base is dark)
        base_lum = np.max(base, axis=-1, keepdims=True)
        return np.clip(base + top * a * (1.0 - base_lum), 0.0, 1.0)
    if blend_mode == "unmask":
        # Reveal top ONLY where base is already illuminated (classic xLights "1 reveals 2"!)
        base_lum = np.max(base, axis=-1, keepdims=True)
        return base * (1.0 - a * base_lum) + top * (a * base_lum)
    if blend_mode == "difference":
        diff = np.abs(base - top)
        return base * (1.0 - a) + diff * a
    if blend_mode == "override":
        return base * (1.0 - a) + top * a
    # normal (alpha over, where black top still replaces at full opacity like xLights Normal)
    return base * (1.0 - a) + top * a


def get_builtin_shader_template(effect_type: str) -> Dict[str, Any]:
    """Return a clean editable pure-shader Python template (`def shade(ctx):`) for any built-in effect."""
    et = (effect_type or "").strip().lower()
    if et == "pacifica":
        return {
            "sliders": [
                {"id": "speed", "label": "Wave Speed", "type": "slider", "min": 0.1, "max": 5.0, "step": 0.05, "default": 1.1},
                {"id": "whitecaps", "label": "Whitecaps", "type": "slider", "min": 0.0, "max": 1.0, "step": 0.02, "default": 0.45},
            ],
            "code": (
                "def shade(ctx):\n"
                "    p = ctx['p']\n"
                "    tt = ctx['local_t'] * float(p.get('speed', 1.1))\n"
                "    wcap = float(p.get('whitecaps', 0.45))\n"
                "    w1 = 0.5 + 0.5 * sin(ctx['u'] * tau * 1.4 - tt * 0.85 + ctx['x'] * 1.2)\n"
                "    w2 = 0.5 + 0.5 * sin(ctx['u'] * tau * 2.6 + tt * 1.15 - ctx['y'] * 1.4)\n"
                "    w3 = 0.5 + 0.5 * sin(ctx['u'] * tau * 4.2 - tt * 1.65 + ctx['z'] * 1.5)\n"
                "    wave = clip(w1 * 0.42 + w2 * 0.33 + w3 * 0.25, 0.0, 1.0)\n"
                "    col = ctx['palette'](wave * 0.85 + tt * 0.04)\n"
                "    caps = clip((wave - 0.65) / 0.35, 0.0, 1.0) ** 2.2 * wcap\n"
                "    return clip(col * (0.35 + 0.65 * wave)[:, None] + caps[:, None] * 0.9, 0.0, 1.0)\n"
            ),
        }
    if et == "fire2012":
        return {
            "sliders": [
                {"id": "cooling", "label": "Cooling", "type": "slider", "min": 0.1, "max": 1.0, "step": 0.02, "default": 0.52},
                {"id": "sparking", "label": "Sparking", "type": "slider", "min": 0.05, "max": 1.0, "step": 0.02, "default": 0.45},
            ],
            "code": (
                "def shade(ctx):\n"
                "    p = ctx['p']\n"
                "    n = ctx['count']\n"
                "    cool = float(p.get('cooling', 0.52))\n"
                "    spark = float(p.get('sparking', 0.45))\n"
                "    st = ctx['state']\n"
                "    heat = st.get('heat')\n"
                "    if heat is None or heat.size != n:\n"
                "        heat = clip(1.0 - ctx['u'], 0.0, 1.0) * 0.5\n"
                "    h_rand = fract(sin(ctx['idx'] * 12.9898 + ctx['frame'] * 1.37) * 43758.5453)\n"
                "    heat = maximum(0.0, heat - cool * 0.08 * (0.4 + 0.6 * h_rand))\n"
                "    heat = heat * 0.55 + np.roll(heat, 1) * 0.45\n"
                "    base_mask = where(ctx['u'] < 0.14, 1.0, 0.0)\n"
                "    heat = clip(heat + base_mask * where(h_rand < spark * 0.45, 0.65, 0.0), 0.0, 1.0)\n"
                "    st['heat'] = heat\n"
                "    r = clip(heat * 2.5, 0.0, 1.0)\n"
                "    g = clip((heat - 0.32) * 2.1, 0.0, 1.0)\n"
                "    b = clip((heat - 0.72) * 3.2, 0.0, 1.0)\n"
                "    return (r, g, b)\n"
            ),
        }
    if et == "video_ambilight":
        return {
            "sliders": [
                {"id": "motion_boost", "label": "Motion Flash", "type": "slider", "min": 0.0, "max": 1.5, "step": 0.05, "default": 0.4},
                {"id": "audio_glow", "label": "Beat Lift", "type": "slider", "min": 0.0, "max": 1.0, "step": 0.05, "default": 0.25},
            ],
            "code": (
                "def shade(ctx):\n"
                "    p = ctx['p']\n"
                "    mb = float(p.get('motion_boost', 0.4))\n"
                "    ag = float(p.get('audio_glow', 0.25))\n"
                "    if ctx['has_video']:\n"
                "        sx = clip((ctx['x'] + 1.0) * 0.5, 0.0, 1.0)\n"
                "        sy = clip((ctx['y'] + 1.0) * 0.5, 0.0, 1.0)\n"
                "        rgb = ctx['video_sample'](sx, sy)\n"
                "        gain = 1.0 + ctx['video_motion'] * mb + ctx['beat_pulse'] * ag\n"
                "        return clip(rgb * gain, 0.0, 1.0)\n"
                "    w = 0.5 + 0.5 * sin(ctx['x'] * 2.5 + ctx['y'] * 1.5 - ctx['local_t'] * 1.4)\n"
                "    return clip(ctx['palette'](ctx['u'] + ctx['local_t'] * 0.1) * w[:, None], 0.0, 1.0)\n"
            ),
        }
    if et in ("aurora", "plasma"):
        return {
            "sliders": [
                {"id": "speed", "label": "Flow Speed", "type": "slider", "min": 0.1, "max": 5.0, "step": 0.05, "default": 1.1},
                {"id": "scale", "label": "3D Scale", "type": "slider", "min": 0.4, "max": 5.0, "step": 0.1, "default": 2.0},
            ],
            "code": (
                "def shade(ctx):\n"
                "    p = ctx['p']\n"
                "    tt = ctx['local_t'] * float(p.get('speed', 1.1))\n"
                "    sc = float(p.get('scale', 2.0))\n"
                "    n1 = noise3d(ctx['x'] * sc + tt * 0.35, ctx['y'] * sc * 0.7 - tt * 0.2, ctx['z'] * sc + tt * 0.25)\n"
                "    n2 = noise3d(ctx['x'] * sc * 1.9 - tt * 0.5, ctx['y'] * sc * 1.4, ctx['z'] * sc * 1.6)\n"
                "    f = clip(0.5 + 0.4 * n1 + 0.22 * n2, 0.0, 1.0)\n"
                "    col = ctx['palette'](f + tt * 0.06)\n"
                "    return clip(col * (0.2 + 0.8 * smootherstep(f))[:, None], 0.0, 1.0)\n"
            ),
        }
    return {
        "sliders": [
            {"id": "speed", "label": "Speed", "type": "slider", "min": 0.1, "max": 6.0, "step": 0.1, "default": 1.6},
            {"id": "density", "label": "Wave Density", "type": "slider", "min": 0.5, "max": 8.0, "step": 0.1, "default": 2.5},
            {"id": "beat_react", "label": "Beat Pulse", "type": "slider", "min": 0.0, "max": 1.5, "step": 0.05, "default": 0.4},
        ],
        "code": (
            "def shade(ctx):\n"
            "    p = ctx['p']\n"
            "    spd = float(p.get('speed', 1.6))\n"
            "    dens = float(p.get('density', 2.5))\n"
            "    br = float(p.get('beat_react', 0.4))\n"
            "    w = 0.5 + 0.5 * sin(ctx['u'] * tau * dens - ctx['local_t'] * spd * 2.0 + ctx['theta'])\n"
            "    col = ctx['palette'](ctx['u'] * 0.8 + ctx['local_t'] * 0.12)\n"
            "    gain = 0.75 + br * max(ctx['beat_pulse'], ctx['bass'])\n"
            "    return clip(col * (w * gain)[:, None], 0.0, 1.0)\n"
        ),
    }


def render_clip_on_leds(
    clip: TimelineClip,
    u_1d: np.ndarray,
    xyz: np.ndarray,
    t_ms: float,
    fps: int,
    audio: Dict[str, Any],
    model_name: str = "",
    video: Optional[Dict[str, Any]] = None,
    prev_rgb: Optional[np.ndarray] = None,
    last_rgb: Optional[np.ndarray] = None,
    state_box: Optional[ShaderStateBox] = None,
    extra_ctx: Optional[Dict[str, Any]] = None,
    custom_effect_resolver: Optional[Callable[[str], Any]] = None,
    custom_effect_renderer: Optional[Callable[..., Tuple[np.ndarray, np.ndarray]]] = None,
) -> Tuple[np.ndarray, np.ndarray]:
    """Render one TimelineClip onto a set of LEDs -> (rgb (N,3), alpha (N,1)) in float32 [0,1]."""
    n = u_1d.shape[0]
    dur_ms = max(0.01, float(clip.end_ms) - float(clip.start_ms))
    local_ms = max(0.0, min(dur_ms, float(t_ms) - float(clip.start_ms)))
    progress = local_ms / dur_ms
    t_sec = float(t_ms) / 1000.0
    local_t = local_ms / 1000.0
    if extra_ctx is not None and "frame_idx_override" in extra_ctx:
        frame_idx = int(extra_ctx["frame_idx_override"])
    else:
        frame_idx = int(round(t_sec * float(fps)))

    ls: TimelineLayerSettings = clip.layer_settings
    u, v, x, y, z = project_coords(u_1d, xyz, ls.buffer_style)
    pal_arr = active_palette_array(clip.palette)

    if clip.effect_type == "custom_effect" and custom_effect_resolver is not None and custom_effect_renderer is not None:
        eff_def = custom_effect_resolver(clip.custom_effect_id or str(clip.params.get("custom_effect_id", "")))
        if eff_def is not None:
            rgb, c_alpha = custom_effect_renderer(
                effect_def=eff_def,
                u_1d=u_1d,
                xyz=xyz,
                t_ms=t_ms,
                local_t=local_t,
                progress=progress,
                duration_sec=dur_ms / 1000.0,
                fps=fps,
                audio=audio,
                video=video,
                prev_rgb=prev_rgb,
                state_store=extra_ctx.get("state_store") if extra_ctx else None,
                state_prefix=f"clip:{clip.id}",
                extra_ctx=extra_ctx,
                param_overrides=clip.params,
                model_name=model_name,
            )
            rgb = _apply_palette_grading(rgb, clip.palette, t_sec, audio)
            if ls.blur > 0.01:
                rgb = _apply_spatial_blur(rgb, ls.blur)
            alpha = c_alpha[:, 0] * float(ls.opacity)
            if ls.fade_in_ms > 0 and local_ms < ls.fade_in_ms:
                alpha *= _transition_mask(ls.transition_in, local_ms / ls.fade_in_ms, u, xyz, ls.easing)
            rem_ms = dur_ms - local_ms
            if ls.fade_out_ms > 0 and rem_ms < ls.fade_out_ms:
                alpha *= _transition_mask(ls.transition_out, rem_ms / ls.fade_out_ms, u, xyz, ls.easing)
            if ls.strobe_hz > 0.1:
                gate = 1.0 if ((local_t * ls.strobe_hz) % 1.0) < 0.5 else 0.0
                alpha *= gate
            return np.asarray(rgb, dtype=np.float32), alpha[:, None]

    rgb = _render_effect_core(
        effect_type=clip.effect_type,
        params=clip.params,
        u=u, v=v, x=x, y=y, z=z,
        t_sec=t_sec, local_t=local_t, progress=progress,
        duration_sec=dur_ms / 1000.0, frame_idx=frame_idx, fps=fps,
        pal_arr=pal_arr, audio=audio, clip=clip, model_name=model_name,
        video=video, prev_rgb=prev_rgb, last_rgb=last_rgb,
        state_box=state_box, extra_ctx=extra_ctx,
    )
    rgb = _apply_palette_grading(rgb, clip.palette, t_sec, audio)
    if ls.blur > 0.01:
        rgb = _apply_spatial_blur(rgb, ls.blur)

    alpha = np.full(n, float(ls.opacity), dtype=np.float32)
    if ls.fade_in_ms > 0 and local_ms < ls.fade_in_ms:
        alpha *= _transition_mask(ls.transition_in, local_ms / ls.fade_in_ms, u, xyz, ls.easing)
    rem_ms = dur_ms - local_ms
    if ls.fade_out_ms > 0 and rem_ms < ls.fade_out_ms:
        alpha *= _transition_mask(ls.transition_out, rem_ms / ls.fade_out_ms, u, xyz, ls.easing)
    if ls.strobe_hz > 0.1:
        gate = 1.0 if ((local_t * ls.strobe_hz) % 1.0) < 0.5 else 0.0
        alpha *= gate

    return np.asarray(rgb, dtype=np.float32), alpha[:, None]
