#!/usr/bin/env python3
"""
Exercise the MCP editor contract with real domain objects and SDK transports.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""
# pylint: disable=too-many-lines

import asyncio
import errno
import json
import subprocess
import sys
import time
import tkinter as tk
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from functools import partial
from pathlib import Path
from threading import Event
from tkinter import ttk
from types import MethodType
from unittest.mock import MagicMock
from uuid import uuid4

import httpx2
import pytest
from jsonschema import Draft202012Validator
from mcp import Client
from mcp.client.stdio import StdioServerParameters
from referencing import Registry, Resource

from ardupilot_methodic_configurator import _, data_model_mcp_operations
from ardupilot_methodic_configurator.backend_bin_log import extract_log
from ardupilot_methodic_configurator.backend_filesystem import LocalFilesystem
from ardupilot_methodic_configurator.backend_filesystem_program_settings import ProgramSettings
from ardupilot_methodic_configurator.backend_flightcontroller import FlightController
from ardupilot_methodic_configurator.backend_flightcontroller_files import FlightControllerLogFile
from ardupilot_methodic_configurator.backend_mcp_server import AmcMcpServer, read_token
from ardupilot_methodic_configurator.data_model_ardupilot_parameter import ArduPilotParameter
from ardupilot_methodic_configurator.data_model_local_path_policy import allowed_local_path
from ardupilot_methodic_configurator.data_model_mcp_dto import McpRequestError
from ardupilot_methodic_configurator.data_model_mcp_operations import AmcMcpOperations
from ardupilot_methodic_configurator.data_model_mcp_services import ComponentChange, ValueChange
from ardupilot_methodic_configurator.data_model_par_dict import Par, ParDict
from ardupilot_methodic_configurator.data_model_parameter_editor import ConnectionChange, ParameterEditor, PreviousSerialPort
from ardupilot_methodic_configurator.frontend_tkinter_mcp_bridge import Request, TkMcpBridge
from ardupilot_methodic_configurator.frontend_tkinter_navigation_lock import NavigationLock
from ardupilot_methodic_configurator.frontend_tkinter_parameter_editor import ParameterEditorWindow
from ardupilot_methodic_configurator.frontend_tkinter_step_navigation import StepNavigation
from ardupilot_methodic_configurator.log_analysis.backend_log_analysis import analyze_log_data
from ardupilot_methodic_configurator.log_analysis.data_model_log_report_json import build_log_analysis_report

STEP = "07_telemetry.param"

# pylint: disable=redefined-outer-name


@pytest.fixture
def project_files(tmp_path: Path) -> LocalFilesystem:
    package = Path(__file__).resolve().parents[1] / "ardupilot_methodic_configurator"
    template = package / "vehicle_templates" / "ArduCopter" / "empty_4.6.x"
    (tmp_path / STEP).write_bytes((template / STEP).read_bytes())
    fs = LocalFilesystem(
        vehicle_dir=str(tmp_path),
        vehicle_type=template.parent.name,
        fw_version="4.6.3",
        allow_editing_template_files=False,
        save_component_to_system_templates=False,
        load_project=False,
    )
    fs.configuration_steps = json.loads((package / "configuration_steps_ArduCopter.json").read_text())["steps"]
    fs.file_parameters = {STEP: ParDict.from_file(str(tmp_path / STEP))}
    fs.vehicle_components_fs.data = json.loads((template.parent / "Holybro_X500" / "vehicle_components.json").read_text())
    fs.doc_dict = {
        "EXAMPLE": {
            "min": 0,
            "max": 5,
            "humanName": "Example setting",
            "documentation": ["Example documentation."],
            "values": {"1": "One", "2": "Two"},
        }
    }
    return fs


@pytest.fixture
def services(project_files: LocalFilesystem) -> AmcMcpOperations:
    fc = MagicMock()
    fc.fc_parameters = {"EXAMPLE": 1.0}
    ed = ParameterEditor(STEP, fc, project_files)
    ed.current_step_parameters = {
        "EXAMPLE": ArduPilotParameter("EXAMPLE", Par(1), project_files.doc_dict["EXAMPLE"], fc_value=1)
    }
    api = AmcMcpOperations(ed, MagicMock(), "normal")
    api.run_worker = lambda work, **_kwargs: work()
    api.allowed_dirs = []
    api.log_cache = {}
    return api


def test_auditor_can_page_undocumented_diffs_without_navigating(
    services: AmcMcpOperations, project_files: LocalFilesystem
) -> None:
    saved = "08_example.param"
    project_files.configuration_steps[saved] = {"derived_parameters": {"EXAMPLE": {}}}
    project_files.file_parameters[saved] = ParDict({"EXAMPLE": Par(8, "@manual_override"), "UNKNOWN": Par(3)})
    services.amc_set_parameter_values(STEP, [ValueChange(name="EXAMPLE", value=2, change_reason="Bench test")])

    first = services.amc_get_step_diffs(7, 8, limit=1)
    assert first["next_offset"] == 1
    assert first["parameters"] == [
        {
            "step": STEP,
            "name": "EXAMPLE",
            "value": 2,
            "reason": "Bench test",
            "source": "editor",
            "fc_value": 1,
            "differs_from_fc": True,
            "is_calibration": False,
        }
    ]
    second = services.amc_get_step_diffs(offset=first["next_offset"])
    assert second["next_offset"] is None
    assert second["parameters"] == services.amc_get_step_diffs(missing_reason_only=True)["parameters"]
    assert second["parameters"][0]["source"] == "manual_override"
    assert second["parameters"][0]["reason"] is None
    assert not services.amc_get_step_diffs(to_step=7, missing_reason_only=True)["parameters"]

    step = services.amc_get_steps(8, 8)["steps"][0]
    page = services.amc_get_steps(8, 8, limit=1)
    assert page["next_offset"] == 1
    assert services.amc_get_steps(8, 8, offset=1)["steps"][0]["parameters"] == step["parameters"][1:]
    assert step["step"] == saved
    assert step["parameters"][1]["differs_from_fc"] is None
    assert {"MISSING_CHANGE_REASON", "NEW_VALUE_OUT_OF_RANGE", "NOT_ON_FC"} <= {i["code"] for i in step["issues"]}
    assert services.editor.current_file == STEP
    assert services.editor.current_step_parameters["EXAMPLE"].get_new_value() == 2


def test_auditor_can_check_metadata_and_preview_only_selected_changes(services: AmcMcpOperations) -> None:
    assert services.amc_get_param_info("example")["choices"]["2"] == "Two"
    assert not services.amc_get_step_diffs()["parameters"]
    services.amc_set_parameter_values(STEP, [ValueChange(name="EXAMPLE", value=2)])
    before = services.amc_get_step_parameters()["parameters"]
    preview = services.amc_get_upload_preview()["parameters"]
    assert [(p["name"], p["fc_value"], p["value"]) for p in preview] == [("EXAMPLE", 1, 2)]
    assert services.amc_get_step_parameters()["parameters"] == before
    services.amc_set_upload_flags(STEP, {"EXAMPLE": False})
    assert not services.amc_get_upload_preview()["parameters"]
    assert services.editor.fc_parameters == {"EXAMPLE": 1}
    assert services.amc_get_step_diffs()["parameters"][0]["reason"] is None
    assert services.amc_get_steps()["steps"][0]["issues"] == services.amc_validate_current_step()["issues"]


def test_audit_rejects_bad_ranges_pages_and_absent_baseline(services: AmcMcpOperations) -> None:
    with pytest.raises(McpRequestError, match="ascending"):
        services.amc_get_steps(9, 7)
    with pytest.raises(McpRequestError, match="limit"):
        services.amc_get_step_diffs(limit=201)
    services.editor.fc_parameters.clear()
    with pytest.raises(McpRequestError, match="Download"):
        services.amc_get_step_diffs()


def test_llm_can_explain_step_and_edit_choice_with_reason(services: AmcMcpOperations) -> None:
    step = services.amc_get_current_step()
    assert step["documentation"]["why"]
    assert step["parameters"][0]["documentation"]["description"] == "Example documentation."
    updated = services.amc_set_parameter_values(
        STEP, [ValueChange(name="example", value="two", change_reason="Matches hardware")]
    )
    assert updated["results"][0]["parameter"]["new_value"] == 2
    assert updated["has_unsaved_changes"]
    assert services.editor.current_step_parameters["EXAMPLE"].change_reason == "Matches hardware"


def test_llm_edit_is_rejected_when_user_switched_step(services: AmcMcpOperations) -> None:
    with pytest.raises(McpRequestError) as error:
        services.amc_set_parameter_values("old.param", [ValueChange(name="EXAMPLE", value=3)])
    assert error.value.result["code"] == "STEP_CHANGED"
    assert services.editor.current_step_parameters["EXAMPLE"].get_new_value() == 1


def test_out_of_range_value_requires_explicit_flag_and_user_confirmation(services: AmcMcpOperations) -> None:
    change = ValueChange(name="EXAMPLE", value=7)
    assert services.amc_set_parameter_values(STEP, [change])["results"][0]["code"] == "OUT_OF_RANGE"
    services.confirm.assert_not_called()
    change.allow_out_of_range = True
    services.amc_set_parameter_values(STEP, [change])
    services.confirm.assert_called_once()
    assert services.editor.current_step_parameters["EXAMPLE"].get_new_value() == 7


def test_undocumented_choice_within_numeric_bounds_is_rejected(services: AmcMcpOperations) -> None:
    change = ValueChange(name="EXAMPLE", value=1.5)
    confirm = services.confirm
    assert isinstance(confirm, MagicMock)

    result = services.amc_set_parameter_values(STEP, [change])

    assert result["results"][0]["code"] == "INVALID_VALUE"
    assert services.editor.current_step_parameters["EXAMPLE"].get_new_value() == 1
    confirm.assert_not_called()


def test_rejected_initial_value_leaves_step_unchanged_and_can_be_retried(services: AmcMcpOperations) -> None:
    """GIVEN a known parameter WHEN its initial value is rejected THEN the add can be retried."""
    editor = services.editor
    del editor.current_step_parameters["EXAMPLE"]
    before = editor.get_parameters_as_par_dict()

    failed = services.amc_add_parameters(STEP, ["EXAMPLE"], values={"EXAMPLE": 7})

    assert failed["results"][0]["code"] == "OUT_OF_RANGE"
    assert editor.get_parameters_as_par_dict() == before
    assert not failed["has_unsaved_changes"]
    retry = services.amc_add_parameters(
        STEP, ["EXAMPLE"], values={"EXAMPLE": 2}, change_reasons={"EXAMPLE": "Matches hardware"}
    )
    assert retry["results"][0]["status"] == "updated"
    assert editor.current_step_parameters["EXAMPLE"].get_new_value() == 2
    assert editor.current_step_parameters["EXAMPLE"].change_reason == "Matches hardware"


def test_override_reason_is_saved_with_one_marker(services: AmcMcpOperations, tmp_path: Path) -> None:
    ed = services.editor
    ed.current_step_parameters["EXAMPLE"] = ArduPilotParameter("EXAMPLE", Par(1), forced_par=Par(2, "Forced"))
    change = ValueChange(name="EXAMPLE", value=3, change_reason="Bench measurement")
    assert services.amc_set_parameter_values(STEP, [change])["results"][0]["code"] == "PARAMETER_NOT_EDITABLE"
    services.amc_set_manual_override(STEP, {"EXAMPLE": True})
    services.amc_set_parameter_values(STEP, [change])
    assert ed.handle_write_changes_workflow(annotate_params_into_files=False, ask_user_confirmation=lambda *_: True)
    assert (tmp_path / STEP).read_text().count("@manual_override") == 1
    assert "Bench measurement" in (tmp_path / STEP).read_text()


def test_upload_flags_persist_until_deleted_and_require_a_connection(services: AmcMcpOperations) -> None:
    ed = services.editor
    services.amc_set_upload_flags(STEP, {"EXAMPLE": False})
    assert not services.amc_get_step_parameters()["parameters"][0]["upload_selected"]
    services.amc_delete_parameters(STEP, ["EXAMPLE"])
    question = _("Remove these parameters from step {step}?").format(step=STEP)
    assert isinstance(services.confirm, MagicMock)
    services.confirm.assert_called_once_with("delete_parameter", f"{question}\n\nEXAMPLE")
    assert "EXAMPLE" not in ed.current_step_parameters
    assert ed.upload_selection.get("EXAMPLE", None, fc_connected=True)
    ed.flight_controller.fc_parameters.clear()
    with pytest.raises(McpRequestError) as error:
        services.amc_set_upload_flags(STEP, select="all")
    assert error.value.result["code"] == "FC_NOT_CONNECTED"


def test_live_reads_refresh_cache_and_current_row(services: AmcMcpOperations) -> None:
    services.editor.flight_controller.fetch_param.return_value = 4.0
    values = services.amc_get_fc_parameters(names=["EXAMPLE"], source="live")
    assert values["parameters"]["EXAMPLE"]["value"] == 4.0
    assert services.editor.fc_parameters["EXAMPLE"] == 4.0
    assert services.editor.current_step_parameters["EXAMPLE"].fc_value_as_string == "4"


@pytest.mark.parametrize(
    "tool",
    [
        "amc_delete_parameters",
        "amc_set_vehicle_component_values",
        "amc_set_parameter_values",
        "amc_add_parameters",
        "amc_set_change_reasons",
        "amc_set_upload_flags",
        "amc_set_manual_override",
    ],
)
def test_confirmation_requests_allow_time_for_user_approval(tool: str) -> None:
    bridge = TkMcpBridge()
    bridge._window = MagicMock()  # pylint: disable=protected-access

    async def inspect() -> None:
        task = asyncio.create_task(bridge.call(tool, {}))
        await asyncio.sleep(0)
        request = bridge._queue.get_nowait()  # pylint: disable=protected-access
        assert request.deadline - time.monotonic() > 300
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(inspect())


def test_controller_operation_locks_plugin_and_component_controls(tk_root: tk.Tk) -> None:
    window = MagicMock()
    window.navigation_lock = NavigationLock()
    window._connection_recovery = None  # pylint: disable=protected-access
    window.current_plugin_view = ttk.Frame(tk_root)
    window.inline_component_container = ttk.Frame(tk_root)
    plugin_button = ttk.Button(window.current_plugin_view)
    component_button = ttk.Button(window.inline_component_container)
    window._lock_connection_plugin = MethodType(ParameterEditorWindow._lock_connection_plugin, window)  # pylint: disable=protected-access
    window._pause_plugin_receiver.return_value = lambda: None  # pylint: disable=protected-access
    try:
        with ParameterEditorWindow.mcp_operation(window, uses_controller=True):
            assert plugin_button.instate(["disabled"])
            assert component_button.instate(["disabled"])
        assert not plugin_button.instate(["disabled"])
        assert not component_button.instate(["disabled"])
        assert not window.navigation_lock.locked
    finally:
        window.current_plugin_view.destroy()
        window.inline_component_container.destroy()


def test_live_reads_continue_when_one_parameter_does_not_answer(
    services: AmcMcpOperations, monkeypatch: pytest.MonkeyPatch
) -> None:
    editor = services.editor
    editor.fc_parameters["UNANSWERED"] = 2.0
    fetch = MagicMock(side_effect=[TimeoutError("No controller response"), 4.0])
    monkeypatch.setattr(editor.flight_controller, "fetch_param", fetch)

    values = services.amc_get_fc_parameters(names=["UNANSWERED", "EXAMPLE"], source="live")

    assert values["ok"]
    assert values["missing"] == ["UNANSWERED"]
    assert values["parameters"]["UNANSWERED"]["value"] is None
    assert editor.fc_parameters["UNANSWERED"] == 2.0
    assert values["parameters"]["EXAMPLE"]["value"] == editor.fc_parameters["EXAMPLE"] == 4.0
    assert editor.current_step_parameters["EXAMPLE"].fc_value_as_string == "4"


@pytest.mark.parametrize("expired", [False, True], ids=["cancelled", "expired"])
def test_interrupted_live_read_stops_before_requesting_the_next_parameter(services: AmcMcpOperations, expired: bool) -> None:
    """GIVEN a live reply WHEN the batch is interrupted THEN the reply still updates the step diff and preview."""
    request = Request("amc_get_fc_parameters", {}, Future(), time.monotonic() + 10)
    services.check_worker_request = request.check_deadline

    def interrupt(_current: int, _total: int) -> None:
        if expired:
            request.deadline = 0
        else:
            request.cancelled.set()

    services.progress = interrupt
    controller = services.editor.flight_controller
    assert isinstance(controller, MagicMock)
    fetch = controller.fetch_param

    def read(name: str, timeout: int) -> float:
        assert timeout == 5
        controller.fc_parameters[name] = 4.0
        return 4.0

    fetch.side_effect = read
    with pytest.raises(McpRequestError) as error:
        services.amc_get_fc_parameters(names=["EXAMPLE", "SECOND"], source="live")

    assert error.value.result["code"] == "TIMEOUT"
    fetch.assert_called_once_with("EXAMPLE", timeout=5)
    assert [row["name"] for row in services.amc_get_step_diffs()["parameters"]] == ["EXAMPLE"]
    assert [row["name"] for row in services.amc_get_upload_preview()["parameters"]] == ["EXAMPLE"]


def test_simple_mode_validation_checks_effective_upload_selection(
    services: AmcMcpOperations, project_files: LocalFilesystem
) -> None:
    """GIVEN a reboot parameter WHEN simple mode clears the checkboxes THEN validation still reports the reboot."""
    services.gui_complexity = "simple"
    project_files.doc_dict["EXAMPLE"]["RebootRequired"] = True
    assert services.amc_set_parameter_values(STEP, [ValueChange(name="EXAMPLE", value=2)])["ok"]
    assert services.amc_set_upload_flags(STEP, select="none")["flags"] == {"EXAMPLE": False}

    issues = services.amc_validate_current_step(STEP)["issues"]

    codes = {issue["code"] for issue in issues if issue["parameter"] == "EXAMPLE"}
    assert "REBOOT_REQUIRED" in codes
    assert "NOT_SELECTED_FOR_UPLOAD" not in codes


def test_download_cannot_escape_through_a_symlink(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    try:
        (project / "outside").symlink_to(tmp_path, target_is_directory=True)
    except OSError as exc:
        # Windows requires Developer Mode or elevated rights to create symlinks (WinError 1314)
        pytest.skip(f"Symbolic link creation not permitted: {exc}")
    with pytest.raises(McpRequestError) as error:
        allowed_local_path("outside/flight.bin", str(project), [])
    assert error.value.result["code"] == "PATH_NOT_ALLOWED"


def test_delete_remote_directory_requires_gui_confirmation(services: AmcMcpOperations) -> None:
    result = services.amc_ftp_delete(STEP, "/logs", is_directory=True)
    assert result["ok"]
    services.confirm.assert_called_once_with("ftp_delete", f"{_('Delete remote entries?')}\n\n{_('Directory')}\n/logs")
    services.editor.flight_controller.delete_remote_path.assert_called_once_with("/logs", True)  # noqa: FBT003 - positional controller API


def test_navigation_at_last_step_leaves_editor_open(services: AmcMcpOperations) -> None:
    with pytest.raises(McpRequestError) as error:
        services.amc_navigate(STEP, "next", include_optional=True)
    assert error.value.result["code"] == "AT_LAST_STEP"


def test_consecutive_mcp_step_changes_offer_to_save_both_steps(
    services: AmcMcpOperations, project_files: LocalFilesystem, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GIVEN edits on consecutive steps WHEN navigating within a second THEN each edit can be saved."""
    editor = services.editor
    second, third = "08_second.param", "09_third.param"
    for filename in (STEP, second, third):
        project_files.file_parameters[filename] = ParDict({"EXAMPLE": Par(1)})
    prompt = MagicMock(return_value=True)
    monkeypatch.setattr("ardupilot_methodic_configurator.data_model_parameter_editor.time", lambda: 100.0)
    monkeypatch.setattr(editor, "_has_component_unsaved_changes", lambda: False)

    def navigate(filename: str) -> str:
        editor.handle_write_changes_workflow(annotate_params_into_files=False, ask_user_confirmation=prompt)
        selected, _ = editor.handle_param_file_change_workflow(
            selected_file=filename,
            forced=False,
            gui_complexity="normal",
            auto_open_documentation=False,
            handle_imu_temp_cal=MagicMock(),
            handle_copy_fc_values=lambda _filename: "deferred",
            handle_upload_file=MagicMock(),
            ask_confirmation=prompt,
            show_error=MagicMock(),
            show_info=MagicMock(),
        )
        return selected

    services.navigate = navigate
    assert services.amc_set_parameter_values(STEP, [ValueChange(name="EXAMPLE", value=2)])["ok"]
    assert services.amc_navigate(STEP, "step", second)["current_step"] == second
    edit = services.amc_set_parameter_values(second, [ValueChange(name="EXAMPLE", value=2)])
    assert edit["has_unsaved_changes"]
    assert services.amc_navigate(second, "step", third)["current_step"] == third

    assert prompt.call_count == 2
    assert ParDict.from_file(str(Path(project_files.vehicle_dir) / second))["EXAMPLE"].value == 2


