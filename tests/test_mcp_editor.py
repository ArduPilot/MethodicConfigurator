#!/usr/bin/env python3
"""
Test the opt-in MCP server and its file-transfer and log-analysis tools.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

import _tkinter
import asyncio
import errno
import inspect
import json
import logging
import os
import weakref
from argparse import ArgumentParser, Namespace
from concurrent.futures import Future, ThreadPoolExecutor, wait
from contextlib import nullcontext
from pathlib import Path
from shutil import copyfile
from threading import get_ident
from typing import TYPE_CHECKING, BinaryIO
from unittest.mock import Mock, create_autospec

import httpx2
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from starlette.responses import Response

from ardupilot_methodic_configurator import (
    __main__,
    data_model_mcp_operations,
    frontend_tkinter_file_browser,
    frontend_tkinter_mcp_bridge,
)
from ardupilot_methodic_configurator.backend_filesystem_program_settings import ProgramSettings
from ardupilot_methodic_configurator.backend_flightcontroller_files import FlightControllerLogFile
from ardupilot_methodic_configurator.backend_mcp_server import AmcMcpServer, LocalAuthorization
from ardupilot_methodic_configurator.backend_mcp_session import SessionToken, read_token, token_path
from ardupilot_methodic_configurator.data_model_local_path_policy import LocalPathPolicy
from ardupilot_methodic_configurator.data_model_mcp_dto import McpErrorCode, McpRequestError, WireResult
from ardupilot_methodic_configurator.data_model_mcp_operations import AmcMcpOperations, OperationContext, WindowContext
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
        frontend_tkinter_file_browser.create_argument_parser,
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
            expected.update(
                {
                    "amc_ftp_delete",
                    "amc_ftp_download",
                    "amc_ftp_download_last_log",
                    "amc_ftp_list",
                    "amc_ftp_mkdir",
                    "amc_ftp_rename",
                    "amc_ftp_upload",
                    "amc_ftp_verify",
                }
            )
            files = await session.call_tool("amc_ftp_list", {"remote_dir": "/", "offset": 0})
            assert files.structured_content == {"ok": True, "entries": [], "truncated": False, "next_offset": None}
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


def test_user_can_list_every_entry_in_a_large_controller_directory() -> None:
    """
    Follow directory listing pages to the last entry.

    GIVEN a controller directory with more than 1,000 entries
    WHEN the client follows the listing's continuation
    THEN it sees every entry once and the final page has no continuation.
    """
    editor = create_autospec(ParameterEditor, instance=True)
    editor.is_fc_link_connected = True
    editor.is_mavftp_supported = True
    entries = [FlightControllerLogFile(f"{index}.bin", f"/logs/{index}.bin", 10) for index in range(1001)]
    editor.get_remote_files.return_value = entries
    window = WindowContext(editor.get_vehicle_directory, editor.get_log_analysis_context_inputs, editor)
    operations = AmcMcpOperations(OperationContext(window, lambda work: work(), Mock(), Mock()))

    first = operations.amc_ftp_list("/logs")

    assert first.data["truncated"] is True
    assert len(first.data["entries"]) == 1000
    assert first.data["next_offset"] == 1000
    final = operations.amc_ftp_list("/logs", offset=first.data["next_offset"])
    assert final.data["truncated"] is False
    assert final.data["next_offset"] is None
    assert [entry["name"] for entry in first.data["entries"] + final.data["entries"]] == [entry.name for entry in entries]


def test_declined_file_deletion_leaves_the_controller_untouched() -> None:
    editor = create_autospec(ParameterEditor, instance=True)
    editor.is_fc_link_connected = True
    editor.is_mavftp_supported = True
    confirm = Mock(return_value=False)
    worker = Mock()
    services = AmcMcpOperations(
        OperationContext(
            WindowContext(editor.get_vehicle_directory, editor.get_log_analysis_context_inputs, editor),
            worker,
            Mock(),
            confirm,
        )
    )

    with pytest.raises(McpRequestError) as failed:
        services.amc_ftp_delete("/example")

    assert failed.value.code == McpErrorCode.USER_DECLINED
    confirm.assert_called_once()
    worker.assert_not_called()
    editor.delete_remote_path.assert_not_called()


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


def test_partial_download_failure_preserves_file_results_in_both_representations() -> None:
    result = WireResult.failure(
        McpErrorCode.REMOTE_ERROR, "Download failed", files=[{"path": Path("log.bin"), "size": float("nan")}]
    )
    assert result.is_error
    assert (
        json.loads(result.text)
        == result.data
        == {
            "ok": False,
            "code": "REMOTE_ERROR",
            "message": "Download failed",
            "details": {},
            "files": [{"path": "log.bin", "size": None}],
        }
    )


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


def test_expired_confirmation_cannot_authorize_deletion() -> None:
    editor = create_autospec(ParameterEditor, instance=True)
    editor.is_fc_link_connected = True
    editor.is_mavftp_supported = True
    check = Mock()

    def accept_late(_message: str) -> bool:
        check.side_effect = McpRequestError(McpErrorCode.TIMEOUT, "Expired")
        return True

    worker = Mock()
    services = AmcMcpOperations(
        OperationContext(
            WindowContext(editor.get_vehicle_directory, editor.get_log_analysis_context_inputs, editor),
            worker,
            check,
            accept_late,
        )
    )
    with pytest.raises(McpRequestError) as failed:
        services.amc_ftp_delete("/example")
    assert failed.value.code == McpErrorCode.TIMEOUT
    worker.assert_not_called()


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


@pytest.mark.parametrize("scenario", ["normal", "fallback", "race", "fallback_race", "interrupted", "bad_crc"])
def test_download_publishes_only_verified_files_without_overwriting_other_writers(
    scenario: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    destination = tmp_path / "logs" / "flight.bin"
    editor = create_autospec(ParameterEditor, instance=True)
    editor.is_fc_link_connected = True
    editor.is_mavftp_supported = True
    editor.verify_remote_file.return_value = scenario != "bad_crc"

    def download(_remote: str, local: str, _progress: object) -> bool:
        Path(local).write_bytes(b"flight data")
        if scenario in {"race", "fallback_race"}:
            destination.write_bytes(b"competing writer")
        return True

    def interrupt(_source: BinaryIO, output: BinaryIO) -> None:
        output.write(b"partial")
        message = "copy interrupted"
        raise OSError(message)

    editor.download_remote_file.side_effect = download
    window = WindowContext(lambda: str(tmp_path), Mock(), editor)
    operations = AmcMcpOperations(OperationContext(window, lambda work: work(), Mock(), Mock()))
    if scenario in {"fallback", "fallback_race", "interrupted"}:
        monkeypatch.setattr(os, "link", Mock(side_effect=OSError(errno.ENOTSUP, "no hard links")))
    if scenario == "interrupted":
        monkeypatch.setattr(data_model_mcp_operations, "copyfileobj", interrupt)

    result = operations.amc_ftp_download(["/APM/flight.bin"])
    success = scenario in {"normal", "fallback"}
    assert result.is_error is not success
    assert result.data["files"][0]["status"] == ("downloaded" if success else "error")
    if scenario in {"interrupted", "bad_crc"}:
        assert not list(destination.parent.iterdir())
    else:
        assert list(destination.parent.iterdir()) == [destination]
        assert destination.read_bytes() == (b"flight data" if success else b"competing writer")
        if scenario == "fallback" and os.name == "posix":
            assert destination.stat().st_mode & 0o077 == 0


@pytest.mark.parametrize("change", ["unchanged", "edited", "replaced"])
def test_approved_download_overwrites_only_the_unchanged_file(tmp_path: Path, change: str) -> None:
    """
    Preserve files that change during an approved overwrite.

    GIVEN an existing file and permission to overwrite it
    WHEN the download completes after a possible competing save
    THEN AMC replaces the original only if it is unchanged.
    """
    destination = tmp_path / "flight.bin"
    destination.write_bytes(b"old")
    original = destination.stat()
    editor = create_autospec(ParameterEditor, instance=True)
    editor.is_fc_link_connected = True
    editor.is_mavftp_supported = True
    editor.verify_remote_file.return_value = True
    confirm = Mock(return_value=True)

    def download(_remote: str, local: str, _progress: object) -> bool:
        Path(local).write_bytes(b"flight data")
        if change == "edited":
            destination.write_bytes(b"another program edited this file")
        elif change == "replaced":
            replacement = tmp_path / "replacement"
            replacement.write_bytes(b"new")
            os.utime(replacement, ns=(original.st_atime_ns, original.st_mtime_ns))
            replacement.replace(destination)
        return True

    editor.download_remote_file.side_effect = download
    window = WindowContext(lambda: str(tmp_path), Mock(), editor)
    operations = AmcMcpOperations(OperationContext(window, lambda work: work(), Mock(), confirm))

    result = operations.amc_ftp_download(["/APM/flight.bin"], local_dir=".", overwrite=True)

    confirm.assert_called_once()
    assert result.is_error is (change != "unchanged")
    expected = {"unchanged": b"flight data", "edited": b"another program edited this file", "replaced": b"new"}
    assert destination.read_bytes() == expected[change]
    assert list(tmp_path.iterdir()) == [destination]


@pytest.mark.parametrize("second", ["flight.bin", "alias.bin"])
def test_duplicate_download_destinations_fail_before_overwrite_prompt(tmp_path: Path, second: str) -> None:
    (tmp_path / "flight.bin").touch()
    if second != "flight.bin":
        (tmp_path / second).hardlink_to(tmp_path / "flight.bin")
    window = WindowContext(lambda: str(tmp_path), Mock(), Mock())
    ask = Mock(return_value=True)
    operations = AmcMcpOperations(OperationContext(window, Mock(), Mock(), ask))
    with pytest.raises(McpRequestError) as failed:
        operations.amc_ftp_download(["/a/flight.bin", f"/b/{second}"], local_dir=".", overwrite=True)
    assert failed.value.code == McpErrorCode.PATH_NOT_ALLOWED
    ask.assert_not_called()


def test_batch_download_progress_spans_all_files(tmp_path: Path) -> None:
    def download(_remote: str, _local: str, report: "Callable[[int, int], None]") -> bool:
        size = 1000 if _remote == "/a.bin" else 2
        report(size // 2, size)
        report(size, size)
        return True

    editor = Mock()
    editor.download_remote_file.side_effect = download
    progress = Mock()
    window = WindowContext(lambda: str(tmp_path), Mock(), editor)
    operations = AmcMcpOperations(OperationContext(window, lambda work: work(), Mock(), Mock(), progress))
    assert not operations.amc_ftp_download(["/a.bin", "/b.bin"], verify_crc=False).is_error
    assert [call.args for call in progress.call_args_list] == [(50, 200), (100, 200), (150, 200), (200, 200)]


def test_timeout_during_fallback_copy_discards_download(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    check = Mock()

    def expire(_source: BinaryIO, output: BinaryIO) -> None:
        output.write(b"data")
        check.side_effect = McpRequestError(McpErrorCode.TIMEOUT, "expired")

    monkeypatch.setattr(os, "link", Mock(side_effect=OSError(errno.ENOTSUP, "no hard links")))
    monkeypatch.setattr(data_model_mcp_operations, "copyfileobj", expire)
    window = WindowContext(lambda: str(tmp_path), Mock(), Mock())
    operations = AmcMcpOperations(OperationContext(window, lambda work: work(), check, Mock()))
    with pytest.raises(McpRequestError) as failed:
        operations.amc_ftp_download(["/a.bin"], verify_crc=False)
    assert failed.value.code == McpErrorCode.TIMEOUT
    assert not list((tmp_path / "logs").iterdir())


def test_cancelled_fallback_copy_preserves_destination_with_different_file_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    Limit cleanup to the file created by the download.

    GIVEN: The destination filesystem requires an exclusive fallback copy
    WHEN: The copy is cancelled and file identity checks report a different file
    THEN: Cleanup leaves the destination alone
    """
    check = Mock()

    def expire(_source: BinaryIO, output: BinaryIO) -> None:
        output.write(b"contents")
        check.side_effect = McpRequestError(McpErrorCode.TIMEOUT, "expired")

    monkeypatch.setattr(os, "link", Mock(side_effect=OSError(errno.ENOTSUP, "no hard links")))
    monkeypatch.setattr(os.path, "samestat", Mock(return_value=False))
    monkeypatch.setattr(data_model_mcp_operations, "copyfileobj", expire)
    window = WindowContext(lambda: str(tmp_path), Mock(), Mock())
    operations = AmcMcpOperations(OperationContext(window, lambda work: work(), check, Mock()))

    with pytest.raises(McpRequestError) as failed:
        operations.amc_ftp_download(["/a.bin"], verify_crc=False)

    assert failed.value.code == McpErrorCode.TIMEOUT
    assert (tmp_path / "logs" / "a.bin").read_bytes() == b"contents"


