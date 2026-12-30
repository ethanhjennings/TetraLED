"""Integration tests for authenticated WebSocket RPC, CSWSH protection, Guest RBAC, and extracted routers."""

from __future__ import annotations

import tempfile
from fastapi.testclient import TestClient

from tetramanager.models import ControllerConfig, LightGroup, StripConfig, StripZone
from tetramanager.server import create_app


def _ws_rpc(ws, msg_id: str, msg_type: str, payload: dict | None = None) -> dict:
    ws.send_json({"id": msg_id, "type": msg_type, "payload": payload or {}})
    # Skip any interleaved broadcast events (status / state_changed) until matching rpc id arrives
    for _ in range(12):
        msg = ws.receive_json()
        if msg.get("id") == msg_id:
            return msg
    raise AssertionError(f"Did not receive WS RPC response for id={msg_id}")


def test_ws_auth_cswsh_and_admin_guest_rbac():
    """Verify /ws rejects unauthenticated & cross-origin CSWSH, and enforces strict Admin vs Guest RPC RBAC."""
    with tempfile.TemporaryDirectory() as tmp:
        app = create_app(base_dir=tmp)
        eng = app.state.engine
        eng.security.set_ui_password("WsAdmin!2026", enable=True)
        eng.security.set_guest_mode_enabled(True)

        # Populate public & private lights + groups
        eng.upsert_controller(ControllerConfig(
            id="ws_pub",
            name="Living Strip",
            ip="192.168.0.61",
            enabled=True,
            strips=[
                StripConfig(
                    pin=16,
                    count=20,
                    strip_type="fw1906",
                    start_channel=0,
                    zones=[
                        StripZone(name="Public Zone", start_led=0, stop_led=10, power=True, brightness=200),
                        StripZone(name="Secret Zone", start_led=10, stop_led=20, power=True, brightness=200, private=True),
                    ],
                )
            ],
        ))
        eng.upsert_controller(ControllerConfig(
            id="ws_priv",
            name="Bedroom Secret",
            ip="192.168.0.62",
            enabled=True,
            private=True,
            strips=[StripConfig(pin=16, count=10, strip_type="ws281x", start_channel=0)],
        ))
        eng.upsert_group(LightGroup(id="grp_pub", name="Public Group", members=["zone:ws_pub:0:0"]))
        eng.upsert_group(LightGroup(id="grp_priv", name="Private Group", members=["strip:ws_priv:0"], private=True))

        # 1. Unauthenticated /ws MUST be rejected (code 4401)
        from starlette.websockets import WebSocketDisconnect

        anon = TestClient(app)
        anon_code = None
        try:
            with anon.websocket_connect("/ws"):
                pass
        except WebSocketDisconnect as exc:
            anon_code = exc.code
        assert anon_code == 4401, f"Unauthenticated /ws must be rejected with 4401, got {anon_code}"

        # 2. Cross-origin CSWSH attack with valid Admin cookie MUST be rejected (code 4403)!
        admin = TestClient(app)
        assert admin.post("/api/auth/login", json={"password": "WsAdmin!2026"}).status_code == 200
        cswsh_code = None
        try:
            with admin.websocket_connect("/ws", headers={"origin": "https://evil.example.com"}):
                pass
        except WebSocketDisconnect as exc:
            cswsh_code = exc.code
        assert cswsh_code == 4403, f"Cross-origin CSWSH WebSocket must be rejected with 4403, got {cswsh_code}"

        # 3. Same-origin Admin /ws connects, receives initial status, and executes full RPC surface
        with admin.websocket_connect("/ws", headers={"origin": "http://testserver"}) as ws:
            hello = ws.receive_json()
            assert hello.get("event") == "status"
            assert "fps" in hello["data"]

            r_ping = _ws_rpc(ws, "p1", "ping")
            assert r_ping["ok"] is True

            r_sub = _ws_rpc(ws, "sub1", "preview.subscribe", {"enabled": True})
            assert r_sub["ok"] is True and r_sub["data"]["subscribed"] is True

            r_zone = _ws_rpc(ws, "z1", "zone.patch", {
                "controller_id": "ws_pub", "strip_index": 0, "zone_index": 0, "brightness": 144, "live": True,
            })
            assert r_zone["ok"] is True
            assert eng.get_config().controllers[0].strips[0].zones[0].brightness == 144

            r_grp = _ws_rpc(ws, "g1", "group.state", {"group_id": "grp_pub", "power": False})
            assert r_grp["ok"] is True and r_grp["data"]["group"]["power"] is False

            r_mp = _ws_rpc(ws, "mp1", "lights.master_power", {"power": True})
            assert r_mp["ok"] is True and r_mp["data"]["power"] is True

            r_set = _ws_rpc(ws, "s1", "settings.patch", {"power_on_ms": 380})
            assert r_set["ok"] is True and eng.get_config().power_on_ms == 380

            r_unk = _ws_rpc(ws, "u1", "totally.unknown.rpc")
            assert r_unk["ok"] is False and r_unk["status"] == 400

        # 4. Guest /ws connects, gets redacted status, can control public lights, and is BLOCKED (403) on private/admin RPCs!
        guest = TestClient(app)
        assert guest.post("/api/auth/guest").status_code == 200
        with guest.websocket_connect("/ws", headers={"origin": "http://testserver"}) as gws:
            g_hello = gws.receive_json()
            assert g_hello.get("event") == "status"

            # Public zone brightness -> ALLOWED
            r_pub = _ws_rpc(gws, "gp1", "zone.patch", {
                "controller_id": "ws_pub", "strip_index": 0, "zone_index": 0, "brightness": 180,
            })
            assert r_pub["ok"] is True

            # Private zone -> 403 BLOCKED!
            r_priv_z = _ws_rpc(gws, "gp2", "zone.patch", {
                "controller_id": "ws_pub", "strip_index": 0, "zone_index": 1, "brightness": 50,
            })
            assert r_priv_z["ok"] is False and r_priv_z["status"] == 403

            # Private controller strip -> 403 BLOCKED!
            r_priv_s = _ws_rpc(gws, "gp3", "strip.patch", {
                "controller_id": "ws_priv", "strip_index": 0, "power": False,
            })
            assert r_priv_s["ok"] is False and r_priv_s["status"] == 403

            # Guest cannot rename or edit fade timings via WS -> 403!
            r_ren = _ws_rpc(gws, "gp4", "zone.patch", {
                "controller_id": "ws_pub", "strip_index": 0, "zone_index": 0, "name": "Hacked",
            })
            assert r_ren["ok"] is False and r_ren["status"] == 403

            # Guest cannot toggle private group or edit group fade timing -> 403!
            r_pgrp = _ws_rpc(gws, "gp5", "group.state", {"group_id": "grp_priv", "power": False})
            assert r_pgrp["ok"] is False and r_pgrp["status"] == 403
            r_gtr = _ws_rpc(gws, "gp6", "group.state", {"group_id": "grp_pub", "transition": {"on_ms": 0}})
            assert r_gtr["ok"] is False and r_gtr["status"] == 403

            # Guest cannot touch studio.preview, admin settings, or seq.* -> 403!
            r_st = _ws_rpc(gws, "gp7", "studio.preview", {"active": True})
            assert r_st["ok"] is False and r_st["status"] == 403
            r_seq = _ws_rpc(gws, "gp8", "seq.stop")
            assert r_seq["ok"] is False and r_seq["status"] == 403
            r_adm_set = _ws_rpc(gws, "gp9", "settings.patch", {"power_on_ms": 100})
            assert r_adm_set["ok"] is False and r_adm_set["status"] == 403

            # Guest preview.subscribe silently stays False (never subscribes to admin binary preview)
            r_gsub = _ws_rpc(gws, "gp10", "preview.subscribe", {"enabled": True})
            assert r_gsub["ok"] is True and r_gsub["data"]["subscribed"] is False

            # Guest master_power only toggles public lights — private bedroom strip stays ON!
            r_gmp = _ws_rpc(gws, "gp11", "lights.master_power", {"power": False})
            assert r_gmp["ok"] is True
            cfg_after = eng.get_config()
            priv_ctrl = next(c for c in cfg_after.controllers if c.id == "ws_priv")
            assert priv_ctrl.enabled is True and priv_ctrl.strips[0].power is True

        eng.streamer.close()


