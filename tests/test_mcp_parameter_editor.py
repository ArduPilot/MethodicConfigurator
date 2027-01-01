#!/usr/bin/env python3
"""
Exercise the MCP editor contract with real domain objects and SDK transports.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""
# pylint: disable=too-many-lines

import asyncio
import json
import subprocess
import sys
import time
import tkinter as tk
from collections.abc import Callable, Iterator
from contextlib import ExitStack, nullcontext
from functools import partial
from pathlib import Path
from tkinter import ttk
from types import MethodType
from unittest.mock import MagicMock
from uuid import uuid4

import httpx2
import pytest
from defusedxml import ElementTree
from mcp import Client
from mcp.client.stdio import StdioServerParameters

from ardupilot_methodic_configurator import _
from ardupilot_methodic_configurator.__main__ import EDITOR_MCP
from ardupilot_methodic_configurator.backend_filesystem import LocalFilesystem
from ardupilot_methodic_configurator.backend_filesystem_program_settings import ProgramSettings
from ardupilot_methodic_configurator.backend_flightcontroller import FlightController
from ardupilot_methodic_configurator.backend_mcp_server import AmcMcpServer
from ardupilot_methodic_configurator.backend_mcp_session import read_token
from ardupilot_methodic_configurator.data_model_ardupilot_parameter import ArduPilotParameter
from ardupilot_methodic_configurator.data_model_configuration_step import mark_serial_protocol_disabled
from ardupilot_methodic_configurator.data_model_local_path_policy import LocalPathPolicy
from ardupilot_methodic_configurator.data_model_mcp_dto import McpRequestError, WireResult
from ardupilot_methodic_configurator.data_model_mcp_operations import AmcMcpOperations, EditorOperations, OperationContext, T
from ardupilot_methodic_configurator.data_model_mcp_services import ComponentChange, ValueChange
from ardupilot_methodic_configurator.data_model_mcp_tool_policy import TOOLS, Tool, ToolKind
from ardupilot_methodic_configurator.data_model_par_dict import Par, ParDict
from ardupilot_methodic_configurator.data_model_parameter_editor import (
    ConnectionChange,
    LiveParameterRefresh,
    ParameterEditor,
    PreviousSerialPort,
)
from ardupilot_methodic_configurator.frontend_tkinter_mcp_bridge import EditorSession, Request, TkMcpBridge, editor_context
from ardupilot_methodic_configurator.frontend_tkinter_navigation_lock import NavigationLock
from ardupilot_methodic_configurator.frontend_tkinter_parameter_editor import ParameterEditorWindow
from ardupilot_methodic_configurator.frontend_tkinter_parameter_editor_table import ParameterEditorTable, ParameterTableOptions
from ardupilot_methodic_configurator.frontend_tkinter_step_navigation import StepChange, StepNavigation
from ardupilot_methodic_configurator.log_analysis import backend_log_analysis
from ardupilot_methodic_configurator.plugins.data_model_control_surface_setup import ControlSurfaceSetupDataModel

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


def _bind_live_refresh(
    editor: ParameterEditor,
    *,
    check_cancelled: Callable[[], None] | None = None,
    progress: Callable[[int, int], None] | None = None,
) -> Callable[[list[str]], LiveParameterRefresh | None]:
    window = MagicMock(parameter_editor=editor)
    window.reserve_operation.return_value = nullcontext(enter_result=True)
    return partial(ParameterEditorWindow.refresh_live_parameters, window, check_cancelled=check_cancelled, progress=progress)


@pytest.fixture
def services(project_files: LocalFilesystem, monkeypatch: pytest.MonkeyPatch) -> EditorOperations:
    fc = MagicMock()
    fc.fc_parameters = {"EXAMPLE": 1.0}
    ed = ParameterEditor(STEP, fc, project_files)
    ed.current_step_parameters = {
        "EXAMPLE": ArduPilotParameter("EXAMPLE", Par(1), project_files.doc_dict["EXAMPLE"], fc_value=1)
    }
    api = EditorOperations(
        ed, MagicMock(), "normal", apply_components=partial(ed.apply_component_changes, dialogs=MagicMock())
    )
    api.refresh_live_parameters = _bind_live_refresh(ed)
    monkeypatch.setattr(
        "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.run_tk_worker", lambda _, work: work()
    )
    return api


def _tool(name: str) -> Tool:
    return next(tool for tool in TOOLS if tool.name == name)


def _request(name: str, arguments: dict) -> Request:
    return Request(_tool(name), arguments, time.monotonic() + 10, MagicMock())


def _operations(services: EditorOperations) -> AmcMcpOperations:
    return AmcMcpOperations(
        OperationContext(editor_context(services.editor), lambda work: work(), MagicMock(), MagicMock(return_value=True))
    )


def test_auditor_can_page_undocumented_diffs_without_navigating(
    services: EditorOperations, project_files: LocalFilesystem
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
    assert {"MISSING_CHANGE_REASON", "NEW_VALUE_OUT_OF_RANGE"} <= {i["code"] for i in step["issues"]}
    assert all(i["code"] != "NOT_ON_FC" for i in step["issues"])
    assert services.editor.current_file == STEP
    assert services.editor.current_step_parameters["EXAMPLE"].get_new_value() == 2


def test_auditor_can_filter_and_validate_saved_steps_without_changing_the_editor(
    services: EditorOperations, project_files: LocalFilesystem
) -> None:
    """GIVEN a paged audit WHEN filtering saved rows THEN step totals and validation still agree."""
    saved = "12_motor.param"
    project_files.configuration_steps[saved] = {
        "derived_parameters": {"EXAMPLE": {"New Value": "3", "Change Reason": "Derived for this project"}}
    }
    project_files.file_parameters[saved] = ParDict({"QUIET": Par(1), "EXAMPLE": Par(2, "Saved"), "UNKNOWN": Par(4)})

    overview = {row["step"]: row for row in services.amc_get_project_overview()["steps"]}
    first_page = services.amc_get_steps(12, 12, limit=1)
    second_page = services.amc_get_steps(12, 12, offset=first_page["next_offset"], limit=1)
    issues_page = services.amc_get_steps(12, 12, limit=1, only_issues=True)
    differences = services.amc_get_steps(12, 12, only_different_from_fc=True)
    validation = services.amc_validate_step(saved)

    assert overview[saved]["parameter_count"] == first_page["steps"][0]["parameter_count"] == 3
    assert second_page["steps"][0]["parameter_count"] == 3
    assert overview[saved]["missing_on_fc_count"] == 0
    assert overview[saved]["unknown_fc_value_count"] == 2
    assert issues_page["next_offset"] is None
    assert [row["name"] for row in issues_page["steps"][0]["parameters"]] == ["EXAMPLE"]
    assert differences["steps"] == issues_page["steps"]
    assert [issue["code"] for issue in validation["issues"]] == ["DERIVED_MISMATCH"]
    assert services.editor.current_file == STEP


def test_saved_step_audit_compares_bitmasks_exactly_and_hides_serial_markers(
    services: EditorOperations, project_files: LocalFilesystem
) -> None:
    """GIVEN a changed low bit and a saved serial disable WHEN the step is audited THEN both are explained accurately."""
    saved = "12_motor.param"
    project_files.configuration_steps[saved] = {
        "derived_parameters": {"RC_PROTOCOLS": {"New Value": "32768", "Change Reason": "Ghost receiver"}}
    }
    project_files.doc_dict["RC_PROTOCOLS"] = {"Bitmask": {1: "PPM", 15: "Ghost"}}
    project_files.file_parameters[saved] = ParDict(
        {"RC_PROTOCOLS": Par(32770), "SERIAL2_PROTOCOL": mark_serial_protocol_disabled(Par(-1, "Previous port"))}
    )

    issues = services.amc_validate_step(saved)["issues"]
    rows = {row["name"]: row for row in services.amc_get_steps(12, 12)["steps"][0]["parameters"]}
    provenance = services.amc_get_parameter_provenance(["SERIAL2_PROTOCOL"])

    assert any(issue["parameter"] == "RC_PROTOCOLS" and issue["code"] == "DERIVED_MISMATCH" for issue in issues)
    assert rows["SERIAL2_PROTOCOL"]["reason"] == "Previous port"
    assert provenance["parameters"][0]["set_in_steps"][0]["change_reason"] == "Previous port"


def test_audit_distinguishes_presets_enum_errors_and_existing_controller_values(
    services: EditorOperations, project_files: LocalFilesystem
) -> None:
    """GIVEN mixed choice metadata WHEN auditing THEN only an invalid enum emits a choice warning."""
    step = "10_battery.param"
    project_files.file_parameters[step] = ParDict(
        {
            "MOT_SPIN_ARM": Par(0.02),
            "MOT_SPIN_MAX": Par(0.98),
            "Q_M_SPIN_ARM": Par(0.12),
            "BATT_VOLT_PIN": Par(10),
            "ACTUAL_ENUM": Par(1.5),
            "EXAMPLE": Par(8),
        }
    )
    project_files.doc_dict.update(
        {
            "MOT_SPIN_ARM": {"values": {"0.0": "Low", "0.1": "Default"}},
            "MOT_SPIN_MAX": {"values": {"0.9": "Low", "0.95": "Default"}},
            "Q_M_SPIN_ARM": {"values": {"0.0": "Low", "0.1": "Default"}},
            "BATT_VOLT_PIN": {"values": {"13": "Pixhawk2 PM2"}},
            "ACTUAL_ENUM": {"min": 0, "max": 2, "values": {"0": "Off", "1": "On", "2": "Auto"}},
            "EXAMPLE": {"min": 0, "max": 5},
        }
    )
    services.editor.fc_parameters["EXAMPLE"] = 8
    services.editor.rebuild_current_step_parameters({"ACTUAL_ENUM"})

    validation = services.amc_validate_step(step)
    issues = validation["issues"]

    assert {(i["parameter"], i["code"]) for i in issues} == {
        ("ACTUAL_ENUM", "VALUE_NOT_IN_CHOICES"),
        ("ACTUAL_ENUM", "NOT_ON_FC"),
        ("EXAMPLE", "FC_VALUE_OUT_OF_RANGE"),
    }


def test_step_validation_reports_inconclusive_controller_values(
    services: EditorOperations, project_files: LocalFilesystem
) -> None:
    """GIVEN a saved step with known, absent and unqueried rows WHEN audited THEN only the unqueried row counts as unknown."""
    step = "08_example.param"
    project_files.configuration_steps[step] = {}
    project_files.file_parameters[step] = ParDict({"EXAMPLE": Par(1), "ABSENT": Par(1), "UNKNOWN": Par(1)})
    services.editor.rebuild_current_step_parameters({"ABSENT"})

    validation = services.amc_validate_step(step)

    assert validation["summary"]["unknown_fc_value_count"] == 1
    assert [issue["parameter"] for issue in validation["issues"] if issue["code"] == "NOT_ON_FC"] == ["ABSENT"]


def test_clients_can_discover_serial_ports_and_page_firmware_defaults(
    services: EditorOperations, project_files: LocalFilesystem
) -> None:
    """GIVEN per-port metadata and firmware defaults WHEN queried THEN each port retains its documented choices."""
    project_files.doc_dict.update(
        {
            "SERIAL0_PROTOCOL": {"values": {"1": "MAVLink1", "2": "MAVLink2"}},
            "SERIAL1_PROTOCOL": {"values": {"1": "MAVLink1", "2": "MAVLink2", "5": "GPS"}},
        }
    )
    project_files.param_default_dict = ParDict({"SERIAL0_PROTOCOL": Par(2), "SERIAL1_PROTOCOL": Par(2)})
    services.editor.fc_parameters["SERIAL1_PROTOCOL"] = 5

    ports = services.amc_get_param_info("serial_protocol")["parameters"]
    first = services.amc_get_firmware_defaults(["SERIAL*_PROTOCOL"], limit=1)
    second = services.amc_get_firmware_defaults(offset=first["next_offset"])

    assert "5" not in ports["SERIAL0_PROTOCOL"]["choices"]
    assert ports["SERIAL1_PROTOCOL"]["choices"]["5"] == "GPS"
    assert ports["SERIAL1_PROTOCOL"]["in_fc_cache"]
    assert first["parameters"] == [{"name": "SERIAL0_PROTOCOL", "value": 2}]
    assert second["parameters"] == [{"name": "SERIAL1_PROTOCOL", "value": 2}]
    assert second["next_offset"] is None
    assert services.amc_get_firmware_defaults(["MISSING"])["parameters"] == [{"name": "MISSING", "value": None}]


def test_auditor_can_check_metadata_and_preview_only_selected_changes(services: EditorOperations) -> None:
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


def test_audit_rejects_bad_ranges_pages_and_absent_baseline(services: EditorOperations) -> None:
    with pytest.raises(McpRequestError, match="ascending"):
        services.amc_get_steps(9, 7)
    with pytest.raises(McpRequestError, match="limit"):
        services.amc_get_step_diffs(limit=201)
    services.editor.fc_parameters.clear()
    with pytest.raises(McpRequestError, match="Download"):
        services.amc_get_step_diffs()


def test_llm_can_explain_step_and_edit_choice_with_reason(services: EditorOperations) -> None:
    step = services.amc_get_current_step()
    assert step["documentation"]["why"]
    assert step["parameters"][0]["documentation"]["description"] == "Example documentation."
    updated = services.amc_set_parameter_values(
        STEP, [ValueChange(name="example", value="two", change_reason="Matches hardware")]
    )
    assert updated["results"][0]["parameter"]["new_value"] == 2
    assert updated["has_unsaved_changes"]
    assert services.editor.current_step_parameters["EXAMPLE"].change_reason == "Matches hardware"


def test_llm_edit_is_rejected_when_user_switched_step(services: EditorOperations) -> None:
    with pytest.raises(McpRequestError) as error:
        services.amc_set_parameter_values("old.param", [ValueChange(name="EXAMPLE", value=3)])
    assert error.value.result.data["code"] == "STEP_CHANGED"
    assert services.editor.current_step_parameters["EXAMPLE"].get_new_value() == 1


def test_out_of_range_value_requires_explicit_flag_and_user_confirmation(services: EditorOperations) -> None:
    change = ValueChange(name="EXAMPLE", value=7)
    assert services.amc_set_parameter_values(STEP, [change])["results"][0]["code"] == "OUT_OF_RANGE"
    assert isinstance(services.confirm, MagicMock)
    services.confirm.assert_not_called()
    change.allow_out_of_range = True
    services.amc_set_parameter_values(STEP, [change])
    services.confirm.assert_called_once()
    assert services.editor.current_step_parameters["EXAMPLE"].get_new_value() == 7


@pytest.mark.parametrize("value", [1.5, "nan", "inf", "-inf"])
def test_invalid_choice_cannot_be_confirmed_as_a_range_exception(services: EditorOperations, value: str | float) -> None:
    change = ValueChange(name="EXAMPLE", value=value, change_reason="Rejected edit", allow_out_of_range=True)
    confirm = services.confirm
    assert isinstance(confirm, MagicMock)

    result = services.amc_set_parameter_values(STEP, [change])

    assert result["results"][0]["code"] == "INVALID_VALUE"
    assert services.editor.current_step_parameters["EXAMPLE"].get_new_value() == 1
    assert not services.editor.current_step_parameters["EXAMPLE"].change_reason
    confirm.assert_not_called()


def test_rejected_initial_value_leaves_step_unchanged_and_can_be_retried(services: EditorOperations) -> None:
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


def test_cancelled_save_retry_prompts_again(services: EditorOperations, monkeypatch: pytest.MonkeyPatch) -> None:
    """GIVEN a recent save, WHEN the next prompt is interrupted, THEN a retry asks about the new edits."""
    editor = services.editor
    monkeypatch.setattr("ardupilot_methodic_configurator.data_model_parameter_editor.time", lambda: 100.0)
    editor.update_parameter_value("EXAMPLE", "2")
    assert editor.handle_write_changes_workflow(
        annotate_params_into_files=False, ask_user_confirmation=MagicMock(return_value=True)
    )
    editor.update_parameter_value("EXAMPLE", "1")
    with pytest.raises(TimeoutError):
        editor.handle_write_changes_workflow(
            annotate_params_into_files=False, ask_user_confirmation=MagicMock(side_effect=TimeoutError)
        )
    retry = MagicMock(return_value=False)
    editor.handle_write_changes_workflow(annotate_params_into_files=False, ask_user_confirmation=retry)
    retry.assert_called_once()


def test_override_reason_is_saved_with_one_marker(services: EditorOperations, tmp_path: Path) -> None:
    ed = services.editor
    ed.current_step_parameters["EXAMPLE"] = ArduPilotParameter("EXAMPLE", Par(1), forced_par=Par(2, "Forced"))
    change = ValueChange(name="EXAMPLE", value=3, change_reason="Bench measurement")
    assert services.amc_set_parameter_values(STEP, [change])["results"][0]["code"] == "PARAMETER_NOT_EDITABLE"
    services.amc_set_manual_override(STEP, {"EXAMPLE": True})
    services.amc_set_parameter_values(STEP, [change])
    assert ed.handle_write_changes_workflow(annotate_params_into_files=False, ask_user_confirmation=lambda *_: True)
    assert (tmp_path / STEP).read_text().count("@manual_override") == 1
    assert "Bench measurement" in (tmp_path / STEP).read_text()


@pytest.fixture
def filtered_editor_session(
    services: EditorOperations, tk_root: tk.Tk, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[EditorSession, ParameterEditorTable]]:
    """Bind MCP to a real table showing only differences from the controller."""
    editor = services.editor
    window = MagicMock(
        root=tk_root,
        parameter_editor=editor,
        gui_complexity="normal",
        editor_workflow_active=False,
        controller_reader_busy=False,
    )
    window.navigation_lock.locked = False
    table = ParameterEditorTable(tk_root, editor, window, options=ParameterTableOptions(skip_when_no_differences=False))
    window.configure_mock(
        parameter_editor_table=table,
        refresh_current_step_table=partial(table.repopulate_table, show_only_differences=True, gui_complexity="normal"),
    )
    monkeypatch.setattr(ProgramSettings, "get_setting", lambda _key: False)
    session = EditorSession(window)
    try:
        table.repopulate_table(show_only_differences=True, gui_complexity="normal")
        yield session, table
    finally:
        table.destroy()


def test_edit_and_next_upload_agree_when_the_differences_filter_hides_or_reveals_a_row(
    filtered_editor_session: tuple[EditorSession, ParameterEditorTable],
) -> None:
    """An MCP edit reports the selection the user sees after the table refreshes."""
    session, table = filtered_editor_session
    arguments = {"expected_step": STEP, "editor_session_id": session.session_id}

    def edit(value: int) -> bool:
        changes = [ValueChange(name="EXAMPLE", value=value)]
        result = session.dispatch(_request("amc_set_parameter_values", {**arguments, "changes": changes}))
        return bool(result.data["results"][0]["parameter"]["upload_selected"])

    for value, selected in ((2, True), (1, False), (2, True)):
        assert edit(value) is selected
        read = session.dispatch(_request("amc_get_step_parameters", {}))
        assert read.data["parameters"][0]["upload_selected"] is selected
        assert ("EXAMPLE" in table.get_upload_selected_params("normal")) is selected
        preview = session.dispatch(_request("amc_get_upload_preview", {}))
        assert bool(preview.data["parameters"]) is selected

    # A remembered exclusion must also survive being hidden and revealed.
    table.upload_checkbutton_var["EXAMPLE"].set(False)
    assert not edit(1)
    flags = session.dispatch(_request("amc_set_upload_flags", arguments)).data["flags"]
    assert flags == {"EXAMPLE": False}
    assert not edit(2)
    assert not table.get_upload_selected_params("normal")
    assert not session.dispatch(_request("amc_get_upload_preview", {})).data["parameters"]
    issues = session.dispatch(_request("amc_validate_current_step", {})).data["issues"]
    assert "NOT_SELECTED_FOR_UPLOAD" in {issue["code"] for issue in issues}


def test_new_rows_report_effective_upload_selection_before_checkboxes_exist(
    filtered_editor_session: tuple[EditorSession, ParameterEditorTable],
) -> None:
    """A newly added row matching the controller stays hidden while a difference appears checked."""
    session, table = filtered_editor_session
    table.parameter_editor.fc_parameters.update(NEW_MATCH=1, NEW_DIFF=1)
    additions = {"NEW_MATCH": 1, "NEW_DIFF": 2}
    arguments = {"expected_step": STEP, "editor_session_id": session.session_id, "names": list(additions), "values": additions}
    rows = session.dispatch(_request("amc_add_parameters", arguments)).data["results"]

    assert {row["name"]: row["parameter"]["upload_selected"] for row in rows} == {"NEW_MATCH": False, "NEW_DIFF": True}
    assert list(table.get_upload_selected_params("normal")) == ["NEW_DIFF"]


def test_upload_flags_persist_until_deleted_and_require_a_connection(services: EditorOperations) -> None:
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
    assert error.value.result.data["code"] == "FC_NOT_CONNECTED"


def test_live_reads_refresh_cache_and_current_row(services: EditorOperations, project_files: LocalFilesystem) -> None:
    project_files.file_parameters[STEP] = ParDict({"EXAMPLE": Par(1)})
    assert isinstance(services.editor.flight_controller, MagicMock)
    services.editor.flight_controller.fetch_param.return_value = 4.0
    values = services.amc_get_fc_parameters(names=["EXAMPLE"], source="live")
    assert values["parameters"]["EXAMPLE"]["value"] == 4.0
    assert services.editor.fc_parameters["EXAMPLE"] == 4.0
    assert services.editor.current_step_parameters["EXAMPLE"].fc_value_as_string == "4"


def test_live_discovery_restores_fc_dependent_rows_and_preserves_pending_edits(
    services: EditorOperations, project_files: LocalFilesystem
) -> None:
    """GIVEN a hidden IMU parameter WHEN its live value arrives THEN the step adds the applicable derived row."""
    name = "INS_TCAL2_ENABLE"
    editor = services.editor
    step = next(filename for filename in project_files.configuration_steps if filename.startswith("02_"))
    project_files.file_parameters[step] = ParDict({"EXAMPLE": Par(1)})
    editor.current_file = step
    editor.rebuild_current_step_parameters()
    editor.set_change_reason("EXAMPLE", "Keep pending edit")
    assert name not in editor.current_step_parameters
    controller = editor.flight_controller
    assert isinstance(controller, MagicMock)

    def fetch(parameter: str, *, timeout: int) -> float:
        assert timeout == 5
        editor.fc_parameters[parameter] = 0.0
        return 0.0

    controller.fetch_param.side_effect = fetch
    result = services.amc_get_fc_parameters(names=[name], source="live")
    assert result["parameters"][name]["in_current_step"]

    row = editor.current_step_parameters[name]
    assert row.is_derived
    assert row.has_fc_value
    assert row.get_new_value() == 2
    assert editor.current_step_parameters["EXAMPLE"].change_reason == "Keep pending edit"


@pytest.mark.parametrize(
    ("tool", "arguments", "operation"),
    [
        ("amc_ftp_mkdir", {"remote_dir": "/test"}, "make_remote_directory"),
        ("amc_ftp_delete", {"remote_path": "/test"}, "delete_remote_path"),
        ("amc_ftp_rename", {"remote_path": "/test", "new_remote_path": "/renamed"}, "rename_remote_path"),
    ],
)
def test_cancelled_remote_mutation_stops_before_touching_the_controller(
    services: EditorOperations, monkeypatch: pytest.MonkeyPatch, tool: str, arguments: dict[str, str], operation: str
) -> None:
    """GIVEN an approved file operation WHEN cancelled during worker setup THEN the controller is never called."""
    request = _request(tool, arguments)
    mutate = MagicMock(return_value=True)
    monkeypatch.setattr(services.editor, operation, mutate)

    def start_worker(work: Callable[[], T]) -> T:
        request.cancelled.set()
        return work()

    operations = AmcMcpOperations(
        OperationContext(editor_context(services.editor), start_worker, request.check_deadline, MagicMock(return_value=True))
    )
    with pytest.raises(McpRequestError) as error:
        getattr(operations, tool)(**arguments)

    assert error.value.result.data["code"] == "TIMEOUT"
    mutate.assert_not_called()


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
    bridge._bound = True  # pylint: disable=protected-access

    async def inspect() -> None:
        task = asyncio.create_task(bridge.call(_tool(tool), {}, MagicMock()))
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
        window._close_pending = window.editor_workflow_active = window._log_analysis_running = False  # pylint: disable=protected-access
        window._connection_reader_busy.return_value = False  # pylint: disable=protected-access
        with ParameterEditorWindow.reserve_operation(window, uses_controller=True) as acquired:
            assert acquired
            assert plugin_button.instate(["disabled"])
            assert component_button.instate(["disabled"])
        assert not plugin_button.instate(["disabled"])
        assert not component_button.instate(["disabled"])
        assert not window.navigation_lock.locked
    finally:
        window.current_plugin_view.destroy()
        window.inline_component_container.destroy()


def test_live_reads_continue_when_one_parameter_does_not_answer(
    services: EditorOperations, monkeypatch: pytest.MonkeyPatch, project_files: LocalFilesystem
) -> None:
    project_files.file_parameters[STEP] = ParDict({"EXAMPLE": Par(1)})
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


def test_unanswered_live_read_leaves_the_working_step_as_it_was(services: EditorOperations) -> None:
    """GIVEN a cached value, WHEN the live read times out, THEN the working row and its cached value stay available."""
    editor = services.editor
    row = editor.current_step_parameters["EXAMPLE"]
    editor.set_change_reason("EXAMPLE", "Bench measurement")
    controller = editor.flight_controller
    assert isinstance(controller, MagicMock)
    controller.fetch_param.side_effect = TimeoutError("No controller response")

    result = services.amc_get_fc_parameters(names=["EXAMPLE"], source="live")

    assert result["missing"] == ["EXAMPLE"]
    assert "step_infos" not in result
    assert editor.fc_parameters["EXAMPLE"] == 1
    assert editor.current_step_parameters["EXAMPLE"] is row
    assert row.change_reason == "Bench measurement"


@pytest.mark.parametrize("expired", [False, True], ids=["cancelled", "expired"])
def test_interrupted_live_read_stops_before_requesting_the_next_parameter(
    services: EditorOperations, expired: bool, project_files: LocalFilesystem
) -> None:
    """GIVEN a live reply WHEN the batch is interrupted THEN the reply still updates the step diff and preview."""
    project_files.file_parameters[STEP] = ParDict({"EXAMPLE": Par(1)})
    request = _request("amc_get_fc_parameters", {})

    def interrupt(_current: int, _total: int) -> None:
        if expired:
            request.deadline = 0
        else:
            request.cancelled.set()

    services.refresh_live_parameters = _bind_live_refresh(
        services.editor, check_cancelled=request.check_deadline, progress=interrupt
    )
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

    assert error.value.result.data["code"] == "TIMEOUT"
    fetch.assert_called_once_with("EXAMPLE", timeout=5)
    assert [row["name"] for row in services.amc_get_step_diffs()["parameters"]] == ["EXAMPLE"]
    assert [row["name"] for row in services.amc_get_upload_preview()["parameters"]] == ["EXAMPLE"]


def test_simple_mode_validation_checks_effective_upload_selection(
    services: EditorOperations, project_files: LocalFilesystem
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
    row = services.amc_get_current_step()["parameters"][0]
    assert row["upload_selected"]
    assert not any("unselected" in warning for warning in row["warnings"])


def test_upload_can_clear_readonly_row_and_report_boot_only_parameter(services: EditorOperations) -> None:
    """GIVEN read-only and boot-only rows WHEN preparing upload THEN selection and reboot flags are accurate."""
    editor = services.editor
    editor.current_step_parameters.update(
        READ_ONLY=ArduPilotParameter("READ_ONLY", Par(2), {"ReadOnly": True}, fc_value=1),
        Q_TILT_TYPE=ArduPilotParameter("Q_TILT_TYPE", Par(2), fc_value=1),
    )
    assert services.amc_set_upload_flags(STEP, flags={"READ_ONLY": True})["results"][0]["code"] == "PARAMETER_READONLY"
    assert services.amc_set_upload_flags(STEP, flags={"READ_ONLY": False})["results"][0]["status"] == "updated"

    preview = {row["name"]: row for row in services.amc_get_upload_preview()["parameters"]}

    assert "READ_ONLY" not in preview
    assert preview["Q_TILT_TYPE"]["reboot_required"]


def test_download_cannot_escape_through_a_symlink(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    try:
        (project / "outside").symlink_to(tmp_path, target_is_directory=True)
    except OSError as exc:
        # Windows requires Developer Mode or elevated rights to create symlinks (WinError 1314)
        pytest.skip(f"Symbolic link creation not permitted: {exc}")
    with pytest.raises(McpRequestError) as error:
        LocalPathPolicy().resolve("outside/flight.bin", str(project))
    assert error.value.result.data["code"] == "PATH_NOT_ALLOWED"


def test_delete_remote_directory_requires_gui_confirmation(services: EditorOperations) -> None:
    operations = _operations(services)
    result = operations.amc_ftp_delete("/logs", is_directory=True)
    assert result.data["ok"]
    assert isinstance(operations.context.ask_user, MagicMock)
    operations.context.ask_user.assert_called_once_with(f"{_('Delete remote entries?')}\n\n{_('Directory')}\n/logs")
    assert isinstance(services.editor.flight_controller, MagicMock)
    services.editor.flight_controller.delete_remote_path.assert_called_once_with("/logs", True)  # noqa: FBT003 - positional controller API


def test_navigation_at_last_step_leaves_editor_open(services: EditorOperations) -> None:
    with pytest.raises(McpRequestError) as error:
        services.amc_navigate(STEP, "next", include_optional=True)
    assert error.value.result.data["code"] == "AT_LAST_STEP"


def test_consecutive_mcp_step_changes_offer_to_save_both_steps(
    services: EditorOperations, project_files: LocalFilesystem, monkeypatch: pytest.MonkeyPatch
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
    services.presence_check_pending = lambda: services.editor.current_file == second
    assert services.amc_set_parameter_values(STEP, [ValueChange(name="EXAMPLE", value=2)])["ok"]
    snapshot = services.amc_navigate(STEP, "step", second)
    assert snapshot["current_step"] == second
    assert snapshot["step"]["presence_check_pending"]
    edit = services.amc_set_parameter_values(second, [ValueChange(name="EXAMPLE", value=2)])
    assert edit["has_unsaved_changes"]
    assert services.amc_navigate(second, "step", third)["current_step"] == third

    assert prompt.call_count == 2
    assert ParDict.from_file(str(Path(project_files.vehicle_dir) / second))["EXAMPLE"].value == 2


def test_clients_can_discover_page_bounds_and_receive_structured_limit_errors(services: EditorOperations) -> None:
    async def inspect() -> None:
        bridge = MagicMock(spec=TkMcpBridge)
        bridge.call.side_effect = lambda tool, arguments, _progress: tool.invoke(services, arguments)
        async with Client(AmcMcpServer(bridge, frozenset(ToolKind), 0).sdk) as client:
            tools = await client.list_tools()
            limits = {
                tool.name: properties["limit"]
                for tool in tools.tools
                if "limit" in (properties := tool.input_schema["properties"])
            }
            assert set(limits) == {
                "amc_get_firmware_defaults",
                "amc_get_steps",
                "amc_get_step_diffs",
                "amc_get_upload_preview",
                "amc_search_parameters",
            }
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
        async with Client(AmcMcpServer(TkMcpBridge(), frozenset(ToolKind), 0).sdk) as client:
            tools = await client.list_tools()
            catalog = {tool.name: tool for tool in tools.tools}
            assert "amc_analyze_bin_log" in catalog
            for name in (
                "amc_get_steps",
                "amc_get_step_diffs",
                "amc_get_param_info",
                "amc_get_firmware_defaults",
                "amc_get_upload_preview",
                "amc_ftp_list",
                "amc_get_fc_parameters",
                "amc_validate_current_step",
                "amc_validate_step",
            ):
                annotations = catalog[name].annotations
                assert annotations is not None
                assert annotations.read_only_hint
                assert not annotations.destructive_hint
                assert "editor_session_id" not in catalog[name].input_schema.get("required", [])
            for name, destructive in (
                ("amc_set_parameter_values", False),
                ("amc_delete_parameters", True),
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
    monkeypatch.setenv("WIN_PD_OVERRIDE_APPDATA", str(tmp_path))
    server = AmcMcpServer(TkMcpBridge(), frozenset(ToolKind), 0)
    server.start()
    try:
        unauthorized = httpx2.post(server.url, trust_env=False)
        assert unauthorized.status_code == 401
        assert server.url in unauthorized.text
        assert "token file" in unauthorized.text
        previous = read_token(server.port)
        server.regenerate_token()
        assert previous != read_token(server.port)
        assert httpx2.post(server.url, headers={"Authorization": "Bearer " + previous}, trust_env=False).status_code == 401
        assert read_token(server.port) not in unauthorized.text
        auth = {"Authorization": "Bearer " + read_token(server.port)}
        for headers in ({"Host": "foreign.invalid"}, {"Origin": "https://foreign.invalid"}):
            assert httpx2.post(server.url, headers={**auth, **headers}, trust_env=False).status_code == 403
        requests: list[dict[str, object]] = [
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


def test_parameter_editor_can_set_a_port_already_assigned_to_another_component(services: EditorOperations) -> None:
    """GIVEN telemetry uses SERIAL1 WHEN a GNSS edit selects the same port THEN the parameter editor can stage it."""
    change = ComponentChange(path=["GNSS Receiver", "FC Connection", "Type"], value="SERIAL1")
    assert services.editor.get_vehicle_components()["Telemetry"]["FC Connection"]["Type"] == "SERIAL1"

    result = services.amc_set_vehicle_component_values(STEP, [change])

    assert result["ok"]
    assert services.editor.get_vehicle_components()["GNSS Receiver"]["FC Connection"]["Type"] == "SERIAL1"


@pytest.mark.parametrize("outcome", ["occupied", "cancelled", "cancelled_during_notice", "keep", "disable"])
def test_mcp_connection_change_protects_rows_and_honors_the_previous_port_choice(
    services: EditorOperations, project_files: LocalFilesystem, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    """Apply a telemetry move through the bound editor, including its prompts and final request check."""
    editor = services.editor
    editor.fc_parameters.update(SERIAL1_PROTOCOL=2, SERIAL1_BAUD=57, SERIAL2_PROTOCOL=0, SERIAL2_BAUD=115)
    if outcome == "occupied":
        project_files.file_parameters[STEP]["SERIAL2_BAUD"] = Par(115, "Independent setting")
    editor.rebuild_current_step_parameters()
    editor.set_change_reason("SERIAL1_BAUD", "Bench measurement")
    window = MagicMock(
        parameter_editor=editor, gui_complexity="normal", editor_workflow_active=False, controller_reader_busy=False
    )
    window.navigation_lock.locked = False
    window._connection_change_prompt_active = False  # pylint: disable=protected-access
    window.apply_component_changes.side_effect = MethodType(ParameterEditorWindow.apply_component_changes, window)
    monkeypatch.setattr(ProgramSettings, "get_setting", lambda _key: True)
    session = EditorSession(window)
    request = _request(
        "amc_set_vehicle_component_values",
        {
            "expected_step": STEP,
            "editor_session_id": session.session_id,
            "changes": [ComponentChange(path=["Telemetry", "FC Connection", "Type"], value="SERIAL2")],
            "save": outcome == "cancelled_during_notice",
        },
    )

    def answer(title: str, _message: str) -> bool:
        if title == _("Disable previous serial port?"):
            if outcome == "cancelled":
                request.cancelled.set()
            return outcome == "disable"
        return True

    window.ui.ask_yesno.side_effect = answer
    if outcome == "cancelled_during_notice":
        window.ui.show_info.side_effect = lambda *_args: request.cancelled.set()
        with pytest.raises(McpRequestError) as error:
            session.dispatch(request)
        assert error.value.code == "TIMEOUT"
        assert editor.get_vehicle_components()["Telemetry"]["FC Connection"]["Type"] == "SERIAL2"
        assert not (Path(project_files.vehicle_dir) / "vehicle_components.json").exists()
        window.refresh_current_step_table.assert_called_once()
    elif outcome in {"occupied", "cancelled"}:
        with pytest.raises(McpRequestError) as error:
            session.dispatch(request)
        assert error.value.code == ("USER_DECLINED" if outcome == "occupied" else "TIMEOUT")
        assert editor.get_vehicle_components()["Telemetry"]["FC Connection"]["Type"] == "SERIAL1"
        assert editor.current_step_parameters["SERIAL1_BAUD"].change_reason == "Bench measurement"
        if outcome == "occupied":
            assert editor.current_step_parameters["SERIAL2_BAUD"].get_new_value() == 115
            assert "SERIAL2_BAUD" in window.ui.show_warning.call_args.args[1]
    else:
        assert session.dispatch(request).data["ok"]
        assert editor.current_step_parameters["SERIAL2_BAUD"].change_reason == "Bench measurement"
        assert editor.current_step_parameters["SERIAL1_PROTOCOL"].get_new_value() == (-1 if outcome == "disable" else 2)
    assert not window._connection_change_prompt_active  # pylint: disable=protected-access


def test_component_batch_with_an_unknown_field_preserves_previous_values(services: EditorOperations) -> None:
    original = services.editor.get_vehicle_components()
    changes = [
        ComponentChange(path=["Frame", "Notes"], value="Bench setup"),
        ComponentChange(path=["Frame", "Unknown"], value="unknown"),
    ]
    with pytest.raises(McpRequestError) as error:
        services.amc_set_vehicle_component_values(STEP, changes)
    assert error.value.result.data["code"] == "COMPONENT_PATH_NOT_FOUND"
    assert services.editor.get_vehicle_components() == original
    assert isinstance(services.confirm, MagicMock)
    services.confirm.assert_not_called()


def test_log_summary_and_detail_are_available_for_a_binary_log(
    services: EditorOperations, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture = Path(__file__).parent / "fixtures" / "backend_log_80k.bin"
    log = tmp_path / "flight.bin"
    log.write_bytes(fixture.read_bytes())
    operations = _operations(services)
    monkeypatch.setattr(backend_log_analysis, "load_apm_pdef", MagicMock(return_value={}))
    result = operations.amc_analyze_bin_log(log.name, allow_vehicle_mismatch=True).data
    assert result["ok"]
    assert result["log"]["total_messages"] > 0
    assert result["data_availability"]
    assert result["analysis"]
    assert operations.amc_get_log_analysis_details(result["analysis"][0]["key"], analysis_id=result["analysis_id"]).data["ok"]


@pytest.mark.integration
@pytest.mark.sitl
def test_controller_parameter_and_file_round_trip_with_sitl(
    sitl_flight_controller: FlightController,
    tmp_path: Path,
    project_files: LocalFilesystem,
    tk_root: tk.Tk,
) -> None:
    editor = ParameterEditor(STEP, sitl_flight_controller, project_files)
    services = EditorOperations(
        editor, MagicMock(), "normal", apply_components=partial(editor.apply_component_changes, dialogs=MagicMock())
    )
    window = MagicMock(root=tk_root, parameter_editor=editor)
    window.reserve_operation.return_value = nullcontext(enter_result=True)
    services.refresh_live_parameters = partial(ParameterEditorWindow.refresh_live_parameters, window)
    read = services.amc_get_fc_parameters(names=["FRAME_TYPE"], source="live")
    assert read["parameters"]["FRAME_TYPE"]["value"] is not None
    local = tmp_path / "source.txt"
    local.write_bytes(b"AMC MCP round trip\n")
    # A fresh simulator may have no /APM directory yet.
    directory = f"/amc{uuid4().hex[:8]}"
    remote = directory + "/source.txt"
    operations = _operations(services)
    operations.amc_ftp_mkdir(directory)
    try:
        assert operations.amc_ftp_upload(local.name, remote).data["verified"]
        listing = operations.amc_ftp_list(directory).data
        assert any(entry["remote_path"] == remote for entry in listing["entries"]), listing
        downloaded = operations.amc_ftp_download([remote]).data["files"][0]
        assert downloaded["verified"]
        assert Path(downloaded["local_path"]).read_bytes() == local.read_bytes()
    finally:
        try:
            operations.amc_ftp_delete(remote)
        finally:
            operations.amc_ftp_delete(directory, is_directory=True)


def test_component_edit_is_visible_in_project_after_confirmation(services: EditorOperations) -> None:
    change = ComponentChange(path=["Frame", "Notes"], value="Bench setup")
    result = services.amc_set_vehicle_component_values(STEP, [change])
    assert result["ok"]
    assert services.amc_get_vehicle_components("Frame")["components"]["Frame"]["Notes"] == "Bench setup"
    question = _("Apply these component changes in step {step} without saving them to disk?").format(step=STEP)
    assert isinstance(services.confirm, MagicMock)
    assert services.confirm.call_args.args[1].startswith(question)


@pytest.mark.parametrize("fail_write", [False, True], ids=["saved", "write-failed"])
@pytest.mark.parametrize("notes", ["Bench setup", "2026"])
def test_component_save_result_matches_disk(
    services: EditorOperations, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fail_write: bool, notes: str
) -> None:
    """The confirmation describes immediate persistence and the result reflects the actual write."""
    if fail_write:
        monkeypatch.setattr(
            "ardupilot_methodic_configurator.backend_filesystem_json_with_schema.safe_write",
            MagicMock(side_effect=PermissionError("read-only project")),
        )
    change = ComponentChange(path=["Frame", "Notes"], value=notes)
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
        assert json.loads(path.read_text(encoding="utf-8"))["Components"]["Frame"]["Notes"] == notes


def test_battery_chemistry_confirmation_includes_the_final_voltage_changes(
    services: EditorOperations, monkeypatch: pytest.MonkeyPatch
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
    services: EditorOperations, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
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
def test_dshot_telemetry_edits_use_the_proposed_control_connection(services: EditorOperations) -> None:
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
    services: EditorOperations, field: str, value: str
) -> None:
    """GIVEN mirrored CAN telemetry WHEN a batch edits it directly THEN nothing is confirmed or applied."""
    original = services.editor.get_vehicle_components()
    changes = [
        ComponentChange(path=["Frame", "Notes"], value="Bench setup"),
        ComponentChange(path=["ESC", "ESC->FC Telemetry", field], value=value),
    ]

    with pytest.raises(McpRequestError) as error:
        services.amc_set_vehicle_component_values(STEP, changes)

    assert error.value.result.data["code"] == "PARAMETER_NOT_EDITABLE"
    assert isinstance(services.confirm, MagicMock)
    services.confirm.assert_not_called()
    assert services.editor.get_vehicle_components() == original


def test_project_overview_detects_single_bit_changes(services: EditorOperations, project_files: LocalFilesystem) -> None:
    """GIVEN a saved bitmask WHEN one bit differs THEN the project overview lists the parameter."""
    saved = "08_example.param"
    project_files.configuration_steps[saved] = {}
    project_files.file_parameters[saved] = ParDict({"LOG_BITMASK": Par(145119)})
    project_files.param_default_dict = ParDict({"LOG_BITMASK": Par(145120)})
    project_files.doc_dict["LOG_BITMASK"] = {"Bitmask": {0: "Example"}}
    services.editor.fc_parameters["LOG_BITMASK"] = 145118

    overview = services.amc_get_project_overview()
    assert overview["steps"][1]["different_from_fc"] == ["LOG_BITMASK"]
    assert "LOG_BITMASK" in overview["fc_params_missing_or_different_in_project"]


def test_provenance_keeps_literal_override_comments(services: EditorOperations, project_files: LocalFilesystem) -> None:
    """GIVEN a regular row WHEN its comment starts with the override marker THEN the comment remains intact."""
    comment = "@manual_override ordinary note"
    project_files.file_parameters[STEP]["EXAMPLE"] = Par(1, comment)

    row = services.amc_get_parameter_provenance(["EXAMPLE"])["parameters"][0]["set_in_steps"][0]

    assert not row["manual_override"]
    assert row["change_reason"] == comment


def test_validation_and_provenance_preserve_staged_values(services: EditorOperations) -> None:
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
    services: EditorOperations, tk_root: tk.Tk, monkeypatch: pytest.MonkeyPatch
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
    session = EditorSession(window)

    def confirm(*_args: str) -> bool:
        services.editor.current_file = "08_other.param"
        return True

    window.ui.ask_yesno.side_effect = confirm
    arguments = {"expected_step": STEP, "editor_session_id": session.session_id, "names": ["EXAMPLE"]}
    with pytest.raises(McpRequestError) as error:
        session.dispatch(_request("amc_delete_parameters", arguments))
    assert error.value.code == "STEP_CHANGED"
    assert "EXAMPLE" in services.editor.current_step_parameters
    window.main_frame.destroy()


@pytest.mark.parametrize("confirm_answer", [True, False])
def test_cancelled_value_batch_keeps_only_edits_applied_before_confirmation(
    services: EditorOperations, tk_root: tk.Tk, monkeypatch: pytest.MonkeyPatch, confirm_answer: bool
) -> None:
    window = MagicMock()
    window.root = tk_root
    window.main_frame = ttk.Frame(tk_root)
    window.parameter_editor = services.editor
    window.navigation_lock = NavigationLock()
    window.editor_workflow_active = False
    window.controller_reader_busy = False
    monkeypatch.setattr(ProgramSettings, "get_setting", lambda key: key == "mcp_confirmations/out_of_range")
    session = EditorSession(window)
    request = _request(
        "amc_set_parameter_values",
        {
            "expected_step": STEP,
            "editor_session_id": session.session_id,
            "changes": [
                ValueChange(name="EXAMPLE", value=2),
                ValueChange(name="EXAMPLE", value=7, allow_out_of_range=True),
                ValueChange(name="EXAMPLE", value=3),
            ],
        },
    )

    def cancel(*_args: str) -> bool:
        request.cancelled.set()
        return confirm_answer

    window.ui.ask_yesno.side_effect = cancel
    try:
        result = session.dispatch(request).data
    finally:
        window.main_frame.destroy()

    assert not result["ok"]
    assert result["code"] == "TIMEOUT"
    assert [item["status"] for item in result["results"]] == ["updated"]
    assert services.editor.current_step_parameters["EXAMPLE"].get_new_value() == 2
    window.refresh_current_step_table.assert_called_once()


@pytest.fixture(params=[False, True], ids=["known-parameter", "new-parameter"])
def live_read_editor(
    services: EditorOperations, project_files: LocalFilesystem, request: pytest.FixtureRequest
) -> ParameterEditor:
    """Prepare a saved row whose controller value may still need discovery."""
    project_files.file_parameters[STEP] = ParDict({"EXAMPLE": Par(1)})
    editor = services.editor
    if request.param:
        editor.fc_parameters.clear()
        editor.current_step_parameters["EXAMPLE"].set_fc_value(None)
    return editor


def _stop_during_live_read(
    session: EditorSession, window: MagicMock, request: Request, monkeypatch: pytest.MonkeyPatch
) -> None:
    tk_root = window.root
    bridge = TkMcpBridge()
    bridge.server = MagicMock()
    monkeypatch.setattr("ardupilot_methodic_configurator.frontend_tkinter_mcp_bridge.read_token", lambda _port: "test")
    bridge.server.port = 1234
    bridge.server.url = "http://localhost"
    stale_dialog = tk.Toplevel(tk_root)
    try:
        existing = set(tk_root.winfo_children())
        bridge._show_connection(session)  # pylint: disable=protected-access
        dialog = next(child for child in tk_root.winfo_children() if isinstance(child, tk.Toplevel) and child not in existing)
        stop = next(b for b in dialog.winfo_children() if isinstance(b, ttk.Button) and b["text"] == _("Stop MCP server"))
        request.arguments["names"].append("SECOND")
        request.progress = lambda *_args: stop.invoke()
        bridge._queue.put_nowait(request)  # pylint: disable=protected-access
        bridge._poll(tk_root, session.dispatch)  # pylint: disable=protected-access
        assert request.cancelled.is_set()
        assert request.result.result().data["code"] == "TIMEOUT"
        window.parameter_editor.flight_controller.fetch_param.assert_called_once_with("EXAMPLE", timeout=5)
    finally:
        stale_dialog.destroy()
    bridge.server.stop.assert_called_once()


@pytest.mark.parametrize(("count", "code"), [(1, "BUSY"), (51, "LIMIT_EXCEEDED")])
def test_refused_live_read_leaves_the_editor_untouched(services: EditorOperations, count: int, code: str) -> None:
    """
    Keep the editor unchanged when a live batch cannot start.

    GIVEN: The controller reservation is unavailable
    WHEN: A client requests a live batch within or beyond the supported size
    THEN: The tool reports the appropriate error without reading or repainting
    """
    window = MagicMock(parameter_editor=services.editor)
    window.reserve_operation.return_value = nullcontext(enter_result=False)
    services.refresh_live_parameters = partial(ParameterEditorWindow.refresh_live_parameters, window)

    with pytest.raises(McpRequestError) as error:
        services.amc_get_fc_parameters(names=[f"P{i}" for i in range(count)], source="live")

    assert error.value.code == code
    controller = services.editor.flight_controller
    assert isinstance(controller, MagicMock)
    controller.fetch_param.assert_not_called()
    window.commit_focused_parameter_edit.assert_not_called()
    window.refresh_current_step_table.assert_not_called()


@pytest.mark.parametrize("outcome", ["success", "interrupted", "stopped"])
def test_live_read_commits_text_entered_during_the_read_before_rebuilding_the_table(
    live_read_editor: ParameterEditor,
    tk_root: tk.Tk,
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
) -> None:
    editor = live_read_editor
    window = MagicMock(
        root=tk_root,
        main_frame=ttk.Frame(tk_root),
        parameter_editor=editor,
        navigation_lock=NavigationLock(),
        editor_workflow_active=False,
        controller_reader_busy=False,
        current_plugin=None,
        _connection_recovery=None,
        _close_pending=False,
        _log_analysis_running=False,
    )
    parameter = editor.current_step_parameters["EXAMPLE"]
    entry = ttk.Entry(window.main_frame)
    tk_root.deiconify()
    window.main_frame.pack()
    entry.pack()
    tk_root.update()
    entry.bind("<FocusOut>", lambda _event: parameter.set_change_reason(entry.get()))
    window.parameter_editor_table.view_port.focus_get.return_value = entry
    window.commit_focused_parameter_edit.side_effect = MethodType(ParameterEditorWindow.commit_focused_parameter_edit, window)
    window._commit_focused_parameter_edit.side_effect = MethodType(  # pylint: disable=protected-access
        ParameterEditorWindow._commit_focused_parameter_edit,  # pylint: disable=protected-access
        window,
    )
    window.parameter_editor_table.canvas.yview.return_value = (0.25, 0.75)
    window.refresh_current_step_table.side_effect = MethodType(ParameterEditorWindow.refresh_current_step_table, window)
    window.refresh_live_parameters.side_effect = MethodType(ParameterEditorWindow.refresh_live_parameters, window)

    window._connection_reader_busy.return_value = False  # pylint: disable=protected-access
    window.reserve_operation.side_effect = MethodType(ParameterEditorWindow.reserve_operation, window)

    def run_worker(_window: object, work: Callable[[], object]) -> object:
        assert window.navigation_lock.locked
        entry.insert(0, "Bench measurement")
        return work()

    def repaint() -> None:
        assert window.navigation_lock.locked
        entry.destroy()

    window.repopulate_parameter_table_without_skipping.side_effect = repaint
    controller = editor.flight_controller
    assert isinstance(controller, MagicMock)
    controller.fetch_param.return_value = 2.0
    monkeypatch.setattr("ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.run_tk_worker", run_worker)
    monkeypatch.setattr(ProgramSettings, "get_setting", lambda _key: False)
    session = EditorSession(window)
    try:
        request = _request("amc_get_fc_parameters", {"names": ["EXAMPLE"], "source": "live"})
        if outcome == "stopped":
            _stop_during_live_read(session, window, request, monkeypatch)
        elif outcome == "interrupted":
            request.arguments["names"].append("SECOND")
            request.progress = lambda *_: request.cancelled.set()
            with pytest.raises(McpRequestError) as error:
                session.dispatch(request)
            assert error.value.result.data["code"] == "TIMEOUT"
        else:
            assert session.dispatch(request).data["ok"]
        assert editor.current_step_parameters["EXAMPLE"].is_different_from_fc
        assert editor.current_step_parameters["EXAMPLE"].change_reason == "Bench measurement"
        window.repopulate_parameter_table_without_skipping.assert_called_once()
        window.parameter_editor_table.scroll_to_position.assert_called_once_with(0.25)
        assert not window.navigation_lock.locked
    finally:
        window.main_frame.destroy()


@pytest.mark.parametrize("dialog_number", [1, 2, 3], ids=["change-connection", "disable-previous-port", "rename"])
def test_mcp_cannot_edit_during_gui_connection_confirmation(
    services: EditorOperations, dialog_number: int, monkeypatch: pytest.MonkeyPatch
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
    window.root.grab_current.return_value = None
    change = ConnectionChange("SERIAL1", "SERIAL2", True, (), PreviousSerialPort(Par(1), True))  # noqa: FBT003
    monkeypatch.setattr(services.editor, "preview_connection_change", lambda _components: change)
    monkeypatch.setattr(services.editor, "update_vehicle_components", lambda _components: True)
    name = "SERIAL1_PROTOCOL"
    services.editor.current_step_parameters[name] = ArduPilotParameter(name, Par(1), {}, fc_value=1)
    monkeypatch.setattr("ardupilot_methodic_configurator.frontend_tkinter_mcp_bridge.ttk.Button", MagicMock())
    session = EditorSession(window)
    request = _request(
        "amc_set_parameter_values",
        {
            "expected_step": STEP,
            "editor_session_id": session.session_id,
            "changes": [ValueChange(name=name, value=2)],
        },
    )
    count = 0

    def confirm(*_args: str) -> bool:
        nonlocal count
        count += 1
        if count == dialog_number:
            with pytest.raises(McpRequestError) as error:
                session.dispatch(request)
            assert error.value.result.data["code"] == "BUSY"
        return True

    window.ui.ask_yesno.side_effect = confirm
    monkeypatch.setattr(services.editor, "rebuild_current_step_parameters", lambda: ([], [("Step", "Updated")]))
    monkeypatch.setattr(services.editor, "retire_serial_protocol", MagicMock(return_value=True))
    window.ui.show_info.side_effect = confirm
    ParameterEditorWindow.apply_component_changes(window, {})

    assert count == 3
    assert not window.editor_workflow_active
    assert services.editor.current_step_parameters[name].get_new_value() == 1


def test_same_step_navigation_leaves_save_prompt_for_next_step() -> None:
    """GIVEN repeated navigation WHEN only the second request changes steps THEN only that request offers to save."""
    navigation = StepNavigation()
    save = MagicMock()
    ask = MagicMock()
    navigation.change(StepChange(STEP), save=save, ask_confirmation=ask, switch=None)
    save.assert_not_called()

    navigation.change(StepChange("08_other.param"), save=save, ask_confirmation=ask, switch=lambda step: (step.filename, True))
    save.assert_called_once_with(ask)


@pytest.mark.parametrize("gui_complexity", ["normal", "simple"])
def test_edits_made_after_a_jump_back_get_their_own_save_prompt(
    services: EditorOperations, project_files: LocalFilesystem, monkeypatch: pytest.MonkeyPatch, gui_complexity: str
) -> None:
    """GIVEN a save and jump back to the same step WHEN a fresh edit is made THEN the user can save it immediately."""
    earlier = "06_earlier.param"
    project_files.configuration_steps[STEP] = {}
    project_files.file_parameters[STEP] = ParDict({"EXAMPLE": Par(1)})
    project_files.file_parameters[earlier] = ParDict()
    editor = services.editor
    editor.rebuild_current_step_parameters()
    monkeypatch.setattr(project_files, "jump_possible", lambda _filename, _variables, _files: {STEP: "Jump back?"})
    monkeypatch.setattr(editor, "open_documentation_in_browser", MagicMock())
    monkeypatch.setattr("ardupilot_methodic_configurator.data_model_parameter_editor.time", lambda: 100.0)
    editor.set_change_reason("EXAMPLE", "First measurement")
    ask = MagicMock(return_value=True)
    assert editor.handle_write_changes_workflow(annotate_params_into_files=False, ask_user_confirmation=ask)

    jump = partial(
        editor.handle_param_file_change_workflow,
        selected_file=earlier,
        forced=False,
        gui_complexity=gui_complexity,
        auto_open_documentation=False,
        handle_imu_temp_cal=MagicMock(),
        handle_copy_fc_values=MagicMock(),
        handle_upload_file=MagicMock(),
        ask_confirmation=ask,
        show_error=MagicMock(),
        show_info=MagicMock(),
    )
    with pytest.raises(TimeoutError):
        jump(before_switch=MagicMock(side_effect=TimeoutError))
    editor.set_change_reason("EXAMPLE", "After cancellation")
    assert editor.handle_write_changes_workflow(annotate_params_into_files=False, ask_user_confirmation=ask)

    loaded, _ = jump()
    assert loaded == STEP
    editor.set_change_reason("EXAMPLE", "Second measurement")
    ask.reset_mock()

    assert editor.handle_write_changes_workflow(annotate_params_into_files=False, ask_user_confirmation=ask)
    ask.assert_called_once()
    assert ParDict.from_file(str(Path(project_files.vehicle_dir) / STEP))["EXAMPLE"].comment == "Second measurement"


@pytest.mark.parametrize("cancel_during", ["save", "jump"])
def test_cancelled_navigation_keeps_current_step_and_does_not_save(
    services: EditorOperations,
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

    session = EditorSession(window)
    request = _request(
        "amc_navigate",
        {
            "expected_step": STEP,
            "editor_session_id": session.session_id,
            "target": "step",
            "step": destination,
        },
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
        monkeypatch.setattr(
            project_files, "jump_possible", lambda _filename, _variables, _files: {destination: "Continue to the next step?"}
        )

    try:
        with pytest.raises(McpRequestError) as error:
            session.dispatch(request)
    finally:
        window.main_frame.destroy()

    window.ui.ask_yesno.assert_called_once()
    assert error.value.result.data["code"] == "TIMEOUT"
    assert editor.current_file == STEP
    assert step_file.read_bytes() == original
    if cancel_during == "save":
        assert editor.current_step_parameters["EXAMPLE"].get_new_value() == 2
        window.file_selection_combobox.set.assert_not_called()
    else:
        window.file_selection_combobox.set.assert_called_with(STEP)


def test_sdk_rejects_stale_session_edits_even_when_step_names_match(services: EditorOperations, tk_root: tk.Tk) -> None:
    """GIVEN a replaced editor on the same step WHEN an old edit arrives THEN only a fresh edit applies."""
    bridge = TkMcpBridge()
    first_window, second_window = MagicMock(), MagicMock()
    for window in (first_window, second_window):
        window.root = tk_root
        window.main_frame = ttk.Frame(tk_root)
        window.parameter_presence_check_is_pending_for_current_file.return_value = window is first_window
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
        async with Client(AmcMcpServer(bridge, frozenset(ToolKind), 0).sdk) as client:
            first = (await client.call_tool("amc_get_current_step", {})).structured_content
            bindings.close()
            bindings.enter_context(EDITOR_MCP.bind(bridge, second_window, lambda: editor_context(services.editor)))
            current = (await client.call_tool("amc_get_current_step", {})).structured_content
            assert first["presence_check_pending"]
            assert not current["presence_check_pending"]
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
        bindings.enter_context(EDITOR_MCP.bind(bridge, first_window, lambda: editor_context(services.editor)))
        pump = asyncio.create_task(pump_tk())
        try:
            await edit()
        finally:
            pump.cancel()
            await asyncio.gather(pump, return_exceptions=True)
            for window in (first_window, second_window):
                window.main_frame.destroy()

    with ExitStack() as bindings:
        asyncio.run(run())


def test_stdio_sdk_client_receives_live_read_progress(
    services: EditorOperations, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_env = dict.fromkeys(("XDG_CONFIG_HOME", "WIN_PD_OVERRIDE_APPDATA"), str(tmp_path))
    for key, value in config_env.items():
        monkeypatch.setenv(key, value)
    assert isinstance(services.editor.flight_controller, MagicMock)
    services.editor.flight_controller.fetch_param.return_value = 2.0
    bridge = MagicMock()

    async def dispatch(tool: Tool, arguments: dict, progress: Callable[[int, int], None]) -> WireResult:
        services.refresh_live_parameters = _bind_live_refresh(services.editor, progress=progress)
        return await asyncio.to_thread(tool.invoke, services, arguments)

    bridge.call = dispatch
    server = AmcMcpServer(bridge, frozenset(ToolKind), 0)
    server.start()
    updates = []

    async def on_progress(progress: float, total: float | None, message: str | None) -> None:
        del message
        updates.append((progress, total))

    async def read_parameter() -> None:
        command = StdioServerParameters(
            command=sys.executable,
            args=["-m", "ardupilot_methodic_configurator", "--mcp-stdio-proxy", "--mcp-port", str(server.port)],
            env=config_env,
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


def test_upload_reports_a_failed_crc_check_as_an_error(services: EditorOperations, tmp_path: Path) -> None:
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
        _operations(services).amc_ftp_upload("source.txt", "/source.txt")

    assert error.value.result.data["code"] == "REMOTE_ERROR"
    assert error.value.result.data["details"] == {"remote_path": "/source.txt", "uploaded": True, "verified": False}


def test_component_voltage_edit_uses_existing_battery_chemistry(services: EditorOperations) -> None:
    change = ComponentChange(path=["Battery", "Specifications", "Volt per cell min"], value=2.9)
    original_components = services.editor.get_vehicle_components()
    confirm = services.confirm
    assert isinstance(confirm, MagicMock)

    with pytest.raises(McpRequestError) as error:
        services.amc_set_vehicle_component_values(STEP, [change])

    assert error.value.result.data["code"] == "INVALID_VALUE"
    assert "Lipo" in str(error.value.result.data["details"])
    confirm.assert_not_called()
    assert services.editor.get_vehicle_components() == original_components


def test_component_capacity_change_rebuilds_battery_step_and_preserves_pending_reason(
    services: EditorOperations, project_files: LocalFilesystem
) -> None:
    step = "10_battery.param"
    project_files.file_parameters[step] = ParDict({"BATT_CAPACITY": Par(5000), "EXAMPLE": Par(1)})
    editor = services.editor
    editor.current_file = step
    editor.rebuild_current_step_parameters()
    editor.set_change_reason("EXAMPLE", "Bench measurement")
    change = ComponentChange(path=["Battery", "Specifications", "Capacity mAh"], value=6000)
    result = services.amc_set_vehicle_component_values(step, [change])
    assert result["derived_parameters"]["BATT_CAPACITY"] == 6000
    assert editor.current_step_parameters["BATT_CAPACITY"].get_new_value() == 6000
    assert editor.current_step_parameters["EXAMPLE"].change_reason == "Bench measurement"


@pytest.mark.parametrize(
    ("name", "old", "new"), [("ATC_ACC_R_MAX", 1100, 1200), ("SERIAL7_BAUD", 115200, 921600), ("Q_PLT_Y_RATE_TC", 0.25, 0.3)]
)
def test_numeric_presets_allow_intermediate_values(services: EditorOperations, name: str, old: float, new: float) -> None:
    metadata = {"min": 0, "max": 1000000, "values": {"0": "Default", "1": "Low"}}
    services.editor.current_step_parameters = {name: ArduPilotParameter(name, Par(old), metadata)}
    result = services.amc_set_parameter_values(STEP, [ValueChange(name=name, value=new)])
    assert result["results"][0]["status"] == "updated"
    assert not any(i["code"] == "VALUE_NOT_IN_CHOICES" for i in services.amc_validate_step(STEP)["issues"])


@pytest.mark.parametrize("value", [921600, "921600"])
def test_numeric_baud_preset_keeps_literal_rate(services: EditorOperations, value: int | str) -> None:
    """A full baud rate is a literal even when it also labels a shorthand code."""
    name = "SERIAL7_BAUD"
    templates = Path(__file__).resolve().parents[1] / "ardupilot_methodic_configurator" / "vehicle_templates"
    xml = ElementTree.parse(templates / "ArduCopter" / "Chimera7" / "apm.pdef.xml")
    choices = {v.attrib["code"]: v.text for v in xml.findall(f".//param[@name='{name}']/values/value")}
    assert choices["921"] == "921600"
    row = ArduPilotParameter(name, Par(921), {"values": choices})
    services.editor.current_step_parameters = {name: row}
    assert not row.is_multiple_choice

    result = services.amc_set_parameter_values(STEP, [ValueChange(name=name, value=value)])

    assert result["results"][0]["status"] == "updated"
    assert row.get_new_value() == 921600


def test_unknown_enum_current_value_allows_numeric_entry(services: EditorOperations) -> None:
    row = ArduPilotParameter("EXAMPLE", Par(3), services.editor.get_parameter_metadata("EXAMPLE"))
    services.editor.current_step_parameters["EXAMPLE"] = row
    assert not row.is_multiple_choice
    services.amc_set_parameter_values(STEP, [ValueChange(name="EXAMPLE", value=4)])
    assert row.get_new_value() == 4


def test_duplicate_choice_label_requires_numeric_code(services: EditorOperations) -> None:
    name = "RNGFND1_TYPE"
    row = ArduPilotParameter(name, Par(22), {"values": {"5": "PWM", "22": "PWM"}})
    services.editor.current_step_parameters = {name: row}
    result = services.amc_set_parameter_values(STEP, [ValueChange(name=name, value="pwm")])
    assert result["results"][0]["code"] == "INVALID_VALUE"
    assert row.get_new_value() == 22


@pytest.mark.parametrize("controller_value", [1, 2])
def test_readding_with_a_different_value_needs_a_new_reason(
    services: EditorOperations, project_files: LocalFilesystem, controller_value: int
) -> None:
    project_files.file_parameters[STEP] = ParDict({"EXAMPLE": Par(2, "Reason for 2")})
    editor = services.editor
    editor.fc_parameters["EXAMPLE"] = controller_value
    editor.rebuild_current_step_parameters()
    editor.delete_parameter_from_current_file("EXAMPLE")
    result = services.amc_add_parameters(STEP, ["EXAMPLE"], values={"EXAMPLE": 1})
    assert result["results"][0]["status"] == "updated"
    editor.rebuild_current_step_parameters()
    assert editor.has_unsaved_changes()
    assert not editor.current_step_parameters["EXAMPLE"].change_reason
    assert editor.handle_write_changes_workflow(
        annotate_params_into_files=False, ask_user_confirmation=MagicMock(return_value=True)
    )
    assert ParDict.from_file(str(Path(project_files.vehicle_dir) / STEP))["EXAMPLE"].value == 1


def test_readding_a_row_removed_by_a_rule_saves_only_the_new_edit(
    services: EditorOperations, project_files: LocalFilesystem
) -> None:
    """
    Preserve the new edit on a row restored by the user.

    GIVEN: A step rule temporarily removes a row with an unsaved edit.
    WHEN: The user adds it again with a different value and reason, then rebuilds and saves the step.
    THEN: The file contains the new value and reason.
    """
    editor = services.editor
    project_files.configuration_steps[STEP] = {"delete_parameters": {"EXAMPLE": {"if": "fc_parameters['EXAMPLE'] == 2"}}}
    project_files.file_parameters[STEP] = ParDict({"EXAMPLE": Par(1)})
    project_files.doc_dict["EXAMPLE"] = {"min": 0, "max": 5}
    editor.rebuild_current_step_parameters()
    result = services.amc_set_parameter_values(STEP, [ValueChange(name="EXAMPLE", value=3, change_reason="Old edit")])
    assert result["results"][0]["status"] == "updated"
    editor.fc_parameters["EXAMPLE"] = 2
    editor.rebuild_current_step_parameters()
    assert "EXAMPLE" not in editor.current_step_parameters

    result = services.amc_add_parameters(STEP, ["EXAMPLE"], values={"EXAMPLE": 4}, change_reasons={"EXAMPLE": "New edit"})
    assert result["results"][0]["status"] == "updated", result
    editor.rebuild_current_step_parameters()
    assert editor.handle_write_changes_workflow(
        annotate_params_into_files=False, ask_user_confirmation=MagicMock(return_value=True)
    )

    saved = ParDict.from_file(str(Path(project_files.vehicle_dir) / STEP))["EXAMPLE"]
    assert saved.value == 4
    assert saved.comment == "New edit"


def test_reenabling_a_saved_override_on_a_readded_row_survives_rebuild(
    services: EditorOperations, project_files: LocalFilesystem
) -> None:
    """GIVEN a re-added forced row, WHEN the user restores its saved override, THEN it stays active after a rebuild."""
    editor = services.editor
    project_files.configuration_steps[STEP] = {
        "forced_parameters": {"EXAMPLE": {"New Value": "1", "Change Reason": "Step rule"}}
    }
    saved = Par(2, "@manual_override Bench measurement")
    project_files.file_parameters[STEP] = ParDict({"EXAMPLE": saved})
    editor.rebuild_current_step_parameters()
    editor.delete_parameter_from_current_file("EXAMPLE")
    assert services.amc_add_parameters(STEP, ["EXAMPLE"])["results"][0]["status"] == "updated"
    editor.rebuild_current_step_parameters()
    assert not editor.current_step_parameters["EXAMPLE"].is_manual_override

    assert services.amc_set_manual_override(STEP, {"EXAMPLE": True})["results"][0]["status"] == "updated"
    assert not editor.current_step_parameters["EXAMPLE"].is_dirty
    editor.rebuild_current_step_parameters()

    row = editor.current_step_parameters["EXAMPLE"]
    assert row.is_manual_override
    assert row.get_new_value() == saved.value
    assert row.change_reason_for_file == saved.comment


@pytest.mark.parametrize(
    "scenario", ["original", "re-added", "saved_override", "new_override", "cache_refreshed", "reconnect"]
)
def test_changed_cached_hover_recalculates_step(
    services: EditorOperations, project_files: LocalFilesystem, scenario: str
) -> None:
    editor = services.editor
    step = "28_throttle_controller.param"
    name = "MOT_THST_HOVER"
    components = project_files.vehicle_components_fs.data
    assert components is not None
    components["Components"]["Flight Controller"]["Firmware"]["Version"] = "4.6.3"
    saved = Par(0.25, "@manual_override measured at 0.25") if scenario == "saved_override" else Par(0.2)
    project_files.file_parameters[step] = ParDict({name: saved, "PSC_ACCZ_I": Par(0.4), "PSC_ACCZ_P": Par(0.2)})
    editor.current_file = step
    editor.fc_parameters.update(MOT_THST_HOVER=0.2, PSC_ACCZ_I=0.4, PSC_ACCZ_P=0.2, MOT_BAT_VOLT_MAX=16.8)
    editor.rebuild_current_step_parameters()
    if scenario not in {"original", "cache_refreshed", "reconnect"}:
        editor.delete_parameter_from_current_file(name)
        assert services.amc_add_parameters(step, [name])["results"][0]["status"] == "updated"
        row = editor.current_step_parameters[name]
        assert not row.is_manual_override
        assert "measured at 0.25" not in row.change_reason_for_file
        if scenario == "new_override":
            editor.set_manual_override(name, enabled=True)
            editor.update_parameter_value(name, "0.35")
            editor.set_change_reason(name, "New measurement")
    controller = editor.flight_controller
    assert isinstance(controller, MagicMock)

    def fetch(parameter: str, *, timeout: int) -> float:
        assert timeout == 5
        editor.fc_parameters[parameter] = 0.3
        return 0.3

    controller.fetch_param.side_effect = fetch
    if scenario in {"cache_refreshed", "reconnect"}:
        editor.fc_parameters[name] = 0.3
    if scenario == "reconnect":
        controller.parameter_download_complete = True
        editor.reconcile_fc_parameter_snapshot()
    else:
        services.amc_get_fc_parameters(names=[name], source="live")
    preview = {p["name"]: p["value"] for p in services.amc_get_upload_preview()["parameters"]}
    row = editor.current_step_parameters[name]
    if scenario == "new_override":
        assert preview[name] == pytest.approx(0.35)
        assert row.change_reason_for_file == "@manual_override New measurement"
        result = services.amc_set_manual_override(step, {name: False})
        assert result["results"][0]["status"] == "updated"
        editor.rebuild_current_step_parameters()
        row = editor.current_step_parameters[name]
    else:
        assert name not in preview
    assert row.get_new_value() == pytest.approx(0.3)
    assert not row.is_manual_override
    assert preview["PSC_ACCZ_I"] == pytest.approx(0.6)
    assert preview["PSC_ACCZ_P"] == pytest.approx(0.3)


@pytest.mark.parametrize("added_again", [False, True])
def test_override_survives_temporary_rule_release(
    services: EditorOperations, project_files: LocalFilesystem, *, added_again: bool
) -> None:
    """GIVEN a manual override, WHEN live reads release and restore its rule, THEN the latest edit survives."""
    editor = services.editor
    step = "26_motor_notch_logging.param"
    name = "MOT_HOVER_LEARN"
    project_files.file_parameters[step] = ParDict({name: Par(0)})
    editor.current_file = step
    editor.fc_parameters.update(MOT_HOVER_LEARN=0, MOT_THST_HOVER=0.2)
    editor.rebuild_current_step_parameters()
    if added_again:
        editor.delete_parameter_from_current_file(name)
        services.amc_add_parameters(step, [name])
    editor.set_manual_override(name, enabled=True)
    editor.update_parameter_value(name, "1")
    editor.set_change_reason(name, "Measured")
    controller = editor.flight_controller
    assert isinstance(controller, MagicMock)
    controller.fetch_param.side_effect = [0.1, 0.1, 0.2]
    services.amc_get_fc_parameters(names=["MOT_THST_HOVER"], source="live")
    assert not editor.current_step_parameters[name].is_forced
    assert editor.current_step_parameters[name].change_reason == "Measured"
    editor.set_change_reason(name, "Updated")
    for _read in range(2):
        services.amc_get_fc_parameters(names=["MOT_THST_HOVER"], source="live")
    row = editor.current_step_parameters[name]
    assert row.is_forced
    assert row.is_manual_override
    assert row.get_new_value() == 1
    assert row.change_reason_for_file == "@manual_override Updated"


def test_numeric_choice_outside_range_confirms_once(services: EditorOperations) -> None:
    name = "RTL_CONE_SLOPE"
    row = ArduPilotParameter(name, Par(2), {"min": 0.5, "max": 10, "values": {"0": "Disabled", "1": "Default"}})
    services.editor.current_step_parameters = {name: row}
    services.amc_set_parameter_values(STEP, [ValueChange(name=name, value=0, allow_out_of_range=True)])
    assert row.get_new_value() == 0
    assert isinstance(services.confirm, MagicMock)
    services.confirm.assert_called_once()


@pytest.mark.parametrize("added_again", [False, True], ids=["existing", "re-added"])
@pytest.mark.parametrize("controller_value", [0, 1])
def test_conditional_hover_rule_releases_readded_row(
    services: EditorOperations, project_files: LocalFilesystem, controller_value: int, *, added_again: bool
) -> None:
    editor = services.editor
    step = "26_motor_notch_logging.param"
    name = "MOT_HOVER_LEARN"
    project_files.file_parameters[step] = ParDict({name: Par(0)})
    editor.current_file = step
    editor.fc_parameters.update(MOT_HOVER_LEARN=controller_value, MOT_THST_HOVER=0.1)
    editor.rebuild_current_step_parameters()
    if added_again:
        editor.delete_parameter_from_current_file(name)
        services.amc_add_parameters(step, [name], values={name: 1}, change_reasons={name: "Staged note"})
    else:
        services.amc_set_parameter_values(step, [ValueChange(name=name, value=1, change_reason="Staged note")])
    controller = editor.flight_controller
    assert isinstance(controller, MagicMock)
    controller.fetch_param.side_effect = [0.2, 0.1]
    services.amc_get_fc_parameters(names=["MOT_THST_HOVER"], source="live")
    assert editor.current_step_parameters[name].is_forced
    assert editor.current_step_parameters[name].get_new_value() == 2
    result = services.amc_set_manual_override(step, {name: False})
    assert result["results"][0]["status"] == "unchanged"
    services.amc_get_fc_parameters(names=["MOT_THST_HOVER"], source="live")
    row = editor.current_step_parameters[name]
    assert row.is_editable
    assert row.get_new_value() == 1
    assert row.change_reason == "Staged note"
    preview = {p["name"]: p["value"] for p in services.amc_get_upload_preview()["parameters"]}
    assert preview.get(name) == (1 if controller_value == 0 else None)


def test_readded_forced_row_becomes_editable_when_the_rule_stops(
    services: EditorOperations, project_files: LocalFilesystem
) -> None:
    """GIVEN a forced row in an otherwise empty file WHEN it is re-added and the rule stops THEN it becomes editable."""
    editor = services.editor
    name = "MOT_HOVER_LEARN"
    step = "26_motor_notch_logging.param"
    editor.current_file = step
    project_files.file_parameters[step] = ParDict()
    editor.fc_parameters.update(MOT_HOVER_LEARN=1, MOT_THST_HOVER=0.2)
    editor.rebuild_current_step_parameters()
    editor.delete_parameter_from_current_file(name)
    assert services.amc_add_parameters(step, [name])["results"][0]["status"] == "updated"
    assert editor.current_step_parameters[name].is_forced

    editor.fc_parameters["MOT_THST_HOVER"] = 0.1
    editor.rebuild_current_step_parameters()

    assert editor.current_step_parameters[name].is_editable
    assert editor.current_step_parameters[name].get_new_value() == 1


def test_upload_preview_uses_successful_control_surface_reads_after_timeout(
    services: EditorOperations, project_files: LocalFilesystem
) -> None:
    """GIVEN a changed endpoint, WHEN the next read times out, THEN the preview compares the staged value to the reply."""
    editor = services.editor
    controller = editor.flight_controller
    assert isinstance(controller, MagicMock)
    editor.fc_parameters["SERVO1_MIN"] = 1100
    project_files.configuration_steps[STEP] = {}
    project_files.file_parameters[STEP] = ParDict({"SERVO1_MIN": Par(1100)})
    editor.rebuild_current_step_parameters()
    model = ControlSurfaceSetupDataModel(controller, project_files, editor)

    def fetch(name: str) -> float:
        if name == "SERVO1_TRIM":
            raise TimeoutError
        editor.fc_parameters[name] = 1050
        return 1050

    controller.fetch_param.side_effect = fetch
    result = model.read_and_stage_parameters(["SERVO1_MIN", "SERVO1_TRIM"], "Checked endpoints")

    assert result.unread == ["SERVO1_TRIM"]
    assert not result.staged
    preview = {p["name"]: p for p in services.amc_get_upload_preview()["parameters"]}
    assert preview["SERVO1_MIN"]["value"] == 1100
    assert preview["SERVO1_MIN"]["fc_value"] == 1050


@pytest.mark.parametrize("readback", [0, 3], ids=["matches-rule", "different-value"])
def test_save_keeps_added_parameter_reason_after_upload_readback(
    services: EditorOperations, project_files: LocalFilesystem, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, readback: int
) -> None:
    """GIVEN an unsaved rule addition, WHEN readback auto-imports it, THEN keep the reason only for a matching value."""
    step = "04_imu_temperature_calibration_finish.param"
    name = "BRD_HEAT_LOWMGN"
    editor = services.editor
    editor.current_file = step
    project_files.file_parameters[step] = ParDict()
    project_files.param_default_dict[name] = Par(5)
    editor.fc_parameters[name] = 5
    editor.rebuild_current_step_parameters()
    reason = editor.current_step_parameters[name].change_reason
    assert reason
    clock = MagicMock(return_value=10)
    monkeypatch.setattr("ardupilot_methodic_configurator.data_model_parameter_editor.time", clock)
    assert not editor.handle_write_changes_workflow(
        annotate_params_into_files=False, ask_user_confirmation=MagicMock(return_value=False)
    )

    controller = editor.flight_controller
    assert isinstance(controller, MagicMock)
    controller.parameter_download_complete = True
    editor.fc_parameters[name] = readback
    controller.download_params.return_value = (editor.fc_parameters, {})
    editor.download_flight_controller_parameters()
    clock.return_value = 20
    assert editor.handle_write_changes_workflow(
        annotate_params_into_files=False, ask_user_confirmation=MagicMock(return_value=True)
    )

    saved = ParDict.from_file(str(tmp_path / step))[name]
    assert saved.value == readback
    assert saved.comment == (reason if readback == 0 else None)


def test_edited_auto_import_survives_when_controller_returns_to_default(
    services: EditorOperations, project_files: LocalFilesystem
) -> None:
    """GIVEN an edited auto-import WHEN the FC value returns to its default THEN the edit stays staged for saving."""
    project_files.configuration_steps[STEP] = {"autoimport_nondefault_regexp": ["^EXAMPLE$"]}
    project_files.file_parameters[STEP] = ParDict()
    project_files.param_default_dict["EXAMPLE"] = Par(1)
    editor = services.editor
    editor.fc_parameters["EXAMPLE"] = 2
    editor.rebuild_current_step_parameters()
    editor.set_change_reason("EXAMPLE", "Bench measurement")
    controller = editor.flight_controller
    assert isinstance(controller, MagicMock)
    controller.fetch_param.return_value = 1

    services.amc_get_fc_parameters(names=["EXAMPLE"], source="live")

    row = editor.current_step_parameters["EXAMPLE"]
    assert row.change_reason == "Bench measurement"
    assert row.get_new_value() == 2
    assert services.amc_get_step_parameters(only_dirty=True)["parameters"][0]["name"] == "EXAMPLE"


def test_added_at_controller_value_is_dirty(services: EditorOperations) -> None:
    services.editor.fc_parameters["NEW_PARAM"] = 3
    services.amc_add_parameters(STEP, ["NEW_PARAM"])
    rows = services.amc_get_step_parameters(only_dirty=True)["parameters"]
    assert [(row["name"], row["source"], row["is_dirty"]) for row in rows] == [("NEW_PARAM", "editor", True)]
    assert any(
        issue["code"] == "MISSING_CHANGE_REASON" and issue["parameter"] == "NEW_PARAM"
        for issue in services.amc_validate_current_step()["issues"]
    )


@pytest.mark.parametrize("forced", [False, True])
def test_reason_only_add_clears_note_or_rejects_locked_row(
    services: EditorOperations, project_files: LocalFilesystem, forced: bool
) -> None:
    editor = services.editor
    step = "26_motor_notch_logging.param"
    name = "MOT_HOVER_LEARN"
    project_files.file_parameters[step] = ParDict({name: Par(1, "Saved note")})
    editor.current_file = step
    editor.fc_parameters.update(MOT_HOVER_LEARN=1, MOT_THST_HOVER=0.2 if forced else 0.1)
    editor.rebuild_current_step_parameters()
    editor.delete_parameter_from_current_file(name)
    result = services.amc_add_parameters(step, [name], change_reasons={name: "New note" if forced else ""})
    if forced:
        assert result["results"][0]["code"] == "PARAMETER_NOT_EDITABLE"
        assert name not in editor.current_step_parameters
    else:
        assert editor.current_step_parameters[name].change_reason == ""


def test_pending_component_edit_appears_in_status_and_overview(
    services: EditorOperations, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(services.editor, "has_unsaved_component_changes", lambda: True)
    assert services.amc_get_status()["has_unsaved_changes"]
    assert services.amc_get_project_overview()["has_unsaved_changes"]


def test_live_step_messages_reach_client(services: EditorOperations, monkeypatch: pytest.MonkeyPatch) -> None:
    controller = services.editor.flight_controller
    assert isinstance(controller, MagicMock)
    controller.fetch_param.return_value = 2
    monkeypatch.setattr(services.editor, "rebuild_current_step_parameters", lambda: ([("Warning", "Check channel")], []))
    result = services.amc_get_fc_parameters(names=["EXAMPLE"], source="live")
    assert result["step_errors"] == [("Warning", "Check channel")]


@pytest.mark.parametrize("interrupted", [False, True])
def test_live_rangefinder_warning_uses_final_rows(
    services: EditorOperations, project_files: LocalFilesystem, *, interrupted: bool
) -> None:
    """GIVEN a PWM step WHEN live read discovers a non-PWM type THEN AMC surfaces the warning even after interruption."""
    step = "62_range_finder.param"
    name = "RNGFND1_TYPE"
    components = project_files.vehicle_components_fs.data
    assert components is not None
    components["Components"]["Rangefinder"]["FC Connection"] = {"Type": "PWM", "Protocol": "PWM"}
    project_files.file_parameters[step] = ParDict()
    project_files.param_default_dict[name] = Par(0)
    controller = services.editor.flight_controller
    assert isinstance(controller, MagicMock)
    controller.fetch_param.return_value = 20
    services.editor = ParameterEditor(step, controller, project_files)
    window = MagicMock(parameter_editor=services.editor)
    window.reserve_operation.return_value = nullcontext(enter_result=True)
    window._show_step_messages.side_effect = MethodType(ParameterEditorWindow._show_step_messages, window)  # pylint: disable=protected-access
    request = _request("amc_get_fc_parameters", {"names": [name], "source": "live"})
    services.refresh_live_parameters = partial(
        ParameterEditorWindow.refresh_live_parameters,
        window,
        check_cancelled=request.check_deadline,
        progress=(lambda *_: request.cancelled.set()) if interrupted else None,
    )

    if interrupted:
        with pytest.raises(McpRequestError) as error:
            services.amc_get_fc_parameters(names=[name], source="live")
        assert error.value.result.data["code"] == "TIMEOUT"
        title, message = window.ui.show_info.call_args.args
    else:
        result = services.amc_get_fc_parameters(names=[name], source="live")
        [(title, message)] = result["step_infos"]
        window.ui.show_info.assert_not_called()
    assert title == _("Rangefinder Configuration Warning")
    assert "RNGFND1_TYPE" in message
    assert services.editor.current_step_parameters[name].get_new_value() == 20


def test_late_upload_progress_is_harmless_after_the_server_loop_closes() -> None:
    """GIVEN the server handled a transfer WHEN the controller reports progress after shutdown THEN the callback returns."""
    capture = MagicMock()
    bridge = MagicMock()

    async def dispatch(_tool: Tool, _arguments: dict, progress: Callable[[int, int], None]) -> WireResult:
        capture(progress)
        return WireResult.success(verified=True)

    bridge.call = dispatch
    server = AmcMcpServer(bridge, frozenset({ToolKind.FILE_TRANSFER}), 0)

    async def upload() -> None:
        async with Client(server.sdk) as client:
            result = await client.call_tool("amc_ftp_upload", {"local_path": "test.bin", "remote_path": "/test.bin"})
            assert not result.is_error

    asyncio.run(upload())
    capture.assert_called_once()
    progress = capture.call_args.args[0]
    progress(1, 1)


@pytest.mark.parametrize("disable", [False, True])
def test_saved_override_during_rule_release(
    services: EditorOperations, project_files: LocalFilesystem, *, disable: bool
) -> None:
    """GIVEN a saved override, WHEN its rule disappears and returns, THEN keep the latest choice."""
    editor = services.editor
    step = "26_motor_notch_logging.param"
    name = "MOT_HOVER_LEARN"
    project_files.file_parameters[step] = ParDict({name: Par(1, "@manual_override Measured")})
    editor.current_file = step
    editor.fc_parameters.update(MOT_HOVER_LEARN=0, MOT_THST_HOVER=0.2)
    editor.rebuild_current_step_parameters()
    assert editor.current_step_parameters[name].is_manual_override
    if disable:
        editor.set_manual_override(name, enabled=False)
    editor.reconcile_live_parameter_replies({"MOT_THST_HOVER": 0.1})
    assert not editor.current_step_parameters[name].is_forced
    editor.update_parameter_value(name, "0")
    editor.set_change_reason(name, "Updated")
    editor.reconcile_live_parameter_replies({"MOT_THST_HOVER": 0.1})
    editor.reconcile_live_parameter_replies({"MOT_THST_HOVER": 0.2})

    row = editor.current_step_parameters[name]
    assert row.is_forced
    assert row.is_manual_override != disable
    assert row.get_new_value() == (2 if disable else 0)
    if not disable:
        assert row.change_reason_for_file == "@manual_override Updated"

    editor.reconcile_live_parameter_replies({"MOT_THST_HOVER": 0.1})
    row = editor.current_step_parameters[name]
    assert row.get_new_value() == 0
    assert row.change_reason_for_file == ("Updated" if disable else "@manual_override Updated")


@pytest.mark.parametrize("disable", [False, True])
def test_save_preserves_override_choice_while_rule_is_inactive(
    services: EditorOperations, project_files: LocalFilesystem, tmp_path: Path, *, disable: bool
) -> None:
    """GIVEN a saved override, WHEN saving while the rule is inactive, THEN its latest state survives reloading."""
    editor = services.editor
    step = "26_motor_notch_logging.param"
    name = "MOT_HOVER_LEARN"
    project_files.file_parameters[step] = ParDict({name: Par(1, "@manual_override Measured")})
    editor.current_file = step
    editor.fc_parameters.update(MOT_HOVER_LEARN=0, MOT_THST_HOVER=0.2)
    editor.rebuild_current_step_parameters()
    if disable:
        editor.set_manual_override(name, enabled=False)

    editor.reconcile_live_parameter_replies({"MOT_THST_HOVER": 0.1})
    assert not editor.current_step_parameters[name].is_forced
    assert editor.handle_write_changes_workflow(
        annotate_params_into_files=False, ask_user_confirmation=MagicMock(return_value=True)
    )

    saved = ParDict.from_file(str(tmp_path / step))
    assert saved[name].comment == ("Measured" if disable else "@manual_override Measured")
    project_files.file_parameters[step] = saved
    editor = ParameterEditor(step, editor.flight_controller, project_files)
    editor.rebuild_current_step_parameters()
    assert editor.current_step_parameters[name].change_reason == "Measured"
    editor.reconcile_live_parameter_replies({"MOT_THST_HOVER": 0.2})
    row = editor.current_step_parameters[name]
    assert row.is_manual_override != disable
    assert row.get_new_value() == (2 if disable else 1)


def test_disabled_override_stays_off_when_a_missing_row_returns(
    services: EditorOperations, project_files: LocalFilesystem
) -> None:
    """GIVEN a disabled saved override, WHEN firmware hides and restores the row, THEN the forced value still applies."""
    editor = services.editor
    step = "26_motor_notch_logging.param"
    name = "MOT_HOVER_LEARN"
    project_files.file_parameters[step] = ParDict({name: Par(1, "@manual_override Measured")})
    editor.current_file = step
    editor.fc_parameters.update(MOT_HOVER_LEARN=0, MOT_THST_HOVER=0.2)
    editor.rebuild_current_step_parameters()
    assert editor.set_manual_override(name, enabled=False)

    del editor.fc_parameters[name]
    editor.rebuild_current_step_parameters({name})
    assert name not in editor.current_step_parameters
    editor.reconcile_live_parameter_replies({name: 0})

    row = editor.current_step_parameters[name]
    assert not row.is_manual_override
    assert row.get_new_value() == 2


@pytest.mark.parametrize("reopen", [False, True])
def test_derived_rows_follow_controller_download_status(project_files: LocalFilesystem, *, reopen: bool) -> None:
    """GIVEN a failed download, WHEN reopening or reconnecting, THEN only a full download filters derived rows."""
    connection = MagicMock()
    connection.master = None
    connection.info.is_mavftp_supported = False
    controller = FlightController(connection_manager=connection)
    editor = ParameterEditor(STEP, controller, project_files)
    assert not editor.download_flight_controller_parameters()[0]
    project_files.configuration_steps[STEP] = {
        "derived_parameters": {"RC5_OPTION": {"New Value": "3", "Change Reason": "Switch"}}
    }
    editor.rebuild_current_step_parameters()
    assert "RC5_OPTION" in editor.current_step_parameters
    connection.master = MagicMock()
    editor.reconcile_live_parameter_replies({"EXAMPLE": 2.0})
    operations = EditorOperations(editor, MagicMock(), "normal", apply_components=MagicMock())
    assert not operations.amc_get_status()["fc"]["parameters_downloaded"]
    assert "RC5_OPTION" in editor.current_step_parameters
    if reopen:
        editor = ParameterEditor(STEP, controller, project_files)
        editor.rebuild_current_step_parameters()
        assert "RC5_OPTION" in editor.current_step_parameters

    connection.master.recv_match.return_value = MagicMock(param_id="EXAMPLE", param_value=2.0, param_count=1, param_index=0)
    assert controller.download_params(response_timeout=0.2)[0] == {"EXAMPLE": 2.0}
    assert operations.amc_get_status()["fc"]["parameters_downloaded"]
    editor.reconcile_fc_parameter_snapshot()
    assert "RC5_OPTION" not in editor.current_step_parameters

    controller.disconnect()
    editor.reconcile_live_parameter_replies({"EXAMPLE": 2.0})
    assert "RC5_OPTION" in editor.current_step_parameters
