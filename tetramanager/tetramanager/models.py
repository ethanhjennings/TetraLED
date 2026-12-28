from __future__ import annotations

import uuid
from typing import Any, Dict, List, Literal, Optional, Tuple
from pydantic import BaseModel, Field, model_validator

VisibilityLevel = Literal["public", "private", "invisible"]
_VALID_VISIBILITIES = ("public", "private", "invisible")


def normalize_visibility_fields(data: Any) -> Any:
    """Keep legacy `private: bool` and 3-tier `visibility` in sync on input dicts.

    - Explicit valid `visibility` drives `private = (visibility != "public")`.
    - Legacy dicts omitting `visibility` migrate `private=True` -> `"invisible"`
      so previously hidden lights/groups never leak into Guest Mode.
    """
    if not isinstance(data, dict):
        return data
    raw_vis = data.get("visibility")
    if isinstance(raw_vis, str) and raw_vis in _VALID_VISIBILITIES:
        want_priv = raw_vis != "public"
        if data.get("private") is not want_priv:
            out = dict(data)
            out["private"] = want_priv
            return out
        return data
    want_vis: VisibilityLevel = "invisible" if bool(data.get("private")) else "public"
    want_priv = want_vis != "public"
    if data.get("visibility") != want_vis or data.get("private") is not want_priv:
        out = dict(data)
        out["visibility"] = want_vis
        out["private"] = want_priv
        return out
    return data


def apply_visibility_update(obj: Any, visibility: Optional[str], private: Optional[bool]) -> bool:
    """Apply an admin visibility/private update to `obj`; return True if changed/specified."""
    if visibility is not None:
        vis = str(visibility).strip().lower()
        if vis not in _VALID_VISIBILITIES:
            raise ValueError(f"Invalid visibility '{visibility}' (expected public, private, or invisible)")
        setattr(obj, "visibility", vis)
        setattr(obj, "private", vis != "public")
        return True
    if private is not None:
        priv = bool(private)
        setattr(obj, "private", priv)
        setattr(obj, "visibility", "invisible" if priv else "public")
        return True
    return False


class VisibilitySyncMixin:
    """Keep `private` and `visibility` synchronized on direct attribute assignment."""

    def __setattr__(self, name: str, value: Any) -> None:
        super().__setattr__(name, value)
        if name == "private":
            priv = bool(value)
            cur_vis = self.__dict__.get("visibility", "public")
            if priv and cur_vis == "public":
                super().__setattr__("visibility", "invisible")
            elif (not priv) and cur_vis != "public":
                super().__setattr__("visibility", "public")
        elif name == "visibility" and value in _VALID_VISIBILITIES:
            super().__setattr__("private", value != "public")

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

AUTO_STRIP_TYPE_GROUP_NAMES = {
    "ws281x": "RGB Strips",
    "fw1906": "RGB + White Strips",
    "ws2805": "RGB + White Strips",
    "sk6812_rgbw": "RGB + White Strips",
    "tm1814": "RGB + White Strips",
    "ws2811_400k": "RGB Strips",
    "ws2812_wwa": "White Strips",
}

AUTO_STRIP_FAMILY_BY_TYPE = {
    "ws281x": ("rgb", "RGB Strips"),
    "ws2811_400k": ("rgb", "RGB Strips"),
    "fw1906": ("rgbw", "RGB + White Strips"),
    "ws2805": ("rgbw", "RGB + White Strips"),
    "sk6812_rgbw": ("rgbw", "RGB + White Strips"),
    "tm1814": ("rgbw", "RGB + White Strips"),
    "ws2812_wwa": ("white", "White Strips"),
}


class WarmWhiteConfig(BaseModel):
    brightness: int = Field(default=180, ge=0, le=255)
    warmth: float = Field(default=0.55, ge=0.0, le=1.0)  # Legacy 0..1 warmth kept for backwards compatibility
    kelvin: Optional[int] = Field(default=None, ge=1500, le=10000)  # Exact color temperature (1500K-10000K)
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


COLOR_FX_MODES = (
    "pattern",
    "breathe",
    "twinkle",
    "meteor",
    "fire",
    "marquee",
    "gradient",  # Legacy alias for pattern (gradient sweep)
    "palette",   # Legacy alias for pattern (gradient waves)
)

PATTERN_ANIM_MODES = (
    "static",
    "blink",
    "scroll",
    "bounce",
    "wave",
    "breathe",
    "pulse",
    "twinkle",
    "cycle",
    "strobe",
)


class BlinkConfig(BaseModel):
    """Stateful random fade-off / stay-off / fade-on blink overlay."""
    enabled: bool = False
    off_chance: float = Field(default=3.0, ge=0.0, le=100.0)   # %/sec chance an ON LED starts fading OFF
    on_chance: float = Field(default=15.0, ge=0.0, le=100.0)   # %/sec chance an OFF LED starts fading ON
    on_speed: float = Field(default=1.0, ge=0.1, le=20.0)      # Fade-in speed multiplier (0.75s / on_speed)
    off_speed: float = Field(default=1.0, ge=0.1, le=20.0)     # Fade-out speed multiplier (0.75s / off_speed)

PATTERN_BLEND_MODES = (
    "normal",
    "add",
    "screen",
    "multiply",
    "max",
    "mask",
    "subtract",
)


def _coerce_rgb_triplet(raw_c: Any, fallback: Tuple[int, int, int] = (255, 190, 100)) -> List[int]:
    if isinstance(raw_c, str) and raw_c.strip().startswith("#"):
        h = raw_c.strip().lstrip("#")
        if len(h) == 3:
            h = "".join(ch * 2 for ch in h)
        if len(h) == 6:
            try:
                return [int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)]
            except Exception:
                return list(fallback)
    if not isinstance(raw_c, (list, tuple)):
        return list(fallback)
    rgb = []
    for i in range(3):
        try:
            rgb.append(max(0, min(255, int(round(float(raw_c[i]))))))
        except Exception:
            rgb.append(0)
    return rgb


class GradientStop(BaseModel):
    """Single color stop inside a gradient (pos 0.0..1.0, RGB 0..255)."""
    pos: float = Field(default=0.0, ge=0.0, le=1.0)
    color: List[int] = Field(default_factory=lambda: [255, 190, 100])

    @model_validator(mode="before")
    @classmethod
    def _clean_stop(cls, data):
        if isinstance(data, dict):
            d = dict(data)
            try:
                p = float(d.get("pos", 0.0))
            except Exception:
                p = 0.0
            d["pos"] = max(0.0, min(1.0, p))
            d["color"] = _coerce_rgb_triplet(d.get("color"))
            return d
        return data


class GradientMapStop(BaseModel):
    """Single stop inside a gradient-of-gradient pattern mapping.

    `pos` is the location along the pattern cycle (0..1), `val` is the referenced
    position inside the linked source gradient (0..1), and `alpha` is optional
    layer opacity (0..1) for overlay ribbons/bands.
    """
    pos: float = Field(default=0.0, ge=0.0, le=1.0)
    val: float = Field(default=0.0, ge=0.0, le=1.0)
    alpha: float = Field(default=1.0, ge=0.0, le=1.0)

    @model_validator(mode="before")
    @classmethod
    def _clean_map_stop(cls, data):
        if isinstance(data, dict):
            d = dict(data)
            for k, default in (("pos", 0.0), ("val", 0.0), ("alpha", 1.0)):
                try:
                    v = float(d.get(k, default))
                except Exception:
                    v = default
                d[k] = max(0.0, min(1.0, v))
            return d
        return data


