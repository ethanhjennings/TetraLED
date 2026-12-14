from __future__ import annotations

from typing import Dict, List, Literal, Optional
from pydantic import BaseModel, Field, model_validator

# DDP channels per pixel expected by TetraNode for each strip protocol
# (FW1906 takes 5 DDP channels R,G,B,WW,CW and appends the 6th unused pad byte on the wire)
STRIP_TYPE_DDP_CHANNELS = {
    "ws281x": 3,
    "ws2811_400k": 3,
    "sk6812_rgbw": 4,
    "tm1814": 4,
    "ws2805": 5,
    "fw1906": 5,
    "ws2812_wwa": 3,
}

STRIP_TYPE_LABELS = {
    "ws281x": "WS281x (WS2812B/WS2811/WS2813/WS2815)",
    "fw1906": "FW1906/WS2811 RGBCCT",
    "ws2805": "WS2805 RGBCCT",
    "sk6812_rgbw": "SK6812/WS2814 RGBW",
    "tm1814": "TM1814 RGBW",
    "ws2811_400k": "WS2811 400kHz",
    "ws2812_wwa": "WS2812 WWA",
}


class WarmWhiteConfig(BaseModel):
    brightness: int = Field(default=180, ge=0, le=255)
    warmth: float = Field(default=0.55, ge=0.0, le=1.0)  # 0 = cool/neutral white, 1 = deep warm candlelight
    shimmer_amount: float = Field(default=0.0, ge=0.0, le=0.8)  # Legacy field kept for config compatibility
    shimmer_speed: float = Field(default=0.85, ge=0.1, le=3.0)  # Legacy field kept for config compatibility
    fps: int = Field(default=40, ge=10, le=200)


class ShimmerConfig(BaseModel):
    """Expressive Shimmer mode ranging from subtle candlelight to extreme crystalline chaos."""
    palette: str = Field(default="warm_gold")  # warm_gold | cool_ice | prism_rainbow | aurora | sunset_fire | custom
    base_color: List[int] = Field(default_factory=lambda: [255, 185, 110])
    intensity: float = Field(default=0.45, ge=0.05, le=1.0)       # Contrast / modulation depth (0.05 subtle -> 1.0 full black-to-peak)
    speed: float = Field(default=1.2, ge=0.1, le=12.0)            # Shimmer & wave speed (0.1x dreamy -> 12x frantic)
    sparkle_density: float = Field(default=0.30, ge=0.0, le=1.0)  # Pinpoint diamond twinkle bursts
    sharpness: float = Field(default=2.0, ge=0.5, le=10.0)        # Curve exponent (0.5 silky glow -> 10 razor pinpoint glints)
    color_spread: float = Field(default=0.35, ge=0.0, le=1.0)     # Per-pixel color & iridescence variation
    wave_flow: float = Field(default=0.30, ge=0.0, le=1.0)        # Blend of traveling room waves vs independent pixel twinkles
    strobe_burst: float = Field(default=0.0, ge=0.0, le=1.0)      # Extreme chaos: random surge pops & hyper-flicker clusters


class EffectOverride(BaseModel):
    """Per-light or per-group idle effect configuration.

    mode == "global" inherits from the parent group (if any) or the global room mode bar.
    """
    mode: str = Field(default="global")
    solid_color: List[int] = Field(default_factory=lambda: [255, 190, 100])
    test_speed: float = Field(default=1.0, ge=0.25, le=3.0)
    test_fps: int = Field(default=0, ge=0, le=200)  # 0 = inherit global Framerate slider; 10..200 = exact Hz override
    warm_white: WarmWhiteConfig = Field(default_factory=WarmWhiteConfig)
    shimmer: ShimmerConfig = Field(default_factory=ShimmerConfig)


class LightGroup(BaseModel):
    """User-defined group of LED strips, zones, and/or Philips Hue bulbs."""
    id: str = Field(default="")
    name: str = Field(default="Group")
    # Canonical member IDs:
    # - "strip:<ctrl_id>:<strip_idx>"
    # - "zone:<ctrl_id>:<strip_idx>:<zone_idx>"
    # - "hue:<channel_id>"
    members: List[str] = Field(default_factory=list)
    power: bool = True
    brightness: int = Field(default=255, ge=0, le=255)
    effect: Optional[EffectOverride] = None
    private: bool = False


class SceneLightState(BaseModel):
    power: bool = True
    brightness: int = Field(default=255, ge=0, le=255)
    effect: Optional[EffectOverride] = None


