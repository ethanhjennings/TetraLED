#!/usr/bin/env python3
"""Compose 'The Current' (Blue Man Group) in Ethan's exact xLights style using extracted Demucs stems.

Key design principles:
1. Preserves 100% of Ethan's original 291 effects untouched (loads cleanly from his original backup).
2. Resumes and continues his iconic repetitive blue-light rhythmic quartet:
   - Tree-Trunk (1s electric blue-white On decay on Beat 1)
   - Star       (1s electric blue-white On decay on Beat 4 / +1.5s)
   - Periodic-Table (3-hit white -> blue -> blue pattern at +0.50s / +0.76s / +1.50s)
   - Wreath     (200ms alternating Left/Right electric Shockwave pair on Beat 3, expanding
                 to continuous 200ms Shockwaves on PVC/synth showcase spans)
   across EVERY section where that exact groove appears in the isolated stems:
   - Bars 34-44  ( 66.2s -  88.2s) Verse 1B + Pre-Chorus 1 (VrsDrm corr = 0.98-1.00!)
   - Bars 69-85  (136.2s - 170.2s) Verse 2  + Pre-Chorus 2 (VrsDrm corr = 0.97-1.00!)
   - Bars 114-122(226.2s - 244.2s) Final Chorus blue-groove payoff (VrsDrm corr = 0.90-0.93!)
3. Layers creative spatial choreography across the rest of the room (6 wall strips, Columns,
   Tree, Mason-Jar 3D cube, and all 9 Philips Hue lamps): 360-degree electric "Current" room
   sweeps, counter-rotating Spirals, 3D Bars, Fire, Pinwheel, Lightning arcs, Meteors, Ripple,
   Strobe climaxes, and bookended Snowstorm + Twinkle outro.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List

from xsq_builder import XsqEditor

# ------------------------------------------------------------------
# Extended Palettes matching Ethan's electric blue / cyan / crimson-white language
# ------------------------------------------------------------------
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
    "C_SLIDER_Brightness=80,C_SLIDER_SparkleFrequency=0"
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
PAL_WALL_RED_BLUE = (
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
PAL_ELECTRIC_CYAN_WHITE = (
    "C_BUTTON_Palette1=#ffffff,C_BUTTON_Palette2=#0080ff,"
    "C_BUTTON_Palette3=Active=TRUE|Id=ID_BUTTON_Palette3|Values=x=0.000^c=#ffffff;x=0.480^c=#0080ff;x=0.990^c=#000000|,"
    "C_BUTTON_Palette4=#00ffff,C_BUTTON_Palette5=#ff0000,C_BUTTON_Palette6=#000000,"
    "C_BUTTON_Palette7=#00ffff,C_BUTTON_Palette8=#ff00ff,"
    "C_CHECKBOXBRIGHTNESSLEVEL=0,C_CHECKBOX_Chroma=0,C_CHECKBOX_MusicSparkles=0,"
    "C_CHECKBOX_Palette1=1,C_CHECKBOX_Palette2=1,C_CHECKBOX_Palette3=0,C_CHECKBOX_Palette4=1,"
    "C_CHECKBOX_Palette5=0,C_CHECKBOX_Palette6=0,C_CHECKBOX_Palette7=0,C_CHECKBOX_Palette8=0,"
    "C_SLIDER_Brightness=130,C_SLIDER_SparkleFrequency=0"
)
PAL_ELECTRIC_SUBTLE = (
    "C_BUTTON_Palette1=#ffffff,C_BUTTON_Palette2=#0080ff,"
    "C_BUTTON_Palette3=Active=TRUE|Id=ID_BUTTON_Palette3|Values=x=0.000^c=#ffffff;x=0.480^c=#0080ff;x=0.990^c=#000000|,"
    "C_BUTTON_Palette4=#00ffff,C_BUTTON_Palette5=#ff0000,C_BUTTON_Palette6=#000000,"
    "C_BUTTON_Palette7=#00ffff,C_BUTTON_Palette8=#ff00ff,"
    "C_CHECKBOXBRIGHTNESSLEVEL=0,C_CHECKBOX_Chroma=0,C_CHECKBOX_MusicSparkles=0,"
    "C_CHECKBOX_Palette1=0,C_CHECKBOX_Palette2=1,C_CHECKBOX_Palette3=0,C_CHECKBOX_Palette4=1,"
    "C_CHECKBOX_Palette5=0,C_CHECKBOX_Palette6=0,C_CHECKBOX_Palette7=0,C_CHECKBOX_Palette8=0,"
    "C_SLIDER_Brightness=38,C_SLIDER_SparkleFrequency=0"
)
PAL_CRIMSON_FIRE = (
    "C_BUTTON_Palette1=#ffffff,C_BUTTON_Palette2=#ff0000,"
    "C_BUTTON_Palette3=#ff4500,C_BUTTON_Palette4=#0080ff,C_BUTTON_Palette5=#ffff00,"
    "C_BUTTON_Palette6=#000000,C_BUTTON_Palette7=#00ffff,C_BUTTON_Palette8=#ff00ff,"
    "C_CHECKBOXBRIGHTNESSLEVEL=0,C_CHECKBOX_Chroma=0,C_CHECKBOX_MusicSparkles=0,"
    "C_CHECKBOX_Palette1=1,C_CHECKBOX_Palette2=1,C_CHECKBOX_Palette3=1,C_CHECKBOX_Palette4=0,"
    "C_CHECKBOX_Palette5=0,C_CHECKBOX_Palette6=0,C_CHECKBOX_Palette7=0,C_CHECKBOX_Palette8=0,"
    "C_SLIDER_Brightness=145,C_SLIDER_SparkleFrequency=0"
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

# ------------------------------------------------------------------
# Creative EffectDB Presets (matching Ethan's style + smooth Blur=2 chases,
# 3D Bars, Pinwheel, Meteors, Lightning, Ripple, Fire, and Spirals)
# ------------------------------------------------------------------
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
    "E_CHECKBOX_Chase_Group_All=1,E_CHOICE_Chase_Type1=Left-Right,E_CHOICE_Fade_Type=Head and Tail,"
    "E_CHOICE_SingleStrand_Colors=Palette,E_CHOICE_SingleStrand_FX=Chase,"
    "E_CHOICE_SingleStrand_FX_Palette=Default,E_CHOICE_SingleStrand_TimingTrack=,"
    "E_CHOICE_Skips_Direction=Left,E_NOTEBOOK_SSEFFECT_TYPE=Chase,E_SLIDER_Color_Mix1=24,"
    "E_SLIDER_FX_Intensity=128,E_SLIDER_FX_Speed=128,E_SLIDER_Number_Chases=1,"
    "E_SLIDER_Skips_Advance=0,E_SLIDER_Skips_BandSize=1,E_SLIDER_Skips_SkipSize=1,"
    "E_SLIDER_Skips_StartPos=1,E_TEXTCTRL_Chase_Offset=0.0,E_TEXTCTRL_Chase_Rotations=1.0,"
    "T_CHECKBOX_Canvas=0,T_CHECKBOX_LayerMorph=0,T_CHOICE_LayerMethod=Normal,"
    "T_SLIDER_Blur=2,T_SLIDER_EffectLayerMix=0"
)
EFF_CHASE_RL_SMOOTH = (
    "E_CHECKBOX_Chase_Group_All=1,E_CHOICE_Chase_Type1=Right-Left,E_CHOICE_Fade_Type=Head and Tail,"
    "E_CHOICE_SingleStrand_Colors=Palette,E_CHOICE_SingleStrand_FX=Chase,"
    "E_CHOICE_SingleStrand_FX_Palette=Default,E_CHOICE_SingleStrand_TimingTrack=,"
    "E_CHOICE_Skips_Direction=Left,E_NOTEBOOK_SSEFFECT_TYPE=Chase,E_SLIDER_Color_Mix1=24,"
    "E_SLIDER_FX_Intensity=128,E_SLIDER_FX_Speed=128,E_SLIDER_Number_Chases=1,"
    "E_SLIDER_Skips_Advance=0,E_SLIDER_Skips_BandSize=1,E_SLIDER_Skips_SkipSize=1,"
    "E_SLIDER_Skips_StartPos=1,E_TEXTCTRL_Chase_Offset=0.0,E_TEXTCTRL_Chase_Rotations=1.0,"
    "T_CHECKBOX_Canvas=0,T_CHECKBOX_LayerMorph=0,T_CHOICE_LayerMethod=Normal,"
    "T_SLIDER_Blur=2,T_SLIDER_EffectLayerMix=0"
)
EFF_CHASE_FAST_DOUBLE = (
    "E_CHECKBOX_Chase_Group_All=1,E_CHOICE_Chase_Type1=Left-Right,E_CHOICE_Fade_Type=Head and Tail,"
    "E_CHOICE_SingleStrand_Colors=Palette,E_CHOICE_SingleStrand_FX=Chase,"
    "E_CHOICE_SingleStrand_FX_Palette=Default,E_CHOICE_SingleStrand_TimingTrack=,"
    "E_CHOICE_Skips_Direction=Left,E_NOTEBOOK_SSEFFECT_TYPE=Chase,E_SLIDER_Color_Mix1=18,"
    "E_SLIDER_FX_Intensity=128,E_SLIDER_FX_Speed=128,E_SLIDER_Number_Chases=2,"
    "E_SLIDER_Skips_Advance=0,E_SLIDER_Skips_BandSize=1,E_SLIDER_Skips_SkipSize=1,"
    "E_SLIDER_Skips_StartPos=1,E_TEXTCTRL_Chase_Offset=0.0,E_TEXTCTRL_Chase_Rotations=2.0,"
    "T_CHECKBOX_Canvas=0,T_CHECKBOX_LayerMorph=0,T_CHOICE_LayerMethod=Normal,"
    "T_SLIDER_Blur=2,T_SLIDER_EffectLayerMix=0"
)
EFF_BARS_UP_3D = (
    "E_CHECKBOX_Bars_3D=1,E_CHECKBOX_Bars_Gradient=1,E_CHECKBOX_Bars_Highlight=0,"
    "E_CHOICE_Bars_Direction=up,E_SLIDER_Bars_BarCount=2,E_TEXTCTRL_Bars_Cycles=2.5,"
    "T_CHECKBOX_Canvas=0,T_CHECKBOX_LayerMorph=0,T_CHOICE_LayerMethod=Normal,"
    "T_SLIDER_Blur=2,T_SLIDER_EffectLayerMix=0"
)
EFF_BARS_LR_3D = (
    "E_CHECKBOX_Bars_3D=1,E_CHECKBOX_Bars_Gradient=1,E_CHECKBOX_Bars_Highlight=1,"
    "E_CHOICE_Bars_Direction=Right,E_SLIDER_Bars_BarCount=3,E_TEXTCTRL_Bars_Cycles=3.0,"
    "T_CHECKBOX_Canvas=0,T_CHECKBOX_LayerMorph=0,T_CHOICE_LayerMethod=Normal,"
    "T_SLIDER_Blur=2,T_SLIDER_EffectLayerMix=0"
)
EFF_PINWHEEL_FAST = (
    "E_CHECKBOX_Pinwheel_Rotation=1,E_CHOICE_Pinwheel_3D=3D,E_CHOICE_Pinwheel_Style=New Render Method,"
    "E_SLIDER_Pinwheel_ArmSize=70,E_SLIDER_Pinwheel_Arms=4,E_SLIDER_Pinwheel_Offset=0,"
    "E_SLIDER_Pinwheel_Speed=18,E_SLIDER_Pinwheel_Thickness=35,E_SLIDER_Pinwheel_Twist=120,"
    "E_SLIDER_PinwheelXC=0,E_SLIDER_PinwheelYC=0,"
    "T_CHECKBOX_Canvas=0,T_CHECKBOX_LayerMorph=0,T_CHOICE_LayerMethod=Normal,T_SLIDER_EffectLayerMix=0"
)
EFF_METEORS_ELECTRIC = (
    "E_CHOICE_Meteors_Effect=Left,E_CHOICE_Meteors_Type=Palette,"
    "E_SLIDER_Meteors_Count=18,E_SLIDER_Meteors_Length=32,E_SLIDER_Meteors_Speed=22,"
    "E_SLIDER_Meteors_Swirl_Intensity=0,"
    "T_CHECKBOX_Canvas=0,T_CHECKBOX_LayerMorph=0,T_CHOICE_LayerMethod=Normal,T_SLIDER_EffectLayerMix=0"
)
EFF_METEORS_SUBTLE = (
    "E_CHOICE_Meteors_Effect=Down,E_CHOICE_Meteors_Type=Palette,"
    "E_SLIDER_Meteors_Count=10,E_SLIDER_Meteors_Length=22,E_SLIDER_Meteors_Speed=12,"
    "E_SLIDER_Meteors_Swirl_Intensity=0,"
    "T_CHECKBOX_Canvas=0,T_CHECKBOX_LayerMorph=0,T_CHOICE_LayerMethod=Normal,T_SLIDER_EffectLayerMix=0"
)
EFF_LIGHTNING = (
    "E_CHECKBOX_ForkedLightning=1,E_CHOICE_Lightning_Direction=Up,"
    "E_SLIDER_Lightning_BOTX=0,E_SLIDER_Lightning_BOTY=-50,E_SLIDER_Lightning_TopX=0,"
    "E_SLIDER_Lightning_TopY=50,E_SLIDER_Number_Bolts=16,E_SLIDER_Number_Segments=8,"
    "T_CHECKBOX_Canvas=0,T_CHECKBOX_LayerMorph=0,T_CHOICE_LayerMethod=Normal,T_SLIDER_EffectLayerMix=0"
)
EFF_FIRE_ROCK = (
    "E_CHECKBOX_Fire_GrowWithMusic=0,E_CHOICE_Fire_Location=Bottom,"
    "E_SLIDER_Fire_Height=75,E_SLIDER_Fire_HueShift=0,E_TEXTCTRL_Fire_GrowthCycles=1.5,"
    "T_CHECKBOX_Canvas=0,T_CHECKBOX_LayerMorph=0,T_CHOICE_LayerMethod=Normal,T_SLIDER_EffectLayerMix=0"
)
EFF_RIPPLE_RING = (
    "E_CHECKBOX_Ripple3D=1,E_CHOICE_Ripple_Draw_Style=Old,E_CHOICE_Ripple_Movement=Explode,"
    "E_CHOICE_Ripple_Object_To_Draw=Circle,E_SLIDER_Ripple_Points=5,E_SLIDER_Ripple_Rotation=0,"
    "E_SLIDER_Ripple_Thickness=20,E_TEXTCTRL_Ripple_Cycles=4.0,"
    "T_CHECKBOX_Canvas=0,T_CHECKBOX_LayerMorph=0,T_CHOICE_LayerMethod=Normal,T_SLIDER_EffectLayerMix=0"
)
EFF_ON_FADE_LONG = (
    "E_TEXTCTRL_Eff_On_End=0,E_TEXTCTRL_Eff_On_Start=100,"
    "T_CHECKBOX_Canvas=0,T_CHECKBOX_LayerMorph=0,T_CHOICE_LayerMethod=Normal,"
    "T_SLIDER_EffectLayerMix=0,T_TEXTCTRL_Fadein=0.08,T_TEXTCTRL_Fadeout=0.60"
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

# Existing EffectDB ref indices from Ethan's original .xsq:
REF_TWINKLE_CANVAS = 0
REF_ON_DECAY = 1
REF_STROBE = 2
REF_TWINKLE = 3
REF_SPIRAL_B1 = 4
REF_SPIRAL_B2 = 5
REF_SPIRAL_B3 = 6
REF_SPIRAL_B4 = 7
REF_SPIRAL_B5 = 8
REF_SPIRAL_B6 = 9
REF_CHASE_COLS = 10
REF_SHIMMER = 11
REF_SNOWSTORM = 12
REF_WALL_SPIRAL_BLEND = 13
REF_WALL_SPIRAL = 14
REF_COLOR_WASH = 15
REF_CHASE_TREE = 17
REF_WALL_SPIRAL_3D = 18
REF_SHOCK_R = 20
REF_SHOCK_L = 21

FRONT_LAMPS = ["Front-Left-Lamp", "Front-Right-Lamp"]
BACK_LAMPS = ["Back-Left-Lamp", "Back-Right-Lamp"]
SIDE_LAMPS = ["Tessaract-Lamp", "Counter-Lamp", "Ceiling-Fan-Lamp-1", "Ceiling-Fan-Lamp-2", "Mudroom-Lamp"]
WALL_MODELS = ["Front-Wall-Left", "Front-Wall-Right", "Front-Wall-Top", "Window-Top", "Back-Wall-Top", "Back-Wall-Right"]
CEILING_LOOP = ["Front-Wall-Left", "Front-Wall-Top", "Front-Wall-Right", "Window-Top", "Back-Wall-Top", "Back-Wall-Right"]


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


def add_blue_quartet_bar(
    cues: List[Dict[str, Any]],
    bs: int,
    be: int,
    end_clamp: int,
    wreath_continuous: bool = False,
    bright_star: bool = False,
    include_mason: bool = False,
) -> None:
    """Ethan's iconic repetitive blue-light rhythmic quartet for one 2-second bar:
    - Tree-Trunk:     Beat 1 (bs+0 .. bs+1000), Palette 18 (electric blue-white decay)
    - Star:           Beat 4 (bs+1500 .. bs+2500), Palette 18 (or 17 bright)
    - Periodic-Table: 3-hit pattern (+500 white, +760 blue, +1500 blue) Palettes 14/15/16
    - Wreath:         Beat 3 Left/Right 200ms Shockwave pair (+1030/+1230), or continuous 200ms
    - Mason-Jar (opt): Ethan's exact 6-hit syncopated staccato Color Wash bar
    """
    # 1. Tree-Trunk (Beat 1)
    cues.append({
        "model": "Tree-Trunk", "layer": 0, "name": "On", "ref": REF_ON_DECAY,
        "palette": 18, "start_ms": bs, "end_ms": min(end_clamp, bs + 1000),
    })

    # 2. Star (Beat 4, +1500ms)
    if bs + 1500 < end_clamp:
        cues.append({
            "model": "Star", "layer": 0, "name": "On", "ref": REF_ON_DECAY,
            "palette": 17 if bright_star else 18,
            "start_ms": bs + 1500, "end_ms": min(end_clamp, bs + 2500),
        })

    # 3. Periodic-Table (3-hit white -> blue -> blue)
    if bs + 760 <= end_clamp:
        cues.append({"model": "Periodic-Table", "layer": 0, "name": "On", "ref": REF_ON_DECAY, "palette": 14, "start_ms": bs + 500, "end_ms": bs + 760})
    if bs + 1500 <= end_clamp:
        cues.append({"model": "Periodic-Table", "layer": 0, "name": "On", "ref": REF_ON_DECAY, "palette": 15, "start_ms": bs + 760, "end_ms": bs + 1500})
    if bs + 1760 <= end_clamp:
        cues.append({"model": "Periodic-Table", "layer": 0, "name": "On", "ref": REF_ON_DECAY, "palette": 16, "start_ms": bs + 1500, "end_ms": min(end_clamp, bs + 1760)})

    # 4. Wreath (alternating Left/Right 200ms electric blue-cyan Shockwaves)
    if wreath_continuous:
        add_wreath_shockwaves(cues, bs, min(be, end_clamp), bright=True)
    else:
        w1 = bs + 1030
        if w1 + 400 <= end_clamp:
            cues.append({"model": "Wreath", "layer": 0, "name": "Shockwave", "ref": REF_SHOCK_L, "palette": 24, "start_ms": w1, "end_ms": w1 + 200})
            cues.append({"model": "Wreath", "layer": 0, "name": "Shockwave", "ref": REF_SHOCK_R, "palette": 25, "start_ms": w1 + 200, "end_ms": w1 + 400})

    # 5. Mason-Jar (optional Verse syncopated 6-hit groove)
    if include_mason:
        add_mason_jar_bar(cues, bs, end_clamp)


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


def add_wreath_shockwaves(cues: List[Dict[str, Any]], start_ms: int, end_ms: int, bright: bool = True) -> None:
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


def add_room_current_sweep(
    cues: List[Dict[str, Any]],
    start_ms: int,
    total_dur_ms: int,
    palette: Any = 8,
    reverse: bool = False,
) -> None:
    """Creative spatial effect: shoots a continuous electric 'Current' pulse sequentially
    around all 6 wall strips in 3D room order (clockwise or counter-clockwise)!"""
    order = list(reversed(CEILING_LOOP)) if reverse else CEILING_LOOP
    seg = max(160, total_dur_ms // len(order))
    overlap = min(140, seg // 2)
    chase_ref = EFF_CHASE_RL_SMOOTH if reverse else EFF_CHASE_LR_SMOOTH
    for i, m in enumerate(order):
        s = start_ms + i * seg
        e = min(start_ms + total_dur_ms + 80, s + seg + overlap)
        cues.append({
            "model": m, "layer": 0, "name": "SingleStrand",
            "ref": chase_ref, "palette": palette, "start_ms": s, "end_ms": e,
        })


def add_drop_all_leds_hits(
    cues: List[Dict[str, Any]],
    kicks: List[Dict[str, Any]],
    snares: List[Dict[str, Any]],
    start_ms: int,
    end_ms: int,
    include_hue: bool = True,
) -> None:
    """Ethan's signature Drop motif: 120ms Brightness=209 All-LEDs On decays synced to Kick & Snare."""
    events: List[tuple[int, str, float]] = []
    for h in pick_hits(kicks, start_ms, end_ms, min_strength=0.36, min_gap_ms=140):
        events.append((h["ms"], "kick", h["strength"]))
    for h in pick_hits(snares, start_ms, end_ms, min_strength=0.42, min_gap_ms=150):
        events.append((h["ms"], "snare", h["strength"]))
    events.sort(key=lambda x: x[0])

    dedup: List[tuple[int, str, float]] = []
    for ms, kind, st in events:
        if dedup and (ms - dedup[-1][0]) < 130:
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
        if include_hue and st >= 0.46:
            grp = hue_zones[idx % len(hue_zones)]
            h_pal = PAL_HUE_CRIMSON_WASH if kind == "kick" else PAL_HUE_CYAN_PULSE
            for lamp in grp:
                cues.append({
                    "model": lamp, "layer": 0, "name": "On", "ref": REF_ON_DECAY,
                    "palette": h_pal, "start_ms": ms, "end_ms": min(end_ms, ms + 280),
                })


