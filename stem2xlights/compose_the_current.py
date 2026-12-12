#!/usr/bin/env python3
"""Compose the remainder (100.40s - 273.48s) of Blue Man Group's 'The Current'
in Ethan's exact xLights style using extracted Demucs stems.

Style DNA preserved from 0:00 - 1:40.40:
- Signature palettes: Electric Blue-White decay (#ffffff->#0080ff->#000000),
  Electric Cyan surge, Hot Crimson-White (#ff0000->#ffffff->#ff0000), White->Black flash.
- Signature brightness dynamics: moody Verse (20-60) vs blazing Chorus/Drop (112-209).
- Signature instrument choreography:
  * Kick & Snare drops -> All-LEDs 120ms decaying On bursts (red-white + blue-white snare accent)
  * Chorus walls       -> Fast crimson & electric-blue Spirals across Front/Back/Window walls
  * Verse groove       -> Tree-Trunk / Star alternating 1s On decays, Periodic-Table 3-hit motif,
                          Mason-Jar staccato Color Wash on snare hits
  * Vocals             -> Columns -> Tree (+110ms) sweeping electric cyan SingleStrand chases
                          + smooth All-Hue / room-lamp washes
  * PVC / Other riffs  -> Wreath alternating 200ms Left/Right electric Shockwaves
  * Buildups           -> Accelerating alternating Spirals (All-LEDs) -> Strobe -> Twinkle
  * Outro applause     -> Bookends the intro with soft cyan All-Hue Snowstorm + blue Twinkle fadeout
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List

from xsq_builder import XsqEditor


# ------------------------------------------------------------------
# Style-matched Palette & Effect helpers (extending Ethan's exact palettes)
# ------------------------------------------------------------------
# Existing palette indices from Ethan's .xsq (0..25):
#   1  = Hot Red-White gradient (Palette5 active), Brightness=209
#   2  = Electric Blue-White + Hot Red-White (Palette3+5), Brightness=209
#   3  = Hot Red-White gradient (Palette5), Brightness=209, Contrast=-4
#   4  = Solid Red (Palette5=#ff0000), Brightness=100 (used for Strobe & Twinkle)
#   5  = White + Electric Blue-White, Brightness=12 (low buildup)
#   6  = White + Red + Electric Blue-White, Brightness=12 (mid buildup)
#   7  = White + Red + Hot Red-White, Brightness=12 (high buildup)
#   8  = Electric Cyan Timecurve=3 pulse (Palette7), Brightness=100 (Columns chase)
#   9  = Electric Blue-White (Palette3), Brightness=12 (Shimmer)
#   10 = Solid Cyan (Palette7), Brightness=60 (All-Hue Snowstorm)
#   11 = Solid Red (Palette2=#ff0000), Brightness=112 (Chorus Wall Spirals)
#   12 = White->Red->Black (Palette4), Brightness=20 (Mason-Jar hits)
#   13 = Electric Blue-White (Palette3), Brightness=20 (Mason-Jar accent)
#   14 = White->Black (Palette4), Brightness=100 (Periodic-Table hit 1)
#   15 = Electric Blue-White (Palette3), Brightness=100 (Periodic-Table hit 2)
#   16 = Electric Blue-White (Palette3), Brightness=100 (Periodic-Table hit 3)
#   17 = Electric Blue-White (Palette3), Brightness=400 (Star bright hit)
#   18 = Electric Blue-White (Palette3), Brightness=100 (Tree-Trunk & Star)
#   19 = Solid White (Palette1), Brightness=60 (Tree chase)
#   20 = Solid White (Palette1), Brightness=20 (Tree chase dim)
#   21/22/23 = Electric Blue-White / Cyan, Brightness=20 (Wreath Shockwaves dim)
#   24/25    = Electric Blue-White / Cyan, Brightness=100 (Wreath Shockwaves bright)

# A few cohesive new palettes extending Ethan's exact color curves for Hue + Walls + Finale:
PAL_HUE_CRIMSON_WASH = (
    "C_BUTTON_Palette1=#ffffff,C_BUTTON_Palette2=#ff0000,"
    "C_BUTTON_Palette3=Active=TRUE|Id=ID_BUTTON_Palette3|Values=x=0.000^c=#ff0000;x=0.550^c=#990018;x=1.000^c=#000000|,"
    "C_BUTTON_Palette4=#0000ff,C_BUTTON_Palette5=#ffff00,C_BUTTON_Palette6=#000000,"
    "C_BUTTON_Palette7=#00ffff,C_BUTTON_Palette8=#ff00ff,"
    "C_CHECKBOXBRIGHTNESSLEVEL=0,C_CHECKBOX_Chroma=0,C_CHECKBOX_MusicSparkles=0,"
    "C_CHECKBOX_Palette1=0,C_CHECKBOX_Palette2=0,C_CHECKBOX_Palette3=1,C_CHECKBOX_Palette4=0,"
    "C_CHECKBOX_Palette5=0,C_CHECKBOX_Palette6=0,C_CHECKBOX_Palette7=0,C_CHECKBOX_Palette8=0,"
    "C_SLIDER_Brightness=95,C_SLIDER_SparkleFrequency=0"
)
PAL_HUE_BLUE_WASH = (
    "C_BUTTON_Palette1=#ffffff,C_BUTTON_Palette2=#ff0000,"
    "C_BUTTON_Palette3=Active=TRUE|Id=ID_BUTTON_Palette3|Values=x=0.000^c=#ffffff;x=0.350^c=#0080ff;x=1.000^c=#000000|,"
    "C_BUTTON_Palette4=#0000ff,C_BUTTON_Palette5=#ffff00,C_BUTTON_Palette6=#000000,"
    "C_BUTTON_Palette7=#00ffff,C_BUTTON_Palette8=#ff00ff,"
    "C_CHECKBOXBRIGHTNESSLEVEL=0,C_CHECKBOX_Chroma=0,C_CHECKBOX_MusicSparkles=0,"
    "C_CHECKBOX_Palette1=0,C_CHECKBOX_Palette2=0,C_CHECKBOX_Palette3=1,C_CHECKBOX_Palette4=0,"
    "C_CHECKBOX_Palette5=0,C_CHECKBOX_Palette6=0,C_CHECKBOX_Palette7=0,C_CHECKBOX_Palette8=0,"
    "C_SLIDER_Brightness=85,C_SLIDER_SparkleFrequency=0"
)
PAL_HUE_CYAN_PULSE = (
    "C_BUTTON_Palette1=#ffffff,C_BUTTON_Palette2=#ff0000,"
    "C_BUTTON_Palette3=Active=TRUE|Id=ID_BUTTON_Palette3|Values=x=0.000^c=#ffffff;x=0.450^c=#00d4ff;x=1.000^c=#000000|,"
    "C_BUTTON_Palette4=#0000ff,C_BUTTON_Palette5=#ffff00,C_BUTTON_Palette6=#000000,"
    "C_BUTTON_Palette7=#00ffff,C_BUTTON_Palette8=#ff00ff,"
    "C_CHECKBOXBRIGHTNESSLEVEL=0,C_CHECKBOX_Chroma=0,C_CHECKBOX_MusicSparkles=0,"
    "C_CHECKBOX_Palette1=0,C_CHECKBOX_Palette2=0,C_CHECKBOX_Palette3=1,C_CHECKBOX_Palette4=0,"
    "C_CHECKBOX_Palette5=0,C_CHECKBOX_Palette6=0,C_CHECKBOX_Palette7=0,C_CHECKBOX_Palette8=0,"
    "C_SLIDER_Brightness=100,C_SLIDER_SparkleFrequency=0"
)
PAL_WALL_RED_BLUE_SPIRAL = (
    "C_BUTTON_Palette1=#ffffff,C_BUTTON_Palette2=#ff0000,"
    "C_BUTTON_Palette3=Active=TRUE|Id=ID_BUTTON_Palette3|Values=x=0.000^c=#ffffff;x=0.480^c=#0080ff;x=0.990^c=#000000|,"
    "C_BUTTON_Palette4=#0000ff,"
    "C_BUTTON_Palette5=Active=TRUE|Id=ID_BUTTON_Palette5|Values=x=0.380^c=#ff0000;x=0.540^c=#ffffff;x=0.700^c=#ff0000|,"
    "C_BUTTON_Palette6=#000000,C_BUTTON_Palette7=#00ffff,C_BUTTON_Palette8=#ff00ff,"
    "C_CHECKBOXBRIGHTNESSLEVEL=0,C_CHECKBOX_Chroma=0,C_CHECKBOX_MusicSparkles=0,"
    "C_CHECKBOX_Palette1=0,C_CHECKBOX_Palette2=1,C_CHECKBOX_Palette3=1,C_CHECKBOX_Palette4=0,"
    "C_CHECKBOX_Palette5=0,C_CHECKBOX_Palette6=0,C_CHECKBOX_Palette7=0,C_CHECKBOX_Palette8=0,"
    "C_SLIDER_Brightness=135,C_SLIDER_SparkleFrequency=0"
)
PAL_BLUE_SPIRAL_BRIGHT = (
    "C_BUTTON_Palette1=#ffffff,C_BUTTON_Palette2=#0080ff,"
    "C_BUTTON_Palette3=Active=TRUE|Id=ID_BUTTON_Palette3|Values=x=0.000^c=#ffffff;x=0.480^c=#0080ff;x=0.990^c=#000000|,"
    "C_BUTTON_Palette4=#00ffff,C_BUTTON_Palette5=#ff0000,C_BUTTON_Palette6=#000000,"
    "C_BUTTON_Palette7=#00ffff,C_BUTTON_Palette8=#ff00ff,"
    "C_CHECKBOXBRIGHTNESSLEVEL=0,C_CHECKBOX_Chroma=0,C_CHECKBOX_MusicSparkles=0,"
    "C_CHECKBOX_Palette1=0,C_CHECKBOX_Palette2=1,C_CHECKBOX_Palette3=0,C_CHECKBOX_Palette4=1,"
    "C_CHECKBOX_Palette5=0,C_CHECKBOX_Palette6=0,C_CHECKBOX_Palette7=0,C_CHECKBOX_Palette8=0,"
    "C_SLIDER_Brightness=125,C_SLIDER_SparkleFrequency=0"
)
PAL_OUTRO_TWINKLE = (
    "C_BUTTON_Palette1=#ffffff,C_BUTTON_Palette2=#0080ff,"
    "C_BUTTON_Palette3=Active=TRUE|Id=ID_BUTTON_Palette3|Values=x=0.000^c=#ffffff;x=0.480^c=#0080ff;x=0.990^c=#000000|,"
    "C_BUTTON_Palette4=#00ffff,C_BUTTON_Palette5=#ffff00,C_BUTTON_Palette6=#000000,"
    "C_BUTTON_Palette7=#00ffff,C_BUTTON_Palette8=#ff00ff,"
    "C_CHECKBOXBRIGHTNESSLEVEL=0,C_CHECKBOX_Chroma=0,C_CHECKBOX_MusicSparkles=0,"
    "C_CHECKBOX_Palette1=0,C_CHECKBOX_Palette2=0,C_CHECKBOX_Palette3=1,C_CHECKBOX_Palette4=1,"
    "C_CHECKBOX_Palette5=0,C_CHECKBOX_Palette6=0,C_CHECKBOX_Palette7=0,C_CHECKBOX_Palette8=0,"
    "C_SLIDER_Brightness=55,C_SLIDER_SparkleFrequency=0"
)

# Extra EffectDB presets matching Ethan's style (using Blur=2 for smooth chases as discussed!)
EFF_SPIRAL_REV = (
    "E_CHECKBOX_Spirals_3D=1,E_CHECKBOX_Spirals_Blend=1,E_CHECKBOX_Spirals_Grow=0,"
    "E_CHECKBOX_Spirals_Reverse3D=0,E_CHECKBOX_Spirals_Shrink=0,E_SLIDER_Spirals_Count=3,"
    "E_SLIDER_Spirals_Rotation=253,E_SLIDER_Spirals_Thickness=21,E_TEXTCTRL_Spirals_Movement=-1.3,"
    "T_CHECKBOX_Canvas=0,T_CHECKBOX_LayerMorph=0,T_CHOICE_LayerMethod=Normal,T_SLIDER_EffectLayerMix=0"
)
EFF_SPIRAL_FAST = (
    "E_CHECKBOX_Spirals_3D=1,E_CHECKBOX_Spirals_Blend=1,E_CHECKBOX_Spirals_Grow=0,"
    "E_CHECKBOX_Spirals_Reverse3D=0,E_CHECKBOX_Spirals_Shrink=0,E_SLIDER_Spirals_Count=4,"
    "E_SLIDER_Spirals_Rotation=280,E_SLIDER_Spirals_Thickness=28,E_TEXTCTRL_Spirals_Movement=2.2,"
    "T_CHECKBOX_Canvas=0,T_CHECKBOX_LayerMorph=0,T_CHOICE_LayerMethod=Normal,T_SLIDER_EffectLayerMix=0"
)
EFF_CHASE_LR_SMOOTH = (
    "E_CHECKBOX_Chase_Group_All=1,E_CHOICE_Chase_Type1=Left-Right,E_CHOICE_Fade_Type=Middle,"
    "E_CHOICE_SingleStrand_Colors=Palette,E_CHOICE_SingleStrand_FX=Chase,"
    "E_CHOICE_SingleStrand_FX_Palette=Default,E_CHOICE_SingleStrand_TimingTrack=,"
    "E_CHOICE_Skips_Direction=Left,E_NOTEBOOK_SSEFFECT_TYPE=Chase,E_SLIDER_Color_Mix1=22,"
    "E_SLIDER_FX_Intensity=128,E_SLIDER_FX_Speed=128,E_SLIDER_Number_Chases=1,"
    "E_SLIDER_Skips_Advance=0,E_SLIDER_Skips_BandSize=1,E_SLIDER_Skips_SkipSize=1,"
    "E_SLIDER_Skips_StartPos=1,E_TEXTCTRL_Chase_Offset=0.0,E_TEXTCTRL_Chase_Rotations=1.0,"
    "T_CHECKBOX_Canvas=0,T_CHECKBOX_LayerMorph=0,T_CHOICE_LayerMethod=Normal,"
    "T_SLIDER_Blur=2,T_SLIDER_EffectLayerMix=0"
)
EFF_CHASE_RL_SMOOTH = (
    "E_CHECKBOX_Chase_Group_All=1,E_CHOICE_Chase_Type1=Right-Left,E_CHOICE_Fade_Type=Middle,"
    "E_CHOICE_SingleStrand_Colors=Palette,E_CHOICE_SingleStrand_FX=Chase,"
    "E_CHOICE_SingleStrand_FX_Palette=Default,E_CHOICE_SingleStrand_TimingTrack=,"
    "E_CHOICE_Skips_Direction=Left,E_NOTEBOOK_SSEFFECT_TYPE=Chase,E_SLIDER_Color_Mix1=22,"
    "E_SLIDER_FX_Intensity=128,E_SLIDER_FX_Speed=128,E_SLIDER_Number_Chases=1,"
    "E_SLIDER_Skips_Advance=0,E_SLIDER_Skips_BandSize=1,E_SLIDER_Skips_SkipSize=1,"
    "E_SLIDER_Skips_StartPos=1,E_TEXTCTRL_Chase_Offset=0.0,E_TEXTCTRL_Chase_Rotations=1.0,"
    "T_CHECKBOX_Canvas=0,T_CHECKBOX_LayerMorph=0,T_CHOICE_LayerMethod=Normal,"
    "T_SLIDER_Blur=2,T_SLIDER_EffectLayerMix=0"
)
EFF_ON_FADE_LONG = (
    "E_TEXTCTRL_Eff_On_End=0,E_TEXTCTRL_Eff_On_Start=100,"
    "T_CHECKBOX_Canvas=0,T_CHECKBOX_LayerMorph=0,T_CHOICE_LayerMethod=Normal,"
    "T_SLIDER_EffectLayerMix=0,T_TEXTCTRL_Fadein=0.10,T_TEXTCTRL_Fadeout=0.60"
)
EFF_TWINKLE_OUTRO = (
    "E_CHECKBOX_Twinkle_ReRandom=0,E_CHECKBOX_Twinkle_Strobe=0,E_CHOICE_Twinkle_Style=New Render Method,"
    "E_SLIDER_Twinkle_Count=18,E_SLIDER_Twinkle_Steps=14,"
    "T_CHECKBOX_Canvas=0,T_CHECKBOX_LayerMorph=0,T_CHOICE_LayerMethod=Normal,"
    "T_SLIDER_EffectLayerMix=0,T_TEXTCTRL_Fadeout=4.50"
)
EFF_SNOWSTORM_OUTRO = (
    "E_SLIDER_Snowstorm_Count=90,E_SLIDER_Snowstorm_Length=42,E_SLIDER_Snowstorm_Speed=8,"
    "T_CHECKBOX_Canvas=0,T_CHECKBOX_LayerMorph=0,T_CHOICE_LayerMethod=Normal,"
    "T_SLIDER_EffectLayerMix=0,T_TEXTCTRL_Fadein=1.00,T_TEXTCTRL_Fadeout=5.00"
)

# Existing EffectDB ref indices from Ethan's .xsq:
REF_TWINKLE_CANVAS = 0
REF_ON_DECAY = 1
REF_STROBE = 2
REF_TWINKLE = 3
REF_SPIRAL_B1 = 4   # Movement 0.5
REF_SPIRAL_B2 = 5   # Movement -1.0
REF_SPIRAL_B3 = 6   # Movement 1.2
REF_SPIRAL_B4 = 7   # Movement -1.3
REF_SPIRAL_B5 = 8   # Movement 1.7
REF_SPIRAL_B6 = 9   # Movement -2.0
REF_CHASE_COLS = 10
REF_SHIMMER = 11
REF_SNOWSTORM = 12
REF_WALL_SPIRAL_BLEND = 13
REF_WALL_SPIRAL = 14
REF_COLOR_WASH = 15
REF_CHASE_TREE = 17
REF_WALL_SPIRAL_3D = 18
REF_SHOCK_L = 21    # CenterX=0
REF_SHOCK_R = 20    # CenterX=100

FRONT_LAMPS = ["Front-Left-Lamp", "Front-Right-Lamp"]
BACK_LAMPS = ["Back-Left-Lamp", "Back-Right-Lamp"]
SIDE_LAMPS = ["Tessaract-Lamp", "Counter-Lamp", "Ceiling-Fan-Lamp-1", "Ceiling-Fan-Lamp-2", "Mudroom-Lamp"]
WALL_MODELS = ["Front-Wall-Left", "Front-Wall-Right", "Front-Wall-Top", "Window-Top", "Back-Wall-Top", "Back-Wall-Right"]


def pick_hits(hits: List[Dict[str, Any]], start_ms: int, end_ms: int, min_strength: float, min_gap_ms: int) -> List[Dict[str, Any]]:
    chosen: List[Dict[str, Any]] = []
    for h in hits:
        ms = h["ms"]
        if ms < start_ms or ms >= end_ms:
            continue
        if h["strength"] < min_strength:
            continue
        if chosen and (ms - chosen[-1]["ms"]) < min_gap_ms:
            if h["strength"] > chosen[-1]["strength"]:
                chosen[-1] = h
            continue
        chosen.append(h)
    return chosen


def add_wreath_shockwaves(cues: List[Dict[str, Any]], start_ms: int, end_ms: int, bright: bool = True) -> None:
    """Ethan's signature 200ms alternating Left/Right Wreath Shockwaves."""
    t = start_ms
    step = 0
    while t + 200 <= end_ms:
        is_left = (step % 2 == 0)
        ref = REF_SHOCK_L if is_left else REF_SHOCK_R
        pal = (24 if is_left else 25) if bright else (21 if is_left else 23)
        cues.append({
            "model": "Wreath",
            "layer": 0,
            "name": "Shockwave",
            "ref": ref,
            "palette": pal,
            "start_ms": t,
            "end_ms": t + 200,
        })
        t += 200
        step += 1


