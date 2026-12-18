from __future__ import annotations

from typing import List, Literal, Optional
from pydantic import BaseModel, Field, model_validator

from ...models import EffectOverride, TransitionConfig, VisibilityLevel, VisibilitySyncMixin, normalize_visibility_fields


class HueChannelConfig(VisibilitySyncMixin, BaseModel):
    """One Philips Hue light managed by TetraLED.

    - `in_entertainment=True` (`channel_id` 0..19): inside the selected Entertainment Area;
      streams over DTLS UDP 2100 and maps into xLights `.fseq` / Sequencer shows.
    - `in_entertainment=False` (`channel_id` >= 100): extra Hue Bridge light outside the
      Entertainment Area; controllable in Home, Groups, Scenes, and ambient modes via
      native CLIP v2 REST, and strictly excluded from shows & Sequencer.
    """

    channel_id: int = Field(ge=0, le=255)
    name: str = Field(default="Hue Bulb")
    power: bool = True
    brightness: int = Field(default=255, ge=0, le=255)
    fseq_start_channel: int = Field(default=0, ge=0)
    effect: Optional[EffectOverride] = None
    transition: Optional[TransitionConfig] = None
    private: bool = False
    visibility: VisibilityLevel = "public"
    disabled: bool = False
    show_behavior: Literal["global", "turn_off", "dim", "keep"] = "global"
    in_entertainment: bool = True
    light_id: str = Field(default="")
    room_name: str = Field(default="")
    supports_color: bool = True
    supports_ct: bool = True
    supports_dimming: bool = True

    @model_validator(mode="before")
    @classmethod
    def _sync_visibility(cls, data):
        data = normalize_visibility_fields(data)
        if isinstance(data, dict) and data.get("disabled") and data.get("power") is not False:
            data = dict(data)
            data["power"] = False
        return data


class HueConfig(BaseModel):
    enabled: bool = False
    bridge_ip: str = ""
    username: str = ""
    client_key: str = ""
    application_id: str = ""
    area_id: str = ""
    area_name: str = ""
    stream_proxy_id: str = ""  # Optional CLIP v2 entertainment RID for manual stream_proxy ("" = auto)
    fseq_start_channel: int = Field(default=2601, ge=1)
    fseq_mode: Literal["rgb_auto_white", "rgb_only", "native"] = "rgb_auto_white"
    latency_offset_ms: int = Field(default=40, ge=0, le=300)
    max_fps: int = Field(default=40, ge=5, le=50)
    smoothing_ms: int = Field(default=35, ge=0, le=200)
    native_static_idle: bool = True
    include_extra_lights: bool = True
    slider_group_interval_ms: int = Field(default=1100, ge=250, le=3000)
    channels: List[HueChannelConfig] = Field(default_factory=list)

    def fseq_channels_per_bulb(self) -> int:
        return 5 if self.fseq_mode == "native" else 3

    def entertainment_channels(self) -> List[HueChannelConfig]:
        return [c for c in self.channels if c.in_entertainment]

    def extra_channels(self) -> List[HueChannelConfig]:
        return [c for c in self.channels if not c.in_entertainment]
