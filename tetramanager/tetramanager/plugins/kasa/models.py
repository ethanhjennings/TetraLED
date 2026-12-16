from __future__ import annotations

from typing import List, Literal, Optional
from pydantic import BaseModel, Field, model_validator

from ...models import EffectOverride, TransitionConfig, VisibilityLevel, VisibilitySyncMixin, normalize_visibility_fields


class KasaDeviceConfig(VisibilitySyncMixin, BaseModel):
    """One TP-Link Kasa / Tapo LAN light, dimmer, smart plug, or wall switch.

    Controlled over LAN (XOR port 9999 or KLAP port 80) for Home, Groups, Scenes,
    and gentle ambient effects — strictly excluded from shows & Sequencer since Kasa
    devices use discrete request/response commands (~2-5 Hz max) rather than 50 Hz streaming.
    """

    id: str
    name: str = Field(default="Kasa Light")
    ip: str = Field(default="")
    model: str = Field(default="")
    device_type: str = Field(default="plug")  # "bulb" | "dimmer" | "plug" | "strip"
    protocol: str = Field(default="xor")      # "xor" | "klap" | "tpap" | "aes"
    child_index: int = Field(default=-1, ge=-1, le=32)
    power: bool = False
    brightness: int = Field(default=255, ge=0, le=255)
    effect: Optional[EffectOverride] = None
    transition: Optional[TransitionConfig] = None
    private: bool = False
    visibility: VisibilityLevel = "public"
    disabled: bool = False
    show_behavior: Literal["global", "turn_off", "dim", "keep"] = "global"
    animate_behavior: Literal["global", "static", "animate"] = "global"
    supports_dimming: bool = False
    supports_color: bool = False
    supports_ct: bool = False
    min_kelvin: int = Field(default=2500, ge=1500, le=9000)
    max_kelvin: int = Field(default=6500, ge=1500, le=9000)
    requires_auth: bool = False
    unsupported_reason: str = Field(default="")

    @model_validator(mode="before")
    @classmethod
    def _sync_visibility(cls, data):
        data = normalize_visibility_fields(data)
        if isinstance(data, dict) and data.get("disabled") and data.get("power") is not False:
            data = dict(data)
            data["power"] = False
        return data


class KasaConfig(BaseModel):
    enabled: bool = True
    poll_enabled: bool = True
    poll_interval_sec: float = Field(default=4.0, ge=1.0, le=60.0)
    show_manual_switch_policy: Literal["override", "enforce"] = "override"
    allow_animations: bool = False
    devices: List[KasaDeviceConfig] = Field(default_factory=list)
