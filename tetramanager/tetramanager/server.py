"""FastAPI Web Server & REST API for TetraManager (TetraLED)."""

from __future__ import annotations

import asyncio
import logging
import os
import re
import uuid
from contextlib import asynccontextmanager
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, File, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .engine import ShowEngine
from .fseq import inspect_fseq, parse_xlights_networks_xml
from .hue_streamer import (
    discover_hue_bridges,
    list_hue_entertainment_areas,
    pair_hue_bridge,
)
from .media_player import detect_media_type
from .models import (
    ControllerConfig,
    EffectOverride,
    HueChannelConfig,
    LightGroup,
    ShowItem,
    StripConfig,
)
from .security import (
    NodeKeyBundle,
    SESSION_COOKIE_NAME,
    SESSION_TTL_SEC,
    VALID_SEC_MODES,
    derive_fleet_key,
    derive_node_key,
    list_usb_serial_ports,
    normalize_mac,
    probe_usb_node,
    provision_usb_node,
)

logger = logging.getLogger(__name__)


def _safe_filename(name: str) -> str:
    """Sanitize a newly uploaded or renamed filename while keeping readable punctuation like ()."""
    base = os.path.basename((name or "").replace("\\", "/")).strip()
    base = re.sub(r'[/\\:*?"<>|\x00-\x1f]', "_", base)
    if not base or base in (".", ".."):
        raise HTTPException(status_code=400, detail="Invalid filename")
    return base


def _existing_filename(name: str, base_dir: str) -> str:
    """Validate a path-parameter filename without mangling characters that already exist on disk."""
    raw = (name or "").strip()
    if not raw or raw in (".", "..") or "/" in raw or "\\" in raw or "\x00" in raw:
        raise HTTPException(status_code=400, detail="Invalid filename")
    full = os.path.realpath(os.path.join(base_dir, raw))
    root = os.path.realpath(base_dir)
    if os.path.dirname(full) != root:
        raise HTTPException(status_code=400, detail="Invalid filename")
    return raw


class PlayRequest(BaseModel):
    show_id: str
    loop: bool = False


class PauseRequest(BaseModel):
    paused: bool


class SeekRequest(BaseModel):
    seconds: float


class ShowAvOffsetRequest(BaseModel):
    av_offset_ms: int


class ShowFseqUpdateRequest(BaseModel):
    fseq_file: str


class ShowProgressUpdateRequest(BaseModel):
    progress: str


class FseqRenameRequest(BaseModel):
    new_filename: str


class PowerRequest(BaseModel):
    enabled: bool


class BrightnessRequest(BaseModel):
    brightness: int


class StripStatePatch(BaseModel):
    power: Optional[bool] = None
    brightness: Optional[int] = None
    name: Optional[str] = None
    effect: Optional[EffectOverride] = None
    clear_effect: bool = False
    private: Optional[bool] = None


class GroupStatePatch(BaseModel):
    power: Optional[bool] = None
    brightness: Optional[int] = None
    effect: Optional[EffectOverride] = None
    clear_effect: bool = False
    apply_to_members: bool = False


class SceneCaptureRequest(BaseModel):
    id: str = ""
    name: str
    accent_color: str = "#f5b95b"
    include_global_brightness: bool = True
    private: Optional[bool] = None


class SceneMetaPatch(BaseModel):
    name: Optional[str] = None
    accent_color: Optional[str] = None
    private: Optional[bool] = None


class StripPreviewRequest(BaseModel):
    active: bool = True
    strips: Optional[List[StripConfig]] = None
    highlight_strip: int = -1
    highlight_zone: int = -1
    duration_sec: float = 30.0


class HuePairRequest(BaseModel):
    bridge_ip: str


class HueConfigUpdate(BaseModel):
    enabled: Optional[bool] = None
    bridge_ip: Optional[str] = None
    area_id: Optional[str] = None
    area_name: Optional[str] = None
    fseq_start_channel: Optional[int] = None
    fseq_mode: Optional[str] = None
    latency_offset_ms: Optional[int] = None
    max_fps: Optional[int] = None
    smoothing_ms: Optional[int] = None
    native_static_idle: Optional[bool] = None
    channels: Optional[List[HueChannelConfig]] = None


class UiLoginRequest(BaseModel):
    password: str
    remember: bool = True


class UiAuthConfigRequest(BaseModel):
    enabled: bool
    password: Optional[str] = None
    guest_mode_enabled: Optional[bool] = None


class FleetSecurityRequest(BaseModel):
    password: Optional[str] = None
    default_mode: Optional[str] = None
    strict_discovery: Optional[bool] = None
    ddp_bridge_enabled: Optional[bool] = None
    ddp_bridge_allowed_ips: Optional[List[str]] = None
    rotate_online_nodes: bool = True
    clear_prev_key: bool = False


class NodeSecurityRequest(BaseModel):
    sec_mode: str = "encrypted"
    reset: bool = False
    old_password: Optional[str] = None


class PairAllNodesRequest(BaseModel):
    sec_mode: Optional[str] = None
    only_unpaired: bool = False


class DeriveNodeKeyRequest(BaseModel):
    mac: str


class UsbProbeRequest(BaseModel):
    port: str
    baud: int = 115200


class UsbProvisionRequest(BaseModel):
    port: str
    node_name: str = ""
    wifi_ssid: str = ""
    wifi_pass: str = ""
    pi_host: str = ""
    apply_fleet_security: bool = True
    sec_mode: str = "encrypted"
    reset_security: bool = False
    identify: bool = False
    baud: int = 115200


