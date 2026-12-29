#!/usr/bin/env python3
"""
Test the opt-in MCP server and its file-transfer and log-analysis tools.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

# pylint: disable=too-many-lines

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
from functools import partial
from pathlib import Path
from shutil import copyfile
from threading import get_ident
from typing import TYPE_CHECKING, BinaryIO, Literal
from unittest.mock import Mock, call, create_autospec
from urllib.parse import urlsplit

import httpx2
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp_types import TextContent
from starlette.responses import Response

from ardupilot_methodic_configurator import (
    __main__,
    backend_mcp_files,
    frontend_tkinter_file_browser,
    frontend_tkinter_file_browser_tasks,
    frontend_tkinter_log_analysis,
    frontend_tkinter_mcp_bridge,
)
from ardupilot_methodic_configurator.__main__ import EDITOR_MCP
from ardupilot_methodic_configurator.backend_filesystem_program_settings import ProgramSettings
from ardupilot_methodic_configurator.backend_flightcontroller_files import FlightControllerLogFile, LastLogDownloadResult
from ardupilot_methodic_configurator.backend_mcp_server import LocalAuthorization
from ardupilot_methodic_configurator.backend_mcp_session import SessionToken, read_token, token_path
from ardupilot_methodic_configurator.backend_mcp_stdio_proxy import create_argument_parser as proxy_parser
from ardupilot_methodic_configurator.data_model_local_path_policy import LocalPathPolicy
from ardupilot_methodic_configurator.data_model_mcp_dto import McpErrorCode, McpRequestError, WireResult
from ardupilot_methodic_configurator.data_model_mcp_log_report import LogIdentity, build_log_report
from ardupilot_methodic_configurator.data_model_mcp_operations import (
    AmcMcpOperations,
    EditorOperations,
    OperationContext,
    WindowContext,
)
from ardupilot_methodic_configurator.data_model_mcp_tool_policy import TOOLS, Tool, ToolKind
from ardupilot_methodic_configurator.data_model_parameter_editor import LogAnalysisInputs, ParameterEditor
from ardupilot_methodic_configurator.data_model_stages import cancellable_stages
from ardupilot_methodic_configurator.frontend_tkinter_file_browser import BROWSER_MCP
from ardupilot_methodic_configurator.frontend_tkinter_log_analysis import REPORT_MCP
from ardupilot_methodic_configurator.frontend_tkinter_mcp_bridge import (
    McpWindow,
    TkMcpBridge,
    editor_context,
    report_context,
)
from ardupilot_methodic_configurator.log_analysis import backend_log_analysis
from ardupilot_methodic_configurator.log_analysis.backend_data_sources import load_apm_pdef
from ardupilot_methodic_configurator.log_analysis.backend_log_analysis import analyze_log_file
from ardupilot_methodic_configurator.log_analysis.data_model_log_analysis import LogSummary
from ardupilot_methodic_configurator.log_analysis.data_model_log_analysis_result import LogAnalysis, LogAnalysisResult
from ardupilot_methodic_configurator.log_analysis.data_model_log_availability import (
    AvailabilityIssue,
    LogAvailabilityResult,
    LogAvailabilityState,
)

if TYPE_CHECKING:
    import tkinter as tk
    from collections.abc import Callable


@pytest.mark.parametrize(
    "parser_factory",
    [
        __main__.create_argument_parser,
        frontend_tkinter_file_browser.create_argument_parser,
        frontend_tkinter_log_analysis.create_argument_parser,
    ],
)
def test_entry_points_accept_mcp_flag(parser_factory: "Callable[[], ArgumentParser]") -> None:
    assert parser_factory().parse_args(["--mcp-server", "--mcp-port", "0"]).mcp_server
    defaults = parser_factory().parse_args([])
    assert not defaults.mcp_server
    assert defaults.mcp_port == proxy_parser().parse_args([]).mcp_port == 8735


def test_server_and_proxy_share_configured_port_and_allow_cli_override(monkeypatch: pytest.MonkeyPatch) -> None:
    """A custom listener port is also the default for the local assistant."""
    monkeypatch.setattr(ProgramSettings, "get_setting", lambda key: 8844 if key == "mcp_server_port" else None)
    for parser in (__main__.create_argument_parser(), proxy_parser()):
        assert parser.parse_args([]).mcp_port == 8844
        assert parser.parse_args(["--mcp-port", "8736"]).mcp_port == 8736


def test_window_enforces_configured_log_size_before_extraction(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    log = tmp_path / "flight.bin"
    log.write_bytes(b"0123456789")
    monkeypatch.setattr(ProgramSettings, "get_setting", lambda key: 8 if key == "mcp_max_log_size_bytes" else None)
    window = window_for_tools((ToolKind.LOG_ANALYSIS,), log)
    worker = Mock()
    operations = AmcMcpOperations(OperationContext(window, worker, Mock(), Mock()))
    with pytest.raises(McpRequestError) as failed:
        operations.amc_analyze_bin_log(log.name)
    assert failed.value.code == McpErrorCode.PATH_NOT_ALLOWED
    worker.assert_not_called()


def test_public_tool_names_are_unique_and_cover_the_operations() -> None:
    assert len({tool.name for tool in TOOLS}) == len(TOOLS)
    operations = {
        method
        for cls in (AmcMcpOperations, EditorOperations)
        for name, method in inspect.getmembers(cls, inspect.isfunction)
        if name.startswith("amc_")
    }
    assert {tool.method for tool in TOOLS} == operations
    for tool in TOOLS:
        receiver = (
            EditorOperations(Mock(), Mock(), "normal", apply_components=Mock())
            if tool.policy.kind is ToolKind.EDITOR
            else AmcMcpOperations(Mock())
        )
        bound = getattr(receiver, tool.method.__name__)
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
    context = Mock()
    with caplog.at_level(logging.INFO), BROWSER_MCP.session(Namespace(mcp_server=False)) as bind, bind(Mock(), context):
        context.assert_not_called()
    assert "MCP server URL" not in caplog.text


def test_unavailable_listener_leaves_the_window_usable(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    Allow normal application startup after a port conflict.

    GIVEN an occupied MCP port
    WHEN the report starts
    THEN the normal window loop runs without creating the MCP context.
    """
    server = Mock()
    server.start.side_effect = OSError("port occupied")
    monkeypatch.setattr(frontend_tkinter_mcp_bridge, "AmcMcpServer", Mock(return_value=server))
    context = Mock()
    window = Mock()
    with REPORT_MCP.session(Namespace(mcp_server=True, mcp_port=8735)) as bind, bind(window, context):
        window.run()
    window.run.assert_called_once()
    context.assert_not_called()
    window.root.after.assert_not_called()


