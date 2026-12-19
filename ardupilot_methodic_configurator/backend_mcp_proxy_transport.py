"""
Adapt MCP SDK transport details for the loopback stdio proxy.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

from collections.abc import AsyncGenerator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from enum import Enum

import httpx2
from mcp.client import _transport
from mcp.client.streamable_http import MCP_SESSION_ID, streamable_http_client
from mcp.shared.inbound import (
    MCP_METHOD_HEADER,
    MCP_NAME_HEADER,
    MCP_PROTOCOL_VERSION_HEADER,
    NAME_BEARING_METHODS,
    encode_header_value,
)
from mcp.shared.jsonrpc_dispatcher import cancelled_request_id_from_params
from mcp.shared.message import ClientMessageMetadata, SessionMessage
from mcp_types import (
    INVALID_PARAMS,
    INVALID_REQUEST,
    PROTOCOL_VERSION_META_KEY,
    ErrorData,
    JSONRPCError,
    JSONRPCNotification,
    JSONRPCRequest,
)

from ardupilot_methodic_configurator.backend_mcp_session import read_token

ReadStream = _transport.ReadStream
WriteStream = _transport.WriteStream
TransportStreams = _transport.TransportStreams


class ProxyFailure(Enum):
    """Machine-readable proxy outcomes with separate client-facing guidance."""

    UNAVAILABLE = "Cannot connect to AMC. Start AMC with --mcp-server and check the port."
    UNAUTHORIZED = "AMC rejected the session token. Reconnect the proxy to the running server."
    CREDENTIAL_UNAVAILABLE = "Cannot read the AMC session token. Check the user account, server port and --mcp-server."
    SESSION_LOST = "AMC rejected the expired MCP session."

    def reply(self, identifier: int | str | None) -> SessionMessage:
        error = ErrorData(code=-32000, message=self.value, data={"amcProxy": self.name})
        return SessionMessage(JSONRPCError(jsonrpc="2.0", id=identifier, error=error))

    @classmethod
    def from_reply(cls, reply: JSONRPCError) -> "ProxyFailure | None":
        data = reply.error.data
        if reply.error.code != -32000 or not isinstance(data, dict):
            return None
        name = data.get("amcProxy")
        return cls.__members__.get(name) if isinstance(name, str) else None


class ProxyConnectionError(ConnectionError):
    """Report a failure before a JSON-RPC response stream is available."""

    def __init__(self, failure: ProxyFailure) -> None:
        super().__init__(failure.value)
        self.failure = failure


async def _rejected_session(request: httpx2.Request, response: httpx2.Response) -> bool:
    """Identify a session-level 404 before the SDK discards the HTTP status and assigns an id."""
    if response.status_code != 404 or request.method != "POST" or MCP_SESSION_ID not in request.headers:
        return False
    if not response.headers.get("content-type", "").lower().startswith("application/json"):
        # A session-aware server may reject an expired session with an empty HTTP 404.
        return not await response.aread()
    try:
        error = JSONRPCError.model_validate_json(await response.aread())
    except ValueError:
        return False
    return error.id is None and error.error.code == INVALID_REQUEST


class LoopbackTransport(httpx2.AsyncHTTPTransport):
    """Carry typed transport failures through the SDK's JSON-RPC response stream."""

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        try:
            response = await super().handle_async_request(request)
            if response.status_code == 401:
                failure = ProxyFailure.UNAUTHORIZED
            elif await _rejected_session(request, response):
                failure = ProxyFailure.SESSION_LOST
            else:
                return response
            await response.aclose()
        except httpx2.TransportError:
            failure = ProxyFailure.UNAVAILABLE
        return httpx2.Response(
            503,
            headers={"content-type": "application/json"},
            content=failure.reply(None).message.model_dump_json(by_alias=True),
        )


def stamp_request(packet: SessionMessage) -> SessionMessage | None:
    """Set modern HTTP headers or return a request-specific error for invalid metadata."""
    request = packet.message
    if not isinstance(request, JSONRPCRequest):
        return None
    params = request.params or {}
    meta = params.get("_meta", {})
    version = meta.get(PROTOCOL_VERSION_META_KEY, "") if isinstance(meta, dict) else None
    if not isinstance(version, str) or (
        version and (not version.isascii() or not version.isprintable() or version.strip() != version)
    ):
        error = ErrorData(code=INVALID_PARAMS, message="Expected an object for _meta and a string for the protocol version.")
        return SessionMessage(JSONRPCError(jsonrpc="2.0", id=request.id, error=error))
    if version:
        headers = {MCP_PROTOCOL_VERSION_HEADER: version, MCP_METHOD_HEADER: request.method}
        name_key = NAME_BEARING_METHODS.get(request.method)
        if name_key and isinstance(params.get(name_key), str):
            headers[MCP_NAME_HEADER] = encode_header_value(params[name_key])
        packet.metadata = ClientMessageMetadata(headers=headers)
    return None


Connect = Callable[[], AbstractAsyncContextManager[TransportStreams]]


def cancellation_id(message: JSONRPCNotification) -> int | str | None:
    return cancelled_request_id_from_params(message.params)


@asynccontextmanager
async def open_loopback(port: int) -> AsyncGenerator[TransportStreams, None]:
    """Read the current session credential on each connection, including reconnects."""
    try:
        token = read_token(port)
    except (OSError, UnicodeError) as exc:
        raise ProxyConnectionError(ProxyFailure.CREDENTIAL_UNAVAILABLE) from exc
    if not token:
        raise ProxyConnectionError(ProxyFailure.CREDENTIAL_UNAVAILABLE)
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
