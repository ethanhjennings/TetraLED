"""Regression tests for FSEQ timing accuracy, streaming exports, concurrent bake safety,
capacity-aware lookahead, show startup prefill, pause-seeking, and hardware validation checks."""

from __future__ import annotations

import os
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
from tetramanager.sequencer_engine import (
    ProjectRevisionConflictError,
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
        info60 = eng.sequencer.bake_project_to_fseq(proj, cfg, output_filename="drift_60.fseq", target_fps=60)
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
        info50 = eng.sequencer.bake_project_to_fseq(proj, cfg, output_filename="drift_50.fseq", target_fps=50)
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
        orig_bake = eng.sequencer.bake_project_to_fseq
        edit_saved = threading.Event()

        def _slow_bake(proj, cfg, *args, **kwargs):
            # Simulate user adding & saving a new clip while the export thread is running
            latest = eng.sequencer.load_project("conc_proj")
            latest.clips.append(
                TimelineClip(id="clip_added_during_bake", track_id="t1", layer=0, start_ms=500.0, end_ms=900.0, effect_type="rainbow")
            )
            eng.sequencer.save_project(latest, cfg=cfg)
            edit_saved.set()
            return orig_bake(proj, cfg, *args, **kwargs)

        eng.sequencer.bake_project_to_fseq = _slow_bake  # type: ignore[assignment]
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
            eng.sequencer.bake_project_to_fseq = orig_bake  # type: ignore[assignment]

        # Reload persisted project -> BOTH `linked_show_id` AND `clip_added_during_bake` MUST be present!
        reloaded = eng.sequencer.load_project("conc_proj")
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
            eng.sequencer.save_project(reloaded, expected_revision=1)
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
        eng.update_settings({"lookahead_ms": 250, "av_offset_ms": 0})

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
            # Wait up to 1.5s for 200ms show + 250ms prefill to finish cleanly
            deadline = time.monotonic() + 1.5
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


def run_all() -> None:
    test_fseq_export_timing_zero_drift_at_60fps_and_50fps()
    test_large_fseq_streaming_over_255_blocks_and_repack_fallback()
    test_bake_preserves_concurrent_project_edits_and_enforces_revisions()
    test_capacity_aware_lookahead_show_prefill_and_pause_seek()
    test_hardware_validation_suite_fixes()
    print("tests/test_reliability_and_hil.py OK (5 tests)")


if __name__ == "__main__":
    run_all()
