"""xLights Sequence (.xsq/.xml/.zip/.xsqz) & Model (xlights_rgbeffects.xml/.xmodel) Importer.

Features:
- Parses authentic xLights `.xsq` sequences (header, media, timing tracks, multi-layer
  model & submodel tracks, ColorPalettes, Value Curves, EffectDB settings, Layer/Buffer/
  Transition parameters) and `.zip`/`.xsqz` packaged sequences.
- Parses `xlights_rgbeffects.xml` and standalone `.xmodel` files (models, submodels,
  model groups, chained StartChannel expressions, and 2D/3D layout coordinates).
- Rule-based effect mapping engine (`XlightsRulesStore`) with 50+ built-in xLights ->
  TetraManager effect & parameter translation rules, fully user-editable and persisted
  in `config/xlights_import_rules.json` + `config/xlights_models.json`.
- Safe two-step Preview -> Import workflow: auto-matches xLights models/groups to live
  TetraManager strips, zones, Hue Entertainment bulbs, and groups, with full manual
  override support before creating the editable `SequenceProject`.
"""

from __future__ import annotations

import io
import json
import logging
import math
import os
import re
import threading
import time
import uuid
import xml.etree.ElementTree as ET
import zipfile
from typing import Any, Dict, List, Optional, Tuple

from ...models import (
    AppConfig,
    ControllerConfig,
    LightGroup,
    SequenceProject,
    SpatialPoint3D,
    StripConfig,
    StripZone,
    TimelineClip,
    TimelineLayerSettings,
    TimelineMarker,
    TimelinePalette,
    TimelineTrack,
    XlightsEffectRule,
    XlightsImportedGroup,
    XlightsImportedModel,
    XlightsImportRulesConfig,
    XlightsModelRegistry,
    XlightsParamMapping,
    XlightsSubModelDef,
)
from ...plugin_host import extract_show_layout_lights_from_config
from ...shader_engine import EFFECT_CATALOG

logger = logging.getLogger(__name__)

MAX_XML_BYTES = 30 * 1024 * 1024
MAX_ZIP_BYTES = 90 * 1024 * 1024

_VALID_EFFECT_IDS = {e["id"] for e in EFFECT_CATALOG} | {"skip"}
_EFFECT_DEFAULTS: Dict[str, Dict[str, Any]] = {
    e["id"]: {p["id"]: p["default"] for p in (e.get("params") or [])}
    for e in EFFECT_CATALOG
}
_EFFECT_NAMES: Dict[str, str] = {e["id"]: e["name"] for e in EFFECT_CATALOG}

_TRACK_PALETTE_COLORS = [
    "#38e4ff", "#f5b95b", "#2ee6a6", "#ff5cc8",
    "#b983ff", "#ff7b54", "#64b5ff", "#ffe270",
]
_MARKER_COLORS = ["#f5b95b", "#38e4ff", "#ff5cc8", "#2ee6a6", "#b983ff", "#ff7b54"]


# ----------------------------------------------------------------------
# Default Built-in xLights -> TetraManager Mapping Rules (50+ Effects)
# ----------------------------------------------------------------------
def _pm(
    source_key: str,
    target_param: str,
    transform: str = "direct",
    scale: float = 1.0,
    offset: float = 0.0,
    min_val: Optional[float] = None,
    max_val: Optional[float] = None,
    choice_map: Optional[Dict[str, str]] = None,
) -> XlightsParamMapping:
    return XlightsParamMapping(
        source_key=source_key,
        target_param=target_param,
        transform=transform,  # type: ignore[arg-type]
        scale=scale,
        offset=offset,
        min_val=min_val,
        max_val=max_val,
        choice_map=choice_map or {},
    )


