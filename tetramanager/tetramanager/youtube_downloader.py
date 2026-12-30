"""YouTube media downloader powered by yt-dlp / youtube-dl + ffmpeg.

Downloads YouTube links safely into TetraManager's media directory as `.mp4`
(preferring H.264/AAC for smooth Raspberry Pi HDMI playback) or `.mp3` audio,
running asynchronously in background worker threads with live progress tracking
and cancellation support.
"""

from __future__ import annotations

import importlib.util
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlparse

from .media_player import detect_media_type

logger = logging.getLogger(__name__)

ALLOWED_YOUTUBE_HOSTS = frozenset(
    {
        "youtube.com",
        "www.youtube.com",
        "m.youtube.com",
        "music.youtube.com",
        "youtu.be",
        "www.youtu.be",
        "youtube-nocookie.com",
        "www.youtube-nocookie.com",
    }
)

_MAX_JOBS_HISTORY = 20
_MAX_FILESIZE_ARG = "2G"
_DOWNLOAD_TIMEOUT_SEC = 20 * 60  # 20 minutes safety ceiling
_PROG_PREFIX = "TETRA_PROG:"
_TITLE_PREFIX = "TETRA_TITLE:"
_STD_PCT_RE = re.compile(r"\[download\]\s+(\d+(?:\.\d+)?)%")


def find_ytdl_command() -> Tuple[Optional[List[str]], str]:
    """Locate `yt-dlp` (preferred) or `youtube-dl` executable/module."""
    exe_dir = os.path.dirname(os.path.abspath(sys.executable))
    for name in ("yt-dlp", "yt-dlp.exe"):
        cand = os.path.join(exe_dir, name)
        if os.path.isfile(cand):
            return [cand], "yt-dlp"

    found = shutil.which("yt-dlp")
    if found:
        return [found], "yt-dlp"

    if importlib.util.find_spec("yt_dlp") is not None:
        return [sys.executable, "-m", "yt_dlp"], "yt-dlp"

    for name in ("youtube-dl", "youtube-dl.exe"):
        cand = os.path.join(exe_dir, name)
        if os.path.isfile(cand):
            return [cand], "youtube-dl"

    found_legacy = shutil.which("youtube-dl")
    if found_legacy:
        return [found_legacy], "youtube-dl"

    return None, ""


def find_ffmpeg_path() -> Optional[str]:
    return shutil.which("ffmpeg")


def validate_youtube_url(url: str) -> str:
    """Validate that `url` is an http(s) YouTube URL (blocks SSRF & flag injection)."""
    raw = (url or "").strip()
    if not raw:
        raise ValueError("YouTube URL is required")
    if len(raw) > 2048 or any(ch in raw for ch in ("\r", "\n", "\x00")):
        raise ValueError("Invalid URL")
    parsed = urlparse(raw)
    if parsed.scheme.lower() not in ("http", "https"):
        raise ValueError("URL must start with http:// or https://")
    host = (parsed.hostname or "").lower().rstrip(".")
    if host not in ALLOWED_YOUTUBE_HOSTS:
        raise ValueError("Only YouTube URLs (youtube.com / youtu.be) are supported")
    if not parsed.path or parsed.path == "/":
        if not parsed.query:
            raise ValueError("Please provide a full YouTube video link")
    return raw


def sanitize_media_stem(raw_name: str, fallback: str = "youtube_media") -> str:
    """Clean a title or user-supplied stem into a safe filename base (no extension)."""
    s = os.path.basename((raw_name or "").replace("\\", "/")).strip()
    # Strip trailing known media extensions if user typed them
    s = re.sub(r"\.(mp4|mp3|m4a|webm|mkv|mov|wav|ogg|flac)$", "", s, flags=re.IGNORECASE)
    s = re.sub(r'[/\\:*?"<>|\x00-\x1f]', "_", s)
    s = re.sub(r"\s+", " ", s).strip(" ._-")
    if not s or s in (".", ".."):
        s = fallback
    if len(s) > 140:
        s = s[:140].rstrip(" ._-") or fallback
    return s


def pick_unique_filename(media_dir: str, stem: str, ext: str) -> str:
    """Pick `<stem>.<ext>` or `<stem> (2).<ext>` without clobbering existing media files."""
    clean_ext = ext.lstrip(".").lower()
    base = sanitize_media_stem(stem)
    cand = f"{base}.{clean_ext}"
    if not os.path.exists(os.path.join(media_dir, cand)):
        return cand
    for idx in range(2, 1000):
        cand = f"{base} ({idx}).{clean_ext}"
        if not os.path.exists(os.path.join(media_dir, cand)):
            return cand
    return f"{base}_{uuid.uuid4().hex[:6]}.{clean_ext}"


