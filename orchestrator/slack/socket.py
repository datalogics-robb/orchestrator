"""Slack Socket Mode: events arrive over a websocket the bot opens, so nothing listens for inbound traffic.

Each envelope is acknowledged as soon as it is read, before it is handled: Slack redelivers any
envelope not acknowledged within three seconds. Slack asks the client to reconnect from time to
time (a `disconnect` message), and connections drop; either way the loop opens a fresh URL and
carries on, backing off while connecting fails.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from typing import Any, Protocol

from orchestrator.slack.client import SlackWeb

MAX_BACKOFF = 60.0


class Socket(Protocol):
    def __aiter__(self) -> AsyncIterator[str | bytes]: ...

    async def send(self, message: str) -> None: ...


Connect = Callable[[str], AbstractAsyncContextManager[Socket]]
Handler = Callable[[dict[str, Any]], Awaitable[None]]


def websocket_connect(url: str) -> AbstractAsyncContextManager[Socket]:
    from websockets.asyncio.client import connect

    return connect(url, open_timeout=30, ping_interval=30, max_size=2**22)


class SocketMode:
    def __init__(
        self,
        web: SlackWeb,
        app_token: str,
        handler: Handler,
        *,
        connect: Connect = websocket_connect,
        log: Callable[[str], None] = print,
        on_connected: Callable[[], None] | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.web = web
        self.app_token = app_token
        self.handler = handler
        self.connect = connect
        self.log = log
        self.on_connected = on_connected
        self.sleep = sleep
        self._handling: set[asyncio.Task[None]] = set()

    async def run(self) -> None:
        """Connect and dispatch events until cancelled."""
        backoff = 1.0
        while True:
            try:
                url = await self.web.socket_url(self.app_token)
                async with self.connect(url) as socket:
                    backoff = 1.0
                    await self._read(socket)
                self.log("slack: reconnecting")
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 - the bot outlives any one connection
                self.log(f"slack: connection failed ({e!r}); retrying in {backoff:.0f}s")
                await self.sleep(backoff)
                backoff = min(MAX_BACKOFF, backoff * 2)

    async def drain(self) -> None:
        """Wait for the events being handled to finish."""
        if self._handling:
            await asyncio.gather(*self._handling, return_exceptions=True)

    async def _read(self, socket: Socket) -> None:
        async for raw in socket:
            message = json.loads(raw)
            kind = message.get("type")
            if kind == "hello":
                if self.on_connected:
                    self.on_connected()
                continue
            if kind == "disconnect":
                return
            envelope = message.get("envelope_id")
            if envelope:
                await socket.send(json.dumps({"envelope_id": envelope}))
            if kind == "events_api":
                event = message.get("payload", {}).get("event")
                if isinstance(event, dict):
                    self._spawn(event)

    def _spawn(self, event: dict[str, Any]) -> None:
        task = asyncio.create_task(self._handle(event))
        self._handling.add(task)
        task.add_done_callback(self._handling.discard)

    async def _handle(self, event: dict[str, Any]) -> None:
        try:
            await self.handler(event)
        except Exception as e:  # noqa: BLE001 - one bad event must not stop the others
            self.log(f"slack: event not handled: {e!r}")
