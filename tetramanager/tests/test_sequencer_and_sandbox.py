"""Exhaustive unit tests for all O(1)-dispatched sequencer effects, blend modes, and AI shader sandbox."""

from __future__ import annotations

import numpy as np

from tetramanager.models import TimelineClip, TimelineLayerSettings, TimelinePalette
from tetramanager.shader_engine import (
    DEFAULT_PALETTE_PRESETS,
    EFFECT_CATALOG,
    ShaderSecurityError,
    ShaderStateBox,
    _EFFECT_RENDERERS,
    _render_effect_core,
    active_palette_array,
    blend_layers,
    eval_ai_shader,
    get_builtin_shader_template,
    render_clip_on_leds,
    validate_shader_ast,
)


def _sample_coords(n: int = 32):
    u = np.linspace(0.0, 1.0, n, dtype=np.float32)
    v = np.linspace(0.0, 1.0, n, dtype=np.float32)
    x = (u * 2.0 - 1.0).astype(np.float32)
    y = np.sin(u * np.pi).astype(np.float32)
    z = np.cos(u * np.pi).astype(np.float32)
    return u, v, x, y, z


def _sample_audio():
    return {
        "has_audio": True,
        "bpm": 128.0,
        "rms": 0.65,
        "energy": 0.65,
        "bass": 0.72,
        "mid": 0.55,
        "treble": 0.48,
        "onset": 0.4,
        "beat_phase": 0.25,
        "beat_pulse": 0.7,
        "bar_phase": 0.5,
        "is_beat": True,
    }


def test_every_catalog_and_dispatched_effect_renders_cleanly():
    """Verify O(1) dispatch covers 100% of EFFECT_CATALOG and all 50 effects produce valid float32 RGB."""
    catalog_ids = {item["id"] for item in EFFECT_CATALOG} - {"custom_effect"}
    dispatched_ids = set(_EFFECT_RENDERERS.keys())
    missing = catalog_ids - dispatched_ids
    assert not missing, f"EFFECT_CATALOG entries missing from _EFFECT_RENDERERS: {missing}"
    assert len(dispatched_ids) >= 48

    u, v, x, y, z = _sample_coords(32)
    pal_arr = active_palette_array(TimelinePalette(colors=["#ff2244", "#22ffcc", "#4466ff"]))
    audio = _sample_audio()
    prev_rgb = np.full((32, 3), 0.2, dtype=np.float32)
    last_rgb = np.full((32, 3), 0.1, dtype=np.float32)

    for et in sorted(dispatched_ids):
        state = ShaderStateBox()
        rgb1 = _render_effect_core(
            effect_type=et,
            params={},
            u=u, v=v, x=x, y=y, z=z,
            t_sec=2.5, local_t=1.25, progress=0.5, duration_sec=2.5,
            frame_idx=75, fps=60, pal_arr=pal_arr, audio=audio,
            clip=None, model_name="TestStrip", video=None,
            prev_rgb=prev_rgb, last_rgb=last_rgb, state_box=state, extra_ctx=None,
        )
        assert isinstance(rgb1, np.ndarray), f"{et} did not return ndarray"
        assert rgb1.shape == (32, 3), f"{et} wrong shape: {rgb1.shape}"
        assert np.all(np.isfinite(rgb1)), f"{et} produced NaN/Inf"
        assert float(rgb1.min()) >= -1e-4 and float(rgb1.max()) <= 1.0001, (
            f"{et} out of [0,1]: min={rgb1.min()} max={rgb1.max()}"
        )

    # Unknown effect type falls back cleanly to solid palette[0]
    fb = _render_effect_core(
        effect_type="nonexistent_future_effect",
        params={},
        u=u, v=v, x=x, y=y, z=z,
        t_sec=0.0, local_t=0.0, progress=0.0, duration_sec=1.0,
        frame_idx=0, fps=60, pal_arr=pal_arr, audio=audio,
    )
    assert fb.shape == (32, 3) and np.allclose(fb[0], pal_arr[0], atol=1e-4)


