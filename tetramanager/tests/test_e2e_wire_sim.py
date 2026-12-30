"""Lightweight end-to-end Python -> Simulated Network -> Real C++ TetraNode wire regression harness.

Pipeline tested on real captured UDP DDP packets:
  Python ShowEngine / DdpStreamer
    -> Captured binary UDP DDP packets
    -> Deterministic simulated network (latency, jitter, packet loss, reordering)
    -> Compiled REAL C++ `tetranode/esp32/ddp_receiver.h` + `pixel_codec.h` (`tetraWritePixel`)
    -> Automated physical wire-output & synchronization assertions
"""

from __future__ import annotations

import os
import random
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

from tetramanager.engine import ShowEngine
from tetramanager.models import (
    ControllerConfig,
    CustomEffectDef,
    EffectLayerDef,
    SequenceProject,
    ShowItem,
    StripConfig,
    TimelineClip,
    TimelinePalette,
    TimelineTrack,
)
from tetramanager.room_layout import write_fseq_v2_zlib
from tetramanager.time_sync import master_clock_us

# StripType / ColorOrder constants matching tetranode/esp32/pixel_codec.h
STRIP_WS281X = 0
STRIP_SK6812_RGBW = 2
ORDER_GRB = 0
ORDER_RGB = 1
SWAP_NONE = 0

_COMPILED_BIN: Optional[str] = None
_COMPILE_LOCK = threading.Lock()


def _find_repo_root() -> str:
    return os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _get_sim_binary() -> Optional[str]:
    """Compile `tetranode/tests/ddp_sim_cli.cpp` once against real ESP32 headers; returns path or None."""
    global _COMPILED_BIN
    with _COMPILE_LOCK:
        if _COMPILED_BIN and os.path.isfile(_COMPILED_BIN):
            return _COMPILED_BIN
        gxx = shutil.which("g++")
        if not gxx:
            return None
        root = _find_repo_root()
        esp32_dir = os.path.join(root, "tetranode", "esp32")
        src = os.path.join(root, "tetranode", "tests", "ddp_sim_cli.cpp")
        if not (os.path.isfile(src) and os.path.isdir(esp32_dir)):
            return None
        out_bin = os.path.join(tempfile.gettempdir(), f"tetra_ddp_sim_cli_{os.getpid()}")
        cmd = [gxx, "-std=c++17", "-O2", "-Wall", "-Wextra", "-DTETRA_HOST_TEST", f"-I{esp32_dir}", src, "-o", out_bin]
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            raise RuntimeError(f"Failed to compile ddp_sim_cli.cpp:\n{proc.stderr}")
        _COMPILED_BIN = out_bin
        return out_bin


@dataclass
class SimFrameOut:
    now_us: int
    target_ms: int
    has_ts: bool
    is_interp: bool
    ddp_px0: bytes
    wire_px0: bytes
    max_byte: int


@dataclass
class SimRunResult:
    frames: List[SimFrameOut]
    stats: Dict[str, int]


def apply_simulated_network(
    captured_packets: List[Tuple[int, bytes]],
    *,
    seed: int = 42,
    base_latency_us: int = 12_000,
    jitter_us: int = 6_000,
    drop_rate: float = 0.0,
    reorder_rate: float = 0.0,
) -> List[Tuple[int, bytes]]:
    """Apply deterministic latency, jitter, packet drops, and packet reordering to captured UDP packets."""
    rng = random.Random(seed)
    delivered: List[Tuple[int, bytes]] = []
    for send_us, pkt in captured_packets:
        if drop_rate > 0.0 and rng.random() < drop_rate:
            continue
        jit = rng.randint(-jitter_us, jitter_us) if jitter_us > 0 else 0
        arr_us = max(0, int(send_us) + int(base_latency_us) + jit)
        delivered.append((arr_us, pkt))
    delivered.sort(key=lambda item: item[0])

    # Deterministic pairwise adjacent swaps to exercise out-of-order UDP delivery
    if reorder_rate > 0.0 and len(delivered) >= 2:
        i = 0
        while i + 1 < len(delivered):
            if rng.random() < reorder_rate:
                # Preserve non-decreasing arrival timestamps while swapping packet order
                t_a, p_a = delivered[i]
                t_b, p_b = delivered[i + 1]
                delivered[i] = (t_a, p_b)
                delivered[i + 1] = (t_b, p_a)
                i += 2
            else:
                i += 1
    return delivered