def test_extracted_routers_admin_access_and_guest_isolation():
    """Verify domain router and toggleable feature plugin routers enforce gating + RBAC."""
    with tempfile.TemporaryDirectory() as tmp:
        app = create_app(base_dir=tmp)
        eng = app.state.engine
        eng.security.set_ui_password("RouterAdm!1", enable=True)
        eng.security.set_guest_mode_enabled(True)

        admin = TestClient(app)
        guest = TestClient(app)
        assert admin.post("/api/auth/login", json={"password": "RouterAdm!1"}).status_code == 200
        assert guest.post("/api/auth/guest").status_code == 200

        # routes_domain.py (always mounted in core)
        assert admin.get("/api/domain/status").status_code == 200
        assert guest.get("/api/domain/status").status_code == 403

        # Fresh install: feature plugins start disabled -> 404 for Admin, 403 for Guest
        assert not eng.plugins.is_enabled("effect_studio")
        assert not eng.plugins.is_enabled("sequencer")
        assert admin.get("/api/ai/ollama/status").status_code == 404
        assert admin.get("/api/ai/jobs").status_code == 404
        assert admin.get("/api/effects/custom").status_code == 404
        assert admin.get("/api/sequencer/catalog").status_code == 404
        assert admin.get("/api/sequencer/projects").status_code == 404
        assert admin.get("/api/spatial/map").status_code == 404
        assert guest.get("/api/effects/custom").status_code == 403
        assert guest.get("/api/guest/ai/status").status_code == 403

        # Enable effect_studio plugin ONLY -> Studio/AI routes live, Sequencer still 404
        assert admin.post("/api/plugins/effect_studio/enable").status_code == 200
        assert admin.get("/api/ai/ollama/status").status_code == 200
        assert admin.get("/api/ai/jobs").status_code == 200
        assert admin.get("/api/effects/custom").status_code == 200
        assert admin.get("/api/effects/studio/catalog").status_code == 200
        assert admin.get("/api/ai/config").status_code == 200
        assert guest.get("/api/ai/jobs").status_code == 403
        assert guest.get("/api/ai/ollama/status").status_code == 403
        assert guest.get("/api/guest/ai/status").status_code == 200
        assert guest.get("/api/effects/custom").status_code == 200
        assert admin.get("/api/sequencer/catalog").status_code == 404

        # Enable sequencer plugin -> Sequencer, xLights importer & Spatial 3D mapper live (Admin-only)
        assert admin.post("/api/plugins/sequencer/enable").status_code == 200
        cat_both = admin.get("/api/sequencer/catalog")
        assert cat_both.status_code == 200
        assert cat_both.json()["ai_enabled"] is True
        assert cat_both.json()["custom_effects_enabled"] is True
        assert admin.get("/api/sequencer/projects").status_code == 200
        assert admin.get("/api/sequencer/xlights/rules").status_code == 200
        assert admin.get("/api/spatial/map").status_code == 200
        assert guest.get("/api/sequencer/catalog").status_code == 403
        assert guest.get("/api/sequencer/projects").status_code == 403
        assert guest.get("/api/sequencer/xlights/rules").status_code == 403
        assert guest.get("/api/spatial/map").status_code == 403

        # Disable effect_studio while sequencer stays enabled -> Sequencer hides AI & custom effects cleanly
        assert admin.post("/api/plugins/effect_studio/disable").status_code == 200
        cat_seq_only = admin.get("/api/sequencer/catalog")
        assert cat_seq_only.status_code == 200
        body_so = cat_seq_only.json()
        assert body_so["ai_enabled"] is False
        assert body_so["custom_effects_enabled"] is False
        assert body_so["custom_effects"] == []
        assert all(e["id"] != "custom_effect" for e in body_so["effects"])
        assert admin.get("/api/effects/custom").status_code == 404
        assert guest.get("/api/effects/custom").status_code == 403

        eng.streamer.close()


