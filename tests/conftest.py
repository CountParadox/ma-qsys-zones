"""
Fixtures: a started server with this provider, a player that fetches its stream and some music.

`mass` comes from the server; here it also gets the providers in tests/providers.
"""

from __future__ import annotations

import asyncio
import pathlib
from collections.abc import AsyncGenerator, Callable
from dataclasses import dataclass
from typing import Any

import pytest
from music_assistant_models.enums import FlowStepType

from music_assistant.mass import MusicAssistant
from music_assistant.models.player import Player
from music_assistant.testing import full_mass_context

from . import DOMAIN, REPOSITORY
from .simulated_core import ROUTER, SimulatedCore

pytest_plugins = ["music_assistant.testing"]

MUSIC_INPUT = 2


@pytest.fixture
async def mass(tmp_path: pathlib.Path) -> AsyncGenerator[MusicAssistant]:
    """Return a started server with the providers of this repository and its tests."""
    async with full_mass_context(
        tmp_path, dev_providers_paths=(REPOSITORY, REPOSITORY / "tests" / "providers")
    ) as server:
        yield server


@pytest.fixture
async def simulated() -> AsyncGenerator[SimulatedCore]:
    """Return a running simulated Core."""
    core = SimulatedCore()
    await core.start()
    yield core
    await core.stop()


async def until(condition: Callable[[], Any], seconds: float = 10) -> None:
    """Wait for something to become true."""
    async with asyncio.timeout(seconds):
        while not condition():
            await asyncio.sleep(0.02)


async def set_up(mass: MusicAssistant, simulated: SimulatedCore, **values: Any) -> str:
    """Go through the setup flow as a user does, and return the id of the instance."""
    step = await mass.config.setup_provider(DOMAIN)
    assert step.step_id == "connection"
    step = await mass.config.submit_setup_flow(
        step.flow_id, {"host": "127.0.0.1", "port": simulated.port}
    )
    assert step.step_id == "zones", step
    step = await mass.config.submit_setup_flow(
        step.flow_id,
        {
            "router": ROUTER,
            "zones": ["Kitchen = 1", "Hall = 2", "Patio = 3"],
            "inputs": ["Radio", "Music Assistant", "Microphone"],
            **values,
        },
    )
    assert step.type == FlowStepType.FINISH, step
    assert step.result is not None
    return str(step.result["instance_id"])


@dataclass
class Site:
    """A server with zones of a simulated Core, and a player that feeds it."""

    mass: MusicAssistant
    core: SimulatedCore
    instance_id: str
    kitchen: Player
    hall: Player
    patio: Player
    feeder: Player

    def router(self, control: str, output: int) -> Any:
        """Return a control of the router."""
        return self.core.values[ROUTER][f"{control}.{output}"]

    @property
    def stream_receiver(self) -> Any:
        """Return the protocol of the player that feeds the Core."""
        return self.feeder.own_protocol

    async def play(self, player: Player, track: str = "a4") -> None:
        """Play music on a player, as a user does."""
        provider = next(p for p in self.mass.providers if p.domain == "tones")
        await self.mass.player_queues.play_media(
            player.player_id, f"{provider.instance_id}://track/{track}"
        )


@pytest.fixture
async def site(mass: MusicAssistant, simulated: SimulatedCore) -> Site:
    """Return a server that is set up to play on the zones."""
    await mass.config.setup_provider("tones")
    await mass.config.setup_provider("feeder")
    await until(lambda: any(p.name == "Stream receiver" for p in mass.players.all_players()))
    players = {player.name: player for player in mass.players.all_players()}
    feeder = players["Stream receiver"]
    instance_id = await set_up(
        mass, simulated, music_input=MUSIC_INPUT, music_player=feeder.player_id
    )
    await until(lambda: len(mass.players.all_players()) >= 4)
    players = {player.name: player for player in mass.players.all_players()}
    return Site(
        mass,
        simulated,
        instance_id,
        players["Kitchen"],
        players["Hall"],
        players["Patio"],
        feeder,
    )
