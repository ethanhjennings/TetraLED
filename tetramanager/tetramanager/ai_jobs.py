"""Admin-Only Pending AI Job Queue, Local PC Antigravity Relay Dispatcher & Guest Rate Limiter.

Security & Cost Split:
- Admin (logged in):
  * Mode 1 (`antigravity_chat`): Enqueues full-context job in `data/ai_jobs/` for workspace skill fulfillment
    inside an existing Antigravity chat (1-click auto-copy trigger -> live WebSocket apply).
  * Mode 2 (`antigravity_relay`): Enqueues job AND dispatches HMAC-SHA256 authenticated webhook to Ethan's
    local Windows PC relay (`tools/antigravity_relay.py`), which calls the official Antigravity
    `ConversationService/CreateConversation` API using Ethan's subscription quota (`flash_lite`/`flash`/`pro`).
- Guest Mode:
  * NEVER allowed access to `AiJobQueue` or `antigravity_relay` (enforced via HTTP/WS 403).
  * Sandboxed `GuestAiRateLimiter` bounds guest requests strictly to Local Pi Ollama ($0) or Gemini Flash-Lite.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import math
import os
import re
import threading
import time
import uuid
from collections import deque
from typing import Any, Deque, Dict, List, Optional, Tuple

import httpx

logger = logging.getLogger(__name__)

VALID_ANTIGRAVITY_TIERS = ("flash_lite", "flash", "pro")
TERMINAL_AI_JOB_STATUSES = frozenset({"completed", "failed", "cancelled"})
_JOB_ID_RE = re.compile(r"^job_[a-f0-9]{8,16}$")


class AiJobConflictError(RuntimeError):
    """Raised when attempting to transition an AI job out of a conflicting terminal state."""


def sanitize_job_id(job_id: str) -> str:
    clean = (job_id or "").strip()
    if not _JOB_ID_RE.match(clean):
        raise ValueError("Invalid AI job ID")
    return clean


class AiJobQueue:
    """Thread-safe disk-backed Admin-only queue for Antigravity Chat & Relay AI Effect jobs."""

    MAX_JOBS_RETAINED = 80

    def __init__(self, base_dir: str) -> None:
        self.jobs_dir = os.path.join(base_dir, "data", "ai_jobs")
        os.makedirs(self.jobs_dir, exist_ok=True)
        self._lock = threading.RLock()

    def _job_path(self, job_id: str) -> str:
        clean = sanitize_job_id(job_id)
        return os.path.join(self.jobs_dir, f"{clean}.json")

    def _write_locked(self, job: Dict[str, Any]) -> None:
        path = self._job_path(job["id"])
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(job, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)

    def _prune_old_locked(self) -> None:
        files = [f for f in os.listdir(self.jobs_dir) if f.endswith(".json")]
        if len(files) <= self.MAX_JOBS_RETAINED:
            return
        fulls = sorted(
            (os.path.join(self.jobs_dir, f) for f in files),
            key=lambda p: os.path.getmtime(p),
        )
        for p in fulls[: len(fulls) - self.MAX_JOBS_RETAINED]:
            try:
                os.remove(p)
            except Exception:
                pass

    def create_job(
        self,
        kind: str,
        prompt: str,
        context: Dict[str, Any],
        target_ref: Dict[str, Any],
        mode: str = "single_shader",
        model_tier: str = "flash",
        dispatch_mode: str = "antigravity_chat",
        preserve_tweaks: bool = True,
    ) -> Dict[str, Any]:
        now = time.time()
        jid = f"job_{uuid.uuid4().hex[:10]}"
        tier = model_tier if model_tier in VALID_ANTIGRAVITY_TIERS else "flash"
        job: Dict[str, Any] = {
            "id": jid,
            "kind": str(kind or "sequencer_clip"),  # "sequencer_clip" | "studio_effect"
            "mode": str(mode or "single_shader"),   # "single_shader" | "multi_effect" | "studio_effect"
            "dispatch_mode": str(dispatch_mode or "antigravity_chat"),
            "model_tier": tier,
            "preserve_tweaks": bool(preserve_tweaks),
            "status": "pending",                    # "pending" | "dispatched" | "completed" | "failed" | "cancelled"
            "prompt": str(prompt or "").strip(),
            "target_ref": dict(target_ref or {}),
            "context": dict(context or {}),
            "trigger_text": f"Fulfill TetraLED AI job {jid}",
            "relay_status": "",
            "conversation_id": "",
            "result": None,
            "error": "",
            "created_at": now,
            "updated_at": now,
        }
        with self._lock:
            self._write_locked(job)
            self._prune_old_locked()
        return job

    def get_job(self, job_id: str) -> Dict[str, Any]:
        path = self._job_path(job_id)
        with self._lock:
            if not os.path.isfile(path):
                raise KeyError(f"AI job '{job_id}' not found")
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)

    def list_jobs(self, status: Optional[str] = None, limit: int = 30) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        with self._lock:
            for fn in os.listdir(self.jobs_dir):
                if not fn.endswith(".json"):
                    continue
                try:
                    with open(os.path.join(self.jobs_dir, fn), "r", encoding="utf-8") as f:
                        d = json.load(f)
                    if status and d.get("status") != status:
                        continue
                    # Return lightweight summary in list view
                    out.append(
                        {
                            "id": d.get("id"),
                            "kind": d.get("kind"),
                            "mode": d.get("mode"),
                            "dispatch_mode": d.get("dispatch_mode"),
                            "model_tier": d.get("model_tier"),
                            "status": d.get("status"),
                            "prompt": d.get("prompt", "")[:240],
                            "target_ref": d.get("target_ref") or {},
                            "trigger_text": d.get("trigger_text", ""),
                            "relay_status": d.get("relay_status", ""),
                            "conversation_id": d.get("conversation_id", ""),
                            "error": d.get("error", ""),
                            "created_at": d.get("created_at", 0.0),
                            "updated_at": d.get("updated_at", 0.0),
                        }
                    )
                except Exception:
                    continue
        out.sort(key=lambda x: x.get("created_at", 0.0), reverse=True)
        return out[: max(1, min(100, int(limit)))]

    def mark_dispatched(self, job_id: str, relay_status: str, conversation_id: str = "") -> Dict[str, Any]:
        with self._lock:
            job = self.get_job(job_id)
            if job.get("status") in TERMINAL_AI_JOB_STATUSES:
                return job
            if job.get("status") == "pending":
                job["status"] = "dispatched"
            job["relay_status"] = relay_status
            if conversation_id:
                job["conversation_id"] = conversation_id
            job["updated_at"] = time.time()
            self._write_locked(job)
            return job

    def complete_job(self, job_id: str, result: Dict[str, Any], provider: str = "antigravity_chat") -> Dict[str, Any]:
        with self._lock:
            job = self.get_job(job_id)
            cur = str(job.get("status") or "")
            if cur in TERMINAL_AI_JOB_STATUSES:
                raise AiJobConflictError(f"AI job '{job_id}' is already {cur}")
            job["status"] = "completed"
            res = dict(result or {})
            res.setdefault("provider", provider)
            job["result"] = res
            job["error"] = ""
            job["updated_at"] = time.time()
            self._write_locked(job)
            return job

    def fail_job(self, job_id: str, error: str) -> Dict[str, Any]:
        with self._lock:
            job = self.get_job(job_id)
            cur = str(job.get("status") or "")
            if cur in TERMINAL_AI_JOB_STATUSES:
                raise AiJobConflictError(f"AI job '{job_id}' is already {cur}")
            job["status"] = "failed"
            job["error"] = str(error or "Unknown error")
            job["updated_at"] = time.time()
            self._write_locked(job)
            return job

    def cancel_job(self, job_id: str) -> Dict[str, Any]:
        with self._lock:
            job = self.get_job(job_id)
            cur = str(job.get("status") or "")
            if cur == "cancelled":
                return job
            if cur in TERMINAL_AI_JOB_STATUSES:
                raise AiJobConflictError(f"AI job '{job_id}' is already {cur}")
            job["status"] = "cancelled"
            job["updated_at"] = time.time()
            self._write_locked(job)
            return job


async def dispatch_antigravity_relay(
    relay_url: str,
    relay_secret: str,
    job: Dict[str, Any],
    pi_base_url: str = "",
) -> Tuple[bool, str, str]:
    """Send an HMAC-SHA256 authenticated webhook to Ethan's local Windows PC Antigravity Relay.

    Returns: (dispatched_ok, status_message, conversation_id)
    """
    base = (relay_url or "").strip().rstrip("/")
    if not base:
        return (False, "Relay URL not configured — paste trigger into Antigravity chat", "")
    if not base.startswith(("http://", "https://")):
        return (False, "Invalid relay URL scheme", "")

    jid = str(job.get("id") or "")
    tier = str(job.get("model_tier") or "flash")
    prompt_preview = str(job.get("prompt") or "")[:90]
    title = f"TetraLED AI · {prompt_preview or jid}"
    agent_prompt = (
        f"Use the `.agents/skills/tetraled-ai-effect/SKILL.md` workspace skill to fulfill pending "
        f"TetraLED AI job `{jid}` ({job.get('kind')}, mode `{job.get('mode')}`). "
        f"Fetch the full job context from the Raspberry Pi, author high-FPS AST-safe shader/effect JSON, "
        f"dry-run validate it, and POST the completed result back to `/api/ai/jobs/{jid}/complete`."
    )

    body_dict = {
        "job_id": jid,
        "title": title,
        "model": tier if tier in VALID_ANTIGRAVITY_TIERS else "flash",
        "tags": ["tetraled", "ai-effect"],
        "prompt_text": agent_prompt,
        "pi_base_url": pi_base_url,
        "timestamp": int(time.time()),
    }
    raw_body = json.dumps(body_dict, separators=(",", ":")).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if relay_secret:
        sig = hmac.new(relay_secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
        headers["X-TetraLED-Signature"] = f"sha256={sig}"
        headers["Authorization"] = f"Bearer {relay_secret}"

    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            resp = await client.post(f"{base}/trigger", content=raw_body, headers=headers)
            resp.raise_for_status()
            data = resp.json() if resp.content else {}
        conv_id = str(data.get("conversation_id") or "")
        return (True, f"Triggered Antigravity ({tier}) via PC Relay", conv_id)
    except Exception as exc:
        logger.warning("Antigravity PC relay trigger failed for %s: %s", jid, exc)
        return (False, f"PC Relay unreachable ({exc}) — paste trigger into Antigravity chat instead", "")


class GuestAiRateLimiter:
    """Sliding-window per-client rate limiter for sandboxed Guest AI effect generation."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._hits: Dict[str, Deque[float]] = {}

    def check_and_record(
        self,
        client_key: str,
        per_min: int = 3,
        per_hour: int = 15,
    ) -> Tuple[bool, int]:
        """Return (allowed, retry_after_sec)."""
        now = time.monotonic()
        key = str(client_key or "guest")
        p_min = max(1, int(per_min))
        p_hr = max(p_min, int(per_hour))
        with self._lock:
            dq = self._hits.setdefault(key, deque())
            while dq and (now - dq[0]) > 3600.0:
                dq.popleft()
            if len(dq) >= p_hr:
                retry = max(1, int(math.ceil(3600.0 - (now - dq[0]))))
                return (False, retry)
            recent_min = [t for t in dq if (now - t) <= 60.0]
            if len(recent_min) >= p_min:
                retry = max(1, int(math.ceil(60.0 - (now - recent_min[0]))))
                return (False, retry)
            dq.append(now)
            return (True, 0)