def test_clients_can_discover_page_bounds_and_receive_structured_limit_errors(services: AmcMcpOperations) -> None:
    async def inspect() -> None:
        bridge = MagicMock(spec=TkMcpBridge)
        bridge.call.side_effect = lambda name, arguments, _progress: getattr(services, name)(**arguments)
        async with Client(AmcMcpServer(bridge).sdk) as client:
            tools = await client.list_tools()
            limits = {
                tool.name: properties["limit"]
                for tool in tools.tools
                if "limit" in (properties := tool.input_schema["properties"])
            }
            assert set(limits) == {"amc_get_steps", "amc_get_step_diffs", "amc_get_upload_preview", "amc_search_parameters"}
            for name, schema in limits.items():
                assert schema["minimum"] == 1
                assert schema["maximum"] == 200
                assert schema["default"] == 50
                arguments = {"query": "EXAMPLE"} if name == "amc_search_parameters" else {}
                for limit in (0, 500):
                    result = await client.call_tool(name, {**arguments, "limit": limit})
                    assert result.is_error
                    assert result.structured_content["code"] == "LIMIT_EXCEEDED"

    asyncio.run(inspect())


def test_sdk_reports_no_active_editor_and_exposes_structured_errors() -> None:
    async def inspect() -> None:
        async with Client(AmcMcpServer(TkMcpBridge()).sdk) as client:
            tools = await client.list_tools()
            catalog = {tool.name: tool for tool in tools.tools}
            assert "amc_analyze_bin_log" in catalog
            for name in (
                "amc_get_steps",
                "amc_get_step_diffs",
                "amc_get_param_info",
                "amc_get_upload_preview",
                "amc_ftp_list",
                "amc_get_fc_parameters",
                "amc_validate_current_step",
            ):
                annotations = catalog[name].annotations
                assert annotations is not None
                assert annotations.read_only_hint
                assert not annotations.destructive_hint
                assert "editor_session_id" not in catalog[name].input_schema.get("required", [])
            for name, destructive in (
                ("amc_set_parameter_values", False),
                ("amc_ftp_download", False),
                ("amc_ftp_delete", True),
            ):
                annotations = catalog[name].annotations
                assert annotations is not None
                assert not annotations.read_only_hint
                assert annotations.destructive_hint is destructive
                assert {"expected_step", "editor_session_id"} <= set(catalog[name].input_schema["required"])
            status = await client.call_tool("amc_get_status", {})
            assert status.structured_content["editor_active"] is False
            assert status.structured_content["editor_session_id"] is None
            result = await client.call_tool("amc_get_current_step", {})
            assert result.is_error
            assert result.structured_content["code"] == "NO_ACTIVE_EDITOR"

    asyncio.run(inspect())


