#!/usr/bin/env python3
"""
Exercise the bidirectional MCP proxy with in-memory client and upstream streams.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

import asyncio
import sys
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from functools import partial
from pathlib import Path
from unittest.mock import AsyncMock

import anyio
import httpx2
import pytest
from mcp.shared.message import SessionMessage
from mcp_types import (
    INVALID_PARAMS,
    INVALID_REQUEST,
    ErrorData,
    JSONRPCError,
    JSONRPCNotification,
    JSONRPCRequest,
    JSONRPCResponse,
)

from ardupilot_methodic_configurator.backend_filesystem_program_settings import ProgramSettings
from ardupilot_methodic_configurator.backend_mcp_proxy_transport import (
    LoopbackTransport,
    ProxyFailure,
    TransportStreams,
    open_loopback,
)
from ardupilot_methodic_configurator.backend_mcp_stdio_proxy import forward_messages
from ardupilot_methodic_configurator.stdio_proxy_entrypoint import stdio_proxy_args


def test_runtime_validator_launches_the_proxy_with_the_requested_port(monkeypatch: pytest.MonkeyPatch) -> None:
    flags = ["--mcp-stdio-proxy", "--mcp-port", "8765"]
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    assert stdio_proxy_args(8765) == flags
    monkeypatch.delattr(sys, "frozen")
    assert stdio_proxy_args(8765) == ["-m", "ardupilot_methodic_configurator", *flags]


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def request(identifier: int, method: str = "tools/call") -> SessionMessage:
    return SessionMessage(JSONRPCRequest(jsonrpc="2.0", id=identifier, method=method))


def response(identifier: int) -> SessionMessage:
    return SessionMessage(JSONRPCResponse(jsonrpc="2.0", id=identifier, result={}))


class Peers:
    """Expose the client and server ends of the streams around a running proxy."""

    def __init__(self) -> None:
        self.client, self.incoming = anyio.create_memory_object_stream[SessionMessage | Exception](8)
        self.outgoing, self.replies = anyio.create_memory_object_stream[SessionMessage](8)
        self.sessions, self.connections = anyio.create_memory_object_stream[TransportStreams](8)

    @asynccontextmanager
    async def connect(self) -> AsyncGenerator[TransportStreams, None]:
        send, receive = anyio.create_memory_object_stream[SessionMessage](8)
        reply, read = anyio.create_memory_object_stream[SessionMessage | Exception](8)
        async with send, receive, reply, read:
            await self.sessions.send((receive, reply))
            yield read, send

    @asynccontextmanager
    async def run(self) -> AsyncGenerator[None, None]:
        async with (
            asyncio.timeout(5),
            self.incoming,
            self.outgoing,
            self.replies,
            self.connections,
            self.sessions,
            asyncio.TaskGroup() as tasks,
            self.client,
        ):
            tasks.create_task(forward_messages(self.incoming, self.outgoing, self.connect))
            yield


@pytest.mark.anyio
@pytest.mark.parametrize("meta", ["bad", {"io.modelcontextprotocol/protocolVersion": 123}])
async def test_bad_metadata_does_not_interrupt_other_requests(meta: object) -> None:
    peers = Peers()
    async with peers.run():
        await peers.client.send(request(1))
        received, respond = await peers.connections.receive()
        assert await received.receive() == request(1)
        bad = JSONRPCRequest(jsonrpc="2.0", id=2, method="tools/list", params={"_meta": meta})
        await peers.client.send(SessionMessage(bad))
        reply = (await peers.replies.receive()).message
        assert isinstance(reply, JSONRPCError)
        assert reply.id == 2
        assert reply.error.code == INVALID_PARAMS
        await peers.client.send(request(3))
        assert await received.receive() == request(3)
        for identifier in (1, 3):
            await respond.send(response(identifier))
            assert await peers.replies.receive() == response(identifier)


@pytest.mark.anyio
async def test_progress_and_cancellation_cross_a_pending_call_before_eof() -> None:
    peers = Peers()
    async with peers.run():
        call = request(1)
        await peers.client.send(call)
        received, respond = await peers.connections.receive()
        assert await received.receive() == call
        progress = SessionMessage(JSONRPCNotification(jsonrpc="2.0", method="notifications/progress", params={"progress": 1}))
        await respond.send(progress)
        assert await peers.replies.receive() == progress
        cancel = SessionMessage(JSONRPCNotification(jsonrpc="2.0", method="notifications/cancelled", params={"requestId": 1}))
        await peers.client.send(cancel)
        assert await received.receive() == cancel
        # The HTTP transport will never produce a final reply for the cancelled request.


@pytest.mark.anyio
@pytest.mark.parametrize("final_reply", [response(3), ProxyFailure.SESSION_LOST.reply(3)])
async def test_lost_session_replays_handshake_and_only_the_rejected_request_once(final_reply: SessionMessage) -> None:
    peers = Peers()
    async with peers.run():
        initialize = request(1, "initialize")
        initialized = SessionMessage(JSONRPCNotification(jsonrpc="2.0", method="notifications/initialized"))
        await peers.client.send(initialize)
        received, respond = await peers.connections.receive()
        assert await received.receive() == initialize
        await respond.send(response(1))
        assert await peers.replies.receive() == response(1)
        for packet in (initialized, request(2), request(3)):
            await peers.client.send(packet)
            assert await received.receive() == packet

        await respond.send(ProxyFailure.SESSION_LOST.reply(3))
        uncertain = (await peers.replies.receive()).message
        assert isinstance(uncertain, JSONRPCError)
        assert uncertain.id == 2
        received, respond = await peers.connections.receive()
        assert await received.receive() == initialize
        await respond.send(response(1))
        assert await received.receive() == initialized
        assert await received.receive() == request(3)
        await respond.send(final_reply)
        assert await peers.replies.receive() == final_reply


@pytest.mark.anyio
@pytest.mark.parametrize("message", ["Session terminated", "Session not found", ProxyFailure.UNAUTHORIZED.value])
async def test_same_message_with_an_application_error_does_not_repeat_a_call(message: str) -> None:
    peers = Peers()
    async with peers.run():
        await peers.client.send(request(4))
        received, respond = await peers.connections.receive()
        assert await received.receive() == request(4)
        error = SessionMessage(JSONRPCError(jsonrpc="2.0", id=4, error=ErrorData(code=INVALID_REQUEST, message=message)))
        await respond.send(error)
        assert await peers.replies.receive() == error


@pytest.mark.anyio
async def test_disconnected_server_fails_all_outstanding_requests() -> None:
    peers = Peers()
    async with peers.run():
        await peers.client.send(request(5))
        await peers.client.send(request(6))
        received, respond = await peers.connections.receive()
        assert await received.receive() == request(5)
        assert await received.receive() == request(6)
        await respond.aclose()
        for identifier in (5, 6):
            failure = (await peers.replies.receive()).message
            assert isinstance(failure, JSONRPCError)
            assert failure.id == identifier
            assert failure.error.code == -32000


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("status", "session", "identifier", "expected"),
    [
        (404, True, None, ProxyFailure.SESSION_LOST),
        (404, False, None, None),
        (404, True, 7, None),
        (400, True, None, None),
        (401, True, None, ProxyFailure.UNAUTHORIZED),
    ],
)
async def test_transport_distinguishes_session_rejection_from_application_errors(
    monkeypatch: pytest.MonkeyPatch, status: int, session: bool, identifier: int | None, expected: ProxyFailure | None
) -> None:
    error = JSONRPCError(jsonrpc="2.0", id=identifier, error=ErrorData(code=INVALID_REQUEST, message="Wording may change"))
    upstream = httpx2.Response(status, json=error.model_dump(by_alias=True))
    monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", AsyncMock(return_value=upstream))
    headers = {"mcp-session-id": "old"} if session else {}
    async with httpx2.AsyncClient(transport=LoopbackTransport(), trust_env=False) as client:
        reply = await client.post("http://127.0.0.1:8735/mcp", headers=headers)
        parsed = JSONRPCError.model_validate_json(reply.content)
        assert ProxyFailure.from_reply(parsed) is expected
        if expected is None:
            assert parsed == error


@pytest.mark.anyio
async def test_missing_credential_is_reported_to_client_even_during_backoff(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(ProgramSettings, "user_config_directory", lambda: tmp_path)
    peers = Peers()
    async with asyncio.timeout(5), peers.incoming, peers.outgoing, peers.replies, asyncio.TaskGroup() as tasks, peers.client:
        tasks.create_task(forward_messages(peers.incoming, peers.outgoing, partial(open_loopback, 8735)))
        for identifier in (1, 2):
            await peers.client.send(request(identifier, "initialize"))
            reply = (await peers.replies.receive()).message
            assert isinstance(reply, JSONRPCError)
            assert reply.id == identifier
            assert ProxyFailure.from_reply(reply) is ProxyFailure.CREDENTIAL_UNAVAILABLE