def test_invalid_reservation_fails_before_polling_and_stops_listener(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    Detect invalid window wiring during binding.

    GIVEN a browser missing its reservation callback
    WHEN the listener binds the window
    THEN startup identifies the affected family and releases the listener.
    """
    server = Mock()
    monkeypatch.setattr(frontend_tkinter_mcp_bridge, "AmcMcpServer", Mock(return_value=server))
    window = Mock(reserve_operation=None)
    with pytest.raises(TypeError, match="FILE_TRANSFER"), BROWSER_MCP.session(Namespace(mcp_server=True, mcp_port=0)) as bind:
        bind(window, Mock())
    window.root.after.assert_not_called()
    server.stop.assert_called_once()


def test_tool_errors_preserve_expected_details_and_log_only_unexpected_errors(caplog: pytest.LogCaptureFixture) -> None:
    """
    Keep error reporting consistent across transports.

    GIVEN a known tool failure and an unexpected local exception
    WHEN both are converted to wire results
    THEN only the known error exposes details and only the unexpected error produces a traceback.
    """
    expected = McpRequestError(McpErrorCode.FILE_NOT_FOUND, "Missing", remote_dir="/logs")
    assert WireResult.from_exception("amc_ftp_list", expected) is expected.result
    assert not caplog.records
    diagnostic = "local diagnostic"
    with pytest.raises(RuntimeError) as failed:
        raise RuntimeError(diagnostic)
    result = WireResult.from_exception("amc_ftp_list", failed.value)
    assert result.data["code"] == McpErrorCode.INTERNAL_ERROR
    assert diagnostic not in result.text
    assert "amc_ftp_list" in caplog.text
    assert diagnostic in caplog.text


async def check_log_report(session: ClientSession, log: Path) -> None:
    reply = await session.call_tool("amc_analyze_bin_log", {"path": log.name})
    report = reply.structured_content
    assert isinstance(reply.content[0], TextContent)
    assert json.loads(reply.content[0].text) == report
    assert report is not None
    assert report["ok"], report
    assert report["log"]["total_messages"] > 0
    details = await session.call_tool(
        "amc_get_log_analysis_details",
        {"analysis_key": report["analysis"][0]["key"], "analysis_id": report["analysis_id"]},
    )
    assert details.structured_content is not None
    assert details.structured_content["ok"]
    assert details.structured_content["log"]["path"] == report["log"]["path"]
    assert details.structured_content["analysis_id"] == report["analysis_id"]


async def use_tools(url: str, token: str, kinds: tuple[ToolKind, ...], log: Path) -> None:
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
        if ToolKind.LOG_ANALYSIS in kinds:
            expected.update({"amc_analyze_bin_log", "amc_get_log_analysis_details"})
            await check_log_report(session, log)
        if ToolKind.EDITOR in kinds:
            expected.update(tool.name for tool in TOOLS if tool.policy.kind is ToolKind.EDITOR)
        assert available == expected


def run_client(url: str, token: str, kinds: tuple[ToolKind, ...], log: Path) -> None:
    with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
        runner.run(asyncio.wait_for(use_tools(url, token, kinds, log), timeout=12))


def window_for_tools(kinds: tuple[ToolKind, ...], log: Path) -> WindowContext:
    if kinds == (ToolKind.LOG_ANALYSIS,):
        filesystem = Mock(vehicle_dir=str(log.parent), vehicle_type="", fw_version="", configuration_steps={}, doc_dict={})
        filesystem.vehicle_components_fs.data = {}
        window = report_context(filesystem, str(log), Mock())
        assert window.editor is None
        return window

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


def listener_details(caplog: pytest.LogCaptureFixture) -> tuple[str, Path]:
    records = {
        record.msg: record.args[0] for record in caplog.records if isinstance(record.args, tuple) and len(record.args) == 1
    }
    url = records["MCP server URL: %s"]
    assert isinstance(url, str)
    port = urlsplit(url).port
    assert port
    credential = token_path(port)
    assert records["MCP authentication token file: %s"] == credential
    return url, credential


@pytest.mark.parametrize(
    "case",
    [(BROWSER_MCP, (ToolKind.FILE_TRANSFER,)), (REPORT_MCP, (ToolKind.LOG_ANALYSIS,)), (EDITOR_MCP, tuple(ToolKind))],
)
def test_authenticated_client_can_use_the_tools_offered_by_its_window(
    case: tuple[McpWindow[Mock], tuple[ToolKind, ...]],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    tk_root: "tk.Tk",
) -> None:
    profile, kinds = case
    log = tmp_path / "flight.bin"
    copyfile(Path(__file__).parent / "fixtures" / "backend_log_80k.bin", log)
    monkeypatch.setattr(ProgramSettings, "_user_config_dir", lambda: str(tmp_path))
    monkeypatch.setattr(ProgramSettings, "mcp_allowed_log_dirs", list)
    window = Mock(root=tk_root, main_frame=tk_root)
    window.reserve_operation.return_value = nullcontext(enter_result=True)

    with caplog.at_level(logging.INFO), profile.session(Namespace(mcp_server=True, mcp_port=0)) as bind:
        url, credential = listener_details(caplog)
        token = credential.read_text(encoding="ascii")
        assert len(token) >= 40
        assert token not in caplog.text

        with bind(window, lambda: window_for_tools(kinds, log)), ThreadPoolExecutor(max_workers=1) as pool:
            result = pool.submit(run_client, url, token, kinds, log)
            while not wait([result], timeout=0.01).done:
                tk_root.tk.dooneevent(_tkinter.TIMER_EVENTS | _tkinter.DONT_WAIT)
            result.result()
    if profile is EDITOR_MCP:
        assert window.reserve_operation.call_args_list == [
            call(uses_controller=True),
            call(uses_controller=False),
            call(uses_controller=False),
        ]
    else:
        assert window.reserve_operation.called
        assert all(args == call() for args in window.reserve_operation.call_args_list)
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


@pytest.mark.parametrize("cancel_at", ["progress", "extraction", "metadata", "analysis", "publication"])
def test_cancelled_log_analysis_stops_before_next_stage(
    cancel_at: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = tmp_path / "flight.bin"
    log.touch()
    check = Mock()
    expired = McpRequestError(McpErrorCode.TIMEOUT, "Cancelled")

    def extract(_path: str, progress: "Callable[[int, int], None]") -> Mock:
        if cancel_at == "progress":
            check.side_effect = expired
            progress(1, 100)
            pytest.fail("Extraction continued after cancellation")
        if cancel_at == "extraction":
            check.side_effect = expired
        return Mock(vehicle_type="ArduCopter", firmware_version=(4, 5, 0))

    def finish_stage(stage: str, result: LogSummary | None, *_args: object, **_kwargs: object) -> LogSummary | None:
        if cancel_at == stage:
            check.side_effect = expired
        return result

    def run_worker(work: "Callable[[], object]") -> object:
        result = work()
        if cancel_at == "publication":
            check.side_effect = expired
        return result

    load_metadata = Mock(side_effect=partial(finish_stage, "metadata", None))
    analyze_data = Mock(side_effect=partial(finish_stage, "analysis", log_summary(0, "")))
    monkeypatch.setattr(backend_log_analysis, "extract_log", extract)
    monkeypatch.setattr(backend_log_analysis, "load_apm_pdef", load_metadata)
    monkeypatch.setattr(backend_log_analysis, "analyze_log_data", analyze_data)
    show = Mock()
    window = WindowContext(
        lambda: str(tmp_path), lambda: LogAnalysisInputs("ArduPlane", "4.5.0", {}, {}, None), show_report=show
    )
    services = AmcMcpOperations(OperationContext(window, Mock(side_effect=run_worker), check, Mock(), notify_progress=Mock()))
    with pytest.raises(McpRequestError) as failed:
        services.amc_analyze_bin_log(log.name, allow_vehicle_mismatch=True, show_report_in_gui=True)
    assert failed.value is expired
    assert analyze_data.call_count == int(cancel_at in {"analysis", "publication"})
    assert load_metadata.call_count == int(cancel_at not in {"progress", "extraction"})
    show.assert_not_called()
    assert not window.log_cache


@pytest.mark.parametrize("log_vehicle_type", ["ArduCopter", "ArduPlane"])
def test_log_mismatch_only_reuses_project_inputs_for_the_same_vehicle_type(
    tmp_path: Path, log_vehicle_type: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    Use project inputs only for matching vehicle types.

    GIVEN an ArduPlane project and a log with different firmware
    WHEN the user allows a mismatch
    THEN only a log from the same vehicle type uses the project's components and steps.
    """
    log = tmp_path / "flight.bin"
    log.touch()
    components = {"Flight Controller": {"Firmware": {"Type": "ArduPlane"}}}
    steps = {"01_setup.param": {"Description": "Plane setup"}}
    project = LogAnalysisInputs("ArduPlane", "4.5.0", components, steps, None)
    extract = Mock(return_value=Mock(vehicle_type=log_vehicle_type, firmware_version=(4, 6, 0)))
    load_metadata = Mock(return_value={})
    analyze = Mock(return_value=log_summary(0, ""))
    monkeypatch.setattr(backend_log_analysis, "extract_log", extract)
    monkeypatch.setattr(backend_log_analysis, "load_apm_pdef", load_metadata)
    monkeypatch.setattr(backend_log_analysis, "analyze_log_data", analyze)
    window = WindowContext(lambda: str(tmp_path), lambda: project)
    operations = AmcMcpOperations(OperationContext(window, lambda work: work(), Mock(), Mock()))

    with pytest.raises(McpRequestError) as rejected:
        operations.amc_analyze_bin_log(log.name)
    assert rejected.value.code == McpErrorCode.LOG_MISMATCH
    load_metadata.assert_not_called()
    analyze.assert_not_called()
    assert not window.log_cache
    extract.assert_called_once()
    extract.reset_mock()

    result = operations.amc_analyze_bin_log(log.name, allow_vehicle_mismatch=True)

    assert not result.is_error
    assert result.data["log"]["vehicle_type"] == log_vehicle_type
    assert load_metadata.call_args.args[1:] == (log_vehicle_type, "4.6.0")
    extract.assert_called_once()
    analysis_inputs = analyze.call_args.kwargs
    assert analysis_inputs["vehicle_components"] == (components if log_vehicle_type == "ArduPlane" else {})
    assert analysis_inputs["configuration_steps"] == (steps if log_vehicle_type == "ArduPlane" else {})


@pytest.mark.parametrize("allow_mismatch", [False, True])
def test_rover_log_uses_rover_project_inputs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, allow_mismatch: bool) -> None:
    """
    Use a Rover project's inputs for its ArduRover log.

    GIVEN an ArduRover log and a Rover project
    WHEN analysis runs with the same firmware or an approved firmware mismatch
    THEN the report uses the Rover configuration steps.
    """
    log = tmp_path / "flight.bin"
    log.touch()
    steps = {"01_setup.param": {"Description": "Rover setup"}}
    project = LogAnalysisInputs("Rover", "4.6.0" if allow_mismatch else "4.5.0", {}, steps, None)
    extract = Mock(return_value=Mock(vehicle_type="ArduRover", firmware_version=(4, 5, 0)))
    analyze = Mock(return_value=log_summary(0, ""))
    load_metadata = Mock(return_value=None)
    monkeypatch.setattr(backend_log_analysis, "extract_log", extract)
    monkeypatch.setattr(backend_log_analysis, "analyze_log_data", analyze)
    monkeypatch.setattr(backend_log_analysis, "load_apm_pdef", load_metadata)
    window = WindowContext(lambda: str(tmp_path), lambda: project)
    operations = AmcMcpOperations(OperationContext(window, lambda work: work(), Mock(), Mock()))

    result = operations.amc_analyze_bin_log(log.name, allow_vehicle_mismatch=allow_mismatch)

    assert not result.is_error
    assert analyze.call_args.kwargs["configuration_steps"] == steps
    assert load_metadata.call_count == int(allow_mismatch)


