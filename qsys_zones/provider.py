"""The Q-SYS Zones player provider."""

from __future__ import annotations

from contextlib import suppress
from typing import TYPE_CHECKING, cast

from music_assistant_models.config_entries import ConfigEntry
from music_assistant_models.enums import ConfigEntryType
from music_assistant_models.errors import SetupFailedError

from music_assistant.models.player_provider import PlayerProvider

from .constants import (
    CONF_HOST,
    CONF_INPUTS,
    CONF_MUSIC_INPUT,
    CONF_MUSIC_PLAYER,
    CONF_PASSWORD,
    CONF_PORT,
    CONF_ROUTER,
    CONF_TAKE_OVER,
    CONF_USERNAME,
    CONF_VOLUME_MAX,
    CONF_VOLUME_MIN,
    CONF_ZONES,
    DEFAULT_PORT,
    DEFAULT_ROUTER,
    DEFAULT_VOLUME_MAX,
    DEFAULT_VOLUME_MIN,
)
from .core import CoreSettings, ZoneConfigError, ZoneCore, parse_zones
from .music import MusicStream
from .player import ZonePlayer
from .qrc import QrcConnectionError, QrcError

if TYPE_CHECKING:
    from .core import ZoneConfig


class QsysZonesProvider(PlayerProvider):
    """Player provider for the zones of a Q-SYS design."""

    core: ZoneCore
    stream: MusicStream | None = None
    # name per router input
    inputs: dict[int, str]
    # player per router output
    zones: dict[int, ZonePlayer]
    _zone_configs: list[ZoneConfig]

    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        """Return Config entries to configure this provider."""
        return (
            ConfigEntry(
                key=CONF_VOLUME_MIN,
                type=ConfigEntryType.INTEGER,
                default_value=DEFAULT_VOLUME_MIN,
                range=(-100, 0),
                required=False,
            ),
            ConfigEntry(
                key=CONF_VOLUME_MAX,
                type=ConfigEntryType.INTEGER,
                default_value=DEFAULT_VOLUME_MAX,
                range=(-40, 20),
                required=False,
            ),
            ConfigEntry(
                key=CONF_TAKE_OVER,
                type=ConfigEntryType.BOOLEAN,
                default_value=False,
                required=False,
            ),
        )

    async def handle_async_init(self) -> None:
        """Handle async initialization of the provider."""
        self.zones = {}
        try:
            self._zone_configs = parse_zones(cast("list[str]", self.get_setup_value(CONF_ZONES)))
        except ZoneConfigError as err:
            raise SetupFailedError(str(err)) from err
        names = cast("list[str]", self.get_setup_value(CONF_INPUTS) or [])
        self.inputs = {number: name.strip() for number, name in enumerate(names, 1) if name.strip()}
        music_player = cast("str | None", self.get_setup_value(CONF_MUSIC_PLAYER))
        music_input = cast("int | None", self.get_setup_value(CONF_MUSIC_INPUT))
        if music_player and music_input:
            self.stream = MusicStream(self, music_player, music_input)
        settings = CoreSettings(
            host=self.core_address,
            port=cast("int", self.get_setup_value(CONF_PORT) or DEFAULT_PORT),
            router=cast("str", self.get_setup_value(CONF_ROUTER) or DEFAULT_ROUTER),
            zones=self._zone_configs,
            username=cast("str | None", self.get_setup_value(CONF_USERNAME)),
            password=cast("str | None", self.get_setup_value(CONF_PASSWORD)),
            group_id=f"music-assistant-{self.instance_id}",
        )
        self.core = ZoneCore(self.logger, settings, self.refresh_zones)
        try:
            await self.core.start()
        except (QrcConnectionError, QrcError, ZoneConfigError) as err:
            raise SetupFailedError(str(err)) from err

    async def loaded_in_mass(self) -> None:
        """Call after the provider has been loaded."""
        await self.discover_players()
        if self.stream is not None:
            self.stream.start()
            self.refresh_zones()

    async def unload(self, is_removed: bool = False) -> None:  # noqa: FBT001, FBT002
        """Handle unload/close of the provider."""
        if self.stream is not None:
            await self.stream.close()
        # the levels and sources of the zones stay as they are
        await self.core.stop()
        self.zones.clear()

    async def discover_players(self) -> None:
        """Register the zones that have no attached protocol."""
        for config in self._zone_configs:
            zone = self.zones.get(config.output) or ZonePlayer(self, config)
            if self.get_protocol(zone.protocol_id) is zone or not self.mass.players.wants_protocol(
                zone.protocol_id
            ):
                continue
            self.zones[config.output] = zone
            zone.refresh()
            await self.mass.players.register(zone)

    @property
    def core_address(self) -> str:
        """Return the address of the Core."""
        return cast("str", self.get_setup_value(CONF_HOST)).strip()

    @property
    def take_over(self) -> bool:
        """Return whether a zone may interrupt the music another zone plays."""
        return bool(self.get_config_value(CONF_TAKE_OVER))

    def volume_to_db(self, volume_level: int) -> float:
        """
        Return the level in dB for a volume.

        :param volume_level: The volume (0..100).
        """
        low, high = self._volume_range
        return low + (high - low) * volume_level / 100

    def db_to_volume(self, gain_db: float) -> int:
        """
        Return the volume (0..100) for a level.

        :param gain_db: The level in dB.
        """
        low, high = self._volume_range
        return max(0, min(100, round(100 * (gain_db - low) / (high - low))))

    def zones_by_id(self, protocol_ids: list[str]) -> list[ZonePlayer]:
        """
        Return the zones with the given protocol ids.

        :param protocol_ids: The ids.
        """
        return [zone for zone in self.zones.values() if zone.protocol_id in protocol_ids]

    def forget_zone(self, zone: ZonePlayer) -> None:
        """
        Let go of a zone whose player was removed.

        :param zone: The zone.
        """
        self.zones.pop(zone.output, None)

    async def release_zones(self) -> None:
        """
        Turn the zones on again that were only off to keep them out of the music.

        They are on the music input, which is silent by now.
        """
        stream = self.stream
        if stream is None or stream.leader is not None:
            return
        held, stream.held_off = stream.held_off, set()
        if all(zone.is_off for zone in self.zones.values()):
            # someone silenced the whole site
            return
        mutes = {
            output: False
            for output in held
            if (zone := self.zones.get(output)) and zone.is_off and zone.on_music_input
        }
        with suppress(QrcConnectionError, QrcError):
            await self.core.set_routes(mutes=mutes)

    def refresh_zones(self) -> None:
        """Bring the groups in line with the Core, and publish the state of every zone."""
        zones = list(self.zones.values())
        if self.core.available:
            for zone in zones:
                zone.prune_members()
            self._follow_music()
        for zone in zones:
            zone.refresh()

    def _follow_music(self) -> None:
        """Have the group of the music follow changes made outside Music Assistant."""
        if self.stream is None or (leader := self.stream.leader) is None:
            return
        for zone in self.zones.values():
            if zone is not leader and zone.on_music_input and not zone.is_off:
                # someone put this zone on the music input, where it hears the same music
                leader.join(zone)
        if self.stream.playing and not leader.on_music_input and not leader.members:
            self.logger.info("No zone is on the music input any more, so the music stops")
            self.mass.create_task(leader.stop())

    @property
    def _volume_range(self) -> tuple[int, int]:
        """Return the level in dB at volume 0 and at volume 100."""
        low = cast("int", self.get_config_value(CONF_VOLUME_MIN))
        high = cast("int", self.get_config_value(CONF_VOLUME_MAX))
        return low, max(high, low + 1)
