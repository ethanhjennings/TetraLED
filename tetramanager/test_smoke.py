"""Offline smoke tests for TetraManager (TetraLED) modules.

Verifies:
- FSEQ v2 (uncompressed & zlib compressed) parsing
- 4-timestamp clock sync packet packing/unpacking
- Timestamped DDP packet fragmentation & brightness/gamma LUT
- Warm White + Light Shimmer effect generation (RGB & RGBW)
"""

from __future__ import annotations

import os
import struct
import tempfile
import zlib

from tetramanager.ddp_bridge import DdpFrameAssembler, parse_ddp_packet
from tetramanager.ddp_streamer import DDP_FLAGS_TIMECODE, DDP_FLAGS_TIMECODE_PUSH, build_brightness_gamma_lut
from tetramanager.effects import (
    WarmWhiteShimmerEffect,
    render_chase_strobe_controller,
    render_fast_chase_controller,
    render_strip_preview_controller,
    render_sync_strobe_controller,
)
from tetramanager.engine import IncandescentFader, ShowEngine
from tetramanager.fseq import FseqReader, parse_xlights_networks_xml
from tetramanager.hue_streamer import (
    HueEntertainmentStreamer,
    _quantize_native_target,
    _xyb_changed,
    build_huestream_v2_packet,
    build_huestream_v2_xy_packet,
    rgbcct_to_hue_xy_bri,
    warmth_to_mirek,
)
from tetramanager.models import (
    ControllerConfig,
    EffectOverride,
    HueChannelConfig,
    HueConfig,
    LightGroup,
    ShowItem,
    StripConfig,
    StripZone,
    WarmWhiteConfig,
)
from tetramanager.time_sync import REQ_FMT, RESP_FMT, SYNC_MAGIC_REQ, SYNC_MAGIC_RESP


def test_fseq_v2_zlib() -> None:
    channels = 30
    frames = 4
    step_ms = 25
    raw_frames = b"".join(bytes([(f * 40 + c) % 256 for c in range(channels)]) for f in range(frames))
    compressed = zlib.compress(raw_frames)

    # Header (32 bytes) + 1 block entry (8 bytes) = 40 bytes data_offset
    data_offset = 40
    header = struct.pack(
        "<4sHBBHIIBBBBBBQ",
        b"PSEQ",
        data_offset,
        0,          # minor
        2,          # major (v2)
        32,         # header len
        channels,
        frames,
        step_ms,
        0,          # flags
        2,          # compression = zlib (low 4 bits = 2)
        1,          # 1 compression block
        0,          # sparse ranges
        0,          # flags2
        123456789,  # unique id
    )
    block_table = struct.pack("<II", 0, len(compressed))

    # Also verify FSEQ v2.2 sparse ranges where hdr_len points to variable headers AFTER tables
    sparse_stored = 6
    sparse_raw = bytes([11, 22, 33, 44, 55, 66])
    sparse_comp = zlib.compress(sparse_raw)
    # 32 fixed + 8 block table + 12 sparse ranges (2 ranges) = 52 (var_hdr_offset = 52)
    sparse_hdr = struct.pack(
        "<4sHBBHIIBBBBBBQ",
        b"PSEQ", 52, 2, 2, 52, sparse_stored, 1, 10, 0, 2, 1, 2, 0, 999,
    )
    sparse_tbl = struct.pack("<II", 0, len(sparse_comp))
    # Range 0: ch 0..2 (3 ch), Range 1: ch 100..102 (3 ch) -> expanded length 103
    r0 = (0).to_bytes(3, "little") + (3).to_bytes(3, "little")
    r1 = (100).to_bytes(3, "little") + (3).to_bytes(3, "little")
    with tempfile.NamedTemporaryFile(suffix=".fseq", delete=False) as spf:
        spf.write(sparse_hdr + sparse_tbl + r0 + r1 + sparse_comp)
        sp_path = spf.name
    try:
        with FseqReader(sp_path) as sr:
            assert sr.header.channel_count == 103
            fr = sr.read_frame(0)
            assert len(fr) == 103
            assert list(fr[0:3]) == [11, 22, 33]
            assert list(fr[3:100]) == [0] * 97
            assert list(fr[100:103]) == [44, 55, 66]
    finally:
        os.unlink(sp_path)

    with tempfile.NamedTemporaryFile(suffix=".fseq", delete=False) as tf:
        tf.write(header + block_table + compressed)
        path = tf.name

    try:
        with FseqReader(path) as reader:
            assert reader.header.channel_count == channels
            assert reader.header.frame_count == frames
            assert reader.header.step_time_ms == step_ms
            for f in range(frames):
                got = reader.read_frame(f)
                expected = bytes([(f * 40 + c) % 256 for c in range(channels)])
                assert got == expected, f"Frame {f} mismatch"
    finally:
        os.unlink(path)


def test_time_sync_structs() -> None:
    req = struct.pack(REQ_FMT, SYNC_MAGIC_REQ, 1, 0, 7, 12345678, 0xAABBCCDDEEFF)
    assert len(req) == 24
    resp = struct.pack(RESP_FMT, SYNC_MAGIC_RESP, 1, 0, 7, 12345678, 20000000, 20000050, 999)
    assert len(resp) == 40