def _sanitize_pattern_token(raw: Any) -> str:
    s = str(raw if raw is not None else "0").strip()
    if s in ("_", "-", "off", ""):
        return "_"
    if s == "?":
        return "?"
    if s.startswith("?"):
        parts = []
        for chunk in s[1:].split(","):
            chunk = chunk.strip()
            if chunk.isdigit():
                idx = max(0, min(15, int(chunk)))
                if idx not in parts:
                    parts.append(idx)
        return "?" + ",".join(str(i) for i in sorted(parts)) if parts else "?"
    try:
        return str(max(0, min(15, int(s))))
    except Exception:
        return "0"


class PatternLayer(BaseModel):
    """Single stackable layer inside the unified `pattern` effect."""
    id: str = Field(default="ly_1")
    name: str = Field(default="Layer 1")
    enabled: bool = True
    # Linked color source (either continuous "gradient" or discrete "palette")
    source_kind: Literal["gradient", "palette"] = "gradient"
    palette_id: str = Field(default="sunset")
    linked: bool = True
    stops: List[GradientStop] = Field(default_factory=list)
    colors: List[List[int]] = Field(default_factory=list)
    blend: Literal["smooth", "linear", "hard"] = "smooth"
    color_space: Literal["rgb", "hsv", "oklab"] = "rgb"
    # Pattern definition
    preset: str = Field(default="sweep")
    tokens: List[str] = Field(default_factory=lambda: ["0", "1"])  # Discrete palette pattern slots (1..32)
    grad_map: List[GradientMapStop] = Field(default_factory=list)  # Gradient-of-gradient stops (2..16)
    map_blend: Literal["smooth", "linear", "hard"] = "smooth"
    block_size: int = Field(default=1, ge=1, le=64)  # LEDs per discrete token
    softness: float = Field(default=0.0, ge=0.0, le=1.0)  # Edge fade for discrete tokens
    random_hold: float = Field(default=0.0, ge=0.0, le=10.0)  # 0 = static random; >0 = re-roll interval (s)
    random_seed: int = Field(default=1, ge=0, le=999999)
    # Motion & animation
    anim: Literal[
        "static", "blink", "scroll", "bounce", "wave", "breathe", "pulse", "twinkle", "cycle", "strobe"
    ] = "static"
    speed: float = Field(default=0.8, ge=0.0, le=8.0)
    scale: float = Field(default=1.0, ge=0.1, le=8.0)
    offset: float = Field(default=0.0, ge=0.0, le=1.0)
    intensity: float = Field(default=0.75, ge=0.05, le=1.0)
    reverse: bool = False
    mirror: bool = False
    blink: BlinkConfig = Field(default_factory=BlinkConfig)
    # Layer compositing
    opacity: float = Field(default=1.0, ge=0.0, le=1.0)
    blend_mode: Literal[
        "normal", "add", "screen", "multiply", "max", "mask", "subtract"
    ] = "normal"

    @model_validator(mode="before")
    @classmethod
    def _clean_layer(cls, data):
        if not isinstance(data, dict):
            return data
        d = dict(data)
        if "colors" in d and isinstance(d["colors"], list):
            d["colors"] = [_coerce_rgb_triplet(c) for c in d["colors"][:16]]
        if "tokens" in d and isinstance(d["tokens"], list):
            toks = [_sanitize_pattern_token(t) for t in d["tokens"][:32]]
            d["tokens"] = toks if toks else ["0", "1"]
        if d.get("source_kind") not in ("gradient", "palette"):
            d["source_kind"] = "gradient"
        if d.get("anim") not in PATTERN_ANIM_MODES:
            d["anim"] = "static"
        if d.get("blend_mode") not in PATTERN_BLEND_MODES:
            d["blend_mode"] = "normal"
        if d.get("blend") not in ("smooth", "linear", "hard"):
            d["blend"] = "smooth"
        if d.get("map_blend") not in ("smooth", "linear", "hard"):
            d["map_blend"] = "smooth"
        if d.get("color_space") not in ("rgb", "hsv", "oklab"):
            d["color_space"] = "rgb"
        return d

    @model_validator(mode="after")
    def _normalize_lists(self):
        if len(self.stops) > 16:
            self.stops = self.stops[:16]
        if len(self.stops) > 1:
            self.stops = sorted(self.stops, key=lambda s: float(s.pos))
        if len(self.colors) > 16:
            self.colors = self.colors[:16]
        if len(self.tokens) > 32:
            self.tokens = self.tokens[:32]
        if not self.tokens:
            self.tokens = ["0", "1"]
        if len(self.grad_map) > 16:
            self.grad_map = self.grad_map[:16]
        if len(self.grad_map) > 1:
            self.grad_map = sorted(self.grad_map, key=lambda s: float(s.pos))
        return self


class ColorFxConfig(BaseModel):
    """Shared configuration for built-in Pattern, Breathe, Twinkle, Meteor, Fire & Marquee modes."""
    source_kind: Literal["gradient", "palette"] = "gradient"
    palette_id: str = Field(default="sunset")
    # Empty list means resolve automatically from linked `palette_id`.
    stops: List[GradientStop] = Field(default_factory=list)
    # Optional discrete color swatches when `source_kind == "palette"` and unlinked/custom.
    colors: List[List[int]] = Field(default_factory=list)
    speed: float = Field(default=0.8, ge=0.0, le=8.0)       # 0.0 = static / frozen
    scale: float = Field(default=1.0, ge=0.1, le=8.0)       # Repeats / zoom / count
    intensity: float = Field(default=0.75, ge=0.01, le=1.0) # Depth / tail / density / contrast
    on_speed: float = Field(default=1.0, ge=0.1, le=20.0)   # Twinkle fade-in speed multiplier
    off_speed: float = Field(default=1.0, ge=0.1, le=20.0)  # Twinkle fade-out speed multiplier
    reverse: bool = False
    mirror: bool = False
    blend: Literal["smooth", "linear", "hard"] = "smooth"
    offset: float = Field(default=0.0, ge=0.0, le=1.0)      # Phase / alignment shift
    color_space: Literal["rgb", "hsv", "oklab"] = "rgb"
    blink: BlinkConfig = Field(default_factory=BlinkConfig)
    # Stacked layers for `pattern` mode (up to 6). When empty, a default single layer
    # is synthesized from the top-level fields above.
    layers: List[PatternLayer] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _clean_cfx(cls, data):
        if isinstance(data, dict):
            d = dict(data)
            if "colors" in d and isinstance(d["colors"], list):
                d["colors"] = [_coerce_rgb_triplet(c) for c in d["colors"][:16]]
            if d.get("source_kind") not in ("gradient", "palette"):
                d["source_kind"] = "gradient"
            return d
        return data

    @model_validator(mode="after")
    def _sort_and_cap_stops(self):
        if len(self.stops) > 16:
            self.stops = self.stops[:16]
        if len(self.stops) > 1:
            self.stops = sorted(self.stops, key=lambda s: float(s.pos))
        if len(self.colors) > 16:
            self.colors = self.colors[:16]
        if len(self.layers) > 6:
            self.layers = self.layers[:6]
        return self