def test_rover_log_metadata_uses_rover_parameter_names(tmp_path: Path) -> None:
    """
    Read Rover parameter metadata under the firmware name reported by a log.

    GIVEN Rover metadata with a Rover prefix on its parameter names
    WHEN the log analysis requests documentation for ArduRover
    THEN the parameter is available by its unprefixed name.
    """
    (tmp_path / "apm.pdef.xml").write_text(
        '<root><param name="Rover:LOG_BITMASK" humanName="Logging bitmask"/></root>', encoding="utf-8"
    )

    metadata = load_apm_pdef(str(tmp_path), "ArduRover", "4.5.0")

    assert metadata is not None
    assert "LOG_BITMASK" in metadata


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


def log_summary(count: int, message: str) -> LogSummary:
    summary = analyze_log_file(
        str(Path(__file__).parent / "fixtures" / "backend_log_80k.bin"),
        project_vehicle_type="",
        project_firmware_version="",
        vehicle_components={},
        configuration_steps={},
        apm_doc=None,
    )
    outcomes = [LogAnalysis(message, param_name="TEST", suggested_value=index) for index in range(count)]
    summary.analysis_results[:] = [
        LogAnalysisResult(available=True, outcomes=outcomes, name="Test", reason="", subsystem_key="test")
    ]
    return summary