def run_cpp_node_sim(
    *,
    frame_bytes: int,
    packets: List[Tuple[int, bytes]],
    tick_start_us: int,
    tick_end_us: int,
    tick_step_us: int = 1_000,
    strip_type: int = STRIP_WS281X,
    color_order: int = ORDER_GRB,
    swap_white: int = SWAP_NONE,
    wire_time_us: int = 300,
    interp_enabled: bool = False,
) -> SimRunResult:
    """Drive the compiled C++ `DdpReceiver` + `tetraWritePixel` binary over a timeline of packets & ticks."""
    sim_bin = _get_sim_binary()
    if not sim_bin:
        raise RuntimeError("g++ not available to run C++ wire simulator")

    # Interleave PKT and TICK events in chronological order
    pkts_sorted = list(packets)
    p_idx = 0
    lines: List[str] = [
        f"INIT {frame_bytes} {strip_type} {color_order} {swap_white} {wire_time_us} {1 if interp_enabled else 0}"
    ]

    cur_us = int(tick_start_us)
    end_us = int(tick_end_us)
    step = max(250, int(tick_step_us))
    while cur_us <= end_us:
        while p_idx < len(pkts_sorted) and pkts_sorted[p_idx][0] <= cur_us:
            arr_us, pkt = pkts_sorted[p_idx]
            lines.append(f"PKT {arr_us} {pkt.hex()}")
            p_idx += 1
        lines.append(f"TICK {cur_us}")
        cur_us += step

    while p_idx < len(pkts_sorted):
        arr_us, pkt = pkts_sorted[p_idx]
        lines.append(f"PKT {arr_us} {pkt.hex()}")
        p_idx += 1
        lines.append(f"TICK {arr_us}")

    lines.append("STATS")
    stdin_payload = "\n".join(lines) + "\n"
    proc = subprocess.run([sim_bin], input=stdin_payload, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"ddp_sim_cli exited {proc.returncode}: {proc.stdout}\n{proc.stderr}")

    frames: List[SimFrameOut] = []
    stats: Dict[str, int] = {}
    for out_line in proc.stdout.splitlines():
        parts = out_line.strip().split()
        if not parts:
            continue
        if parts[0] == "FRAME" and len(parts) >= 8:
            frames.append(
                SimFrameOut(
                    now_us=int(parts[1]),
                    target_ms=int(parts[2]),
                    has_ts=(parts[3] == "1"),
                    is_interp=(parts[4] == "1"),
                    ddp_px0=bytes.fromhex(parts[5]),
                    wire_px0=bytes.fromhex(parts[6]),
                    max_byte=int(parts[7]),
                )
            )
        elif parts[0] == "STATS":
            for kv in parts[1:]:
                if "=" in kv:
                    k, v = kv.split("=", 1)
                    stats[k] = int(v)
    return SimRunResult(frames=frames, stats=stats)


def _attach_udp_capture(eng: ShowEngine, out_list: List[Tuple[int, bytes]]) -> None:
    """Intercept real UDP DDP packets emitted by `eng.streamer._sock.sendto` with Pi master-clock timestamps."""
    class _CaptureSock:
        def sendto(self, data: bytes, _addr) -> int:
            out_list.append((master_clock_us(), bytes(data)))
            return len(data)

        def close(self) -> None:
            pass

    eng.streamer._sock.close()
    eng.streamer._sock = _CaptureSock()  # type: ignore[assignment]