EFFECT_BLEND_MODES = (
    "normal",
    "add",
    "subtract",
    "screen",
    "multiply",
    "max",
    "min",
    "mask",
    "difference",
)
MAX_EFFECT_STACK_LAYERS = 6
MAX_EFFECT_PRESETS = 64
MAX_VIRTUAL_STRIPS = 32
MAX_VIRTUAL_STRIP_SEGMENTS = 64


class EffectStackLayer(BaseModel):
    """Single effect layer inside a stacked `EffectOverride` (composited in order)."""
    id: str = Field(default="")
    name: str = Field(default="")
    enabled: bool = True
    blend_mode: str = Field(default="normal")
    opacity: float = Field(default=1.0, ge=0.0, le=1.0)
    mode: str = Field(default="warm_white_shimmer")
    solid_color: List[int] = Field(default_factory=lambda: [255, 190, 100])
    solid_blink: BlinkConfig = Field(default_factory=BlinkConfig)
    test_speed: float = Field(default=1.0, ge=0.25, le=3.0)
    test_fps: int = Field(default=0, ge=0, le=200)
    warm_white: WarmWhiteConfig = Field(default_factory=WarmWhiteConfig)
    shimmer: ShimmerConfig = Field(default_factory=ShimmerConfig)
    color_fx: ColorFxConfig = Field(default_factory=ColorFxConfig)
    custom_effect_id: str = Field(default="")
    custom_effect_params: Dict[str, object] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def _clean_layer(cls, data):
        if not isinstance(data, dict):
            return data
        d = dict(data)
        bm = str(d.get("blend_mode") or "normal").strip().lower()
        d["blend_mode"] = bm if bm in EFFECT_BLEND_MODES else "normal"
        mode = str(d.get("mode") or "warm_white_shimmer").strip()
        if not mode or mode == "global":
            mode = "warm_white_shimmer"
        d["mode"] = mode
        if "solid_color" in d:
            d["solid_color"] = _coerce_rgb_triplet(d.get("solid_color"), (255, 190, 100))
        if "name" in d and d["name"] is not None:
            d["name"] = str(d["name"]).strip()[:48]
        if "opacity" in d:
            try:
                d["opacity"] = max(0.0, min(1.0, float(d["opacity"])))
            except Exception:
                d["opacity"] = 1.0
        return d

    def as_effect_override(self) -> "EffectOverride":
        return EffectOverride(
            mode=self.mode,
            solid_color=self.solid_color,
            solid_blink=self.solid_blink,
            test_speed=self.test_speed,
            test_fps=self.test_fps,
            warm_white=self.warm_white,
            shimmer=self.shimmer,
            color_fx=self.color_fx,
            custom_effect_id=self.custom_effect_id,
            custom_effect_params=self.custom_effect_params,
        )


class EffectOverride(BaseModel):
    """Per-light or per-group idle effect configuration.

    mode == "global" inherits from the parent group (if any) or the global room mode bar.
    When `layers` contains 2+ entries (or a muted/dimmed single entry), the stack is composited
    bottom-to-top using each layer's `blend_mode` and `opacity`.
    """
    mode: str = Field(default="global")
    solid_color: List[int] = Field(default_factory=lambda: [255, 190, 100])
    solid_blink: BlinkConfig = Field(default_factory=BlinkConfig)
    test_speed: float = Field(default=1.0, ge=0.25, le=3.0)
    test_fps: int = Field(default=0, ge=0, le=200)  # 0 = inherit global Framerate slider; 10..200 = exact Hz override
    warm_white: WarmWhiteConfig = Field(default_factory=WarmWhiteConfig)
    shimmer: ShimmerConfig = Field(default_factory=ShimmerConfig)
    color_fx: ColorFxConfig = Field(default_factory=ColorFxConfig)
    custom_effect_id: str = Field(default="")
    custom_effect_params: Dict[str, object] = Field(default_factory=dict)
    layers: List[EffectStackLayer] = Field(default_factory=list)

    @model_validator(mode="after")
    def _cap_layers(self):
        if len(self.layers) > MAX_EFFECT_STACK_LAYERS:
            self.layers = self.layers[:MAX_EFFECT_STACK_LAYERS]
        return self

    def has_stack(self) -> bool:
        n = len(self.layers)
        if n > 1:
            return True
        if n == 1:
            ly = self.layers[0]
            return (not ly.enabled) or ly.opacity < 0.999
        return False


class EffectPreset(BaseModel):
    """Saved reusable single- or multi-layer effect preset."""
    id: str = Field(default="")
    name: str = Field(default="Preset")
    accent_color: str = Field(default="")
    effect: EffectOverride = Field(default_factory=lambda: EffectOverride(mode="warm_white_shimmer"))
    private: bool = False
    created_at: float = 0.0


class VirtualStripSegment(BaseModel):
    """One ordered strip, zone, or single-pixel plugin light inside a VirtualStrip."""
    target_id: str = Field(default="")
    reversed: bool = False
    start_led: Optional[int] = Field(default=None, ge=0, le=2048)
    stop_led: Optional[int] = Field(default=None, ge=1, le=2048)
    gap_after: int = Field(default=0, ge=0, le=512)

    @model_validator(mode="before")
    @classmethod
    def _clean_segment(cls, data):
        if not isinstance(data, dict):
            return data
        d = dict(data)
        d["target_id"] = str(d.get("target_id") or "").strip()
        d["reversed"] = bool(d.get("reversed", False))
        try:
            d["gap_after"] = max(0, min(512, int(d.get("gap_after", 0) or 0)))
        except Exception:
            d["gap_after"] = 0
        if d.get("start_led") in ("", None):
            d["start_led"] = None
        if d.get("stop_led") in ("", None):
            d["stop_led"] = None
        return d


class VirtualStrip(VisibilitySyncMixin, BaseModel):
    """Virtual/combo strip concatenating multiple physical strips, zones, or lights in arbitrary order.

    Canonical light ID: `"virtual:<id>"`.
    When `power` is True (and not `disabled`), it renders its effect across the full merged pixel
    count and crossfades/overrides those pixels on each member light; when False, each member
    light behaves independently.
    """
    id: str = Field(default="")
    name: str = Field(default="Combo Strip")
    segments: List[VirtualStripSegment] = Field(default_factory=list)
    power: bool = False
    brightness: int = Field(default=255, ge=0, le=255)
    effect: Optional[EffectOverride] = None
    transition: Optional[TransitionConfig] = None
    private: bool = False
    visibility: VisibilityLevel = "public"
    disabled: bool = False

    @model_validator(mode="after")
    def _cap_segments(self):
        cleaned = [s for s in self.segments if s.target_id and not s.target_id.startswith("virtual:")]
        self.segments = cleaned[:MAX_VIRTUAL_STRIP_SEGMENTS]
        self.name = (self.name or "").strip()[:80] or "Combo Strip"
        return self


class TransitionConfig(BaseModel):
    """Optional per-light or per-group On/Off fade timing override (ms).

    None for either field inherits from parent Group -> Global `power_on_ms` / `power_off_ms`.
    0 snaps instantaneously.
    """
    on_ms: Optional[int] = Field(default=None, ge=0, le=10000)
    off_ms: Optional[int] = Field(default=None, ge=0, le=10000)


MAX_GROUP_NESTING_DEPTH = 10


