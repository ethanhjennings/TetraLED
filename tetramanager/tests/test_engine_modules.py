"""Dedicated unit tests for modular `tetramanager.engine` components:
FrameScheduler, ShowPlaybackClock, ConfigurationStore, and ChannelMapper."""

from __future__ import annotations

import os
import tempfile
import threading
import time

import numpy as np

from tetramanager.engine import (
    ChannelMapper,
    ConfigurationStore,
    FrameScheduler,
    ShowPlaybackClock,
    apply_strip_postprocess,
    estimate_controller_buf_cap,
    estimate_controller_wire_time_us,
    extract_controller_fseq_frame,
    max_controller_fps,
    pack_rgb_u8_for_strip,
)
from tetramanager.models import AppConfig, ControllerConfig, ControllerTelemetry, StripConfig, StripZone


def test_frame_scheduler_capacity_grids_and_future_targets():
    """Verify shared FrameScheduler capacity math, rational FPS grids, and uint32 wrap filtering."""
    sched = FrameScheduler()
    c_small = ControllerConfig(
        id="sm",
        name="Small",
        ip="10.0.0.1",
        enabled=True,
        strips=[StripConfig(pin=16, count=100, strip_type="ws281x", start_channel=0)],
    )
    c_big = ControllerConfig(
        id="big",
        name="Big",
        ip="10.0.0.2",
        enabled=True,
        strips=[StripConfig(pin=16, count=1200, strip_type="ws281x", start_channel=0)],
    )
    assert estimate_controller_buf_cap(c_small) == 64
    assert estimate_controller_buf_cap(c_big) == 20
    assert estimate_controller_wire_time_us(c_small) >= 3000
    assert max_controller_fps(c_small) > 200.0

    # Fleet safe lookahead must be constrained by the tightest enabled controller
    assert sched.compute_safe_lookahead_ms([c_small, c_big], fps=100, requested_lookahead_ms=250) == 150
    assert sched.compute_safe_lookahead_ms([c_small, c_big], fps=40, requested_lookahead_ms=250) == 250

    # Live telemetry buf_cap & wire_time_us override static estimates
    tmap = {
        "big": ControllerTelemetry(id="big", online=True, buf_cap=12, wire_time_us=18_500, last_seen=time.time())
    }
    assert sched.compute_safe_lookahead_ms([c_small, c_big], fps=100, requested_lookahead_ms=250, telemetry_map=tmap) == 80
    assert sched.compute_wire_floor_ms([c_small, c_big], telemetry_map=tmap) == 29  # ceil(18.5) + 10

    # Ambient / Sequencer / Bridge lookahead policies share the same fleet capacity bound
    class _DummyPlugin:
        def get_show_lead_ms(self) -> int:
            return 45

        def has_active_show_lights(self) -> bool:
            return True

    plugs = [_DummyPlugin()]
    assert sched.compute_ambient_lookahead_ms([c_big], fps=100, requested_lookahead_ms=250, is_sync_test=False, show_plugins=plugs) == 80
    assert sched.compute_ambient_lookahead_ms([c_big], fps=100, requested_lookahead_ms=250, is_sync_test=True, show_plugins=plugs) == 150
    assert sched.compute_sequencer_lookahead_ms([c_big], fps=100, requested_lookahead_ms=250, show_plugins=plugs) == 80
    assert sched.compute_bridge_lookahead_ms([c_big], requested_lookahead_ms=250, show_plugins=plugs, fps=100) == 80
    assert sched.compute_ambient_lookahead_ms([c_big], fps=100, requested_lookahead_ms=250, is_sync_test=False, show_plugins=[]) == 55

    # Rational FPS grid maintains exact zero-drift cadence over 140 frames @ 140 Hz (1.000000 s exact!)
    t0_us = 10_000_000
    first_us, _, _ = sched.advance_idle_grid(t0_us, fps=140, lookahead_us=60_000, interactive=False)
    last_us = first_us
    for step_i in range(1, 141):
        sim_now = t0_us + (step_i * 1_000_000) // 140
        last_us, _, _ = sched.advance_idle_grid(sim_now, fps=140, lookahead_us=60_000, interactive=False)
    assert last_us - first_us == 1_000_000, f"140 Hz grid drifted: {last_us - first_us} us"

    # Interactive mode switches to immediate zero-lookahead and resets grid for clean resnap
    t_int, _, _ = sched.advance_idle_grid(20_000_000, fps=60, lookahead_us=60_000, interactive=True)
    assert t_int == 20_000_000
    assert sched.next_idle_target_us == 0

    # uint32 wrap-around future-target filtering
    wrap_now = 0xFFFFFFF0
    targets = [0xFFFFFFE5, 0xFFFFFFF8, 0x00000010, 0x00000010, 0x00000500, 0xFFFFFF00]
    live = sched.collect_live_future_targets(targets, wrap_now)
    assert live == [0xFFFFFFE5, 0xFFFFFFF8, 0x00000010]


def test_show_playback_clock_preroll_pause_seek_and_media_pll():
    """Verify ShowPlaybackClock zero-skip preroll, pause-seek, A/V offset, and non-shadowing media PLL."""
    # 1. Short 200 ms show (8 frames @ 40 FPS, step=25ms) with 250 ms lookahead -> sends ALL 8 frames 0..7!
    t0 = 1_000_000
    la = 250_000
    clk = ShowPlaybackClock(
        step_time_ms=25,
        frame_count=8,
        duration_sec=0.200,
        t0_us=t0,
        init_lookahead_us=la,
        init_total_av_offset_us=0,
    )
    assert clk.should_launch_media(t0) is False
    assert clk.should_launch_media(t0 + la) is True

    emitted: list[int] = []
    now = t0
    for _ in range(20):
        dec = clk.next_frame_decision(now, lookahead_us=la)
        if dec.action == "send":
            emitted.append(dec.frame_idx)
            assert dec.target_pi_us == clk.show_origin_us + dec.frame_idx * 25_000
            clk.mark_frame_sent(dec.frame_idx)
        elif dec.action == "wait_next":
            now += max(1_000, dec.wait_us)
        elif dec.action == "wait_drain":
            now += 50_000
        elif dec.action == "complete":
            break
    assert emitted == list(range(8)), f"Expected all 8 frames 0..7, got {emitted}"

    # 2. Pause -> seek to 3.0s -> wait 2.0s paused -> resume -> MUST emit frame 60 (3.0s @ 20 FPS), NOT frame 0!
    clk2 = ShowPlaybackClock(
        step_time_ms=50,
        frame_count=200,
        duration_sec=10.0,
        t0_us=5_000_000,
        init_lookahead_us=200_000,
        init_total_av_offset_us=0,
    )
    clk2.on_pause(5_100_000)
    seek_sec, seek_idx = clk2.apply_seek(3.0, now_us=5_200_000, total_av_offset_us=0, paused=True)
    assert abs(seek_sec - 3.0) < 1e-6 and seek_idx == 60
    assert clk2.pause_started_us == 5_200_000
    # Unpause 2 full seconds later
    clk2.on_resume(7_200_000)
    assert abs(clk2.current_position_sec(7_200_000) - 3.0) < 1e-6
    dec_after = clk2.next_frame_decision(7_200_000, lookahead_us=200_000)
    assert dec_after.action == "send" and dec_after.frame_idx == 60

    # 3. Media PLL: 2 initial locks, gentle rate-limited slew, AND frame_step_us MUST remain immutable!
    orig_step_us = clk2.frame_step_us
    clk2.apply_media_pll(media_pos_sec=3.02, poll_now_us=7_220_000, total_av_offset_us=0)
    clk2.apply_media_pll(media_pos_sec=3.52, poll_now_us=7_720_000, total_av_offset_us=0)
    assert clk2.pll_lock_snaps == 2
    # Introduce 40 ms drift -> should slew smoothly by <= max_pll_slew_us without corrupting frame_step_us
    delta = clk2.apply_media_pll(media_pos_sec=3.98, poll_now_us=8_220_000, total_av_offset_us=0)
    assert abs(delta) <= clk2.max_pll_slew_us
    assert clk2.frame_step_us == orig_step_us == 50_000

    # Single huge outlier (>350 ms) is ignored until 2 consecutive reads confirm a true jump
    before_origin = clk2.show_origin_us
    assert clk2.apply_media_pll(media_pos_sec=6.0, poll_now_us=8_720_000, total_av_offset_us=0) == 0
    assert clk2.show_origin_us == before_origin
    snap = clk2.apply_media_pll(media_pos_sec=6.5, poll_now_us=9_220_000, total_av_offset_us=0)
    assert snap != 0 and clk2.frame_step_us == orig_step_us