def test_master_power_remembers_last_state_and_no_off_pills():
    """Verify Master Toggle OFF->ON restores last active lights while All On turns everything on, with guest privacy."""
    import os
    from tetramanager.models import HueChannelConfig, HueConfig, KasaConfig, KasaDeviceConfig

    html_path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "tetramanager",
        "static",
        "index.html",
    )
    html_src = open(html_path, "r", encoding="utf-8").read()
    assert 'data-mode="off"' not in html_src, "Off mode pill should be removed from UI"

    with tempfile.TemporaryDirectory() as tmp:
        app = create_app(base_dir=tmp)
        eng = app.state.engine
        eng.security.set_ui_password("MemAdm!1", enable=True)
        eng.security.set_guest_mode_enabled(True)

        # Two public LED strips (strip 0 ON, strip 1 OFF) + one private LED controller (ON)
        eng.upsert_controller(ControllerConfig(
            id="mp_pub",
            name="PublicLED",
            ip="192.168.0.61",
            enabled=True,
            strips=[
                StripConfig(pin=16, count=10, strip_type="ws281x", start_channel=0, power=True),
                StripConfig(pin=17, count=10, strip_type="ws281x", start_channel=30, power=False),
            ],
        ))
        eng.upsert_controller(ControllerConfig(
            id="mp_priv",
            name="PrivateLED",
            ip="192.168.0.62",
            enabled=True,
            private=True,
            strips=[StripConfig(pin=16, count=10, strip_type="ws281x", start_channel=0, power=True)],
        ))
        eng.enable_plugin("hue")
        eng.plugins.get("hue").update_config(HueConfig(
            enabled=True,
            bridge_ip="192.168.0.245",
            username="u",
            client_key="0" * 32,
            area_id="a1",
            channels=[
                HueChannelConfig(channel_id=0, name="HueOn", light_id="l0", power=True),
                HueChannelConfig(channel_id=1, name="HueOff", light_id="l1", power=False),
                HueChannelConfig(channel_id=2, name="HuePriv", light_id="l2", power=True, private=True),
            ],
        ).model_dump())
        eng.enable_plugin("kasa")
        eng.plugins.get("kasa").update_config(KasaConfig(
            enabled=True,
            devices=[
                KasaDeviceConfig(id="k_on", name="KasaOn", ip="192.168.0.81", power=True),
                KasaDeviceConfig(id="k_off", name="KasaOff", ip="192.168.0.82", power=False),
            ],
        ).model_dump())

        admin = TestClient(app)
        guest = TestClient(app)
        assert admin.post("/api/auth/login", json={"password": "MemAdm!1"}).status_code == 200
        assert guest.post("/api/auth/guest").status_code == 200

        # 1. Admin Master OFF snapshots mixed ON/OFF states (and double-OFF preserves memory!)
        r_off = admin.post("/api/lights/master-power", json={"power": False})
        assert r_off.status_code == 200
        mem = r_off.json()["config"]["master_power_memory"]
        assert mem["strip:mp_pub:0"] is True and mem["strip:mp_pub:1"] is False
        assert mem["strip:mp_priv:0"] is True
        assert mem["hue:0"] is True and mem["hue:1"] is False and mem["hue:2"] is True
        assert mem["kasa:k_on"] is True and mem["kasa:k_off"] is False

        # Second OFF while already off MUST NOT wipe remembered ON lights!
        r_off2 = admin.post("/api/lights/master-power", json={"power": False})
        assert r_off2.json()["config"]["master_power_memory"]["strip:mp_pub:0"] is True

        # Guest config MUST NOT see private keys in master_power_memory
        g_cfg = guest.get("/api/config").json()
        assert "strip:mp_priv:0" not in g_cfg["master_power_memory"]
        assert "hue:2" not in g_cfg["master_power_memory"]
        assert g_cfg["master_power_memory"]["strip:mp_pub:0"] is True

        # 2. Admin Master Toggle ON (restore_last=True) restores ONLY the lights that were ON!
        r_res = admin.post("/api/lights/master-power", json={"power": True, "restore_last": True})
        assert r_res.status_code == 200
        cfg_after = eng.get_config()
        c_pub = next(c for c in cfg_after.controllers if c.id == "mp_pub")
        c_priv = next(c for c in cfg_after.controllers if c.id == "mp_priv")
        assert c_pub.enabled is True and c_pub.strips[0].power is True and c_pub.strips[1].power is False
        assert c_priv.enabled is True and c_priv.strips[0].power is True
        hue_chs = {c.channel_id: c.power for c in eng.plugins.get("hue").config.channels}
        assert hue_chs == {0: True, 1: False, 2: True}
        kasa_devs = {d.id: d.power for d in eng.plugins.get("kasa").config.devices}
        assert kasa_devs == {"k_on": True, "k_off": False}

        # 3. Guest Master OFF -> Guest Master Toggle ON restores public lights while leaving private lights untouched!
        assert guest.post("/api/lights/master-power", json={"power": False}).status_code == 200
        assert next(c for c in eng.get_config().controllers if c.id == "mp_priv").enabled is True
        assert eng.plugins.get("hue").config.channels[2].power is True
        assert guest.post("/api/lights/master-power", json={"power": True, "restore_last": True}).status_code == 200
        c_pub2 = next(c for c in eng.get_config().controllers if c.id == "mp_pub")
        assert c_pub2.strips[0].power is True and c_pub2.strips[1].power is False
        assert eng.plugins.get("hue").config.channels[0].power is True
        assert eng.plugins.get("hue").config.channels[1].power is False

        # 4. "All On" button (restore_last=False) turns EVERY visible light ON!
        assert admin.post("/api/lights/master-power", json={"power": True, "restore_last": False}).status_code == 200
        c_pub3 = next(c for c in eng.get_config().controllers if c.id == "mp_pub")
        assert c_pub3.strips[0].power is True and c_pub3.strips[1].power is True
        assert all(c.power for c in eng.plugins.get("hue").config.channels)
        assert all(d.power for d in eng.plugins.get("kasa").config.devices)

        # 5. Empty memory fallback: Master Toggle ON with empty memory turns all visible lights ON
        eng.set_master_power(False)
        with eng._cfg_lock:
            eng.config.master_power_memory = {}
        eng.set_master_power(True, restore_last=True)
        c_pub4 = next(c for c in eng.get_config().controllers if c.id == "mp_pub")
        assert c_pub4.strips[0].power is True and c_pub4.strips[1].power is True

        eng.streamer.close()


