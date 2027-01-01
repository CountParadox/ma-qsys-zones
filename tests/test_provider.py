"""Tests of the zones in a real server, with a simulated Core and a player that feeds it."""

from __future__ import annotations

import asyncio
import pathlib
from typing import Any

import pytest
from music_assistant_models.enums import FlowStepType, PlaybackState, PlayerFeature, ProviderTier
from music_assistant_models.errors import PlayerCommandFailed

from music_assistant.mass import MusicAssistant
from music_assistant.testing import full_mass_context

from . import DOMAIN, REPOSITORY
from .conftest import MUSIC_INPUT, Site, set_up, until
from .simulated_core import ROUTER, SimulatedCore

PLAYING, IDLE, PAUSED = PlaybackState.PLAYING, PlaybackState.IDLE, PlaybackState.PAUSED


async def test_provider_loads(mass: MusicAssistant) -> None:
    """The server loads the provider from this repository as a community provider."""
    assert mass.get_provider_manifest(DOMAIN).tier == ProviderTier.COMMUNITY


async def test_setup_says_what_is_wrong(mass: MusicAssistant, simulated: SimulatedCore) -> None:
    """Each mistake in the setup is told where it is, and can be put right."""
    flow: Any = await mass.config.setup_provider(DOMAIN)

    async def submit(**values: Any) -> Any:
        return await mass.config.submit_setup_flow(flow.flow_id, values)

    step = await submit(host="127.0.0.1", port=1)
    assert step.step_id == "connection"
    assert "can not connect" in step.errors["base"]
    step = await submit(host="127.0.0.1", port=simulated.port)
    assert step.step_id == "zones"
    step = await submit(router=ROUTER, zones=["Kitchen"])
    assert "is not a zone" in step.errors["zones"]
    step = await submit(router=ROUTER, zones=["Kitchen = 1", "Cellar = 2"])
    assert "no gain block" in step.errors["base"]
    step = await submit(router="Router", zones=["Kitchen = 1"])
    assert 'no component "Router"' in step.errors["base"]
    step = await submit(router=ROUTER, zones=["Kitchen = 1"])
    assert step.type == FlowStepType.FINISH
    assert simulated.writes == []


async def test_control_only(mass: MusicAssistant, simulated: SimulatedCore) -> None:
    """Without a player that feeds the Core, the zones are there to be controlled."""
    await set_up(mass, simulated)
    await until(lambda: len(mass.players.all_players()) >= 3)
    kitchen = next(p for p in mass.players.all_players() if p.name == "Kitchen")
    assert kitchen.available
    assert PlayerFeature.SET_MEMBERS not in kitchen.supported_features
    assert {"input_1", "input_2", "input_3"} <= {s.id for s in kitchen.source_list if not s.passive}
    await mass.players.cmd_volume_set(kitchen.player_id, 50)
    assert simulated.values["KitchenGain"]["gain"] == -30
    before = len(simulated.writes)
    await mass.config.setup_provider("tones")
    tones = next(p for p in mass.providers if p.domain == "tones")
    with pytest.raises(PlayerCommandFailed, match="No player feeds the Q-SYS Core"):
        await mass.player_queues.play_media(kitchen.player_id, f"{tones.instance_id}://track/a4")
    assert kitchen.available
    assert len(simulated.writes) == before


async def test_zones_show_the_core_and_change_nothing(site: Site) -> None:
    """Adding the provider shows the zones as they are, and writes nothing to the Core."""
    site.core.values["KitchenGain"]["gain"] = -12.0
    site.core.values["HallGain"]["mute"] = True
    site.core.values[ROUTER]["mute.3"] = True
    await until(lambda: site.kitchen.volume_level == 80 and site.patio.volume_muted)
    assert site.hall.volume_muted
    assert not site.kitchen.volume_muted
    assert site.kitchen.active_source == "input_1"
    names = {source.id: source.name for source in site.kitchen.source_list}
    assert names["input_1"] == "Radio"
    # a zone the router keeps silent is off
    assert (site.hall.playback_state, site.patio.playback_state) == (PLAYING, IDLE)
    assert site.core.writes == []


