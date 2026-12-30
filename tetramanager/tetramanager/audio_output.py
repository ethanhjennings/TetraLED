"""PipeWire audio output routing, Bluetooth A2DP speaker management, and exact A/V sync calibration.

Designed for Raspberry Pi OS (PipeWire + WirePlumber + BlueZ 5) with graceful degradation on
non-Linux or headless hosts:
- Lists all PipeWire `Audio/Sink` nodes (HDMI, analog/USB, Bluetooth A2DP), identifies the active
  default sink, and switches output live via `wpctl set-default`.
- Manages generic Bluetooth A2DP speakers (scan, pair, trust, connect, disconnect, forget) via
  `bluetoothctl` with strict MAC validation and zero shell execution.
- Extracts PipeWire BlueZ5 codec and AVDTP 1.3 Delay Reporting latency when supported by the
  speaker, and maintains per-output calibrated latency profiles (`AudioOutputProfile`) so switching
  between HDMI and any Bluetooth speaker automatically restores exact LED + Hue + HDMI video sync.
- Generates a deterministic 48 kHz 1 Hz metronome click WAV for the built-in Click + LED Flash
  live sync calibrator, plus a brief silent A2DP pre-wake pulse to eliminate cold-start audio lag.
"""

from __future__ import annotations

import json
import logging
import math
import os
import platform
import re
import shutil
import struct
import subprocess
import tempfile
import threading
import time
import wave
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Tuple

from .media_player import _build_media_env
from .models import AppConfig, AudioOutputProfile

if TYPE_CHECKING:
    from .engine.core import ShowEngine

logger = logging.getLogger(__name__)

MAC_RE = re.compile(r"^([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}$")
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\r")
BLUEZ_NODE_MAC_RE = re.compile(r"bluez_output\.([0-9A-Fa-f]{2}(?:_[0-9A-Fa-f]{2}){5})")

# Typical end-to-end acoustic latency hints (ms) when a speaker omits AVDTP Delay Reporting.
CODEC_ESTIMATED_LATENCY_MS: Dict[str, int] = {
    "aptx_ll": 45,
    "aptx-ll": 45,
    "faststream": 50,
    "lc3": 60,
    "opus_05": 90,
    "opus_g": 90,
    "opus": 90,
    "aptx": 135,
    "aptx_hd": 165,
    "aptx-hd": 165,
    "sbc": 185,
    "sbc_xq": 195,
    "sbc-xq": 195,
    "aac": 210,
    "ldac": 225,
}

# Standard Bluetooth Audio Sink / A2DP / Headset service UUID prefixes
AUDIO_UUID_PREFIXES = (
    "0000110b",  # Audio Sink (A2DP)
    "00001108",  # Headset
    "0000111e",  # Handsfree
    "0000110d",  # Advanced Audio Distribution
)
AUDIO_ICON_NAMES = {
    "audio-card",
    "audio-headphones",
    "audio-headset",
    "audio-speakers",
    "audio-speaker",
}


def normalize_mac(mac: str) -> str:
    """Validate and normalize a Bluetooth MAC address to uppercase colon notation."""
    cleaned = str(mac or "").strip().replace("-", ":").replace("_", ":").upper()
    if not MAC_RE.match(cleaned):
        raise ValueError(f"Invalid Bluetooth MAC address: {mac!r}")
    return cleaned


def strip_ansi(text: str) -> str:
    return ANSI_RE.sub("", text or "")


def sink_key_for_node(node_name: str, mac: str = "") -> str:
    """Compute a stable cross-reconnect profile key for a PipeWire audio sink."""
    if mac:
        try:
            return f"bt:{normalize_mac(mac)}"
        except ValueError:
            pass
    m = BLUEZ_NODE_MAC_RE.search(str(node_name or ""))
    if m:
        return f"bt:{m.group(1).replace('_', ':').upper()}"
    return str(node_name or "").strip()


def _extract_node_latency_ms(info: Dict[str, Any], props: Dict[str, Any]) -> Optional[int]:
    """Extract reported sink latency in ms from PipeWire node params/props (incl. BlueZ AVDTP delay)."""
    # 1. Explicit internal latency prop (nanoseconds)
    for key in ("latency.internal.ns", "api.bluez5.latency.ns"):
        val = props.get(key)
        if val is not None:
            try:
                ns = float(val)
                if ns > 0:
                    return int(round(ns / 1_000_000.0))
            except (TypeError, ValueError):
                pass

    # 2. AVDTP delay prop (some PipeWire versions expose 1/10 ms or ms)
    if props.get("api.bluez5.delay") is not None:
        try:
            d = float(props["api.bluez5.delay"])
            if d > 0:
                return int(round(d / 10.0)) if d > 2000 else int(round(d))
        except (TypeError, ValueError):
            pass

    params = info.get("params") or {}
    if not isinstance(params, dict):
        return None

    best_ns = 0.0
    # 3. ProcessLatency param (PipeWire BlueZ5 publishes AVDTP Delay Reporting here!)
    for entry in params.get("ProcessLatency") or []:
        if not isinstance(entry, dict):
            continue
        for k in ("ns", "minNs", "maxNs"):
            v = entry.get(k)
            if isinstance(v, (int, float)) and v > best_ns:
                best_ns = float(v)

    # 4. Latency param (fallback if ProcessLatency absent)
    if best_ns <= 0:
        for entry in params.get("Latency") or []:
            if not isinstance(entry, dict):
                continue
            direction = str(entry.get("direction", "")).lower()
            if direction and direction not in ("input", "playback", "output"):
                continue
            for k in ("maxNs", "minNs"):
                v = entry.get(k)
                if isinstance(v, (int, float)) and v > best_ns:
                    best_ns = float(v)

    if best_ns >= 1_000_000.0:  # >= 1 ms
        return int(round(best_ns / 1_000_000.0))
    return None


