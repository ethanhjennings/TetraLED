"""Unit & integration tests for AI job queue, rate limiter, media player, discovery crypto, and engine sync."""

from __future__ import annotations

import hashlib
import tempfile
import time

from tetramanager.ai_jobs import AiJobQueue, GuestAiRateLimiter, sanitize_job_id
from tetramanager.controller_mgr import NODE_OFFLINE_SEC, ControllerManager
from tetramanager.engine import IncandescentFader, ShowEngine
from tetramanager.media_player import MpvMediaPlayer, detect_media_type
from tetramanager.models import (
    ControllerConfig,
    ControllerTelemetry,
    HueChannelConfig,
    HueConfig,
    LightGroup,
    StripConfig,
    StripZone,
)
from tetramanager.security import (
    SecurityManager,
    build_ota_upload,
    decrypt_discovery_envelope,
    decrypt_http_json_envelope,
    encrypt_discovery_envelope,
    encrypt_http_json_envelope,
    sign_pi_hello,
    verify_node_hello,
)


def test_ai_job_queue_security_lifecycle_and_pruning():
    """Verify job ID sanitization blocks traversal, CRUD lifecycle persists, and pruning caps disk usage."""
    for bad_id in ("", "../etc/passwd", "job_../evil", "job_123", "job_GGGGGGGG", "job_01234567\x00"):
        try:
            sanitize_job_id(bad_id)
            assert False, f"Invalid job_id must be rejected: {bad_id!r}"
        except ValueError:
            pass
    assert sanitize_job_id("  job_abcdef0123  ") == "job_abcdef0123"

    with tempfile.TemporaryDirectory() as tmp:
        q = AiJobQueue(tmp)
        job = q.create_job(
            kind="studio_effect",
            prompt="Neon plasma waves",
            context={"fps": 60},
            target_ref={"effect_id": "fx1"},
            mode="studio_effect",
            model_tier="invalid_tier_defaults_to_flash",
        )
        assert job["status"] == "pending" and job["model_tier"] == "flash"
        assert job["trigger_text"] == f"Fulfill TetraLED AI job {job['id']}"

        fetched = q.get_job(job["id"])
        assert fetched["prompt"] == "Neon plasma waves"

        disp = q.mark_dispatched(job["id"], "Sent to relay", conversation_id="conv-123")
        assert disp["status"] == "dispatched" and disp["conversation_id"] == "conv-123"

        comp = q.complete_job(job["id"], {"name": "Neon Plasma"}, provider="antigravity_relay")
        assert comp["status"] == "completed" and comp["result"]["provider"] == "antigravity_relay"

        job2 = q.create_job(kind="sequencer_clip", prompt="Fail test", context={}, target_ref={})
        failed = q.fail_job(job2["id"], "Timeout")
        assert failed["status"] == "failed" and failed["error"] == "Timeout"

        job3 = q.create_job(kind="sequencer_clip", prompt="Cancel test", context={}, target_ref={})
        cancelled = q.cancel_job(job3["id"])
        assert cancelled["status"] == "cancelled"

        assert len(q.list_jobs(status="completed")) == 1
        assert len(q.list_jobs(status="failed")) == 1
        assert len(q.list_jobs(status="cancelled")) == 1
        assert len(q.list_jobs()) == 3

        # Missing job raises KeyError
        try:
            q.get_job("job_00000000")
            assert False, "Missing job must raise KeyError"
        except KeyError:
            pass

        # Retention pruning enforces MAX_JOBS_RETAINED
        q.MAX_JOBS_RETAINED = 5
        for i in range(8):
            q.create_job(kind="studio_effect", prompt=f"Job {i}", context={}, target_ref={})
        assert len(q.list_jobs(limit=50)) <= 5


def test_guest_ai_rate_limiter_enforces_minute_and_hour_caps():
    """Verify GuestAiRateLimiter isolates clients and enforces per-minute and per-hour limits."""
    lim = GuestAiRateLimiter()
    assert lim.check_and_record("guest-a", per_min=2, per_hour=3) == (True, 0)
    assert lim.check_and_record("guest-a", per_min=2, per_hour=3) == (True, 0)
    allowed, retry = lim.check_and_record("guest-a", per_min=2, per_hour=3)
    assert allowed is False and retry >= 1
    # Separate client key is unaffected
    assert lim.check_and_record("guest-b", per_min=2, per_hour=3) == (True, 0)


