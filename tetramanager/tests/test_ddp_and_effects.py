"""Unit tests for DdpStreamer packetization/encryption and idle LED effect generators."""

from __future__ import annotations

import struct
import tempfile
import time

from tetramanager.ddp_streamer import (
    DDP_FLAGS_IMM,
    DDP_FLAGS_IMM_PUSH,
    DDP_FLAGS_TIMECODE,
    DDP_FLAGS_TIMECODE_PUSH,
    DDP_HEADER_IMM_STRUCT,
    DDP_HEADER_TC_STRUCT,
    DDP_MAX_PAYLOAD,
    DDP_MAX_PAYLOAD_SECURE,
    DDP_PORT,
    DdpStreamer,
    build_brightness_gamma_lut,
)
from tetramanager.effects import (
    ShimmerEffect,
    WarmWhiteShimmerEffect,
    _encode_linear,
    _get_inv_gamma_lut,
    render_chase_strobe_controller,
    render_fast_chase_controller,
    render_rainbow_controller,
    render_solid_controller,
    render_strip_preview_controller,
    render_sync_strobe_controller,
)
from tetramanager.models import ControllerConfig, ShimmerConfig, StripConfig, StripZone, WarmWhiteConfig
from tetramanager.security import SecurityManager, unwrap_secure_ddp


class _CaptureSock:
    def __init__(self) -> None:
        self.sent: list[tuple[bytes, tuple[str, int]]] = []

    def sendto(self, data: bytes, addr: tuple[str, int]) -> int:
        self.sent.append((bytes(data), addr))
        return len(data)

    def close(self) -> None:
        pass


def test_ddp_lut_caching_and_bounds():
    """Verify brightness/gamma LUT endpoints, monotonicity, clamping, and LRU identity caching."""
    lut_id = build_brightness_gamma_lut(255, 1.0)
    assert lut_id == bytes(range(256))
    assert build_brightness_gamma_lut(255, 1.0) is lut_id  # cached exact object

    lut_zero = build_brightness_gamma_lut(0, 2.2)
    assert lut_zero == bytes(256)

    lut_gam = build_brightness_gamma_lut(255, 2.2)
    assert lut_gam[0] == 0 and lut_gam[255] == 255
    assert lut_gam[128] < 128  # convex gamma darkens mid-tones
    assert all(lut_gam[i] <= lut_gam[i + 1] for i in range(255))

    # Out-of-range inputs clamp cleanly without error
    assert build_brightness_gamma_lut(-50, 0.2) == build_brightness_gamma_lut(0, 1.0)
    assert build_brightness_gamma_lut(999, 9.9) == build_brightness_gamma_lut(255, 3.0)


def test_ddp_plaintext_immediate_and_timecode_fragmentation():
    """Verify 10B immediate vs 14B timed DDP headers, fragmentation, PUSH bit, and seq wrap 1..15."""
    streamer = DdpStreamer(epoch_id=0x12345678)
    cap = _CaptureSock()
    streamer._sock.close()
    streamer._sock = cap  # type: ignore[assignment]

    # 1. Single-packet immediate DDP (10-byte header)
    payload = bytes(range(30))
    n_sent = streamer.send_controller_frame("192.168.0.50", payload, target_ms=999, immediate=True)
    assert n_sent == 1 and len(cap.sent) == 1
    pkt, addr = cap.sent[0]
    assert addr == ("192.168.0.50", DDP_PORT)
    flags, seq, dtype, out_id, offset, length = DDP_HEADER_IMM_STRUCT.unpack_from(pkt, 0)
    assert flags == DDP_FLAGS_IMM_PUSH
    assert seq == 1 and dtype == 0x01 and out_id == 0x01
    assert offset == 0 and length == 30
    assert pkt[10:] == payload

    # 2. Multi-packet timed DDP fragmentation (> 1440 bytes -> 3 packets, PUSH only on last)
    cap.sent.clear()
    big = bytes((i % 251 for i in range(DDP_MAX_PAYLOAD * 2 + 17)))
    n_sent = streamer.send_controller_frame("192.168.0.51", big, target_ms=0xCAFEBABE, immediate=False)
    assert n_sent == 3 and len(cap.sent) == 3
    reassembled = bytearray()
    for idx, (fpkt, _) in enumerate(cap.sent):
        f_flags, f_seq, _, _, f_off, f_len, f_tc = DDP_HEADER_TC_STRUCT.unpack_from(fpkt, 0)
        assert f_tc == 0xCAFEBABE
        assert f_flags == (DDP_FLAGS_TIMECODE_PUSH if idx == 2 else DDP_FLAGS_TIMECODE)
        assert f_off == len(reassembled)
        assert len(fpkt) == 14 + f_len
        reassembled.extend(fpkt[14:])
    assert bytes(reassembled) == big

    # 3. Sequence number wraps cleanly across 1..15 (never 0)
    seqs = []
    for _ in range(18):
        cap.sent.clear()
        streamer.send_controller_frame("192.168.0.50", b"\x01\x02\x03", target_ms=1, immediate=True)
        seqs.append(cap.sent[0][0][1])
    assert all(1 <= s <= 15 for s in seqs)
    assert 15 in seqs and 1 in seqs