def test_e2e_color_order_solid_sequencer_and_custom_effect():
    """Verify Solid, Sequencer, and Home Custom Effect emit identical logical RGB -> physical GRB bytes."""
    if not _get_sim_binary():
        return
    with tempfile.TemporaryDirectory() as tmp:
        eng = ShowEngine(base_dir=tmp)
        captured: List[Tuple[int, bytes]] = []
        _attach_udp_capture(eng, captured)

        ctrl = ControllerConfig(
            id="grb1",
            name="GRBNode",
            ip="192.168.0.91",
            enabled=True,
            fseq_start_channel=1,
            strips=[StripConfig(pin=16, count=4, strip_type="ws281x", color_order="GRB", start_channel=0, power=True)],
        )
        eng.upsert_controller(ctrl)
        eng.update_settings({"global_brightness": 255, "gamma": 1.0, "power_on_ms": 0, "power_off_ms": 0})
        # Pre-seed fader at 1.0 so first frame is full brightness
        eng._fader._power["strip:grb1:0"] = 1.0
        eng._fader._slider["strip:grb1:0"] = 255.0
        eng._fader._slider["global_bri"] = 255.0

        def _capture_mode_output() -> Tuple[bytes, bytes]:
            assert captured, "No UDP DDP packets captured"
            t0 = captured[0][0]
            res = run_cpp_node_sim(
                frame_bytes=12,
                packets=captured,
                tick_start_us=t0,
                tick_end_us=t0 + 250_000,
                tick_step_us=1_000,
                strip_type=STRIP_WS281X,
                color_order=ORDER_GRB,
            )
            assert res.frames, "C++ DdpReceiver emitted 0 frames"
            return res.frames[-1].ddp_px0, res.frames[-1].wire_px0

        # 1. Ambient Solid mode: RGB (200, 0, 0)
        captured.clear()
        eng.update_settings({"idle_mode": "solid", "solid_color": [200, 0, 0]})
        eng._run_idle_step()
        ddp_solid, wire_solid = _capture_mode_output()

        # 2. Sequencer solid clip: #c80000 = RGB (200, 0, 0)
        eng.plugins.enable("sequencer")
        eng.plugins.enable("effect_studio")
        seq_plugin = eng.plugins.get_active("sequencer")
        studio_plugin = eng.plugins.get_active("effect_studio")
        captured.clear()
        proj = SequenceProject(
            id="col_seq",
            name="ColorSeq",
            fps=40,
            duration_ms=1000.0,
            tracks=[TimelineTrack(id="t_all", target_id="all", target_kind="all", name="All")],
            clips=[
                TimelineClip(
                    id="c_red",
                    track_id="t_all",
                    layer=0,
                    start_ms=0.0,
                    end_ms=1000.0,
                    effect_type="solid",
                    palette=TimelinePalette(colors=["#c80000"] * 8, active=[0]),
                )
            ],
        )
        _, fseq_raw, _ = seq_plugin.manager.render_frame(proj, 50.0, eng.get_config())
        eng._send_fseq_frame(fseq_raw, master_clock_us() + 40_000, immediate=False)
        ddp_seq, wire_seq = _capture_mode_output()

        # 3. Home Custom Effect (pure shader returning R=200/255, G=0, B=0)
        captured.clear()
        red_eff = CustomEffectDef(
            id="test_pure_red",
            name="Pure Red Shader",
            layers=[
                EffectLayerDef(
                    id="l0",
                    name="Red",
                    source_kind="shader",
                    shader_code="def shade(ctx):\n    return (200.0 / 255.0, 0.0, 0.0)\n",
                )
            ],
        )
        studio_plugin.store.upsert_effect(red_eff)
        eng.update_settings({"idle_mode": "custom_effect", "custom_effect_id": "test_pure_red"})
        eng._run_idle_step()
        ddp_custom, wire_custom = _capture_mode_output()

        # ALL THREE must transmit identical logical RGB (C8 00 00) on DDP AND output identical physical GRB (00 C8 00)!
        assert ddp_solid == bytes([200, 0, 0]), f"Solid DDP mismatch: {ddp_solid.hex()}"
        assert ddp_seq == bytes([200, 0, 0]), f"Sequencer DDP mismatch: {ddp_seq.hex()}"
        assert ddp_custom == bytes([200, 0, 0]), f"Custom Effect double-swapped DDP: {ddp_custom.hex()}"
        assert wire_solid == wire_seq == wire_custom == bytes([0, 200, 0]), (
            f"Physical GRB mismatch: solid={wire_solid.hex()} seq={wire_seq.hex()} custom={wire_custom.hex()}"
        )
        eng.streamer.close()


