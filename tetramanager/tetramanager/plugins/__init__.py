"""Same-repo built-in TetraLED plugins registry (light providers & feature plugins)."""

from __future__ import annotations

from typing import TYPE_CHECKING, List

if TYPE_CHECKING:
    from ..engine import ShowEngine
    from ..plugin_host import BasePlugin


def create_builtin_plugins(engine: "ShowEngine") -> List["BasePlugin"]:
    """Instantiate all built-in plugins (zero threads/sockets/files created until enabled & started)."""
    from .effect_studio.plugin import EffectStudioPlugin
    from .hue.plugin import HuePlugin
    from .kasa.plugin import KasaPlugin
    from .sequencer.plugin import SequencerPlugin

    return [
        HuePlugin(engine),
        KasaPlugin(engine),
        EffectStudioPlugin(engine),
        SequencerPlugin(engine),
    ]
