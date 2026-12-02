# PYTHON_ARGCOMPLETE_OK
"""
backend mcp stdio proxy.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

import argparse
import asyncio
import logging
from contextlib import AsyncExitStack
from pathlib import Path
from time import monotonic

import anyio
import argcomplete
import httpx2
from mcp.client._transport import ReadStream, TransportStreams, WriteStream
from mcp.client.streamable_http import streamable_http_client
from mcp.server.stdio import stdio_server
from mcp.shared.inbound import (
    MCP_METHOD_HEADER,
    MCP_NAME_HEADER,
    MCP_PROTOCOL_VERSION_HEADER,
    NAME_BEARING_METHODS,
    encode_header_value,
)
from mcp.shared.jsonrpc_dispatcher import cancelled_request_id_from_params
from mcp.shared.message import ClientMessageMetadata, SessionMessage
from mcp_types import PROTOCOL_VERSION_META_KEY, ErrorData, JSONRPCError, JSONRPCNotification, JSONRPCRequest, JSONRPCResponse

from ardupilot_methodic_configurator.backend_filesystem_program_settings import ProgramSettings

UNAVAILABLE = "ArduPilot Methodic Configurator is not running, or its MCP server is disabled (start AMC with --mcp-server)."
UNAUTHORIZED = "AMC token mismatch; restart the proxy after AMC regenerated its token."


def error_reply(identifier: int | str | None, message: str) -> SessionMessage:
    return SessionMessage(JSONRPCError(jsonrpc="2.0", id=identifier, error=ErrorData(code=-32000, message=message)))


class LoopbackTransport(httpx2.AsyncHTTPTransport):
    """Turn connection and authentication failures into replies the SDK can forward."""

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        try:
            response = await super().handle_async_request(request)
            if response.status_code != 401:
                return response
            await response.aclose()
            message = UNAUTHORIZED
        except httpx2.TransportError:
            message = UNAVAILABLE
        return httpx2.Response(
            503,
            headers={"content-type": "application/json"},
            content=error_reply(None, message).message.model_dump_json(by_alias=True),
        )


def stamp_request(packet: SessionMessage) -> None:
    """Preserve the protocol headers required by modern HTTP requests arriving on stdio."""
    request = packet.message
    if not isinstance(request, JSONRPCRequest):
        return
    params = request.params or {}
    meta = params.get("_meta") or {}
    version = meta.get(PROTOCOL_VERSION_META_KEY)
    if version:
        headers = {MCP_PROTOCOL_VERSION_HEADER: version, MCP_METHOD_HEADER: request.method}
        name_key = NAME_BEARING_METHODS.get(request.method)
        if name_key and isinstance(params.get(name_key), str):
            headers[MCP_NAME_HEADER] = encode_header_value(params[name_key])
        packet.metadata = ClientMessageMetadata(headers=headers)


class ProxyConnection:  # pylint: disable=too-many-instance-attributes
    """Forward stdio packets over one HTTP session and replay its handshake after a restart."""

    def __init__(
        self, port: int, connection: AsyncExitStack, outgoing: WriteStream[SessionMessage], token_path: Path | None = None
    ) -> None:
        self.url = f"http://127.0.0.1:{port}/mcp"
        self.connection = connection
        self.outgoing = outgoing
        self.token_path = token_path
        self.streams: TransportStreams | None = None
        self.initialize: SessionMessage | None = None
        self.initialized: SessionMessage | None = None

        self.pending: dict[int | str, SessionMessage] = {}
        self.retry_at = 0.0

    async def close(self) -> None:
        self.streams = None
        await self.connection.aclose()

    async def connect(self, packet: SessionMessage) -> None:
        token_path = self.token_path or ProgramSettings.mcp_token_path()
        token = token_path.read_text(encoding="ascii").strip()
        http = await self.connection.enter_async_context(
            httpx2.AsyncClient(
                transport=LoopbackTransport(),
                trust_env=False,
                timeout=httpx2.Timeout(650, connect=2),
                headers={"Authorization": "Bearer " + token},
            )
        )
        self.streams = await self.connection.enter_async_context(
            streamable_http_client(self.url, http_client=http, max_sse_event_size=4 * 1024**2)
        )
        if self.initialize is not None and getattr(packet.message, "method", None) != "initialize":
            replay = await self.exchange(self.initialize)
            if replay is None or isinstance(replay.message, JSONRPCError):
                reason = replay.message.error.message if replay and isinstance(replay.message, JSONRPCError) else UNAVAILABLE
                raise ConnectionError(reason)
            if self.initialized is not None:
                await self.exchange(self.initialized)

    async def exchange(self, packet: SessionMessage) -> SessionMessage | None:
        if self.streams is None:
            raise ConnectionError(UNAVAILABLE)
        reader, writer = self.streams
        stamp_request(packet)
        await writer.send(packet)
        if not isinstance(packet.message, JSONRPCRequest):
            return None
        async for reply in reader:
            if isinstance(reply, Exception):
                raise reply
            if getattr(reply.message, "id", None) == packet.message.id:
                return reply
            await self.outgoing.send(reply)
        raise ConnectionError(UNAVAILABLE)

    async def send(self, packet: SessionMessage) -> None:
        if self.streams is None:
            if monotonic() < self.retry_at:
                raise ConnectionError(UNAVAILABLE)
            await self.connect(packet)
        if self.streams is None:
            raise ConnectionError(UNAVAILABLE)
        stamp_request(packet)
        message = packet.message
        if isinstance(message, JSONRPCRequest):
            self.pending[message.id] = packet
        await self.streams[1].send(packet)
        if isinstance(message, JSONRPCNotification):
            if message.method == "notifications/initialized":
                self.initialized = packet
            elif message.method == "notifications/cancelled":
                request_id = cancelled_request_id_from_params(message.params)
                if request_id is not None:
                    # Modern HTTP aborts the POST without delivering a reply.
                    self.pending.pop(request_id, None)

    async def fail_pending(self, message: str) -> None:
        for identifier in self.pending:
            await self.outgoing.send(error_reply(identifier, message))
        self.pending.clear()

    async def handle_input(self, packet: SessionMessage) -> None:
        try:
            await self.send(packet)
        except (OSError, ValueError, httpx2.HTTPError, anyio.BrokenResourceError, anyio.ClosedResourceError) as exc:
            if isinstance(packet.message, JSONRPCRequest):
                self.pending[packet.message.id] = packet
            message = UNAUTHORIZED if str(exc) == UNAUTHORIZED else UNAVAILABLE
            await self.offline(message)

    async def offline(self, message: str) -> None:
        await self.close()
        if monotonic() >= self.retry_at:
            self.retry_at = monotonic() + 1
            logging.warning("%s", message)
        await self.fail_pending(message)

    async def handle_reply(self, packet: SessionMessage) -> None:
        reply = packet.message
        if not isinstance(reply, (JSONRPCResponse, JSONRPCError)) or reply.id is None:
            await self.outgoing.send(packet)
            return
        if isinstance(reply, JSONRPCError) and reply.error.message in (UNAVAILABLE, UNAUTHORIZED):
            await self.offline(reply.error.message)
            return
        request = self.pending.pop(reply.id, None)
        if isinstance(reply, JSONRPCError) and reply.error.message in {"Session not found", "Session terminated"} and request:
            # Only this request is known to have been rejected before dispatch.
            await self.close()
            await self.fail_pending(UNAVAILABLE)
            await self.handle_input(request)
            return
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
                        await self.offline(UNAVAILABLE)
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


async def run_proxy(port: int, token_path: Path | None = None) -> None:
    async with stdio_server() as (incoming, outgoing), AsyncExitStack() as connection:
        await ProxyConnection(port, connection, outgoing, token_path).pump(incoming)
        await outgoing.aclose()


def create_argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Bridge MCP stdio to the running AMC editor.")
    parser.add_argument("--mcp-port", type=int)
    parser.add_argument("--_mcp-validation-token-file", dest="validation_token_file", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--loglevel", default="WARNING", choices=("DEBUG", "INFO", "WARNING", "ERROR"))
    argcomplete.autocomplete(parser)
    return parser


def main(args: list[str] | None = None) -> None:
    options = create_argument_parser().parse_args(args)
    logging.basicConfig(level=options.loglevel)
    port = (
        options.mcp_port if options.mcp_port is not None else int(str(ProgramSettings.get_setting("mcp_server_port") or 8735))
    )
    asyncio.run(run_proxy(port, options.validation_token_file))


if __name__ == "__main__":
    main()