def test_configuration_store_atomic_recovery_and_coalescing():
    """Verify ConfigurationStore atomic writes, .bak power-loss recovery, and background coalescing."""
    with tempfile.TemporaryDirectory() as tmp:
        cfg_path = os.path.join(tmp, "settings.json")
        stop_ev = threading.Event()
        holder = [AppConfig()]
        store = ConfigurationStore(cfg_path, get_current_config=lambda: holder[0], stop_event=stop_ev)

        holder[0] = store.load()
        assert os.path.isfile(cfg_path) and os.path.isfile(cfg_path + ".bak")

        # Start background writer and issue rapid deferred updates
        store.start_writer()
        try:
            for bri in (100, 120, 140, 185):
                with store.cfg_lock:
                    holder[0].global_brightness = bri
                    rev, payload = store.next_payload_unlocked(holder[0], defer_save=True)
                store.persist_payload(rev, payload, defer_save=True)
            store.flush_pending()
        finally:
            stop_ev.set()
            store.stop_writer()

        # Corrupt primary settings.json (simulating power loss) -> store.load() recovers from .bak!
        with open(cfg_path, "w", encoding="utf-8") as f:
            f.write("{corrupted-truncated-json")
        store2 = ConfigurationStore(cfg_path, get_current_config=lambda: holder[0], stop_event=threading.Event())
        recovered = store2.load()
        assert recovered.global_brightness == 185


def test_channel_mapper_rgb_rgbw_5ch_and_postprocess():
    """Verify ChannelMapper RGB/RGBW/5-ch packing, FSEQ white extraction, and zone reversal."""
    rgb = np.array([[255, 255, 255], [200, 100, 50]], dtype=np.uint8)

    # DDP wire format is standardized on logical RGB / RGBW / RGBCCT (firmware applies physical color_order once)
    s_grb = StripConfig(pin=16, count=2, strip_type="ws281x", color_order="GRB")
    assert pack_rgb_u8_for_strip(rgb, s_grb) == bytes([255, 255, 255, 200, 100, 50])

    s_rgbw = StripConfig(pin=16, count=2, strip_type="sk6812_rgbw", color_order="GRBW")
    # Pixel 0 white (255,255,255) -> (0,0,0,255); Pixel 1 (200,100,50) -> w=50, logical RGBW (150,50,0,50)
    assert pack_rgb_u8_for_strip(rgb, s_rgbw) == bytes([0, 0, 0, 255, 150, 50, 0, 50])

    s_5ch = StripConfig(pin=16, count=2, strip_type="fw1906")
    packed5 = pack_rgb_u8_for_strip(rgb, s_5ch)
    assert len(packed5) == 10 and packed5[0:4] == bytes([0, 0, 0, 255]) and packed5[4] == 165

    # FSEQ 3-ch RGB -> 4-ch rgb_auto_white extraction
    ctrl = ControllerConfig(
        id="cm1",
        name="MapperNode",
        ip="10.0.0.9",
        enabled=True,
        fseq_start_channel=1,
        strips=[
            StripConfig(
                pin=16,
                count=2,
                strip_type="sk6812_rgbw",
                fseq_mode="rgb_auto_white",
                zones=[StripZone(name="Z0", start_led=0, stop_led=2, reversed=True, power=True, brightness=255)],
            )
        ],
    )
    raw_fseq = bytes([255, 255, 255, 100, 50, 20])
    extracted = extract_controller_fseq_frame(ctrl, raw_fseq)
    assert extracted == bytes([0, 0, 0, 255, 80, 30, 0, 20])

    # Zone reversal + 50% scale_map post-processing
    post = apply_strip_postprocess(ctrl, extracted, scale_map={"zone:cm1:0:0": 128})
    # Reversed -> pixel 1 comes first (80,30,0,20) scaled by ~128/255, then pixel 0 (0,0,0,255) scaled by ~128/255
    assert post[0] == (80 * 128) // 255
    assert post[7] == (255 * 128) // 255
    assert ChannelMapper.get_strip_bri_lut(255)[123] == 123


def test_ordered_temporal_dithering_and_judder_free_per_controller_grid():
    """Verify chroma-locked 2-phase temporal dithering (zero color noise, zero spatial gaps,
    auto-disabled below 100 Hz) and judder-free per-controller timestamp grids."""
    from tetramanager.effects import render_fast_chase_controller
    from tetramanager.engine import dither_float_to_u8, pack_rgb_float_dithered, quantize_dithered_u8
    from tetramanager.engine.channel_mapper import resolve_strip_scale_factors

    # 1. Exact endpoints & exact integers NEVER sparkle or droop
    for ph in range(8):
        assert quantize_dithered_u8(0.0, 0, 0, ph) == 0
        assert quantize_dithered_u8(255.0, 0, 0, ph) == 255
        assert quantize_dithered_u8(200.0, 3, 1, ph) == 200

    # 2. Fractional PWM 0.5 alternates strictly 0,1,0,1 (68-100 Hz @ 136-200 FPS)
    #    and switches to flicker-free nearest rounding when eff_fps < 100 Hz
    half_seq = [quantize_dithered_u8(0.5, 0, 0, ph, eff_fps=200.0) for ph in range(8)]
    assert half_seq == [0, 1, 0, 1, 0, 1, 0, 1], f"Expected alternating 0/1 for 0.5, got {half_seq}"
    low_fps_seq = [quantize_dithered_u8(0.5, 0, 0, ph, eff_fps=60.0) for ph in range(4)]
    assert low_fps_seq == [1, 1, 1, 1], f"Expected flicker-free rounding <100 Hz, got {low_fps_seq}"
    # Dim sub-0.25 values stay strictly 0 (zero 17-25 Hz zombie strobe!)
    sub_qtr = [quantize_dithered_u8(0.15, 0, 0, ph, eff_fps=200.0) for ph in range(8)]
    assert sub_qtr == [0] * 8, f"Expected clean black below 0.25, got {sub_qtr}"

    # 3. Chroma-lock invariant: neutral gray/white NEVER flashes green/magenta/yellow!
    s_rgb = StripConfig(pin=16, count=4, strip_type="ws281x", color_order="GRB")
    dark_f = np.full((4, 3), 0.08, dtype=np.float32)  # (0.08^2.2)*128 = 0.495 -> clean 0/1 white!
    pulses = 0
    for ph in range(4):
        packed = pack_rgb_float_dithered(dark_f, s_rgb, frame_idx=ph, brightness=128, gamma=2.2, eff_fps=200.0)
        for p in range(4):
            r, g, b = packed[p * 3 : p * 3 + 3]
            assert r == g == b, f"Chroma split on neutral white pixel at ph={ph}: {(r, g, b)}"
        pulses += packed[0]
    assert pulses == 2, f"Expected exact 50% duty cycle (2/4) for PWM ~0.5, got {pulses}"
    # Exact black float 0.0 stays strictly 0 across all phases
    zero_f = np.zeros((4, 3), dtype=np.float32)
    for ph in range(4):
        assert pack_rgb_float_dithered(zero_f, s_rgb, frame_idx=ph, brightness=255, gamma=2.2) == bytes(12)
        assert dither_float_to_u8(np.zeros((4, 3), dtype=np.float32), ph).max() == 0

    # 4. Fast Chase dim tail on a dimmed wall strip (brightness=65) must have ZERO chroma glitches
    #    (no stray green/yellow/magenta pixels) and ZERO dark gaps along the dim red tail!
    c_fw = ControllerConfig(
        id="fw",
        name="FrontWall",
        ip="10.0.0.11",
        enabled=True,
        strips=[StripConfig(pin=16, count=106, strip_type="ws281x", color_order="RGB", brightness=65)],
    )
    scales = [resolve_strip_scale_factors(c_fw, 0)]
    for ph in range(8):
        raw = render_fast_chase_controller(
            c_fw, t_sec=1.234, speed=0.25, gamma=1.0, brightness=255,
            frame_idx=ph, wire_ready=True, eff_fps=145.6, strip_scales=scales,
        )
        post = apply_strip_postprocess(c_fw, raw, skip_brightness=True)
        for p in range(106):
            r, g, b = post[p * 3 : p * 3 + 3]
            # Leading white/cyan edge must never split into pure green (0,1,0) or pure blue (0,0,1)
            assert not (r == 0 and g == 1 and b == 0), f"Stray pure-green glitch at px={p}, ph={ph}"
            assert not (r == 0 and g == 0 and b == 1), f"Stray pure-blue glitch at px={p}, ph={ph}"
            # Dim red tail (max <= 8, red-dominant) must be pure crimson (zero green/yellow/magenta speckle!)
            if 1 <= r <= 8 and max(g, b) <= 8 and r > max(g, b):
                assert g == 0 and b == 0, f"Chromatic tail speckle at px={p}, ph={ph}: {(r, g, b)}"
            # No 1-pixel dark gap (lit, 0, lit) inside a smooth tail
            if 0 < p < 105:
                prev_r = post[(p - 1) * 3]
                next_r = post[(p + 1) * 3]
                if prev_r > 0 and r == 0 and next_r > 0:
                    assert False, f"Dark gap inside tail at px={p}, ph={ph}: prev={prev_r}, cur=0, next={next_r}"

    # 5. Per-controller judder-free timestamp grid for wire-limited strip @ 200 Hz (no 5ms/10ms 3:2 pulldown!)
    sched = FrameScheduler()
    c_wall = ControllerConfig(
        id="wall",
        name="BackWall",
        ip="10.0.0.10",
        enabled=True,
        strips=[StripConfig(pin=16, count=114, strip_type="fw1906", start_channel=0)],
    )
    telem_wall = ControllerTelemetry(id="wall", online=True, buf_cap=64, wire_time_us=6866, last_seen=time.time())
    emitted_us: list[int] = []
    for tick in range(40):
        g_us = 10_000_000 + tick * 5_000  # 200 Hz global grid
        res = sched.next_controller_ambient_target(c_wall, 200.0, 200, g_us, telemetry=telem_wall)
        if res is not None:
            emitted_us.append(res[0])
    gaps_us = [emitted_us[i + 1] - emitted_us[i] for i in range(len(emitted_us) - 1)]
    assert len(gaps_us) >= 20
    # Every gap must be rock-steady ~7266 us (wire_time_us + 400 us, ZERO 5ms/10ms judder!)
    assert min(gaps_us) >= 7_200 and max(gaps_us) <= 7_400 and (max(gaps_us) - min(gaps_us)) <= 10, (
        f"Per-node grid still juddery: {gaps_us[:10]}"
    )