def test_ddp_secure_encrypted_and_auth_wire_roundtrip():
    """Verify AES-GCM encrypted and HMAC-SHA256 authenticated TSDP frames unwrap & reject tampering."""
    with tempfile.TemporaryDirectory() as tmp:
        sec = SecurityManager(base_dir=tmp)
        sec.set_fleet_password("UltraSecureFleet!2026")
        mac = "aabbccddeeff"
        bundle = sec.get_node_bundle(mac)
        assert bundle is not None

        streamer = DdpStreamer(security=sec, epoch_id=0x0042ABCD)
        cap = _CaptureSock()
        streamer._sock.close()
        streamer._sock = cap  # type: ignore[assignment]

        # Fragmented AES-GCM encrypted frame (> DDP_MAX_PAYLOAD_SECURE)
        big = bytes(((i * 7) & 0xFF) for i in range(DDP_MAX_PAYLOAD_SECURE + 123))
        sent_enc = streamer.send_controller_frame(
            "192.168.0.99",
            big,
            target_ms=4242,
            controller_id=mac,
            security_mode="encrypted",
            immediate=False,
        )
        assert sent_enc == 2 and len(cap.sent) == 2
        reconstructed = bytearray()
        prev_ctr = 0
        for idx, (wpkt, _) in enumerate(cap.sent):
            assert len(wpkt) <= 1460  # Fits comfortably inside standard 1500-byte Ethernet MTU
            inner, epoch_lo, ctr, is_enc = unwrap_secure_ddp(bundle, wpkt)
            assert is_enc is True
            assert epoch_lo == 0x0042ABCD
            assert ctr > prev_ctr
            prev_ctr = ctr
            flags, _, _, _, off, length, tc = DDP_HEADER_TC_STRUCT.unpack_from(inner, 0)
            assert tc == 4242 and off == len(reconstructed)
            assert flags == (DDP_FLAGS_TIMECODE_PUSH if idx == 1 else DDP_FLAGS_TIMECODE)
            reconstructed.extend(inner[14 : 14 + length])
        assert bytes(reconstructed) == big

        # Flipping 1 ciphertext bit MUST fail AEAD decryption!
        tampered = bytearray(cap.sent[0][0])
        tampered[-1] ^= 0x01
        try:
            unwrap_secure_ddp(bundle, bytes(tampered))
            assert False, "Tampered encrypted TSDP packet must be rejected"
        except Exception:
            pass

        # HMAC-authenticated mode round-trip & tamper rejection
        cap.sent.clear()
        sent_auth = streamer.send_controller_frame(
            "192.168.0.99",
            b"\x10\x20\x30\x40\x50",
            target_ms=777,
            controller_id=mac,
            security_mode="auth",
            immediate=True,
        )
        assert sent_auth == 1
        inner_a, _, ctr_a, is_enc_a = unwrap_secure_ddp(bundle, cap.sent[0][0])
        assert is_enc_a is False and ctr_a > prev_ctr
        assert inner_a[10:] == b"\x10\x20\x30\x40\x50"

        tampered_a = bytearray(cap.sent[0][0])
        tampered_a[20] ^= 0xFF
        try:
            unwrap_secure_ddp(bundle, bytes(tampered_a))
            assert False, "Tampered HMAC TSDP packet must be rejected"
        except ValueError:
            pass


def test_ddp_send_paced_frames_and_empty_inputs():
    """Verify send_paced_frames handles multi-controller pacing, immediate mode, and empty payloads."""
    streamer = DdpStreamer()
    cap = _CaptureSock()
    streamer._sock.close()
    streamer._sock = cap  # type: ignore[assignment]

    c1 = ControllerConfig(id="c1", name="N1", ip="192.168.0.10", strips=[StripConfig(count=5)])
    c2 = ControllerConfig(id="c2", name="N2", ip="192.168.0.11", strips=[StripConfig(count=5)])
    c_noip = ControllerConfig(id="c3", name="NoIP", ip="", strips=[StripConfig(count=5)])

    streamer.send_paced_frames([(c_noip, b"\xff" * 15), (c1, b"")], target_ms=10, brightness=255, gamma=1.0)
    assert len(cap.sent) == 0 and streamer.frames_sent == 0

    streamer.send_paced_frames(
        [(c1, b"\xaa" * 15), (c2, b"\xbb" * 15), (c_noip, b"\xcc" * 15)],
        target_ms=1234,
        brightness=200,
        gamma=2.2,
        pace_window_sec=0.0,
        immediate=True,
    )
    assert len(cap.sent) == 2 and streamer.frames_sent == 1
    assert {addr[0] for _, addr in cap.sent} == {"192.168.0.10", "192.168.0.11"}


