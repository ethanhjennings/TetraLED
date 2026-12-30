"""Unit & integration tests for AI job queue, rate limiter, media player, discovery crypto, and engine sync."""

from __future__ import annotations

import hashlib
import tempfile
import time

from tetramanager.plugins.effect_studio.ai_jobs import AiJobQueue, GuestAiRateLimiter, sanitize_job_id
from tetramanager.controller_mgr import NODE_OFFLINE_SEC, ControllerManager
from tetramanager.engine import IncandescentFader, ShowEngine
from tetramanager.media_player import MpvMediaPlayer, _X11CursorHider, detect_media_type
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


def test_x11_cursor_hider_wrapper_climb_refresh_and_xfixes_dedup():
    """Verify _X11CursorHider climbs to the outer WM wrapper, deduplicates XFixesHideCursor, and alternates blank cursors."""
    import ctypes

    ROOT = 0x232
    WRAPPER = 0x400009
    INNER = 0x400008
    FRAME = 0x40000A
    CHILD = 0x40000B

    tree = {
        ROOT: (0, [WRAPPER]),
        WRAPPER: (ROOT, [INNER]),
        INNER: (WRAPPER, [FRAME]),
        FRAME: (INNER, [CHILD]),
        CHILD: (FRAME, []),
    }
    defined = []
    hidden = []
    freed_cursors = []
    flushed = []
    closed = []
    bufs = []

    class FakeX11:
        def XQueryTree(self, _dpy, w, r_ptr, p_ptr, ch_ptr, nc_ptr):
            if w not in tree:
                return 0
            parent, children = tree[w]
            r_ptr._obj.value = ROOT
            p_ptr._obj.value = parent
            nc_ptr._obj.value = len(children)
            if children:
                arr = (ctypes.c_ulong * len(children))(*children)
                bufs.append(arr)
                ch_ptr._obj.contents = ctypes.c_ulong.from_buffer(arr)
            return 1

        def XFree(self, _ptr):
            pass

        def XDefineCursor(self, _dpy, w, c):
            defined.append((w, c))

        def XFlush(self, _dpy):
            flushed.append(1)

        def XFreeCursor(self, _dpy, c):
            freed_cursors.append(c)

        def XCloseDisplay(self, _dpy):
            closed.append(1)

    class FakeXFixes:
        def XFixesHideCursor(self, _dpy, w):
            hidden.append(w)

    h = _X11CursorHider.__new__(_X11CursorHider)
    h._x11 = FakeX11()
    h._xfixes = FakeXFixes()
    h._dpy = 1
    h._blank_cursor = 101
    h._blank_cursors = (101, 102)
    h._cursor_idx = 0
    h._xfixes_hidden = set()
    h._err_cb = None

    # 1. Passing INNER climbs to WRAPPER (never mutates ROOT) and covers all descendants
    h.hide_tree(INNER, force_refresh=False)
    assert {w for w, _ in defined} == {WRAPPER, INNER, FRAME, CHILD}
    assert ROOT not in {w for w, _ in defined}
    assert {c for _, c in defined} == {101}
    assert set(hidden) == {WRAPPER, INNER, FRAME, CHILD}
    assert len(flushed) == 1

    # 2. Second call with force_refresh=True alternates to 102 without duplicating XFixesHideCursor
    defined.clear()
    hidden.clear()
    h.hide_tree(INNER, force_refresh=True)
    assert {c for _, c in defined} == {102}
    assert hidden == []

    # 3. Third call with force_refresh=False stays on 102; removing CHILD prunes it
    del tree[CHILD]
    tree[FRAME] = (INNER, [])
    defined.clear()
    h.hide_tree(INNER, force_refresh=False)
    assert {w for w, _ in defined} == {WRAPPER, INNER, FRAME}
    assert {c for _, c in defined} == {102}
    assert CHILD not in h._xfixes_hidden

    # 4. Recreated CHILD gets XFixesHideCursor again and force_refresh=True flips back to 101
    tree[CHILD] = (FRAME, [])
    tree[FRAME] = (INNER, [CHILD])
    defined.clear()
    hidden.clear()
    h.hide_tree(INNER, force_refresh=True)
    assert {c for _, c in defined} == {101}
    assert hidden == [CHILD]

    # 5. close() frees both cursors and closes display once
    h.close()
    assert freed_cursors == [101, 102]
    assert closed == [1]
    assert h._dpy is None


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
    # 1. IncandescentFader mid-fade reversal between OPTICAL_GAMMA_ON (2.05) and OPTICAL_GAMMA (2.20)
    fader = IncandescentFader()
    assert fader.step_power("k", False, 0.01, now_mono=0.0) == 0.0
    # Ramp halfway ON (two 100ms steps = 200ms of 400ms; single step clamps dt <= 150ms)
    fader.step_power("k", True, 0.10, on_sec=0.40, off_sec=0.55, now_mono=0.10)
    g_up = fader.step_power("k", True, 0.10, on_sec=0.40, off_sec=0.55, now_mono=0.20)
    assert 0.20 < g_up < 0.28  # 0.5 ** 2.05 == ~0.2415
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
        eng.update_settings({"hue_turn_on_lead_ms": 90})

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

        # Fixed-offset Hue head-start: ON gets 90ms, OFF gets round(90*0.85)=76ms, unchanged gets ZERO
        assert h_on is not None and h_on[0] is True and 0.06 <= (h_on[1] - t_before) <= 0.14
        assert h_off is not None and h_off[0] is False and 0.05 <= (h_off[1] - t_before) <= 0.12
        assert h_same is None

        # Setting hue_turn_on_lead_ms <= 0 disables LED holdoff completely (0 ms)
        eng.update_settings({"hue_turn_on_lead_ms": 0})
        assert hue_plug.get_power_sync_holdoff_ms(True) == 0
        assert hue_plug.get_power_sync_holdoff_ms(False) == 0

        eng.streamer.close()


def test_hue_multicast_and_offline_bulb_stall_prevention():
    """Verify Strategy 1B/1C multicast planning and 60s offline 207 bulb retry throttling."""
    from tetramanager.plugins.hue.streamer import HueEntertainmentStreamer, plan_hue_grouped_sync

    # 1. Strategy 1B preserves single-frame Home/Room multicast even when offline bulbs lack last_lit_by_lid
    t_ent = {"on": True, "brightness": 74.0, "mirek": 454}
    t_ext = {"on": True, "brightness": 85.0, "mirek": 454}
    all_t = {"l1": t_ent, "l2": t_ent, "l3": t_ext, "l_offline": t_ext}
    g_ops, indiv = plan_hue_grouped_sync(
        all_targets=all_t,
        changed_lids={"l1", "l2", "l3", "l_offline"},
        durations_by_lid={k: 400 for k in all_t},
        bridge_groups=[("g_home", frozenset(all_t.keys()), "Home")],
        last_lit_by_lid={"l1": {"brightness": 74.0, "mirek": 454}, "l2": {"brightness": 74.0, "mirek": 454}, "l3": {"brightness": 85.0, "mirek": 454}},
        unreachable_lids=frozenset({"l_offline"}),
    )
    assert len(g_ops) == 1 and g_ops[0][0] == "g_home" and g_ops[0][4] is True
    assert indiv == []  # ZERO follow-up individual PUTs!

    # 2. Strategy 1C absorbs offline room outliers so unplugged desk lamps don't spawn individual 207 PUTs
    all_t3 = {f"e{i}": t_ent for i in range(6)}
    all_t3["edison"] = t_ext
    all_t3["desk_off"] = t_ext
    g_ops3, indiv3 = plan_hue_grouped_sync(
        all_targets=all_t3,
        changed_lids=set(all_t3.keys()),
        durations_by_lid={k: 400 for k in all_t3},
        bridge_groups=[("g_lr", frozenset(all_t3.keys()), "Room:Living Room")],
        last_lit_by_lid={},
        unreachable_lids=frozenset({"desk_off"}),
    )
    assert len(g_ops3) == 1 and "desk_off" not in indiv3 and indiv3 == ["edison"]

    # 3. Standalone unreachable bulb returning 207 is throttled for 60s on subsequent toggles!
    events: list[str] = []
    streamer = HueEntertainmentStreamer(get_hue_config=lambda: HueConfig())
    streamer._bridge_unreachable = frozenset({"desk_off"})

    class _FakeResp:
        def __init__(self, code=200):
            self.status_code = code

        def raise_for_status(self):
            pass

    class _FakeClient:
        def put(self, url, headers=None, json=None):
            short = url.rsplit("/", 2)[-2] + "/" + url.rsplit("/", 1)[-1]
            events.append(f"put:{short}")
            return _FakeResp(207 if "offline" in url else 200)

    streamer._execute_grouped_clip_v2_batch(
        client=_FakeClient(),
        base="https://127.0.0.1",
        headers={},
        all_targets=all_t3,
        changed_lids=set(all_t3.keys()),
        durations_by_lid={k: 400 for k in all_t3},
        caps_map={},
        bridge_groups=[("g_lr", frozenset(all_t3.keys()), "Room:Living Room")],
    )
    assert events == ["put:grouped_light/g_lr", "put:light/edison"]

    events.clear()
    streamer._execute_grouped_clip_v2_batch(
        client=_FakeClient(),
        base="https://127.0.0.1",
        headers={},
        all_targets={"l_ok": t_ent, "l_offline": t_ent},
        changed_lids={"l_ok", "l_offline"},
        durations_by_lid={"l_ok": 400, "l_offline": 400},
        caps_map={},
        bridge_groups=[],
        defer_unreachable=False,
    )
    assert "put:light/l_offline" in events
    events.clear()
    # Second toggle 10ms later skips l_offline completely (60s throttle) while still syncing l_ok!
    succ, _ = streamer._execute_grouped_clip_v2_batch(
        client=_FakeClient(),
        base="https://127.0.0.1",
        headers={},
        all_targets={"l_ok": t_ext, "l_offline": t_ext},
        changed_lids={"l_ok", "l_offline"},
        durations_by_lid={"l_ok": 400, "l_offline": 400},
        caps_map={},
        bridge_groups=[],
        defer_unreachable=False,
    )
    assert "put:light/l_ok" in events
    assert "put:light/l_offline" not in events and "l_offline" in succ