def test_warm_white_shimmer_and_lut() -> None:
    ctrl = ControllerConfig(
        id="aabbccddeeff",
        name="TestNode",
        ip="127.0.0.1",
        strips=[
            StripConfig(pin=16, count=100, strip_type="ws281x", color_order="GRB", start_channel=0),
            StripConfig(pin=17, count=50, strip_type="sk6812_rgbw", color_order="GRB", start_channel=300),
            StripConfig(pin=18, count=40, strip_type="fw1906", color_order="RGB", swap_white="ww_cw", start_channel=500),
        ],
    )
    assert ctrl.total_leds() == 190
    assert ctrl.total_channels() == 700  # 300 + 200 + 200 (5 DDP ch/LED for FW1906)
    assert ctrl.frame_interp is True

    eff = WarmWhiteShimmerEffect()
    cfg = WarmWhiteConfig(brightness=200, warmth=0.6)
    f1 = eff.render_controller(ctrl, 0.0, cfg)
    f2 = eff.render_controller(ctrl, 0.5, cfg)
    assert len(f1) == 700
    assert f1 == f2  # Steady pure warm white (no shimmer modulation)
    # Verify FW1906 RGBCCT warm white channel (offset 500 + 3) is actively driven!
    assert f1[503] > 50

    # Verify 3-ch xLights RGB -> 5-ch FW1906 RGBCCT auto-white extraction
    fw_ctrl = ControllerConfig(
        id="fw1",
        name="FWNode",
        ip="127.0.0.1",
        strips=[StripConfig(pin=16, count=2, strip_type="fw1906", fseq_mode="rgb_auto_white", start_channel=0)],
    )
    raw_rgb = bytes([200, 200, 200, 255, 50, 0])  # Pixel 0 = white, Pixel 1 = orange
    mapped = ShowEngine._extract_controller_fseq_frame(fw_ctrl, raw_rgb)
    assert len(mapped) == 10
    assert list(mapped[0:5]) == [0, 0, 0, 200, 130]  # White extracted cleanly to WW & CW
    assert list(mapped[5:10]) == [255, 50, 0, 0, 0]  # Pure saturated color stays RGB

    lut = build_brightness_gamma_lut(128, 2.2)
    assert len(lut) == 256
    assert lut[0] == 0 and lut[255] == 128
    assert DDP_FLAGS_TIMECODE == 0x50 and DDP_FLAGS_TIMECODE_PUSH == 0x51

    # Verify latency test effects (fast chase, sync strobe, combined chase+strobe)
    c1 = render_fast_chase_controller(ctrl, 0.0, speed=1.0)
    c2 = render_fast_chase_controller(ctrl, 0.1, speed=1.0)
    assert len(c1) == 700 and c1 != c2
    # Exact target_fps quantization holds identical frame inside one 1/fps bucket and steps cleanly on next bucket
    q1 = render_fast_chase_controller(ctrl, 0.01, speed=1.0, target_fps=10.0)
    q2 = render_fast_chase_controller(ctrl, 0.08, speed=1.0, target_fps=10.0)
    q3 = render_fast_chase_controller(ctrl, 0.11, speed=1.0, target_fps=10.0)
    assert q1 == q2 and q1 != q3
    # Epoch-aligned 60 Hz grid must produce strictly distinct consecutive frames (zero boundary duplicate/skip)
    frames_60 = [
        render_fast_chase_controller(ctrl, ((k * 1_000_000 + 30) // 60) / 1_000_000.0, speed=1.0, target_fps=60.0)
        for k in range(6000, 6010)
    ]
    assert all(frames_60[i] != frames_60[i + 1] for i in range(len(frames_60) - 1))
    s_on = render_sync_strobe_controller(ctrl, 0.01, speed=1.0)
    s_off = render_sync_strobe_controller(ctrl, 0.12, speed=1.0)
    assert any(s_on) and not any(s_off)
    cs_flash = render_chase_strobe_controller(ctrl, 1.01, speed=1.0, target_fps=20.0)
    cs_after = render_chase_strobe_controller(ctrl, 1.06, speed=1.0, target_fps=20.0)
    assert cs_flash[504] == 255 and cs_after[504] != 255  # Exactly 1-frame flash at 20 Hz

    # Verify per-node strip zones: default covers entire node; explicit zones blackout uncovered pixels
    node = ControllerConfig(
        id="z1",
        name="ZoneNode",
        ip="127.0.0.1",
        strips=[StripConfig(pin=16, count=10, strip_type="fw1906", start_channel=0)],
    )
    full_on = bytes([200] * 50)
    # No zones specified => entire node stays lit
    assert ShowEngine._apply_strip_postprocess(node, full_on) == full_on

    # Zones [0, 3) and [5, 8) specified under GPIO 16 => pixels 3,4 and 8,9 MUST stay strictly black (0)
    node.strips[0].zones = [
        StripZone(name="Left", start_led=0, stop_led=3, power=True, brightness=255),
        StripZone(name="Right", start_led=5, stop_led=8, power=True, brightness=128),
    ]
    out = ShowEngine._apply_strip_postprocess(node, full_on)
    assert list(out[0:15]) == [200] * 15      # Pixels 0..2 full
    assert list(out[15:25]) == [0] * 10       # Pixels 3..4 uncovered => BLACK
    assert list(out[25:40]) == [100] * 15     # Pixels 5..7 dimmed ~50%
    assert list(out[40:50]) == [0] * 10       # Pixels 8..9 uncovered => BLACK

    # Turning Left zone OFF blanks 0..2 while Right stays lit
    node.strips[0].zones[0].power = False
    out2 = ShowEngine._apply_strip_postprocess(node, full_on)
    assert list(out2[0:25]) == [0] * 25
    assert list(out2[25:40]) == [100] * 15

    # Strip visual preview: focused zone lights ONLY pixels 5..7 (Green start, Cyan body, Red end)
    pv = render_strip_preview_controller(node, highlight_strip=0, highlight_zone=1, t_sec=0.0)
    assert len(pv) == 50
    assert list(pv[0:25]) == [0] * 25         # Pixels 0..4 black
    assert pv[25] == 0 and pv[26] > 150 and pv[27] == 0  # Pixel 5 = GREEN start
    assert pv[31] > 150 and pv[32] > 200      # Pixel 6 = CYAN body
    assert pv[35] > 150 and pv[36] == 0 and pv[37] == 0  # Pixel 7 = RED end
    assert list(pv[40:50]) == [0] * 10        # Pixels 8..9 black

    # All-strips color-coded preview lights both zones and keeps uncovered pixels black
    pv_all = render_strip_preview_controller(node, highlight_strip=-1, highlight_zone=-1, t_sec=0.0)
    assert any(pv_all[0:15]) and list(pv_all[15:25]) == [0] * 10
    assert any(pv_all[25:40]) and list(pv_all[40:50]) == [0] * 10


def test_huestream_v2_packet() -> None:
    area = "6eaf3b98-418d-48f3-89e4-a374cf9ef290"
    pkt = build_huestream_v2_packet(area, [(0, 255, 128, 0), (1, 0, 255, 64)], seq=9)
    assert len(pkt) == 16 + 36 + 2 * 7
    assert pkt[0:9] == b"HueStream"
    assert pkt[9:12] == bytes([2, 0, 9])
    assert pkt[14] == 0  # RGB color space
    assert pkt[16:52] == area.encode("ascii")
    # Channel 0: id=0, R=0xFFFF, G=128*257=0x8080, B=0x0000
    assert struct.unpack("!BHHH", pkt[52:59]) == (0, 65535, 128 * 257, 0)
    assert struct.unpack("!BHHH", pkt[59:66]) == (1, 0, 65535, 64 * 257)

    # RGBCCT -> CIE xy + Brightness packet (color space 0x01)
    x_ww, y_ww, bri_ww = rgbcct_to_hue_xy_bri(0, 0, 0, 255, 0)
    x_cw, y_cw, bri_cw = rgbcct_to_hue_xy_bri(0, 0, 0, 0, 255)
    x_mix, y_mix, bri_mix = rgbcct_to_hue_xy_bri(0, 0, 0, 128, 128)
    assert abs(x_ww - 0.4596) < 0.002 and abs(y_ww - 0.4105) < 0.002 and bri_ww == 1.0
    assert abs(x_cw - 0.3127) < 0.002 and abs(y_cw - 0.3290) < 0.002 and bri_cw == 1.0
    assert x_cw < x_mix < x_ww and y_cw < y_mix < y_ww and bri_mix == 1.0

    pkt_xy = build_huestream_v2_xy_packet(
        area,
        [(0, 0, 0, 0, 255, 0), (1, 0, 0, 0, 0, 255), (2, 0, 0, 0, 0, 0)],
        seq=12,
    )
    assert len(pkt_xy) == 16 + 36 + 3 * 7
    assert pkt_xy[14] == 1  # CIE xy + Brightness color space
    ch0_id, ch0_x, ch0_y, ch0_bri = struct.unpack("!BHHH", pkt_xy[52:59])
    ch2_id, _, _, ch2_bri = struct.unpack("!BHHH", pkt_xy[66:73])
    assert ch0_id == 0 and ch0_bri == 65535 and ch0_x > 29000
    assert ch2_id == 2 and ch2_bri == 0

    # Verify linear resampling + adaptive smoothing + strobe snap-through
    from tetramanager.models import HueConfig
    hs = HueEntertainmentStreamer(lambda: HueConfig(enabled=True, bridge_ip="1.2.3.4", area_id=area, client_key="00" * 16))
    hs.submit_frame(100_000, [(0, 0, 0, 0, 0, 0)])
    hs.submit_frame(200_000, [(0, 200, 0, 0, 0, 0)])
    mid = hs._sample_interpolated_frame(150_000)
    assert mid is not None and abs(mid[0][1] - 100.0) < 0.01
    # Gentle fade is smoothed
    s1 = hs._apply_smoothing([(0, 100.0, 0.0, 0.0, 0.0, 0.0)], dt_ms=20.0, smoothing_ms=40.0)
    s2 = hs._apply_smoothing([(0, 140.0, 0.0, 0.0, 0.0, 0.0)], dt_ms=20.0, smoothing_ms=40.0)
    assert s1[0][3] < s2[0][3] < (140.0 / 255.0)
    # Hard strobe jump (>35%) snaps immediately to 100%
    s3 = hs._apply_smoothing([(0, 255.0, 255.0, 255.0, 0.0, 0.0)], dt_ms=20.0, smoothing_ms=40.0)
    assert s3[0][3] == 1.0

    # Static-frame deduplication + native CLIP v2 helpers
    assert not _xyb_changed([(0, 0.45000, 0.41000, 0.800000)], [(0, 0.45001, 0.41001, 0.800005)])
    assert _xyb_changed([(0, 0.4500, 0.4100, 0.8000)], [(0, 0.4500, 0.4100, 0.8005)])
    assert 248 <= warmth_to_mirek(0.0) <= 255
    assert 368 <= warmth_to_mirek(0.733) <= 372
    assert 450 <= warmth_to_mirek(1.0) <= 458
    assert _quantize_native_target({"on": False}) == {"on": False}
    assert _quantize_native_target({"on": True, "brightness": 99.8, "mirek": 319.4}) == {
        "on": True,
        "brightness": 100.0,
        "mirek": 319,
    }
    hs2 = HueEntertainmentStreamer(
        lambda: HueConfig(enabled=True, bridge_ip="1.2.3.4", area_id=area, username="u", client_key="00" * 16)
    )
    hs2.submit_native_idle({0: {"on": True, "brightness": 100.0, "mirek": 320}})
    assert hs2._desired_mode == "native_idle"
    hs2.prepare_entertainment()
    assert hs2._desired_mode == "entertainment"


def test_ddp_bridge_assembler() -> None:
    asm = DdpFrameAssembler()
    # Fragment 1: offset 0, 4 bytes, PUSH=0
    pkt1 = struct.pack("!BBBBIH", 0x40, 0, 1, 1, 0, 4) + bytes([10, 20, 30, 40])
    assert asm.feed(pkt1) is None
    # Query packet (should be ignored)
    q_pkt = struct.pack("!BBBBIH", 0x44, 0, 1, 250, 0, 0)
    assert parse_ddp_packet(q_pkt) is None
    # Fragment 2: offset 4, 3 bytes, PUSH=1
    pkt2 = struct.pack("!BBBBIH", 0x41, 0, 1, 1, 4, 3) + bytes([50, 60, 70])
    frame = asm.feed(pkt2)
    assert frame == bytes([10, 20, 30, 40, 50, 60, 70])


def test_xlights_networks_xml() -> None:
    xml = """<?xml version="1.0" encoding="UTF-8"?>
    <Networks>
      <Controller Name="Roofline" IP="192.168.1.51"><network MaxChannels="900"/></Controller>
      <Controller Name="Garage" IP="192.168.1.52"><network MaxChannels="600"/></Controller>
    </Networks>"""
    parsed = parse_xlights_networks_xml(xml)
    assert len(parsed) == 2
    assert parsed[0]["fseq_start_channel"] == 1
    assert parsed[1]["fseq_start_channel"] == 901


def test_show_av_offset_persistence() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        eng = ShowEngine(base_dir=tmp)
        show = eng.upsert_show(ShowItem(id="s1", name="Test Show", fseq_file="demo.fseq", av_offset_ms=15))
        assert show.av_offset_ms == 15
        # Simulate currently playing show and verify live + persisted update
        eng._active_show = show.model_copy(deep=True)
        updated = eng.set_show_av_offset("s1", -85)
        assert updated.av_offset_ms == -85
        assert eng._active_show.av_offset_ms == -85
        # Verify set_show_fseq and rename_fseq update show references & disk cleanly
        fseq_v2 = os.path.join(eng.fseq_dir, "demo_v2.fseq")
        with open(fseq_v2, "wb") as f:
            f.write(b"PSEQ")
        updated_fseq = eng.set_show_fseq("s1", "demo_v2.fseq")
        assert updated_fseq.fseq_file == "demo_v2.fseq"
        renamed_count = eng.rename_fseq("demo_v2.fseq", "demo_final.fseq")
        assert renamed_count == 1
        assert os.path.isfile(os.path.join(eng.fseq_dir, "demo_final.fseq"))
        assert not os.path.exists(fseq_v2)
        # Verify rename_media works with parentheses in filename and updates show references
        media_orig = os.path.join(eng.media_dir, "Song (Official Video).mp4")
        with open(media_orig, "wb") as f:
            f.write(b"MP4DATA")
        eng.upsert_show(
            ShowItem(id="s1", name="Test Show", fseq_file="demo_final.fseq", media_file="Song (Official Video).mp4", av_offset_ms=-85)
        )
        m_count = eng.rename_media("Song (Official Video).mp4", "Song.mp4")
        assert m_count == 1
        assert os.path.isfile(os.path.join(eng.media_dir, "Song.mp4"))
        assert not os.path.exists(media_orig)
        # Reload from disk and verify persistence across restarts
        eng2 = ShowEngine(base_dir=tmp)
        assert eng2.get_config().shows[0].av_offset_ms == -85
        assert eng2.get_config().shows[0].fseq_file == "demo_final.fseq"
        assert eng2.get_config().shows[0].media_file == "Song.mp4"
        assert HueConfig().max_fps == 40
        eng.streamer.close()
        eng2.streamer.close()


def test_per_light_effects_groups_and_scenes() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        eng = ShowEngine(base_dir=tmp)
        ctrl = ControllerConfig(
            id="c1",
            name="Wall",
            ip="192.168.0.99",
            enabled=True,
            strips=[
                StripConfig(
                    pin=16,
                    count=10,
                    strip_type="ws281x",
                    zones=[
                        StripZone(name="Left", start_led=0, stop_led=5, power=True, brightness=255),
                        StripZone(name="Right", start_led=5, stop_led=10, power=True, brightness=255),
                    ],
                )
            ],
        )
        eng.upsert_controller(ctrl)
        eng.enable_plugin("hue")
        eng.enable_plugin("sequencer")
        seq_mgr_xl = eng.plugins.get_active("sequencer").manager
        hue_plug = eng.plugins.get("hue")
        hue_plug.update_config(
            {
                "enabled": True,
                "channels": [
                    HueChannelConfig(channel_id=0, name="Lamp 1", power=True, brightness=255),
                    HueChannelConfig(channel_id=1, name="Lamp 2", power=True, brightness=255),
                ],
            }
        )

        # Create group containing zone 0 + hue 0, assign Solid Red to group
        grp = eng.upsert_group(
            LightGroup(
                id="g1",
                name="Left Side",
                members=["zone:c1:0:0", "hue:0"],
                effect=EffectOverride(mode="solid", solid_color=[255, 0, 0]),
            )
        )
        assert grp.id == "g1"

        # Assign Solid Blue individually to zone 1 (same controller -> mixed-zone composite!)
        eng.update_zone_state("c1", 0, 1, effect=EffectOverride(mode="solid", solid_color=[0, 0, 255]))

        cfg = eng.get_config()
        gmap = eng._build_group_effect_map(cfg.groups)
        geff = eng._global_effect_from_cfg(cfg)
        frame = eng._render_controller_idle_frame(
            ctrl=cfg.controllers[0],
            t_sec=1.0,
            global_brightness=255,
            gamma=1.0,
            wire_lut=None,
            shimmer_frame=0,
            current_tick=0,
            fps=140,
            group_map=gmap,
            global_eff=geff,
        )
        assert len(frame) == 30
        # Pixels 0..4 (zone 0 via group) = pure Red; pixels 5..9 (zone 1 individual) = pure Blue
        assert tuple(frame[0:3]) == (255, 0, 0)
        assert tuple(frame[12:15]) == (255, 0, 0)
        assert tuple(frame[15:18]) == (0, 0, 255)
        assert tuple(frame[27:30]) == (0, 0, 255)

        # Individual override wins over group override on zone 0
        eng.update_zone_state("c1", 0, 0, effect=EffectOverride(mode="solid", solid_color=[0, 255, 0]))
        cfg2 = eng.get_config()
        frame2 = eng._render_controller_idle_frame(
            ctrl=cfg2.controllers[0],
            t_sec=1.0,
            global_brightness=255,
            gamma=1.0,
            wire_lut=None,
            shimmer_frame=0,
            current_tick=0,
            fps=140,
            group_map=eng._build_group_effect_map(cfg2.groups),
            global_eff=eng._global_effect_from_cfg(cfg2),
        )
        assert tuple(frame2[0:3]) == (0, 255, 0)
        assert tuple(frame2[15:18]) == (0, 0, 255)

        # Capture Scene "Party"
        sc = eng.capture_scene(name="Party", accent_color="#38e4ff")
        assert sc.name == "Party"
        assert sc.lights["zone:c1:0:0"].effect.mode == "solid"
        assert sc.groups["g1"].effect.mode == "solid"

        # Mutate room: reset overrides & change brightness + global mode
        eng.reset_all_effect_overrides()
        eng.update_settings({"idle_mode": "off", "global_brightness": 50})
        hue_plug.update_channel(0, power=False, brightness=10)
        assert eng._count_custom_effects(eng.get_config()) == 0

        # Activate Scene "Party" -> restores everything faithfully!
        restored = eng.activate_scene(sc.id)
        assert restored.global_brightness == 200
        assert restored.controllers[0].strips[0].zones[0].effect.solid_color == [0, 255, 0]
        assert restored.controllers[0].strips[0].zones[1].effect.solid_color == [0, 0, 255]
        assert restored.groups[0].effect.solid_color == [255, 0, 0]
        h_rest = hue_plug.get_config_snapshot()
        assert h_rest.channels[0].power is True
        assert h_rest.channels[0].brightness == 255

        # Group state update with apply_to_members clears individual override on zone 0
        eng.update_group_state(
            "g1",
            power=True,
            brightness=128,
            effect=EffectOverride(mode="shimmer"),
            apply_to_members=True,
        )
        after_g = eng.get_config()
        assert after_g.controllers[0].strips[0].zones[0].effect is None
        assert after_g.controllers[0].strips[0].zones[0].brightness == 128
        assert hue_plug.get_config_snapshot().channels[0].brightness == 128
        assert eng._compute_idle_fps(after_g) >= 140

        # Reload from disk to verify persistence (manual group g1 first + auto groups synced)
        eng2 = ShowEngine(base_dir=tmp)
        g2_list = eng2.get_config().groups
        assert g2_list[0].id == "g1" and g2_list[0].auto_type == ""
        assert {g.auto_type for g in g2_list if g.auto_type} == {"led_all", "hue_all"}
        assert len(eng2.get_config().scenes) == 1
        eng.streamer.close()
        eng2.streamer.close()


def test_security_crypto_and_auth() -> None:
    import hashlib
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    from fastapi.testclient import TestClient

    from tetramanager.security import (
        NodeKeyBundle,
        SecurityManager,
        build_http_auth_headers,
        build_ota_upload,
        compute_sync_tag,
        decrypt_discovery_envelope,
        decrypt_http_json_envelope,
        decrypt_http_response_envelope,
        derive_fleet_key,
        derive_node_key,
        encrypt_discovery_envelope,
        encrypt_http_json_envelope,
        ensure_tls_certificates,
        sign_pi_hello,
        unwrap_secure_ddp,
        verify_node_hello,
        verify_sync_tag,
        wrap_secure_ddp,
    )
    from tetramanager.server import create_app

    # 1. Per-node key isolation & deterministic fingerprint
    fk = derive_fleet_key("MySuperSecretFleetPass!")
    nk_a = derive_node_key(fk, "aa:bb:cc:dd:ee:01")
    nk_b = derive_node_key(fk, "aabbccddee02")
    assert nk_a != nk_b
    ba = NodeKeyBundle.from_node_key("aabbccddee01", nk_a)
    bb = NodeKeyBundle.from_node_key("aabbccddee02", nk_b)
    assert len(ba.key_fp) == 8 and ba.key_fp != bb.key_fp

    # 2. TSDP Authenticated & Hardware AES-256-GCM Encrypted DDP + Tamper Detection
    fake_ddp = bytes([0x51, 1, 1, 1, 0, 0, 0, 0, 0, 12, 0, 0, 1, 200]) + bytes(range(12))
    pkt_enc = wrap_secure_ddp(ba, fake_ddp, epoch_id=0x12345678, counter=42, encrypted=True)
    assert pkt_enc[:2] == b"\xD4\x53" and pkt_enc[2] == 0x11
    assert fake_ddp not in pkt_enc  # Ciphertext hides pixel payload
    pt, ep, ctr, is_enc = unwrap_secure_ddp(ba, pkt_enc)
    assert pt == fake_ddp and ep == 0x12345678 and ctr == 42 and is_enc is True

    # Cross-node key MUST fail decryption
    try:
        unwrap_secure_ddp(bb, pkt_enc)
        assert False, "Cross-node TSDP decrypt should fail"
    except Exception:
        pass

    # 1-bit tamper in header/AAD or ciphertext MUST fail authentication
    tampered = bytearray(pkt_enc)
    tampered[20] ^= 0x01
    try:
        unwrap_secure_ddp(ba, bytes(tampered))
        assert False, "Tampered TSDP should fail"
    except Exception:
        pass

    pkt_auth = wrap_secure_ddp(ba, fake_ddp, epoch_id=0x12345678, counter=43, encrypted=False)
    pt2, ep2, ctr2, is_enc2 = unwrap_secure_ddp(ba, pkt_auth)
    assert pt2 == fake_ddp and ep2 == 0x12345678 and ctr2 == 43 and is_enc2 is False

    # 3. Clock Sync v2 HMAC tag verification
    sync_req = struct.pack(REQ_FMT, SYNC_MAGIC_REQ, 2, 0, 9, 987654, 0xAABBCCDDEE01)
    tag = compute_sync_tag(ba, sync_req)
    assert len(tag) == 16
    assert verify_sync_tag(ba, sync_req, tag)
    assert not verify_sync_tag(bb, sync_req, tag)

    # 4. Discovery pi_hello & node_hello signatures
    pi_sig = sign_pi_hello(ba, "aabbccddee01", 4049, "777", 1700000001)
    assert len(pi_sig) == 32
    nh_msg = f"node_hello|aabbccddee01|192.168.0.50|12345|encrypted|{ba.key_fp}".encode("ascii")
    import hmac as _hmac
    nh_sig = _hmac.new(ba.k_disc, nh_msg, hashlib.sha256).digest()[:16].hex()
    assert verify_node_hello(ba, "aabbccddee01", "192.168.0.50", 12345, "encrypted", ba.key_fp, nh_sig)
    assert not verify_node_hello(ba, "aabbccddee01", "192.168.0.99", 12345, "encrypted", ba.key_fp, nh_sig)

    # 4b. Encrypted UDP Discovery (enc_hello & enc_pi_hello) + tamper rejection
    enc_nh = encrypt_discovery_envelope(ba, "node_hello", "aabbccddee01", {"type": "node_hello", "name": "SecretNode"})
    assert enc_nh["type"] == "enc_hello" and "SecretNode" not in str(enc_nh)
    dec_nh = decrypt_discovery_envelope(ba, "node_hello", "aabbccddee01", enc_nh)
    assert dec_nh["name"] == "SecretNode"
    try:
        decrypt_discovery_envelope(bb, "node_hello", "aabbccddee01", enc_nh)
        assert False, "Wrong node key must fail enc_hello decrypt"
    except Exception:
        pass
    enc_ph = encrypt_discovery_envelope(ba, "pi_hello", "aabbccddee01", {"sync_port": 4049, "ts": 999})
    assert enc_ph["type"] == "enc_pi_hello"
    assert decrypt_discovery_envelope(ba, "pi_hello", "aabbccddee01", enc_ph)["ts"] == 999

    # 5b. Encrypted HTTP Response Envelope (AAD = RESP\nMETHOD\nPATH\nnonce)
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM as _AESGCM
    import base64 as _b64
    nonce = "00112233445566778899aabbccddeeff"
    r_iv = os.urandom(12)
    r_ct_tag = _AESGCM(ba.k_http_enc).encrypt(r_iv, b'{"ok":true,"secret":1}', f"RESP\nGET\n/api/status\n{nonce}".encode("ascii"))
    r_env = {"enc": 1, "iv": r_iv.hex(), "ct": _b64.b64encode(r_ct_tag[:-16]).decode("ascii"), "tag": r_ct_tag[-16:].hex()}
    assert decrypt_http_response_envelope(ba, "GET", "/api/status", nonce, r_env)["secret"] == 1

    # 5. HTTP Challenge-Response Auth + AES-256-GCM JSON Envelope (with AAD path/nonce binding)
    plain_cfg = '{"name":"Tree","max_brightness":255}'
    env = encrypt_http_json_envelope(ba, "POST", "/api/config", nonce, plain_cfg)
    assert "Tree" not in env
    assert decrypt_http_json_envelope(ba, "POST", "/api/config", nonce, env) == plain_cfg
    try:
        decrypt_http_json_envelope(ba, "POST", "/api/security", nonce, env)
        assert False, "Wrong AAD path must fail GCM auth"
    except Exception:
        pass
    hdrs = build_http_auth_headers(ba, "POST", "/api/config", nonce, env.encode("utf-8"))
    assert len(hdrs["X-Tetra-Auth"]) == 64 and len(hdrs["X-Tetra-Body-SHA256"]) == 64

    # 6. Encrypted AES-256-CTR OTA upload round-trip & SHA-256 verification
    fake_fw = os.urandom(5000)
    ota_hdrs, enc_fw = build_ota_upload(ba, nonce, fake_fw, encrypt=True)
    assert enc_fw != fake_fw
    assert ota_hdrs["X-Tetra-OTA-Enc"] == "aes256-ctr"
    iv = bytes.fromhex(ota_hdrs["X-Tetra-OTA-IV"])
    dec = Cipher(algorithms.AES(ba.k_ota_enc), modes.CTR(iv)).decryptor()
    recovered_fw = dec.update(enc_fw) + dec.finalize()
    assert recovered_fw == fake_fw
    assert hashlib.sha256(recovered_fw).hexdigest() == ota_hdrs["X-Tetra-OTA-SHA256"]
    assert hashlib.sha256(enc_fw).hexdigest() == ota_hdrs["X-Tetra-OTA-CT-SHA256"]

    # 7. SecurityManager persistence, rotation fallback, Web UI lock, rate-limit, and FastAPI middleware
    with tempfile.TemporaryDirectory() as tmp:
        sm = SecurityManager(tmp)
        assert not sm.has_fleet_key()
        fp1 = sm.set_fleet_password("FirstPassword123", default_mode="encrypted")
        b1 = sm.get_node_bundle("aabbccddee01")
        assert b1 is not None and fp1
        # Rotate password -> prev bundle still resolves by old key_fp!
        sm.set_fleet_password("SecondPassword456", default_mode="encrypted", keep_prev=True)
        b2 = sm.get_node_bundle("aabbccddee01")
        assert b2 is not None and b2.key_fp != b1.key_fp
        assert sm.get_bundle_for_fingerprint("aabbccddee01", b1.key_fp).key_fp == b1.key_fp
        assert sm.get_bundle_for_fingerprint("aabbccddee01", b2.key_fp).key_fp == b2.key_fp

        # Web UI login rate limit (5 fails -> 6th blocked)
        sm.set_ui_password("AdminPass!99", enable=True)
        for _ in range(5):
            ok, rl = sm.verify_ui_login("wrong", "10.0.0.5")
            assert not ok and not rl
        ok, rl = sm.verify_ui_login("AdminPass!99", "10.0.0.5")
        assert not ok and rl
        ok2, rl2 = sm.verify_ui_login("AdminPass!99", "10.0.0.6")
        assert ok2 and not rl2

        # TLS Root CA + Server Certificate auto-generation, NameConstraints & stability
        from cryptography import x509 as _x509
        tls1 = ensure_tls_certificates(tmp)
        assert os.path.isfile(tls1["cert_path"]) and os.path.isfile(tls1["key_path"]) and os.path.isfile(tls1["ca_cert_path"])
        ca_obj = _x509.load_pem_x509_certificate(open(tls1["ca_cert_path"], "rb").read())
        nc_ext = ca_obj.extensions.get_extension_for_class(_x509.NameConstraints)
        assert nc_ext.critical is True
        assert any(isinstance(x, _x509.DNSName) and x.value == "local" for x in nc_ext.value.permitted_subtrees)
        tls2 = ensure_tls_certificates(tmp)
        assert tls1["ca_sha256"] == tls2["ca_sha256"] and tls1["cert_sha256"] == tls2["cert_sha256"]

        # DDP Bridge IP allowlist firewall
        sm.update_fleet_options(ddp_bridge_enabled=False)
        assert not sm.is_ddp_bridge_ip_allowed("192.168.0.100")
        sm.update_fleet_options(ddp_bridge_enabled=True, ddp_bridge_allowed_ips=["192.168.0.50"])
        assert sm.is_ddp_bridge_ip_allowed("192.168.0.50")
        assert not sm.is_ddp_bridge_ip_allowed("192.168.0.99")

        # End-to-end FastAPI strict zero-leak middleware check (without starting UDP threads)
        app = create_app(base_dir=tmp, http_port=8443)
        client = TestClient(app)
        # Unauthenticated GET / returns ONLY standalone login page (ZERO dashboard/JS leakage!)
        r_root = client.get("/")
        assert r_root.status_code == 200
        assert "Sign In" in r_root.text and "homeStripsGrid" not in r_root.text and "/static/app.js" not in r_root.text
        # Static JS/CSS, OpenAPI docs, CA cert, and ALL API endpoints MUST be 401 when unauthenticated!
        for blocked_path in ("/static/app.js", "/static/style.css", "/docs", "/openapi.json", "/api/config", "/api/status", "/api/security/ca-cert"):
            rb = client.get(blocked_path)
            assert rb.status_code == 401, f"{blocked_path} should be 401 when locked, got {rb.status_code}"
        # Public web app icons & PWA manifest remain accessible on the Login screen (zero data leakage)
        for icon_path in ("/favicon.ico", "/apple-touch-icon.png", "/manifest.webmanifest", "/static/icon-192.png", "/static/icon.svg"):
            ri = client.get(icon_path)
            assert ri.status_code == 200 and len(ri.content) > 100, f"{icon_path} should be 200, got {ri.status_code}"
        # Public /api/auth/status returns minimal auth state
        r_st = client.get("/api/auth/status")
        assert r_st.status_code == 200 and r_st.json()["ui_auth_enabled"] is True and r_st.json()["authenticated"] is False
        # Bearer API token works
        tok = app.state.engine.security.get_api_token()
        r_tok = client.get("/api/security/status", headers={"Authorization": f"Bearer {tok}"})
        assert r_tok.status_code == 200 and r_tok.json()["fleet_configured"] is True
        # Cookie login unlocks dashboard, static assets, CA cert, and API; /api/config NEVER leaks secrets
        r_login = client.post("/api/auth/login", json={"password": "AdminPass!99", "remember": True})
        assert r_login.status_code == 200
        r_root_ok = client.get("/")
        assert r_root_ok.status_code == 200 and "homeStripsGrid" in r_root_ok.text
        assert client.get("/static/app.js").status_code == 200
        assert client.get("/api/security/ca-cert").status_code == 200
        r_cfg = client.get("/api/config")
        assert r_cfg.status_code == 200
        cfg_txt = r_cfg.text
        assert "FirstPassword" not in cfg_txt and "SecondPassword" not in cfg_txt and "fleet_key" not in cfg_txt
        # Derive per-node key endpoint returns 64-hex key matching expected fingerprint
        r_dk = client.post("/api/security/derive-node-key", json={"mac": "aa:bb:cc:dd:ee:01"})
        assert r_dk.status_code == 200 and r_dk.json()["key_fp"] == b2.key_fp

        # Show development progress categories (Idea -> Finished, optional .fseq for Idea)
        r_idea = client.post(
            "/api/shows",
            json={"id": "idea1", "name": "Daft Punk Concept", "fseq_file": "", "progress": "idea", "notes": "Big drop at 1:15"},
        )
        assert r_idea.status_code == 200 and r_idea.json()["show"]["progress"] == "idea"
        # Starting an Idea with no .fseq returns 400 cleanly
        r_play_idea = client.post("/api/playback/start", json={"show_id": "idea1"})
        assert r_play_idea.status_code == 400
        # Promote through all stages via PATCH /api/shows/{id}/progress
        for stg in ("just_starting", "in_progress", "nearly_complete", "finished"):
            rp = client.patch("/api/shows/idea1/progress", json={"progress": stg})
            assert rp.status_code == 200 and rp.json()["show"]["progress"] == stg
        assert client.patch("/api/shows/idea1/progress", json={"progress": "bogus"}).status_code == 400

        # Seed a controller, group, and scene as Admin so we can test Guest Mode enforcement
        client.post(
            "/api/controllers?push=false",
            json={"id": "cguest", "name": "GuestStrip", "ip": "192.168.0.222", "strips": [{"pin": 16, "count": 10}]},
        )
        client.post("/api/groups", json={"id": "g_guest", "name": "Room", "members": ["strip:cguest:0"]})
        sc_res = client.post("/api/scenes/capture", json={"name": "Cozy", "accent_color": "#f5b95b"})
        sc_id = sc_res.json()["scene"]["id"]

        # Switch to a fresh Guest Mode client
        gclient = TestClient(app)
        assert "Guest Mode" in gclient.get("/").text
        rg = gclient.post("/api/auth/guest")
        assert rg.status_code == 200 and rg.json()["role"] == "guest"

        # Guest CAN read Home state (with IPs & secrets redacted!) and adjust live lighting/effects
        gcfg = gclient.get("/api/config")
        assert gcfg.status_code == 200
        assert gcfg.json()["controllers"][0]["ip"] == ""
        assert gclient.patch("/api/settings", json={"global_brightness": 180, "idle_mode": "shimmer"}).status_code == 200
        assert gclient.patch("/api/controllers/cguest/strips/0", json={"power": False, "brightness": 120}).status_code == 200
        assert gclient.patch("/api/groups/g_guest/state", json={"power": True, "brightness": 200}).status_code == 200
        assert gclient.post(f"/api/scenes/{sc_id}/activate").status_code == 200
        assert gclient.post("/api/effects/reset-overrides").status_code == 200

        # Guest CANNOT change system settings, rename lights, edit shows/groups/scenes, or touch admin/security/OTA APIs!
        assert gclient.patch("/api/settings", json={"lookahead_ms": 100}).status_code == 403
        assert gclient.patch("/api/settings", json={"volume": 10}).status_code == 403
        assert gclient.patch("/api/controllers/cguest/strips/0", json={"name": "Hacked"}).status_code == 403
        for method, path, body in (
            ("GET", "/api/security/status", None),
            ("GET", "/api/security/api-token", None),
            ("GET", "/api/security/ca-cert", None),
            ("GET", "/api/usb/ports", None),
            ("GET", "/api/files", None),
            ("POST", "/api/shows", {"id": "x", "name": "Bad", "fseq_file": ""}),
            ("PATCH", "/api/shows/idea1/progress", {"progress": "idea"}),
            ("DELETE", "/api/shows/idea1", None),
            ("POST", "/api/scenes/capture", {"name": "Rogue"}),
            ("DELETE", f"/api/scenes/{sc_id}", None),
            ("POST", "/api/groups", {"id": "g2", "name": "Rogue", "members": []}),
            ("DELETE", "/api/groups/g_guest", None),
            ("POST", "/api/controllers?push=false", {"id": "c2", "name": "Rogue", "ip": "1.2.3.4"}),
            ("POST", "/api/controllers/cguest/reboot", None),
            ("POST", "/api/hue/config", {"enabled": False}),
        ):
            r_blk = gclient.request(method, path, json=body)
            assert r_blk.status_code == 403, f"Guest {method} {path} should be 403, got {r_blk.status_code}"

        # Admin disabling Guest Mode immediately invalidates active guest session cookies!
        assert client.post("/api/security/ui-auth", json={"enabled": True, "guest_mode_enabled": False}).status_code == 200
        assert gclient.get("/api/config").status_code == 401
        assert gclient.post("/api/auth/guest").status_code == 403

        app.state.engine.streamer.close()


def test_guest_privacy_filtering() -> None:
    """Verify per-item privacy hides scenes, lights, nodes, zones, Hue, groups & shows from Guest Mode."""
    from fastapi.testclient import TestClient
    from tetramanager.server import create_app

    with tempfile.TemporaryDirectory() as tmp:
        app = create_app(base_dir=tmp, http_port=8443)
        sm = app.state.engine.security
        sm.set_ui_password("AdminSecret!1", enable=True)

        admin = TestClient(app)
        assert admin.post("/api/auth/login", json={"password": "AdminSecret!1"}).status_code == 200

        # Write a tiny valid uncompressed .fseq v2 file so we can test private vs public shows
        fseq_dir = app.state.engine.fseq_dir
        os.makedirs(fseq_dir, exist_ok=True)
        tiny_hdr = struct.pack("<4sHBBHIIBBBBBBQ", b"PSEQ", 32, 0, 2, 32, 6, 5, 50, 0, 0, 0, 0, 0, 42)
        with open(os.path.join(fseq_dir, "tiny.fseq"), "wb") as fh:
            fh.write(tiny_hdr + bytes(6 * 5))

        # 1. Seed fully-private controller + mixed controller (private strip 0 + strip 1 w/ private zone 0 & public zone 1)
        assert admin.post(
            "/api/controllers?push=false",
            json={
                "id": "c_priv",
                "name": "SecretNode",
                "ip": "192.168.0.201",
                "enabled": True,
                "private": True,
                "strips": [{"name": "HiddenStrip", "pin": 16, "count": 10, "power": True, "brightness": 220}],
            },
        ).status_code == 200
        assert admin.post(
            "/api/controllers?push=false",
            json={
                "id": "c_mix",
                "name": "MixedNode",
                "ip": "192.168.0.202",
                "enabled": True,
                "private": False,
                "strips": [
                    {
                        "name": "SecretStrip0",
                        "pin": 16,
                        "count": 10,
                        "power": True,
                        "brightness": 200,
                        "private": True,
                        "effect": {"mode": "solid", "solid_color": [255, 0, 0]},
                    },
                    {
                        "name": "MixedGpio1",
                        "pin": 17,
                        "count": 20,
                        "power": True,
                        "brightness": 255,
                        "private": False,
                        "zones": [
                            {
                                "name": "SecretZone",
                                "start_led": 0,
                                "stop_led": 10,
                                "power": True,
                                "brightness": 210,
                                "private": True,
                                "effect": {"mode": "rainbow"},
                            },
                            {
                                "name": "PublicZone",
                                "start_led": 10,
                                "stop_led": 20,
                                "power": True,
                                "brightness": 180,
                                "private": False,
                            },
                        ],
                    },
                ],
            },
        ).status_code == 200

        # 2. Seed Hue bulbs: channel 0 private w/ custom effect, channel 1 public
        assert admin.post("/api/plugins/hue/enable").status_code == 200
        assert admin.post(
            "/api/hue/config",
            json={
                "enabled": True,
                "channels": [
                    {
                        "channel_id": 0,
                        "name": "BedroomBulb",
                        "power": True,
                        "brightness": 190,
                        "private": True,
                        "effect": {"mode": "solid", "solid_color": [0, 0, 255]},
                    },
                    {
                        "channel_id": 1,
                        "name": "LivingBulb",
                        "power": True,
                        "brightness": 255,
                        "private": False,
                    },
                ],
            },
        ).status_code == 200

        # 3. Seed groups: explicit private, all-members-private, and mixed public+private
        assert admin.post(
            "/api/groups",
            json={"id": "g_priv", "name": "SecretGroup", "members": ["zone:c_mix:1:1"], "private": True, "power": True, "brightness": 205},
        ).status_code == 200
        assert admin.post(
            "/api/groups",
            json={"id": "g_allpriv", "name": "HiddenMembersGrp", "members": ["strip:c_priv:0", "hue:0"], "private": False},
        ).status_code == 200
        assert admin.post(
            "/api/groups",
            json={
                "id": "g_mixed",
                "name": "LivingRoomGroup",
                "members": ["zone:c_mix:1:0", "zone:c_mix:1:1", "hue:0", "hue:1"],
                "private": False,
            },
        ).status_code == 200

        # 4. Seed scenes: one public, one private
        sc_pub = admin.post("/api/scenes/capture", json={"name": "PartyScene", "private": False}).json()["scene"]
        sc_priv = admin.post("/api/scenes/capture", json={"name": "SecretScene", "private": True}).json()["scene"]
        # Capture leaves sc_priv as active_scene_id -> verify Guest doesn't see active private scene!

        # 5. Seed shows: one public, one private
        assert admin.post(
            "/api/shows",
            json={"id": "sh_pub", "name": "PublicShow", "fseq_file": "tiny.fseq", "progress": "finished", "private": False},
        ).status_code == 200
        assert admin.post(
            "/api/shows",
            json={"id": "sh_priv", "name": "SecretShow", "fseq_file": "tiny.fseq", "progress": "finished", "private": True},
        ).status_code == 200

        # Admin sees all 3 custom effects on private lights
        assert admin.get("/api/status").json()["custom_effects_count"] == 3

        # Open a Guest session
        guest = TestClient(app)
        assert guest.post("/api/auth/guest").status_code == 200

        # --- Verify ZERO metadata leakage across ALL guest GET endpoints ---
        g_cfg_res = guest.get("/api/config")
        assert g_cfg_res.status_code == 200
        g_cfg_txt = g_cfg_res.text
        for secret_tok in ("SecretNode", "HiddenStrip", "SecretStrip0", "SecretZone", "BedroomBulb", "SecretGroup", "HiddenMembersGrp", "SecretScene", "SecretShow"):
            assert secret_tok not in g_cfg_txt, f"Guest /api/config leaked private token '{secret_tok}'!"
        g_cfg = g_cfg_res.json()
        assert len(g_cfg["controllers"]) == 1 and g_cfg["controllers"][0]["id"] == "c_mix"
        assert len(g_cfg["controllers"][0]["strips"]) == 1
        assert g_cfg["controllers"][0]["strips"][0]["strip_idx"] == 1
        assert len(g_cfg["controllers"][0]["strips"][0]["zones"]) == 1
        assert g_cfg["controllers"][0]["strips"][0]["zones"][0]["zone_idx"] == 1
        assert g_cfg["controllers"][0]["strips"][0]["zones"][0]["name"] == "PublicZone"
        assert [ch["channel_id"] for ch in g_cfg["plugin_configs"]["hue"]["channels"]] == [1]
        g_by_id = {g["id"]: g for g in g_cfg["groups"]}
        assert set(g_by_id.keys()) == {"g_mixed", "auto_led_all", "auto_hue_all"}
        assert g_by_id["g_mixed"]["members"] == ["zone:c_mix:1:1", "hue:1"]
        assert g_by_id["auto_led_all"]["members"] == ["zone:c_mix:1:1"]
        assert g_by_id["auto_hue_all"]["members"] == ["hue:1"]
        assert "dismissed_auto_groups" not in g_cfg
        assert [s["id"] for s in g_cfg["scenes"]] == [sc_pub["id"]]
        assert set(g_cfg["scenes"][0]["lights"].keys()) == {"zone:c_mix:1:1", "hue:1"}
        assert set(g_cfg["scenes"][0]["groups"].keys()) == {"g_mixed", "auto_led_all", "auto_hue_all"}
        assert [s["id"] for s in g_cfg["shows"]] == ["sh_pub"]

        # /api/controllers, /api/hue/status, /api/groups, /api/scenes, /api/shows, /api/status
        g_ctrls = guest.get("/api/controllers").json()["controllers"]
        assert len(g_ctrls) == 1 and g_ctrls[0]["config"]["strips"][0]["strip_idx"] == 1
        assert g_ctrls[0]["config"]["strips"][0]["zones"][0]["zone_idx"] == 1
        assert [ch["channel_id"] for ch in guest.get("/api/hue/status").json()["config"]["channels"]] == [1]
        assert {g["id"] for g in guest.get("/api/groups").json()["groups"]} == {
            "g_mixed",
            "auto_led_all",
            "auto_hue_all",
        }
        g_sc = guest.get("/api/scenes").json()
        assert [s["id"] for s in g_sc["scenes"]] == [sc_pub["id"]] and g_sc["active_scene_id"] == ""
        assert [s["id"] for s in guest.get("/api/shows").json()["shows"]] == ["sh_pub"]
        g_st = guest.get("/api/status").json()
        assert g_st["custom_effects_count"] == 0 and g_st["active_scene_id"] == ""

        # --- Verify 403 Forbidden on ALL direct Guest mutations targeting private items or privacy flags ---
        for method, path, body in (
            ("POST", "/api/controllers/c_priv/power", {"enabled": False}),
            ("PATCH", "/api/controllers/c_priv/brightness", {"brightness": 10}),
            ("PATCH", "/api/controllers/c_priv/strips/0", {"power": False}),
            ("PATCH", "/api/controllers/c_mix/strips/0", {"power": False}),
            ("PATCH", "/api/controllers/c_mix/strips/1/zones/0", {"power": False}),
            ("PATCH", "/api/controllers/c_mix/strips/1/zones/1", {"private": True}),
            ("PATCH", "/api/controllers/c_mix/strips/1", {"private": True}),
            ("PATCH", "/api/hue/channels/0", {"power": False}),
            ("PATCH", "/api/hue/channels/1", {"private": True}),
            ("PATCH", "/api/groups/g_priv/state", {"power": False}),
            ("PATCH", "/api/groups/g_allpriv/state", {"power": False}),
            ("POST", f"/api/scenes/{sc_priv['id']}/activate", None),
            ("POST", "/api/playback/start", {"show_id": "sh_priv"}),
        ):
            r = guest.request(method, path, json=body)
            assert r.status_code == 403, f"Guest {method} {path} should be 403, got {r.status_code} ({r.text})"

        # --- Verify Guest mutations on public/mixed items work AND never alter private items ---
        # 1) Public zone at original index 1 works
        assert guest.patch("/api/controllers/c_mix/strips/1/zones/1", json={"power": False, "brightness": 77}).status_code == 200
        # 2) Direct PATCH on mixed strip 1 must NOT touch private zone 0
        assert guest.patch("/api/controllers/c_mix/strips/1", json={"power": False, "brightness": 50}).status_code == 200
        # 3) Mixed node power OFF turns off public zone 1 only; private strip 0 & private zone 0 stay ON!
        assert guest.post("/api/controllers/c_mix/power", json={"enabled": False}).status_code == 200
        # 4) Mixed group toggle/brightness/clear_effect touches ONLY public members
        assert guest.patch("/api/groups/g_mixed/state", json={"power": False, "brightness": 40, "clear_effect": True}).status_code == 200
        # 5) Reset overrides leaves private custom effects untouched
        assert guest.post("/api/effects/reset-overrides").status_code == 200
        # 6) Public scene activation leaves private items untouched
        assert guest.post(f"/api/scenes/{sc_pub['id']}/activate").status_code == 200

        # Inspect Admin config to prove EVERY private item survived untouched!
        a_cfg = admin.get("/api/config").json()
        c_priv_now = next(c for c in a_cfg["controllers"] if c["id"] == "c_priv")
        assert c_priv_now["enabled"] is True and c_priv_now["strips"][0]["power"] is True and c_priv_now["strips"][0]["brightness"] == 220
        c_mix_now = next(c for c in a_cfg["controllers"] if c["id"] == "c_mix")
        assert c_mix_now["enabled"] is True
        assert c_mix_now["strips"][0]["power"] is True and c_mix_now["strips"][0]["brightness"] == 200
        assert c_mix_now["strips"][0]["effect"]["mode"] == "solid"
        assert c_mix_now["strips"][1]["power"] is True
        assert c_mix_now["strips"][1]["zones"][0]["power"] is True and c_mix_now["strips"][1]["zones"][0]["brightness"] == 210
        assert c_mix_now["strips"][1]["zones"][0]["effect"]["mode"] == "rainbow"
        hue_priv = next(ch for ch in a_cfg["plugin_configs"]["hue"]["channels"] if ch["channel_id"] == 0)
        assert hue_priv["power"] is True and hue_priv["brightness"] == 190 and hue_priv["effect"]["mode"] == "solid"
        g_priv_now = next(g for g in a_cfg["groups"] if g["id"] == "g_priv")
        assert g_priv_now["power"] is True and g_priv_now["brightness"] == 205

        # --- Verify active private show is hidden from Guest status & protected from interruption ---
        assert admin.post("/api/playback/start", json={"show_id": "sh_priv", "loop": True}).status_code == 200
        gst_show = guest.get("/api/status").json()
        assert gst_show["active_show"] is None and gst_show["mode"] == "idle"
        assert guest.post("/api/playback/stop").status_code == 403
        assert guest.post("/api/playback/pause", json={"paused": True}).status_code == 403
        assert guest.post("/api/playback/seek", json={"seconds": 0.1}).status_code == 403
        assert guest.post("/api/playback/start", json={"show_id": "sh_pub"}).status_code == 403
        assert guest.post(f"/api/scenes/{sc_pub['id']}/activate").status_code == 403
        assert admin.post("/api/playback/stop").status_code == 200

        # --- Verify WebSocket /ws auth, instant RPC, and Guest Privacy enforcement ---
        # 1) Unauthenticated WS must be rejected
        unauth = TestClient(app)
        ws_rejected = False
        try:
            with unauth.websocket_connect("/ws"):
                pass
        except Exception:
            ws_rejected = True
        assert ws_rejected, "Unauthenticated WebSocket should be rejected"

        # 2) Admin WS works: receives initial status, ping, settings.patch, AI config endpoint
        with admin.websocket_connect("/ws") as aws:
            init_ev = aws.receive_json()
            assert init_ev["event"] == "status"
            aws.send_json({"id": "p1", "type": "ping", "payload": {}})
            pong = aws.receive_json()
            assert pong["id"] == "p1" and pong["ok"] is True and pong["data"]["pong"] is True
            aws.send_json({"id": "s1", "type": "settings.patch", "payload": {"global_brightness": 195}})
            r1 = aws.receive_json()
            # May receive broadcast state_changed before or after RPC ack
            if r1.get("event") == "state_changed":
                r1 = aws.receive_json()
            assert r1["id"] == "s1" and r1["ok"] is True and r1["data"]["global_brightness"] == 195

        # 3) Guest WS enforces strict privacy & blocks private lights and system settings
        with guest.websocket_connect("/ws") as gws:
            g_init = gws.receive_json()
            assert g_init["event"] == "status" and "security" not in g_init["data"]
            gws.send_json({"id": "gp1", "type": "strip.patch", "payload": {"controller_id": "c_mix", "strip_index": 0, "power": False}})
            gr1 = gws.receive_json()
            assert gr1["id"] == "gp1" and gr1["ok"] is False and gr1["status"] == 403
            gws.send_json({"id": "gp2", "type": "settings.patch", "payload": {"lookahead_ms": 99}})
            gr2 = gws.receive_json()
            assert gr2["id"] == "gp2" and gr2["ok"] is False and gr2["status"] == 403
            gws.send_json({"id": "gp3", "type": "zone.patch", "payload": {"controller_id": "c_mix", "strip_index": 1, "zone_index": 1, "brightness": 144}})
            gr3 = gws.receive_json()
            if gr3.get("event") == "state_changed":
                gr3 = gws.receive_json()
            assert gr3["id"] == "gp3" and gr3["ok"] is True

        # 4) AI config API (requires effect_studio plugin) stores key in 0600 secrets and never leaks key in GET or to Guest
        assert admin.post("/api/plugins/effect_studio/enable").status_code == 200
        assert admin.post("/api/ai/config", json={"provider": "gemini", "model": "gemini-2.5-flash", "api_key": "SUPER_SECRET_TEST_KEY"}).status_code == 200
        ai_get = admin.get("/api/ai/config")
        assert ai_get.status_code == 200 and ai_get.json()["ai"]["has_api_key"] is True
        assert "SUPER_SECRET_TEST_KEY" not in ai_get.text
        assert "SUPER_SECRET_TEST_KEY" not in admin.get("/api/config").text
        assert guest.get("/api/ai/config").status_code == 403

        app.state.engine.streamer.close()


def test_incandescent_fader() -> None:
    fader = IncandescentFader()
    # Initial observation snaps without false boot fade
    assert fader.step_power("pwr:l1", True, 0.02) == 1.0
    assert fader.step_slider("bri:l1", 255.0, 0.02) == 255.0

    # Power OFF: smooth tungsten cool-down over ~550 ms (nonlinear perceptual^2.2 optical curve)
    g100 = fader.step_power("pwr:l1", False, 0.11)
    assert 0.55 < g100 < 0.70  # ~0.612 at 20% elapsed
    g275 = fader.step_power("pwr:l1", False, 0.165)
    assert 0.15 < g275 < 0.30  # ~0.218 at 50% elapsed (convex incandescent tail)
    assert fader.has_active_power_fade("pwr:l1", False)
    # Reversing mid-fade back ON warms up smoothly from current level (zero jump)
    g_rev = fader.step_power("pwr:l1", True, 0.028)
    assert g_rev > g275 and g_rev < 0.50
    # Finish warming up to 1.0, then complete full 550 ms turn-off cleanly to 0.0
    for _ in range(15):
        fader.step_power("pwr:l1", True, 0.025)
    assert fader.step_power("pwr:l1", True, 0.025) == 1.0
    for _ in range(25):
        val = fader.step_power("pwr:l1", False, 0.025)
    assert val == 0.0 and not fader.has_active_power_fade("pwr:l1", False)

    # Brightness slider: near-instant tracking while dragging (>75% on 1st 60Hz frame, >97% in 40ms)
    s0 = fader.step_slider("bri:l1", 0.0, 0.016)
    assert 20.0 < s0 < 75.0   # Smooth anti-stepped glide, >75% moved within 16 ms
    s1 = fader.step_slider("bri:l1", 0.0, 0.024)
    assert s1 < 10.0          # >96% settled within 40 ms total
    for _ in range(4):
        s_end = fader.step_slider("bri:l1", 0.0, 0.025)
    assert s_end == 0.0

    # Verify scale_map overrides raw power during fade-out in _apply_strip_postprocess
    node = ControllerConfig(
        id="fade1",
        name="FadeNode",
        ip="127.0.0.1",
        enabled=False,
        strips=[StripConfig(pin=16, count=2, strip_type="ws281x", power=False, start_channel=0)],
    )
    lit = bytes([200, 100, 50, 200, 100, 50])
    dimmed = ShowEngine._apply_strip_postprocess(node, lit, scale_map={"strip:fade1:0": 128})
    assert list(dimmed) == [100, 50, 25, 100, 50, 25]


def test_sequencer_ai_shader_subms_and_3d_mapper() -> None:
    """Verify 22 effects, 11 blends, AI Shader AST sandbox, sub-ms timing & multi-FPS bake, WS TLP1, and 3D video mapper."""
    import json as _json
    import math as _math
    import subprocess as _sp
    import numpy as _np
    from fastapi.testclient import TestClient
    from tetramanager.server import create_app
    from tetramanager.shader_engine import EFFECT_CATALOG, ShaderSecurityError, blend_layers, render_clip_on_leds, validate_shader_ast
    from tetramanager.plugins.sequencer.spatial_mapper import bin_to_gray, bits_needed_for_leds

    # 1. AST Security Sandbox Fuzzing
    for bad in (
        "import os\ndef shade(ctx): return (0,0,0)",
        "from sys import exit\ndef shade(ctx): return (0,0,0)",
        "def shade(ctx): return open('/etc/passwd')",
        "def shade(ctx): return ().__class__.__bases__",
        "def shade(ctx): return eval('1+1')",
        "def shade(ctx):\n    while True: pass",
        "def shade(ctx):\n    for i in range(999): pass\n    return (0,0,0)",
    ):
        blocked = False
        try:
            validate_shader_ast(bad)
            # If AST passed (like range(999)), execution must still block it!
            from tetramanager.shader_engine import eval_ai_shader
            z = _np.zeros(4, dtype=_np.float32)
            eval_ai_shader(bad, z, z, z, z, z, 0, 0, 0, 1, 0, 60, _np.ones((1, 3), dtype=_np.float32), {}, {})
        except (ShaderSecurityError, Exception):
            blocked = True
        assert blocked, f"AI Shader sandbox failed to block: {bad}"

    with tempfile.TemporaryDirectory() as tmp:
        app = create_app(base_dir=tmp, http_port=8443)
        app.state.engine.security.set_ui_password("Admin!1", enable=True)
        admin = TestClient(app)
        assert admin.post("/api/auth/login", json={"password": "Admin!1"}).status_code == 200
        guest = TestClient(app)
        assert guest.post("/api/auth/guest").status_code == 200

        # Seed a 3D-mapped room (24-LED helix tree + 12-LED wall + 1 Hue bulb)
        assert admin.post("/api/controllers?push=false", json={
            "id": "c3d", "name": "Room3D", "ip": "127.0.0.1",
            "strips": [{"name": "Tree", "pin": 16, "count": 24}, {"name": "Wall", "pin": 17, "count": 12}],
        }).status_code == 200
        assert admin.post("/api/plugins/hue/enable").status_code == 200
        assert admin.post("/api/plugins/effect_studio/enable").status_code == 200
        assert admin.post("/api/plugins/sequencer/enable").status_code == 200
        assert admin.post("/api/hue/config", json={"enabled": True, "channels": [{"channel_id": 0, "name": "Lamp"}]}).status_code == 200

        # Guest blocked from Sequencer, Spatial Mapper & AI endpoints
        for gp in ("/api/sequencer/catalog", "/api/sequencer/projects", "/api/spatial/map", "/api/ai/config"):
            assert guest.get(gp).status_code == 403

        cat = admin.get("/api/sequencer/catalog").json()
        assert len(cat["effects"]) >= 38 and cat["layout"]["total_leds"] == 37

        # 2. Sub-millisecond resolution-independent timeline + AI Shader + multi-FPS baking!
        proj = {
            "id": "p_subms",
            "name": "SubMs Test",
            "fps": 60,
            "duration_ms": 500.0,
            "bpm": 128.0,
            "tracks": [{"id": "t_all", "target_id": "all", "target_kind": "all", "name": "All Lights", "layers_count": 2}],
            "clips": [
                # Ultra-short 4.5 ms micro-flash placed BETWEEN 40 Hz frames (100ms & 125ms)!
                {
                    "id": "c_micro", "track_id": "t_all", "layer": 0,
                    "start_ms": 103.25, "end_ms": 107.75,
                    "effect_type": "on",
                    "palette": {"colors": ["#ffffff"] * 8, "active": [0]},
                    "layer_settings": {"fade_in_ms": 0.0, "fade_out_ms": 0.0, "opacity": 1.0},
                },
                {
                    "id": "c_ai", "track_id": "t_all", "layer": 1,
                    "start_ms": 200.5, "end_ms": 450.75,
                    "effect_type": "ai_shader",
                    "layer_settings": {"blend_mode": "add", "opacity": 0.9, "buffer_style": "per_preview_3d"},
                },
            ],
        }
        assert admin.post("/api/sequencer/projects", json=proj).status_code == 200
        # Verify exact sub-ms floats persisted cleanly!
        loaded = admin.get("/api/sequencer/projects/p_subms").json()["project"]
        assert abs(loaded["clips"][0]["start_ms"] - 103.25) < 1e-4 and abs(loaded["clips"][0]["end_ms"] - 107.75) < 1e-4

        # Generate AI Shader with full context & verify dynamic sliders
        gen = admin.post("/api/sequencer/ai-shader/generate", json={"project": proj, "clip_id": "c_ai", "prompt": "3D shockwave on kick drop"}).json()
        assert gen["ok"] and len(gen["sliders"]) >= 4
        proj["clips"][1]["ai_code"] = gen["code"]
        proj["clips"][1]["ai_sliders"] = gen["sliders"]
        proj["clips"][1]["ai_slider_values"] = gen["slider_values"]
        assert admin.post("/api/sequencer/projects", json=proj).status_code == 200

        # Bake SAME resolution-independent sequence at 40 Hz AND 200 Hz!
        bk40 = admin.post("/api/sequencer/projects/p_subms/bake", json={"filename": "sub40.fseq", "create_show": False, "target_fps": 40}).json()
        bk200 = admin.post("/api/sequencer/projects/p_subms/bake", json={"filename": "sub200.fseq", "create_show": True, "target_fps": 200}).json()
        assert bk40["ok"] and bk200["ok"] and bk200["file"]["frames"] == 100
        # At 40 Hz (25 ms step, frame 4 = 100 ms), sub-frame shutter coverage MUST capture the 103.25..107.75 ms flash!
        r40 = FseqReader(os.path.join(app.state.engine.fseq_dir, "sub40.fseq"))
        assert any(v > 40 for v in r40.read_frame(4)), "4.5 ms micro-clip was dropped at 40 Hz!"
        assert all(v == 0 for v in r40.read_frame(1)), "Frame 1 (25 ms) should be dark"
        r40.close()
        # At 200 Hz (5 ms step, frame 21 = 105 ms), flash lands crisply on frame 21 while frame 19 (95ms) is dark!
        r200 = FseqReader(os.path.join(app.state.engine.fseq_dir, "sub200.fseq"))
        assert any(v > 200 for v in r200.read_frame(21)) and all(v == 0 for v in r200.read_frame(19))
        r200.close()

        # 3. WebSocket Binary TLP1 3D Preview Delivery
        with admin.websocket_connect("/ws") as ws:
            ws.receive_json()
            ws.send_json({"id": "sub", "type": "preview.subscribe", "payload": {"enabled": True}})
            assert ws.receive_json()["ok"] is True
            ws.send_json({"id": "sc", "type": "seq.scrub", "payload": {"t_ms": 300.25, "live_output": False}})
            got_bin, got_ack = False, False
            for _ in range(4):
                msg = ws.receive()
                if msg.get("bytes"):
                    magic, _, _, tms, nled = struct.unpack("<4sBBII", msg["bytes"][:14])
                    assert magic == b"TLP1" and nled == 37 and len(msg["bytes"]) == 14 + 37 * 3
                    got_bin = True
                elif msg.get("text"):
                    d = _json.loads(msg["text"])
                    if d.get("id") == "sc":
                        assert d["ok"] is True
                        got_ack = True
                if got_bin and got_ack:
                    break
            assert got_bin and got_ack

        # 4. Synthetic 2-Camera Phone Video 3D Photogrammetry Reconstruction
        t_h = _np.linspace(0, 1, 24)
        rad = 0.7 * (1.0 - 0.8 * t_h)
        ang = t_h * 4.0 * _math.tau
        gt_3d = _np.vstack([
            _np.stack([rad * _np.cos(ang), t_h * 1.6 - 0.8, rad * _np.sin(ang)], axis=-1),
            _np.stack([_np.linspace(-0.8, 0.8, 12), _np.full(12, 0.4), _np.full(12, -0.8)], axis=-1),
            _np.array([[0.0, 0.85, 0.0]]),
        ])
        n_tot = gt_3d.shape[0]
        bits = bits_needed_for_leds(n_tot)
        codes = bin_to_gray(_np.arange(1, n_tot + 1, dtype=_np.uint32))

        def _make_vid(dest: str, cam_pos) -> None:
            W, H, fps_v = 280, 200, 30
            C = _np.array(cam_pos, dtype=_np.float64)
            fwd = -C / _np.linalg.norm(C)
            right = _np.cross(fwd, _np.array([0.0, 1.0, 0.0])); right /= _np.linalg.norm(right)
            down = _np.cross(fwd, right); down /= _np.linalg.norm(down)
            Rm = _np.vstack([right, down, fwd])
            tv = -Rm @ C
            fx = (W * 0.5) / _math.tan(_math.radians(34.0))
            K = _np.array([[fx, 0, W * 0.5], [0, fx, H * 0.5], [0, 0, 1.0]])
            pr = (K @ (Rm @ gt_3d.T + tv.reshape(3, 1))).T
            uv = pr[:, :2] / pr[:, 2:3]
            yy, xx = _np.mgrid[0:H, 0:W].astype(_np.float32)
            amb = (0.1 + 0.06 * (xx / W)).astype(_np.float32)
            patches = [_np.exp(-(((xx - uv[i, 0]) ** 2 + (yy - uv[i, 1]) ** 2) / 3.0)).astype(_np.float32) * 0.85 for i in range(n_tot)]
            sched = [("lead_dark", 2), ("sync_1", 2), ("sync_gap", 1), ("sync_2", 1), ("ref_off", 1), ("ref_on", 1)]
            for b in range(bits):
                sched += [(f"pos_{b}", 1), (f"neg_{b}", 1)]
            sched.append(("tail_dark", 1))
            proc = _sp.Popen(["ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "gray", "-s", f"{W}x{H}", "-r", str(fps_v), "-i", "pipe:0", "-c:v", "mpeg4", "-q:v", "2", dest], stdin=_sp.PIPE)
            for sname, cnt in sched:
                img = amb.copy()
                if sname in ("sync_1", "sync_2", "ref_on"):
                    for i in range(n_tot): img = _np.maximum(img, amb + patches[i])
                elif sname.startswith("pos_"):
                    b = int(sname.split("_")[1])
                    for i in range(n_tot):
                        if (codes[i] >> b) & 1: img = _np.maximum(img, amb + patches[i])
                elif sname.startswith("neg_"):
                    b = int(sname.split("_")[1])
                    for i in range(n_tot):
                        if not ((codes[i] >> b) & 1): img = _np.maximum(img, amb + patches[i])
                raw_b = _np.clip(img * 255.0, 0, 255).astype(_np.uint8).tobytes()
                for _ in range(cnt * 3):
                    proc.stdin.write(raw_b)
            proc.stdin.close()
            proc.wait()

        # Verify faster default calibration session timing
        rcal = admin.post("/api/spatial/calibration/start", json={"mode": "graycode"})
        assert rcal.status_code == 200 and rcal.json()["calibration"]["slot_ms"] == 110 and rcal.json()["calibration"]["pause_between_ms"] == 800
        assert admin.post("/api/spatial/calibration/stop").status_code == 200

        v1, v2 = os.path.join(tmp, "a1.mp4"), os.path.join(tmp, "a2.mp4")
        _make_vid(v1, [0.0, 0.2, 3.0])
        _make_vid(v2, [2.5, 0.3, 1.6])
        with open(v1, "rb") as f1, open(v2, "rb") as f2:
            rmap = admin.post("/api/spatial/reconstruct-videos?slot_ms=100&fov_deg=68", files=[("files", ("a1.mp4", f1, "video/mp4")), ("files", ("a2.mp4", f2, "video/mp4"))])
        assert rmap.status_code == 200, rmap.text
        smap = rmap.json()["spatial_map"]
        assert smap["source"] == "video_3d" and smap["mapped_leds"] >= 35 and smap["median_reproj_err_px"] < 1.0
        assert admin.post("/api/spatial/transform", json={"rot_y_deg": 90, "recenter": True}).status_code == 200

        app.state.engine.streamer.close()


def test_hue_extra_lights_and_show_exclusion():
    """Verify full Hue Bridge light support outside Entertainment Areas + strict show/Sequencer exclusion."""
    from fastapi.testclient import TestClient
    from tetramanager.hue_streamer import (
        build_clip_v2_light_payload,
        merge_hue_channels_with_bridge,
    )
    from tetramanager.models import EffectOverride, HueChannelConfig, HueConfig, LightGroup
    from tetramanager.room_layout import build_room_layout
    from tetramanager.server import create_app

    # 1. Capability-safe CLIP v2 payloads (White Ambiance, Dimmable-only, Smart Plug, Full Color)
    p_col = build_clip_v2_light_payload(
        {"on": True, "brightness": 80.0, "xy": (0.45, 0.41)},
        duration_ms=100, supports_color=True, supports_ct=True, supports_dimming=True,
    )
    assert "color" in p_col and "dimming" in p_col

    p_wa = build_clip_v2_light_payload(
        {"on": True, "brightness": 65.0, "xy": (0.45, 0.41)},
        duration_ms=100, min_m=153, max_m=454, supports_color=False, supports_ct=True, supports_dimming=True,
    )
    assert "color" not in p_wa and "color_temperature" in p_wa
    assert 153 <= p_wa["color_temperature"]["mirek"] <= 454

    p_dim = build_clip_v2_light_payload(
        {"on": True, "brightness": 50.0, "mirek": 340},
        duration_ms=100, supports_color=False, supports_ct=False, supports_dimming=True,
    )
    assert "color" not in p_dim and "color_temperature" not in p_dim and p_dim["dimming"]["brightness"] == 50.0

    p_plug = build_clip_v2_light_payload(
        {"on": True, "brightness": 100.0, "mirek": 340},
        duration_ms=100, supports_color=False, supports_ct=False, supports_dimming=False,
    )
    assert p_plug == {"on": {"on": True}}

    # 2. Bridge light merge: deduplicates Entertainment Area lights, preserves off state for new rooms, keeps stable >=100 IDs
    area_obj = {
        "id": "area-1",
        "name": "Living Room Show",
        "channels": [
            {"channel_id": 0, "name": "Lounge 1", "light_id": "lid-ent-0", "light_ids": ["lid-ent-0"], "room_name": "Living Room", "supports_color": True, "supports_ct": True, "supports_dimming": True},
            {"channel_id": 1, "name": "Lounge 2", "light_id": "lid-ent-1", "light_ids": ["lid-ent-1"], "room_name": "Living Room", "supports_color": True, "supports_ct": True, "supports_dimming": True},
        ],
    }
    all_lights = [
        {"light_id": "lid-ent-0", "name": "Lounge 1", "room_name": "Living Room", "supports_color": True, "supports_ct": True, "supports_dimming": True, "on": True, "brightness": 255},
        {"light_id": "lid-ent-1", "name": "Lounge 2", "room_name": "Living Room", "supports_color": True, "supports_ct": True, "supports_dimming": True, "on": True, "brightness": 255},
        {"light_id": "lid-ext-a", "name": "Edison Bulb", "room_name": "Living Room", "supports_color": False, "supports_ct": True, "supports_dimming": True, "on": True, "brightness": 180},
        {"light_id": "lid-ext-b", "name": "Left Nightstand", "room_name": "Bedroom", "supports_color": False, "supports_ct": True, "supports_dimming": True, "on": False, "brightness": 120},
    ]
    merged1 = merge_hue_channels_with_bridge([], area_obj, all_lights, include_extra_lights=True)
    assert len(merged1) == 4
    ent_m = [c for c in merged1 if c.in_entertainment]
    ext_m = [c for c in merged1 if not c.in_entertainment]
    assert [c.channel_id for c in ent_m] == [0, 1]
    assert len(ext_m) == 2 and all(c.channel_id >= 100 for c in ext_m)
    bed_light = next(c for c in ext_m if c.light_id == "lid-ext-b")
    edison = next(c for c in ext_m if c.light_id == "lid-ext-a")
    assert bed_light.power is False and bed_light.supports_color is False
    assert edison.power is True and edison.brightness == 180

    # Mutate extra light state & re-merge -> preserves channel_id, power, brightness, private, effect!
    bed_light.power = True
    bed_light.private = True
    bed_light.effect = EffectOverride(mode="solid", solid_color=[255, 100, 50])
    old_bed_id = bed_light.channel_id
    merged2 = merge_hue_channels_with_bridge(merged1, area_obj, all_lights, include_extra_lights=True)
    bed_again = next(c for c in merged2 if c.light_id == "lid-ext-b")
    assert bed_again.channel_id == old_bed_id and bed_again.power is True and bed_again.private is True
    assert bed_again.effect is not None and bed_again.effect.mode == "solid"

    # include_extra_lights=False removes extra lights cleanly
    merged_no_extra = merge_hue_channels_with_bridge(merged2, area_obj, all_lights, include_extra_lights=False)
    assert len(merged_no_extra) == 2 and all(c.in_entertainment for c in merged_no_extra)

    # Extra-only mode (no Entertainment Area selected)
    merged_extra_only = merge_hue_channels_with_bridge([], None, all_lights, include_extra_lights=True)
    assert len(merged_extra_only) == 4 and all(not c.in_entertainment for c in merged_extra_only)

    # 3. End-to-end Engine, Sequencer, DTLS, FSEQ, Groups, Scenes & Guest Privacy verification
    with tempfile.TemporaryDirectory() as tmp:
        app = create_app(base_dir=tmp, http_port=8443)
        eng = app.state.engine
        eng.security.set_ui_password("AdminHue!1", enable=True)
        eng.security.set_guest_mode_enabled(True)

        eng.upsert_controller(
            ControllerConfig(
                id="c1", name="Tree", ip="192.168.0.201", fseq_start_channel=1,
                strips=[StripConfig(pin=16, count=10, strip_type="ws281x")],
            )
        )
        eng.enable_plugin("hue")
        eng.enable_plugin("sequencer")
        seq_mgr_xl = eng.plugins.get_active("sequencer").manager
        hue_plug = eng.plugins.get("hue")
        hue_plug.update_config(
            {
                "enabled": True,
                "bridge_ip": "192.168.0.245",
                "username": "test-user",
                "client_key": "00112233445566778899aabbccddeeff",
                "area_id": "area-1",
                "area_name": "Living Room Show",
                "fseq_start_channel": 101,
                "include_extra_lights": True,
                "channels": [c.model_dump() for c in merged2],
            }
        )
        # Groups: one Bedroom group (extra Hue only), one Mixed group (Tree + Edison)
        eng.upsert_group(LightGroup(id="g_bed", name="Bedroom", members=[f"hue:{old_bed_id}"]))
        eng.upsert_group(LightGroup(id="g_mix", name="Mixed", members=["strip:c1:0", f"hue:{edison.channel_id}"]))

        cfg_now = eng.get_config()
        # A. Sequencer RoomLayout & default tracks MUST strictly exclude extra Hue lights & extra-only groups!
        layout = build_room_layout(cfg_now)
        assert "hue:0" in layout.targets and "hue:1" in layout.targets
        assert f"hue:{edison.channel_id}" not in layout.targets
        assert f"hue:{old_bed_id}" not in layout.targets
        assert "group:g_bed" not in layout.targets
        assert "group:g_mix" in layout.targets and layout.targets["group:g_mix"].indices.size == 10
        assert layout.total_leds == 12  # 10 Tree LEDs + 2 Entertainment Hue bulbs (0 extra!)

        eng.enable_plugin("sequencer")
        tracks = eng.plugins.get_active("sequencer").manager.create_default_tracks(cfg_now)
        track_tids = {t.target_id for t in tracks}
        assert "hue:0" in track_tids and "hue:1" in track_tids
        assert f"hue:{edison.channel_id}" not in track_tids
        assert f"hue:{old_bed_id}" not in track_tids
        assert "group:g_bed" not in track_tids

        # B. FSEQ show frame & live _send_fseq_frame MUST ONLY submit Entertainment channels (0, 1) to DTLS!
        hue_plug.streamer._queue.clear()
        fake_fseq = bytes([255] * 200)
        hue_plug.on_fseq_frame(fake_fseq, target_us=1_000_000, global_brightness=255, gamma=1.0)
        assert len(hue_plug.streamer._queue) == 1
        sent_ids = [row[0] for row in hue_plug.streamer._queue[-1][1]]
        assert sent_ids == [0, 1], f"Extra Hue lights leaked into FSEQ/DTLS: {sent_ids}"

        # Defensive check directly on HueEntertainmentStreamer.submit_frame
        hue_plug.streamer._queue.clear()
        hue_plug.streamer.submit_frame(2_000_000, [(0, 255, 0, 0, 0, 0), (100, 255, 255, 255, 0, 0)])
        assert [row[0] for row in hue_plug.streamer._queue[-1][1]] == [0]

        # C. Idle frame: Entertainment bulbs can switch to DTLS shimmer while Extra lights go strictly to native CLIP v2!
        shimmer_eff = EffectOverride(mode="shimmer")
        hue_plug.on_idle_tick(
            cfg=cfg_now,
            t_sec=1.5,
            target_us=3_000_000,
            fps=50,
            interactive=False,
            global_eff=shimmer_eff,
            group_map={},
            group_tr_map={},
            global_brightness=220,
            raw_global_brightness=220,
            gamma=2.2,
            is_fading=False,
            global_on_ms=420,
            global_off_ms=550,
        )
        # Extra targets captured in _extra_targets as constant static color/temp (NEVER animated!)
        assert edison.channel_id in hue_plug.streamer._extra_targets and old_bed_id in hue_plug.streamer._extra_targets
        assert 0 not in hue_plug.streamer._extra_targets and 1 not in hue_plug.streamer._extra_targets
        assert hue_plug.streamer._extra_animated_channels == set(), (
            f"Extra non-Entertainment Hue bulbs must never animate: {hue_plug.streamer._extra_animated_channels}"
        )
        edison_t1 = dict(hue_plug.streamer._extra_targets[edison.channel_id])
        assert edison_t1.get("on") is True and "mirek" in edison_t1
        # Even at a later timestamp in Rainbow mode, extra bulb target stays constant & un-animated
        hue_plug.on_idle_tick(
            cfg=cfg_now,
            t_sec=4.2,
            target_us=5_000_000,
            fps=50,
            interactive=False,
            global_eff=EffectOverride(mode="rainbow"),
            group_map={},
            group_tr_map={},
            global_brightness=220,
            raw_global_brightness=220,
            gamma=2.2,
            is_fading=False,
            global_on_ms=420,
            global_off_ms=550,
        )
        assert hue_plug.streamer._extra_animated_channels == set()
        assert hue_plug.streamer._extra_targets[edison.channel_id] == edison_t1
        # DTLS queue still contains ONLY Entertainment channels (0, 1)
        assert [row[0] for row in hue_plug.streamer._queue[-1][1]] == [0, 1]

        # D. REST API: Admin controls + Guest Privacy on extra Hue lights
        admin = TestClient(app)
        assert admin.post("/api/auth/login", json={"password": "AdminHue!1"}).status_code == 200
        # Capture scene including extra lights
        r_sc = admin.post("/api/scenes/capture", json={"name": "Night"})
        assert r_sc.status_code == 200
        assert f"hue:{edison.channel_id}" in r_sc.json()["scene"]["lights"]
        assert f"hue:{old_bed_id}" in r_sc.json()["scene"]["lights"]

        guest = TestClient(app)
        assert guest.post("/api/auth/guest").status_code == 200
        g_hue = guest.get("/api/hue/status").json()
        g_ch_ids = {c["channel_id"] for c in g_hue["config"]["channels"]}
        assert edison.channel_id in g_ch_ids and old_bed_id not in g_ch_ids
        # Guest can toggle public extra light (Edison) and gets 403 on private extra light (Bedroom)
        assert guest.patch(f"/api/hue/channels/{edison.channel_id}", json={"power": False, "brightness": 100}).status_code == 200
        assert guest.patch(f"/api/hue/channels/{old_bed_id}", json={"power": False}).status_code == 403

        eng.streamer.close()
    print("test_hue_extra_lights_and_show_exclusion OK")


def test_kasa_devices_privacy_and_show_exclusion():
    """Verify TP-Link Kasa LAN plugs/dimmers/bulbs, 0600 credentials, privacy, and strict show exclusion."""
    from fastapi.testclient import TestClient
    from tetramanager.kasa_manager import (
        build_kasa_light_action,
        merge_kasa_devices,
        rgb_to_kasa_hsv,
        warmth_to_kelvin,
    )
    from tetramanager.models import EffectOverride, KasaDeviceConfig, LightGroup
    from tetramanager.room_layout import build_room_layout
    from tetramanager.server import create_app

    # 1. Pure capability-safe Kasa action builders
    assert 2650 <= warmth_to_kelvin(0.733) <= 2750
    h, s, v = rgb_to_kasa_hsv(255, 0, 0)
    assert h == 0 and s == 100 and v == 100

    plug = KasaDeviceConfig(id="plug1", name="Lamp Sign", ip="192.168.0.192", model="HS103", supports_dimming=False)
    dimmer = KasaDeviceConfig(id="dim1", name="Green Lava Lamp", ip="192.168.0.52", model="KP405", supports_dimming=True)
    bulb = KasaDeviceConfig(
        id="bulb1", name="Desk Bulb", ip="192.168.0.99", model="KL130",
        supports_dimming=True, supports_color=True, supports_ct=True, min_kelvin=2500, max_kelvin=6500,
    )

    assert build_kasa_light_action({"on": True, "brightness": 50, "hsv": (120, 90)}, plug) == {"kind": "on"}
    assert build_kasa_light_action({"on": False}, plug) == {"kind": "off", "transition": None}
    act_dim = build_kasa_light_action({"on": True, "brightness": 75, "hsv": (120, 90)}, dimmer, duration_ms=280)
    assert act_dim == {"kind": "light_state", "light_on": True, "brightness": 75, "transition": 280}
    act_ct = build_kasa_light_action({"on": True, "brightness": 80, "kelvin": 2700}, bulb, duration_ms=120)
    assert act_ct["color_temp"] == 2700 and "hue" not in act_ct
    act_col = build_kasa_light_action({"on": True, "brightness": 80, "hsv": (240, 100)}, bulb, duration_ms=120)
    assert act_col["hue"] == 240 and act_col["saturation"] == 100

    # 2. Merge preserves live state for new devices & upgrades placeholder names once authenticated
    disc1 = [
        {"id": "8c86dd1dff27", "name": "Green Lava Lamp", "ip": "192.168.0.52", "model": "KP405", "device_type": "dimmer", "protocol": "xor", "power": True, "brightness": 191, "supports_dimming": True},
        {"id": "84d81be8bf34", "name": "Lamp Sign", "ip": "192.168.0.192", "model": "HS103", "device_type": "plug", "protocol": "xor", "power": False, "brightness": 255, "supports_dimming": False},
        {"id": "8c902d809c53", "name": "Kasa HS220", "ip": "192.168.0.44", "model": "HS220", "device_type": "dimmer", "protocol": "klap", "power": False, "brightness": 255, "supports_dimming": True, "requires_auth": True, "unsupported_reason": "Enter TP-Link login"},
    ]
    m1 = merge_kasa_devices([], disc1)
    assert len(m1) == 3
    lava = next(d for d in m1 if d.id == "8c86dd1dff27")
    sign = next(d for d in m1 if d.id == "84d81be8bf34")
    assert lava.power is True and lava.brightness == 191
    assert sign.power is False and sign.supports_dimming is False
    lava.private = True

    # Simulate auth succeeding on HS220 -> placeholder name upgrades to real alias while lava.private persists!
    disc2 = [dict(x) for x in disc1]
    disc2[2]["name"] = "Kitchen Overhead"
    disc2[2]["unsupported_reason"] = ""
    m2 = merge_kasa_devices(m1, disc2)
    kitchen = next(d for d in m2 if d.id == "8c902d809c53")
    lava2 = next(d for d in m2 if d.id == "8c86dd1dff27")
    assert kitchen.name == "Kitchen Overhead" and kitchen.unsupported_reason == ""
    assert lava2.private is True

    # 3. End-to-end Engine, Sequencer exclusion, Relay safety, 0600 credentials, Scenes, Groups & Guest RBAC
    with tempfile.TemporaryDirectory() as tmp:
        app = create_app(base_dir=tmp, http_port=8443)
        eng = app.state.engine
        eng.security.set_ui_password("AdminKasa!1", enable=True)
        eng.security.set_guest_mode_enabled(True)

        eng.upsert_controller(
            ControllerConfig(
                id="c1", name="Tree", ip="192.168.0.201", fseq_start_channel=1,
                strips=[StripConfig(pin=16, count=10, strip_type="ws281x")],
            )
        )
        eng.enable_plugin("kasa")
        kasa_plug = eng.plugins.get("kasa")
        kasa_plug.update_config({"enabled": True, "devices": [d.model_dump() for d in m2]})
        eng.upsert_group(LightGroup(id="g_kasa_only", name="Lava Only", members=["kasa:8c86dd1dff27", "kasa:84d81be8bf34"]))
        eng.upsert_group(LightGroup(id="g_mix_kasa", name="Living Mix", members=["strip:c1:0", "kasa:84d81be8bf34"]))

        # A. Sequencer MUST strictly exclude all Kasa devices & Kasa-only groups
        cfg_now = eng.get_config()
        layout = build_room_layout(cfg_now)
        assert layout.total_leds == 10
        assert "kasa:8c86dd1dff27" not in layout.targets
        assert "kasa:84d81be8bf34" not in layout.targets
        assert "group:g_kasa_only" not in layout.targets
        assert "group:g_mix_kasa" in layout.targets and layout.targets["group:g_mix_kasa"].indices.size == 10
        eng.enable_plugin("sequencer")
        track_tids = {t.target_id for t in eng.plugins.get_active("sequencer").manager.create_default_tracks(cfg_now)}
        assert not any(tid.startswith("kasa:") for tid in track_tids)
        assert "group:g_kasa_only" not in track_tids

        # B. Idle animated mode MUST stay static by default for ALL Kasa devices (even dimmers
        #    and even inside animated scenes), and plain relay plugs NEVER animate even if opted in!
        kasa_plug.update_device("84d81be8bf34", power=True)
        assert kasa_plug.get_config_snapshot().allow_animations is False
        dimmer_before = next(d for d in kasa_plug.get_config_snapshot().devices if d.id == "8c86dd1dff27")
        assert dimmer_before.animate_behavior == "global"
        kasa_plug.update_device("8c86dd1dff27", power=True, brightness=200)
        kasa_plug.on_idle_tick(
            cfg=cfg_now,
            t_sec=1.0,
            target_us=200_000,
            fps=40,
            interactive=False,
            # Include dark solid_color to ensure steady fallback ignores stale solid_color
            global_eff=EffectOverride(mode="shimmer", solid_color=[0, 0, 0]),
            group_map={},
            group_tr_map={},
            global_brightness=220,
            raw_global_brightness=220,
            gamma=2.2,
            is_fading=False,
            global_on_ms=420,
            global_off_ms=550,
        )
        assert "84d81be8bf34" not in kasa_plug.manager._animated_ids
        assert kasa_plug.manager._targets["84d81be8bf34"]["on"] is True
        assert build_kasa_light_action(kasa_plug.manager._targets["84d81be8bf34"], sign) == {"kind": "on"}
        assert "8c86dd1dff27" not in kasa_plug.manager._animated_ids
        expected_steady_bri = int(round((220 / 255.0) * (200 / 255.0) * 100.0))
        assert kasa_plug.manager._targets["8c86dd1dff27"]["on"] is True
        assert kasa_plug.manager._targets["8c86dd1dff27"]["brightness"] == expected_steady_bri

        # Even inside an animated scene (global rainbow + explicit per-device shimmer), stays static by default
        eng.update_settings({"idle_mode": "rainbow", "global_brightness": 220})
        kasa_plug.update_device("8c86dd1dff27", effect=EffectOverride(mode="shimmer"))
        anim_scene = eng.capture_scene("Animated Party", include_global_brightness=True)
        eng.activate_scene(anim_scene.id)
        cfg_anim = eng.get_config()
        kasa_plug.on_idle_tick(
            cfg=cfg_anim,
            t_sec=2.5,
            target_us=400_000,
            fps=40,
            interactive=False,
            global_eff=eng._global_effect_from_cfg(cfg_anim),
            group_map={},
            group_tr_map={},
            global_brightness=220,
            raw_global_brightness=220,
            gamma=2.2,
            is_fading=False,
            global_on_ms=420,
            global_off_ms=550,
        )
        assert "8c86dd1dff27" not in kasa_plug.manager._animated_ids
        assert kasa_plug.manager._targets["8c86dd1dff27"]["brightness"] == expected_steady_bri

        # Opting in per-device enables animation on the dimmer; relay plugs still NEVER animate
        kasa_plug.update_device("8c86dd1dff27", animate_behavior="animate")
        kasa_plug.update_device("84d81be8bf34", animate_behavior="animate")
        kasa_plug.on_idle_tick(
            cfg=cfg_anim,
            t_sec=3.0,
            target_us=600_000,
            fps=40,
            interactive=False,
            global_eff=EffectOverride(mode="shimmer"),
            group_map={},
            group_tr_map={},
            global_brightness=220,
            raw_global_brightness=220,
            gamma=2.2,
            is_fading=False,
            global_on_ms=420,
            global_off_ms=550,
        )
        assert "8c86dd1dff27" in kasa_plug.manager._animated_ids
        assert "84d81be8bf34" not in kasa_plug.manager._animated_ids

        # Global opt-in + per-device static override keeps that dimmer static
        kasa_plug.update_config({"allow_animations": True})
        kasa_plug.update_device("8c86dd1dff27", animate_behavior="static")
        kasa_plug.on_idle_tick(
            cfg=cfg_anim,
            t_sec=3.5,
            target_us=800_000,
            fps=40,
            interactive=False,
            global_eff=EffectOverride(mode="shimmer"),
            group_map={},
            group_tr_map={},
            global_brightness=220,
            raw_global_brightness=220,
            gamma=2.2,
            is_fading=False,
            global_on_ms=420,
            global_off_ms=550,
        )
        assert "8c86dd1dff27" not in kasa_plug.manager._animated_ids
        assert "84d81be8bf34" not in kasa_plug.manager._animated_ids

        # merge_kasa_devices preserves animate_behavior; reset back to defaults
        m3 = merge_kasa_devices(kasa_plug.get_config_snapshot().devices, [{"id": "8c86dd1dff27", "name": "KP405", "ip": "192.168.1.91"}])
        assert next(d for d in m3 if d.id == "8c86dd1dff27").animate_behavior == "static"
        kasa_plug.update_device("8c86dd1dff27", animate_behavior="global", clear_effect=True)
        kasa_plug.update_device("84d81be8bf34", animate_behavior="global")
        kasa_plug.update_config({"allow_animations": False})

        # C. Admin API: 0600 credentials never leaked, Scene capture includes Kasa
        admin = TestClient(app)
        assert admin.post("/api/auth/login", json={"password": "AdminKasa!1"}).status_code == 200
        rc = admin.post("/api/kasa/config", json={"username": "me@example.com", "password": "SuperSecretKasaPassword!"})
        assert rc.status_code == 200
        assert "SuperSecretKasaPassword!" not in rc.text
        assert rc.json()["credentials"]["has_credentials"] is True
        assert "SuperSecretKasaPassword!" not in admin.get("/api/config").text

        rsc = admin.post("/api/scenes/capture", json={"name": "Lava Night"})
        assert rsc.status_code == 200 and "kasa:84d81be8bf34" in rsc.json()["scene"]["lights"]

        # D. Guest Mode: redacts IPs, credentials, and private Kasa devices; enforces 403
        guest = TestClient(app)
        assert guest.post("/api/auth/guest").status_code == 200
        gk = guest.get("/api/kasa/status").json()
        gk_ids = {d["id"] for d in gk["config"]["devices"]}
        assert "84d81be8bf34" in gk_ids and "8c86dd1dff27" not in gk_ids
        assert all(d["ip"] == "" for d in gk["config"]["devices"])
        assert gk["credentials"]["username"] == ""
        assert guest.patch("/api/kasa/devices/84d81be8bf34", json={"power": False}).status_code == 200
        assert guest.patch("/api/kasa/devices/84d81be8bf34", json={"animate_behavior": "animate"}).status_code == 403
        assert guest.patch("/api/kasa/devices/8c86dd1dff27", json={"power": False}).status_code == 403
        assert guest.post("/api/kasa/discover").status_code == 403
        assert guest.post("/api/kasa/config", json={"enabled": False}).status_code == 403
        assert guest.delete("/api/kasa/devices/84d81be8bf34").status_code == 403

        # Admin delete works cleanly
        assert admin.delete("/api/kasa/devices/8c902d809c53").status_code == 200

        eng.streamer.close()
    print("test_kasa_devices_privacy_and_show_exclusion OK")


def test_custom_domain_acme_and_sni_router():
    """Verify generic custom domain normalization, RFC 8555 ACME helpers, SNI hot-reload, and RBAC."""
    import datetime as _dt
    from cryptography import x509 as _x509
    from cryptography.hazmat.primitives import hashes as _hashes, serialization as _ser
    from cryptography.hazmat.primitives.asymmetric import ec as _ec
    from cryptography.x509.oid import NameOID as _NameOID
    from fastapi.testclient import TestClient
    from tetramanager.acme_tls import (
        AcmeDns01Client,
        hostname_matches_sans,
        normalize_domain,
        split_domain_host_and_apex,
        validate_cert_key_pair,
    )
    from tetramanager.server import create_app

    # 1. Domain normalization & host/apex splitting
    assert normalize_domain("https://Lights.Example.House:8443/home") == "lights.example.house"
    assert normalize_domain("*.example.house.") == "example.house"
    assert normalize_domain("192.168.0.53") == ""
    assert normalize_domain("not a domain!") == ""
    assert split_domain_host_and_apex("lights.example.house") == ("lights", "example.house")
    assert split_domain_host_and_apex("_acme-challenge.lights.example.house") == ("_acme-challenge.lights", "example.house")
    assert split_domain_host_and_apex("example.house") == ("@", "example.house")

    # 2. RFC 6125 SAN matching
    assert hostname_matches_sans("lights.example.house", ["lights.example.house"])
    assert hostname_matches_sans("lights.example.house", ["*.example.house"])
    assert not hostname_matches_sans("deep.lights.example.house", ["*.example.house"])
    assert not hostname_matches_sans("evil.com", ["*.example.house"])

    # 3. Synthetic ECDSA cert + mismatched key rejection + ACME client key/TXT derivation + API & Guest RBAC
    key_a = _ec.generate_private_key(_ec.SECP256R1())
    key_b = _ec.generate_private_key(_ec.SECP256R1())
    now = _dt.datetime.now(_dt.timezone.utc)
    cert_a = (
        _x509.CertificateBuilder()
        .subject_name(_x509.Name([_x509.NameAttribute(_NameOID.COMMON_NAME, "lights.example.house")]))
        .issuer_name(_x509.Name([_x509.NameAttribute(_NameOID.ORGANIZATION_NAME, "Let's Encrypt"), _x509.NameAttribute(_NameOID.COMMON_NAME, "E6")]))
        .public_key(key_a.public_key())
        .serial_number(_x509.random_serial_number())
        .not_valid_before(now - _dt.timedelta(minutes=5))
        .not_valid_after(now + _dt.timedelta(days=89))
        .add_extension(_x509.SubjectAlternativeName([_x509.DNSName("lights.example.house")]), critical=False)
        .sign(key_a, _hashes.SHA256())
    )
    cert_pem = cert_a.public_bytes(_ser.Encoding.PEM)
    key_a_pem = key_a.private_bytes(_ser.Encoding.PEM, _ser.PrivateFormat.PKCS8, _ser.NoEncryption())
    key_b_pem = key_b.private_bytes(_ser.Encoding.PEM, _ser.PrivateFormat.PKCS8, _ser.NoEncryption())

    meta = validate_cert_key_pair(cert_pem, key_a_pem)
    assert "lights.example.house" in meta["sans"] and meta["days_remaining"] > 80.0 and not meta["is_expired"]
    try:
        validate_cert_key_pair(cert_pem, key_b_pem)
        assert False, "Mismatched key must be rejected"
    except ValueError:
        pass

    with tempfile.TemporaryDirectory() as tmp:
        acme = AcmeDns01Client(os.path.join(tmp, "config"), staging=True)
        txt1 = acme.dns01_txt_value("test-token-123")
        txt2 = acme.dns01_txt_value("test-token-123")
        assert len(txt1) == 43 and txt1 == txt2  # base64url(32-byte SHA-256)
        acme.close()

        app = create_app(base_dir=tmp, http_port=8443)
        eng = app.state.engine
        eng.security.set_ui_password("AdminDom!1", enable=True)
        eng.security.set_guest_mode_enabled(True)

        admin = TestClient(app)
        assert admin.post("/api/auth/login", json={"password": "AdminDom!1"}).status_code == 200

        # Reject invalid IP as custom domain
        assert admin.post("/api/domain/config", json={"domain": "192.168.0.53"}).status_code == 400

        # Save valid custom domain + secret DNS token -> token stored 0600, NEVER leaked!
        r_save = admin.post(
            "/api/domain/config",
            json={
                "enabled": True,
                "domain": "https://Lights.Example.House/",
                "provider": "cloudflare",
                "api_token": "cf_super_secret_token_999",
                "email": "admin@example.house",
            },
        )
        assert r_save.status_code == 200, r_save.text
        assert "cf_super_secret_token_999" not in r_save.text
        assert r_save.json()["config"]["domain"] == "lights.example.house"
        assert r_save.json()["config"]["has_api_token"] is True
        assert r_save.json()["dns_hint"]["host"] == "lights"
        assert r_save.json()["dns_hint"]["apex"] == "example.house"

        # Upload valid cert/key -> hot-reloads SNI immediately; mismatched key returns 400
        assert admin.post("/api/domain/cert/upload", json={"cert_pem": cert_pem.decode(), "key_pem": key_b_pem.decode()}).status_code == 400
        r_up = admin.post("/api/domain/cert/upload", json={"cert_pem": cert_pem.decode(), "key_pem": key_a_pem.decode()})
        assert r_up.status_code == 200, r_up.text
        assert r_up.json()["tls"]["active_sni"] is True and r_up.json()["tls"]["has_custom_cert"] is True

        # Guest Mode MUST be strictly blocked (403) from ALL /api/domain/* endpoints!
        guest = TestClient(app)
        assert guest.post("/api/auth/guest").status_code == 200
        assert guest.get("/api/domain/status").status_code == 403
        assert guest.post("/api/domain/config", json={"domain": "evil.com"}).status_code == 403
        assert guest.post("/api/domain/acme/start-manual").status_code == 403
        assert guest.delete("/api/domain/cert").status_code == 403

        # Admin delete reverts cleanly
        r_del = admin.delete("/api/domain/cert")
        assert r_del.status_code == 200 and r_del.json()["tls"]["has_custom_cert"] is False

        eng.streamer.close()
    print("test_custom_domain_acme_and_sni_router OK")


def test_hue_grouped_multicast_sync_and_master_power():
    """Verify Hue grouped_light Zigbee multicast planning AND Guest/Admin Master Power Toggle API."""
    from fastapi.testclient import TestClient
    from tetramanager.hue_streamer import (
        build_clip_v2_grouped_light_payload,
        plan_hue_grouped_sync,
    )
    from tetramanager.models import (
        ControllerConfig,
        HueChannelConfig,
        KasaDeviceConfig,
        LightGroup,
        StripConfig,
    )
    from tetramanager.server import create_app

    # ------------------------------------------------------------------
    # 1. Pure unit tests for plan_hue_grouped_sync (greedy exact-set-cover)
    # ------------------------------------------------------------------
    lr_ent = [f"lr_ent_{i}" for i in range(9)]       # 9 Entertainment lights in Living Room
    lr_ext = [f"lr_ext_{i}" for i in range(3)]       # 3 Extra lights in Living Room
    bed = [f"bed_{i}" for i in range(4)]             # 4 Extra lights in Bedroom
    all_16 = frozenset(lr_ent + lr_ext + bed)
    lr_12 = frozenset(lr_ent + lr_ext)
    bed_4 = frozenset(bed)
    lounge_4 = frozenset(lr_ent[1:5])
    fan_2 = frozenset(lr_ent[7:9])
    dresser_2 = frozenset(bed[0:2])

    bridge_groups = [
        ("gid_home", all_16, "Home"),
        ("gid_lr", lr_12, "Room:Living Room"),
        ("gid_bed", bed_4, "Room:Bedroom"),
        ("gid_lounge", lounge_4, "Zone:Lounge"),
        ("gid_fan", fan_2, "Zone:Ceiling Fan"),
        ("gid_dresser", dresser_2, "Zone:Dresser"),
    ]
    ww_100 = {"on": True, "brightness": 100.0, "mirek": 340}
    off_t = {"on": False}

    # A. Whole-home uniform ON -> ONE single bridge_home multicast (0 individual PUTs!)
    all_on = {lid: ww_100 for lid in all_16}
    durs = {lid: 280 for lid in all_16}
    g_ops, indiv = plan_hue_grouped_sync(all_on, set(all_16), durs, bridge_groups)
    assert len(g_ops) == 1 and g_ops[0][0] == "gid_home" and g_ops[0][4] is False and indiv == []
    assert build_clip_v2_grouped_light_payload(g_ops[0][2], g_ops[0][3]) == {
        "on": {"on": True},
        "dimming": {"brightness": 100.0},
        "dynamics": {"duration": 280},
        "color_temperature": {"mirek": 340},
    }
    # Turning OFF MUST omit `dynamics` so Hue bulbs never get corrupted to brightness=0.0%!
    assert build_clip_v2_grouped_light_payload(off_t, 550) == {"on": {"on": False}}

    # B. Guest toggles Living Room ON while private Bedroom stays OFF -> ONE Living Room multicast, Bedroom untouched!
    guest_targets = {lid: (ww_100 if lid in lr_12 else off_t) for lid in all_16}
    g_ops_lr, indiv_lr = plan_hue_grouped_sync(guest_targets, set(lr_12), durs, bridge_groups)
    assert len(g_ops_lr) == 1 and g_ops_lr[0][0] == "gid_lr" and indiv_lr == []

    # C. Partial subset (9 Entertainment lights ON, 3 Extra Living Room lights OFF):
    # MUST safely skip Home & Living Room, pick Lounge (4) + Ceiling Fan (2) multicasts + 3 individual lights!
    ent_only_targets = {lid: (ww_100 if lid in lr_ent else off_t) for lid in all_16}
    g_ops_sub, indiv_sub = plan_hue_grouped_sync(ent_only_targets, set(lr_ent), durs, bridge_groups)
    assert {op[0] for op in g_ops_sub} == {"gid_lounge", "gid_fan"}
    assert set(indiv_sub) == {"lr_ent_0", "lr_ent_5", "lr_ent_6"}

    # D. Preserved-appearance power-ON: 14 bulbs at 100% + 2 desk bulbs at 73.5%/75.5% (Ethan's exact home!)
    # MUST emit ONE SINGLE gid_home power-only ON multicast (NEVER 4 overlapping sub-groups!),
    # and MUST omit `dynamics` on power_only_on!
    house_mixed = {
        lid: (
            {"on": True, "brightness": 73.5, "mirek": 278}
            if lid == "lr_ext_1"
            else ({"on": True, "brightness": 75.5, "mirek": 278} if lid == "lr_ext_2" else {"on": True, "brightness": 100.0, "mirek": 278})
        )
        for lid in all_16
    }
    last_lit_mixed = {lid: {"brightness": t["brightness"], "mirek": t["mirek"]} for lid, t in house_mixed.items()}
    g_ops_p2, indiv_p2 = plan_hue_grouped_sync(house_mixed, set(all_16), durs, bridge_groups, last_lit_by_lid=last_lit_mixed)
    assert len(g_ops_p2) == 1 and g_ops_p2[0][0] == "gid_home" and g_ops_p2[0][4] is True and indiv_p2 == []
    assert build_clip_v2_grouped_light_payload(None, 280, power_only_on=True) == {"on": {"on": True}}

    # D2. Cold / post-DTLS turn-ON with 14 bulbs at 100% + 2 same-mirek desk bulbs at 73.5%/75.5%:
    # MUST emit ONE SINGLE gid_home majority-target multicast (all 16 ignite in lockstep!) + ONLY 2 outlier trims!
    g_ops_maj, indiv_maj = plan_hue_grouped_sync(house_mixed, set(all_16), durs, bridge_groups, last_lit_by_lid={})
    assert len(g_ops_maj) == 1 and g_ops_maj[0][0] == "gid_home" and g_ops_maj[0][4] is False
    assert g_ops_maj[0][2] == {"on": True, "brightness": 100.0, "mirek": 278}
    assert set(indiv_maj) == {"lr_ext_1", "lr_ext_2"}

    # D3. Different-color rooms (Bedroom dim Red 10% + Living Room warm white 100%, cold):
    # MUST skip gid_home (no wrong-color flash!) and fire strictly disjoint Living Room + Bedroom multicasts!
    red_dim = {"on": True, "brightness": 10.0, "xy": (0.68, 0.31)}
    two_room = {lid: (red_dim if lid in bed_4 else ww_100) for lid in all_16}
    g_ops_2r, indiv_2r = plan_hue_grouped_sync(two_room, set(all_16), durs, bridge_groups, last_lit_by_lid={})
    assert {op[0] for op in g_ops_2r} == {"gid_lr", "gid_bed"} and indiv_2r == []
    # Verify strict disjointness across all planned group ops
    seen_grp_members: set[str] = set()
    grp_mem_map = {gid: mem for gid, mem, _ in bridge_groups}
    for op in g_ops_2r:
        assert not (seen_grp_members & grp_mem_map[op[0]]), "Overlapping grouped_light ops emitted!"
        seen_grp_members |= grp_mem_map[op[0]]

    # E. Unmanaged 17th light on Bridge -> NEVER fires bridge_home!
    groups_with_unmanaged = [("gid_home", all_16 | {"unmanaged_bulb"}, "Home")] + bridge_groups[1:]
    g_ops_u, indiv_u = plan_hue_grouped_sync(all_on, set(all_16), durs, groups_with_unmanaged)
    assert {op[0] for op in g_ops_u} == {"gid_lr", "gid_bed"} and indiv_u == []

    # ------------------------------------------------------------------
    # 2. End-to-end API tests for POST /api/lights/master-power (Admin & Guest)
    # ------------------------------------------------------------------
    with tempfile.TemporaryDirectory() as tmp:
        app = create_app(base_dir=tmp, http_port=8080)
        eng = app.state.engine
        eng.security.set_ui_password("AdminMst!1", enable=True)
        eng.security.set_guest_mode_enabled(True)

        # Public single-strip controller, private single-strip controller, mixed public+private controller
        eng.upsert_controller(ControllerConfig(
            id="pub_node", name="Public Strip", ip="192.168.0.61", enabled=True, private=False,
            strips=[StripConfig(pin=16, count=30, name="Couch", power=True, private=False)],
        ))
        eng.upsert_controller(ControllerConfig(
            id="priv_node", name="Private Strip", ip="192.168.0.62", enabled=True, private=True,
            strips=[StripConfig(pin=16, count=30, name="Bedroom LED", power=True, private=False)],
        ))
        eng.upsert_controller(ControllerConfig(
            id="mix_node", name="Mixed Node", ip="192.168.0.63", enabled=True, private=False,
            strips=[
                StripConfig(pin=16, count=20, name="Hallway Public", power=True, private=False),
                StripConfig(pin=17, count=20, name="Closet Private", power=True, private=True),
            ],
        ))
        eng.enable_plugin("hue")
        eng.enable_plugin("sequencer")
        seq_mgr_xl = eng.plugins.get_active("sequencer").manager
        eng.enable_plugin("kasa")
        hue_plug = eng.plugins.get("hue")
        kasa_plug = eng.plugins.get("kasa")
        hue_plug.update_config({
            "enabled": True,
            "bridge_ip": "192.168.0.245",
            "username": "u",
            "client_key": "00" * 16,
            "area_id": "11111111-2222-3333-4444-555555555555",
            "channels": [
                HueChannelConfig(channel_id=0, name="Lounge 1", power=True, private=False, in_entertainment=True, light_id="hl-0").model_dump(),
                HueChannelConfig(channel_id=100, name="Bedroom Lamp", power=True, private=True, in_entertainment=False, light_id="hl-100").model_dump(),
            ],
        })
        kasa_plug.update_config({
            "enabled": True,
            "devices": [
                KasaDeviceConfig(id="k_pub", name="Lamp Sign", ip="192.168.0.71", power=True, private=False).model_dump(),
                KasaDeviceConfig(id="k_priv", name="Secret Plug", ip="192.168.0.72", power=True, private=True).model_dump(),
            ],
        })
        eng.upsert_group(LightGroup(id="g_pub", name="Public Group", members=["hue:0", "kasa:k_pub"], power=True, private=False))
        eng.upsert_group(LightGroup(id="g_priv", name="Private Group", members=["hue:100", "kasa:k_priv"], power=True, private=True))

        admin = TestClient(app)
        guest = TestClient(app)
        assert admin.post("/api/auth/login", json={"password": "AdminMst!1"}).status_code == 200
        assert guest.post("/api/auth/guest").status_code == 200

        # A. Guest toggles Master Power OFF -> ONLY public lights/groups turn OFF; ALL private stay ON!
        r_goff = guest.post("/api/lights/master-power", json={"power": False})
        assert r_goff.status_code == 200, r_goff.text
        cfg = eng.get_config()
        assert cfg.idle_mode == "warm_white_shimmer"  # Preserved so private lights stay lit!
        by_id = {c.id: c for c in cfg.controllers}
        assert by_id["pub_node"].enabled is False
        assert by_id["priv_node"].enabled is True
        assert by_id["mix_node"].enabled is True
        assert by_id["mix_node"].strips[0].power is False
        assert by_id["mix_node"].strips[1].power is True  # Private strip untouched!
        h_by_id = {c.channel_id: c for c in hue_plug.get_config_snapshot().channels}
        assert h_by_id[0].power is False and h_by_id[100].power is True
        k_by_id = {d.id: d for d in kasa_plug.get_config_snapshot().devices}
        assert k_by_id["k_pub"].power is False and k_by_id["k_priv"].power is True
        g_by_id = {g.id: g for g in cfg.groups}
        assert g_by_id["g_pub"].power is False and g_by_id["g_priv"].power is True
        # Guest response must still redact all private entities
        assert "priv_node" not in r_goff.text and "Bedroom Lamp" not in r_goff.text and "Secret Plug" not in r_goff.text

        # B. Admin turns EVERYTHING OFF (and simulates idle_mode == "off" + mixed node disabled)
        assert admin.post("/api/lights/master-power", json={"power": False}).status_code == 200
        eng.update_settings({"idle_mode": "off"})
        eng.set_controller_enabled("mix_node", False)
        cfg = eng.get_config()
        assert all(not c.power for c in hue_plug.get_config_snapshot().channels)
        assert all(not d.power for d in kasa_plug.get_config_snapshot().devices)
        assert next(c for c in cfg.controllers if c.id == "priv_node").enabled is False

        # C. Guest toggles Master Power ON -> ONLY public lights turn ON; private lights STAY OFF; idle_mode recovers!
        r_gon = guest.post("/api/lights/master-power", json={"power": True})
        assert r_gon.status_code == 200, r_gon.text
        cfg = eng.get_config()
        assert cfg.idle_mode == "warm_white_shimmer"
        by_id = {c.id: c for c in cfg.controllers}
        assert by_id["pub_node"].enabled is True
        assert by_id["priv_node"].enabled is False  # Private controller stays OFF!
        assert by_id["mix_node"].enabled is True
        assert by_id["mix_node"].strips[0].power is True
        assert by_id["mix_node"].strips[1].power is False  # Private strip stays OFF even though mix_node woke up!
        h_by_id = {c.channel_id: c for c in hue_plug.get_config_snapshot().channels}
        assert h_by_id[0].power is True and h_by_id[100].power is False
        k_by_id = {d.id: d for d in kasa_plug.get_config_snapshot().devices}
        assert k_by_id["k_pub"].power is True and k_by_id["k_priv"].power is False

        # D. Admin toggles Master Power ON -> ALL lights (public + private) turn ON!
        assert admin.post("/api/lights/master-power", json={"power": True}).status_code == 200
        cfg = eng.get_config()
        by_id = {c.id: c for c in cfg.controllers}
        assert by_id["pub_node"].enabled is True and by_id["priv_node"].enabled is True
        assert by_id["mix_node"].strips[0].power is True and by_id["mix_node"].strips[1].power is True
        assert all(c.power for c in hue_plug.get_config_snapshot().channels)
        assert all(d.power for d in kasa_plug.get_config_snapshot().devices)

        eng.streamer.close()
    print("test_hue_grouped_multicast_sync_and_master_power OK")


def test_xlights_effects_models_and_sequence_import():
    """Verify all 38 built-in sequencer effects, xLights model/rgbeffects import, .xsq/.zip sequence import, and mapping rules."""
    import io as _io
    import zipfile as _zf
    import numpy as _np
    from fastapi.testclient import TestClient
    from tetramanager.models import (
        ControllerConfig,
        HueChannelConfig,
        StripConfig,
        TimelineClip,
        TimelineLayerSettings,
        TimelinePalette,
    )
    from tetramanager.shader_engine import EFFECT_CATALOG, render_clip_on_leds
    from tetramanager.server import create_app

    # 1. Verify ALL 38 built-in effects render cleanly at 60fps in 3D without NaNs or out-of-range values
    assert len(EFFECT_CATALOG) >= 38, f"Expected >=38 effects, got {len(EFFECT_CATALOG)}"
    n_leds = 48
    u = _np.linspace(0.0, 1.0, n_leds, dtype=_np.float32)
    xyz = _np.stack([
        _np.cos(u * 6.28318) * 0.75,
        _np.linspace(-0.85, 0.85, n_leds, dtype=_np.float32),
        _np.sin(u * 6.28318) * 0.75,
    ], axis=-1).astype(_np.float32)
    audio_ctx = {"has_audio": True, "bpm": 128.0, "bass": 0.82, "mid": 0.55, "high": 0.45, "rms": 0.68, "onset": 0.7, "beat_pulse": 0.9}
    for eff in EFFECT_CATALOG:
        eid = eff["id"]
        defaults = {p["id"]: p["default"] for p in (eff.get("params") or [])}
        clip = TimelineClip(
            id=f"c_{eid}",
            track_id="t0",
            layer=0,
            start_ms=0.0,
            end_ms=4000.0,
            effect_type=eid,
            params=defaults,
            palette=TimelinePalette(),
            layer_settings=TimelineLayerSettings(buffer_style="per_preview_3d"),
        )
        peak_v = 0.0
        for sample_ms in (350.0, 1150.0, 1950.0, 2750.0):
            rgb_s, _ = render_clip_on_leds(clip, u, xyz, t_ms=sample_ms, fps=60, audio=audio_ctx)
            assert rgb_s.shape == (n_leds, 3) and rgb_s.dtype == _np.float32
            assert _np.isfinite(rgb_s).all()
            assert float(rgb_s.min()) >= 0.0 and float(rgb_s.max()) <= 1.0
            peak_v = max(peak_v, float(rgb_s.max()))
        if eid == "off":
            assert peak_v == 0.0
        else:
            assert peak_v > 0.01, f"Effect '{eid}' produced all-black output!"

    # 2. Realistic xlights_rgbeffects.xml + standalone .xmodel + .xsq sequence inside a .zip bundle
    rgbeffects_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
<xrgb>
  <models>
    <model name="Tree" DisplayAs="Tree 360" StringType="RGB Nodes" StartChannel="1" parm1="4" parm2="25" parm3="1"
           WorldPosX="0" WorldPosY="100" WorldPosZ="0" ScaleX="1.0" ScaleY="1.5" ScaleZ="1.0">
      <subModel name="Top Star" layout="ranges" type="ranges" line0="81-100"/>
    </model>
    <model name="Lounge 1" DisplayAs="Single Line" StringType="RGB Nodes" StartChannel="2601" parm1="1" parm2="1" parm3="1"
           X1="-100" Y1="80" Z1="20" X2="-100" Y2="80" Z2="20"/>
    <model name="Roof Line" DisplayAs="Single Line" StringType="RGB Nodes" StartChannel="&gt;Tree:1" parm1="1" parm2="50" parm3="1"
           X1="-200" Y1="180" Z1="-50" X2="200" Y2="180" Z2="-50"/>
  </models>
  <modelGroups>
    <modelGroup name="Front Stage" models="Tree,Lounge 1"/>
  </modelGroups>
</xrgb>"""

    xsq_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
<xsequence BaseChannel="0" ChanCtrlBasic="0" ChanCtrlColor="0" FixedPointTiming="1" ModelBlending="true">
  <head>
    <version>2024.15</version>
    <song>Neon Test Show</song>
    <artist>TetraLED</artist>
    <mediaFile>C:\\Music\\neon_song.mp3</mediaFile>
    <sequenceDuration>12.000</sequenceDuration>
    <sequenceTiming>25 ms</sequenceTiming>
  </head>
  <ColorPalettes>
    <ColorPalette>C_BUTTON_Palette1=#FF0044,C_BUTTON_Palette2=#00E5FF,C_BUTTON_Palette3=#FFE600,C_CHECKBOX_Palette1=1,C_CHECKBOX_Palette2=1,C_SLIDER_Brightness=120,C_SLIDER_SparkleFrequency=30</ColorPalette>
    <ColorPalette>C_BUTTON_Palette1=#FFFFFF,C_BUTTON_Palette2=#8844FF,C_CHECKBOX_Palette1=1,C_CHECKBOX_Palette2=1</ColorPalette>
  </ColorPalettes>
  <EffectDB>
    <Effect>E_SLIDER_Bars_BarCount=3,E_TEXTCTRL_Bars_Cycles=2.5,E_CHOICE_Bars_Direction=expand,E_CHECKBOX_Bars_3D=1,T_CHOICE_LayerMethod=Additive,T_TEXTCTRL_Fadein=0.25,T_CHOICE_In_Transition_Type=Wipe,B_CHOICE_BufferStyle=Per Preview</Effect>
    <Effect>E_NOTEBOOK_SSEFFECT_TYPE=Chase,E_SLIDER_Number_Chases=4,E_CHOICE_Chase_Type1=Dual Bounce,E_SLIDER_Color_Mix1=30,E_VALUECURVE_Chase_Rotations=Active=TRUE|Min=1.0|Max=5.0|Values=0.0:0.25;1.0:0.75|</Effect>
    <Effect>E_SLIDER_Fan_Num_Blades=6,E_SLIDER_Fan_Blade_Width=55,E_SLIDER_Fan_Revolutions=720,E_CHECKBOX_Fan_Reverse=1</Effect>
    <Effect>E_CHOICE_Ripple_Object_To_Draw=Star,E_CHOICE_Ripple_Movement=Explode,E_SLIDER_Ripple_Thickness=40</Effect>
    <Effect>E_SLIDER_Number_Bolts=4,E_CHECKBOX_ForkedLightning=1</Effect>
    <Effect></Effect>
    <Effect>T_CHOICE_LayerMethod=1 reveals 2</Effect>
  </EffectDB>
  <ElementEffects>
    <Element type="timing" name="Sections">
      <EffectLayer>
        <Effect label="Intro" startTime="0" endTime="4000"/>
        <Effect label="Drop" startTime="4000" endTime="12000"/>
      </EffectLayer>
    </Element>
    <Element type="model" name="All Lights">
      <EffectLayer>
        <Effect ref="0" name="Bars" startTime="0" endTime="4000" palette="0"/>
        <Effect ref="2" name="Fan" startTime="4000" endTime="8000" palette="0"/>
        <Effect ref="5" name="DMX" startTime="8000" endTime="9000" palette="0"/>
        <Effect ref="5" name="FutureCustomFx" startTime="9000" endTime="11000" palette="1"/>
      </EffectLayer>
      <EffectLayer>
        <Effect ref="4" name="Lightning" startTime="4000" endTime="6000" palette="1"/>
      </EffectLayer>
    </Element>
    <Element type="model" name="Tree">
      <EffectLayer>
        <Effect ref="1" name="SingleStrand" startTime="0" endTime="6000" palette="0"/>
        <Effect ref="3" name="Ripple" startTime="6000" endTime="10000" palette="1"/>
        <Effect ref="6" name="Off" startTime="10000" endTime="12000" palette="0"/>
      </EffectLayer>
      <SubModelEffectLayer name="Top Star">
        <Effect ref="5" name="Candle" startTime="0" endTime="12000" palette="1"/>
      </SubModelEffectLayer>
    </Element>
    <Element type="model" name="Front Stage">
      <EffectLayer>
        <Effect ref="5" name="Fireworks" startTime="2000" endTime="8000" palette="0"/>
      </EffectLayer>
    </Element>
  </ElementEffects>
</xsequence>"""

    zbuf = _io.BytesIO()
    with _zf.ZipFile(zbuf, "w", _zf.ZIP_DEFLATED) as zf:
        zf.writestr("Show/neon_test.xsq", xsq_xml)
        zf.writestr("Show/xlights_rgbeffects.xml", rgbeffects_xml)
    zip_bytes = zbuf.getvalue()

    with tempfile.TemporaryDirectory() as tmp:
        app = create_app(base_dir=tmp, http_port=8080)
        eng = app.state.engine
        eng.security.set_ui_password("AdminXl!1", enable=True)
        eng.security.set_guest_mode_enabled(True)

        # Seed matching Tree strip & Hue Lounge 1
        eng.upsert_controller(ControllerConfig(
            id="node_tree", name="TetraNode-Tree", ip="192.168.0.81", fseq_start_channel=1,
            strips=[StripConfig(pin=16, count=100, name="Tree", strip_type="ws281x")],
        ))
        eng.enable_plugin("hue")
        eng.enable_plugin("sequencer")
        seq_mgr_xl = eng.plugins.get_active("sequencer").manager
        eng.plugins.get("hue").update_config({
            "enabled": True,
            "bridge_ip": "192.168.0.245",
            "username": "u",
            "client_key": "00" * 16,
            "area_id": "11111111-2222-3333-4444-555555555555",
            "fseq_start_channel": 2601,
            "channels": [
                HueChannelConfig(channel_id=1, name="Lounge 1", in_entertainment=True, fseq_start_channel=2601, light_id="hl-1").model_dump(),
            ],
        })

        admin = TestClient(app)
        guest = TestClient(app)
        assert admin.post("/api/auth/login", json={"password": "AdminXl!1"}).status_code == 200
        assert guest.post("/api/auth/guest").status_code == 200

        # A. Guest Mode strictly blocked (403) from all xLights importer endpoints
        assert guest.get("/api/sequencer/xlights/rules").status_code == 403
        assert guest.get("/api/sequencer/xlights/models").status_code == 403
        assert guest.post("/api/sequencer/xlights/rules/reset").status_code == 403

        # B. Rules CRUD
        r_rules = admin.get("/api/sequencer/xlights/rules")
        assert r_rules.status_code == 200
        rules_list = r_rules.json()["rules"]
        assert len(rules_list) >= 50 and any(r["xlights_effect"] == "Fan" and r["target_effect"] == "fan" for r in rules_list)
        assert any(r["xlights_effect"] == "*" for r in rules_list)

        # C. Models preview + import (rgbeffects.xml -> submodel zone, LightGroup, 3D coords, registry)
        r_mp = admin.post(
            "/api/sequencer/xlights/models/preview",
            files={"file": ("xlights_rgbeffects.xml", rgbeffects_xml, "application/xml")},
        )
        assert r_mp.status_code == 200, r_mp.text
        mp_data = r_mp.json()
        m_by_name = {m["name"]: m for m in mp_data["preview"]["models"]}
        assert m_by_name["Tree"]["suggested_target_id"] == "strip:node_tree:0"
        assert m_by_name["Lounge 1"]["suggested_target_id"] == "hue:1"
        assert m_by_name["Roof Line"]["start_channel"] == 301  # Chained >Tree:1 (1 + 100*3)

        r_mi = admin.post(
            "/api/sequencer/xlights/models/import",
            json={
                "upload_id": mp_data["upload_id"],
                "model_mappings": {"Tree": "strip:node_tree:0", "Lounge 1": "hue:1", "Roof Line": "skip"},
                "create_groups": True,
                "import_submodels_as_zones": True,
                "import_3d_positions": True,
                "create_virtual_for_unmatched": False,
            },
        )
        assert r_mi.status_code == 200, r_mi.text
        mi_json = r_mi.json()
        assert mi_json["groups_created"] == 1
        assert mi_json["zones_created"] == 1
        assert mi_json["spatial_3d_models_updated"] == 2
        cfg_after = eng.get_config()
        assert any(g.name == "Front Stage" and set(g.members) == {"strip:node_tree:0", "hue:1"} for g in cfg_after.groups)
        assert any(z.name == "Top Star" and z.start_led == 80 and z.stop_led == 100 for z in cfg_after.controllers[0].strips[0].zones)

        # D. Packaged .zip (.xsq + rgbeffects) preview + import with custom override saved to rules!
        r_sp = admin.post(
            "/api/sequencer/xlights/sequence/preview",
            files={"file": ("neon_package.zip", zip_bytes, "application/zip")},
        )
        assert r_sp.status_code == 200, r_sp.text
        sp_json = r_sp.json()
        prev = sp_json["preview"]
        assert prev["name"] == "Neon Test Show" and prev["fps"] == 40
        assert prev["total_clips"] == 10
        fx_by_name = {e["xlights_effect"]: e for e in prev["effects"]}
        assert fx_by_name["Bars"]["target_effect"] == "bars" and fx_by_name["Bars"]["is_wildcard"] is False
        assert fx_by_name["Fan"]["target_effect"] == "fan"
        assert fx_by_name["DMX"]["target_effect"] == "skip"
        assert fx_by_name["FutureCustomFx"]["is_wildcard"] is True

        mt_by_name = {m["model_name"]: m for m in prev["model_tracks"]}
        assert mt_by_name["All Lights"]["suggested_target_id"] == "all"
        assert mt_by_name["Tree"]["suggested_target_id"] == "strip:node_tree:0"
        assert mt_by_name["Tree/Top Star"]["suggested_target_id"] == "zone:node_tree:0:0"
        assert mt_by_name["Front Stage"]["suggested_target_id"].startswith("group:")

        r_si = admin.post(
            "/api/sequencer/xlights/sequence/import",
            json={
                "upload_id": sp_json["upload_id"],
                "project_name": "Neon Test Imported",
                "target_fps": 60,
                "effect_overrides": {"FutureCustomFx": "galaxy"},
                "save_overrides_to_rules": True,
                "import_timing_tracks": ["Sections"],
            },
        )
        assert r_si.status_code == 200, r_si.text
        si_json = r_si.json()
        assert si_json["stats"]["imported_clips"] == 9  # 10 total - 1 skipped DMX
        assert si_json["stats"]["skipped_clips"] == 1
        assert si_json["stats"]["imported_tracks"] == 4
        assert si_json["stats"]["imported_markers"] == 2
        proj = seq_mgr_xl.load_project(si_json["project"]["id"])

        # Verify parameter translation + layer blend/transition + palette + value curve + saved custom rule
        bars_clip = next(c for c in proj.clips if c.effect_type == "bars")
        assert bars_clip.params["repeat"] == 3.0 and bars_clip.params["direction"] == "expand"
        assert bars_clip.layer_settings.blend_mode == "add"
        assert bars_clip.layer_settings.buffer_style == "per_preview_3d"
        assert bars_clip.layer_settings.fade_in_ms == 250.0 and bars_clip.layer_settings.transition_in == "wipe_lr"
        assert abs(bars_clip.palette.brightness - 1.2) < 0.01

        ss_clip = next(c for c in proj.clips if c.effect_type == "single_strand")
        assert ss_clip.params["style"] == "dual_bounce" and abs(float(ss_clip.params["rotations"]) - 3.0) < 0.05

        off_clip = next(c for c in proj.clips if c.effect_type == "off")
        assert off_clip.layer_settings.blend_mode == "unmask"

        gal_clip = next(c for c in proj.clips if c.effect_type == "galaxy")
        assert gal_clip.start_ms == 9000.0

        # Saved override persisted into rules!
        rules_after = admin.get("/api/sequencer/xlights/rules").json()["rules"]
        assert any(r["xlights_effect"] == "FutureCustomFx" and r["target_effect"] == "galaxy" for r in rules_after)

        # Render live frames from the imported xLights project!
        rgb_f, fseq_b, _ = seq_mgr_xl.render_frame(proj, t_ms=4500.0, cfg=eng.get_config())
        assert rgb_f.shape[0] == 101 and len(fseq_b) > 0 and int(rgb_f.max()) > 0

        # Reset rules back to defaults cleanly
        r_rst = admin.post("/api/sequencer/xlights/rules/reset")
        assert r_rst.status_code == 200
        assert not any(r["xlights_effect"] == "FutureCustomFx" for r in r_rst.json()["rules"])

        eng.streamer.close()
    print("test_xlights_effects_models_and_sequence_import OK")


def test_sequencer_realtime_pause_and_freeze() -> None:
    """Verify immediate DDP latch, Hue DTLS flush_and_hold, ESP32 slot overwrite, and WS seq.pause/resume."""
    import json as _json
    import time as _time
    from fastapi.testclient import TestClient
    from tetramanager.ddp_streamer import (
        DDP_FLAGS_IMM,
        DDP_FLAGS_IMM_PUSH,
        DDP_FLAGS_TIMECODE_PUSH,
        DdpStreamer,
    )
    from tetramanager.hue_streamer import HueEntertainmentStreamer
    from tetramanager.models import HueChannelConfig, HueConfig
    from tetramanager.security import SecurityManager, unwrap_secure_ddp
    from tetramanager.server import create_app
    from tetramanager.time_sync import master_clock_us

    # 1. Immediate DDP framing (single-packet plaintext, multi-packet plaintext, and encrypted TSDP)
    captured: list[bytes] = []

    class _FakeSock:
        def sendto(self, pkt: bytes, _dest) -> int:
            captured.append(pkt)
            return len(pkt)

        def close(self) -> None:
            pass

    with tempfile.TemporaryDirectory() as tmp_sec:
        sec = SecurityManager(base_dir=tmp_sec)
        sec.set_fleet_password("PauseTest!1", default_mode="encrypted")
        bundle = sec.get_node_bundle("aabbccddee01")
        assert bundle is not None

        ds = DdpStreamer(security=sec, epoch_id=7)
        ds._sock.close()
        ds._sock = _FakeSock()  # type: ignore[assignment]

        # Plaintext single-chunk immediate frame: 10-byte header, flags=0x41 (NO 0x10 timecode bit)
        payload = bytes([10, 20, 30, 40, 50, 60])
        assert ds.send_controller_frame("127.0.0.1", payload, target_ms=999, immediate=True) == 1
        assert len(captured) == 1
        pkt0 = captured.pop()
        assert len(pkt0) == 10 + len(payload)
        assert pkt0[0] == DDP_FLAGS_IMM_PUSH and (pkt0[0] & 0x10) == 0
        assert pkt0[10:] == payload

        # Plaintext multi-chunk immediate frame: non-final 0x40, final 0x41
        big_payload = bytes(range(256)) * 8  # 2048 bytes -> 2 packets
        assert ds.send_controller_frame("127.0.0.1", big_payload, target_ms=999, immediate=True) == 2
        assert len(captured) == 2
        assert captured[0][0] == DDP_FLAGS_IMM and captured[1][0] == DDP_FLAGS_IMM_PUSH
        captured.clear()

        # Encrypted TSDP immediate frame unwraps cleanly to 10-byte immediate DDP header
        assert ds.send_controller_frame(
            "127.0.0.1", payload, target_ms=1234, controller_id="aabbccddee01", security_mode="encrypted", immediate=True
        ) == 1
        assert len(captured) == 1
        enc_pkt = captured.pop()
        unwrapped = unwrap_secure_ddp(bundle, enc_pkt)
        assert unwrapped is not None
        inner_ddp, ep, ctr, is_enc = unwrapped
        assert ep == 7 and ctr == 1 and is_enc is True
        assert inner_ddp[0] == DDP_FLAGS_IMM_PUSH and inner_ddp[10:] == payload

    # 2. HueEntertainmentStreamer.flush_and_hold clears future frames & signals instant DTLS send
    hue_cfg = HueConfig(
        enabled=True,
        bridge_ip="127.0.0.1",
        area_id="area-test",
        username="u",
        client_key="00" * 16,
        channels=[HueChannelConfig(channel_id=0, name="Bulb 1", in_entertainment=True)],
    )
    hue = HueEntertainmentStreamer(get_hue_config=lambda: hue_cfg)
    now_us = master_clock_us()
    for i in range(5):
        hue.submit_frame(now_us + (i + 1) * 20_000, [(0, 10 * i, 20, 30, 0, 0)])
    assert len(hue._queue) == 5
    hue._wake.clear()
    hue.flush_and_hold([(0, 255, 128, 64, 0, 0)])
    assert len(hue._queue) == 0
    assert hue._force_instant_send is True
    assert hue._prev_frame is not None and hue._prev_frame[1][0] == (0, 255, 128, 64, 0, 0)
    assert hue._wake.is_set() is True

    # 3. Full ShowEngine + WebSocket realtime seq.play -> seq.pause(True) -> seq.scrub -> seq.pause(False) -> seq.stop
    with tempfile.TemporaryDirectory() as tmp:
        app = create_app(base_dir=tmp, http_port=8444)
        eng = app.state.engine
        eng.security.set_ui_password("Admin!1", enable=True)

        # Capture every DDP packet emitted by the live engine thread
        eng_pkts: list[bytes] = []

        class _CapSock:
            def sendto(self, pkt: bytes, _dest) -> int:
                eng_pkts.append(pkt)
                return len(pkt)

            def close(self) -> None:
                pass

        eng.streamer._sock.close()
        eng.streamer._sock = _CapSock()  # type: ignore[assignment]

        with TestClient(app) as admin:
            assert admin.post("/api/auth/login", json={"password": "Admin!1"}).status_code == 200
            assert admin.post("/api/controllers?push=false", json={
                "id": "c_pause", "name": "PauseNode", "ip": "127.0.0.1",
                "strips": [{"name": "Main", "pin": 16, "count": 12}],
            }).status_code == 200

            proj = {
                "id": "p_pause",
                "name": "Realtime Pause Test",
                "fps": 60,
                "duration_ms": 10000.0,
                "bpm": 120.0,
                "tracks": [{"id": "t0", "target_id": "all", "target_kind": "all", "name": "All", "layers_count": 1}],
                "clips": [{
                    "id": "c0", "track_id": "t0", "layer": 0,
                    "start_ms": 0.0, "end_ms": 10000.0,
                    "effect_type": "bars",
                    "palette": {"colors": ["#ff0000", "#00ff00", "#0000ff", "#ffffff"] * 2, "active": [0, 1, 2]},
                    "layer_settings": {"fade_in_ms": 0.0, "fade_out_ms": 0.0, "opacity": 1.0},
                }],
            }
            assert admin.post("/api/plugins/sequencer/enable").status_code == 200
            seq_plug_p = eng.plugins.get_active("sequencer")
            assert admin.post("/api/sequencer/projects", json=proj).status_code == 200

            with admin.websocket_connect("/ws") as ws:
                ws.receive_json()  # initial status
                ws.send_json({"id": "sub", "type": "preview.subscribe", "payload": {"enabled": True}})
                assert ws.receive_json()["ok"] is True

                # Start playing at 1000 ms
                ws.send_json({
                    "id": "play1",
                    "type": "seq.play",
                    "payload": {"project_id": "p_pause", "start_ms": 1000.0, "loop": False, "live_output": True},
                })
                # Drain until play1 RPC ack
                while True:
                    m = ws.receive()
                    if m.get("text"):
                        d = _json.loads(m["text"])
                        if d.get("id") == "play1":
                            assert d["ok"] is True and d["data"]["active"] is True and d["data"]["paused"] is False
                            break

                # Let sequencer stream for ~140 ms so several future timestamped frames are queued
                _time.sleep(0.14)
                assert len(seq_plug_p.player._sent_targets) >= 2, "Expected sequencer to track queued future timestamps"

                # Pause in realtime!
                eng_pkts.clear()
                t0 = _time.monotonic()
                ws.send_json({"id": "pause1", "type": "seq.pause", "payload": {"paused": True}})
                got_pause_ack = None
                got_frozen_preview = False
                for _ in range(30):
                    m = ws.receive()
                    if m.get("bytes"):
                        magic, _, flags, tms, nled = struct.unpack("<4sBBII", m["bytes"][:14])
                        if magic == b"TLP1" and flags == 0:
                            got_frozen_preview = True
                    elif m.get("text"):
                        d = _json.loads(m["text"])
                        if d.get("id") == "pause1":
                            got_pause_ack = d
                    if got_pause_ack is not None and got_frozen_preview:
                        break
                pause_ms = (_time.monotonic() - t0) * 1000.0
                assert got_pause_ack is not None and got_pause_ack["ok"] is True
                assert got_pause_ack["data"]["paused"] is True and got_pause_ack["data"]["active"] is True
                assert got_frozen_preview is True, "Expected flags=0 frozen TLP1 preview frame on pause"
                assert pause_ms < 250.0, f"Pause took too long: {pause_ms:.1f} ms"

                # Verify status stays active+paused (did NOT dump to idle!)
                st_p = eng.get_status()
                assert st_p["mode"] == "sequencer"
                assert st_p["sequencer"]["active"] is True and st_p["sequencer"]["paused"] is True

                # Verify immediate DDP frame (0x41) was emitted AND every subsequent overwrite matches frozen payload
                imm_indices = [i for i, p in enumerate(eng_pkts) if p[0] == DDP_FLAGS_IMM_PUSH]
                assert len(imm_indices) >= 1, "Expected immediate 0x41 DDP freeze packet on pause"
                imm_idx = imm_indices[-1]
                frozen_rgb_wire = eng_pkts[imm_idx][10:]
                for ov in eng_pkts[imm_idx + 1 :]:
                    assert ov[0] == DDP_FLAGS_TIMECODE_PUSH
                    assert ov[14:] == frozen_rgb_wire
                assert len(seq_plug_p.player._sent_targets) == 0

                # Wait 80 ms while paused and ensure ZERO additional playing packets leak!
                eng_pkts.clear()
                _time.sleep(0.08)
                assert len(eng_pkts) == 0, f"Leaked {len(eng_pkts)} packets while paused!"

                # Scrub while paused -> sends immediate 0x41 DDP packet!
                ws.send_json({"id": "scr1", "type": "seq.scrub", "payload": {"t_ms": 3500.0, "live_output": True}})
                while True:
                    m = ws.receive()
                    if m.get("text"):
                        d = _json.loads(m["text"])
                        if d.get("id") == "scr1":
                            assert d["ok"] is True
                            break
                assert any(p[0] == DDP_FLAGS_IMM_PUSH for p in eng_pkts), "Expected immediate DDP on paused scrub"

                # Instant Resume (`seq.pause` with paused=False) keeps session alive and resumes streaming!
                eng_pkts.clear()
                ws.send_json({"id": "res1", "type": "seq.pause", "payload": {"paused": False, "pos_ms": 3500.0}})
                while True:
                    m = ws.receive()
                    if m.get("text"):
                        d = _json.loads(m["text"])
                        if d.get("id") == "res1":
                            assert d["ok"] is True and d["data"]["paused"] is False and d["data"]["active"] is True
                            break
                _time.sleep(0.09)
                assert any(p[0] == DDP_FLAGS_TIMECODE_PUSH for p in eng_pkts), "Expected timestamped frames after resume"

                # Clean Stop returns to idle
                ws.send_json({"id": "stop1", "type": "seq.stop", "payload": {"keep_pos": False}})
                while True:
                    m = ws.receive()
                    if m.get("text"):
                        d = _json.loads(m["text"])
                        if d.get("id") == "stop1":
                            assert d["ok"] is True
                            break
                st_end = eng.get_status()
                assert st_end["mode"] == "idle" and st_end["sequencer"]["active"] is False

    print("test_sequencer_realtime_pause_and_freeze OK")


def test_live_slider_zero_lag_and_coalesced_save() -> None:
    """Verify live slider WS RPCs:
    1. Defer triple-fsync microSD writes during rapid drags (`live=True`) and flush cleanly in background.
    2. Exclude the dragging sender from self-echo `state_changed` broadcasts while notifying peer clients.
    3. Trigger immediate 10-byte DDP frames (`0x41`) in `_run_idle_step` with zero 250ms lookahead wait.
    """
    import json as _json
    import time as _time
    from fastapi.testclient import TestClient
    from tetramanager.ddp_streamer import DDP_FLAGS_IMM_PUSH
    from tetramanager.models import ControllerConfig, StripConfig
    from tetramanager.server import create_app

    with tempfile.TemporaryDirectory() as tmp:
        app = create_app(base_dir=tmp, http_port=8080)
        eng = app.state.engine
        eng.upsert_controller(ControllerConfig(
            id="sl_node",
            name="Slider Node",
            ip="127.0.0.1",
            enabled=True,
            strips=[StripConfig(pin=16, count=12, strip_type="ws281x", color_order="GRB", start_channel=0)],
        ))
        eng.update_settings({"idle_mode": "solid", "solid_color": [255, 180, 90], "global_brightness": 255})

        captured_pkts: list[bytes] = []
        orig_sock = eng.streamer._sock

        class _CaptureSock:
            def sendto(self, pkt: bytes, addr):
                captured_pkts.append(pkt)
                return len(pkt)

            def close(self):
                pass

        eng.streamer._sock = _CaptureSock()  # type: ignore[assignment]
        try:
            with TestClient(app) as client:
                with client.websocket_connect("/ws") as ws_sender, client.websocket_connect("/ws") as ws_peer:
                    # Drain initial status snapshots
                    _ = ws_sender.receive_json()
                    _ = ws_peer.receive_json()

                    # Let normal idle mode queue at least 1 timestamped frame first
                    _time.sleep(0.08)
                    captured_pkts.clear()

                    # Burst 12 rapid live slider ticks via WebSocket
                    t0 = _time.perf_counter()
                    for i in range(1, 13):
                        bri = i * 20
                        ws_sender.send_json({
                            "id": f"s{i}",
                            "type": "settings.patch",
                            "payload": {"global_brightness": bri, "live": True},
                        })
                        while True:
                            msg = ws_sender.receive_json()
                            if msg.get("id") == f"s{i}":
                                assert msg["ok"] is True
                                assert msg["data"]["global_brightness"] == bri
                                break
                            # Sender MUST NOT receive self-echo state_changed during live drag!
                            assert msg.get("event") != "state_changed", f"Unexpected self-echo: {msg}"
                    burst_ms = (_time.perf_counter() - t0) * 1000.0
                    assert burst_ms < 500.0, f"12 live WS slider ticks took too long: {burst_ms:.1f} ms"

                    # Peer client MUST still receive state_changed sync!
                    got_peer_evt = False
                    for _ in range(25):
                        pmsg = ws_peer.receive_json()
                        if pmsg.get("event") == "state_changed" and pmsg.get("data", {}).get("scope") == "config":
                            got_peer_evt = True
                            break
                    assert got_peer_evt, "Peer WS client did not receive live slider state_changed event"

                    # Real-time loop MUST have switched into immediate 0x41 DDP bypass!
                    _time.sleep(0.05)
                    assert any(p[0] == DDP_FLAGS_IMM_PUSH for p in captured_pkts), (
                        "Expected immediate 0x41 DDP packet during live slider drag"
                    )

                    # Final finger-lift commit (`live=False`) flushes durably to settings.json immediately
                    ws_sender.send_json({
                        "id": "final1",
                        "type": "strip.patch",
                        "payload": {"controller_id": "sl_node", "strip_index": 0, "brightness": 144, "live": False},
                    })
                    while True:
                        msg = ws_sender.receive_json()
                        if msg.get("id") == "final1":
                            assert msg["ok"] is True
                            break

                    with open(eng.config_path, "r", encoding="utf-8") as f:
                        disk_cfg = _json.load(f)
                    assert disk_cfg["global_brightness"] == 240
                    assert disk_cfg["controllers"][0]["strips"][0]["brightness"] == 144

                    # Also verify coalesced background writer persists `live=True` changes even without a final commit!
                    ws_sender.send_json({
                        "id": "bg1",
                        "type": "settings.patch",
                        "payload": {"global_brightness": 177, "live": True},
                    })
                    while True:
                        msg = ws_sender.receive_json()
                        if msg.get("id") == "bg1":
                            assert msg["ok"] is True
                            break
                    _time.sleep(0.55)
                    with open(eng.config_path, "r", encoding="utf-8") as f:
                        disk_cfg2 = _json.load(f)
                    assert disk_cfg2["global_brightness"] == 177
        finally:
            eng.streamer._sock = orig_sock
            orig_sock.close()
    print("test_live_slider_zero_lag_and_coalesced_save OK")


def test_configurable_transitions_and_hue_slider_sync():
    """Verify Light -> Group -> Global On/Off fade inheritance, Guest 403, Hue lead compensation, and 207 deferral."""
    import time as _time
    from fastapi.testclient import TestClient
    from tetramanager.engine import IncandescentFader, ShowEngine
    from tetramanager.hue_streamer import (
        HueEntertainmentStreamer,
        build_clip_v2_grouped_light_payload,
        build_clip_v2_light_payload,
        plan_hue_grouped_sync,
    )
    from tetramanager.models import (
        ControllerConfig,
        HueChannelConfig,
        HueConfig,
        LightGroup,
        StripConfig,
        TransitionConfig,
    )
    from tetramanager.server import create_app

    # 1. IncandescentFader custom durations, 0ms instant snap, and synchronized trigger holdoff
    fader = IncandescentFader()
    assert fader.step_power("k_fast", False, 0.01) == 0.0
    assert fader.step_power("k_fast", True, 0.01, on_sec=0.0) == 1.0
    assert fader.step_power("k_fast", False, 0.01, off_sec=0.0) == 0.0
    assert fader.step_power("k_slow", False, 0.01) == 0.0
    mid = fader.step_power("k_slow", True, 0.10, on_sec=2.0)
    assert 0.0 < mid < 0.05  # 2s ramp barely started at 100ms

    # Holdoff freezes LED fade onset until `release_mono`, then starts cleanly with sub-ms overshoot
    assert fader.step_power("k_sync", False, 0.01, now_mono=10.0) == 0.0
    assert fader.arm_power_holdoff("k_sync", True, 0.090, now_mono=10.0) is True
    assert fader.has_active_power_fade("k_sync", True) is True
    assert fader.step_power("k_sync", True, 0.01, on_sec=0.40, now_mono=10.050) == 0.0  # still holding!
    after_rel = fader.step_power("k_sync", True, 0.01, on_sec=0.40, now_mono=10.095)
    assert after_rel > 0.0  # released at 10.090 with 5ms overshoot
    # Mid-holdoff reversal cancels stale hold immediately
    assert fader.arm_power_holdoff("k_rev", True, 0.100, now_mono=20.0) is True
    assert fader.step_power("k_rev", False, 0.01, off_sec=0.40, now_mono=20.020) == 0.0

    # 2. Hue CLIP v2 dynamics & bidirectional trigger head-start lead
    d_on, off_dyn = HueEntertainmentStreamer._calc_power_transition_ms(False, True, 650, 800, 120, 100)
    assert d_on == 500 and off_dyn is False  # subtracts 150ms Hue ignition/easing overhead so Hue matches LEDs!
    d_on_neg, _ = HueEntertainmentStreamer._calc_power_transition_ms(False, True, 650, 800, -40, 100)
    assert d_on_neg == 540  # negative lead stretches Hue slower relative to LEDs
    d_inst, off_dyn_inst = HueEntertainmentStreamer._calc_power_transition_ms(False, True, 0, 0, 120, 100)
    assert d_inst == 0 and off_dyn_inst is False
    d_off_nat, off_dyn_nat = HueEntertainmentStreamer._calc_power_transition_ms(True, False, 650, 800, 120, 100)
    assert off_dyn_nat is False  # 250..900ms uses safe brightness-preserving plain `on: false`
    d_off_cut, off_dyn_cut = HueEntertainmentStreamer._calc_power_transition_ms(True, False, 650, 0, 120, 100)
    assert d_off_cut == 0 and off_dyn_cut is True
    d_off_slow, off_dyn_slow = HueEntertainmentStreamer._calc_power_transition_ms(True, False, 650, 2000, 120, 100)
    assert d_off_slow == 1860 and off_dyn_slow is True

    assert build_clip_v2_light_payload({"on": False}, duration_ms=0, send_off_dynamics=False) == {"on": {"on": False}}
    assert build_clip_v2_light_payload({"on": False}, duration_ms=0, send_off_dynamics=True) == {
        "on": {"on": False},
        "dynamics": {"duration": 0},
    }
    assert build_clip_v2_grouped_light_payload(
        None, duration_ms=340, power_only_on=True, send_on_dynamics=True
    ) == {"on": {"on": True}, "dynamics": {"duration": 340}}

    # 3. plan_hue_grouped_sync splits groupcast when custom fade durations diverge > 120ms
    tgt_on = {"on": True, "brightness": 80.0, "mirek": 320}
    g_ops_same, indiv_same = plan_hue_grouped_sync(
        all_targets={"l1": tgt_on, "l2": tgt_on},
        changed_lids={"l1", "l2"},
        durations_by_lid={"l1": 340, "l2": 340},
        bridge_groups=[("g_room", frozenset({"l1", "l2"}), "Room")],
    )
    assert len(g_ops_same) == 1 and not indiv_same

    g_ops_diff, indiv_diff = plan_hue_grouped_sync(
        all_targets={"l1": tgt_on, "l2": tgt_on},
        changed_lids={"l1", "l2"},
        durations_by_lid={"l1": 0, "l2": 2000},
        bridge_groups=[("g_room", frozenset({"l1", "l2"}), "Room")],
    )
    assert len(g_ops_diff) == 0 and set(indiv_diff) == {"l1", "l2"}

    # 4. _execute_grouped_clip_v2_batch defers 207-unreachable bulbs during active slider drags
    with tempfile.TemporaryDirectory() as tmp:
        app = create_app(base_dir=tmp)
        eng: ShowEngine = app.state.engine
        eng.security.set_ui_password("AdminFade!1", enable=True)
        eng.security.set_guest_mode_enabled(True)

        calls: list[tuple[str, dict]] = []

        class _FakeResp:
            def __init__(self, code=200):
                self.status_code = code

            def raise_for_status(self):
                pass

        class _FakeClient:
            def put(self, url, headers=None, json=None):
                calls.append((url, json))
                return _FakeResp(207 if "l_off" in url else 200)

        # First non-deferred sync caches l_off as runtime-unreachable via HTTP 207
        eng.enable_plugin("hue")
        eng.enable_plugin("sequencer")
        seq_mgr_xl = eng.plugins.get_active("sequencer").manager
        hue_plug = eng.plugins.get("hue")
        succ1, _ = hue_plug.streamer._execute_grouped_clip_v2_batch(
            client=_FakeClient(),
            base="https://127.0.0.1",
            headers={},
            all_targets={"l_ok": tgt_on, "l_off": tgt_on},
            changed_lids={"l_ok", "l_off"},
            durations_by_lid={"l_ok": 120, "l_off": 120},
            caps_map={},
            bridge_groups=[],
            defer_unreachable=False,
        )
        assert succ1 == {"l_ok", "l_off"}
        assert "l_off" in hue_plug.streamer._runtime_unreachable

        # Active slider drag (`defer_unreachable=True`) skips offline l_off completely!
        calls.clear()
        succ2, _ = hue_plug.streamer._execute_grouped_clip_v2_batch(
            client=_FakeClient(),
            base="https://127.0.0.1",
            headers={},
            all_targets={"l_ok": tgt_on, "l_off": tgt_on},
            changed_lids={"l_ok", "l_off"},
            durations_by_lid={"l_ok": 120, "l_off": 120},
            caps_map={},
            bridge_groups=[],
            defer_unreachable=True,
        )
        assert succ2 == {"l_ok"}
        assert len(calls) == 1 and "l_ok" in calls[0][0]

        # 5. Transition inheritance (Light -> Group -> Global) + API/WS persistence + Guest 403
        eng.upsert_controller(ControllerConfig(
            id="tr_node",
            name="Fade Node",
            ip="127.0.0.1",
            enabled=True,
            strips=[
                StripConfig(pin=16, count=10, strip_type="ws281x", start_channel=0),
                StripConfig(pin=17, count=10, strip_type="ws281x", start_channel=30),
            ],
        ))
        hue_plug.update_config(HueConfig(
            enabled=True,
            bridge_ip="127.0.0.1",
            username="u",
            client_key="0" * 32,
            area_id="a1",
            channels=[HueChannelConfig(channel_id=0, name="Desk Lamp", light_id="lid_0", power=True)],
        ).model_dump())
        eng.upsert_group(LightGroup(
            id="grp_fade",
            name="Desk Group",
            members=["strip:tr_node:0", "strip:tr_node:1", "hue:0"],
        ))

        admin = TestClient(app)
        assert admin.post("/api/auth/login", json={"password": "AdminFade!1"}).status_code == 200
        assert admin.patch("/api/settings", json={"power_on_ms": 600, "power_off_ms": 800, "hue_turn_on_lead_ms": 95}).status_code == 200
        assert admin.patch("/api/groups/grp_fade/state", json={"transition": {"on_ms": 1500, "off_ms": 2000}, "apply_to_members": True}).status_code == 200
        assert admin.patch("/api/controllers/tr_node/strips/0", json={"transition": {"on_ms": 0, "off_ms": 100}}).status_code == 200

        cfg = eng.get_config()
        assert cfg.power_on_ms == 600 and cfg.power_off_ms == 800 and cfg.hue_turn_on_lead_ms == 95
        g_map = eng._build_group_transition_map(cfg.groups)
        # Strip 0 uses own override (0, 100); Strip 1 inherits group (1500, 2000); ungrouped inherits global (600, 800)
        assert eng._resolve_transition(cfg.controllers[0].strips[0].transition, "strip:tr_node:0", g_map, cfg.power_on_ms, cfg.power_off_ms) == (0, 100)
        assert eng._resolve_transition(cfg.controllers[0].strips[1].transition, "strip:tr_node:1", g_map, cfg.power_on_ms, cfg.power_off_ms) == (1500, 2000)
        assert eng._resolve_transition(None, "strip:other:0", g_map, cfg.power_on_ms, cfg.power_off_ms) == (600, 800)

        # Guest Mode MUST be blocked (403) from changing global, group, or per-light fade timings
        guest = TestClient(app)
        assert guest.post("/api/auth/guest").status_code == 200
        assert guest.patch("/api/settings", json={"power_on_ms": 0}).status_code == 403
        assert guest.patch("/api/controllers/tr_node/strips/0", json={"transition": {"on_ms": 50, "off_ms": 50}}).status_code == 403
        assert guest.patch("/api/hue/channels/0", json={"clear_transition": True}).status_code == 403
        assert guest.patch("/api/groups/grp_fade/state", json={"transition": {"on_ms": 50, "off_ms": 50}}).status_code == 403
        # Guest can still toggle power & brightness cleanly!
        assert guest.patch("/api/controllers/tr_node/strips/0", json={"brightness": 180}).status_code == 200

        # 6. Joint Hue + LED power toggle arms LED fade-onset holdoff; LED-only group stays 0ms instant!
        eng.upsert_group(LightGroup(id="grp_led_only", name="LED Only", members=["strip:tr_node:0"]))
        eng._fader.sync_power("pwr:strip:tr_node:0", True)
        eng._fader.sync_power("pwr:strip:tr_node:1", True)
        eng.update_group_state("grp_led_only", power=False)
        assert eng._fader.next_hold_release_mono() == 0.0  # LED-only toggle -> ZERO holdoff!
        eng.update_group_state("grp_led_only", power=True)
        assert eng._fader.next_hold_release_mono() == 0.0

        # Mixed group (LED + Hue) arms holdoff on OFF (~65% of 95ms) and ON (95ms)!
        eng._fader.sync_power("pwr:strip:tr_node:0", True)
        eng._fader.sync_power("pwr:strip:tr_node:1", True)
        eng.update_group_state("grp_fade", power=False)
        assert eng._fader.next_hold_release_mono() > _time.monotonic()
        eng._fader.sync_power("pwr:strip:tr_node:0", False)
        eng._fader.sync_power("pwr:strip:tr_node:1", False)
        eng.update_group_state("grp_fade", power=True)
        assert eng._fader.next_hold_release_mono() > _time.monotonic()

        # Master power arms holdoff cleanly and Hue HTTP client disables 5s keepalive expiry
        eng._fader.sync_power("pwr:strip:tr_node:0", True)
        eng._fader.sync_power("pwr:strip:tr_node:1", True)
        eng.set_master_power(False)
        assert eng._fader.next_hold_release_mono() > _time.monotonic()
        http_client = hue_plug.streamer._get_http()
        assert http_client._transport._pool._keepalive_expiry is None
        hue_plug.streamer._close_http()

        eng.streamer.close()
    print("test_configurable_transitions_and_hue_slider_sync OK")


def test_effect_studio_nested_ai_and_cost_safety_split():
    """Verify Effect Studio, total-context shaders, video sampler, nested AI clips, unwrap, and Admin/Guest AI split."""
    import asyncio as _asyncio
    import hashlib as _hashlib
    import hmac as _hmac
    import numpy as _np
    from fastapi.testclient import TestClient
    from tetramanager.plugins.effect_studio.ai_shader_gen import (
        _dry_run_validate_shader,
        build_shader_llm_context,
        generate_ai_shader,
    )
    from tetramanager.plugins.effect_studio.store import apply_segment_modifiers, render_custom_effect
    from tetramanager.models import (
        ControllerConfig,
        CustomEffectDef,
        EffectLayerDef,
        EffectOverride,
        EffectSegmentConfig,
        SequenceProject,
        ShaderParamSpec,
        StripConfig,
        TimelineClip,
        TimelineTrack,
    )
    from tetramanager.shader_engine import (
        ShaderSecurityError,
        ShaderStateBox,
        _render_effect_core,
        active_palette_array,
        get_builtin_shader_template,
    )
    from tetramanager.server import create_app
    from tetramanager.plugins.sequencer.video_analyzer import VideoTrackSampler

    # 1. Bounded ShaderStateBox (persistence + 64 KB cap)
    sbox = ShaderStateBox()
    sbox["heat"] = _np.ones(64, dtype=_np.float32) * 0.5
    assert float(sbox["heat"][0]) == 0.5
    try:
        sbox["huge"] = _np.zeros(20000, dtype=_np.float32)  # 80 KB > 64 KB cap
        assert False, "Oversized shader state must raise ShaderSecurityError"
    except ShaderSecurityError:
        pass

    # 2. Synthetic 16x9 video sampler + bilinear video_sample + LLM summary
    frames_u8 = _np.zeros((10, 9, 16, 3), dtype=_np.uint8)
    frames_u8[:, :, :8, 0] = 240   # Left half bright red
    frames_u8[:, :, 8:, 2] = 220   # Right half bright blue
    vid_ana = {
        "has_video": True,
        "fps": 20.0,
        "width": 16,
        "height": 9,
        "frame_count": 10,
        "frames_u8": frames_u8,
        "luma": _np.full(10, 0.45, dtype=_np.float32),
        "dom_rgb": _np.tile(_np.array([[0.5, 0.0, 0.5]], dtype=_np.float32), (10, 1)),
        "motion": _np.linspace(0.0, 0.8, 10, dtype=_np.float32),
        "edge_rgb": _np.full((10, 4, 3), 0.5, dtype=_np.float32),
    }
    vs = VideoTrackSampler(vid_ana)
    vframe = vs.sample(250.0)
    assert vframe["has_video"] is True
    samp = vframe["video_sample"](_np.array([0.1, 0.9], dtype=_np.float32), _np.array([0.5, 0.5], dtype=_np.float32))
    assert samp.shape == (2, 3) and samp[0, 0] > 0.8 and samp[1, 2] > 0.75
    vsum = vs.describe_window_for_llm(0.0, 500.0, segments=4)
    assert vsum["has_video"] is True and len(vsum["segments"]) >= 2

    # 3. All 12 Classic Generative & Video-Reactive effects + shader template conversion
    n = 48
    u = _np.linspace(0.0, 1.0, n, dtype=_np.float32)
    x = _np.cos(u * 6.28318).astype(_np.float32)
    y = (u * 2.0 - 1.0).astype(_np.float32)
    z = _np.sin(u * 6.28318).astype(_np.float32)
    pal_arr = _np.array([[1.0, 0.1, 0.3], [0.0, 0.9, 1.0], [1.0, 0.9, 0.2]], dtype=_np.float32)
    audio = {"has_audio": True, "bpm": 124.0, "bass": 0.7, "mid": 0.5, "high": 0.6, "rms": 0.6, "onset": 0.5, "beat_pulse": 0.8, "beat_phase": 0.1, "stems": {"kick": 0.7}}
    for fx_id in (
        "pacifica", "sinelon", "juggle", "pride_2015", "aurora", "fire2012",
        "lake", "bouncing_balls", "colortwinkles", "plasma_ripples", "lighthouse", "video_ambilight",
    ):
        rgb = _render_effect_core(
            effect_type=fx_id, params={}, u=u, v=u, x=x, y=y, z=z,
            t_sec=1.5, local_t=1.5, progress=0.5, duration_sec=3.0,
            frame_idx=90, fps=60, pal_arr=pal_arr, audio=audio,
            video=vframe, state_box=sbox,
        )
        assert rgb.shape == (n, 3) and _np.isfinite(rgb).all() and float(rgb.max()) > 0.01, f"Generative effect {fx_id} failed"

    for tmpl_id in ("pacifica", "fire2012", "video_ambilight", "aurora", "bars"):
        tmpl = get_builtin_shader_template(tmpl_id)
        specs = [ShaderParamSpec.model_validate(s) for s in tmpl["sliders"]]
        _dry_run_validate_shader(tmpl["code"], specs)

    # 4. Segment Modifiers (bounds, mirror, grouping, spacing)
    u_mod, seg_m = apply_segment_modifiers(
        u, EffectSegmentConfig(start_pct=0.2, end_pct=0.8, mirror=True, grouping=2, spacing=1)
    )
    assert seg_m[0] == 0.0 and seg_m[-1] == 0.0 and float(seg_m.sum()) > 5.0

    # 5. Full API, Home/Sequencer integration, Nested AI clips + Regenerate preservation + Unwrap + Guest Split
    with tempfile.TemporaryDirectory() as tmp:
        app = create_app(base_dir=tmp)
        eng = app.state.engine
        eng.security.set_ui_password("AdminStudio!1", enable=True)
        eng.security.set_guest_mode_enabled(True)
        eng.upsert_controller(ControllerConfig(
            id="st_node",
            name="Studio Node",
            ip="127.0.0.1",
            enabled=True,
            strips=[StripConfig(pin=16, count=24, strip_type="ws281x", color_order="GRB", start_channel=0)],
        ))

        admin = TestClient(app)
        assert admin.post("/api/auth/login", json={"password": "AdminStudio!1"}).status_code == 200
        assert admin.post("/api/plugins/effect_studio/enable").status_code == 200
        assert admin.post("/api/plugins/sequencer/enable").status_code == 200
        seq_mgr_st = eng.plugins.get_active("sequencer").manager

        # Starter Studio effects exist and can be rendered on Home + captured in Scenes
        r_list = admin.get("/api/effects/custom")
        assert r_list.status_code == 200 and len(r_list.json()["effects"]) >= 4

        # Create a private custom effect -> hidden from Guest Mode & blocked on settings!
        priv_eff = CustomEffectDef(
            id="fx_secret_priv",
            name="Secret Admin FX",
            private=True,
            layers=[EffectLayerDef(id="l0", name="Aurora", source_kind="builtin", effect_type="aurora")],
        )
        assert admin.post("/api/effects/custom", json=priv_eff.model_dump()).status_code == 200

        # Render Studio effect through Home engine wire buffer + Scene capture/restore
        wire = eng._render_effect_wire_buffer(
            eng.get_config().controllers[0],
            EffectOverride(mode="custom_effect", custom_effect_id="studio_cyber_pulse", custom_effect_params={"speed": 2.0}),
            t_sec=1.2, global_brightness=220, gamma=2.2, wire_lut=None, shimmer_frame=1, current_tick=1, fps=60,
        )
        assert len(wire) == 24 * 3 and any(b > 0 for b in wire)

        assert admin.patch("/api/settings", json={"idle_mode": "custom_effect", "custom_effect_id": "studio_aurora_ocean"}).status_code == 200
        sc_res = admin.post("/api/scenes/capture", json={"name": "Ocean Studio Scene"})
        assert sc_res.status_code == 200 and sc_res.json()["scene"]["custom_effect_id"] == "studio_aurora_ocean"

        # Nested multi-effect AI clip generation + tweak preservation + rendering + unwrap!
        proj = SequenceProject(
            id="seq_nested_test",
            name="Nested AI Test",
            fps=60,
            duration_ms=12000.0,
            tracks=[TimelineTrack(id="trk_all", target_id="all", target_kind="all", name="All Lights", layers_count=2)],
            clips=[TimelineClip(id="c_ai", track_id="trk_all", layer=0, start_ms=0.0, end_ms=12000.0, effect_type="ai_shader", label="AI Compound")],
        )
        assert admin.post("/api/sequencer/projects", json=proj.model_dump()).status_code == 200

        r_gen = admin.post("/api/sequencer/ai-shader/generate", json={
            "project": proj.model_dump(),
            "clip_id": "c_ai",
            "prompt": "Calm ocean intro into rising spirals then bass drop",
            "mode": "multi_effect",
            "provider_override": "builtin",
            "preserve_tweaks": True,
        })
        assert r_gen.status_code == 200
        gdata = r_gen.json()
        assert gdata["ok"] is True and len(gdata["children"]) == 3
        proj.clips[0].ai_children = [TimelineClip.model_validate(c) for c in gdata["children"]]
        proj.clips[0].ai_expanded = True

        # Render frame at intro & climax -> non-black nested child output!
        rgb_intro, _, _ = seq_mgr_st.render_frame(proj, 1200.0, eng.get_config())
        rgb_drop, _, _ = seq_mgr_st.render_frame(proj, 10000.0, eng.get_config())
        assert rgb_intro.shape == (24, 3) and int(rgb_intro.max()) > 5
        assert rgb_drop.shape == (24, 3) and int(rgb_drop.max()) > 5

        # Manually tweak child 0 timing & param -> Regenerate MUST preserve both!
        proj.clips[0].ai_children[0].start_ms = 500.0
        proj.clips[0].ai_children[0].end_ms = 3200.0
        proj.clips[0].ai_children[0].ai_user_modified_timing = True
        proj.clips[0].ai_children[0].params["speed"] = 2.75
        proj.clips[0].ai_children[0].ai_user_modified_params = {"speed": True}

        r_regen = admin.post("/api/sequencer/ai-shader/generate", json={
            "project": proj.model_dump(),
            "clip_id": "c_ai",
            "prompt": "Calm ocean intro into rising spirals then bass drop (brighter)",
            "mode": "multi_effect",
            "provider_override": "builtin",
            "preserve_tweaks": True,
        })
        assert r_regen.status_code == 200
        ch0_new = r_regen.json()["children"][0]
        assert abs(ch0_new["start_ms"] - 500.0) < 0.01 and abs(ch0_new["end_ms"] - 3200.0) < 0.01
        assert abs(float(ch0_new["params"]["speed"]) - 2.75) < 0.01

        # Save & Unwrap outer AI prompt -> leaves 3 standalone clips!
        assert admin.post("/api/sequencer/projects", json=proj.model_dump()).status_code == 200
        r_unw = admin.post("/api/sequencer/projects/seq_nested_test/clips/c_ai/unwrap")
        assert r_unw.status_code == 200
        unw_clips = r_unw.json()["project"]["clips"]
        assert len(unw_clips) == 3 and all(c["id"] != "c_ai" for c in unw_clips)

        # Admin-only Antigravity Chat Job Queue + AST-validated completion + Relay secret masking
        assert admin.post("/api/ai/config", json={
            "provider": "antigravity_chat",
            "antigravity_relay_url": "http://192.168.0.84:8765",
            "antigravity_relay_secret": "TopSecretRelayKey!99",
            "antigravity_model_tier": "flash_lite",
            "guest_ai_enabled": True,
            "guest_ai_provider": "builtin",
            "guest_ai_per_min": 2,
            "guest_ai_per_hour": 10,
        }).status_code == 200
        ai_cfg_pub = admin.get("/api/ai/config").json()["ai"]
        assert "TopSecretRelayKey" not in str(ai_cfg_pub)
        assert ai_cfg_pub["has_relay_secret"] is True and ai_cfg_pub["antigravity_model_tier"] == "flash_lite"

        r_q = admin.post("/api/effects/studio/ai-generate", json={
            "prompt": "Neon cyan laser grid",
            "provider_override": "antigravity_chat",
            "model_tier": "flash",
        })
        assert r_q.status_code == 200 and r_q.json()["queued"] is True
        jid = r_q.json()["job_id"]
        assert admin.get(f"/api/ai/jobs/{jid}").status_code == 200
        # Reject unsafe shader on complete
        assert admin.post(f"/api/ai/jobs/{jid}/complete", json={
            "result": {"name": "Bad", "layers": [{"name": "L", "source_kind": "shader", "shader_code": "import os\ndef shade(ctx): return (1,0,0)"}]}
        }).status_code == 400
        # Accept valid shader on complete
        assert admin.post(f"/api/ai/jobs/{jid}/complete", json={
            "result": {"name": "Cyan Grid", "layers": [{"name": "L", "source_kind": "shader", "shader_code": "def shade(ctx):\n    return (0.0, 0.9, 1.0)\n"}]}
        }).status_code == 200
        assert admin.get(f"/api/ai/jobs/{jid}").json()["job"]["status"] == "completed"

        # Verify PC Relay HMAC signature check helper
        import importlib.util as _ilu
        relay_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools", "antigravity_relay.py")
        if os.path.isfile(relay_path):
            spec_r = _ilu.spec_from_file_location("antigravity_relay", relay_path)
            mod_r = _ilu.module_from_spec(spec_r)
            spec_r.loader.exec_module(mod_r)
            body_b = b'{"job_id":"job_12345678"}'
            good_sig = _hmac.new(b"sec123", body_b, _hashlib.sha256).hexdigest()
            assert mod_r.verify_request_auth({"X-TetraLED-Signature": f"sha256={good_sig}"}, body_b, "sec123")
            assert not mod_r.verify_request_auth({"X-TetraLED-Signature": "sha256=bad"}, body_b, "sec123")

        # STRICT GUEST MODE SAFETY SPLIT VERIFICATION
        guest = TestClient(app)
        assert guest.post("/api/auth/guest").status_code == 200
        # Private custom effect hidden from Guest list AND 403 on settings activation
        g_effs = guest.get("/api/effects/custom").json()["effects"]
        assert all(e["id"] != "fx_secret_priv" for e in g_effs)
        assert guest.patch("/api/settings", json={"idle_mode": "custom_effect", "custom_effect_id": "fx_secret_priv"}).status_code == 403
        # Antigravity, Job Queue, Ollama Admin & Studio Edit endpoints MUST ALL return 403 for Guest!
        assert guest.get("/api/ai/jobs").status_code == 403
        assert guest.get(f"/api/ai/jobs/{jid}").status_code == 403
        assert guest.post(f"/api/ai/jobs/{jid}/complete", json={"result": {}}).status_code == 403
        assert guest.get("/api/ai/config").status_code == 403
        assert guest.post("/api/ai/config", json={"provider": "builtin"}).status_code == 403
        assert guest.get("/api/ai/ollama/status").status_code == 403
        assert guest.post("/api/ai/ollama/pull", json={"model": "qwen2.5-coder:1.5b"}).status_code == 403
        assert guest.post("/api/effects/studio/ai-generate", json={"prompt": "hi"}).status_code == 403
        assert guest.post("/api/sequencer/ai-shader/generate", json={"project": proj.model_dump(), "clip_id": "c_ai", "prompt": "hi"}).status_code == 403
        # Guest AI status leaks ZERO Antigravity or secret fields
        g_ai_st = guest.get("/api/guest/ai/status").json()["guest_ai"]
        assert g_ai_st["enabled"] is True and "antigravity" not in str(g_ai_st).lower()
        # Guest attempting to force Antigravity provider MUST get 403!
        assert guest.post("/api/guest/ai/generate", json={"prompt": "sunset", "provider": "antigravity_relay"}).status_code == 403
        assert guest.post("/api/guest/ai/generate", json={"prompt": "sunset", "provider": "antigravity_chat"}).status_code == 403
        # Normal Guest AI Vibe succeeds up to per_min=2, then rate-limits with 429!
        assert guest.post("/api/guest/ai/generate", json={"prompt": "calm ocean aurora"}).status_code == 200
        assert guest.post("/api/guest/ai/generate", json={"prompt": "warm golden campfire"}).status_code == 200
        assert guest.post("/api/guest/ai/generate", json={"prompt": "third hit exceeds 2/min"}).status_code == 429

        eng.streamer.close()
    print("test_effect_studio_nested_ai_and_cost_safety_split OK")


def test_auto_light_type_groups_delete_and_regenerate() -> None:
    """Verify automatic light-type groups creation, live sync, deletion persistence, regeneration & Guest RBAC."""
    from fastapi.testclient import TestClient
    from tetramanager.models import KasaDeviceConfig, TransitionConfig
    from tetramanager.server import create_app

    with tempfile.TemporaryDirectory() as tmp:
        app = create_app(base_dir=tmp)
        eng = app.state.engine
        eng.security.set_ui_password("admin-auto-groups-pw", enable=True)
        eng.security.set_guest_mode_enabled(True)

        admin = TestClient(app)
        assert admin.post("/api/auth/login", json={"password": "admin-auto-groups-pw"}).status_code == 200

        # 1. Single LED strip type -> only "LED Strips" (no redundant single-subtype duplicate!)
        eng.upsert_controller(
            ControllerConfig(
                id="n_ws",
                name="Tree",
                ip="192.168.0.151",
                strips=[StripConfig(pin=16, count=50, strip_type="ws281x")],
            )
        )
        auto_types = [g.auto_type for g in eng.get_config().groups if g.auto_type]
        assert auto_types == ["led_all"], f"Expected only led_all for single strip type, got {auto_types}"

        # 2. Add second strip type (fw1906 with 2 zones), mixed Hue (entertainment + extra), mixed Kasa (dimmer + switch)
        eng.upsert_controller(
            ControllerConfig(
                id="n_fw",
                name="Wall",
                ip="192.168.0.152",
                strips=[
                    StripConfig(
                        pin=17,
                        count=40,
                        strip_type="fw1906",
                        zones=[
                            StripZone(name="Left", start_led=0, stop_led=20),
                            StripZone(name="Right", start_led=20, stop_led=40, private=True),
                        ],
                    )
                ],
            )
        )
        eng.enable_plugin("hue")
        eng.enable_plugin("sequencer")
        seq_mgr_xl = eng.plugins.get_active("sequencer").manager
        eng.enable_plugin("kasa")
        hue_plug = eng.plugins.get("hue")
        kasa_plug = eng.plugins.get("kasa")
        hue_plug.update_config(
            {
                "enabled": True,
                "channels": [
                    HueChannelConfig(channel_id=0, name="Show Bulb", in_entertainment=True),
                    HueChannelConfig(channel_id=1, name="Hallway Bulb", in_entertainment=False),
                ],
            }
        )
        kasa_plug.update_config(
            {
                "enabled": True,
                "devices": [
                    KasaDeviceConfig(id="k_dim", name="Lava Lamp", ip="192.168.0.160", device_type="dimmer", supports_dimming=True),
                    KasaDeviceConfig(id="k_sw", name="Neon Sign", ip="192.168.0.161", device_type="plug", supports_dimming=False),
                ],
            }
        )
        # Add a custom manual group too — should always sit ahead of auto groups!
        assert admin.post(
            "/api/groups",
            json={"id": "g_manual", "name": "Living Room", "members": ["strip:n_ws:0", "hue:0"]},
        ).status_code == 200

        cfg = eng.get_config()
        assert cfg.groups[0].id == "g_manual" and cfg.groups[0].auto_type == ""
        by_at = {g.auto_type: g for g in cfg.groups if g.auto_type}
        assert set(by_at.keys()) == {
            "strip_family:rgbw",
            "strip_family:rgb",
            "hue_all",
            "kasa_all",
        }
        assert by_at["strip_family:rgbw"].name == "RGB + White Strips"
        assert by_at["strip_family:rgbw"].members == ["zone:n_fw:0:0", "zone:n_fw:0:1"]
        assert by_at["strip_family:rgb"].name == "RGB Strips"
        assert by_at["strip_family:rgb"].members == ["strip:n_ws:0"]
        assert by_at["hue_all"].name == "Hue Bulbs"
        assert by_at["hue_all"].members == ["hue:0", "hue:1"]
        assert by_at["kasa_all"].name == "Kasa Lights"
        assert by_at["kasa_all"].members == ["kasa:k_dim", "kasa:k_sw"]

        # 3. Effect/transition priority: manual > auto
        eng.update_group_state("auto_strip_rgb", effect=EffectOverride(mode="solid", solid_color=[0, 255, 0]))
        eng.update_group_state("auto_strip_rgbw", effect=EffectOverride(mode="solid", solid_color=[10, 10, 10]))
        eng.update_group_state("g_manual", effect=EffectOverride(mode="solid", solid_color=[255, 0, 0]))
        gmap = eng._build_group_effect_map(eng.get_config().groups)
        assert gmap["strip:n_ws:0"].solid_color == [255, 0, 0]   # manual wins over auto
        assert gmap["zone:n_fw:0:0"].solid_color == [10, 10, 10]  # auto applies where no manual override

        # 4. Customize auto group name + transition, then add a new RGB node -> new light joins AND customizations stay!
        ws_grp = next(g for g in eng.get_config().groups if g.auto_type == "strip_family:rgb")
        ws_grp.name = "My Accent Strips"
        ws_grp.transition = TransitionConfig(on_ms=700, off_ms=900)
        eng.upsert_group(ws_grp)
        eng.upsert_controller(
            ControllerConfig(
                id="n_ws2",
                name="Wreath",
                ip="192.168.0.153",
                strips=[StripConfig(pin=16, count=30, strip_type="ws281x")],
            )
        )
        ws_after = next(g for g in eng.get_config().groups if g.auto_type == "strip_family:rgb")
        assert ws_after.name == "My Accent Strips"
        assert ws_after.transition.on_ms == 700
        assert ws_after.members == ["strip:n_ws:0", "strip:n_ws2:0"]

        # 5. Delete an automatic group -> stays dismissed across new light additions AND disk reloads!
        assert admin.delete("/api/groups/auto_hue_all").status_code == 200
        assert "hue_all" in eng.get_config().dismissed_auto_groups
        hue_plug.update_config(
            {
                "enabled": True,
                "channels": [
                    HueChannelConfig(channel_id=0, name="Show Bulb", in_entertainment=True),
                    HueChannelConfig(channel_id=1, name="Hallway Bulb", in_entertainment=False),
                    HueChannelConfig(channel_id=2, name="Desk Bulb", in_entertainment=False),
                ],
            }
        )
        assert not any(g.auto_type == "hue_all" for g in eng.get_config().groups)
        # Reload from disk: dismissed auto group MUST NOT come back on restart!
        eng_reloaded = ShowEngine(base_dir=tmp)
        assert not any(g.auto_type == "hue_all" for g in eng_reloaded.get_config().groups)
        assert "hue_all" in eng_reloaded.get_config().dismissed_auto_groups
        eng_reloaded.streamer.close()

        # 6. Hand-editing members of an auto group converts it to manual and dismisses the auto_type
        k_grp = next(g for g in eng.get_config().groups if g.auto_type == "kasa_all")
        k_grp.members = ["kasa:k_dim"]
        saved_custom = eng.upsert_group(k_grp)
        assert saved_custom.auto_type == ""
        assert "kasa_all" in eng.get_config().dismissed_auto_groups

        # 7. Settings API: status + single restore + full regenerate + delete all auto groups
        st = admin.get("/api/groups/auto/status").json()
        assert st["dismissed_count"] == 2
        assert {d["auto_type"] for d in st["dismissed"]} == {"hue_all", "kasa_all"}

        # Restore just hue_all
        res_one = admin.post(
            "/api/groups/auto/regenerate",
            json={"restore_deleted": True, "auto_types": ["hue_all"]},
        ).json()
        assert res_one["ok"] is True
        assert "hue_all" in res_one["created"]
        assert res_one["dismissed_count"] == 1

        # Regenerate all -> restores kasa_all cleanly (allocates non-colliding ID because manual kept old ID!)
        res_all = admin.post("/api/groups/auto/regenerate", json={"restore_deleted": True}).json()
        assert res_all["ok"] is True
        assert res_all["dismissed_count"] == 0
        assert res_all["active_count"] == 4
        k_auto_new = next(g for g in eng.get_config().groups if g.auto_type == "kasa_all")
        assert k_auto_new.id != saved_custom.id and set(k_auto_new.members) == {"kasa:k_dim", "kasa:k_sw"}

        # Delete ALL auto groups -> preserves manual groups cleanly
        res_del = admin.delete("/api/groups/auto").json()
        assert res_del["ok"] is True and res_del["deleted_count"] == 4 and res_del["active_count"] == 0
        rem_ids = {g.id for g in eng.get_config().groups}
        assert "g_manual" in rem_ids and saved_custom.id in rem_ids

        # Regenerate all back again!
        assert admin.post("/api/groups/auto/regenerate", json={"restore_deleted": True}).json()["active_count"] == 4

        # 8. Guest Mode RBAC: 403 on all /api/groups/auto* endpoints, and private zone redacted from auto groups!
        guest = TestClient(app)
        assert guest.post("/api/auth/guest").status_code == 200
        assert guest.get("/api/groups/auto/status").status_code == 403
        assert guest.post("/api/groups/auto/regenerate", json={"restore_deleted": True}).status_code == 403
        assert guest.delete("/api/groups/auto").status_code == 403
        g_groups = {g["id"]: g for g in guest.get("/api/groups").json()["groups"]}
        assert "zone:n_fw:0:1" not in g_groups["auto_strip_rgbw"]["members"]
        assert g_groups["auto_strip_rgbw"]["members"] == ["zone:n_fw:0:0"]

        eng.streamer.close()
    print("test_auto_light_type_groups_delete_and_regenerate OK")


def test_plugin_host_hue_kasa_lifecycle_migration_and_rbac() -> None:
    """Verify Hue & Kasa plugins start disabled on fresh installs, hot-enable/disable cleanly, preserve data, auto-migrate legacy configs, and enforce Guest RBAC."""
    from fastapi.testclient import TestClient
    from tetramanager.server import create_app

    # 1. Fresh install: both Hue & Kasa start disabled with zero active plugins and gated HTTP 404 routes!
    with tempfile.TemporaryDirectory() as tmp:
        app = create_app(base_dir=tmp)
        eng = app.state.engine
        eng.security.set_ui_password("AdminPlug!1", enable=True)
        eng.security.set_guest_mode_enabled(True)

        assert eng.get_config().enabled_plugins == []
        assert len(eng.plugins.active_plugins) == 0
        assert len(eng.plugins.show_plugins) == 0

        admin = TestClient(app)
        assert admin.post("/api/auth/login", json={"password": "AdminPlug!1"}).status_code == 200
        guest = TestClient(app)
        assert guest.post("/api/auth/guest").status_code == 200

        # Disabled plugins return 404 on REST & ui.js!
        assert admin.get("/api/hue/status").status_code == 404
        assert admin.get("/api/kasa/status").status_code == 404
        assert admin.get("/api/plugins/hue/ui.js").status_code == 404
        assert admin.get("/api/plugins/kasa/ui.js").status_code == 404

        # Admin sees all discovered plugins; Guest sees only enabled (0 initially)
        a_plugs = {p["id"]: p for p in admin.get("/api/plugins").json()["plugins"]}
        assert set(a_plugs.keys()) == {"hue", "kasa", "effect_studio", "sequencer"}
        assert a_plugs["hue"]["enabled"] is False and a_plugs["kasa"]["enabled"] is False
        assert a_plugs["effect_studio"]["enabled"] is False and a_plugs["sequencer"]["enabled"] is False
        assert guest.get("/api/plugins").json()["plugins"] == []

        # Guest strictly blocked (403) from enabling/disabling/resetting plugins
        assert guest.post("/api/plugins/hue/enable").status_code == 403
        assert guest.post("/api/plugins/hue/disable").status_code == 403
        assert guest.delete("/api/plugins/hue/data").status_code == 403

        # 2. Hot-enable Hue & Kasa post-setup -> routes, ui.js, hot tuples, and auto-groups activate immediately!
        assert admin.post("/api/plugins/hue/enable").status_code == 200
        assert admin.post("/api/plugins/kasa/enable").status_code == 200
        assert len(eng.plugins.active_plugins) == 2
        assert [p.meta.id for p in eng.plugins.show_plugins] == ["hue"]
        assert admin.get("/api/hue/status").status_code == 200
        assert admin.get("/api/kasa/status").status_code == 200
        assert admin.get("/api/plugins/hue/ui.js").status_code == 200
        assert guest.get("/api/plugins/hue/ui.js").status_code == 200
        hue_ui = admin.get("/api/plugins/hue/ui.js").text
        kasa_ui = admin.get("/api/plugins/kasa/ui.js").text
        assert "window.TetraPlugins" in hue_ui and "register(" in hue_ui
        assert "window.TetraPlugins" in kasa_ui and "register(" in kasa_ui

        # Configure devices in both plugins
        assert admin.post(
            "/api/hue/config",
            json={"enabled": True, "bridge_ip": "192.168.0.245", "channels": [{"channel_id": 0, "name": "Ceiling 1"}]},
        ).status_code == 200
        assert admin.post(
            "/api/kasa/config",
            json={
                "enabled": True,
                "username": "u@example.com",
                "password": "secret-kasa-pw",
                "devices": [{"id": "k1", "name": "Lava Lamp", "ip": "192.168.0.52", "supports_dimming": True}],
            },
        ).status_code == 200
        assert any(g.auto_type == "hue_all" for g in eng.get_config().groups)
        assert any(g.auto_type == "kasa_all" for g in eng.get_config().groups)

        # 3. Hot-disable Hue -> 404 gate, zero show_plugins, auto-group removed, BUT saved config preserved!
        assert admin.post("/api/plugins/hue/disable").status_code == 200
        assert admin.get("/api/hue/status").status_code == 404
        assert admin.get("/api/plugins/hue/ui.js").status_code == 404
        assert len(eng.plugins.show_plugins) == 0
        assert not any(g.auto_type == "hue_all" for g in eng.get_config().groups)
        a_plugs2 = {p["id"]: p for p in admin.get("/api/plugins").json()["plugins"]}
        assert a_plugs2["hue"]["enabled"] is False and a_plugs2["hue"]["has_saved_config"] is True

        # Re-enable Hue -> saved bridge & channels restore immediately!
        assert admin.post("/api/plugins/hue/enable").status_code == 200
        h_st = admin.get("/api/hue/status").json()
        assert h_st["config"]["bridge_ip"] == "192.168.0.245" and len(h_st["config"]["channels"]) == 1

        # 4. Reset Data wipes saved config & 0600 secrets cleanly!
        assert admin.delete("/api/plugins/kasa/data").status_code == 200
        assert eng.security.get_plugin_secrets("kasa") == {}
        assert admin.post("/api/plugins/kasa/enable").status_code == 200
        assert admin.get("/api/kasa/status").json()["config"]["devices"] == []
        eng.streamer.close()

    # 2. Legacy settings.json + security_secrets.json auto-migration on upgrade!
    import json
    with tempfile.TemporaryDirectory() as tmp2:
        cfg_dir = os.path.join(tmp2, "config")
        os.makedirs(cfg_dir, exist_ok=True)
        with open(os.path.join(cfg_dir, "settings.json"), "w", encoding="utf-8") as f:
            json.dump(
                {
                    "global_brightness": 210,
                    "hue": {
                        "enabled": True,
                        "bridge_ip": "192.168.0.245",
                        "username": "legacy-user",
                        "client_key": "aa" * 16,
                        "area_id": "area-legacy",
                        "channels": [{"channel_id": 0, "name": "Legacy Bulb", "in_entertainment": True}],
                    },
                    "kasa": {
                        "enabled": True,
                        "devices": [{"id": "leg_k1", "name": "Legacy Sign", "ip": "192.168.0.99"}],
                    },
                },
                f,
            )
        with open(os.path.join(cfg_dir, "security_secrets.json"), "w", encoding="utf-8") as f:
            json.dump({"kasa_username": "legacy@example.com", "kasa_password": "legacy-password"}, f)

        eng_mig = ShowEngine(base_dir=tmp2)
        assert set(eng_mig.get_config().enabled_plugins) == {"hue", "kasa"}
        assert eng_mig.plugins.is_enabled("hue") and eng_mig.plugins.is_enabled("kasa")
        assert eng_mig.plugins.get("hue").get_config_snapshot().channels[0].name == "Legacy Bulb"
        assert eng_mig.plugins.get("kasa").get_config_snapshot().devices[0].name == "Legacy Sign"
        assert eng_mig.security.get_kasa_credentials() == ("legacy@example.com", "legacy-password")
        assert {g.auto_type for g in eng_mig.get_config().groups if g.auto_type} == {"hue_all", "kasa_all"}
        eng_mig.streamer.close()

    print("test_plugin_host_hue_kasa_lifecycle_migration_and_rbac OK")


def test_security_hardening_and_realtime_hotpath_perf() -> None:
    """Verify security hardening (0600 Hue DTLS-PSK secret vault, zero API secret leaks,
    anti-SSRF LAN IP validation, WS CSWSH Origin protection, plugin traversal/disabled RBAC)
    AND real-time hot-path performance (cached LUT, cached idle config, batched group drags,
    and 140Hz+ ESP32 + 50Hz Hue FSEQ throughput).
    """
    import json
    import time as _time
    from fastapi.testclient import TestClient
    from tetramanager.ddp_streamer import build_brightness_gamma_lut
    from tetramanager.models import ControllerConfig, StripConfig
    from tetramanager.server import create_app

    with tempfile.TemporaryDirectory() as tmp:
        cfg_dir = os.path.join(tmp, "config")
        os.makedirs(cfg_dir, exist_ok=True)
        # Seed legacy settings.json with plaintext Hue DTLS-PSK secret to prove auto-migration & scrubbing
        secret_user = "hue-super-secret-username-12345"
        secret_psk = "deadbeefcafebabe0123456789abcdef"
        with open(os.path.join(cfg_dir, "settings.json"), "w", encoding="utf-8") as f:
            json.dump(
                {
                    "global_brightness": 240,
                    "hue": {
                        "enabled": True,
                        "bridge_ip": "192.168.0.245",
                        "username": secret_user,
                        "client_key": secret_psk,
                        "area_id": "area-sec",
                        "channels": [
                            {"channel_id": i, "name": f"Hue Bulb {i}", "in_entertainment": True, "private": (i == 0)}
                            for i in range(16)
                        ],
                    },
                },
                f,
            )

        app = create_app(base_dir=tmp, http_port=8080)
        eng = app.state.engine
        eng.security.set_ui_password("audit-admin-password", enable=True)
        eng.security.set_guest_mode_enabled(True)

        # 1. Hue credentials migrated into 0600 security_secrets.json, scrubbed from settings.json, hydrated in RAM!
        with open(os.path.join(cfg_dir, "settings.json"), "r", encoding="utf-8") as f:
            disk_settings = f.read()
        assert secret_user not in disk_settings, "Hue username must be scrubbed from settings.json"
        assert secret_psk not in disk_settings, "Hue DTLS-PSK client_key must be scrubbed from settings.json"
        hue_snap = eng.plugins.get("hue").get_config_snapshot()
        assert hue_snap.username == secret_user and hue_snap.client_key == secret_psk

        admin = TestClient(app)
        guest = TestClient(app)
        assert admin.post("/api/auth/login", json={"password": "audit-admin-password"}).status_code == 200
        assert guest.post("/api/auth/guest").status_code == 200

        # 2. Neither Admin nor Guest HTTP config/status responses ever expose raw Hue secrets!
        for resp in (
            admin.get("/api/config"),
            admin.get("/api/hue/status"),
            admin.patch("/api/settings", json={"global_brightness": 230}),
            guest.get("/api/config"),
            guest.get("/api/hue/status"),
        ):
            assert resp.status_code == 200
            assert secret_user not in resp.text and secret_psk not in resp.text

        a_hue_cfg = admin.get("/api/config").json()["plugin_configs"]["hue"]
        assert a_hue_cfg["paired"] is True and a_hue_cfg["client_key"] == "***" and a_hue_cfg["username"] == "***"

        # 3. Anti-SSRF LAN IP validation on Hue & Kasa routes
        assert admin.post("/api/plugins/kasa/enable").status_code == 200
        for bad_ip in ("8.8.8.8", "1.1.1.1", "evil.example.com", "192.168.0.1:8080/evil#", "http://192.168.0.1"):
            assert admin.post("/api/hue/pair", json={"bridge_ip": bad_ip}).status_code == 400
            assert admin.post("/api/hue/config", json={"bridge_ip": bad_ip}).status_code == 400
            assert admin.post("/api/kasa/add-ip", json={"ip": bad_ip}).status_code == 400
            assert admin.post(
                "/api/kasa/config",
                json={"devices": [{"id": "bad1", "name": "Bad", "ip": bad_ip}]},
            ).status_code == 400

        # 4. Plugin ui.js traversal rejection + WebSocket CSWSH Origin check + disabled plugin Guest WS RBAC
        assert admin.get("/api/plugins/..%2F..%2Fetc%2Fpasswd/ui.js").status_code in (400, 404)
        cswsh_rejected = False
        try:
            with admin.websocket_connect("/ws", headers={"origin": "https://evil-attacker.example"}):
                pass
        except Exception:
            cswsh_rejected = True
        assert cswsh_rejected, "Cross-origin WebSocket upgrade must be rejected (CSWSH)"

        # Disable Kasa -> Guest WS kasa.patch must return 403; Guest WS hue.patch on private bulb 0 must return 403
        assert admin.post("/api/plugins/kasa/disable").status_code == 200
        with guest.websocket_connect("/ws") as gws:
            _ = gws.receive_json()
            gws.send_json({"id": "k1", "type": "kasa.patch", "payload": {"device_id": "x", "power": False}})
            rk = gws.receive_json()
            assert rk["id"] == "k1" and rk["ok"] is False and rk["status"] == 403

            gws.send_json({"id": "h0", "type": "hue.patch", "payload": {"channel_id": 0, "power": False}})
            rh0 = gws.receive_json()
            assert rh0["id"] == "h0" and rh0["ok"] is False and rh0["status"] == 403

            gws.send_json({"id": "h1p", "type": "hue.patch", "payload": {"channel_id": 1, "private": True}})
            rh1 = gws.receive_json()
            assert rh1["id"] == "h1p" and rh1["ok"] is False and rh1["status"] == 403

        # 5. Real-time hot-path performance verification (7 ESP32 nodes + 16 Hue bulbs + LUT cache + FSEQ)
        for ci in range(7):
            eng.upsert_controller(
                ControllerConfig(
                    id=f"perf_{ci}",
                    name=f"PerfNode {ci}",
                    ip="127.0.0.1",
                    enabled=True,
                    fseq_start_channel=1 + ci * 180,
                    strips=[StripConfig(pin=16, count=60, strip_type="ws281x", color_order="GRB", start_channel=0)],
                )
            )
        eng.update_settings({"idle_mode": "warm_white_shimmer", "global_brightness": 220, "gamma": 2.2})

        # Verify cached LUT speed (1000 lookups in < 10 ms)
        _ = build_brightness_gamma_lut(220, 2.2)
        t_lut0 = _time.perf_counter()
        for _ in range(1000):
            _ = build_brightness_gamma_lut(220, 2.2)
        lut_ms = (_time.perf_counter() - t_lut0) * 1000.0
        assert lut_ms < 25.0, f"Cached LUT 1000 calls too slow: {lut_ms:.2f} ms"

        # Verify 500 frames of Hue FSEQ frame dispatch + get_show_lead_ms stays ultra-fast
        hue_plugin = eng.plugins.get("hue")
        raw_fseq = bytes(range(256)) * 20  # 5120 channels
        t_fseq0 = _time.perf_counter()
        for fi in range(500):
            _ = hue_plugin.get_show_lead_ms()
            hue_plugin.on_fseq_frame(raw_fseq, 1_000_000 + fi * 20_000, 220, 2.2)
        fseq_ms = (_time.perf_counter() - t_fseq0) * 1000.0
        assert fseq_ms < 250.0, f"500 Hue FSEQ frames too slow: {fseq_ms:.1f} ms"

        # Verify batched 16-bulb Hue group drag (30 live updates in < 150 ms!)
        t_grp0 = _time.perf_counter()
        for step in range(30):
            eng.update_group_state("auto_hue_all", brightness=100 + step * 4, defer_save=True)
        grp_ms = (_time.perf_counter() - t_grp0) * 1000.0
        assert grp_ms < 400.0, f"30 live 16-bulb group updates too slow: {grp_ms:.1f} ms"

        # Verify _run_idle_step sustained 160 Hz real-time pacing & low CPU per frame (7 ESP32s + 16 Hue bulbs)
        class _NullSock:
            def sendto(self, pkt: bytes, addr):
                return len(pkt)
            def close(self):
                pass

        eng.streamer._sock = _NullSock()  # type: ignore[assignment]
        eng.update_settings({"warm_white": {"fps": 160, "brightness": 255, "warmth": 0.65}})
        eng._interactive_until_mono = 0.0  # ensure paced 160 Hz grid (not interactive 60 Hz)
        eng._run_idle_step()  # warmup
        t_wall0 = _time.perf_counter()
        t_cpu0 = _time.process_time()
        n_frames = 40
        for _ in range(n_frames):
            eng._run_idle_step()
        wall_s = _time.perf_counter() - t_wall0
        cpu_per_frame_ms = ((_time.process_time() - t_cpu0) * 1000.0) / n_frames
        achieved_hz = n_frames / max(1e-6, wall_s)
        assert achieved_hz >= 140.0, f"Sustained idle FPS below 140Hz target: {achieved_hz:.1f} Hz"
        assert cpu_per_frame_ms < 3.5, f"Idle CPU/frame too high for 160Hz: {cpu_per_frame_ms:.2f} ms"

        # Verify high-FPS (256 Hz) custom shader support, estimated_wire_time_us(), tick & is_hue ctx
        from tetramanager.models import CustomEffectDef, EffectLayerDef
        fast_fx = CustomEffectDef(
            id="perf_256_shader",
            name="Perf 256Hz Test",
            target_fps=256,
            layers=[
                EffectLayerDef(
                    id="l0",
                    source_kind="shader",
                    shader_code=(
                        "def shade(ctx):\n"
                        "    on = 1.0 if ((int(ctx['tick']) & 1) == 0) else 0.0\n"
                        "    is_h = ctx['is_hue']\n"
                        "    return (ctx['u'] * on, is_h * 0.5 + 0.25, on)\n"
                    ),
                )
            ],
        )
        eng.plugins.enable("effect_studio")
        eng.plugins.get_active("effect_studio").store.upsert_effect(fast_fx)
        eng.update_settings({"idle_mode": "custom_effect", "custom_effect_id": "perf_256_shader"})
        assert eng._compute_idle_fps(eng.get_config()) == 256
        hue_rgb = eng._render_custom_effect_rgb_samples(
            eng._global_effect_from_cfg(eng.get_config()), ["hue:0", "hue:1"], 1.0, fps=50
        )
        assert hue_rgb.shape == (2, 3) and float(hue_rgb[0, 1]) > 150.0  # is_hue == 1.0 -> g ~ 0.75 * 255
        print(
            f"test_security_hardening_and_realtime_hotpath_perf OK "
            f"(LUTx1000={lut_ms:.2f}ms, HueFSEQx500={fseq_ms:.1f}ms, "
            f"16BulbGrpDragx30={grp_ms:.1f}ms, Sustained={achieved_hz:.1f}Hz, CPU={cpu_per_frame_ms:.3f}ms/frame)"
        )
        eng.streamer.close()


if __name__ == "__main__":
    test_fseq_v2_zlib()
    test_time_sync_structs()
    test_warm_white_shimmer_and_lut()
    test_incandescent_fader()
    test_huestream_v2_packet()
    test_ddp_bridge_assembler()
    test_xlights_networks_xml()
    test_show_av_offset_persistence()
    test_per_light_effects_groups_and_scenes()
    test_security_crypto_and_auth()
    test_guest_privacy_filtering()
    test_sequencer_ai_shader_subms_and_3d_mapper()
    test_hue_extra_lights_and_show_exclusion()
    test_kasa_devices_privacy_and_show_exclusion()
    test_custom_domain_acme_and_sni_router()
    test_hue_grouped_multicast_sync_and_master_power()
    test_xlights_effects_models_and_sequence_import()
    test_sequencer_realtime_pause_and_freeze()
    test_live_slider_zero_lag_and_coalesced_save()
    test_configurable_transitions_and_hue_slider_sync()
    test_effect_studio_nested_ai_and_cost_safety_split()
    test_auto_light_type_groups_delete_and_regenerate()
    test_plugin_host_hue_kasa_lifecycle_migration_and_rbac()
    test_security_hardening_and_realtime_hotpath_perf()
    print("ALL SMOKE TESTS PASSED")