def test_log_status_counts_analysis_problems_even_when_all_data_is_available() -> None:
    """
    Report problems found in a complete log.

    GIVEN a log with no missing data or failed steps
    WHEN analysis produces informational, warning and critical findings
    THEN the report counts the warning and critical finding and flags the log for review.
    """
    summary = log_summary(3, "finding")
    summary.availability_results.clear()
    summary.step_results.clear()
    outcomes = summary.analysis_results[0].outcomes
    outcomes[0].severity = "informational"
    outcomes[1].severity = "warning"
    outcomes[2].severity = "critical"

    report = build_log_report(
        summary,
        LogIdentity(Path("flight.bin"), "ArduCopter", (4, 5, 0), "test-analysis"),
        detail="summary",
    )

    status = report.data["status"]
    assert status["problem_count"] == 2
    assert "2 potential issue" in status["text"]
    assert status["color"] != "darkgreen"


@pytest.mark.parametrize(("detail", "count"), [("summary", 20), ("full", 21)])
def test_report_limits_preserve_full_analysis_for_detail_requests(detail: str, count: int) -> None:
    summary = log_summary(21, "suggestion")
    summary.analysis_results[0].outcomes[0].severity = "informational"
    summary.analysis_results[0].outcomes[1].severity = "warning"
    summary.analysis_results[0].outcomes[-1].severity = "critical"
    result = build_log_report(
        summary,
        LogIdentity(Path("flight.bin"), "ArduCopter", (4, 5, 0), "test-analysis"),
        detail=detail,
    )
    entry = result.data["analysis"][0]
    assert entry["key"] == "test"
    assert len(entry["outcomes"]) == count
    assert entry["outcomes"][0]["parameter"] == "TEST"
    assert entry["outcomes"][-1]["severity"] == "critical"
    assert entry["outcomes"][1]["severity"] == "warning"
    assert [outcome.suggested_value for outcome in summary.analysis_results[0].outcomes] == list(range(21))
    assert sum(change["parameter"] == "TEST" for change in result.data["suggested_parameter_changes"]) == 21
    assert result.data["status"]["severity_counts"] == {"informational": 1, "warning": 1, "critical": 1}
    assert result.data["truncated"] is (count < 21)
    assert ("hardware" in result.data) is (detail == "full")
    assert json.loads(result.text) == result.data
    assert len(summary.analysis_results[0].outcomes) == 21


