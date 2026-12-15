"""Custom Domain & Trusted HTTPS (Let's Encrypt DNS-01 + SNI) API routes."""

from __future__ import annotations

import asyncio
from typing import Any, Dict, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from .acme_tls import (
    VALID_DNS_PROVIDERS,
    build_dns_provider,
    check_domain_dns,
    detect_lan_ip,
    normalize_domain,
    split_domain_host_and_apex,
)
from .engine import ShowEngine
from .ws_hub import WebSocketHub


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



def create_domain_router(engine: ShowEngine, ws_hub: WebSocketHub) -> APIRouter:
    router = APIRouter()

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

    @router.get("/api/domain/status")
    async def get_domain_status():
        return _build_domain_status()

    @router.post("/api/domain/config")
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

    @router.post("/api/domain/check-dns")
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

    @router.post("/api/domain/set-a-record")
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

    @router.post("/api/domain/acme/start-manual")
    async def api_domain_acme_start_manual():
        try:
            order = await asyncio.to_thread(engine.tls_router.start_manual_issue)
            return {"ok": True, "order": order, **_build_domain_status()}
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @router.post("/api/domain/acme/complete-manual")
    async def api_domain_acme_complete_manual():
        try:
            meta = await asyncio.to_thread(engine.tls_router.complete_manual_issue)
            return {"ok": True, "cert": meta, **_build_domain_status()}
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @router.post("/api/domain/acme/issue")
    async def api_domain_acme_issue_auto():
        try:
            meta = await asyncio.to_thread(engine.tls_router.issue_automated)
            return {"ok": True, "cert": meta, **_build_domain_status()}
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @router.post("/api/domain/cert/upload")
    async def api_domain_cert_upload(req: DomainCertUploadRequest):
        try:
            meta = engine.tls_router.install_custom_certificate(
                req.cert_pem.encode("utf-8"),
                req.key_pem.encode("utf-8"),
            )
            return {"ok": True, "cert": meta, **_build_domain_status()}
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Invalid certificate/key pair: {exc}")

    @router.delete("/api/domain/cert")
    async def api_domain_cert_delete():
        engine.tls_router.remove_custom_certificate()
        return {"ok": True, **_build_domain_status()}

    return router
