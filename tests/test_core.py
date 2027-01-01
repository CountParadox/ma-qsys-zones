"""Tests of the link to the Core, against a simulated one."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncGenerator, Callable
from unittest.mock import patch

import pytest

from qsys_zones import core as core_module
from qsys_zones import qrc
from qsys_zones.core import (
    CoreSettings,
    ZoneConfig,
    ZoneConfigError,
    ZoneCore,
    find_gain,
    parse_zones,
)
from qsys_zones.qrc import QrcConnectionError, QrcError

from .simulated_core import ROUTER, SimulatedCore

LOGGER = logging.getLogger(__name__)
ZONES = ["Kitchen = 1", "Hall=2", "Patio = 3 : PatioGain"]


@pytest.fixture(autouse=True)
def fast_reconnect() -> object:
    """Reconnect without the wait."""
    with patch.object(core_module, "RECONNECT_MIN_SECONDS", 0.05):
        yield


@pytest.fixture
async def simulated() -> AsyncGenerator[SimulatedCore]:
    """Return a running simulated Core."""
    core = SimulatedCore()
    await core.start()
    yield core
    await core.stop()


def _link(simulated: SimulatedCore, zones: list[str] | None = None, **kwargs: str) -> ZoneCore:
    """Return a link to the simulated Core that is not started."""
    settings = CoreSettings(
        "127.0.0.1", simulated.port, ROUTER, parse_zones(zones or ZONES), **kwargs
    )
    return ZoneCore(LOGGER, settings, lambda: None)


@pytest.fixture
async def link(simulated: SimulatedCore) -> AsyncGenerator[ZoneCore]:
    """Return a link that is up."""
    zone_core = _link(simulated)
    await zone_core.start()
    yield zone_core
    await zone_core.stop()


async def until(condition: Callable[[], bool]) -> None:
    """Wait for something to become true."""
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.01)


def test_zones_are_parsed() -> None:
    """Names with spaces, and gains with a code name, are read."""
    assert parse_zones(["Play Room = 5", " Terrace=6: SpareGain2 ", ""]) == [
        ZoneConfig("Play Room", 5),
        ZoneConfig("Terrace", 6, "SpareGain2"),
    ]


@pytest.mark.parametrize(
    "zones",
    [[], ["Kitchen"], ["Kitchen = x"], ["= 1"], ["A = 0"], ["A=1", "B=1"], ["A=1:G", "B=2:G"]],
)
def test_wrong_zones_are_refused(zones: list[str]) -> None:
    """A list that can not be right is refused."""
    with pytest.raises(ZoneConfigError):
        parse_zones(zones)


def test_gain_is_found_by_name() -> None:
    """The gain of a zone is found by the first word of the zone."""
    blocks = [
        ("HallGain", "gain"),
        ("PlayZoneGain", "gain"),
        ("OfficeGain", "gain"),
        ("OfficeMicGain", "gain"),
        ("GardenDelay", "delay"),
        ("ShopMusicGain", "gain"),
        ("ShopVoiceGain", "gain"),
    ]
    assert find_gain("Halls", blocks) == "HallGain"
    assert find_gain("Play Room", blocks) == "PlayZoneGain"
    assert find_gain("Office", blocks) == "OfficeGain"
    with pytest.raises(ZoneConfigError, match="no gain block"):
        find_gain("Garden", blocks)
    with pytest.raises(ZoneConfigError, match="ShopMusicGain, ShopVoiceGain"):
        find_gain("Shop", blocks)


async def test_state_is_read_and_nothing_is_written(
    simulated: SimulatedCore, link: ZoneCore
) -> None:
    """Connecting reads the zones and leaves the Core as it was."""
    assert link.available
    assert [zone.gain_name for zone in link.zones.values()] == [
        "KitchenGain",
        "HallGain",
        "PatioGain",
    ]
    assert link.zones[1].gain_db == -20
    assert (link.zones[1].gain_min, link.zones[1].gain_max) == (-60, 20)
    assert link.zones[1].input == 1
    await asyncio.sleep(0.3)
    assert simulated.writes == []


async def test_commands_reach_only_their_zone(simulated: SimulatedCore, link: ZoneCore) -> None:
    """A command writes the control it is about, and nothing else."""
    await link.set_gain(2, -12.5)
    await link.set_gain_muted(1, muted=True)
    await link.set_routes({1: 2}, {3: True})
    assert simulated.writes == [
        ("HallGain", "gain", -12.5),
        ("KitchenGain", "mute", True),
        (ROUTER, "select.1", 2),
        (ROUTER, "mute.3", True),
    ]
    assert link.zones[1].muted
    assert link.zones[3].muted
    assert not link.zones[2].muted


async def test_gain_stays_within_the_block(simulated: SimulatedCore, link: ZoneCore) -> None:
    """A level beyond the range of the gain block is brought back into it."""
    await link.set_gain(1, 50)
    await link.set_gain(2, -99)
    assert simulated.values["KitchenGain"]["gain"] == 20
    assert simulated.values["HallGain"]["gain"] == -60


async def test_changes_made_elsewhere_are_followed(
    simulated: SimulatedCore, link: ZoneCore
) -> None:
    """A change on a wall panel or a kiosk shows."""
    simulated.values["KitchenGain"]["gain"] = -7.0
    simulated.values[ROUTER]["select.2"] = 3
    simulated.values[ROUTER]["mute.3"] = True
    await until(lambda: link.zones[1].gain_db == -7)
    assert link.zones[2].input == 3
    assert link.zones[3].router_muted


async def test_change_that_is_undone_at_once(simulated: SimulatedCore, link: ZoneCore) -> None:
    """A change that someone undoes before the Core reported it is not missed."""
    await link.set_gain_muted(1, muted=True)
    simulated.values["KitchenGain"]["mute"] = False
    await until(lambda: not link.zones[1].muted)


async def test_zones_are_polled_without_a_change_group(simulated: SimulatedCore) -> None:
    """A Core without a change group to spare is read over and over."""
    simulated.max_change_groups = 0
    link = _link(simulated)
    with patch.object(core_module, "FALLBACK_POLL_SECONDS", 0.05):
        await link.start()
        simulated.values["HallGain"]["mute"] = True
        await until(lambda: link.zones[2].muted)
    await link.stop()


async def test_link_comes_back(simulated: SimulatedCore, link: ZoneCore) -> None:
    """A lost Core makes the zones unavailable, and they come back with its state."""
    await simulated.stop()
    await until(lambda: not link.available)
    with pytest.raises(QrcConnectionError):
        await link.set_gain(1, -10)
    simulated.values["KitchenGain"]["gain"] = -3.0
    await simulated.start()
    await until(lambda: link.available)
    assert link.zones[1].gain_db == -3
    await link.set_gain(1, -10)
    assert simulated.values["KitchenGain"]["gain"] == -10


async def test_other_design_is_read_again(simulated: SimulatedCore, link: ZoneCore) -> None:
    """A design that was pushed to the Core is checked and read from the start."""
    del simulated.values["HallGain"], simulated.types["HallGain"]
    simulated.design_code = "design-2"
    simulated.announce()
    await until(lambda: link.problem is not None and "Hall" in link.problem)
    assert not link.available
    simulated.types["HallGain"] = "gain"
    simulated.values["HallGain"] = {"gain": -1.0, "mute": False}
    await until(lambda: link.available)
    assert link.zones[2].gain_db == -1


async def test_standby_is_not_used(simulated: SimulatedCore, link: ZoneCore) -> None:
    """A Core that goes on standby is let go of."""
    simulated.state = "Standby"
    simulated.announce()
    await until(lambda: link.problem is not None and "standby" in link.problem)
    assert not link.available


async def test_silent_core_is_noticed(simulated: SimulatedCore) -> None:
    """A Core that stops answering is seen as gone."""
    with (
        patch.object(qrc, "KEEPALIVE_INTERVAL", 0.05),
        patch.object(qrc, "REQUEST_TIMEOUT", 0.2),
    ):
        link = _link(simulated)
        await link.start()
        await until(lambda: "NoOp" in simulated.requests)
        simulated.silent = True
        await until(lambda: not link.available)
        simulated.silent = False
        await until(lambda: link.available)
        await link.stop()


async def test_access_control() -> None:
    """A Core with access control needs the right user."""
    simulated = SimulatedCore(login=("music", "1234"))
    await simulated.start()
    with pytest.raises(QrcError, match="access control"):
        await _link(simulated).start()
    with pytest.raises(QrcError):
        await _link(simulated, username="music", password="0000").start()
    link = _link(simulated, username="music", password="1234")
    await link.start()
    assert link.available
    await link.stop()
    await simulated.stop()


@pytest.mark.parametrize(
    ("zones", "message"),
    [
        (["Cellar = 4"], "no gain block"),
        (["Kitchen = 9"], "no output 9"),
        (["Kitchen = 1 : Nothing"], "no component"),
        (["Kitchen = 1 : TempSource"], "not a gain block"),
        (["Kitchen = 1", "Hall = 2 : KitchenGain"], "same gain"),
    ],
)
async def test_settings_that_do_not_fit(
    simulated: SimulatedCore, zones: list[str], message: str
) -> None:
    """Settings that do not fit the design say what is wrong, and write nothing."""
    with pytest.raises(ZoneConfigError, match=message):
        await _link(simulated, zones).start()
    assert simulated.writes == []


async def test_core_that_is_not_there() -> None:
    """An address without a Core says so."""
    simulated = SimulatedCore()
    await simulated.start()
    await simulated.stop()
    with pytest.raises(QrcConnectionError, match="can not connect"):
        await _link(simulated).start()
