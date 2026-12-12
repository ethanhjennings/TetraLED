"""Audio & HDMI Music Video player backed by mpv JSON IPC or libvlc.

Supports both audio-only playback (MP3/WAV/OGG/FLAC) and fullscreen HDMI
music video playback (MP4/MKV/MOV/WebM) on Raspberry Pi, while exposing exact
millisecond-accurate media playback time for master-clock PLL synchronization
with the LED show.

Backends (auto-selected):
1. mpv (via JSON IPC socket) if installed
2. libvlc (via an isolated Python child worker using ctypes + libvlc.so.5)
   which works out-of-the-box on Raspberry Pi OS with zero sudo or pip extras
"""

from __future__ import annotations

import argparse
import ctypes
import ctypes.util
import json
import logging
import os
import platform
import select
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Dict, Optional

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


def find_libvlc_path() -> Optional[str]:
    """Locate the system libvlc shared library if installed."""
    candidates = [
        ctypes.util.find_library("vlc"),
        "/usr/lib/aarch64-linux-gnu/libvlc.so.5",
        "/lib/aarch64-linux-gnu/libvlc.so.5",
        "/usr/lib/arm-linux-gnueabihf/libvlc.so.5",
        "/usr/lib/x86_64-linux-gnu/libvlc.so.5",
        "libvlc.so.5",
        "libvlc.so",
    ]
    if platform.system().lower() == "darwin":
        candidates.append("/Applications/VLC.app/Contents/MacOS/lib/libvlc.dylib")
    elif platform.system().lower() == "windows":
        candidates.extend([
            r"C:\Program Files\VideoLAN\VLC\libvlc.dll",
            r"C:\Program Files (x86)\VideoLAN\VLC\libvlc.dll",
        ])

    for cand in candidates:
        if not cand:
            continue
        try:
            ctypes.CDLL(cand)
            return cand
        except OSError:
            continue
    return None


def _build_media_env() -> Dict[str, str]:
    """Build subprocess environment with desktop audio (PipeWire/Pulse) and display vars.

    When TetraManager runs from SSH or systemd, XDG_RUNTIME_DIR / WAYLAND_DISPLAY /
    DISPLAY are often missing even though the Pi desktop session is active.
    """
    env = dict(os.environ)
    if platform.system().lower() != "linux":
        return env

    uid = os.getuid()
    runtime_dir = env.get("XDG_RUNTIME_DIR") or f"/run/user/{uid}"
    if os.path.isdir(runtime_dir):
        env.setdefault("XDG_RUNTIME_DIR", runtime_dir)
        if not env.get("WAYLAND_DISPLAY") and os.path.exists(os.path.join(runtime_dir, "wayland-0")):
            env["WAYLAND_DISPLAY"] = "wayland-0"
        if not env.get("DBUS_SESSION_BUS_ADDRESS") and os.path.exists(os.path.join(runtime_dir, "bus")):
            env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={os.path.join(runtime_dir, 'bus')}"
        pulse_sock = os.path.join(runtime_dir, "pulse", "native")
        if not env.get("PULSE_SERVER") and os.path.exists(pulse_sock):
            env["PULSE_SERVER"] = f"unix:{pulse_sock}"

    if not env.get("DISPLAY") and os.path.exists("/tmp/.X11-unix/X0"):
        env["DISPLAY"] = ":0"

    return env


