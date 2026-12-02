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
import threading
from collections.abc import Callable
from functools import update_wrapper
from time import monotonic
from typing import TYPE_CHECKING, Any, Protocol

import uvicorn
from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from mcp_types import CallToolResult, TextContent, ToolAnnotations
from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from ardupilot_methodic_configurator import _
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
            "Use the authentication token from the AMC log."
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
                "Pass expected_step and editor_session_id from the active window for edits. "
                "After EDITOR_CHANGED, inspect the editor again before proposing an edit. The user presses Upload in AMC. "
                "Ask the user to look at AMC for confirmations. Cached controller values may be stale."
            ),
        )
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

    def start(self) -> None:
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
            self._thread.start()
            logging.info(_("MCP server URL: %s"), self.url)
            logging.info(_("MCP authentication token: %s"), token)
        except BaseException:
            listener.close()
            raise

    def stop(self) -> None:
        if self._http is not None:
            self._http.should_exit = True
        if self._thread is not None:
            self._thread.join(timeout=4)

    @staticmethod
    def add_argparse_arguments(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
        parser.add_argument("--mcp-server", action="store_true", help=_("Start the local MCP server."))
        parser.add_argument("--mcp-port", type=int, default=8735, help=_("Local MCP HTTP port (default %(default)s)."))
        return parser