def test_log_report_merges_availability_suggestions_for_each_parameter() -> None:
    """
    Export one correction per availability parameter.

    GIVEN multiple subsystems recommending logging changes for the same parameters
    WHEN the MCP report exports the recommendations
    THEN one correction per parameter preserves all required bits and reports both reasons.
    """
    summary = log_summary(0, "")
    summary.related_parameter_values.update(LOG_BITMASK=8.0, INS_LOG_BAT_MASK=0.0)
    summary.availability_results[:] = [
        LogAvailabilityResult(
            available=False,
            state=LogAvailabilityState.WARNING,
            reason="",
            issues=[AvailabilityIssue(reason, "logging.param", parameter, value)],
            name=name,
        )
        for name, reason, parameter, value in (
            ("RATE", "Enable RATE", "LOG_BITMASK", 10.0),
            ("PID", "Enable PID", "LOG_BITMASK", 4104.0),
            ("FFT", "Enable FFT batch logging", "INS_LOG_BAT_MASK", 1.0),
            ("Auto notch", "Enable notch batch logging", "INS_LOG_BAT_MASK", 1.0),
        )
    ]

    result = build_log_report(
        summary,
        LogIdentity(Path("flight.bin"), "ArduCopter", (4, 5, 0), "test-analysis"),
        detail="summary",
    )

    changes = result.data["suggested_parameter_changes"]
    assert [(change["parameter"], change["suggested_value"]) for change in changes] == [
        ("LOG_BITMASK", 4106.0),
        ("INS_LOG_BAT_MASK", 1.0),
    ]
    assert all(reason in changes[0]["reason"] for reason in ("Enable RATE", "Enable PID"))
    assert all(reason in changes[1]["reason"] for reason in ("Enable FFT batch logging", "Enable notch batch logging"))


def test_log_report_includes_availability_parameter_suggestions() -> None:
    """Expose the logging fix alongside suggestions from detailed analysis."""
    summary = log_summary(0, "")
    issue = AvailabilityIssue("Enable raw IMU batch logging", "logging.param", "INS_LOG_BAT_MASK", 1.0)
    summary.availability_results[:] = [
        LogAvailabilityResult(
            available=False, state=LogAvailabilityState.WARNING, reason=issue.message, issues=[issue], name="FFT"
        )
    ]
    summary.related_parameter_values["INS_LOG_BAT_MASK"] = 0.0

    result = build_log_report(
        summary,
        LogIdentity(Path("flight.bin"), "ArduCopter", (4, 5, 0), "test-analysis"),
        detail="summary",
    )

    assert result.data["suggested_parameter_changes"] == [
        {
            "parameter": "INS_LOG_BAT_MASK",
            "suggested_value": 1.0,
            "current_log_value": 0.0,
            "related_step": "logging.param",
            "reason": "Enable raw IMU batch logging",
        }
    ]


@pytest.mark.parametrize("separate_subsystem", [False, True])
@pytest.mark.parametrize("large_severity", ["informational", "critical"])
@pytest.mark.parametrize("retained_severity", ["warning", "critical"])
def test_oversized_report_keeps_readable_findings_after_large_messages(
    *,
    separate_subsystem: bool,
    large_severity: Literal["informational", "critical"],
    retained_severity: Literal["warning", "critical"],
) -> None:
    """
    Preserve smaller findings when a single finding exceeds the report budget.

    GIVEN an oversized result followed by a shorter failsafe finding
    WHEN AMC reduces the report to fit the wire budget
    THEN the shorter finding remains readable and the report retains the subsystem keys.
    """
    summary = log_summary(0, "")
    summary.analysis_results[0].outcomes.append(LogAnalysis("x" * 500_000, severity=large_severity))
    if separate_subsystem:
        summary.analysis_results.append(
            LogAnalysisResult(available=True, outcomes=[], name="Failsafes", reason="", subsystem_key="err")
        )
    summary.analysis_results[-1].outcomes.append(LogAnalysis("Radio failsafe", severity=retained_severity))

    result = build_log_report(
        summary,
        LogIdentity(Path("flight.bin"), "ArduCopter", (4, 5, 0), "test-analysis"),
        detail="full",
    )

    assert result.data["truncated"]
    assert result.data["analysis_keys"] == [entry.subsystem_key for entry in summary.analysis_results]
    assert any(o["message"] == "Radio failsafe" for entry in result.data["analysis"] for o in entry["outcomes"])
    assert len(result.text) <= 500_000


@pytest.mark.parametrize("description_size", [500_000, 490_000])
def test_oversized_subsystem_description_keeps_findings_from_other_subsystems(description_size: int) -> None:
    """
    Preserve findings when subsystem metadata exceeds the report budget.

    GIVEN an oversized subsystem description and a critical finding in another subsystem
    WHEN AMC reduces the report to fit the wire budget
    THEN the critical finding remains readable.
    """
    summary = log_summary(0, "")
    summary.analysis_results[0].reason = "x" * description_size
    summary.analysis_results.append(
        LogAnalysisResult(
            available=True,
            outcomes=[LogAnalysis("Radio failsafe", severity="critical")],
            name="Failsafes",
            reason="y" * 15_000,
            subsystem_key="err",
        )
    )

    result = build_log_report(
        summary,
        LogIdentity(Path("flight.bin"), "ArduCopter", (4, 5, 0), "test-analysis"),
        detail="full",
    )

    assert result.data["truncated"]
    assert result.data["analysis_keys"] == ["test", "err"]
    assert [entry["key"] for entry in result.data["analysis"]] == ["err"]
    assert result.data["analysis"][0]["outcomes"][0]["message"] == "Radio failsafe"