class MpvMediaPlayer:
    """Controls an mpv (JSON IPC) or libvlc (isolated worker) subprocess."""

    def __init__(self, video_output: str = "auto") -> None:
        self.video_output = video_output
        self._proc: Optional[subprocess.Popen] = None
        self._ipc_path: str = ""
        self._active_backend: str = "none"
        self._lock = threading.Lock()
        self._is_windows = platform.system().lower() == "windows"
        self._mpv_bin = shutil.which("mpv")
        self._libvlc_path = None if self._mpv_bin else find_libvlc_path()
        self._volume = 85
        self._req_id = 0

    def _refresh_backends(self) -> None:
        if not self._mpv_bin:
            self._mpv_bin = shutil.which("mpv")
        if not self._mpv_bin and not self._libvlc_path:
            self._libvlc_path = find_libvlc_path()

    @property
    def backend_name(self) -> str:
        self._refresh_backends()
        if self._mpv_bin:
            return "mpv"
        if self._libvlc_path:
            return "vlc"
        return "none"

    @property
    def available(self) -> bool:
        return self.backend_name != "none"

    def set_volume(self, volume: int) -> None:
        self._volume = max(0, min(100, int(volume)))
        if self._active_backend == "mpv":
            self._send_mpv_cmd(["set_property", "volume", self._volume])
        elif self._active_backend == "vlc":
            self._send_vlc_cmd({"cmd": "volume", "value": self._volume})

    def play(self, filepath: str, is_video: bool, volume: Optional[int] = None) -> bool:
        self.stop()
        if volume is not None:
            self._volume = max(0, min(100, int(volume)))

        backend = self.backend_name
        if backend == "none":
            logger.warning(
                "Neither mpv nor libvlc is installed; running lights without media playback (%s)",
                os.path.basename(filepath),
            )
            return False

        if not os.path.isfile(filepath):
            logger.error("Media file not found: %s", filepath)
            return False

        if backend == "mpv":
            return self._play_mpv(filepath, is_video)
        return self._play_vlc(filepath, is_video)

    def _play_mpv(self, filepath: str, is_video: bool) -> bool:
        env = _build_media_env()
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
            elif not self._is_windows and not env.get("DISPLAY") and not env.get("WAYLAND_DISPLAY"):
                # Headless Raspberry Pi OS Lite: output fullscreen directly over HDMI via DRM/KMS
                cmd.extend(["--vo=drm", "--hwdec=auto-safe"])
        else:
            cmd.append("--no-video")

        cmd.append(filepath)

        logger.info("Launching mpv (%s): %s", "HDMI video" if is_video else "audio", filepath)
        self._active_backend = "mpv"
        self._proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
        )

        # Wait briefly for mpv IPC socket to come up (up to 1.5 s)
        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline:
            if self._proc.poll() is not None:
                logger.error("mpv exited early with code %s", self._proc.returncode)
                self._active_backend = "none"
                return False
            if self.get_position_sec() is not None:
                return True
            time.sleep(0.04)

        return self._proc.poll() is None

    def _play_vlc(self, filepath: str, is_video: bool) -> bool:
        env = _build_media_env()
        cmd = [
            sys.executable,
            "-m",
            "tetramanager.media_player",
            "--vlc-worker",
            "--libvlc",
            self._libvlc_path or "libvlc.so.5",
            "--file",
            filepath,
            "--volume",
            str(self._volume),
        ]
        if is_video:
            cmd.append("--video")

        logger.info("Launching libvlc worker (%s): %s", "HDMI video" if is_video else "audio", filepath)
        self._active_backend = "vlc"
        self._proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            bufsize=1,
            env=env,
        )

        # Wait up to 2.5 s for libvlc to start playback and report time
        deadline = time.monotonic() + 2.5
        while time.monotonic() < deadline:
            if self._proc.poll() is not None:
                logger.error("libvlc worker exited early with code %s", self._proc.returncode)
                self._active_backend = "none"
                return False
            if self.get_position_sec() is not None:
                return True
            time.sleep(0.05)

        return self._proc.poll() is None

    def pause(self, paused: bool = True) -> None:
        if self._active_backend == "mpv":
            self._send_mpv_cmd(["set_property", "pause", bool(paused)])
        elif self._active_backend == "vlc":
            self._send_vlc_cmd({"cmd": "pause", "value": bool(paused)})

    def seek(self, seconds: float) -> None:
        pos = max(0.0, float(seconds))
        if self._active_backend == "mpv":
            self._send_mpv_cmd(["seek", pos, "absolute"])
        elif self._active_backend == "vlc":
            self._send_vlc_cmd({"cmd": "seek", "seconds": pos})

    def is_running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def stop(self) -> None:
        with self._lock:
            if self._proc is not None:
                try:
                    if self._active_backend == "mpv":
                        self._send_mpv_cmd_unlocked(["quit"])
                    elif self._active_backend == "vlc":
                        self._send_vlc_cmd_unlocked({"cmd": "quit"})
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
                for pipe in (self._proc.stdin, self._proc.stdout):
                    if pipe is not None:
                        try:
                            pipe.close()
                        except OSError:
                            pass
                self._proc = None

            self._active_backend = "none"
            if self._ipc_path and not self._is_windows and os.path.exists(self._ipc_path):
                try:
                    os.unlink(self._ipc_path)
                except OSError:
                    pass
            self._ipc_path = ""

    def get_position_sec(self) -> Optional[float]:
        if self._active_backend == "mpv":
            resp = self._send_mpv_cmd(["get_property", "playback-time"])
            if resp and resp.get("error") == "success" and isinstance(resp.get("data"), (int, float)):
                return float(resp["data"])
            return None
        if self._active_backend == "vlc":
            resp = self._send_vlc_cmd({"cmd": "time"})
            if resp and resp.get("ok") and isinstance(resp.get("time_sec"), (int, float)):
                return float(resp["time_sec"])
            return None
        return None

    # ------------------------------------------------------------------
    # mpv JSON IPC transport
    # ------------------------------------------------------------------
    def _send_mpv_cmd(self, command: list[Any]) -> Optional[dict[str, Any]]:
        with self._lock:
            return self._send_mpv_cmd_unlocked(command)

    def _send_mpv_cmd_unlocked(self, command: list[Any]) -> Optional[dict[str, Any]]:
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

    # ------------------------------------------------------------------
    # libvlc child worker JSON-over-pipe transport
    # ------------------------------------------------------------------
    def _send_vlc_cmd(self, payload: dict[str, Any]) -> Optional[dict[str, Any]]:
        with self._lock:
            return self._send_vlc_cmd_unlocked(payload)

    def _send_vlc_cmd_unlocked(self, payload: dict[str, Any]) -> Optional[dict[str, Any]]:
        proc = self._proc
        if proc is None or proc.poll() is not None or proc.stdin is None or proc.stdout is None:
            return None
        try:
            proc.stdin.write(json.dumps(payload) + "\n")
            proc.stdin.flush()
            if not self._is_windows:
                ready, _, _ = select.select([proc.stdout], [], [], 0.25)
                if not ready:
                    return None
            line = proc.stdout.readline()
            if not line:
                return None
            return json.loads(line)
        except (OSError, ValueError):
            return None