def create_app(base_dir: str, http_port: int = 8080) -> FastAPI:
    engine = ShowEngine(base_dir=base_dir, http_port=http_port)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        engine.start()
        try:
            yield
        finally:
            engine.stop()

    app = FastAPI(
        title="TetraManager — TetraLED",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.engine = engine

    # Minimal, self-contained Login Page served at GET / when UI Lock is enabled & unauthenticated.
    # Contains ZERO dashboard markup, ZERO API schema, ZERO JS/CSS bundle access!
    def _render_locked_login_html(guest_enabled: bool) -> str:
        guest_block = (
            """
    <div class="divider"><span>or</span></div>
    <button id="btnGuest" type="button" class="btn-guest">Guest Mode</button>
    <div class="guest-hint">Control live lights, brightness, effects &amp; scenes without changing settings.</div>"""
            if guest_enabled
            else ""
        )
        guest_js = (
            """
    document.getElementById("btnGuest")?.addEventListener("click", async () => {
      const btn = document.getElementById("btnGuest");
      const err = document.getElementById("err");
      err.style.display = "none";
      btn.disabled = true;
      try {
        const r = await fetch("/api/auth/guest", { method: "POST" });
        const d = await r.json().catch(() => ({}));
        if (!r.ok) {
          err.textContent = d.detail || "Guest mode unavailable";
          err.style.display = "block";
          btn.disabled = false;
          return;
        }
        window.location.replace("/");
      } catch (ex) {
        err.textContent = "Connection failed";
        err.style.display = "block";
        btn.disabled = false;
      }
    });"""
            if guest_enabled
            else ""
        )
        return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Sign In · TetraManager</title>
  <style>
    :root {{ --bg:#0b0d14; --panel:#141824; --border:#252c40; --text:#eef2ff; --muted:#8c96b2; --accent:#f5b95b; --cyan:#38e4ff; }}
    * {{ box-sizing:border-box; }}
    body {{ margin:0; min-height:100vh; display:flex; align-items:center; justify-content:center; padding:16px;
           background:radial-gradient(circle at top, #171d2e 0%, var(--bg) 62%); color:var(--text);
           font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif; }}
    .card {{ width:100%; max-width:380px; background:var(--panel); border:1px solid var(--border);
            border-radius:14px; padding:26px; box-shadow:0 24px 64px rgba(0,0,0,.6); }}
    .brand {{ display:flex; align-items:center; gap:11px; margin-bottom:18px; }}
    .dot {{ width:14px; height:14px; border-radius:50%; background:linear-gradient(135deg,var(--accent),var(--cyan));
           box-shadow:0 0 14px rgba(245,185,91,.6); flex-shrink:0; }}
    h1 {{ margin:0; font-size:1.22rem; font-weight:700; }}
    .sub {{ color:var(--muted); font-size:.82rem; margin-top:2px; }}
    label {{ display:flex; flex-direction:column; gap:6px; font-size:.82rem; color:var(--muted); margin-bottom:13px; }}
    input[type=password] {{ width:100%; background:#0e121b; color:var(--text); border:1px solid var(--border);
                           border-radius:9px; padding:10px 12px; font-size:.94rem; outline:none; }}
    input[type=password]:focus {{ border-color:var(--cyan); }}
    .chk {{ flex-direction:row; align-items:center; gap:8px; cursor:pointer; }}
    .chk input {{ width:auto; margin:0; }}
    button {{ width:100%; padding:10px 14px; border-radius:9px; border:none; cursor:pointer; font-size:.92rem;
             font-weight:600; background:linear-gradient(135deg,#f5b95b,#e69a38); color:#12151e; }}
    button:disabled {{ opacity:.6; cursor:default; }}
    .divider {{ display:flex; align-items:center; gap:10px; margin:16px 0 12px; color:var(--muted); font-size:.76rem; }}
    .divider::before, .divider::after {{ content:""; flex:1; height:1px; background:var(--border); }}
    .btn-guest {{ background:#1a2033; color:var(--cyan); border:1px solid rgba(56,228,255,.38); }}
    .btn-guest:hover:not(:disabled) {{ background:rgba(56,228,255,.12); border-color:var(--cyan); }}
    .guest-hint {{ text-align:center; color:var(--muted); font-size:.75rem; margin-top:8px; line-height:1.35; }}
    .err {{ display:none; background:rgba(255,92,114,.14); border:1px solid rgba(255,92,114,.45); color:#ff8c9d;
           border-radius:8px; padding:8px 10px; font-size:.8rem; margin-bottom:12px; }}
  </style>
</head>
<body>
  <div class="card">
    <div class="brand">
      <span class="dot"></span>
      <div>
        <h1>TetraManager</h1>
        <div class="sub">Sign in to unlock admin controls</div>
      </div>
    </div>
    <form id="f">
      <label>Admin Password
        <input id="pw" type="password" required autofocus autocomplete="current-password" placeholder="Enter password" />
      </label>
      <label class="chk">
        <input id="rem" type="checkbox" checked />
        <span>Keep me signed in on this browser (30 days)</span>
      </label>
      <div id="err" class="err"></div>
      <button id="btn" type="submit">Unlock</button>
    </form>{guest_block}
  </div>
  <script>
    document.getElementById("f").addEventListener("submit", async (e) => {{
      e.preventDefault();
      const btn = document.getElementById("btn");
      const err = document.getElementById("err");
      err.style.display = "none";
      btn.disabled = true;
      try {{
        const r = await fetch("/api/auth/login", {{
          method: "POST",
          headers: {{"Content-Type": "application/json"}},
          body: JSON.stringify({{password: document.getElementById("pw").value, remember: document.getElementById("rem").checked}})
        }});
        const d = await r.json().catch(() => ({{}}));
        if (!r.ok) {{
          err.textContent = d.detail || "Incorrect password";
          err.style.display = "block";
          btn.disabled = false;
          return;
        }}
        window.location.replace("/");
      }} catch (ex) {{
        err.textContent = "Connection failed";
        err.style.display = "block";
        btn.disabled = false;
      }}
    }});{guest_js}
  </script>
</body>
</html>"""

    # Strict default-deny allowlist for Guest Mode: live lighting & playback controls ONLY!
    GUEST_GET_PATHS = {
        "/",
        "/api/auth/status",
        "/api/status",
        "/api/config",
        "/api/controllers",
        "/api/hue/status",
        "/api/scenes",
        "/api/groups",
        "/api/shows",
    }
    GUEST_POST_PATHS = {
        "/api/auth/login",
        "/api/auth/guest",
        "/api/auth/logout",
        "/api/effects/reset-overrides",
        "/api/playback/start",
        "/api/playback/stop",
        "/api/playback/pause",
        "/api/playback/seek",
    }
    GUEST_POST_PATTERNS = (
        re.compile(r"^/api/scenes/[^/]+/activate$"),
        re.compile(r"^/api/controllers/[^/]+/power$"),
    )
    GUEST_PATCH_PATTERNS = (
        re.compile(r"^/api/settings$"),
        re.compile(r"^/api/groups/[^/]+/state$"),
        re.compile(r"^/api/controllers/[^/]+/brightness$"),
        re.compile(r"^/api/controllers/[^/]+/strips/\d+$"),
        re.compile(r"^/api/controllers/[^/]+/strips/\d+/zones/\d+$"),
        re.compile(r"^/api/hue/channels/\d+$"),
    )
    GUEST_ALLOWED_SETTINGS_KEYS = {
        "global_brightness",
        "idle_mode",
        "solid_color",
        "test_speed",
        "warm_white",
        "shimmer",
    }

    def _is_guest_route_allowed(method: str, path: str) -> bool:
        m = method.upper()
        if m == "GET":
            return path in GUEST_GET_PATHS or path.startswith("/static/")
        if m == "POST":
            return path in GUEST_POST_PATHS or any(p.match(path) for p in GUEST_POST_PATTERNS)
        if m == "PATCH":
            return any(p.match(path) for p in GUEST_PATCH_PATTERNS)
        return False

    def _get_request_role(request: Request) -> Optional[str]:
        if not engine.security.is_ui_auth_enabled():
            return "admin"
        auth_hdr = request.headers.get("authorization", "")
        if auth_hdr.lower().startswith("bearer "):
            if engine.security.verify_bearer_token(auth_hdr[7:].strip()):
                return "admin"
        cookie = request.cookies.get(SESSION_COOKIE_NAME, "")
        if cookie:
            return engine.security.verify_session_role(cookie)
        return None

    def _use_secure_cookie(request: Request) -> bool:
        return request.url.scheme == "https" or bool(engine.security.get_ssl_info().get("enabled"))

    @app.middleware("http")
    async def security_middleware(request: Request, call_next):
        path = request.url.path
        is_https = _use_secure_cookie(request)
        role = _get_request_role(request)
        request.state.auth_role = role or "none"

        if engine.security.is_ui_auth_enabled():
            if role is None:
                # Strict zero-leak gate for unauthenticated visitors
                if path == "/" and request.method == "GET":
                    html = _render_locked_login_html(engine.security.is_guest_mode_enabled())
                    resp = HTMLResponse(content=html, status_code=200)
                    resp.headers["Cache-Control"] = "no-store"
                    resp.headers["X-Content-Type-Options"] = "nosniff"
                    resp.headers["X-Frame-Options"] = "DENY"
                    resp.headers["Referrer-Policy"] = "no-referrer"
                    if is_https:
                        resp.headers["Strict-Transport-Security"] = "max-age=31536000"
                    return resp
                if path not in ("/api/auth/status", "/api/auth/login", "/api/auth/guest", "/api/auth/logout"):
                    resp = JSONResponse(
                        status_code=401,
                        content={"detail": "Authentication required", "auth_required": True},
                        headers={
                            "X-Content-Type-Options": "nosniff",
                            "X-Frame-Options": "DENY",
                            "Cache-Control": "no-store",
                        },
                    )
                    if is_https:
                        resp.headers["Strict-Transport-Security"] = "max-age=31536000"
                    return resp
            elif role == "guest":
                if not _is_guest_route_allowed(request.method, path):
                    resp = JSONResponse(
                        status_code=403,
                        content={
                            "detail": "Guest Mode cannot edit settings, groups, scenes, nodes, or shows. Sign in as Admin.",
                            "guest_blocked": True,
                        },
                        headers={
                            "X-Content-Type-Options": "nosniff",
                            "X-Frame-Options": "DENY",
                            "Cache-Control": "no-store",
                        },
                    )
                    if is_https:
                        resp.headers["Strict-Transport-Security"] = "max-age=31536000"
                    return resp

        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault("Cache-Control", "no-store")
        if is_https:
            response.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
        return response

    static_dir = os.path.join(os.path.dirname(__file__), "static")
    app.mount("/static", StaticFiles(directory=static_dir), name="static")

    @app.get("/")
    async def index():
        return FileResponse(os.path.join(static_dir, "index.html"))

    # ------------------------------------------------------------------
    # Web UI Authentication (Admin Session Cookie, Guest Session Cookie, Bearer Token)
    # ------------------------------------------------------------------
    @app.get("/api/auth/status")
    async def auth_status(request: Request):
        pub = engine.security.get_public_status()
        role = _get_request_role(request)
        return {
            "ui_auth_enabled": pub["ui_auth_enabled"],
            "guest_mode_enabled": pub["guest_mode_enabled"],
            "authenticated": role is not None,
            "role": role or "none",
        }

    @app.post("/api/auth/login")
    async def auth_login(req: UiLoginRequest, request: Request, response: Response):
        if not engine.security.is_ui_auth_enabled():
            return {"ok": True, "authenticated": True, "role": "admin"}
        client_ip = request.client.host if request.client else "unknown"
        ok, rate_limited = engine.security.verify_ui_login(req.password, client_ip)
        if rate_limited:
            raise HTTPException(status_code=429, detail="Too many failed login attempts. Wait 60 seconds.")
        if not ok:
            raise HTTPException(status_code=401, detail="Incorrect password")
        ttl = SESSION_TTL_SEC if req.remember else 12 * 3600
        cookie_val = engine.security.create_session_cookie(ttl_sec=ttl, role="admin")
        response.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=cookie_val,
            max_age=ttl,
            httponly=True,
            secure=_use_secure_cookie(request),
            samesite="strict",
            path="/",
        )
        return {"ok": True, "authenticated": True, "role": "admin"}

    @app.post("/api/auth/guest")
    async def auth_guest(request: Request, response: Response):
        if not engine.security.is_ui_auth_enabled():
            return {"ok": True, "authenticated": True, "role": "admin"}
        if not engine.security.is_guest_mode_enabled():
            raise HTTPException(status_code=403, detail="Guest Mode is disabled")
        ttl = 24 * 3600
        cookie_val = engine.security.create_session_cookie(ttl_sec=ttl, role="guest")
        response.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=cookie_val,
            max_age=ttl,
            httponly=True,
            secure=_use_secure_cookie(request),
            samesite="strict",
            path="/",
        )
        return {"ok": True, "authenticated": True, "role": "guest"}

    @app.post("/api/auth/logout")
    async def auth_logout(response: Response):
        response.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
        return {"ok": True, "authenticated": False, "role": "none"}

    # ------------------------------------------------------------------
    # Fleet & Node Security + Hardware Diagnostics + Pi USB Provisioning
    # ------------------------------------------------------------------
    def _build_security_summary() -> Dict[str, Any]:
        pub = engine.security.get_public_status()
        cfg = engine.get_config()
        telem_map = engine.controllers.get_telemetry_map()
        counts = {
            "total": len(cfg.controllers),
            "online": 0,
            "encrypted": 0,
            "auth": 0,
            "open": 0,
            "legacy": 0,
            "mismatch": 0,
        }
        nodes_sec = []
        for c in cfg.controllers:
            t = telem_map.get(c.id)
            online = bool(t and t.online)
            if online:
                counts["online"] += 1
            fw = t.fw if t else ""
            is_legacy = False
            if fw:
                try:
                    parts = [int(p) for p in fw.split(".")[:2]]
                    is_legacy = tuple(parts) < (1, 5)
                except ValueError:
                    is_legacy = True
            sec_mode = t.sec_mode if t else c.security_mode
            sec_paired = bool(t.sec_paired) if t else (c.security_mode != "open")
            key_match = t.key_match if t else None
            if is_legacy:
                counts["legacy"] += 1
            elif sec_paired and key_match is False:
                counts["mismatch"] += 1
            elif sec_mode == "encrypted" and sec_paired:
                counts["encrypted"] += 1
            elif sec_mode == "auth" and sec_paired:
                counts["auth"] += 1
            else:
                counts["open"] += 1
            nodes_sec.append(
                {
                    "id": c.id,
                    "name": c.name,
                    "ip": c.ip,
                    "online": online,
                    "fw": fw,
                    "legacy": is_legacy,
                    "config_mode": c.security_mode,
                    "sec_mode": sec_mode,
                    "sec_paired": sec_paired,
                    "key_fp": t.key_fp if t else "",
                    "key_match": key_match,
                    "disc_verified": bool(t.disc_verified) if t else False,
                    "sec_http_err": t.sec_http_err if t else 0,
                    "sec_ddp_err": t.sec_ddp_err if t else 0,
                    "sec_replay_drop": t.sec_replay_drop if t else 0,
                    "sec_sync_err": t.sec_sync_err if t else 0,
                    "sec_disc_err": t.sec_disc_err if t else 0,
                    "hw_sec": t.hw_sec if t else {},
                }
            )
        return {
            **pub,
            "counts": counts,
            "nodes": nodes_sec,
            "sync_auth_requests": engine.time_sync.auth_requests_handled,
            "sync_auth_errors": engine.time_sync.auth_errors,
        }

    @app.get("/api/security/status")
    async def get_security_status(request: Request):
        summary = _build_security_summary()
        summary["client_ip"] = request.client.host if request.client else ""
        return summary

    @app.get("/api/security/ca-cert")
    async def download_ca_cert():
        ssl_info = engine.security.get_ssl_info()
        ca_path = str(ssl_info.get("ca_cert_path", ""))
        if not ca_path or not os.path.isfile(ca_path):
            ca_path = os.path.join(engine.base_dir, "config", "tetraled_ca.crt")
        if not os.path.isfile(ca_path):
            raise HTTPException(status_code=404, detail="Local CA certificate not generated yet")
        return FileResponse(
            ca_path,
            media_type="application/x-x509-ca-cert",
            filename="TetraLED-Local-Root-CA.crt",
        )

    @app.get("/api/security/api-token")
    async def get_security_api_token():
        return {"api_token": engine.security.get_api_token()}

    @app.post("/api/security/api-token/rotate")
    async def rotate_security_api_token():
        tok = engine.security.rotate_api_token()
        return {"ok": True, "api_token": tok}

    @app.post("/api/security/ui-auth")
    async def update_ui_auth(req: UiAuthConfigRequest, request: Request, response: Response):
        try:
            if req.password is not None and req.password != "":
                engine.security.set_ui_password(req.password, enable=req.enabled)
            else:
                engine.security.set_ui_auth_enabled(req.enabled)
            if req.guest_mode_enabled is not None:
                engine.security.set_guest_mode_enabled(req.guest_mode_enabled)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        if engine.security.is_ui_auth_enabled():
            cookie_val = engine.security.create_session_cookie(role="admin")
            response.set_cookie(
                key=SESSION_COOKIE_NAME,
                value=cookie_val,
                max_age=SESSION_TTL_SEC,
                httponly=True,
                secure=_use_secure_cookie(request),
                samesite="strict",
                path="/",
            )
        return {"ok": True, "security": _build_security_summary()}

    @app.post("/api/security/fleet")
    async def update_fleet_security(req: FleetSecurityRequest):
        if req.default_mode and req.default_mode not in VALID_SEC_MODES:
            raise HTTPException(status_code=400, detail="Invalid security mode")

        had_key = engine.security.has_fleet_key()
        rotated_results: List[dict] = []

        if req.password is not None and req.password != "":
            if len(req.password) < 6:
                raise HTTPException(status_code=400, detail="Fleet Security Password must be at least 6 characters")
            engine.security.set_fleet_password(
                req.password,
                default_mode=req.default_mode,
                keep_prev=True,
            )
            # If rotating an existing fleet password, push new per-node keys to online paired nodes
            if had_key and req.rotate_online_nodes:
                cfg = engine.get_config()
                telem_map = engine.controllers.get_telemetry_map()
                for c in cfg.controllers:
                    t = telem_map.get(c.id)
                    if not (c.ip and t and t.online and t.sec_paired):
                        continue
                    target_mode = req.default_mode or t.sec_mode or engine.security.fleet_default_mode()
                    if target_mode == "open":
                        target_mode = engine.security.fleet_default_mode()
                    try:
                        res = await engine.controllers.configure_node_security(c, target_mode=target_mode)
                        engine.set_controller_security_mode(c.id, str(res.get("sec_mode", target_mode)))
                        rotated_results.append({"id": c.id, "name": c.name, "ok": True, "key_fp": res.get("key_fp", "")})
                    except Exception as exc:
                        rotated_results.append({"id": c.id, "name": c.name, "ok": False, "error": str(exc)})

        engine.security.update_fleet_options(
            default_mode=req.default_mode,
            strict_discovery=req.strict_discovery,
            ddp_bridge_enabled=req.ddp_bridge_enabled,
            ddp_bridge_allowed_ips=req.ddp_bridge_allowed_ips,
            clear_prev_key=req.clear_prev_key,
        )
        return {"ok": True, "rotated": rotated_results, "security": _build_security_summary()}

    @app.post("/api/security/nodes/{controller_id}")
    async def configure_single_node_security(controller_id: str, req: NodeSecurityRequest):
        cfg = engine.get_config()
        ctrl = next((c for c in cfg.controllers if c.id == controller_id), None)
        if not ctrl or not ctrl.ip:
            raise HTTPException(status_code=404, detail="Controller not found or missing IP")
        if not req.reset and req.sec_mode not in VALID_SEC_MODES:
            raise HTTPException(status_code=400, detail="Invalid security mode")

        old_bundle = None
        if req.old_password:
            old_fk = derive_fleet_key(req.old_password)
            old_nk = derive_node_key(old_fk, ctrl.id)
            old_bundle = NodeKeyBundle.from_node_key(ctrl.id, old_nk)

        try:
            res = await engine.controllers.configure_node_security(
                ctrl,
                target_mode="open" if req.reset else req.sec_mode,
                reset=req.reset,
                override_old_bundle=old_bundle,
            )
            new_mode = str(res.get("sec_mode", "open" if req.reset else req.sec_mode))
            engine.set_controller_security_mode(ctrl.id, new_mode)
            return {"ok": True, "node_security": res, "security": _build_security_summary()}
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc))

    @app.post("/api/security/pair-all")
    async def pair_all_nodes(req: PairAllNodesRequest):
        if not engine.security.has_fleet_key():
            raise HTTPException(status_code=400, detail="Set a Fleet Security Password first")
        target_mode = req.sec_mode or engine.security.fleet_default_mode()
        if target_mode not in VALID_SEC_MODES:
            raise HTTPException(status_code=400, detail="Invalid security mode")

        cfg = engine.get_config()
        telem_map = engine.controllers.get_telemetry_map()
        targets = []
        for c in cfg.controllers:
            t = telem_map.get(c.id)
            if not (c.ip and t and t.online):
                continue
            if req.only_unpaired and t.sec_paired and t.key_match:
                continue
            targets.append(c)

        if not targets:
            return {"ok": True, "total": 0, "succeeded": 0, "results": [], "security": _build_security_summary()}

        sem = asyncio.Semaphore(3)

        async def _pair_one(ctrl: ControllerConfig) -> dict:
            async with sem:
                try:
                    res = await engine.controllers.configure_node_security(ctrl, target_mode=target_mode)
                    new_mode = str(res.get("sec_mode", target_mode))
                    engine.set_controller_security_mode(ctrl.id, new_mode)
                    return {
                        "id": ctrl.id,
                        "name": ctrl.name,
                        "ip": ctrl.ip,
                        "ok": True,
                        "sec_mode": new_mode,
                        "key_fp": res.get("key_fp", ""),
                    }
                except Exception as exc:
                    return {
                        "id": ctrl.id,
                        "name": ctrl.name,
                        "ip": ctrl.ip,
                        "ok": False,
                        "error": str(exc),
                    }

        results = await asyncio.gather(*(_pair_one(c) for c in targets))
        ok_count = sum(1 for r in results if r["ok"])
        return {
            "ok": ok_count == len(results),
            "total": len(results),
            "succeeded": ok_count,
            "results": results,
            "security": _build_security_summary(),
        }

    @app.post("/api/security/derive-node-key")
    async def api_derive_node_key(req: DeriveNodeKeyRequest):
        """Derive a single per-node 256-bit key for USB Web Serial provisioning (never exposes fleet key)."""
        if not engine.security.has_fleet_key():
            raise HTTPException(status_code=400, detail="Fleet Security Password is not configured yet")
        mac = normalize_mac(req.mac)
        if len(mac) != 12:
            raise HTTPException(status_code=400, detail="Valid 12-hex MAC address is required")
        bundle = engine.security.get_node_bundle(mac)
        if bundle is None:
            raise HTTPException(status_code=500, detail="Key derivation failed")
        return {
            "mac": mac,
            "node_key": bundle.node_key.hex(),
            "key_fp": bundle.key_fp,
            "default_mode": engine.security.fleet_default_mode(),
        }

    # ------------------------------------------------------------------
    # Raspberry Pi USB Serial Provisioning API
    # ------------------------------------------------------------------
    @app.get("/api/usb/ports")
    async def api_usb_ports():
        ports = await asyncio.to_thread(list_usb_serial_ports)
        return {"ports": ports}

    @app.post("/api/usb/probe")
    async def api_usb_probe(req: UsbProbeRequest):
        if not req.port.strip():
            raise HTTPException(status_code=400, detail="Serial port is required")
        try:
            return await asyncio.to_thread(probe_usb_node, req.port.strip(), req.baud)
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"USB serial probe failed: {exc}")

    @app.post("/api/usb/provision")
    async def api_usb_provision(req: UsbProvisionRequest):
        if not req.port.strip():
            raise HTTPException(status_code=400, detail="Serial port is required")
        try:
            return await asyncio.to_thread(
                provision_usb_node,
                req.port.strip(),
                engine.security,
                req.node_name,
                req.wifi_ssid,
                req.wifi_pass,
                req.pi_host,
                req.apply_fleet_security,
                req.sec_mode,
                req.reset_security,
                req.identify,
                req.baud,
            )
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"USB provisioning failed: {exc}")

    # ------------------------------------------------------------------
    # Status & global settings (with strict Guest Mode privacy filtering)
    # ------------------------------------------------------------------
    def _filter_controller_for_guest(ctrl: ControllerConfig) -> Optional[Dict[str, Any]]:
        if ctrl.private:
            return None
        strips_out: List[Dict[str, Any]] = []
        for si, s in enumerate(ctrl.strips):
            if s.private:
                continue
            sd = s.model_dump()
            sd["strip_idx"] = si
            if s.zones:
                zones_out = [
                    {**z.model_dump(), "zone_idx": zi}
                    for zi, z in enumerate(s.zones)
                    if not z.private
                ]
                if not zones_out:
                    continue
                sd["zones"] = zones_out
            strips_out.append(sd)
        if ctrl.strips and not strips_out:
            return None
        cd = ctrl.model_dump()
        cd["ip"] = ""
        cd["strips"] = strips_out
        return cd

    def _filter_group_for_guest(grp: LightGroup, priv_ids: set[str]) -> Optional[Dict[str, Any]]:
        if grp.private:
            return None
        pub_members = [m for m in grp.members if m not in priv_ids]
        if grp.members and not pub_members:
            return None
        gd = grp.model_dump()
        gd["members"] = pub_members
        return gd

    def _filter_scene_for_guest(
        sc: SceneItem, priv_ids: set[str], priv_gids: set[str]
    ) -> Optional[Dict[str, Any]]:
        if sc.private:
            return None
        sd = sc.model_dump()
        sd["lights"] = {k: v for k, v in (sd.get("lights") or {}).items() if k not in priv_ids}
        sd["groups"] = {k: v for k, v in (sd.get("groups") or {}).items() if k not in priv_gids}
        return sd

    def _redact_config_for_guest(cfg_obj: AppConfig) -> Dict[str, Any]:
        priv_ids = engine.get_private_member_ids(cfg_obj)
        priv_gids = {
            g.id
            for g in cfg_obj.groups
            if g.private or (g.members and all(m in priv_ids for m in g.members))
        }
        out = cfg_obj.model_dump()
        if isinstance(out.get("hue"), dict):
            h = dict(out["hue"])
            h["username"] = ""
            h["client_key"] = ""
            h["bridge_ip"] = ""
            h["channels"] = [ch.model_dump() for ch in cfg_obj.hue.channels if not ch.private]
            out["hue"] = h
        out["controllers"] = [
            cd for c in cfg_obj.controllers if (cd := _filter_controller_for_guest(c)) is not None
        ]
        out["groups"] = [
            gd for g in cfg_obj.groups if (gd := _filter_group_for_guest(g, priv_ids)) is not None
        ]
        out["scenes"] = [
            sd for s in cfg_obj.scenes if (sd := _filter_scene_for_guest(s, priv_ids, priv_gids)) is not None
        ]
        out["shows"] = [s.model_dump() for s in cfg_obj.shows if not s.private]
        return out

    @app.get("/api/status")
    async def get_status(request: Request):
        st = engine.get_status()
        if getattr(request.state, "auth_role", "admin") == "guest":
            cfg = engine.get_config()
            st.pop("security", None)
            st["custom_effects_count"] = engine._count_custom_effects(cfg, exclude_private=True)
            active_sid = st.get("active_scene_id") or ""
            if active_sid:
                sc = next((s for s in cfg.scenes if s.id == active_sid), None)
                if sc is None or sc.private:
                    st["active_scene_id"] = ""
            active_show = st.get("active_show")
            if isinstance(active_show, dict) and active_show.get("private"):
                st["active_show"] = None
                st["mode"] = "idle"
                st["position_sec"] = 0.0
                st["duration_sec"] = 0.0
                st["paused"] = False
        return st

    @app.get("/api/config")
    async def get_config(request: Request):
        cfg = engine.get_config()
        if getattr(request.state, "auth_role", "admin") == "guest":
            return _redact_config_for_guest(cfg)
        return cfg.model_dump()

    @app.patch("/api/settings")
    async def patch_settings(payload: Dict[str, Any], request: Request):
        is_guest = getattr(request.state, "auth_role", "admin") == "guest"
        if is_guest:
            forbidden = [k for k in payload.keys() if k not in GUEST_ALLOWED_SETTINGS_KEYS]
            if forbidden:
                raise HTTPException(
                    status_code=403,
                    detail=f"Guest Mode cannot change system settings ({', '.join(forbidden)})",
                )
            # Prevent guests from changing ambient streaming FPS inside warm_white
            if isinstance(payload.get("warm_white"), dict) and "fps" in payload["warm_white"]:
                ww_clean = dict(payload["warm_white"])
                ww_clean.pop("fps", None)
                payload = dict(payload)
                payload["warm_white"] = ww_clean
        logger.info("Settings updated via API: %s", payload)
        updated = engine.update_settings(payload)
        if "node_frame_interp" in payload:
            targets = [c for c in updated.controllers if c.ip]
            if targets:
                await asyncio.gather(
                    *(engine.controllers.push_frame_interp(c, updated.node_frame_interp) for c in targets),
                    return_exceptions=True,
                )
        return _redact_config_for_guest(updated) if is_guest else updated.model_dump()

    # ------------------------------------------------------------------
    # Controllers & WLED-style multi-strip configuration
    # ------------------------------------------------------------------
    @app.get("/api/controllers")
    async def list_controllers(request: Request):
        is_guest = getattr(request.state, "auth_role", "admin") == "guest"
        cfg = engine.get_config()
        telem_map = engine.controllers.get_telemetry_map()
        result = []
        for ctrl in cfg.controllers:
            t = telem_map.get(ctrl.id)
            if is_guest:
                cd = _filter_controller_for_guest(ctrl)
                if cd is None:
                    continue
                telem_out = {"id": ctrl.id, "online": bool(t and t.online)}
                result.append(
                    {
                        "config": cd,
                        "total_leds": 0,
                        "total_channels": 0,
                        "total_fseq_channels": 0,
                        "telemetry": telem_out,
                    }
                )
            else:
                cd = ctrl.model_dump()
                telem_out = t.model_dump() if t else None
                result.append(
                    {
                        "config": cd,
                        "total_leds": ctrl.total_leds(),
                        "total_channels": ctrl.total_channels(),
                        "total_fseq_channels": ctrl.total_fseq_channels(),
                        "telemetry": telem_out,
                    }
                )
        return {"controllers": result}

    @app.post("/api/controllers")
    async def save_controller(
        ctrl: ControllerConfig,
        push: bool = Query(default=True, description="Also push strip config to ESP32 over HTTP"),
    ):
        if not ctrl.id:
            ctrl.id = uuid.uuid4().hex[:12]
        saved = engine.upsert_controller(ctrl)
        pushed = False
        push_error: Optional[str] = None
        if push and saved.ip:
            try:
                await engine.controllers.push_config(saved)
                pushed = True
            except Exception as exc:
                push_error = str(exc)
        return {"controller": saved.model_dump(), "pushed": pushed, "push_error": push_error}

    @app.delete("/api/controllers/{controller_id}")
    async def delete_controller(controller_id: str):
        if not engine.delete_controller(controller_id):
            raise HTTPException(status_code=404, detail="Controller not found")
        return {"ok": True}

    @app.post("/api/controllers/{controller_id}/push")
    async def push_controller_config(controller_id: str):
        cfg = engine.get_config()
        ctrl = next((c for c in cfg.controllers if c.id == controller_id), None)
        if not ctrl:
            raise HTTPException(status_code=404, detail="Controller not found")
        if not ctrl.ip:
            raise HTTPException(status_code=400, detail="Controller has no IP address")
        try:
            resp = await engine.controllers.push_config(ctrl)
            return {"ok": True, "esp32_config": resp}
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Failed to contact ESP32: {exc}")

    @app.post("/api/controllers/{controller_id}/preview")
    async def preview_controller_strips(controller_id: str, req: StripPreviewRequest):
        cfg = engine.get_config()
        ctrl = next((c for c in cfg.controllers if c.id == controller_id), None)
        if not ctrl:
            raise HTTPException(status_code=404, detail="Controller not found")
        engine.set_strip_preview(
            controller_id=controller_id,
            active=req.active,
            strips=req.strips,
            highlight_strip=req.highlight_strip,
            highlight_zone=req.highlight_zone,
            duration_sec=req.duration_sec,
        )
        return {"ok": True, "active": req.active}

    @app.delete("/api/controllers/{controller_id}/preview")
    async def clear_controller_preview(controller_id: str):
        engine.clear_strip_preview(controller_id)
        return {"ok": True, "active": False}

    @app.post("/api/controllers/ota-all")
    async def ota_all_controllers(file: UploadFile = File(...)):
        """Push a compiled .bin firmware to all currently online ESP32 controllers."""
        filename = _safe_filename(file.filename or "tetranode.ino.bin")
        if not filename.lower().endswith(".bin"):
            raise HTTPException(status_code=400, detail="Firmware file must be a .bin binary")
        fw_bytes = await file.read()
        if len(fw_bytes) < 4096:
            raise HTTPException(status_code=400, detail="Firmware file looks too small to be valid")

        cfg = engine.get_config()
        telem_map = engine.controllers.get_telemetry_map()
        targets = [
            c for c in cfg.controllers
            if c.ip and (telem_map.get(c.id) and telem_map[c.id].online)
        ]
        if not targets:
            raise HTTPException(status_code=400, detail="No online controllers found to update")

        sem = asyncio.Semaphore(2)  # Update 2 ESP32s at a time to keep Wi-Fi congestion-free

        async def _update_one(ctrl: ControllerConfig) -> dict:
            async with sem:
                last_exc: Optional[Exception] = None
                for attempt in range(2):
                    try:
                        resp = await engine.controllers.push_ota(ctrl.ip, fw_bytes, filename, node_id=ctrl.id)
                        return {"id": ctrl.id, "name": ctrl.name, "ip": ctrl.ip, "ok": True, "response": resp}
                    except Exception as exc:
                        last_exc = exc
                        if attempt == 0:
                            await asyncio.sleep(1.0)
                return {"id": ctrl.id, "name": ctrl.name, "ip": ctrl.ip, "ok": False, "error": str(last_exc)}

        results = await asyncio.gather(*(_update_one(c) for c in targets))
        ok_count = sum(1 for r in results if r["ok"])
        return {"total": len(results), "succeeded": ok_count, "results": results}

    @app.post("/api/controllers/{controller_id}/ota")
    async def ota_single_controller(controller_id: str, file: UploadFile = File(...)):
        filename = _safe_filename(file.filename or "tetranode.ino.bin")
        if not filename.lower().endswith(".bin"):
            raise HTTPException(status_code=400, detail="Firmware file must be a .bin binary")
        cfg = engine.get_config()
        ctrl = next((c for c in cfg.controllers if c.id == controller_id), None)
        if not ctrl or not ctrl.ip:
            raise HTTPException(status_code=404, detail="Controller not found or missing IP")
        fw_bytes = await file.read()
        if len(fw_bytes) < 4096:
            raise HTTPException(status_code=400, detail="Firmware file looks too small to be valid")
        try:
            resp = await engine.controllers.push_ota(ctrl.ip, fw_bytes, filename, node_id=ctrl.id)
            return {"ok": True, "id": ctrl.id, "name": ctrl.name, "response": resp}
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"OTA failed for {ctrl.name}: {exc}")

    @app.post("/api/controllers/{controller_id}/power")
    async def set_controller_power(controller_id: str, req: PowerRequest, request: Request):
        is_guest = getattr(request.state, "auth_role", "admin") == "guest"
        try:
            ctrl = engine.set_controller_enabled(controller_id, req.enabled, guest_mode=is_guest)
            out = _filter_controller_for_guest(ctrl) if is_guest else ctrl.model_dump()
            return {"ok": True, "controller": out}
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    @app.patch("/api/controllers/{controller_id}/brightness")
    async def set_controller_brightness(controller_id: str, req: BrightnessRequest, request: Request):
        is_guest = getattr(request.state, "auth_role", "admin") == "guest"
        try:
            ctrl = engine.set_controller_brightness(controller_id, req.brightness, guest_mode=is_guest)
            out = _filter_controller_for_guest(ctrl) if is_guest else ctrl.model_dump()
            return {"ok": True, "controller": out}
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    @app.patch("/api/controllers/{controller_id}/strips/{strip_index}/zones/{zone_index}")
    async def patch_strip_zone_state(
        controller_id: str, strip_index: int, zone_index: int, req: StripStatePatch, request: Request
    ):
        is_guest = getattr(request.state, "auth_role", "admin") == "guest"
        if is_guest:
            if req.name is not None or req.private is not None:
                raise HTTPException(status_code=403, detail="Guest Mode cannot rename lights or change privacy")
            cfg = engine.get_config()
            c = next((x for x in cfg.controllers if x.id == controller_id), None)
            if c is not None:
                if c.private:
                    raise HTTPException(status_code=403, detail="This light is private")
                if 0 <= strip_index < len(c.strips):
                    st_obj = c.strips[strip_index]
                    if st_obj.private:
                        raise HTTPException(status_code=403, detail="This light is private")
                    if 0 <= zone_index < len(st_obj.zones) and st_obj.zones[zone_index].private:
                        raise HTTPException(status_code=403, detail="This light is private")
        try:
            ctrl = engine.update_zone_state(
                controller_id=controller_id,
                strip_index=strip_index,
                zone_index=zone_index,
                power=req.power,
                brightness=req.brightness,
                name=req.name,
                effect=req.effect,
                clear_effect=req.clear_effect,
                private=req.private,
            )
            out = _filter_controller_for_guest(ctrl) if is_guest else ctrl.model_dump()
            return {"ok": True, "controller": out}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except IndexError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.patch("/api/controllers/{controller_id}/strips/{strip_index}")
    async def patch_strip_state(
        controller_id: str, strip_index: int, req: StripStatePatch, request: Request
    ):
        is_guest = getattr(request.state, "auth_role", "admin") == "guest"
        if is_guest:
            if req.name is not None or req.private is not None:
                raise HTTPException(status_code=403, detail="Guest Mode cannot rename lights or change privacy")
            cfg = engine.get_config()
            c = next((x for x in cfg.controllers if x.id == controller_id), None)
            if c is not None:
                if c.private:
                    raise HTTPException(status_code=403, detail="This light is private")
                if 0 <= strip_index < len(c.strips):
                    st_obj = c.strips[strip_index]
                    if st_obj.private or (st_obj.zones and all(z.private for z in st_obj.zones)):
                        raise HTTPException(status_code=403, detail="This light is private")
        try:
            ctrl = engine.update_strip_state(
                controller_id=controller_id,
                strip_index=strip_index,
                power=req.power,
                brightness=req.brightness,
                name=req.name,
                effect=req.effect,
                clear_effect=req.clear_effect,
                private=req.private,
                guest_mode=is_guest,
            )
            out = _filter_controller_for_guest(ctrl) if is_guest else ctrl.model_dump()
            return {"ok": True, "controller": out}
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except IndexError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/controllers/{controller_id}/{action}")
    async def controller_action(controller_id: str, action: str):
        if action not in ("identify", "resync", "reboot", "reset-stats", "rollback"):
            raise HTTPException(status_code=400, detail="Unsupported action")
        cfg = engine.get_config()
        ctrl = next((c for c in cfg.controllers if c.id == controller_id), None)
        if not ctrl or not ctrl.ip:
            raise HTTPException(status_code=404, detail="Controller not found or missing IP")
        try:
            resp = await engine.controllers.send_action(ctrl.ip, action, node_id=ctrl.id)
            if action == "identify":
                # Safety net: after 3s identify ends, ensure disabled nodes return to blackout
                async def _restore_after_identify(cid: str) -> None:
                    await asyncio.sleep(3.2)
                    latest_cfg = engine.get_config()
                    latest = next((c for c in latest_cfg.controllers if c.id == cid), None)
                    if latest and not latest.enabled:
                        engine.blackout_controller(latest)

                asyncio.create_task(_restore_after_identify(controller_id))
            return {"ok": True, "response": resp}
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Failed to contact ESP32: {exc}")

    @app.post("/api/import/xlights-networks")
    async def import_xlights_networks(file: UploadFile = File(...)):
        raw = (await file.read()).decode("utf-8", errors="ignore")
        try:
            parsed = parse_xlights_networks_xml(raw)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Invalid xlights_networks.xml: {exc}")

        existing = engine.get_config().controllers
        by_ip = {c.ip: c for c in existing if c.ip}
        imported: List[dict] = []

        for item in parsed:
            ip = str(item["ip"])
            if ip in by_ip:
                ctrl = by_ip[ip]
                ctrl.name = str(item["name"])
                ctrl.fseq_start_channel = int(item["fseq_start_channel"])
            else:
                ctrl = ControllerConfig(
                    id=f"xl-{uuid.uuid4().hex[:8]}",
                    name=str(item["name"]),
                    ip=ip,
                    enabled=True,
                    fseq_start_channel=int(item["fseq_start_channel"]),
                    strips=[StripConfig(pin=16, count=max(1, int(item["leds"])), color_order="GRB")],
                )
            engine.upsert_controller(ctrl)
            imported.append(ctrl.model_dump())

        return {"imported": len(imported), "controllers": imported}

    # ------------------------------------------------------------------
    # Philips Hue Bridge Entertainment API v2
    # ------------------------------------------------------------------
    @app.get("/api/hue/status")
    async def get_hue_status(request: Request):
        is_guest = getattr(request.state, "auth_role", "admin") == "guest"
        h = engine.get_hue_config_snapshot()
        cfg_safe = h.model_dump()
        cfg_safe["paired"] = bool(h.username and h.client_key)
        cfg_safe["client_key"] = "***" if h.client_key else ""
        cfg_safe["username"] = "***" if h.username else ""
        if is_guest:
            cfg_safe["bridge_ip"] = ""
            cfg_safe["channels"] = [ch.model_dump() for ch in h.channels if not ch.private]
        return {"config": cfg_safe, "status": engine.hue.get_status()}

    @app.post("/api/hue/discover")
    async def api_discover_hue():
        bridges = await discover_hue_bridges()
        return {"bridges": bridges}

    @app.post("/api/hue/pair")
    async def api_pair_hue(req: HuePairRequest):
        ip = req.bridge_ip.strip()
        if not ip:
            raise HTTPException(status_code=400, detail="Bridge IP is required")
        try:
            creds = await pair_hue_bridge(ip)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc))

        saved = engine.update_hue_config(creds)
        areas = []
        try:
            areas = await list_hue_entertainment_areas(saved.bridge_ip, saved.username)
        except Exception as exc:
            logger.warning("Paired Hue Bridge, but failed to list areas: %s", exc)
        return {"ok": True, "bridge_ip": saved.bridge_ip, "areas": areas}

    @app.get("/api/hue/areas")
    async def api_hue_areas():
        h = engine.get_hue_config_snapshot()
        if not h.bridge_ip or not h.username:
            raise HTTPException(status_code=400, detail="Pair a Hue Bridge first")
        try:
            areas = await list_hue_entertainment_areas(h.bridge_ip, h.username)
            return {"areas": areas}
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Failed to query Hue Bridge: {exc}")

    @app.post("/api/hue/config")
    async def api_update_hue_config(req: HueConfigUpdate):
        updates = req.model_dump(exclude_none=True)
        saved = engine.update_hue_config(updates)
        cfg_safe = saved.model_dump()
        cfg_safe["paired"] = bool(saved.username and saved.client_key)
        cfg_safe["client_key"] = "***" if saved.client_key else ""
        cfg_safe["username"] = "***" if saved.username else ""
        return {"ok": True, "config": cfg_safe, "status": engine.hue.get_status()}

    @app.patch("/api/hue/channels/{channel_id}")
    async def api_patch_hue_channel(channel_id: int, req: StripStatePatch, request: Request):
        is_guest = getattr(request.state, "auth_role", "admin") == "guest"
        if is_guest:
            if req.name is not None or req.private is not None:
                raise HTTPException(status_code=403, detail="Guest Mode cannot rename Hue lights or change privacy")
            h_cur = engine.get_hue_config_snapshot()
            ch_cur = next((c for c in h_cur.channels if c.channel_id == channel_id), None)
            if ch_cur is not None and ch_cur.private:
                raise HTTPException(status_code=403, detail="This light is private")
        try:
            saved = engine.update_hue_channel(
                channel_id=channel_id,
                power=req.power,
                brightness=req.brightness,
                name=req.name,
                effect=req.effect,
                clear_effect=req.clear_effect,
                private=req.private,
            )
            ch_list = [c.model_dump() for c in saved.channels if (not is_guest) or (not c.private)]
            return {"ok": True, "channels": ch_list}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    # ------------------------------------------------------------------
    # Per-light Effect Overrides, Light Groups, and Scenes
    # ------------------------------------------------------------------
    @app.post("/api/effects/reset-overrides")
    async def api_reset_effect_overrides(request: Request):
        is_guest = getattr(request.state, "auth_role", "admin") == "guest"
        saved = engine.reset_all_effect_overrides(guest_mode=is_guest)
        d = _redact_config_for_guest(saved) if is_guest else saved.model_dump()
        return {"ok": True, "config": d}

    @app.get("/api/groups")
    async def api_list_groups(request: Request):
        is_guest = getattr(request.state, "auth_role", "admin") == "guest"
        cfg = engine.get_config()
        if is_guest:
            priv_ids = engine.get_private_member_ids(cfg)
            return {
                "groups": [
                    gd for g in cfg.groups if (gd := _filter_group_for_guest(g, priv_ids)) is not None
                ]
            }
        return {"groups": [g.model_dump() for g in cfg.groups]}

    @app.post("/api/groups")
    async def api_save_group(group: LightGroup):
        if not group.id:
            group.id = uuid.uuid4().hex[:10]
        saved = engine.upsert_group(group)
        return {"ok": True, "group": saved.model_dump()}

    @app.patch("/api/groups/{group_id}/state")
    async def api_patch_group_state(group_id: str, req: GroupStatePatch, request: Request):
        is_guest = getattr(request.state, "auth_role", "admin") == "guest"
        try:
            saved = engine.update_group_state(
                group_id=group_id,
                power=req.power,
                brightness=req.brightness,
                effect=req.effect,
                clear_effect=req.clear_effect,
                apply_to_members=req.apply_to_members,
                guest_mode=is_guest,
            )
            if is_guest:
                priv_ids = engine.get_private_member_ids(engine.get_config())
                gd = _filter_group_for_guest(saved, priv_ids)
                return {"ok": True, "group": gd}
            return {"ok": True, "group": saved.model_dump()}
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    @app.delete("/api/groups/{group_id}")
    async def api_delete_group(group_id: str):
        if not engine.delete_group(group_id):
            raise HTTPException(status_code=404, detail="Group not found")
        return {"ok": True}

    @app.get("/api/scenes")
    async def api_list_scenes(request: Request):
        is_guest = getattr(request.state, "auth_role", "admin") == "guest"
        cfg = engine.get_config()
        st = engine.get_status()
        active_sid = st.get("active_scene_id", "")
        if is_guest:
            priv_ids = engine.get_private_member_ids(cfg)
            priv_gids = {
                g.id
                for g in cfg.groups
                if g.private or (g.members and all(m in priv_ids for m in g.members))
            }
            pub_scenes = [
                sd for s in cfg.scenes if (sd := _filter_scene_for_guest(s, priv_ids, priv_gids)) is not None
            ]
            if active_sid and not any(s["id"] == active_sid for s in pub_scenes):
                active_sid = ""
            return {"scenes": pub_scenes, "active_scene_id": active_sid}
        return {
            "scenes": [s.model_dump() for s in cfg.scenes],
            "active_scene_id": active_sid,
        }

    @app.post("/api/scenes/capture")
    async def api_capture_scene(req: SceneCaptureRequest):
        saved = engine.capture_scene(
            name=req.name,
            accent_color=req.accent_color,
            scene_id=req.id,
            include_global_brightness=req.include_global_brightness,
            private=req.private,
        )
        return {"ok": True, "scene": saved.model_dump()}

    @app.patch("/api/scenes/{scene_id}")
    async def api_patch_scene_meta(scene_id: str, req: SceneMetaPatch):
        try:
            saved = engine.update_scene_meta(
                scene_id=scene_id,
                name=req.name,
                accent_color=req.accent_color,
                private=req.private,
            )
            return {"ok": True, "scene": saved.model_dump()}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    @app.post("/api/scenes/{scene_id}/activate")
    async def api_activate_scene(scene_id: str, request: Request):
        is_guest = getattr(request.state, "auth_role", "admin") == "guest"
        try:
            cfg = engine.activate_scene(scene_id, guest_mode=is_guest)
            d = _redact_config_for_guest(cfg) if is_guest else cfg.model_dump()
            return {"ok": True, "config": d}
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    @app.delete("/api/scenes/{scene_id}")
    async def api_delete_scene(scene_id: str):
        if not engine.delete_scene(scene_id):
            raise HTTPException(status_code=404, detail="Scene not found")
        return {"ok": True}

    # ------------------------------------------------------------------
    # Files (.fseq & audio/video media)
    # ------------------------------------------------------------------
    @app.get("/api/files")
    async def list_files():
        fseq_files = []
        for fn in sorted(os.listdir(engine.fseq_dir)):
            if not fn.lower().endswith(".fseq"):
                continue
            full = os.path.join(engine.fseq_dir, fn)
            try:
                info = inspect_fseq(full)
                info["size_bytes"] = os.path.getsize(full)
                fseq_files.append(info)
            except Exception as exc:
                fseq_files.append({"filename": fn, "error": str(exc)})

        media_files = []
        for fn in sorted(os.listdir(engine.media_dir)):
            full = os.path.join(engine.media_dir, fn)
            if not os.path.isfile(full):
                continue
            media_files.append(
                {
                    "filename": fn,
                    "media_type": detect_media_type(fn),
                    "size_bytes": os.path.getsize(full),
                }
            )

        return {"fseq": fseq_files, "media": media_files}

    async def _save_uploaded_fseq(file: UploadFile, target_name: Optional[str] = None) -> Dict[str, Any]:
        name = _safe_filename(target_name or file.filename or "show.fseq")
        if not name.lower().endswith(".fseq"):
            raise HTTPException(status_code=400, detail="File must end with .fseq")
        dest = os.path.join(engine.fseq_dir, name)
        tmp = f"{dest}.tmp.{uuid.uuid4().hex[:8]}"
        try:
            with open(tmp, "wb") as out:
                while chunk := await file.read(1024 * 1024):
                    out.write(chunk)
            info = inspect_fseq(tmp)
            os.replace(tmp, dest)
            info["filename"] = name
            info["size_bytes"] = os.path.getsize(dest)
            return info
        except HTTPException:
            if os.path.exists(tmp):
                os.remove(tmp)
            raise
        except Exception as exc:
            if os.path.exists(tmp):
                os.remove(tmp)
            raise HTTPException(status_code=400, detail=f"Invalid FSEQ file: {exc}")

    @app.post("/api/files/fseq")
    async def upload_fseq(file: UploadFile = File(...)):
        info = await _save_uploaded_fseq(file)
        return {"ok": True, "file": info}

    @app.patch("/api/files/fseq/{filename}")
    async def rename_fseq_file(filename: str, req: FseqRenameRequest):
        old_name = _existing_filename(filename, engine.fseq_dir)
        raw_new = (req.new_filename or "").strip()
        if not raw_new:
            raise HTTPException(status_code=400, detail="New filename is required")
        if not raw_new.lower().endswith(".fseq"):
            raw_new += ".fseq"
        new_name = _safe_filename(raw_new)
        try:
            updated_shows = engine.rename_fseq(old_name, new_name)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except FileExistsError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        dest = os.path.join(engine.fseq_dir, new_name)
        info = inspect_fseq(dest)
        info["size_bytes"] = os.path.getsize(dest)
        return {"ok": True, "filename": new_name, "updated_shows": updated_shows, "file": info}

    @app.post("/api/files/fseq/{filename}/replace")
    async def replace_fseq_file(filename: str, file: UploadFile = File(...)):
        target_name = _existing_filename(filename, engine.fseq_dir)
        if not target_name.lower().endswith(".fseq"):
            raise HTTPException(status_code=400, detail="Target file must end with .fseq")
        dest = os.path.join(engine.fseq_dir, target_name)
        if not os.path.isfile(dest):
            raise HTTPException(status_code=404, detail=f"FSEQ file not found: {target_name}")
        info = await _save_uploaded_fseq(file, target_name=target_name)
        return {"ok": True, "file": info}

    async def _save_uploaded_media(file: UploadFile, target_name: Optional[str] = None) -> Dict[str, Any]:
        name = target_name if target_name is not None else _safe_filename(file.filename or "audio.mp3")
        dest = os.path.join(engine.media_dir, name)
        tmp = f"{dest}.tmp.{uuid.uuid4().hex[:8]}"
        try:
            with open(tmp, "wb") as out:
                while chunk := await file.read(1024 * 1024):
                    out.write(chunk)
            os.replace(tmp, dest)
            return {
                "filename": name,
                "media_type": detect_media_type(name),
                "size_bytes": os.path.getsize(dest),
            }
        except Exception:
            if os.path.exists(tmp):
                os.remove(tmp)
            raise

    @app.post("/api/files/media")
    async def upload_media(file: UploadFile = File(...)):
        info = await _save_uploaded_media(file)
        return {"ok": True, "file": info}

    @app.patch("/api/files/media/{filename}")
    async def rename_media_file(filename: str, req: FseqRenameRequest):
        old_name = _existing_filename(filename, engine.media_dir)
        raw_new = (req.new_filename or "").strip()
        if not raw_new:
            raise HTTPException(status_code=400, detail="New filename is required")
        # Preserve original media extension if user didn't type one
        _, old_ext = os.path.splitext(old_name)
        _, new_ext = os.path.splitext(raw_new)
        if old_ext and not new_ext:
            raw_new += old_ext
        new_name = _safe_filename(raw_new)
        try:
            updated_shows = engine.rename_media(old_name, new_name)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except FileExistsError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        dest = os.path.join(engine.media_dir, new_name)
        info = {
            "filename": new_name,
            "media_type": detect_media_type(new_name),
            "size_bytes": os.path.getsize(dest),
        }
        return {"ok": True, "filename": new_name, "updated_shows": updated_shows, "file": info}

    @app.post("/api/files/media/{filename}/replace")
    async def replace_media_file(filename: str, file: UploadFile = File(...)):
        target_name = _existing_filename(filename, engine.media_dir)
        dest = os.path.join(engine.media_dir, target_name)
        if not os.path.isfile(dest):
            raise HTTPException(status_code=404, detail=f"Media file not found: {target_name}")
        info = await _save_uploaded_media(file, target_name=target_name)
        return {"ok": True, "file": info}

    @app.delete("/api/files/{kind}/{filename}")
    async def delete_file(kind: str, filename: str):
        base = engine.fseq_dir if kind == "fseq" else engine.media_dir if kind == "media" else None
        if base is None:
            raise HTTPException(status_code=400, detail="Invalid file kind")
        name = _existing_filename(filename, base)
        path = os.path.join(base, name)
        if not os.path.isfile(path):
            raise HTTPException(status_code=404, detail="File not found")
        os.remove(path)
        return {"ok": True}

    # ------------------------------------------------------------------
    # Shows & Playback controls
    # ------------------------------------------------------------------
    @app.get("/api/shows")
    async def list_shows(request: Request):
        is_guest = getattr(request.state, "auth_role", "admin") == "guest"
        shows = engine.get_config().shows
        if is_guest:
            shows = [s for s in shows if not s.private]
        return {"shows": [s.model_dump() for s in shows]}

    @app.post("/api/shows")
    async def save_show(show: ShowItem):
        if not show.id:
            show.id = uuid.uuid4().hex[:10]
        saved = engine.upsert_show(show)
        return {"show": saved.model_dump()}

    @app.patch("/api/shows/{show_id}/av-offset")
    async def patch_show_av_offset(show_id: str, req: ShowAvOffsetRequest):
        try:
            saved = engine.set_show_av_offset(show_id, req.av_offset_ms)
            return {"ok": True, "show": saved.model_dump()}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    @app.patch("/api/shows/{show_id}/progress")
    async def patch_show_progress(show_id: str, req: ShowProgressUpdateRequest):
        try:
            saved = engine.set_show_progress(show_id, req.progress)
            return {"ok": True, "show": saved.model_dump()}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.patch("/api/shows/{show_id}/fseq")
    async def patch_show_fseq(show_id: str, req: ShowFseqUpdateRequest):
        name = _existing_filename(req.fseq_file, engine.fseq_dir)
        try:
            saved = engine.set_show_fseq(show_id, name)
            return {"ok": True, "show": saved.model_dump()}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except FileNotFoundError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/shows/{show_id}/fseq")
    async def upload_show_fseq(show_id: str, file: UploadFile = File(...)):
        # Verify show exists before saving file
        if not any(s.id == show_id for s in engine.get_config().shows):
            raise HTTPException(status_code=404, detail=f"Show '{show_id}' not found")
        info = await _save_uploaded_fseq(file)
        saved = engine.set_show_fseq(show_id, str(info["filename"]))
        return {"ok": True, "show": saved.model_dump(), "file": info}

    @app.delete("/api/shows/{show_id}")
    async def delete_show(show_id: str):
        if not engine.delete_show(show_id):
            raise HTTPException(status_code=404, detail="Show not found")
        return {"ok": True}

    @app.post("/api/playback/start")
    async def start_playback(req: PlayRequest, request: Request):
        if getattr(request.state, "auth_role", "admin") == "guest":
            cfg = engine.get_config()
            target = next((s for s in cfg.shows if s.id == req.show_id), None)
            if target is not None and target.private:
                raise HTTPException(status_code=403, detail="This show is private")
            st = engine.get_status()
            cur = st.get("active_show")
            if isinstance(cur, dict) and cur.get("private"):
                raise HTTPException(status_code=403, detail="Cannot interrupt a private show in Guest Mode")
        try:
            show = engine.start_show(req.show_id, loop=req.loop)
            return {"ok": True, "show": show.model_dump()}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except FileNotFoundError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/playback/stop")
    async def stop_playback(request: Request):
        if getattr(request.state, "auth_role", "admin") == "guest":
            cur = engine.get_status().get("active_show")
            if isinstance(cur, dict) and cur.get("private"):
                raise HTTPException(status_code=403, detail="Cannot stop a private show in Guest Mode")
        engine.stop_show()
        return {"ok": True}

    @app.post("/api/playback/pause")
    async def pause_playback(req: PauseRequest, request: Request):
        if getattr(request.state, "auth_role", "admin") == "guest":
            cur = engine.get_status().get("active_show")
            if isinstance(cur, dict) and cur.get("private"):
                raise HTTPException(status_code=403, detail="Cannot pause a private show in Guest Mode")
        engine.set_paused(req.paused)
        return {"ok": True}

    @app.post("/api/playback/seek")
    async def seek_playback(req: SeekRequest, request: Request):
        if getattr(request.state, "auth_role", "admin") == "guest":
            cur = engine.get_status().get("active_show")
            if isinstance(cur, dict) and cur.get("private"):
                raise HTTPException(status_code=403, detail="Cannot seek a private show in Guest Mode")
        engine.seek_show(req.seconds)
        return {"ok": True}

    return app
