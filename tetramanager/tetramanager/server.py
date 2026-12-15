"""FastAPI Web Server & REST API for TetraManager (TetraLED)."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import time
import uuid
from contextlib import asynccontextmanager
from typing import Any, Dict, List, Optional

import httpx
from fastapi import FastAPI, File, HTTPException, Query, Request, Response, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .acme_tls import (
    VALID_DNS_PROVIDERS,
    build_dns_provider,
    check_domain_dns,
    detect_lan_ip,
    normalize_domain,
    split_domain_host_and_apex,
)
from .ai_jobs import GuestAiRateLimiter, dispatch_antigravity_relay, sanitize_job_id
from .ai_shader_gen import (
    _dry_run_validate_shader,
    _normalize_sliders,
    build_shader_llm_context,
    generate_ai_shader,
    validate_and_normalize_ai_result,
)
from .engine import ShowEngine
from .fseq import inspect_fseq, parse_xlights_networks_xml
from .hue_streamer import (
    discover_hue_bridges,
    list_hue_areas_and_lights,
    list_hue_entertainment_areas,
    merge_hue_channels_with_bridge,
    pair_hue_bridge,
)
from .kasa_manager import (
    discover_kasa_devices,
    merge_kasa_devices,
    probe_single_kasa_device,
)
from .media_player import detect_media_type
from .models import (
    ControllerConfig,
    CustomEffectDef,
    EffectOverride,
    HueChannelConfig,
    KasaDeviceConfig,
    LightGroup,
    SequenceProject,
    ShowItem,
    StripConfig,
    TimelineClip,
    TransitionConfig,
    XlightsEffectRule,
)
from .sequencer_effects import DEFAULT_PALETTE_PRESETS, EFFECT_CATALOG, get_builtin_shader_template
from .xlights_importer import (
    apply_models_import,
    build_sequence_project_from_xsq,
    parse_xlights_models_xml,
    parse_xlights_sequence_xml,
    preview_models_import,
    preview_sequence_import,
    unpack_xlights_upload,
)
from .spatial_mapper import (
    SpatialCalibrationSession,
    decode_graycode_video,
    reconstruct_3d_from_views,
    transform_spatial_map,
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
from .ws_hub import WebSocketHub, WsClient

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


class MasterPowerRequest(BaseModel):
    power: bool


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
    live: bool = False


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
    include_extra_lights: Optional[bool] = None
    channels: Optional[List[HueChannelConfig]] = None


class KasaConfigUpdate(BaseModel):
    enabled: Optional[bool] = None
    username: Optional[str] = None
    password: Optional[str] = None
    clear_credentials: bool = False
    devices: Optional[List[KasaDeviceConfig]] = None


class KasaAddIpRequest(BaseModel):
    ip: str


class DomainConfigRequest(BaseModel):
    enabled: Optional[bool] = None
    domain: Optional[str] = None
    wildcard: Optional[bool] = None
    email: Optional[str] = None
    provider: Optional[str] = None
    staging: Optional[bool] = None
    auto_renew: Optional[bool] = None
    redirect_http_to_domain: Optional[bool] = None
    api_token: Optional[str] = None
    api_key: Optional[str] = None
    api_secret: Optional[str] = None
    api_user: Optional[str] = None
    webhook_url: Optional[str] = None
    clear_secrets: bool = False


class DomainCertUploadRequest(BaseModel):
    cert_pem: str
    key_pem: str


class DomainDnsCheckRequest(BaseModel):
    domain: Optional[str] = None
    expected_lan_ip: Optional[str] = None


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


class AiConfigRequest(BaseModel):
    provider: Optional[str] = None
    model: Optional[str] = None
    base_url: Optional[str] = None
    api_key: Optional[str] = None
    clear_api_key: bool = False
    ollama_url: Optional[str] = None
    ollama_model: Optional[str] = None
    antigravity_relay_url: Optional[str] = None
    antigravity_relay_secret: Optional[str] = None
    clear_relay_secret: bool = False
    antigravity_model_tier: Optional[str] = None
    guest_ai_enabled: Optional[bool] = None
    guest_ai_provider: Optional[str] = None
    guest_ai_per_min: Optional[int] = None
    guest_ai_per_hour: Optional[int] = None


class AiShaderGenerateRequest(BaseModel):
    project: SequenceProject
    clip_id: str
    prompt: str
    mode: str = "single_shader"  # "single_shader" | "multi_effect"
    provider_override: Optional[str] = None
    model_tier: Optional[str] = None
    preserve_tweaks: bool = True


class StudioPreviewRequest(BaseModel):
    active: bool = True
    effect: Optional[CustomEffectDef] = None
    target_id: str = "all"


class StudioAiGenerateRequest(BaseModel):
    prompt: str
    effect_id: str = ""
    provider_override: Optional[str] = None
    model_tier: Optional[str] = None
    active_palette_hex: List[str] = []


class GuestAiGenerateRequest(BaseModel):
    prompt: str
    provider: Optional[str] = None  # Ignored / 403 if attempting Antigravity!
    apply_global: bool = True


class OllamaPullRequest(BaseModel):
    model: str


class AiJobCompleteRequest(BaseModel):
    result: Dict[str, Any]
    provider: str = "antigravity_chat"


class AiJobFailRequest(BaseModel):
    error: str = "Failed"


class AiShaderValidateRequest(BaseModel):
    code: str
    sliders: List[Dict[str, Any]] = []


class BakeSequenceRequest(BaseModel):
    filename: Optional[str] = None
    create_show: bool = True
    show_name: Optional[str] = None
    progress: str = "in_progress"
    target_fps: Optional[int] = None


class XlightsRulesUpdateRequest(BaseModel):
    rules: List[XlightsEffectRule]


class XlightsModelsImportRequest(BaseModel):
    upload_id: str
    model_mappings: Dict[str, str] = {}
    create_groups: bool = True
    import_submodels_as_zones: bool = True
    import_3d_positions: bool = False
    create_virtual_for_unmatched: bool = False


class XlightsSequenceImportRequest(BaseModel):
    upload_id: str
    project_name: Optional[str] = None
    target_fps: Optional[int] = None
    media_file: Optional[str] = None
    import_bundled_media: bool = True
    import_bundled_models: bool = True
    model_mappings: Dict[str, str] = {}
    effect_overrides: Dict[str, str] = {}
    save_overrides_to_rules: bool = False
    import_timing_tracks: Optional[List[str]] = None


class CalibrationStartRequest(BaseModel):
    mode: str = "graycode"  # "graycode" | "ping"
    slot_ms: int = 110
    repeat: bool = True
    pause_between_ms: int = 800
    brightness: int = 235
    ping_led_idx: int = -1
    ping_duration_sec: float = 6.0


class SpatialTransformRequest(BaseModel):
    rot_x_deg: float = 0.0
    rot_y_deg: float = 0.0
    rot_z_deg: float = 0.0
    flip_x: bool = False
    flip_y: bool = False
    flip_z: bool = False
    recenter: bool = False


def create_app(base_dir: str, http_port: int = 8080) -> FastAPI:
    engine = ShowEngine(base_dir=base_dir, http_port=http_port)
    ws_hub = WebSocketHub()
    engine.set_preview_callback(ws_hub.push_preview_from_thread)
    guest_ai_limiter = GuestAiRateLimiter()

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
    app.state.engine = engine
    app.state.ws_hub = ws_hub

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
      <img src="/static/icon-192.png" alt="TetraLED" class="brand-icon" />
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
        "/api/hue/status",
        "/api/kasa/status",
        "/api/scenes",
        "/api/groups",
        "/api/shows",
        "/api/effects/custom",
        "/api/guest/ai/status",
    }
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
        "/api/guest/ai/generate",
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
        re.compile(r"^/api/kasa/devices/[^/]+$"),
    )
    GUEST_ALLOWED_SETTINGS_KEYS = {
        "global_brightness",
        "idle_mode",
        "solid_color",
        "test_speed",
        "warm_white",
        "shimmer",
        "custom_effect_id",
        "custom_effect_params",
        "home_bpm",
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

    # ------------------------------------------------------------------
    # Custom Domain & Trusted HTTPS (Let's Encrypt DNS-01 + SNI)
    # ------------------------------------------------------------------
    def _build_domain_status() -> Dict[str, Any]:
        dcfg = engine.security.get_domain_config(include_secrets=False)
        tls_st = engine.tls_router.get_status()
        ssl_info = engine.security.get_ssl_info()
        https_port = int(ssl_info.get("https_port", 8443))
        dom = normalize_domain(str(dcfg.get("domain") or ""))
        rel_host, apex = split_domain_host_and_apex(dom) if dom else ("", "")
        url_port = "" if https_port == 443 else f":{https_port}"
        return {
            "config": dcfg,
            "tls": tls_st,
            "https_port": https_port,
            "http_redirect_port": int(ssl_info.get("http_redirect_port", 0)),
            "access_url": f"https://{dom}{url_port}/" if dom else "",
            "dns_hint": {
                "host": rel_host,
                "apex": apex,
                "lan_ip": tls_st.get("lan_ip") or detect_lan_ip(),
            },
            "providers": list(VALID_DNS_PROVIDERS),
        }

    @app.get("/api/domain/status")
    async def get_domain_status():
        return _build_domain_status()

    @app.post("/api/domain/config")
    async def save_domain_config(req: DomainConfigRequest):
        updates = req.model_dump(exclude_none=True)
        updates.pop("clear_secrets", None)
        if "domain" in updates:
            raw_d = str(updates["domain"]).strip()
            if raw_d:
                clean_d = normalize_domain(raw_d)
                if not clean_d:
                    raise HTTPException(
                        status_code=400,
                        detail="Invalid domain name (enter a public hostname like lights.example.com, not an IP)",
                    )
                updates["domain"] = clean_d
            else:
                updates["domain"] = ""
        if "provider" in updates:
            prov = str(updates["provider"]).strip().lower()
            if prov not in VALID_DNS_PROVIDERS:
                raise HTTPException(status_code=400, detail=f"Unsupported DNS provider '{prov}'")
            updates["provider"] = prov
        engine.security.set_domain_config(updates, clear_secrets=bool(req.clear_secrets))
        engine.tls_router.reload_contexts()
        return {"ok": True, **_build_domain_status()}

    @app.post("/api/domain/check-dns")
    async def api_domain_check_dns(req: DomainDnsCheckRequest):
        dcfg = engine.security.get_domain_config(include_secrets=False)
        dom = normalize_domain(req.domain or dcfg.get("domain") or "")
        if not dom:
            raise HTTPException(status_code=400, detail="Enter and save a domain name first")
        pending = engine.tls_router.get_pending_order()
        exp_txt = ""
        txt_fqdn = f"_acme-challenge.{dom}"
        if pending and pending.get("challenges"):
            ch0 = pending["challenges"][0]
            exp_txt = str(ch0.get("txt_value") or "")
            txt_fqdn = str(ch0.get("fqdn") or txt_fqdn)
        res = await asyncio.to_thread(
            check_domain_dns,
            dom,
            req.expected_lan_ip or detect_lan_ip(),
            exp_txt,
            txt_fqdn,
        )
        return res

    @app.post("/api/domain/set-a-record")
    async def api_domain_set_a_record():
        dcfg = engine.security.get_domain_config(include_secrets=True)
        dom = normalize_domain(dcfg.get("domain") or "")
        if not dom:
            raise HTTPException(status_code=400, detail="Save a domain name first")
        lan_ip = detect_lan_ip()
        if not lan_ip:
            raise HTTPException(status_code=500, detail="Could not detect Raspberry Pi LAN IP")
        try:
            provider = build_dns_provider(dcfg)
            res = await asyncio.to_thread(provider.set_a_record, dom, lan_ip)
            return res
        except NotImplementedError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"DNS A record update failed: {exc}")

    @app.post("/api/domain/acme/start-manual")
    async def api_domain_acme_start_manual():
        try:
            order = await asyncio.to_thread(engine.tls_router.start_manual_issue)
            return {"ok": True, "order": order, **_build_domain_status()}
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/domain/acme/complete-manual")
    async def api_domain_acme_complete_manual():
        try:
            meta = await asyncio.to_thread(engine.tls_router.complete_manual_issue)
            return {"ok": True, "cert": meta, **_build_domain_status()}
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/domain/acme/issue")
    async def api_domain_acme_issue_auto():
        try:
            meta = await asyncio.to_thread(engine.tls_router.issue_automated)
            return {"ok": True, "cert": meta, **_build_domain_status()}
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/domain/cert/upload")
    async def api_domain_cert_upload(req: DomainCertUploadRequest):
        try:
            meta = engine.tls_router.install_custom_certificate(
                req.cert_pem.encode("utf-8"),
                req.key_pem.encode("utf-8"),
            )
            return {"ok": True, "cert": meta, **_build_domain_status()}
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Invalid certificate/key pair: {exc}")

    @app.delete("/api/domain/cert")
    async def api_domain_cert_delete():
        engine.tls_router.remove_custom_certificate()
        return {"ok": True, **_build_domain_status()}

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
                if not req.guest_mode_enabled:
                    await ws_hub.disconnect_guests()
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
        if isinstance(out.get("kasa"), dict):
            k = dict(out["kasa"])
            k["devices"] = [
                {**d.model_dump(), "ip": ""}
                for d in cfg_obj.kasa.devices
                if not d.private
            ]
            out["kasa"] = k
        out["controllers"] = [
            cd for c in cfg_obj.controllers if (cd := _filter_controller_for_guest(c)) is not None
        ]
        out["groups"] = [
            gd for g in cfg_obj.groups if (gd := _filter_group_for_guest(g, priv_ids)) is not None
        ]
        out.pop("dismissed_auto_groups", None)
        out.pop("auto_groups_initialized", None)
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
            cid_req = str(clean_payload.get("custom_effect_id") or "").strip()
            if cid_req:
                ceff = engine.sequencer.custom_effects.get_effect(cid_req)
                if ceff is not None and ceff.private:
                    raise HTTPException(status_code=403, detail="This custom effect is private")
        if not live:
            logger.info("Settings updated via API: %s", clean_payload)
        updated = (
            engine.update_settings(clean_payload, defer_save=True)
            if live
            else await asyncio.to_thread(engine.update_settings, clean_payload, False)
        )
        if "node_frame_interp" in clean_payload:
            targets = [c for c in updated.controllers if c.ip]
            if targets:
                await asyncio.gather(
                    *(engine.controllers.push_frame_interp(c, updated.node_frame_interp) for c in targets),
                    return_exceptions=True,
                )
        await ws_hub.broadcast_event("state_changed", {"scope": "config"})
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
            await ws_hub.broadcast_event("state_changed", {"scope": "controllers"})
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

    @app.patch("/api/controllers/{controller_id}/strips/{strip_index}/zones/{zone_index}")
    async def patch_strip_zone_state(
        controller_id: str, strip_index: int, zone_index: int, req: StripStatePatch, request: Request
    ):
        is_guest = getattr(request.state, "auth_role", "admin") == "guest"
        if is_guest:
            if req.name is not None or req.private is not None or req.transition is not None or req.clear_transition:
                raise HTTPException(status_code=403, detail="Guest Mode cannot rename lights, change privacy, or edit fade timing")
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
            if req.name is not None or req.private is not None or req.transition is not None or req.clear_transition:
                raise HTTPException(status_code=403, detail="Guest Mode cannot rename lights, change privacy, or edit fade timing")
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
        lights = []
        try:
            areas, lights = await list_hue_areas_and_lights(saved.bridge_ip, saved.username)
        except Exception as exc:
            logger.warning("Paired Hue Bridge, but failed to list areas/lights: %s", exc)
        return {"ok": True, "bridge_ip": saved.bridge_ip, "areas": areas, "lights": lights}

    @app.get("/api/hue/areas")
    async def api_hue_areas():
        h = engine.get_hue_config_snapshot()
        if not h.bridge_ip or not h.username:
            raise HTTPException(status_code=400, detail="Pair a Hue Bridge first")
        try:
            areas, lights = await list_hue_areas_and_lights(h.bridge_ip, h.username)
            return {"areas": areas, "lights": lights}
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Failed to query Hue Bridge: {exc}")

    @app.post("/api/hue/sync-lights")
    async def api_hue_sync_lights():
        """Fetch all Entertainment Areas & CLIP v2 lights from the Bridge and merge into Hue config."""
        h = engine.get_hue_config_snapshot()
        if not h.bridge_ip or not h.username:
            raise HTTPException(status_code=400, detail="Pair a Hue Bridge first")
        try:
            areas, lights = await list_hue_areas_and_lights(h.bridge_ip, h.username)
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Failed to query Hue Bridge: {exc}")

        area_obj = next((a for a in areas if a.get("id") == h.area_id), None) if h.area_id else None
        merged = merge_hue_channels_with_bridge(
            existing_channels=h.channels,
            area_obj=area_obj,
            all_lights=lights,
            include_extra_lights=bool(h.include_extra_lights),
        )
        updates: Dict[str, Any] = {"channels": [c.model_dump() for c in merged]}
        if area_obj is not None:
            updates["area_name"] = area_obj.get("name") or h.area_name
        saved = engine.update_hue_config(updates)
        cfg_safe = saved.model_dump()
        cfg_safe["paired"] = bool(saved.username and saved.client_key)
        cfg_safe["client_key"] = "***" if saved.client_key else ""
        cfg_safe["username"] = "***" if saved.username else ""
        return {
            "ok": True,
            "areas": areas,
            "lights": lights,
            "ent_count": len(saved.entertainment_channels()),
            "extra_count": len(saved.extra_channels()),
            "config": cfg_safe,
            "status": engine.hue.get_status(),
        }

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
            if req.name is not None or req.private is not None or req.transition is not None or req.clear_transition:
                raise HTTPException(status_code=403, detail="Guest Mode cannot rename Hue lights, change privacy, or edit fade timing")
            h_cur = engine.get_hue_config_snapshot()
            ch_cur = next((c for c in h_cur.channels if c.channel_id == channel_id), None)
            if ch_cur is not None and ch_cur.private:
                raise HTTPException(status_code=403, detail="This light is private")
        try:
            _hue_kwargs = dict(
                channel_id=channel_id,
                power=req.power,
                brightness=req.brightness,
                name=req.name,
                effect=req.effect,
                clear_effect=req.clear_effect,
                transition=req.transition,
                clear_transition=req.clear_transition,
                private=req.private,
                defer_save=req.live,
            )
            saved = (
                engine.update_hue_channel(**_hue_kwargs)
                if req.live
                else await asyncio.to_thread(engine.update_hue_channel, **_hue_kwargs)
            )
            await ws_hub.broadcast_event("state_changed", {"scope": "hue"})
            ch_list = [c.model_dump() for c in saved.channels if (not is_guest) or (not c.private)]
            return {"ok": True, "channels": ch_list}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    # ------------------------------------------------------------------
    # TP-Link Kasa / Tapo LAN Lights, Dimmers & Plugs (Non-Show)
    # ------------------------------------------------------------------
    def _kasa_payload(is_guest: bool = False) -> Dict[str, Any]:
        k = engine.get_kasa_config_snapshot()
        st = engine.kasa.get_status()
        creds = engine.security.get_kasa_public_status()
        cfg_safe = k.model_dump()
        if is_guest:
            cfg_safe["devices"] = [
                {**d.model_dump(), "ip": ""}
                for d in k.devices
                if not d.private
            ]
            creds = {"username": "", "has_password": False, "has_credentials": False}
            priv_ids = {d.id for d in k.devices if d.private}
            st = dict(st)
            st["devices"] = {did: v for did, v in (st.get("devices") or {}).items() if did not in priv_ids}
        return {"config": cfg_safe, "status": st, "credentials": creds}

    @app.get("/api/kasa/status")
    async def get_kasa_status(request: Request):
        is_guest = getattr(request.state, "auth_role", "admin") == "guest"
        return _kasa_payload(is_guest=is_guest)

    @app.post("/api/kasa/discover")
    async def api_kasa_discover():
        user, pwd = engine.security.get_kasa_credentials()
        try:
            found = await discover_kasa_devices(username=user, password=pwd, timeout=3.5)
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Kasa discovery failed: {exc}")
        cur = engine.get_kasa_config_snapshot()
        merged = merge_kasa_devices(cur.devices, found)
        engine.update_kasa_config({"devices": [d.model_dump() for d in merged]})
        payload = _kasa_payload(is_guest=False)
        payload["ok"] = True
        payload["discovered_count"] = len(found)
        return payload

    @app.post("/api/kasa/add-ip")
    async def api_kasa_add_ip(req: KasaAddIpRequest):
        ip = req.ip.strip()
        if not ip:
            raise HTTPException(status_code=400, detail="Kasa device IP is required")
        user, pwd = engine.security.get_kasa_credentials()
        try:
            entries = await probe_single_kasa_device(ip, username=user, password=pwd)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Could not connect to Kasa device at {ip}: {exc}")
        cur = engine.get_kasa_config_snapshot()
        merged = merge_kasa_devices(cur.devices, entries)
        engine.update_kasa_config({"devices": [d.model_dump() for d in merged]})
        payload = _kasa_payload(is_guest=False)
        payload["ok"] = True
        payload["added_count"] = len(entries)
        return payload

    @app.post("/api/kasa/config")
    async def api_update_kasa_config(req: KasaConfigUpdate):
        if req.clear_credentials or req.username is not None or req.password is not None:
            engine.security.set_kasa_credentials(
                username=req.username,
                password=req.password,
                clear=bool(req.clear_credentials),
            )
            engine.kasa.notify_config_changed()
        updates: Dict[str, Any] = {}
        if req.enabled is not None:
            updates["enabled"] = bool(req.enabled)
        if req.devices is not None:
            updates["devices"] = [d.model_dump() for d in req.devices]
        if updates:
            engine.update_kasa_config(updates)
        payload = _kasa_payload(is_guest=False)
        payload["ok"] = True
        return payload

    @app.patch("/api/kasa/devices/{device_id}")
    async def api_patch_kasa_device(device_id: str, req: StripStatePatch, request: Request):
        is_guest = getattr(request.state, "auth_role", "admin") == "guest"
        if is_guest:
            if req.name is not None or req.private is not None or req.transition is not None or req.clear_transition:
                raise HTTPException(status_code=403, detail="Guest Mode cannot rename Kasa devices, change privacy, or edit fade timing")
            k_cur = engine.get_kasa_config_snapshot()
            d_cur = next((d for d in k_cur.devices if d.id == device_id), None)
            if d_cur is not None and d_cur.private:
                raise HTTPException(status_code=403, detail="This light is private")
        try:
            _kasa_kwargs = dict(
                device_id=device_id,
                power=req.power,
                brightness=req.brightness,
                name=req.name,
                effect=req.effect,
                clear_effect=req.clear_effect,
                transition=req.transition,
                clear_transition=req.clear_transition,
                private=req.private,
                defer_save=req.live,
            )
            saved = (
                engine.update_kasa_device(**_kasa_kwargs)
                if req.live
                else await asyncio.to_thread(engine.update_kasa_device, **_kasa_kwargs)
            )
            await ws_hub.broadcast_event("state_changed", {"scope": "kasa"})
            d_list = [
                ({**d.model_dump(), "ip": ""} if is_guest else d.model_dump())
                for d in saved.devices
                if (not is_guest) or (not d.private)
            ]
            return {"ok": True, "devices": d_list}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    @app.delete("/api/kasa/devices/{device_id}")
    async def api_delete_kasa_device(device_id: str):
        removed = engine.delete_kasa_device(device_id)
        if not removed:
            raise HTTPException(status_code=404, detail=f"Kasa device '{device_id}' not found")
        payload = _kasa_payload(is_guest=False)
        payload["ok"] = True
        return payload

    # ------------------------------------------------------------------
    # Per-light Effect Overrides, Light Groups, and Scenes
    # ------------------------------------------------------------------
    @app.post("/api/lights/master-power")
    async def api_master_power(req: MasterPowerRequest, request: Request):
        is_guest = getattr(request.state, "auth_role", "admin") == "guest"
        saved = engine.set_master_power(req.power, guest_mode=is_guest)
        await ws_hub.broadcast_event("state_changed", {"scope": "all"})
        d = _redact_config_for_guest(saved) if is_guest else saved.model_dump()
        return {"ok": True, "power": bool(req.power), "config": d}

    @app.post("/api/effects/reset-overrides")
    async def api_reset_effect_overrides(request: Request):
        is_guest = getattr(request.state, "auth_role", "admin") == "guest"
        saved = engine.reset_all_effect_overrides(guest_mode=is_guest)
        await ws_hub.broadcast_event("state_changed", {"scope": "all"})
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
        await ws_hub.broadcast_event("state_changed", {"scope": "all"})
        return {"ok": True, "group": saved.model_dump()}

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
            await ws_hub.broadcast_event("state_changed", {"scope": "all"})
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

    @app.get("/api/ai/config")
    async def get_ai_config():
        return {"ok": True, "ai": engine.security.get_ai_config(include_secret=False)}

    @app.post("/api/ai/config")
    async def save_ai_config(req: AiConfigRequest):
        saved = engine.security.set_ai_config(
            provider=req.provider,
            model=req.model,
            base_url=req.base_url,
            api_key=req.api_key,
            clear_api_key=req.clear_api_key,
            ollama_url=req.ollama_url,
            ollama_model=req.ollama_model,
            antigravity_relay_url=req.antigravity_relay_url,
            antigravity_relay_secret=req.antigravity_relay_secret,
            clear_relay_secret=req.clear_relay_secret,
            antigravity_model_tier=req.antigravity_model_tier,
            guest_ai_enabled=req.guest_ai_enabled,
            guest_ai_provider=req.guest_ai_provider,
            guest_ai_per_min=req.guest_ai_per_min,
            guest_ai_per_hour=req.guest_ai_per_hour,
        )
        return {"ok": True, "ai": saved}

    # ------------------------------------------------------------------
    # Built-In Local Pi 5 Ollama Model Manager (Admin-Only)
    # ------------------------------------------------------------------
    @app.get("/api/ai/ollama/status")
    async def api_ollama_status():
        ai_cfg = engine.security.get_ai_config(include_secret=False)
        st = await engine.sequencer.ollama.get_status(ai_cfg.get("ollama_url") or "http://127.0.0.1:11434")
        return {"ok": True, **st}

    @app.post("/api/ai/ollama/pull")
    async def api_ollama_pull(req: OllamaPullRequest):
        ai_cfg = engine.security.get_ai_config(include_secret=False)
        url = ai_cfg.get("ollama_url") or "http://127.0.0.1:11434"
        try:
            from .ollama_manager import validate_ollama_model_name
            clean_model = validate_ollama_model_name(req.model)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

        def _emit(ev: Dict[str, Any]) -> None:
            ws_hub.push_event_from_thread("ollama_pull_progress", ev, admin_only=True)

        async def _bg_pull() -> None:
            try:
                await engine.sequencer.ollama.pull_model(clean_model, base_url=url, progress_cb=_emit)
            except Exception as exc:
                logger.warning("Background Ollama pull failed: %s", exc)

        if engine.sequencer.ollama.get_pull_state().get("active"):
            raise HTTPException(status_code=409, detail="Another Ollama model download is already in progress")
        asyncio.create_task(_bg_pull())
        return {"ok": True, "started": True, "model": clean_model}

    @app.delete("/api/ai/ollama/models/{model_name:path}")
    async def api_ollama_delete(model_name: str):
        ai_cfg = engine.security.get_ai_config(include_secret=False)
        url = ai_cfg.get("ollama_url") or "http://127.0.0.1:11434"
        try:
            await engine.sequencer.ollama.delete_model(model_name, base_url=url)
            return {"ok": True}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Failed deleting Ollama model: {exc}")

    # ------------------------------------------------------------------
    # Admin-Only Antigravity Chat Job Queue & PC CreateConversation Relay
    # (STRICTLY Admin-Only: Guests NEVER have access — 403 enforced!)
    # ------------------------------------------------------------------
    @app.get("/api/ai/jobs")
    async def api_list_ai_jobs(status: Optional[str] = Query(default=None), limit: int = Query(default=30, ge=1, le=100)):
        return {"ok": True, "jobs": engine.sequencer.ai_jobs.list_jobs(status=status, limit=limit)}

    @app.get("/api/ai/jobs/{job_id}")
    async def api_get_ai_job(job_id: str):
        try:
            job = engine.sequencer.ai_jobs.get_job(job_id)
            return {"ok": True, "job": job}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    @app.post("/api/ai/jobs/{job_id}/complete")
    async def api_complete_ai_job(job_id: str, req: AiJobCompleteRequest):
        try:
            job = engine.sequencer.ai_jobs.get_job(job_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

        ctx = job.get("context") or {}
        timing = ctx.get("clip_timing") or {}
        target_ref = job.get("target_ref") or {}
        try:
            validated = validate_and_normalize_ai_result(
                raw=req.result,
                mode=str(job.get("mode") or "single_shader"),
                parent_track_id=str(target_ref.get("track_id") or "trk_all"),
                parent_start_ms=float(timing.get("start_ms", 0.0)),
                parent_end_ms=float(timing.get("end_ms", 12000.0)),
                preserved_tweaks=ctx.get("preserved_user_tweaks") if job.get("preserve_tweaks", True) else None,
                provider_label=req.provider or "antigravity_chat",
            )
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"AI result failed AST/dry-run validation: {exc}")

        completed = engine.sequencer.ai_jobs.complete_job(job_id, validated, provider=req.provider or "antigravity_chat")
        await ws_hub.broadcast_event(
            "ai_job_completed",
            {
                "job_id": completed["id"],
                "kind": completed.get("kind"),
                "mode": completed.get("mode"),
                "target_ref": completed.get("target_ref"),
                "result": validated,
            },
            admin_only=True,
        )
        return {"ok": True, "job": completed, "result": validated}

    @app.post("/api/ai/jobs/{job_id}/fail")
    async def api_fail_ai_job(job_id: str, req: AiJobFailRequest):
        try:
            job = engine.sequencer.ai_jobs.fail_job(job_id, req.error)
            await ws_hub.broadcast_event("ai_job_failed", {"job_id": job["id"], "error": req.error}, admin_only=True)
            return {"ok": True, "job": job}
        except (ValueError, KeyError) as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    @app.post("/api/ai/jobs/{job_id}/cancel")
    async def api_cancel_ai_job(job_id: str):
        try:
            job = engine.sequencer.ai_jobs.cancel_job(job_id)
            return {"ok": True, "job": job}
        except (ValueError, KeyError) as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    @app.post("/api/ai/relay/test")
    async def api_test_antigravity_relay():
        ai_cfg = engine.security.get_ai_config(include_secret=True)
        relay_url = str(ai_cfg.get("antigravity_relay_url") or "").strip().rstrip("/")
        if not relay_url:
            raise HTTPException(status_code=400, detail="Antigravity PC Relay URL is not configured")
        headers = {}
        sec = str(ai_cfg.get("antigravity_relay_secret") or "")
        if sec:
            headers["Authorization"] = f"Bearer {sec}"
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                r = await client.get(f"{relay_url}/health", headers=headers)
                r.raise_for_status()
                return {"ok": True, "relay": r.json() if r.content else {"status": "ok"}}
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"PC Relay health check failed: {exc}")

    # ------------------------------------------------------------------
    # WLED-Style Effect Studio & Unified Custom Effects Library
    # ------------------------------------------------------------------
    @app.get("/api/effects/custom")
    async def api_list_custom_effects(request: Request):
        is_guest = getattr(request.state, "auth_role", "admin") == "guest"
        effs = engine.sequencer.custom_effects.list_effects(include_private=not is_guest)
        return {"ok": True, "effects": [e.model_dump() for e in effs]}

    @app.post("/api/effects/custom")
    async def api_save_custom_effect(eff: CustomEffectDef):
        # Validate any custom shader layers before saving
        for lay in eff.layers:
            if lay.source_kind == "shader" and lay.shader_code.strip():
                try:
                    _dry_run_validate_shader(lay.shader_code, eff.sliders)
                except Exception as exc:
                    raise HTTPException(status_code=400, detail=f"Layer '{lay.name}' shader error: {exc}")
        saved = engine.sequencer.custom_effects.upsert_effect(eff)
        await ws_hub.broadcast_event("state_changed", {"scope": "custom_effects"})
        return {"ok": True, "effect": saved.model_dump()}

    @app.delete("/api/effects/custom/{effect_id}")
    async def api_delete_custom_effect(effect_id: str):
        if not engine.sequencer.custom_effects.delete_effect(effect_id):
            raise HTTPException(status_code=404, detail="Custom effect not found")
        await ws_hub.broadcast_event("state_changed", {"scope": "custom_effects"})
        return {"ok": True}

    @app.post("/api/effects/custom/preview")
    async def api_studio_preview(req: StudioPreviewRequest):
        if req.active and req.effect is not None:
            for lay in req.effect.layers:
                if lay.source_kind == "shader" and lay.shader_code.strip():
                    try:
                        _dry_run_validate_shader(lay.shader_code, req.effect.sliders)
                    except Exception as exc:
                        raise HTTPException(status_code=400, detail=f"Shader preview error: {exc}")
        st = engine.set_studio_preview(active=req.active, effect_def=req.effect, target_id=req.target_id)
        return {"ok": True, **st}

    @app.get("/api/effects/shader-template/{effect_type}")
    async def api_get_shader_template(effect_type: str):
        return {"ok": True, **get_builtin_shader_template(effect_type)}

    @app.post("/api/effects/studio/ai-generate")
    async def api_studio_ai_generate(req: StudioAiGenerateRequest, request: Request):
        prompt_txt = (req.prompt or "").strip()
        if not prompt_txt:
            raise HTTPException(status_code=400, detail="Prompt is required")
        ai_cfg = engine.security.get_ai_config(include_secret=True)
        prov = (req.provider_override or ai_cfg.get("provider") or "builtin").strip().lower()
        tier = (req.model_tier or ai_cfg.get("antigravity_model_tier") or "flash").strip().lower()
        cfg = engine.get_config()
        models = engine.sequencer.describe_room_models(cfg)
        layout = engine.sequencer.get_room_layout(cfg)
        ctx = {
            "song": {"project_name": "Effect Studio Live", "bpm": cfg.home_bpm, "fps": 60, "has_audio_analysis": False, "has_video_analysis": False},
            "has_calibrated_3d_map": layout.has_calibrated_3d,
            "room_models": models[:24],
            "active_palette_hex": req.active_palette_hex or ["#00f5ff", "#6e56ff", "#ff0088"],
            "effect_id": req.effect_id,
        }
        if prov in ("antigravity_chat", "antigravity_relay"):
            job = engine.sequencer.ai_jobs.create_job(
                kind="studio_effect",
                mode="studio_effect",
                prompt=prompt_txt,
                context=ctx,
                target_ref={"effect_id": req.effect_id},
                model_tier=tier,
                dispatch_mode=prov,
            )
            dispatched = False
            relay_msg = "Job queued — paste trigger into Antigravity Chat"
            conv_id = ""
            if prov == "antigravity_relay":
                pi_url = f"{request.url.scheme}://{request.headers.get('host', '')}"
                dispatched, relay_msg, conv_id = await dispatch_antigravity_relay(
                    relay_url=str(ai_cfg.get("antigravity_relay_url") or ""),
                    relay_secret=str(ai_cfg.get("antigravity_relay_secret") or ""),
                    job=job,
                    pi_base_url=pi_url,
                )
                if dispatched:
                    job = engine.sequencer.ai_jobs.mark_dispatched(job["id"], relay_msg, conv_id)
            await ws_hub.broadcast_event("ai_job_created", {"job_id": job["id"], "kind": "studio_effect"}, admin_only=True)
            return {
                "ok": True,
                "queued": True,
                "dispatched": dispatched,
                "relay_status": relay_msg,
                "conversation_id": conv_id,
                "job_id": job["id"],
                "trigger_text": job["trigger_text"],
            }

        run_cfg = {**ai_cfg, "provider": prov}
        res = await generate_ai_shader(prompt_txt, ctx, run_cfg, mode="studio_effect")
        return res

    # ------------------------------------------------------------------
    # Sandboxed Guest Mode AI Effect Generation (Best Cost & Safety Split)
    # NEVER offers or routes to Antigravity Chat / CreateConversation!
    # ------------------------------------------------------------------
    @app.get("/api/guest/ai/status")
    async def api_guest_ai_status():
        return {"ok": True, "guest_ai": engine.security.get_guest_ai_public_config()}

    @app.post("/api/guest/ai/generate")
    async def api_guest_ai_generate(req: GuestAiGenerateRequest, request: Request):
        is_guest = getattr(request.state, "auth_role", "admin") == "guest"
        req_prov = (req.provider or "").strip().lower()
        if req_prov in ("antigravity_chat", "antigravity_relay", "antigravity"):
            raise HTTPException(status_code=403, detail="Antigravity integration is not available in Guest Mode")

        g_cfg = engine.security.get_guest_ai_public_config()
        if is_guest and not g_cfg.get("enabled", True):
            raise HTTPException(status_code=403, detail="Guest AI generation is disabled by the administrator")

        prompt_txt = (req.prompt or "").strip()[:320]
        if not prompt_txt:
            raise HTTPException(status_code=400, detail="Please describe the lighting effect you want")

        client_ip = request.client.host if request.client else "guest"
        allowed, retry_s = guest_ai_limiter.check_and_record(
            client_key=f"{client_ip}:guest",
            per_min=int(g_cfg.get("per_min", 3)),
            per_hour=int(g_cfg.get("per_hour", 15)),
        )
        if not allowed:
            raise HTTPException(status_code=429, detail=f"Guest AI rate limit reached — try again in {retry_s}s")

        ai_cfg = engine.security.get_ai_config(include_secret=True)
        # Strictly force safe, low-cost sandboxed provider (Local Pi Ollama $0 / Gemini Flash-Lite / Built-in)
        safe_prov = str(g_cfg.get("provider") or "ollama_local")
        if safe_prov not in ("ollama_local", "gemini_flash_lite", "builtin"):
            safe_prov = "ollama_local"

        cfg = engine.get_config()
        ctx = {
            "song": {"project_name": "Guest Room Vibe", "bpm": cfg.home_bpm, "fps": 60, "has_audio_analysis": False, "has_video_analysis": False},
            "active_palette_hex": ["#00f5ff", "#ff5cc8", "#ffe600", "#2ee6a6"],
        }
        run_cfg = {
            "provider": safe_prov,
            "ollama_url": ai_cfg.get("ollama_url") or "http://127.0.0.1:11434",
            "ollama_model": ai_cfg.get("ollama_model") or "qwen2.5-coder:1.5b",
            "gemini_api_key": ai_cfg.get("gemini_api_key") or "",
            "api_key": ai_cfg.get("gemini_api_key") or "",
        }
        res = await generate_ai_shader(prompt_txt, ctx, run_cfg, mode="studio_effect")

        # Save into a dedicated rolling Guest slot (so guests cannot bloat the Admin's library)
        from .models import EffectLayerDef, ShaderParamSpec
        guest_eff = CustomEffectDef(
            id="guest_ai_live",
            name=f"Guest AI · {str(res.get('name') or prompt_txt[:24])[:32]}",
            description=str(res.get("description") or prompt_txt),
            category="Guest AI",
            accent_color=str(res.get("accent_color") or "#d66bff"),
            layers=[EffectLayerDef.model_validate(l) for l in (res.get("layers") or [])],
            sliders=[ShaderParamSpec.model_validate(s) for s in (res.get("sliders") or [])],
            slider_values=dict(res.get("slider_values") or {}),
            ai_prompt=prompt_txt,
            ai_provider=str(res.get("provider") or safe_prov),
            private=False,
        )
        saved_eff = engine.sequencer.custom_effects.upsert_effect(guest_eff)
        if req.apply_global:
            await asyncio.to_thread(
                engine.update_settings,
                {
                    "idle_mode": "custom_effect",
                    "custom_effect_id": saved_eff.id,
                    "custom_effect_params": dict(saved_eff.slider_values),
                },
            )
            await ws_hub.broadcast_event("state_changed", {"scope": "all"})
        return {"ok": True, "effect": saved_eff.model_dump(), "provider": res.get("provider", safe_prov)}

    # ------------------------------------------------------------------
    # Browser xLights-Replica Sequencer & AI Shader API (Admin-Only)
    # ------------------------------------------------------------------
    def _serialize_room_layout() -> Dict[str, Any]:
        cfg = engine.get_config()
        layout = engine.sequencer.get_room_layout(cfg)
        return {
            "total_leds": layout.total_leds,
            "fseq_channel_count": layout.fseq_channel_count,
            "has_calibrated_3d": layout.has_calibrated_3d,
            "xyz": [round(float(v), 4) for v in layout.xyz.reshape(-1)] if layout.total_leds > 0 else [],
            "led_meta": layout.led_meta,
            "models": engine.sequencer.describe_room_models(cfg),
        }

    @app.get("/api/sequencer/catalog")
    async def get_sequencer_catalog():
        return {
            "effects": EFFECT_CATALOG,
            "custom_effects": [e.model_dump() for e in engine.sequencer.custom_effects.list_effects(include_private=True)],
            "palettes": DEFAULT_PALETTE_PRESETS,
            "layout": _serialize_room_layout(),
            "ai": engine.security.get_ai_config(include_secret=False),
        }

    @app.get("/api/sequencer/projects")
    async def list_sequencer_projects():
        return {"projects": engine.sequencer.list_projects()}

    @app.get("/api/sequencer/projects/{project_id}")
    async def get_sequencer_project(project_id: str):
        try:
            proj = engine.sequencer.load_project(project_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        analysis = await asyncio.to_thread(engine.sequencer.set_active_project, proj)
        return {
            "project": proj.model_dump(),
            "analysis": _trim_analysis_for_ui(analysis),
            "layout": _serialize_room_layout(),
        }

    def _trim_analysis_for_ui(ana: Dict[str, Any]) -> Dict[str, Any]:
        if not ana:
            return {"has_audio": False, "waveform": [], "beats_ms": [], "downbeats_ms": [], "onsets_ms": [], "bpm": 120.0}
        return {
            "has_audio": bool(ana.get("has_audio")),
            "media_file": ana.get("media_file", ""),
            "duration_ms": ana.get("duration_ms", 0),
            "bpm": ana.get("bpm", 120.0),
            "beat_offset_ms": ana.get("beat_offset_ms", 0),
            "waveform": ana.get("waveform") or [],
            "beats_ms": ana.get("beats_ms") or [],
            "downbeats_ms": ana.get("downbeats_ms") or [],
            "onsets_ms": (ana.get("onsets_ms") or [])[:800],
        }

    @app.post("/api/sequencer/projects")
    async def save_sequencer_project(proj: SequenceProject):
        cfg = engine.get_config()
        saved = engine.sequencer.save_project(proj, cfg=cfg)
        active = engine.sequencer.get_active_project()
        if active is None or active.id == saved.id:
            await asyncio.to_thread(engine.sequencer.set_active_project, saved)
        return {"ok": True, "project": saved.model_dump()}

    @app.delete("/api/sequencer/projects/{project_id}")
    async def delete_sequencer_project(project_id: str):
        if not engine.sequencer.delete_project(project_id):
            raise HTTPException(status_code=404, detail="Project not found")
        return {"ok": True}

    @app.post("/api/sequencer/projects/{project_id}/analyze-media")
    async def analyze_sequencer_media(project_id: str, payload: Dict[str, Any]):
        media_file = str(payload.get("media_file") or "").strip()
        if not media_file:
            return {"ok": True, "analysis": _trim_analysis_for_ui({})}
        _existing_filename(media_file, engine.media_dir)
        ana = await asyncio.to_thread(engine.sequencer.analyze_project_media, media_file)
        return {"ok": True, "analysis": _trim_analysis_for_ui(ana)}

    @app.post("/api/sequencer/projects/{project_id}/stems")
    async def upload_sequencer_stems(project_id: str, file: UploadFile = File(...)):
        try:
            proj = engine.sequencer.load_project(project_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        raw = await file.read()
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Invalid JSON stem cues file: {exc}")
        if not isinstance(parsed, dict):
            raise HTTPException(status_code=400, detail="Stem cues JSON must be an object mapping stem names to event lists")
        proj.stem_cues = parsed
        saved = engine.sequencer.save_project(proj)
        return {"ok": True, "stems": list(parsed.keys()), "project": saved.model_dump()}

    @app.post("/api/sequencer/projects/{project_id}/analyze-video")
    async def analyze_sequencer_video(project_id: str, payload: Dict[str, Any]):
        media_file = str(payload.get("media_file") or "").strip()
        if not media_file:
            return {"ok": True, "video": {"has_video": False}}
        _existing_filename(media_file, engine.media_dir)
        vana = await asyncio.to_thread(engine.sequencer.analyze_project_video, media_file)
        return {
            "ok": True,
            "video": {
                "has_video": bool(vana.get("has_video", False)),
                "media_file": vana.get("media_file", ""),
                "frame_count": int(vana.get("frame_count", 0)),
                "fps": float(vana.get("fps", 20.0)),
                "duration_ms": int(vana.get("duration_ms", 0)),
            },
        }

    @app.post("/api/sequencer/projects/{project_id}/clips/{clip_id}/unwrap")
    async def unwrap_sequencer_ai_clip(project_id: str, clip_id: str):
        try:
            proj = engine.sequencer.load_project(project_id)
            unwrapped = engine.sequencer.unwrap_ai_clip(proj, clip_id)
            saved = engine.sequencer.save_project(unwrapped)
            return {"ok": True, "project": saved.model_dump()}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/sequencer/ai-shader/generate")
    async def api_generate_ai_shader(req: AiShaderGenerateRequest, request: Request):
        clip = next((c for c in req.project.clips if c.id == req.clip_id), None)
        if clip is None:
            raise HTTPException(status_code=404, detail=f"Clip '{req.clip_id}' not found in project")
        cfg = engine.get_config()
        models = engine.sequencer.describe_room_models(cfg)
        layout = engine.sequencer.get_room_layout(cfg)
        ana = (
            await asyncio.to_thread(engine.sequencer.analyze_project_media, req.project.media_file)
            if req.project.media_file
            else engine.sequencer.get_active_analysis()
        )
        vid_sampler = (
            await asyncio.to_thread(engine.sequencer.get_active_video_sampler, req.project.media_file)
            if req.project.media_file
            else None
        )
        vid_summary = (
            vid_sampler.describe_window_for_llm(clip.start_ms, clip.end_ms)
            if (vid_sampler is not None and vid_sampler.has_video)
            else {"has_video": False}
        )
        ctx = build_shader_llm_context(
            project=req.project,
            clip=clip,
            room_models=models,
            audio_analysis=ana,
            has_3d_map=layout.has_calibrated_3d,
            video_summary=vid_summary,
            preserve_tweaks=req.preserve_tweaks,
        )
        ai_cfg = engine.security.get_ai_config(include_secret=True)
        prov = (req.provider_override or ai_cfg.get("provider") or "builtin").strip().lower()
        tier = (req.model_tier or ai_cfg.get("antigravity_model_tier") or "flash").strip().lower()
        gen_mode = req.mode if req.mode in ("single_shader", "multi_effect") else "single_shader"

        if prov in ("antigravity_chat", "antigravity_relay"):
            job = engine.sequencer.ai_jobs.create_job(
                kind="sequencer_clip",
                mode=gen_mode,
                prompt=req.prompt,
                context=ctx,
                target_ref={
                    "project_id": req.project.id,
                    "clip_id": clip.id,
                    "track_id": clip.track_id,
                },
                model_tier=tier,
                dispatch_mode=prov,
                preserve_tweaks=req.preserve_tweaks,
            )
            dispatched = False
            relay_msg = "Job queued — paste trigger into Antigravity Chat"
            conv_id = ""
            if prov == "antigravity_relay":
                pi_url = f"{request.url.scheme}://{request.headers.get('host', '')}"
                dispatched, relay_msg, conv_id = await dispatch_antigravity_relay(
                    relay_url=str(ai_cfg.get("antigravity_relay_url") or ""),
                    relay_secret=str(ai_cfg.get("antigravity_relay_secret") or ""),
                    job=job,
                    pi_base_url=pi_url,
                )
                if dispatched:
                    job = engine.sequencer.ai_jobs.mark_dispatched(job["id"], relay_msg, conv_id)
            await ws_hub.broadcast_event(
                "ai_job_created",
                {"job_id": job["id"], "kind": "sequencer_clip", "clip_id": clip.id},
                admin_only=True,
            )
            return {
                "ok": True,
                "queued": True,
                "dispatched": dispatched,
                "relay_status": relay_msg,
                "conversation_id": conv_id,
                "job_id": job["id"],
                "trigger_text": job["trigger_text"],
            }

        run_cfg = {**ai_cfg, "provider": prov}
        res = await generate_ai_shader(
            req.prompt,
            ctx,
            run_cfg,
            mode=gen_mode,
            parent_track_id=clip.track_id,
            parent_palette=clip.palette,
        )
        return res

    @app.post("/api/sequencer/ai-shader/validate")
    async def api_validate_ai_shader(req: AiShaderValidateRequest):
        try:
            sliders = _normalize_sliders(req.sliders)
            _dry_run_validate_shader(req.code, sliders)
            return {"ok": True, "sliders": [s.model_dump() for s in sliders]}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    @app.post("/api/sequencer/projects/{project_id}/bake")
    async def bake_sequencer_project(project_id: str, req: BakeSequenceRequest):
        try:
            proj = engine.sequencer.load_project(project_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        cfg = engine.get_config()

        def _prog(done: int, total: int) -> None:
            ws_hub.push_event_from_thread(
                "bake_progress",
                {"project_id": project_id, "done": done, "total": total, "pct": round(done * 100.0 / max(1, total), 1)},
                admin_only=True,
            )

        info = await asyncio.to_thread(
            engine.sequencer.bake_project_to_fseq, proj, cfg, req.filename, _prog, req.target_fps
        )
        show_out = None
        if req.create_show:
            show_id = proj.linked_show_id or f"show_{proj.id}"
            existing_show = next((s for s in cfg.shows if s.id == show_id), None)
            show_obj = ShowItem(
                id=show_id,
                name=(req.show_name or proj.name or "Baked Sequence").strip(),
                fseq_file=str(info["filename"]),
                media_file=proj.media_file,
                media_type=proj.media_type,
                av_offset_ms=proj.av_offset_ms,
                progress=(existing_show.progress if existing_show else req.progress),  # type: ignore[arg-type]
                notes=proj.notes,
                private=(existing_show.private if existing_show else False),
            )
            saved_show = engine.upsert_show(show_obj)
            proj.linked_show_id = saved_show.id
            engine.sequencer.save_project(proj)
            show_out = saved_show.model_dump()
            await ws_hub.broadcast_event("state_changed", {"scope": "config"})
        return {"ok": True, "file": info, "show": show_out}

    # ------------------------------------------------------------------
    # xLights Sequence (.xsq/.zip) & Model (rgbeffects/.xmodel) Importer
    # ------------------------------------------------------------------
    xlights_uploads: Dict[str, Dict[str, Any]] = {}

    def _prune_xlights_uploads() -> None:
        now = time.time()
        expired = [k for k, v in xlights_uploads.items() if now - v.get("ts", 0.0) > 1800.0]
        for k in expired:
            xlights_uploads.pop(k, None)
        while len(xlights_uploads) > 8:
            oldest = min(xlights_uploads.keys(), key=lambda k: xlights_uploads[k].get("ts", 0.0))
            xlights_uploads.pop(oldest, None)

    @app.get("/api/sequencer/xlights/rules")
    async def api_get_xlights_rules():
        rcfg = engine.sequencer.xlights_rules.get_rules_config()
        return {
            "rules": [r.model_dump() for r in rcfg.rules],
            "updated_at": rcfg.updated_at,
            "effects": EFFECT_CATALOG,
        }

    @app.put("/api/sequencer/xlights/rules")
    async def api_save_xlights_rules(req: XlightsRulesUpdateRequest):
        saved = engine.sequencer.xlights_rules.save_rules(req.rules)
        return {"ok": True, "rules": [r.model_dump() for r in saved.rules], "updated_at": saved.updated_at}

    @app.post("/api/sequencer/xlights/rules/reset")
    async def api_reset_xlights_rules():
        saved = engine.sequencer.xlights_rules.reset_rules()
        return {"ok": True, "rules": [r.model_dump() for r in saved.rules], "updated_at": saved.updated_at}

    @app.get("/api/sequencer/xlights/models")
    async def api_get_xlights_models():
        cfg = engine.get_config()
        reg = engine.sequencer.xlights_rules.get_registry()
        return {
            "registry": reg.model_dump(),
            "targets": engine.sequencer.describe_room_models(cfg),
        }

    @app.post("/api/sequencer/xlights/models/preview")
    async def api_preview_xlights_models(file: UploadFile = File(...)):
        raw = await file.read()
        try:
            bundle = unpack_xlights_upload(file.filename or "xlights_rgbeffects.xml", raw)
            models: List[Any] = []
            groups: List[Any] = []
            if bundle["rgbeffects_bytes"]:
                m_list, g_list = parse_xlights_models_xml(bundle["rgbeffects_bytes"])
                models.extend(m_list)
                groups.extend(g_list)
            for _, xm_bytes in bundle["xmodels"]:
                m_list, g_list = parse_xlights_models_xml(xm_bytes)
                models.extend(m_list)
                groups.extend(g_list)
            if not models and not groups:
                raise ValueError("No xLights models or model groups found in the uploaded file")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

        cfg = engine.get_config()
        layout = engine.sequencer.get_room_layout(cfg)
        reg = engine.sequencer.xlights_rules.get_registry()
        prev = preview_models_import(models, groups, cfg, layout.targets, reg)
        _prune_xlights_uploads()
        upload_id = f"xlm_{uuid.uuid4().hex[:10]}"
        xlights_uploads[upload_id] = {"ts": time.time(), "kind": "models", "models": models, "groups": groups}
        return {
            "ok": True,
            "upload_id": upload_id,
            "preview": prev,
            "targets": engine.sequencer.describe_room_models(cfg),
        }

    @app.post("/api/sequencer/xlights/models/import")
    async def api_import_xlights_models(req: XlightsModelsImportRequest):
        entry = xlights_uploads.get(req.upload_id)
        if not entry or entry.get("kind") not in ("models", "sequence"):
            raise HTTPException(status_code=404, detail="Upload session expired — please select your xLights file again")
        models = entry.get("models") or []
        groups = entry.get("groups") or []
        res = apply_models_import(
            models=models,
            groups=groups,
            model_mappings=req.model_mappings,
            create_groups=req.create_groups,
            import_submodels_as_zones=req.import_submodels_as_zones,
            import_3d_positions=req.import_3d_positions,
            create_virtual_for_unmatched=req.create_virtual_for_unmatched,
            engine=engine,
            rules_store=engine.sequencer.xlights_rules,
        )
        await ws_hub.broadcast_event("state_changed", {"scope": "all"})
        res["layout"] = _serialize_room_layout()
        return res

    @app.post("/api/sequencer/xlights/sequence/preview")
    async def api_preview_xlights_sequence(
        file: UploadFile = File(...),
        models_file: Optional[UploadFile] = File(None),
    ):
        raw = await file.read()
        try:
            bundle = unpack_xlights_upload(file.filename or "sequence.xsq", raw)
            if not bundle["xsq_bytes"]:
                raise ValueError("No xLights .xsq sequence found in the uploaded file (upload .xsq, .xml, or .zip/.xsqz)")
            parsed_xsq = parse_xlights_sequence_xml(bundle["xsq_bytes"], fallback_name=bundle["xsq_name"] or (file.filename or "Imported Sequence"))
            models: List[Any] = []
            groups: List[Any] = []
            if bundle["rgbeffects_bytes"]:
                ml, gl = parse_xlights_models_xml(bundle["rgbeffects_bytes"])
                models.extend(ml)
                groups.extend(gl)
            for _, xm_bytes in bundle["xmodels"]:
                ml, gl = parse_xlights_models_xml(xm_bytes)
                models.extend(ml)
                groups.extend(gl)
            if models_file is not None:
                mraw = await models_file.read()
                if mraw:
                    ml, gl = parse_xlights_models_xml(mraw)
                    models.extend(ml)
                    groups.extend(gl)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

        cfg = engine.get_config()
        layout = engine.sequencer.get_room_layout(cfg)
        prev = preview_sequence_import(
            parsed_xsq=parsed_xsq,
            cfg=cfg,
            layout_targets=layout.targets,
            rules_store=engine.sequencer.xlights_rules,
            media_dir=engine.media_dir,
            bundled_models=models,
            bundled_groups=groups,
        )
        bundled_media_names = [bname for bname, _ in bundle["media_entries"]]
        prev["bundled_media_files"] = bundled_media_names

        avail_media = sorted(
            fn for fn in os.listdir(engine.media_dir)
            if os.path.isfile(os.path.join(engine.media_dir, fn))
        ) if os.path.isdir(engine.media_dir) else []

        _prune_xlights_uploads()
        upload_id = f"xls_{uuid.uuid4().hex[:10]}"
        xlights_uploads[upload_id] = {
            "ts": time.time(),
            "kind": "sequence",
            "parsed_xsq": parsed_xsq,
            "models": models,
            "groups": groups,
            "media_entries": bundle["media_entries"],
        }
        return {
            "ok": True,
            "upload_id": upload_id,
            "preview": prev,
            "targets": engine.sequencer.describe_room_models(cfg),
            "media_files": avail_media,
            "effects": EFFECT_CATALOG,
        }

    @app.post("/api/sequencer/xlights/sequence/import")
    async def api_import_xlights_sequence(req: XlightsSequenceImportRequest):
        entry = xlights_uploads.get(req.upload_id)
        if not entry or entry.get("kind") != "sequence":
            raise HTTPException(status_code=404, detail="Upload session expired — please select your .xsq file again")

        parsed_xsq = entry["parsed_xsq"]
        bundled_models = entry.get("models") or []
        bundled_groups = entry.get("groups") or []
        media_entries = entry.get("media_entries") or []

        # 1. Optionally import bundled media from .zip/.xsqz into data/media/
        chosen_media = (req.media_file or "").strip() or None
        if req.import_bundled_media and media_entries:
            os.makedirs(engine.media_dir, exist_ok=True)
            for bname, mbytes in media_entries:
                safe_fn = _safe_filename(bname)
                dest = os.path.join(engine.media_dir, safe_fn)
                if not os.path.exists(dest):
                    with open(dest, "wb") as f:
                        f.write(mbytes)
                if not chosen_media:
                    chosen_media = safe_fn

        # 2. Optionally import bundled rgbeffects models/groups first so groups become targets!
        models_import_res = None
        if req.import_bundled_models and (bundled_models or bundled_groups):
            models_import_res = apply_models_import(
                models=bundled_models,
                groups=bundled_groups,
                model_mappings=req.model_mappings,
                create_groups=True,
                import_submodels_as_zones=True,
                import_3d_positions=False,
                create_virtual_for_unmatched=False,
                engine=engine,
                rules_store=engine.sequencer.xlights_rules,
            )

        # 3. Optionally persist per-import effect overrides into permanent Import Rules
        if req.save_overrides_to_rules and req.effect_overrides:
            rcfg = engine.sequencer.xlights_rules.get_rules_config()
            rules_list = list(rcfg.rules)
            by_low = {r.xlights_effect.strip().lower(): i for i, r in enumerate(rules_list)}
            for xfx, tgt in req.effect_overrides.items():
                low = xfx.strip().lower()
                if not low or not tgt:
                    continue
                if low in by_low:
                    rules_list[by_low[low]] = rules_list[by_low[low]].model_copy(
                        update={"target_effect": tgt, "enabled": True}
                    )
                else:
                    rules_list.insert(
                        max(0, len(rules_list) - 1),
                        XlightsEffectRule(
                            xlights_effect=xfx.strip(),
                            target_effect=tgt,
                            notes="Saved from xLights Sequence Import",
                            builtin=False,
                        ),
                    )
            engine.sequencer.xlights_rules.save_rules(rules_list)

        cfg = engine.get_config()
        layout = engine.sequencer.get_room_layout(cfg)
        proj, stats = build_sequence_project_from_xsq(
            parsed_xsq=parsed_xsq,
            cfg=cfg,
            layout_targets=layout.targets,
            rules_store=engine.sequencer.xlights_rules,
            project_name=req.project_name,
            target_fps=req.target_fps,
            media_file=chosen_media,
            model_mappings=req.model_mappings,
            effect_overrides=req.effect_overrides,
            import_timing_tracks=req.import_timing_tracks,
        )
        saved = engine.sequencer.save_project(proj, cfg=cfg)
        analysis = await asyncio.to_thread(engine.sequencer.set_active_project, saved)
        await ws_hub.broadcast_event("state_changed", {"scope": "all"})
        return {
            "ok": True,
            "project": saved.model_dump(),
            "analysis": _trim_analysis_for_ui(analysis),
            "layout": _serialize_room_layout(),
            "stats": stats,
            "models_import": models_import_res,
        }

    # ------------------------------------------------------------------
    # Phone-Video 3D LED Photogrammetry & Spatial Mapping (Admin-Only)
    # ------------------------------------------------------------------
    active_calib: Dict[str, Optional[SpatialCalibrationSession]] = {"session": None}

    @app.get("/api/spatial/map")
    async def get_spatial_map():
        smap = engine.sequencer.get_spatial_map()
        sess = active_calib["session"]
        return {
            "spatial_map": smap.model_dump(),
            "layout": _serialize_room_layout(),
            "calibration": sess.get_status() if sess and not sess.stopped else {"active": False},
        }

    @app.post("/api/spatial/calibration/start")
    async def start_spatial_calibration(req: CalibrationStartRequest):
        cfg = engine.get_config()
        layout = engine.sequencer.get_room_layout(cfg)
        if layout.total_leds <= 0:
            raise HTTPException(status_code=400, detail="No active LED strips or Hue bulbs configured to map")
        sess = SpatialCalibrationSession(
            layout=layout,
            mode=req.mode,
            slot_ms=req.slot_ms,
            repeat=req.repeat,
            pause_between_ms=req.pause_between_ms,
            brightness=req.brightness,
            ping_led_idx=req.ping_led_idx,
            ping_duration_sec=req.ping_duration_sec,
        )
        active_calib["session"] = sess
        engine.set_calibration_driver(sess.render)
        return {"ok": True, "calibration": sess.get_status()}

    @app.post("/api/spatial/calibration/stop")
    async def stop_spatial_calibration():
        sess = active_calib["session"]
        if sess is not None:
            sess.stop()
        active_calib["session"] = None
        engine.set_calibration_driver(None)
        return {"ok": True}

    @app.post("/api/spatial/reconstruct-videos")
    async def reconstruct_spatial_from_videos(
        files: List[UploadFile] = File(...),
        slot_ms: int = Query(default=110, ge=60, le=600),
        fov_deg: float = Query(default=68.0, ge=30.0, le=120.0),
    ):
        """Accept 1 continuous walk-around video OR 2-6 multi-angle phone videos -> 3D LED Map."""
        if not files:
            raise HTTPException(status_code=400, detail="Upload at least 1 calibration video from your phone")
        cfg = engine.get_config()
        layout = engine.sequencer.get_room_layout(cfg)
        if layout.total_leds <= 0:
            raise HTTPException(status_code=400, detail="No active LEDs configured")

        # Stop any active calibration strobe before heavy video decoding
        if active_calib["session"] is not None:
            active_calib["session"].stop()
            active_calib["session"] = None
        engine.set_calibration_driver(None)

        tmp_dir = os.path.join(engine.base_dir, "data", "tmp_mapper")
        os.makedirs(tmp_dir, exist_ok=True)
        saved_paths: List[Tuple[str, str]] = []
        try:
            for idx, up in enumerate(files[:8]):
                safe = _safe_filename(up.filename or f"angle_{idx + 1}.mp4")
                dest = os.path.join(tmp_dir, f"{uuid.uuid4().hex[:8]}_{safe}")
                with open(dest, "wb") as out:
                    while chunk := await up.read(1024 * 1024):
                        out.write(chunk)
                saved_paths.append((dest, safe))

            def _run_pipeline():
                all_views = []
                n_files = len(saved_paths)
                for fi, (fpath, fname) in enumerate(saved_paths):
                    def _prog(msg: str, frac: float) -> None:
                        pct = round(((fi + frac) / max(1, n_files)) * 82.0, 1)
                        ws_hub.push_event_from_thread(
                            "mapper_progress", {"stage": msg, "pct": pct}, admin_only=True
                        )
                    views = decode_graycode_video(
                        video_path=fpath,
                        total_leds=layout.total_leds,
                        slot_ms=slot_ms,
                        fov_deg=fov_deg,
                        base_name=f"Video {fi + 1} ({fname})",
                        progress_cb=_prog,
                    )
                    all_views.extend(views)
                if not all_views:
                    raise ValueError(
                        "No calibration sync beacons detected in the uploaded video(s). "
                        "Make sure you record the full white double-flash + Gray-code pattern while holding the phone steady for ~8 seconds per angle."
                    )
                ws_hub.push_event_from_thread(
                    "mapper_progress",
                    {"stage": f"Triangulating 3D LED coordinates across {len(all_views)} camera view(s)...", "pct": 90.0},
                    admin_only=True,
                )
                smap = reconstruct_3d_from_views(all_views, layout)
                saved_map = engine.sequencer.save_spatial_map(smap)
                ws_hub.push_event_from_thread(
                    "mapper_progress",
                    {"stage": f"Done! Mapped {saved_map.mapped_leds}/{saved_map.total_leds} LEDs ({saved_map.source})", "pct": 100.0},
                    admin_only=True,
                )
                return saved_map, [
                    {"name": v.name, "detected": len(v.points_2d), "res": f"{v.width}x{v.height}"}
                    for v in all_views
                ]

            saved_map, view_stats = await asyncio.to_thread(_run_pipeline)
            await ws_hub.broadcast_event("state_changed", {"scope": "spatial"}, admin_only=True)
            return {
                "ok": True,
                "spatial_map": saved_map.model_dump(),
                "views": view_stats,
                "layout": _serialize_room_layout(),
            }
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except Exception as exc:
            logger.exception("3D video reconstruction failed")
            raise HTTPException(status_code=500, detail=f"3D reconstruction failed: {exc}")
        finally:
            for fpath, _ in saved_paths:
                try:
                    if os.path.exists(fpath):
                        os.remove(fpath)
                except OSError:
                    pass

    @app.post("/api/spatial/transform")
    async def api_transform_spatial_map(req: SpatialTransformRequest):
        cur = engine.sequencer.get_spatial_map()
        if not cur.points:
            raise HTTPException(status_code=400, detail="No spatial map saved yet")
        updated = transform_spatial_map(
            cur,
            rot_x_deg=req.rot_x_deg,
            rot_y_deg=req.rot_y_deg,
            rot_z_deg=req.rot_z_deg,
            flip_x=req.flip_x,
            flip_y=req.flip_y,
            flip_z=req.flip_z,
            recenter=req.recenter,
        )
        saved = engine.sequencer.save_spatial_map(updated)
        return {"ok": True, "spatial_map": saved.model_dump(), "layout": _serialize_room_layout()}

    @app.delete("/api/spatial/map")
    async def reset_spatial_map():
        from .models import SpatialMapConfig
        saved = engine.sequencer.save_spatial_map(SpatialMapConfig())
        return {"ok": True, "spatial_map": saved.model_dump(), "layout": _serialize_room_layout()}

    # ------------------------------------------------------------------
    # Real-Time Authenticated WebSocket Control & Telemetry Hub (/ws)
    # ------------------------------------------------------------------
    def _build_guest_status(st: Dict[str, Any]) -> Dict[str, Any]:
        out = dict(st)
        cfg = engine.get_config()
        out.pop("security", None)
        out["custom_effects_count"] = engine._count_custom_effects(cfg, exclude_private=True)
        active_sid = out.get("active_scene_id") or ""
        if active_sid:
            sc = next((s for s in cfg.scenes if s.id == active_sid), None)
            if sc is None or sc.private:
                out["active_scene_id"] = ""
        active_show = out.get("active_show")
        if isinstance(active_show, dict) and active_show.get("private"):
            out["active_show"] = None
            out["mode"] = "idle"
            out["position_sec"] = 0.0
            out["duration_sec"] = 0.0
            out["paused"] = False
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
                cid_req = str(patch.get("custom_effect_id") or "").strip()
                if cid_req:
                    ceff = engine.sequencer.custom_effects.get_effect(cid_req)
                    if ceff is not None and ceff.private:
                        raise PermissionError("This custom effect is private")
            updated = (
                engine.update_settings(patch, defer_save=True)
                if live
                else await asyncio.to_thread(engine.update_settings, patch, False)
            )
            if "node_frame_interp" in patch:
                targets = [c for c in updated.controllers if c.ip]
                if targets:
                    await asyncio.gather(
                        *(engine.controllers.push_frame_interp(c, updated.node_frame_interp) for c in targets),
                        return_exceptions=True,
                    )
            await ws_hub.broadcast_event("state_changed", {"scope": "config"}, exclude=sender if live else None)
            return _redact_config_for_guest(updated) if is_guest else updated.model_dump()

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
            if is_guest and (req.name is not None or req.private is not None or req.transition is not None or req.clear_transition):
                raise PermissionError("Guest Mode cannot rename lights, change privacy, or edit fade timing")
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
                if req.name is not None or req.private is not None or req.transition is not None or req.clear_transition:
                    raise PermissionError("Guest Mode cannot rename lights, change privacy, or edit fade timing")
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
                defer_save=req.live,
            )
            ctrl = engine.update_zone_state(**_kw) if req.live else await asyncio.to_thread(engine.update_zone_state, **_kw)
            await ws_hub.broadcast_event("state_changed", {"scope": "controllers"}, exclude=sender if req.live else None)
            return {"ok": True, "controller": _filter_controller_for_guest(ctrl) if is_guest else ctrl.model_dump()}

        if msg_type == "hue.patch":
            ch_id = int(payload.get("channel_id", 0))
            req = StripStatePatch(**{k: v for k, v in payload.items() if k != "channel_id"})
            if is_guest:
                if req.name is not None or req.private is not None or req.transition is not None or req.clear_transition:
                    raise PermissionError("Guest Mode cannot rename Hue lights, change privacy, or edit fade timing")
                h_cur = engine.get_hue_config_snapshot()
                ch_cur = next((c for c in h_cur.channels if c.channel_id == ch_id), None)
                if ch_cur is not None and ch_cur.private:
                    raise PermissionError("This light is private")
            _kw = dict(
                channel_id=ch_id,
                power=req.power,
                brightness=req.brightness,
                name=req.name,
                effect=req.effect,
                clear_effect=req.clear_effect,
                transition=req.transition,
                clear_transition=req.clear_transition,
                private=req.private,
                defer_save=req.live,
            )
            saved = engine.update_hue_channel(**_kw) if req.live else await asyncio.to_thread(engine.update_hue_channel, **_kw)
            await ws_hub.broadcast_event("state_changed", {"scope": "hue"}, exclude=sender if req.live else None)
            ch_list = [c.model_dump() for c in saved.channels if (not is_guest) or (not c.private)]
            return {"ok": True, "channels": ch_list}

        if msg_type == "kasa.patch":
            did = str(payload.get("device_id", ""))
            req = StripStatePatch(**{k: v for k, v in payload.items() if k != "device_id"})
            if is_guest:
                if req.name is not None or req.private is not None or req.transition is not None or req.clear_transition:
                    raise PermissionError("Guest Mode cannot rename Kasa devices, change privacy, or edit fade timing")
                k_cur = engine.get_kasa_config_snapshot()
                d_cur = next((d for d in k_cur.devices if d.id == did), None)
                if d_cur is not None and d_cur.private:
                    raise PermissionError("This light is private")
            _kw = dict(
                device_id=did,
                power=req.power,
                brightness=req.brightness,
                name=req.name,
                effect=req.effect,
                clear_effect=req.clear_effect,
                transition=req.transition,
                clear_transition=req.clear_transition,
                private=req.private,
                defer_save=req.live,
            )
            saved = engine.update_kasa_device(**_kw) if req.live else await asyncio.to_thread(engine.update_kasa_device, **_kw)
            await ws_hub.broadcast_event("state_changed", {"scope": "kasa"}, exclude=sender if req.live else None)
            d_list = [
                ({**d.model_dump(), "ip": ""} if is_guest else d.model_dump())
                for d in saved.devices
                if (not is_guest) or (not d.private)
            ]
            return {"ok": True, "devices": d_list}

        if msg_type == "lights.master_power":
            pwr = bool(payload.get("power", False))
            saved = await asyncio.to_thread(engine.set_master_power, pwr, is_guest)
            await ws_hub.broadcast_event("state_changed", {"scope": "all"})
            return {
                "ok": True,
                "power": pwr,
                "config": _redact_config_for_guest(saved) if is_guest else saved.model_dump(),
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
                priv_ids = engine.get_private_member_ids(engine.get_config())
                return {"ok": True, "group": _filter_group_for_guest(saved, priv_ids)}
            return {"ok": True, "group": saved.model_dump()}

        if msg_type == "scene.activate":
            sid = str(payload.get("scene_id", ""))
            cfg = engine.activate_scene(sid, guest_mode=is_guest)
            await ws_hub.broadcast_event("state_changed", {"scope": "all"})
            return {"ok": True, "config": _redact_config_for_guest(cfg) if is_guest else cfg.model_dump()}

        if msg_type == "effects.reset":
            saved = engine.reset_all_effect_overrides(guest_mode=is_guest)
            await ws_hub.broadcast_event("state_changed", {"scope": "all"})
            return {"ok": True, "config": _redact_config_for_guest(saved) if is_guest else saved.model_dump()}

        if msg_type == "audio.mic_frame":
            engine.submit_live_audio_frame(payload)
            return {"ok": True}

        if msg_type == "studio.preview":
            if is_guest:
                raise PermissionError("Effect Studio preview requires Admin login")
            active_flag = bool(payload.get("active", False))
            tgt_id = str(payload.get("target_id") or "all")
            eff_raw = payload.get("effect")
            eff_obj = CustomEffectDef.model_validate(eff_raw) if (active_flag and isinstance(eff_raw, dict)) else None
            st = engine.set_studio_preview(active=active_flag, effect_def=eff_obj, target_id=tgt_id)
            return {"ok": True, **st}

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
            await ws_hub.broadcast_event("state_changed", {"scope": "status"})
            return {"ok": True, "show": show.model_dump()}

        if msg_type == "playback.stop":
            if is_guest:
                cur = engine.get_status().get("active_show")
                if isinstance(cur, dict) and cur.get("private"):
                    raise PermissionError("Cannot stop a private show in Guest Mode")
            engine.stop_show()
            await ws_hub.broadcast_event("state_changed", {"scope": "status"})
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

        # --- Sequencer Real-Time WebSocket Commands (Admin-Only) ---
        if msg_type.startswith("seq."):
            if is_guest:
                raise PermissionError("Sequencer requires Admin access")
            if msg_type == "seq.scrub":
                t_ms = float(payload.get("t_ms", 0.0))
                live_out = payload.get("live_output")
                return await asyncio.to_thread(engine.sequencer_scrub, t_ms, live_out, True)
            if msg_type == "seq.play":
                return await asyncio.to_thread(
                    engine.sequencer_play,
                    project_id=payload.get("project_id"),
                    start_ms=payload.get("start_ms"),
                    loop=bool(payload.get("loop", False)),
                    loop_start_ms=int(payload.get("loop_start_ms") or 0),
                    loop_end_ms=int(payload.get("loop_end_ms") or 0),
                    live_output=payload.get("live_output"),
                )
            if msg_type == "seq.pause":
                return await asyncio.to_thread(
                    engine.sequencer_pause,
                    bool(payload.get("paused", True)),
                    payload.get("pos_ms"),
                )
            if msg_type == "seq.stop":
                await asyncio.to_thread(
                    engine.sequencer_stop,
                    keep_pos=bool(payload.get("keep_pos", True)),
                )
                return {"ok": True}
            if msg_type == "seq.live_output":
                val = engine.sequencer_set_live_output(bool(payload.get("enabled", True)))
                return {"ok": True, "live_output": val}
            if msg_type == "seq.patch_project":
                # Hot-update active project in memory (and optionally disk) + immediate frame render
                raw_proj = payload.get("project")
                if not isinstance(raw_proj, dict):
                    raise ValueError("Missing project payload")
                proj_obj = SequenceProject.model_validate(raw_proj)
                if bool(payload.get("persist", False)):
                    await asyncio.to_thread(engine.sequencer.save_project, proj_obj, engine.get_config())
                else:
                    # Fast in-memory hot-swap for zero-lag 60 FPS slider & clip dragging
                    with engine.sequencer._lock:
                        engine.sequencer._active_project = proj_obj
                if "t_ms" in payload:
                    await asyncio.to_thread(engine.sequencer_scrub, float(payload["t_ms"]), None, True)
                return {"ok": True}

        raise ValueError(f"Unknown WebSocket RPC method '{msg_type}'")

    @app.websocket("/ws")
    async def websocket_endpoint(ws: WebSocket):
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