class LightGroup(VisibilitySyncMixin, BaseModel):
    """User-defined group of LED strips, zones, and/or Philips Hue bulbs."""
    id: str = Field(default="")
    name: str = Field(default="Group")
    description: str = Field(default="")
    icon: str = Field(default="")
    # Optional parent LightGroup.id for nested sub-groups ("" = top-level root).
    # Child `members` must always be a subset of parent `members`; max depth is 10 levels.
    parent_id: str = Field(default="")
    # Canonical member IDs:
    # - "strip:<ctrl_id>:<strip_idx>"
    # - "zone:<ctrl_id>:<strip_idx>:<zone_idx>"
    # - "hue:<channel_id>"
    # - "kasa:<device_id>"
    members: List[str] = Field(default_factory=list)
    power: bool = True
    brightness: int = Field(default=255, ge=0, le=255)
    effect: Optional[EffectOverride] = None
    transition: Optional[TransitionConfig] = None
    private: bool = False
    visibility: VisibilityLevel = "public"
    # Non-empty for auto-generated light-type groups (e.g. "led_all", "strip_type:fw1906",
    # "hue_all", "hue_entertainment", "hue_extra", "kasa_all", "kasa_dimmer", "kasa_switch").
    auto_type: str = Field(default="")

    @model_validator(mode="before")
    @classmethod
    def _sync_visibility(cls, data):
        return normalize_visibility_fields(data)


class SceneLightState(BaseModel):
    power: bool = True
    brightness: int = Field(default=255, ge=0, le=255)
    effect: Optional[EffectOverride] = None
    strip_id: str = Field(default="")
    zone_id: str = Field(default="")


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
    solid_blink: BlinkConfig = Field(default_factory=BlinkConfig)
    test_speed: float = Field(default=1.0, ge=0.25, le=3.0)
    warm_white: WarmWhiteConfig = Field(default_factory=WarmWhiteConfig)
    shimmer: ShimmerConfig = Field(default_factory=ShimmerConfig)
    color_fx: ColorFxConfig = Field(default_factory=ColorFxConfig)
    custom_effect_id: str = Field(default="")
    custom_effect_params: Dict[str, object] = Field(default_factory=dict)
    effect_layers: List[EffectStackLayer] = Field(default_factory=list)
    lights: Dict[str, SceneLightState] = Field(default_factory=dict)
    groups: Dict[str, SceneGroupState] = Field(default_factory=dict)
    unresolved_refs: List[str] = Field(default_factory=list)
    private: bool = False


class StripZone(VisibilitySyncMixin, BaseModel):
    """Logical strip / pixel-range segment within a GPIO output (start inclusive, stop exclusive)."""
    id: str = Field(default_factory=lambda: f"zn_{uuid.uuid4().hex[:10]}")
    name: str = Field(default="Strip")
    start_led: int = Field(default=0, ge=0, le=2048)
    stop_led: int = Field(default=50, ge=1, le=2048)
    power: bool = True
    brightness: int = Field(default=255, ge=0, le=255)
    reversed: bool = False
    effect: Optional[EffectOverride] = None
    transition: Optional[TransitionConfig] = None
    private: bool = False
    visibility: VisibilityLevel = "public"
    disabled: bool = False

    @model_validator(mode="before")
    @classmethod
    def _sync_visibility(cls, data):
        data = normalize_visibility_fields(data)
        if isinstance(data, dict):
            changed = False
            if not str(data.get("id") or "").strip():
                data = dict(data)
                data["id"] = f"zn_{uuid.uuid4().hex[:10]}"
                changed = True
            if data.get("disabled") and data.get("power") is not False:
                if not changed:
                    data = dict(data)
                data["power"] = False
        return data


class WhiteBalanceConfig(BaseModel):
    """Per-GPIO channel trim multipliers (0.0..1.0) for matching RGB, RGBW, RGBCCT & WWA LEDs."""
    r: float = Field(default=1.0, ge=0.0, le=1.0)
    g: float = Field(default=1.0, ge=0.0, le=1.0)
    b: float = Field(default=1.0, ge=0.0, le=1.0)
    ww: float = Field(default=1.0, ge=0.0, le=1.0)  # Warm White (5ch RGBCCT / 4ch RGBW W / WWA)
    cw: float = Field(default=1.0, ge=0.0, le=1.0)  # Cool White (5ch RGBCCT / WWA)


class StripConfig(VisibilitySyncMixin, BaseModel):
    id: str = Field(default_factory=lambda: uuid.uuid4().hex[:10])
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
    # For 5-ch WW+CW strips (fw1906, ws2805): mix white via RGB only and keep WW/CW channels at 0
    rgb_only: bool = False
    reversed: bool = False
    start_channel: int = Field(default=0, ge=0)  # Local 0-based DDP byte offset on this TetraNode
    # Optional explicit 1-based xLights/FSEQ start channel override (None = auto-chain after previous GPIO)
    fseq_start_channel: Optional[int] = Field(default=None, ge=1)
    # Optional logical strips within this GPIO output (0-based relative to this output).
    # Empty => defaults to 1 strip covering all `count` LEDs; non-empty => uncovered pixels stay black.
    zones: List[StripZone] = Field(default_factory=list)
    white_balance: WhiteBalanceConfig = Field(default_factory=WhiteBalanceConfig)
    effect: Optional[EffectOverride] = None
    transition: Optional[TransitionConfig] = None
    private: bool = False
    visibility: VisibilityLevel = "public"
    disabled: bool = False

    @model_validator(mode="before")
    @classmethod
    def _migrate_legacy_rgbw(cls, data):
        if isinstance(data, dict):
            changed = False
            if "strip_type" not in data and data.get("rgbw"):
                data = dict(data)
                data["strip_type"] = "sk6812_rgbw"
                changed = True
            if not str(data.get("id") or "").strip():
                if not changed:
                    data = dict(data)
                    changed = True
                data["id"] = uuid.uuid4().hex[:10]
            if "fseq_start_channel" in data and data["fseq_start_channel"] in ("", 0, "0"):
                if not changed:
                    data = dict(data)
                    changed = True
                data["fseq_start_channel"] = None
            if data.get("disabled") and data.get("power") is not False:
                if not changed:
                    data = dict(data)
                    changed = True
                data["power"] = False
        return normalize_visibility_fields(data)

    @model_validator(mode="after")
    def _normalize_zoned_parent_brightness(self):
        # Once a GPIO output is split into logical zones, the UI only exposes per-zone
        # brightness sliders — keeping an old hidden parent strip.brightness < 255 would
        # silently cap all zones' PWM resolution and cause premature 1% blackouts.
        if self.zones and self.brightness < 255:
            self.brightness = 255
        return self

    def ddp_channels_per_led(self) -> int:
        return STRIP_TYPE_DDP_CHANNELS.get(self.strip_type, 3)

    def use_rgb_only(self) -> bool:
        """Return True when a 5-ch WW+CW strip should mix white via RGB only (WW=0, CW=0)."""
        return bool(self.rgb_only) and self.ddp_channels_per_led() >= 5

    def white_balance_factors(self) -> tuple[float, ...]:
        """Return per-DDP-channel trim tuple matching this strip's logical wire layout."""
        wb = self.white_balance
        bpp = self.ddp_channels_per_led()
        if self.strip_type == "ws2812_wwa":
            return (float(wb.cw), float(wb.ww), float(wb.r))
        if bpp >= 5:
            return (float(wb.r), float(wb.g), float(wb.b), float(wb.ww), float(wb.cw))
        if bpp == 4:
            return (float(wb.r), float(wb.g), float(wb.b), float(wb.ww))
        return (float(wb.r), float(wb.g), float(wb.b))

    def is_white_balance_identity(self) -> bool:
        return all(f >= 0.999 for f in self.white_balance_factors())

    def fseq_channels_per_led(self) -> int:
        native = self.ddp_channels_per_led()
        if native > 3 and self.fseq_mode in ("rgb_auto_white", "rgb_only"):
            return 3
        return native


