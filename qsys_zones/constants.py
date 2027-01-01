"""Constants of the Q-SYS Zones provider."""

from __future__ import annotations

from typing import Final

CONF_HOST: Final = "host"
CONF_PORT: Final = "port"
CONF_USERNAME: Final = "username"
CONF_PASSWORD: Final = "password"  # noqa: S105 - the key of the setting, not a password
CONF_ROUTER: Final = "router"
CONF_ZONES: Final = "zones"
CONF_INPUTS: Final = "inputs"
CONF_MUSIC_INPUT: Final = "music_input"
CONF_MUSIC_PLAYER: Final = "music_player"
CONF_VOLUME_MIN: Final = "volume_min"
CONF_VOLUME_MAX: Final = "volume_max"
CONF_TAKE_OVER: Final = "take_over"

DEFAULT_PORT: Final = 1710
DEFAULT_ROUTER: Final = "MainRouter"
# the level of a zone in dB at volume 0 and at volume 100
DEFAULT_VOLUME_MIN: Final = -60
DEFAULT_VOLUME_MAX: Final = 0

# how long the player of the music input may take to report that it plays
START_GRACE_SECONDS: Final = 15.0
# how long it has to stay silent before the music counts as over
IDLE_CONFIRM_SECONDS: Final = 2.0

INPUT_PREFIX: Final = "input_"