def test_cancelled_report_stops_before_reencoding_oversized_results() -> None:
    """
    Stop reducing a large report when its request expires.

    GIVEN an oversized report and an expired request
    WHEN the report needs another encoding pass
    THEN cancellation prevents returning a truncated result.
    """
    summary = log_summary(1, "x" * 500_000)
    identity = LogIdentity(Path("flight.bin"), "ArduCopter", (4, 5, 0), "test-analysis")
    with cancellable_stages(Mock(side_effect=TimeoutError)), pytest.raises(TimeoutError):
        build_log_report(summary, identity, detail="full")


@pytest.mark.parametrize(("count", "message_size"), [(110, 2500), (1, 500_000)])
def test_oversized_log_report_retains_identity_and_fits_the_wire_budget(count: int, message_size: int) -> None:
    summary = log_summary(count, "x" * message_size)
    summary.analysis_results[0].outcomes[-1].severity = "critical"
    result = build_log_report(
        summary,
        LogIdentity(Path("flight.bin"), "ArduCopter", (4, 5, 0), "test-analysis"),
        detail="full",
    )
    assert result.data["truncated"]
    assert result.data["analysis_keys"] == ["test"]
    assert result.data["analysis_id"] == "test-analysis"
    assert result.data["log"]["path"] == "flight.bin"
    assert result.data["log"]["firmware_version"] == "4.5.0"
    assert result.data["status"]["severity_counts"]["critical"] == 1
    assert "hardware" not in result.data
    assert "related_parameter_values" not in result.data
    if count > 1:
        assert len(result.data["analysis"][0]["outcomes"]) == 5
        assert result.data["analysis"][0]["outcomes"][-1]["severity"] == "critical"
        assert len(result.data["suggested_parameter_changes"]) == 100
    else:
        assert not result.data["analysis"]
        assert not result.data["suggested_parameter_changes"]
    assert len(result.text.encode()) <= 500_000
    assert json.loads(result.text) == result.data
    assert len(summary.analysis_results[0].outcomes) == count