MAX_NODE_DDP_CHANNELS = 6144


class ControllerConfig(VisibilitySyncMixin, BaseModel):
    id: str  # MAC hex (12 chars) or manual ID
    name: str
    ip: str
    enabled: bool = True
    brightness: int = Field(default=255, ge=0, le=255)
    # 1-based start channel in the xLights .fseq file (matches xLights convention)
    fseq_start_channel: int = Field(default=1, ge=1)
    max_brightness: int = Field(default=255, ge=0, le=255)
    frame_interp: bool = True
    temporal_dither: bool = False
    white_dither: bool = False
    sync_interval_s: int = Field(default=60, ge=5, le=600)
    # Optional hardware power relay (e.g., Gledopto Elite 4D-EXMU: GPIO 18, active-low)
    relay_enabled: bool = False
    relay_pin: int = Field(default=18, ge=0, le=48)
    relay_invert: bool = True
    relay_power_save: bool = False
    relay_idle_off_s: int = Field(default=300, ge=5, le=86400)
    relay_boot_delay_ms: int = Field(default=250, ge=0, le=5000)
    # Optional GPIO held LOW at boot to power down an unused onboard Ethernet PHY/oscillator (-1=off, 5=Elite 4D-EXMU)
    eth_off_pin: int = Field(default=-1, ge=-1, le=48)
    security_mode: str = Field(default="open")  # "open" | "auth" | "encrypted"
    private: bool = False
    visibility: VisibilityLevel = "public"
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
        return normalize_visibility_fields(data)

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

    def strip_fseq_ranges(self) -> List[Tuple[int, int, int]]:
        """Return `(strip_idx, start_ch_1based, length)` for each enabled strip with count > 0."""
        out: List[Tuple[int, int, int]] = []
        cursor = max(1, int(self.fseq_start_channel))
        for si, s in enumerate(self.strips):
            if not s.enabled or s.count <= 0:
                continue
            start_1b = (
                max(1, int(s.fseq_start_channel))
                if (s.fseq_start_channel is not None and int(s.fseq_start_channel) >= 1)
                else cursor
            )
            length = s.count * s.fseq_channels_per_led()
            out.append((si, start_1b, length))
            cursor = start_1b + length
        return out

    def fseq_end_channel(self) -> int:
        """Highest 1-based xLights/FSEQ channel occupied by any enabled strip."""
        ranges = self.strip_fseq_ranges()
        if not ranges:
            return max(0, int(self.fseq_start_channel) - 1)
        return max(st + ln - 1 for _, st, ln in ranges)

    def has_custom_channel_layout(self) -> bool:
        """Return True if any enabled strip has an explicit xLights start channel or non-contiguous DDP offset."""
        ddp_cursor = 0
        for s in self.strips:
            if not s.enabled or s.count <= 0:
                continue
            if s.fseq_start_channel is not None and int(s.fseq_start_channel) >= 1:
                return True
            start = s.start_channel if s.start_channel >= 0 else ddp_cursor
            if start != ddp_cursor:
                return True
            ddp_cursor = start + s.count * s.ddp_channels_per_led()
        return False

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

    def estimated_wire_time_us(self) -> int:
        """Estimate worst-case parallel RMT wire transmission + reset time in microseconds."""
        us_per_led = {
            "ws281x": 30,
            "ws2812_wwa": 30,
            "sk6812_rgbw": 40,
            "tm1814": 40,
            "ws2805": 50,
            "fw1906": 60,
            "ws2811_400k": 60,
        }
        pin_us: dict[int, int] = {}
        for s in self.strips:
            if not s.enabled or s.count <= 0:
                continue
            per_px = us_per_led.get(s.strip_type, 30)
            pin_us[s.pin] = pin_us.get(s.pin, 0) + s.count * per_px
        if not pin_us:
            return 0
        return max(pin_us.values()) + 300

    def has_interleaved_shared_pins(self) -> bool:
        """Return True if any shared GPIO pin's logical strips are non-contiguous or interleaved."""
        pin_last_end: dict[int, int] = {}
        cursor = 0
        for s in self.strips:
            if not s.enabled or s.count <= 0:
                continue
            bpp = s.ddp_channels_per_led()
            start = s.start_channel if s.start_channel >= 0 else cursor
            end = start + s.count * bpp
            prev_end = pin_last_end.get(s.pin)
            if prev_end is not None and start != prev_end:
                return True
            pin_last_end[s.pin] = end
            cursor = end
        return False

    def strip_wire_offsets(self) -> dict[int, int]:
        """Return emitted DDP byte start offset per enabled strip index (packed contiguously by pin when interleaved)."""
        if not self.has_interleaved_shared_pins():
            offsets: dict[int, int] = {}
            cursor = 0
            for si, s in enumerate(self.strips):
                if not s.enabled or s.count <= 0:
                    continue
                start = s.start_channel if s.start_channel >= 0 else cursor
                offsets[si] = start
                cursor = start + s.count * s.ddp_channels_per_led()
            return offsets

        by_pin: dict[int, List[Tuple[int, int]]] = {}
        pin_order: List[int] = []
        for si, s in enumerate(self.strips):
            if not s.enabled or s.count <= 0:
                continue
            if s.pin not in by_pin:
                pin_order.append(s.pin)
                by_pin[s.pin] = []
            by_pin[s.pin].append((si, s.count * s.ddp_channels_per_led()))
        offsets = {}
        wire_cursor = 0
        for pin in pin_order:
            for si, span in by_pin[pin]:
                offsets[si] = wire_cursor
                wire_cursor += span
        return offsets

    def hardware_total_channels(self) -> int:
        """Total DDP channel bytes required by the emitted `hardware_strips()` descriptor."""
        max_end = 0
        for hs in self.hardware_strips():
            bpp = STRIP_TYPE_DDP_CHANNELS.get(str(hs.get("strip_type", "ws281x")), 3)
            end = int(hs.get("start_channel", 0)) + int(hs.get("count", 0)) * bpp
            if end > max_end:
                max_end = end
        return max_end

    def repack_frame_for_hardware(self, frame_data: bytes) -> bytes:
        """Repack a logical-strip-ordered DDP buffer into contiguous per-pin wire order if needed."""
        if not frame_data or not self.has_interleaved_shared_pins():
            return frame_data
        wire_offsets = self.strip_wire_offsets()
        out = bytearray(self.hardware_total_channels())
        cursor = 0
        for si, s in enumerate(self.strips):
            if not s.enabled or s.count <= 0:
                continue
            span = s.count * s.ddp_channels_per_led()
            log_start = s.start_channel if s.start_channel >= 0 else cursor
            wire_start = wire_offsets[si]
            chunk = frame_data[log_start : log_start + span]
            if chunk:
                out[wire_start : wire_start + len(chunk)] = chunk
            cursor = log_start + span
        return bytes(out)

    def hardware_strips(self) -> List[dict]:
        """Build the physical RMT strip list for TetraNode /api/config.

        Multiple logical strips sharing the same GPIO pin are automatically merged
        into a single physical RMT output on the ESP32 while TetraManager controls
        each logical strip's power, brightness, and reversal independently. When
        logical strips on a shared pin are interleaved or non-contiguous, outputs
        are repacked contiguously by physical pin so descriptors never overlap.
        """
        interleaved = self.has_interleaved_shared_pins()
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
                    "_bpp": bpp,
                    "_merged": False,
                }
            else:
                # Shared GPIO pin: combine pixel counts; per-segment reversal is handled on Pi
                grouped[s.pin]["count"] += s.count
                grouped[s.pin]["reversed"] = False
                grouped[s.pin]["_merged"] = True
            cursor = start + s.count * bpp

        out: List[dict] = []
        wire_cursor = 0
        for pin in order:
            item = dict(grouped[pin])
            bpp = int(item.pop("_bpp", 3))
            item.pop("_merged", None)
            if interleaved:
                item["start_channel"] = wire_cursor
                wire_cursor += int(item["count"]) * bpp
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
    temporal_dither: bool = False
    white_dither: bool = False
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
    # Optional hardware power relay telemetry (TetraNode v1.6.5+)
    relay_enabled: bool = False
    relay_pin: int = 18
    relay_invert: bool = True
    relay_power_save: bool = False
    relay_idle_off_s: int = 300
    relay_boot_delay_ms: int = 250
    relay_on: bool = False
    relay_state: str = "disabled"
    # Optional Ethernet PHY power-off GPIO (TetraNode v1.6.7+, -1=off) & live hardware strips
    eth_off_pin: int = -1
    strips: List[Dict[str, object]] = Field(default_factory=list)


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


