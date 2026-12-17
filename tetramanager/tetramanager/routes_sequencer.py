"""Browser xLights-Replica Sequencer, xLights Importer & 3D Spatial Mapping API routes."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from typing import Any, Callable, Dict, List, Optional, Tuple

from fastapi import APIRouter, File, HTTPException, Query, Request, UploadFile
from pydantic import BaseModel

from .ai_jobs import dispatch_antigravity_relay
from .ai_shader_gen import (
    _dry_run_validate_shader,
    _normalize_sliders,
    build_shader_llm_context,
    generate_ai_shader,
)
from .engine import ShowEngine
from .models import (
    SequenceProject,
    ShowItem,
    SpatialMapConfig,
    XlightsEffectRule,
)
from .sequencer_effects import DEFAULT_PALETTE_PRESETS, EFFECT_CATALOG
from .sequencer_engine import ProjectRevisionConflictError
from .spatial_mapper import (
    SpatialCalibrationSession,
    decode_graycode_video,
    reconstruct_3d_from_views,
    transform_spatial_map,
)
from .ws_hub import WebSocketHub
from .xlights_importer import (
    apply_models_import,
    build_sequence_project_from_xsq,
    parse_xlights_models_xml,
    parse_xlights_sequence_xml,
    preview_models_import,
    preview_sequence_import,
    unpack_xlights_upload,
)

logger = logging.getLogger(__name__)


class AiShaderGenerateRequest(BaseModel):
    project: SequenceProject
    clip_id: str
    prompt: str
    mode: str = "single_shader"  # "single_shader" | "multi_effect"
    provider_override: Optional[str] = None
    model_tier: Optional[str] = None
    preserve_tweaks: bool = True



class AiShaderValidateRequest(BaseModel):
    code: str
    sliders: List[Dict[str, Any]] = []


class BakeSequenceRequest(BaseModel):
    filename: Optional[str] = None
    create_show: bool = True
    show_name: Optional[str] = None
    progress: str = "in_progress"
    target_fps: Optional[int] = None
    overwrite: bool = False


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



def create_sequencer_router(
    engine: ShowEngine,
    ws_hub: WebSocketHub,
    _safe_filename: Callable[[str], str],
    _existing_filename: Callable[[str, str], str],
) -> APIRouter:
    router = APIRouter()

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

    @router.get("/api/sequencer/catalog")
    async def get_sequencer_catalog():
        return {
            "effects": EFFECT_CATALOG,
            "custom_effects": [e.model_dump() for e in engine.sequencer.custom_effects.list_effects(include_private=True)],
            "palettes": DEFAULT_PALETTE_PRESETS,
            "layout": _serialize_room_layout(),
            "ai": engine.security.get_ai_config(include_secret=False),
        }

    @router.get("/api/sequencer/projects")
    async def list_sequencer_projects():
        return {"projects": engine.sequencer.list_projects()}

    @router.get("/api/sequencer/projects/{project_id}")
    async def get_sequencer_project(project_id: str):
        try:
            proj = engine.sequencer.load_project(project_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        with engine._state_lock:
            in_other_seq = (
                engine._mode == "sequencer"
                and bool(engine._seq_session_project_id)
                and engine._seq_session_project_id != proj.id
            )
        if in_other_seq:
            analysis = await asyncio.to_thread(engine.sequencer.get_project_analysis, proj)
        else:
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

    @router.post("/api/sequencer/projects")
    async def save_sequencer_project(
        proj: SequenceProject,
        request: Request,
        expected_revision: Optional[int] = Query(default=None),
        force: bool = Query(default=False),
    ):
        if expected_revision is None:
            hdr_rev = request.headers.get("X-Project-Revision")
            if hdr_rev is not None and hdr_rev.strip().isdigit():
                expected_revision = int(hdr_rev.strip())
        cfg = engine.get_config()
        try:
            saved = engine.sequencer.save_project(
                proj, cfg=cfg, expected_revision=expected_revision, force=force
            )
        except ProjectRevisionConflictError as exc:
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "revision_conflict",
                    "expected_revision": exc.expected_revision,
                    "current_revision": exc.current_revision,
                },
            )
        active_id = engine.sequencer.get_active_project_id()
        if not active_id or active_id == saved.id:
            await asyncio.to_thread(engine.sequencer.set_active_project, saved)
        return {"ok": True, "project": saved.model_dump()}

    @router.delete("/api/sequencer/projects/{project_id}")
    async def delete_sequencer_project(project_id: str):
        if not engine.sequencer.delete_project(project_id):
            raise HTTPException(status_code=404, detail="Project not found")
        return {"ok": True}

    @router.post("/api/sequencer/projects/{project_id}/analyze-media")
    async def analyze_sequencer_media(project_id: str, payload: Dict[str, Any]):
        media_file = str(payload.get("media_file") or "").strip()
        if not media_file:
            return {"ok": True, "analysis": _trim_analysis_for_ui({})}
        _existing_filename(media_file, engine.media_dir)
        ana = await asyncio.to_thread(engine.sequencer.analyze_project_media, media_file)
        return {"ok": True, "analysis": _trim_analysis_for_ui(ana)}

    @router.post("/api/sequencer/projects/{project_id}/stems")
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
        try:
            saved = engine.sequencer.set_project_stem_cues(project_id, parsed)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        return {"ok": True, "stems": list(parsed.keys()), "project": saved.model_dump()}

    @router.post("/api/sequencer/projects/{project_id}/analyze-video")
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

    @router.post("/api/sequencer/projects/{project_id}/clips/{clip_id}/unwrap")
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

    @router.post("/api/sequencer/ai-shader/generate")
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

    @router.post("/api/sequencer/ai-shader/validate")
    async def api_validate_ai_shader(req: AiShaderValidateRequest):
        try:
            sliders = _normalize_sliders(req.sliders)
            _dry_run_validate_shader(req.code, sliders)
            return {"ok": True, "sliders": [s.model_dump() for s in sliders]}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    @router.post("/api/sequencer/projects/{project_id}/bake")
    async def bake_sequencer_project(project_id: str, req: BakeSequenceRequest):
        try:
            proj = engine.sequencer.load_project(project_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        source_rev = int(proj.revision)
        cfg = engine.get_config()

        def _prog(done: int, total: int) -> None:
            ws_hub.push_event_from_thread(
                "bake_progress",
                {"project_id": project_id, "done": done, "total": total, "pct": round(done * 100.0 / max(1, total), 1)},
                admin_only=True,
            )

        bake_token = uuid.uuid4().hex[:12]
        try:
            reserved_name = engine.sequencer.reserve_bake_filename(
                proj, cfg, req.filename, overwrite=bool(req.overwrite), token=bake_token
            )
        except FileExistsError as exc:
            raise HTTPException(status_code=409, detail=str(exc))

        try:
            info = await asyncio.to_thread(
                engine.sequencer.bake_project_to_fseq,
                proj,
                cfg,
                reserved_name,
                _prog,
                req.target_fps,
                reservation_token=bake_token,
            )
            show_out = None
            updated_rev = None
            pre_link_rev = source_rev
            concurrent_edit = False
            if req.create_show:
                # Refresh latest cfg & project after long bake so concurrent edits are NEVER overwritten!
                latest_cfg = engine.get_config()
                latest_proj = None
                try:
                    latest_proj = engine.sequencer.load_project(project_id)
                except KeyError:
                    latest_proj = proj
                if latest_proj is not None:
                    pre_link_rev = int(latest_proj.revision)
                    concurrent_edit = pre_link_rev != source_rev
                ref_proj = latest_proj if latest_proj is not None else proj
                show_id = ref_proj.linked_show_id or f"show_{proj.id}"
                existing_show = next((s for s in latest_cfg.shows if s.id == show_id), None)
                show_obj = ShowItem(
                    id=show_id,
                    name=(req.show_name or ref_proj.name or "Baked Sequence").strip(),
                    fseq_file=str(info["filename"]),
                    media_file=ref_proj.media_file,
                    media_type=ref_proj.media_type,
                    av_offset_ms=ref_proj.av_offset_ms,
                    progress=(existing_show.progress if existing_show else req.progress),  # type: ignore[arg-type]
                    notes=ref_proj.notes,
                    private=(existing_show.private if existing_show else False),
                )
                saved_show = engine.upsert_show(show_obj)
                linked_proj = engine.sequencer.set_project_linked_show(project_id, saved_show.id)
                updated_rev = linked_proj.revision if linked_proj is not None else None
                show_out = saved_show.model_dump()
                await ws_hub.broadcast_event("state_changed", {"scope": "config"})
            else:
                try:
                    latest_now = engine.sequencer.load_project(project_id)
                    pre_link_rev = int(latest_now.revision)
                    concurrent_edit = pre_link_rev != source_rev
                    updated_rev = pre_link_rev
                except KeyError:
                    pass
        finally:
            engine.sequencer.release_bake_filename(reserved_name, proj.id, token=bake_token)
        return {
            "ok": True,
            "file": info,
            "show": show_out,
            "source_revision": source_rev,
            "pre_link_revision": pre_link_rev,
            "project_revision": updated_rev,
            "concurrent_edit_detected": concurrent_edit,
        }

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

    @router.get("/api/sequencer/xlights/rules")
    async def api_get_xlights_rules():
        rcfg = engine.sequencer.xlights_rules.get_rules_config()
        return {
            "rules": [r.model_dump() for r in rcfg.rules],
            "updated_at": rcfg.updated_at,
            "effects": EFFECT_CATALOG,
        }

    @router.put("/api/sequencer/xlights/rules")
    async def api_save_xlights_rules(req: XlightsRulesUpdateRequest):
        saved = engine.sequencer.xlights_rules.save_rules(req.rules)
        return {"ok": True, "rules": [r.model_dump() for r in saved.rules], "updated_at": saved.updated_at}

    @router.post("/api/sequencer/xlights/rules/reset")
    async def api_reset_xlights_rules():
        saved = engine.sequencer.xlights_rules.reset_rules()
        return {"ok": True, "rules": [r.model_dump() for r in saved.rules], "updated_at": saved.updated_at}

    @router.get("/api/sequencer/xlights/models")
    async def api_get_xlights_models():
        cfg = engine.get_config()
        reg = engine.sequencer.xlights_rules.get_registry()
        return {
            "registry": reg.model_dump(),
            "targets": engine.sequencer.describe_room_models(cfg),
        }

    @router.post("/api/sequencer/xlights/models/preview")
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

    @router.post("/api/sequencer/xlights/models/import")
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

    @router.post("/api/sequencer/xlights/sequence/preview")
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

    @router.post("/api/sequencer/xlights/sequence/import")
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

    @router.get("/api/spatial/map")
    async def get_spatial_map():
        smap = engine.sequencer.get_spatial_map()
        sess = active_calib["session"]
        return {
            "spatial_map": smap.model_dump(),
            "layout": _serialize_room_layout(),
            "calibration": sess.get_status() if sess and not sess.stopped else {"active": False},
        }

    @router.post("/api/spatial/calibration/start")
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

    @router.post("/api/spatial/calibration/stop")
    async def stop_spatial_calibration():
        sess = active_calib["session"]
        if sess is not None:
            sess.stop()
        active_calib["session"] = None
        engine.set_calibration_driver(None)
        return {"ok": True}

    @router.post("/api/spatial/reconstruct-videos")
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

    @router.post("/api/spatial/transform")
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

    @router.delete("/api/spatial/map")
    async def reset_spatial_map():
        from .models import SpatialMapConfig
        saved = engine.sequencer.save_spatial_map(SpatialMapConfig())
        return {"ok": True, "spatial_map": saved.model_dump(), "layout": _serialize_room_layout()}

    return router