def test_replaced_log_invalidates_details_even_with_matching_metadata(tmp_path: Path) -> None:
    log = tmp_path / "flight.bin"
    log.touch()
    window = WindowContext(lambda: str(tmp_path), Mock())
    stat = log.stat()
    window.log_cache.update(analysis_id="test-analysis", path=log, summary=log_summary(1, "old"), stat=stat)
    replacement = tmp_path / "new.bin"
    replacement.touch()
    os.utime(replacement, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    replacement.replace(log)
    operations = AmcMcpOperations(OperationContext(window, lambda work: work(), Mock(), Mock()))
    with pytest.raises(McpRequestError) as failed:
        operations.amc_get_log_analysis_details("test", analysis_id="test-analysis")
    assert failed.value.code == McpErrorCode.LOG_ANALYSIS_FAILED


def test_reanalysis_of_same_path_rejects_an_older_continuation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """
    Keep a paginated report tied to the analysis that produced it.

    GIVEN: A client has a continuation for a large analysis
    WHEN: A second client analyzes newer log data at the same path
    THEN: The old continuation is rejected and the current report can be paged
    """
    log = tmp_path / "flight.bin"
    log.touch()
    extract = Mock(return_value=Mock(vehicle_type="ArduCopter", firmware_version=(4, 5, 0)))
    analyze = Mock(side_effect=[log_summary(190, "x" * 3000), log_summary(190, "y" * 3000)])
    monkeypatch.setattr(backend_log_analysis, "extract_log", extract)
    monkeypatch.setattr(backend_log_analysis, "analyze_log_data", analyze)
    window = WindowContext(lambda: str(tmp_path), lambda: LogAnalysisInputs("", "", {}, {}, None))
    operations = AmcMcpOperations(OperationContext(window, lambda work: work(), Mock(), Mock()))

    original = operations.amc_analyze_bin_log(log.name)
    original_id = original.data["analysis_id"]
    page = operations.amc_get_log_analysis_details("test", analysis_id=original_id)
    offset = page.data["next_offset"]
    assert isinstance(offset, int)
    assert offset > 0

    log.write_bytes(b"new flight log")
    updated = operations.amc_analyze_bin_log(log.name)
    updated_id = updated.data["analysis_id"]

    assert updated.data["log"]["path"] == original.data["log"]["path"]
    assert updated_id != original_id
    with pytest.raises(McpRequestError) as failed:
        operations.amc_get_log_analysis_details("test", offset=offset, analysis_id=original_id)
    assert failed.value.code == McpErrorCode.LOG_ANALYSIS_FAILED
    current_page = operations.amc_get_log_analysis_details("test", analysis_id=updated_id)
    assert current_page.data["analysis_id"] == updated_id
    assert current_page.data["analysis"]["outcomes"][0]["message"] == "y" * 3000


def test_detail_pages_fit_byte_budget_and_recover_all_outcomes(tmp_path: Path) -> None:
    log = tmp_path / "flight.bin"
    log.touch()
    window = WindowContext(lambda: str(tmp_path), Mock())
    summary = log_summary(2000, "ä" * 200)
    window.log_cache.update(analysis_id="test-analysis", path=log, stat=log.stat(), summary=summary)
    operations = AmcMcpOperations(OperationContext(window, lambda work: work(), Mock(), Mock()))
    page = operations.amc_get_log_analysis_details("test", analysis_id="test-analysis")
    values: list[int] = []
    while True:
        assert len(page.text.encode()) <= 500_000
        assert page.data["log"]["path"] == str(log)
        assert page.data["analysis_id"] == "test-analysis"
        values.extend(item["suggested_value"] for item in page.data["analysis"]["outcomes"])
        offset = page.data["next_offset"]
        if offset is None:
            break
        assert offset == len(values)
        assert 0 < offset < 2000
        page = operations.amc_get_log_analysis_details("test", analysis_id="test-analysis", offset=offset)
    assert values == list(range(2000))
    assert len(summary.analysis_results[0].outcomes) == 2000
    for invalid in (-1, 2001):
        with pytest.raises(McpRequestError) as failed:
            operations.amc_get_log_analysis_details("test", analysis_id="test-analysis", offset=invalid)
        assert failed.value.code == McpErrorCode.INVALID_VALUE


@pytest.mark.parametrize("section", ["outcome", "reason"])
def test_detail_page_rejects_an_indivisible_field_larger_than_the_budget(tmp_path: Path, section: str) -> None:
    log = tmp_path / "flight.bin"
    log.touch()
    window = WindowContext(lambda: str(tmp_path), Mock())
    summary = log_summary(int(section == "outcome"), "x" * 500_000)
    if section == "reason":
        summary.analysis_results[0].reason = "x" * 500_000
    window.log_cache.update(analysis_id="test-analysis", path=log, stat=log.stat(), summary=summary)
    operations = AmcMcpOperations(OperationContext(window, lambda work: work(), Mock(), Mock()))
    with pytest.raises(McpRequestError) as failed:
        operations.amc_get_log_analysis_details("test", analysis_id="test-analysis")
    assert failed.value.code == McpErrorCode.LOG_ANALYSIS_FAILED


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


@pytest.mark.parametrize(
    ("tool_name", "opt_in", "expected_code"),
    [
        ("amc_analyze_bin_log", None, McpErrorCode.FILE_NOT_FOUND),
        ("amc_analyze_bin_log", False, McpErrorCode.FILE_NOT_FOUND),
        ("amc_analyze_bin_log", True, McpErrorCode.USER_DECLINED),
        ("amc_analyze_bin_log", True, McpErrorCode.FILE_NOT_FOUND),
        ("amc_get_log_analysis_details", True, McpErrorCode.FILE_NOT_FOUND),
    ],
    ids=["unset", "disabled", "declined", "accepted", "details"],
)
def test_log_tools_prompt_only_for_opted_in_analysis(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tool_name: str,
    opt_in: bool | None,
    expected_code: McpErrorCode,
) -> None:
    """
    Use the log-analysis setting when dispatching a tool.

    GIVEN: A report window with no analysis yet and a request for a missing log or cached details
    WHEN: The request arrives with or without the analysis confirmation enabled
    THEN: Only an opted-in analysis prompts, and a decline stops it before checking the file
    """
    monkeypatch.setattr(ProgramSettings, "get_setting", {"mcp_confirmations/log_analysis": opt_in}.get)
    ask = Mock(return_value=expected_code != McpErrorCode.USER_DECLINED)
    monkeypatch.setattr(frontend_tkinter_mcp_bridge, "ask_yesno_popup", ask)
    root = Mock()
    bridge = TkMcpBridge()
    window = WindowContext(lambda: str(tmp_path), Mock())
    tool = next(entry for entry in TOOLS if entry.name == tool_name)
    analysis = tool_name == "amc_analyze_bin_log"
    arguments = {"path": "missing.bin"} if analysis else {"analysis_key": "test", "analysis_id": "test"}

    async def dispatch() -> WireResult:
        pending = asyncio.create_task(bridge.call(tool, arguments, Mock()))
        await asyncio.sleep(0)
        root.after.call_args.args[1]()
        return await asyncio.wait_for(pending, timeout=2)

    with bridge.bind(root, window, {ToolKind.LOG_ANALYSIS: lambda: nullcontext(enter_result=True)}):
        result = asyncio.run(dispatch())

    assert result.data["code"] == expected_code
    assert ask.call_count == int(analysis and opt_in is True)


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

    monkeypatch.setattr(frontend_tkinter_file_browser_tasks, "Future", TrackedFuture)
    with pytest.raises(RuntimeError, match="background operation failed") as failed:
        frontend_tkinter_file_browser_tasks.run_tk_worker(tk_root, fail)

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


def _publish_mavftp_download(local: str) -> None:
    """Model MAVFTP publishing a new file at the requested path."""
    path = Path(local)
    staged = path.with_suffix(".part")
    staged.write_bytes(b"flight data")
    staged.replace(path)


def test_staged_download_keeps_a_competing_file_without_a_controller(tmp_path: Path) -> None:
    """
    Preserve files created while a download is in progress.

    GIVEN a staged file in a new download directory
    WHEN a competing writer creates the destination before publication
    THEN the filesystem backend discards only its own temporary file.
    """
    destination = tmp_path / "logs" / "flight.bin"

    with backend_mcp_files.staged_download(destination.parent) as staged:
        staged.write_bytes(b"download")
        destination.write_bytes(b"competing writer")
        with pytest.raises(FileExistsError):
            backend_mcp_files.publish_download(staged, destination, existing=None, check_request=Mock())

    assert list(destination.parent.iterdir()) == [destination]
    assert destination.read_bytes() == b"competing writer"


@pytest.mark.parametrize("scenario", ["success", "failed", "timeout"])
def test_last_log_download_keeps_only_completed_files(tmp_path: Path, scenario: str) -> None:
    """
    Clean up incomplete last-log transfers.

    GIVEN an empty project directory
    WHEN MAVFTP publishes a log and the download succeeds, fails, or exceeds its deadline
    THEN only a successful transfer leaves a new binary log in the project.
    """
    check = Mock()

    def download(local: str, _progress: object) -> LastLogDownloadResult:
        _publish_mavftp_download(local)
        if scenario == "timeout":
            check.side_effect = McpRequestError(McpErrorCode.TIMEOUT, "expired")
        return LastLogDownloadResult.FAILED if scenario == "failed" else LastLogDownloadResult.SUCCESS

    editor = Mock()
    editor.download_last_flight_log.side_effect = download
    window = WindowContext(lambda: str(tmp_path), Mock(), editor)
    operations = AmcMcpOperations(OperationContext(window, lambda work: work(), check, Mock()))

    if scenario == "success":
        path = Path(operations.amc_ftp_download_last_log().data["local_path"])
        assert path.match("flight-*.bin")
        assert path.read_bytes() == b"flight data"
        assert list((tmp_path / "logs").iterdir()) == [path]
    else:
        with pytest.raises(McpRequestError) as failed:
            operations.amc_ftp_download_last_log()
        assert failed.value.code == (McpErrorCode.TIMEOUT if scenario == "timeout" else McpErrorCode.REMOTE_ERROR)
        assert not list((tmp_path / "logs").iterdir())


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
        _publish_mavftp_download(local)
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
        monkeypatch.setattr(backend_mcp_files, "copyfileobj", interrupt)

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
    prompt = confirm.call_args.args[0]
    assert "/APM/flight.bin" in prompt
    assert str(destination) in prompt
    assert result.is_error is (change != "unchanged")
    expected = {"unchanged": b"flight data", "edited": b"another program edited this file", "replaced": b"new"}
    assert destination.read_bytes() == expected[change]
    assert list(tmp_path.iterdir()) == [destination]


@pytest.mark.parametrize("kind", ["open", "cached", "alias"])
def test_approved_mcp_download_cannot_replace_a_loaded_configuration_step(tmp_path: Path, kind: str) -> None:
    """
    Protect the step being edited from MCP downloads.

    GIVEN an open configuration step and a request that allows overwrites
    WHEN a download targets the step
    THEN AMC refuses the transfer and preserves the step.
    """
    target = tmp_path / "01_setup.param"
    target.write_text("TEST,1\n", encoding="utf-8")
    controller = Mock()
    controller.verify_remote_file.return_value = True

    def download(_remote: str, local: str, _progress: object) -> bool:
        Path(local).write_text("TEST,2\n", encoding="utf-8")
        return True

    controller.download_remote_file.side_effect = download
    filesystem = Mock(vehicle_dir=str(tmp_path), file_parameters={target.name: {}})
    editor = ParameterEditor(target.name if kind == "open" else "02_next.param", controller, filesystem)
    if kind == "alias":
        alias = tmp_path / "alias.bin"
        alias.hardlink_to(target)
        target = alias
    confirm = Mock(return_value=True)
    window = WindowContext(editor.get_vehicle_directory, Mock(), editor)
    operations = AmcMcpOperations(OperationContext(window, lambda work: work(), Mock(), confirm))

    with pytest.raises(McpRequestError) as failed:
        operations.amc_ftp_download([f"/APM/{target.name}"], local_dir=".", overwrite=True)

    assert failed.value.code == McpErrorCode.PATH_NOT_ALLOWED
    confirm.assert_not_called()
    controller.download_remote_file.assert_not_called()
    assert target.read_text(encoding="utf-8") == "TEST,1\n"


@pytest.mark.parametrize("second", ["flight.bin", "alias.bin"])
def test_duplicate_download_destinations_fail_before_overwrite_prompt(tmp_path: Path, second: str) -> None:
    (tmp_path / "flight.bin").touch()
    if second != "flight.bin":
        (tmp_path / second).hardlink_to(tmp_path / "flight.bin")
    window = WindowContext(lambda: str(tmp_path), Mock(), Mock(**{"loaded_step_paths.return_value": ()}))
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

    editor = Mock(**{"loaded_step_paths.return_value": ()})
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
    monkeypatch.setattr(backend_mcp_files, "copyfileobj", expire)
    window = WindowContext(lambda: str(tmp_path), Mock(), Mock(**{"loaded_step_paths.return_value": ()}))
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
    WHEN: Another writer replaces the destination after the copy and the request expires
    THEN: Cleanup leaves the destination alone
    """
    check = Mock()
    destination = tmp_path / "logs" / "a.bin"

    def replace_and_expire() -> None:
        replacement = tmp_path / "replacement"
        replacement.write_bytes(b"competing writer")
        replacement.replace(destination)
        raise McpRequestError(McpErrorCode.TIMEOUT, "expired")

    def expire(_source: BinaryIO, output: BinaryIO) -> None:
        output.write(b"contents")
        check.side_effect = replace_and_expire

    monkeypatch.setattr(os, "link", Mock(side_effect=OSError(errno.ENOTSUP, "no hard links")))
    monkeypatch.setattr(backend_mcp_files, "copyfileobj", expire)
    window = WindowContext(lambda: str(tmp_path), Mock(), Mock(**{"loaded_step_paths.return_value": ()}))
    operations = AmcMcpOperations(OperationContext(window, lambda work: work(), check, Mock()))

    with pytest.raises(McpRequestError) as failed:
        operations.amc_ftp_download(["/a.bin"], verify_crc=False)

    assert failed.value.code == McpErrorCode.TIMEOUT
    assert list(destination.parent.iterdir()) == [destination]
    assert destination.read_bytes() == b"competing writer"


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
        _publish_mavftp_download(local)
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
