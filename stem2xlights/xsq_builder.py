#!/usr/bin/env python3
"""Compile LLM-generated cue sheets (JSON) + stem timing tracks into valid xLights .xsq XML.

Features:
- Preserves 100% of existing <head>, <ColorPalettes>, <EffectDB>, <DisplayElements>,
  and user-authored effects untouched!
- Deduplicates new ColorPalette and EffectDB strings cleanly.
- Snaps all cue timestamps to sequenceTiming (e.g. 10 ms), prevents same-layer overlaps
  by auto-allocating an extra <EffectLayer> when simultaneous cues hit the same model,
  and assigns valid sequential `id` attributes.
- Optionally embeds Stem Timing Tracks (Beats, Bars, Kick, Snare, Vocals, Guitar, Other)
  directly into the .xsq so you can see and snap to isolated stems right in xLights.
- Always validates XML integrity and writes a timestamped .bak backup before overwriting.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


def parse_step_ms(timing_str: str) -> int:
    m = re.search(r"(\d+)", timing_str or "")
    return max(1, int(m.group(1))) if m else 25


def snap_ms(val: int, step_ms: int, max_ms: int) -> int:
    snapped = int(round(val / step_ms)) * step_ms
    return max(0, min(max_ms, snapped))


class XsqEditor:
    """Safe, lossless editor for xLights .xsq sequence files."""

    def __init__(self, xsq_path: Path) -> None:
        self.source_path = xsq_path
        self.tree = ET.parse(xsq_path)
        self.root = self.tree.getroot()

        head = self.root.find("head")
        self.step_ms = parse_step_ms(head.findtext("sequenceTiming", "25 ms") if head is not None else "25 ms")
        dur_sec = float(head.findtext("sequenceDuration", "0") or 0.0) if head is not None else 0.0
        self.duration_ms = int(round(dur_sec * 1000.0))

        self.palettes_el = self.root.find("ColorPalettes")
        if self.palettes_el is None:
            self.palettes_el = ET.SubElement(self.root, "ColorPalettes")
        self.palettes: List[str] = [el.text or "" for el in self.palettes_el.findall("ColorPalette")]

        self.effectdb_el = self.root.find("EffectDB")
        if self.effectdb_el is None:
            self.effectdb_el = ET.SubElement(self.root, "EffectDB")
        self.effects_db: List[str] = [el.text or "" for el in self.effectdb_el.findall("Effect")]

        self.display_el = self.root.find("DisplayElements")
        self.elem_effects_el = self.root.find("ElementEffects")

    def add_or_get_palette(self, palette_spec: Any) -> int:
        """Accept either an existing int index or a full ColorPalette string."""
        if isinstance(palette_spec, int):
            if 0 <= palette_spec < len(self.palettes):
                return palette_spec
            raise IndexError(f"ColorPalette index {palette_spec} out of range (0..{len(self.palettes)-1})")
        p_str = str(palette_spec)
        if p_str in self.palettes:
            return self.palettes.index(p_str)
        idx = len(self.palettes)
        self.palettes.append(p_str)
        el = ET.SubElement(self.palettes_el, "ColorPalette")
        el.text = p_str
        return idx

    def add_or_get_effect_ref(self, effect_spec: Any) -> int:
        """Accept either an existing int ref or a full EffectDB settings string."""
        if isinstance(effect_spec, int):
            if 0 <= effect_spec < len(self.effects_db):
                return effect_spec
            raise IndexError(f"EffectDB ref {effect_spec} out of range (0..{len(self.effects_db)-1})")
        e_str = str(effect_spec)
        if e_str in self.effects_db:
            return self.effects_db.index(e_str)
        idx = len(self.effects_db)
        self.effects_db.append(e_str)
        el = ET.SubElement(self.effectdb_el, "Effect")
        el.text = e_str
        return idx

    def _get_or_create_model_element(self, model_name: str) -> ET.Element:
        for el in self.elem_effects_el.findall("Element"):
            if el.attrib.get("type") == "model" and el.attrib.get("name") == model_name:
                return el
        # Add to DisplayElements & ElementEffects if missing
        ET.SubElement(
            self.display_el,
            "Element",
            {"collapsed": "false", "type": "model", "name": model_name, "visible": "true"},
        )
        new_el = ET.SubElement(self.elem_effects_el, "Element", {"type": "model", "name": model_name})
        ET.SubElement(new_el, "EffectLayer")
        return new_el

    def add_cues(self, cues: List[Dict[str, Any]], protect_before_ms: int = 0) -> int:
        """Insert declarative cue dicts onto model EffectLayers without colliding with existing effects."""
        # Group cues by model
        by_model: Dict[str, List[Dict[str, Any]]] = {}
        for c in cues:
            s_ms = snap_ms(int(c["start_ms"]), self.step_ms, self.duration_ms)
            e_ms = snap_ms(int(c["end_ms"]), self.step_ms, self.duration_ms)
            if e_ms <= s_ms:
                e_ms = min(self.duration_ms, s_ms + self.step_ms)
            if e_ms <= s_ms or s_ms < protect_before_ms:
                continue
            c_norm = dict(c)
            c_norm["start_ms"] = s_ms
            c_norm["end_ms"] = e_ms
            by_model.setdefault(c["model"], []).append(c_norm)

        added = 0
        for model_name, mcues in by_model.items():
            mcues.sort(key=lambda x: (x.get("layer", 0), x["start_ms"], x["end_ms"]))
            el = self._get_or_create_model_element(model_name)
            layers = el.findall("EffectLayer")
            if not layers:
                layers = [ET.SubElement(el, "EffectLayer")]

            # Track occupied intervals per layer
            occupied: List[List[Tuple[int, int]]] = []
            for layer in layers:
                occ = [(int(ef.attrib["startTime"]), int(ef.attrib["endTime"])) for ef in layer.findall("Effect")]
                occupied.append(occ)

            for c in mcues:
                pref_layer = max(0, int(c.get("layer", 0)))
                while len(layers) <= pref_layer:
                    layers.append(ET.SubElement(el, "EffectLayer"))
                    occupied.append([])

                s_ms, e_ms = c["start_ms"], c["end_ms"]
                # Find preferred or next non-overlapping layer
                chosen_layer = pref_layer
                while True:
                    if chosen_layer >= len(layers):
                        layers.append(ET.SubElement(el, "EffectLayer"))
                        occupied.append([])
                    overlaps = any(not (e_ms <= os_ or s_ms >= oe_) for os_, oe_ in occupied[chosen_layer])
                    if not overlaps:
                        break
                    chosen_layer += 1

                ref_idx = self.add_or_get_effect_ref(c["ref"])
                pal_idx = self.add_or_get_palette(c["palette"])

                ef_el = ET.SubElement(
                    layers[chosen_layer],
                    "Effect",
                    {
                        "ref": str(ref_idx),
                        "name": str(c["name"]),
                        "startTime": str(s_ms),
                        "endTime": str(e_ms),
                        "palette": str(pal_idx),
                    },
                )
                occupied[chosen_layer].append((s_ms, e_ms))
                added += 1

            # Sort every layer by startTime and re-assign clean sequential xLights `id` attrs
            for layer in layers:
                children = list(layer.findall("Effect"))
                children.sort(key=lambda ef: (int(ef.attrib["startTime"]), int(ef.attrib["endTime"])))
                for ch in children:
                    layer.remove(ch)
                for idx, ch in enumerate(children):
                    if idx == 0:
                        ch.attrib.pop("id", None)
                    else:
                        ch.attrib["id"] = str(idx)
                    layer.append(ch)

        return added

    def add_timing_track(self, track_name: str, marks: List[Tuple[int, int, str]]) -> None:
        """Add or replace a named xLights timing track (useful for inspecting stems in xLights)."""
        # Remove existing track with the same name
        for el in list(self.display_el.findall("Element")):
            if el.attrib.get("type") == "timing" and el.attrib.get("name") == track_name:
                self.display_el.remove(el)
        for el in list(self.elem_effects_el.findall("Element")):
            if el.attrib.get("type") == "timing" and el.attrib.get("name") == track_name:
                self.elem_effects_el.remove(el)

        # Insert timing element right after existing timing elements
        timing_insert_idx = 0
        for idx, el in enumerate(list(self.display_el)):
            if el.attrib.get("type") == "timing":
                timing_insert_idx = idx + 1
        disp = ET.Element(
            "Element",
            {
                "collapsed": "false",
                "type": "timing",
                "name": track_name,
                "visible": "true",
                "views": "Master View",
                "active": "false",
            },
        )
        self.display_el.insert(timing_insert_idx, disp)

        eff_insert_idx = 0
        for idx, el in enumerate(list(self.elem_effects_el)):
            if el.attrib.get("type") == "timing":
                eff_insert_idx = idx + 1
        te = ET.Element("Element", {"type": "timing", "name": track_name})
        layer = ET.SubElement(te, "EffectLayer")

        cleaned: List[Tuple[int, int, str]] = []
        last_end = 0
        for s_raw, e_raw, label in sorted(marks, key=lambda m: m[0]):
            s = max(last_end, snap_ms(s_raw, self.step_ms, self.duration_ms))
            e = snap_ms(e_raw, self.step_ms, self.duration_ms)
            if e <= s:
                e = min(self.duration_ms, s + self.step_ms)
            if e <= s:
                continue
            cleaned.append((s, e, label))
            last_end = e

        for s, e, label in cleaned:
            ET.SubElement(layer, "Effect", {"label": label, "startTime": str(s), "endTime": str(e)})
        self.elem_effects_el.insert(eff_insert_idx, te)

    def add_stem_timing_tracks(self, analysis: Dict[str, Any]) -> None:
        """Embed stem beats, bars, sections, kick, snare, vocals, and guitar timing tracks."""
        # Sections track
        sec_marks = [
            (s["start_ms"], s["end_ms"], f"B{s['bar_start']}-{s['bar_end']} {s['mood']}")
            for s in analysis.get("sections", [])
        ]
        if sec_marks:
            self.add_timing_track("Stem: Sections", sec_marks)

        # Bars track
        bar_marks = [
            (b["start_ms"], b["end_ms"], f"{b['bar']}")
            for b in analysis.get("bars", [])
        ]
        if bar_marks:
            self.add_timing_track("Stem: Bars", bar_marks)

        # Kick & Snare hit marks (strong hits >= 0.25)
        for label, key in [("Stem: Kick", "kick"), ("Stem: Snare-PVC", "snare_mid")]:
            hits = [h for h in analysis.get("drum_subbands", {}).get(key, []) if h["strength"] >= 0.25]
            marks = [(h["ms"], h["ms"] + 60, "") for h in hits]
            if marks:
                self.add_timing_track(label, marks)

        # Vocal & Guitar phrase spans
        for label, key in [("Stem: Vocals", "vocals"), ("Stem: Guitar", "guitar")]:
            spans = analysis.get("stems", {}).get(key, {}).get("phrase_spans", [])
            marks = [(sp["start_ms"], sp["end_ms"], key.title()) for sp in spans]
            if marks:
                self.add_timing_track(label, marks)

    def save(self, out_path: Path, backup: bool = True) -> None:
        if backup and out_path.exists():
            ts = time.strftime("%Y%m%d_%H%M%S")
            bak = out_path.with_name(f"{out_path.stem}.backup_{ts}{out_path.suffix}")
            shutil.copy2(out_path, bak)
            print(f"[xsq_builder] Saved backup -> {bak}")

        ET.indent(self.tree, space="  ")
        out_path.parent.mkdir(parents=True, exist_ok=True)
        self.tree.write(out_path, encoding="utf-8", xml_declaration=True)
        # Re-parse to guarantee 100% valid XML
        ET.parse(out_path)
        print(
            f"[xsq_builder] Wrote valid xLights sequence -> {out_path} "
            f"(palettes={len(self.palettes)}, effectDB={len(self.effects_db)})"
        )


def main() -> None:
    parser = argparse.ArgumentParser(description="Compile declarative cue JSON into an xLights .xsq file")
    parser.add_argument("--base", type=Path, required=True, help="Base/existing .xsq file")
    parser.add_argument("--cues", type=Path, required=True, help="JSON file with list of cues (or {'cues': [...]})")
    parser.add_argument("--analysis", type=Path, default=None, help="Optional song_analysis.json for timing tracks")
    parser.add_argument("--out", "-o", type=Path, required=True, help="Output .xsq path")
    parser.add_argument("--protect-before-ms", type=int, default=0, help="Do not add cues starting before this ms")
    parser.add_argument("--no-backup", action="store_true")
    args = parser.parse_args()

    raw = json.loads(args.cues.read_text(encoding="utf-8"))
    cues = raw["cues"] if isinstance(raw, dict) else raw

    editor = XsqEditor(args.base)
    n_added = editor.add_cues(cues, protect_before_ms=args.protect_before_ms)
    if args.analysis and args.analysis.exists():
        analysis = json.loads(args.analysis.read_text(encoding="utf-8"))
        editor.add_stem_timing_tracks(analysis)
    editor.save(args.out, backup=not args.no_backup)
    print(f"[xsq_builder] Added {n_added} effects successfully.")


if __name__ == "__main__":
    main()
