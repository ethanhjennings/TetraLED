"""Audio & HDMI Music Video player backed by persistent embedded libvlc or mpv.

Features:
- Fullscreen pure-black (#000000, cursor-hidden) HDMI screen whenever no video is
  playing (idle or audio-only shows), preventing the Pi desktop/taskbar from showing
  on your TV between shows.
- Seamless zero-flicker embedded libvlc video playback directly inside that persistent
  fullscreen black window (instant return to pure black when a video stops or finishes).
- Millisecond-accurate media clock reporting for PLL synchronization with the LED show.
- Automatic PipeWire/Wayland/X11 environment detection + automatic WirePlumber HDMI
  audio reprobe if a TV was hot-plugged after boot.
"""

from __future__ import annotations

import argparse
import ctypes
import ctypes.util
import glob
import json
import logging
import os
import platform
import queue
import select
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Dict, Optional, Tuple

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
    """Build subprocess environment with desktop audio (PipeWire/Pulse) and display vars."""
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


def _has_hdmi_audio_eld() -> bool:
    """Return True if any ALSA HDMI card reports valid TV audio descriptors (sad_count > 0)."""
    for path in glob.glob("/proc/asound/card*/eld*"):
        try:
            txt = open(path, "r", encoding="utf-8", errors="ignore").read()
            for line in txt.splitlines():
                if line.startswith("sad_count"):
                    parts = line.split()
                    if len(parts) >= 2 and int(parts[1]) > 0:
                        return True
        except Exception:
            continue
    return False


def _ensure_hdmi_audio_sink(env: Dict[str, str]) -> None:
    """If PipeWire is stuck on Dummy Output while an HDMI TV is connected, reprobe WirePlumber."""
    if platform.system().lower() != "linux" or not shutil.which("wpctl"):
        return
    try:
        res = subprocess.run(
            ["wpctl", "status"],
            env=env,
            capture_output=True,
            text=True,
            timeout=2.0,
        )
        out = res.stdout or ""
        if "Dummy Output" in out and "HDMI" not in out and _has_hdmi_audio_eld():
            logger.info("PipeWire stuck on Dummy Output with HDMI TV connected; restarting wireplumber...")
            subprocess.run(
                ["systemctl", "--user", "restart", "wireplumber"],
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=4.0,
            )
            time.sleep(1.5)
            subprocess.run(["wpctl", "set-mute", "@DEFAULT_AUDIO_SINK@", "0"], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2.0)
            subprocess.run(["wpctl", "set-volume", "@DEFAULT_AUDIO_SINK@", "1.0"], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2.0)
    except Exception:
        pass