def test_loopback_authentication_and_stdio_tool_call(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    server = AmcMcpServer(TkMcpBridge(), 0)
    server.start()
    try:
        unauthorized = httpx2.post(server.url, trust_env=False)
        assert unauthorized.status_code == 401
        assert server.url in unauthorized.text
        assert "mcp_token" in unauthorized.text
        assert read_token() not in unauthorized.text
        auth = {"Authorization": "Bearer " + read_token()}
        for headers in ({"Host": "foreign.invalid"}, {"Origin": "https://foreign.invalid"}):
            assert httpx2.post(server.url, headers={**auth, **headers}, trust_env=False).status_code == 403
        requests = [
            {
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-11-25",
                    "capabilities": {},
                    "clientInfo": {"name": "test", "version": "1"},
                },
            },
            {"method": "notifications/initialized"},
            {"id": 2, "method": "tools/call", "params": {"name": "amc_get_status", "arguments": {}}},
        ]
        result = subprocess.run(  # noqa: S603 - fixed local module
            [sys.executable, "-m", "ardupilot_methodic_configurator", "--mcp-stdio-proxy", "--mcp-port", str(server.port)],
            input="".join(json.dumps({"jsonrpc": "2.0", **r}) + "\n" for r in requests),
            capture_output=True,
            text=True,
            timeout=15,
            check=True,
        )
        replies = [json.loads(line) for line in result.stdout.splitlines()]
        assert [r["id"] for r in replies] == [1, 2]
        assert replies[1]["result"]["structuredContent"]["editor_active"] is False
    finally:
        server.stop()


def test_component_batch_with_an_unknown_field_preserves_previous_values(services: AmcMcpOperations) -> None:
    original = services.editor.get_vehicle_components()
    changes = [
        ComponentChange(path=["Frame", "Notes"], value="Bench setup"),
        ComponentChange(path=["Frame", "Unknown"], value="unknown"),
    ]
    with pytest.raises(McpRequestError) as error:
        services.amc_set_vehicle_component_values(STEP, changes)
    assert error.value.result["code"] == "COMPONENT_PATH_NOT_FOUND"
    assert services.editor.get_vehicle_components() == original
    services.confirm.assert_not_called()


