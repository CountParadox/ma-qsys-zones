"""A player that fetches the stream it is given, as the stream receiver in a Core does."""

from __future__ import annotations

import asyncio
import time
from contextlib import suppress
from typing import TYPE_CHECKING, Any

from music_assistant_models.enums import ContentType, PlaybackState, PlayerFeature

from music_assistant.constants import PlaybackMethod
from music_assistant.models.player_protocol import (
    PlayableFormat,
    PlayerProtocol,
    playable_formats_for,
)
from music_assistant.models.player_provider import PlayerProvider

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ProviderConfig
    from music_assistant_models.player import PlayerMedia
    from music_assistant_models.provider import ProviderManifest

    from music_assistant.mass import MusicAssistant
    from music_assistant.models import ProviderInstanceType


async def setup(
    mass: MusicAssistant, manifest: ProviderManifest, config: ProviderConfig
) -> ProviderInstanceType:
    """Initialize provider(instance) with given configuration."""
    return FeederProvider(mass, manifest, config, set())


class FeederProvider(PlayerProvider):
    """A provider with one player."""

    async def loaded_in_mass(self) -> None:
        """Register the player."""
        await self.mass.players.register(Feeder(self, "stream_receiver"))


class Feeder(PlayerProtocol):
    """A player that fetches what it plays, at the speed the server gives it."""

    def __init__(self, *args: Any) -> None:
        """Initialize the player."""
        super().__init__(*args)
        self._attr_name = "Stream receiver"
        self._attr_supported_features = {PlayerFeature.PLAY_MEDIA, PlayerFeature.VOLUME_SET}
        self._attr_volume_level = 50
        self.played: list[PlayerMedia] = []
        self.received = 0
        self.fail = False
        self.content_type = ""
        self._task: asyncio.Task[None] | None = None

    @property
    def playable_formats(self) -> list[PlayableFormat]:
        """Return MP3 only."""
        return playable_formats_for((ContentType.MP3,), ((44100, 16), (48000, 16)))

    @property
    def playback_methods(self) -> set[PlaybackMethod]:
        """Return the continuous stream."""
        return {PlaybackMethod.CONTINUOUS}

    async def volume_set(self, volume_level: int) -> None:
        """Handle VOLUME_SET command on the player."""
        self._attr_volume_level = volume_level
        self.update_state()

    async def play_media(self, media: PlayerMedia) -> None:
        """Handle PLAY MEDIA command on the player."""
        if self.fail:
            msg = "the stream receiver is broken"
            raise RuntimeError(msg)
        await self.stop()
        url = await self.mass.streams.resolve_stream_url(self.protocol_id, media)
        self.played.append(media)
        self.received = 0
        self._task = asyncio.create_task(self._fetch(url))
        self._attr_current_media = media
        self._attr_elapsed_time = 0
        self._attr_elapsed_time_last_updated = time.time()
        self._attr_playback_state = PlaybackState.PLAYING
        self.update_state()

    async def stop(self) -> None:
        """Handle STOP command on the player."""
        if self._task is not None:
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        self.end()

    def end(self) -> None:
        """Report that nothing plays any more."""
        self._attr_playback_state = PlaybackState.IDLE
        self._attr_current_media = None
        self.update_state()

    async def _fetch(self, url: str) -> None:
        """Fetch the audio."""
        async with self.mass.http_session.get(url) as response:
            response.raise_for_status()
            self.content_type = response.content_type
            async for chunk in response.content.iter_any():
                self.received += len(chunk)