def test_user_can_upload_to_a_new_remote_directory(tmp_path: Path) -> None:
    """
    Upload to a missing parent directory.

    GIVEN a local file and a destination in a missing remote directory
    WHEN the user approves an upload without overwrite
    THEN AMC delegates to the uploader and reports the verified transfer.
    """
    local = tmp_path / "flight.bin"
    local.write_bytes(b"flight data")
    remote = "/APM/new/flight.bin"
    editor = create_autospec(ParameterEditor, instance=True)
    editor.is_fc_link_connected = True
    editor.is_mavftp_supported = True
    editor.get_remote_files.side_effect = FileNotFoundError("/APM/new")
    editor.upload_file_to_fc.return_value = True
    editor.verify_remote_file.return_value = True
    confirm = Mock(return_value=True)
    window = WindowContext(lambda: str(tmp_path), Mock(), editor)
    operations = AmcMcpOperations(OperationContext(window, lambda work: work(), Mock(), confirm))

    result = operations.amc_ftp_upload(local.name, remote)

    assert result.data == {"ok": True, "remote_path": remote, "verified": True}
    confirm.assert_called_once()
    editor.upload_file_to_fc.assert_called_once_with(str(local), remote, None)


def test_cancelled_upload_finishes_controller_io_without_starting_crc(tmp_path: Path) -> None:
    editor = create_autospec(ParameterEditor, instance=True)
    editor.is_fc_link_connected = True
    editor.is_mavftp_supported = True
    editor.get_remote_files.return_value = []
    (tmp_path / "flight.bin").write_bytes(b"flight data")
    check, progress = Mock(), Mock()
    expired = McpRequestError(McpErrorCode.TIMEOUT, "Cancelled")

    def upload(_local: str, _remote: str, report: "Callable[[int, int], None]") -> bool:
        check.side_effect = expired
        report(1, 2)
        report(2, 2)
        return True

    editor.upload_file_to_fc.side_effect = upload
    editor.verify_remote_file.return_value = True
    window = WindowContext(lambda: str(tmp_path), Mock(), editor)
    operations = AmcMcpOperations(OperationContext(window, lambda work: work(), check, Mock(), progress))
    with pytest.raises(McpRequestError) as failed:
        operations.amc_ftp_upload("flight.bin", "/APM/flight.bin")
    assert failed.value is expired
    progress.assert_called_with(2, 2)
    editor.verify_remote_file.assert_not_called()


def test_cancelled_download_finishes_controller_io_but_discards_the_file(tmp_path: Path) -> None:
    editor = create_autospec(ParameterEditor, instance=True)
    editor.is_fc_link_connected = True
    editor.is_mavftp_supported = True
    check, progress = Mock(), Mock()
    expired = McpRequestError(McpErrorCode.TIMEOUT, "Cancelled")

    def download(_remote: str, local: str, report: "Callable[[int, int], None]") -> bool:
        check.side_effect = expired
        report(1, 2)
        Path(local).write_bytes(b"flight data")
        report(2, 2)
        return True

    editor.download_remote_file.side_effect = download
    window = WindowContext(lambda: str(tmp_path), Mock(), editor)
    operations = AmcMcpOperations(OperationContext(window, lambda work: work(), check, Mock(), progress))
    with pytest.raises(McpRequestError) as failed:
        operations.amc_ftp_download(["/APM/flight.bin", "/APM/next.bin"])
    assert failed.value is expired
    progress.assert_called_with(100, 200)
    editor.download_remote_file.assert_called_once()
    editor.verify_remote_file.assert_not_called()
    assert not list((tmp_path / "logs").iterdir())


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