def parse_pw_dump_sinks(raw_json: str) -> Tuple[List[Dict[str, Any]], str]:
    """Parse `pw-dump` JSON output into `(sinks, default_sink_name)`."""
    try:
        objs = json.loads(raw_json or "[]")
    except Exception:
        return [], ""
    if not isinstance(objs, list):
        return [], ""

    default_sink_name = ""
    devices_by_id: Dict[int, Dict[str, Any]] = {}

    for obj in objs:
        if not isinstance(obj, dict):
            continue
        otype = str(obj.get("type") or "")
        info = obj.get("info") or {}
        if otype == "PipeWire:Interface:Metadata":
            props = info.get("props") or obj.get("props") or {}
            if props.get("metadata.name") == "default":
                for md in obj.get("metadata") or []:
                    if not isinstance(md, dict):
                        continue
                    if md.get("key") == "default.audio.sink":
                        val = md.get("value")
                        if isinstance(val, dict) and val.get("name"):
                            default_sink_name = str(val["name"])
                        elif isinstance(val, str):
                            try:
                                parsed = json.loads(val)
                                if isinstance(parsed, dict) and parsed.get("name"):
                                    default_sink_name = str(parsed["name"])
                            except Exception:
                                default_sink_name = val
        elif otype == "PipeWire:Interface:Device":
            try:
                dev_id = int(obj.get("id", -1))
            except (TypeError, ValueError):
                dev_id = -1
            if dev_id >= 0:
                devices_by_id[dev_id] = info.get("props") or {}

    sinks: List[Dict[str, Any]] = []
    for obj in objs:
        if not isinstance(obj, dict):
            continue
        if str(obj.get("type") or "") != "PipeWire:Interface:Node":
            continue
        info = obj.get("info") or {}
        props = info.get("props") or {}
        if str(props.get("media.class") or "") != "Audio/Sink":
            continue

        node_id = int(obj.get("id", 0))
        node_name = str(props.get("node.name") or "")
        if not node_name:
            continue
        desc = str(
            props.get("node.description")
            or props.get("device.description")
            or props.get("node.nick")
            or node_name
        )
        device_api = str(props.get("device.api") or "").lower()
        dev_props = {}
        try:
            dev_id = int(props.get("device.id", -1))
            dev_props = devices_by_id.get(dev_id, {})
        except (TypeError, ValueError):
            pass

        raw_mac = str(
            props.get("api.bluez5.address")
            or dev_props.get("api.bluez5.address")
            or ""
        ).strip()
        is_bt = (
            device_api == "bluez5"
            or node_name.startswith("bluez_output.")
            or bool(raw_mac)
        )
        mac = ""
        if raw_mac:
            try:
                mac = normalize_mac(raw_mac)
            except ValueError:
                mac = ""
        if not mac and is_bt:
            m = BLUEZ_NODE_MAC_RE.search(node_name)
            if m:
                mac = m.group(1).replace("_", ":").upper()

        codec = str(
            props.get("api.bluez5.codec")
            or dev_props.get("api.bluez5.codec")
            or ""
        ).strip().lower()
        bt_profile = str(
            props.get("api.bluez5.profile")
            or dev_props.get("api.bluez5.profile")
            or ""
        ).strip()
        skey = sink_key_for_node(node_name, mac=mac)
        reported_ms = _extract_node_latency_ms(info, props)
        if reported_ms is not None and reported_ms > 0:
            est_ms = reported_ms
        elif is_bt:
            est_ms = CODEC_ESTIMATED_LATENCY_MS.get(codec, 185)
        else:
            est_ms = 0

        sinks.append(
            {
                "id": node_id,
                "node_name": node_name,
                "sink_key": skey,
                "name": desc,
                "device_api": device_api or ("bluez5" if is_bt else "alsa"),
                "is_bluetooth": is_bt,
                "is_hdmi": ("hdmi" in node_name.lower()) or ("hdmi" in desc.lower()),
                "mac": mac,
                "codec": codec,
                "profile": bt_profile,
                "state": str(info.get("state") or "idle"),
                "is_default": (node_name == default_sink_name),
                "reported_latency_ms": reported_ms,
                "estimated_latency_ms": est_ms,
            }
        )

    # If metadata didn't name a default sink (or named one no longer present), mark first non-dummy sink
    if sinks and not any(s["is_default"] for s in sinks):
        sinks[0]["is_default"] = True
        default_sink_name = sinks[0]["node_name"]

    # Sort: default first, then Bluetooth, then HDMI/other by name
    sinks.sort(key=lambda s: (0 if s["is_default"] else 1, 0 if s["is_bluetooth"] else 1, s["name"].lower()))
    return sinks, default_sink_name


def parse_bluetoothctl_devices(output: str) -> List[Dict[str, str]]:
    """Parse `bluetoothctl devices` output into `[{"mac": ..., "name": ...}]`."""
    found: Dict[str, str] = {}
    for raw_line in strip_ansi(output).splitlines():
        line = raw_line.strip()
        m = re.search(r"\bDevice\s+([0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5})(?:\s+(.*))?$", line)
        if not m:
            continue
        mac = m.group(1).upper()
        name = (m.group(2) or "").strip() or mac
        found[mac] = name
    return [{"mac": k, "name": v} for k, v in found.items()]