class SceneGroupState(BaseModel):
    power: bool = True
    brightness: int = Field(default=255, ge=0, le=255)
    effect: Optional[EffectOverride] = None


class SceneItem(BaseModel):
    """Saved room-wide lighting snapshot (global mode + per-light & per-group states/effects)."""
    id: str = Field(default="")
    name: str = Field(default="Scene")
    accent_color: str = Field(default="#f5b95b")
    global_brightness: Optional[int] = Field(default=None, ge=0, le=255)
    idle_mode: str = Field(default="warm_white_shimmer")
    solid_color: List[int] = Field(default_factory=lambda: [255, 190, 100])
    test_speed: float = Field(default=1.0, ge=0.25, le=3.0)
    warm_white: WarmWhiteConfig = Field(default_factory=WarmWhiteConfig)
    shimmer: ShimmerConfig = Field(default_factory=ShimmerConfig)
    lights: Dict[str, SceneLightState] = Field(default_factory=dict)
    groups: Dict[str, SceneGroupState] = Field(default_factory=dict)
    private: bool = False


class StripZone(BaseModel):
    """Logical strip / pixel-range segment within a GPIO output (start inclusive, stop exclusive)."""
    name: str = Field(default="Strip")
    start_led: int = Field(default=0, ge=0, le=2048)
    stop_led: int = Field(default=50, ge=1, le=2048)
    power: bool = True
    brightness: int = Field(default=255, ge=0, le=255)
    reversed: bool = False
    effect: Optional[EffectOverride] = None
    private: bool = False


class StripConfig(BaseModel):
    name: str = Field(default="")
    enabled: bool = True
    power: bool = True
    brightness: int = Field(default=255, ge=0, le=255)
    pin: int = Field(default=16, ge=0, le=48)
    count: int = Field(default=300, ge=0, le=2048)
    strip_type: str = Field(default="ws281x")  # ws281x, fw1906, ws2805, sk6812_rgbw, tm1814, ws2811_400k, ws2812_wwa
    color_order: str = Field(default="GRB")    # GRB, RGB, BRG, RBG, GBR, BGR
    swap_white: str = Field(default="none")    # none, ww_cw, w_first
    # How xLights .fseq channels map onto 4-ch/5-ch strips:
    # "rgb_auto_white" (3ch xLights RGB -> auto WW/CW), "rgb_only" (3ch RGB), "native" (4ch/5ch direct)
    fseq_mode: str = Field(default="rgb_auto_white")
    reversed: bool = False
    start_channel: int = Field(default=0, ge=0)  # Local byte offset on this TetraNode
    # Optional logical strips within this GPIO output (0-based relative to this output).
    # Empty => defaults to 1 strip covering all `count` LEDs; non-empty => uncovered pixels stay black.
    zones: List[StripZone] = Field(default_factory=list)
    effect: Optional[EffectOverride] = None
    private: bool = False

    @model_validator(mode="before")
    @classmethod
    def _migrate_legacy_rgbw(cls, data):
        if isinstance(data, dict):
            if "strip_type" not in data and data.get("rgbw"):
                data = dict(data)
                data["strip_type"] = "sk6812_rgbw"
        return data

    def ddp_channels_per_led(self) -> int:
        return STRIP_TYPE_DDP_CHANNELS.get(self.strip_type, 3)

    def fseq_channels_per_led(self) -> int:
        native = self.ddp_channels_per_led()
        if native > 3 and self.fseq_mode in ("rgb_auto_white", "rgb_only"):
            return 3
        return native


