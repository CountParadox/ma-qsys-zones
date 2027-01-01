"""
Client for QRC, the remote control protocol of a Q-SYS Core.

QRC is JSON-RPC 2.0 over TCP (port 1710), each message ended by a null byte. The Core closes a
connection that stays silent for a minute.
"""

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import suppress
from typing import TYPE_CHECKING, Any, Final

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine

REQUEST_TIMEOUT: Final = 8.0
CONNECT_TIMEOUT: Final = 8.0
KEEPALIVE_INTERVAL: Final = 20.0
# a Core lists every component of its design in one message
MAX_MESSAGE_BYTES: Final = 16 * 1024 * 1024

ERROR_CHANGE_GROUPS_EXHAUSTED: Final = 5
ERROR_LOGON_REQUIRED: Final = 10


class QrcError(Exception):
    """The Core refused a request."""

    def __init__(self, code: int, message: str) -> None:
        """
        Initialize the error.

        :param code: The QRC error code.
        :param message: The text the Core gave.
        """
        super().__init__(f"{message} (code {code})")
        self.code = code


class QrcConnectionError(Exception):
    """The Core can not be reached, or stopped answering."""


class QrcConnection:
    """One connection to a Core."""

    def __init__(
        self,
        logger: logging.Logger,
        on_notification: Callable[[str, dict[str, Any]], None],
        on_changes: Callable[[list[dict[str, Any]]], None],
    ) -> None:
        """
        Initialize the connection.

        :param logger: Logger to report to.
        :param on_notification: Called with the method and params of a message the Core sends
            by itself.
        :param on_changes: Called with the changed controls of a change group.
        """
        self._logger = logger
        self._on_notification = on_notification
        self._on_changes = on_changes
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._pending: dict[int, asyncio.Future[Any]] = {}
        self._next_id = 0
        self._tasks: list[asyncio.Task[None]] = []
        self.closed = asyncio.Event()

    async def connect(self, host: str, port: int) -> None:
        """
        Open the connection.

        :param host: Host name or IP address of the Core.
        :param port: The QRC port of the Core.
        """
        try:
            async with asyncio.timeout(CONNECT_TIMEOUT):
                self._reader, self._writer = await asyncio.open_connection(
                    host, port, limit=MAX_MESSAGE_BYTES
                )
        except (OSError, TimeoutError) as err:
            msg = f"can not connect to {host}:{port}: {err or 'no answer'}"
            raise QrcConnectionError(msg) from err
        self._tasks = [
            asyncio.create_task(self._read_loop()),
            asyncio.create_task(self._keepalive_loop()),
        ]

    async def close(self) -> None:
        """Close the connection."""
        self._lost("the connection was closed")
        current = asyncio.current_task()
        for task in self._tasks:
            if task is not current:
                task.cancel()
        for task in self._tasks:
            if task is not current:
                with suppress(asyncio.CancelledError):
                    await task
        if self._writer is not None:
            with suppress(OSError, TimeoutError):
                async with asyncio.timeout(2):
                    await self._writer.wait_closed()

    def add_task(self, coroutine: Coroutine[Any, Any, None]) -> None:
        """
        Run something for as long as the connection lasts.

        :param coroutine: What to run.
        """
        self._tasks.append(asyncio.create_task(coroutine))

    def abort(self, reason: str) -> None:
        """
        End the connection at once.

        :param reason: Why it ends.
        """
        self._lost(reason)

    async def request(self, method: str, params: Any) -> Any:
        """
        Send a request and return the result.

        :param method: The QRC method.
        :param params: The params of the method.
        :raises QrcError: If the Core refuses the request.
        :raises QrcConnectionError: If the Core does not answer.
        """
        if self._writer is None or self.closed.is_set():
            msg = "not connected to the Core"
            raise QrcConnectionError(msg)
        self._next_id += 1
        request_id = self._next_id
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        message = {"jsonrpc": "2.0", "method": method, "params": params, "id": request_id}
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT):
                self._writer.write(json.dumps(message).encode() + b"\0")
                await self._writer.drain()
                return await future
        except TimeoutError as err:
            msg = f"the Core did not answer {method}"
            self._lost(msg)
            raise QrcConnectionError(msg) from err
        except OSError as err:
            self._lost(str(err))
            raise QrcConnectionError(str(err)) from err
        finally:
            self._pending.pop(request_id, None)

    async def _read_loop(self) -> None:
        """Handle the messages of the Core until the connection ends."""
        assert self._reader is not None
        reason = "the Core closed the connection"
        try:
            while True:
                raw = await self._reader.readuntil(b"\0")
                try:
                    message = json.loads(raw[:-1])
                except ValueError:
                    self._logger.warning("Ignoring a message of the Core that is not JSON")
                    continue
                if isinstance(message, dict):
                    self._handle_message(message)
        except asyncio.IncompleteReadError:
            pass
        except (OSError, asyncio.LimitOverrunError) as err:
            reason = str(err)
        finally:
            self._lost(reason)

    async def _keepalive_loop(self) -> None:
        """Keep the connection open, and notice a Core that is gone."""
        while not self.closed.is_set():
            await asyncio.sleep(KEEPALIVE_INTERVAL)
            try:
                await self.request("NoOp", {})
            except QrcConnectionError:
                return
            except QrcError as err:
                # any answer shows that the Core is there
                self._logger.debug("The Core answered a keepalive with: %s", err)

    def _handle_message(self, message: dict[str, Any]) -> None:
        """
        Hand a message to what waits for it.

        :param message: The decoded message.
        """
        if method := message.get("method"):
            self._on_notification(str(method), message.get("params") or {})
            return
        result = message.get("result")
        # a change group that polls by itself answers under the id of the request over and over
        if isinstance(result, dict) and isinstance(changes := result.get("Changes"), list):
            self._on_changes(changes)
        future = self._pending.get(message.get("id", -1))
        if future is None or future.done():
            return
        if isinstance(error := message.get("error"), dict):
            future.set_exception(
                QrcError(int(error.get("code", 0)), str(error.get("message", "refused")))
            )
        else:
            future.set_result(result)

    def _lost(self, reason: str) -> None:
        """
        Mark the connection as over.

        :param reason: Why it is over.
        """
        if self.closed.is_set():
            return
        self._logger.debug("QRC connection over: %s", reason)
        self.closed.set()
        for future in self._pending.values():
            if not future.done():
                future.set_exception(QrcConnectionError(reason))
        if self._writer is not None:
            self._writer.close()