def add_drop_all_leds_hits(
    cues: List[Dict[str, Any]],
    kicks: List[Dict[str, Any]],
    snares: List[Dict[str, Any]],
    start_ms: int,
    end_ms: int,
    include_hue: bool = True,
) -> None:
    """Ethan's signature Drop motif: 120ms high-brightness (209) All-LEDs On decays
    locked directly to extracted Kick (red-white) and Snare (blue-white accent) hits!"""
    # Merge strong kicks & snares with minimum 130ms spacing so pulses breathe sharply
    events: List[tuple[int, str, float]] = []
    for h in pick_hits(kicks, start_ms, end_ms, min_strength=0.36, min_gap_ms=140):
        events.append((h["ms"], "kick", h["strength"]))
    for h in pick_hits(snares, start_ms, end_ms, min_strength=0.42, min_gap_ms=150):
        events.append((h["ms"], "snare", h["strength"]))
    events.sort(key=lambda x: x[0])

    dedup: List[tuple[int, str, float]] = []
    for ms, kind, st in events:
        if dedup and (ms - dedup[-1][0]) < 130:
            # Prefer snare accent if almost simultaneous and strong
            if kind == "snare" and st > dedup[-1][2]:
                dedup[-1] = (ms, kind, st)
            continue
        dedup.append((ms, kind, st))

    for idx, (ms, kind, st) in enumerate(dedup):
        # Match Ethan's Palette 1 (hot red-white) for kicks and Palette 2 (blue-white + red) for strong snares
        pal = 2 if (kind == "snare" and st >= 0.52) else (3 if idx % 4 == 3 else 1)
        cues.append({
            "model": "All-LEDs",
            "layer": 0,
            "name": "On",
            "ref": REF_ON_DECAY,
            "palette": pal,
            "start_ms": ms,
            "end_ms": min(end_ms, ms + 120),
        })
        # Alternate Front/Back Hue lamps smoothly on major kicks/snares
        if include_hue and st >= 0.48:
            lamp_group = FRONT_LAMPS if (kind == "kick") else BACK_LAMPS
            h_pal = PAL_HUE_CRIMSON_WASH if kind == "kick" else PAL_HUE_BLUE_WASH
            for lamp in lamp_group:
                cues.append({
                    "model": lamp,
                    "layer": 0,
                    "name": "On",
                    "ref": REF_ON_DECAY,
                    "palette": h_pal,
                    "start_ms": ms,
                    "end_ms": min(end_ms, ms + 280),
                })


