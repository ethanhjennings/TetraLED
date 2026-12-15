#!/usr/bin/env python3
"""CLI helper for the `.agents/skills/tetraled-ai-effect/SKILL.md` workspace skill.

Fetches, lists, validates, and completes Admin-only pending AI jobs on the Raspberry Pi
TetraManager server using Bearer API token authentication (env `TETRALED_API_TOKEN` or
read over SSH from the Pi's 0600 `security_secrets.json`).
"""

from __future__ import annotations

import argparse
import json
import os
import ssl
import subprocess
import sys
import urllib.error
import urllib.request
from typing import Any, Dict, Optional

DEFAULT_PI_HOST = "192.168.0.53"
DEFAULT_PI_URL = "https://192.168.0.53"


def _resolve_api_token(pi_host: str) -> str:
    env_tok = os.environ.get("TETRALED_API_TOKEN", "").strip()
    if env_tok:
        return env_tok
    # Read Admin API token securely via authenticated SSH key from Pi 0600 secrets file
    cmd = [
        "ssh", "-o", "BatchMode=yes", f"pi@{pi_host}",
        "python3 -c \"import json; print(json.load(open('/home/pi/TetraLED/tetramanager/config/security_secrets.json')).get('api_token',''))\"",
    ]
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=10, check=False)
    tok = (proc.stdout or "").strip()
    if proc.returncode != 0 or not tok:
        raise RuntimeError(
            "Could not obtain TetraManager API token. Set TETRALED_API_TOKEN or ensure SSH key access to pi@"
            + pi_host
        )
    return tok


def _http_json(
    url: str,
    token: str,
    method: str = "GET",
    body: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
    }
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    ctx = ssl._create_unverified_context() if url.startswith("https://192.168.") or url.startswith("https://127.") else None
    try:
        with urllib.request.urlopen(req, timeout=25, context=ctx) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code} {url}: {err_body}") from exc


def main() -> int:
    ap = argparse.ArgumentParser(description="TetraLED AI Job Queue CLI (Admin-only)")
    ap.add_argument("--url", default=os.environ.get("TETRALED_URL", DEFAULT_PI_URL), help="TetraManager base URL")
    ap.add_argument("--pi-host", default=os.environ.get("TETRALED_PI_HOST", DEFAULT_PI_HOST), help="Pi SSH host for token lookup")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_list = sub.add_parser("list", help="List AI jobs")
    p_list.add_argument("--status", default=None, help="Filter by status (pending, dispatched, completed, failed)")
    p_list.add_argument("--limit", type=int, default=20)

    p_get = sub.add_parser("get", help="Fetch full job context JSON")
    p_get.add_argument("job_id")

    p_comp = sub.add_parser("complete", help="Submit validated AI result JSON for a job")
    p_comp.add_argument("job_id")
    p_comp.add_argument("result_json_path")
    p_comp.add_argument("--provider", default="antigravity_chat")

    p_fail = sub.add_parser("fail", help="Mark a job as failed")
    p_fail.add_argument("job_id")
    p_fail.add_argument("error")

    args = ap.parse_args()
    base = args.url.rstrip("/")
    token = _resolve_api_token(args.pi_host)

    if args.cmd == "list":
        qs = f"?limit={args.limit}" + (f"&status={args.status}" if args.status else "")
        res = _http_json(f"{base}/api/ai/jobs{qs}", token)
        print(json.dumps(res, indent=2))
        return 0

    if args.cmd == "get":
        res = _http_json(f"{base}/api/ai/jobs/{args.job_id}", token)
        print(json.dumps(res, indent=2))
        return 0

    if args.cmd == "complete":
        with open(args.result_json_path, "r", encoding="utf-8") as f:
            payload = json.load(f)
        res = _http_json(
            f"{base}/api/ai/jobs/{args.job_id}/complete",
            token,
            method="POST",
            body={"result": payload, "provider": args.provider},
        )
        print(json.dumps({"ok": res.get("ok"), "job_id": args.job_id, "provider": args.provider}, indent=2))
        return 0

    if args.cmd == "fail":
        res = _http_json(
            f"{base}/api/ai/jobs/{args.job_id}/fail",
            token,
            method="POST",
            body={"error": args.error},
        )
        print(json.dumps(res, indent=2))
        return 0

    return 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise SystemExit(1)