def parse_bluetoothctl_info(mac: str, output: str) -> Dict[str, Any]:
    """Parse `bluetoothctl info <MAC>` into structured device properties."""
    clean = strip_ansi(output)
    info: Dict[str, Any] = {
        "mac": mac.upper(),
        "name": mac.upper(),
        "alias": "",
        "paired": False,
        "trusted": False,
        "connected": False,
        "icon": "",
        "rssi": None,
        "battery_pct": None,
        "is_audio": False,
        "uuids": [],
    }
    name_val = ""
    alias_val = ""
    uuids: List[str] = []

    for raw_line in clean.splitlines():
        line = raw_line.strip()
        if line.startswith("Name:"):
            name_val = line.split(":", 1)[1].strip()
        elif line.startswith("Alias:"):
            alias_val = line.split(":", 1)[1].strip()
        elif line.startswith("Paired:"):
            info["paired"] = line.split(":", 1)[1].strip().lower() == "yes"
        elif line.startswith("Trusted:"):
            info["trusted"] = line.split(":", 1)[1].strip().lower() == "yes"
        elif line.startswith("Connected:"):
            info["connected"] = line.split(":", 1)[1].strip().lower() == "yes"
        elif line.startswith("Icon:"):
            info["icon"] = line.split(":", 1)[1].strip().lower()
        elif line.startswith("RSSI:"):
            m = re.search(r"\((-?\d+)\)", line) or re.search(r"(-?\d+)", line)
            if m:
                try:
                    info["rssi"] = int(m.group(1))
                except ValueError:
                    pass
        elif line.startswith("Battery Percentage:"):
            m = re.search(r"\((\d+)\)", line) or re.search(r"(\d+)", line)
            if m:
                try:
                    info["battery_pct"] = max(0, min(100, int(m.group(1))))
                except ValueError:
                    pass
        elif line.startswith("UUID:"):
            m = re.search(r"\(([0-9a-fA-F-]+)\)", line)
            if m:
                uuids.append(m.group(1).lower())
            if "audio sink" in line.lower() or "headset" in line.lower() or "handsfree" in line.lower():
                info["is_audio"] = True
        elif line.startswith("Class:"):
            # Bluetooth Major Device Class bits 12..8 == 0x04 -> Audio/Video
            m = re.search(r"0x([0-9a-fA-F]+)", line)
            if m:
                try:
                    cls_val = int(m.group(1), 16)
                    if ((cls_val >> 8) & 0x1F) == 0x04:
                        info["is_audio"] = True
                except ValueError:
                    pass

    info["uuids"] = uuids
    if info["icon"] in AUDIO_ICON_NAMES or any(u.startswith(AUDIO_UUID_PREFIXES) for u in uuids):
        info["is_audio"] = True
    info["alias"] = alias_val
    info["name"] = name_val or alias_val or mac.upper()
    return info


def generate_sync_click_wav(path: str, duration_sec: int = 60, sample_rate: int = 48000) -> str:
    """Generate a crisp 48 kHz 1 Hz metronome click WAV (exact beats at t=0, 1, 2, ... s)."""
    duration_sec = max(4, min(120, int(duration_sec)))
    if os.path.isfile(path) and os.path.getsize(path) > 44:
        return path

    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    click_samples = int(sample_rate * 0.016)  # 16 ms razor-sharp click
    silent_tail = sample_rate - click_samples

    def _make_click(freq_hz: float, amp: float) -> bytes:
        buf = bytearray(click_samples * 4)  # stereo 16-bit PCM
        for i in range(click_samples):
            t = i / float(sample_rate)
            # Fast attack + exponential decay for crisp acoustic transient (~1 ms edge)
            env = math.exp(-t * 210.0) * (1.0 - math.exp(-t * 2500.0))
            val = int(max(-32767, min(32767, round(math.sin(2.0 * math.pi * freq_hz * t) * amp * env * 32767))))
            struct.pack_into("<hh", buf, i * 4, val, val)
        return bytes(buf)

    click_hi = _make_click(1760.0, 0.92)  # Bar accent (every 4 s)
    click_lo = _make_click(1175.0, 0.78)  # Regular beat (1 Hz)
    silence = bytes(silent_tail * 4)

    tmp = f"{path}.tmp.{os.getpid()}"
    try:
        with wave.open(tmp, "wb") as wf:
            wf.setnchannels(2)
            wf.setsampwidth(2)
            wf.setframerate(sample_rate)
            for sec in range(duration_sec):
                wf.writeframes(click_hi if (sec % 4 == 0) else click_lo)
                wf.writeframes(silence)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass
    return path


def generate_silent_wake_wav(path: str, duration_ms: int = 220, sample_rate: int = 48000) -> str:
    """Generate a tiny silent WAV used to wake a suspended Bluetooth A2DP sink before frame 0."""
    if os.path.isfile(path) and os.path.getsize(path) > 44:
        return path
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    n_samples = max(480, int(sample_rate * (max(50, min(1000, int(duration_ms))) / 1000.0)))
    tmp = f"{path}.tmp.{os.getpid()}"
    try:
        with wave.open(tmp, "wb") as wf:
            wf.setnchannels(2)
            wf.setsampwidth(2)
            wf.setframerate(sample_rate)
            wf.writeframes(bytes(n_samples * 4))
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass
    return path