def test_hue_snappy_off_home_multicast_and_supersede_abort():
    """Verify Snappy plain OFF, single-Home multicast, and supersede-abort state tracking."""
    from tetramanager.plugins.hue.streamer import HueEntertainmentStreamer, plan_hue_grouped_sync

    # 1. Snappy (320ms) OFF stays on safe brightness-preserving plain `on: false`; Instant (0ms) uses dynamics
    d_snappy, dyn_snappy = HueEntertainmentStreamer._calc_power_transition_ms(True, False, 220, 320, 90, 100)
    assert d_snappy == 320 and dyn_snappy is False
    d_inst, dyn_inst = HueEntertainmentStreamer._calc_power_transition_ms(True, False, 0, 0, 90, 100)
    assert d_inst == 0 and dyn_inst is True

    # 2. 16-bulb house on cold/post-Instant Turn-ON (9 online @ 74% + 4 online @ 84.5% + 3 offline):
    #    MUST fire ONE SINGLE `Home[16]` multicast (zero colliding 2nd room groupcast!) + 4 online trims!
    t_lr = {"on": True, "brightness": 74.0, "mirek": 454}
    t_ext = {"on": True, "brightness": 84.5, "mirek": 454}
    lr_ent = {f"ent_{i}" for i in range(9)}
    online_ext = {"edison", "dresser_l", "dresser_r", "night_l"}
    offline_ext = {"night_r", "desk_1", "desk_2"}
    all_16 = lr_ent | online_ext | offline_ext
    all_targets = {lid: (t_lr if lid in lr_ent else t_ext) for lid in all_16}
    groups = [
        ("g_home", frozenset(all_16), "Home"),
        ("g_lr", frozenset(lr_ent | {"edison", "desk_1", "desk_2"}), "Room:Living Room"),
        ("g_bed", frozenset({"dresser_l", "dresser_r", "night_l", "night_r"}), "Room:Bedroom"),
    ]
    g_ops, indiv = plan_hue_grouped_sync(
        all_targets=all_targets,
        changed_lids=set(all_16),
        durations_by_lid={lid: 0 for lid in all_16},
        bridge_groups=groups,
        last_lit_by_lid={},
        unreachable_lids=frozenset(offline_ext),
    )
    assert len(g_ops) == 1 and g_ops[0][0] == "g_home" and g_ops[0][4] is False
    assert set(indiv) == online_ext

    # 3. Supersede abort cancels stale outlier trims immediately & records `group_applied_out`
    puts: list[str] = []
    streamer = HueEntertainmentStreamer(get_hue_config=lambda: HueConfig())
    streamer._bridge_unreachable = frozenset(offline_ext)

    class _Resp200:
        status_code = 200

        def raise_for_status(self):
            pass

    superseded = [False]

    class _Client:
        def put(self, url, headers=None, json=None):
            short = url.rsplit("/", 2)[-2] + "/" + url.rsplit("/", 1)[-1]
            puts.append(short)
            if short == "grouped_light/g_home":
                superseded[0] = True
            return _Resp200()

    group_applied: dict[str, dict] = {}
    streamer._execute_grouped_clip_v2_batch(
        client=_Client(),
        base="https://127.0.0.1",
        headers={},
        all_targets=all_targets,
        changed_lids=set(all_16),
        durations_by_lid={lid: 0 for lid in all_16},
        caps_map={},
        bridge_groups=groups,
        abort_check=lambda: superseded[0],
        group_applied_out=group_applied,
    )
    assert puts == ["grouped_light/g_home"]
    assert set(group_applied.keys()) == online_ext
    assert all(group_applied[lid] == t_lr for lid in online_ext)


def test_hue_off_retries_confirm_reassert_and_state_verify():
    """Verify Hue OFF retry on HTTP 429 + unicast fallback, TLS reconnect retry, confirm re-assert, and Bridge verify."""
    import httpx
    from tetramanager.plugins.hue.streamer import HueEntertainmentStreamer

    # 1. Persistent HTTP 429 on grouped_light -> retries + falls back to acknowledged unicast PUTs (never drops OFF!)
    events: list[str] = []
    streamer = HueEntertainmentStreamer(get_hue_config=lambda: HueConfig(enabled=True, bridge_ip="127.0.0.1", username="u"))
    streamer._sleep_abortable = lambda _s, _a=None: False  # type: ignore[assignment]

    class _FakeResp:
        def __init__(self, code=200, body=None, url="https://127.0.0.1/clip/v2/resource/grouped_light/g_home"):
            self.status_code = code
            self._body = body if body is not None else {"data": [], "errors": []}
            self._req = httpx.Request("PUT", url)

        def json(self):
            return self._body

        def raise_for_status(self):
            if self.status_code >= 400:
                raise httpx.HTTPStatusError(
                    f"HTTP {self.status_code}",
                    request=self._req,
                    response=httpx.Response(self.status_code, request=self._req),
                )

    class _Client429:
        def put(self, url, headers=None, json=None):
            short = url.rsplit("/", 2)[-2] + "/" + url.rsplit("/", 1)[-1]
            events.append(f"put:{short}")
            if short.startswith("grouped_light/"):
                return _FakeResp(429, url=url)
            return _FakeResp(200, url=url)

    targets_off = {"l1": {"on": False}, "l2": {"on": False}}
    succ, _ = streamer._execute_grouped_clip_v2_batch(
        client=_Client429(),
        base="https://127.0.0.1",
        headers={},
        all_targets=targets_off,
        changed_lids={"l1", "l2"},
        durations_by_lid={"l1": 800, "l2": 800},
        caps_map={},
        bridge_groups=[("g_home", frozenset({"l1", "l2"}), "Home")],
    )
    assert events.count("put:grouped_light/g_home") == 3  # initial + 2 retries
    assert "put:light/l1" in events and "put:light/l2" in events  # fell back to acknowledged unicast!
    assert succ == {"l1", "l2"}
    assert streamer.retries_sent >= 2

    # 2. Stale keep-alive TransportError reconnects & retries cleanly on grouped_light, collecting confirm_ops
    events.clear()
    reconnected = [0]
    first_eof = [True]

    class _ClientEOF:
        def put(self, url, headers=None, json=None):
            short = url.rsplit("/", 2)[-2] + "/" + url.rsplit("/", 1)[-1]
            events.append(f"put:{short}")
            if first_eof[0]:
                first_eof[0] = False
                raise httpx.RemoteProtocolError("Server disconnected without sending a response.")
            return _FakeResp(200, url=url)

    def _reconn():
        reconnected[0] += 1
        return _ClientEOF()

    confirm_raw: list = []
    succ2, _ = streamer._execute_grouped_clip_v2_batch(
        client=_ClientEOF(),
        base="https://127.0.0.1",
        headers={},
        all_targets=targets_off,
        changed_lids={"l1", "l2"},
        durations_by_lid={"l1": 800, "l2": 800},
        caps_map={},
        bridge_groups=[("g_home", frozenset({"l1", "l2"}), "Home")],
        group_confirm_out=confirm_raw,
        reconnect_fn=_reconn,
    )
    assert reconnected[0] == 1 and succ2 == {"l1", "l2"}
    assert len(confirm_raw) == 1 and confirm_raw[0][1] == {"on": {"on": False}}

    # 3. Groupcast confirmation re-assert & closed-loop Bridge verify repair ONLY stuck connected bulb
    sent_puts: list[tuple[str, dict]] = []

    class _VerifyClient:
        def get(self, url, headers=None):
            return _FakeResp(
                200,
                body={
                    "data": [
                        {"id": "l1", "on": {"on": False}},   # already OFF
                        {"id": "l2", "on": {"on": True}},    # stuck ON (missed Zigbee groupcast!)
                        {"id": "l_off", "on": {"on": True}}, # known unreachable offline bulb (skip!)
                    ]
                },
                url=url,
            )

        def put(self, url, headers=None, json=None):
            short = url.rsplit("/", 2)[-2] + "/" + url.rsplit("/", 1)[-1]
            sent_puts.append((short, dict(json or {})))
            return _FakeResp(200, url=url)

    cfg = HueConfig(enabled=True, bridge_ip="127.0.0.1", username="u", area_id="a1")
    streamer._http = _VerifyClient()  # type: ignore[assignment]
    streamer._channel_lights_key = ("127.0.0.1", "a1")
    streamer._channel_lights = {
        0: [("l1", 153, 500, True, True, True)],
        1: [("l2", 153, 500, True, True, True)],
    }
    streamer._bridge_topo_key = ("127.0.0.1", "u")
    streamer._bridge_caps = {
        "l1": (153, 500, True, True, True),
        "l2": (153, 500, True, True, True),
        "l_off": (153, 500, True, True, True),
    }
    streamer._bridge_unreachable = frozenset({"l_off"})

    # 3a. Confirmation re-assert sends idempotent grouped_light OFF
    streamer._run_group_confirm_reassert(
        cfg, [(confirm_raw[0][0], confirm_raw[0][1], confirm_raw[0][2], confirm_raw[0][3])]
    )
    assert streamer.power_confirms_sent == 1
    assert sent_puts[-1] == ("grouped_light/g_home", {"on": {"on": False}})

    # 3b. Closed-loop verify repairs ONLY l2 via acknowledged unicast PUT (ignores l1 & unreachable l_off!)
    sent_puts.clear()
    repaired = streamer._verify_and_repair_power_states(
        cfg,
        ent_targets={0: {"on": False}, 1: {"on": False}},
        extra_channels=[HueChannelConfig(channel_id=100, name="Unplugged", light_id="l_off", in_entertainment=False)],
        extra_targets={100: {"on": False}},
    )
    assert repaired == 1
    assert sent_puts == [("light/l2", {"on": {"on": False}})]

    # 4. force_power_resync causes _sync_unified_native to re-transmit even when _last_applied_native matches!
    sent_puts.clear()
    streamer._desired_mode = "native_idle"
    streamer._native_targets = {0: {"on": False}, 1: {"on": False}}
    streamer._bridge_groups = [("g_home", frozenset({"l1", "l2"}), "Home")]
    streamer._last_applied_native = {0: {"on": False}, 1: {"on": False}}
    ok = streamer._sync_unified_native(
        cfg,
        ent_targets={0: {"on": False}, 1: {"on": False}},
        extra_channels=[],
        extra_targets={},
        force_all=True,
    )
    assert ok is True
    assert ("grouped_light/g_home", {"on": {"on": False}}) in sent_puts
    assert streamer._pending_group_confirm is not None and streamer._pending_state_verify is not None


