# PYTHON_ARGCOMPLETE_OK
"""
Forward MCP stdio messages and manage reconnects and pending requests.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

import argparse
import asyncio
import logging
from contextlib import AsyncExitStack
from functools import partial
from time import monotonic

import anyio
import argcomplete
import httpx2
from mcp.server.stdio import stdio_server
from mcp.shared.message import SessionMessage
from mcp_types import JSONRPCError, JSONRPCNotification, JSONRPCRequest, JSONRPCResponse

from ardupilot_methodic_configurator.backend_mcp_proxy_transport import (
    Connect,
    ProxyConnectionError,
    ProxyFailure,
    ReadStream,
    TransportStreams,
    WriteStream,
    cancellation_id,
    open_loopback,
    stamp_request,
)
from ardupilot_methodic_configurator.backend_mcp_session import DEFAULT_MCP_PORT


class ProxyConnection:  # pylint: disable=too-many-instance-attributes
    """Forward stdio packets over one HTTP session and replay its handshake after a restart."""

    def __init__(self, open_session: Connect, connection: AsyncExitStack, outgoing: WriteStream[SessionMessage]) -> None:
        self.open_session = open_session
        self.connection = connection
        self.outgoing = outgoing
        self.streams: TransportStreams | None = None
        self.initialize: SessionMessage | None = None
        self.initialized: SessionMessage | None = None

        self.pending: dict[int | str, SessionMessage] = {}
        self.replaying: SessionMessage | None = None
        self.retry_at = 0.0
        self.last_failure = ProxyFailure.UNAVAILABLE

    async def close(self) -> None:
        self.streams = None
        await self.connection.aclose()

    async def connect(self, packet: SessionMessage) -> None:
        self.streams = await self.connection.enter_async_context(self.open_session())
        if self.initialize is not None and getattr(packet.message, "method", None) != "initialize":
            replay = await self.exchange(self.initialize)
            if replay is None or isinstance(replay.message, JSONRPCError):
                failure = (
                    ProxyFailure.from_reply(replay.message) if replay and isinstance(replay.message, JSONRPCError) else None
                )
                raise ProxyConnectionError(failure or ProxyFailure.UNAVAILABLE)
            if self.initialized is not None:
                await self.exchange(self.initialized)

    async def exchange(self, packet: SessionMessage) -> SessionMessage | None:
        if self.streams is None:
            raise ProxyConnectionError(ProxyFailure.UNAVAILABLE)
        reader, writer = self.streams
        await writer.send(packet)
        if not isinstance(packet.message, JSONRPCRequest):
            return None
        async for reply in reader:
            if isinstance(reply, Exception):
                raise reply
            if getattr(reply.message, "id", None) == packet.message.id:
                return reply
            await self.outgoing.send(reply)
        raise ProxyConnectionError(ProxyFailure.UNAVAILABLE)

    async def send(self, packet: SessionMessage) -> None:
        if self.streams is None:
            if monotonic() < self.retry_at:
                raise ProxyConnectionError(self.last_failure)
            await self.connect(packet)
        if self.streams is None:
            raise ProxyConnectionError(ProxyFailure.UNAVAILABLE)
        message = packet.message
        if isinstance(message, JSONRPCRequest):
            self.pending[message.id] = packet
        await self.streams[1].send(packet)
        if isinstance(message, JSONRPCNotification):
            if message.method == "notifications/initialized":
                self.initialized = packet
            elif message.method == "notifications/cancelled":
                request_id = cancellation_id(message)
                # Modern HTTP aborts the POST without delivering a reply.
                if request_id is not None and self.pending.pop(request_id, None) is self.replaying:
                    self.replaying = None

    async def fail_pending(self, failure: ProxyFailure) -> None:
        for identifier in self.pending:
            await self.outgoing.send(failure.reply(identifier))
        self.pending.clear()
        self.replaying = None

    async def handle_input(self, packet: SessionMessage) -> None:
        error = stamp_request(packet)
        if error is not None:
            await self.outgoing.send(error)
            return
        try:
            await self.send(packet)
        except (OSError, ValueError, httpx2.HTTPError, anyio.BrokenResourceError, anyio.ClosedResourceError) as exc:
            if isinstance(packet.message, JSONRPCRequest):
                self.pending[packet.message.id] = packet
            await self.offline(exc.failure if isinstance(exc, ProxyConnectionError) else ProxyFailure.UNAVAILABLE)

    async def offline(self, failure: ProxyFailure) -> None:
        self.last_failure = failure
        await self.close()
        if monotonic() >= self.retry_at:
            self.retry_at = monotonic() + 1
            logging.warning("%s", failure.value)
        await self.fail_pending(failure)

    async def handle_reply(self, packet: SessionMessage) -> None:
        reply = packet.message
        if not isinstance(reply, (JSONRPCResponse, JSONRPCError)) or reply.id is None:
            await self.outgoing.send(packet)
            return
        failure = ProxyFailure.from_reply(reply) if isinstance(reply, JSONRPCError) else None
        if failure is not None and failure is not ProxyFailure.SESSION_LOST:
            await self.offline(failure)
            return
        request = self.pending.pop(reply.id, None)
        if failure is ProxyFailure.SESSION_LOST and request:
            if request is self.replaying:
                self.pending[reply.id] = request
                await self.offline(failure)
                return
            # Only this request is known to have been rejected before dispatch.
            await self.close()
            await self.fail_pending(ProxyFailure.UNAVAILABLE)
            self.replaying = request
            await self.handle_input(request)
            return
        if request is self.replaying:
            self.replaying = None
        if isinstance(reply, JSONRPCResponse) and request and getattr(request.message, "method", None) == "initialize":
            self.initialize = request
        await self.outgoing.send(packet)

    async def pump(self, incoming: ReadStream[SessionMessage | Exception]) -> None:
        """Wait for either direction so progress and cancellation can cross a pending tool call."""
        stdin_read = asyncio.ensure_future(incoming.receive())
        http_read = None
        eof = False
        try:
            while not eof or self.pending:
                if self.streams is not None and http_read is None:
                    http_read = asyncio.ensure_future(self.streams[0].receive())
                handshake_pending = any(getattr(p.message, "method", None) == "initialize" for p in self.pending.values())
                waiting = [task for task in (None if eof or handshake_pending else stdin_read, http_read) if task is not None]
                ready, _ = await asyncio.wait(waiting, return_when=asyncio.FIRST_COMPLETED)
                if http_read is not None and http_read in ready:
                    try:
                        reply = http_read.result()
                        if isinstance(reply, Exception):
                            raise reply
                        await self.handle_reply(reply)
                    except (anyio.EndOfStream, anyio.ClosedResourceError, OSError, httpx2.HTTPError):
                        await self.offline(ProxyFailure.UNAVAILABLE)
                    http_read = None
                if stdin_read in ready:
                    try:
                        packet = stdin_read.result()
                    except anyio.EndOfStream:
                        eof = True
                    else:
                        if isinstance(packet, Exception):
                            logging.warning("Invalid MCP input: %s", packet)
                        else:
                            await self.handle_input(packet)
                        stdin_read = asyncio.ensure_future(incoming.receive())
        finally:
            tasks = [task for task in (stdin_read, http_read) if task is not None]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


async def forward_messages(
    incoming: ReadStream[SessionMessage | Exception], outgoing: WriteStream[SessionMessage], open_session: Connect
) -> None:
    """Relay one client until EOF and completion of its remaining requests."""
    async with AsyncExitStack() as connection:
        await ProxyConnection(open_session, connection, outgoing).pump(incoming)


async def run_proxy(port: int) -> None:
    async with stdio_server() as (incoming, outgoing):
        await forward_messages(incoming, outgoing, partial(open_loopback, port))
        await outgoing.aclose()


def create_argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Bridge MCP stdio to the running AMC file transfer or log analysis server.")
    parser.add_argument("--mcp-port", type=int, default=DEFAULT_MCP_PORT)
    parser.add_argument("--loglevel", default="WARNING", choices=("DEBUG", "INFO", "WARNING", "ERROR"))
    argcomplete.autocomplete(parser)
    return parser


def main(args: list[str] | None = None) -> None:
    options = create_argument_parser().parse_args(args)
    logging.basicConfig(level=options.loglevel)
    asyncio.run(run_proxy(options.mcp_port))


if __name__ == "__main__":
    main()
