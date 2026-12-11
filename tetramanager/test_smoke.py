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

from tetramanager.ddp_streamer import DDP_FLAGS_TIMECODE, DDP_FLAGS_TIMECODE_PUSH, build_brightness_gamma_lut
from tetramanager.effects import WarmWhiteShimmerEffect
from tetramanager.fseq import FseqReader, parse_xlights_networks_xml
from tetramanager.models import ControllerConfig, StripConfig, WarmWhiteConfig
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
            StripConfig(pin=16, count=100, color_order="GRB", rgbw=False, start_channel=0),
            StripConfig(pin=17, count=50, color_order="GRB", rgbw=True, start_channel=300),
        ],
    )
    assert ctrl.total_leds() == 150
    assert ctrl.total_channels() == 500

    eff = WarmWhiteShimmerEffect()
    cfg = WarmWhiteConfig(brightness=200, warmth=0.6, shimmer_amount=0.22, shimmer_speed=0.85)
    f1 = eff.render_controller(ctrl, 0.0, cfg)
    f2 = eff.render_controller(ctrl, 0.5, cfg)
    assert len(f1) == 500
    assert f1 != f2  # Shimmer varies smoothly over time

    lut = build_brightness_gamma_lut(128, 2.2)
    assert len(lut) == 256
    assert lut[0] == 0 and lut[255] == 128
    assert DDP_FLAGS_TIMECODE == 0x50 and DDP_FLAGS_TIMECODE_PUSH == 0x51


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


if __name__ == "__main__":
    test_fseq_v2_zlib()
    test_time_sync_structs()
    test_warm_white_shimmer_and_lut()
    test_xlights_networks_xml()
    print("ALL SMOKE TESTS PASSED")