def test_hue_slider_delta_payloads_and_zero_abort_starvation():
    """Verify Hue slider drags send single-cluster delta payloads (3x less Zigbee traffic)
    and never starve or burn slider cooldown slots when superseded before sending."""
    from tetramanager.plugins.hue.streamer import (
        HueEntertainmentStreamer,
        build_clip_v2_grouped_light_payload,
        build_clip_v2_light_payload,
    )

    prev_on = {"on": True, "brightness": 80.0, "mirek": 340}
    # 1. Brightness-only drag omits `on` and `color_temperature` -> 1 Zigbee cluster frame!
    p_bri = build_clip_v2_light_payload(
        {"on": True, "brightness": 45.0, "mirek": 340},
        duration_ms=60,
        prev_target=prev_on,
    )
    assert p_bri == {"dimming": {"brightness": 45.0}, "dynamics": {"duration": 60}}

    # 2. Color-temp-only drag omits `on` and `dimming` -> 1 Zigbee cluster frame!
    p_ct = build_clip_v2_grouped_light_payload(
        {"on": True, "brightness": 80.0, "mirek": 220},
        duration_ms=100,
        prev_target=prev_on,
    )
    assert p_ct == {"color_temperature": {"mirek": 220}, "dynamics": {"duration": 100}}

    # 3. Turning ON from OFF (or prev_target=None) still emits full payload including `on`!
    p_full = build_clip_v2_light_payload(
        {"on": True, "brightness": 80.0, "mirek": 340},
        duration_ms=100,
        prev_target={"on": False},
    )
    assert p_full["on"] == {"on": True} and "dimming" in p_full and "color_temperature" in p_full

    # 4. Aborting before sending ANY PUT must NOT advance `_last_native_sync_mono`,
    #    and `allow_first_op=True` guarantees the first PUT executes under continuous drags!
    cfg = HueConfig(enabled=True, bridge_ip="127.0.0.1", username="u", area_id="a" * 36)
    streamer = HueEntertainmentStreamer(get_hue_config=lambda: cfg)
    sent_puts: list[tuple[str, dict]] = []

    class _RespOK:
        status_code = 200

        def raise_for_status(self):
            pass

        def json(self):
            return {"data": [], "errors": []}

    class _MockCli:
        def put(self, url, headers=None, json=None):
            short = url.rsplit("/", 2)[-2] + "/" + url.rsplit("/", 1)[-1]
            sent_puts.append((short, dict(json or {})))
            return _RespOK()

    streamer._http = _MockCli()  # type: ignore[assignment]
    streamer._channel_lights_key = ("127.0.0.1", "a" * 36)
    streamer._channel_lights = {
        0: [("l1", 153, 500, True, True, True)],
        1: [("l2", 153, 500, True, True, True)],
    }
    streamer._bridge_topo_key = ("127.0.0.1", "u")
    streamer._bridge_caps = {
        "l1": (153, 500, True, True, True),
        "l2": (153, 500, True, True, True),
    }
    streamer._bridge_groups = [("g_home", frozenset({"l1", "l2"}), "Home")]
    streamer._desired_mode = "native_idle"
    streamer._last_applied_native = {0: dict(prev_on), 1: dict(prev_on)}
    streamer._last_native_sync_mono = 123.0

    t_old = {0: {"on": True, "brightness": 60.0, "mirek": 340}, 1: {"on": True, "brightness": 60.0, "mirek": 340}}
    t_new = {0: {"on": True, "brightness": 50.0, "mirek": 340}, 1: {"on": True, "brightness": 50.0, "mirek": 340}}
    # Simulate a newer slider tick already in _native_targets while t_old enters _sync_unified_native
    streamer._native_targets = dict(t_new)
    ok1 = streamer._sync_unified_native(
        cfg, ent_targets=t_old, extra_channels=[], extra_targets={}, duration_ms=100, allow_first_op=False
    )
    assert ok1 is True
    assert sent_puts == [], "Stale pass should abort cleanly before sending"
    assert streamer._last_native_sync_mono == 123.0, "Zero-send abort must NOT advance slider cooldown clock!"

    # Next pass with allow_first_op=True sends delta-only dimming PUT even while superseded!
    ok2 = streamer._sync_unified_native(
        cfg, ent_targets=t_old, extra_channels=[], extra_targets={}, duration_ms=100, allow_first_op=True
    )
    assert ok2 is True
    assert sent_puts == [("grouped_light/g_home", {"dimming": {"brightness": 60.0}, "dynamics": {"duration": 100}})]
    assert streamer._last_native_sync_mono > 123.0