def build_ytdl_args(
    base_cmd: List[str],
    tool_name: str,
    url: str,
    fmt: str,
    out_template: str,
    ffmpeg_path: Optional[str] = None,
) -> List[str]:
    """Build safe yt-dlp / youtube-dl CLI arguments for `.mp4` or `.mp3` output."""
    cmd = list(base_cmd)
    cmd.extend(["--no-playlist", "--newline", "--no-color"])
    if tool_name == "yt-dlp":
        cmd.extend(
            [
                "--no-simulate",
                "--no-overwrites",
                "--max-filesize",
                _MAX_FILESIZE_ARG,
                "--match-filter",
                "!is_live",
                "--print",
                f"before_dl:{_TITLE_PREFIX}%(title)s",
                "--progress-template",
                f"download:{_PROG_PREFIX}%(progress._percent_str)s|%(progress._speed_str)s|%(progress._eta_str)s",
            ]
        )
    if ffmpeg_path:
        cmd.extend(["--ffmpeg-location", os.path.dirname(ffmpeg_path)])

    if fmt == "mp3":
        cmd.extend(
            [
                "-f",
                "bestaudio/best",
                "-x",
                "--audio-format",
                "mp3",
                "--audio-quality",
                "0",
            ]
        )
    else:
        # Prefer H.264 (avc1) + AAC (m4a) MP4 so Raspberry Pi plays smoothly without heavy AV1 CPU decode
        cmd.extend(
            [
                "-f",
                "bv*[ext=mp4][vcodec^=avc1]+ba[ext=m4a]/bv*[ext=mp4]+ba[ext=m4a]/b[ext=mp4]/bv*+ba/b",
                "--merge-output-format",
                "mp4",
            ]
        )
        if tool_name == "yt-dlp":
            cmd.extend(["--remux-video", "mp4"])

    cmd.extend(["-o", out_template, "--", url])
    return cmd