def test_e2e_instant_off_0ms_physically_extinguishes_single_strip():
    """Verify Master Off with 0 ms power_off_ms transmits blackout frames and extinguishes C++ LEDs."""
    if not _get_sim_binary():
        return
    with tempfile.TemporaryDirectory() as tmp:
        eng = ShowEngine(base_dir=tmp)
        captured: List[Tuple[int, bytes]] = []
        _attach_udp_capture(eng, captured)

        ctrl = ControllerConfig(
            id="inst1",
            name="InstantOffNode",
            ip="192.168.0.92",
            enabled=True,
            fseq_start_channel=1,
            strips=[StripConfig(pin=16, count=4, strip_type="ws281x", color_order="GRB", start_channel=0, power=True)],
        )
        eng.upsert_controller(ctrl)
        eng.update_settings({
            "idle_mode": "solid",
            "solid_color": [240, 120, 60],
            "global_brightness": 255,
            "gamma": 1.0,
            "power_on_ms": 0,
            "power_off_ms": 0,
        })
        eng._fader._power["strip:inst1:0"] = 1.0
        eng._fader._slider["strip:inst1:0"] = 255.0
        eng._fader._slider["global_bri"] = 255.0

        # Run 2 ON ticks
        eng._run_idle_step()
        eng._run_idle_step()
        on_count = len(captured)
        assert on_count >= 2

        # Master Off (0 ms Instant Off -> single-strip controller flips enabled=False immediately!)
        eng.set_master_power(False)
        for _ in range(10):
            eng._run_idle_step()

        off_pkts = captured[on_count:]
        assert len(off_pkts) >= 3, f"Expected >= 3 blackout packets on 0 ms Instant Off, got {len(off_pkts)}"

        t0 = captured[0][0]
        t_end = captured[-1][0] + 250_000
        res = run_cpp_node_sim(
            frame_bytes=12,
            packets=captured,
            tick_start_us=t0,
            tick_end_us=t_end,
            tick_step_us=1_000,
        )
        assert len(res.frames) >= 2
        assert res.frames[0].max_byte >= 200, "Strip never turned ON before Master Off"
        assert res.frames[-1].max_byte == 0, f"Strip remained illuminated after 0 ms Instant Off: {res.frames[-1]}"
        eng.streamer.close()


def test_e2e_paused_show_seek_never_overwritten_by_stale_queued_frames():
    """Replay real ShowEngine packets into C++ DdpReceiver: paused seek to 3.0s stays at frame 120 forever."""
    if not _get_sim_binary():
        return
    with tempfile.TemporaryDirectory() as tmp:
        eng = ShowEngine(base_dir=tmp)
        captured: List[Tuple[int, bytes]] = []
        _attach_udp_capture(eng, captured)

        ctrl = ControllerConfig(
            id="sk1",
            name="SeekNode",
            ip="192.168.0.93",
            enabled=True,
            fseq_start_channel=1,
            strips=[StripConfig(pin=16, count=4, strip_type="ws281x", color_order="GRB", start_channel=0, power=True)],
        )
        eng.upsert_controller(ctrl)
        eng.update_settings({"lookahead_ms": 250, "av_offset_ms": 0, "global_brightness": 255, "gamma": 1.0})

        # 4.0s @ 40 FPS (step_ms = 25 ms, 160 frames): pixel 0 red == frame index (0..159)
        fseq_path = os.path.join(eng.fseq_dir, "seek_e2e.fseq")
        write_fseq_v2_zlib(
            fseq_path,
            12,
            40,
            lambda: (bytes([i & 0xFF, 0, 0]) * 4 for i in range(160)),
            frame_count=160,
            step_ms=25,
        )
        eng.upsert_show(ShowItem(id="sh_seek_e2e", name="SeekE2E", fseq_file="seek_e2e.fseq"))

        eng.start()
        try:
            eng.start_show("sh_seek_e2e", loop=False)
            time.sleep(0.32)  # Buffer ~10-20 future lookahead frames (frames 0..20)
            eng.set_paused(True)
            time.sleep(0.06)
            seek_mark_us = master_clock_us()
            eng.seek_show(3.0)  # Frame 120 (0x78)!
            time.sleep(0.12)
            eng.stop_show()
        finally:
            eng.stop()

        # Filter packets captured up to right before stop_show() so we observe the full paused-seek hold window
        # (Stop sends an explicit blackout after seek — keep everything up to 100 ms after seek_mark_us)
        seek_pkts = [(t, p) for (t, p) in captured if t <= seek_mark_us + 95_000]
        assert seek_pkts, "No packets captured during show playback + paused seek"

        # 1. Verify via REAL C++ DdpReceiver over +400 ms after seek (past all pre-pause queued timestamps!)
        res = run_cpp_node_sim(
            frame_bytes=12,
            packets=seek_pkts,
            tick_start_us=seek_pkts[0][0],
            tick_end_us=seek_mark_us + 450_000,
            tick_step_us=1_000,
        )
        post_seek = [f for f in res.frames if f.now_us >= seek_mark_us]
        frame_120_idx = next((i for i, f in enumerate(post_seek) if f.ddp_px0[0] == 120), None)
        assert frame_120_idx is not None, f"Frame 120 never displayed after paused seek! got={[f.ddp_px0[0] for f in post_seek]}"
        after_120 = post_seek[frame_120_idx:]
        reverted = [f.ddp_px0[0] for f in after_120 if f.ddp_px0[0] != 120]
        assert not reverted, f"Stale pre-pause frames overwrote paused seek frame 120: {reverted}"