def test_hue_mixed_on_off_delta_groupcast_and_multi_op_no_starvation():
    """Verify Pass 1D delta-only ON-subset multicasts across mixed ON/OFF rooms, CT-only
    multicasts preserving differing brightnesses, power-safety guards, and zero multi-op starvation."""
    from tetramanager.plugins.hue.streamer import HueEntertainmentStreamer, plan_hue_grouped_sync

    class _RespOK:
        status_code = 200

        def raise_for_status(self):
            pass

        def json(self):
            return {"data": [], "errors": []}

    # Exact 16-bulb house topology: Living Room (9 ON incl. 2 offline + 3 OFF) + Bedroom (4 OFF)
    lr_live_on = {"lounge1", "lounge2", "lounge3", "lounge4", "tesseract", "counter", "edison"}
    lr_unreach_on = {"desk1", "desk2"}
    lr_on = lr_live_on | lr_unreach_on
    lr_off = {"fan1", "fan2", "mud"}
    bed_all = {"dresser_l", "dresser_r", "night_l", "night_r"}
    all_16 = lr_on | lr_off | bed_all
    groups = [
        ("g_home", frozenset(all_16), "Home"),
        ("g_lr", frozenset(lr_on | lr_off), "Room:Living Room"),
        ("g_bed", frozenset(bed_all), "Room:Bedroom"),
        ("g_lounge", frozenset({"lounge1", "lounge2", "lounge3", "lounge4"}), "Zone:Lounge"),
    ]

    t_prev = {"on": True, "brightness": 70.0, "mirek": 370}
    t_new_bri = {"on": True, "brightness": 50.0, "mirek": 370}
    t_off = {"on": False}
    prev_map = {lid: dict(t_prev) for lid in lr_live_on}
    all_targets = {lid: (dict(t_new_bri) if lid in lr_on else dict(t_off)) for lid in all_16}

    # 1. Mixed ON/OFF Global Brightness drag -> 1 SINGLE Home delta-only multicast (NO `on`, 0 indiv PUTs!)
    sent: list[tuple[str, dict]] = []

    class _RecClient:
        def put(self, url, headers=None, json=None):
            short = url.rsplit("/", 2)[-2] + "/" + url.rsplit("/", 1)[-1]
            sent.append((short, dict(json or {})))
            return _RespOK()

    streamer = HueEntertainmentStreamer(get_hue_config=lambda: HueConfig())
    streamer._bridge_unreachable = frozenset(lr_unreach_on)
    confirm_raw: list = []
    succ, err = streamer._execute_grouped_clip_v2_batch(
        client=_RecClient(),
        base="https://127.0.0.1",
        headers={},
        all_targets=all_targets,
        changed_lids=set(lr_on),
        durations_by_lid={lid: 55 for lid in lr_on},
        caps_map={},
        bridge_groups=groups,
        prev_targets_by_lid=prev_map,
        group_confirm_out=confirm_raw,
    )
    assert err == ""
    assert succ == lr_on
    assert sent == [("grouped_light/g_lr", {"dimming": {"brightness": 50.0}, "dynamics": {"duration": 55}})]
    assert "on" not in sent[0][1]
    assert confirm_raw == []  # Delta-only groupcast never schedules a power-ON confirm!

    # 2. Mixed brightnesses + OFF bulbs dragging Color Temp -> 1 SINGLE CT-only Home multicast (NO `on`, NO `dimming`!)
    prev_varied = {
        "lounge1": {"on": True, "brightness": 60.0, "mirek": 370},
        "lounge2": {"on": True, "brightness": 60.0, "mirek": 370},
        "lounge3": {"on": True, "brightness": 60.0, "mirek": 370},
        "lounge4": {"on": True, "brightness": 60.0, "mirek": 370},
        "tesseract": {"on": True, "brightness": 95.0, "mirek": 370},
        "counter": {"on": True, "brightness": 75.0, "mirek": 370},
        "edison": {"on": True, "brightness": 40.0, "mirek": 370},
    }
    targets_ct = {
        lid: (
            {**prev_varied.get(lid, {"on": True, "brightness": 70.0}), "mirek": 250}
            if lid in lr_on
            else dict(t_off)
        )
        for lid in all_16
    }
    sent.clear()
    succ2, _ = streamer._execute_grouped_clip_v2_batch(
        client=_RecClient(),
        base="https://127.0.0.1",
        headers={},
        all_targets=targets_ct,
        changed_lids=set(lr_on),
        durations_by_lid={lid: 55 for lid in lr_on},
        caps_map={},
        bridge_groups=groups,
        prev_targets_by_lid=prev_varied,
    )
    assert succ2 == lr_on
    assert sent == [("grouped_light/g_lr", {"color_temperature": {"mirek": 250}, "dynamics": {"duration": 55}})]

    # 3. Room isolation: untouched ON Bedroom bulb MUST prevent Home multicast and select Room:Living Room!
    prev_iso = dict(prev_map)
    prev_iso["dresser_l"] = {"on": True, "brightness": 100.0, "mirek": 370}
    targets_iso = dict(all_targets)
    targets_iso["dresser_l"] = {"on": True, "brightness": 100.0, "mirek": 370}
    sent.clear()
    succ3, _ = streamer._execute_grouped_clip_v2_batch(
        client=_RecClient(),
        base="https://127.0.0.1",
        headers={},
        all_targets=targets_iso,
        changed_lids=set(lr_on),
        durations_by_lid={lid: 55 for lid in lr_on},
        caps_map={},
        bridge_groups=groups,
        prev_targets_by_lid=prev_iso,
    )
    assert succ3 == lr_on
    assert sent == [("grouped_light/g_lr", {"dimming": {"brightness": 50.0}, "dynamics": {"duration": 55}})]

    # 4. Power-transition safety: if ANY OFF bulb is turning ON or ANY ON bulb is turning OFF, Pass 1D MUST refuse!
    # 4a. `edison` turning ON from OFF (absent from prev_map) -> g_home & g_lr refused; only Zone:Lounge matches!
    prev_edison_was_off = {k: v for k, v in prev_map.items() if k != "edison"}
    g_ops_on, indiv_on = plan_hue_grouped_sync(
        all_targets=all_targets,
        changed_lids=set(lr_on),
        durations_by_lid={lid: 55 for lid in lr_on},
        bridge_groups=groups,
        unreachable_lids=frozenset(lr_unreach_on),
        prev_targets_by_lid=prev_edison_was_off,
    )
    assert [op[0] for op in g_ops_on] == ["g_lounge"]
    assert "edison" in indiv_on
    # 4b. `edison` turning OFF in the same batch -> off_members intersects changed_lids -> g_home & g_lr refused!
    targets_turn_off = dict(all_targets)
    targets_turn_off["edison"] = dict(t_off)
    g_ops_off, indiv_off = plan_hue_grouped_sync(
        all_targets=targets_turn_off,
        changed_lids=set(lr_on),
        durations_by_lid={lid: 55 for lid in lr_on},
        bridge_groups=groups,
        unreachable_lids=frozenset(lr_unreach_on),
        prev_targets_by_lid=prev_map,
    )
    assert [op[0] for op in g_ops_off] == ["g_lounge"]
    assert "edison" in indiv_off

    # 5. Pass 1D-C outlier trim preserves `effective_prev` so brightness-unchanged outlier is restored accurately!
    targets_1dc = {
        lid: ({"on": True, "brightness": 45.0, "mirek": 300} if lid in lr_on else dict(t_off))
        for lid in all_16
    }
    targets_1dc["edison"] = {"on": True, "brightness": 70.0, "mirek": 300}  # only CT changed vs prev 70%/370m!
    sent.clear()
    group_applied: dict[str, dict] = {}
    succ5, _ = streamer._execute_grouped_clip_v2_batch(
        client=_RecClient(),
        base="https://127.0.0.1",
        headers={},
        all_targets=targets_1dc,
        changed_lids=set(lr_on),
        durations_by_lid={lid: 55 for lid in lr_on},
        caps_map={},
        bridge_groups=groups,
        prev_targets_by_lid=prev_map,
        group_applied_out=group_applied,
    )
    assert succ5 == lr_on
    assert sent == [
        ("grouped_light/g_lr", {"dimming": {"brightness": 45.0}, "color_temperature": {"mirek": 300}, "dynamics": {"duration": 55}}),
        ("light/edison", {"dimming": {"brightness": 70.0}, "dynamics": {"duration": 55}}),
    ]
    assert set(group_applied.keys()) == {"edison"}  # NEVER touches OFF members!

    # 6. Multi-op slider drag completes all ops without starving bulbs #2/#3, while Master OFF still hard-aborts!
    cfg = HueConfig(enabled=True, bridge_ip="127.0.0.1", username="u", area_id="a" * 36)
    s2 = HueEntertainmentStreamer(get_hue_config=lambda: cfg)
    s2._channel_lights_key = ("127.0.0.1", "a" * 36)
    s2._channel_lights = {
        0: [("l1", 153, 500, True, True, True)],
        1: [("l2", 153, 500, True, True, True)],
        2: [("l3", 153, 500, True, True, True)],
    }
    s2._bridge_topo_key = ("127.0.0.1", "u")
    s2._bridge_caps = {lid: (153, 500, True, True, True) for lid in ("l1", "l2", "l3")}
    s2._bridge_groups = []  # force 3 individual ops
    s2._desired_mode = "native_idle"
    s2._last_applied_native = {i: {"on": True, "brightness": 80.0, "mirek": 370} for i in range(3)}

    t_snap = {i: {"on": True, "brightness": 60.0, "mirek": 370} for i in range(3)}
    s2._native_targets = dict(t_snap)
    multi_puts: list[str] = []
    step_bri = [58.0]

    class _DraggingCli:
        def put(self, url, headers=None, json=None):
            short = url.rsplit("/", 2)[-2] + "/" + url.rsplit("/", 1)[-1]
            multi_puts.append(short)
            # Simulate continuous 16ms browser slider ticks arriving during every PUT!
            step_bri[0] -= 2.0
            s2._native_targets = {i: {"on": True, "brightness": step_bri[0], "mirek": 370} for i in range(3)}
            return _RespOK()

    s2._http = _DraggingCli()  # type: ignore[assignment]
    ok_drag = s2._sync_unified_native(
        cfg, ent_targets=t_snap, extra_channels=[], extra_targets={}, duration_ms=55, allow_first_op=True
    )
    assert ok_drag is True
    assert multi_puts == ["light/l1", "light/l2", "light/l3"]  # ZERO bulb starvation!

    # Now verify that a power toggle (Master OFF) arriving mid-batch STILL hard-aborts ops #2/#3 immediately!
    multi_puts.clear()
    s2._last_applied_native = {i: {"on": True, "brightness": 60.0, "mirek": 370} for i in range(3)}
    t_snap2 = {i: {"on": True, "brightness": 40.0, "mirek": 370} for i in range(3)}
    s2._native_targets = dict(t_snap2)

    class _PowerOffMidBatchCli:
        def put(self, url, headers=None, json=None):
            short = url.rsplit("/", 2)[-2] + "/" + url.rsplit("/", 1)[-1]
            multi_puts.append(short)
            s2._native_targets = {i: {"on": False} for i in range(3)}
            return _RespOK()

    s2._http = _PowerOffMidBatchCli()  # type: ignore[assignment]
    ok_pwr = s2._sync_unified_native(
        cfg, ent_targets=t_snap2, extra_channels=[], extra_targets={}, duration_ms=55, allow_first_op=True
    )
    assert ok_pwr is True
    assert multi_puts == ["light/l1"]  # Immediately hard-aborted before l2/l3 so Master OFF wins!


