from __future__ import annotations

from typing import List, Optional
from pydantic import BaseModel, Field


class StripConfig(BaseModel):
    enabled: bool = True
    pin: int = Field(default=16, ge=0, le=48)
    count: int = Field(default=300, ge=0, le=2048)
    color_order: str = Field(default="GRB")  # GRB, RGB, BRG, RBG, GBR, BGR
    rgbw: bool = False
    reversed: bool = False
    start_channel: int = Field(default=0, ge=0)  # Local byte offset on this ESP32


class ControllerConfig(BaseModel):
    id: str  # MAC hex (12 chars) or manual ID
    name: str
    ip: str
    enabled: bool = True
    # 1-based start channel in the xLights .fseq file (matches xLights convention)
    fseq_start_channel: int = Field(default=1, ge=1)
    max_brightness: int = Field(default=255, ge=0, le=255)
    sync_interval_s: int = Field(default=60, ge=5, le=600)
    strips: List[StripConfig] = Field(
        default_factory=lambda: [StripConfig(pin=16, count=300, color_order="GRB")]
    )

    def total_leds(self) -> int:
        return sum(s.count for s in self.strips if s.enabled)

    def total_channels(self) -> int:
        max_end = 0
        cursor = 0
        for s in self.strips:
            if not s.enabled or s.count <= 0:
                continue
            bpp = 4 if s.rgbw else 3
            start = s.start_channel if s.start_channel >= 0 else cursor
            end = start + s.count * bpp
            if end > max_end:
                max_end = end
            cursor = end
        return max_end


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
    dropped_late: int = 0
    dropped_full: int = 0


class WarmWhiteConfig(BaseModel):
    brightness: int = Field(default=180, ge=0, le=255)
    warmth: float = Field(default=0.55, ge=0.0, le=1.0)  # 0 = neutral warm, 1 = deep candlelight
    shimmer_amount: float = Field(default=0.22, ge=0.0, le=0.8)  # Light shimmer depth
    shimmer_speed: float = Field(default=0.85, ge=0.1, le=3.0)
    fps: int = Field(default=40, ge=10, le=60)


class ShowItem(BaseModel):
    id: str
    name: str
    fseq_file: str
    media_file: Optional[str] = None
    media_type: str = "none"  # "none" | "audio" | "video"
    av_offset_ms: int = 0


class AppConfig(BaseModel):
    global_brightness: int = Field(default=200, ge=0, le=255)
    gamma: float = Field(default=2.2, ge=1.0, le=3.0)
    lookahead_ms: int = Field(default=250, ge=50, le=600)
    av_offset_ms: int = Field(default=0, ge=-1000, le=1000)
    volume: int = Field(default=85, ge=0, le=100)
    hdmi_video_output: str = "auto"  # "auto", "drm" (Pi Lite headless), "gpu"
    idle_mode: str = "warm_white_shimmer"  # "warm_white_shimmer" | "off" | "solid" | "rainbow"
    solid_color: List[int] = Field(default_factory=lambda: [255, 190, 100])
    warm_white: WarmWhiteConfig = Field(default_factory=WarmWhiteConfig)
    controllers: List[ControllerConfig] = Field(default_factory=list)
    shows: List[ShowItem] = Field(default_factory=list)