def compute_audio_sync_offsets(
    profile: Optional[AudioOutputProfile],
    is_video: bool,
) -> Tuple[int, int]:
    """Compute `(extra_led_av_offset_ms, extra_vlc_audio_delay_ms)` for an active output profile.

    - Audio-only (`is_video=False`):
      VLC audio delay is `0`; LEDs shift by `+profile.av_offset_ms` so flashes match the speaker.
    - Music Video (`is_video=True`):
      If `profile.sync_video_to_audio` is True, VLC advances audio by `-profile.av_offset_ms`
      (clamped to `[-2000, 2000]`) so BT speaker audio aligns with the HDMI TV picture, and LEDs
      shift by `profile.av_offset_ms + extra_vlc_audio_delay_ms` (= `0` when unclamped, avoiding
      double-compensation). Otherwise uses `profile.video_audio_delay_ms` directly and keeps LEDs
      aligned to `profile.av_offset_ms + extra_vlc_audio_delay_ms`.
    """
    if profile is None:
        return 0, 0
    speaker_ms = max(-2000, min(2000, int(profile.av_offset_ms)))
    if not is_video:
        return speaker_ms, 0
    raw_vlc_shift = -speaker_ms if bool(profile.sync_video_to_audio) else int(profile.video_audio_delay_ms)
    vlc_shift = max(-2000, min(2000, raw_vlc_shift))
    led_extra = max(-2000, min(2000, speaker_ms + vlc_shift))
    return led_extra, vlc_shift


CmdRunner = Callable[[List[str], float, Optional[str]], Tuple[int, str, str]]


