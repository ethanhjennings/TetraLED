"""Same-repo built-in TetraLED light provider plugins registry."""

from __future__ import annotations

from typing import TYPE_CHECKING, List

if TYPE_CHECKING:
    from ..engine import ShowEngine
    from ..plugin_host import LightProviderPlugin


def create_builtin_plugins(engine: "ShowEngine") -> List["LightProviderPlugin"]:
    """Instantiate all built-in plugins (zero threads/sockets opened until enabled & started)."""
    from .hue.plugin import HuePlugin
    from .kasa.plugin import KasaPlugin

    return [
        HuePlugin(engine),
        KasaPlugin(engine),
    ]