class MpvMediaPlayer:
    """Manages HDMI fullscreen black screen + embedded libvlc (or mpv) playback."""

    def __init__(self, video_output: str = "auto", black_screen: bool = True, audio_delay_ms: int = 0) -> None:
        self.video_output = video_output
        self.black_screen = bool(black_screen)
        self._proc: Optional[subprocess.Popen] = None          # Active playback proc (mpv or persistent vlc)
        self._blank_proc: Optional[subprocess.Popen] = None    # Standalone black screen (only when using mpv)
        self._ipc_path: str = ""
        self._active_backend: str = "none"
        self._playing: bool = False
        self._lock = threading.Lock()
        self._is_windows = platform.system().lower() == "windows"
        self._mpv_bin = shutil.which("mpv")
        self._libvlc_path = find_libvlc_path()
        self._volume = 100
        self._audio_delay_ms = max(-2000, min(2000, int(audio_delay_ms)))
        self._req_id = 0
        self._session_counter = 0
        self._active_session_id = 0

    def claim_session(self) -> int:
        """Atomically claim ownership of a new media playback session (invalidating older workers)."""
        with self._lock:
            self._session_counter += 1
            self._active_session_id = self._session_counter
            return self._active_session_id

    def is_session_owner(self, session_id: Optional[int]) -> bool:
        if session_id is None:
            return True
        with self._lock:
            return int(session_id) == self._active_session_id

    def _refresh_backends(self) -> None:
        if not self._mpv_bin:
            self._mpv_bin = shutil.which("mpv")
        if not self._libvlc_path:
            self._libvlc_path = find_libvlc_path()

    @property
    def backend_name(self) -> str:
        self._refresh_backends()
        # Prefer our embedded libvlc fullscreen player when black_screen + display are used,
        # or whenever mpv isn't installed.
        if self._libvlc_path and (not self._mpv_bin or self.black_screen):
            return "vlc"
        if self._mpv_bin:
            return "mpv"
        if self._libvlc_path:
            return "vlc"
        return "none"

    @property
    def available(self) -> bool:
        return self.backend_name != "none"

    def start(self) -> None:
        """Start the persistent HDMI black screen player if enabled.

        On Raspberry Pi boot after a power cut, TetraManager may start a few seconds
        before XWayland/labwc creates `/tmp/.X11-unix/X0`. If no display is ready yet,
        wait asynchronously (up to 30s) without delaying Web UI or LED restoration!
        """
        if not self.black_screen:
            return
        if not self._is_windows and not os.path.exists("/tmp/.X11-unix/X0") and not os.environ.get("WAYLAND_DISPLAY"):
            def _deferred_display_start() -> None:
                deadline = time.monotonic() + 30.0
                while time.monotonic() < deadline and self.black_screen:
                    if os.path.exists("/tmp/.X11-unix/X0") or os.environ.get("WAYLAND_DISPLAY"):
                        self._ensure_vlc_worker(show_black=True)
                        return
                    time.sleep(1.5)
                if self.black_screen:
                    self._ensure_vlc_worker(show_black=True)

            threading.Thread(target=_deferred_display_start, name="DisplayBootWait", daemon=True).start()
            return
        self._ensure_vlc_worker(show_black=True)

    def set_black_screen(self, enabled: bool) -> None:
        """Enable or disable the persistent fullscreen black HDMI backdrop."""
        self.black_screen = bool(enabled)
        if self.backend_name == "vlc":
            if self.black_screen:
                self._ensure_vlc_worker(show_black=True)
                self._send_vlc_cmd({"cmd": "set_screen", "visible": True})
            elif self._proc is not None and self._proc.poll() is None:
                if not self._playing:
                    self._send_vlc_cmd({"cmd": "set_screen", "visible": False})

    def _ensure_vlc_worker(self, show_black: bool = True) -> bool:
        """Ensure the persistent libvlc + fullscreen black-screen worker process is alive."""
        with self._lock:
            if self._active_backend == "vlc" and self._proc is not None and self._proc.poll() is None:
                return True

        self._refresh_backends()
        if not self._libvlc_path:
            return False

        env = _build_media_env()
        has_display = bool(env.get("DISPLAY") or env.get("WAYLAND_DISPLAY") or self._is_windows)
        cmd = [
            sys.executable,
            "-m",
            "tetramanager.media_player",
            "--vlc-daemon",
            "--libvlc",
            self._libvlc_path,
            "--volume",
            str(self._volume),
        ]
        if show_black and has_display:
            cmd.append("--show-black")
        if not has_display:
            cmd.append("--headless")

        logger.info(
            "Starting persistent libvlc HDMI player (black_screen=%s, display=%s)",
            show_black and has_display,
            env.get("DISPLAY") or env.get("WAYLAND_DISPLAY") or "none",
        )
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            bufsize=1,
            env=env,
        )
        with self._lock:
            self._proc = proc
            self._active_backend = "vlc"

        # Wait briefly for worker ready ping
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                logger.error("libvlc HDMI player exited early (code %s)", proc.returncode)
                with self._lock:
                    self._proc = None
                    self._active_backend = "none"
                return False
            resp = self._send_vlc_cmd({"cmd": "ping"})
            if resp and resp.get("ok"):
                return True
            time.sleep(0.05)

        return proc.poll() is None

    def set_volume(self, volume: int) -> None:
        self._volume = max(0, min(100, int(volume)))
        if self._active_backend == "mpv":
            self._send_mpv_cmd(["set_property", "volume", self._volume])
        elif self._active_backend == "vlc":
            self._send_vlc_cmd({"cmd": "volume", "value": self._volume})

    def set_audio_delay_ms(self, delay_ms: int) -> None:
        """Adjust TV audio vs. video sync delay in real time (ms; + delays audio, - advances audio)."""
        self._audio_delay_ms = max(-2000, min(2000, int(delay_ms)))
        if self._active_backend == "mpv":
            self._send_mpv_cmd(["set_property", "audio-delay", self._audio_delay_ms / 1000.0])
        elif self._active_backend == "vlc":
            self._send_vlc_cmd({"cmd": "audio_delay", "value_ms": self._audio_delay_ms})

    def play(
        self,
        filepath: str,
        is_video: bool,
        volume: Optional[int] = None,
        audio_delay_ms: Optional[int] = None,
        session_id: Optional[int] = None,
    ) -> bool:
        if session_id is not None:
            if not self.is_session_owner(session_id):
                return False
            self._stop_unlocked_or_owned(session_id=session_id)
        else:
            session_id = self.claim_session()
            self._stop_unlocked_or_owned(session_id=session_id)
        if volume is not None:
            self._volume = max(0, min(100, int(volume)))
        if audio_delay_ms is not None:
            self._audio_delay_ms = max(-2000, min(2000, int(audio_delay_ms)))

        backend = self.backend_name
        if backend == "none":
            logger.warning(
                "Neither libvlc nor mpv is installed; running lights without media playback (%s)",
                os.path.basename(filepath),
            )
            return False

        if not os.path.isfile(filepath):
            logger.error("Media file not found: %s", filepath)
            return False

        env = _build_media_env()
        _ensure_hdmi_audio_sink(env)

        if not self.is_session_owner(session_id):
            return False

        ok = self._play_vlc(filepath, is_video) if backend == "vlc" else self._play_mpv(filepath, is_video, env)
        if ok and not self.is_session_owner(session_id):
            return False
        return ok

    def _play_vlc(self, filepath: str, is_video: bool) -> bool:
        if not self._ensure_vlc_worker(show_black=(self.black_screen or is_video)):
            return False

        logger.info("Playing via embedded libvlc (%s): %s", "HDMI video" if is_video else "audio", filepath)
        resp = self._send_vlc_cmd(
            {
                "cmd": "play",
                "file": filepath,
                "video": bool(is_video),
                "volume": self._volume,
                "audio_delay_ms": self._audio_delay_ms,
                "keep_black": bool(self.black_screen),
            },
            timeout=2.0,
        )
        if not resp or not resp.get("ok"):
            logger.error("libvlc play failed: %s", resp)
            return False

        self._playing = True
        deadline = time.monotonic() + 2.5
        while time.monotonic() < deadline:
            if not self.is_running():
                return False
            resp = self._send_vlc_cmd({"cmd": "time"})
            if resp and resp.get("ok") and resp.get("state") in (3, 4):
                return True
            time.sleep(0.03)
        return self._playing

    def _play_mpv(self, filepath: str, is_video: bool, env: Dict[str, str]) -> bool:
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
            f"--audio-delay={self._audio_delay_ms / 1000.0:.3f}",
            f"--input-ipc-server={self._ipc_path}",
        ]

        if is_video:
            cmd.extend(["--fs", "--no-osd-bar", "--osd-level=0", "--cursor-autohide=always"])
            if self.video_output and self.video_output != "auto":
                cmd.append(f"--vo={self.video_output}")
            elif not self._is_windows and not env.get("DISPLAY") and not env.get("WAYLAND_DISPLAY"):
                cmd.extend(["--vo=drm", "--hwdec=auto-safe"])
        else:
            cmd.append("--no-video")

        cmd.append(filepath)

        logger.info("Launching mpv (%s): %s", "HDMI video" if is_video else "audio", filepath)
        self._active_backend = "mpv"
        self._playing = True
        self._proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
        )

        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline:
            if self._proc.poll() is not None:
                logger.error("mpv exited early with code %s", self._proc.returncode)
                self._active_backend = "none"
                self._playing = False
                return False
            if self.get_position_sec() is not None:
                return True
            time.sleep(0.04)

        return self._proc.poll() is None

    def pause(self, paused: bool = True, session_id: Optional[int] = None) -> None:
        if not self.is_session_owner(session_id):
            return
        if self._active_backend == "mpv":
            self._send_mpv_cmd(["set_property", "pause", bool(paused)])
        elif self._active_backend == "vlc":
            self._send_vlc_cmd({"cmd": "pause", "value": bool(paused)})

    def seek(self, seconds: float, session_id: Optional[int] = None) -> None:
        if not self.is_session_owner(session_id):
            return
        pos = max(0.0, float(seconds))
        if self._active_backend == "mpv":
            self._send_mpv_cmd(["seek", pos, "absolute"])
        elif self._active_backend == "vlc":
            self._send_vlc_cmd({"cmd": "seek", "seconds": pos})

    def is_running(self) -> bool:
        if self._active_backend == "vlc":
            return self._playing and self._proc is not None and self._proc.poll() is None
        return self._proc is not None and self._proc.poll() is None

    def stop(self, session_id: Optional[int] = None) -> None:
        """Stop active media playback while keeping the HDMI black screen up if enabled.

        When `session_id` is supplied, only stops playback if that session still owns the player
        (preventing slow superseded background workers from killing a newly started show!).
        """
        if session_id is not None:
            if not self.is_session_owner(session_id):
                return
        else:
            # Explicit global stop invalidates any in-flight launch workers
            self.claim_session()
        self._stop_unlocked_or_owned(session_id=session_id)

    def _stop_unlocked_or_owned(self, session_id: Optional[int] = None) -> None:
        if session_id is not None and not self.is_session_owner(session_id):
            return
        self._playing = False
        if self._active_backend == "vlc":
            if self._proc is not None and self._proc.poll() is None:
                self._send_vlc_cmd({"cmd": "stop", "keep_black": bool(self.black_screen)}, timeout=1.5)
            return

        with self._lock:
            if session_id is not None and int(session_id) != self._active_session_id:
                return
            if self._proc is not None:
                try:
                    self._send_mpv_cmd_unlocked(["quit"])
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

            self._active_backend = "none"
            if self._ipc_path and not self._is_windows and os.path.exists(self._ipc_path):
                try:
                    os.unlink(self._ipc_path)
                except OSError:
                    pass
            self._ipc_path = ""

    def shutdown(self) -> None:
        """Fully terminate the persistent HDMI player & close the black screen on server exit."""
        self._playing = False
        with self._lock:
            proc = self._proc
            backend = self._active_backend
            self._proc = None
            self._active_backend = "none"

        if proc is not None and proc.poll() is None:
            try:
                if backend == "vlc" and proc.stdin is not None:
                    proc.stdin.write(json.dumps({"cmd": "quit"}) + "\n")
                    proc.stdin.flush()
            except Exception:
                pass
            try:
                proc.wait(timeout=1.5)
            except subprocess.TimeoutExpired:
                proc.terminate()
                try:
                    proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
            for pipe in (proc.stdin, proc.stdout):
                if pipe is not None:
                    try:
                        pipe.close()
                    except OSError:
                        pass

    def get_position_sec(self) -> Optional[float]:
        if self._active_backend == "mpv":
            resp = self._send_mpv_cmd(["get_property", "playback-time"])
            if resp and resp.get("error") == "success" and isinstance(resp.get("data"), (int, float)):
                return float(resp["data"])
            return None
        if self._active_backend == "vlc":
            if not self._playing:
                return None
            resp = self._send_vlc_cmd({"cmd": "time"})
            if not resp or not resp.get("ok"):
                return None
            state = resp.get("state")
            if state in (5, 6, 7):  # Stopped / Ended / Error
                self._playing = False
                return None
            # Only report a position once libvlc has emitted a real clock edge (t_ms > 0),
            # never the frozen 0 ms startup placeholder that lasts ~450 ms!
            if resp.get("edge_locked") and isinstance(resp.get("time_sec"), (int, float)):
                return float(resp["time_sec"])
            return None
        return None

    def get_playback_info(self) -> Dict[str, Any]:
        """Return `{position_sec, duration_sec, ended}` for standalone audio/video playback."""
        if self._active_backend == "mpv":
            if self._proc is None or self._proc.poll() is not None:
                self._playing = False
                return {"position_sec": None, "duration_sec": None, "ended": True}
            pos_r = self._send_mpv_cmd(["get_property", "playback-time"])
            dur_r = self._send_mpv_cmd(["get_property", "duration"])
            eof_r = self._send_mpv_cmd(["get_property", "eof-reached"])
            pos = float(pos_r["data"]) if (pos_r and pos_r.get("error") == "success" and isinstance(pos_r.get("data"), (int, float))) else None
            dur = float(dur_r["data"]) if (dur_r and dur_r.get("error") == "success" and isinstance(dur_r.get("data"), (int, float))) else None
            ended = bool(eof_r and eof_r.get("error") == "success" and eof_r.get("data") is True)
            if ended:
                self._playing = False
            return {"position_sec": pos, "duration_sec": dur, "ended": ended}
        if self._active_backend == "vlc":
            if not self._playing:
                return {"position_sec": None, "duration_sec": None, "ended": True}
            resp = self._send_vlc_cmd({"cmd": "time"})
            if not resp or not resp.get("ok"):
                return {"position_sec": None, "duration_sec": None, "ended": False}
            state = resp.get("state")
            if state in (5, 6, 7):  # Stopped / Ended / Error
                self._playing = False
                return {"position_sec": None, "duration_sec": None, "ended": True}
            pos = float(resp["time_sec"]) if isinstance(resp.get("time_sec"), (int, float)) else None
            dur = float(resp["duration_sec"]) if isinstance(resp.get("duration_sec"), (int, float)) else None
            return {"position_sec": pos, "duration_sec": dur, "ended": False}
        return {"position_sec": None, "duration_sec": None, "ended": True}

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
    # Persistent libvlc daemon JSON-over-pipe transport
    # ------------------------------------------------------------------
    def _send_vlc_cmd(self, payload: dict[str, Any], timeout: float = 0.5) -> Optional[dict[str, Any]]:
        with self._lock:
            proc = self._proc
            if proc is None or proc.poll() is not None or proc.stdin is None or proc.stdout is None:
                return None
            try:
                proc.stdin.write(json.dumps(payload) + "\n")
                proc.stdin.flush()
                if not self._is_windows:
                    ready, _, _ = select.select([proc.stdout], [], [], timeout)
                    if not ready:
                        return None
                line = proc.stdout.readline()
                if not line:
                    return None
                return json.loads(line)
            except (OSError, ValueError):
                return None