async def test_volume_and_mute(site: Site) -> None:
    """Volume and mute reach the gain of the zone, and a wall panel reaches the player."""
    players = site.mass.players
    await players.cmd_volume_set(site.kitchen.player_id, 75)
    await players.cmd_volume_set(site.hall.player_id, 100)
    await players.cmd_volume_mute(site.kitchen.player_id, True)
    assert site.core.writes == [
        ("KitchenGain", "gain", -15.0),
        ("HallGain", "gain", 0.0),
        ("KitchenGain", "mute", True),
    ]
    await until(lambda: site.kitchen.volume_level == 75 and site.kitchen.volume_muted)
    site.core.values["KitchenGain"].update({"gain": -30.0, "mute": False})
    await until(lambda: site.kitchen.volume_level == 50 and not site.kitchen.volume_muted)
    # louder than volume 100 stays as it is until someone sets it
    site.core.values["HallGain"]["gain"] = 5.0
    await asyncio.sleep(0.4)
    assert site.hall.volume_level == 100
    assert site.core.values["HallGain"]["gain"] == 5


async def test_unmute_turns_a_zone_on(site: Site) -> None:
    """Unmuting a zone that the router keeps silent makes it heard."""
    site.core.values[ROUTER]["mute.1"] = True
    site.core.values["KitchenGain"]["mute"] = True
    await until(lambda: site.kitchen.volume_muted and site.kitchen.playback_state == IDLE)
    await site.mass.players.cmd_volume_mute(site.kitchen.player_id, False)
    await until(lambda: not site.kitchen.volume_muted)
    assert site.router("mute", 1) is False
    assert site.core.values["KitchenGain"]["mute"] is False


async def test_source(site: Site) -> None:
    """A source is selected on the router, and stopping it turns the zone off."""
    players = site.mass.players
    await players.select_source(site.kitchen.player_id, "input_3")
    assert (site.router("select", 1), site.router("mute", 1)) == (3, False)
    assert site.router("select", 2) == 1
    await until(lambda: site.kitchen.active_source == "input_3")
    await players.cmd_stop(site.kitchen.player_id)
    assert (site.router("select", 1), site.router("mute", 1)) == (3, True)
    await until(lambda: site.kitchen.playback_state == IDLE)
    assert site.router("mute", 2) is False


async def test_play(site: Site) -> None:
    """Music on a zone goes to the player that feeds the Core, and only that zone hears it."""
    # left on the music input by someone: it would play along
    site.core.values[ROUTER]["select.3"] = MUSIC_INPUT
    site.core.values[ROUTER]["mute.1"] = True
    await until(lambda: site.patio.playback_state == IDLE)
    await site.play(site.kitchen)
    assert (site.router("select", 1), site.router("mute", 1)) == (MUSIC_INPUT, False)
    assert (site.router("select", 2), site.router("mute", 2)) == (1, False)
    assert site.router("mute", 3) is True
    assert not [write for write in site.core.writes if write[1] == "gain"]
    # real audio, in the format of the player that fetches it
    await until(lambda: site.stream_receiver.received > 100_000)
    assert site.stream_receiver.content_type == "audio/mpeg"
    assert site.kitchen.playback_state == PLAYING
    assert site.kitchen.current_media is not None
    assert site.kitchen.current_media.title == "Tone A4"
    assert site.hall.active_source == "input_1"

    await site.mass.players.cmd_stop(site.kitchen.player_id)
    assert site.feeder.playback_state == IDLE
    await until(lambda: site.kitchen.playback_state == IDLE)
    assert site.router("mute", 1) is False


async def test_pause_plays_on_from_there(site: Site) -> None:
    """Pausing stops the stream, and playing goes on at the same position."""
    players, queue = site.mass.players, site.mass.player_queues.get(site.kitchen.player_id)
    assert queue is not None
    await site.play(site.kitchen)
    await asyncio.sleep(2.5)
    await players.cmd_pause(site.kitchen.player_id)
    await until(lambda: site.kitchen.playback_state == PAUSED)
    assert site.feeder.playback_state == IDLE
    await players.cmd_play(site.kitchen.player_id)
    await until(lambda: site.kitchen.playback_state == PLAYING)
    await asyncio.sleep(0.6)
    assert 2 < queue.corrected_elapsed_time < 5


async def test_end_of_the_music(site: Site) -> None:
    """Music that is over makes the zone idle, and leaves it where it is."""
    await site.play(site.kitchen)
    await until(lambda: site.stream_receiver.received)
    site.stream_receiver.end()
    await until(lambda: site.kitchen.playback_state == IDLE)
    assert site.router("mute", 1) is False
    await site.play(site.hall)
    assert site.hall.playback_state == PLAYING