def build_default_xlights_rules() -> List[XlightsEffectRule]:
    """Build the comprehensive default xLights -> TetraManager effect mapping rulebook."""
    return [
        # --- Direct 1:1 Native Effects (with full xLights E_* parameter translation) ---
        XlightsEffectRule(
            xlights_effect="On",
            target_effect="on",
            notes="Exact match: intensity ramp and palette cycling.",
            param_mappings=[
                _pm("E_TEXTCTRL_Eff_On_Start", "start_level", "scale", scale=0.01, min_val=0.0, max_val=1.0),
                _pm("E_TEXTCTRL_Eff_On_End", "end_level", "scale", scale=0.01, min_val=0.0, max_val=1.0),
                _pm("E_TEXTCTRL_On_Cycles", "cycle_colors", "bool"),
            ],
            builtin=True,
        ),
        XlightsEffectRule(
            xlights_effect="Off",
            target_effect="off",
            notes="Exact match: explicit blackout / layer cutout.",
            builtin=True,
        ),
        XlightsEffectRule(
            xlights_effect="Color Wash",
            target_effect="color_wash",
            notes="Exact match: crossfading palette wash with optional shimmer.",
            param_mappings=[
                _pm("E_TEXTCTRL_ColorWash_Cycles", "cycles", "scale", scale=1.0, min_val=0.2, max_val=12.0),
                _pm("E_SLIDER_ColorWash_Count", "cycles", "scale", scale=0.2, min_val=0.2, max_val=12.0),
                _pm("E_CHECKBOX_ColorWash_Shimmer", "shimmer", "scale", scale=0.55, min_val=0.0, max_val=1.0),
                _pm("E_CHECKBOX_ColorWash_VFade", "direction", "choice_map", choice_map={"1": "vertical", "true": "vertical"}),
                _pm("E_CHECKBOX_ColorWash_HFade", "direction", "choice_map", choice_map={"1": "horizontal", "true": "horizontal"}),
            ],
            builtin=True,
        ),
        XlightsEffectRule(
            xlights_effect="Bars",
            target_effect="bars",
            notes="Exact match: anti-aliased multi-color bars with 3D shading & highlight.",
            param_mappings=[
                _pm("E_SLIDER_Bars_BarCount", "repeat", "scale", scale=1.0, min_val=1.0, max_val=12.0),
                _pm("E_TEXTCTRL_Bars_Cycles", "cycles", "scale", scale=1.0, min_val=0.1, max_val=16.0),
                _pm("E_CHOICE_Bars_Direction", "direction", "choice_map", choice_map={
                    "up": "up", "down": "down", "left": "left", "right": "right",
                    "expand": "expand", "compress": "compress",
                    "alternate up": "up", "alternate down": "down",
                    "alternate left": "left", "alternate right": "right",
                    "custom horz": "right", "custom vert": "up",
                }),
                _pm("E_CHECKBOX_Bars_3D", "shading_3d", "bool"),
                _pm("E_CHECKBOX_Bars_Highlight", "highlight", "bool"),
            ],
            builtin=True,
        ),
        XlightsEffectRule(
            xlights_effect="Spirals",
            target_effect="spirals",
            notes="Exact match: rotating helical 3D/ribbon spirals.",
            param_mappings=[
                _pm("E_SLIDER_Spirals_Count", "count", "scale", scale=1.0, min_val=1.0, max_val=10.0),
                _pm("E_TEXTCTRL_Spirals_Rotation", "twist", "scale", scale=0.5, min_val=-8.0, max_val=8.0),
                _pm("E_SLIDER_Spirals_Thickness", "thickness", "scale", scale=0.01, min_val=0.08, max_val=0.95),
                _pm("E_TEXTCTRL_Spirals_Movement", "speed", "scale", scale=1.0, min_val=-10.0, max_val=10.0),
                _pm("E_CHECKBOX_Spirals_Blend", "blend", "bool"),
            ],
            builtin=True,
        ),
        XlightsEffectRule(
            xlights_effect="SingleStrand",
            target_effect="single_strand",
            notes="Exact match: chases (bounce/dual/middle) and marching skips.",
            param_mappings=[
                _pm("E_NOTEBOOK_SSEFFECT_TYPE", "mode", "choice_map", choice_map={
                    "chase": "chase", "skips": "skips", "fx": "chase",
                }),
                _pm("E_SLIDER_Number_Chases", "chases", "scale", scale=1.0, min_val=1.0, max_val=16.0),
                _pm("E_TEXTCTRL_Chase_Rotations", "rotations", "scale", scale=1.0, min_val=0.2, max_val=16.0),
                _pm("E_SLIDER_Color_Mix1", "chase_size", "scale", scale=0.01, min_val=0.04, max_val=0.95),
                _pm("E_CHOICE_Chase_Type1", "style", "choice_map", choice_map={
                    "left-right": "left_right", "right-left": "right_left",
                    "bounce from left": "bounce_lr", "bounce from right": "bounce_rl",
                    "dual bounce": "dual_bounce", "from middle": "from_middle",
                    "dual chase": "middle_out", "auto reverse": "bounce_lr",
                }),
                _pm("E_CHECKBOX_Chase_3dFade1", "fade_3d", "bool"),
                _pm("E_SLIDER_Skips_BandSize", "band_size", "scale", scale=1.0, min_val=1.0, max_val=20.0),
                _pm("E_SLIDER_Skips_SkipSize", "skip_size", "scale", scale=1.0, min_val=1.0, max_val=20.0),
                _pm("E_SLIDER_Skips_Advance", "advance", "scale", scale=0.2, min_val=0.1, max_val=10.0),
            ],
            builtin=True,
        ),
        XlightsEffectRule(
            xlights_effect="Marquee",
            target_effect="marquee",
            notes="Exact match: smooth anti-aliased chasing marquee bands.",
            param_mappings=[
                _pm("E_SLIDER_Marquee_Band_Size", "band_size", "scale", scale=1.0, min_val=1.0, max_val=24.0),
                _pm("E_SLIDER_Marquee_Skip_Size", "skip_size", "scale", scale=1.0, min_val=0.0, max_val=24.0),
                _pm("E_SLIDER_Marquee_Speed", "speed", "scale", scale=0.4, min_val=-12.0, max_val=12.0),
                _pm("E_SLIDER_Marquee_Stagger", "stagger", "scale", scale=0.05, min_val=0.0, max_val=1.0),
                _pm("E_CHECKBOX_Marquee_Reverse", "reverse", "bool"),
            ],
            builtin=True,
        ),
        XlightsEffectRule(
            xlights_effect="Butterflies",
            target_effect="butterflies",
            notes="Exact match: harmonic butterfly interference patterns.",
            param_mappings=[
                _pm("E_SLIDER_Butterflies_Speed", "speed", "scale", scale=0.15, min_val=0.1, max_val=8.0),
                _pm("E_SLIDER_Butterflies_Chunks", "chunks", "scale", scale=1.0, min_val=1.0, max_val=10.0),
                _pm("E_SLIDER_Butterflies_Style", "style", "choice_map", choice_map={
                    "1": "classic", "2": "prism", "3": "helix", "4": "ripple", "5": "kaleido",
                }),
                _pm("E_CHOICE_Butterflies_Colors", "use_palette", "choice_map", choice_map={
                    "palette": "true", "rainbow": "false",
                }),
            ],
            builtin=True,
        ),
        XlightsEffectRule(
            xlights_effect="Fire",
            target_effect="fire",
            notes="Exact match: volumetric rising convection flame.",
            param_mappings=[
                _pm("E_SLIDER_Fire_Height", "height", "scale", scale=0.012, min_val=0.15, max_val=1.5),
                _pm("E_TEXTCTRL_Fire_GrowthCycles", "speed", "scale", scale=1.2, min_val=0.2, max_val=8.0),
                _pm("E_SLIDER_Fire_HueShift", "hue_shift", "scale", scale=0.01, min_val=0.0, max_val=1.0),
            ],
            builtin=True,
        ),
        XlightsEffectRule(
            xlights_effect="Fireworks",
            target_effect="fireworks",
            notes="Exact match: multi-burst 3D/2D expanding fireworks with gravity.",
            param_mappings=[
                _pm("E_SLIDER_Fireworks_Explosions", "bursts", "scale", scale=0.35, min_val=1.0, max_val=16.0),
                _pm("E_SLIDER_Fireworks_Count", "particles", "scale", scale=0.35, min_val=4.0, max_val=32.0),
                _pm("E_SLIDER_Fireworks_Velocity", "velocity", "scale", scale=0.35, min_val=0.2, max_val=4.0),
                _pm("E_SLIDER_Fireworks_Fade", "fade", "scale", scale=0.025, min_val=0.2, max_val=2.5),
            ],
            builtin=True,
        ),
        XlightsEffectRule(
            xlights_effect="Plasma",
            target_effect="plasma",
            notes="Exact match: liquid multi-octave 3D interference plasma.",
            param_mappings=[
                _pm("E_SLIDER_Plasma_Speed", "speed", "scale", scale=0.15, min_val=0.1, max_val=8.0),
                _pm("E_SLIDER_Plasma_Line_Density", "scale", "scale", scale=1.2, min_val=0.5, max_val=10.0),
                _pm("E_SLIDER_Plasma_Style", "style", "choice_map", choice_map={
                    "1": "liquid", "2": "aurora", "3": "electric", "4": "nebula",
                }),
            ],
            builtin=True,
        ),
        XlightsEffectRule(
            xlights_effect="Wave",
            target_effect="wave",
            notes="Exact match: smooth anti-aliased sine/triangle/square/decay waves.",
            param_mappings=[
                _pm("E_CHOICE_Wave_Type", "waveform", "choice_map", choice_map={
                    "sine": "sine", "triangle": "triangle", "square": "square",
                    "sawtooth": "sawtooth", "decaysine": "decay", "fractal/ivy": "sine",
                }),
                _pm("E_SLIDER_Number_Waves", "frequency", "scale", scale=0.012, min_val=0.5, max_val=12.0),
                _pm("E_TEXTCTRL_Wave_YSpeed", "speed", "scale", scale=0.5, min_val=-10.0, max_val=10.0),
                _pm("E_SLIDER_Thickness_Percentage", "thickness", "scale", scale=0.01, min_val=0.08, max_val=1.0),
                _pm("E_CHOICE_Fill_Colors", "fill", "choice_map", choice_map={"none": "false", "same": "true", "rainbow": "true", "palette": "true"}),
            ],
            builtin=True,
        ),
        XlightsEffectRule(
            xlights_effect="Pinwheel",
            target_effect="pinwheel",
            notes="Exact match: spinning radial pinwheel arms with twist.",
            param_mappings=[
                _pm("E_SLIDER_Pinwheel_Arms", "arms", "scale", scale=1.0, min_val=1.0, max_val=12.0),
                _pm("E_SLIDER_Pinwheel_Twist", "twist", "scale", scale=0.015, min_val=-6.0, max_val=6.0),
                _pm("E_SLIDER_Pinwheel_Speed", "speed", "scale", scale=0.18, min_val=-10.0, max_val=10.0),
                _pm("E_SLIDER_Pinwheel_Thickness", "thickness", "scale", scale=0.01, min_val=0.1, max_val=1.0),
                _pm("E_SLIDER_PinwheelXC", "center_x", "scale", scale=0.01, min_val=-1.0, max_val=1.0),
                _pm("E_SLIDER_PinwheelYC", "center_y", "scale", scale=0.01, min_val=-1.0, max_val=1.0),
            ],
            builtin=True,
        ),
        XlightsEffectRule(
            xlights_effect="Fan",
            target_effect="fan",
            notes="Exact match: rotating radial fan blades with radius & twist.",
            param_mappings=[
                _pm("E_SLIDER_Fan_Num_Blades", "blades", "scale", scale=1.0, min_val=1.0, max_val=16.0),
                _pm("E_SLIDER_Fan_Blade_Width", "blade_width", "scale", scale=0.01, min_val=0.08, max_val=0.95),
                _pm("E_SLIDER_Fan_Revolutions", "revolutions", "scale", scale=0.0028, min_val=-10.0, max_val=10.0),
                _pm("E_SLIDER_Fan_Blade_Angle", "twist", "scale", scale=0.015, min_val=-6.0, max_val=6.0),
                _pm("E_SLIDER_Fan_Start_Radius", "start_radius", "scale", scale=0.01, min_val=0.0, max_val=1.5),
                _pm("E_SLIDER_Fan_End_Radius", "end_radius", "scale", scale=0.012, min_val=0.1, max_val=2.2),
                _pm("E_SLIDER_Fan_Accel", "accel", "scale", scale=0.2, min_val=-2.0, max_val=2.0),
                _pm("E_SLIDER_Fan_CenterX", "center_x", "scale", scale=0.02, offset=-1.0, min_val=-1.0, max_val=1.0),
                _pm("E_SLIDER_Fan_CenterY", "center_y", "scale", scale=0.02, offset=-1.0, min_val=-1.0, max_val=1.0),
                _pm("E_CHECKBOX_Fan_Reverse", "reverse", "bool"),
            ],
            builtin=True,
        ),
        XlightsEffectRule(
            xlights_effect="Shockwave",
            target_effect="shockwave",
            notes="Exact match: expanding 3D spherical/radial shockwave ring.",
            param_mappings=[
                _pm("E_SLIDER_Shockwave_Start_Radius", "start_radius", "scale", scale=0.01, min_val=0.0, max_val=2.0),
                _pm("E_SLIDER_Shockwave_End_Radius", "end_radius", "scale", scale=0.012, min_val=0.1, max_val=2.5),
                _pm("E_SLIDER_Shockwave_Start_Width", "width", "scale", scale=0.01, min_val=0.04, max_val=1.0),
                _pm("E_SLIDER_Shockwave_Accel", "accel", "scale", scale=0.2, min_val=-2.0, max_val=2.0),
                _pm("E_SLIDER_Shockwave_CenterX", "center_x", "scale", scale=0.02, offset=-1.0, min_val=-1.0, max_val=1.0),
                _pm("E_SLIDER_Shockwave_CenterY", "center_y", "scale", scale=0.02, offset=-1.0, min_val=-1.0, max_val=1.0),
                _pm("E_SLIDER_Shockwave_Cycles", "repeats", "scale", scale=1.0, min_val=1.0, max_val=16.0),
            ],
            builtin=True,
        ),
        XlightsEffectRule(
            xlights_effect="Strobes",
            target_effect="strobe",
            notes="Exact match: high-FPS pixel sparks or full-room strobes.",
            default_params={"mode": "pixel_sparks"},
            param_mappings=[
                _pm("E_SLIDER_Number_Strobes", "density", "scale", scale=0.012, min_val=0.05, max_val=1.0),
                _pm("E_SLIDER_Strobe_Duration", "hz", "invert_scale", scale=22.0, offset=2.0, min_val=2.0, max_val=40.0),
            ],
            builtin=True,
        ),
        XlightsEffectRule(
            xlights_effect="Twinkle",
            target_effect="twinkle",
            notes="Exact match: C2 smooth fairy-light twinkles.",
            param_mappings=[
                _pm("E_SLIDER_Twinkle_Count", "density", "scale", scale=0.01, min_val=0.05, max_val=1.0),
                _pm("E_SLIDER_Twinkle_Steps", "speed", "invert_scale", scale=8.0, offset=0.4, min_val=0.3, max_val=8.0),
            ],
            builtin=True,
        ),
        XlightsEffectRule(
            xlights_effect="Shimmer",
            target_effect="shimmer",
            notes="Exact match: high-FPS crystalline shimmer.",
            param_mappings=[
                _pm("E_TEXTCTRL_Shimmer_Cycles", "speed", "scale", scale=1.5, min_val=0.2, max_val=12.0),
                _pm("E_SLIDER_Shimmer_Duty_Factor", "depth", "scale", scale=0.01, min_val=0.1, max_val=1.0),
            ],
            builtin=True,
        ),
        XlightsEffectRule(
            xlights_effect="Garlands",
            target_effect="garlands",
            notes="Exact match: cascading stacking color ribbons.",
            param_mappings=[
                _pm("E_SLIDER_Garlands_Spacing", "bands", "invert_scale", scale=14.0, offset=2.0, min_val=2.0, max_val=16.0),
                _pm("E_TEXTCTRL_Garlands_Cycles", "speed", "scale", scale=1.0, min_val=0.2, max_val=6.0),
                _pm("E_CHOICE_Garlands_Direction", "direction", "choice_map", choice_map={
                    "up": "up", "down": "down", "left": "left", "right": "right",
                }),
            ],
            builtin=True,
        ),
        XlightsEffectRule(
            xlights_effect="Meteors",
            target_effect="meteors",
            notes="Exact match: falling/exploding 3D comet streaks.",
            param_mappings=[
                _pm("E_SLIDER_Meteors_Count", "count", "scale", scale=0.4, min_val=2.0, max_val=32.0),
                _pm("E_SLIDER_Meteors_Speed", "speed", "scale", scale=0.2, min_val=0.2, max_val=8.0),
                _pm("E_SLIDER_Meteors_Length", "tail", "scale", scale=0.01, min_val=0.05, max_val=0.8),
                _pm("E_CHOICE_Meteors_Effect", "direction", "choice_map", choice_map={
                    "down": "down", "up": "up", "left": "left", "right": "right",
                    "explode": "explode_3d", "implode": "implode_3d", "icicles": "down",
                }),
            ],
            builtin=True,
        ),
        XlightsEffectRule(
            xlights_effect="Snowflakes",
            target_effect="snowflakes",
            notes="Exact match: drifting 3D crystal glints.",
            param_mappings=[
                _pm("E_SLIDER_Snowflakes_Count", "count", "scale", scale=0.8, min_val=2.0, max_val=40.0),
                _pm("E_SLIDER_Snowflakes_Speed", "speed", "scale", scale=0.12, min_val=0.1, max_val=5.0),
            ],
            builtin=True,
        ),
        XlightsEffectRule(
            xlights_effect="Snowstorm",
            target_effect="snowflakes",
            notes="Mapped to high-density swirling Snowflakes.",
            default_params={"count": 26, "speed": 2.4, "swirl": 1.4},
            param_mappings=[
                _pm("E_SLIDER_Snowstorm_Count", "count", "scale", scale=0.5, min_val=4.0, max_val=40.0),
                _pm("E_SLIDER_Snowstorm_Speed", "speed", "scale", scale=0.18, min_val=0.2, max_val=5.0),
            ],
            builtin=True,
        ),
        XlightsEffectRule(
            xlights_effect="VU Meter",
            target_effect="vu_meter",
            notes="Exact match: audio-reactive level bars, band split, and beat pulses.",
            param_mappings=[
                _pm("E_CHOICE_VUMeter_Type", "mode", "choice_map", choice_map={
                    "level bar": "level_bar", "level pulse": "beat_pulse",
                    "level shape": "center_bar", "timing event spike": "onset_ripple",
                    "timing event pulse": "beat_pulse", "spectrogram": "band_split",
                    "waveform": "center_bar", "on": "beat_pulse",
                }),
                _pm("E_SLIDER_VUMeter_Gain", "sensitivity", "scale", scale=0.02, offset=1.3, min_val=0.3, max_val=3.0),
            ],
            builtin=True,
        ),
        XlightsEffectRule(
            xlights_effect="Music",
            target_effect="music_bars",
            notes="Exact match: multi-band frequency spectrum analyzer bars.",
            param_mappings=[
                _pm("E_CHOICE_Music_Type", "mode", "choice_map", choice_map={
                    "bars": "bars", "collide": "collide", "on": "on", "morph": "morph",
                }),
                _pm("E_SLIDER_Music_Bars", "bars", "scale", scale=1.0, min_val=3.0, max_val=16.0),
                _pm("E_SLIDER_Music_Sensitivity", "sensitivity", "scale", scale=0.025, min_val=0.3, max_val=3.0),
            ],
            builtin=True,
        ),
        XlightsEffectRule(
            xlights_effect="Curtain",
            target_effect="curtain",
            notes="Exact match: theatrical open/close/wipe curtain reveal.",
            param_mappings=[
                _pm("E_CHOICE_Curtain_Effect", "action", "choice_map", choice_map={
                    "open": "open", "close": "close",
                    "open then close": "open_close", "close then open": "close_open",
                }),
                _pm("E_CHOICE_Curtain_Edge", "edge", "choice_map", choice_map={
                    "left": "left", "right": "right", "center": "center",
                    "top": "top", "bottom": "bottom", "middle": "center",
                }),
                _pm("E_TEXTCTRL_Curtain_Repeat", "repeats", "scale", scale=1.0, min_val=1.0, max_val=8.0),
            ],
            builtin=True,
        ),
        XlightsEffectRule(
            xlights_effect="Morph",
            target_effect="morph",
            notes="Exact match: sweeping bright head + fading tail.",
            param_mappings=[
                _pm("E_SLIDER_MorphStartLength", "head_width", "scale", scale=0.005, min_val=0.02, max_val=0.4),
                _pm("E_SLIDER_MorphDuration", "tail_len", "scale", scale=0.01, min_val=0.05, max_val=1.0),
                _pm("E_SLIDER_Morph_Repeat_Count", "repeats", "scale", scale=1.0, offset=1.0, min_val=1.0, max_val=12.0),
            ],
            builtin=True,
        ),
        XlightsEffectRule(
            xlights_effect="Ripple",
            target_effect="ripple",
            notes="Exact match: geometric expanding/imploding shapes (circle, square, star, triangle, diamond).",
            param_mappings=[
                _pm("E_CHOICE_Ripple_Object_To_Draw", "shape", "choice_map", choice_map={
                    "circle": "circle", "square": "square", "triangle": "triangle",
                    "star": "star", "diamond": "diamond", "polygon": "circle",
                }),
                _pm("E_CHOICE_Ripple_Movement", "movement", "choice_map", choice_map={
                    "explode": "explode", "implode": "implode",
                }),
                _pm("E_TEXTCTRL_Ripple_Cycles", "cycles", "scale", scale=1.0, min_val=0.2, max_val=16.0),
                _pm("E_SLIDER_Ripple_Thickness", "thickness", "scale", scale=0.01, min_val=0.05, max_val=0.95),
                _pm("E_SLIDER_Ripple_Rotation", "rotation", "scale", scale=0.01, min_val=-4.0, max_val=4.0),
                _pm("E_CHECKBOX_Ripple3D", "shading_3d", "bool"),
            ],
            builtin=True,
        ),
        XlightsEffectRule(
            xlights_effect="Spirograph",
            target_effect="spirograph",
            notes="Exact match: parametric hypotrochoid ribbon curves.",
            param_mappings=[
                _pm("E_SLIDER_Spirograph_R", "outer_r", "scale", scale=0.01, min_val=0.15, max_val=1.0),
                _pm("E_SLIDER_Spirograph_r", "inner_r", "scale", scale=0.008, min_val=0.05, max_val=0.8),
                _pm("E_SLIDER_Spirograph_d", "pen_d", "scale", scale=0.01, min_val=0.05, max_val=1.0),
                _pm("E_SLIDER_Spirograph_Speed", "speed", "scale", scale=0.2, min_val=0.2, max_val=8.0),
            ],
            builtin=True,
        ),
        XlightsEffectRule(
            xlights_effect="Galaxy",
            target_effect="galaxy",
            notes="Exact match: sweeping spiral nebula beam.",
            param_mappings=[
                _pm("E_SLIDER_Galaxy_Start_Radius", "start_radius", "scale", scale=0.01, min_val=0.0, max_val=1.5),
                _pm("E_SLIDER_Galaxy_End_Radius", "end_radius", "scale", scale=0.012, min_val=0.1, max_val=2.0),
                _pm("E_SLIDER_Galaxy_Start_Width", "width", "scale", scale=0.008, min_val=0.05, max_val=0.8),
                _pm("E_SLIDER_Galaxy_Revolutions", "revolutions", "scale", scale=0.0028, min_val=0.2, max_val=8.0),
                _pm("E_SLIDER_Galaxy_Start_Angle", "start_angle", "scale", scale=1.0, min_val=-360.0, max_val=360.0),
                _pm("E_CHECKBOX_Galaxy_Reverse", "reverse", "bool"),
            ],
            builtin=True,
        ),
        XlightsEffectRule(
            xlights_effect="Candle",
            target_effect="candle",
            notes="Exact match: organic flickering candlelight.",
            param_mappings=[
                _pm("E_SLIDER_Candle_FlameAgility", "agility", "scale", scale=0.4, min_val=0.2, max_val=6.0),
                _pm("E_SLIDER_Candle_WindVariability", "flicker", "scale", scale=0.08, min_val=0.05, max_val=0.95),
            ],
            builtin=True,
        ),
        XlightsEffectRule(
            xlights_effect="Circles",
            target_effect="circles",
            notes="Exact match: bouncing/radial/bubble luminous orbs.",
            param_mappings=[
                _pm("E_SLIDER_Circles_Count", "count", "scale", scale=1.0, min_val=1.0, max_val=16.0),
                _pm("E_SLIDER_Circles_Size", "size", "scale", scale=0.025, min_val=0.06, max_val=0.75),
                _pm("E_SLIDER_Circles_Speed", "speed", "scale", scale=0.18, min_val=0.1, max_val=6.0),
                _pm("E_CHECKBOX_Circles_Radial_3D", "mode", "choice_map", choice_map={"1": "radial_3d", "true": "radial_3d"}),
                _pm("E_CHECKBOX_Circles_Radial", "mode", "choice_map", choice_map={"1": "radial", "true": "radial"}),
                _pm("E_CHECKBOX_Circles_Bubbles", "mode", "choice_map", choice_map={"1": "bubbles", "true": "bubbles"}),
            ],
            builtin=True,
        ),
        XlightsEffectRule(
            xlights_effect="Lightning",
            target_effect="lightning",
            notes="Exact match: forked electric lightning strikes.",
            param_mappings=[
                _pm("E_SLIDER_Number_Bolts", "bolts", "scale", scale=0.35, min_val=1.0, max_val=10.0),
                _pm("E_SLIDER_Lightning_WIDTH", "width", "scale", scale=0.025, min_val=0.02, max_val=0.4),
                _pm("E_CHECKBOX_ForkedLightning", "forked", "bool"),
            ],
            builtin=True,
        ),
        XlightsEffectRule(
            xlights_effect="Warp",
            target_effect="warp",
            notes="Exact match: water-drops, vortex, swirl & mirror distortion waves.",
            param_mappings=[
                _pm("E_CHOICE_Warp_Type", "warp_type", "choice_map", choice_map={
                    "water drops": "water_drops", "vortex": "vortex", "swirl": "swirl",
                    "mirror": "mirror_wave", "band": "band_twist", "dissolve": "water_drops",
                }),
                _pm("E_SLIDER_Warp_Speed", "speed", "scale", scale=0.15, min_val=0.1, max_val=8.0),
                _pm("E_SLIDER_Warp_Frequency", "frequency", "scale", scale=0.25, min_val=0.5, max_val=10.0),
            ],
            builtin=True,
        ),
        XlightsEffectRule(
            xlights_effect="Liquid",
            target_effect="liquid",
            notes="Exact match: fluid emitter droplet streams.",
            param_mappings=[
                _pm("E_SLIDER_Liquid_Velocity1", "velocity", "scale", scale=0.04, min_val=0.2, max_val=6.0),
                _pm("E_SLIDER_Liquid_Flow1", "flow", "scale", scale=0.015, min_val=0.2, max_val=2.5),
                _pm("E_SLIDER_Liquid_Size", "size", "scale", scale=0.004, min_val=0.04, max_val=0.4),
            ],
            builtin=True,
        ),
        XlightsEffectRule(
            xlights_effect="Tendril",
            target_effect="tendril",
            notes="Exact match: organic spring-flowing tendrils.",
            param_mappings=[
                _pm("E_SLIDER_Tendril_Trails", "trails", "scale", scale=0.5, min_val=1.0, max_val=10.0),
                _pm("E_SLIDER_Tendril_Thickness", "thickness", "scale", scale=0.04, min_val=0.04, max_val=0.45),
                _pm("E_SLIDER_Tendril_Speed", "speed", "scale", scale=0.2, min_val=0.2, max_val=6.0),
            ],
            builtin=True,
        ),
        XlightsEffectRule(
            xlights_effect="Tree",
            target_effect="tree",
            notes="Exact match: helical wrapping tree bands with sparkle.",
            param_mappings=[
                _pm("E_SLIDER_Tree_Branches", "branches", "scale", scale=1.0, min_val=2.0, max_val=16.0),
                _pm("E_SLIDER_Tree_Speed", "speed", "scale", scale=0.2, min_val=0.2, max_val=8.0),
            ],
            builtin=True,
        ),

        # --- Smart Rule Mappings for Matrix / Specialty xLights Effects ---
        XlightsEffectRule(
            xlights_effect="Kaleidoscope",
            target_effect="butterflies",
            notes="Mapped to Butterflies (Kaleido formula).",
            default_params={"style": "kaleido", "speed": 1.6, "chunks": 3.5},
            builtin=True,
        ),
        XlightsEffectRule(
            xlights_effect="Shape",
            target_effect="ripple",
            notes="Mapped to Ripple geometric shape bursts.",
            default_params={"shape": "star", "cycles": 2.5, "thickness": 0.32},
            builtin=True,
        ),
        XlightsEffectRule(
            xlights_effect="Fill",
            target_effect="curtain",
            notes="Mapped to Curtain smooth fill reveal.",
            default_params={"action": "close", "edge": "bottom", "softness": 0.08},
            builtin=True,
        ),
        XlightsEffectRule(
            xlights_effect="Lines",
            target_effect="plane_3d",
            notes="Mapped to 3D Volumetric Cross Beams.",
            default_params={"shape": "cross_beams", "speed": 2.2, "thickness": 0.22},
            builtin=True,
        ),
        XlightsEffectRule(
            xlights_effect="Shader",
            target_effect="plane_3d",
            notes="Mapped to 3D Volumetric shader (convert to AI Shader in Studio for custom GLSL-like logic).",
            default_params={"shape": "helix", "speed": 1.8},
            builtin=True,
        ),
        XlightsEffectRule(
            xlights_effect="Pictures",
            target_effect="color_wash",
            notes="Matrix image mapped to Color Wash (customize rule or upgrade to AI Shader).",
            default_params={"cycles": 1.0, "spatial_grad": 0.65, "direction": "horizontal"},
            builtin=True,
        ),
        XlightsEffectRule(
            xlights_effect="Video",
            target_effect="plasma",
            notes="Video layer mapped to Liquid Plasma color flow.",
            default_params={"style": "liquid", "speed": 1.8, "scale": 2.5},
            builtin=True,
        ),
        XlightsEffectRule(
            xlights_effect="Glediator",
            target_effect="plasma",
            notes="Glediator matrix mapped to Aurora Plasma.",
            default_params={"style": "aurora", "speed": 1.6},
            builtin=True,
        ),
        XlightsEffectRule(
            xlights_effect="Text",
            target_effect="marquee",
            notes="Scrolling text mapped to Marquee chasing bands.",
            default_params={"band_size": 5, "skip_size": 3, "speed": 3.5},
            builtin=True,
        ),
        XlightsEffectRule(
            xlights_effect="Life",
            target_effect="twinkle",
            notes="Cellular automata mapped to C2 Twinkle.",
            default_params={"density": 0.55, "speed": 2.4, "sharpness": 2.0},
            builtin=True,
        ),
        XlightsEffectRule(
            xlights_effect="Faces",
            target_effect="vu_meter",
            notes="Singing face mouth track mapped to audio-reactive Beat Pulse.",
            default_params={"mode": "beat_pulse", "band": "mid", "sensitivity": 1.4},
            builtin=True,
        ),
        XlightsEffectRule(
            xlights_effect="Piano",
            target_effect="music_bars",
            notes="MIDI Piano effect mapped to Music Spectrum Bars.",
            default_params={"mode": "bars", "bars": 12, "sensitivity": 1.4},
            builtin=True,
        ),
        XlightsEffectRule(
            xlights_effect="Guitar",
            target_effect="music_bars",
            notes="Guitar chords mapped to Music Collide.",
            default_params={"mode": "collide", "bars": 6, "sensitivity": 1.4},
            builtin=True,
        ),
        XlightsEffectRule(
            xlights_effect="Sketch",
            target_effect="tendril",
            notes="Sketch path mapped to flowing Tendril.",
            default_params={"trails": 3, "speed": 2.0},
            builtin=True,
        ),
        XlightsEffectRule(
            xlights_effect="Plasma2",
            target_effect="plasma",
            notes="Alias mapped to Plasma.",
            builtin=True,
        ),
        XlightsEffectRule(
            xlights_effect="DMX",
            target_effect="skip",
            notes="Raw DMX fixture channels skipped by default (change to 'on' if desired).",
            builtin=True,
        ),
        XlightsEffectRule(
            xlights_effect="Servo",
            target_effect="skip",
            notes="Servo motor tracks skipped by default.",
            builtin=True,
        ),
        XlightsEffectRule(
            xlights_effect="State",
            target_effect="on",
            notes="Model state triggers mapped to On / Solid.",
            builtin=True,
        ),
        XlightsEffectRule(
            xlights_effect="Duplicate",
            target_effect="skip",
            notes="xLights Duplicate link skipped (import parent model instead).",
            builtin=True,
        ),
        XlightsEffectRule(
            xlights_effect="*",
            target_effect="color_wash",
            notes="Fallback wildcard rule for any unrecognized xLights effect.",
            default_params={"cycles": 1.2, "spatial_grad": 0.4},
            builtin=True,
        ),
    ]