def test_hue_show_start_handoff_extra_confirm_and_verify():
    """Verify transitioning native_idle -> entertainment hands off extra-bulb confirm/verify
    to `_extra_run_loop`, re-plans strictly extra-only Bridge groups (never Home/Living Room),
    repairs straggler extra bulbs via unicast, and prevents idle ticks from re-enabling
    static lights during active playback."""
    import tempfile
    import time
    from tetramanager.engine.core import ShowEngine
    from tetramanager.plugins.hue.models import HueChannelConfig, HueConfig
    from tetramanager.plugins.hue.streamer import HueEntertainmentStreamer

    ent_lids = {"e0", "e1"}
    bed_lids = {"b0", "b1", "b2", "b3"}  # b3 unreachable
    mud_lid = "m0"
    home_lids = ent_lids | bed_lids | {mud_lid}
    living_lids = ent_lids | {mud_lid}

    extra_chs = [
        HueChannelConfig(channel_id=100, name="Dresser L", light_id="b0", in_entertainment=False),
        HueChannelConfig(channel_id=101, name="Dresser R", light_id="b1", in_entertainment=False),
        HueChannelConfig(channel_id=102, name="Night L", light_id="b2", in_entertainment=False),
        HueChannelConfig(channel_id=103, name="Night R", light_id="b3", in_entertainment=False),
        HueChannelConfig(channel_id=109, name="Mud", light_id="m0", in_entertainment=False),
    ]
    all_chs = [
        HueChannelConfig(channel_id=0, name="Ent 0", light_id="e0", in_entertainment=True),
        HueChannelConfig(channel_id=1, name="Ent 1", light_id="e1", in_entertainment=True),
    ] + extra_chs
    cfg = HueConfig(
        enabled=True,
        bridge_ip="127.0.0.1",
        username="u",
        client_key="00" * 16,
        area_id="area1",
        native_static_idle=True,
        channels=all_chs,
    )

    puts = []
    class _Resp:
        def __init__(self, data=None):
            self.status_code = 200
            self._data = data or []
        def raise_for_status(self): pass
        def json(self): return {"data": self._data}

    class _Client:
        def put(self, url, **kw):
            puts.append((url.split("/resource/")[-1], kw.get("json")))
            return _Resp()
        def get(self, url, **kw):
            # Simulate b1 (Dresser R) still ON after a dropped Home groupcast, plus unreachable b3
            return _Resp([
                {"id": "b0", "on": {"on": False}},
                {"id": "b1", "on": {"on": True}},
                {"id": "b2", "on": {"on": False}},
                {"id": "b3", "on": {"on": True}},
                {"id": "m0", "on": {"on": False}},
                {"id": "e0", "on": {"on": True}},
            ])
        def close(self): pass

    streamer = HueEntertainmentStreamer(lambda: cfg)
    client = _Client()
    streamer._http = client
    streamer._extra_http = client
    streamer._bridge_topo_key = ("127.0.0.1", "u")
    streamer._bridge_caps = {lid: (153, 500, True, True, True) for lid in home_lids}
    streamer._bridge_groups = [
        ("g_home", frozenset(home_lids), "Home"),
        ("g_living", frozenset(living_lids), "Room:Living Room"),
        ("g_bedroom", frozenset(bed_lids), "Room:Bedroom"),
    ]
    streamer._bridge_unreachable = frozenset({"b3"})
    streamer._channel_lights_key = ("127.0.0.1", "area1")
    streamer._channel_lights = {
        0: [("e0", 153, 500, True, True, True)],
        1: [("e1", 153, 500, True, True, True)],
    }

    now_m = time.monotonic()
    ent_off = {0: {"on": False}, 1: {"on": False}}
    ext_off = {c.channel_id: {"on": False} for c in extra_chs}
    streamer._pending_group_confirm = (
        now_m + 1.15,
        [("g_home", {"on": {"on": False}}, frozenset(home_lids), "Home")],
        ent_off,
        ext_off,
    )
    streamer._pending_state_verify = (now_m + 2.40, 2, ent_off, ext_off)

    # 1. Handoff transfers extra-only snapshots with ops=None so Home/Living are never re-sent during DTLS
    streamer._handoff_pending_extra_verify()
    assert streamer._pending_extra_group_confirm is not None
    assert streamer._pending_extra_group_confirm[1] is None
    assert streamer._pending_extra_state_verify is not None
    c_ops, indiv_ops = streamer._build_extra_confirm_plan(cfg, extra_chs, ext_off, client)
    gids = [op[0] for op in c_ops]
    assert gids == ["g_bedroom"], f"Expected only extra-only g_bedroom, got {gids}"
    assert [lid for lid, _ in indiv_ops] == ["m0"]

    streamer._run_group_confirm_reassert(cfg, c_ops, client=client, indiv_ops=indiv_ops)
    assert puts == [
        ("grouped_light/g_bedroom", {"on": {"on": False}}),
        ("light/m0", {"on": {"on": False}}),
    ]

    # 2. Extra-only closed-loop verify repairs b1 (straggler) without touching e0 (ent) or b3 (unreachable)
    puts.clear()
    repaired = streamer._verify_and_repair_power_states(cfg, {}, extra_chs, ext_off, client=client)
    assert repaired == 1
    assert puts == [("light/b1", {"on": {"on": False}})]

    # 3. _sync_extra_native schedules extra confirm/verify on power transitions during DTLS
    puts.clear()
    streamer._pending_extra_group_confirm = None
    streamer._pending_extra_state_verify = None
    streamer._desired_mode = "entertainment"
    streamer._extra_targets = dict(ext_off)
    streamer._last_applied_extra = {c.channel_id: {"on": True, "brightness": 100.0} for c in extra_chs}
    ok = streamer._sync_extra_native(cfg, extra_chs, dict(ext_off))
    assert ok is True
    assert streamer._pending_extra_group_confirm is not None
    assert streamer._pending_extra_state_verify is not None

    # 4. Hue _compute_extra_idle_targets & Kasa on_idle_tick respect playback static-light policy
    with tempfile.TemporaryDirectory() as td:
        eng = ShowEngine(td)
        eng.config.show_static_lights_mode = "turn_off"
        eng.config.show_static_lights_exclude_private = False
        eng._playback_static_active = True
        hue_p = eng.plugins.get("hue")
        assert hue_p is not None
        bed_ch = HueChannelConfig(
            channel_id=100, name="Dresser L", light_id="b0",
            in_entertainment=False, power=True, brightness=255, private=True,
        )
        t_map, _ = hue_p._compute_extra_idle_targets(
            hue_cfg=cfg,
            extra_channels=[bed_ch],
            t_sec=0.0,
            global_eff=eng._global_effect_from_cfg(eng.config),
            group_map={},
            global_brightness=255,
            raw_global_brightness=255,
            gamma=1.0,
        )
        assert t_map[100] == {"on": False}, f"Expected Hue extra OFF during playback, got {t_map[100]}"

        kasa_p = eng.plugins.get("kasa")
        if kasa_p is not None:
            from tetramanager.plugins.kasa.models import KasaDeviceConfig
            kdev = KasaDeviceConfig(id="k1", name="Lava Lamp", ip="127.0.0.2", power=True, brightness=255, private=True)
            kasa_p.config.enabled = True
            kasa_p.config.devices = [kdev]
            kasa_p._active_devs = (kdev,)
            submitted = []
            kasa_p.manager.submit_targets = lambda t, **kw: submitted.append(dict(t))
            # While _mode == "idle" (e.g. DDP bridge active) and _playback_static_active=True -> OFF
            kasa_p._last_idle_us = 0
            kasa_p.on_idle_tick(
                cfg=eng.config, t_sec=1.0, target_us=200_000, fps=60, interactive=False,
                global_eff=eng._global_effect_from_cfg(eng.config), group_map={}, group_tr_map={},
                global_brightness=255, raw_global_brightness=255, gamma=1.0, is_fading=False,
                global_on_ms=650, global_off_ms=800,
            )
            assert submitted and submitted[-1]["k1"] == {"on": False}, f"Expected Kasa OFF during playback, got {submitted}"
            # While _mode == "show" -> idle tick must bail without submitting anything
            submitted.clear()
            eng._mode = "show"
            kasa_p._last_idle_us = 0
            kasa_p.on_idle_tick(
                cfg=eng.config, t_sec=2.0, target_us=400_000, fps=60, interactive=False,
                global_eff=eng._global_effect_from_cfg(eng.config), group_map={}, group_tr_map={},
                global_brightness=255, raw_global_brightness=255, gamma=1.0, is_fading=False,
                global_on_ms=650, global_off_ms=800,
            )
            assert not submitted, f"Expected Kasa idle tick skipped during show, got {submitted}"