def add_chorus_walls(
    cues: List[Dict[str, Any]],
    bars: List[Dict[str, Any]],
    bar_start: int,
    bar_end: int,
    palette_main: Any = 11,
    palette_alt: Any = PAL_WALL_RED_BLUE,
    fast: bool = False,
    min_start_ms: int = 100400,
) -> None:
    chunk = 2
    for b_idx in range(bar_start, bar_end + 1, chunk):
        s_ms = max(min_start_ms, bars[b_idx - 1]["start_ms"])
        e_idx = min(bar_end, b_idx + chunk - 1)
        e_ms = bars[e_idx - 1]["end_ms"]
        if e_ms <= s_ms:
            continue
        alt = ((b_idx - bar_start) // chunk) % 2 == 1
        pal = palette_alt if alt else palette_main
        ref_fwd = EFF_SPIRAL_FAST if fast else REF_WALL_SPIRAL_3D
        ref_rev = EFF_SPIRAL_REV
        for wi, wmodel in enumerate(WALL_MODELS):
            use_rev = (wi % 2 == 1) ^ alt
            cues.append({
                "model": wmodel, "layer": 0, "name": "Spirals",
                "ref": ref_rev if use_rev else ref_fwd,
                "palette": pal, "start_ms": s_ms, "end_ms": e_ms,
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
    # PART A0: FILL MASON-JAR GAP IN VERSE 1 (Bars 25-31: 48.19s - 62.20s)
    # Ethan's original Mason-Jar stopped at 48.02s; continue seamlessly to the 62.2s break!
    # ==================================================================
    for b in range(25, 32):
        add_mason_jar_bar(cues, bar_s(b), bar_e(31))

    # ==================================================================
    # PART A: RESUME BLUE QUARTET AT 1:06 (Bars 34-44: 66.21s - 88.19s!)
    # (Ethan's existing 66.17s Mason-Jar, 68.95s Columns Shimmer, and
    #  78.17-90.30s All-LEDs Spirals are untouched — XsqEditor auto-avoids them!)
    # ==================================================================
    for b in range(34, 45):
        bs, be = bar_s(b), bar_e(b)
        # Bar 34 Mason-Jar is already hand-sequenced by Ethan; continue Mason-Jar across Bars 35-44!
        add_blue_quartet_bar(
            cues, bs, be, end_clamp=bar_e(44),
            wreath_continuous=(b in (37, 38)),  # High PVC/Other energy (0.54/0.43) on Bars 37-38!
            bright_star=False,
            include_mason=(35 <= b <= 44),
        )

    # Creative Verse 1B vocal layer (Bars 36 & 38: 70.2-72.2s and 74.2-76.2s)
    for b_idx, b in enumerate((36, 38)):
        bs, be = bar_s(b), bar_e(b)
        chase_ref = EFF_CHASE_RL_SMOOTH if b_idx == 0 else EFF_CHASE_LR_SMOOTH
        cues.append({"model": "Columns", "layer": 0, "name": "SingleStrand", "ref": chase_ref, "palette": 8, "start_ms": bs, "end_ms": be - 200})
        cues.append({"model": "Tree", "layer": 0, "name": "SingleStrand", "ref": chase_ref, "palette": 19, "start_ms": bs + 110, "end_ms": be - 90})
        # Subtle electric "current" sweeping across the upper walls on Verse 1B vocals
        add_room_current_sweep(cues, bs, 1800, palette=PAL_ELECTRIC_SUBTLE, reverse=(b_idx == 1))
        for lamp in (FRONT_LAMPS if b_idx == 0 else BACK_LAMPS):
            cues.append({"model": lamp, "layer": 0, "name": "On", "ref": EFF_ON_FADE_LONG, "palette": PAL_HUE_BLUE_WASH, "start_ms": bs, "end_ms": be})

    # Pre-Chorus 1 (78.2s - 90.2s): subtle Hue swell riding underneath Ethan's accelerating All-LEDs Spirals
    cues.append({"model": "All-Hue", "layer": 0, "name": "Color Wash", "ref": REF_COLOR_WASH, "palette": PAL_HUE_BLUE_WASH, "start_ms": bar_s(40), "end_ms": bar_s(43)})
    cues.append({"model": "All-Hue", "layer": 0, "name": "Color Wash", "ref": REF_COLOR_WASH, "palette": PAL_HUE_CRIMSON_WASH, "start_ms": bar_s(43), "end_ms": bar_e(45)})

    # ==================================================================
    # PART B: CHORUS 1 — Bars 51-64 (100.40s - 128.19s)
    # ==================================================================
    # Bars 51-54: Continue Ethan's Bar 50 crimson Wall Spirals across all 6 walls
    add_chorus_walls(cues, bars, 51, 54, palette_main=11, palette_alt=PAL_WALL_RED_BLUE, fast=False)
    # Bars 55-58 (108.2-116.2s): Creative 360-degree room "Current" sweeps on every 2 bars!
    add_room_current_sweep(cues, bar_s(55), 3600, palette=PAL_ELECTRIC_CYAN_WHITE, reverse=False)
    add_room_current_sweep(cues, bar_s(57), 3600, palette=PAL_WALL_RED_BLUE, reverse=True)
    # Bars 59-62 (116.2-124.2s): 3D climbing Bars on Columns + fast red/blue Spirals on upper walls!
    cues.append({"model": "Columns", "layer": 0, "name": "Bars", "ref": EFF_BARS_UP_3D, "palette": PAL_WALL_RED_BLUE, "start_ms": bar_s(59), "end_ms": bar_e(62)})
    for top_w in ("Front-Wall-Top", "Window-Top", "Back-Wall-Top"):
        cues.append({"model": top_w, "layer": 0, "name": "Bars", "ref": EFF_BARS_LR_3D, "palette": PAL_CRIMSON_FIRE, "start_ms": bar_s(59), "end_ms": bar_e(62)})

    # Tree Pinwheel on Chorus 1 guitar/vocal peaks + Mason-Jar Cube Meteors!
    cues.append({"model": "Tree", "layer": 0, "name": "Pinwheel", "ref": EFF_PINWHEEL_FAST, "palette": PAL_WALL_RED_BLUE, "start_ms": bar_s(51), "end_ms": bar_e(54)})
    cues.append({"model": "Tree", "layer": 0, "name": "Bars", "ref": EFF_BARS_UP_3D, "palette": PAL_ELECTRIC_CYAN_WHITE, "start_ms": bar_s(55), "end_ms": bar_e(58)})
    cues.append({"model": "Tree", "layer": 0, "name": "Fire", "ref": EFF_FIRE_ROCK, "palette": PAL_CRIMSON_FIRE, "start_ms": bar_s(59), "end_ms": bar_e(62)})
    cues.append({"model": "Mason-Jar", "layer": 0, "name": "Meteors", "ref": EFF_METEORS_ELECTRIC, "palette": PAL_WALL_RED_BLUE, "start_ms": bar_s(59), "end_ms": bar_e(62)})

    # Props punch on exact Kick/Snare during Chorus 1 + Wreath Shockwaves on 111.4-113.6s PVC riff!
    for h in pick_hits(kicks, 100400, bar_e(62), min_strength=0.40, min_gap_ms=260):
        cues.append({"model": "Tree-Trunk", "layer": 0, "name": "On", "ref": REF_ON_DECAY, "palette": 18, "start_ms": h["ms"], "end_ms": h["ms"] + 220})
        if h["ms"] < bar_s(59):
            cues.append({"model": "Mason-Jar", "layer": 0, "name": "Color Wash", "ref": REF_COLOR_WASH, "palette": 1, "start_ms": h["ms"], "end_ms": h["ms"] + 160})
    for h in pick_hits(snares, 100400, bar_e(62), min_strength=0.44, min_gap_ms=280):
        cues.append({"model": "Star", "layer": 0, "name": "On", "ref": REF_ON_DECAY, "palette": 17, "start_ms": h["ms"], "end_ms": h["ms"] + 240})
        cues.append({"model": "Periodic-Table", "layer": 0, "name": "On", "ref": REF_ON_DECAY, "palette": 14, "start_ms": h["ms"], "end_ms": h["ms"] + 180})
    add_wreath_shockwaves(cues, 111400, 113600, bright=True)
    cues.append({"model": "Wreath", "layer": 0, "name": "Ripple", "ref": EFF_RIPPLE_RING, "palette": PAL_ELECTRIC_CYAN_WHITE, "start_ms": bar_s(59), "end_ms": bar_e(62)})

    # Vocal phrases in Chorus 1 -> glowing Hue room washes
    for sp in vocal_spans:
        s_ms, e_ms = max(100400, sp["start_ms"]), min(bar_e(62), sp["end_ms"])
        if e_ms - s_ms < 500 or s_ms >= bar_e(62):
            continue
        cues.append({"model": "All-Hue", "layer": 0, "name": "Color Wash", "ref": REF_COLOR_WASH, "palette": PAL_HUE_CRIMSON_WASH if sp["avg_energy"] >= 0.60 else PAL_HUE_BLUE_WASH, "start_ms": s_ms, "end_ms": e_ms})

    # Chorus 1 Climax — Bars 63-64 (124.20s - 128.19s, Mix=0.92!)
    cues.append({"model": "All-LEDs", "layer": 0, "name": "Spirals", "ref": EFF_SPIRAL_FAST, "palette": PAL_WALL_RED_BLUE, "start_ms": bar_s(63), "end_ms": bar_s(64)})
    cues.append({"model": "All-LEDs", "layer": 0, "name": "Strobe", "ref": REF_STROBE, "palette": 1, "start_ms": bar_s(64), "end_ms": bar_e(64)})
    cues.append({"model": "All-Hue", "layer": 0, "name": "On", "ref": EFF_ON_FADE_LONG, "palette": PAL_HUE_CYAN_PULSE, "start_ms": bar_s(63), "end_ms": bar_e(64)})

    # ==================================================================
    # PART C: HEAVY DRUM POST-CHORUS — Bars 65-68 (128.19s - 136.21s)
    # ==================================================================
    add_drop_all_leds_hits(cues, kicks, snares, bar_s(65), bar_e(68), include_hue=True)

    # ==================================================================
    # PART D: VERSE 2 — Bars 69-80 (136.21s - 160.19s)
    # Full repetitive Blue Quartet (VrsDrm = 0.97-1.00!) + creative sky/Hue ambience
    # ==================================================================
    pvc_heavy_v2 = set()
    for sp in other_spans:
        if sp["peak_energy"] >= 0.8:
            for b in range(69, 81):
                if not (bar_e(b) <= sp["start_ms"] or bar_s(b) >= sp["end_ms"]):
                    pvc_heavy_v2.add(b)

    for b in range(69, 81):
        bs, be = bar_s(b), bar_e(b)
        add_blue_quartet_bar(
            cues, bs, be, end_clamp=bar_e(85),
            wreath_continuous=(b in pvc_heavy_v2),
            bright_star=False,
            include_mason=True,
        )
        # Subtle alternating Front/Back Hue lamps breathing in electric blue
        lamp_pair = FRONT_LAMPS if (b % 2 == 0) else BACK_LAMPS
        for lamp in lamp_pair:
            cues.append({"model": lamp, "layer": 0, "name": "On", "ref": EFF_ON_FADE_LONG, "palette": PAL_HUE_BLUE_WASH, "start_ms": bs, "end_ms": min(be, bs + 1200)})

    # Creative Verse 2 ambience: subtle falling electric-blue Meteors along ceiling walls + cyan Snowstorm on side lamps
    cues.append({"model": "Back-Wall-Top", "layer": 0, "name": "Meteors", "ref": EFF_METEORS_SUBTLE, "palette": PAL_ELECTRIC_SUBTLE, "start_ms": bar_s(69), "end_ms": bar_e(80)})
    cues.append({"model": "Window-Top", "layer": 0, "name": "Meteors", "ref": EFF_METEORS_SUBTLE, "palette": PAL_ELECTRIC_SUBTLE, "start_ms": bar_s(69), "end_ms": bar_e(80)})
    for lamp in SIDE_LAMPS:
        cues.append({"model": lamp, "layer": 0, "name": "Snowstorm", "ref": REF_SNOWSTORM, "palette": 10, "start_ms": bar_s(69), "end_ms": bar_e(80)})

    # Verse 2 Vocals -> Ethan's Columns -> Tree (+110ms) cyan chases (with smooth Blur=2!)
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
    # Blue Quartet continues through Bars 81-85 (VrsDrm=0.98-0.99!) right
    # over accelerating All-LEDs Spirals -> Bar 86 13-snare Strobe explosion!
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
        add_blue_quartet_bar(cues, bs, be, end_clamp=bar_s(86), wreath_continuous=False, bright_star=(b >= 84), include_mason=True)
        cues.append({"model": "All-LEDs", "layer": 1, "name": "Spirals", "ref": sp_ref, "palette": sp_pal, "start_ms": bs, "end_ms": be})
        cues.append({"model": "All-Hue", "layer": 0, "name": "Color Wash", "ref": REF_COLOR_WASH, "palette": PAL_HUE_BLUE_WASH if b < 84 else PAL_HUE_CRIMSON_WASH, "start_ms": bs, "end_ms": be})

    # Bar 86 (170.19s - 172.19s): 13-snare roll + Gtr=0.99!
    cues.append({"model": "All-LEDs", "layer": 1, "name": "Spirals", "ref": REF_SPIRAL_B6, "palette": 7, "start_ms": bar_s(86), "end_ms": bar_s(86) + 1000})
    cues.append({"model": "All-LEDs", "layer": 0, "name": "Strobe", "ref": REF_STROBE, "palette": 1, "start_ms": bar_s(86) + 1000, "end_ms": bar_e(86)})
    cues.append({"model": "Columns", "layer": 0, "name": "Shimmer", "ref": REF_SHIMMER, "palette": 2, "start_ms": bar_s(86), "end_ms": bar_e(86)})
    cues.append({"model": "All-Hue", "layer": 0, "name": "On", "ref": REF_ON_DECAY, "palette": PAL_HUE_CYAN_PULSE, "start_ms": bar_s(86) + 1000, "end_ms": bar_e(86)})

    # ==================================================================
    # PART F: DROP 2 — Bars 87-90 (172.19s - 180.20s)
    # ==================================================================
    add_drop_all_leds_hits(cues, kicks, snares, bar_s(87), bar_e(90), include_hue=True)

    # ==================================================================
    # PART G: CHORUS 2 — Bars 91-105 (180.20s - 210.20s) "HIGH VOLTAGE"
    # ==================================================================
    # Bars 91-98: Crimson Fire shooting up Columns & Tree + counter-rotating upper wall Spirals!
    cues.append({"model": "Columns", "layer": 0, "name": "Fire", "ref": EFF_FIRE_ROCK, "palette": PAL_CRIMSON_FIRE, "start_ms": bar_s(91), "end_ms": bar_e(98)})
    for top_w in ("Front-Wall-Top", "Window-Top", "Back-Wall-Top"):
        cues.append({"model": top_w, "layer": 0, "name": "Spirals", "ref": REF_WALL_SPIRAL_3D, "palette": PAL_WALL_RED_BLUE, "start_ms": bar_s(91), "end_ms": bar_e(94)})
        cues.append({"model": top_w, "layer": 0, "name": "Spirals", "ref": EFF_SPIRAL_REV, "palette": 11, "start_ms": bar_s(95), "end_ms": bar_e(98)})
    cues.append({"model": "Tree", "layer": 0, "name": "Fire", "ref": EFF_FIRE_ROCK, "palette": PAL_CRIMSON_FIRE, "start_ms": bar_s(91), "end_ms": bar_e(94)})
    cues.append({"model": "Tree", "layer": 0, "name": "Pinwheel", "ref": EFF_PINWHEEL_FAST, "palette": PAL_WALL_RED_BLUE, "start_ms": bar_s(95), "end_ms": bar_e(98)})

    # Bars 99-104: Electric Lightning arcs across walls + Tree Pinwheel + Wreath Ripples!
    for wmodel in WALL_MODELS:
        cues.append({"model": wmodel, "layer": 0, "name": "Lightning", "ref": EFF_LIGHTNING, "palette": PAL_ELECTRIC_CYAN_WHITE, "start_ms": bar_s(99), "end_ms": bar_e(101)})
        cues.append({"model": wmodel, "layer": 0, "name": "Bars", "ref": EFF_BARS_LR_3D, "palette": PAL_WALL_RED_BLUE, "start_ms": bar_s(102), "end_ms": bar_e(104)})
    cues.append({"model": "Tree", "layer": 0, "name": "Pinwheel", "ref": EFF_PINWHEEL_FAST, "palette": PAL_ELECTRIC_CYAN_WHITE, "start_ms": bar_s(99), "end_ms": bar_e(104)})
    cues.append({"model": "Wreath", "layer": 0, "name": "Ripple", "ref": EFF_RIPPLE_RING, "palette": PAL_WALL_RED_BLUE, "start_ms": bar_s(99), "end_ms": bar_e(101)})

    # Props drum hits & Wreath Shockwaves on Chorus 2 guitar peaks (Bars 94, 98, 102)
    for gb in (94, 98, 102):
        add_wreath_shockwaves(cues, bar_s(gb), bar_e(gb), bright=True)
    for h in pick_hits(kicks, bar_s(91), bar_e(104), min_strength=0.40, min_gap_ms=250):
        cues.append({"model": "Tree-Trunk", "layer": 0, "name": "On", "ref": REF_ON_DECAY, "palette": 18, "start_ms": h["ms"], "end_ms": h["ms"] + 200})
        cues.append({"model": "Mason-Jar", "layer": 0, "name": "Color Wash", "ref": REF_COLOR_WASH, "palette": 2, "start_ms": h["ms"], "end_ms": h["ms"] + 160})
    for h in pick_hits(snares, bar_s(91), bar_e(104), min_strength=0.45, min_gap_ms=260):
        cues.append({"model": "Star", "layer": 0, "name": "On", "ref": REF_ON_DECAY, "palette": 17, "start_ms": h["ms"], "end_ms": h["ms"] + 220})
        cues.append({"model": "Periodic-Table", "layer": 0, "name": "On", "ref": REF_ON_DECAY, "palette": 14, "start_ms": h["ms"], "end_ms": h["ms"] + 180})

    # Vocal Hue swells across Chorus 2
    for idx, sp in enumerate(vocal_spans):
        if sp["start_ms"] < bar_s(91) or sp["start_ms"] >= bar_e(104):
            continue
        s_ms, e_ms = sp["start_ms"], min(bar_e(104), sp["end_ms"])
        if e_ms - s_ms < 500:
            continue
        cues.append({"model": "All-Hue", "layer": 0, "name": "Color Wash", "ref": REF_COLOR_WASH, "palette": PAL_HUE_CRIMSON_WASH if idx % 2 == 0 else PAL_HUE_BLUE_WASH, "start_ms": s_ms, "end_ms": e_ms})

    # Bar 105 (208.20s - 210.20s, Peak E=0.90): Full-room Strobe + Hue surge!
    cues.append({"model": "All-LEDs", "layer": 0, "name": "Strobe", "ref": REF_STROBE, "palette": 1, "start_ms": bar_s(105), "end_ms": bar_e(105)})
    cues.append({"model": "All-Hue", "layer": 0, "name": "On", "ref": EFF_ON_FADE_LONG, "palette": PAL_HUE_CYAN_PULSE, "start_ms": bar_s(105), "end_ms": bar_e(105)})

    # ==================================================================
    # PART H: GUITAR SOLO / BRIDGE — Bars 106-113 (210.20s - 226.21s)
    # "THE CURRENT" — High-speed electric cyan sweeps racing around the room!
    # ==================================================================
    for b_idx, b in enumerate((106, 108, 110, 112)):
        add_room_current_sweep(cues, bar_s(b), 3800, palette=PAL_ELECTRIC_CYAN_WHITE if b_idx % 2 == 0 else PAL_WALL_RED_BLUE, reverse=(b_idx % 2 == 1))
    add_wreath_shockwaves(cues, bar_s(108), bar_e(109), bright=True)
    add_wreath_shockwaves(cues, bar_s(112), bar_e(113), bright=True)
    cues.append({"model": "Tree", "layer": 0, "name": "Meteors", "ref": EFF_METEORS_ELECTRIC, "palette": PAL_ELECTRIC_CYAN_WHITE, "start_ms": bar_s(106), "end_ms": bar_e(107)})
    cues.append({"model": "Tree", "layer": 0, "name": "Spirals", "ref": EFF_SPIRAL_FAST, "palette": 1, "start_ms": bar_s(108), "end_ms": bar_e(109)})
    cues.append({"model": "Tree", "layer": 0, "name": "Meteors", "ref": EFF_METEORS_ELECTRIC, "palette": PAL_WALL_RED_BLUE, "start_ms": bar_s(110), "end_ms": bar_e(111)})
    cues.append({"model": "Tree", "layer": 0, "name": "Spirals", "ref": EFF_SPIRAL_REV, "palette": PAL_ELECTRIC_CYAN_WHITE, "start_ms": bar_s(112), "end_ms": bar_e(113)})
    cues.append({"model": "Mason-Jar", "layer": 0, "name": "Meteors", "ref": EFF_METEORS_ELECTRIC, "palette": PAL_ELECTRIC_CYAN_WHITE, "start_ms": bar_s(106), "end_ms": bar_e(113)})

    # Rotating 3D Hue lamp chase sweeping around the room every beat/bar!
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
    # BLUE QUARTET TRIUMPHANT RETURN (VrsDrm = 0.90-0.93!) + Blazing Walls & PVC Climax!
    # ==================================================================
    add_chorus_walls(cues, bars, 114, 122, palette_main=PAL_WALL_RED_BLUE, palette_alt=11, fast=True)
    for b in range(114, 123):
        bs, be = bar_s(b), bar_e(b)
        # Continuous Wreath Shockwaves during the massive 235.3-240.5s PVC bars (118-120)!
        add_blue_quartet_bar(
            cues, bs, be, end_clamp=bar_s(123),
            wreath_continuous=(b in (118, 119, 120)),
            bright_star=True,
            include_mason=True,
        )
    # Tree energy riding over the blue quartet + red Mason-Jar groove in the Final Chorus
    cues.append({"model": "Tree", "layer": 0, "name": "SingleStrand", "ref": EFF_CHASE_FAST_DOUBLE, "palette": 8, "start_ms": bar_s(114), "end_ms": bar_e(117)})
    cues.append({"model": "Tree", "layer": 0, "name": "Pinwheel", "ref": EFF_PINWHEEL_FAST, "palette": PAL_WALL_RED_BLUE, "start_ms": bar_s(118), "end_ms": bar_e(122)})
    cues.append({"model": "All-Hue", "layer": 0, "name": "Color Wash", "ref": REF_COLOR_WASH, "palette": PAL_HUE_CRIMSON_WASH, "start_ms": bar_s(114), "end_ms": bar_e(117)})
    cues.append({"model": "All-Hue", "layer": 0, "name": "Color Wash", "ref": REF_COLOR_WASH, "palette": PAL_HUE_CYAN_PULSE, "start_ms": bar_s(118), "end_ms": bar_e(120)})
    cues.append({"model": "All-Hue", "layer": 0, "name": "Color Wash", "ref": REF_COLOR_WASH, "palette": PAL_HUE_CRIMSON_WASH, "start_ms": bar_s(121), "end_ms": bar_e(122)})

    # ==================================================================
    # PART J: GRAND FINALE — Bars 123-130 (244.20s - 260.20s)
    # ==================================================================
    # Bar 123 (244.2-246.2s, 7 kicks / 10 snares): Drum explosion strobe!
    cues.append({"model": "All-LEDs", "layer": 0, "name": "Strobe", "ref": REF_STROBE, "palette": 1, "start_ms": bar_s(123), "end_ms": bar_e(123)})
    cues.append({"model": "All-Hue", "layer": 0, "name": "Shimmer", "ref": REF_SHIMMER, "palette": PAL_HUE_CYAN_PULSE, "start_ms": bar_s(123), "end_ms": bar_e(123)})

    # Bars 124-127: Full-room high-brightness drum bursts!
    add_drop_all_leds_hits(cues, kicks, snares, bar_s(124), bar_e(127), include_hue=True)

    # Bars 128-129 (254.2-258.2s): Final PVC + Rock Climax — blue quartet + blazing walls + strobe!
    add_chorus_walls(cues, bars, 128, 129, palette_main=PAL_WALL_RED_BLUE, palette_alt=1, fast=True)
    for b in (128, 129):
        add_blue_quartet_bar(cues, bar_s(b), bar_e(b), end_clamp=bar_e(129), wreath_continuous=True, bright_star=True, include_mason=False)
    cues.append({"model": "Tree", "layer": 0, "name": "Spirals", "ref": EFF_SPIRAL_FAST, "palette": 2, "start_ms": bar_s(128), "end_ms": bar_e(129)})
    cues.append({"model": "All-LEDs", "layer": 1, "name": "Strobe", "ref": REF_STROBE, "palette": 2, "start_ms": bar_s(129) + 1000, "end_ms": bar_e(129)})
    cues.append({"model": "All-Hue", "layer": 0, "name": "Color Wash", "ref": REF_COLOR_WASH, "palette": PAL_HUE_CRIMSON_WASH, "start_ms": bar_s(128), "end_ms": bar_s(129)})
    cues.append({"model": "All-Hue", "layer": 0, "name": "On", "ref": EFF_ON_FADE_LONG, "palette": PAL_HUE_CYAN_PULSE, "start_ms": bar_s(129), "end_ms": bar_e(129)})

    # Bar 130 (258.2-260.2s): Final crashing chord decay!
    cues.append({"model": "All-LEDs", "layer": 0, "name": "On", "ref": REF_ON_DECAY, "palette": 2, "start_ms": bar_s(130), "end_ms": bar_e(130)})
    cues.append({"model": "All-Hue", "layer": 0, "name": "On", "ref": EFF_ON_FADE_LONG, "palette": PAL_HUE_BLUE_WASH, "start_ms": bar_s(130), "end_ms": bar_e(130)})

    # ==================================================================
    # PART K: LIVE APPLAUSE OUTRO — Bars 131-137 (260.20s - 273.20s)
    # Bookends Ethan's opening cyan Snowstorm + soft electric-blue Twinkle fadeout!
    # ==================================================================
    outro_end = min(duration_ms - 100, 273200)
    cues.append({"model": "All-Hue", "layer": 0, "name": "Snowstorm", "ref": EFF_SNOWSTORM_OUTRO, "palette": 10, "start_ms": bar_e(130), "end_ms": outro_end})
    cues.append({"model": "All-LEDs", "layer": 0, "name": "Twinkle", "ref": EFF_TWINKLE_OUTRO, "palette": PAL_OUTRO_TWINKLE, "start_ms": bar_e(130), "end_ms": outro_end})

    return cues


def main() -> None:
    proj = Path("/mnt/c/Users/ethan/Projects/LightAutomation")
    work = proj / "stem2xlights" / "work" / "the_current"
    xlights_dir = Path("/mnt/c/Users/ethan/Documents/xLights")
    xsq_path = xlights_dir / "The Current (Blue Man Group - The Complex Rock Tour Live - 09of14).xsq"
    # Always start cleanly from Ethan's original untouched backup!
    orig_backup = xlights_dir / "The Current (Blue Man Group - The Complex Rock Tour Live - 09of14).backup_20261211_234549.xsq"
    base_xsq = orig_backup if orig_backup.exists() else xsq_path

    analysis = json.loads((work / "analysis.json").read_text(encoding="utf-8"))
    cues = compose_cues(analysis)

    cues_path = work / "the_current_cues.json"
    cues_path.write_text(json.dumps({"cues": cues}, indent=2), encoding="utf-8")
    print(f"[compose_the_current] Generated {len(cues)} cues from base '{base_xsq.name}'")

    editor = XsqEditor(base_xsq)
    # Allow filling Mason-Jar from 48.19s onward without touching ANY existing user effects!
    n_added = editor.add_cues(cues, protect_before_ms=48000)
    editor.add_stem_timing_tracks(analysis)
    editor.save(xsq_path, backup=False)
    print(f"[compose_the_current] Wrote {n_added} new effects + 6 stem timing tracks into {xsq_path.name}")


if __name__ == "__main__":
    main()