# ----------------------------------------------------------------------
# Persistent Store for Import Rules & Imported xLights Model Registry
# ----------------------------------------------------------------------
class XlightsRulesStore:
    """Thread-safe atomic JSON storage for xLights import rules and imported models."""

    def __init__(self, base_dir: str) -> None:
        cfg_dir = os.path.join(base_dir, "config")
        os.makedirs(cfg_dir, exist_ok=True)
        self.rules_path = os.path.join(cfg_dir, "xlights_import_rules.json")
        self.models_path = os.path.join(cfg_dir, "xlights_models.json")
        self._lock = threading.RLock()
        self._rules_cfg: XlightsImportRulesConfig = self._load_rules()
        self._registry: XlightsModelRegistry = self._load_registry()

    def _load_rules(self) -> XlightsImportRulesConfig:
        defaults = build_default_xlights_rules()
        if os.path.isfile(self.rules_path):
            try:
                with open(self.rules_path, "r", encoding="utf-8") as f:
                    loaded = XlightsImportRulesConfig.model_validate(json.load(f))
                # Merge any brand-new built-in defaults that weren't in an older saved rules file
                existing_keys = {r.xlights_effect.strip().lower() for r in loaded.rules}
                merged = list(loaded.rules)
                for dr in defaults:
                    if dr.xlights_effect.strip().lower() not in existing_keys:
                        merged.append(dr)
                loaded.rules = merged
                return loaded
            except Exception as exc:
                logger.warning("Failed loading xlights_import_rules.json, using defaults: %s", exc)
        return XlightsImportRulesConfig(updated_at=time.time(), rules=defaults)

    def _load_registry(self) -> XlightsModelRegistry:
        if os.path.isfile(self.models_path):
            try:
                with open(self.models_path, "r", encoding="utf-8") as f:
                    return XlightsModelRegistry.model_validate(json.load(f))
            except Exception as exc:
                logger.warning("Failed loading xlights_models.json: %s", exc)
        return XlightsModelRegistry()

    @staticmethod
    def _atomic_write_json(path: str, text: str) -> None:
        tmp = f"{path}.tmp.{uuid.uuid4().hex[:6]}"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)

    def get_rules_config(self) -> XlightsImportRulesConfig:
        with self._lock:
            return self._rules_cfg.model_copy(deep=True)

    def save_rules(self, rules: List[XlightsEffectRule]) -> XlightsImportRulesConfig:
        cleaned: List[XlightsEffectRule] = []
        seen: set[str] = set()
        for r in rules:
            xk = (r.xlights_effect or "").strip()
            if not xk:
                continue
            low = xk.lower()
            if low in seen:
                continue
            seen.add(low)
            tgt = (r.target_effect or "color_wash").strip()
            if tgt not in _VALID_EFFECT_IDS:
                tgt = "color_wash"
            cleaned.append(r.model_copy(update={"xlights_effect": xk, "target_effect": tgt}))
        # Ensure wildcard fallback always exists at the bottom
        if "*" not in seen:
            cleaned.append(
                XlightsEffectRule(
                    xlights_effect="*",
                    target_effect="color_wash",
                    notes="Fallback wildcard rule for unrecognized xLights effects.",
                    builtin=True,
                )
            )
        with self._lock:
            self._rules_cfg = XlightsImportRulesConfig(updated_at=time.time(), rules=cleaned)
            self._atomic_write_json(self.rules_path, self._rules_cfg.model_dump_json(indent=2))
            return self._rules_cfg.model_copy(deep=True)

    def reset_rules(self) -> XlightsImportRulesConfig:
        return self.save_rules(build_default_xlights_rules())

    def get_registry(self) -> XlightsModelRegistry:
        with self._lock:
            return self._registry.model_copy(deep=True)

    def upsert_registry(
        self,
        models: List[XlightsImportedModel],
        groups: List[XlightsImportedGroup],
    ) -> XlightsModelRegistry:
        with self._lock:
            by_name = {m.name.lower(): m for m in self._registry.models}
            for m in models:
                by_name[m.name.lower()] = m
            g_by_name = {g.name.lower(): g for g in self._registry.groups}
            for g in groups:
                g_by_name[g.name.lower()] = g
            self._registry = XlightsModelRegistry(
                updated_at=time.time(),
                models=sorted(by_name.values(), key=lambda x: x.name.lower()),
                groups=sorted(g_by_name.values(), key=lambda x: x.name.lower()),
            )
            self._atomic_write_json(self.models_path, self._registry.model_dump_json(indent=2))
            return self._registry.model_copy(deep=True)