def test_guest_effects_and_reset_overrides():
    """Verify Guest Mode can apply solid/gradient/palette/layered effects, reset public overrides only, and keep private overrides intact."""
    import json
    import shutil
    import subprocess
    from pathlib import Path

    from tetramanager.effects import render_color_fx_samples
    from tetramanager.models import ColorFxConfig, EffectOverride

    with tempfile.TemporaryDirectory() as tmp:
        app = create_app(base_dir=tmp)
        eng = app.state.engine
        eng.security.set_ui_password("GuestFx!2026", enable=True)
        eng.security.set_guest_mode_enabled(True)

        eng.upsert_controller(ControllerConfig(
            id="gfx_c",
            name="Living",
            ip="192.168.0.63",
            enabled=True,
            strips=[
                StripConfig(
                    pin=16,
                    count=10,
                    strip_type="ws281x",
                    start_channel=0,
                    effect=EffectOverride(mode="warm_white_shimmer"),
                ),
            ],
        ))
        eng.upsert_group(LightGroup(
            id="gfx_pub",
            name="Main Room",
            members=["strip:gfx_c:0"],
            effect=EffectOverride(mode="warm_white_shimmer"),
        ))
        eng.upsert_group(LightGroup(
            id="gfx_priv",
            name="Bedroom",
            members=[],
            private=True,
            visibility="private",
            effect=EffectOverride(mode="warm_white_shimmer"),
        ))

        guest = TestClient(app)
        assert guest.post("/api/auth/guest").status_code == 200

        # 1. Guest can set solid, gradient pattern, discrete palette pattern, and color fx
        for body in (
            {"idle_mode": "solid", "solid_color": [238, 0, 138]},
            {"idle_mode": "pattern", "color_fx": {"source_kind": "gradient", "palette_id": "berry", "stops": [], "colors": []}},
            {"idle_mode": "pattern", "color_fx": {"source_kind": "palette", "palette_id": "pal_pastel", "stops": [], "colors": []}},
            {"idle_mode": "pattern", "color_fx": {
                "source_kind": "gradient",
                "palette_id": "custom",
                "stops": [{"pos": 0.0, "color": [0, 0, 255]}, {"pos": 1.0, "color": [0, 0, 255]}],
            }},
            {"idle_mode": "twinkle", "color_fx": {"source_kind": "palette", "palette_id": "custom", "colors": [[255, 0, 128], [0, 255, 255]]}},
        ):
            r = guest.patch("/api/settings", json=body)
            assert r.status_code == 200, (body, r.status_code, r.text)

        # Inline custom gradient/palette renders exact colors (unlike an unsynced cp_* id)
        cfg_inline = ColorFxConfig(
            source_kind="gradient",
            palette_id="custom",
            stops=[{"pos": 0.0, "color": [0, 0, 255]}, {"pos": 1.0, "color": [0, 0, 255]}],
        )
        px = render_color_fx_samples(2, "pattern", 0.0, cfg_inline)[0]
        assert px[0] < 0.05 and px[1] < 0.05 and px[2] > 0.95, f"Expected pure blue inline gradient, got {px}"

        # 2. Server custom_colors / custom_palettes remain protected from guest mutation
        assert guest.patch("/api/settings", json={"custom_colors": ["#ff0088"]}).status_code == 403
        assert guest.patch("/api/settings", json={"custom_palettes": []}).status_code == 403

        # 3. Reset overrides clears public group & strip overrides while preserving private Bedroom override
        assert guest.post("/api/effects/reset-overrides").status_code == 200
        cfg = eng.get_config()
        g_pub = next(g for g in cfg.groups if g.id == "gfx_pub")
        g_priv = next(g for g in cfg.groups if g.id == "gfx_priv")
        assert g_pub.effect is None
        assert cfg.controllers[0].strips[0].effect is None
        assert g_priv.effect is not None and g_priv.effect.mode == "warm_white_shimmer"

        # 4. WS RPC accepts solid/gradient/palette and blocks custom_palettes
        with guest.websocket_connect("/ws", headers={"origin": "http://testserver"}) as gws:
            gws.receive_json()
            assert _ws_rpc(gws, "g_sol", "settings.patch", {"idle_mode": "solid", "solid_color": [255, 20, 147]})["ok"] is True
            assert _ws_rpc(gws, "g_pat", "group.state", {
                "group_id": "gfx_pub",
                "effect": {"mode": "pattern", "color_fx": {"source_kind": "palette", "palette_id": "pal_neon"}},
                "apply_to_members": True,
            })["ok"] is True
            assert _ws_rpc(gws, "g_cp", "settings.patch", {"custom_palettes": []})["status"] == 403

        eng.streamer.close()

    # 5. JS TetraColor guest-mode local palette merging & inline-for-send guard
    node_bin = shutil.which("node")
    if node_bin:
        cp_path = Path(__file__).resolve().parent.parent / "tetramanager" / "static" / "color_picker.js"
        script = r"""
const fs = require("fs");
const vm = require("vm");
const store = new Map();
const toasts = [];
const sandbox = {
  window: {},
  document: { addEventListener() {} },
  localStorage: {
    getItem: (k) => (store.has(k) ? store.get(k) : null),
    setItem: (k, v) => store.set(k, String(v)),
    removeItem: (k) => store.delete(k),
  },
  console,
  Math,
  JSON,
  Set,
  Map,
  Array,
  Object,
  String,
  Number,
  Boolean,
  RegExp,
  parseInt,
  parseFloat,
  isFinite,
};
vm.runInNewContext(fs.readFileSync(process.argv[1], "utf8"), sandbox);
const tc = sandbox.window.TetraColor;
const srvPalettes = [
  { id: "cp_srv", name: "Admin Grad", kind: "gradient", stops: [{ pos: 0, color: [10, 20, 30] }, { pos: 1, color: [40, 50, 60] }] },
];
tc.setPersistenceCallbacks({
  getServerColors: () => ["#112233"],
  getServerPalettes: () => srvPalettes,
  canSyncServer: () => false,
  toast: (m) => toasts.push(m),
});
// Guest saves a local palette while server palettes exist -> both visible, local marked localOnly, server marked serverOnly
const savedG = tc.savePalette("Mom Pink", [{ pos: 0, color: [255, 0, 128] }, { pos: 1, color: [255, 180, 220] }], "gradient");
const savedP = tc.savePalette("Mom Dots", [[255, 0, 128], [255, 255, 255]], "palette");
const allSaved = tc.getSavedPalettes();
const hasLocal = allSaved.some((p) => p.id === savedG.id && p.localOnly === true);
const hasLocalPal = allSaved.some((p) => p.id === savedP.id && p.localOnly === true && p.kind === "palette");
const hasSrv = allSaved.some((p) => p.id === "cp_srv" && p.serverOnly === true);
const hasJills = tc.BUILTIN_DISCRETE_PALETTES.some((p) => p.id === "pal_jills" && p.name === "Jill's Palette");
const jillsSynced = tc.isServerSyncedSource("pal_jills");
const pal90s = tc.BUILTIN_DISCRETE_PALETTES.find((p) => p.id === "pal_90s_mini" && p.name === "90s Mini Lights");
const grad90s = tc.BUILTIN_PALETTES.find((p) => p.id === "vintage_90s_mini" && p.name === "90s Mini Lights");
const synced90s = tc.isServerSyncedSource("pal_90s_mini") && tc.isServerSyncedSource("vintage_90s_mini");
// Guest cannot modify/delete admin server palette
const canModSrv = tc.canModifySavedPalette("cp_srv");
const canModLoc = tc.canModifySavedPalette(savedG.id);
const updSrv = tc.updateSavedPalette("cp_srv", [{ pos: 0, color: [0, 0, 0] }], "gradient");
// inlineLocalSourcesForSend converts local-only IDs to custom + inline stops/colors, keeps built-in & server IDs linked
const sentLocal = tc.inlineLocalSourcesForSend({
  source_kind: "gradient",
  palette_id: savedG.id,
  stops: [],
  colors: [],
  layers: [
    { source_kind: "gradient", palette_id: savedG.id, linked: true, stops: [], colors: [] },
    { source_kind: "palette", palette_id: savedP.id, linked: true, stops: [], colors: [] },
    { source_kind: "gradient", palette_id: "cp_srv", linked: true, stops: [], colors: [] },
    { source_kind: "palette", palette_id: "pal_neon", linked: true, stops: [], colors: [] },
  ],
});
store.set("tetra_saved_colors", JSON.stringify(["#ff2a85"]));
const savedCols = tc.getSavedColors();
const res = { savedG, savedP, hasLocal, hasLocalPal, hasSrv, hasJills, jillsSynced, pal90s, grad90s, synced90s, canModSrv, canModLoc, updSrv, sentLocal, savedCols };
process.stdout.write(JSON.stringify(res));
"""
        proc = subprocess.run([node_bin, "-e", script, str(cp_path)], capture_output=True, text=True)
        assert proc.returncode == 0, f"node failed: {proc.stderr}"
        out = json.loads(proc.stdout)
        from tetramanager.effects import BUILTIN_PALETTES
        from tetramanager.patterns import BUILTIN_DISCRETE_PALETTES
        assert "pal_jills" in BUILTIN_DISCRETE_PALETTES and BUILTIN_DISCRETE_PALETTES["pal_jills"][0] == "Jill's Palette"
        assert "pal_90s_mini" in BUILTIN_DISCRETE_PALETTES and BUILTIN_DISCRETE_PALETTES["pal_90s_mini"][0] == "90s Mini Lights"
        assert "vintage_90s_mini" in BUILTIN_PALETTES and BUILTIN_PALETTES["vintage_90s_mini"][0] == "90s Mini Lights"
        assert [list(c) for c in BUILTIN_DISCRETE_PALETTES["pal_90s_mini"][1]] == out["pal90s"]["colors"]
        assert [list(c) for _, c in BUILTIN_PALETTES["vintage_90s_mini"][1]] == [s["color"] for s in out["grad90s"]["stops"]]
        assert len(out["pal90s"]["colors"]) == 5 and out["grad90s"]["stops"][0]["color"] == out["grad90s"]["stops"][-1]["color"]
        assert out["synced90s"] is True
        assert out["hasJills"] is True and out["jillsSynced"] is True
        assert out["hasLocal"] is True and out["hasLocalPal"] is True and out["hasSrv"] is True
        assert out["canModSrv"] is False and out["canModLoc"] is True and out["updSrv"] is None
        assert out["sentLocal"]["palette_id"] == "custom"
        assert len(out["sentLocal"]["stops"]) == 2 and out["sentLocal"]["stops"][0]["color"] == [255, 0, 128]
        assert out["sentLocal"]["layers"][0]["palette_id"] == "custom" and out["sentLocal"]["layers"][0]["linked"] is False
        assert out["sentLocal"]["layers"][1]["palette_id"] == "custom" and out["sentLocal"]["layers"][1]["linked"] is False
        assert out["sentLocal"]["layers"][1]["colors"] == [[255, 0, 128], [255, 255, 255]]
        assert out["sentLocal"]["layers"][2]["palette_id"] == "cp_srv" and out["sentLocal"]["layers"][2]["linked"] is True
        assert out["sentLocal"]["layers"][3]["palette_id"] == "pal_neon" and out["sentLocal"]["layers"][3]["linked"] is True
        assert "#ff2a85" in out["savedCols"] and "#112233" in out["savedCols"]


def run_all() -> None:
    test_ws_auth_cswsh_and_admin_guest_rbac()
    test_extracted_routers_admin_access_and_guest_isolation()
    test_master_power_remembers_last_state_and_no_off_pills()
    test_guest_effects_and_reset_overrides()
    print("tests/test_ws_rpc_and_api_integration.py OK (4 tests)")


if __name__ == "__main__":
    run_all()