def test_audio_output_bluetooth_profiles_calibration_and_rbac():
    """Verify PipeWire sink + BlueZ5 AVDTP parsing, MAC validation, exact audio/video sync math,
    sync-click WAV generation, AudioOutputManager connect/disconnect flow, and Admin-only RBAC."""
    import json
    import os
    import wave
    from fastapi.testclient import TestClient
    from tetramanager.audio_output import (
        AudioOutputManager,
        compute_audio_sync_offsets,
        generate_silent_wake_wav,
        generate_sync_click_wav,
        normalize_mac,
        parse_bluetoothctl_devices,
        parse_bluetoothctl_info,
        parse_pw_dump_sinks,
        sink_key_for_node,
    )
    from tetramanager.models import AudioOutputProfile
    from tetramanager.server import create_app

    # 1. Strict MAC validation (blocks command injection / malformed addresses)
    assert normalize_mac("aa-bb-cc-dd-ee-ff") == "AA:BB:CC:DD:EE:FF"
    assert sink_key_for_node("bluez_output.AA_BB_CC_DD_EE_FF.1") == "bt:AA:BB:CC:DD:EE:FF"
    for bad in ("", "not-a-mac", "AA:BB:CC:DD:EE:FF; rm -rf /", "ZZ:BB:CC:DD:EE:FF"):
        try:
            normalize_mac(bad)
            raise AssertionError(f"Expected ValueError for {bad!r}")
        except ValueError:
            pass

    # 2. PipeWire pw-dump parsing (HDMI + BlueZ5 A2DP with AVDTP ProcessLatency)
    pw_sample = json.dumps(
        [
            {
                "id": 40,
                "type": "PipeWire:Interface:Metadata",
                "props": {"metadata.name": "default"},
                "metadata": [
                    {
                        "subject": 0,
                        "key": "default.audio.sink",
                        "type": "Spa:String:JSON",
                        "value": {"name": "bluez_output.11_22_33_44_55_66.1"},
                    }
                ],
            },
            {
                "id": 88,
                "type": "PipeWire:Interface:Node",
                "info": {
                    "state": "idle",
                    "props": {
                        "media.class": "Audio/Sink",
                        "node.name": "alsa_output.platform-107c706400.hdmi.hdmi-stereo",
                        "node.description": "Built-in Audio Digital Stereo (HDMI)",
                        "device.api": "alsa",
                    },
                    "params": {},
                },
            },
            {
                "id": 94,
                "type": "PipeWire:Interface:Node",
                "info": {
                    "state": "running",
                    "props": {
                        "media.class": "Audio/Sink",
                        "node.name": "bluez_output.11_22_33_44_55_66.1",
                        "node.description": "JBL Charge 5",
                        "device.api": "bluez5",
                        "api.bluez5.address": "11:22:33:44:55:66",
                        "api.bluez5.codec": "aac",
                        "api.bluez5.profile": "a2dp-sink",
                    },
                    "params": {
                        "ProcessLatency": [{"ns": 185_000_000}],
                    },
                },
            },
        ]
    )
    sinks, def_name = parse_pw_dump_sinks(pw_sample)
    assert def_name == "bluez_output.11_22_33_44_55_66.1"
    assert len(sinks) == 2
    bt_s = sinks[0]
    assert bt_s["is_default"] is True and bt_s["is_bluetooth"] is True
    assert bt_s["sink_key"] == "bt:11:22:33:44:55:66"
    assert bt_s["codec"] == "aac"
    assert bt_s["reported_latency_ms"] == 185 and bt_s["estimated_latency_ms"] == 185
    assert sinks[1]["is_hdmi"] is True and sinks[1]["is_bluetooth"] is False

    # 3. bluetoothctl parsing
    devs = parse_bluetoothctl_devices(
        "\x1b[0;94m[NEW]\x1b[0m Device 11:22:33:44:55:66 JBL Charge 5\n"
        "Device AA:BB:CC:DD:EE:FF Unknown Beacon\n"
    )
    assert len(devs) == 2 and devs[0]["mac"] == "11:22:33:44:55:66" and devs[0]["name"] == "JBL Charge 5"
    binfo = parse_bluetoothctl_info(
        "11:22:33:44:55:66",
        "Device 11:22:33:44:55:66\n"
        "\tName: JBL Charge 5\n"
        "\tPaired: yes\n"
        "\tTrusted: yes\n"
        "\tConnected: yes\n"
        "\tClass: 0x00240414\n"
        "\tIcon: audio-card\n"
        "\tUUID: Audio Sink (0000110b-0000-1000-8000-00805f9b34fb)\n"
        "\tRSSI: 0xffffffc8 (-56)\n"
        "\tBattery Percentage: 0x55 (85)\n",
    )
    assert binfo["is_audio"] is True and binfo["paired"] is True and binfo["connected"] is True
    assert binfo["rssi"] == -56 and binfo["battery_pct"] == 85

    # 4. Exact Audio & Video sync offset math (zero double-compensation on .mp4 video shows!)
    assert compute_audio_sync_offsets(None, is_video=False) == (0, 0)
    assert compute_audio_sync_offsets(None, is_video=True) == (0, 0)
    p_bt = AudioOutputProfile(
        sink_key="bt:11:22:33:44:55:66",
        name="JBL Charge 5",
        is_bluetooth=True,
        mac="11:22:33:44:55:66",
        av_offset_ms=220,
        sync_video_to_audio=True,
    )
    assert compute_audio_sync_offsets(p_bt, is_video=False) == (220, 0)
    assert compute_audio_sync_offsets(p_bt, is_video=True) == (0, -220)
    p_manual = AudioOutputProfile(
        sink_key="bt:11:22:33:44:55:66",
        av_offset_ms=220,
        video_audio_delay_ms=-150,
        sync_video_to_audio=False,
    )
    assert compute_audio_sync_offsets(p_manual, is_video=True) == (70, -150)

    # 5. Generated click & wake WAVs are valid 48 kHz 16-bit stereo PCM
    with tempfile.TemporaryDirectory() as tmp:
        click_p = generate_sync_click_wav(os.path.join(tmp, "click.wav"), duration_sec=4)
        with wave.open(click_p, "rb") as wf:
            assert wf.getnchannels() == 2 and wf.getsampwidth() == 2
            assert wf.getframerate() == 48000 and wf.getnframes() == 4 * 48000
        wake_p = generate_silent_wake_wav(os.path.join(tmp, "wake.wav"), duration_ms=200)
        with wave.open(wake_p, "rb") as wf:
            assert wf.getnchannels() == 2 and wf.getframerate() == 48000
            assert wf.getnframes() == int(48000 * 0.200)

        # 6. Full AudioOutputManager + FastAPI REST + Admin/Guest RBAC verification
        app = create_app(base_dir=tmp, http_port=8443)
        eng = app.state.engine
        bt_connected = [False]
        default_sink = ["alsa_output.platform-107c706400.hdmi.hdmi-stereo"]
        cmd_log: list[list[str]] = []

        def fake_runner(args, timeout=5.0, stdin_text=None):
            cmd_log.append(list(args))
            if args == ["pw-dump"]:
                objs = json.loads(pw_sample)
                objs[0]["metadata"][0]["value"] = {"name": default_sink[0]}
                if not bt_connected[0]:
                    objs = [o for o in objs if o.get("id") != 94]
                return 0, json.dumps(objs), ""
            if args[:2] == ["wpctl", "set-default"]:
                default_sink[0] = (
                    "bluez_output.11_22_33_44_55_66.1"
                    if args[2] == "94"
                    else "alsa_output.platform-107c706400.hdmi.hdmi-stereo"
                )
                return 0, "", ""
            if args[:2] in (["wpctl", "set-mute"], ["wpctl", "set-volume"]):
                return 0, "", ""
            if args == ["bluetoothctl", "show"]:
                return 0, "Controller D8:3A:DD:BB:35:B5 (public)\n\tAlias: homepi\n\tPowered: yes\n\tDiscovering: no\n", ""
            if args == ["bluetoothctl", "devices"]:
                return 0, "Device 11:22:33:44:55:66 JBL Charge 5\n", ""
            if args[:2] == ["bluetoothctl", "info"]:
                conn_txt = "yes" if bt_connected[0] else "no"
                return 0, f"Device 11:22:33:44:55:66\n\tName: JBL Charge 5\n\tPaired: yes\n\tTrusted: yes\n\tConnected: {conn_txt}\n\tIcon: audio-card\n", ""
            if args[:2] == ["bluetoothctl", "connect"]:
                bt_connected[0] = True
                return 0, "Connection successful\n", ""
            if args[:2] == ["bluetoothctl", "disconnect"]:
                bt_connected[0] = False
                return 0, "Successful disconnected\n", ""
            return 0, "", ""

        eng.audio = AudioOutputManager(eng, cmd_runner=fake_runner)
        eng.security.set_ui_password("admin-password-123", enable=True)
        eng.security.set_guest_mode_enabled(True)

        admin = TestClient(app)
        assert admin.post("/api/auth/login", json={"password": "admin-password-123"}).status_code == 200
        guest = TestClient(app)
        assert guest.post("/api/auth/guest").status_code == 200

        # Admin connects BT speaker -> auto-routes PipeWire default & auto-seeds AVDTP 185 ms profile
        # AND never blasts AVRCP speaker volume to 100% (`wpctl set-volume` skipped for BT sinks!)
        r_conn = admin.post("/api/audio/bluetooth/connect", json={"mac": "11:22:33:44:55:66"})
        assert r_conn.status_code == 200 and r_conn.json()["connected"] is True
        assert r_conn.json()["audio_connected"] is True
        assert r_conn.json()["profile"]["av_offset_ms"] == 185
        assert not any(c[:2] == ["wpctl", "set-volume"] and c[2] == "94" for c in cmd_log)
        st_bt = admin.get("/api/audio/status").json()
        assert st_bt["devices"][0]["audio_connected"] is True
        assert eng.get_active_audio_sync_offsets(is_video=False) == (185, 0)
        assert eng.get_active_audio_sync_offsets(is_video=True) == (0, -185)

        # Admin calibrates speaker to 235 ms -> live engine offsets update immediately
        r_prof = admin.patch(
            "/api/audio/profile",
            json={"sink_key": "bt:11:22:33:44:55:66", "av_offset_ms": 235},
        )
        assert r_prof.status_code == 200 and r_prof.json()["profile"]["av_offset_ms"] == 235
        assert eng.get_active_audio_sync_offsets(is_video=False) == (235, 0)
        assert eng.get_active_audio_sync_offsets(is_video=True) == (0, -235)

        # Invalid MAC rejected with HTTP 400
        assert admin.post("/api/audio/bluetooth/connect", json={"mac": "bad;mac"}).status_code == 400

        # Guest is strictly blocked from ALL /api/audio/* endpoints AND sees zero BT MAC metadata
        assert guest.get("/api/audio/status").status_code == 403
        assert guest.post("/api/audio/sink", json={"sink": "88"}).status_code == 403
        assert guest.patch("/api/audio/profile", json={"av_offset_ms": 100}).status_code == 403
        assert guest.post("/api/audio/bluetooth/scan", json={"duration_sec": 6}).status_code == 403
        assert guest.post("/api/audio/bluetooth/connect", json={"mac": "11:22:33:44:55:66"}).status_code == 403
        assert guest.post("/api/audio/calibrate/start").status_code == 403
        g_cfg_txt = guest.get("/api/config").text
        g_st_txt = guest.get("/api/status").text
        assert "11:22:33:44:55:66" not in g_cfg_txt and "audio_output_profiles" not in g_cfg_txt
        assert "11:22:33:44:55:66" not in g_st_txt and "active_audio_sink" not in g_st_txt

        # Calibration start/frame-gen/stop path (exercises RoomLayout + offset alignment)
        orig_play = eng.media.play
        orig_pos = eng.media.get_position_sec
        orig_stop = eng.media.stop
        fake_mpos = [1.190]  # +45ms latch lookahead = 1.235s -> exact 235ms offset beat!
        eng.media._libvlc_path = "mock_vlc"
        eng.media.play = lambda *a, **kw: True  # type: ignore[assignment]
        eng.media.get_position_sec = lambda: fake_mpos[0]  # type: ignore[assignment]
        eng.media.stop = lambda *a, **kw: None  # type: ignore[assignment]
        try:
            r_cs = admin.post("/api/audio/calibrate/start")
            assert r_cs.status_code == 200 and r_cs.json()["calibration_active"] is True
            assert eng._calib_driver is not None
            f_on = eng._calib_driver(time.monotonic(), eng.get_config())
            assert f_on is not None and f_on[0] == 255
            fake_mpos[0] = 1.500  # mid-beat -> dark
            f_off = eng._calib_driver(time.monotonic() + 0.1, eng.get_config())
            assert f_off is not None and f_off[0] == 0
            r_ce = admin.post("/api/audio/calibrate/stop")
            assert r_ce.status_code == 200 and r_ce.json()["calibration_active"] is False
            assert eng._calib_driver is None
        finally:
            eng.media.play = orig_play  # type: ignore[assignment]
            eng.media.get_position_sec = orig_pos  # type: ignore[assignment]
            eng.media.stop = orig_stop  # type: ignore[assignment]

        # Disconnect restores HDMI fallback and drops sync offset back to (0, 0)
        r_disc = admin.post("/api/audio/bluetooth/disconnect", json={"mac": "11:22:33:44:55:66"})
        assert r_disc.status_code == 200 and r_disc.json()["connected"] is False
        assert eng.get_active_audio_sync_offsets(is_video=False) == (0, 0)
        assert eng.get_active_audio_sync_offsets(is_video=True) == (0, 0)
        eng.streamer.close()