# ----------------------------------------------------------------------
# Low-level xLights String, ValueCurve, Palette, Layer & Bundle Parsers
# ----------------------------------------------------------------------
_KV_SPLIT_RE = re.compile(r",(?=[A-Za-z0-9_]+(?:_[A-Za-z0-9_]+)*=)")
_HEX_COLOR_RE = re.compile(r"#[0-9a-fA-F]{6}")


def parse_xlights_kv_string(raw: str) -> Dict[str, str]:
    """Parse xLights comma-delimited `KEY=VALUE` EffectDB / ColorPalette strings safely."""
    out: Dict[str, str] = {}
    if not raw or not raw.strip():
        return out
    parts = _KV_SPLIT_RE.split(raw.strip())
    for part in parts:
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        out[k.strip()] = v.strip()
    return out


def parse_xlights_numeric(raw: Any, default: Optional[float] = None) -> Optional[float]:
    """Extract a numeric value from a plain number OR an xLights ValueCurve string."""
    if raw is None:
        return default
    s = str(raw).strip()
    if not s:
        return default
    try:
        return float(s)
    except ValueError:
        pass
    # xLights ValueCurve: Active=TRUE|Id=ID_VALUECURVE_...|Type=Ramp|Min=0.00|Max=100.00|P1=25.00|P2=75.00|Values=0.00:0.25;1.00:0.75|
    if "Active=" in s or "Values=" in s or "P1=" in s:
        fields: Dict[str, str] = {}
        for tok in s.split("|"):
            if "=" in tok:
                fk, fv = tok.split("=", 1)
                fields[fk.strip()] = fv.strip()
        mn = float(fields.get("Min", "0") or 0.0)
        mx = float(fields.get("Max", "100") or 100.0)
        if "Values" in fields and fields["Values"]:
            vals: List[float] = []
            for pair in fields["Values"].split(";"):
                if ":" in pair:
                    try:
                        vals.append(float(pair.split(":", 1)[1]))
                    except ValueError:
                        pass
            if vals:
                avg_norm = sum(vals) / len(vals)
                return mn + avg_norm * (mx - mn)
        p_vals: List[float] = []
        for pk in ("P1", "P2", "P3", "P4"):
            if pk in fields:
                try:
                    p_vals.append(float(fields[pk]))
                except ValueError:
                    pass
        if p_vals:
            return sum(p_vals) / len(p_vals)
    return default


def parse_xlights_palette(raw: str) -> TimelinePalette:
    """Convert an xLights `<ColorPalette>` string into a TetraManager `TimelinePalette`."""
    kv = parse_xlights_kv_string(raw)
    colors: List[str] = []
    active: List[int] = []
    default_cols = [
        "#ff2e55", "#ff9500", "#ffe600", "#22e584",
        "#00d4ff", "#6e56ff", "#ff4dff", "#ffffff",
    ]
    for i in range(1, 9):
        raw_col = kv.get(f"C_BUTTON_Palette{i}", "")
        m = _HEX_COLOR_RE.search(raw_col)
        hex_c = m.group(0).lower() if m else default_cols[i - 1]
        colors.append(hex_c)
        chk = kv.get(f"C_CHECKBOX_Palette{i}", "0").strip().lower()
        if chk in ("1", "true", "yes"):
            active.append(i - 1)
    if not active:
        active = [0]

    bri_raw = parse_xlights_numeric(kv.get("C_SLIDER_Brightness"), 100.0)
    bri = max(0.0, min(2.0, (bri_raw if bri_raw is not None else 100.0) / 100.0))

    con_raw = parse_xlights_numeric(kv.get("C_SLIDER_Contrast"), 0.0)
    con = max(-1.0, min(1.0, (con_raw if con_raw is not None else 0.0) / 100.0))

    hue_raw = parse_xlights_numeric(kv.get("C_SLIDER_Color_HueAdjust"), 0.0)
    hue_shift = max(-1.0, min(1.0, (hue_raw if hue_raw is not None else 0.0) / 100.0))

    sat_raw = parse_xlights_numeric(kv.get("C_SLIDER_Color_SaturationAdjust"), 0.0)
    sat = max(0.0, min(2.0, 1.0 + (sat_raw if sat_raw is not None else 0.0) / 100.0))

    sp_raw = parse_xlights_numeric(kv.get("C_SLIDER_SparkleFrequency"), 0.0)
    sparkle = max(0.0, min(1.0, (sp_raw if sp_raw is not None else 0.0) / 200.0))
    music_sp = kv.get("C_CHECKBOX_MusicSparkles", "0").strip().lower() in ("1", "true", "yes")

    return TimelinePalette(
        colors=colors,
        active=active,
        brightness=round(bri, 3),
        contrast=round(con, 3),
        hue_shift=round(hue_shift, 3),
        saturation=round(sat, 3),
        sparkle=round(sparkle, 3),
        music_sparkle=music_sp,
    )


_BLEND_MAP: Dict[str, str] = {
    "normal": "normal",
    "additive": "add",
    "screen": "screen",
    "max": "max",
    "1 is true unmask": "max",
    "2 is true unmask": "max",
    "min": "min",
    "average": "average",
    "1 reveals 2": "unmask",
    "2 reveals 1": "unmask",
    "1 is unmask": "unmask",
    "2 is unmask": "unmask",
    "1 is mask": "mask",
    "2 is mask": "mask",
    "subtractive": "difference",
    "difference": "difference",
    "shadow 1 on 2": "multiply",
    "shadow 2 on 1": "multiply",
    "multiply": "multiply",
    "layered": "override",
    "effect 1": "override",
    "effect 2": "override",
}

_BUFFER_MAP: Dict[str, str] = {
    "default": "default_1d",
    "single line": "default_1d",
    "per model default": "default_1d",
    "per model single line": "default_1d",
    "per preview": "per_preview_3d",
    "per model per preview": "per_preview_3d",
    "overlay - scaled": "per_preview_3d",
    "overlay - centered": "per_preview_3d",
    "horizontal stack": "proj_xy",
    "horizontal stack - scaled": "proj_xy",
    "vertical stack": "proj_xz",
    "vertical stack - scaled": "proj_xz",
    "as pixel": "radial_3d",
    "per model as pixel": "radial_3d",
}

_TRANSITION_MAP: Dict[str, str] = {
    "fade": "fade",
    "wipe": "wipe_lr",
    "slide bars": "wipe_lr",
    "slide checks": "wipe_rl",
    "from middle": "center_out",
    "circle explode": "center_out",
    "square explode": "center_out",
    "blinds": "center_out",
    "dissolve": "dissolve",
    "shattered": "dissolve",
    "clock": "clock_3d",
    "pinwheel": "clock_3d",
    "swirl": "clock_3d",
    "star": "clock_3d",
}


def parse_xlights_layer_settings(kv: Dict[str, str], blend_override: str = "") -> TimelineLayerSettings:
    """Convert xLights `T_*` and `B_*` keys into TetraManager `TimelineLayerSettings`."""
    lm = kv.get("T_CHOICE_LayerMethod", "Normal").strip().lower()
    blend = blend_override or _BLEND_MAP.get(lm, "normal")

    bs = kv.get("B_CHOICE_BufferStyle", "Default").strip().lower()
    buf_style = _BUFFER_MAP.get(bs, "default_1d")
    bt = kv.get("B_CHOICE_BufferTransform", "").strip().lower()
    if bt in ("flip horizontal", "flip vertical") and buf_style == "default_1d":
        buf_style = "reverse_1d"

    mix = parse_xlights_numeric(kv.get("T_SLIDER_EffectLayerMix"), 0.0) or 0.0
    opacity = max(0.05, min(1.0, 1.0 - (mix / 100.0))) if mix > 0 else 1.0

    fin_s = parse_xlights_numeric(kv.get("T_TEXTCTRL_Fadein"), 0.0) or 0.0
    fout_s = parse_xlights_numeric(kv.get("T_TEXTCTRL_Fadeout"), 0.0) or 0.0
    tin = _TRANSITION_MAP.get(kv.get("T_CHOICE_In_Transition_Type", "Fade").strip().lower(), "fade")
    tout = _TRANSITION_MAP.get(kv.get("T_CHOICE_Out_Transition_Type", "Fade").strip().lower(), "fade")

    blur_raw = parse_xlights_numeric(kv.get("T_SLIDER_Blur"), 1.0) or 1.0
    blur = max(0.0, min(1.0, (blur_raw - 1.0) / 14.0)) if blur_raw > 1.0 else 0.0

    return TimelineLayerSettings(
        blend_mode=blend,  # type: ignore[arg-type]
        buffer_style=buf_style,  # type: ignore[arg-type]
        opacity=round(opacity, 3),
        transition_in=tin,  # type: ignore[arg-type]
        transition_out=tout,  # type: ignore[arg-type]
        fade_in_ms=round(max(0.0, min(60000.0, fin_s * 1000.0)), 2),
        fade_out_ms=round(max(0.0, min(60000.0, fout_s * 1000.0)), 2),
        easing="ease_in_out",
        blur=round(blur, 3),
        strobe_hz=0.0,
    )


