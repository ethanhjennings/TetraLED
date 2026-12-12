#!/usr/bin/env python3
"""Extract a user's xLights sequencing style & layout profile from a partial .xsq + rgbeffects.xml.

Gives any LLM an exact, compact summary of:
- Room models, model groups, and 3D positions
- User's exact ColorPalettes and EffectDB presets
- Which models/effects/durations/brightnesses the user uses and where their work ends
"""

from __future__ import annotations

import argparse
import json
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, List, Optional


def extract_style_profile(xsq_path: Path, rgbeffects_path: Optional[Path] = None) -> Dict[str, Any]:
    tree = ET.parse(xsq_path)
    root = tree.getroot()

    head = root.find("head")
    seq_timing = head.findtext("sequenceTiming", "25 ms") if head is not None else "25 ms"
    duration_sec = float(head.findtext("sequenceDuration", "0") or 0.0) if head is not None else 0.0
    media_file = head.findtext("mediaFile", "") if head is not None else ""

    palettes = [el.text or "" for el in root.findall("./ColorPalettes/ColorPalette")]
    effects_db = [el.text or "" for el in root.findall("./EffectDB/Effect")]
    display_models = [
        el.attrib["name"]
        for el in root.findall("./DisplayElements/Element")
        if el.attrib.get("type") == "model"
    ]

    model_usage: Dict[str, Any] = {}
    last_end_ms = 0
    for elem in root.findall("./ElementEffects/Element"):
        if elem.attrib.get("type") != "model":
            continue
        mname = elem.attrib["name"]
        layers = elem.findall("EffectLayer")
        effs = []
        for li, layer in enumerate(layers):
            for ef in layer.findall("Effect"):
                s = int(ef.attrib["startTime"])
                e = int(ef.attrib["endTime"])
                last_end_ms = max(last_end_ms, e)
                effs.append(
                    {
                        "layer": li,
                        "name": ef.attrib.get("name", ""),
                        "ref": int(ef.attrib.get("ref", -1)),
                        "palette": int(ef.attrib.get("palette", -1)),
                        "start_ms": s,
                        "end_ms": e,
                        "dur_ms": e - s,
                    }
                )
        if effs:
            by_type: Dict[str, int] = {}
            for x in effs:
                by_type[x["name"]] = by_type.get(x["name"], 0) + 1
            model_usage[mname] = {
                "count": len(effs),
                "effect_types": by_type,
                "first_ms": min(x["start_ms"] for x in effs),
                "last_ms": max(x["end_ms"] for x in effs),
                "sample_refs": sorted({x["ref"] for x in effs}),
                "sample_palettes": sorted({x["palette"] for x in effs}),
            }

    groups: Dict[str, List[str]] = {}
    models_meta: Dict[str, Any] = {}
    if rgbeffects_path and rgbeffects_path.exists():
        rtree = ET.parse(rgbeffects_path)
        rroot = rtree.getroot()
        for mg in rroot.findall("./modelGroups/modelGroup"):
            groups[mg.attrib["name"]] = [m.strip() for m in mg.attrib.get("models", "").split(",") if m.strip()]
        for m in rroot.findall("./models/model"):
            models_meta[m.attrib["name"]] = {
                "display_as": m.attrib.get("DisplayAs", ""),
                "nodes": int(m.attrib.get("NodesPerString", 1) or 1) * int(m.attrib.get("NumStrings", 1) or 1),
                "pos": [
                    round(float(m.attrib.get("WorldPosX", 0) or 0), 1),
                    round(float(m.attrib.get("WorldPosY", 0) or 0), 1),
                    round(float(m.attrib.get("WorldPosZ", 0) or 0), 1),
                ],
            }

    return {
        "xsq_file": str(xsq_path),
        "media_file": media_file,
        "sequence_timing": seq_timing,
        "duration_sec": duration_sec,
        "last_sequenced_ms": last_end_ms,
        "display_models": display_models,
        "model_groups": groups,
        "models_meta": models_meta,
        "color_palettes_count": len(palettes),
        "color_palettes": {str(i): p for i, p in enumerate(palettes)},
        "effects_db_count": len(effects_db),
        "effects_db": {str(i): e for i, e in enumerate(effects_db)},
        "model_usage": model_usage,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Extract sequencing style profile from an .xsq file")
    parser.add_argument("xsq", type=Path, help="Input .xsq sequence")
    parser.add_argument("--rgbeffects", type=Path, default=None, help="Optional xlights_rgbeffects.xml")
    parser.add_argument("--out", "-o", type=Path, required=True, help="Output style_profile.json")
    args = parser.parse_args()

    rgbe = args.rgbeffects
    if rgbe is None:
        candidate = args.xsq.parent / "xlights_rgbeffects.xml"
        if candidate.exists():
            rgbe = candidate

    profile = extract_style_profile(args.xsq, rgbe)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(profile, indent=2), encoding="utf-8")
    print(
        f"[style_extractor] Extracted style from '{args.xsq.name}': "
        f"{profile['color_palettes_count']} palettes, {profile['effects_db_count']} effect presets, "
        f"sequenced up to {profile['last_sequenced_ms']/1000:.2f}s -> {args.out}"
    )


if __name__ == "__main__":
    main()