class YouTubeDownloadManager:
    """Thread-safe background job queue for downloading YouTube media into `media_dir`."""

    def __init__(
        self,
        media_dir: str,
        *,
        on_complete: Optional[Callable[[Dict[str, Any]], None]] = None,
        find_cmd_fn: Callable[[], Tuple[Optional[List[str]], str]] = find_ytdl_command,
        find_ffmpeg_fn: Callable[[], Optional[str]] = find_ffmpeg_path,
        popen_fn: Callable[..., Any] = subprocess.Popen,
    ) -> None:
        self.media_dir = media_dir
        self._on_complete = on_complete
        self._find_cmd = find_cmd_fn
        self._find_ffmpeg = find_ffmpeg_fn
        self._popen = popen_fn
        self._lock = threading.Lock()
        self._jobs: Dict[str, Dict[str, Any]] = {}
        self._job_order: List[str] = []
        self._procs: Dict[str, Any] = {}
        self._cancelled: set[str] = set()
        self._sem = threading.Semaphore(2)

    def get_capabilities(self) -> Dict[str, Any]:
        cmd, tool = self._find_cmd()
        ffmpeg = self._find_ffmpeg()
        return {
            "available": bool(cmd),
            "tool": tool,
            "ffmpeg_available": bool(ffmpeg),
        }

    def list_jobs(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [dict(self._jobs[jid]) for jid in reversed(self._job_order) if jid in self._jobs]

    def get_job(self, job_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            j = self._jobs.get(job_id)
            return dict(j) if j is not None else None

    def start_download(
        self,
        url: str,
        fmt: str = "mp4",
        filename: Optional[str] = None,
    ) -> Dict[str, Any]:
        clean_url = validate_youtube_url(url)
        clean_fmt = (fmt or "mp4").strip().lower()
        if clean_fmt not in ("mp4", "mp3"):
            raise ValueError("Format must be 'mp4' or 'mp3'")

        base_cmd, tool_name = self._find_cmd()
        if not base_cmd:
            raise RuntimeError("yt-dlp is not installed on this server")
        ffmpeg_path = self._find_ffmpeg()
        if clean_fmt == "mp3" and not ffmpeg_path:
            raise RuntimeError("ffmpeg is required to save MP3 audio")

        req_stem = sanitize_media_stem(filename, fallback="") if (filename or "").strip() else ""

        now = time.time()
        job_id = f"yt_{uuid.uuid4().hex[:10]}"
        job: Dict[str, Any] = {
            "id": job_id,
            "url": clean_url,
            "format": clean_fmt,
            "requested_filename": req_stem,
            "status": "queued",
            "progress_pct": 0.0,
            "phase": "Queued…",
            "title": "",
            "filename": "",
            "media_type": "video" if clean_fmt == "mp4" else "audio",
            "size_bytes": 0,
            "error": "",
            "created_at": now,
            "updated_at": now,
        }

        with self._lock:
            self._jobs[job_id] = job
            self._job_order.append(job_id)
            self._prune_unlocked()

        threading.Thread(
            target=self._run_job,
            args=(job_id, base_cmd, tool_name, ffmpeg_path, clean_url, clean_fmt, req_stem),
            name=f"YtDownload-{job_id}",
            daemon=True,
        ).start()
        return dict(job)

    def cancel_job(self, job_id: str) -> Optional[Dict[str, Any]]:
        proc = None
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return None
            if job["status"] in ("done", "error", "cancelled"):
                return dict(job)
            self._cancelled.add(job_id)
            job["status"] = "cancelled"
            job["phase"] = "Cancelled"
            job["updated_at"] = time.time()
            proc = self._procs.get(job_id)
            snapshot = dict(job)
        if proc is not None:
            try:
                proc.terminate()
            except Exception:
                pass
        return snapshot

    def _prune_unlocked(self) -> None:
        while len(self._job_order) > _MAX_JOBS_HISTORY:
            oldest = self._job_order[0]
            j = self._jobs.get(oldest)
            if j and j.get("status") in ("queued", "downloading", "processing"):
                break
            self._job_order.pop(0)
            self._jobs.pop(oldest, None)
            self._cancelled.discard(oldest)

    def _update(self, job_id: str, **fields: Any) -> Optional[Dict[str, Any]]:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return None
            if job_id in self._cancelled and fields.get("status") != "cancelled":
                return dict(job)
            job.update(fields)
            job["updated_at"] = time.time()
            return dict(job)

    def _is_cancelled(self, job_id: str) -> bool:
        with self._lock:
            return job_id in self._cancelled

    def _run_job(
        self,
        job_id: str,
        base_cmd: List[str],
        tool_name: str,
        ffmpeg_path: Optional[str],
        url: str,
        fmt: str,
        req_stem: str,
    ) -> None:
        os.makedirs(self.media_dir, exist_ok=True)
        # Keep staging dir outside media_dir (same parent fs -> atomic os.replace, hidden from /api/files)
        staging_parent = os.path.join(os.path.dirname(os.path.abspath(self.media_dir)), ".ytdl_tmp")
        os.makedirs(staging_parent, exist_ok=True)
        stage_dir = tempfile.mkdtemp(prefix=f"{job_id}_", dir=staging_parent)

        acquired = False
        try:
            self._sem.acquire()
            acquired = True
            if self._is_cancelled(job_id):
                return

            self._update(job_id, status="downloading", phase="Fetching video info…", progress_pct=0.0)
            out_template = os.path.join(stage_dir, "%(title).120s.%(ext)s")
            cmd = build_ytdl_args(base_cmd, tool_name, url, fmt, out_template, ffmpeg_path=ffmpeg_path)
            logger.info("Starting YouTube %s download (%s): %s", fmt.upper(), job_id, url)

            proc = self._popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
            with self._lock:
                self._procs[job_id] = proc

            started = time.monotonic()
            last_error_line = ""
            detected_title = ""

            stdout = getattr(proc, "stdout", None)
            if stdout is not None:
                for raw_line in stdout:
                    if self._is_cancelled(job_id):
                        try:
                            proc.terminate()
                        except Exception:
                            pass
                        return
                    if (time.monotonic() - started) > _DOWNLOAD_TIMEOUT_SEC:
                        try:
                            proc.kill()
                        except Exception:
                            pass
                        self._update(job_id, status="error", error="Download timed out", phase="Failed")
                        return

                    line = raw_line.strip()
                    if not line:
                        continue
                    if line.startswith(_TITLE_PREFIX):
                        detected_title = line[len(_TITLE_PREFIX) :].strip()
                        self._update(job_id, title=detected_title, phase="Downloading…")
                        continue
                    if line.startswith(_PROG_PREFIX):
                        parts = line[len(_PROG_PREFIX) :].split("|")
                        pct_str = parts[0].strip().rstrip("%") if len(parts) > 0 else ""
                        speed_str = parts[1].strip() if len(parts) > 1 else ""
                        eta_str = parts[2].strip() if len(parts) > 2 else ""
                        try:
                            pct = max(0.0, min(95.0, float(pct_str)))
                        except ValueError:
                            pct = None
                        details = []
                        if pct is not None:
                            details.append(f"{pct:.0f}%")
                        if speed_str and speed_str.lower() not in ("na", "unknown", "none"):
                            details.append(speed_str)
                        if eta_str and eta_str.lower() not in ("na", "unknown", "none"):
                            details.append(f"ETA {eta_str}")
                        phase = "Downloading" + (f" ({' · '.join(details)})" if details else "…")
                        upd: Dict[str, Any] = {"status": "downloading", "phase": phase}
                        if pct is not None:
                            upd["progress_pct"] = round(pct, 1)
                        self._update(job_id, **upd)
                        continue

                    m_pct = _STD_PCT_RE.search(line)
                    if m_pct:
                        try:
                            pct = max(0.0, min(95.0, float(m_pct.group(1))))
                            self._update(
                                job_id,
                                status="downloading",
                                progress_pct=round(pct, 1),
                                phase=f"Downloading ({pct:.0f}%)",
                            )
                        except ValueError:
                            pass
                        continue

                    if "[ExtractAudio]" in line:
                        self._update(job_id, status="processing", progress_pct=96.0, phase="Converting to MP3…")
                    elif "[Merger]" in line or "[VideoRemuxer]" in line or "[Fixup" in line:
                        self._update(job_id, status="processing", progress_pct=96.0, phase="Merging MP4…")
                    elif "ERROR:" in line:
                        last_error_line = line.split("ERROR:", 1)[1].strip()

            rc = proc.wait(timeout=15)
            if self._is_cancelled(job_id):
                return
            if rc != 0:
                msg = last_error_line or f"{tool_name} exited with status {rc}"
                logger.warning("YouTube download %s failed: %s", job_id, msg)
                self._update(job_id, status="error", error=msg, phase="Failed")
                return

            # Locate the produced media file in stage_dir
            produced = self._find_staged_output(stage_dir, fmt)
            if not produced:
                self._update(
                    job_id,
                    status="error",
                    error=f"Download completed but no .{fmt} output file was produced",
                    phase="Failed",
                )
                return

            src_name = os.path.basename(produced)
            src_stem, src_ext = os.path.splitext(src_name)
            final_ext = f".{fmt}" if fmt in ("mp4", "mp3") else (src_ext.lower() or f".{fmt}")
            chosen_stem = req_stem or detected_title or src_stem
            final_name = pick_unique_filename(self.media_dir, chosen_stem, final_ext)
            dest_path = os.path.join(self.media_dir, final_name)
            try:
                os.replace(produced, dest_path)
            except OSError:
                shutil.move(produced, dest_path)

            size_bytes = os.path.getsize(dest_path)
            done_job = self._update(
                job_id,
                status="done",
                progress_pct=100.0,
                phase="Saved",
                title=detected_title or src_stem,
                filename=final_name,
                media_type=detect_media_type(final_name),
                size_bytes=size_bytes,
            )
            logger.info("Saved YouTube %s media '%s' (%d bytes)", fmt.upper(), final_name, size_bytes)
            if done_job and self._on_complete is not None:
                try:
                    self._on_complete(done_job)
                except Exception:
                    pass
        except Exception as exc:
            if not self._is_cancelled(job_id):
                logger.warning("YouTube download %s exception: %s", job_id, exc)
                self._update(job_id, status="error", error=str(exc), phase="Failed")
        finally:
            with self._lock:
                self._procs.pop(job_id, None)
            if acquired:
                self._sem.release()
            shutil.rmtree(stage_dir, ignore_errors=True)

    @staticmethod
    def _find_staged_output(stage_dir: str, fmt: str) -> Optional[str]:
        if not os.path.isdir(stage_dir):
            return None
        files = [
            os.path.join(stage_dir, fn)
            for fn in os.listdir(stage_dir)
            if os.path.isfile(os.path.join(stage_dir, fn))
            and not fn.endswith(".part")
            and not fn.endswith(".ytdl")
        ]
        if not files:
            return None
        exact = [p for p in files if p.lower().endswith(f".{fmt}")]
        pool = exact if exact else files
        # Prefer largest file (in case a thumbnail/metadata sidecar ever existed)
        pool.sort(key=lambda p: os.path.getsize(p), reverse=True)
        return pool[0]