def apply_effect_rule(
    rule: XlightsEffectRule,
    kv: Dict[str, str],
) -> Tuple[str, Dict[str, Any], TimelineLayerSettings]:
    """Translate one xLights EffectDB dictionary via an `XlightsEffectRule`."""
    target_eff = rule.target_effect if rule.target_effect in _VALID_EFFECT_IDS else "color_wash"
    params: Dict[str, Any] = dict(_EFFECT_DEFAULTS.get(target_eff, {}))
    params.update(dict(rule.default_params or {}))

    for pm in rule.param_mappings:
        if pm.source_key not in kv:
            # Also check matching ValueCurve key if plain slider key wasn't set
            vc_key = pm.source_key.replace("_SLIDER_", "_VALUECURVE_").replace("_TEXTCTRL_", "_VALUECURVE_")
            if vc_key not in kv:
                continue
            raw_val = kv[vc_key]
        else:
            raw_val = kv[pm.source_key]

        if pm.transform == "bool":
            low = str(raw_val).strip().lower()
            num = parse_xlights_numeric(raw_val)
            if low in ("1", "true", "yes"):
                params[pm.target_param] = True
            elif low in ("0", "false", "no"):
                params[pm.target_param] = False
            elif num is not None:
                params[pm.target_param] = num > 0.5
        elif pm.transform == "choice_map":
            low = str(raw_val).strip().lower()
            mapped = pm.choice_map.get(low) or pm.choice_map.get(str(raw_val).strip())
            if mapped is not None:
                if mapped == "true":
                    params[pm.target_param] = True
                elif mapped == "false":
                    params[pm.target_param] = False
                else:
                    params[pm.target_param] = mapped
        elif pm.transform in ("scale", "direct", "invert_scale"):
            num = parse_xlights_numeric(raw_val)
            if num is None:
                continue
            if pm.transform == "invert_scale":
                # Higher xLights step/duration -> lower rate/count
                val = pm.scale / max(1.0, num) + pm.offset
            elif pm.transform == "scale":
                val = num * pm.scale + pm.offset
            else:
                val = num + pm.offset
            if pm.min_val is not None:
                val = max(pm.min_val, val)
            if pm.max_val is not None:
                val = min(pm.max_val, val)
            params[pm.target_param] = round(val, 4)

    layer_settings = parse_xlights_layer_settings(kv, blend_override=rule.blend_mode_override)
    return target_eff, params, layer_settings


def resolve_rule_for_effect(
    xlights_effect_name: str,
    rules: List[XlightsEffectRule],
    per_import_overrides: Optional[Dict[str, str]] = None,
) -> XlightsEffectRule:
    """Resolve the winning mapping rule for an xLights effect name."""
    low = (xlights_effect_name or "").strip().lower()
    matched: Optional[XlightsEffectRule] = None
    wildcard: Optional[XlightsEffectRule] = None
    for r in rules:
        if not r.enabled:
            continue
        rk = r.xlights_effect.strip().lower()
        if rk == low:
            matched = r
            break
        if rk == "*":
            wildcard = r

    base_rule = matched or wildcard or XlightsEffectRule(
        xlights_effect="*", target_effect="color_wash", builtin=True
    )

    if per_import_overrides:
        ov = per_import_overrides.get(xlights_effect_name) or per_import_overrides.get(low)
        if ov and ov in _VALID_EFFECT_IDS and ov != base_rule.target_effect:
            # User explicitly overrode target effect for this import -> use clean target defaults
            return XlightsEffectRule(
                xlights_effect=xlights_effect_name,
                target_effect=ov,
                notes=f"Custom import override -> {ov}",
            )
    return base_rule


# ----------------------------------------------------------------------
# xLights Models Parser (`xlights_rgbeffects.xml` & `.xmodel`)
# ----------------------------------------------------------------------
def _channels_per_node_from_string_type(st: str) -> int:
    s = (st or "").lower()
    if "5 channel" in s or "rgbww" in s or "rgbcct" in s:
        return 5
    if "4 channel" in s or "rgbw" in s:
        return 4
    if "single color" in s or "node single" in s:
        return 1
    return 3


def _estimate_model_node_count(elem: ET.Element, display_as: str) -> int:
    da = (display_as or "").lower()
    p1 = max(1, int(round(float(elem.attrib.get("parm1") or 1))))
    p2 = max(1, int(round(float(elem.attrib.get("parm2") or 1))))
    p3 = max(1, int(round(float(elem.attrib.get("parm3") or 1))))

    if "custom" in da or elem.tag.lower() == "custommodel":
        cm = elem.attrib.get("CustomModel") or ""
        nums = [int(tok) for tok in re.findall(r"\b\d+\b", cm) if int(tok) > 0]
        if nums:
            return max(nums)
        return max(1, p1 * p2)
    if "cube" in da:
        return max(1, p1 * p2 * p3)
    if "single line" in da or "poly line" in da:
        # In xLights Single Line: parm1 = # Strings, parm2 = Nodes/String
        return max(1, p1 * p2)
    if "arches" in da or "candy" in da or "tree" in da or "matrix" in da or "icicle" in da or "spinner" in da:
        return max(1, p1 * p2)
    if "star" in da or "circle" in da or "wreath" in da or "window" in da or "sphere" in da:
        return max(1, p1 * p2)
    return max(1, p1 * p2)


def _parse_submodels(model_elem: ET.Element, total_nodes: int) -> List[XlightsSubModelDef]:
    subs: List[XlightsSubModelDef] = []
    for sub in model_elem.findall("subModel"):
        sname = (sub.attrib.get("name") or "").strip()
        if not sname:
            continue
        raw_parts: List[str] = []
        min_idx: Optional[int] = None
        max_idx: Optional[int] = None
        for k, v in sorted(sub.attrib.items()):
            if k.lower().startswith("line") and v.strip():
                raw_parts.append(v.strip())
                for tok in re.split(r"[,;\s]+", v.strip()):
                    if "-" in tok:
                        a_s, b_s = tok.split("-", 1)
                        try:
                            a_i, b_i = int(a_s), int(b_s)
                            lo, hi = min(a_i, b_i), max(a_i, b_i)
                            min_idx = lo if min_idx is None else min(min_idx, lo)
                            max_idx = hi if max_idx is None else max(max_idx, hi)
                        except ValueError:
                            pass
                    else:
                        try:
                            n_i = int(tok)
                            min_idx = n_i if min_idx is None else min(min_idx, n_i)
                            max_idx = n_i if max_idx is None else max(max_idx, n_i)
                        except ValueError:
                            pass
        if min_idx is not None and max_idx is not None and max_idx >= 1:
            start_0 = max(0, min(total_nodes - 1, min_idx - 1))
            stop_0 = max(start_0 + 1, min(total_nodes, max_idx))
            subs.append(
                XlightsSubModelDef(
                    name=sname,
                    start_led=start_0,
                    stop_led=stop_0,
                    ranges_raw=",".join(raw_parts),
                )
            )
    return subs