def test_smooth_on_off_fade_no_udp_storm_and_float_scale_precision():
    """Verify On/Off fades never trigger a 32-slot UDP storm on v1.6.1+ nodes, preserve
    float scale precision on dimmed strips, and stay in immediate mode through 800 ms+ fades."""
    from tetramanager.effects import render_solid_controller
    from tetramanager.engine import ShowEngine
    from tetramanager.engine.channel_mapper import resolve_strip_scale_factors
    from tetramanager.models import AppConfig, EffectOverride
    from tetramanager.time_sync import master_clock_ms

    with tempfile.TemporaryDirectory() as tmp:
        eng = ShowEngine(base_dir=tmp)
        c1 = ControllerConfig(
            id="fw_node",
            name="FrontWall",
            ip="10.0.0.70",
            enabled=True,
            strips=[StripConfig(pin=16, count=10, strip_type="ws281x", color_order="RGB", brightness=65)],
        )
        cfg = AppConfig(
            idle_mode="solid",
            solid_color=[255, 136, 0],
            global_brightness=157,
            gamma=1.0,
            power_on_ms=650,
            power_off_ms=800,
            controllers=[c1],
        )
        eng.config = cfg
        eng._config_store.rev += 1
        eng.controllers._telemetry["fw_node"] = ControllerTelemetry(
            id="fw_node", online=True, fw="1.6.3", buf_cap=64, wire_time_us=5000, last_seen=time.time()
        )

        # 1. Float scale_map preserves fractional sub-1.0 fade tail (no coarse integer stair-step!)
        eng._step_controller_fades(c1, 0.01, global_on_ms=650, global_off_ms=800)  # seed ON
        c1.strips[0].power = False
        frac_seen = False
        sub1_seen = False
        for _ in range(120):
            s_map, _, _, fading = eng._step_controller_fades(
                c1, 0.008, global_on_ms=650, global_off_ms=800
            )
            val = s_map["strip:fw_node:0"]
            if 0.0 < val < 65.0 and abs(val - round(val)) > 0.05:
                frac_seen = True
            if 0.1 < val < 0.9:
                sub1_seen = True
        assert frac_seen, "scale_map lost fractional precision during incandescent fade!"
        assert sub1_seen, "scale_map snapped to 0 prematurely instead of smoothly traversing (0.1..0.9)!"

        # Solid renderer applies float strip scale + 2x4 balanced chroma-locked wash dithering cleanly
        c1.strips[0].power = True
        scales = [resolve_strip_scale_factors(c1, 0, scale_map={"strip:fw_node:0": 1.3})]
        f0 = render_solid_controller(c1, [255, 136, 0], brightness=157, gamma=1.0, frame_idx=0, eff_fps=135.0, strip_scales=scales)
        f1 = render_solid_controller(c1, [255, 136, 0], brightness=157, gamma=1.0, frame_idx=1, eff_fps=135.0, strip_scales=scales)
        # Red PWM = 0.80 -> 3/4 pixels lit on BOTH even & odd frames (0% macro-ripple!)
        # Green PWM = 0.427 -> 2/4 pixels lit on BOTH even & odd frames, and R >= G >= B on every pixel!
        assert sum(f0[p * 3] for p in range(4)) == 3 and sum(f1[p * 3] for p in range(4)) == 3
        assert sum(f0[p * 3 + 1] for p in range(4)) == 2 and sum(f1[p * 3 + 1] for p in range(4)) == 2
        for p in range(10):
            assert f0[p * 3] >= f0[p * 3 + 1] >= f0[p * 3 + 2] == 0
            assert f1[p * 3] >= f1[p * 3 + 1] >= f1[p * 3 + 2] == 0

        # 2. v1.6.1+ node entering interactive slider mode after 32 lookahead frames sends ZERO overwrite storms!
        now_ms = master_clock_ms()
        eng._idle_sent_targets.clear()
        for k in range(1, 33):
            eng._idle_sent_targets.append((now_ms + k * 8) & 0xFFFFFFFF)

        sent_calls: list[tuple[bool, int]] = []

        def _cap(frames, target_ms, brightness=255, gamma=1.0, pace_window_sec=0.0, immediate=False):
            sent_calls.append((bool(immediate), len(frames)))

        eng.streamer.send_paced_frames = _cap  # type: ignore[assignment]
        eng._notify_interactive_control(0.65)
        # Simulate that initial 0.65s window already elapsed while 800 ms fade is STILL active!
        eng._interactive_until_mono = time.monotonic() - 0.05
        eng._fader.sync_power("pwr:strip:fw_node:0", True)
        c1.strips[0].power = False  # trigger 800 ms OFF fade
        eng._idle_wake.set()
        for _ in range(3):
            eng._idle_wake.set()
            eng._run_idle_step()

        imm_calls = [c for c in sent_calls if c[0]]
        non_imm_calls = [c for c in sent_calls if not c[0]]
        assert len(imm_calls) == 3, f"Expected 3 immediate fade frames (no mid-fade 300ms freeze!), got {sent_calls}"
        assert len(non_imm_calls) == 0, f"Unexpected legacy overwrite storm on v1.6.3 node: {non_imm_calls}"
        assert len(eng._idle_sent_targets) == 0, "Expected _idle_sent_targets cleared on interactive entry"


