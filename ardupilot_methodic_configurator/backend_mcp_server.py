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
from tempfile import NamedTemporaryFile, TemporaryDirectory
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

from ardupilot_methodic_configurator.backend_filesystem_program_settings import ProgramSettings
from ardupilot_methodic_configurator.data_model_mcp_dto import McpRequestError
from ardupilot_methodic_configurator.data_model_mcp_operations import AmcMcpOperations

if TYPE_CHECKING:
    from concurrent.futures import Future


class EditorBridge(Protocol):  # pylint: disable=too-few-public-methods
    """Dispatch an SDK tool request to the active editor."""

    async def call(self, name: str, arguments: dict[str, Any], progress: Callable[[int, int], None]) -> dict[str, Any]: ...


def token_path() -> Path:
    return ProgramSettings.mcp_token_path()


def read_token(*, create: bool = False) -> str:
    path = token_path()
    if create:
        try:
            descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            with os.fdopen(descriptor, "w", encoding="ascii") as output:
                output.write(secrets.token_urlsafe(32))
    token = path.read_text(encoding="ascii").strip()
    if len(token) < 40 or not token.isascii():
        message = "Invalid MCP token file."
        raise ValueError(message)
    return token


class LocalAuthorization:  # pylint: disable=too-few-public-methods
    """Authenticate HTTP traffic before the SDK receives it, including session management."""

    def __init__(self, app: ASGIApp, port: int, token: str) -> None:
        self.app = app
        self.auth_hint = (
            f"Unauthorized. Send Authorization: Bearer <token> to http://127.0.0.1:{port}/mcp. "
            f"Use AMC's MCP button to copy the token or read {token_path()}."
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

    def __init__(self, bridge: EditorBridge, port: int = 8735) -> None:
        self.bridge = bridge
        self.port = port
        self.sdk = MCPServer(
            "ArduPilot Methodic Configurator",
            instructions=(
                "Pass expected_step and editor_session_id from the active editor for edits. "
                "After EDITOR_CHANGED, inspect the editor again before proposing an edit. The user presses Upload in AMC. "
                "Ask the user to look at AMC for confirmations. Cached controller values may be stale."
            ),
        )
        self._http: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None
        self._auth: LocalAuthorization | None = None
        for name, method in inspect.getmembers(AmcMcpOperations, inspect.isfunction):
            if name.startswith("amc_"):
                self._register(method)

    def _register(self, method: Callable) -> None:
        name = method.__name__
        signature = inspect.signature(method)
        read_only = name.startswith(
            ("amc_get_", "amc_search_", "amc_validate_", "amc_analyze_", "amc_ftp_list", "amc_ftp_verify")
        )
        annotations = ToolAnnotations(
            read_only_hint=read_only,
            destructive_hint=name.startswith(("amc_delete", "amc_ftp_delete", "amc_ftp_upload", "amc_ftp_rename")),
            idempotent_hint=read_only,
            open_world_hint=False,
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
        expected_step = signature.parameters.get("expected_step")
        if expected_step is not None and expected_step.default is inspect.Parameter.empty:
            parameters.append(inspect.Parameter("editor_session_id", inspect.Parameter.KEYWORD_ONLY, annotation=str))
            handler.__annotations__["editor_session_id"] = str
        parameters.append(inspect.Parameter("context", inspect.Parameter.KEYWORD_ONLY, annotation=Context))
        vars(handler)["__signature__"] = signature.replace(parameters=parameters, return_annotation=CallToolResult)
        self.sdk.tool(name=name, annotations=annotations, structured_output=False)(handler)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/mcp"

    def start(self, *, token: str | None = None) -> None:
        if token is None:
            token = read_token(create=True)
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            if os.name == "posix":
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind(("127.0.0.1", self.port))
            listener.listen()
            self.port = listener.getsockname()[1]
            self._auth = LocalAuthorization(self.sdk.streamable_http_app(json_response=False), self.port, token)
            self._http = uvicorn.Server(
                uvicorn.Config(self._auth, access_log=False, log_config=None, ws="none", timeout_graceful_shutdown=2)
            )
            server = self._http

            def serve() -> None:
                with listener:
                    server.run(sockets=[listener])

            self._thread = threading.Thread(target=serve, name="AMC MCP HTTP", daemon=True)
            self._thread.start()
        except BaseException:
            listener.close()
            raise

    def regenerate_token(self) -> None:
        """Atomically publish a new credential and invalidate the active listener's old one."""
        path = token_path()
        token = secrets.token_urlsafe(32)
        with NamedTemporaryFile(dir=path.parent, mode="w", encoding="ascii", delete=False) as output:
            temporary = Path(output.name)
            output.write(token)
        try:
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
        if self._auth is not None:
            self._auth.authorization = b"Bearer " + token.encode("ascii")

    def stop(self) -> None:
        if self._http is not None:
            self._http.should_exit = True
        if self._thread is not None:
            self._thread.join(timeout=4)

    @staticmethod
    def add_argparse_arguments(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
        parser.add_argument("--mcp-server", action="store_true", help="Enable the local MCP editor interface.")
        parser.add_argument("--mcp-stdio-proxy", action="store_true", help="Forward stdio MCP to a running AMC editor.")
        parser.add_argument("--mcp-port", type=int, help="Local MCP HTTP port (default 8735).")
        return parser


def validate_mcp_runtime(bridge: EditorBridge) -> None:
    """Verify authenticated tool calls over HTTP and through the packaged stdio proxy."""
    server = AmcMcpServer(bridge, port=0)
    token = secrets.token_urlsafe(32)

    async def verify_status(client: Client, transport: str) -> None:
        reply = await client.call_tool("amc_get_status", {})
        status = reply.structured_content or {}
        if reply.is_error or status.get("ok") is not True or status.get("editor_active") is not False:
            message = f"Unexpected MCP status response over {transport}: {status!r}"
            raise RuntimeError(message)

    async def verify_transports(token_file: Path) -> None:
        async with (
            asyncio.timeout(10),
            httpx2.AsyncClient(headers={"Authorization": "Bearer " + token}, trust_env=False, timeout=5) as http,
            Client(streamable_http_client(server.url, http_client=http), read_timeout_seconds=5) as client,
        ):
            await verify_status(client, "HTTP")
        args = [] if getattr(sys, "frozen", False) else ["-m", "ardupilot_methodic_configurator"]
        args.extend(["--mcp-stdio-proxy", "--mcp-port", str(server.port), "--_mcp-validation-token-file", str(token_file)])
        command = StdioServerParameters(command=sys.executable, args=args)
        async with asyncio.timeout(25), Client(command, read_timeout_seconds=15) as client:
            await verify_status(client, "stdio")

    server.start(token=token)
    try:
        with TemporaryDirectory() as directory:
            token_file = Path(directory) / "mcp_token"
            token_file.write_text(token, encoding="ascii")
            asyncio.run(verify_transports(token_file))
    finally:
        server.stop()