def test_e2e_deterministic_jitter_reordering_and_packet_loss():
    """Verify multi-fragment DDP streams survive jitter/reordering intact and reject dropped fragments cleanly."""
    if not _get_sim_binary():
        return
    with tempfile.TemporaryDirectory() as tmp:
        eng = ShowEngine(base_dir=tmp)
        captured: List[Tuple[int, bytes]] = []
        _attach_udp_capture(eng, captured)

        # 3,600-ch controller (1,200 RGB LEDs -> 3 UDP fragments per frame, buf_cap=20)
        ctrl = ControllerConfig(
            id="net1",
            name="BigNetNode",
            ip="192.168.0.94",
            enabled=True,
            fseq_start_channel=1,
            strips=[StripConfig(pin=16, count=1200, strip_type="ws281x", color_order="GRB", start_channel=0, power=True)],
        )
        eng.upsert_controller(ctrl)

        # Emit 40 frames @ 50 FPS (20 ms step) with 120 ms lookahead (6 slots << 20 buf_cap)
        base_us = master_clock_us()
        t_start_ms = (base_us // 1000) + 120
        for i in range(40):
            val = 20 + i
            frame_bytes = bytes([val, (val + 5) & 0xFF, (val + 10) & 0xFF]) * 1200
            target_ms = (t_start_ms + i * 20) & 0xFFFFFFFF
            before_n = len(captured)
            eng.streamer.send_paced_frames(
                [(ctrl, frame_bytes)],
                target_ms=target_ms,
                brightness=255,
                gamma=1.0,
                pace_window_sec=0.0,
            )
            # Re-stamp send times cleanly onto a synthetic 20 ms sender grid for deterministic network simulation
            send_us = base_us + i * 20_000
            for k in range(before_n, len(captured)):
                captured[k] = (send_us + (k - before_n) * 400, captured[k][1])

        assert len(captured) == 40 * 3, f"Expected 120 UDP fragments (3/frame), got {len(captured)}"

        # Case A: 15 ms latency + +-10 ms jitter + 35% packet reordering, 0% packet loss
        # -> MUST display ALL 40 frames with ZERO incomplete/torn/late/overflow drops!
        reordered = apply_simulated_network(
            captured,
            seed=1337,
            base_latency_us=15_000,
            jitter_us=10_000,
            drop_rate=0.0,
            reorder_rate=0.35,
        )
        res_ok = run_cpp_node_sim(
            frame_bytes=3600,
            packets=reordered,
            tick_start_us=base_us,
            tick_end_us=base_us + 1_100_000,
            tick_step_us=1_000,
        )
        assert res_ok.stats["incomplete"] == 0, f"False incomplete under reordering: {res_ok.stats}"
        assert res_ok.stats["dropped_late"] == 0, f"Unexpected late drops: {res_ok.stats}"
        assert res_ok.stats["dropped_full"] == 0, f"Unexpected overflow drops: {res_ok.stats}"
        assert len(res_ok.frames) == 40, f"Expected all 40 frames displayed, got {len(res_ok.frames)}"

        # Case B: Deterministic 10% UDP fragment drop + jitter + reordering
        # -> MUST count incomplete frames AND NEVER display a torn/mixed frame!
        lossy = apply_simulated_network(
            captured,
            seed=2026,
            base_latency_us=15_000,
            jitter_us=8_000,
            drop_rate=0.10,
            reorder_rate=0.25,
        )
        res_loss = run_cpp_node_sim(
            frame_bytes=3600,
            packets=lossy,
            tick_start_us=base_us,
            tick_end_us=base_us + 1_100_000,
            tick_step_us=1_000,
        )
        assert res_loss.stats["incomplete"] > 0, f"Expected dropped fragments to be counted as incomplete: {res_loss.stats}"
        assert len(res_loss.frames) >= 20, f"Too few surviving frames under 10% fragment drop: {len(res_loss.frames)}"
        for fr in res_loss.frames:
            r, g, b = fr.ddp_px0[0], fr.ddp_px0[1], fr.ddp_px0[2]
            assert g == ((r + 5) & 0xFF) and b == ((r + 10) & 0xFF), f"Torn pixel leaked through: {fr}"
        eng.streamer.close()


def test_e2e_live_seek_no_oscillation_and_ambient_show_brightness_unity():
    """Verify live seeking advances monotonically without backward frame jumps (both FW >= 1.6.1
    and legacy FW 1.6.0), and verify Solid, Custom Effect, and FSEQ Show produce identical RGB
    bytes under global_brightness=200, strip.brightness=128, gamma=2.2."""
    from tetramanager.models import ControllerTelemetry, CustomEffectDef, EffectLayerDef, ShowItem

    # 1. Live seek @ 40 FPS to frame 120 through real compiled C++ DdpReceiver:
    #    MUST output monotonic 120 -> 121 -> 122 -> ... with ZERO backward jumps to 120!
    for fw_ver in ("1.6.4", "1.6.0"):
        with tempfile.TemporaryDirectory() as tmp:
            eng = ShowEngine(base_dir=tmp)
            captured: List[Tuple[int, bytes]] = []
            _attach_udp_capture(eng, captured)

            ctrl = ControllerConfig(
                id="ls1",
                name="LiveSeekNode",
                ip="192.168.0.95",
                enabled=True,
                fseq_start_channel=1,
                strips=[StripConfig(pin=16, count=4, strip_type="ws281x", color_order="GRB", start_channel=0, power=True)],
            )
            eng.upsert_controller(ctrl)
            eng.controllers._telemetry["ls1"] = ControllerTelemetry(id="ls1", online=True, fw=fw_ver)
            eng.update_settings({"lookahead_ms": 250, "av_offset_ms": 0, "global_brightness": 255, "gamma": 1.0})

            fseq_path = os.path.join(eng.fseq_dir, "live_seek.fseq")
            write_fseq_v2_zlib(
                fseq_path,
                12,
                40,
                lambda: (bytes([min(255, i), 0, 0]) * 4 for i in range(200)),
                frame_count=200,
                step_ms=25,
            )
            eng.upsert_show(ShowItem(id="sh_ls", name="LiveSeekShow", fseq_file="live_seek.fseq"))

            t0_us = master_clock_us()
            eng.start()
            try:
                eng.start_show("sh_ls", loop=False)
                time.sleep(0.18)  # Let lookahead buffer fill with frames ~0..15
                seek_start_us = master_clock_us()
                eng.seek_show(3.0)  # Live seek while PLAYING to 3.0s = frame 120!
                time.sleep(0.32)
                stop_us = master_clock_us()
                eng.stop_show()
            finally:
                eng.stop()

            # Exclude intentional stop_show() fade-out frames so we test only post-seek playback
            live_pkts = [(t, p) for (t, p) in captured if t < stop_us]
            res = run_cpp_node_sim(
                frame_bytes=12,
                packets=live_pkts,
                tick_start_us=t0_us,
                tick_end_us=stop_us + 300_000,
                tick_step_us=1_000,
                wire_time_us=300,
                interp_enabled=False,
            )
            post_seek_vals = [f.ddp_px0[0] for f in res.frames if f.now_us >= seek_start_us and f.ddp_px0[0] >= 118]
            assert len(post_seek_vals) >= 4, f"FW {fw_ver}: too few post-seek frames displayed: {post_seek_vals}"
            for a, b in zip(post_seek_vals, post_seek_vals[1:]):
                assert b >= a, f"FW {fw_ver}: live seek oscillated backward ({a} -> {b}) in {post_seek_vals}"

    # 2. Brightness & gamma pipeline unity across Solid, Custom Effect, and FSEQ Show playback:
    #    Red (255, 0, 0) at global_brightness=200, strip.brightness=128, gamma=2.2 -> IDENTICAL #640000!
    with tempfile.TemporaryDirectory() as tmp:
        eng = ShowEngine(base_dir=tmp)
        captured2: List[Tuple[int, bytes]] = []
        _attach_udp_capture(eng, captured2)

        ctrl = ControllerConfig(
            id="gam1",
            name="GammaNode",
            ip="192.168.0.96",
            enabled=True,
            fseq_start_channel=1,
            strips=[
                StripConfig(
                    pin=16, count=4, strip_type="ws281x", color_order="GRB", start_channel=0, power=True, brightness=128
                )
            ],
        )
        eng.upsert_controller(ctrl)
        eng.update_settings({"global_brightness": 200, "gamma": 2.2, "power_on_ms": 0, "power_off_ms": 0, "black_floor": 0.5})
        eng._fader.sync_slider("global_bri", 200.0)
        eng._fader.sync_power("pwr:strip:gam1:0", True)
        eng._fader.sync_slider("bri:strip:gam1:0", 128.0)

        # 2a. Solid mode
        eng.update_settings({"idle_mode": "solid", "solid_color": [255, 0, 0]})
        captured2.clear()
        eng._run_idle_step()
        res_solid = run_cpp_node_sim(
            frame_bytes=12,
            packets=captured2,
            tick_start_us=captured2[0][0],
            tick_end_us=captured2[-1][0] + 400_000,
        )
        solid_r = res_solid.frames[-1].ddp_px0[0]

        # 2b. Custom Effect mode (pure red shader)
        eff = CustomEffectDef(
            id="unity_red",
            name="UnityRed",
            target_fps=60,
            layers=[
                EffectLayerDef(
                    id="l1",
                    name="Red",
                    source_kind="shader",
                    shader_code="def shade(ctx):\n    return (1.0, 0.0, 0.0)\n",
                )
            ],
        )
        eng.plugins.enable("effect_studio")
        eng.plugins.get_active("effect_studio").store.upsert_effect(eff)
        eng.update_settings({"idle_mode": "custom_effect", "custom_effect_id": "unity_red"})
        captured2.clear()
        eng._run_idle_step()
        res_ce = run_cpp_node_sim(
            frame_bytes=12,
            packets=captured2,
            tick_start_us=captured2[0][0],
            tick_end_us=captured2[-1][0] + 400_000,
        )
        ce_r = res_ce.frames[-1].ddp_px0[0]

        # 2c. FSEQ Show playback mode
        captured2.clear()
        raw_red_fseq = bytes([255, 0, 0]) * 4
        eng._send_fseq_frame(raw_red_fseq, master_clock_us() + 40_000, immediate=True)
        res_fseq = run_cpp_node_sim(
            frame_bytes=12,
            packets=captured2,
            tick_start_us=captured2[0][0],
            tick_end_us=captured2[-1][0] + 200_000,
        )
        fseq_r = res_fseq.frames[-1].ddp_px0[0]

        assert solid_r == 100 and ce_r == 100 and fseq_r == 100, (
            f"Brightness/gamma mismatch! solid={solid_r}, custom_effect={ce_r}, fseq={fseq_r} (expected all 100 / 0x64)"
        )
        eng.streamer.close()


def run_all() -> None:
    test_e2e_color_order_solid_sequencer_and_custom_effect()
    test_e2e_instant_off_0ms_physically_extinguishes_single_strip()
    test_e2e_paused_show_seek_never_overwritten_by_stale_queued_frames()
    test_e2e_deterministic_jitter_reordering_and_packet_loss()
    test_e2e_live_seek_no_oscillation_and_ambient_show_brightness_unity()
    print("tests/test_e2e_wire_sim.py OK (5 tests)")


if __name__ == "__main__":
    run_all()