def test_rgbcct_2x4_wash_dither_and_hardware_buffered_master_fade():
    """Verify 2x4 balanced wash dither gives 4x sub-bit resolution with 0% macro-ripple on dimmed
    FW1906 RGBCCT walls, and autonomous Master On/Off fades flush once then run hardware-buffered."""
    from tetramanager.effects import WarmWhiteShimmerEffect
    from tetramanager.engine import ShowEngine
    from tetramanager.engine.channel_mapper import resolve_strip_scale_factors
    from tetramanager.models import AppConfig, WarmWhiteConfig
    from tetramanager.time_sync import master_clock_ms

    # 1. 114-LED FW1906 RGBCCT Back-Wall (bri=63, GBRI=157 -> WW=17.45, CW=21.33):
    #    Every 4-pixel patch yields 0.25 PWM resolution with 0% frame-to-frame macro-ripple!
    c_bw = ControllerConfig(
        id="bw",
        name="BackWall",
        ip="10.0.0.39",
        enabled=True,
        strips=[StripConfig(pin=16, count=114, strip_type="fw1906", color_order="RGB", brightness=63)],
    )
    ww_eff = WarmWhiteShimmerEffect()
    ww_cfg = WarmWhiteConfig(brightness=255, warmth=0.0, fps=185)
    distinct_levels: set[float] = set()
    for step in range(40):
        # Sweep WW from 0.0 up to ~4.0 in fine float fade increments
        scale_val = (step / 40.0) * 14.0
        scales = [resolve_strip_scale_factors(c_bw, 0, scale_map={"strip:bw:0": scale_val})]
        b0 = ww_eff.render_controller(c_bw, 0.0, ww_cfg, brightness=157, frame_idx=0, eff_fps=136.0, strip_scales=scales)
        b1 = ww_eff.render_controller(c_bw, 0.0, ww_cfg, brightness=157, frame_idx=1, eff_fps=136.0, strip_scales=scales)
        # Adjacent 4-LED block sums MUST match between even & odd frames (0% wall macro-ripple!)
        ww_sum0 = sum(b0[p * 5 + 3] for p in range(4))
        ww_sum1 = sum(b1[p * 5 + 3] for p in range(4))
        cw_sum0 = sum(b0[p * 5 + 4] for p in range(4))
        cw_sum1 = sum(b1[p * 5 + 4] for p in range(4))
        assert ww_sum0 == ww_sum1, f"WW macro-ripple detected at step={step}: {ww_sum0} vs {ww_sum1}"
        assert cw_sum0 == cw_sum1, f"CW macro-ripple detected at step={step}: {cw_sum0} vs {cw_sum1}"
        # Dedicated WW/CW channels must NEVER twinkle 0<->1 across pixels at the bottom of a fade!
        ww_px0 = [b0[p * 5 + 3] for p in range(4)]
        cw_px0 = [b0[p * 5 + 4] for p in range(4)]
        assert not (0 in ww_px0 and 1 in ww_px0), f"Sub-1.0 WW 0<->1 shimmer detected at step={step}: {ww_px0}"
        assert not (0 in cw_px0 and 1 in cw_px0), f"Sub-1.0 CW 0<->1 shimmer detected at step={step}: {cw_px0}"
        distinct_levels.add(ww_sum0 + cw_sum0)
    # 2x4 wash dither yields many more smooth sub-bit steps across [1..4] than plain integer (<=9)
    assert len(distinct_levels) >= 15, f"Expected >=15 fine sub-bit wash steps, got {len(distinct_levels)}"

    # 2. Autonomous Master Power toggle flushes once (immediate=True), then streams hardware-buffered
    #    timestamped frames (immediate=False, <=45 ms lookahead) so 6.9 ms FW1906 walls never jitter!
    with tempfile.TemporaryDirectory() as tmp:
        eng = ShowEngine(base_dir=tmp)
        eng.config = AppConfig(
            idle_mode="warm_white_shimmer",
            warm_white=WarmWhiteConfig(brightness=255, warmth=0.0, fps=185),
            global_brightness=157,
            gamma=1.0,
            lookahead_ms=300,
            power_on_ms=650,
            power_off_ms=800,
            controllers=[c_bw],
        )
        eng._config_store.rev += 1
        eng.controllers._telemetry["bw"] = ControllerTelemetry(
            id="bw", online=True, fw="1.6.3", buf_cap=64, wire_time_us=6866, last_seen=time.time()
        )
        eng._step_controller_fades(c_bw, 0.01, global_on_ms=650, global_off_ms=800)  # seed ON

        captured: list[tuple[bool, int, int]] = []

        def _cap(frames, target_ms, brightness=255, gamma=1.0, pace_window_sec=0.0, immediate=False):
            captured.append((bool(immediate), int(target_ms), master_clock_ms()))

        eng.streamer.send_paced_frames = _cap  # type: ignore[assignment]
        eng.set_master_power(False)

        for _ in range(5):
            eng._idle_wake.set()
            eng._run_idle_step()

        assert len(captured) >= 3, f"Expected >=3 fade frames emitted, got {captured}"
        assert captured[0][0] is True, f"Tick 0 must send 1-shot immediate flush, got {captured}"
        buffered = captured[1:]
        assert all(not imm for imm, _, _ in buffered), f"Subsequent fade ticks must be hardware-buffered, got {captured}"
        for _, tgt_ms, now_ms in buffered:
            lead = ((tgt_ms - now_ms + 0x80000000) & 0xFFFFFFFF) - 0x80000000
            assert 10 <= lead <= 75, f"Expected crisp ~40 ms hardware fade buffer, got lead={lead} ms"


