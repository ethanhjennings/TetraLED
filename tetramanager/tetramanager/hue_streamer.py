"""Backward-compatible re-export shim for Philips Hue plugin (moved to plugins/hue/streamer.py)."""

from .plugins.hue import streamer as _impl
from .plugins.hue.streamer import *  # noqa: F401, F403


def __getattr__(name: str):
    return getattr(_impl, name)

