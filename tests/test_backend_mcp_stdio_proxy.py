#!/usr/bin/env python3
"""
Exercise the bidirectional MCP proxy with in-memory client and upstream streams.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

import anyio
import pytest
from mcp.shared.message import SessionMessage
from mcp_types import INVALID_REQUEST, ErrorData, JSONRPCError, JSONRPCNotification, JSONRPCRequest, JSONRPCResponse

from ardupilot_methodic_configurator.backend_mcp_proxy_transport import TransportStreams
from ardupilot_methodic_configurator.backend_mcp_stdio_proxy import forward_messages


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
@pytest.mark.parametrize("reason", ["Session terminated", "Session not found"])
async def test_lost_session_replays_handshake_and_only_the_rejected_request(reason: str) -> None:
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

        await respond.send(
            SessionMessage(JSONRPCError(jsonrpc="2.0", id=3, error=ErrorData(code=INVALID_REQUEST, message=reason)))
        )
        uncertain = (await peers.replies.receive()).message
        assert isinstance(uncertain, JSONRPCError)
        assert uncertain.id == 2
        received, respond = await peers.connections.receive()
        assert await received.receive() == initialize
        await respond.send(response(1))
        assert await received.receive() == initialized
        assert await received.receive() == request(3)
        await respond.send(response(3))
        assert await peers.replies.receive() == response(3)


@pytest.mark.anyio
async def test_same_message_with_an_application_error_does_not_repeat_a_call() -> None:
    peers = Peers()
    async with peers.run():
        await peers.client.send(request(4))
        received, respond = await peers.connections.receive()
        assert await received.receive() == request(4)
        error = SessionMessage(JSONRPCError(jsonrpc="2.0", id=4, error=ErrorData(code=-32001, message="Session terminated")))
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