class AppConfig(BaseModel):
    global_brightness: int = Field(default=200, ge=0, le=255)
    gamma: float = Field(default=2.2, ge=1.0, le=3.0)
    power_on_ms: int = Field(default=650, ge=0, le=10000)
    power_off_ms: int = Field(default=800, ge=0, le=10000)
    slider_fade_mode: Literal["instant", "slight", "match"] = "instant"
    slider_match_power_fade: bool = False
    hue_turn_on_lead_ms: int = Field(default=120, ge=-200, le=300)
    lookahead_ms: int = Field(default=250, ge=50, le=600)
    node_frame_interp: bool = True
    enable_dithering: bool = False
    enable_white_dithering: bool = False
    black_floor: float = Field(default=0.5, ge=0.0, le=1.0)
    bridge_idle_timeout_sec: int = Field(default=30, ge=2, le=300)
    av_offset_ms: int = Field(default=0, ge=-1000, le=1000)
    media_audio_delay_ms: int = Field(default=0, ge=-2000, le=2000)
    volume: int = Field(default=85, ge=0, le=100)
    hdmi_video_output: str = "auto"  # "auto", "drm" (Pi Lite headless), "gpu"
    hdmi_black_screen: bool = True   # Keep HDMI TV pure black whenever no video is playing
    show_static_lights_mode: Literal["turn_off", "dim", "keep"] = "turn_off"
    show_static_lights_dim_pct: int = Field(default=15, ge=1, le=100)
    show_static_lights_exclude_private: bool = False
    show_static_lights_apply_sequencer: bool = True
    show_static_lights_apply_bridge: bool = True
    idle_mode: str = "warm_white_shimmer"
    home_bpm: float = Field(default=120.0, ge=30.0, le=300.0)
    test_speed: float = Field(default=1.0, ge=0.25, le=3.0)
    solid_color: List[int] = Field(default_factory=lambda: [255, 190, 100])
    solid_blink: BlinkConfig = Field(default_factory=BlinkConfig)
    warm_white: WarmWhiteConfig = Field(default_factory=WarmWhiteConfig)
    shimmer: ShimmerConfig = Field(default_factory=ShimmerConfig)
    color_fx: ColorFxConfig = Field(default_factory=ColorFxConfig)
    custom_colors: List[str] = Field(default_factory=list)
    custom_palettes: List[Dict[str, Any]] = Field(default_factory=list)
    custom_effect_id: str = Field(default="")
    custom_effect_params: Dict[str, object] = Field(default_factory=dict)
    effect_layers: List[EffectStackLayer] = Field(default_factory=list)
    effect_presets: List[EffectPreset] = Field(default_factory=list)
    virtual_strips: List[VirtualStrip] = Field(default_factory=list)
    controllers: List[ControllerConfig] = Field(default_factory=list)
    groups: List[LightGroup] = Field(default_factory=list)
    auto_groups_initialized: bool = False
    dismissed_auto_groups: List[str] = Field(default_factory=list)
    home_lights: List[str] = Field(default_factory=list)
    home_lights_initialized: bool = False
    home_order: List[str] = Field(default_factory=list)
    scenes: List[SceneItem] = Field(default_factory=list)
    master_power_memory: Dict[str, bool] = Field(default_factory=dict)
    light_icons: Dict[str, str] = Field(default_factory=dict)
    default_open_lights: List[str] = Field(default_factory=list)
    enabled_plugins: List[str] = Field(default_factory=list)
    plugins_initialized: bool = False
    plugin_configs: Dict[str, Dict[str, Any]] = Field(default_factory=dict)
    shows: List[ShowItem] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _migrate_legacy_plugins(cls, data):
        """Migrate legacy top-level `hue`/`kasa` settings.json blocks into `plugin_configs`.

        Existing installations with paired Hue bridges/channels or Kasa devices automatically
        enable those plugins so upgrades are 100% seamless. Fresh installs start with `enabled_plugins=[]`.
        """
        if not isinstance(data, dict):
            return data
        if "slider_fade_mode" in data and data.get("slider_fade_mode") in ("instant", "slight", "match"):
            want_match = data["slider_fade_mode"] == "match"
            if data.get("slider_match_power_fade") != want_match:
                data = dict(data)
                data["slider_match_power_fade"] = want_match
        elif data.get("slider_match_power_fade") is True and "slider_fade_mode" not in data:
            data = dict(data)
            data["slider_fade_mode"] = "match"
        has_legacy_hue = "hue" in data and isinstance(data.get("hue"), dict)
        has_legacy_kasa = "kasa" in data and isinstance(data.get("kasa"), dict)
        if not has_legacy_hue and not has_legacy_kasa:
            return data

        data = dict(data)
        p_cfgs = dict(data.get("plugin_configs") or {})
        enabled = list(data.get("enabled_plugins") or [])
        already_init = bool(data.get("plugins_initialized", False))

        if has_legacy_hue:
            leg_hue = dict(data.pop("hue"))
            if "hue" not in p_cfgs:
                p_cfgs["hue"] = leg_hue
            if not already_init:
                if (
                    leg_hue.get("enabled")
                    or leg_hue.get("channels")
                    or leg_hue.get("bridge_ip")
                    or leg_hue.get("area_id")
                ):
                    if "hue" not in enabled:
                        enabled.append("hue")

        if has_legacy_kasa:
            leg_kasa = dict(data.pop("kasa"))
            if "kasa" not in p_cfgs:
                p_cfgs["kasa"] = leg_kasa
            if not already_init:
                if leg_kasa.get("devices"):
                    if "kasa" not in enabled:
                        enabled.append("kasa")

        data["plugin_configs"] = p_cfgs
        data["enabled_plugins"] = enabled
        return data

    @model_validator(mode="after")
    def _cap_effect_collections(self):
        if len(self.effect_layers) > MAX_EFFECT_STACK_LAYERS:
            self.effect_layers = self.effect_layers[:MAX_EFFECT_STACK_LAYERS]
        if len(self.effect_presets) > MAX_EFFECT_PRESETS:
            self.effect_presets = self.effect_presets[:MAX_EFFECT_PRESETS]
        if len(self.virtual_strips) > MAX_VIRTUAL_STRIPS:
            self.virtual_strips = self.virtual_strips[:MAX_VIRTUAL_STRIPS]
        return self


