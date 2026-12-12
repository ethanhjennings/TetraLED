#!/usr/bin/env python3
"""Compose 'The Current' (Blue Man Group) in Ethan's exact xLights style using extracted Demucs stems.

Visual & musical design:
1. Rebuilds cleanly from Ethan's original untouched backup, removing ONLY the 4 slow red
   Bar-50 wall Spirals (98.16-100.40s) he asked to drop, while preserving all other 287
   original effects 100% untouched.
2. STRICT COLOR PALETTE: ONLY Reds, Blues, Cyans, and White (plus Black).
3. FAST, SMOOTH MOTION ONLY: Blur=3 on chases/bars; zero slow red chases or choppy crawls.
4. UNIFIED TREE + TRUNK + STAR: Whenever Tree-Trunk & Star aren't playing the Verse blue
   rhythm, they animate together with the 1x200 Tree (full bottom-to-top Bars/Spirals/Chases
   flowing right through the Trunk and bursting into the Star!).
5. REPETITIVE BLUE QUARTET + RED MASON-JAR: Seamless from 48.2s (Mason-Jar) and 66.2s
   (Tree-Trunk, Star, Periodic-Table, Wreath) across Verse 1B, Pre-Chorus 1, Verse 2,
   Pre-Chorus 2, and Final Chorus.
6. WREATH = GIANT WHIP ONLY: Strictly crisp Beat-3 L->R flicks during Verse/groove sections
   (never wagging randomly by itself at 1:10!), saving continuous rapid wags ONLY for the
   final 4-second climax (4:14-4:18).
7. WALL-ONLY FLASHING + SPARING FULL-ROOM STROBES: Walls flash sharply to kicks & snares
   (front vs back alternation!) while Tree+Trunk+Star, Props, and Hue perform flowing
   independent choreography—reserving full-room All-LEDs hits/strobes for rare peak moments!
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List

from xsq_builder import XsqEditor

# ------------------------------------------------------------------
# STRICT Red / Blue / Cyan / White Palettes ONLY
# ------------------------------------------------------------------
PAL_HUE_CRIMSON_WASH = (
    "C_BUTTON_Palette1=#ffffff,C_BUTTON_Palette2=#ff0000,"
    "C_BUTTON_Palette3=Active=TRUE|Id=ID_BUTTON_Palette3|Values=x=0.000^c=#ff0000;x=0.550^c=#990018;x=1.000^c=#000000|,"
    "C_BUTTON_Palette4=#0000ff,C_BUTTON_Palette5=#0080ff,C_BUTTON_Palette6=#000000,"
    "C_BUTTON_Palette7=#00ffff,C_BUTTON_Palette8=#ffffff,"
    "C_CHECKBOXBRIGHTNESSLEVEL=0,C_CHECKBOX_Chroma=0,C_CHECKBOX_MusicSparkles=0,"
    "C_CHECKBOX_Palette1=0,C_CHECKBOX_Palette2=0,C_CHECKBOX_Palette3=1,C_CHECKBOX_Palette4=0,"
    "C_CHECKBOX_Palette5=0,C_CHECKBOX_Palette6=0,C_CHECKBOX_Palette7=0,C_CHECKBOX_Palette8=0,"
    "C_SLIDER_Brightness=95,C_SLIDER_SparkleFrequency=0"
)
PAL_HUE_BLUE_WASH = (
    "C_BUTTON_Palette1=#ffffff,C_BUTTON_Palette2=#ff0000,"
    "C_BUTTON_Palette3=Active=TRUE|Id=ID_BUTTON_Palette3|Values=x=0.000^c=#ffffff;x=0.350^c=#0080ff;x=1.000^c=#000000|,"
    "C_BUTTON_Palette4=#0000ff,C_BUTTON_Palette5=#0080ff,C_BUTTON_Palette6=#000000,"
    "C_BUTTON_Palette7=#00ffff,C_BUTTON_Palette8=#ffffff,"
    "C_CHECKBOXBRIGHTNESSLEVEL=0,C_CHECKBOX_Chroma=0,C_CHECKBOX_MusicSparkles=0,"
    "C_CHECKBOX_Palette1=0,C_CHECKBOX_Palette2=0,C_CHECKBOX_Palette3=1,C_CHECKBOX_Palette4=0,"
    "C_CHECKBOX_Palette5=0,C_CHECKBOX_Palette6=0,C_CHECKBOX_Palette7=0,C_CHECKBOX_Palette8=0,"
    "C_SLIDER_Brightness=85,C_SLIDER_SparkleFrequency=0"
)
PAL_HUE_CYAN_PULSE = (
    "C_BUTTON_Palette1=#ffffff,C_BUTTON_Palette2=#ff0000,"
    "C_BUTTON_Palette3=Active=TRUE|Id=ID_BUTTON_Palette3|Values=x=0.000^c=#ffffff;x=0.450^c=#00d4ff;x=1.000^c=#000000|,"
    "C_BUTTON_Palette4=#0000ff,C_BUTTON_Palette5=#0080ff,C_BUTTON_Palette6=#000000,"
    "C_BUTTON_Palette7=#00ffff,C_BUTTON_Palette8=#ffffff,"
    "C_CHECKBOXBRIGHTNESSLEVEL=0,C_CHECKBOX_Chroma=0,C_CHECKBOX_MusicSparkles=0,"
    "C_CHECKBOX_Palette1=0,C_CHECKBOX_Palette2=0,C_CHECKBOX_Palette3=1,C_CHECKBOX_Palette4=0,"
    "C_CHECKBOX_Palette5=0,C_CHECKBOX_Palette6=0,C_CHECKBOX_Palette7=0,C_CHECKBOX_Palette8=0,"
    "C_SLIDER_Brightness=100,C_SLIDER_SparkleFrequency=0"
)
PAL_WALL_RED_BLUE = (
    "C_BUTTON_Palette1=#ffffff,C_BUTTON_Palette2=#ff0000,"
    "C_BUTTON_Palette3=Active=TRUE|Id=ID_BUTTON_Palette3|Values=x=0.000^c=#ffffff;x=0.480^c=#0080ff;x=0.990^c=#000000|,"
    "C_BUTTON_Palette4=#0000ff,"
    "C_BUTTON_Palette5=Active=TRUE|Id=ID_BUTTON_Palette5|Values=x=0.380^c=#ff0000;x=0.540^c=#ffffff;x=0.700^c=#ff0000|,"
    "C_BUTTON_Palette6=#000000,C_BUTTON_Palette7=#00ffff,C_BUTTON_Palette8=#ffffff,"
    "C_CHECKBOXBRIGHTNESSLEVEL=0,C_CHECKBOX_Chroma=0,C_CHECKBOX_MusicSparkles=0,"
    "C_CHECKBOX_Palette1=0,C_CHECKBOX_Palette2=1,C_CHECKBOX_Palette3=1,C_CHECKBOX_Palette4=0,"
    "C_CHECKBOX_Palette5=0,C_CHECKBOX_Palette6=0,C_CHECKBOX_Palette7=0,C_CHECKBOX_Palette8=0,"
    "C_SLIDER_Brightness=135,C_SLIDER_SparkleFrequency=0"
)
PAL_CRIMSON_WHITE = (
    "C_BUTTON_Palette1=#ffffff,C_BUTTON_Palette2=#ff0000,"
    "C_BUTTON_Palette3=#ff4d4d,C_BUTTON_Palette4=#0080ff,C_BUTTON_Palette5=#00ffff,"
    "C_BUTTON_Palette6=#000000,C_BUTTON_Palette7=#00ffff,C_BUTTON_Palette8=#ffffff,"
    "C_CHECKBOXBRIGHTNESSLEVEL=0,C_CHECKBOX_Chroma=0,C_CHECKBOX_MusicSparkles=0,"
    "C_CHECKBOX_Palette1=1,C_CHECKBOX_Palette2=1,C_CHECKBOX_Palette3=1,C_CHECKBOX_Palette4=0,"
    "C_CHECKBOX_Palette5=0,C_CHECKBOX_Palette6=0,C_CHECKBOX_Palette7=0,C_CHECKBOX_Palette8=0,"
    "C_SLIDER_Brightness=140,C_SLIDER_SparkleFrequency=0"
)
PAL_ELECTRIC_CYAN_WHITE = (
    "C_BUTTON_Palette1=#ffffff,C_BUTTON_Palette2=#0080ff,"
    "C_BUTTON_Palette3=Active=TRUE|Id=ID_BUTTON_Palette3|Values=x=0.000^c=#ffffff;x=0.480^c=#0080ff;x=0.990^c=#000000|,"
    "C_BUTTON_Palette4=#00ffff,C_BUTTON_Palette5=#ff0000,C_BUTTON_Palette6=#000000,"
    "C_BUTTON_Palette7=#00ffff,C_BUTTON_Palette8=#ffffff,"
    "C_CHECKBOXBRIGHTNESSLEVEL=0,C_CHECKBOX_Chroma=0,C_CHECKBOX_MusicSparkles=0,"
    "C_CHECKBOX_Palette1=1,C_CHECKBOX_Palette2=1,C_CHECKBOX_Palette3=0,C_CHECKBOX_Palette4=1,"
    "C_CHECKBOX_Palette5=0,C_CHECKBOX_Palette6=0,C_CHECKBOX_Palette7=0,C_CHECKBOX_Palette8=0,"
    "C_SLIDER_Brightness=135,C_SLIDER_SparkleFrequency=0"
)
PAL_ELECTRIC_SUBTLE = (
    "C_BUTTON_Palette1=#ffffff,C_BUTTON_Palette2=#0080ff,"
    "C_BUTTON_Palette3=Active=TRUE|Id=ID_BUTTON_Palette3|Values=x=0.000^c=#ffffff;x=0.480^c=#0080ff;x=0.990^c=#000000|,"
    "C_BUTTON_Palette4=#00ffff,C_BUTTON_Palette5=#ff0000,C_BUTTON_Palette6=#000000,"
    "C_BUTTON_Palette7=#00ffff,C_BUTTON_Palette8=#ffffff,"
    "C_CHECKBOXBRIGHTNESSLEVEL=0,C_CHECKBOX_Chroma=0,C_CHECKBOX_MusicSparkles=0,"
    "C_CHECKBOX_Palette1=0,C_CHECKBOX_Palette2=1,C_CHECKBOX_Palette3=0,C_CHECKBOX_Palette4=1,"
    "C_CHECKBOX_Palette5=0,C_CHECKBOX_Palette6=0,C_CHECKBOX_Palette7=0,C_CHECKBOX_Palette8=0,"
    "C_SLIDER_Brightness=45,C_SLIDER_SparkleFrequency=0"
)
PAL_WALL_FLASH_RED = (
    "C_BUTTON_Palette1=#ffffff,C_BUTTON_Palette2=#ff0000,"
    "C_BUTTON_Palette3=Active=TRUE|Id=ID_BUTTON_Palette3|Values=x=0.000^c=#ffffff;x=0.350^c=#ff0000;x=1.000^c=#000000|,"
    "C_BUTTON_Palette4=#0080ff,C_BUTTON_Palette5=#00ffff,C_BUTTON_Palette6=#000000,"
    "C_BUTTON_Palette7=#00ffff,C_BUTTON_Palette8=#ffffff,"
    "C_CHECKBOXBRIGHTNESSLEVEL=0,C_CHECKBOX_Chroma=0,C_CHECKBOX_MusicSparkles=0,"
    "C_CHECKBOX_Palette1=0,C_CHECKBOX_Palette2=0,C_CHECKBOX_Palette3=1,C_CHECKBOX_Palette4=0,"
    "C_CHECKBOX_Palette5=0,C_CHECKBOX_Palette6=0,C_CHECKBOX_Palette7=0,C_CHECKBOX_Palette8=0,"
    "C_SLIDER_Brightness=165,C_SLIDER_SparkleFrequency=0"
)
PAL_WALL_FLASH_BLUE = (
    "C_BUTTON_Palette1=#ffffff,C_BUTTON_Palette2=#0080ff,"
    "C_BUTTON_Palette3=Active=TRUE|Id=ID_BUTTON_Palette3|Values=x=0.000^c=#ffffff;x=0.400^c=#0080ff;x=1.000^c=#000000|,"
    "C_BUTTON_Palette4=#00ffff,C_BUTTON_Palette5=#ff0000,C_BUTTON_Palette6=#000000,"
    "C_BUTTON_Palette7=#00ffff,C_BUTTON_Palette8=#ffffff,"
    "C_CHECKBOXBRIGHTNESSLEVEL=0,C_CHECKBOX_Chroma=0,C_CHECKBOX_MusicSparkles=0,"
    "C_CHECKBOX_Palette1=0,C_CHECKBOX_Palette2=0,C_CHECKBOX_Palette3=1,C_CHECKBOX_Palette4=0,"
    "C_CHECKBOX_Palette5=0,C_CHECKBOX_Palette6=0,C_CHECKBOX_Palette7=0,C_CHECKBOX_Palette8=0,"
    "C_SLIDER_Brightness=165,C_SLIDER_SparkleFrequency=0"
)
PAL_OUTRO_TWINKLE = (
    "C_BUTTON_Palette1=#ffffff,C_BUTTON_Palette2=#0080ff,"
    "C_BUTTON_Palette3=Active=TRUE|Id=ID_BUTTON_Palette3|Values=x=0.000^c=#ffffff;x=0.480^c=#0080ff;x=0.990^c=#000000|,"
    "C_BUTTON_Palette4=#00ffff,C_BUTTON_Palette5=#0080ff,C_BUTTON_Palette6=#000000,"
    "C_BUTTON_Palette7=#00ffff,C_BUTTON_Palette8=#ffffff,"
    "C_CHECKBOXBRIGHTNESSLEVEL=0,C_CHECKBOX_Chroma=0,C_CHECKBOX_MusicSparkles=0,"
    "C_CHECKBOX_Palette1=0,C_CHECKBOX_Palette2=0,C_CHECKBOX_Palette3=1,C_CHECKBOX_Palette4=1,"
    "C_CHECKBOX_Palette5=0,C_CHECKBOX_Palette6=0,C_CHECKBOX_Palette7=0,C_CHECKBOX_Palette8=0,"
    "C_SLIDER_Brightness=55,C_SLIDER_SparkleFrequency=0"
)

# ------------------------------------------------------------------
# Fast, Fluid EffectDB Presets (NO slow red wall spirals!)
# ------------------------------------------------------------------
EFF_TREE_SPIRAL_UP = (
    "E_CHECKBOX_Spirals_3D=1,E_CHECKBOX_Spirals_Blend=1,E_CHECKBOX_Spirals_Grow=0,"
    "E_CHECKBOX_Spirals_Reverse3D=0,E_CHECKBOX_Spirals_Shrink=0,E_SLIDER_Spirals_Count=3,"
    "E_SLIDER_Spirals_Rotation=180,E_SLIDER_Spirals_Thickness=46,E_TEXTCTRL_Spirals_Movement=2.6,"
    "T_CHECKBOX_Canvas=0,T_CHECKBOX_LayerMorph=0,T_CHOICE_LayerMethod=Normal,T_SLIDER_EffectLayerMix=0"
)
EFF_TREE_SPIRAL_DN = (
    "E_CHECKBOX_Spirals_3D=1,E_CHECKBOX_Spirals_Blend=1,E_CHECKBOX_Spirals_Grow=0,"
    "E_CHECKBOX_Spirals_Reverse3D=0,E_CHECKBOX_Spirals_Shrink=0,E_SLIDER_Spirals_Count=3,"
    "E_SLIDER_Spirals_Rotation=180,E_SLIDER_Spirals_Thickness=46,E_TEXTCTRL_Spirals_Movement=-2.6,"
    "T_CHECKBOX_Canvas=0,T_CHECKBOX_LayerMorph=0,T_CHOICE_LayerMethod=Normal,T_SLIDER_EffectLayerMix=0"
)
EFF_CHASE_LR_SMOOTH = (
    "E_CHECKBOX_Chase_Group_All=1,E_CHOICE_Chase_Type1=Left-Right,E_CHOICE_Fade_Type=Head and Tail,"
    "E_CHOICE_SingleStrand_Colors=Palette,E_CHOICE_SingleStrand_FX=Chase,"
    "E_CHOICE_SingleStrand_FX_Palette=Default,E_CHOICE_SingleStrand_TimingTrack=,"
    "E_CHOICE_Skips_Direction=Left,E_NOTEBOOK_SSEFFECT_TYPE=Chase,E_SLIDER_Color_Mix1=32,"
    "E_SLIDER_FX_Intensity=128,E_SLIDER_FX_Speed=128,E_SLIDER_Number_Chases=1,"
    "E_SLIDER_Skips_Advance=0,E_SLIDER_Skips_BandSize=1,E_SLIDER_Skips_SkipSize=1,"
    "E_SLIDER_Skips_StartPos=1,E_TEXTCTRL_Chase_Offset=0.0,E_TEXTCTRL_Chase_Rotations=1.5,"
    "T_CHECKBOX_Canvas=0,T_CHECKBOX_LayerMorph=0,T_CHOICE_LayerMethod=Normal,"
    "T_SLIDER_Blur=3,T_SLIDER_EffectLayerMix=0"
)
EFF_CHASE_RL_SMOOTH = (
    "E_CHECKBOX_Chase_Group_All=1,E_CHOICE_Chase_Type1=Right-Left,E_CHOICE_Fade_Type=Head and Tail,"
    "E_CHOICE_SingleStrand_Colors=Palette,E_CHOICE_SingleStrand_FX=Chase,"
    "E_CHOICE_SingleStrand_FX_Palette=Default,E_CHOICE_SingleStrand_TimingTrack=,"
    "E_CHOICE_Skips_Direction=Left,E_NOTEBOOK_SSEFFECT_TYPE=Chase,E_SLIDER_Color_Mix1=32,"
    "E_SLIDER_FX_Intensity=128,E_SLIDER_FX_Speed=128,E_SLIDER_Number_Chases=1,"
    "E_SLIDER_Skips_Advance=0,E_SLIDER_Skips_BandSize=1,E_SLIDER_Skips_SkipSize=1,"
    "E_SLIDER_Skips_StartPos=1,E_TEXTCTRL_Chase_Offset=0.0,E_TEXTCTRL_Chase_Rotations=1.5,"
    "T_CHECKBOX_Canvas=0,T_CHECKBOX_LayerMorph=0,T_CHOICE_LayerMethod=Normal,"
    "T_SLIDER_Blur=3,T_SLIDER_EffectLayerMix=0"
)
EFF_CHASE_FAST_DOUBLE = (
    "E_CHECKBOX_Chase_Group_All=1,E_CHOICE_Chase_Type1=Left-Right,E_CHOICE_Fade_Type=Head and Tail,"
    "E_CHOICE_SingleStrand_Colors=Palette,E_CHOICE_SingleStrand_FX=Chase,"
    "E_CHOICE_SingleStrand_FX_Palette=Default,E_CHOICE_SingleStrand_TimingTrack=,"
    "E_CHOICE_Skips_Direction=Left,E_NOTEBOOK_SSEFFECT_TYPE=Chase,E_SLIDER_Color_Mix1=28,"
    "E_SLIDER_FX_Intensity=128,E_SLIDER_FX_Speed=128,E_SLIDER_Number_Chases=2,"
    "E_SLIDER_Skips_Advance=0,E_SLIDER_Skips_BandSize=1,E_SLIDER_Skips_SkipSize=1,"
    "E_SLIDER_Skips_StartPos=1,E_TEXTCTRL_Chase_Offset=0.0,E_TEXTCTRL_Chase_Rotations=2.5,"
    "T_CHECKBOX_Canvas=0,T_CHECKBOX_LayerMorph=0,T_CHOICE_LayerMethod=Normal,"
    "T_SLIDER_Blur=3,T_SLIDER_EffectLayerMix=0"
)
EFF_BARS_UP_FAST = (
    "E_CHECKBOX_Bars_3D=1,E_CHECKBOX_Bars_Gradient=1,E_CHECKBOX_Bars_Highlight=0,"
    "E_CHOICE_Bars_Direction=up,E_SLIDER_Bars_BarCount=2,E_TEXTCTRL_Bars_Cycles=5.0,"
    "T_CHECKBOX_Canvas=0,T_CHECKBOX_LayerMorph=0,T_CHOICE_LayerMethod=Normal,"
    "T_SLIDER_Blur=3,T_SLIDER_EffectLayerMix=0"
)
EFF_BARS_DN_FAST = (
    "E_CHECKBOX_Bars_3D=1,E_CHECKBOX_Bars_Gradient=1,E_CHECKBOX_Bars_Highlight=0,"
    "E_CHOICE_Bars_Direction=down,E_SLIDER_Bars_BarCount=2,E_TEXTCTRL_Bars_Cycles=5.0,"
    "T_CHECKBOX_Canvas=0,T_CHECKBOX_LayerMorph=0,T_CHOICE_LayerMethod=Normal,"
    "T_SLIDER_Blur=3,T_SLIDER_EffectLayerMix=0"
)
EFF_BARS_LR_FAST = (
    "E_CHECKBOX_Bars_3D=1,E_CHECKBOX_Bars_Gradient=1,E_CHECKBOX_Bars_Highlight=1,"
    "E_CHOICE_Bars_Direction=Right,E_SLIDER_Bars_BarCount=3,E_TEXTCTRL_Bars_Cycles=5.5,"
    "T_CHECKBOX_Canvas=0,T_CHECKBOX_LayerMorph=0,T_CHOICE_LayerMethod=Normal,"
    "T_SLIDER_Blur=3,T_SLIDER_EffectLayerMix=0"
)
EFF_METEORS_FAST = (
    "E_CHOICE_Meteors_Effect=Up,E_CHOICE_Meteors_Type=Palette,"
    "E_SLIDER_Meteors_Count=22,E_SLIDER_Meteors_Length=38,E_SLIDER_Meteors_Speed=28,"
    "E_SLIDER_Meteors_Swirl_Intensity=0,"
    "T_CHECKBOX_Canvas=0,T_CHECKBOX_LayerMorph=0,T_CHOICE_LayerMethod=Normal,T_SLIDER_EffectLayerMix=0"
)
EFF_LIGHTNING = (
    "E_CHECKBOX_ForkedLightning=1,E_CHOICE_Lightning_Direction=Up,"
    "E_SLIDER_Lightning_BOTX=0,E_SLIDER_Lightning_BOTY=-50,E_SLIDER_Lightning_TopX=0,"
    "E_SLIDER_Lightning_TopY=50,E_SLIDER_Number_Bolts=18,E_SLIDER_Number_Segments=8,"
    "T_CHECKBOX_Canvas=0,T_CHECKBOX_LayerMorph=0,T_CHOICE_LayerMethod=Normal,T_SLIDER_EffectLayerMix=0"
)
EFF_ON_FADE_LONG = (
    "E_TEXTCTRL_Eff_On_End=0,E_TEXTCTRL_Eff_On_Start=100,"
    "T_CHECKBOX_Canvas=0,T_CHECKBOX_LayerMorph=0,T_CHOICE_LayerMethod=Normal,"
    "T_SLIDER_EffectLayerMix=0,T_TEXTCTRL_Fadein=0.06,T_TEXTCTRL_Fadeout=0.55"
)
EFF_TWINKLE_OUTRO = (
    "E_CHECKBOX_Twinkle_ReRandom=0,E_CHECKBOX_Twinkle_Strobe=0,E_CHOICE_Twinkle_Style=New Render Method,"
    "E_SLIDER_Twinkle_Count=22,E_SLIDER_Twinkle_Steps=6,"
    "T_CHECKBOX_Canvas=0,T_CHECKBOX_LayerMorph=0,T_CHOICE_LayerMethod=Normal,"
    "T_SLIDER_EffectLayerMix=0,T_TEXTCTRL_Fadeout=4.00"
)

# Existing EffectDB ref indices from Ethan's original .xsq:
REF_ON_DECAY = 1
REF_STROBE = 2
REF_TWINKLE = 3
REF_SPIRAL_B1 = 4
REF_SPIRAL_B2 = 5
REF_SPIRAL_B3 = 6
REF_SPIRAL_B4 = 7
REF_SPIRAL_B5 = 8
REF_SPIRAL_B6 = 9
REF_SHIMMER = 11
REF_SNOWSTORM = 12
REF_COLOR_WASH = 15
REF_SHOCK_R = 20
REF_SHOCK_L = 21

FRONT_LAMPS = ["Front-Left-Lamp", "Front-Right-Lamp"]
BACK_LAMPS = ["Back-Left-Lamp", "Back-Right-Lamp"]
SIDE_LAMPS = ["Tessaract-Lamp", "Counter-Lamp", "Ceiling-Fan-Lamp-1", "Ceiling-Fan-Lamp-2", "Mudroom-Lamp"]
FRONT_WALLS = ["Front-Wall-Left", "Front-Wall-Top", "Front-Wall-Right"]
BACK_SIDE_WALLS = ["Window-Top", "Back-Wall-Top", "Back-Wall-Right"]
WALL_MODELS = FRONT_WALLS + BACK_SIDE_WALLS
CEILING_LOOP = ["Front-Wall-Left", "Front-Wall-Top", "Front-Wall-Right", "Window-Top", "Back-Wall-Top", "Back-Wall-Right"]

# Wreath giant whip: ONLY Beat-3 L->R flick on groove bars (no random solo wagging at 1:10!),
# and continuous rapid 200ms whip ONLY on the final 4-second climax (Bars 128-129)!
WHIP_CONTINUOUS_BARS = {128, 129}
WHIP_BEAT3_BARS = set(range(34, 45)) | set(range(65, 86)) | {118, 119, 120} | set(range(124, 128))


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


def add_wreath_whip_continuous(cues: List[Dict[str, Any]], start_ms: int, end_ms: int, bright: bool = True) -> None:
    t = start_ms
    step = 0
    while t + 200 <= end_ms:
        is_left = (step % 2 == 0)
        ref = REF_SHOCK_L if is_left else REF_SHOCK_R
        pal = (24 if is_left else 25) if bright else (21 if is_left else 23)
        cues.append({
            "model": "Wreath", "layer": 0, "name": "Shockwave",
            "ref": ref, "palette": pal, "start_ms": t, "end_ms": t + 200,
        })
        t += 200
        step += 1


def add_wreath_whip_bar(cues: List[Dict[str, Any]], bar_num: int, bs: int, be: int, end_clamp: int) -> None:
    """Emit Wreath giant-whip wiggle ONLY where appropriate (Beat-3 L->R flick in grooves,
    continuous only on the final climax — never wagging randomly by itself!)."""
    if bar_num in WHIP_CONTINUOUS_BARS:
        add_wreath_whip_continuous(cues, bs, min(be, end_clamp), bright=True)
    elif bar_num in WHIP_BEAT3_BARS:
        w1 = bs + 1030
        if w1 + 400 <= end_clamp:
            cues.append({"model": "Wreath", "layer": 0, "name": "Shockwave", "ref": REF_SHOCK_L, "palette": 24, "start_ms": w1, "end_ms": w1 + 200})
            cues.append({"model": "Wreath", "layer": 0, "name": "Shockwave", "ref": REF_SHOCK_R, "palette": 25, "start_ms": w1 + 200, "end_ms": w1 + 400})


def add_mason_jar_bar(cues: List[Dict[str, Any]], bs: int, end_clamp: int) -> None:
    """Ethan's exact 6-hit syncopated red/blue Mason-Jar Color Wash bar."""
    pattern = [
        (0, 170, 12),
        (170, 340, 12),
        (720, 890, 12),
        (1220, 1390, 12),
        (1470, 1720, 13),  # Electric blue accent!
        (1720, 1890, 12),
    ]
    for o0, o1, pal in pattern:
        if bs + o1 <= end_clamp:
            cues.append({
                "model": "Mason-Jar", "layer": 0, "name": "Color Wash",
                "ref": REF_COLOR_WASH, "palette": pal,
                "start_ms": bs + o0, "end_ms": bs + o1,
            })


