"""
Adapt MCP SDK transport details for the loopback stdio proxy.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

from collections.abc import AsyncGenerator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager

import httpx2
from mcp.client import _transport
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.inbound import (
    MCP_METHOD_HEADER,
    MCP_NAME_HEADER,
    MCP_PROTOCOL_VERSION_HEADER,
    NAME_BEARING_METHODS,
    encode_header_value,
)
from mcp.shared.jsonrpc_dispatcher import cancelled_request_id_from_params
from mcp.shared.message import ClientMessageMetadata, SessionMessage
from mcp_types import INVALID_REQUEST, PROTOCOL_VERSION_META_KEY, ErrorData, JSONRPCError, JSONRPCNotification, JSONRPCRequest

from ardupilot_methodic_configurator.backend_filesystem_program_settings import ProgramSettings

ReadStream = _transport.ReadStream
WriteStream = _transport.WriteStream
TransportStreams = _transport.TransportStreams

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


Connect = Callable[[], AbstractAsyncContextManager[TransportStreams]]


def session_lost(reply: JSONRPCError) -> bool:
    """Only retry a request the SDK reports as rejected before dispatch."""
    return reply.error.code == INVALID_REQUEST and reply.error.message in {"Session not found", "Session terminated"}


def cancellation_id(message: JSONRPCNotification) -> int | str | None:
    return cancelled_request_id_from_params(message.params)


@asynccontextmanager
async def open_loopback(port: int) -> AsyncGenerator[TransportStreams, None]:
    """Read the current session credential on each connection, including reconnects."""
    token = ProgramSettings.mcp_token_path(port).read_text(encoding="ascii").strip()
    async with (
        httpx2.AsyncClient(
            transport=LoopbackTransport(),
            trust_env=False,
            timeout=httpx2.Timeout(650, connect=2),
            headers={"Authorization": "Bearer " + token},
        ) as http,
        streamable_http_client(f"http://127.0.0.1:{port}/mcp", http_client=http, max_sse_event_size=4 * 1024**2) as streams,
    ):
        yield streams
