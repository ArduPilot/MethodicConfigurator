#!/usr/bin/env python3
"""
Test the opt-in MCP server and its file-transfer and log-analysis tools.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

import _tkinter
import asyncio
import inspect
import logging
import weakref
from argparse import ArgumentParser, Namespace
from concurrent.futures import Future, ThreadPoolExecutor, wait
from contextlib import nullcontext
from pathlib import Path
from shutil import copyfile
from threading import get_ident
from typing import TYPE_CHECKING
from unittest.mock import Mock, create_autospec

import httpx2
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from starlette.responses import Response

from ardupilot_methodic_configurator import (
    __main__,
    frontend_tkinter_mcp_bridge,
)
from ardupilot_methodic_configurator.backend_filesystem_program_settings import ProgramSettings
from ardupilot_methodic_configurator.backend_mcp_server import AmcMcpServer, LocalAuthorization
from ardupilot_methodic_configurator.backend_mcp_session import SessionToken, read_token, token_path
from ardupilot_methodic_configurator.data_model_local_path_policy import LocalPathPolicy
from ardupilot_methodic_configurator.data_model_mcp_dto import McpErrorCode, McpRequestError, WireResult
from ardupilot_methodic_configurator.data_model_mcp_operations import AmcMcpOperations, WindowContext
from ardupilot_methodic_configurator.data_model_mcp_tool_policy import TOOLS, Tool, ToolKind
from ardupilot_methodic_configurator.data_model_parameter_editor import LogAnalysisInputs, ParameterEditor
from ardupilot_methodic_configurator.frontend_tkinter_mcp_bridge import (
    TkMcpBridge,
    editor_context,
    mcp_session,
)

if TYPE_CHECKING:
    import tkinter as tk
    from collections.abc import Callable


@pytest.mark.parametrize(
    "parser_factory",
    [
        __main__.create_argument_parser,
    ],
)
def test_entry_points_accept_mcp_flag(parser_factory: "Callable[[], ArgumentParser]") -> None:
    assert parser_factory().parse_args(["--mcp-server", "--mcp-port", "0"]).mcp_server
    defaults = parser_factory().parse_args([])
    assert not defaults.mcp_server
    assert defaults.mcp_port == 8735


def test_public_tool_names_are_unique_and_cover_the_operations() -> None:
    assert len({tool.name for tool in TOOLS}) == len(TOOLS)
    operations = {
        method for name, method in inspect.getmembers(AmcMcpOperations, inspect.isfunction) if name.startswith("amc_")
    }
    assert {tool.method for tool in TOOLS} == operations
    for tool in TOOLS:
        bound = getattr(AmcMcpOperations(Mock()), tool.method.__name__)
        assert tool.public_signature() == inspect.signature(bound)


def test_tool_rejects_a_missing_operations_receiver() -> None:
    def invalid(remote_path: str) -> WireResult:
        return WireResult.success(path=remote_path)

    with pytest.raises(TypeError, match="amc_invalid"):
        Tool("amc_invalid", invalid, TOOLS[0].policy).public_signature()


def test_tool_rejects_arguments_that_cannot_be_forwarded_as_client_keywords() -> None:
    class InvalidOperations:
        """Methods whose parameters conflict with MCP dispatch."""

        def reserved(self, context: str) -> WireResult:
            return WireResult.success(value=context)

        def positional(self, path: str, /) -> WireResult:
            return WireResult.success(value=path)

    for method in (InvalidOperations.reserved, InvalidOperations.positional):
        with pytest.raises(TypeError, match="unsupported tool argument"):
            Tool("amc_invalid", method, TOOLS[0].policy).public_signature()


def test_server_is_opt_in(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO), mcp_session(Namespace(mcp_server=False), ToolKind.FILE_TRANSFER) as bridge:
        assert bridge is None
    assert "MCP server URL" not in caplog.text


async def use_tools(url: str, token: str, kinds: tuple[ToolKind, ...]) -> None:
    async with httpx2.AsyncClient(trust_env=False) as unauthorized:
        response = await unauthorized.post(url)
        assert response.status_code == 401
        assert token not in response.text

    async with (
        httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}, trust_env=False) as client,
        streamable_http_client(url, http_client=client) as (read, write),
        ClientSession(read, write) as session,
    ):
        await session.initialize()
        tools = (await session.list_tools()).tools
        available = {tool.name for tool in tools}
        for tool in tools:
            assert tool.annotations is not None
            assert tool.annotations.open_world_hint is (tool.name == "amc_analyze_bin_log"), tool.name
        expected = set()
        if ToolKind.FILE_TRANSFER in kinds:
            expected.add("amc_ftp_list")
            files = await session.call_tool("amc_ftp_list", {"remote_dir": "/"})
            assert files.structured_content == {"ok": True, "entries": [], "truncated": False}
        assert available == expected


def run_client(url: str, token: str, kinds: tuple[ToolKind, ...]) -> None:
    with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
        runner.run(asyncio.wait_for(use_tools(url, token, kinds), timeout=12))


def window_for_tools(log: Path) -> WindowContext:
    editor = create_autospec(ParameterEditor, instance=True)
    editor.get_vehicle_directory.return_value = str(log.parent)
    editor.is_fc_link_connected = True
    editor.is_mavftp_supported = True
    owner = get_ident()

    def list_files(_directory: str) -> list[object]:
        assert get_ident() != owner, "Controller work ran on the Tk thread"
        return []

    editor.get_remote_files.side_effect = list_files
    editor.get_log_analysis_context_inputs.return_value = LogAnalysisInputs("", "", {}, {}, None)
    return editor_context(editor)


@pytest.mark.parametrize(
    "kinds",
    [
        (ToolKind.FILE_TRANSFER,),
    ],
)
def test_authenticated_client_can_use_the_tools_offered_by_its_window(
    kinds: tuple[ToolKind, ...],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    tk_root: "tk.Tk",
) -> None:
    log = tmp_path / "flight.bin"
    copyfile(Path(__file__).parent / "fixtures" / "backend_log_80k.bin", log)
    bridge = TkMcpBridge()
    monkeypatch.setattr(ProgramSettings, "_user_config_dir", lambda: str(tmp_path))
    monkeypatch.setattr(ProgramSettings, "mcp_allowed_log_dirs", list)
    server = AmcMcpServer(bridge, frozenset(kinds), 0)

    with caplog.at_level(logging.INFO):
        server.start()
    try:
        log_records = {record.msg: record for record in caplog.records if record.levelno == logging.INFO}
        assert log_records["MCP server URL: %s"].args == (server.url,)
        credential = token_path(server.port)
        assert log_records["MCP authentication token file: %s"].args == (credential,)
        token = credential.read_text(encoding="ascii")
        assert len(token) >= 40
        assert token not in caplog.text

        reservations = dict.fromkeys(kinds, lambda: nullcontext(enter_result=True))
        with bridge.bind(tk_root, window_for_tools(log), reservations), ThreadPoolExecutor(max_workers=1) as pool:
            result = pool.submit(run_client, server.url, token, kinds)
            while not wait([result], timeout=0.01).done:
                tk_root.tk.dooneevent(_tkinter.TIMER_EVENTS | _tkinter.DONT_WAIT)
            result.result()
    finally:
        server.stop()
    assert not credential.exists()


@pytest.mark.parametrize(
    "value", ["flight\0.bin", r"\\host\share\flight.bin", "//host/share/flight.bin", r"\\?\UNC\host\share\flight.bin"]
)
def test_invalid_local_paths_are_rejected_before_filesystem_access(
    value: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    resolve = Mock(side_effect=AssertionError("An invalid path reached filesystem resolution"))
    monkeypatch.setattr(Path, "resolve", resolve)
    with pytest.raises(McpRequestError) as failed:
        LocalPathPolicy().resolve(value, str(tmp_path))
    assert failed.value.code == McpErrorCode.PATH_NOT_ALLOWED
    resolve.assert_not_called()


def test_selected_log_does_not_grant_access_to_its_directory(tmp_path: Path) -> None:
    project = tmp_path / "vehicle"
    project.mkdir()
    selected = tmp_path / "selected.bin"
    selected.touch()
    configured = [str(tmp_path / "archive")]
    paths = LocalPathPolicy.for_window(configured, str(selected))
    configured.append(str(tmp_path))
    assert paths.resolve("log.bin", str(project)) == project / "log.bin"
    assert paths.resolve(str(selected), str(project)) == selected
    assert paths.resolve(str(tmp_path / "archive" / "other.bin"), str(project)) == tmp_path / "archive" / "other.bin"
    for denied in (tmp_path / "sibling.bin", selected / "child"):
        with pytest.raises(McpRequestError) as failed:
            paths.resolve(str(denied), str(project))
        assert failed.value.code == McpErrorCode.PATH_NOT_ALLOWED


def test_invalid_log_directories_do_not_block_window_binding(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    policy = LocalPathPolicy.for_window([str(tmp_path / "bad") + "\0", str(tmp_path)])
    assert policy.directories == (tmp_path.resolve(),)
    assert "mcp_allowed_log_dirs" in caplog.text


def test_bridge_reports_busy_without_starting_a_controller_operation(tk_root: "tk.Tk") -> None:
    bridge = TkMcpBridge()
    editor = create_autospec(ParameterEditor, instance=True)
    window = WindowContext(editor.get_vehicle_directory, editor.get_log_analysis_context_inputs, editor)
    tool = next(entry for entry in TOOLS if entry.name == "amc_ftp_list")

    async def call_busy_window() -> None:
        pending = asyncio.create_task(bridge.call(tool, {}, Mock()))
        async with asyncio.timeout(2):
            while not pending.done():
                tk_root.tk.dooneevent(_tkinter.TIMER_EVENTS | _tkinter.DONT_WAIT)
                await asyncio.sleep(0.01)
        assert (await pending).data["code"] == McpErrorCode.BUSY

    with bridge.bind(tk_root, window, {ToolKind.FILE_TRANSFER: lambda: nullcontext(enter_result=False)}):
        asyncio.run(call_busy_window())
    editor.get_remote_files.assert_not_called()


def test_failed_worker_releases_tk_variable_while_error_is_retained(tk_root: "tk.Tk") -> None:
    bridge = TkMcpBridge()
    editor = create_autospec(ParameterEditor, instance=True)
    editor.is_fc_link_connected = editor.is_mavftp_supported = True
    editor.get_remote_files.side_effect = RuntimeError("listing failed")
    window = WindowContext(editor.get_vehicle_directory, editor.get_log_analysis_context_inputs, editor)
    tool = next(entry for entry in TOOLS if entry.name == "amc_ftp_list")

    async def call_window() -> None:
        pending = asyncio.create_task(bridge.call(tool, {}, Mock()))
        async with asyncio.timeout(2):
            while not pending.done():
                tk_root.tk.dooneevent(_tkinter.TIMER_EVENTS | _tkinter.DONT_WAIT)
                await asyncio.sleep(0.01)
        assert (await pending).data["code"] == McpErrorCode.INTERNAL_ERROR
        assert set(map(str, tk_root.tk.call("info", "vars", "PY_VAR*"))) <= before

    before = set(map(str, tk_root.tk.call("info", "vars", "PY_VAR*")))
    with bridge.bind(tk_root, window, {ToolKind.FILE_TRANSFER: lambda: nullcontext(enter_result=True)}):
        asyncio.run(call_window())


def test_failed_worker_releases_future_even_while_traceback_is_retained(
    tk_root: "tk.Tk", monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    Release the worker future on the Tk thread after an error.

    GIVEN: Background work raises an exception
    WHEN: The Tk dispatcher reads the result and retains the traceback
    THEN: The traceback does not keep the future alive
    """
    futures: list[weakref.ReferenceType[Future[None]]] = []

    class TrackedFuture(Future[None]):  # pylint: disable=too-few-public-methods
        """Record each worker future without keeping it alive."""

        def __init__(self) -> None:
            super().__init__()
            futures.append(weakref.ref(self))

    def fail() -> None:
        message = "background operation failed"
        raise RuntimeError(message)

    monkeypatch.setattr(frontend_tkinter_mcp_bridge, "Future", TrackedFuture)
    with pytest.raises(RuntimeError, match="background operation failed") as failed:
        TkMcpBridge._run_worker(tk_root, fail)  # pylint: disable=protected-access

    assert failed.value.__traceback__ is not None
    assert futures[0]() is None