def add_blue_quartet_bar(
    cues: List[Dict[str, Any]],
    bar_num: int,
    bs: int,
    be: int,
    end_clamp: int,
    bright_star: bool = False,
    include_mason: bool = False,
) -> None:
    """Ethan's repetitive blue-light rhythm (Tree-Trunk, Star, Periodic-Table, Wreath) + Mason-Jar."""
    cues.append({
        "model": "Tree-Trunk", "layer": 0, "name": "On", "ref": REF_ON_DECAY,
        "palette": 18, "start_ms": bs, "end_ms": min(end_clamp, bs + 1000),
    })
    if bs + 1500 < end_clamp:
        cues.append({
            "model": "Star", "layer": 0, "name": "On", "ref": REF_ON_DECAY,
            "palette": 17 if bright_star else 18,
            "start_ms": bs + 1500, "end_ms": min(end_clamp, bs + 2500),
        })
    if bs + 760 <= end_clamp:
        cues.append({"model": "Periodic-Table", "layer": 0, "name": "On", "ref": REF_ON_DECAY, "palette": 14, "start_ms": bs + 500, "end_ms": bs + 760})
    if bs + 1500 <= end_clamp:
        cues.append({"model": "Periodic-Table", "layer": 0, "name": "On", "ref": REF_ON_DECAY, "palette": 15, "start_ms": bs + 760, "end_ms": bs + 1500})
    if bs + 1760 <= end_clamp:
        cues.append({"model": "Periodic-Table", "layer": 0, "name": "On", "ref": REF_ON_DECAY, "palette": 16, "start_ms": bs + 1500, "end_ms": min(end_clamp, bs + 1760)})
    add_wreath_whip_bar(cues, bar_num, bs, be, end_clamp)
    if include_mason:
        add_mason_jar_bar(cues, bs, end_clamp)