class ControllerConfig(BaseModel):
    id: str  # MAC hex (12 chars) or manual ID
    name: str
    ip: str
    enabled: bool = True
    brightness: int = Field(default=255, ge=0, le=255)
    # 1-based start channel in the xLights .fseq file (matches xLights convention)
    fseq_start_channel: int = Field(default=1, ge=1)
    max_brightness: int = Field(default=255, ge=0, le=255)
    frame_interp: bool = True
    sync_interval_s: int = Field(default=60, ge=5, le=600)
    security_mode: str = Field(default="open")  # "open" | "auth" | "encrypted"
    private: bool = False
    strips: List[StripConfig] = Field(
        default_factory=lambda: [StripConfig(pin=16, count=300, strip_type="ws281x", color_order="GRB")]
    )

    @model_validator(mode="before")
    @classmethod
    def _migrate_controller_zones(cls, data):
        """Migrate any legacy controller-level `zones` onto strips[0].zones cleanly."""
        if isinstance(data, dict) and data.get("zones"):
            data = dict(data)
            legacy_zones = data.pop("zones")
            strips = data.get("strips")
            if isinstance(strips, list) and len(strips) > 0 and isinstance(strips[0], dict):
                if not strips[0].get("zones"):
                    strips = [dict(s) for s in strips]
                    strips[0]["zones"] = legacy_zones
                    data["strips"] = strips
        return data

    def total_leds(self) -> int:
        return sum(s.count for s in self.strips if s.enabled)

    def total_channels(self) -> int:
        """Total DDP channel bytes sent to this TetraNode."""
        max_end = 0
        cursor = 0
        for s in self.strips:
            if not s.enabled or s.count <= 0:
                continue
            bpp = s.ddp_channels_per_led()
            start = s.start_channel if s.start_channel >= 0 else cursor
            end = start + s.count * bpp
            if end > max_end:
                max_end = end
            cursor = end
        return max_end

    def total_fseq_channels(self) -> int:
        """Total channels consumed from the xLights .fseq frame."""
        return sum(s.count * s.fseq_channels_per_led() for s in self.strips if s.enabled and s.count > 0)

    def shared_pins(self) -> set[int]:
        """Return GPIO pins that have multiple logical strips mapped onto them."""
        counts: dict[int, int] = {}
        for s in self.strips:
            if s.enabled and s.count > 0:
                counts[s.pin] = counts.get(s.pin, 0) + 1
        return {pin for pin, c in counts.items() if c > 1}

    def hardware_strips(self) -> List[dict]:
        """Build the physical RMT strip list for TetraNode /api/config.

        Multiple logical strips sharing the same GPIO pin are automatically merged
        into a single physical RMT output on the ESP32 while TetraManager controls
        each logical strip's power, brightness, and reversal independently.
        """
        grouped: dict[int, dict] = {}
        order: List[int] = []
        cursor = 0
        for s in self.strips:
            if not s.enabled or s.count <= 0:
                continue
            bpp = s.ddp_channels_per_led()
            start = s.start_channel if s.start_channel >= 0 else cursor
            if s.pin not in grouped:
                order.append(s.pin)
                grouped[s.pin] = {
                    "enabled": True,
                    "pin": s.pin,
                    "count": s.count,
                    "strip_type": s.strip_type,
                    "color_order": s.color_order,
                    "swap_white": s.swap_white,
                    "reversed": s.reversed,
                    "start_channel": start,
                    "_merged": False,
                }
            else:
                # Shared GPIO pin: combine pixel counts; per-segment reversal is handled on Pi
                grouped[s.pin]["count"] += s.count
                grouped[s.pin]["reversed"] = False
                grouped[s.pin]["_merged"] = True
            cursor = start + s.count * bpp

        out: List[dict] = []
        for pin in order:
            item = dict(grouped[pin])
            item.pop("_merged", None)
            out.append(item)
        return out


class ControllerTelemetry(BaseModel):
    id: str
    online: bool = False
    last_seen: float = 0.0
    ip: str = ""
    name: str = ""
    fw: str = ""
    rssi: int = 0
    uptime_s: int = 0
    free_heap: int = 0
    min_free_heap: int = 0
    wifi_reconnects: int = 0
    reset_reason: str = ""
    boot_partition: str = ""
    ota_state: str = ""
    can_rollback: bool = False
    total_leds: int = 0
    total_channels: int = 0
    max_strips: int = 8
    synced: bool = False
    rtt_us: int = 0
    min_rtt_us: int = 0
    offset_us: int = 0
    skew_ppm: float = 0.0
    sync_count: int = 0
    last_sync_age_ms: int = -1
    buf_depth: int = 0
    buf_cap: int = 0
    lead_ms: int = 0
    rx_frames: int = 0
    tx_frames: int = 0
    frame_interp: bool = True
    interp_frames: int = 0
    interp_fps: int = 0
    max_interp_fps: int = 0
    dropped_late: int = 0
    dropped_full: int = 0
    frames_incomplete: int = 0
    frames_superseded: int = 0
    playout_error_us: int = 0
    playout_error_p99_us: int = 0
    wire_time_us: int = 0
    rmt_duration_us: int = 0
    rmt_errors: int = 0
    last_frame_ts: int = 0
    # Security & hardware crypto telemetry (TetraNode v1.5.0+)
    sec_mode: str = "open"
    sec_paired: bool = False
    key_fp: str = ""
    key_match: Optional[bool] = None
    disc_verified: bool = False
    sec_http_err: int = 0
    sec_ddp_err: int = 0
    sec_replay_drop: int = 0
    sec_sync_err: int = 0
    sec_disc_err: int = 0
    hw_sec: Dict[str, object] = Field(default_factory=dict)