# ----------------------------------------------------------------------
# Persistent Custom Fullscreen Black Screen + Embedded libvlc Player Daemon
# ----------------------------------------------------------------------
def _load_libvlc(libvlc_path: str):
    lib = ctypes.CDLL(libvlc_path)
    lib.libvlc_new.argtypes = [ctypes.c_int, ctypes.POINTER(ctypes.c_char_p)]
    lib.libvlc_new.restype = ctypes.c_void_p
    lib.libvlc_release.argtypes = [ctypes.c_void_p]
    lib.libvlc_media_new_path.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
    lib.libvlc_media_new_path.restype = ctypes.c_void_p
    lib.libvlc_media_add_option.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
    lib.libvlc_media_release.argtypes = [ctypes.c_void_p]
    lib.libvlc_media_player_new.argtypes = [ctypes.c_void_p]
    lib.libvlc_media_player_new.restype = ctypes.c_void_p
    lib.libvlc_media_player_set_media.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    lib.libvlc_media_player_release.argtypes = [ctypes.c_void_p]
    lib.libvlc_media_player_play.argtypes = [ctypes.c_void_p]
    lib.libvlc_media_player_play.restype = ctypes.c_int
    lib.libvlc_media_player_stop.argtypes = [ctypes.c_void_p]
    lib.libvlc_media_player_set_pause.argtypes = [ctypes.c_void_p, ctypes.c_int]
    lib.libvlc_media_player_get_time.argtypes = [ctypes.c_void_p]
    lib.libvlc_media_player_get_time.restype = ctypes.c_int64
    if hasattr(lib, "libvlc_media_player_get_length"):
        lib.libvlc_media_player_get_length.argtypes = [ctypes.c_void_p]
        lib.libvlc_media_player_get_length.restype = ctypes.c_int64
    lib.libvlc_media_player_set_time.argtypes = [ctypes.c_void_p, ctypes.c_int64]
    lib.libvlc_media_player_get_state.argtypes = [ctypes.c_void_p]
    lib.libvlc_media_player_get_state.restype = ctypes.c_int
    lib.libvlc_audio_set_volume.argtypes = [ctypes.c_void_p, ctypes.c_int]
    lib.libvlc_audio_set_volume.restype = ctypes.c_int
    if hasattr(lib, "libvlc_audio_set_mute"):
        lib.libvlc_audio_set_mute.argtypes = [ctypes.c_void_p, ctypes.c_int]
    lib.libvlc_audio_set_delay.argtypes = [ctypes.c_void_p, ctypes.c_int64]
    lib.libvlc_audio_set_delay.restype = ctypes.c_int
    lib.libvlc_media_player_set_xwindow.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    if hasattr(lib, "libvlc_video_set_mouse_input"):
        lib.libvlc_video_set_mouse_input.argtypes = [ctypes.c_void_p, ctypes.c_uint]
    if hasattr(lib, "libvlc_video_set_key_input"):
        lib.libvlc_video_set_key_input.argtypes = [ctypes.c_void_p, ctypes.c_uint]
    return lib