# ----------------------------------------------------------------------
# 3D Spatial LED Mapping (Phone-Video Photogrammetry & Structured Light)
# ----------------------------------------------------------------------
class SpatialPoint3D(BaseModel):
    """Calibrated 3D coordinate of one physical LED or Hue bulb (normalized room space)."""
    x: float = 0.0
    y: float = 0.0
    z: float = 0.0
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    interpolated: bool = False


class SpatialCameraPose(BaseModel):
    """Estimated phone camera pose used during multi-view 3D triangulation."""
    name: str = "View 1"
    position: List[float] = Field(default_factory=lambda: [0.0, 0.0, 2.5])
    look_at: List[float] = Field(default_factory=lambda: [0.0, 0.0, 0.0])
    fov_deg: float = 68.0
    detected_leds: int = 0
    reproj_err_px: float = 0.0


class SpatialMapConfig(BaseModel):
    """Persistent 3D room map indexing every physical LED by canonical light key.

    Keys in `points` match canonical light IDs:
    - "strip:<ctrl_id>:<strip_idx>" -> list of SpatialPoint3D (len == strip.count)
    - "hue:<channel_id>"            -> single-element list [SpatialPoint3D]
    """
    version: int = 1
    updated_at: float = 0.0
    source: str = "default"  # "default" | "video_2d" | "video_3d" | "manual"
    bounds_min: List[float] = Field(default_factory=lambda: [-1.0, -1.0, -1.0])
    bounds_max: List[float] = Field(default_factory=lambda: [1.0, 1.0, 1.0])
    median_reproj_err_px: float = 0.0
    mapped_leds: int = 0
    total_leds: int = 0
    cameras: List[SpatialCameraPose] = Field(default_factory=list)
    points: Dict[str, List[SpatialPoint3D]] = Field(default_factory=dict)


# ----------------------------------------------------------------------
# Browser xLights-Replica Sequencer, Layers, Palettes & AI Shaders
# ----------------------------------------------------------------------
class ShaderParamSpec(BaseModel):
    """Dynamic control slider / color / toggle generated by an AI Shader."""
    id: str
    label: str
    type: Literal["slider", "color", "toggle", "select"] = "slider"
    min: float = 0.0
    max: float = 1.0
    step: float = 0.01
    default: object = 0.5
    options: List[str] = Field(default_factory=list)
    unit: str = ""


class TimelinePalette(BaseModel):
    """xLights-grade 8-swatch color palette + per-clip color grading & sparkle."""
    colors: List[str] = Field(
        default_factory=lambda: [
            "#ff2e55", "#ff9500", "#ffe600", "#22e584",
            "#00d4ff", "#6e56ff", "#ff4dff", "#ffffff",
        ]
    )
    active: List[int] = Field(default_factory=lambda: [0, 3, 4])
    brightness: float = Field(default=1.0, ge=0.0, le=2.0)
    contrast: float = Field(default=0.0, ge=-1.0, le=1.0)
    hue_shift: float = Field(default=0.0, ge=-1.0, le=1.0)
    saturation: float = Field(default=1.0, ge=0.0, le=2.0)
    sparkle: float = Field(default=0.0, ge=0.0, le=1.0)
    music_sparkle: bool = False


class TimelineLayerSettings(BaseModel):
    """Per-clip layer compositing, spatial buffer projection, and transitions."""
    blend_mode: Literal[
        "normal", "add", "screen", "multiply", "max", "min",
        "average", "mask", "unmask", "difference", "override",
    ] = "normal"
    buffer_style: Literal[
        "default_1d", "per_preview_3d", "proj_xy", "proj_xz",
        "proj_yz", "radial_3d", "reverse_1d",
    ] = "default_1d"
    opacity: float = Field(default=1.0, ge=0.0, le=1.0)
    transition_in: Literal[
        "fade", "wipe_lr", "wipe_rl", "center_out", "dissolve", "clock_3d"
    ] = "fade"
    transition_out: Literal[
        "fade", "wipe_lr", "wipe_rl", "center_out", "dissolve", "clock_3d"
    ] = "fade"
    fade_in_ms: float = Field(default=0.0, ge=0.0, le=60000.0)
    fade_out_ms: float = Field(default=0.0, ge=0.0, le=60000.0)
    easing: Literal["linear", "ease_in", "ease_out", "ease_in_out", "bounce"] = "ease_in_out"
    blur: float = Field(default=0.0, ge=0.0, le=1.0)
    strobe_hz: float = Field(default=0.0, ge=0.0, le=60.0)


class EffectSegmentConfig(BaseModel):
    """Per-layer segment bounds, mirror, reverse, grouping, spacing & offset."""
    start_pct: float = Field(default=0.0, ge=0.0, le=1.0)
    end_pct: float = Field(default=1.0, ge=0.0, le=1.0)
    mirror: bool = False
    reverse: bool = False
    grouping: int = Field(default=1, ge=1, le=32)
    spacing: int = Field(default=0, ge=0, le=16)
    offset: float = Field(default=0.0, ge=-1.0, le=1.0)


class EffectLayerDef(BaseModel):
    """One composited layer inside a CustomEffectDef (built-in OR pure shader)."""
    id: str = Field(default="")
    name: str = Field(default="Layer 1")
    enabled: bool = True
    source_kind: Literal["builtin", "shader"] = "builtin"
    effect_type: str = Field(default="plasma")
    params: Dict[str, object] = Field(default_factory=dict)
    shader_code: str = Field(default="")
    palette: TimelinePalette = Field(default_factory=TimelinePalette)
    blend_mode: Literal[
        "normal", "add", "screen", "multiply", "max", "min",
        "average", "mask", "unmask", "difference", "override",
    ] = "normal"
    buffer_style: Literal[
        "default_1d", "per_preview_3d", "proj_xy", "proj_xz",
        "proj_yz", "radial_3d", "reverse_1d",
    ] = "default_1d"
    opacity: float = Field(default=1.0, ge=0.0, le=1.0)
    speed: float = Field(default=1.0, ge=0.05, le=8.0)
    blur: float = Field(default=0.0, ge=0.0, le=1.0)
    segment: EffectSegmentConfig = Field(default_factory=EffectSegmentConfig)


class CustomEffectDef(BaseModel):
    """Reusable multi-layer & shader effect shared across Home, Groups, Scenes & Sequencer."""
    id: str = Field(default="")
    name: str = Field(default="Untitled Effect")
    description: str = Field(default="")
    category: str = Field(default="Custom")
    accent_color: str = Field(default="#38e4ff")
    layers: List[EffectLayerDef] = Field(default_factory=list)
    sliders: List[ShaderParamSpec] = Field(default_factory=list)
    slider_values: Dict[str, object] = Field(default_factory=dict)
    ai_prompt: str = Field(default="")
    ai_provider: str = Field(default="")
    ai_summary: str = Field(default="")
    target_fps: int = Field(default=0, ge=0, le=256)  # 0 = auto (60-120 Hz); 10..256 = explicit high-FPS target
    private: bool = False
    created_at: float = 0.0
    updated_at: float = 0.0