async def test_group(site: Site) -> None:
    """Zones play together on one stream, each with its own volume, and leave one by one."""
    players = site.mass.players
    await site.play(site.kitchen)
    await players.cmd_set_members(
        site.kitchen.player_id, [site.hall.player_id, site.patio.player_id]
    )
    await until(lambda: len(site.kitchen.group_members) == 3)
    assert [site.router("select", output) for output in (1, 2, 3)] == [MUSIC_INPUT] * 3
    assert site.hall.synced_to == site.kitchen.player_id
    assert site.hall.playback_state == PLAYING
    assert len(site.stream_receiver.played) == 1
    await players.cmd_volume_set(site.hall.player_id, 25)
    assert site.core.values["HallGain"]["gain"] == -45
    assert site.core.values["KitchenGain"]["gain"] == -20

    await players.cmd_ungroup(site.hall.player_id)
    await until(lambda: len(site.kitchen.group_members) == 2)
    assert site.router("mute", 2) is True
    await until(lambda: site.hall.synced_to is None and site.hall.playback_state == IDLE)
    assert site.kitchen.playback_state == PLAYING

    # the group stays for the next music
    await players.cmd_stop(site.kitchen.player_id)
    await until(lambda: site.patio.playback_state == IDLE)
    await site.play(site.kitchen, "a5")
    assert site.router("mute", 3) is False
    assert site.router("mute", 2) is True
    await until(lambda: site.patio.playback_state == PLAYING)


async def test_saved_group(site: Site) -> None:
    """A group saved in Music Assistant plays on all its zones, and its slider moves them all."""
    players, queues = site.mass.players, site.mass.player_queues
    zones = [site.kitchen, site.hall, site.patio]
    for zone, volume in zip(zones, (80, 40, 20), strict=True):
        await players.cmd_volume_set(zone.player_id, volume)
    site.core.values["PatioGain"]["mute"] = True
    await until(lambda: site.patio.volume_muted)
    created = await players.create_group_player(
        "sync_group", "Everywhere", [zone.player_id for zone in zones], dynamic=False
    )
    group = players.get_player(created.player_id)
    assert group is not None
    await site.play(group)
    await until(lambda: group.playback_state == PLAYING)
    assert [site.router("select", output) for output in (1, 2, 3)] == [MUSIC_INPUT] * 3
    assert all(zone.playback_state == PLAYING for zone in zones)
    assert len(site.stream_receiver.played) == 1
    assert [zone.volume_level for zone in zones] == [80, 40, 20]
    assert site.patio.volume_muted

    # the slider shows the loudest zone, and keeps the balance
    await until(lambda: group.group_volume == 80)
    await players.cmd_group_volume(group.player_id, 40)
    await until(lambda: [zone.volume_level for zone in zones] == [40, 20, 10])
    await players.cmd_group_volume(group.player_id, 0)
    await players.cmd_group_volume(group.player_id, 80)
    await until(lambda: [zone.volume_level for zone in zones] == [80, 40, 20])
    await players.cmd_volume_set(site.hall.player_id, 60)
    assert site.kitchen.volume_level == 80

    # the zones stay on afterwards, for whatever comes next
    await players.cmd_stop(group.player_id)
    await until(lambda: site.feeder.playback_state == IDLE)
    await until(lambda: not any(site.router("mute", output) for output in (1, 2, 3)))
    await queues.resume(group.player_id)
    await until(lambda: all(zone.playback_state == PLAYING for zone in zones))
    site.core.values[ROUTER]["select.1"] = 3
    await until(lambda: not site.kitchen.synced_to and site.router("select", 1) == 3)
    await asyncio.sleep(0.5)
    await players.cmd_stop(group.player_id)
    await until(lambda: site.feeder.playback_state == IDLE)
    await asyncio.sleep(0.5)
    assert not any(site.router("mute", output) for output in (1, 2, 3))