class _X11CursorHider:
    """Applies a 1x1 blank X11 cursor (+ XFixesHideCursor) to the full WM wrapper and child tree."""

    def __init__(self) -> None:
        self._x11 = None
        self._xfixes = None
        self._dpy = None
        self._blank_cursor = 0
        self._blank_cursors: Tuple[int, ...] = ()
        self._cursor_idx = 0
        self._xfixes_hidden: set[int] = set()
        self._err_cb = None
        try:
            x11_name = ctypes.util.find_library("X11") or "libX11.so.6"
            x11 = ctypes.CDLL(x11_name)
            x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
            x11.XOpenDisplay.restype = ctypes.c_void_p
            x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
            x11.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
            x11.XDefaultRootWindow.restype = ctypes.c_ulong
            x11.XCreateBitmapFromData.argtypes = [
                ctypes.c_void_p, ctypes.c_ulong, ctypes.c_char_p, ctypes.c_uint, ctypes.c_uint
            ]
            x11.XCreateBitmapFromData.restype = ctypes.c_ulong
            x11.XCreatePixmapCursor.argtypes = [
                ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong,
                ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint,
            ]
            x11.XCreatePixmapCursor.restype = ctypes.c_ulong
            x11.XFreePixmap.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
            if hasattr(x11, "XFreeCursor"):
                x11.XFreeCursor.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
            x11.XDefineCursor.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong]
            x11.XQueryTree.argtypes = [
                ctypes.c_void_p, ctypes.c_ulong,
                ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_ulong),
                ctypes.POINTER(ctypes.POINTER(ctypes.c_ulong)), ctypes.POINTER(ctypes.c_uint),
            ]
            x11.XQueryTree.restype = ctypes.c_int
            x11.XFree.argtypes = [ctypes.c_void_p]
            x11.XFlush.argtypes = [ctypes.c_void_p]

            err_cb_type = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p)
            x11.XSetErrorHandler.argtypes = [err_cb_type]
            x11.XSetErrorHandler.restype = ctypes.c_void_p
            self._err_cb = err_cb_type(lambda _d, _e: 0)
            x11.XSetErrorHandler(self._err_cb)

            dpy = x11.XOpenDisplay(None)
            if not dpy:
                return
            root_win = x11.XDefaultRootWindow(dpy)
            pm = x11.XCreateBitmapFromData(dpy, root_win, b"\x00", 1, 1)
            xcolor = ctypes.create_string_buffer(16)  # Zeroed XColor struct
            # Keep two distinct 1x1 transparent cursor handles so alternating them
            # advances the X11 cursor serial and forces XWayland to re-send a hidden cursor.
            c0 = int(x11.XCreatePixmapCursor(dpy, pm, pm, xcolor, xcolor, 0, 0))
            c1 = int(x11.XCreatePixmapCursor(dpy, pm, pm, xcolor, xcolor, 0, 0))
            x11.XFreePixmap(dpy, pm)

            self._x11 = x11
            self._dpy = dpy
            self._blank_cursor = c0
            self._blank_cursors = tuple(c for c in (c0, c1) if c)

            try:
                xf_name = ctypes.util.find_library("Xfixes") or "libXfixes.so.3"
                xf = ctypes.CDLL(xf_name)
                xf.XFixesHideCursor.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
                self._xfixes = xf
            except Exception:
                self._xfixes = None
        except Exception:
            self._x11 = None
            self._dpy = None

    def _top_wrapper(self, win_id: int) -> int:
        """Climb X11 ancestors to the outer WM/Tk wrapper (direct child of root)."""
        cur = int(win_id)
        seen: set[int] = set()
        while cur > 0 and cur not in seen:
            seen.add(cur)
            r_win = ctypes.c_ulong(0)
            p_win = ctypes.c_ulong(0)
            children = ctypes.POINTER(ctypes.c_ulong)()
            n_children = ctypes.c_uint(0)
            if not self._x11.XQueryTree(
                self._dpy, cur, ctypes.byref(r_win), ctypes.byref(p_win),
                ctypes.byref(children), ctypes.byref(n_children),
            ):
                break
            if children:
                self._x11.XFree(children)
            parent = int(p_win.value)
            root = int(r_win.value)
            if parent <= 0 or parent == root or parent == cur:
                break
            cur = parent
        return cur

    def hide_tree(self, win_id: int, force_refresh: bool = False) -> None:
        if not self._x11 or not self._dpy or not win_id:
            return
        try:
            if force_refresh and len(self._blank_cursors) > 1:
                self._cursor_idx ^= 1
            cursor = self._blank_cursors[self._cursor_idx] if self._blank_cursors else self._blank_cursor
            if not cursor:
                return
            top = self._top_wrapper(int(win_id))
            stack = [top]
            visited: set[int] = set()
            while stack:
                w = stack.pop()
                if w in visited or w <= 0:
                    continue
                visited.add(w)
                self._x11.XDefineCursor(self._dpy, w, cursor)
                if self._xfixes is not None and w not in self._xfixes_hidden:
                    self._xfixes.XFixesHideCursor(self._dpy, w)
                    self._xfixes_hidden.add(w)
                r_win = ctypes.c_ulong(0)
                p_win = ctypes.c_ulong(0)
                children = ctypes.POINTER(ctypes.c_ulong)()
                n_children = ctypes.c_uint(0)
                if self._x11.XQueryTree(
                    self._dpy, w, ctypes.byref(r_win), ctypes.byref(p_win),
                    ctypes.byref(children), ctypes.byref(n_children),
                ):
                    for i in range(n_children.value):
                        stack.append(int(children[i]))
                    if children:
                        self._x11.XFree(children)
            if self._xfixes_hidden:
                self._xfixes_hidden.intersection_update(visited)
            self._x11.XFlush(self._dpy)
        except Exception:
            pass

    def close(self) -> None:
        if self._x11 and self._dpy:
            try:
                if hasattr(self._x11, "XFreeCursor"):
                    for c in self._blank_cursors:
                        if c:
                            self._x11.XFreeCursor(self._dpy, c)
                self._x11.XCloseDisplay(self._dpy)
            except Exception:
                pass
            self._dpy = None
            self._blank_cursor = 0
            self._blank_cursors = ()
            self._xfixes_hidden.clear()