def test_warm_white_optimized_matches_all_strip_types():
    """Verify fast WarmWhiteShimmerEffect matches reference pixel values bit-for-bit across all 4 strip types."""
    ctrl = ControllerConfig(
        id="multi",
        name="AllTypes",
        ip="127.0.0.1",
        strips=[
            StripConfig(pin=16, count=12, strip_type="fw1906", start_channel=0),       # 5-bpp = 60B
            StripConfig(pin=17, count=8, strip_type="sk6812_rgbw", start_channel=60),  # 4-bpp = 32B
            StripConfig(pin=18, count=6, strip_type="ws2812_wwa", start_channel=92),   # 3-bpp = 18B
            StripConfig(pin=19, count=10, strip_type="ws281x", start_channel=110),     # 3-bpp = 30B
        ],
    )
    ww = WarmWhiteShimmerEffect()
    for warmth in (0.0, 0.55, 0.75, 1.0):
        for bri in (0, 128, 255):
            cfg = WarmWhiteConfig(brightness=bri, warmth=warmth, fps=140)
            frame = ww.render_controller(ctrl, t_sec=12.34, cfg=cfg, gamma=2.2)
            assert len(frame) == ctrl.total_channels() == 140
            if bri == 0:
                assert frame == bytes(140)
            else:
                # Verify every pixel within each strip matches exact reference encoding
                lut = _get_inv_gamma_lut(2.2)
                lvl = bri / 255.0
                cct_ww = min(1.0, 0.45 + 0.75 * warmth)
                cct_cw = max(0.0, 0.55 - 0.75 * warmth)
                amb_r = max(0.0, (warmth - 0.65) / 0.35) * 0.28
                amb_g = max(0.0, (warmth - 0.65) / 0.35) * 0.10
                exp_5 = bytes((
                    _encode_linear(amb_r * lvl, lut),
                    _encode_linear(amb_g * lvl, lut),
                    0,
                    _encode_linear(cct_ww * lvl, lut),
                    _encode_linear(cct_cw * lvl, lut),
                ))
                assert frame[0:60] == exp_5 * 12
                base_g = 0.64 - 0.18 * warmth
                base_b = 0.26 - 0.16 * warmth
                exp_4 = bytes((
                    _encode_linear(0.35 * lvl, lut),
                    _encode_linear(base_g * 0.25 * lvl, lut),
                    _encode_linear(base_b * 0.08 * lvl, lut),
                    _encode_linear(lvl, lut),
                ))
                assert frame[60:92] == exp_4 * 8
                exp_wwa = bytes((
                    _encode_linear(cct_cw * lvl, lut),
                    _encode_linear(cct_ww * lvl, lut),
                    _encode_linear(0.55 * warmth * lvl, lut),
                ))
                assert frame[92:110] == exp_wwa * 6
                exp_rgb = bytes((
                    _encode_linear(lvl, lut),
                    _encode_linear(base_g * lvl, lut),
                    _encode_linear(base_b * lvl, lut),
                ))
                assert frame[110:140] == exp_rgb * 10

    # Hot-path speed check: 500 frames on 114-LED RGBCCT strip must take < 50 ms
    big_ctrl = ControllerConfig(
        id="wall", name="Wall", ip="127.0.0.1",
        strips=[StripConfig(pin=16, count=114, strip_type="fw1906", start_channel=0)],
    )
    cfg_live = WarmWhiteConfig(brightness=255, warmth=1.0, fps=140)
    t0 = time.perf_counter()
    for _ in range(500):
        ww.render_controller(big_ctrl, 0.0, cfg_live, gamma=1.0)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert elapsed_ms < 50.0, f"WarmWhite 500 frames too slow: {elapsed_ms:.2f} ms"


