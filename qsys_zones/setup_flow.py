"""Setup flow for the Q-SYS Zones provider."""

from __future__ import annotations

import logging
from dataclasses import replace
from typing import TYPE_CHECKING, cast

from music_assistant_models.config_entries import ConfigEntry, ConfigValueOption
from music_assistant_models.enums import ConfigEntryType

from music_assistant.models.setup_flow import SetupFlowError

from .constants import (
    CONF_HOST,
    CONF_INPUTS,
    CONF_MUSIC_INPUT,
    CONF_MUSIC_PLAYER,
    CONF_PASSWORD,
    CONF_PORT,
    CONF_ROUTER,
    CONF_USERNAME,
    CONF_ZONES,
    DEFAULT_PORT,
    DEFAULT_ROUTER,
)
from .core import ZoneConfigError, check_engine_state, log_on, parse_zones
from .qrc import QrcConnection, QrcConnectionError, QrcError

if TYPE_CHECKING:
    from music_assistant.models.setup_flow import SetupSession

LOGGER = logging.getLogger(__name__)


async def run_setup(session: SetupSession) -> None:
    """Run the setup flow: the connection first, then the zones of the design."""
    values = dict(session.context.setup_data)
    connection_entries = (
        ConfigEntry(key=CONF_HOST, type=ConfigEntryType.STRING, required=True),
        ConfigEntry(
            key=CONF_PORT,
            type=ConfigEntryType.INTEGER,
            default_value=DEFAULT_PORT,
            range=(1, 65535),
            required=False,
        ),
        ConfigEntry(key=CONF_USERNAME, type=ConfigEntryType.STRING, required=False),
        ConfigEntry(key=CONF_PASSWORD, type=ConfigEntryType.SECURE_STRING, required=False),
    )
    errors: dict[str, str | SetupFlowError] | None = None
    while True:
        values |= await session.form(
            [
                replace(entry, value=values.get(entry.key, entry.value))
                for entry in connection_entries
            ],
            step_id="connection",
            errors=errors,
            last_step=False,
        )
        try:
            await _check_connection(values)
        except (QrcConnectionError, QrcError) as err:
            errors = {"base": str(err)}
            continue
        break

    errors = None
    while True:
        values |= await session.form(
            [
                replace(entry, value=values.get(entry.key, entry.value))
                for entry in _zone_entries(session)
            ],
            step_id="zones",
            errors=errors,
            last_step=True,
        )
        try:
            parse_zones(cast("list[str]", values[CONF_ZONES]))
        except ZoneConfigError as err:
            errors = {CONF_ZONES: str(err)}
            continue
        if values.get(CONF_MUSIC_PLAYER) and not values.get(CONF_MUSIC_INPUT):
            errors = {CONF_MUSIC_INPUT: "music_input_missing"}
            continue
        try:
            # loading the provider checks the zones against the design
            await session.finish(values)
        except SetupFlowError as err:
            errors = {"base": err}
            continue
        return


async def _check_connection(values: dict[str, object]) -> None:
    """
    Connect to the Core once.

    :param values: The values of the form.
    """
    connection = QrcConnection(LOGGER, lambda _method, _params: None, lambda _changes: None)
    try:
        await connection.connect(
            str(values[CONF_HOST]).strip(), int(str(values.get(CONF_PORT) or DEFAULT_PORT))
        )
        status = await log_on(
            connection,
            cast("str | None", values.get(CONF_USERNAME)),
            cast("str | None", values.get(CONF_PASSWORD)),
        )
        check_engine_state(status)
    finally:
        await connection.close()


def _zone_entries(session: SetupSession) -> list[ConfigEntry]:
    """
    Return the fields that describe the zones.

    :param session: The setup session.
    """
    instance_id = session.context.instance_id
    players = [
        ConfigValueOption(player.player_id, title=player.name)
        for player in sorted(session.mass.players.all_players(), key=lambda item: item.name)
        # the zones themselves can not feed the Core
        if (own := player.own_protocol) is None or own.provider_id != instance_id
    ]
    return [
        ConfigEntry(
            key=CONF_ROUTER,
            type=ConfigEntryType.STRING,
            default_value=DEFAULT_ROUTER,
            required=True,
        ),
        ConfigEntry(
            key=CONF_ZONES,
            type=ConfigEntryType.STRING,
            multi_value=True,
            default_value=[],
            required=True,
        ),
        ConfigEntry(
            key=CONF_INPUTS,
            type=ConfigEntryType.STRING,
            multi_value=True,
            default_value=[],
            required=False,
        ),
        ConfigEntry(
            key=CONF_MUSIC_INPUT,
            type=ConfigEntryType.INTEGER,
            default_value=0,
            range=(0, 256),
            required=False,
        ),
        ConfigEntry(
            key=CONF_MUSIC_PLAYER,
            type=ConfigEntryType.STRING,
            options=players,
            required=False,
        ),
    ]