def add_chorus_walls(
    cues: List[Dict[str, Any]],
    bars: List[Dict[str, Any]],
    bar_start: int,
    bar_end: int,
    palette_main: Any = 11,
    palette_alt: Any = PAL_WALL_RED_BLUE_SPIRAL,
    fast: bool = False,
) -> None:
    """Continue Ethan's Bar 50 Wall Spirals across all 6 wall strips, reversing direction every 2 bars."""
    chunk = 2
    for b_idx in range(bar_start, bar_end + 1, chunk):
        s_ms = bars[b_idx - 1]["start_ms"]
        e_idx = min(bar_end, b_idx + chunk - 1)
        e_ms = bars[e_idx - 1]["end_ms"]
        if e_ms <= 100400:
            continue
        s_ms = max(100400, s_ms)
        alt = ((b_idx - bar_start) // chunk) % 2 == 1
        pal = palette_alt if alt else palette_main
        ref_fwd = EFF_SPIRAL_FAST if fast else REF_WALL_SPIRAL_3D
        ref_rev = EFF_SPIRAL_REV

        for wi, wmodel in enumerate(WALL_MODELS):
            # Counter-rotate left vs right walls for dramatic room symmetry
            use_rev = (wi % 2 == 1) ^ alt
            cues.append({
                "model": wmodel,
                "layer": 0,
                "name": "Spirals",
                "ref": ref_rev if use_rev else ref_fwd,
                "palette": pal,
                "start_ms": s_ms,
                "end_ms": e_ms,
            })


def compose_cues(analysis: Dict[str, Any]) -> List[Dict[str, Any]]:
    bars = analysis["bars"]
    kicks = analysis["drum_subbands"]["kick"]
    snares = analysis["drum_subbands"]["snare_mid"]
    vocal_spans = analysis["stems"]["vocals"]["phrase_spans"]
    other_spans = analysis["stems"]["other"]["phrase_spans"]
    duration_ms = analysis["duration_ms"]

    def bar_s(b: int) -> int:
        return bars[b - 1]["start_ms"]

    def bar_e(b: int) -> int:
        return bars[b - 1]["end_ms"]

    cues: List[Dict[str, Any]] = []

    # ==================================================================
    # SECTION 1: CHORUS 1 CONTINUATION — Bars 51–64 (100.40s – 128.19s)
    # ==================================================================
    # Seamless continuation of Ethan's Bar 50 Front/Window wall Spirals across ALL 6 walls
    add_chorus_walls(cues, bars, 51, 62, palette_main=11, palette_alt=PAL_WALL_RED_BLUE_SPIRAL, fast=False)

    # Props punch on exact Kick & Snare hits during Chorus 1 (Bars 51–62)
    for h in pick_hits(kicks, 100400, bar_e(62), min_strength=0.40, min_gap_ms=260):
        cues.append({"model": "Tree-Trunk", "layer": 0, "name": "On", "ref": REF_ON_DECAY, "palette": 18, "start_ms": h["ms"], "end_ms": h["ms"] + 220})
        cues.append({"model": "Mason-Jar", "layer": 0, "name": "Color Wash", "ref": REF_COLOR_WASH, "palette": 1, "start_ms": h["ms"], "end_ms": h["ms"] + 160})
    for h in pick_hits(snares, 100400, bar_e(62), min_strength=0.44, min_gap_ms=280):
        cues.append({"model": "Star", "layer": 0, "name": "On", "ref": REF_ON_DECAY, "palette": 17, "start_ms": h["ms"], "end_ms": h["ms"] + 240})
        cues.append({"model": "Periodic-Table", "layer": 0, "name": "On", "ref": REF_ON_DECAY, "palette": 14, "start_ms": h["ms"], "end_ms": h["ms"] + 180})

    # Vocal phrases in Chorus 1 drive sweeping Tree chases + glowing Hue room washes
    for sp in vocal_spans:
        s_ms, e_ms = max(100400, sp["start_ms"]), min(bar_e(64), sp["end_ms"])
        if e_ms - s_ms < 500 or s_ms >= bar_e(64):
            continue
        cues.append({"model": "Tree", "layer": 0, "name": "SingleStrand", "ref": EFF_CHASE_RL_SMOOTH, "palette": 8, "start_ms": s_ms, "end_ms": e_ms})
        cues.append({"model": "All-Hue", "layer": 0, "name": "Color Wash", "ref": REF_COLOR_WASH, "palette": PAL_HUE_CRIMSON_WASH if sp["avg_energy"] >= 0.60 else PAL_HUE_BLUE_WASH, "start_ms": s_ms, "end_ms": e_ms})

    # PVC/Other accent at 111.43s - 113.61s (Bar 56-57) -> Wreath Shockwaves!
    add_wreath_shockwaves(cues, 111400, 113600, bright=True)

    # Chorus 1 Climax — Bars 63–64 (124.20s – 128.19s, Mix peak=0.92!)
    cues.append({"model": "All-LEDs", "layer": 0, "name": "Spirals", "ref": EFF_SPIRAL_FAST, "palette": PAL_WALL_RED_BLUE_SPIRAL, "start_ms": bar_s(63), "end_ms": bar_s(64)})
    cues.append({"model": "All-LEDs", "layer": 0, "name": "Strobe", "ref": REF_STROBE, "palette": 1, "start_ms": bar_s(64), "end_ms": bar_e(64)})
    cues.append({"model": "All-Hue", "layer": 1, "name": "On", "ref": EFF_ON_FADE_LONG, "palette": PAL_HUE_CYAN_PULSE, "start_ms": bar_s(64), "end_ms": bar_e(64)})

    # ==================================================================
    # SECTION 2: HEAVY DRUM POST-CHORUS — Bars 65–68 (128.19s – 136.21s)
    # ==================================================================
    # Drums peak at 0.53 (6 kicks/8 snares per bar), Vocals drop out -> Ethan's iconic full-room drum hits!
    add_drop_all_leds_hits(cues, kicks, snares, bar_s(65), bar_e(68), include_hue=True)

    # ==================================================================
    # SECTION 3: VERSE 2 — Bars 69–80 (136.21s – 160.19s)
    # ==================================================================
    # Dynamic drop back into Ethan's iconic Verse 1 vocabulary (low brightness, precision props + cyan chases!)
    for b in range(69, 81):
        bs, be = bar_s(b), bar_e(b)
        # Tree-Trunk on bar downbeat, Star on +1.5s off-beat (exact Verse 1 callback!)
        cues.append({"model": "Tree-Trunk", "layer": 0, "name": "On", "ref": REF_ON_DECAY, "palette": 18, "start_ms": bs, "end_ms": min(be, bs + 1000)})
        cues.append({"model": "Star", "layer": 0, "name": "On", "ref": REF_ON_DECAY, "palette": 18, "start_ms": bs + 1500, "end_ms": min(bar_e(80), bs + 2500)})

        # Periodic-Table signature 3-part white -> electric blue -> electric blue bar pattern
        cues.append({"model": "Periodic-Table", "layer": 0, "name": "On", "ref": REF_ON_DECAY, "palette": 14, "start_ms": bs + 500, "end_ms": bs + 760})
        cues.append({"model": "Periodic-Table", "layer": 0, "name": "On", "ref": REF_ON_DECAY, "palette": 15, "start_ms": bs + 760, "end_ms": bs + 1480})
        cues.append({"model": "Periodic-Table", "layer": 0, "name": "On", "ref": REF_ON_DECAY, "palette": 16, "start_ms": bs + 1480, "end_ms": bs + 1740})

        # Subtle alternating Hue lamp breath on Verse 2 (Front vs Back)
        lamp_pair = FRONT_LAMPS if (b % 2 == 0) else BACK_LAMPS
        for lamp in lamp_pair:
            cues.append({"model": lamp, "layer": 0, "name": "On", "ref": EFF_ON_FADE_LONG, "palette": PAL_HUE_BLUE_WASH, "start_ms": bs, "end_ms": min(be, bs + 1200)})

    # Mason-Jar staccato Color Wash on Verse 2 snare hits (exact Verse 1 callback!)
    for idx, h in enumerate(pick_hits(snares, bar_s(69), bar_e(80), min_strength=0.34, min_gap_ms=220)):
        pal = 13 if (idx % 5 == 4) else 12
        cues.append({"model": "Mason-Jar", "layer": 0, "name": "Color Wash", "ref": REF_COLOR_WASH, "palette": pal, "start_ms": h["ms"], "end_ms": h["ms"] + 170})

    # Verse 2 Vocals -> Columns + Tree (+110ms delayed wave!) sweeping electric cyan chases!
    for idx, sp in enumerate(vocal_spans):
        if sp["start_ms"] < bar_s(69) or sp["start_ms"] >= bar_e(80):
            continue
        s_ms, e_ms = sp["start_ms"], min(bar_e(80), sp["end_ms"])
        if e_ms - s_ms < 600:
            continue
        chase_ref = EFF_CHASE_RL_SMOOTH if (idx % 2 == 0) else EFF_CHASE_LR_SMOOTH
        cues.append({"model": "Columns", "layer": 0, "name": "SingleStrand", "ref": chase_ref, "palette": 8, "start_ms": s_ms, "end_ms": e_ms})
        cues.append({"model": "Tree", "layer": 0, "name": "SingleStrand", "ref": chase_ref, "palette": 19, "start_ms": s_ms + 110, "end_ms": min(bar_e(80), e_ms + 110)})

    # Verse 2 PVC/Other bursts (136.2-138.9s & 147.9-153.0s) -> Wreath 200ms Shockwaves!
    for sp in other_spans:
        if sp["start_ms"] >= bar_s(69) and sp["end_ms"] <= bar_e(80) + 500 and sp["peak_energy"] >= 0.8:
            add_wreath_shockwaves(cues, sp["start_ms"], min(bar_e(80), sp["end_ms"]), bright=True)

    # Ambient Cyan Snowstorm on Hue side lamps across Verse 2
    for lamp in SIDE_LAMPS:
        cues.append({"model": lamp, "layer": 0, "name": "Snowstorm", "ref": REF_SNOWSTORM, "palette": 10, "start_ms": bar_s(69), "end_ms": bar_e(80)})

    # ==================================================================
    # SECTION 4: PRE-CHORUS 2 BUILDUP — Bars 81–86 (160.19s – 172.19s)
    # ==================================================================
    # Direct parallel to Ethan's Bars 40–45 buildup (6 accelerating Spirals + Bar 86 13-snare roll!)
    buildup_specs = [
        (81, REF_SPIRAL_B1, 5),
        (82, REF_SPIRAL_B2, 5),
        (83, REF_SPIRAL_B3, 6),
        (84, REF_SPIRAL_B4, 6),
        (85, REF_SPIRAL_B5, 7),
    ]
    for b, sp_ref, sp_pal in buildup_specs:
        cues.append({"model": "All-LEDs", "layer": 1, "name": "Spirals", "ref": sp_ref, "palette": sp_pal, "start_ms": bar_s(b), "end_ms": bar_e(b)})
        cues.append({"model": "All-Hue", "layer": 0, "name": "Color Wash", "ref": REF_COLOR_WASH, "palette": PAL_HUE_BLUE_WASH if b < 84 else PAL_HUE_CRIMSON_WASH, "start_ms": bar_s(b), "end_ms": bar_e(b)})

    # Bar 86 (170.19s – 172.19s): 13-snare roll + Gtr=0.99 climax!
    cues.append({"model": "All-LEDs", "layer": 1, "name": "Spirals", "ref": REF_SPIRAL_B6, "palette": 7, "start_ms": bar_s(86), "end_ms": bar_s(86) + 1000})
    cues.append({"model": "All-LEDs", "layer": 0, "name": "Strobe", "ref": REF_STROBE, "palette": 1, "start_ms": bar_s(86) + 1000, "end_ms": bar_e(86)})
    cues.append({"model": "Columns", "layer": 0, "name": "Shimmer", "ref": REF_SHIMMER, "palette": 2, "start_ms": bar_s(86), "end_ms": bar_e(86)})
    cues.append({"model": "All-Hue", "layer": 0, "name": "On", "ref": REF_ON_DECAY, "palette": PAL_HUE_CYAN_PULSE, "start_ms": bar_s(86) + 1000, "end_ms": bar_e(86)})

    # ==================================================================
    # SECTION 5: DROP 2 — Bars 87–90 (172.19s – 180.20s)
    # ==================================================================
    # Exact explosive mirror of Ethan's 90.3–98.0s Drop 1, locked to Drop 2's real Kick/Snare stems!
    add_drop_all_leds_hits(cues, kicks, snares, bar_s(87), bar_e(90), include_hue=True)

    # ==================================================================
    # SECTION 6: CHORUS 2 — Bars 91–105 (180.20s – 210.20s)
    # ==================================================================
    # Huge rock chorus with Walls spiraling + Props punching + Hue riding vocals -> Bar 105 climax (E=0.90!)
    add_chorus_walls(cues, bars, 91, 104, palette_main=11, palette_alt=PAL_WALL_RED_BLUE_SPIRAL, fast=False)

    # Kick/Snare accents across Props
    for h in pick_hits(kicks, bar_s(91), bar_e(104), min_strength=0.40, min_gap_ms=250):
        cues.append({"model": "Tree-Trunk", "layer": 0, "name": "On", "ref": REF_ON_DECAY, "palette": 1, "start_ms": h["ms"], "end_ms": h["ms"] + 200})
        cues.append({"model": "Mason-Jar", "layer": 0, "name": "Color Wash", "ref": REF_COLOR_WASH, "palette": 2, "start_ms": h["ms"], "end_ms": h["ms"] + 160})
    for h in pick_hits(snares, bar_s(91), bar_e(104), min_strength=0.45, min_gap_ms=260):
        cues.append({"model": "Star", "layer": 0, "name": "On", "ref": REF_ON_DECAY, "palette": 17, "start_ms": h["ms"], "end_ms": h["ms"] + 220})
        cues.append({"model": "Periodic-Table", "layer": 0, "name": "On", "ref": REF_ON_DECAY, "palette": 14, "start_ms": h["ms"], "end_ms": h["ms"] + 180})

    # Wreath electric shockwaves on high-guitar turnaround bars (Bars 94, 98, 102)
    for gb in (94, 98, 102):
        add_wreath_shockwaves(cues, bar_s(gb), bar_e(gb), bright=True)

    # Vocal phrases -> Tree + Columns chases & All-Hue crimson/blue swells
    for idx, sp in enumerate(vocal_spans):
        if sp["start_ms"] < bar_s(91) or sp["start_ms"] >= bar_e(105):
            continue
        s_ms, e_ms = sp["start_ms"], min(bar_e(105), sp["end_ms"])
        if e_ms - s_ms < 500:
            continue
        chase_ref = EFF_CHASE_RL_SMOOTH if (idx % 2 == 0) else EFF_CHASE_LR_SMOOTH
        cues.append({"model": "Tree", "layer": 0, "name": "SingleStrand", "ref": chase_ref, "palette": 8, "start_ms": s_ms, "end_ms": e_ms})
        cues.append({"model": "All-Hue", "layer": 0, "name": "Color Wash", "ref": REF_COLOR_WASH, "palette": PAL_HUE_CRIMSON_WASH if idx % 2 == 0 else PAL_HUE_BLUE_WASH, "start_ms": s_ms, "end_ms": e_ms})

    # Bar 105 (208.20s – 210.20s): Peak 7-kick / 10-snare fill (E=0.90, Voc=0.84!)
    cues.append({"model": "All-LEDs", "layer": 0, "name": "Strobe", "ref": REF_STROBE, "palette": 1, "start_ms": bar_s(105), "end_ms": bar_e(105)})
    cues.append({"model": "All-Hue", "layer": 1, "name": "On", "ref": EFF_ON_FADE_LONG, "palette": PAL_HUE_CYAN_PULSE, "start_ms": bar_s(105), "end_ms": bar_e(105)})

    # ==================================================================
    # SECTION 7: GUITAR SOLO / BRIDGE — Bars 106–113 (210.20s – 226.21s)
    # ==================================================================
    # Contrast shift: Electric Cyan/Blue racing walls + Crimson props + alternating room Hue lamps!
    add_chorus_walls(cues, bars, 106, 113, palette_main=PAL_BLUE_SPIRAL_BRIGHT, palette_alt=PAL_WALL_RED_BLUE_SPIRAL, fast=True)
    cues.append({"model": "Columns", "layer": 0, "name": "SingleStrand", "ref": EFF_CHASE_LR_SMOOTH, "palette": 8, "start_ms": bar_s(106), "end_ms": bar_e(109)})
    cues.append({"model": "Columns", "layer": 0, "name": "SingleStrand", "ref": EFF_CHASE_RL_SMOOTH, "palette": 1, "start_ms": bar_s(110), "end_ms": bar_e(113)})

    # Guitar solo peak bars (108–109 Gtr=0.93 & 112–113 Gtr=0.87): Wreath + Tree electric fireworks
    add_wreath_shockwaves(cues, bar_s(108), bar_e(109), bright=True)
    add_wreath_shockwaves(cues, bar_s(112), bar_e(113), bright=True)
    cues.append({"model": "Tree", "layer": 0, "name": "Spirals", "ref": EFF_SPIRAL_FAST, "palette": 1, "start_ms": bar_s(108), "end_ms": bar_e(109)})
    cues.append({"model": "Tree", "layer": 0, "name": "Spirals", "ref": EFF_SPIRAL_REV, "palette": PAL_BLUE_SPIRAL_BRIGHT, "start_ms": bar_s(112), "end_ms": bar_e(113)})

    # Left-right / Front-back Hue lamp sweeps on every bar of the bridge
    hue_cycle = [
        ["Front-Left-Lamp", "Back-Left-Lamp"],
        ["Front-Right-Lamp", "Back-Right-Lamp"],
        ["Tessaract-Lamp", "Counter-Lamp"],
        ["Ceiling-Fan-Lamp-1", "Ceiling-Fan-Lamp-2", "Mudroom-Lamp"],
    ]
    for b in range(106, 114):
        bs, be = bar_s(b), bar_e(b)
        grp = hue_cycle[(b - 106) % len(hue_cycle)]
        pal = PAL_HUE_CYAN_PULSE if (b % 2 == 0) else PAL_HUE_CRIMSON_WASH
        for lamp in grp:
            cues.append({"model": lamp, "layer": 0, "name": "On", "ref": EFF_ON_FADE_LONG, "palette": pal, "start_ms": bs, "end_ms": be})

    # ==================================================================
    # SECTION 8: FINAL CHORUS & BLUE MAN PVC CLIMAX — Bars 114–129 (226.21s – 258.21s)
    # ==================================================================
    # Bars 114–122: Fast full-room walls + PVC Wreath bursts + intense Props + Hue!
    add_chorus_walls(cues, bars, 114, 122, palette_main=PAL_WALL_RED_BLUE_SPIRAL, palette_alt=11, fast=True)
    for h in pick_hits(kicks, bar_s(114), bar_e(122), min_strength=0.40, min_gap_ms=220):
        cues.append({"model": "Tree-Trunk", "layer": 0, "name": "On", "ref": REF_ON_DECAY, "palette": 1, "start_ms": h["ms"], "end_ms": h["ms"] + 180})
        cues.append({"model": "Star", "layer": 0, "name": "On", "ref": REF_ON_DECAY, "palette": 17, "start_ms": h["ms"], "end_ms": h["ms"] + 180})
    for h in pick_hits(snares, bar_s(114), bar_e(122), min_strength=0.44, min_gap_ms=240):
        cues.append({"model": "Mason-Jar", "layer": 0, "name": "Color Wash", "ref": REF_COLOR_WASH, "palette": 2, "start_ms": h["ms"], "end_ms": h["ms"] + 160})
        cues.append({"model": "Periodic-Table", "layer": 0, "name": "On", "ref": REF_ON_DECAY, "palette": 14, "start_ms": h["ms"], "end_ms": h["ms"] + 160})

    # PVC/Other huge return at 235.33s – 240.49s (Bars 118–120)!
    add_wreath_shockwaves(cues, 235300, 240500, bright=True)
    cues.append({"model": "Tree", "layer": 0, "name": "SingleStrand", "ref": EFF_CHASE_RL_SMOOTH, "palette": 8, "start_ms": bar_s(118), "end_ms": bar_e(120)})
    cues.append({"model": "All-Hue", "layer": 0, "name": "Color Wash", "ref": REF_COLOR_WASH, "palette": PAL_HUE_CRIMSON_WASH, "start_ms": bar_s(114), "end_ms": bar_e(117)})
    cues.append({"model": "All-Hue", "layer": 0, "name": "Color Wash", "ref": REF_COLOR_WASH, "palette": PAL_HUE_CYAN_PULSE, "start_ms": bar_s(118), "end_ms": bar_e(120)})
    cues.append({"model": "All-Hue", "layer": 0, "name": "Color Wash", "ref": REF_COLOR_WASH, "palette": PAL_HUE_CRIMSON_WASH, "start_ms": bar_s(121), "end_ms": bar_e(122)})

    # Bar 123 (244.20s – 246.19s): Peak 7-kick / 10-snare drum explosion!
    cues.append({"model": "All-LEDs", "layer": 0, "name": "Strobe", "ref": REF_STROBE, "palette": 1, "start_ms": bar_s(123), "end_ms": bar_e(123)})
    cues.append({"model": "All-Hue", "layer": 0, "name": "Shimmer", "ref": REF_SHIMMER, "palette": PAL_HUE_CYAN_PULSE, "start_ms": bar_s(123), "end_ms": bar_e(123)})

    # Bars 124–129 (246.19s – 258.21s): GRAND FINALE — Full-room drum bursts + PVC Shockwaves + blazing walls!
    add_drop_all_leds_hits(cues, kicks, snares, bar_s(124), bar_e(127), include_hue=True)
    # Final 2 climax bars (128–129, PVC/Other=0.45 + 7 kicks/8 snares): everything blazing!
    add_chorus_walls(cues, bars, 128, 129, palette_main=PAL_WALL_RED_BLUE_SPIRAL, palette_alt=1, fast=True)
    add_wreath_shockwaves(cues, bar_s(128), bar_e(129), bright=True)
    cues.append({"model": "Tree", "layer": 0, "name": "Spirals", "ref": EFF_SPIRAL_FAST, "palette": 2, "start_ms": bar_s(128), "end_ms": bar_e(129)})
    cues.append({"model": "All-LEDs", "layer": 1, "name": "Strobe", "ref": REF_STROBE, "palette": 2, "start_ms": bar_s(129) + 1000, "end_ms": bar_e(129)})
    cues.append({"model": "All-Hue", "layer": 0, "name": "Color Wash", "ref": REF_COLOR_WASH, "palette": PAL_HUE_CRIMSON_WASH, "start_ms": bar_s(128), "end_ms": bar_s(129)})
    cues.append({"model": "All-Hue", "layer": 0, "name": "On", "ref": EFF_ON_FADE_LONG, "palette": PAL_HUE_CYAN_PULSE, "start_ms": bar_s(129), "end_ms": bar_e(129)})

    # ==================================================================
    # SECTION 9: FINAL BUTTON HIT & LIVE APPLAUSE OUTRO — Bars 130–137 (258.21s – 273.48s)
    # ==================================================================
    # Final crashing chord & decay on Bar 130 (258.21s – 260.20s)
    cues.append({"model": "All-LEDs", "layer": 0, "name": "On", "ref": REF_ON_DECAY, "palette": 2, "start_ms": bar_s(130), "end_ms": bar_e(130)})
    cues.append({"model": "All-Hue", "layer": 0, "name": "On", "ref": EFF_ON_FADE_LONG, "palette": PAL_HUE_BLUE_WASH, "start_ms": bar_s(130), "end_ms": bar_e(130)})

    # Bookend Ethan's opening Snowstorm on All-Hue + gentle blue-white Twinkle fading to black!
    outro_end = min(duration_ms - 100, 273200)
    cues.append({"model": "All-Hue", "layer": 0, "name": "Snowstorm", "ref": EFF_SNOWSTORM_OUTRO, "palette": 10, "start_ms": bar_e(130), "end_ms": outro_end})
    cues.append({"model": "All-LEDs", "layer": 0, "name": "Twinkle", "ref": EFF_TWINKLE_OUTRO, "palette": PAL_OUTRO_TWINKLE, "start_ms": bar_e(130), "end_ms": outro_end})

    return cues


def main() -> None:
    proj = Path("/mnt/c/Users/ethan/Projects/LightAutomation")
    work = proj / "stem2xlights" / "work" / "the_current"
    xsq_path = Path("/mnt/c/Users/ethan/Documents/xLights/The Current (Blue Man Group - The Complex Rock Tour Live - 09of14).xsq")

    analysis = json.loads((work / "analysis.json").read_text(encoding="utf-8"))
    cues = compose_cues(analysis)

    cues_path = work / "the_current_cues.json"
    cues_path.write_text(json.dumps({"cues": cues}, indent=2), encoding="utf-8")
    print(f"[compose_the_current] Generated {len(cues)} stem-synced cues -> {cues_path}")

    editor = XsqEditor(xsq_path)
    n_added = editor.add_cues(cues, protect_before_ms=100400)
    editor.add_stem_timing_tracks(analysis)
    editor.save(xsq_path, backup=True)
    print(f"[compose_the_current] Inserted {n_added} effects + 6 stem timing tracks into {xsq_path.name}")


if __name__ == "__main__":
    main()