def test_volume_default_and_standalone_media_playback():
    """Verify default volume is 100% and Admin can play/pause/seek/stop audio & video
    directly from the Shows & Media library while keeping room lights idle and Guest RBAC enforced."""
    import os
    from fastapi.testclient import TestClient
    from tetramanager.audio_output import AudioOutputManager
    from tetramanager.media_player import MpvMediaPlayer
    from tetramanager.models import AppConfig
    from tetramanager.server import create_app

    # 1. Default volume is 100% in config and media player
    assert AppConfig().volume == 100
    assert MpvMediaPlayer()._volume == 100

    with tempfile.TemporaryDirectory() as tmp:
        app = create_app(base_dir=tmp, http_port=8443)
        eng = app.state.engine
        eng.audio = AudioOutputManager(eng, cmd_runner=lambda args, timeout=5.0, stdin_text=None: (0, "[]", ""))
        eng.security.set_ui_password("admin-password-123", enable=True)
        eng.security.set_guest_mode_enabled(True)

        # Seed sample audio and video files in media_dir
        os.makedirs(eng.media_dir, exist_ok=True)
        with open(os.path.join(eng.media_dir, "song.mp3"), "wb") as f:
            f.write(b"ID3testaudio")
        with open(os.path.join(eng.media_dir, "clip.mp4"), "wb") as f:
            f.write(b"\x00\x00\x00\x18ftypmp42")

        play_calls: list[dict] = []
        vol_calls: list[int] = []
        pause_calls: list[bool] = []
        seek_calls: list[float] = []
        stop_calls: list[int] = []
        pb_info = {"position_sec": 12.5, "duration_sec": 95.0, "ended": False}

        def fake_play(path, is_video=False, volume=100, start_paused=False, audio_delay_ms=0, start_seek_sec=0.0, **_kw):
            play_calls.append(
                {
                    "path": path,
                    "is_video": is_video,
                    "volume": volume,
                    "audio_delay_ms": audio_delay_ms,
                }
            )
            return True

        eng.media._libvlc_path = "mock_vlc"
        eng.media.play = fake_play  # type: ignore[assignment]
        eng.media.set_volume = lambda v: vol_calls.append(int(v))  # type: ignore[assignment]
        eng.media.pause = lambda p: pause_calls.append(bool(p))  # type: ignore[assignment]
        eng.media.seek = lambda s: seek_calls.append(float(s))  # type: ignore[assignment]
        eng.media.stop = lambda: stop_calls.append(1)  # type: ignore[assignment]
        eng.media.get_playback_info = lambda: dict(pb_info)  # type: ignore[assignment]

        admin = TestClient(app)
        assert admin.post("/api/auth/login", json={"password": "admin-password-123"}).status_code == 200
        guest = TestClient(app)
        assert guest.post("/api/auth/guest").status_code == 200

        # 2. Validation: path traversal -> 400, missing file -> 404
        assert admin.post("/api/playback/media/start", json={"filename": "../secret.mp3"}).status_code == 400
        assert admin.post("/api/playback/media/start", json={"filename": "missing.mp3"}).status_code == 404
        assert guest.post("/api/playback/media/start", json={"filename": "song.mp3"}).status_code == 403

        # 3. Admin starts standalone audio -> idle lights remain active, default volume 100%
        r_aud = admin.post("/api/playback/media/start", json={"filename": "song.mp3", "loop": False})
        assert r_aud.status_code == 200
        body_aud = r_aud.json()
        assert body_aud["media"]["filename"] == "song.mp3"
        assert body_aud["media"]["media_type"] == "audio"
        assert body_aud["media"]["loop"] is False
        assert play_calls[-1]["is_video"] is False
        assert play_calls[-1]["volume"] == 100
        assert play_calls[-1]["audio_delay_ms"] == 0

        # Wait briefly for the 250ms watcher tick to populate position/duration from get_playback_info
        deadline = time.monotonic() + 1.2
        st_admin = admin.get("/api/status").json()
        while st_admin.get("duration_sec", 0.0) <= 0.0 and time.monotonic() < deadline:
            time.sleep(0.05)
            st_admin = admin.get("/api/status").json()
        assert st_admin["mode"] == "idle"
        assert st_admin["volume"] == 100
        assert st_admin["active_media"]["filename"] == "song.mp3"
        assert st_admin["duration_sec"] == 95.0
        assert st_admin["position_sec"] == 12.5
        assert st_admin["paused"] is False

        # 4. Guest RBAC: cannot see active_media or control/stop Admin standalone media or change volume
        st_guest = guest.get("/api/status").json()
        assert st_guest["active_media"] is None
        assert st_guest["position_sec"] == 0.0 and st_guest["duration_sec"] == 0.0
        assert guest.post("/api/playback/pause", json={"paused": True}).status_code == 403
        assert guest.post("/api/playback/seek", json={"seconds": 20.0}).status_code == 403
        assert guest.post("/api/playback/stop").status_code == 403
        assert guest.patch("/api/settings", json={"volume": 40}).status_code == 403

        # 5. Admin live volume update + pause + seek
        r_vol = admin.patch("/api/settings", json={"volume": 65, "live": True})
        assert r_vol.status_code == 200
        assert vol_calls and vol_calls[-1] == 65
        assert admin.get("/api/status").json()["volume"] == 65

        assert admin.post("/api/playback/pause", json={"paused": True}).status_code == 200
        assert pause_calls[-1] is True
        assert admin.get("/api/status").json()["paused"] is True

        assert admin.post("/api/playback/seek", json={"seconds": 33.5}).status_code == 200
        assert seek_calls[-1] == 33.5

        # 6. Admin switches directly to HDMI video with loop=True & TV audio delay applied
        assert admin.patch("/api/settings", json={"media_audio_delay_ms": -120}).status_code == 200
        r_vid = admin.post("/api/playback/media/start", json={"filename": "clip.mp4", "loop": True})
        assert r_vid.status_code == 200
        assert r_vid.json()["media"]["media_type"] == "video"
        assert r_vid.json()["media"]["loop"] is True
        assert play_calls[-1]["is_video"] is True
        assert play_calls[-1]["volume"] == 65
        assert play_calls[-1]["audio_delay_ms"] == -120

        # 7. Admin stop clears standalone media cleanly
        assert admin.post("/api/playback/stop").status_code == 200
        assert stop_calls
        st_done = admin.get("/api/status").json()
        assert st_done["mode"] == "idle"
        assert st_done["active_media"] is None

        eng.streamer.close()