def _generate_raw_model_points(elem: ET.Element, display_as: str, node_count: int) -> List[List[float]]:
    """Generate approximate raw 3D coordinates for every LED of an xLights model."""
    da = (display_as or "").lower()
    wx = float(elem.attrib.get("WorldPosX") or 0.0)
    wy = float(elem.attrib.get("WorldPosY") or 0.0)
    wz = float(elem.attrib.get("WorldPosZ") or 0.0)
    sx = float(elem.attrib.get("ScaleX") or 1.0)
    sy = float(elem.attrib.get("ScaleY") or 1.0)
    sz = float(elem.attrib.get("ScaleZ") or 1.0)

    # Single Line explicit endpoints (X1/Y1/Z1 -> X2/Y2/Z2)
    if "X1" in elem.attrib and "X2" in elem.attrib:
        try:
            x1 = float(elem.attrib.get("X1", 0.0))
            y1 = float(elem.attrib.get("Y1", 0.0))
            z1 = float(elem.attrib.get("Z1", 0.0))
            x2 = float(elem.attrib.get("X2", 100.0))
            y2 = float(elem.attrib.get("Y2", 0.0))
            z2 = float(elem.attrib.get("Z2", 0.0))
            pts = []
            for i in range(node_count):
                f = i / max(1, node_count - 1) if node_count > 1 else 0.5
                pts.append([x1 + (x2 - x1) * f, y1 + (y2 - y1) * f, z1 + (z2 - z1) * f])
            return pts
        except ValueError:
            pass

    # Poly Line explicit PointData ("x1,y1,z1,x2,y2,z2,...")
    if "PointData" in elem.attrib and elem.attrib["PointData"].strip():
        nums = [float(t) for t in elem.attrib["PointData"].split(",") if t.strip()]
        if len(nums) >= 6:
            verts = [(nums[i], nums[i + 1], nums[i + 2] if i + 2 < len(nums) else 0.0) for i in range(0, len(nums) - 2, 3)]
            if len(verts) >= 2:
                pts = []
                for i in range(node_count):
                    pos = (i / max(1, node_count - 1)) * (len(verts) - 1) if node_count > 1 else 0.0
                    s_i = min(len(verts) - 2, int(pos))
                    frac = pos - s_i
                    a, b = verts[s_i], verts[s_i + 1]
                    pts.append([
                        wx + a[0] + (b[0] - a[0]) * frac,
                        wy + a[1] + (b[1] - a[1]) * frac,
                        wz + a[2] + (b[2] - a[2]) * frac,
                    ])
                return pts

    # Tree 360 / 180 cone layout
    if "tree" in da:
        p1 = max(1, int(round(float(elem.attrib.get("parm1") or 8))))
        p2 = max(1, int(round(float(elem.attrib.get("parm2") or max(1, node_count // p1)))))
        span_rad = math.pi if "180" in da else math.tau
        rad_bot = 40.0 * max(0.2, abs(sx))
        height = 100.0 * max(0.2, abs(sy))
        pts = []
        for i in range(node_count):
            strand = i // p2
            step = i % p2
            h_f = step / max(1, p2 - 1) if p2 > 1 else 0.5
            r = rad_bot * (1.0 - 0.85 * h_f)
            ang = (strand / max(1, p1)) * span_rad
            pts.append([wx + r * math.cos(ang), wy + (h_f - 0.5) * height, wz + r * math.sin(ang)])
        return pts

    # Arches parabolic curve
    if "arch" in da:
        w = 100.0 * max(0.2, abs(sx))
        h = 50.0 * max(0.2, abs(sy))
        pts = []
        for i in range(node_count):
            f = i / max(1, node_count - 1) if node_count > 1 else 0.5
            ang = f * math.pi
            pts.append([wx + (f - 0.5) * w, wy + math.sin(ang) * h, wz])
        return pts

    # Circle / Star / Wreath ring
    if any(k in da for k in ("circle", "star", "wreath", "spinner")):
        r = 50.0 * max(0.2, abs(sx))
        pts = []
        for i in range(node_count):
            ang = (i / max(1, node_count)) * math.tau
            pts.append([wx + r * math.cos(ang), wy + r * math.sin(ang), wz])
        return pts

    # Matrix grid
    if "matrix" in da:
        p1 = max(1, int(round(float(elem.attrib.get("parm1") or 8))))
        p2 = max(1, int(round(float(elem.attrib.get("parm2") or max(1, node_count // p1)))))
        w = 100.0 * max(0.2, abs(sx))
        h = 60.0 * max(0.2, abs(sy))
        pts = []
        for i in range(node_count):
            row = i // p2
            col = i % p2
            xf = (col / max(1, p2 - 1)) - 0.5 if p2 > 1 else 0.0
            yf = (row / max(1, p1 - 1)) - 0.5 if p1 > 1 else 0.0
            pts.append([wx + xf * w, wy + yf * h, wz])
        return pts

    # Default line centered on WorldPos
    span = max(20.0, float(node_count) * 1.5) * max(0.2, abs(sx))
    if node_count == 1:
        return [[wx, wy, wz]]
    return [
        [wx + ((i / (node_count - 1)) - 0.5) * span, wy, wz]
        for i in range(node_count)
    ]


def _normalize_models_3d(models: List[XlightsImportedModel]) -> None:
    """Normalize raw xLights world points across all parsed models into [-0.90, 0.90]."""
    all_pts = [pt for m in models for pt in m.points_3d]
    if not all_pts:
        return
    xs = [p[0] for p in all_pts]
    ys = [p[1] for p in all_pts]
    zs = [p[2] for p in all_pts]
    cx = 0.5 * (min(xs) + max(xs))
    cy = 0.5 * (min(ys) + max(ys))
    cz = 0.5 * (min(zs) + max(zs))
    span = max(max(xs) - min(xs), max(ys) - min(ys), max(zs) - min(zs), 1e-4)
    scale = 1.80 / span
    for m in models:
        m.points_3d = [
            [
                round((p[0] - cx) * scale, 4),
                round((p[1] - cy) * scale, 4),
                round((p[2] - cz) * scale, 4),
            ]
            for p in m.points_3d
        ]


def _resolve_start_channels(models: List[XlightsImportedModel]) -> None:
    """Resolve plain, controller-relative, and chained `>PrevModel:1` StartChannel strings."""
    by_name = {m.name.lower(): m for m in models}
    # Pass 1: plain numeric or !Ctrl:N / #U:N
    for m in models:
        raw = (m.start_channel_raw or "").strip()
        if raw.isdigit():
            m.start_channel = int(raw)
        elif raw.startswith("!") and ":" in raw:
            # Controller-relative StartChannel (`!ControllerName:offset`) cannot be resolved without
            # `cfg.controllers`; keep `start_channel = 0` so it never collapses to absolute channel 1.
            pass
        elif raw.startswith("#") and ":" in raw:
            parts = raw[1:].split(":")
            try:
                if len(parts) == 2:
                    m.start_channel = (int(parts[0]) - 1) * 510 + int(parts[1])
                elif len(parts) >= 3:
                    m.start_channel = (int(parts[1]) - 1) * 510 + int(parts[2])
            except ValueError:
                pass
    # Pass 2: resolve >ModelName:offset chains (up to 16 hops)
    for _ in range(16):
        progressed = False
        for m in models:
            if m.start_channel > 0:
                continue
            raw = (m.start_channel_raw or "").strip()
            if (raw.startswith(">") or raw.startswith("@")) and ":" in raw:
                ref_name, off_s = raw[1:].rsplit(":", 1)
                ref = by_name.get(ref_name.strip().lower())
                if ref is not None and ref.start_channel > 0:
                    try:
                        off = int(off_s)
                    except ValueError:
                        off = 1
                    if raw.startswith(">"):
                        m.start_channel = ref.start_channel + ref.node_count * ref.channels_per_node + (off - 1)
                    else:
                        m.start_channel = ref.start_channel + (off - 1)
                    progressed = True
        if not progressed:
            break


def parse_xlights_models_xml(xml_bytes: bytes) -> Tuple[List[XlightsImportedModel], List[XlightsImportedGroup]]:
    """Parse `xlights_rgbeffects.xml` OR a standalone `.xmodel` file."""
    if len(xml_bytes) > MAX_XML_BYTES:
        raise ValueError("xLights XML file exceeds 30 MB limit")
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as exc:
        raise ValueError(f"Invalid xLights model XML: {exc}") from exc

    models: List[XlightsImportedModel] = []
    groups: List[XlightsImportedGroup] = []

    model_elems: List[ET.Element] = []
    root_tag = root.tag.lower()
    if root_tag in ("model", "custommodel"):
        model_elems = [root]
    else:
        models_parent = root.find("models")
        if models_parent is not None:
            model_elems = list(models_parent.findall("model"))
        else:
            model_elems = list(root.findall(".//model"))

    for me in model_elems:
        name = (me.attrib.get("name") or "").strip()
        if not name:
            continue
        display_as = (me.attrib.get("DisplayAs") or ("Custom" if me.tag.lower() == "custommodel" else "Single Line")).strip()
        string_type = (me.attrib.get("StringType") or "RGB Nodes").strip()
        ch_per_node = _channels_per_node_from_string_type(string_type)
        node_count = _estimate_model_node_count(me, display_as)
        sc_raw = (me.attrib.get("StartChannel") or "").strip()
        layout_grp = (me.attrib.get("LayoutGroup") or "Default").strip()
        subs = _parse_submodels(me, node_count)
        wx = float(me.attrib.get("WorldPosX") or 0.0)
        wy = float(me.attrib.get("WorldPosY") or 0.0)
        wz = float(me.attrib.get("WorldPosZ") or 0.0)
        pts = _generate_raw_model_points(me, display_as, node_count)

        models.append(
            XlightsImportedModel(
                name=name,
                display_as=display_as,
                string_type=string_type,
                node_count=node_count,
                channels_per_node=ch_per_node,
                start_channel=0,
                start_channel_raw=sc_raw,
                layout_group=layout_grp,
                submodels=subs,
                world_pos=[wx, wy, wz],
                points_3d=pts,
            )
        )

    _resolve_start_channels(models)
    _normalize_models_3d(models)

    groups_parent = root.find("modelGroups")
    if groups_parent is not None:
        for ge in groups_parent.findall("modelGroup"):
            gname = (ge.attrib.get("name") or "").strip()
            if not gname:
                continue
            members = [m.strip() for m in (ge.attrib.get("models") or "").split(",") if m.strip()]
            groups.append(XlightsImportedGroup(name=gname, models=members))

    return models, groups


# ----------------------------------------------------------------------
# xLights Sequence Parser (`.xsq` / `.xml` / `.zip` / `.xsqz`)
# ----------------------------------------------------------------------
def parse_xlights_sequence_xml(xml_bytes: bytes, fallback_name: str = "Imported xLights Sequence") -> Dict[str, Any]:
    """Parse an xLights `.xsq` / `.xml` sequence into an intermediate structured dictionary."""
    if len(xml_bytes) > MAX_XML_BYTES:
        raise ValueError("xLights .xsq sequence exceeds 30 MB limit")
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as exc:
        raise ValueError(f"Invalid xLights .xsq XML: {exc}") from exc

    if root.tag.lower() not in ("xsequence", "sequence"):
        raise ValueError(f"Expected <xsequence> root tag, found <{root.tag}>")

    head = root.find("head")
    def _head_txt(tag: str, default: str = "") -> str:
        if head is None:
            return default
        el = head.find(tag)
        return (el.text or "").strip() if el is not None and el.text else default

    dur_sec = float(parse_xlights_numeric(_head_txt("sequenceDuration", "60"), 60.0) or 60.0)
    timing_raw = _head_txt("sequenceTiming", "25 ms")
    tm_m = re.search(r"(\d+(?:\.\d+)?)", timing_raw)
    step_ms = float(tm_m.group(1)) if tm_m else 25.0
    fps = max(10, min(250, int(round(1000.0 / max(4.0, step_ms)))))
    media_raw = _head_txt("mediaFile", "")
    media_basename = os.path.basename(media_raw.replace("\\", "/")) if media_raw else ""
    song_name = _head_txt("song", "")
    artist = _head_txt("artist", "")
    author = _head_txt("author", "")
    comment = _head_txt("comment", "")

    # 1. ColorPalettes (indexed 0..K-1)
    palettes: List[TimelinePalette] = []
    cp_parent = root.find("ColorPalettes")
    if cp_parent is not None:
        for cp in cp_parent.findall("ColorPalette"):
            palettes.append(parse_xlights_palette(cp.text or ""))

    # 2. EffectDB (indexed 0..M-1)
    effect_db: List[Dict[str, str]] = []
    edb_parent = root.find("EffectDB")
    if edb_parent is not None:
        for ef in edb_parent.findall("Effect"):
            effect_db.append(parse_xlights_kv_string(ef.text or ""))

    # 3. ElementEffects (timing tracks + model & submodel tracks)
    timing_tracks: List[Dict[str, Any]] = []
    model_tracks: List[Dict[str, Any]] = []
    effect_counts: Dict[str, int] = {}
    max_end_ms = dur_sec * 1000.0

    ee_parent = root.find("ElementEffects")
    if ee_parent is not None:
        for elem in ee_parent.findall("Element"):
            etype = (elem.attrib.get("type") or "").strip().lower()
            ename = (elem.attrib.get("name") or "").strip()
            if not ename:
                continue

            if etype == "timing":
                marks: List[Dict[str, Any]] = []
                for layer_idx, layer_el in enumerate(elem.findall("EffectLayer")):
                    for ef in layer_el.findall("Effect"):
                        st = parse_xlights_numeric(ef.attrib.get("startTime"), 0.0) or 0.0
                        en = parse_xlights_numeric(ef.attrib.get("endTime"), st) or st
                        lbl = (ef.attrib.get("label") or "").strip()
                        marks.append({"start_ms": st, "end_ms": en, "label": lbl, "layer": layer_idx})
                timing_tracks.append({"name": ename, "count": len(marks), "marks": marks})
                continue

            if etype == "model":
                layers_out: List[List[Dict[str, Any]]] = []
                for layer_el in elem.findall("EffectLayer"):
                    layer_clips: List[Dict[str, Any]] = []
                    for ef in layer_el.findall("Effect"):
                        fx_name = (ef.attrib.get("name") or "").strip()
                        if not fx_name:
                            continue
                        st = parse_xlights_numeric(ef.attrib.get("startTime"), 0.0) or 0.0
                        en = parse_xlights_numeric(ef.attrib.get("endTime"), 0.0) or 0.0
                        if en <= st:
                            continue
                        if en > max_end_ms:
                            max_end_ms = en
                        ref_s = ef.attrib.get("ref")
                        ref_i = int(ref_s) if (ref_s is not None and ref_s.lstrip("-").isdigit()) else -1
                        pal_s = ef.attrib.get("palette")
                        pal_i = int(pal_s) if (pal_s is not None and pal_s.lstrip("-").isdigit()) else -1
                        effect_counts[fx_name] = effect_counts.get(fx_name, 0) + 1
                        layer_clips.append({
                            "xlights_effect": fx_name,
                            "start_ms": st,
                            "end_ms": en,
                            "ref": ref_i,
                            "palette_idx": pal_i,
                            "label": (ef.attrib.get("label") or "").strip(),
                        })
                    if layer_clips:
                        layers_out.append(layer_clips)

                if layers_out:
                    model_tracks.append({
                        "model_name": ename,
                        "is_submodel": False,
                        "parent_model": ename,
                        "submodel_name": "",
                        "layers": layers_out,
                        "clip_count": sum(len(x) for x in layers_out),
                    })

                # SubModelEffectLayer tracks (e.g. Tree/Star, Strip/Left)
                sub_layers_grouped: Dict[str, List[List[Dict[str, Any]]]] = {}
                for sub_el in elem.findall("SubModelEffectLayer"):
                    sub_name = (sub_el.attrib.get("name") or "").strip()
                    if not sub_name:
                        continue
                    s_clips: List[Dict[str, Any]] = []
                    for ef in sub_el.findall("Effect"):
                        fx_name = (ef.attrib.get("name") or "").strip()
                        if not fx_name:
                            continue
                        st = parse_xlights_numeric(ef.attrib.get("startTime"), 0.0) or 0.0
                        en = parse_xlights_numeric(ef.attrib.get("endTime"), 0.0) or 0.0
                        if en <= st:
                            continue
                        if en > max_end_ms:
                            max_end_ms = en
                        ref_s = ef.attrib.get("ref")
                        ref_i = int(ref_s) if (ref_s is not None and ref_s.lstrip("-").isdigit()) else -1
                        pal_s = ef.attrib.get("palette")
                        pal_i = int(pal_s) if (pal_s is not None and pal_s.lstrip("-").isdigit()) else -1
                        effect_counts[fx_name] = effect_counts.get(fx_name, 0) + 1
                        s_clips.append({
                            "xlights_effect": fx_name,
                            "start_ms": st,
                            "end_ms": en,
                            "ref": ref_i,
                            "palette_idx": pal_i,
                            "label": (ef.attrib.get("label") or "").strip(),
                        })
                    if s_clips:
                        sub_layers_grouped.setdefault(sub_name, []).append(s_clips)

                for sub_name, sub_lyrs in sub_layers_grouped.items():
                    model_tracks.append({
                        "model_name": f"{ename}/{sub_name}",
                        "is_submodel": True,
                        "parent_model": ename,
                        "submodel_name": sub_name,
                        "layers": sub_lyrs,
                        "clip_count": sum(len(x) for x in sub_lyrs),
                    })

    clean_name = song_name or os.path.splitext(fallback_name)[0] or "Imported xLights Sequence"
    notes_parts = []
    if artist:
        notes_parts.append(f"Artist: {artist}")
    if author:
        notes_parts.append(f"Author: {author}")
    if comment:
        notes_parts.append(comment)
    notes_parts.append(f"Imported from xLights ({timing_raw}, {sum(effect_counts.values())} effects)")

    return {
        "name": clean_name,
        "duration_ms": round(max(1000.0, max_end_ms), 2),
        "fps": fps,
        "timing_raw": timing_raw,
        "media_basename": media_basename,
        "notes": " · ".join(notes_parts),
        "palettes": palettes,
        "effect_db": effect_db,
        "timing_tracks": timing_tracks,
        "model_tracks": model_tracks,
        "effect_counts": effect_counts,
    }


def unpack_xlights_upload(
    filename: str,
    raw_bytes: bytes,
) -> Dict[str, Any]:
    """Unpack a single `.xsq`/`.xml`/`.xmodel` OR a `.zip`/`.xsqz` xLights bundle."""
    ext = os.path.splitext((filename or "").lower())[1]
    out: Dict[str, Any] = {
        "xsq_name": "",
        "xsq_bytes": None,
        "rgbeffects_bytes": None,
        "xmodels": [],       # list of (name, bytes)
        "media_entries": [], # list of (basename, bytes)
    }
    if ext in (".zip", ".xsqz"):
        if len(raw_bytes) > MAX_ZIP_BYTES:
            raise ValueError("xLights archive exceeds 90 MB limit")
        try:
            zf = zipfile.ZipFile(io.BytesIO(raw_bytes))
        except zipfile.BadZipFile as exc:
            raise ValueError(f"Invalid xLights .zip/.xsqz archive: {exc}") from exc
        with zf:
            for info in zf.infolist():
                if info.is_dir() or info.file_size <= 0:
                    continue
                base = os.path.basename(info.filename.replace("\\", "/"))
                if not base or base.startswith(".") or "__MACOSX" in info.filename:
                    continue
                low = base.lower()
                if low.endswith(".xsq") and out["xsq_bytes"] is None:
                    out["xsq_name"] = base
                    out["xsq_bytes"] = zf.read(info)
                elif low == "xlights_rgbeffects.xml" or ("rgbeffects" in low and low.endswith(".xml")):
                    out["rgbeffects_bytes"] = zf.read(info)
                elif low.endswith(".xmodel"):
                    out["xmodels"].append((base, zf.read(info)))
                elif low.endswith((".mp3", ".wav", ".ogg", ".flac", ".m4a", ".mp4", ".mkv", ".mov", ".webm")):
                    if info.file_size <= 60 * 1024 * 1024:
                        out["media_entries"].append((base, zf.read(info)))
                elif low.endswith(".xml") and out["xsq_bytes"] is None and "networks" not in low:
                    data = zf.read(info)
                    if b"<xsequence" in data[:4096].lower():
                        out["xsq_name"] = base
                        out["xsq_bytes"] = data
                    elif b"<xrgb" in data[:4096].lower() and out["rgbeffects_bytes"] is None:
                        out["rgbeffects_bytes"] = data
        return out

    if ext == ".xmodel":
        out["xmodels"].append((os.path.basename(filename), raw_bytes))
        return out

    # Auto-detect .xsq vs xlights_rgbeffects.xml
    head_snip = raw_bytes[:4096].lower()
    if b"<xrgb" in head_snip or b"<custommodel" in head_snip or (b"<models>" in head_snip and b"<xsequence" not in head_snip):
        out["rgbeffects_bytes"] = raw_bytes
    else:
        out["xsq_name"] = os.path.basename(filename)
        out["xsq_bytes"] = raw_bytes
    return out


# ----------------------------------------------------------------------
# Smart Multi-Tier Model Auto-Matcher (xLights -> TetraManager Room)
# ----------------------------------------------------------------------
def _norm_name(s: str) -> str:
    s = (s or "").strip().lower()
    s = re.sub(r"^(tetranode[-_ ]*|hue\s*[·:-]\s*|group\s*[·:-]\s*)", "", s)
    return re.sub(r"[^a-z0-9]+", "", s)


def _name_tokens(s: str) -> set[str]:
    s = re.sub(r"^(tetranode[-_ ]*|hue\s*[·:-]\s*|group\s*[·:-]\s*)", "", (s or "").strip().lower())
    return {t for t in re.split(r"[^a-z0-9]+", s) if t}


_ALL_LIGHT_SYNONYMS = {
    "all", "alllights", "wholehouse", "wholeroom", "everything",
    "allpixels", "allmodels", "house", "room", "master",
}


def _resolve_controller_relative_channel(raw: str, cfg: AppConfig) -> Optional[int]:
    """Resolve `!ControllerName:offset` against a unique controller in `cfg`, or return None."""
    text = (raw or "").strip()
    if not text.startswith("!") or ":" not in text:
        return None
    ctrl_ref, tail = text[1:].rsplit(":", 1)
    if not tail.isdigit():
        return None
    offset = int(tail)
    if offset <= 0:
        return None
    ref_low = ctrl_ref.strip().lower()
    if not ref_low:
        return None
    exact = [c for c in cfg.controllers if c.name.strip().lower() == ref_low or c.id.strip().lower() == ref_low]
    if len(exact) == 1:
        return max(1, int(exact[0].fseq_start_channel)) + offset - 1
    if len(exact) > 1:
        return None
    ref_norm = _norm_name(ctrl_ref)
    if ref_norm:
        norm_matches = [c for c in cfg.controllers if _norm_name(c.name) == ref_norm or _norm_name(c.id) == ref_norm]
        if len(norm_matches) == 1:
            return max(1, int(norm_matches[0].fseq_start_channel)) + offset - 1
    return None


def auto_match_target_id(
    model_name: str,
    cfg: AppConfig,
    layout_targets: Dict[str, Any],
    registry: Optional[XlightsModelRegistry] = None,
    start_channel: int = 0,
    start_channel_raw: str = "",
) -> Tuple[str, str]:
    """Match an xLights model/group name to a TetraManager target_id -> (target_id, reason)."""
    raw_low = (model_name or "").strip().lower()
    norm = _norm_name(model_name)

    if norm in _ALL_LIGHT_SYNONYMS:
        return ("all", "master")

    # 1. Previously saved mapping in XlightsModelRegistry
    if registry is not None:
        for rm in registry.models:
            if rm.name.lower() == raw_low and rm.mapped_target_id and rm.mapped_target_id in layout_targets:
                return (rm.mapped_target_id, "registry")
        for rg in registry.groups:
            if rg.name.lower() == raw_low and rg.mapped_group_id:
                gid = rg.mapped_group_id if rg.mapped_group_id.startswith("group:") else f"group:{rg.mapped_group_id}"
                if gid in layout_targets:
                    return (gid, "registry")

    # 2. Exact & normalized name match against RoomLayout targets
    for tid, sl in layout_targets.items():
        if tid == "all":
            continue
        if sl.name.strip().lower() == raw_low:
            return (tid, "exact_name")

    for tid, sl in layout_targets.items():
        if tid == "all":
            continue
        if _norm_name(sl.name) == norm and norm:
            return (tid, "normalized_name")

    # 3. Submodel "Parent/Sub" -> try matching Sub directly against zones
    if "/" in model_name:
        sub_part = model_name.split("/", 1)[1].strip()
        sub_norm = _norm_name(sub_part)
        for tid, sl in layout_targets.items():
            if sl.kind == "zone" and _norm_name(sl.name) == sub_norm and sub_norm:
                return (tid, "submodel_zone")

    # 4. Channel range match (if StartChannel provided from rgbeffects.xml / registry)
    eff_start_channel = start_channel
    if (start_channel_raw or "").strip().startswith("!"):
        resolved_rel = _resolve_controller_relative_channel(start_channel_raw, cfg)
        eff_start_channel = resolved_rel if resolved_rel is not None else 0
    if eff_start_channel > 0:
        for ctrl in cfg.controllers:
            for si, c_ch, _ in ctrl.strip_fseq_ranges():
                if c_ch == eff_start_channel and f"strip:{ctrl.id}:{si}" in layout_targets:
                    return (f"strip:{ctrl.id}:{si}", "start_channel")
        for pl in extract_show_layout_lights_from_config(cfg):
            if pl.fseq_start_channel == eff_start_channel and pl.id in layout_targets:
                return (pl.id, "start_channel")

    # 5. Token Jaccard similarity (>= 0.65)
    toks = _name_tokens(model_name)
    if toks:
        best_tid = ""
        best_score = 0.0
        for tid, sl in layout_targets.items():
            if tid == "all":
                continue
            stoks = _name_tokens(sl.name)
            if not stoks:
                continue
            inter = len(toks & stoks)
            union = len(toks | stoks)
            score = inter / max(1, union)
            if score > best_score:
                best_score = score
                best_tid = tid
        if best_score >= 0.65 and best_tid:
            return (best_tid, "fuzzy_name")

    return ("", "unmatched")


def match_media_filename(xsq_media_basename: str, media_dir: str) -> str:
    """Auto-match an xLights media filename against files already in TetraManager `data/media/`."""
    if not xsq_media_basename or not os.path.isdir(media_dir):
        return ""
    existing = [f for f in os.listdir(media_dir) if os.path.isfile(os.path.join(media_dir, f))]
    target_low = xsq_media_basename.lower()
    target_stem = _norm_name(os.path.splitext(xsq_media_basename)[0])
    for fn in existing:
        if fn.lower() == target_low:
            return fn
    for fn in existing:
        if _norm_name(os.path.splitext(fn)[0]) == target_stem and target_stem:
            return fn
    return ""


# ----------------------------------------------------------------------
# Preview & Execute Workflows (Models & Sequences)
# ----------------------------------------------------------------------
def preview_models_import(
    models: List[XlightsImportedModel],
    groups: List[XlightsImportedGroup],
    cfg: AppConfig,
    layout_targets: Dict[str, Any],
    registry: XlightsModelRegistry,
) -> Dict[str, Any]:
    """Build an interactive preview table for importing xLights models & groups."""
    matched_models: Dict[str, str] = {}
    models_out: List[Dict[str, Any]] = []
    for m in models:
        tid, reason = auto_match_target_id(
            m.name, cfg, layout_targets, registry,
            start_channel=m.start_channel, start_channel_raw=m.start_channel_raw,
        )
        if tid:
            matched_models[m.name.lower()] = tid
        models_out.append({
            **m.model_dump(),
            "suggested_target_id": tid,
            "match_reason": reason,
        })

    groups_out: List[Dict[str, Any]] = []
    for g in groups:
        existing_tid, reason = auto_match_target_id(g.name, cfg, layout_targets, registry)
        resolved_members = [
            matched_models[mn.lower()]
            for mn in g.models
            if mn.lower() in matched_models and matched_models[mn.lower()] != "all"
        ]
        groups_out.append({
            **g.model_dump(),
            "suggested_target_id": existing_tid,
            "match_reason": reason,
            "resolved_member_targets": list(dict.fromkeys(resolved_members)),
        })

    return {
        "model_count": len(models_out),
        "group_count": len(groups_out),
        "models": models_out,
        "groups": groups_out,
    }


def apply_models_import(
    models: List[XlightsImportedModel],
    groups: List[XlightsImportedGroup],
    model_mappings: Dict[str, str],
    create_groups: bool,
    import_submodels_as_zones: bool,
    import_3d_positions: bool,
    create_virtual_for_unmatched: bool,
    engine: Any,
    rules_store: XlightsRulesStore,
) -> Dict[str, Any]:
    """Commit imported xLights models, submodels, groups & optional 3D coords into TetraManager."""
    cfg = engine.get_config()
    layout = engine.room_layout.get_room_layout(cfg)
    registry = rules_store.get_registry()

    mapped_target_by_model: Dict[str, str] = {}
    created_virtual = 0
    created_zones = 0
    created_groups = 0
    updated_3d_models = 0

    # 1. Resolve target per model (and optionally create virtual controllers / submodel zones)
    for m in models:
        chosen = (model_mappings.get(m.name) or "").strip()
        if not chosen:
            chosen, _ = auto_match_target_id(
                m.name, cfg, layout.targets, registry,
                start_channel=m.start_channel, start_channel_raw=m.start_channel_raw,
            )

        if chosen == "create_virtual" or (not chosen and create_virtual_for_unmatched):
            cid = f"xlights_{re.sub(r'[^a-z0-9]+', '_', m.name.lower()).strip('_')[:20]}_{uuid.uuid4().hex[:4]}"
            sc = m.start_channel if m.start_channel > 0 else (layout.fseq_channel_count + 1)
            zones_list: List[StripZone] = []
            if import_submodels_as_zones and m.submodels:
                for sm in m.submodels:
                    zones_list.append(
                        StripZone(
                            name=sm.name,
                            start_led=max(0, sm.start_led),
                            stop_led=min(m.node_count, max(sm.start_led + 1, sm.stop_led)),
                        )
                    )
                    created_zones += 1
            strip_type = "fw1906" if m.channels_per_node >= 5 else ("sk6812_rgbw" if m.channels_per_node == 4 else "ws281x")
            new_ctrl = ControllerConfig(
                id=cid,
                name=m.name,
                ip="",
                enabled=True,
                fseq_start_channel=sc,
                strips=[
                    StripConfig(
                        pin=16,
                        name=m.name,
                        count=max(1, min(1500, m.node_count)),
                        strip_type=strip_type,
                        color_order="GRB",
                        zones=zones_list,
                    )
                ],
            )
            engine.upsert_controller(new_ctrl)
            chosen = f"strip:{cid}:0"
            created_virtual += 1
            cfg = engine.get_config()
            layout = engine.room_layout.get_room_layout(cfg)

        elif import_submodels_as_zones and chosen.startswith("strip:") and m.submodels:
            parts = chosen.split(":")
            if len(parts) == 3:
                cid, si = parts[1], int(parts[2])
                ctrl = next((c for c in cfg.controllers if c.id == cid), None)
                if ctrl is not None and 0 <= si < len(ctrl.strips):
                    strip = ctrl.strips[si]
                    existing_z = {z.name.lower() for z in strip.zones}
                    added = False
                    for sm in m.submodels:
                        if sm.name.lower() in existing_z:
                            continue
                        st_i = max(0, min(strip.count - 1, sm.start_led))
                        sp_i = max(st_i + 1, min(strip.count, sm.stop_led))
                        strip.zones.append(StripZone(name=sm.name, start_led=st_i, stop_led=sp_i))
                        existing_z.add(sm.name.lower())
                        created_zones += 1
                        added = True
                    if added:
                        engine.upsert_controller(ctrl)
                        cfg = engine.get_config()
                        layout = engine.room_layout.get_room_layout(cfg)

        if chosen == "skip":
            chosen = ""
        m.mapped_target_id = chosen
        if chosen:
            mapped_target_by_model[m.name.lower()] = chosen

    # 2. Import xLights <modelGroups> as TetraManager LightGroups (resolving nested groups cleanly)
    if create_groups and groups:
        group_def_by_name = {g.name.lower(): g for g in groups}

        def _expand_group_members(gname: str, visited: set[str]) -> List[str]:
            low = gname.lower()
            if low in visited:
                return []
            visited.add(low)
            gobj = group_def_by_name.get(low)
            if gobj is None:
                return []
            res: List[str] = []
            for mem in gobj.models:
                ml = mem.lower()
                if ml in mapped_target_by_model:
                    t = mapped_target_by_model[ml]
                    if t and t != "all" and not t.startswith("group:"):
                        res.append(t)
                elif ml in group_def_by_name:
                    res.extend(_expand_group_members(mem, visited))
            return list(dict.fromkeys(res))

        existing_groups = {g.name.lower(): g for g in cfg.groups}
        for g in groups:
            if _norm_name(g.name) in _ALL_LIGHT_SYNONYMS:
                g.mapped_group_id = "all"
                continue
            members = _expand_group_members(g.name, set())
            if not members:
                continue
            ex = existing_groups.get(g.name.lower())
            if ex is not None:
                merged_members = list(dict.fromkeys(list(ex.members) + members))
                saved_g = engine.upsert_group(ex.model_copy(update={"members": merged_members}))
            else:
                gid = f"xlg_{re.sub(r'[^a-z0-9]+', '_', g.name.lower()).strip('_')[:16]}_{uuid.uuid4().hex[:4]}"
                saved_g = engine.upsert_group(LightGroup(id=gid, name=g.name, members=members))
                created_groups += 1
            g.mapped_group_id = saved_g.id
        cfg = engine.get_config()

    # 3. Optionally write imported 3D model coordinates into SpatialMapConfig
    if import_3d_positions:
        smap = engine.room_layout.get_spatial_map()
        pts_map = dict(smap.points)
        for m in models:
            tid = m.mapped_target_id
            if not tid or not m.points_3d:
                continue
            if tid.startswith("strip:") or tid.startswith("hue:"):
                sl = layout.targets.get(tid)
                if sl is None or sl.indices.size <= 0:
                    continue
                target_cnt = int(sl.indices.size)
                src_pts = m.points_3d
                # Resample imported model points cleanly to exact target LED count
                resampled: List[SpatialPoint3D] = []
                for i in range(target_cnt):
                    pos = (i / max(1, target_cnt - 1)) * (len(src_pts) - 1) if target_cnt > 1 else 0.0
                    i0 = min(len(src_pts) - 1, int(pos))
                    i1 = min(len(src_pts) - 1, i0 + 1)
                    frac = pos - i0
                    p0, p1 = src_pts[i0], src_pts[i1]
                    resampled.append(
                        SpatialPoint3D(
                            x=round(p0[0] + (p1[0] - p0[0]) * frac, 4),
                            y=round(p0[1] + (p1[1] - p0[1]) * frac, 4),
                            z=round(p0[2] + (p1[2] - p0[2]) * frac, 4),
                            confidence=0.85,
                            interpolated=False,
                        )
                    )
                pts_map[tid] = resampled
                updated_3d_models += 1
        if updated_3d_models > 0:
            smap.points = pts_map
            smap.source = "manual" if smap.source == "default" else smap.source
            smap.mapped_leds = sum(len(v) for v in pts_map.values())
            smap.total_leds = layout.total_leds
            engine.room_layout.save_spatial_map(smap)

    saved_reg = rules_store.upsert_registry(models, groups)
    return {
        "ok": True,
        "models_imported": len(models),
        "groups_created": created_groups,
        "zones_created": created_zones,
        "virtual_controllers_created": created_virtual,
        "spatial_3d_models_updated": updated_3d_models,
        "registry": saved_reg.model_dump(),
    }


def preview_sequence_import(
    parsed_xsq: Dict[str, Any],
    cfg: AppConfig,
    layout_targets: Dict[str, Any],
    rules_store: XlightsRulesStore,
    media_dir: str,
    bundled_models: Optional[List[XlightsImportedModel]] = None,
    bundled_groups: Optional[List[XlightsImportedGroup]] = None,
) -> Dict[str, Any]:
    """Produce a rich interactive preview before committing an xLights `.xsq` import."""
    rules_cfg = rules_store.get_rules_config()
    registry = rules_store.get_registry()

    # Build lookup of model start channels from bundled rgbeffects OR saved registry
    sc_by_name: Dict[str, int] = {m.name.lower(): m.start_channel for m in registry.models if m.start_channel > 0}
    if bundled_models:
        for m in bundled_models:
            if m.start_channel > 0:
                sc_by_name[m.name.lower()] = m.start_channel

    effects_summary: List[Dict[str, Any]] = []
    for fx_name, count in sorted(parsed_xsq["effect_counts"].items(), key=lambda kv: (-kv[1], kv[0].lower())):
        rule = resolve_rule_for_effect(fx_name, rules_cfg.rules)
        is_exact = rule.xlights_effect.strip().lower() == fx_name.strip().lower()
        effects_summary.append({
            "xlights_effect": fx_name,
            "clip_count": count,
            "target_effect": rule.target_effect,
            "target_name": "Skip" if rule.target_effect == "skip" else _EFFECT_NAMES.get(rule.target_effect, rule.target_effect),
            "rule_matched": rule.xlights_effect,
            "is_wildcard": not is_exact,
            "notes": rule.notes,
        })

    models_summary: List[Dict[str, Any]] = []
    for mt in parsed_xsq["model_tracks"]:
        mname = mt["model_name"]
        tid, reason = auto_match_target_id(
            mname, cfg, layout_targets, registry, start_channel=sc_by_name.get(mname.lower(), 0)
        )
        models_summary.append({
            "model_name": mname,
            "is_submodel": mt["is_submodel"],
            "layer_count": len(mt["layers"]),
            "clip_count": mt["clip_count"],
            "suggested_target_id": tid,
            "match_reason": reason,
        })

    matched_media = match_media_filename(parsed_xsq.get("media_basename", ""), media_dir)

    return {
        "name": parsed_xsq["name"],
        "duration_ms": parsed_xsq["duration_ms"],
        "fps": parsed_xsq["fps"],
        "timing_raw": parsed_xsq["timing_raw"],
        "media_basename": parsed_xsq["media_basename"],
        "matched_media_file": matched_media,
        "notes": parsed_xsq["notes"],
        "palette_count": len(parsed_xsq["palettes"]),
        "total_clips": sum(parsed_xsq["effect_counts"].values()),
        "effects": effects_summary,
        "model_tracks": models_summary,
        "timing_tracks": [
            {"name": tt["name"], "count": tt["count"]} for tt in parsed_xsq["timing_tracks"]
        ],
        "has_bundled_models": bool(bundled_models or bundled_groups),
        "bundled_models_count": len(bundled_models or []),
        "bundled_groups_count": len(bundled_groups or []),
    }


def build_sequence_project_from_xsq(
    parsed_xsq: Dict[str, Any],
    cfg: AppConfig,
    layout_targets: Dict[str, Any],
    rules_store: XlightsRulesStore,
    project_name: Optional[str] = None,
    target_fps: Optional[int] = None,
    media_file: Optional[str] = None,
    model_mappings: Optional[Dict[str, str]] = None,
    effect_overrides: Optional[Dict[str, str]] = None,
    import_timing_tracks: Optional[List[str]] = None,
    max_markers: int = 250,
) -> Tuple[SequenceProject, Dict[str, Any]]:
    """Translate a parsed `.xsq` into a complete, editable TetraManager `SequenceProject`."""
    rules_cfg = rules_store.get_rules_config()
    registry = rules_store.get_registry()
    mappings = model_mappings or {}

    palettes: List[TimelinePalette] = parsed_xsq["palettes"]
    effect_db: List[Dict[str, str]] = parsed_xsq["effect_db"]

    tracks_by_target: Dict[str, TimelineTrack] = {}
    tracks_order: List[TimelineTrack] = []
    clips: List[TimelineClip] = []

    stats = {
        "imported_clips": 0,
        "skipped_clips": 0,
        "skipped_tracks": 0,
        "imported_tracks": 0,
        "imported_markers": 0,
        "effect_breakdown": {},
    }

    color_idx = 0
    for mt in parsed_xsq["model_tracks"]:
        mname = mt["model_name"]
        chosen_tid = (mappings.get(mname) or "").strip()
        if not chosen_tid:
            chosen_tid, _ = auto_match_target_id(mname, cfg, layout_targets, registry)

        if not chosen_tid or chosen_tid == "skip" or chosen_tid not in layout_targets:
            stats["skipped_tracks"] += 1
            stats["skipped_clips"] += mt["clip_count"]
            continue

        sl = layout_targets[chosen_tid]
        # Reuse existing track if two xLights models map onto the same TetraManager target
        # (stacking layers cleanly so nothing overwrites!)
        if chosen_tid in tracks_by_target:
            trk = tracks_by_target[chosen_tid]
            layer_offset = trk.layers_count
        else:
            trk = TimelineTrack(
                id=f"trk_{uuid.uuid4().hex[:8]}",
                target_id=chosen_tid,
                target_kind=sl.kind,
                name=sl.name,
                color=_TRACK_PALETTE_COLORS[color_idx % len(_TRACK_PALETTE_COLORS)],
                layers_count=max(2, len(mt["layers"])),
            )
            tracks_by_target[chosen_tid] = trk
            tracks_order.append(trk)
            layer_offset = 0
            color_idx += 1

        max_layer_used = trk.layers_count - 1
        for l_idx, layer_clips in enumerate(mt["layers"]):
            dest_layer = min(15, layer_offset + l_idx)
            for item in layer_clips:
                fx_name = item["xlights_effect"]
                rule = resolve_rule_for_effect(fx_name, rules_cfg.rules, per_import_overrides=effect_overrides)
                if rule.target_effect == "skip":
                    stats["skipped_clips"] += 1
                    continue

                ref_i = item["ref"]
                kv = effect_db[ref_i] if (0 <= ref_i < len(effect_db)) else {}
                target_eff, params, layer_settings = apply_effect_rule(rule, kv)

                pal_i = item["palette_idx"]
                if 0 <= pal_i < len(palettes):
                    pal = palettes[pal_i].model_copy(deep=True)
                else:
                    pal = TimelinePalette()

                label = item["label"] or (
                    f"{_EFFECT_NAMES.get(target_eff, target_eff)}"
                    if fx_name.lower() == target_eff.replace("_", " ").lower()
                    else f"{fx_name} → {_EFFECT_NAMES.get(target_eff, target_eff)}"
                )
                clips.append(
                    TimelineClip(
                        id=f"clip_{uuid.uuid4().hex[:10]}",
                        track_id=trk.id,
                        layer=dest_layer,
                        start_ms=round(float(item["start_ms"]), 2),
                        end_ms=round(float(item["end_ms"]), 2),
                        effect_type=target_eff,
                        label=label,
                        params=params,
                        palette=pal,
                        layer_settings=layer_settings,
                    )
                )
                if dest_layer > max_layer_used:
                    max_layer_used = dest_layer
                stats["imported_clips"] += 1
                stats["effect_breakdown"][target_eff] = stats["effect_breakdown"].get(target_eff, 0) + 1

        trk.layers_count = max(trk.layers_count, min(12, max_layer_used + 1))

    stats["imported_tracks"] = len(tracks_order)

    # Import selected timing tracks as timeline markers
    markers: List[TimelineMarker] = []
    allowed_timings = set(import_timing_tracks) if import_timing_tracks is not None else None
    for t_i, tt in enumerate(parsed_xsq["timing_tracks"]):
        if allowed_timings is not None and tt["name"] not in allowed_timings:
            continue
        col = _MARKER_COLORS[t_i % len(_MARKER_COLORS)]
        # Prefer named cues; if dense beat grid, stride cleanly so ruler stays fast and readable
        marks = tt["marks"]
        stride = max(1, len(marks) // max(1, max_markers)) if len(marks) > max_markers else 1
        for m_i in range(0, len(marks), stride):
            if len(markers) >= max_markers:
                break
            mk = marks[m_i]
            lbl = mk["label"] or f"{tt['name']} #{m_i + 1}"
            markers.append(
                TimelineMarker(
                    id=f"m_{uuid.uuid4().hex[:8]}",
                    time_ms=round(float(mk["start_ms"]), 2),
                    label=lbl,
                    color=col,
                    kind="section" if mk["label"] else "cue",
                )
            )
    markers.sort(key=lambda m: m.time_ms)
    stats["imported_markers"] = len(markers)

    # Deduplicate top 8 palettes into saved_palettes
    saved_pals: List[Dict[str, Any]] = []
    seen_pals: set[Tuple[Tuple[str, ...], Tuple[int, ...]]] = set()
    for p_i, p in enumerate(palettes):
        sig = (tuple(p.colors), tuple(p.active))
        if sig in seen_pals:
            continue
        seen_pals.add(sig)
        saved_pals.append({"name": f"xLights Palette {len(saved_pals) + 1}", "colors": list(p.colors), "active": list(p.active)})
        if len(saved_pals) >= 8:
            break

    proj = SequenceProject(
        id=f"seq_{uuid.uuid4().hex[:10]}",
        name=(project_name or parsed_xsq["name"] or "Imported xLights Sequence").strip(),
        fps=max(10, min(250, int(target_fps or parsed_xsq["fps"] or 60))),
        duration_ms=max(1000.0, float(parsed_xsq["duration_ms"])),
        media_file=media_file or None,
        tracks=tracks_order,
        clips=clips,
        markers=markers,
        saved_palettes=saved_pals,
        notes=parsed_xsq.get("notes", ""),
    )
    return proj, stats
