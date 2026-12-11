"""Audio & HDMI Music Video player backed by mpv JSON IPC.

Supports both audio-only playback (MP3/WAV/OGG/FLAC) and fullscreen HDMI
music video playback (MP4/MKV/MOV/WebM) on Raspberry Pi, while exposing exact
media playback time for master-clock synchronization with the LED show.
"""

from __future__ import annotations

import json
import logging
import os
import platform
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from typing import Any, Optional

logger = logging.getLogger(__name__)

VIDEO_EXTENSIONS = {".mp4", ".mkv", ".mov", ".webm", ".avi", ".m4v"}
AUDIO_EXTENSIONS = {".mp3", ".wav", ".ogg", ".flac", ".m4a", ".aac", ".opus"}


def detect_media_type(filename: Optional[str]) -> str:
    if not filename:
        return "none"
    ext = os.path.splitext(filename)[1].lower()
    if ext in VIDEO_EXTENSIONS:
        return "video"
    if ext in AUDIO_EXTENSIONS:
        return "audio"
    return "audio"


class MpvMediaPlayer:
    """Controls an mpv subprocess via JSON IPC socket (Linux/Pi) or named pipe (Windows)."""

    def __init__(self, video_output: str = "auto") -> None:
        self.video_output = video_output
        self._proc: Optional[subprocess.Popen] = None
        self._ipc_path: str = ""
        self._lock = threading.Lock()
        self._is_windows = platform.system().lower() == "windows"
        self._mpv_bin = shutil.which("mpv")
        self._volume = 85
        self._req_id = 0

    @property
    def available(self) -> bool:
        return self._mpv_bin is not None

    def set_volume(self, volume: int) -> None:
        self._volume = max(0, min(100, int(volume)))
        self._send_cmd(["set_property", "volume", self._volume])

    def play(self, filepath: str, is_video: bool, volume: Optional[int] = None) -> bool:
        self.stop()
        if volume is not None:
            self._volume = max(0, min(100, int(volume)))

        if not self._mpv_bin:
            logger.warning(
                "mpv is not installed on this machine; running lights without media playback (%s)",
                os.path.basename(filepath),
            )
            return False

        if not os.path.isfile(filepath):
            logger.error("Media file not found: %s", filepath)
            return False

        if self._is_windows:
            self._ipc_path = rf"\\.\pipe\tetramanager-mpv-{os.getpid()}-{int(time.time()*1000)}"
        else:
            self._ipc_path = os.path.join(
                tempfile.gettempdir(), f"tetramanager-mpv-{os.getpid()}.sock"
            )
            if os.path.exists(self._ipc_path):
                try:
                    os.unlink(self._ipc_path)
                except OSError:
                    pass

        cmd = [
            self._mpv_bin,
            "--no-terminal",
            "--really-quiet",
            "--keep-open=no",
            f"--volume={self._volume}",
            f"--input-ipc-server={self._ipc_path}",
        ]

        if is_video:
            cmd.extend(["--fs", "--no-osd-bar", "--osd-level=0"])
            if self.video_output and self.video_output != "auto":
                cmd.append(f"--vo={self.video_output}")
            elif not self._is_windows and not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
                # Headless Raspberry Pi OS Lite: output fullscreen directly over HDMI via DRM/KMS
                cmd.extend(["--vo=drm", "--hwdec=auto-safe"])
        else:
            cmd.append("--no-video")

        cmd.append(filepath)

        logger.info("Launching mpv (%s): %s", "HDMI video" if is_video else "audio", filepath)
        self._proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        # Wait briefly for mpv IPC socket to come up (up to 1.5 s)
        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline:
            if self._proc.poll() is not None:
                logger.error("mpv exited early with code %s", self._proc.returncode)
                return False
            if self.get_position_sec() is not None:
                return True
            time.sleep(0.04)

        return self._proc.poll() is None

    def pause(self, paused: bool = True) -> None:
        self._send_cmd(["set_property", "pause", bool(paused)])

    def seek(self, seconds: float) -> None:
        self._send_cmd(["seek", max(0.0, float(seconds)), "absolute"])

    def is_running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def stop(self) -> None:
        with self._lock:
            if self._proc is not None:
                try:
                    self._send_cmd_unlocked(["quit"])
                except Exception:
                    pass
                try:
                    self._proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    self._proc.terminate()
                    try:
                        self._proc.wait(timeout=1.0)
                    except subprocess.TimeoutExpired:
                        self._proc.kill()
                self._proc = None

            if self._ipc_path and not self._is_windows and os.path.exists(self._ipc_path):
                try:
                    os.unlink(self._ipc_path)
                except OSError:
                    pass
            self._ipc_path = ""

    def get_position_sec(self) -> Optional[float]:
        resp = self._send_cmd(["get_property", "playback-time"])
        if resp and resp.get("error") == "success" and isinstance(resp.get("data"), (int, float)):
            return float(resp["data"])
        return None

    def _send_cmd(self, command: list[Any]) -> Optional[dict[str, Any]]:
        with self._lock:
            return self._send_cmd_unlocked(command)

    def _send_cmd_unlocked(self, command: list[Any]) -> Optional[dict[str, Any]]:
        if not self._ipc_path or self._proc is None or self._proc.poll() is not None:
            return None
        self._req_id += 1
        req_id = self._req_id
        payload = (json.dumps({"command": command, "request_id": req_id}) + "\n").encode("utf-8")

        try:
            if self._is_windows:
                with open(self._ipc_path, "r+b", buffering=0) as pipe:
                    pipe.write(payload)
                    raw = pipe.readline()
            else:
                if not os.path.exists(self._ipc_path):
                    return None
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                    s.settimeout(0.15)
                    s.connect(self._ipc_path)
                    s.sendall(payload)
                    chunks = bytearray()
                    while b"\n" not in chunks:
                        chunk = s.recv(4096)
                        if not chunk:
                            break
                        chunks.extend(chunk)
                    raw = bytes(chunks.split(b"\n", 1)[0])

            if not raw:
                return None
            return json.loads(raw.decode("utf-8", errors="ignore"))
        except OSError:
            return None
        except json.JSONDecodeError:
            return None