def test_media_player_detection_and_state_clamping():
    """Verify detect_media_type and MpvMediaPlayer configuration invariants without launching binaries."""
    assert detect_media_type(None) == "none"
    assert detect_media_type("") == "none"
    for vid in ("show.mp4", "CLIP.MKV", "movie.mov", "vid.webm", "old.avi", "hi.m4v"):
        assert detect_media_type(vid) == "video", vid
    for aud in ("song.mp3", "track.wav", "clip.ogg", "lossless.flac", "a.m4a", "b.aac", "c.opus", "unknown.xyz"):
        assert detect_media_type(aud) == "audio", aud

    mp = MpvMediaPlayer(video_output="auto", black_screen=False, audio_delay_ms=9999)
    assert mp._audio_delay_ms == 2000
    mp2 = MpvMediaPlayer(video_output="auto", black_screen=False, audio_delay_ms=-9999)
    assert mp2._audio_delay_ms == -2000
    assert mp.is_running() is False
    assert mp.get_position_sec() is None


def test_security_envelopes_ota_and_controller_telemetry():
    """Verify encrypted HTTP/discovery envelopes, OTA upload encryption/SHA-256, and telemetry offline timeout."""
    with tempfile.TemporaryDirectory() as tmp:
        sec = SecurityManager(base_dir=tmp)
        sec.set_fleet_password("NodeCrypto!2026")
        mac = "11:22:33:44:55:66"
        bundle = sec.get_node_bundle(mac)
        assert bundle is not None

        # 1. HTTP JSON AES-GCM envelope round-trip + wrong-path AAD rejection
        env_str = encrypt_http_json_envelope(bundle, "POST", "/api/config", "deadbeef", '{"ok":true}')
        assert decrypt_http_json_envelope(bundle, "POST", "/api/config", "deadbeef", env_str) == '{"ok":true}'
        try:
            decrypt_http_json_envelope(bundle, "POST", "/api/other", "deadbeef", env_str)
            assert False, "Wrong AAD path must fail decryption"
        except Exception:
            pass

        # 2. Encrypted discovery envelope round-trip + MAC AAD binding
        disc_env = encrypt_discovery_envelope(bundle, "pi_hello", mac, {"type": "pi_hello", "ts": 123})
        assert disc_env["type"] == "enc_pi_hello"
        assert decrypt_discovery_envelope(bundle, "pi_hello", mac, disc_env) == {"type": "pi_hello", "ts": 123}
        try:
            decrypt_discovery_envelope(bundle, "pi_hello", "aa:bb:cc:dd:ee:ff", disc_env)
            assert False, "Wrong MAC AAD must fail discovery decryption"
        except Exception:
            pass

        # 3. Signed pi_hello / verify_node_hello
        sig = sign_pi_hello(bundle, mac, 4050, "99", 1000)
        assert len(sig) == 32
        assert not verify_node_hello(bundle, mac, "192.168.0.10", 5000, "auth", bundle.key_fp, "0" * 32)

        # 4. Encrypted vs authenticated OTA upload headers & payload integrity
        fw = b"ESP32_FIRMWARE_BINARY_IMAGE_" * 128
        hdr_enc, body_enc = build_ota_upload(bundle, "00112233", fw, encrypt=True)
        assert body_enc != fw
        assert hdr_enc["X-Tetra-OTA-SHA256"] == hashlib.sha256(fw).hexdigest()
        assert hdr_enc["X-Tetra-OTA-Enc"] == "aes256-ctr"
        assert "X-Tetra-OTA-IV" in hdr_enc and "X-Tetra-OTA-CT-SHA256" in hdr_enc and "X-Tetra-Auth" in hdr_enc

        hdr_auth, body_auth = build_ota_upload(bundle, "00112233", fw, encrypt=False)
        assert body_auth == fw
        assert hdr_auth["X-Tetra-OTA-SHA256"] == hashlib.sha256(fw).hexdigest()
        assert "X-Tetra-OTA-Enc" not in hdr_auth and "X-Tetra-Auth" in hdr_auth

        # 5. ControllerManager telemetry online/offline timeout logic
        mgr = ControllerManager(get_controllers=lambda: [], on_discovered=lambda c: None, epoch_id=1, security=sec)
        now = time.time()
        mgr._telemetry["112233445566"] = ControllerTelemetry(id="112233445566", ip="192.168.0.20", last_seen=now)
        mgr._telemetry["aabbccddeeff"] = ControllerTelemetry(
            id="aabbccddeeff", ip="192.168.0.21", last_seen=now - (NODE_OFFLINE_SEC + 5.0)
        )
        tmap = mgr.get_telemetry_map()
        assert tmap["112233445566"].online is True
        assert tmap["aabbccddeeff"].online is False


