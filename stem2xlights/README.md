# stem2xlights — Stem-Driven AI / LLM Sequencing Toolkit for xLights

A lightweight, reusable pipeline that extracts isolated instrument stems (`drums`, `bass`, `vocals`, `guitar`, `piano`, `other`) using **Demucs** on GPU, analyzes beats/bars/sub-band drum hits/phrase spans, extracts your personal xLights sequencing style from an existing `.xsq`, and compiles LLM-authored cue sheets cleanly into valid xLights `.xsq` sequences (complete with stem timing tracks!).

## Pipeline Overview

1. **Extract Stems (GPU-accelerated Demucs `htdemucs_6s`):**
   ```bash
   python extract_stems.py "song.mp3" --out ./work/song_stems --model htdemucs_6s
   ```
   Produces `mix.wav`, `drums.wav`, `bass.wav`, `vocals.wav`, `guitar.wav`, `piano.wav`, `other.wav`.

2. **Analyze Stems into an LLM-Friendly Musical Score:**
   ```bash
   python analyze_stems.py ./work/song_stems --out ./work/song_analysis.json [--anchor-bar-ms 26160]
   ```
   Produces:
   - `song_analysis.json` — exact BPM, beat/bar grids, drum sub-band hits (`kick`, `snare_mid`, `cymbal_hi`), per-stem onsets and phrase spans, bar-by-bar stem energy table, and high-level section labels.
   - `song_analysis.summary.txt` — compact plain-text timeline any LLM can read directly.

3. **Extract Your Personal Style & Layout Profile (optional, for matching an existing show):**
   ```bash
   python style_extractor.py "MyShow.xsq" --out ./work/style_profile.json
   ```

4. **Have an LLM Generate `cues.json` (or a Python cue-generator script):**
   Feed `song_analysis.summary.txt` + `style_profile.json` to your LLM (Antigravity, Claude, Gemini, GPT) and ask it to emit a declarative cue sheet:
   ```json
   {
     "cues": [
       {
         "model": "All-LEDs",
         "layer": 0,
         "name": "On",
         "ref": 1,
         "palette": 1,
         "start_ms": 100400,
         "end_ms": 100520
       }
     ]
   }
   ```
   Both `ref` and `palette` can be either an existing integer index from `style_profile.json` **or** a full xLights EffectDB / ColorPalette string (automatically deduplicated).

5. **Compile Back into xLights `.xsq` (losslessly preserving existing user work):**
   ```bash
   python xsq_builder.py \
     --base "MyShow.xsq" \
     --cues ./work/cues.json \
     --analysis ./work/song_analysis.json \
     --protect-before-ms 100400 \
     --out "MyShow.xsq"
   ```
   Automatically creates a timestamped `.backup_*.xsq` copy, snaps timings to `sequenceTiming`, avoids same-layer collisions, embeds stem timing tracks (`Stem: Sections`, `Stem: Bars`, `Stem: Kick`, `Stem: Snare-PVC`, `Stem: Vocals`, `Stem: Guitar`), and validates XML before saving.
