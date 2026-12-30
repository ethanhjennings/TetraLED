"""Built-In Local Raspberry Pi 5 Ollama Model Manager & Safe 3-Core Inference Client.

Designed specifically for Raspberry Pi 5 (8 GB RAM, 4x Cortex-A76):
- Curated 1.5B-4B Q4_K_M coding/creative presets that fit comfortably in free RAM.
- Enforces `num_thread=3` and `keep_alive="5m"` so 60-120 Hz lighting loops never starve.
- Streams `/api/pull` progress cleanly to TetraManager Settings UI over WebSocket.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from typing import Any, Callable, Dict, List, Optional

import httpx

logger = logging.getLogger(__name__)

DEFAULT_OLLAMA_URL = "http://127.0.0.1:11434"

PI5_OLLAMA_PRESETS: List[Dict[str, Any]] = [
    {
        "id": "qwen2.5-coder:1.5b",
        "name": "Qwen 2.5 Coder 1.5B",
        "badge": "Fast Default",
        "size_gb": 1.1,
        "ram_gb": 1.5,
        "speed_hint": "10–18 tok/s (~20–35s/shader)",
        "desc": "Best fast local Pi 5 model for clean Python/NumPy shaders & slider schemas.",
    },
    {
        "id": "qwen3:1.7b",
        "name": "Qwen 3 1.7B",
        "badge": "Fast Creative",
        "size_gb": 1.2,
        "ram_gb": 1.6,
        "speed_hint": "10–16 tok/s (~25–40s/shader)",
        "desc": "Great fast creative model for artistic descriptions & built-in effect composition.",
    },
    {
        "id": "qwen2.5-coder:3b",
        "name": "Qwen 2.5 Coder 3B",
        "badge": "Quality Default",
        "size_gb": 2.0,
        "ram_gb": 2.6,
        "speed_hint": "4.5–7.5 tok/s (~55–95s/shader)",
        "desc": "Stronger 3D geometry math, audio/video reactivity, and fewer syntax retries.",
    },
    {
        "id": "gemma3:4b",
        "name": "Gemma 3 4B",
        "badge": "Artistic",
        "size_gb": 2.8,
        "ram_gb": 3.6,
        "speed_hint": "3.5–5.5 tok/s (~75–130s/shader)",
        "desc": "Richer artistic color mood interpretation (heavier on Pi 5 CPU).",
    },
]

_VALID_MODEL_RE = re.compile(r"^[a-zA-Z0-9._:/-]{2,96}$")


def validate_ollama_model_name(name: str) -> str:
    clean = (name or "").strip()
    if not clean or not _VALID_MODEL_RE.match(clean):
        raise ValueError("Invalid Ollama model name")
    return clean


class OllamaManager:
    """Thread-safe controller for local Pi 5 Ollama status, 1-click pulls, and safe inference."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._pull_state: Dict[str, Any] = {
            "active": False,
            "model": "",
            "status": "",
            "pct": 0.0,
            "completed": 0,
            "total": 0,
            "error": "",
            "updated_at": 0.0,
        }

    def get_pull_state(self) -> Dict[str, Any]:
        with self._lock:
            return dict(self._pull_state)

    async def get_status(self, base_url: str = DEFAULT_OLLAMA_URL) -> Dict[str, Any]:
        url = (base_url or DEFAULT_OLLAMA_URL).rstrip("/")
        running = False
        installed: List[Dict[str, Any]] = []
        err = ""
        try:
            async with httpx.AsyncClient(timeout=3.5) as client:
                r = await client.get(f"{url}/api/tags")
                r.raise_for_status()
                data = r.json()
                running = True
                for m in data.get("models") or []:
                    name = str(m.get("name") or "")
                    sz = int(m.get("size") or 0)
                    installed.append(
                        {
                            "name": name,
                            "size_bytes": sz,
                            "size_gb": round(sz / (1024 ** 3), 2),
                            "modified_at": str(m.get("modified_at") or ""),
                        }
                    )
        except Exception as exc:
            err = str(exc)

        installed_names = {m["name"] for m in installed}
        presets_out = []
        for p in PI5_OLLAMA_PRESETS:
            pid = p["id"]
            is_inst = (pid in installed_names) or any(n.startswith(pid) for n in installed_names)
            presets_out.append({**p, "installed": is_inst})

        return {
            "running": running,
            "base_url": url,
            "models": installed,
            "presets": presets_out,
            "pull": self.get_pull_state(),
            "error": err if not running else "",
        }

    async def pull_model(
        self,
        model_name: str,
        base_url: str = DEFAULT_OLLAMA_URL,
        progress_cb: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> Dict[str, Any]:
        clean = validate_ollama_model_name(model_name)
        url = (base_url or DEFAULT_OLLAMA_URL).rstrip("/")
        with self._lock:
            if self._pull_state["active"]:
                raise RuntimeError(f"Already pulling '{self._pull_state['model']}'")
            self._pull_state = {
                "active": True,
                "model": clean,
                "status": "starting",
                "pct": 0.0,
                "completed": 0,
                "total": 0,
                "error": "",
                "updated_at": time.time(),
            }
        if progress_cb:
            progress_cb(self.get_pull_state())

        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(connect=10.0, read=600.0, write=30.0, pool=10.0)) as client:
                async with client.stream("POST", f"{url}/api/pull", json={"name": clean, "stream": True}) as resp:
                    resp.raise_for_status()
                    last_emit = 0.0
                    async for line in resp.aiter_lines():
                        if not line.strip():
                            continue
                        try:
                            ev = json.loads(line)
                        except Exception:
                            continue
                        if ev.get("error"):
                            raise RuntimeError(str(ev["error"]))
                        completed = int(ev.get("completed") or 0)
                        total = int(ev.get("total") or 0)
                        status_txt = str(ev.get("status") or "downloading")
                        pct = round((completed * 100.0 / total), 1) if total > 0 else (100.0 if status_txt == "success" else 0.0)
                        now = time.time()
                        with self._lock:
                            self._pull_state.update(
                                {
                                    "status": status_txt,
                                    "completed": completed,
                                    "total": total,
                                    "pct": pct,
                                    "updated_at": now,
                                }
                            )
                        if progress_cb and (status_txt == "success" or (now - last_emit) >= 0.25):
                            last_emit = now
                            progress_cb(self.get_pull_state())

            with self._lock:
                self._pull_state.update({"active": False, "status": "complete", "pct": 100.0, "error": "", "updated_at": time.time()})
            snap = self.get_pull_state()
            if progress_cb:
                progress_cb(snap)
            return snap
        except Exception as exc:
            logger.warning("Ollama pull failed for %s: %s", clean, exc)
            with self._lock:
                self._pull_state.update({"active": False, "status": "error", "error": str(exc), "updated_at": time.time()})
            snap = self.get_pull_state()
            if progress_cb:
                progress_cb(snap)
            raise

    async def delete_model(self, model_name: str, base_url: str = DEFAULT_OLLAMA_URL) -> bool:
        clean = validate_ollama_model_name(model_name)
        url = (base_url or DEFAULT_OLLAMA_URL).rstrip("/")
        async with httpx.AsyncClient(timeout=15.0) as client:
            r = await client.request("DELETE", f"{url}/api/delete", json={"name": clean})
            r.raise_for_status()
        return True

    @staticmethod
    async def generate_json(
        model: str,
        system_prompt: str,
        user_msg: str,
        base_url: str = DEFAULT_OLLAMA_URL,
        num_thread: int = 3,
        keep_alive: str = "5m",
        timeout_sec: float = 150.0,
    ) -> str:
        """Run CPU-safe 3-thread local Pi 5 Ollama chat completion with strict JSON format."""
        clean = validate_ollama_model_name(model)
        url = (base_url or DEFAULT_OLLAMA_URL).rstrip("/")
        # For Qwen3 small models, append /no_think to avoid burning 60s of hidden reasoning tokens on CPU
        final_user = user_msg
        if clean.lower().startswith("qwen3") and "/no_think" not in final_user:
            final_user = "/no_think\n" + final_user

        body = {
            "model": clean,
            "stream": False,
            "format": "json",
            "keep_alive": keep_alive,
            "options": {
                "num_thread": max(1, min(3, int(num_thread))),
                "temperature": 0.45,
                "num_predict": 1600,
                "num_ctx": 4096,
            },
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": final_user},
            ],
        }
        async with httpx.AsyncClient(timeout=timeout_sec) as client:
            r = await client.post(f"{url}/api/chat", json=body)
            r.raise_for_status()
            data = r.json()
        return str(((data.get("message") or {}).get("content")) or "")