def test_hue_dtls_telemetry_headroom_and_congestion_diagnostics() -> None:
    """Verify Hue DTLS queue headroom, underrun tracking, layout cache, and ping/verdict diagnostics."""
    from tetramanager.plugins.hue.diagnostics import (
        build_congestion_verdict,
        parse_ping_output,
    )
    from tetramanager.plugins.hue.models import HueConfig
    from tetramanager.plugins.hue.streamer import HueEntertainmentStreamer, _xyb_changed

    # 1. Finer 16-bit brightness dedup threshold catches slow cosine breathing steps (0.00005)
    assert not _xyb_changed([(0, 0.45000, 0.41000, 0.800000)], [(0, 0.45001, 0.41001, 0.800005)])
    assert _xyb_changed([(0, 0.45000, 0.41000, 0.800000)], [(0, 0.45000, 0.41000, 0.800050)])

    # 2. HueEntertainmentStreamer DTLS queue margin & underrun detection (zero false positives on hold!)
    area = "c1ca146d-b169-44ed-b2ee-4f9e8bbd15e9"
    cfg = HueConfig(
        enabled=True,
        bridge_ip="192.168.0.245",
        area_id=area,
        username="u",
        client_key="00" * 16,
        max_fps=50,
        latency_offset_ms=60,
        smoothing_ms=25,
    )
    hs = HueEntertainmentStreamer(lambda: cfg)
    t0 = 10_000_000
    # Submit 6 frames spaced by 5.4 ms (185 Hz producer) with +95 ms lookahead
    for i in range(6):
        hs.submit_frame(t0 + 60_000 + i * 5_405, [(0, 20.0 * i, 10.0, 5.0, 0.0, 0.0)])

    # Sample at t0 + 65 ms -> queue still has ~22 ms headroom and 0 underruns
    out = hs._sample_interpolated_frame(t0 + 65_000)
    assert out is not None
    st = hs.get_dtls_stats(cfg)
    assert st["queue_underruns"] == 0
    assert st["queue_depth"] >= 4
    assert st["queue_margin_ms"] is not None and st["queue_margin_ms"] > 20.0

    # Sample past the newest queued frame while actively streaming -> counts 1 real underrun!
    out2 = hs._sample_interpolated_frame(t0 + 120_000)
    assert out2 is not None
    st2 = hs.get_dtls_stats(cfg)
    assert st2["queue_underruns"] == 1
    assert st2["queue_min_margin_ms"] is not None and st2["queue_min_margin_ms"] < 0.0

    # After flush_and_hold (paused state), sampling in the future MUST NOT increment underruns
    hs.flush_and_hold([(0, 100.0, 100.0, 100.0, 0.0, 0.0)])
    hs._sample_interpolated_frame(t0 + 500_000)
    assert hs.get_dtls_stats(cfg)["queue_underruns"] == 1

    hs.reset_dtls_stats()
    assert hs.get_dtls_stats(cfg)["queue_underruns"] == 0

    # 3. Ping parser handles Linux iputils, Windows, and 100% packet loss outputs
    linux_ping = (
        "PING 192.168.0.245 (192.168.0.245) 56(84) bytes of data.\n"
        "--- 192.168.0.245 ping statistics ---\n"
        "20 packets transmitted, 20 received, 0% packet loss, time 952ms\n"
        "rtt min/avg/max/mdev = 0.683/0.863/1.961/0.192 ms\n"
    )
    p_lin = parse_ping_output(linux_ping)
    assert p_lin["ok"] is True and p_lin["loss_pct"] == 0.0
    assert p_lin["avg_ms"] == 0.86 and p_lin["max_ms"] == 1.96 and p_lin["jitter_ms"] == 0.19

    win_ping = (
        "Packets: Sent = 4, Received = 4, Lost = 0 (0% loss),\n"
        "Minimum = 1ms, Maximum = 5ms, Average = 2ms\n"
    )
    p_win = parse_ping_output(win_ping)
    assert p_win["ok"] is True and p_win["avg_ms"] == 2.0 and p_win["max_ms"] == 5.0

    dead_ping = "20 packets transmitted, 0 received, 100% packet loss, time 1000ms\n"
    p_dead = parse_ping_output(dead_ping)
    assert p_dead["ok"] is False and p_dead["loss_pct"] == 100.0

    # 4. Congestion verdict cleanly isolates Pi vs. LAN vs. Hue Bridge / Zigbee RF
    clean_v = build_congestion_verdict(
        hue_mode="entertainment",
        dtls_stats={"queue_underruns": 0, "queue_min_margin_ms": 25.0, "gap_max_ms": 21.0, "target_period_ms": 20.0, "target_fps": 40, "smoothing_ms": 25},
        bridge_ping={"ok": True, "sent": 20, "received": 20, "loss_pct": 0.0, "avg_ms": 0.86, "max_ms": 1.9, "jitter_ms": 0.2},
        router_ping={"ok": True, "sent": 20, "received": 20, "loss_pct": 0.0, "avg_ms": 0.5, "max_ms": 0.9, "jitter_ms": 0.1},
        esp_pings=[{"name": "Back-Wall", "ok": True, "loss_pct": 0.0, "avg_ms": 5.2, "max_ms": 13.7}],
        bridge_rf={"ok": True, "zigbee_channel": "channel_25", "ent_bulbs_disconnected": [], "stream_proxy_is_bridge": False},
        host_net={"interfaces": [{"name": "eth0", "tx_dropped": 0, "tx_errors": 0}], "load_1m": 0.25, "cpu_count": 4},
    )
    assert clean_v["level"] == "ok"
    assert "Zigbee RF" in clean_v["headline"]

    underrun_v = build_congestion_verdict(
        hue_mode="entertainment",
        dtls_stats={"queue_underruns": 4, "queue_min_margin_ms": -3.2, "gap_max_ms": 21.0, "target_period_ms": 20.0, "target_fps": 50, "smoothing_ms": 0},
        bridge_ping={"ok": True, "sent": 20, "received": 20, "loss_pct": 0.0, "avg_ms": 0.86, "max_ms": 1.9, "jitter_ms": 0.2},
        router_ping=None,
        esp_pings=[],
        bridge_rf=None,
        host_net={"interfaces": [], "load_1m": 0.3, "cpu_count": 4},
    )
    assert underrun_v["level"] == "warn"
    assert "ran dry 4 time" in underrun_v["headline"]

    lan_loss_v = build_congestion_verdict(
        hue_mode="entertainment",
        dtls_stats={"queue_underruns": 0, "queue_min_margin_ms": 28.0, "gap_max_ms": 20.4, "target_period_ms": 20.0, "target_fps": 40, "smoothing_ms": 25},
        bridge_ping={"ok": True, "sent": 20, "received": 17, "loss_pct": 15.0, "avg_ms": 1.1, "max_ms": 4.2, "jitter_ms": 0.8},
        router_ping=None,
        esp_pings=[],
        bridge_rf=None,
        host_net={"interfaces": [], "load_1m": 0.3, "cpu_count": 4},
    )
    assert lan_loss_v["level"] == "error"
    assert "packet loss" in lan_loss_v["headline"]

    # 5. O(1) cached home room layout reuses object on unchanged config and invalidates on _cfg_rev bump
    from tetramanager.engine import ShowEngine
    from tetramanager.models import EffectOverride

    with tempfile.TemporaryDirectory() as tmp:
        eng = ShowEngine(base_dir=tmp)
        l1 = eng._get_cached_home_room_layout(eng.config)
        l2 = eng._get_cached_home_room_layout(eng.config)
        assert l1 is l2
        eng._config_store.rev += 1
        l3 = eng._get_cached_home_room_layout(eng.config)
        assert l3 is not None and eng._home_room_layout_key[1] == eng._cfg_rev

        # 6. Global enable_dithering defaults to False (rock-steady integer output, zero temporal flicker)
        assert eng.config.enable_dithering is False
        c_wall = ControllerConfig(
            id="w1",
            name="Wall",
            ip="192.168.0.39",
            strips=[StripConfig(pin=16, count=16, strip_type="fw1906", color_order="RGB", brightness=63)],
        )
        eff_solid = EffectOverride(mode="solid", solid_color=[255, 0, 0])
        b_even = eng._render_effect_wire_buffer(c_wall, eff_solid, 0.0, 10, 1.0, None, 0, 0, 140, ctrl_eff_fps=140.0)
        b_odd = eng._render_effect_wire_buffer(c_wall, eff_solid, 0.0, 10, 1.0, None, 1, 1, 140, ctrl_eff_fps=140.0)
        assert b_even == b_odd, "Dithering OFF must produce zero temporal oscillation across even/odd frames"
        eng.config.enable_dithering = True
        b_on0 = eng._render_effect_wire_buffer(
            c_wall, eff_solid, 0.0, 10, 1.0, None, 0, 0, 140, ctrl_eff_fps=140.0, strip_scales=[(0.25, None)]
        )
        b_on1 = eng._render_effect_wire_buffer(
            c_wall, eff_solid, 0.0, 10, 1.0, None, 1, 1, 140, ctrl_eff_fps=140.0, strip_scales=[(0.25, None)]
        )
        assert b_on0 != b_on1, "Dithering ON should re-enable temporal alternation at 140 Hz"

        # 7. Zoned GPIO strips MUST auto-heal hidden parent strip.brightness < 255 to 255
        #    so zones keep full 8-bit PWM resolution and never black out at 1% global brightness!
        zoned_s = StripConfig(
            pin=16,
            count=114,
            strip_type="fw1906",
            brightness=63,
            zones=[
                StripZone(name="Back-Column", start_led=0, stop_led=36, brightness=255),
                StripZone(name="Back-Wall", start_led=36, stop_led=114, brightness=255),
            ],
        )
        assert zoned_s.brightness == 255
        c_zoned = ControllerConfig(id="zw", name="Back-Wall", ip="192.168.0.39", strips=[zoned_s])
        eng.config.enable_dithering = False
        b_1pct = eng._render_effect_wire_buffer(
            c_zoned,
            EffectOverride(mode="warm_white_shimmer"),
            0.0,
            3,  # 1% global brightness
            1.0,
            None,
            0,
            0,
            136,
            ctrl_eff_fps=136.0,
        )
        assert max(b_1pct) >= 1, "Zoned wall strip at 100% zone brightness must stay lit at 1% global brightness"
        # Updating brightness on a zoned parent strip must forward to zones and keep strip.brightness == 255
        eng.config.controllers = [c_zoned]
        eng.update_strip_state("zw", 0, brightness=120)
        assert eng.config.controllers[0].strips[0].brightness == 255
        assert [z.brightness for z in eng.config.controllers[0].strips[0].zones] == [120, 120]


