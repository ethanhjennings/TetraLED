#!/usr/bin/env python3
"""Local Windows PC Authenticated Relay for TetraLED -> Antigravity CreateConversation.

Listens on your LAN (default 0.0.0.0:8765) for HMAC-SHA256 / Bearer authenticated
Admin-only webhooks from your Raspberry Pi TetraManager, and invokes the official
documented local Antigravity `ConversationService/CreateConversation` HTTP+JSON API
(using your existing Antigravity subscription quota, selectable `flash_lite`/`flash`/`pro`).

Environment variables:
  ANTIGRAVITY_LS_ADDRESS    Host:port of local Antigravity language server (required for dispatch)
  ANTIGRAVITY_CSRF_TOKEN    CSRF token for local Antigravity language server (required for dispatch)
  ANTIGRAVITY_PROJECT_ID    Optional Antigravity project ID to attach conversations to
  TETRALED_RELAY_SECRET     Shared secret matching Settings -> Antigravity PC Relay Secret (recommended!)
  TETRALED_RELAY_HOST       Bind address (default: 0.0.0.0)
  TETRALED_RELAY_PORT       Bind port (default: 8765)
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import sys
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Tuple

VALID_TIERS = ("flash_lite", "flash", "pro")


def call_create_conversation(
    ls_address: str,
    csrf_token: str,
    title: str,
    model_tier: str,
    prompt_text: str,
    tags: list[str],
    project_id: str = "",
) -> Dict[str, Any]:
    """Call the official documented Antigravity ConversationService/CreateConversation API."""
    if not ls_address or not csrf_token:
        raise RuntimeError(
            "ANTIGRAVITY_LS_ADDRESS and ANTIGRAVITY_CSRF_TOKEN must be set in the relay environment"
        )
    tier = model_tier if model_tier in VALID_TIERS else "flash"
    payload: Dict[str, Any] = {
        "title": title[:120],
        "model": tier,
        "tags": tags or ["tetraled", "ai-effect"],
        "prompt": [{"text": prompt_text}],
    }
    if project_id:
        payload["projectId"] = project_id

    url = f"http://{ls_address}/product.v1.ConversationService/CreateConversation"
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": csrf_token,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        err_txt = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"CreateConversation HTTP {exc.code}: {err_txt}") from exc


def verify_request_auth(headers: Any, raw_body: bytes, secret: str) -> bool:
    """Verify HMAC-SHA256 signature (`X-TetraLED-Signature`) or constant-time Bearer token."""
    if not secret:
        return True
    sig_hdr = (headers.get("X-TetraLED-Signature") or "").strip()
    if sig_hdr.startswith("sha256="):
        expected = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
        if hmac.compare_digest(sig_hdr[7:], expected):
            return True
    auth_hdr = (headers.get("Authorization") or "").strip()
    if auth_hdr.lower().startswith("bearer "):
        if hmac.compare_digest(auth_hdr[7:].strip(), secret):
            return True
    return False


class RelayHandler(BaseHTTPRequestHandler):
    relay_secret: str = ""
    ls_address: str = ""
    csrf_token: str = ""
    project_id: str = ""

    def _send_json(self, code: int, obj: Dict[str, Any]) -> None:
        raw = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        if self.path == "/health":
            if not verify_request_auth(self.headers, b"", self.relay_secret):
                self._send_json(401, {"ok": False, "error": "Unauthorized"})
                return
            ready = bool(self.ls_address and self.csrf_token)
            self._send_json(
                200,
                {
                    "ok": True,
                    "status": "ready" if ready else "missing_antigravity_env",
                    "has_antigravity_env": ready,
                    "has_project_id": bool(self.project_id),
                    "time": int(time.time()),
                },
            )
            return
        self._send_json(404, {"ok": False, "error": "Not found"})

    def do_POST(self) -> None:
        if self.path != "/trigger":
            self._send_json(404, {"ok": False, "error": "Not found"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length <= 0 or length > 262144:
            self._send_json(400, {"ok": False, "error": "Invalid body size"})
            return
        raw = self.rfile.read(length)
        if not verify_request_auth(self.headers, raw, self.relay_secret):
            self._send_json(401, {"ok": False, "error": "Unauthorized relay signature"})
            return
        try:
            body = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            self._send_json(400, {"ok": False, "error": f"Invalid JSON: {exc}"})
            return

        title = str(body.get("title") or f"TetraLED AI · {body.get('job_id', 'job')}")
        model = str(body.get("model") or "flash")
        tags = body.get("tags") if isinstance(body.get("tags"), list) else ["tetraled", "ai-effect"]
        prompt_text = str(body.get("prompt_text") or "").strip()
        if not prompt_text:
            self._send_json(400, {"ok": False, "error": "Missing prompt_text"})
            return

        try:
            resp = call_create_conversation(
                ls_address=self.ls_address,
                csrf_token=self.csrf_token,
                title=title,
                model_tier=model,
                prompt_text=prompt_text,
                tags=[str(t) for t in tags],
                project_id=self.project_id,
            )
            conv_id = str((resp.get("conversation") or {}).get("id") or "")
            print(f"[Relay] Created Antigravity conversation {conv_id} ({model}) for {body.get('job_id')}")
            self._send_json(200, {"ok": True, "conversation_id": conv_id, "model": model})
        except Exception as exc:
            print(f"[Relay] ERROR: {exc}", file=sys.stderr)
            self._send_json(502, {"ok": False, "error": str(exc)})

    def log_message(self, fmt: str, *args: Any) -> None:
        print(f"[Relay] {self.address_string()} - {fmt % args}")


def main() -> int:
    host = os.environ.get("TETRALED_RELAY_HOST", "0.0.0.0").strip() or "0.0.0.0"
    port = int(os.environ.get("TETRALED_RELAY_PORT", "8765") or "8765")
    RelayHandler.relay_secret = os.environ.get("TETRALED_RELAY_SECRET", "").strip()
    RelayHandler.ls_address = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    RelayHandler.csrf_token = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    RelayHandler.project_id = os.environ.get("ANTIGRAVITY_PROJECT_ID", "").strip()

    if not RelayHandler.relay_secret:
        print("[Relay] WARNING: TETRALED_RELAY_SECRET is empty! Set a shared secret before exposing on LAN.")
    if not (RelayHandler.ls_address and RelayHandler.csrf_token):
        print("[Relay] NOTE: ANTIGRAVITY_LS_ADDRESS / ANTIGRAVITY_CSRF_TOKEN not set yet; /health will report missing_antigravity_env.")

    srv = ThreadingHTTPServer((host, port), RelayHandler)
    print(f"[Relay] Listening on http://{host}:{port} -> Antigravity CreateConversation")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n[Relay] Shutting down.")
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
