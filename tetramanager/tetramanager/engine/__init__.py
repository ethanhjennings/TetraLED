"""Modular Show Orchestration Engine package for TetraManager (TetraLED).

Preserves full backwards compatibility with `from tetramanager.engine import ShowEngine, IncandescentFader`
while cleanly separating configuration persistence, capacity-aware frame scheduling, show clock timing,
channel mapping, transition dimming, ambient rendering, show playback, and sequencer playback.
"""

from .channel_mapper import (
    ChannelMapper,
    apply_strip_postprocess,
    dither_float_to_u8,
    extract_controller_fseq_frame,
    get_strip_bri_lut,
    pack_rgb_float_dithered,
    pack_rgb_u8_for_strip,
    quantize_dithered_u8,
)
from .configuration_store import ConfigurationStore
from .core import ShowEngine
from .frame_scheduler import (
    FrameScheduler,
    compute_controller_effective_fps,
    compute_controller_schedule_limits,
    estimate_controller_buf_cap,
    estimate_controller_wire_time_us,
    max_controller_fps,
)
from .playback_clock import FrameDecision, ShowPlaybackClock
from .transition_engine import IncandescentFader

__all__ = [
    "ShowEngine",
    "IncandescentFader",
    "FrameScheduler",
    "compute_controller_schedule_limits",
    "compute_controller_effective_fps",
    "estimate_controller_buf_cap",
    "estimate_controller_wire_time_us",
    "max_controller_fps",
    "ShowPlaybackClock",
    "FrameDecision",
    "ConfigurationStore",
    "ChannelMapper",
    "get_strip_bri_lut",
    "pack_rgb_u8_for_strip",
    "apply_strip_postprocess",
    "extract_controller_fseq_frame",
]
