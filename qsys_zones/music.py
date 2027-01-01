"""The one stream that carries the music of Music Assistant into the Core."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from typing import TYPE_CHECKING

from music_assistant_models.enums import EventType, MediaType, PlaybackState
from music_assistant_models.errors import MusicAssistantError, PlayerCommandFailed
from music_assistant_models.player import PlayerMedia

from .constants import IDLE_CONFIRM_SECONDS, START_GRACE_SECONDS

if TYPE_CHECKING:
    from collections.abc import Callable

    from music_assistant_models.event import MassEvent

    from music_assistant.models.player import Player

    from .player import ZonePlayer
    from .provider import QsysZonesProvider


class MusicStream:
    """
    Plays the music of the zones on the player that feeds an input of the router.

    A Core has one such input, so there is one piece of music at a time: the zone that started
    it leads, and other zones join it as its group.
    """

    def __init__(self, provider: QsysZonesProvider, player_id: str, router_input: int) -> None:
        """
        Initialize the stream.

        :param provider: The provider of the zones.
        :param player_id: Id of the Music Assistant player that feeds the Core.
        :param router_input: Number of the router input it arrives on.
        """
        self.player_id = player_id
        self.router_input = router_input
        self.leader: ZonePlayer | None = None
        # router outputs that are muted only to keep them out of the music that plays
        self.held_off: set[int] = set()
        # held while the use of the stream changes
        self.lock = asyncio.Lock()
        self._provider = provider
        self._mass = provider.mass
        self._seen_playing = False
        self._unsubscribe: Callable[[], None] | None = None
        self._check_timer: asyncio.TimerHandle | None = None

    @property
    def feeder(self) -> Player | None:
        """Return the player that feeds the Core, if it is there."""
        return self._mass.players.get_player(self.player_id)

    @property
    def playing(self) -> bool:
        """Return whether a zone plays Music Assistant music now."""
        return self.leader is not None

    @property
    def played_directly(self) -> bool:
        """Return whether someone plays on the feeding player itself, past the zones."""
        feeder = self.feeder
        return (
            not self.playing
            and feeder is not None
            and feeder.playback_state == PlaybackState.PLAYING
        )

    def start(self) -> None:
        """Follow the player that feeds the Core."""
        self._unsubscribe = self._mass.subscribe(
            self._on_feeder_event,
            (EventType.PLAYER_UPDATED, EventType.PLAYER_ADDED, EventType.PLAYER_REMOVED),
            self.player_id,
        )

    async def close(self) -> None:
        """Stop following the player, and stop music of ours that still plays."""
        if self._unsubscribe is not None:
            self._unsubscribe()
            self._unsubscribe = None
        if self.playing:
            with suppress(MusicAssistantError):
                await self._stop_feeder()
        self._end()
        await self._provider.release_zones()

    def check_free_for(self, zone: ZonePlayer) -> None:
        """
        Raise if something else plays on the stream and may not be interrupted.

        :param zone: The zone that wants to use the stream.
        :raises PlayerCommandFailed: If the stream is taken.
        """
        if self._provider.take_over:
            return
        if self.leader is not None and self.leader is not zone:
            leader = self.leader.display_name
            msg = (
                f"{leader} is playing, and the Q-SYS Core takes one stream of Music Assistant at a "
                f"time. Add {zone.display_name} to its group, or stop it first"
            )
            raise PlayerCommandFailed(
                msg,
                translation_key="stream_taken",
                translation_owner=self._provider.translation_owner,
                translation_args=[leader, zone.display_name],
            )
        if self.played_directly and (feeder := self.feeder) is not None:
            msg = f"{feeder.name}, which feeds the Q-SYS Core, is playing. Stop it first"
            raise PlayerCommandFailed(
                msg,
                translation_key="feeder_in_use",
                translation_owner=self._provider.translation_owner,
                translation_args=[feeder.name],
            )

    async def play(self, zone: ZonePlayer, media: PlayerMedia) -> None:
        """
        Play media for a zone and its group.

        :param zone: The zone that leads.
        :param media: The media to play.
        """
        feeder = self.feeder
        if feeder is None or not feeder.available:
            msg = f"The player that feeds the Q-SYS Core ({self.player_id}) is not available"
            raise PlayerCommandFailed(
                msg,
                translation_key="feeder_unavailable",
                translation_owner=self._provider.translation_owner,
            )
        url = await self._mass.streams.resolve_stream_url(zone.protocol_id, media)
        previous, self.leader = self.leader, zone
        self._seen_playing = False
        # without a source, so that the feeding player does not act on the queue of the zone
        self._cancel_check()
        await self._mass.players.play_media(
            self.player_id,
            PlayerMedia(
                uri=url,
                media_type=(
                    MediaType.ANNOUNCEMENT
                    if media.media_type == MediaType.ANNOUNCEMENT
                    else MediaType.FLOW_STREAM
                ),
                title=media.title,
                artist=media.artist,
                album=media.album,
                image_url=media.image_url,
            ),
        )
        if previous is not None and previous is not zone:
            previous.refresh()
        self._check_again_in(START_GRACE_SECONDS)

    async def stop(self, zone: ZonePlayer) -> None:
        """
        Stop the music, if it is that of the given zone.

        :param zone: The zone to stop.
        """
        if self.leader is zone:
            await self._stop_feeder()
            self._end()

    def abandon(self, zone: ZonePlayer) -> None:
        """
        Let go of the stream after a start that failed.

        :param zone: The zone that tried to play.
        """
        if self.leader is zone:
            self._end()

    def _end(self) -> None:
        """Let go of the stream."""
        leader, self.leader = self.leader, None
        self._cancel_check()
        if leader is not None:
            leader.refresh()
        if self.held_off:
            self._mass.create_task(self._provider.release_zones())

    def _check_again_in(self, delay: float) -> None:
        """
        Look at the feeding player again later, also if it reports nothing by then.

        :param delay: The time to wait in seconds.
        """
        self._cancel_check()
        self._check_timer = self._mass.loop.call_later(delay, self._check_idle)

    def _cancel_check(self) -> None:
        """Forget about looking at the feeding player again."""
        if self._check_timer is not None:
            self._check_timer.cancel()
            self._check_timer = None

    def _check_idle(self) -> None:
        """End the music if the feeding player still does not play."""
        self._check_timer = None
        feeder = self.feeder
        if self.playing and (
            feeder is None or not feeder.available or feeder.playback_state != PlaybackState.PLAYING
        ):
            self._end()
            self._provider.refresh_zones()

    async def _stop_feeder(self) -> None:
        """Stop the player that feeds the Core."""
        await self._mass.players.cmd_stop(self.player_id)

    def _on_feeder_event(self, event: MassEvent) -> None:
        """
        Handle an event of the player that feeds the Core.

        :param event: The event.
        """
        self._on_feeder_update()

    def _on_feeder_update(self) -> None:
        """Bring the zones in line with what the player that feeds the Core does."""
        feeder = self.feeder
        if self.playing and self.leader is not None:
            if (
                feeder is not None
                and feeder.available
                and feeder.playback_state == PlaybackState.PLAYING
            ):
                if self._taken(feeder):
                    self._end()
                else:
                    self._seen_playing = True
                    self._cancel_check()
                    self.leader.music_plays(feeder)
            elif self._seen_playing and self._check_timer is None:
                # it may only be between two streams
                self._check_again_in(IDLE_CONFIRM_SECONDS)
        self._provider.refresh_zones()

    def _taken(self, feeder: Player) -> bool:
        """
        Return whether the feeding player plays something else than the music of the zones.

        :param feeder: The feeding player.
        """
        protocol = feeder.own_protocol or next(iter(feeder.audio_protocols), None)
        media = protocol.current_media if protocol is not None else None
        # media of a queue names it as the source, the media of the zones names none
        return media is not None and media.source_id is not None
