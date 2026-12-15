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
    kelvin_to_rgb_linear,
    kelvin_to_rgbcct_channels,
    kelvin_to_rgbw_channels,
    kelvin_to_wwa_channels,
    legacy_warmth_to_kelvin,
    render_chase_strobe_controller,
    render_fast_chase_controller,
    render_rainbow_controller,
    render_solid_controller,
    render_strip_preview_controller,
    render_sync_strobe_controller,
    resolve_warm_white_kelvin,
)
from tetramanager.models import (
    ControllerConfig,
    ShimmerConfig,
    StripConfig,
    StripZone,
    WarmWhiteConfig,
    WhiteBalanceConfig,
)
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
    """Verify WarmWhiteShimmerEffect full 1500K-10000K Kelvin range & legacy warmth compatibility across all 4 strip types."""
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

    # Legacy warmth maps cleanly to expected Kelvin anchors (4000K -> 2700K -> 2200K)
    assert 3950 <= legacy_warmth_to_kelvin(0.0) <= 4050
    assert 2680 <= legacy_warmth_to_kelvin(0.733) <= 2720
    assert 2180 <= legacy_warmth_to_kelvin(1.0) <= 2230

    for kelvin in (1500, 2200, 2700, 4000, 6500, 9000, 10000):
        for bri in (0, 128, 255):
            cfg = WarmWhiteConfig(brightness=bri, kelvin=kelvin, fps=140)
            assert resolve_warm_white_kelvin(cfg) == kelvin
            frame = ww.render_controller(ctrl, t_sec=12.34, cfg=cfg, gamma=2.2)
            assert len(frame) == ctrl.total_channels() == 140
            if bri == 0:
                assert frame == bytes(140)
            else:
                lut = _get_inv_gamma_lut(2.2)
                lvl = bri / 255.0
                exp_5 = bytes(_encode_linear(c * lvl, lut) for c in kelvin_to_rgbcct_channels(kelvin))
                assert frame[0:60] == exp_5 * 12
                exp_4 = bytes(_encode_linear(c * lvl, lut) for c in kelvin_to_rgbw_channels(kelvin))
                assert frame[60:92] == exp_4 * 8
                exp_wwa = bytes(_encode_linear(c * lvl, lut) for c in kelvin_to_wwa_channels(kelvin))
                assert frame[92:110] == exp_wwa * 6
                exp_rgb = bytes(_encode_linear(c * lvl, lut) for c in kelvin_to_rgb_linear(kelvin))
                assert frame[110:140] == exp_rgb * 10

    # Verify extended color temp range past native white diodes on RGBCCT:
    # 1500K adds strong red/amber RGB past 2700K WW; 2700K/4000K/6500K stay pure WW/CW (RGB=0);
    # 9500K adds strong blue RGB past 6500K CW!
    r15, g15, b15, ww15, cw15 = kelvin_to_rgbcct_channels(1500)
    assert r15 > 0.8 and b15 == 0.0 and cw15 == 0.0
    r27, g27, b27, ww27, cw27 = kelvin_to_rgbcct_channels(2700)
    assert (r27, g27, b27) == (0.0, 0.0, 0.0) and ww27 > 0.99 and cw27 < 0.01
    r65, g65, b65, ww65, cw65 = kelvin_to_rgbcct_channels(6500)
    assert (r65, g65, b65) == (0.0, 0.0, 0.0) and cw65 > 0.99 and ww65 < 0.01
    r95, g95, b95, ww95, cw95 = kelvin_to_rgbcct_channels(9500)
    assert b95 > 0.7 and r95 == 0.0 and ww95 == 0.0 and cw95 > 0.35

    # Verify per-GPIO white balance scales RGB & RGBCCT channels independently per GPIO
    wb_ctrl = ControllerConfig(
        id="wb_node",
        name="WBNode",
        ip="127.0.0.1",
        strips=[
            StripConfig(
                pin=16,
                count=4,
                strip_type="ws281x",
                start_channel=0,
                white_balance=WhiteBalanceConfig(r=1.0, g=0.5, b=0.25),
            ),
            StripConfig(
                pin=17,
                count=4,
                strip_type="fw1906",
                start_channel=12,
                white_balance=WhiteBalanceConfig(r=0.8, g=0.6, b=0.4, ww=0.5, cw=0.2),
            ),
        ],
    )
    f_wb = ww.render_controller(wb_ctrl, 0.0, WarmWhiteConfig(brightness=255, kelvin=6500), gamma=1.0, frame_idx=0, eff_fps=0.0)
    # GPIO 16 (RGB @ 6500K): R~255, G~127, B~62
    assert f_wb[0] >= 250 and 115 <= f_wb[1] <= 135 and 55 <= f_wb[2] <= 70
    # GPIO 17 (RGBCCT @ 6500K): pure CW trimmed to 20% (~51), RGB/WW = 0
    assert f_wb[12] == 0 and f_wb[13] == 0 and f_wb[14] == 0 and f_wb[15] == 0 and 48 <= f_wb[16] <= 54

    # Verify apply_strip_postprocess applies per-GPIO white balance cleanly for FSEQ/byte paths
    from tetramanager.engine.channel_mapper import apply_strip_postprocess

    raw_full = bytes([200] * wb_ctrl.total_channels())
    post = apply_strip_postprocess(wb_ctrl, raw_full)
    assert post[0:3] == bytes([200, 100, 50])
    assert post[12:17] == bytes([160, 120, 80, 100, 40])
    # And skip_white_balance=True prevents double-application for float-scaled pipelines
    post_skip = apply_strip_postprocess(wb_ctrl, raw_full, skip_white_balance=True)
    assert post_skip == raw_full

    # Hot-path speed check: 500 frames on 114-LED RGBCCT strip must take < 50 ms
    big_ctrl = ControllerConfig(
        id="wall", name="Wall", ip="127.0.0.1",
        strips=[StripConfig(pin=16, count=114, strip_type="fw1906", start_channel=0)],
    )
    cfg_live = WarmWhiteConfig(brightness=255, kelvin=2200, fps=140)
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

    # 5. Non-identity white balance on 3-ch RGB, 3-ch WWA, 4-ch RGBW, and 5-ch RGBCCT strips
    #    MUST NEVER raise IndexError in Shimmer, FastChase, ChaseStrobe, Rainbow, Solid, or WarmWhite!
    wb_all = ControllerConfig(
        id="wb_mixed",
        name="MixedWB",
        ip="127.0.0.1",
        strips=[
            StripConfig(
                pin=16, count=12, strip_type="ws281x", start_channel=0,
                white_balance=WhiteBalanceConfig(r=1.0, g=0.9, b=0.85),
            ),
            StripConfig(
                pin=17, count=8, strip_type="sk6812_rgbw", start_channel=36,
                white_balance=WhiteBalanceConfig(r=0.95, g=0.9, b=0.8, ww=0.7),
            ),
            StripConfig(
                pin=18, count=8, strip_type="fw1906", start_channel=68,
                white_balance=WhiteBalanceConfig(r=0.9, g=0.85, b=0.8, ww=0.75, cw=0.65),
            ),
            StripConfig(
                pin=19, count=6, strip_type="ws2812_wwa", start_channel=108,
                white_balance=WhiteBalanceConfig(r=0.9, ww=0.8, cw=0.7),
            ),
        ],
    )
    wb_len = wb_all.total_channels()
    assert len(WarmWhiteShimmerEffect().render_controller(wb_all, 0.5, WarmWhiteConfig(brightness=255, kelvin=2700))) == wb_len
    assert len(rich.render_controller(wb_all, 1.0, ShimmerConfig(palette="warm_gold"), brightness=255)) == wb_len
    assert len(render_solid_controller(wb_all, [255, 180, 120])) == wb_len
    assert len(render_rainbow_controller(wb_all, 0.5, brightness=255)) == wb_len
    assert len(render_fast_chase_controller(wb_all, 0.5, brightness=255, wire_ready=True)) == wb_len
    assert len(render_chase_strobe_controller(wb_all, 0.0, brightness=255, wire_ready=True)) == wb_len
    assert len(render_chase_strobe_controller(wb_all, 0.5, brightness=255, wire_ready=True)) == wb_len
    assert len(render_sync_strobe_controller(wb_all, 0.01)) == wb_len


