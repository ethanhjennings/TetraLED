"""Backward-compatible re-export shim for TP-Link Kasa plugin (moved to plugins/kasa/manager.py)."""

from .plugins.kasa import manager as _impl
from .plugins.kasa.manager import *  # noqa: F401, F403


def __getattr__(name: str):
    return getattr(_impl, name)

