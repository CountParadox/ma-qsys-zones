"""
A simulated Q-SYS Core that speaks QRC over TCP.

Follows the QRC documentation of Q-SYS: null-terminated JSON-RPC, EngineStatus on connecting,
change groups that poll by themselves, at most four change groups, and the documented error codes.
Run it by itself with ``python -m tests.simulated_core`` to try the provider without a Core.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from dataclasses import dataclass, field
from typing import Any

ROUTER = "MainRouter"
MAX_CHANGE_GROUPS = 4


@dataclass
class _ChangeGroup:
    """A change group of a client."""

    controls: dict[tuple[str, str], Any] = field(default_factory=dict)
    task: asyncio.Task[None] | None = None


class SimulatedCore:
    """A design with a router, a gain per zone and some other blocks."""

    def __init__(
        self,
        gains: tuple[str, ...] = ("KitchenGain", "HallGain", "PatioGain"),
        outputs: int = 4,
        inputs: int = 3,
        login: tuple[str, str] | None = None,
    ) -> None:
        """
        Initialize the Core.

        :param gains: Code names of the gain blocks.
        :param outputs: Number of outputs of the router.
        :param inputs: Number of inputs of the router.
        :param login: User name and PIN, for access control.
        """
        self.inputs = inputs
        self.login = login
        self.state = "Active"
        self.design_code = "design-1"
        self.max_change_groups = MAX_CHANGE_GROUPS
        self.port = 0
        # what clients set, in order
        self.writes: list[tuple[str, str, Any]] = []
        self.requests: list[str] = []
        self.silent = False
        self.types = {ROUTER: "router_with_output", "TempSource": "URL_receiver"}
        self.values: dict[str, dict[str, Any]] = {ROUTER: {}, "TempSource": {"enable": True}}
        for output in range(1, outputs + 1):
            self.values[ROUTER][f"select.{output}"] = 1
            self.values[ROUTER][f"mute.{output}"] = False
        for gain in gains:
            self.types[gain] = "gain"
            self.values[gain] = {"gain": -20.0, "mute": False}
        self._server: asyncio.Server | None = None
        self._writers: set[asyncio.StreamWriter] = set()

    async def start(self, port: int = 0, host: str = "127.0.0.1") -> None:
        """Start to listen."""
        self._server = await asyncio.start_server(self._serve, host, port or self.port)
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        """Stop, and drop every client."""
        if self._server is not None:
            self._server.close()
            self.drop_clients()
            await self._server.wait_closed()
            self._server = None

    def drop_clients(self) -> None:
        """Cut every connection."""
        for writer in list(self._writers):
            writer.transport.abort()

    def announce(self) -> None:
        """Tell every client the state of the engine."""
        for writer in self._writers:
            self._send(writer, {"method": "EngineStatus", "params": self.status})

    @property
    def status(self) -> dict[str, Any]:
        """Return the state of the engine."""
        return {
            "Platform": "Simulated Core",
            "State": self.state,
            "DesignName": "Simulation",
            "DesignCode": self.design_code,
            "IsRedundant": False,
            "IsEmulator": True,
            "Status": {"Code": 0, "String": "OK"},
        }

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Answer one client."""
        self._writers.add(writer)
        groups: dict[str, _ChangeGroup] = {}
        logged_on = self.login is None
        self._send(writer, {"method": "EngineStatus", "params": self.status})
        try:
            while True:
                raw = await asyncio.wait_for(reader.readuntil(b"\0"), 60)
                request = json.loads(raw[:-1])
                assert request["jsonrpc"] == "2.0"
                method, params = request["method"], request.get("params")
                self.requests.append(method)
                if self.silent:
                    continue
                if method == "Logon":
                    logged_on = (params["User"], params["Password"]) == self.login
                    answer: Any = True if logged_on else _Refusal(10, "Logon required")
                elif not logged_on:
                    answer = _Refusal(10, "Logon required")
                else:
                    answer = self._answer(method, params, groups, writer, request["id"])
                if isinstance(answer, _Refusal):
                    message = {"error": {"code": answer.code, "message": answer.message}}
                else:
                    message = {"result": answer}
                self._send(writer, {**message, "id": request["id"]})
        except asyncio.IncompleteReadError, OSError, TimeoutError:
            pass
        finally:
            for group in groups.values():
                if group.task:
                    group.task.cancel()
            self._writers.discard(writer)
            writer.close()

    def _answer(
        self,
        method: str,
        params: Any,
        groups: dict[str, _ChangeGroup],
        writer: asyncio.StreamWriter,
        request_id: int,
    ) -> Any:
        """Return the result of a request."""
        match method:
            case "NoOp":
                return True
            case "StatusGet":
                return self.status
            case "Component.GetComponents":
                return [
                    {"ID": name, "Name": name, "Type": kind, "Properties": []}
                    for name, kind in self.types.items()
                ]
            case "Component.GetControls" | "Component.Get":
                if (name := params["Name"]) not in self.values:
                    return _Refusal(7, f"Unknown component '{name}'")
                wanted = {item["Name"] for item in params.get("Controls", [])}
                return {
                    "Name": name,
                    "Controls": [
                        self._control(name, control)
                        for control in self.values[name]
                        if not wanted or control in wanted
                    ],
                }
            case "Component.Set":
                return self._set(params)
            case "ChangeGroup.AddComponentControl":
                if (group_id := params["Id"]) not in groups:
                    if len(groups) >= self.max_change_groups:
                        return _Refusal(5, "Change groups exhausted")
                    groups[group_id] = _ChangeGroup()
                component = params["Component"]
                for item in component["Controls"]:
                    if item["Name"] not in self.values.get(component["Name"], {}):
                        return _Refusal(8, f"Unknown control '{item['Name']}'")
                    groups[group_id].controls[component["Name"], item["Name"]] = None
                return True
            case "ChangeGroup.AutoPoll":
                if (group := groups.get(params["Id"])) is None:
                    return _Refusal(6, "Unknown change group")
                group.task = asyncio.create_task(
                    self._auto_poll(writer, params["Id"], group, params["Rate"], request_id)
                )
                return True
        return _Refusal(-32601, f"Unknown method '{method}'")

    def _set(self, params: dict[str, Any]) -> Any:
        """Carry out Component.Set."""
        name = params["Name"]
        if name not in self.values:
            return _Refusal(7, f"Unknown component '{name}'")
        for item in params["Controls"]:
            if item["Name"] not in self.values[name]:
                return _Refusal(8, f"Unknown control '{item['Name']}'")
            value = item["Value"]
            if item["Name"].startswith("select.") and not 1 <= value <= self.inputs:
                return _Refusal(2, "Invalid value")
            self.values[name][item["Name"]] = value
            self.writes.append((name, item["Name"], value))
        return True

    def _control(self, component: str, name: str) -> dict[str, Any]:
        """Return a control as the Core describes it."""
        value = self.values[component][name]
        kind = "Boolean" if isinstance(value, bool) else "Float"
        control = {
            "Name": name,
            "Type": kind,
            "Value": value,
            "String": str(value),
            "Position": 0.5,
            "Direction": "Read/Write",
        }
        if name == "gain":
            control |= {"ValueMin": -60.0, "ValueMax": 20.0}
        return control

    async def _auto_poll(
        self,
        writer: asyncio.StreamWriter,
        group_id: str,
        group: _ChangeGroup,
        rate: float,
        request_id: int,
    ) -> None:
        """Report the changes of a group, under the id of the request that started it."""
        with contextlib.suppress(OSError):
            while True:
                changes = []
                for (component, name), last in group.controls.items():
                    value = self.values[component][name]
                    if value != last or type(value) is not type(last):
                        group.controls[component, name] = value
                        changes.append({**self._control(component, name), "Component": component})
                if changes and not self.silent:
                    result = {"Id": group_id, "Changes": changes}
                    self._send(writer, {"result": result, "id": request_id})
                await asyncio.sleep(rate)

    @staticmethod
    def _send(writer: asyncio.StreamWriter, message: dict[str, Any]) -> None:
        """Send a message to a client."""
        if not writer.is_closing():
            writer.write(json.dumps({"jsonrpc": "2.0", **message}).encode() + b"\0")


@dataclass
class _Refusal:
    """An error the Core answers with."""

    code: int
    message: str


async def _main() -> None:
    """Run the simulated Core until it is interrupted."""
    core = SimulatedCore()
    await core.start(1710, "0.0.0.0")  # noqa: S104 - to be reached by a server in a container
    print(f"Simulated Core on port {core.port}, zones Kitchen=1, Hall=2, Patio=3")  # noqa: T201
    await asyncio.Event().wait()


if __name__ == "__main__":
    asyncio.run(_main())
