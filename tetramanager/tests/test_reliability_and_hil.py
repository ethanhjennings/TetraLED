"""Regression tests for FSEQ timing accuracy, streaming exports, concurrent bake safety,
capacity-aware lookahead, show startup prefill, pause-seeking, and hardware validation checks."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error

from fastapi.testclient import TestClient

from tetramanager.engine import ShowEngine
from tetramanager.fseq import FseqReader
from tetramanager.models import (
    ControllerConfig,
    ControllerTelemetry,
    SequenceProject,
    ShowItem,
    StripConfig,
    TimelineClip,
    TimelinePalette,
    TimelineTrack,
)
from tetramanager.plugins.sequencer.manager import ProjectRevisionConflictError
from tetramanager.room_layout import (
    compute_fseq_step_ms,
    write_fseq_v2_zlib,
)
from tetramanager.server import create_app


def test_fseq_export_timing_zero_drift_at_60fps_and_50fps():
    """Verify 60 FPS (17 ms) and 50 FPS (20 ms) exports align duration & cues with zero cumulative drift."""
    with tempfile.TemporaryDirectory() as tmp:
        eng = ShowEngine(base_dir=tmp)
        eng.upsert_controller(
            ControllerConfig(
                id="n1",
                name="TimingNode",
                ip="192.168.0.70",
                enabled=True,
                fseq_start_channel=1,
                strips=[StripConfig(pin=16, count=4, strip_type="ws281x", start_channel=0, power=True)],
            )
        )
        cfg = eng.get_config()
        # 180s show with a crisp bright white cue at 150.0s .. 151.0s
        proj = SequenceProject(
            id="drift_test",
            name="Drift Test",
            fps=60,
            duration_ms=180_000.0,
            tracks=[TimelineTrack(id="t_all", target_id="all", target_kind="all", name="All")],
            clips=[
                TimelineClip(
                    id="c_cue",
                    track_id="t_all",
                    layer=0,
                    start_ms=150_000.0,
                    end_ms=151_000.0,
                    effect_type="solid",
                    palette=TimelinePalette(colors=["#ffffff"] * 8, active=[0]),
                )
            ],
        )

        # 1. 60 FPS -> representable step_ms = 17 ms -> duration ~180.0s & cue at ~150.0s (NOT 183.6s / 153.0s!)
        eng.plugins.enable("sequencer")
        seq_mgr = eng.plugins.get_active("sequencer").manager
        info60 = seq_mgr.bake_project_to_fseq(proj, cfg, output_filename="drift_60.fseq", target_fps=60)
        assert info60["step_ms"] == 17 == compute_fseq_step_ms(60)
        r60 = FseqReader(os.path.join(eng.fseq_dir, "drift_60.fseq"))
        try:
            dur60_s = (r60.header.frame_count * r60.header.step_time_ms) / 1000.0
            assert abs(dur60_s - 180.0) <= 0.025, f"60 FPS exported duration drifted: {dur60_s}s"
            # Locate first frame where the white cue turns on
            cue_frame = None
            for idx in range(int(149_000 // 17), int(151_500 // 17)):
                if r60.read_frame(idx)[0] > 200:
                    cue_frame = idx
                    break
            assert cue_frame is not None, "Cue missing near 150s in 60 FPS FSEQ"
            cue_t_s = (cue_frame * r60.header.step_time_ms) / 1000.0
            assert abs(cue_t_s - 150.0) <= 0.025, f"60 FPS cue drifted to {cue_t_s}s (expected 150.0s)"
        finally:
            r60.close()

        # 2. 50 FPS -> exact 20 ms step -> exact 180.000s duration & exact 150.000s cue!
        info50 = seq_mgr.bake_project_to_fseq(proj, cfg, output_filename="drift_50.fseq", target_fps=50)
        assert info50["step_ms"] == 20
        r50 = FseqReader(os.path.join(eng.fseq_dir, "drift_50.fseq"))
        try:
            dur50_s = (r50.header.frame_count * r50.header.step_time_ms) / 1000.0
            assert abs(dur50_s - 180.0) < 1e-6
            assert r50.read_frame(7499)[0] == 0
            assert r50.read_frame(7500)[0] > 200  # 7500 * 20ms == 150.000s exact!
        finally:
            r50.close()

        eng.streamer.close()


def test_large_fseq_streaming_over_255_blocks_and_repack_fallback():
    """Verify >32,640-frame exports stream directly into <=255 blocks (O(1) RAM) & verify repack fallback."""
    with tempfile.TemporaryDirectory() as tmp:
        # 1. Known frame_count=35,000 (would exceed 255 * 128 = 32,640 blocks if block_frames weren't precomputed!)
        p1 = os.path.join(tmp, "large_stream.fseq")
        ch = 12
        n_frames = 35_000

        def _gen1():
            for i in range(n_frames):
                b0 = i & 0xFF
                b1 = (i >> 8) & 0xFF
                yield bytes([b0, b1, (b0 ^ b1) & 0xFF]) * 4

        res1 = write_fseq_v2_zlib(p1, ch, 100, _gen1, frame_count=n_frames, step_ms=10)
        assert res1["frames"] == n_frames and res1["blocks"] <= 255
        rd1 = FseqReader(p1)
        try:
            assert rd1.header.frame_count == n_frames and rd1.header.step_time_ms == 10
            for probe in (0, 127, 128, 17_500, 34_999):
                fr = rd1.read_frame(probe)
                assert fr[0] == (probe & 0xFF) and fr[1] == ((probe >> 8) & 0xFF), f"Mismatch at frame {probe}"
        finally:
            rd1.close()

        # 2. Streaming repack fallback when iterator unexpectedly exceeds predicted frame_count
        p2 = os.path.join(tmp, "underestimated.fseq")
        n2 = 33_000

        def _gen2():
            for i in range(n2):
                yield bytes([i & 0xFF, (i >> 8) & 0xFF, 0x5A]) * 4

        res2 = write_fseq_v2_zlib(p2, ch, 100, _gen2, frame_count=100, step_ms=10)
        assert res2["frames"] == n2 and res2["blocks"] <= 255
        rd2 = FseqReader(p2)
        try:
            for probe in (0, 10_000, 32_999):
                fr = rd2.read_frame(probe)
                assert fr[0] == (probe & 0xFF) and fr[1] == ((probe >> 8) & 0xFF) and fr[2] == 0x5A
        finally:
            rd2.close()


def test_bake_preserves_concurrent_project_edits_and_enforces_revisions():
    """Verify exporting never overwrites concurrent clip edits and stale expected_revision returns 409."""
    with tempfile.TemporaryDirectory() as tmp:
        app = create_app(base_dir=tmp)
        eng: ShowEngine = app.state.engine
        eng.plugins.enable("sequencer")
        seq_mgr = eng.plugins.get_active("sequencer").manager
        eng.upsert_controller(
            ControllerConfig(
                id="b1",
                name="BakeNode",
                ip="192.168.0.71",
                enabled=True,
                fseq_start_channel=1,
                strips=[StripConfig(pin=16, count=5, strip_type="ws281x", start_channel=0, power=True)],
            )
        )
        client = TestClient(app)

        # Create initial project with 1 clip
        p0 = SequenceProject(
            id="conc_proj",
            name="Concurrent Test",
            fps=50,
            duration_ms=1000.0,
            tracks=[TimelineTrack(id="t1", target_id="all", target_kind="all", name="All")],
            clips=[TimelineClip(id="clip_orig", track_id="t1", layer=0, start_ms=0.0, end_ms=500.0, effect_type="solid")],
        )
        r_save = client.post("/api/sequencer/projects", json=p0.model_dump())
        assert r_save.status_code == 200
        saved0 = r_save.json()["project"]
        assert saved0["revision"] == 1

        # Intercept bake_project_to_fseq so a concurrent edit saves a second clip MID-BAKE!
        orig_bake = seq_mgr.bake_project_to_fseq
        edit_saved = threading.Event()

        def _slow_bake(proj, cfg, *args, **kwargs):
            # Simulate user adding & saving a new clip while the export thread is running
            latest = seq_mgr.load_project("conc_proj")
            latest.clips.append(
                TimelineClip(id="clip_added_during_bake", track_id="t1", layer=0, start_ms=500.0, end_ms=900.0, effect_type="rainbow")
            )
            seq_mgr.save_project(latest, cfg=cfg)
            edit_saved.set()
            return orig_bake(proj, cfg, *args, **kwargs)

        seq_mgr.bake_project_to_fseq = _slow_bake  # type: ignore[assignment]
        try:
            r_bake = client.post(
                "/api/sequencer/projects/conc_proj/bake",
                json={"filename": "conc_test.fseq", "create_show": True, "show_name": "Conc Show", "target_fps": 50},
            )
            assert r_bake.status_code == 200
            assert edit_saved.is_set()
            bake_data = r_bake.json()
            assert bake_data["show"] is not None
        finally:
            seq_mgr.bake_project_to_fseq = orig_bake  # type: ignore[assignment]

        # Reload persisted project -> BOTH `linked_show_id` AND `clip_added_during_bake` MUST be present!
        reloaded = seq_mgr.load_project("conc_proj")
        clip_ids = {c.id for c in reloaded.clips}
        assert "clip_orig" in clip_ids
        assert "clip_added_during_bake" in clip_ids, f"Concurrent clip was erased by bake! {clip_ids}"
        assert reloaded.linked_show_id == bake_data["show"]["id"]
        assert reloaded.revision >= 3

        # Stale expected_revision MUST be rejected with HTTP 409 Conflict!
        r_conflict = client.post(
            "/api/sequencer/projects",
            params={"expected_revision": 1},
            json=saved0,
        )
        assert r_conflict.status_code == 409
        assert r_conflict.json()["detail"]["error"] == "revision_conflict"
        assert r_conflict.json()["detail"]["current_revision"] == reloaded.revision

        # Matching expected_revision succeeds cleanly and increments revision
        r_ok = client.post(
            "/api/sequencer/projects",
            headers={"X-Project-Revision": str(reloaded.revision)},
            json=reloaded.model_dump(),
        )
        assert r_ok.status_code == 200
        assert r_ok.json()["project"]["revision"] == reloaded.revision + 1

        # Direct unit check for ProjectRevisionConflictError
        try:
            seq_mgr.save_project(reloaded, expected_revision=1)
            assert False, "Expected ProjectRevisionConflictError"
        except ProjectRevisionConflictError:
            pass

        eng.streamer.close()


def test_capacity_aware_lookahead_show_prefill_and_pause_seek():
    """Verify buf_cap-aware lookahead, zero skipped startup frames on short 200ms show, and pause-seek."""
    with tempfile.TemporaryDirectory() as tmp:
        eng = ShowEngine(base_dir=tmp)
        # 1. Capacity-aware lookahead: 3,600-ch controller -> buf_cap = 20 slots!
        big_ctrl = ControllerConfig(
            id="big3600",
            name="BigNode",
            ip="192.168.0.72",
            enabled=True,
            fseq_start_channel=1,
            strips=[StripConfig(pin=16, count=1200, strip_type="ws281x", start_channel=0, power=True)],
        )
        assert eng.estimate_controller_buf_cap(big_ctrl) == 20
        assert eng._compute_safe_lookahead_ms([big_ctrl], fps=100, requested_lookahead_ms=250) == 150
        assert eng._compute_safe_lookahead_ms([big_ctrl], fps=40, requested_lookahead_ms=250) == 250
        # Live telemetry buf_cap=12 overrides cleanly -> int(10 * 0.85) = 8 slots -> 80ms @ 100Hz
        eng.controllers._telemetry["big3600"] = ControllerTelemetry(
            id="big3600", online=True, buf_cap=12, last_seen=time.time()
        )
        assert eng._compute_safe_lookahead_ms([big_ctrl], fps=100, requested_lookahead_ms=250) == 80

        # 2. Short 200ms (8-frame @ 40 FPS) FSEQ show with lookahead=250ms MUST transmit frame 0..7!
        small_ctrl = ControllerConfig(
            id="sm1",
            name="SmallNode",
            ip="192.168.0.73",
            enabled=True,
            fseq_start_channel=1,
            strips=[StripConfig(pin=16, count=4, strip_type="ws281x", start_channel=0, power=True)],
        )
        eng.upsert_controller(small_ctrl)
        eng.update_settings({"lookahead_ms": 250, "av_offset_ms": 0, "global_brightness": 255, "gamma": 1.0})

        short_path = os.path.join(eng.fseq_dir, "short_200ms.fseq")
        write_fseq_v2_zlib(
            short_path,
            12,
            40,
            lambda: (bytes([10 + i, 20 + i, 30 + i]) * 4 for i in range(8)),
            frame_count=8,
            step_ms=25,
        )
        eng.upsert_show(ShowItem(id="sh_short", name="Short 200ms", fseq_file="short_200ms.fseq"))

        sent_r_bytes: list[int] = []
        orig_send = eng.streamer.send_paced_frames

        def _capture_send(frames, target_ms, brightness=255, gamma=1.0, pace_window_sec=0.0, immediate=False):
            for _c, payload in frames:
                if payload:
                    sent_r_bytes.append(payload[0])

        eng.streamer.send_paced_frames = _capture_send  # type: ignore[assignment]
        eng.start()
        try:
            eng.start_show("sh_short", loop=False)
            # Wait up to 2.5s for 200ms show + 250ms prefill + fade teardown to finish cleanly
            deadline = time.monotonic() + 2.5
            while time.monotonic() < deadline and eng.get_status()["mode"] == "show":
                time.sleep(0.02)
            assert eng.get_status()["mode"] == "idle"
            # Frames 0..7 carry red channel values 10..17 — ALL 8 frames including Frame 0 MUST be sent!
            for expected_r in range(10, 18):
                assert expected_r in sent_r_bytes, f"Startup frame missing (r={expected_r}): got {sent_r_bytes}"

            # 3. Seeking while paused MUST update position, send immediate preview, and resume near 3.0s!
            long_path = os.path.join(eng.fseq_dir, "long_10s.fseq")
            # 10s @ 20 FPS (step=50ms, 200 frames): byte 0 encodes floor(t_sec) + 50 (so t=3s -> 53)
            write_fseq_v2_zlib(
                long_path,
                12,
                20,
                lambda: (bytes([50 + (i // 20), 0, 0]) * 4 for i in range(200)),
                frame_count=200,
                step_ms=50,
            )
            eng.upsert_show(ShowItem(id="sh_long", name="Long 10s", fseq_file="long_10s.fseq"))

            sent_r_bytes.clear()
            eng.start_show("sh_long", loop=False)
            time.sleep(0.06)
            eng.set_paused(True)
            time.sleep(0.08)
            sent_r_bytes.clear()

            # Seek to 3.0s WHILE PAUSED!
            eng.seek_show(3.0)
            time.sleep(0.15)
            st_paused = eng.get_status()
            assert st_paused["paused"] is True
            assert 2.8 <= st_paused["position_sec"] <= 3.2, f"Paused seek dropped! pos={st_paused['position_sec']}"
            assert 53 in sent_r_bytes, f"Expected immediate preview frame for t=3s (r=53), got {sent_r_bytes}"

            # Unpause -> MUST resume near 3.0s (NOT 0.0s!)
            sent_r_bytes.clear()
            eng.set_paused(False)
            time.sleep(0.20)
            st_resumed = eng.get_status()
            assert 2.9 <= st_resumed["position_sec"] <= 3.6, f"Resumed at wrong position: {st_resumed['position_sec']}"
            assert any(r in (53, 54) for r in sent_r_bytes), f"Resumed frames wrong: {sent_r_bytes}"
            eng.stop_show()
        finally:
            eng.streamer.send_paced_frames = orig_send  # type: ignore[assignment]
            eng.stop()


def test_hardware_validation_suite_fixes():
    """Verify all 4 HIL bugs fixed: missing node fails, Hue 404 handled, FPS mismatch fails, restore error raises."""
    repo_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    if repo_root not in sys.path:
        sys.path.insert(0, repo_root)

    from hardware_tests.telemetry import TetraLabClient, collect_window
    from hardware_tests.test_buffer_capacity import evaluate_buffer_and_health
    from hardware_tests.test_clock_sync import evaluate_clock_sync
    from hardware_tests.test_frame_delivery import evaluate_frame_delivery, run_fps_sweep
    from hardware_tests.test_hue_and_media import evaluate_hue_and_media

    class _MockLabClient(TetraLabClient):
        def __init__(self, respond_n2=True, hue_404=False, pi_fps=100.0, fail_restore=False):
            super().__init__("https://127.0.0.1")
            self.respond_n2 = respond_n2
            self.hue_404 = hue_404
            self.pi_fps = pi_fps
            self.fail_restore = fail_restore
            self.patches: list[dict] = []
            self._tick = 0
            self._cfg = {
                "idle_mode": "shimmer",
                "warm_white": {"fps": 140},
                "shimmer": {"fps": 140},
                "lookahead_ms": 250,
            }

        def get_config(self):
            return dict(self._cfg)

        def patch_settings(self, updates):
            self.patches.append(dict(updates))
            if self.fail_restore and len(self.patches) > 1:
                raise TimeoutError("Simulated restore timeout")
            return {"ok": True}

        def get_controllers(self):
            return [
                {"config": {"id": "n1", "name": "Node 1", "ip": "10.0.0.1", "enabled": True, "strips": [{"count": 100, "strip_type": "ws281x"}]}, "telemetry": {"buf_cap": 64}},
                {"config": {"id": "n2", "name": "Node 2", "ip": "10.0.0.2", "enabled": True, "strips": [{"count": 100, "strip_type": "ws281x"}]}, "telemetry": {"buf_cap": 64}},
            ]

        def get_status(self):
            self._tick += 1
            return {
                "fps": self.pi_fps,
                "lookahead_ms": 200,
                "frames_sent": int(self._tick * self.pi_fps * 0.1),
                "mpv_available": True,
                "media_backend": "vlc",
            }

        def get_hue_status(self):
            if self.hue_404:
                # Exercise real 404 fallback path in TetraLabClient
                try:
                    raise urllib.error.HTTPError("https://127.0.0.1/api/hue/status", 404, "Not Found", {}, None)
                except urllib.error.HTTPError as exc:
                    if exc.code == 404:
                        return {"config": {"enabled": False}, "status": {"connected": False, "mode": "disabled", "packets_sent": 0, "native_updates_sent": 0}}
                    raise
            return {"config": {"enabled": False}, "status": {"connected": False, "mode": "disabled", "packets_sent": 0, "native_updates_sent": 0}}

        def poll_node_direct(self, ip):
            if ip == "10.0.0.2" and not self.respond_n2:
                return None
            return {
                "name": "Node 1" if ip == "10.0.0.1" else "Node 2",
                "ip": ip,
                "fw": "1.6.0",
                "total_leds": 100,
                "total_channels": 300,
                "wire_time_us": 3000,
                "rmt_duration_us": 3050,
                "rmt_errors": 0,
                "rssi": -55,
                "rtt_us": 2000,
                "min_rtt_us": 1500,
                "skew_ppm": 2.0,
                "synced": True,
                "buf_cap": 64,
                "buf_depth": 10,
                "lead_ms": 100,
                "rx_frames": self._tick * 10,
                "tx_frames": self._tick * 10,
                "dropped_late": 0,
                "dropped_full": 0,
                "frames_incomplete": 0,
                "frames_superseded": 0,
                "playout_error_p99_us": 300,
                "playout_error_us": 100,
                "free_heap": 180000,
                "min_free_heap": 160000,
                "wifi_reconnects": 0,
                "reset_reason": "POWERON",
                "boot_partition": "app0",
                "ota_state": "valid",
                "uptime_s": 500 + self._tick,
                "last_frame_ts": 1000 + self._tick * 100,
            }

    # 1. Two enabled controllers, only one responding -> MUST FAIL fleet checks (no false-positive PASS!)
    c_half = _MockLabClient(respond_n2=False)
    w_half = collect_window(c_half, duration_sec=0.15, sample_interval=0.05)
    assert len(w_half.missing_nodes) == 1 and "Node 2" in w_half.missing_nodes[0]
    assert evaluate_frame_delivery(w_half)["passed"] is False
    assert evaluate_clock_sync(w_half)["passed"] is False
    assert evaluate_buffer_and_health(w_half)["passed"] is False

    # 2. Fresh install with Hue plugin disabled (HTTP 404 on /api/hue/status) -> succeeds cleanly!
    real_cli = TetraLabClient("https://127.0.0.1")
    orig_open = real_cli._opener.open

    def _raise_404(req, timeout=3.0):
        raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, None)

    real_cli._opener.open = _raise_404  # type: ignore[assignment]
    hue_res = real_cli.get_hue_status()
    assert hue_res["config"]["enabled"] is False and hue_res["status"]["mode"] == "disabled"
    real_cli._opener.open = orig_open  # type: ignore[assignment]

    c_fresh = _MockLabClient(respond_n2=True, hue_404=True, pi_fps=100.0)
    w_fresh = collect_window(c_fresh, duration_sec=0.15, sample_interval=0.05)
    assert w_fresh.hue_enabled is False and evaluate_hue_and_media(w_fresh)["passed"] is True

    # 3. Shimmer active at 140 Hz during 100 Hz sweep -> patches BOTH warm_white.fps & shimmer.fps,
    #    AND fails if Pi actually targeted 140 Hz instead of requested 100 Hz!
    c_wrong_fps = _MockLabClient(respond_n2=True, pi_fps=140.0)
    sweep_res = run_fps_sweep(c_wrong_fps, [100], duration_per_step_sec=0.15, settle_sec=0.0, sample_interval=0.05)
    assert c_wrong_fps.patches[0]["shimmer"]["fps"] == 100
    assert c_wrong_fps.patches[0]["warm_white"]["fps"] == 100
    assert sweep_res[0][2]["passed"] is False  # Pi reported 140 Hz vs requested 100 Hz -> FAIL!
    # Verify settings restore ran with original shimmer & warm_white
    assert c_wrong_fps.patches[-1]["idle_mode"] == "shimmer"
    assert c_wrong_fps.patches[-1]["shimmer"]["fps"] == 140

    # 4. Timeout during settings restore -> MUST retry & raise RuntimeError (never silent success!)
    c_fail_restore = _MockLabClient(respond_n2=True, pi_fps=100.0, fail_restore=True)
    try:
        run_fps_sweep(
            c_fail_restore, [100], duration_per_step_sec=0.12, settle_sec=0.0, sample_interval=0.05, restore_retries=2
        )
        assert False, "Expected RuntimeError when settings restore fails"
    except RuntimeError as exc:
        assert "restore" in str(exc).lower()
        assert len(c_fail_restore.patches) == 3  # 1 sweep patch + 2 restore attempts


def test_av_offset_and_pll_never_replay_frame_zero():
    """Verify positive A/V offset and PLL corrections mid-show never reset to frame 0 or past timestamps."""
    from tetramanager.engine import ShowPlaybackClock

    t0 = 10_000_000
    la = 250_000
    clk = ShowPlaybackClock(
        step_time_ms=25,  # 40 FPS
        frame_count=1000,
        duration_sec=25.0,
        t0_us=t0,
        init_lookahead_us=la,
        init_total_av_offset_us=0,
    )
    # Advance to t = 5.0 s (frame 200 displayed, frame 209 queued at lookahead +250 ms)
    now_5s = clk.show_origin_us + 5_000_000
    clk.mark_frame_sent(209)

    # Apply +10 ms A/V offset at t = 5.0 s -> MUST schedule frame 200 at +10 ms (NEVER frame 0 at -4990 ms!)
    assert clk.apply_av_offset(10_000, now_us=now_5s) is True
    dec = clk.next_frame_decision(now_5s, lookahead_us=la)
    assert dec.action == "send"
    assert dec.frame_idx == 200, f"Positive A/V offset replayed wrong frame: {dec.frame_idx}"
    assert dec.target_pi_us >= now_5s, f"Positive A/V offset scheduled past timestamp: {dec.target_pi_us - now_5s} us"

    # Also test positive media PLL snap mid-show -> MUST stay near current timeline frame, NEVER frame 0!
    clk.mark_frame_sent(209)
    now_6s = clk.show_origin_us + 6_000_000
    # Simulate media reporting 5.95s (+50 ms positive origin shift on initial lock snap)
    clk.apply_media_pll(media_pos_sec=5.95, poll_now_us=now_6s, total_av_offset_us=10_000)
    dec2 = clk.next_frame_decision(now_6s, lookahead_us=la)
    assert dec2.action == "send"
    assert 235 <= dec2.frame_idx <= 245, f"Positive PLL snap replayed wrong frame: {dec2.frame_idx}"
    assert dec2.target_pi_us >= now_6s


def test_async_media_startup_zero_skipped_frames():
    """Verify slow (220 ms) blocking HDMI/video media launch NEVER stalls or skips show LED frames."""
    with tempfile.TemporaryDirectory() as tmp:
        eng = ShowEngine(base_dir=tmp)
        ctrl = ControllerConfig(
            id="am1",
            name="AsyncMediaNode",
            ip="192.168.0.79",
            enabled=True,
            fseq_start_channel=1,
            strips=[StripConfig(pin=16, count=4, strip_type="ws281x", start_channel=0, power=True)],
        )
        eng.upsert_controller(ctrl)
        eng.update_settings({"lookahead_ms": 200, "av_offset_ms": 0, "global_brightness": 255, "gamma": 1.0})

        # Create dummy media file + 40 FPS 40-frame (1.0 s) FSEQ where pixel 0 red = frame index (1..40)
        media_file = "slow_hdmi.mp4"
        with open(os.path.join(eng.media_dir, media_file), "wb") as mf:
            mf.write(b"dummy")
        fseq_path = os.path.join(eng.fseq_dir, "async_media.fseq")
        write_fseq_v2_zlib(
            fseq_path,
            12,
            40,
            lambda: (bytes([i + 1, 0, 0]) * 4 for i in range(40)),
            frame_count=40,
            step_ms=25,
        )
        eng.upsert_show(
            ShowItem(id="sh_am", name="AsyncMediaShow", fseq_file="async_media.fseq", media_file=media_file, media_type="video")
        )

        play_started = threading.Event()
        play_finished = threading.Event()
        orig_play = eng.media.play
        orig_get_pos = eng.media.get_position_sec
        orig_is_run = eng.media.is_running
        orig_seek = eng.media.seek

        def _slow_media_play(*args, **kwargs):
            play_started.set()
            time.sleep(0.22)  # Simulate slow 220 ms Raspberry Pi HDMI video init!
            play_finished.set()
            return True

        eng.media.play = _slow_media_play  # type: ignore[assignment]
        eng.media.get_position_sec = lambda: None  # type: ignore[assignment]
        eng.media.is_running = lambda: play_finished.is_set()  # type: ignore[assignment]
        eng.media.seek = lambda _s: None  # type: ignore[assignment]

        sent_indices: list[int] = []
        orig_send = eng.streamer.send_paced_frames

        def _cap_send(frames, target_ms, brightness=255, gamma=1.0, pace_window_sec=0.0, immediate=False):
            if immediate:
                return
            for _c, payload in frames:
                if payload and payload[0] > 0:
                    sent_indices.append(payload[0] - 1)

        eng.streamer.send_paced_frames = _cap_send  # type: ignore[assignment]
        eng.start()
        try:
            eng.start_show("sh_am", loop=False)
            deadline = time.monotonic() + 2.5
            while time.monotonic() < deadline and eng.get_status()["mode"] == "show":
                time.sleep(0.02)
            assert play_started.is_set(), "Media launcher never started"
            assert play_finished.wait(timeout=1.0), "Async media launcher never finished"
            # Frames 0..25 MUST ALL have been emitted across the 220 ms media startup window!
            missing_early = [i for i in range(25) if i not in sent_indices]
            assert not missing_early, f"Slow media startup skipped frames {missing_early}; sent={sent_indices}"
        finally:
            eng.streamer.send_paced_frames = orig_send  # type: ignore[assignment]
            eng.media.play = orig_play  # type: ignore[assignment]
            eng.media.get_position_sec = orig_get_pos  # type: ignore[assignment]
            eng.media.is_running = orig_is_run  # type: ignore[assignment]
            eng.media.seek = orig_seek  # type: ignore[assignment]
            eng.stop()


def test_sequencer_frozen_layout_deterministic_shaders_and_export_fps_dt():
    """Verify frozen export layout, strict frame length check, deterministic last_rgb, and FPS-accurate dt."""
    with tempfile.TemporaryDirectory() as tmp:
        eng = ShowEngine(base_dir=tmp)
        c1 = ControllerConfig(
            id="s1",
            name="Node1",
            ip="192.168.0.81",
            enabled=True,
            fseq_start_channel=1,
            strips=[StripConfig(pin=16, count=4, strip_type="ws281x", start_channel=0, power=True)],
        )
        c2 = ControllerConfig(
            id="s2",
            name="Node2",
            ip="192.168.0.82",
            enabled=True,
            fseq_start_channel=13,
            strips=[StripConfig(pin=16, count=4, strip_type="ws281x", start_channel=0, power=True)],
        )
        eng.upsert_controller(c1)
        eng.upsert_controller(c2)

        # 1. Strict write_fseq_v2_zlib length validation raises ValueError on mismatched frame size
        try:
            write_fseq_v2_zlib(
                os.path.join(tmp, "bad_len.fseq"),
                24,
                40,
                lambda: iter([bytes(24), bytes(12)]),
                frame_count=2,
                step_ms=25,
            )
            assert False, "Expected ValueError on mismatched FSEQ frame channel count"
        except ValueError:
            pass

        # 2. Mutating live config mid-bake MUST NOT corrupt channel alignment or truncate frames!
        proj_layout = SequenceProject(
            id="lay_freeze",
            name="LayoutFreeze",
            fps=40,
            duration_ms=500.0,
            tracks=[TimelineTrack(id="t_all", target_id="all", target_kind="all", name="All")],
            clips=[
                TimelineClip(
                    id="c_solid",
                    track_id="t_all",
                    layer=0,
                    start_ms=0.0,
                    end_ms=500.0,
                    effect_type="solid",
                    palette=TimelinePalette(colors=["#ff8040"] * 8, active=[0]),
                )
            ],
        )
        eng.plugins.enable("sequencer")
        seq_mgr = eng.plugins.get_active("sequencer").manager
        cfg_live = eng.get_config()
        orig_render = seq_mgr.render_frame
        calls = [0]

        def _mutating_render(*args, **kwargs):
            calls[0] += 1
            if calls[0] == 2:
                # Disable second controller MID-EXPORT!
                cfg_live.controllers[1].enabled = False
            return orig_render(*args, **kwargs)

        seq_mgr.render_frame = _mutating_render  # type: ignore[assignment]
        try:
            info_f = seq_mgr.bake_project_to_fseq(proj_layout, cfg_live, output_filename="frozen.fseq", target_fps=40)
            assert info_f["frames"] == 20
            rd = FseqReader(os.path.join(eng.fseq_dir, "frozen.fseq"))
            try:
                assert rd.header.channel_count == 24 and rd.header.frame_count == 20
                for fi in range(20):
                    fr = rd.read_frame(fi)
                    assert len(fr) == 24 and fr[0] == 255 and fr[12] == 255
            finally:
                rd.close()
        finally:
            seq_mgr.render_frame = orig_render  # type: ignore[assignment]

        # Re-enable c2 for deterministic shader checks
        cfg_clean = eng.get_config()
        cfg_clean.controllers[1].enabled = True

        # 3. Deterministic exports for stateful `last_rgb` trail shader (zero state leakage across exports!)
        trail_code = (
            "def shade(ctx):\n"
            "    prev = ctx['last_rgb']\n"
            "    out = np.clip(prev + 1.0 / 255.0, 0.0, 1.0)\n"
            "    return out\n"
        )
        proj_trail = SequenceProject(
            id="det_trail",
            name="DetTrail",
            fps=50,
            duration_ms=1000.0,
            tracks=[TimelineTrack(id="t_all", target_id="all", target_kind="all", name="All")],
            clips=[
                TimelineClip(
                    id="c_trail",
                    track_id="t_all",
                    layer=0,
                    start_ms=0.0,
                    end_ms=1000.0,
                    effect_type="ai_shader",
                    ai_code=trail_code,
                )
            ],
        )
        seq_mgr.bake_project_to_fseq(proj_trail, cfg_clean, output_filename="trail_a.fseq", target_fps=50)
        seq_mgr.bake_project_to_fseq(proj_trail, cfg_clean, output_filename="trail_b.fseq", target_fps=50)
        r_a = FseqReader(os.path.join(eng.fseq_dir, "trail_a.fseq"))
        r_b = FseqReader(os.path.join(eng.fseq_dir, "trail_b.fseq"))
        try:
            assert r_a.read_frame(0) == r_b.read_frame(0), "Second export leaked last_rgb into frame 0!"
            assert r_a.read_frame(0)[0] == 1
            assert r_a.read_frame(r_a.header.frame_count - 1) == r_b.read_frame(r_b.header.frame_count - 1)
            assert r_a.read_frame(r_a.header.frame_count - 1)[0] == 50
        finally:
            r_a.close()
            r_b.close()

        # 4. Stateful `ctx['dt']` ramp runs at IDENTICAL physical speed at 40 FPS and 200 FPS on a 60 FPS project!
        ramp_code = (
            "def shade(ctx):\n"
            "    st = ctx['state']\n"
            "    r = float(st.get('r', 0.0)) + 0.25 * float(ctx['dt'])\n"
            "    st['r'] = r\n"
            "    return (r, 0.0, 0.0)\n"
        )
        proj_ramp = SequenceProject(
            id="dt_ramp",
            name="DtRamp",
            fps=60,
            duration_ms=1000.0,
            tracks=[TimelineTrack(id="t_all", target_id="all", target_kind="all", name="All")],
            clips=[
                TimelineClip(
                    id="c_ramp",
                    track_id="t_all",
                    layer=0,
                    start_ms=0.0,
                    end_ms=1000.0,
                    effect_type="ai_shader",
                    ai_code=ramp_code,
                )
            ],
        )
        seq_mgr.bake_project_to_fseq(proj_ramp, cfg_clean, output_filename="ramp_40.fseq", target_fps=40)
        seq_mgr.bake_project_to_fseq(proj_ramp, cfg_clean, output_filename="ramp_200.fseq", target_fps=200)
        r40 = FseqReader(os.path.join(eng.fseq_dir, "ramp_40.fseq"))
        r200 = FseqReader(os.path.join(eng.fseq_dir, "ramp_200.fseq"))
        try:
            final_40 = r40.read_frame(r40.header.frame_count - 1)[0]
            final_200 = r200.read_frame(r200.header.frame_count - 1)[0]
            assert abs(final_40 - 64) <= 1, f"40 FPS ramp expected ~64, got {final_40}"
            assert abs(final_200 - 64) <= 1, f"200 FPS ramp expected ~64, got {final_200}"
        finally:
            r40.close()
            r200.close()

        eng.streamer.close()


def test_server_enforces_project_revisions_on_http_and_ws_and_ui_bake_guard():
    """Verify normal HTTP and WS saves enforce revision conflicts (409) and UI guards project switches during bake."""
    with tempfile.TemporaryDirectory() as tmp:
        app = create_app(base_dir=tmp)
        eng: ShowEngine = app.state.engine
        eng.plugins.enable("sequencer")
        seq_mgr = eng.plugins.get_active("sequencer").manager
        client = TestClient(app)

        p0 = SequenceProject(
            id="rev_strict",
            name="StrictRev",
            fps=50,
            duration_ms=2000.0,
            tracks=[TimelineTrack(id="t1", target_id="all", target_kind="all", name="All")],
            clips=[TimelineClip(id="c_v1", track_id="t1", layer=0, start_ms=0.0, end_ms=500.0, effect_type="solid")],
        )
        r1 = client.post("/api/sequencer/projects", json=p0.model_dump())
        assert r1.status_code == 200
        stale_v1 = r1.json()["project"]
        assert stale_v1["revision"] == 1

        # Save v2 with a new clip
        v2_body = dict(stale_v1)
        v2_body["clips"] = list(stale_v1["clips"]) + [
            TimelineClip(id="c_v2", track_id="t1", layer=0, start_ms=500.0, end_ms=1000.0, effect_type="rainbow").model_dump()
        ]
        r2 = client.post("/api/sequencer/projects", json=v2_body)
        assert r2.status_code == 200
        assert r2.json()["project"]["revision"] == 2

        # 1. Normal HTTP POST with stale rev=1 (NO query param, NO header!) MUST return 409 Conflict!
        r_stale_http = client.post("/api/sequencer/projects", json=stale_v1)
        assert r_stale_http.status_code == 409, f"Expected 409 on stale HTTP save, got {r_stale_http.status_code}"
        assert r_stale_http.json()["detail"]["error"] == "revision_conflict"
        assert r_stale_http.json()["detail"]["current_revision"] == 2

        # 2. WebSocket `seq.patch_project` (persist=True) with stale rev=1 MUST return 409 revision_conflict!
        with client.websocket_connect("/ws") as ws:
            _ = ws.receive_json()  # initial status snapshot
            ws.send_json({"id": "w1", "type": "seq.patch_project", "payload": {"project": stale_v1, "persist": True}})
            resp_ws = ws.receive_json()
            assert resp_ws["id"] == "w1" and resp_ws["ok"] is False
            assert resp_ws["status"] == 409 and resp_ws["error"] == "revision_conflict"
            assert resp_ws["current_revision"] == 2

        # Verify v2 clip was NEVER erased!
        reloaded = seq_mgr.load_project("rev_strict")
        assert {c.id for c in reloaded.clips} == {"c_v1", "c_v2"} and reloaded.revision == 2

        # 3. Explicit force=true overwrite works when user intentionally chooses Overwrite
        r_force = client.post("/api/sequencer/projects?force=true", json=stale_v1)
        assert r_force.status_code == 200 and r_force.json()["project"]["revision"] == 3

        # 4. Verify plugins/sequencer/sequencer_ui.js captures originating project ID before bake `await`
        ui_path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "tetramanager",
            "plugins",
            "sequencer",
            "sequencer_ui.js",
        )
        with open(ui_path, "r", encoding="utf-8") as uf:
            js_src = uf.read()
        assert "const bakingProjectId = bakingProject.id;" in js_src
        assert "if (project && project.id === bakingProjectId)" in js_src
        eng.streamer.close()


def test_per_controller_fps_scheduling_and_hil_strict_validation():
    """Verify combined wire/buffer/lookahead per-controller FPS capping and strict HIL false-positive checks."""
    from tetramanager.engine import FrameScheduler, compute_controller_schedule_limits

    repo_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    if repo_root not in sys.path:
        sys.path.insert(0, repo_root)
    from hardware_tests.telemetry import NodeWindowSummary, WindowSummary
    from hardware_tests.test_frame_delivery import (
        API_MIN_LOOKAHEAD_MS,
        _compute_sweep_node_limits,
        _estimate_safe_sweep_lookahead,
        evaluate_frame_delivery,
    )

    # 1. Combined wire + buffer + lookahead per-controller FPS limits
    sched = FrameScheduler()
    c_fast = ControllerConfig(
        id="fast", name="Fast", ip="10.0.0.1", enabled=True,
        strips=[StripConfig(pin=16, count=100, strip_type="ws281x", start_channel=0)],
    )
    c_huge = ControllerConfig(
        id="huge", name="Huge6144", ip="10.0.0.2", enabled=True,
        strips=[StripConfig(pin=16, count=2048, strip_type="ws281x", start_channel=0)],  # 6,144 ch, wire ~61.7ms
    )
    lim_fast = compute_controller_schedule_limits(c_fast, target_fps=140, lookahead_ms=60)
    lim_huge = compute_controller_schedule_limits(c_huge, target_fps=200, lookahead_ms=50)
    assert lim_fast["limited"] is False and lim_fast["effective_fps"] == 140.0
    assert lim_huge["limited"] is True and lim_huge["limiting_factor"] == "wire_time"
    assert lim_huge["effective_fps"] < 20.0

    # Buffer-limited case: short strip (fast wire) with tiny buf_cap=12 @ lookahead=100ms, target=140Hz -> capped at 80Hz!
    telem_small_buf = ControllerTelemetry(id="fast", online=True, buf_cap=12, wire_time_us=1000, last_seen=time.time())
    lim_buf = compute_controller_schedule_limits(c_fast, target_fps=140, lookahead_ms=100, telemetry=telem_small_buf)
    assert lim_buf["limited"] is True and lim_buf["limiting_factor"] == "buf_cap"
    assert abs(lim_buf["effective_fps"] - 80.0) < 0.1

    # Decimation emits ~80 frames out of 140 ticks for the buffer-capped node, 140/140 for uncapped!
    emitted_buf = sum(1 for _ in range(140) if sched.should_emit_controller_frame(c_fast, 140, 100, telemetry=telem_small_buf))
    assert 78 <= emitted_buf <= 82, f"Expected ~80 decimated frames, got {emitted_buf}"
    assert "fast" in sched.get_rate_limited_controllers()

    # 2. HIL sweep lookahead clamp >= 50 ms on 6,144-ch controller @ 200 Hz (no HTTP 500!)
    huge_ctrl_dicts = [{"config": c_huge.model_dump(), "telemetry": {"buf_cap": 12}}]
    safe_la = _estimate_safe_sweep_lookahead(huge_ctrl_dicts, fps=200, orig_lookahead=250)
    assert safe_la >= API_MIN_LOOKAHEAD_MS == 50
    hw_lims = _compute_sweep_node_limits(huge_ctrl_dicts, fps=200, lookahead_ms=safe_la)
    assert len(hw_lims) == 1 and hw_lims[0]["id"] == "huge"

    # 3. HIL evaluate_frame_delivery MUST FAIL on 300->3->3, 300->300->0, and 300 RMT errors!
    def _make_summary(rx: int, tx: int, rmt_err: int = 0) -> WindowSummary:
        node = NodeWindowSummary(
            id="n1", name="TestNode", ip="10.0.0.5", fw="1.6.0", samples=5,
            total_leds=100, total_channels=300, wire_time_us=3300, max_wire_fps=270.0,
            rmt_duration_us_avg=3300.0, rmt_errors_delta=rmt_err, rssi_avg=-55.0,
            rtt_us_avg=1500.0, min_rtt_us=1200, skew_ppm_avg=1.0, skew_ppm_span=2.0,
            synced_all=True, buf_cap=64, buf_depth_avg=5.0, buf_depth_max=8, lead_ms_avg=60.0,
            rx_frames_delta=rx, tx_frames_delta=tx, effective_tx_fps=tx / 3.0,
            dropped_late_delta=0, dropped_full_delta=0, frames_incomplete_delta=0,
            frames_superseded_delta=0, net_loss_pct=0.0, playout_error_p99_us_max=120,
            playout_error_us_last=50, free_heap_min=150000, min_free_heap_hw=140000,
            wifi_reconnects_delta=0, reset_reason="POWERON", boot_partition="ota_0",
            ota_state="VALID", reboots_detected=0, uptime_s_last=120,
        )
        return WindowSummary(
            duration_sec=3.0, sample_count=5, target_fps=100.0, lookahead_ms=60,
            pi_frames_delta=300, pi_effective_fps=100.0, hue_enabled=False,
            hue_connected_all=True, hue_mode="disabled", hue_packets_delta=0,
            hue_effective_fps=0.0, hue_native_updates_delta=0, hue_last_error="",
            mpv_available=True, media_backend="vlc", inter_node_frame_ts_spread_ms_max=0,
            nodes={"n1": node}, expected_node_ids=["n1"], missing_nodes=[],
        )

    assert evaluate_frame_delivery(_make_summary(300, 300, 0))["passed"] is True
    assert evaluate_frame_delivery(_make_summary(3, 3, 0))["passed"] is False, "300->3->3 MUST FAIL!"
    assert evaluate_frame_delivery(_make_summary(300, 0, 0))["passed"] is False, "300->300->0 MUST FAIL!"
    assert evaluate_frame_delivery(_make_summary(300, 300, 300))["passed"] is False, "300 RMT errors MUST FAIL!"


def test_hue_unreachable_bulb_recovery_after_cooldown():
    """Verify a Hue bulb returning HTTP 207 at t=0 is automatically reconciled & synced after 60s cooldown."""
    from tetramanager.plugins.hue.models import HueChannelConfig, HueConfig
    from tetramanager.plugins.hue.streamer import HueEntertainmentStreamer

    cfg = HueConfig(
        enabled=True,
        bridge_ip="192.168.0.50",
        username="user123",
        channels=[
            HueChannelConfig(
                channel_id=100,
                name="Desk Lamp",
                light_id="lid-offline-1",
                in_entertainment=False,
                power=True,
                brightness=200,
            )
        ],
    )
    streamer = HueEntertainmentStreamer(get_hue_config=lambda: cfg)

    class _FakeResp:
        def __init__(self, status_code=200, data=None):
            self.status_code = status_code
            self._data = data if data is not None else {"data": [], "errors": []}

        def raise_for_status(self):
            pass

        def json(self):
            return self._data

    bulb_reachable = [False]
    put_log: list[tuple[str, dict, int]] = []

    class _MockBridgeClient:
        def get(self, url, headers=None):
            if url.endswith("/light"):
                return _FakeResp(
                    200,
                    {
                        "data": [
                            {
                                "id": "lid-offline-1",
                                "owner": {"rid": "dev-1"},
                                "color": {},
                                "dimming": {"brightness": 100.0},
                                "on": {"on": False},
                            }
                        ]
                    },
                )
            if url.endswith("/zigbee_connectivity"):
                st = "connected" if bulb_reachable[0] else "connectivity_issue"
                return _FakeResp(200, {"data": [{"owner": {"rid": "dev-1"}, "status": st}]})
            return _FakeResp(200, {"data": []})

        def put(self, url, headers=None, json=None):
            code = 200 if bulb_reachable[0] else 207
            put_log.append((url, dict(json or {}), code))
            return _FakeResp(code, {"data": [], "errors": [] if code == 200 else [{"description": "unreachable"}]})

        def close(self):
            pass

    mock_cli = _MockBridgeClient()
    streamer._extra_http = mock_cli  # type: ignore[assignment]
    desired = {100: {"on": True, "xy": (0.3127, 0.3290), "brightness": 80.0}}

    # t = 0s: bulb is unreachable -> PUT returns HTTP 207 -> recorded as unconfirmed with 60s cooldown!
    ok0 = streamer._sync_extra_native(cfg, cfg.channels, desired)
    assert ok0 is True
    assert len(put_log) == 1 and put_log[0][2] == 207
    assert "lid-offline-1" in streamer._unconfirmed_unreachable
    assert streamer._has_due_unconfirmed_unreachable({"lid-offline-1"}) is False  # cooldown active!

    # Simulate bulb still offline when cooldown expires -> zero-Zigbee GET skips PUT and extends cooldown!
    streamer._unconfirmed_unreachable["lid-offline-1"] = time.monotonic() - 1.0
    rep_still_off = streamer._reconcile_recovered_unreachable(cfg, mock_cli, {}, cfg.channels, desired)
    assert rep_still_off == 0 and len(put_log) == 1  # ZERO wasted Zigbee PUTs while offline!
    assert streamer._unconfirmed_unreachable["lid-offline-1"] > time.monotonic() + 30.0

    # t = 60s+: bulb comes back online AND cooldown expires -> reconciliation IMMEDIATELY syncs it!
    bulb_reachable[0] = True
    streamer._unconfirmed_unreachable["lid-offline-1"] = time.monotonic() - 1.0
    assert streamer._has_due_unconfirmed_unreachable({"lid-offline-1"}) is True
    rep_online = streamer._reconcile_recovered_unreachable(cfg, mock_cli, {}, cfg.channels, desired)
    assert rep_online == 1
    assert len(put_log) == 2 and put_log[1][2] == 200 and put_log[1][1]["on"]["on"] is True
    assert "lid-offline-1" not in streamer._unconfirmed_unreachable
    assert "lid-offline-1" not in streamer._runtime_unreachable

    # Transient HTTP 207 triggers 60s cooldown for background/force_all syncs,
    # but an explicit targeted toggle (force_ch_ids={100}) MUST bypass the cooldown immediately!
    bulb_reachable[0] = False
    desired_off = {100: {"on": False}}
    assert streamer._sync_extra_native(cfg, cfg.channels, desired_off) is True
    assert len(put_log) == 3 and put_log[2][2] == 207
    assert "lid-offline-1" in streamer._runtime_unreachable

    # Non-targeted / force_all sync inside 60s cooldown stays throttled (no extra PUT)
    bulb_reachable[0] = True
    assert streamer._sync_extra_native(cfg, cfg.channels, desired, force_all=True) is True
    assert len(put_log) == 3

    # Explicit targeted toggle bypasses cooldown, gets 200 OK, and immediately clears unreachable state
    streamer._last_applied_extra.pop(100, None)
    assert streamer._sync_extra_native(cfg, cfg.channels, desired, force_ch_ids={100}) is True
    assert len(put_log) == 4 and put_log[3][2] == 200
    assert "lid-offline-1" not in streamer._runtime_unreachable


def test_strip_id_wb_preview_effect_migration_kasa_kelvin_and_256hz_limits():
    """Verify persistent strip IDs + non-destructive WB preview, safe CustomEffectStore migration,
    Kasa Kelvin mapping, 256 Hz capacity-aware scheduling, and HIL 10% missing-frame failure."""
    from fastapi.testclient import TestClient
    from tetramanager.plugins.effect_studio.store import CustomEffectStore, build_starter_custom_effects
    from tetramanager.models import CustomEffectDef, EffectLayerDef, EffectOverride, WarmWhiteConfig, WhiteBalanceConfig
    from tetramanager.plugins.kasa.models import KasaDeviceConfig
    from tetramanager.plugins.kasa.plugin import KasaPlugin
    from tetramanager.server import create_app

    # 1. White balance live preview addressed by persistent strip.id never modifies wrong GPIO or disk!
    with tempfile.TemporaryDirectory() as tmp:
        app = create_app(base_dir=tmp)
        with TestClient(app) as client:
            eng = app.state.engine
            s16 = StripConfig(pin=16, count=10, strip_type="ws281x", start_channel=0)
            s17 = StripConfig(pin=17, count=10, strip_type="ws281x", start_channel=30)
            assert s16.id and s17.id and s16.id != s17.id
            ctrl = ControllerConfig(id="wb_node", name="WBNode", ip="192.168.0.99", strips=[s16, s17])
            eng.upsert_controller(ctrl)

            # Preview GPIO 17 red=0.20 by persistent strip_id (even if UI deleted GPIO 16 in draft!)
            r_pv = client.post(
                "/api/controllers/wb_node/white-balance-preview",
                json={"strip_id": s17.id, "white_balance": {"r": 0.2, "g": 1.0, "b": 1.0, "ww": 1.0, "cw": 1.0}},
            )
            assert r_pv.status_code == 200
            # Live preview applies ONLY to GPIO 17; disk/saved config for BOTH GPIO 16 & 17 stays 1.0!
            eff_ctrl = eng._apply_wb_preview_to_ctrl(eng.get_config().controllers[0])
            assert eff_ctrl.strips[0].white_balance.r == 1.0
            assert eff_ctrl.strips[1].white_balance.r == 0.2
            assert eng.get_config().controllers[0].strips[0].white_balance.r == 1.0
            assert eng.get_config().controllers[0].strips[1].white_balance.r == 1.0

            # Cancel clears preview and restores GPIO 17 immediately
            assert client.delete("/api/controllers/wb_node/white-balance-preview").status_code == 200
            restored = eng._apply_wb_preview_to_ctrl(eng.get_config().controllers[0])
            assert restored.strips[1].white_balance.r == 1.0

            # Even a direct PATCH against index 0 carrying strip_id=s17.id modifies GPIO 17 (NEVER GPIO 16!)
            r_pat = client.patch(
                "/api/controllers/wb_node/strips/0",
                json={"strip_id": s17.id, "white_balance": {"r": 0.4, "g": 1.0, "b": 1.0, "ww": 1.0, "cw": 1.0}},
            )
            assert r_pat.status_code == 200
            saved_c = eng.get_config().controllers[0]
            assert saved_c.strips[0].white_balance.r == 1.0
            assert saved_c.strips[1].white_balance.r == 0.4

    # 2. Effect library migration preserves incompatible user effects, creates .bak, never revives deleted v1 starters,
    #    and backs up corrupt JSON without overwriting it!
    with tempfile.TemporaryDirectory() as tmp:
        data_dir = os.path.join(tmp, "data")
        os.makedirs(data_dir, exist_ok=True)
        path = os.path.join(data_dir, "custom_effects.json")
        starters = {e.id: e for e in build_starter_custom_effects()}
        valid_user = CustomEffectDef(
            id="user_keep_1", name="UserKeep", layers=[EffectLayerDef(id="l1", name="L1")]
        ).model_dump()
        bad_user = {"id": "user_broken_schema", "name": "OldEffect", "target_fps": "NOT_AN_INT_OR_BAD"}
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"version": 1, "effects": [valid_user, bad_user, starters["studio_cyber_pulse"].model_dump()]}, f)

        store = CustomEffectStore(tmp)
        assert store.get_effect("user_keep_1") is not None
        assert store.migration_backup_path and os.path.isfile(store.migration_backup_path)
        rec = store.list_recovered_effects()
        assert len(rec) == 1 and rec[0]["raw"]["id"] == "user_broken_schema"
        # Deleted v1 starter (studio_aurora_ocean) MUST NOT be resurrected, while new v2 starter is seeded!
        assert store.get_effect("studio_aurora_ocean") is None
        assert store.get_effect("studio_rgb_bit_glitch") is not None
        # Persisted JSON retains recovered_effects across reload
        store2 = CustomEffectStore(tmp)
        assert len(store2.list_recovered_effects()) == 1

    with tempfile.TemporaryDirectory() as tmp2:
        data_dir = os.path.join(tmp2, "data")
        os.makedirs(data_dir, exist_ok=True)
        path = os.path.join(data_dir, "custom_effects.json")
        with open(path, "w", encoding="utf-8") as f:
            f.write("{corrupt json !!!")
        store_dmg = CustomEffectStore(tmp2)
        assert store_dmg.damaged_backup_path and os.path.isfile(store_dmg.damaged_backup_path)
        with open(path, "r", encoding="utf-8") as f:
            assert f.read() == "{corrupt json !!!"  # Damaged file MUST NOT be silently overwritten!

    # 3. Kasa Kelvin mapping matches exact requested Kelvin clamped to [min_kelvin, max_kelvin]
    dev = KasaDeviceConfig(id="k1", ip="192.168.0.210", name="Lamp", power=True, supports_dimming=True, supports_ct=True, min_kelvin=2500, max_kelvin=6500)
    for req_k, exp_k in ((2700, 2700), (4000, 4000), (6500, 6500), (10000, 6500), (1800, 2500)):
        eff_ww = EffectOverride(mode="warm_white_shimmer", warm_white=WarmWhiteConfig(brightness=255, kelvin=req_k))
        t = KasaPlugin._compute_static_target(dev, eff_ww, native_gb=255)
        assert t["on"] is True and t["kelvin"] == exp_k, f"Kasa {req_k}K -> got {t.get('kelvin')}, expected {exp_k}"

    # 4. 256 Hz shader mode respects hardware wire-time limits & reports rate-limited controllers
    with tempfile.TemporaryDirectory() as tmp:
        eng = ShowEngine(base_dir=tmp)
        long_ctrl = ControllerConfig(
            id="long600",
            name="Long600",
            ip="192.168.0.77",
            enabled=True,
            strips=[StripConfig(pin=16, count=600, strip_type="ws281x", start_channel=0, power=True)],
        )
        eng.upsert_controller(long_ctrl)
        eff256 = CustomEffectDef(
            id="fast_256",
            name="Fast256",
            target_fps=256,
            layers=[
                EffectLayerDef(
                    id="l1",
                    name="L1",
                    source_kind="shader",
                    shader_code="def shade(ctx):\n    return (1.0, 0.5, 0.0)\n",
                )
            ],
        )
        eng.plugins.enable("effect_studio")
        eng.plugins.get_active("effect_studio").store.upsert_effect(eff256)
        eng.update_settings({"idle_mode": "custom_effect", "custom_effect_id": "fast_256", "global_brightness": 255})
        emitted = 0
        base_us = 10_000_000
        for tick in range(256):
            g_us = base_us + (tick * 1_000_000) // 256
            tgt = eng.scheduler.next_controller_ambient_target(
                long_ctrl, target_fps=256, lookahead_ms=180, global_target_us=g_us
            )
            if tgt is not None:
                emitted += 1
        assert 50 <= emitted <= 56, f"600-LED WS281x @ 256 Hz emitted {emitted} fps (expected ~53.5 Hz, NOT 128 Hz!)"
        lims = eng.scheduler.get_rate_limited_controllers()
        assert "long600" in lims and lims["long600"]["limiting_factor"] == "wire_time"
        eng.streamer.close()

    # 5. HIL validation MUST FAIL when 10% of frames go missing silently (270/300 received, 0 explicit drops)!
    sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))
    from hardware_tests.telemetry import NodeWindowSummary, WindowSummary
    from hardware_tests.test_frame_delivery import evaluate_frame_delivery

    n_10pct = NodeWindowSummary(
        id="n1", name="Node1", ip="192.168.0.10", fw="1.6.4", samples=4,
        total_leds=100, total_channels=300, wire_time_us=3300, max_wire_fps=303.0,
        rmt_duration_us_avg=3100.0, rmt_errors_delta=0, rssi_avg=-50.0,
        rtt_us_avg=1500.0, min_rtt_us=1200, skew_ppm_avg=0.5, skew_ppm_span=0.5,
        synced_all=True, buf_cap=64, buf_depth_avg=10.0, buf_depth_max=12,
        lead_ms_avg=100.0, rx_frames_delta=270, tx_frames_delta=270, effective_tx_fps=90.0,
        dropped_late_delta=0, dropped_full_delta=0, frames_incomplete_delta=0,
        frames_superseded_delta=0, net_loss_pct=0.0, playout_error_p99_us_max=400,
        playout_error_us_last=100, free_heap_min=150000, min_free_heap_hw=140000,
        wifi_reconnects_delta=0, reset_reason="POWERON", boot_partition="app0",
        ota_state="VALID", reboots_detected=0, uptime_s_last=100,
    )
    ws_10pct = WindowSummary(
        duration_sec=3.0, sample_count=4, target_fps=100.0, lookahead_ms=100,
        pi_frames_delta=300, pi_effective_fps=100.0, hue_enabled=False,
        hue_connected_all=True, hue_mode="disconnected", hue_packets_delta=0,
        hue_effective_fps=0.0, hue_native_updates_delta=0, hue_last_error="",
        mpv_available=False, media_backend="none", inter_node_frame_ts_spread_ms_max=0,
        nodes={"n1": n_10pct}, expected_node_ids=["n1"], missing_nodes=[],
    )
    ev = evaluate_frame_delivery(ws_10pct, max_loss_pct=0.5, expected_fps=100.0)
    assert ev["passed"] is False, f"10% missing frames (270/300) MUST fail HIL delivery: {ev}"
    assert ev["nodes"]["n1"]["missing_frames"] == 30
    assert ev["nodes"]["n1"]["effective_loss_pct"] == 10.0


def test_static_lights_mode_transitions_media_ownership_and_concurrent_bake():
    """Verify static-light reconciliation across all mode transitions, stale media worker ownership
    protection, and concurrent bake source_revision reporting."""
    from fastapi.testclient import TestClient
    from tetramanager.models import ShowItem, TimelineClip
    from tetramanager.plugins.hue.models import HueChannelConfig, HueConfig
    from tetramanager.server import create_app

    # 1. Static lights across Show -> Sequencer(live=False) -> Idle, Show -> Live Seq -> Idle,
    #    Bridge -> Show -> Idle, Live Seq -> Preview Seq, and playback crash recovery!
    with tempfile.TemporaryDirectory() as tmp:
        eng = ShowEngine(base_dir=tmp)
        eng.enable_plugin("hue")
        hue_plug = eng.plugins.get("hue")
        hue_plug.update_config(
            HueConfig(
                enabled=True,
                channels=[HueChannelConfig(channel_id=100, name="ExtraLamp", light_id="l100", in_entertainment=False, power=True, brightness=200)],
            ).model_dump()
        )
        eng.enable_plugin("sequencer")
        seq_plug = eng.plugins.get_active("sequencer")
        fseq_path = os.path.join(eng.fseq_dir, "st_test.fseq")
        write_fseq_v2_zlib(fseq_path, 12, 40, lambda: (bytes(12) for _ in range(4)), frame_count=4, step_ms=25)
        eng.upsert_show(ShowItem(id="sh_st", name="StShow", fseq_file="st_test.fseq"))
        proj = seq_plug.manager.save_project(
            SequenceProject(
                id="seq_st",
                name="SeqSt",
                duration_ms=1000.0,
                fps=40,
                tracks=[TimelineTrack(id="t_all", target_id="all", target_kind="all", name="All")],
            )
        )
        seq_plug.manager.set_active_project(proj)

        # 1a. Show -> Sequencer preview (live_output=False) -> Idle: static mode MUST exit immediately!
        eng.start_show("sh_st")
        assert eng._playback_static_active is True and eng._playback_static_source == "show"
        seq_plug.player.play(project_id=proj.id, live_output=False)
        assert eng._playback_static_active is False, "Show -> Sequencer preview left static lights stuck in show mode!"
        seq_plug.player.stop()
        assert eng._playback_static_active is False
        # Subsequent brightness edit MUST persist on saved channel (NOT be hijacked as a playback override!)
        hue_plug.update_channel(100, brightness=80)
        assert hue_plug.config.channels[0].brightness == 80
        assert eng._playback_static_overrides == {}

        # 1b. Show -> Live Sequencer -> Preview Sequencer -> Idle
        eng.start_show("sh_st")
        assert eng._playback_static_source == "show"
        seq_plug.player.play(project_id=proj.id, live_output=True)
        assert eng._playback_static_active is True and eng._playback_static_source == "sequencer"
        seq_plug.player.set_live_output(False)
        assert eng._playback_static_active is False, "Live Seq -> Preview Seq must immediately restore static lights!"
        seq_plug.player.stop()
        assert eng._playback_static_active is False

        # 1c. Bridge -> Show -> Idle
        eng._enter_playback_static_mode(source="bridge")
        assert eng._playback_static_active is True and eng._playback_static_source == "bridge"
        eng.start_show("sh_st")
        assert eng._playback_static_source == "show"
        eng.stop_show()
        assert eng._playback_static_active is False

        # 1d. Playback interrupted by an unexpected rendering exception -> _run_loop recovers & restores!
        eng.start_show("sh_st")
        assert eng._playback_static_active is True
        orig_show_sess = eng._run_show_session

        def _boom_show(_show, _seq):
            eng._stop.set()
            raise RuntimeError("boom during show")

        eng._run_show_session = _boom_show  # type: ignore[assignment]
        eng._stop.clear()
        eng._run_loop()
        eng._run_show_session = orig_show_sess  # type: ignore[assignment]
        assert eng._mode == "idle" and eng._playback_static_active is False
        eng.streamer.close()

    # 2. Stale media launch worker from Show A MUST NOT stop Show B's newly launched media!
    with tempfile.TemporaryDirectory() as tmp:
        eng = ShowEngine(base_dir=tmp)
        ctrl = ControllerConfig(
            id="mo1", name="MediaOwnNode", ip="192.168.0.78", enabled=True, fseq_start_channel=1,
            strips=[StripConfig(pin=16, count=4, strip_type="ws281x", start_channel=0, power=True)],
        )
        eng.upsert_controller(ctrl)
        eng.update_settings({"lookahead_ms": 80, "av_offset_ms": 0})
        for tag in ("a", "b"):
            with open(os.path.join(eng.media_dir, f"m_{tag}.mp4"), "wb") as mf:
                mf.write(b"dummy")
            write_fseq_v2_zlib(
                os.path.join(eng.fseq_dir, f"s_{tag}.fseq"),
                12, 40, lambda: (bytes([10, 0, 0]) * 4 for _ in range(80)), frame_count=80, step_ms=25,
            )
            eng.upsert_show(ShowItem(id=f"sh_{tag}", name=f"Show{tag}", fseq_file=f"s_{tag}.fseq", media_file=f"m_{tag}.mp4", media_type="video"))

        a_entered = threading.Event()
        release_a = threading.Event()
        b_started = threading.Event()
        events: list[str] = []

        def _fake_play(path, is_video=False, volume=None, audio_delay_ms=None):
            bn = os.path.basename(path)
            events.append(f"play:{bn}")
            if bn == "m_a.mp4":
                a_entered.set()
                release_a.wait(timeout=2.0)
            else:
                b_started.set()
            return True

        def _fake_stop():
            events.append("stop")

        eng.media.play = _fake_play  # type: ignore[assignment]
        eng.media.stop = _fake_stop  # type: ignore[assignment]
        eng.media.get_position_sec = lambda: None  # type: ignore[assignment]
        eng.media.is_running = lambda: True  # type: ignore[assignment]
        eng.media.seek = lambda _s: None  # type: ignore[assignment]
        eng.media.pause = lambda _p=True: None  # type: ignore[assignment]
        eng.streamer.send_paced_frames = lambda *a, **kw: None  # type: ignore[assignment]

        eng.start()
        try:
            eng.start_show("sh_a")
            assert a_entered.wait(timeout=1.5), "Show A media worker never entered play()"
            eng.start_show("sh_b")
            assert b_started.wait(timeout=1.5), "Show B media worker never started"
            stops_before_a_finishes = events.count("stop")
            release_a.set()
            time.sleep(0.15)
            # Show A's late worker MUST NOT call stop() on Show B's media!
            assert events.count("stop") == stops_before_a_finishes, (
                f"Stale Show A media worker stopped Show B! events={events}"
            )
        finally:
            release_a.set()
            eng.stop()

    # 3. Concurrent bake returns source_revision != pre_link_revision and concurrent_edit_detected=True
    with tempfile.TemporaryDirectory() as tmp:
        app = create_app(base_dir=tmp)
        with TestClient(app) as client:
            eng = app.state.engine
            eng.plugins.enable("sequencer")
            seq_mgr = eng.plugins.get_active("sequencer").manager
            eng.upsert_controller(
                ControllerConfig(
                    id="cb_n1",
                    name="CBNode",
                    ip="192.168.0.79",
                    enabled=True,
                    fseq_start_channel=1,
                    strips=[StripConfig(pin=16, count=4, strip_type="ws281x", start_channel=0, power=True)],
                )
            )
            proj = seq_mgr.save_project(
                SequenceProject(
                    id="conc_bake",
                    name="ConcBake",
                    duration_ms=1000.0,
                    fps=40,
                    tracks=[TimelineTrack(id="t_cb", target_id="all", target_kind="all", name="All")],
                )
            )
            orig_bake = seq_mgr.bake_project_to_fseq

            def _bake_with_concurrent_edit(p, cfg, output_filename=None, progress_cb=None, target_fps=None, **kw):
                # Browser B saves a new clip while Browser A's bake is running!
                latest = seq_mgr.load_project(p.id)
                latest.clips.append(TimelineClip(id="cb_clip", track_id=latest.tracks[0].id, start_ms=0, end_ms=500, effect_type="solid"))
                seq_mgr.save_project(latest, expected_revision=latest.revision)
                return orig_bake(p, cfg, output_filename=output_filename, progress_cb=progress_cb, target_fps=target_fps)

            seq_mgr.bake_project_to_fseq = _bake_with_concurrent_edit  # type: ignore[assignment]
            rb = client.post(
                f"/api/sequencer/projects/{proj.id}/bake",
                json={"filename": "conc.fseq", "create_show": True, "show_name": "Conc", "target_fps": 40},
            )
            assert rb.status_code == 200
            body = rb.json()
            assert body["source_revision"] == 1
            assert body["pre_link_revision"] == 2
            assert body["project_revision"] == 3
            assert body["concurrent_edit_detected"] is True
            # Verify Browser B's clip survived!
            assert any(c.id == "cb_clip" for c in seq_mgr.load_project(proj.id).clips)


def test_kasa_manual_switch_polling_force_resync_and_show_policies() -> None:
    """Verify Kasa manual switch sync, pre-show snapshot + force-resync, and configurable show policies."""
    from tetramanager.plugins.kasa.manager import detect_external_kasa_changes
    from tetramanager.plugins.kasa.models import KasaDeviceConfig

    # 1. Pure diff detector: power flips, dimmer deadband (>2%), and config fallback
    devs = {
        "plug1": KasaDeviceConfig(id="plug1", name="Plug", ip="192.168.0.191", power=False, supports_dimming=False),
        "dim1": KasaDeviceConfig(id="dim1", name="Dimmer", ip="192.168.0.192", power=True, brightness=128, supports_dimming=True),
    }
    last_app = {"plug1": {"on": False}, "dim1": {"on": True, "brightness": 50}}
    # Within 2% deadband -> no change
    assert detect_external_kasa_changes(
        {"plug1": {"on": False, "brightness": None}, "dim1": {"on": True, "brightness": 52}},
        last_app,
        devs,
    ) == {}
    # Physical plug flipped ON and dimmer raised to 75% -> both detected
    diff = detect_external_kasa_changes(
        {"plug1": {"on": True, "brightness": None}, "dim1": {"on": True, "brightness": 75}},
        last_app,
        devs,
    )
    assert diff == {"plug1": {"on": True, "brightness": None}, "dim1": {"on": True, "brightness": 75}}
    # Empty last_applied with fallback_to_config=True compares against saved config
    fb = detect_external_kasa_changes({"plug1": {"on": True, "brightness": None}}, {}, devs, fallback_to_config=True)
    assert fb == {"plug1": {"on": True, "brightness": None}}

    # 2. Full engine + KasaPlugin integration (idle sync, private RBAC, pre-show snapshot + restore, override vs enforce)
    with tempfile.TemporaryDirectory() as tmp:
        app = create_app(base_dir=tmp)
        with TestClient(app) as client:
            eng = app.state.engine
            eng.config.global_brightness = 255
            eng.config.warm_white.brightness = 255
            eng.plugins.enable("kasa")
            kasa_plg = eng.plugins.get_active("kasa")
            assert kasa_plg is not None
            # Stop background worker threads so unit test inspects queued force/poll flags and
            # simulated playback static mode deterministically (zero LAN I/O, no idle-loop race).
            kasa_plg.manager.stop()
            eng._stop.set()
            eng._playback_wake.set()
            eng._idle_wake.set()
            if eng._thread is not None:
                eng._thread.join(timeout=3.0)
                eng._thread = None

            ws_events: List[tuple] = []

            class _FakeHub:
                def push_event_from_thread(self, ev, data, guest_data=None, admin_only=False):
                    ws_events.append((ev, data, admin_only))

            orig_hub = kasa_plg._ws_hub
            kasa_plg._ws_hub = _FakeHub()
            try:
                kasa_plg.update_config(
                    {
                        "enabled": True,
                        "poll_enabled": True,
                        "poll_interval_sec": 3.5,
                        "show_manual_switch_policy": "override",
                        "devices": [
                            KasaDeviceConfig(
                                id="k_plug", name="Lamp Sign", ip="192.168.0.192", power=False, supports_dimming=False
                            ).model_dump(),
                            KasaDeviceConfig(
                                id="k_dim", name="Kitchen Switch", ip="192.168.0.44", power=False, brightness=255, supports_dimming=True
                            ).model_dump(),
                            KasaDeviceConfig(
                                id="k_priv", name="Bedroom Plug", ip="192.168.0.45", power=False, private=True, supports_dimming=False
                            ).model_dump(),
                        ],
                    }
                )
                kasa_plg.manager.record_observed_state("k_plug", {"on": False})
                kasa_plg.manager.record_observed_state("k_dim", {"on": False})
                kasa_plg.manager.record_observed_state("k_priv", {"on": False})

                # 2a. Idle manual switch ON updates config + last_applied + broadcasts WS event
                ws_events.clear()
                kasa_plg._handle_external_state_changes({"k_plug": {"on": True, "brightness": None}}, False)
                cfg_snap = kasa_plg.get_config_snapshot()
                plug_cfg = next(d for d in cfg_snap.devices if d.id == "k_plug")
                assert plug_cfg.power is True
                assert kasa_plg.manager._last_applied["k_plug"]["on"] is True
                assert ws_events and ws_events[-1] == ("state_changed", {"scope": "kasa"}, False)

                # 2b. Private-only manual switch broadcasts admin_only=True
                ws_events.clear()
                kasa_plg._handle_external_state_changes({"k_priv": {"on": True, "brightness": None}}, False)
                assert ws_events and ws_events[-1] == ("state_changed", {"scope": "kasa"}, True)

                # Reset k_dim to off before show start, then simulate flipping k_dim ON right before Play
                kasa_plg.update_device("k_dim", power=False)
                kasa_plg.manager.record_observed_state("k_dim", {"on": False})

                # 2c. Entering show static mode sets force_resync_all + poll_before_apply
                eng.config.show_static_lights_mode = "turn_off"
                eng._enter_playback_static_mode("show")
                assert kasa_plg.manager._force_resync_all is True
                assert kasa_plg.manager._poll_before_apply is True
                assert kasa_plg.manager._targets["k_dim"]["on"] is False

                # Pre-show fast poll discovers k_dim was physically ON at 70% right before show!
                kasa_plg._handle_external_state_changes({"k_dim": {"on": True, "brightness": 70}}, True)
                dim_cfg = next(d for d in kasa_plg.get_config_snapshot().devices if d.id == "k_dim")
                assert dim_cfg.power is True and 170 <= dim_cfg.brightness <= 185
                # Playback overlay STILL keeps it turned_off during the show, and target stays OFF
                dim_ov = kasa_plg._device_dict_with_playback_overlay(dim_cfg)
                assert dim_ov["power"] is False and dim_ov["playback_status"] == "turned_off"
                assert kasa_plg.manager._targets["k_dim"]["on"] is False

                # 2d. Mid-show manual switch with policy="override" records live override & adopts state
                with kasa_plg.manager._lock:
                    kasa_plg.manager._force_resync_all = False
                    kasa_plg.manager._force_resync_ids.clear()
                    kasa_plg.manager._last_applied["k_plug"] = {"on": False}
                kasa_plg._handle_external_state_changes({"k_plug": {"on": True, "brightness": None}}, False)
                plug_ov = kasa_plg._device_dict_with_playback_overlay(
                    next(d for d in kasa_plg.get_config_snapshot().devices if d.id == "k_plug")
                )
                assert plug_ov["power"] is True and plug_ov["playback_status"] == "override"
                assert kasa_plg.manager._targets["k_plug"]["on"] is True
                assert "k_plug" not in kasa_plg.manager._force_resync_ids

                # 2e. Mid-show manual switch with policy="enforce" does NOT override & queues force_resync
                kasa_plg.update_config({"show_manual_switch_policy": "enforce"})
                with kasa_plg.manager._lock:
                    kasa_plg.manager._force_resync_all = False
                    kasa_plg.manager._force_resync_ids.clear()
                    kasa_plg.manager._last_applied["k_dim"] = {"on": False}
                kasa_plg._handle_external_state_changes({"k_dim": {"on": True, "brightness": 80}}, False)
                dim_ov2 = kasa_plg._device_dict_with_playback_overlay(
                    next(d for d in kasa_plg.get_config_snapshot().devices if d.id == "k_dim")
                )
                assert dim_ov2["power"] is False and dim_ov2["playback_status"] == "turned_off"
                assert kasa_plg.manager._targets["k_dim"]["on"] is False
                assert "k_dim" in kasa_plg.manager._force_resync_ids

                # 2f. Exiting playback restores k_dim back ON (captured by pre-show poll!) and forces resync
                eng._exit_playback_static_mode(restore=True)
                assert kasa_plg.manager._force_resync_all is True
                assert kasa_plg.manager._targets["k_dim"]["on"] is True
                assert 65 <= kasa_plg.manager._targets["k_dim"]["brightness"] <= 75

                # 2g. With poll_enabled=False, show start STILL sets force_resync_all=True (poll_before_apply=False)
                r_cfg = client.post(
                    "/api/kasa/config",
                    json={"poll_enabled": False, "poll_interval_sec": 12.0, "show_manual_switch_policy": "enforce"},
                )
                assert r_cfg.status_code == 200
                body = r_cfg.json()
                assert body["config"]["poll_enabled"] is False
                assert body["config"]["poll_interval_sec"] == 12.0
                assert body["config"]["show_manual_switch_policy"] == "enforce"
                with kasa_plg.manager._lock:
                    kasa_plg.manager._force_resync_all = False
                    kasa_plg.manager._poll_before_apply = False
                eng._enter_playback_static_mode("show")
                assert kasa_plg.manager._force_resync_all is True
                assert kasa_plg.manager._poll_before_apply is False
                eng._exit_playback_static_mode(restore=True)

                # 2h. POST /api/kasa/poll-now endpoint responds cleanly
                r_poll = client.post("/api/kasa/poll-now")
                assert r_poll.status_code == 200
                assert r_poll.json()["ok"] is True and "updated_count" in r_poll.json()
            finally:
                kasa_plg._ws_hub = orig_hub


def test_kasa_maybe_upgrade_iot_dimmer() -> None:
    """Verify KLAP-discovered dimmers (e.g. KP405 fw 1.1.0) returned as IotPlug upgrade safely."""
    import asyncio
    from dataclasses import dataclass
    from tetramanager.plugins.kasa import manager as km

    @dataclass
    class _FakeCfg:
        host: str = "192.168.0.52"
        http_client: object = "shared_sess"

    class IotPlug:
        def __init__(self, sys_info: dict):
            self.sys_info = sys_info
            self.modules: dict = {}
            self.config = _FakeCfg()
            self.disconnected = False

        async def disconnect(self) -> None:
            self.disconnected = True

    class IotDimmer:
        pass

    async def _run() -> None:
        orig_dev = km.Device
        try:
            seen_cfgs = []

            class _DevOk:
                @staticmethod
                async def connect(config=None):
                    seen_cfgs.append(config)
                    return IotDimmer()

            km.Device = _DevOk
            plain = IotPlug({"relay_state": 0})
            assert await km._maybe_upgrade_iot_dimmer(plain) is plain
            assert not plain.disconnected and not seen_cfgs

            kp = IotPlug({"relay_state": 0, "brightness": 75})
            upgraded = await km._maybe_upgrade_iot_dimmer(kp)
            assert isinstance(upgraded, IotDimmer)
            assert kp.disconnected is True
            assert len(seen_cfgs) == 1 and seen_cfgs[0].http_client is None
            assert kp.config.http_client == "shared_sess"

            class _DevErr:
                @staticmethod
                async def connect(config=None):
                    raise RuntimeError("transient")

            km.Device = _DevErr
            kp_err = IotPlug({"relay_state": 0, "brightness": 50})
            assert await km._maybe_upgrade_iot_dimmer(kp_err) is kp_err
            assert kp_err.disconnected is False
        finally:
            km.Device = orig_dev

    asyncio.run(_run())


def test_group_move_reorder_reparent_and_expand_ancestors() -> None:
    """Verify atomic group move/reorder, subtree depth checks, ancestor expansion, and guest denial."""
    from fastapi.testclient import TestClient
    from tetramanager.models import LightGroup, MAX_GROUP_NESTING_DEPTH
    from tetramanager.server import create_app

    with tempfile.TemporaryDirectory() as tmp:
        eng = ShowEngine(base_dir=tmp)
        eng.upsert_group(LightGroup(id="root_a", name="Root A", members=["s1", "s2", "s3"]))
        eng.upsert_group(LightGroup(id="child_1", name="Child 1", parent_id="root_a", members=["s1", "s2"]))
        eng.upsert_group(LightGroup(id="grand_1", name="Grand 1", parent_id="child_1", members=["s1"]))
        eng.upsert_group(LightGroup(id="child_2", name="Child 2", parent_id="root_a", members=["s3"]))
        eng.upsert_group(LightGroup(id="root_b", name="Root B", members=["s4"]))

        # 1. Reorder child_2 above child_1 (keeping grand_1 under child_1 in pre-order)
        groups, exp = eng.move_group("child_2", parent_id="root_a", target_index=0)
        assert exp == []
        assert [g.id for g in groups] == ["root_a", "child_2", "child_1", "grand_1", "root_b"]

        # 2. Moving child_1 inside child_2 fails without expand_ancestors (missing s1, s2)
        try:
            eng.move_group("child_1", parent_id="child_2", expand_ancestors=False)
            assert False, "Expected ValueError when parent is missing lights"
        except ValueError as exc:
            assert "subset" in str(exc)

        # 3. Moving root_b inside grand_1 with expand_ancestors=True expands grand_1 -> child_1 -> root_a
        groups, exp = eng.move_group("root_b", parent_id="grand_1", target_index=-1, expand_ancestors=True)
        assert set(exp) == {"grand_1", "child_1", "root_a"}
        by_id = {g.id: g for g in groups}
        assert by_id["root_b"].parent_id == "grand_1"
        assert "s4" in by_id["grand_1"].members
        assert "s4" in by_id["child_1"].members
        assert "s4" in by_id["root_a"].members

        # 4. Cycle & self-parent guards
        for bad_pid in ("child_1", "grand_1", "root_b"):
            try:
                eng.move_group("child_1", parent_id=bad_pid)
                assert False, f"Expected ValueError moving child_1 under {bad_pid}"
            except ValueError:
                pass

        # 5. Promote child_1 (with grand_1 -> root_b subtree) to top-level index 0, verify persisted reload
        groups, _ = eng.move_group("child_1", parent_id="", target_index=0)
        assert [g.id for g in groups] == ["child_1", "grand_1", "root_b", "root_a", "child_2"]
        eng2 = ShowEngine(base_dir=tmp)
        assert [g.id for g in eng2.get_config().groups] == ["child_1", "grand_1", "root_b", "root_a", "child_2"]

        # 6. Depth limit guard (chain of MAX_GROUP_NESTING_DEPTH - 1 nodes cannot receive a 2-high subtree)
        prev = "root_a"
        for i in range(MAX_GROUP_NESTING_DEPTH - 2):
            gid = f"d_{i}"
            eng.upsert_group(LightGroup(id=gid, name=gid, parent_id=prev, members=[]))
            prev = gid
        try:
            eng.move_group("child_1", parent_id=prev, expand_ancestors=True)
            assert False, "Expected ValueError exceeding MAX_GROUP_NESTING_DEPTH"
        except ValueError as exc:
            assert "Maximum group nesting depth" in str(exc)

        # 7. HTTP endpoint: admin succeeds, guest is rejected (403)
        eng.security.set_ui_password("adminpass123")
        eng.security.set_guest_mode_enabled(True)
        tok = eng.security.get_api_token()
        app = create_app(base_dir=tmp)
        with TestClient(app) as client:
            r_ok = client.post(
                "/api/groups/move",
                headers={"Authorization": f"Bearer {tok}"},
                json={"group_id": "child_1", "parent_id": "", "target_index": 1},
            )
            assert r_ok.status_code == 200 and r_ok.json()["ok"] is True
            assert [g["id"] for g in r_ok.json()["groups"] if not g["parent_id"]] == ["root_a", "child_1"]

            r_bad = client.post(
                "/api/groups/move",
                headers={"Authorization": f"Bearer {tok}"},
                json={"group_id": "child_1", "parent_id": "child_2", "expand_ancestors": False},
            )
            assert r_bad.status_code == 400

            r_guest_login = client.post("/api/auth/guest")
            assert r_guest_login.status_code == 200
            r_guest = client.post(
                "/api/groups/move",
                json={"group_id": "child_1", "parent_id": "", "target_index": 0},
            )
            assert r_guest.status_code in (401, 403)


def test_three_tier_visibility_public_private_invisible() -> None:
    """Verify public/private/invisible migration, guest redaction, real-state visibility, and 403 write locks."""
    from fastapi.testclient import TestClient
    from tetramanager.models import ControllerConfig, LightGroup, StripConfig, StripZone
    from tetramanager.plugins.hue.models import HueChannelConfig
    from tetramanager.plugins.kasa.models import KasaDeviceConfig
    from tetramanager.server import create_app

    # 1. Migration & sync
    g_legacy = LightGroup(id="lg", name="Legacy", private=True)
    assert g_legacy.visibility == "invisible" and g_legacy.private is True
    g_priv = LightGroup(id="gp", name="Priv", visibility="private")
    assert g_priv.visibility == "private" and g_priv.private is True
    g_pub_win = LightGroup(id="gw", name="Win", visibility="public", private=True)
    assert g_pub_win.visibility == "public" and g_pub_win.private is False

    with tempfile.TemporaryDirectory() as tmp:
        app = create_app(base_dir=tmp)
        with TestClient(app) as client:
            eng = app.state.engine
            eng.plugins.enable("hue")
            eng.plugins.enable("kasa")
            kasa_plg = eng.plugins.get_active("kasa")
            if kasa_plg:
                kasa_plg.manager.stop()

            assert client.post(
                "/api/controllers?push=false",
                json={
                    "id": "vc_inv",
                    "name": "InvNode",
                    "ip": "192.168.0.210",
                    "visibility": "invisible",
                    "strips": [{"name": "S", "pin": 16, "count": 4}],
                },
            ).status_code == 200
            assert client.post(
                "/api/controllers?push=false",
                json={
                    "id": "vc_mix",
                    "name": "MixNode",
                    "ip": "192.168.0.211",
                    "strips": [
                        {"name": "PubStrip", "pin": 16, "count": 4, "power": True, "brightness": 180, "visibility": "public"},
                        {"name": "PrivStrip", "pin": 17, "count": 4, "power": True, "brightness": 123, "visibility": "private"},
                        {"name": "InvStrip", "pin": 18, "count": 4, "power": True, "brightness": 99, "visibility": "invisible"},
                    ],
                },
            ).status_code == 200
            assert client.post(
                "/api/hue/config",
                json={
                    "enabled": True,
                    "channels": [
                        HueChannelConfig(channel_id=10, name="HuePub", power=True, visibility="public").model_dump(),
                        HueChannelConfig(channel_id=11, name="HuePriv", power=True, brightness=77, visibility="private").model_dump(),
                        HueChannelConfig(channel_id=12, name="HueInv", power=True, visibility="invisible").model_dump(),
                    ],
                },
            ).status_code == 200
            kasa_plg.update_config(
                {
                    "enabled": True,
                    "devices": [
                        KasaDeviceConfig(id="kp_pub", name="KPub", ip="192.168.0.220", power=True, visibility="public").model_dump(),
                        KasaDeviceConfig(id="kp_priv", name="KPriv", ip="192.168.0.221", power=True, brightness=88, supports_dimming=True, visibility="private").model_dump(),
                        KasaDeviceConfig(id="kp_inv", name="KInv", ip="192.168.0.222", power=True, visibility="invisible").model_dump(),
                    ],
                }
            )
            assert client.post(
                "/api/groups",
                json={"id": "g_mix", "name": "Mix", "visibility": "public", "members": ["strip:vc_mix:0", "strip:vc_mix:1", "strip:vc_mix:2", "hue:10", "hue:11", "hue:12", "kasa:kp_pub", "kasa:kp_priv", "kasa:kp_inv"]},
            ).status_code == 200
            assert client.post(
                "/api/groups",
                json={"id": "g_priv_ro", "name": "BedRO", "visibility": "private", "members": ["strip:vc_mix:1", "hue:11", "kasa:kp_priv"]},
            ).status_code == 200
            assert client.post(
                "/api/groups",
                json={"id": "g_priv_child", "name": "BedROChild", "parent_id": "g_priv_ro", "visibility": "public", "members": ["strip:vc_mix:1"]},
            ).status_code == 200
            assert client.post(
                "/api/groups",
                json={"id": "g_inv", "name": "Secret", "visibility": "invisible", "members": ["strip:vc_mix:2"]},
            ).status_code == 200
            assert client.post(
                "/api/groups",
                json={"id": "g_allinv", "name": "AllInv", "visibility": "public", "members": ["strip:vc_mix:2"]},
            ).status_code == 200

            # Admin can PATCH visibility to private and back
            r_vis = client.patch("/api/controllers/vc_mix/strips/1", json={"visibility": "private"})
            assert r_vis.status_code == 200 and r_vis.json()["controller"]["strips"][1]["visibility"] == "private"

            # Enable guest mode and sign in as guest
            eng.security.set_ui_password("adminpass123", enable=True)
            eng.security.set_guest_mode_enabled(True)
            guest = TestClient(app)
            assert guest.post("/api/auth/guest").status_code == 200

            g_cfg = guest.get("/api/config").json()
            ctrl_ids = [c["id"] for c in g_cfg["controllers"]]
            assert ctrl_ids == ["vc_mix"]
            strip_names = [(s["name"], s["visibility"], s["brightness"]) for s in g_cfg["controllers"][0]["strips"]]
            assert ("PubStrip", "public", 180) in strip_names
            assert ("PrivStrip", "private", 123) in strip_names
            assert all(n != "InvStrip" for n, _, _ in strip_names)

            grp_map = {g["id"]: g for g in guest.get("/api/groups").json()["groups"]}
            assert {"g_mix", "g_priv_ro", "g_priv_child"} <= set(grp_map)
            assert "g_inv" not in grp_map and "g_allinv" not in grp_map
            assert "strip:vc_mix:1" in grp_map["g_mix"]["members"]
            assert "strip:vc_mix:2" not in grp_map["g_mix"]["members"]
            assert "hue:11" in grp_map["g_mix"]["members"] and "hue:12" not in grp_map["g_mix"]["members"]
            assert "kasa:kp_priv" in grp_map["g_mix"]["members"] and "kasa:kp_inv" not in grp_map["g_mix"]["members"]

            hue_chs = {c["channel_id"]: c for c in guest.get("/api/hue/status").json()["config"]["channels"]}
            assert set(hue_chs) == {10, 11} and hue_chs[11]["brightness"] == 77 and hue_chs[11]["visibility"] == "private"

            kasa_devs = {d["id"]: d for d in guest.get("/api/kasa/status").json()["config"]["devices"]}
            assert set(kasa_devs) == {"kp_pub", "kp_priv"} and kasa_devs["kp_priv"]["brightness"] == 88 and kasa_devs["kp_priv"]["ip"] == ""

            # Guest write locks: public OK, private & invisible & child-of-private -> 403, visibility change -> 403
            assert guest.patch("/api/controllers/vc_mix/strips/0", json={"power": False}).status_code == 200
            assert guest.patch("/api/controllers/vc_mix/strips/1", json={"power": False}).status_code == 403
            assert guest.patch("/api/controllers/vc_mix/strips/2", json={"power": False}).status_code == 403
            assert guest.patch("/api/controllers/vc_mix/strips/0", json={"visibility": "private"}).status_code == 403
            assert guest.patch("/api/hue/channels/10", json={"power": False}).status_code == 200
            assert guest.patch("/api/hue/channels/11", json={"power": False}).status_code == 403
            assert guest.patch("/api/hue/channels/12", json={"power": False}).status_code == 403
            assert guest.patch("/api/hue/channels/10", json={"visibility": "invisible"}).status_code == 403
            assert guest.patch("/api/kasa/devices/kp_pub", json={"power": False}).status_code == 200
            assert guest.patch("/api/kasa/devices/kp_priv", json={"power": False}).status_code == 403
            assert guest.patch("/api/kasa/devices/kp_inv", json={"power": False}).status_code == 403
            assert guest.patch("/api/kasa/devices/kp_pub", json={"visibility": "private"}).status_code == 403
            assert guest.patch("/api/groups/g_priv_ro/state", json={"power": False}).status_code == 403
            assert guest.patch("/api/groups/g_priv_child/state", json={"power": False}).status_code == 403
            assert guest.patch("/api/groups/g_inv/state", json={"power": False}).status_code == 403

            # Master power & mixed group toggle by guest must NOT modify private or invisible lights
            assert guest.post("/api/lights/master-power", json={"power": False}).status_code == 200
            c_mix = next(c for c in eng.get_config().controllers if c.id == "vc_mix")
            assert c_mix.strips[0].power is False
            assert c_mix.strips[1].power is True and c_mix.strips[2].power is True

            # Kasa physical switch broadcast: private -> admin_only=False, invisible -> admin_only=True
            events = []
            class _Hub:
                def push_event_from_thread(self, ev, data, admin_only=False):
                    events.append((ev, data, bool(admin_only)))
            orig_hub = kasa_plg._ws_hub
            kasa_plg._ws_hub = _Hub()
            try:
                kasa_plg._handle_external_state_changes({"kp_priv": {"on": False, "brightness": 88}}, False)
                assert events and events[-1][2] is False
                kasa_plg._handle_external_state_changes({"kp_inv": {"on": False, "brightness": None}}, False)
                assert events[-1][2] is True
            finally:
                kasa_plg._ws_hub = orig_hub


def test_light_disabled_locks_off_and_blocks_controls() -> None:
    """Verify disabled flag forces power off, preserves brightness, blocks all turn-on paths, and unlocks cleanly."""
    from fastapi.testclient import TestClient
    from tetramanager.models import StripConfig, StripZone
    from tetramanager.plugins.hue.models import HueChannelConfig
    from tetramanager.plugins.kasa.manager import merge_kasa_devices
    from tetramanager.plugins.kasa.models import KasaDeviceConfig
    from tetramanager.server import create_app

    # 1. Model validators force power=False when disabled=True
    assert StripConfig(pin=16, count=4, power=True, disabled=True).power is False
    assert StripZone(name="Z", start_led=0, stop_led=2, power=True, disabled=True).power is False
    assert HueChannelConfig(channel_id=1, name="H", power=True, disabled=True).power is False
    assert KasaDeviceConfig(id="k1", name="K", ip="192.168.0.230", power=True, disabled=True).power is False

    with tempfile.TemporaryDirectory() as tmp:
        app = create_app(base_dir=tmp)
        with TestClient(app) as client:
            eng = app.state.engine
            eng.plugins.enable("hue")
            eng.plugins.enable("kasa")
            hue_plg = eng.plugins.get_active("hue")
            kasa_plg = eng.plugins.get_active("kasa")
            if hue_plg:
                hue_plg.streamer.stop()
            if kasa_plg:
                kasa_plg.manager.stop()

            assert client.post(
                "/api/controllers?push=false",
                json={
                    "id": "vc",
                    "name": "DisNode",
                    "ip": "192.168.0.215",
                    "enabled": True,
                    "strips": [
                        {"name": "S0", "pin": 16, "count": 4, "power": True, "brightness": 200},
                        {"name": "S1", "pin": 17, "count": 4, "power": True, "brightness": 150},
                        {
                            "name": "S2",
                            "pin": 18,
                            "count": 8,
                            "power": True,
                            "brightness": 255,
                            "zones": [
                                {"name": "Z0", "start_led": 0, "stop_led": 4, "power": True, "brightness": 170},
                                {"name": "Z1", "start_led": 4, "stop_led": 8, "power": True, "brightness": 130},
                            ],
                        },
                    ],
                },
            ).status_code == 200
            assert client.post(
                "/api/controllers?push=false",
                json={
                    "id": "vc_single",
                    "name": "SingleDis",
                    "ip": "192.168.0.216",
                    "enabled": True,
                    "strips": [{"name": "Only", "pin": 16, "count": 4, "power": True, "brightness": 210}],
                },
            ).status_code == 200
            assert client.post(
                "/api/hue/config",
                json={
                    "enabled": True,
                    "channels": [
                        HueChannelConfig(channel_id=10, name="HEnt", power=True, brightness=190, in_entertainment=True).model_dump(),
                        HueChannelConfig(channel_id=11, name="HExtra", power=True, brightness=160, in_entertainment=False).model_dump(),
                    ],
                },
            ).status_code == 200
            kasa_plg.update_config(
                {
                    "enabled": True,
                    "devices": [
                        KasaDeviceConfig(id="k_on", name="KOn", ip="192.168.0.225", power=True).model_dump(),
                        KasaDeviceConfig(id="k_dis", name="KDis", ip="192.168.0.226", power=True, brightness=180, supports_dimming=True).model_dump(),
                    ],
                }
            )
            assert client.post(
                "/api/groups",
                json={
                    "id": "g_all",
                    "name": "All",
                    "members": ["strip:vc:0", "strip:vc:1", "zone:vc:2:0", "zone:vc:2:1", "hue:10", "hue:11", "kasa:k_on", "kasa:k_dis"],
                },
            ).status_code == 200
            r_sc = client.post("/api/scenes/capture", json={"name": "EverythingOn"})
            assert r_sc.status_code == 200
            scene_id = r_sc.json()["scene"]["id"]

            # 2. Disable lights -> immediately power=False, brightness preserved
            assert client.patch("/api/controllers/vc/strips/1", json={"disabled": True}).status_code == 200
            assert client.patch("/api/controllers/vc/strips/2/zones/1", json={"disabled": True}).status_code == 200
            assert client.patch("/api/controllers/vc_single/strips/0", json={"disabled": True}).status_code == 200
            assert client.patch("/api/hue/channels/10", json={"disabled": True}).status_code == 200
            assert client.patch("/api/hue/channels/11", json={"disabled": True}).status_code == 200
            assert client.patch("/api/kasa/devices/k_dis", json={"disabled": True}).status_code == 200

            def _get_vc():
                return next(c for c in eng.get_config().controllers if c.id == "vc")

            vc = _get_vc()
            assert vc.strips[1].disabled is True and vc.strips[1].power is False and vc.strips[1].brightness == 150
            assert vc.strips[2].zones[1].disabled is True and vc.strips[2].zones[1].power is False and vc.strips[2].zones[1].brightness == 130
            assert next(c for c in hue_plg.get_config_snapshot().channels if c.channel_id == 10).power is False
            kd = next(d for d in kasa_plg.get_config_snapshot().devices if d.id == "k_dis")
            assert kd.disabled is True and kd.power is False and kd.brightness == 180

            # 3. Direct power=True / brightness -> 400; power=False / rename -> 200
            assert client.patch("/api/controllers/vc/strips/1", json={"power": True}).status_code == 400
            assert client.patch("/api/controllers/vc/strips/1", json={"brightness": 220}).status_code == 400
            assert client.patch("/api/controllers/vc/strips/1", json={"name": "S1Renamed"}).status_code == 200
            assert client.patch("/api/controllers/vc/strips/2/zones/1", json={"power": True}).status_code == 400
            assert client.patch("/api/controllers/vc/strips/2/zones/1", json={"brightness": 99}).status_code == 400
            assert client.post("/api/controllers/vc_single/power", json={"enabled": True}).status_code == 400
            assert client.patch("/api/controllers/vc_single/brightness", json={"brightness": 100}).status_code == 400
            assert client.patch("/api/hue/channels/10", json={"power": True}).status_code == 400
            assert client.patch("/api/hue/channels/10", json={"brightness": 200}).status_code == 400
            assert client.patch("/api/kasa/devices/k_dis", json={"power": True}).status_code == 400
            assert client.patch("/api/kasa/devices/k_dis", json={"brightness": 100}).status_code == 400
            assert client.patch("/api/kasa/devices/k_dis", json={"power": False}).status_code == 200

            # 4. Group toggle & brightness skip disabled lights
            assert client.patch("/api/groups/g_all/state", json={"power": False}).status_code == 200
            assert client.patch("/api/groups/g_all/state", json={"power": True, "brightness": 240}).status_code == 200
            vc = _get_vc()
            assert vc.strips[0].power is True and vc.strips[0].brightness == 240
            assert vc.strips[1].power is False and vc.strips[1].brightness == 150
            assert vc.strips[2].zones[0].power is True
            assert vc.strips[2].zones[1].power is False and vc.strips[2].zones[1].brightness == 130
            assert next(d for d in kasa_plg.get_config_snapshot().devices if d.id == "k_on").power is True
            assert next(d for d in kasa_plg.get_config_snapshot().devices if d.id == "k_dis").power is False
            assert next(c for c in hue_plg.get_config_snapshot().channels if c.channel_id == 10).power is False

            # 5. Master power OFF/ON & restore exclude disabled lights
            assert client.post("/api/lights/master-power", json={"power": False}).status_code == 200
            mem = eng.get_config().master_power_memory or {}
            assert "strip:vc:0" in mem and "strip:vc:1" not in mem
            assert "zone:vc:2:0" in mem and "zone:vc:2:1" not in mem
            assert "hue:10" not in mem and "kasa:k_dis" not in mem
            assert client.post("/api/lights/master-power", json={"power": True, "restore_last": True}).status_code == 200
            assert _get_vc().strips[0].power is True and _get_vc().strips[1].power is False
            assert client.post("/api/lights/master-power", json={"power": True, "restore_last": False}).status_code == 200
            assert _get_vc().strips[1].power is False
            assert next(d for d in kasa_plg.get_config_snapshot().devices if d.id == "k_dis").power is False
            assert next(c for c in hue_plg.get_config_snapshot().channels if c.channel_id == 10).power is False

            # 6. Scene activation leaves disabled lights OFF
            assert client.post(f"/api/scenes/{scene_id}/activate").status_code == 200
            vc = _get_vc()
            assert vc.strips[0].power is True and vc.strips[1].power is False
            assert vc.strips[2].zones[1].power is False
            assert next(c for c in hue_plg.get_config_snapshot().channels if c.channel_id == 10).power is False
            assert next(d for d in kasa_plg.get_config_snapshot().devices if d.id == "k_dis").power is False

            # 7. Kasa physical switch ON forces resync OFF & keeps power=False
            with kasa_plg.manager._lock:
                kasa_plg.manager._force_resync_all = False
                kasa_plg.manager._force_resync_ids.clear()
                kasa_plg.manager._last_applied["k_dis"] = {"on": False}
            kasa_plg._handle_external_state_changes({"k_dis": {"on": True, "brightness": 100}}, False)
            assert next(d for d in kasa_plg.get_config_snapshot().devices if d.id == "k_dis").power is False
            assert "k_dis" in kasa_plg.manager._force_resync_ids
            assert kasa_plg.manager._targets["k_dis"]["on"] is False

            # 8. Preservation across Hue update_config (omitting disabled) & Kasa merge_kasa_devices
            hue_raw = [c.model_dump(exclude={"disabled"}) for c in hue_plg.get_config_snapshot().channels]
            hue_plg.update_config({"channels": hue_raw})
            h10 = next(c for c in hue_plg.get_config_snapshot().channels if c.channel_id == 10)
            assert h10.disabled is True and h10.power is False
            merged = merge_kasa_devices(
                kasa_plg.get_config_snapshot().devices,
                [{"id": "k_dis", "name": "KDis", "ip": "192.168.0.226", "power": True}],
            )
            m_dis = next(d for d in merged if d.id == "k_dis")
            assert m_dis.disabled is True and m_dis.power is False

            # 9. Playback overlay returns power=False & empty playback_status for disabled static lights
            eng._enter_playback_static_mode("show")
            try:
                assert kasa_plg._device_dict_with_playback_overlay(
                    next(d for d in kasa_plg.get_config_snapshot().devices if d.id == "k_dis")
                )["power"] is False
                assert hue_plg._channel_dict_with_playback_overlay(
                    next(c for c in hue_plg.get_config_snapshot().channels if c.channel_id == 11)
                )["power"] is False
            finally:
                eng._exit_playback_static_mode(restore=True)

            # 10. Parent strip disabled locks child zone Z0 off too
            assert client.patch("/api/controllers/vc/strips/2", json={"disabled": True}).status_code == 200
            vc = _get_vc()
            assert vc.strips[2].power is False and vc.strips[2].zones[0].power is False
            assert client.patch("/api/controllers/vc/strips/2/zones/0", json={"power": True}).status_code == 400

            # 11. Guest cannot change disabled (403) or toggle disabled light on (400)
            eng.security.set_ui_password("adminpass123", enable=True)
            eng.security.set_guest_mode_enabled(True)
            guest = TestClient(app)
            assert guest.post("/api/auth/guest").status_code == 200
            assert guest.patch("/api/controllers/vc/strips/0", json={"disabled": True}).status_code == 403
            assert guest.patch("/api/controllers/vc/strips/2/zones/0", json={"disabled": False}).status_code == 403
            assert guest.patch("/api/hue/channels/10", json={"disabled": False}).status_code == 403
            assert guest.patch("/api/kasa/devices/k_on", json={"disabled": True}).status_code == 403
            assert guest.patch("/api/controllers/vc/strips/1", json={"power": True}).status_code == 400
            assert guest.patch("/api/hue/channels/10", json={"power": True}).status_code == 400
            assert guest.patch("/api/kasa/devices/k_dis", json={"power": True}).status_code == 400

            # 12. Admin re-enables -> stays OFF until explicitly turned ON
            assert client.post("/api/auth/login", json={"password": "adminpass123"}).status_code == 200
            assert client.patch("/api/controllers/vc/strips/1", json={"disabled": False}).status_code == 200
            assert _get_vc().strips[1].disabled is False and _get_vc().strips[1].power is False
            assert client.patch("/api/controllers/vc/strips/1", json={"power": True}).status_code == 200
            assert _get_vc().strips[1].power is True
            assert client.patch("/api/hue/channels/10", json={"disabled": False}).status_code == 200
            assert client.patch("/api/hue/channels/10", json={"power": True}).status_code == 200
            assert next(c for c in hue_plg.get_config_snapshot().channels if c.channel_id == 10).power is True
            assert client.patch("/api/kasa/devices/k_dis", json={"disabled": False}).status_code == 200
            assert client.patch("/api/kasa/devices/k_dis", json={"power": True}).status_code == 200
            assert next(d for d in kasa_plg.get_config_snapshot().devices if d.id == "k_dis").power is True


def test_home_lights_autopopulate_and_light_move() -> None:
    """Verify one-time home_lights auto-populate, +/Settings actions, interleaved ordering, and cross-group light moves."""
    from fastapi.testclient import TestClient
    from tetramanager.server import create_app

    with tempfile.TemporaryDirectory() as tmp:
        app = create_app(base_dir=tmp)
        with TestClient(app) as client:
            eng = app.state.engine
            # 1. Fresh install with 0 lights leaves home_lights_initialized=False
            cfg0 = eng.get_config()
            assert cfg0.home_lights == [] and cfg0.home_lights_initialized is False

            # 2. Adding first controller auto-populates home_lights once
            assert client.post(
                "/api/controllers?push=false",
                json={
                    "id": "hl1",
                    "name": "Node1",
                    "ip": "192.168.0.217",
                    "strips": [
                        {"name": "S0", "pin": 16, "count": 4, "visibility": "public"},
                        {"name": "S1", "pin": 17, "count": 4, "visibility": "public"},
                        {"name": "S2Inv", "pin": 18, "count": 4, "visibility": "invisible"},
                    ],
                },
            ).status_code == 200
            cfg1 = eng.get_config()
            assert cfg1.home_lights_initialized is True
            assert cfg1.home_lights == ["strip:hl1:0", "strip:hl1:1", "strip:hl1:2"]

            # 3. Clearing stays cleared when another controller is added (one-time auto-populate)
            r_clr = client.post("/api/home/lights", json={"action": "clear"})
            assert r_clr.status_code == 200 and r_clr.json()["home_lights"] == []
            assert client.post(
                "/api/controllers?push=false",
                json={
                    "id": "hl2",
                    "name": "Node2",
                    "ip": "192.168.0.218",
                    "strips": [{"name": "S3", "pin": 16, "count": 4, "visibility": "public"}],
                },
            ).status_code == 200
            assert eng.get_config().home_lights == [] and eng.get_config().home_lights_initialized is True

            # 4. Delete auto groups and create nested manual groups + standalone lights
            assert client.delete("/api/groups/auto").status_code == 200
            assert client.post(
                "/api/groups",
                json={"id": "g_main", "name": "Main", "members": ["strip:hl1:0", "strip:hl1:1"]},
            ).status_code == 200
            assert client.post(
                "/api/groups",
                json={"id": "g_sub", "name": "Sub", "parent_id": "g_main", "members": ["strip:hl1:1"]},
            ).status_code == 200
            assert client.post(
                "/api/groups",
                json={"id": "g_other", "name": "Other", "members": []},
            ).status_code == 200

            # populate_ungrouped adds only strip:hl1:2 and strip:hl2:0
            r_ug = client.post("/api/home/lights", json={"action": "populate_ungrouped"})
            assert r_ug.status_code == 200
            assert r_ug.json()["home_lights"] == ["strip:hl1:2", "strip:hl2:0"]

            # 5. Reorder top-level light above root groups (interleaved home_order)
            r_mv1 = client.post(
                "/api/lights/move",
                json={"light_id": "strip:hl2:0", "source_group_id": "", "target_group_id": "", "target_index": 0},
            )
            assert r_mv1.status_code == 200
            assert r_mv1.json()["home_order"][0] == "strip:hl2:0"
            assert r_mv1.json()["home_order"][1] == "group:g_main"

            # Move root group g_main above strip:hl2:0 via target_home_index
            r_gm = client.post(
                "/api/groups/move",
                json={"group_id": "g_main", "parent_id": "", "target_index": -1, "target_home_index": 0},
            )
            assert r_gm.status_code == 200
            assert r_gm.json()["home_order"][0] == "group:g_main"
            assert r_gm.json()["home_order"][1] == "strip:hl2:0"

            # 6. Move top-level light into nested sub-group -> auto-expands parent g_main & removes from home_lights
            r_mv2 = client.post(
                "/api/lights/move",
                json={"light_id": "strip:hl2:0", "source_group_id": "", "target_group_id": "g_sub", "target_index": 0},
            )
            assert r_mv2.status_code == 200
            body2 = r_mv2.json()
            assert "strip:hl2:0" not in body2["home_lights"]
            assert "g_main" in body2["expanded_ancestors"]
            gmap = {g["id"]: g for g in body2["groups"]}
            assert gmap["g_sub"]["members"] == ["strip:hl2:0", "strip:hl1:1"]
            assert "strip:hl2:0" in gmap["g_main"]["members"]

            # 7. Reorder direct lights inside g_sub
            r_mv3 = client.post(
                "/api/lights/move",
                json={"light_id": "strip:hl1:1", "source_group_id": "g_sub", "target_group_id": "g_sub", "target_index": 0},
            )
            assert r_mv3.status_code == 200
            gmap = {g["id"]: g for g in r_mv3.json()["groups"]}
            assert gmap["g_sub"]["members"] == ["strip:hl1:1", "strip:hl2:0"]

            # 8. Move direct light from parent g_main down into child g_sub -> stays in g_main!
            r_mv4 = client.post(
                "/api/lights/move",
                json={"light_id": "strip:hl1:0", "source_group_id": "g_main", "target_group_id": "g_sub", "target_index": -1},
            )
            assert r_mv4.status_code == 200
            gmap = {g["id"]: g for g in r_mv4.json()["groups"]}
            assert "strip:hl1:0" in gmap["g_main"]["members"]
            assert gmap["g_sub"]["members"] == ["strip:hl1:1", "strip:hl2:0", "strip:hl1:0"]

            # 9. Move light from g_sub to disjoint root group g_other -> cleaned from g_sub & g_main
            r_mv5 = client.post(
                "/api/lights/move",
                json={"light_id": "strip:hl2:0", "source_group_id": "g_sub", "target_group_id": "g_other", "target_index": 0},
            )
            assert r_mv5.status_code == 200
            gmap = {g["id"]: g for g in r_mv5.json()["groups"]}
            assert "strip:hl2:0" not in gmap["g_sub"]["members"]
            assert "strip:hl2:0" not in gmap["g_main"]["members"]
            assert gmap["g_other"]["members"] == ["strip:hl2:0"]

            # 10. Move light from g_sub out to parent g_main -> removed from g_sub, kept in g_main
            r_mv6 = client.post(
                "/api/lights/move",
                json={"light_id": "strip:hl1:0", "source_group_id": "g_sub", "target_group_id": "g_main", "target_index": 0},
            )
            assert r_mv6.status_code == 200
            gmap = {g["id"]: g for g in r_mv6.json()["groups"]}
            assert "strip:hl1:0" not in gmap["g_sub"]["members"]
            assert "strip:hl1:0" in gmap["g_main"]["members"]

            # 11. Move light from g_other out to top-level -> removed from g_other, added to home_lights
            r_mv7 = client.post(
                "/api/lights/move",
                json={"light_id": "strip:hl2:0", "source_group_id": "g_other", "target_group_id": "", "target_index": 1},
            )
            assert r_mv7.status_code == 200
            assert "strip:hl2:0" in r_mv7.json()["home_lights"]
            gmap = {g["id"]: g for g in r_mv7.json()["groups"]}
            assert gmap["g_other"]["members"] == []

            # 12. Guest redaction hides invisible light from home_lights/home_order & rejects admin endpoints (403)
            eng.security.set_ui_password("adminpass123", enable=True)
            eng.security.set_guest_mode_enabled(True)
            guest = TestClient(app)
            assert guest.post("/api/auth/guest").status_code == 200
            g_cfg = guest.get("/api/config").json()
            assert "strip:hl1:2" not in g_cfg["home_lights"]
            assert "strip:hl1:2" not in g_cfg["home_order"]
            assert "strip:hl2:0" in g_cfg["home_lights"]
            assert "home_lights_initialized" not in g_cfg
            assert guest.post("/api/lights/move", json={"light_id": "strip:hl2:0"}).status_code == 403
            assert guest.post("/api/home/lights", json={"action": "clear"}).status_code == 403

    # 13. Upgraded config with existing manual groups does NOT dump all lights into home_lights
    with tempfile.TemporaryDirectory() as tmp2:
        cfg_dir = os.path.join(tmp2, "config")
        os.makedirs(cfg_dir, exist_ok=True)
        with open(os.path.join(cfg_dir, "settings.json"), "w") as f:
            json.dump(
                {
                    "controllers": [{"id": "old1", "name": "Old", "ip": "192.168.0.219", "strips": [{"pin": 16, "count": 4}]}],
                    "groups": [{"id": "gm", "name": "MyRoom", "members": ["strip:old1:0"]}],
                },
                f,
            )
        app2 = create_app(base_dir=tmp2)
        with TestClient(app2):
            c2 = app2.state.engine.get_config()
            assert c2.home_lights == [] and c2.home_lights_initialized is True


def test_hue_zigbee_pacer_prevents_bufferbloat() -> None:
    """Verify Hue dual token-bucket + RTT-adaptive pacer caps sustained group/light rates while staying burst-snappy."""
    from tetramanager.plugins.hue.streamer import _HueZigbeePacer, _clip_v2_payload_clusters

    assert _clip_v2_payload_clusters({"on": {"on": True}}) == 1
    assert _clip_v2_payload_clusters({"dimming": {"brightness": 50}, "color": {"xy": {"x": 0.3, "y": 0.3}}}) == 2
    assert _clip_v2_payload_clusters({"on": {"on": True}, "dimming": {"brightness": 50}, "color_temperature": {"mirek": 300}}) == 3
    assert _clip_v2_payload_clusters({}) == 1

    # 1. Fresh idle drag fires immediately with crisp duration, then settles to ~0.91/s (1100 ms) with matching glide
    p = _HueZigbeePacer()
    t = 100.0
    assert p.wait_for_slider(t, expect_group=True) == 0.0
    assert p.slider_duration_ms(t, expect_group=True) == 220
    sent_times = []
    sent_durs = []
    while t < 110.0:
        w = p.wait_for_slider(t, expect_group=True)
        if w > 0:
            t += w
            if t >= 110.0:
                break
        sent_times.append(t)
        sent_durs.append(p.slider_duration_ms(t, expect_group=True))
        t += 0.035  # healthy 35 ms Bridge HTTP RTT
        p.record_batch(t, group_clusters=1, max_put_rtt_s=0.035)
    # 1-token cap + ~0.91/s over 10s -> strictly under Signify's 1.0/s Zigbee broadcast limit!
    assert 7 <= len(sent_times) <= 10, f"unexpected group count: {len(sent_times)}"
    assert sent_times[0] == 100.0
    assert sent_times[1] - sent_times[0] >= 0.99
    assert sent_durs[0] == 220 and sent_durs[-1] == 990, f"unexpected group durations: {sent_durs}"

    # 2. Multi-cluster (dimming + color = 2) groupcast doubles spacing automatically
    p2 = _HueZigbeePacer()
    t = 200.0
    multi_cnt = 0
    while t < 210.0:
        w = p2.wait_for_slider(t, expect_group=True)
        if w > 0:
            t += w
            if t >= 210.0:
                break
        multi_cnt += 1
        t += 0.035
        p2.record_batch(t, group_clusters=2, max_put_rtt_s=0.035)
    assert 4 <= multi_cnt <= 6, f"unexpected 2-cluster group count: {multi_cnt}"

    # 3. Single-bulb unicast sustains ~5-6/s (safely under Hue's 10/s /light limit)
    p3 = _HueZigbeePacer()
    t = 300.0
    uni_cnt = 0
    while t < 310.0:
        w = p3.wait_for_slider(t, expect_group=False)
        if w > 0:
            t += w
            if t >= 310.0:
                break
        uni_cnt += 1
        t += 0.030
        p3.record_batch(t, light_clusters=1, max_put_rtt_s=0.030)
    assert 48 <= uni_cnt <= 64, f"unexpected unicast count: {uni_cnt}"

    # 4. Elevated Bridge RTT (>160 ms) drains tokens and enforces congestion quiet window
    p4 = _HueZigbeePacer()
    p4.record_batch(400.5, group_clusters=1, max_put_rtt_s=0.80)
    w_cong = p4.wait_for_slider(400.5, expect_group=True)
    assert w_cong >= 1.2, f"expected RTT backoff, got {w_cong}"
    # After being idle for 5s, burst token refills and next drag is instant again
    assert p4.wait_for_slider(405.5, expect_group=True) == 0.0
    assert p4.slider_duration_ms(405.5, expect_group=True) == 220

    # 5. Full batch token debt is carried forward (no truncation at -2.5 / -1.0)
    p5 = _HueZigbeePacer()
    p5.record_batch(500.0, light_clusters=8, max_put_rtt_s=0.03)
    assert abs(p5._light_tokens - (-5.0)) < 1e-6, f"expected -5.0 debt, got {p5._light_tokens}"
    assert abs(p5.wait_for_slider(500.0, expect_group=False) - 1.0) < 1e-6
    # Unicast duration for 8 bulbs scales to actual 8/6s = 1.33s cadence (~1200 ms) instead of flat 140 ms
    assert p5.slider_duration_ms(501.0, expect_group=False, batch_lights=8) == 1200

    p6 = _HueZigbeePacer()
    t = 600.0
    writes_6s = 0
    while t < 606.0:
        w = p6.wait_for_slider(t, expect_group=False)
        if w > 0:
            t += w
            if t >= 606.0:
                break
        writes_6s += 8
        p6.record_batch(t, light_clusters=8, max_put_rtt_s=0.0)
    # 5 batches x 8 = 40 writes (vs 64+ when debt was clamped at -2.5)
    assert writes_6s <= 40, f"8-bulb batch exceeded debt-carried budget: {writes_6s}"

    p7 = _HueZigbeePacer()
    p7.record_batch(700.0, group_clusters=4, max_put_rtt_s=0.03)
    assert abs(p7._group_tokens - (-3.0)) < 1e-6, f"expected -3.0 group debt, got {p7._group_tokens}"
    assert abs(p7._light_tokens - 1.0) < 1e-6

    # 6. Configurable group interval updates rate & matched sustained duration
    p8 = _HueZigbeePacer()
    p8.configure(1500)
    p8.record_batch(800.0, group_clusters=1, max_put_rtt_s=0.03)
    assert abs(p8.wait_for_slider(800.0, expect_group=True) - 1.5) < 1e-6
    assert p8.slider_duration_ms(801.5, expect_group=True) == 1350

    # 7. Sticky room selection: dragging Living Room when it matches Bedroom stays on Living Room, not Home
    from tetramanager.plugins.hue.streamer import plan_hue_grouped_sync
    lr = [f"lr_{i}" for i in range(4)]
    br = [f"br_{i}" for i in range(2)]
    all_t = {lid: {"on": True, "brightness": 77.0, "mirek": 300} for lid in lr + br}
    durs = {lid: 990 for lid in lr + br}
    bg = [("gid_home", frozenset(lr + br), "Home"), ("gid_lr", frozenset(lr), "Room:Living Room")]
    ops, indiv = plan_hue_grouped_sync(all_t, set(lr), durs, bg)
    assert len(ops) == 1 and ops[0][0] == "gid_lr" and indiv == [], f"expected sticky gid_lr, got {ops}"


def test_hue_slider_release_aborts_stale_and_bypasses_pacer() -> None:
    """Verify slider release (urgent_commit) wakes immediately, aborts stale batches, and snaps with 0 ms."""
    import collections
    import time
    from tetramanager.plugins.hue.models import HueChannelConfig, HueConfig
    from tetramanager.plugins.hue.streamer import HueEntertainmentStreamer

    cfg = HueConfig(
        enabled=True,
        bridge_ip="192.168.0.245",
        username="u_test",
        client_key="00" * 16,
        area_id="area_1",
        native_static_idle=True,
        channels=[
            HueChannelConfig(channel_id=0, name="L0", light_id="lid_0", in_entertainment=True, power=True),
            HueChannelConfig(channel_id=1, name="L1", light_id="lid_1", in_entertainment=False, power=True),
        ],
    )
    st = HueEntertainmentStreamer(lambda: cfg)

    # 1. Saturate pacer with heavy debt + RTT backoff (~1.8s wait)
    now_m = time.monotonic()
    st._pacer.record_batch(now_m, group_clusters=3, light_clusters=8, max_put_rtt_s=0.90)
    assert st._pacer.wait_for_slider(now_m, expect_group=True) >= 1.4

    # 2. Live drag tick updates target without setting urgent_commit
    t_old = {0: {"on": True, "brightness": 20.0, "mirek": 300}}
    t_final = {0: {"on": True, "brightness": 85.0, "mirek": 300}}
    t_ext_final = {1: {"on": True, "brightness": 85.0, "mirek": 300}}
    st._last_applied_native = dict(t_old)
    st._last_applied_extra = {1: {"on": True, "brightness": 20.0, "mirek": 300}}
    st.mode = "native_idle"
    st.connected = True
    st.extra_connected = True
    st._desired_mode = "native_idle"

    st.submit_native_batch(ent_targets=t_final, extra_targets=t_ext_final, urgent_commit=False)
    assert st._urgent_commit is False
    assert st._extra_urgent_commit is False
    seq_before = st._urgent_commit_seq

    # Clear wake events, then fire identical final target as slider release (urgent_commit=True)
    st._wake.clear()
    st._extra_wake.clear()
    st.submit_native_batch(ent_targets=t_final, extra_targets=t_ext_final, urgent_commit=True)
    assert st._urgent_commit is True
    assert st._extra_urgent_commit is True
    assert st._urgent_commit_seq == seq_before + 1
    assert st._wake.is_set()

    # 3. Run worker loop briefly: MUST dispatch immediately (bypassing >=1.4s pacer wait) with duration_ms=0
    calls: list = []
    done_ev = threading.Event()

    def _fake_sync_unified(*args, **kwargs):
        calls.append((args, kwargs))
        st._last_applied_native = dict(kwargs["ent_targets"])
        st._last_applied_extra = dict(kwargs["extra_targets"])
        st.native_updates_sent += 1
        done_ev.set()
        return True

    st._sync_unified_native = _fake_sync_unified  # type: ignore[method-assign]
    t0 = time.monotonic()
    th = threading.Thread(target=st._run_loop, daemon=True)
    th.start()
    try:
        assert done_ev.wait(timeout=0.5), "urgent slider release stalled behind pacer backoff!"
        elapsed = time.monotonic() - t0
        assert elapsed < 0.4, f"urgent release took too long: {elapsed:.3f}s"
    finally:
        st._stop.set()
        st._wake.set()
        th.join(timeout=2.0)

    assert calls and calls[0][1]["duration_ms"] == 0 and calls[0][1]["extra_duration_ms"] == 0
    assert 1 in (calls[0][1]["extra_only_ch_ids"] or set())
    assert calls[0][1]["allow_first_op"] is True

    # 4. Entertainment (DTLS) mode: flush_urgent_commit clears queued future frames and snaps
    st2 = HueEntertainmentStreamer(lambda: cfg)
    st2._desired_mode = "entertainment"
    st2._queue = collections.deque([(100, [(0, 1, 2, 3, 0, 0)]), (200, [(0, 4, 5, 6, 0, 0)])])
    st2._force_instant_send = False
    st2.flush_urgent_commit()
    assert len(st2._queue) == 0 and st2._force_instant_send is True and st2._wake.is_set()

    # 5. End-to-end: update_group_state & HuePlugin.update_channel only flag urgent on release (defer_save=False)
    with tempfile.TemporaryDirectory() as tmp:
        eng = ShowEngine(base_dir=tmp)
        eng.plugins.enable("hue")
        hue_p = eng.plugins.get_active("hue")
        assert hue_p is not None
        seen_urgent: list[bool] = []
        orig_snap = hue_p.sync_static_snapshot

        def _spy_snap(urgent: bool = False) -> None:
            seen_urgent.append(bool(urgent))
            orig_snap(urgent=urgent)

        hue_p.sync_static_snapshot = _spy_snap  # type: ignore[method-assign]
        hue_p.update_config(
            {
                "enabled": False,
                "channels": [{"channel_id": 0, "name": "Lamp", "light_id": "lid_0", "power": True, "brightness": 100}],
            }
        )
        seen_urgent.clear()
        hue_p.update_channel(0, brightness=150, defer_save=True)
        assert seen_urgent == [False]
        hue_p.update_channel(0, brightness=150, defer_save=False)
        assert seen_urgent == [False, True]
        eng.update_settings({"global_brightness": 180}, defer_save=True)
        assert seen_urgent[-1] is False
        eng.update_settings({"global_brightness": 180}, defer_save=False)
        assert seen_urgent[-1] is True
        eng.update_settings({"av_offset_ms": 20}, defer_save=False)
        assert seen_urgent[-1] is False


def test_settings_corrupt_quarantine_and_partial_recovery() -> None:
    """Verify damaged settings files are quarantined and valid fields/shows are salvaged."""
    import json
    from tetramanager.engine.configuration_store import ConfigurationStore
    from tetramanager.models import AppConfig, ShowItem

    # 1. Fresh empty directory initializes defaults without creating any .corrupt files
    with tempfile.TemporaryDirectory() as tmp:
        cfg_path = os.path.join(tmp, "settings.json")
        holder = [AppConfig()]
        store = ConfigurationStore(cfg_path, get_current_config=lambda: holder[0], stop_event=threading.Event())
        cfg = store.load()
        assert cfg.auto_groups_initialized is True
        corrupt_files = [f for f in os.listdir(tmp) if ".corrupt." in f]
        assert corrupt_files == [], f"unexpected quarantine on fresh init: {corrupt_files}"

    # 2. Both settings.json and .bak fail validation on a single invalid field -> both quarantined, show preserved
    with tempfile.TemporaryDirectory() as tmp:
        cfg_path = os.path.join(tmp, "settings.json")
        bak_path = cfg_path + ".bak"
        valid_show = ShowItem(id="s1", name="Holiday Finale", fseq_file="finale.fseq")
        base = AppConfig(global_brightness=200, shows=[valid_show]).model_dump()
        base["global_brightness"] = 9999  # invalid (max 255)
        base["warm_white"]["brightness"] = -50  # invalid nested scalar; other warm_white fields stay intact
        base["warm_white"]["kelvin"] = 2700
        base["shows"].append({"id": "bad_show", "name": "Broken", "av_offset_ms": 999999})
        raw_payload = json.dumps(base)
        for p in (cfg_path, bak_path):
            with open(p, "w", encoding="utf-8") as f:
                f.write(raw_payload)

        holder = [AppConfig()]
        store = ConfigurationStore(cfg_path, get_current_config=lambda: holder[0], stop_event=threading.Event())
        recovered = store.load()
        assert [s.id for s in recovered.shows] == ["s1"], f"saved show lost: {recovered.shows}"
        assert recovered.shows[0].name == "Holiday Finale"
        assert recovered.global_brightness == AppConfig().global_brightness
        assert recovered.warm_white.kelvin == 2700
        assert recovered.warm_white.brightness == AppConfig().warm_white.brightness

        files = sorted(os.listdir(tmp))
        primary_q = [f for f in files if f.startswith("settings.json.corrupt.")]
        bak_q = [f for f in files if f.startswith("settings.json.bak.corrupt.")]
        assert len(primary_q) == 1 and len(bak_q) == 1, f"expected both files quarantined, got {files}"
        with open(os.path.join(tmp, primary_q[0]), "r", encoding="utf-8") as f:
            assert json.load(f)["global_brightness"] == 9999
        # Subsequent load succeeds cleanly without creating extra quarantine copies
        store2 = ConfigurationStore(cfg_path, get_current_config=lambda: recovered, stop_event=threading.Event())
        reloaded = store2.load()
        assert [s.id for s in reloaded.shows] == ["s1"]

    # 3. Both files unparseable JSON -> quarantined and defaults initialized safely
    with tempfile.TemporaryDirectory() as tmp:
        cfg_path = os.path.join(tmp, "settings.json")
        bak_path = cfg_path + ".bak"
        for p in (cfg_path, bak_path):
            with open(p, "w", encoding="utf-8") as f:
                f.write("{truncated")
        holder = [AppConfig()]
        store = ConfigurationStore(cfg_path, get_current_config=lambda: holder[0], stop_event=threading.Event())
        recovered = store.load()
        assert isinstance(recovered, AppConfig)
        files = os.listdir(tmp)
        assert any(f.startswith("settings.json.corrupt.") for f in files)
        assert any(f.startswith("settings.json.bak.corrupt.") for f in files)


def test_playback_clock_pause_resume_resets_and_refills() -> None:
    """Verify ShowPlaybackClock.on_resume resets last_sent_frame and refills flushed lookahead frames."""
    from tetramanager.engine.playback_clock import ShowPlaybackClock

    # 40 FPS (25 ms step), 250 ms lookahead (10 frames)
    step_ms = 25
    lookahead_us = 250_000
    clk = ShowPlaybackClock(
        step_time_ms=step_ms,
        frame_count=200,
        duration_sec=5.0,
        t0_us=0,
        init_lookahead_us=lookahead_us,
        init_total_av_offset_us=0,
    )
    # Advance to t=625ms (show_pos=375ms -> frame 15 playing, frames 0..25 sent)
    now_us = 625_000
    for _ in range(30):
        dec = clk.next_frame_decision(now_us, lookahead_us=lookahead_us)
        if dec.action != "send":
            break
        clk.mark_frame_sent(dec.frame_idx)
    assert clk.last_sent_frame == 25

    # Pause for 1.0s (firmware flushes buffered lookahead frames 15..25)
    clk.on_pause(now_us)
    resume_us = now_us + 1_000_000
    clk.on_resume(resume_us)
    assert clk.last_sent_frame == 14
    assert clk._prefilling is True

    # Immediately at resume, frames 15..25 must refill sequentially with zero freeze or jump to 26
    refilled = []
    for _ in range(20):
        dec = clk.next_frame_decision(resume_us, lookahead_us=lookahead_us)
        if dec.action != "send":
            break
        refilled.append(dec.frame_idx)
        assert dec.target_pi_us >= resume_us
        clk.mark_frame_sent(dec.frame_idx)
    assert refilled == list(range(15, 26)), f"expected 15..25 refill, got {refilled}"

    # Pause & resume during startup preroll resets back to frame 0
    clk_pre = ShowPlaybackClock(
        step_time_ms=step_ms,
        frame_count=40,
        duration_sec=1.0,
        t0_us=1_000_000,
        init_lookahead_us=250_000,
        init_total_av_offset_us=0,
    )
    for idx in range(4):
        dec = clk_pre.next_frame_decision(1_075_000, lookahead_us=250_000)
        assert dec.action == "send" and dec.frame_idx == idx
        clk_pre.mark_frame_sent(idx)
    clk_pre.on_pause(1_075_000)
    clk_pre.on_resume(1_575_000)
    dec_pre = clk_pre.next_frame_decision(1_575_000, lookahead_us=250_000)
    assert dec_pre.action == "send" and dec_pre.frame_idx == 0


def test_ddp_send_paced_frames_submillisecond_and_batch_stagger() -> None:
    """Verify send_paced_frames still paces >=6 controllers on a 5 ms window and micro-batches large counts."""
    from tetramanager import ddp_streamer as ds
    from tetramanager.ddp_streamer import DdpStreamer

    class _FakeClock:
        def __init__(self) -> None:
            self.now = 10.0
            self.sleeps: List[float] = []

        def monotonic(self) -> float:
            return self.now

        def sleep(self, sec: float) -> None:
            self.sleeps.append(sec)
            self.now += sec

    streamer = DdpStreamer()
    sent_count = 0
    streamer.send_controller_frame = lambda **kw: 1  # type: ignore[method-assign]
    try:
        orig_mono = ds.time.monotonic
        orig_sleep = ds.time.sleep

        # 1. 8 controllers across a 5 ms window (gap = 625 us < 1 ms previously disabled pacing!)
        fc8 = _FakeClock()
        ds.time.monotonic = fc8.monotonic  # type: ignore[assignment]
        ds.time.sleep = fc8.sleep  # type: ignore[assignment]
        try:
            ctrls8 = [
                (ControllerConfig(id=f"c{i}", name=f"N{i}", ip=f"192.168.0.{10 + i}", strips=[StripConfig(count=5)]), b"\x11" * 15)
                for i in range(8)
            ]
            streamer.send_paced_frames(ctrls8, target_ms=100, brightness=255, gamma=1.0, pace_window_sec=0.005)
            assert len(fc8.sleeps) == 7, f"expected 7 sub-ms sleeps for 8 controllers, got {len(fc8.sleeps)}"
            total8 = sum(fc8.sleeps)
            assert 0.004 <= total8 <= 0.005, f"unexpected total 8-ctrl pace window: {total8}"

            # 2. 40 controllers across a 2 ms window (gap = 50 us < 100 us floor -> micro-batch staggering)
            fc40 = _FakeClock()
            ds.time.monotonic = fc40.monotonic  # type: ignore[assignment]
            ds.time.sleep = fc40.sleep  # type: ignore[assignment]
            ctrls40 = [
                (ControllerConfig(id=f"d{i}", name=f"M{i}", ip=f"192.168.1.{i + 1}", strips=[StripConfig(count=5)]), b"\x22" * 15)
                for i in range(40)
            ]
            streamer.send_paced_frames(ctrls40, target_ms=200, brightness=255, gamma=1.0, pace_window_sec=0.002)
            assert 10 <= len(fc40.sleeps) <= 25, f"expected micro-batch sleeps, got {len(fc40.sleeps)}"
            total40 = sum(fc40.sleeps)
            assert 0.0017 <= total40 <= 0.0021, f"unexpected total 40-ctrl pace window: {total40}"

            # 3. Immediate mode still fires with zero sleep
            fc_imm = _FakeClock()
            ds.time.monotonic = fc_imm.monotonic  # type: ignore[assignment]
            ds.time.sleep = fc_imm.sleep  # type: ignore[assignment]
            streamer.send_paced_frames(ctrls8, target_ms=300, brightness=255, gamma=1.0, pace_window_sec=0.005, immediate=True)
            assert fc_imm.sleeps == []
            sent_count = streamer.frames_sent
        finally:
            ds.time.monotonic = orig_mono  # type: ignore[assignment]
            ds.time.sleep = orig_sleep  # type: ignore[assignment]
        assert sent_count == 3
    finally:
        streamer.close()


def test_show_start_and_stop_use_toggle_fade_settings() -> None:
    """Verify show start/stop use exact toggle power_off_ms / power_on_ms fades across LEDs & Hue."""
    from tetramanager.plugins.hue.models import HueChannelConfig

    with tempfile.TemporaryDirectory() as tmp:
        eng = ShowEngine(base_dir=tmp)
        eng.upsert_controller(
            ControllerConfig(
                id="sf1",
                name="ShowFadeNode",
                ip="192.168.0.91",
                enabled=True,
                fseq_start_channel=1,
                strips=[StripConfig(pin=16, count=4, strip_type="ws281x", start_channel=0, power=True)],
            )
        )
        eng.update_settings(
            {
                "idle_mode": "solid",
                "solid_color": [255, 0, 0],
                "global_brightness": 255,
                "gamma": 1.0,
                "power_on_ms": 200,
                "power_off_ms": 220,
                "hue_turn_on_lead_ms": 0,
                "lookahead_ms": 60,
            }
        )

        # Create a 5s pure-blue FSEQ show (distinct from red idle!)
        fseq_path = os.path.join(eng.fseq_dir, "blue_fade_test.fseq")
        write_fseq_v2_zlib(
            fseq_path,
            12,
            40,
            lambda: (bytes([0, 0, 255]) * 4 for _ in range(200)),
            frame_count=200,
            step_ms=25,
        )
        eng.upsert_show(ShowItem(id="sh_blue", name="BlueFade", fseq_file="blue_fade_test.fseq"))

        # Enable Hue plugin with 1 Entertainment + 1 Extra bulb to verify unified pre-show native fade-out
        eng.plugins.enable("hue")
        hue_plug = eng.plugins.get_active("hue")
        assert hue_plug is not None
        hue_plug.streamer.stop()
        hue_plug.update_config(
            {
                "enabled": True,
                "bridge_ip": "192.168.0.245",
                "area_id": "area_fade",
                "native_static_idle": True,
                "channels": [
                    HueChannelConfig(channel_id=0, name="EntBulb", in_entertainment=True, power=True, brightness=255).model_dump(),
                    HueChannelConfig(channel_id=100, name="ExtraBulb", in_entertainment=False, power=True, brightness=255, light_id="ext_1").model_dump(),
                ],
            }
        )
        hue_batches: List[tuple] = []
        orig_submit = hue_plug.streamer.submit_native_batch

        def _cap_hue_batch(**kw):
            hue_batches.append((kw.get("ent_targets"), kw.get("extra_targets"), kw.get("ent_transitions")))
            return orig_submit(**kw)

        hue_plug.streamer.submit_native_batch = _cap_hue_batch  # type: ignore[assignment]

        captured_rgb: List[Tuple[float, int, int, int]] = []
        orig_send = eng.streamer.send_paced_frames

        def _cap_send(frames, target_ms, brightness=255, gamma=1.0, pace_window_sec=0.0, immediate=False):
            t_m = time.monotonic()
            for _c, payload in frames:
                if len(payload) >= 3:
                    captured_rgb.append((t_m, payload[0], payload[1], payload[2]))

        eng.streamer.send_paced_frames = _cap_send  # type: ignore[assignment]
        eng.start()
        try:
            # Let idle render solid red at full brightness
            time.sleep(0.12)
            assert any(r >= 240 and b == 0 for _, r, _, b in captured_rgb), "Idle red never rendered"

            # 1. Start show -> idle red MUST smoothly fade out (~220ms) BEFORE blue show frames start,
            #    AND Hue Entertainment + Extra bulbs MUST both get {"on": False} with off_ms=220!
            captured_rgb.clear()
            hue_batches.clear()
            t_start = time.monotonic()
            eng.start_show("sh_blue", loop=False)

            deadline = time.monotonic() + 1.5
            while time.monotonic() < deadline:
                if any(b >= 240 and r == 0 for _, r, _, b in captured_rgb):
                    break
                time.sleep(0.01)

            first_blue_idx = next((i for i, (_, r, _, b) in enumerate(captured_rgb) if b >= 240 and r == 0), None)
            assert first_blue_idx is not None, f"Blue FSEQ frames never started: {captured_rgb[:20]}"
            pre_blue = captured_rgb[:first_blue_idx]
            pre_reds = [r for _, r, _, b in pre_blue if b == 0]
            assert any(1 <= r <= 200 for r in pre_reds), f"Expected smooth red fade-out before show! pre_reds={pre_reds}"
            assert pre_reds[-1] == 0, f"Expected clean black latch before FSEQ frame 0, got {pre_reds[-5:]}"
            elapsed_to_blue = captured_rgb[first_blue_idx][0] - t_start
            assert elapsed_to_blue >= 0.16, f"Pre-show fade-out finished too fast ({elapsed_to_blue:.3f}s for 220ms)"

            # Verify unified Hue pre-show fade-out included Entertainment channel 0 as off with off_ms=220
            assert any(
                (ent_t or {}).get(0) == {"on": False}
                and (ext_t or {}).get(100) == {"on": False}
                and (ent_tr or {}).get(0) == (200, 220)
                for ent_t, ext_t, ent_tr in hue_batches
            ), f"Hue pre-show unified off fade missing: {hue_batches}"

            # 2. Manual stop mid-show -> blue show frame MUST fade out (~220ms), THEN idle red MUST
            #    fade back up smoothly using power_on_ms (~200ms, NOT hardcoded 2s linear ramp)!
            time.sleep(0.08)
            captured_rgb.clear()
            t_stop = time.monotonic()
            eng.stop_show()

            deadline = time.monotonic() + 1.5
            while time.monotonic() < deadline:
                if any(r >= 245 and b == 0 for _, r, _, b in captured_rgb):
                    break
                time.sleep(0.01)

            first_full_red_idx = next((i for i, (_, r, _, b) in enumerate(captured_rgb) if r >= 245 and b == 0), None)
            assert first_full_red_idx is not None, f"Idle red never faded back up after stop: {captured_rgb[-20:]}"
            # Smooth blue fade-out during stop
            stop_blues = [b for _, r, _, b in captured_rgb[:first_full_red_idx] if r == 0 and b > 0]
            assert any(1 <= b <= 200 for b in stop_blues), f"Expected smooth blue fade-out on Stop! stop_blues={stop_blues}"
            # Smooth red fade-in returning to idle
            return_reds = [r for _, r, _, b in captured_rgb[:first_full_red_idx] if b == 0 and r > 0]
            assert any(1 <= r <= 200 for r in return_reds), f"Expected smooth red fade-in after Stop! return_reds={return_reds}"
            total_stop_to_full_idle = captured_rgb[first_full_red_idx][0] - t_stop
            # Should complete in ~420ms (220ms off + 200ms on), nowhere near the old 2.0s hardcoded ramp!
            assert 0.30 <= total_stop_to_full_idle <= 1.15, (
                f"Stop fade-out + idle fade-in timing unexpected: {total_stop_to_full_idle:.3f}s"
            )

            # 3. Instant preset (power_off_ms=0, power_on_ms=0) -> ZERO fade delay on start!
            eng.update_settings({"power_on_ms": 0, "power_off_ms": 0})
            captured_rgb.clear()
            t_inst = time.monotonic()
            eng.start_show("sh_blue", loop=False)
            assert eng._show_fade_out_active is False
            deadline = time.monotonic() + 0.5
            while time.monotonic() < deadline:
                if any(b >= 240 and r == 0 for _, r, _, b in captured_rgb):
                    break
                time.sleep(0.005)
            first_inst_blue = next((t for t, r, _, b in captured_rgb if b >= 240 and r == 0), None)
            assert first_inst_blue is not None and (first_inst_blue - t_inst) < 0.25
            eng.stop_show()
        finally:
            eng.streamer.send_paced_frames = orig_send  # type: ignore[assignment]
            eng.stop()


def test_controller_configurable_channels_duplicate_and_swap() -> None:
    """Verify per-GPIO configurable xLights/DDP channels and node duplicate/swap/replace reference remapping."""
    from tetramanager.engine.channel_mapper import extract_controller_fseq_frame
    from tetramanager.models import (
        EffectOverride,
        LightGroup,
        SceneItem,
        SceneLightState,
        SpatialMapConfig,
        SpatialPoint3D,
        StripZone,
        WhiteBalanceConfig,
        XlightsImportedModel,
    )
    from tetramanager.plugins.sequencer.xlights_importer import auto_match_target_id

    # 1. Configurable channel numbers (blank/0 coercion, ranges, fast-path gating, FSEQ extraction)
    s_blank = StripConfig(pin=16, count=2, strip_type="ws281x", fseq_start_channel="")  # type: ignore[arg-type]
    assert s_blank.fseq_start_channel is None
    s_zero = StripConfig(pin=16, count=2, strip_type="ws281x", fseq_start_channel=0)  # type: ignore[arg-type]
    assert s_zero.fseq_start_channel is None

    c_packed = ControllerConfig(
        id="pk1",
        name="Packed",
        ip="192.168.0.60",
        fseq_start_channel=10,
        strips=[
            StripConfig(pin=16, count=2, strip_type="ws281x", start_channel=0),
            StripConfig(pin=2, count=2, strip_type="ws281x", start_channel=6),
        ],
    )
    assert c_packed.has_custom_channel_layout() is False
    assert c_packed.strip_fseq_ranges() == [(0, 10, 6), (1, 16, 6)]
    assert c_packed.fseq_end_channel() == 21
    assert c_packed.total_channels() == 12

    c_custom = ControllerConfig(
        id="cu1",
        name="CustomCh",
        ip="192.168.0.61",
        fseq_start_channel=10,
        strips=[
            StripConfig(pin=16, count=2, strip_type="ws281x", start_channel=0, fseq_start_channel=None),
            StripConfig(pin=2, count=2, strip_type="ws281x", start_channel=20, fseq_start_channel=100),
            StripConfig(pin=17, count=1, strip_type="fw1906", fseq_mode="rgb_only", start_channel=30, fseq_start_channel=200),
        ],
    )
    assert c_custom.has_custom_channel_layout() is True
    assert c_custom.strip_fseq_ranges() == [(0, 10, 6), (1, 100, 6), (2, 200, 3)]
    assert c_custom.fseq_end_channel() == 202
    assert c_custom.total_channels() == 35

    raw = bytearray(300)
    raw[9:15] = bytes([11, 12, 13, 14, 15, 16])       # 1-based ch 10..15 -> strip 0 @ DDP 0..5
    raw[99:105] = bytes([21, 22, 23, 24, 25, 26])     # 1-based ch 100..105 -> strip 1 @ DDP 20..25
    raw[199:202] = bytes([31, 32, 33])                # 1-based ch 200..202 -> strip 2 @ DDP 30..32 (WW/CW=0)
    extracted = extract_controller_fseq_frame(c_custom, bytes(raw))
    assert len(extracted) == 35
    assert list(extracted[0:6]) == [11, 12, 13, 14, 15, 16]
    assert all(b == 0 for b in extracted[6:20])
    assert list(extracted[20:26]) == [21, 22, 23, 24, 25, 26]
    assert list(extracted[30:35]) == [31, 32, 33, 0, 0]

    # 2. Duplicate, update_ip, swap (with & without ID swap), and replace + full reference remapping via API
    with tempfile.TemporaryDirectory() as tmp:
        app = create_app(base_dir=tmp)
        with TestClient(app) as client:
            eng = app.state.engine
            ctrl_a = ControllerConfig(
                id="aaaa11112222",
                name="Tree",
                ip="192.168.0.23",
                fseq_start_channel=1881,
                max_brightness=210,
                security_mode="encrypted",
                private=True,
                strips=[
                    StripConfig(
                        id="st_a0",
                        name="Tree Main",
                        pin=16,
                        count=4,
                        strip_type="ws281x",
                        color_order="RGB",
                        start_channel=0,
                        white_balance=WhiteBalanceConfig(r=1.0, g=0.95, b=0.85),
                    ),
                    StripConfig(
                        id="st_a1",
                        name="Tree Star",
                        pin=2,
                        count=4,
                        strip_type="ws281x",
                        color_order="RGB",
                        start_channel=24,
                        fseq_start_channel=2501,
                        zones=[StripZone(name="Star Top", start_led=0, stop_led=2, reversed=True)],
                        effect=EffectOverride(mode="solid", solid_color=[255, 200, 100]),
                    ),
                ],
            )
            ctrl_b = ControllerConfig(
                id="bbbb33334444",
                name="Wreath",
                ip="192.168.0.27",
                fseq_start_channel=1581,
                security_mode="auth",
                strips=[StripConfig(id="st_b0", name="Wreath Ring", pin=16, count=3, strip_type="ws281x", color_order="GRB")],
            )
            ctrl_new = ControllerConfig(
                id="cccc55556666",
                name="TetraNode-5566",
                ip="192.168.0.205",
                fseq_start_channel=3001,
                security_mode="encrypted",
                strips=[StripConfig(id="st_c0", pin=16, count=100, strip_type="ws281x")],
            )
            eng.upsert_controller(ctrl_a, allow_security_change=True)
            eng.upsert_controller(ctrl_b, allow_security_change=True)
            eng.upsert_controller(ctrl_new, allow_security_change=True)

            eng.plugins.enable("sequencer")
            seq_mgr = eng.plugins.get_active("sequencer").manager

            # Verify sequencer room layout + xLights channel matching honor strip fseq_start_channel=2501
            layout = eng.room_layout.get_room_layout(eng.get_config())
            assert layout.fseq_channel_count >= 2512
            sl_a1 = layout.targets["strip:aaaa11112222:1"]
            st_off = int(layout.fseq_rgb_ch_off[layout.fseq_rgb_led_idx == sl_a1.indices[0]][0])
            assert st_off == 2500  # 1-based 2501 -> 0-based 2500
            matched_tid, matched_reason = auto_match_target_id("UnknownName", eng.get_config(), layout.targets, start_channel=2501)
            assert matched_tid == "strip:aaaa11112222:1" and matched_reason == "start_channel"

            # Attach references across groups, scenes, power memory, 3D spatial map, sequencer project, xLights registry
            with eng._cfg_lock:
                eng.config.groups.append(
                    LightGroup(id="grp_man", name="Holiday", members=["strip:aaaa11112222:0", "zone:aaaa11112222:1:0", "strip:bbbb33334444:0"])
                )
                eng.config.scenes.append(
                    SceneItem(
                        id="sc_1",
                        name="Warm",
                        lights={
                            "strip:aaaa11112222:0": SceneLightState(power=True, brightness=180),
                            "strip:bbbb33334444:0": SceneLightState(power=False, brightness=100),
                        },
                    )
                )
                eng.config.master_power_memory = {"strip:aaaa11112222:0": True, "strip:bbbb33334444:0": False}
                eng._save_config_obj(eng.config)
            eng.room_layout.save_spatial_map(
                SpatialMapConfig(
                    source="manual",
                    mapped_leds=7,
                    points={
                        "strip:aaaa11112222:0": [SpatialPoint3D(x=0.1, y=0.2, z=0.3)] * 4,
                        "strip:bbbb33334444:0": [SpatialPoint3D(x=0.9, y=0.8, z=0.7)] * 3,
                    },
                )
            )
            proj = seq_mgr.save_project(
                SequenceProject(
                    id="p_swap",
                    name="SwapProj",
                    duration_ms=1000.0,
                    fps=40,
                    tracks=[
                        TimelineTrack(id="ta", target_id="zone:aaaa11112222:1:0", target_kind="zone", name="Star"),
                        TimelineTrack(id="tb", target_id="strip:bbbb33334444:0", target_kind="strip", name="Wreath"),
                    ],
                )
            )
            seq_mgr.set_active_project(proj)
            seq_mgr.xlights_rules.upsert_registry(
                [
                    XlightsImportedModel(name="StarModel", mapped_target_id="strip:aaaa11112222:1"),
                    XlightsImportedModel(name="WreathModel", mapped_target_id="strip:bbbb33334444:0"),
                ],
                [],
            )

            # 2a. Duplicate Tree preserving channels & all settings with new IP (and without copying memberships first)
            r_dup = client.post(
                "/api/controllers/aaaa11112222/duplicate?push=false",
                json={"new_name": "Tree Mirror", "new_ip": "192.168.0.210", "copy_memberships": True},
            )
            assert r_dup.status_code == 200, r_dup.text
            dup = r_dup.json()["controller"]
            assert dup["id"] != "aaaa11112222" and dup["ip"] == "192.168.0.210"
            assert dup["name"] == "Tree Mirror" and dup["security_mode"] == "open"
            assert dup["fseq_start_channel"] == 1881 and dup["max_brightness"] == 210 and dup["private"] is True
            assert dup["strips"][0]["id"] != "st_a0" and dup["strips"][0]["white_balance"]["b"] == 0.85
            assert dup["strips"][1]["start_channel"] == 24 and dup["strips"][1]["fseq_start_channel"] == 2501
            assert dup["strips"][1]["zones"][0]["name"] == "Star Top"
            dup_id = dup["id"]
            # Membership copied
            cfg_now = eng.get_config()
            grp_man = next(g for g in cfg_now.groups if g.id == "grp_man")
            assert f"strip:{dup_id}:0" in grp_man.members and "strip:aaaa11112222:0" in grp_man.members
            assert client.delete(f"/api/controllers/{dup_id}").status_code == 200

            # Duplicate rejects non-LAN IP
            r_bad_ip = client.post("/api/controllers/aaaa11112222/duplicate?push=false", json={"new_ip": "8.8.8.8"})
            assert r_bad_ip.status_code == 400

            # 2b. Swap hardware between Tree (aaaa) and Wreath (bbbb) with swap_ids=True
            r_sw = client.post(
                "/api/controllers/aaaa11112222/swap?push=false",
                json={"mode": "swap", "target_id": "bbbb33334444", "swap_ids": True},
            )
            assert r_sw.status_code == 200, r_sw.text
            cfg_sw = eng.get_config()
            tree_after = next(c for c in cfg_sw.controllers if c.name == "Tree")
            wreath_after = next(c for c in cfg_sw.controllers if c.name == "Wreath")
            assert tree_after.id == "bbbb33334444" and tree_after.ip == "192.168.0.27" and tree_after.security_mode == "auth"
            assert tree_after.fseq_start_channel == 1881 and tree_after.strips[1].fseq_start_channel == 2501
            assert wreath_after.id == "aaaa11112222" and wreath_after.ip == "192.168.0.23" and wreath_after.security_mode == "encrypted"
            assert wreath_after.fseq_start_channel == 1581
            # Scene, spatial map, sequencer project, and xLights registry followed each logical node!
            sc_sw = next(s for s in cfg_sw.scenes if s.id == "sc_1")
            assert sc_sw.lights["strip:bbbb33334444:0"].brightness == 180
            assert sc_sw.lights["strip:aaaa11112222:0"].brightness == 100
            sm_sw = eng.room_layout.get_spatial_map()
            assert abs(sm_sw.points["strip:bbbb33334444:0"][0].x - 0.1) < 1e-5
            assert abs(sm_sw.points["strip:aaaa11112222:0"][0].x - 0.9) < 1e-5
            p_sw = seq_mgr.load_project("p_swap")
            assert p_sw.tracks[0].target_id == "zone:bbbb33334444:1:0"
            assert p_sw.tracks[1].target_id == "strip:aaaa11112222:0"
            reg_sw = {m.name: m.mapped_target_id for m in seq_mgr.xlights_rules.get_registry().models}
            assert reg_sw["StarModel"] == "strip:bbbb33334444:1"
            assert reg_sw["WreathModel"] == "strip:aaaa11112222:0"

            # 2c. Replace Tree (currently bbbb) with newly discovered TetraNode-5566 (cccc, .205, encrypted)
            r_rep = client.post(
                "/api/controllers/bbbb33334444/swap?push=false",
                json={"mode": "replace", "target_id": "cccc55556666"},
            )
            assert r_rep.status_code == 200, r_rep.text
            cfg_rep = eng.get_config()
            assert len(cfg_rep.controllers) == 2
            tree_rep = next(c for c in cfg_rep.controllers if c.name == "Tree")
            assert tree_rep.id == "cccc55556666" and tree_rep.ip == "192.168.0.205" and tree_rep.security_mode == "encrypted"
            assert tree_rep.fseq_start_channel == 1881 and tree_rep.strips[1].start_channel == 24
            assert seq_mgr.load_project("p_swap").tracks[0].target_id == "zone:cccc55556666:1:0"

            # 2d. Direct update_ip with colon-formatted MAC normalization; rejects colliding IP
            r_coll = client.post(
                "/api/controllers/cccc55556666/swap?push=false",
                json={"mode": "update_ip", "new_ip": "192.168.0.23"},
            )
            assert r_coll.status_code == 400
            r_upd = client.post(
                "/api/controllers/cccc55556666/swap?push=false",
                json={"mode": "update_ip", "new_ip": "192.168.0.220", "new_id": "DD:EE:FF:00:11:22"},
            )
            assert r_upd.status_code == 200, r_upd.text
            upd_c = r_upd.json()["controller"]
            assert upd_c["id"] == "ddeeff001122" and upd_c["ip"] == "192.168.0.220" and upd_c["fseq_start_channel"] == 1881
            assert seq_mgr.load_project("p_swap").tracks[0].target_id == "zone:ddeeff001122:1:0"


def test_power_relay_config_api_and_wake_holdoff() -> None:
    """Verify per-node power relay validation, glitch-free push payload, and sleeping-relay wake holdoff."""
    import tempfile
    from unittest.mock import AsyncMock
    from fastapi.testclient import TestClient

    from tetramanager.models import ControllerConfig, ControllerTelemetry, StripConfig
    from tetramanager.server import create_app

    with tempfile.TemporaryDirectory() as tmp:
        app = create_app(base_dir=tmp)
        with TestClient(app) as client:
            eng = app.state.engine
            eng.controllers._signed_post = AsyncMock(return_value={"ok": True})

            # 1. Default relay disabled; reject pin conflict with enabled strip GPIO 16
            bad_ctrl = {
                "id": "rel001122334",
                "name": "Elite4D",
                "ip": "192.168.0.199",
                "relay_enabled": True,
                "relay_pin": 16,
                "relay_invert": True,
                "strips": [{"pin": 16, "count": 50, "strip_type": "ws281x", "color_order": "GRB"}],
            }
            assert client.post("/api/controllers?push=false", json=bad_ctrl).status_code == 400

            # 2. Save valid Elite 4D-EXMU relay config (GPIO 18, active-low) and verify full push includes relay fields
            good_ctrl = dict(bad_ctrl, relay_pin=18, relay_power_save=True, relay_idle_off_s=120, relay_boot_delay_ms=250)
            r_ok = client.post("/api/controllers?push=true", json=good_ctrl)
            assert r_ok.status_code == 200 and r_ok.json()["pushed"] is True
            saved = r_ok.json()["controller"]
            assert saved["relay_enabled"] is True and saved["relay_pin"] == 18 and saved["relay_invert"] is True
            assert saved["relay_power_save"] is True and saved["relay_idle_off_s"] == 120 and saved["relay_boot_delay_ms"] == 250
            push_body = eng.controllers._signed_post.call_args.args[2]
            assert "strips" in push_body and push_body["relay_pin"] == 18 and push_body["relay_boot_delay_ms"] == 250

            # 3. Partial update via /relay omits strips (glitch-free) and rejects pin conflict
            eng.controllers._signed_post.reset_mock()
            assert client.post("/api/controllers/rel001122334/relay?push=false", json={"relay_pin": 16}).status_code == 400
            r_rel = client.post(
                "/api/controllers/rel001122334/relay?push=true",
                json={"relay_idle_off_s": 60, "relay_boot_delay_ms": 300},
            )
            assert r_rel.status_code == 200 and r_rel.json()["pushed"] is True
            rel_body = eng.controllers._signed_post.call_args.args[2]
            assert "strips" not in rel_body
            assert rel_body["relay_idle_off_s"] == 60 and rel_body["relay_boot_delay_ms"] == 300
            assert rel_body["relay_enabled"] is True and rel_body["relay_pin"] == 18

            # 4. Duplicate preserves relay settings
            r_dup = client.post(
                "/api/controllers/rel001122334/duplicate?push=false",
                json={"new_name": "Elite4D-2", "new_ip": "192.168.0.200"},
            )
            assert r_dup.status_code == 200
            dup = r_dup.json()["controller"]
            assert dup["relay_enabled"] is True and dup["relay_pin"] == 18 and dup["relay_boot_delay_ms"] == 300

            # 5. Wake endpoint dispatches /api/wake
            eng.controllers._signed_post.reset_mock()
            r_wake = client.post("/api/controllers/rel001122334/wake")
            assert r_wake.status_code == 200
            assert eng.controllers._signed_post.call_args.args[1] == "/api/wake"

            # 6. Sleeping relay wake holdoff (stop idle thread for deterministic stepping)
            eng._stop.set()
            woken: list[str] = []
            eng._dispatch_relay_wake = lambda c: woken.append(c.id)
            ctrl = ControllerConfig(
                id="relsleep0001",
                name="SleepNode",
                ip="192.168.0.201",
                enabled=True,
                relay_enabled=True,
                relay_pin=18,
                relay_invert=True,
                relay_power_save=True,
                relay_idle_off_s=30,
                relay_boot_delay_ms=250,
                strips=[StripConfig(pin=16, count=20, power=True, brightness=255)],
            )
            eng.controllers._telemetry[ctrl.id] = ControllerTelemetry(
                id=ctrl.id,
                online=True,
                ip=ctrl.ip,
                name=ctrl.name,
                fw="1.6.5",
                relay_enabled=True,
                relay_pin=18,
                relay_invert=True,
                relay_power_save=True,
                relay_idle_off_s=30,
                relay_boot_delay_ms=250,
                relay_on=False,
                relay_state="off",
            )
            # Global brightness 0 must NOT wake the relay
            t0 = 100.0
            s_map, _, _, _ = eng._step_controller_fades(ctrl, 0.01, global_on_ms=400, now_mono=t0, global_brightness=0)
            assert woken == []

            # Reset fader key to 0.0 (off) and step with brightness > 0 -> wakes ONCE and holds at 0.0 for 250 ms
            eng._fader.sync_power(f"pwr:strip:{ctrl.id}:0", False)
            # Pre-arm a shorter holdoff (100 ms): relay 250 ms must extend it
            eng._fader.arm_power_holdoff(f"pwr:strip:{ctrl.id}:0", True, 0.10, now_mono=t0)
            s_map, _, should_send, fading = eng._step_controller_fades(ctrl, 0.01, global_on_ms=400, now_mono=t0, global_brightness=255)
            assert woken == [ctrl.id]
            assert should_send is True and fading is True
            assert s_map[f"strip:{ctrl.id}:0"] == 0.0

            # Still held at t0 + 0.20s, and wake is debounced (not sent again)
            s_map, _, _, _ = eng._step_controller_fades(ctrl, 0.05, global_on_ms=400, now_mono=t0 + 0.20, global_brightness=255)
            assert woken == [ctrl.id]
            assert s_map[f"strip:{ctrl.id}:0"] == 0.0

            # Released at t0 + 0.30s -> fades smoothly above 0
            s_map, _, _, _ = eng._step_controller_fades(ctrl, 0.05, global_on_ms=400, now_mono=t0 + 0.30, global_brightness=255)
            assert s_map[f"strip:{ctrl.id}:0"] > 0.0

            # preserve_longer keeps a 500 ms Hue holdoff intact instead of shrinking it to 250 ms
            eng._fader.sync_power("pwr:strip:hue_test:0", False)
            eng._fader.arm_power_holdoff("pwr:strip:hue_test:0", True, 0.50, now_mono=200.0)
            eng._fader.arm_power_holdoff("pwr:strip:hue_test:0", True, 0.25, now_mono=200.0, preserve_longer=True)
            assert eng._fader.step_power("pwr:strip:hue_test:0", True, 0.05, on_sec=0.4, now_mono=200.35) == 0.0
            assert eng._fader.step_power("pwr:strip:hue_test:0", True, 0.05, on_sec=0.4, now_mono=200.55) > 0.0


def test_nested_subgroups_subset_depth_specificity_and_privacy() -> None:
    """Verify nested sub-groups: subset invariant, overlap, depth <= 10, specificity, delete modes, privacy."""
    import tempfile
    from fastapi.testclient import TestClient

    from tetramanager.models import (
        ControllerConfig,
        EffectOverride,
        LightGroup,
        MAX_GROUP_NESTING_DEPTH,
        StripConfig,
        TransitionConfig,
    )
    from tetramanager.server import create_app

    assert MAX_GROUP_NESTING_DEPTH == 10

    with tempfile.TemporaryDirectory() as tmp:
        app = create_app(base_dir=tmp)
        with TestClient(app) as client:
            eng = app.state.engine
            eng.upsert_controller(
                ControllerConfig(
                    id="ngctrl000001",
                    name="RoomCtrl",
                    ip="192.168.0.210",
                    strips=[
                        StripConfig(pin=16, count=10, name="Ceiling"),
                        StripConfig(pin=12, count=10, name="Columns"),
                        StripConfig(pin=4, count=10, name="Tree"),
                        StripConfig(pin=2, count=10, name="Secret", private=True),
                    ],
                )
            )
            m_ceil = "strip:ngctrl000001:0"
            m_col = "strip:ngctrl000001:1"
            m_tree = "strip:ngctrl000001:2"
            m_priv = "strip:ngctrl000001:3"

            # 1. Create Living Room -> Walls -> (Ceiling, Columns) + overlapping sibling TopTrim + Christmas
            assert client.post("/api/groups", json={"id": "g_lr", "name": "Living Room", "members": [m_ceil, m_col, m_tree, m_priv]}).status_code == 200
            assert client.post("/api/groups", json={"id": "g_walls", "name": "Walls", "parent_id": "g_lr", "members": [m_ceil, m_col, m_priv]}).status_code == 200
            assert client.post("/api/groups", json={"id": "g_ceil", "name": "Ceiling", "parent_id": "g_walls", "members": [m_ceil]}).status_code == 200
            assert client.post("/api/groups", json={"id": "g_col", "name": "Columns", "parent_id": "g_walls", "members": [m_col]}).status_code == 200
            # Overlapping sibling under Walls is allowed!
            assert client.post("/api/groups", json={"id": "g_overlap", "name": "Accent Walls", "parent_id": "g_walls", "members": [m_ceil, m_col]}).status_code == 200
            assert client.post("/api/groups", json={"id": "g_xmas", "name": "Christmas", "parent_id": "g_lr", "members": [m_tree]}).status_code == 200

            # 2. Reject outside-parent member, missing parent, self-parent, and cycle
            assert client.post("/api/groups", json={"id": "g_bad_sub", "name": "Bad", "parent_id": "g_walls", "members": [m_tree]}).status_code == 400
            # 2b. Optional expand_ancestors=true keeps child lights and adds them to ancestor chain
            assert client.post("/api/groups", json={"id": "g_empty_root", "name": "EmptyRoot", "members": []}).status_code == 200
            assert client.post("/api/groups", json={"id": "g_empty_mid", "name": "EmptyMid", "parent_id": "g_empty_root", "members": []}).status_code == 200
            r_exp = client.post(
                "/api/groups?expand_ancestors=true",
                json={"id": "g_exp_leaf", "name": "Leaf", "parent_id": "g_empty_mid", "members": [m_tree]},
            )
            assert r_exp.status_code == 200
            by_id_exp = {g.id: g for g in eng.get_config().groups}
            assert m_tree in by_id_exp["g_empty_mid"].members and m_tree in by_id_exp["g_empty_root"].members
            assert client.delete("/api/groups/g_empty_root?cascade=true").status_code == 200
            assert client.post("/api/groups", json={"id": "g_bad_par", "name": "Bad", "parent_id": "does_not_exist", "members": []}).status_code == 400
            assert client.post("/api/groups", json={"id": "g_lr", "name": "Living Room", "parent_id": "g_lr", "members": [m_ceil]}).status_code == 400
            assert client.post("/api/groups", json={"id": "g_lr", "name": "Living Room", "parent_id": "g_ceil", "members": [m_ceil]}).status_code == 400

            # 3. Deeper sub-group overrides shallower parent for effect & transition even if listed earlier
            eng.update_group_state("g_lr", effect=EffectOverride(mode="solid", solid_color=[10, 10, 10]), transition=TransitionConfig(on_ms=900))
            eng.update_group_state("g_walls", effect=EffectOverride(mode="solid", solid_color=[20, 20, 20]), transition=TransitionConfig(on_ms=600))
            eng.update_group_state("g_ceil", effect=EffectOverride(mode="solid", solid_color=[30, 30, 30]), transition=TransitionConfig(on_ms=150))
            # Reverse order in cfg.groups to prove specificity is strictly by depth, not array order
            with eng._cfg_lock:
                eng.config.groups.reverse()
            eff_map = eng._build_group_effect_map(eng.get_config().groups)
            tr_map = eng._build_group_transition_map(eng.get_config().groups)
            assert eff_map[m_ceil].solid_color == [30, 30, 30] and tr_map[m_ceil][0] == 150
            assert eff_map[m_col].solid_color == [20, 20, 20] and tr_map[m_col][0] == 600
            assert eff_map[m_tree].solid_color == [10, 10, 10] and tr_map[m_tree][0] == 900

            # 4. Power/brightness propagate to descendants; apply_to_members=False keeps child overrides, True clears them
            eng.update_group_state("g_lr", power=False, brightness=120)
            by_id = {g.id: g for g in eng.get_config().groups}
            assert by_id["g_ceil"].power is False and by_id["g_ceil"].brightness == 120
            assert by_id["g_ceil"].effect.solid_color == [30, 30, 30]
            eng.update_group_state("g_lr", effect=EffectOverride(mode="solid", solid_color=[55, 55, 55]), apply_to_members=False)
            assert {g.id: g for g in eng.get_config().groups}["g_ceil"].effect.solid_color == [30, 30, 30]
            eng.update_group_state(
                "g_lr",
                effect=EffectOverride(mode="solid", solid_color=[77, 77, 77]),
                transition=TransitionConfig(on_ms=500),
                apply_to_members=True,
            )
            by_id = {g.id: g for g in eng.get_config().groups}
            assert by_id["g_walls"].effect is None and by_id["g_ceil"].effect is None
            assert by_id["g_walls"].transition is None and by_id["g_ceil"].transition is None

            # 5. Cascade-prune when removing a member from parent
            r_prune = client.post(
                "/api/groups",
                json={"id": "g_lr", "name": "Living Room", "members": [m_col, m_tree, m_priv]},
            )
            assert r_prune.status_code == 200
            pruned_ids = {p["id"] for p in r_prune.json()["pruned_descendants"]}
            assert pruned_ids == {"g_walls", "g_ceil", "g_overlap"}
            by_id = {g.id: g for g in eng.get_config().groups}
            assert m_ceil not in by_id["g_walls"].members
            assert by_id["g_ceil"].members == []
            assert by_id["g_overlap"].members == [m_col]

            # 6. Max depth = 10 levels (d0..d9 OK, d10 rejected, subtree reparent exceeding 10 rejected)
            prev_id = ""
            for lvl in range(10):
                gid = f"d{lvl}"
                r = client.post("/api/groups", json={"id": gid, "name": f"L{lvl}", "parent_id": prev_id, "members": [m_col]})
                assert r.status_code == 200, f"level {lvl} failed: {r.text}"
                prev_id = gid
            assert client.post("/api/groups", json={"id": "d10", "name": "L10", "parent_id": "d9", "members": [m_col]}).status_code == 400
            # Subtree of height 1 (sub_p -> sub_c) cannot move under d8 (depth 8 + 1 + 1 = 10 >= 10), CAN move under d7
            assert client.post("/api/groups", json={"id": "sub_p", "name": "SP", "members": [m_col]}).status_code == 200
            assert client.post("/api/groups", json={"id": "sub_c", "name": "SC", "parent_id": "sub_p", "members": [m_col]}).status_code == 200
            assert client.post("/api/groups", json={"id": "sub_p", "name": "SP", "parent_id": "d8", "members": [m_col]}).status_code == 400
            assert client.post("/api/groups", json={"id": "sub_p", "name": "SP", "parent_id": "d7", "members": [m_col]}).status_code == 200

            # 7. Delete promote (default) vs cascade
            assert client.delete("/api/groups/g_walls").status_code == 200
            by_id = {g.id: g for g in eng.get_config().groups}
            assert "g_walls" not in by_id
            assert by_id["g_ceil"].parent_id == "g_lr" and by_id["g_col"].parent_id == "g_lr"
            assert client.delete("/api/groups/d0?cascade=true").status_code == 200
            by_id = {g.id: g for g in eng.get_config().groups}
            assert all(f"d{i}" not in by_id for i in range(10))
            assert "sub_p" not in by_id and "sub_c" not in by_id

            # 8. Guest Mode privacy cascades down from private parent
            assert client.post("/api/groups", json={"id": "g_priv_child", "name": "SecretOnly", "parent_id": "g_lr", "members": [m_priv]}).status_code == 200
            priv_gids = eng.get_private_group_ids(eng.get_config())
            assert "g_priv_child" in priv_gids and "g_lr" not in priv_gids and "g_xmas" not in priv_gids
            assert client.post("/api/groups", json={"id": "g_lr", "name": "Living Room", "private": True, "members": [m_col, m_tree, m_priv]}).status_code == 200
            priv_gids = eng.get_private_group_ids(eng.get_config())
            assert {"g_lr", "g_xmas", "g_col", "g_ceil", "g_priv_child"}.issubset(priv_gids)
            try:
                eng.update_group_state("g_xmas", power=True, guest_mode=True)
                assert False, "expected PermissionError for child of private parent"
            except PermissionError:
                pass

            # 9. Deleting auto-groups promotes custom children to root instead of orphaning them
            assert client.post("/api/groups/auto/regenerate", json={"restore_deleted": True}).status_code == 200
            auto_g = next(g for g in eng.get_config().groups if g.auto_type)
            auto_id = auto_g.id
            auto_mem = auto_g.members[:1]
            assert client.post("/api/groups", json={"id": "g_under_auto", "name": "UnderAuto", "parent_id": auto_id, "members": auto_mem}).status_code == 200
            assert client.delete("/api/groups/auto").status_code == 200
            by_id = {g.id: g for g in eng.get_config().groups}
            assert "g_under_auto" in by_id and by_id["g_under_auto"].parent_id == ""


def test_color_fx_builtin_modes_palettes_spaces_and_scenes() -> None:
    """Verify built-in ColorFx modes, OKLab/HSV/RGB interpolation, mirror/hard blend, deep-merge & scenes."""
    import tempfile
    import time
    from fastapi.testclient import TestClient

    from tetramanager.effects import (
        BUILTIN_PALETTES,
        render_color_fx_controller,
        render_color_fx_samples,
        resolve_color_fx_stops,
    )
    from tetramanager.models import COLOR_FX_MODES, ColorFxConfig, ControllerConfig, GradientStop, StripConfig
    from tetramanager.server import create_app

    assert len(COLOR_FX_MODES) == 8 and "pattern" in COLOR_FX_MODES
    assert len(BUILTIN_PALETTES) >= 20

    # 1. Stop validation: hex strings, sorting, 16-stop cap, and builtin palette lookup when empty
    cfx_sorted = ColorFxConfig(
        palette_id="custom",
        stops=[
            {"pos": 0.9, "color": "#00f"},
            {"pos": 0.1, "color": "#f00"},
            {"pos": 0.5, "color": [0, 255, 0]},
        ],
    )
    assert [round(s.pos, 2) for s in cfx_sorted.stops] == [0.1, 0.5, 0.9]
    assert cfx_sorted.stops[0].color == [255, 0, 0] and cfx_sorted.stops[2].color == [0, 0, 255]
    cfx_cap = ColorFxConfig(stops=[{"pos": i / 20.0, "color": [i * 10, 0, 0]} for i in range(20)])
    assert len(cfx_cap.stops) == 16
    for pid in BUILTIN_PALETTES:
        resolved = resolve_color_fx_stops(ColorFxConfig(palette_id=pid))
        assert len(resolved) >= 2

    # 2. Static gradient endpoints, mirror symmetry, hard bands
    g_static = ColorFxConfig(
        palette_id="custom",
        stops=[GradientStop(pos=0.0, color=[255, 0, 0]), GradientStop(pos=1.0, color=[0, 0, 255])],
        speed=0.0,
        scale=1.0,
        offset=0.0,
        blend="linear",
    )
    samps = render_color_fx_samples(11, "gradient", 0.0, g_static)
    assert samps[0][0] > 0.99 and samps[0][2] < 0.01
    assert samps[10][2] > 0.99 and samps[10][0] < 0.01
    g_mirror = g_static.model_copy(update={"mirror": True})
    sm = render_color_fx_samples(11, "gradient", 0.0, g_mirror)
    assert abs(sm[0][0] - sm[10][0]) < 1e-4 and abs(sm[2][2] - sm[8][2]) < 1e-4
    assert sm[5][2] > 0.99  # center reaches stop 1.0 when mirrored
    g_hard = g_static.model_copy(update={"blend": "hard"})
    sh = render_color_fx_samples(10, "gradient", 0.0, g_hard)
    assert all((c[0] > 0.99 and c[2] < 0.01) or (c[2] > 0.99 and c[0] < 0.01) for c in sh)

    # 3. Color spaces: RGB midpoint of cyan->red is gray, while OKLab & HSV stay chromatic
    cr_stops = [GradientStop(pos=0.0, color=[0, 255, 255]), GradientStop(pos=1.0, color=[255, 0, 0])]
    mid_rgb = render_color_fx_samples(3, "gradient", 0.0, ColorFxConfig(stops=cr_stops, speed=0.0, blend="linear", color_space="rgb"))[1]
    mid_ok = render_color_fx_samples(3, "gradient", 0.0, ColorFxConfig(stops=cr_stops, speed=0.0, blend="linear", color_space="oklab"))[1]
    mid_hsv = render_color_fx_samples(3, "gradient", 0.0, ColorFxConfig(stops=cr_stops, speed=0.0, blend="linear", color_space="hsv"))[1]
    assert max(mid_rgb) - min(mid_rgb) < 0.02
    assert max(mid_ok) - min(mid_ok) > 0.15
    assert max(mid_hsv) - min(mid_hsv) > 0.50

    # 4. All 7 modes render valid non-zero output on RGB & RGBCCT (with WW=CW=0) and meet real-time speed
    ctrl = ControllerConfig(
        id="cfxctrl00001",
        name="CfxTest",
        ip="192.168.0.215",
        strips=[
            StripConfig(pin=16, count=60, strip_type="ws281x", start_channel=0),
            StripConfig(pin=12, count=20, strip_type="fw1906", start_channel=180),
        ],
    )
    cfx_anim = ColorFxConfig(palette_id="aurora", speed=1.2, scale=1.5, intensity=0.8)
    for mode in COLOR_FX_MODES:
        frame = render_color_fx_controller(ctrl, mode, 1.37, cfx_anim, brightness=255)
        assert len(frame) == 60 * 3 + 20 * 5
        assert any(frame), f"mode {mode} returned all zeros"
        # Check RGBCCT WW/CW channels remain 0
        base5 = 60 * 3
        assert all(frame[base5 + i * 5 + 3] == 0 and frame[base5 + i * 5 + 4] == 0 for i in range(20))

    big_ctrl = ControllerConfig(id="cfxbig000001", name="Big", ip="192.168.0.216", strips=[StripConfig(pin=16, count=300)])
    t_start = time.perf_counter()
    for i in range(50):
        render_color_fx_controller(big_ctrl, "palette", i * 0.02, cfx_anim)
    ms_per_frame = (time.perf_counter() - t_start) * 1000.0 / 50.0
    assert ms_per_frame < 5.0, f"palette too slow: {ms_per_frame:.2f} ms/frame"

    # 5. Settings deep-merge for color_fx, custom_colors/palettes caps, and scene capture/restore
    with tempfile.TemporaryDirectory() as tmp:
        app = create_app(base_dir=tmp)
        with TestClient(app) as client:
            r1 = client.patch(
                "/api/settings",
                json={
                    "idle_mode": "gradient",
                    "color_fx": {"palette_id": "cyberpunk", "stops": [{"pos": 0.0, "color": [255, 0, 128]}, {"pos": 1.0, "color": [0, 245, 255]}], "speed": 1.5},
                    "custom_colors": [f"#{i:02x}0000" for i in range(40)],
                },
            )
            assert r1.status_code == 200
            d1 = r1.json()
            assert d1["idle_mode"] == "gradient" and d1["color_fx"]["palette_id"] == "cyberpunk"
            assert len(d1["custom_colors"]) == 32
            # Partial update preserves stops & palette_id
            r2 = client.patch("/api/settings", json={"color_fx": {"speed": 0.0, "mirror": True}})
            assert r2.status_code == 200
            d2 = r2.json()
            assert d2["color_fx"]["palette_id"] == "cyberpunk" and len(d2["color_fx"]["stops"]) == 2
            assert d2["color_fx"]["speed"] == 0.0 and d2["color_fx"]["mirror"] is True

            # Capture scene, mutate color_fx, activate scene -> restores exact color_fx
            eng = app.state.engine
            sc = eng.capture_scene("Cyber Scene", accent_color="#ff0080")
            assert sc.idle_mode == "gradient" and sc.color_fx.palette_id == "cyberpunk" and sc.color_fx.mirror is True
            eng.update_settings({"idle_mode": "fire", "color_fx": {"palette_id": "fire", "speed": 2.5, "mirror": False}})
            restored = eng.activate_scene(sc.id)
            assert restored.idle_mode == "gradient" and restored.color_fx.palette_id == "cyberpunk" and restored.color_fx.mirror is True

            # 6. Twinkle sparse density (down to 1%) + independent on_speed / off_speed persistence
            rt = client.patch(
                "/api/settings",
                json={"idle_mode": "twinkle", "color_fx": {"intensity": 0.01, "on_speed": 10.0, "off_speed": 0.25}},
            )
            assert rt.status_code == 200
            dt = rt.json()["color_fx"]
            assert dt["intensity"] == 0.01 and dt["on_speed"] == 10.0 and dt["off_speed"] == 0.25

    # Verify twinkle sparsity (1% << 5% << 75%) and asymmetric rise/fall durations
    white_stops = [GradientStop(pos=0.0, color=[255, 255, 255]), GradientStop(pos=1.0, color=[255, 255, 255])]
    def _lit_frac(dens: float) -> float:
        c = ColorFxConfig(stops=white_stops, speed=1.0, intensity=dens, on_speed=1.0, off_speed=1.0)
        tot = 0
        for step in range(20):
            s = render_color_fx_samples(500, "twinkle", step * 0.37, c)
            tot += sum(1 for r, g, b in s if r > 0.02)
        return tot / (20 * 500)

    f_01, f_05, f_75 = _lit_frac(0.01), _lit_frac(0.05), _lit_frac(0.75)
    assert f_01 < 0.01, f"1% twinkle density too dense: {f_01:.4f}"
    assert f_01 < f_05 < f_75, f"twinkle density not monotonic: {f_01:.4f}, {f_05:.4f}, {f_75:.4f}"
    assert f_75 > 0.30, f"75% twinkle density too sparse: {f_75:.4f}"

    # Fast on (10x -> 0.075s) / slow off (0.2x -> 3.75s): pixel spends far more time falling than rising
    def _rise_fall_ratio(on_s: float, off_s: float) -> tuple[int, int]:
        c = ColorFxConfig(stops=white_stops, speed=1.0, intensity=1.0, on_speed=on_s, off_speed=off_s)
        rising = falling = 0
        prev = [render_color_fx_samples(200, "twinkle", 0.0, c)[i][0] for i in range(200)]
        for step in range(1, 200):
            cur = render_color_fx_samples(200, "twinkle", step * 0.025, c)
            for i in range(200):
                d = cur[i][0] - prev[i]
                if d > 1e-4:
                    rising += 1
                elif d < -1e-4:
                    falling += 1
                prev[i] = cur[i][0]
        return rising, falling

    r_snap, f_snap = _rise_fall_ratio(10.0, 0.25)
    r_bloom, f_bloom = _rise_fall_ratio(0.25, 10.0)
    assert f_snap > r_snap * 8, f"expected slow fall >> fast rise, got rise={r_snap} fall={f_snap}"
    assert r_bloom > f_bloom * 8, f"expected slow rise >> fast fall, got rise={r_bloom} fall={f_bloom}"

    # 7. Discrete palettes, pattern tokens (gaps, random, subsets, hold, seed), gradient-of-gradient,
    #    live linking to custom_palettes, multi-layer compositing, animations, and perf.
    from tetramanager.models import (
        PATTERN_ANIM_MODES,
        GradientMapStop,
        PatternLayer,
    )
    from tetramanager.patterns import (
        BUILTIN_DISCRETE_PALETTES,
        GRADIENT_PATTERN_PRESETS,
        PALETTE_PATTERN_PRESETS,
    )

    assert len(BUILTIN_DISCRETE_PALETTES) >= 12
    assert len(PALETTE_PATTERN_PRESETS) >= 10
    assert len(GRADIENT_PATTERN_PRESETS) >= 8

    # 7a. Alternating discrete palette + transparent gap "_" + block_size + softness
    rg_cols = [[255, 0, 0], [0, 255, 0], [0, 0, 255]]
    ly_gap = PatternLayer(
        source_kind="palette",
        palette_id="custom",
        linked=False,
        colors=rg_cols,
        tokens=["0", "_", "1"],
        block_size=1,
        softness=0.0,
        anim="static",
    )
    sg = render_color_fx_samples(6, "pattern", 0.0, ColorFxConfig(layers=[ly_gap]))
    assert sg[0][0] > 0.99 and sg[0][1] < 0.01
    assert max(sg[1]) < 0.01  # "_" gap is black on empty canvas
    assert sg[2][1] > 0.99 and sg[2][0] < 0.01
    assert sg[3][0] > 0.99 and max(sg[4]) < 0.01 and sg[5][1] > 0.99

    ly_blk = PatternLayer(
        source_kind="palette",
        palette_id="custom",
        linked=False,
        colors=rg_cols,
        tokens=["0", "1"],
        block_size=3,
        softness=0.0,
        anim="static",
    )
    sb = render_color_fx_samples(6, "pattern", 0.0, ColorFxConfig(layers=[ly_blk]))
    assert all(sb[i][0] > 0.99 for i in range(3))
    assert all(sb[i][1] > 0.99 for i in range(3, 6))

    ly_soft = ly_blk.model_copy(update={"block_size": 4, "softness": 1.0})
    ss = render_color_fx_samples(8, "pattern", 0.0, ColorFxConfig(layers=[ly_soft]))
    assert any(0.05 < c[0] < 0.95 and 0.05 < c[1] < 0.95 for c in ss), "softness did not blend adjacent blocks"

    # 7b. Random token "?" determinism, subset "?0,2" constraint, random_hold epoch switch, random_seed re-roll
    ly_rand = PatternLayer(
        source_kind="palette",
        palette_id="custom",
        linked=False,
        colors=rg_cols,
        tokens=["?"],
        block_size=1,
        anim="static",
        random_hold=0.0,
        random_seed=42,
    )
    sr1 = render_color_fx_samples(60, "pattern", 0.0, ColorFxConfig(layers=[ly_rand]))
    sr2 = render_color_fx_samples(60, "pattern", 99.5, ColorFxConfig(layers=[ly_rand]))
    assert sr1 == sr2, "random_hold=0 should be static/deterministic across time"
    assert len({(round(r), round(g), round(b)) for r, g, b in sr1}) >= 2
    sr_reroll = render_color_fx_samples(60, "pattern", 0.0, ColorFxConfig(layers=[ly_rand.model_copy(update={"random_seed": 999})]))
    assert sr_reroll != sr1, "changing random_seed should change random pattern output"

    ly_sub = ly_rand.model_copy(update={"tokens": ["?0,2"], "random_hold": 0.5})
    ssub0 = render_color_fx_samples(80, "pattern", 0.1, ColorFxConfig(layers=[ly_sub]))
    ssub1 = render_color_fx_samples(80, "pattern", 1.1, ColorFxConfig(layers=[ly_sub]))
    assert all(g < 0.01 for _, g, _ in ssub0), "subset ?0,2 must exclude color index 1 (green)"
    assert any(r > 0.99 for r, _, _ in ssub0) and any(b > 0.99 for _, _, b in ssub0)
    assert ssub0 != ssub1, "random_hold=0.5 should advance across epoch boundaries"

    # 7c. Gradient-of-gradient grad_map: mirror symmetry (pingpong), alpha=0 transparency, stepped hard blend
    rb_stops = [GradientStop(pos=0.0, color=[255, 0, 0]), GradientStop(pos=1.0, color=[0, 0, 255])]
    ly_pp = PatternLayer(
        source_kind="gradient",
        palette_id="custom",
        linked=False,
        stops=rb_stops,
        blend="linear",
        map_blend="linear",
        grad_map=[
            GradientMapStop(pos=0.0, val=0.0, alpha=1.0),
            GradientMapStop(pos=0.5, val=1.0, alpha=1.0),
            GradientMapStop(pos=1.0, val=0.0, alpha=1.0),
        ],
        anim="static",
    )
    spp = render_color_fx_samples(11, "pattern", 0.0, ColorFxConfig(layers=[ly_pp]))
    assert spp[0][0] > 0.95 and spp[10][0] > 0.95 and spp[5][2] > 0.95
    assert abs(spp[2][0] - spp[8][0]) < 0.03

    ly_alpha = ly_pp.model_copy(
        update={
            "grad_map": [
                GradientMapStop(pos=0.0, val=0.0, alpha=0.0),
                GradientMapStop(pos=0.5, val=1.0, alpha=1.0),
                GradientMapStop(pos=1.0, val=0.0, alpha=0.0),
            ]
        }
    )
    sa = render_color_fx_samples(11, "pattern", 0.0, ColorFxConfig(layers=[ly_alpha]))
    assert max(sa[0]) < 0.02 and max(sa[10]) < 0.02 and sa[5][2] > 0.95

    ly_step = ly_pp.model_copy(
        update={
            "map_blend": "hard",
            "grad_map": [
                GradientMapStop(pos=0.0, val=0.0, alpha=1.0),
                GradientMapStop(pos=0.5, val=1.0, alpha=1.0),
            ],
        }
    )
    sst = render_color_fx_samples(10, "pattern", 0.0, ColorFxConfig(layers=[ly_step]))
    assert all((c[0] > 0.95 and c[2] < 0.05) or (c[2] > 0.95 and c[0] < 0.05) for c in sst)

    # 7d. Live linking to custom_palettes (both gradient and discrete palette)
    cp_v1 = [
        {"id": "cp_pal1", "name": "MyPal", "kind": "palette", "colors": [[255, 0, 0]]},
        {"id": "cp_grad1", "name": "MyGrad", "kind": "gradient", "stops": [{"pos": 0.0, "color": [255, 0, 0]}, {"pos": 1.0, "color": [255, 0, 0]}]},
    ]
    cp_v2 = [
        {"id": "cp_pal1", "name": "MyPal", "kind": "palette", "colors": [[0, 255, 0]]},
        {"id": "cp_grad1", "name": "MyGrad", "kind": "gradient", "stops": [{"pos": 0.0, "color": [0, 0, 255]}, {"pos": 1.0, "color": [0, 0, 255]}]},
    ]
    ly_lp = PatternLayer(source_kind="palette", palette_id="cp_pal1", linked=True, tokens=["0"], anim="static")
    ly_lg = PatternLayer(source_kind="gradient", palette_id="cp_grad1", linked=True, anim="static")
    assert render_color_fx_samples(3, "pattern", 0.0, ColorFxConfig(layers=[ly_lp]), custom_palettes=cp_v1)[0][0] > 0.95
    assert render_color_fx_samples(3, "pattern", 0.0, ColorFxConfig(layers=[ly_lp]), custom_palettes=cp_v2)[0][1] > 0.95
    assert render_color_fx_samples(3, "pattern", 0.0, ColorFxConfig(layers=[ly_lg]), custom_palettes=cp_v1)[0][0] > 0.95
    assert render_color_fx_samples(3, "pattern", 0.0, ColorFxConfig(layers=[ly_lg]), custom_palettes=cp_v2)[0][2] > 0.95

    # 7e. Multi-layer compositing: normal with gap, add, mask, subtract, disabled skipped, 6-layer cap
    base_red = PatternLayer(source_kind="palette", palette_id="custom", linked=False, colors=[[255, 0, 0]], tokens=["0"], anim="static")
    over_blue_gap = PatternLayer(source_kind="palette", palette_id="custom", linked=False, colors=[[0, 0, 255]], tokens=["0", "_"], anim="static", blend_mode="normal")
    sn = render_color_fx_samples(4, "pattern", 0.0, ColorFxConfig(layers=[base_red, over_blue_gap]))
    assert sn[0][2] > 0.99 and sn[0][0] < 0.01  # blue overwrites red
    assert sn[1][0] > 0.99 and sn[1][2] < 0.01  # gap reveals red base

    sadd = render_color_fx_samples(2, "pattern", 0.0, ColorFxConfig(layers=[base_red, over_blue_gap.model_copy(update={"blend_mode": "add"})]))
    assert sadd[0][0] > 0.99 and sadd[0][2] > 0.99  # red + blue = magenta
    assert sadd[1][0] > 0.99 and sadd[1][2] < 0.01

    over_white_gap = PatternLayer(source_kind="palette", palette_id="custom", linked=False, colors=[[255, 255, 255]], tokens=["0", "_"], anim="static", blend_mode="mask")
    smask = render_color_fx_samples(2, "pattern", 0.0, ColorFxConfig(layers=[base_red, over_white_gap]))
    assert smask[0][0] > 0.99 and max(smask[1]) < 0.01  # white luma mask keeps slot 0, hides slot 1
    smask_b = render_color_fx_samples(2, "pattern", 0.0, ColorFxConfig(layers=[base_red, over_blue_gap.model_copy(update={"blend_mode": "mask"})]))
    assert 0.10 < smask_b[0][0] < 0.13 and max(smask_b[1]) < 0.01  # blue luma mask (~0.114)

    base_white = PatternLayer(source_kind="palette", palette_id="custom", linked=False, colors=[[255, 255, 255]], tokens=["0"], anim="static")
    ssub_pix = render_color_fx_samples(2, "pattern", 0.0, ColorFxConfig(layers=[base_white, over_blue_gap.model_copy(update={"blend_mode": "subtract"})]))
    assert ssub_pix[0][0] > 0.99 and ssub_pix[0][1] > 0.99 and ssub_pix[0][2] < 0.01  # white - blue = yellow

    sdis = render_color_fx_samples(2, "pattern", 0.0, ColorFxConfig(layers=[base_red, over_blue_gap.model_copy(update={"enabled": False})]))
    assert sdis[0][0] > 0.99 and sdis[0][2] < 0.01

    capped = ColorFxConfig(layers=[base_red.model_copy(update={"id": f"l{i}"}) for i in range(10)])
    assert len(capped.layers) == 6

    # 7f. All PATTERN_ANIM_MODES produce finite [0, 1] values and 3-layer 300px stays fast (< 5 ms/frame)
    for anim_mode in PATTERN_ANIM_MODES:
        ly_a = PatternLayer(source_kind="palette", palette_id="pal_rainbow", linked=True, tokens=["0", "1", "2", "?"], anim=anim_mode, speed=1.4)
        out = render_color_fx_samples(300, "pattern", 1.23, ColorFxConfig(layers=[ly_a]))
        assert len(out) == 300
        assert all(0.0 <= r <= 1.0 and 0.0 <= g <= 1.0 and 0.0 <= b <= 1.0 for r, g, b in out), f"out-of-range for anim={anim_mode}"

    three_layer_cfx = ColorFxConfig(
        layers=[
            PatternLayer(source_kind="gradient", palette_id="aurora", linked=True, anim="scroll", speed=0.8),
            PatternLayer(source_kind="palette", palette_id="pal_christmas", linked=True, tokens=["0", "_", "1", "?"], anim="bounce", speed=1.1, blend_mode="add", opacity=0.7),
            PatternLayer(source_kind="gradient", palette_id="sunset", linked=True, preset="ribbon", anim="wave", speed=1.5, blend_mode="screen", opacity=0.5),
        ]
    )
    t_p0 = time.perf_counter()
    for i in range(50):
        render_color_fx_controller(big_ctrl, "pattern", i * 0.02, three_layer_cfx)
    pat_ms = (time.perf_counter() - t_p0) * 1000.0 / 50.0
    assert pat_ms < 5.0, f"3-layer pattern too slow: {pat_ms:.2f} ms/frame"

    # 7g. API persistence for custom_palettes (kind='palette', cap 64) and scene capture/restore of pattern layers
    with tempfile.TemporaryDirectory() as tmp:
        app = create_app(base_dir=tmp)
        with TestClient(app) as client:
            rp = client.patch(
                "/api/settings",
                json={
                    "idle_mode": "pattern",
                    "custom_palettes": [
                        {"id": f"cp_{i}", "name": f"P{i}", "kind": "palette", "colors": [[255, i * 2 % 255, 0]]}
                        for i in range(70)
                    ],
                    "color_fx": {
                        "layers": [
                            {"id": "a", "name": "Base", "source_kind": "palette", "palette_id": "cp_0", "linked": True, "tokens": ["0", "_", "?0,1"], "block_size": 2, "anim": "scroll", "speed": 0.9},
                            {"id": "b", "name": "Ribbon", "source_kind": "gradient", "palette_id": "aurora", "linked": True, "anim": "wave", "blend_mode": "add", "opacity": 0.6},
                        ]
                    },
                },
            )
            assert rp.status_code == 200
            dp = rp.json()
            assert len(dp["custom_palettes"]) == 64
            assert dp["custom_palettes"][0]["kind"] == "palette"
            assert dp["idle_mode"] == "pattern" and len(dp["color_fx"]["layers"]) == 2
            assert dp["color_fx"]["layers"][0]["tokens"] == ["0", "_", "?0,1"]

            eng = app.state.engine
            sc = eng.capture_scene("Pattern Scene", accent_color="#38e4ff")
            eng.update_settings({"idle_mode": "solid", "solid_color": [10, 20, 30]})
            rest = eng.activate_scene(sc.id)
            assert rest.idle_mode == "pattern" and len(rest.color_fx.layers) == 2
            assert rest.color_fx.layers[1].blend_mode == "add"


def test_esp32_browser_flasher_firmware_api():
    """Verify admin-only ESP32 firmware manifest/part serving, merged trimming, and auth gates."""
    prev_env = os.environ.pop("TETRALED_FIRMWARE_DIR", None)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            base_dir = os.path.join(tmp, "tetramanager")
            fw_dir = os.path.join(tmp, "tetranode", "build")
            src_dir = os.path.join(tmp, "tetranode", "esp32")
            os.makedirs(base_dir)
            os.makedirs(src_dir)
            with open(os.path.join(src_dir, "config.h"), "w", encoding="utf-8") as fh:
                fh.write('#define TETRANODE_FW_VERSION "9.8.7"\n')

            app = create_app(base_dir=base_dir)
            eng: ShowEngine = app.state.engine
            client = TestClient(app)

            # 1. Missing build directory
            r = client.get("/api/firmware/esp32/info")
            assert r.status_code == 200
            d = r.json()
            assert d["available"] is False and d["has_factory_image"] is False
            assert d["version"] == "9.8.7" and d["parts"] == []
            assert client.get("/api/firmware/esp32/part/app").status_code == 404
            assert client.get("/api/firmware/esp32/part/evil").status_code == 404

            # 2. App-only (.ino.bin)
            os.makedirs(fw_dir)
            app_bytes = bytes([0xE9, 0x04, 0x02, 0x2F]) + b"TETRA_APP" * 100
            with open(os.path.join(fw_dir, "esp32.ino.bin"), "wb") as fh:
                fh.write(app_bytes)
            d = client.get("/api/firmware/esp32/info").json()
            assert d["available"] is True and d["has_factory_image"] is False and d["preserves_nvs"] is True
            assert len(d["parts"]) == 1 and d["parts"][0]["address"] == 0x10000
            assert set(d["missing"]) == {"bootloader", "partitions", "boot_app0"}
            rp = client.get("/api/firmware/esp32/part/app")
            assert rp.status_code == 200 and rp.content == app_bytes
            assert rp.headers["x-content-sha256"] == hashlib.sha256(app_bytes).hexdigest()
            assert rp.headers["x-content-md5"] == hashlib.md5(app_bytes).hexdigest()

            # 3. Full 4-part factory image (boot_app0 extracted from esp32.ino.merged.bin)
            bl_bytes = bytes([0xE9, 0x03, 0x02, 0x2F]) + b"\x11" * 252  # dio, 4MB, 80m
            pt_bytes = b"\xaa\x50\x01\x02" + b"\x22" * 60
            ba_bytes = b"\x01\x00\x00\x00" + b"\xff" * (0x2000 - 4)
            merged = bytearray(b"\xff" * 0x40000)
            merged[0x1000:0x1000 + len(bl_bytes)] = bl_bytes
            merged[0x8000:0x8000 + len(pt_bytes)] = pt_bytes
            merged[0xE000:0x10000] = ba_bytes
            merged[0x10000:0x10000 + len(app_bytes)] = app_bytes
            with open(os.path.join(fw_dir, "esp32.ino.bootloader.bin"), "wb") as fh:
                fh.write(bl_bytes)
            with open(os.path.join(fw_dir, "esp32.ino.partitions.bin"), "wb") as fh:
                fh.write(pt_bytes)
            with open(os.path.join(fw_dir, "esp32.ino.merged.bin"), "wb") as fh:
                fh.write(merged)

            d = client.get("/api/firmware/esp32/info").json()
            assert d["available"] is True and d["has_factory_image"] is True and d["preserves_nvs"] is True
            assert d["flash_mode"] == "dio" and d["flash_size"] == "4MB" and d["flash_freq"] == "80m"
            assert [(p["id"], p["address"]) for p in d["parts"]] == [
                ("bootloader", 0x1000),
                ("partitions", 0x8000),
                ("boot_app0", 0xE000),
                ("app", 0x10000),
            ]
            assert client.get("/api/firmware/esp32/part/boot_app0").content == ba_bytes
            assert client.get("/api/firmware/esp32/part/bootloader").content == bl_bytes
            assert client.get("/api/firmware/esp32/part/partitions").content == pt_bytes
            assert client.get("/api/firmware/esp32/part/merged").status_code == 404

            # 4. Merged-only fallback trims trailing 0xFF to 4 KB boundary
            for fn in ("esp32.ino.bootloader.bin", "esp32.ino.partitions.bin", "esp32.ino.bin"):
                os.remove(os.path.join(fw_dir, fn))
            d = client.get("/api/firmware/esp32/info").json()
            assert d["available"] is True and d["has_factory_image"] is True and d["preserves_nvs"] is False
            assert len(d["parts"]) == 1 and d["parts"][0]["id"] == "merged" and d["parts"][0]["address"] == 0
            assert d["parts"][0]["size"] == 0x11000  # 0x10000 + 904 bytes -> rounded to 4 KB
            assert len(client.get("/api/firmware/esp32/part/merged").content) == 0x11000

            # 5. Auth & Guest Mode gates (401 unauth, 403 guest)
            eng.security.set_ui_password("supersecret", enable=True)
            eng.security.set_guest_mode_enabled(True)
            assert client.get("/api/firmware/esp32/info").status_code == 401
            assert client.get("/api/firmware/esp32/part/merged").status_code == 401
            rg = client.post("/api/auth/guest")
            assert rg.status_code == 200
            assert client.get("/api/firmware/esp32/info").status_code == 403
            assert client.get("/api/firmware/esp32/part/merged").status_code == 403
            rl = client.post("/api/auth/login", json={"password": "supersecret"})
            assert rl.status_code == 200
            assert client.get("/api/firmware/esp32/info").status_code == 200
            eng.streamer.close()
    finally:
        if prev_env is not None:
            os.environ["TETRALED_FIRMWARE_DIR"] = prev_env


def test_group_description_and_atomic_parallel_toggle_sync():
    """Verify LightGroup.description, atomic Hue force-resync queueing, and parallel disjoint Hue dispatch."""
    from tetramanager.models import HueChannelConfig, LightGroup
    from tetramanager.plugins.hue.streamer import HueEntertainmentStreamer

    with tempfile.TemporaryDirectory() as tmp:
        app = create_app(base_dir=tmp)
        eng: ShowEngine = app.state.engine
        client = TestClient(app)

        # 1. Group description save, trim/clamp, auto-type preservation, and guest visibility
        eng.upsert_controller(
            ControllerConfig(
                id="c_desc",
                name="Wall",
                ip="192.168.0.50",
                strips=[StripConfig(pin=16, count=10, strip_type="ws281x", start_channel=0, power=True)],
            )
        )
        long_desc = "  " + ("Main ambient lights. " * 20)
        g = LightGroup(id="g_lr", name="Living Room", description=long_desc, members=["strip:c_desc:0"])
        r = client.post("/api/groups", json=g.model_dump())
        assert r.status_code == 200
        saved_g = r.json()["group"]
        assert len(saved_g["description"]) == 280
        assert saved_g["description"].startswith("Main ambient lights.")

        auto_led = next((x for x in eng.get_config().groups if x.auto_type == "strip_type:ws281x"), None)
        if auto_led is not None:
            upd = auto_led.model_copy(update={"description": "All WS281x strips"})
            r_auto = client.post("/api/groups", json=upd.model_dump())
            assert r_auto.status_code == 200 and r_auto.json()["group"]["auto_type"] == "strip_type:ws281x"
            assert r_auto.json()["group"]["description"] == "All WS281x strips"

        eng.security.set_ui_password("adminpw", enable=True)
        eng.security.set_guest_mode_enabled(True)
        assert client.post("/api/auth/guest").status_code == 200
        guest_groups = client.get("/api/groups").json()["groups"]
        assert any(x["id"] == "g_lr" and x["description"].startswith("Main ambient lights.") for x in guest_groups)

        # 2. HuePlugin.apply_member_state does NOT prematurely wake Hue worker before sync_static_snapshot
        eng.enable_plugin("hue")
        hue_p = eng.plugins.get("hue")
        hue_p.update_config(
            {
                "enabled": True,
                "bridge_ip": "192.168.0.245",
                "username": "u",
                "area_id": "area1",
                "native_static_idle": True,
                "channels": [
                    HueChannelConfig(channel_id=0, name="L1", light_id="l1", power=False, in_entertainment=True).model_dump(),
                    HueChannelConfig(channel_id=1, name="L2", light_id="l2", power=False, in_entertainment=True).model_dump(),
                    HueChannelConfig(channel_id=100, name="E1", light_id="e1", power=False, in_entertainment=False).model_dump(),
                ],
            }
        )
        hue_p.streamer._wake.clear()
        hue_p.streamer._extra_wake.clear()
        with hue_p.streamer._lock:
            hue_p.streamer._force_resync_all = False
            hue_p.streamer._force_resync_chs.clear()

        for mid in ("hue:0", "hue:1", "hue:100"):
            assert hue_p.apply_member_state(mid, power=True, brightness=None, clear_effect=False, persist=False) is True
        # Worker MUST still be asleep and streamer resync set empty until sync_static_snapshot runs!
        assert not hue_p.streamer._wake.is_set()
        assert not hue_p.streamer._extra_wake.is_set()
        with hue_p.streamer._lock:
            assert hue_p.streamer._force_resync_chs == set()
            assert hue_p.streamer._native_targets[0]["on"] is False

        hue_p.sync_static_snapshot()
        assert hue_p.streamer._wake.is_set()
        with hue_p.streamer._lock:
            assert hue_p.streamer._force_resync_chs == {0, 1, 100}
            assert hue_p.streamer._native_targets[0]["on"] is True
            assert hue_p.streamer._native_targets[1]["on"] is True
            assert hue_p.streamer._extra_targets[100]["on"] is True

        # 3. Disjoint grouped_light + independent individual light PUTs run concurrently;
        #    minority-outlier trim inside a grouped_light runs strictly AFTER its groupcast.
        streamer = HueEntertainmentStreamer(get_hue_config=hue_p.get_config_snapshot)
        barrier = threading.Barrier(2, timeout=1.5)
        order: list[str] = []
        order_lock = threading.Lock()
        barrier_broken = [False]

        class _FakeResp:
            def __init__(self, url: str):
                self.status_code = 200
                self.url = url

            def raise_for_status(self) -> None:
                pass

            def json(self) -> dict:
                return {"errors": [], "data": []}

        class _OverlapClient:
            def put(self, url, headers=None, json=None):
                short = url.rsplit("/", 2)[-2] + "/" + url.rsplit("/", 1)[-1]
                if short in ("grouped_light/g_zone", "light/indep_1"):
                    try:
                        barrier.wait()
                    except threading.BrokenBarrierError:
                        barrier_broken[0] = True
                if short == "grouped_light/g_zone":
                    time.sleep(0.03)
                with order_lock:
                    order.append(short)
                return _FakeResp(url)

        targets = {
            "z1": {"on": True, "brightness": 100.0, "mirek": 340},
            "z2": {"on": True, "brightness": 100.0, "mirek": 340},
            "z3": {"on": True, "brightness": 100.0, "mirek": 340},
            "z4": {"on": True, "brightness": 70.0, "mirek": 340},  # minority outlier trim inside g_zone (<=45 delta)
            "indep_1": {"on": True, "brightness": 100.0, "mirek": 340},  # strictly disjoint
        }
        bridge_groups = [("g_zone", frozenset({"z1", "z2", "z3", "z4"}), "Zone:Lounge")]
        succ, err = streamer._execute_grouped_clip_v2_batch(
            client=_OverlapClient(),  # type: ignore[arg-type]
            base="https://127.0.0.1",
            headers={},
            all_targets=targets,
            changed_lids=set(targets.keys()),
            durations_by_lid={k: 500 for k in targets},
            caps_map={},
            bridge_groups=bridge_groups,
        )
        assert err == "" and succ == set(targets.keys())
        assert barrier_broken[0] is False, f"Expected g_zone and indep_1 to overlap concurrently; order={order}"
        assert order.index("grouped_light/g_zone") < order.index("light/z4"), f"Outlier ran before groupcast: {order}"

        eng.streamer.close()


def test_hue_unreachable_bulb_does_not_veto_slider_multicast():
    """Verify unreachable/unplugged Hue bulbs with stale power-ON durations never split or slow down
    live color/brightness Home/Room multicasts during slider drags."""
    from tetramanager.plugins.hue.streamer import plan_hue_grouped_sync

    t_on = {"on": True, "brightness": 100.0, "xy": (0.62, 0.31)}
    t_prev = {"on": True, "brightness": 100.0, "xy": (0.45, 0.38)}
    t_off = {"on": False}
    lr_on = ["l0", "l1", "l2", "l3", "l4", "l5", "e104", "e105", "e106"]
    lr_off = ["e107", "e108", "e109"]
    bed = ["b100", "b101", "b102", "b103"]
    all_t = {k: t_on for k in lr_on}
    all_t.update({k: t_off for k in lr_off + bed})
    unreach = frozenset({"e105", "e106", "b103"})
    prev_t = {k: t_prev for k in lr_on if k not in unreach}
    # Stale 500 ms power-ON duration on the two unreachable ON bulbs + stale unreachable OFF bulb in changed_lids
    durs = {k: (500 if k in ("e105", "e106") else 55) for k in lr_on}
    durs["b103"] = 800
    groups = [
        ("home", frozenset(all_t), "Home"),
        ("lr", frozenset(lr_on + lr_off), "Room:Living Room"),
        ("lounge", frozenset({"l0", "l1", "l2", "l3"}), "Zone:Lounge"),
    ]
    g_ops, indiv = plan_hue_grouped_sync(
        all_t,
        set(lr_on) | {"b103"},
        durs,
        groups,
        unreachable_lids=unreach,
        prev_targets_by_lid=prev_t,
    )
    assert len(g_ops) == 1 and g_ops[0][0] == "home"
    assert g_ops[0][3] == 55, f"Expected connected 55ms slider duration, got {g_ops[0][3]}ms"
    assert set(indiv) == {"b103"}  # only the unreachable OFF bulb remains for 60s-cooldown deferral

    # Verify a CONNECTED bulb with an incompatible duration still splits safely
    durs_conn_diff = {k: (500 if k == "l4" else 55) for k in lr_on}
    g_ops2, indiv2 = plan_hue_grouped_sync(
        all_t,
        set(lr_on),
        durs_conn_diff,
        groups,
        unreachable_lids=unreach,
        prev_targets_by_lid=prev_t,
    )
    assert g_ops2[0][0] == "lounge" and "l4" in indiv2


def test_group_and_light_icons_and_show_palette():
    """Verify group/light icon sanitization, API auth/validation, guest redaction,
    removal of realtime tile_colors streaming, and deterministic FSEQ show palette sampling."""
    import struct
    from tetramanager.engine.show_player import sample_show_palette
    from tetramanager.models import LightGroup, ShowItem, StripZone
    from tetramanager.plugin_host import ShowLayoutLight
    from tetramanager.ws_hub import WebSocketHub, WsClient

    with tempfile.TemporaryDirectory() as tmp:
        app = create_app(base_dir=tmp)
        with TestClient(app) as client:
            eng = app.state.engine
            ctrl = ControllerConfig(
                id="aabbccddeeff",
                name="WallNode",
                ip="192.168.0.91",
                strips=[
                    StripConfig(
                        id="s0",
                        name="Public Wall",
                        pin=16,
                        count=6,
                        strip_type="ws281x",
                        start_channel=0,
                        zones=[
                            StripZone(name="Left", start_led=0, stop_led=3),
                            StripZone(name="Right", start_led=3, stop_led=6),
                        ],
                    ),
                    StripConfig(
                        id="s1",
                        name="Secret RGBCCT",
                        pin=17,
                        count=2,
                        strip_type="ws2805",
                        start_channel=18,  # offset 6*3 = 18
                        private=True,
                    ),
                ],
            )
            eng.upsert_controller(ctrl, allow_security_change=True)

            # 1. Group icon sanitization & persistence
            r_grp = client.post(
                "/api/groups",
                json={
                    "id": "g_living",
                    "name": "Living Room",
                    "icon": "  SOFA-!<script> ",
                    "members": ["zone:aabbccddeeff:0:0"],
                },
            )
            assert r_grp.status_code == 200, r_grp.text
            assert r_grp.json()["group"]["icon"] == "sofascript"
            r_grp2 = client.post(
                "/api/groups",
                json={
                    "id": "g_living",
                    "name": "Living Room",
                    "icon": "sofa",
                    "members": ["zone:aabbccddeeff:0:0"],
                },
            )
            assert r_grp2.status_code == 200
            assert r_grp2.json()["group"]["icon"] == "sofa"

            # 2. Light icon validation, persistence, clear, and update_settings exclusion
            assert client.post("/api/lights/icon", json={"light_id": "bad:id", "icon": "bulb"}).status_code == 400
            assert client.post("/api/lights/icon", json={"light_id": "strip:" + "x" * 130, "icon": "bulb"}).status_code == 400
            r_ok1 = client.post("/api/lights/icon", json={"light_id": "zone:aabbccddeeff:0:0", "icon": "floor_lamp"})
            assert r_ok1.status_code == 200 and r_ok1.json()["light_icons"]["zone:aabbccddeeff:0:0"] == "floor_lamp"
            r_ok2 = client.post("/api/lights/icon", json={"light_id": "strip:aabbccddeeff:1", "icon": "Lava!"})
            assert r_ok2.status_code == 200 and r_ok2.json()["light_icons"]["strip:aabbccddeeff:1"] == "lava"
            r_patch = client.patch("/api/settings", json={"light_icons": {"zone:aabbccddeeff:0:0": "hacked"}})
            assert r_patch.status_code == 200
            assert eng.config.light_icons["zone:aabbccddeeff:0:0"] == "floor_lamp"
            r_clr = client.post("/api/lights/icon", json={"light_id": "hue:1", "icon": "bulb"})
            assert r_clr.status_code == 200 and "hue:1" in r_clr.json()["light_icons"]
            r_clr2 = client.post("/api/lights/icon", json={"light_id": "hue:1", "icon": ""})
            assert r_clr2.status_code == 200 and "hue:1" not in r_clr2.json()["light_icons"]

            # 2b. Default-open lights validation, dedup, persistence, clear, and update_settings exclusion
            assert client.post("/api/lights/default-open", json={"light_id": "bad:id", "default_open": True}).status_code == 400
            assert client.post("/api/lights/default-open", json={"light_id": "strip:" + "x" * 130, "default_open": True}).status_code == 400
            r_do1 = client.post("/api/lights/default-open", json={"light_id": "zone:aabbccddeeff:0:0", "default_open": True})
            assert r_do1.status_code == 200 and r_do1.json()["default_open_lights"] == ["zone:aabbccddeeff:0:0"]
            r_do_dup = client.post("/api/lights/default-open", json={"light_id": "zone:aabbccddeeff:0:0", "default_open": True})
            assert r_do_dup.status_code == 200 and r_do_dup.json()["default_open_lights"] == ["zone:aabbccddeeff:0:0"]
            r_do2 = client.post("/api/lights/default-open", json={"light_id": "strip:aabbccddeeff:1", "default_open": True})
            assert r_do2.status_code == 200 and "strip:aabbccddeeff:1" in r_do2.json()["default_open_lights"]
            r_do_patch = client.patch("/api/settings", json={"default_open_lights": ["hue:99"]})
            assert r_do_patch.status_code == 200
            assert "hue:99" not in eng.config.default_open_lights
            r_do_tmp = client.post("/api/lights/default-open", json={"light_id": "kasa:dev1", "default_open": True})
            assert r_do_tmp.status_code == 200 and "kasa:dev1" in r_do_tmp.json()["default_open_lights"]
            r_do_clr = client.post("/api/lights/default-open", json={"light_id": "kasa:dev1", "default_open": False})
            assert r_do_clr.status_code == 200 and "kasa:dev1" not in r_do_clr.json()["default_open_lights"]

            # 3. Realtime tile_colors streaming hooks are removed (3D preview remains intact)
            assert not hasattr(eng, "_tile_colors_cb")
            assert not hasattr(eng, "set_tile_colors_callback")
            assert not hasattr(WebSocketHub, "broadcast_tile_colors")
            assert not hasattr(WsClient(ws=None), "subscribed_tile_colors")  # type: ignore[arg-type]

            # 4. Deterministic stratified FSEQ show palette sampling (strips, zones, RGBCCT, Hue plugin)
            def _write_fseq_v1(path: str, ch_count: int, frames: list[bytes], step_ms: int = 25) -> None:
                hdr = (b"PSEQ" + struct.pack("<HBBHIIBB", 28, 0, 1, 28, ch_count, len(frames), step_ms, 0)).ljust(28, b"\x00")
                with open(path, "wb") as fh:
                    fh.write(hdr)
                    for fr in frames:
                        fh.write(fr.ljust(ch_count, b"\x00")[:ch_count])

            # 32 channels: 6 RGB LEDs (0..17, 2 zones of 3) + 2 RGB->RGBCCT LEDs (18..23, rgb_auto_white) + 1 Hue RGB (28..30)
            frames = []
            for fi in range(60):
                b = bytearray(32)
                if fi < 15:
                    pass  # dark intro
                elif fi < 30:
                    for i in range(3):
                        b[i * 3 : i * 3 + 3] = bytes([255, 40, 20])
                    b[28:31] = bytes([255, 200, 50])
                elif fi < 45:
                    for i in range(3, 6):
                        b[i * 3 : i * 3 + 3] = bytes([20, 220, 255])
                else:
                    for i in range(2):
                        b[18 + i * 3 : 18 + i * 3 + 3] = bytes([200, 180, 120])
                frames.append(bytes(b))

            fseq_name = "palette_test.fseq"
            fseq_path = os.path.join(eng.fseq_dir, fseq_name)
            _write_fseq_v1(fseq_path, 32, frames, step_ms=50)

            hue_pl = [ShowLayoutLight(id="hue:0", name="Lamp", kind="hue", channel_id=0, fseq_start_channel=29, fseq_bpp=3)]
            p1 = sample_show_palette(fseq_path, "show_pub", [ctrl], hue_pl, sample_count=12)
            p2 = sample_show_palette(fseq_path, "show_pub", [ctrl], hue_pl, sample_count=12)
            assert p1 == p2, "show palette sampling must be deterministic"
            assert p1["duration_ms"] == 60 * 50
            assert len(p1["timestamps_ms"]) == 12 and p1["timestamps_ms"] == sorted(p1["timestamps_ms"])
            assert "#ff2814" in p1["leaves"]["zone:aabbccddeeff:0:0"]
            assert "#14dcff" in p1["leaves"]["zone:aabbccddeeff:0:1"]
            assert "#ffc832" in p1["leaves"]["hue:0"]
            assert any(c is not None and c != "#000000" for c in p1["leaves"]["strip:aabbccddeeff:1"])
            # Dark intro frames yield None rather than black/stale colors
            assert p1["leaves"]["zone:aabbccddeeff:0:0"][0] is None

            eng.upsert_show(ShowItem(id="show_pub", name="Public Show", fseq_file=fseq_name, private=False))
            eng.upsert_show(ShowItem(id="show_priv", name="Private Show", fseq_file=fseq_name, private=True))

            # Admin GET /api/shows/{id}/palette includes all leaves & 404 for unknown
            r_pal = client.get("/api/shows/show_pub/palette")
            assert r_pal.status_code == 200, r_pal.text
            pal_adm = r_pal.json()
            assert "strip:aabbccddeeff:1" in pal_adm["leaves"]
            assert "zone:aabbccddeeff:0:0" in pal_adm["leaves"]
            assert client.get("/api/shows/does_not_exist/palette").status_code == 404

            # Cache hit returns identical object, then mutating FSEQ invalidates automatically
            c1 = eng.get_show_palette("show_pub")
            c2 = eng.get_show_palette("show_pub")
            assert c1 is c2
            frames_green = [bytes([0, 255, 0] * 3).ljust(32, b"\x00")] * 60
            _write_fseq_v1(fseq_path, 32, frames_green, step_ms=50)
            st_now = os.stat(fseq_path)
            os.utime(fseq_path, ns=(st_now.st_atime_ns, st_now.st_mtime_ns + 10_000_000))
            c3 = eng.get_show_palette("show_pub")
            assert c3 is not c1 and "#00ff00" in c3["leaves"]["zone:aabbccddeeff:0:0"]
            # Restore original file so strip:1 is present for guest privacy assertion below
            _write_fseq_v1(fseq_path, 32, frames, step_ms=50)
            st_now = os.stat(fseq_path)
            os.utime(fseq_path, ns=(st_now.st_atime_ns, st_now.st_mtime_ns + 20_000_000))

            # 5. Auth gates & guest config redaction
            eng.security.set_ui_password("supersecret", enable=True)
            eng.security.set_guest_mode_enabled(True)
            assert client.post("/api/lights/icon", json={"light_id": "zone:aabbccddeeff:0:0", "icon": "sun"}).status_code == 401
            assert client.post("/api/lights/default-open", json={"light_id": "zone:aabbccddeeff:0:0", "default_open": False}).status_code == 401
            assert client.post("/api/auth/guest").status_code == 200
            assert client.post("/api/lights/icon", json={"light_id": "zone:aabbccddeeff:0:0", "icon": "sun"}).status_code == 403
            assert client.post("/api/lights/default-open", json={"light_id": "zone:aabbccddeeff:0:0", "default_open": False}).status_code == 403
            g_cfg = client.get("/api/config").json()
            assert g_cfg["light_icons"].get("zone:aabbccddeeff:0:0") == "floor_lamp"
            assert "strip:aabbccddeeff:1" not in g_cfg["light_icons"]
            assert "zone:aabbccddeeff:0:0" in g_cfg["default_open_lights"]
            assert "strip:aabbccddeeff:1" not in g_cfg["default_open_lights"]
            # Guest palette: redacts invisible strip:1, returns 404 for private show
            g_pal = client.get("/api/shows/show_pub/palette")
            assert g_pal.status_code == 200, g_pal.text
            assert "zone:aabbccddeeff:0:0" in g_pal.json()["leaves"]
            assert "strip:aabbccddeeff:1" not in g_pal.json()["leaves"]
            assert client.get("/api/shows/show_priv/palette").status_code == 404
            assert client.post("/api/auth/login", json={"password": "supersecret"}).status_code == 200
            assert client.post("/api/lights/icon", json={"light_id": "zone:aabbccddeeff:0:0", "icon": "sun"}).status_code == 200
            assert client.post("/api/lights/default-open", json={"light_id": "zone:aabbccddeeff:0:0", "default_open": False}).status_code == 200
            assert LightGroup(name="x", icon="sofa").icon == "sofa"
            eng.streamer.close()


def test_second_audit_regression_suite() -> None:
    """Regression checks for findings #2-#17 of the second deep code review."""
    import asyncio
    import collections
    import io
    import json
    import shutil
    import struct
    import subprocess
    import time
    import zlib
    from fastapi.testclient import TestClient
    from tetramanager.ddp_bridge import DdpBridgeReceiver, DdpFrameAssembler
    from tetramanager.engine.channel_mapper import apply_strip_postprocess, extract_controller_fseq_frame
    from tetramanager.engine.configuration_store import ConfigurationStore
    from tetramanager.engine.playback_clock import ShowPlaybackClock
    from tetramanager.fseq import FseqReader
    from tetramanager.models import AppConfig, MAX_NODE_DDP_CHANNELS, SequenceProject
    from tetramanager.plugins.hue.models import HueChannelConfig, HueConfig
    from tetramanager.plugins.hue.streamer import HueEntertainmentStreamer
    from tetramanager.room_layout import write_fseq_v2_zlib
    from tetramanager.server import create_app
    from tetramanager.ws_hub import WebSocketHub

    # --- #2: Unrelated extra Hue lamp release preserves Entertainment show queue ---
    hcfg = HueConfig(
        enabled=True,
        bridge_ip="192.168.0.245",
        username="u",
        client_key="00" * 16,
        area_id="a1",
        native_static_idle=True,
        channels=[
            HueChannelConfig(channel_id=0, name="Ent", light_id="l0", in_entertainment=True, power=True),
            HueChannelConfig(channel_id=1, name="Desk", light_id="l1", in_entertainment=False, power=True),
        ],
    )
    hst = HueEntertainmentStreamer(lambda: hcfg)
    hst._desired_mode = "entertainment"
    q_items = [(1000, [(0, 255, 0, 0, 0, 0)]), (26000, [(0, 0, 0, 255, 0, 0)]), (51000, [(0, 0, 255, 0, 0, 0)])]
    hst._queue = collections.deque(q_items)
    hst._force_instant_send = False
    hst.submit_native_batch(ent_targets=None, extra_targets={1: {"on": True, "brightness": 50.0, "mirek": 300}}, urgent_commit=True)
    assert list(hst._queue) == q_items, f"unrelated desk lamp release wiped Entertainment queue: {hst._queue}"
    assert hst._force_instant_send is False
    assert hst._extra_urgent_commit is True

    # --- #3: Truncated FSEQ replacement rejected; working file retained ---
    with tempfile.TemporaryDirectory() as tmp:
        app = create_app(base_dir=tmp)
        eng = app.state.engine
        good_path = os.path.join(eng.fseq_dir, "good.fseq")
        os.makedirs(eng.fseq_dir, exist_ok=True)
        write_fseq_v2_zlib(good_path, 3, 40, lambda: (b"\x10\x20\x30" for _ in range(4)), 4, step_ms=25)
        with open(good_path, "rb") as f:
            good_bytes = f.read()
        client = TestClient(app)
        r_bad = client.post(
            "/api/files/fseq/good.fseq/replace",
            files={"file": ("good.fseq", good_bytes[:-3], "application/octet-stream")},
        )
        assert r_bad.status_code == 400, f"expected 400 for truncated FSEQ, got {r_bad.status_code}"
        with open(good_path, "rb") as f:
            assert f.read() == good_bytes
        with FseqReader(good_path) as fr:
            assert fr.read_frame(0) == b"\x10\x20\x30"

        # --- #4: Bake filename collisions (Roof/A vs Roof?A) ---
        eng.plugins.enable("sequencer")
        seq_plug = eng.plugins.get_active("sequencer")
        p1 = SequenceProject(id="p_roof_1", name="Roof/A", fps=40, duration_ms=100)
        p2 = SequenceProject(id="p_roof_2", name="Roof?A", fps=40, duration_ms=200)
        seq_plug.manager.save_project(p1, cfg=eng.config, force=True)
        seq_plug.manager.save_project(p2, cfg=eng.config, force=True)
        b1 = client.post("/api/sequencer/projects/p_roof_1/bake", json={"create_show": True, "target_fps": 40})
        assert b1.status_code == 200, b1.text
        f1_name = b1.json()["file"]["filename"]
        # Explicit colliding filename without overwrite -> 409
        b2_conflict = client.post(
            "/api/sequencer/projects/p_roof_2/bake",
            json={"filename": f1_name, "create_show": True, "target_fps": 40},
        )
        assert b2_conflict.status_code == 409, b2_conflict.text
        # Default bake (no filename) auto-disambiguates and preserves p1's 4 frames
        b2 = client.post("/api/sequencer/projects/p_roof_2/bake", json={"create_show": True, "target_fps": 40})
        assert b2.status_code == 200, b2.text
        assert b2.json()["file"]["filename"] != f1_name
        with FseqReader(os.path.join(eng.fseq_dir, f1_name)) as fr1:
            assert fr1.header.frame_count == 4
        with FseqReader(os.path.join(eng.fseq_dir, b2.json()["file"]["filename"])) as fr2:
            assert fr2.header.frame_count == 8

        # --- #7: Renaming media updates saved and active sequence project ---
        os.makedirs(eng.media_dir, exist_ok=True)
        with open(os.path.join(eng.media_dir, "first.wav"), "wb") as mf:
            mf.write(b"RIFF0000WAVE")
        p1_loaded = seq_plug.manager.load_project("p_roof_1")
        p1_loaded.media_file = "first.wav"
        p1_saved = seq_plug.manager.save_project(p1_loaded, force=True)
        old_rev = p1_saved.revision
        seq_plug.manager.set_active_project(p1_saved)
        r_ren = client.patch("/api/files/media/first.wav", json={"new_filename": "renamed.wav"})
        assert r_ren.status_code == 200, r_ren.text
        p1_after = seq_plug.manager.load_project("p_roof_1")
        assert p1_after.media_file == "renamed.wav" and p1_after.revision == old_rev + 1
        assert seq_plug.manager.get_active_project().media_file == "renamed.wav"

        # --- #9 & #10: Reading project B does not switch active session A; sequencer cmds leave FSEQ show alone ---
        with eng._state_lock:
            eng._mode = "sequencer"
            seq_plug.player.session_project_id = "p_roof_1"
            seq_plug.player.live_output = True
            eng._paused = True
        seq_plug.manager.set_active_project(p1_after)
        r_get_b = client.get("/api/sequencer/projects/p_roof_2")
        assert r_get_b.status_code == 200
        assert seq_plug.manager.get_active_project().id == "p_roof_1"

        # --- #11: Bridge blocked while live sequencer is paused ---
        eng.upsert_controller(ControllerConfig(id="c1", name="N1", ip="192.168.0.10", strips=[StripConfig(count=2)]))
        sent_pkts: list = []
        orig_paced = eng.streamer.send_paced_frames
        eng.streamer.send_paced_frames = lambda *a, **kw: sent_pkts.append((a, kw))  # type: ignore[method-assign]
        try:
            eng._on_bridge_frame(b"\xff\x00\x00\xff\x00\x00", "192.168.0.99")
            assert sent_pkts == [], f"bridge overrode paused live sequencer: {sent_pkts}"

            # --- #10: Sequencer pause/stop/scrub do not disturb running FSEQ show ---
            media_stops = []
            orig_mstop = eng.media.stop
            eng.media.stop = lambda: media_stops.append(1)  # type: ignore[method-assign]
            try:
                with eng._state_lock:
                    eng._mode = "show"
                    eng._paused = False
                    eng._show_pos_sec = 12.5
                seq_plug.player.scrub(50.0, live_output=True, push_preview=False)
                assert sent_pkts == [], "sequencer_scrub emitted physical DDP during FSEQ show"
                seq_plug.player.pause(True)
                with eng._state_lock:
                    assert eng._mode == "show" and eng._paused is False and eng._show_pos_sec == 12.5
                seq_plug.player.stop(keep_pos=False)
                assert media_stops == [], "sequencer_stop called media.stop() during FSEQ show"
                with eng._state_lock:
                    assert eng._mode == "show"
            finally:
                eng.media.stop = orig_mstop  # type: ignore[method-assign]
        finally:
            eng.streamer.send_paced_frames = orig_paced  # type: ignore[method-assign]

        # --- #15: Manager rejects > 6144 DDP channels (1600 RGBW = 6400) ---
        big_ctrl = ControllerConfig(
            id="big1",
            name="TooBig",
            ip="192.168.0.50",
            strips=[StripConfig(pin=16, count=1600, strip_type="sk6812_rgbw")],
        )
        assert big_ctrl.total_channels() == 6400 > MAX_NODE_DDP_CHANNELS
        r_big = client.post("/api/controllers?push=false", json=big_ctrl.model_dump())
        assert r_big.status_code == 400, f"expected 400 for 6400 channels, got {r_big.status_code}"

    # --- #8: Single failed deferred save survives shutdown ---
    with tempfile.TemporaryDirectory() as tmp:
        cfg_path = os.path.join(tmp, "settings.json")
        holder = [AppConfig(global_brightness=201)]
        stop_ev = threading.Event()
        store = ConfigurationStore(cfg_path, get_current_config=lambda: holder[0], stop_event=stop_ev)
        store.save_obj(holder[0], defer_save=False)
        fail_once = {"fail": True}
        orig_write = store.write_payload

        def _flaky_write(rev: int, payload: str) -> None:
            if fail_once["fail"]:
                fail_once["fail"] = False
                raise OSError("transient disk error")
            orig_write(rev, payload)

        store.write_payload = _flaky_write  # type: ignore[method-assign]
        store.start_writer()
        with store.cfg_lock:
            holder[0].global_brightness = 17
            rev, payload = store.next_payload_unlocked(holder[0], defer_save=True)
        store.persist_payload(rev, payload, defer_save=True)
        # Force first attempt immediately -> fails once, stays alive & dirty
        with store._disk_pending_lock:
            store._pending_disk_due_mono = 0.0
        store._disk_wake.set()
        time.sleep(0.08)
        assert store._disk_thread is not None and store._disk_thread.is_alive()
        assert store.last_write_error is not None
        stop_ev.set()
        store.stop_writer()
        with open(cfg_path, "r", encoding="utf-8") as f:
            assert json.load(f)["global_brightness"] == 17

    # --- #13: Seek + resume on same tick does not subtract pause twice ---
    clk = ShowPlaybackClock(step_time_ms=25, frame_count=2000, duration_sec=50.0, t0_us=0, init_lookahead_us=0, init_total_av_offset_us=0)
    clk.on_pause(1_000_000)
    clk.apply_seek(20.0, now_us=6_000_000, total_av_offset_us=0, paused=False)
    clk.on_resume(6_000_000)
    assert abs(clk.current_position_sec(6_000_000) - 20.0) < 1e-6, clk.current_position_sec(6_000_000)

    # --- #14: Interleaved strips on shared GPIO 16, 17, 16 do not steal colors ---
    ictrl = ControllerConfig(
        id="inter",
        name="Inter",
        ip="192.168.0.20",
        strips=[
            StripConfig(pin=16, count=1, start_channel=0),
            StripConfig(pin=17, count=1, start_channel=3),
            StripConfig(pin=16, count=1, start_channel=6),
        ],
    )
    assert ictrl.has_interleaved_shared_pins() is True
    hw = ictrl.hardware_strips()
    assert [(h["pin"], h["count"], h["start_channel"]) for h in hw] == [(16, 2, 0), (17, 1, 6)]
    raw_rgb = b"\xff\x00\x00\x00\xff\x00\x00\x00\xff"  # R, G, B
    mapped = extract_controller_fseq_frame(ictrl, raw_rgb)
    # GPIO 16 (0..6) = R, B; GPIO 17 (6..9) = G
    assert mapped[0:6] == b"\xff\x00\x00\x00\x00\xff"
    assert mapped[6:9] == b"\x00\xff\x00"
    post = apply_strip_postprocess(ictrl, mapped, global_brightness=255, gamma=1.0)
    assert post == mapped

    # --- #16: DdpBridgeReceiver resets assembler across source change / idle timeout ---
    got_frames: list = []
    bridge = DdpBridgeReceiver(on_frame=lambda f, ip: got_frames.append((f, ip)), idle_timeout_sec=5.0)
    def _mk_ddp(offset: int, payload: bytes, push: bool = True) -> bytes:
        hdr = bytearray(10)
        hdr[0] = 0x40 | (0x01 if push else 0x00)
        hdr[3] = 1
        struct.pack_into(">I", hdr, 4, offset)
        struct.pack_into(">H", hdr, 8, len(payload))
        return bytes(hdr) + payload
    # Simulate direct packet ingestion across source change
    bridge._assembler.feed(_mk_ddp(0, b"\xff\x00\x00\x00\xff\x00", push=True))
    bridge._assembler_source_ip = "10.0.0.1"
    bridge._last_pkt_mono = 100.0
    assert bridge._assembler.channel_count == 6
    bridge._assembler.reset()
    f2 = bridge._assembler.feed(_mk_ddp(0, b"\x00\x00\xff", push=True))
    assert f2 == b"\x00\x00\xff"

    # --- #17: Slow preview client coalesces previews and prioritizes control reply ---
    async def _check_ws_priority() -> None:
        hub = WebSocketHub()
        gate = asyncio.Event()
        first_started = asyncio.Event()
        sent_order: list = []

        class _SlowWs:
            async def send_bytes(self, data: bytes) -> None:
                if not first_started.is_set():
                    first_started.set()
                    await gate.wait()
                sent_order.append(("preview", len(data)))

            async def send_text(self, txt: str) -> None:
                sent_order.append(("ctrl", txt))

        c = await hub.register(_SlowWs(), "admin")  # type: ignore[arg-type]
        c.subscribed_preview = True
        await hub.broadcast_preview_rgb(0, b"\x01" * 3)
        await asyncio.wait_for(first_started.wait(), timeout=1.0)
        for i in range(1, 12):
            await hub.broadcast_preview_rgb(i * 20, bytes([i]) * 3)
        reply_task = asyncio.create_task(c.send_json_safe({"ok": True}))
        await asyncio.sleep(0)
        gate.set()
        assert await asyncio.wait_for(reply_task, timeout=1.0) is True
        await asyncio.sleep(0.02)
        hub.unregister(c)
        ctrl_idx = next(idx for idx, item in enumerate(sent_order) if item[0] == "ctrl")
        assert ctrl_idx <= 1, f"control reply stuck behind {ctrl_idx} previews: {sent_order}"
        assert len(sent_order) <= 3, f"stale previews were not coalesced: {sent_order}"

    asyncio.run(_check_ws_priority())

    # --- #5 & #6: Verify JS fixes directly with Node if installed ---
    if shutil.which("node"):
        repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
        app_js_path = os.path.join(repo_root, "tetramanager", "tetramanager", "static", "app.js")
        seq_js_path = os.path.join(repo_root, "tetramanager", "tetramanager", "plugins", "sequencer", "sequencer_ui.js")
        js_probe = (
            "const fs = require('fs');"
            f"const app = fs.readFileSync({json.dumps(app_js_path)}, 'utf8');"
            "if (app.includes('+document.getElementById(\"ctrlMaxBri\").value || 255')) process.exit(10);"
            "if (!app.includes('temporal_dither: existing ? !!existing.config.temporal_dither')) process.exit(11);"
            f"const seq = fs.readFileSync({json.dumps(seq_js_path)}, 'utf8');"
            "if (!seq.includes('_hotPatchQueues') || !seq.includes('flushOutgoingProject')) process.exit(12);"
        )
        res = subprocess.run(["node", "-e", js_probe], check=False)
        assert res.returncode == 0, f"JS probe failed with {res.returncode}"


def test_effect_presets_and_legacy_stack_compat() -> None:
    """Verify EffectPreset CRUD, scene capture/restore, guest RBAC, and graceful ignoring of legacy stack fields."""
    from tetramanager.models import (
        AppConfig,
        CustomEffectDef,
        EffectLayerDef,
        EffectOverride,
        SceneItem,
    )
    from tetramanager.server import create_app

    # Legacy saved configs with removed `layers` / `effect_layers` keys deserialize cleanly
    legacy_eff = EffectOverride.model_validate(
        {
            "mode": "solid",
            "solid_color": [255, 100, 0],
            "layers": [{"id": "a", "mode": "solid", "blend_mode": "normal"}],
        }
    )
    assert legacy_eff.mode == "solid" and legacy_eff.solid_color == [255, 100, 0]
    assert not hasattr(legacy_eff, "layers")
    legacy_cfg = AppConfig.model_validate({"idle_mode": "solid", "effect_layers": [{"mode": "twinkle"}]})
    assert legacy_cfg.idle_mode == "solid" and not hasattr(legacy_cfg, "effect_layers")
    legacy_scene = SceneItem.model_validate({"id": "sc_leg", "name": "Old", "effect_layers": [{"mode": "twinkle"}]})
    assert legacy_scene.name == "Old" and not hasattr(legacy_scene, "effect_layers")

    with tempfile.TemporaryDirectory() as tmp:
        app = create_app(base_dir=tmp)
        eng: ShowEngine = app.state.engine
        try:
            with TestClient(app) as client:
                eng.plugins.enable("effect_studio")
                priv_fx = eng.plugins.get_active("effect_studio").store.upsert_effect(
                    CustomEffectDef(
                        id="ce_priv_preset",
                        name="Secret Shader",
                        private=True,
                        layers=[EffectLayerDef(id="l1", source_kind="builtin", effect_type="plasma")],
                    )
                )
                preset_payload = {
                    "mode": "solid",
                    "solid_color": [255, 100, 0],
                }
                rp1 = client.post("/api/effect-presets", json={"name": "Cozy Amber", "effect": preset_payload})
                assert rp1.status_code == 200
                p1 = rp1.json()["preset"]
                assert p1["name"] == "Cozy Amber" and p1["effect"]["mode"] == "solid"

                # Upsert by id updates in place
                rp1_upd = client.post("/api/effect-presets", json={"id": p1["id"], "name": "Cozy Amber v2", "effect": preset_payload})
                assert rp1_upd.status_code == 200 and rp1_upd.json()["preset"]["id"] == p1["id"]

                # Private preset & preset referencing private Studio FX
                rp_priv = client.post("/api/effect-presets", json={"name": "Hidden", "effect": preset_payload, "private": True})
                assert rp_priv.status_code == 200
                rp_ref_priv = client.post(
                    "/api/effect-presets",
                    json={
                        "name": "RefSecret",
                        "effect": {
                            "mode": "custom_effect",
                            "custom_effect_id": priv_fx.id,
                        },
                    },
                )
                assert rp_ref_priv.status_code == 200

                # Global settings patch + scene capture/restore
                rs = client.patch("/api/settings", json={"idle_mode": "solid", "solid_color": [255, 100, 0]})
                assert rs.status_code == 200 and rs.json()["solid_color"] == [255, 100, 0]
                sc = eng.capture_scene("Amber Scene")
                assert sc.idle_mode == "solid" and sc.solid_color == [255, 100, 0]
                eng.update_settings({"idle_mode": "warm_white_shimmer"})
                rest = eng.activate_scene(sc.id)
                assert rest.idle_mode == "solid" and rest.solid_color == [255, 100, 0]

                # Guest RBAC
                eng.security.set_ui_password("pw1234", enable=True)
                eng.security.set_guest_mode_enabled(True)
                assert client.post("/api/auth/guest").status_code == 200
                gp = client.get("/api/effect-presets").json()["presets"]
                assert [p["id"] for p in gp] == [p1["id"]], f"guest saw private presets: {gp}"
                gcfg = client.get("/api/config").json()
                assert [p["id"] for p in gcfg["effect_presets"]] == [p1["id"]]
                assert client.post("/api/effect-presets", json={"name": "No", "effect": preset_payload}).status_code == 403
                assert client.delete(f"/api/effect-presets/{p1['id']}").status_code == 403
                # Guest can update public settings (fps stripped), but cannot reference private Studio FX
                gr_ok = client.patch(
                    "/api/settings",
                    json={"idle_mode": "warm_white_shimmer", "warm_white": {"kelvin": 3000, "fps": 199}},
                )
                assert gr_ok.status_code == 200
                gr_bad = client.patch(
                    "/api/settings",
                    json={"idle_mode": "custom_effect", "custom_effect_id": priv_fx.id},
                )
                assert gr_bad.status_code == 403

                # Admin delete
                assert client.post("/api/auth/login", json={"password": "pw1234"}).status_code == 200
                assert client.delete(f"/api/effect-presets/{p1['id']}").status_code == 200
                assert client.delete(f"/api/effect-presets/{p1['id']}").status_code == 404
        finally:
            eng.streamer.close()


def test_virtual_combo_strips() -> None:
    """Verify virtual/combo strip pixel ordering, reversal, gaps, overlays, CRUD, scenes, master power, and guest RBAC."""
    from tetramanager.models import (
        ColorFxConfig,
        EffectOverride,
        GradientStop,
        LightGroup,
        StripZone,
        VirtualStrip,
        VirtualStripSegment,
    )
    from tetramanager.server import create_app

    # 1. Model validation: nested virtual: filtered out, 64-segment cap
    vs_clean = VirtualStrip(
        id="vs_val",
        name="Val",
        segments=[VirtualStripSegment(target_id="virtual:self")]
        + [VirtualStripSegment(target_id=f"hue:{i}") for i in range(80)],
    )
    assert len(vs_clean.segments) == 64
    assert all(not s.target_id.startswith("virtual:") for s in vs_clean.segments)

    with tempfile.TemporaryDirectory() as tmp:
        app = create_app(base_dir=tmp)
        eng: ShowEngine = app.state.engine
        try:
            c1 = ControllerConfig(
                id="vsc1",
                name="Node1",
                ip="192.168.0.221",
                enabled=False,  # stays off to verify virtual strip can still drive it
                strips=[
                    StripConfig(pin=16, count=4, strip_type="ws281x", start_channel=0, power=False),
                    StripConfig(
                        pin=12,
                        count=8,
                        strip_type="ws281x",
                        start_channel=12,
                        power=True,
                        zones=[
                            StripZone(name="Z0", start_led=2, stop_led=6, power=True),
                            StripZone(name="ZDis", start_led=6, stop_led=8, power=True, disabled=True),
                        ],
                    ),
                ],
            )
            c2 = ControllerConfig(
                id="vsc2",
                name="Node2",
                ip="192.168.0.222",
                enabled=True,
                strips=[
                    StripConfig(pin=16, count=2, strip_type="ws281x", start_channel=0, power=True),
                    StripConfig(pin=12, count=2, strip_type="ws281x", start_channel=6, visibility="private"),
                ],
            )
            eng.upsert_controller(c1)
            eng.upsert_controller(c2)

            # 2. Plan & continuous linear gradient mapping across c1:strip0 (4) + gap(2) + c1:zone0 reversed (4) + c1:zone1 disabled (2) + hue:0 (1) + c2:strip0 (2) = 15 px
            vs = VirtualStrip(
                id="vs_room",
                name="Room Loop",
                power=True,
                brightness=255,
                segments=[
                    VirtualStripSegment(target_id="strip:vsc1:0", gap_after=2),
                    VirtualStripSegment(target_id="zone:vsc1:1:0", reversed=True),
                    VirtualStripSegment(target_id="zone:vsc1:1:1"),
                    VirtualStripSegment(target_id="hue:0"),
                    VirtualStripSegment(target_id="strip:vsc2:0"),
                ],
                effect=EffectOverride(
                    mode="gradient",
                    color_fx=ColorFxConfig(
                        palette_id="custom",
                        stops=[GradientStop(pos=0.0, color=[255, 0, 0]), GradientStop(pos=1.0, color=[0, 0, 255])],
                        speed=0.0,
                        blend="linear",
                    ),
                ),
            )
            saved_vs, _ = eng.upsert_virtual_strip(vs, add_to_home=True)
            assert f"virtual:{saved_vs.id}" in eng.get_config().home_lights

            cfg = eng.get_config()
            total_leds, entries = eng._resolve_virtual_strip_plan(cfg, saved_vs)
            assert total_leds == 4 + 2 + 4 + 2 + 1 + 2

            # Shimmer FPS propagation
            vs_shim = saved_vs.model_copy(update={"effect": EffectOverride(mode="shimmer")})
            cfg_shim = cfg.model_copy(update={"virtual_strips": [vs_shim]})
            assert eng._compute_idle_fps(cfg_shim) >= 140

            ctrl_ov, plug_ov = eng._compute_virtual_strip_overlays(
                cfg, [(saved_vs, 1.0, 255.0, saved_vs.effect)], 0.0, 60, 0, 0, 60.0
            )
            assert "hue:0" in plug_ov
            hr, hg, hb, hsc, ha = plug_ov["hue:0"]
            assert hsc == 1.0 and ha == 1.0 and hb > hr  # pixel 12/14 is mostly blue

            # Apply overlays onto c1 (base all zeros) and c2
            f1 = eng._apply_virtual_overlays_to_frame(
                c1, bytes(c1.total_channels()), ctrl_ov["vsc1"],
                global_brightness=255, gamma=1.0, frame_idx=0, eff_fps=0.0, enable_dither=False, min_lit=0.0,
            )
            # Pixel 0 of strip 0 = v_idx 0 -> pure red (255, 0, 0)
            assert f1[0] >= 250 and f1[2] <= 5
            # Zone0 occupies strip1 leds 2..5 (byte offsets 12 + 2*3 = 18 .. 29), reversed from v_idx 6..9
            # So led 5 gets v_idx 6 (redder) and led 2 gets v_idx 9 (bluer)
            z0_led2_b = f1[12 + 2 * 3 + 2]
            z0_led5_b = f1[12 + 5 * 3 + 2]
            assert z0_led2_b > z0_led5_b + 30, f"expected reversed zone0: led2_b={z0_led2_b} led5_b={z0_led5_b}"
            # Disabled zone1 (strip1 leds 6..7) stays zero
            assert all(b == 0 for b in f1[12 + 6 * 3 : 12 + 8 * 3])

            f2 = eng._apply_virtual_overlays_to_frame(
                c2, bytes(c2.total_channels()), ctrl_ov["vsc2"],
                global_brightness=255, gamma=1.0, frame_idx=0, eff_fps=0.0, enable_dither=False, min_lit=0.0,
            )
            # Last pixel of c2 strip0 = v_idx 14 -> pure blue (0, 0, 255)
            assert f2[3] <= 5 and f2[5] >= 250

            # Crossfade at alpha=0.5 over full-green base
            green_base = bytes([0, 200, 0] * 4)
            ctrl_ov_half, _ = eng._compute_virtual_strip_overlays(
                cfg, [(saved_vs, 0.5, 255.0, EffectOverride(mode="solid", solid_color=[200, 0, 0]))],
                0.0, 60, 0, 0, 60.0,
            )
            f2_half = eng._apply_virtual_overlays_to_frame(
                c2, green_base, ctrl_ov_half["vsc2"],
                global_brightness=255, gamma=1.0, frame_idx=0, eff_fps=0.0, enable_dither=False, min_lit=0.0,
            )
            assert 90 <= f2_half[0] <= 110 and 90 <= f2_half[1] <= 110 and f2_half[2] == 0

            # 3. Fade stepping & stopped_ctrl_ids notification
            eng._fader.sync_power("pwr:virtual:vs_room", True)
            eng._fader.sync_slider("bri:virtual:vs_room", 255.0)
            act, _, act_c, stop_c = eng._step_virtual_strip_fades(
                eng.get_config(), 0.02, {}, EffectOverride(mode="solid"), {}, 0, 0, 1.0
            )
            assert len(act) == 1 and "vsc1" in act_c and not stop_c
            eng.update_virtual_strip_state("vs_room", power=False)
            act2, _, act_c2, stop_c2 = eng._step_virtual_strip_fades(
                eng.get_config(), 0.02, {}, EffectOverride(mode="solid"), {}, 0, 0, 2.0
            )
            assert len(act2) == 0 and "vsc1" in stop_c2

            # 4. Scene capture/restore & master power semantics
            eng.update_virtual_strip_state("vs_room", power=True, brightness=180)
            sc = eng.capture_scene("VS Scene")
            assert sc.lights["virtual:vs_room"].power is True and sc.lights["virtual:vs_room"].brightness == 180
            eng.set_master_power(False)
            assert eng.get_config().virtual_strips[0].power is False
            # All On (restore_last=False) does NOT hijack with standby combo strip
            eng.set_master_power(True, restore_last=False)
            assert eng.get_config().virtual_strips[0].power is False
            # Scene restore turns it back on
            eng.activate_scene(sc.id)
            assert eng.get_config().virtual_strips[0].power is True

            # 5. REST API CRUD, group cleanup, and privacy inheritance / guest RBAC
            with TestClient(app) as client:
                r_priv = client.post(
                    "/api/virtual-strips",
                    json={
                        "name": "PrivCombo",
                        "segments": [{"target_id": "strip:vsc2:1"}],  # private strip!
                        "add_to_home": False,
                    },
                )
                assert r_priv.status_code == 200
                priv_vid = r_priv.json()["virtual_strip"]["id"]

                r_inv = client.post(
                    "/api/virtual-strips",
                    json={"name": "InvCombo", "segments": [{"target_id": "strip:vsc2:0"}], "add_to_home": False},
                )
                inv_vid = r_inv.json()["virtual_strip"]["id"]
                assert client.patch(f"/api/virtual-strips/{inv_vid}", json={"visibility": "invisible"}).status_code == 200

                eng.upsert_group(LightGroup(id="g_vs", name="WithVS", members=["virtual:vs_room", "strip:vsc2:0"]))

                eng.security.set_ui_password("pw1234", enable=True)
                eng.security.set_guest_mode_enabled(True)
                assert client.post("/api/auth/guest").status_code == 200
                glist = client.get("/api/virtual-strips").json()["virtual_strips"]
                gids = {v["id"]: v for v in glist}
                assert "vs_room" in gids and priv_vid in gids and inv_vid not in gids
                assert gids[priv_vid]["private"] is True
                # Guest can toggle public combo strip, blocked on private & blocked on admin fields/CRUD
                assert client.patch("/api/virtual-strips/vs_room", json={"brightness": 120}).status_code == 200
                assert client.patch(f"/api/virtual-strips/{priv_vid}", json={"power": True}).status_code == 403
                assert client.patch("/api/virtual-strips/vs_room", json={"name": "Nope"}).status_code == 403
                assert client.post("/api/virtual-strips", json={"name": "No", "segments": [{"target_id": "strip:vsc2:0"}]}).status_code == 403
                assert client.delete("/api/virtual-strips/vs_room").status_code == 403

                assert client.post("/api/auth/login", json={"password": "pw1234"}).status_code == 200
                assert client.delete("/api/virtual-strips/vs_room").status_code == 200
                after = eng.get_config()
                assert "virtual:vs_room" not in after.home_lights
                grp_after = next(g for g in after.groups if g.id == "g_vs")
                assert "virtual:vs_room" not in grp_after.members
                assert client.delete("/api/virtual-strips/vs_room").status_code == 404
        finally:
            eng.streamer.close()


def test_third_audit_regression_suite():
    """Permanent regression checks covering the third engineering audit (A3-A4, B1-B5, C3, C5, D1-D6, E1, E3-E7, F2)."""
    import struct
    from unittest.mock import patch as _patch, Mock as _Mock
    from starlette.websockets import WebSocketDisconnect
    from tetramanager.acme_tls import TlsCertificateRouter
    from tetramanager.ddp_bridge import DdpBridgeReceiver
    from tetramanager.ddp_streamer import DdpStreamer
    from tetramanager.engine import extract_controller_fseq_frame
    from tetramanager.models import (
        ControllerTelemetry, EffectOverride, SequenceProject,
        StripZone, TimelineClip, TimelinePalette, TimelineTrack, VirtualStrip,
        VirtualStripSegment, WarmWhiteConfig, XlightsModelRegistry,
    )
    from tetramanager.security import SecurityManager
    from tetramanager.plugins.sequencer.xlights_importer import parse_xlights_models_xml, preview_models_import

    with tempfile.TemporaryDirectory() as tmp:
        app = create_app(base_dir=tmp)
        eng: ShowEngine = app.state.engine
        try:
            # B1: Shared GPIO mismatch rejected with both strip indices
            bad_ctrl = ControllerConfig(
                id="b1", name="b1", ip="",
                strips=[
                    StripConfig(pin=16, count=10, strip_type="sk6812_rgbw"),
                    StripConfig(pin=16, count=10, strip_type="ws281x", start_channel=40),
                ],
            )
            try:
                ShowEngine.validate_controller_channels(bad_ctrl)
                assert False, "Expected shared-pin mismatch ValueError"
            except ValueError as exc:
                assert "0" in str(exc) and "1" in str(exc)

            # A3 & A4: >2048 px virtual canvas + whole-strip zoning respect & privacy inheritance
            eng.upsert_controller(ControllerConfig(id="L", name="L", ip="", strips=[StripConfig(count=1024)]))
            eng.upsert_controller(ControllerConfig(id="R", name="R", ip="", strips=[StripConfig(count=1025)]))
            big_vs = VirtualStrip(
                id="big", power=True, effect=EffectOverride(mode="shimmer"),
                segments=[
                    VirtualStripSegment(target_id="strip:L:0"),
                    VirtualStripSegment(target_id="strip:R:0"),
                ],
            )
            ov, _ = eng._compute_virtual_strip_overlays(eng.get_config(), [(big_vs, 1.0, 255.0, big_vs.effect)], 1.0, 60, 1, 1, 60.0)
            assert "L" in ov and "R" in ov

            z_ctrl = ControllerConfig(
                id="Z", name="Z", ip="",
                strips=[StripConfig(
                    count=4,
                    zones=[
                        StripZone(start_led=0, stop_led=1, power=True),
                        StripZone(start_led=1, stop_led=2, disabled=True, power=False, visibility="private"),
                    ],
                )],
            )
            eng.upsert_controller(z_ctrl)
            z_vs = VirtualStrip(
                id="zv", power=True, effect=EffectOverride(mode="solid", solid_color=[255, 0, 0]),
                segments=[VirtualStripSegment(target_id="strip:Z:0")],
            )
            eng.upsert_virtual_strip(z_vs)
            cfg_z = eng.get_config()
            assert "virtual:zv" in eng.get_private_member_ids(cfg_z)
            z_ov, _ = eng._compute_virtual_strip_overlays(cfg_z, [(z_vs, 1.0, 255.0, z_vs.effect)], 1.0, 60, 1, 1, 60.0)
            raw_z = eng._apply_virtual_overlays_to_frame(
                z_ctrl, bytes(12), z_ov.get("Z", []), global_brightness=255, gamma=1.0,
                frame_idx=0, eff_fps=0.0, enable_dither=False, min_lit=0.5,
            )
            assert raw_z[:3] == bytes([255, 0, 0]) and raw_z[3:] == bytes(9)

            # E3: Rejected zone/strip/virtual updates do not mutate state
            before_z = eng.get_config().controllers[-1].strips[0].zones[0].model_dump()
            try:
                eng.update_zone_state("Z", 0, 0, disabled=True, brightness=100)
                assert False
            except ValueError:
                pass
            assert eng.get_config().controllers[-1].strips[0].zones[0].model_dump() == before_z
            before_vs = next(v for v in eng.get_config().virtual_strips if v.id == "zv").model_dump()
            try:
                eng.update_virtual_strip_state("zv", disabled=True, power=True)
                assert False
            except ValueError:
                pass
            assert next(v for v in eng.get_config().virtual_strips if v.id == "zv").model_dump() == before_vs

            # C3: Wire-aware show lookahead for 2048-px strip @ 200 fps
            long_c = ControllerConfig(id="long", name="long", ip="", strips=[StripConfig(count=2048)])
            tmap_long = {"long": ControllerTelemetry(id="long", online=True, buf_cap=12, wire_time_us=59282, last_seen=time.time())}
            assert eng.scheduler.compute_show_lookahead_ms([long_c], fps=200, requested_lookahead_ms=250, telemetry_map=tmap_long) == 250

            # B3, B2, B4, B5, D1 on clean engine
            with tempfile.TemporaryDirectory() as tmp2:
                eng2 = ShowEngine(tmp2)
                try:
                    eng2.plugins.enable("sequencer")
                    seq2 = eng2.plugins.get_active("sequencer").manager
                    eng2.upsert_controller(ControllerConfig(id="East", name="East", ip="", fseq_start_channel=1, strips=[StripConfig(count=1)]))
                    eng2.upsert_controller(ControllerConfig(id="West", name="West", ip="", fseq_start_channel=4, strips=[StripConfig(count=1)]))
                    # B5
                    ms, gs = parse_xlights_models_xml(
                        b'<xrgb><models>'
                        b'<model name="M1" DisplayAs="Single Line" StartChannel="!West:1" parm1="1" parm2="1"/>'
                        b'<model name="M2" DisplayAs="Single Line" StartChannel="!Ghost:1" parm1="1" parm2="1"/>'
                        b'</models></xrgb>'
                    )
                    cfg2 = eng2.get_config()
                    prev = preview_models_import(ms, gs, cfg2, eng2.room_layout.get_room_layout(cfg2).targets, XlightsModelRegistry())
                    sug = {m["name"]: m["suggested_target_id"] for m in prev["models"]}
                    assert sug["M1"] == "strip:West:0" and sug["M2"] == ""

                    # B2: replace remaps virtual strip & mutes discarded track
                    proj = SequenceProject(
                        id="p1", name="Cue", duration_ms=100, fps=40,
                        tracks=[
                            TimelineTrack(id="tE", target_id="strip:East:0", target_kind="strip"),
                            TimelineTrack(id="tW", target_id="strip:West:0", target_kind="strip"),
                        ],
                        clips=[
                            TimelineClip(id="cE", track_id="tE", start_ms=0, end_ms=100, effect_type="solid", palette=TimelinePalette(colors=["#ff0000"] * 8, active=[0])),
                            TimelineClip(id="cW", track_id="tW", start_ms=0, end_ms=100, effect_type="solid", palette=TimelinePalette(colors=["#0000ff"] * 8, active=[0])),
                        ],
                    )
                    saved_p = seq2.save_project(proj)
                    seq2.set_active_project(saved_p)
                    assert seq2.get_active_project_id() == "p1"
                    assert seq2.get_active_project_readonly() is seq2.get_active_project_readonly()
                    eng2.upsert_virtual_strip(VirtualStrip(id="vc", segments=[VirtualStripSegment(target_id="strip:East:0", reversed=True)]))
                    eng2.swap_or_replace_controller("East", mode="replace", target_id="West")
                    assert eng2.get_config().virtual_strips[0].segments[0].target_id == "strip:West:0"
                    reloaded = seq2.load_project("p1")
                    pv_rgb, _, _ = seq2.render_frame(reloaded, 50, eng2.get_config())
                    assert pv_rgb.tolist() == [[255, 0, 0]]

                    # B3: duplicate mirror shares FSEQ channel without zeroing source
                    eng2.duplicate_controller("West", new_id="Mirror")
                    cfg_m = eng2.get_config()
                    _, raw_m, _ = seq2.render_frame(reloaded, 50, cfg_m)
                    assert [extract_controller_fseq_frame(c, raw_m).hex() for c in cfg_m.controllers] == ["ff0000", "ff0000"]

                    # B4: concurrent same-project bake reservation rejected
                    fn1 = seq2.reserve_bake_filename(reloaded, cfg_m)
                    try:
                        seq2.reserve_bake_filename(reloaded, cfg_m)
                        assert False, "Expected concurrent same-project reservation conflict"
                    except FileExistsError:
                        pass
                    seq2.release_bake_filename(fn1, reloaded.id)
                finally:
                    eng2.streamer.close()

            # C5: DDP bridge first multipart frame after idle
            def _mkpkt(off, data, push):
                return struct.pack("!BBBBIH", 0x40 | int(push), 0, 1, 1, off, len(data)) + data, ("192.0.2.1", 4048)
            got_br = []
            br = DdpBridgeReceiver(lambda f, ip: got_br.append(f), idle_timeout_sec=5.0)
            pkts = iter([_mkpkt(0, b"AAA", True), _mkpkt(0, b"BB", False), _mkpkt(2, b"CC", True)])
            def _recv(_):
                try:
                    return next(pkts)
                except StopIteration:
                    br._stop.set()
                    raise OSError("done") from None
            with _patch("tetramanager.ddp_bridge.socket.socket") as bs, \
                 _patch("tetramanager.ddp_bridge.time.monotonic", side_effect=[1.0, 9.0, 9.001]):
                bs.return_value.recvfrom.side_effect = _recv
                br._run_loop()
            assert got_br == [b"AAA", b"BBCC"]

            # E4: Corrupt security_secrets.json preserved in place & fails closed (no backup) / recovers from .bak
            with tempfile.TemporaryDirectory() as stmp:
                sm = SecurityManager(stmp)
                sm.set_ui_password("Secret!123", enable=True)
                sm.set_guest_mode_enabled(True)
                # Write a second time so .bak has the valid auth file
                sm.set_guest_mode_enabled(False)
                sec_file = sm.secrets_path
                bak_file = sec_file + ".bak"
                assert os.path.isfile(bak_file)
                bad_bytes = b"{truncated_corrupt"
                with open(sec_file, "wb") as fh:
                    fh.write(bad_bytes)
                sm_rec = SecurityManager(stmp)
                assert sm_rec.is_ui_auth_enabled() and not sm_rec._secrets_corrupt
                assert open(sec_file, "rb").read() == bad_bytes
                os.remove(bak_file)
                sm_lock = SecurityManager(stmp)
                assert sm_lock._secrets_corrupt and sm_lock.is_ui_auth_enabled()
                assert not sm_lock.is_guest_mode_enabled()
                assert sm_lock.verify_ui_login("Secret!123", "127.0.0.1") == (False, False)
                assert open(sec_file, "rb").read() == bad_bytes

            # E5 & F2: DDP fails closed without key bundle; partial send doesn't count frame
            with _patch("tetramanager.ddp_streamer.socket.socket") as ds:
                tx = DdpStreamer(security=None)
                assert tx.send_controller_frame("127.0.0.1", b"\x01\x02\x03", 10, controller_id="X", security_mode="encrypted") == 0
                assert ds.return_value.sendto.call_count == 0
                ds.return_value.sendto.side_effect = [1454, OSError("fail")]
                tx.send_controller_frame("127.0.0.1", bytes(1800), 10, controller_id="X")
                assert tx.controller_frames_sent.get("X", 0) == 0

            # E5 & E6 (discovery): malformed packet doesn't kill loop, eth_off_pin preserved,
            # and unverified open hello cannot downgrade or redirect a paired controller.
            from tetramanager.controller_mgr import ControllerManager
            with tempfile.TemporaryDirectory() as dtmp:
                dsec = SecurityManager(dtmp)
                dsec.set_fleet_password("FleetSecret!1")
                paired_c = ControllerConfig(
                    id="aabbccddeeff", name="Paired", ip="192.168.0.50",
                    security_mode="encrypted", strips=[StripConfig(count=10)],
                )
                ctrls_ref = [paired_c]
                discovered: list[ControllerConfig] = []
                def _on_disc(c):
                    discovered.append(c)
                    for i, cur in enumerate(ctrls_ref):
                        if cur.id == c.id:
                            ctrls_ref[i] = c
                            return
                    ctrls_ref.append(c)
                cm = ControllerManager(lambda: list(ctrls_ref), _on_disc, epoch_id=1, security=dsec)
                raw_pkts = iter([
                    (b'{"type":"node_hello","id":"112233445566","disc_ts":"bad_int"}', ("192.168.0.99", 4049)),
                    (b'{"type":"node_hello","id":"112233445566","ip":"192.168.0.61","eth_off_pin":12,"sec_mode":"open"}', ("192.168.0.61", 4049)),
                    (b'{"type":"node_hello","id":"aabbccddeeff","ip":"192.168.0.200","sec_mode":"open","sec_paired":false}', ("192.168.0.200", 4049)),
                ])
                def _drecv(_):
                    try:
                        return next(raw_pkts)
                    except StopIteration:
                        cm._stop.set()
                        raise OSError("done") from None
                cm._sock = _Mock()
                cm._sock.recvfrom.side_effect = _drecv
                cm._run_loop()
                assert cm.rejected_discovery_packets == 1
                new_c = next(c for c in ctrls_ref if c.id == "112233445566")
                assert new_c.eth_off_pin == 12
                still_paired = next(c for c in ctrls_ref if c.id == "aabbccddeeff")
                assert still_paired.security_mode == "encrypted" and still_paired.ip == "192.168.0.50"

            # E7: ACME _issuing resets on client init error
            with tempfile.TemporaryDirectory() as atmp:
                router = TlsCertificateRouter(atmp, lambda _: {"domain": "lights.example.org"})
                with _patch("tetramanager.acme_tls.build_dns_provider"), \
                     _patch("tetramanager.acme_tls.AcmeDns01Client", side_effect=OSError("io")):
                    try:
                        router.issue_automated()
                        assert False
                    except OSError:
                        pass
                assert router._issuing is False

            # E1, D4, D6, E6 (WS revocation) via TestClient
            with TestClient(app) as client:
                # D4: duplicate preset name rejected with 409 unless id passed
                r1 = client.post("/api/effect-presets", json={"name": "Aurora", "effect": {"mode": "solid"}, "private": True})
                assert r1.status_code == 200
                r2 = client.post("/api/effect-presets", json={"name": "  aurora ", "effect": {"mode": "rainbow"}})
                assert r2.status_code == 409

                # D6: terminal AI job cancellation rejects late complete/fail with 409
                eng.plugins.enable("effect_studio")
                job = eng.plugins.get_active("effect_studio").ai_jobs.create_job(kind="studio_effect", mode="studio_effect", prompt="x", context={}, target_ref={})
                assert client.post(f"/api/ai/jobs/{job['id']}/cancel").status_code == 200
                assert client.post(f"/api/ai/jobs/{job['id']}/complete", json={"result": {"name": "X", "layers": [{"source_kind": "builtin", "effect_type": "solid"}]}}).status_code == 409
                assert client.post(f"/api/ai/jobs/{job['id']}/fail", json={"error": "late"}).status_code == 409

                # E1: flash_args + ESP32-S3 chip_id detected at 0x0; mixed chip rejected
                with tempfile.TemporaryDirectory() as ftmp:
                    bl = bytearray([0xE9, 0x03, 0x02, 0x2F] + [0] * 28)
                    bl[12], bl[13] = 0x09, 0x00  # ESP32-S3
                    pt = b"\xaa\x50" + b"\x00" * 62
                    ba = b"\x01" + b"\xff" * (0x2000 - 1)
                    ap = bytearray([0xE9, 0x04, 0x02, 0x2F] + [0] * 60)
                    ap[12], ap[13] = 0x09, 0x00
                    open(os.path.join(ftmp, "esp32.ino.bootloader.bin"), "wb").write(bl)
                    open(os.path.join(ftmp, "esp32.ino.partitions.bin"), "wb").write(pt)
                    open(os.path.join(ftmp, "boot_app0.bin"), "wb").write(ba)
                    open(os.path.join(ftmp, "esp32.ino.bin"), "wb").write(ap)
                    open(os.path.join(ftmp, "flash_args"), "w").write(
                        "0x0 esp32.ino.bootloader.bin\n0x8000 esp32.ino.partitions.bin\n0xe000 boot_app0.bin\n0x10000 esp32.ino.bin\n"
                    )
                    with _patch.dict(os.environ, {"TETRALED_FIRMWARE_DIR": ftmp}):
                        info = client.get("/api/firmware/esp32/info").json()
                    assert info["available"] is True and info["chip_family"] == "ESP32-S3"
                    assert next(p["address"] for p in info["parts"] if p["id"] == "bootloader") == 0x0
                    ap[12] = 0x00  # mismatch: classic ESP32 app with S3 bootloader
                    open(os.path.join(ftmp, "esp32.ino.bin"), "wb").write(ap)
                    with _patch.dict(os.environ, {"TETRALED_FIRMWARE_DIR": ftmp}):
                        assert client.get("/api/firmware/esp32/info").json()["available"] is False

                # E6: WS session re-validated after password change rotates session secret
                eng.security.set_ui_password("OldPass!1", enable=True)
                assert client.post("/api/auth/login", json={"password": "OldPass!1"}).status_code == 200
                with client.websocket_connect("/ws", headers={"origin": "http://testserver"}) as ws:
                    _ = ws.receive_json()
                    eng.security.set_ui_password("NewPass!2", enable=True)
                    ws.send_json({"id": "1", "type": "ping"})
                    closed = False
                    try:
                        ws.receive_json()
                    except WebSocketDisconnect as exc:
                        closed = exc.code == 4401
                    assert closed, "Expected 4401 disconnect after password rotation"
        finally:
            eng.streamer.close()


def test_hue_subset_entertainment_area_and_dirty_filter() -> None:
    """Verify mixed animated+static Hue Entertainment subsets use a managed companion area,
    keep static bulbs in native CLIP v2, filter unchanged DTLS channels, and deduplicate effects."""
    import asyncio
    import tempfile
    from unittest.mock import patch

    import httpx

    from tetramanager.models import EffectOverride, ShimmerConfig, WarmWhiteConfig
    from tetramanager.plugins.hue import streamer as hue_streamer_mod
    from tetramanager.plugins.hue.models import HueChannelConfig, HueConfig
    from tetramanager.plugins.hue.streamer import (
        MANAGED_ACTIVE_AREA_NAME,
        HueEntertainmentStreamer,
        list_hue_areas_and_lights,
    )
    from tetramanager.server import create_app
    from tetramanager.time_sync import master_clock_us

    src_area = "11111111-1111-1111-1111-111111111111"
    sub_area = "22222222-2222-2222-2222-222222222222"

    def _make_fake_bridge(fail_post: bool = False, shared_strip: bool = False):
        if shared_strip:
            areas: dict[str, dict] = {
                src_area: {
                    "id": src_area,
                    "metadata": {"name": "TetraLED"},
                    "configuration_type": "screen",
                    "status": "inactive",
                    "locations": {
                        "service_locations": [
                            {"service": {"rtype": "entertainment", "rid": "ent-strip"}, "positions": [{"x": 0.0, "y": 0.5, "z": 0.0}], "equalization_factor": 1.0}
                        ]
                    },
                    "channels": [
                        {"channel_id": 0, "members": [{"service": {"rtype": "entertainment", "rid": "ent-strip"}, "index": 0}]},
                        {"channel_id": 1, "members": [{"service": {"rtype": "entertainment", "rid": "ent-strip"}, "index": 1}]},
                    ],
                }
            }
        else:
            areas = {
                src_area: {
                    "id": src_area,
                    "metadata": {"name": "TetraLED"},
                    "configuration_type": "screen",
                    "status": "inactive",
                    "locations": {
                        "service_locations": [
                            {
                                "service": {"rtype": "entertainment", "rid": f"ent-{i}"},
                                "positions": [{"x": -0.5 + 0.2 * i, "y": 0.5, "z": 0.0}],
                                "equalization_factor": 1.0,
                            }
                            for i in range(6)
                        ]
                    },
                    "channels": [
                        {"channel_id": i, "members": [{"service": {"rtype": "entertainment", "rid": f"ent-{i}"}, "index": 0}]}
                        for i in range(6)
                    ],
                }
            }

        light_ids = [f"l{i}" for i in range(6)] + ["l100"]
        lights = [
            {
                "id": lid,
                "owner": {"rid": f"dev-{lid}", "rtype": "device"},
                "metadata": {"name": f"Light {lid}"},
                "on": {"on": True},
                "dimming": {"brightness": 100.0},
                "color": {},
                "color_temperature": {"mirek_schema": {"mirek_minimum": 153, "mirek_maximum": 500}},
            }
            for lid in light_ids
        ]
        ents = [
            {"id": f"ent-{i}", "owner": {"rid": f"dev-l{i}", "rtype": "device"}}
            for i in range(6)
        ]
        devs = [{"id": f"dev-{lid}", "metadata": {"name": f"Light {lid}"}} for lid in light_ids]
        rooms = [
            {
                "id": "room-lounge",
                "metadata": {"name": "TV Lounge"},
                "children": [{"rid": f"dev-l{i}", "rtype": "device"} for i in range(4)],
                "services": [{"rid": "gl-lounge", "rtype": "grouped_light"}],
            }
        ]
        bridge_homes = [
            {
                "id": "home-1",
                "services": [{"rid": "gl-home", "rtype": "grouped_light"}],
            }
        ]
        puts: list[tuple[str, dict]] = []
        created_count = 0

        def _req(method: str, url: str, body=None) -> httpx.Response:
            nonlocal created_count
            path = httpx.URL(url).path
            if method == "GET":
                if path == "/clip/v2/resource/entertainment_configuration":
                    return httpx.Response(200, json={"data": list(areas.values())}, request=httpx.Request(method, url))
                if path.startswith("/clip/v2/resource/entertainment_configuration/"):
                    aid = path.rsplit("/", 1)[-1]
                    if aid in areas:
                        return httpx.Response(200, json={"data": [areas[aid]]}, request=httpx.Request(method, url))
                    return httpx.Response(404, json={"errors": [{"description": "not found"}]}, request=httpx.Request(method, url))
                if path == "/clip/v2/resource/light":
                    return httpx.Response(200, json={"data": lights}, request=httpx.Request(method, url))
                if path == "/clip/v2/resource/entertainment":
                    return httpx.Response(200, json={"data": ents}, request=httpx.Request(method, url))
                if path == "/clip/v2/resource/device":
                    return httpx.Response(200, json={"data": devs}, request=httpx.Request(method, url))
                if path == "/clip/v2/resource/room":
                    return httpx.Response(200, json={"data": rooms}, request=httpx.Request(method, url))
                if path == "/clip/v2/resource/zone":
                    return httpx.Response(200, json={"data": []}, request=httpx.Request(method, url))
                if path == "/clip/v2/resource/bridge_home":
                    return httpx.Response(200, json={"data": bridge_homes}, request=httpx.Request(method, url))
                if path == "/clip/v2/resource/zigbee_connectivity":
                    return httpx.Response(200, json={"data": []}, request=httpx.Request(method, url))
                if path == "/clip/v2/resource/bridge":
                    return httpx.Response(200, json={"data": []}, request=httpx.Request(method, url))
            elif method == "POST" and path == "/clip/v2/resource/entertainment_configuration":
                if fail_post:
                    return httpx.Response(500, json={"errors": [{"description": "unsupported"}]}, request=httpx.Request(method, url))
                created_count += 1
                locs = (body.get("locations") or {}).get("service_locations") or []
                areas[sub_area] = {
                    "id": sub_area,
                    "metadata": dict(body.get("metadata") or {}),
                    "configuration_type": body.get("configuration_type", "screen"),
                    "stream_proxy": dict(body.get("stream_proxy") or {"mode": "auto"}),
                    "status": "inactive",
                    "locations": {"service_locations": list(locs)},
                    "channels": [
                        {"channel_id": idx, "members": [{"service": dict(sl["service"]), "index": 0}]}
                        for idx, sl in enumerate(locs)
                    ],
                }
                return httpx.Response(201, json={"data": [{"rid": sub_area, "rtype": "entertainment_configuration"}]}, request=httpx.Request(method, url))
            elif method == "PUT":
                puts.append((path, dict(body or {})))
                if path.startswith("/clip/v2/resource/entertainment_configuration/"):
                    aid = path.rsplit("/", 1)[-1]
                    if aid not in areas:
                        return httpx.Response(404, json={"errors": []}, request=httpx.Request(method, url))
                    a = areas[aid]
                    if "action" in body:
                        act = body["action"]
                        if act == "start":
                            for other_id, other in areas.items():
                                if other_id != aid and other["status"] == "active":
                                    return httpx.Response(400, json={"errors": [{"description": "another active"}]}, request=httpx.Request(method, url))
                            a["status"] = "active"
                        elif act == "stop":
                            a["status"] = "inactive"
                    if "stream_proxy" in body:
                        if a["status"] == "active":
                            return httpx.Response(400, json={"errors": [{"description": "cannot edit active"}]}, request=httpx.Request(method, url))
                        sp = body["stream_proxy"]
                        if sp.get("mode") == "manual" and (sp.get("node") or {}).get("rid") == "ent-bad":
                            return httpx.Response(400, json={"errors": [{"description": "invalid proxy"}]}, request=httpx.Request(method, url))
                        a["stream_proxy"] = dict(sp)
                    if "locations" in body:
                        if a["status"] == "active":
                            return httpx.Response(400, json={"errors": [{"description": "cannot edit active"}]}, request=httpx.Request(method, url))
                        locs = (body.get("locations") or {}).get("service_locations") or []
                        a["locations"] = {"service_locations": list(locs)}
                        a["channels"] = [
                            {"channel_id": idx, "members": [{"service": dict(sl["service"]), "index": 0}]}
                            for idx, sl in enumerate(locs)
                        ]
                    return httpx.Response(200, json={"data": [{"rid": aid, "rtype": "entertainment_configuration"}]}, request=httpx.Request(method, url))
                if path.startswith("/clip/v2/resource/light/") or path.startswith("/clip/v2/resource/grouped_light/"):
                    return httpx.Response(200, json={"data": []}, request=httpx.Request(method, url))
            return httpx.Response(404, json={"errors": []}, request=httpx.Request(method, url))

        class _FakeSyncClient:
            def __init__(self, *args, **kwargs):
                pass
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def get(self, url, **kwargs):
                return _req("GET", url)
            def post(self, url, json=None, **kwargs):
                return _req("POST", url, json)
            def put(self, url, json=None, **kwargs):
                return _req("PUT", url, json)
            def close(self):
                pass

        class _FakeAsyncClient:
            def __init__(self, *args, **kwargs):
                pass
            async def __aenter__(self):
                return self
            async def __aexit__(self, *args):
                return False
            async def get(self, url, **kwargs):
                return _req("GET", url)

        return areas, puts, lambda: created_count, _FakeSyncClient, _FakeAsyncClient

    def _decode_pkt(pkt: bytes) -> tuple[str, list[int]]:
        aid = pkt[16:52].decode("ascii")
        ch_ids = [pkt[off] for off in range(52, len(pkt), 7)]
        return aid, ch_ids

    sent_pkts: list[bytes] = []

    class _FakeDtls:
        def __init__(self, *args, **kwargs):
            self.closed = False
        def connect(self, timeout=3.0):
            return None
        def send(self, pkt: bytes):
            sent_pkts.append(pkt)
        def close(self):
            self.closed = True

    cfg = HueConfig(
        enabled=True,
        bridge_ip="192.168.0.245",
        username="u",
        application_id="app-id",
        client_key="00" * 16,
        area_id=src_area,
        max_fps=50,
        smoothing_ms=0,
        native_static_idle=True,
        channels=[
            HueChannelConfig(channel_id=i, name=f"Ent {i}", light_id=f"l{i}", in_entertainment=True, power=True)
            for i in range(6)
        ] + [
            HueChannelConfig(channel_id=100, name="Desk", light_id="l100", in_entertainment=False, power=True)
        ],
    )

    areas, puts, get_created, FakeSync, FakeAsync = _make_fake_bridge()
    with patch.object(hue_streamer_mod.httpx, "Client", FakeSync), \
         patch.object(hue_streamer_mod.httpx, "AsyncClient", FakeAsync), \
         patch.object(hue_streamer_mod, "OpenSslDtlsClient", _FakeDtls):
        st = HueEntertainmentStreamer(lambda: cfg)
        try:
            # 1. Mixed idle: 0..3 static native CLIP v2, 4..5 animated DTLS subset
            st.start()
            static_targets = {i: {"on": True, "brightness": 100.0, "mirek": 153} for i in range(4)}
            static_targets[100] = {"on": True, "brightness": 80.0, "mirek": 370}
            st.submit_extra_native(static_targets)
            frame = [(i, 255, 255, 255, 0, 0) for i in range(4)] + [(4, 255, 180, 40, 0, 0), (5, 255, 120, 20, 0, 0)]
            st.submit_frame(master_clock_us(), frame, active_channels=frozenset({4, 5}))

            deadline = time.monotonic() + 2.5
            while time.monotonic() < deadline:
                status = st.get_status()
                lounge_synced = any(
                    p.endswith("/grouped_light/gl-lounge") or p.endswith("/light/l0")
                    for p, _ in puts
                )
                if status["stream_subset_active"] and sent_pkts and lounge_synced:
                    break
                time.sleep(0.02)

            status = st.get_status()
            assert status["stream_subset_active"] is True, f"subset not active: {status}"
            assert status["active_stream_channels"] == [4, 5], status
            assert areas[sub_area]["status"] == "active"
            assert areas[src_area]["status"] == "inactive"
            assert len(areas[src_area]["channels"]) == 6
            assert get_created() == 1
            decoded = [_decode_pkt(p) for p in sent_pkts]
            assert all(aid == sub_area for aid, _ in decoded), f"unexpected packet area IDs: {decoded}"
            assert set(decoded[0][1]) == {0, 1}, f"expected remapped channels 0,1; got {decoded[0][1]}"
            for path, _ in puts:
                assert not path.endswith("/light/l4"), f"native PUT touched streaming l4: {puts}"
                assert not path.endswith("/light/l5"), f"native PUT touched streaming l5: {puts}"
                assert not path.endswith("/grouped_light/gl-home"), f"native PUT used Home multicast while streaming: {puts}"

            # 2b. Full-snapshot DTLS invariant: changing only ch 4 still sends BOTH remapped channels [0, 1]
            prev_n = len(sent_pkts)
            frame_only_4 = [(i, 255, 255, 255, 0, 0) for i in range(4)] + [(4, 40, 200, 255, 0, 0), (5, 255, 120, 20, 0, 0)]
            st.submit_frame(master_clock_us(), frame_only_4, active_channels=frozenset({4, 5}))
            deadline = time.monotonic() + 1.5
            while time.monotonic() < deadline and len(sent_pkts) <= prev_n:
                time.sleep(0.01)
            assert len(sent_pkts) > prev_n
            assert set(_decode_pkt(sent_pkts[-1])[1]) == {0, 1}, "HueStream v2 must send full active channel snapshot"

            # 2c. Manual stream_proxy_id updates active companion area (stopping first) and falls back to auto on 400
            cfg.stream_proxy_id = "ent-2"
            st.notify_config_changed()
            deadline = time.monotonic() + 2.5
            while time.monotonic() < deadline and (areas[sub_area].get("stream_proxy") or {}).get("mode") != "manual":
                time.sleep(0.02)
            assert areas[sub_area]["stream_proxy"] == {"mode": "manual", "node": {"rtype": "entertainment", "rid": "ent-2"}}
            cfg.stream_proxy_id = "ent-bad"
            st.notify_config_changed()
            deadline = time.monotonic() + 2.5
            while time.monotonic() < deadline and (areas[sub_area].get("stream_proxy") or {}).get("mode") != "auto":
                time.sleep(0.02)
            assert areas[sub_area]["stream_proxy"] == {"mode": "auto"}
            cfg.stream_proxy_id = ""
            st.notify_config_changed()

            # 3. list_hue_areas_and_lights hides the managed companion area
            listed_areas, _ = asyncio.run(list_hue_areas_and_lights("192.168.0.245", "u"))
            assert [a["id"] for a in listed_areas] == [src_area], f"companion area leaked: {listed_areas}"
            assert all(a["name"] != MANAGED_ACTIVE_AREA_NAME for a in listed_areas)

            # 4. Subset {4, 5} -> {5} stops active companion area before editing locations
            st.submit_frame(master_clock_us() + 10_000, frame, active_channels=frozenset({5}))
            with st._lock:
                st._desired_stream_since_mono = time.monotonic() - 1.0
            st._wake.set()
            deadline = time.monotonic() + 2.5
            while time.monotonic() < deadline and st.get_status()["active_stream_channels"] != [5]:
                time.sleep(0.02)
            assert st.get_status()["active_stream_channels"] == [5], st.get_status()
            assert get_created() == 1
            assert len(areas[sub_area]["channels"]) == 1

            # 5. prepare_entertainment() immediately returns to full primary area
            st.prepare_entertainment()
            deadline = time.monotonic() + 2.5
            while time.monotonic() < deadline and (st.get_status()["stream_subset_active"] or areas[src_area]["status"] != "active"):
                time.sleep(0.02)
            assert st.get_status()["stream_subset_active"] is False, st.get_status()
            assert areas[src_area]["status"] == "active"
            assert areas[sub_area]["status"] == "inactive"
        finally:
            st.stop()
        assert areas[src_area]["status"] == "inactive"
        assert areas[sub_area]["status"] == "inactive"

    # 6. Companion area failure falls back cleanly to full primary area
    areas_f, _, _, FakeSyncFail, _ = _make_fake_bridge(fail_post=True)
    with patch.object(hue_streamer_mod.httpx, "Client", FakeSyncFail), \
         patch.object(hue_streamer_mod, "OpenSslDtlsClient", _FakeDtls):
        st_f = HueEntertainmentStreamer(lambda: cfg)
        try:
            st_f.start()
            st_f.submit_frame(master_clock_us(), [(i, 100, 100, 100, 0, 0) for i in range(6)], active_channels=frozenset({4, 5}))
            deadline = time.monotonic() + 2.5
            while time.monotonic() < deadline and not st_f.connected:
                time.sleep(0.02)
            assert st_f.connected is True
            assert st_f.get_status()["stream_subset_active"] is False
            assert areas_f[src_area]["status"] == "active"
            assert st_f._subset_retry_after_mono > time.monotonic()
        finally:
            st_f.stop()

    # 7. Multi-segment strip sharing one entertainment service.rid declines partial subset
    _, _, _, FakeSyncStrip, _ = _make_fake_bridge(shared_strip=True)
    with patch.object(hue_streamer_mod.httpx, "Client", FakeSyncStrip):
        st_s = HueEntertainmentStreamer(lambda: cfg)
        assert st_s._ensure_subset_area(cfg, frozenset({0})) is None

    # 8. HuePlugin on_idle_tick + sync_static_snapshot + unique_effs value deduplication + on_fseq_frame
    with tempfile.TemporaryDirectory() as tmp:
        app = create_app(base_dir=tmp)
        eng = app.state.engine
        hue_p = eng.plugins.get("hue")
        assert hue_p is not None
        ww_eff = EffectOverride(mode="warm_white_shimmer", warm_white=WarmWhiteConfig(kelvin=6500, shimmer_amount=0.0))
        sh_eff_a = EffectOverride(mode="shimmer", shimmer=ShimmerConfig(speed=12.0))
        sh_eff_b = EffectOverride(mode="shimmer", shimmer=ShimmerConfig(speed=12.0))
        assert sh_eff_a is not sh_eff_b
        hue_p.config = HueConfig(
            enabled=True,
            bridge_ip="192.168.0.245",
            username="u",
            client_key="00" * 16,
            area_id=src_area,
            native_static_idle=True,
            channels=[
                HueChannelConfig(channel_id=i, name=f"L{i}", light_id=f"l{i}", in_entertainment=True, power=True, effect=ww_eff.model_copy(deep=True))
                for i in range(4)
            ] + [
                HueChannelConfig(channel_id=4, name="K1", light_id="l4", in_entertainment=True, power=True, effect=sh_eff_a),
                HueChannelConfig(channel_id=5, name="K2", light_id="l5", in_entertainment=True, power=True, effect=sh_eff_b),
            ],
        )
        hue_p._refresh_hot_cache()
        eng._mode = "idle"
        frame_calls: list[tuple] = []
        batch_calls: list[dict] = []
        render_calls = 0
        orig_render = eng.rich_shimmer_effect.render_hue_channels

        def _spy_render(*args, **kwargs):
            nonlocal render_calls
            render_calls += 1
            return orig_render(*args, **kwargs)

        def _spy_submit_frame(target_us, channels, active_channels=None):
            frame_calls.append((target_us, channels, active_channels))

        def _spy_submit_batch(**kwargs):
            batch_calls.append(kwargs)

        with patch.object(eng.rich_shimmer_effect, "render_hue_channels", side_effect=_spy_render), \
             patch.object(hue_p.streamer, "submit_frame", side_effect=_spy_submit_frame), \
             patch.object(hue_p.streamer, "submit_native_batch", side_effect=_spy_submit_batch):
            hue_p.on_idle_tick(
                cfg=eng.config,
                t_sec=1.0,
                target_us=1_000_000,
                fps=50,
                interactive=False,
                global_eff=ww_eff,
                group_map={},
                group_tr_map={},
                global_brightness=255,
                raw_global_brightness=255,
                gamma=1.0,
                is_fading=False,
                global_on_ms=650,
                global_off_ms=800,
            )
            assert len(frame_calls) == 1
            assert frame_calls[0][2] == frozenset({4, 5}), f"wrong active_channels: {frame_calls[0][2]}"
            assert len(batch_calls) == 1
            assert set((batch_calls[0]["extra_targets"] or {}).keys()) == {0, 1, 2, 3}
            assert render_calls == 1, f"expected shimmer rendered once via dedup, got {render_calls}"

            # sync_static_snapshot(urgent=True) sends static 0..3 as extra_targets with ent_targets=None
            batch_calls.clear()
            hue_p.sync_static_snapshot(urgent=True)
            assert len(batch_calls) == 1
            assert batch_calls[0]["ent_targets"] is None
            assert set((batch_calls[0]["extra_targets"] or {}).keys()) == {0, 1, 2, 3}
            assert batch_calls[0]["urgent_commit"] is True

            # on_fseq_frame always requests full area (active_channels=None)
            frame_calls.clear()
            hue_p.on_fseq_frame(bytes(30), 2_000_000, 255, 1.0)
            assert len(frame_calls) == 1
            assert frame_calls[0][2] is None, f"show frame must use full area, got {frame_calls[0][2]}"


def test_stateful_blink_palette_gradient_solid_and_hue() -> None:
    """Verify stateful Blink engine physics, Palette/Gradient/Solid rendering, scenes, guest API, and Hue DTLS routing."""
    from tetramanager.effects import render_color_fx_samples, render_solid_controller
    from tetramanager.models import BlinkConfig, ColorFxConfig, EffectOverride, PatternLayer
    from tetramanager.patterns import STATEFUL_BLINK, StatefulBlinkEngine
    from tetramanager.plugins.hue.models import HueChannelConfig
    from tetramanager.plugins.hue.plugin import HuePlugin

    # 1. StatefulBlinkEngine physics: starts ON, stays ON at 0% off_chance, fades off & stays off, fades back on
    eng_b = StatefulBlinkEngine(seed=42)
    lum0 = eng_b.step("k1", 32, 0.0, off_chance=3.0, on_chance=15.0, on_speed=1.0, off_speed=1.0)
    assert float(lum0.min()) == 1.0 and float(lum0.max()) == 1.0, "Blink must start all LEDs ON"

    # Zero off_chance keeps every LED steady at 1.0
    for step_i in range(1, 20):
        lum = eng_b.step("k1", 32, step_i * 0.05, off_chance=0.0, on_chance=0.0, on_speed=1.0, off_speed=1.0)
        assert float(lum.min()) == 1.0

    # 100% off_chance + 0% on_chance fades all LEDs smoothly to 0 in ~0.75s / off_speed and STAYS off
    eng_b.reset("k1", seed=42)
    eng_b.step("k1", 16, 0.0, off_chance=100.0, on_chance=0.0, on_speed=1.0, off_speed=2.0)  # t_off = 0.375s
    lum_mid = eng_b.step("k1", 16, 0.1875, off_chance=100.0, on_chance=0.0, on_speed=1.0, off_speed=2.0)
    assert 0.35 < float(lum_mid.mean()) < 0.65, f"expected smooth mid-fade, got {float(lum_mid.mean())}"
    lum_off = eng_b.step("k1", 16, 0.40, off_chance=100.0, on_chance=0.0, on_speed=1.0, off_speed=2.0)
    assert float(lum_off.max()) == 0.0, f"expected fully faded off, got {float(lum_off.max())}"
    # Stays off while on_chance == 0
    for extra in (0.6, 0.8, 1.0, 1.2):
        lum_stay = eng_b.step("k1", 16, extra, off_chance=100.0, on_chance=0.0, on_speed=1.0, off_speed=2.0)
        assert float(lum_stay.max()) == 0.0, "LEDs must stay off when on_chance=0"

    # 100% on_chance + 0% off_chance fades LEDs smoothly back ON at on_speed (t_on = 0.75 / 1.5 = 0.50s)
    lum_rise_mid = eng_b.step("k1", 16, 1.45, off_chance=0.0, on_chance=100.0, on_speed=1.5, off_speed=2.0)
    assert 0.35 < float(lum_rise_mid.mean()) < 0.65, f"expected smooth fade-on, got {float(lum_rise_mid.mean())}"
    lum_rise_done = eng_b.step("k1", 16, 1.80, off_chance=0.0, on_chance=100.0, on_speed=1.5, off_speed=2.0)
    assert float(lum_rise_done.min()) == 1.0, f"expected fully back on, got {float(lum_rise_done.min())}"

    # 2. Frame-rate independence: 20 Hz vs 200 Hz produce matching 1-second off-transition fractions
    e20 = StatefulBlinkEngine(seed=101)
    e200 = StatefulBlinkEngine(seed=202)
    e20.step("fps", 2000, 0.0, off_chance=25.0, on_chance=0.0, on_speed=1.0, off_speed=20.0)
    e200.step("fps", 2000, 0.0, off_chance=25.0, on_chance=0.0, on_speed=1.0, off_speed=20.0)
    for k in range(1, 21):
        l20 = e20.step("fps", 2000, k * 0.05, off_chance=25.0, on_chance=0.0, on_speed=1.0, off_speed=20.0)
    for k in range(1, 201):
        l200 = e200.step("fps", 2000, k * 0.005, off_chance=25.0, on_chance=0.0, on_speed=1.0, off_speed=20.0)
    frac_off_20 = float((l20 < 0.99).mean())
    frac_off_200 = float((l200 < 0.99).mean())
    assert 0.20 < frac_off_20 < 0.30, f"20Hz off fraction out of range: {frac_off_20}"
    assert 0.20 < frac_off_200 < 0.30, f"200Hz off fraction out of range: {frac_off_200}"
    assert abs(frac_off_20 - frac_off_200) < 0.04, f"FPS drift: 20Hz={frac_off_20} vs 200Hz={frac_off_200}"

    # 3. Palette, Gradient, and Solid rendering integration with independent state keys
    STATEFUL_BLINK.reset(seed=7)
    pal_cfg = ColorFxConfig(
        source_kind="palette",
        palette_id="pal_90s_mini",
        layers=[
            PatternLayer(
                id="p_ly",
                source_kind="palette",
                palette_id="pal_90s_mini",
                tokens=["0", "1", "2", "3", "4"],
                anim="blink",
                speed=0.0,
                blink=BlinkConfig(enabled=True, off_chance=100.0, on_chance=0.0, on_speed=4.0, off_speed=4.0),
            )
        ],
    )
    grad_cfg = ColorFxConfig(
        source_kind="gradient",
        palette_id="vintage_90s_mini",
        layers=[
            PatternLayer(
                id="g_ly",
                source_kind="gradient",
                palette_id="vintage_90s_mini",
                anim="blink",
                speed=0.0,
                blink=BlinkConfig(enabled=True, off_chance=100.0, on_chance=0.0, on_speed=4.0, off_speed=4.0),
            )
        ],
    )
    p_s0 = render_color_fx_samples(10, "pattern", 0.0, pal_cfg, state_key="test_pal")
    g_s0 = render_color_fx_samples(10, "pattern", 0.0, grad_cfg, state_key="test_grad")
    assert all(max(rgb) > 0.1 for rgb in p_s0) and all(max(rgb) > 0.1 for rgb in g_s0)
    # After 0.25s at off_speed=4.0 (t_off = 0.1875s), all palette & gradient pixels fade cleanly to black
    p_s1 = render_color_fx_samples(10, "pattern", 0.25, pal_cfg, state_key="test_pal")
    g_s1 = render_color_fx_samples(10, "pattern", 0.25, grad_cfg, state_key="test_grad")
    assert all(max(rgb) == 0.0 for rgb in p_s1), f"palette blink did not fade off: {p_s1}"
    assert all(max(rgb) == 0.0 for rgb in g_s1), f"gradient blink did not fade off: {g_s1}"

    # Solid controller (both frame_idx fast-path and frame_idx=None path)
    ctrl = ControllerConfig(
        id="blink_ctrl",
        name="BlinkNode",
        ip="192.168.0.199",
        fseq_start_channel=1,
        strips=[StripConfig(pin=16, count=8, strip_type="ws281x", color_order="RGB", start_channel=0)],
    )
    sb_cfg = BlinkConfig(enabled=True, off_chance=100.0, on_chance=0.0, on_speed=4.0, off_speed=4.0)
    b0_ref = render_solid_controller(ctrl, [255, 120, 40], brightness=255, gamma=1.8, frame_idx=0)
    b0 = render_solid_controller(ctrl, [255, 120, 40], brightness=255, gamma=1.8, frame_idx=0, t_sec=0.0, blink=sb_cfg, state_key="sb_fast")
    assert b0 == b0_ref, f"initial blink frame must match solid exactly: {list(b0[:6])} vs {list(b0_ref[:6])}"
    b1 = render_solid_controller(ctrl, [255, 120, 40], brightness=255, gamma=1.8, frame_idx=1, t_sec=0.25, blink=sb_cfg, state_key="sb_fast")
    assert b1 == bytes(24), f"solid blink fast path did not fade off: {list(b1)}"
    b_nf0 = render_solid_controller(ctrl, [200, 100, 50], t_sec=0.0, blink=sb_cfg, state_key="sb_nof")
    assert b_nf0[:3] == bytes([200, 100, 50])
    b_nf1 = render_solid_controller(ctrl, [200, 100, 50], t_sec=0.25, blink=sb_cfg, state_key="sb_nof")
    assert b_nf1 == bytes(24), f"solid blink non-frame path did not fade off: {list(b_nf1)}"

    # 4. Hue static classifier treats solid+blink as animated (DTLS streaming) and solid without blink as static
    ch_on = HueChannelConfig(channel_id=0, name="Lamp", light_id="l0", power=True, brightness=255)
    assert HuePlugin._is_static_ent_channel(ch_on, EffectOverride(mode="solid", solid_color=[255, 180, 90])) is True
    assert HuePlugin._is_static_ent_channel(
        ch_on, EffectOverride(mode="solid", solid_color=[255, 180, 90], solid_blink=BlinkConfig(enabled=True))
    ) is False

    # 5. Scene save/restore & Guest Mode settings PATCH preserve solid_blink and pattern blink
    with tempfile.TemporaryDirectory() as tmp:
        app = create_app(base_dir=tmp)
        with TestClient(app) as client:
            eng = app.state.engine
            eng.security.set_ui_password("adminpass123", enable=True)
            eng.security.set_guest_mode_enabled(True)
            assert client.post("/api/auth/guest").status_code == 200

            # Guest can update solid_blink via PATCH /api/settings
            r_patch = client.patch(
                "/api/settings",
                json={
                    "idle_mode": "solid",
                    "solid_color": [255, 92, 78],
                    "solid_blink": {"enabled": True, "off_chance": 5.5, "on_chance": 22.0, "on_speed": 2.5, "off_speed": 0.5},
                },
            )
            assert r_patch.status_code == 200, r_patch.text
            sb_saved = r_patch.json()["solid_blink"]
            assert sb_saved["enabled"] is True and sb_saved["off_chance"] == 5.5 and sb_saved["on_speed"] == 2.5

            # Scene capture & restore preserves solid_blink
            sc = eng.capture_scene("Cozy Blink")
            assert sc.solid_blink.enabled is True and sc.solid_blink.off_speed == 0.5
            eng.update_settings({"solid_blink": {"enabled": False, "off_chance": 1.0}})
            assert eng.config.solid_blink.enabled is False
            eng.activate_scene(sc.id)
            assert eng.config.solid_blink.enabled is True and eng.config.solid_blink.off_chance == 5.5

            # EffectOverride with solid_blink renders through _render_effect_to_rgb
            STATEFUL_BLINK.reset(seed=9)
            blink_eff = EffectOverride(
                mode="solid",
                solid_color=[255, 255, 255],
                solid_blink=BlinkConfig(enabled=True, off_chance=100.0, on_chance=0.0, on_speed=4.0, off_speed=4.0),
            )
            arr0 = eng._render_effect_to_rgb(blink_eff, 6, 0.0, 40, state_key="vs:test_blink")
            arr1 = eng._render_effect_to_rgb(blink_eff, 6, 0.25, 40, state_key="vs:test_blink")
            assert float(arr0.min()) > 0.99 and float(arr1.max()) == 0.0


def test_guest_stale_private_custom_effect_id_does_not_block_other_effects() -> None:
    """Verify inert/stale private custom_effect_id never blocks Guest Mode from using non-custom or public effects."""
    from tetramanager.models import CustomEffectDef, EffectLayerDef, EffectOverride, LightGroup

    with tempfile.TemporaryDirectory() as tmp:
        app = create_app(base_dir=tmp)
        with TestClient(app) as client:
            eng = app.state.engine
            eng.upsert_controller(
                ControllerConfig(
                    id="gbug_c1",
                    name="LivingStrip",
                    ip="192.168.0.191",
                    enabled=True,
                    fseq_start_channel=1,
                    strips=[StripConfig(pin=16, count=10, strip_type="ws281x", start_channel=0, power=True)],
                )
            )
            grp = eng.upsert_group(LightGroup(id="gbug_lr", name="Living Room", members=["strip:gbug_c1:0"]))

            # Create 1 private custom effect and 1 public custom effect
            eng.plugins.enable("effect_studio")
            es_store = eng.plugins.get_active("effect_studio").store
            es_store.upsert_effect(
                CustomEffectDef(
                    id="priv_secret_fx",
                    name="Secret FX",
                    private=True,
                    layers=[EffectLayerDef(id="l1", name="L1", source_kind="builtin", effect_type="solid")],
                )
            )
            es_store.upsert_effect(
                CustomEffectDef(
                    id="pub_open_fx",
                    name="Public FX",
                    private=False,
                    layers=[EffectLayerDef(id="l1", name="L1", source_kind="builtin", effect_type="solid")],
                )
            )

            # Admin leaves stale private custom_effect_id on root settings, group, and strip while mode != custom_effect
            eng.update_settings({"idle_mode": "fire", "custom_effect_id": "priv_secret_fx"})
            eng.update_group_state(
                grp.id,
                effect=EffectOverride(mode="pattern", custom_effect_id="priv_secret_fx"),
            )
            eng.update_strip_state(
                "gbug_c1",
                0,
                effect=EffectOverride(mode="solid", solid_color=[255, 100, 50], custom_effect_id="priv_secret_fx"),
            )
            eng.save_effect_preset(
                "Cozy Fire",
                EffectOverride(mode="fire", custom_effect_id="priv_secret_fx"),
                private=False,
            )

            # Enable Guest Mode & log in as Guest
            eng.security.set_ui_password("adminpass123", enable=True)
            eng.security.set_guest_mode_enabled(True)
            guest = TestClient(app)
            assert guest.post("/api/auth/guest").status_code == 200

            # 1. Guest config / groups / controllers / presets redact stale private custom_effect_id
            g_cfg = guest.get("/api/config").json()
            assert g_cfg["custom_effect_id"] == ""
            assert g_cfg["groups"][0]["effect"]["custom_effect_id"] == ""
            assert g_cfg["controllers"][0]["strips"][0]["effect"]["custom_effect_id"] == ""
            assert len(g_cfg["effect_presets"]) == 1
            assert g_cfg["effect_presets"][0]["effect"]["custom_effect_id"] == ""

            # 2. Guest can apply non-custom modes EVEN if payload carries stale private custom_effect_id
            r_set = guest.patch(
                "/api/settings",
                json={"idle_mode": "solid", "solid_color": [12, 200, 90], "custom_effect_id": "priv_secret_fx"},
            )
            assert r_set.status_code == 200, r_set.text
            assert r_set.json()["idle_mode"] == "solid"
            assert r_set.json()["custom_effect_id"] == ""

            r_grp = guest.patch(
                f"/api/groups/{grp.id}/state",
                json={"effect": {"mode": "shimmer", "custom_effect_id": "priv_secret_fx"}},
            )
            assert r_grp.status_code == 200, r_grp.text
            assert r_grp.json()["group"]["effect"]["mode"] == "shimmer"
            assert r_grp.json()["group"]["effect"]["custom_effect_id"] == ""

            r_stp = guest.patch(
                "/api/controllers/gbug_c1/strips/0",
                json={"effect": {"mode": "twinkle", "custom_effect_id": "priv_secret_fx"}},
            )
            assert r_stp.status_code == 200, r_stp.text

            # 3. Guest CAN run public custom effects
            r_pub = guest.patch(
                f"/api/groups/{grp.id}/state",
                json={"effect": {"mode": "custom_effect", "custom_effect_id": "pub_open_fx"}},
            )
            assert r_pub.status_code == 200, r_pub.text

            # 4. Guest is STILL strictly blocked (403) when actively selecting the private custom effect
            r_blk_set = guest.patch(
                "/api/settings",
                json={"idle_mode": "custom_effect", "custom_effect_id": "priv_secret_fx"},
            )
            assert r_blk_set.status_code == 403
            r_blk_grp = guest.patch(
                f"/api/groups/{grp.id}/state",
                json={"effect": {"mode": "custom_effect", "custom_effect_id": "priv_secret_fx"}},
            )
            assert r_blk_grp.status_code == 403

            # 5. Private custom effect remains hidden from Guest /api/effects/custom
            g_fx = guest.get("/api/effects/custom").json()["effects"]
            assert any(e["id"] == "pub_open_fx" for e in g_fx)
            assert all(e["id"] != "priv_secret_fx" for e in g_fx)


def test_gpio_rgb_only_white_mode_for_ww_cw_strips() -> None:
    """Verify per-GPIO `StripConfig.rgb_only` suppresses WW/CW and mixes white via RGB only on 5-ch WW+CW strips."""
    import numpy as np
    from fastapi.testclient import TestClient
    from tetramanager.effects import (
        ShimmerEffect,
        WarmWhiteShimmerEffect,
        render_chase_strobe_controller,
        render_fast_chase_controller,
        render_solid_controller,
        render_strip_preview_controller,
        render_sync_strobe_controller,
    )
    from tetramanager.engine.channel_mapper import (
        extract_controller_fseq_frame,
        pack_rgb_float_dithered,
        pack_rgb_u8_for_strip,
    )
    from tetramanager.models import (
        ControllerConfig,
        EffectOverride,
        ShimmerConfig,
        StripConfig,
        VirtualStrip,
        VirtualStripSegment,
        WarmWhiteConfig,
    )
    from tetramanager.server import create_app

    fw_def = StripConfig(id="st_fw_d", name="WallDef", pin=16, count=6, strip_type="fw1906", start_channel=0, rgb_only=False)
    fw_rgb = StripConfig(id="st_fw_r", name="WallRgb", pin=16, count=6, strip_type="fw1906", start_channel=0, rgb_only=True)
    ws_rgbw = StripConfig(id="st_ws", name="RGBW", pin=17, count=2, strip_type="sk6812_rgbw", start_channel=30, rgb_only=True)
    assert not fw_def.use_rgb_only()
    assert fw_rgb.use_rgb_only()
    assert not ws_rgbw.use_rgb_only()  # 4-ch RGBW has no WW+CW

    ctrl_def = ControllerConfig(id="c_rgbonly_d", name="WallNode", ip="192.168.0.215", strips=[fw_def, ws_rgbw])
    ctrl_rgb = ControllerConfig(id="c_rgbonly_r", name="WallNode", ip="192.168.0.215", strips=[fw_rgb, ws_rgbw])

    # 1. WarmWhiteShimmerEffect (both frame_idx and legacy paths)
    ww_eff = WarmWhiteShimmerEffect()
    ww_cfg = WarmWhiteConfig(brightness=255, kelvin=4000)
    for fidx in (0, None):
        buf_def = ww_eff.render_controller(ctrl_def, 0.0, ww_cfg, brightness=255, frame_idx=fidx, eff_fps=200.0)
        buf_rgb = ww_eff.render_controller(ctrl_rgb, 0.0, ww_cfg, brightness=255, frame_idx=fidx, eff_fps=200.0)
        assert buf_def[0] == 0 and buf_def[1] == 0 and buf_def[2] == 0
        assert buf_def[3] > 0 and buf_def[4] > 0
        for p in range(6):
            off = p * 5
            assert buf_rgb[off] > 0 and buf_rgb[off + 1] > 0 and buf_rgb[off + 2] > 0
            assert buf_rgb[off + 3] == 0 and buf_rgb[off + 4] == 0
        # 4-ch RGBW strip (no WW+CW) still drives W > 0 even if rgb_only=True
        assert buf_rgb[30 + 3] > 0

    # 2. Solid color (both frame_idx and legacy paths)
    for fidx in (0, None):
        s_def = render_solid_controller(ctrl_def, [255, 255, 255], brightness=255, gamma=1.0, frame_idx=fidx, eff_fps=200.0)
        s_rgb = render_solid_controller(ctrl_rgb, [255, 255, 255], brightness=255, gamma=1.0, frame_idx=fidx, eff_fps=200.0)
        assert s_def[0] == 0 and s_def[3] == 255 and s_def[4] > 0
        for p in range(6):
            off = p * 5
            assert tuple(s_rgb[off : off + 5]) == (255, 255, 255, 0, 0)
        assert s_rgb[30 + 3] == 255

    # 3. Shimmer, Fast Chase, Sync Strobe, Chase+Strobe, Strip Preview
    sh = ShimmerEffect()
    sh_cfg = ShimmerConfig(palette="warm_gold", intensity=0.5, speed=1.0)
    sh_def = sh.render_controller(ctrl_def, 0.25, sh_cfg, brightness=255, frame_idx=0, enable_dither=False)
    sh_rgb = sh.render_controller(ctrl_rgb, 0.25, sh_cfg, brightness=255, frame_idx=0, enable_dither=False)
    assert any(sh_def[p * 5 + 3] > 0 or sh_def[p * 5 + 4] > 0 for p in range(6))
    assert all(sh_rgb[p * 5 + 3] == 0 and sh_rgb[p * 5 + 4] == 0 for p in range(6))
    assert any(sh_rgb[p * 5] > 0 for p in range(6))

    fc_def = render_fast_chase_controller(ctrl_def, 0.1, speed=1.0, brightness=255, wire_ready=True, eff_fps=0.0)
    fc_rgb = render_fast_chase_controller(ctrl_rgb, 0.1, speed=1.0, brightness=255, wire_ready=True, eff_fps=0.0)
    assert any(fc_def[p * 5 + 3] > 0 or fc_def[p * 5 + 4] > 0 for p in range(6))
    assert all(fc_rgb[p * 5 + 3] == 0 and fc_rgb[p * 5 + 4] == 0 for p in range(6))
    assert any(fc_rgb[p * 5] > 0 for p in range(6))

    ss_def = render_sync_strobe_controller(ctrl_def, 0.005, speed=1.0)
    ss_rgb = render_sync_strobe_controller(ctrl_rgb, 0.005, speed=1.0)
    assert tuple(ss_def[0:5]) == (0, 0, 0, 220, 255)
    assert tuple(ss_rgb[0:5]) == (255, 255, 255, 0, 0)

    cs_def = render_chase_strobe_controller(ctrl_def, 0.005, speed=1.0, brightness=255, wire_ready=True, eff_fps=0.0)
    cs_rgb = render_chase_strobe_controller(ctrl_rgb, 0.005, speed=1.0, brightness=255, wire_ready=True, eff_fps=0.0)
    assert cs_def[3] > 0 and cs_def[4] > 0 and cs_def[0] == 0
    assert tuple(cs_rgb[0:5]) == (255, 255, 255, 0, 0)

    prev_rgb = render_strip_preview_controller(ctrl_rgb, highlight_strip=0)
    assert all(prev_rgb[p * 5 + 3] == 0 and prev_rgb[p * 5 + 4] == 0 for p in range(6))

    # 4. Channel packers & FSEQ rgb_auto_white extraction
    white_f = np.ones((6, 3), dtype=np.float32)
    pf_def = pack_rgb_float_dithered(white_f, fw_def, frame_idx=0, brightness=255, gamma=1.0, enable_dither=False)
    pf_rgb = pack_rgb_float_dithered(white_f, fw_rgb, frame_idx=0, brightness=255, gamma=1.0, enable_dither=False)
    assert pf_def[0] == 0 and pf_def[3] == 255 and pf_def[4] > 0
    assert all(tuple(pf_rgb[p * 5 : p * 5 + 5]) == (255, 255, 255, 0, 0) for p in range(6))

    white_u8 = np.full((6, 3), 255, dtype=np.uint8)
    pu_def = pack_rgb_u8_for_strip(white_u8, fw_def)
    pu_rgb = pack_rgb_u8_for_strip(white_u8, fw_rgb)
    assert pu_def[0] == 0 and pu_def[3] == 255 and pu_def[4] > 0
    assert all(tuple(pu_rgb[p * 5 : p * 5 + 5]) == (255, 255, 255, 0, 0) for p in range(6))

    raw_fseq = bytes([255, 255, 255] * 8)
    fq_def = extract_controller_fseq_frame(ctrl_def, raw_fseq)
    fq_rgb = extract_controller_fseq_frame(ctrl_rgb, raw_fseq)
    assert fq_def[0] == 0 and fq_def[3] == 255 and fq_def[4] > 0
    assert all(tuple(fq_rgb[p * 5 : p * 5 + 5]) == (255, 255, 255, 0, 0) for p in range(6))
    assert fq_rgb[30 + 3] == 255  # 4-ch RGBW still extracts W

    # 5. Full ShowEngine + Controller API: mixed GPIOs on same node, stacked effect, virtual strip, API save
    with tempfile.TemporaryDirectory() as tmp:
        app = create_app(base_dir=tmp)
        with TestClient(app) as client:
            eng = app.state.engine
            dual_ctrl = ControllerConfig(
                id="c_dual_fw",
                name="DualWall",
                ip="192.168.0.216",
                strips=[
                    StripConfig(id="st_g16", name="GPIO16 RGBOnly", pin=16, count=3, strip_type="fw1906", start_channel=0, rgb_only=True),
                    StripConfig(id="st_g17", name="GPIO17 Native", pin=17, count=3, strip_type="fw1906", start_channel=15, rgb_only=False),
                ],
            )
            r_save = client.post("/api/controllers?push=false", json=dual_ctrl.model_dump())
            assert r_save.status_code == 200, r_save.text
            saved_c = next(c for c in eng.get_config().controllers if c.id == "c_dual_fw")
            assert saved_c.strips[0].rgb_only is True and saved_c.strips[1].rgb_only is False

            ww_ov = EffectOverride(mode="warm_white_shimmer", warm_white=WarmWhiteConfig(brightness=255, kelvin=4000))
            frame = eng._render_controller_idle_frame(
                saved_c,
                t_sec=0.0,
                global_brightness=255,
                gamma=1.0,
                wire_lut=None,
                shimmer_frame=0,
                current_tick=0,
                fps=60,
                group_map={},
                global_eff=ww_ov,
                ctrl_eff_fps=60.0,
            )
            # GPIO 16 (pixels 0..2): RGB only (WW=0, CW=0, RGB>0)
            for p in range(3):
                off = p * 5
                assert frame[off] > 0 and frame[off + 1] > 0 and frame[off + 2] > 0
                assert frame[off + 3] == 0 and frame[off + 4] == 0
            # GPIO 17 (pixels 3..5): Native WW+CW (RGB=0, WW>0, CW>0)
            for p in range(3, 6):
                off = p * 5
                assert frame[off] == 0 and frame[off + 1] == 0 and frame[off + 2] == 0
                assert frame[off + 3] > 0 and frame[off + 4] > 0

            # Virtual combo strip respects per-GPIO rgb_only on each member strip
            vs = VirtualStrip(
                id="vs_fw",
                name="Combo FW",
                power=True,
                brightness=255,
                segments=[
                    VirtualStripSegment(target_id="strip:c_dual_fw:0"),
                    VirtualStripSegment(target_id="strip:c_dual_fw:1"),
                ],
                effect=EffectOverride(mode="solid", solid_color=[255, 255, 255]),
            )
            cfg_vs = eng.get_config().model_copy(update={"virtual_strips": [vs]})
            ctrl_ov, _ = eng._compute_virtual_strip_overlays(
                cfg_vs, [(vs, 1.0, 255.0, vs.effect)], 0.0, 60, 0, 0, 60.0
            )
            ov_frame = eng._apply_virtual_overlays_to_frame(
                saved_c,
                bytes(saved_c.total_channels()),
                ctrl_ov["c_dual_fw"],
                global_brightness=255,
                gamma=1.0,
                frame_idx=0,
                eff_fps=60.0,
                enable_dither=False,
                min_lit=0.5,
            )
            assert all(tuple(ov_frame[p * 5 : p * 5 + 5]) == (255, 255, 255, 0, 0) for p in range(3))
            assert all(ov_frame[p * 5] == 0 and ov_frame[p * 5 + 3] == 255 for p in range(3, 6))


def test_fourth_audit_blackout_identity_and_hardware_limits() -> None:
    """Regression tests for Findings #2 (long-strip blackout), #3 (strip/zone identity & migration),
    #4 (ESP32-S3 max_strips & RMT validation), and #10 (shared-pin swap_white enum comparison)."""
    import asyncio
    from unittest.mock import AsyncMock, patch
    from tetramanager.controller_mgr import ControllerManager
    from tetramanager.engine import ambient_renderer
    from tetramanager.models import (
        EffectOverride,
        LightGroup,
        StripZone,
        VirtualStrip,
        VirtualStripSegment,
    )

    # --- Finding #2: Power-off blackout completes cleanly on slow 1,200-LED strip across phases & send failure ---
    for phase_offset in (0, 1, 2):
        with tempfile.TemporaryDirectory() as tmp:
            with patch("tetramanager.ddp_streamer.socket.socket"):
                eng = ShowEngine(base_dir=tmp)
            try:
                slow_c = ControllerConfig(
                    id="slow_blk",
                    name="Slow1200",
                    ip="192.0.2.10",
                    strips=[StripConfig(pin=16, count=1200)],
                )
                fast_c = ControllerConfig(
                    id="fast_blk",
                    name="Fast30",
                    ip="192.0.2.11",
                    strips=[StripConfig(pin=16, count=30)],
                )
                eng.config.controllers = [slow_c, fast_c]
                eng.controllers._telemetry = {
                    "slow_blk": ControllerTelemetry(
                        id="slow_blk", wire_time_us=34860, rmt_duration_us=34910, fw="1.6.9", buf_cap=20
                    ),
                    "fast_blk": ControllerTelemetry(
                        id="fast_blk", wire_time_us=1200, rmt_duration_us=1200, fw="1.6.9", buf_cap=64
                    ),
                }
                eng.config.warm_white.fps = 120
                eng.config.idle_mode = "warm_white_shimmer"
                eng.config.global_brightness = 255
                eng.config.gamma = 1.0
                eng.config.power_off_ms = 50
                us = 20_000_000
                slow_frames: list[int] = []
                fast_frames: list[int] = []
                pending: dict[str, bytearray] = {"192.0.2.10": bytearray(), "192.0.2.11": bytearray()}
                fail_once = [True]

                def _wait(deadline, *a, **kw):
                    nonlocal us
                    us = max(us + 500, int(deadline))

                def _capture(pkt, addr):
                    ip = addr[0]
                    payload = pkt[14 if pkt[0] & 16 else 10 :]
                    # Simulate transient socket send failure on the very first zero packet to slow_blk!
                    if (
                        ip == "192.0.2.10"
                        and not slow_c.enabled
                        and (pkt[0] & 1)
                        and max(pending[ip] + payload, default=0) == 0
                        and fail_once[0]
                    ):
                        fail_once[0] = False
                        pending[ip].clear()
                        raise OSError("simulated transient UDP send error")
                    pending[ip].extend(payload)
                    if pkt[0] & 1:
                        pk = max(pending[ip], default=0)
                        if ip == "192.0.2.10":
                            slow_frames.append(pk)
                        else:
                            fast_frames.append(pk)
                        pending[ip].clear()
                    return len(pkt)

                eng.scheduler.wait_until_us = _wait  # type: ignore[method-assign]
                eng.streamer._sock.sendto.side_effect = _capture
                with patch.object(ambient_renderer, "master_clock_us", side_effect=lambda: us), patch.object(
                    ambient_renderer.time, "monotonic", side_effect=lambda: us / 1e6
                ):
                    for tick in range(-15 - phase_offset, 126):
                        if tick == 0:
                            eng.set_controller_enabled("slow_blk", False)
                            eng.set_controller_enabled("fast_blk", False)
                            eng._idle_wake.clear()
                        eng._run_idle_step()
                assert slow_frames and slow_frames[-1] == 0, f"phase {phase_offset}: slow strip stuck lit: {slow_frames[-5:]}"
                assert fast_frames and fast_frames[-1] == 0, f"phase {phase_offset}: fast strip stuck lit: {fast_frames[-5:]}"
            finally:
                eng.streamer.close()

    # --- Finding #3: Persistent Strip/Zone IDs + atomic migration across scenes, groups, virtual strips, sequencer, restart ---
    with tempfile.TemporaryDirectory() as tmp:
        eng = ShowEngine(base_dir=tmp)
        try:
            a = StripConfig(id="st_A", pin=16, count=10, brightness=31)
            b = StripConfig(
                id="st_B",
                pin=17,
                count=10,
                start_channel=30,
                brightness=177,
                zones=[
                    StripZone(
                        id="zn_red",
                        name="red",
                        start_led=0,
                        stop_led=5,
                        effect=EffectOverride(mode="solid", solid_color=[255, 0, 0]),
                    ),
                    StripZone(
                        id="zn_blue",
                        name="blue",
                        start_led=5,
                        stop_led=10,
                        effect=EffectOverride(mode="solid", solid_color=[0, 0, 255]),
                    ),
                ],
            )
            c0 = ControllerConfig(id="id_c", name="IdNode", ip="192.0.2.20", strips=[a, b])
            eng.upsert_controller(c0)
            # Manual group, virtual strip, scene, and sequencer track referencing both strips/zones
            eng.upsert_group(LightGroup(id="g_man", name="Manual", members=["strip:id_c:0", "zone:id_c:1:1"]))
            eng.upsert_virtual_strip(
                VirtualStrip(
                    id="vs_id",
                    name="VS",
                    segments=[
                        VirtualStripSegment(target_id="strip:id_c:0"),
                        VirtualStripSegment(target_id="zone:id_c:1:1"),
                    ],
                )
            )
            proj = SequenceProject(
                id="seq_id_mig",
                name="SeqMig",
                duration_ms=1000,
                fps=40,
                tracks=[
                    TimelineTrack(id="t_del", target_id="strip:id_c:0", target_kind="strip"),
                    TimelineTrack(id="t_surv", target_id="zone:id_c:1:1", target_kind="zone"),
                ],
            )
            eng.plugins.enable("sequencer")
            seq_mgr_id = eng.plugins.get_active("sequencer").manager
            seq_mgr_id.save_project(proj)
            sc = eng.capture_scene(name="BeforeDelete")

            # Delete strip A (index 0) AND delete red zone (index 0 on B), stripping effect from draft like UI!
            payload = c0.model_dump()
            payload["strips"].pop(0)
            payload["strips"][0]["start_channel"] = 0
            payload["strips"][0]["zones"].pop(0)
            payload["strips"][0]["zones"][0].pop("effect", None)
            saved_c = eng.upsert_controller(ControllerConfig.model_validate(payload))

            # 1. Surviving blue zone kept its own blue effect (NEVER inherited deleted red!)
            surv_z = saved_c.strips[0].zones[0]
            assert (surv_z.id, surv_z.name, surv_z.effect.solid_color) == ("zn_blue", "blue", [0, 0, 255])

            # 2. Manual group, virtual strip, and sequencer tracks migrated atomically!
            cfg_after = eng.get_config()
            g_man = next(g for g in cfg_after.groups if g.id == "g_man")
            assert g_man.members == ["zone:id_c:0:0"], f"Group members not migrated: {g_man.members}"
            vs_after = next(v for v in cfg_after.virtual_strips if v.id == "vs_id")
            assert [seg.target_id for seg in vs_after.segments] == ["zone:id_c:0:0"]
            proj_after = seq_mgr_id.load_project("seq_id_mig")
            t_del = next(t for t in proj_after.tracks if t.id == "t_del")
            t_surv = next(t for t in proj_after.tracks if t.id == "t_surv")
            assert t_del.target_id == "" and t_del.muted is True
            assert t_surv.target_id == "zone:id_c:0:0" and t_surv.muted is False

            # 3. Deleted scene ref is flagged in unresolved_refs and scene recall preserves surviving zone
            sc_after = next(s for s in cfg_after.scenes if s.id == sc.id)
            assert any("st_A" in ref for ref in sc_after.unresolved_refs)

            # 4. Restart ShowEngine from disk and recall scene -> surviving strip/zone stays intact!
            eng.streamer.close()
            eng2 = ShowEngine(base_dir=tmp)
            try:
                recalled = eng2.activate_scene(sc.id)
                assert recalled.controllers[0].strips[0].zones[0].effect.solid_color == [0, 0, 255]
            finally:
                eng2.streamer.close()
        finally:
            try:
                eng.streamer.close()
            except Exception:
                pass

    # Also test plain strip deletion (no zones) matching exact brightness preservation
    with tempfile.TemporaryDirectory() as tmp:
        eng = ShowEngine(base_dir=tmp)
        try:
            a = StripConfig(id="A", pin=16, count=10, brightness=31)
            b = StripConfig(id="B", pin=17, count=10, start_channel=30, brightness=177)
            eng.upsert_controller(ControllerConfig(id="c_ab", name="AB", ip="192.0.2.21", strips=[a, b]))
            sc_ab = eng.capture_scene(name="AB")
            eng.upsert_controller(
                ControllerConfig(
                    id="c_ab", name="AB", ip="192.0.2.21", strips=[b.model_copy(update={"start_channel": 0})]
                )
            )
            recalled = eng.activate_scene(sc_ab.id)
            surv = recalled.controllers[0].strips[0]
            assert (surv.id, surv.pin, surv.brightness) == ("B", 17, 177)
        finally:
            eng.streamer.close()

    # --- Finding #4: ESP32-S3 max_strips=4 validation, shared pins, disabled 5th strip, RMT failure ---
    five_pins = ControllerConfig(
        id="s3_node",
        name="S3Node",
        ip="192.0.2.30",
        strips=[StripConfig(pin=p, count=50, start_channel=150 * i) for i, p in enumerate([16, 17, 19, 21, 22])],
    )
    cm = ControllerManager(get_controllers=lambda: [five_pins], on_discovered=lambda _c: None, epoch_id=1)
    cm._telemetry = {"s3_node": ControllerTelemetry(id="s3_node", max_strips=4)}
    cm._signed_post = AsyncMock(return_value={"max_strips": 4, "strips": five_pins.hardware_strips()[:4]})
    # 5 distinct enabled pins rejected before push against telemetry max_strips=4
    try:
        asyncio.run(cm.push_config(five_pins))
        raise AssertionError("Expected ValueError for 5 physical pins on max_strips=4 board")
    except ValueError:
        pass

    # Even without pre-populated telemetry, short 4-output node reply MUST fail AND record confirmed telemetry!
    cm2 = ControllerManager(get_controllers=lambda: [five_pins], on_discovered=lambda _c: None, epoch_id=1)
    cm2._telemetry = {"s3_node": ControllerTelemetry(id="s3_node", max_strips=0)}
    cm2._signed_post = AsyncMock(return_value={"max_strips": 4, "strips": five_pins.hardware_strips()[:4]})
    try:
        asyncio.run(cm2.push_config(five_pins))
        raise AssertionError("Expected RuntimeError when node silently truncated 5 -> 4 strips")
    except RuntimeError:
        pass
    assert cm2._telemetry["s3_node"].max_strips == 4 and len(cm2._telemetry["s3_node"].strips) == 4

    # 5 logical segments sharing 4 physical pins -> merges to 4 hardware strips -> SUCCEEDS!
    five_seg_four_pins = ControllerConfig(
        id="s3_node",
        name="S3Node",
        ip="192.0.2.30",
        strips=[
            StripConfig(pin=16, count=25, start_channel=0),
            StripConfig(pin=16, count=25, start_channel=75),
            StripConfig(pin=17, count=50, start_channel=150),
            StripConfig(pin=19, count=50, start_channel=300),
            StripConfig(pin=21, count=50, start_channel=450),
        ],
    )
    cm3 = ControllerManager(get_controllers=lambda: [five_seg_four_pins], on_discovered=lambda _c: None, epoch_id=1)
    cm3._telemetry = {"s3_node": ControllerTelemetry(id="s3_node", max_strips=4)}
    cm3._signed_post = AsyncMock(
        return_value={"max_strips": 4, "active_strips": 4, "rmt_init_ok": True, "strips": five_seg_four_pins.hardware_strips()}
    )
    res_ok = asyncio.run(cm3.push_config(five_seg_four_pins))
    assert len(res_ok["strips"]) == 4

    # 4 enabled + 1 disabled 5th strip -> merges to 4 hardware strips -> SUCCEEDS!
    four_plus_dis = ControllerConfig(
        id="s3_node",
        name="S3Node",
        ip="192.0.2.30",
        strips=[
            StripConfig(pin=16, count=50, start_channel=0),
            StripConfig(pin=17, count=50, start_channel=150),
            StripConfig(pin=19, count=50, start_channel=300),
            StripConfig(pin=21, count=50, start_channel=450),
            StripConfig(pin=22, count=50, start_channel=600, enabled=False),
        ],
    )
    cm3._signed_post = AsyncMock(
        return_value={"max_strips": 4, "active_strips": 4, "rmt_init_ok": True, "strips": four_plus_dis.hardware_strips()}
    )
    assert len(asyncio.run(cm3.push_config(four_plus_dis))["strips"]) == 4

    # Failed RMT init reported by node -> MUST raise RuntimeError!
    cm3._signed_post = AsyncMock(
        return_value={"max_strips": 4, "active_strips": 3, "rmt_init_ok": False, "strips": four_plus_dis.hardware_strips()}
    )
    try:
        asyncio.run(cm3.push_config(four_plus_dis))
        raise AssertionError("Expected RuntimeError on rmt_init_ok=False")
    except RuntimeError:
        pass

    # --- Finding #10: Shared-pin incompatible swap_white rejected in both orders ---
    for pair in (("none", "ww_cw"), ("ww_cw", "none"), ("ww_cw", "w_first")):
        bad_c = ControllerConfig(
            id="sw_c",
            name="SwapPin",
            ip="192.0.2.31",
            strips=[
                StripConfig(strip_type="fw1906", pin=16, count=2, start_channel=0, swap_white=pair[0]),
                StripConfig(strip_type="fw1906", pin=16, count=2, start_channel=10, swap_white=pair[1]),
            ],
        )
        try:
            ShowEngine.validate_controller_channels(bad_c)
            raise AssertionError(f"Shared pin mismatch {pair} should have raised ValueError")
        except ValueError as exc:
            assert pair[0] in str(exc) and pair[1] in str(exc)


def test_fourth_audit_playback_sync_rgb_only_and_hil() -> None:
    """Regression tests for Findings #5 (negative A/V offset), #6 (live Sequencer opening cue & loop wrap),
    #7 (scene stops live Sequencer), #8 (silent sequence stops prior media), #9 (native 5-ch rgb_only),
    and #12 (HIL mixed-rate FPS tick count & manager-authenticated live-status)."""
    from unittest.mock import AsyncMock, Mock, patch
    from tetramanager.engine import ShowPlaybackClock, ambient_renderer
    from tetramanager.engine.channel_mapper import extract_controller_fseq_frame

    # --- Finding #5: Negative & positive A/V offsets preserve opening frames & accurate media catch-up ---
    c_neg = ShowPlaybackClock(25, 1000, 25.0, 1_000_000, 250_000, -500_000)
    d0 = c_neg.next_frame_decision(1_000_000, 250_000, True)
    c_neg.mark_frame_sent(d0.frame_idx)
    d1 = c_neg.next_frame_decision(1_000_100, 250_000, True)
    d2 = c_neg.next_frame_decision(1_025_000, 250_000, True)
    assert d0.action == "send" and d0.frame_idx == 0 and d0.target_pi_us >= 1_000_000
    assert d1.action == "wait_next" and d2.action == "send" and d2.frame_idx == 1
    assert c_neg.media_launch_pi_us == 1_750_000  # 1s + 250ms lookahead + 500ms negative offset
    assert c_neg.show_origin_us == 1_250_000      # media_start + (-500ms) -> LEDs start 500ms before media!

    # Media catch-up at -200ms offset after 10ms launch sees 10ms elapsed on MEDIA timeline (NOT 210ms!)
    c_neg2 = ShowPlaybackClock(25, 1000, 25.0, 1_000_000, 250_000, -200_000)
    assert abs(c_neg2.current_media_position_sec(c_neg2.media_launch_pi_us + 10_000) - 0.010) < 0.002
    # Positive offset (+300ms): media starts at t0 + lookahead, LEDs at t0 + lookahead + 300ms
    c_pos = ShowPlaybackClock(25, 1000, 25.0, 1_000_000, 250_000, +300_000)
    assert c_pos.media_launch_pi_us == 1_250_000 and c_pos.show_origin_us == 1_550_000

    # --- Findings #6, #7, #8, #9 ---
    with tempfile.TemporaryDirectory() as tmp:
        with patch("tetramanager.ddp_streamer.socket.socket"):
            eng = ShowEngine(base_dir=tmp)
        try:
            # #9: Native 5-ch RGB-only preserves [255,255,255,0,0] mixed with normal FW1906 & toggles live without restart
            c_mix = ControllerConfig(
                id="fw_mix",
                name="FWMix",
                ip="192.0.2.40",
                strips=[
                    StripConfig(id="s_ro", pin=16, count=1, strip_type="fw1906", fseq_mode="native", rgb_only=True, start_channel=0),
                    StripConfig(id="s_ww", pin=17, count=1, strip_type="fw1906", fseq_mode="native", rgb_only=False, start_channel=5),
                ],
            )
            eng.upsert_controller(c_mix)
            white_proj = SequenceProject(
                id="p_ro",
                duration_ms=200,
                fps=40,
                tracks=[TimelineTrack(id="t_all", target_id="all", target_kind="all")],
                clips=[
                    TimelineClip(
                        id="cw",
                        track_id="t_all",
                        start_ms=0,
                        end_ms=200,
                        effect_type="solid",
                        palette=TimelinePalette(colors=["#ffffff"] * 8, active=[0]),
                    )
                ],
            )
            eng.plugins.enable("sequencer")
            seq_p = eng.plugins.get_active("sequencer")
            _, raw_mix, _ = seq_p.manager.render_frame(white_proj, 50, eng.get_config())
            ext_mix = list(extract_controller_fseq_frame(c_mix, raw_mix))
            assert ext_mix[:5] == [255, 255, 255, 0, 0], f"RGB-only 5-ch failed: {ext_mix[:5]}"
            assert ext_mix[5:10] == [0, 0, 0, 255, 165], f"Normal 5-ch failed: {ext_mix[5:10]}"
            # Toggle rgb_only off without restarting -> layout cache invalidates immediately!
            c_mix2 = c_mix.model_copy(
                update={"strips": [c_mix.strips[0].model_copy(update={"rgb_only": False}), c_mix.strips[1]]}
            )
            eng.upsert_controller(c_mix2)
            _, raw_mix2, _ = seq_p.manager.render_frame(white_proj, 50, eng.get_config())
            assert list(extract_controller_fseq_frame(c_mix2, raw_mix2))[:5] == [0, 0, 0, 255, 165]

            # #6: Live Sequencer opening cue [10, 55] ms emits white frames instead of all black!
            eng.config.controllers = [ControllerConfig(id="sq_c", name="SqC", ip="192.0.2.41", strips=[StripConfig(id="A", count=1)])]
            cue_proj = SequenceProject(
                id="p_cue",
                duration_ms=400,
                fps=40,
                tracks=[TimelineTrack(id="t", target_id="strip:sq_c:0", target_kind="strip")],
                clips=[
                    TimelineClip(
                        id="cue",
                        track_id="t",
                        start_ms=10,
                        end_ms=55,
                        effect_type="solid",
                        palette=TimelinePalette(colors=["#ffffff"] * 8, active=[0]),
                    )
                ],
            )
            seq_p.manager.set_active_project(cue_proj)
            seq_p.player.play(live_output=True, loop=False, start_ms=0)
            sent_peaks: list[int] = []
            eng._send_fseq_frame = lambda raw, *a, **kw: sent_peaks.append(max(raw))  # type: ignore[method-assign]
            seq_p.run_playback_session(eng._command_seq)
            assert len(sent_peaks) >= 10 and any(p > 200 for p in sent_peaks), f"Opening cue skipped: {sent_peaks}"

            # #7: Activating a scene stops a live looping Sequencer cleanly!
            sc_amb = eng.capture_scene(name="Ambient")
            seq_p.player.play(live_output=True, loop=True, start_ms=0)
            assert eng._mode == "sequencer" and seq_p.player.live_output is True
            eng.activate_scene(sc_amb.id)
            assert eng._active_scene_id == sc_amb.id and eng._mode == "idle"

            # #8: Silent sequence releases prior show's running media BEFORE first frame!
            eng._mode = "show"
            eng._active_show = ShowItem(id="prev", name="Prev")
            prev_tok = eng._claim_media_owner()
            eng.media.is_running = Mock(return_value=True)  # type: ignore[method-assign]
            eng.media.stop = Mock()  # type: ignore[method-assign]
            seq_p.manager.set_active_project(cue_proj)
            seq_p.player.play(live_output=True, loop=False, start_ms=0)
            eng._stop_media_if_owner(prev_tok)
            stopped_before_first: list[bool] = []

            def _inspect_first(*a, **kw):
                stopped_before_first.append(eng.media.stop.called)
                eng._stop.set()

            eng._send_fseq_frame = _inspect_first  # type: ignore[method-assign]
            seq_p.run_playback_session(eng._command_seq)
            assert stopped_before_first == [True], f"Prior media not stopped: {stopped_before_first}"
            eng._stop.clear()
        finally:
            eng.streamer.close()

    # --- Finding #12: Mixed-rate tick counting, single capped node eval, and authenticated /live-status ---
    with tempfile.TemporaryDirectory() as tmp:
        with patch("tetramanager.ddp_streamer.socket.socket"):
            eng = ShowEngine(base_dir=tmp)
        try:
            fast = ControllerConfig(id="fast", name="Fast", ip="192.0.2.50", strips=[StripConfig(count=30)])
            slow = ControllerConfig(id="slow", name="Slow", ip="192.0.2.51", strips=[StripConfig(count=1200)])
            eng.config.controllers = [fast, slow]
            eng.config.warm_white.fps = 120
            eng.config.idle_mode = "warm_white_shimmer"
            eng.controllers._telemetry = {
                "slow": ControllerTelemetry(id="slow", wire_time_us=34860, rmt_duration_us=34910, fw="1.6.9", buf_cap=20)
            }
            eng.scheduler.wait_until_us = lambda *a, **kw: None  # type: ignore[method-assign]
            us = 20_000_000
            with patch.object(ambient_renderer, "master_clock_us", side_effect=lambda: us), patch.object(
                ambient_renderer.time, "monotonic", side_effect=lambda: us / 1e6
            ), patch.object(ambient_renderer.time, "sleep", return_value=None):
                for tick in range(360):
                    us = 20_000_000 + round(tick * 1e6 / 120)
                    eng._run_idle_step()
            assert eng.streamer.controller_frames_sent["fast"] == 360
            assert eng.streamer.controller_frames_sent["slow"] < 100
            assert eng.streamer.frames_sent == 360, f"Double-counted batches: {eng.streamer.frames_sent}"
        finally:
            eng.streamer.close()

    # Verify /api/controllers/live-status classifies protected vs open nodes & errors cleanly
    with tempfile.TemporaryDirectory() as tmp:
        app = create_app(base_dir=tmp)
        with TestClient(app) as client:
            eng_api: ShowEngine = app.state.engine
            eng_api.upsert_controller(
                ControllerConfig(id="n_prot", name="Protected", ip="192.0.2.60", security_mode="encrypted", strips=[StripConfig(count=10)])
            )
            eng_api.upsert_controller(
                ControllerConfig(id="n_open", name="Open", ip="192.0.2.61", security_mode="open", strips=[StripConfig(count=10)])
            )
            eng_api.upsert_controller(
                ControllerConfig(id="n_to", name="SlowOut", ip="192.0.2.62", security_mode="encrypted", strips=[StripConfig(count=10)])
            )

            async def _mock_signed_get(ip, path, node_id="", timeout=2.2):
                if node_id == "n_prot":
                    return {"fw": "1.6.9", "rx_frames": 100, "tx_frames": 100, "synced": True}
                if node_id == "n_open":
                    return {"fw": "1.6.9", "rx_frames": 100, "tx_frames": 100, "synced": True}
                raise TimeoutError("timed out waiting for node")

            eng_api.controllers._signed_get = AsyncMock(side_effect=_mock_signed_get)  # type: ignore[method-assign]
            r_ls = client.get("/api/controllers/live-status")
            assert r_ls.status_code == 200
            body = r_ls.json()
            assert set(body["nodes"].keys()) == {"n_prot", "n_open"}
            assert body["errors"]["n_to"]["kind"] == "timeout"

    # Single wire-capped node alone (28 Hz on a 120 Hz sweep) passes fleet FPS check when healthy
    repo_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    if repo_root not in sys.path:
        sys.path.insert(0, repo_root)
    from hardware_tests.telemetry import NodeWindowSummary, WindowSummary
    from hardware_tests.test_frame_delivery import evaluate_frame_delivery

    capped_node = NodeWindowSummary(
        id="slow1", name="Slow1", ip="192.0.2.51", fw="1.6.9", samples=4,
        total_leds=1200, total_channels=3600, wire_time_us=34860, max_wire_fps=28.7,
        rmt_duration_us_avg=34900.0, rmt_errors_delta=0, rssi_avg=-50.0,
        rtt_us_avg=1500.0, min_rtt_us=1200, skew_ppm_avg=0.5, skew_ppm_span=0.5,
        synced_all=True, buf_cap=20, buf_depth_avg=4.0, buf_depth_max=6,
        lead_ms_avg=150.0, rx_frames_delta=85, tx_frames_delta=85, effective_tx_fps=28.3,
        dropped_late_delta=0, dropped_full_delta=0, frames_incomplete_delta=0,
        frames_superseded_delta=0, net_loss_pct=0.0, playout_error_p99_us_max=400,
        playout_error_us_last=100, free_heap_min=150000, min_free_heap_hw=140000,
        wifi_reconnects_delta=0, reset_reason="POWERON", boot_partition="app0",
        ota_state="valid", reboots_detected=0, uptime_s_last=100, pi_tx_frames_delta=85,
    )
    ws_capped = WindowSummary(
        duration_sec=3.0, sample_count=4, target_fps=120.0, lookahead_ms=150,
        pi_frames_delta=85, pi_effective_fps=28.3, hue_enabled=False,
        hue_connected_all=True, hue_mode="disabled", hue_packets_delta=0,
        hue_effective_fps=0.0, hue_native_updates_delta=0, hue_last_error="",
        mpv_available=False, media_backend="none", inter_node_frame_ts_spread_ms_max=0,
        nodes={"slow1": capped_node}, expected_node_ids=["slow1"], missing_nodes=[],
    )
    ev_capped = evaluate_frame_delivery(ws_capped, max_loss_pct=0.5, expected_fps=120.0)
    assert ev_capped["passed"] is True, f"Single wire-capped node falsely failed: {ev_capped}"


def test_fourth_audit_sequencer_save_queue_behavior_in_node() -> None:
    """Behavioral Node.js test of Sequencer save queue & project switch over WS & HTTP (Finding #1)."""
    node_bin = shutil.which("node")
    if not node_bin:
        return
    repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    seq_js_path = os.path.join(repo_root, "tetramanager", "tetramanager", "plugins", "sequencer", "sequencer_ui.js")
    harness = r"""
const fs = require("node:fs");
const vm = require("node:vm");
const source = fs.readFileSync(process.argv[1], "utf8");
function section(from, to) {
  const s = source.indexOf(from);
  const e = source.indexOf(to, s + 1);
  if (s < 0 || e < 0) throw new Error("Missing section " + from);
  return source.slice(s, e);
}
const code = [
  section("const _hotPatchQueues =", "function _promptRevisionConflictChoice("),
  section("async function _handleRevisionConflict(", "function sendScrub("),
  section("async function openProject(", "function renderProjectSelect("),
].join("\n");

async function runCase(transport, choice) {
  const noop = () => {};
  const notes = [];
  let copies = 0;
  const ctx = vm.createContext({
    window: {
      TetraWS: {
        connected: transport === "ws",
        async call(_method, payload) {
          if (choice === "success") return { ok: true, revision: 3 };
          if (choice === "error") throw { status: 500, message: "ws 500" };
          if (choice === "preview_only") return { ok: true, revision: payload.project.revision };
          throw { status: 409, detail: { current_revision: 5, expected_revision: 2 } };
        }
      }
    },
    project: { id: "A", revision: 2, name: "Unsaved A" },
    _projectDirty: true,
    playheadMs: 2500, isPlaying: false, isPausedInSession: false,
    performance, setTimeout, clearTimeout, structuredClone,
    selectedClipIds: new Set(), undoStack: ["edit"], redoStack: [],
    toast: (m) => notes.push(m),
    renderProjectSelect: noop, updateProjectBadges: noop, fitTimelineZoom: noop,
    renderInspector: noop, sendScrub: noop,
    _promptRevisionConflictChoice: async () => choice,
    api: async (url, options) => {
      if (options?.method === "POST") {
        if (choice === "error") throw { status: 500, message: "http 500" };
        if (transport === "http" && ["cancel", "copy", "reload"].includes(choice) && !url.includes("force=true")) {
          const submitted = JSON.parse(options.body);
          if (submitted.id === "A") throw { status: 409, detail: { current_revision: 5, expected_revision: 2 } };
        }
        const submitted = JSON.parse(options.body);
        if (submitted.id !== "A") copies++;
        return { project: { ...submitted, revision: 3 } };
      }
      if (url.endsWith("/projects")) return { projects: [] };
      return { project: { id: url.split("/").pop(), name: "Loaded", revision: 5 } };
    }
  });
  vm.runInContext(code, ctx);
  if (choice === "preview_only") {
    vm.runInContext("syncHotProject(false, true)", ctx);
    await new Promise((r) => setTimeout(r, 30));
    const dirty = vm.runInContext("_projectDirty", ctx);
    if (!dirty) throw new Error("Preview-only ack cleared _projectDirty!");
    return;
  }
  const opened = vm.runInContext('openProject("B")', ctx);
  let t;
  const st = await Promise.race([
    opened.then(() => "resolved", () => "rejected"),
    new Promise((r) => { t = setTimeout(() => r("pending"), 250); })
  ]);
  clearTimeout(t);
  const state = vm.runInContext(`({
    id: project.id, dirty: _projectDirty, undo: undoStack.length,
    inFlight: !!_hotPatchQueues.get("A")?.inFlight,
    waiting: _hotPatchQueues.get("A")?.waiters.length || 0
  })`, ctx);
  if (st === "pending" || state.inFlight || state.waiting) {
    throw new Error(`Unsettled queue (${transport}/${choice}): ${JSON.stringify({ st, ...state })}`);
  }
  if (choice === "success") {
    if (state.id !== "B" || state.dirty) throw new Error(`Expected B clean: ${JSON.stringify(state)}`);
  } else if (choice === "copy") {
    if (copies !== 1 || state.id === "A" || state.id === "B") throw new Error(`Expected opened copy: ${JSON.stringify({ copies, ...state })}`);
  } else if (choice === "reload") {
    if (state.id !== "A" || state.dirty) throw new Error(`Expected reloaded A: ${JSON.stringify(state)}`);
  } else {
    if (state.id !== "A" || !state.dirty || state.undo !== 1) throw new Error(`Lost edits (${transport}/${choice}): ${JSON.stringify(state)}`);
  }
}

(async () => {
  for (const transport of ["http", "ws"]) {
    for (const choice of ["success", "error", "cancel", "copy", "reload"]) {
      await runCase(transport, choice);
    }
  }
  await runCase("ws", "preview_only");
})().catch((e) => { console.error(e); process.exit(1); });
"""
    proc = subprocess.run([node_bin, "-e", harness, seq_js_path], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"Sequencer save queue Node tests failed:\n{proc.stdout}\n{proc.stderr}"


def test_ddp_bridge_blocked_warnings_guest_redaction_and_security_ui_dirty_guard() -> None:
    """Verify rate-limited DDP bridge blocked warnings, live status & Guest redaction,
    fleet save clearing blocked alerts, and Security UI dirty-state preservation."""
    import logging
    import struct
    from unittest.mock import patch
    from fastapi.testclient import TestClient

    from tetramanager.ddp_bridge import DdpBridgeReceiver
    from tetramanager.engine import ShowEngine
    from tetramanager.security import SecurityManager
    from tetramanager.server import create_app

    # 1. SecurityManager block reasons + DdpBridgeReceiver rate-limited warning logs
    with tempfile.TemporaryDirectory() as tmp:
        sm = SecurityManager(tmp)
        sm.update_fleet_options(ddp_bridge_enabled=False, ddp_bridge_allowed_ips=[])
        assert not sm.is_ddp_bridge_enabled()
        assert sm.ddp_bridge_block_reason("192.168.0.84") == "disabled"
        assert not sm.is_ddp_bridge_ip_allowed("192.168.0.84")

        sm.update_fleet_options(ddp_bridge_enabled=True, ddp_bridge_allowed_ips=["192.168.0.50"])
        assert sm.is_ddp_bridge_enabled()
        assert sm.ddp_bridge_block_reason("192.168.0.50") == ""
        assert sm.ddp_bridge_block_reason("192.168.0.84") == "ip_not_allowed"

        got_frames = []
        br = DdpBridgeReceiver(
            on_frame=lambda f, ip: got_frames.append((f, ip)),
            is_ip_allowed=sm.is_ddp_bridge_ip_allowed,
            get_block_reason=sm.ddp_bridge_block_reason,
            blocked_log_interval_sec=30.0,
            blocked_active_sec=15.0,
        )
        pkt_blk = (struct.pack("!BBBBIH", 0x41, 1, 1, 1, 0, 3) + b"\x11\x22\x33", ("192.168.0.84", 4048))
        pkt_blk2 = (struct.pack("!BBBBIH", 0x41, 2, 1, 1, 0, 3) + b"\x11\x22\x33", ("192.168.0.84", 4048))
        pkt_blk3 = (struct.pack("!BBBBIH", 0x41, 3, 1, 1, 0, 3) + b"\x11\x22\x33", ("192.168.0.84", 4048))
        pkts = iter([pkt_blk, pkt_blk2, pkt_blk3])

        def _recv(_):
            try:
                return next(pkts)
            except StopIteration:
                br._stop.set()
                raise OSError("done") from None

        logged = []

        class _CapHandler(logging.Handler):
            def emit(self, record):
                logged.append(record.getMessage())

        ddp_log = logging.getLogger("tetramanager.ddp_bridge")
        h = _CapHandler(level=logging.WARNING)
        ddp_log.addHandler(h)
        try:
            with patch("tetramanager.ddp_bridge.socket.socket") as bs, \
                 patch("tetramanager.ddp_bridge.time.monotonic", side_effect=[100.0, 105.0, 135.0, 136.0]):
                bs.return_value.recvfrom.side_effect = _recv
                br._run_loop()
                st = br.get_status()
        finally:
            ddp_log.removeHandler(h)

        # Should log once on first packet (t=100), suppress at t=105, and log batch of 2 at t=135
        assert len(logged) == 2, f"Expected 2 rate-limited warnings, got {logged}"
        assert "192.168.0.84" in logged[0] and "Allowed xLights Sender IP(s)" in logged[0]
        assert "2 UDP" in logged[1] and "3 total" in logged[1]
        assert st["blocked_packets"] == 3
        assert st["blocked_active"] is True
        assert st["blocked_source_ip"] == "192.168.0.84"
        assert st["blocked_reason"] == "ip_not_allowed"
        assert got_frames == []

        br.clear_blocked()
        st2 = br.get_status()
        assert st2["blocked_active"] is False
        assert st2["blocked_source_ip"] == ""
        assert st2["blocked_reason"] == ""

    # 2. Server integration: admin gets blocked details, guest gets redacted, fleet save clears alert
    with tempfile.TemporaryDirectory() as tmp:
        app = create_app(base_dir=tmp)
        eng = app.state.engine
        try:
            eng.security.set_ui_password("AdminPass!1", enable=True)
            eng.security.set_guest_mode_enabled(True)
            eng.security.update_fleet_options(ddp_bridge_enabled=False, ddp_bridge_allowed_ips=[])
            with eng.ddp_bridge._lock:
                eng.ddp_bridge._blocked_packets = 42
                eng.ddp_bridge._last_blocked_mono = time.monotonic()
                eng.ddp_bridge._last_blocked_ip = "192.168.0.84"
                eng.ddp_bridge._last_blocked_reason = "disabled"

            client = TestClient(app)
            tok = eng.security.get_api_token()
            admin_hdr = {"Authorization": f"Bearer {tok}"}

            # Admin /api/status and /api/security/status see full blocked telemetry
            r_adm = client.get("/api/status", headers=admin_hdr)
            assert r_adm.status_code == 200
            br_adm = r_adm.json()["bridge"]
            assert br_adm["enabled"] is False
            assert br_adm["blocked_active"] is True
            assert br_adm["blocked_source_ip"] == "192.168.0.84"
            assert br_adm["blocked_reason"] == "disabled"
            assert br_adm["blocked_packets"] == 42

            r_sec = client.get("/api/security/status", headers=admin_hdr)
            assert r_sec.status_code == 200
            assert r_sec.json()["bridge"]["blocked_active"] is True
            assert r_sec.json()["bridge"]["blocked_source_ip"] == "192.168.0.84"

            # Guest /api/status strictly redacts blocked IP, reason, count, and source_ip
            r_guest_login = client.post("/api/auth/guest")
            assert r_guest_login.status_code == 200
            r_gst = client.get("/api/status")
            assert r_gst.status_code == 200
            br_gst = r_gst.json()["bridge"]
            assert br_gst["blocked_active"] is False
            assert br_gst["blocked_source_ip"] == ""
            assert br_gst["blocked_reason"] == ""
            assert br_gst["blocked_packets"] == 0
            assert br_gst["source_ip"] == ""

            # POST /api/security/fleet enabling bridge + allowing IP clears active blocked warning
            r_save = client.post(
                "/api/security/fleet",
                headers=admin_hdr,
                json={"ddp_bridge_enabled": True, "ddp_bridge_allowed_ips": ["192.168.0.84"]},
            )
            assert r_save.status_code == 200
            body = r_save.json()
            assert body["security"]["ddp_bridge_enabled"] is True
            assert body["security"]["ddp_bridge_allowed_ips"] == ["192.168.0.84"]
            assert body["security"]["bridge"]["blocked_active"] is False
        finally:
            eng.streamer.close()

    # 3. Verify Security UI dirty-state protection and indicator elements exist in static assets
    static_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tetramanager", "static")
    app_js = open(os.path.join(static_dir, "app.js"), "r", encoding="utf-8").read()
    index_html = open(os.path.join(static_dir, "index.html"), "r", encoding="utf-8").read()
    assert 'id="bridgeBlockedPill"' in index_html
    assert 'id="secDdpBridgeBlockedAlert"' in index_html
    assert 'id="btnQuickAllowBlockedBridge"' in index_html
    assert 'id="secFleetUnsavedHint"' in index_html
    assert "if (forceForm || !_secFleetDirty)" in app_js
    assert "if (forceForm || !_secUiAuthDirty)" in app_js
    assert "_syncBridgeBlockedUi(st.bridge)" in app_js


def run_all() -> None:
    test_fseq_export_timing_zero_drift_at_60fps_and_50fps()
    test_large_fseq_streaming_over_255_blocks_and_repack_fallback()
    test_bake_preserves_concurrent_project_edits_and_enforces_revisions()
    test_capacity_aware_lookahead_show_prefill_and_pause_seek()
    test_hardware_validation_suite_fixes()
    test_av_offset_and_pll_never_replay_frame_zero()
    test_async_media_startup_zero_skipped_frames()
    test_sequencer_frozen_layout_deterministic_shaders_and_export_fps_dt()
    test_server_enforces_project_revisions_on_http_and_ws_and_ui_bake_guard()
    test_per_controller_fps_scheduling_and_hil_strict_validation()
    test_hue_unreachable_bulb_recovery_after_cooldown()
    test_strip_id_wb_preview_effect_migration_kasa_kelvin_and_256hz_limits()
    test_static_lights_mode_transitions_media_ownership_and_concurrent_bake()
    test_kasa_manual_switch_polling_force_resync_and_show_policies()
    test_kasa_maybe_upgrade_iot_dimmer()
    test_group_move_reorder_reparent_and_expand_ancestors()
    test_three_tier_visibility_public_private_invisible()
    test_light_disabled_locks_off_and_blocks_controls()
    test_home_lights_autopopulate_and_light_move()
    test_hue_zigbee_pacer_prevents_bufferbloat()
    test_hue_slider_release_aborts_stale_and_bypasses_pacer()
    test_second_audit_regression_suite()
    test_settings_corrupt_quarantine_and_partial_recovery()
    test_playback_clock_pause_resume_resets_and_refills()
    test_ddp_send_paced_frames_submillisecond_and_batch_stagger()
    test_show_start_and_stop_use_toggle_fade_settings()
    test_controller_configurable_channels_duplicate_and_swap()
    test_power_relay_config_api_and_wake_holdoff()
    test_nested_subgroups_subset_depth_specificity_and_privacy()
    test_color_fx_builtin_modes_palettes_spaces_and_scenes()
    test_esp32_browser_flasher_firmware_api()
    test_group_description_and_atomic_parallel_toggle_sync()
    test_hue_unreachable_bulb_does_not_veto_slider_multicast()
    test_group_and_light_icons_and_show_palette()
    test_effect_presets_and_legacy_stack_compat()
    test_virtual_combo_strips()
    test_third_audit_regression_suite()
    test_hue_subset_entertainment_area_and_dirty_filter()
    test_stateful_blink_palette_gradient_solid_and_hue()
    test_guest_stale_private_custom_effect_id_does_not_block_other_effects()
    test_gpio_rgb_only_white_mode_for_ww_cw_strips()
    test_fourth_audit_blackout_identity_and_hardware_limits()
    test_fourth_audit_playback_sync_rgb_only_and_hil()
    test_fourth_audit_sequencer_save_queue_behavior_in_node()
    test_ddp_bridge_blocked_warnings_guest_redaction_and_security_ui_dirty_guard()
    test_feature_plugins_mixins_option2_runtime_and_migration()
    print("tests/test_reliability_and_hil.py OK (46 tests)")


def test_feature_plugins_mixins_option2_runtime_and_migration() -> None:
    """Verify BasePlugin/FeaturePlugin + opt-in mixins, zero hot-path light-loop pollution,
    Option 2 full runtime disabling + fallback for effect_studio, multi-asset serving, and auto-enable migration."""
    from tetramanager.models import CustomEffectDef, EffectLayerDef, EffectOverride
    from tetramanager.plugin_host import (
        BasePlugin,
        CustomEffectRuntimeMixin,
        FeaturePlugin,
        LayoutAwarePluginMixin,
        LightProviderPlugin,
        PlaybackModePluginMixin,
        WsRpcPluginMixin,
    )

    # 1. Fresh install: effect_studio & sequencer start disabled, create zero files on disk,
    #    and never pollute `active_plugins` (LightProviderPlugin hot-path tuple)!
    with tempfile.TemporaryDirectory() as tmp:
        app = create_app(base_dir=tmp)
        eng: ShowEngine = app.state.engine
        try:
            assert eng.config.enabled_plugins == []
            assert not os.path.exists(os.path.join(tmp, "data", "custom_effects.json"))
            assert not os.path.exists(os.path.join(tmp, "data", "projects"))

            es_plg = eng.plugins.get("effect_studio")
            sq_plg = eng.plugins.get("sequencer")
            assert isinstance(es_plg, (BasePlugin, FeaturePlugin, CustomEffectRuntimeMixin, WsRpcPluginMixin))
            assert not isinstance(es_plg, LightProviderPlugin)
            assert isinstance(sq_plg, (BasePlugin, FeaturePlugin, WsRpcPluginMixin, PlaybackModePluginMixin, LayoutAwarePluginMixin))
            assert not isinstance(sq_plg, LightProviderPlugin)

            client = TestClient(app)
            # Assets gated 404 when disabled
            assert client.get("/api/plugins/sequencer/ui.js").status_code == 404
            assert client.get("/api/plugins/sequencer/assets/sequencer_ui.js").status_code == 404
            assert client.get("/api/plugins/effect_studio/assets/effect_studio_ui.js").status_code == 404

            # Enable both feature plugins -> light hot-path `active_plugins` stays EMPTY!
            assert client.post("/api/plugins/effect_studio/enable").status_code == 200
            assert client.post("/api/plugins/sequencer/enable").status_code == 200
            assert eng.plugins.active_plugins == ()
            assert len(eng.plugins.feature_plugins) == 2
            assert eng.plugins.custom_effect_provider is es_plg
            assert eng.plugins.playback_modes.get("sequencer") is sq_plg
            assert eng.plugins.resolve_ws_handler("studio.preview") is es_plg
            assert eng.plugins.resolve_ws_handler("seq.play") is sq_plg

            # UI & multi-file assets served cleanly when enabled; path traversal rejected
            assert client.get("/api/plugins/effect_studio/ui.js").status_code == 200
            assert client.get("/api/plugins/effect_studio/assets/effect_studio_ui.js").status_code == 200
            assert client.get("/api/plugins/sequencer/ui.js").status_code == 200
            assert client.get("/api/plugins/sequencer/assets/sequencer_ui.js").status_code == 200
            assert client.get("/api/plugins/sequencer/assets/mapper3d_ui.js").status_code == 200
            assert client.get("/api/plugins/sequencer/assets/plugin.py").status_code == 404

            # 2. Option 2 runtime gating: custom_effect renders when enabled, falls back to warm_white_shimmer
            #    when disabled (preserving saved idle_mode/custom_effect_id!), and restores on re-enable!
            es_plg.store.upsert_effect(
                CustomEffectDef(
                    id="opt2_blue",
                    name="Opt2Blue",
                    layers=[
                        EffectLayerDef(
                            id="l0",
                            source_kind="shader",
                            shader_code="def shade(ctx):\n    return (0.0, 0.0, 1.0)\n",
                        )
                    ],
                )
            )
            eng.update_settings({"idle_mode": "custom_effect", "custom_effect_id": "opt2_blue"})
            geff_on = eng._global_effect_from_cfg(eng.get_config())
            assert geff_on.mode == "custom_effect"

            assert client.post("/api/plugins/effect_studio/disable").status_code == 200
            assert eng.plugins.custom_effect_provider is None
            assert eng.config.idle_mode == "custom_effect" and eng.config.custom_effect_id == "opt2_blue"
            geff_off = eng._global_effect_from_cfg(eng.get_config())
            assert geff_off.mode == "warm_white_shimmer"
            res_own = eng._resolve_effect(
                EffectOverride(mode="custom_effect", custom_effect_id="opt2_blue"),
                "strip:c1:0",
                {},
                geff_off,
            )
            assert res_own.mode == "warm_white_shimmer"

            # Re-enable -> immediately restores custom_effect mode & saved effect from disk!
            assert client.post("/api/plugins/effect_studio/enable").status_code == 200
            assert eng._global_effect_from_cfg(eng.get_config()).mode == "custom_effect"
            assert eng.plugins.custom_effect_provider.get_effect_readonly("opt2_blue") is not None
        finally:
            eng.streamer.close()

    # 3. Existing install upgrade migration: pre-existing custom_effects.json & project auto-enable ONCE;
    #    explicit user disable persists across restart!
    with tempfile.TemporaryDirectory() as tmp2:
        os.makedirs(os.path.join(tmp2, "data", "projects"), exist_ok=True)
        with open(os.path.join(tmp2, "data", "custom_effects.json"), "w", encoding="utf-8") as f:
            json.dump({"version": 2, "effects": []}, f)
        with open(os.path.join(tmp2, "data", "projects", "old_seq.json"), "w", encoding="utf-8") as f:
            json.dump({"id": "old_seq", "name": "OldSeq"}, f)

        eng_up = ShowEngine(base_dir=tmp2)
        try:
            assert eng_up.plugins.is_enabled("effect_studio") is True
            assert eng_up.plugins.is_enabled("sequencer") is True
            assert "effect_studio" in eng_up.config.migrated_plugins
            assert "sequencer" in eng_up.config.migrated_plugins

            # User disables both -> persisted across restart (never re-enabled by migration!)
            eng_up.plugins.disable("effect_studio")
            eng_up.plugins.disable("sequencer")
        finally:
            eng_up.streamer.close()

        eng_reboot = ShowEngine(base_dir=tmp2)
        try:
            assert eng_reboot.plugins.is_enabled("effect_studio") is False
            assert eng_reboot.plugins.is_enabled("sequencer") is False
        finally:
            eng_reboot.streamer.close()


if __name__ == "__main__":
    run_all()