def test_rotating_a_credential_preserves_other_listeners(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ProgramSettings, "user_config_directory", lambda: tmp_path)
    old = SessionToken.issue(8735)
    other = SessionToken.issue(8736)
    assert old.value not in repr(old)
    assert read_token(8735) == old.value
    current = SessionToken.issue(8735)
    old.remove()
    assert read_token(8735) == current.value != old.value
    assert read_token(8736) == other.value
    current.remove()
    current.remove()
    other.remove()
    assert not list(tmp_path.iterdir())


def test_failed_credential_publication_cleans_up_temporary_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ProgramSettings, "user_config_directory", lambda: tmp_path)
    destination = token_path(8735)
    destination.mkdir()
    with pytest.raises((IsADirectoryError, PermissionError, FileExistsError)):
        SessionToken.issue(8735)
    assert list(tmp_path.iterdir()) == [destination]


@pytest.mark.parametrize(
    ("headers", "status"),
    [
        ([], 204),
        ([("Host", "localhost:8735"), ("Origin", "http://localhost:8735")], 204),
        ([("Host", "example.invalid:8735")], 403),
        ([("Host", "127.0.0.1:8736")], 403),
        ([("Host", "localhost:8735"), ("Host", "127.0.0.1:8735")], 403),
        ([("Origin", "https://example.invalid")], 403),
        ([("Origin", "http://127.0.0.1:8736")], 403),
        ([("Origin", "null")], 403),
        ([("Origin", "http://localhost:8735")] * 2, 403),
        ([("Authorization", "Bearer invalid")], 401),
    ],
)
def test_loopback_authorization_checks_headers_before_dispatch(headers: list[tuple[str, str]], status: int) -> None:
    async def send() -> None:
        app = LocalAuthorization(Response(status_code=204), 8735, "test-session")
        async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), trust_env=False) as client:
            response = await client.post(
                "http://127.0.0.1:8735/mcp", headers=[("Authorization", "Bearer test-session"), *headers]
            )
            assert response.status_code == status
            assert "test-session" not in response.text

    asyncio.run(send())