# ----------------------------------------------------------------------
# Isolated libvlc worker entry point (`python -m tetramanager.media_player --vlc-worker`)
# ----------------------------------------------------------------------
def _run_vlc_worker(libvlc_path: str, filepath: str, volume: int, is_video: bool) -> int:
    # Reserve private communication channel on duplicated stdout fd so no C-level
    # output from libvlc/PipeWire/ALSA/Wayland can ever corrupt our JSON responses.
    comm_fd = os.dup(1)
    comm_out = os.fdopen(comm_fd, "w", buffering=1, encoding="utf-8")
    devnull_fd = os.open(os.devnull, os.O_WRONLY)
    os.dup2(devnull_fd, 1)
    os.dup2(devnull_fd, 2)
    os.close(devnull_fd)

    def reply(obj: dict[str, Any]) -> None:
        comm_out.write(json.dumps(obj) + "\n")
        comm_out.flush()

    try:
        lib = ctypes.CDLL(libvlc_path)
    except OSError as exc:
        reply({"ok": False, "error": str(exc)})
        return 1

    lib.libvlc_new.argtypes = [ctypes.c_int, ctypes.POINTER(ctypes.c_char_p)]
    lib.libvlc_new.restype = ctypes.c_void_p
    lib.libvlc_release.argtypes = [ctypes.c_void_p]
    lib.libvlc_media_new_path.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
    lib.libvlc_media_new_path.restype = ctypes.c_void_p
    lib.libvlc_media_release.argtypes = [ctypes.c_void_p]
    lib.libvlc_media_player_new_from_media.argtypes = [ctypes.c_void_p]
    lib.libvlc_media_player_new_from_media.restype = ctypes.c_void_p
    lib.libvlc_media_player_release.argtypes = [ctypes.c_void_p]
    lib.libvlc_media_player_play.argtypes = [ctypes.c_void_p]
    lib.libvlc_media_player_play.restype = ctypes.c_int
    lib.libvlc_media_player_stop.argtypes = [ctypes.c_void_p]
    lib.libvlc_media_player_set_pause.argtypes = [ctypes.c_void_p, ctypes.c_int]
    lib.libvlc_media_player_get_time.argtypes = [ctypes.c_void_p]
    lib.libvlc_media_player_get_time.restype = ctypes.c_int64
    lib.libvlc_media_player_set_time.argtypes = [ctypes.c_void_p, ctypes.c_int64]
    lib.libvlc_media_player_get_state.argtypes = [ctypes.c_void_p]
    lib.libvlc_media_player_get_state.restype = ctypes.c_int
    lib.libvlc_audio_set_volume.argtypes = [ctypes.c_void_p, ctypes.c_int]
    lib.libvlc_audio_set_volume.restype = ctypes.c_int
    lib.libvlc_set_fullscreen.argtypes = [ctypes.c_void_p, ctypes.c_int]

    if is_video:
        vlc_args = [b"--fullscreen", b"--no-osd", b"--no-video-title-show", b"--quiet"]
    else:
        vlc_args = [b"--no-video", b"--no-xlib", b"--quiet"]

    arr = (ctypes.c_char_p * len(vlc_args))(*vlc_args)
    inst = lib.libvlc_new(len(vlc_args), arr)
    if not inst:
        return 2

    media = lib.libvlc_media_new_path(inst, os.fsencode(filepath))
    if not media:
        lib.libvlc_release(inst)
        return 3

    mp = lib.libvlc_media_player_new_from_media(media)
    lib.libvlc_media_release(media)
    if not mp:
        lib.libvlc_release(inst)
        return 4

    if is_video:
        lib.libvlc_set_fullscreen(mp, 1)
    lib.libvlc_audio_set_volume(mp, max(0, min(100, int(volume))))
    if lib.libvlc_media_player_play(mp) != 0:
        lib.libvlc_media_player_release(mp)
        lib.libvlc_release(inst)
        return 5

    # libvlc_state_t: 0=NothingSpecial, 1=Opening, 2=Buffering, 3=Playing,
    # 4=Paused, 5=Stopped, 6=Ended, 7=Error
    try:
        for raw_line in sys.stdin:
            line = raw_line.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
            except json.JSONDecodeError:
                reply({"ok": False, "error": "bad json"})
                continue

            cmd = req.get("cmd")
            if cmd == "time":
                state = int(lib.libvlc_media_player_get_state(mp))
                t_ms = int(lib.libvlc_media_player_get_time(mp))
                if state in (6, 7):  # Ended / Error
                    reply({"ok": True, "time_sec": None, "state": state})
                    break
                if state in (3, 4) and t_ms >= 0:
                    reply({"ok": True, "time_sec": t_ms / 1000.0, "state": state})
                else:
                    reply({"ok": True, "time_sec": None, "state": state})
            elif cmd == "pause":
                lib.libvlc_media_player_set_pause(mp, 1 if req.get("value") else 0)
                reply({"ok": True})
            elif cmd == "seek":
                sec = max(0.0, float(req.get("seconds", 0.0)))
                lib.libvlc_media_player_set_time(mp, int(round(sec * 1000.0)))
                reply({"ok": True})
            elif cmd == "volume":
                vol = max(0, min(100, int(req.get("value", 85))))
                lib.libvlc_audio_set_volume(mp, vol)
                reply({"ok": True})
            elif cmd == "quit":
                reply({"ok": True})
                break
            else:
                reply({"ok": False, "error": f"unknown cmd {cmd}"})
    finally:
        lib.libvlc_media_player_stop(mp)
        lib.libvlc_media_player_release(mp)
        lib.libvlc_release(inst)
        try:
            comm_out.close()
        except OSError:
            pass

    return 0


def _main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--vlc-worker", action="store_true")
    parser.add_argument("--libvlc", default="libvlc.so.5")
    parser.add_argument("--file", required=True)
    parser.add_argument("--volume", type=int, default=85)
    parser.add_argument("--video", action="store_true")
    args = parser.parse_args()
    if args.vlc_worker:
        raise SystemExit(_run_vlc_worker(args.libvlc, args.file, args.volume, args.video))


if __name__ == "__main__":
    _main()
