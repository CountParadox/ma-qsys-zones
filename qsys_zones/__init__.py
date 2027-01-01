"""
Q-SYS Zones player provider for Music Assistant.

Every zone of a Q-SYS audio system becomes a player with its own volume, mute and source,
controlled directly on the Core over QRC. Music Assistant music reaches the zones through one
input of the router in the design.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from music_assistant_models.enums import ProviderFeature

from .provider import QsysZonesProvider

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ProviderConfig
    from music_assistant_models.provider import ProviderManifest

    from music_assistant.mass import MusicAssistant
    from music_assistant.models import ProviderInstanceType


async def setup(
    mass: MusicAssistant, manifest: ProviderManifest, config: ProviderConfig
) -> ProviderInstanceType:
    """Initialize provider(instance) with given configuration."""
    return QsysZonesProvider(mass, manifest, config, {ProviderFeature.SYNC_PLAYERS})
