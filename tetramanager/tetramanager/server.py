"""FastAPI Web Server & REST API for TetraManager (TetraLED)."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import re
import time
import uuid
from contextlib import asynccontextmanager
from typing import Any, Dict, List, Literal, Optional
from urllib.parse import urlparse

from fastapi import FastAPI, File, HTTPException, Query, Request, Response, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .engine import ShowEngine
from .fseq import inspect_fseq, parse_xlights_networks_xml
from .media_player import detect_media_type
from .models import (
    AppConfig,
    ControllerConfig,
    EffectOverride,
    LightGroup,
    SceneItem,
    ShowItem,
    StripConfig,
    TransitionConfig,
    VirtualStrip,
    VirtualStripSegment,
    VisibilityLevel,
    WhiteBalanceConfig,
)
from .plugin_host import WsRpcError
from .routes_domain import create_domain_router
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
from .ws_hub import WebSocketHub, WsClient
from .youtube_downloader import YouTubeDownloadManager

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


class PlayMediaRequest(BaseModel):
    filename: str
    loop: bool = False


class YouTubeDownloadRequest(BaseModel):
    url: str
    format: Literal["mp4", "mp3"] = "mp4"
    filename: Optional[str] = None


class PauseRequest(BaseModel):
    paused: bool


class SeekRequest(BaseModel):
    seconds: float


class ShowAvOffsetRequest(BaseModel):
    av_offset_ms: int


class AudioSinkSelectRequest(BaseModel):
    sink: str


class AudioProfilePatchRequest(BaseModel):
    sink_key: str = ""
    av_offset_ms: Optional[int] = None
    video_audio_delay_ms: Optional[int] = None
    sync_video_to_audio: Optional[bool] = None
    name: Optional[str] = None


class BluetoothScanRequest(BaseModel):
    duration_sec: int = 12


class BluetoothMacRequest(BaseModel):
    mac: str


class ShowFseqUpdateRequest(BaseModel):
    fseq_file: str


class ShowProgressUpdateRequest(BaseModel):
    progress: str


class FseqRenameRequest(BaseModel):
    new_filename: str


class PowerRequest(BaseModel):
    enabled: bool


class MasterPowerRequest(BaseModel):
    power: bool
    restore_last: bool = False


class BrightnessRequest(BaseModel):
    brightness: int
    live: bool = False


class StripStatePatch(BaseModel):
    power: Optional[bool] = None
    brightness: Optional[int] = None
    name: Optional[str] = None
    effect: Optional[EffectOverride] = None
    clear_effect: bool = False
    transition: Optional[TransitionConfig] = None
    clear_transition: bool = False
    private: Optional[bool] = None
    visibility: Optional[VisibilityLevel] = None
    disabled: Optional[bool] = None
    white_balance: Optional[WhiteBalanceConfig] = None
    strip_id: Optional[str] = None
    live: bool = False


class StripWbPreviewRequest(BaseModel):
    strip_id: str
    white_balance: WhiteBalanceConfig


class GroupStatePatch(BaseModel):
    power: Optional[bool] = None
    brightness: Optional[int] = None
    effect: Optional[EffectOverride] = None
    clear_effect: bool = False
    transition: Optional[TransitionConfig] = None
    clear_transition: bool = False
    apply_to_members: bool = False
    live: bool = False


class AutoGroupsRegenerateRequest(BaseModel):
    restore_deleted: bool = True
    auto_types: Optional[List[str]] = None
    reset_names: bool = False


class LightIconRequest(BaseModel):
    light_id: str
    icon: str = ""


class LightDefaultOpenRequest(BaseModel):
    light_id: str
    default_open: bool = False


class GroupMoveRequest(BaseModel):
    group_id: str
    parent_id: str = ""
    target_index: int = -1
    expand_ancestors: bool = False
    target_home_index: Optional[int] = None


class LightMoveRequest(BaseModel):
    light_id: str
    source_group_id: str = ""
    target_group_id: str = ""
    target_index: int = -1
    copy_light: bool = False


class HomeLightsUpdateRequest(BaseModel):
    action: str = "set"
    light_ids: List[str] = Field(default_factory=list)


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


class EffectPresetRequest(BaseModel):
    id: str = ""
    name: str
    accent_color: str = ""
    effect: EffectOverride
    private: bool = False


class VirtualStripUpsertRequest(BaseModel):
    id: str = ""
    name: str
    segments: List[VirtualStripSegment] = Field(default_factory=list)
    add_to_home: bool = True


class VirtualStripStatePatch(BaseModel):
    power: Optional[bool] = None
    brightness: Optional[int] = Field(default=None, ge=0, le=255)
    name: Optional[str] = None
    effect: Optional[EffectOverride] = None
    clear_effect: bool = False
    transition: Optional[TransitionConfig] = None
    clear_transition: bool = False
    private: Optional[bool] = None
    visibility: Optional[VisibilityLevel] = None
    disabled: Optional[bool] = None
    live: bool = False


class StripPreviewRequest(BaseModel):
    active: bool = True
    strips: Optional[List[StripConfig]] = None
    highlight_strip: int = -1
    highlight_zone: int = -1
    duration_sec: float = 30.0


class ControllerDuplicateRequest(BaseModel):
    new_ip: str = ""
    new_name: str = ""
    new_id: str = ""
    copy_memberships: bool = False


class ControllerRelayUpdateRequest(BaseModel):
    relay_enabled: Optional[bool] = None
    relay_pin: Optional[int] = Field(default=None, ge=0, le=48)
    relay_invert: Optional[bool] = None
    relay_power_save: Optional[bool] = None
    relay_idle_off_s: Optional[int] = Field(default=None, ge=5, le=86400)
    relay_boot_delay_ms: Optional[int] = Field(default=None, ge=0, le=5000)


class ControllerSwapRequest(BaseModel):
    mode: Literal["replace", "swap", "update_ip"] = "replace"
    target_id: str = ""
    new_ip: str = ""
    new_id: str = ""
    swap_ids: bool = True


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
    ws_hub = WebSocketHub()
    engine.set_preview_callback(ws_hub.push_preview_from_thread)

    def _on_studio_preview_rgb(rgb_bytes: bytes) -> None:
        b64 = base64.b64encode(rgb_bytes).decode("ascii")
        ws_hub.push_event_from_thread("studio_preview_frame", {"rgb_b64": b64}, admin_only=True)

    engine.set_studio_preview_callback(_on_studio_preview_rgb)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        ws_hub.bind_loop(asyncio.get_running_loop())
        engine.start()
        status_task = asyncio.create_task(_ws_status_publisher())
        try:
            yield
        finally:
            status_task.cancel()
            try:
                await status_task
            except asyncio.CancelledError:
                pass
            engine.stop()

    app = FastAPI(
        title="TetraManager — TetraLED",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    yt_downloader = YouTubeDownloadManager(engine.media_dir)
    app.state.engine = engine
    app.state.ws_hub = ws_hub
    app.state.yt_downloader = yt_downloader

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
  <meta name="theme-color" content="#0b0f17" />
  <meta name="apple-mobile-web-app-capable" content="yes" />
  <meta name="apple-mobile-web-app-title" content="TetraLED" />
  <title>Sign In · TetraManager</title>
  <link rel="icon" type="image/png" sizes="192x192" href="/static/icon-192.png" />
  <link rel="icon" type="image/x-icon" href="/favicon.ico" />
  <link rel="icon" type="image/svg+xml" href="/static/icon.svg" />
  <link rel="apple-touch-icon" sizes="180x180" href="/apple-touch-icon.png" />
  <link rel="manifest" href="/manifest.webmanifest" />
  <style>
    :root {{ --bg:#0b0d14; --panel:#141824; --border:#252c40; --text:#eef2ff; --muted:#8c96b2; --accent:#f5b95b; --cyan:#38e4ff; }}
    * {{ box-sizing:border-box; }}
    body {{ margin:0; min-height:100vh; display:flex; align-items:center; justify-content:center; padding:16px;
           background:radial-gradient(circle at top, #171d2e 0%, var(--bg) 62%); color:var(--text);
           font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif; }}
    .card {{ width:100%; max-width:380px; background:var(--panel); border:1px solid var(--border);
            border-radius:14px; padding:26px; box-shadow:0 24px 64px rgba(0,0,0,.6); }}
    .brand {{ display:flex; align-items:center; gap:11px; margin-bottom:18px; }}
    .brand-icon {{ width:32px; height:32px; border-radius:8px; flex-shrink:0; box-shadow:0 2px 12px rgba(56,228,255,.25); }}
    h1 {{ margin:0; font-size:1.22rem; font-weight:700; }}
    .sub {{ color:var(--muted); font-size:.82rem; margin-top:2px; }}
    label {{ display:flex; flex-direction:column; gap:6px; font-size:.82rem; color:var(--muted); margin-bottom:13px; }}
    .pw-wrap {{ position:relative; display:flex; align-items:center; width:100%; }}
    .pw-wrap input {{ width:100%; background:#0e121b; color:var(--text); border:1px solid var(--border);
                      border-radius:9px; padding:10px 40px 10px 12px; font-size:.94rem; outline:none; }}
    .pw-wrap input:focus {{ border-color:var(--cyan); }}
    .pw-eye {{ position:absolute; right:6px; top:50%; transform:translateY(-50%); width:30px; height:30px;
               padding:0; border:none; border-radius:7px; background:transparent; color:var(--muted);
               display:inline-flex; align-items:center; justify-content:center; cursor:pointer; }}
    .pw-eye:hover, .pw-eye:focus-visible {{ color:var(--text); background:rgba(255,255,255,.08); outline:none; }}
    .pw-eye svg {{ width:18px; height:18px; stroke:currentColor; fill:none; stroke-width:2;
                   stroke-linecap:round; stroke-linejoin:round; pointer-events:none; }}
    .pw-eye .eye-off {{ display:none; }}
    .pw-eye.is-visible .eye-on {{ display:none; }}
    .pw-eye.is-visible .eye-off {{ display:block; }}
    .chk {{ flex-direction:row; align-items:center; gap:8px; cursor:pointer; }}
    .chk input {{ width:auto; margin:0; }}
    button[type=submit], .btn-guest {{ width:100%; padding:10px 14px; border-radius:9px; border:none; cursor:pointer; font-size:.92rem;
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
      <img src="/static/icon-192.png" alt="TetraLED" class="brand-icon" />
      <div>
        <h1>TetraManager</h1>
        <div class="sub">Sign in to unlock admin controls</div>
      </div>
    </div>
    <form id="f">
      <label>Admin Password
        <div class="pw-wrap">
          <input id="pw" type="password" required autofocus autocomplete="current-password" placeholder="Enter password" />
          <button type="button" id="pwToggle" class="pw-eye" aria-label="Show password" aria-pressed="false" title="Show password">
            <svg class="eye-on" viewBox="0 0 24 24" aria-hidden="true"><path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z"/><circle cx="12" cy="12" r="3"/></svg>
            <svg class="eye-off" viewBox="0 0 24 24" aria-hidden="true"><path d="M17.94 17.94A10.07 10.07 0 0 1 12 20c-7 0-11-8-11-8a18.45 18.45 0 0 1 5.06-5.94M9.9 4.24A9.12 9.12 0 0 1 12 4c7 0 11 8 11 8a18.5 18.5 0 0 1-2.16 3.19m-6.72-1.07a3 3 0 1 1-4.24-4.24"/><line x1="1" y1="1" x2="23" y2="23"/></svg>
          </button>
        </div>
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
    document.getElementById("pwToggle").addEventListener("click", (e) => {{
      e.preventDefault();
      const inp = document.getElementById("pw");
      const btn = document.getElementById("pwToggle");
      const show = inp.type === "password";
      inp.type = show ? "text" : "password";
      btn.classList.toggle("is-visible", show);
      btn.setAttribute("aria-pressed", show ? "true" : "false");
      btn.setAttribute("aria-label", show ? "Hide password" : "Show password");
      btn.title = show ? "Hide password" : "Show password";
      inp.focus();
    }});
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

    # Public icon & PWA manifest assets (zero app JS/CSS/API data; required on Login screen & Home Screen bookmarks)
    PUBLIC_ICON_PATHS = {
        "/favicon.ico",
        "/apple-touch-icon.png",
        "/apple-touch-icon-precomposed.png",
        "/manifest.webmanifest",
        "/static/icon.svg",
        "/static/icon-180.png",
        "/static/icon-192.png",
        "/static/icon-512.png",
        "/static/favicon.ico",
        "/static/manifest.webmanifest",
    }

    # Strict default-deny allowlist for Guest Mode: live lighting & playback controls ONLY!
    GUEST_GET_PATHS = {
        "/",
        *PUBLIC_ICON_PATHS,
        "/api/auth/status",
        "/api/status",
        "/api/config",
        "/api/controllers",
        "/api/plugins",
        "/api/scenes",
        "/api/effect-presets",
        "/api/virtual-strips",
        "/api/groups",
        "/api/shows",
    }
    GUEST_GET_PATTERNS = (
        re.compile(r"^/api/plugins/[a-zA-Z0-9_-]+/ui\.js$"),
        re.compile(r"^/api/plugins/[a-zA-Z0-9_-]+/assets/[a-zA-Z0-9_.-]+$"),
        re.compile(r"^/api/shows/[^/]+/palette$"),
    )
    GUEST_POST_PATHS = {
        "/api/auth/login",
        "/api/auth/guest",
        "/api/auth/logout",
        "/api/lights/master-power",
        "/api/effects/reset-overrides",
        "/api/playback/start",
        "/api/playback/stop",
        "/api/playback/pause",
        "/api/playback/seek",
        "/api/playback/static-lights/reset",
    }
    GUEST_POST_PATTERNS = (
        re.compile(r"^/api/scenes/[^/]+/activate$"),
        re.compile(r"^/api/controllers/[^/]+/power$"),
    )
    GUEST_PATCH_PATTERNS = (
        re.compile(r"^/api/settings$"),
        re.compile(r"^/api/virtual-strips/[^/]+$"),
        re.compile(r"^/api/groups/[^/]+/state$"),
        re.compile(r"^/api/controllers/[^/]+/brightness$"),
        re.compile(r"^/api/controllers/[^/]+/strips/\d+$"),
        re.compile(r"^/api/controllers/[^/]+/strips/\d+/zones/\d+$"),
    )
    GUEST_ALLOWED_SETTINGS_KEYS = {
        "global_brightness",
        "idle_mode",
        "solid_color",
        "solid_blink",
        "test_speed",
        "warm_white",
        "shimmer",
        "color_fx",
        "custom_effect_id",
        "custom_effect_params",
        "home_bpm",
    }

    def _is_guest_route_allowed(method: str, path: str) -> bool:
        m = method.upper()
        if m == "GET":
            if path in GUEST_GET_PATHS or path.startswith("/static/"):
                return True
            if any(p.match(path) for p in GUEST_GET_PATTERNS):
                return True
            return engine.plugins.is_guest_route_allowed(m, path)
        if m == "POST":
            if path in GUEST_POST_PATHS or any(p.match(path) for p in GUEST_POST_PATTERNS):
                return True
            return engine.plugins.is_guest_route_allowed(m, path)
        if m == "PATCH":
            if any(p.match(path) for p in GUEST_PATCH_PATTERNS):
                return True
            return engine.plugins.is_guest_route_allowed(m, path)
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
                if path in PUBLIC_ICON_PATHS and request.method == "GET":
                    return await call_next(request)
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

    @app.get("/favicon.ico")
    async def favicon_ico():
        return FileResponse(os.path.join(static_dir, "favicon.ico"), media_type="image/x-icon")

    @app.get("/apple-touch-icon.png")
    @app.get("/apple-touch-icon-precomposed.png")
    async def apple_touch_icon():
        return FileResponse(os.path.join(static_dir, "icon-180.png"), media_type="image/png")

    @app.get("/manifest.webmanifest")
    async def web_manifest():
        return FileResponse(
            os.path.join(static_dir, "manifest.webmanifest"),
            media_type="application/manifest+json",
        )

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
        bridge_st = engine.ddp_bridge.get_status()
        bridge_st["enabled"] = engine.security.is_ddp_bridge_enabled()
        return {
            **pub,
            "counts": counts,
            "nodes": nodes_sec,
            "bridge": bridge_st,
            "sync_auth_requests": engine.time_sync.auth_requests_handled,
            "sync_auth_errors": engine.time_sync.auth_errors,
        }

    @app.get("/api/security/status")
    async def get_security_status(request: Request):
        summary = _build_security_summary()
        summary["client_ip"] = request.client.host if request.client else ""
        dcfg = engine.security.get_domain_config(include_secrets=False)
        tls_st = engine.tls_router.get_status()
        summary["custom_domain"] = {
            "enabled": dcfg["enabled"],
            "domain": dcfg["domain"],
            "active_sni": tls_st["active_sni"],
            "has_custom_cert": tls_st["has_custom_cert"],
            "days_remaining": (tls_st.get("cert") or {}).get("days_remaining"),
            "issuer": (tls_st.get("cert") or {}).get("issuer", ""),
        }
        return summary

    app.include_router(create_domain_router(engine, ws_hub))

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
            password_changed = req.password is not None and req.password != ""
            if password_changed:
                engine.security.set_ui_password(req.password, enable=req.enabled)
            else:
                engine.security.set_ui_auth_enabled(req.enabled)
            if req.guest_mode_enabled is not None:
                engine.security.set_guest_mode_enabled(req.guest_mode_enabled)
                if not req.guest_mode_enabled:
                    await ws_hub.disconnect_guests()
            if password_changed or req.enabled:
                await ws_hub.disconnect_matching(
                    lambda c: _get_ws_role(c.ws) != c.role,
                    code=4401,
                    reason="Authentication updated",
                )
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
        if req.ddp_bridge_enabled is not None or req.ddp_bridge_allowed_ips is not None:
            engine.ddp_bridge.clear_blocked()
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
    # ESP32 Browser Serial Flasher Firmware API (admin-only)
    # ------------------------------------------------------------------
    _FW_MAX_BYTES = 16 * 1024 * 1024
    _FW_ALLOWED_PARTS = frozenset({"bootloader", "partitions", "boot_app0", "app", "merged"})
    _FW_FLASH_MODES = {0: "qio", 1: "qout", 2: "dio", 3: "dout"}
    _FW_FLASH_FREQS = {0: "40m", 1: "26m", 2: "20m", 15: "80m"}
    _FW_FLASH_SIZES = {0: "1MB", 1: "2MB", 2: "4MB", 3: "8MB", 4: "16MB", 5: "32MB", 6: "64MB", 7: "128MB"}
    _FW_CHIP_ID_MAP = {
        0x0000: "ESP32",
        0x0002: "ESP32-S2",
        0x0005: "ESP32-C3",
        0x0009: "ESP32-S3",
        0x000C: "ESP32-C2",
        0x000D: "ESP32-C6",
        0x0010: "ESP32-H2",
    }
    _FW_CHIP_NAME_MAP = {
        "esp32": "ESP32",
        "esp32s2": "ESP32-S2",
        "esp32-s2": "ESP32-S2",
        "esp32s3": "ESP32-S3",
        "esp32-s3": "ESP32-S3",
        "esp32c2": "ESP32-C2",
        "esp32-c2": "ESP32-C2",
        "esp32c3": "ESP32-C3",
        "esp32-c3": "ESP32-C3",
        "esp32c6": "ESP32-C6",
        "esp32-c6": "ESP32-C6",
        "esp32h2": "ESP32-H2",
        "esp32-h2": "ESP32-H2",
    }
    _FW_CHIP_BL_ADDR = {
        "ESP32": 0x1000,
        "ESP32-S2": 0x1000,
        "ESP32-S3": 0x0,
        "ESP32-C2": 0x0,
        "ESP32-C3": 0x0,
        "ESP32-C6": 0x0,
        "ESP32-H2": 0x0,
    }

    def _read_fw_version() -> str:
        repo_root = os.path.dirname(os.path.abspath(engine.base_dir))
        cfg_h = os.path.join(repo_root, "tetranode", "esp32", "config.h")
        if os.path.isfile(cfg_h):
            try:
                with open(cfg_h, "r", encoding="utf-8", errors="ignore") as fh:
                    text = fh.read(16384)
                m = re.search(r'#define\s+TETRANODE_FW_VERSION\s+"([^"]+)"', text)
                if m:
                    return m.group(1).strip()
            except OSError:
                pass
        return "unknown"

    def _read_fw_file_bounded(path: str) -> Optional[bytes]:
        try:
            st = os.stat(path)
            if not os.path.isfile(path) or st.st_size <= 0 or st.st_size > _FW_MAX_BYTES:
                return None
            with open(path, "rb") as fh:
                return fh.read(st.st_size)
        except OSError:
            return None

    def _inspect_esp32_fw_dir(fw_dir: str, include_bytes: bool = False) -> tuple[Dict[str, Any], Dict[str, bytes]]:
        blobs: Dict[str, bytes] = {}
        empty_meta: Dict[str, Any] = {
            "available": False,
            "has_factory_image": False,
            "preserves_nvs": False,
            "chip_family": "ESP32",
            "version": _read_fw_version(),
            "total_bytes": 0,
            "updated_at": 0.0,
            "flash_mode": "dio",
            "flash_freq": "80m",
            "flash_size": "4MB",
            "parts": [],
            "missing": ["bootloader", "partitions", "boot_app0", "app"],
        }
        if not os.path.isdir(fw_dir):
            return empty_meta, blobs

        p_bl = os.path.join(fw_dir, "esp32.ino.bootloader.bin")
        p_pt = os.path.join(fw_dir, "esp32.ino.partitions.bin")
        p_ba = os.path.join(fw_dir, "boot_app0.bin")
        p_app = os.path.join(fw_dir, "esp32.ino.bin")
        p_merged = os.path.join(fw_dir, "esp32.ino.merged.bin")

        bl_raw = _read_fw_file_bounded(p_bl)
        if bl_raw is not None and (len(bl_raw) < 16 or bl_raw[0] != 0xE9):
            bl_raw = None
        pt_raw = _read_fw_file_bounded(p_pt)
        if pt_raw is not None and (len(pt_raw) < 32 or pt_raw[:2] != b"\xaa\x50"):
            pt_raw = None
        app_raw = _read_fw_file_bounded(p_app)
        if app_raw is not None and (len(app_raw) < 16 or app_raw[0] != 0xE9):
            app_raw = None
        ba_raw = _read_fw_file_bounded(p_ba)
        if ba_raw is not None and len(ba_raw) != 0x2000:
            ba_raw = None

        # Parse Arduino/esptool flash_args & ESP-IDF extended image header when present so
        # non-classic targets (e.g. ESP32-S3 bootloader at 0x0) are never advertised as ESP32 @ 0x1000.
        bl_addr, pt_addr, ba_addr, app_addr = 0x1000, 0x8000, 0xE000, 0x10000
        args_chip: Optional[str] = None
        has_flash_args = False
        p_flash_args = os.path.join(fw_dir, "flash_args")
        if os.path.isfile(p_flash_args):
            try:
                with open(p_flash_args, "r", encoding="utf-8", errors="ignore") as fh:
                    fa_tokens = fh.read(16384).split()
                has_flash_args = True
                ti = 0
                while ti < len(fa_tokens):
                    tok = fa_tokens[ti]
                    if tok == "--chip" and ti + 1 < len(fa_tokens):
                        args_chip = _FW_CHIP_NAME_MAP.get(fa_tokens[ti + 1].strip().lower(), args_chip)
                        ti += 2
                        continue
                    if tok.lower().startswith("0x") and ti + 1 < len(fa_tokens):
                        try:
                            addr_val = int(tok, 16)
                        except ValueError:
                            addr_val = -1
                        fname = os.path.basename(fa_tokens[ti + 1]).lower()
                        if addr_val >= 0:
                            if fname.endswith(".bootloader.bin"):
                                bl_addr = addr_val
                            elif fname.endswith(".partitions.bin"):
                                pt_addr = addr_val
                            elif fname == "boot_app0.bin":
                                ba_addr = addr_val
                            elif fname.endswith(".ino.bin"):
                                app_addr = addr_val
                        ti += 2
                        continue
                    ti += 1
            except OSError:
                pass

        def _detect_img_chip(raw: Optional[bytes]) -> Optional[str]:
            if raw is None or len(raw) < 24 or raw[0] != 0xE9:
                return None
            if raw[23] not in (0, 1):
                return None
            cid = raw[12] | (raw[13] << 8)
            return _FW_CHIP_ID_MAP.get(cid)

        bl_chip = _detect_img_chip(bl_raw)
        app_chip = _detect_img_chip(app_raw)
        detected_chip = args_chip or bl_chip or app_chip
        if not has_flash_args and detected_chip in _FW_CHIP_BL_ADDR:
            bl_addr = _FW_CHIP_BL_ADDR[detected_chip]
        chip_mismatch = False
        if bl_chip and app_chip and bl_chip != app_chip:
            chip_mismatch = True
        if args_chip and bl_chip and args_chip != bl_chip:
            chip_mismatch = True
        if args_chip and app_chip and args_chip != app_chip:
            chip_mismatch = True
        if has_flash_args and detected_chip in _FW_CHIP_BL_ADDR and bl_addr != _FW_CHIP_BL_ADDR[detected_chip]:
            chip_mismatch = True
        if has_flash_args and bl_addr != 0x1000 and detected_chip is None:
            chip_mismatch = True
        if chip_mismatch:
            return empty_meta, blobs
        if detected_chip:
            empty_meta["chip_family"] = detected_chip

        mtimes: List[float] = []
        for p, raw in ((p_bl, bl_raw), (p_pt, pt_raw), (p_ba, ba_raw), (p_app, app_raw)):
            if raw is not None:
                try:
                    mtimes.append(os.path.getmtime(p))
                except OSError:
                    pass

        merged_valid = False
        if os.path.isfile(p_merged):
            try:
                mst = os.stat(p_merged)
                if max(bl_addr + 4, pt_addr + 2, 0x11000) <= mst.st_size <= _FW_MAX_BYTES:
                    with open(p_merged, "rb") as fh:
                        fh.seek(bl_addr)
                        hdr_bl = fh.read(24)
                        fh.seek(pt_addr)
                        hdr_pt = fh.read(2)
                        merged_valid = (len(hdr_bl) >= 4 and hdr_bl[0] == 0xE9 and hdr_pt == b"\xaa\x50")
                        if merged_valid and not detected_chip:
                            mc = _detect_img_chip(hdr_bl)
                            if mc:
                                empty_meta["chip_family"] = mc
                        if merged_valid and ba_raw is None and mst.st_size >= ba_addr + 0x2000:
                            fh.seek(ba_addr)
                            cand_ba = fh.read(0x2000)
                            if len(cand_ba) == 0x2000 and cand_ba.rstrip(b"\xff"):
                                ba_raw = cand_ba
                                mtimes.append(mst.st_mtime)
            except OSError:
                merged_valid = False

        def _make_part(part_id: str, label: str, address: int, raw: bytes) -> Dict[str, Any]:
            if include_bytes:
                blobs[part_id] = raw
            return {
                "id": part_id,
                "label": label,
                "address": address,
                "address_hex": hex(address),
                "size": len(raw),
                "sha256": hashlib.sha256(raw).hexdigest(),
                "md5": hashlib.md5(raw).hexdigest(),
                "url": f"/api/firmware/esp32/part/{part_id}",
            }

        def _decode_header(hdr: bytes) -> None:
            if len(hdr) >= 4 and hdr[0] == 0xE9:
                empty_meta["flash_mode"] = _FW_FLASH_MODES.get(hdr[2], "dio")
                empty_meta["flash_size"] = _FW_FLASH_SIZES.get((hdr[3] >> 4) & 0x0F, "4MB")
                empty_meta["flash_freq"] = _FW_FLASH_FREQS.get(hdr[3] & 0x0F, "80m")

        parts: List[Dict[str, Any]] = []
        if bl_raw is not None and pt_raw is not None and ba_raw is not None and app_raw is not None:
            _decode_header(bl_raw[:4])
            parts = [
                _make_part("bootloader", "Bootloader", bl_addr, bl_raw),
                _make_part("partitions", "Partition Table", pt_addr, pt_raw),
                _make_part("boot_app0", "OTA Boot Data", ba_addr, ba_raw),
                _make_part("app", "TetraNode App", app_addr, app_raw),
            ]
            empty_meta.update(
                available=True,
                has_factory_image=True,
                preserves_nvs=True,
                total_bytes=sum(pt["size"] for pt in parts),
                updated_at=max(mtimes) if mtimes else 0.0,
                parts=parts,
                missing=[],
            )
            return empty_meta, blobs

        if merged_valid:
            merged_raw = _read_fw_file_bounded(p_merged)
            if merged_raw is not None:
                trimmed_len = len(merged_raw.rstrip(b"\xff"))
                if trimmed_len > 0:
                    rounded = min(len(merged_raw), (trimmed_len + 4095) & ~4095)
                    trimmed = merged_raw[:rounded]
                    _decode_header(trimmed[bl_addr : bl_addr + 4])
                    parts = [_make_part("merged", "Merged Factory Image", 0x0, trimmed)]
                    try:
                        mt = os.path.getmtime(p_merged)
                    except OSError:
                        mt = 0.0
                    empty_meta.update(
                        available=True,
                        has_factory_image=True,
                        preserves_nvs=False,
                        total_bytes=len(trimmed),
                        updated_at=mt,
                        parts=parts,
                        missing=[],
                    )
                    return empty_meta, blobs

        if app_raw is not None:
            _decode_header(app_raw[:4])
            parts = [_make_part("app", "TetraNode App (OTA-only)", app_addr, app_raw)]
            empty_meta.update(
                available=True,
                has_factory_image=False,
                preserves_nvs=True,
                total_bytes=len(app_raw),
                updated_at=max(mtimes) if mtimes else 0.0,
                parts=parts,
                missing=[
                    k
                    for k, raw in (("bootloader", bl_raw), ("partitions", pt_raw), ("boot_app0", ba_raw))
                    if raw is None
                ],
            )
        return empty_meta, blobs

    def _resolve_esp32_firmware(include_bytes: bool = False) -> tuple[Dict[str, Any], Dict[str, bytes]]:
        env_dir = os.environ.get("TETRALED_FIRMWARE_DIR", "").strip()
        if env_dir:
            return _inspect_esp32_fw_dir(env_dir, include_bytes=include_bytes)
        base_abs = os.path.abspath(engine.base_dir)
        repo_root = os.path.dirname(base_abs)
        candidates = [
            os.path.join(repo_root, "tetranode", "build"),
            os.path.join(base_abs, "data", "firmware"),
        ]
        fallback: Optional[tuple[Dict[str, Any], Dict[str, bytes]]] = None
        for cand in candidates:
            meta, blobs = _inspect_esp32_fw_dir(cand, include_bytes=include_bytes)
            if meta["has_factory_image"]:
                return meta, blobs
            if meta["available"] and fallback is None:
                fallback = (meta, blobs)
        if fallback is not None:
            return fallback
        return _inspect_esp32_fw_dir(candidates[0], include_bytes=False)

    @app.get("/api/firmware/esp32/info")
    async def api_firmware_esp32_info():
        meta, _ = await asyncio.to_thread(_resolve_esp32_firmware, False)
        return meta

    @app.get("/api/firmware/esp32/part/{part_id}")
    async def api_firmware_esp32_part(part_id: str):
        if part_id not in _FW_ALLOWED_PARTS:
            raise HTTPException(status_code=404, detail="Firmware part not found")
        meta, blobs = await asyncio.to_thread(_resolve_esp32_firmware, True)
        raw = blobs.get(part_id)
        if raw is None:
            raise HTTPException(status_code=404, detail="Firmware part not available")
        part_meta = next((p for p in meta["parts"] if p["id"] == part_id), None)
        headers = {"Content-Disposition": f'attachment; filename="tetranode-esp32-{part_id}.bin"'}
        if part_meta:
            headers["X-Content-SHA256"] = part_meta["sha256"]
            headers["X-Content-MD5"] = part_meta["md5"]
        return Response(content=raw, media_type="application/octet-stream", headers=headers)

    # ------------------------------------------------------------------
    # Status & global settings (with strict Guest Mode privacy filtering)
    # ------------------------------------------------------------------
    def _redact_effect_dict_for_guest(
        eff_dict: Optional[Dict[str, Any]], priv_cids: set[str]
    ) -> Optional[Dict[str, Any]]:
        if not isinstance(eff_dict, dict) or not priv_cids:
            return eff_dict
        out_e = dict(eff_dict)
        if str(out_e.get("custom_effect_id") or "").strip() in priv_cids:
            out_e["custom_effect_id"] = ""
            out_e["custom_effect_params"] = {}
        return out_e

    def _filter_controller_for_guest(ctrl: ControllerConfig) -> Optional[Dict[str, Any]]:
        if ctrl.visibility == "invisible":
            return None
        priv_cids = engine._private_custom_effect_ids()
        strips_out: List[Dict[str, Any]] = []
        for si, s in enumerate(ctrl.strips):
            if s.visibility == "invisible":
                continue
            sd = s.model_dump()
            sd["strip_idx"] = si
            if sd.get("effect"):
                sd["effect"] = _redact_effect_dict_for_guest(sd["effect"], priv_cids)
            if s.zones:
                zones_out = []
                for zi, z in enumerate(s.zones):
                    if z.visibility == "invisible":
                        continue
                    zd = {**z.model_dump(), "zone_idx": zi}
                    if zd.get("effect"):
                        zd["effect"] = _redact_effect_dict_for_guest(zd["effect"], priv_cids)
                    zones_out.append(zd)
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

    def _filter_group_for_guest(
        grp: LightGroup, inv_ids: set[str], inv_gids: Optional[set[str]] = None
    ) -> Optional[Dict[str, Any]]:
        if grp.visibility == "invisible" or (inv_gids is not None and grp.id in inv_gids):
            return None
        vis_members = [m for m in grp.members if m not in inv_ids]
        if grp.members and not vis_members:
            return None
        gd = grp.model_dump()
        gd["members"] = vis_members
        if inv_gids is not None and gd.get("parent_id") in inv_gids:
            gd["parent_id"] = ""
        if gd.get("effect"):
            gd["effect"] = _redact_effect_dict_for_guest(gd["effect"], engine._private_custom_effect_ids())
        return gd

    def _filter_scene_for_guest(
        sc: SceneItem, priv_ids: set[str], priv_gids: set[str]
    ) -> Optional[Dict[str, Any]]:
        if sc.private:
            return None
        priv_cids = engine._private_custom_effect_ids()
        sd = sc.model_dump()
        if str(sd.get("custom_effect_id") or "").strip() in priv_cids:
            sd["custom_effect_id"] = ""
            sd["custom_effect_params"] = {}
        lights_out = {}
        for k, v in (sd.get("lights") or {}).items():
            if k in priv_ids:
                continue
            if isinstance(v, dict) and v.get("effect"):
                v = {**v, "effect": _redact_effect_dict_for_guest(v["effect"], priv_cids)}
            lights_out[k] = v
        groups_out = {}
        for k, v in (sd.get("groups") or {}).items():
            if k in priv_gids:
                continue
            if isinstance(v, dict) and v.get("effect"):
                v = {**v, "effect": _redact_effect_dict_for_guest(v["effect"], priv_cids)}
            groups_out[k] = v
        sd["lights"] = lights_out
        sd["groups"] = groups_out
        return sd

    def _redact_config_for_guest(cfg_obj: AppConfig) -> Dict[str, Any]:
        priv_ids = engine.get_private_member_ids(cfg_obj)
        priv_gids = engine.get_private_group_ids(cfg_obj, priv_ids)
        inv_ids = engine.get_invisible_member_ids(cfg_obj)
        inv_gids = engine.get_invisible_group_ids(cfg_obj, inv_ids)
        priv_cids = engine._private_custom_effect_ids()
        out = cfg_obj.model_dump()
        if str(out.get("custom_effect_id") or "").strip() in priv_cids:
            out["custom_effect_id"] = ""
            out["custom_effect_params"] = {}
        out["plugin_configs"] = engine.plugins.redact_plugin_configs_for_guest(cfg_obj)
        out.pop("plugins_initialized", None)
        out.pop("preferred_audio_sink", None)
        out.pop("audio_output_profiles", None)
        out["controllers"] = [
            cd for c in cfg_obj.controllers if (cd := _filter_controller_for_guest(c)) is not None
        ]
        out["groups"] = [
            gd for g in cfg_obj.groups if (gd := _filter_group_for_guest(g, inv_ids, inv_gids)) is not None
        ]
        out.pop("dismissed_auto_groups", None)
        out.pop("auto_groups_initialized", None)
        out.pop("home_lights_initialized", None)
        inv_group_keys = {f"group:{gid}" for gid in inv_gids}
        out["home_lights"] = [
            k for k in (cfg_obj.home_lights or []) if k not in inv_ids
        ]
        out["home_order"] = [
            k for k in (cfg_obj.home_order or []) if k not in inv_ids and k not in inv_group_keys
        ]
        out["scenes"] = [
            sd for s in cfg_obj.scenes if (sd := _filter_scene_for_guest(s, priv_ids, priv_gids)) is not None
        ]
        out["shows"] = [s.model_dump() for s in cfg_obj.shows if not s.private]
        pub_presets = []
        for ep in (cfg_obj.effect_presets or []):
            if ep.private:
                continue
            try:
                engine._ensure_guest_effect_allowed(ep.effect)
            except PermissionError:
                continue
            epd = ep.model_dump()
            if epd.get("effect"):
                epd["effect"] = _redact_effect_dict_for_guest(epd["effect"], priv_cids)
            pub_presets.append(epd)
        out["effect_presets"] = pub_presets
        vis_vstrips = []
        for vs in (cfg_obj.virtual_strips or []):
            lid = f"virtual:{vs.id}"
            if lid in inv_ids:
                continue
            vd = vs.model_dump()
            if vd.get("effect"):
                vd["effect"] = _redact_effect_dict_for_guest(vd["effect"], priv_cids)
            if lid in priv_ids:
                vd["private"] = True
                vd["visibility"] = "private"
            vis_vstrips.append(vd)
        out["virtual_strips"] = vis_vstrips
        priv_group_keys = {f"group:{gid}" for gid in priv_gids}
        out["master_power_memory"] = {
            k: bool(v)
            for k, v in (cfg_obj.master_power_memory or {}).items()
            if k not in priv_ids and k not in priv_group_keys
        }
        out["light_icons"] = {
            k: v
            for k, v in (cfg_obj.light_icons or {}).items()
            if k not in inv_ids
        }
        out["default_open_lights"] = [
            k for k in (cfg_obj.default_open_lights or []) if k not in inv_ids
        ]
        return out

    def _dump_config_for_role(cfg_obj: AppConfig, is_guest: bool) -> Dict[str, Any]:
        if is_guest:
            return _redact_config_for_guest(cfg_obj)
        out = cfg_obj.model_dump()
        out["plugin_configs"] = engine.plugins.redact_plugin_configs_for_admin(cfg_obj)
        return out

    @app.get("/api/status")
    async def get_status(request: Request):
        st = engine.get_status()
        if getattr(request.state, "auth_role", "admin") == "guest":
            cfg = engine.get_config()
            st.pop("security", None)
            st.pop("active_audio_sink", None)
            if isinstance(st.get("bridge"), dict):
                st["bridge"] = {
                    **st["bridge"],
                    "source_ip": "",
                    "blocked_packets": 0,
                    "blocked_active": False,
                    "blocked_source_ip": "",
                    "blocked_reason": "",
                    "blocked_age_sec": None,
                }
            st["custom_effects_count"] = engine._count_custom_effects(cfg, exclude_private=True)
            active_sid = st.get("active_scene_id") or ""
            if active_sid:
                sc = next((s for s in cfg.scenes if s.id == active_sid), None)
                if sc is None or sc.private:
                    st["active_scene_id"] = ""
            active_show = st.get("active_show")
            if st.get("active_media") is not None:
                st["active_media"] = None
                if st.get("mode") == "idle":
                    st["position_sec"] = 0.0
                    st["duration_sec"] = 0.0
                    st["paused"] = False
                    st["loop"] = False
            if isinstance(active_show, dict) and active_show.get("private"):
                st["active_show"] = None
                st["mode"] = "idle"
                st["position_sec"] = 0.0
                st["duration_sec"] = 0.0
                st["paused"] = False
                if isinstance(st.get("static_playback"), dict):
                    st["static_playback"] = {
                        **st["static_playback"],
                        "active": False,
                        "overrides_count": 0,
                    }
            elif isinstance(st.get("static_playback"), dict):
                st["static_playback"] = {
                    **st["static_playback"],
                    "overrides_count": engine.get_public_playback_override_count(guest_mode=True),
                }
        return st

    @app.get("/api/config")
    async def get_config(request: Request):
        cfg = engine.get_config()
        is_guest = getattr(request.state, "auth_role", "admin") == "guest"
        return _dump_config_for_role(cfg, is_guest)

    @app.patch("/api/settings")
    async def patch_settings(payload: Dict[str, Any], request: Request):
        is_guest = getattr(request.state, "auth_role", "admin") == "guest"
        clean_payload = dict(payload or {})
        live = bool(clean_payload.pop("live", False))
        if is_guest:
            forbidden = [k for k in clean_payload.keys() if k not in GUEST_ALLOWED_SETTINGS_KEYS]
            if forbidden:
                raise HTTPException(
                    status_code=403,
                    detail=f"Guest Mode cannot change system settings ({', '.join(forbidden)})",
                )
            # Prevent guests from changing ambient streaming FPS inside warm_white
            if isinstance(clean_payload.get("warm_white"), dict) and "fps" in clean_payload["warm_white"]:
                ww_clean = dict(clean_payload["warm_white"])
                ww_clean.pop("fps", None)
                clean_payload["warm_white"] = ww_clean
            eff_mode = str(clean_payload.get("idle_mode") or engine.get_config().idle_mode or "")
            cid_req = str(clean_payload.get("custom_effect_id") or "").strip()
            if cid_req and engine._is_private_custom_effect_id(cid_req):
                if eff_mode == "custom_effect":
                    raise HTTPException(status_code=403, detail="This custom effect is private")
                clean_payload["custom_effect_id"] = ""
                clean_payload["custom_effect_params"] = {}
        if not live:
            logger.info("Settings updated via API: %s", clean_payload)
        updated = (
            engine.update_settings(clean_payload, defer_save=True)
            if live
            else await asyncio.to_thread(engine.update_settings, clean_payload, False)
        )
        if any(k in clean_payload for k in ("node_frame_interp", "enable_dithering", "enable_white_dithering")):
            targets = [c for c in updated.controllers if c.ip]
            if targets:
                await asyncio.gather(
                    *(
                        engine.controllers.push_render_options(
                            c,
                            frame_interp=updated.node_frame_interp if "node_frame_interp" in clean_payload else None,
                            temporal_dither=updated.enable_dithering if "enable_dithering" in clean_payload else None,
                            white_dither=updated.enable_white_dithering if "enable_white_dithering" in clean_payload else None,
                        )
                        for c in targets
                    ),
                    return_exceptions=True,
                )
        if any(
            k in clean_payload
            for k in (
                "show_static_lights_mode",
                "show_static_lights_dim_pct",
                "show_static_lights_exclude_private",
                "show_static_lights_apply_sequencer",
                "show_static_lights_apply_bridge",
            )
        ):
            await ws_hub.broadcast_event("state_changed", {"scope": "all"})
        else:
            await ws_hub.broadcast_event("state_changed", {"scope": "config"})
        return _dump_config_for_role(updated, is_guest)

    # ------------------------------------------------------------------
    # Controllers & multi-strip configuration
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
                        "fseq_end_channel": ctrl.fseq_end_channel(),
                        "telemetry": telem_out,
                    }
                )
        return {"controllers": result}

    @app.get("/api/controllers/live-status")
    async def get_controllers_live_status():
        """Poll fresh authenticated `/api/status` directly from every enabled TetraNode.

        Used by hardware validation and diagnostics so paired/encrypted nodes are queried with
        valid HMAC/AES-GCM credentials rather than failing direct unauthenticated HTTP GETs.
        """
        cfg = engine.get_config()
        enabled_ctrls = [c for c in cfg.controllers if c.enabled and c.ip]

        async def _poll_one(c: ControllerConfig) -> Tuple[str, Dict[str, Any]]:
            try:
                data = await engine.controllers._signed_get(
                    c.ip, "/api/status", node_id=c.id, timeout=2.2
                )
                if isinstance(data, dict):
                    return c.id, {"ok": True, "status": data, "error_kind": "", "error": ""}
                return c.id, {"ok": False, "status": None, "error_kind": "http", "error": "invalid status payload"}
            except Exception as exc:
                msg = str(exc)
                low = msg.lower()
                if (
                    "401" in msg
                    or "403" in msg
                    or "fleet password" in low
                    or "decrypt" in low
                    or "auth" in low
                ):
                    kind = "auth"
                elif "timeout" in low or "timed out" in low:
                    kind = "timeout"
                elif "404" in msg or "500" in msg or "http" in low:
                    kind = "http"
                else:
                    kind = "unreachable"
                return c.id, {"ok": False, "status": None, "error_kind": kind, "error": msg}

        pairs = await asyncio.gather(*(_poll_one(c) for c in enabled_ctrls))
        nodes: Dict[str, Dict[str, Any]] = {}
        errors: Dict[str, Dict[str, str]] = {}
        for cid, entry in pairs:
            if entry["ok"] and isinstance(entry.get("status"), dict):
                nodes[cid] = entry["status"]
            else:
                errors[cid] = {
                    "kind": str(entry.get("error_kind") or "unreachable"),
                    "error": str(entry.get("error") or ""),
                }
        return {"ts": time.time(), "nodes": nodes, "errors": errors}

    @app.post("/api/controllers")
    async def save_controller(
        ctrl: ControllerConfig,
        push: bool = Query(default=True, description="Also push strip config to ESP32 over HTTP"),
    ):
        if not ctrl.id:
            ctrl.id = uuid.uuid4().hex[:12]
        try:
            engine.validate_controller_relay(ctrl)
            engine.validate_controller_channels(ctrl)
            telem_cur = engine.controllers.get_telemetry_map().get(ctrl.id)
            if telem_cur is not None and telem_cur.max_strips > 0:
                hw_count = len(ctrl.hardware_strips())
                if hw_count > telem_cur.max_strips:
                    raise ValueError(
                        f"Controller '{ctrl.name}' has {hw_count} physical GPIO outputs, "
                        f"exceeding this board's hardware max_strips ({telem_cur.max_strips})"
                    )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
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
        await ws_hub.broadcast_event("state_changed", {"scope": "all"})
        return {"ok": True}

    @app.post("/api/controllers/{controller_id}/duplicate")
    async def duplicate_controller(
        controller_id: str,
        req: ControllerDuplicateRequest,
        push: bool = Query(default=True, description="Also push strip config to duplicated ESP32 if IP is set"),
    ):
        try:
            saved = engine.duplicate_controller(
                controller_id,
                new_ip=req.new_ip,
                new_name=req.new_name,
                new_id=req.new_id,
                copy_memberships=bool(req.copy_memberships),
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        pushed = False
        push_error: Optional[str] = None
        if push and saved.ip:
            try:
                await engine.controllers.push_config(saved)
                pushed = True
            except Exception as exc:
                push_error = str(exc)
        await ws_hub.broadcast_event("state_changed", {"scope": "all"})
        return {"ok": True, "controller": saved.model_dump(), "pushed": pushed, "push_error": push_error}

    _inflight_controller_transfers: set[str] = set()

    @app.post("/api/controllers/{controller_id}/swap")
    async def swap_controller(
        controller_id: str,
        req: ControllerSwapRequest,
        push: bool = Query(default=True, description="Also push updated config(s) to affected ESP32(s)"),
    ):
        lock_keys = {controller_id}
        if req.mode in ("replace", "swap") and (req.target_id or "").strip():
            lock_keys.add(req.target_id.strip())
        if lock_keys & _inflight_controller_transfers:
            raise HTTPException(
                status_code=409,
                detail="A swap/replace involving this node is already in progress. Please wait for it to finish.",
            )
        _inflight_controller_transfers.update(lock_keys)
        try:
            try:
                res = engine.swap_or_replace_controller(
                    controller_id,
                    mode=req.mode,
                    target_id=req.target_id,
                    new_ip=req.new_ip,
                    new_id=req.new_id,
                    swap_ids=bool(req.swap_ids),
                )
            except KeyError as exc:
                raise HTTPException(status_code=404, detail=str(exc))
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc))

            prim = res["primary"]
            sec = res["secondary"]
            logger.info(
                "Controller %s: src=%s target=%s swap_ids=%s -> primary=%s (%s@%s) secondary=%s",
                res["mode"],
                controller_id,
                req.target_id,
                bool(req.swap_ids),
                prim.name,
                prim.id,
                prim.ip,
                f"{sec.name} ({sec.id}@{sec.ip})" if sec is not None else "none",
            )

            pushed_ids: List[str] = []
            push_errors: Dict[str, str] = {}
            if push:
                targets = [c for c in (prim, sec) if c is not None and c.ip]

                async def _push_one(ctrl_obj: ControllerConfig) -> None:
                    try:
                        await engine.controllers.push_config(ctrl_obj)
                        pushed_ids.append(ctrl_obj.id)
                    except Exception as exc:
                        push_errors[ctrl_obj.id] = str(exc)

                if targets:
                    await asyncio.gather(*(_push_one(c) for c in targets))
            await ws_hub.broadcast_event("state_changed", {"scope": "all"})
            return {
                "ok": True,
                "mode": res["mode"],
                "controller": prim.model_dump(),
                "secondary": sec.model_dump() if sec is not None else None,
                "removed_id": res["removed_id"],
                "remapped": res["remapped"],
                "pushed_ids": pushed_ids,
                "push_errors": push_errors,
            }
        finally:
            _inflight_controller_transfers.difference_update(lock_keys)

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

    @app.post("/api/controllers/{controller_id}/white-balance-preview")
    async def preview_strip_white_balance(controller_id: str, req: StripWbPreviewRequest):
        try:
            engine.set_strip_wb_preview(controller_id, req.strip_id, req.white_balance)
            return {"ok": True}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    @app.delete("/api/controllers/{controller_id}/white-balance-preview")
    async def clear_strip_white_balance_preview(controller_id: str):
        engine.clear_strip_wb_preview(controller_id)
        return {"ok": True}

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
            await ws_hub.broadcast_event("state_changed", {"scope": "controllers"})
            out = _filter_controller_for_guest(ctrl) if is_guest else ctrl.model_dump()
            return {"ok": True, "controller": out}
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.patch("/api/controllers/{controller_id}/brightness")
    async def set_controller_brightness(controller_id: str, req: BrightnessRequest, request: Request):
        is_guest = getattr(request.state, "auth_role", "admin") == "guest"
        try:
            ctrl = (
                engine.set_controller_brightness(controller_id, req.brightness, guest_mode=is_guest, defer_save=True)
                if req.live
                else await asyncio.to_thread(
                    engine.set_controller_brightness, controller_id, req.brightness, is_guest, False
                )
            )
            await ws_hub.broadcast_event("state_changed", {"scope": "controllers"})
            out = _filter_controller_for_guest(ctrl) if is_guest else ctrl.model_dump()
            return {"ok": True, "controller": out}
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.patch("/api/controllers/{controller_id}/strips/{strip_index}/zones/{zone_index}")
    async def patch_strip_zone_state(
        controller_id: str, strip_index: int, zone_index: int, req: StripStatePatch, request: Request
    ):
        is_guest = getattr(request.state, "auth_role", "admin") == "guest"
        if is_guest:
            if (
                req.name is not None
                or req.private is not None
                or req.visibility is not None
                or req.disabled is not None
                or req.transition is not None
                or req.clear_transition
                or req.white_balance is not None
            ):
                raise HTTPException(status_code=403, detail="Guest Mode cannot rename lights, change privacy, disable lights, or edit calibration/fade settings")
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
            _zone_kwargs = dict(
                controller_id=controller_id,
                strip_index=strip_index,
                zone_index=zone_index,
                power=req.power,
                brightness=req.brightness,
                name=req.name,
                effect=req.effect,
                clear_effect=req.clear_effect,
                transition=req.transition,
                clear_transition=req.clear_transition,
                private=req.private,
                visibility=req.visibility,
                disabled=req.disabled,
                guest_mode=is_guest,
                defer_save=req.live,
            )
            ctrl = (
                engine.update_zone_state(**_zone_kwargs)
                if req.live
                else await asyncio.to_thread(engine.update_zone_state, **_zone_kwargs)
            )
            await ws_hub.broadcast_event("state_changed", {"scope": "controllers"})
            out = _filter_controller_for_guest(ctrl) if is_guest else ctrl.model_dump()
            return {"ok": True, "controller": out}
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except (IndexError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.patch("/api/controllers/{controller_id}/strips/{strip_index}")
    async def patch_strip_state(
        controller_id: str, strip_index: int, req: StripStatePatch, request: Request
    ):
        is_guest = getattr(request.state, "auth_role", "admin") == "guest"
        if is_guest:
            if (
                req.name is not None
                or req.private is not None
                or req.visibility is not None
                or req.disabled is not None
                or req.transition is not None
                or req.clear_transition
                or req.white_balance is not None
            ):
                raise HTTPException(status_code=403, detail="Guest Mode cannot rename lights, change privacy, disable lights, or edit calibration/fade settings")
            cfg = engine.get_config()
            c = next((x for x in cfg.controllers if x.id == controller_id), None)
            if c is not None:
                if c.private:
                    raise HTTPException(status_code=403, detail="This light is private")
                st_obj = None
                if req.strip_id:
                    st_obj = next((s for s in c.strips if s.id == req.strip_id), None)
                elif 0 <= strip_index < len(c.strips):
                    st_obj = c.strips[strip_index]
                if st_obj is not None:
                    if st_obj.private or (st_obj.zones and all(z.private for z in st_obj.zones)):
                        raise HTTPException(status_code=403, detail="This light is private")
        try:
            _strip_kwargs = dict(
                controller_id=controller_id,
                strip_index=strip_index,
                power=req.power,
                brightness=req.brightness,
                name=req.name,
                effect=req.effect,
                clear_effect=req.clear_effect,
                transition=req.transition,
                clear_transition=req.clear_transition,
                private=req.private,
                visibility=req.visibility,
                disabled=req.disabled,
                white_balance=req.white_balance,
                strip_id=req.strip_id,
                guest_mode=is_guest,
                defer_save=req.live,
            )
            ctrl = (
                engine.update_strip_state(**_strip_kwargs)
                if req.live
                else await asyncio.to_thread(engine.update_strip_state, **_strip_kwargs)
            )
            await ws_hub.broadcast_event("state_changed", {"scope": "controllers"})
            out = _filter_controller_for_guest(ctrl) if is_guest else ctrl.model_dump()
            return {"ok": True, "controller": out}
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except (IndexError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/controllers/{controller_id}/relay")
    async def update_controller_relay(
        controller_id: str,
        req: ControllerRelayUpdateRequest,
        push: bool = Query(default=True, description="Also push relay settings glitch-free to ESP32"),
    ):
        try:
            saved = engine.update_controller_relay(
                controller_id,
                relay_enabled=req.relay_enabled,
                relay_pin=req.relay_pin,
                relay_invert=req.relay_invert,
                relay_power_save=req.relay_power_save,
                relay_idle_off_s=req.relay_idle_off_s,
                relay_boot_delay_ms=req.relay_boot_delay_ms,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        pushed = False
        push_error: Optional[str] = None
        if push and saved.ip:
            try:
                await engine.controllers.push_relay_config(saved)
                pushed = True
            except Exception as exc:
                push_error = str(exc)
        await ws_hub.broadcast_event("state_changed", {"scope": "controllers"})
        return {"ok": True, "controller": saved.model_dump(), "pushed": pushed, "push_error": push_error}

    @app.post("/api/controllers/{controller_id}/{action}")
    async def controller_action(controller_id: str, action: str):
        if action not in ("identify", "resync", "reboot", "reset-stats", "rollback", "wake"):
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
    # Light Provider Plugin Manager & Dynamic Plugin Routers
    # ------------------------------------------------------------------
    @app.get("/api/plugins")
    async def api_list_plugins(request: Request):
        is_guest = getattr(request.state, "auth_role", "admin") == "guest"
        return {"plugins": engine.plugins.list_manifests(is_guest=is_guest)}

    @app.get("/api/plugins/{plugin_id}/ui.js")
    async def api_plugin_ui_script(plugin_id: str):
        path = engine.plugins.get_ui_script_path(plugin_id)
        if not path:
            raise HTTPException(status_code=404, detail=f"Plugin UI for '{plugin_id}' is not enabled")
        return FileResponse(
            path,
            media_type="application/javascript",
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/api/plugins/{plugin_id}/assets/{filename}")
    async def api_plugin_ui_asset(plugin_id: str, filename: str):
        path = engine.plugins.get_ui_asset_path(plugin_id, filename)
        if not path:
            raise HTTPException(status_code=404, detail=f"Plugin asset '{filename}' for '{plugin_id}' is not available")
        media_type = "text/css" if filename.endswith(".css") else "application/javascript"
        return FileResponse(
            path,
            media_type=media_type,
            headers={"Cache-Control": "no-store"},
        )

    @app.post("/api/plugins/{plugin_id}/enable")
    async def api_enable_plugin(plugin_id: str):
        try:
            manifest = await asyncio.to_thread(engine.enable_plugin, plugin_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except RuntimeError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        await ws_hub.broadcast_event("plugins_changed", {"plugin_id": plugin_id, "enabled": True})
        await ws_hub.broadcast_event("state_changed", {"scope": "all"})
        return {"ok": True, "plugin": manifest, "plugins": engine.plugins.list_manifests(is_guest=False)}

    @app.post("/api/plugins/{plugin_id}/disable")
    async def api_disable_plugin(plugin_id: str):
        try:
            manifest = await asyncio.to_thread(engine.disable_plugin, plugin_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        await ws_hub.broadcast_event("plugins_changed", {"plugin_id": plugin_id, "enabled": False})
        await ws_hub.broadcast_event("state_changed", {"scope": "all"})
        return {"ok": True, "plugin": manifest, "plugins": engine.plugins.list_manifests(is_guest=False)}

    @app.delete("/api/plugins/{plugin_id}/data")
    async def api_clear_plugin_data(plugin_id: str):
        try:
            manifest = await asyncio.to_thread(engine.clear_plugin_data, plugin_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        await ws_hub.broadcast_event("plugins_changed", {"plugin_id": plugin_id, "enabled": False})
        await ws_hub.broadcast_event("state_changed", {"scope": "all"})
        return {"ok": True, "plugin": manifest, "plugins": engine.plugins.list_manifests(is_guest=False)}

    # Mount every same-repo plugin's APIRouter gated behind live enable status
    engine.plugins.mount_routers(app, ws_hub)

    # ------------------------------------------------------------------
    # Per-light Effect Overrides, Light Groups, and Scenes
    # ------------------------------------------------------------------
    @app.post("/api/lights/master-power")
    async def api_master_power(req: MasterPowerRequest, request: Request):
        is_guest = getattr(request.state, "auth_role", "admin") == "guest"
        saved = engine.set_master_power(
            req.power, guest_mode=is_guest, restore_last=bool(req.restore_last)
        )
        await ws_hub.broadcast_event("state_changed", {"scope": "all"})
        d = _dump_config_for_role(saved, is_guest)
        return {"ok": True, "power": bool(req.power), "config": d}

    @app.post("/api/effects/reset-overrides")
    async def api_reset_effect_overrides(request: Request):
        is_guest = getattr(request.state, "auth_role", "admin") == "guest"
        saved = engine.reset_all_effect_overrides(guest_mode=is_guest)
        await ws_hub.broadcast_event("state_changed", {"scope": "all"})
        d = _dump_config_for_role(saved, is_guest)
        return {"ok": True, "config": d}

    @app.get("/api/groups")
    async def api_list_groups(request: Request):
        is_guest = getattr(request.state, "auth_role", "admin") == "guest"
        cfg = engine.get_config()
        if is_guest:
            inv_ids = engine.get_invisible_member_ids(cfg)
            inv_gids = engine.get_invisible_group_ids(cfg, inv_ids)
            return {
                "groups": [
                    gd for g in cfg.groups if (gd := _filter_group_for_guest(g, inv_ids, inv_gids)) is not None
                ]
            }
        return {"groups": [g.model_dump() for g in cfg.groups]}

    @app.post("/api/groups")
    async def api_save_group(group: LightGroup, expand_ancestors: bool = False):
        if not group.id:
            group.id = uuid.uuid4().hex[:10]
        try:
            saved, pruned = engine.upsert_group_detailed(group, expand_ancestors=expand_ancestors)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        await ws_hub.broadcast_event("state_changed", {"scope": "all"})
        return {"ok": True, "group": saved.model_dump(), "pruned_descendants": pruned}

    @app.post("/api/groups/move")
    async def api_move_group(req: GroupMoveRequest):
        try:
            groups, expanded = engine.move_group(
                req.group_id,
                parent_id=req.parent_id,
                target_index=req.target_index,
                expand_ancestors=req.expand_ancestors,
                target_home_index=req.target_home_index,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        await ws_hub.broadcast_event("state_changed", {"scope": "all"})
        cfg_now = engine.get_config()
        return {
            "ok": True,
            "groups": [g.model_dump() for g in groups],
            "home_lights": list(cfg_now.home_lights or []),
            "home_order": list(cfg_now.home_order or []),
            "expanded_ancestors": expanded,
        }

    @app.post("/api/lights/move")
    async def api_move_light(req: LightMoveRequest):
        try:
            groups, home_lights, home_order, expanded = engine.move_light(
                req.light_id,
                source_group_id=req.source_group_id,
                target_group_id=req.target_group_id,
                target_index=req.target_index,
                copy=req.copy_light,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        await ws_hub.broadcast_event("state_changed", {"scope": "all"})
        return {
            "ok": True,
            "groups": [g.model_dump() for g in groups],
            "home_lights": home_lights,
            "home_order": home_order,
            "expanded_ancestors": expanded,
        }

    @app.post("/api/home/lights")
    async def api_update_home_lights(req: HomeLightsUpdateRequest):
        try:
            home_lights, home_order, initialized = engine.update_home_lights(
                action=req.action,
                light_ids=req.light_ids,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        await ws_hub.broadcast_event("state_changed", {"scope": "config"})
        return {
            "ok": True,
            "home_lights": home_lights,
            "home_order": home_order,
            "home_lights_initialized": initialized,
        }

    @app.post("/api/lights/icon")
    async def api_set_light_icon(req: LightIconRequest):
        try:
            icons = engine.update_light_icon(req.light_id, req.icon)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        await ws_hub.broadcast_event("state_changed", {"scope": "config"})
        return {"ok": True, "light_icons": icons}

    @app.post("/api/lights/default-open")
    async def api_set_light_default_open(req: LightDefaultOpenRequest):
        try:
            items = engine.update_light_default_open(req.light_id, req.default_open)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        await ws_hub.broadcast_event("state_changed", {"scope": "config"})
        return {"ok": True, "default_open_lights": items}

    @app.get("/api/groups/auto/status")
    async def api_auto_groups_status():
        return engine.get_auto_groups_summary()

    @app.post("/api/groups/auto/regenerate")
    async def api_regenerate_auto_groups(req: Optional[AutoGroupsRegenerateRequest] = None):
        opts = req or AutoGroupsRegenerateRequest()
        res = engine.regenerate_auto_groups(
            restore_deleted=opts.restore_deleted,
            auto_types=opts.auto_types,
            reset_names=opts.reset_names,
        )
        await ws_hub.broadcast_event("state_changed", {"scope": "all"})
        return res

    @app.delete("/api/groups/auto")
    async def api_delete_all_auto_groups():
        res = engine.delete_all_auto_groups()
        await ws_hub.broadcast_event("state_changed", {"scope": "all"})
        return res

    @app.patch("/api/groups/{group_id}/state")
    async def api_patch_group_state(group_id: str, req: GroupStatePatch, request: Request):
        is_guest = getattr(request.state, "auth_role", "admin") == "guest"
        if is_guest and (req.transition is not None or req.clear_transition):
            raise HTTPException(status_code=403, detail="Guest Mode cannot edit group fade timing")
        try:
            _grp_kwargs = dict(
                group_id=group_id,
                power=req.power,
                brightness=req.brightness,
                effect=req.effect,
                clear_effect=req.clear_effect,
                transition=req.transition,
                clear_transition=req.clear_transition,
                apply_to_members=req.apply_to_members,
                guest_mode=is_guest,
                defer_save=req.live,
            )
            saved = (
                engine.update_group_state(**_grp_kwargs)
                if req.live
                else await asyncio.to_thread(engine.update_group_state, **_grp_kwargs)
            )
            await ws_hub.broadcast_event("state_changed", {"scope": "all"})
            if is_guest:
                cfg_now = engine.get_config()
                inv_ids = engine.get_invisible_member_ids(cfg_now)
                inv_gids = engine.get_invisible_group_ids(cfg_now, inv_ids)
                gd = _filter_group_for_guest(saved, inv_ids, inv_gids)
                return {"ok": True, "group": gd}
            return {"ok": True, "group": saved.model_dump()}
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    @app.delete("/api/groups/{group_id}")
    async def api_delete_group(
        group_id: str,
        cascade: bool = Query(default=False, description="Also delete nested sub-groups"),
    ):
        if not engine.delete_group(group_id, cascade=cascade):
            raise HTTPException(status_code=404, detail="Group not found")
        await ws_hub.broadcast_event("state_changed", {"scope": "all"})
        return {"ok": True}

    @app.get("/api/scenes")
    async def api_list_scenes(request: Request):
        is_guest = getattr(request.state, "auth_role", "admin") == "guest"
        cfg = engine.get_config()
        st = engine.get_status()
        active_sid = st.get("active_scene_id", "")
        if is_guest:
            priv_ids = engine.get_private_member_ids(cfg)
            priv_gids = engine.get_private_group_ids(cfg, priv_ids)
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

    @app.get("/api/virtual-strips")
    async def api_list_virtual_strips(request: Request):
        is_guest = getattr(request.state, "auth_role", "admin") == "guest"
        cfg = engine.get_config()
        if is_guest:
            priv_ids = engine.get_private_member_ids(cfg)
            inv_ids = engine.get_invisible_member_ids(cfg)
            out = []
            for vs in (cfg.virtual_strips or []):
                lid = f"virtual:{vs.id}"
                if lid in inv_ids:
                    continue
                vd = vs.model_dump()
                if lid in priv_ids:
                    vd["private"] = True
                    vd["visibility"] = "private"
                out.append(vd)
            return {"virtual_strips": out}
        return {"virtual_strips": [vs.model_dump() for vs in (cfg.virtual_strips or [])]}

    @app.post("/api/virtual-strips")
    async def api_upsert_virtual_strip(req: VirtualStripUpsertRequest):
        try:
            vs_in = VirtualStrip(id=req.id, name=req.name, segments=req.segments)
            saved, saved_cfg = engine.upsert_virtual_strip(vs_in, add_to_home=req.add_to_home)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        await ws_hub.broadcast_event("state_changed", {"scope": "all"})
        return {"ok": True, "virtual_strip": saved.model_dump(), "config": _dump_config_for_role(saved_cfg, False)}

    @app.patch("/api/virtual-strips/{virtual_id}")
    async def api_patch_virtual_strip(virtual_id: str, req: VirtualStripStatePatch, request: Request):
        is_guest = getattr(request.state, "auth_role", "admin") == "guest"
        if is_guest and (
            req.name is not None
            or req.private is not None
            or req.visibility is not None
            or req.disabled is not None
            or req.transition is not None
            or req.clear_transition
        ):
            raise HTTPException(
                status_code=403,
                detail="Guest Mode cannot rename combo strips, change privacy, disable lights, or edit fade timing",
            )
        try:
            kw = dict(
                virtual_id=virtual_id,
                power=req.power,
                brightness=req.brightness,
                name=req.name,
                effect=req.effect,
                clear_effect=req.clear_effect,
                transition=req.transition,
                clear_transition=req.clear_transition,
                private=req.private,
                visibility=req.visibility,
                disabled=req.disabled,
                guest_mode=is_guest,
                defer_save=req.live,
            )
            saved = engine.update_virtual_strip_state(**kw) if req.live else await asyncio.to_thread(engine.update_virtual_strip_state, **kw)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        await ws_hub.broadcast_event("state_changed", {"scope": "all"})
        return {"ok": True, "virtual_strip": saved.model_dump()}

    @app.delete("/api/virtual-strips/{virtual_id}")
    async def api_delete_virtual_strip(virtual_id: str):
        removed, saved_cfg = engine.delete_virtual_strip(virtual_id)
        if not removed:
            raise HTTPException(status_code=404, detail="Combo strip not found")
        await ws_hub.broadcast_event("state_changed", {"scope": "all"})
        return {"ok": True, "config": _dump_config_for_role(saved_cfg, False)}

    @app.get("/api/effect-presets")
    async def api_list_effect_presets(request: Request):
        is_guest = getattr(request.state, "auth_role", "admin") == "guest"
        cfg = engine.get_config()
        if is_guest:
            priv_cids = engine._private_custom_effect_ids()
            out = []
            for ep in (cfg.effect_presets or []):
                if ep.private:
                    continue
                try:
                    engine._ensure_guest_effect_allowed(ep.effect)
                except PermissionError:
                    continue
                epd = ep.model_dump()
                if epd.get("effect"):
                    epd["effect"] = _redact_effect_dict_for_guest(epd["effect"], priv_cids)
                out.append(epd)
            return {"presets": out}
        return {"presets": [ep.model_dump() for ep in (cfg.effect_presets or [])]}

    @app.post("/api/effect-presets")
    async def api_save_effect_preset(req: EffectPresetRequest):
        try:
            saved = engine.save_effect_preset(
                name=req.name,
                effect=req.effect,
                preset_id=req.id,
                accent_color=req.accent_color,
                private=req.private,
            )
        except FileExistsError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        await ws_hub.broadcast_event("state_changed", {"scope": "all"})
        return {"ok": True, "preset": saved.model_dump()}

    @app.delete("/api/effect-presets/{preset_id}")
    async def api_delete_effect_preset(preset_id: str):
        removed = engine.delete_effect_preset(preset_id)
        if not removed:
            raise HTTPException(status_code=404, detail="Effect preset not found")
        await ws_hub.broadcast_event("state_changed", {"scope": "all"})
        return {"ok": True}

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
            await ws_hub.broadcast_event("state_changed", {"scope": "all"})
            d = _dump_config_for_role(cfg, is_guest)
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
            if fn.startswith("."):
                continue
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
            from .fseq import validate_fseq
            info = await asyncio.to_thread(validate_fseq, tmp)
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

    @app.get("/api/files/media/youtube")
    async def list_youtube_downloads():
        dl = app.state.yt_downloader
        caps = dl.get_capabilities()
        return {
            **caps,
            "jobs": dl.list_jobs(),
        }

    @app.post("/api/files/media/youtube")
    async def start_youtube_download(req: YouTubeDownloadRequest):
        try:
            job = app.state.yt_downloader.start_download(
                url=req.url,
                fmt=req.format,
                filename=req.filename,
            )
            return {"ok": True, "job": job}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except RuntimeError as exc:
            raise HTTPException(status_code=503, detail=str(exc))

    @app.get("/api/files/media/youtube/{job_id}")
    async def get_youtube_download(job_id: str):
        job = app.state.yt_downloader.get_job(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="Download job not found")
        return {"job": job}

    @app.post("/api/files/media/youtube/{job_id}/cancel")
    async def cancel_youtube_download(job_id: str):
        job = app.state.yt_downloader.cancel_job(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="Download job not found")
        return {"ok": True, "job": job}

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

    @app.get("/api/shows/{show_id}/palette")
    async def get_show_palette(show_id: str, request: Request):
        is_guest = getattr(request.state, "auth_role", "admin") == "guest"
        try:
            return await asyncio.to_thread(engine.get_show_palette, show_id, is_guest)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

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
            await ws_hub.broadcast_event("state_changed", {"scope": "all"})
            return {"ok": True, "show": show.model_dump()}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except FileNotFoundError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/playback/media/start")
    async def start_media_playback(req: PlayMediaRequest):
        try:
            media_state = await asyncio.to_thread(engine.start_media, req.filename, req.loop)
            await ws_hub.broadcast_event("state_changed", {"scope": "all"})
            return {"ok": True, "media": media_state}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except RuntimeError as exc:
            raise HTTPException(status_code=500, detail=str(exc))

    @app.post("/api/playback/stop")
    async def stop_playback(request: Request):
        if getattr(request.state, "auth_role", "admin") == "guest":
            st_cur = engine.get_status()
            cur = st_cur.get("active_show")
            if isinstance(cur, dict) and cur.get("private"):
                raise HTTPException(status_code=403, detail="Cannot stop a private show in Guest Mode")
            if st_cur.get("active_media") is not None and not cur:
                raise HTTPException(status_code=403, detail="Cannot stop admin media playback in Guest Mode")
        engine.stop_show()
        await ws_hub.broadcast_event("state_changed", {"scope": "all"})
        return {"ok": True}

    @app.post("/api/playback/static-lights/reset")
    async def reset_playback_static_overrides(request: Request):
        is_guest = getattr(request.state, "auth_role", "admin") == "guest"
        if is_guest:
            cur = engine.get_status().get("active_show")
            if isinstance(cur, dict) and cur.get("private"):
                raise HTTPException(status_code=403, detail="Cannot modify a private show in Guest Mode")
        cleared = await asyncio.to_thread(engine.clear_playback_static_overrides, None, is_guest)
        await ws_hub.broadcast_event("state_changed", {"scope": "all"})
        return {"ok": True, "cleared": cleared}

    @app.post("/api/playback/pause")
    async def pause_playback(req: PauseRequest, request: Request):
        if getattr(request.state, "auth_role", "admin") == "guest":
            st_cur = engine.get_status()
            cur = st_cur.get("active_show")
            if isinstance(cur, dict) and cur.get("private"):
                raise HTTPException(status_code=403, detail="Cannot pause a private show in Guest Mode")
            if st_cur.get("active_media") is not None and not cur:
                raise HTTPException(status_code=403, detail="Cannot pause admin media playback in Guest Mode")
        engine.set_paused(req.paused)
        return {"ok": True}

    @app.post("/api/playback/seek")
    async def seek_playback(req: SeekRequest, request: Request):
        if getattr(request.state, "auth_role", "admin") == "guest":
            st_cur = engine.get_status()
            cur = st_cur.get("active_show")
            if isinstance(cur, dict) and cur.get("private"):
                raise HTTPException(status_code=403, detail="Cannot seek a private show in Guest Mode")
            if st_cur.get("active_media") is not None and not cur:
                raise HTTPException(status_code=403, detail="Cannot seek admin media playback in Guest Mode")
        engine.seek_show(req.seconds)
        return {"ok": True}

    # ------------------------------------------------------------------
    # Audio Output Routing, Bluetooth A2DP Speakers & Live Sync Calibration (Admin-only)
    # ------------------------------------------------------------------
    @app.get("/api/audio/status")
    async def get_audio_status(include_devices: bool = True, include_unnamed: bool = False):
        return await asyncio.to_thread(
            engine.audio.get_status,
            include_devices=include_devices,
            include_unnamed=include_unnamed,
        )

    @app.post("/api/audio/sink")
    async def select_audio_sink(req: AudioSinkSelectRequest):
        try:
            res = await asyncio.to_thread(engine.audio.select_sink, req.sink, True)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except RuntimeError as exc:
            raise HTTPException(status_code=500, detail=str(exc))
        await ws_hub.broadcast_event("state_changed", {"scope": "all"})
        return {"ok": True, **res}

    @app.patch("/api/audio/profile")
    async def patch_audio_profile(req: AudioProfilePatchRequest):
        try:
            saved = await asyncio.to_thread(
                engine.audio.update_profile,
                sink_key=req.sink_key,
                av_offset_ms=req.av_offset_ms,
                video_audio_delay_ms=req.video_audio_delay_ms,
                sync_video_to_audio=req.sync_video_to_audio,
                name=req.name,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        await ws_hub.broadcast_event("state_changed", {"scope": "all"})
        return {"ok": True, "profile": saved.model_dump()}

    @app.post("/api/audio/bluetooth/scan")
    async def start_bluetooth_scan(req: Optional[BluetoothScanRequest] = None):
        dur = req.duration_sec if req is not None else 12
        try:
            res = await asyncio.to_thread(engine.audio.start_bluetooth_scan, dur)
            return {"ok": True, **res}
        except RuntimeError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/audio/bluetooth/scan/stop")
    async def stop_bluetooth_scan():
        res = await asyncio.to_thread(engine.audio.stop_bluetooth_scan)
        return {"ok": True, **res}

    @app.post("/api/audio/bluetooth/connect")
    async def connect_bluetooth_speaker(req: BluetoothMacRequest):
        try:
            res = await asyncio.to_thread(engine.audio.connect_bluetooth_device, req.mac, True, True)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except RuntimeError as exc:
            raise HTTPException(status_code=500, detail=str(exc))
        await ws_hub.broadcast_event("state_changed", {"scope": "all"})
        return res

    @app.post("/api/audio/bluetooth/disconnect")
    async def disconnect_bluetooth_speaker(req: BluetoothMacRequest):
        try:
            res = await asyncio.to_thread(engine.audio.disconnect_bluetooth_device, req.mac)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except RuntimeError as exc:
            raise HTTPException(status_code=500, detail=str(exc))
        await ws_hub.broadcast_event("state_changed", {"scope": "all"})
        return res

    @app.post("/api/audio/bluetooth/forget")
    async def forget_bluetooth_speaker(req: BluetoothMacRequest):
        try:
            res = await asyncio.to_thread(engine.audio.forget_bluetooth_device, req.mac)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except RuntimeError as exc:
            raise HTTPException(status_code=500, detail=str(exc))
        await ws_hub.broadcast_event("state_changed", {"scope": "all"})
        return res

    @app.post("/api/audio/calibrate/start")
    async def start_audio_calibration():
        try:
            res = await asyncio.to_thread(engine.start_audio_sync_calibration)
        except RuntimeError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        await ws_hub.broadcast_event("state_changed", {"scope": "all"})
        return res

    @app.post("/api/audio/calibrate/stop")
    async def stop_audio_calibration():
        res = await asyncio.to_thread(engine.stop_audio_sync_calibration)
        await ws_hub.broadcast_event("state_changed", {"scope": "all"})
        return res

    # ------------------------------------------------------------------
    # Real-Time Authenticated WebSocket Control & Telemetry Hub (/ws)
    # ------------------------------------------------------------------
    def _build_guest_status(st: Dict[str, Any]) -> Dict[str, Any]:
        out = dict(st)
        cfg = engine.get_config()
        out.pop("security", None)
        out.pop("active_audio_sink", None)
        if isinstance(out.get("bridge"), dict):
            out["bridge"] = {
                **out["bridge"],
                "source_ip": "",
                "blocked_packets": 0,
                "blocked_active": False,
                "blocked_source_ip": "",
                "blocked_reason": "",
                "blocked_age_sec": None,
            }
        out["custom_effects_count"] = engine._count_custom_effects(cfg, exclude_private=True)
        active_sid = out.get("active_scene_id") or ""
        if active_sid:
            sc = next((s for s in cfg.scenes if s.id == active_sid), None)
            if sc is None or sc.private:
                out["active_scene_id"] = ""
        active_show = out.get("active_show")
        if out.get("active_media") is not None:
            out["active_media"] = None
            if out.get("mode") == "idle":
                out["position_sec"] = 0.0
                out["duration_sec"] = 0.0
                out["paused"] = False
                out["loop"] = False
        if isinstance(active_show, dict) and active_show.get("private"):
            out["active_show"] = None
            out["mode"] = "idle"
            out["position_sec"] = 0.0
            out["duration_sec"] = 0.0
            out["paused"] = False
            if isinstance(out.get("static_playback"), dict):
                out["static_playback"] = {
                    **out["static_playback"],
                    "active": False,
                    "overrides_count": 0,
                }
        elif isinstance(out.get("static_playback"), dict):
            out["static_playback"] = {
                **out["static_playback"],
                "overrides_count": engine.get_public_playback_override_count(guest_mode=True),
            }
        return out

    async def _ws_status_publisher() -> None:
        while True:
            try:
                await asyncio.sleep(1.0)
                if ws_hub.client_count() > 0:
                    st = engine.get_status()
                    st["ws_clients"] = ws_hub.client_count()
                    gst = _build_guest_status(st)
                    await ws_hub.broadcast_event("status", st, guest_data=gst)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug("WS status publisher tick error: %s", exc)

    def _is_ws_origin_allowed(ws: WebSocket) -> bool:
        origin = (ws.headers.get("origin") or "").strip()
        if not origin:
            return True
        host_hdr = (ws.headers.get("host") or "").strip()
        if not host_hdr:
            return False
        try:
            orig_host = (urlparse(origin).hostname or "").lower()
            req_host = (urlparse(f"http://{host_hdr}").hostname or "").lower()
            return bool(orig_host and req_host and orig_host == req_host)
        except Exception:
            return False

    def _get_ws_role(ws: WebSocket) -> Optional[str]:
        if not engine.security.is_ui_auth_enabled():
            return "admin"
        auth_hdr = ws.headers.get("authorization", "")
        if auth_hdr.lower().startswith("bearer "):
            if engine.security.verify_bearer_token(auth_hdr[7:].strip()):
                return "admin"
        cookie = ws.cookies.get(SESSION_COOKIE_NAME, "")
        if cookie:
            return engine.security.verify_session_role(cookie)
        return None

    async def _handle_ws_rpc(
        role: str,
        msg_type: str,
        payload: Dict[str, Any],
        sender: Optional[WsClient] = None,
    ) -> Dict[str, Any]:
        is_guest = role == "guest"

        if msg_type == "ping":
            return {"pong": True, "ts": time.time()}

        if msg_type == "status.get":
            st = engine.get_status()
            return _build_guest_status(st) if is_guest else st

        if msg_type == "settings.patch":
            patch = dict(payload or {})
            live = bool(patch.pop("live", False))
            if is_guest:
                forbidden = [k for k in patch.keys() if k not in GUEST_ALLOWED_SETTINGS_KEYS]
                if forbidden:
                    raise PermissionError(f"Guest Mode cannot change system settings ({', '.join(forbidden)})")
                if isinstance(patch.get("warm_white"), dict) and "fps" in patch["warm_white"]:
                    ww_clean = dict(patch["warm_white"])
                    ww_clean.pop("fps", None)
                    patch["warm_white"] = ww_clean
                eff_mode = str(patch.get("idle_mode") or engine.get_config().idle_mode or "")
                cid_req = str(patch.get("custom_effect_id") or "").strip()
                if cid_req and engine._is_private_custom_effect_id(cid_req):
                    if eff_mode == "custom_effect":
                        raise PermissionError("This custom effect is private")
                    patch["custom_effect_id"] = ""
                    patch["custom_effect_params"] = {}
            updated = (
                engine.update_settings(patch, defer_save=True)
                if live
                else await asyncio.to_thread(engine.update_settings, patch, False)
            )
            if any(k in patch for k in ("node_frame_interp", "enable_dithering", "enable_white_dithering")):
                targets = [c for c in updated.controllers if c.ip]
                if targets:
                    await asyncio.gather(
                        *(
                            engine.controllers.push_render_options(
                                c,
                                frame_interp=updated.node_frame_interp if "node_frame_interp" in patch else None,
                                temporal_dither=updated.enable_dithering if "enable_dithering" in patch else None,
                                white_dither=updated.enable_white_dithering if "enable_white_dithering" in patch else None,
                            )
                            for c in targets
                        ),
                        return_exceptions=True,
                    )
            sc = (
                "all"
                if any(
                    k in patch
                    for k in (
                        "show_static_lights_mode",
                        "show_static_lights_dim_pct",
                        "show_static_lights_exclude_private",
                        "show_static_lights_apply_sequencer",
                        "show_static_lights_apply_bridge",
                    )
                )
                else "config"
            )
            await ws_hub.broadcast_event("state_changed", {"scope": sc}, exclude=sender if live else None)
            return _dump_config_for_role(updated, is_guest)

        if msg_type == "controller.power":
            cid = str(payload.get("controller_id", ""))
            enabled = bool(payload.get("enabled", True))
            ctrl = await asyncio.to_thread(engine.set_controller_enabled, cid, enabled, is_guest)
            await ws_hub.broadcast_event("state_changed", {"scope": "controllers"})
            return {"ok": True, "controller": _filter_controller_for_guest(ctrl) if is_guest else ctrl.model_dump()}

        if msg_type == "controller.brightness":
            cid = str(payload.get("controller_id", ""))
            bri = int(payload.get("brightness", 255))
            live = bool(payload.get("live", False))
            ctrl = (
                engine.set_controller_brightness(cid, bri, guest_mode=is_guest, defer_save=True)
                if live
                else await asyncio.to_thread(engine.set_controller_brightness, cid, bri, is_guest, False)
            )
            await ws_hub.broadcast_event("state_changed", {"scope": "controllers"}, exclude=sender if live else None)
            return {"ok": True, "controller": _filter_controller_for_guest(ctrl) if is_guest else ctrl.model_dump()}

        if msg_type == "strip.patch":
            cid = str(payload.get("controller_id", ""))
            si = int(payload.get("strip_index", 0))
            req = StripStatePatch(**{k: v for k, v in payload.items() if k not in ("controller_id", "strip_index")})
            if is_guest and (
                req.name is not None
                or req.private is not None
                or req.visibility is not None
                or req.disabled is not None
                or req.transition is not None
                or req.clear_transition
                or req.white_balance is not None
            ):
                raise PermissionError("Guest Mode cannot rename lights, change privacy, disable lights, or edit calibration/fade settings")
            _kw = dict(
                controller_id=cid,
                strip_index=si,
                power=req.power,
                brightness=req.brightness,
                name=req.name,
                effect=req.effect,
                clear_effect=req.clear_effect,
                transition=req.transition,
                clear_transition=req.clear_transition,
                private=req.private,
                visibility=req.visibility,
                disabled=req.disabled,
                white_balance=req.white_balance,
                strip_id=req.strip_id,
                guest_mode=is_guest,
                defer_save=req.live,
            )
            ctrl = engine.update_strip_state(**_kw) if req.live else await asyncio.to_thread(engine.update_strip_state, **_kw)
            await ws_hub.broadcast_event("state_changed", {"scope": "controllers"}, exclude=sender if req.live else None)
            return {"ok": True, "controller": _filter_controller_for_guest(ctrl) if is_guest else ctrl.model_dump()}

        if msg_type == "zone.patch":
            cid = str(payload.get("controller_id", ""))
            si = int(payload.get("strip_index", 0))
            zi = int(payload.get("zone_index", 0))
            req = StripStatePatch(**{k: v for k, v in payload.items() if k not in ("controller_id", "strip_index", "zone_index")})
            if is_guest:
                if req.name is not None or req.private is not None or req.visibility is not None or req.disabled is not None or req.transition is not None or req.clear_transition:
                    raise PermissionError("Guest Mode cannot rename lights, change privacy, disable lights, or edit fade timing")
                cfg = engine.get_config()
                c = next((x for x in cfg.controllers if x.id == cid), None)
                if c is not None:
                    if c.private:
                        raise PermissionError("This light is private")
                    if 0 <= si < len(c.strips):
                        st_obj = c.strips[si]
                        if st_obj.private or (0 <= zi < len(st_obj.zones) and st_obj.zones[zi].private):
                            raise PermissionError("This light is private")
            _kw = dict(
                controller_id=cid,
                strip_index=si,
                zone_index=zi,
                power=req.power,
                brightness=req.brightness,
                name=req.name,
                effect=req.effect,
                clear_effect=req.clear_effect,
                transition=req.transition,
                clear_transition=req.clear_transition,
                private=req.private,
                visibility=req.visibility,
                disabled=req.disabled,
                guest_mode=is_guest,
                defer_save=req.live,
            )
            ctrl = engine.update_zone_state(**_kw) if req.live else await asyncio.to_thread(engine.update_zone_state, **_kw)
            await ws_hub.broadcast_event("state_changed", {"scope": "controllers"}, exclude=sender if req.live else None)
            return {"ok": True, "controller": _filter_controller_for_guest(ctrl) if is_guest else ctrl.model_dump()}

        if msg_type.endswith(".patch"):
            pid = msg_type[:-6]
            plugin = engine.plugins.get_active(pid)
            if plugin is not None:
                return await plugin.handle_ws_patch(payload, is_guest, ws_hub, sender)
            if engine.plugins.get(pid) is not None:
                if is_guest:
                    raise PermissionError("This plugin is not enabled")
                raise KeyError(f"Plugin '{pid}' is not enabled")

        if msg_type == "lights.master_power":
            pwr = bool(payload.get("power", False))
            restore_last = bool(payload.get("restore_last", False))
            saved = await asyncio.to_thread(engine.set_master_power, pwr, is_guest, restore_last)
            await ws_hub.broadcast_event("state_changed", {"scope": "all"})
            return {
                "ok": True,
                "power": pwr,
                "config": _dump_config_for_role(saved, is_guest),
            }

        if msg_type == "group.state":
            gid = str(payload.get("group_id", ""))
            req = GroupStatePatch(**{k: v for k, v in payload.items() if k != "group_id"})
            if is_guest and (req.transition is not None or req.clear_transition):
                raise PermissionError("Guest Mode cannot edit group fade timing")
            _kw = dict(
                group_id=gid,
                power=req.power,
                brightness=req.brightness,
                effect=req.effect,
                clear_effect=req.clear_effect,
                transition=req.transition,
                clear_transition=req.clear_transition,
                apply_to_members=req.apply_to_members,
                guest_mode=is_guest,
                defer_save=req.live,
            )
            saved = engine.update_group_state(**_kw) if req.live else await asyncio.to_thread(engine.update_group_state, **_kw)
            await ws_hub.broadcast_event("state_changed", {"scope": "all"}, exclude=sender if req.live else None)
            if is_guest:
                cfg_now = engine.get_config()
                inv_ids = engine.get_invisible_member_ids(cfg_now)
                inv_gids = engine.get_invisible_group_ids(cfg_now, inv_ids)
                return {"ok": True, "group": _filter_group_for_guest(saved, inv_ids, inv_gids)}
            return {"ok": True, "group": saved.model_dump()}

        if msg_type == "scene.activate":
            sid = str(payload.get("scene_id", ""))
            cfg = engine.activate_scene(sid, guest_mode=is_guest)
            await ws_hub.broadcast_event("state_changed", {"scope": "all"})
            return {"ok": True, "config": _dump_config_for_role(cfg, is_guest)}

        if msg_type == "effects.reset":
            saved = engine.reset_all_effect_overrides(guest_mode=is_guest)
            await ws_hub.broadcast_event("state_changed", {"scope": "all"})
            return {"ok": True, "config": _dump_config_for_role(saved, is_guest)}

        if msg_type == "audio.mic_frame":
            engine.submit_live_audio_frame(payload)
            return {"ok": True}

        if msg_type == "playback.start":
            show_id = str(payload.get("show_id", ""))
            loop_flag = bool(payload.get("loop", False))
            if is_guest:
                cfg = engine.get_config()
                target = next((s for s in cfg.shows if s.id == show_id), None)
                if target is not None and target.private:
                    raise PermissionError("This show is private")
                cur = engine.get_status().get("active_show")
                if isinstance(cur, dict) and cur.get("private"):
                    raise PermissionError("Cannot interrupt a private show in Guest Mode")
            show = engine.start_show(show_id, loop=loop_flag)
            await ws_hub.broadcast_event("state_changed", {"scope": "all"})
            return {"ok": True, "show": show.model_dump()}

        if msg_type == "playback.stop":
            if is_guest:
                cur = engine.get_status().get("active_show")
                if isinstance(cur, dict) and cur.get("private"):
                    raise PermissionError("Cannot stop a private show in Guest Mode")
            engine.stop_show()
            await ws_hub.broadcast_event("state_changed", {"scope": "all"})
            return {"ok": True}

        if msg_type == "playback.pause":
            if is_guest:
                cur = engine.get_status().get("active_show")
                if isinstance(cur, dict) and cur.get("private"):
                    raise PermissionError("Cannot pause a private show in Guest Mode")
            engine.set_paused(bool(payload.get("paused", True)))
            await ws_hub.broadcast_event("state_changed", {"scope": "status"})
            return {"ok": True}

        if msg_type == "playback.seek":
            if is_guest:
                cur = engine.get_status().get("active_show")
                if isinstance(cur, dict) and cur.get("private"):
                    raise PermissionError("Cannot seek a private show in Guest Mode")
            engine.seek_show(float(payload.get("seconds", 0.0)))
            return {"ok": True}

        if msg_type == "show.av_offset":
            if is_guest:
                raise PermissionError("Guest Mode cannot modify show settings")
            show_id = str(payload.get("show_id", ""))
            ms = int(payload.get("av_offset_ms", 0))
            saved = engine.set_show_av_offset(show_id, ms)
            await ws_hub.broadcast_event("state_changed", {"scope": "config"})
            return {"ok": True, "show": saved.model_dump()}

        # --- Plugin-Registered WebSocket RPC Actions (e.g. studio.preview, seq.*) ---
        ws_plugin = engine.plugins.resolve_ws_handler(msg_type)
        if ws_plugin is not None:
            return await ws_plugin.handle_ws_action(msg_type, payload, is_guest, ws_hub, sender)
        disabled_ws_pid = engine.plugins.find_disabled_ws_plugin(msg_type)
        if disabled_ws_pid is not None:
            if is_guest:
                raise PermissionError(f"Guest Mode cannot invoke '{msg_type}'")
            raise KeyError(f"Plugin '{disabled_ws_pid}' is not enabled")

        raise ValueError(f"Unknown WebSocket RPC method '{msg_type}'")

    @app.websocket("/ws")
    async def websocket_endpoint(ws: WebSocket):
        if not _is_ws_origin_allowed(ws):
            await ws.close(code=4403, reason="Cross-origin WebSocket rejected")
            return
        role = _get_ws_role(ws)
        if role is None:
            await ws.close(code=4401, reason="Authentication required")
            return
        await ws.accept()
        client = await ws_hub.register(ws, role)
        try:
            # Push initial status snapshot immediately on connect
            st = engine.get_status()
            st["ws_clients"] = ws_hub.client_count()
            await client.send_json_safe(
                {"event": "status", "data": _build_guest_status(st) if role == "guest" else st}
            )
            while True:
                raw = await ws.receive_text()
                cur_role = _get_ws_role(ws)
                if cur_role is None or cur_role != role:
                    await ws.close(
                        code=4401 if cur_role is None else 4403,
                        reason="Session expired or role changed",
                    )
                    return
                try:
                    msg = json.loads(raw)
                except Exception:
                    continue
                msg_id = msg.get("id")
                msg_type = str(msg.get("type", "")).strip()
                payload = msg.get("payload") if isinstance(msg.get("payload"), dict) else {}
                if msg_type == "preview.subscribe":
                    if role == "admin":
                        client.subscribed_preview = bool(payload.get("enabled", True))
                    if msg_id:
                        await client.send_json_safe({"id": msg_id, "ok": True, "data": {"subscribed": client.subscribed_preview}})
                    continue
                try:
                    res = await _handle_ws_rpc(role, msg_type, payload, sender=client)
                    if msg_id:
                        await client.send_json_safe({"id": msg_id, "ok": True, "data": res})
                except WsRpcError as exc:
                    if msg_id:
                        await client.send_json_safe(
                            {
                                "id": msg_id,
                                "ok": False,
                                "status": exc.status,
                                "error": str(exc),
                                **exc.extra,
                            }
                        )
                except PermissionError as exc:
                    if msg_id:
                        await client.send_json_safe({"id": msg_id, "ok": False, "status": 403, "error": str(exc)})
                except KeyError as exc:
                    if msg_id:
                        await client.send_json_safe({"id": msg_id, "ok": False, "status": 404, "error": str(exc)})
                except (ValueError, IndexError, FileNotFoundError) as exc:
                    if msg_id:
                        await client.send_json_safe({"id": msg_id, "ok": False, "status": 400, "error": str(exc)})
                except Exception as exc:
                    logger.warning("WS RPC error (%s): %s", msg_type, exc)
                    if msg_id:
                        await client.send_json_safe({"id": msg_id, "ok": False, "status": 500, "error": str(exc)})
        except WebSocketDisconnect:
            pass
        finally:
            ws_hub.unregister(client)

    return app