class AudioOutputManager:
    """Manages PipeWire audio sinks, Bluetooth A2DP speakers, and per-speaker A/V sync profiles."""

    def __init__(
        self,
        engine: ShowEngine,
        cmd_runner: Optional[CmdRunner] = None,
    ) -> None:
        self.engine = engine
        self._runner: CmdRunner = cmd_runner or self._default_run_cmd
        self._is_linux = platform.system().lower() == "linux"
        self._has_pw_dump = bool(shutil.which("pw-dump")) if cmd_runner is None else True
        self._has_wpctl = bool(shutil.which("wpctl")) if cmd_runner is None else True
        self._has_bluetoothctl = bool(shutil.which("bluetoothctl")) if cmd_runner is None else True
        self._has_pw_play = bool(shutil.which("pw-play")) if cmd_runner is None else False

        self._lock = threading.Lock()
        self._sinks: List[Dict[str, Any]] = []
        self._active_sink: Optional[Dict[str, Any]] = None
        self._sinks_refreshed_mono: float = 0.0

        self._bt_scan_lock = threading.Lock()
        self._bt_scan_proc: Optional[subprocess.Popen] = None
        self._bt_scan_until_mono: float = 0.0
        self._bt_op_lock = threading.Lock()
        self._last_wake_mono: float = 0.0

        self._click_wav_path = os.path.join(tempfile.gettempdir(), "tetraled_audio_sync_click.wav")
        self._wake_wav_path = os.path.join(tempfile.gettempdir(), "tetraled_bt_wake_silence.wav")

    def _default_run_cmd(
        self,
        args: List[str],
        timeout: float = 5.0,
        stdin_text: Optional[str] = None,
    ) -> Tuple[int, str, str]:
        env = _build_media_env()
        try:
            res = subprocess.run(
                args,
                input=stdin_text,
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
            return int(res.returncode), res.stdout or "", res.stderr or ""
        except subprocess.TimeoutExpired as exc:
            out = exc.stdout.decode("utf-8", errors="ignore") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
            err = exc.stderr.decode("utf-8", errors="ignore") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
            return -1, out, err or "timeout"
        except FileNotFoundError:
            return -2, "", f"command not found: {args[0]}"
        except Exception as exc:
            return -3, "", str(exc)

    @property
    def pipewire_available(self) -> bool:
        return self._has_pw_dump and self._has_wpctl

    @property
    def bluetooth_available(self) -> bool:
        return self._has_bluetoothctl

    # ------------------------------------------------------------------
    # PipeWire Sinks & Per-Output Sync Profile Lookup (Zero Hot-Loop I/O)
    # ------------------------------------------------------------------
    def refresh_sinks(self, force: bool = False) -> List[Dict[str, Any]]:
        """Query PipeWire sinks and refresh cached active output + auto-seeded BT profiles."""
        now_m = time.monotonic()
        with self._lock:
            if (not force) and self._sinks_refreshed_mono > 0 and (now_m - self._sinks_refreshed_mono) < 2.0:
                return [dict(s) for s in self._sinks]

        if not self.pipewire_available:
            with self._lock:
                self._sinks = []
                self._active_sink = None
                self._sinks_refreshed_mono = now_m
            return []

        rc, out, _ = self._runner(["pw-dump"], 3.0, None)
        if rc != 0:
            with self._lock:
                return [dict(s) for s in self._sinks]

        sinks, _ = parse_pw_dump_sinks(out)
        active = next((s for s in sinks if s.get("is_default")), sinks[0] if sinks else None)
        with self._lock:
            self._sinks = sinks
            self._active_sink = dict(active) if active is not None else None
            self._sinks_refreshed_mono = time.monotonic()

        # Auto-seed a default latency profile the first time a Bluetooth sink is seen
        if active is not None and active.get("is_bluetooth"):
            self._ensure_profile_seeded(active)

        return [dict(s) for s in sinks]

    def _ensure_profile_seeded(self, sink: Dict[str, Any]) -> AudioOutputProfile:
        """Ensure an `AudioOutputProfile` exists for `sink` (auto-seeding BT latency once)."""
        skey = str(sink.get("sink_key") or "")
        if not skey:
            return AudioOutputProfile(sink_key="")
        with self.engine._cfg_lock:
            cfg = self.engine.config
            existing = cfg.audio_output_profiles.get(skey)
            reported = sink.get("reported_latency_ms")
            est = int(sink.get("estimated_latency_ms") or 0)
            if existing is not None:
                changed = False
                if sink.get("name") and existing.name != sink["name"]:
                    existing.name = str(sink["name"])
                    changed = True
                if reported is not None and existing.auto_latency_ms != int(reported):
                    existing.auto_latency_ms = int(reported)
                    changed = True
                if changed:
                    self.engine._save_config_obj(cfg)
                return existing.model_copy(deep=True)

            prof = AudioOutputProfile(
                sink_key=skey,
                name=str(sink.get("name") or skey),
                is_bluetooth=bool(sink.get("is_bluetooth")),
                mac=str(sink.get("mac") or ""),
                av_offset_ms=est if sink.get("is_bluetooth") else 0,
                video_audio_delay_ms=0,
                sync_video_to_audio=True,
                auto_latency_ms=int(reported) if reported is not None else (est if sink.get("is_bluetooth") else None),
            )
            cfg.audio_output_profiles[skey] = prof
            self.engine._save_config_obj(cfg)
            return prof.model_copy(deep=True)

    def get_active_sink_cached(self) -> Optional[Dict[str, Any]]:
        """Lock-protected instant read of the active PipeWire sink (safe for real-time loops)."""
        with self._lock:
            return dict(self._active_sink) if self._active_sink is not None else None

    def get_active_profile(self, cfg: Optional[AppConfig] = None) -> Optional[AudioOutputProfile]:
        """Return the active output's `AudioOutputProfile` using cached sink state (no subprocess)."""
        active = self.get_active_sink_cached()
        if active is None:
            return None
        skey = str(active.get("sink_key") or "")
        if not skey:
            return None
        use_cfg = cfg if cfg is not None else self.engine.get_config()
        prof = use_cfg.audio_output_profiles.get(skey)
        if prof is not None:
            return prof
        if active.get("is_bluetooth"):
            return AudioOutputProfile(
                sink_key=skey,
                name=str(active.get("name") or skey),
                is_bluetooth=True,
                mac=str(active.get("mac") or ""),
                av_offset_ms=int(active.get("estimated_latency_ms") or 185),
                sync_video_to_audio=True,
                auto_latency_ms=active.get("reported_latency_ms"),
            )
        return None

    def get_sync_offsets(self, cfg: AppConfig, is_video: bool) -> Tuple[int, int]:
        """Fast O(1) `(extra_led_av_offset_ms, extra_vlc_audio_delay_ms)` for active audio output."""
        prof = self.get_active_profile(cfg)
        return compute_audio_sync_offsets(prof, is_video=is_video)

    def select_sink(self, sink_key_or_id: str, persist: bool = True) -> Dict[str, Any]:
        """Switch PipeWire's default audio sink live by `sink_key`, `node_name`, or numeric `id`."""
        sinks = self.refresh_sinks(force=True)
        query = str(sink_key_or_id or "").strip()
        target = None
        for s in sinks:
            if (
                str(s["id"]) == query
                or s["sink_key"] == query
                or s["node_name"] == query
                or (s.get("mac") and s["mac"].upper() == query.upper())
            ):
                target = s
                break
        if target is None:
            raise KeyError(f"Audio output sink not found: {query}")

        rc, _, err = self._runner(["wpctl", "set-default", str(target["id"])], 3.0, None)
        if rc != 0:
            raise RuntimeError(f"wpctl set-default failed: {err or rc}")
        # Always unmute; only force 100% hardware gain on local HDMI/ALSA sinks (NEVER on
        # Bluetooth speakers, where AVRCP Absolute Volume would blast the speaker to max!).
        self._runner(["wpctl", "set-mute", str(target["id"]), "0"], 2.0, None)
        if not target.get("is_bluetooth"):
            self._runner(["wpctl", "set-volume", str(target["id"]), "1.0"], 2.0, None)

        self.refresh_sinks(force=True)
        prof = self._ensure_profile_seeded(target)
        if persist:
            with self.engine._cfg_lock:
                self.engine.config.preferred_audio_sink = str(target["sink_key"])
                self.engine._save_config_obj(self.engine.config)

        self._apply_live_vlc_audio_delay()
        return {"sink": self.get_active_sink_cached() or target, "profile": prof.model_dump()}

    def _select_hdmi_fallback(self) -> None:
        """Fall back to HDMI (or first non-Bluetooth ALSA sink) when Bluetooth disconnects."""
        sinks = self.refresh_sinks(force=True)
        cand = next((s for s in sinks if s.get("is_hdmi")), None) or next(
            (s for s in sinks if not s.get("is_bluetooth")), None
        )
        if cand is not None and not cand.get("is_default"):
            try:
                self.select_sink(str(cand["id"]), persist=False)
            except Exception as exc:
                logger.debug("HDMI fallback sink switch skipped: %s", exc)

    def update_profile(
        self,
        sink_key: str,
        av_offset_ms: Optional[int] = None,
        video_audio_delay_ms: Optional[int] = None,
        sync_video_to_audio: Optional[bool] = None,
        name: Optional[str] = None,
    ) -> AudioOutputProfile:
        """Create or update a per-output sync latency profile and live-apply to playback."""
        skey = str(sink_key or "").strip()
        if not skey:
            active = self.get_active_sink_cached() or (self.refresh_sinks(force=True) or [None])[0]
            if not active:
                raise ValueError("No audio output sink specified or active")
            skey = str(active["sink_key"])

        with self.engine._cfg_lock:
            cfg = self.engine.config
            prof = cfg.audio_output_profiles.get(skey)
            if prof is None:
                is_bt = skey.startswith("bt:")
                mac = skey[3:] if is_bt else ""
                prof = AudioOutputProfile(
                    sink_key=skey,
                    name=name or skey,
                    is_bluetooth=is_bt,
                    mac=mac,
                )
            if av_offset_ms is not None:
                prof.av_offset_ms = max(-2000, min(2000, int(av_offset_ms)))
            if video_audio_delay_ms is not None:
                prof.video_audio_delay_ms = max(-2000, min(2000, int(video_audio_delay_ms)))
            if sync_video_to_audio is not None:
                prof.sync_video_to_audio = bool(sync_video_to_audio)
            if name is not None and name.strip():
                prof.name = name.strip()
            cfg.audio_output_profiles[skey] = prof
            self.engine._save_config_obj(cfg)
            saved = prof.model_copy(deep=True)

        self._apply_live_vlc_audio_delay()
        return saved

    def _apply_live_vlc_audio_delay(self) -> None:
        """If a video show or standalone video is actively playing, push updated audio-vs-video delay live to VLC."""
        try:
            cfg = self.engine.get_config()
            with self.engine._state_lock:
                show = self.engine._active_show
                in_show = (self.engine._mode == "show") and (show is not None)
                active_media = dict(self.engine._active_media) if self.engine._active_media else None
            if in_show and show is not None and show.media_file:
                is_video = (show.media_type == "video") or (
                    show.media_type == "none" and str(show.media_file).lower().endswith((".mp4", ".mkv", ".mov", ".webm", ".avi", ".m4v"))
                )
                _, extra_vlc = self.get_sync_offsets(cfg, is_video=is_video)
                self.engine.media.set_audio_delay_ms(cfg.media_audio_delay_ms + extra_vlc)
            elif active_media is not None and active_media.get("media_type") == "video":
                _, extra_vlc = self.get_sync_offsets(cfg, is_video=True)
                self.engine.media.set_audio_delay_ms(cfg.media_audio_delay_ms + extra_vlc)
        except Exception:
            pass

    def wake_bluetooth_sink_if_needed(self) -> None:
        """Non-blocking 220 ms silent pulse to wake a suspended A2DP link during show preroll."""
        active = self.get_active_sink_cached()
        if not active or not active.get("is_bluetooth") or not self._has_pw_play:
            return
        now_m = time.monotonic()
        if (now_m - self._last_wake_mono) < 3.0:
            return
        self._last_wake_mono = now_m
        try:
            wav_path = generate_silent_wake_wav(self._wake_wav_path)
            env = _build_media_env()
            target_name = str(active.get("node_name") or "")
            cmd = ["pw-play"]
            if target_name:
                cmd.extend(["--target", target_name])
            cmd.append(wav_path)
            subprocess.Popen(
                cmd,
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception as exc:
            logger.debug("BT pre-wake pulse skipped: %s", exc)

    def apply_preferred_sink_on_boot(self) -> None:
        """Best-effort restore of preferred sink (and async reconnect if it's a paired BT speaker)."""
        if not self.pipewire_available:
            return
        cfg = self.engine.get_config()
        pref = str(cfg.preferred_audio_sink or "").strip()
        sinks = self.refresh_sinks(force=True)
        if not pref:
            return
        match = next((s for s in sinks if s["sink_key"] == pref or s["node_name"] == pref), None)
        if match is not None:
            if not match.get("is_default"):
                try:
                    self.select_sink(str(match["id"]), persist=False)
                except Exception as exc:
                    logger.debug("Boot preferred sink switch skipped: %s", exc)
            return
        # If preferred sink is a paired BT speaker not currently connected, try once in background
        if pref.startswith("bt:") and self.bluetooth_available:
            mac = pref[3:]
            def _bg_reconnect() -> None:
                try:
                    self.connect_bluetooth_device(mac, auto_pair=False, persist=False)
                except Exception as exc:
                    logger.info("Saved Bluetooth speaker %s not reachable at boot (%s)", mac, exc)
            threading.Thread(target=_bg_reconnect, name="BtBootReconnect", daemon=True).start()

    # ------------------------------------------------------------------
    # Bluetooth A2DP Speaker Management (`bluetoothctl`)
    # ------------------------------------------------------------------
    def _get_adapter_info(self) -> Dict[str, Any]:
        if not self.bluetooth_available:
            return {"available": False, "powered": False, "discovering": False, "address": "", "name": ""}
        rc, out, _ = self._runner(["bluetoothctl", "show"], 3.0, None)
        if rc != 0:
            return {"available": False, "powered": False, "discovering": False, "address": "", "name": ""}
        clean = strip_ansi(out)
        addr = ""
        name = ""
        powered = False
        discovering = False
        for line in clean.splitlines():
            s = line.strip()
            if s.startswith("Controller "):
                parts = s.split()
                if len(parts) >= 2:
                    addr = parts[1].upper()
            elif s.startswith("Alias:") or (s.startswith("Name:") and not name):
                name = s.split(":", 1)[1].strip()
            elif s.startswith("Powered:"):
                powered = s.split(":", 1)[1].strip().lower() == "yes"
            elif s.startswith("Discovering:"):
                discovering = s.split(":", 1)[1].strip().lower() == "yes"
        with self._bt_scan_lock:
            local_scanning = (
                self._bt_scan_proc is not None and self._bt_scan_proc.poll() is None
            ) or (time.monotonic() < self._bt_scan_until_mono)
        return {
            "available": bool(addr),
            "powered": powered,
            "discovering": discovering or local_scanning,
            "address": addr,
            "name": name,
        }

    def list_bluetooth_devices(self, include_unnamed: bool = False) -> List[Dict[str, Any]]:
        """List paired, connected, and recently discovered Bluetooth devices with audio classification."""
        if not self.bluetooth_available:
            return []
        rc, out, _ = self._runner(["bluetoothctl", "devices"], 3.0, None)
        if rc != 0:
            return []
        raw_devs = parse_bluetoothctl_devices(out)
        # Cap info lookups so noisy BLE environments stay snappy
        devices: List[Dict[str, Any]] = []
        for entry in raw_devs[:40]:
            mac = entry["mac"]
            fallback_name = entry["name"]
            # Skip unnamed random BLE beacons (name == MAC with dashes/colons) unless requested
            norm_fallback = fallback_name.replace("-", ":").upper()
            is_unnamed = (norm_fallback == mac)
            rc_i, info_out, _ = self._runner(["bluetoothctl", "info", mac], 2.0, None)
            if rc_i == 0 and info_out:
                dev = parse_bluetoothctl_info(mac, info_out)
            else:
                dev = {
                    "mac": mac,
                    "name": fallback_name,
                    "alias": fallback_name,
                    "paired": False,
                    "trusted": False,
                    "connected": False,
                    "icon": "",
                    "rssi": None,
                    "battery_pct": None,
                    "is_audio": False,
                    "uuids": [],
                }
            if is_unnamed and (not include_unnamed) and (not dev["paired"]) and (not dev["connected"]) and (not dev["is_audio"]):
                continue
            dev["sink_key"] = f"bt:{mac}"
            devices.append(dev)

        devices.sort(
            key=lambda d: (
                0 if d["connected"] else (1 if d["paired"] else (2 if d["is_audio"] else 3)),
                -(d["rssi"] if d["rssi"] is not None else -999),
                d["name"].lower(),
            )
        )
        return devices

    def start_bluetooth_scan(self, duration_sec: int = 12) -> Dict[str, Any]:
        """Start an asynchronous Bluetooth speaker discovery scan for `duration_sec` seconds."""
        if not self.bluetooth_available:
            raise RuntimeError("Bluetooth (`bluetoothctl`) is not available on this host")
        dur = max(4, min(30, int(duration_sec)))
        self._runner(["bluetoothctl", "power", "on"], 3.0, None)
        with self._bt_scan_lock:
            if self._bt_scan_proc is not None and self._bt_scan_proc.poll() is None:
                return {"scanning": True, "duration_sec": dur}
            self._bt_scan_until_mono = time.monotonic() + dur
            if self._runner == self._default_run_cmd:
                env = _build_media_env()
                self._bt_scan_proc = subprocess.Popen(
                    ["bluetoothctl", "--timeout", str(dur), "scan", "on"],
                    env=env,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            else:
                self._runner(["bluetoothctl", "--timeout", str(dur), "scan", "on"], float(dur + 2), None)
        return {"scanning": True, "duration_sec": dur}

    def stop_bluetooth_scan(self) -> Dict[str, Any]:
        """Stop any in-progress Bluetooth discovery scan."""
        with self._bt_scan_lock:
            proc = self._bt_scan_proc
            self._bt_scan_proc = None
            self._bt_scan_until_mono = 0.0
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=1.5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        if self.bluetooth_available:
            self._runner(["bluetoothctl", "scan", "off"], 2.0, None)
        return {"scanning": False}

    def connect_bluetooth_device(
        self,
        mac: str,
        auto_pair: bool = True,
        persist: bool = True,
    ) -> Dict[str, Any]:
        """Trust, pair (if needed), connect a Bluetooth speaker, and route PipeWire audio to it."""
        if not self.bluetooth_available:
            raise RuntimeError("Bluetooth (`bluetoothctl`) is not available on this host")
        norm = normalize_mac(mac)
        with self._bt_op_lock:
            self.stop_bluetooth_scan()
            self._runner(["bluetoothctl", "power", "on"], 3.0, None)

            rc_i, info_out, _ = self._runner(["bluetoothctl", "info", norm], 3.0, None)
            dev_info = parse_bluetoothctl_info(norm, info_out) if rc_i == 0 else {"paired": False, "trusted": False}

            if not dev_info.get("trusted"):
                self._runner(["bluetoothctl", "trust", norm], 5.0, None)

            if auto_pair and not dev_info.get("paired"):
                # Non-interactive NoInputNoOutput agent handles JustWorks speakers cleanly
                pair_script = f"agent NoInputNoOutput\ndefault-agent\npair {norm}\nquit\n"
                rc_p, out_p, err_p = self._runner(["bluetoothctl"], 18.0, pair_script)
                combined_p = strip_ansi(out_p + "\n" + err_p)
                if rc_p != 0 and ("AlreadyExists" not in combined_p) and ("Pairing successful" not in combined_p):
                    # Verify via info in case pairing succeeded right before quit
                    _, check_out, _ = self._runner(["bluetoothctl", "info", norm], 3.0, None)
                    if not parse_bluetoothctl_info(norm, check_out).get("paired"):
                        raise RuntimeError(f"Bluetooth pairing failed for {norm}: {combined_p.strip()[-240:]}")

            rc_c, out_c, err_c = self._runner(["bluetoothctl", "connect", norm], 15.0, None)
            combined_c = strip_ansi(out_c + "\n" + err_c)
            if rc_c != 0 and "Connection successful" not in combined_c:
                _, check_out, _ = self._runner(["bluetoothctl", "info", norm], 3.0, None)
                if not parse_bluetoothctl_info(norm, check_out).get("connected"):
                    raise RuntimeError(f"Bluetooth connect failed for {norm}: {combined_c.strip()[-240:]}")

            def _wait_for_sink(wait_sec: float) -> Optional[Dict[str, Any]]:
                deadline = time.monotonic() + (wait_sec if self._runner == self._default_run_cmd else 0.1)
                while True:
                    sinks = self.refresh_sinks(force=True)
                    hit = next(
                        (s for s in sinks if s.get("sink_key") == skey or s.get("mac") == norm),
                        None,
                    )
                    if hit is not None or time.monotonic() >= deadline:
                        return hit
                    time.sleep(0.35)

            # Wait for WirePlumber/PipeWire to register the A2DP sink (Bose/multi-point speakers
            # can take ~3-5s; if the speaker was stuck in BLE-only mode, cycle disconnect+connect once).
            skey = f"bt:{norm}"
            found_sink = _wait_for_sink(5.5)
            if found_sink is None and dev_info.get("connected") and self._runner == self._default_run_cmd:
                logger.info("BT %s connected without PipeWire A2DP sink; cycling connect to establish A2DP", norm)
                self._runner(["bluetoothctl", "disconnect", norm], 6.0, None)
                time.sleep(1.0)
                self._runner(["bluetoothctl", "connect", norm], 15.0, None)
                found_sink = _wait_for_sink(6.0)

            if found_sink is not None:
                res = self.select_sink(str(found_sink["id"]), persist=persist)
                return {
                    "ok": True,
                    "mac": norm,
                    "connected": True,
                    "audio_connected": True,
                    "sink": res["sink"],
                    "profile": res["profile"],
                }

            return {
                "ok": True,
                "mac": norm,
                "connected": True,
                "audio_connected": False,
                "sink": None,
                "profile": None,
                "warning": "Device connected over Bluetooth, but no A2DP audio sink appeared yet. Click Connect Audio to retry.",
            }

    def disconnect_bluetooth_device(self, mac: str) -> Dict[str, Any]:
        """Disconnect a Bluetooth speaker and restore HDMI audio fallback."""
        if not self.bluetooth_available:
            raise RuntimeError("Bluetooth (`bluetoothctl`) is not available on this host")
        norm = normalize_mac(mac)
        with self._bt_op_lock:
            self._runner(["bluetoothctl", "disconnect", norm], 8.0, None)
            self._select_hdmi_fallback()
        return {"ok": True, "mac": norm, "connected": False}

    def forget_bluetooth_device(self, mac: str) -> Dict[str, Any]:
        """Disconnect and unpair/remove a Bluetooth device from BlueZ."""
        if not self.bluetooth_available:
            raise RuntimeError("Bluetooth (`bluetoothctl`) is not available on this host")
        norm = normalize_mac(mac)
        skey = f"bt:{norm}"
        with self._bt_op_lock:
            self._runner(["bluetoothctl", "disconnect", norm], 5.0, None)
            rc, out, err = self._runner(["bluetoothctl", "remove", norm], 8.0, None)
            if rc != 0 and "not available" not in (out + err).lower():
                raise RuntimeError(f"Failed to remove {norm}: {strip_ansi(out + err).strip()[-200:]}")
            with self.engine._cfg_lock:
                cfg = self.engine.config
                changed = False
                if cfg.preferred_audio_sink == skey:
                    cfg.preferred_audio_sink = ""
                    changed = True
                if skey in cfg.audio_output_profiles:
                    cfg.audio_output_profiles.pop(skey, None)
                    changed = True
                if changed:
                    self.engine._save_config_obj(cfg)
            self._select_hdmi_fallback()
        return {"ok": True, "mac": norm, "removed": True}

    def ensure_sync_click_wav(self) -> str:
        """Ensure the 1 Hz click calibration WAV exists on disk and return its path."""
        return generate_sync_click_wav(self._click_wav_path)

    def get_status(self, include_devices: bool = True, include_unnamed: bool = False) -> Dict[str, Any]:
        """Return full Audio Output, Bluetooth speaker, profile, and calibration status."""
        sinks = self.refresh_sinks(force=True)
        active = self.get_active_sink_cached()
        cfg = self.engine.get_config()
        active_prof = self.get_active_profile(cfg)
        extra_led_audio, _ = compute_audio_sync_offsets(active_prof, is_video=False)
        extra_led_video, extra_vlc_video = compute_audio_sync_offsets(active_prof, is_video=True)
        adapter = self._get_adapter_info()
        devices = self.list_bluetooth_devices(include_unnamed=include_unnamed) if (include_devices and adapter.get("available")) else []
        bt_sink_keys = {str(s.get("sink_key") or "") for s in sinks if s.get("is_bluetooth")}
        bt_sink_macs = {str(s.get("mac") or "").upper() for s in sinks if s.get("is_bluetooth") and s.get("mac")}
        for dev in devices:
            dev["audio_connected"] = (
                str(dev.get("sink_key") or "") in bt_sink_keys
                or str(dev.get("mac") or "").upper() in bt_sink_macs
            )
        return {
            "pipewire_available": self.pipewire_available,
            "bluetooth_available": bool(adapter.get("available")),
            "adapter": adapter,
            "sinks": sinks,
            "active_sink": active,
            "preferred_audio_sink": cfg.preferred_audio_sink,
            "active_profile": active_prof.model_dump() if active_prof is not None else None,
            "profiles": {k: v.model_dump() for k, v in cfg.audio_output_profiles.items()},
            "effective_sync": {
                "global_av_offset_ms": cfg.av_offset_ms,
                "audio_only_extra_led_ms": extra_led_audio,
                "video_extra_led_ms": extra_led_video,
                "video_extra_vlc_audio_delay_ms": extra_vlc_video,
            },
            "devices": devices,
            "calibration_active": bool(getattr(self.engine, "_audio_calib_active", False)),
        }
