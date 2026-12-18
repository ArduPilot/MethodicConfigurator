#!/usr/bin/env python3
"""
Test the opt-in MCP server and its file-transfer and log-analysis tools.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

import asyncio
import errno
import inspect
import json
import logging
import os
from argparse import ArgumentParser, Namespace
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import nullcontext
from pathlib import Path
from queue import Queue
from shutil import copyfile
from typing import TYPE_CHECKING, BinaryIO
from unittest.mock import Mock, create_autospec

import httpx2
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp_types import TextContent
from starlette.responses import Response

from ardupilot_methodic_configurator import (
    __main__,
    annotate_params,
    data_model_mcp_operations,
    frontend_tkinter_file_browser,
    frontend_tkinter_log_analysis,
)
from ardupilot_methodic_configurator.backend_filesystem_program_settings import ProgramSettings
from ardupilot_methodic_configurator.backend_mcp_server import AmcMcpServer, LocalAuthorization
from ardupilot_methodic_configurator.backend_mcp_session import SessionToken, read_token, token_path
from ardupilot_methodic_configurator.backend_mcp_stdio_proxy import create_argument_parser as proxy_parser
from ardupilot_methodic_configurator.data_model_local_path_policy import LocalPathPolicy
from ardupilot_methodic_configurator.data_model_mcp_dto import McpErrorCode, McpRequestError, WireResult
from ardupilot_methodic_configurator.data_model_mcp_log_report import build_log_report
from ardupilot_methodic_configurator.data_model_mcp_operations import AmcMcpOperations, OperationContext, WindowContext
from ardupilot_methodic_configurator.data_model_mcp_tool_policy import TOOLS, ToolKind
from ardupilot_methodic_configurator.data_model_parameter_editor import LogAnalysisInputs, ParameterEditor
from ardupilot_methodic_configurator.frontend_tkinter_mcp_bridge import (
    TkMcpBridge,
    editor_context,
    mcp_session,
    report_context,
)
from ardupilot_methodic_configurator.log_analysis.backend_log_analysis import analyze_log_file
from ardupilot_methodic_configurator.log_analysis.data_model_log_analysis import LogSummary
from ardupilot_methodic_configurator.log_analysis.data_model_log_analysis_result import LogAnalysis, LogAnalysisResult

if TYPE_CHECKING:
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


def test_public_tool_names_are_unique_and_cover_the_operations() -> None:
    assert len({tool.name for tool in TOOLS}) == len(TOOLS)
    operations = {
        method for name, method in inspect.getmembers(AmcMcpOperations, inspect.isfunction) if name.startswith("amc_")
    }
    assert {tool.method for tool in TOOLS} == operations


def test_server_is_opt_in(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO), mcp_session(Namespace(mcp_server=False), ToolKind.FILE_TRANSFER) as bridge:
        assert bridge is None
    assert "MCP server URL" not in caplog.text


async def check_log_report(session: ClientSession, log: Path) -> None:
    reply = await session.call_tool("amc_analyze_bin_log", {"path": log.name})
    report = reply.structured_content
    assert isinstance(reply.content[0], TextContent)
    assert json.loads(reply.content[0].text) == report
    assert report is not None
    assert report["ok"], report
    assert report["log"]["total_messages"] > 0
    details = await session.call_tool("amc_get_log_analysis_details", {"analysis_key": report["analysis"][0]["key"]})
    assert details.structured_content is not None
    assert details.structured_content["ok"]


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
            files = await session.call_tool("amc_ftp_list", {"remote_dir": "/"})
            assert files.structured_content == {"ok": True, "entries": [], "truncated": False}
        if ToolKind.LOG_ANALYSIS in kinds:
            expected.update({"amc_analyze_bin_log", "amc_get_log_analysis_details"})
            await check_log_report(session, log)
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
    editor.get_remote_files.return_value = []
    editor.get_log_analysis_context_inputs.return_value = LogAnalysisInputs("", "", {}, {}, None)
    return editor_context(editor)


@pytest.mark.parametrize("kinds", [(ToolKind.FILE_TRANSFER,), (ToolKind.LOG_ANALYSIS,), tuple(ToolKind)])
def test_authenticated_client_can_use_the_tools_offered_by_its_window(
    kinds: tuple[ToolKind, ...], tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = tmp_path / "flight.bin"
    copyfile(Path(__file__).parent / "fixtures" / "backend_log_80k.bin", log)
    callbacks: Queue[Callable[[], None]] = Queue()
    root = Mock()
    root.after.side_effect = lambda _delay, callback: callbacks.put(callback)
    bridge = TkMcpBridge()
    monkeypatch.setattr(ProgramSettings, "_user_config_dir", lambda: str(tmp_path))
    monkeypatch.setattr(ProgramSettings, "mcp_allowed_log_dirs", list)
    monkeypatch.setattr(bridge, "_run_worker", lambda _root, work: work())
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

        with bridge.bind(root, window_for_tools(kinds, log)), ThreadPoolExecutor(max_workers=1) as pool:
            result = pool.submit(run_client, server.url, token, kinds, log)
            while not wait([result], timeout=0.01).done:
                callbacks.get(timeout=2)()
            result.result()
    finally:
        server.stop()
    assert not credential.exists()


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


@pytest.mark.parametrize("value", [r"\\host\share\flight.bin", "//host/share/flight.bin", r"\\?\UNC\host\share\flight.bin"])
def test_network_paths_are_rejected_before_filesystem_access(
    value: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    resolve = Mock(side_effect=AssertionError("A network path reached filesystem resolution"))
    monkeypatch.setattr(Path, "resolve", resolve)
    with pytest.raises(McpRequestError) as failed:
        LocalPathPolicy().resolve(value, str(tmp_path))
    assert failed.value.code == McpErrorCode.PATH_NOT_ALLOWED
    resolve.assert_not_called()


@pytest.mark.parametrize("cancel_at", ["progress", "extraction", "metadata"])
def test_cancelled_log_analysis_stops_before_next_stage(
    cancel_at: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = tmp_path / "flight.bin"
    log.touch()
    monkeypatch.chdir(tmp_path)
    editor = create_autospec(ParameterEditor, instance=True)
    editor.get_vehicle_directory.return_value = str(tmp_path)
    editor.get_log_analysis_context_inputs.return_value = LogAnalysisInputs("ArduPlane", "4.5.0", {}, {}, None)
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

    def download_metadata(_url: str, _file_path: str) -> bool:
        assert cancel_at == "metadata", "Metadata download started after cancellation"
        assert check.side_effect is None, "A fallback download started after cancellation"
        check.side_effect = expired
        return False

    analyze = Mock(side_effect=AssertionError("Analysis started after cancellation"))
    monkeypatch.setattr(data_model_mcp_operations, "extract_log", extract)
    monkeypatch.setattr(annotate_params, "download_parameter_metadata", download_metadata)
    monkeypatch.setattr(data_model_mcp_operations, "analyze_log_data", analyze)
    window = WindowContext(editor.get_vehicle_directory, editor.get_log_analysis_context_inputs, editor)
    services = AmcMcpOperations(OperationContext(window, lambda work: work(), check, Mock(), progress=Mock()))
    with pytest.raises(McpRequestError) as failed:
        services.amc_analyze_bin_log(log.name, allow_vehicle_mismatch=True)
    assert failed.value is expired
    assert not window.log_cache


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


@pytest.mark.parametrize(("detail", "count"), [("summary", 20), ("full", 21)])
def test_report_limits_preserve_full_analysis_for_detail_requests(detail: str, count: int) -> None:
    summary = log_summary(21, "suggestion")
    result = build_log_report(
        summary,
        path=Path("flight.bin"),
        vehicle_type="ArduCopter",
        firmware_version=(4, 5, 0),
        detail=detail,
        check_request=Mock(),
    )
    entry = result.data["analysis"][0]
    assert entry["key"] == "test"
    assert len(entry["outcomes"]) == count
    assert entry["outcomes"][0]["parameter"] == "TEST"
    assert len(result.data["suggested_parameter_changes"]) == 21
    assert result.data["truncated"] is (count < 21)
    assert ("hardware" in result.data) is (detail == "full")
    assert json.loads(result.text) == result.data
    assert len(summary.analysis_results[0].outcomes) == 21


@pytest.mark.parametrize(("count", "message_size"), [(110, 2500), (1, 500_000)])
def test_oversized_log_report_retains_identity_and_fits_the_wire_budget(count: int, message_size: int) -> None:
    summary = log_summary(count, "x" * message_size)
    result = build_log_report(
        summary,
        path=Path("flight.bin"),
        vehicle_type="ArduCopter",
        firmware_version=(4, 5, 0),
        detail="full",
        check_request=Mock(),
    )
    assert result.data["truncated"]
    assert result.data["log"]["path"] == "flight.bin"
    assert result.data["log"]["firmware_version"] == "4.5.0"
    assert "hardware" not in result.data
    assert "related_parameter_values" not in result.data
    if count > 1:
        assert len(result.data["analysis"][0]["outcomes"]) == 5
        assert len(result.data["suggested_parameter_changes"]) == 100
    else:
        assert not result.data["analysis"]
        assert not result.data["suggested_parameter_changes"]
    assert len(result.text.encode()) <= 500_000
    assert json.loads(result.text) == result.data
    assert len(summary.analysis_results[0].outcomes) == count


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


def test_bridge_reports_busy_without_starting_a_controller_operation() -> None:
    bridge = TkMcpBridge()
    editor = create_autospec(ParameterEditor, instance=True)
    window = WindowContext(editor.get_vehicle_directory, editor.get_log_analysis_context_inputs, editor)
    root = Mock()
    callbacks: Queue[Callable[[], None]] = Queue()
    root.after.side_effect = lambda _delay, callback: callbacks.put(callback)
    tool = next(entry for entry in TOOLS if entry.name == "amc_ftp_list")

    async def call_busy_window() -> None:
        pending = asyncio.create_task(bridge.call(tool, {}, Mock()))
        await asyncio.sleep(0)
        callbacks.get_nowait()()
        with pytest.raises(McpRequestError) as failed:
            await asyncio.wait_for(pending, 2)
        assert failed.value.code == McpErrorCode.BUSY

    with bridge.bind(root, window, {ToolKind.FILE_TRANSFER: lambda: nullcontext(enter_result=False)}):
        asyncio.run(call_busy_window())
    editor.get_remote_files.assert_not_called()
    assert not bridge.active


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