def test_float_brightness_rounding_and_non_black_floor() -> None:
    """Verify half-up float rounding (default 0.5 black cutoff) and live-adjustable black_floor."""
    from tetramanager.ddp_streamer import build_brightness_gamma_lut
    from tetramanager.dither import MIN_LIT_PWM, quantize_pixel_u8, quantize_rgb_float_to_u8, round_pwm_u8
    from tetramanager.effects import (
        ShimmerEffect,
        WarmWhiteShimmerEffect,
        render_rainbow_controller,
        render_solid_controller,
    )
    from tetramanager.engine import ShowEngine
    from tetramanager.engine.channel_mapper import (
        apply_strip_postprocess,
        get_float_scale_lut,
        get_strip_bri_lut,
        pack_rgb_float_dithered,
        resolve_strip_scale_factors,
    )
    from tetramanager.models import AppConfig, EffectOverride, ShimmerConfig, WarmWhiteConfig, WhiteBalanceConfig

    assert MIN_LIT_PWM == 0.5
    assert AppConfig().black_floor == 0.5

    # 1. Default 0.5 cutoff: half-up float rounding (< 0.5 rounds cleanly down to black; >= 0.5 -> 1)
    assert round_pwm_u8(0.0) == 0
    assert round_pwm_u8(0.10) == 0
    assert round_pwm_u8(0.49) == 0
    assert round_pwm_u8(0.50) == 1
    assert round_pwm_u8(1.50) == 2
    assert round_pwm_u8(2.50) == 3

    # Lowered 0.1 floor keeps dim outputs lit down to 0.1; 0.0 keeps any >1e-6 lit; 0.8 cuts <0.8 to black
    assert round_pwm_u8(0.099, min_lit=0.1) == 0
    assert round_pwm_u8(0.10, min_lit=0.1) == 1
    assert round_pwm_u8(0.49, min_lit=0.1) == 1
    assert round_pwm_u8(0.0, min_lit=0.0) == 0
    assert round_pwm_u8(0.002, min_lit=0.0) == 1
    assert round_pwm_u8(0.75, min_lit=0.8) == 0
    assert round_pwm_u8(0.80, min_lit=0.8) == 1

    # 2. Hue-preserving pixel quantization across default (0.5), lowered (0.1), and raised (0.8) cutoffs
    assert quantize_pixel_u8((0.49, 0.25, 0.0)) == (0, 0, 0)
    assert quantize_pixel_u8((0.50, 0.20, 0.0)) == (1, 0, 0)
    assert quantize_pixel_u8((0.08, 0.04, 0.0), min_lit=0.1) == (0, 0, 0)
    assert quantize_pixel_u8((0.25, 0.0, 0.0), min_lit=0.1) == (1, 0, 0)
    assert quantize_pixel_u8((0.25, 0.25, 0.25), min_lit=0.1) == (1, 1, 1)
    assert quantize_pixel_u8((0.0, 0.0, 0.0, 0.20, 0.20), white_ch_start=3, min_lit=0.1) == (0, 0, 0, 1, 1)
    assert quantize_pixel_u8((0.70, 0.70, 0.0), min_lit=0.8) == (0, 0, 0)
    assert quantize_pixel_u8((0.85, 0.60, 0.0), min_lit=0.8) == (1, 1, 0)
    # Already-lit warm pixel must NOT artificially inflate tiny sub-0.5 blue channel
    assert quantize_pixel_u8((3.0, 1.26, 0.20), min_lit=0.1) == (3, 1, 0)

    # 3. Vectorized float -> uint8 (Custom Effects / AI Shaders with dithering OFF)
    arr = np.array(
        [
            [0.0, 0.0, 0.0],
            [0.09, 0.09, 0.09],
            [0.12, 0.0, 0.0],
            [0.20, 0.20, 0.20],
            [0.50, 2.50, 0.20],
        ],
        dtype=np.float32,
    )
    assert quantize_rgb_float_to_u8(arr).tolist() == [
        [0, 0, 0],
        [0, 0, 0],
        [0, 0, 0],
        [0, 0, 0],
        [1, 3, 0],
    ]
    assert quantize_rgb_float_to_u8(arr, min_lit=0.1).tolist() == [
        [0, 0, 0],
        [0, 0, 0],
        [1, 0, 0],
        [1, 1, 1],
        [1, 3, 0],
    ]
    assert quantize_rgb_float_to_u8(np.array([[0.70, 0.0, 0.0], [0.85, 0.0, 0.0]], dtype=np.float32), min_lit=0.8).tolist() == [
        [0, 0, 0],
        [1, 0, 0],
    ]

    # 4. Byte LUTs honor both default 0.5 and custom min_lit without cache collisions
    lut_def = get_strip_bri_lut(1)
    assert lut_def[0] == 0 and lut_def[127] == 0 and lut_def[128] == 1  # 127/255 = 0.498 < 0.5 <= 128/255
    lut_low = get_strip_bri_lut(1, min_lit=0.1)
    assert lut_low[0] == 0 and lut_low[25] == 0 and lut_low[26] == 1    # 25/255 = 0.098 < 0.1 <= 26/255
    gam_def = build_brightness_gamma_lut(1, 1.0)
    assert gam_def[127] == 0 and gam_def[128] == 1
    gam_low = build_brightness_gamma_lut(1, 1.0, min_lit=0.1)
    assert gam_low[0] == 0 and gam_low[25] == 0 and gam_low[26] == 1
    flut_def = get_float_scale_lut(0.001)  # 255 * 0.001 = 0.255 < 0.5 -> black by default
    assert flut_def[255] == 0
    flut_low = get_float_scale_lut(0.001, min_lit=0.1)  # 255 * 0.001 = 0.255 >= 0.1 -> lit
    assert flut_low[0] == 0 and flut_low[255] == 1 and flut_low[99] == 0 and flut_low[100] == 1

    # 5. Solid, Warm White, Shimmer, Rainbow, and Custom Effects respect adjustable min_lit
    ctrl_wall = ControllerConfig(
        id="w1",
        name="Back-Wall",
        ip="192.168.0.39",
        strips=[
            StripConfig(
                pin=16,
                count=8,
                strip_type="fw1906",
                white_balance=WhiteBalanceConfig(r=1.0, g=1.0, b=1.0, ww=0.8, cw=0.8),
                zones=[StripZone(name="Z0", start_led=0, stop_led=8, brightness=25)],  # ~10% zone
            )
        ],
    )
    scales = [resolve_strip_scale_factors(ctrl_wall, 0)]

    # Solid red at global=2 * zone=25/255 = 0.196: black at default 0.5, lit at min_lit=0.1
    b_sol_def = render_solid_controller(ctrl_wall, [255, 0, 0], brightness=2, gamma=1.0, frame_idx=0, eff_fps=0.0, strip_scales=scales)
    assert max(b_sol_def) == 0
    b_sol_low = render_solid_controller(ctrl_wall, [255, 0, 0], brightness=2, gamma=1.0, frame_idx=0, eff_fps=0.0, strip_scales=scales, min_lit=0.1)
    assert list(b_sol_low[:5]) == [1, 0, 0, 0, 0]
    # Solid red at global=1 * zone=20/255 = 0.078 < 0.1 -> cleanly black even at min_lit=0.1
    ctrl_dim = ctrl_wall.model_copy(deep=True)
    ctrl_dim.strips[0].zones[0].brightness = 20
    b_sol_off = render_solid_controller(ctrl_dim, [255, 0, 0], brightness=1, gamma=1.0, frame_idx=0, eff_fps=0.0, strip_scales=[resolve_strip_scale_factors(ctrl_dim, 0)], min_lit=0.1)
    assert max(b_sol_off) == 0

    # Warm White 4000K RGBCCT at global=3 * zone=25/255 * wb=0.8 (~0.12): black at 0.5, lit at 0.1
    ww = WarmWhiteShimmerEffect()
    b_ww_def = ww.render_controller(ctrl_wall, 0.0, WarmWhiteConfig(brightness=255, kelvin=4000), gamma=1.0, brightness=3, frame_idx=0, eff_fps=0.0, strip_scales=scales)
    assert max(b_ww_def) == 0
    b_ww_low = ww.render_controller(ctrl_wall, 0.0, WarmWhiteConfig(brightness=255, kelvin=4000), gamma=1.0, brightness=3, frame_idx=0, eff_fps=0.0, strip_scales=scales, min_lit=0.1)
    assert b_ww_low[3] == 1 and b_ww_low[4] == 1

    # Shimmer single-stage float scaling at global=3 * zone=25/255: lit at min_lit=0.1
    shim = ShimmerEffect()
    b_sh = shim.render_controller(ctrl_wall, 0.5, ShimmerConfig(intensity=0.2), gamma=1.0, brightness=3, frame_idx=0, enable_dither=False, strip_scales=scales, min_lit=0.1)
    assert max(b_sh) >= 1

    # Rainbow at global=2 * zone=25/255 (~0.196): black at default 0.5, lit at min_lit=0.1
    b_rb_def = render_rainbow_controller(ctrl_wall, 0.0, brightness=2, gamma=1.0, frame_idx=0, eff_fps=0.0, strip_scales=scales)
    assert max(b_rb_def) == 0
    b_rb_low = render_rainbow_controller(ctrl_wall, 0.0, brightness=2, gamma=1.0, frame_idx=0, eff_fps=0.0, strip_scales=scales, min_lit=0.1)
    assert max(b_rb_low) >= 1

    # Custom effect pack_rgb_float_dithered (dithering OFF) at 0.25 PWM -> black at 0.5, lit at 0.1
    rgb_low = np.full((8, 3), 0.25 / 255.0, dtype=np.float32)
    b_ce_def = pack_rgb_float_dithered(rgb_low, ctrl_wall.strips[0], frame_idx=0, brightness=255, gamma=1.0, enable_dither=False, eff_fps=0.0)
    assert max(b_ce_def) == 0
    b_ce_lit = pack_rgb_float_dithered(rgb_low, ctrl_wall.strips[0], frame_idx=0, brightness=255, gamma=1.0, enable_dither=False, eff_fps=0.0, min_lit=0.1)
    assert max(b_ce_lit) >= 1
    rgb_zero = np.full((8, 3), 0.05 / 255.0, dtype=np.float32)
    b_ce_off = pack_rgb_float_dithered(rgb_zero, ctrl_wall.strips[0], frame_idx=0, brightness=255, gamma=1.0, enable_dither=False, eff_fps=0.0, min_lit=0.1)
    assert max(b_ce_off) == 0

    # 6. apply_strip_postprocess combines ctrl * strip * zone in float and honors min_lit
    c_chain = ControllerConfig(
        id="ch",
        name="Chain",
        ip="127.0.0.1",
        brightness=15,
        strips=[StripConfig(pin=16, count=2, strip_type="ws281x", brightness=15)],
    )
    post_chain = apply_strip_postprocess(c_chain, bytes([255, 0, 0, 255, 0, 0]))
    # True float: 255 * (15/255) * (15/255) = 0.882 >= 0.5 -> rounds to 1 (old //255 produced 0!)
    assert list(post_chain[:3]) == [1, 0, 0]
    post_cut = apply_strip_postprocess(c_chain, bytes([255, 0, 0, 255, 0, 0]), min_lit=0.95)
    assert list(post_cut[:3]) == [0, 0, 0]

    # 7. ShowEngine live black_floor setting updates streamer & rendered output in real time
    with tempfile.TemporaryDirectory() as tmp:
        eng = ShowEngine(base_dir=tmp)
        assert eng.config.black_floor == 0.5
        assert eng.streamer.min_lit == 0.5
        eff_red = EffectOverride(mode="solid", solid_color=[255, 0, 0])
        b_eng_def = eng._render_effect_wire_buffer(ctrl_wall, eff_red, 0.0, 2, 1.0, None, 0, 0, 140, ctrl_eff_fps=140.0, strip_scales=scales)
        assert max(b_eng_def) == 0
        eng.update_settings({"black_floor": 0.1})
        assert eng.config.black_floor == 0.1
        assert eng.streamer.min_lit == 0.1
        b_eng_low = eng._render_effect_wire_buffer(ctrl_wall, eff_red, 0.0, 2, 1.0, None, 0, 0, 140, ctrl_eff_fps=140.0, strip_scales=scales)
        assert list(b_eng_low[:5]) == [1, 0, 0, 0, 0]
        eng.update_settings({"black_floor": 0.5})
        assert eng.streamer.min_lit == 0.5
        b_eng_back = eng._render_effect_wire_buffer(ctrl_wall, eff_red, 0.0, 2, 1.0, None, 0, 0, 140, ctrl_eff_fps=140.0, strip_scales=scales)
        assert max(b_eng_back) == 0


