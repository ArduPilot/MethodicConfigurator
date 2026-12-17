"""
backend mcp server.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

import argparse
import asyncio
import hmac
import inspect
import json
import logging
import os
import secrets
import socket
import sys
import threading
from collections.abc import Callable
from functools import update_wrapper
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import monotonic
from typing import TYPE_CHECKING, Any, Protocol

import httpx2
import uvicorn
from mcp import Client
from mcp.client.stdio import StdioServerParameters
from mcp.client.streamable_http import streamable_http_client
from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from mcp_types import CallToolResult, TextContent, ToolAnnotations
from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from ardupilot_methodic_configurator import _
from ardupilot_methodic_configurator.backend_filesystem_program_settings import ProgramSettings
from ardupilot_methodic_configurator.data_model_mcp_dto import McpRequestError
from ardupilot_methodic_configurator.data_model_mcp_operations import AmcMcpOperations
from ardupilot_methodic_configurator.data_model_mcp_tool_policy import TOOL_POLICIES, ToolKind, ToolPolicy

if TYPE_CHECKING:
    from concurrent.futures import Future


class ToolDispatcher(Protocol):  # pylint: disable=too-few-public-methods
    """Dispatch an SDK tool request to the active window."""

    async def call(self, name: str, arguments: dict[str, Any], progress: Callable[[int, int], None]) -> dict[str, Any]: ...


class LocalAuthorization:  # pylint: disable=too-few-public-methods
    """Authenticate HTTP traffic before the SDK receives it, including session management."""

    def __init__(self, app: ASGIApp, port: int, token: str) -> None:
        self.app = app
        self.auth_hint = (
            f"Unauthorized. Send Authorization: Bearer <token> to http://127.0.0.1:{port}/mcp. "
            "Read the session token file identified in the AMC log."
        )
        self.hosts = {f"{host}:{port}".encode() for host in ("127.0.0.1", "localhost")}
        self.origins = {b"http://" + host for host in self.hosts}
        self.authorization = b"Bearer " + token.encode("ascii")

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            headers = scope["headers"]
            hosts = [v for k, v in headers if k.lower() == b"host"]
            origins = [v for k, v in headers if k.lower() == b"origin"]
            credentials = [v for k, v in headers if k.lower() == b"authorization"]
            if (
                len(hosts) != 1
                or hosts[0] not in self.hosts
                or (origins and (len(origins) != 1 or origins[0] not in self.origins))
            ):
                await PlainTextResponse("Forbidden", status_code=403)(scope, receive, send)
                return
            if len(credentials) != 1 or not hmac.compare_digest(credentials[0], self.authorization):
                await PlainTextResponse(self.auth_hint, status_code=401)(scope, receive, send)
                return
        await self.app(scope, receive, send)


class AmcMcpServer:
    """Own the loopback listening socket, protocol engine and HTTP thread."""

    def __init__(self, bridge: ToolDispatcher, kinds: frozenset[ToolKind], port: int) -> None:
        self.bridge = bridge
        self.port = port
        self.sdk = MCPServer(
            "ArduPilot Methodic Configurator",
            instructions=(
                "Use the available tools for controller file transfers or flight-log analysis. "
                "Local paths are relative to the vehicle directory unless absolute. "
                "Ask the user to check AMC for file operation confirmations. Analysis suggestions are advisory."
            ),
        )
        self._credential: Path | None = None
        self._http: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None
        for name, policy in TOOL_POLICIES.items():
            if policy.kind in kinds:
                self._register(name, getattr(AmcMcpOperations, name), policy)

    def _register(self, name: str, method: Callable, policy: ToolPolicy) -> None:
        signature = inspect.signature(method)
        annotations = ToolAnnotations(
            read_only_hint=policy.read_only,
            destructive_hint=policy.destructive,
            idempotent_hint=policy.read_only,
            open_world_hint=policy.open_world,
        )

        async def handler(context: Context, **arguments: object) -> CallToolResult:
            loop = asyncio.get_running_loop()
            last = 0.0
            pending: Future[None] | None = None

            def progress(current: int, total: int) -> None:
                nonlocal last, pending
                now = monotonic()
                if current == total or (now - last >= 0.25 and (pending is None or pending.done())):
                    last = now
                    pending = asyncio.run_coroutine_threadsafe(context.report_progress(current, total), loop)

            try:
                result = await self.bridge.call(name, arguments, progress)
                if pending is not None:
                    await asyncio.gather(asyncio.wrap_future(pending), return_exceptions=True)
            except McpRequestError as exc:
                result = exc.result
            except Exception:  # pylint: disable=broad-exception-caught
                # Preserve the JSON-RPC response even if an editor callback fails unexpectedly.
                logging.exception("MCP tool failed: %s", name)
                result = {
                    "ok": False,
                    "code": "INTERNAL_ERROR",
                    "message": "AMC could not complete this operation.",
                    "details": {},
                }
            return CallToolResult(
                content=[TextContent(type="text", text=json.dumps(result, allow_nan=False))],
                structured_content=result,
                is_error=not result["ok"],
            )

        update_wrapper(handler, method)
        handler.__annotations__ = {**method.__annotations__, "context": Context, "return": CallToolResult}
        parameters = list(signature.parameters.values())[1:]
        parameters.append(inspect.Parameter("context", inspect.Parameter.KEYWORD_ONLY, annotation=Context))
        vars(handler)["__signature__"] = signature.replace(parameters=parameters, return_annotation=CallToolResult)
        self.sdk.tool(name=name, annotations=annotations, structured_output=False)(handler)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/mcp"

    def start(self) -> str:
        token = secrets.token_urlsafe(32)
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            if os.name == "posix":
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind(("127.0.0.1", self.port))
            listener.listen()
            self.port = listener.getsockname()[1]
            authorization = LocalAuthorization(self.sdk.streamable_http_app(json_response=False), self.port, token)
            self._http = uvicorn.Server(
                uvicorn.Config(authorization, access_log=False, log_config=None, ws="none", timeout_graceful_shutdown=2)
            )
            server = self._http

            def serve() -> None:
                with listener:
                    server.run(sockets=[listener])

            self._thread = threading.Thread(target=serve, name="AMC MCP HTTP", daemon=True)
            path = ProgramSettings.mcp_token_path(self.port)
            with NamedTemporaryFile(mode="w", encoding="ascii", dir=path.parent, delete=False) as credential:
                self._credential = Path(credential.name)
                credential.write(token)
            self._credential = self._credential.replace(path)
            self._thread.start()
            logging.info(_("MCP server URL: %s"), self.url)
            logging.info(_("MCP authentication token file: %s"), path)
            return token
        except BaseException:
            self._remove_credential()
            listener.close()
            raise

    def _remove_credential(self) -> None:
        if self._credential is not None:
            try:
                self._credential.unlink(missing_ok=True)
            except OSError:
                logging.exception("Cannot remove the MCP session token file.")
            self._credential = None

    def stop(self) -> None:
        self._remove_credential()
        if self._http is not None:
            self._http.should_exit = True
        if self._thread is not None:
            self._thread.join(timeout=4)

    @staticmethod
    def add_argparse_arguments(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
        parser.add_argument("--mcp-server", action="store_true", help=_("Start the local MCP server."))
        parser.add_argument("--mcp-port", type=int, default=8735, help=_("Local MCP HTTP port (default %(default)s)."))
        return parser


def validate_mcp_runtime(bridge: ToolDispatcher) -> None:
    """Exercise both tool families over authenticated HTTP before any GUI is bound."""
    server = AmcMcpServer(bridge, frozenset(ToolKind), port=0)

    async def check_tools(client: Client) -> None:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
        if tools.keys() != TOOL_POLICIES.keys():
            message = f"Unexpected MCP tool catalogue: {tools.keys()!r}"
            raise RuntimeError(message)
        for name, tool in tools.items():
            if tool.annotations is None or tool.annotations.open_world_hint != TOOL_POLICIES[name].open_world:
                message = f"Missing or incorrect openWorldHint for {name}"
                raise RuntimeError(message)
        for name, arguments in (("amc_ftp_list", {}), ("amc_analyze_bin_log", {"path": "flight.bin"})):
            reply = await client.call_tool(name, arguments)
            if not reply.is_error or (reply.structured_content or {}).get("code") != "NO_ACTIVE_EDITOR":
                message = f"Unexpected response from {name}: {reply!r}"
                raise RuntimeError(message)

    async def verify(token: str) -> None:
        async with (
            asyncio.timeout(15),
            httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}, trust_env=False, timeout=5) as http,
            Client(streamable_http_client(server.url, http_client=http), read_timeout_seconds=5) as client,
        ):
            await check_tools(client)
        args = [] if getattr(sys, "frozen", False) else ["-m", "ardupilot_methodic_configurator"]
        args.extend(["--mcp-stdio-proxy", "--mcp-port", str(server.port)])
        command = StdioServerParameters(command=sys.executable, args=args)
        async with asyncio.timeout(25), Client(command, read_timeout_seconds=15) as client:
            await check_tools(client)

    token = server.start()
    try:
        asyncio.run(verify(token))
    finally:
        server.stop()
