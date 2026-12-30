"""Local Pi Ollama, Antigravity Chat Job Queue, Effect Studio & Guest Sandboxed AI routes."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any, Dict, List, Optional

import httpx
from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel

from ...models import CustomEffectDef, EffectLayerDef, ShaderParamSpec
from ...shader_engine import DEFAULT_PALETTE_PRESETS, EFFECT_CATALOG, get_builtin_shader_template
from .ai_jobs import (
    TERMINAL_AI_JOB_STATUSES,
    AiJobConflictError,
    GuestAiRateLimiter,
    dispatch_antigravity_relay,
)
from .ai_shader_gen import (
    _dry_run_validate_shader,
    _normalize_sliders,
    generate_ai_shader,
    validate_and_normalize_ai_result,
)
from .ollama_manager import validate_ollama_model_name

if TYPE_CHECKING:
    from .plugin import EffectStudioPlugin

logger = logging.getLogger(__name__)


class StudioPreviewRequest(BaseModel):
    active: bool = True
    effect: Optional[CustomEffectDef] = None
    target_id: str = "all"


class StudioShaderValidateRequest(BaseModel):
    code: str
    sliders: List[Dict[str, Any]] = []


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


def create_effect_studio_router(plugin: "EffectStudioPlugin", ws_hub: Any) -> APIRouter:
    engine = plugin.engine
    router = APIRouter()
    guest_ai_limiter = GuestAiRateLimiter()

    # ------------------------------------------------------------------
    # AI Provider & Local Models Configuration
    # ------------------------------------------------------------------
    @router.get("/api/ai/config")
    async def get_ai_config():
        return {"ok": True, "ai": engine.security.get_ai_config(include_secret=False)}

    @router.post("/api/ai/config")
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
    # Local Pi Ollama Manager
    # ------------------------------------------------------------------
    @router.get("/api/ai/ollama/status")
    async def api_ollama_status():
        ai_cfg = engine.security.get_ai_config(include_secret=False)
        st = await plugin.ollama.get_status(ai_cfg.get("ollama_url") or "http://127.0.0.1:11434")
        return {"ok": True, **st}

    @router.post("/api/ai/ollama/pull")
    async def api_ollama_pull(req: OllamaPullRequest):
        ai_cfg = engine.security.get_ai_config(include_secret=False)
        url = ai_cfg.get("ollama_url") or "http://127.0.0.1:11434"
        try:
            clean_model = validate_ollama_model_name(req.model)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

        def _emit(ev: Dict[str, Any]) -> None:
            ws_hub.push_event_from_thread("ollama_pull_progress", ev, admin_only=True)

        async def _bg_pull() -> None:
            try:
                await plugin.ollama.pull_model(clean_model, base_url=url, progress_cb=_emit)
            except Exception as exc:
                logger.warning("Background Ollama pull failed: %s", exc)

        if plugin.ollama.get_pull_state().get("active"):
            raise HTTPException(status_code=409, detail="Another Ollama model download is already in progress")
        asyncio.create_task(_bg_pull())
        return {"ok": True, "started": True, "model": clean_model}

    @router.delete("/api/ai/ollama/models/{model_name:path}")
    async def api_ollama_delete(model_name: str):
        ai_cfg = engine.security.get_ai_config(include_secret=False)
        url = ai_cfg.get("ollama_url") or "http://127.0.0.1:11434"
        try:
            await plugin.ollama.delete_model(model_name, base_url=url)
            return {"ok": True}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Failed deleting Ollama model: {exc}")

    # ------------------------------------------------------------------
    # Admin-Only Antigravity Chat Job Queue & PC CreateConversation Relay
    # ------------------------------------------------------------------
    @router.get("/api/ai/jobs")
    async def api_list_ai_jobs(
        status: Optional[str] = Query(default=None),
        limit: int = Query(default=30, ge=1, le=100),
    ):
        return {"ok": True, "jobs": plugin.ai_jobs.list_jobs(status=status, limit=limit)}

    @router.get("/api/ai/jobs/{job_id}")
    async def api_get_ai_job(job_id: str):
        try:
            job = plugin.ai_jobs.get_job(job_id)
            return {"ok": True, "job": job}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    @router.post("/api/ai/jobs/{job_id}/complete")
    async def api_complete_ai_job(job_id: str, req: AiJobCompleteRequest):
        try:
            job = plugin.ai_jobs.get_job(job_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

        cur_status = str(job.get("status") or "")
        if cur_status in TERMINAL_AI_JOB_STATUSES:
            raise HTTPException(status_code=409, detail=f"AI job '{job_id}' is already {cur_status}")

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

        try:
            completed = plugin.ai_jobs.complete_job(job_id, validated, provider=req.provider or "antigravity_chat")
        except AiJobConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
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

    @router.post("/api/ai/jobs/{job_id}/fail")
    async def api_fail_ai_job(job_id: str, req: AiJobFailRequest):
        try:
            job = plugin.ai_jobs.fail_job(job_id, req.error)
            await ws_hub.broadcast_event("ai_job_failed", {"job_id": job["id"], "error": req.error}, admin_only=True)
            return {"ok": True, "job": job}
        except AiJobConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        except (ValueError, KeyError) as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    @router.post("/api/ai/jobs/{job_id}/cancel")
    async def api_cancel_ai_job(job_id: str):
        try:
            job = plugin.ai_jobs.cancel_job(job_id)
            return {"ok": True, "job": job}
        except AiJobConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        except (ValueError, KeyError) as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    @router.post("/api/ai/relay/test")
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
    # Effect Studio Catalog, Shader Validator & Unified Custom Effects
    # ------------------------------------------------------------------
    @router.get("/api/effects/studio/catalog")
    async def api_studio_catalog():
        cfg = engine.get_config()
        return {
            "ok": True,
            "effects": EFFECT_CATALOG,
            "custom_effects": [e.model_dump() for e in plugin.store.list_effects(include_private=True)],
            "palettes": DEFAULT_PALETTE_PRESETS,
            "layout": engine.room_layout.serialize_room_layout(cfg),
            "ai": engine.security.get_ai_config(include_secret=False),
        }

    @router.post("/api/effects/studio/validate-shader")
    async def api_studio_validate_shader(req: StudioShaderValidateRequest):
        sliders = _normalize_sliders(req.sliders)
        try:
            _dry_run_validate_shader(req.code, sliders)
            return {"ok": True, "valid": True}
        except Exception as exc:
            return {"ok": False, "valid": False, "error": str(exc)}

    @router.get("/api/effects/custom")
    async def api_list_custom_effects(request: Request):
        is_guest = getattr(request.state, "auth_role", "admin") == "guest"
        effs = plugin.store.list_effects(include_private=not is_guest)
        return {"ok": True, "effects": [e.model_dump() for e in effs]}

    @router.post("/api/effects/custom")
    async def api_save_custom_effect(eff: CustomEffectDef):
        for lay in eff.layers:
            if lay.source_kind == "shader" and lay.shader_code.strip():
                try:
                    _dry_run_validate_shader(lay.shader_code, eff.sliders)
                except Exception as exc:
                    raise HTTPException(status_code=400, detail=f"Layer '{lay.name}' shader error: {exc}")
        saved = plugin.store.upsert_effect(eff)
        await ws_hub.broadcast_event("state_changed", {"scope": "custom_effects"})
        return {"ok": True, "effect": saved.model_dump()}

    @router.delete("/api/effects/custom/{effect_id}")
    async def api_delete_custom_effect(effect_id: str):
        if not plugin.store.delete_effect(effect_id):
            raise HTTPException(status_code=404, detail="Custom effect not found")
        await ws_hub.broadcast_event("state_changed", {"scope": "custom_effects"})
        return {"ok": True}

    @router.post("/api/effects/custom/preview")
    async def api_studio_preview(req: StudioPreviewRequest):
        if req.active and req.effect is not None:
            for lay in req.effect.layers:
                if lay.source_kind == "shader" and lay.shader_code.strip():
                    try:
                        _dry_run_validate_shader(lay.shader_code, req.effect.sliders)
                    except Exception as exc:
                        raise HTTPException(status_code=400, detail=f"Shader preview error: {exc}")
        st = plugin.set_studio_preview(active=req.active, effect_def=req.effect, target_id=req.target_id)
        return {"ok": True, **st}

    @router.get("/api/effects/shader-template/{effect_type}")
    async def api_get_shader_template(effect_type: str):
        return {"ok": True, **get_builtin_shader_template(effect_type)}

    @router.post("/api/effects/studio/ai-generate")
    async def api_studio_ai_generate(req: StudioAiGenerateRequest, request: Request):
        prompt_txt = (req.prompt or "").strip()
        if not prompt_txt:
            raise HTTPException(status_code=400, detail="Prompt is required")
        ai_cfg = engine.security.get_ai_config(include_secret=True)
        prov = (req.provider_override or ai_cfg.get("provider") or "builtin").strip().lower()
        tier = (req.model_tier or ai_cfg.get("antigravity_model_tier") or "flash").strip().lower()
        cfg = engine.get_config()
        models = engine.room_layout.describe_room_models(cfg)
        layout = engine.room_layout.get_room_layout(cfg)
        ctx = {
            "song": {
                "project_name": "Effect Studio Live",
                "bpm": cfg.home_bpm,
                "fps": 60,
                "has_audio_analysis": False,
                "has_video_analysis": False,
            },
            "has_calibrated_3d_map": layout.has_calibrated_3d,
            "room_models": models[:24],
            "active_palette_hex": req.active_palette_hex or ["#00f5ff", "#6e56ff", "#ff0088"],
            "effect_id": req.effect_id,
        }
        if prov in ("antigravity_chat", "antigravity_relay"):
            job = plugin.ai_jobs.create_job(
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
                    job = plugin.ai_jobs.mark_dispatched(job["id"], relay_msg, conv_id)
            await ws_hub.broadcast_event(
                "ai_job_created",
                {"job_id": job["id"], "kind": "studio_effect"},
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
        res = await generate_ai_shader(prompt_txt, ctx, run_cfg, mode="studio_effect")
        return res

    # ------------------------------------------------------------------
    # Sandboxed Guest Mode AI Effect Generation
    # ------------------------------------------------------------------
    @router.get("/api/guest/ai/status")
    async def api_guest_ai_status():
        return {"ok": True, "guest_ai": engine.security.get_guest_ai_public_config()}

    @router.post("/api/guest/ai/generate")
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
        safe_prov = str(g_cfg.get("provider") or "ollama_local")
        if safe_prov not in ("ollama_local", "gemini_flash_lite", "builtin"):
            safe_prov = "ollama_local"

        cfg = engine.get_config()
        ctx = {
            "song": {
                "project_name": "Guest Room Vibe",
                "bpm": cfg.home_bpm,
                "fps": 60,
                "has_audio_analysis": False,
                "has_video_analysis": False,
            },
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
        saved_eff = plugin.store.upsert_effect(guest_eff)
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

    return router