async def test_group_before_playing(site: Site) -> None:
    """Zones that are grouped share the source of the first one, or wait for music when off."""
    players = site.mass.players
    await players.select_source(site.kitchen.player_id, "input_3")
    await players.cmd_set_members(site.kitchen.player_id, [site.hall.player_id])
    await until(lambda: site.hall.synced_to == site.kitchen.player_id)
    assert site.router("select", 2) == 3
    await players.cmd_ungroup(site.hall.player_id)
    await players.cmd_stop(site.kitchen.player_id)
    await until(lambda: site.kitchen.playback_state == IDLE)

    await players.cmd_set_members(site.kitchen.player_id, [site.hall.player_id])
    await until(lambda: site.hall.synced_to == site.kitchen.player_id)
    assert [site.router("select", output) for output in (1, 2)] == [MUSIC_INPUT] * 2
    await site.play(site.kitchen)
    await until(lambda: site.hall.playback_state == PLAYING)


async def test_one_stream_at_a_time(site: Site) -> None:
    """A second zone can not start other music, and nothing changes for anyone."""
    await site.play(site.kitchen)
    before = dict(site.core.values[ROUTER])
    with pytest.raises(PlayerCommandFailed, match="Kitchen is playing"):
        await site.play(site.hall)
    assert site.core.values[ROUTER] == before
    assert site.kitchen.playback_state == PLAYING
    assert len(site.stream_receiver.played) == 1
    # the zone that plays can change its own music
    await site.play(site.kitchen, "a5")
    assert len(site.stream_receiver.played) == 2


async def test_take_over(site: Site) -> None:
    """When it is allowed, other music takes the place of what plays."""
    await site.mass.config.save_provider_config(
        DOMAIN, {"take_over": True}, instance_id=site.instance_id
    )
    await until(lambda: site.hall.available)
    await site.play(site.kitchen)
    await site.play(site.hall)
    await until(lambda: site.kitchen.playback_state == IDLE)
    assert site.hall.playback_state == PLAYING
    assert (site.router("mute", 1), site.router("mute", 2)) == (True, False)
    assert site.feeder.playback_state == PLAYING


async def test_feeder_used_directly(site: Site) -> None:
    """Music someone plays on the feeding player itself is not interrupted, and shows."""
    await site.play(site.feeder)
    with pytest.raises(PlayerCommandFailed, match="Stream receiver"):
        await site.play(site.hall)
    site.core.values[ROUTER]["select.1"] = MUSIC_INPUT
    await until(lambda: site.kitchen.active_source == f"input_{MUSIC_INPUT}")
    await site.mass.players.cmd_stop(site.feeder.player_id)
    await until(lambda: site.kitchen.playback_state == IDLE)

    # and taking it over from a zone lets go of that zone
    await site.play(site.kitchen)
    await site.play(site.feeder)
    await until(lambda: site.kitchen.active_source == f"input_{MUSIC_INPUT}")
    assert site.feeder.playback_state == PLAYING


async def test_wall_panel_changes_the_group(site: Site) -> None:
    """A zone that gets another source on a wall panel leaves, one that joins is shown."""
    players = site.mass.players
    await site.play(site.kitchen)
    await players.cmd_set_members(site.kitchen.player_id, [site.hall.player_id])
    await until(lambda: site.hall.synced_to)
    site.core.values[ROUTER]["select.2"] = 1
    await until(lambda: site.hall.synced_to is None)
    assert site.hall.active_source == "input_1"
    site.core.values[ROUTER]["select.3"] = MUSIC_INPUT
    await until(lambda: site.patio.synced_to == site.kitchen.player_id)
    # the music goes on for the others when the first zone leaves
    site.core.values[ROUTER]["select.1"] = 3
    await asyncio.sleep(0.5)
    assert site.feeder.playback_state == PLAYING
    # and ends with the last one
    site.core.values[ROUTER]["select.3"] = 3
    await until(lambda: site.feeder.playback_state == IDLE)
    await until(lambda: site.kitchen.active_source == "input_3")


async def test_mute_all_keeps_the_music(site: Site) -> None:
    """Muting every zone and back, as a wall panel does, leaves the music and its group."""
    await site.play(site.kitchen)
    await site.mass.players.cmd_set_members(site.kitchen.player_id, [site.hall.player_id])
    await until(lambda: site.hall.synced_to)
    site.core.values[ROUTER].update({f"mute.{output}": True for output in range(1, 5)})
    await until(lambda: site.kitchen.volume_muted)
    await asyncio.sleep(0.4)
    assert site.feeder.playback_state == PLAYING
    site.core.values[ROUTER].update({f"mute.{output}": False for output in range(1, 5)})
    await until(lambda: site.hall.synced_to == site.kitchen.player_id)
    assert not site.kitchen.volume_muted
    assert len(site.stream_receiver.played) == 1