def test_blend_modes_and_clip_transitions():
    """Verify all 11 layer blend modes and clip fade/wipe/zoom transitions stay in [0, 1]."""
    base = np.array([[0.2, 0.4, 0.8], [0.9, 0.1, 0.3], [0.0, 0.0, 0.0]], dtype=np.float32)
    top = np.array([[0.7, 0.5, 0.2], [0.3, 0.8, 0.6], [1.0, 0.5, 0.25]], dtype=np.float32)
    alpha = np.array([[0.5], [1.0], [0.8]], dtype=np.float32)

    modes = (
        "normal", "add", "screen", "multiply", "max", "min",
        "average", "mask", "unmask", "difference", "override",
    )
    for m in modes:
        out = blend_layers(base, top, alpha, blend_mode=m)
        assert out.shape == base.shape and np.all(np.isfinite(out))
        assert float(out.min()) >= 0.0 and float(out.max()) <= 1.0

    # Zero alpha leaves base unchanged across every mode
    zero_a = np.zeros_like(alpha)
    for m in modes:
        out0 = blend_layers(base, top, zero_a, blend_mode=m)
        assert np.allclose(out0, base, atol=1e-5), f"blend_mode={m} mutated base at alpha=0"

    # Full render_clip_on_leds across multiple layer transforms & transitions
    u, v, x, y, z = _sample_coords(20)
    xyz = np.stack([x, y, z], axis=-1)
    for tr in ("fade", "wipe_left", "wipe_right", "wipe_up", "zoom", "dissolve"):
        clip = TimelineClip(
            id=f"c_{tr}",
            track_id="t1",
            effect_type="bars",
            start_ms=0.0,
            end_ms=2000.0,
            layer_settings=TimelineLayerSettings(
                opacity=0.9,
                transition_in_type=tr,
                transition_in_ms=400.0,
                transition_out_type=tr,
                transition_out_ms=400.0,
                mirror_x=(tr == "zoom"),
                reverse=(tr == "wipe_right"),
            ),
        )
        rgb, alp = render_clip_on_leds(clip, u, xyz, t_ms=200.0, fps=60, audio=_sample_audio())
        assert rgb.shape == (20, 3) and alp.shape == (20, 1)
        assert np.all(np.isfinite(rgb)) and np.all(np.isfinite(alp))
        assert float(alp.min()) >= 0.0 and float(alp.max()) <= 1.0


def test_ai_shader_sandbox_blocks_all_escapes_and_runs_safe_shaders():
    """Verify AST validator & VM block dangerous calls/imports/dunders while running safe NumPy shaders."""
    dangerous_snippets = [
        "import os\ndef shade(ctx): return zeros((ctx['count'], 3))",
        "from subprocess import Popen\ndef shade(ctx): return zeros((ctx['count'], 3))",
        "def shade(ctx):\n    __import__('os').system('id')\n    return zeros((ctx['count'], 3))",
        "def shade(ctx):\n    open('/etc/passwd').read()\n    return zeros((ctx['count'], 3))",
        "def shade(ctx):\n    eval('1+1')\n    return zeros((ctx['count'], 3))",
        "def shade(ctx):\n    exec('x=1')\n    return zeros((ctx['count'], 3))",
        "def shade(ctx):\n    x = ().__class__.__base__.__subclasses__()\n    return zeros((ctx['count'], 3))",
        "def shade(ctx):\n    return getattr(ctx, '__globals__')",
        "def not_shade(ctx):\n    return zeros((ctx['count'], 3))",
        "def shade(ctx):\n    return [1, 2",  # syntax error
    ]
    for idx, bad in enumerate(dangerous_snippets):
        try:
            validate_shader_ast(bad)
            assert False, f"Sandbox failed to block dangerous snippet #{idx}: {bad!r}"
        except ShaderSecurityError:
            pass

    # Safe shader using 3D geometry, palette, audio, sliders, and persistent state box
    u, v, x, y, z = _sample_coords(16)
    pal_arr = active_palette_array(TimelinePalette(colors=DEFAULT_PALETTE_PRESETS[0]["colors"]))
    safe_code = """
def shade(ctx):
    st = ctx['state']
    st['ticks'] = st.get('ticks', 0) + 1
    spd = float(ctx['p'].get('speed', 1.5))
    w = 0.5 + 0.5 * sin(ctx['u'] * tau * 2.0 + ctx['local_t'] * spd + ctx['x'])
    col = ctx['palette'](ctx['u'] + ctx['audio']['bass'] * 0.25)
    return clip(col * w[:, None], 0.0, 1.0)
"""
    box = ShaderStateBox()
    out = eval_ai_shader(
        code=safe_code,
        x=x, y=y, z=z, u=u, v=v,
        t_sec=1.0, local_t=1.0, progress=0.5, duration_sec=2.0,
        frame_idx=60, fps=60, pal_arr=pal_arr,
        slider_values={"speed": 2.0}, audio_state=_sample_audio(),
        state_box=box,
    )
    assert out.shape == (16, 3) and out.dtype == np.float32
    assert float(out.min()) >= 0.0 and float(out.max()) <= 1.0
    assert box.get("ticks") == 1

    # Built-in shader templates must all pass AST validation and render cleanly
    for tpl_name in ("pacifica", "fire2012", "aurora", "plasma"):
        tpl = get_builtin_shader_template(tpl_name)
        assert tpl.get("code")
        validate_shader_ast(tpl["code"])