def test_all_idle_effects_across_strip_types_and_preview():
    """Verify RichShimmer, FastChase, SyncStrobe, ChaseStrobe, Solid, Rainbow, and StripPreview."""
    ctrl = ControllerConfig(
        id="fx_node",
        name="FxNode",
        ip="127.0.0.1",
        strips=[
            StripConfig(
                pin=16,
                count=24,
                strip_type="fw1906",
                start_channel=0,
                zones=[
                    StripZone(name="Left", start_led=0, stop_led=12),
                    StripZone(name="Right", start_led=12, stop_led=24),
                ],
            ),
            StripConfig(pin=17, count=16, strip_type="sk6812_rgbw", reversed=True, start_channel=120),
            StripConfig(pin=18, count=16, strip_type="ws281x", start_channel=184),
        ],
    )
    expected_len = ctrl.total_channels()

    # 1. ShimmerEffect across multiple palettes & brightnesses
    rich = ShimmerEffect()
    for pal in ("warm_gold", "cool_ice", "prism_rainbow", "aurora", "custom"):
        buf = rich.render_controller(
            ctrl, t_sec=1.25, cfg=ShimmerConfig(palette=pal, intensity=1.0, speed=4.0),
            gamma=1.0, brightness=255, frame_idx=12,
        )
        assert len(buf) == expected_len and any(b > 0 for b in buf)
    assert rich.render_controller(ctrl, 1.0, ShimmerConfig(), brightness=0) == bytes(expected_len)

    # 2. FastChase, SyncStrobe, ChaseStrobe, Solid, Rainbow
    fc = render_fast_chase_controller(ctrl, t_sec=0.5, speed=0.6, gamma=2.2, target_fps=120.0)
    assert len(fc) == expected_len and any(b > 0 for b in fc)

    ss = render_sync_strobe_controller(ctrl, t_sec=0.01, speed=0.5)
    assert len(ss) == expected_len

    cs = render_chase_strobe_controller(ctrl, t_sec=0.33, speed=0.7, gamma=1.0, target_fps=140.0)
    assert len(cs) == expected_len and any(b > 0 for b in cs)

    sol = render_solid_controller(ctrl, [255, 100, 40])
    assert len(sol) == expected_len and any(b > 0 for b in sol)
    assert render_solid_controller(ctrl, [0, 0, 0]) == bytes(expected_len)

    rb = render_rainbow_controller(ctrl, t_sec=2.0)
    assert len(rb) == expected_len and any(b > 0 for b in rb)

    # 3. Strip & zone visual preview generator
    pv_strip = render_strip_preview_controller(ctrl, highlight_strip=0, highlight_zone=-1, t_sec=0.5)
    pv_zone = render_strip_preview_controller(ctrl, highlight_strip=0, highlight_zone=1, t_sec=0.5)
    assert len(pv_strip) == expected_len and any(b > 0 for b in pv_strip)
    assert len(pv_zone) == expected_len and pv_zone != pv_strip

    # 4. Zero-cliff sub-pixel Fast Chase: leading edge ramps smoothly 0 -> 1 -> 2 (NO 0 -> 7 pop!)
    ctrl_rgb = ControllerConfig(
        id="fc_smooth",
        name="SmoothChase",
        ip="192.168.0.55",
        strips=[StripConfig(pin=16, count=50, strip_type="ws281x", start_channel=0)],
    )
    px10_vals: list[int] = []
    for fi in range(220):
        raw = render_fast_chase_controller(
            ctrl_rgb, fi / 200.0, speed=0.25, gamma=1.0, target_fps=0.0, brightness=255, frame_idx=fi, wire_ready=True
        )
        px10_vals.append(raw[10 * 3])
    first_nz = next((v for v in px10_vals if v > 0), None)
    assert first_nz == 1, f"Fast Chase leading edge cliff detected! First non-zero pixel was {first_nz}"
    assert max(px10_vals) >= 240
    # Verify smooth leading entry (0 -> 1 -> 2 -> ... with zero 0 -> 7 cliff!)
    peak_i = px10_vals.index(max(px10_vals))
    ramp = px10_vals[:peak_i]
    for a, b in zip(ramp, ramp[1:]):
        if a <= 3:
            assert b - a <= 2, f"Fast Chase ramp jumped too sharply at dark entry: {a} -> {b}"
        elif a <= 12:
            assert b - a <= 4, f"Fast Chase ramp jumped too sharply: {a} -> {b}"
    avgs = [(ramp[i] + ramp[i + 1]) * 0.5 for i in range(len(ramp) - 1)]
    for a, b in zip(avgs, avgs[1:]):
        if a <= 6.0:
            assert b - a <= 2.0, f"Fast Chase 2-frame averaged dark ramp jumped too sharply: {a} -> {b}"


def run_all() -> None:
    test_ddp_lut_caching_and_bounds()
    test_ddp_plaintext_immediate_and_timecode_fragmentation()
    test_ddp_secure_encrypted_and_auth_wire_roundtrip()
    test_ddp_send_paced_frames_and_empty_inputs()
    test_warm_white_optimized_matches_all_strip_types()
    test_all_idle_effects_across_strip_types_and_preview()
    print("tests/test_ddp_and_effects.py OK (6 tests)")


if __name__ == "__main__":
    run_all()