def test_static_lights_playback_behavior_and_realtime_overrides() -> None:
    """Verify static (non-show) light playback policies, live mid-show overrides, exact restore, and RBAC."""
    import os
    from fastapi.testclient import TestClient
    from tetramanager.models import AppConfig, EffectOverride, LightGroup, ShowItem
    from tetramanager.plugins.hue.models import HueChannelConfig
    from tetramanager.plugins.kasa.models import KasaDeviceConfig
    from tetramanager.room_layout import write_fseq_v2_zlib
    from tetramanager.server import create_app

    # 1. Verify defaults (turn_off by default)
    def_cfg = AppConfig()
    assert def_cfg.show_static_lights_mode == "turn_off"
    assert def_cfg.show_static_lights_dim_pct == 15
    assert def_cfg.show_static_lights_exclude_private is False
    assert def_cfg.show_static_lights_apply_sequencer is True
    assert def_cfg.show_static_lights_apply_bridge is True

    with tempfile.TemporaryDirectory() as tmp:
        app = create_app(base_dir=tmp, http_port=8443)
        eng = app.state.engine
        eng.security.set_ui_password("AdminStatic!1", enable=True)
        eng.security.set_guest_mode_enabled(True)

        # Create dummy FSEQ + Show
        fseq_path = os.path.join(eng.fseq_dir, "demo_static.fseq")
        write_fseq_v2_zlib(
            fseq_path,
            60,
            40,
            lambda: (bytes([120] * 60) for _ in range(20)),
            frame_count=20,
            step_ms=25,
        )
        eng.upsert_show(ShowItem(id="sh_pub", name="Public Show", fseq_file="demo_static.fseq", private=False))
        eng.upsert_show(ShowItem(id="sh_priv", name="Private Show", fseq_file="demo_static.fseq", private=True))

        eng.upsert_controller(
            ControllerConfig(
                id="c1",
                name="Wall",
                ip="192.168.0.50",
                fseq_start_channel=1,
                strips=[StripConfig(pin=16, count=10, strip_type="ws281x")],
            )
        )

        # Enable Hue with 1 Entertainment show bulb + 3 extra static bulbs
        eng.enable_plugin("hue")
        hue_plug = eng.plugins.get("hue")
        hue_plug.update_config(
            {
                "enabled": True,
                "bridge_ip": "192.168.0.245",
                "username": "u-test",
                "client_key": "00112233445566778899aabbccddeeff",
                "area_id": "area-1",
                "area_name": "Living Room",
                "channels": [
                    HueChannelConfig(channel_id=0, name="Lounge 1", power=True, brightness=255, in_entertainment=True, light_id="l-ent-0").model_dump(),
                    HueChannelConfig(channel_id=100, name="Edison Bulb", power=True, brightness=180, in_entertainment=False, light_id="l-ext-100").model_dump(),
                    HueChannelConfig(channel_id=101, name="Mud Room", power=False, brightness=255, in_entertainment=False, light_id="l-ext-101").model_dump(),
                    HueChannelConfig(channel_id=102, name="Bedroom Lamp", power=True, brightness=200, in_entertainment=False, private=True, light_id="l-ext-102").model_dump(),
                ],
            }
        )

        # Enable Kasa with dimmer, non-dimmable plug, and private dimmer
        eng.enable_plugin("kasa")
        kasa_plug = eng.plugins.get("kasa")
        kasa_plug.update_config(
            {
                "enabled": True,
                "devices": [
                    KasaDeviceConfig(id="k_dim", name="Kitchen Switch", ip="192.168.0.51", device_type="dimmer", power=True, brightness=210, supports_dimming=True).model_dump(),
                    KasaDeviceConfig(id="k_plug", name="Lamp Sign", ip="192.168.0.52", device_type="plug", power=True, brightness=255, supports_dimming=False).model_dump(),
                    KasaDeviceConfig(id="k_priv", name="Lava Lamp", ip="192.168.0.53", device_type="dimmer", power=True, brightness=150, supports_dimming=True, private=True).model_dump(),
                ],
            }
        )
        eng.upsert_group(LightGroup(id="g_kasa", name="Kasa Room", members=["kasa:k_dim", "kasa:k_plug"]))

        admin = TestClient(app)
        assert admin.post("/api/auth/login", json={"password": "AdminStatic!1"}).status_code == 200
        guest = TestClient(app)
        assert guest.post("/api/auth/guest").status_code == 200

        # Pre-show sanity: static lights start at their configured ON/OFF states
        assert hue_plug.streamer._extra_targets[100]["on"] is True
        assert hue_plug.streamer._extra_targets[101]["on"] is False
        assert hue_plug.streamer._extra_targets[102]["on"] is True
        assert kasa_plug.manager._targets["k_dim"]["on"] is True
        assert kasa_plug.manager._targets["k_plug"]["on"] is True
        assert kasa_plug.manager._targets["k_priv"]["on"] is True

        # 2. Start show -> default turn_off immediately turns OFF all static lights without mutating saved config
        assert admin.post("/api/playback/start", json={"show_id": "sh_pub"}).status_code == 200
        assert eng._playback_static_active is True
        assert hue_plug.streamer._extra_targets[100]["on"] is False
        assert hue_plug.streamer._extra_targets[101]["on"] is False
        assert hue_plug.streamer._extra_targets[102]["on"] is False
        assert kasa_plug.manager._targets["k_dim"]["on"] is False
        assert kasa_plug.manager._targets["k_plug"]["on"] is False
        assert kasa_plug.manager._targets["k_priv"]["on"] is False

        # Status & plugin status endpoints expose live OFF state + playback_status badges
        hue_st = admin.get("/api/hue/status").json()["config"]["channels"]
        ch_by_id = {c["channel_id"]: c for c in hue_st}
        assert ch_by_id[0]["power"] is True and ch_by_id[0]["playback_status"] == ""
        assert ch_by_id[100]["power"] is False and ch_by_id[100]["playback_status"] == "turned_off"
        assert ch_by_id[102]["power"] is False and ch_by_id[102]["playback_status"] == "turned_off"
        kasa_st = admin.get("/api/kasa/status").json()["config"]["devices"]
        kd_by_id = {d["id"]: d for d in kasa_st}
        assert kd_by_id["k_dim"]["power"] is False and kd_by_id["k_dim"]["playback_status"] == "turned_off"

        # Persisted config STILL retains exact pre-show states!
        assert next(c for c in hue_plug.config.channels if c.channel_id == 100).power is True
        assert next(c for c in hue_plug.config.channels if c.channel_id == 101).power is False
        assert next(d for d in kasa_plug.config.devices if d.id == "k_dim").power is True

        # 3. Realtime temporary changes during playback (individual Hue, Kasa brightness, group toggle)
        r_h101 = admin.patch("/api/hue/channels/101", json={"power": True})
        assert r_h101.status_code == 200
        assert hue_plug.streamer._extra_targets[101]["on"] is True
        c101_live = next(c for c in r_h101.json()["channels"] if c["channel_id"] == 101)
        assert c101_live["power"] is True and c101_live["playback_status"] == "override"

        r_kd = admin.patch("/api/kasa/devices/k_dim", json={"power": True, "brightness": 90})
        assert r_kd.status_code == 200
        assert kasa_plug.manager._targets["k_dim"]["on"] is True
        assert 20 <= kasa_plug.manager._targets["k_dim"]["brightness"] <= 40

        r_h100 = admin.patch(
            "/api/hue/channels/100",
            json={"power": True, "effect": EffectOverride(mode="solid", solid_color=[255, 0, 0]).model_dump()},
        )
        assert r_h100.status_code == 200
        assert hue_plug.streamer._extra_targets[100]["on"] is True

        # Group toggle ON during playback temporarily turns on group's static members
        assert admin.patch("/api/groups/g_kasa/state", json={"power": True}).status_code == 200
        assert kasa_plug.manager._targets["k_plug"]["on"] is True

        st_live = admin.get("/api/status").json()
        assert st_live["static_playback"]["active"] is True
        assert st_live["static_playback"]["overrides_count"] >= 4

        # Reset Temp Overrides endpoint returns static lights back to turn_off immediately
        assert admin.post("/api/playback/static-lights/reset").status_code == 200
        assert hue_plug.streamer._extra_targets[101]["on"] is False
        assert kasa_plug.manager._targets["k_dim"]["on"] is False
        assert admin.get("/api/status").json()["static_playback"]["overrides_count"] == 0

        # Re-apply temporary overrides, then stop show -> MUST restore exact pre-show state!
        assert admin.patch("/api/hue/channels/101", json={"power": True}).status_code == 200
        assert admin.patch("/api/kasa/devices/k_dim", json={"power": True, "brightness": 77}).status_code == 200
        assert admin.post("/api/playback/stop").status_code == 200

        assert eng._playback_static_active is False
        assert hue_plug.streamer._extra_targets[100]["on"] is True
        assert hue_plug.streamer._extra_targets[101]["on"] is False  # Restored back to pre-show OFF!
        assert hue_plug.streamer._extra_targets[102]["on"] is True
        assert kasa_plug.manager._targets["k_dim"]["on"] is True
        assert kasa_plug.manager._targets["k_plug"]["on"] is True
        assert kasa_plug.manager._targets["k_priv"]["on"] is True
        assert next(d for d in kasa_plug.config.devices if d.id == "k_dim").brightness == 210
        assert next(c for c in hue_plug.config.channels if c.channel_id == 100).effect is None

        # 4. Dim mode + exclude_private + per-light show_behavior (live mid-show updates!)
        assert admin.post("/api/playback/start", json={"show_id": "sh_pub"}).status_code == 200
        assert admin.patch(
            "/api/settings",
            json={
                "show_static_lights_mode": "dim",
                "show_static_lights_dim_pct": 20,
                "show_static_lights_exclude_private": True,
            },
        ).status_code == 200

        hue_dim = {c["channel_id"]: c for c in admin.get("/api/hue/status").json()["config"]["channels"]}
        assert hue_dim[100]["power"] is True and hue_dim[100]["brightness"] == 51 and hue_dim[100]["playback_status"] == "dimmed"
        assert hue_dim[101]["power"] is False  # Never turns ON a light that was OFF before the show!
        assert hue_dim[102]["power"] is True and hue_dim[102]["brightness"] == 200 and hue_dim[102]["playback_status"] == ""  # Excluded private!

        kasa_dim = {d["id"]: d for d in admin.get("/api/kasa/status").json()["config"]["devices"]}
        assert kasa_dim["k_dim"]["power"] is True and kasa_dim["k_dim"]["brightness"] == 51 and kasa_dim["k_dim"]["playback_status"] == "dimmed"
        assert kasa_dim["k_plug"]["power"] is False and kasa_dim["k_plug"]["playback_status"] == "turned_off"  # Non-dimmable plug turns off
        assert kasa_dim["k_priv"]["power"] is True and kasa_dim["k_priv"]["brightness"] == 150 and kasa_dim["k_priv"]["playback_status"] == ""

        # Per-light show_behavior overrides global mode & exclude_private live!
        assert admin.patch("/api/kasa/devices/k_plug", json={"show_behavior": "keep"}).status_code == 200
        assert kasa_plug.manager._targets["k_plug"]["on"] is True
        assert admin.patch("/api/hue/channels/102", json={"show_behavior": "turn_off"}).status_code == 200
        assert hue_plug.streamer._extra_targets[102]["on"] is False

        # 5. Guest RBAC: blocked from global settings & show_behavior, allowed temporary toggle on public static light
        assert guest.patch("/api/settings", json={"show_static_lights_mode": "keep"}).status_code == 403
        assert guest.patch("/api/hue/channels/100", json={"show_behavior": "keep"}).status_code == 403
        assert guest.patch("/api/kasa/devices/k_dim", json={"show_behavior": "keep"}).status_code == 403
        assert guest.patch("/api/hue/channels/102", json={"power": True}).status_code == 403
        assert guest.patch("/api/hue/channels/101", json={"power": True}).status_code == 200
        assert hue_plug.streamer._extra_targets[101]["on"] is True

        # Private show hides static_playback.active from Guest status
        assert admin.post("/api/playback/start", json={"show_id": "sh_priv"}).status_code == 200
        gst = guest.get("/api/status").json()
        assert gst["static_playback"]["active"] is False

        # 6. Master Power OFF during a show stops cleanly without flashing static lights back ON,
        #    and saves true pre-show states in master_power_memory
        eng.set_master_power(False)
        assert eng._playback_static_active is False
        assert hue_plug.streamer._extra_targets[100]["on"] is False
        assert eng.config.master_power_memory.get("hue:100") is True
        assert eng.config.master_power_memory.get("hue:101") is False

        # Restore power for Sequencer & Bridge checks
        eng.set_master_power(True, restore_last=True)
        assert admin.patch("/api/settings", json={"show_static_lights_mode": "turn_off", "show_static_lights_exclude_private": False}).status_code == 200
        assert kasa_plug.manager._targets["k_dim"]["on"] is True

        # 7. Live Sequencer playback: only affects static lights when live_output=True
        eng.plugins.enable("sequencer")
        seq_plug = eng.plugins.get_active("sequencer")
        from tetramanager.models import SequenceProject
        proj = SequenceProject(id="p_static", name="Static Seq", fps=40, duration_ms=5000.0)
        seq_plug.manager.set_active_project(proj)
        seq_plug.player.play(live_output=False)
        assert eng._playback_static_active is False
        assert kasa_plug.manager._targets["k_dim"]["on"] is True
        seq_plug.player.set_live_output(True)
        assert eng._playback_static_active is True
        assert kasa_plug.manager._targets["k_dim"]["on"] is False
        seq_plug.player.stop()
        assert eng._playback_static_active is False
        assert kasa_plug.manager._targets["k_dim"]["on"] is True

        # 8. Live xLights DDP Bridge activates & restores static lights cleanly
        eng._on_bridge_frame(bytes(60), "192.168.0.10")
        assert eng._playback_static_active is True
        assert kasa_plug.manager._targets["k_dim"]["on"] is False
        eng._was_bridge_active = True
        eng.ddp_bridge.clear_active()
        eng._exit_playback_static_mode(restore=True, expected_source="bridge")
        assert eng._playback_static_active is False
        assert kasa_plug.manager._targets["k_dim"]["on"] is True