class TimelineClip(BaseModel):
    """One effect, Custom Studio Effect, or AI Shader (including nested multi-effect children)."""
    id: str = Field(default="")
    track_id: str
    layer: int = Field(default=0, ge=0, le=15)
    start_ms: float = Field(default=0.0, ge=0.0)
    end_ms: float = Field(default=4000.0, gt=0.0)
    effect_type: str = Field(default="bars")
    label: str = Field(default="")
    params: Dict[str, object] = Field(default_factory=dict)
    palette: TimelinePalette = Field(default_factory=TimelinePalette)
    layer_settings: TimelineLayerSettings = Field(default_factory=TimelineLayerSettings)
    # Custom Studio Effect link (used when effect_type == "custom_effect")
    custom_effect_id: str = Field(default="")
    # AI Shader & Compound AI Effect fields (used when effect_type == "ai_shader")
    ai_prompt: str = Field(default="")
    ai_code: str = Field(default="")
    ai_sliders: List[ShaderParamSpec] = Field(default_factory=list)
    ai_slider_values: Dict[str, object] = Field(default_factory=dict)
    ai_summary: str = Field(default="")
    ai_provider: str = Field(default="")
    # 1-level nested editable AI child clips + setting preservation across regenerations
    ai_children: List["TimelineClip"] = Field(default_factory=list)
    ai_expanded: bool = False
    ai_child_key: str = Field(default="")
    ai_user_modified_params: Dict[str, object] = Field(default_factory=dict)
    ai_user_modified_timing: bool = False
    ai_effect_id: str = Field(default="")
    muted: bool = False
    locked: bool = False


TimelineClip.model_rebuild()


class TimelineTrack(BaseModel):
    """One model/group/strip/Hue row in the timeline (supports multiple stacked layers)."""
    id: str = Field(default="")
    # target_id: "all" | "group:<id>" | "strip:<cid>:<si>" | "zone:<cid>:<si>:<zi>" | "hue:<ch>"
    target_id: str = Field(default="all")
    target_kind: str = Field(default="all")
    name: str = Field(default="All Lights")
    color: str = Field(default="#38e4ff")
    layers_count: int = Field(default=2, ge=1, le=12)
    muted: bool = False
    solo: bool = False
    collapsed: bool = False


class TimelineMarker(BaseModel):
    """Timing / section / beat / stem cue marker on the timeline ruler."""
    id: str = Field(default="")
    time_ms: float = Field(default=0.0, ge=0.0)
    label: str = Field(default="Marker")
    color: str = Field(default="#f5b95b")
    kind: str = Field(default="section")  # "section" | "cue" | "drop" | "stem"


class SequenceProject(BaseModel):
    """Full editable xLights-replica sequence project saved in data/projects/.

    All clip/marker/fade timestamps are stored as exact resolution-independent floating-point
    milliseconds (sub-millisecond precision) and sampled/baked cleanly to any target FPS.
    """
    id: str = Field(default="")
    name: str = Field(default="Untitled Sequence")
    fps: int = Field(default=60, ge=10, le=250)
    duration_ms: float = Field(default=60000.0, gt=0.0, le=1800000.0)
    media_file: Optional[str] = None
    media_type: str = Field(default="none")
    av_offset_ms: int = Field(default=0, ge=-2000, le=2000)
    bpm: float = Field(default=120.0, ge=30.0, le=300.0)
    beat_offset_ms: float = Field(default=0.0, ge=0.0, le=10000.0)
    linked_show_id: str = Field(default="")
    stem_cues: Dict[str, object] = Field(default_factory=dict)
    tracks: List[TimelineTrack] = Field(default_factory=list)
    clips: List[TimelineClip] = Field(default_factory=list)
    markers: List[TimelineMarker] = Field(default_factory=list)
    saved_palettes: List[Dict[str, object]] = Field(default_factory=list)
    notes: str = Field(default="")
    revision: int = Field(default=1, ge=1)
    updated_at: float = 0.0


# ----------------------------------------------------------------------
# xLights Importer: Editable Effect Mapping Rules & Imported Models
# ----------------------------------------------------------------------
class XlightsParamMapping(BaseModel):
    """Maps one xLights `E_*` EffectDB parameter onto a TetraManager effect parameter."""
    source_key: str
    target_param: str
    transform: Literal["direct", "scale", "bool", "choice_map", "invert_scale"] = "direct"
    scale: float = 1.0
    offset: float = 0.0
    min_val: Optional[float] = None
    max_val: Optional[float] = None
    choice_map: Dict[str, str] = Field(default_factory=dict)


class XlightsEffectRule(BaseModel):
    """Rule mapping an xLights effect name (or '*' wildcard) to a TetraManager effect."""
    xlights_effect: str
    target_effect: str  # Any EFFECT_CATALOG id (e.g. "bars", "fan", "ai_shader") or "skip"
    enabled: bool = True
    notes: str = Field(default="")
    default_params: Dict[str, object] = Field(default_factory=dict)
    param_mappings: List[XlightsParamMapping] = Field(default_factory=list)
    blend_mode_override: str = Field(default="")
    builtin: bool = False


class XlightsImportRulesConfig(BaseModel):
    """Persistent user-customizable xLights -> TetraManager import mapping rules."""
    version: int = 1
    updated_at: float = 0.0
    rules: List[XlightsEffectRule] = Field(default_factory=list)


class XlightsSubModelDef(BaseModel):
    """Parsed xLights <subModel> range definition inside a model."""
    name: str
    start_led: int = 0
    stop_led: int = 0
    ranges_raw: str = Field(default="")


class XlightsImportedModel(BaseModel):
    """Stored xLights model definition + its resolved TetraManager room target."""
    name: str
    display_as: str = Field(default="Single Line")
    string_type: str = Field(default="RGB Nodes")
    node_count: int = Field(default=1, ge=1)
    channels_per_node: int = Field(default=3, ge=1, le=6)
    start_channel: int = Field(default=0, ge=0)
    start_channel_raw: str = Field(default="")
    layout_group: str = Field(default="Default")
    mapped_target_id: str = Field(default="")  # "all" | "strip:..." | "zone:..." | "hue:..." | "group:..." | ""
    submodels: List[XlightsSubModelDef] = Field(default_factory=list)
    world_pos: List[float] = Field(default_factory=lambda: [0.0, 0.0, 0.0])
    points_3d: List[List[float]] = Field(default_factory=list)


class XlightsImportedGroup(BaseModel):
    """Parsed xLights <modelGroup> entry."""
    name: str
    models: List[str] = Field(default_factory=list)
    mapped_group_id: str = Field(default="")


class XlightsModelRegistry(BaseModel):
    """Persistent registry of imported xLights models & groups for seamless .xsq mapping."""
    version: int = 1
    updated_at: float = 0.0
    models: List[XlightsImportedModel] = Field(default_factory=list)
    groups: List[XlightsImportedGroup] = Field(default_factory=list)


def __getattr__(name: str):
    """Lazy backward-compatible re-exports for plugin-owned config models."""
    if name in ("HueChannelConfig", "HueConfig"):
        from .plugins.hue import models as _hm

        return getattr(_hm, name)
    if name in ("KasaConfig", "KasaDeviceConfig"):
        from .plugins.kasa import models as _km

        return getattr(_km, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