def _run_vlc_daemon(libvlc_path: str, volume: int, show_black: bool, headless: bool) -> int:
    # Reserve private JSON reply channel on duplicated stdout fd so no C-level output
    # from libvlc/PipeWire/ALSA/X11 can ever corrupt the JSON protocol stream.
    comm_fd = os.dup(1)
    comm_out = os.fdopen(comm_fd, "w", buffering=1, encoding="utf-8")
    devnull_fd = os.open(os.devnull, os.O_WRONLY)
    os.dup2(devnull_fd, 1)
    os.dup2(devnull_fd, 2)
    os.close(devnull_fd)

    def reply(obj: dict[str, Any]) -> None:
        try:
            comm_out.write(json.dumps(obj) + "\n")
            comm_out.flush()
        except OSError:
            pass

    try:
        lib = _load_libvlc(libvlc_path)
    except OSError as exc:
        reply({"ok": False, "error": str(exc)})
        return 1

    # Initialize fullscreen pure-black Tk window if a display is present
    root = None
    video_frame = None
    screen_visible = False
    cursor_hider: Optional[_X11CursorHider] = None
    last_cursor_hide_mono = 0.0
    last_cursor_refresh_mono = 0.0
    cursor_burst_until = 0.0

    def hide_cursor(force_refresh: bool = False) -> None:
        nonlocal last_cursor_hide_mono, last_cursor_refresh_mono
        if cursor_hider is None or root is None:
            return
        try:
            wid = int(root.winfo_id())
        except Exception:
            return
        now_m = time.monotonic()
        cursor_hider.hide_tree(wid, force_refresh=force_refresh)
        last_cursor_hide_mono = now_m
        if force_refresh:
            last_cursor_refresh_mono = now_m

    def _on_cursor_event(force_refresh: bool = False) -> None:
        if not screen_visible:
            return
        if not force_refresh and (time.monotonic() - last_cursor_hide_mono) < 0.05:
            return
        hide_cursor(force_refresh=force_refresh)

    if not headless:
        try:
            import tkinter as tk

            root = tk.Tk()
            root.withdraw()
            root.title("TetraLED Display")
            root.configure(bg="#000000", cursor="none", highlightthickness=0, bd=0)
            root.attributes("-fullscreen", True)
            video_frame = tk.Frame(root, bg="#000000", cursor="none", highlightthickness=0, bd=0)
            video_frame.pack(fill="both", expand=True)

            # Pressing Escape locally on a Pi keyboard hides the black screen safely
            def _on_escape(_evt=None):
                nonlocal screen_visible
                if root is not None:
                    root.withdraw()
                    screen_visible = False

            root.bind("<Escape>", _on_escape)
            root.bind("<Map>", lambda _e: _on_cursor_event(True))
            root.bind("<Enter>", lambda _e: _on_cursor_event(True))
            root.bind("<FocusIn>", lambda _e: _on_cursor_event(True))
            root.bind("<Motion>", lambda _e: _on_cursor_event(False))
            video_frame.bind("<Map>", lambda _e: _on_cursor_event(True))
            video_frame.bind("<Enter>", lambda _e: _on_cursor_event(True))

            # Create cursor hider before mapping so the outer wrapper is blank immediately
            cursor_hider = _X11CursorHider()
            root.update_idletasks()
            hide_cursor(force_refresh=True)
            if show_black:
                root.deiconify()
                root.attributes("-fullscreen", True)
                root.update()
                screen_visible = True
                cursor_burst_until = time.monotonic() + 2.0
                hide_cursor(force_refresh=True)
            else:
                root.withdraw()
                screen_visible = False
        except Exception:
            if cursor_hider is not None:
                cursor_hider.close()
                cursor_hider = None
            root = None
            video_frame = None

    def recreate_black_frame() -> Optional[int]:
        """Destroy & recreate inner pure-black frame so no stale video frame ever lingers."""
        nonlocal video_frame
        if root is None:
            return None
        import tkinter as tk

        if video_frame is not None:
            try:
                video_frame.destroy()
            except Exception:
                pass
        video_frame = tk.Frame(root, bg="#000000", cursor="none", highlightthickness=0, bd=0)
        video_frame.pack(fill="both", expand=True)
        video_frame.bind("<Map>", lambda _e: _on_cursor_event(True))
        video_frame.bind("<Enter>", lambda _e: _on_cursor_event(True))
        root.update()
        if screen_visible:
            hide_cursor(force_refresh=True)
        return int(video_frame.winfo_id())

    def set_screen_visible(vis: bool) -> None:
        nonlocal screen_visible, cursor_burst_until
        if root is None:
            return
        if vis:
            was_visible = screen_visible
            if not was_visible:
                root.deiconify()
                root.attributes("-fullscreen", True)
                root.lift()
            else:
                try:
                    if not bool(root.attributes("-fullscreen")):
                        root.attributes("-fullscreen", True)
                except Exception:
                    root.attributes("-fullscreen", True)
            root.update()
            screen_visible = True
            if not was_visible:
                cursor_burst_until = max(cursor_burst_until, time.monotonic() + 2.0)
            hide_cursor(force_refresh=True)
        else:
            root.withdraw()
            root.update()
            screen_visible = False

    vlc_args = [
        b"--no-osd",
        b"--no-video-title-show",
        b"--no-video-deco",
        b"--no-mouse-events",
        b"--no-keyboard-events",
        b"--mouse-hide-timeout=1",
        b"--quiet",
    ]
    if root is None:
        vlc_args.extend([b"--no-video", b"--no-xlib"])
    arr = (ctypes.c_char_p * len(vlc_args))(*vlc_args)
    inst = lib.libvlc_new(len(vlc_args), arr)
    if not inst:
        return 2

    mp = lib.libvlc_media_player_new(inst)
    if not mp:
        lib.libvlc_release(inst)
        return 3

    if hasattr(lib, "libvlc_video_set_mouse_input"):
        lib.libvlc_video_set_mouse_input(mp, 0)
    if hasattr(lib, "libvlc_video_set_key_input"):
        lib.libvlc_video_set_key_input(mp, 0)
    if hasattr(lib, "libvlc_audio_set_mute"):
        lib.libvlc_audio_set_mute(mp, 0)
    lib.libvlc_audio_set_volume(mp, max(0, min(100, int(volume))))
    if screen_visible:
        hide_cursor(force_refresh=True)

    # Read JSON commands from stdin in a background thread so Tk stays 100% on main thread
    cmd_q: queue.Queue[Optional[dict[str, Any]]] = queue.Queue()

    def _stdin_reader() -> None:
        try:
            for raw_line in sys.stdin:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    cmd_q.put(json.loads(line))
                except json.JSONDecodeError:
                    cmd_q.put({"_bad_json": True})
        finally:
            cmd_q.put(None)

    threading.Thread(target=_stdin_reader, daemon=True).start()

    keep_black_after_stop = bool(show_black)
    active_video = False
    is_playing_media = False
    desired_audio_delay_us = 0
    audio_delay_applied = True
    # Edge-interpolated libvlc clock (eliminates libvlc's ~500 ms get_time() staircase!)
    last_vlc_ms = -1
    vlc_edge_ms = -1
    vlc_edge_mono = 0.0
    vlc_paused_sec: Optional[float] = None
    should_quit = False

    def reset_vlc_clock() -> None:
        nonlocal last_vlc_ms, vlc_edge_ms, vlc_edge_mono, vlc_paused_sec
        last_vlc_ms = -1
        vlc_edge_ms = -1
        vlc_edge_mono = 0.0
        vlc_paused_sec = None

    def sample_vlc_clock() -> Tuple[int, Optional[float], bool]:
        """Poll libvlc state/time and interpolate continuously from exact staircase edges."""
        nonlocal last_vlc_ms, vlc_edge_ms, vlc_edge_mono, vlc_paused_sec
        st_now = int(lib.libvlc_media_player_get_state(mp))
        t_ms = int(lib.libvlc_media_player_get_time(mp))
        now_m = time.monotonic()

        if st_now == 3:  # Playing
            if vlc_paused_sec is not None:
                # Resumed from pause: re-anchor monotonic reference until next edge
                vlc_edge_ms = int(round(vlc_paused_sec * 1000.0))
                vlc_edge_mono = now_m
                vlc_paused_sec = None
            if t_ms > 0 and t_ms != last_vlc_ms:
                # Exact libvlc staircase edge detected (~2-5 ms precision!)
                vlc_edge_ms = t_ms
                vlc_edge_mono = now_m
                last_vlc_ms = t_ms
            if vlc_edge_ms > 0:
                return st_now, (vlc_edge_ms / 1000.0) + max(0.0, now_m - vlc_edge_mono), True
            return st_now, (t_ms / 1000.0 if t_ms >= 0 else None), False

        if st_now == 4:  # Paused
            if vlc_paused_sec is None and vlc_edge_ms > 0:
                vlc_paused_sec = (vlc_edge_ms / 1000.0) + max(0.0, now_m - vlc_edge_mono)
            if vlc_paused_sec is not None:
                return st_now, vlc_paused_sec, True
            return st_now, (t_ms / 1000.0 if t_ms >= 0 else None), (t_ms > 0)

        return st_now, None, False

    def handle_cmd(req: Optional[dict[str, Any]]) -> None:
        nonlocal should_quit, keep_black_after_stop, active_video, is_playing_media
        nonlocal desired_audio_delay_us, audio_delay_applied, cursor_burst_until
        if req is None:
            should_quit = True
            return
        if req.get("_bad_json"):
            reply({"ok": False, "error": "bad json"})
            return

        cmd = req.get("cmd")
        if cmd == "ping":
            reply({"ok": True, "screen_visible": screen_visible})
        elif cmd == "set_screen":
            vis = bool(req.get("visible", True))
            keep_black_after_stop = vis
            if not active_video:
                set_screen_visible(vis)
            reply({"ok": True})
        elif cmd == "play":
            filepath = str(req.get("file", ""))
            is_video = bool(req.get("video", False))
            vol = max(0, min(100, int(req.get("volume", volume))))
            desired_audio_delay_us = max(-2000, min(2000, int(req.get("audio_delay_ms", 0)))) * 1000
            audio_delay_applied = (desired_audio_delay_us == 0)
            keep_black_after_stop = bool(req.get("keep_black", keep_black_after_stop))

            lib.libvlc_media_player_stop(mp)
            reset_vlc_clock()
            xid = recreate_black_frame()
            if is_video and root is not None:
                set_screen_visible(True)
                if xid:
                    lib.libvlc_media_player_set_xwindow(mp, xid)
            else:
                set_screen_visible(keep_black_after_stop)
                if root is not None:
                    lib.libvlc_media_player_set_xwindow(mp, 0)

            media = lib.libvlc_media_new_path(inst, os.fsencode(filepath))
            if not media:
                reply({"ok": False, "error": "media_new_path failed"})
                return
            if not is_video:
                # Prevent embedded MP3 album art from ever showing on the black HDMI screen
                lib.libvlc_media_add_option(media, b":no-video")
            lib.libvlc_media_player_set_media(mp, media)
            lib.libvlc_media_release(media)
            if hasattr(lib, "libvlc_audio_set_mute"):
                lib.libvlc_audio_set_mute(mp, 0)
            lib.libvlc_audio_set_volume(mp, vol)
            rc = int(lib.libvlc_media_player_play(mp))
            is_playing_media = (rc == 0)
            active_video = (rc == 0) and is_video
            cursor_burst_until = max(cursor_burst_until, time.monotonic() + 3.0)
            if screen_visible:
                hide_cursor(force_refresh=True)
            reply({"ok": rc == 0, "rc": rc})
        elif cmd == "stop":
            keep_black_after_stop = bool(req.get("keep_black", keep_black_after_stop))
            lib.libvlc_media_player_stop(mp)
            reset_vlc_clock()
            is_playing_media = False
            active_video = False
            recreate_black_frame()
            set_screen_visible(keep_black_after_stop)
            reply({"ok": True})
        elif cmd == "time":
            state, smooth_sec, edge_locked = sample_vlc_clock()
            dur_sec = None
            if hasattr(lib, "libvlc_media_player_get_length"):
                try:
                    len_ms = int(lib.libvlc_media_player_get_length(mp))
                    if len_ms > 0:
                        dur_sec = len_ms / 1000.0
                except Exception:
                    dur_sec = None
            if state in (6, 7):  # Ended / Error -> immediately clear video back to black!
                is_playing_media = False
                reset_vlc_clock()
                if active_video:
                    lib.libvlc_media_player_stop(mp)
                    active_video = False
                    recreate_black_frame()
                    set_screen_visible(keep_black_after_stop)
                reply({"ok": True, "time_sec": None, "duration_sec": dur_sec, "state": state, "edge_locked": False})
            elif state in (3, 4) and smooth_sec is not None:
                reply({"ok": True, "time_sec": smooth_sec, "duration_sec": dur_sec, "state": state, "edge_locked": edge_locked})
            else:
                reply({"ok": True, "time_sec": None, "duration_sec": dur_sec, "state": state, "edge_locked": False})
        elif cmd == "pause":
            sample_vlc_clock()
            lib.libvlc_media_player_set_pause(mp, 1 if req.get("value") else 0)
            reply({"ok": True})
        elif cmd == "seek":
            sec = max(0.0, float(req.get("seconds", 0.0)))
            lib.libvlc_media_player_set_time(mp, int(round(sec * 1000.0)))
            reset_vlc_clock()
            if desired_audio_delay_us != 0:
                audio_delay_applied = False
            reply({"ok": True})
        elif cmd == "volume":
            vol = max(0, min(100, int(req.get("value", 100))))
            if hasattr(lib, "libvlc_audio_set_mute"):
                lib.libvlc_audio_set_mute(mp, 0)
            lib.libvlc_audio_set_volume(mp, vol)
            reply({"ok": True})
        elif cmd == "audio_delay":
            desired_audio_delay_us = max(-2000, min(2000, int(req.get("value_ms", 0)))) * 1000
            state = int(lib.libvlc_media_player_get_state(mp))
            if state in (3, 4):
                rc = int(lib.libvlc_audio_set_delay(mp, desired_audio_delay_us))
                audio_delay_applied = (rc == 0)
            else:
                audio_delay_applied = False
            reply({"ok": True, "delay_us": desired_audio_delay_us})
        elif cmd == "quit":
            reply({"ok": True})
            should_quit = True
        else:
            reply({"ok": False, "error": f"unknown cmd {cmd}"})

    try:
        while not should_quit:
            # Poll every 5 ms while playing media so libvlc staircase edges are timestamped to <=5 ms;
            # sleep 25 ms when idle to keep CPU near 0%.
            try:
                req = cmd_q.get(timeout=0.005 if is_playing_media else 0.025)
                handle_cmd(req)
                while not should_quit:
                    try:
                        req2 = cmd_q.get_nowait()
                        handle_cmd(req2)
                    except queue.Empty:
                        break
            except queue.Empty:
                pass

            if is_playing_media:
                st_now, _, _ = sample_vlc_clock()
                # Apply pending audio-vs-video delay as soon as libvlc enters Playing/Paused state
                if not audio_delay_applied and st_now in (3, 4):
                    if int(lib.libvlc_audio_set_delay(mp, desired_audio_delay_us)) == 0:
                        audio_delay_applied = True
                # Auto-return to pure black if media finished naturally
                if st_now in (6, 7):
                    is_playing_media = False
                    reset_vlc_clock()
                    if active_video:
                        lib.libvlc_media_player_stop(mp)
                        active_video = False
                        recreate_black_frame()
                        set_screen_visible(keep_black_after_stop)

            # Keep cursor hidden across the WM wrapper, root, and any libvlc child windows
            # whenever the fullscreen display is visible (video, audio-only, or idle black).
            if screen_visible and cursor_hider is not None and root is not None:
                now_c = time.monotonic()
                in_burst = now_c < cursor_burst_until
                interval = 0.05 if in_burst else 0.5
                if now_c - last_cursor_hide_mono >= interval:
                    need_refresh = in_burst or (now_c - last_cursor_refresh_mono >= 1.0)
                    hide_cursor(force_refresh=need_refresh)

            if root is not None:
                try:
                    root.update()
                except Exception:
                    root = None
    finally:
        if cursor_hider is not None:
            cursor_hider.close()
        lib.libvlc_media_player_stop(mp)
        lib.libvlc_media_player_release(mp)
        lib.libvlc_release(inst)
        if root is not None:
            try:
                root.destroy()
            except Exception:
                pass
        try:
            comm_out.close()
        except OSError:
            pass

    return 0


def _main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--vlc-daemon", action="store_true")
    parser.add_argument("--libvlc", default="libvlc.so.5")
    parser.add_argument("--volume", type=int, default=100)
    parser.add_argument("--show-black", action="store_true")
    parser.add_argument("--headless", action="store_true")
    args = parser.parse_args()
    if args.vlc_daemon:
        raise SystemExit(_run_vlc_daemon(args.libvlc, args.volume, args.show_black, args.headless))


if __name__ == "__main__":
    _main()