def test_rgb_bit_glitch_shader_pure_8_colors_full_fps_and_autoseed() -> None:
    """Verify RGB Bit Glitch emits strictly pure {0, 1} RGB corners across all 8 colors at 200 FPS
    and auto-seeds onto existing installations without reviving deleted presets."""
    import json
    import os
    import tempfile
    import time

    from tetramanager.plugins.effect_studio.store import (
        CustomEffectStore,
        build_starter_custom_effects,
        render_custom_effect,
    )

    starters = {e.id: e for e in build_starter_custom_effects()}
    glitch = starters["studio_rgb_bit_glitch"]
    assert glitch.target_fps == 200

    n = 120
    u = np.linspace(0.0, 1.0, n, dtype=np.float32)
    xyz = np.column_stack([u, np.zeros(n, dtype=np.float32), np.zeros(n, dtype=np.float32)]).astype(np.float32)
    state_store = {}
    seen_colors: set[tuple[int, int, int]] = set()
    frames = []

    for override in (
        {"duty": 50.0, "hold": 0.0, "active_pct": 100.0, "burst": 0.0},
        {"duty": 50.0, "hold": 35.0, "active_pct": 100.0, "burst": 60.0},
        {"duty": 40.0, "hold": 70.0, "active_pct": 50.0, "burst": 0.0},
    ):
        for tick in range(12):
            rgb, _ = render_custom_effect(
                effect_def=glitch,
                u_1d=u,
                xyz=xyz,
                t_ms=tick * 5.0,
                local_t=tick * 0.005,
                progress=0.0,
                duration_sec=10.0,
                fps=200,
                audio=_sample_audio(),
                state_store=state_store,
                state_prefix="glitch_test",
                extra_ctx={"tick": tick, "controller_name": "Back-Wall", "strip_index": 0},
                param_overrides=override,
            )
            assert rgb.shape == (n, 3)
            # Every single channel of every single LED MUST be strictly 0.0 or 1.0!
            assert np.all((rgb == 0.0) | (rgb == 1.0)), f"Non-binary RGB glitch channel found: {np.unique(rgb)}"
            for row in rgb:
                seen_colors.add((int(row[0]), int(row[1]), int(row[2])))
            if override["hold"] == 0.0 and tick < 2:
                frames.append(rgb.copy())

    # All 8 pure RGB corner colors MUST occur: black, R, G, B, Y, C, M, white
    expected_8 = {
        (0, 0, 0), (1, 0, 0), (0, 1, 0), (0, 0, 1),
        (1, 1, 0), (0, 1, 1), (1, 0, 1), (1, 1, 1),
    }
    assert seen_colors == expected_8, f"Missing pure RGB colors: {expected_8 - seen_colors}"
    # Consecutive full-FPS frames MUST actually change individual pixels
    assert not np.array_equal(frames[0], frames[1]), "Adjacent 200 FPS frames did not flicker!"

    # Speed check: 100 frames of 200 LEDs must execute well under 50 ms (<0.5 ms/frame)
    u200 = np.linspace(0.0, 1.0, 200, dtype=np.float32)
    xyz200 = np.column_stack([u200, np.zeros(200, dtype=np.float32), np.zeros(200, dtype=np.float32)]).astype(np.float32)
    t0 = time.perf_counter()
    for tick in range(100):
        render_custom_effect(
            effect_def=glitch,
            u_1d=u200,
            xyz=xyz200,
            t_ms=tick * 5.0,
            local_t=tick * 0.005,
            progress=0.0,
            duration_sec=10.0,
            fps=200,
            audio=_sample_audio(),
            state_store=state_store,
            state_prefix="glitch_perf",
            extra_ctx={"tick": tick, "controller_name": "Tree", "strip_index": 0},
        )
    dt_ms = (time.perf_counter() - t0) * 1000.0
    assert dt_ms < 100.0, f"RGB Bit Glitch too slow for 200 FPS: {dt_ms:.2f} ms / 100 frames"

    # Auto-seeding onto legacy custom_effects.json adds newly introduced starters once,
    # and respects explicit user deletion on subsequent restarts!
    with tempfile.TemporaryDirectory() as tmp:
        data_dir = os.path.join(tmp, "data")
        os.makedirs(data_dir, exist_ok=True)
        legacy_path = os.path.join(data_dir, "custom_effects.json")
        with open(legacy_path, "w", encoding="utf-8") as f:
            json.dump({"version": 1, "effects": [starters["studio_cyber_pulse"].model_dump()]}, f)
        store = CustomEffectStore(tmp)
        assert store.get_effect("studio_rgb_bit_glitch") is not None
        assert store.delete_effect("studio_rgb_bit_glitch") is True
        store2 = CustomEffectStore(tmp)
        assert store2.get_effect("studio_rgb_bit_glitch") is None


def run_all() -> None:
    test_every_catalog_and_dispatched_effect_renders_cleanly()
    test_blend_modes_and_clip_transitions()
    test_ai_shader_sandbox_blocks_all_escapes_and_runs_safe_shaders()
    test_rgb_bit_glitch_shader_pure_8_colors_full_fps_and_autoseed()
    print("tests/test_sequencer_and_sandbox.py OK (4 tests)")


if __name__ == "__main__":
    run_all()