async def test_source_for_the_group(site: Site) -> None:
    """Another source on the first zone of a group stops the music and goes to all of them."""
    players = site.mass.players
    await site.play(site.kitchen)
    await players.cmd_set_members(site.kitchen.player_id, [site.hall.player_id])
    await until(lambda: site.hall.synced_to)
    await players.select_source(site.kitchen.player_id, "input_3")
    assert [site.router("select", output) for output in (1, 2)] == [3, 3]
    assert site.feeder.playback_state == IDLE
    await until(lambda: site.kitchen.active_source == "input_3")


async def test_lost_core(site: Site) -> None:
    """Zones of a Core that is gone are unavailable, and come back with it."""
    await site.core.stop()
    await until(lambda: not site.kitchen.available)
    await site.core.start()
    await until(lambda: site.kitchen.available)
    await site.mass.players.cmd_volume_set(site.kitchen.player_id, 50)
    assert site.core.values["KitchenGain"]["gain"] == -30


async def test_feeder_that_fails(site: Site) -> None:
    """A start that fails is told, and the zone does not show as playing."""
    site.stream_receiver.fail = True
    with pytest.raises(Exception, match="broken"):
        await site.play(site.kitchen)
    await until(lambda: site.kitchen.playback_state == IDLE)
    site.stream_receiver.fail = False
    await site.play(site.hall)
    assert site.hall.playback_state == PLAYING


async def test_reload_and_removal_leave_the_core_alone(site: Site) -> None:
    """Restarting or removing the provider does not touch what the zones hear."""
    await site.mass.config.save_provider_config(
        DOMAIN, {"volume_max": 6}, instance_id=site.instance_id
    )
    await until(lambda: site.kitchen.volume_level == 61)
    await site.mass.config.remove_provider_config(site.instance_id)
    await asyncio.sleep(0.5)
    assert site.core.writes == []


async def test_server_stop_leaves_the_core_alone(
    tmp_path: pathlib.Path, simulated: SimulatedCore
) -> None:
    """Stopping the server does not turn off a zone that has another source."""
    async with full_mass_context(tmp_path, dev_providers_paths=(REPOSITORY,)) as server:
        await set_up(server, simulated)
        await until(lambda: any(p.playback_state == PLAYING for p in server.players.all_players()))
    assert simulated.writes == []


async def test_player_that_feeds_is_added_later(
    mass: MusicAssistant, simulated: SimulatedCore
) -> None:
    """Zones that were only controlled can play once a player that feeds the Core is picked."""
    instance_id = await set_up(mass, simulated)
    await mass.config.setup_provider("tones")
    await mass.config.setup_provider("feeder")
    await until(lambda: any(p.name == "Stream receiver" for p in mass.players.all_players()))
    feeder = next(p for p in mass.players.all_players() if p.name == "Stream receiver")
    step: Any = await mass.config.reconfigure_provider(instance_id)
    assert next(e for e in step.entries if e.key == "host").value == "127.0.0.1"
    step = await mass.config.submit_setup_flow(
        step.flow_id, {"host": "127.0.0.1", "port": simulated.port}
    )
    zones = next(entry for entry in step.entries if entry.key == "zones").value
    assert zones == ["Kitchen = 1", "Hall = 2", "Patio = 3"]
    options = next(entry for entry in step.entries if entry.key == "music_player").options
    assert [option.title for option in options] == ["Stream receiver"]
    step = await mass.config.submit_setup_flow(
        step.flow_id,
        {
            "router": ROUTER,
            "zones": zones,
            "inputs": [],
            "music_input": MUSIC_INPUT,
            "music_player": feeder.player_id,
        },
    )
    assert step.type == FlowStepType.FINISH, step
    kitchen = next(p for p in mass.players.all_players() if p.name == "Kitchen")
    await until(lambda: kitchen.available)
    tones = next(p for p in mass.providers if p.domain == "tones")
    await mass.player_queues.play_media(kitchen.player_id, f"{tones.instance_id}://track/a4")
    await until(lambda: kitchen.playback_state == PLAYING)
    assert simulated.values[ROUTER]["select.1"] == MUSIC_INPUT
    assert feeder.playback_state == PLAYING