def test_fader_reversal_continuity_and_mixed_scene_hue_sync():
    """Verify zero-jump mid-fade curve reversal and directional Hue+LED holdoff inside activate_scene."""
    # 1. IncandescentFader mid-fade reversal between OPTICAL_GAMMA_ON (1.50) and OPTICAL_GAMMA (2.20)
    fader = IncandescentFader()
    assert fader.step_power("k", False, 0.01, now_mono=0.0) == 0.0
    # Ramp halfway ON (two 100ms steps = 200ms of 400ms; single step clamps dt <= 150ms)
    fader.step_power("k", True, 0.10, on_sec=0.40, off_sec=0.55, now_mono=0.10)
    g_up = fader.step_power("k", True, 0.10, on_sec=0.40, off_sec=0.55, now_mono=0.20)
    assert 0.30 < g_up < 0.42  # 0.5 ** 1.50 == ~0.3536
    # Immediately reverse to OFF with dt=0.0001 -> optical brightness MUST remain continuous (no jump!)
    g_rev = fader.step_power("k", False, 0.0001, on_sec=0.40, off_sec=0.55, now_mono=0.2001)
    assert abs(g_rev - g_up) < 0.01, f"Optical brightness jumped on reversal: {g_up} -> {g_rev}"
    # Immediately reverse back to ON -> still continuous!
    g_rev2 = fader.step_power("k", True, 0.0001, on_sec=0.40, off_sec=0.55, now_mono=0.2002)
    assert abs(g_rev2 - g_rev) < 0.01, f"Optical brightness jumped on second reversal: {g_rev} -> {g_rev2}"

    # 2. Mixed Scene activation: LED0 turning ON + Hue0 turning ON, LED1 turning OFF + Hue1 turning OFF, LED2 unchanged!
    with tempfile.TemporaryDirectory() as tmp:
        eng = ShowEngine(base_dir=tmp)
        eng.enable_plugin("hue")
        hue_plug = eng.plugins.get("hue")
        assert hue_plug is not None

        eng.upsert_controller(ControllerConfig(
            id="sc_node",
            name="SceneNode",
            ip="192.168.0.77",
            enabled=True,
            strips=[
                StripConfig(pin=16, count=10, strip_type="ws281x", start_channel=0, power=True),
                StripConfig(pin=17, count=10, strip_type="ws281x", start_channel=30, power=False),
                StripConfig(
                    pin=18,
                    count=10,
                    strip_type="ws281x",
                    start_channel=60,
                    power=True,
                    zones=[StripZone(name="Steady", start_led=0, stop_led=10, power=True)],
                ),
            ],
        ))
        hue_plug.update_config(HueConfig(
            enabled=True,
            bridge_ip="192.168.0.245",
            username="u",
            client_key="0" * 32,
            area_id="a1",
            channels=[
                HueChannelConfig(channel_id=0, name="HueA", light_id="la", power=True),
                HueChannelConfig(channel_id=1, name="HueB", light_id="lb", power=False),
            ],
        ).model_dump())
        eng.update_settings({"hue_turn_on_lead_ms": 100})

        # Capture Scene "Mixed" (strip0=ON, strip1=OFF, zone2=ON, hue0=ON, hue1=OFF)
        sc = eng.capture_scene("Mixed")

        # Flip strip0->OFF, strip1->ON, hue0->OFF, hue1->ON (zone2 stays ON)
        eng.update_strip_state("sc_node", 0, power=False)
        eng.update_strip_state("sc_node", 1, power=True)
        hue_plug.update_channel(0, power=False)
        hue_plug.update_channel(1, power=True)

        # Sync fader to current flipped state so holdoffs can be cleanly inspected
        eng._fader.sync_power("pwr:strip:sc_node:0", False)
        eng._fader.sync_power("pwr:strip:sc_node:1", True)
        eng._fader.sync_power("pwr:zone:sc_node:2:0", True)

        t_before = time.monotonic()
        eng.activate_scene(sc.id)
        with eng._fader._lock:
            h_on = eng._fader._power_hold.get("pwr:strip:sc_node:0")
            h_off = eng._fader._power_hold.get("pwr:strip:sc_node:1")
            h_same = eng._fader._power_hold.get("pwr:zone:sc_node:2:0")

        assert h_on is not None and h_on[0] is True and (h_on[1] - t_before) >= 0.085  # ~100ms ON holdoff
        assert h_off is not None and h_off[0] is False and 0.050 <= (h_off[1] - t_before) <= 0.090  # ~65ms OFF holdoff
        assert h_same is None  # unchanged zone gets ZERO holdoff!

        eng.streamer.close()


def run_all() -> None:
    test_ai_job_queue_security_lifecycle_and_pruning()
    test_guest_ai_rate_limiter_enforces_minute_and_hour_caps()
    test_media_player_detection_and_state_clamping()
    test_security_envelopes_ota_and_controller_telemetry()
    test_fader_reversal_continuity_and_mixed_scene_hue_sync()
    print("tests/test_jobs_media_and_sync.py OK (5 tests)")


if __name__ == "__main__":
    run_all()