def add_unified_tree_ensemble(
    cues: List[Dict[str, Any]],
    start_ms: int,
    end_ms: int,
    tree_name: str,
    tree_ref: Any,
    palette: Any,
    star_palette: Any = None,
) -> None:
    """Animate Tree + Tree-Trunk + Star together as ONE cohesive full-height sculpture
    whenever Tree-Trunk & Star aren't busy on the Verse blue rhythm!"""
    s_pal = star_palette if star_palette is not None else palette
    cues.append({"model": "Tree", "layer": 0, "name": tree_name, "ref": tree_ref, "palette": palette, "start_ms": start_ms, "end_ms": end_ms})
    # Trunk mirrors the Tree's vertical flow (Bars/SingleStrand/Spirals) so the inner core glows in sync!
    trunk_name = "Bars" if tree_name == "Spirals" else tree_name
    trunk_ref = EFF_BARS_UP_FAST if tree_name == "Spirals" else tree_ref
    cues.append({"model": "Tree-Trunk", "layer": 0, "name": trunk_name, "ref": trunk_ref, "palette": palette, "start_ms": start_ms, "end_ms": end_ms})
    # Star shimmers/washes right at the peak in matching palette so the whole tree reaches the tip!
    cues.append({"model": "Star", "layer": 0, "name": "Shimmer", "ref": REF_SHIMMER, "palette": s_pal, "start_ms": start_ms, "end_ms": end_ms})