def test_youtube_download_manager_and_api():
    """Verify YouTube URL/SSRF validation, yt-dlp CLI flags, MP4/MP3 background jobs,
    filename deduplication, cancellation cleanup, and strict Admin-only RBAC."""
    import os
    import threading
    from fastapi.testclient import TestClient
    from tetramanager.server import create_app
    from tetramanager.youtube_downloader import (
        YouTubeDownloadManager,
        build_ytdl_args,
        pick_unique_filename,
        sanitize_media_stem,
        validate_youtube_url,
    )

    # 1. URL validation & SSRF / flag-injection defense
    assert validate_youtube_url("https://www.youtube.com/watch?v=jNQXAC9IVRw").startswith("https://")
    assert validate_youtube_url("https://youtu.be/jNQXAC9IVRw").startswith("https://")
    assert validate_youtube_url("https://music.youtube.com/watch?v=abc123").startswith("https://")
    for bad_url in (
        "",
        "file:///etc/passwd",
        "http://127.0.0.1:8080/secret",
        "https://example.com/watch?v=123",
        "--exec=whoami",
        "https://youtube.com/",
    ):
        try:
            validate_youtube_url(bad_url)
            raise AssertionError(f"Should have rejected URL: {bad_url!r}")
        except ValueError:
            pass

    # 2. Stem sanitization & unique filename selection
    assert sanitize_media_stem("../../Bad:Name?.mp3") == "Bad_Name"
    assert sanitize_media_stem("Song Title.mp4") == "Song Title"
    args_mp4 = build_ytdl_args(["yt-dlp"], "yt-dlp", "https://youtu.be/abc", "mp4", "/tmp/%(title)s.%(ext)s", "/usr/bin/ffmpeg")
    assert "--no-simulate" in args_mp4 and "--no-playlist" in args_mp4 and "--merge-output-format" in args_mp4
    assert args_mp4[-2:] == ["--", "https://youtu.be/abc"]
    args_mp3 = build_ytdl_args(["yt-dlp"], "yt-dlp", "https://youtu.be/abc", "mp3", "/tmp/%(title)s.%(ext)s", "/usr/bin/ffmpeg")
    assert "-x" in args_mp3 and "--audio-format" in args_mp3 and "mp3" in args_mp3

    # 3. End-to-end REST API + background worker + dedup + cancel + Guest RBAC
    with tempfile.TemporaryDirectory() as tmp:
        app = create_app(base_dir=tmp, http_port=8443)
        eng = app.state.engine
        eng.security.set_ui_password("admin-password-123", enable=True)
        eng.security.set_guest_mode_enabled(True)

        assert pick_unique_filename(eng.media_dir, "Test", "mp3") == "Test.mp3"
        cancel_gate = threading.Event()
        terminated = []

        class _FakeProc:
            def __init__(self, cmd):
                self.cmd = cmd
                self._terminated = False
                self._is_slow = "slow_cancel" in cmd[-1]
                out_idx = cmd.index("-o") + 1
                self._stage_dir = os.path.dirname(cmd[out_idx])
                self._ext = "mp3" if "--audio-format" in cmd else "mp4"
                self.stdout = self._iter_lines()

            def _iter_lines(self):
                yield "TETRA_TITLE:Me at the zoo\n"
                yield "TETRA_PROG: 45.0%| 2.1MiB/s|00:03\n"
                if self._is_slow:
                    cancel_gate.wait(timeout=5.0)
                    return
                if self._ext == "mp3":
                    yield "[ExtractAudio] Destination: track.mp3\n"
                else:
                    yield "[Merger] Merging formats into mp4\n"
                out_file = os.path.join(self._stage_dir, f"Me at the zoo.{self._ext}")
                with open(out_file, "wb") as f:
                    f.write(b"FAKE_MEDIA_BYTES_" + self._ext.encode())

            def terminate(self):
                self._terminated = True
                terminated.append(True)
                cancel_gate.set()

            def kill(self):
                self.terminate()

            def wait(self, timeout=None):
                return -15 if self._terminated else 0

        app.state.yt_downloader = YouTubeDownloadManager(
            eng.media_dir,
            find_cmd_fn=lambda: (["/usr/bin/yt-dlp"], "yt-dlp"),
            find_ffmpeg_fn=lambda: "/usr/bin/ffmpeg",
            popen_fn=lambda cmd, **_kw: _FakeProc(cmd),
        )

        admin = TestClient(app)
        assert admin.post("/api/auth/login", json={"password": "admin-password-123"}).status_code == 200
        guest = TestClient(app)
        assert guest.post("/api/auth/guest").status_code == 200

        # Capabilities + validation errors
        r_cap = admin.get("/api/files/media/youtube")
        assert r_cap.status_code == 200 and r_cap.json()["available"] is True and r_cap.json()["tool"] == "yt-dlp"
        assert admin.post("/api/files/media/youtube", json={"url": "http://127.0.0.1/evil", "format": "mp4"}).status_code == 400
        assert admin.post("/api/files/media/youtube", json={"url": "https://youtu.be/jNQXAC9IVRw", "format": "wav"}).status_code == 422

        # Guest strictly blocked from all YouTube download endpoints
        assert guest.get("/api/files/media/youtube").status_code == 403
        assert guest.post("/api/files/media/youtube", json={"url": "https://youtu.be/jNQXAC9IVRw", "format": "mp4"}).status_code == 403

        def _wait_job(jid: str) -> dict:
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                j = admin.get(f"/api/files/media/youtube/{jid}").json()["job"]
                if j["status"] in ("done", "error", "cancelled"):
                    return j
                time.sleep(0.03)
            raise AssertionError(f"Job {jid} did not finish in time")

        # Download MP4 using auto YouTube title
        r_mp4 = admin.post(
            "/api/files/media/youtube",
            json={"url": "https://www.youtube.com/watch?v=jNQXAC9IVRw", "format": "mp4"},
        )
        assert r_mp4.status_code == 200
        j_mp4 = _wait_job(r_mp4.json()["job"]["id"])
        assert j_mp4["status"] == "done" and j_mp4["filename"] == "Me at the zoo.mp4"
        assert j_mp4["media_type"] == "video" and j_mp4["progress_pct"] == 100.0
        assert os.path.isfile(os.path.join(eng.media_dir, "Me at the zoo.mp4"))

        # Download MP3 with custom filename + collision deduplication
        r_mp3_1 = admin.post(
            "/api/files/media/youtube",
            json={"url": "https://youtu.be/jNQXAC9IVRw", "format": "mp3", "filename": "Party Track.mp3"},
        )
        assert r_mp3_1.status_code == 200
        j_mp3_1 = _wait_job(r_mp3_1.json()["job"]["id"])
        assert j_mp3_1["status"] == "done" and j_mp3_1["filename"] == "Party Track.mp3"
        assert j_mp3_1["media_type"] == "audio"

        r_mp3_2 = admin.post(
            "/api/files/media/youtube",
            json={"url": "https://youtu.be/jNQXAC9IVRw", "format": "mp3", "filename": "Party Track"},
        )
        assert r_mp3_2.status_code == 200
        j_mp3_2 = _wait_job(r_mp3_2.json()["job"]["id"])
        assert j_mp3_2["status"] == "done" and j_mp3_2["filename"] == "Party Track (2).mp3"

        # Listed cleanly in /api/files with zero staging/hidden artifacts
        media_names = [m["filename"] for m in admin.get("/api/files").json()["media"]]
        assert "Me at the zoo.mp4" in media_names
        assert "Party Track.mp3" in media_names
        assert "Party Track (2).mp3" in media_names
        assert not any(n.startswith(".") for n in media_names)

        # Cancel an in-progress download cleanly
        r_slow = admin.post(
            "/api/files/media/youtube",
            json={"url": "https://youtu.be/slow_cancel", "format": "mp4"},
        )
        slow_id = r_slow.json()["job"]["id"]
        time.sleep(0.08)
        assert guest.post(f"/api/files/media/youtube/{slow_id}/cancel").status_code == 403
        r_can = admin.post(f"/api/files/media/youtube/{slow_id}/cancel")
        assert r_can.status_code == 200 and r_can.json()["job"]["status"] == "cancelled"
        assert terminated, "Cancelling active download should terminate subprocess"

        eng.streamer.close()


def run_all() -> None:
    test_ai_job_queue_security_lifecycle_and_pruning()
    test_guest_ai_rate_limiter_enforces_minute_and_hour_caps()
    test_media_player_detection_and_state_clamping()
    test_x11_cursor_hider_wrapper_climb_refresh_and_xfixes_dedup()
    test_security_envelopes_ota_and_controller_telemetry()
    test_fader_reversal_continuity_and_mixed_scene_hue_sync()
    test_hue_multicast_and_offline_bulb_stall_prevention()
    test_hue_snappy_off_home_multicast_and_supersede_abort()
    test_hue_off_retries_confirm_reassert_and_state_verify()
    test_hue_slider_delta_payloads_and_zero_abort_starvation()
    test_hue_mixed_on_off_delta_groupcast_and_multi_op_no_starvation()
    test_hue_show_start_handoff_extra_confirm_and_verify()
    test_audio_output_bluetooth_profiles_calibration_and_rbac()
    test_volume_default_and_standalone_media_playback()
    test_youtube_download_manager_and_api()
    print("tests/test_jobs_media_and_sync.py OK (15 tests)")


if __name__ == "__main__":
    run_all()