def test_log_summary_and_full_report_match_fixture_schema(services: AmcMcpOperations, tmp_path: Path) -> None:
    fixture = Path(__file__).parent / "fixtures" / "backend_log_80k.bin"
    log = tmp_path / "flight.bin"
    log.write_bytes(fixture.read_bytes())
    services.extract_log = extract_log
    services.analyze_log = analyze_log_data
    services.load_doc = lambda *_: {}
    result = services.amc_analyze_bin_log(log.name, allow_vehicle_mismatch=True)
    assert result["ok"]
    assert result["log"]["total_messages"] > 0
    assert result["data_availability"]
    assert result["analysis"]
    assert services.amc_get_log_analysis_details(result["analysis"][0]["key"])["ok"]

    package = Path(__file__).resolve().parents[1] / "ardupilot_methodic_configurator"
    schema = json.loads((package / "log_analysis" / "log_analysis_report_schema.json").read_text())
    component_schema = json.loads((package / "vehicle_components_schema.json").read_text())
    registry = Registry().with_resource("vehicle_components_schema.json", Resource.from_contents(component_schema))
    components = services.editor.component_edit_snapshot().get_component_data()
    report = build_log_analysis_report(services.log_cache["summary"], components)
    Draft202012Validator(schema, registry=registry).validate(report)


@pytest.mark.integration
@pytest.mark.sitl
def test_controller_parameter_and_file_round_trip_with_sitl(
    services: AmcMcpOperations, sitl_flight_controller: FlightController, tmp_path: Path, project_files: LocalFilesystem
) -> None:
    services.editor = ParameterEditor(STEP, sitl_flight_controller, project_files)
    read = services.amc_get_fc_parameters(names=["FRAME_TYPE"], source="live")
    assert read["parameters"]["FRAME_TYPE"]["value"] is not None
    local = tmp_path / "source.txt"
    local.write_bytes(b"AMC MCP round trip\n")
    directory = f"/APM/amc{uuid4().hex[:8]}"
    remote = directory + "/source.txt"
    services.amc_ftp_mkdir(STEP, directory)
    try:
        assert services.amc_ftp_upload(STEP, local.name, remote)["verified"]
        listing = services.amc_ftp_list(directory)
        assert any(entry["remote_path"] == remote for entry in listing["entries"]), listing
        downloaded = services.amc_ftp_download(STEP, [remote])["files"][0]
        assert downloaded["verified"]
        assert Path(downloaded["local_path"]).read_bytes() == local.read_bytes()
    finally:
        try:
            services.amc_ftp_delete(STEP, remote)
        finally:
            services.amc_ftp_delete(STEP, directory, is_directory=True)


def test_component_edit_is_visible_in_project_after_confirmation(services: AmcMcpOperations) -> None:
    change = ComponentChange(path=["Frame", "Notes"], value="Bench setup")
    result = services.amc_set_vehicle_component_values(STEP, [change])
    assert result["ok"]
    assert services.amc_get_vehicle_components("Frame")["components"]["Frame"]["Notes"] == "Bench setup"
    question = _("Apply these component changes in step {step} without saving them to disk?").format(step=STEP)
    assert isinstance(services.confirm, MagicMock)
    assert services.confirm.call_args.args[1].startswith(question)


@pytest.mark.parametrize("fail_write", [False, True], ids=["saved", "write-failed"])
def test_component_save_result_matches_disk(
    services: AmcMcpOperations, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fail_write: bool
) -> None:
    """The confirmation describes immediate persistence and the result reflects the actual write."""
    if fail_write:
        monkeypatch.setattr(
            "ardupilot_methodic_configurator.backend_filesystem_json_with_schema.safe_write",
            MagicMock(side_effect=PermissionError("read-only project")),
        )
    change = ComponentChange(path=["Frame", "Notes"], value="Bench setup")
    result = services.amc_set_vehicle_component_values(STEP, [change], save=True)

    question = _("Apply these changes in step {step} and save all pending component edits to vehicle_components.json now?")
    assert isinstance(services.confirm, MagicMock)
    assert services.confirm.call_args.args[1].startswith(question.format(step=STEP))
    assert result["ok"] is not fail_write
    assert result["has_unsaved_changes"] is fail_write
    path = tmp_path / "vehicle_components.json"
    if fail_write:
        assert result["message"]
        assert not path.exists()
    else:
        assert json.loads(path.read_text(encoding="utf-8"))["Components"]["Frame"]["Notes"] == "Bench setup"


def test_battery_chemistry_confirmation_includes_the_final_voltage_changes(
    services: AmcMcpOperations, monkeypatch: pytest.MonkeyPatch
) -> None:
    battery_path = ["Battery", "Specifications"]
    original = services.editor.get_vehicle_components()["Battery"]["Specifications"]
    confirm = MagicMock()
    monkeypatch.setattr(services, "confirm", confirm)
    changes = [
        ComponentChange(path=[*battery_path, "Volt per cell max"], value=4.0),
        ComponentChange(path=[*battery_path, "Chemistry"], value="LiIon"),
    ]

    result = services.amc_set_vehicle_component_values(STEP, changes)

    updated = services.editor.get_vehicle_components()["Battery"]["Specifications"]
    assert result["ok"]
    assert updated["Chemistry"] == "LiIon"
    assert updated["Volt per cell max"] == 4.0
    assert updated["Volt per cell low"] == 3.1
    confirm.assert_called_once()
    action, message = confirm.call_args.args
    assert action == "component_edit"
    for name, value in updated.items():
        if original[name] != value:
            path = " / ".join([*battery_path, name])
            assert f"{path}\n{json.dumps(original[name])} → {json.dumps(value)}" in message


@pytest.fixture
def dronecan_esc(project_files: LocalFilesystem) -> None:
    """Start with an ESC whose control and telemetry share CAN1."""
    data = project_files.vehicle_components_fs.data
    assert data is not None
    esc = data["Components"]["ESC"]
    esc["FC->ESC Connection"].update(Type="CAN1", Protocol="DroneCAN")
    esc["ESC->FC Telemetry"].update(Type="CAN1", Protocol="DroneCAN")