def add_room_current_sweep(
    cues: List[Dict[str, Any]],
    start_ms: int,
    total_dur_ms: int,
    palette: Any = 8,
    reverse: bool = False,
) -> None:
    """Fast, silky 360-degree electric 'Current' pulse racing around all 6 wall strips."""
    order = list(reversed(CEILING_LOOP)) if reverse else CEILING_LOOP
    seg = max(140, total_dur_ms // len(order))
    overlap = min(130, seg // 2)
    chase_ref = EFF_CHASE_RL_SMOOTH if reverse else EFF_CHASE_LR_SMOOTH
    for i, m in enumerate(order):
        s = start_ms + i * seg
        e = min(start_ms + total_dur_ms + 80, s + seg + overlap)
        cues.append({
            "model": m, "layer": 0, "name": "SingleStrand",
            "ref": chase_ref, "palette": palette, "start_ms": s, "end_ms": e,
        })


def add_wall_only_flashes(
    cues: List[Dict[str, Any]],
    kicks: List[Dict[str, Any]],
    snares: List[Dict[str, Any]],
    start_ms: int,
    end_ms: int,
    alternate_front_back: bool = True,
) -> None:
    """Walls-ONLY rhythmic drum flashes (leaves Tree+Trunk+Star, Mason-Jar, Periodic-Table,
    Wreath, and Hue completely free to do independent flowing choreography!)."""
    events: List[tuple[int, str, float]] = []
    for h in pick_hits(kicks, start_ms, end_ms, min_strength=0.38, min_gap_ms=180):
        events.append((h["ms"], "kick", h["strength"]))
    for h in pick_hits(snares, start_ms, end_ms, min_strength=0.44, min_gap_ms=190):
        events.append((h["ms"], "snare", h["strength"]))
    events.sort(key=lambda x: x[0])

    dedup: List[tuple[int, str, float]] = []
    for ms, kind, st in events:
        if dedup and (ms - dedup[-1][0]) < 150:
            if kind == "snare" and st > dedup[-1][2]:
                dedup[-1] = (ms, kind, st)
            continue
        dedup.append((ms, kind, st))

    for idx, (ms, kind, st) in enumerate(dedup):
        pal = PAL_WALL_FLASH_BLUE if kind == "snare" else PAL_WALL_FLASH_RED
        if alternate_front_back:
            targets = FRONT_WALLS if (kind == "kick") else BACK_SIDE_WALLS
        else:
            targets = ["All-Walls"]
        dur = 150 if kind == "kick" else 130
        for m in targets:
            cues.append({
                "model": m, "layer": 0, "name": "On", "ref": REF_ON_DECAY,
                "palette": pal, "start_ms": ms, "end_ms": min(end_ms, ms + dur),
            })


def add_drop_all_leds_hits(
    cues: List[Dict[str, Any]],
    kicks: List[Dict[str, Any]],
    snares: List[Dict[str, Any]],
    start_ms: int,
    end_ms: int,
    include_hue: bool = True,
) -> None:
    """Rare full-room Drop callback (used ONLY on Drop 2 so it stays massive and impactful)."""
    events: List[tuple[int, str, float]] = []
    for h in pick_hits(kicks, start_ms, end_ms, min_strength=0.40, min_gap_ms=160):
        events.append((h["ms"], "kick", h["strength"]))
    for h in pick_hits(snares, start_ms, end_ms, min_strength=0.46, min_gap_ms=170):
        events.append((h["ms"], "snare", h["strength"]))
    events.sort(key=lambda x: x[0])

    dedup: List[tuple[int, str, float]] = []
    for ms, kind, st in events:
        if dedup and (ms - dedup[-1][0]) < 140:
            if kind == "snare" and st > dedup[-1][2]:
                dedup[-1] = (ms, kind, st)
            continue
        dedup.append((ms, kind, st))

    hue_zones = [FRONT_LAMPS, BACK_LAMPS, ["Tessaract-Lamp", "Counter-Lamp"], ["Ceiling-Fan-Lamp-1", "Ceiling-Fan-Lamp-2", "Mudroom-Lamp"]]
    for idx, (ms, kind, st) in enumerate(dedup):
        pal = 2 if (kind == "snare" and st >= 0.52) else (3 if idx % 4 == 3 else 1)
        cues.append({
            "model": "All-LEDs", "layer": 0, "name": "On", "ref": REF_ON_DECAY,
            "palette": pal, "start_ms": ms, "end_ms": min(end_ms, ms + 120),
        })
        if include_hue and st >= 0.48:
            grp = hue_zones[idx % len(hue_zones)]
            h_pal = PAL_HUE_CRIMSON_WASH if kind == "kick" else PAL_HUE_CYAN_PULSE
            for lamp in grp:
                cues.append({
                    "model": lamp, "layer": 0, "name": "On", "ref": REF_ON_DECAY,
                    "palette": h_pal, "start_ms": ms, "end_ms": min(end_ms, ms + 260),
                })


def compose_cues(analysis: Dict[str, Any]) -> List[Dict[str, Any]]:
    bars = analysis["bars"]
    kicks = analysis["drum_subbands"]["kick"]
    snares = analysis["drum_subbands"]["snare_mid"]
    vocal_spans = analysis["stems"]["vocals"]["phrase_spans"]
    duration_ms = analysis["duration_ms"]

    def bar_s(b: int) -> int:
        return bars[b - 1]["start_ms"]

    def bar_e(b: int) -> int:
        return bars[b - 1]["end_ms"]

    cues: List[Dict[str, Any]] = []

    # ==================================================================
    # PART A0: FILL MASON-JAR GAP IN VERSE 1 (Bars 25-31: 48.19s - 62.20s)
    # ==================================================================
    for b in range(25, 32):
        add_mason_jar_bar(cues, bar_s(b), bar_e(31))

    # ==================================================================
    # PART A: RESUME BLUE QUARTET + MASON-JAR AT 1:06 (Bars 34-44: 66.21s - 88.19s)
    # Wreath uses ONLY Beat-3 L->R flick (no random solo wagging at 1:10!)
    # ==================================================================
    for b in range(34, 45):
        bs, be = bar_s(b), bar_e(b)
        add_blue_quartet_bar(
            cues, b, bs, be, end_clamp=bar_e(44),
            bright_star=False,
            include_mason=(35 <= b <= 44),
        )

    # Verse 1B vocal phrases (Bars 36 & 38): Columns -> Tree full-height cyan chases + crisp room sweep
    for b_idx, b in enumerate((36, 38)):
        bs, be = bar_s(b), bar_e(b)
        chase_ref = EFF_CHASE_RL_SMOOTH if b_idx == 0 else EFF_CHASE_LR_SMOOTH
        cues.append({"model": "Columns", "layer": 0, "name": "SingleStrand", "ref": chase_ref, "palette": 8, "start_ms": bs, "end_ms": be - 200})
        cues.append({"model": "Tree", "layer": 0, "name": "SingleStrand", "ref": chase_ref, "palette": 19, "start_ms": bs + 110, "end_ms": be - 90})
        add_room_current_sweep(cues, bs, 1600, palette=PAL_ELECTRIC_SUBTLE, reverse=(b_idx == 1))
        for lamp in (FRONT_LAMPS if b_idx == 0 else BACK_LAMPS):
            cues.append({"model": lamp, "layer": 0, "name": "On", "ref": EFF_ON_FADE_LONG, "palette": PAL_HUE_BLUE_WASH, "start_ms": bs, "end_ms": be})

    # Pre-Chorus 1 (78.2-90.2s): Hue blue->crimson swell underneath Ethan's All-LEDs Spirals
    cues.append({"model": "All-Hue", "layer": 0, "name": "Color Wash", "ref": REF_COLOR_WASH, "palette": PAL_HUE_BLUE_WASH, "start_ms": bar_s(40), "end_ms": bar_s(43)})
    cues.append({"model": "All-Hue", "layer": 0, "name": "Color Wash", "ref": REF_COLOR_WASH, "palette": PAL_HUE_CRIMSON_WASH, "start_ms": bar_s(43), "end_ms": bar_e(45)})

    # ==================================================================
    # PART B: CHORUS 1 — Bars 50-64 (98.21s - 128.19s)
    # Replaces Ethan's removed slow red Bar-50 chase with:
    # - WALLS-ONLY flashing (Front vs Back walls on kick/snare!) in Bars 50-54
    # - Fast 360-degree electric Current sweeps in Bars 55-58
    # - Fast 3D Bars on walls in Bars 59-62
    # - Unified Tree + Tree-Trunk + Star flowing top-to-bottom throughout!
    # ==================================================================
    # Bars 50-54: WALLS-ONLY flashing (Front red on kick, Back/Window blue on snare!) while Tree+Trunk+Star flow!
    add_wall_only_flashes(cues, kicks, snares, bar_s(50), bar_e(54), alternate_front_back=True)
    add_unified_tree_ensemble(cues, bar_s(50), bar_e(54), "Spirals", EFF_TREE_SPIRAL_UP, PAL_WALL_RED_BLUE, star_palette=PAL_ELECTRIC_CYAN_WHITE)

    # Bars 55-58: Fast 360-degree electric Current sweeps around all 6 walls + Tree+Trunk+Star rising 3D Bars!
    add_room_current_sweep(cues, bar_s(55), 1900, palette=PAL_ELECTRIC_CYAN_WHITE, reverse=False)
    add_room_current_sweep(cues, bar_s(56), 1900, palette=PAL_CRIMSON_WHITE, reverse=True)
    add_room_current_sweep(cues, bar_s(57), 1900, palette=PAL_ELECTRIC_CYAN_WHITE, reverse=False)
    add_room_current_sweep(cues, bar_s(58), 1900, palette=PAL_WALL_RED_BLUE, reverse=True)
    add_unified_tree_ensemble(cues, bar_s(55), bar_e(58), "Bars", EFF_BARS_UP_FAST, PAL_ELECTRIC_CYAN_WHITE, star_palette=PAL_ELECTRIC_CYAN_WHITE)

    # Bars 59-62: Fast 3D Bars on Walls + unified Crimson-White Tree+Trunk+Star!
    cues.append({"model": "Columns", "layer": 0, "name": "Bars", "ref": EFF_BARS_UP_FAST, "palette": PAL_WALL_RED_BLUE, "start_ms": bar_s(59), "end_ms": bar_e(62)})
    for top_w in ("Front-Wall-Top", "Window-Top", "Back-Wall-Top"):
        cues.append({"model": top_w, "layer": 0, "name": "Bars", "ref": EFF_BARS_LR_FAST, "palette": PAL_CRIMSON_WHITE, "start_ms": bar_s(59), "end_ms": bar_e(62)})
    add_unified_tree_ensemble(cues, bar_s(59), bar_e(62), "Bars", EFF_BARS_UP_FAST, PAL_CRIMSON_WHITE, star_palette=PAL_CRIMSON_WHITE)

    # Mason-Jar & Periodic-Table crisp hits during Chorus 1
    for h in pick_hits(kicks, bar_s(50), bar_e(62), min_strength=0.40, min_gap_ms=260):
        cues.append({"model": "Mason-Jar", "layer": 0, "name": "Color Wash", "ref": REF_COLOR_WASH, "palette": 1, "start_ms": h["ms"], "end_ms": h["ms"] + 160})
    for h in pick_hits(snares, bar_s(50), bar_e(62), min_strength=0.44, min_gap_ms=280):
        cues.append({"model": "Periodic-Table", "layer": 0, "name": "On", "ref": REF_ON_DECAY, "palette": 14, "start_ms": h["ms"], "end_ms": h["ms"] + 180})

    # Vocal phrases -> smooth crimson/blue Hue room washes
    for sp in vocal_spans:
        s_ms, e_ms = max(bar_s(50), sp["start_ms"]), min(bar_e(62), sp["end_ms"])
        if e_ms - s_ms < 500 or s_ms >= bar_e(62):
            continue
        cues.append({"model": "All-Hue", "layer": 0, "name": "Color Wash", "ref": REF_COLOR_WASH, "palette": PAL_HUE_CRIMSON_WASH if sp["avg_energy"] >= 0.60 else PAL_HUE_BLUE_WASH, "start_ms": s_ms, "end_ms": e_ms})

    # Chorus 1 Climax — Bars 63-64 (124.20s - 128.19s): Wall-only Lightning + unified Tree+Trunk+Star surge (no blinding full-room strobe!)
    for wmodel in WALL_MODELS:
        cues.append({"model": wmodel, "layer": 0, "name": "Lightning", "ref": EFF_LIGHTNING, "palette": PAL_ELECTRIC_CYAN_WHITE, "start_ms": bar_s(63), "end_ms": bar_e(64)})
    add_unified_tree_ensemble(cues, bar_s(63), bar_e(64), "Spirals", EFF_TREE_SPIRAL_UP, PAL_CRIMSON_WHITE, star_palette=PAL_ELECTRIC_CYAN_WHITE)
    cues.append({"model": "Mason-Jar", "layer": 0, "name": "Shimmer", "ref": REF_SHIMMER, "palette": PAL_CRIMSON_WHITE, "start_ms": bar_s(63), "end_ms": bar_e(64)})
    cues.append({"model": "All-Hue", "layer": 0, "name": "On", "ref": EFF_ON_FADE_LONG, "palette": PAL_HUE_CYAN_PULSE, "start_ms": bar_s(63), "end_ms": bar_e(64)})

    # ==================================================================
    # PART C: POST-CHORUS DRUM BREAK — Bars 65-68 (128.19s - 136.21s)
    # WALLS-ONLY flashing on kicks/snares while Tree+Trunk+Star spin electric cyan,
    # Wreath hits Beat-3 whip flick, and Hue lamps alternate Front vs Back!
    # ==================================================================
    add_wall_only_flashes(cues, kicks, snares, bar_s(65), bar_e(68), alternate_front_back=True)
    add_unified_tree_ensemble(cues, bar_s(65), bar_e(68), "SingleStrand", EFF_CHASE_FAST_DOUBLE, PAL_ELECTRIC_CYAN_WHITE, star_palette=PAL_ELECTRIC_CYAN_WHITE)
    cues.append({"model": "Mason-Jar", "layer": 0, "name": "Meteors", "ref": EFF_METEORS_FAST, "palette": PAL_CRIMSON_WHITE, "start_ms": bar_s(65), "end_ms": bar_e(68)})
    for b in range(65, 69):
        add_wreath_whip_bar(cues, b, bar_s(b), bar_e(b), bar_e(68))
        lamp_pair = FRONT_LAMPS if (b % 2 == 0) else BACK_LAMPS
        for lamp in lamp_pair:
            cues.append({"model": lamp, "layer": 0, "name": "On", "ref": EFF_ON_FADE_LONG, "palette": PAL_HUE_CRIMSON_WASH if b % 2 == 0 else PAL_HUE_BLUE_WASH, "start_ms": bar_s(b), "end_ms": bar_e(b)})

    # ==================================================================
    # PART D: VERSE 2 — Bars 69-80 (136.21s - 160.19s)
    # Full repetitive Blue Quartet (Beat-3 Wreath whip only!) + Red Mason-Jar
    # ==================================================================
    for b in range(69, 81):
        bs, be = bar_s(b), bar_e(b)
        add_blue_quartet_bar(cues, b, bs, be, end_clamp=bar_e(85), bright_star=False, include_mason=True)
        lamp_pair = FRONT_LAMPS if (b % 2 == 0) else BACK_LAMPS
        for lamp in lamp_pair:
            cues.append({"model": lamp, "layer": 0, "name": "On", "ref": EFF_ON_FADE_LONG, "palette": PAL_HUE_BLUE_WASH, "start_ms": bs, "end_ms": min(be, bs + 1100)})

    for lamp in SIDE_LAMPS:
        cues.append({"model": lamp, "layer": 0, "name": "Snowstorm", "ref": REF_SNOWSTORM, "palette": 10, "start_ms": bar_s(69), "end_ms": bar_e(80)})

    # Verse 2 Vocals -> Columns -> Tree (+110ms) full-height smooth cyan chases (Blur=3!)
    for idx, sp in enumerate(vocal_spans):
        if sp["start_ms"] < bar_s(69) or sp["start_ms"] >= bar_e(80):
            continue
        s_ms, e_ms = sp["start_ms"], min(bar_e(80), sp["end_ms"])
        if e_ms - s_ms < 600:
            continue
        chase_ref = EFF_CHASE_RL_SMOOTH if (idx % 2 == 0) else EFF_CHASE_LR_SMOOTH
        cues.append({"model": "Columns", "layer": 0, "name": "SingleStrand", "ref": chase_ref, "palette": 8, "start_ms": s_ms, "end_ms": e_ms})
        cues.append({"model": "Tree", "layer": 0, "name": "SingleStrand", "ref": chase_ref, "palette": 19, "start_ms": s_ms + 110, "end_ms": min(bar_e(80), e_ms + 110)})

    # ==================================================================
    # PART E: PRE-CHORUS 2 BUILDUP — Bars 81-86 (160.19s - 172.19s)
    # Blue Quartet + Mason-Jar drive Bars 81-85 underneath Ethan's accelerating Spirals!
    # ==================================================================
    buildup_specs = [
        (81, REF_SPIRAL_B1, 5),
        (82, REF_SPIRAL_B2, 5),
        (83, REF_SPIRAL_B3, 6),
        (84, REF_SPIRAL_B4, 6),
        (85, REF_SPIRAL_B5, 7),
    ]
    for b, sp_ref, sp_pal in buildup_specs:
        bs, be = bar_s(b), bar_e(b)
        add_blue_quartet_bar(cues, b, bs, be, end_clamp=bar_s(86), bright_star=(b >= 84), include_mason=True)
        cues.append({"model": "All-LEDs", "layer": 1, "name": "Spirals", "ref": sp_ref, "palette": sp_pal, "start_ms": bs, "end_ms": be})
        cues.append({"model": "All-Hue", "layer": 0, "name": "Color Wash", "ref": REF_COLOR_WASH, "palette": PAL_HUE_BLUE_WASH if b < 84 else PAL_HUE_CRIMSON_WASH, "start_ms": bs, "end_ms": be})

    # Bar 86 (170.19s - 172.19s): 13-snare roll -> 1st of ONLY 2 brief 1s full-room strobes!
    cues.append({"model": "All-LEDs", "layer": 1, "name": "Spirals", "ref": REF_SPIRAL_B6, "palette": 7, "start_ms": bar_s(86), "end_ms": bar_s(86) + 1000})
    cues.append({"model": "All-LEDs", "layer": 0, "name": "Strobe", "ref": REF_STROBE, "palette": 1, "start_ms": bar_s(86) + 1000, "end_ms": bar_e(86)})
    cues.append({"model": "Columns", "layer": 0, "name": "Shimmer", "ref": REF_SHIMMER, "palette": 2, "start_ms": bar_s(86), "end_ms": bar_e(86)})
    cues.append({"model": "All-Hue", "layer": 0, "name": "On", "ref": REF_ON_DECAY, "palette": PAL_HUE_CYAN_PULSE, "start_ms": bar_s(86) + 1000, "end_ms": bar_e(86)})

    # ==================================================================
    # PART F: DROP 2 — Bars 87-90 (172.19s - 180.20s)
    # Rare full-room All-LEDs drum callback to Drop 1 (only time after 98s!)
    # ==================================================================
    add_drop_all_leds_hits(cues, kicks, snares, bar_s(87), bar_e(90), include_hue=True)

    # ==================================================================
    # PART G: CHORUS 2 — Bars 91-105 (180.20s - 210.20s) "HIGH VOLTAGE"
    # NO slow red chases! Walls alternate fast flashing / 3D Bars / Lightning
    # while Tree + Tree-Trunk + Star act as ONE glowing centerpiece!
    # ==================================================================
    # Bars 91-94: Fast climbing 3D Bars on Columns & Walls + unified Crimson-White Tree+Trunk+Star!
    cues.append({"model": "Columns", "layer": 0, "name": "Bars", "ref": EFF_BARS_UP_FAST, "palette": PAL_CRIMSON_WHITE, "start_ms": bar_s(91), "end_ms": bar_e(94)})
    for top_w in ("Front-Wall-Top", "Window-Top", "Back-Wall-Top"):
        cues.append({"model": top_w, "layer": 0, "name": "Bars", "ref": EFF_BARS_LR_FAST, "palette": PAL_WALL_RED_BLUE, "start_ms": bar_s(91), "end_ms": bar_e(94)})
    add_unified_tree_ensemble(cues, bar_s(91), bar_e(94), "Bars", EFF_BARS_UP_FAST, PAL_CRIMSON_WHITE, star_palette=PAL_ELECTRIC_CYAN_WHITE)

    # Bars 95-98: WALLS-ONLY flashing on kicks/snares while Tree+Trunk+Star run electric cyan Spirals!
    add_wall_only_flashes(cues, kicks, snares, bar_s(95), bar_e(98), alternate_front_back=True)
    add_unified_tree_ensemble(cues, bar_s(95), bar_e(98), "Spirals", EFF_TREE_SPIRAL_UP, PAL_ELECTRIC_CYAN_WHITE, star_palette=PAL_ELECTRIC_CYAN_WHITE)

    # Bars 99-104: Electric Cyan/White Lightning arcs on walls -> Fast Red/Blue 3D Bars + unified Tree+Trunk+Star!
    for wmodel in WALL_MODELS:
        cues.append({"model": wmodel, "layer": 0, "name": "Lightning", "ref": EFF_LIGHTNING, "palette": PAL_ELECTRIC_CYAN_WHITE, "start_ms": bar_s(99), "end_ms": bar_e(101)})
        cues.append({"model": wmodel, "layer": 0, "name": "Bars", "ref": EFF_BARS_LR_FAST, "palette": PAL_WALL_RED_BLUE, "start_ms": bar_s(102), "end_ms": bar_e(104)})
    add_unified_tree_ensemble(cues, bar_s(99), bar_e(101), "Bars", EFF_BARS_DN_FAST, PAL_ELECTRIC_CYAN_WHITE, star_palette=PAL_ELECTRIC_CYAN_WHITE)
    add_unified_tree_ensemble(cues, bar_s(102), bar_e(104), "Spirals", EFF_TREE_SPIRAL_DN, PAL_WALL_RED_BLUE, star_palette=PAL_CRIMSON_WHITE)

    # Mason-Jar & Periodic-Table rhythmic accents across Chorus 2
    for h in pick_hits(kicks, bar_s(91), bar_e(104), min_strength=0.40, min_gap_ms=250):
        cues.append({"model": "Mason-Jar", "layer": 0, "name": "Color Wash", "ref": REF_COLOR_WASH, "palette": 1, "start_ms": h["ms"], "end_ms": h["ms"] + 160})
    for h in pick_hits(snares, bar_s(91), bar_e(104), min_strength=0.45, min_gap_ms=260):
        cues.append({"model": "Periodic-Table", "layer": 0, "name": "On", "ref": REF_ON_DECAY, "palette": 14, "start_ms": h["ms"], "end_ms": h["ms"] + 180})

    # Vocal Hue swells across Chorus 2
    for idx, sp in enumerate(vocal_spans):
        if sp["start_ms"] < bar_s(91) or sp["start_ms"] >= bar_e(104):
            continue
        s_ms, e_ms = sp["start_ms"], min(bar_e(104), sp["end_ms"])
        if e_ms - s_ms < 500:
            continue
        cues.append({"model": "All-Hue", "layer": 0, "name": "Color Wash", "ref": REF_COLOR_WASH, "palette": PAL_HUE_CRIMSON_WASH if idx % 2 == 0 else PAL_HUE_BLUE_WASH, "start_ms": s_ms, "end_ms": e_ms})

    # Bar 105 (208.20s - 210.20s): Wall-only rapid Shimmer + unified Tree+Trunk+Star cyan burst (no blinding full strobe!)
    cues.append({"model": "All-Walls", "layer": 0, "name": "Shimmer", "ref": REF_SHIMMER, "palette": PAL_CRIMSON_WHITE, "start_ms": bar_s(105), "end_ms": bar_e(105)})
    add_unified_tree_ensemble(cues, bar_s(105), bar_e(105), "SingleStrand", EFF_CHASE_FAST_DOUBLE, PAL_ELECTRIC_CYAN_WHITE, star_palette=PAL_ELECTRIC_CYAN_WHITE)
    cues.append({"model": "All-Hue", "layer": 0, "name": "On", "ref": EFF_ON_FADE_LONG, "palette": PAL_HUE_CYAN_PULSE, "start_ms": bar_s(105), "end_ms": bar_e(105)})

    # ==================================================================
    # PART H: GUITAR SOLO / BRIDGE — Bars 106-113 (210.20s - 226.21s)
    # "THE CURRENT" — Fast 360-degree room current sweeps + unified Tree+Trunk+Star + rotating Hue ring!
    # ==================================================================
    for b_idx, b in enumerate(range(106, 114)):
        pal = PAL_ELECTRIC_CYAN_WHITE if (b_idx % 2 == 0) else PAL_CRIMSON_WHITE
        add_room_current_sweep(cues, bar_s(b), 1900, palette=pal, reverse=(b_idx % 2 == 1))

    add_unified_tree_ensemble(cues, bar_s(106), bar_e(107), "SingleStrand", EFF_CHASE_FAST_DOUBLE, PAL_ELECTRIC_CYAN_WHITE, star_palette=PAL_ELECTRIC_CYAN_WHITE)
    add_unified_tree_ensemble(cues, bar_s(108), bar_e(109), "Spirals", EFF_TREE_SPIRAL_UP, PAL_CRIMSON_WHITE, star_palette=PAL_CRIMSON_WHITE)
    add_unified_tree_ensemble(cues, bar_s(110), bar_e(111), "Bars", EFF_BARS_UP_FAST, PAL_WALL_RED_BLUE, star_palette=PAL_ELECTRIC_CYAN_WHITE)
    add_unified_tree_ensemble(cues, bar_s(112), bar_e(113), "Spirals", EFF_TREE_SPIRAL_DN, PAL_ELECTRIC_CYAN_WHITE, star_palette=PAL_ELECTRIC_CYAN_WHITE)
    cues.append({"model": "Mason-Jar", "layer": 0, "name": "Meteors", "ref": EFF_METEORS_FAST, "palette": PAL_ELECTRIC_CYAN_WHITE, "start_ms": bar_s(106), "end_ms": bar_e(113)})

    hue_ring = [
        ["Front-Left-Lamp", "Front-Right-Lamp"],
        ["Back-Right-Lamp", "Back-Left-Lamp"],
        ["Ceiling-Fan-Lamp-1", "Ceiling-Fan-Lamp-2"],
        ["Tessaract-Lamp", "Counter-Lamp", "Mudroom-Lamp"],
    ]
    for b in range(106, 114):
        bs, be = bar_s(b), bar_e(b)
        grp = hue_ring[(b - 106) % len(hue_ring)]
        pal = PAL_HUE_CYAN_PULSE if (b % 2 == 0) else PAL_HUE_CRIMSON_WASH
        for lamp in grp:
            cues.append({"model": lamp, "layer": 0, "name": "On", "ref": EFF_ON_FADE_LONG, "palette": pal, "start_ms": bs, "end_ms": be})

    # ==================================================================
    # PART I: FINAL CHORUS — Bars 114-122 (226.21s - 244.20s)
    # Blue Quartet + Red Mason-Jar triumphant return + WALLS-ONLY flashing (114-117)
    # transitioning to fast 3D Wall Bars + 360-degree Current sweeps (118-122)!
    # ==================================================================
    add_wall_only_flashes(cues, kicks, snares, bar_s(114), bar_e(117), alternate_front_back=True)
    for b_idx, b in enumerate(range(118, 123)):
        add_room_current_sweep(cues, bar_s(b), 1900, palette=PAL_ELECTRIC_CYAN_WHITE if b_idx % 2 == 0 else PAL_WALL_RED_BLUE, reverse=(b_idx % 2 == 1))

    for b in range(114, 123):
        add_blue_quartet_bar(cues, b, bar_s(b), bar_e(b), end_clamp=bar_s(123), bright_star=True, include_mason=True)

    cues.append({"model": "Tree", "layer": 0, "name": "SingleStrand", "ref": EFF_CHASE_FAST_DOUBLE, "palette": 8, "start_ms": bar_s(114), "end_ms": bar_e(117)})
    cues.append({"model": "Tree", "layer": 0, "name": "Spirals", "ref": EFF_TREE_SPIRAL_UP, "palette": PAL_WALL_RED_BLUE, "start_ms": bar_s(118), "end_ms": bar_e(122)})
    cues.append({"model": "All-Hue", "layer": 0, "name": "Color Wash", "ref": REF_COLOR_WASH, "palette": PAL_HUE_CRIMSON_WASH, "start_ms": bar_s(114), "end_ms": bar_e(117)})
    cues.append({"model": "All-Hue", "layer": 0, "name": "Color Wash", "ref": REF_COLOR_WASH, "palette": PAL_HUE_CYAN_PULSE, "start_ms": bar_s(118), "end_ms": bar_e(120)})
    cues.append({"model": "All-Hue", "layer": 0, "name": "Color Wash", "ref": REF_COLOR_WASH, "palette": PAL_HUE_CRIMSON_WASH, "start_ms": bar_s(121), "end_ms": bar_e(122)})

    # ==================================================================
    # PART J: GRAND FINALE — Bars 123-130 (244.20s - 260.20s)
    # Wall-only Lightning & Wall-only Drum Flashes while Tree+Trunk+Star blaze,
    # finishing with the 2nd (and final) 1s full-room Strobe at 4:17-4:18!
    # ==================================================================
    # Bar 123 (244.2-246.2s): Wall-only Lightning + unified Tree+Trunk+Star + Hue Shimmer
    for wmodel in WALL_MODELS:
        cues.append({"model": wmodel, "layer": 0, "name": "Lightning", "ref": EFF_LIGHTNING, "palette": PAL_CRIMSON_WHITE, "start_ms": bar_s(123), "end_ms": bar_e(123)})
    add_unified_tree_ensemble(cues, bar_s(123), bar_e(123), "Bars", EFF_BARS_UP_FAST, PAL_ELECTRIC_CYAN_WHITE, star_palette=PAL_ELECTRIC_CYAN_WHITE)
    cues.append({"model": "All-Hue", "layer": 0, "name": "Shimmer", "ref": REF_SHIMMER, "palette": PAL_HUE_CYAN_PULSE, "start_ms": bar_s(123), "end_ms": bar_e(123)})

    # Bars 124-127: WALLS-ONLY drum flashes (both walls!) while Tree+Trunk+Star blaze & Wreath flicks Beat-3!
    add_wall_only_flashes(cues, kicks, snares, bar_s(124), bar_e(127), alternate_front_back=False)
    add_unified_tree_ensemble(cues, bar_s(124), bar_e(127), "Spirals", EFF_TREE_SPIRAL_UP, PAL_WALL_RED_BLUE, star_palette=PAL_CRIMSON_WHITE)
    for b in range(124, 128):
        add_wreath_whip_bar(cues, b, bar_s(b), bar_e(b), bar_e(127))
        add_mason_jar_bar(cues, bar_s(b), bar_e(127))
        grp = FRONT_LAMPS if (b % 2 == 0) else BACK_LAMPS
        for lamp in grp:
            cues.append({"model": lamp, "layer": 0, "name": "On", "ref": EFF_ON_FADE_LONG, "palette": PAL_HUE_CRIMSON_WASH if b % 2 == 0 else PAL_HUE_CYAN_PULSE, "start_ms": bar_s(b), "end_ms": bar_e(b)})

    # Bars 128-129 (254.2-258.2s): Final Climax — fast 3D wall Bars + blue quartet + continuous whip + final 1s Strobe!
    cues.append({"model": "Columns", "layer": 0, "name": "Bars", "ref": EFF_BARS_UP_FAST, "palette": PAL_WALL_RED_BLUE, "start_ms": bar_s(128), "end_ms": bar_e(129)})
    for top_w in ("Front-Wall-Top", "Window-Top", "Back-Wall-Top"):
        cues.append({"model": top_w, "layer": 0, "name": "Bars", "ref": EFF_BARS_LR_FAST, "palette": PAL_ELECTRIC_CYAN_WHITE, "start_ms": bar_s(128), "end_ms": bar_e(129)})
    for b in (128, 129):
        add_blue_quartet_bar(cues, b, bar_s(b), bar_e(b), end_clamp=bar_e(129), bright_star=True, include_mason=True)
    cues.append({"model": "Tree", "layer": 0, "name": "Spirals", "ref": EFF_TREE_SPIRAL_UP, "palette": 2, "start_ms": bar_s(128), "end_ms": bar_e(129)})
    cues.append({"model": "All-LEDs", "layer": 1, "name": "Strobe", "ref": REF_STROBE, "palette": 2, "start_ms": bar_s(129) + 1000, "end_ms": bar_e(129)})
    cues.append({"model": "All-Hue", "layer": 0, "name": "Color Wash", "ref": REF_COLOR_WASH, "palette": PAL_HUE_CRIMSON_WASH, "start_ms": bar_s(128), "end_ms": bar_s(129)})
    cues.append({"model": "All-Hue", "layer": 0, "name": "On", "ref": EFF_ON_FADE_LONG, "palette": PAL_HUE_CYAN_PULSE, "start_ms": bar_s(129), "end_ms": bar_e(129)})

    # Bar 130 (258.2-260.2s): Final crashing chord decay!
    cues.append({"model": "All-LEDs", "layer": 0, "name": "On", "ref": REF_ON_DECAY, "palette": 2, "start_ms": bar_s(130), "end_ms": bar_e(130)})
    cues.append({"model": "All-Hue", "layer": 0, "name": "On", "ref": EFF_ON_FADE_LONG, "palette": PAL_HUE_BLUE_WASH, "start_ms": bar_s(130), "end_ms": bar_e(130)})

    # ==================================================================
    # PART K: LIVE APPLAUSE OUTRO — Bars 131-137 (260.20s - 273.20s)
    # ==================================================================
    outro_end = min(duration_ms - 100, 273200)
    cues.append({"model": "All-Hue", "layer": 0, "name": "Snowstorm", "ref": REF_SNOWSTORM, "palette": 10, "start_ms": bar_e(130), "end_ms": outro_end})
    cues.append({"model": "All-LEDs", "layer": 0, "name": "Twinkle", "ref": EFF_TWINKLE_OUTRO, "palette": PAL_OUTRO_TWINKLE, "start_ms": bar_e(130), "end_ms": outro_end})

    return cues


def remove_user_slow_red_bar50(editor: XsqEditor) -> int:
    """Remove Ethan's 4 original slow red Spirals at 98.16-100.40s (as requested)."""
    targets = {"Front-Wall-Left", "Front-Wall-Right", "Front-Wall-Top", "Window-Top"}
    removed = 0
    for el in editor.elem_effects_el.findall("Element"):
        if el.attrib.get("type") == "model" and el.attrib.get("name") in targets:
            for layer in el.findall("EffectLayer"):
                for ef in list(layer.findall("Effect")):
                    if ef.attrib.get("name") == "Spirals" and int(ef.attrib["startTime"]) >= 98000:
                        layer.remove(ef)
                        removed += 1
    return removed


def main() -> None:
    proj = Path("/mnt/c/Users/ethan/Projects/LightAutomation")
    work = proj / "stem2xlights" / "work" / "the_current"
    xlights_dir = Path("/mnt/c/Users/ethan/Documents/xLights")
    xsq_path = xlights_dir / "The Current (Blue Man Group - The Complex Rock Tour Live - 09of14).xsq"
    orig_backup = xlights_dir / "The Current (Blue Man Group - The Complex Rock Tour Live - 09of14).backup_20261211_234549.xsq"
    base_xsq = orig_backup if orig_backup.exists() else xsq_path

    analysis = json.loads((work / "analysis.json").read_text(encoding="utf-8"))
    cues = compose_cues(analysis)

    cues_path = work / "the_current_cues.json"
    cues_path.write_text(json.dumps({"cues": cues}, indent=2), encoding="utf-8")
    print(f"[compose_the_current] Generated {len(cues)} cues from base '{base_xsq.name}'")

    editor = XsqEditor(base_xsq)
    n_removed = remove_user_slow_red_bar50(editor)
    print(f"[compose_the_current] Removed {n_removed} slow red Bar-50 wall Spirals as requested")
    n_added = editor.add_cues(cues, protect_before_ms=48000)
    editor.add_stem_timing_tracks(analysis)
    editor.save(xsq_path, backup=False)
    print(f"[compose_the_current] Wrote {n_added} new effects + 6 stem timing tracks into {xsq_path.name}")


if __name__ == "__main__":
    main()
