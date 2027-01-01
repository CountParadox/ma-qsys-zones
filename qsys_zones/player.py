"""A zone of a Q-SYS design as a player."""

from __future__ import annotations

import time
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, cast

from music_assistant_models.enums import (
    IdentifierType,
    PlaybackState,
    PlayerFeature,
    PlayerType,
)
from music_assistant_models.errors import PlayerCommandFailed
from music_assistant_models.player import DeviceInfo, PlayerMedia, PlayerSource

from music_assistant.constants import PlaybackMethod
from music_assistant.models.player_protocol import PlayerProtocol

from .constants import INPUT_PREFIX
from .core import ZoneConfigError
from .qrc import QrcConnectionError, QrcError

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from music_assistant.constants import PlaybackQuality
    from music_assistant.models.player import Player
    from music_assistant.models.player_protocol import PlayableFormat

    from .core import ZoneConfig, ZoneState
    from .music import MusicStream
    from .provider import QsysZonesProvider


def zone_protocol_id(instance_id: str, output: int) -> str:
    """
    Return the protocol id of a zone.

    :param instance_id: Instance id of the provider.
    :param output: Router output of the zone.
    """
    return f"{instance_id}_zone_{output}"


@asynccontextmanager
async def core_errors(translation_owner: str) -> AsyncGenerator[None]:
    """
    Turn an error of the Core into one Music Assistant shows to the user.

    :param translation_owner: The namespace of the texts of the provider.
    """
    try:
        yield
    except (QrcConnectionError, QrcError, ZoneConfigError) as err:
        msg = f"The Q-SYS Core did not do that: {err}"
        raise PlayerCommandFailed(
            msg, translation_key="core_refused", translation_owner=translation_owner
        ) from err