def test_bridge_rejects_unbound_full_and_abandoned_requests() -> None:
    bridge = TkMcpBridge()
    tool = next(entry for entry in TOOLS if entry.name == "amc_ftp_list")

    async def exercise_queue() -> None:
        with pytest.raises(McpRequestError) as unbound:
            await bridge.call(tool, {}, Mock())
        assert unbound.value.code == McpErrorCode.NO_ACTIVE_EDITOR

        # Hold the Tk event loop still so the queue reaches its 32-request capacity.
        with bridge.bind(
            Mock(), WindowContext(Mock(), Mock()), {ToolKind.FILE_TRANSFER: lambda: nullcontext(enter_result=True)}
        ):
            queued = [asyncio.create_task(bridge.call(tool, {}, Mock())) for _ in range(32)]
            await asyncio.sleep(0)
            with pytest.raises(McpRequestError) as full:
                await asyncio.wait_for(bridge.call(tool, {}, Mock()), 2)
            assert full.value.code == McpErrorCode.BUSY
        results = await asyncio.wait_for(asyncio.gather(*queued, return_exceptions=True), 2)
        assert all(isinstance(exc, McpRequestError) and exc.code == McpErrorCode.NO_ACTIVE_EDITOR for exc in results)

    asyncio.run(exercise_queue())
