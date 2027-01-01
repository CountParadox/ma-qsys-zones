"""The zones of a Q-SYS design, read from and written to the Core."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

from .qrc import (
    ERROR_CHANGE_GROUPS_EXHAUSTED,
    ERROR_LOGON_REQUIRED,
    QrcConnection,
    QrcConnectionError,
    QrcError,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

AUTO_POLL_SECONDS: Final = 0.2
# how often to read the controls when the Core has no change group left
FALLBACK_POLL_SECONDS: Final = 1.0
# how soon after a change of ours, and how often besides, to read every control again
CONFIRM_SECONDS: Final = 0.5
RESYNC_SECONDS: Final = 30.0
RECONNECT_MIN_SECONDS: Final = 1.0
RECONNECT_MAX_SECONDS: Final = 30.0


class ZoneConfigError(Exception):
    """A setting does not fit the design that runs on the Core."""


@dataclass(frozen=True)
class ZoneConfig:
    """A zone as the user described it."""

    name: str
    output: int
    # code name of the gain block, None to look for it in the design
    gain: str | None = None


@dataclass(frozen=True)
class CoreSettings:
    """Where a Core is, and which blocks of its design make up the zones."""

    host: str
    port: int
    # code name of the router block that feeds the zones
    router: str
    zones: list[ZoneConfig]
    # only for a Core with access control
    username: str | None = None
    password: str | None = None
    # name of the change group to make on the Core
    group_id: str = "music-assistant"


@dataclass
class ZoneState:
    """What the Core reports about a zone."""

    config: ZoneConfig
    gain_name: str = ""
    gain_db: float = 0.0
    gain_min: float = -100.0
    gain_max: float = 20.0
    gain_muted: bool = False
    router_muted: bool = False
    input: int = 0

    @property
    def muted(self) -> bool:
        """Return whether the zone is silent, by its gain or by the router."""
        return self.gain_muted or self.router_muted


@dataclass
class _Component:
    """A named component of the design."""

    name: str
    type: str


def parse_zone(text: str) -> ZoneConfig:
    """
    Parse a zone written as "Name = output" or "Name = output : gain".

    :param text: The text of the user.
    :raises ZoneConfigError: If the text can not be read.
    """
    name, separator, rest = text.partition("=")
    output, _, gain = rest.partition(":")
    name, output, gain = name.strip(), output.strip(), gain.strip()
    if not (separator and name and output.isdecimal() and int(output) > 0):
        msg = (
            f'"{text.strip()}" is not a zone. Write it as "Name = router output", '
            'or "Name = router output : gain code name"'
        )
        raise ZoneConfigError(msg)
    return ZoneConfig(name, int(output), gain or None)


def parse_zones(texts: Iterable[str]) -> list[ZoneConfig]:
    """
    Parse the list of zones.

    :param texts: One text per zone.
    :raises ZoneConfigError: If a text can not be read, or two zones share an output or gain.
    """
    zones = [parse_zone(text) for text in texts if text.strip()]
    if not zones:
        msg = "Add at least one zone"
        raise ZoneConfigError(msg)
    for attribute, label in (("output", "router output"), ("gain", "gain"), ("name", "name")):
        seen: dict[Any, str] = {}
        for zone in zones:
            value = getattr(zone, attribute)
            if value is None:
                continue
            if value in seen:
                msg = f"{seen[value]} and {zone.name} have the same {label}: {value}"
                raise ZoneConfigError(msg)
            seen[value] = zone.name
    return zones


def find_gain(zone_name: str, components: Iterable[tuple[str, str]]) -> str:
    """
    Return the code name of the gain block that belongs to a zone.

    The first word of the zone, without a plural s, has to be in the code name: "Halls" finds
    HallGain and HallsGain, "Play Room" finds PlayZoneGain. More than one match that is not
    named exactly like that is an error, as a guess could change the level of another room.

    :param zone_name: Name of the zone.
    :param components: Code name and type of the components of the design.
    :raises ZoneConfigError: If there is no gain block, or more than one.
    """
    key = zone_name.split(maxsplit=1)[0].lower().removesuffix("s")
    matches = [name for name, kind in components if "gain" in kind.lower() and key in name.lower()]
    exact = {f"{key}gain", f"{key}sgain", f"{key}zonegain"}
    preferred = [name for name in matches if name.lower().replace("_", "") in exact]
    found = preferred if len(preferred) == 1 else matches
    if len(found) == 1:
        return found[0]
    reason = (
        f"more than one gain block fits it ({', '.join(sorted(found))})"
        if found
        else "no gain block in the design is named after it"
    )
    msg = f'Zone "{zone_name}": {reason}. Add the code name of its gain after a colon'
    raise ZoneConfigError(msg)


class ZoneCore:
    """
    Keeps the zones of a design in step with a Core.

    Connects by itself, and again whenever the connection is lost.
    """

    def __init__(
        self, logger: logging.Logger, settings: CoreSettings, on_update: Callable[[], None]
    ) -> None:
        """
        Initialize the link to the Core.

        :param logger: Logger to report to.
        :param settings: Where the Core is, and what its zones are.
        :param on_update: Called when the state of a zone, or of the link, changed.
        """
        self.zones = {zone.output: ZoneState(zone) for zone in settings.zones}
        self.available = False
        # why the zones are not available
        self.problem: str | None = None
        self._logger = logger
        self._host = settings.host
        self._router = settings.router
        self._settings = settings
        self._on_update = on_update
        self._group_id = settings.group_id
        self._connection: QrcConnection | None = None
        self._design_code: str | None = None
        self._written = asyncio.Event()
        self._run_task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        """
        Connect once, and keep the link up from then on.

        :raises QrcConnectionError: If the Core can not be reached.
        :raises QrcError: If the Core refuses the login or a request.
        :raises ZoneConfigError: If the settings do not fit the design.
        """
        connection = await self._open()
        self._run_task = asyncio.create_task(self._run(connection))

    async def stop(self) -> None:
        """Close the link."""
        if self._run_task is not None:
            self._run_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._run_task
            self._run_task = None
        await self._drop()

    async def set_gain(self, output: int, gain_db: float) -> None:
        """
        Set the level of a zone.

        :param output: Router output of the zone.
        :param gain_db: The level in dB, kept within what the gain block allows.
        """
        zone = self.zones[output]
        value = round(max(zone.gain_min, min(zone.gain_max, gain_db)), 2)
        await self._set(zone.gain_name, {"gain": value})

    async def set_gain_muted(self, output: int, *, muted: bool) -> None:
        """
        Mute or unmute the gain block of a zone.

        :param output: Router output of the zone.
        :param muted: Whether to mute it.
        """
        await self._set(self.zones[output].gain_name, {"mute": muted})

    async def set_routes(
        self, routes: dict[int, int] | None = None, mutes: dict[int, bool] | None = None
    ) -> None:
        """
        Change the router for several zones at once.

        :param routes: Input to select per router output.
        :param mutes: Whether the router output is muted, per router output.
        """
        controls: dict[str, Any] = {
            f"select.{output}": source for output, source in (routes or {}).items()
        }
        controls |= {f"mute.{output}": muted for output, muted in (mutes or {}).items()}
        if controls:
            await self._set(self._router, controls)

    async def _set(self, component: str, controls: dict[str, Any]) -> None:
        """
        Set controls of a component.

        :param component: Code name of the component.
        :param controls: Value per control.
        """
        if self._connection is None or not self.available:
            raise QrcConnectionError(self.problem or "the Core is not connected")
        await self._connection.request(
            "Component.Set",
            {
                "Name": component,
                "Controls": [{"Name": name, "Value": value} for name, value in controls.items()],
            },
        )
        for name, value in controls.items():
            self._apply(component, name, value)
        self._written.set()
        self._on_update()

    async def _run(self, connection: QrcConnection) -> None:
        """
        Keep the link up.

        :param connection: The connection that is open now.
        """
        delay = RECONNECT_MIN_SECONDS
        current: QrcConnection | None = connection
        last_problem: str | None = None
        while True:
            if current is not None:
                await current.closed.wait()
                self._logger.warning("Lost the connection to the Core at %s", self._host)
                self._set_unavailable("the Core is not connected")
                await self._drop()
                current = None
                delay = RECONNECT_MIN_SECONDS
            await asyncio.sleep(delay)
            try:
                current = await self._open()
            except (QrcConnectionError, QrcError, ZoneConfigError) as err:
                delay = min(delay * 2, RECONNECT_MAX_SECONDS)
                # say it once, not at every try
                level = logging.DEBUG if str(err) == last_problem else logging.WARNING
                self._logger.log(level, "The zones are not available: %s", err)
                last_problem = str(err)
                self._set_unavailable(str(err))
            else:
                last_problem = None
                self._logger.info("Connected to the Core at %s again", self._host)

    async def _open(self) -> QrcConnection:
        """Connect, read the zones and follow their changes."""
        connection = QrcConnection(self._logger, self._handle_notification, self._handle_changes)
        self._design_code = None
        try:
            await connection.connect(self._host, self._settings.port)
            self._connection = connection
            status = await log_on(connection, self._settings.username, self._settings.password)
            check_engine_state(status)
            self._design_code = status.get("DesignCode")
            await self._load_zones(connection)
            await self._subscribe(connection)
        except BaseException:
            await connection.close()
            self._connection = None
            raise
        self.problem = None
        self.available = True
        self._on_update()
        return connection

    async def _drop(self) -> None:
        """Close the connection, if there is one."""
        connection, self._connection = self._connection, None
        self.available = False
        if connection is not None:
            await connection.close()

    async def _load_zones(self, connection: QrcConnection) -> None:
        """
        Find the blocks of the zones and read them.

        :param connection: The connection to use.
        """
        components = await get_components(connection)
        router = await get_controls(connection, self._router)
        used: dict[str, str] = {}
        for output, zone in self.zones.items():
            name = zone.config.name
            for control in (f"select.{output}", f"mute.{output}"):
                if control not in router:
                    msg = f'Zone "{name}": {self._router} has no output {output} ({control})'
                    raise ZoneConfigError(msg)
            zone.gain_name = zone.config.gain or find_gain(
                name, [(component.name, component.type) for component in components]
            )
            if other := used.get(zone.gain_name):
                msg = f"{other} and {name} have the same gain: {zone.gain_name}"
                raise ZoneConfigError(msg)
            used[zone.gain_name] = name
            gain = await get_controls(connection, zone.gain_name)
            if not {"gain", "mute"} <= gain.keys():
                msg = f'Zone "{name}": {zone.gain_name} is not a gain block'
                raise ZoneConfigError(msg)
            zone.gain_min = float(gain["gain"].get("ValueMin", zone.gain_min))
            zone.gain_max = float(gain["gain"].get("ValueMax", zone.gain_max))
            for control in ("gain", "mute"):
                self._apply(zone.gain_name, control, gain[control].get("Value"))
            for control in (f"select.{output}", f"mute.{output}"):
                self._apply(self._router, control, router[control].get("Value"))

    async def _subscribe(self, connection: QrcConnection) -> None:
        """
        Have the Core report the changes of the zones.

        :param connection: The connection to use.
        """
        try:
            for name, controls in self._followed_controls().items():
                await connection.request(
                    "ChangeGroup.AddComponentControl",
                    {
                        "Id": self._group_id,
                        "Component": {
                            "Name": name,
                            "Controls": [{"Name": control} for control in controls],
                        },
                    },
                )
            await connection.request(
                "ChangeGroup.AutoPoll", {"Id": self._group_id, "Rate": AUTO_POLL_SECONDS}
            )
            connection.add_task(self._resync(connection))
        except QrcError as err:
            if err.code != ERROR_CHANGE_GROUPS_EXHAUSTED:
                raise
            self._logger.warning(
                "The Core has no change group left, so the zones are read once a second instead"
            )
            connection.add_task(self._poll(connection))

    async def _poll(self, connection: QrcConnection) -> None:
        """
        Read the zones over and over, for a Core without a change group to spare.

        :param connection: The connection to use.
        """
        while not connection.closed.is_set():
            await asyncio.sleep(FALLBACK_POLL_SECONDS)
            await self._read_zones(connection)

    async def _resync(self, connection: QrcConnection) -> None:
        """
        Read the zones again after each change of ours, and now and then.

        The Core reports a control that differs from what it reported last. One that is set here
        and set back on a wall panel in between does not differ, so nothing would be reported.

        :param connection: The connection to use.
        """
        while not connection.closed.is_set():
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(RESYNC_SECONDS):
                    await self._written.wait()
                    await asyncio.sleep(CONFIRM_SECONDS)
            self._written.clear()
            await self._read_zones(connection)

    async def _read_zones(self, connection: QrcConnection) -> None:
        """
        Read every control of the zones.

        :param connection: The connection to use.
        """
        for name, controls in self._followed_controls().items():
            try:
                result = await connection.request(
                    "Component.Get",
                    {"Name": name, "Controls": [{"Name": control} for control in controls]},
                )
            except QrcConnectionError:
                return
            except QrcError as err:
                self._logger.debug("The Core refused to report %s: %s", name, err)
                continue
            self._handle_changes([{**control, "Component": name} for control in result["Controls"]])

    def _followed_controls(self) -> dict[str, list[str]]:
        """Return the controls of the zones, per component."""
        controls = {zone.gain_name: ["gain", "mute"] for zone in self.zones.values()}
        controls[self._router] = [
            f"{control}.{output}" for output in self.zones for control in ("select", "mute")
        ]
        return controls

    def _handle_changes(self, changes: list[dict[str, Any]]) -> None:
        """
        Take over changed controls.

        :param changes: The changes as the Core reports them.
        """
        changed = [
            self._apply(str(change.get("Component")), str(change.get("Name")), change.get("Value"))
            for change in changes
        ]
        if any(changed) and self.available:
            self._on_update()

    def _handle_notification(self, method: str, params: dict[str, Any]) -> None:
        """
        Handle a message the Core sent by itself.

        :param method: The kind of message.
        :param params: Its content.
        """
        if method != "EngineStatus" or not self.available or self._connection is None:
            return
        code = params.get("DesignCode")
        if params.get("State") != "Active" or code != self._design_code:
            # another design may have other blocks: start over
            self._logger.info(
                "The Core reports %s with design %s", params.get("State"), params.get("DesignName")
            )
            self._connection.abort("the design of the Core changed or stopped")

    def _apply(self, component: str, control: str, value: Any) -> bool:
        """
        Store the value of a control, and return whether it was another one before.

        :param component: Code name of the component.
        :param control: Name of the control.
        :param value: Its value.
        """
        if value is None:
            return False
        targets: list[tuple[ZoneState, str, Any]] = []
        if component == self._router:
            kind, _, output = control.partition(".")
            zone = self.zones.get(int(output)) if output.isdecimal() else None
            if zone is not None and kind == "select":
                targets.append((zone, "input", int(float(value))))
            elif zone is not None and kind == "mute":
                targets.append((zone, "router_muted", bool(value)))
        else:
            for zone in self.zones.values():
                if zone.gain_name != component:
                    continue
                if control == "gain":
                    targets.append((zone, "gain_db", float(value)))
                elif control == "mute":
                    targets.append((zone, "gain_muted", bool(value)))
        changed = False
        for zone, attribute, new_value in targets:
            changed |= getattr(zone, attribute) != new_value
            setattr(zone, attribute, new_value)
        return changed

    def _set_unavailable(self, problem: str) -> None:
        """
        Mark the zones as not available.

        :param problem: Why.
        """
        was_available, self.available = self.available, False
        self.problem = problem
        if was_available:
            self._on_update()


async def log_on(
    connection: QrcConnection, username: str | None, password: str | None
) -> dict[str, Any]:
    """
    Log on if there is a user, and return the status of the Core.

    :param connection: The connection to use.
    :param username: User name, for a Core with access control.
    :param password: Password or PIN of that user.
    """
    if username:
        await connection.request("Logon", {"User": username, "Password": password or ""})
    try:
        status = await connection.request("StatusGet", 0)
    except QrcError as err:
        if err.code != ERROR_LOGON_REQUIRED:
            raise
        msg = "The Core asks for a user name and password: access control is on"
        raise QrcError(err.code, msg) from err
    return status if isinstance(status, dict) else {}


def check_engine_state(status: dict[str, Any]) -> None:
    """
    Raise if the Core does not run a design.

    :param status: The status of the Core.
    """
    state = status.get("State")
    if state == "Standby":
        msg = "This Core is on standby: use the address of the active one"
        raise QrcConnectionError(msg)
    if state != "Active":
        msg = f"The Core does not run a design (it reports {state})"
        raise QrcConnectionError(msg)


async def get_components(connection: QrcConnection) -> list[_Component]:
    """
    Return the components of the design that scripts may reach.

    :param connection: The connection to use.
    """
    result = await connection.request("Component.GetComponents", {})
    return [_Component(str(item.get("Name")), str(item.get("Type"))) for item in result or []]


async def get_controls(connection: QrcConnection, name: str) -> dict[str, dict[str, Any]]:
    """
    Return the controls of a component by name.

    :param connection: The connection to use.
    :param name: Code name of the component.
    :raises ZoneConfigError: If the design has no such component.
    """
    try:
        result = await connection.request("Component.GetControls", {"Name": name})
    except QrcError as err:
        msg = (
            f'The design has no component "{name}" that can be controlled. Check its code name, '
            'and that its Script Access is "All" or "External"'
        )
        raise ZoneConfigError(msg) from err
    return {str(control.get("Name")): control for control in result.get("Controls", [])}