def test_show_engine_run_loop_survives_unhandled_step_exception():
    """Verify ShowEngine._run_loop catches unexpected errors instead of killing the engine thread."""
    import tempfile
    from pathlib import Path
    from tetramanager.engine.core import ShowEngine

    with tempfile.TemporaryDirectory() as td:
        eng = ShowEngine(base_dir=Path(td))
        calls = [0]

        def _flaky_idle():
            calls[0] += 1
            if calls[0] == 1:
                raise RuntimeError("simulated render bug")
            eng._stop.set()

        eng._run_idle_step = _flaky_idle  # type: ignore[assignment]
        eng._run_loop()
        assert calls[0] == 2, "ShowEngine._run_loop must recover and keep running after an exception!"
        eng.streamer.close()


def run_all() -> None:
    test_ddp_lut_caching_and_bounds()
    test_ddp_plaintext_immediate_and_timecode_fragmentation()
    test_ddp_secure_encrypted_and_auth_wire_roundtrip()
    test_ddp_send_paced_frames_and_empty_inputs()
    test_warm_white_optimized_matches_all_strip_types()
    test_all_idle_effects_across_strip_types_and_preview()
    test_show_engine_run_loop_survives_unhandled_step_exception()
    print("tests/test_ddp_and_effects.py OK (7 tests)")


if __name__ == "__main__":
    run_all()