@pytest.mark.usefixtures("dronecan_esc")
def test_moving_a_dronecan_esc_previews_and_saves_the_mirrored_port(
    services: AmcMcpOperations, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GIVEN shared CAN1 WHEN control moves to CAN2 THEN both edits appear before either is applied."""
    original = services.editor.get_vehicle_components()
    path = tmp_path / "vehicle_components.json"
    control = ("ESC", "FC->ESC Connection", "Type")
    telemetry = ("ESC", "ESC->FC Telemetry", "Type")

    def confirm(action: str, message: str) -> None:
        assert action == "component_edit"
        assert services.editor.get_vehicle_components() == original
        assert not path.exists()
        for field in (control, telemetry):
            assert f'{" / ".join(field)}\n"CAN1" → "CAN2"' in message

    monkeypatch.setattr(services, "confirm", confirm)
    result = services.amc_set_vehicle_component_values(STEP, [ComponentChange(path=list(control), value="CAN2")], save=True)

    assert result["ok"]
    assert not result["has_unsaved_changes"]
    assert {entry["path"]: (entry["old"], entry["new"]) for entry in result["changes"]} == {
        control: ("CAN1", "CAN2"),
        telemetry: ("CAN1", "CAN2"),
    }
    saved = json.loads(path.read_text(encoding="utf-8"))["Components"]
    assert services.editor.get_vehicle_components() == saved
    assert saved["ESC"]["ESC->FC Telemetry"] == {"Type": "CAN2", "Protocol": "DroneCAN"}


@pytest.mark.usefixtures("dronecan_esc")
def test_dshot_telemetry_edits_use_the_proposed_control_connection(services: AmcMcpOperations) -> None:
    """GIVEN mirrored CAN telemetry WHEN switching to DShot THEN telemetry can be selected in any input order."""
    changes = [
        ComponentChange(path=["ESC", "ESC->FC Telemetry", "Protocol"], value="ESC Telemetry"),
        ComponentChange(path=["ESC", "ESC->FC Telemetry", "Type"], value="SERIAL4"),
        ComponentChange(path=["ESC", "FC->ESC Connection", "Protocol"], value="DShot300"),
        ComponentChange(path=["ESC", "FC->ESC Connection", "Type"], value="Main Out"),
    ]

    result = services.amc_set_vehicle_component_values(STEP, changes)

    assert result["ok"]
    esc = services.editor.get_vehicle_components()["ESC"]
    assert esc["FC->ESC Connection"] == {"Type": "Main Out", "Protocol": "DShot300"}
    assert esc["ESC->FC Telemetry"] == {"Type": "SERIAL4", "Protocol": "ESC Telemetry"}


@pytest.mark.usefixtures("dronecan_esc")
@pytest.mark.parametrize(("field", "value"), [("Type", "CAN2"), ("Protocol", "None")])
def test_direct_edits_to_mirrored_telemetry_leave_the_whole_batch_unchanged(
    services: AmcMcpOperations, field: str, value: str
) -> None:
    """GIVEN mirrored CAN telemetry WHEN a batch edits it directly THEN nothing is confirmed or applied."""
    original = services.editor.get_vehicle_components()
    changes = [
        ComponentChange(path=["Frame", "Notes"], value="Bench setup"),
        ComponentChange(path=["ESC", "ESC->FC Telemetry", field], value=value),
    ]

    with pytest.raises(McpRequestError) as error:
        services.amc_set_vehicle_component_values(STEP, changes)

    assert error.value.result["code"] == "PARAMETER_NOT_EDITABLE"
    assert isinstance(services.confirm, MagicMock)
    services.confirm.assert_not_called()
    assert services.editor.get_vehicle_components() == original


def test_validation_and_provenance_preserve_staged_values(services: AmcMcpOperations) -> None:
    services.amc_set_parameter_values(STEP, [ValueChange(name="EXAMPLE", value=2)])
    before = services.editor.current_step_parameters["EXAMPLE"].get_new_value()
    validation = services.amc_validate_current_step(STEP)
    assert any(issue["code"] == "MISSING_CHANGE_REASON" for issue in validation["issues"])
    row = services.amc_get_parameter_provenance(["EXAMPLE"])["parameters"][0]
    assert row["current_step_new_value"] == before
    assert row["fc_value"] == 1
    assert services.amc_get_project_overview()["steps"][0]["status"] == "current"
    assert services.editor.current_step_parameters["EXAMPLE"].get_new_value() == before


def test_gui_discards_pending_deletion_when_step_changes_during_confirmation(
    services: AmcMcpOperations, tk_root: tk.Tk, monkeypatch: pytest.MonkeyPatch
) -> None:
    window = MagicMock()
    window.root = tk_root
    window.main_frame = ttk.Frame(tk_root)
    window.parameter_editor = services.editor
    window.navigation_lock.locked = False
    window.editor_workflow_active = False
    window.controller_reader_busy = False
    window.file_browser_open = False
    monkeypatch.setattr(ProgramSettings, "get_setting", lambda _key: True)
    bridge = TkMcpBridge()
    bridge.bind(window)

    def confirm(*_args: str) -> bool:
        services.editor.current_file = "08_other.param"
        return True

    window.ui.ask_yesno.side_effect = confirm
    pool = ThreadPoolExecutor(max_workers=1)
    arguments = {
        "expected_step": STEP,
        "editor_session_id": bridge._editor_session_id,  # pylint: disable=protected-access
        "names": ["EXAMPLE"],
    }
    outcome = pool.submit(asyncio.run, bridge.call("amc_delete_parameters", arguments))

    try:
        deadline = time.monotonic() + 5
        while not outcome.done() and time.monotonic() < deadline:
            tk_root.update()
            time.sleep(0.01)
        with pytest.raises(McpRequestError) as error:
            outcome.result(timeout=1)
        assert error.value.result["code"] == "STEP_CHANGED"
        assert "EXAMPLE" in services.editor.current_step_parameters
    finally:
        bridge.unbind(window)
        pool.shutdown()
        window.main_frame.destroy()


@pytest.mark.parametrize("confirm_answer", [True, False])
def test_cancelled_value_batch_keeps_only_edits_applied_before_confirmation(
    services: AmcMcpOperations, tk_root: tk.Tk, monkeypatch: pytest.MonkeyPatch, confirm_answer: bool
) -> None:
    window = MagicMock()
    window.root = tk_root
    window.main_frame = ttk.Frame(tk_root)
    window.parameter_editor = services.editor
    window.navigation_lock = NavigationLock()
    window.editor_workflow_active = False
    window.controller_reader_busy = False
    monkeypatch.setattr(ProgramSettings, "get_setting", lambda key: key == "mcp_confirmations/out_of_range")
    bridge = TkMcpBridge()
    bridge.bind(window)
    request = Request(
        "amc_set_parameter_values",
        {
            "expected_step": STEP,
            "editor_session_id": bridge._editor_session_id,  # pylint: disable=protected-access
            "changes": [
                ValueChange(name="EXAMPLE", value=2),
                ValueChange(name="EXAMPLE", value=7, allow_out_of_range=True),
                ValueChange(name="EXAMPLE", value=3),
            ],
        },
        Future(),
        time.monotonic() + 10,
    )

    def cancel(*_args: str) -> bool:
        request.cancelled.set()
        return confirm_answer

    window.ui.ask_yesno.side_effect = cancel
    try:
        result = bridge._dispatch(window, request)  # pylint: disable=protected-access
    finally:
        bridge.unbind(window)
        window.main_frame.destroy()

    assert not result["ok"]
    assert result["code"] == "TIMEOUT"
    assert [item["status"] for item in result["results"]] == ["updated"]
    assert services.editor.current_step_parameters["EXAMPLE"].get_new_value() == 2
    window.repopulate_parameter_table_without_skipping.assert_called_once()


def test_log_parser_exit_reports_failure_and_unlocks_navigation(
    services: AmcMcpOperations, tk_root: tk.Tk, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = tmp_path / "flight.bin"
    log.touch()
    window = MagicMock()
    window.root = tk_root
    window.main_frame = ttk.Frame(tk_root)
    window.parameter_editor = services.editor
    window.navigation_lock = NavigationLock()
    window.editor_workflow_active = False
    window.log_analysis_running = False
    window.mcp_operation = MethodType(ParameterEditorWindow.mcp_operation, window)
    window._finish_log_analysis = MethodType(ParameterEditorWindow._finish_log_analysis, window)  # pylint: disable=protected-access
    window.ui.extract_log_data.side_effect = SystemExit("Invalid parameter record")
    monkeypatch.setattr(ProgramSettings, "get_setting", lambda _key: False)
    wait_variable = tk_root.wait_variable

    def wait_for_worker(done: tk.BooleanVar) -> None:
        watchdog = tk_root.after(2000, lambda: done.set(value=False))
        try:
            wait_variable(done)
            assert done.get(), "The worker never reported completion"
        finally:
            tk_root.after_cancel(watchdog)

    monkeypatch.setattr(tk_root, "wait_variable", wait_for_worker)
    bridge = TkMcpBridge()
    bridge.bind(window)
    try:
        request = Request("amc_analyze_bin_log", {"path": str(log)}, Future(), time.monotonic() + 10)
        with pytest.raises(McpRequestError) as error:
            bridge._dispatch(window, request)  # pylint: disable=protected-access
    finally:
        bridge.unbind(window)
        window.main_frame.destroy()

    assert error.value.result["code"] == "LOG_ANALYSIS_FAILED"
    assert error.value.result["message"] == "Invalid parameter record"
    assert not window.navigation_lock.locked
    assert not window.log_analysis_running


def test_live_read_commits_text_entered_during_the_read_before_rebuilding_the_table(
    services: AmcMcpOperations, tk_root: tk.Tk, monkeypatch: pytest.MonkeyPatch
) -> None:
    window = MagicMock()
    window.root = tk_root
    window.main_frame = ttk.Frame(tk_root)
    window.parameter_editor = services.editor
    window.navigation_lock = NavigationLock()
    window.editor_workflow_active = False
    window.controller_reader_busy = False
    editor = services.editor
    parameter = editor.current_step_parameters["EXAMPLE"]
    entry = ttk.Entry(window.main_frame)
    tk_root.deiconify()
    window.main_frame.pack()
    entry.pack()
    tk_root.update()
    entry.bind("<FocusOut>", lambda _event: editor.set_change_reason("EXAMPLE", entry.get()))
    window.parameter_editor_table.view_port.focus_get.return_value = entry
    window.commit_focused_parameter_edit.side_effect = MethodType(ParameterEditorWindow.commit_focused_parameter_edit, window)
    window._commit_focused_parameter_edit.side_effect = MethodType(  # pylint: disable=protected-access
        ParameterEditorWindow._commit_focused_parameter_edit,  # pylint: disable=protected-access
        window,
    )
    window.repopulate_parameter_table_without_skipping.side_effect = entry.destroy
    window.parameter_editor_table.canvas.yview.return_value = (0, 1)

    def run_worker(_window: object, work: Callable[[], object], *, uses_controller: bool) -> object:
        assert uses_controller
        entry.insert(0, "Bench measurement")
        return work()

    controller = editor.flight_controller
    assert isinstance(controller, MagicMock)
    controller.fetch_param.return_value = 2.0
    monkeypatch.setattr(TkMcpBridge, "_run_worker", staticmethod(run_worker))
    monkeypatch.setattr(ProgramSettings, "get_setting", lambda _key: False)
    bridge = TkMcpBridge()
    bridge.bind(window)
    try:
        request = Request("amc_get_fc_parameters", {"names": ["EXAMPLE"], "source": "live"}, Future(), time.monotonic() + 10)
        assert bridge._dispatch(window, request)["ok"]  # pylint: disable=protected-access
        assert parameter.change_reason == "Bench measurement"
        assert not entry.winfo_exists()
    finally:
        bridge.unbind(window)
        window.main_frame.destroy()


def test_file_transfer_preserves_text_entered_while_it_runs(
    services: AmcMcpOperations, tk_root: tk.Tk, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    Preserve the user's pending edit during a file transfer.

    GIVEN an editor with an editable parameter reason.
    WHEN the user types a reason while an MCP upload runs.
    THEN the typed text remains in the entry after the upload finishes.
    """
    (tmp_path / "source.txt").write_bytes(b"upload contents")
    window = MagicMock(root=tk_root, parameter_editor=services.editor)
    window.main_frame = ttk.Frame(tk_root)
    window.navigation_lock = NavigationLock()
    window.editor_workflow_active = window.controller_reader_busy = window.file_browser_open = False
    entry = ttk.Entry(window.main_frame)
    window.repopulate_parameter_table_without_skipping.side_effect = entry.destroy
    window.parameter_editor_table.canvas.yview.return_value = (0, 1)

    def run_worker(_window: object, work: Callable[[], object], *, uses_controller: bool) -> object:
        assert uses_controller
        entry.insert(0, "Bench measurement")
        return work()

    controller = services.editor.flight_controller
    assert isinstance(controller, MagicMock)
    controller.list_remote_files.return_value = []
    controller.upload_file.return_value = True
    controller.verify_remote_file.return_value = True
    monkeypatch.setattr(TkMcpBridge, "_run_worker", staticmethod(run_worker))
    monkeypatch.setattr(ProgramSettings, "get_setting", lambda _key: False)
    bridge = TkMcpBridge()
    bridge.bind(window)
    try:
        arguments = {
            "expected_step": STEP,
            "editor_session_id": bridge._editor_session_id,  # pylint: disable=protected-access
            "local_path": "source.txt",
            "remote_path": "/source.txt",
        }
        request = Request("amc_ftp_upload", arguments, Future(), time.monotonic() + 10)

        assert bridge._dispatch(window, request)["ok"]  # pylint: disable=protected-access
        assert entry.winfo_exists()
        assert entry.get() == "Bench measurement"
    finally:
        bridge.unbind(window)
        window.main_frame.destroy()


@pytest.mark.parametrize("expired", [False, True], ids=["cancelled", "expired"])
def test_interrupted_upload_does_not_write_to_the_controller(
    services: AmcMcpOperations, tmp_path: Path, expired: bool
) -> None:
    """
    Stop an interrupted upload before writing the remote file.

    GIVEN an approved upload request.
    WHEN the request is cancelled or expires during the destination listing.
    THEN it reports a timeout and never writes to the controller.
    """
    (tmp_path / "source.txt").write_bytes(b"upload contents")
    request = Request("amc_ftp_upload", {}, Future(), time.monotonic() + 10)
    services.check_worker_request = request.check_deadline

    def list_files(_directory: str) -> list[FlightControllerLogFile]:
        if expired:
            request.deadline = 0
        else:
            request.cancelled.set()
        return []

    controller = services.editor.flight_controller
    assert isinstance(controller, MagicMock)
    controller.list_remote_files.side_effect = list_files
    controller.upload_file.return_value = True
    controller.verify_remote_file.return_value = True

    with pytest.raises(McpRequestError) as error:
        services.amc_ftp_upload(STEP, "source.txt", "/source.txt")

    assert error.value.result["code"] == "TIMEOUT"
    controller.upload_file.assert_not_called()


def test_upload_requires_overwrite_to_replace_a_file_with_different_casing(services: AmcMcpOperations, tmp_path: Path) -> None:
    """
    Protect existing files on a controller that ignores filename case.

    GIVEN a remote directory containing Config.txt.
    WHEN the user uploads to config.txt with overwrite disabled.
    THEN the existing file is reported and the transfer never starts.
    """
    (tmp_path / "source.txt").write_bytes(b"upload contents")
    controller = services.editor.flight_controller
    assert isinstance(controller, MagicMock)
    controller.list_remote_files.return_value = [FlightControllerLogFile("Config.txt", "/Config.txt", 42)]
    controller.upload_file.return_value = True
    controller.verify_remote_file.return_value = True

    with pytest.raises(McpRequestError, match="Destination already exists") as error:
        services.amc_ftp_upload(STEP, "source.txt", "/config.txt")

    assert error.value.result["code"] == "REMOTE_ERROR"
    controller.upload_file.assert_not_called()


@pytest.mark.parametrize("dialog_number", [1, 2], ids=["change-connection", "disable-previous-port"])
def test_mcp_cannot_edit_during_gui_connection_confirmation(
    services: AmcMcpOperations, dialog_number: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GIVEN a native connection prompt WHEN MCP edits the old protocol THEN the editor returns BUSY."""
    window = MagicMock()
    window.parameter_editor = services.editor
    window.gui_complexity = "normal"
    window.navigation_lock.locked = False
    window.controller_reader_busy = False
    monkeypatch.setattr(type(window), "editor_workflow_active", ParameterEditorWindow.editor_workflow_active, raising=False)
    for flag in (
        "_param_file_change_active",
        "_upload_workflow_active",
        "_save_workflow_active",
        "_connection_change_prompt_active",
    ):
        setattr(window, flag, False)
    for method in ("_confirm_connection_change", "_confirm_old_serial_protocol"):
        monkeypatch.setattr(window, method, MethodType(getattr(ParameterEditorWindow, method), window))
    window.root.grab_current.return_value = None
    change = ConnectionChange("SERIAL1", "SERIAL2", True, (), (), PreviousSerialPort(Par(1), (), True))  # noqa: FBT003
    monkeypatch.setattr(services.editor, "preview_connection_change", lambda _components: change)
    monkeypatch.setattr(services.editor, "update_vehicle_components", lambda _components: False)
    name = "SERIAL1_PROTOCOL"
    services.editor.current_step_parameters[name] = ArduPilotParameter(name, Par(1), {}, fc_value=1)
    monkeypatch.setattr("ardupilot_methodic_configurator.frontend_tkinter_mcp_bridge.ttk.Button", MagicMock())
    bridge = TkMcpBridge()
    bridge.bind(window)
    request = Request(
        "amc_set_parameter_values",
        {
            "expected_step": STEP,
            "editor_session_id": bridge._editor_session_id,  # pylint: disable=protected-access
            "changes": [ValueChange(name=name, value=2)],
        },
        Future(),
        time.monotonic() + 10,
    )
    count = 0

    def confirm(*_args: str) -> bool:
        nonlocal count
        count += 1
        if count == dialog_number:
            with pytest.raises(McpRequestError) as error:
                bridge._dispatch(window, request)  # pylint: disable=protected-access
            assert error.value.result["code"] == "BUSY"
        return True

    window.ui.ask_yesno.side_effect = confirm
    try:
        ParameterEditorWindow.apply_component_changes(window, {})
    finally:
        bridge.unbind(window)

    assert count == 2
    assert not window.editor_workflow_active
    assert services.editor.current_step_parameters[name].get_new_value() == 1


@pytest.mark.parametrize("cancel_during", ["save", "jump"])
def test_cancelled_navigation_keeps_current_step_and_does_not_save(
    services: AmcMcpOperations,
    project_files: LocalFilesystem,
    tk_root: tk.Tk,
    monkeypatch: pytest.MonkeyPatch,
    cancel_during: str,
) -> None:
    """GIVEN an open navigation prompt WHEN MCP cancels THEN answering the prompt leaves the step open."""
    window = MagicMock()
    window.root = tk_root
    window.main_frame = ttk.Frame(tk_root)
    editor = services.editor
    window.parameter_editor = editor
    window.navigation_lock.locked = False
    window.editor_workflow_active = False
    window.controller_reader_busy = False
    window.gui_complexity = "normal"
    window.annotate_params_into_files.get.return_value = False
    monkeypatch.setattr(window, "_connection_recovery", None)
    window.write_changes_to_intermediate_parameter_file = MethodType(
        ParameterEditorWindow.write_changes_to_intermediate_parameter_file, window
    )
    window.navigate_to_step = MethodType(ParameterEditorWindow.navigate_to_step, window)
    window._step_navigation = StepNavigation()  # pylint: disable=protected-access
    window._change_step = MethodType(ParameterEditorWindow._change_step, window)  # pylint: disable=protected-access
    # pylint: disable-next=protected-access
    window._apply_step_change = MethodType(ParameterEditorWindow._apply_step_change, window)
    destination = "08_other.param"
    project_files.file_parameters[destination] = ParDict()
    window.file_selection_combobox.get.return_value = destination
    step_file = Path(project_files.vehicle_dir) / STEP
    original = step_file.read_bytes()

    bridge = TkMcpBridge()
    bridge.bind(window)
    request = Request(
        "amc_navigate",
        {
            "expected_step": STEP,
            "editor_session_id": bridge._editor_session_id,  # pylint: disable=protected-access
            "target": "step",
            "step": destination,
        },
        Future(),
        time.monotonic() + 10,
    )

    def cancel(*_args: str) -> bool:
        request.cancelled.set()
        return True

    window.ui.ask_yesno.side_effect = cancel
    if cancel_during == "save":
        editor.update_parameter_value("EXAMPLE", "2")
    else:
        monkeypatch.setattr(editor, "_has_unsaved_changes", lambda: False)
        monkeypatch.setattr(editor, "_has_component_unsaved_changes", lambda: False)
        monkeypatch.setattr(project_files, "jump_possible", lambda _filename: {destination: "Continue to the next step?"})

    try:
        with pytest.raises(McpRequestError) as error:
            bridge._dispatch(window, request)  # pylint: disable=protected-access
    finally:
        bridge.unbind(window)
        window.main_frame.destroy()

    window.ui.ask_yesno.assert_called_once()
    assert error.value.result["code"] == "TIMEOUT"
    assert editor.current_file == STEP
    assert step_file.read_bytes() == original
    if cancel_during == "save":
        assert editor.current_step_parameters["EXAMPLE"].get_new_value() == 2
        window.file_selection_combobox.set.assert_not_called()
    else:
        window.file_selection_combobox.set.assert_called_with(STEP)


def test_stdio_proxy_exits_after_cancelled_call_and_eof(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """
    Verify that a cancelled call does not keep the stdio proxy alive.

    GIVEN an in-flight tool call using the 2026-07-28 protocol.
    WHEN the stdio client cancels the call and closes stdin.
    THEN the proxy exits without waiting for a reply to that call.
    """
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    started, cancelled = Event(), Event()

    async def dispatch(_name: str, _arguments: dict[str, object], _progress: Callable[[int, int], None]) -> dict[str, object]:
        started.set()
        pending: asyncio.Future[dict[str, object]] = asyncio.Future()
        try:
            return await pending
        except asyncio.CancelledError:
            cancelled.set()
            raise

    bridge = MagicMock()
    bridge.call = dispatch
    server = AmcMcpServer(bridge, 0)
    server.start()

    async def cancel_and_close() -> None:
        proxy = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "ardupilot_methodic_configurator",
            "--mcp-stdio-proxy",
            "--mcp-port",
            str(server.port),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
        )
        assert proxy.stdin is not None
        assert proxy.stdout is not None
        writer, reader = proxy.stdin, proxy.stdout

        async def send(message: dict[str, object]) -> None:
            writer.write((json.dumps({"jsonrpc": "2.0", **message}) + "\n").encode())
            await writer.drain()

        try:
            await send(
                {
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "amc_get_status",
                        "arguments": {},
                        "_meta": {
                            "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                            "io.modelcontextprotocol/clientCapabilities": {},
                        },
                    },
                }
            )
            assert await asyncio.to_thread(started.wait, 10), "The tool call never reached the server"
            await send({"method": "notifications/cancelled", "params": {"requestId": 1}})
            assert await asyncio.to_thread(cancelled.wait, 5), "The server did not see the HTTP request abort"
            writer.close()
            assert await asyncio.wait_for(proxy.wait(), timeout=5) == 0
        finally:
            writer.close()
            if proxy.returncode is None:
                proxy.kill()
                await proxy.wait()
            output = await reader.read()
        assert output == b""

    try:
        asyncio.run(cancel_and_close())
    finally:
        server.stop()


def test_stdio_client_recovers_after_editor_restart(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    server = AmcMcpServer(TkMcpBridge(), 0)
    server.start()

    async def reconnect() -> None:
        proxy = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "ardupilot_methodic_configurator",
            "--mcp-stdio-proxy",
            "--mcp-port",
            str(server.port),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
        )
        assert proxy.stdin is not None
        assert proxy.stdout is not None
        writer, reader = proxy.stdin, proxy.stdout

        async def send(message: dict) -> None:
            writer.write((json.dumps({"jsonrpc": "2.0", **message}) + "\n").encode())
            await writer.drain()

        async def response(identifier: int) -> dict:
            packet = json.loads(await asyncio.wait_for(reader.readline(), timeout=10))
            assert packet["id"] == identifier
            return packet

        replacement = AmcMcpServer(TkMcpBridge(), server.port)
        try:
            await send(
                {
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-11-25",
                        "capabilities": {},
                        "clientInfo": {"name": "restart-test", "version": "1"},
                    },
                }
            )
            assert "result" in await response(1)
            await send({"method": "notifications/initialized"})
            call = {"method": "tools/call", "params": {"name": "amc_get_status", "arguments": {}}}
            await send({"id": 2, **call})
            assert "result" in await response(2)
            server.stop()
            replacement.start()
            await send({"id": 3, **call})
            reply = await response(3)
            assert reply["result"]["structuredContent"]["editor_active"] is False
        finally:
            writer.close()
            try:
                await asyncio.wait_for(proxy.wait(), timeout=5)
            finally:
                if proxy.returncode is None:
                    proxy.kill()
                    await proxy.wait()
                replacement.stop()

    try:
        asyncio.run(reconnect())
    finally:
        server.stop()


def test_sdk_rejects_stale_session_edits_even_when_step_names_match(services: AmcMcpOperations, tk_root: tk.Tk) -> None:
    """GIVEN a replaced editor on the same step WHEN an old edit arrives THEN only a fresh edit applies."""
    bridge = TkMcpBridge()
    first_window, second_window = MagicMock(), MagicMock()
    for window in (first_window, second_window):
        window.root = tk_root
        window.main_frame = ttk.Frame(tk_root)
        window.parameter_editor = services.editor
        window.navigation_lock.locked = False
        window.editor_workflow_active = False
        window.controller_reader_busy = False
        window.parameter_editor_table.canvas.yview.return_value = (0, 1)

    async def pump_tk() -> None:
        while True:
            tk_root.update()
            await asyncio.sleep(0.01)

    async def edit() -> None:
        async with Client(AmcMcpServer(bridge).sdk) as client:
            first = (await client.call_tool("amc_get_current_step", {})).structured_content
            bridge.unbind(first_window)
            bridge.bind(second_window)
            current = (await client.call_tool("amc_get_current_step", {})).structured_content
            assert current["step"] == first["step"] == STEP
            assert current["editor_session_id"] != first["editor_session_id"]
            arguments = {
                "expected_step": STEP,
                "changes": [{"name": "EXAMPLE", "value": "Two", "change_reason": "Test setup"}],
            }
            stale = await client.call_tool(
                "amc_set_parameter_values", {**arguments, "editor_session_id": first["editor_session_id"]}
            )
            assert stale.is_error
            assert stale.structured_content["code"] == "EDITOR_CHANGED"
            assert services.editor.current_step_parameters["EXAMPLE"].get_new_value() == 1
            second_window.commit_focused_parameter_edit.assert_not_called()

            session = {"expected_step": STEP, "editor_session_id": current["editor_session_id"]}
            response = await client.call_tool("amc_set_parameter_values", {**arguments, **session})
            row = response.structured_content["results"][0]["parameter"]
            assert row["new_value_text"] == "Two"
            assert row["change_reason"] == "Test setup"
            duplicate = await client.call_tool("amc_add_parameters", {**session, "names": ["example"]})
            assert duplicate.structured_content["results"][0]["code"] == "PARAMETER_ALREADY_IN_STEP"

    async def run() -> None:
        bridge.bind(first_window)
        pump = asyncio.create_task(pump_tk())
        try:
            await edit()
        finally:
            pump.cancel()
            await asyncio.gather(pump, return_exceptions=True)
            for window in (first_window, second_window):
                bridge.unbind(window)
                window.main_frame.destroy()

    asyncio.run(run())


def test_stdio_sdk_client_receives_live_read_progress(
    services: AmcMcpOperations, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    services.editor.flight_controller.fetch_param.return_value = 2.0
    bridge = MagicMock()

    async def dispatch(name: str, arguments: dict, progress: Callable[[int, int], None]) -> dict:
        services.progress = progress
        return await asyncio.to_thread(getattr(services, name), **arguments)

    bridge.call = dispatch
    server = AmcMcpServer(bridge, 0)
    server.start()
    updates = []

    async def on_progress(current: float, total: float | None, _message: str | None) -> None:
        updates.append((current, total))

    async def read_parameter() -> None:
        command = StdioServerParameters(
            command=sys.executable,
            args=["-m", "ardupilot_methodic_configurator", "--mcp-stdio-proxy", "--mcp-port", str(server.port)],
            env={"XDG_CONFIG_HOME": str(tmp_path)},
        )
        async with Client(command, read_timeout_seconds=8) as client:
            response = await client.call_tool(
                "amc_get_fc_parameters", {"names": ["EXAMPLE"], "source": "live"}, progress_callback=on_progress
            )
            assert response.structured_content["parameters"]["EXAMPLE"]["text"] == "Two"
            assert updates == [(1, 1)]

    try:
        asyncio.run(read_parameter())
    finally:
        server.stop()


def test_failed_download_keeps_existing_file_and_reports_successful_sibling(
    services: AmcMcpOperations, tmp_path: Path
) -> None:
    directory = tmp_path / "logs"
    directory.mkdir()
    original = directory / "first.bin"
    original.write_bytes(b"existing file")

    def download(remote: str, local: str, _progress: object) -> bool:
        Path(local).write_bytes(remote.encode())
        return True

    controller = services.editor.flight_controller
    controller.download_remote_file.side_effect = download
    controller.verify_remote_file.side_effect = [False, True]
    result = services.amc_ftp_download(STEP, ["/first.bin", "/second.bin"], overwrite=True)
    assert not result["ok"]
    assert [entry["status"] for entry in result["files"]] == ["error", "downloaded"]
    assert original.read_bytes() == b"existing file"
    assert (directory / "second.bin").read_bytes() == b"/second.bin"
    assert set(directory.iterdir()) == {original, directory / "second.bin"}


@pytest.mark.parametrize("expired", [False, True], ids=["cancelled", "expired"])
def test_interrupted_download_preserves_existing_file_and_skips_remaining_files(
    services: AmcMcpOperations, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, expired: bool
) -> None:
    """
    Preserve existing files when a download request is interrupted.

    GIVEN an approved batch download that would replace an existing file.
    WHEN the request is cancelled or expires during verification of the first file.
    THEN the existing file is preserved and the next transfer never starts.
    """
    original = tmp_path / "logs" / "first.bin"
    original.parent.mkdir()
    original.write_bytes(b"existing log")
    window = MagicMock(parameter_editor=services.editor)
    window.navigation_lock = NavigationLock()
    window.editor_workflow_active = window.controller_reader_busy = window.file_browser_open = False
    monkeypatch.setattr(ProgramSettings, "get_setting", lambda _key: False)
    monkeypatch.setattr(TkMcpBridge, "_run_worker", staticmethod(lambda _window, work, **_kwargs: work()))
    bridge = TkMcpBridge()
    monkeypatch.setattr(bridge, "_window", window)
    monkeypatch.setattr(bridge, "_editor_session_id", "session")
    arguments = {"expected_step": STEP, "editor_session_id": "session", "overwrite": True}
    request = Request(
        "amc_ftp_download", {**arguments, "remote_paths": ["/first.bin", "/second.bin"]}, Future(), time.monotonic() + 10
    )

    def download(_remote: str, temp_file: str, _progress: object) -> bool:
        Path(temp_file).write_bytes(b"downloaded log")
        return True

    def verify(_remote: str, _temp_file: str) -> bool:
        if expired:
            request.deadline = 0
        else:
            request.cancelled.set()
        return True

    controller = services.editor.flight_controller
    assert isinstance(controller, MagicMock)
    controller.download_remote_file.side_effect = download
    controller.verify_remote_file.side_effect = verify

    with pytest.raises(McpRequestError) as error:
        bridge._dispatch(window, request)  # pylint: disable=protected-access

    assert error.value.result["code"] == "TIMEOUT"
    assert original.read_bytes() == b"existing log"
    assert list(original.parent.iterdir()) == [original]
    controller.download_remote_file.assert_called_once()


def test_upload_reports_a_failed_crc_check_as_an_error(services: AmcMcpOperations, tmp_path: Path) -> None:
    """
    Report a failed integrity check to the client.

    GIVEN a controller that acknowledges an upload.
    WHEN the uploaded file fails its CRC check.
    THEN the client gets an error explaining that the remote file was written.
    """
    (tmp_path / "source.txt").write_bytes(b"upload contents")
    controller = services.editor.flight_controller
    assert isinstance(controller, MagicMock)
    controller.list_remote_files.return_value = []
    controller.upload_file.return_value = True
    controller.verify_remote_file.return_value = False

    with pytest.raises(McpRequestError) as error:
        services.amc_ftp_upload(STEP, "source.txt", "/source.txt")

    assert error.value.result["code"] == "REMOTE_ERROR"
    assert error.value.result["details"] == {"remote_path": "/source.txt", "uploaded": True, "verified": False}


@pytest.mark.parametrize("upload", [False, True], ids=["list", "upload"])
def test_client_gets_a_structured_error_for_a_missing_remote_directory(
    services: AmcMcpOperations, tmp_path: Path, upload: bool
) -> None:
    """
    Report missing directories as structured tool errors.

    GIVEN a remote directory that does not exist on the controller.
    WHEN the client lists it or tries to upload a file into it.
    THEN the client gets an error that identifies the missing directory.
    """
    (tmp_path / "source.txt").write_bytes(b"upload contents")
    controller = services.editor.flight_controller
    assert isinstance(controller, MagicMock)
    controller.list_remote_files.side_effect = FileNotFoundError("/missing/")
    operation = partial(services.amc_ftp_list, "/missing")
    if upload:
        operation = partial(services.amc_ftp_upload, STEP, "source.txt", "/missing/source.txt")

    with pytest.raises(McpRequestError) as error:
        operation()

    assert error.value.result["code"] == "FILE_NOT_FOUND"
    assert error.value.result["details"] == {"remote_dir": "/missing"}
    controller.upload_file.assert_not_called()


@pytest.mark.parametrize("destination_created_during_transfer", [False, True])
def test_download_to_a_filesystem_without_hard_links_preserves_no_overwrite(
    services: AmcMcpOperations, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, destination_created_during_transfer: bool
) -> None:
    destination = tmp_path / "logs" / "flight.bin"

    def download(_remote: str, temp_file: str, _progress: object) -> bool:
        Path(temp_file).write_bytes(b"flight log")
        if destination_created_during_transfer:
            destination.write_bytes(b"existing file")
        return True

    def reject_link(_source: Path, _destination: Path) -> None:
        raise OSError(errno.ENOTSUP, "Hard links are unavailable")

    controller = services.editor.flight_controller
    assert isinstance(controller, MagicMock)
    controller.download_remote_file.side_effect = download
    controller.verify_remote_file.return_value = True
    monkeypatch.setattr(data_model_mcp_operations.os, "link", reject_link)

    result = services.amc_ftp_download(STEP, ["/flight.bin"])

    assert result["ok"] is not destination_created_during_transfer
    assert destination.read_bytes() == (b"existing file" if destination_created_during_transfer else b"flight log")
    assert list(destination.parent.iterdir()) == [destination]


def test_component_voltage_edit_uses_existing_battery_chemistry(services: AmcMcpOperations) -> None:
    change = ComponentChange(path=["Battery", "Specifications", "Volt per cell min"], value=2.9)
    original_components = services.editor.get_vehicle_components()
    confirm = services.confirm
    assert isinstance(confirm, MagicMock)

    with pytest.raises(McpRequestError) as error:
        services.amc_set_vehicle_component_values(STEP, [change])

    assert error.value.result["code"] == "INVALID_VALUE"
    assert "Lipo" in str(error.value.result["details"])
    confirm.assert_not_called()
    assert services.editor.get_vehicle_components() == original_components


def test_component_capacity_change_rebuilds_battery_step_and_preserves_pending_reason(
    services: AmcMcpOperations, project_files: LocalFilesystem
) -> None:
    step = "10_battery.param"
    project_files.file_parameters[step] = ParDict({"BATT_CAPACITY": Par(5000), "EXAMPLE": Par(1)})
    editor = ParameterEditor(step, services.editor.flight_controller, project_files)
    services.editor = editor
    editor.rebuild_current_step_parameters()
    editor.set_change_reason("EXAMPLE", "Bench measurement")
    change = ComponentChange(path=["Battery", "Specifications", "Capacity mAh"], value=6000)
    result = services.amc_set_vehicle_component_values(step, [change])
    assert result["derived_parameters"]["BATT_CAPACITY"] == 6000
    assert editor.current_step_parameters["BATT_CAPACITY"].get_new_value() == 6000
    assert editor.current_step_parameters["EXAMPLE"].change_reason == "Bench measurement"