SHOW_PROGRESS_STAGES = (
    "idea",
    "just_starting",
    "in_progress",
    "nearly_complete",
    "finished",
)


class ShowItem(BaseModel):
    id: str
    name: str
    fseq_file: str = Field(default="")
    media_file: Optional[str] = None
    media_type: str = "none"  # "none" | "audio" | "video"
    av_offset_ms: int = Field(default=0, ge=-2000, le=2000)
    progress: Literal[
        "idea", "just_starting", "in_progress", "nearly_complete", "finished"
    ] = "finished"
    notes: str = Field(default="")
    private: bool = False


class HueChannelConfig(BaseModel):
    """One Philips Hue light channel inside an Entertainment Area (maps to 3 xLights RGB channels)."""
    channel_id: int = Field(ge=0, le=19)
    name: str = Field(default="Hue Bulb")
    power: bool = True
    brightness: int = Field(default=255, ge=0, le=255)
    # Optional 1-based xLights channel override (0 = auto-packed sequentially from hue.fseq_start_channel)
    fseq_start_channel: int = Field(default=0, ge=0)
    effect: Optional[EffectOverride] = None
    private: bool = False


class HueConfig(BaseModel):
    enabled: bool = False
    bridge_ip: str = ""
    username: str = ""
    client_key: str = ""
    application_id: str = ""
    area_id: str = ""
    area_name: str = ""
    fseq_start_channel: int = Field(default=2601, ge=1)
    # Matches FW1906 RGBCCT strip modes:
    # - "rgb_auto_white": 3-ch xLights RGB -> extracts white into WW+CW (same as FW1906)
    # - "rgb_only":       3-ch xLights RGB -> pure RGB
    # - "native":         5-ch xLights RGBCCT (R,G,B,WW,CW) -> direct Warm/Cool White + RGB
    fseq_mode: Literal["rgb_auto_white", "rgb_only", "native"] = "rgb_auto_white"
    # Pre-fire lead time in ms so Hue bulbs land in sync with ESP32 lookahead frames
    latency_offset_ms: int = Field(default=40, ge=0, le=300)
    max_fps: int = Field(default=50, ge=5, le=50)
    # Adaptive temporal smoothing in ms (0=raw, 25-60=silky fades with instant strobe snap)
    smoothing_ms: int = Field(default=35, ge=0, le=200)
    # Exit Entertainment DTLS during static idle (off/solid/steady warm white) and drive bulbs via
    # native CLIP v2 color_temperature/xy for full brightness and zero Zigbee streaming traffic.
    native_static_idle: bool = True
    channels: List[HueChannelConfig] = Field(default_factory=list)

    def fseq_channels_per_bulb(self) -> int:
        return 5 if self.fseq_mode == "native" else 3


class AppConfig(BaseModel):
    global_brightness: int = Field(default=200, ge=0, le=255)
    gamma: float = Field(default=2.2, ge=1.0, le=3.0)
    lookahead_ms: int = Field(default=250, ge=50, le=600)
    node_frame_interp: bool = True
    bridge_idle_timeout_sec: int = Field(default=30, ge=2, le=300)
    av_offset_ms: int = Field(default=0, ge=-1000, le=1000)
    media_audio_delay_ms: int = Field(default=0, ge=-2000, le=2000)
    volume: int = Field(default=85, ge=0, le=100)
    hdmi_video_output: str = "auto"  # "auto", "drm" (Pi Lite headless), "gpu"
    hdmi_black_screen: bool = True   # Keep HDMI TV pure black whenever no video is playing
    idle_mode: str = "warm_white_shimmer"  # "warm_white_shimmer" | "shimmer" | "fast_chase" | "sync_strobe" | "chase_strobe" | "solid" | "rainbow" | "off"
    test_speed: float = Field(default=1.0, ge=0.25, le=3.0)
    solid_color: List[int] = Field(default_factory=lambda: [255, 190, 100])
    warm_white: WarmWhiteConfig = Field(default_factory=WarmWhiteConfig)
    shimmer: ShimmerConfig = Field(default_factory=ShimmerConfig)
    controllers: List[ControllerConfig] = Field(default_factory=list)
    groups: List[LightGroup] = Field(default_factory=list)
    scenes: List[SceneItem] = Field(default_factory=list)
    hue: HueConfig = Field(default_factory=HueConfig)
    shows: List[ShowItem] = Field(default_factory=list)