class ZonePlayer(PlayerProtocol):
    """
    A zone of a Q-SYS design.

    Its volume and mute are those of its gain block, its source is its input on the router. A
    zone whose router output is muted is off: it shows as muted, and is in no group.
    """

    # the router tells exactly which source a zone has
    _attr_trusts_reported_source = True

    def __init__(self, provider: QsysZonesProvider, zone: ZoneConfig) -> None:
        """
        Initialize the player.

        :param provider: The provider of the zones.
        :param zone: The zone.
        """
        super().__init__(provider, zone_protocol_id(provider.instance_id, zone.output))
        self.output = zone.output
        self._members: list[ZonePlayer] = []
        self._music: PlayerMedia | None = None
        self._attr_name = zone.name
        self._attr_type = PlayerType.PLAYER
        self._attr_device_info = DeviceInfo(manufacturer="Q-SYS", model="Audio zone")
        self._attr_device_info.add_identifier(
            IdentifierType.ZONE, f"{provider.core_address}_{zone.output}"
        )
        self._attr_supported_features = {
            PlayerFeature.VOLUME_SET,
            PlayerFeature.VOLUME_MUTE,
            PlayerFeature.SELECT_SOURCE,
            # also without a player that feeds the Core: playing then says what is missing, where
            # the server would only say that the zone is unavailable
            PlayerFeature.PLAY_MEDIA,
        }
        if provider.stream is not None:
            self._attr_supported_features.add(PlayerFeature.SET_MEMBERS)
            self._attr_can_group_with = {provider.instance_id}
        self._attr_source_list = [
            PlayerSource(
                id=f"{INPUT_PREFIX}{number}",
                name=name,
                # music gets on this input by playing it on the zone
                passive=provider.stream is not None and number == provider.stream.router_input,
                # a saved group leaves out a player that plays an input of its own. A zone always
                # has some source, so it would never take part
                is_input=False,
            )
            for number, name in provider.inputs.items()
        ]

    @property
    def playback_methods(self) -> set[PlaybackMethod]:
        """Return the playback methods: the Core gets a queue as one continuous stream."""
        return super().playback_methods - {PlaybackMethod.TRACK_BY_TRACK}

    @property
    def playable_formats(self) -> list[PlayableFormat]:
        """Return the formats of the player that feeds the Core, which fetches the stream."""
        if (feeder := self._feeder_protocol) is not None:
            return feeder.playable_formats
        return super().playable_formats

    @property
    def default_playback_quality(self) -> PlaybackQuality:
        """Return the playback quality of the player that feeds the Core."""
        if (feeder := self._feeder_protocol) is not None:
            return feeder.default_playback_quality
        return super().default_playback_quality

    @property
    def is_off(self) -> bool:
        """Return whether the router keeps this zone silent."""
        return self._zone.router_muted

    async def volume_set(self, volume_level: int) -> None:
        """Handle VOLUME_SET command on the player."""
        async with core_errors(self._prov.translation_owner):
            await self._prov.core.set_gain(self.output, self._prov.volume_to_db(volume_level))

    async def volume_mute(self, muted: bool) -> None:  # noqa: FBT001
        """Handle VOLUME MUTE command on the player."""
        async with core_errors(self._prov.translation_owner):
            await self._prov.core.set_gain_muted(self.output, muted=muted)
            if not muted and self.is_off:
                # both keep the zone silent, so both have to go
                await self._prov.core.set_routes(mutes={self.output: False})

    async def select_source(self, source: str) -> None:
        """
        Handle SELECT_SOURCE command on the player: select the input, for its group too.

        :param source: The id of the source, as in source_list.
        """
        number = source.removeprefix(INPUT_PREFIX)
        if not source.startswith(INPUT_PREFIX) or not number.isdecimal():
            msg = f"Unknown source {source}"
            raise PlayerCommandFailed(msg)
        zones = [self, *self._members]
        if (stream := self._prov.stream) is not None:
            async with stream.lock:
                await stream.stop(self)
        async with core_errors(self._prov.translation_owner):
            await self._prov.core.set_routes(
                {zone.output: int(number) for zone in zones},
                {zone.output: False for zone in zones},
            )

    async def play_media(self, media: PlayerMedia) -> None:
        """Handle PLAY MEDIA command on the player."""
        stream = self._require_stream()
        async with stream.lock:
            stream.check_free_for(self)
            zones = [self, *self._members]
            outputs = {zone.output for zone in zones}
            # a zone that was left on the music input would play along
            strays = {
                zone.output: True
                for zone in self._prov.zones.values()
                if zone.output not in outputs and zone.on_music_input and not zone.is_off
            }
            async with core_errors(self._prov.translation_owner):
                await self._prov.core.set_routes(
                    dict.fromkeys(outputs, stream.router_input),
                    strays | dict.fromkeys(outputs, False),
                )
            stream.held_off = (stream.held_off - outputs) | strays.keys()
            self._music = media
            self._attr_elapsed_time = 0
            self._attr_elapsed_time_last_updated = time.time()
            try:
                await stream.play(self, media)
            except Exception:
                stream.abandon(self)
                raise
            self._prov.refresh_zones()

    async def stop(self) -> None:
        """
        Handle STOP command on the player.

        Music of Music Assistant stops. Another source can not be stopped, so the router turns
        the zone off, and its group with it.
        """
        stream = self._prov.stream
        if stream is not None and stream.leader is self:
            async with stream.lock:
                await stream.stop(self)
        elif self._attr_playback_state == PlaybackState.PLAYING:
            async with core_errors(self._prov.translation_owner):
                await self._prov.core.set_routes(
                    mutes={zone.output: True for zone in (self, *self._members)}
                )

    async def set_members(
        self,
        player_ids_to_add: list[str] | None = None,
        player_ids_to_remove: list[str] | None = None,
    ) -> None:
        """Handle SET_MEMBERS command on the player."""
        stream = self._require_stream()
        add = self._prov.zones_by_id(player_ids_to_add or [])
        remove = self._prov.zones_by_id(player_ids_to_remove or [])
        if self in remove:
            # the group goes on without nobody: its leader carries the music
            remove = list(self._members)
        add = [zone for zone in add if zone is not self and zone not in remove]
        remove = [zone for zone in remove if zone in self._members]
        async with stream.lock:
            routes: dict[int, int] = {}
            # a zone that leaves has to go silent, unless there is nothing to hear
            leads = stream.leader is self
            mutes = {zone.output: True for zone in remove if leads or not zone.on_music_input}
            if leads:
                stream.held_off |= mutes.keys()
            stream.held_off -= {zone.output for zone in add}
            if add:
                source = self._zone.input
                if self.is_off:
                    # the group has nothing to share yet but the music to come
                    stream.check_free_for(self)
                    source = stream.router_input
                    routes[self.output] = source
                    mutes[self.output] = False
                routes |= {zone.output: source for zone in add}
                mutes |= {zone.output: False for zone in add}
            self._members = [
                *(zone for zone in self._members if zone not in remove),
                *(zone for zone in add if zone not in self._members),
            ]
            for zone in self._prov.zones.values():
                if zone is not self:
                    # a zone is in one group at a time
                    zone.leave(add)
            async with core_errors(self._prov.translation_owner):
                await self._prov.core.set_routes(routes, mutes)
        self._prov.refresh_zones()

    async def on_remove(self) -> None:
        """Let the provider go of this player, so that it registers the zone as a new one."""
        self._prov.forget_zone(self)

    @property
    def on_music_input(self) -> bool:
        """Return whether the zone is on the router input that carries the music."""
        stream = self._prov.stream
        return stream is not None and self._zone.input == stream.router_input

    def leave(self, zones: list[ZonePlayer]) -> None:
        """
        Take zones out of the group of this zone.

        :param zones: The zones that went elsewhere.
        """
        self._members = [zone for zone in self._members if zone not in zones]

    def music_plays(self, feeder: Player | None) -> None:
        """
        Take over the position of the player that feeds the Core.

        :param feeder: That player.
        """
        if feeder is not None and feeder.elapsed_time is not None:
            self._attr_elapsed_time = feeder.elapsed_time
            self._attr_elapsed_time_last_updated = feeder.elapsed_time_last_updated

    def prune_members(self) -> None:
        """Drop the zones from the group that someone turned off or gave another source."""
        leads = self._prov.stream is not None and self._prov.stream.leader is self
        source = self._prov.stream.router_input if leads and self._prov.stream else self._zone.input
        self._members = [
            zone
            for zone in self._members
            if not zone.is_off and zone.current_input == source and (leads or not self.is_off)
        ]

    @property
    def current_input(self) -> int:
        """Return the router input of the zone."""
        return self._zone.input

    def join(self, zone: ZonePlayer) -> None:
        """
        Add a zone to the group of this zone.

        :param zone: The zone, which already has the same source.
        """
        if zone is not self and zone not in self._members:
            self._members.append(zone)

    @property
    def members(self) -> list[ZonePlayer]:
        """Return the other zones in the group this zone leads."""
        return list(self._members)

    def refresh(self) -> None:
        """Publish the state of the zone."""
        zone, stream = self._zone, self._prov.stream
        self._attr_available = self._prov.core.available
        self._attr_volume_level = self._prov.db_to_volume(zone.gain_db)
        self._attr_volume_muted = zone.muted
        self._attr_group_members = (
            [self.protocol_id, *(member.protocol_id for member in self._members)]
            if self._members
            else []
        )
        if stream is not None and stream.leader is self:
            self._attr_playback_state = PlaybackState.PLAYING
            self._attr_active_source = self.protocol_id
            self._attr_current_media = self._music
        else:
            # the Core does not tell whether a source makes a sound, only that it is heard
            hears_source = (
                not self.is_off
                and zone.input in self._prov.inputs
                and (not self.on_music_input or (stream is not None and stream.played_directly))
            )
            self._attr_playback_state = (
                PlaybackState.PLAYING if hears_source else PlaybackState.IDLE
            )
            self._attr_active_source = f"{INPUT_PREFIX}{zone.input}" if hears_source else None
            self._attr_current_media = None
            self._attr_elapsed_time = None
            self._attr_elapsed_time_last_updated = None
        if self.player is not None:
            self.update_state()

    @property
    def _prov(self) -> QsysZonesProvider:
        """Return the (typed) provider."""
        return cast("QsysZonesProvider", self.provider)

    @property
    def _zone(self) -> ZoneState:
        """Return what the Core reports about this zone."""
        return self._prov.core.zones[self.output]

    @property
    def _feeder_protocol(self) -> PlayerProtocol | None:
        """Return the protocol that plays on the player that feeds the Core."""
        stream = self._prov.stream
        if stream is None or (feeder := stream.feeder) is None:
            return None
        return feeder.own_protocol or next(iter(feeder.audio_protocols), None)

    def _require_stream(self) -> MusicStream:
        """Return the stream that carries the music."""
        if (stream := self._prov.stream) is None:
            msg = "No player feeds the Q-SYS Core: pick one in the settings of Q-SYS Zones"
            raise PlayerCommandFailed(
                msg, translation_key="no_feeder", translation_owner=self._prov.translation_owner
            )
        return stream
